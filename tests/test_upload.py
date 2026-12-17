"""任务 7：上传接口与 `upload` 命令测试。

覆盖 SDK 分片上传流程（预上传 → 分片 → 创建）、断点续传跳过已完成分片，
以及 CLI 冲突策略、目录递归、失败隔离、退出码与 ``--json`` 输出隔离。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from bdm_baidu.errors import BaiduApiError
from bdm_baidu.files import BaiduFile, OperationResult
from bdm_baidu.http import PAN_HOST, BaiduHttp
from bdm_baidu.upload import (
    EMPTY_BLOCK_MD5,
    PCS_HOST,
    BaiduUploadApi,
    UploadResult,
)
from bdm_cli.commands import upload as cli_upload
from bdm_cli.main import app as cli_app
from bdm_cli.transfer import UploadTask, UploadTaskStore, task_key
from bdm_core.errors import ApiCode, BdmError, ExitCode

runner = CliRunner()


# --------------------------------------------------------------------------
# SDK：分片上传
# --------------------------------------------------------------------------
def _upload_api(pan: Any, pcs: Any, *, block_size: int = 4) -> BaiduUploadApi:
    """构造同时注入网盘与分片客户端的上传接口。"""
    pan_http = BaiduHttp(base_url=PAN_HOST, client=httpx.Client(transport=httpx.MockTransport(pan)))
    pcs_http = BaiduHttp(base_url=PCS_HOST, client=httpx.Client(transport=httpx.MockTransport(pcs)))
    return BaiduUploadApi("token-abc", http=pan_http, pcs_http=pcs_http, block_size=block_size)


def test_block_md5s_splits_by_block_size(tmp_path: Path) -> None:
    target = tmp_path / "data.bin"
    target.write_bytes(b"AAAABBBBCC")

    api = _upload_api(lambda _r: httpx.Response(200, json={}), lambda _r: httpx.Response(200))

    digests = api.block_md5s(target, block_size=4)

    assert len(digests) == 3  # 4 + 4 + 2
    assert digests[0] == _md5(b"AAAA")
    assert digests[2] == _md5(b"CC")


def test_block_md5s_empty_file(tmp_path: Path) -> None:
    target = tmp_path / "empty.bin"
    target.write_bytes(b"")
    api = _upload_api(lambda _r: httpx.Response(200, json={}), lambda _r: httpx.Response(200))

    assert api.block_md5s(target, block_size=4) == [EMPTY_BLOCK_MD5]


def _md5(data: bytes) -> str:
    import hashlib

    return hashlib.md5(data).hexdigest()


def test_precreate_parses_uploadid_and_missing_blocks() -> None:
    seen: dict[str, str] = {}

    def pan(request: httpx.Request) -> httpx.Response:
        seen.update(dict(request.url.params))
        body = dict(httpx.QueryParams(request.content.decode()))
        seen["rtype"] = body["rtype"]
        seen["block_list"] = body["block_list"]
        return httpx.Response(
            200,
            json={"errno": 0, "path": "/dst/a.bin", "uploadid": "up-9", "block_list": [1]},
        )

    api = _upload_api(pan, lambda _r: httpx.Response(200, json={}))
    result = api.precreate("/dst/a.bin", 10, ["m0", "m1"])

    assert seen["method"] == "precreate"
    assert seen["rtype"] == "0"
    assert json.loads(seen["block_list"]) == ["m0", "m1"]
    assert result.uploadid == "up-9"
    assert result.block_list == [1]


def test_precreate_defaults_to_all_blocks_when_absent() -> None:
    def pan(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"errno": 0, "uploadid": "up-1"})

    api = _upload_api(pan, lambda _r: httpx.Response(200, json={}))
    assert api.precreate("/a", 10, ["m0", "m1", "m2"]).block_list == [0, 1, 2]


def test_baidu_http_retries_transport_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = 0

    def pan(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise httpx.ConnectError("temporary upstream failure", request=request)
        return httpx.Response(200, json={"errno": 0})

    monkeypatch.setattr("bdm_baidu.http.time.sleep", lambda _seconds: None)
    http = BaiduHttp(base_url=PAN_HOST, client=httpx.Client(transport=httpx.MockTransport(pan)))

    response = http.post("/rest/2.0/xpan/file", params={"method": "precreate"})

    assert response.status_code == 200
    assert attempts == 3


def test_baidu_http_retries_retryable_5xx(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = 0

    def pan(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            return httpx.Response(503, json={"error_msg": "busy"})
        return httpx.Response(200, json={"errno": 0, "uploadid": "up-1", "block_list": [0]})

    monkeypatch.setattr("bdm_baidu.http.time.sleep", lambda _seconds: None)
    api = _upload_api(pan, lambda _r: httpx.Response(200, json={"errno": 0, "md5": "x"}))

    result = api.precreate("/dst/a.bin", 5, ["m0"], rtype=3)

    assert result.uploadid == "up-1"
    assert attempts == 3


def test_upload_slice_sends_partseq_and_returns_md5() -> None:
    seen: dict[str, Any] = {}

    def pcs(request: httpx.Request) -> httpx.Response:
        seen["params"] = dict(request.url.params)
        seen["body"] = request.read()
        return httpx.Response(200, json={"errno": 0, "md5": "slice-md5"})

    api = _upload_api(lambda _r: httpx.Response(200, json={}), pcs)
    digest = api.upload_slice("/dst/a.bin", "up-1", 2, b"BLOCK")

    assert seen["params"]["method"] == "upload"
    assert seen["params"]["partseq"] == "2"
    assert seen["params"]["uploadid"] == "up-1"
    assert b"BLOCK" in seen["body"]
    assert digest == "slice-md5"


def test_upload_once_stream_sends_ondup_and_file() -> None:
    seen: dict[str, Any] = {}

    def pcs(request: httpx.Request) -> httpx.Response:
        seen["params"] = dict(request.url.params)
        seen["host"] = request.url.host
        seen["body"] = request.read()
        return httpx.Response(
            200,
            json={"errno": 0, "path": "/dst/a.bin", "fs_id": 7, "size": 5, "md5": "m"},
        )

    api = _upload_api(lambda _r: httpx.Response(200, json={}), pcs)
    from io import BytesIO

    result = api.upload_once_stream(
        BytesIO(b"hello"),
        "/dst/a.bin",
        size=5,
        ondup="overwrite",
        filename="a.bin",
    )

    assert seen["params"]["method"] == "upload"
    assert seen["params"]["path"] == "/dst/a.bin"
    assert seen["params"]["ondup"] == "overwrite"
    assert seen["host"] == "c.pcs.baidu.com"
    assert b'filename="a.bin"' in seen["body"]
    assert b"hello" in seen["body"]
    assert result.path == "/dst/a.bin"
    assert result.fsid == 7
    assert result.md5 == "m"


def test_upload_once_stream_falls_back_to_next_host_on_503() -> None:
    seen_hosts: list[str] = []

    def pcs(request: httpx.Request) -> httpx.Response:
        seen_hosts.append(str(request.url.host))
        if request.url.host == "c.pcs.baidu.com":
            return httpx.Response(503, json={"error_msg": "busy"})
        return httpx.Response(
            200,
            json={"errno": 0, "path": "/dst/a.bin", "fs_id": 8, "size": 5, "md5": "n"},
        )

    api = _upload_api(lambda _r: httpx.Response(200, json={}), pcs)
    from io import BytesIO

    result = api.upload_once_stream(
        BytesIO(b"hello"),
        "/dst/a.bin",
        size=5,
        ondup="overwrite",
        filename="a.bin",
    )

    assert seen_hosts[:4] == [
        "c.pcs.baidu.com",
        "c.pcs.baidu.com",
        "c.pcs.baidu.com",
        "c3.pcs.baidu.com",
    ]
    assert result.fsid == 8
    assert result.md5 == "n"


def test_upload_runs_full_flow(tmp_path: Path) -> None:
    source = tmp_path / "a.bin"
    source.write_bytes(b"AAAABBBBCC")
    slices: list[str] = []
    session_ids: list[str] = []
    parts: list[int] = []
    progress: list[int] = []

    seen: dict[str, str] = {}

    def pan(request: httpx.Request) -> httpx.Response:
        method = dict(request.url.params)["method"]
        body = dict(httpx.QueryParams(request.content.decode()))
        seen[method] = body["rtype"]
        if method == "precreate":
            return httpx.Response(
                200, json={"errno": 0, "uploadid": "up-1", "block_list": [0, 1, 2]}
            )
        return httpx.Response(
            200, json={"errno": 0, "path": "/dst/a.bin", "fsid": 88, "size": 10}
        )

    def pcs(request: httpx.Request) -> httpx.Response:
        slices.append(dict(request.url.params)["partseq"])
        return httpx.Response(200, json={"errno": 0, "md5": "x"})

    api = _upload_api(pan, pcs, block_size=4)
    result = api.upload(
        source,
        "/dst/a.bin",
        progress=progress.append,
        on_session=session_ids.append,
        on_part=parts.append,
    )

    assert slices == ["0", "1", "2"]
    assert session_ids == ["up-1"]
    assert parts == [0, 1, 2]
    assert progress == [4, 4, 2]
    assert seen == {"precreate": "0", "create": "0"}
    assert result.fsid == 88
    assert result.uploaded_blocks == 3
    assert result.skipped_blocks == 0


def test_upload_stream_passes_overwrite_rtype() -> None:
    seen: dict[str, str] = {}

    def pan(request: httpx.Request) -> httpx.Response:
        method = dict(request.url.params)["method"]
        body = dict(httpx.QueryParams(request.content.decode()))
        seen[method] = body["rtype"]
        if method == "precreate":
            return httpx.Response(200, json={"errno": 0, "uploadid": "up-1", "block_list": [0]})
        return httpx.Response(200, json={"errno": 0, "path": "/dst/a.bin", "fsid": 88, "size": 5})

    api = _upload_api(pan, lambda _r: httpx.Response(200, json={"errno": 0, "md5": "x"}))
    from io import BytesIO

    result = api.upload_stream(BytesIO(b"hello"), "/dst/a.bin", 5, rtype=3)

    assert seen == {"precreate": "3", "create": "3"}
    assert result.fsid == 88


def test_upload_stream_recovers_when_precreate_temporarily_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = 0

    def pan(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        method = dict(request.url.params)["method"]
        if method == "precreate":
            attempts += 1
            if attempts == 1:
                raise httpx.ReadTimeout("temporary timeout", request=request)
            return httpx.Response(200, json={"errno": 0, "uploadid": "up-1", "block_list": [0]})
        return httpx.Response(200, json={"errno": 0, "path": "/dst/a.bin", "fsid": 88, "size": 5})

    monkeypatch.setattr("bdm_baidu.http.time.sleep", lambda _seconds: None)
    api = _upload_api(pan, lambda _r: httpx.Response(200, json={"errno": 0, "md5": "x"}))
    from io import BytesIO

    result = api.upload_stream(BytesIO(b"hello"), "/dst/a.bin", 5, rtype=3)

    assert attempts == 2
    assert result.fsid == 88


def test_precreate_applies_longer_backoff_for_rate_limited_errnos(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = 0
    sleeps: list[float] = []

    def pan(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            return httpx.Response(200, json={"errno": 31034, "errmsg": "too fast"})
        return httpx.Response(200, json={"errno": 0, "uploadid": "up-1", "block_list": [0]})

    monkeypatch.setattr("bdm_baidu.http.time.sleep", lambda _seconds: None)
    monkeypatch.setattr("bdm_baidu.upload.time.sleep", lambda seconds: sleeps.append(seconds))
    api = _upload_api(pan, lambda _r: httpx.Response(200, json={"errno": 0, "md5": "x"}))

    result = api.precreate("/dst/a.bin", 5, ["m0"], rtype=3)

    assert result.uploadid == "up-1"
    assert attempts == 3
    assert sleeps == [2.0, 5.0]


def test_precreate_applies_longer_backoff_for_errno_20012(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = 0
    sleeps: list[float] = []

    def pan(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts < 4:
            return httpx.Response(200, json={"errno": 20012, "errmsg": "rate limited"})
        return httpx.Response(200, json={"errno": 0, "uploadid": "up-1", "block_list": [0]})

    monkeypatch.setattr("bdm_baidu.http.time.sleep", lambda _seconds: None)
    monkeypatch.setattr("bdm_baidu.upload.time.sleep", lambda seconds: sleeps.append(seconds))
    api = _upload_api(pan, lambda _r: httpx.Response(200, json={"errno": 0, "md5": "x"}))

    result = api.precreate("/dst/a.bin", 5, ["m0"], rtype=3)

    assert result.uploadid == "up-1"
    assert attempts == 4
    assert sleeps == [2.0, 5.0, 10.0]


def test_upload_slice_applies_longer_backoff_for_system_busy_errno(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = 0
    sleeps: list[float] = []

    def pcs(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            return httpx.Response(200, json={"errno": 20033, "errmsg": "system busy"})
        return httpx.Response(200, json={"errno": 0, "md5": "slice-md5"})

    monkeypatch.setattr("bdm_baidu.upload.time.sleep", lambda seconds: sleeps.append(seconds))
    api = _upload_api(lambda _r: httpx.Response(200, json={}), pcs)

    digest = api.upload_slice("/dst/a.bin", "up-1", 0, b"BLOCK")

    assert digest == "slice-md5"
    assert attempts == 3
    assert sleeps == [3.0, 6.0]


def test_upload_resume_skips_done_parts(tmp_path: Path) -> None:
    source = tmp_path / "a.bin"
    source.write_bytes(b"AAAABBBBCC")
    methods: list[str] = []
    slices: list[str] = []

    def pan(request: httpx.Request) -> httpx.Response:
        methods.append(dict(request.url.params)["method"])
        return httpx.Response(200, json={"errno": 0, "fsid": 1, "size": 10})

    def pcs(request: httpx.Request) -> httpx.Response:
        slices.append(dict(request.url.params)["partseq"])
        return httpx.Response(200, json={"errno": 0, "md5": "x"})

    api = _upload_api(pan, pcs, block_size=4)
    result = api.upload(source, "/dst/a.bin", uploadid="up-keep", done_parts=[0, 2])

    assert "precreate" not in methods  # 复用会话，不再预上传
    assert slices == ["1"]  # 仅补传缺失分片
    assert result.uploaded_blocks == 1
    assert result.skipped_blocks == 2


# --------------------------------------------------------------------------
# CLI：upload 命令（以替身会话替换真实百度调用）
# --------------------------------------------------------------------------
class _FakeTransferFiles:
    """上传命令所需的文件接口替身。"""

    def __init__(self, existing: set[str] | None = None) -> None:
        self.existing = set(existing or ())
        self.mkdirs: list[str] = []
        self.deletes: list[str] = []

    def stat(self, path: str) -> BaiduFile:
        if path in self.existing:
            return BaiduFile(fsid=1, filename=path.rsplit("/", 1)[-1], path=path, isdir=False)
        raise BaiduApiError(-9, f"文件或目录不存在：{path}")

    def mkdir(self, path: str, **_kwargs: Any) -> int:
        self.mkdirs.append(path)
        return 1

    def delete(self, paths: Any) -> list[OperationResult]:
        self.deletes.extend(paths)
        return [OperationResult(path=path, errno=0) for path in paths]


class _FakeUploadApi:
    """上传接口替身：记录调用并可按文件注入失败。"""

    def __init__(self, *, fail_on: set[str] | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail_on = fail_on or set()
        self.block_size = 4

    def upload(
        self,
        local_path: Any,
        remote_path: str,
        *,
        progress: Any = None,
        on_session: Any = None,
        on_part: Any = None,
        uploadid: str = "",
        done_parts: Any = (),
        block_size: int | None = None,
    ) -> UploadResult:
        key = str(local_path)
        self.calls.append(
            {
                "local": key,
                "remote": remote_path,
                "uploadid": uploadid,
                "done_parts": list(done_parts),
            }
        )
        if key in self.fail_on:
            raise BdmError(ApiCode.INTERNAL_ERROR, "上传失败")
        size = Path(local_path).stat().st_size
        if on_session is not None:
            on_session("up-fake")
        if progress is not None:
            progress(size)
        if on_part is not None:
            on_part(0)
        return UploadResult(path=remote_path, fsid=1, size=size)


class _FakeClient:
    """聚合文件与上传子接口的客户端替身。"""

    def __init__(self, files: _FakeTransferFiles, upload: _FakeUploadApi) -> None:
        self.files = files
        self.upload = upload


@pytest.fixture()
def cli_config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """隔离 CLI 配置目录。"""
    config_dir = tmp_path / "cli-cfg"
    monkeypatch.setenv("BDM_CLI_CONFIG_DIR", str(config_dir))
    monkeypatch.delenv("BDM_SERVER", raising=False)
    return config_dir


def _install_fake(
    monkeypatch: pytest.MonkeyPatch,
    *,
    existing: set[str] | None = None,
    fail_on: set[str] | None = None,
) -> tuple[_FakeTransferFiles, _FakeUploadApi]:
    """替换命令模块中的 BaiduSession，返回可断言的替身。"""
    files = _FakeTransferFiles(existing)
    upload_api = _FakeUploadApi(fail_on=fail_on)
    client = _FakeClient(files, upload_api)

    class FakeSession:
        def __init__(self, _context: object) -> None:
            pass

        def client(self) -> _FakeClient:
            return client

        def execute(self, func: Any) -> Any:
            return func(client)

        def close(self) -> None:
            pass

    monkeypatch.setattr(cli_upload, "BaiduSession", FakeSession)
    return files, upload_api


def _invoke(*args: str) -> Any:
    return runner.invoke(cli_app, ["--json", *args])


def test_upload_single_file_success(
    tmp_path: Path, cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "a.txt"
    source.write_text("hello", encoding="utf-8")
    _files, upload_api = _install_fake(monkeypatch)

    result = _invoke("upload", str(source), "/dst")

    assert result.exit_code == int(ExitCode.SUCCESS), result.output
    assert result.stderr == ""
    assert upload_api.calls[0]["remote"] == "/dst/a.txt"
    payload = json.loads(result.stdout)["data"]
    assert payload["uploaded"][0]["path"] == "/dst/a.txt"
    assert payload["failed"] == []


def test_upload_delegates_target_dir_creation_to_sdk(
    tmp_path: Path, cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """目录创建统一交给 SDK，由 SDK 跳过已存在层级以避免 errno=102。"""
    source = tmp_path / "a.txt"
    source.write_text("hello", encoding="utf-8")
    files, upload_api = _install_fake(monkeypatch, existing={"/apps", "/apps/looploop"})

    result = _invoke("upload", str(source), "/apps/looploop")

    assert result.exit_code == int(ExitCode.SUCCESS), result.output
    assert files.mkdirs == ["/apps/looploop"]
    assert upload_api.calls[0]["remote"] == "/apps/looploop/a.txt"


def test_upload_conflict_fail_exit_code(
    tmp_path: Path, cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "a.txt"
    source.write_text("hello", encoding="utf-8")
    _install_fake(monkeypatch, existing={"/dst/a.txt"})

    result = _invoke("upload", str(source), "/dst")

    assert result.exit_code == int(ExitCode.CONFLICT)
    payload = json.loads(result.stdout)["data"]
    assert payload["uploaded"] == []
    assert "已存在" in payload["failed"][0]["message"]


def test_upload_overwrite_deletes_existing(
    tmp_path: Path, cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "a.txt"
    source.write_text("hello", encoding="utf-8")
    files, upload_api = _install_fake(monkeypatch, existing={"/dst/a.txt"})

    result = runner.invoke(
        cli_app, ["--json", "--overwrite", "upload", str(source), "/dst"]
    )

    assert result.exit_code == int(ExitCode.SUCCESS), result.output
    assert files.deletes == ["/dst/a.txt"]
    assert upload_api.calls[0]["remote"] == "/dst/a.txt"


def test_upload_rename_picks_available_name(
    tmp_path: Path, cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "a.txt"
    source.write_text("hello", encoding="utf-8")
    _files, upload_api = _install_fake(monkeypatch, existing={"/dst/a.txt"})

    result = _invoke("upload", str(source), "/dst", "--ondup", "rename")

    assert result.exit_code == int(ExitCode.SUCCESS), result.output
    assert upload_api.calls[0]["remote"] == "/dst/a (1).txt"


def test_upload_directory_requires_recursive(
    tmp_path: Path, cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "data"
    folder.mkdir()
    (folder / "a.txt").write_text("x", encoding="utf-8")
    _install_fake(monkeypatch)

    result = _invoke("upload", str(folder), "/dst")

    assert result.exit_code == int(ExitCode.USAGE)
    assert result.stdout == ""


def test_upload_directory_recursive_keeps_structure(
    tmp_path: Path, cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "data"
    (folder / "sub").mkdir(parents=True)
    (folder / "a.txt").write_text("x", encoding="utf-8")
    (folder / "sub" / "b.txt").write_text("y", encoding="utf-8")
    _files, upload_api = _install_fake(monkeypatch)

    result = _invoke("upload", str(folder), "/dst", "--recursive")

    assert result.exit_code == int(ExitCode.SUCCESS), result.output
    remotes = sorted(call["remote"] for call in upload_api.calls)
    assert remotes == ["/dst/data/a.txt", "/dst/data/sub/b.txt"]


def test_upload_partial_failure_does_not_block_others(
    tmp_path: Path, cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    good = tmp_path / "good.txt"
    bad = tmp_path / "bad.txt"
    good.write_text("ok", encoding="utf-8")
    bad.write_text("fail", encoding="utf-8")
    _install_fake(monkeypatch, fail_on={str(bad)})

    result = _invoke("upload", str(good), str(bad), "/dst")

    assert result.exit_code == int(ExitCode.TRANSFER)
    payload = json.loads(result.stdout)["data"]
    assert [item["path"] for item in payload["uploaded"]] == ["/dst/good.txt"]
    assert payload["failed"][0]["local"] == str(bad)


def test_upload_human_output_shows_failure_reason(
    tmp_path: Path, cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """人类可读模式下，失败项必须给出原因，而不是只报数量。"""
    bad = tmp_path / "bad.txt"
    bad.write_text("fail", encoding="utf-8")
    _install_fake(monkeypatch, fail_on={str(bad)})

    result = runner.invoke(cli_app, ["upload", str(bad), "/dst"])

    assert result.exit_code == int(ExitCode.TRANSFER)
    assert "失败明细" in result.output
    assert "上传失败" in result.output


def test_upload_resume_reuses_task_state(
    tmp_path: Path, cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "big.bin"
    source.write_bytes(b"AAAABBBBCC")
    _files, upload_api = _install_fake(monkeypatch)

    store = UploadTaskStore(cli_config_dir)
    stat = source.stat()
    store.save(
        task_key(source, "/dst/big.bin"),
        UploadTask(
            local_path=str(source),
            size=stat.st_size,
            mtime=int(stat.st_mtime),
            remote_path="/dst/big.bin",
            uploadid="up-resume",
            block_size=4,
            done_parts=[0, 2],
            created_at=int(time.time()),
        ),
    )

    result = _invoke("--resume", "upload", str(source), "/dst")

    assert result.exit_code == int(ExitCode.SUCCESS), result.output
    assert upload_api.calls[0]["uploadid"] == "up-resume"
    assert upload_api.calls[0]["done_parts"] == [0, 2]
    # 完成后清理任务状态
    assert store.load(task_key(source, "/dst/big.bin")) is None


def test_upload_missing_local_path(
    tmp_path: Path, cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fake(monkeypatch)

    result = _invoke("upload", str(tmp_path / "absent.txt"), "/dst")

    assert result.exit_code == int(ExitCode.NOT_FOUND)
    assert result.stdout == ""
