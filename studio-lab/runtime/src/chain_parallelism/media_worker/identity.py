"""Stable media input identities shared by execution and recovery."""

import hashlib
import json


def digest(value):
    """对可序列化输入计算稳定摘要，保持历史 JSON 编码以复用已付费任务的账本。"""
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
