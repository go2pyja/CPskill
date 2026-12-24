"""Video facade: Wan remote polling / Veyra durable callback strategy."""

from __future__ import annotations

from urllib.parse import quote, urlsplit

from pydantic import ValidationError

from chain_parallelism.api_services.errors import MediaResponseError
from chain_parallelism.api_services.http import MediaHttpClient
from chain_parallelism.api_services.schemas import WanTaskResult
from chain_parallelism.api_services.video_routes import VideoCall, VideoCatalog, allowed_segment_seconds


def format_task_path(template: str, task_id: str) -> str:
    tid = task_id.strip()
    if not tid:
        raise ValueError("task_id must not be empty")
    encoded = quote(tid, safe="")
    if "{taskId}" in template:
        return template.replace("{taskId}", encoded)
    raise ValueError(f"path template has no {{taskId}} placeholder: {template}")


class WanStrategy:
    """Three Wan endpoints. Polling and cancellation policy stay in graph nodes."""

    def __init__(self, http: MediaHttpClient, *, timeout: float) -> None:
        self._http = http
        self._timeout = timeout

    def spec(self, key: str) -> VideoCall:
        return VideoCatalog.get(key)

    async def create(self, call: VideoCall) -> str:
        call.params.validate_routing(call.key)
        for index, media in enumerate(call.params.media):
            uri = urlsplit(media.url)
            if (
                uri.scheme not in {"http", "https"}
                or not uri.hostname
                or uri.username
                or uri.password
                or uri.fragment
            ):
                raise ValueError(
                    f"media[{index}].url must use HTTP/HTTPS; resolve S3 references before submitting"
                )
        envelope = await self._http.post_json(
            call.paths.create,
            call.params.to_payload(),
            timeout=self._timeout,
            # The gateway exposes no idempotency key. A timed-out POST may
            # already have created a paid job; never silently submit it twice.
            max_retries=0,
        )
        if not isinstance(envelope.data, str) or not envelope.data.strip():
            raise MediaResponseError("wan create data must be a non-empty task id string")
        return envelope.data.strip()

    async def get(self, call: VideoCall, task_id: str) -> WanTaskResult:
        path = format_task_path(call.paths.get, task_id)
        envelope = await self._http.get_json(path, timeout=self._timeout)
        try:
            return WanTaskResult.model_validate(envelope.data or {})
        except ValidationError as exc:
            raise MediaResponseError(f"wan task payload is invalid: {exc}") from exc

    async def cancel(self, call: VideoCall, task_id: str) -> bool:
        path = format_task_path(call.paths.cancel, task_id)
        envelope = await self._http.get_json(path, timeout=self._timeout)
        if not isinstance(envelope.data, bool):
            raise MediaResponseError("wan cancel data must be a boolean")
        return envelope.data


__all__ = ["VideoService", "format_task_path"]


def _validate_veyra_options(call: VideoCall) -> None:
    """两个 Veyra 入口共用制作约束；通道名字不是远端的 model 参数。"""
    p = call.params
    p.validate_routing(call.key)
    if p.model not in {"veyra-pro", call.key}:
        raise ValueError(f"{call.key} channel requires model=veyra-pro; select wan for Wan models")
    if not p.prompt.strip():
        raise ValueError("prompt must not be empty")
    if p.duration not in allowed_segment_seconds(call.key):
        allowed = "an integer from 5 to 15" if call.key == "veyra-pro-direct" else "5, 10 or 15"
        raise ValueError(f"{call.key} duration must be {allowed} seconds")
    if p.ratio not in {"3:4", "4:3", "1:1", "9:16", "16:9"}:
        raise ValueError(f"{call.key} ratio must be 3:4, 4:3, 1:1, 9:16 or 16:9")
    if not p.audio:
        raise ValueError(
            f"{call.key} has no audio=false switch; use wan for guaranteed silent requests"
        )


def _validate_media_urls(urls: list[str], provider: str) -> None:
    """实际提交前只接受 HTTP(S)；S3 签名转换仍由现有 Worker 负责。"""
    for url in urls:
        u = urlsplit(url)
        if (
            u.scheme not in {"http", "https"}
            or not u.hostname
            or u.username
            or u.password
            or u.fragment
        ):
            raise ValueError(f"{provider} media must use HTTP/HTTPS; resolve S3 before submitting")


