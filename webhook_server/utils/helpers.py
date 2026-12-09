from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import random
import re
import shlex
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import AsyncGenerator, Callable
from concurrent.futures import Future, as_completed
from logging import Logger
from pathlib import Path
from typing import Any, NamedTuple
from uuid import uuid4

import github
from github import GithubException
from github.Repository import Repository
from simple_logger.logger import get_logger
from stringcolor import cs

from webhook_server.libs.config import Config
from webhook_server.libs.exceptions import NoApiTokenError
from webhook_server.utils.context import get_context
from webhook_server.utils.github_retry import _MAX_RETRIES, TRANSIENT_API_ERRORS, github_api_call_sync
from webhook_server.utils.json_log_handler import JsonLogHandler
from webhook_server.utils.masking import (
    DEFAULT_MASKING_PATTERNS,
    attach_masking,
    config_secret_values,
)

_JSON_HANDLER_LOCK = threading.Lock()


def get_logger_with_params(
    repository_name: str = "",
    log_file_name: str | None = None,
) -> Logger:
    mask_sensitive_patterns: list[str] = list(DEFAULT_MASKING_PATTERNS)

    _config = Config(repository=repository_name)

    log_level: str = _config.get_value(value="log-level", return_on_none="INFO")
    log_file_config: str = _config.get_value(value="log-file")
    log_file: str | None = log_file_name or log_file_config
    # Get mask-sensitive-data config (default: True to hide sensitive data)
    mask_sensitive: bool = _config.get_value(value="mask-sensitive-data", return_on_none=True)

    log_file_path_resolved = get_log_file_path(config=_config, log_file_name=log_file)
    config_secrets = config_secret_values(_config)

    # CRITICAL FIX: Use a fixed logger name for the same log file to ensure
    # only ONE RotatingFileHandler instance manages the file rotation.
    # Multiple handlers writing to the same file causes rotation to fail.
    # The original 'name' parameter is preserved in log records via the logger name.
    logger_cache_key = os.path.basename(log_file_path_resolved) if log_file_path_resolved else "console"

    logger = get_logger(
        name=logger_cache_key,
        filename=log_file_path_resolved,
        level=log_level,
        file_max_bytes=1024 * 1024 * 10,
        mask_sensitive=mask_sensitive,
        mask_sensitive_patterns=mask_sensitive_patterns,
        console=True,  # Enable console output for docker logs with FORCE_COLOR support
    )

    # simple_logger only masks record.msg, so a secret passed as a lazy %-argument is
    # logged verbatim and a %s inside the message makes logging raise and drop the line.
    # Run the record through the formatted-text filter instead and turn simple_logger's
    # own filter off, so exactly one layer masks and it masks the real text.
    # Only ever add masking, never remove it. Loggers are cached per log destination and
    # shared by every repository, so stripping the filter when one repository disables
    # masking would unmask all of them. A repository's override is honoured by the
    # _redact_secrets call sites that own that repository's secrets.
    # The repository is passed so the filter can honour a per-repository
    # mask-sensitive-data setting for THIS repository without unmasking any other
    # repository that shares this log destination.
    attach_masking(
        logger,
        mask_sensitive=mask_sensitive,
        secrets=config_secrets,
        patterns=mask_sensitive_patterns,
        repository=repository_name,
    )

    # Attach JsonLogHandler for writing log records to the webhook JSONL file.
    # Only attach when:
    # - A log file path is configured (skip console-only loggers)
    # - The logger is for the main webhook log (log_file_name not explicitly set)
    #   Infrastructure loggers (mcp_server.log, logs_server.log) must NOT write
    #   to webhooks_*.json because their entries lack webhook context (hook_id,
    #   event_type, etc.) and pollute the webhook log with noise entries.
    # - Only once per logger instance to avoid duplicate handlers.
    # Uses _config.data_dir/logs (same directory as StructuredLogWriter) instead
    # of deriving from the text log file path, which may differ for absolute paths.
    if log_file_path_resolved and not log_file_name:
        log_dir = os.path.join(_config.data_dir, "logs")
        with _JSON_HANDLER_LOCK:
            if not any(isinstance(h, JsonLogHandler) and h.log_dir == Path(log_dir) for h in logger.handlers):
                logger.addHandler(
                    JsonLogHandler(
                        log_dir=log_dir,
                        level=getattr(logging, log_level.upper(), logging.DEBUG),
                    )
                )

    return logger


def get_log_file_path(config: Config, log_file_name: str | None) -> str | None:
    """
    Resolve the full path for a log file using the configuration data directory.

    Args:
        config: Config object containing data_dir
        log_file_name: Name of the log file (e.g., "server.log")

    Returns:
        Full path to the log file, or None if log_file_name is None
    """
    if log_file_name and not log_file_name.startswith("/"):
        log_file_path = os.path.join(config.data_dir, "logs")

        if not os.path.isdir(log_file_path):
            os.makedirs(log_file_path, exist_ok=True)

        return os.path.join(log_file_path, log_file_name)

    return log_file_name


