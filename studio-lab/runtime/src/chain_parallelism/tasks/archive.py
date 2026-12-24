"""模型原文即时归档；数据库仅保存归档状态和索引，不暂存原文。"""

from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy import select

from chain_parallelism.infrastructure.storage import put_required_json
from chain_parallelism.tasks.errors import TaskNotFound
from chain_parallelism.tasks.schema import llm_calls


async def archive_call(store, record, payload):
    """按调用 UUID 上传原文；有限重试仍失败则上抛，不建立后台补写任务。

    :param store: S3 存储客户端。
    :param record: 调用记录，成功后原地更新归档索引。
    :param payload: 本次调用的请求与回答，仅在当前调用栈中持有。
    """
    prefix = store.prefix.strip("/")
    key = "/".join(filter(None, [prefix, "model-calls", str(record.get("stage_record_id") or "unscoped"), f"{record['id']}.json"]))
    await put_required_json(store, key, payload)
    uri = f"s3://{store.bucket}/{key}"
    record.update(request_uri=uri, response_uri=uri, archive_status="archived")


async def read_call(database, store, task_id, call_id):
    """按任务归属读取已归档原文；未归档时明确返回不可用。

    :param database: 共享数据库。
    :param store: S3 存储客户端。
    :param task_id: 当前任务。
    :param call_id: 模型调用 UUID。
    """
    try:
        call_id = UUID(str(call_id))
    except ValueError as exc:
        raise TaskNotFound("模型调用不存在") from exc
    async with database.engine.connect() as conn:
        row = (await conn.execute(select(llm_calls).where(llm_calls.c.id == call_id, llm_calls.c.task_id == task_id))).mappings().first()
    if not row:
        raise TaskNotFound("模型调用不存在")
    uri = urlsplit(row["response_uri"] or "")
    if uri.scheme != "s3" or uri.netloc != store.bucket:
        raise TaskNotFound("模型原文尚未归档")
    return {"archive_status": "archived", "content": await store.get_json(uri.path.lstrip("/"))}
