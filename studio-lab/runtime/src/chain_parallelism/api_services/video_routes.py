"""Video channel registry and canonical defaults; each call gets a fresh copy."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from chain_parallelism.api_services.schemas import WanVideoRequest

DEFAULT_VIDEO_PROVIDER = "veyra-pro"
VideoProvider = Literal["wan", "veyra-pro", "veyra-pro-direct"]


def allowed_segment_seconds(provider: str | None) -> tuple[int, ...]:
    """Durations supported by CP's production planner for one generated video."""
    return tuple(range(5, 16)) if provider == "veyra-pro-direct" else (5, 10, 15)


@dataclass(frozen=True)
class VideoPaths:
    create: str
    get: str = ""
    cancel: str = ""
    # 由通道声明能力，Worker 不再按通道名字猜测是否需要回调。
    uses_callback: bool = False
    # 新 DAG 位于同域名 /client-api 下，不能继承媒体基础地址的 /external-api。
    origin_relative: bool = False
    # 统一声明每镜参考图预算，供规划、绑定校验与请求适配共同使用。
    min_reference_images: int = 0
    max_reference_images: int = 5


class VideoRoutes:
    """Only documented endpoints: Veyra has no remote get/cancel route."""

    wan = VideoPaths(
        create="/ai/videos/wan/generations/async",
        get="/ai/videos/wan/generations/async/{taskId}",
        cancel="/ai/videos/wan/generations/async/{taskId}/cancel",
    )
    veyra_pro = VideoPaths(
        create="/ai/action/reference-video-pro",
        uses_callback=True,
        min_reference_images=1,
        max_reference_images=9,
    )
    veyra_pro_direct = VideoPaths(
        create="/client-api/ai/action/dag",
        uses_callback=True,
        origin_relative=True,
        max_reference_images=9,
    )


#: Default create body for each :class:`VideoRoutes` key.
VIDEO_DEFAULTS: dict[str, WanVideoRequest] = {
    "veyra-pro": WanVideoRequest(model="veyra-pro", ratio="16:9"),
    # 相同视频模型，不同入口；业务方只需更换 provider，无需重写视频参数。
    "veyra-pro-direct": WanVideoRequest(model="veyra-pro", ratio="16:9"),
    "wan": WanVideoRequest(
        prompt="",
        model="wan3.0-video",
        media=[],
        duration=5,
        resolution="1080P",
        ratio="adaptive",
        audio=True,
    ),
}


@dataclass
class VideoCall:
    key: str
    paths: VideoPaths
    params: WanVideoRequest
    # Internal callback receipt, not a video provider request parameter.
    callback_id: str = ""
    notify_url: str = field(default="", repr=False)
    dialog_language: str = "Chinese"


class VideoCatalog:
    """登记旧 Veyra、直通 DAG 和 Wan；保留原默认值及历史请求语义。"""

    @classmethod
    def keys(cls) -> tuple[str, ...]:
        return tuple(VIDEO_DEFAULTS)

    @classmethod
    def get(cls, key: str = DEFAULT_VIDEO_PROVIDER) -> VideoCall:
        name = key.strip()
        paths = getattr(VideoRoutes, name.replace("-", "_"), None)
        defaults = VIDEO_DEFAULTS.get(name)
        if not isinstance(paths, VideoPaths) or defaults is None:
            known = ", ".join(cls.keys()) or "(none)"
            raise KeyError(f"unknown video provider {key!r}; known: {known}")
        return VideoCall(key=name, paths=paths, params=defaults.model_copy(deep=True))


__all__ = [
    "DEFAULT_VIDEO_PROVIDER",
    "VIDEO_DEFAULTS",
    "VideoCall",
    "VideoCatalog",
    "VideoPaths",
    "VideoProvider",
    "VideoRoutes",
]
