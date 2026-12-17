"""任务 6：百度文件管理接口与 CLI 文件命令测试。

覆盖三层：

- SDK 层 :class:`bdm_baidu.files.BaiduFileApi` 的请求参数、分页与结果解析。
- CLI 命令层：使用替身会话验证命令行为、退出码与批量操作语义。
- ``--json`` 纯输出隔离：标准输出仅含 JSON 信封，错误一律走标准错误。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from bdm_baidu import files as files_module
from bdm_baidu.errors import BaiduApiError
from bdm_baidu.files import BaiduFile, BaiduFileApi, OperationResult
from bdm_baidu.http import PAN_HOST, BaiduHttp
from bdm_baidu.user import BaiduQuota, BaiduUserInfo
from bdm_cli.commands import files as cli_files
from bdm_cli.main import app as cli_app
from bdm_core.errors import ApiCode, ExitCode

runner = CliRunner()


# --------------------------------------------------------------------------
# SDK：百度文件管理接口
# --------------------------------------------------------------------------
def _files_api(handler: Any) -> BaiduFileApi:
    """构造走 MockTransport 的文件接口，便于断言请求与解析结果。"""
    transport = httpx.MockTransport(handler)
    http = BaiduHttp(base_url=PAN_HOST, client=httpx.Client(transport=transport))
    return BaiduFileApi("token-abc", http=http)


def _entry(fsid: int, name: str, *, isdir: int = 0, size: int = 0) -> dict[str, Any]:
    # 字段名与百度真实响应一致：时间为 server_*（服务端）与 local_*（客户端）
    return {
        "fs_id": fsid,
        "server_filename": name,
        "path": f"/{name}",
        "isdir": isdir,
        "size": size,
        "md5": "d41d8cd98f00b204e9800998ecf8427e",
        "server_ctime": 1_700_000_000,
        "server_mtime": 1_700_000_100,
        "local_ctime": 1_699_999_000,
        "local_mtime": 1_699_999_100,
    }


def test_list_dir_parses_entries_and_sends_params() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(dict(request.url.params))
        return httpx.Response(
            200,
            json={"errno": 0, "list": [_entry(11, "a.txt", size=12), _entry(12, "sub", isdir=1)]},
        )

    items = _files_api(handler).list_dir("/apps", order="size", desc=True)

    assert [i.filename for i in items] == ["a.txt", "sub"]
    assert items[0].isdir is False and items[0].size == 12
    assert items[1].isdir is True
    # server_* 优先于 local_*
    assert items[0].mtime == 1_700_000_100
    assert items[0].ctime == 1_700_000_000
    assert seen["method"] == "list"
    assert seen["dir"] == "/apps"
    assert seen["order"] == "size"
    assert seen["desc"] == "1"


def test_list_dir_rejects_unknown_order() -> None:
    with pytest.raises(ValueError):
        _files_api(lambda _r: httpx.Response(200, json={})).list_dir("/", order="mtime")


def test_iter_dir_paginates_until_short_page(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(files_module, "MAX_PAGE_SIZE", 2)
    total = 5
    starts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        start = int(request.url.params.get("start", "0"))
        starts.append(start)
        window = range(start, min(start + 2, total))
        return httpx.Response(
            200, json={"errno": 0, "list": [_entry(i, f"f{i}") for i in window]}
        )

    names = [f.filename for f in _files_api(handler).iter_dir("/")]

    assert names == ["f0", "f1", "f2", "f3", "f4"]
    assert starts == [0, 2, 4]


def test_list_all_parses_entries_and_cursor() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(dict(request.url.params))
        return httpx.Response(
            200,
            json={
                "errno": 0,
                "has_more": 1,
                "cursor": 23,
                "list": [_entry(41, "deep.txt", size=7)],
            },
        )

    items, has_more, cursor = _files_api(handler).list_all("/apps/demo", start=11, recursion=True)

    assert [item.filename for item in items] == ["deep.txt"]
    assert has_more is True
    assert cursor == 23
    assert seen["method"] == "listall"
    assert seen["path"] == "/apps/demo"
    assert seen["start"] == "11"
    assert seen["recursion"] == "1"


def test_iter_all_uses_cursor_pagination(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(files_module, "MAX_PAGE_SIZE", 2)
    starts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        start = int(request.url.params.get("start", "0"))
        starts.append(start)
        if start == 0:
            return httpx.Response(
                200,
                json={
                    "errno": 0,
                    "has_more": 1,
                    "cursor": 5,
                    "list": [_entry(50, "f0"), _entry(51, "f1")],
                },
            )
        assert start == 5
        return httpx.Response(
            200,
            json={
                "errno": 0,
                "has_more": 0,
                "cursor": 0,
                "list": [_entry(52, "f2")],
            },
        )

    names = [item.filename for item in _files_api(handler).iter_all("/apps/demo")]

    assert names == ["f0", "f1", "f2"]
    assert starts == [0, 5]


def test_search_passes_keyword_category_and_page() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(dict(request.url.params))
        return httpx.Response(200, json={"errno": 0, "list": [_entry(21, "report.pdf")]})

    items = _files_api(handler).search(
        "report", directory="/docs", category=3, page=2, page_size=50
    )

    assert [i.filename for i in items] == ["report.pdf"]
    assert seen["method"] == "search"
    assert seen["key"] == "report"
    assert seen["dir"] == "/docs"
    assert seen["category"] == "3"
    assert seen["page"] == "2"
    assert seen["num"] == "50"


def test_stat_found_and_missing() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"errno": 0, "list": [_entry(31, "note.md")]})

    api = _files_api(handler)
    assert api.stat("/note.md").fsid == 31

    def empty(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"errno": 0, "list": []})

    with pytest.raises(BaiduApiError) as excinfo:
        _files_api(empty).stat("/note.md")
    assert excinfo.value.errno == -9
    assert excinfo.value.exit_code == ExitCode.NOT_FOUND


def test_mkdir_creates_parent_chain() -> None:
    created: list[dict[str, str]] = []
    listed: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            listed.append(request.url.params.get("dir", ""))
            # 列表查询一律返回空目录，模拟各级目录均不存在
            return httpx.Response(200, json={"errno": 0, "list": []})
        created.append(dict(httpx.QueryParams(request.content.decode())))
        return httpx.Response(200, json={"errno": 0, "fsid": 99})

    fsid = _files_api(handler).mkdir("/a/b/c")

    assert [item["path"] for item in created] == ["/a", "/a/b", "/a/b/c"]
    assert all(item["rtype"] == "0" for item in created)
    assert listed == ["/", "/a"]
    assert fsid == 99


def test_mkdir_skips_existing_ancestors() -> None:
    """目录授权下已存在的祖先目录不得重复创建（否则会触发 errno=102）。"""
    created: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            directory = request.url.params.get("dir", "")
            entries = {
                "/": [_entry(1, "apps", isdir=1)],
                "/apps": [_entry(2, "looploop", isdir=1)],
            }.get(directory, [])
            return httpx.Response(200, json={"errno": 0, "list": entries})
        created.append(dict(httpx.QueryParams(request.content.decode()))["path"])
        return httpx.Response(200, json={"errno": 0, "fsid": 55})

    fsid = _files_api(handler).mkdir("/apps/looploop/new")

    assert created == ["/apps/looploop/new"]
    assert fsid == 55


def test_mkdir_skips_apps_root_probe_for_authorized_app_tree() -> None:
    created: list[str] = []
    listed: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            directory = request.url.params.get("dir", "")
            listed.append(directory)
            if directory == "/apps":
                raise AssertionError("不应为了创建应用目录下子路径而探测 /apps")
            entries = {
                "/apps/looploop": [_entry(10, "oss", isdir=1)],
                "/apps/looploop/oss": [_entry(11, "buckets", isdir=1)],
                "/apps/looploop/oss/buckets": [_entry(12, "test", isdir=1)],
            }.get(directory, [])
            return httpx.Response(200, json={"errno": 0, "list": entries})
        created.append(dict(httpx.QueryParams(request.content.decode()))["path"])
        return httpx.Response(200, json={"errno": 0, "fsid": 56})

    fsid = _files_api(handler).mkdir("/apps/looploop/oss/buckets/test/backup")

    assert "/apps" not in listed
    assert listed == ["/apps/looploop", "/apps/looploop/oss", "/apps/looploop/oss/buckets"]
    assert created == ["/apps/looploop/oss/buckets/test/backup"]
    assert fsid == 56


def test_mkdir_parents_false_only_touches_target() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"errno": 0, "fsid": 3})

    assert _files_api(handler).mkdir("/x/y", parents=False) == 3
    assert len(calls) == 1
    assert calls[0].method == "POST"


def test_mkdir_exist_ok_swallows_conflict() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"errno": 0, "list": []})
        return httpx.Response(200, json={"errno": -8, "fsid": 7})

    api = _files_api(handler)
    assert api.mkdir("/exists", exist_ok=True) == 7
    with pytest.raises(BaiduApiError) as excinfo:
        api.mkdir("/exists", exist_ok=False)
    assert excinfo.value.exit_code == ExitCode.CONFLICT


def test_mkdir_exist_ok_reuses_existing_target_without_create() -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url)))
        if request.method == "GET":
            directory = request.url.params.get("dir", "")
            entries = {
                "/": [_entry(1, "apps", isdir=1)],
                "/apps": [_entry(2, "looploop", isdir=1)],
            }.get(directory, [])
            return httpx.Response(200, json={"errno": 0, "list": entries})
        raise AssertionError("exist_ok=True 且目标目录已存在时不应再发起创建请求")

    fsid = _files_api(handler).mkdir("/apps/looploop", exist_ok=True)

    assert fsid == 2
    assert [method for method, _url in calls] == ["GET"]


def test_filemanager_parses_per_path_results() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(dict(request.url.params))
        seen.update(dict(httpx.QueryParams(request.content.decode())))
        return httpx.Response(
            200,
            json={
                "errno": 0,
                "info": [
                    {"path": "/a.txt", "errno": 0},
                    {"path": "/b.txt", "errno": -9, "errmsg": "文件不存在"},
                ],
            },
        )

    results = _files_api(handler).move(["/a.txt", "/b.txt"], "/target", ondup="newcopy")

    assert [r.ok for r in results] == [True, False]
    assert results[1].message == "文件不存在"
    assert seen["method"] == "filemanager"
    assert seen["opera"] == "move"
    assert seen["dst"] == "/target"
    assert seen["ondup"] == "newcopy"
    assert json.loads(seen["filelist"]) == ["/a.txt", "/b.txt"]


def test_filemanager_out_of_scope_errno_is_mapped() -> None:
    """filemanager 操作授权范围之外的路径返回 errno=20020，应映射为权限错误。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"errno": 20020, "info": []})

    with pytest.raises(BaiduApiError) as excinfo:
        _files_api(handler).delete(["/temp/bdm-smoke"])

    assert excinfo.value.errno == 20020
    assert excinfo.value.code == ApiCode.FORBIDDEN
    assert excinfo.value.exit_code == ExitCode.FORBIDDEN
    assert excinfo.value.message == (
        "路径不在允许的访问范围内（删除/移动/复制/重命名仅支持 /apps/{appname} 目录下的文件）"
    )


