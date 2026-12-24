"""Read stable, CP-bound originals without archiving another copy in task storage."""

import asyncio
import re
from urllib.parse import unquote

import httpx

from chain_parallelism.config import get_settings

_PATH = re.compile(r"https://([a-z0-9.-]+)(/(?:[A-Za-z0-9._~/-]|%[0-9a-fA-F]{2})+)")


def is_cdn_image(uri: str) -> bool:
    """Only accept canonical URLs. CP normalizes plain HTTP to HTTPS before binding."""
    if not isinstance(uri, str) or len(uri) > 8192 or not uri.startswith("https://"):
        return False
    match = _PATH.fullmatch(uri)
    if not match:
        return False
    host, path = match.groups()
    if host not in {h.strip().lower() for h in get_settings().reference_image_allowed_hosts.split(",")}:
        return False
    try:
        for part in path[1:].split("/"):
            value = unquote(part, errors="strict")
            if (value in {"", ".", ".."} or not value.isprintable()
                    or any(c.isspace() or c in "/\\?#%" for c in value)):
                return False
    except UnicodeDecodeError:
        return False
    return True


async def _download(uri: str) -> bytes:
    from chain_parallelism.reference_images import MAX_UPLOAD_BYTES

    async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=10) as client:
        async with client.stream("GET", uri, headers={"Accept-Encoding": "identity"}) as response:
            if (response.status_code != 200
                    or response.headers.get("content-encoding", "identity").lower() != "identity"):
                raise ValueError("无法读取图床原图，请检查链接。")
            body = bytearray()
            async for chunk in response.aiter_raw():
                if len(body) + len(chunk) > MAX_UPLOAD_BYTES:
                    raise ValueError("参考图超过 10 MiB。")
                body.extend(chunk)
            return bytes(body)


async def read_reference_image(store, uri: str, *, task_id: str) -> tuple[bytes, str]:
    """The caller checks the returned bytes against the hash frozen in the task."""
    if not is_cdn_image(uri):
        key = store.reference_image_key(uri, task_id=task_id)
        return await store.get_image(key)

    from chain_parallelism.tasks.uploads import inspect_image

    try:
        body = await asyncio.wait_for(_download(uri), timeout=20)
    except (TimeoutError, httpx.HTTPError) as exc:
        raise ValueError("图床原图暂时无法读取。") from exc
    _, mime = await asyncio.to_thread(inspect_image, body)
    return body, mime
