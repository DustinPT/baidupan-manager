"""任务 9.3：SQLite 数据的备份、校验与恢复测试（需求 12.3）。"""

from __future__ import annotations

import os
import sqlite3
import stat
import tarfile
from pathlib import Path

import pytest

from bdm_core.config import Settings
from bdm_web import backup as backup_module
from bdm_web import db as db_module
from bdm_web.models import AuditLog


def _prepare_data(settings: Settings) -> None:
    """初始化数据库并写入一条可用于校验的业务记录。"""
    db_module.init_engine(settings)
    db_module.create_all()
    with db_module.session_scope() as session:
        session.add(AuditLog(event_type="admin_login", actor_type="admin", result="success"))
    db_module.dispose_engine()


def test_backup_verify_and_restore_roundtrip(settings: Settings, tmp_path: Path) -> None:
    """备份包应可校验，并能把数据完整恢复到新目录。"""
    _prepare_data(settings)

    archive = backup_module.backup(settings.data_dir, tmp_path / "out")
    assert archive.exists()
    assert backup_module.verify(archive) is True

    target = tmp_path / "restored"
    backup_module.restore(archive, target)

    restored_db = target / backup_module.DB_NAME
    assert restored_db.exists()
    with sqlite3.connect(restored_db) as conn:
        rows = conn.execute("SELECT event_type FROM audit_log").fetchall()
    assert ("admin_login",) in rows


def test_backup_includes_key_files(settings: Settings, tmp_path: Path) -> None:
    """密钥文件必须与数据库一同备份，否则迁移后无法解密凭证。"""
    _prepare_data(settings)
    (settings.data_dir / "secret_key").write_text("secret-value", encoding="utf-8")
    (settings.data_dir / "encryption_key").write_text("encryption-value", encoding="utf-8")

    archive = backup_module.backup(settings.data_dir, tmp_path / "out")

    with tarfile.open(archive, "r:gz") as tar:
        names = set(tar.getnames())
    assert {backup_module.DB_NAME, backup_module.MANIFEST_NAME} <= names
    assert {"secret_key", "encryption_key"} <= names


def test_backup_missing_database_raises(tmp_path: Path) -> None:
    """数据目录中没有数据库时应明确报错。"""
    with pytest.raises(FileNotFoundError):
        backup_module.backup(tmp_path / "empty", tmp_path / "out")


def test_verify_rejects_archive_without_manifest(tmp_path: Path) -> None:
    """非 bdm 备份包应被识别为无效。"""
    archive = tmp_path / "bad.tar.gz"
    payload = tmp_path / "payload.txt"
    payload.write_text("not a backup", encoding="utf-8")
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(payload, arcname="something.txt")

    with pytest.raises(ValueError):
        backup_module.verify(archive)


def test_restore_requires_force_and_keeps_original(settings: Settings, tmp_path: Path) -> None:
    """目标已存在数据库时须显式覆盖，且原文件会被改名保留。"""
    _prepare_data(settings)
    archive = backup_module.backup(settings.data_dir, tmp_path / "out")

    with pytest.raises(FileExistsError):
        backup_module.restore(archive, settings.data_dir)

    backup_module.restore(archive, settings.data_dir, force=True)
    kept = list(settings.data_dir.glob(f"{backup_module.DB_NAME}.bak-*"))
    assert len(kept) == 1
    # 恢复后不应残留与数据库不匹配的 WAL/SHM 文件
    assert not (settings.data_dir / f"{backup_module.DB_NAME}-wal").exists()


@pytest.mark.skipif(os.name != "posix", reason="文件权限断言仅在 POSIX 平台有效")
def test_restore_restricts_key_file_permissions(settings: Settings, tmp_path: Path) -> None:
    """恢复出的密钥文件权限应限制为 0600。"""
    _prepare_data(settings)
    (settings.data_dir / "secret_key").write_text("secret-value", encoding="utf-8")
    archive = backup_module.backup(settings.data_dir, tmp_path / "out")

    target = tmp_path / "restored"
    backup_module.restore(archive, target)

    mode = stat.S_IMODE((target / "secret_key").stat().st_mode)
    assert mode == 0o600


def test_backup_cli_commands(settings: Settings, tmp_path: Path) -> None:
    """命令行入口应支持 backup / verify 子命令并返回正确退出码。"""
    _prepare_data(settings)
    out_dir = tmp_path / "cli-backups"

    code = backup_module.main(
        ["backup", "--data-dir", str(settings.data_dir), "--out", str(out_dir)]
    )
    assert code == 0
    archives = list(out_dir.glob("*.tar.gz"))
    assert len(archives) == 1

    assert backup_module.main(["verify", "--backup", str(archives[0])]) == 0
    # 数据目录不存在时返回失败退出码
    assert (
        backup_module.main(
            ["backup", "--data-dir", str(tmp_path / "missing"), "--out", str(out_dir)]
        )
        == 1
    )


def test_backup_warns_when_encryption_key_absent(
    settings: Settings, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """未随包备份 encryption_key 时应给出迁移提示。"""
    _prepare_data(settings)

    backup_module.backup(settings.data_dir, tmp_path / "out")

    captured = capsys.readouterr()
    assert "encryption_key" in captured.err
