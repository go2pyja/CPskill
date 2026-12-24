"""Task-scoped archive keys and the chapter chat projection of opening-frame reviews."""

import re

from chain_parallelism.creative.artifact_reader import ArtifactReadError, read_artifact
from chain_parallelism.creative.artifact_views import _diagnostic

_SEGMENT = re.compile(r"segment_[1-9][0-9]{0,119}")
_DIGEST = re.compile(r"[a-f0-9]{64}")
_STATUS = re.compile(r"[a-z][a-z0-9_]{0,63}")
REVIEW_FIELDS = ("segment_id", "frame_revision", "basis", "status", "stage", "observation", "suggestion",
                 "image_prompt", "video_prompt", "review_image_prompt", "revised_image_prompt",
                 "original_frame_revision", "replacement_frame_revision")


def _matches(pattern, value):
    return isinstance(value, str) and bool(pattern.fullmatch(value))


def review_archive_key(store, task_id, segment_id, frame_revision, basis):
    if not (isinstance(task_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,200}", task_id)
            and _matches(_SEGMENT, segment_id) and _matches(_DIGEST, frame_revision) and _matches(_DIGEST, basis)):
        raise ValueError("Invalid opening-frame review identity.")
    return store.frame_review_key(task_id, segment_id, frame_revision, basis)


async def load_review_archive(store, task_id, segment_id, frame_revision, basis):
    try:
        body = await store.get_json(review_archive_key(store, task_id, segment_id, frame_revision, basis))
    except Exception:
        # Storage errors can contain signed URLs, filenames or request credentials.
        raise ArtifactReadError("无法读取本集的首帧审查归档。") from None
    if not isinstance(body, dict) or body.get("task_id") != task_id:
        raise ArtifactReadError("首帧审查归档缺失或与本集不符。")
    return body


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _legacy_rows(artifacts):
    return _mapping(_mapping(artifacts.get("frame_suggestions")).get("items"))


def _versions(artifacts):
    versions = {}
    for sid, rows in _mapping(artifacts.get("frame_review_index")).items():
        if _matches(_SEGMENT, sid):
            for revision, meta in _mapping(rows).items():
                if (_matches(_DIGEST, revision) and isinstance(meta, dict)
                        and _matches(_DIGEST, meta.get("basis")) and _matches(_STATUS, meta.get("status"))):
                    versions.setdefault(sid, {})[revision] = {"status": meta["status"], "basis": meta["basis"]}
    for sid, row in _legacy_rows(artifacts).items():
        if (_matches(_SEGMENT, sid) and isinstance(row, dict) and row.get("segment_id", sid) == sid
                and _matches(_DIGEST, row.get("frame_revision"))):
            versions.setdefault(sid, {}).setdefault(row["frame_revision"], {"status": "legacy"})
    return versions


def _current(artifacts, sid):
    value = _mapping(_mapping(artifacts.get("first_frames")).get(sid)).get("revision")
    return value if _matches(_DIGEST, value) else None


def frame_review_view(artifacts):
    items = {}
    for sid, versions in _versions(artifacts).items():
        revision = _current(artifacts, sid)
        items[sid] = {"status": versions.get(revision, {}).get("status", "no_current_review"),
                      "versions": versions}
    return items, REVIEW_FIELDS, True


async def read_frame_review(snapshot, query, view, load_archive):
    """Directories read checkpoint metadata only. Content fetches at most one bound object."""
    artifacts = snapshot.get("artifacts") or {}
    sid = query.item_id
    items = view[0]
    versions = items.get(sid, {}).get("versions", {})
    if sid and not versions:
        raise ArtifactReadError("本集没有该段的首帧审查记录。")
    if query.view == "catalog" or not sid:
        directory = query.model_copy(update={"item_id": ""})
        result = read_artifact(snapshot, directory, extra_views={
            "frame_suggestions": (versions, REVIEW_FIELDS, True) if sid else view})
        result["item_id"] = sid
        for row in result["data"]:
            # The checkpoint metadata hash is not the archived body pagination token.
            row.pop("revision", None)
        return result

    revision = query.frame_revision or _current(artifacts, sid)
    meta = versions.get(revision)
    if not meta:
        raise ArtifactReadError("所选首帧版本没有审查记录。可用 view=catalog 和该段编号查询已审版本。")
    identity = {"segment_id": sid, "frame_revision": revision, **meta}
    if "basis" in meta:
        if load_archive is None:
            raise ArtifactReadError("本次对话无法读取首帧审查归档。")
        body = await load_archive(sid, revision, meta["basis"])
        if not isinstance(body, dict) or any(body.get(key) != value for key, value in identity.items()):
            raise ArtifactReadError("首帧审查归档缺失或与本集版本索引不符。")
    else:
        body = {**_legacy_rows(artifacts)[sid], **identity}
    safe = {key: _diagnostic(re.sub(r"(?i)(?:s3|https?)://[^\s\"'<>]+", "[链接已隐藏]", body[key]))
            for key in REVIEW_FIELDS if isinstance(body.get(key), str)}
    return read_artifact(snapshot, query, extra_views={"frame_suggestions": ({sid: safe}, REVIEW_FIELDS, True)})
