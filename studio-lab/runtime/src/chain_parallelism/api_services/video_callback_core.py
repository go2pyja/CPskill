"""Dependency-free callback protocol, shared with the small Lambda receiver.

Vendor signatures/MD5 are deliberately not checked in this first integration.
A 256-bit per-job capability URL, pre-registered in S3, authorizes delivery.
Never log the URL/token. Receipt IDs are one-way hashes, safe to journal.
"""

import hashlib
import re
import time
from urllib.parse import quote, unquote, urlsplit

from chain_parallelism.ownership_paths import OWNER_SCOPE

# 两种 Veyra 入口复用旧路径，保留已签发回调 URL 的兼容性。
CALLBACK_PATH = "/callbacks/video/veyra-pro/"
MAX_BODY_BYTES = 512 * 1024
LEGACY_VIDEO_HOST = "legacy.invalid"


def receipt_id(token: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{64}", token):
        raise ValueError("invalid callback token")
    return hashlib.sha256(token.encode()).hexdigest()


def result_prefix(base: str, reservation: dict) -> str:
    # Only the immutable Runtime reservation may select the destination.
    scope = reservation.get("owner_scope")
    if scope is None:
        return base
    if not isinstance(scope, str) or not re.fullmatch(OWNER_SCOPE, scope):
        raise PermissionError("invalid callback reservation")
    return "/".join(filter(None, (base.strip("/"), scope)))


def receipt_key(prefix: str, identifier: str, kind: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{64}", identifier):
        raise ValueError("invalid receipt ID")
    if kind not in {"reservation", "result", "submission"}:
        raise ValueError("invalid receipt kind")
    return "/".join(
        x for x in (prefix.strip("/"), "video_callbacks", identifier, kind + ".json") if x
    )


def callback_status(data: dict) -> int:
    """严格解析公开状态枚举，不把布尔值、未知整数或字符串猜成成功。"""
    status = data.get("status")
    if type(status) is not int or status not in {0, 1, 2, 3, 4}:
        raise ValueError("callback.data.status must be an integer from 0 to 4")
    return status


def validate_delivery(reservation, payload) -> dict:
    if not isinstance(reservation, dict) or reservation.get("expires_at", 0) < time.time():
        raise PermissionError("unknown or expired callback")
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
        raise ValueError("callback.data must be an object")
    data = payload["data"]
    bid = data.get("bid")
    if not isinstance(bid, str) or not bid.strip() or len(bid) > 256:
        raise ValueError("callback.data.bid must be a non-empty string")
    if "status" not in data or not isinstance(data.get("result", {}), (dict, type(None))):
        raise ValueError("callback must contain status and an object/null result")
    callback_status(data)
    return data


def video_url(file_path: str, host: str) -> str:
    """解析供应商路径；仅迁移已确认的旧 CDN 无签名地址。"""
    if not isinstance(file_path, str) or not file_path.strip():
        raise ValueError("video filePath is missing")
    path = file_path.strip()
    parts = urlsplit(path)
    if parts.scheme:
        if (
            parts.scheme not in {"http", "https"}
            or not parts.hostname
            or parts.username
            or parts.password
            or parts.fragment
        ):
            raise ValueError("video URL must use HTTP/HTTPS")
        # 签名参数绑定原地址，不能换主机；其他供应商和端口也原样保留。
        if (
            parts.scheme == "https"
            and parts.hostname == LEGACY_VIDEO_HOST
            and parts.port in {None, 443}
            and not parts.query
        ):
            path = parts.path.lstrip("/")
            parts = urlsplit(path)
        else:
            return path
    if (
        parts.netloc
        or parts.query
        or parts.fragment
        or "\\" in path
        or any(x in {".", ".."} for x in unquote(path).split("/"))
    ):
        raise ValueError("invalid relative video filePath")
    base = urlsplit(host)
    if (
        base.scheme != "https"
        or not base.hostname
        or base.username
        or base.password
        or base.query
        or base.fragment
    ):
        raise ValueError("VIDEO_HOST must be an HTTPS asset host")
    return host.rstrip("/") + "/" + quote(path.lstrip("/"), safe="/%-_.~")