def veyra_payload(call: VideoCall, *, check_urls: bool = True) -> dict:
    """旧入口的请求映射保持不变，包括参考图/首尾帧模式和提示词扩展开关。"""
    _validate_veyra_options(call)
    p = call.params
    minimum, maximum = call.paths.min_reference_images, call.paths.max_reference_images
    if not minimum <= len(p.media) <= maximum:
        raise ValueError(f"veyra-pro needs {minimum}–{maximum} reference images per shot")
    if all(m.type == "reference_image" for m in p.media):
        kind, images = 3, [m.url for m in p.media]
    elif len(p.media) == 2 and {m.type for m in p.media} == {"first_frame", "last_frame"}:
        kind = 2
        images = [
            next(m.url for m in p.media if m.type == t) for t in ("first_frame", "last_frame")
        ]
    else:
        raise ValueError(
            "veyra-pro supports reference_image or a first_frame + last_frame pair here"
        )
    if check_urls:
        _validate_media_urls(images, call.key)
    return {
        "userIdea": p.prompt.strip(),
        "totalDuration": p.duration,
        "dialogLanguage": call.dialog_language,
        "contentFilter": True,
        "images": images,
        "screenRatio": p.ratio,
        "targetShorterLength": int(p.resolution.removesuffix("P")),
        "type": kind,
        "promptExpansion": False,
        "autoBgMusic": False,
    }


def dag_payload(call: VideoCall, *, check_urls: bool = True) -> dict:
    """直通 DAG 的请求适配，不额外调用 LLM，也不改写最终视频提示词。

    工具层支持接口文档的 9 图/2 视频/3 音频；图片上限与主流程共用通道能力。
    首尾帧不能当普通参考图发送，否则会静默丢失位置语义。fps 暂沿用远端默认。
    """
    _validate_veyra_options(call)
    p = call.params
    params = {
        "prompts": p.prompt.strip(),
        "duration": p.duration,
        "targetShorterLength": int(p.resolution.removesuffix("P")),
        "ar": p.ratio,
        "lastCensoringLevel": 0,  # Existing DAG workflow input, independent of server routing.
    }
    slots = {
        "reference_image": ("refImg", call.paths.max_reference_images),
        "reference_video": ("refVideo", 2),
        "reference_audio": ("refAudio", 3),
    }
    counts: dict[str, int] = {}
    for media in p.media:
        if media.type not in slots:
            raise ValueError(f"{call.key} does not support first_frame/last_frame semantics")
        prefix, limit = slots[media.type]
        counts[prefix] = counts.get(prefix, 0) + 1
        if counts[prefix] > limit:
            raise ValueError(f"{call.key} {media.type} accepts at most {limit} items")
        params[f"{prefix}{counts[prefix]}"] = media.url
    if check_urls:
        _validate_media_urls([m.url for m in p.media], call.key)
    # notifyUrl 由共用提交策略放在最外层，不进入 params，也不持久化令牌。
    if p.censoring_level is not None:
        params["censoringLevel"] = p.censoring_level
    return {"apiValue": "pro_ref_special", "params": params}


def callback_payload(call: VideoCall, *, check_urls: bool = True) -> dict:
    """编译时预校验与实际提交共用同一个转换入口，避免两处规则漂移。"""
    builders = {"veyra-pro": veyra_payload, "veyra-pro-direct": dag_payload}
    return builders[call.key](call, check_urls=check_urls)


