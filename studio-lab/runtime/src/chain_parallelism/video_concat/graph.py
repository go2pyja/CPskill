"""Video concat graph: START → concat_videos → END.

One node so LangSmith records the full wait (async Lambda + S3 poll) as a
single step. The worker itself is not traced.
"""

from __future__ import annotations

from typing import Any

from langgraph.graph import END, START, StateGraph

from chain_parallelism.video_concat.context import ConcatContext
from chain_parallelism.video_concat.nodes import ConcatState, concat_videos_node

_concat_graph: Any = None


def build_concat_graph(*, checkpointer: Any = None) -> Any:
    builder = StateGraph(ConcatState, context_schema=ConcatContext)
    builder.add_node("concat_videos", concat_videos_node)
    builder.add_edge(START, "concat_videos")
    builder.add_edge("concat_videos", END)
    return builder.compile(checkpointer=checkpointer)


def get_concat_graph() -> Any:
    global _concat_graph
    if _concat_graph is None:
        _concat_graph = build_concat_graph()
    return _concat_graph


def reset_concat_graph() -> None:
    global _concat_graph
    _concat_graph = None


def __getattr__(name: str) -> Any:
    if name == "graph":
        return get_concat_graph()
    raise AttributeError(f"module {__name__!r} has no attribute {name}")


__all__ = ["build_concat_graph", "get_concat_graph", "reset_concat_graph"]
