"""Structured records produced by a pipeline run.

A record holds *measurements*, never payloads: prompts and model outputs are
represented by their length and a short hash. Artifacts are uploaded to S3
separately, so copying them into the log would only inflate it. Keeping the full
text out of the record type makes that a structural guarantee rather than a
convention any future profile could break.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal

Status = Literal["ok", "error", "awaiting_input", "blocked", "cancelled", "partial"]

_PROMPT_HASH_CHARS = 12


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def digest(text: str) -> str:
    """Short content hash, enough to tell prompt versions apart."""

    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:_PROMPT_HASH_CHARS]


@dataclass(frozen=True)
class TokenUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0

    def __add__(self, other: TokenUsage) -> TokenUsage:
        return TokenUsage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            total_tokens=self.total_tokens + other.total_tokens,
        )

    def as_dict(self) -> dict[str, int]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
        }

    @classmethod
    def from_message(cls, message: Any) -> TokenUsage | None:
        """Read LangChain ``usage_metadata`` off an AIMessage."""

        usage = getattr(message, "usage_metadata", None)
        if not isinstance(usage, Mapping):
            return None
        total = int(usage.get("total_tokens") or 0)
        input_tokens = int(usage.get("input_tokens") or 0)
        output_tokens = int(usage.get("output_tokens") or 0)
        return cls(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=total or input_tokens + output_tokens,
        )


@dataclass(frozen=True)
class ModelPrice:
    """USD per million tokens."""

    input_usd_per_mtok: float
    output_usd_per_mtok: float


class PriceBook:
    """Turns token counts into money, when prices are configured.

    Without this the run log can only report tokens, and comparing a high-tier
    plan against three low-tier extractions stays guesswork.
    """

    def __init__(self, raw: Mapping[str, Mapping[str, float]] | None = None) -> None:
        self._prices: dict[str, ModelPrice] = {}
        for model, entry in (raw or {}).items():
            try:
                self._prices[model] = ModelPrice(
                    input_usd_per_mtok=float(entry["input"]),
                    output_usd_per_mtok=float(entry["output"]),
                )
            except (KeyError, TypeError, ValueError):
                # A malformed price entry must not break a run; the cost field
                # is simply omitted for that model.
                continue

    def __bool__(self) -> bool:
        return bool(self._prices)

    def cost_usd(self, model: str, usage: TokenUsage | None) -> float | None:
        price = self._prices.get(model)
        if price is None or usage is None:
            return None
        cost = (
            usage.input_tokens * price.input_usd_per_mtok
            + usage.output_tokens * price.output_usd_per_mtok
        ) / 1_000_000
        return round(cost, 6)


@dataclass
class StepRecord:
    """One LLM step (or one pure-code step) of a stage."""

    task_id: str
    stage: str
    step: str
    status: Status = "ok"
    started_at: datetime = field(default_factory=utc_now)
    duration_ms: int = 0
    model: str | None = None
    params: dict[str, Any] = field(default_factory=dict)
    usage: TokenUsage | None = None
    cost_usd: float | None = None
    artifact_key: str | None = None
    run_id: str | None = None
    trace_url: str | None = None
    #: Node-level attempt number, counted across LangGraph retries.
    attempts: int = 1
    error_type: str | None = None
    error_message: str | None = None
    #: Dotted field paths from a pydantic ValidationError.
    error_fields: list[str] = field(default_factory=list)
    #: HTTP status when the failure came from the gateway.
    error_status_code: int | None = None
    prompt_chars: int | None = None
    prompt_digest: str | None = None
    output_chars: int | None = None
    schema_chars: int | None = None


@dataclass
class RunRecord:
    """Whole-stage summary, emitted once at the end of a run."""

    task_id: str
    stage: str
    status: Status = "ok"
    started_at: datetime = field(default_factory=utc_now)
    duration_ms: int = 0
    profile: str = "standard"
    steps_ok: list[str] = field(default_factory=list)
    steps_failed: list[str] = field(default_factory=list)
    usage: TokenUsage = field(default_factory=TokenUsage)
    cost_usd: float | None = None
    artifact_keys: dict[str, str] = field(default_factory=dict)
    run_id: str | None = None
    trace_url: str | None = None
    error_type: str | None = None
    error_message: str | None = None


__all__ = [
    "ModelPrice",
    "PriceBook",
    "RunRecord",
    "Status",
    "StepRecord",
    "TokenUsage",
    "digest",
    "utc_now",
]
