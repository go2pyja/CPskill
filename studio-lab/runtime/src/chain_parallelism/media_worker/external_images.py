"""Accept explicitly selected external images without rewriting paid-job evidence."""

import hashlib
import re
from datetime import UTC, datetime

from chain_parallelism.media_worker.identity import digest
from chain_parallelism.media_worker.recovery import attempt_key, authorization_key
from chain_parallelism.media_worker.schema import MediaPrompt, MediaResource
from chain_parallelism.tasks.uploads import inspect_image


def _receipt_key(base_key, attempt):
    return f"{base_key.removesuffix('.json')}/accept_external_{attempt}.json"


def _provenance(value):
    required = {"tool", "prompt", "image_filename"}
    if (not isinstance(value, dict) or not required <= value.keys()
            or value.keys() - required - {"generation_id"}
            or value.get("tool") != "OpenAI imagegen"):
        raise ValueError("External image provenance must identify the OpenAI imagegen tool")
    if not isinstance(value["prompt"], str) or not 1 <= len(value["prompt"].strip()) <= 64000:
        raise ValueError("The actual external generation prompt is required")
    filename = value["image_filename"]
    if (not isinstance(filename, str) or not 1 <= len(filename) <= 255
            or filename in {".", ".."} or any(c in filename for c in "/\\")
            or any(ord(c) < 32 for c in filename)):
        raise ValueError("External image provenance requires its original filename")
    if "generation_id" in value and (
        not isinstance(value["generation_id"], str) or not 1 <= len(value["generation_id"]) <= 256
    ):
        raise ValueError("Invalid external generation identifier")
    return dict(value)


def _result(job, uri, content_hash, provenance):
    payload = job.model_dump()
    payload["conversion_notes"] = [*payload["conversion_notes"],
        "外部生成图片接纳：OpenAI imagegen；来源文件 " + provenance["image_filename"] + "。"]
    return MediaResource(**payload, source_type="generated", s3_url=uri,
                         content_sha256=content_hash).model_dump()


def _binding(*, task_id, session_id, asset_id, fingerprint, attempt, seal_digest, saved):
    return {
        "version": 1, "action": "accept_external_image", "confirmed": True,
        "task_id": task_id, "session_id": session_id, "asset_id": asset_id,
        "input_digest": fingerprint, "source_attempt": attempt,
        "seal_digest": seal_digest, "source_record_digest": digest(saved),
    }


def _source(saved, fingerprint, attempt):
    if (not isinstance(saved, dict) or saved.get("input_digest") != fingerprint
            or type(saved.get("submission_attempt")) is not int
            or saved["submission_attempt"] != attempt):
        raise ValueError("External image source journal does not match the exact input and attempt")
    if saved.get("status") != "unknown" and not (
        saved.get("status") == "failed" and saved.get("manual_authorization")
    ):
        raise ValueError("Only an unknown or failed manual image attempt can accept an external image")


async def _validate_durable_image(store, image_key, content_hash, content_type):
    body, mime = await store.get_image(image_key)
    if hashlib.sha256(body).hexdigest() != content_hash or mime != content_type:
        raise ValueError("External image content or type differs from its acceptance receipt")
    extension, actual_type = inspect_image(body)
    if extension not in {"png", "jpg"} or actual_type != content_type:
        raise ValueError("External recovery supports valid PNG or JPEG images only")


