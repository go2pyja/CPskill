"""Dependencies and validated options for the IFC Manager and media execution."""

import asyncio
from contextlib import asynccontextmanager
from math import gcd
from typing import Any, Literal

from langchain_core.language_models.chat_models import BaseChatModel
from pydantic import BaseModel, ConfigDict, Field, model_validator

from chain_parallelism.api_services.schemas import ByteImageModelOptions
from chain_parallelism.api_services.service import build_media_services, resolve_media_settings
from chain_parallelism.api_services.video_routes import allowed_segment_seconds
from chain_parallelism.config import Settings
from chain_parallelism.llm_gateway.factory import build_step_models
from chain_parallelism.llm_gateway.params import StepParamOverride, StepParams
from chain_parallelism.media_worker.deps import MediaWorkerDeps
from chain_parallelism.orchestration.context import TaskContext
from chain_parallelism.video_concat.client import LEGACY_EPISODE_MAX_DURATION_MS, MAX_CLIPS, ConcatRunner
from chain_parallelism.video_concat.context import ConcatContext, build_concat_context
from chain_parallelism.video_worker.contracts import VideoPlanOptions
from chain_parallelism.video_worker.deps import VideoWorkerDeps
from chain_parallelism.video_worker.schema import VideoGenerationOptions
from chain_parallelism.web_search.context import web_search_context

STOP_ORDER = (
    "producer",
    "outline",
    "bible",
    "story",
    "segment_plan",
    "storyboard",
    "image_prompts",
    "media_worker",
    "plot",
    "video_worker",
    "video_concat",
)
IMAGE_STAGES = {"media_worker", "plot", "video_worker", "video_concat"}
PLOT_STAGES = set(STOP_ORDER[4:])
VIDEO_STAGES = {"video_worker", "video_concat"}
DEFAULT_MANAGER_MAX_TURNS = 648


