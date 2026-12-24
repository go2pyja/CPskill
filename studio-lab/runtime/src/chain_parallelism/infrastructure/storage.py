"""关键存储的有限重试；不暂存产物，不触发业务节点或后台补写。"""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from typing import TypeVar

from chain_parallelism.infrastructure.db_timing import database_write_timing

T = TypeVar("T")
DATABASE_WRITE_TIMEOUT_SECONDS = 30.0
DATABASE_READ_TIMEOUT_SECONDS = 5.0
OTHER_WRITE_TIMEOUT_SECONDS = 5.0


class StorageError(RuntimeError):
    """关键存储未确认成功；调用方必须停止当前步骤。"""

    def __init__(self, backend: str, operation: str):
        """保留安全的错误类别，原始异常通过 cause 留给服务端排查。

        :param backend: 存储类型，如 postgres 或 s3。
        :param operation: 不含凭据和原文的操作名称。
        """
        self.backend, self.operation = backend, operation
        super().__init__(f"{backend} 存储失败（{operation}）；当前步骤已停止，请恢复存储后主动重试。")


def _database_error(exc):
    """识别可选数据库依赖的异常，不让普通业务错误进入存储重试。

    :param exc: 本次操作的异常。
    """
    types = []
    try:
        from sqlalchemy.exc import SQLAlchemyError
        types.append(SQLAlchemyError)
    except ImportError:
        pass
    try:
        import psycopg
        types.append(psycopg.Error)
    except ImportError:
        pass
    return isinstance(exc, tuple(types))


def _transient(exc):
    """仅重试连接、超时及事务暂时冲突，认证和 SQL 错误立即失败。

    :param exc: 原始存储异常。
    """
    if isinstance(exc, (ConnectionError, TimeoutError, asyncio.TimeoutError, OSError)):
        return True
    original = getattr(exc, "orig", exc)
    code = getattr(original, "sqlstate", None)
    if code:
        return code[:2] in {"08", "40", "53"} or code in {"57P01", "57P02", "57P03", "55P03"}
    return type(exc).__name__ in {"OperationalError", "InterfaceError", "TimeoutError"}


async def storage_write(
    operation: Callable[[], Awaitable[T]], *, backend: str, name: str,
    attempts: int = 3, timeout: float | None = None,
) -> T:
    """限时重试一个幂等存储操作；每次数据库调用须自行开启新事务。

    :param operation: 只执行存储的异步工厂，不得包含模型或媒体生成请求。
    :param backend: 存储类别。
    :param name: 操作名称。
    :param attempts: 包含首次调用的总次数。
    :param timeout: 单次超时秒数。数据库写入默认 30 秒，其他存储仍为 5 秒。
    """
    database_write = backend == "postgres"
    if timeout is None:
        timeout = DATABASE_WRITE_TIMEOUT_SECONDS if database_write else OTHER_WRITE_TIMEOUT_SECONDS
    return await _storage_operation(
        operation, backend=backend, name=name, attempts=attempts, timeout=timeout, trace_write=database_write,
    )


async def postgres_read(operation: Callable[[], Awaitable[T]], *, name: str) -> T:
    """读取沿用原有短超时和重试策略，不占用写入的等待预算。"""
    return await _storage_operation(
        operation, backend="postgres", name=name, attempts=3, timeout=DATABASE_READ_TIMEOUT_SECONDS, trace_write=False,
    )


async def _storage_operation(
    operation: Callable[[], Awaitable[T]], *, backend: str, name: str,
    attempts: int, timeout: float, trace_write: bool,
) -> T:
    """统一管理重试和取消，单次超时覆盖从调用工厂到事务退出的全过程。"""
    async def invoke_once():
        """在受限时控制的协程中调用工厂，同步工厂异常也进入统一重试。"""
        return await operation()

    async def run_attempt(number: int):
        with database_write_timing(name, number, timeout) if trace_write else nullcontext():
            return await asyncio.wait_for(invoke_once(), timeout)

    for attempt in range(attempts):
        pending = asyncio.create_task(run_attempt(attempt + 1))
        try:
            return await asyncio.shield(pending)
        except asyncio.CancelledError:
            # 图中兄弟节点失败会取消本节点。让已开始的限时事务自行提交/回滚，
            # 再传播取消；不能在驱动归还连接时重复取消，也不留下后台补写。
            while not pending.done():
                try:
                    await asyncio.shield(pending)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not pending.cancelled():
                pending.exception()  # 消费失败结果；取消路径不继续下一次存储重试。
            raise
        except StorageError:
            raise  # 已经用尽底层重试预算，不叠加重试。
        except Exception as exc:
            if not isinstance(exc, (ConnectionError, TimeoutError, asyncio.TimeoutError, OSError)) and not _database_error(exc):
                raise
            if attempt + 1 == attempts or not _transient(exc):
                raise StorageError(backend, name) from exc
            await asyncio.sleep(0.1 * (attempt + 1))


async def put_required_json(store, key, payload):
    """上传必须保存的 JSON；真实 S3 使用 SDK 重试，适配器失败显式上抛。

    :param store: S3 存储或测试适配器。
    :param key: 本次重试保持不变的对象键。
    :param payload: 本次重试保持不变的 JSON 数据，仅保留在当前调用栈。
    """
    strict = getattr(store, "put_json_required", None)
    if strict is not None:
        await strict(key, payload)
        return

    async def put():
        """兼容只提供布尔返回值的存储适配器。"""
        if not await store.put_json(key, payload):
            raise ConnectionError("JSON upload was not acknowledged")

    await storage_write(put, backend="s3", name="put_json")
