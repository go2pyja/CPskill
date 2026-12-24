"""Report profiles: the strategy that decides *what* gets reported.

Only the content varies. Destinations are fixed (stdout plus S3) and live in
:mod:`sinks`, which keeps the two concerns from leaking into each other.

``render`` returning ``None`` means "drop this record entirely" — that is how
the minimal profile keeps successful steps out of the log without the caller
needing to know which profile is active.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Protocol, runtime_checkable

from chain_parallelism.observability.records import RunRecord, StepRecord


@runtime_checkable
class ReportProfile(Protocol):
    """Strategy interface."""

    name: str

    def render(self, record: StepRecord | RunRecord) -> dict[str, Any] | None: ...


def _drop_empty(payload: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in payload.items() if value not in (None, [], {})}


def _error_fields(record: StepRecord | RunRecord) -> dict[str, Any]:
    return {
        "error_type": record.error_type,
        "error_message": record.error_message,
    }


class MinimalProfile:
    """Failures only. For production runs where logs are a cost, not a tool."""

    name = "minimal"

    def render(self, record: StepRecord | RunRecord) -> dict[str, Any] | None:
        if record.status != "error":
            return None
        payload: dict[str, Any] = {
            "event": "step" if isinstance(record, StepRecord) else "run",
            "task_id": record.task_id,
            "stage": record.stage,
            "status": record.status,
            "timestamp": record.started_at.isoformat(),
            **_error_fields(record),
        }
        if isinstance(record, StepRecord):
            payload["step"] = record.step
        return _drop_empty(payload)


class StandardProfile:
    """Timing, tokens, cost, effective parameters, artifact keys, trace links."""

    name = "standard"

    def render(self, record: StepRecord | RunRecord) -> dict[str, Any] | None:
        if isinstance(record, StepRecord):
            return _drop_empty(
                {
                    "event": "step",
                    "task_id": record.task_id,
                    "stage": record.stage,
                    "step": record.step,
                    "status": record.status,
                    "timestamp": record.started_at.isoformat(),
                    "duration_ms": record.duration_ms,
                    "model": record.model,
                    "params": record.params,
                    "usage": record.usage.as_dict() if record.usage else None,
                    "cost_usd": record.cost_usd,
                    "artifact_key": record.artifact_key,
                    "trace_url": record.trace_url,
                    **_error_fields(record),
                }
            )
        return _drop_empty(
            {
                "event": "run",
                "task_id": record.task_id,
                "stage": record.stage,
                "status": record.status,
                "timestamp": record.started_at.isoformat(),
                "duration_ms": record.duration_ms,
                "profile": record.profile,
                "steps_ok": record.steps_ok,
                "steps_failed": record.steps_failed,
                "usage": record.usage.as_dict(),
                "cost_usd": record.cost_usd,
                "artifact_keys": record.artifact_keys,
                "trace_url": record.trace_url,
                **_error_fields(record),
            }
        )


class DebugProfile(StandardProfile):
    """Standard plus the fields needed to explain a bad or expensive run.

    Still no prompt or output text: the record type does not carry it, only
    lengths and a digest for telling prompt versions apart.
    """

    name = "debug"

    def render(self, record: StepRecord | RunRecord) -> dict[str, Any] | None:
        payload = super().render(record)
        if payload is None:
            return None
        if isinstance(record, StepRecord):
            payload.update(
                _drop_empty(
                    {
                        "attempts": record.attempts,
                        "prompt_chars": record.prompt_chars,
                        "prompt_digest": record.prompt_digest,
                        "output_chars": record.output_chars,
                        "schema_chars": record.schema_chars,
                        "error_fields": record.error_fields,
                        "error_status_code": record.error_status_code,
                    }
                )
            )
        else:
            payload["run_id"] = record.run_id
            payload = _drop_empty(payload)
        return payload


PROFILES: Mapping[str, ReportProfile] = {
    profile.name: profile
    for profile in (MinimalProfile(), StandardProfile(), DebugProfile())
}
DEFAULT_PROFILE = "standard"


def resolve_profile(name: str) -> ReportProfile:
    try:
        return PROFILES[name]
    except KeyError:
        raise ValueError(
            f"unknown report profile {name!r}; expected one of {sorted(PROFILES)}"
        ) from None


__all__ = [
    "DEFAULT_PROFILE",
    "PROFILES",
    "DebugProfile",
    "MinimalProfile",
    "ReportProfile",
    "StandardProfile",
    "resolve_profile",
]