def _sanitize_log_value(value: str) -> str:
    """Sanitize value for safe inclusion in structured log messages.

    Prevents log injection by removing newlines and escaping brackets.

    Args:
        value: Raw value to sanitize

    Returns:
        Sanitized value safe for log formatting
    """
    # Remove newlines and carriage returns to prevent log injection
    sanitized = value.replace("\n", " ").replace("\r", " ")
    # Escape brackets to prevent breaking structured log parsing
    sanitized = sanitized.replace("[", "\\[").replace("]", "\\]")
    return sanitized


# Global cache for compiled regex patterns
# Cache key: (tuple of secrets, case_insensitive flag)
_REDACT_REGEX_CACHE: dict[tuple[tuple[str, ...], bool], re.Pattern[str]] = {}


def _redact_secrets(
    text: str, secrets: list[str] | None, case_insensitive: bool = False, mask_sensitive: bool = True
) -> str:
    """
    Redact sensitive strings from text for logging using compiled regex for performance.

    Uses regex with escaped patterns for safer matching and better scalability.
    For large secret lists or frequent calls, this is significantly faster than
    multiple string.replace() operations.

    Args:
        text: The text to redact secrets from
        secrets: List of sensitive strings to redact (empty strings are filtered out)
        case_insensitive: Enable case-insensitive matching (default: False for security)
        mask_sensitive: Whether to mask sensitive data (default: True). If False, returns text unchanged.

    Returns:
        Text with secrets replaced by ***REDACTED*** (if mask_sensitive=True), otherwise unchanged text

    Performance:
        - O(n) where n = len(text) instead of O(s*n) where s = len(secrets)
        - Compiles single regex pattern from all secrets
        - Uses re.escape() to handle special regex characters safely
        - Caches compiled regex by (secrets, case_insensitive) to reduce CPU in hot paths

    Security Note:
        - Default case-sensitive matching prevents accidental false positives
        - Enable case_insensitive only when secrets may vary in case (e.g., base64 tokens)
    """
    # Early return if masking is disabled
    if not mask_sensitive:
        return text

    if not secrets:
        return text

    # Filter out empty secrets, deduplicate, and escape special regex characters
    # Sort by length descending to prevent substring leaks
    # (e.g., if "abc" and "abcdef" are both secrets, match "abcdef" first)
    escaped_secrets = sorted(
        {re.escape(secret) for secret in secrets if secret},
        key=len,
        reverse=True,
    )
    if not escaped_secrets:
        return text

    # Create cache key from tuple of sorted secrets and case_insensitive flag
    cache_key = (tuple(escaped_secrets), case_insensitive)

    # Check cache for existing compiled regex
    if cache_key in _REDACT_REGEX_CACHE:
        regex = _REDACT_REGEX_CACHE[cache_key]
    else:
        # Build single regex pattern with non-capturing group: (?:secret1|secret2|secret3)
        # Non-capturing group for alternation without word boundaries
        # (tokens can appear anywhere in strings, not just as whole words)
        # Longer secrets first prevents partial redaction
        pattern = f"(?:{'|'.join(escaped_secrets)})"

        # Compile regex with optional case-insensitive flag
        flags = re.IGNORECASE if case_insensitive else 0
        regex = re.compile(pattern, flags)

        # Store in cache
        _REDACT_REGEX_CACHE[cache_key] = regex

    # Replace all matches with single sub() call - much faster than loop
    return regex.sub("***REDACTED***", text)


def _truncate_output(text: str, max_length: int = 500) -> str:
    """
    Truncate output text for logging to prevent log explosion.

    Args:
        text: The text to truncate
        max_length: Maximum length before truncation (default: 500)

    Returns:
        Truncated text with ellipsis if exceeds max_length
    """
    if len(text) <= max_length:
        return text

    return f"{text[:max_length]}... [truncated {len(text) - max_length} chars]"


def strip_ansi_codes(text: str) -> str:
    """
    Remove ANSI escape codes from text.

    ANSI escape codes are special character sequences used for terminal formatting
    (colors, bold, underline, etc.) that appear as scrambled characters when displayed
    in non-terminal contexts like GitHub check-run details.

    Args:
        text: Text potentially containing ANSI escape codes

    Returns:
        Clean text with all ANSI escape codes removed

    Examples:
        >>> strip_ansi_codes("\\x1b[31mRed text\\x1b[0m")
        'Red text'
        >>> strip_ansi_codes("\\x1b[1m\\x1b[32mBold green\\x1b[0m")
        'Bold green'
        >>> strip_ansi_codes("No ANSI codes here")
        'No ANSI codes here'
    """
    # Comprehensive regex pattern for ANSI escape sequences:
    # \x1B = ESC character (can also be \033)
    # (?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~]) = matches all ANSI escape sequences:
    #   - [@-Z\\-_] = single-character sequences (ESC followed by one char)
    #   - \[[0-?]*[ -/]*[@-~] = CSI sequences (colors, cursor movement, etc.)
    ansi_escape = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
    return ansi_escape.sub("", text)


