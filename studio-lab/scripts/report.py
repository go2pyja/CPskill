"""Build a self-contained, offline Studio Lab report from a redacted run summary."""

from __future__ import annotations

import base64
import hashlib
import html
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

ASSETS = Path(__file__).resolve().parents[1] / "assets"


def _mime(file: Path) -> str:
    """Recognize exported media by header; snapshots often store PNGs with .img suffix."""
    with file.open("rb") as fp:
        header = fp.read(32)
    for sig, mime in (
        (b"\x89PNG\r\n\x1a\n", "image/png"),
        (b"\xff\xd8\xff", "image/jpeg"),
        (b"GIF87a", "image/gif"),
        (b"GIF89a", "image/gif"),
    ):
        if header.startswith(sig):
            return mime
    if header.startswith(b"RIFF") and header[8:12] == b"WEBP":
        return "image/webp"
    if header[4:8] == b"ftyp" and header[8:12] not in (b"avif", b"heic"):
        return "video/mp4"
    if header.startswith(b"\x1aE\xdf\xa3") and b"webm" in header:
        return "video/webm"
    return ""


def _prepare(data: dict) -> tuple[dict, dict[Path, tuple[int, str]]]:
    """Only 'path' on a report item can embed a file. Never resolve media from prompt text."""
    if not data.get("groups"):
        raise ValueError("至少需要一组实验记录。")
    files = {}
    start, end = int(data["start"]), int(data["end"])
    if not 1 <= start <= end <= 6:
        raise ValueError("阶段范围须在 1 至 6 之间，开始阶段不能晚于结束阶段。")

    def item(original):
        record = {k: v for k, v in original.items() if k in {"name", "key", "edit", "text", "detail"}}
        if not original.get("path"):
            return record
        where = str(original["path"])
        if where.startswith(("//", "\\\\")) or "://" in where:
            return dict(record, missing="外部地址未嵌入")
        try:
            p = Path(where).resolve(strict=True)
            if not p.is_file():
                raise ValueError
            if p not in files:
                mime = _mime(p)
                if not mime:
                    return dict(record, missing="不支持该媒体格式")
                files[p] = len(files), mime
            media, mime = files[p]
            record.update(media=media, mime=mime)
        except (OSError, ValueError, RuntimeError):
            record.update(missing="本地媒体不可用")
        return record

    groups = []
    for i, group in enumerate(data["groups"]):
        mapping = {int(stage["id"]): stage for stage in group["stages"]}
        stages = []
        for j in range(1, 7):
            stage = mapping.get(j, {})
            stages.append(
                {
                    "id": j,
                    "status": stage.get("status", "skipped"),
                    "note": stage.get("note", ""),
                    "seconds": stage.get("seconds"),
                    "calls": stage.get("calls") or [],
                    "raw": stage.get("raw"),
                    "inputs": [item(x) for x in stage.get("inputs") or []],
                    "outputs": [item(x) for x in stage.get("outputs") or []],
                    "ref_sets": [
                        {"segment": r["segment"], "source": r["source"],
                         "images": [item(x) for x in r["images"]]}
                        for r in stage.get("ref_sets") or []
                    ],
                }
            )
        groups.append(dict(name=str(group.get("name", i + 1)), stages=stages))
    return dict(
        title=str(data.get("title") or "单集流程实验"),
        mode=str(data.get("mode") or "阶段测试"),
        open_references=data.get("open_references") is True,
        notes=data.get("notes") or [],
        source=str(data.get("source") or ""),
        version=str(data.get("version") or ""),
        start=start,
        end=end,
        groups=groups,
    ), files


def render(data: dict, output: Path) -> Path:
    """Pack a report atomically, avoiding full-size copies of videos in Python memory."""
    value, files = _prepare(data)
    output = Path(output).resolve()
    if output in files:
        raise ValueError("报告路径与输入媒体相同。")
    value["report_id"] = hashlib.sha256(
        json.dumps(value, ensure_ascii=False, default=str).encode()
    ).hexdigest()[:24]
    encoded = json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), allow_nan=False, default=str
    ).replace("<", r"\u003c")
    template = (ASSETS / "report.html").read_text(encoding="utf-8-sig")
    js = (ASSETS / "report.js").read_text(encoding="utf-8-sig")
    head, tail = template.split("%%MEDIA%%")
    prefix, middle = head.split("%%DATA%%")
    prefix = prefix.replace("%%TITLE%%", html.escape(value["title"]))
    output.parent.mkdir(exist_ok=True, parents=True)
    tmp = NamedTemporaryFile(dir=output.parent, suffix=".tmp", delete=False)
    try:
        with tmp as f:
            f.write(prefix.encode())
            f.write(encoded.encode())
            f.write(middle.encode())
            for file, (num, _) in files.items():
                f.write(f'<script type="application/octet-stream" id="m{num}">'.encode())
                with file.open("rb") as stream:
                    for chunk in iter(lambda: stream.read(3 * 262144), b""):
                        f.write(base64.b64encode(chunk))
                f.write(b"</script>\n")
            f.write(tail.replace("%%SCRIPT%%", js).encode())
        os.replace(tmp.name, output)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
    return output