class VeyraStrategy:
    """两个 Veyra 通道共享提交、回调读取和恢复；仅请求映射与路径不同。"""

    def __init__(self, http, *, timeout, inbox,
                 direct_create_path="/client-api/ai/action/dag",
                 direct_api_value="pro_ref_special"):
        self.http, self.timeout, self.inbox = http, timeout, inbox
        self.direct_create_path = direct_create_path
        self.direct_api_value = direct_api_value

    def _payload(self, call):
        payload = callback_payload(call)
        if call.key == "veyra-pro-direct":
            payload["apiValue"] = self.direct_api_value
        return payload

    async def prepare(self, call):
        self._payload(call)
        if self.inbox is None:
            raise ValueError(f"{call.key} callback inbox is not configured")
        await self.inbox.prepare(call)

    async def create(self, call):
        await self.prepare(call)
        payload = self._payload(call)
        payload["notifyUrl"] = call.notify_url
        path = self.direct_create_path if call.key == "veyra-pro-direct" else call.paths.create
        try:
            response = await self.http.post_json(
                path,
                payload,
                timeout=self.timeout,
                max_retries=0,
                origin_relative=call.paths.origin_relative,
            )
        except Exception as exc:
            # Some gateways echo a rejected body. Do not leak the bearer URL.
            message = (
                str(exc)
                .replace(call.notify_url, "[callback URL redacted]")
                .replace(call.notify_url.rsplit("/", 1)[-1], "[callback token redacted]")
            )
            import re

            message = re.sub(r"(https?://[^\s?\"'<>]+)\?[^\s\"'<>]+", r"\1?[redacted]", message)
            from chain_parallelism.api_services.errors import MediaBusinessError, MediaHTTPError

            if isinstance(exc, MediaBusinessError):
                raise type(exc)(exc.code, message) from None
            if isinstance(exc, MediaHTTPError):
                raise type(exc)(exc.status_code, message) from None
            from chain_parallelism.api_services.errors import MediaApiError

            if isinstance(exc, MediaApiError):
                raise type(exc)(message) from None
            raise MediaResponseError(message) from None
        data = response.data
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("bid"), str)
            or not data["bid"].strip()
        ):
            raise MediaResponseError(
                f"{call.key} create data.bid must be a non-empty task id string"
            )
        bid = data["bid"].strip()
        await self.inbox.submitted(call, bid)
        return bid

    async def recover(self, call):
        result, submission = await self.inbox.read(call)
        return (submission or result or {}).get("bid", "")

    async def get(self, call, task_id):
        from chain_parallelism.api_services.video_callback_core import callback_status, video_url

        result, _ = await self.inbox.read(call, task_id)
        if result is None:
            return WanTaskResult(task_id=task_id, task_status="RUNNING")
        # 状态码优先于媒体字段；失败回调即使附带旧 URL，也不能被视为成功。
        try:
            status = callback_status(result)
        except ValueError as exc:
            raise MediaResponseError(str(exc)) from exc
        if status in {0, 1}:
            return WanTaskResult(
                task_id=task_id,
                task_status="PENDING" if status == 0 else "RUNNING",
                code=str(status),
            )
        reason = result.get("reason")
        if status in {3, 4}:
            return WanTaskResult(
                task_id=task_id,
                task_status="FAILED" if status == 3 else "CANCELED",
                code=str(status),
                message=str(reason or ""),
            )
        videos = (result.get("result") or {}).get("videos") or []
        if reason or not videos:
            return WanTaskResult(
                task_id=task_id,
                task_status="FAILED",
                code=str(result.get("status", "")),
                message=str(reason or "terminal callback contains no video"),
            )
        try:
            url = video_url(videos[0]["filePath"], self.inbox.video_host)
        except (KeyError, TypeError, ValueError) as exc:
            raise MediaResponseError(f"invalid video callback result: {exc}") from exc
        return WanTaskResult(
            task_id=task_id,
            task_status="SUCCEEDED",
            video_url=url,
            code=str(result.get("status", "")),
        )

    async def cancel(self, call, task_id):
        raise NotImplementedError(
            f"{call.key} has no documented cancel endpoint; the remote job is not cancelled"
        )


class VideoService:
    """One facade, two strategies; create -> ID, get -> the same video result.

    The worker owns bounded waiting, journaling and resumption. Veyra's get
    reads our durable callback inbox, never a made-up provider polling route.
    """

    def __init__(self, http: MediaHttpClient, *, timeout: float, inbox=None,
                 direct_create_path="/client-api/ai/action/dag",
                 direct_api_value="pro_ref_special"):
        callback_strategy = VeyraStrategy(
            http, timeout=timeout, inbox=inbox, direct_create_path=direct_create_path,
            direct_api_value=direct_api_value,
        )
        self._strategies = {
            "wan": WanStrategy(http, timeout=timeout),
            "veyra-pro": callback_strategy,
            "veyra-pro-direct": callback_strategy,
        }

    def spec(self, key="veyra-pro"):
        return VideoCatalog.get(key)

    async def prepare(self, call):
        if call.paths.uses_callback:
            await self._strategies[call.key].prepare(call)

    async def recover(self, call):
        return await self._strategies[call.key].recover(call) if call.paths.uses_callback else ""

    async def create(self, call):
        return await self._strategies[call.key].create(call)

    async def get(self, call, task_id):
        return await self._strategies[call.key].get(call, task_id)

    async def cancel(self, call, task_id):
        return await self._strategies[call.key].cancel(call, task_id)
