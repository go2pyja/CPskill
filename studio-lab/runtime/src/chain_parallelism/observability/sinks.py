"""Log destinations.

``emit`` is synchronous and must not block: stdout writes immediately (AgentCore
forwards it to CloudWatch Logs), while S3 buffers in memory and uploads once on
``flush``. One request equals one log object, which is both cheaper and easier
to read than an object per line.
"""

from __future__ import annotations

import json
import logging
import sys
from typing import Any, Protocol, runtime_checkable

from chain_parallelism.infrastructure.s3 import S3ArtifactStore

logger = logging.getLogger("chain_parallelism.observability")


@runtime_checkable
class LogSink(Protocol):
    def emit(self, payload: dict[str, Any]) -> None: ...

    async def flush(self) -> None: ...


class StdoutSink:
    """JSON lines on stdout — the AgentCore Runtime path into CloudWatch."""

    def __init__(self, stream: Any = None) -> None:
        self._stream = stream

    def emit(self, payload: dict[str, Any]) -> None:
        stream = self._stream or sys.stdout
        print(json.dumps(payload, ensure_ascii=False), file=stream, flush=True)

    async def flush(self) -> None:
        return None


class S3Sink:
    """Buffers records and writes one JSONL object per run."""

    def __init__(self, store: S3ArtifactStore, key: str) -> None:
        self._store = store
        self._key = key
        self._rows: list[dict[str, Any]] = []

    @property
    def key(self) -> str:
        return self._key

    def emit(self, payload: dict[str, Any]) -> None:
        self._rows.append(payload)

    async def flush(self) -> None:
        if not self._rows:
            return
        rows, self._rows = self._rows, []
        await self._store.put_jsonl(self._key, rows)


class MemorySink:
    """Collects records in memory. Used by the tests."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.flushes = 0

    def emit(self, payload: dict[str, Any]) -> None:
        self.rows.append(payload)

    async def flush(self) -> None:
        self.flushes += 1


class CompositeSink:
    """Fans out to several sinks, isolating each one's failures.

    A broken sink must not take down the run, nor prevent the other sinks from
    receiving the record.
    """

    def __init__(self, *sinks: LogSink) -> None:
        self._sinks = tuple(sinks)

    def emit(self, payload: dict[str, Any]) -> None:
        for sink in self._sinks:
            try:
                sink.emit(payload)
            except Exception as exc:  # noqa: BLE001 - telemetry must not raise
                logger.error("log sink %s failed to emit: %s", type(sink).__name__, exc)

    async def flush(self) -> None:
        for sink in self._sinks:
            try:
                await sink.flush()
            except Exception as exc:  # noqa: BLE001 - telemetry must not raise
                logger.error("log sink %s failed to flush: %s", type(sink).__name__, exc)


__all__ = ["CompositeSink", "LogSink", "MemorySink", "S3Sink", "StdoutSink"]
