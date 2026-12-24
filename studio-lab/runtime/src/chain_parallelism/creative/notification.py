"""主 Agent 的单次主动通知。无工具、无制作指令，校验失败由结算层提供固定回复。"""

import re
from pathlib import Path
from unicodedata import normalize

from langchain_core.runnables import RunnableConfig
from pydantic import BaseModel, ConfigDict, Field

from chain_parallelism.llm_gateway.errors import ResponsesProtocolError
from chain_parallelism.llm_gateway.params import StepParams
from chain_parallelism.llm_gateway.structured import structured_call
from chain_parallelism.observability.reporter import RunReporter
from chain_parallelism.orchestration.notification_contract import contains_private_data

_INSTRUCTIONS = (
    Path(__file__).with_name("agent_identity.md").read_text(encoding="utf-8").strip()
    + "\n\n" + Path(__file__).with_name("production_notification.md").read_text(encoding="utf-8")
)
_INTERNAL = re.compile(r"(?i)https?\s+\d{3}|[\x00-\x08\x0b-\x1f]|<[^<>]+>")
_EXECUTION_CLAIM = re.compile(
    r"(?:已(?:经)?|我(?:会|将|正在)|系统(?:会|将))(?:为你|为您|帮你|帮您)?(?:自动)?"
    r"(?:重新生成|再次生成|(?:重新|再次)?(?:提交|重试|重做|重画|修改|恢复|取消|批准|开始制作))"
    r"|(?i:\b(?:I|we)(?:'ve|'ll| have| will)? (?:already )?(?:retri|retry|resubmit|regenerat|cancel|approv|modif))"
)
_RETRY_REQUEST = re.compile(
    r"(?<![不无未])(?:请|可以|可|建议|直接|立即|继续|确认|帮你|帮您)(?:按原方案|原样|点击|直接)?"
    r"(?:重试|重新提交|恢复任务)"
    r"|(?i:\b(?:please|can|should|let's) (?:retry|resubmit)\b)"
)


class ProductionNotificationReply(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    text: str = Field(min_length=1, max_length=1500)


def _require_text_only(message) -> None:
    if getattr(message, "invalid_tool_calls", None):
        raise ResponsesProtocolError("通知模式不接受工具调用。")


def _validate_notice(reply: ProductionNotificationReply, payload: dict) -> ProductionNotificationReply:
    """额外拦截显式越权承诺和内部诊断。真正的权限边界是完全不提供工具和工作输出。"""
    text = normalize("NFKC", reply.text)
    error = payload["media_error"]
    codes = {error["code"], *(row["code"] for row in error["failed_items"])}
    if contains_private_data(text) or _INTERNAL.search(text) or any(code in text.casefold() for code in codes):
        raise ValueError("通知包含内部诊断。")
    if _EXECUTION_CLAIM.search(text):
        raise ValueError("通知不得代替用户作出决定或声称已经执行操作。")
    if (not error["retryable"] or "approve" not in payload["allowed_actions"]) and _RETRY_REQUEST.search(text):
        raise ValueError("本次通知不允许直接恢复制作。")
    return reply


async def run_notification_turn(*, model, params: StepParams, payload: dict, reporter: RunReporter,
                                config: RunnableConfig) -> str:
    """使用会话模型和独立计量步骤，禁止向前端发布未经校验的中间结果。"""
    reply = await structured_call(
        model=model, params=params, schema=ProductionNotificationReply, system=_INSTRUCTIONS,
        payload=payload, reporter=reporter, stage="dialog", step="production_notification",
        writer=lambda _: None, config=config, correction_retry=False,
        validate=lambda value: _validate_notice(value, payload), on_message=_require_text_only,
    )
    return reply.text
