"""将 ASR 句级时间戳转换为字幕；不估算逐字时间，也不改写识别内容。"""

from __future__ import annotations

import html
import unicodedata
import warnings
from typing import Any

from chain_parallelism.subtitles.schema import SubtitleDocument


def validate_utterances(transcript: dict[str, Any], duration_ms: int) -> list[dict[str, Any]]:
    """校验实际成片时间线，原样保留句子的毫秒范围，不排序或截断错误时间。"""
    if type(duration_ms) is not int or duration_ms <= 0:
        raise ValueError("音轨实际时长必须为正整数毫秒。")
    text, rows = transcript.get("text"), transcript.get("utterances")
    if not isinstance(text, str) or not isinstance(rows, list):
        raise ValueError("ASR 必须返回全文和分句列表。")
    if not rows:
        if text.strip():
            raise ValueError("ASR 有文本但没有句级时间戳，无法生成同步字幕。")
        return []
    if not text.strip():
        raise ValueError("ASR 全文为空但返回了分句，需要核对识别结果。")
    cues, previous_end = [], 0
    for index, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise ValueError(f"第 {index} 条字幕格式无效。")
        start, end, sentence = row.get("start_time"), row.get("end_time"), row.get("text")
        if (type(start) is not int or type(end) is not int or start < 0
                or end <= start or end > duration_ms):
            raise ValueError(f"第 {index} 条字幕时间无效或超出成片时长。")
        if start < previous_end:
            raise ValueError(f"第 {index} 条字幕时间倒序或重叠，不能自动猜测修正。")
        if not isinstance(sentence, str) or not sentence.strip():
            raise ValueError(f"第 {index} 条字幕文本为空。")
        cues.append({"text": sentence, "start_time": start, "end_time": end})
        previous_end = end
    return cues


def _plain_text(text: str) -> str:
    """将输入换行折成空格，防止识别结果构造额外 SRT 序号或 ASS 事件。"""
    return " ".join(text.split())


def _width(text: str) -> int:
    """按显示宽度近似计算中英文占位；中文字符为两个单位。"""
    return sum(0 if unicodedata.combining(c) else
               2 if unicodedata.east_asian_width(c) in {"W", "F"} else 1 for c in text)


def _wrap(text: str, max_width: int) -> list[str]:
    """最多分成两行，不拆时间轴；异常长句保留全文并提示人工检查。"""
    text = _plain_text(text)
    width = _width(text)
    if width <= max_width:
        return [text]
    if width > 2 * max_width:
        warnings.warn("字幕句子过长，保留全文及原时间戳，请检查排版。", UserWarning, stacklevel=2)
    target = width / 2
    candidates, running = [], 0
    for i, char in enumerate(text[:-1], 1):
        running += _width(char)
        # 优先在标点/词边界换行；中文连续字符也可直接换行。
        penalty = 0 if char.isspace() or char in "，。！？；、,.!?;:" else 1
        if char.isascii() and char.isalnum() and text[i].isascii() and text[i].isalnum():
            penalty += max_width
        candidates.append((abs(running - target) + penalty, i))
    if not candidates:
        return [text]
    _, at = min(candidates)
    return [text[:at].rstrip(), text[at:].lstrip()]


def _srt_time(milliseconds: int) -> str:
    seconds, ms = divmod(milliseconds, 1000)
    minutes, second = divmod(seconds, 60)
    hour, minute = divmod(minutes, 60)
    return f"{hour:02}:{minute:02}:{second:02},{ms:03}"


def render_srt(cues: list[dict[str, Any]]) -> str:
    """输出 UTF-8 SRT 内容；每个分句对应一条字幕，时间保留到毫秒。"""
    blocks = []
    for index, cue in enumerate(cues, 1):
        text = "\n".join(html.escape(line, quote=False) for line in _wrap(cue["text"], 44))
        blocks.append(f"{index}\n{_srt_time(cue['start_time'])} --> {_srt_time(cue['end_time'])}\n{text}\n")
    return "\n".join(blocks)