def get_github_repo_api(github_app_api: github.Github, repository: int | str) -> Repository:
    logger = get_logger_with_params()
    logger.debug(f"Get GitHub API for repository {repository}")

    return github_app_api.get_repo(repository)


# How long to keep reading a pipe after the command is gone. A background descendant can hold the
# write end open forever, and the check runner must not hang before it reports a conclusion.
PIPE_DRAIN_GRACE_SECONDS = 5


async def _drain(reader: asyncio.StreamReader | None, sink: list[bytes]) -> None:
    """Read a process pipe into sink until EOF.

    Args:
        reader: The pipe to read, or None when the stream was redirected elsewhere.
        sink: List that receives every chunk, so partial output survives task cancellation.
    """
    if reader is None:
        return
    while chunk := await reader.read(65536):
        sink.append(chunk)


def _kill_process_tree(sub_process: asyncio.subprocess.Process) -> None:
    """Kill a process and every descendant it started.

    The subprocess is spawned in its own session, so a check's grandchildren (pytest workers, hooks,
    podman) live in that session's process group. Killing only the direct child left them running
    against the worktree after the check was already marked failed.

    Args:
        sub_process: The process to kill, together with its process group.
    """
    try:
        try:
            pgid = os.getpgid(sub_process.pid)
        except ProcessLookupError:
            # Session leader already exited; start_new_session=True sets pgid == pid and POSIX
            # preserves the process group while any descendant survives.
            pgid = sub_process.pid
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass  # Already dead, or not a group leader - fall back below
    except Exception:
        pass
    try:
        sub_process.kill()
    except ProcessLookupError:
        pass  # Already dead
    except Exception:
        pass


async def _wait_for_process_exit(sub_process: asyncio.subprocess.Process) -> None:
    """Wait until the direct child process exits, without waiting for inherited pipes to close.

    CPython's ``BaseSubprocessTransport._wait()`` resolves ``_exit_waiters`` only after every stdio
    pipe disconnects, so a background descendant keeping stdout/stderr open makes
    ``sub_process.wait()`` hang until timeout even after ``returncode`` is already set.

    Args:
        sub_process: The subprocess to wait on.
    """
    if sub_process.returncode is not None:
        return
    if not isinstance(sub_process, asyncio.subprocess.Process):
        await sub_process.wait()
        return

    protocol: Any = getattr(sub_process, "_protocol", None)
    original_process_exited = getattr(protocol, "process_exited", None)
    if not callable(original_process_exited):
        await sub_process.wait()
        return

    exited = asyncio.Event()

    def _on_process_exited() -> None:
        try:
            original_process_exited()
        finally:
            exited.set()

    protocol.process_exited = _on_process_exited
    try:
        if sub_process.returncode is not None:
            exited.set()
        await exited.wait()
    finally:
        protocol.process_exited = original_process_exited


