"""The only public projection of a local episode snapshot. Raw state stays private."""

import base64
import hashlib
import json
import re
from pathlib import Path

from report import _mime

PHASES = ("", "story", "estimate", "director", "assets", "photography", "videos")
INDEX = {p: i for i, p in enumerate(PHASES) if p} | dict(layout=2, frames=5, delivery=6)
LABELS = ("", "剧本", "地点平面图", "导演分镜", "资产", "首帧与提示词", "视频与交付")


def read(path):
    return Path(path).resolve().read_text(encoding="utf-8-sig")


def load(path):
    return json.loads(read(path))


def save(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2, default=str), encoding="utf8")


def digest(value):
    return hashlib.sha256(value if isinstance(value, bytes) else value.encode()).hexdigest()


def clean(x):
    if isinstance(x, dict):
        if x.get("type") in ("reasoning", "thinking", "redacted_thinking"):
            return "[未展示内部推理]"
        return {
            k: clean(v)
            for k, v in x.items()
            if not re.search(
                r"(?i)(secret|api[_-]?key|password|authorization|bearer|signature|reasoning_content|^thinking$|^reasoning_text$|^token$|access.token|^s3_|^headers$|^cookie|^signed_url|^credentials$|^additional_kwargs|^response_metadata|://)",
                str(k),
            )
        }
    if isinstance(x, (tuple, list)):
        return [clean(v) for v in x]
    if isinstance(x, str):
        if x.lstrip().startswith(("{", "[")) and re.search(
            "(?i)api.key|secret|password|authorization|reasoning_content|access.token|signature|://|cookie", x
        ):
            try:
                return json.dumps(clean(json.loads(x)), ensure_ascii=False)
            except (ValueError, RecursionError):
                pass
        x = re.sub(
            r"""(?i)(?:secret|password|api[_-]?key|access[_-]?token|authorization|X-Amz-Signature)["']?\s*[:=]\s*["'][^"'\n]+["']""",
            "[已隐藏]",
            x,
        )
        x = re.sub(
            r'(?i)(?:https?://|s3://|data:(?:image|video|audio)/)[^\s\'"<>，。]+', "[媒体或外部地址]", x
        )
        x = re.sub(r'(?i)(?<![a-z0-9])(?:[A-Z]:[\\/]|file:/+)[^\n"<>]+', "[本机路径]", x)
        x = re.sub(
            r"(?i)(?:sk-[a-z0-9_\-]{12,}|(?:AKIA|ASIA)[A-Z0-9]{16}|Bearer\s+\S+|(?:password|api[_-]?key|X-Amz-Signature)\s*[:=]\s*[^\s,]+)",
            "[已隐藏]",
            x,
        )
        return x
    if isinstance(x, (int, float, bool)) or x is None:
        return x
    return clean(str(x))


def msg(m):
    def get(k):
        return m.get(k) if isinstance(m, dict) else getattr(m, k, None)

    return clean({k: get(k) for k in ("type", "name", "content", "tool_calls", "tool_call_id") if get(k)})


def walk(x):
    if isinstance(x, dict):
        yield x
        for v in x.values():
            yield from walk(v)
    elif isinstance(x, list):
        for v in x:
            yield from walk(v)


def locations(row):
    return [
        v
        for k, v in row.items()
        if isinstance(v, str) and (v.startswith("s3://") or k in ("s3_uri", "s3_url"))
    ]


