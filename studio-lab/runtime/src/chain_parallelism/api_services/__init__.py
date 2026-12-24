"""Media HTTP clients for Grok / BytePlus stills and Wan async video.

Host and Basic credential come from process settings (``MEDIA_API_*``). Paths
and default request bodies live in the catalogs; the caller picks a key, mutates
the copied params, then posts. Generated stills upload to S3 and return
``s3://`` URIs. Neither calls Wan.
"""

from chain_parallelism.api_services.errors import (
    MediaApiError,
    MediaAuthError,
    MediaBusinessError,
    MediaConnectionError,
    MediaHTTPError,
    MediaRateLimitError,
    MediaResponseError,
    MediaStorageError,
)
from chain_parallelism.api_services.http import MediaHttpClient
from chain_parallelism.api_services.image import ImageService
from chain_parallelism.api_services.image_routes import (
    IMAGE_DEFAULTS,
    ImageCall,
    ImageCatalog,
    ImagePaths,
)
from chain_parallelism.api_services.schemas import (
    ByteImageGenerateRequest,
    ImageGenerateRequest,
    VideoRequest,
    VideoTaskResult,
    WanMediaItem,
    WanTaskResult,
    WanVideoRequest,
)
from chain_parallelism.api_services.service import MediaServices, build_media_services
from chain_parallelism.api_services.video import VideoService
from chain_parallelism.api_services.video_routes import (
    VIDEO_DEFAULTS,
    VideoCall,
    VideoCatalog,
    VideoPaths,
    VideoRoutes,
)

__all__ = [
    "ByteImageGenerateRequest",
    "IMAGE_DEFAULTS",
    "VIDEO_DEFAULTS",
    "ImageCall",
    "ImageCatalog",
    "ImageGenerateRequest",
    "ImagePaths",
    "ImageService",
    "MediaApiError",
    "MediaAuthError",
    "MediaBusinessError",
    "MediaConnectionError",
    "MediaHTTPError",
    "MediaHttpClient",
    "MediaRateLimitError",
    "MediaResponseError",
    "MediaServices",
    "MediaStorageError",
    "VideoCall",
    "VideoCatalog",
    "VideoPaths",
    "VideoRoutes",
    "VideoService",
    "VideoRequest",
    "VideoTaskResult",
    "WanMediaItem",
    "WanTaskResult",
    "WanVideoRequest",
    "build_media_services",
]
