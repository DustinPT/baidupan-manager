"""S3 XML 响应构造（S3 兼容网关设计 10、14.2）。

集中构造各接口的标准 XML 响应体，保证与常见 S3 SDK 的解析预期一致。
"""

from __future__ import annotations

import xml.sax.saxutils as saxutils
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from xml.etree import ElementTree

from starlette.responses import Response

# S3 XML 命名空间
S3_NAMESPACE = "http://s3.amazonaws.com/doc/2006-03-01/"
XML_CONTENT_TYPE = "application/xml"


def xml_response(
    body: str, *, status_code: int = 200, headers: dict[str, str] | None = None
) -> Response:
    """构造 XML 响应。"""
    return Response(
        content=body,
        status_code=status_code,
        media_type=XML_CONTENT_TYPE,
        headers=headers,
    )


def iso8601(value: datetime) -> str:
    """将 UTC 时间格式化为 S3 要求的 ISO 8601 形态。"""
    return value.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _escape(value: object) -> str:
    """转义 XML 特殊字符。"""
    return saxutils.escape(str(value))


def _bucket_creation_date(bucket: dict) -> str:
    """返回 Bucket 创建时间的 ISO 8601 形态。

    ``created_at`` 由 ``bdm-web`` 以 Unix 秒返回；缺失或非法时回退到 Unix 纪元，
    以满足 S3 SDK 对非空时间字符串的解析要求。
    """
    value = bucket.get("created_at")
    if isinstance(value, bool):
        pass
    elif isinstance(value, (int, float)) and value > 0:
        return iso8601(datetime.fromtimestamp(int(value), tz=UTC))
    elif isinstance(value, str) and value:
        return value
    return "1970-01-01T00:00:00.000Z"


def list_buckets_xml(buckets: Sequence[dict], *, owner_id: str, owner_name: str) -> str:
    """构造 ``ListBuckets`` 响应。"""
    items = "".join(
        "<Bucket>"
        f"<Name>{_escape(bucket.get('name', ''))}</Name>"
        f"<CreationDate>{_escape(_bucket_creation_date(bucket))}</CreationDate>"
        "</Bucket>"
        for bucket in buckets
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<ListAllMyBucketsResult xmlns="{S3_NAMESPACE}">'
        f"<Owner><ID>{_escape(owner_id)}</ID><DisplayName>{_escape(owner_name)}</DisplayName></Owner>"
        f"<Buckets>{items}</Buckets>"
        "</ListAllMyBucketsResult>"
    )


def list_objects_xml(
    *,
    bucket: str,
    prefix: str,
    delimiter: str,
    max_keys: int,
    contents: Sequence[dict],
    common_prefixes: Iterable[str],
    is_truncated: bool,
    next_token: str = "",
) -> str:
    """构造 ``ListObjectsV2`` 响应。"""
    body = [
        '<?xml version="1.0" encoding="UTF-8"?>\n',
        f'<ListBucketResult xmlns="{S3_NAMESPACE}">',
        f"<Name>{_escape(bucket)}</Name>",
        f"<Prefix>{_escape(prefix)}</Prefix>",
        f"<Delimiter>{_escape(delimiter)}</Delimiter>" if delimiter else "<Delimiter/>",
        f"<MaxKeys>{max_keys}</MaxKeys>",
        f"<KeyCount>{len(contents)}</KeyCount>",
        f"<IsTruncated>{'true' if is_truncated else 'false'}</IsTruncated>",
    ]
    if next_token:
        body.append(f"<NextContinuationToken>{_escape(next_token)}</NextContinuationToken>")
    for item in contents:
        body.append(
            "<Contents>"
            f"<Key>{_escape(item.get('key', ''))}</Key>"
            f"<LastModified>{_escape(item.get('last_modified', ''))}</LastModified>"
            f'<ETag>"{_escape(item.get("etag", ""))}"</ETag>'
            f"<Size>{int(item.get('size') or 0)}</Size>"
            "<StorageClass>STANDARD</StorageClass>"
            "</Contents>"
        )
    for prefix in common_prefixes:
        body.append(f"<CommonPrefixes><Prefix>{_escape(prefix)}</Prefix></CommonPrefixes>")
    body.append("</ListBucketResult>")
    return "".join(body)


