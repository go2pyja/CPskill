"""字幕工程的公共数据契约；不依赖 Agent、网关、存储或创作状态。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

FONT_SIZE_RATIO_RANGE = (0.025, 0.09)
OUTLINE_WIDTH_RATIO_MAX = 0.15
MARGIN_X_RATIO_RANGE = (0.03, 0.20)
MARGIN_Y_RATIO_RANGE = (0.02, 0.25)


class SubtitleModel(BaseModel):
    """拒绝额外字段和隐式类型转换，避免模型把时间或样式偷偷变成另一种类型。"""

    model_config = ConfigDict(extra="forbid", strict=True)


class TranscriptUnit(SubtitleModel):
    """一个不可进一步猜测时间的 ASR 单位；text 保留所属标点和空白。"""

    unit_id: str
    utterance_id: str
    text: str
    start_time: int = Field(ge=0)
    end_time: int = Field(gt=0)
    granularity: Literal["word", "sentence"]


class SubtitleEvidence(SubtitleModel):
    """Agent 可见的最小证据，不含签名链接、凭据或 Creative 的历史消息。"""

    source_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    text: str
    duration_ms: int = Field(gt=0)
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    units: list[TranscriptUnit]


class SubtitleStyle(SubtitleModel):
    """第一版只暴露已支持的样式；字号按画面短边，避免竖屏越高字越大。"""

    font_family: Literal["Noto Sans CJK SC"] = "Noto Sans CJK SC"
    font_size_ratio: float = Field(default=0.045, ge=FONT_SIZE_RATIO_RANGE[0], le=FONT_SIZE_RATIO_RANGE[1])
    color: str = Field(default="#FFFFFF", pattern=r"^#[0-9a-fA-F]{6}$")
    outline_color: str = Field(default="#000000", pattern=r"^#[0-9a-fA-F]{6}$")
    outline_width_ratio: float = Field(default=0.06, ge=0, le=OUTLINE_WIDTH_RATIO_MAX)
    position: Literal["bottom", "center", "top"] = "bottom"
    margin_x_ratio: float = Field(default=0.10, ge=MARGIN_X_RATIO_RANGE[0], le=MARGIN_X_RATIO_RANGE[1])
    margin_y_ratio: float = Field(default=0.06, ge=MARGIN_Y_RATIO_RANGE[0], le=MARGIN_Y_RATIO_RANGE[1])
    bold: bool = False


class SubtitlePlanCue(SubtitleModel):
    """LLM 选择来源范围与展示内容，不允许填写自创的秒数或 ASS 指令。"""

    start_unit_id: str
    end_unit_id: str
    lines: list[str] = Field(min_length=1, max_length=2)
    correction_reason: str = Field(default="", max_length=1000)


class SubtitlePlan(SubtitleModel):
    """一次校对的结构化结果；首次生成与未来的编辑共用相同字幕契约。"""

    style: SubtitleStyle = Field(default_factory=SubtitleStyle)
    cues: list[SubtitlePlanCue]


class ResolvedSubtitleStyle(SubtitleModel):
    """把选定样式解析为实际像素并持久化，避免恢复时套用新的默认样式。"""

    font_family: Literal["Noto Sans CJK SC"]
    font_size_px: int = Field(gt=0)
    color: str = Field(pattern=r"^#[0-9a-fA-F]{6}$")
    outline_color: str = Field(pattern=r"^#[0-9a-fA-F]{6}$")
    outline_width_px: float = Field(ge=0)
    position: Literal["bottom", "center", "top"]
    margin_x_px: int = Field(ge=0)
    margin_y_px: int = Field(ge=0)
    bold: bool


class SubtitleCue(SubtitleModel):
    """已验证的字幕；来源与显示文字并存，校对不会覆盖识别证据。"""

    cue_id: str
    source_unit_ids: list[str] = Field(min_length=1)
    source_text: str
    start_time: int = Field(ge=0)
    end_time: int = Field(gt=0)
    lines: list[str] = Field(min_length=1, max_length=2)
    correction_reason: str = ""


class SubtitleDocument(SubtitleModel):
    """唯一的字幕工程产物；SRT 和 ASS 都由本工程派生。"""

    version: Literal[1] = 1
    source_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    duration_ms: int = Field(gt=0)
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    style: ResolvedSubtitleStyle
    cues: list[SubtitleCue]
    warnings: list[str] = Field(default_factory=list)
