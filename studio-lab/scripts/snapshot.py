"""Read one Studio episode_v2 task into an isolated private fixture. No generation."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import re
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

PHASE = {"layout": "2", "assets": "4", "frames": "5", "videos": "6", "delivery": "delivery"}
PARAMS = (
    "model",
    "protocol",
    "temperature",
    "reasoning_effort",
    "top_p",
    "max_completion_tokens",
    "max_output_tokens",
    "responses_provider",
)
SECRETS = re.compile(
    r"(?i)x-amz-(?:signature|credential|security-token)=|authorization.{0,10}(?:bearer|basic)\s+|(?:AKIA|ASIA)[0-9A-Z]{16}|\bsk-[A-Za-z0-9_-]{32,}"
)


class SnapshotError(Exception):
    pass


def cleanse(v):
    """Preserve original artifact revisions. Never persist login or transport secrets."""
    if isinstance(v, dict):
        return {
            k: cleanse(x)
            for k, x in v.items()
            if k.lower()
            not in {
                "user_id",
                "tenant_id",
                "access_token",
                "refresh_token",
                "authorization",
                "api_key",
                "password",
                "secret",
                "notifyurl",
                "notify_url",
                "callback_token",
                "reasoning_content",
                "thinking",
                "responses_output",
                "encrypted_content",
            }
        }
    if isinstance(v, list):
        return [cleanse(x) for x in v]
    return v


def save(target, obj):
    raw = json.dumps(cleanse(obj), ensure_ascii=False, default=str, separators=(",", ":"))
    if SECRETS.search(raw):
        raise SnapshotError("归档含临时签名或受保护的请求字段，已停止导出。请提供无凭据的任务快照。")
    with target.open("x", encoding="utf-8") as f:
        f.write(raw)


def settings(args):
    from chain_parallelism.config import Settings

    supplied = {}
    if args.profile:
        supplied["database_aws_profile"] = args.profile
    if args.runtime_id:
        import boto3

        if not args.region:
            raise SnapshotError("--runtime-id 需要对应的 --region。")
        session = boto3.Session(profile_name=args.profile or None, region_name=args.region)
        with session.client("bedrock-agentcore-control") as ctl:
            env = ctl.get_agent_runtime(agentRuntimeId=args.runtime_id)["environmentVariables"]
        if not env.get("DATABASE_URL") or not env.get("DATABASE_AUTH_MODE"):
            raise SnapshotError("该运行时没有可用的数据库配置。")
        supplied.update(
            {
                key.lower(): env[key]
                for key in (
                    "DATABASE_URL",
                    "DATABASE_AUTH_MODE",
                    "DATABASE_AWS_REGION",
                    "S3_BUCKET",
                    "S3_REGION",
                    "S3_PREFIX",
                )
                if key in env
            }
        )
        supplied.setdefault("database_aws_region", args.region)
    return Settings(_env_file=args.env_file or Path.home() / ".config" / "studio-lab" / ".env", **supplied)


async def fetch(args, cfg):
    from chain_parallelism.infrastructure.db import DatabaseConfig, create_database
    from sqlalchemy import text
    from sqlalchemy.engine import make_url

    conf = DatabaseConfig.from_settings(cfg)
    url = make_url(conf.url.get_secret_value())
    if url.drivername != "postgresql+psycopg":
        raise SnapshotError("请在项目配置或 --env-file 中设置 PostgreSQL 的 DATABASE_URL。")
    conf = conf.model_copy(update={"echo": False, "pool_mode": "null"})
    async with create_database(conf) as db:
        async with db.engine.begin() as con:
            await con.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            await con.execute(text("SET LOCAL statement_timeout = '45s'"))
            if (await con.scalar(text("SHOW transaction_read_only"))) != "on":
                raise SnapshotError("未获得只读事务。")

            async def query(sql, **values):
                rs = await con.execute(text(sql), values)
                return [dict(r) for r in rs.mappings()]

            clauses, values = [], {}
            if args.session:
                clauses.append("""exists (select 1 from chat_messages m join chat_sessions s
                  on s.session_id=m.session_id where m.session_id=:sid
                  and m.task_id=t.id and s.user_id=t.user_id)""")
                values["sid"] = args.session
            if args.task:
                clauses.append("t.id=:tid")
                values["tid"] = args.task
            if args.actor:
                clauses.append("t.user_id=:actor")
                values["actor"] = args.actor
            matches = await query(
                """select t.id,t.user_id,t.created_at,t.status,t.workflow_version
                from tasks t where """
                + " and ".join(clauses)
                + " limit 2",
                **values,
            )
            if len(matches) != 1:
                raise SnapshotError("无匹配的授权任务或该会话含多个任务，请提供确切 --task。")
            meta = matches[0]
            tid = meta["id"]
            if not args.session:
                sessions = await query(
                    """select distinct s.session_id from chat_messages m
                    join chat_sessions s on s.session_id=m.session_id
                    where m.task_id=:id and s.user_id=:owner limit 2""",
                    id=tid,
                    owner=meta["user_id"],
                )
                if len(sessions) == 1:
                    args.session = sessions[0]["session_id"]
            stages = await query(
                """select distinct on (input_state->'dialog'->>'phase')
                input_state->'dialog'->>'phase' as phase, attempt,status,started_at,
                finished_at,duration_ms,input_state
                from task_stage_records where task_id=:id and stage='creative.production'
                and input_state->'request'->'production'->>'review_workflow'='episode_v2'
                order by input_state->'dialog'->>'phase', started_at desc,attempt desc""",
                id=tid,
            )
            calls = await query(
                """select stage,step,status,model,started_at,finished_at,
                call_duration_ms,input_tokens,output_tokens,reasoning_tokens,cache_read_tokens,
                usage_status,error_type,model_params from llm_calls where task_id=:id order by started_at,id""",
                id=tid,
            )
            media = await query(
                """select kind,resource_key,version,storage_uri,created_at
                from task_assets where task_id=:id and kind in ('image','video','final_video')
                order by created_at,version""",
                id=tid,
            )
            if not stages:
                raise SnapshotError("该任务还没有 episode_v2 媒体快照。仅有文字时请使用本地输入样本。")
    return meta, stages, calls, media


def download(args, cfg, state, owner, tid, media, out):
    from contextlib import closing

    import boto3
    from botocore.config import Config
    from chain_parallelism.ownership import owner_prefix

    session = boto3.Session(profile_name=args.profile or None, region_name=cfg.s3_region)
    prefix = owner_prefix(cfg.s3_prefix, owner) + "/"
    path = out / "media"
    path.mkdir()
    locators = dict.fromkeys(row["storage_uri"] for row in media)
    hashes = {}

    def visit(x):
        if isinstance(x, dict):
            if x.get("s3_url") and x.get("content_sha256"):
                hashes[x["s3_url"]] = x["content_sha256"]
            for v in x.values():
                visit(v)
        elif isinstance(x, list):
            for v in x:
                visit(v)

    visit(state["artifacts"])
    if args.include_uploads:
        for ref in state["request"].get("reference_images") or []:
            uri = ref.get("s3_uri")
            if uri and ref.get("content_hash"):
                locators[uri] = None
                hashes[uri] = ref["content_hash"]
    files = {}
    with session.client(
        "s3",
        config=Config(
            ignore_configured_endpoint_urls=True,
            connect_timeout=12,
            read_timeout=90,
            retries={"total_max_attempts": 3},
        ),
    ) as s3:

        def one(uri):
            u = urlsplit(uri)
            key = u.path.lstrip("/")
            rel = key.removeprefix(prefix)
            valid_scope = (rel.startswith("media/") and f"/{tid}/" in rel) or (
                args.include_uploads and rel.startswith(f"uploads/{tid}/")
            )
            if (
                u.scheme != "s3"
                or u.netloc != cfg.s3_bucket
                or u.query
                or u.fragment
                or not key.startswith(prefix)
                or not valid_scope
                or any(p in {"", ".", ".."} for p in key.split("/"))
            ):
                raise SnapshotError("发现非当前任务、桶或账号的媒体路径，未执行下载。请核对项目存储配置。")
            suffix = Path(key).suffix.lower()
            if suffix not in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".mp4", ".mov", ".webm"}:
                raise SnapshotError("任务中包含未知媒体格式，已停止下载。")
            target = path / (hashlib.sha256(uri.encode()).hexdigest() + suffix)
            digest = hashlib.sha256()
            res = s3.get_object(Bucket=u.netloc, Key=key)
            with closing(res["Body"]) as body, target.open("xb") as f:
                for chunk in body.iter_chunks(chunk_size=1024 * 1024):
                    digest.update(chunk)
                    f.write(chunk)
            if not target.stat().st_size or (uri in hashes and digest.hexdigest() != hashes[uri]):
                raise SnapshotError("媒体内容与归档摘要不符。")
            return uri, target.relative_to(out).as_posix()

        with ThreadPoolExecutor(max_workers=4) as pool:
            files.update(pool.map(one, locators))
    return files


def export(args, cfg, source):
    meta, stages, calls, media = source
    owner = meta.pop("user_id")
    stages.sort(key=lambda r: r["started_at"])
    states = {}
    for row in stages:
        value = row.pop("input_state")
        if (
            value.get("request", {}).get("task_id") != meta["id"]
            or value["request"].get("production", {}).get("review_workflow") != "episode_v2"
        ):
            raise SnapshotError("任务或流程版本不匹配。")
        states[row["phase"]] = value
    # Latest production input is coherent, including if a user has revised an earlier stage.
    # Never import a previously accepted frame from a different revision as its replacement.
    selected = stages[-1]["phase"]
    state = states[selected]
    for call in calls:
        call["model_params"] = {k: v for k, v in (call.get("model_params") or {}).items() if k in PARAMS}
    manager = next((q["model_params"] for q in calls if q["step"] == "manager"), {})
    target = args.out.resolve()
    if target.exists():
        raise SnapshotError("--out 必须为新目录，已有样本不会被覆盖。")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".studio-snapshot-") as tmp:
        out = Path(tmp) / "sample"
        out.mkdir(mode=0o700)
        save(out / "state.json", state)
        if not args.compact:
            for phase, obj in states.items():
                if phase in PHASE:
                    save(out / (PHASE[phase] + ".json"), obj)
        save(out / "media.json", media)
        files = download(args, cfg, state, owner, meta["id"], media, out) if args.download else {}
        save(out / "files.json", files)
        save(
            out / "manifest.json",
            {
                "schema": "studio-lab-snapshot-v1",
                "source": args.session or meta["id"],
                "task": meta["id"],
                "workflow": "episode_v2",
                "origin": meta,
                "phase": selected,
                "stages": stages,
                "model_params": manager,
                "calls": calls,
                "compact": args.compact,
                "downloads": len(files),
            },
        )
        out.rename(target)
    print(
        json.dumps(
            dict(
                snapshot=selected,
                calls=len(calls),
                downloads=len(files),
                captured=list(states),
                output=str(target),
            ),
            ensure_ascii=False,
        )
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo", type=Path, default=Path(__file__).resolve().parents[1] / "runtime", help=argparse.SUPPRESS
    )
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--session")
    parser.add_argument("--task")
    parser.add_argument("--actor", default=os.environ.get("STUDIO_LAB_ACTOR"))
    parser.add_argument("--profile", default=os.environ.get("AWS_PROFILE"))
    parser.add_argument("--runtime-id")
    parser.add_argument("--region")
    parser.add_argument("--env-file", type=Path)
    parser.add_argument("--compact", action="store_true")
    parser.add_argument("--download", action="store_true")
    parser.add_argument("--include-uploads", action="store_true")
    args = parser.parse_args()
    if not args.session and not args.task:
        parser.error("请指定 --session 或 --task。")
    if args.include_uploads and not args.download:
        parser.error("--include-uploads 需要 --download。")
    if args.out.exists():
        raise SnapshotError("请指定新的 --out 目录。")
    if not (args.repo / "src/chain_parallelism/config.py").is_file():
        raise SnapshotError("--repo 应指向 ChainParallelism 的源码根目录。")
    if args.env_file and not args.env_file.is_file():
        raise SnapshotError("--env-file 不存在。")
    sys.path.insert(0, str((args.repo / "src").resolve()))
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    cfg = settings(args)
    if args.download and cfg.s3_bucket.endswith(".invalid"):
        raise SnapshotError("下载素材需要配置 S3_BUCKET")
    export(args, cfg, asyncio.run(fetch(args, cfg)))


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        main()
    except SnapshotError as exc:
        raise SystemExit(str(exc)) from None
    except Exception as exc:
        raise SystemExit(
            "导入失败（" + type(exc).__name__ + "）。请检查项目依赖、只读权限与连接配置；未调用生成服务。"
        ) from None