def test_rename_sends_newname() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(dict(request.url.params))
        seen.update(dict(httpx.QueryParams(request.content.decode())))
        return httpx.Response(200, json={"errno": 0, "info": [{"path": "/old.txt", "errno": 0}]})

    _files_api(handler).rename("/old.txt", "new.txt")

    assert seen["opera"] == "rename"
    assert seen["newname"] == "new.txt"


# --------------------------------------------------------------------------
# CLI：文件命令（以替身会话替换真实百度调用）
# --------------------------------------------------------------------------
class _FakeFiles:
    """最小可用的百度文件接口替身，记录调用并返回预置结果。"""

    def __init__(
        self,
        *,
        listing: dict[str, list[BaiduFile]] | None = None,
        stats: dict[str, BaiduFile] | None = None,
        search_result: list[BaiduFile] | None = None,
        operation: list[OperationResult] | None = None,
    ) -> None:
        self.listing = listing or {}
        self.stats = stats or {}
        self.search_result = search_result or []
        self.operation = operation or []
        self.mkdir_calls: list[str] = []
        self.renames: list[tuple[str, str]] = []
        self.transfers: list[tuple[str, tuple[str, ...], str]] = []

    def list_dir(self, path: str, **_kwargs: Any) -> list[BaiduFile]:
        return list(self.listing.get(path, []))

    def iter_dir(self, path: str, **_kwargs: Any) -> Any:
        yield from self.listing.get(path, [])

    def search(self, _key: str, **_kwargs: Any) -> list[BaiduFile]:
        return list(self.search_result)

    def stat(self, path: str) -> BaiduFile:
        if path in self.stats:
            return self.stats[path]
        raise BaiduApiError(-9, f"文件或目录不存在：{path}")

    def mkdir(self, path: str, **_kwargs: Any) -> int:
        self.mkdir_calls.append(path)
        return 1

    def delete(self, paths: Any) -> list[OperationResult]:
        self.transfers.append(("delete", tuple(paths), ""))
        return list(self.operation)

    def move(self, paths: Any, dest: str, **_kwargs: Any) -> list[OperationResult]:
        self.transfers.append(("move", tuple(paths), dest))
        return list(self.operation)

    def copy(self, paths: Any, dest: str, **_kwargs: Any) -> list[OperationResult]:
        self.transfers.append(("copy", tuple(paths), dest))
        return list(self.operation)

    def rename(self, path: str, newname: str) -> list[OperationResult]:
        self.renames.append((path, newname))
        return list(self.operation)


