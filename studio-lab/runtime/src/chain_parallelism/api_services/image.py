"""Grok and BytePlus still generation: sync upstream HTTP, then upload to S3.

Grok returns base64 stills. BytePlus returns an image URL, which is downloaded
before upload. Both land under ``media/{day}/{task_id}/{name}`` and the method
returns ``s3://`` URIs. This module does not call Wan.
"""

from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass
from datetime import date
from typing import Protocol

from pydantic import ValidationError

from chain_parallelism.api_services.errors import (
    MediaApiError,
    MediaResponseError,
    MediaStorageError,
)
from chain_parallelism.api_services.http import MediaHttpClient
from chain_parallelism.api_services.image_routes import ImageCall, ImageCatalog
from chain_parallelism.api_services.schemas import ImageB64Item
from chain_parallelism.infrastructure.s3 import S3UploadError

_MIME_EXT = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
}
_FORMAT_MIME = {
    "jpeg": "image/jpeg",
    "jpg": "image/jpeg",
    "png": "image/png",
    "webp": "image/webp",
}


@dataclass(frozen=True)
class GeneratedImage:
    s3_url: str
    https_url: str | None = None
    content_sha256: str | None = None


class MediaAssetStore(Protocol):
    """Product stills. Implementations must raise on upload failure."""

    def media_key(self, task_id: str, name: str, *, day: date | None = None) -> str: ...

    def object_url(self, key: str) -> str: ...

    async def put_bytes(self, key: str, body: bytes, content_type: str) -> None: ...


def _extension(mime_type: str) -> str:
    return _MIME_EXT.get(mime_type.strip().lower(), ".jpg")


def _filename(name: str, index: int, total: int, mime_type: str) -> str:
    stem = name.strip() or "image"
    if "." in stem:
        stem = stem.rsplit(".", 1)[0]
    suffix = _extension(mime_type)
    if total == 1:
        return f"{stem}{suffix}"
    return f"{stem}_{index}{suffix}"


def _declared_mime(call: ImageCall) -> str:
    fmt = getattr(call.params, "output_format", None)
    if isinstance(fmt, str):
        return _FORMAT_MIME.get(fmt.strip().lower(), "image/png")
    return "image/jpeg"


def _mime_from_download(content_type: str, call: ImageCall) -> str:
    mime = content_type.split(";", 1)[0].strip().lower()
    if mime in _MIME_EXT:
        return "image/jpeg" if mime == "image/jpg" else mime
    return _declared_mime(call)


class ImageService:
    """POST the catalog path, then write each still to object storage."""

    def __init__(
        self,
        http: MediaHttpClient,
        store: MediaAssetStore,
        *,
        timeout: float,
    ) -> None:
        self._http = http
        self._store = store
        self._timeout = timeout

    def spec(self, key: str) -> ImageCall:
        return ImageCatalog.get(key)

    async def generate(
        self,
        call: ImageCall,
        *,
        task_id: str,
        name: str = "image",
        day: date | None = None,
    ) -> list[str]:
        """Return ``s3://...`` URIs for each generated still."""

        return [image.s3_url for image in await self.generate_assets(
            call, task_id=task_id, name=name, day=day,
        )]

    async def generate_assets(
        self, call: ImageCall, *, task_id: str, name: str = "image", day: date | None = None,
    ) -> list[GeneratedImage]:
        """Keep the provider HTTPS URL when present; S3 remains the durable product."""

        try:
            envelope = await self._http.post_json(
                call.path,
                call.params.to_payload(),
                timeout=self._timeout,
                max_retries=0,  # Tool-level retries own the durable budget; no nested HTTP retries.
            )
        except MediaApiError as exc:
            exc.image_phase = "submit"
            raise
        if isinstance(envelope.data, str):
            remote = envelope.data.strip()
            if not remote:
                raise MediaResponseError("image API data must be a non-empty URL")
            try:
                body, content_type = await self._http.get_bytes(remote, timeout=self._timeout)
            except MediaApiError as exc:
                exc.image_phase = "download"
                raise
            mime = _mime_from_download(content_type, call)
            uri = await self._put_still(task_id, name, 1, 1, body, mime, day)
            return [GeneratedImage(uri, remote if remote.startswith("https://") else None,
                                   hashlib.sha256(body).hexdigest())]
        items = _parse_stills(envelope.data)
        urls: list[GeneratedImage] = []
        for index, item in enumerate(items, start=1):
            try:
                body = base64.b64decode(item.b64_json, validate=True)
            except (ValueError, TypeError) as exc:
                raise MediaResponseError("image data.b64_json is not valid base64") from exc
            if not body:
                raise MediaResponseError("image data.b64_json decoded to empty bytes")
            mime = item.mime_type.strip() or "image/jpeg"
            uri = await self._put_still(task_id, name, index, len(items), body, mime, day)
            urls.append(GeneratedImage(uri, content_sha256=hashlib.sha256(body).hexdigest()))
        return urls

    async def _put_still(
        self,
        task_id: str,
        name: str,
        index: int,
        total: int,
        body: bytes,
        mime_type: str,
        day: date | None,
    ) -> str:
        filename = _filename(name, index, total, mime_type)
        key = self._store.media_key(task_id, filename, day=day)
        content_type = mime_type.strip() or "image/jpeg"
        try:
            await self._store.put_bytes(key, body, content_type)
        except S3UploadError as exc:
            raise MediaStorageError(str(exc)) from exc
        return self._store.object_url(key)


def _parse_stills(data: object) -> list[ImageB64Item]:
    if not isinstance(data, list) or not data:
        raise MediaResponseError("image API data must be a non-empty list")
    items: list[ImageB64Item] = []
    for raw in data:
        try:
            item = ImageB64Item.model_validate(raw)
        except ValidationError as exc:
            raise MediaResponseError(f"image API data item is invalid: {exc}") from exc
        if not item.b64_json.strip():
            raise MediaResponseError("image API data item is missing b64_json")
        items.append(item)
    return items


__all__ = ["GeneratedImage", "ImageService", "MediaAssetStore"]
