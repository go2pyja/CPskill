"""独立字幕校对入口；宿主负责证据准备、版本保存和最终视频烧录。"""

from chain_parallelism.srt_worker.agent import prompt_digest, review_subtitles, worker_contract
from chain_parallelism.srt_worker.deps import SrtWorkerDeps

__all__ = ["SrtWorkerDeps", "prompt_digest", "review_subtitles", "worker_contract"]
