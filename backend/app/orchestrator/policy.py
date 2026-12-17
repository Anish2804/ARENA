"""Retry policy and error classification."""
from __future__ import annotations

import random
from dataclasses import dataclass


class JobError(Exception):
    """A job failure that is worth retrying (rate limit, timeout, 5xx, network)."""

    retryable = True


class PermanentJobError(JobError):
    """A job failure that will not succeed on retry (missing key, bad request, auth)."""

    retryable = False


# Provider exception class names that indicate a retry cannot help.
_PERMANENT_ERROR_NAMES = {
    "AuthenticationError",
    "PermissionDeniedError",
    "BadRequestError",
    "NotFoundError",
    "UnprocessableEntityError",
    "ContextWindowExceededError",
    "ContentPolicyViolationError",
    "UnsupportedParamsError",
}


def is_retryable_exception(exc: BaseException) -> bool:
    if isinstance(exc, JobError):
        return exc.retryable
    return type(exc).__name__ not in _PERMANENT_ERROR_NAMES


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 3
    base_delay: float = 1.0
    max_delay: float = 30.0
    jitter: bool = True

    def should_retry(self, attempts_made: int, retryable: bool) -> bool:
        return retryable and attempts_made < self.max_attempts

    def backoff(self, attempts_made: int, rng: random.Random | None = None) -> float:
        """Delay before the next attempt: capped exponential backoff with equal jitter.

        attempts_made=1 -> ~base, 2 -> ~2*base, 3 -> ~4*base ... never above max_delay.
        Half of the delay is fixed and half is random, so retries spread out across
        workers (avoiding a thundering herd on a rate-limited provider) but still wait.
        """
        exp = min(self.max_delay, self.base_delay * (2 ** max(0, attempts_made - 1)))
        if not self.jitter:
            return exp
        r = (rng or random).random()
        return exp / 2 + r * exp / 2