class TurnBudgetExtension(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(min_length=1)
    manager_max_turns: int = Field(ge=1, le=DEFAULT_MANAGER_MAX_TURNS, strict=True)


class ProductionOptions(ByteImageModelOptions):
    model_config = ConfigDict(extra="forbid")
    engine: Literal["ifc"] = "ifc"
    # 新控制台显式启用逐步审阅；既有调用保持一次性自动制作语义。
    interaction_mode: Literal["auto", "review"] = "auto"
    # 控制台在新建单集任务时显式固定流程；缺少版本的历史请求仍使用原审阅路径。
    review_workflow: Literal["episode_v1", "episode_v2"] | None = None
    # 仅指定本章第一轮的交付物，后续沿用同一线程、任务和产物。
    initial_goal: Literal["episode", "character_image"] = "episode"
    manager: StepParamOverride = Field(default_factory=StepParamOverride)
    manager_max_turns: int = Field(default=DEFAULT_MANAGER_MAX_TURNS, ge=1, le=DEFAULT_MANAGER_MAX_TURNS, strict=True)
    # 明确的逐任务授权：关闭时工具清单不包含联网搜索，也不建立 MCP 连接。
    enable_web_search: bool = Field(default=False, strict=True)
    stop_after: Literal[
        "producer",
        "outline",
        "bible",
        "media_worker",
        "story",
        "segment_plan",
        "storyboard",
        "image_prompts",
        "plot",
        "video_worker",
        "video_concat",
    ] = "producer"
    total_duration_seconds: int | None = Field(default=None, ge=1, strict=True)
    generated_segment_duration_seconds: int | None = Field(default=None, strict=True, ge=5, le=15)
    max_generated_clip_duration_seconds: Literal[15] = 15
    aspect_ratio: str | None = Field(default=None, pattern=r"^[1-9][0-9]*:[1-9][0-9]*$")
    audio_enabled: bool = True
    dialogue_enabled: bool = True
    music_enabled: bool | None = None
    sound_effects_enabled: bool | None = None
    subtitles_enabled: bool = True
    # 新请求采用后期字幕；restore_request 会为缺少字段的历史请求补回 model。
    subtitle_mode: Literal["asr", "model"] = "asr"
    # 新字幕使用独立校对 Agent；旧任务恢复时显式保留 verbatim，避免新增付费调用。
    subtitle_review: Literal["llm", "verbatim"] = "llm"
    srt_worker: StepParamOverride = Field(default_factory=StepParamOverride)
    subtitle_instructions: str = Field(default="", max_length=12000)
    creative_notes: str = ""
    video: VideoPlanOptions = Field(default_factory=VideoPlanOptions)
    video_generation: VideoGenerationOptions = Field(default_factory=VideoGenerationOptions)
    image_concurrency: int = Field(default=3, ge=1, le=10)
    max_input_chars: int = Field(default=160_000, ge=1000, le=1_000_000)

    @model_validator(mode="before")
    @classmethod
    def media_defaults(cls, value):
        if not isinstance(value, dict):
            return value
        # Freeze the subtitle preference on creation; ASR and the editor run at final delivery.
        video = value.get("video") or {}
        video_audio = video.get("audio") if isinstance(video, dict) else getattr(video, "audio", None)
        audio = value.get("audio_enabled", True) if video_audio is None else video_audio
        value = {"subtitles_enabled": audio, **value}
        if value.get("review_workflow") == "episode_v2" and isinstance(video, dict) and "provider" not in video:
            return {**value, "video": {**video, "provider": "veyra-pro-direct"}}
        return value

    @model_validator(mode="after")
    def validate_video_channel(self):
        """校验停止点对应的时长、合成容量和视频通道约束。

        字段类型校验完成后执行；不兼容的模型、画幅或音频设置会抛出
        ValueError。校验通过时返回当前配置，不自动调整用户指定的时长。"""
        if self.review_workflow and self.interaction_mode != "review":
            raise ValueError("单集审阅流程需要 interaction_mode=review")
        if self.initial_goal == "character_image" and self.review_workflow != "episode_v1":
            raise ValueError("先出角色图需要使用单集审阅流程")
        fixed, total = self.generated_segment_duration_seconds, self.total_duration_seconds
        if self.review_workflow == "episode_v2" and self.video.provider != "veyra-pro-direct":
            raise ValueError("新版单集视频使用 veyra-pro-direct，请选择 VP 直连通道。")
        if self.review_workflow == "episode_v2" and self.stop_after == "video_concat" and not self.video_generation.archive_to_s3:
            raise ValueError("新版单集合成需要本任务已归档的源片，请开启分段视频归档。")
        if self.review_workflow == "episode_v2" and total is not None and total * 1000 > LEGACY_EPISODE_MAX_DURATION_MS:
            # These stored requests admitted arbitrary lengths (including 368s). Check feasibility at director handoff.
            total = None
        audio = self.video.audio if self.video.audio is not None else self.audio_enabled
        if self.subtitles_enabled and self.subtitle_mode == "asr" and not audio:
            raise ValueError("实际语音字幕需要视频音轨，请开启音频或关闭字幕。")
        durations = allowed_segment_seconds(self.video.provider)
        if fixed is not None and fixed not in durations:
            raise ValueError(f"{self.video.provider} 固定生成段长只支持 5、10、15 秒。")
        unit = fixed or gcd(*durations)
        if total is not None and total % unit:
            raise ValueError(
                f"总时长 {total} 秒必须是 {unit} 秒的整数倍；不会自动取整。"
            )
        if total is not None and total < durations[0]:
            raise ValueError("总时长至少需要容纳一个 5 秒生成段。")
        if self.stop_after == "video_concat" and total is not None and total > MAX_CLIPS * (fixed or 15):
            raise ValueError(f"当前成片合成最多支持 {MAX_CLIPS} 个生成段，请缩短本章或先停止在分段视频。")
        if self.video.provider in {"veyra-pro", "veyra-pro-direct"} and self.stop_after in PLOT_STAGES:
            if self.video.model not in {None, "veyra-pro", self.video.provider}:
                raise ValueError(
                    f"{self.video.provider} 通道不能使用 Wan model；请修改 production.video.provider。"
                )
            if (self.video.ratio or self.aspect_ratio or "16:9") not in {
                "3:4",
                "4:3",
                "1:1",
                "9:16",
                "16:9",
            }:
                raise ValueError(f"{self.video.provider} 不支持该宽高比；支持 3:4 / 4:3 / 1:1 / 9:16 / 16:9。")
            if self.video.audio is False or (self.video.audio is None and not self.audio_enabled):
                raise ValueError(f"{self.video.provider} 暂无静音请求开关；需要 audio=false 时请选择 wan。")
        return self

    def for_chapter_phase(self, phase: str | None) -> "ProductionOptions":
        """角色图交付前只装配图片能力；整章原始停止点仍保存在冻结请求中。"""
        if self.initial_goal == "character_image" and phase in {None, "character_image_plan", "character_image"}:
            return self.model_copy(update={"stop_after": "media_worker"})
        return self

    @property
    def needs_images(self) -> bool:
        # 新版在导演分镜之前就要交付实际平面图。
        return self.stop_after in IMAGE_STAGES or (
            self.review_workflow == "episode_v2" and self.stop_after in PLOT_STAGES
        )


class ProductionDeps(TaskContext):
    stage_models: dict[str, Any] = Field(default_factory=dict)
    stage_params: dict[str, StepParams] = Field(default_factory=dict)
    media_worker: MediaWorkerDeps | None = None
    video_worker: VideoWorkerDeps | None = None
    video_concat: ConcatContext | None = None
    asr_service: Any = None
    srt_worker: Any = None


def production_params(options: ProductionOptions, settings: Settings) -> dict[str, StepParams]:
    """合并服务端默认参数与本次 Manager 覆盖项。

    返回仅包含 manager 的参数字典，供模型装配和执行指纹计算共同使用；
    不修改 Settings 或请求配置，也不创建模型连接。"""
    base = StepParams(
        model=settings.producer_model,
        temperature=0.6,
        top_p=settings.producer_top_p,
        max_completion_tokens=settings.producer_max_tokens,
        reasoning_effort=settings.producer_reasoning_effort,
        protocol=settings.llm_gateway_protocol,
    )
    return {"manager": options.manager.applied_to(base)}


def srt_worker_params(options: ProductionOptions, settings: Settings) -> StepParams:
    """默认沿用用户选择的模型通道，字幕参数和消息始终独立于创作 Manager。"""
    manager = production_params(options, settings)["manager"]
    base = manager.model_copy(update={"temperature": 0.2})
    return options.srt_worker.applied_to(base)


def validate_manager_model(model: Any) -> None:
    """检查注入模型是否真正实现原生工具绑定。

    仅提供 BaseChatModel 默认占位方法的模型不能运行 Manager；发现该情况
    时抛出 ValueError。此处只检查能力，不调用模型或按供应商名称筛选。"""
    binding = getattr(model, "bind_tools", None)
    inherited_stub = getattr(type(model), "bind_tools", None) is BaseChatModel.bind_tools
    if not callable(binding) or inherited_stub:
        raise ValueError(
            "IFC manager requires a model that implements native tool calling. "
            "For the built-in LLM gateway, set production.manager.protocol='responses'; "
            "injected models may use any protocol with native bind_tools support."
        )


def validate_media_config(options: ProductionOptions, settings: Settings) -> None:
    """检查目标停止点所需的媒体凭证与视频回调配置。

    先解析媒体网关的配置回退，再按图片、视频阶段检查必要条件；缺失配置
    时提前报错，不提交生图、视频或合成请求。"""
    settings = resolve_media_settings(settings)
    from chain_parallelism.api_services.video_routes import VideoCatalog

    if options.stop_after in VIDEO_STAGES and VideoCatalog.get(options.video.provider).paths.uses_callback:
        from chain_parallelism.api_services.video_callbacks import VideoCallbackInbox

        VideoCallbackInbox(
            None, base_url=settings.video_callback_base_url, video_host=settings.video_host
        ).check_config()
    if options.needs_images and not (
        settings.media_api_base_url and settings.media_api_credential.get_secret_value().strip()
    ):
        text_stop = "story" if options.review_workflow == "episode_v2" else "storyboard"
        raise ValueError(f"缺少生图配置：设置 MEDIA_API_* 或同平台 LLM_GATEWAY_*；也可先停止在 {text_stop}。")


@asynccontextmanager
async def production_context(
    producer: TaskContext,
    options: ProductionOptions,
    settings: Settings,
    *,
    models: Any = None,
    image_service: Any = None,
    video_service: Any = None,
    concat_client: ConcatRunner | None = None,
    asr_service: Any = None,
    checkpoint: tuple[Any, str] | None = None,
    dialog_manager: StepParamOverride | None = None,
):
    """为一次执行或恢复装配搜索、Manager 和媒体依赖。

    producer 应已包含本次任务的记录与 reporter。按请求开关取得搜索服务，
    再产出 ProductionDeps 供图调用；退出上下文时释放本次创建的连接，
    不修改调用方传入的任务上下文。"""
    if options.initial_goal == "character_image":
        phase = None
        if checkpoint is not None:
            graph, thread_id = checkpoint
            snapshot = await graph.aget_state({"configurable": {"thread_id": thread_id}})
            phase = (snapshot.values.get("dialog") or {}).get("phase")
        options = options.for_chapter_phase(phase)
    async with web_search_context(
        options.enable_web_search, settings, service=producer.web_search,
    ) as search:
        scoped = producer if search is producer.web_search else producer.model_copy(
            update={"web_search": search}
        )
        async with _production_context(
            scoped, options, settings, models=models, image_service=image_service,
            video_service=video_service, concat_client=concat_client,
            asr_service=asr_service, dialog_manager=dialog_manager,
        ) as deps:
            yield deps


@asynccontextmanager
async def _production_context(
    producer: TaskContext,
    options: ProductionOptions,
    settings: Settings,
    *,
    models: Any = None,
    image_service: Any = None,
    video_service: Any = None,
    concat_client: ConcatRunner | None = None,
    asr_service: Any = None,
    dialog_manager: StepParamOverride | None = None,
):
    """按停止点创建执行依赖，并管理内部媒体客户端的生命周期。

    注入 models 时必须提供支持工具调用的 manager；需要媒体服务且未注入
    客户端时，从配置构建客户端并创建并发信号量。产出 ProductionDeps，
    不执行创作或媒体任务；退出时关闭本函数创建的媒体服务。"""
    if (options.stop_after == "video_concat" and options.review_workflow != "episode_v2"
            and options.total_duration_seconds is not None
            and options.total_duration_seconds > settings.concat_max_clips * (options.generated_segment_duration_seconds or 15)):
        raise ValueError(f"本机合成配置最多支持 {settings.concat_max_clips} 个生成段，请调整章节时长或停止点。")
    params = production_params(options, settings)
    steps = {"manager": params["manager"]}
    if dialog_manager is not None:
        dialog_params = dialog_manager.applied_to(params["manager"])
        if dialog_params != params["manager"]:
            params["dialog_manager"] = steps["dialog_manager"] = dialog_params
    needs_srt_worker = (options.stop_after == "video_concat" and options.subtitles_enabled
                        and options.subtitle_mode == "asr" and options.subtitle_review == "llm")
    if needs_srt_worker:
        steps["srt_worker"] = srt_worker_params(options, settings)
    if models is None:
        chats = build_step_models(steps, settings=settings) if steps else {}
    else:
        missing = set(steps) - set(models)
        if missing:
            raise ValueError(f"missing injected production models: {sorted(missing)}")
        chats = {name: models[name] for name in steps}
    validate_manager_model(chats["manager"])
    services, media, video, owned_asr = None, None, None, None
    try:
        if options.stop_after == "video_concat" and options.subtitles_enabled and options.subtitle_mode == "asr":
            # 在生成任何付费媒体之前检查识别配置；仅持有客户端，不预先调用识别。
            if asr_service is None:
                from chain_parallelism.api_services.asr import build_asr_service

                owned_asr = asr_service = build_asr_service(settings)
            if concat_client is None and not settings.concat_lambda_arn:
                raise ValueError("后期字幕需要配置 CONCAT_LAMBDA_ARN。")
        if options.needs_images:
            if image_service is None:
                validate_media_config(options, settings)
                services = build_media_services(
                    resolve_media_settings(settings), store=producer.reporter.store,
                    include_video=options.stop_after in VIDEO_STAGES,
                )
                image_service = services.image
            media = MediaWorkerDeps(
                image_service,
                asyncio.Semaphore(options.image_concurrency),
            )
        if options.stop_after in VIDEO_STAGES:
            if video_service is None:
                if services is None:
                    services = build_media_services(
                        resolve_media_settings(settings), store=producer.reporter.store
                    )
                video_service = services.video
            video = VideoWorkerDeps(
                video_service,
                options.video_generation,
                asyncio.Semaphore(options.video_generation.concurrency),
                video_host=settings.video_host,
            )
        fields = {name: getattr(producer, name) for name in TaskContext.model_fields}
        yield ProductionDeps(
            **fields,
            stage_models=chats,
            stage_params=params,
            media_worker=media,
            video_worker=video,
            asr_service=asr_service,
            srt_worker=_srt_worker_deps(chats, steps, producer.reporter) if needs_srt_worker else None,
            video_concat=build_concat_context(
                producer.task_id,
                settings=settings,
                report_profile=producer.report_profile,
                reporter=producer.reporter,
                store=producer.reporter.store,
                client=concat_client,
            )
            if options.stop_after == "video_concat"
            else None,
        )
    finally:
        try:
            if services is not None:
                await services.aclose()
        finally:
            if owned_asr is not None:
                await owned_asr.aclose()


def _srt_worker_deps(models, params, reporter):
    """只注入字幕所需模型与审计器，不传 TaskContext、创作历史或媒体工具。"""
    from chain_parallelism.srt_worker import SrtWorkerDeps

    return SrtWorkerDeps(model=models["srt_worker"], params=params["srt_worker"], reporter=reporter)
