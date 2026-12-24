"""Resolve durable reference IDs only at the paid-submission boundary."""

import re
from urllib.parse import urlsplit

from chain_parallelism.api_services.schemas import WanVideoRequest

REFERENCE_URL_TTL_SECONDS = 7200


def redact_url_queries(text: str) -> str:
    """Gateways may echo signed media URLs in errors; don't persist bearer queries."""
    text = re.sub(r"(/callbacks/video/veyra-pro/)[0-9a-f]{64}", r"\1[redacted]", text)
    return re.sub(r"(https?://[^\s?\"'<>]+)\?[^\s\"'<>]+", r"\1?[redacted]", text)


async def prepare_video_request(
    request: WanVideoRequest, store, *, task_id: str
) -> WanVideoRequest:
    """Return an independent wire request; never mutate Plot or its job digest."""
    prepared = request.model_copy(deep=True)
    for index, media in enumerate(prepared.media):
        uri = urlsplit(media.url)
        if uri.scheme == "s3":
            if media.type not in {"reference_image", "first_frame", "last_frame"}:
                raise ValueError(f"media[{index}] 不是可签名的参考图片。")
            media.url = await store.reference_image_url(
                media.url,
                task_id=task_id,
                expires_in=REFERENCE_URL_TTL_SECONDS,
            )
            uri = urlsplit(media.url)
            if uri.scheme != "https":
                raise ValueError(f"media[{index}] 未生成 HTTPS 参考图地址。")
        if (
            uri.scheme not in {"http", "https"}
            or not uri.hostname
            or uri.username
            or uri.password
            or uri.fragment
        ):
            raise ValueError(f"media[{index}].url 必须是有效 HTTP/HTTPS 地址。")
    prepared.to_payload()
    return prepared
