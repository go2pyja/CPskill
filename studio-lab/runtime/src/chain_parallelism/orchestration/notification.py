"""制作本轮停止后的一次主 Agent 调用。通知不进入制作图，不持有数据库事务。"""

from __future__ import annotations

import asyncio
import logging

from chain_parallelism.orchestration.notification_contract import notification_context
from chain_parallelism.tasks.chat_writes import prepare_media_notice

logger = logging.getLogger(__name__)
NOTIFICATION_TIMEOUT = 10.0
NOTIFICATION_TOKENS = 512


def pending_notice(task_id: str, result: dict, *, previous: dict | None, execution_id: str | None) -> dict | None:
    """先准备兜底消息。重放同一个待办仅恢复关联，既不调用模型也不再写消息。"""
    review = (result.get("clarification") or {}) if result.get("status") == "awaiting_input" else {}
    if not isinstance(review, dict):
        return None
    interrupt = review.get("interrupt_id")
    revision = review.get("revision")
    # 审阅由中断和版本标识，终止失败由本次执行标识。新一次手动重试可有相同的失败原因。
    attempt = interrupt or execution_id
    if not attempt:
        return None
    notice = prepare_media_notice(task_id, result, execution_id=attempt)
    if not notice:
        return None
    reference = {
        "message_id": notice["message_id"], "stage": notice["stage"],
        "interrupt_id": interrupt, "revision": revision,
    }
    if (previous or {}).get("media_notice") == reference:
        result["media_notice"] = reference
        return None
    if not execution_id:
        return None
    result["media_notice"] = reference
    return notice


async def compose_notice(service, *, request, result: dict, message: dict, reporter, config) -> None:
    """只有在拿到合格回复后才替换兜底正文。模型、计量或解析失败不重跑制作。"""
    try:
        from chain_parallelism.creative.notification import run_notification_turn
        from chain_parallelism.orchestration.chapter_chat import main_agent_model

        async with asyncio.timeout(NOTIFICATION_TIMEOUT):
            payload = notification_context(result, request.output_language)
            settings = service.settings.model_copy(update={
                "llm_gateway_timeout": min(service.settings.llm_gateway_timeout, NOTIFICATION_TIMEOUT),
                "llm_gateway_max_retries": 0, "llm_gateway_responses_stream": False,
            })
            model, params = main_agent_model(service, request, settings=settings, token_limit=NOTIFICATION_TOKENS)
            message["content"] = await run_notification_turn(
                model=model, params=params, payload=payload, reporter=reporter, config=config,
            )
    except Exception as exc:
        # 不记录原始模型响应、提示词和供应商错误。
        logger.warning("制作通知使用固定文案 task_id=%s stage=%s error_type=%s",
                       request.task_id, message["stage"], type(exc).__name__)
