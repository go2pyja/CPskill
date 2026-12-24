"""Session-scoped data exchanged between the console history owner and the chat Runtime."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class HistoryLookup(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    message_id: str = Field(default="", max_length=128, description="已知的本章消息编号，用于逐字回读。")
    query: str = Field(default="", max_length=240, description="未知编号时，按本章原话中的词检索。")
    role: Literal["user", "assistant"] = Field(default="user", description="回读用户原话选 user，助手提出的方案选 assistant。")
    offset: int = Field(default=0, ge=0, description="使用上页返回的 next_offset 继续读取。")
    decisions: bool = Field(default=False, description="查询当前生效的决定。可分页并用 query 过滤。")

    @model_validator(mode="after")
    def select_one(self):
        if self.message_id and (self.query or self.decisions):
            raise ValueError("按编号回读原文，或搜索消息和决定")
        return self


class RememberDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    key: str = Field(min_length=1, max_length=100, description="决定的稳定主题，改口时沿用已有 key。")
    quote: str = Field(min_length=1, max_length=2000, description="本轮用户亲自给出的明确决定，逐字引文。")
    option_message_id: str = Field(default="", max_length=128, description="用户选择此前助手提出的方案时填写该回复编号。")
    option_quote: str = Field(default="", max_length=1000, description="被选方案在这条助手回复中的逐字引文。")

    @model_validator(mode="after")
    def option_source(self):
        if bool(self.option_message_id) != bool(self.option_quote.strip()):
            raise ValueError("所选方案需要同时提供助手回复编号和原话")
        return self


class SourcePage(BaseModel):
    items: list[dict] = Field(max_length=8)
    next_offset: int | None = None


class RecalledHistory(BaseModel):
    lookup: HistoryLookup
    result: SourcePage


class SessionContext(BaseModel):
    summary: str = Field(default="", max_length=20_000)
    decisions: list[dict[str, str]] = Field(default_factory=list)
    decision_count: int = Field(default=0, ge=0)
    history_omitted: int = Field(default=0, ge=0)
    sources: list[dict[str, str]] = Field(default_factory=list)
    # A transient, chapter-scoped index of the card visible when the user began this message.
    displayed_notice: dict | None = None
    # The console resolves each request in its own SQLite session. These pages are transient.
    recalled: list[RecalledHistory] = Field(default_factory=list, max_length=4)
