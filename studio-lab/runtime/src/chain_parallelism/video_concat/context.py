"""Per-invocation context for the video concat graph."""

from __future__ import annotations

import asyncio

from pydantic import BaseModel, ConfigDict, Field

from chain_parallelism.config import Settings, get_settings
from chain_parallelism.infrastructure.s3 import S3ArtifactStore
from chain_parallelism.observability.lambda_invoke import LambdaInvoker
from chain_parallelism.observability.reporter import RunReporter
from chain_parallelism.video_concat.client import ConcatClient, ConcatRunner

STAGE_NAME = "video_concat"


def _lambda_region(arn: str, fallback: str) -> str:
    parts = arn.split(":")
    if len(parts) >= 4 and parts[2] == "lambda" and parts[3]:
        return parts[3]
    return fallback


class ConcatContext(BaseModel):
    """Dependencies the concat node needs but does not own."""

    model_config = ConfigDict(extra="forbid", frozen=True, arbitrary_types_allowed=True)

    task_id: str = Field(min_length=1)
    reporter: RunReporter
    client: ConcatRunner
    report_profile: str
    stage: str = STAGE_NAME


def build_concat_context(
    task_id: str,
    *,
    settings: Settings | None = None,
    report_profile: str | None = None,
    reporter: RunReporter | None = None,
    owner: dict[str, int] | None = None,
    store: S3ArtifactStore | None = None,
    client: ConcatRunner | None = None,
) -> ConcatContext:
    """Assemble one concat run. ``client`` and ``reporter`` are injectable in tests."""

    resolved = settings or get_settings()
    profile = report_profile or resolved.log_report_profile
    artifact_store = store or S3ArtifactStore(
        bucket=resolved.s3_bucket,
        region=resolved.s3_region,
        endpoint_url=resolved.s3_endpoint_url,
        prefix=resolved.s3_prefix,
    )
    concat_client = client or ConcatClient(
        store=artifact_store,
        invoker=LambdaInvoker(
            region=_lambda_region(resolved.concat_lambda_arn, resolved.s3_region),
        ),
        function_arn=resolved.concat_lambda_arn,
        poll_interval=resolved.concat_poll_interval,
        poll_timeout=resolved.concat_poll_timeout,
        max_clips=resolved.concat_max_clips,
        sleep=asyncio.sleep,
    )
    return ConcatContext(
        task_id=task_id,
        reporter=reporter
        or RunReporter.from_settings(
            task_id=task_id,
            stage=STAGE_NAME,
            settings=resolved,
            profile_name=profile,
            store=artifact_store,
            owner=owner,
        ),
        client=concat_client,
        report_profile=profile,
    )


__all__ = ["STAGE_NAME", "ConcatContext", "build_concat_context"]
