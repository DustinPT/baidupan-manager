"""任务 8：下载接口与 `download` 命令测试。

覆盖 SDK 下载流程（解析元信息 → 取下载地址 → 流式落盘 → 校验），
HTTP Range 断点续传与 Range 不可用时的重新下载，以及 CLI 的本地冲突策略、
目录递归、按 fsid 下载、路径穿越防护、失败隔离与 ``--json`` 输出隔离。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from bdm_baidu.download import (
    PART_SUFFIX,
    BaiduDownloadApi,
    DownloadInfo,
    DownloadResult,
    part_path,
)
from bdm_baidu.errors import BaiduApiError
from bdm_baidu.files import BaiduFile
from bdm_baidu.http import PAN_HOST, BaiduHttp
from bdm_cli.commands import download as cli_download
from bdm_cli.main import app as cli_app
from bdm_core.errors import ApiCode, BdmError, ExitCode

runner = CliRunner()

DLINK = "https://d.pcs.baidu.com/file/abc?fid=1"


def _md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


# --------------------------------------------------------------------------
# SDK：下载地址获取与流式落盘
# --------------------------------------------------------------------------
def _download_api(pan: Any, dlink: Any, *, chunk_size: int = 4) -> BaiduDownloadApi:
    """构造同时注入网盘与下载地址客户端的上传/下载接口。"""
    pan_http = BaiduHttp(base_url=PAN_HOST, client=httpx.Client(transport=httpx.MockTransport(pan)))
    dlink_http = BaiduHttp(client=httpx.Client(transport=httpx.MockTransport(dlink)))
    return BaiduDownloadApi(
        "token-abc", http=pan_http, dlink_http=dlink_http, chunk_size=chunk_size
    )


def _pan_handler(
    *,
    entry: dict[str, Any],
) -> Any:
    """构造网盘响应：``list`` 返回目录条目，``filemetas`` 返回下载地址。"""

    def handler(request: httpx.Request) -> httpx.Response:
        if "multimedia" in request.url.path:
            return httpx.Response(200, json={"errno": 0, "list": [entry]})
        return httpx.Response(200, json={"errno": 0, "list": [entry]})

    return handler


def _entry(**overrides: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "fs_id": 7,
        "path": "/dst/a.bin",
        "server_filename": "a.bin",
        "isdir": 0,
        "size": 10,
        "md5": _md5(b"AAAABBBBCC"),
        "dlink": DLINK,
    }
    entry.update(overrides)
    return entry


def test_resolve_by_path_returns_metadata_and_dlink() -> None:
    api = _download_api(_pan_handler(entry=_entry()), lambda _r: httpx.Response(200))

    info = api.resolve(path="/dst/a.bin")

    assert info.fsid == 7
    assert info.path == "/dst/a.bin"
    assert info.size == 10
    assert info.md5 == _md5(b"AAAABBBBCC")
    assert info.dlink == DLINK


def test_resolve_requires_path_or_fsid() -> None:
    api = _download_api(_pan_handler(entry=_entry()), lambda _r: httpx.Response(200))

    with pytest.raises(BdmError) as excinfo:
        api.resolve()

    assert excinfo.value.code is ApiCode.PARAMETER_ERROR


def test_resolve_rejects_directory() -> None:
    entry = _entry(isdir=1, server_filename="data", path="/dst/data")
    api = _download_api(_pan_handler(entry=entry), lambda _r: httpx.Response(200))

    with pytest.raises(BdmError) as excinfo:
        api.resolve(path="/dst/data")

    assert excinfo.value.code is ApiCode.PARAMETER_ERROR
    assert "目录" in excinfo.value.message


def test_resolve_raises_when_dlink_missing() -> None:
    entry = _entry(dlink="")
    api = _download_api(_pan_handler(entry=entry), lambda _r: httpx.Response(200))

    with pytest.raises(BdmError) as excinfo:
        api.resolve(fsid=7)

    assert excinfo.value.code is ApiCode.UPSTREAM_ERROR


def test_download_writes_file_and_verifies(tmp_path: Path) -> None:
    payload = b"AAAABBBBCC"
    progress: list[int] = []
    seen: dict[str, str] = {}

    def dlink(request: httpx.Request) -> httpx.Response:
        seen["access_token"] = dict(request.url.params)["access_token"]
        seen["user_agent"] = request.headers["user-agent"]
        return httpx.Response(200, content=payload)

    api = _download_api(_pan_handler(entry=_entry()), dlink, chunk_size=4)
    target = tmp_path / "a.bin"
    result = api.download("/dst/a.bin", target, progress=progress.append)

    assert target.read_bytes() == payload
    assert result.size == 10
    assert result.verified is True
    assert result.resumed_from == 0
    assert progress == [4, 4, 2]
    assert seen["access_token"] == "token-abc"  # 下载地址需要附带 Token
    assert seen["user_agent"] == "pan.baidu.com"
    assert not part_path(target).exists()  # 临时文件已在完成后重命名


def test_download_resume_uses_range_header(tmp_path: Path) -> None:
    payload = b"AAAABBBBCC"
    target = tmp_path / "a.bin"
    part = part_path(target)
    part.write_bytes(payload[:4])  # 已下载 4 字节
    seen: dict[str, str] = {}
    progress: list[int] = []

    def dlink(request: httpx.Request) -> httpx.Response:
        seen["range"] = request.headers.get("range", "")
        return httpx.Response(206, content=payload[4:])

    api = _download_api(_pan_handler(entry=_entry()), dlink, chunk_size=4)
    result = api.download("/dst/a.bin", target, resume=True, progress=progress.append)

    assert seen["range"] == "bytes=4-"
    assert target.read_bytes() == payload
    assert result.resumed_from == 4
    assert progress == [4, 2]
    assert part.name.endswith(PART_SUFFIX)


def test_download_restarts_when_range_unsupported(tmp_path: Path) -> None:
    payload = b"AAAABBBBCC"
    target = tmp_path / "a.bin"
    part = part_path(target)
    part.write_bytes(payload[:4])
    progress: list[int] = []

    def dlink(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=payload)  # 忽略 Range，返回完整内容

    api = _download_api(_pan_handler(entry=_entry()), dlink, chunk_size=4)
    result = api.download("/dst/a.bin", target, resume=True, progress=progress.append)

    assert result.resumed_from == 0
    assert target.read_bytes() == payload
    assert progress == [4, 4, 2]


def test_download_without_resume_discards_part_file(tmp_path: Path) -> None:
    payload = b"AAAABBBBCC"
    target = tmp_path / "a.bin"
    part = part_path(target)
    part.write_bytes(b"XXXX")
    seen: dict[str, str] = {}

    def dlink(request: httpx.Request) -> httpx.Response:
        seen["range"] = request.headers.get("range", "")
        return httpx.Response(200, content=payload)

    api = _download_api(_pan_handler(entry=_entry()), dlink, chunk_size=4)
    result = api.download("/dst/a.bin", target)

    assert seen["range"] == ""
    assert result.resumed_from == 0
    assert target.read_bytes() == payload


def test_download_detects_size_mismatch(tmp_path: Path) -> None:
    target = tmp_path / "a.bin"
    api = _download_api(
        _pan_handler(entry=_entry()), lambda _r: httpx.Response(200, content=b"SHORT")
    )

    with pytest.raises(BdmError) as excinfo:
        api.download("/dst/a.bin", target)

    assert excinfo.value.code is ApiCode.INTERNAL_ERROR
    assert "大小校验失败" in excinfo.value.message
    assert not target.exists()
    assert part_path(target).exists()  # 临时文件保留以便重试


def test_download_detects_md5_mismatch(tmp_path: Path) -> None:
    target = tmp_path / "a.bin"
    entry = _entry(md5="0" * 32)
    api = _download_api(
        _pan_handler(entry=entry), lambda _r: httpx.Response(200, content=b"AAAABBBBCC")
    )

    with pytest.raises(BdmError) as excinfo:
        api.download("/dst/a.bin", target)

    assert excinfo.value.code is ApiCode.INTERNAL_ERROR
    assert "MD5 校验失败" in excinfo.value.message
    assert not target.exists()


def test_download_skips_md5_when_reference_not_hex(tmp_path: Path) -> None:
    """百度返回非法 MD5 时跳过 MD5 校验，不得把已成功的下载判为失败。"""
    payload = b"AAAABBBBCC"
    entry = _entry(md5="741152d75of8ede7091d56dfe1ba1f4b")  # 含非十六进制字符 o
    api = _download_api(_pan_handler(entry=entry), lambda _r: httpx.Response(200, content=payload))
    target = tmp_path / "a.bin"

    result = api.download("/dst/a.bin", target)

    assert target.read_bytes() == payload
    assert result.verified is False
    assert not part_path(target).exists()


def test_download_reports_http_error(tmp_path: Path) -> None:
    target = tmp_path / "a.bin"
    api = _download_api(
        _pan_handler(entry=_entry()), lambda _r: httpx.Response(403, content=b"forbidden")
    )

    with pytest.raises(BdmError) as excinfo:
        api.download("/dst/a.bin", target)

    assert excinfo.value.code is ApiCode.UPSTREAM_ERROR
    assert "403" in excinfo.value.message


# --------------------------------------------------------------------------
# CLI：download 命令（以替身会话替换真实百度调用）
# --------------------------------------------------------------------------
class _FakeDownloadFiles:
    """下载命令所需的文件接口替身。"""

    def __init__(self, entries: dict[str, BaiduFile]) -> None:
        self.entries = entries

    def stat(self, path: str) -> BaiduFile:
        if path in self.entries:
            return self.entries[path]
        raise BaiduApiError(-9, f"文件或目录不存在：{path}")

    def iter_dir(self, root: str, **_kwargs: Any) -> Any:
        prefix = root.rstrip("/") + "/"
        for path, entry in sorted(self.entries.items()):
            if path.startswith(prefix) and path != root:
                yield entry


class _FakeDownloadApi:
    """下载接口替身：按网盘路径返回内容，可注入失败。"""

    def __init__(
        self,
        files: _FakeDownloadFiles,
        contents: dict[str, bytes],
        *,
        fail_on: set[str] | None = None,
    ) -> None:
        self._files = files
        self.contents = contents
        self.fail_on = fail_on or set()
        self.calls: list[dict[str, Any]] = []

    def resolve(self, *, path: str = "", fsid: int = 0) -> DownloadInfo:
        if fsid:
            for entry in self._files.entries.values():
                if entry.fsid == fsid:
                    return self._info(entry)
            raise BaiduApiError(-9, f"文件不存在：{fsid}")
        entry = self._files.stat(path)
        return self._info(entry)

    def _info(self, entry: BaiduFile) -> DownloadInfo:
        data = self.contents.get(entry.path, b"")
        return DownloadInfo(
            fsid=entry.fsid,
            path=entry.path,
            size=entry.size,
            md5=_md5(data),
            dlink=DLINK,
        )

    def download(
        self,
        remote_path: str,
        local_path: Any,
        *,
        fsid: int = 0,
        progress: Any = None,
        resume: bool = False,
        chunk_size: int | None = None,
        info: DownloadInfo | None = None,
    ) -> DownloadResult:
        self.calls.append({"remote": remote_path, "local": str(local_path), "resume": resume})
        if remote_path in self.fail_on:
            raise BdmError(ApiCode.INTERNAL_ERROR, "下载失败")
        data = self.contents[remote_path]
        target = Path(local_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        if progress is not None:
            progress(len(data))
        return DownloadResult(
            path=remote_path,
            local_path=str(target),
            size=len(data),
            md5=_md5(data),
            verified=True,
        )


class _FakeClient:
    """聚合文件与下载子接口的客户端替身。"""

    def __init__(self, files: _FakeDownloadFiles, download_api: _FakeDownloadApi) -> None:
        self.files = files
        self.download = download_api


@pytest.fixture()
def cli_config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """隔离 CLI 配置目录与密钥后端。"""
    config_dir = tmp_path / "cli-cfg"
    monkeypatch.setenv("BDM_CLI_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("BDM_CLI_KEYRING", "0")
    monkeypatch.delenv("BDM_SERVER", raising=False)
    return config_dir


def _file(path: str, *, fsid: int = 1, size: int = 5) -> BaiduFile:
    return BaiduFile(fsid=fsid, filename=path.rsplit("/", 1)[-1], path=path, isdir=False, size=size)


def _dir(path: str, *, fsid: int = 9) -> BaiduFile:
    return BaiduFile(fsid=fsid, filename=path.rsplit("/", 1)[-1], path=path, isdir=True)


def _install_fake(
    monkeypatch: pytest.MonkeyPatch,
    entries: list[BaiduFile],
    contents: dict[str, bytes],
    *,
    fail_on: set[str] | None = None,
) -> tuple[_FakeDownloadFiles, _FakeDownloadApi]:
    """替换命令模块中的 BaiduSession，返回可断言的替身。"""
    files = _FakeDownloadFiles({entry.path: entry for entry in entries})
    api = _FakeDownloadApi(files, contents, fail_on=fail_on)
    client = _FakeClient(files, api)

    class FakeSession:
        def __init__(self, _context: object) -> None:
            pass

        def client(self) -> _FakeClient:
            return client

        def execute(self, func: Any) -> Any:
            return func(client)

        def close(self) -> None:
            pass

    monkeypatch.setattr(cli_download, "BaiduSession", FakeSession)
    return files, api


def _invoke(*args: str) -> Any:
    return runner.invoke(cli_app, ["--json", *args])


def test_download_single_file_into_directory(
    tmp_path: Path, cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "out"
    out.mkdir()
    _install_fake(monkeypatch, [_file("/backup/a.txt")], {"/backup/a.txt": b"hello"})

    result = _invoke("download", "/backup/a.txt", str(out))

    assert result.exit_code == int(ExitCode.SUCCESS), result.output
    assert result.stderr == ""
    assert (out / "a.txt").read_bytes() == b"hello"
    payload = json.loads(result.stdout)["data"]
    assert payload["downloaded"][0]["local"] == str(out / "a.txt")
    assert payload["failed"] == []


def test_download_single_file_to_explicit_path(
    tmp_path: Path, cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fake(monkeypatch, [_file("/backup/a.txt")], {"/backup/a.txt": b"hello"})
    target = tmp_path / "renamed.txt"

    result = _invoke("download", "/backup/a.txt", str(target))

    assert result.exit_code == int(ExitCode.SUCCESS), result.output
    assert target.read_bytes() == b"hello"


def test_download_local_conflict_exit_code(
    tmp_path: Path, cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "out"
    out.mkdir()
    (out / "a.txt").write_bytes(b"old")
    _install_fake(monkeypatch, [_file("/backup/a.txt")], {"/backup/a.txt": b"hello"})

    result = _invoke("download", "/backup/a.txt", str(out))

    assert result.exit_code == int(ExitCode.CONFLICT)
    assert (out / "a.txt").read_bytes() == b"old"
    payload = json.loads(result.stdout)["data"]
    assert payload["failed"][0]["path"] == "/backup/a.txt"


def test_download_overwrite_replaces_local_file(
    tmp_path: Path, cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "out"
    out.mkdir()
    (out / "a.txt").write_bytes(b"old")
    _install_fake(monkeypatch, [_file("/backup/a.txt")], {"/backup/a.txt": b"hello"})

    result = runner.invoke(
        cli_app, ["--json", "--overwrite", "download", "/backup/a.txt", str(out)]
    )

    assert result.exit_code == int(ExitCode.SUCCESS), result.output
    assert (out / "a.txt").read_bytes() == b"hello"


def test_download_rename_picks_available_name(
    tmp_path: Path, cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "out"
    out.mkdir()
    (out / "a.txt").write_bytes(b"old")
    _install_fake(monkeypatch, [_file("/backup/a.txt")], {"/backup/a.txt": b"hello"})

    result = _invoke("download", "/backup/a.txt", str(out), "--ondup", "rename")

    assert result.exit_code == int(ExitCode.SUCCESS), result.output
    assert (out / "a (1).txt").read_bytes() == b"hello"


def test_download_directory_requires_recursive(
    tmp_path: Path, cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fake(monkeypatch, [_dir("/backup/data")], {})

    result = _invoke("download", "/backup/data", str(tmp_path / "out"))

    assert result.exit_code == int(ExitCode.USAGE)
    assert result.stdout == ""


def test_download_directory_recursive_keeps_structure(
    tmp_path: Path, cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "out"
    entries = [
        _dir("/backup/data"),
        _file("/backup/data/a.txt", fsid=2),
        _file("/backup/data/sub/b.txt", fsid=3),
    ]
    _install_fake(
        monkeypatch,
        entries,
        {"/backup/data/a.txt": b"a", "/backup/data/sub/b.txt": b"b"},
    )

    result = _invoke("download", "/backup/data", str(out), "--recursive")

    assert result.exit_code == int(ExitCode.SUCCESS), result.output
    assert (out / "data" / "a.txt").read_bytes() == b"a"
    assert (out / "data" / "sub" / "b.txt").read_bytes() == b"b"


def test_download_by_fsid(
    tmp_path: Path, cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "out"
    out.mkdir()
    _install_fake(monkeypatch, [_file("/backup/a.txt", fsid=42)], {"/backup/a.txt": b"hello"})

    result = _invoke("download", "--fsid", "42", str(out))

    assert result.exit_code == int(ExitCode.SUCCESS), result.output
    assert (out / "a.txt").read_bytes() == b"hello"


def test_download_missing_remote_path(
    tmp_path: Path, cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fake(monkeypatch, [], {})

    result = _invoke("download", "/backup/absent.txt", str(tmp_path / "out"))

    assert result.exit_code == int(ExitCode.NOT_FOUND)
    assert result.stdout == ""


def test_download_requires_source_or_fsid(
    tmp_path: Path, cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fake(monkeypatch, [], {})

    result = _invoke("download", str(tmp_path / "out"))

    assert result.exit_code == int(ExitCode.USAGE)
    assert result.stdout == ""


def test_download_rejects_path_traversal(
    tmp_path: Path, cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    malicious = BaiduFile(
        fsid=1, filename="../evil.txt", path="/backup/a.txt", isdir=False, size=5
    )
    _install_fake(monkeypatch, [malicious], {"/backup/a.txt": b"hello"})

    result = _invoke("download", "/backup/a.txt", str(tmp_path / "out"))

    assert result.exit_code == int(ExitCode.USAGE)
    assert result.stdout == ""
    assert not (tmp_path / "evil.txt").exists()


def test_download_partial_failure_does_not_block_others(
    tmp_path: Path, cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "out"
    out.mkdir()
    entries = [_file("/backup/good.txt", fsid=1), _file("/backup/bad.txt", fsid=2)]
    _files, api = _install_fake(
        monkeypatch,
        entries,
        {"/backup/good.txt": b"ok", "/backup/bad.txt": b"fail"},
        fail_on={"/backup/bad.txt"},
    )

    result = _invoke("download", "/backup/good.txt", "/backup/bad.txt", str(out))

    assert result.exit_code == int(ExitCode.TRANSFER)
    payload = json.loads(result.stdout)["data"]
    assert [item["path"] for item in payload["downloaded"]] == ["/backup/good.txt"]
    assert payload["failed"][0]["path"] == "/backup/bad.txt"
    assert (out / "good.txt").read_bytes() == b"ok"
    assert len(api.calls) == 2


def test_download_passes_resume_flag(
    tmp_path: Path, cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "out"
    out.mkdir()
    _files, api = _install_fake(
        monkeypatch, [_file("/backup/a.txt")], {"/backup/a.txt": b"hello"}
    )

    result = runner.invoke(
        cli_app, ["--json", "--resume", "download", "/backup/a.txt", str(out)]
    )

    assert result.exit_code == int(ExitCode.SUCCESS), result.output
    assert api.calls[0]["resume"] is True


def test_download_human_output_shows_failure_reason(
    tmp_path: Path, cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """人类可读模式下，失败项必须给出原因，而不是只报数量。"""
    out = tmp_path / "out"
    out.mkdir()
    _install_fake(
        monkeypatch,
        [_file("/backup/bad.txt", fsid=2)],
        {"/backup/bad.txt": b"fail"},
        fail_on={"/backup/bad.txt"},
    )

    result = runner.invoke(cli_app, ["download", "/backup/bad.txt", str(out)])

    assert result.exit_code == int(ExitCode.TRANSFER)
    assert "失败明细" in result.output
    assert "下载失败" in result.output
