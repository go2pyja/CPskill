"""The reporter nodes talk to.

A node opens ``async with reporter.step(...)`` and gets timing, token usage,
cost, artifact keys, trace links and error classification for free. Records go
through the active profile before reaching the sinks, so a node never needs to
know how verbose the current run is.

Artifacts are uploaded as soon as the step that produced them finishes. If a
later step fails, everything produced up to that point is already in S3 and can
be inspected instead of being lost with the run.
"""

from __future__ import annotations

import logging
from asyncio import CancelledError
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from time import perf_counter
from typing import Any

from chain_parallelism.config import Settings, get_settings
from chain_parallelism.infrastructure.s3 import S3ArtifactStore
from chain_parallelism.infrastructure.storage import put_required_json
from chain_parallelism.observability import tracing
from chain_parallelism.observability.model_calls import ModelCallRecorder, recorder_from_settings
from chain_parallelism.observability.profiles import ReportProfile, resolve_profile
from chain_parallelism.observability.records import (
    PriceBook,
    RunRecord,
    StepRecord,
    TokenUsage,
    digest,
    utc_now,
)
from chain_parallelism.observability.sinks import CompositeSink, LogSink, S3Sink, StdoutSink

logger = logging.getLogger("chain_parallelism.observability.reporter")

#: Long enough to identify a failure, short enough to keep log lines readable.
MAX_ERROR_CHARS = 600
MAX_ERROR_FIELDS = 20


class StepHandle:
    """Write-only view of the record for the step currently running."""

    __slots__ = ("record",)

    def __init__(self, record: StepRecord) -> None:
        self.record = record

    def set_usage(self, message: Any) -> None:
        """Read ``usage_metadata`` from an AIMessage."""

        usage = TokenUsage.from_message(message)
        if usage is not None:
            self.record.usage = usage

    def set_prompt(self, *parts: str) -> None:
        text = "\n".join(part for part in parts if part)
        self.record.prompt_chars = len(text)
        self.record.prompt_digest = digest(text)

    def set_output(self, text: str) -> None:
        self.record.output_chars = len(text)

    def set_schema_chars(self, chars: int) -> None:
        self.record.schema_chars = chars

    def set_artifact(self, key: str | None) -> None:
        self.record.artifact_key = key


