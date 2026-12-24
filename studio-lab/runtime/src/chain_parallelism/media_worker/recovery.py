"""Explicit, immutable consent for one additional sealed IFC image submission.

The original unknown journal is evidence and is never changed by authorization.
Each receipt permits only the immediately following attempt for one input/seal.
"""

import re
from datetime import UTC, datetime

from chain_parallelism.api_services.schemas import LEGACY_BYTE_IMAGE_MODEL
from chain_parallelism.media_worker.identity import digest
from chain_parallelism.media_worker.schema import MediaPrompt


def image_recovery_seal(state):
    """图片重试始终绑定实际授权该图的快照；新单集可在视频封版之前恢复。"""
    from chain_parallelism.creative.artifacts import require_storyboard_seal
    from chain_parallelism.creative.episode_dialog import enabled as episode_enabled

    artifacts = state.get("artifacts") or {}
    if episode_enabled(state):
        if (state.get("dialog") or {}).get("phase") == "character_image":
            from chain_parallelism.creative.character_image import standalone_character_seal

            return standalone_character_seal(state)
        from chain_parallelism.creative.episode_artifacts import require_image_seal

        return require_image_seal(artifacts) if artifacts.get("image_seal") else None
    return require_storyboard_seal(artifacts) if artifacts.get("storyboard_seal") else None


def image_identity(asset_digest, ratio, style, reference, regeneration=0, *, image_model=LEGACY_BYTE_IMAGE_MODEL):
    """付费生成按模型区分账本；历史默认模型和直接上传的原图沿用原键。"""
    payload = {"spec": asset_digest, "ratio": ratio, "visual_style": style, "reference": reference}
    if reference is None and image_model != LEGACY_BYTE_IMAGE_MODEL:
        payload["image_model"] = image_model
    if regeneration:
        payload["regeneration"] = regeneration
    return "image_" + digest(payload)[:20]


def sealed_image_identity(artifacts, rid, asset_digest, ratio, style, reference, regeneration, *, image_model=LEGACY_BYTE_IMAGE_MODEL):
    """兼容历史身份；完整生图输入相同时忽略只影响审阅的全局风格、名称和备注。"""
    from chain_parallelism.creative.image_prompt import final_image_input

    key = final_image_input(artifacts["asset_specs"][rid])
    seeds = (artifacts.get("dialog_media_cache") or {}).get("image_identity_seeds") or {}
    previous = (seeds.get(rid) or {}).get(key)
    if previous:
        asset_digest, style = previous["spec"], previous["style"]
    return image_identity(asset_digest, ratio, style, reference, regeneration, image_model=image_model)


def image_job_spec(state, asset_id, *, seal=None):
    """Reconstruct the frozen IFC image input; preflight verifies its journal hash.

    Use the same final/legacy text and ratio mapping as the production executor.
    """
    from chain_parallelism.creative.character_image import asset_visual_style
    from chain_parallelism.creative.dialog_media import regeneration_counters
    from chain_parallelism.creative.image_prompt import image_parameters

    artifacts = state["artifacts"]
    if seal is None:
        seal = image_recovery_seal(state)
    if not seal or asset_id not in seal["asset_digests"]:
        raise ValueError("Asset is not used by the sealed chapter")
    spec = artifacts["asset_specs"][asset_id]
    if spec.get("reference_id"):
        raise ValueError("Uploaded references do not need paid image resubmission")
    style = asset_visual_style(state, asset_id)
    production = state["request"].get("production") or {}
    model = production.get("image_model", LEGACY_BYTE_IMAGE_MODEL)
    prompt, ratio = image_parameters(spec, production, style)
    round_number = regeneration_counters(artifacts).get("images", {}).get(asset_id, 0)
    job_id = sealed_image_identity(artifacts, asset_id, seal["asset_digests"][asset_id],
                                   ratio, style, None, round_number, image_model=model)
    return MediaPrompt(resource_id=asset_id, asset_id=job_id,
        prompt=prompt, aspect_ratio=ratio, image_model=model)


def attempt_key(base_key: str, attempt: int) -> str:
    return base_key if attempt == 1 else f"{base_key.removesuffix('.json')}/attempt_{attempt}.json"


def authorization_key(base_key: str, attempt: int) -> str:
    return f"{base_key.removesuffix('.json')}/authorize_retry_{attempt}.json"


def _matches(receipt, *, task_id, asset_id, fingerprint, attempt, seal_digest, saved, session_id):
    expected = {
        "version": 1,
        "action": "resubmit_image_once",
        "confirmed_possible_duplicate_charge": True,
        "task_id": task_id,
        "session_id": session_id,
        "asset_id": asset_id,
        "input_digest": fingerprint,
        "source_attempt": attempt,
        "target_attempt": attempt + 1,
        "seal_digest": seal_digest,
        "source_record_digest": digest(saved),
    }
    return (
        isinstance(receipt, dict)
        and all(type(receipt.get(key)) is type(value) and receipt[key] == value
                for key, value in expected.items())
        and isinstance(receipt.get("session_id"), str) and bool(receipt["session_id"])
        and isinstance(receipt.get("reason"), str) and bool(receipt["reason"].strip())
    )


