"""任务 8.2：本地 S3 兼容网关测试。

覆盖三层：

- 纯函数与存储抽象：路径映射、``Range`` 解析、``AdaptiveBuffer`` /
  ``ConcatStream``、Multipart XML 解析与错误映射；
- 对象与 Multipart 服务在替身百度会话下的行为；
- 网关端到端请求：SigV4 鉴权 → 路由按查询参数分派 → 服务 → 响应，
  并验证 Web 端配置变更在下一次请求立即生效。
"""

from __future__ import annotations

import hashlib
import hmac
import re
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote
from xml.etree import ElementTree

import pytest
from fastapi.testclient import TestClient

from bdm_baidu.download import DownloadInfo
from bdm_baidu.errors import BaiduApiError
from bdm_baidu.files import BaiduFile, OperationResult
from bdm_baidu.upload import UploadResult
from bdm_cli.s3_gateway.app import create_app
from bdm_cli.s3_gateway.config import GatewaySettings
from bdm_cli.s3_gateway.deps import GatewayState
from bdm_cli.s3_gateway.errors import S3Error, to_s3_error
from bdm_cli.s3_gateway.services import multipart_service, object_service
from bdm_cli.s3_gateway.services.object_service import object_path, parent_path, parse_range
from bdm_cli.s3_gateway.services.xml_response import parse_complete_request, parse_delete_request
from bdm_cli.s3_gateway.storage import AdaptiveBuffer, ConcatStream
from bdm_core.errors import ApiCode, BdmError
from bdm_core.timeutil import utcnow

ALGORITHM = "AWS4-HMAC-SHA256"
UNSIGNED_PAYLOAD = "UNSIGNED-PAYLOAD"
URI_SAFE = "-_.~"
AMZ_DATE = "20260101T000000Z"
REGION = "us-east-1"
SERVICE = "s3"
APP_NAME = "baidupan-manager"
BUCKET = "b1"
ACCESS_KEY = "BDMAAAABBBBCCCC"
SECRET_KEY = "secret-key-for-tests"
ROOT_PATH = f"/apps/{APP_NAME}/oss/buckets/{BUCKET}"


# --------------------------------------------------------------------------
# SigV4 客户端签名（与网关服务端算法对应，用于构造合法请求）
# --------------------------------------------------------------------------
def _canonical_query(params: list[tuple[str, str]]) -> str:
    pairs = [(quote(str(k), safe=URI_SAFE), quote(str(v), safe=URI_SAFE)) for k, v in params]
    pairs.sort()
    return "&".join(f"{key}={value}" for key, value in pairs)


def _signing_key(secret_key: str, date: str) -> bytes:
    key = hmac.new(f"AWS4{secret_key}".encode(), date.encode(), hashlib.sha256).digest()
    for message in (REGION, SERVICE, "aws4_request"):
        key = hmac.new(key, message.encode(), hashlib.sha256).digest()
    return key


def _signed_headers(
    method: str,
    path: str,
    *,
    secret_key: str,
    params: list[tuple[str, str]] | None = None,
    payload_hash: str = UNSIGNED_PAYLOAD,
    extra: dict[str, str] | None = None,
    access_key: str = ACCESS_KEY,
    host: str = "testserver",
) -> dict[str, str]:
    """构造带 SigV4 签名的请求头（host 由 HTTP 客户端自动携带）。"""
    extra_headers = {key.lower(): value for key, value in (extra or {}).items()}
    signed = {"host": host, "x-amz-date": AMZ_DATE, **extra_headers}
    names = sorted(signed)
    canonical_headers = "".join(f"{name}:{signed[name]}\n" for name in names)
    canonical_request = "\n".join(
        [
            method,
            path,
            _canonical_query(params or []),
            canonical_headers,
            ";".join(names),
            payload_hash,
        ]
    )
    scope = f"{AMZ_DATE[:8]}/{REGION}/{SERVICE}/aws4_request"
    string_to_sign = "\n".join(
        [ALGORITHM, AMZ_DATE, scope, hashlib.sha256(canonical_request.encode()).hexdigest()]
    )
    signature = hmac.new(
        _signing_key(secret_key, AMZ_DATE[:8]), string_to_sign.encode(), hashlib.sha256
    ).hexdigest()
    return {
        "x-amz-date": AMZ_DATE,
        **extra_headers,
        "authorization": (
            f"{ALGORITHM} Credential={access_key}/{scope}, "
            f"SignedHeaders={';'.join(names)}, Signature={signature}"
        ),
    }


