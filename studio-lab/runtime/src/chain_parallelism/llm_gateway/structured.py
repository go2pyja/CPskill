"""通用 Pydantic 结构化调用，支持流式事件、追踪、用量统计与一次纠错。"""

import json
import time
from collections.abc import Callable, Sequence
from contextlib import aclosing
from typing import Any, TypeVar
from uuid import uuid4

from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    message_chunk_to_message,
)
from langchain_core.runnables import RunnableConfig
from langchain_core.runnables.config import merge_configs, set_config_context
from pydantic import BaseModel

from chain_parallelism.llm_gateway import JsonSchemaSpec, ResponseFormat
from chain_parallelism.llm_gateway.errors import (
    GatewayError,
    GatewayResponseError,
    ResponsesProtocolError,
    is_retryable_gateway_error,
)
from chain_parallelism.llm_gateway.feedback import build_validation_feedback
from chain_parallelism.llm_gateway.output_validation import (
    StructuredOutputValidationError,
    parse_structured_output,
)
from chain_parallelism.llm_gateway.params import StepParams
from chain_parallelism.llm_gateway.responses.chat_model import NATIVE_OUTPUT_KEY, PREVIEW_TEXT_KEY
from chain_parallelism.llm_gateway.schema_tools import (
    TOOL_OBJECT_DIALECT,
    SchemaDialect,
    inline_refs,
    prepare_model_schema,
    resolve_dialect,
)
from chain_parallelism.messages import message_text
from chain_parallelism.observability import tracing
from chain_parallelism.observability.reporter import RunReporter

T = TypeVar("T", bound=BaseModel)


def emit_event(writer: Any, config: RunnableConfig, event: dict) -> None:
    # Python 3.10 的异步调用需要显式传递上下文和回调。
    with set_config_context(config) as context:
        context.run(writer, event)


async def _invoke_model(
    model, messages, config, response_format, emit, *, streaming=None,
    reporter=None, call_stage=None, call_step=None, call_params=None, audit_messages=None, **kwargs,
):
    """统一包裹流式与普通请求，可选地独立持久化每次模型调用。

    :param model: 待调用的模型。
    :param messages: 本次输入消息。
    :param config: 运行及追踪配置。
    :param response_format: 结构化输出约束。
    :param emit: 流式事件出口。
    :param streaming: 是否覆盖模型的流式设置。
    :param reporter: 提供可选数据库计量器的报告器。
    :param call_stage: 业务阶段。
    :param call_step: 本次调用名。
    :param call_params: 不含凭据的模型参数。
    :param kwargs: 透传给模型的调用参数。
    """
    recorder = getattr(reporter, "call_recorder", None)
    partial = [] if recorder is not None else None

    async def invoke(call_id=None):
        """发起一次调用，并将计量 UUID 附加到追踪元数据。

        :param call_id: 可选的数据库调用 UUID。
        """
        call_config = merge_configs(config, {"metadata": {"llm_call_id": call_id}}) if call_id else config
        return await _invoke_model_untracked(
            model, messages, call_config, response_format, emit, streaming=streaming,
            partial=partial, **kwargs,
        )

    if recorder is None:
        return await invoke()
    return await recorder.invoke(
        invoke, task_id=reporter.task_id, stage=call_stage or reporter.stage,
        step=call_step or "model", params=call_params or {}, config=config or {},
        request={"messages": messages if audit_messages is None else audit_messages,
                 "response_format": response_format, "options": kwargs},
        partial=partial,
    )


async def _invoke_model_untracked(
    model, messages, config, response_format, emit, *, streaming=None, partial=None, **kwargs
):
    if not (getattr(model, "streaming", False) if streaming is None else streaming):
        return await model.ainvoke(
            messages, config=config, response_format=response_format, **kwargs
        )
    reply = None
    preview_parts = []
    buffers = {"model_delta": "", "model_reasoning_summary": ""}
    last_flush = time.monotonic()

    def flush():
        nonlocal last_flush
        for kind, text in buffers.items():
            if text:
                emit(kind, text=text)
                buffers[kind] = ""
        last_flush = time.monotonic()

    try:
        async with aclosing(
            model.astream(messages, config=config, response_format=response_format, **kwargs)
        ) as stream:
            async for chunk in stream:
                preview = getattr(chunk, PREVIEW_TEXT_KEY, None)
                if preview is not None:
                    buffers["model_delta"] += preview
                    if partial is not None:
                        preview_parts.append(preview)
                else:
                    reply = chunk if reply is None else reply + chunk
                    # Responses already sent its preview. Other protocols stream the actual message in parts.
                    if NATIVE_OUTPUT_KEY not in chunk.additional_kwargs:
                        buffers["model_delta"] += message_text(chunk)
                buffers["model_reasoning_summary"] += chunk.additional_kwargs.get(
                    "reasoning_summary", ""
                )
                # 先合并细小增量，再写入本地／S3 事件历史。
                if time.monotonic() - last_flush >= 0.2 or sum(map(len, buffers.values())) >= 1024:
                    flush()
    finally:
        if partial is not None:
            if preview_parts and (reply is None or NATIVE_OUTPUT_KEY not in reply.additional_kwargs):
                # A failed call may archive its partial preview for diagnosis, never as a successful reply.
                snapshot = message_chunk_to_message(reply) if reply is not None else AIMessage(content="")
                partial.append(snapshot.model_copy(update={"content": "".join(preview_parts)}))
            elif reply is not None:
                partial.append(message_chunk_to_message(reply))
        flush()  # 失败时仍展示已收到的部分输出，但不将其作为正式产物。
    if reply is None:
        raise GatewayResponseError("model stream ended without a response")
    return message_chunk_to_message(reply)


