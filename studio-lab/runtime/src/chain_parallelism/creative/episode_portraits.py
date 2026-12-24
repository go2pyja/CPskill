"""Resolve the episode's bound portraits and character-reference uploads."""

from collections import Counter

from .artifacts import ArtifactError
from .contracts import ManagerAssetSpec


def episode_portrait_selections(request):
    """Return named role bindings for the existing Studio and direct Runtime entry points."""
    uploads = {r["reference_id"]: r for r in request.get("reference_images", []) if r["category"] == "character"}
    selected = []
    for item in request.get("selected_portraits", []):
        name = uploads[item["reference_id"]]["name"]
        # The deployed Studio predates the origin field and saves this exact text on a manual upload.
        legacy_upload = not item.get("prompt") or item["prompt"] == f"用户指定的人物参考图。角色：{name}。"
        selected.append({**item, "origin": item.get("origin") or ("upload" if legacy_upload else "generated")})
    claimed = {s["reference_id"] for s in selected}
    names = Counter(upload["name"] for upload in uploads.values())
    ids = {s["character_id"] for s in selected}
    versions = {s["version_id"] for s in selected}
    for rid, upload in uploads.items():
        version = "pv_" + rid.removeprefix("reference_")
        if rid in claimed or names[upload["name"]] > 1 or version in versions:
            continue
        key = next(f"character_{i}" for i in range(1, len(ids) + 2) if f"character_{i}" not in ids)
        ids.add(key)
        selected.append({"character_id": key, "reference_id": rid, "version_id": version, "origin": "upload"})
    return selected


def adopted_references(request, artifacts):
    """Resolve production names by reference ID while preserving the frozen upload request."""
    names = {row["reference_id"]: row["clarification"]["adopted_name"]
             for row in (artifacts.get("portrait_evidence") or {}).values()
             if (row.get("clarification") or {}).get("adopted_name")}
    return [{**row, "name": names[row["reference_id"]]} if row["reference_id"] in names else row
            for row in request.get("reference_images", [])]


def portrait_assets(request, artifacts=None):
    source_names = {row["reference_id"]: row["name"] for row in request["reference_images"]}
    uploads = {row["reference_id"]: row for row in adopted_references(request, artifacts or {})}
    specs, variants = {}, {}
    for selected in episode_portrait_selections(request):
        key = selected["character_id"]
        upload = uploads[selected["reference_id"]]
        description = selected.get("prompt") or upload["name"]
        if selected["origin"] == "upload" and description == f"用户指定的人物参考图。角色：{source_names[upload['reference_id']]}。":
            description = f"用户指定的人物参考图。角色：{upload['name']}。"
        specs[key] = ManagerAssetSpec(
            asset_id=key, version=1, kind="character", name=upload["name"],
            description=description, image_prompt=description, reference_id=upload["reference_id"],
        ).model_dump()
        variants[key] = {
            "subject_id": key, "variant_id": "default", "scene_id": None, "required": True,
            "portrait_version_id": selected["version_id"],
        }
    return {"asset_specs": specs, "asset_variants": variants}


def require_visible_portraits(artifacts, group, shots, opening_refs, video_refs):
    """Check chosen characters against the director's physical cast at the opening and later beats."""
    variants = artifacts.get("asset_variants") or {}
    adopted = {key for key, row in variants.items() if row.get("portrait_version_id")}
    if not adopted:
        return
    actors = {row["name"]: row["asset_id"] for row in artifacts["story_spec"]["characters"]
              if row.get("asset_id") in adopted}
    shot_cast = [shots[sid][1].on_screen_cast or [] for sid in group.shot_ids]
    opening = shot_cast[0][0].characters if shot_cast[0] else []
    visible = {name for blocks in shot_cast for block in blocks for name in block.characters}
    for label, names, refs in (("首帧", opening, opening_refs), ("视频", visible, video_refs)):
        used = {variants[key]["subject_id"] for key in refs}
        missing = {actors[name] for name in names if name in actors} - used
        if missing:
            raise ArtifactError(f"{group.segment_id} {label}须引用出镜人物的已选定妆图或其造型变体："
                                + "、".join(sorted(missing)))