async def run_command(
    command: str,
    log_prefix: str,
    verify_stderr: bool = False,
    redact_secrets: list[str] | None = None,
    stdin_input: str | bytes | None = None,
    timeout: int | None = None,
    mask_sensitive: bool = True,
    on_start: Callable[[int], None] | None = None,
    on_finish: Callable[[int], None] | None = None,
    log_error: bool = True,
    **kwargs: Any,
) -> tuple[bool, str, str]:
    """
    Run command locally using create_subprocess_exec (safe from shell injection).

    Args:
        command (str): Command to run (will be split with shlex.split for safety)
        log_prefix (str): Prefix for log messages
        verify_stderr (bool, default False): Check command stderr
        redact_secrets (list[str], optional): List of sensitive strings to redact from logs only
        stdin_input (str | bytes | None, optional): Input to pass to command via stdin (for passwords, etc.)
        timeout (int | None, optional): Timeout in seconds for command execution. None means no timeout.
        mask_sensitive (bool, default True): Whether to mask sensitive data in logs. If False, logs unredacted output.
        on_start (Callable[[int], None] | None, optional): Invoked with the subprocess PID once created.
        on_finish (Callable[[int], None] | None, optional): Invoked with the subprocess PID after wait() completes.
        log_error (bool, default True): Log non-zero exit codes and stderr failures at error level when True,
            or debug level when False (useful for probe commands whose non-zero exit is expected).

    Returns:
        tuple[bool, str, str]: (success, stdout, stderr) where stdout and stderr are UNREDACTED strings.
                               Redaction is ONLY applied to log output, not return values.
                               Callers may need to parse unredacted output for command results.

    Security:
        Uses asyncio.create_subprocess_exec (NOT shell=True) to prevent command injection.
        stdin_input is passed via pipe, not command line arguments.
        Secrets are redacted in logs but NOT in return values - callers must handle sensitive data.
    """
    logger = get_logger_with_params()
    out_decoded: str = ""
    err_decoded: str = ""
    sub_process = None  # Initialize to None for finally block cleanup
    # Don't override caller-provided pipes - use setdefault to respect provided kwargs
    kwargs.setdefault("stdout", subprocess.PIPE)
    kwargs.setdefault("stderr", subprocess.PIPE)

    # Set up stdin pipe if input is provided
    if stdin_input is not None:
        kwargs.setdefault("stdin", subprocess.PIPE)

    # Redact sensitive data from command for logging
    logged_command = _redact_secrets(command, redact_secrets, mask_sensitive=mask_sensitive)

    try:
        logger.debug(f"{log_prefix} Running '{logged_command}' command")
        command_list = shlex.split(command)

        # Own session => own process group, so a timeout can kill the whole tree (fixes checks whose
        # pytest workers kept running after the check was reported failed)
        kwargs.setdefault("start_new_session", True)
        sub_process = await asyncio.create_subprocess_exec(
            *command_list,
            **kwargs,
        )
        if on_start is not None:
            on_start(sub_process.pid)

        # Prepare stdin (convert str to bytes if needed)
        stdin_bytes = None
        if stdin_input is not None:
            stdin_bytes = stdin_input.encode("utf-8") if isinstance(stdin_input, str) else stdin_input

        # Execute with optional timeout
        if timeout:
            # Read the pipes ourselves instead of via communicate(): a cancelled communicate()
            # discards what it already read, which is how a timed-out check lost the output that
            # might explain the hang. Appending to these sinks keeps it.
            out_chunks: list[bytes] = []
            err_chunks: list[bytes] = []
            readers = [
                asyncio.create_task(_drain(sub_process.stdout, out_chunks)),
                asyncio.create_task(_drain(sub_process.stderr, err_chunks)),
            ]
            try:
                if stdin_bytes is not None and sub_process.stdin is not None:
                    sub_process.stdin.write(stdin_bytes)
                    await sub_process.stdin.drain()
                    sub_process.stdin.close()
                await asyncio.wait_for(_wait_for_process_exit(sub_process), timeout=timeout)
            except TimeoutError:
                logger.error(f"{log_prefix} Command '{logged_command}' timed out after {timeout}s")
                _kill_process_tree(sub_process)
                # Descendants are gone, so the pipes reach EOF and the readers return promptly;
                # the deadline is only a backstop against a pipe that escapes the process group.
                await asyncio.wait(readers, timeout=PIPE_DRAIN_GRACE_SECONDS)
                for reader in readers:
                    reader.cancel()
                await asyncio.gather(*readers, return_exceptions=True)
                out_decoded = b"".join(out_chunks).decode(errors="ignore")
                err_decoded = b"".join(err_chunks).decode(errors="ignore")
                return False, out_decoded, f"{err_decoded}\nCommand timed out after {timeout}s"
            # The command exited, but a background descendant can still hold stdout/stderr open, in
            # which case the readers never see EOF and the check would hang before reporting its
            # conclusion. Bound the drain and keep what already arrived.
            try:
                await asyncio.wait_for(asyncio.gather(*readers), timeout=PIPE_DRAIN_GRACE_SECONDS)
            except TimeoutError:
                logger.warning(
                    f"{log_prefix} '{logged_command}' exited but a descendant keeps its output open; "
                    f"returning {sum(len(chunk) for chunk in out_chunks)} stdout / "
                    f"{sum(len(chunk) for chunk in err_chunks)} stderr bytes already read"
                )
                _kill_process_tree(sub_process)
                for reader in readers:
                    reader.cancel()
                await asyncio.gather(*readers, return_exceptions=True)
            stdout = b"".join(out_chunks)
            stderr = b"".join(err_chunks)
        else:
            stdout, stderr = await sub_process.communicate(input=stdin_bytes)
        # Ensure we always have strings, never None or bytes
        out_decoded = stdout.decode(errors="ignore") if isinstance(stdout, bytes) else (stdout or "")
        err_decoded = stderr.decode(errors="ignore") if isinstance(stderr, bytes) else (stderr or "")

        # Redact secrets ONLY for logging, keep original for return value
        # Callers may need to parse unredacted output
        out_redacted = _redact_secrets(out_decoded, redact_secrets, mask_sensitive=mask_sensitive)
        err_redacted = _redact_secrets(err_decoded, redact_secrets, mask_sensitive=mask_sensitive)

        # Truncate output for error messages to prevent log explosion (logging only)
        truncated_out = _truncate_output(out_redacted)
        truncated_err = _truncate_output(err_redacted)

        error_msg = (
            f"{log_prefix} Failed to run '{logged_command}'. "
            f"rc: {sub_process.returncode}, out: {truncated_out}, error: {truncated_err}"
        )

        log_fn = logger.error if log_error else logger.debug

        if sub_process.returncode != 0:
            log_fn(error_msg)
            return False, out_decoded, err_decoded

        # From this point and onwards we are guaranteed that sub_process.returncode == 0
        if err_decoded and verify_stderr:
            log_fn(error_msg)
            return False, out_decoded, err_decoded

        return True, out_decoded, err_decoded

    except asyncio.CancelledError:
        logger.debug(f"{log_prefix} Command '{logged_command}' cancelled")
        # The finally block only kills the direct child, leaving its process group (podman, pytest
        # workers) running against a worktree nobody waits for. Kill the tree, then re-raise.
        if sub_process:
            _kill_process_tree(sub_process)
        # Re-raise after finally block cleanup (prevents zombies on cancellation)
        raise
    except (OSError, subprocess.SubprocessError, ValueError):
        logger.exception(f"{log_prefix} Failed to run '{logged_command}' command")
        return False, out_decoded, err_decoded
    finally:
        # CRITICAL RACE CONDITION FIX:
        #
        # Original Bug: Zombies created when checking `if returncode is None` before wait()
        # Root Cause: Event loop's child watcher can set returncode AFTER check but BEFORE wait()
        # Result: wait() skipped → zombie process never reaped
        #
        # Solution: ALWAYS call wait() regardless of returncode
        # Why This Works:
        #   - wait() is idempotent - calling on already-reaped process is safe
        #   - wait() is the ONLY API that guarantees zombie reaping
        #   - Even if returncode is set, we MUST call wait() to cleanup OS resources
        #
        # Defense in Depth:
        #   - ALWAYS try to kill() (may fail if already dead - that's OK via ProcessLookupError)
        #   - ALWAYS call wait() (may raise ProcessLookupError if already reaped - that's OK)
        #   - Handle expected exceptions (ProcessLookupError = already reaped = success)
        #   - Re-raise CancelledError (don't suppress task cancellation)
        #   - Log critical failures (unexpected exceptions = potential zombie)

        if sub_process:
            # Always try to kill - don't check returncode (racy!)
            try:
                sub_process.kill()
            except ProcessLookupError:
                pass  # Already dead - this is OK
            except Exception:
                logger.debug(f"{log_prefix} Exception while killing process")

            # ALWAYS wait - this is the ONLY way to guarantee zombie reaping
            try:
                await sub_process.wait()
            except ProcessLookupError:
                # Process was already reaped (e.g., by event loop child watcher) - this is OK
                pass
            except asyncio.CancelledError:
                # Don't suppress cancellation - cleanup is done, now propagate cancellation
                raise
            except Exception:
                # Genuinely critical - wait() failed for unknown reason
                logger.exception(f"{log_prefix} CRITICAL: Failed to wait for subprocess - potential zombie")
            finally:
                if on_finish is not None:
                    on_finish(sub_process.pid)


