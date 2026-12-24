"""平台封装的字节 ASR：主 Runtime 发起一次同步请求，不自动重提付费任务。"""

from __future__ import annotations

import re
from copy import deepcopy
from typing import Any
from urllib.parse import urlsplit

import httpx
from pydantic import (
    BaseModel, ConfigDict, Field, ValidationError, ValidatorFunctionWrapHandler, field_validator,
)

from chain_parallelism.api_services.errors import (
    MediaApiError,
    MediaBusinessError,
    MediaHTTPError,
    MediaResponseError,
)
from chain_parallelism.api_services.http import MediaHttpClient
from chain_parallelism.config import Settings
from chain_parallelism.llm_gateway.client import build_authorization

ASR_PATH = "/ai/audio/byteplus/asr/transcriptions"
ASR_PROVIDER = "byteplus-seed-asr-2.0"
_FORMATS = {"raw", "wav", "mp3", "ogg", "pcm", "spx", "amr", "aac", "m4a"}


class AsrWord(BaseModel):
    """原始字词时间证据；confidence 仅保留，不据此删除识别内容。"""

    model_config = ConfigDict(strict=True, extra="ignore")
    text: str = Field(min_length=1)
    start_time: int = Field(ge=0)
    end_time: int = Field(ge=0)
    confidence: float | None = Field(default=None, allow_inf_nan=False)


class AsrUtterance(BaseModel):
    """服务端分句时间单位为毫秒；禁止把浮点、字符串或布尔值当整数。"""

    model_config = ConfigDict(strict=True, extra="ignore")
    text: str
    start_time: int = Field(ge=0)
    end_time: int = Field(ge=0)
    # 旧回执可能只有句级时间；缺失时不能按字数伪造字词时间。
    words: list[AsrWord] | None = None

    @field_validator("words", mode="wrap")
    @classmethod
    def use_sentence_time_for_negative_words(
        cls, value: Any, handler: ValidatorFunctionWrapHandler,
    ) -> list[AsrWord] | None:
        """只有词起止时间为负时才舍弃本句词级对齐，沿用 ASR 的原句和句级时间。"""
        try:
            return handler(value)
        except ValidationError as exc:
            # 先完整校验词列表，避免一个负时间把缺字段或类型错误也掩盖掉。
            errors = exc.errors(include_input=False, include_url=False)
            if all(
                error["type"] == "greater_than_equal" and error["loc"][-1] in {"start_time", "end_time"}
                for error in errors
            ):
                return None
            raise


class AsrTranscript(BaseModel):
    """请求标识仅用于排查；当前封装没有按标识查询或继续跟踪的接口。"""

    model_config = ConfigDict(strict=True, extra="ignore", populate_by_name=True)
    request_id: str = Field(alias="requestId", min_length=1)
    text: str
    utterances: list[AsrUtterance]
    duration_ms: int | None = Field(default=None, alias="durationMs", ge=0)


def _dump_transcript(transcript: AsrTranscript) -> dict[str, Any]:
    """保持历史句级输出结构，仅在服务端确实提供时写入字词证据。"""
    result = transcript.model_dump(mode="json")
    for row in result["utterances"]:
        if row["words"] is None:
            row.pop("words")
        else:
            for word in row["words"]:
                if word["confidence"] is None:
                    word.pop("confidence")
    return result


