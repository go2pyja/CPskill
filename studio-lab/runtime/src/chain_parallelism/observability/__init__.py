"""Run reporting: what happened, how long it took, what it cost.

Layout mirrors the split between content and destination:

* :mod:`records` — the measurements (never payloads)
* :mod:`profiles` — the strategy choosing how much of a record to report
* :mod:`sinks` — fixed destinations (stdout, buffered S3)
* :mod:`s3` — compatibility exports of infrastructure storage
* :mod:`lambda_invoke` / :mod:`runtime_invoke` — AWS invocation adapters
* :mod:`tracing` — LangSmith naming, tags and trace links
* :mod:`reporter` — the façade nodes use
"""

from chain_parallelism.infrastructure.s3 import S3ArtifactStore, S3DownloadError, S3UploadError
from chain_parallelism.observability.lambda_invoke import LambdaInvokeError, LambdaInvoker
from chain_parallelism.observability.profiles import (
    DEFAULT_PROFILE,
    PROFILES,
    ReportProfile,
    resolve_profile,
)
from chain_parallelism.observability.records import (
    PriceBook,
    RunRecord,
    StepRecord,
    TokenUsage,
)
from chain_parallelism.observability.reporter import RunReporter, StepHandle
from chain_parallelism.observability.sinks import (
    CompositeSink,
    LogSink,
    MemorySink,
    S3Sink,
    StdoutSink,
)

__all__ = [
    "DEFAULT_PROFILE",
    "PROFILES",
    "CompositeSink",
    "LambdaInvokeError",
    "LambdaInvoker",
    "LogSink",
    "MemorySink",
    "PriceBook",
    "ReportProfile",
    "RunRecord",
    "RunReporter",
    "S3ArtifactStore",
    "S3DownloadError",
    "S3Sink",
    "S3UploadError",
    "StdoutSink",
    "StepHandle",
    "StepRecord",
    "TokenUsage",
    "resolve_profile",
]
