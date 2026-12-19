"""授权目录前置校验测试。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest

from bdm_cli.baidu_guard import AuthorizedBaiduClient, PathAuthorizer
from bdm_core.errors import ApiCode, BdmError


class _FakeFiles:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def stat(self, path: str) -> dict[str, str]:
        self.calls.append(("stat", path))
        return {"path": path}


class _FakeUpload:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def upload(self, local_path: str, remote_path: str, **kwargs: Any) -> dict[str, str]:
        self.calls.append(("upload", remote_path))
        return {"path": remote_path}


@dataclass(slots=True)
class _FakeInfo:
    path: str


class _FakeDownload:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def resolve(self, *, path: str = "", fsid: int = 0) -> dict[str, str | int]:
        self.calls.append(("resolve", path or str(fsid)))
        return {"path": path, "fsid": fsid}

    def open_stream(self, info: _FakeInfo, **kwargs: Any) -> str:
        self.calls.append(("open_stream", info.path))
        return info.path


class _FakeClient:
    def __init__(self) -> None:
        self.user = object()
        self.files = _FakeFiles()
        self.upload = _FakeUpload()
        self.download = _FakeDownload()


def test_path_authorizer_allows_children_of_authorized_paths() -> None:
    authorizer = PathAuthorizer(["/apps/demo", "/apps/demo/docs"])

    assert authorizer.allows("/apps/demo/file.txt") is True
    assert authorizer.allows("/apps/demo/docs/a.txt") is True
    assert authorizer.allows("/apps/other/a.txt") is False


def test_authorized_client_rejects_out_of_scope_file_access() -> None:
    client = AuthorizedBaiduClient(_FakeClient(), ["/apps/demo"])

    with pytest.raises(BdmError) as excinfo:
        client.files.stat("/apps/other/secret.txt")

    assert excinfo.value.code is ApiCode.FORBIDDEN


def test_authorized_client_rejects_fsid_only_download_resolution() -> None:
    client = AuthorizedBaiduClient(_FakeClient(), ["/apps/demo"])

    with pytest.raises(BdmError) as excinfo:
        client.download.resolve(fsid=123)

    assert excinfo.value.code is ApiCode.FORBIDDEN


def test_authorized_client_passes_allowed_upload() -> None:
    fake = _FakeClient()
    client = AuthorizedBaiduClient(fake, ["/apps/demo"])

    result = client.upload.upload("local.txt", "/apps/demo/a.txt")

    assert result["path"] == "/apps/demo/a.txt"
    assert fake.upload.calls == [("upload", "/apps/demo/a.txt")]
