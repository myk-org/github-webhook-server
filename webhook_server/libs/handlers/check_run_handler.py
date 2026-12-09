import asyncio
import contextlib
import errno
import fcntl
import hashlib
import hmac
import os
import re
import stat
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, NotRequired, TypedDict

from github.CheckRun import CheckRun
from github.CommitStatus import CommitStatus
from github.PullRequest import PullRequest
from github.Repository import Repository

from webhook_server.libs.handlers.labels_handler import LabelsHandler
from webhook_server.libs.handlers.owners_files_handler import OwnersFileHandler
from webhook_server.utils.constants import (
    AUTOMERGE_LABEL_STR,
    BUILD_CONTAINER_STR,
    CAN_BE_MERGED_STR,
    CONVENTIONAL_TITLE_STR,
    FAILURE_STR,
    IN_PROGRESS_STR,
    MANUAL_MERGE_CHECK_RUN_EXTERNAL_ID,
    PYTHON_MODULE_INSTALL_STR,
    QUEUED_STR,
    SECURITY_COMMITTER_IDENTITY_STR,
    SECURITY_SUSPICIOUS_PATHS_STR,
    SUCCESS_STR,
    TOX_STR,
    VERIFIED_LABEL_STR,
)
from webhook_server.utils.github_retry import (
    ThreadInFlightTracker,
    bind_thread_tracker,
    github_api_call,
    reset_thread_tracker,
)
from webhook_server.utils.helpers import strip_ansi_codes

if TYPE_CHECKING:
    from github.BranchProtection import BranchProtection

    from webhook_server.libs.github_api import GithubWebhook
    from webhook_server.utils.context import WebhookContext


# GitHub caps output.text and output.summary at 65535 UTF-8 *bytes* and silently drops
# whatever exceeds it. Characters are not bytes: a log with a single 3-byte glyph in it
# is 2 bytes over budget at 65534 characters, which is how the end of a failing tox run
# (and the closing code fence) used to disappear. Budget in bytes, with room to spare.
MAX_OUTPUT_BYTES = 65_400
SUMMARY_MAX_BYTES = 6_000
SUMMARY_TAIL_LINES = 25
# One pathological line - a 40000-glyph assertion message, a minified bundle - used to eat the
# whole byte budget and push the failure identification out of the window. No single line may
# take more than this, so the budget is spent on the log instead of on one blob.
MAX_LINE_CHARS = 2_000
ERROR_SECTION_MAX_BYTES = 28_000
# Omission markers and the blank lines around them are written to GitHub but are not source output,
# so the budget has to hold room for them or the payload lands over the byte limit.
MARKER_RESERVE_BYTES = 300
# Failure anchors, most definitive first. `_error_start` uses the first tier that matches anywhere in
# the log, so a section header never loses to an earlier generic 'error:' line, and a later generic
# line never supersedes an earlier custom-check verdict.
SECTION_ERROR_ANCHORS = ("==== FAILURES ====", "==== ERRORS ====")
TRACEBACK_ANCHORS = ("Traceback (most recent call last):",)
# A custom check has no section header; it prints a verdict, usually after its explanation, which is
# why these matches back up over the preceding lines.
VERDICT_ANCHORS = ("FAILED ", "ERROR ")
GENERIC_ERROR_ANCHORS = ("error:", "Error:", "ERROR:")
ERROR_ANCHOR_TIERS = (SECTION_ERROR_ANCHORS, TRACEBACK_ANCHORS, VERDICT_ANCHORS, GENERIC_ERROR_ANCHORS)
# How far a verdict-line anchor reaches back for the explanation that precedes it.
VERDICT_CONTEXT_LINES = 30
# A required check is satisfied only by these conclusions; every other value — including an
# unfamiliar one such as `stale` — blocks the merge. A missing conclusion is blocking too.
NON_BLOCKING_CHECK_CONCLUSIONS: Final[frozenset[str]] = frozenset({
    SUCCESS_STR,
    "neutral",
    "skipped",
})
# The list of what failed, sitting near the end of a pytest log. Kept as a block so hundreds of
# failures stay countable instead of being cut in the middle by a byte-counted tail.
FAILED_LIST_ANCHOR = "=== short test summary info ==="
# pytest/pox count line, e.g. '===== 400 failed, 16 passed, 16 warnings in 2.51s ====='
_VERDICT_COUNT_RE = re.compile(r"\b\d+ (?:failed|error|passed)")


def _tail_bytes(text: str, max_bytes: int) -> tuple[str, int]:
    """Keep the last max_bytes of UTF-8 encoded text.

    Args:
        text: Text to truncate.
        max_bytes: UTF-8 byte budget.

    Returns:
        Tuple of (tail of text within budget, number of source bytes dropped).
    """
    encoded = text.encode()
    if len(encoded) <= max_bytes:
        return text, 0
    return encoded[-max_bytes:].decode(errors="ignore"), len(encoded) - max_bytes


def _fence(text: str, char: str) -> str:
    """Return a code fence that the content cannot close.

    Args:
        text: Content that will be fenced.
        char: Fence character, '`' or '~'.

    Returns:
        A run of char longer than any run already present in the content.
    """
    longest = max((len(run) for run in re.findall(re.escape(char) + "+", text)), default=0)
    return char * max(3, longest + 1)


def _head_bytes(text: str, max_bytes: int) -> tuple[str, int]:
    """Fit text into max_bytes keeping only its head.

    Used for the failure section: its tail necessarily overlaps the tail of the log that is kept
    alongside it, so keeping it here would spend budget printing the same bytes twice.

    Args:
        text: Text to fit.
        max_bytes: UTF-8 byte budget.

    Returns:
        Tuple of (head of text within budget with a marker naming the cut, number of source bytes
        kept - the marker itself is not source output and must not count as retained).
    """
    encoded = text.encode()
    if len(encoded) <= max_bytes:
        return text, len(encoded)
    marker = f"\n...[failure section truncated: {len(encoded) - max_bytes} bytes]...\n"
    available = max_bytes - len(marker.encode())
    return encoded[:available].decode(errors="ignore") + marker, available


def _cap_long_lines(text: str, max_chars: int = MAX_LINE_CHARS) -> str:
    """Collapse individual lines that are longer than max_chars, keeping their ends.

    Args:
        text: Log text.
        max_chars: Longest line to keep intact.

    Returns:
        Text where no line exceeds max_chars, each collapsed line marked in place.
    """
    lines: list[str] = []
    for line in text.splitlines():
        if len(line) > max_chars:
            head = max_chars // 2
            tail = max_chars - head
            lines.append(f"{line[:head]}...[line {len(line)} chars]...{line[-tail:]}")
        else:
            lines.append(line)
    return "\n".join(lines)