async def authorized_retry(store, *, base_key, saved, task_id, asset_id,
                           fingerprint, attempt, seal_digest, session_id):
    """Return an exact authorization key, or None without relaxing the guard."""
    if not seal_digest or not session_id or saved.get("submission_attempt") != attempt:
        return None
    if not can_authorize_retry(saved):
        return None
    key = authorization_key(base_key, attempt)
    receipt = await store.get_json(key)
    if _matches(receipt, task_id=task_id, asset_id=asset_id, fingerprint=fingerprint,
                attempt=attempt, seal_digest=seal_digest, saved=saved, session_id=session_id):
        return key
    return None


def can_authorize_retry(saved):
    """Include exhausted, explicitly transient business failures (e.g. HTTP 429)."""
    from chain_parallelism.media_worker.image_retry import MAX_RETRIES, compatible_retry_policy

    return saved.get("status") == "unknown" or (saved.get("status") == "failed" and (
        bool(saved.get("manual_authorization")) or (
            compatible_retry_policy(saved.get("retry_policy"))
            and saved.get("submission_attempt", 0) > MAX_RETRIES
            and (saved.get("failure") or {}).get("retryable") is True
        )
    ))


async def prepare_image_retry(store, *, task_id, asset_id, expected_input_digest,
                              expected_attempt, seal_digest, reason, session_id):
    """Read-only preflight for a deliberately selected historical attempt."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", task_id):
        raise ValueError("Invalid task ID")
    if not re.fullmatch(r"image_[a-f0-9]{20}", asset_id):
        raise ValueError("An explicit IFC image asset ID is required")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session_id):
        raise ValueError("Invalid session ID")
    if type(expected_attempt) is not int or expected_attempt < 1:
        raise ValueError("An exact positive source attempt is required")
    if not all(isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value)
               for value in (expected_input_digest, seal_digest)):
        raise ValueError("Exact input and storyboard seal digests are required")
    if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 1000:
        raise ValueError("A non-empty authorization reason is required")
    base = store.video_job_key(task_id, "ifc_image_" + asset_id)
    saved = await store.get_json(attempt_key(base, expected_attempt))
    if not saved or saved.get("input_digest") != expected_input_digest:
        raise ValueError("Image journal is missing or does not match the sealed input")
    if saved.get("submission_attempt") != expected_attempt:
        raise ValueError("Image submission attempt changed")
    if not can_authorize_retry(saved):
        raise ValueError("Only an unknown, failed manual or exhausted transient image attempt can be authorized")
    key = authorization_key(base, expected_attempt)
    receipt = {
        "version": 1, "action": "resubmit_image_once",
        "confirmed_possible_duplicate_charge": True,
        "task_id": task_id, "session_id": session_id, "asset_id": asset_id,
        "input_digest": expected_input_digest, "source_attempt": expected_attempt,
        "target_attempt": expected_attempt + 1, "seal_digest": seal_digest,
        "source_record_digest": digest(saved), "reason": reason.strip(),
    }
    existing = await store.get_json(key)
    if existing is not None and any(existing.get(k) != v for k, v in receipt.items()):
        raise ValueError("A different immutable authorization already exists")
    following = await store.get_json(attempt_key(base, expected_attempt + 1))
    if following and (not existing or following.get("input_digest") != expected_input_digest
                      or following.get("manual_authorization") != key):
        raise ValueError("The following attempt is not owned by this authorization")
    return {"authorization_key": key, "authorization": existing or receipt,
            "already_authorized": existing is not None,
            "next_attempt_status": following.get("status") if following else None}


async def authorize_image_retry(store, *, confirmed=False, **kwargs):
    """Atomically record consent; never submit, edit the seal or rewrite journals."""
    if confirmed is not True:
        raise ValueError("Explicit confirmation of possible duplicate charges is required")
    prepared = await prepare_image_retry(store, **kwargs)
    if prepared["already_authorized"]:
        return prepared
    record = {**prepared["authorization"], "created_at": datetime.now(UTC).isoformat()}
    if not await store.claim_json(prepared["authorization_key"], record):
        # Another writer won, or the write outcome was uncertain. Re-read exactly
        # this consent, never create a different attempt as an automatic fallback.
        current = await prepare_image_retry(store, **kwargs)
        if not current["already_authorized"]:
            raise ValueError("Image retry authorization was not durably acknowledged")
        return current
    return {**prepared, "authorization": record}