class TokenProbe(NamedTuple):
    """Result of probing a token with a real request.

    ``remaining``/``limit`` come from the ``X-RateLimit-Remaining``/``X-RateLimit-Limit``
    response headers, not from ``GET /rate_limit``: that endpoint is itself free and can
    advertise a full budget GitHub is not enforcing for this credential (verified against
    production - ``GET /user`` 403'd at 0/5000 while ``GET /rate_limit`` reported 5000/5000).

    ``probed_at`` is used only to tell whether another caller refreshed the entry while
    this one waited for the per-token lock. It is never a cache expiry: a budget is only
    ever valid for the moment it was read.
    """

    login: str
    remaining: int
    limit: int
    # Informational only - defaulted so tests can build a probe without inventing a
    # timestamp. Real probes always stamp it via time.time().
    probed_at: float = 0.0
    user_id: int = 0


_token_probe_cache: dict[str, TokenProbe] = {}
_token_probe_locks: dict[str, threading.Lock] = {}
_token_probe_lock = threading.Lock()


def get_github_client(token: str) -> github.Github:
    """Build a Github client that fails fast instead of sleeping on rate limits.

    The default ``GithubRetry`` treats a rate-limit 403 as a primary limit and sleeps
    until ``X-RateLimit-Reset`` - measured at 241s inside a single ``get_user()`` call,
    inside the ``asyncio.to_thread`` worker. ``max_rate_limit_wait=0`` makes it raise, so
    callers can skip the token and try the next one immediately.
    """
    return github.Github(auth=github.Auth.Token(token), retry=github.GithubRetry(max_rate_limit_wait=0))


def cached_token_probe(token: str) -> TokenProbe | None:
    """Return the last known probe for *token*, for ranking and logging only.

    Never use this to decide whether a token is usable - the budget it records can
    describe a window that later webhooks have already spent.
    """
    with _token_probe_lock:
        return _token_probe_cache.get(token)


