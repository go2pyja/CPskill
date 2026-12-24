"""独立角色图的输入与复用规则。完整提示词已包含画风，不依赖尚未创作的剧本。"""

from .artifacts import ArtifactError, content_digest
from .contracts import ManagerAssetSpec
from .image_prompt import image_parameters


def standalone_character_seal(state):
    """只封存当前选中的一张角色图，让确认、实际提交和重试都使用同一版本。"""
    from .dialog_media import regeneration_counters

    rid = (state.get("dialog") or {}).get("character_asset_id")
    artifacts = state.get("artifacts") or {}
    raw = (artifacts.get("asset_specs") or {}).get(rid)
    if not raw or raw.get("image_prompt_format") != "manager_final":
        raise ArtifactError("请先保存本轮角色的完整图片提示词。")
    spec = ManagerAssetSpec.model_validate(raw)
    if spec.asset_id != rid or spec.kind != "character" or spec.reference_id:
        raise ArtifactError("本轮只能新绘所选角色一张，不能把上传图当作生成结果。")
    _, ratio = image_parameters(raw, state["request"]["production"], "")
    seal = {"resource_id": rid, "asset_digests": {rid: content_digest(raw)},
            "spec_version": spec.version, "ratio": ratio,
            "regeneration": regeneration_counters(artifacts).get("images", {}).get(rid, 0)}
    return {**seal, "digest": content_digest(seal)}


def was_standalone_character(artifacts, rid):
    """后续剧本可沿用用户见过的角色。修改资产规格后，旧图不再匹配。"""
    spec = (artifacts.get("asset_specs") or {}).get(rid)
    if not spec or spec.get("kind") != "character":
        return False
    for source in ("render_manifest", "dialog_media_cache"):
        row = ((artifacts.get(source) or {}).get("images") or {}).get(rid) or {}
        if row.get("origin") == "character_image" and row.get("spec_digest") == content_digest(spec):
            return True
    return False


def asset_visual_style(state, rid):
    """独立出图的有效画风已写在最终提示词里；历史整章资产保留原付费身份。"""
    artifacts = state["artifacts"]
    if ((state.get("dialog") or {}).get("phase") == "character_image"
            or was_standalone_character(artifacts, rid)):
        return ""
    return artifacts["story_spec"]["visual_style"]
