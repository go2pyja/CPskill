"""The ``concat_videos`` LangGraph node. LangSmith traces this as one step."""

from __future__ import annotations

from typing import Any, TypedDict

from langgraph.runtime import Runtime

from chain_parallelism.video_concat.client import ConcatJobResult
from chain_parallelism.video_concat.context import ConcatContext


class ConcatState(TypedDict, total=False):
    task_id: str
    urls: list[str]
    output_uri: str
    job_id: str
    mode: str


async def concat_videos_node(
    state: ConcatState,
    runtime: Runtime[ConcatContext],
) -> dict[str, Any]:
    context = runtime.context
    urls = list(state.get("urls") or [])
    params = {"clip_count": len(urls)}
    async with context.reporter.step("concat_videos", params=params) as handle:
        result: ConcatJobResult = await context.client.run(task_id=context.task_id, urls=urls)
        handle.record.params["job_id"] = result.job_id
        handle.record.params["mode"] = result.mode
        handle.record.params["request_id"] = result.request_id
        handle.set_output(result.output_uri)
        key = await context.reporter.put_artifact(
            "concat_result",
            {
                "output_uri": result.output_uri,
                "job_id": result.job_id,
                "mode": result.mode,
                "clip_count": result.clip_count,
                "request_id": result.request_id,
            },
        )
        handle.set_artifact(key)
        return {
            "output_uri": result.output_uri,
            "job_id": result.job_id,
            "mode": result.mode,
        }


__all__ = ["ConcatState", "concat_videos_node"]
