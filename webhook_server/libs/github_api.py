from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import shlex
import shutil
import tempfile
import threading
import time
import traceback
from asyncio import Task
from typing import TYPE_CHECKING, Any

import github
import httpx
import yaml
from github import GithubException
from github.Commit import Commit
from github.GithubException import UnknownObjectException
from github.PullRequest import PullRequest
from github.Repository import Repository
from starlette.datastructures import Headers

from webhook_server.libs.config import Config
from webhook_server.libs.exceptions import RepositoryNotFoundInConfigError
from webhook_server.libs.handlers.check_run_handler import CheckRunHandler
from webhook_server.libs.handlers.issue_comment_handler import IssueCommentHandler
from webhook_server.libs.handlers.owners_files_handler import OwnersFileHandler
from webhook_server.libs.handlers.pull_request_handler import PullRequestHandler
from webhook_server.libs.handlers.pull_request_review_handler import PullRequestReviewHandler
from webhook_server.libs.handlers.push_handler import PushHandler
from webhook_server.utils.constants import (
    BUILD_CONTAINER_STR,
    BUILTIN_CHECK_NAMES,
    CAN_BE_MERGED_STR,
    CONFIGURABLE_LABEL_CATEGORIES,
    CONVENTIONAL_TITLE_STR,
    DEFAULT_MAX_CONCURRENT_CHECKS,
    DEFAULT_SUSPICIOUS_PATHS,
    GITHUB_WEB_FLOW_LOGIN,
    LIVE_BASE_REF_PREFIX,
    OTHER_MAIN_BRANCH,
    PRE_COMMIT_STR,
    PYTHON_MODULE_INSTALL_STR,
    SECURITY_COMMITTER_IDENTITY_STR,
    SECURITY_SUSPICIOUS_PATHS_STR,
    SUCCESS_STR,
    TOX_STR,
    UNSKIPPABLE_CHECK_NAMES,
)
from webhook_server.utils.context import WebhookContext, get_context
from webhook_server.utils.github_repository_settings import (
    DEFAULT_BRANCH_PROTECTION,
    get_github_app_slug,
    get_repository_github_app_api,
)
from webhook_server.utils.github_retry import github_api_call
from webhook_server.utils.helpers import (
    _redact_secrets,
    get_api_with_highest_rate_limit,
    get_apis_and_tokes_from_config,
    get_github_repo_api,
    prepare_log_prefix,
    run_command,
    validate_token,
)
from webhook_server.utils.staleness import MergeCheckDebouncer, is_stale_for_pr
from webhook_server.utils.webhook_skip import payload_skip_reason

if TYPE_CHECKING:
    from github.CheckRun import CheckRun

_SHA_PATTERN = re.compile(r"^[0-9a-f]{40}$")
_WELCOME_EXTRA_INFO_MAX_BYTES: int = 10240
_WELCOME_EXTRA_INFO_FILENAME: str = ".github-webhook-server-welcome-message.md"

# Module-level singleton for debouncing check_if_can_be_merged calls across
# concurrent webhook tasks.  Shared by all GithubWebhook instances so that
# burst check_run / status events for the same PR coalesce automatically.
_merge_check_debouncer = MergeCheckDebouncer()


class CountingRequester:
    """
    Wrapper around PyGithub Requester to count API calls for a specific instance.
    Intercepts request* methods to increment a counter.
    Also intercepts withLazy() so derived Requester instances share the same counter.
    """

    def __init__(
        self,
        requester: Any,
        shared_count: list[int] | None = None,
        shared_lock: threading.Lock | None = None,
    ) -> None:
        self._requester = requester
        self._shared_count: list[int] = shared_count if shared_count is not None else [0]
        self._thread_lock = shared_lock or threading.Lock()

    @property
    def count(self) -> int:
        return self._shared_count[0]

    @count.setter
    def count(self, value: int) -> None:
        self._shared_count[0] = value

    def withLazy(self, lazy: Any) -> CountingRequester:
        new_requester = self._requester.withLazy(lazy)
        return CountingRequester(
            new_requester,
            shared_count=self._shared_count,
            shared_lock=self._thread_lock,
        )

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._requester, name)
        # PyGithub >=2.4.0 uses request* methods (requestJson, requestJsonAndCheck, etc.)
        # for all REST API calls. This is tied to our pinned version — audit on PyGithub upgrades.
        if name.startswith("request") and callable(attr):

            def wrapper(*args: Any, **kwargs: Any) -> Any:
                # Increment counter with thread safety since PyGithub may run in threads.
                with self._thread_lock:
                    self._shared_count[0] += 1
                return attr(*args, **kwargs)

            return wrapper
        return attr


