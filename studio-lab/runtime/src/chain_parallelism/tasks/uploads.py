"""内部控制台上传服务；只检查文件并保存稳定原图。"""

import asyncio
import hashlib
import io
import uuid

from chain_parallelism.reference_images import MAX_UPLOAD_BYTES, ReferenceImage, upload_key_pattern


def inspect_image(body: bytes) -> tuple[str, str]:
    """检查静态图片且不改写原图；param body 为上传文件字节。"""
    from PIL import Image, UnidentifiedImageError

    if not body or len(body) > MAX_UPLOAD_BYTES:
        raise ValueError("图片不能为空，且不能超过 10 MiB")
    try:
        with Image.open(io.BytesIO(body)) as image:
            if image.width * image.height > 25_000_000 or getattr(image, "is_animated", False):
                raise ValueError("请上传不超过 2500 万像素的静态图片")
            formats = {
                "PNG": ("png", "image/png"),
                "JPEG": ("jpg", "image/jpeg"),
                "WEBP": ("webp", "image/webp"),
            }
            if image.format not in formats:
                raise ValueError("支持 PNG、JPEG、WebP 图片")
            result = formats[image.format]
            image.load()
            return result
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise ValueError("图片无法读取，请重新选择") from exc


async def upload_reference(store, *, task_id: str, category: str, name: str, body: bytes,
                           reference_id: str | None = None) -> dict:
    """保存唯一原图；param store 为存储适配器，其余参数为任务、类别、名称和图片字节。"""
    upload_key_pattern(task_id)
    extension, mime = await asyncio.to_thread(inspect_image, body)
    rid = reference_id or "reference_" + uuid.uuid4().hex
    key = store.upload_image_key(task_id, rid, extension)
    reference = ReferenceImage(
        reference_id=rid,
        category=category,
        name=name,
        s3_uri=store.object_url(key),
        content_hash=hashlib.sha256(body).hexdigest(),
    )
    await store.put_bytes(key, body, mime)
    return reference.model_dump()