class _FakeUser:
    """用户信息与容量接口替身。"""

    def __init__(self) -> None:
        self.info = BaiduUserInfo(uk="999", baidu_name="张三", netdisk_name="网盘", vip_type=2)
        self.capacity = BaiduQuota(total=1000, used=250, free=750)

    def uinfo(self) -> BaiduUserInfo:
        return self.info

    def quota(self) -> BaiduQuota:
        return self.capacity


class _FakeClient:
    """聚合文件与用户子接口的百度客户端替身。"""

    def __init__(self, files: _FakeFiles) -> None:
        self.files = files
        self.user = _FakeUser()


@pytest.fixture()
def cli_config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """隔离 CLI 配置目录，避免触碰真实用户目录。"""
    config_dir = tmp_path / "cli-cfg"
    monkeypatch.setenv("BDM_CLI_CONFIG_DIR", str(config_dir))
    monkeypatch.delenv("BDM_SERVER", raising=False)
    return config_dir


def _install_fake(monkeypatch: pytest.MonkeyPatch, files: _FakeFiles) -> _FakeClient:
    """将命令模块中的 :class:`BaiduSession` 替换为桩会话。"""
    client = _FakeClient(files)

    class FakeSession:
        def __init__(self, _context: object) -> None:
            pass

        def execute(self, func: Any) -> Any:
            return func(client)

        def close(self) -> None:
            pass

    monkeypatch.setattr(cli_files, "BaiduSession", FakeSession)
    return client


