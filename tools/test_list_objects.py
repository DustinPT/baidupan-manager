#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = [
#   "boto3>=1.45.3",
# ]
# ///
"""直接测试 S3 网关的 ListObjectsV2 接口。

使用 boto3 作为常见 S3 客户端，通过 uv 的 script 模式直接运行：

    uv run --script tools/test_list_objects.py --prefix "backup/"
    uv run --script tools/test_list_objects.py --prefix "backup/backuptest/"
    uv run --script tools/test_list_objects.py --prefix "backup" --delimiter "/"
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

try:
    import boto3
    from botocore.config import Config
    from botocore.exceptions import BotoCoreError, ClientError
except ModuleNotFoundError as exc:  # pragma: no cover - 运行时提示
    raise SystemExit(
        "缺少 boto3，请使用 `uv run --script tools/test_list_objects.py ...` 运行"
    ) from exc

DEFAULT_ENDPOINT = "http://127.0.0.1:19141"
DEFAULT_ACCESS_KEY = "BDM75563EF516B6114A"
DEFAULT_SECRET_KEY = "VJJ8M2oOS0Wyny1KAwVhbO5QueWHUIlCWvA7-MQs9-M"
DEFAULT_BUCKET = "test"


def main() -> int:
    """解析参数并执行 ListObjectsV2 请求。"""
    args = _parse_args()
    try:
        payload = _request_list_objects(args)
    except ClientError as exc:
        error = exc.response.get("Error", {})
        print(
            json.dumps(
                {
                    "type": "client_error",
                    "code": error.get("Code", ""),
                    "message": error.get("Message", ""),
                    "request_id": exc.response.get("ResponseMetadata", {}).get("RequestId", ""),
                    "http_status": exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode"),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1
    except BotoCoreError as exc:
        print(json.dumps({"type": "sdk_error", "message": str(exc)}, ensure_ascii=False, indent=2))
        return 1

    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
    return 0


def _parse_args() -> argparse.Namespace:
    """定义命令行参数。"""
    parser = argparse.ArgumentParser(description="测试 S3 ListObjectsV2 接口")
    parser.add_argument("--endpoint", default=DEFAULT_ENDPOINT, help="S3 网关端点")
    parser.add_argument("--bucket", default=DEFAULT_BUCKET, help="目标 bucket")
    parser.add_argument("--access-key", default=DEFAULT_ACCESS_KEY, help="S3 Access Key")
    parser.add_argument("--secret-key", default=DEFAULT_SECRET_KEY, help="S3 Secret Key")
    parser.add_argument("--prefix", default="", help="ListObjectsV2 prefix")
    parser.add_argument("--delimiter", default="", help="ListObjectsV2 delimiter")
    parser.add_argument("--max-keys", type=int, default=1000, help="ListObjectsV2 max-keys")
    parser.add_argument(
        "--continuation-token", default="", help="ListObjectsV2 continuation-token"
    )
    parser.add_argument("--start-after", default="", help="ListObjectsV2 start-after")
    parser.add_argument("--region", default="us-east-1", help="S3 区域")
    return parser.parse_args()


def _request_list_objects(args: argparse.Namespace) -> dict[str, Any]:
    """使用 boto3 调用 ListObjectsV2 并整理输出。"""
    client = boto3.client(
        "s3",
        endpoint_url=args.endpoint,
        aws_access_key_id=args.access_key,
        aws_secret_access_key=args.secret_key,
        region_name=args.region,
        config=Config(signature_version="s3v4"),
    )
    request: dict[str, Any] = {
        "Bucket": args.bucket,
        "MaxKeys": args.max_keys,
    }
    if args.prefix:
        request["Prefix"] = args.prefix
    if args.delimiter:
        request["Delimiter"] = args.delimiter
    if args.continuation_token:
        request["ContinuationToken"] = args.continuation_token
    if args.start_after:
        request["StartAfter"] = args.start_after

    response = client.list_objects_v2(**request)
    metadata = response.get("ResponseMetadata", {})
    contents = [
        {
            "key": item.get("Key", ""),
            "last_modified": item.get("LastModified"),
            "etag": item.get("ETag", ""),
            "size": item.get("Size", 0),
        }
        for item in response.get("Contents", [])
    ]
    common_prefixes = [item.get("Prefix", "") for item in response.get("CommonPrefixes", [])]
    return {
        "type": "list_objects_v2",
        "request": request,
        "http_status": metadata.get("HTTPStatusCode"),
        "request_id": metadata.get("RequestId", ""),
        "bucket": response.get("Name", args.bucket),
        "prefix": response.get("Prefix", args.prefix),
        "delimiter": response.get("Delimiter", args.delimiter),
        "max_keys": response.get("MaxKeys", args.max_keys),
        "key_count": response.get("KeyCount", 0),
        "is_truncated": response.get("IsTruncated", False),
        "next_continuation_token": response.get("NextContinuationToken", ""),
        "contents": contents,
        "common_prefixes": common_prefixes,
    }


if __name__ == "__main__":
    sys.exit(main())
