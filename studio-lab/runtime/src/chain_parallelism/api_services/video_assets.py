"""下载并归档供应商原片，区分来源、文件和 S3 故障，不转发网关凭据。"""

import asyncio
import ipaddress
import socket
import tempfile
from urllib.parse import urljoin, urlsplit

import httpx

from chain_parallelism.infrastructure.storage import StorageError

MAX_VIDEO_BYTES = 512 * 1024 * 1024


class VideoDownloadError(RuntimeError):
    """原片尚未成功下载；公开信息不包含带签名的地址或响应正文。"""

    def __init__(self, reason: str, *, status_code: int | None = None):
        self.status_code = status_code
        super().__init__(
            f"视频原片下载失败（{reason}）；已保留生成结果，请修复来源后重试归档，无需重新生成视频。"
        )


class InvalidVideoError(ValueError):
    """来源返回的文件无法作为有效视频归档。"""


async def validate_download_url(url: str) -> None:
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("视频下载只接受公开 HTTPS 地址。")
    addresses = await asyncio.get_running_loop().getaddrinfo(
        parsed.hostname,
        parsed.port or 443,
        type=socket.SOCK_STREAM,
    )
    if not addresses or any(not ipaddress.ip_address(item[4][0]).is_global for item in addresses):
        raise ValueError(
            "视频地址解析为非公网地址，不能归档（也可能是代理 Fake-IP DNS）；请检查该域名的 DNS 后继续，无需重新生成视频。"
        )


async def archive_video(url: str, store, *, task_id: str, segment_id: str) -> str:
    key = store.media_key(task_id, f"{segment_id}.mp4")
    if urlsplit(url).scheme == "s3":
        try:
            await store.copy_video(url, key)
        except StorageError:
            raise
        except Exception as exc:
            raise StorageError("s3", "copy_video") from exc
        return store.object_url(key)
    with tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024) as video:
        await _download_video(url, video)
        video.seek(0)
        try:
            await store.put_video_file(key, video)
        except StorageError:
            raise
        except Exception as exc:
            raise StorageError("s3", "upload_video") from exc
    return store.object_url(key)


async def _download_video(url: str, video) -> None:
    """逐次校验重定向，只下载一次；下载失败不进入 S3 上传或重新生成。"""
    try:
        await _stream_video(url, video)
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        raise VideoDownloadError(f"HTTP {code}", status_code=code) from exc
    except (httpx.HTTPError, OSError) as exc:
        raise VideoDownloadError("网络连接、读取或本地暂存失败") from exc


async def _stream_video(url: str, video) -> None:
    # 独立客户端不带网关认证；每次重定向都校验公网地址，限制缓冲大小。
    async with httpx.AsyncClient(timeout=120, follow_redirects=False, trust_env=False) as client:
        for _ in range(6):
            try:
                await validate_download_url(url)
            except ValueError as exc:
                raise VideoDownloadError("下载地址或 DNS 结果不合法") from exc
            async with client.stream("GET", url) as response:
                if response.is_redirect:
                    url = urljoin(url, response.headers.get("location", ""))
                    continue
                response.raise_for_status()
                try:
                    length = int(response.headers.get("content-length", "0"))
                except ValueError as exc:
                    raise InvalidVideoError("原片文件无效：Content-Length 不合法，未标记为归档成功。") from exc
                if length > MAX_VIDEO_BYTES:
                    raise InvalidVideoError("原片文件无效：超过 512 MiB 归档上限，原始地址仍保留。")
                size = 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > MAX_VIDEO_BYTES:
                        raise InvalidVideoError("原片文件无效：超过 512 MiB 归档上限，原始地址仍保留。")
                    video.write(chunk)
                video.seek(0)
                header = video.read(12)
                if len(header) < 12 or header[4:8] != b"ftyp":
                    raise InvalidVideoError("原片文件无效：不是可识别的 MP4，未标记为归档成功。")
                return
    raise VideoDownloadError("地址重定向次数过多")