def _invoke(*args: str) -> Any:
    """以 ``--json`` 模式调用 CLI。"""
    return runner.invoke(cli_app, ["--json", *args])


def test_whoami_json(cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake(monkeypatch, _FakeFiles())

    result = _invoke("whoami")

    assert result.exit_code == int(ExitCode.SUCCESS), result.output
    assert result.stderr == ""
    data = json.loads(result.stdout)["data"]
    assert data["baidu_name"] == "张三"
    assert data["uk"] == "999"


def test_quota_json(cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake(monkeypatch, _FakeFiles())

    result = _invoke("quota")

    assert result.exit_code == int(ExitCode.SUCCESS), result.output
    data = json.loads(result.stdout)["data"]
    assert data["total"] == 1000
    assert data["free"] == 750
    assert data["used_ratio"] == 0.25


def test_ls_json_sorts_dirs_first(cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    listing = {
        "/": [
            BaiduFile(fsid=1, filename="zeta.txt", path="/zeta.txt", isdir=False, size=10),
            BaiduFile(fsid=2, filename="beta", path="/beta", isdir=True),
            BaiduFile(fsid=3, filename="alpha.txt", path="/alpha.txt", isdir=False, size=20),
        ]
    }
    _install_fake(monkeypatch, _FakeFiles(listing=listing))

    result = _invoke("ls", "/")

    assert result.exit_code == int(ExitCode.SUCCESS), result.output
    names = [item["filename"] for item in json.loads(result.stdout)["data"]]
    assert names == ["beta", "alpha.txt", "zeta.txt"]


def test_ls_rejects_unknown_sort(cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake(monkeypatch, _FakeFiles())

    result = _invoke("ls", "/", "--sort", "mtime")

    assert result.exit_code == int(ExitCode.USAGE)
    assert result.stdout == ""


def test_ls_json_applies_limit(cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    listing = {
        "/": [
            BaiduFile(fsid=i, filename=f"f{i}.txt", path=f"/f{i}.txt", isdir=False, size=i)
            for i in range(5)
        ]
    }
    _install_fake(monkeypatch, _FakeFiles(listing=listing))

    result = _invoke("ls", "/", "--limit", "2")

    assert result.exit_code == int(ExitCode.SUCCESS), result.output
    assert len(json.loads(result.stdout)["data"]) == 2


def test_tree_json_is_nested(cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    listing = {
        "/": [BaiduFile(fsid=1, filename="docs", path="/docs", isdir=True)],
        "/docs": [BaiduFile(fsid=2, filename="a.txt", path="/docs/a.txt", isdir=False)],
    }
    _install_fake(monkeypatch, _FakeFiles(listing=listing))

    result = _invoke("tree", "/")

    assert result.exit_code == int(ExitCode.SUCCESS), result.output
    root = json.loads(result.stdout)["data"]
    assert root["path"] == "/"
    assert root["children"][0]["filename"] == "docs"
    assert root["children"][0]["children"][0]["filename"] == "a.txt"


def test_tree_json_respects_depth(cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    listing = {
        "/": [BaiduFile(fsid=1, filename="docs", path="/docs", isdir=True)],
        "/docs": [BaiduFile(fsid=2, filename="a.txt", path="/docs/a.txt", isdir=False)],
    }
    _install_fake(monkeypatch, _FakeFiles(listing=listing))

    result = _invoke("tree", "/", "--depth", "1")

    assert result.exit_code == int(ExitCode.SUCCESS), result.output
    root = json.loads(result.stdout)["data"]
    assert "children" not in root["children"][0]


def test_search_json(cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    found = [BaiduFile(fsid=7, filename="report.pdf", path="/report.pdf", isdir=False, size=5)]
    _install_fake(monkeypatch, _FakeFiles(search_result=found))

    result = _invoke("search", "report", "--dir", "/docs")

    assert result.exit_code == int(ExitCode.SUCCESS), result.output
    assert json.loads(result.stdout)["data"][0]["filename"] == "report.pdf"


def test_stat_json_and_missing_exit_code(
    cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = BaiduFile(fsid=42, filename="note.md", path="/note.md", isdir=False, size=9)
    _install_fake(monkeypatch, _FakeFiles(stats={"/note.md": entry}))

    result = _invoke("stat", "/note.md")
    assert result.exit_code == int(ExitCode.SUCCESS), result.output
    assert json.loads(result.stdout)["data"]["fsid"] == 42

    missing = _invoke("stat", "/absent.md")
    assert missing.exit_code == int(ExitCode.NOT_FOUND)
    assert missing.stdout == ""
    assert "不存在" in missing.stderr


def test_mkdir_json(cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = _FakeFiles()
    _install_fake(monkeypatch, files)

    result = _invoke("mkdir", "/a", "/b")

    assert result.exit_code == int(ExitCode.SUCCESS), result.output
    assert files.mkdir_calls == ["/a", "/b"]
    assert json.loads(result.stdout)["data"]["created"] == ["/a", "/b"]


def test_rm_requires_yes_in_non_interactive(
    cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = BaiduFile(fsid=1, filename="a.txt", path="/a.txt", isdir=False)
    _install_fake(monkeypatch, _FakeFiles(stats={"/a.txt": entry}))

    result = _invoke("rm", "/a.txt")

    assert result.exit_code == int(ExitCode.USAGE)
    assert result.stdout == ""


def test_rm_deletes_with_yes(cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    entry = BaiduFile(fsid=1, filename="a.txt", path="/a.txt", isdir=False)
    files = _FakeFiles(
        stats={"/a.txt": entry},
        operation=[OperationResult(path="/a.txt", errno=0)],
    )
    _install_fake(monkeypatch, files)

    result = _invoke("rm", "/a.txt", "--yes")

    assert result.exit_code == int(ExitCode.SUCCESS), result.output
    assert files.transfers == [("delete", ("/a.txt",), "")]
    assert json.loads(result.stdout)["data"]["deleted"] == ["/a.txt"]


def test_rm_blocks_directory_without_recursive(
    cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = BaiduFile(fsid=2, filename="docs", path="/docs", isdir=True)
    files = _FakeFiles(stats={"/docs": entry})
    _install_fake(monkeypatch, files)

    result = _invoke("rm", "/docs", "--yes")

    assert result.exit_code == int(ExitCode.SUCCESS), result.output
    assert files.transfers == []
    assert json.loads(result.stdout)["data"]["blocked"][0]["path"] == "/docs"


def test_rm_reports_partial_failure_exit_code(
    cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entries = {
        "/a.txt": BaiduFile(fsid=1, filename="a.txt", path="/a.txt", isdir=False),
        "/b.txt": BaiduFile(fsid=2, filename="b.txt", path="/b.txt", isdir=False),
    }
    files = _FakeFiles(
        stats=entries,
        operation=[
            OperationResult(path="/a.txt", errno=0),
            OperationResult(path="/b.txt", errno=-9, message="文件不存在"),
        ],
    )
    _install_fake(monkeypatch, files)

    result = _invoke("rm", "/a.txt", "/b.txt", "--yes")

    assert result.exit_code == int(ExitCode.NOT_FOUND)
    payload = json.loads(result.stdout)["data"]
    assert payload["deleted"] == ["/a.txt"]
    assert payload["failed"][0]["path"] == "/b.txt"


def test_mv_json_passes_ondup(cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = _FakeFiles(operation=[OperationResult(path="/a.txt", errno=0)])
    _install_fake(monkeypatch, files)

    result = _invoke("mv", "/a.txt", "/target", "--ondup", "newcopy")

    assert result.exit_code == int(ExitCode.SUCCESS), result.output
    assert files.transfers == [("move", ("/a.txt",), "/target")]
    assert json.loads(result.stdout)["data"]["moved"] == ["/a.txt"]


def test_mv_rejects_unknown_ondup(cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake(monkeypatch, _FakeFiles())

    result = _invoke("mv", "/a.txt", "/target", "--ondup", "merge")

    assert result.exit_code == int(ExitCode.USAGE)
    assert result.stdout == ""


def test_cp_json(cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = _FakeFiles(operation=[OperationResult(path="/a.txt", errno=0)])
    _install_fake(monkeypatch, files)

    result = _invoke("cp", "/a.txt", "/backup")

    assert result.exit_code == int(ExitCode.SUCCESS), result.output
    assert files.transfers == [("copy", ("/a.txt",), "/backup")]
    assert json.loads(result.stdout)["data"]["copied"] == ["/a.txt"]


def test_rename_json(cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = _FakeFiles(operation=[OperationResult(path="/old.txt", errno=0)])
    _install_fake(monkeypatch, files)

    result = _invoke("rename", "/old.txt", "new.txt")

    assert result.exit_code == int(ExitCode.SUCCESS), result.output
    assert files.renames == [("/old.txt", "new.txt")]
    assert json.loads(result.stdout)["data"]["renamed"] == ["/old.txt"]


def test_rename_rejects_slash(cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake(monkeypatch, _FakeFiles())

    result = _invoke("rename", "/old.txt", "sub/new.txt")

    assert result.exit_code == int(ExitCode.USAGE)
    assert result.stdout == ""
