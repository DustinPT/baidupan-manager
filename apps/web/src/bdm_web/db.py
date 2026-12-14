"""Web 服务数据库连接与会话管理。

数据层使用 SQLAlchemy 2.0 + SQLite，开启外键约束与 WAL 日志模式。
所有业务代码通过 :func:`get_db` 或 :func:`session_scope` 获取会话。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from bdm_core.config import Settings


class Base(DeclarativeBase):
    """所有 ORM 模型的基类。"""


_engine: Engine | None = None
_session_factory: sessionmaker[Session] | None = None


def init_engine(settings: Settings) -> Engine:
    """初始化全局数据库引擎（幂等）。

    :param settings: 应用配置，决定数据目录与数据库文件位置。
    :return: SQLAlchemy 引擎实例。
    """
    global _engine, _session_factory
    if _engine is not None:
        return _engine

    settings.ensure_data_dir()
    url = f"sqlite:///{settings.db_path}"
    engine = create_engine(
        url,
        future=True,
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection: Any, _record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.close()

    _engine = engine
    _session_factory = sessionmaker(
        bind=engine,
        autoflush=False,
        expire_on_commit=False,
        future=True,
    )
    return engine


def get_engine() -> Engine:
    """获取已初始化的数据库引擎。"""
    if _engine is None:
        raise RuntimeError("数据库引擎尚未初始化，请先调用 init_engine()")
    return _engine


def get_session_factory() -> sessionmaker[Session]:
    """获取会话工厂。"""
    if _session_factory is None:
        raise RuntimeError("数据库引擎尚未初始化，请先调用 init_engine()")
    return _session_factory


def create_all() -> None:
    """按照 ORM 模型建表（幂等）。"""
    # 导入模型以完成元数据注册
    from bdm_web import models  # noqa: F401

    Base.metadata.create_all(get_engine())


def dispose_engine() -> None:
    """释放数据库引擎，供进程退出或测试清理使用。"""
    global _engine, _session_factory
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _session_factory = None


@contextmanager
def session_scope() -> Iterator[Session]:
    """提供一个带自动提交/回滚的会话上下文。"""
    session = get_session_factory()()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_db() -> Iterator[Session]:
    """FastAPI 依赖：为每个请求提供独立数据库会话。"""
    session = get_session_factory()()
    try:
        yield session
    finally:
        session.close()
