"""Async concat: Event-invoke the worker, then poll the S3 status object."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urlsplit

from chain_parallelism.config import MAX_CONCAT_CLIPS as MAX_CLIPS
from chain_parallelism.infrastructure.s3 import JSON_CONTENT_TYPE, S3DownloadError
from chain_parallelism.observability.lambda_invoke import LambdaInvokeError
from chain_parallelism.ownership_paths import split_owner_prefix, validate_media_sources
from chain_parallelism.video_concat.errors import (
    ConcatConfigError,
    ConcatInvokeError,
    ConcatJobError,
    ConcatTimeoutError,
)

logger = logging.getLogger("chain_parallelism.video_concat")

MIN_CLIPS = 2
STATUS_SUCCEEDED = "succeeded"
STATUS_FAILED = "failed"
EPISODE_DIRECTOR_LIMIT_SECONDS = 600
EPISODE_MAX_DURATION_MS = (EPISODE_DIRECTOR_LIMIT_SECONDS + 15) * 1000
LEGACY_EPISODE_MAX_DURATION_MS = 315_000


def legacy_delivery_limit_ms(task_id: str | None) -> int:
    """Recover the exact cap used in pre-10-minute delivery and ASR journal identities."""
    return LEGACY_EPISODE_MAX_DURATION_MS


class JobStore(Protocol):
    bucket: str
    region: str
    prefix: str

    def media_key(self, task_id: str, name: str) -> str: ...

    def concat_status_key(self, task_id: str, job_id: str) -> str: ...

    def object_url(self, key: str) -> str: ...

    async def get_json(self, key: str) -> dict[str, Any] | None: ...

    async def claim_json(self, key: str, payload: Any) -> bool: ...

    async def put_bytes(self, key: str, body: bytes, content_type: str) -> None: ...


class JobInvoker(Protocol):
    async def invoke_event(self, function_name: str, payload: dict[str, Any]) -> str: ...


Sleep = Callable[[float], Awaitable[None]]


@dataclass(frozen=True)
class ConcatJobResult:
    output_uri: str
    job_id: str
    mode: str
    request_id: str
    clip_count: int


def drama_filename(task_id: str, revision: str | None = None) -> str:
    tid = task_id.strip()
    if not tid or "/" in tid or "\\" in tid:
        raise ConcatConfigError("task_id must be a file-safe token without slashes")
    if revision is not None and not re.fullmatch(r"[a-f0-9]{64}", revision):
        raise ConcatConfigError("revision must be a 64-character lowercase SHA-256 digest")
    suffix = "_ifc_" + revision if revision is not None else ""
    return f"drama_{tid}{suffix}.mp4"


def validate_urls(urls: list[str], *, max_clips: int = MAX_CLIPS) -> list[str]:
    cleaned: list[str] = []
    for item in urls:
        text = item.strip()
        if not text:
            raise ConcatConfigError("urls must not contain blank entries")
        if not (
            text.startswith("s3://")
            or text.startswith("https://")
            or text.startswith("http://")
        ):
            raise ConcatConfigError(f"unsupported url scheme: {text.split('?', 1)[0]}")
        cleaned.append(text)
    cap = min(max(max_clips, MIN_CLIPS), MAX_CLIPS)
    if not MIN_CLIPS <= len(cleaned) <= cap:
        raise ConcatConfigError(f"urls must contain {MIN_CLIPS}–{cap} clips")
    return cleaned


@runtime_checkable
class ConcatRunner(Protocol):
    async def run(self, *, task_id: str, urls: list[str]) -> ConcatJobResult: ...


@dataclass(frozen=True)
class _RevisionRunner:
    """A scoped runner preserves the existing run protocol and the root task ID."""

    client: ConcatClient
    revision: str

    async def run(self, *, task_id: str, urls: list[str]) -> ConcatJobResult:
        return await self.client.run(task_id=task_id, urls=urls, revision=self.revision)


class ConcatClient:
    """Submit a concat job and wait for the worker's S3 status object."""

    def __init__(
        self,
        *,
        store: JobStore,
        invoker: JobInvoker,
        function_arn: str,
        poll_interval: float = 2.0,
        poll_timeout: float = 720.0,
        max_clips: int = MAX_CLIPS,
        sleep: Sleep,
    ) -> None:
        self._store = store
        self._invoker = invoker
        self._function_arn = function_arn.strip()
        self._poll_interval = poll_interval
        self._poll_timeout = poll_timeout
        self._max_clips = max_clips
        self._sleep = sleep

    @property
    def max_clips(self) -> int:
        return min(max(self._max_clips, MIN_CLIPS), MAX_CLIPS)

    def for_revision(self, revision: str) -> ConcatRunner:
        """Isolate a revised film without changing ownership of its output files."""
        drama_filename("validation", revision)
        return _RevisionRunner(self, revision)

    async def prepare_subtitles(
        self, *, task_id: str, urls: list[str], revision: str, retry_failed: bool = False,
        edits: list | None = None, episode_limit: bool = False, max_duration_ms: int = EPISODE_MAX_DURATION_MS,
    ) -> dict[str, Any]:
        """一次调用完成干净成片与音轨准备；单段视频也允许进入字幕流程。"""
        if not isinstance(urls, list) or not 1 <= len(urls) <= self.max_clips:
            raise ConcatConfigError(f"字幕源视频数量必须为 1–{self.max_clips}")
        clips = validate_urls(urls if len(urls) > 1 else urls * 2, max_clips=self.max_clips)
        if len(urls) == 1:
            clips = clips[:1]
        return await self._subtitle_operation(
            task_id=task_id, revision=revision, operation="prepare_subtitles",
            inputs={"urls": clips, **({"edits": edits} if edits else {}),
                    **({"max_duration_ms": max_duration_ms} if episode_limit else {})},
            clip_count=len(clips), retry_failed=retry_failed,
        )

    async def render_edits(self, *, task_id, urls, revision, edits, retry_failed=False):
        if not (isinstance(edits, list) and len(edits) == len(urls)
                and 1 <= len(urls) <= self.max_clips and any(edits)):
            raise ConcatConfigError("剪辑区间与源片清单不匹配")
        return await self._subtitle_operation(task_id=task_id, revision=revision, operation="render_edits",
            inputs={"urls": urls, "edits": edits}, clip_count=len(urls), retry_failed=retry_failed)

    async def render_episode(self, *, task_id, urls, revision, edits=None, retry_failed=False,
                             max_duration_ms=EPISODE_MAX_DURATION_MS):
        """Measure the actual output even for a single unedited clip."""
        if not 1 <= len(urls) <= self.max_clips or (edits and len(edits) != len(urls)):
            raise ConcatConfigError("单集片段或剪辑清单无效")
        return await self._subtitle_operation(task_id=task_id, revision=revision, operation="render_episode",
            inputs={"urls": urls, "max_duration_ms": max_duration_ms,
                    **({"edits": edits} if edits else {})},
            clip_count=len(urls), retry_failed=retry_failed)

    async def burn_subtitles(
        self, *, task_id: str, video_uri: str, ass_uri: str,
        revision: str, clip_count: int, retry_failed: bool = False, episode_limit: bool = False,
        max_duration_ms: int = EPISODE_MAX_DURATION_MS,
    ) -> dict[str, Any]:
        """只消费现成视频与字幕；失败恢复不会再次执行 ASR。"""
        tid = task_id.strip()
        drama_filename(tid, revision)
        _task_media_key(video_uri, self._store, tid, extension="mp4")
        if urlsplit(video_uri).path.endswith("/" + drama_filename(tid, revision)):
            raise ConcatConfigError("字幕成片必须使用独立版本，不能覆盖无字幕母版")
        _task_media_key(ass_uri, self._store, tid,
                        filename=f"subtitles_{tid}_ifc_{revision}.ass")
        if type(clip_count) is not int or not 1 <= clip_count <= self.max_clips:
            raise ConcatConfigError("字幕成片的生成段数量无效")
        return await self._subtitle_operation(
            task_id=tid, revision=revision, operation="burn_subtitles",
            inputs={"urls": [video_uri], "ass_uri": ass_uri,
                    **({"max_duration_ms": max_duration_ms} if episode_limit else {})}, clip_count=clip_count,
            retry_failed=retry_failed,
        )

    async def _subtitle_operation(
        self, *, task_id: str, revision: str, operation: str,
        inputs: dict[str, Any], clip_count: int, retry_failed: bool = False,
    ) -> dict[str, Any]:
        """媒体操作各占一个提交许可；调用回执丢失时只跟踪原状态对象。"""
        tid = task_id.strip()
        filename = drama_filename(tid, revision)
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", tid):
            raise ConcatConfigError("字幕任务 ID 只允许英文字母、数字、下划线与短横线")
        validate_media_sources(inputs["urls"], bucket=self._store.bucket, prefix=self._store.prefix)
        if "max_duration_ms" in inputs:
            cap = inputs["max_duration_ms"]
            if type(cap) is not int or cap not in {EPISODE_MAX_DURATION_MS, LEGACY_EPISODE_MAX_DURATION_MS,
                                                   legacy_delivery_limit_ms(tid)}:
                raise ConcatConfigError("单集交付时长上限无效")
        if "edits" in inputs or inputs.get("max_duration_ms"):
            for uri in inputs["urls"]:
                _task_media_key(uri, self._store, tid, extension="mp4")
        identity = {"operation": operation, "revision": revision,
                    "inputs": inputs, "clip_count": clip_count}
        digest = hashlib.sha256(json.dumps(identity, sort_keys=True, ensure_ascii=False,
                                           separators=(",", ":")).encode()).hexdigest()
        prefix = self._store.prefix.strip("/")
        task_key = hashlib.sha256(tid.encode()).hexdigest()
        key = f"video_concat/jobs/{task_key}/{operation}/{revision}.json"
        if prefix:
            key = prefix + "/" + key
        base_key = key.removesuffix(".json")
        saved = await self._store.get_json(key)
        # 后继预约只在用户恢复、且原 worker 已明确失败时创建。
        # 后继键由上一任务 ID 决定，所以并发恢复争用同一个提交许可。
        for _ in range(128):
            if saved is None:
                break
            previous = self._subtitle_payload(saved, tid, identity, digest)
            next_key = base_key + "/retries/" + previous["job_id"] + ".json"
            following = await self._store.get_json(next_key)
            if following is not None:
                key, saved = next_key, following
                continue
            if retry_failed:
                old_status = await self._store.get_json(previous["status_key"])
                if isinstance(old_status, dict) and old_status.get("status") == STATUS_FAILED:
                    if any(old_status.get(k) != previous[k] for k in
                           ("job_id", "task_id", "operation", "revision", "input_digest")):
                        raise ConcatJobError("失败回执与预约身份不匹配；未重新提交")
                    key, saved = next_key, None
            break
        else:
            raise ConcatJobError("字幕媒体重试历史异常；未重新提交")
        claimed = False
        if saved is None:
            if not self._function_arn:
                raise ConcatConfigError("CONCAT_LAMBDA_ARN must be set to process subtitles")
            job_id = uuid.uuid4().hex
            payload = {
                "job_id": job_id, "task_id": tid, "operation": operation,
                "revision": revision, "input_digest": digest, "clip_count": clip_count,
                **inputs, "bucket": self._store.bucket,
                "output_key": self._store.media_key(tid, filename),
                "status_key": self._store.concat_status_key(tid, job_id),
                "region": self._store.region, "endpoint_url": _endpoint_url(self._store),
            }
            if operation == "prepare_subtitles":
                payload["audio_key"] = self._store.media_key(
                    tid, f"audio_{tid}_ifc_{revision}.wav")
            saved = {"version": 2, "input_digest": digest, "submission": "unknown",
                     "request_id": "", "payload": payload}
            claimed = await self._store.claim_json(key, saved)
            if not claimed:
                saved = await self._store.get_json(key)
        payload = self._subtitle_payload(saved, tid, identity, digest)
        request_id = str(saved.get("request_id") or "")
        if claimed:
            try:
                request_id = await self._invoker.invoke_event(self._function_arn, payload)
            except Exception as exc:
                raise ConcatInvokeError(
                    f"{operation} job {payload['job_id']} submission is uncertain; "
                    "resume only polls the saved status"
                ) from exc
            await self._store.put_bytes(key, json.dumps(
                {**saved, "submission": "submitted", "request_id": request_id},
                ensure_ascii=False).encode(), JSON_CONTENT_TYPE)

        elapsed, interval = 0.0, self._poll_interval
        for _ in range(max(1, int(self._poll_timeout / max(interval, 0.2)) + 8)):
            try:
                status = await self._store.get_json(payload["status_key"])
            except S3DownloadError:
                status = None
            if isinstance(status, dict):
                # 不接受其他任务或旧操作的状态，即使输出 URI 看起来合法。
                expected = {k: payload[k] for k in
                            ("job_id", "task_id", "operation", "revision", "input_digest")}
                if any(status.get(k) != value for k, value in expected.items()):
                    raise ConcatJobError("字幕处理状态与当前任务身份不匹配")
                if status.get("status") == STATUS_FAILED:
                    raise ConcatJobError(str(status.get("error") or "字幕媒体处理失败"))
                if status.get("status") == STATUS_SUCCEEDED:
                    return self._subtitle_result(payload, status, request_id)
            remaining = self._poll_timeout - elapsed
            if remaining <= 0:
                break
            wait = min(interval, remaining)
            await self._sleep(wait)
            elapsed += wait
            interval = min(interval * 1.2, 5.0)
        raise ConcatTimeoutError(
            f"{operation} job {payload['job_id']} did not finish within {self._poll_timeout:.0f}s")

    def _subtitle_payload(self, saved, tid, identity, digest):
        """恢复时使用预约中跨日期稳定的路径，并验证所有输入未被替换。"""
        payload = saved.get("payload") if isinstance(saved, dict) else None
        if not isinstance(payload, dict) or saved.get("version") != 2:
            raise ConcatJobError("字幕处理预约不可读；未重新提交")
        expected = {"task_id": tid, "bucket": self._store.bucket,
                    "operation": identity["operation"], "revision": identity["revision"],
                    "clip_count": identity["clip_count"], "input_digest": digest,
                    **identity["inputs"]}
        if saved.get("input_digest") != digest or any(payload.get(k) != v for k, v in expected.items()):
            raise ConcatConfigError("字幕处理预约与输入不一致；未重新提交")
        if not all(isinstance(payload.get(k), str) and payload[k] for k in
                   ("job_id", "output_key", "status_key")):
            raise ConcatJobError("字幕处理预约字段不完整")
        _task_media_key(f"s3://{self._store.bucket}/{payload['output_key']}", self._store, tid,
                        filename=drama_filename(tid, identity["revision"]))
        if identity["operation"] == "prepare_subtitles":
            _task_media_key(f"s3://{self._store.bucket}/{payload.get('audio_key', '')}",
                            self._store, tid,
                            filename=f"audio_{tid}_ifc_{identity['revision']}.wav")
        # 状态只允许落在当前任务的 concat 子目录，不信任预约中的任意对象键。
        root = re.escape((self._store.prefix.strip("/") + "/") if self._store.prefix.strip("/") else "")
        if not re.fullmatch(root + r"media/\d{4}-\d{2}-\d{2}/" + re.escape(tid)
                            + r"/concat/" + re.escape(payload["job_id"]) + r"\.json",
                            payload["status_key"]):
            raise ConcatJobError("字幕状态对象不属于当前任务")
        return payload

    def _subtitle_result(self, payload, status, request_id):
        """严格验证成功回执，避免把缺失音轨或其他任务产物交给付费识别。"""
        expected_uri = f"s3://{self._store.bucket}/{payload['output_key']}"
        if status.get("output_uri") != expected_uri or status.get("clip_count") != payload["clip_count"]:
            raise ConcatJobError("字幕处理输出与预约不匹配")
        result = {"output_uri": expected_uri, "job_id": payload["job_id"],
                  "mode": str(status.get("mode") or ""), "request_id": request_id,
                  "clip_count": payload["clip_count"], "revision": payload["revision"],
                  "input_digest": payload["revision"], "status": "succeeded"}
        if payload["operation"] == "prepare_subtitles":
            audio_uri = f"s3://{self._store.bucket}/{payload['audio_key']}"
            if status.get("audio_uri") != audio_uri or not re.fullmatch(
                    r"[a-f0-9]{64}", str(status.get("audio_sha256") or "")):
                raise ConcatJobError("字幕音轨输出不完整")
            result.update({k: status[k] for k in ("audio_uri", "audio_sha256")})
        if payload["operation"] in {"prepare_subtitles", "render_edits", "render_episode"}:
            for field in ("duration_ms", "width", "height"):
                if type(status.get(field)) is not int or status[field] <= 0:
                    raise ConcatJobError(f"字幕媒体信息无效：{field}")
            result.update({k: status[k] for k in ("duration_ms", "width", "height")})
        if payload.get("max_duration_ms"):
            measured = status.get("duration_ms")
            limit = payload["max_duration_ms"]
            if (type(limit) is not int or not 0 < limit <= EPISODE_MAX_DURATION_MS
                    or type(measured) is not int or not 0 < measured <= limit):
                raise ConcatJobError("单集成片缺少有效实测时长或超出本次合成的时长上限")
            result.update(duration_ms=measured, duration_seconds=measured / 1000)
        return result

    async def run(
        self, *, task_id: str, urls: list[str], revision: str | None = None,
    ) -> ConcatJobResult:
        clips = validate_urls(urls, max_clips=self._max_clips)
        validate_media_sources(clips, bucket=self._store.bucket, prefix=self._store.prefix)
        tid = task_id.strip()
        filename = drama_filename(tid, revision)
        digest = hashlib.sha256(
            json.dumps(clips, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        prefix = self._store.prefix.strip("/")
        task_key = hashlib.sha256(tid.encode("utf-8")).hexdigest()
        # Date-free reservations remain task-scoped. A revision creates a distinct
        # reservation and filename, while both output and status stay in this task.
        slot = f"{task_key}/revisions/{revision}" if revision is not None else task_key
        key = f"video_concat/jobs/{slot}.json"
        if prefix:
            key = f"{prefix}/{key}"
        saved = await self._store.get_json(key)
        claimed = False
        if saved is None:
            if not self._function_arn:
                raise ConcatConfigError("CONCAT_LAMBDA_ARN must be set to concat videos")
            job_id = uuid.uuid4().hex
            saved = {
                "version": 1,
                **({"revision": revision} if revision is not None else {}),
                "input_digest": digest,
                "submission": "unknown",
                "request_id": "",
                "payload": {
                    "job_id": job_id,
                    "task_id": tid,
                    "urls": clips,
                    "bucket": self._store.bucket,
                    "output_key": self._store.media_key(tid, filename),
                    "status_key": self._store.concat_status_key(tid, job_id),
                    "region": self._store.region,
                    "endpoint_url": _endpoint_url(self._store),
                },
            }
            # The reservation itself is the one-use submission permit. An error
            # or crash here may leave an unused permit; never reclaim or resend.
            claimed = await self._store.claim_json(key, saved)
            if not claimed:
                saved = await self._store.get_json(key)
                if saved is None:
                    raise ConcatJobError("concat reservation exists but is unreadable; not resubmitting")
        payload = self._reserved_payload(saved, tid, clips, digest, revision)
        job_id, status_key, output_key = (
            payload["job_id"], payload["status_key"], payload["output_key"]
        )
        request_id = str(saved.get("request_id") or "")
        if claimed:
            try:
                request_id = await self._invoker.invoke_event(self._function_arn, payload)
            except LambdaInvokeError as exc:
                raise ConcatInvokeError(
                    f"concat job {job_id} submission is uncertain; resume only polls the saved status: {exc}"
                ) from exc
            except Exception as exc:
                raise ConcatInvokeError(
                    f"concat job {job_id} submission is uncertain; resume only polls the saved status: {exc}"
                ) from exc
            # Strict receipt write. If it fails, the earlier reservation still
            # prevents another invocation and retains both original S3 keys.
            await self._store.put_bytes(
                key,
                json.dumps(
                    {**saved, "submission": "submitted", "request_id": request_id},
                    ensure_ascii=False,
                ).encode("utf-8"),
                JSON_CONTENT_TYPE,
            )

        deadline_ticks = max(1, int(self._poll_timeout / max(self._poll_interval, 0.2)) + 8)
        elapsed = 0.0
        interval = self._poll_interval
        for _ in range(deadline_ticks):
            try:
                status = await self._store.get_json(status_key)
            except S3DownloadError as exc:
                logger.warning("concat status read failed for %s: %s", status_key, exc)
                status = None
            if isinstance(status, dict):
                state = str(status.get("status") or "")
                if state == STATUS_SUCCEEDED:
                    output_uri = str(status.get("output_uri") or "").strip()
                    if not output_uri:
                        output_uri = self._store.object_url(output_key)
                    if split_owner_prefix(self._store.prefix)[1] and output_uri != self._store.object_url(output_key):
                        raise ConcatJobError("成片地址与本次任务的输出对象不一致。")
                    return ConcatJobResult(
                        output_uri=output_uri,
                        job_id=job_id,
                        mode=str(status.get("mode") or "").strip(),
                        request_id=request_id,
                        clip_count=len(clips),
                    )
                if state == STATUS_FAILED:
                    message = str(status.get("error") or "concat worker failed").strip()
                    raise ConcatJobError(message)
            remaining = self._poll_timeout - elapsed
            if remaining <= 0:
                break
            wait = min(interval, remaining)
            await self._sleep(wait)
            elapsed += wait
            interval = min(interval * 1.2, 5.0)
        raise ConcatTimeoutError(
            f"concat job {job_id} did not finish within {self._poll_timeout:.0f}s"
        )

    def _reserved_payload(
        self, saved: dict[str, Any], task_id: str, urls: list[str], digest: str,
        revision: str | None = None,
    ) -> dict[str, Any]:
        payload = saved.get("payload")
        if (
            saved.get("version") != 1
            or saved.get("revision") != revision
            or saved.get("input_digest") != digest
            or not isinstance(payload, dict)
            or payload.get("task_id") != task_id
            or payload.get("urls") != urls
            or payload.get("bucket") != self._store.bucket
        ):
            raise ConcatConfigError(
                "concat reservation does not match task/revision/ordered inputs; use a new revision or task_id, not resubmitting"
            )
        if not all(isinstance(payload.get(name), str) and payload[name].strip()
                   for name in ("job_id", "status_key", "output_key")):
            raise ConcatJobError("concat reservation is incomplete; not resubmitting")
        if split_owner_prefix(self._store.prefix)[1]:
            _task_media_key(self._store.object_url(payload["output_key"]), self._store, task_id,
                            filename=drama_filename(task_id, revision))
            directory = payload["output_key"].rsplit("/", 1)[0]
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", payload["job_id"]) or (
                payload["status_key"] != directory + "/concat/" + payload["job_id"] + ".json"
            ):
                raise ConcatJobError("合片回执不属于当前任务。")
        return payload


def _endpoint_url(store: JobStore) -> str:
    endpoint = getattr(store, "_endpoint_url", None)
    if isinstance(endpoint, str):
        return endpoint
    return ""


def _task_media_key(uri: str, store: JobStore, task_id: str, *,
                    filename: str | None = None, extension: str | None = None) -> str:
    """字幕处理仅引用当前桶、前缀及任务下的稳定媒体对象。"""
    parsed = urlsplit(uri)
    prefix = store.prefix.strip("/")
    root = (prefix + "/" if prefix else "") + "media/"
    leaf = re.escape(filename) if filename else r"[A-Za-z0-9_.-]+\." + re.escape(extension or "")
    key = parsed.path.removeprefix("/")
    if (parsed.scheme != "s3" or parsed.netloc != store.bucket or parsed.query or parsed.fragment
            or not re.fullmatch(re.escape(root) + r"\d{4}-\d{2}-\d{2}/"
                                + re.escape(task_id) + "/" + leaf, key)):
        raise ConcatConfigError("字幕媒体文件不属于当前任务")
    return key


__all__ = [
    "ConcatClient",
    "ConcatJobResult",
    "ConcatRunner",
    "JobInvoker",
    "JobStore",
    "MAX_CLIPS",
    "MIN_CLIPS",
    "drama_filename",
    "validate_urls",
]
