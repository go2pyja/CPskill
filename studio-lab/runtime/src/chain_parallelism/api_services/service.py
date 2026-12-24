"""Build media clients from process settings. Callers never pass the host URL."""

from __future__ import annotations

import httpx

from chain_parallelism.api_services.http import MediaHttpClient
from chain_parallelism.api_services.image import ImageService
from chain_parallelism.api_services.image_routes import ImageCall, ImageCatalog
from chain_parallelism.api_services.video import VideoService
from chain_parallelism.api_services.video_callbacks import VideoCallbackInbox
from chain_parallelism.api_services.video_routes import (
    DEFAULT_VIDEO_PROVIDER,
    VideoCall,
    VideoCatalog,
)
from chain_parallelism.config import Settings
from chain_parallelism.infrastructure.s3 import S3ArtifactStore


class MediaServices:
    """Facade for independently configured image and video HTTP transports."""

    def __init__(self, *, image: ImageService, video: VideoService | None, http: MediaHttpClient,
                 video_http: MediaHttpClient | None = None) -> None:
        self.image = image
        self.video = video
        self._http = http
        self._video_http = video_http if video_http is not None else http

    def image_call(self, key: str) -> ImageCall:
        return ImageCatalog.get(key)

    def video_call(self, key: str = DEFAULT_VIDEO_PROVIDER) -> VideoCall:
        return VideoCatalog.get(key)
    

    async def aclose(self) -> None:
        try:
            await self._http.aclose()
        finally:
            if self._video_http is not self._http:
                await self._video_http.aclose()


def resolve_media_settings(settings: Settings) -> Settings:
    """Reuse the probe's same-platform gateway defaults without editing .env.

    An explicitly different media host must supply its own credential: never
    forward the gateway secret to a different configured endpoint implicitly.
    """
    host = settings.media_api_base_url or settings.llm_gateway_base_url
    credential = settings.media_api_credential
    if not credential.get_secret_value().strip() and host == settings.llm_gateway_base_url:
        credential = settings.llm_gateway_credential
    return settings.model_copy(update={"media_api_base_url": host, "media_api_credential": credential})


def resolve_video_settings(settings: Settings) -> Settings:
    """Resolve explicit video settings, inheriting credentials only at the same base.

    The full normalized base URL must match; even a different path requires its
    own credential. Resolution never modifies the supplied Settings or .env.
    """
    media = resolve_media_settings(settings)
    host = (settings.video_api_base_url or media.media_api_base_url).strip().rstrip("/")
    credential = settings.video_api_credential
    if (not credential.get_secret_value().strip()
            and host == media.media_api_base_url.strip().rstrip("/")):
        credential = media.media_api_credential
    return settings.model_copy(update={"video_api_base_url": host,
                                       "video_api_credential": credential})


def build_media_services(
    settings: Settings,
    *,
    store: S3ArtifactStore | None = None,
    async_http_client: httpx.AsyncClient | None = None,
    async_video_http_client: httpx.AsyncClient | None = None,
    include_video: bool = True,
) -> MediaServices:
    """Wire host, credential and S3 from ``Settings``. URL is not a caller argument."""

    base_url = settings.media_api_base_url.strip()
    if not base_url:
        raise ValueError("MEDIA_API_BASE_URL must be set to call image or video APIs")
    credential = settings.media_api_credential.get_secret_value()
    if not credential.strip():
        raise ValueError("MEDIA_API_CREDENTIAL must be set to call image or video APIs")
    if include_video:
        video_settings = resolve_video_settings(settings)
        video_base_url = video_settings.video_api_base_url
        video_credential = video_settings.video_api_credential.get_secret_value()
        if not video_base_url:
            raise ValueError("VIDEO_API_BASE_URL or MEDIA_API_BASE_URL must be set to call video APIs")
        if not video_credential.strip():
            raise ValueError("VIDEO_API_CREDENTIAL must be set for a different video API base URL")

    asset_store = store or S3ArtifactStore(
        bucket=settings.s3_bucket,
        region=settings.s3_region,
        endpoint_url=settings.s3_endpoint_url,
        prefix=settings.s3_prefix,
    )
    pool_timeout = max(settings.media_api_image_timeout, settings.media_api_video_timeout)
    http = MediaHttpClient(
        base_url=base_url,
        credential=credential,
        timeout=pool_timeout,
        max_retries=settings.media_api_max_retries,
        async_http_client=async_http_client,
    )
    image = ImageService(http, asset_store, timeout=settings.media_api_image_timeout)
    # 独立图片工作只使用图片网关；无需视频凭据，也不创建回调收件箱。
    if not include_video:
        return MediaServices(image=image, video=None, http=http)
    video_http = MediaHttpClient(
        base_url=video_base_url,
        credential=video_credential,
        timeout=settings.media_api_video_timeout,
        max_retries=settings.media_api_max_retries,
        async_http_client=(async_video_http_client
                           if async_video_http_client is not None else async_http_client),
    )
    return MediaServices(
        image=image,
        video=VideoService(video_http, timeout=settings.media_api_video_timeout, inbox=VideoCallbackInbox(
            asset_store, base_url=settings.video_callback_base_url, video_host=settings.video_host,
        ), direct_create_path=settings.video_direct_create_path,
            direct_api_value=settings.video_direct_api_value),
        http=http,
        video_http=video_http,
    )
