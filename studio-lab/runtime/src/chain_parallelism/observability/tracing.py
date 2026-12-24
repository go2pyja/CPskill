"""LangSmith enrichment.

Basic tracing needs no code: the LangSmith SDK picks up ``LANGSMITH_TRACING`` /
``LANGSMITH_API_KEY`` / ``LANGSMITH_PROJECT`` from the process environment. What
it cannot do on its own is name the runs usefully or tag them with the task and
the parameters actually in effect, which is what this module adds.

The link back matters as much as the trace itself: every step record carries the
LangSmith run id and URL, so a line in an S3 log leads straight to the trace.

This module never touches the environment. State is queried through the SDK
(:func:`tracing_enabled`), so typed settings remain the single config source.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import Any

from langchain_core.runnables import RunnableConfig
from langchain_core.runnables.config import var_child_runnable_config
from langsmith import get_current_run_tree, tracing_context
from langsmith import utils as langsmith_utils

from chain_parallelism.config import Settings, get_settings

logger = logging.getLogger("chain_parallelism.observability.tracing")

#: Resolving a run URL asks LangSmith for the tenant once. If that fails there is
#: no point retrying for every subsequent step of the process.
_url_resolution_available = True


@contextmanager
def private_model_inputs(config: RunnableConfig):
    """Suspend raw model-input tracing for a call containing signed media URLs."""
    private_config = {**config, "callbacks": []}
    token = var_child_runnable_config.set(private_config)
    try:
        with tracing_context(enabled=False, parent=False):
            yield private_config
    finally:
        var_child_runnable_config.reset(token)


def tracing_enabled() -> bool:
    """Whether the LangSmith SDK considers tracing active."""

    try:
        return bool(langsmith_utils.tracing_is_enabled())
    except Exception:  # noqa: BLE001 - never fail a run over telemetry state
        return False


def warn_if_misconfigured(settings: Settings | None = None) -> None:
    """Flag the common mistake of setting LANGSMITH_* only in ``.env``.

    Typed settings read ``.env`` directly without exporting it, while the
    LangSmith SDK reads the process environment. Locally the CLI loads ``.env``
    into the environment; in the Runtime ``deploy.py`` forwards the variables.
    """

    resolved = settings or get_settings()
    if resolved.langsmith_tracing and not tracing_enabled():
        logger.warning(
            "LANGSMITH_TRACING is set in settings but the LangSmith SDK is not "
            "tracing; the variables are missing from the process environment"
        )


def current_run_ids() -> tuple[str | None, str | None]:
    """``(run_id, trace_id)`` of the run currently executing, if traced."""

    try:
        run = get_current_run_tree()
    except Exception:  # noqa: BLE001 - telemetry must not raise
        return None, None
    if run is None:
        return None, None
    trace_id = getattr(run, "trace_id", None)
    return str(run.id), str(trace_id) if trace_id else None


def current_trace_url() -> str | None:
    """Best-effort LangSmith URL for the run currently executing."""

    global _url_resolution_available
    if not _url_resolution_available:
        return None
    try:
        run = get_current_run_tree()
        if run is None:
            return None
        return run.get_url()
    except Exception as exc:  # noqa: BLE001 - telemetry must not raise
        _url_resolution_available = False
        logger.debug("could not resolve a LangSmith run url: %s", exc)
        return None


def root_run_config(
    *,
    stage: str,
    task_id: str,
    profile: str,
    steps: dict[str, Any] | None = None,
) -> RunnableConfig:
    """Config for the top-level ``graph.ainvoke`` call."""

    return RunnableConfig(
        run_name=f"{stage}:{task_id}",
        tags=[f"stage:{stage}", f"profile:{profile}"],
        metadata={
            "task_id": task_id,
            "stage": stage,
            "report_profile": profile,
            "steps": steps or {},
        },
    )


def step_run_config(
    *,
    stage: str,
    step: str,
    task_id: str,
    model: str,
    params: dict[str, Any] | None = None,
    schema_version: str | None = None,
) -> RunnableConfig:
    """Config for one model call inside a node.

    Callbacks are inherited from the ambient LangChain context, so the run still
    nests under the node and the graph.
    """

    metadata: dict[str, Any] = {
        "task_id": task_id,
        "stage": stage,
        "step": step,
        "model": model,
        **(params or {}),
    }
    if schema_version:
        metadata["schema_version"] = schema_version
    return RunnableConfig(
        run_name=f"{stage}.{step}",
        tags=[f"stage:{stage}", f"step:{step}", f"model:{model}"],
        metadata=metadata,
    )


__all__ = [
    "current_run_ids",
    "current_trace_url",
    "private_model_inputs",
    "root_run_config",
    "step_run_config",
    "tracing_enabled",
    "warn_if_misconfigured",
]