class Files:
    def __init__(self, root, state):
        self.by_uri = {}
        self.by_sha = {}
        self.root = root
        refs = {
            uri: r.get("content_sha256") or r.get("content_hash")
            for r in walk(state)
            for uri in locations(r)
            if r.get("content_sha256") or r.get("content_hash")
        }
        if not root or not (root / "files.json").exists():
            return
        for uri, rel in load(root / "files.json").items():
            if not isinstance(rel, str) or ":" in rel or rel.startswith(("/", "\\")):
                raise ValueError("非法媒体路径")
            path = (root / rel).resolve()
            if not path.is_relative_to(root):
                raise ValueError("媒体超出快照目录")
            if not path.is_file():
                continue
            self.add(uri, path, refs.get(uri))

    def add(self, uri, path, expected=None):
        if not _mime(path):
            raise ValueError("不支持的媒体格式")
        with path.open("rb") as f:
            sha = hashlib.file_digest(f, "sha256").hexdigest()
        if expected and sha != expected:
            raise ValueError(f"媒体校验失败 {path.name}")
        self.by_uri[uri] = path
        self.by_sha[sha] = path

    def find(self, row):
        for r in walk(row):
            for uri in locations(r):
                if uri in self.by_uri:
                    return self.by_uri[uri]
            if (sha := r.get("content_sha256")) and sha in self.by_sha:
                return self.by_sha[sha]

    def reference_image_key(self, uri, *, task_id):
        if uri not in self.by_uri:
            raise ValueError("缺少参考图，请使用带原始图片的快照")
        return uri

    async def get_image(self, key):
        f = self.by_uri[key]
        if not _mime(f).startswith("image/"):
            raise ValueError("需要原始图片")
        return f.read_bytes(), _mime(f)

    async def reference_image_url(self, uri, *, task_id, expires_in):
        raw, mime = await self.get_image(self.reference_image_key(uri, task_id=task_id))
        return "data:" + mime + ";base64," + base64.b64encode(raw).decode()


def new_stage(i):
    return dict(id=i, status="skipped", note="", inputs=[], outputs=[], calls=[], seconds=None, raw={})


def reference_sets(s, i, files, *, jobs=(), archive=(), unsent=False):
    """Bind slot N to the Nth source of this job, never to the Nth upstream asset."""
    if i not in (5, 6):
        return []
    a = s["artifacts"]
    frames = a.get("first_frames") or {}
    videos = (a.get("render_manifest") or {}).get("segments") or {}
    rows = frames if i == 5 else videos
    planned = {j["key"]: j for j in jobs if j.get("phase") == ("frames" if i == 5 else "videos")}
    names = {k: v.get("name") or k for k, v in (a.get("asset_specs") or {}).items()}
    for row in (a.get("layout_images") or {}).values():
        if rid := (row.get("image") or {}).get("resource_id"):
            names[rid] = "地点平面图"
    for row in frames.values():
        if rid := (row.get("image") or {}).get("resource_id"):
            names[rid] = "本段首帧" if i == 6 else "修订底图"
    latest = {}
    for row in archive:
        if row.get("kind") == "video":
            k = row["resource_key"]
            if k not in latest or row["version"] >= latest[k]["version"]:
                latest[k] = row
    order = [g["segment_id"] for g in (a.get("video_groups") or {}).get("groups", [])]
    result = []
    for sid in dict.fromkeys([*order, *rows, *planned]):
        row, job = rows.get(sid) or {}, planned.get(sid)
        refs = row.get("source_revisions")
        source = "首帧版本记录" if i == 5 else "视频请求记录"
        if job and refs is None:
            refs = job.get("ref_bindings")
            source = "请求预览 · 未发送" if unsent else "请求方案 · 未确认提交"
        elif i == 6 and latest:
            current = latest.get(sid) or {}
            output = row.get("result") or {}
            if (current.get("storage_uri") and current["storage_uri"] == output.get("s3_url")
                    and (row.get("segment") or {}).get("segment_id") == sid):
                source = f"归档视频 · v{current['version']}"
            else:
                source = "快照记录 · 归档版本未核实"
        if not isinstance(refs, list):
            continue
        images = []
        for n, ref in enumerate(refs, 1):
            if not isinstance(ref, dict):
                ref = {}
            rid = ref.get("resource_id") or "未知素材"
            sha = ref.get("content_sha256")
            path = files.by_sha.get(sha) if sha else files.by_uri.get(ref.get("s3_url"))
            if path and not _mime(path).startswith("image/"):
                path = None
            images.append(card(names.get(rid, rid), key=rid, path=path,
                               detail=dict(slot=n, revision=ref.get("revision"), content_sha256=sha)))
        result.append(dict(segment=sid, source=source, images=images))
    return result


