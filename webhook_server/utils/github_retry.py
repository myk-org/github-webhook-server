"""Retry wrapper for GitHub API calls made via asyncio.to_thread.

PyGithub is synchronous and must be wrapped with asyncio.to_thread() for
non-blocking operation. When GitHub's API returns transient HTTP 500/502/503/504
errors, urllib3's built-in retries exhaust quickly and raise ConnectionError
or ResponseError. This module provides application-level retry with
exponential backoff as a drop-in replacement for asyncio.to_thread().

Usage::

    from webhook_server.utils.github_retry import github_api_call

    # Method calls with arguments
    await github_api_call(
        pull_request.create_issue_comment,
        body="hello",
        logger=self.logger,
        log_prefix=self.log_prefix,
    )

    # Property access via lambda
    await github_api_call(
        lambda: pull_request.draft,
        logger=self.logger,
        log_prefix=self.log_prefix,
    )
"""

import asyncio
import contextvars
import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from github.GithubException import BadCredentialsException, GithubException, UnknownObjectException
from requests.exceptions import ConnectionError as RequestsConnectionError
from urllib3.exceptions import MaxRetryError, ResponseError

_RETRYABLE_STATUS_CODES = frozenset({500, 502, 503, 504})
_PERMANENT_STATUS_CODES = frozenset({401, 403, 404, 422})
_RETRYABLE_SUBSTRINGS = ("500 error responses", "Max retries exceeded")

# Transport failures that github_api_call_sync would have retried away. Callers that probe
# single-attempt (token selection) must treat these as "this token is unavailable right now"
# and move on, not as a fatal error - otherwise one network blip ends construction for a
# delivery the endpoint has already acknowledged.
TRANSIENT_API_ERRORS: tuple[type[Exception], ...] = (
    RequestsConnectionError,
    MaxRetryError,
    ResponseError,
)

_MAX_RETRIES = 4
_BASE_DELAY = 2


def _is_retryable(ex: Exception) -> bool:
    """Determine whether an exception is retryable."""
    if isinstance(ex, (BadCredentialsException, UnknownObjectException)):
        return False

    if isinstance(ex, GithubException):
        if ex.status in _PERMANENT_STATUS_CODES:
            return False
        if ex.status in _RETRYABLE_STATUS_CODES:
            return True
        return False

    if isinstance(ex, (RequestsConnectionError, MaxRetryError, ResponseError)):
        return True

    error_str = str(ex)
    return any(substring in error_str for substring in _RETRYABLE_SUBSTRINGS)


def _log_retry_warning(
    logger: logging.Logger,
    log_prefix: str,
    attempt: int,
    delay: int,
    ex: Exception,
) -> None:
    logger.warning(
        "%sGitHub API call failed (attempt %d/%d), retrying in %ds: %s: %s",
        f"{log_prefix} " if log_prefix else "",
        attempt + 1,
        _MAX_RETRIES + 1,
        delay,
        type(ex).__name__,
        ex,
    )


def github_api_call_sync[T](
    func: Callable[..., T],
    *args: Any,
    logger: logging.Logger,
    log_prefix: str,
    max_retries: int = _MAX_RETRIES,
    **kwargs: Any,
) -> T:
    """Synchronous twin of :func:`github_api_call` with the same retry policy.

    Use this from synchronous call sites that touch PyGithub - notably
    :func:`~webhook_server.utils.helpers.get_api_with_highest_rate_limit`, which runs
    inside ``GithubWebhook.__init__`` and cannot await. Those callers already occupy a
    worker thread, so the backoff is a blocking sleep rather than an await; wrapping them
    in ``github_api_call`` would either block the event loop or double-wrap the retry.

    Args:
        func: The callable to execute
        *args: Positional arguments forwarded to *func*
        logger: Logger instance used for retry warning messages
        log_prefix: Prefix string prepended to retry warning messages
        max_retries: retries after the first attempt. ``0`` makes a single attempt with no
            backoff, for callers that must not block on a slow or failing dependency - token
            selection uses it so one sick token cannot hold a constructor worker for the
            full 2+4+8+16s ladder while other tokens are usable.
        **kwargs: Keyword arguments forwarded to *func*

    Returns:
        The return value of *func*.

    Raises:
        The original exception after all retries are exhausted, or immediately for
        non-retryable errors, and ``asyncio.CancelledError``.
    """
    last_exception: Exception | None = None

    for attempt in range(max_retries + 1):
        try:
            return func(*args, **kwargs)
        except asyncio.CancelledError:
            raise
        except Exception as ex:
            last_exception = ex

            if not _is_retryable(ex):
                raise

            if attempt == max_retries:
                break

            delay = _BASE_DELAY * (2**attempt)
            _log_retry_warning(logger, log_prefix, attempt, delay, ex)
            time.sleep(delay)

    assert last_exception is not None  # noqa: S101
    raise last_exception


