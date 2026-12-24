"""把本轮媒体回执归并为审阅、任务结果和 CP 共用的安全错误信息。"""

from __future__ import annotations

import re

from chain_parallelism.media_failure import image_failure, video_failure
from chain_parallelism.media_worker.identity import digest

_ID = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,79}")
_NAME = re.compile(r"[\w \u3000·、.，。()（）【】《》-]{1,80}")
_SECRET = re.compile(
    r"(?i)(?:\bsk-|(?:AKIA|ASIA)[A-Z0-9]{16}|bearer\b|authorization|token\b|password|[A-Za-z0-9]{32})"
)
_IMAGE_ROWS = {"layout": "layout_images", "assets": "variant_images", "frames": "first_frames"}
_LABELS = {
    "layout": "平面图", "assets": "资产图", "frames": "首帧图", "videos": "视频",
    "images": "图片", "character_image": "角色图",
}
_PHASES = {
    "layout_images": "layout", "asset_images": "assets", "first_frames": "frames",
    "image_generation": "images", "media_worker": "images",
    "video_generation": "videos", "video_worker": "videos",
}


def _item(key, name, failure):
    # Never merge worker payloads here. They contain provider responses, prompts and URLs.
    if not isinstance(name, str) or not _NAME.fullmatch(name) or _SECRET.search(name):
        name = None
    return {"id": key, "name": name, **failure}


def _images(phase, artifacts, current, failures):
    specs = artifacts.get("asset_specs") or {}
    layout_ids = {"layout_" + digest(key)[:20]: key for key in artifacts.get("layout_specs") or {}}
    items = {}
    for row in failures:
        if not isinstance(row, dict):
            continue
        key = row.get("resource_id")
        if not isinstance(key, str) or not _ID.fullmatch(key) or _SECRET.search(key):
            continue
        if phase == "layout":
            key = layout_ids.get(key, key)
        elif phase == "frames":
            key = key.replace("frame_", "segment_", 1)
        name = (specs.get(key) or {}).get("name")
        items[key] = _item(key, name, image_failure(row))
    if phase in _IMAGE_ROWS:
        # The render manifest includes *all* image stages. Count this stage only.
        rows = current.get(_IMAGE_ROWS[phase]) or {}
        succeeded = {k for k, v in rows.items() if v.get("image")}
    else:
        rows = (current.get("render_manifest") or {}).get("images") or {}
        succeeded = set(rows) | {
            v["resource_id"] for v in (current.get("media_worker") or {}).get("resources") or []
            if v.get("resource_id")
        }
        if phase == "character_image":
            succeeded.clear()
    return [items[k] for k in sorted(items)], len(succeeded - items.keys())


def _videos(current, missing):
    results = dict(missing)
    for key, row in current.items():
        if key.startswith("video_") and isinstance(row, dict) and row.get("segment_id") and row.get("status"):
            results[row["segment_id"]] = row
    for row in (current.get("video_worker") or {}).get("videos") or []:
        if row.get("segment_id"):
            results[row["segment_id"]] = row
    for sid, entry in ((current.get("render_manifest") or {}).get("segments") or {}).items():
        if row := entry.get("result"):
            results[sid] = row
    results = {sid: row for sid, row in results.items()
               if isinstance(sid, str) and _ID.fullmatch(sid) and not _SECRET.search(sid)}
    items = [_item(sid, None, video_failure(row)) for sid, row in results.items()
             if row.get("status") != "succeeded" or row.get("error")]
    return items, len(results) - len(items)


def from_failure(output: dict, *, state: dict | None = None, stage: str | None = None) -> dict | None:
    """Read receipts from the failed unit only. State can retain obsolete attempts indefinitely."""
    state = state or {}
    current = output.get("artifacts", output) or {}
    phase = (state.get("dialog") or {}).get("phase") or stage or output.get("last_task")
    phase = _PHASES.get(phase, phase)
    failures = [v for k, v in current.items() if k.startswith("failure_") and isinstance(v, dict)]
    failures.extend((current.get("media_worker") or {}).get("errors") or [])
    if failures:
        if phase not in _IMAGE_ROWS:
            phase = next((p for p, key in _IMAGE_ROWS.items() if key in current), phase)
        if phase not in _LABELS or phase == "videos":
            phase = "images"
        artifacts = {**(state.get("artifacts") or {}), **current}
        items, succeeded = _images(phase, artifacts, current, failures)
    elif phase == "render" and "video_worker" in current and "render_manifest" in current:
        # Legacy delivery can include unused failed segments from a partial delivery.
        return None
    elif phase == "videos" or (phase not in _LABELS and phase != "delivery"):
        phase = "videos"
        items, succeeded = _videos(current, output.get("video_failures") or {})
    else:
        return None
    if not items:
        return None

    total = succeeded + len(items)
    first = items[0]
    same = all(item["code"] == first["code"] for item in items)
    summary = f"{_LABELS[phase]}已完成 {succeeded}/{total}。"
    if len(items) == 1:
        summary += f"{first['id']} {first['message']}"
    elif same:
        summary += f"{len(items)} 项未完成。{first['message']}"
    else:
        summary += f"{len(items)} 项未完成，请逐项查看失败原因。"
    return {
        "code": first["code"] if same else "media_partial_failure",
        "message": summary, "stage": phase,
        "retryable": any(item["retryable"] for item in items),
        "requires_revision": any(item["requires_revision"] for item in items),
        "total": total, "succeeded": succeeded, "failed": len(items), "failed_items": items,
    }


def review_failure(dialog, actions, extra):
    """A review interrupt can require edits without permitting a retry or a new paid generation."""
    error = dialog.get("media_error")
    if not dialog.get("media_failure") or not error or error["stage"] != dialog["phase"]:
        return
    extra["media_error"] = error
    # Recovery reuses the journal. A redraw would bypass it, including for an uncertain submission.
    if "regenerate" in actions:
        actions.remove("regenerate")
    if not error["retryable"]:
        if "approve" in actions:
            actions.remove("approve")
        if error["requires_revision"]:
            extra["retry_needs_revision"] = True
    if error["stage"] == "videos":
        extra["recoverable_video_ids"] = [row["id"] for row in error["failed_items"] if row["retryable"]]


def failed_redraw(dialog, phase, key):
    """A revision turn must change the rejected input, not just increment its paid generation round."""
    error = dialog.get("media_error") or {}
    return bool(error) and error.get("stage") == phase and any(
        row["id"] == key and not row["retryable"] for row in error["failed_items"]
    )