def _context_start(text: str, offset: int, lines_back: int) -> int:
    """Move an anchor offset back over the lines that explain it.

    Args:
        text: Log text.
        offset: Offset of the anchor line.
        lines_back: Maximum number of lines to reach back.

    Returns:
        Offset of the first line of the explanation block, stopping at a blank line so an unrelated
        earlier section is not pulled in.
    """
    head = text[:offset]
    lines = head.splitlines(keepends=True)
    start = len(lines)
    while start > 0 and len(lines) - start < lines_back:
        previous = lines[start - 1]
        if not previous.strip():
            break
        start -= 1
    return sum(len(line) for line in lines[:start])


def _error_start(text: str) -> int | None:
    """Return the character offset where the failure starts.

    Args:
        text: Log text.

    Returns:
        Offset of the failure block, or None when no marker is present. Tiers are tried from most to
        least definitive, and the earliest match within the winning tier is used. A verdict line
        reaches back over the explanation that precedes it.
    """
    for anchors in ERROR_ANCHOR_TIERS:
        offset = 0
        for line in text.splitlines(keepends=True):
            if any(anchor in line for anchor in anchors):
                if anchors is VERDICT_ANCHORS:
                    return _context_start(text, offset, VERDICT_CONTEXT_LINES)
                return offset
            offset += len(line)
    return None


def _failed_list_start(text: str, max_bytes: int) -> int | None:
    """Return the offset of the earliest failed-test list whose suffix fits the budget.

    Custom checks and multi-environment runs can emit several summaries; taking the last one threw
    away earlier lists even when keeping all of them would have fitted.

    Args:
        text: Log text.
        max_bytes: Byte budget for everything from the chosen offset to the end of the log.

    Returns:
        Offset of the earliest summary block whose suffix fits, or None when no block fits.
    """
    offsets: list[int] = []
    offset = 0
    for line in text.splitlines(keepends=True):
        if FAILED_LIST_ANCHOR in line:
            offsets.append(offset)
        offset += len(line)
    for candidate in offsets:
        if len(text[candidate:].encode()) <= max_bytes:
            return candidate
    return None


def _error_section(text: str, max_bytes: int) -> str:
    """Extract the part of a log that identifies the failure.

    Args:
        text: Log text.
        max_bytes: Byte budget for the extracted section.

    Returns:
        Text from the first failure anchor to the end of the log, head-capped, or "" when the
        log contains no recognised failure marker. When the failure section is itself larger than
        the budget only its head survives - its tail is the end of the log, which the caller keeps
        anyway - and the cut is named in place.
    """
    start = _error_start(text)
    if start is None:
        return ""
    return _head_bytes(text[start:], max_bytes)[0]


class CheckRunOutput(TypedDict, total=False):
    """TypedDict for check run output parameter."""

    title: str
    summary: str
    text: NotRequired[str | None]


