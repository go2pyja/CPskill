"""Stable JSON encoding and content hashes for shared task records."""

import hashlib
import json
from typing import Any


def canonical_json(value: Any) -> str:
    """返回键名排序、保留中文且无多余空白的稳定 JSON；拒绝 NaN 等非标准数值。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)


def sha256_text(text: str) -> str:
    """对文本的 UTF-8 字节计算 SHA-256，返回十六进制摘要。"""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_json(value: Any) -> str:
    """先将对象稳定序列化，再返回其 SHA-256 内容摘要。"""
    return sha256_text(canonical_json(value))
