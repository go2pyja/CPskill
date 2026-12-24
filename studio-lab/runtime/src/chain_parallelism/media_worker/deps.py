"""Image clients and concurrency limits belong to the invocation, not checkpoints."""

import asyncio
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class MediaWorkerDeps:
    image_service: Any
    semaphore: asyncio.Semaphore