def validate_token(api: github.Github, token: str, logger: Logger, log_prefix: str) -> str:
    """Confirm *token* is usable right now and return its login, without spending core budget.

    Two checks, because neither alone is sufficient:

    1. **Validity** - ``GET /rate_limit`` authenticates the token, answering 401 as soon as it
       is revoked or invalid (verified against a deliberately bad credential), and GitHub does
       not charge it against the core rate limit. So this is a genuinely current check for
       free, where ``GET /user`` costs one core request per token per webhook.
    2. **Remaining budget** - ``GET /rate_limit`` answers 200 even for a token that is out of
       core budget, so it cannot be trusted to reject an exhausted token. The budget comes
       from the probe cache instead. That is fresh here: ``get_api_with_highest_rate_limit()``
       probes every configured token earlier in the same ``GithubWebhook.__init__``, so this
       read reflects a real response made moments earlier rather than a stale ranking.

    An exhausted token is excluded so it cannot contribute a login to the auto-verified and
    trusted-committer lists.

    Args:
        api: Github client for this token
        token: the token itself, used as the cache key
        logger: Logger instance used for retry warnings
        log_prefix: Prefix prepended to retry warnings

    Returns:
        str: the login for this token

    Raises:
        GithubException: the token is invalid, revoked or out of rate limit
    """
    github_api_call_sync(api.get_rate_limit, logger=logger, log_prefix=log_prefix)

    known = cached_token_probe(token)
    if known is None:
        # No probe on record - first sighting, or called outside token selection. One real
        # request to establish both the login and the budget.
        return probe_token(api, token, logger=logger, log_prefix=log_prefix).login

    if known.remaining <= 0:
        raise GithubException(403, {"message": "API rate limit exceeded for this token"}, None)

    # The login cannot change for a given token, and validity was just re-confirmed above.
    return known.login


def probe_token(api: github.Github, token: str, logger: Logger, log_prefix: str, use_retry: bool = True) -> TokenProbe:
    """Read a token's login and enforced core budget from a real request.

    Always issues a request unless another caller completed one while this caller was
    waiting for the per-token lock, so the value is current enough to act on: a cached
    budget could describe a window that earlier webhooks already spent, and a cached
    login would be treated as proof that a since-revoked token is still usable.
    Concurrent callers for the same token share a single request.

    Retry backoff is deliberately kept *outside* the per-token lock. Holding that lock
    across ``github_api_call_sync`` would serialize every other caller behind this
    token's full backoff (2+4+8+16s), so one failing token stalls all webhooks.

    Args:
        api: Github client for this token
        token: the token itself, used as the cache key
        logger: Logger instance used for retry warnings
        log_prefix: Prefix prepended to retry warnings
        use_retry: retry transient failures. Token selection passes ``False``: it probes
            every configured token in turn, and a token having a bad moment would otherwise
            hold a constructor worker through the full 2+4+8+16s backoff after a healthy
            token had already been found. Skipping it for one webhook is cheap; blocking the
            queue is not.

    Returns:
        TokenProbe: login, remaining and limit as reported by GitHub

    Raises:
        GithubException: the token is invalid, revoked or out of rate limit
    """
    with _token_probe_lock:
        per_token_lock = _token_probe_locks.setdefault(token, threading.Lock())
        observed = _token_probe_cache.get(token)

    def _single_request() -> TokenProbe:
        with per_token_lock:
            # Another caller may have refreshed this token while we waited for the lock.
            current = _token_probe_cache.get(token)
            if current is not None and current is not observed:
                return current

            # Github.get_user() is LAZY - it issues no request and leaves rate_limiting at
            # PyGithub's default (5000, 5000). Reading it here returned that default for
            # every token, every webhook, so selection always saw a 5000/5000 tie and the
            # first configured token always won. Touching .login first materialises the
            # request and populates rate_limiting with the real enforced budget.
            user = api.get_user()
            login = user.login
            raw_id = getattr(user, "id", 0)
            user_id = raw_id if isinstance(raw_id, int) and not isinstance(raw_id, bool) else 0
            remaining, limit = api.rate_limiting
            probe = TokenProbe(
                login=login,
                remaining=remaining,
                limit=limit,
                probed_at=time.monotonic(),
                user_id=user_id,
            )

            with _token_probe_lock:
                _token_probe_cache[token] = probe

            return probe

    try:
        return github_api_call_sync(
            _single_request,
            logger=logger,
            log_prefix=log_prefix,
            max_retries=_MAX_RETRIES if use_retry else 0,
        )
    except (GithubException, *TRANSIENT_API_ERRORS):
        # Correct the ranking: a token that just failed must not keep the top slot in the
        # candidate order, or every webhook keeps trying it first until the entry ages out.
        # Only drop the snapshot our ordering was based on, never a fresher one.
        with _token_probe_lock:
            if _token_probe_cache.get(token) is observed:
                _token_probe_cache.pop(token, None)

        raise


def get_apis_and_tokes_from_config(config: Config) -> list[tuple[github.Github, str]]:
    apis_and_tokens: list[tuple[github.Github, str]] = []
    # Guard against None tokens from config - default to empty list
    tokens = config.get_value(value="github-tokens") or []

    for _token in tokens:
        apis_and_tokens.append((get_github_client(_token), _token))

    return apis_and_tokens


