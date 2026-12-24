"""Bounded retries of image submissions, independent of Manager/HTTP retries."""

from chain_parallelism.api_services.errors import (
    MediaBusinessError,
    MediaConnectionError,
    MediaHTTPError,
)

MAX_RETRIES = 3
BACKOFF_SECONDS = 3
POLICY = {"version": 1, "max_retries": MAX_RETRIES, "backoff_seconds": BACKOFF_SECONDS}
TRANSIENT_CODES = {408, 425, 429, 500, 502, 503, 504}


def compatible_retry_policy(recorded):
    # Changing the delay must not invalidate or reset an existing three-round
    # journal. Already persisted deadlines remain valid; new failures use POLICY.
    return recorded in (POLICY, {"version": 1, "max_retries": 3, "backoff_seconds": 2})


def retryable_submission(exc):
    # Only the service knows whether the generation POST or later delivery failed.
    # Never infer this from an HTTP code on a download or an old unknown journal.
    if getattr(exc, "image_phase", None) != "submit":
        return False
    if isinstance(exc, MediaConnectionError):
        return True
    if isinstance(exc, MediaHTTPError):
        return exc.status_code in TRANSIENT_CODES
    return isinstance(exc, MediaBusinessError) and exc.code in TRANSIENT_CODES


def retry_delay(retry_round):
    if not 1 <= retry_round <= MAX_RETRIES:
        raise ValueError("Image retry round is outside the tool budget")
    return BACKOFF_SECONDS * 2 ** (retry_round - 1)
