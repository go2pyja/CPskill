"""S3 storage for stage artifacts and run logs.

AWS SDK access is confined to explicit infrastructure adapters
(enforced by the architecture tests).

Three rules shape this file:

* boto3 is blocking. Concurrent graph branches share one event loop, so every
  call goes through ``asyncio.to_thread`` — a synchronous ``put_object`` would
  stall the other branches for the duration of the upload.
* Optional observability writes return ``False`` on failure. Required stage
  JSON uses ``put_json_required`` and raises a storage error.
* Product media (generated stills) is not telemetry. ``put_bytes`` raises
  :class:`S3UploadError` so a missing image cannot be mistaken for success.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import urlsplit

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

logger = logging.getLogger("chain_parallelism.infrastructure.s3")

JSON_CONTENT_TYPE = "application/json; charset=utf-8"
JSONL_CONTENT_TYPE = "application/x-ndjson; charset=utf-8"

#: Bound SDK retries for both required products and optional telemetry.
#: Callers must not wrap these SDK writes in another retry loop.
_BOTO_CONFIG = Config(connect_timeout=3, read_timeout=5, retries={"total_max_attempts": 3, "mode": "standard"})


class S3UploadError(RuntimeError):
    """A product object could not be written. Telemetry puts never raise this."""


class S3DownloadError(RuntimeError):
    """A product object could not be read. Missing keys are not this error."""


def _day(day: date | None) -> str:
    return (day or datetime.now(UTC).date()).isoformat()


class S3ArtifactStore:
    """Writes stage products and run logs under a predictable key layout.

    Artifacts::

        {prefix/}producer/2026-08-31/{task_id}/01_intake.json

    Logs::

        {prefix/}producer/log/2026-08-31/{task_id}.jsonl

    ``task_id`` is part of the artifact path because product names are fixed —
    without it two runs on the same day would overwrite each other. Logs are
    date-partitioned for the same reason a flat prefix becomes unusable once it
    holds thousands of objects.
    """

    def __init__(
        self,
        *,
        bucket: str,
        region: str,
        endpoint_url: str = "",
        prefix: str = "",
        client: Any = None,
    ) -> None:
        if not bucket:
            raise ValueError("S3_BUCKET must not be empty")
        self.bucket = bucket
        self.region = region
        self.prefix = prefix.strip("/")
        self._endpoint_url = endpoint_url.strip() or None
        self._parent_store = None
        self._client = client
        self._owns_client = client is None
        self._lock = threading.Lock()

    # -- keys ---------------------------------------------------------------

    def for_owner(self, user_id: str) -> "S3ArtifactStore":
        from chain_parallelism.ownership import owner_prefix

        scoped = S3ArtifactStore(bucket=self.bucket, region=self.region, endpoint_url=self._endpoint_url or "",
                                 prefix=owner_prefix(self.prefix, user_id))
        scoped._parent_store = self
        return scoped

    def _with_prefix(self, key: str) -> str:
        return f"{self.prefix}/{key}" if self.prefix else key

    def upload_image_key(self, task_id: str, reference_id: str, extension: str) -> str:
        """生成受控上传路径；param task_id、reference_id、extension 为任务、图片编号和扩展名。"""
        from chain_parallelism.reference_images import upload_key_pattern

        key = self._with_prefix(f"uploads/{task_id}/{reference_id}.{extension}")
        if not re.fullmatch(upload_key_pattern(task_id, self.prefix), key):
            raise ValueError("上传图片路径不合法")
        return key

    def artifact_key(self, stage: str, task_id: str, name: str, *, day: date | None = None) -> str:
        return self._with_prefix(f"{stage}/{_day(day)}/{task_id}/{name}.json")

    def log_key(self, stage: str, task_id: str, *, day: date | None = None) -> str:
        return self._with_prefix(f"{stage}/log/{_day(day)}/{task_id}.jsonl")

    def media_key(self, task_id: str, name: str, *, day: date | None = None) -> str:
        """Object key for a generated still: ``{prefix/}media/{day}/{task_id}/{name}``."""

        tid = task_id.strip()
        filename = name.strip()
        if not tid:
            raise ValueError("task_id must not be empty")
        if not filename or "/" in filename or "\\" in filename:
            raise ValueError("media name must be a file name without slashes")
        return self._with_prefix(f"media/{_day(day)}/{tid}/{filename}")

    def concat_status_key(self, task_id: str, job_id: str, *, day: date | None = None) -> str:
        """Job status for a concat run: ``{prefix/}media/{day}/{task_id}/concat/{job_id}.json``."""

        tid = task_id.strip()
        jid = job_id.strip()
        if not tid:
            raise ValueError("task_id must not be empty")
        if not jid or "/" in jid or "\\" in jid:
            raise ValueError("job_id must be a token without slashes")
        return self._with_prefix(f"media/{_day(day)}/{tid}/concat/{jid}.json")

    def object_url(self, key: str) -> str:
        return f"s3://{self.bucket}/{key}"

    def video_job_key(self, task_id: str, segment_id: str) -> str:
        """Stable across UTC dates so a resumed job never creates a second video."""
        return self._with_prefix(f"video_worker/jobs/v2/{task_id}/{segment_id}.json")

    def frame_review_key(self, task_id: str, segment_id: str, frame_revision: str, basis: str) -> str:
        """Task-scoped audit address, stable across checkpoint recovery and UTC dates."""
        if (not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", task_id) or not re.fullmatch(r"segment_[1-9][0-9]*", segment_id)
                or not all(re.fullmatch(r"[0-9a-f]{64}", value) for value in (frame_revision, basis))):
            raise ValueError("无效的首帧审查记录编号。")
        return self._with_prefix(f"creative/frame_reviews/v1/{task_id}/{segment_id}/{frame_revision}/{basis}.json")

    def frame_redraw_job_key(self, task_id: str, asset_id: str) -> str:
        """An automatic correction has one paid reservation, including after a midnight restart."""
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", task_id) or not re.fullmatch(r"image_[0-9a-f]{20}", asset_id):
            raise ValueError("无效的首帧重画编号。")
        return self._with_prefix(f"image_jobs_v2/frame_redraw/{task_id}/{asset_id}.json")

    async def claim_video_job(self, key: str, payload: Any) -> bool:
        """Atomic paid-job reservation; storage errors must stop submission."""
        return await self.claim_json(key, payload)

    def asr_job_key(self, task_id: str, digest: str) -> str:
        """按任务与音轨指纹保存识别预约，跨日期恢复也不重复付费。"""
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", task_id) or not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise ValueError("语音识别任务标识或摘要不合法。")
        return self._with_prefix(f"asr/jobs/v1/{task_id}/{digest}.json")

    async def audio_download_url(self, uri: str, *, task_id: str, expires_in: int = 900) -> str:
        """只为当前任务的抽取音轨签名；识别日志保存稳定 URI，不保存带签名地址。"""
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", task_id) or not 180 <= expires_in <= 7200:
            raise ValueError("音轨任务标识或签名有效期不合法。")
        parsed = urlsplit(uri)
        key = parsed.path.removeprefix("/")
        pattern = (re.escape(self._with_prefix("media/")) + r"\d{4}-\d{2}-\d{2}/"
                   + re.escape(task_id) + "/audio_" + re.escape(task_id) + r"_ifc_[a-f0-9]{64}\.wav")
        if (parsed.scheme != "s3" or parsed.netloc != self.bucket or parsed.query or parsed.fragment
                or not re.fullmatch(pattern, key)):
            raise ValueError("音轨必须属于当前桶、前缀和任务。")
        try:
            url = await asyncio.to_thread(self.client().generate_presigned_url, "get_object",
                Params={"Bucket": self.bucket, "Key": key}, ExpiresIn=expires_in)
        except Exception as exc:
            raise S3DownloadError(f"音轨 HTTPS 签名失败（{type(exc).__name__}）。") from exc
        signed = urlsplit(url)
        if signed.scheme != "https" or not signed.hostname or signed.username or signed.password or signed.fragment:
            raise S3DownloadError("S3 未生成有效的音轨 HTTPS 地址。")
        return url

    async def claim_json(self, key: str, payload: Any) -> bool:
        """Create an immutable reservation only when an object does not exist."""
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        def claim() -> bool:
            try:
                self.client().put_object(
                    Bucket=self.bucket, Key=key, Body=body,
                    ContentType=JSON_CONTENT_TYPE, IfNoneMatch="*",
                )
                return True
            except ClientError as exc:
                if str(exc.response.get("Error", {}).get("Code", "")) in {
                    "PreconditionFailed", "412", "ConditionalRequestConflict", "409",
                }:
                    return False
                raise S3UploadError(f"could not reserve video job {key}: {exc}") from exc
            except (BotoCoreError, OSError) as exc:
                raise S3UploadError(f"could not reserve video job {key}: {exc}") from exc

        return await asyncio.to_thread(claim)

    # -- client -------------------------------------------------------------

    def client(self) -> Any:
        if self._parent_store is not None:
            return self._parent_store.client()
        if self._client is None:
            with self._lock:
                if self._client is None:
                    self._client = boto3.client(
                        "s3",
                        region_name=self.region,
                        endpoint_url=self._endpoint_url,
                        config=_BOTO_CONFIG,
                    )
        return self._client

    def close(self) -> None:
        if self._client is not None and self._owns_client:
            self._client.close()
            self._client = None

    # -- writes -------------------------------------------------------------

    def _put(self, key: str, body: bytes, content_type: str) -> bool:
        try:
            self._put_object(key, body, content_type)
        except (BotoCoreError, ClientError, OSError) as exc:
            logger.error("s3 upload failed for %s: %s", self.object_url(key), exc)
            return False
        return True

    def _put_object(self, key: str, body: bytes, content_type: str) -> None:
        self.client().put_object(
            Bucket=self.bucket,
            Key=key,
            Body=body,
            ContentType=content_type,
        )

    def _put_strict(self, key: str, body: bytes, content_type: str) -> None:
        try:
            self._put_object(key, body, content_type)
        except (BotoCoreError, ClientError, OSError) as exc:
            raise S3UploadError(f"s3 upload failed for {self.object_url(key)}: {exc}") from exc

    async def put_bytes(self, key: str, body: bytes, content_type: str) -> None:
        """Write a generated asset. Raises :class:`S3UploadError` on failure."""

        await asyncio.to_thread(self._put_strict, key, body, content_type)

    async def put_video_file(self, key: str, file: Any) -> None:
        def upload() -> None:
            try:
                self.client().upload_fileobj(file, self.bucket, key, ExtraArgs={"ContentType": "video/mp4"})
            except Exception as exc:
                raise S3UploadError(f"video archive failed for {key}: {exc}") from exc
        await asyncio.to_thread(upload)

    async def copy_video(self, source: str, key: str) -> None:
        from urllib.parse import urlsplit

        uri = urlsplit(source)
        if uri.scheme != "s3" or not uri.netloc or not uri.path.strip("/") or uri.query or uri.fragment:
            raise S3UploadError("invalid provider S3 video URI")
        if uri.netloc == self.bucket:
            from chain_parallelism.ownership_paths import validate_media_sources

            validate_media_sources([source], bucket=self.bucket, prefix=self.prefix)
        try:
            await asyncio.to_thread(
                self.client().copy_object, Bucket=self.bucket, Key=key,
                CopySource={"Bucket": uri.netloc, "Key": uri.path.lstrip("/")},
                ContentType="video/mp4", MetadataDirective="REPLACE",
            )
        except (BotoCoreError, ClientError, OSError) as exc:
            raise S3UploadError(f"video copy failed for {key}") from exc

    async def video_playback_url(self, key: str) -> str:
        """Short-lived GET for a caller-validated per-task video object."""
        return await asyncio.to_thread(
            self.client().generate_presigned_url, "get_object",
            Params={"Bucket": self.bucket, "Key": key}, ExpiresIn=300,
        )

    async def public_asset_url(self, key: str) -> dict[str, Any]:
        """为已通过任务归属校验的资产签名，有效期不超过临时凭证寿命。"""
        from datetime import timedelta

        def sign():
            client = self.client()
            credentials = client._request_signer._credentials
            # 先刷新临时凭证，再读取其截止时间；不输出凭证或签名参数。
            credentials.get_frozen_credentials()
            now = datetime.now(UTC)
            expires = now + timedelta(seconds=300)
            credential_expiry = getattr(credentials, "_expiry_time", None)
            if credential_expiry is not None:
                expires = min(expires, credential_expiry - timedelta(seconds=10))
            lifetime = int((expires - now).total_seconds())
            if lifetime < 1:
                raise S3DownloadError("资产签名凭证已过期")
            url = client.generate_presigned_url("get_object", Params={"Bucket": self.bucket, "Key": key}, ExpiresIn=lifetime)
            parsed = urlsplit(url)
            if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
                raise S3DownloadError("资产签名未返回有效 HTTPS 地址")
            return {"url": url, "expires_at": (now + timedelta(seconds=lifetime)).isoformat()}

        return await asyncio.to_thread(sign)

    def reference_image_key(self, uri: str, *, task_id: str) -> str:
        """校验并解析图片路径；param uri 为稳定引用，task_id 限定生成图或上传图归属。"""
        from chain_parallelism.reference_images import upload_key_pattern

        parsed = urlsplit(uri)
        root = self._with_prefix("media/")
        pattern = (
            re.escape(root) + r"\d{4}-\d{2}-\d{2}/" + re.escape(task_id)
            + r"/(?:(?:character|location|prop)_[1-9][0-9]*|image_[a-f0-9]{20})\.(?:png|jpg|jpeg|webp|gif)"
        )
        key = parsed.path.removeprefix("/")
        if (
            not task_id or "/" in task_id or "\\" in task_id
            or any(ord(c) < 32 for c in uri)
            or parsed.scheme != "s3" or parsed.netloc != self.bucket
            or parsed.query or parsed.fragment
            or not (re.fullmatch(pattern, key) or re.fullmatch(upload_key_pattern(task_id, self.prefix), key))
        ):
            raise ValueError("只允许签名当前桶、前缀及当前任务下的参考图片。")
        return key

    async def reference_image_url(self, uri: str, *, task_id: str, expires_in: int = 7200) -> str:
        """签名当前任务的图片；param uri 为稳定引用，task_id 为归属，expires_in 为有效秒数。"""
        from chain_parallelism.reference_cdn import is_cdn_image

        if is_cdn_image(uri):
            return uri
        key = self.reference_image_key(uri, task_id=task_id)
        return await self._signed_image_url(key, expires_in)

    async def draft_portrait_url(self, session_id: str, reference_id: str, extension: str,
                                 body: bytes, mime: str) -> str:
        """Stage a session's selected original for a pre-production portrait edit."""
        if (not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", session_id)
                or not re.fullmatch(r"reference_[0-9a-f]{32}", reference_id)
                or extension not in {"png", "jpg", "webp"}):
            raise ValueError("无效的会话定妆图版本。")
        key = self._with_prefix(f"studio/portraits/{session_id}/{reference_id}.{extension}")
        await self.put_bytes(key, body, mime)
        return await self._signed_image_url(key, 7200)

    async def _signed_image_url(self, key: str, expires_in: int) -> str:
        if not 1 <= expires_in <= 86400:
            raise ValueError("参考图签名有效期必须在 1～86400 秒之间。")
        try:
            url = await asyncio.to_thread(
                self.client().generate_presigned_url, "get_object",
                Params={"Bucket": self.bucket, "Key": key}, ExpiresIn=expires_in,
            )
        except Exception as exc:
            # Never include SDK exception payloads or signed query strings in logs.
            raise S3DownloadError(f"参考图 HTTPS 签名失败（{type(exc).__name__}）。") from exc
        signed = urlsplit(url)
        if signed.scheme != "https" or not signed.hostname or signed.username or signed.password or signed.fragment:
            raise S3DownloadError("S3 未生成有效 HTTPS 地址，请检查 S3 endpoint 配置。")
        return url

    async def put_json(self, key: str, payload: Any) -> bool:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        return await asyncio.to_thread(self._put, key, body, JSON_CONTENT_TYPE)

    async def put_json_required(self, key: str, payload: Any) -> None:
        """保存必要产物；只使用 SDK 的三次短重试，失败必须终止阶段。

        :param key: 同一次操作保持不变的对象键。
        :param payload: JSON 产物，不进入补写队列。
        """
        from chain_parallelism.infrastructure.storage import StorageError
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        try:
            await asyncio.to_thread(self._put_strict, key, body, JSON_CONTENT_TYPE)
        except S3UploadError as exc:
            raise StorageError("s3", "put_json") from exc

    async def put_jsonl(self, key: str, rows: list[dict[str, Any]]) -> bool:
        body = (
            "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n"
        ).encode("utf-8")
        return await asyncio.to_thread(self._put, key, body, JSONL_CONTENT_TYPE)

    def _get_json(self, key: str) -> dict[str, Any] | None:
        try:
            response = self.client().get_object(Bucket=self.bucket, Key=key)
            stream = response["Body"]
            try:
                body = stream.read()
            finally:
                stream.close()
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code", ""))
            if code in {"NoSuchKey", "404", "NotFound"}:
                return None
            raise S3DownloadError(f"s3 download failed for {self.object_url(key)}: {exc}") from exc
        except (BotoCoreError, OSError) as exc:
            raise S3DownloadError(f"s3 download failed for {self.object_url(key)}: {exc}") from exc
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise S3DownloadError(f"s3 object is not json: {self.object_url(key)}") from exc
        if not isinstance(payload, dict):
            raise S3DownloadError(f"s3 json object must be a mapping: {self.object_url(key)}")
        return payload

    async def get_json(self, key: str) -> dict[str, Any] | None:
        """Return a JSON object, or ``None`` if the key does not exist."""

        return await asyncio.to_thread(self._get_json, key)

    async def list_keys(self, prefix: str, *, after: str | None, limit: int) -> list[str]:
        options = {"StartAfter": after} if after else {}
        page = await asyncio.to_thread(self.client().list_objects_v2, Bucket=self.bucket,
                                       Prefix=prefix, MaxKeys=limit, **options)
        return [obj["Key"] for obj in page.get("Contents", [])]

    def _get_image(self, key: str) -> tuple[bytes, str]:
        limit = 32 * 1024 * 1024
        try:
            response = self.client().get_object(Bucket=self.bucket, Key=key)
            stream = response["Body"]
            try:
                mime = response.get("ContentType", "").split(";", 1)[0].lower()
                if mime not in {"image/png", "image/jpeg", "image/webp", "image/gif"}:
                    raise S3DownloadError("reference object is not a supported raster image")
                if response.get("ContentLength", 0) > limit:
                    raise S3DownloadError("reference image exceeds 32 MiB preview limit")
                body = stream.read(limit + 1)
                if not body or len(body) > limit:
                    raise S3DownloadError("reference image is empty or exceeds preview limit")
                return body, mime
            finally:
                stream.close()
        except (BotoCoreError, ClientError, OSError) as exc:
            raise S3DownloadError(f"reference image could not be read: {key}") from exc

    async def get_image(self, key: str) -> tuple[bytes, str]:
        """Read one bounded raster image for the local same-origin preview."""
        return await asyncio.to_thread(self._get_image, key)


__all__ = [
    "JSONL_CONTENT_TYPE",
    "JSON_CONTENT_TYPE",
    "S3ArtifactStore",
    "S3DownloadError",
    "S3UploadError",
]
