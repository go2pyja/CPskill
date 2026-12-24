"""限制本轮恢复能新建的付费视频任务，不干预已有任务的查询和归档。"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from chain_parallelism.execution import UnitFailed

_allowed = ContextVar[dict[str, tuple[str, int]] | None]("video_submissions", default=None)


class VideoSubmissionBlocked(UnitFailed):
    """当前请求不在本轮确认范围内，不能作为供应商提交结果保存。"""


@contextmanager
def limit_video_submissions(allowed: dict[str, tuple[str, int]]) -> Iterator[None]:
    """子任务继承本次确认的快照。空表只允许恢复，未设置时沿用正常制作流程。"""
    token = _allowed.set(allowed.copy())
    try:
        yield
    finally:
        _allowed.reset(token)


def video_recovery_active() -> bool:
    """空授权也表示正在恢复，此时只允许查询原单或恢复归档。"""
    return _allowed.get() is not None


def require_video_submission(job_key: str, request_digest: str, attempt: int) -> None:
    """按包含用户目录和制作版本的原始作业键，核对本次请求及尝试编号。"""
    allowed = _allowed.get()
    if allowed is not None and allowed.get(job_key) != (request_digest, attempt):
        raise VideoSubmissionBlocked("本次未确认该版本的视频生成请求或重试次数，已停止提交，请重新核对。")
