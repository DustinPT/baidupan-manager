"""Web 服务数据的在线备份、校验与恢复（需求 12.3「支持备份及迁移」）。

Web 服务的全部可变数据都位于数据目录（``BDM_DATA_DIR``，默认 ``./data``）：

- ``bdm.sqlite3``     业务数据库（管理员、百度凭证、设备与 API Key、审计日志）
- ``secret_key``      会话签名密钥
- ``encryption_key``  凭证加密密钥（Fernet）

三者必须一起备份，否则恢复后无法解密已保存的百度 Access Token。本模块通过 SQLite
官方在线备份接口（:meth:`sqlite3.Connection.backup`）导出事务一致的数据库快照，
再与两个密钥文件一起打包为 ``tar.gz``，可在另一台机器上直接恢复。

用法::

    # 备份（默认输出到 ./backups/bdm-<时间戳>.tar.gz）
    uv run python -m bdm_web.backup backup

    # 指定数据目录与输出位置（输出为目录时自动生成文件名）
    uv run python -m bdm_web.backup backup --data-dir /data --out /backups

    # 校验备份包完整性与内容
    uv run python -m bdm_web.backup verify --backup backups/bdm-20260101-120000.tar.gz

    # 恢复（目标已存在数据库时必须显式指定 --force，原文件会先改名为 *.bak-<时间戳>）
    uv run python -m bdm_web.backup restore --backup backups/bdm-20260101-120000.tar.gz --force
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sqlite3
import sys
import tarfile
import tempfile

# 使用 datetime.UTC（Python 3.11+ 别名）
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bdm_core.config import get_settings

# 数据目录内的固定文件名
DB_NAME = "bdm.sqlite3"
KEY_FILES = ("secret_key", "encryption_key")
MANIFEST_NAME = "manifest.json"
DEFAULT_BACKUP_DIR = "backups"

# 备份包中的表标记，用于识别文件是否为 bdm 数据备份
MARKER_TABLES = ("admin_user", "system_config")
# 期望存在的业务表（缺失时仅告警，不阻断恢复）
EXPECTED_TABLES = (
    "admin_user",
    "baidu_account",
    "baidu_credential",
    "authorized_path",
    "baidu_oauth_session",
    "cli_device",
    "cli_api_key",
    "web_session",
    "audit_log",
    "system_config",
)


def _now_stamp() -> str:
    """返回形如 ``20260101-120000`` 的 UTC 时间戳。"""
    return datetime.now(UTC).strftime("%Y%m%d-%H%M%S")


def _resolve_data_dir(raw: str | None) -> Path:
    """解析数据目录：命令行参数优先，其次配置项（含 BDM_DATA_DIR 与 .env）。"""
    if raw:
        return Path(raw)
    return Path(get_settings().data_dir)


def _snapshot(source: Path, target: Path) -> None:
    """使用 SQLite 在线备份接口导出事务一致的数据库快照。

    :param source: 源数据库文件。
    :param target: 快照输出文件。
    """
    uri = f"file:{source.as_posix()}?mode=ro"
    with sqlite3.connect(uri, uri=True) as src, sqlite3.connect(target) as dst:
        src.backup(dst)


def _integrity_check(db_file: Path) -> tuple[bool, list[str]]:
    """校验数据库完整性并返回其中的表名列表。"""
    uri = f"file:{db_file.as_posix()}?mode=ro"
    with sqlite3.connect(uri, uri=True) as conn:
        row = conn.execute("PRAGMA integrity_check").fetchone()
        ok = bool(row) and str(row[0]).lower() == "ok"
        names = [
            str(item[0])
            for item in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        ]
    return ok, names


def _read_manifest(archive: Path) -> tuple[dict[str, Any], Path]:
    """读取备份包清单，并将数据库快照解压到临时目录。

    :return: ``(manifest, 临时数据库路径)``，临时目录由调用方负责清理。
    """
    if not archive.exists():
        raise FileNotFoundError(f"备份包不存在：{archive}")
    with tarfile.open(archive, "r:gz") as tar:
        handle = tar.extractfile(MANIFEST_NAME) if MANIFEST_NAME in tar.getnames() else None
        if handle is None:
            raise ValueError(f"不是有效的备份包（缺少 {MANIFEST_NAME}）：{archive}")
        manifest: dict[str, Any] = json.loads(handle.read().decode("utf-8"))

        db_name = str(manifest.get("database") or DB_NAME)
        extracted = tar.extractfile(db_name) if db_name in tar.getnames() else None
        if extracted is None:
            raise ValueError(f"备份包中缺少数据库文件：{db_name}")

        tmp = Path(tempfile.mkdtemp(prefix="bdm-verify-"))
        (tmp / DB_NAME).write_bytes(extracted.read())
    return manifest, tmp / DB_NAME


def _cleanup(tmp: Path) -> None:
    """尽力清理临时目录。"""
    with contextlib.suppress(OSError):
        for child in tmp.iterdir():
            child.unlink()
        tmp.rmdir()


def backup(data_dir: Path, out: str | Path) -> Path:
    """备份数据目录中的数据库与密钥文件。

    :param data_dir: 数据目录。
    :param out: 输出文件，或输出目录（自动生成文件名）。
    :return: 实际生成的备份包路径。
    """
    db_file = data_dir / DB_NAME
    if not db_file.exists():
        raise FileNotFoundError(f"未找到数据库文件：{db_file}")

    target = Path(out)
    if target.suffix == "" or target.is_dir():
        target.mkdir(parents=True, exist_ok=True)
        target = target / f"bdm-{_now_stamp()}.tar.gz"
    target.parent.mkdir(parents=True, exist_ok=True)

    key_files = [name for name in KEY_FILES if (data_dir / name).exists()]
    included = [DB_NAME, *key_files]
    manifest: dict[str, Any] = {
        "app": "bdm-web",
        "created_at": datetime.now(UTC).isoformat(),
        "source_data_dir": str(data_dir),
        "database": DB_NAME,
        "files": included,
        "key_files": key_files,
    }

    with tempfile.TemporaryDirectory() as raw_tmp:
        tmp = Path(raw_tmp)
        snapshot = tmp / DB_NAME
        _snapshot(db_file, snapshot)
        manifest_path = tmp / MANIFEST_NAME
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        with tarfile.open(target, "w:gz") as tar:
            tar.add(snapshot, arcname=DB_NAME)
            for name in key_files:
                tar.add(data_dir / name, arcname=name)
            tar.add(manifest_path, arcname=MANIFEST_NAME)

    print(f"备份完成：{target}")
    print(f"包含文件：{', '.join(included)}")
    if "encryption_key" not in key_files:
        print(
            "提示：未找到 encryption_key 文件；若已通过 BDM_ENCRYPTION_KEY 提供密钥可忽略，"
            "否则迁移后无法解密已保存的百度凭证。",
            file=sys.stderr,
        )
    return target


def verify(archive: Path) -> bool:
    """校验备份包：清单可读、数据库完整且包含 bdm 业务表。"""
    manifest, db_path = _read_manifest(archive)
    try:
        ok, tables = _integrity_check(db_path)
        if not ok:
            print("校验失败：数据库完整性检查未通过", file=sys.stderr)
            return False
        missing_markers = [name for name in MARKER_TABLES if name not in tables]
        if missing_markers:
            print(
                f"校验失败：备份包缺少业务表 {missing_markers}，可能不是 bdm 数据备份",
                file=sys.stderr,
            )
            return False
        print(f"校验通过：{archive}")
        print(f"创建时间：{manifest.get('created_at', '-')}")
        print(f"源数据目录：{manifest.get('source_data_dir', '-')}")
        print(f"包含文件：{', '.join(manifest.get('files') or [])}")
        missing = [name for name in EXPECTED_TABLES if name not in tables]
        if missing:
            print(f"注意：以下业务表不在备份中（可能版本较旧）：{missing}")
        return True
    finally:
        _cleanup(db_path.parent)


def restore(archive: Path, data_dir: Path, *, force: bool = False) -> None:
    """从备份包恢复数据库与密钥文件。

    :param archive: 备份包路径。
    :param data_dir: 目标数据目录。
    :param force: 目标已存在数据库时是否覆盖；覆盖前会把原文件改名保留。
    """
    if not verify(archive):
        raise ValueError("备份包校验未通过，已中止恢复")

    db_file = data_dir / DB_NAME
    if db_file.exists() and not force:
        raise FileExistsError(
            f"目标数据库已存在：{db_file}；确认覆盖请追加 --force（原文件将改名保留）"
        )

    data_dir.mkdir(parents=True, exist_ok=True)
    stamp = _now_stamp()
    kept: list[str] = []
    for name in (DB_NAME, *KEY_FILES):
        existed = data_dir / name
        if existed.exists():
            rotated = data_dir / f"{name}.bak-{stamp}"
            existed.replace(rotated)
            kept.append(rotated.name)

    with tarfile.open(archive, "r:gz") as tar:
        for name in (DB_NAME, *KEY_FILES):
            handle = tar.extractfile(name) if name in tar.getnames() else None
            if handle is None:
                continue
            (data_dir / name).write_bytes(handle.read())

    # 清理旧 WAL/SHM，避免与恢复后的数据库不匹配
    for suffix in ("-wal", "-shm"):
        with contextlib.suppress(OSError):
            (data_dir / f"{DB_NAME}{suffix}").unlink()

    # 密钥文件恢复为仅当前用户可读写
    for name in KEY_FILES:
        with contextlib.suppress(OSError):
            os.chmod(data_dir / name, 0o600)

    print(f"恢复完成：{data_dir}")
    if kept:
        print(f"原文件已改名保留：{', '.join(kept)}")


def main(argv: list[str] | None = None) -> int:
    """命令行入口，返回进程退出码。"""
    parser = argparse.ArgumentParser(description="bdm Web 服务数据的备份、校验与恢复")
    sub = parser.add_subparsers(dest="action", required=True)

    backup_parser = sub.add_parser("backup", help="备份数据库与密钥文件")
    backup_parser.add_argument(
        "--data-dir", default=None, help="数据目录，默认取 BDM_DATA_DIR 或 ./data"
    )
    backup_parser.add_argument(
        "--out", default=DEFAULT_BACKUP_DIR, help="输出文件或目录，默认 ./backups"
    )

    verify_parser = sub.add_parser("verify", help="校验备份包")
    verify_parser.add_argument("--backup", required=True, help="备份包路径")

    restore_parser = sub.add_parser("restore", help="从备份包恢复")
    restore_parser.add_argument("--backup", required=True, help="备份包路径")
    restore_parser.add_argument(
        "--data-dir", default=None, help="数据目录，默认取 BDM_DATA_DIR 或 ./data"
    )
    restore_parser.add_argument(
        "--force", action="store_true", help="目标数据库已存在时覆盖（原文件改名保留）"
    )

    args = parser.parse_args(argv)

    try:
        if args.action == "backup":
            backup(_resolve_data_dir(args.data_dir), args.out)
        elif args.action == "verify":
            if not verify(Path(args.backup)):
                return 1
        else:
            restore(
                Path(args.backup),
                _resolve_data_dir(args.data_dir),
                force=bool(args.force),
            )
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"操作失败：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
