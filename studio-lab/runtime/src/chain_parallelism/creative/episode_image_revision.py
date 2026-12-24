"""Bind a user's image operation to an immutable, task-local image receipt."""

from .artifacts import ArtifactError


def image_pixel_revision(row):
    """A metadata-only portrait revision still supplies the same image to visual dependants."""
    return row.get("pixels_from_revision") or row["revision"]


def bound_pixel_revision(artifacts, key, frozen_revision):
    """Retain a v4 binding to a text receipt only when its actual image is still current."""
    current = artifacts["variant_images"][key]
    pixel_revision = image_pixel_revision(current)
    if not frozen_revision or frozen_revision == pixel_revision:
        return pixel_revision
    prior = (artifacts.get("image_versions") or {}).get(key, {}).get(frozen_revision)
    if (prior and image_pixel_revision(prior) == pixel_revision and
            all(prior["image"].get(field) == current["image"].get(field)
                for field in ("asset_id", "s3_url", "content_sha256"))):
        return frozen_revision
    return pixel_revision


def bind_image_revision(artifacts, key, request, instruction=None):
    is_frame = key.startswith("segment_")
    rows = artifacts.get("first_frames" if is_frame else "variant_images") or {}
    row = rows.get(key) or {}
    image = row.get("image") or {}
    rid = key.replace("segment_", "frame_", 1) if is_frame else key
    if (not request.get("base_revision") or row.get("revision") != request["base_revision"]
            or image.get("resource_id") != rid
            or not all(image.get(k) for k in ("asset_id", "s3_url", "content_sha256"))):
        raise ArtifactError(f"{key} 的图片版本已经变化，请刷新后重新选择。")
    mode = request["mode"]
    if mode == "edit":
        if not instruction or not instruction.strip():
            raise ArtifactError(f"{key} 需要以现有画面为底图的 edit_instruction。")
    elif mode != "regenerate" or instruction is not None:
        raise ArtifactError(f"{key} 的重生操作应提供完整的 image_prompt。")
    base = {k: image[k] for k in ("resource_id", "asset_id", "s3_url", "content_sha256")}
    result = {"mode": mode, "base": {**base, "revision": row["revision"]}}
    if mode == "edit":
        result["instruction"] = instruction.strip()
    return result


def authored_image_revision(state, key, instruction):
    request = (state["dialog"].get("image_revision_requests") or {}).get(key)
    if request:
        if request["mode"] == "regenerate" and not request["note"].strip():
            raise ArtifactError(f"{key} 已按原方案安排重生，无需修改正文。")
        return bind_image_revision(state["artifacts"], key, request, instruction)
    if instruction is not None:
        raise ArtifactError("edit_instruction 仅用于已选择修图的对象。")
    return None