def card(name, text="", key=None, detail=None, path=None, edit=None):
    c = dict(name=name, key=key or name, text=text or "")
    if detail:
        c["detail"] = detail
    if edit and text and clean(text) == text:
        c["edit"] = edit
    c = clean(c)
    if path:
        c["path"] = str(path)
    return c


def records(s):
    return [
        card(
            "用户需求 · " + k,
            r.get("raw_text"),
            edit="records." + k + ".raw_text" if k.startswith(("rec_0", "rec_chat_")) else None,
        )
        for k, r in s["records"].items()
        if r.get("raw_text")
    ]


def outputs(s, i, files):
    ar = s["artifacts"]
    result = []

    def put(*args, **kw):
        result.append(card(*args, **kw))

    if i == 1:
        story = ar.get("story_spec") or {}
        if story:
            put(
                story.get("title") or "剧本梗概",
                story.get("synopsis"),
                "synopsis",
                story,
                edit="artifacts.story_spec.synopsis",
            )
            for j, scene in enumerate(story.get("scenes", [])):
                for k, b in enumerate(scene["beats"]):
                    put(
                        f"场 {j + 1} · 动作 {k + 1}",
                        b.get("action"),
                        detail=b,
                        edit=f"artifacts.story_spec.scenes.{j}.beats.{k}.action",
                    )
            for j, line in enumerate(story.get("dialogues", [])):
                put(
                    f"台词 {j + 1} · {line.get('speaker', '')}",
                    line["text"],
                    detail=line,
                    edit=None if line.get("locked") else f"artifacts.story_spec.dialogues.{j}.text",
                )
            if curve := ar.get("story_emotion_curve"):
                put("情绪曲线", detail=curve)
    elif i == 2:
        for k, v in (ar.get("layout_specs") or {}).items():
            img = (ar.get("layout_images") or {}).get(k, {})
            put("平面图 · " + k, v.get("image_prompt"), k, v, files.find(img))
        if e := ar.get("director_estimate"):
            put("导演估时", e.get("reason"), detail=e)
    elif i == 3:
        for key, row in (ar.get("director_storyboard") or ar.get("director_draft") or {}).items():
            for j, v in enumerate(row["shots"]):
                name = f"{key} · {v['shot_id']}"
                for f, label in [("action", "动作"), ("camera", "摄影")]:
                    if v.get(f):
                        put(
                            f"{name} · {label}",
                            v[f],
                            detail=v if f == "action" else None,
                            edit=f"artifacts.director_storyboard.{key}.shots.{j}.{f}",
                        )
    elif i == 4:
        specs = ar.get("asset_specs") or {}
        images = ar.get("variant_images") or {}
        for k in dict.fromkeys([*specs, *images]):
            v = specs.get(k, {})
            img = images.get(k, {})
            put(
                (v.get("name") or "资产") + " · " + k,
                v.get("image_prompt") or img.get("image", {}).get("prompt") or v.get("description"),
                k,
                v,
                files.find(img),
            )
            if v.get("description"):
                put(k + " · 资产描述", v["description"], edit=f"artifacts.asset_specs.{k}.description")
    elif i == 5:
        groups = {x["segment_id"]: x for x in (ar.get("video_groups") or {}).get("groups", [])}
        for k, v in (ar.get("prompt_pairs") or {}).items():
            g = groups.get(k, {})
            put(
                k + " · 首帧",
                v.get("image_prompt"),
                k,
                dict(group=g, pair=v),
                files.find(((ar.get("first_frames") or {}).get(k) or {}).get("image", {})),
            )
            put(
                k + " · 视频词",
                v.get("video_prompt"),
                detail=g,
                edit=f"artifacts.prompt_pairs.{k}.video_prompt",
            )
        reviews = ar.get("frame_review_index") or {}
        issues = ar.get("frame_review_issues") or {}
        if reviews or issues:
            labels = {"pass": "通过", "mismatch": "有偏差", "unavailable": "未能看图",
                      "uncertain": "无法确认", "redraw_failed": "重画失败"}
            lines = []
            for sid, frame in (ar.get("first_frames") or {}).items():
                entry = reviews.get(sid, {}).get(frame.get("revision"), {})
                label = labels.get(entry.get("status"), "无当前版本回执")
                note = issues.get(sid, {}).get("suggestion") or ""
                lines.append(f"{sid} · {label}  {note}".strip())
            put("首帧审查", "\n".join(lines), detail={"版本记录": reviews, "问题": issues})
    elif i == 6:
        vids = (
            ar.get("videos")
            or ar.get("final_videos")
            or {
                k: v["result"]
                for k, v in ((ar.get("render_manifest") or {}).get("segments") or {}).items()
                if v.get("result")
            }
        )
        if isinstance(vids, dict):
            for k, v in vids.items():
                pair = (ar.get("prompt_pairs") or {}).get(k, {})
                put(
                    "视频 · " + k,
                    pair.get("video_prompt"),
                    key=k,
                    detail=v,
                    path=files.find(v),
                    edit=f"artifacts.prompt_pairs.{k}.video_prompt" if pair else None,
                )
        if v := ar.get("delivery"):
            put("交付成片", detail=v, path=files.find(v))
        sub = ar.get("subtitles") or {}
        master = sub.get("clean_video") or {}
        burned = sub.get("final_video") or {}
        if sub.get("status") == "succeeded" and burned.get("output_uri"):
            ms = burned.get("duration_ms")
            info = f"{ms / 1000:.3f} 秒" if type(ms) is int else ""
            if burned.get("duration_source") == "ffprobe":
                info += " · 烧录回执缺少时长，已核对文件 SHA-256 并用 ffprobe 实测。"
            put("字幕成片", info, detail=burned, path=files.find(burned))
        elif not master and (v := ar.get("video_concat")):
            put("合并视频", detail=v, path=files.find(v))
        if master:
            put("无字幕母版", detail=master, path=files.find(master))
        if sub:
            status = sub.get("status")
            text = {"failed": "字幕交付失败", "unknown": "字幕回执待确认",
                    "no_speech": "未识别到对白，无需烧录字幕。", "succeeded": "烧录完成"}.get(status, "字幕处理中")
            if sub.get("error"):
                text += "\n" + str(sub["error"])
            put("字幕", text, detail=sub)
    return result


