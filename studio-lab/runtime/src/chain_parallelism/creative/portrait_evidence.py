"""Versioned findings and wardrobe decisions for an uploaded character portrait."""

from .artifacts import ArtifactError, _next_version


def _descriptions(visible_features, user_styling):
    if not isinstance(visible_features, str) or not visible_features.strip():
        raise ArtifactError("原图可见特征不能为空。")
    if not isinstance(user_styling, str):
        raise ArtifactError("用户指定的造型必须为文本，无指定时使用空字符串。")
    return {"visible_features": visible_features.strip(), "user_styling": user_styling.strip()}


def _save(artifacts, key, row):
    # Copy both maps: graph checkpoints and earlier image receipts can share their inputs.
    histories = artifacts.get("portrait_evidence_versions") or {}
    artifacts["portrait_evidence_versions"] = {
        **histories, key: {**histories.get(key, {}), str(row["version"]): dict(row)}
    }
    artifacts["portrait_evidence"] = {**(artifacts.get("portrait_evidence") or {}), key: row}
    return row


def initialize_evidence(artifacts, key, *, reference_id, portrait_version_id, visible_features, user_styling,
                        clarification=None):
    current = (artifacts.get("portrait_evidence") or {}).get(key)
    if current:
        if (current["reference_id"], current["portrait_version_id"]) != (reference_id, portrait_version_id):
            raise ArtifactError("人物原图版本已变化，无法沿用前一张图的识别结果。")
        return current
    return _save(artifacts, key, {
        "version": 1, "reference_id": reference_id, "portrait_version_id": portrait_version_id,
        **({"clarification": clarification} if clarification else {}),
        **_descriptions(visible_features, user_styling),
    })


def revise_evidence(artifacts, key, *, expected_version, visible_features, user_styling):
    current = (artifacts.get("portrait_evidence") or {}).get(key)
    if not current:
        raise ArtifactError("找不到这个角色的原图识别记录。")
    version = _next_version(current, expected_version)
    descriptions = _descriptions(visible_features, user_styling)
    if all(current[field] == value for field, value in descriptions.items()):
        return current
    return _save(artifacts, key, {**current, **descriptions, "version": version})


def cast_evidence(state):
    """Use pending decisions for asset work and the actual sheet receipt for downstream authors."""
    artifacts = state.get("artifacts") or {}
    images = artifacts.get("variant_images") or {}
    result = {}
    for key, current in (artifacts.get("portrait_evidence") or {}).items():
        sheet = images.get(key) or {}
        row = current
        if state.get("creative_role") in {"writer", "director", "cinematographer"} and sheet.get("portrait_evidence"):
            row = sheet["portrait_evidence"]
        result[key] = {field: row[field] for field in ("version", "visible_features", "user_styling")}
        if sheet.get("portrait_evidence") == row and sheet.get("revision"):
            result[key]["sheet_revision"] = sheet["revision"]
    return result
