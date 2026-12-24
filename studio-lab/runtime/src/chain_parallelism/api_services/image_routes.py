"""Still-generation routes and the default request object for each key.

Caller picks a key, receives the path plus a **copy** of the default params,
then mutates that copy (prompt, n, …) before posting. Host is never here —
it comes from ``MEDIA_API_BASE_URL``.
"""

from __future__ import annotations

from dataclasses import dataclass

from chain_parallelism.api_services.schemas import ByteImageGenerateRequest, ImageGenerateRequest

ImageRequest = ImageGenerateRequest | ByteImageGenerateRequest


class ImagePaths:
    """Provider key → path. Add a class attribute and a matching default together."""

    grok = "/ai/images/official-grok/generations"
    Third_party_grok = "/ai/images/modelverse/generations"
    byteplus = "/ai/images/generations"


#: Default POST body for each :class:`ImagePaths` key. ``prompt`` is filled by the caller.
#: Third-party Grok uses the same body as official Grok; only the path differs.
_GROK_DEFAULT = ImageGenerateRequest(
    prompt="",
    model="grok-imagine-image",
    size="1k",
    aspect_ratio="16:9",
    n=1,
)
_BYTEPLUS_DEFAULT = ByteImageGenerateRequest(
    prompt="",
    size="1k",
    ratio="16:9",
    output_format="png",
    optimize_prompt=False,
    generation_speed="standard",
)
IMAGE_DEFAULTS: dict[str, ImageRequest] = {
    "grok": _GROK_DEFAULT,
    "Third_party_grok": _GROK_DEFAULT.model_copy(deep=True),
    "byteplus": _BYTEPLUS_DEFAULT,
}


@dataclass
class ImageCall:
    """Resolved route: which provider, where to POST, what body to start from."""

    key: str
    path: str
    params: ImageRequest


class ImageCatalog:
    """Look up :class:`ImageCall` by provider key (``grok``, ``Third_party_grok``, ``byteplus``)."""

    @classmethod
    def keys(cls) -> tuple[str, ...]:
        return tuple(IMAGE_DEFAULTS)

    @classmethod
    def get(cls, key: str) -> ImageCall:
        name = key.strip()
        path = getattr(ImagePaths, name, None)
        defaults = IMAGE_DEFAULTS.get(name)
        if not isinstance(path, str) or defaults is None:
            known = ", ".join(cls.keys()) or "(none)"
            raise KeyError(f"unknown image provider {key!r}; known: {known}")
        return ImageCall(key=name, path=path, params=defaults.model_copy(deep=True))


__all__ = ["IMAGE_DEFAULTS", "ImageCall", "ImageCatalog", "ImagePaths", "ImageRequest"]
