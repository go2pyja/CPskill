"""读取章节当前选中的一张实际图片，供主对话临时使用。"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from chain_parallelism.creative.artifact_reader import ArtifactReadError
from chain_parallelism.creative.artifact_views import artifact_views
from chain_parallelism.creative.episode_portraits import adopted_references, episode_portrait_selections
from chain_parallelism.creative.episode_v2_roles import image_block
from chain_parallelism.reference_images import ReferenceImage, validate_task_references


def bound_portraits(request, artifacts=None):
    """Project the frozen cast from the same bindings used by intake, without exposing object URLs."""
    if (request.get("production") or {}).get("review_workflow") != "episode_v2":
        return {}
    names = {ref["reference_id"]: ref["name"] for ref in adopted_references(request, artifacts or {})}
    return {row["character_id"]: {
        "character_id": row["character_id"], "name": names[row["reference_id"]],
        "reference_id": row["reference_id"], "version_id": row["version_id"],
        "origin": row["origin"], "status": "已采用",
    } for row in episode_portrait_selections(request)}


class ViewArtifactImage(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    collection: Literal["images", "layout_images", "variant_images", "first_frames", "bound_portraits"] = Field(
        description="本集开拍时采用的人物参考图用 bound_portraits，平面图用 layout_images，资产图用 images 或 variant_images，首帧用 first_frames。"
    )
    item_id: str = Field(
        min_length=1, max_length=128, pattern=r"^[A-Za-z][A-Za-z0-9_-]*$",
        description="目录内一张图片的业务编号，例如 S01、character_1、segment_2。",
    )


def _episode_image(snapshot, query):
    from chain_parallelism.creative.episode_v2_media import _ids, _image_job

    collection = "variant_images" if query.collection == "images" else query.collection
    phase = "asset_images" if collection == "variant_images" else collection
    key = query.item_id
    rows = snapshot["artifacts"].get(collection) or {}
    if key not in rows or key not in _ids(snapshot, phase):
        raise ArtifactReadError("所选图片不在本章当前制作清单中。")
    # 输入或挑选的变体刚修改时，检查点中仍可能保留旧图；和实际执行器核对同一份制作规格。
    job, revision, _ = _image_job(snapshot, phase, key)
    row = rows[key]
    if row.get("revision") != revision:
        raise ArtifactReadError("所选图片已改版，当前版本尚未生成。")
    image = row["image"]
    if image.get("resource_id") != job.resource_id:
        raise ArtifactReadError("图片回执与所选资源不匹配。")
    if job.reference_source:
        ref = job.reference_source
        if image.get("s3_url") != ref.s3_uri or image.get("content_sha256") != ref.content_hash:
            raise ArtifactReadError("当前图片与已选择的原始上传图不匹配。")
    elif image.get("asset_id") != job.asset_id:
        raise ArtifactReadError("图片回执与本次生成版本不匹配。")
    return row, revision


def _legacy_image(snapshot, query):
    if query.collection != "images":
        raise ArtifactReadError("本章的资产图请从 images 目录选择。")
    # 旧版的 images 投影已处理当前清单、重抽后的失效回执与稳定资源编号。
    images, _, _ = artifact_views(snapshot)["images"]
    data = images.get(query.item_id, {})
    if data.get("status") not in {"succeeded", "available"} or data.get("error") or not data.get("artifact_uri"):
        raise ArtifactReadError("所选图片尚无可查看的成功归档。")
    image = {"s3_url": data["artifact_uri"], "asset_id": data.get("asset_id"),
             "resource_id": data.get("resource_id") or query.item_id, "content_sha256": data.get("content_sha256")}
    return {"image": image}, image["content_sha256"]


async def view_artifact_image(store, task_id, snapshot, query: ViewArtifactImage) -> tuple[str, dict]:
    """仅按业务编号从当前任务选图；只有返回图块包含短期模型取图地址。"""
    request = snapshot.get("request") or {}
    if not task_id or request.get("task_id", task_id) != task_id:
        raise ArtifactReadError("本章任务与图片所属任务不匹配。")
    try:
        if query.collection == "bound_portraits":
            selected = bound_portraits(request, snapshot.get("artifacts")).get(query.item_id)
            if not selected:
                raise ArtifactReadError("本集开工输入中没有该角色的已采用参考图。")
            ref = next(r for r in request["reference_images"] if r["reference_id"] == selected["reference_id"])
            validate_task_references([ReferenceImage.model_validate(ref)], task_id)
            revision = selected["version_id"]
            row = {"image": {"resource_id": query.item_id, "asset_id": ref["reference_id"],
                             "s3_url": ref["s3_uri"], "content_sha256": ref["content_hash"]}}
        elif (request.get("production") or {}).get("review_workflow") == "episode_v2":
            row, revision = _episode_image(snapshot, query)
        else:
            row, revision = _legacy_image(snapshot, query)
        image = row["image"]
        if not (image.get("asset_id") and image.get("s3_url") and image.get("content_sha256")):
            raise ArtifactReadError("图片缺少可校验的归档回执。")
    except ArtifactReadError:
        raise
    except (KeyError, TypeError, ValueError, AttributeError):
        raise ArtifactReadError("无法从当前制作记录确认该图片版本。") from None
    try:
        block = await image_block(store, task_id, row)
    except Exception:
        # 底层存储/SDK 的诊断可能含对象地址或签名；不能传入对话或审阅日志。
        if query.collection == "bound_portraits":
            raise ArtifactReadError("该人物参考图已绑定到本集，但这次未能读取或校验原图。") from None
        raise ArtifactReadError("当前图片读取或校验失败，无法查看实际画面。") from None
    return f"{query.collection} / {query.item_id} / revision {revision}", block