async def structured_call(
    *,
    model: Any,
    params: StepParams,
    schema: type[T],
    system: str,
    payload: dict | str,
    reporter: RunReporter,
    stage: str,
    step: str,
    writer: Any,
    config: RunnableConfig,
    validate: Callable[[T], T] | None = None,
    dialect: SchemaDialect = TOOL_OBJECT_DIALECT,
    correction_instructions: str = "",
    correction_retry: bool = True,
    retry_model: Any = None,
    retry_params: StepParams | None = None,
    history: Sequence[BaseMessage] | None = None,
    audit_history: Sequence[BaseMessage] | None = None,
    on_message: Callable[[BaseMessage], None] | None = None,
) -> T:
    """共用的下游 LLM 调用：本地校验，并支持最多一轮纠错。

    这里提供统一的结构化返回调用方法
    调用方提供 schema、提示词和可选的业务校验器。
    图片生成与产物存储由阶段节点负责。
    """
    name = f"{stage}.{step}"
    host_schema = inline_refs(schema.model_json_schema())
    messages: list[BaseMessage] = (
        list(history)
        if history is not None
        else [
            SystemMessage(content=system),
            HumanMessage(
                content=payload
                if isinstance(payload, str)
                else json.dumps(payload, ensure_ascii=False)
            ),
        ]
    )

    def emit(kind: str, **data: Any) -> None:
        emit_event(writer, config, {"type": kind, "step": name, "stage": stage, "call_id": call_id, **data})

    # 正式交付的网络重试和内容纠错共用一次机会，不叠加图层的整节点重试。
    max_attempts = 2 if correction_retry else 1
    for attempt in range(1, max_attempts + 1):
        # 并行阶段和内部纠错必须使用独立标识，避免前端混合不同模型调用的文本。
        call_id = str(uuid4())
        if attempt == 2 and retry_model is not None:
            model = retry_model
            params = retry_params or params
        # 备用模型可能使用另一种协议，不能复用首个模型的 schema 提示。
        model_dialect = getattr(model, "schema_dialect", None)
        model_schema = prepare_model_schema(
            host_schema, dialect=resolve_dialect(model_dialect) if model_dialect else dialect
        )
        response_format = ResponseFormat(
            json_schema=JsonSchemaSpec(
                name=f"{stage}_{step}".replace(".", "_"), json_schema_body=model_schema, strict=True
            )
        )
        try:
            async with reporter.step(
                name, stage=stage, model=params.model, params=params.model_dump()
            ) as handle:
                handle.set_prompt(*(str(m.content) for m in (messages if audit_history is None else audit_history)))
                handle.set_schema_chars(len(json.dumps(model_schema)))
                emit(
                    "model_start",
                    attempt=handle.record.attempts,
                    started_at=handle.record.started_at.isoformat(),
                    model=params.model,
                    params=params.model_dump(),
                )
                reply = await _invoke_model(
                    model,
                    messages,
                    **({"audit_messages": audit_history} if audit_history is not None else {}),
                    reporter=reporter, call_stage=stage, call_step=step,
                    call_params=params.model_dump(),
                    config=merge_configs(
                        config,
                        tracing.step_run_config(
                            stage=stage,
                            step=step,
                            task_id=reporter.task_id,
                            model=params.model,
                            params=params.model_dump(),
                        ),
                    ),
                    response_format=response_format,
                    emit=lambda kind, **data: emit(kind, attempt=handle.record.attempts, **data),
                )
                text = message_text(reply)
                handle.set_usage(reply)
                handle.set_output(text)
                if on_message is not None:
                    on_message(reply)
                if getattr(reply, "tool_calls", None):
                    raise ResponsesProtocolError(
                        "unexpected tool call during structured final output"
                    )
                emit(
                    "model_output",
                    attempt=handle.record.attempts,
                    text=text,
                    usage=reply.usage_metadata,
                )
                repairs: list[dict[str, Any]] = []
                result, converted = parse_structured_output(
                    text, schema, host_schema=host_schema, repairs=repairs
                )
                if converted or repairs:
                    emit("format_repair", converted_containers=converted, quote_repairs=repairs)
                if validate is not None:
                    try:
                        result = validate(result)
                    except StructuredOutputValidationError:
                        raise
                    except ValueError as exc:
                        # 业务规则可能没有字段位置，不得虚构。
                        raise StructuredOutputValidationError(
                            [
                                {
                                    "keyword": "host_rule",
                                    "message": str(exc),
                                }
                            ]
                        ) from exc
                return result
        except StructuredOutputValidationError as exc:
            emit(
                "model_error",
                error_type=type(exc).__name__,
                message=str(exc)[:600],
                validation_errors=exc.diagnostics,
            )
            if attempt == max_attempts:
                raise
            emit(
                "retry",
                model=params.model,
                reason="schema_validation",
                validation_errors=exc.diagnostics,
            )
            feedback = HumanMessage(
                content=build_validation_feedback(
                    exc.diagnostics,
                    extra_instructions=correction_instructions,
                )
            )
            if on_message is not None:
                on_message(feedback)
            messages = [*messages, reply, feedback]
        except GatewayError as exc:
            emit("model_error", error_type=type(exc).__name__, message=str(exc)[:600])
            if attempt < max_attempts and is_retryable_gateway_error(exc):
                emit("retry", model=params.model, reason="gateway_error")
                continue
            # 保留原异常类型及详情，仅禁止外层重新执行节点并重置本地计数。
            exc.retryable = False
            raise
        except Exception as exc:
            emit("model_error", error_type=type(exc).__name__, message=str(exc)[:600])
            raise
    raise AssertionError("unreachable")
