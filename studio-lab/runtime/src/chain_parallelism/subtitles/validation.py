"""字幕证据与计划的纯校验；时间只来自 ASR，校验失败不偷偷改写模型结果。"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata

from chain_parallelism.subtitles.formatting import _ass_time, _width, validate_utterances
from chain_parallelism.subtitles.schema import (
    FONT_SIZE_RATIO_RANGE,
    MARGIN_X_RATIO_RANGE,
    MARGIN_Y_RATIO_RANGE,
    OUTLINE_WIDTH_RATIO_MAX,
    ResolvedSubtitleStyle,
    SubtitleCue,
    SubtitleDocument,
    SubtitleEvidence,
    SubtitlePlan,
    SubtitlePlanCue,
    TranscriptUnit,
)

_NUMBER_UNIT = re.compile(
    r"\d+(?:[.,٫٬]\d+)*(?:[ \t]*)(?:毫升|毫克|厘米|毫米|公里|千米|公斤|"
    r"千克|分钟|小时|秒钟|摄氏度|平方米|立方米|升|克|米|分|秒|天|年|月|"
    r"[A-Za-z%°℃]+)"
)


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":")).encode()).hexdigest()


def _content(text: str) -> str:
    """比较正文时允许标点、空白变化；不删除数字、字母或组合附加符号。"""
    return "".join(c for c in unicodedata.normalize("NFC", text)
                   if not c.isspace() and not unicodedata.category(c).startswith("P"))


def _mapped_content(text: str) -> tuple[str, list[tuple[int, int]]]:
    """建立规范化字符到原文范围的映射，至少保证附加符号和 ZWJ 序列不被截开。

    本函数用于验证 ASR 自带词边界，不承担通用语言分词。遇到不能与原文匹配
    的词级结果直接报错；不会靠字符比例为它补时间。
    """
    clusters: list[tuple[int, int]] = []
    start = 0
    for index in range(1, len(text)):
        char, previous = text[index], text[index - 1]
        attached = (unicodedata.category(char).startswith("M") or char == "\u200d"
                    or previous == "\u200d" or 0xFE00 <= ord(char) <= 0xFE0F
                    or 0xE0100 <= ord(char) <= 0xE01EF
                    or 0x1F3FB <= ord(char) <= 0x1F3FF)
        if not attached:
            clusters.append((start, index))
            start = index
    if text:
        clusters.append((start, len(text)))
    chars: list[str] = []
    spans: list[tuple[int, int]] = []
    for left, right in clusters:
        for char in _content(text[left:right]):
            chars.append(char)
            spans.append((left, right))
    return "".join(chars), spans

# 词级时间戳异常，句级处理
def _word_units(row: dict, *, utterance_id: str, first_index: int) -> list[TranscriptUnit]:
    words = row.get("words")
    if words is None or words == []:
        return [TranscriptUnit(unit_id=f"w{first_index:06d}", utterance_id=utterance_id,
            text=row["text"], start_time=row["start_time"], end_time=row["end_time"],
            granularity="sentence")]
    if not isinstance(words, list):
        raise ValueError(f"{utterance_id} 的 words 必须为列表。")
    normalized, spans = _mapped_content(row["text"])
    cursor, previous_end = 0, row["start_time"]
    bounds: list[tuple[int, int, int, int]] = []
    for index, word in enumerate(words):
        if not isinstance(word, dict):
            raise ValueError(f"{utterance_id} 的第 {index + 1} 个词格式无效。")
        start, end, text = word.get("start_time"), word.get("end_time"), word.get("text")
        if (type(start) is not int or type(end) is not int or start < previous_end
                or end <= start or end > row["end_time"]):
            raise ValueError(f"{utterance_id} 的词时间无效、重叠或超出所属句子。")
        if not isinstance(text, str) or not _content(text):
            raise ValueError(f"{utterance_id} 的词文本缺少可对齐的正文。")
        part = _content(text)
        if normalized[cursor:cursor + len(part)] != part:
            raise ValueError(f"{utterance_id} 的 words 与句子正文不一致，不能猜测字符对齐。")
        stop = cursor + len(part)
        # 同一个组合字形可能由多个码位组成；词边界不能落在字形内部。
        if ((cursor and spans[cursor - 1] == spans[cursor])
                or (stop < len(spans) and spans[stop - 1] == spans[stop])):
            raise ValueError(f"{utterance_id} 的词边界拆开了组合字符。")
        bounds.append((spans[cursor][0], spans[stop - 1][1], start, end))
        cursor, previous_end = stop, end
    if cursor != len(normalized):
        raise ValueError(f"{utterance_id} 的 words 没有完整覆盖句子正文。")
    units = []
    for index, (left, _, start, end) in enumerate(bounds):
        # 词后的标点和空格附在该词上，开头标点附在首词，拼回后原文完全不变。
        begin = 0 if index == 0 else left
        finish = bounds[index + 1][0] if index + 1 < len(bounds) else len(row["text"])
        units.append(TranscriptUnit(unit_id=f"w{first_index + index:06d}",
            utterance_id=utterance_id, text=row["text"][begin:finish],
            start_time=start, end_time=end, granularity="word"))
    return units


def build_evidence(transcript: dict, *, duration_ms: int, width: int,
                   height: int) -> SubtitleEvidence:
    """校验 ASR 后形成最小证据；词级缺失时保留整句，禁止构造句内假时间。"""
    if type(width) is not int or type(height) is not int or min(width, height) <= 0:
        raise ValueError("字幕画幅必须为正整数像素。")
    rows = validate_utterances(transcript, duration_ms)
    if _content(transcript["text"]) != _content("".join(row["text"] for row in rows)):
        raise ValueError("ASR 全文与分句正文不一致。")
    units: list[TranscriptUnit] = []
    for index, (row, raw) in enumerate(zip(rows, transcript["utterances"], strict=True), 1):
        units.extend(_word_units({**row, "words": raw.get("words")},
            utterance_id=f"u{index:06d}", first_index=len(units) + 1))
    payload = {"text": transcript["text"], "duration_ms": duration_ms,
               "width": width, "height": height,
               "units": [unit.model_dump(mode="json") for unit in units]}
    return SubtitleEvidence(source_digest=_digest(payload), **payload)


def _has_control(text: str) -> bool:
    # 普通换行必须由 lines 数组表达；不允许注入新字幕事件或 ASS 样式命令。
    return any(unicodedata.category(c) in {"Cc", "Cs"} or c in {"\u2028", "\u2029"}
               for c in text)


def _protected_boundary(left: str, right: str) -> bool:
    """保护能确定的词内及数字边界，不用不完整词典假装理解所有语言。"""
    if not left or not right:
        return False
    # 固定的常用计量单位只是保护规则，不把它扩展为各语言语义断句词典。
    if any(match.start() < len(left) < match.end()
           for match in _NUMBER_UNIT.finditer(left + right)):
        return True
    if left[-1].isspace() or right[0].isspace():
        return False
    a, b = left[-1], right[0]
    if unicodedata.category(b).startswith("M") or a == "\u200d" or b == "\u200d":
        return True
    if a.isdigit() and (b.isdigit() or b.isalpha()):
        return True
    if a in {",", ".", "٫", "٬"} and len(left) > 1 and left[-2].isdigit() and b.isdigit():
        return True
    if a.isascii() and a.isalpha() and b.isdigit():
        return True
    # 拉丁、阿拉伯等连续字母通常属于同一词；CJK 单字可以有合法语义切点。
    if a.isalpha() and b.isalpha():
        return (unicodedata.east_asian_width(a) not in {"W", "F"}
                and unicodedata.east_asian_width(b) not in {"W", "F"})
    return False


def validate_plan(plan: SubtitlePlan, evidence: SubtitleEvidence) -> SubtitleDocument:
    """把来源范围解析成真实时间；拒绝漏字来源、错误校对和无效布局，不自行重排。"""
    if not isinstance(plan, SubtitlePlan) or not isinstance(evidence, SubtitleEvidence):
        raise TypeError("字幕校验需要 SubtitlePlan 和 SubtitleEvidence。")
    style = plan.style
    size = max(1, round(min(evidence.width, evidence.height) * style.font_size_ratio))
    resolved = ResolvedSubtitleStyle(font_family=style.font_family, font_size_px=size,
        color=style.color.upper(), outline_color=style.outline_color.upper(),
        outline_width_px=round(size * style.outline_width_ratio, 2), position=style.position,
        margin_x_px=round(evidence.width * style.margin_x_ratio),
        margin_y_px=round(evidence.height * style.margin_y_ratio), bold=style.bold)
    return _document_from_cues(plan.cues, evidence, resolved)


def _validate_resolved_style(style: ResolvedSubtitleStyle, evidence: SubtitleEvidence) -> None:
    """缓存保存的是像素值；用与首次解析相同的边界检查，不能信任任意缓存字号。"""
    short_side = min(evidence.width, evidence.height)
    if not (max(1, round(short_side * FONT_SIZE_RATIO_RANGE[0])) <= style.font_size_px
            <= max(1, round(short_side * FONT_SIZE_RATIO_RANGE[1]))):
        raise ValueError("字幕工程字号超出允许的像素范围。")
    if not 0 <= style.outline_width_px <= round(style.font_size_px * OUTLINE_WIDTH_RATIO_MAX, 2):
        raise ValueError("字幕工程描边超出允许的像素范围。")
    for value, dimension, limits in (
        (style.margin_x_px, evidence.width, MARGIN_X_RATIO_RANGE),
        (style.margin_y_px, evidence.height, MARGIN_Y_RATIO_RANGE),
    ):
        if not round(dimension * limits[0]) <= value <= round(dimension * limits[1]):
            raise ValueError("字幕工程边距超出允许的像素范围。")


def _document_from_cues(candidates: list[SubtitlePlanCue], evidence: SubtitleEvidence,
                        resolved: ResolvedSubtitleStyle) -> SubtitleDocument:
    """首次模型结果与持久化工程共用同一套来源、校对、边界和排版校验。"""
    _validate_resolved_style(resolved, evidence)
    units, cursor, cues = evidence.units, 0, []
    indices = {unit.unit_id: index for index, unit in enumerate(units)}
    size = resolved.font_size_px
    available_width = evidence.width - 2 * resolved.margin_x_px
    notes: list[str] = []
    for index, candidate in enumerate(candidates, 1):
        start, end = indices.get(candidate.start_unit_id), indices.get(candidate.end_unit_id)
        if start is None or end is None or start != cursor or end < start:
            raise ValueError(f"第 {index} 条字幕来源不存在、漏项、重复或顺序错误。")
        selected = units[start:end + 1]
        source = "".join(unit.text for unit in selected)
        if end + 1 < len(units) and selected[-1].utterance_id == units[end + 1].utterance_id:
            utterance_id = selected[-1].utterance_id
            left = "".join(unit.text for unit in units[:end + 1] if unit.utterance_id == utterance_id)
            right = "".join(unit.text for unit in units[end + 1:] if unit.utterance_id == utterance_id)
            if _protected_boundary(left, right):
                raise ValueError(f"第 {index} 条字幕的切点拆开了完整单词、数字或组合字符。")
        if any(not line.strip() or _has_control(line) for line in candidate.lines):
            raise ValueError(f"第 {index} 条字幕行为空或包含控制字符。")
        displayed = "".join(candidate.lines)
        if _content(displayed) != _content(source) and not candidate.correction_reason.strip():
            raise ValueError(f"第 {index} 条字幕修改了正文，必须说明校对原因。")
        if len(candidate.lines) == 2 and _content(displayed) == _content(source):
            # 用原文的空白判断词边界，不能把两行渲染时的换行误当成原有分词空格。
            _, source_spans = _mapped_content(source)
            split = len(_content(candidate.lines[0]))
            if 0 < split < len(source_spans):
                boundary = source_spans[split][0]
                if _protected_boundary(source[:boundary], source[boundary:]):
                    raise ValueError(f"第 {index} 条字幕换行拆开了完整单词、数字或组合字符。")
        if _ass_time(selected[0].start_time) == _ass_time(selected[-1].end_time):
            raise ValueError(f"第 {index} 条字幕短于 ASS 时间精度。")
        # 第一版仅作保守的字符宽度预检，不宣称等同于字体塑形后的真实像素。
        # 不擅自更改 LLM 的换行；把明显溢出反馈给它重新提交。
        for line in candidate.lines:
            if _width(line) * size / 2 > available_width:
                raise ValueError(f"第 {index} 条字幕行超过估算可用宽度，请分条、换行或调整字号。")
        if len(candidate.lines) * size * 1.4 + 2 * resolved.margin_y_px > evidence.height:
            raise ValueError(f"第 {index} 条字幕高度超出画面可用范围。")
        if selected[-1].end_time - selected[0].start_time < 600:
            notes.append(f"第 {index} 条字幕停留不足 0.6 秒，请核对阅读节奏。")
        # ID 由证据范围确定，单纯改颜色或校对文字不会改变同一字幕的标识。
        cue_id = "cue_" + _digest([evidence.source_digest, candidate.start_unit_id,
                                    candidate.end_unit_id])[:16]
        cues.append(SubtitleCue(cue_id=cue_id, source_unit_ids=[u.unit_id for u in selected],
            source_text=source, start_time=selected[0].start_time, end_time=selected[-1].end_time,
            lines=list(candidate.lines), correction_reason=candidate.correction_reason.strip()))
        cursor = end + 1
    if cursor != len(units):
        raise ValueError("字幕计划没有覆盖全部 ASR 单位。")
    return SubtitleDocument(source_digest=evidence.source_digest, duration_ms=evidence.duration_ms,
        width=evidence.width, height=evidence.height, style=resolved, cues=cues, warnings=notes)


def validate_document(document: SubtitleDocument, evidence: SubtitleEvidence) -> SubtitleDocument:
    """恢复成功缓存前重新锚定证据，拒绝被改动的时间、来源、编号和非法样式。

    model_validate 只能证明字段形状正确，不能证明记录中的时间仍属于这份音轨。
    因此先以缓存声明的范围重建合法工程，再逐条比对冻结的来源和实际毫秒值。
    """
    if not isinstance(document, SubtitleDocument) or not isinstance(evidence, SubtitleEvidence):
        raise TypeError("字幕缓存校验需要 SubtitleDocument 和 SubtitleEvidence。")
    # 模型实例可能被普通属性赋值修改；重新从数据验证，避免实例快速路径绕过类型检查。
    document = SubtitleDocument.model_validate(document.model_dump())
    for field in ("source_digest", "duration_ms", "width", "height"):
        if getattr(document, field) != getattr(evidence, field):
            raise ValueError(f"字幕工程 {field} 与原始 ASR 证据或画幅不一致。")
    candidates = [SubtitlePlanCue(start_unit_id=cue.source_unit_ids[0],
        end_unit_id=cue.source_unit_ids[-1], lines=list(cue.lines),
        correction_reason=cue.correction_reason) for cue in document.cues]
    canonical = _document_from_cues(candidates, evidence, document.style)
    for index, (saved, expected) in enumerate(zip(document.cues, canonical.cues, strict=True), 1):
        if saved.model_dump() != expected.model_dump():
            raise ValueError(f"第 {index} 条字幕的来源、时间、编号或校对记录与 ASR 证据不一致。")
    return canonical
