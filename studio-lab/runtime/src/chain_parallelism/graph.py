"""IFC chapter Manager and its deterministic production handoff."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START
from langgraph.types import RetryPolicy

from chain_parallelism.config import Settings, get_settings
from chain_parallelism.llm_gateway.errors import is_retryable_gateway_error
from chain_parallelism.orchestration.context import TaskContext
from chain_parallelism.orchestration.state import TaskState
from chain_parallelism.production import DEFAULT_MANAGER_MAX_TURNS
from chain_parallelism.tasks.recording import RecordedStateGraph as StateGraph

_UNSET = object()
_graph: Any = None
PipelineState = TaskState
LLM_RETRY_POLICY = RetryPolicy(max_attempts=2, retry_on=is_retryable_gateway_error)


def build_checkpointer(settings: Settings) -> Any:
    """为云端或开发环境选择检查点存储。

    配置 memory_id 时使用 AgentCore Memory 持久化；否则使用进程内存，
    供主图保存状态、暂停追问和继续执行。本地 CLI 的 SQLite 存储另由 local_graph 管理。
    """

    memory_id = settings.memory_id.strip()
    if not memory_id:
        return InMemorySaver()
    from langgraph_checkpoint_aws import AgentCoreMemorySaver

    return AgentCoreMemorySaver(
        memory_id=memory_id,
        region_name=settings.aws_region,
    )


def make_graph(
    *, settings: Settings | None = None, checkpointer: Any = _UNSET,
) -> Any:
    """装配并编译 IFC 主图，返回可通过 ainvoke/astream 执行的图对象。

    prepare 初始化会话，think 与 tools 循环完成创作；澄清进入 ask_user。
    自动模式就绪后进入 production，审阅模式统一通过 review 等待用户确认。
    节点返回的状态增量
    由 TaskState 合并，传入的检查点存储负责保存执行进度；这里只编译，不运行任务。
    """
    from chain_parallelism.creative import episode_v2_workflow as episode_v2
    from chain_parallelism.creative import frame_audit, manager, portrait_intake
    from chain_parallelism.creative.dialog import after_production, after_review, review_node
    from chain_parallelism.creative.portrait_revision import revise_portraits
    from chain_parallelism.creative.production import render_chapter
    from chain_parallelism.orchestration.clarification import ask_user_node
    from chain_parallelism.subtitles.nodes import review_and_render

    resolved = settings or get_settings()
    saver = build_checkpointer(resolved) if checkpointer is _UNSET else checkpointer
    builder = StateGraph(TaskState, context_schema=TaskContext)
    builder.add_node("creative_prepare", manager.prepare, record=False)
    builder.add_node("episode_portrait_intake", portrait_intake.intake_node, record=False)
    builder.add_node("creative_think", manager.think, retry_policy=LLM_RETRY_POLICY, record=False)
    builder.add_node("creative_tools", manager.execute, record=False)
    builder.add_node("creative_ask_user", ask_user_node, record=False)
    # 多轮对话节点
    builder.add_node("creative_review", review_node, record=False)
    builder.add_node("episode_handoff", episode_v2.handoff, record=False)
    builder.add_node("episode_inspect", episode_v2.inspect_node, record=False)
    builder.add_node("episode_frame_audit", frame_audit.audit_node, record=False)
    builder.add_node("episode_portrait_revision", revise_portraits, record=False)
    builder.add_node("episode_finish", episode_v2.finish, record=False)
    builder.add_node("creative_production", render_chapter, record_stage="creative.production")
    builder.add_node("srt_worker", review_and_render, record=False)
    builder.add_conditional_edges(START, portrait_intake.entry, ["creative_prepare", "episode_portrait_intake", END])
    builder.add_conditional_edges("episode_portrait_intake",
                                 lambda s: "creative_ask_user" if s.get("portrait_intake_questions") else "creative_prepare",
                                 ["creative_ask_user", "creative_prepare"])
    builder.add_edge("creative_prepare", "creative_think")
    builder.add_conditional_edges("creative_think", manager.after_think,
                                  ["creative_tools", "creative_think", "creative_review", END])
    builder.add_conditional_edges("creative_tools", manager.after_tools,
                                  ["creative_ask_user", "creative_review", "creative_production", "creative_think", "episode_handoff", END])
    builder.add_conditional_edges("creative_ask_user", portrait_intake.entry,
                                  ["creative_prepare", "episode_portrait_intake", END])
    # 字幕节点内部对未启用或尚未到交付阶段的任务做无副作用跳过。
    builder.add_edge("creative_production", "srt_worker")
    # creative_review是停顿节点；自动任务仍按原路径直接结束。
    builder.add_conditional_edges("srt_worker", after_production,
                                  ["creative_review", "creative_prepare", "episode_frame_audit", "episode_finish", END])
    builder.add_conditional_edges("creative_review", after_review,
                                  ["creative_prepare", "creative_production", "episode_inspect", "episode_portrait_revision", END])
    builder.add_conditional_edges("episode_portrait_revision", after_review, ["creative_prepare", "creative_production"])
    builder.add_conditional_edges("episode_handoff", after_review, ["creative_review", "creative_prepare", "creative_production"])
    builder.add_edge("episode_inspect", "creative_review")
    builder.add_edge("episode_frame_audit", "creative_review")
    builder.add_edge("episode_finish", END)
    return builder.compile(checkpointer=saver).with_config({"recursion_limit": DEFAULT_MANAGER_MAX_TURNS * 4 + 20})


def get_graph() -> Any:
    """首次调用时编译主图并缓存，之后复用同一实例；任务由 thread_id 隔离。"""

    global _graph
    if _graph is None:
        _graph = make_graph()
    return _graph


@asynccontextmanager
async def local_graph(*, settings: Settings | None = None) -> AsyncIterator[Any]:
    """为一次本地 CLI 调用打开 SQLite 检查点连接，并提供已编译主图。

    退出上下文时关闭连接，状态仍保留在数据库中，后续进程可用相同 thread_id 恢复。
    """

    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

    resolved = settings or get_settings()
    path = Path(resolved.producer_checkpoint_path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    async with AsyncSqliteSaver.from_conn_string(str(path)) as saver:
        yield make_graph(settings=resolved, checkpointer=saver)


def reset_graph() -> None:
    """清除主图和独立合成图的进程缓存，供测试重新装配依赖。"""

    global _graph
    _graph = None
    from chain_parallelism.video_concat.graph import reset_concat_graph

    reset_concat_graph()


def __getattr__(name: str) -> Any:
    """兼容外部加载器访问 graph 属性，延迟到实际访问时才构建主图。"""
    if name == "graph":
        return get_graph()
    raise AttributeError(f"module {__name__!r} has no attribute {name}")