class _SigV4Client:
    """为测试客户端补充 SigV4 签名的薄封装。"""

    def __init__(
        self, client: TestClient, *, access_key: str = ACCESS_KEY, secret_key: str = SECRET_KEY
    ) -> None:
        self._client = client
        self._access_key = access_key
        self._secret_key = secret_key

    def request(
        self,
        method: str,
        path: str,
        *,
        params: list[tuple[str, str]] | None = None,
        body: bytes = b"",
        payload_hash: str = UNSIGNED_PAYLOAD,
        extra: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> Any:
        headers = _signed_headers(
            method,
            path,
            secret_key=self._secret_key,
            params=params,
            payload_hash=payload_hash,
            extra=extra,
            access_key=self._access_key,
        )
        return self._client.request(
            method, path, params=params, content=body, headers=headers, **kwargs
        )


# --------------------------------------------------------------------------
# 替身：控制面与百度会话
# --------------------------------------------------------------------------
class _FakeControl:
    """控制面替身，行为与 ``bdm-web`` 的 CLI S3 接口一致。"""

    def __init__(
        self,
        *,
        buckets: dict[str, bool] | None = None,
        secret_keys: dict[str, str] | None = None,
        permissions: dict[str, list[str]] | None = None,
        authorized_paths: list[str] | None = None,
    ) -> None:
        default_buckets = {BUCKET: True}
        default_keys = {ACCESS_KEY: SECRET_KEY}
        self.buckets = dict(buckets if buckets is not None else default_buckets)
        self.secret_keys = dict(secret_keys if secret_keys is not None else default_keys)
        self.permissions = dict(permissions or {})
        self.authorized_paths = list(
            authorized_paths if authorized_paths is not None else [f"/apps/{APP_NAME}"]
        )
        self.auth_calls: list[str] = []

    def _root(self, name: str) -> str:
        return f"/apps/{APP_NAME}/oss/buckets/{name}"

    def resources(self) -> dict[str, Any]:
        return {
            "buckets": [
                {
                    "name": name,
                    "enabled": enabled,
                    "note": "",
                    "root_path": self._root(name),
                    "created_at": 1_700_000_000,
                }
                for name, enabled in self.buckets.items()
            ],
            "credentials_summary": [
                {
                    "access_key": key,
                    "name": key,
                    "status": "active",
                    "buckets": list(self.permissions.get(key, [])),
                }
                for key in self.secret_keys
            ],
        }

    def auth_context(
        self, *, access_key: str, bucket: str = "", method: str = "", canonical_uri: str = ""
    ) -> dict[str, Any]:
        self.auth_calls.append(access_key)
        if access_key not in self.secret_keys:
            raise BdmError(ApiCode.UNAUTHENTICATED, "S3 凭据无效或已吊销")
        root = ""
        if bucket:
            if not self.buckets.get(bucket):
                raise BdmError(ApiCode.NOT_FOUND, f"Bucket 不存在或已停用：{bucket}")
            allowed = self.permissions.get(access_key) or []
            if allowed and bucket not in allowed:
                raise BdmError(ApiCode.FORBIDDEN, f"凭据无权访问 Bucket：{bucket}")
            root = self._root(bucket)
        return {
            "secret_key": self.secret_keys[access_key],
            "credential_status": "active",
            "bucket_permissions": list(self.permissions.get(access_key, [])),
            "bucket_root_path": root,
            "authorized_paths": list(self.authorized_paths),
        }


class _FakeFiles:
    """百度文件接口替身：内存目录树。"""

    def __init__(self, pan: _FakeBaidu) -> None:
        self._pan = pan

    def stat(self, path: str) -> BaiduFile:
        entry = self._pan.entries.get(path.rstrip("/") or "/")
        if entry is None:
            raise BaiduApiError(-9, f"文件或目录不存在：{path}")
        return entry

    def mkdir(self, path: str, *, exist_ok: bool = False, parents: bool = True) -> int:
        self._pan.mkdirs.append(path)
        self._pan.entries.setdefault(
            path,
            BaiduFile(fsid=1000, filename=path.rsplit("/", 1)[-1], path=path, isdir=True),
        )
        return 1

    def delete(self, paths: Any) -> list[OperationResult]:
        results = []
        for path in paths:
            normalized = path.rstrip("/") or "/"
            if normalized in self._pan.entries or normalized in self._pan.dirs():
                removed = [
                    entry_path
                    for entry_path in list(self._pan.entries)
                    if entry_path == normalized or entry_path.startswith(f"{normalized}/")
                ]
                for entry_path in removed:
                    self._pan.entries.pop(entry_path, None)
                    self._pan.blobs.pop(entry_path, None)
                    self._pan.deleted.append(entry_path)
                if not removed:
                    self._pan.deleted.append(normalized)
                results.append(OperationResult(path=path, errno=0))
            else:
                results.append(OperationResult(path=path, errno=-9))
        return results

    def list_dir(self, path: str = "/", **kwargs: Any) -> list[BaiduFile]:
        normalized = path.rstrip("/") or "/"
        if kwargs.get("recursion"):
            prefix = "" if normalized == "/" else f"{normalized}/"
            return [e for p, e in self._pan.entries.items() if p.startswith(prefix)]
        if normalized != "/" and normalized not in self._pan.dirs():
            raise BaiduApiError(-9, f"目录不存在：{path}")
        children = [e for p, e in self._pan.entries.items() if parent_path(p) == normalized]
        # 真实百度列表会返回子目录条目，此处按目录树补出，保证分隔符语义正确
        for folder in sorted(self._pan.dirs()):
            if folder != normalized and parent_path(folder) == normalized:
                children.append(
                    BaiduFile(
                        fsid=2000,
                        filename=folder.rsplit("/", 1)[-1],
                        path=folder,
                        isdir=True,
                    )
                )
        return children

    def iter_dir(self, path: str = "/", **kwargs: Any) -> Iterator[BaiduFile]:
        yield from self.list_dir(path, **kwargs)

    def iter_all(self, path: str, **kwargs: Any) -> Iterator[BaiduFile]:
        normalized = path.rstrip("/") or "/"
        if normalized != "/" and normalized not in self._pan.dirs():
            raise BaiduApiError(31066, f"文件不存在：{path}")
        if not kwargs.get("recursion", True):
            yield from self.list_dir(path)
            return
        pending = [path]
        while pending:
            current = pending.pop(0)
            page = self.list_dir(current)
            yield from page
            for entry in page:
                if entry.isdir and entry.path:
                    pending.append(entry.path)


class _FakeUpload:
    """上传接口替身：完整读取可回读流两次以验证可重复读取。"""

    def __init__(self, pan: _FakeBaidu) -> None:
        self._pan = pan

    def upload_stream(
        self,
        source: Any,
        remote_path: str,
        size: int,
        *,
        block_size: int | None = None,
        progress: Any = None,
        on_session: Any = None,
        on_part: Any = None,
        rtype: int = 0,
    ) -> UploadResult:
        source.seek(0)
        first = source.read()
        source.seek(0)
        assert source.read() == first, "上传流必须可回读且内容一致"
        assert len(first) == size
        self._pan.uploads.append(
            {"path": remote_path, "data": first, "size": size, "rtype": rtype}
        )
        self._pan.blobs[remote_path] = first
        self._pan.entries[remote_path] = BaiduFile(
            fsid=99,
            filename=remote_path.rsplit("/", 1)[-1],
            path=remote_path,
            isdir=False,
            size=len(first),
            md5=hashlib.md5(first).hexdigest(),
        )
        if on_session is not None:
            on_session("up-fake")
        return UploadResult(path=remote_path, fsid=99, size=len(first))

    def upload_once_stream(
        self,
        source: Any,
        remote_path: str,
        *,
        size: int,
        ondup: str = "fail",
        filename: str = "upload.bin",
    ) -> UploadResult:
        source.seek(0)
        first = source.read()
        source.seek(0)
        assert source.read() == first, "上传流必须可回读且内容一致"
        assert len(first) == size
        self._pan.uploads.append(
            {
                "path": remote_path,
                "data": first,
                "size": size,
                "ondup": ondup,
                "filename": filename,
                "mode": "single",
            }
        )
        self._pan.blobs[remote_path] = first
        self._pan.entries[remote_path] = BaiduFile(
            fsid=99,
            filename=remote_path.rsplit("/", 1)[-1],
            path=remote_path,
            isdir=False,
            size=len(first),
            md5=hashlib.md5(first).hexdigest(),
        )
        return UploadResult(path=remote_path, fsid=99, size=len(first))


class _FakeDownloadResponse:
    """下载响应替身。"""

    def __init__(self, data: bytes, status_code: int = 200) -> None:
        self._data = data
        self.status_code = status_code

    def iter_bytes(self, chunk_size: int = 1024) -> Iterator[bytes]:
        for index in range(0, len(self._data), chunk_size):
            yield self._data[index : index + chunk_size]


class _FakeStream:
    """下载流上下文管理器替身。"""

    def __init__(self, data: bytes) -> None:
        self._response = _FakeDownloadResponse(data)

    def __enter__(self) -> _FakeDownloadResponse:
        return self._response

    def __exit__(self, *_exc: object) -> bool:
        return False


class _FakeDownload:
    """下载接口替身：按 Range 切分内存内容。"""

    def __init__(self, pan: _FakeBaidu) -> None:
        self._pan = pan

    def resolve(self, *, path: str = "", fsid: int = 0) -> DownloadInfo:
        if path not in self._pan.blobs:
            raise BaiduApiError(-9, f"文件不存在：{path}")
        data = self._pan.blobs[path]
        return DownloadInfo(
            fsid=1, path=path, size=len(data), md5=hashlib.md5(data).hexdigest(), dlink="x"
        )

    def open_stream(self, info: DownloadInfo, *, offset: int = 0, length: int | None = None) -> Any:
        data = self._pan.blobs.get(info.path, b"")
        sliced = data[offset:] if length is None else data[offset : offset + length]
        return _FakeStream(sliced)


class _FakeBaidu:
    """百度会话替身，聚合文件 / 上传 / 下载三个子接口。"""

    def __init__(self) -> None:
        self.entries: dict[str, BaiduFile] = {}
        self.blobs: dict[str, bytes] = {}
        self.mkdirs: list[str] = []
        self.deleted: list[str] = []
        self.uploads: list[dict[str, Any]] = []
        self.authorized_paths: list[str] = []
        self.closed = False
        self.files = _FakeFiles(self)
        self.upload = _FakeUpload(self)
        self.download = _FakeDownload(self)

    def add_file(self, path: str, data: bytes, *, mtime: int = 1700000000) -> None:
        self.entries[path] = BaiduFile(
            fsid=len(self.entries) + 1,
            filename=path.rsplit("/", 1)[-1],
            path=path,
            isdir=False,
            size=len(data),
            md5=hashlib.md5(data).hexdigest(),
            mtime=mtime,
        )
        self.blobs[path] = data

    def dirs(self) -> set[str]:
        result = {"/"}
        for path in self.entries:
            parts = path.split("/")
            for index in range(1, len(parts)):
                result.add("/".join(parts[:index]))
        return result

    def execute(self, func: Any) -> Any:
        return func(self)

    def set_authorized_paths(self, paths: list[str], *, persist: bool = False) -> None:
        self.authorized_paths = list(paths)

    def close(self) -> None:
        self.closed = True


# --------------------------------------------------------------------------
# 夹具
# --------------------------------------------------------------------------
class _Gateway:
    """聚合网关测试所需的客户端与替身。"""

    def __init__(
        self,
        client: _SigV4Client,
        raw: TestClient,
        control: _FakeControl,
        baidu: _FakeBaidu,
    ) -> None:
        self.client = client
        self.raw = raw
        self.control = control
        self.baidu = baidu


@pytest.fixture()
def gateway(tmp_path: Path) -> Iterator[_Gateway]:
    """构造注入了替代品的网关应用与测试客户端。"""
    control = _FakeControl()
    baidu = _FakeBaidu()
    spool = tmp_path / "parts"
    spool.mkdir()
    app = create_app(
        settings=GatewaySettings(memory_threshold_mb=1),
        control=control,
        baidu=baidu,
        spool_dir=spool,
    )
    with TestClient(app, raise_server_exceptions=False) as raw:
        yield _Gateway(_SigV4Client(raw), raw, control, baidu)


def _state(tmp_path: Path, baidu: Any, control: Any) -> GatewayState:
    """构造仅用于直调服务的网关状态。"""
    spool = tmp_path / "direct-parts"
    spool.mkdir(exist_ok=True)
    return GatewayState(
        settings=GatewaySettings(),
        control=control,
        baidu=baidu,
        spool_dir=spool,
    )


# --------------------------------------------------------------------------
# 路径映射与 Range
# --------------------------------------------------------------------------
def test_object_path_joins_root_and_key() -> None:
    assert object_path(ROOT_PATH, "a/b.txt") == f"{ROOT_PATH}/a/b.txt"
    assert object_path(ROOT_PATH + "/", "/a.txt") == f"{ROOT_PATH}/a.txt"


def test_parent_path_returns_root_for_top_level() -> None:
    assert parent_path("/a/b/c.txt") == "/a/b"
    assert parent_path("/a.txt") == "/"


def test_gateway_rejects_bucket_root_outside_authorized_paths(gateway: _Gateway) -> None:
    gateway.control.authorized_paths = ["/apps/another-app"]

    resp = gateway.client.request("HEAD", f"/{BUCKET}")

    assert resp.status_code == 403


@pytest.mark.parametrize(
    ("header", "size", "expected"),
    [
        ("bytes=0-3", 10, (0, 4)),
        ("bytes=5-", 10, (5, 5)),
        ("bytes=-3", 10, (7, 3)),
        ("bytes=9-20", 10, (9, 1)),
    ],
)
def test_parse_range_valid(header: str, size: int, expected: tuple[int, int]) -> None:
    assert parse_range(header, size) == expected


def test_parse_range_absent_returns_none() -> None:
    assert parse_range("", 10) is None
    assert parse_range("items=0-1", 10) is None


@pytest.mark.parametrize("header", ["bytes=abc", "bytes=10-12", "bytes=3-1", "bytes=-0"])
def test_parse_range_invalid_raises(header: str) -> None:
    with pytest.raises(S3Error) as excinfo:
        parse_range(header, 10)
    assert excinfo.value.code in {"InvalidArgument", "InvalidRange"}


# --------------------------------------------------------------------------
# 缓冲抽象
# --------------------------------------------------------------------------
def test_adaptive_buffer_stays_in_memory_and_rewinds(tmp_path: Path) -> None:
    buffer = AdaptiveBuffer(threshold_bytes=64, spool_dir=tmp_path)
    buffer.write(b"hello ")
    buffer.write(b"world")
    assert buffer.size == 11
    assert buffer.storage_mode == "memory"
    buffer.rewind()
    assert buffer.read() == b"hello world"
    buffer.close()


def test_adaptive_buffer_spills_over_threshold(tmp_path: Path) -> None:
    buffer = AdaptiveBuffer(threshold_bytes=4, spool_dir=tmp_path)
    buffer.write(b"abcd")
    assert buffer.storage_mode == "memory"
    buffer.write(b"e")
    assert buffer.size == 5
    assert buffer.storage_mode == "spool"
    buffer.rewind()
    assert buffer.read() == b"abcde"
    buffer.close()


def test_concat_stream_reads_across_buffers(tmp_path: Path) -> None:
    first = AdaptiveBuffer(threshold_bytes=64, spool_dir=tmp_path)
    first.write(b"111")
    second = AdaptiveBuffer(threshold_bytes=64, spool_dir=tmp_path)
    second.write(b"222")

    stream = ConcatStream([first, second])
    assert stream.size == 6
    stream.rewind()
    assert stream.read(4) == b"1112"
    assert stream.read() == b"22"
    assert list(stream.iter_blocks(2)) == [b"11", b"12", b"22"]
    stream.close()


# --------------------------------------------------------------------------
# XML 与错误映射
# --------------------------------------------------------------------------
def test_parse_complete_request_reads_parts_in_order() -> None:
    body = (
        b'<CompleteMultipartUpload><Part><PartNumber>1</PartNumber><ETag>"aaa"</ETag></Part>'
        b"<Part><PartNumber>2</PartNumber><ETag>bbb</ETag></Part></CompleteMultipartUpload>"
    )
    assert parse_complete_request(body) == [(1, "aaa"), (2, "bbb")]


def test_parse_complete_request_rejects_malformed_xml() -> None:
    with pytest.raises(S3Error) as excinfo:
        parse_complete_request(b"<CompleteMultipartUpload><Part>")
    assert excinfo.value.code == "MalformedXML"


def test_parse_delete_request_reads_keys_and_quiet_flag() -> None:
    body = (
        b"<Delete>"
        b"<Quiet>true</Quiet>"
        b"<Object><Key>a.txt</Key></Object>"
        b"<Object><Key>dir/b.txt</Key></Object>"
        b"</Delete>"
    )
    assert parse_delete_request(body) == (["a.txt", "dir/b.txt"], True)


def test_parse_delete_request_rejects_malformed_xml() -> None:
    with pytest.raises(S3Error) as excinfo:
        parse_delete_request(b"<Delete><Object>")
    assert excinfo.value.code == "MalformedXML"


def test_composite_etag_uses_part_count() -> None:
    etags = [hashlib.md5(b"aa").hexdigest(), hashlib.md5(b"bb").hexdigest()]
    digest = hashlib.md5(bytes.fromhex(etags[0]) + bytes.fromhex(etags[1])).hexdigest()
    assert multipart_service._composite_etag(etags) == f"{digest}-2"


def test_reap_expired_upload_drops_in_memory_parts(tmp_path: Path) -> None:
    state = _state(tmp_path, _FakeBaidu(), _FakeControl())
    upload_id = multipart_service.create(
        state, bucket=BUCKET, key="expired.bin", root_path=ROOT_PATH
    )
    buffer = AdaptiveBuffer(threshold_bytes=64, spool_dir=state.spool_dir)
    buffer.write(b"chunk")
    multipart_service.store_part(
        state,
        upload_id=upload_id,
        part_number=1,
        buffer=buffer,
        etag=hashlib.md5(b"chunk").hexdigest(),
        sha256_hex=hashlib.sha256(b"chunk").hexdigest(),
    )

    state.uploads[upload_id].expires_at = utcnow() - timedelta(seconds=1)

    assert multipart_service.reap(state) == 1
    assert upload_id not in state.uploads
    assert (upload_id, 1) not in state.parts


def test_to_s3_error_maps_web_codes() -> None:
    not_found = to_s3_error(BdmError(ApiCode.NOT_FOUND, "缺失"))
    assert (not_found.code, not_found.status_code) == ("NoSuchBucket", 404)
    denied = to_s3_error(BdmError(ApiCode.FORBIDDEN, "越权"))
    assert denied.code == "AccessDenied"
    internal = to_s3_error(RuntimeError("boom"))
    assert internal.code == "InternalError"


# --------------------------------------------------------------------------
# 列表服务
# --------------------------------------------------------------------------
def _list_state(tmp_path: Path) -> GatewayState:
    baidu = _FakeBaidu()
    baidu.add_file(f"{ROOT_PATH}/a.txt", b"A")
    baidu.add_file(f"{ROOT_PATH}/dir/b.txt", b"BB")
    baidu.add_file(f"{ROOT_PATH}/dir/c.txt", b"CCC")
    return _state(tmp_path, baidu, _FakeControl())


def test_list_objects_recursive_returns_all_keys(tmp_path: Path) -> None:
    state = _list_state(tmp_path)
    result = object_service.list_objects(state, root_path=ROOT_PATH)
    keys = [item["key"] for item in result["contents"]]
    assert keys == ["a.txt", "dir/", "dir/b.txt", "dir/c.txt"]
    assert result["common_prefixes"] == []
    assert result["is_truncated"] is False


def test_list_objects_recursive_prefers_listall(tmp_path: Path) -> None:
    class _ListAllFiles(_FakeFiles):
        def iter_all(self, path: str, **kwargs: Any) -> Iterator[BaiduFile]:
            assert path == ROOT_PATH
            assert kwargs.get("recursion") is True
            yield BaiduFile(fsid=9, filename="nested", path=f"{ROOT_PATH}/nested", isdir=True)
            yield BaiduFile(fsid=1, filename="top.txt", path=f"{ROOT_PATH}/top.txt", isdir=False)
            yield BaiduFile(
                fsid=2,
                filename="deep.txt",
                path=f"{ROOT_PATH}/nested/deep.txt",
                isdir=False,
            )

        def list_dir(self, path: str = "/", **kwargs: Any) -> list[BaiduFile]:
            raise AssertionError("递归列举命中 listall 成功路径时不应回退到 list_dir")

    baidu = _FakeBaidu()
    baidu.files = _ListAllFiles(baidu)
    state = _state(tmp_path, baidu, _FakeControl())

    result = object_service.list_objects(state, root_path=ROOT_PATH)

    assert [item["key"] for item in result["contents"]] == ["nested/", "nested/deep.txt", "top.txt"]


def test_list_objects_recursive_falls_back_to_walk_dir_on_rate_limit(tmp_path: Path) -> None:
    class _RateLimitedListAllFiles(_FakeFiles):
        def iter_all(self, path: str, **kwargs: Any) -> Iterator[BaiduFile]:
            raise BaiduApiError(31034, "too fast")

    baidu = _FakeBaidu()
    baidu.files = _RateLimitedListAllFiles(baidu)
    baidu.add_file(f"{ROOT_PATH}/top.txt", b"A")
    baidu.add_file(f"{ROOT_PATH}/nested/deep.txt", b"B")
    state = _state(tmp_path, baidu, _FakeControl())

    result = object_service.list_objects(state, root_path=ROOT_PATH)

    assert [item["key"] for item in result["contents"]] == ["nested/", "nested/deep.txt", "top.txt"]


def test_list_objects_delimiter_groups_common_prefixes(tmp_path: Path) -> None:
    state = _list_state(tmp_path)
    result = object_service.list_objects(state, root_path=ROOT_PATH, delimiter="/")
    assert [item["key"] for item in result["contents"]] == ["a.txt", "dir/"]
    assert result["common_prefixes"] == ["dir/"]


def test_list_objects_missing_directory_prefix_returns_empty(tmp_path: Path) -> None:
    state = _list_state(tmp_path)

    result = object_service.list_objects(
        state,
        root_path=ROOT_PATH,
        prefix="missing-dir/",
    )

    assert result == {
        "contents": [],
        "common_prefixes": [],
        "is_truncated": False,
        "next_token": "",
    }


def test_list_objects_non_directory_prefix_matches_files_and_dirs(tmp_path: Path) -> None:
    baidu = _FakeBaidu()
    baidu.add_file(f"{ROOT_PATH}/alpha.txt", b"A")
    baidu.add_file(f"{ROOT_PATH}/alphabet/nested.txt", b"B")
    baidu.add_file(f"{ROOT_PATH}/beta.txt", b"C")
    state = _state(tmp_path, baidu, _FakeControl())

    result = object_service.list_objects(state, root_path=ROOT_PATH, prefix="alph")

    assert [item["key"] for item in result["contents"]] == [
        "alpha.txt",
        "alphabet/",
        "alphabet/nested.txt",
    ]


def test_list_objects_missing_parent_for_non_directory_prefix_returns_empty(tmp_path: Path) -> None:
    state = _list_state(tmp_path)

    result = object_service.list_objects(
        state,
        root_path=ROOT_PATH,
        prefix="missing-dir/file",
    )

    assert result == {
        "contents": [],
        "common_prefixes": [],
        "is_truncated": False,
        "next_token": "",
    }


def test_list_objects_pagination_uses_continuation_token(tmp_path: Path) -> None:
    state = _list_state(tmp_path)
    first = object_service.list_objects(state, root_path=ROOT_PATH, max_keys=1)
    assert first["is_truncated"] is True
    assert [item["key"] for item in first["contents"]] == ["a.txt"]
    assert first["next_token"]

    second = object_service.list_objects(
        state,
        root_path=ROOT_PATH,
        max_keys=2,
        continuation_token=first["next_token"],
    )
    assert [item["key"] for item in second["contents"]] == ["dir/", "dir/b.txt"]


# --------------------------------------------------------------------------
# 端到端：Bucket
# --------------------------------------------------------------------------
def test_list_buckets_filters_by_credential_permission(gateway: _Gateway) -> None:
    gateway.control.buckets = {"b1": True, "b2": True}
    gateway.control.permissions[ACCESS_KEY] = ["b1"]

    resp = gateway.client.request("GET", "/")

    assert resp.status_code == 200
    names = re.findall(r"<Name>([^<]+)</Name>", resp.text)
    assert names == ["b1"]
    # CreationDate 必须为非空 ISO 8601：空字符串会导致 rclone 等 SDK 解析失败
    assert "<CreationDate>2023-11-14T22:13:20.000Z</CreationDate>" in resp.text
    assert resp.headers["x-amz-request-id"]


def test_list_buckets_without_signature_is_denied(gateway: _Gateway) -> None:
    resp = gateway.raw.get("/")
    assert resp.status_code == 403
    assert "<Code>AccessDenied</Code>" in resp.text


def test_signature_mismatch_is_rejected(gateway: _Gateway) -> None:
    signed = _signed_headers("GET", "/", secret_key="wrong-secret")
    resp = gateway.raw.get("/", headers=signed)
    assert resp.status_code == 403
    assert "<Code>SignatureDoesNotMatch</Code>" in resp.text


def test_head_bucket_missing_returns_no_such_bucket(gateway: _Gateway) -> None:
    # HEAD 响应不带响应体，仅以状态码表达错误
    assert gateway.client.request("HEAD", "/absent").status_code == 404


def test_head_bucket_ok(gateway: _Gateway) -> None:
    assert gateway.client.request("HEAD", f"/{BUCKET}").status_code == 200


def test_create_bucket_existing_is_idempotent(gateway: _Gateway) -> None:
    # rclone 等客户端上传前会先调用 CreateBucket；已存在且有权限时须幂等成功
    assert gateway.client.request("PUT", f"/{BUCKET}").status_code == 200


def test_create_bucket_missing_returns_no_such_bucket(gateway: _Gateway) -> None:
    resp = gateway.client.request("PUT", "/absent")
    assert resp.status_code == 404
    assert "<Code>NoSuchBucket</Code>" in resp.text


# --------------------------------------------------------------------------
# 端到端：对象读写
# --------------------------------------------------------------------------
def test_put_object_uploads_to_mapped_path(gateway: _Gateway) -> None:
    payload = b"hello gateway"
    digest = hashlib.md5(payload).hexdigest()
    payload_hash = hashlib.sha256(payload).hexdigest()

    resp = gateway.client.request(
        "PUT",
        f"/{BUCKET}/dir/obj.txt",
        body=payload,
        payload_hash=payload_hash,
        extra={"x-amz-content-sha256": payload_hash},
    )

    assert resp.status_code == 200
    assert resp.headers["ETag"] == f'"{digest}"'
    upload = gateway.baidu.uploads[0]
    assert upload["path"] == f"{ROOT_PATH}/dir/obj.txt"
    assert upload["data"] == payload
    assert upload["rtype"] == 3
    assert gateway.baidu.mkdirs == []


def test_get_object_full_and_range(gateway: _Gateway) -> None:
    gateway.baidu.add_file(f"{ROOT_PATH}/obj.txt", b"0123456789")

    full = gateway.client.request("GET", f"/{BUCKET}/obj.txt")
    assert full.status_code == 200
    assert full.content == b"0123456789"
    assert full.headers["Accept-Ranges"] == "bytes"

    partial = gateway.client.request(
        "GET", f"/{BUCKET}/obj.txt", extra={"range": "bytes=2-5"}
    )
    assert partial.status_code == 206
    assert partial.content == b"2345"
    assert partial.headers["Content-Range"] == "bytes 2-5/10"
    assert partial.headers["Content-Length"] == "4"


def test_head_object_returns_metadata(gateway: _Gateway) -> None:
    gateway.baidu.add_file(f"{ROOT_PATH}/obj.txt", b"abcd", mtime=1700000000)

    resp = gateway.client.request("HEAD", f"/{BUCKET}/obj.txt")

    assert resp.status_code == 200
    assert resp.headers["Content-Length"] == "4"
    assert resp.headers["ETag"] == f'"{hashlib.md5(b"abcd").hexdigest()}"'
    assert resp.headers["Last-Modified"]


def test_head_object_returns_directory_placeholder_metadata(gateway: _Gateway) -> None:
    gateway.baidu.files.mkdir(f"{ROOT_PATH}/dir")

    resp = gateway.client.request("HEAD", f"/{BUCKET}/dir/")

    assert resp.status_code == 200
    assert resp.headers["Content-Length"] == "0"
    assert resp.headers["ETag"] == '"d41d8cd98f00b204e9800998ecf8427e"'


def test_head_object_missing_key_returns_no_such_key(gateway: _Gateway) -> None:
    assert gateway.client.request("HEAD", f"/{BUCKET}/absent.txt").status_code == 404


def test_get_object_returns_empty_body_for_directory_placeholder(gateway: _Gateway) -> None:
    gateway.baidu.files.mkdir(f"{ROOT_PATH}/dir")

    resp = gateway.client.request("GET", f"/{BUCKET}/dir/")

    assert resp.status_code == 200
    assert resp.content == b""
    assert resp.headers["Content-Length"] == "0"


def test_delete_object_is_idempotent(gateway: _Gateway) -> None:
    gateway.baidu.add_file(f"{ROOT_PATH}/obj.txt", b"x")

    assert gateway.client.request("DELETE", f"/{BUCKET}/obj.txt").status_code == 204
    assert gateway.baidu.deleted == [f"{ROOT_PATH}/obj.txt"]
    # 再次删除不存在的对象仍视为成功
    assert gateway.client.request("DELETE", f"/{BUCKET}/obj.txt").status_code == 204


def test_delete_object_accepts_directory_placeholder_key(gateway: _Gateway) -> None:
    gateway.baidu.files.mkdir(f"{ROOT_PATH}/dir")
    gateway.baidu.add_file(f"{ROOT_PATH}/dir/obj.txt", b"x")

    resp = gateway.client.request("DELETE", f"/{BUCKET}/dir/")

    assert resp.status_code == 204
    assert f"{ROOT_PATH}/dir/obj.txt" in gateway.baidu.deleted


def test_delete_objects_endpoint_deletes_multiple_keys(gateway: _Gateway) -> None:
    gateway.baidu.add_file(f"{ROOT_PATH}/a.txt", b"A")
    gateway.baidu.add_file(f"{ROOT_PATH}/dir/b.txt", b"B")
    body = (
        b"<Delete>"
        b"<Object><Key>a.txt</Key></Object>"
        b"<Object><Key>dir/</Key></Object>"
        b"<Object><Key>dir/b.txt</Key></Object>"
        b"<Object><Key>missing.txt</Key></Object>"
        b"</Delete>"
    )
    payload_hash = hashlib.sha256(body).hexdigest()

    resp = gateway.client.request(
        "POST",
        f"/{BUCKET}",
        params=[("delete", "")],
        body=body,
        payload_hash=payload_hash,
        extra={"x-amz-content-sha256": payload_hash},
    )

    assert resp.status_code == 200, resp.text
    assert "<Deleted><Key>a.txt</Key></Deleted>" in resp.text
    assert "<Deleted><Key>dir/</Key></Deleted>" in resp.text
    assert "<Deleted><Key>dir/b.txt</Key></Deleted>" in resp.text
    assert "<Deleted><Key>missing.txt</Key></Deleted>" in resp.text
    assert gateway.baidu.deleted == [f"{ROOT_PATH}/a.txt", f"{ROOT_PATH}/dir/b.txt"]


def test_delete_objects_endpoint_honors_quiet_flag(gateway: _Gateway) -> None:
    gateway.baidu.add_file(f"{ROOT_PATH}/quiet.txt", b"x")
    body = (
        b"<Delete>"
        b"<Quiet>true</Quiet>"
        b"<Object><Key>quiet.txt</Key></Object>"
        b"</Delete>"
    )
    payload_hash = hashlib.sha256(body).hexdigest()

    resp = gateway.client.request(
        "POST",
        f"/{BUCKET}",
        params=[("delete", "")],
        body=body,
        payload_hash=payload_hash,
        extra={"x-amz-content-sha256": payload_hash},
    )

    assert resp.status_code == 200, resp.text
    assert "<DeleteResult" in resp.text
    assert "<Deleted>" not in resp.text


def test_list_objects_v2_endpoint(gateway: _Gateway) -> None:
    gateway.baidu.add_file(f"{ROOT_PATH}/a.txt", b"A")
    gateway.baidu.add_file(f"{ROOT_PATH}/dir/b.txt", b"B")

    resp = gateway.client.request("GET", f"/{BUCKET}", params=[("delimiter", "/")])

    assert resp.status_code == 200
    assert "<Key>a.txt</Key>" in resp.text
    assert "<CommonPrefixes><Prefix>dir/</Prefix></CommonPrefixes>" in resp.text


# --------------------------------------------------------------------------
# 端到端：Multipart
# --------------------------------------------------------------------------
def _start_upload(gateway: _Gateway, key: str = "big.bin") -> str:
    resp = gateway.client.request("POST", f"/{BUCKET}/{key}", params=[("uploads", "")])
    assert resp.status_code == 200, resp.text
    root = ElementTree.fromstring(resp.text)
    return root.findtext("{http://s3.amazonaws.com/doc/2006-03-01/}UploadId") or ""


def test_multipart_full_flow_rebuilds_object(gateway: _Gateway) -> None:
    upload_id = _start_upload(gateway)
    assert upload_id

    part_one, part_two = b"hello ", b"world"
    etag_one = hashlib.md5(part_one).hexdigest()
    etag_two = hashlib.md5(part_two).hexdigest()
    common = [("uploadId", upload_id)]

    first = gateway.client.request(
        "PUT",
        f"/{BUCKET}/big.bin",
        params=[*common, ("partNumber", "1")],
        body=part_one,
    )
    second = gateway.client.request(
        "PUT",
        f"/{BUCKET}/big.bin",
        params=[*common, ("partNumber", "2")],
        body=part_two,
    )
    assert first.status_code == 200 and first.headers["ETag"] == f'"{etag_one}"'
    assert second.status_code == 200 and second.headers["ETag"] == f'"{etag_two}"'

    body = (
        b"<CompleteMultipartUpload>"
        b'<Part><PartNumber>1</PartNumber><ETag>"' + etag_one.encode() + b'"</ETag></Part>'
        b'<Part><PartNumber>2</PartNumber><ETag>"' + etag_two.encode() + b'"</ETag></Part>'
        b"</CompleteMultipartUpload>"
    )
    resp = gateway.client.request(
        "POST", f"/{BUCKET}/big.bin", params=common, body=body
    )

    assert resp.status_code == 200, resp.text
    expected = hashlib.md5(bytes.fromhex(etag_one) + bytes.fromhex(etag_two)).hexdigest()
    assert f'"{expected}-2"' in resp.text
    assert gateway.baidu.uploads[-1]["path"] == f"{ROOT_PATH}/big.bin"
    assert gateway.baidu.uploads[-1]["data"] == part_one + part_two
    assert gateway.baidu.uploads[-1]["rtype"] == 3


def test_multipart_abort_discards_parts(gateway: _Gateway) -> None:
    upload_id = _start_upload(gateway, "temp.bin")
    gateway.client.request(
        "PUT",
        f"/{BUCKET}/temp.bin",
        params=[("uploadId", upload_id), ("partNumber", "1")],
        body=b"chunk",
    )

    aborted = gateway.client.request(
        "DELETE", f"/{BUCKET}/temp.bin", params=[("uploadId", upload_id)]
    )
    assert aborted.status_code == 204

    resp = gateway.client.request(
        "POST",
        f"/{BUCKET}/temp.bin",
        params=[("uploadId", upload_id)],
        body=(
            b"<CompleteMultipartUpload>"
            b'<Part><PartNumber>1</PartNumber><ETag>"x"</ETag></Part>'
            b"</CompleteMultipartUpload>"
        ),
    )
    assert resp.status_code == 404
    assert "<Code>NoSuchUpload</Code>" in resp.text


# --------------------------------------------------------------------------
# 实时配置生效
# --------------------------------------------------------------------------
def test_bucket_disable_takes_effect_on_next_request(gateway: _Gateway) -> None:
    assert gateway.client.request("HEAD", f"/{BUCKET}").status_code == 200

    # 模拟管理员在 bdm-web 停用 Bucket：网关不做任何本地缓存
    gateway.control.buckets[BUCKET] = False

    assert gateway.client.request("HEAD", f"/{BUCKET}").status_code == 404


def test_credential_revocation_takes_effect_on_next_request(gateway: _Gateway) -> None:
    assert gateway.client.request("GET", "/").status_code == 200

    gateway.control.secret_keys.pop(ACCESS_KEY, None)

    resp = gateway.client.request("GET", "/")
    assert resp.status_code == 403
    assert "<Code>InvalidAccessKeyId</Code>" in resp.text