def get_api_with_highest_rate_limit(config: Config, repository_name: str = "") -> tuple[github.Github, str, TokenProbe]:
    """
    Get API with the highest rate limit

    Args:
        config (Config): Config object
        repository_name (str, optional): Repository name, if provided try to get token set in config repository section.

    Returns:
        tuple: ``(api, token, probe)``. The probe carries the login AND the budget that
            decided the selection, so callers never re-read the shared probe cache.
    """
    logger = get_logger_with_params()

    api: github.Github | None = None
    token: str = ""
    selected: TokenProbe | None = None

    # Concurrent webhooks interleave these lines, and a rate-limit trace is useless if you
    # cannot tell which delivery produced which number. The webhook context is a ContextVar
    # set before GithubWebhook is constructed, so the delivery id is already available here -
    # no parameter threaded through the constructor.
    ctx = get_context()
    delivery_id = ctx.hook_id if ctx else ""

    msg = "Get API and tokens"
    if repository_name:
        msg += f" for repository {repository_name}"
    if delivery_id:
        msg += f" [{delivery_id}]"

    logger.debug(msg)

    apis_and_tokens = get_apis_and_tokes_from_config(config=config)
    logger.debug(f"Checking {len(apis_and_tokens)} API(s) for highest rate limit")

    # Short-circuit: single token doesn't need rate limit comparison
    if len(apis_and_tokens) == 1:
        _api, _token = apis_and_tokens[0]

        try:
            probe = probe_token(_api, _token, logger=logger, log_prefix=msg)
        except GithubException as ex:
            raise NoApiTokenError(f"Single configured token is invalid: {ex}") from ex

        log_rate_limit(remaining=probe.remaining, limit=probe.limit, api_user=probe.login, log_prefix=msg)

        logger.info(f"API user {probe.login} selected (single API configured)")
        return _api, _token, probe

    # Probe every configured token and select the one with the most calls left. All probes
    # are fresh: a cached budget can describe a window that earlier webhooks already spent,
    # so it cannot decide which token to use. A token that cannot be probed right now
    # (exhausted, revoked, transient failure) is skipped rather than selected, so one bad
    # token never takes the whole webhook down.
    #
    # Probes are single-attempt here. This loop runs inside the webhook constructor, which
    # the app limits to four workers; retrying one token's transient failure would park a
    # worker for ~30s after another token had already proved usable. Candidates that respond
    # are still all compared fresh.
    for _api, _token in apis_and_tokens:
        try:
            probe = probe_token(_api, _token, logger=logger, log_prefix=msg, use_retry=False)
        except (GithubException, *TRANSIENT_API_ERRORS) as ex:
            # GithubException covers rate-limit/revoked/404; the transport errors cover a
            # network blip. Selection probes single-attempt, so without the second group a
            # single connection failure would escape and end construction for a delivery the
            # endpoint has already acknowledged, even when another token is healthy.
            # No part of the credential, not even a prefix: "API <prefix>" matches none of
            # the masking keywords, so nothing downstream would redact what we put here.
            # Also avoids the word "token", which the keyword layer would redact here and
            # turn this operator-facing message into nonsense.
            logger.warning(f"Failed to probe one configured API credential, skipping. {ex}")
            continue

        log_rate_limit(remaining=probe.remaining, limit=probe.limit, api_user=probe.login, log_prefix=msg)

        if probe.remaining <= 0:
            # Out of budget. It answered the probe, so it could win on "only one that
            # responded" - but every later call with this client would 403, so the webhook
            # would fail anyway, just more slowly and more confusingly.
            logger.warning(f"API user {probe.login} has no rate limit remaining, skipping")
            continue

        if selected is None or probe.remaining > selected.remaining:
            api, token, selected = _api, _token, probe
            logger.debug(f"API user {probe.login} has higher rate limit ({probe.remaining}), updating selection")

    if api is None or selected is None:
        raise NoApiTokenError("Failed to get API with highest rate limit")

    logger.info(f"{msg} API user {selected.login} selected with highest rate limit: {selected.remaining}")
    # Return the probe itself, not just its login: callers must not re-read the
    # process-wide probe cache, which another concurrent constructor may have
    # refreshed for the same token between selection and use.
    return api, token, selected


def log_rate_limit(remaining: int, limit: int, api_user: str, log_prefix: str = "") -> None:
    """Log a token's core budget as reported by GitHub on a real request.

    ``log_prefix`` carries the delivery id so concurrent webhooks can be told apart.
    """
    logger = get_logger_with_params()

    msg = f"[{api_user}] API rate limit: {remaining} of {limit}"
    line = f"{log_prefix} {msg}" if log_prefix else msg
    if remaining < 700:
        logger.warning(line)
    else:
        logger.debug(line)


def get_future_results(futures: list[Future[Any]]) -> None:
    """
    Process futures from repository configuration tasks.

    Args:
        futures: List of futures that return (success, message, logger_func) tuples

    Notes:
        Continues processing on exceptions to handle partial failures gracefully.
        Worker threads may crash on archived repositories or API permission issues.
    """
    logger = get_logger_with_params()

    for result in as_completed(futures):
        try:
            # CRITICAL FIX: Calling result.result() will raise exception if one exists
            # This gives us proper exception context for logger.exception()
            _, message, logger_func = result.result()
            logger_func(message)
        except Exception as ex:
            # Proper exception context - logger.exception() can capture traceback. The error text is
            # part of the message because the future carries no repository identity: without it the
            # log says only that something crashed.
            logger.exception(
                f"Repository configuration crashed ({type(ex).__name__}: {ex}). "
                "Check for archived repositories or API permission issues."
            )


