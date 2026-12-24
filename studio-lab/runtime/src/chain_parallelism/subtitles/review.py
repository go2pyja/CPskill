"""字幕校对结果的持久化边界；Agent 只产出数据，不拥有存储或媒体工具。"""

from __future__ import annotations

import asyncio
import hashlib
import json

from chain_parallelism.infrastructure.storage import put_required_json
from chain_parallelism.llm_gateway.errors import (
    GatewayConnectionError,
    GatewayHTTPError,
    GatewayResponseError,
)
from chain_parallelism.srt_worker import review_subtitles, worker_contract
from chain_parallelism.subtitles.schema import SubtitleDocument
from chain_parallelism.subtitles.validation import validate_document


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":")).encode()).hexdigest()


async def review_once(*, task_id, evidence, deps, instructions, store, writer, config, source_identity):
    """复用成功校对；原子预约阻止并发重复调用，明确失败仅在下一次恢复时重试。

    每次恢复最多新建一个校对尝试。进程在模型返回与结果持久化之间消失时，
    记录保持 running，不能把受理未知解释成可以再次扣费。
    """
    if deps is None:
        raise ValueError("SRT Worker 模型未配置，未执行字幕校对。")
    identity = {"source_digest": evidence.source_digest, "source": source_identity,
                "worker": worker_contract(), "model": deps.params.model_dump(),
                "instructions": instructions}
    revision = _digest(identity)
    attempt = 1
    while True:
        key = store.video_job_key(task_id, f"ifc_srt_{revision}_{attempt}")
        saved = await store.get_json(key)
        if saved is None:
            reservation = {"version": 1, "input_digest": revision, "identity": identity,
                           "status": "running", "attempt": attempt}
            if await store.claim_json(key, reservation):
                break
            saved = await store.get_json(key)
        if not isinstance(saved, dict) or saved.get("input_digest") != revision:
            raise ValueError("字幕校对记录身份不匹配，未调用模型。")
        if saved.get("status") == "succeeded":
            document = SubtitleDocument.model_validate(saved["document"])
            if (document.source_digest != evidence.source_digest
                    or _digest(saved["document"]) != saved.get("document_digest")):
                raise ValueError("已保存字幕工程与识别证据不匹配。")
            document = validate_document(document, evidence)
            return document, {"revision": revision, "record_uri": store.object_url(key),
                              "attempt": attempt, "reused": True, **identity}
        if saved.get("status") != "failed":
            raise ValueError("字幕校对调用尚未确认完成；保留原始结果，未重复调用模型。")
        attempt += 1

    try:
        document = await review_subtitles(evidence, deps=deps, instructions=instructions,
                                         writer=writer, config=config)
    except asyncio.CancelledError:
        # 取消可能发生在网关已受理之后；保留预约以供排查。
        raise
    except Exception as exc:
        # 断流/超时/协议异常不能确认模型是否完成；普通恢复不得自动重复这次调用。
        # retryable 表示调用预算而非受理状态；公共调用器耗尽预算后会把它置为 False。
        unknown = (isinstance(exc, (TimeoutError, GatewayConnectionError, GatewayResponseError))
                   or isinstance(exc, GatewayHTTPError) and exc.status_code >= 500)
        await put_required_json(store, key, {**reservation,
            "status": "unknown" if unknown else "failed", "error_type": type(exc).__name__})
        raise
    body = document.model_dump(mode="json")
    await put_required_json(store, key, {**reservation, "status": "succeeded",
                                      "document": body, "document_digest": _digest(body)})
    return document, {"revision": revision, "record_uri": store.object_url(key),
                      "attempt": attempt, "reused": False, **identity}