class ThreadInFlightTracker:
    """Defer a cleanup callback until both the async caller and any in-flight worker thread exit.

    When an asyncio task holding a lock is cancelled while a synchronous PyGithub call is still
    running inside ``asyncio.to_thread``, releasing the lock from the coroutine's ``finally``
    block would let another worker acquire it before the HTTP request finishes. Tracking the
    in-flight executor call ensures cleanup runs the exact instant the last active thread exits
    (or immediately when the caller finishes with no thread in flight).
    """

    def __init__(self, cleanup: Callable[[], None]) -> None:
        self._cleanup = cleanup
        self._lock = threading.Lock()
        self._active_threads = 0
        self._caller_done = False
        self._cleaned = False

    def try_enter_thread(self) -> bool:
        """Enter the tracked section unless the caller already finished or cancelled before start."""
        with self._lock:
            if self._caller_done:
                return False
            self._active_threads += 1
            return True

    def exit_thread(self) -> None:
        should_clean = False
        with self._lock:
            self._active_threads -= 1
            if self._caller_done and self._active_threads == 0 and not self._cleaned:
                self._cleaned = True
                should_clean = True
        if should_clean:
            self._cleanup()

    def mark_caller_done(self) -> None:
        should_clean = False
        with self._lock:
            self._caller_done = True
            if self._active_threads == 0 and not self._cleaned:
                self._cleaned = True
                should_clean = True
        if should_clean:
            self._cleanup()


_active_thread_tracker: contextvars.ContextVar[ThreadInFlightTracker | None] = contextvars.ContextVar(
    "_active_thread_tracker", default=None
)


def bind_thread_tracker(tracker: ThreadInFlightTracker) -> contextvars.Token[ThreadInFlightTracker | None]:
    """Bind *tracker* to the current async context so ``github_api_call`` tracks in-flight threads."""
    return _active_thread_tracker.set(tracker)


def reset_thread_tracker(token: contextvars.Token[ThreadInFlightTracker | None]) -> None:
    """Restore the previous thread tracker in the current async context."""
    _active_thread_tracker.reset(token)


def _run_tracked[T](tracker: ThreadInFlightTracker, func: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    if not tracker.try_enter_thread():
        raise asyncio.CancelledError("Caller finished before executor thread started")
    try:
        return func(*args, **kwargs)
    finally:
        tracker.exit_thread()


async def github_api_call[T](
    func: Callable[..., T],
    *args: Any,
    logger: logging.Logger,
    log_prefix: str,
    **kwargs: Any,
) -> T:
    """Execute a GitHub API call via asyncio.to_thread with retry on transient errors.

    Drop-in replacement for ``asyncio.to_thread(func, *args, **kwargs)`` that
    retries on transient GitHub API errors (HTTP 500, 502, 503, 504) with exponential
    backoff.

    Args:
        func: The callable to execute in a thread. Can be a bound method
              (e.g. ``pull_request.create_issue_comment``) or a lambda
              (e.g. ``lambda: pull_request.draft``).
        *args: Positional arguments forwarded to *func*.
        logger: Logger instance used for retry warning messages.
        log_prefix: Prefix string prepended to retry warning messages
                    (``self.log_prefix`` from the caller).
        **kwargs: Keyword arguments forwarded to *func*.

    Returns:
        The return value of *func*.

    Raises:
        The original exception after all retries are exhausted, or immediately
        for non-retryable errors (401, 403, 404, 422) and
        ``asyncio.CancelledError``.
    """
    # Note: retries may re-execute non-idempotent operations (e.g., create_issue_comment)
    # if GitHub returned a transient error after partial completion. This is an accepted
    # tradeoff — rare duplicate side effects are preferable to hard failures.
    last_exception: Exception | None = None
    tracker = _active_thread_tracker.get()

    for attempt in range(_MAX_RETRIES + 1):
        try:
            if tracker is None:
                return await asyncio.to_thread(func, *args, **kwargs)
            return await asyncio.to_thread(_run_tracked, tracker, func, *args, **kwargs)
        except asyncio.CancelledError:
            raise
        except Exception as ex:
            last_exception = ex

            if not _is_retryable(ex):
                raise

            if attempt == _MAX_RETRIES:
                break

            delay = _BASE_DELAY * (2**attempt)
            _log_retry_warning(logger, log_prefix, attempt, delay, ex)
            await asyncio.sleep(delay)

    assert last_exception is not None  # noqa: S101
    raise last_exception