class CheckRunHandler:
    def __init__(self, github_webhook: GithubWebhook, owners_file_handler: OwnersFileHandler | None = None):
        self.github_webhook = github_webhook
        self.ctx: WebhookContext | None = github_webhook.ctx
        self.owners_file_handler = owners_file_handler
        self.hook_data = self.github_webhook.hook_data
        self.logger = self.github_webhook.logger
        self.log_prefix: str = self.github_webhook.log_prefix
        self.repository: Repository = self.github_webhook.repository
        self._repository_private: bool | None = None
        # Branch protection caches are keyed by base branch ref: one handler instance can evaluate
        # several pull requests (e.g. the post-merge pass), and each base branch has its own rules
        self._branch_required_status_checks: dict[str, list[str]] = {}
        self._all_required_status_checks: dict[str, list[str]] = {}
        self._branch_protection: dict[str, BranchProtection] = {}
        self._branch_protection_requires_up_to_date: dict[str, bool | None] = {}
        if isinstance(self.owners_file_handler, OwnersFileHandler):
            self.labels_handler = LabelsHandler(
                github_webhook=self.github_webhook, owners_file_handler=self.owners_file_handler
            )

    def _get_pr_lock_path(self, pr_number: int, dirname: str) -> Path:
        """Return a per-PR lock file path inside ``<data_dir>/logs/<dirname>``."""
        # Place under logs/ because data_dir may be a host-owned/read-only mount while logs/ is guaranteed writable.
        lock_dir = Path(self.github_webhook.config.data_dir) / "logs" / dirname
        os.makedirs(lock_dir, mode=0o700, exist_ok=True)
        dir_stat = os.lstat(lock_dir)
        if not stat.S_ISDIR(dir_stat.st_mode):
            raise OSError(f"Merge lock directory is not a regular directory: {lock_dir}")
        secret_val = self.github_webhook.config.get_value("webhook-secret") or ""
        key = str(secret_val).encode()
        digest = hmac.new(
            key,
            f"{self.github_webhook.repository_full_name}:{pr_number}".encode(),
            hashlib.sha256,
        ).hexdigest()[:32]
        return lock_dir / f"{digest}.lock"

    def _get_automerge_lock_path(self, pr_number: int) -> Path:
        """Return a per-PR auto-merge lock file path inside the server data directory."""
        return self._get_pr_lock_path(pr_number=pr_number, dirname=".automerge-locks")

    def _get_manual_merge_lock_path(self, pr_number: int) -> Path:
        """Return a per-PR manual-merge lock file path inside the server data directory."""
        return self._get_pr_lock_path(pr_number=pr_number, dirname=".manual-merge-locks")

    async def acquire_manual_merge_lock(
        self, pr_number: int, *, timeout: float = 30.0, poll_interval: float = 0.2
    ) -> tuple[int | None, bool]:
        """Wait up to *timeout* seconds for the per-PR manual-merge lock.

        Used by `/merge` (to serialize concurrent `/merge` calls and hold off auto-merge
        while `/merge` evaluates and merges) and by auto-merge (to wait for an active
        `/merge` to finish before checking `pull_request.merged`).

        Returns:
            Tuple of ``(lock_fd, waited)``. ``lock_fd`` is ``None`` when the lock remained
            busy until *timeout* expired; ``waited`` is ``True`` if at least one retry
            sleep occurred.
        """
        lock_path = self._get_manual_merge_lock_path(pr_number=pr_number)
        lock_fd = self._acquire_automerge_lock(lock_path)
        if lock_fd is not None:
            return lock_fd, False

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            await asyncio.sleep(poll_interval)
            lock_fd = self._acquire_automerge_lock(lock_path)
            if lock_fd is not None:
                return lock_fd, True
        return None, True

    def release_manual_merge_lock(self, lock_fd: int) -> None:
        """Release a manual-merge lock acquired by `acquire_manual_merge_lock`."""
        self._release_automerge_lock(lock_fd)

    @staticmethod
    def _acquire_automerge_lock(lock_path: Path | str) -> int | None:
        """Take the auto-merge lock without blocking; None means another worker holds it."""
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(str(lock_path), flags, 0o600)
        try:
            file_stat = os.fstat(fd)
            if not stat.S_ISREG(file_stat.st_mode):
                raise OSError(f"Auto-merge lock path is not a regular file: {lock_path}")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as ex:
            with contextlib.suppress(OSError):
                os.close(fd)
            if ex.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                return None
            raise
        return fd

    @staticmethod
    def _release_automerge_lock(lock_fd: int) -> None:
        with contextlib.suppress(OSError):
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(lock_fd)

    def is_server_check_run(self, check_run: CheckRun) -> bool:
        """Return True if the check run was created by this server's GitHub App.

        Fails closed whenever the creating app or configured `github_app_id` cannot
        be verified so a foreign app or workflow job cannot spoof a server-owned check.
        """
        try:
            app = check_run.app
            github_app_id = self.github_webhook.github_app_id
            return app is not None and bool(github_app_id) and app.id == int(github_app_id)
        except (AttributeError, TypeError, ValueError):
            return False

    def latest_server_can_be_merged_conclusion(self) -> str | None:
        """Return the conclusion of the latest server-run can-be-merged check (plain value).

        Must be called through `github_api_call` so every PyGithub read below is covered
        by the retry policy. Picks the latest server-owned run by id independent of API
        ordering.
        """
        check_runs = list(self.github_webhook.last_commit.get_check_runs())
        server_runs = [
            _check_run
            for _check_run in check_runs
            if _check_run.name == CAN_BE_MERGED_STR and self.is_server_check_run(_check_run)
        ]
        latest_run = max(server_runs, key=lambda _check_run: _check_run.id, default=None)
        return latest_run.conclusion if latest_run is not None else None

    def server_owned_required_checks(self) -> set[str]:
        """Return the set of mandatory check names produced by this webhook server."""
        checks: set[str] = set()
        if self.github_webhook.tox:
            checks.add(TOX_STR)
        if self.github_webhook.verified_job:
            checks.add(VERIFIED_LABEL_STR)
        if self.github_webhook.build_and_push_container:
            checks.add(BUILD_CONTAINER_STR)
        if self.github_webhook.pypi:
            checks.add(PYTHON_MODULE_INSTALL_STR)
        if self.github_webhook.conventional_title:
            checks.add(CONVENTIONAL_TITLE_STR)
        for custom_check in self.github_webhook.custom_check_runs:
            if custom_check.get("mandatory", True):
                checks.add(custom_check["name"])
        if self.github_webhook.security_mandatory:
            if self.github_webhook.security_suspicious_paths:
                checks.add(SECURITY_SUSPICIOUS_PATHS_STR)
            if self.github_webhook.security_committer_identity_check:
                checks.add(SECURITY_COMMITTER_IDENTITY_STR)
        return checks

    async def process_pull_request_check_run_webhook_data(self, pull_request: PullRequest | None = None) -> bool:
        """Return True if check_if_can_be_merged need to run"""
        if self.ctx:
            self.ctx.start_step("check_run_handler")

        _check_run: dict[str, Any] = self.hook_data["check_run"]
        check_run_name: str = _check_run["name"]

        if self.hook_data.get("action", "") != "completed":
            self.logger.debug(
                f"{self.log_prefix} check run {check_run_name} action is "
                f"{self.hook_data.get('action', 'N/A')} and not completed, skipping"
            )
            if self.ctx:
                self.ctx.complete_step("check_run_handler")
            return False

        check_run_status: str = _check_run["status"]
        check_run_conclusion: str = _check_run["conclusion"]
        self.logger.debug(
            f"{self.log_prefix} processing check_run - Name: {check_run_name} "
            f"Status: {check_run_status} Conclusion: {check_run_conclusion}"
        )

        if check_run_name == CAN_BE_MERGED_STR:
            if _check_run.get("external_id") == MANUAL_MERGE_CHECK_RUN_EXTERNAL_ID:
                self.logger.debug(
                    f"{self.log_prefix} Skipping auto-merge for manual /merge {CAN_BE_MERGED_STR} check run"
                )
                if self.ctx:
                    self.ctx.complete_step("check_run_handler")
                return False
            if getattr(self, "labels_handler", None) and pull_request and check_run_conclusion == SUCCESS_STR:
                if await self.labels_handler.label_exists_in_pull_request(
                    label=AUTOMERGE_LABEL_STR, pull_request=pull_request
                ):
                    # Wait for any in-flight manual /merge BEFORE acquiring the auto-merge lock
                    # so a newer commit's green check_run webhook is not discarded as a duplicate
                    # while an older commit's auto-merge is waiting on /merge.
                    try:
                        manual_lock_fd, manual_waited = await self.acquire_manual_merge_lock(
                            pr_number=pull_request.number
                        )
                    except OSError:
                        self.logger.exception(
                            f"{self.log_prefix} Failed to acquire manual-merge lock for pull request "
                            f"#{pull_request.number}"
                        )
                        if self.ctx:
                            self.ctx.complete_step("check_run_handler")
                        return False

                    if manual_lock_fd is None:
                        self.logger.info(
                            f"{self.log_prefix} Manual /merge still in progress for pull request "
                            f"#{pull_request.number}, skipping auto-merge"
                        )
                        if self.ctx:
                            self.ctx.complete_step("check_run_handler")
                        return False

                    lock_fd: int | None = None

                    def _release_automerge_locks() -> None:
                        if lock_fd is not None:
                            self._release_automerge_lock(lock_fd)
                        self.release_manual_merge_lock(manual_lock_fd)

                    lock_tracker = ThreadInFlightTracker(_release_automerge_locks)
                    tracker_token = bind_thread_tracker(lock_tracker)
                    try:
                        try:
                            lock_path = self._get_automerge_lock_path(pr_number=pull_request.number)
                            lock_fd = self._acquire_automerge_lock(lock_path)
                        except OSError:
                            self.logger.exception(
                                f"{self.log_prefix} Failed to acquire auto-merge lock for pull request "
                                f"#{pull_request.number}"
                            )
                            if self.ctx:
                                self.ctx.complete_step("check_run_handler")
                            return False

                        if lock_fd is None:
                            self.logger.info(
                                f"{self.log_prefix} Auto-merge already in progress for pull request "
                                f"#{pull_request.number}, skipping"
                            )
                            if self.ctx:
                                self.ctx.complete_step("check_run_handler")
                            return False

                        try:
                            await github_api_call(pull_request.update, logger=self.logger, log_prefix=self.log_prefix)
                            if await github_api_call(
                                lambda: pull_request.merged, logger=self.logger, log_prefix=self.log_prefix
                            ):
                                self.logger.debug(
                                    f"{self.log_prefix} Pull request #{pull_request.number} already merged, "
                                    "skipping auto-merge"
                                )
                                if self.ctx:
                                    self.ctx.complete_step("check_run_handler")
                                return False

                            event_head_sha = _check_run.get("head_sha")
                            if manual_waited:
                                # State may have changed while waiting for the manual /merge lock:
                                # revalidate head SHA, automerge label, and latest server verdict.
                                if event_head_sha:
                                    current_head_sha = await github_api_call(
                                        lambda: pull_request.head.sha,
                                        logger=self.logger,
                                        log_prefix=self.log_prefix,
                                    )
                                    if current_head_sha != event_head_sha:
                                        self.logger.info(
                                            f"{self.log_prefix} Pull request #{pull_request.number} head moved "
                                            "while waiting for manual merge lock, skipping auto-merge"
                                        )
                                        if self.ctx:
                                            self.ctx.complete_step("check_run_handler")
                                        return False

                                if not await self.labels_handler.label_exists_in_pull_request(
                                    label=AUTOMERGE_LABEL_STR, pull_request=pull_request
                                ):
                                    self.logger.info(
                                        f"{self.log_prefix} {AUTOMERGE_LABEL_STR} label removed while waiting "
                                        f"for manual merge lock on PR #{pull_request.number}, skipping auto-merge"
                                    )
                                    if self.ctx:
                                        self.ctx.complete_step("check_run_handler")
                                    return False

                                latest_conclusion = await github_api_call(
                                    self.latest_server_can_be_merged_conclusion,
                                    logger=self.logger,
                                    log_prefix=self.log_prefix,
                                )
                                if latest_conclusion != SUCCESS_STR:
                                    self.logger.info(
                                        f"{self.log_prefix} Latest server {CAN_BE_MERGED_STR} conclusion is "
                                        f"{latest_conclusion!r} after waiting for manual merge lock on PR "
                                        f"#{pull_request.number}, skipping auto-merge"
                                    )
                                    if self.ctx:
                                        self.ctx.complete_step("check_run_handler")
                                    return False

                            # Pin to the event's head SHA when present so GitHub rejects with 409
                            # if a newer unverified commit was pushed before the merge lands.
                            merge_kwargs: dict[str, Any] = {"merge_method": "squash"}
                            if event_head_sha:
                                merge_kwargs["sha"] = event_head_sha
                            merge_status = await github_api_call(
                                pull_request.merge,
                                **merge_kwargs,
                                logger=self.logger,
                                log_prefix=self.log_prefix,
                            )
                            merged = bool(merge_status) and bool(
                                await github_api_call(
                                    lambda: merge_status.merged, logger=self.logger, log_prefix=self.log_prefix
                                )
                            )
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            self.logger.exception(
                                f"{self.log_prefix} Failed to auto-merge pull request #{pull_request.number}"
                            )
                            if self.ctx:
                                self.ctx.complete_step("check_run_handler")
                            return True

                        if not merged:
                            msg = (
                                "GitHub reported that auto-merge did not complete — "
                                "check the pull request state and re-run `/check-can-merge` or merge manually."
                            )
                            self.logger.warning(f"{self.log_prefix} {msg} (PR #{pull_request.number})")
                            try:
                                await github_api_call(
                                    pull_request.create_issue_comment,
                                    msg,
                                    logger=self.logger,
                                    log_prefix=self.log_prefix,
                                )
                            except asyncio.CancelledError:
                                raise
                            except Exception:
                                self.logger.exception(
                                    f"{self.log_prefix} Failed to post auto-merge failure comment for "
                                    f"pull request #{pull_request.number}"
                                )
                            if self.ctx:
                                self.ctx.complete_step("check_run_handler")
                            return False

                        self.logger.info(
                            f"{self.log_prefix} Successfully auto-merged pull request #{pull_request.number}"
                        )
                        try:
                            head_ref = await github_api_call(
                                lambda: pull_request.head.ref, logger=self.logger, log_prefix=self.log_prefix
                            )
                            base_ref = await github_api_call(
                                lambda: pull_request.base.ref, logger=self.logger, log_prefix=self.log_prefix
                            )
                            merge_msg = f"Successfully merged `{head_ref}` into `{base_ref}` ✅"
                            already_commented = await github_api_call(
                                lambda: any(c.body == merge_msg for c in pull_request.get_issue_comments()),
                                logger=self.logger,
                                log_prefix=self.log_prefix,
                            )
                            if not already_commented:
                                await github_api_call(
                                    pull_request.create_issue_comment,
                                    merge_msg,
                                    logger=self.logger,
                                    log_prefix=self.log_prefix,
                                )
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            self.logger.exception(
                                f"{self.log_prefix} Failed to post auto-merge comment for "
                                f"pull request #{pull_request.number}"
                            )

                        if self.ctx:
                            self.ctx.complete_step("check_run_handler")
                        return False
                    finally:
                        reset_thread_tracker(tracker_token)
                        lock_tracker.mark_caller_done()

            else:
                self.logger.debug(f"{self.log_prefix} check run is {CAN_BE_MERGED_STR}, skipping")
                if self.ctx:
                    self.ctx.complete_step("check_run_handler")
                return False

        if self.ctx:
            self.ctx.complete_step("check_run_handler")
        return True

    async def set_check_queued(self, name: str, output: CheckRunOutput | None = None) -> None:
        """Set check run to queued status.

        Generic method for setting any check run (built-in or custom) to queued status.

        Args:
            name: The name of the check run (e.g., TOX_STR, PRE_COMMIT_STR, or custom check name)
            output: Optional output dictionary with title, summary, and text fields
        """
        await self.set_check_run_status(check_run=name, status=QUEUED_STR, output=output)

    async def set_check_in_progress(self, name: str) -> None:
        """Set check run to in_progress status.

        Generic method for setting any check run (built-in or custom) to in_progress status.

        Args:
            name: The name of the check run (e.g., TOX_STR, PRE_COMMIT_STR, or custom check name)
        """
        await self.set_check_run_status(check_run=name, status=IN_PROGRESS_STR)

    async def set_check_success(
        self,
        name: str,
        output: CheckRunOutput | None = None,
        external_id: str | None = None,
    ) -> bool:
        """Set check run to success.

        Generic method for setting any check run (built-in or custom) to success status.

        Args:
            name: The name of the check run (e.g., TOX_STR, PRE_COMMIT_STR, or custom check name)
            output: Optional output dictionary with title, summary, and text fields
            external_id: Optional GitHub check run external_id tag

        Returns:
            True if the success check run write succeeded; False if the writer fell back to
            publishing a failure check run after a rejected success write.
        """
        if external_id is not None:
            return await self.set_check_run_status(
                check_run=name, conclusion=SUCCESS_STR, output=output, external_id=external_id
            )
        return await self.set_check_run_status(check_run=name, conclusion=SUCCESS_STR, output=output)

    async def set_check_failure(self, name: str, output: CheckRunOutput | None = None) -> None:
        """Set check run to failure.

        Generic method for setting any check run (built-in or custom) to failure status.

        Args:
            name: The name of the check run (e.g., TOX_STR, PRE_COMMIT_STR, or custom check name)
            output: Optional output dictionary with title, summary, and text fields
        """
        await self.set_check_run_status(check_run=name, conclusion=FAILURE_STR, output=output)

    async def set_check_run_status(
        self,
        check_run: str,
        status: str = "",
        conclusion: str = "",
        output: CheckRunOutput | None = None,
        external_id: str | None = None,
    ) -> bool:
        head_sha = self.github_webhook.last_commit.sha
        run_key = (head_sha, check_run)
        raw_locks = getattr(self.github_webhook, "_check_run_locks", None)
        lock_ctx: contextlib.AbstractAsyncContextManager[Any] = (
            raw_locks.setdefault(run_key, asyncio.Lock()) if isinstance(raw_locks, dict) else contextlib.nullcontext()
        )

        edit_kwargs: dict[str, Any] = {}

        if status:
            edit_kwargs["status"] = status

        if conclusion:
            edit_kwargs["conclusion"] = conclusion
            edit_kwargs["status"] = "completed"  # Explicitly set status when conclusion is provided

        if output:
            edit_kwargs["output"] = output

        if external_id is not None:
            edit_kwargs["external_id"] = external_id

        msg: str = f"{self.log_prefix} check run {check_run} status: {status or conclusion}"

        async with lock_ctx:
            raw_active = getattr(self.github_webhook, "active_check_runs", None)
            active_check_runs: dict[tuple[str, str], CheckRun] | None = (
                raw_active if isinstance(raw_active, dict) else None
            )
            existing = active_check_runs.get(run_key) if active_check_runs is not None else None

            try:
                self.logger.debug(
                    f"{self.log_prefix} Setting check run for {check_run}, status={status}, conclusion={conclusion}"
                )
                if existing is not None:
                    await github_api_call(
                        existing.edit,
                        **edit_kwargs,
                        logger=self.logger,
                        log_prefix=self.log_prefix,
                    )
                    if conclusion and active_check_runs is not None:
                        active_check_runs.pop(run_key, None)
                else:
                    created = await github_api_call(
                        self.github_webhook.repository_by_github_app.create_check_run,
                        name=check_run,
                        head_sha=head_sha,
                        **edit_kwargs,
                        logger=self.logger,
                        log_prefix=self.log_prefix,
                    )
                    if (
                        not conclusion
                        and created is not None
                        and callable(getattr(created, "edit", None))
                        and active_check_runs is not None
                    ):
                        active_check_runs[run_key] = created
                if conclusion in (SUCCESS_STR, IN_PROGRESS_STR):
                    self.logger.info(msg)
                return True

            except asyncio.CancelledError:
                raise  # Always re-raise CancelledError
            except Exception:
                self.logger.exception(f"{self.log_prefix} Failed to set check run status for {check_run}")
                fallback_kwargs: dict[str, Any] = {
                    **edit_kwargs,
                    "conclusion": FAILURE_STR,
                    "status": "completed",
                }
                # GitHub rejects a payload it does not like (most often oversized output). Retrying it
                # verbatim fails the same way and leaves the check stuck in progress with nothing
                # reported, so drop the detail and at least report the failure.
                rejected_output = fallback_kwargs.pop("output", None)
                if isinstance(rejected_output, dict):
                    # The summary is byte-limited by GitHub too, and it can be built from an arbitrary
                    # exception string, so cap it rather than resending whatever was rejected.
                    summary, _ = _tail_bytes(str(rejected_output.get("summary") or ""), SUMMARY_MAX_BYTES)
                    fallback_kwargs["output"] = {"title": rejected_output.get("title", check_run), "summary": summary}
                try:
                    if existing is not None:
                        await github_api_call(
                            existing.edit,
                            **fallback_kwargs,
                            logger=self.logger,
                            log_prefix=self.log_prefix,
                        )
                        if active_check_runs is not None:
                            active_check_runs.pop(run_key, None)
                    else:
                        await github_api_call(
                            self.github_webhook.repository_by_github_app.create_check_run,
                            name=check_run,
                            head_sha=head_sha,
                            **fallback_kwargs,
                            logger=self.logger,
                            log_prefix=self.log_prefix,
                        )
                except asyncio.CancelledError:
                    raise  # Always re-raise CancelledError
                except Exception as retry_error:
                    self.logger.exception(f"{self.log_prefix} Failed to report check run {check_run} as failed")
                    # Both attempts failed: the check will stay in_progress. Raising tells the caller
                    # that reporting failed instead of letting it return as if the status was sent.
                    raise retry_error
                return False

    def _redact_output(self, text: str) -> str:
        """Replace sensitive tokens, passwords, and credentials with *****."""
        _hased_str = "*****"

        pypi_config = self.github_webhook.pypi
        if isinstance(pypi_config, dict):
            pypi_token = pypi_config.get("token")
            if pypi_token:
                text = text.replace(pypi_token, _hased_str)

        if getattr(self.github_webhook, "container_repository_username", None):
            text = text.replace(self.github_webhook.container_repository_username, _hased_str)

        if getattr(self.github_webhook, "container_repository_password", None):
            text = text.replace(self.github_webhook.container_repository_password, _hased_str)

        if self.github_webhook.token:
            text = text.replace(self.github_webhook.token, _hased_str)

        return text

    def get_check_run_text(self, err: str, out: str) -> str:
        """Render the check log for output.text, within GitHub's 65535-byte limit.

        The failure comes first and everything after it follows, so a reader never has to scroll
        past thousands of passing lines to find what broke.

        Args:
            err: Command stderr.
            out: Command stdout.

        Returns:
            A fenced log excerpt no larger than GitHub accepts.
        """
        # Strip ANSI escape codes from output to prevent scrambled characters in GitHub UI.
        # Redact BEFORE truncation to prevent partial secret leaks at truncation boundaries.
        body = f"{strip_ansi_codes(err)}\n\n{strip_ansi_codes(out)}".strip()
        body = _cap_long_lines(self._redact_output(body))
        total_bytes = len(body.encode())
        # The fence is sized from the body, so it is known before the budget is spent and its own
        # bytes are reserved. Sizing it after the limit check pushed a near-limit payload over
        # GitHub's cap, and the rejection path turned that into a failed check with no text.
        fence = _fence(body, "`")
        # Reserve the fence (both ends) and the omission markers, which are not source output but do
        # count against GitHub's byte limit.
        budget = MAX_OUTPUT_BYTES - (2 * len(fence.encode()) + 2) - MARKER_RESERVE_BYTES

        if total_bytes <= budget:
            return self._redact_output(f"{fence}\n{body}\n{fence}")

        # Server logs keep the complete redacted output, because the GitHub payload carries only a
        # window of it and issue #1090 requires the full build output to survive somewhere. This is
        # an INFO record on purpose: the default log level is INFO, so a DEBUG-only dump is never
        # written and the oversized output would exist nowhere but in the truncated payload.
        self.logger.info(
            f"{self.log_prefix} Full check run output ({total_bytes} bytes, GitHub limit is "
            f"{MAX_OUTPUT_BYTES}), redacted:\n{fence}\n{body}\n{fence}"
        )

        error_start = _error_start(body)
        if error_start is not None:
            from_failure = body[error_start:]
            from_failure_bytes = len(from_failure.encode())
            if from_failure_bytes <= budget:
                # Everything from the failure onwards fits: anchor the window there instead of at
                # the end of the log, so the failure is the first thing on the page.
                dropped = total_bytes - from_failure_bytes
                self.logger.info(
                    f"{self.log_prefix} Check run output {total_bytes} bytes exceeds the GitHub limit; "
                    f"kept everything from the failure onwards ({from_failure_bytes} bytes), dropped {dropped}"
                )
                layout = f"...[{dropped} bytes omitted before the failure]...\n\n{from_failure}"
                return self._redact_output(f"{fence}\n{layout}\n{fence}")

        # Over budget. Split the window between the two things a reader needs, in this order:
        # 1. the failed-test list (every failed test named once), kept as a whole block
        # 2. the failure section head, contiguous from the first marker, taking whatever is left
        # so the budget is always filled instead of posting 28 KB of a 65 KB allowance.
        list_start = _failed_list_start(body, budget // 2)
        list_block = body[list_start:] if list_start is not None else ""

        error_part = ""
        error_kept = 0
        remaining = budget - len(list_block.encode())
        if error_start is not None:
            # With a failed-test list kept, the verdict is already on the page, so the failure
            # section may have everything that is left. Without one, leave room for the end of
            # the log and its verdict line.
            error_budget = remaining if list_block else min(ERROR_SECTION_MAX_BYTES, remaining)
            error_part, error_kept = _head_bytes(body[error_start:], error_budget)
        leftover = remaining - len(error_part.encode())
        kept = ""
        if leftover > 1_000:
            kept, _ = _tail_bytes(body, leftover)

        # Report and mark every omitted range separately: a single 'truncated from the start'
        # marker claimed all the missing bytes came from the head, while the gap between the
        # failure section and the retained tail is a different range entirely. Offsets are
        # converted to bytes first - a character offset is not a byte count.
        head_gap = len(body[:error_start].encode()) if error_start is not None else 0
        error_end = head_gap + error_kept
        if list_start is not None:
            next_start = len(body[:list_start].encode())
        else:
            next_start = total_bytes - len(kept.encode())
        middle_gap = max(0, next_start - error_end)
        dropped = head_gap + middle_gap
        self.logger.info(
            f"{self.log_prefix} Check run output {total_bytes} bytes exceeds the GitHub limit; kept "
            f"{error_kept} bytes of failure section, {len(list_block.encode())} bytes of failed-test "
            f"list and {len(kept.encode())} bytes of log tail; omitted {head_gap} bytes before the "
            f"failure and {middle_gap} bytes after it"
        )

        parts: list[str] = []
        if head_gap:
            parts.append(f"...[{head_gap} bytes omitted before the failure]...")
        if error_part:
            parts.append(error_part)
        if middle_gap:
            parts.append(f"...[{middle_gap} bytes omitted from the middle of the output]...")
        for extra in (kept, list_block):
            if extra:
                parts.append(extra)
        # The fence was sized from the whole body, so it is longer than anything the excerpt holds
        layout = "\n\n".join(parts)
        return self._redact_output(f"{fence}\n{layout}\n{fence}")

    def get_check_run_summary(self, err: str, out: str) -> str:
        """Render the reason for a check result as a short markdown excerpt.

        GitHub shows output.summary inline in the Checks tab and output.text only after a click
        on 'Details', so a check that only fills in text fails silently as far as a reviewer is
        concerned. The failure section comes first because it identifies the problem; the verdict
        lines come last because they say how bad it was.

        Args:
            err: Command stderr.
            out: Command stdout.

        Returns:
            A fenced excerpt of the failure and the verdict, or "" when both streams are empty.
        """
        body = _cap_long_lines(self._redact_output(f"{strip_ansi_codes(err)}\n{strip_ansi_codes(out)}".strip()))
        if not body:
            return ""

        error_part = _error_section(body, SUMMARY_MAX_BYTES - 500)
        verdict = "\n".join(body.splitlines()[-2:])
        if error_part and verdict not in error_part:
            excerpt = f"{error_part}\n\n{verdict}"
        elif error_part:
            excerpt = error_part
        else:
            excerpt = "\n".join(body.splitlines()[-SUMMARY_TAIL_LINES:])

        excerpt, _ = _tail_bytes(excerpt, SUMMARY_MAX_BYTES)
        # Tildes, not backticks: command output routinely contains ``` and would break the fence.
        # The run is chosen to be longer than anything in the excerpt, so a check that prints
        # '~~~' cannot close the fence and have its output rendered as Markdown.
        fence = _fence(excerpt, "~")
        return f"{fence}\n{excerpt}\n{fence}"

    def get_check_run_title(self, fallback_title: str, err: str, out: str, *, passed: bool) -> str:
        """Return a one-line heading for output.title.

        GitHub renders output.title directly above the summary, while the check is already named
        after the check itself - repeating that name ('Tox' over 'tox') just pushes the content
        down the page. The heading therefore states the verdict, or the line that identifies the
        failure.

        Args:
            fallback_title: Human name of the check, used when no verdict line is found.
            err: Command stderr.
            out: Command stdout.
            passed: Whether the check succeeded.

        Returns:
            A redacted single line, at most 250 characters.
        """
        if passed:
            return f"{fallback_title} passed"

        body = strip_ansi_codes(f"{out}\n{err}")
        lines = [line.strip() for line in body.splitlines() if line.strip()]
        # The count line says how bad it is ('400 failed, 16 passed') and is the most useful
        # heading for a run with more failures than the log window can show.
        for line in reversed(lines):
            if _VERDICT_COUNT_RE.search(line) and ("failed" in line or "error" in line):
                return self._redact_output(line.strip("= "))[:250]
        for line in reversed(lines):
            if line.startswith(("FAILED ", "ERROR ")) or line.lower().startswith("error:"):
                return self._redact_output(line)[:250]
        return f"{fallback_title} failed"

    async def is_check_run_in_progress(self, check_run: str) -> bool:
        if self.github_webhook.last_commit:
            runs = await github_api_call(
                lambda: list(self.github_webhook.last_commit.get_check_runs()),
                logger=self.logger,
                log_prefix=self.log_prefix,
            )
            for run in runs:
                if run.name == check_run and run.status == IN_PROGRESS_STR:
                    self.logger.debug(f"{self.log_prefix} Check run {check_run} is in progress.")
                    return True
        return False

    async def required_check_failed_or_no_status(
        self,
        pull_request: PullRequest,
        last_commit_check_runs: list[CheckRun],
        last_commit_statuses: list[CommitStatus],
        check_runs_in_progress: list[str],
    ) -> str:
        failed_check_runs: list[str] = []

        # Find required checks that are missing entirely from trusted check runs / statuses.
        # For server-owned checks, only check runs created by this server's GitHub App are
        # trusted — foreign check runs and legacy commit statuses with the same name must
        # never satisfy or override a server-managed check.
        required_checks = set(await self.all_required_status_checks(pull_request=pull_request))
        server_owned_checks = self.server_owned_required_checks()
        trusted_check_runs = [
            cr for cr in last_commit_check_runs if cr.name not in server_owned_checks or self.is_server_check_run(cr)
        ]
        trusted_statuses = [status for status in last_commit_statuses if status.context not in server_owned_checks]

        existing_check_names = {cr.name for cr in trusted_check_runs}
        # Add commit statuses (legacy API) for non-server-owned checks (e.g. pre-commit.ci)
        status_check_names = {status.context for status in trusted_statuses}
        existing_check_names = existing_check_names | status_check_names

        missing_required_checks = required_checks - existing_check_names
        no_status_check_runs: list[str] = list(missing_required_checks)

        # Check commit statuses for failures/pending
        self.logger.debug(f"{self.log_prefix} Status details: {[(s.context, s.state) for s in trusted_statuses]}")

        # Filter to latest status per context (highest ID = most recent)
        status_by_context: dict[str, CommitStatus] = {}
        for status in trusted_statuses:
            if status.context not in status_by_context or status.id > status_by_context[status.context].id:
                status_by_context[status.context] = status

        latest_statuses = list(status_by_context.values())
        self.logger.debug(
            f"{self.log_prefix} Filtered {len(trusted_statuses)} statuses to {len(latest_statuses)} latest statuses"
        )

        for status in latest_statuses:
            if status.context not in required_checks:
                continue  # Not a required check

            if status.state == "success":
                continue  # Passed

            if status.state == "pending":
                # Skip if already marked as in-progress (to avoid duplicate reporting)
                if status.context in check_runs_in_progress:
                    continue
                if status.context not in no_status_check_runs:
                    no_status_check_runs.append(status.context)
            elif status.state in ("failure", "error"):
                if status.context not in failed_check_runs:
                    failed_check_runs.append(status.context)

        for check_run in trusted_check_runs:
            if check_run.name == CAN_BE_MERGED_STR or check_run.name not in required_checks:
                continue

            if check_run.conclusion is None:
                if check_run.name not in no_status_check_runs:
                    no_status_check_runs.append(check_run.name)

            elif check_run.conclusion not in NON_BLOCKING_CHECK_CONCLUSIONS:
                if check_run.name not in failed_check_runs:
                    failed_check_runs.append(check_run.name)

        # A run still in progress always blocks, whatever other conclusion exists for the same
        # name — a deduplicated duplicate must never let a merge through under a running build.
        for in_progress_check in check_runs_in_progress:
            if in_progress_check in required_checks and in_progress_check not in no_status_check_runs:
                no_status_check_runs.append(in_progress_check)

        self.logger.debug(f"{self.log_prefix} no_status_check_runs after processing check runs: {no_status_check_runs}")
        self.logger.debug(f"{self.log_prefix} failed_check_runs after processing check runs: {failed_check_runs}")

        msg = ""

        if failed_check_runs:
            exclude_in_progress = [
                failed_check_run
                for failed_check_run in failed_check_runs
                if failed_check_run not in check_runs_in_progress
            ]
            msg += f"Some check runs failed: {', '.join(exclude_in_progress)}\n"
        self.logger.debug(f"{self.log_prefix} failed_check_runs: {failed_check_runs}")

        if no_status_check_runs:
            msg += f"Some check runs not started: {', '.join(no_status_check_runs)}\n"
        self.logger.debug(f"{self.log_prefix} no_status_check_runs: {no_status_check_runs}")

        return msg

    async def all_required_status_checks(self, pull_request: PullRequest) -> list[str]:
        base_ref = await github_api_call(
            lambda: pull_request.base.ref,
            logger=self.logger,
            log_prefix=self.log_prefix,
        )
        # Cache to avoid repeated processing
        if base_ref in self._all_required_status_checks:
            return self._all_required_status_checks[base_ref]

        all_required_status_checks: list[str] = []
        branch_required_status_checks = await self.get_branch_required_status_checks(pull_request=pull_request)

        if self.github_webhook.tox:
            all_required_status_checks.append(TOX_STR)

        if self.github_webhook.verified_job:
            all_required_status_checks.append(VERIFIED_LABEL_STR)

        if self.github_webhook.build_and_push_container:
            all_required_status_checks.append(BUILD_CONTAINER_STR)

        if self.github_webhook.pypi:
            all_required_status_checks.append(PYTHON_MODULE_INSTALL_STR)

        if self.github_webhook.conventional_title:
            all_required_status_checks.append(CONVENTIONAL_TITLE_STR)

        # Add mandatory custom checks only (non-mandatory checks still run but don't affect can-be-merged)
        # Note: custom checks are validated in GithubWebhook._validate_custom_check_runs()
        # so name is guaranteed to exist
        for custom_check in self.github_webhook.custom_check_runs:
            if custom_check.get("mandatory", True):
                check_name = custom_check["name"]
                all_required_status_checks.append(check_name)

        # Add mandatory security checks
        if self.github_webhook.security_mandatory:
            if self.github_webhook.security_suspicious_paths:
                all_required_status_checks.append(SECURITY_SUSPICIOUS_PATHS_STR)

            if self.github_webhook.security_committer_identity_check:
                all_required_status_checks.append(SECURITY_COMMITTER_IDENTITY_STR)

        # Use ordered deduplication to combine branch and config checks without duplicates
        _all_required_status_checks = list(dict.fromkeys(branch_required_status_checks + all_required_status_checks))
        self.logger.debug(f"{self.log_prefix} All required status checks: {_all_required_status_checks}")
        self._all_required_status_checks[base_ref] = _all_required_status_checks
        return _all_required_status_checks

    async def _fetch_branch_protection(self, pull_request: PullRequest) -> BranchProtection:
        """Fetch branch protection of the pull request base branch.

        The result is cached on the handler instance, keyed by base branch ref so pull requests with
        different base branches never share another branch's rules. Handler instances are created per
        webhook event, so the cache never outlives a single event and a repo admin changing branch
        protection takes effect on the next event. Failures are never cached, so a transient error
        cannot turn into a permanently empty answer for the rest of the event.

        Args:
            pull_request: The GitHub pull request whose base branch protection is needed.

        Returns:
            The branch protection object.

        Raises:
            GithubException: GitHub refused the read - no protection configured, or the token lacks
                the permissions required to read it.
            Exception: Any other failure while reading branch protection.

        Callers must not treat a read failure as 'no protection': a repository whose protection
        cannot be read has unknown required status checks, and merge eligibility must fail closed.
        """
        base_ref = ""
        try:
            base_ref = await github_api_call(
                lambda: pull_request.base.ref,
                logger=self.logger,
                log_prefix=self.log_prefix,
            )
            cached_protection = self._branch_protection.get(base_ref)
            if cached_protection is not None:
                return cached_protection

            pull_request_branch = await github_api_call(
                self.repository.get_branch,
                base_ref,
                logger=self.logger,
                log_prefix=self.log_prefix,
            )
            branch_protection = await github_api_call(
                pull_request_branch.get_protection, logger=self.logger, log_prefix=self.log_prefix
            )
        except Exception:
            self.logger.exception(f"{self.log_prefix} Failed to get branch protection of {base_ref or 'base branch'}")
            raise

        self._branch_protection[base_ref] = branch_protection
        return branch_protection

    async def branch_protection_requires_up_to_date(self, pull_request: PullRequest) -> bool | None:
        """Report whether branch protection requires branches to be up to date before merging.

        This is GitHub's own 'strict' required status checks setting, read from GitHub and cached
        per base branch ref (including None on read failure) for the lifetime of the handler
        instance (one webhook event), so a repo admin toggling it is picked up on the next event
        while avoiding repeated failing lookups during multi-PR passes. Deliberately not read from
        config: stale config would fail the check for pull requests GitHub would happily merge.

        Unlike get_branch_required_status_checks, private repositories are not skipped - the 'strict'
        setting gates merging regardless of repository visibility.

        Unlike get_branch_required_status_checks, an unreadable branch protection returns None instead
        of raising: this gate is additive, so an unknown setting must not fail a pull request that
        every other requirement already accepts.

        Args:
            pull_request: The GitHub pull request whose base branch protection is needed.

        Returns:
            True if branches must be up to date before merging, False if they must not, None if the
            setting could not be read. Callers must skip the check on None instead of assuming a value.
        """
        base_ref = ""
        try:
            base_ref = await github_api_call(
                lambda: pull_request.base.ref,
                logger=self.logger,
                log_prefix=self.log_prefix,
            )
            if base_ref in self._branch_protection_requires_up_to_date:
                return self._branch_protection_requires_up_to_date[base_ref]

            branch_protection = await self._fetch_branch_protection(pull_request=pull_request)
            required_status_checks = await github_api_call(
                lambda: branch_protection.required_status_checks,
                logger=self.logger,
                log_prefix=self.log_prefix,
            )
            if required_status_checks is None:
                # No required status checks => no check run gates the merge button
                self.logger.debug(f"{self.log_prefix} Branch protection has no required status checks")
                strict = False
            else:
                strict = await github_api_call(
                    lambda: bool(required_status_checks.strict),
                    logger=self.logger,
                    log_prefix=self.log_prefix,
                )
                self.logger.debug(f"{self.log_prefix} Branch protection required status checks strict: {strict}")
        except asyncio.CancelledError:
            raise
        except Exception as ex:
            self.logger.info(
                f"{self.log_prefix} Branch protection up-to-date requirement unknown "
                f"({type(ex).__name__}), skipping behind check"
            )
            if base_ref:
                self._branch_protection_requires_up_to_date[base_ref] = None
            return None

        self._branch_protection_requires_up_to_date[base_ref] = strict
        return strict

    async def get_branch_required_status_checks(self, pull_request: PullRequest) -> list[str]:
        # Check if private repo first (cache to avoid repeated API calls)
        if self._repository_private is None:
            self._repository_private = await github_api_call(
                lambda: self.repository.private, logger=self.logger, log_prefix=self.log_prefix
            )

        if self._repository_private:
            self.logger.info(
                f"{self.log_prefix} Repository is private, skipping getting branch protection required status checks"
            )
            return []

        # Cache branch protection settings in instance variable to avoid repeated API calls
        base_ref = await github_api_call(
            lambda: pull_request.base.ref,
            logger=self.logger,
            log_prefix=self.log_prefix,
        )
        if base_ref in self._branch_required_status_checks:
            return self._branch_required_status_checks[base_ref]

        # A failed read propagates on purpose: unknown required checks must fail closed, otherwise a
        # permissions or connectivity error would let check_if_can_be_merged pass with checks missing
        branch_protection = await self._fetch_branch_protection(pull_request=pull_request)

        required_status_checks = await github_api_call(
            lambda: branch_protection.required_status_checks,
            logger=self.logger,
            log_prefix=self.log_prefix,
        )
        if required_status_checks is None:
            # GitHub confirms there are no required status checks on this branch - a known state, not
            # a read failure, so there is nothing to require
            self.logger.debug(
                f"{self.log_prefix} Branch protection has no required status checks, no branch checks required"
            )
            self._branch_required_status_checks[base_ref] = []
            return self._branch_required_status_checks[base_ref]

        branch_required_status_checks = await github_api_call(
            lambda: required_status_checks.contexts, logger=self.logger, log_prefix=self.log_prefix
        )
        self.logger.debug(f"{self.log_prefix} branch_required_status_checks: {branch_required_status_checks}")
        self._branch_required_status_checks[base_ref] = branch_required_status_checks
        return self._branch_required_status_checks[base_ref]

    async def required_check_in_progress(
        self,
        pull_request: PullRequest,
        last_commit_check_runs: list[CheckRun],
    ) -> tuple[str, list[str]]:
        self.logger.debug(f"{self.log_prefix} Check if any required check runs in progress.")

        required_checks = set(await self.all_required_status_checks(pull_request=pull_request))
        server_owned_checks = self.server_owned_required_checks()
        check_runs_in_progress = [
            check_run.name
            for check_run in last_commit_check_runs
            if check_run.status == IN_PROGRESS_STR
            and check_run.name != CAN_BE_MERGED_STR
            and check_run.name in required_checks
            and (check_run.name not in server_owned_checks or self.is_server_check_run(check_run))
        ]

        # Note: Status API doesn't have an "in_progress" state - only pending (queued),
        # success, failure, and error. We only check Check Runs for in-progress status.

        if check_runs_in_progress:
            self.logger.debug(
                f"{self.log_prefix} Some required check runs in progress {check_runs_in_progress}, "
                f"skipping check if {CAN_BE_MERGED_STR}."
            )
            return f"Some required check runs in progress {', '.join(check_runs_in_progress)}\n", check_runs_in_progress
        return "", []