def _ass_time(milliseconds: int) -> str:
    # ASS 只支持百分之一秒；四舍五入仅用于格式表示，原始毫秒保留在 SRT/JSON。
    centiseconds = (milliseconds + 5) // 10
    seconds, cs = divmod(centiseconds, 100)
    minutes, second = divmod(seconds, 60)
    hour, minute = divmod(minutes, 60)
    return f"{hour}:{minute:02}:{second:02}.{cs:02}"


def _ass_text(text: str, max_width: int) -> str:
    # ASS 的花括号和反斜线会改变渲染行为；用可见全角符号阻止上游注入样式。
    safe = text.translate(str.maketrans({"\\": "＼", "{": "｛", "}": "｝"}))
    return r"\N".join(_wrap(safe, max_width))


def render_ass(cues: list[dict[str, Any]], *, width: int, height: int) -> str:
    """按实际画幅生成白字黑边字幕；字体与 Lambda 镜像中打包的字体保持一致。"""
    if type(width) is not int or type(height) is not int or min(width, height) <= 0:
        raise ValueError("字幕画幅必须为正整数像素。")
    if any(_ass_time(cue["start_time"]) == _ass_time(cue["end_time"]) for cue in cues):
        raise ValueError("字幕短于 ASS 可表示的时间精度，请核对原始时间戳。")
    size = max(16, round(height * 0.045))
    margin_x, margin_y = max(12, round(width * 0.08)), max(16, round(height * 0.06))
    max_width = max(8, int((width - 2 * margin_x) / size * 2))
    header = (
        "[Script Info]\nScriptType: v4.00+\n"
        f"PlayResX: {width}\nPlayResY: {height}\nWrapStyle: 2\nScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Default,Noto Sans CJK SC,{size},&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,{max(1, round(size * 0.06))},0,2,{margin_x},{margin_x},{margin_y},1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    return header + "".join(
        f"Dialogue: 0,{_ass_time(cue['start_time'])},{_ass_time(cue['end_time'])},Default,,0,0,0,,{_ass_text(cue['text'], max_width)}\n"
        for cue in cues
    )


def render_document_srt(document: SubtitleDocument) -> str:
    """直接序列化已校验工程；严格保留 Agent 的分条和换行，不再调用 _wrap。"""
    blocks = []
    for index, cue in enumerate(document.cues, 1):
        text = "\n".join(html.escape(line, quote=False) for line in cue.lines)
        blocks.append(f"{index}\n{_srt_time(cue.start_time)} --> {_srt_time(cue.end_time)}\n{text}\n")
    return "\n".join(blocks)


def _document_ass_line(text: str) -> str:
    """正文不能携带 ASS 控制序列；换行只能来自工程中的 lines。"""
    return text.translate(str.maketrans({"\\": "＼", "{": "｛", "}": "｝"}))


def _ass_color(rgb: str) -> str:
    # 用户和模型采用常见 RGB；ASS 则要求不透明的 AABBGGRR。
    return "&H00" + rgb[5:7] + rgb[3:5] + rgb[1:3]


def render_document_ass(document: SubtitleDocument) -> str:
    """按工程中冻结的像素样式输出 ASS；不覆盖模型决定的字幕边界。"""
    style = document.style
    alignment = {"bottom": 2, "center": 5, "top": 8}[style.position]
    header = (
        "[Script Info]\nScriptType: v4.00+\n"
        f"PlayResX: {document.width}\nPlayResY: {document.height}\n"
        "WrapStyle: 2\nScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Default,{style.font_family},{style.font_size_px},{_ass_color(style.color)},"
        f"{_ass_color(style.color)},{_ass_color(style.outline_color)},&H80000000,"
        f"{-1 if style.bold else 0},0,0,0,100,100,0,0,1,{style.outline_width_px:g},0,"
        f"{alignment},{style.margin_x_px},{style.margin_x_px},{style.margin_y_px},1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    blocks = []
    for cue in document.cues:
        if _ass_time(cue.start_time) == _ass_time(cue.end_time):
            raise ValueError("字幕短于 ASS 可表示的时间精度。")
        text = r"\N".join(_document_ass_line(line) for line in cue.lines)
        blocks.append(f"Dialogue: 0,{_ass_time(cue.start_time)},{_ass_time(cue.end_time)},"
                      f"Default,,0,0,0,,{text}\n")
    return header + "".join(blocks)