class RunReporter:
    """Collects step records for one run and reports them once per record."""

    def __init__(
        self,
        *,
        task_id: str,
        stage: str,
        profile: ReportProfile,
        sink: LogSink,
        store: S3ArtifactStore | None = None,
        price_book: PriceBook | None = None,
        call_recorder: ModelCallRecorder | None = None,
    ) -> None:
        self.task_id = task_id
        self.stage = stage
        self.profile = profile
        self._sink = sink
        self._store = store
        self._price_book = price_book or PriceBook()
        self._started_at = utc_now()
        self._started_perf = perf_counter()
        self._attempts: dict[str, int] = {}
        self._usage = TokenUsage()
        self._cost: float | None = None
        self._steps_ok: list[str] = []
        self._steps_failed: list[str] = []
        self._artifact_keys: dict[str, str] = {}
        self.call_recorder = call_recorder
        self.strict_artifacts = False

    @classmethod
    def from_settings(
        cls,
        *,
        task_id: str,
        stage: str,
        settings: Settings | None = None,
        profile_name: str | None = None,
        store: S3ArtifactStore | None = None,
        log_id: str | None = None,
        owner: dict[str, str] | None = None,
    ) -> RunReporter:
        """Build the production wiring: stdout plus a buffered S3 object."""

        resolved = settings or get_settings()
        profile = resolve_profile(profile_name or resolved.log_report_profile)
        artifact_store = store or S3ArtifactStore(
            bucket=resolved.s3_bucket,
            region=resolved.s3_region,
            endpoint_url=resolved.s3_endpoint_url,
            prefix=resolved.s3_prefix,
        )
        sink = CompositeSink(
            StdoutSink(),
            S3Sink(artifact_store, artifact_store.log_key(stage, log_id or task_id)),
        )
        return cls(
            task_id=task_id,
            stage=stage,
            profile=profile,
            sink=sink,
            store=artifact_store,
            price_book=PriceBook(resolved.model_price_table),
            call_recorder=recorder_from_settings(resolved, store=artifact_store, owner=owner),
        )

    # -- accessors ----------------------------------------------------------

    @property
    def artifact_keys(self) -> dict[str, str]:
        return dict(self._artifact_keys)

    @property
    def usage(self) -> TokenUsage:
        return self._usage

    @property
    def cost_usd(self) -> float | None:
        return self._cost

    # -- steps --------------------------------------------------------------

    @asynccontextmanager
    async def step(
        self,
        name: str,
        *,
        model: str | None = None,
        params: Mapping[str, Any] | None = None,
        stage: str | None = None,
    ) -> AsyncIterator[StepHandle]:
        """Measure one step. Exceptions are recorded, then re-raised.

        Re-raising is deliberate: the LangGraph retry policy and the caller's
        error handling stay in charge of control flow; this only observes.
        """

        self._attempts[name] = self._attempts.get(name, 0) + 1
        record = StepRecord(
            task_id=self.task_id,
            stage=stage or self.stage,
            step=name,
            started_at=utc_now(),
            model=model,
            params=dict(params or {}),
            attempts=self._attempts[name],
        )
        started = perf_counter()
        try:
            yield StepHandle(record)
        except (Exception, CancelledError) as exc:
            record.status = "error"
            _describe_error(record, exc)
            raise
        finally:
            record.duration_ms = int((perf_counter() - started) * 1000)
            record.run_id, _ = tracing.current_run_ids()
            record.trace_url = tracing.current_trace_url()
            record.cost_usd = self._price_book.cost_usd(record.model or "", record.usage)
            self._accumulate(record)
            self.emit(record)

    def _accumulate(self, record: StepRecord) -> None:
        if record.usage is not None:
            self._usage = self._usage + record.usage
        if record.cost_usd is not None:
            self._cost = (self._cost or 0.0) + record.cost_usd
        if record.status == "error":
            self._steps_failed.append(record.step)
        elif record.status == "ok":
            self._steps_ok.append(record.step)
        if record.artifact_key:
            self._artifact_keys[record.step] = record.artifact_key

    # -- artifacts ----------------------------------------------------------

    async def put_artifact(self, name: str, payload: Any, *, stage: str | None = None, required: bool | None = None) -> str | None:
        """保存阶段产物；持久化任务的必要产物失败时上抛，普通观测允许失败。

        :param name: 产物名称。
        :param payload: JSON 产物。
        :param stage: 所属阶段，缺省使用报告器阶段。
        :param required: 是否必须保存；缺省遵循当前任务的 strict_artifacts。
        """

        if self._store is None:
            return None
        key = self._store.artifact_key(stage or self.stage, self.task_id, name)
        must_save = self.strict_artifacts if required is None else required
        if must_save:
            await put_required_json(self._store, key, payload)
            ok = True
        else:
            ok = await self._store.put_json(key, payload)
        if ok and stage:
            self._artifact_keys[f"{stage}.{name}"] = key
        return key if ok else None

    @property
    def store(self) -> Any:
        """Shared task store, also used for product images."""
        return self._store

    # -- reporting ----------------------------------------------------------

    def emit(self, record: StepRecord | RunRecord) -> None:
        payload = self.profile.render(record)
        if payload is None:
            return
        self._sink.emit(payload)

    async def finish(
        self,
        *,
        status: str = "ok",
        error: BaseException | None = None,
    ) -> RunRecord:
        """Emit the run summary and flush buffered sinks."""

        record = RunRecord(
            task_id=self.task_id,
            stage=self.stage,
            status="error" if error is not None else status,
            started_at=self._started_at,
            duration_ms=int((perf_counter() - self._started_perf) * 1000),
            profile=self.profile.name,
            steps_ok=list(self._steps_ok),
            steps_failed=list(self._steps_failed),
            usage=self._usage,
            cost_usd=round(self._cost, 6) if self._cost is not None else None,
            artifact_keys=dict(self._artifact_keys),
        )
        record.run_id, _ = tracing.current_run_ids()
        record.trace_url = tracing.current_trace_url()
        if error is not None:
            record.error_type = type(error).__name__
            record.error_message = str(error)[:MAX_ERROR_CHARS]
        try:
            self.emit(record)
            await self._sink.flush()
        finally:
            try:
                if self.call_recorder is not None:
                    await self.call_recorder.finish_task(self.task_id, record.status, record.error_message)
            finally:
                await self.aclose()
        return record

    async def aclose(self) -> None:
        """关闭可选的模型计量资源；任务被取消时也可重复调用。"""
        if self.call_recorder is not None:
            try:
                await self.call_recorder.close()
            except Exception as exc:
                # 清理故障不能把已完成模型工作改判失败，避免用户重复付费重跑。
                logger.error("模型计量资源关闭失败 error_type=%s", type(exc).__name__)


def _describe_error(record: StepRecord, exc: BaseException) -> None:
    """Classify a failure without importing the layers that raise it.

    Attributes are duck-typed so this module stays independent of the gateway
    and of pydantic; anything exposing ``status_code`` or ``errors()`` is read.
    """

    record.error_type = type(exc).__name__
    record.error_message = str(exc)[:MAX_ERROR_CHARS]

    status_code = getattr(exc, "status_code", None)
    if isinstance(status_code, int):
        record.error_status_code = status_code

    errors = getattr(exc, "errors", None)
    if callable(errors):
        try:
            details = errors()
        except Exception:  # noqa: BLE001 - telemetry must not raise
            return
        if isinstance(details, list):
            record.error_fields = [
                ".".join(str(part) for part in item.get("loc", ()))
                for item in details[:MAX_ERROR_FIELDS]
                if isinstance(item, Mapping)
            ]


__all__ = ["MAX_ERROR_CHARS", "RunReporter", "StepHandle"]