async def accepted_external_image(store, *, base_key, saved, task_id, asset_id,
                                  fingerprint, attempt, seal_digest, session_id):
    """Read an exact acceptance and revalidate its image; never submit or rewrite."""
    if not seal_digest or not session_id:
        return None
    receipt = await store.get_json(_receipt_key(base_key, attempt))
    if receipt is None:
        return None
    _source(saved, fingerprint, attempt)
    expected = _binding(task_id=task_id, session_id=session_id, asset_id=asset_id,
                        fingerprint=fingerprint, attempt=attempt,
                        seal_digest=seal_digest, saved=saved)
    if not isinstance(receipt, dict) or any(
        type(receipt.get(key)) is not type(value) or receipt[key] != value
        for key, value in expected.items()
    ):
        raise ValueError("External image acceptance does not match this sealed task and source attempt")
    provenance = _provenance(receipt.get("provenance"))
    job = MediaPrompt.model_validate(receipt.get("job_input"))
    if job.asset_id != asset_id or digest(job.model_dump()) != fingerprint:
        raise ValueError("External image acceptance contains a different image input")
    content_hash = receipt.get("content_sha256")
    if not isinstance(content_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", content_hash):
        raise ValueError("External image acceptance has no valid content hash")
    content_type = receipt.get("content_type")
    if not isinstance(content_type, str):
        raise ValueError("External image acceptance has no valid content type")
    extension = {"image/png": "png", "image/jpeg": "jpg"}.get(content_type)
    if not extension:
        raise ValueError("External recovery supports PNG or JPEG images only")
    key = store.upload_image_key(task_id, "reference_" + content_hash[:32], extension)
    uri = store.object_url(key)
    store.reference_image_key(uri, task_id=task_id)
    result = _result(job, uri, content_hash, provenance)
    if receipt.get("result") != result:
        raise ValueError("External image acceptance result was changed")
    await _validate_durable_image(store, key, content_hash, content_type)
    return result


async def prepare_external_image(store, *, task_id, session_id, job: MediaPrompt,
                                 expected_attempt, seal_digest, image_body: bytes,
                                 content_type, provenance: dict):
    """Validate one explicit import without writing any image, receipt or journal."""
    for value in (task_id, session_id):
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
            raise ValueError("Invalid task or session identity")
    if type(expected_attempt) is not int or expected_attempt < 1:
        raise ValueError("An exact positive source attempt is required")
    if not isinstance(seal_digest, str) or not re.fullmatch(r"[a-f0-9]{64}", seal_digest):
        raise ValueError("The complete storyboard seal digest is required")
    job = MediaPrompt.model_validate(job)
    if (not job.asset_id or job.appearance or job.reference_source or job.reference_images
            or job.reference_image_hashes):
        raise ValueError("Only an explicit sealed IFC text-to-image asset can be imported")
    provenance = _provenance(provenance)
    if not isinstance(image_body, bytes):
        raise ValueError("External image content must be bytes")
    extension, actual_type = inspect_image(image_body)
    if extension not in {"png", "jpg"} or actual_type != content_type:
        raise ValueError("External image must be PNG or JPEG and match its declared content type")
    content_hash = hashlib.sha256(image_body).hexdigest()
    fingerprint = digest(job.model_dump())
    base = store.video_job_key(task_id, "ifc_image_" + job.asset_id)
    saved = await store.get_json(attempt_key(base, expected_attempt))
    _source(saved, fingerprint, expected_attempt)
    if await store.get_json(attempt_key(base, expected_attempt + 1)) is not None:
        raise ValueError("A later image attempt already exists; do not replace its outcome")
    if await store.get_json(authorization_key(base, expected_attempt)) is not None:
        raise ValueError("The source attempt already has a paid retry authorization")
    image_key = store.upload_image_key(task_id, "reference_" + content_hash[:32], extension)
    uri = store.object_url(image_key)
    store.reference_image_key(uri, task_id=task_id)
    receipt = {
        **_binding(task_id=task_id, session_id=session_id, asset_id=job.asset_id,
                   fingerprint=fingerprint, attempt=expected_attempt,
                   seal_digest=seal_digest, saved=saved),
        "job_input": job.model_dump(), "content_sha256": content_hash,
        "content_type": content_type, "provenance": provenance,
        "result": _result(job, uri, content_hash, provenance),
    }
    key = _receipt_key(base, expected_attempt)
    existing = await store.get_json(key)
    if existing is not None:
        if not isinstance(existing, dict) or any(existing.get(k) != v for k, v in receipt.items()):
            raise ValueError("A different immutable external-image acceptance already exists")
        await accepted_external_image(store, base_key=base, saved=saved, task_id=task_id,
            asset_id=job.asset_id, fingerprint=fingerprint, attempt=expected_attempt,
            seal_digest=seal_digest, session_id=session_id)
    return {"receipt_key": key, "receipt": existing or receipt,
            "already_accepted": existing is not None, "image_key": image_key,
            "content_sha256": content_hash}


async def accept_external_image(store, *, confirmed=False, **kwargs):
    """Upload and atomically accept one external result; leave paid attempts intact."""
    if confirmed is not True:
        raise ValueError("Explicit confirmation is required to accept an external image")
    prepared = await prepare_external_image(store, **kwargs)
    if prepared["already_accepted"]:
        return prepared
    await store.put_bytes(prepared["image_key"], kwargs["image_body"], kwargs["content_type"])
    await _validate_durable_image(store, prepared["image_key"],
                                 prepared["content_sha256"], kwargs["content_type"])
    # Recheck the source after the upload and before publishing this acceptance.
    prepared = await prepare_external_image(store, **kwargs)
    if prepared["already_accepted"]:
        return prepared
    receipt = {**prepared["receipt"], "created_at": datetime.now(UTC).isoformat()}
    if not await store.claim_json(prepared["receipt_key"], receipt):
        current = await prepare_external_image(store, **kwargs)
        if not current["already_accepted"]:
            raise ValueError("External image acceptance was not durably acknowledged")
        return current
    return {**prepared, "receipt": receipt}