def get_repository_color_for_log_prefix(repository_name: str, data_dir: str) -> str:
    """
    Get a consistent color for repository name in log prefixes.

    Args:
        repository_name: Repository name to get color for
        data_dir: Directory to store color mappings

    Returns:
        Colored repository name string
    """

    def _get_random_color(_colors: list[str], _json: dict[str, str]) -> str:
        color = random.choice(_colors)
        _json[repository_name] = color
        if _selected := cs(repository_name, color).render():
            return _selected
        return repository_name

    _all_colors: list[str] = []
    color_json: dict[str, str]
    _colors_to_exclude = ("blue", "white", "black", "grey")
    color_file: str = os.path.join(data_dir, "log-colors.json")

    for _color_name in cs.colors.values():
        _cname = _color_name["name"]
        if _cname.lower() in _colors_to_exclude:
            continue
        _all_colors.append(_cname)

    try:
        with open(color_file) as fd:
            color_json = json.load(fd)
    except Exception:
        color_json = {}

    if color := color_json.get(repository_name, ""):
        _cs_object = cs(repository_name, color)
        if cs.find_color(_cs_object):
            _str_color = _cs_object.render()
        else:
            _str_color = _get_random_color(_colors=_all_colors, _json=color_json)
    else:
        _str_color = _get_random_color(_colors=_all_colors, _json=color_json)

    with open(color_file, "w") as fd:
        json.dump(color_json, fd)

    if _str_color:
        _str_color = _str_color.replace("\x1b", "\033")
        return _str_color
    return repository_name


def prepare_log_prefix(
    event_type: str,
    delivery_id: str,
    repository_name: str | None = None,
    api_user: str | None = None,
    pr_number: int | None = None,
    data_dir: str | None = None,
) -> str:
    """
    Prepare standardized log prefix for consistent formatting across webhook processing.

    Args:
        event_type: GitHub event type (e.g., 'pull_request', 'check_run')
        delivery_id: GitHub delivery ID (x-github-delivery header)
        repository_name: Repository name for color coding (optional)
        api_user: API user for the request (optional)
        pr_number: Pull request number if applicable (optional)
        data_dir: Directory for storing color mappings (optional, defaults to /tmp)

    Returns:
        Formatted log prefix string
    """
    if repository_name and data_dir:
        repository_color = get_repository_color_for_log_prefix(repository_name, data_dir)
    else:
        repository_color = repository_name or ""

    # Build prefix components (sanitize to prevent log injection)
    components = [_sanitize_log_value(event_type), _sanitize_log_value(delivery_id)]
    if api_user:
        components.append(_sanitize_log_value(api_user))

    prefix = f"{repository_color} [{']['.join(components)}]"

    if pr_number:
        prefix += f"[PR {pr_number}]"

    return prefix + ":"


@contextlib.asynccontextmanager
async def git_worktree_checkout(
    repo_dir: str,
    checkout: str,
    log_prefix: str,
    mask_sensitive: bool = True,
    on_start: Callable[[int], None] | None = None,
    on_finish: Callable[[int], None] | None = None,
    timeout: int | None = None,
) -> AsyncGenerator[tuple[bool, str, str, str]]:
    """Create git worktree for isolated checkout operations.

    Creates a temporary worktree from existing cloned repository, allowing
    multiple handlers to work with different checkouts simultaneously.

    Args:
        repo_dir: Path to cloned git repository
        checkout: Branch, tag, or commit to checkout
        log_prefix: Logging prefix
        mask_sensitive: Whether to mask sensitive data in logs
        on_start: Optional callback invoked with subprocess PID once worktree add starts
        on_finish: Optional callback invoked with subprocess PID after worktree add finishes
        timeout: Optional timeout in seconds for the worktree add command

    Yields:
        tuple: (success: bool, worktree_path: str, stdout: str, stderr: str)

    Example:
        async with git_worktree_checkout(repo_dir, "origin/pr/123", log_prefix) as (success, path, out, err):
            if success:
                # Use path for operations
                await run_command(f"pytest {path}/tests")
    """
    worktree_path = f"{repo_dir}-worktree-{uuid4()}"
    result: tuple[bool, str, str, str] = (False, "", "", "")

    try:
        # Create worktree
        rc, out, err = await run_command(
            command=f"git -C {repo_dir} worktree add {worktree_path} {checkout}",
            log_prefix=log_prefix,
            mask_sensitive=mask_sensitive,
            on_start=on_start,
            on_finish=on_finish,
            timeout=timeout,
        )

        if rc:
            result = (True, worktree_path, out, err)
        else:
            result = (False, worktree_path, out, err)

        yield result

    finally:
        # Cleanup: Remove worktree
        if os.path.exists(worktree_path):
            try:
                # Remove worktree from git
                await run_command(
                    command=f"git -C {repo_dir} worktree remove {worktree_path} --force",
                    log_prefix=log_prefix,
                    mask_sensitive=mask_sensitive,
                )
            except Exception:
                # Fallback: Force delete directory if git command fails
                shutil.rmtree(worktree_path, ignore_errors=True)
