import asyncio
from dataclasses import dataclass
from typing import Any

from chain_parallelism.video_worker.schema import VideoGenerationOptions


@dataclass(frozen=True)
class VideoWorkerDeps:
    service: Any
    options: VideoGenerationOptions
    semaphore: asyncio.Semaphore
    video_host: str
