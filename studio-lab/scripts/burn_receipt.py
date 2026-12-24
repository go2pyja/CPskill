"""Compatibility for successful subtitle jobs whose worker omits duration_ms."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from tempfile import TemporaryDirectory

from chain_parallelism.observability.lambda_invoke import LambdaInvoker
from chain_parallelism.video_concat.client import ConcatClient, STATUS_SUCCEEDED
from chain_parallelism.video_concat.context import _lambda_region
from chain_parallelism.video_concat.errors import ConcatJobError
from view import digest


def _probe(path: Path) -> int:
    executable = shutil.which("ffprobe")
    if not executable:
        raise ConcatJobError("字幕已烧录，回执缺时长。请安装 FFmpeg 并将 ffprobe 加入 PATH 后核验原片。")
    try:
        # A local, hash-verified MP4 only. No external tracks or network protocols.
        result = subprocess.run(
            [executable, "-v", "error", "-protocol_whitelist", "file", "-f", "mov",
             "-enable_drefs", "0", "-select_streams", "v:0", "-show_entries",
             "format=duration:stream=width,height", "-of", "json", str(path)],
            capture_output=True, stdin=subprocess.DEVNULL, timeout=60, check=True,
        )
        data = json.loads(result.stdout)
        stream = data["streams"][0]
        duration = Decimal(data["format"]["duration"])
        if not duration.is_finite() or duration <= 0 or min(stream["width"], stream["height"]) <= 0:
            raise ValueError
        return int((duration * 1000).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except (OSError, subprocess.SubprocessError, InvalidOperation, KeyError, IndexError, TypeError, ValueError) as exc:
        raise ConcatJobError("无法实测字幕成片时长，请检查原片和 ffprobe。") from exc


@dataclass(frozen=True)
class _PendingMeasurement:
    payload: dict
    status: dict
    request_id: str


class LabConcatClient(ConcatClient):
    def __init__(self, *, run_dir, **kwargs):
        super().__init__(**kwargs)
        self.run_dir = Path(run_dir)

    def _subtitle_result(self, payload, status, request_id):
        # The parent has already matched task, job, operation, revision and digest.
        # Defer only this response to the async burn method, never block the event loop.
        if (
            payload["operation"] == "burn_subtitles"
            and payload.get("max_duration_ms")
            and status.get("status") == STATUS_SUCCEEDED
            and status.get("duration_ms") is None
        ):
            if (
                payload["task_id"] != self._store.lab_id
                or status.get("output_uri") != self._store.object_url(payload["output_key"])
                or status.get("clip_count") != payload["clip_count"]
            ):
                raise ConcatJobError("字幕处理输出与本次实验预约不匹配。")
            return _PendingMeasurement(payload, status, request_id)
        return super()._subtitle_result(payload, status, request_id)

    async def burn_subtitles(self, **kwargs):
        result = await super().burn_subtitles(**kwargs)
        if not isinstance(result, _PendingMeasurement):
            return result
        return await asyncio.to_thread(self._measure, result)

    def _measure(self, pending):
        payload, status = pending.payload, pending.status
        expected = status.get("output_sha256")
        if not isinstance(expected, str) or not re.fullmatch("[0-9a-f]{64}", expected):
            raise ConcatJobError("字幕回执缺少时长且未提供有效的成片 SHA-256，无法核验。")
        uri = status["output_uri"]
        with TemporaryDirectory(dir=self.run_dir) as tmp:
            path = Path(tmp) / "burn.mp4"
            try:
                self._store.client().download_file(self._store.bucket, payload["output_key"], str(path))
            except Exception as exc:
                raise ConcatJobError("已烧录字幕，但下载成片核验时长失败。") from exc
            with path.open("rb") as f:
                if hashlib.file_digest(f, "sha256").hexdigest() != expected:
                    raise ConcatJobError("字幕成片的 SHA-256 与烧录回执不一致。")
            measured = _probe(path)
            # Validate the measured value under the original delivery limit. Never
            # rewrite the remote status or use the requested clip length as evidence.
            result = super()._subtitle_result(payload, {**status, "duration_ms": measured}, pending.request_id)
            dest = self.run_dir / (digest(uri)[:24] + ".mp4")
            path.replace(dest)
            self._store.verified_videos[uri] = (dest, expected)
            return {**result, "duration_source": "ffprobe", "content_sha256": expected}


def build_client(settings, store, run_dir):
    """Mirror the runtime's concat context. Only the subtitle result handler differs."""
    return LabConcatClient(
        run_dir=run_dir, store=store,
        invoker=LambdaInvoker(region=_lambda_region(settings.concat_lambda_arn, settings.s3_region)),
        function_arn=settings.concat_lambda_arn,
        poll_interval=settings.concat_poll_interval,
        poll_timeout=settings.concat_poll_timeout,
        max_clips=settings.concat_max_clips,
        sleep=asyncio.sleep,
    )
