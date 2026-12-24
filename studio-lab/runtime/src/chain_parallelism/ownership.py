"""Opaque, stable user identity from a trusted caller. The login realm is local to Studio."""

import hashlib
import re
from typing import Annotated, Any

from pydantic import Field

USER_HEADER = "X-User-Id"
PUBLIC_OPERATIONS = frozenset({"health", "prompt_catalog"})
LoginTenantId = Annotated[int, Field(strict=True, ge=1, le=(1 << 63) - 1)]
# Visible ASCII except comma (including when a proxy coalesces duplicate headers).
OWNER_PATTERN = r"^[!-\x2b\x2d-~]+$"
OwnerId = Annotated[str, Field(strict=True, min_length=1, max_length=1024, pattern=OWNER_PATTERN)]


class InvalidIdentity(ValueError):
    """Safe to report without echoing the supplied identifier."""


def validate_owner(user_id: str) -> str:
    if (not isinstance(user_id, str) or not 1 <= len(user_id) <= 1024
            or re.fullmatch(OWNER_PATTERN, user_id) is None):
        raise InvalidIdentity("需要唯一且有效的 X-User-Id 请求头。")
    return user_id


def owner_digest(user_id: str) -> str:
    return hashlib.sha256(validate_owner(user_id).encode("ascii")).hexdigest()


def owner_prefix(base: str, user_id: str) -> str:
    return prefix_for_digest(base, owner_digest(user_id))


def prefix_for_digest(base: str, digest: str) -> str:
    """Build a storage path from an authenticated account's already hashed key."""
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise InvalidIdentity("无效的账号摘要。")
    namespace = f"production/users/{digest}"
    base = base.strip("/")
    return f"{base}/{namespace}" if base else namespace


def reject_body_identity(payload: Any) -> None:
    if isinstance(payload, dict) and {"tenant_id", "user_id"}.intersection(payload):
        raise InvalidIdentity("请求体不接受身份字段，请通过 X-User-Id 传递用户身份。")


def request_owner(context: Any, payload: Any) -> str | None:
    """Read the allowlisted header on the underlying AgentCore HTTP request."""
    reject_body_identity(payload)
    headers = getattr(getattr(context, "request", None), "headers", None)
    if hasattr(headers, "getlist"):
        values = headers.getlist(USER_HEADER)
    else:
        values = [v for k, v in (headers or {}).items() if k.lower() == USER_HEADER.lower()]
    if not values and isinstance(payload, dict) and payload.get("operation") in PUBLIC_OPERATIONS:
        return None
    if len(values) != 1:
        raise InvalidIdentity("需要唯一且有效的 X-User-Id 请求头。")
    return validate_owner(values[0])