def initiate_multipart_xml(bucket: str, key: str, upload_id: str) -> str:
    """构造 ``CreateMultipartUpload`` 响应。"""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<InitiateMultipartUploadResult xmlns="{S3_NAMESPACE}">'
        f"<Bucket>{_escape(bucket)}</Bucket>"
        f"<Key>{_escape(key)}</Key>"
        f"<UploadId>{_escape(upload_id)}</UploadId>"
        "</InitiateMultipartUploadResult>"
    )


def complete_multipart_xml(bucket: str, key: str, *, etag: str, location: str) -> str:
    """构造 ``CompleteMultipartUpload`` 响应。"""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<CompleteMultipartUploadResult xmlns="{S3_NAMESPACE}">'
        f"<Location>{_escape(location)}</Location>"
        f"<Bucket>{_escape(bucket)}</Bucket>"
        f"<Key>{_escape(key)}</Key>"
        f'<ETag>"{_escape(etag)}"</ETag>'
        "</CompleteMultipartUploadResult>"
    )


def delete_objects_xml(
    *, deleted: Sequence[str], errors: Sequence[dict[str, str]], quiet: bool
) -> str:
    """构造 ``DeleteObjects`` 响应。"""
    body = ['<?xml version="1.0" encoding="UTF-8"?>\n', f'<DeleteResult xmlns="{S3_NAMESPACE}">']
    if not quiet:
        for key in deleted:
            body.append(f"<Deleted><Key>{_escape(key)}</Key></Deleted>")
    for item in errors:
        body.append(
            "<Error>"
            f"<Key>{_escape(item.get('key', ''))}</Key>"
            f"<Code>{_escape(item.get('code', 'InternalError'))}</Code>"
            f"<Message>{_escape(item.get('message', '删除失败'))}</Message>"
            "</Error>"
        )
    body.append("</DeleteResult>")
    return "".join(body)


def parse_complete_request(body: bytes) -> list[tuple[int, str]]:
    """解析 ``CompleteMultipartUpload`` 请求体，返回 ``(part_number, etag)`` 列表。"""
    if not body.strip():
        return []
    try:
        root = ElementTree.fromstring(body)
    except ElementTree.ParseError as exc:
        from bdm_cli.s3_gateway.errors import S3Error

        raise S3Error(
            "MalformedXML", "CompleteMultipartUpload 请求体无法解析", status_code=400
        ) from exc
    parts: list[tuple[int, str]] = []
    for element in root.iter():
        if _local_name(element.tag) != "Part":
            continue
        number = 0
        etag = ""
        for child in element:
            name = _local_name(child.tag)
            if name == "PartNumber":
                number = int(child.text or 0)
            elif name == "ETag":
                etag = (child.text or "").strip().strip('"')
        if number:
            parts.append((number, etag))
    return parts


def parse_delete_request(body: bytes) -> tuple[list[str], bool]:
    """解析 ``DeleteObjects`` 请求体，返回 ``(keys, quiet)``。"""
    if not body.strip():
        return [], False
    try:
        root = ElementTree.fromstring(body)
    except ElementTree.ParseError as exc:
        from bdm_cli.s3_gateway.errors import S3Error

        raise S3Error("MalformedXML", "DeleteObjects 请求体无法解析", status_code=400) from exc

    keys: list[str] = []
    quiet = False
    for element in root.iter():
        name = _local_name(element.tag)
        if name == "Object":
            key = ""
            for child in element:
                if _local_name(child.tag) == "Key":
                    key = child.text or ""
                    break
            if key:
                keys.append(key)
        elif name == "Quiet":
            quiet = (element.text or "").strip().lower() == "true"
    return keys, quiet


def _local_name(tag: str) -> str:
    """去掉 XML 标签的命名空间前缀。"""
    return tag.rsplit("}", 1)[-1]
