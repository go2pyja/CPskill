"""Map an existing task upload to a durable media result."""

from chain_parallelism.media_worker.identity import digest
from chain_parallelism.media_worker.schema import MediaResource
from chain_parallelism.reference_cdn import is_cdn_image


def is_cdn_upload(image):
    """Only expose a durable URL from an adopted original with its matching upload receipt."""
    uri = image.get("s3_url")
    if not isinstance(uri, str) or not is_cdn_image(uri):
        return False
    try:
        MediaResource.model_validate(image)
    except ValueError:
        return False
    return True


def uploaded_resource(reference, resource_id, *, reason="用户上传原图"):
    """将已验证的上传引用映射为媒体结果字典，保留稳定资产标识，不发起生成或上传。"""
    return MediaResource(
        resource_id=resource_id,
        asset_id="image_" + digest([reference["reference_id"], reference["content_hash"]])[:20],
        prompt="",
        appearance=None,
        s3_url=reference["s3_uri"],
        content_sha256=reference["content_hash"],
        source_type="uploaded",
        reference_source=reference,
        conversion_notes=[reason],
    ).model_dump()