class GithubWebhook:
    def __init__(self, hook_data: dict[Any, Any], headers: Headers, logger: logging.Logger) -> None:
        logger.name = "GithubWebhook"
        self.logger = logger
        self.hook_data = hook_data
        self.repository_name: str = hook_data["repository"]["name"]
        self.repository_full_name: str = hook_data["repository"]["full_name"]
        self._bg_tasks: set[Task[Any]] = set()
        self.active_check_runs: dict[tuple[str, str], CheckRun] = {}
        self._check_run_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self.clone_repo_dir: str = ""
        self._repo_cloned: bool = False
        self.parent_committer: str = ""
        self.last_committer: str = "unknown"
        self.last_committer_id: int = 0
        self.pr_base_sha: str = ""
        self.pr_base_ref: str = ""
        self.pr_head_sha: str = ""
        self.pull_request: PullRequest | None = None
        self._check_run_sha_verified: bool = False
        self.x_github_delivery: str = headers.get("X-GitHub-Delivery", "")
        self.github_event: str = headers["X-GitHub-Event"]
        self.config = Config(repository=self.repository_name, logger=self.logger)

        # Get structured logging context (created in app.py before this)
        self.ctx: WebhookContext | None = get_context()

        # Type annotations for conditionally assigned attributes
        self.repository: Repository
        self.repository_by_github_app: Repository
        self.token: str
        self.api_user: str = ""
        self.api_user_id: int = 0
        # Every configured token login (lowercased) — all of them are "us" when answering comments.
        self.api_users: set[str] = set()
        self.current_pull_request_supported_retest: list[str] = []
        self.skip_checks_if_only_changed: dict[str, list[str]] = {}
        self.github_api: github.Github | None = None
        self.initial_rate_limit_remaining: int | None = None
        self.requester_wrapper: CountingRequester | None = None
        self.welcome_extra_info: str = ""

        if not self.config.repository_data:
            raise RepositoryNotFoundInConfigError(f"Repository {self.repository_name} not found in config file")

        # Get config without .github-webhook-server.yaml data
        self._repo_data_from_config(repository_config={})
        github_api, self.token, selected_probe = get_api_with_highest_rate_limit(
            config=self.config, repository_name=self.repository_name
        )
        if selected_probe is not None:
            self.api_user = selected_probe.login
            self.api_user_id = selected_probe.user_id

        if github_api and self.token:
            self.github_api = github_api

            # Wrap the requester to count API calls per this webhook instance.
            # This must be done BEFORE creating self.repository so it shares the wrapped requester.
            # PyGithub >=2.4.0 stores the requester in _Github__requester (name mangling).
            requester = self.github_api._Github__requester
            # Unwrap existing CountingRequester to get the real requester
            if isinstance(requester, CountingRequester):
                requester = requester._requester

            self.requester_wrapper = CountingRequester(requester)
            self.github_api._Github__requester = self.requester_wrapper

            # Track initial rate limit for token spend calculation
            # Note: log_prefix not set yet, so we can't use it in error messages here.
            # Prefer the probe that token selection just made: GET /rate_limit is free but
            # reports a budget GitHub is not enforcing for this credential (verified against
            # production - /user said 0/5000 while /rate_limit said 5000/5000), which made
            # every spend line report "initial: 5000" no matter how much was actually left.
            # Use the probe that selected this token. Reading the process-wide cache here
            # instead is a race: another concurrent constructor can refresh it for the same
            # token between selection and this line, and this webhook would then record that
            # other's remaining budget as its own initial (and so its calculated final).
            if selected_probe is not None:
                self.initial_rate_limit_remaining = selected_probe.remaining
            else:
                try:
                    initial_rate_limit = github_api.get_rate_limit()
                    self.initial_rate_limit_remaining = initial_rate_limit.rate.remaining
                except Exception as ex:
                    self.logger.debug(f"Failed to get initial rate limit: {ex}")
            self.repository = get_github_repo_api(github_app_api=github_api, repository=self.repository_full_name)
            # Once we have a repository, we can get the config from .github-webhook-server.yaml
            local_config_unreadable = False
            try:
                local_repository_config = self.config.repository_local_data(
                    github_api=github_api,
                    repository_full_name=self.repository_full_name,
                    raise_on_error=True,
                    # Pass the repository just resolved: this path only needs get_contents(), so
                    # re-fetching the same repo from the same client is one wasted core request on
                    # every single webhook.
                    repository=self.repository,
                )
            except yaml.YAMLError:
                raise
            except Exception:
                # Already logged with its traceback; the webhook goes on with the server's configuration.
                local_repository_config = {}
                local_config_unreadable = True
            # Call _repo_data_from_config() again to update self args from .github-webhook-server.yaml
            self._repo_data_from_config(repository_config=local_repository_config)
            if local_config_unreadable:
                # The file may opt out of an inherited rule, so without it no check may be skipped.
                self.skip_checks_if_only_changed = {}

        else:
            self.logger.error(f"Failed to get GitHub API and token for repository {self.repository_name}.")
            return

        self.log_prefix: str = self.prepare_log_prefix()

        github_app_api = get_repository_github_app_api(config_=self.config, repository_name=self.repository_full_name)

        if not github_app_api:
            self.logger.error(
                (
                    f"{self.log_prefix} not found by manage-repositories-app, "
                    "make sure the app installed (https://github.com/apps/manage-repositories-app)"
                ),
            )
            return

        self.repository_by_github_app = get_github_repo_api(
            github_app_api=github_app_api, repository=self.repository_full_name
        )

        self.app_bot_login: str = ""  # Initialized async in process()

        if not (self.repository or self.repository_by_github_app):
            self.logger.error(f"{self.log_prefix} Failed to get repository.")
            return

        # Create unique temp directory to avoid collisions and security issues
        # Format: /tmp/tmp{random}/github-webhook-{repo_name}
        # This prevents predictable paths and ensures isolation between concurrent webhook handlers
        self.clone_repo_dir = tempfile.mkdtemp(prefix=f"github-webhook-{self.repository_name}-")
        self._repo_cloned = False  # Track if repository has been cloned
        # Note: auto-verified users from API users are initialized in process()
        # because the method is async and requires asyncio.to_thread() for blocking calls

        self.current_pull_request_supported_retest = self._current_pull_request_supported_retest
        self.issue_url_for_welcome_msg: str = (
            "Report bugs in [Issues](https://github.com/myakove/github-webhook-server/issues)"
        )

    async def _update_context_metrics(self) -> None:
        """Update context with token metrics at end of processing."""
        if not self.ctx:
            return

        if self.requester_wrapper:
            self.ctx.token_spend = self.requester_wrapper.count

        if self.initial_rate_limit_remaining is not None:
            self.ctx.initial_rate_limit = self.initial_rate_limit_remaining
            if self.requester_wrapper:
                # Heuristic: assumes each REST call consumes one rate limit unit.
                # Does not account for GitHub App client calls or endpoint-specific costs.
                self.ctx.final_rate_limit = max(0, self.initial_rate_limit_remaining - self.requester_wrapper.count)

        # Update api_user
        self.ctx.api_user = self.api_user

        # Mark webhook routing as completed
        self.ctx.complete_step("webhook_routing")

    async def _rate_limit_reset_in(self) -> str:
        """Seconds until this token's rate limit resets, for log lines.

        Read from PyGithub's cached reset time rather than a fresh /rate_limit call, so
        reporting the reset costs nothing. The read still goes through github_api_call() -
        it is a live PyGithub client attribute, and touching one outside the wrapper
        blocks the event loop and skips retry handling.
        """
        assert self.github_api is not None  # guarded by _get_token_metrics
        try:
            resettime = await github_api_call(
                lambda: self.github_api.rate_limiting_resettime,  # type: ignore[union-attr]
                logger=self.logger,
                log_prefix=self.log_prefix,
            )
            reset_at = int(resettime or 0)
        except (TypeError, ValueError, GithubException):
            # PyGithub attribute may be absent or unset before any request.
            return "reset in unknown"
        if reset_at <= 0:
            return "reset in unknown"
        return f"reset in {max(reset_at - int(time.time()), 0)}s"

    async def _get_token_metrics(self) -> str:
        """Get token metrics (API rate limit consumption) for this webhook.

        Returns:
            str: Formatted token metrics string for logging, or empty string if unavailable.
        """
        if not self.github_api or self.initial_rate_limit_remaining is None:
            return ""

        # Identify the token by its API user rather than by token prefix: the prefix is
        # redacted to ***** in the log anyway, so it carries no information, while the
        # login tells you WHICH budget was spent. Together with the reset time this makes
        # the line enough to diagnose exhaustion without opening the token.
        who = self.api_user or "unknown"
        reset_in = await self._rate_limit_reset_in()

        try:
            # Use the wrapper count if available (thread-safe per request)
            # We skip checking global rate limit to avoid inflating the API call count with an extra call
            if self.requester_wrapper:
                token_spend = self.requester_wrapper.count
                # Clamp to 0 in case rate limit reset occurred between initial check and now
                remaining = max(0, self.initial_rate_limit_remaining - token_spend)

                return (
                    f"API spend: {who} {token_spend} API calls "
                    f"(initial: {self.initial_rate_limit_remaining}, "
                    f"remaining: {remaining}, {reset_in})"
                )

            final_rate_limit = await github_api_call(
                self.github_api.get_rate_limit, logger=self.logger, log_prefix=self.log_prefix
            )
            final_remaining = final_rate_limit.rate.remaining

            # Fallback to global rate limit calculation (inaccurate under concurrency)
            # Calculate token spend (handle case where rate limit reset between checks)
            # If final > initial, rate limit reset occurred, so we can't calculate accurately
            if final_remaining > self.initial_rate_limit_remaining:
                # Rate limit reset happened - log as 0 since we can't determine actual spend
                token_spend = 0
                return (
                    f"API spend: {who} {token_spend} API calls "
                    f"(rate limit reset occurred - initial: {self.initial_rate_limit_remaining}, "
                    f"final: {final_remaining}, {reset_in})"
                )
            else:
                token_spend = self.initial_rate_limit_remaining - final_remaining
                # Return token spend with structured format for parsing
                return (
                    f"API spend: {who} {token_spend} API calls "
                    f"(initial: {self.initial_rate_limit_remaining}, "
                    f"final: {final_remaining}, remaining: {final_remaining}, {reset_in})"
                )
        except Exception as ex:
            self.logger.debug(f"{self.log_prefix} Failed to get token metrics: {ex}")
            return ""

    async def _clone_repository(
        self,
        pull_request: PullRequest | None = None,
        checkout_ref: str | None = None,
    ) -> None:
        """Clone repository for webhook processing with worktrees.

        Clones the repository to self.clone_repo_dir.
        Handlers create isolated worktrees from this single clone for their operations.

        Args:
            pull_request: PullRequest object (for PR events)
            checkout_ref: Git ref to checkout (for push events, e.g., "refs/tags/v11.0.104")

        Raises:
            RuntimeError: If clone fails (aborts webhook processing)
        """
        # Start context step
        if self.ctx:
            self.ctx.start_step("repo_clone")

        if self._repo_cloned:
            self.logger.debug(f"{self.log_prefix} Repository already cloned")
            return

        # Validate that at least one argument is provided
        if pull_request is None and not checkout_ref:
            self.logger.error(
                f"{self.log_prefix} Invalid arguments: either pull_request or checkout_ref must be provided"
            )
            raise ValueError(
                f"{self.log_prefix} _clone_repository() requires either pull_request or checkout_ref to be provided"
            )

        try:
            github_token = self.token
            clone_url = await github_api_call(
                lambda: self.repository.clone_url, logger=self.logger, log_prefix=self.log_prefix
            )
            clone_url_with_token = clone_url.replace("https://", f"https://{github_token}@")

            rc, _, err = await run_command(
                command=f"git clone {clone_url_with_token} {self.clone_repo_dir}",
                log_prefix=self.log_prefix,
                redact_secrets=[github_token],
                mask_sensitive=self.mask_sensitive,
            )

            def redact_output(value: str) -> str:
                return _redact_secrets(value or "", [github_token], mask_sensitive=self.mask_sensitive)

            if not rc:
                redacted_err = redact_output(err)
                self.logger.error(f"{self.log_prefix} Failed to clone repository: {redacted_err}")
                raise RuntimeError(f"Failed to clone repository: {redacted_err}")

            # Configure git user
            git_cmd = f"git -C {self.clone_repo_dir}"
            if self.api_user:
                git_user_name = self.api_user
                git_user_email = (
                    f"{self.api_user_id}+{self.api_user}@users.noreply.github.com"
                    if self.api_user_id
                    else f"{self.api_user}@users.noreply.github.com"
                )
            else:
                owner_login = await github_api_call(
                    lambda: self.repository.owner.login, logger=self.logger, log_prefix=self.log_prefix
                )
                git_user_name = owner_login
                git_user_email = f"{owner_login}@users.noreply.github.com"

            rc, _, _ = await run_command(
                command=f"{git_cmd} config user.name {shlex.quote(git_user_name)}",
                log_prefix=self.log_prefix,
                mask_sensitive=self.mask_sensitive,
            )
            if not rc:
                self.logger.warning(f"{self.log_prefix} Failed to configure git user.name")

            rc, _, _ = await run_command(
                command=f"{git_cmd} config user.email {shlex.quote(git_user_email)}",
                log_prefix=self.log_prefix,
                mask_sensitive=self.mask_sensitive,
            )
            if not rc:
                self.logger.warning(f"{self.log_prefix} Failed to configure git user.email")

            # Fetch only what's needed instead of all refs
            live_base_ref: str = ""
            if pull_request:
                self.pull_request = pull_request
                # Fetch the live base branch first (needed for checkout and live base diffing)
                base_ref = await github_api_call(
                    lambda: pull_request.base.ref, logger=self.logger, log_prefix=self.log_prefix
                )
                self.pr_base_ref = base_ref
                origin_base_refspec = f"+refs/heads/{base_ref}:refs/remotes/origin/{base_ref}"
                live_base_ref = f"{LIVE_BASE_REF_PREFIX}/{base_ref}"
                live_base_refspec = f"+refs/heads/{base_ref}:{live_base_ref}"
                rc, _, err = await run_command(
                    command=(
                        f"{git_cmd} fetch origin {shlex.quote(origin_base_refspec)} {shlex.quote(live_base_refspec)}"
                    ),
                    log_prefix=self.log_prefix,
                    mask_sensitive=self.mask_sensitive,
                )
                if not rc:
                    redacted_err = redact_output(err)
                    self.logger.error(f"{self.log_prefix} Failed to fetch base branch {base_ref}: {redacted_err}")
                    raise RuntimeError(f"Failed to fetch base branch {base_ref}: {redacted_err}")

                # Fetch only this specific PR's ref
                pr_number = await github_api_call(
                    lambda: pull_request.number, logger=self.logger, log_prefix=self.log_prefix
                )
                rc, _, err = await run_command(
                    command=f"{git_cmd} fetch origin +refs/pull/{pr_number}/head:refs/remotes/origin/pr/{pr_number}",
                    log_prefix=self.log_prefix,
                    mask_sensitive=self.mask_sensitive,
                )
                if not rc:
                    redacted_err = redact_output(err)
                    self.logger.error(f"{self.log_prefix} Failed to fetch PR {pr_number} ref: {redacted_err}")
                    raise RuntimeError(f"Failed to fetch PR {pr_number} ref: {redacted_err}")

                # Fetch payload SHAs explicitly to handle force-push race condition
                # The webhook payload SHAs may differ from the current PR ref if the PR
                # was force-pushed between webhook delivery and processing
                # Validate SHA format first — reset invalid SHAs so the fetch is skipped
                for sha_attr in ("pr_base_sha", "pr_head_sha"):
                    sha = getattr(self, sha_attr)
                    if not isinstance(sha, str) or (sha and not _SHA_PATTERN.match(sha)):
                        self.logger.warning(
                            f"{self.log_prefix} Invalid {sha_attr} format: {str(sha)[:20]}, will use API fallback"
                        )
                        setattr(self, sha_attr, "")

                if self.pr_base_sha and self.pr_head_sha:
                    for sha in (self.pr_base_sha, self.pr_head_sha):
                        # Check if SHA exists in clone
                        rc_check, _, _ = await run_command(
                            command=f"{git_cmd} cat-file -e {sha}^{{commit}}",
                            log_prefix=self.log_prefix,
                            verify_stderr=False,
                            mask_sensitive=self.mask_sensitive,
                        )
                        if not rc_check:
                            self.logger.debug(
                                f"{self.log_prefix} Payload SHA {sha[:7]} not in clone, fetching explicitly"
                            )
                            rc_fetch, _, _ = await run_command(
                                command=f"{git_cmd} fetch origin {sha}",
                                log_prefix=self.log_prefix,
                                redact_secrets=[github_token],
                                mask_sensitive=self.mask_sensitive,
                            )
                            if not rc_fetch:
                                self.logger.warning(
                                    f"{self.log_prefix} Failed to fetch payload SHA {sha[:7]} — "
                                    f"git diff may fail if this SHA is unreachable"
                                )
            else:
                # For push events (tags only - branch pushes skip cloning)
                # checkout_ref guaranteed to be non-None by validation at function start
                tag_name = checkout_ref.replace("refs/tags/", "")  # type: ignore[union-attr]
                fetch_refspec = f"refs/tags/{tag_name}:refs/tags/{tag_name}"
                rc, _, _ = await run_command(
                    command=f"{git_cmd} fetch origin {fetch_refspec}",
                    log_prefix=self.log_prefix,
                    mask_sensitive=self.mask_sensitive,
                )
                if not rc:
                    self.logger.warning(f"{self.log_prefix} Failed to fetch tag {checkout_ref}")

            # Determine checkout target and command
            if pull_request:
                checkout_target = self.pr_base_ref
                checkout_cmd = f"{git_cmd} checkout -B {shlex.quote(checkout_target)} {shlex.quote(live_base_ref)}"
            else:
                # For push events (tags only - branch pushes skip cloning)
                # checkout_ref guaranteed to be non-None by validation at function start
                checkout_target = checkout_ref.replace("refs/tags/", "")  # type: ignore[union-attr]
                checkout_cmd = f"{git_cmd} checkout {shlex.quote(checkout_target)}"

            # Checkout target branch/tag
            rc, _, err = await run_command(
                command=checkout_cmd,
                log_prefix=self.log_prefix,
                mask_sensitive=self.mask_sensitive,
            )
            if not rc:
                redacted_err = redact_output(err)
                self.logger.error(f"{self.log_prefix} Failed to checkout {checkout_target}: {redacted_err}")
                raise RuntimeError(f"Failed to checkout {checkout_target}: {redacted_err}")

            self._repo_cloned = True
            self.logger.info(f"{self.log_prefix} Repository cloned to {self.clone_repo_dir} (ref: {checkout_target})")

            # Complete context step on success
            if self.ctx:
                self.ctx.complete_step("repo_clone", checkout_ref=checkout_target)

        except RuntimeError:
            # Fail context step on RuntimeError
            if self.ctx:
                self.ctx.fail_step("repo_clone", RuntimeError("Clone failed"), traceback.format_exc())
            # Re-raise RuntimeError unchanged to avoid double-wrapping
            raise
        except Exception as ex:
            self.logger.exception(f"{self.log_prefix} Exception during repository clone: {ex}")
            # Fail context step on exception
            if self.ctx:
                self.ctx.fail_step("repo_clone", ex, traceback.format_exc())
            raise RuntimeError(f"Repository clone failed: {ex}") from ex

    async def _recheck_merge_eligibility(self, pull_request: PullRequest) -> None:
        """Clone repo and re-evaluate can-be-merged for the PR.

        Clone required: check_if_can_be_merged evaluates ALL conditions
        (approvals, OWNERS, labels, checks, conversations) on every call,
        and OWNERS file processing requires a local checkout.
        """
        await self._clone_repository(pull_request=pull_request)
        owners_file_handler = OwnersFileHandler(github_webhook=self)
        owners_file_handler = await owners_file_handler.initialize()
        await PullRequestHandler(github_webhook=self, owners_file_handler=owners_file_handler).check_if_can_be_merged(
            pull_request=pull_request
        )

    async def _recheck_merge_eligibility_debounced(self, pull_request: PullRequest) -> None:
        """Debounced version of :meth:`_recheck_merge_eligibility`.

        Coalesces rapid calls for the same PR (e.g. burst of status or
        review-thread events) so only the last trigger within the debounce
        window actually performs the expensive clone + merge check.
        """
        pr_number = await github_api_call(lambda: pull_request.number, logger=self.logger, log_prefix=self.log_prefix)
        await _merge_check_debouncer.schedule(
            repo_full_name=self.repository_full_name,
            pr_number=pr_number,
            callback=lambda: self._recheck_merge_eligibility(pull_request=pull_request),
            logger=self.logger,
            log_prefix=self.log_prefix,
        )

    async def process(self) -> Any:
        # Single source of truth for payload-decidable skips. process_webhook() already
        # applied this before constructing us, so returning None here is the normal path;
        # the check is kept so both call sites can never drift apart.
        payload_skip = payload_skip_reason(self.github_event, self.hook_data)
        if payload_skip is not None:
            if self.ctx:
                self.ctx.start_step("webhook_routing", event_type=self.github_event)
            self.logger.info(f"{self.log_prefix} Webhook processing completed successfully: {payload_skip}")
            await self._update_context_metrics()
            return None

        # Early exit for pull_request_review_thread events that don't need processing.
        # Must run BEFORE get_api_users() to avoid
        # burning rate limit on get_user() calls for skipped events.
        if self.github_event == "pull_request_review_thread":
            action = self.hook_data["action"]
            if action not in ("resolved", "unresolved") or not self.required_conversation_resolution:
                if self.ctx:
                    self.ctx.start_step("webhook_routing", event_type=self.github_event)
                skip_reason = (
                    f"action={action}, skipped"
                    if action not in ("resolved", "unresolved")
                    else "required_conversation_resolution disabled"
                )
                self.logger.info(
                    f"{self.log_prefix} "
                    f"Webhook processing completed successfully: pull_request_review_thread "
                    f"({skip_reason}) - no metrics collected",
                )
                await self._update_context_metrics()
                return None

        # Early exit for status events with pending state — only terminal states
        # (success, failure, error) need processing.
        # Must run BEFORE get_api_users() to avoid
        # burning rate limit on get_user() calls for skipped events.
        if self.github_event == "status":
            state = self.hook_data["state"]
            if state == "pending":
                if self.ctx:
                    self.ctx.start_step("webhook_routing", event_type=self.github_event)
                self.logger.info(
                    f"{self.log_prefix} "
                    f"Webhook processing completed successfully: status "
                    f"(state=pending, skipped) - no metrics collected",
                )
                await self._update_context_metrics()
                return None

        # Initialize auto-verified users from API users (async operation)
        api_users = await self.get_api_users()
        self.api_users = {user.lower() for user in api_users if user}
        self.auto_verified_and_merged_users.extend(user for user in api_users if user is not None)

        # Initialize app bot login for bot-PR identification (async)
        if not self.app_bot_login:
            try:
                _app_slug = await github_api_call(
                    get_github_app_slug,
                    self.config,
                    logger=self.logger,
                    log_prefix=self.log_prefix,
                )
                self.app_bot_login = f"{_app_slug}[bot]"
            except asyncio.CancelledError:
                raise
            except Exception:
                self.logger.exception(f"{self.log_prefix} Failed to get app bot login — bot-PR detection may not work")

        # Build final trusted-committers list with dynamic identities
        await self._build_trusted_committers(api_users=api_users)

        event_log: str = f"Event type: {self.github_event}. event ID: {self.x_github_delivery}"

        # Start webhook routing context step
        if self.ctx:
            self.ctx.start_step("webhook_routing", event_type=self.github_event)

        if self.github_event == "ping":
            self.logger.debug(f"{self.log_prefix} {event_log}")
            token_metrics = await self._get_token_metrics()
            self.logger.info(
                f"{self.log_prefix} Webhook processing completed successfully: ping - {token_metrics}",
            )
            await self._update_context_metrics()
            return None

        if self.github_event == "push":
            self.logger.debug(f"{self.log_prefix} {event_log}")

            # Skip branch/tag deletions - no processing needed
            if self.hook_data.get("deleted"):
                self.logger.info(f"{self.log_prefix} Branch/tag deletion detected, skipping processing")
                token_metrics = await self._get_token_metrics()
                self.logger.info(
                    f"{self.log_prefix} Webhook processing completed: deletion event (skipped) - {token_metrics}"
                )
                await self._update_context_metrics()
                return None

            ref = self.hook_data["ref"]

            # Only clone for tag pushes - branch pushes don't require cloning
            # because PushHandler only processes tags (PyPI upload, container build)
            if ref.startswith("refs/tags/"):
                await self._clone_repository(checkout_ref=ref)
                await PushHandler(github_webhook=self).process_push_webhook_data()
                token_metrics = await self._get_token_metrics()
                self.logger.info(
                    f"{self.log_prefix} Webhook processing completed successfully: push - {token_metrics}",
                )
            else:
                self.logger.debug(f"{self.log_prefix} Skipping clone for branch push: {ref}")
                token_metrics = await self._get_token_metrics()
                self.logger.info(
                    f"{self.log_prefix} Webhook processing completed: branch push (skipped) - {token_metrics}",
                )

            await self._update_context_metrics()
            return None

        pull_request = await self.get_pull_request()
        if pull_request:
            self.pull_request = pull_request
            # Update context with PR info
            if self.ctx:
                pr_number = await github_api_call(
                    lambda: pull_request.number, logger=self.logger, log_prefix=self.log_prefix
                )
                pr_title = await github_api_call(
                    lambda: pull_request.title, logger=self.logger, log_prefix=self.log_prefix
                )
                pr_author = await github_api_call(
                    lambda: pull_request.user.login, logger=self.logger, log_prefix=self.log_prefix
                )
                self.ctx.pr_number = pr_number
                self.ctx.pr_title = pr_title
                self.ctx.pr_author = pr_author

            self.log_prefix = self.prepare_log_prefix(pull_request=pull_request)
            self.logger.debug(f"{self.log_prefix} {event_log}")

            if await github_api_call(lambda: pull_request.draft, logger=self.logger, log_prefix=self.log_prefix):
                allow_commands_on_draft = self.config.get_value("allow-commands-on-draft-prs")

                # Validate type: must be a list, treat invalid types as None (default-deny)
                if allow_commands_on_draft is not None and not isinstance(allow_commands_on_draft, list):
                    self.logger.warning(
                        f"{self.log_prefix} allow-commands-on-draft-prs has invalid type "
                        f"{type(allow_commands_on_draft).__name__}, expected list. Treating as not configured."
                    )
                    allow_commands_on_draft = None

                # Only allow issue_comment events when config is explicitly set
                if allow_commands_on_draft is None or self.github_event != "issue_comment":
                    self.logger.debug(f"{self.log_prefix} Pull request is draft, doing nothing")
                    token_metrics = await self._get_token_metrics()
                    self.logger.info(
                        f"{self.log_prefix} Webhook processing completed successfully: "
                        f"draft PR (skipped) - {token_metrics}",
                    )
                    await self._update_context_metrics()
                    return None

                self.logger.debug(
                    f"{self.log_prefix} Pull request is draft, but allow-commands-on-draft-prs is "
                    "configured, processing issue_comment"
                )

            last_commit = await self._get_last_commit(pull_request=pull_request)
            if last_commit is None:
                # GitHub allows a PR whose head is level with the base branch: no commits, nothing to process.
                self.logger.warning(f"{self.log_prefix} Pull request has no commits, nothing to process")
                if self._should_answer_empty_pr_command():
                    # Commands cannot run without commits, so tell the commenter instead of skipping silently.
                    # Best-effort: a missing issue-write permission must not fail the webhook again.
                    try:
                        await github_api_call(
                            pull_request.create_issue_comment,
                            "This pull request has no commits, so commands are not processed.",
                            logger=self.logger,
                            log_prefix=self.log_prefix,
                        )
                    except GithubException as ex:
                        self.logger.warning(
                            f"{self.log_prefix} Could not post no-commits notice to the pull request "
                            f"(status {ex.status}): {ex}",
                            exc_info=True,
                        )
                token_metrics = await self._get_token_metrics()
                self.logger.info(
                    f"{self.log_prefix} Webhook processing completed successfully: "
                    f"empty PR (skipped) - {token_metrics}",
                )
                await self._update_context_metrics()
                return None

            self.last_commit = last_commit
            self.parent_committer = pull_request.user.login
            self.last_committer = await github_api_call(
                lambda: getattr(last_commit.committer, "login", "unknown") or "unknown",
                logger=self.logger,
                log_prefix=self.log_prefix,
            )
            self.last_committer_id = await github_api_call(
                lambda: getattr(last_commit.committer, "id", 0),
                logger=self.logger,
                log_prefix=self.log_prefix,
            )
            self.logger.debug(
                f"{self.log_prefix} Last commit: committer='{self.last_committer}' (ID: {self.last_committer_id})"
            )

            # Store PR SHAs and base ref: prefer webhook payload SHAs when the target branch is unchanged
            # (avoids race condition with live API), but switch pr_base_sha to the live target branch's SHA
            # if the PR was retargeted so pr_base_ref and pr_base_sha always belong to the same branch.
            if self.github_event == "pull_request":
                payload_base = self.hook_data["pull_request"]["base"]
                self.pr_head_sha = self.hook_data["pull_request"]["head"]["sha"]
                live_base_ref, live_base_sha = await github_api_call(
                    lambda: (pull_request.base.ref, pull_request.base.sha),
                    logger=self.logger,
                    log_prefix=self.log_prefix,
                )
                self.pr_base_ref = live_base_ref
                self.pr_base_sha = payload_base["sha"] if payload_base["ref"] == live_base_ref else live_base_sha
            else:
                self.pr_base_sha, self.pr_base_ref, self.pr_head_sha = await asyncio.gather(
                    github_api_call(lambda: pull_request.base.sha, logger=self.logger, log_prefix=self.log_prefix),
                    github_api_call(lambda: pull_request.base.ref, logger=self.logger, log_prefix=self.log_prefix),
                    github_api_call(lambda: pull_request.head.sha, logger=self.logger, log_prefix=self.log_prefix),
                )

            if self.github_event == "pull_request" and self.hook_data.get("action") in (
                "opened",
                "ready_for_review",
            ):
                await self.load_welcome_extra_info_from_file()

            # Staleness check for synchronize: skip before expensive clone + CI/CD
            # when the PR already has newer commits than this webhook's payload.
            if (
                self.github_event == "pull_request"
                and self.hook_data.get("action") == "synchronize"
                and await is_stale_for_pr(
                    pull_request=pull_request,
                    webhook_sha=self.hook_data["after"],
                    logger=self.logger,
                    log_prefix=self.log_prefix,
                )
            ):
                token_metrics = await self._get_token_metrics()
                self.logger.info(
                    f"{self.log_prefix} Webhook processing completed: "
                    f"pull_request synchronize (stale, skipped) - {token_metrics}",
                )
                await self._update_context_metrics()
                return None

            # Clone repository for local file processing (OWNERS, changed files)
            # For check_run, status, and pull_request_review_thread events,
            # cloning happens later only when needed (inside their respective handlers)
            if self.github_event not in ("check_run", "status", "pull_request_review_thread"):
                await self._clone_repository(pull_request=pull_request)

            if self.github_event == "issue_comment":
                owners_file_handler = OwnersFileHandler(github_webhook=self)
                owners_file_handler = await owners_file_handler.initialize()

                await IssueCommentHandler(
                    github_webhook=self, owners_file_handler=owners_file_handler
                ).process_comment_webhook_data(pull_request=pull_request)
                token_metrics = await self._get_token_metrics()
                self.logger.info(
                    f"{self.log_prefix} Webhook processing completed successfully: issue_comment - {token_metrics}",
                )
                await self._update_context_metrics()
                return None

            elif self.github_event == "pull_request":
                owners_file_handler = OwnersFileHandler(github_webhook=self)
                owners_file_handler = await owners_file_handler.initialize()

                await PullRequestHandler(
                    github_webhook=self, owners_file_handler=owners_file_handler
                ).process_pull_request_webhook_data(pull_request=pull_request)
                token_metrics = await self._get_token_metrics()
                self.logger.info(
                    f"{self.log_prefix} Webhook processing completed successfully: pull_request - {token_metrics}",
                )
                await self._update_context_metrics()
                return None

            elif self.github_event == "pull_request_review":
                owners_file_handler = OwnersFileHandler(github_webhook=self)
                owners_file_handler = await owners_file_handler.initialize()

                await PullRequestReviewHandler(
                    github_webhook=self, owners_file_handler=owners_file_handler
                ).process_pull_request_review_webhook_data(
                    pull_request=pull_request,
                )
                token_metrics = await self._get_token_metrics()
                self.logger.info(
                    f"{self.log_prefix} Webhook processing completed successfully: "
                    f"pull_request_review - {token_metrics}",
                )
                await self._update_context_metrics()
                return None

            elif self.github_event == "check_run":
                # Check if we need to process this check_run
                action = self.hook_data.get("action", "")
                if action != "completed":
                    token_metrics = await self._get_token_metrics()
                    self.logger.info(
                        f"{self.log_prefix} "
                        f"Webhook processing completed successfully: check_run (action={action}, skipped) - "
                        f"{token_metrics}",
                    )
                    await self._update_context_metrics()
                    return None

                # Check if this is can-be-merged with non-success conclusion
                check_run_name = self.hook_data.get("check_run", {}).get("name", "")
                check_run_conclusion = self.hook_data.get("check_run", {}).get("conclusion", "")

                if check_run_name == CAN_BE_MERGED_STR and check_run_conclusion != SUCCESS_STR:
                    token_metrics = await self._get_token_metrics()
                    self.logger.info(
                        f"{self.log_prefix} "
                        f"Webhook processing completed successfully: check_run "
                        f"(can-be-merged, conclusion={check_run_conclusion}, skipped) - {token_metrics}",
                    )
                    await self._update_context_metrics()
                    return None

                # Staleness check: skip if the check_run targets an old commit.
                # When the fast-path in get_pull_request() already verified the
                # SHA matches, skip the redundant API call.
                check_run_head_sha = self.hook_data["check_run"]["head_sha"]
                if not self._check_run_sha_verified and await is_stale_for_pr(
                    pull_request=pull_request,
                    webhook_sha=check_run_head_sha,
                    logger=self.logger,
                    log_prefix=self.log_prefix,
                ):
                    token_metrics = await self._get_token_metrics()
                    self.logger.info(
                        f"{self.log_prefix} Webhook processing completed: "
                        f"check_run (stale commit {check_run_head_sha[:7]}, skipped) - {token_metrics}",
                    )
                    await self._update_context_metrics()
                    return None

                # Only clone repository when we actually need it (action is completed and processing is needed)
                await self._clone_repository(pull_request=pull_request)

                owners_file_handler = OwnersFileHandler(github_webhook=self)
                owners_file_handler = await owners_file_handler.initialize()
                handled = await CheckRunHandler(
                    github_webhook=self, owners_file_handler=owners_file_handler
                ).process_pull_request_check_run_webhook_data(pull_request=pull_request)
                if handled:
                    if self.hook_data["check_run"]["name"] != CAN_BE_MERGED_STR:
                        pr_number = await github_api_call(
                            lambda: pull_request.number, logger=self.logger, log_prefix=self.log_prefix
                        )
                        await _merge_check_debouncer.schedule(
                            repo_full_name=self.repository_full_name,
                            pr_number=pr_number,
                            callback=lambda: PullRequestHandler(
                                github_webhook=self, owners_file_handler=owners_file_handler
                            ).check_if_can_be_merged(pull_request=pull_request),
                            logger=self.logger,
                            log_prefix=self.log_prefix,
                        )
                # Log completion regardless of whether check run was processed or skipped
                token_metrics = await self._get_token_metrics()
                self.logger.info(
                    f"{self.log_prefix} Webhook processing completed successfully: check_run - {token_metrics}",
                )
                await self._update_context_metrics()
                return None

            elif self.github_event == "status":
                # Pending state already filtered by early exit above — only terminal states reach here
                state = self.hook_data["state"]
                context_name = self.hook_data["context"]

                # Staleness check: skip if the status targets an old commit
                status_sha = self.hook_data["sha"]
                if await is_stale_for_pr(
                    pull_request=pull_request,
                    webhook_sha=status_sha,
                    logger=self.logger,
                    log_prefix=self.log_prefix,
                ):
                    token_metrics = await self._get_token_metrics()
                    self.logger.info(
                        f"{self.log_prefix} Webhook processing completed: "
                        f"status (stale commit {status_sha[:7]}, skipped) - {token_metrics}",
                    )
                    await self._update_context_metrics()
                    return None

                self.logger.info(
                    f"{self.log_prefix} Status check '{context_name}' reached terminal state ({state}), "
                    f"re-evaluating can-be-merged"
                )

                await self._recheck_merge_eligibility_debounced(pull_request=pull_request)

                token_metrics = await self._get_token_metrics()
                self.logger.info(
                    f"{self.log_prefix} Webhook processing completed successfully: status - {token_metrics}",
                )
                await self._update_context_metrics()
                return None

            elif self.github_event == "pull_request_review_thread":
                # Action already filtered above (only resolved/unresolved reach here)
                action = self.hook_data["action"]
                self.logger.info(f"{self.log_prefix} Review thread {action}, re-evaluating can-be-merged")

                await self._recheck_merge_eligibility_debounced(pull_request=pull_request)

                token_metrics = await self._get_token_metrics()
                self.logger.info(
                    f"{self.log_prefix} Webhook processing completed successfully: "
                    f"pull_request_review_thread - {token_metrics}",
                )
                await self._update_context_metrics()
                return None

        else:
            # Log warning when no PR found
            self.logger.warning(
                f"{self.log_prefix} No pull request found for {self.github_event} event - skipping processing"
            )
            token_metrics = await self._get_token_metrics()
            self.logger.info(f"{self.log_prefix} Webhook processing completed: no PR found - {token_metrics}")
            await self._update_context_metrics()
            return None

    async def get_api_users(self) -> list[str | None]:
        apis_and_tokens = get_apis_and_tokes_from_config(config=self.config)

        async def check_token(api: github.Github, token: str) -> str | None:
            """Check a single API token and return the user login if valid, None otherwise."""
            token_suffix = f"...{token[-4:]}" if token else "unknown"
            try:
                # validate_token() re-confirms validity on every call, so a since-revoked
                # token drops out of the auto-verified and trusted-committer lists instead
                # of gating auto-merge. It uses GET /rate_limit, which authenticates but is
                # not charged against the core rate limit - this used to spend one core
                # request per token per webhook just to read a login that never changes.
                login = await asyncio.to_thread(validate_token, api, token, self.logger, self.log_prefix)
            except Exception as ex:
                self.logger.exception(
                    f"{self.log_prefix} Failed to get API user for token ending in '{token_suffix}', skipping. {ex}"
                )
                return None

            return login

        return await asyncio.gather(*[check_token(api, token) for api, token in apis_and_tokens])

    def prepare_log_prefix(self, pull_request: PullRequest | None = None) -> str:
        return prepare_log_prefix(
            event_type=self.github_event,
            delivery_id=self.x_github_delivery,
            repository_name=self.repository_name,
            api_user=self.api_user,
            pr_number=pull_request.number if pull_request else None,
            data_dir=self.config.data_dir,
        )

    def _repo_data_from_config(self, repository_config: dict[str, Any]) -> None:
        self.logger.debug(f"Read config for repository {self.repository_name}")

        # Server-side only: the app the server authenticates as is fixed by the server's
        # configuration (the app JWT is server-held). Resolving this with the repository-local
        # extra_dict would let a repo-local `github-app-id` override make `/merge` trust check
        # runs created by a different app.
        self.github_app_id: str = self.config.get_value("github-app-id")
        # Server-side only: global concurrency limit for heavy checks across all workers.
        raw_max_concurrent_checks = self.config.root_data.get("max-concurrent-checks")
        self.max_concurrent_checks: int = (
            raw_max_concurrent_checks
            if isinstance(raw_max_concurrent_checks, int)
            and not isinstance(raw_max_concurrent_checks, bool)
            and raw_max_concurrent_checks >= 1
            else DEFAULT_MAX_CONCURRENT_CHECKS
        )
        _pypi = self.config.get_value(value="pypi", extra_dict=repository_config)
        self.pypi: dict[str, str] = _pypi if isinstance(_pypi, dict) else {}
        self.verified_job: bool = self.config.get_value(
            value="verified-job", return_on_none=True, extra_dict=repository_config
        )
        _tox = self.config.get_value(value="tox", extra_dict=repository_config)
        tox_config = dict(_tox) if isinstance(_tox, dict) else {}
        self.tox_args: str = tox_config.pop("args", "")
        has_nested_python_version = "python-version" in tox_config
        _tox_python_version_nested = tox_config.pop("python-version", "")
        _tox_python_version_legacy = self.config.get_value(value="tox-python-version", extra_dict=repository_config)
        self.tox_python_version: str = (
            _tox_python_version_nested if has_nested_python_version else _tox_python_version_legacy
        )
        self.tox: dict[str, str] = tox_config

        if not has_nested_python_version and _tox_python_version_legacy:
            self.logger.warning("'tox-python-version' is deprecated, use 'python-version' under 'tox' instead")
        self.slack_webhook_url: str = self.config.get_value(value="slack-webhook-url", extra_dict=repository_config)

        _container = self.config.get_value(value="container", return_on_none={}, extra_dict=repository_config)
        self.build_and_push_container: dict[str, Any] = _container if isinstance(_container, dict) else {}
        if self.build_and_push_container:
            self.container_repository_username: str = self.build_and_push_container["username"]
            self.container_repository_password: str = self.build_and_push_container["password"]
            self.container_repository: str = self.build_and_push_container["repository"]
            self.dockerfile: str = self.build_and_push_container.get("dockerfile", "Dockerfile")
            self.container_context: str = self.build_and_push_container.get("context", "")
            self.container_tag: str = self.build_and_push_container.get("tag", "latest")
            _build_args = self.build_and_push_container.get("build-args", [])
            _cmd_args = self.build_and_push_container.get("args", [])
            # Normalize to lists
            if isinstance(_build_args, str):
                _build_args = [a for a in shlex.split(_build_args) if a]
            elif not isinstance(_build_args, list):
                _build_args = []
            if isinstance(_cmd_args, str):
                _cmd_args = [a for a in shlex.split(_cmd_args) if a]
            elif not isinstance(_cmd_args, list):
                _cmd_args = []
            self.container_build_args: list[str] = [str(a) for a in _build_args]
            self.container_command_args: list[str] = [str(a) for a in _cmd_args]
            self.container_release: bool = self.build_and_push_container.get("release", False)

            _oci_annotations = self.build_and_push_container.get("oci-annotations", {})
            self.container_oci_annotations_enabled: bool = _oci_annotations.get("enabled", False)
            _static = _oci_annotations.get("static", {})
            self.container_oci_static_annotations: dict[str, str] = {str(k): str(v) for k, v in _static.items()}
            _auto = _oci_annotations.get("auto", {})
            self.container_oci_auto_annotations: dict[str, bool] = {
                "created": _auto.get("created", True),
                "source": _auto.get("source", True),
                "revision": _auto.get("revision", True),
                "version": _auto.get("version", True),
                "title": _auto.get("title", True),
            }

        self.pre_commit: bool = self.config.get_value(
            value="pre-commit", return_on_none=False, extra_dict=repository_config
        )

        # Load and validate custom check runs
        raw_custom_checks = self.config.get_value(
            value="custom-check-runs", return_on_none=[], extra_dict=repository_config
        )
        self.custom_check_runs: list[dict[str, Any]] = self._validate_custom_check_runs(raw_custom_checks)
        self.skip_checks_if_only_changed = self._skip_checks_rules(
            scopes=(repository_config, self.config.repository_data, self.config.root_data)
        )

        _auto_users = self.config.get_value(
            value="auto-verified-and-merged-users", return_on_none=[], extra_dict=repository_config
        )
        self.auto_verified_and_merged_users: list[str] = _auto_users if isinstance(_auto_users, list) else []
        # Server-side opt-in only: resolved WITHOUT the repository-local extra_dict
        # (.github-webhook-server.yaml). That file is controlled by repository maintainers, and a
        # repository-local `allow-merge-command: true` must never enable /merge when the server's
        # global or per-repository configuration leaves it disabled — merging is a server trust
        # decision, not a maintainer-controlled behaviour.
        self.allow_merge_command: bool = self.config.get_value("allow-merge-command", return_on_none=False)
        # Same server-side-only resolution: the merge method is a server policy decision,
        # not a maintainer-controlled behaviour. Schema enum guarantees a lowercase value.
        self.merge_command_method: str = self.config.get_value("merge-command-method", return_on_none="squash")
        self.auto_verify_cherry_picked_prs: bool = self.config.get_value(
            value="auto-verify-cherry-picked-prs", return_on_none=True, extra_dict=repository_config
        )
        _required_labels = self.config.get_value(
            value="can-be-merged-required-labels", return_on_none=[], extra_dict=repository_config
        )
        self.can_be_merged_required_labels: list[str] = _required_labels if isinstance(_required_labels, list) else []
        self.conventional_title: str = self.config.get_value(value="conventional-title", extra_dict=repository_config)
        self.ai_features: dict[str, Any] | None = self.config.get_value(
            value="ai-features", return_on_none=None, extra_dict=repository_config
        )
        _security_checks: dict[str, Any] | None = self.config.get_value(
            value="security-checks", return_on_none=None, extra_dict=repository_config
        )
        _security_config = _security_checks if isinstance(_security_checks, dict) else {}
        _suspicious_paths = _security_config.get("suspicious-paths", DEFAULT_SUSPICIOUS_PATHS)
        self.security_suspicious_paths: list[str] = (
            [str(p).strip() for p in _suspicious_paths if isinstance(p, (str, int, float)) and str(p).strip()]
            if isinstance(_suspicious_paths, list)
            else DEFAULT_SUSPICIOUS_PATHS
        )
        _committer_check_raw = _security_config.get("committer-identity-check", True)
        if not isinstance(_committer_check_raw, bool):
            self.logger.warning(
                f"{self.log_prefix} security-checks.committer-identity-check must be boolean, "
                f"got {type(_committer_check_raw).__name__}. Defaulting to true."
            )
            _committer_check_raw = True
        self.security_committer_identity_check: bool = _committer_check_raw
        _mandatory_raw = _security_config.get("mandatory", True)
        if not isinstance(_mandatory_raw, bool):
            self.logger.warning(
                f"{self.log_prefix} security-checks.mandatory must be boolean, got {type(_mandatory_raw).__name__}. "
                "Defaulting to true."
            )
            _mandatory_raw = True
        self.security_mandatory: bool = _mandatory_raw

        _trusted_committers = _security_config.get("trusted-committers", [])
        if not isinstance(_trusted_committers, list):
            self.logger.warning(
                f"{self.log_prefix} security-checks.trusted-committers must be array, "
                f"got {type(_trusted_committers).__name__}. Defaulting to empty list."
            )
            _trusted_committers = []
        self.security_trusted_committers: list[str] = [
            str(entry).strip().lower()
            for entry in _trusted_committers
            if isinstance(entry, (str, int, float)) and not isinstance(entry, bool) and str(entry).strip()
        ]

        _auto_merge_prs = self.config.get_value(
            value="set-auto-merge-prs", return_on_none=[], extra_dict=repository_config
        )
        self.set_auto_merge_prs: list[str] = _auto_merge_prs if isinstance(_auto_merge_prs, list) else []
        self.minimum_lgtm: int = self.config.get_value(
            value="minimum-lgtm", return_on_none=0, extra_dict=repository_config
        )
        # Load global create_issue_for_new_pr setting as fallback
        global_create_issue_for_new_pr: bool = self.config.get_value(
            value="create-issue-for-new-pr", return_on_none=True
        )
        # Repository-specific setting overrides global setting
        self.create_issue_for_new_pr: bool = self.config.get_value(
            value="create-issue-for-new-pr", return_on_none=global_create_issue_for_new_pr, extra_dict=repository_config
        )

        # Load global cherry_pick_assign_to_pr_author setting as fallback
        global_cherry_pick_assign: bool = self.config.get_value(
            value="cherry-pick-assign-to-pr-author", return_on_none=True
        )
        # Repository-specific setting overrides global setting
        self.cherry_pick_assign_to_pr_author: bool = self.config.get_value(
            value="cherry-pick-assign-to-pr-author",
            return_on_none=global_cherry_pick_assign,
            extra_dict=repository_config,
        )

        # Read required_conversation_resolution from branch-protection config
        _bp_key = "required_conversation_resolution"
        _bp_raw_default = DEFAULT_BRANCH_PROTECTION[_bp_key]
        if not isinstance(_bp_raw_default, bool):
            raise TypeError(
                f"DEFAULT_BRANCH_PROTECTION[{_bp_key!r}] must be bool, got {type(_bp_raw_default).__name__}"
            )
        _bp_default: bool = _bp_raw_default
        _global_bp: dict[str, Any] = self.config.get_value(value="branch-protection", return_on_none={})
        _global_bp = _global_bp if isinstance(_global_bp, dict) else {}
        _repo_bp: dict[str, Any] = self.config.get_value(
            value="branch-protection", return_on_none={}, extra_dict=repository_config
        )
        _repo_bp = _repo_bp if isinstance(_repo_bp, dict) else {}
        # Repository-level overrides global; default from DEFAULT_BRANCH_PROTECTION
        self.required_conversation_resolution: bool = _bp_default
        for _bp_scope, _bp_dict in [("global", _global_bp), ("repository", _repo_bp)]:
            if _bp_key in _bp_dict:
                _bp_val = _bp_dict[_bp_key]
                if isinstance(_bp_val, bool):
                    self.required_conversation_resolution = _bp_val
                else:
                    _log_prefix = getattr(self, "log_prefix", "")
                    self.logger.warning(
                        f"{_log_prefix} Invalid branch-protection.{_bp_key} value in {_bp_scope} config: "
                        f"{_bp_val!r} (expected bool), keeping current value: {self.required_conversation_resolution}"
                    )

        # Load labels configuration
        _global_labels = self.config.get_value("labels", return_on_none={})
        global_labels_config: dict[str, Any] = _global_labels if isinstance(_global_labels, dict) else {}
        _repo_labels = self.config.get_value("labels", return_on_none={}, extra_dict=repository_config)
        repo_labels_config: dict[str, Any] = _repo_labels if isinstance(_repo_labels, dict) else {}

        # Merge global and repo labels config (repo overrides global)
        merged_labels_config = {**global_labels_config, **repo_labels_config}

        # enabled-labels: if not set, all labels enabled (None means all enabled)
        self.enabled_labels: set[str] | None = None
        _enabled_labels = merged_labels_config.get("enabled-labels")
        if _enabled_labels is not None:
            if isinstance(_enabled_labels, list):
                # Filter non-string entries to avoid TypeError from unhashable items (e.g., dicts from YAML mistakes)
                enabled_set = {x for x in _enabled_labels if isinstance(x, str)}
                dropped = [x for x in _enabled_labels if not isinstance(x, str)]
                if dropped:
                    # Sanitize dropped items for safe logging (avoid large/untrusted YAML blobs)
                    max_repr_len = 50

                    def _sanitize_item(item: Any) -> str:
                        if isinstance(item, dict):
                            keys = list(item.keys())[:5]
                            return f"dict(keys={keys})"
                        if isinstance(item, list):
                            return f"list(len={len(item)})"
                        type_name = type(item).__name__
                        item_repr = repr(item)
                        if len(item_repr) > max_repr_len:
                            item_repr = item_repr[:max_repr_len] + "..."
                        return f"{type_name}({item_repr})"

                    sanitized_dropped = [_sanitize_item(x) for x in dropped]
                    log_prefix = getattr(self, "log_prefix", "")
                    self.logger.warning(
                        f"{log_prefix} Non-string entries in enabled-labels were ignored: {sanitized_dropped}"
                    )
                # Log warning for invalid categories
                invalid = enabled_set - CONFIGURABLE_LABEL_CATEGORIES
                if invalid:
                    log_prefix = getattr(self, "log_prefix", "")
                    self.logger.warning(
                        f"{log_prefix} Invalid label categories in enabled-labels config: {invalid}. "
                        f"Valid categories: {CONFIGURABLE_LABEL_CATEGORIES}"
                    )
                self.enabled_labels = enabled_set & CONFIGURABLE_LABEL_CATEGORIES  # Only keep valid categories

        # colors: deep-merge global defaults with repo overrides
        _global_colors = global_labels_config.get("colors", {})
        _repo_colors = repo_labels_config.get("colors", {})
        global_colors = _global_colors if isinstance(_global_colors, dict) else {}
        repo_colors = _repo_colors if isinstance(_repo_colors, dict) else {}
        merged_colors = {**global_colors, **repo_colors}
        self.label_colors: dict[str, str] = {str(k): str(v) for k, v in merged_colors.items()}

        self.mask_sensitive = self.config.get_value("mask-sensitive-data", return_on_none=True)

        self.welcome_extra_info = self.config.get_value(
            "welcome-extra-info", return_on_none="", extra_dict=repository_config
        )

        _prefix = getattr(self, "log_prefix", "")
        if not isinstance(self.welcome_extra_info, str):
            _type = type(self.welcome_extra_info).__name__
            self.logger.warning(f"{_prefix} welcome-extra-info must be a string, got {_type}. Ignoring.")
            self.welcome_extra_info = ""
        else:
            _byte_len = len(self.welcome_extra_info.encode("utf-8"))
            if _byte_len > _WELCOME_EXTRA_INFO_MAX_BYTES:
                _max = _WELCOME_EXTRA_INFO_MAX_BYTES
                _msg = f"welcome-extra-info exceeds {_max}-byte limit ({_byte_len} bytes). Ignoring."
                self.logger.warning(f"{_prefix} {_msg}")
                self.welcome_extra_info = ""

    async def _build_trusted_committers(self, api_users: list[str | None] | None = None) -> None:
        """Add dynamic entries to trusted-committers list.

        Adds:
        - GitHub App bot login (app_bot_login)
        - GitHub's web-flow system account
        - API user logins from github-tokens

        Static config entries are already loaded in _repo_data_from_config().
        Called once from process() after app_bot_login is initialized.
        """
        # GitHub App bot
        if self.app_bot_login:
            bot = str(self.app_bot_login).strip().lower()
            if bot and bot not in self.security_trusted_committers:
                self.security_trusted_committers.append(bot)

        # GitHub's web-flow system account
        web_flow = GITHUB_WEB_FLOW_LOGIN.lower()
        if web_flow not in self.security_trusted_committers:
            self.security_trusted_committers.append(web_flow)

        # API users from github-tokens
        if api_users is None:
            api_users = await self.get_api_users()
        for user in api_users:
            if user:
                normalized = str(user).strip().lower()
                if normalized and normalized not in self.security_trusted_committers:
                    self.security_trusted_committers.append(normalized)

        self.logger.debug(f"{self.log_prefix} Trusted committers: {self.security_trusted_committers}")

    async def load_welcome_extra_info_from_file(self) -> None:
        """Load welcome extra info from the repo-level welcome message file.

        This file takes priority over all config-based welcome-extra-info settings.
        File must be UTF-8 and at most _WELCOME_EXTRA_INFO_MAX_BYTES bytes (10 KB).
        """
        try:
            _path = await github_api_call(
                lambda: self.repository.get_contents(_WELCOME_EXTRA_INFO_FILENAME),
                logger=self.logger,
                log_prefix=self.log_prefix,
            )
            content_file = _path[0] if isinstance(_path, list) else _path

            file_size = await github_api_call(lambda: content_file.size, logger=self.logger, log_prefix=self.log_prefix)
            if file_size > _WELCOME_EXTRA_INFO_MAX_BYTES:
                self.logger.warning(
                    f"{self.log_prefix} {_WELCOME_EXTRA_INFO_FILENAME} is too large "
                    f"({file_size} bytes, max {_WELCOME_EXTRA_INFO_MAX_BYTES}). Skipping file, using config value."
                )
                return

            raw_content = await github_api_call(
                lambda: content_file.decoded_content, logger=self.logger, log_prefix=self.log_prefix
            )
            decoded = raw_content.decode("utf-8").strip()
            self.welcome_extra_info = decoded
            if decoded:
                self.logger.info(
                    f"{self.log_prefix} Loaded welcome extra info from {_WELCOME_EXTRA_INFO_FILENAME} "
                    f"({len(decoded)} chars)"
                )
            else:
                self.logger.info(
                    f"{self.log_prefix} Empty {_WELCOME_EXTRA_INFO_FILENAME} found, "
                    "suppressing config-based welcome extra info"
                )
        except UnknownObjectException:
            self.logger.debug(f"{self.log_prefix} {_WELCOME_EXTRA_INFO_FILENAME} not found, using config value")
        except UnicodeDecodeError:
            self.logger.warning(f"{self.log_prefix} {_WELCOME_EXTRA_INFO_FILENAME} is not valid UTF-8, skipping file")
        except Exception:
            self.logger.exception(f"{self.log_prefix} Error loading {_WELCOME_EXTRA_INFO_FILENAME}, using config value")

    async def get_pull_request(self, number: int | None = None) -> PullRequest | None:
        if number:
            self.logger.debug(f"{self.log_prefix} Attempting to get PR by number: {number}")
            return await github_api_call(
                self.repository.get_pull, number, logger=self.logger, log_prefix=self.log_prefix
            )

        # Try to get PR number from hook_data
        self.logger.debug(f"{self.log_prefix} Attempting to get PR from webhook payload")
        pr_data = self.hook_data.get("pull_request") or self.hook_data.get("issue", {})
        if pr_data and isinstance(pr_data, dict):
            pr_number = pr_data.get("number")
            if pr_number:
                self.logger.debug(f"{self.log_prefix} Found PR number in payload: {pr_number}")
                try:
                    return await github_api_call(
                        self.repository.get_pull, pr_number, logger=self.logger, log_prefix=self.log_prefix
                    )
                except GithubException as ex:
                    self.logger.debug(f"{self.log_prefix} Failed to get PR {pr_number} from payload: {ex}")
            else:
                self.logger.debug(f"{self.log_prefix} No PR number found in payload")
        else:
            self.logger.debug(f"{self.log_prefix} No PR data in webhook payload")

        def _get_pr_head_sha(pr: PullRequest) -> str:
            return pr.head.sha

        if self.github_event == "check_run":
            head_sha = self.hook_data["check_run"]["head_sha"]

            # Fast-path: use the pull_requests array from the webhook payload
            # (GitHub populates this when the app has pull-request read permissions).
            # Avoids the expensive O(N) open-PR iteration + N head-SHA fetches.
            payload_prs: list[dict[str, Any]] = self.hook_data["check_run"].get("pull_requests", [])
            payload_had_prs = False
            for pr_data in payload_prs:
                pr_number = pr_data.get("number")
                if pr_number:
                    payload_had_prs = True
                    try:
                        pr = await github_api_call(
                            self.repository.get_pull, pr_number, logger=self.logger, log_prefix=self.log_prefix
                        )
                        pr_head = await github_api_call(
                            lambda _pr=pr: _pr.head.sha, logger=self.logger, log_prefix=self.log_prefix
                        )
                        if pr_head == head_sha:
                            self.logger.debug(
                                f"{self.log_prefix} Found PR #{pr_number} via check_run payload fast-path"
                            )
                            self._check_run_sha_verified = True
                            return pr
                        self.logger.info(
                            f"{self.log_prefix} Stale check_run for PR #{pr_number}: payload SHA "
                            f"{head_sha[:7]} != current HEAD {pr_head[:7]}"
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        self.logger.exception(
                            f"{self.log_prefix} Fast-path PR lookup failed for #{pr_number}, "
                            "falling back to open-PR scan"
                        )
                        payload_had_prs = False
                        break

            # All payload PRs checked and none matched — check_run is stale
            if payload_had_prs:
                self.logger.info(
                    f"{self.log_prefix} All payload PRs have moved past check_run SHA {head_sha[:7]} — skipping"
                )
                return None

            # Slow-path: iterate all open PRs when payload doesn't include pull_requests
            self.logger.debug(f"{self.log_prefix} Searching open PRs for check_run head SHA: {head_sha}")
            open_pulls = await github_api_call(
                lambda: list(self.repository.get_pulls(state="open")), logger=self.logger, log_prefix=self.log_prefix
            )
            head_shas = await asyncio.gather(
                *(
                    github_api_call(_get_pr_head_sha, pr, logger=self.logger, log_prefix=self.log_prefix)
                    for pr in open_pulls
                )
            )
            for _pull_request, pr_head_sha in zip(open_pulls, head_shas, strict=False):
                if pr_head_sha == head_sha:
                    self.logger.debug(
                        f"{self.log_prefix} Found pull request {_pull_request.title} "
                        f"[{_pull_request.number}] for check run "
                        f"{self.hook_data['check_run']['name']}"
                    )
                    return _pull_request
            self.logger.debug(f"{self.log_prefix} No open PR found matching check_run head SHA")

        if self.github_event == "status":
            sha = self.hook_data["sha"]

            # Fast-path: use commit.get_pulls() API to find PRs for this SHA.
            # This is O(2) API calls instead of O(N+1) for the open-PR scan.
            try:
                commit_obj = await github_api_call(
                    self.repository.get_commit, sha, logger=self.logger, log_prefix=self.log_prefix
                )
                commit_pulls = await github_api_call(
                    lambda: list(commit_obj.get_pulls()),
                    logger=self.logger,
                    log_prefix=self.log_prefix,
                )
                for pr in commit_pulls:
                    pr_state = await github_api_call(
                        lambda _pr=pr: _pr.state, logger=self.logger, log_prefix=self.log_prefix
                    )
                    if pr_state != "open":
                        continue

                    pr_number = await github_api_call(
                        lambda _pr=pr: _pr.number, logger=self.logger, log_prefix=self.log_prefix
                    )
                    pr_head = await github_api_call(
                        lambda _pr=pr: _pr.head.sha, logger=self.logger, log_prefix=self.log_prefix
                    )
                    if pr_head == sha:
                        self.logger.debug(f"{self.log_prefix} Found PR #{pr_number} via status commit fast-path")
                        return pr
                    self.logger.info(
                        f"{self.log_prefix} Stale status for PR #{pr_number}: status SHA "
                        f"{sha[:7]} != current HEAD {pr_head[:7]}"
                    )

                self.logger.debug(f"{self.log_prefix} No open PR found via status commit fast-path")
            except asyncio.CancelledError:
                raise
            except Exception:
                self.logger.exception(f"{self.log_prefix} Status commit fast-path failed, falling back to open-PR scan")
                # Fall through to slow-path

                # Slow-path: iterate all open PRs when commit fast-path fails
                open_pulls = await github_api_call(
                    lambda: list(self.repository.get_pulls(state="open")),
                    logger=self.logger,
                    log_prefix=self.log_prefix,
                )
                head_shas = await asyncio.gather(
                    *(
                        github_api_call(_get_pr_head_sha, pr, logger=self.logger, log_prefix=self.log_prefix)
                        for pr in open_pulls
                    )
                )
                for _pull_request, pr_head_sha in zip(open_pulls, head_shas, strict=False):
                    if pr_head_sha == sha:
                        self.logger.debug(
                            f"{self.log_prefix} Found pull request {_pull_request.title} "
                            f"[{_pull_request.number}] for status context "
                            f"{self.hook_data['context']}"
                        )
                        return _pull_request
                self.logger.debug(f"{self.log_prefix} No open PR found matching status SHA")

        commit: dict[str, Any] = self.hook_data.get("commit", {})
        if commit:
            self.logger.debug(f"{self.log_prefix} Attempting to get PR from commit SHA: {commit.get('sha', 'unknown')}")
            commit_obj = await github_api_call(
                self.repository.get_commit, commit["sha"], logger=self.logger, log_prefix=self.log_prefix
            )
            with contextlib.suppress(Exception):
                pulls = await github_api_call(
                    lambda: list(commit_obj.get_pulls()),
                    logger=self.logger,
                    log_prefix=self.log_prefix,
                )
                if pulls:
                    self.logger.debug(f"{self.log_prefix} Found PR from commit SHA: {pulls[0].number}")
                    return pulls[0]
            self.logger.debug(f"{self.log_prefix} No PR found for commit SHA")
        else:
            self.logger.debug(f"{self.log_prefix} No commit data in webhook payload")

        self.logger.debug(f"{self.log_prefix} All PR lookup strategies exhausted, no PR found")
        return None

    async def get_unresolved_review_threads(self, pr_number: int) -> list[dict[str, Any]]:
        """Fetch unresolved review threads for a PR using GitHub GraphQL API.

        Paginates through all review threads and returns only those that are
        unresolved (including outdated ones), with a URL link to the first comment.

        Args:
            pr_number: The pull request number.

        Returns:
            List of dicts with keys: path, line, url, isOutdated for each
            unresolved thread.

        Raises:
            httpx.HTTPStatusError: If the GraphQL request fails.
            ValueError: If the GraphQL response contains errors or PR not found.
        """
        owner, repo = self.repository_full_name.split("/")
        query = """
        query($owner: String!, $repo: String!, $prNumber: Int!, $cursor: String) {
          repository(owner: $owner, name: $repo) {
            pullRequest(number: $prNumber) {
              reviewThreads(first: 100, after: $cursor) {
                pageInfo {
                  hasNextPage
                  endCursor
                }
                nodes {
                  isResolved
                  isOutdated
                  comments(first: 1) {
                    nodes {
                      url
                      path
                      line
                    }
                  }
                }
              }
            }
          }
        }
        """
        unresolved_threads: list[dict[str, Any]] = []
        cursor: str | None = None

        async with httpx.AsyncClient() as client:
            while True:
                variables: dict[str, Any] = {
                    "owner": owner,
                    "repo": repo,
                    "prNumber": pr_number,
                    "cursor": cursor,
                }
                last_exception: Exception | None = None
                for attempt in range(5):  # max 4 retries
                    try:
                        response = await client.post(
                            "https://api.github.com/graphql",
                            json={"query": query, "variables": variables},
                            headers={
                                "Authorization": f"Bearer {self.token}",
                                "Content-Type": "application/json",
                            },
                            timeout=30.0,
                        )
                        response.raise_for_status()
                        last_exception = None
                        break
                    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout) as ex:
                        last_exception = ex
                        if attempt == 4:
                            break
                        delay = 2 * (2**attempt)
                        self.logger.warning(
                            "%s GraphQL API call failed (attempt %d/%d), retrying in %ds: %s: %s",
                            self.log_prefix,
                            attempt + 1,
                            5,
                            delay,
                            type(ex).__name__,
                            ex,
                        )
                        await asyncio.sleep(delay)
                    except httpx.HTTPStatusError as ex:
                        if ex.response.status_code in (500, 502, 503, 504):
                            last_exception = ex
                            if attempt == 4:
                                break
                            delay = 2 * (2**attempt)
                            self.logger.warning(
                                "%s GraphQL API call failed (attempt %d/%d), retrying in %ds: HTTP %d",
                                self.log_prefix,
                                attempt + 1,
                                5,
                                delay,
                                ex.response.status_code,
                            )
                            await asyncio.sleep(delay)
                        else:
                            raise

                if last_exception is not None:
                    raise last_exception
                data = response.json()

                if "errors" in data:
                    raise ValueError(f"GraphQL errors: {data['errors']}")

                repo_data = data["data"]["repository"]
                if repo_data is None:
                    raise ValueError(f"Repository {self.repository_full_name} not found or inaccessible")

                pr_data = repo_data["pullRequest"]
                if pr_data is None:
                    raise ValueError(f"Pull request #{pr_number} not found in {self.repository_full_name}")

                review_threads = pr_data["reviewThreads"]
                threads: list[dict[str, Any]] = review_threads["nodes"]

                for thread in threads:
                    if not thread["isResolved"]:
                        comments = thread.get("comments", {}).get("nodes", [])
                        first_comment = comments[0] if comments else {}
                        unresolved_threads.append({
                            "path": first_comment.get("path"),
                            "line": first_comment.get("line"),
                            "url": first_comment.get("url"),
                            "isOutdated": thread["isOutdated"],
                        })

                page_info = review_threads["pageInfo"]
                if not page_info["hasNextPage"]:
                    break

                cursor = page_info["endCursor"]
                if not cursor:
                    raise ValueError(
                        f"GitHub GraphQL pagination invariant broken for PR #{pr_number}: "
                        "hasNextPage=True with null endCursor"
                    )

        return unresolved_threads

    async def _get_last_commit(self, pull_request: PullRequest) -> Commit | None:
        """Return the last commit of the pull request, or None if it has no commits.

        A PR whose head branch is level with its base branch can legitimately have zero
        commits; callers must treat None as "nothing to process".
        """
        commits = await github_api_call(
            lambda: list(pull_request.get_commits()),
            logger=self.logger,
            log_prefix=self.log_prefix,
        )
        if not commits:
            pr_number = await github_api_call(
                lambda: pull_request.number, logger=self.logger, log_prefix=self.log_prefix
            )
            self.logger.warning(f"{self.log_prefix} Pull request #{pr_number} has no commits")
            return None

        return commits[-1]

    def _should_answer_empty_pr_command(self) -> bool:
        """Return True when an empty PR's webhook should get a no-commits notice.

        All four conditions are required:

        1. ``self.github_event == "issue_comment"`` - only a comment can ask for something.
        2. ``self.hook_data["action"] == "created"`` - edits and deletions are not commands.
        3. the comment body (stripped) starts with ``/`` - only real commands are answered.
        4. the sender is not us - our own comments must never be answered. Our notice is
           itself a created ``issue_comment``, so answering it would loop until the API
           quota burns (observed: 59 duplicated notices). Two identities count as us:
           a login ending with ``[bot]`` (GitHub App comments) and any login in
           ``self.api_users`` (every configured token identity, not just the one token
           selected for this delivery by rate limit).

        The command and self exclusions are what stop that loop; the notice is skipped
        silently for prose and for our own comments.
        """
        comment_body = self.hook_data.get("comment", {}).get("body") or ""
        sender_login = str(self.hook_data.get("sender", {}).get("login", ""))
        return (
            self.github_event == "issue_comment"
            and self.hook_data.get("action") == "created"
            and comment_body.strip().startswith("/")
            and not sender_login.endswith("[bot]")
            and sender_login.lower() not in self.api_users
        )

    @staticmethod
    def _comment_with_details(title: str, body: str) -> str:
        return f"""
<details>
<summary>{title}</summary>
    {body}
</details>
        """

    def container_repository_and_tag(
        self, is_merged: bool = False, tag: str = "", pull_request: PullRequest | None = None
    ) -> str | None:
        if not tag:
            if not pull_request:
                return None

            if is_merged:
                pull_request_branch = pull_request.base.ref
                tag = (
                    pull_request_branch
                    if pull_request_branch not in (OTHER_MAIN_BRANCH, "main")
                    else self.container_tag
                )
            else:
                tag = f"pr-{pull_request.number}"

        if tag:
            self.logger.debug(f"{self.log_prefix} container tag is: {tag}")
            return f"{self.container_repository}:{tag}"

        self.logger.error(f"{self.log_prefix} container tag not found")
        return None

    @property
    def _current_pull_request_supported_retest(self) -> list[str]:
        current_pull_request_supported_retest: list[str] = []

        if self.tox:
            current_pull_request_supported_retest.append(TOX_STR)

        if self.build_and_push_container:
            current_pull_request_supported_retest.append(BUILD_CONTAINER_STR)

        if self.pypi:
            current_pull_request_supported_retest.append(PYTHON_MODULE_INSTALL_STR)

        if self.pre_commit:
            current_pull_request_supported_retest.append(PRE_COMMIT_STR)

        if self.conventional_title:
            current_pull_request_supported_retest.append(CONVENTIONAL_TITLE_STR)

        # Add custom check runs
        # Note: custom checks are validated in _validate_custom_check_runs()
        # so name is guaranteed to exist
        for custom_check in self.custom_check_runs:
            check_name = custom_check["name"]
            current_pull_request_supported_retest.append(check_name)

        # Add security checks when enabled
        if self.security_committer_identity_check:
            current_pull_request_supported_retest.append(SECURITY_COMMITTER_IDENTITY_STR)

        if self.security_suspicious_paths:
            current_pull_request_supported_retest.append(SECURITY_SUSPICIOUS_PATHS_STR)

        return current_pull_request_supported_retest

    async def cleanup(self) -> None:
        """Clean up temporary resources.

        Explicitly removes the temporary clone directory. This should be called
        when the GithubWebhook instance is no longer needed.
        """
        if self.clone_repo_dir and os.path.exists(self.clone_repo_dir):
            try:
                # Use to_thread for blocking I/O operation
                await asyncio.to_thread(shutil.rmtree, self.clone_repo_dir, ignore_errors=True)
                self.logger.debug(f"{self.log_prefix} Cleaned up temp directory: {self.clone_repo_dir}")
            except Exception as ex:
                self.logger.warning(f"{self.log_prefix} Failed to cleanup temp directory: {ex}")

    def _skip_checks_rules(self, scopes: tuple[dict[str, Any], ...]) -> dict[str, list[str]]:
        """Return the valid `check name -> file patterns` rules of the most specific scope that has the key.

        An invalid rule is dropped as a whole, so its check runs. For the same reason an empty (null)
        value does not fall back to the next scope, which `Config.get_value` would do.
        """
        setting = "skip-checks-if-only-changed"
        raw_rules: object = {}
        for scope in scopes:
            if isinstance(scope, dict) and setting in scope:
                raw_rules = scope[setting]
                break
        if not isinstance(raw_rules, dict):
            self.logger.warning(f"{setting} is not a mapping (got {type(raw_rules).__name__}), ignoring it")
            return {}

        rules: dict[str, list[str]] = {}
        for check_name, patterns in raw_rules.items():
            if check_name in UNSKIPPABLE_CHECK_NAMES:
                self.logger.warning(f"{setting}: '{check_name}' can never be skipped, ignoring it")
                continue
            if (
                not isinstance(patterns, list)
                or not patterns
                or not all(isinstance(pattern, str) and pattern.strip() for pattern in patterns)
            ):
                self.logger.warning(f"{setting}: '{check_name}' must be a list of file patterns, ignoring it")
                continue
            rules[check_name] = patterns
        return rules

    def _validate_custom_check_runs(self, raw_checks: object) -> list[dict[str, Any]]:
        """Validate custom check runs configuration.

        Validates each custom check and returns only valid ones:
        - Checks that 'name' and 'command' fields exist
        - Verifies name doesn't collide with built-in check names
        - Verifies command executable exists on server using shutil.which()
        - Logs warnings for invalid checks and skips them

        Args:
            raw_checks: Custom check configurations from config (should be a list)

        Returns:
            List of validated custom check configurations
        """
        validated_checks: list[dict[str, Any]] = []

        # Type guard: ensure raw_checks is a list
        if not isinstance(raw_checks, list):
            # Use getattr since log_prefix may not be set during early __init__ calls
            prefix = getattr(self, "log_prefix", "")
            self.logger.warning(
                f"{prefix} Custom checks config is not a list (got {type(raw_checks).__name__}), "
                "skipping all custom checks"
            )
            return validated_checks

        seen_names: set[str] = set()

        # Whitelist regex for safe check names: alphanumeric, dots, underscores, hyphens, 1-64 chars
        safe_check_name_pattern = re.compile(r"^[a-zA-Z0-9._-]{1,64}$")

        # Regex to match env-var assignments (e.g., FOO=bar, MY_VAR=123)
        env_assign_re = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

        for check in raw_checks:
            # Type guard: ensure check is a dict before accessing fields
            if not isinstance(check, dict):
                self.logger.warning(f"Custom check entry is not a mapping (got {type(check).__name__}), skipping")
                continue

            # Validate name field
            check_name = check.get("name")
            if not check_name:
                self.logger.warning("Custom check missing required 'name' field, skipping")
                continue

            # Type guard: ensure name is a string (YAML could have int/list/dict)
            if not isinstance(check_name, str):
                self.logger.warning(
                    f"Custom check 'name' field is not a string (got {type(check_name).__name__}), skipping"
                )
                continue

            # Validate name contains only safe characters
            if not safe_check_name_pattern.match(check_name):
                self.logger.warning(f"Custom check name '{check_name}' contains unsafe characters, skipping")
                continue

            # Check for collision with built-in check names
            if check_name in BUILTIN_CHECK_NAMES:
                self.logger.warning(f"Custom check '{check_name}' conflicts with built-in check, skipping")
                continue

            # Check for duplicate custom check names
            if check_name in seen_names:
                self.logger.warning(f"Duplicate custom check name '{check_name}', skipping")
                continue
            seen_names.add(check_name)

            # Validate command field
            command = check.get("command")
            if not command:
                self.logger.warning(f"Custom check '{check_name}' missing required 'command' field, skipping")
                continue

            # Type guard: ensure command is a string (YAML could have int/list/dict)
            if not isinstance(command, str):
                self.logger.warning(
                    f"Custom check '{check_name}' has 'command' field that is not a string "
                    f"(got {type(command).__name__}), skipping"
                )
                continue

            # Strip command once for all subsequent operations
            command = command.strip()

            if not command:
                self.logger.warning(f"Custom check '{check_name}' has empty 'command' field, skipping")
                continue

            # Parse command safely using shlex to handle quoting
            try:
                tokens = shlex.split(command, posix=True)
            except ValueError as ex:
                self.logger.warning(f"Custom check '{check_name}' has invalid shell quoting ({ex}), skipping")
                continue

            # Skip leading env-var assignments to find the real executable
            executable = next((t for t in tokens if not env_assign_re.match(t)), "")
            if not executable:
                self.logger.warning(f"Custom check '{check_name}' has no executable, skipping")
                continue

            # Check if executable exists on server
            if not shutil.which(executable):
                self.logger.warning(
                    f"Custom check '{check_name}' executable '{executable}' not found on server. "
                    f"Please open an issue to request adding this executable to the container, "
                    f"or submit a PR to add it. Skipping check."
                )
                continue

            # Valid check - add to list
            validated_checks.append(check)
            # Don't log raw command - may contain secrets. Only log executable name.
            self.logger.debug(f"Validated custom check '{check_name}' (executable='{executable}')")

        # Summary logging for user visibility
        if validated_checks:
            self.logger.info(f"Loaded {len(validated_checks)} custom check(s): {[c['name'] for c in validated_checks]}")
        if len(validated_checks) < len(raw_checks):
            self.logger.warning(f"Skipped {len(raw_checks) - len(validated_checks)} invalid custom check(s)")

        return validated_checks

    def __del__(self) -> None:
        """Remove the shared clone directory when the webhook object is destroyed.

        GithubWebhook now creates a single clone via tempfile.mkdtemp() and individual
        handlers operate on worktrees created by git_worktree_checkout, which already
        clean up their own directories. Only the base clone directory must be removed
        here to prevent accumulating stale repositories on disk.
        """
        clone_repo_dir = getattr(self, "clone_repo_dir", None)
        if clone_repo_dir and os.path.exists(clone_repo_dir):
            try:
                shutil.rmtree(clone_repo_dir, ignore_errors=True)
                self.logger.debug(f"Cleaned up temp directory (in __del__): {clone_repo_dir}")
            except Exception:
                pass  # Ignore errors during cleanup