def recover_cached_transcript(
    transcript: dict[str, Any], raw_response: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """从同一次调用的归档回执补回旧代码忽略的 words，不访问识别接口。

    回填前核对请求、全文和全部句子边界。归档不匹配时明确失败，不用另一个
    音轨的时间戳替换缓存；宿主仍应保留成功识别记录，不能因此重新付费提交。
    """
    try:
        saved = AsrTranscript.model_validate(transcript)
    except ValidationError:
        raise MediaResponseError("已保存的 ASR 转写格式无效，未重新提交识别。") from None
    if not saved.request_id.strip():
        raise MediaResponseError("已保存的 ASR 转写缺少请求标识，未重新提交识别。")
    result = deepcopy(transcript)
    # 缓存可能直接保存了含负时间的词；返回副本时也要使用已校验的句级结果。
    for row, parsed in zip(result["utterances"], saved.utterances, strict=True):
        if parsed.words is None and row.get("words"):
            del row["words"]
    # 已有全部字词证据或没有语音时无需重新解释旧归档。
    if raw_response is None or all(row.words for row in saved.utterances):
        return result
    if (not isinstance(raw_response, dict) or type(raw_response.get("code")) is not int
            or raw_response["code"] != 200 or not isinstance(raw_response.get("data"), dict)):
        raise MediaResponseError("ASR 原始回执格式无效，未回填时间证据。")
    try:
        original = AsrTranscript.model_validate(raw_response["data"])
    except ValidationError:
        raise MediaResponseError("ASR 原始回执的转写格式无效，未回填时间证据。") from None
    signature = lambda rows: [(row.text, row.start_time, row.end_time) for row in rows]
    if (saved.request_id != original.request_id or saved.text != original.text
            or signature(saved.utterances) != signature(original.utterances)
            or (saved.duration_ms is not None and original.duration_ms is not None
                and saved.duration_ms != original.duration_ms)):
        raise MediaResponseError("ASR 原始回执与已保存转写不匹配，未回填时间证据。")
    original_rows = _dump_transcript(original)["utterances"]
    for index, (cached, raw) in enumerate(zip(saved.utterances, original.utterances)):
        if cached.words and raw.words and cached.words != raw.words:
            raise MediaResponseError("ASR 已保存的字词证据与原始回执不匹配，未回填。")
        if not cached.words and raw.words:
            result["utterances"][index]["words"] = deepcopy(original_rows[index]["words"])
    return result


class AsrService:
    """复用媒体 HTTP 传输和平台认证；恢复与计量由字幕业务模块负责。"""

    def __init__(self, http: MediaHttpClient, *, timeout: float = 180.0,
                 redactions: tuple[str, ...] = ()) -> None:
        self._http, self._timeout = http, timeout
        self._redactions = redactions

    async def aclose(self) -> None:
        """关闭服务拥有的连接池；外部注入的测试客户端仍由调用方管理。"""
        await self._http.aclose()

    async def transcribe_url(self, *, audio_url: str, audio_format: str = "wav") -> dict[str, Any]:
        """一次请求等待完整文本和分句；超时不会自动重新发送。"""
        target = urlsplit(audio_url)
        if (target.scheme not in {"http", "https"} or not target.hostname
                or target.username or target.password or target.fragment
                or any(ord(c) < 32 or ord(c) == 127 for c in audio_url)):
            raise ValueError("ASR 音轨必须使用可访问的 HTTP(S) 地址，不能包含凭据或片段。")
        fmt = audio_format.lower()
        if fmt not in _FORMATS:
            raise ValueError("ASR 音轨格式不受支持。")
        # 504/断连可能发生在上游已经受理之后，任何重试都必须由业务层明确决定。
        try:
            response = await self._http.post_json(
                ASR_PATH, {"url": audio_url, "format": fmt}, timeout=self._timeout,
                max_retries=0, expected_status=200,
            )
        except MediaApiError as exc:
            # 在客户端边界清洗异常并切断原始异常链，避免 LangSmith 先于业务层捕获密钥。
            message = str(exc)
            for value in (audio_url, *self._redactions):
                if value:
                    message = message.replace(value, "[已隐藏敏感信息]")
            message = re.sub(r"https?://[^\s\"'<>]+", "[已隐藏链接]", message)
            message = re.sub(r"(?i)(?:Basic|Bearer)\s+\S+", "[已隐藏凭据]", message)
            if isinstance(exc, MediaHTTPError):
                raise type(exc)(exc.status_code, message) from None
            if isinstance(exc, MediaBusinessError):
                raise MediaBusinessError(exc.code, message) from None
            raise type(exc)(message) from None
        try:
            transcript = AsrTranscript.model_validate(response.data)
        except ValidationError as exc:
            # Pydantic 默认错误可能包含上游全文；日志只保留字段位置与错误类型。
            fields = [".".join(map(str, e["loc"])) + ":" + e["type"]
                      for e in exc.errors(include_input=False, include_url=False)]
            raise MediaResponseError("ASR 返回格式无效：" + "; ".join(fields)) from None
        if not transcript.request_id.strip():
            raise MediaResponseError("ASR 返回空请求标识。")
        return {**_dump_transcript(transcript),
                "raw_response": response.model_dump(mode="json", exclude_unset=True)}


def build_asr_service(
    settings: Settings, *, async_http_client: httpx.AsyncClient | None = None,
) -> AsrService:
    """ASR 由同一平台后端转发，直接共用 LLM Gateway 的地址与 Basic 凭据。"""
    http = MediaHttpClient(
        base_url=settings.llm_gateway_base_url,
        credential=settings.llm_gateway_credential.get_secret_value(),
        timeout=settings.asr_api_timeout,
        max_retries=0,
        async_http_client=async_http_client,
    )
    credential = settings.llm_gateway_credential.get_secret_value()
    # 原始 appKey:appSecret 和现成 Base64 token 两种配置均应覆盖错误回显。
    secrets = (credential, build_authorization(credential).split(" ", 1)[1])
    if ":" in credential:
        secrets += tuple(credential.split(":", 1))
    return AsrService(http, timeout=settings.asr_api_timeout, redactions=secrets)