def inputs(s, i, files):
    items = records(s) if i < 6 else []
    for dep in ((), (), (1,), (2, 1), (3, 2, 1), (4, 3, 2, 1), (5, 4, 2))[i]:
        items.extend(outputs(s, dep, files))
    return items


def get(parent, k):
    return parent[int(k)] if isinstance(parent, list) else parent[k]


def patch(s, changes, start, files):
    options = {r["edit"]: r["text"] for r in inputs(s, start, files) if "edit" in r}
    allowed = {
        1: ["records."],
        2: ["artifacts.story_spec."],
        3: ["artifacts.story_spec."],
        4: ["artifacts.director_storyboard."],
        5: ["artifacts.director_storyboard.", "artifacts.asset_specs."],
        6: ["artifacts.prompt_pairs."],
    }[start]
    seen = set()
    for c in changes:
        key = c["field"]
        value = c["value"]
        if key in seen or key not in options or not key.startswith(tuple(allowed)):
            raise ValueError("请从直接消费该文本的阶段开始测试，或检查重复修改项 " + key)
        if options[key] != c["original"] or not isinstance(value, str) or not value.strip():
            raise ValueError("原文版本不符或新内容为空 " + key)
        seen.add(key)
        for path in [key] + (
            [key.replace("director_storyboard", "director_draft")]
            if "director_storyboard." in key and s["artifacts"].get("director_draft")
            else []
        ):
            parent = s
            for k in path.split(".")[:-1]:
                parent = get(parent, k)
            field = path.split(".")[-1]
            if parent[field] != c["original"]:
                raise ValueError("快照中的草稿与已批准版本不一致")
            parent[field] = value
    return sorted(seen)
