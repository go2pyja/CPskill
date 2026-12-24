"""按单次数据库写入统计耗时，不记录 SQL、业务正文或异常详情。"""

import asyncio
import json
from contextlib import asynccontextmanager, contextmanager, suppress
from contextvars import ContextVar
from time import perf_counter


class _WriteTiming:
    def __init__(self):
        self.started = self.step_started = perf_counter()
        self.active = "prepare"
        self.failed_step: str | None = None
        self.steps_ms: dict[str, float] = {}
        self.identifiers: dict[str, str] = {}

    def identify(self, record) -> None:
        """只取定位所需的三个字段，回放时使用实际复用的阶段记录 ID。"""
        self.identifiers = {
            "task_id": str(record["task_id"]), "stage": str(record.get("stage", "")),
            "stage_record_id": str(record.get("id", "")),
        }

    def step(self, name: str) -> None:
        """结束上一段计时，开始下一段。"""
        now = perf_counter()
        self.steps_ms[self.active] = round((now - self.step_started) * 1000, 2)
        self.step_started, self.active = now, name

    def emit(self, operation: str, attempt: int, timeout: float, error: BaseException | None) -> None:
        elapsed = (perf_counter() - self.started) * 1000
        # 阶段事务每次都记录。其他写入仅记录慢请求、失败和重试，避免检查点日志刷屏。
        if not self.identifiers and error is None and attempt == 1 and elapsed < 1000:
            return
        if isinstance(error, TimeoutError):
            status = "timeout"
        elif isinstance(error, asyncio.CancelledError):
            status = "cancelled"
        else:
            status = "error" if error is not None else "ok"
        if error is not None and not self.failed_step:
            self.failed_step = self.active if self.identifiers else "write"
        if self.identifiers:
            self.step("done")
        payload = {
            "event": "db_write", "operation": operation, "attempt": attempt,
            "timeout_seconds": timeout, "status": status, "elapsed_ms": round(elapsed, 2),
            "steps_ms": self.steps_ms, "failed_step": self.failed_step,
            "error_type": type(error).__name__ if error is not None else None,
            **self.identifiers,
        }
        print(json.dumps(payload, ensure_ascii=False), flush=True)


# wait_for 会创建子任务。每次尝试独立绑定计时对象，并发节点之间不共享状态。
_current: ContextVar[_WriteTiming | None] = ContextVar("db_write_timing", default=None)


@contextmanager
def database_write_timing(operation: str, attempt: int, timeout: float):
    """在 wait_for 外记录最终结果，区分超时与事务内部收到的取消信号。"""
    timing = _WriteTiming()
    token = _current.set(timing)
    error = None
    try:
        yield
    except BaseException as exc:
        error = exc
        raise
    finally:
        _current.reset(token)
        # 日志通道异常不能使已经提交的写入重试，也不能覆盖原异常。
        with suppress(Exception):
            timing.emit(operation, attempt, timeout, error)


@asynccontextmanager
async def stage_transaction(engine, record):
    """保持 engine.begin 原有的提交和回滚语义，单独计量进入和退出事务的耗时。"""
    timing = _current.get() or _WriteTiming()
    timing.identify(record)
    timing.step("connect")
    async with engine.begin() as conn:
        try:
            yield conn, timing
        except BaseException:
            # 退出事务可能还要等待回滚。保留最先出错的步骤，避免误报为回滚超时。
            timing.failed_step = timing.active
            timing.step("rollback")
            raise
        else:
            timing.step("commit")
