from __future__ import annotations

import asyncio
import hashlib
import shlex
import traceback
from collections.abc import Coroutine
from typing import TYPE_CHECKING, Any

from github import Github, GithubException
from github.PullRequest import PullRequest
from github.Repository import Repository

from webhook_server.libs.handlers.check_run_handler import CheckRunHandler, CheckRunOutput
from webhook_server.libs.handlers.labels_handler import LabelsHandler
from webhook_server.libs.handlers.owners_files_handler import OwnersFileHandler
from webhook_server.libs.handlers.runner_handler import RunnerHandler
from webhook_server.test_oracle import call_test_oracle
from webhook_server.utils.constants import (
    AI_RESOLVED_CONFLICTS_LABEL,
    APPROVED_BY_LABEL_PREFIX,
    AUTOMERGE_LABEL_STR,
    BRANCH_LABEL_PREFIX,
    BUILD_CONTAINER_STR,
    CAN_BE_MERGED_STR,
    CHANGED_REQUESTED_BY_LABEL_PREFIX,
    CHERRY_PICK_LABEL_PREFIX,
    CHERRY_PICKED_LABEL,
    COMMENTED_BY_LABEL_PREFIX,
    CONVENTIONAL_TITLE_STR,
    FAILURE_STR,
    HAS_CONFLICTS_LABEL_STR,
    HOLD_LABEL_STR,
    LABELS_SEPARATOR,
    LGTM_BY_LABEL_PREFIX,
    MANUAL_MERGE_CHECK_RUN_EXTERNAL_ID,
    NEEDS_REBASE_LABEL_STR,
    PRE_COMMIT_STR,
    PYTHON_MODULE_INSTALL_STR,
    SECURITY_COMMITTER_IDENTITY_STR,
    SECURITY_SUSPICIOUS_PATHS_STR,
    SKIPPED_STR,
    SUCCESS_STR,
    TOX_STR,
    UNSKIPPABLE_CHECK_NAMES,
    USER_LABELS_DICT,
    VERIFIED_LABEL_STR,
    WIP_STR,
)
from webhook_server.utils.github_retry import github_api_call
from webhook_server.utils.helpers import _redact_secrets, get_github_client, run_command

if TYPE_CHECKING:
    from webhook_server.libs.github_api import GithubWebhook
    from webhook_server.utils.context import WebhookContext

_background_tasks: set[asyncio.Task[None]] = set()
CONFLICT_COMMENT_MARKER = "<!-- webhook-server:ci-skipped-conflicts -->"


class PullRequestHandler:
    def __init__(self, github_webhook: GithubWebhook, owners_file_handler: OwnersFileHandler):
        self.github_webhook = github_webhook
        self.owners_file_handler = owners_file_handler

        self.hook_data = self.github_webhook.hook_data
        self.logger = self.github_webhook.logger
        self.log_prefix: str = self.github_webhook.log_prefix
        self.repository: Repository = self.github_webhook.repository
        self.ctx: WebhookContext | None = github_webhook.ctx
        self.labels_handler = LabelsHandler(
            github_webhook=self.github_webhook, owners_file_handler=self.owners_file_handler
        )
        self.check_run_handler = CheckRunHandler(
            github_webhook=self.github_webhook, owners_file_handler=self.owners_file_handler
        )
        self.runner_handler = RunnerHandler(
            github_webhook=self.github_webhook, owners_file_handler=self.owners_file_handler
        )
        # Compare API results for this event, keyed by (base_ref, head_ref_full)
        self._compare_cache: dict[tuple[str, str], dict[str, Any] | None] = {}

    async def _is_clean_rebase(self, _pull_request: PullRequest) -> bool:
        """Detect whether a synchronize event is a clean rebase (same code changes on a newer base).

        Compares the sha256 hash of the diff between merge-base..HEAD for both
        the old head (before) and the new head (after). If the hashes match,
        the push was a pure rebase with no code changes.

        Args:
            _pull_request: The GitHub pull request object (unused; kept for caller compatibility).

        Returns:
            True if the push is a clean rebase, False otherwise.
            On any failure (git command, exception, timeout), returns False (conservative).
        """
        try:
            if not self.github_webhook._repo_cloned:
                self.logger.debug(f"{self.log_prefix} Clean rebase detection: skipped, repository not cloned")
                return False

            before_sha: str = self.hook_data["before"]
            after_sha: str = self.hook_data["after"]
            base_ref: str = self.hook_data["pull_request"]["base"]["ref"]
            clone_dir: str = self.github_webhook.clone_repo_dir

            clone_dir_q = shlex.quote(clone_dir)
            before_sha_q = shlex.quote(before_sha)
            after_sha_q = shlex.quote(after_sha)
            base_ref_q = shlex.quote(f"origin/{base_ref}")

            # Step 1: Fetch the old head SHA (may not be in the clone)
            rc, _, _ = await run_command(
                command=f"git -C {clone_dir_q} fetch origin {before_sha_q}",
                log_prefix=self.log_prefix,
                mask_sensitive=self.github_webhook.mask_sensitive,
                timeout=60,
            )
            if not rc:
                self.logger.warning(
                    f"{self.log_prefix} Clean rebase detection: failed to fetch old head {before_sha[:7]}"
                )
                return False

            # Step 2: Get merge-base for old head
            rc, old_merge_base_out, _ = await run_command(
                command=f"git -C {clone_dir_q} merge-base {base_ref_q} {before_sha_q}",
                log_prefix=self.log_prefix,
                mask_sensitive=self.github_webhook.mask_sensitive,
                timeout=60,
            )
            if not rc:
                self.logger.warning(
                    f"{self.log_prefix} Clean rebase detection: failed to find merge-base for old head {before_sha[:7]}"
                )
                return False
            old_merge_base = old_merge_base_out.strip()
            if not old_merge_base:
                self.logger.warning(
                    f"{self.log_prefix} Clean rebase detection: empty merge-base for old head {before_sha[:7]}"
                )
                return False
            old_merge_base_q = shlex.quote(old_merge_base)

            # Step 3: Get merge-base for new head
            rc, new_merge_base_out, _ = await run_command(
                command=f"git -C {clone_dir_q} merge-base {base_ref_q} {after_sha_q}",
                log_prefix=self.log_prefix,
                mask_sensitive=self.github_webhook.mask_sensitive,
                timeout=60,
            )
            if not rc:
                self.logger.warning(
                    f"{self.log_prefix} Clean rebase detection: failed to find merge-base for new head {after_sha[:7]}"
                )
                return False
            new_merge_base = new_merge_base_out.strip()
            if not new_merge_base:
                self.logger.warning(
                    f"{self.log_prefix} Clean rebase detection: empty merge-base for new head {after_sha[:7]}"
                )
                return False
            new_merge_base_q = shlex.quote(new_merge_base)

            # Step 4: Compute diff hash for old range
            rc, old_diff, _ = await run_command(
                command=f"git -C {clone_dir_q} diff --binary {old_merge_base_q}..{before_sha_q}",
                log_prefix=self.log_prefix,
                mask_sensitive=self.github_webhook.mask_sensitive,
                timeout=60,
            )
            if not rc:
                self.logger.warning(f"{self.log_prefix} Clean rebase detection: failed to compute diff for old range")
                return False

            # Step 5: Compute diff hash for new range
            rc, new_diff, _ = await run_command(
                command=f"git -C {clone_dir_q} diff --binary {new_merge_base_q}..{after_sha_q}",
                log_prefix=self.log_prefix,
                mask_sensitive=self.github_webhook.mask_sensitive,
                timeout=60,
            )
            if not rc:
                self.logger.warning(f"{self.log_prefix} Clean rebase detection: failed to compute diff for new range")
                return False

            # Step 6: Compare hashes
            old_hash = hashlib.sha256(old_diff.encode()).hexdigest()
            new_hash = hashlib.sha256(new_diff.encode()).hexdigest()

            is_clean = old_hash == new_hash
            self.logger.info(
                f"{self.log_prefix} Clean rebase detection: "
                f"old_hash={old_hash[:12]}, new_hash={new_hash[:12]}, is_clean_rebase={is_clean}"
            )
            return is_clean
        except asyncio.CancelledError:
            raise
        except Exception:
            self.logger.exception(
                f"{self.log_prefix} Clean rebase detection failed unexpectedly; treating as non-clean"
            )
            return False

    async def _post_clean_rebase_comment(
        self, pull_request: PullRequest, before_sha: str, label_names: list[str]
    ) -> None:
        """Post a comment about clean rebase detection. Best-effort -- failures are logged but don't block CI."""
        try:
            review_labels = [
                name
                for name in label_names
                if name.startswith(APPROVED_BY_LABEL_PREFIX)
                or name.startswith(LGTM_BY_LABEL_PREFIX)
                or name.startswith(COMMENTED_BY_LABEL_PREFIX)
                or name.startswith(CHANGED_REQUESTED_BY_LABEL_PREFIX)
                or name == VERIFIED_LABEL_STR
            ]

            if review_labels:
                labels_str = ", ".join(f"`{lbl}`" for lbl in review_labels)
                comment_body = (
                    f"**Clean rebase detected** \u2014 no code changes compared to "
                    f"previous head (`{before_sha[:7]}`).\n"
                    f"The following labels were preserved: {labels_str}."
                )
            else:
                comment_body = (
                    f"**Clean rebase detected** \u2014 no code changes compared to previous head (`{before_sha[:7]}`)."
                )

            await github_api_call(
                pull_request.create_issue_comment, body=comment_body, logger=self.logger, log_prefix=self.log_prefix
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            self.logger.exception(f"{self.log_prefix} Failed to post clean-rebase comment")

    async def process_pull_request_webhook_data(self, pull_request: PullRequest) -> None:
        hook_action: str = self.hook_data["action"]
        if self.ctx:
            self.ctx.start_step("pr_handler", action=hook_action)

        self.logger.info(f"{self.log_prefix} hook_action is: {hook_action}")
        self.logger.debug(f"{self.log_prefix} pull_request: {pull_request.title} ({pull_request.number})")

        pull_request_data: dict[str, Any] = self.hook_data["pull_request"]

        if hook_action == "edited":
            await self.set_wip_label_based_on_title(pull_request=pull_request)
            if "base" in self.hook_data["changes"]:
                await self._run_checks_no_longer_skippable(pull_request=pull_request)
            if self.github_webhook.conventional_title and self.hook_data["changes"].get("title"):
                self.logger.info(f"{self.log_prefix} PR title changed, running conventional title check")
                await self.runner_handler.run_conventional_title_check(pull_request=pull_request)
            if self.ctx:
                self.ctx.complete_step("pr_handler", action=hook_action)
            return

        if hook_action in ("opened", "reopened", "ready_for_review"):
            tasks: list[Coroutine[Any, Any, Any]] = []

            if hook_action in ("opened", "ready_for_review"):
                welcome_msg = self._prepare_welcome_comment()
                tasks.append(
                    github_api_call(
                        pull_request.create_issue_comment,
                        body=welcome_msg,
                        logger=self.logger,
                        log_prefix=self.log_prefix,
                    )
                )

            tasks.append(self.create_issue_for_new_pull_request(pull_request=pull_request))
            tasks.append(self.set_wip_label_based_on_title(pull_request=pull_request))
            workflow_result_index = len(tasks)
            tasks.append(self.process_opened_or_synchronize_pull_request(pull_request=pull_request))

            results = await asyncio.gather(*tasks, return_exceptions=True)
            for result in results:
                if isinstance(result, Exception):
                    self.logger.error(f"{self.log_prefix} Async task failed: {result}")
            workflow_result = results[workflow_result_index]
            if isinstance(workflow_result, asyncio.CancelledError):
                raise workflow_result
            suppress_downstream_ci_processing = workflow_result is True

            # Set auto merge only after all initialization of a new PR is done.
            await self.set_pull_request_automerge(pull_request=pull_request)

            if hook_action == "opened" and not suppress_downstream_ci_processing:
                task = asyncio.create_task(
                    call_test_oracle(
                        github_webhook=self.github_webhook,
                        pull_request=pull_request,
                        trigger="pr-opened",
                    )
                )
                _background_tasks.add(task)
                task.add_done_callback(_background_tasks.discard)

            if self.ctx:
                self.ctx.complete_step("pr_handler", action=hook_action)
            return

        if hook_action == "synchronize":
            clean_rebase = await self._is_clean_rebase(_pull_request=pull_request)

            if clean_rebase:
                before_sha: str = self.hook_data["before"]
                label_names = [label["name"] for label in pull_request_data.get("labels", [])]
                sync_tasks = [
                    self._post_clean_rebase_comment(
                        pull_request=pull_request, before_sha=before_sha, label_names=label_names
                    ),
                    self.process_opened_or_synchronize_pull_request(
                        pull_request=pull_request, is_clean_rebase=True, label_names=label_names
                    ),
                ]
                workflow_result_index = 1
            else:
                sync_tasks = [
                    self.process_opened_or_synchronize_pull_request(
                        pull_request=pull_request, is_clean_rebase=False, cleanup_conflict_labels=False
                    ),
                    self.remove_labels_when_pull_request_sync(pull_request=pull_request),
                ]
                workflow_result_index = 0

            results = await asyncio.gather(*sync_tasks, return_exceptions=True)

            for result in results:
                if isinstance(result, Exception):
                    self.logger.error(f"{self.log_prefix} Async task failed: {result}")
            workflow_result = results[workflow_result_index]
            if isinstance(workflow_result, asyncio.CancelledError):
                raise workflow_result
            suppress_downstream_ci_processing = workflow_result is True

            if not suppress_downstream_ci_processing:
                task = asyncio.create_task(
                    call_test_oracle(
                        github_webhook=self.github_webhook,
                        pull_request=pull_request,
                        trigger="pr-synchronized",
                    )
                )
                _background_tasks.add(task)
                task.add_done_callback(_background_tasks.discard)

            if self.ctx:
                self.ctx.complete_step("pr_handler", action=hook_action)
            return

        if hook_action == "closed":
            await self.close_issue_for_merged_or_closed_pr(pull_request=pull_request, hook_action=hook_action)
            await self.delete_remote_tag_for_merged_or_closed_pr(pull_request=pull_request)
            if is_merged := pull_request_data.get("merged", False):
                self.logger.info(f"{self.log_prefix} PR is merged")

                labels = await github_api_call(
                    lambda: list(pull_request.labels), logger=self.logger, log_prefix=self.log_prefix
                )
                if cherry_pick_labels := [
                    _label for _label in labels if _label.name.startswith(CHERRY_PICK_LABEL_PREFIX)
                ]:
                    for _label in cherry_pick_labels:
                        target_branch = _label.name.removeprefix(CHERRY_PICK_LABEL_PREFIX)
                        if not target_branch:
                            self.logger.warning(f"{self.log_prefix} Skipping invalid cherry-pick label: {_label.name}")
                            continue
                        await self.runner_handler.cherry_pick(
                            pull_request=pull_request,
                            target_branch=target_branch,
                            assign_to_pr_owner=self.github_webhook.cherry_pick_assign_to_pr_author,
                        )

                await self.runner_handler.run_build_container(
                    push=True,
                    set_check=False,
                    is_merged=is_merged,
                    pull_request=pull_request,
                )

                await self.label_all_opened_pull_requests_merge_state_after_merged()
            if self.ctx:
                self.ctx.complete_step("pr_handler", action=hook_action)
            return

        if hook_action in ("labeled", "unlabeled"):
            _check_for_merge: bool = False
            _user: str | None = None
            action_labeled = hook_action == "labeled"
            labeled = self.hook_data["label"]["name"]
            labeled_lower = labeled.lower()

            if labeled_lower == CAN_BE_MERGED_STR:
                if self.ctx:
                    self.ctx.complete_step("pr_handler", action=hook_action)
                return

            self.logger.info(f"{self.log_prefix} PR {pull_request.number} {hook_action} with {labeled}")
            labels = await github_api_call(
                lambda: list(pull_request.labels), logger=self.logger, log_prefix=self.log_prefix
            )
            self.logger.debug(f"{self.log_prefix} PR labels are {labels}")

            _split_label = labeled.split(LABELS_SEPARATOR, 1)

            if len(_split_label) == 2:
                _label_prefix, _user = _split_label

                if f"{_label_prefix}{LABELS_SEPARATOR}" in (
                    APPROVED_BY_LABEL_PREFIX,
                    LGTM_BY_LABEL_PREFIX,
                    CHANGED_REQUESTED_BY_LABEL_PREFIX,
                ):
                    if (
                        _user
                        in self.owners_file_handler.all_pull_request_reviewers
                        + self.owners_file_handler.all_pull_request_approvers
                        + self.owners_file_handler.root_approvers
                    ):
                        _check_for_merge = True
                        self.logger.debug(
                            f"{self.log_prefix} PR approved by label action, will check for merge. user: {_user}"
                        )

            if self.github_webhook.verified_job and labeled_lower == VERIFIED_LABEL_STR:
                _check_for_merge = True
                self.logger.debug(
                    f"{self.log_prefix} PR verified label action, will check for merge. label: {labeled_lower}"
                )

                if action_labeled:
                    await self.check_run_handler.set_check_success(name=VERIFIED_LABEL_STR)
                else:
                    await self.check_run_handler.set_check_queued(name=VERIFIED_LABEL_STR)

            if labeled_lower in (WIP_STR, HOLD_LABEL_STR, AUTOMERGE_LABEL_STR):
                _check_for_merge = True
                self.logger.debug(f"{self.log_prefix} PR has {labeled_lower} label, will check for merge.")

            # Merge state labels decide whether a PR that is behind its base branch can be merged,
            # so changing one must recompute merge readiness. Otherwise a green can-be-merged from
            # before the base branch moved survives the label that contradicts it.
            if labeled_lower in (NEEDS_REBASE_LABEL_STR, HAS_CONFLICTS_LABEL_STR):
                _check_for_merge = True
                self.logger.debug(f"{self.log_prefix} PR {labeled_lower} label {hook_action}, will check for merge.")

            if _check_for_merge:
                await self.check_if_can_be_merged(pull_request=pull_request)
            if self.ctx:
                self.ctx.complete_step("pr_handler", action=hook_action)
            return

        if self.ctx:
            self.ctx.complete_step("pr_handler", action=hook_action)

    async def set_wip_label_based_on_title(self, pull_request: PullRequest) -> None:
        if pull_request.title.lower().startswith(f"{WIP_STR}:"):
            self.logger.debug(f"{self.log_prefix} Found {WIP_STR} in {pull_request.title}; adding {WIP_STR} label.")
            await self.labels_handler._add_label(pull_request=pull_request, label=WIP_STR)

        else:
            self.logger.debug(
                f"{self.log_prefix} {WIP_STR} not found in {pull_request.title}; removing {WIP_STR} label."
            )
            await self.labels_handler._remove_label(pull_request=pull_request, label=WIP_STR)

    def _prepare_welcome_comment(self) -> str:
        self.logger.info(f"{self.log_prefix} Prepare welcome comment")

        # Check if current user is auto-verified
        is_auto_verified = self.github_webhook.parent_committer in self.github_webhook.auto_verified_and_merged_users
        auto_verified_note = ""
        if is_auto_verified:
            auto_verified_note = (
                "\n"
                "> **Note**: You are an auto-verified user. Your PRs will be automatically verified "
                "and may be auto-merged when all requirements are met.\n"
            )

        # Check if issue creation is enabled
        issue_creation_note = ""
        if self.github_webhook.create_issue_for_new_pr:
            issue_creation_note = (
                "* **Issue Creation**: A tracking issue is created for this PR "
                "and will be closed when the PR is merged or closed"
            )
        else:
            issue_creation_note = "* **Issue Creation**: Disabled for this repository"

        return f"""
{self.github_webhook.issue_url_for_welcome_msg}

## Welcome! 🎉

This pull request will be automatically processed with the following features:{auto_verified_note}

### 🔄 Automatic Actions
* **Reviewer Assignment**: Reviewers are automatically assigned based on the OWNERS file in the repository root
* **Size Labeling**: PR size labels (XS, S, M, L, XL, XXL) are automatically applied based on changes
{issue_creation_note}
{self._prepare_pre_commit_welcome_line}\
* **Branch Labeling**: Branch-specific labels are applied to track the target branch
* **Auto-verification**: Auto-verified users have their PRs automatically marked as verified
{self._prepare_labels_config_welcome_section}\

### 📋 Available Commands

#### PR Status Management
{self._prepare_pr_status_commands_section}

#### Review & Approval
* `/lgtm` - Approve changes (looks good to me)
* `/approve` - Approve PR (approvers only)
{self._prepare_automerge_command_line}\
* `/assign-reviewers` - Assign reviewers based on OWNERS file
* `/assign-reviewer @username` - Assign specific reviewer
* `/check-can-merge` - Check if PR meets merge requirements
{self._prepare_merge_command_line}\

#### Testing & Validation
{self._prepare_retest_welcome_comment}
{self._prepare_container_operations_welcome_section}\
{self._prepare_cherry_pick_section}\

#### Label Management
* `/<label-name>` - Add a label to the PR
* `/<label-name> cancel` - Remove a label from the PR

### ✅ Merge Requirements

This PR will be automatically approved when the following conditions are met:

{self._prepare_merge_requirements}

### 📊 Review Process

<details>
<summary><strong>Approvers and Reviewers</strong></summary>

{self._prepare_owners_welcome_comment()}
</details>

<details>
<summary><strong>Available Labels</strong></summary>

{self._prepare_available_labels_section}
</details>
{self._prepare_ai_features_welcome_section}\
{self._prepare_security_checks_welcome_section}\

### 💡 Tips

{self._prepare_tips_section}
{self._prepare_extra_info_welcome_section}\

For more information, please refer to the project documentation or contact the maintainers.
    """

    def _prepare_owners_welcome_comment(self) -> str:
        body_approvers: str = "**Approvers:**\n"
        body_reviewers: str = "**Reviewers:**\n"

        for _approver in self.owners_file_handler.all_pull_request_approvers:
            body_approvers += f" * {_approver}\n"

        for _reviewer in self.owners_file_handler.all_pull_request_reviewers:
            body_reviewers += f" * {_reviewer}\n"

        return f"""
{body_approvers}

{body_reviewers}
"""

    @property
    def _prepare_retest_welcome_comment(self) -> str:
        retest_msg: str = ""

        if self.github_webhook.tox:
            retest_msg += f" * `/retest {TOX_STR}` - Run Python test suite with tox\n"

        if self.github_webhook.build_and_push_container:
            retest_msg += f" * `/retest {BUILD_CONTAINER_STR}` - Rebuild and test container image\n"

        if self.github_webhook.pypi:
            retest_msg += f" * `/retest {PYTHON_MODULE_INSTALL_STR}` - Test Python package installation\n"

        if self.github_webhook.pre_commit:
            retest_msg += f" * `/retest {PRE_COMMIT_STR}` - Run pre-commit hooks and checks\n"

        if self.github_webhook.conventional_title:
            retest_msg += f" * `/retest {CONVENTIONAL_TITLE_STR}` - Validate commit message format\n"

        # Add custom check runs (both mandatory and optional)
        for custom_check in self.github_webhook.custom_check_runs:
            check_name = custom_check["name"]
            is_mandatory = custom_check.get("mandatory", True)
            status_indicator = "" if is_mandatory else " (optional)"
            retest_msg += f" * `/retest {check_name}` - {check_name}{status_indicator}\n"

        if retest_msg:
            retest_msg += " * `/retest all` - Run all available tests\n"

        return " * No retest actions are configured for this repository" if not retest_msg else retest_msg

    @property
    def _prepare_pre_commit_welcome_line(self) -> str:
        if self.github_webhook.pre_commit:
            return (
                "* **Pre-commit Checks**: [pre-commit](https://pre-commit.ci/) runs automatically "
                "if `.pre-commit-config.yaml` exists\n"
            )
        return ""

    @property
    def _prepare_container_operations_welcome_section(self) -> str:
        if self.github_webhook.build_and_push_container:
            return """
#### Container Operations
* `/build-and-push-container` - Build and push container image (tagged with PR number)
  * Supports additional build arguments: `/build-and-push-container --build-arg KEY=value`

"""
        return "\n"

    @property
    def _prepare_labels_config_welcome_section(self) -> str:
        """Prepare the labels configuration section for the welcome comment."""
        enabled_labels = self.github_webhook.enabled_labels

        if enabled_labels is None:
            return "* **Labels**: All label categories are enabled (default configuration)\n"

        if not enabled_labels:
            return "* **Labels**: All configurable labels are disabled (only reviewed-by labels are active)\n"

        enabled_list = ", ".join(f"`{label}`" for label in sorted(enabled_labels))
        return f"* **Labels**: Enabled categories: {enabled_list}\n"

    @property
    def _prepare_pr_status_commands_section(self) -> str:
        """Prepare the PR Status Management commands section for the welcome comment.

        Only shows commands for enabled labels.
        """
        commands: list[str] = []

        if self.labels_handler.is_label_enabled(WIP_STR):
            commands.append("* `/wip` - Mark PR as work in progress (adds WIP: prefix to title)")
            commands.append("* `/wip cancel` - Remove work in progress status")

        if self.labels_handler.is_label_enabled(HOLD_LABEL_STR):
            commands.append("* `/hold` - Block PR merging (PR author or approvers)")
            commands.append("* `/hold cancel` - Unblock PR merging (PR author or approvers)")

        if self.labels_handler.is_label_enabled(VERIFIED_LABEL_STR):
            commands.append("* `/verified` - Mark PR as verified")
            commands.append("* `/verified cancel` - Remove verification status")

        # These commands are always available
        commands.append(
            "* `/reprocess` - Trigger complete PR workflow reprocessing "
            "(useful if webhook failed or configuration changed)"
        )
        commands.append("* `/regenerate-welcome` - Regenerate this welcome message")

        if self.github_webhook.security_mandatory:
            commands.append("* `/security-override` - Set security check runs to pass (maintainers only)")
            commands.append("* `/security-override cancel` - Re-run security checks")

        return "\n".join(commands)

    @property
    def _prepare_available_labels_section(self) -> str:
        """Prepare the Available Labels section for the welcome comment.

        Only shows labels that are enabled.
        """
        enabled_user_labels = [
            label for label in USER_LABELS_DICT.keys() if self.labels_handler.is_label_enabled(label)
        ]

        if not enabled_user_labels:
            return "No configurable labels are enabled for this repository."

        return "".join([f" * {label}\n" for label in enabled_user_labels])

    @property
    def _prepare_tips_section(self) -> str:
        """Prepare the Tips section for the welcome comment.

        Only shows tips for enabled labels.
        """
        tips: list[str] = []

        if self.labels_handler.is_label_enabled(WIP_STR):
            tips.append("* **WIP Status**: Use `/wip` when your PR is not ready for review")

        if self.labels_handler.is_label_enabled(VERIFIED_LABEL_STR):
            tips.append(
                "* **Verification**: The verified label is removed on new commits"
                " unless the push is detected as a clean rebase"
            )

        # Cherry-pick tip - check if cherry-pick labels are enabled
        if self.labels_handler.is_label_enabled(CHERRY_PICKED_LABEL):
            tips.append("* **Cherry-picking**: Cherry-pick labels are processed when the PR is merged")

        # Container builds tip - always shown if container builds are configured
        if self.github_webhook.build_and_push_container:
            tips.append("* **Container Builds**: Container images are automatically tagged with the PR number")

        # Permission and auto-verified tips are always relevant
        tips.append("* **Permission Levels**: Some commands require approver permissions")
        tips.append("* **Auto-verified Users**: Certain users have automatic verification and merge privileges")

        return "\n".join(tips)

    @property
    def _prepare_extra_info_welcome_section(self) -> str:
        """Prepare the Additional Information section for the welcome comment.

        Renders user-provided extra information from configuration or
        .github-webhook-server-welcome-message.md file.
        Content is injected as-is (markdown).
        """
        if not self.github_webhook.welcome_extra_info:
            return ""

        return f"\n### 📌 Additional Information\n\n{self.github_webhook.welcome_extra_info}\n"

    @property
    def _prepare_ai_features_welcome_section(self) -> str:
        """Prepare the AI Features section for the welcome comment.

        Only shown if at least one AI feature is configured.
        """
        try:
            return self._build_ai_features_section()
        except Exception:
            self.logger.exception(f"{self.log_prefix} Failed to build AI features welcome section")
            return ""

    def _build_ai_features_section(self) -> str:
        features: list[str] = []

        # Check ai-features config
        ai_features = self.github_webhook.ai_features
        if ai_features:
            ai_provider = ai_features["ai-provider"]
            ai_model = ai_features["ai-model"]
            provider_info = f" ({ai_provider}/{ai_model})"

            # Conventional title
            conv_title = ai_features.get("conventional-title")
            if conv_title and conv_title["enabled"]:
                mode = conv_title.get("mode", "suggest")
                features.append(f"* **Conventional Title**: Mode: `{mode}`{provider_info}")

            # Cherry-pick conflict resolution
            cherry_pick_ai = ai_features.get("resolve-cherry-pick-conflicts-with-ai")
            if cherry_pick_ai and cherry_pick_ai["enabled"]:
                features.append(f"* **Cherry-Pick Conflict Resolution**: Enabled{provider_info}")

        # Check test-oracle config (separate from ai-features)
        test_oracle_config = self.github_webhook.config.get_value("test-oracle")
        if test_oracle_config:
            oracle_provider = test_oracle_config["ai-provider"]
            oracle_model = test_oracle_config["ai-model"]
            oracle_info = f" ({oracle_provider}/{oracle_model})"
            triggers = test_oracle_config.get("triggers", ["approved"])
            triggers_str = ", ".join(f"`{t}`" for t in triggers)
            test_oracle_line = f"* **Test Oracle**: Triggers: {triggers_str}{oracle_info}"
            test_oracle_line += "; `/test-oracle` can be used anytime"
            features.append(test_oracle_line)

        if not features:
            return ""

        features_list = "\n".join(features)
        return f"""
<details>
<summary><strong>AI Features</strong></summary>

{features_list}

</details>
"""

    @property
    def _prepare_security_checks_welcome_section(self) -> str:
        """Prepare the Security Checks section for the welcome comment."""
        checks: list[str] = []

        if self.github_webhook.security_suspicious_paths:
            paths_str = ", ".join(f"`{p}`" for p in self.github_webhook.security_suspicious_paths)
            checks.append(f"* **Suspicious Path Detection**: Monitors paths: {paths_str}")

        if self.github_webhook.security_committer_identity_check:
            checks.append("* **Committer Identity Check**: Verifies last committer matches PR author")

        if not checks:
            return ""

        mandatory_note = (
            "* **Mandatory**: Security checks block merge (use `/security-override` to bypass — maintainers only)"
            if self.github_webhook.security_mandatory
            else "* **Advisory**: Security checks are informational only (do not block merge)"
        )
        checks.append(mandatory_note)

        checks_list = "\n".join(checks)
        return f"""
<details>
<summary><strong>Security Checks</strong></summary>

{checks_list}

</details>
"""

    @property
    def _prepare_merge_requirements(self) -> str:
        """Prepare the merge requirements section for the welcome comment.

        Dynamically builds numbered list based on enabled features.
        """
        requirements: list[str] = []

        requirements.append("**Approval**: `/approve` from at least one approver")

        if self.github_webhook.minimum_lgtm > 0:
            requirements.append(f"**LGTM Count**: Minimum {self.github_webhook.minimum_lgtm} `/lgtm` from reviewers")

        requirements.append("**Status Checks**: All required status checks must pass")

        # No blockers (WIP, hold, conflict labels)
        blockers: list[str] = []
        if self.labels_handler.is_label_enabled(WIP_STR):
            blockers.append(WIP_STR)
        if self.labels_handler.is_label_enabled(HOLD_LABEL_STR):
            blockers.append(HOLD_LABEL_STR)
        if self.labels_handler.is_label_enabled(HAS_CONFLICTS_LABEL_STR):
            blockers.append(HAS_CONFLICTS_LABEL_STR)
        blockers_text = f"No {', '.join(blockers)} labels" if blockers else "No blocker labels"
        requirements.append(f"**No Blockers**: {blockers_text} and PR must be mergeable (no conflicts)")

        if self.github_webhook.verified_job:
            requirements.append("**Verified**: PR must be marked as verified")

        return "\n".join(f"{i}. {req}" for i, req in enumerate(requirements, 1))

    @property
    def _prepare_automerge_command_line(self) -> str:
        """Prepare the automerge command line for the welcome comment.

        Only shows the command if automerge is enabled.
        """
        if self.labels_handler.is_label_enabled(AUTOMERGE_LABEL_STR):
            return (
                "* `/automerge` - Enable automatic merging when all requirements are met "
                "(effective maintainers and approvers only)\n"
                "* `/automerge cancel` - Remove automerge label (effective maintainers and approvers only)\n"
            )
        return ""

    @property
    def _prepare_merge_command_line(self) -> str:
        """Prepare the /merge command line for the welcome comment.

        Only shows the command when it is opted in via `allow-merge-command`, and names
        the merge method configured via `merge-command-method`.
        """
        if self.github_webhook.allow_merge_command:
            return (
                f"* `/merge` - Merge now via {self.github_webhook.merge_command_method} if `can-be-merged` is green "
                "(opt-in via `allow-merge-command`; effective maintainers, root approvers, or approvers of every "
                "matched dir — and `root-approvers: false` for all of them)\n"
            )
        return ""

    @property
    def _prepare_cherry_pick_section(self) -> str:
        """Prepare the Cherry-pick Operations section for the welcome comment.

        Only shows the section if cherry-pick labels are enabled.
        """
        if self.labels_handler.is_label_enabled(CHERRY_PICKED_LABEL):
            return """#### Cherry-pick Operations
* `/cherry-pick <branch>` - Schedule cherry-pick to target branch when PR is merged
  * Multiple branches: `/cherry-pick branch1 branch2 branch3`
* `/cherry-pick-retry <branch>` - Retry a failed cherry-pick (merged PRs only)

#### Branch Management
* `/rebase` - Rebase this PR branch onto its base branch
"""
        return "\n#### Branch Management\n* `/rebase` - Rebase this PR branch onto its base branch\n"

    async def label_all_opened_pull_requests_merge_state_after_merged(self) -> None:
        """
        Labels pull requests based on their mergeable state.

        If the mergeable state is 'behind', the 'needs rebase' label is added.
        If the mergeable state is 'dirty', the 'has conflicts' label is added.

        A pull request that just became behind its base branch is also re-evaluated for merge
        eligibility. The merge that triggered this pass moved the base branch forward, so a
        can-be-merged that was green before the merge no longer reflects the current state and must
        not be left standing.

        Each recheck is evaluated against that pull request's own head commit, and the merged event's
        commit is restored between pull requests, because check_if_can_be_merged reads statuses from
        and writes check runs to github_webhook.last_commit. A recheck that fails is logged and the
        pass continues with the remaining pull requests.
        """
        time_sleep = 30
        self.logger.info(f"{self.log_prefix} Sleep for {time_sleep} seconds before getting all opened PRs")
        await asyncio.sleep(time_sleep)

        pulls = await github_api_call(
            lambda: list(self.repository.get_pulls(state="open")), logger=self.logger, log_prefix=self.log_prefix
        )
        merged_event_commit = self.github_webhook.last_commit
        for pull_request in pulls:
            self.logger.info(f"{self.log_prefix} check label pull request after merge")
            try:
                became_needs_rebase = await self.label_pull_request_by_merge_state(
                    pull_request=pull_request, add_only=True
                )
                if not became_needs_rebase:
                    continue

                # Bind the loop variable explicitly so the log message reports this PR's number
                pr_number = await github_api_call(
                    lambda pr=pull_request: pr.number, logger=self.logger, log_prefix=self.log_prefix
                )
                self.logger.info(f"{self.log_prefix} PR {pr_number} became needs-rebase, rechecking merge eligibility")
                await self._check_can_be_merged_on_own_head(pull_request=pull_request)
            except asyncio.CancelledError:
                raise
            except Exception:
                # One pull request failing must not abandon the remaining open pull requests
                self.logger.exception(
                    f"{self.log_prefix} Failed to update merge state or recheck merge eligibility "
                    "after the base branch moved"
                )
            finally:
                # The merged event's own commit stays bound between pull requests and after the pass
                self.github_webhook.last_commit = merged_event_commit

    async def _check_can_be_merged_on_own_head(self, pull_request: PullRequest) -> None:
        """Re-evaluate merge eligibility for a pull request using that pull request's own head commit.

        check_if_can_be_merged reads commit statuses from and writes check runs to
        github_webhook.last_commit. During a merged event that commit still belongs to the pull
        request that was just merged, so without rebinding it, a recheck would evaluate one pull
        request and publish the verdict onto another pull request's commit.

        The head commit is fetched by SHA rather than by listing the pull request's commits, so a
        pull request with a long history costs one API call instead of one per commit.

        Args:
            pull_request: The open pull request whose merge eligibility must be re-evaluated.
        """
        head_sha = await github_api_call(lambda: pull_request.head.sha, logger=self.logger, log_prefix=self.log_prefix)
        self.github_webhook.last_commit = await github_api_call(
            self.repository.get_commit, head_sha, logger=self.logger, log_prefix=self.log_prefix
        )
        await self.check_if_can_be_merged(pull_request=pull_request)

    async def delete_remote_tag_for_merged_or_closed_pr(self, pull_request: PullRequest) -> None:
        self.logger.debug(f"{self.log_prefix} Checking if need to delete remote tag for {pull_request.number}")
        if not self.github_webhook.build_and_push_container:
            self.logger.info(f"{self.log_prefix} repository do not have container configured")
            return

        repository_full_tag = self.github_webhook.container_repository_and_tag(pull_request=pull_request)
        if not repository_full_tag:
            return

        pr_tag = repository_full_tag.split(":")[-1]
        registry_info = self.github_webhook.container_repository.split("/")
        # If the repository reference does not contain an explicit registry host we
        # cannot (and should not) try to log in – just skip the deletion logic.
        if len(registry_info) < 3:
            self.logger.debug(
                f"{self.log_prefix} No registry host found in "
                f"{self.github_webhook.container_repository}; skipping tag deletion"
            )
            return

        registry_url = registry_info[0]

        # Check if this is GitHub Container Registry (GHCR)
        if registry_url == "ghcr.io":
            # Use GitHub Packages API for GHCR
            await self._delete_ghcr_tag_via_github_api(
                pull_request=pull_request, repository_full_tag=repository_full_tag, pr_tag=pr_tag
            )
        else:
            # Use regctl for other registries (Quay, Docker Hub, etc.)
            await self._delete_registry_tag_via_regctl(
                pull_request=pull_request,
                repository_full_tag=repository_full_tag,
                pr_tag=pr_tag,
                registry_url=registry_url,
            )

    async def _delete_ghcr_tag_via_github_api(
        self, pull_request: PullRequest, repository_full_tag: str, pr_tag: str
    ) -> None:
        """Delete GHCR tag using GitHub Packages REST API."""
        # Extract organization and package name from container repository
        # Format: ghcr.io/org/package-name -> org, package-name
        # Format: ghcr.io/org/services/api-server -> org, services/api-server
        registry_info = self.github_webhook.container_repository.split("/")
        if len(registry_info) < 3:
            self.logger.error(
                f"{self.log_prefix} Invalid container repository format: {self.github_webhook.container_repository}"
            )
            return

        owner_name = registry_info[1]
        # Join all segments after the owner to support nested paths
        package_name = "/".join(registry_info[2:])

        container_token = (self.github_webhook.container_repository_password or "").strip()
        redact_values = [secret for secret in (container_token, self.github_webhook.token) if secret]

        ghcr_client: Github | None = None
        try:
            if container_token:
                ghcr_client = get_github_client(container_token)
                requester = ghcr_client.requester
            elif self.github_webhook.github_api and self.github_webhook.token:
                requester = self.github_webhook.github_api.requester
            else:
                self.logger.error(f"{self.log_prefix} GitHub API or token not available for tag deletion")
                return

            per_page = 100
            package_api_base: str | None = None
            page_versions: list[dict[str, Any]] = []

            # GHCR packages can live under organisations *and* personal scopes - try both.
            for scope in ("orgs", "users"):
                candidate_base = f"/{scope}/{owner_name}/packages/container/{package_name}"
                try:
                    _, first_page = await github_api_call(
                        requester.requestJsonAndCheck,
                        "GET",
                        f"{candidate_base}/versions",
                        parameters={"per_page": per_page, "page": 1},
                        logger=self.logger,
                        log_prefix=self.log_prefix,
                    )
                    package_api_base = candidate_base
                    page_versions = first_page or []
                    break
                except GithubException as ex:
                    if ex.status == 404:
                        continue
                    raise

            if not package_api_base:
                self.logger.warning(
                    f"{self.log_prefix} Package {package_name} not found for owner {owner_name} on GHCR"
                )
                return

            seen_version_ids: set[Any] = set()
            matching_versions: list[tuple[Any, list[str]]] = []

            def _scan_page(versions_page: list[dict[str, Any]]) -> None:
                for version in versions_page:
                    version_id = version.get("id")
                    if version_id is None or version_id in seen_version_ids:
                        continue
                    seen_version_ids.add(version_id)

                    metadata = version.get("metadata") or {}
                    container_metadata = metadata.get("container") or {}
                    version_tags = container_metadata.get("tags") or []
                    if pr_tag in version_tags:
                        matching_versions.append((version_id, version_tags))

            _scan_page(page_versions)

            page = 1
            while len(page_versions) >= per_page and not matching_versions:
                page += 1
                _, next_page = await github_api_call(
                    requester.requestJsonAndCheck,
                    "GET",
                    f"{package_api_base}/versions",
                    parameters={"per_page": per_page, "page": page},
                    logger=self.logger,
                    log_prefix=self.log_prefix,
                )
                page_versions = next_page or []
                if not page_versions:
                    break
                _scan_page(page_versions)

            if not matching_versions:
                self.logger.warning(f"{self.log_prefix} Tag {pr_tag} not found in package {package_name} versions")
                return

            deleted_any = False
            for version_id, version_tags in matching_versions:
                other_tags = [tag for tag in version_tags if tag != pr_tag]
                if other_tags:
                    self.logger.warning(
                        f"{self.log_prefix} Skipping deletion of GHCR package version {version_id} for "
                        f"{repository_full_tag} because it is shared with other tags: {other_tags}"
                    )
                    continue

                # Delete the package version
                # DELETE /{scope}/{owner}/packages/{package_type}/{package_name}/versions/{package_version_id}
                delete_url = f"{package_api_base}/versions/{version_id}"
                try:
                    await github_api_call(
                        requester.requestJsonAndCheck,
                        "DELETE",
                        delete_url,
                        logger=self.logger,
                        log_prefix=self.log_prefix,
                    )
                    deleted_any = True
                except GithubException as ex:
                    if ex.status == 404:
                        # Version already deleted or doesn't exist
                        self.logger.warning(
                            f"{self.log_prefix} Package version {version_id} not found (may have been already deleted)"
                        )
                    else:
                        raise

            if deleted_any:
                try:
                    await github_api_call(
                        pull_request.create_issue_comment,
                        f"Successfully removed PR tag: {repository_full_tag}.",
                        logger=self.logger,
                        log_prefix=self.log_prefix,
                    )
                except Exception:
                    self.logger.exception(
                        f"{self.log_prefix} Tag cleanup succeeded, but PR notification failed: {repository_full_tag}"
                    )

        except GithubException as ex:
            redacted_data = _redact_secrets(
                str(ex.data),
                redact_values,
                mask_sensitive=self.github_webhook.mask_sensitive,
            )
            redacted_tb = _redact_secrets(
                traceback.format_exc(),
                redact_values,
                mask_sensitive=self.github_webhook.mask_sensitive,
            )
            self.logger.error(
                f"{self.log_prefix} Failed to delete GHCR tag: {repository_full_tag} "
                f"(status={ex.status}, data={redacted_data})\n{redacted_tb}"
            )
        except Exception as ex:
            redacted_err = _redact_secrets(
                str(ex),
                redact_values,
                mask_sensitive=self.github_webhook.mask_sensitive,
            )
            redacted_tb = _redact_secrets(
                traceback.format_exc(),
                redact_values,
                mask_sensitive=self.github_webhook.mask_sensitive,
            )
            self.logger.error(
                f"{self.log_prefix} Failed to delete GHCR tag: {repository_full_tag}: {redacted_err}\n{redacted_tb}"
            )
        finally:
            if ghcr_client is not None:
                ghcr_client.close()

    async def _delete_registry_tag_via_regctl(
        self, pull_request: PullRequest, repository_full_tag: str, pr_tag: str, registry_url: str
    ) -> None:
        """Delete registry tag using regctl (for non-GHCR registries like Quay, Docker Hub)."""
        reg_login_cmd = (
            f"regctl registry login {registry_url} "
            f"-u {self.github_webhook.container_repository_username} "
            f"-p {self.github_webhook.container_repository_password}"
        )

        redact_values = [
            self.github_webhook.container_repository_username,
            self.github_webhook.container_repository_password,
        ]

        rc, out, err = await self.runner_handler.run_podman_command(
            command=reg_login_cmd,
            redact_secrets=redact_values,
        )

        if rc:
            try:
                tag_ls_cmd = f"regctl tag ls {self.github_webhook.container_repository} --include {pr_tag}"
                rc, out, err = await self.runner_handler.run_podman_command(
                    command=tag_ls_cmd,
                    redact_secrets=redact_values,
                )

                if rc and out:
                    tag_del_cmd = f"regctl tag delete {repository_full_tag}"

                    rc, del_out, del_err = await self.runner_handler.run_podman_command(
                        command=tag_del_cmd,
                        redact_secrets=redact_values,
                    )
                    if rc:
                        try:
                            await github_api_call(
                                pull_request.create_issue_comment,
                                f"Successfully removed PR tag: {repository_full_tag}.",
                                logger=self.logger,
                                log_prefix=self.log_prefix,
                            )
                        except Exception:
                            self.logger.exception(
                                f"{self.log_prefix} Tag cleanup succeeded,"
                                f" but PR notification failed: {repository_full_tag}"
                            )
                    else:
                        self.logger.error(
                            f"{self.log_prefix} Failed to delete tag: {repository_full_tag}. "
                            f"OUT:{del_out}. ERR:{del_err}"
                        )
                else:
                    self.logger.warning(
                        f"{self.log_prefix} {pr_tag} tag not found in registry "
                        f"{self.github_webhook.container_repository}. "
                        f"OUT:{out}. ERR:{err}"
                    )
            finally:
                await self.runner_handler.run_podman_command(command="regctl registry logout")

        else:
            try:
                await github_api_call(
                    pull_request.create_issue_comment,
                    f"Failed to delete tag: {repository_full_tag}. Please delete it manually.",
                    logger=self.logger,
                    log_prefix=self.log_prefix,
                )
            except Exception:
                self.logger.exception(
                    f"{self.log_prefix} Tag cleanup failed, and PR notification also failed: {repository_full_tag}"
                )
            self.logger.error(f"{self.log_prefix} Failed to delete tag: {repository_full_tag}. OUT:{out}. ERR:{err}")

    async def close_issue_for_merged_or_closed_pr(self, pull_request: PullRequest, hook_action: str) -> None:
        issue_body = self._generate_issue_body(pull_request=pull_request)

        def _find_matching_issue() -> Any | None:
            for existing_issue in self.repository.get_issues():
                if existing_issue.body == issue_body:
                    return existing_issue
            return None

        matching_issue = await github_api_call(_find_matching_issue, logger=self.logger, log_prefix=self.log_prefix)
        if not matching_issue:
            return

        pr_title = await github_api_call(lambda: pull_request.title, logger=self.logger, log_prefix=self.log_prefix)
        issue_title = await github_api_call(
            lambda: matching_issue.title, logger=self.logger, log_prefix=self.log_prefix
        )

        self.logger.info(f"{self.log_prefix} Closing issue {issue_title} for PR: {pr_title}")
        await github_api_call(
            matching_issue.create_comment,
            f"{self.log_prefix} Closing issue for PR: {pr_title}.\nPR was {hook_action}.",
            logger=self.logger,
            log_prefix=self.log_prefix,
        )
        await github_api_call(matching_issue.edit, state="closed", logger=self.logger, log_prefix=self.log_prefix)

    async def _get_definitive_mergeable(self, pull_request: PullRequest) -> bool | None:
        """Return GitHub's mergeable state, or ``None`` after a bounded wait.

        Polls for up to 30 seconds when GitHub reports ``mergeable`` as ``None``
        (still computing). Each refresh goes through ``github_api_call`` for
        standardized retry, and the whole loop is natively awaitable so
        cancellation propagates immediately (no work continues after cancel).
        """
        try:
            mergeable = await github_api_call(
                lambda: pull_request.mergeable,
                logger=self.logger,
                log_prefix=self.log_prefix,
            )
            if mergeable is not None:
                return mergeable

            self.logger.debug(f"{self.log_prefix} PR mergeable status is None, polling until GitHub computes status")
            pr_number = await github_api_call(
                lambda: pull_request.number,
                logger=self.logger,
                log_prefix=self.log_prefix,
            )

            loop = asyncio.get_running_loop()
            deadline = loop.time() + 30
            while loop.time() < deadline:
                sample = await github_api_call(
                    lambda: self.github_webhook.repository.get_pull(pr_number).mergeable,
                    logger=self.logger,
                    log_prefix=self.log_prefix,
                )
                if sample is not None:
                    return sample
                await asyncio.sleep(5)

            return None
        except asyncio.CancelledError:
            raise

    async def _pull_request_has_conflicts(self, pull_request: PullRequest) -> bool | None:
        """Return whether GitHub definitively reports merge conflicts, or ``None`` if unknown."""
        try:
            mergeable = await self._get_definitive_mergeable(pull_request=pull_request)
            if not isinstance(mergeable, bool):
                self.logger.debug(f"{self.log_prefix} PR mergeable status still None after retries; skipping CI")
                return None
            return not mergeable
        except asyncio.CancelledError:
            raise
        except Exception:
            self.logger.exception(f"{self.log_prefix} Failed to determine mergeable state; skipping CI")
            return None

    async def _handle_conflicted_pull_request(self, pull_request: PullRequest, cleanup_labels: bool = True) -> None:
        label_status = "notification unavailable"
        try:
            current_labels = await self.labels_handler.pull_request_labels_names(pull_request=pull_request)
            conflicts_label_present = HAS_CONFLICTS_LABEL_STR in current_labels

            if conflicts_label_present:
                label_status = "already present"
            else:
                label_added = await self.labels_handler._add_label(
                    pull_request=pull_request, label=HAS_CONFLICTS_LABEL_STR
                )
                label_status = "added" if label_added else "not added"

            await github_api_call(
                pull_request.create_issue_comment,
                body=f"{CONFLICT_COMMENT_MARKER}\n"
                "⚠️ CI checks were skipped because this pull request has merge conflicts.\n\n"
                "Please resolve the conflicts (rebase/merge) — checks will run automatically on your next push.",
                logger=self.logger,
                log_prefix=self.log_prefix,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            self.logger.exception(f"{self.log_prefix} Failed to notify pull request about merge conflicts")

        if cleanup_labels:
            try:
                await self.remove_labels_when_pull_request_sync(pull_request=pull_request)
            except asyncio.CancelledError:
                raise
            except Exception:
                self.logger.exception(f"{self.log_prefix} Failed to clean up labels after merge conflicts")

        self.logger.info(
            f"{self.log_prefix} PR has merge conflicts; skipping all CI checks. has-conflicts label {label_status}."
        )
        if self.ctx:
            self.ctx.complete_step("pr_workflow_setup", skipped_due_to_conflicts=True)

    async def _check_if_base_branch_protection_blocks_behind_pr(self, pull_request: PullRequest) -> str:
        """Check if a PR behind its base branch must block merging per GitHub branch protection.

        Both inputs come from GitHub, never from our own 'needs-rebase' label, so the result cannot
        go stale: the setting is re-read on every evaluation and the comparison is re-read for the
        current head.

        Args:
            pull_request: The GitHub pull request to evaluate.

        Returns:
            Failure output when branch protection requires up-to-date branches and the PR is behind,
            empty string otherwise (including when GitHub does not tell us - see below).
        """
        requires_up_to_date = await self.check_run_handler.branch_protection_requires_up_to_date(
            pull_request=pull_request
        )
        if requires_up_to_date is None:
            self.logger.info(
                f"{self.log_prefix} Branch protection up-to-date requirement unknown, skipping behind check"
            )
            return ""

        if not requires_up_to_date:
            self.logger.debug(f"{self.log_prefix} Branch protection does not require up-to-date branches")
            return ""

        base_ref, head_user_login, head_ref = await asyncio.gather(
            github_api_call(lambda: pull_request.base.ref, logger=self.logger, log_prefix=self.log_prefix),
            github_api_call(lambda: pull_request.head.user.login, logger=self.logger, log_prefix=self.log_prefix),
            github_api_call(lambda: pull_request.head.ref, logger=self.logger, log_prefix=self.log_prefix),
        )
        compare_data = await self._compare_branches(base_ref=base_ref, head_ref_full=f"{head_user_login}:{head_ref}")
        if compare_data is None:
            self.logger.warning(
                f"{self.log_prefix} Compare API failed, skipping up-to-date check for {pull_request.number}"
            )
            return ""

        behind_by = compare_data.get("behind_by", 0)
        status = compare_data.get("status", "")
        if behind_by <= 0 and status != "diverged":
            self.logger.debug(f"{self.log_prefix} PR is up to date with {base_ref}. {behind_by=} {status=}")
            return ""

        self.logger.debug(f"{self.log_prefix} PR is behind {base_ref}. {behind_by=} {status=}")
        return (
            f"PR is not up to date with base branch {base_ref} and branch protection requires "
            f"up-to-date branches ({behind_by=}, {status=}).\n"
        )

    async def _queue_pull_request_setup_tasks(
        self, pull_request: PullRequest, is_clean_rebase: bool, label_names: list[str] | None, mergeable: bool
    ) -> None:
        # Stage 1: Initial setup and check queue tasks
        setup_tasks: list[Coroutine[Any, Any, Any]] = []

        setup_tasks.append(self.owners_file_handler.assign_reviewers(pull_request=pull_request))
        setup_tasks.append(
            self.labels_handler._add_label(
                pull_request=pull_request,
                label=f"{BRANCH_LABEL_PREFIX}{pull_request.base.ref}",
            )
        )
        setup_tasks.append(self.label_pull_request_by_merge_state(pull_request=pull_request, mergeable=mergeable))
        setup_tasks.append(self.check_run_handler.set_check_queued(name=CAN_BE_MERGED_STR))

        # Only queue built-in checks when their corresponding feature is enabled
        if self.github_webhook.tox:
            setup_tasks.append(self.check_run_handler.set_check_queued(name=TOX_STR))

        if self.github_webhook.pre_commit:
            setup_tasks.append(self.check_run_handler.set_check_queued(name=PRE_COMMIT_STR))

        if self.github_webhook.pypi:
            setup_tasks.append(self.check_run_handler.set_check_queued(name=PYTHON_MODULE_INSTALL_STR))

        if self.github_webhook.build_and_push_container:
            setup_tasks.append(self.check_run_handler.set_check_queued(name=BUILD_CONTAINER_STR))

        if is_clean_rebase:
            # label_names is guaranteed non-None when is_clean_rebase=True (caller always provides it)
            setup_tasks.append(
                self._sync_verified_check_for_clean_rebase(_pull_request=pull_request, label_names=label_names)  # type: ignore[arg-type]
            )
        else:
            setup_tasks.append(self._process_verified_for_update_or_new_pull_request(pull_request=pull_request))
        setup_tasks.append(self.labels_handler.add_size_label(pull_request=pull_request))
        setup_tasks.append(self.add_pull_request_owner_as_assingee(pull_request=pull_request))

        if self.github_webhook.conventional_title:
            setup_tasks.append(self.check_run_handler.set_check_queued(name=CONVENTIONAL_TITLE_STR))

        # Queue security check runs
        if self.github_webhook.security_suspicious_paths:
            setup_tasks.append(self.check_run_handler.set_check_queued(name=SECURITY_SUSPICIOUS_PATHS_STR))

        if self.github_webhook.security_committer_identity_check:
            setup_tasks.append(self.check_run_handler.set_check_queued(name=SECURITY_COMMITTER_IDENTITY_STR))

        # Queue custom check runs (same as built-in checks)
        # Note: custom checks are validated in GithubWebhook._validate_custom_check_runs()
        # so name is guaranteed to exist
        for custom_check in self.github_webhook.custom_check_runs:
            check_name = custom_check["name"]
            setup_tasks.append(self.check_run_handler.set_check_queued(name=check_name))

        self.logger.info(f"{self.log_prefix} Executing setup tasks")
        setup_results = await asyncio.gather(*setup_tasks, return_exceptions=True)

        for result in setup_results:
            if isinstance(result, Exception):
                self.logger.error(f"{self.log_prefix} Setup task failed: {result}")

        if self.ctx:
            self.ctx.complete_step("pr_workflow_setup")

    async def _skipped_checks_on_head(self) -> list[str]:
        """Enabled checks whose newest result on the head commit is `skipped`.

        Read from GitHub and not from the configuration, which may have changed since the skip.
        """
        enabled = [
            check_name
            for check_name in self.github_webhook.current_pull_request_supported_retest
            if check_name not in UNSKIPPABLE_CHECK_NAMES
        ]
        try:
            check_runs = await github_api_call(
                lambda: [
                    check_run
                    for check_run in self.github_webhook.last_commit.get_check_runs()
                    if check_run.name in enabled and self.check_run_handler.is_server_check_run(check_run)
                ],
                logger=self.logger,
                log_prefix=self.log_prefix,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            self.logger.exception(f"{self.log_prefix} Could not read check results, assuming that checks were skipped")
            return [name for name in enabled if name in self.github_webhook.skip_checks_if_only_changed]

        newest = {check_run.name: check_run for check_run in sorted(check_runs, key=lambda check_run: check_run.id)}
        return [name for name in enabled if name in newest and newest[name].conclusion == SKIPPED_STR]

    async def _run_checks_no_longer_skippable(self, pull_request: PullRequest) -> None:
        """After a base branch change, run the skipped checks that the new diff does not allow to skip."""
        skipped = await self._skipped_checks_on_head()
        if not skipped:
            return

        skippable, _ = await self.runner_handler.find_skippable_checks(pull_request=pull_request)
        checks_to_run = [check_name for check_name in skipped if check_name not in skippable]
        if not checks_to_run:
            return

        self.logger.info(f"{self.log_prefix} Base branch changed, running skipped checks: {checks_to_run}")
        for check_name in (CAN_BE_MERGED_STR, *checks_to_run):
            await self.check_run_handler.set_check_queued(name=check_name)
        await self.runner_handler.run_retests(supported_retests=checks_to_run, pull_request=pull_request)

    async def _run_pull_request_ci_tasks(self, pull_request: PullRequest) -> None:
        # Stage 2: CI/CD execution tasks
        if self.ctx:
            self.ctx.start_step("pr_cicd_execution")

        # Decided before any check waits for a slot, so a skipped check never queues behind running ones.
        skippable, paths = await self.runner_handler.find_skippable_checks(pull_request=pull_request)
        ci_tasks: list[Coroutine[Any, Any, Any]] = [
            self.runner_handler.report_skipped_check(check_name=check_name, paths=paths)
            for check_name in sorted(skippable)
        ]

        for check_name, run_check in (
            (TOX_STR, self.runner_handler.run_tox),
            (PRE_COMMIT_STR, self.runner_handler.run_pre_commit),
            (PYTHON_MODULE_INSTALL_STR, self.runner_handler.run_install_python_module),
            (BUILD_CONTAINER_STR, self.runner_handler.run_build_container),
        ):
            if check_name not in skippable:
                ci_tasks.append(run_check(pull_request=pull_request))

        if self.github_webhook.conventional_title:
            ci_tasks.append(self.runner_handler.run_conventional_title_check(pull_request=pull_request))

        # Launch security check runs
        if self.github_webhook.security_suspicious_paths:
            ci_tasks.append(self.runner_handler.run_security_suspicious_paths())

        if self.github_webhook.security_committer_identity_check:
            ci_tasks.append(self.runner_handler.run_security_committer_identity())

        # Launch custom check runs (same as built-in checks)
        for custom_check in self.github_webhook.custom_check_runs:
            if custom_check["name"] in skippable:
                continue
            ci_tasks.append(
                self.runner_handler.run_custom_check(
                    pull_request=pull_request,
                    check_config=custom_check,
                )
            )

        self.logger.info(f"{self.log_prefix} Executing CI/CD tasks")
        ci_results = await asyncio.gather(*ci_tasks, return_exceptions=True)

        for result in ci_results:
            if isinstance(result, Exception):
                self.logger.error(f"{self.log_prefix} CI/CD task failed: {result}")

        if self.ctx:
            self.ctx.complete_step("pr_cicd_execution")

    async def process_opened_or_synchronize_pull_request(
        self,
        pull_request: PullRequest,
        is_clean_rebase: bool = False,
        label_names: list[str] | None = None,
        cleanup_conflict_labels: bool = True,
    ) -> bool:
        """Run the pull request workflow and report whether downstream CI processing was suppressed."""
        if self.ctx:
            self.ctx.start_step("pr_workflow_setup")

        has_conflicts = await self._pull_request_has_conflicts(pull_request=pull_request)
        if has_conflicts is True:
            await self._handle_conflicted_pull_request(
                pull_request=pull_request, cleanup_labels=cleanup_conflict_labels
            )
            return True

        if has_conflicts is None:
            self.logger.warning(f"{self.log_prefix} PR mergeable status is unknown; skipping setup and CI")
            if self.ctx:
                self.ctx.complete_step("pr_workflow_setup", mergeable_unknown=True)
            return True

        await self._queue_pull_request_setup_tasks(
            pull_request=pull_request,
            is_clean_rebase=is_clean_rebase,
            label_names=label_names,
            mergeable=True,
        )
        await self._run_pull_request_ci_tasks(pull_request=pull_request)
        return False

    async def create_issue_for_new_pull_request(self, pull_request: PullRequest) -> None:
        if not self.github_webhook.create_issue_for_new_pr:
            self.logger.info(f"{self.log_prefix} Issue creation for new PRs is disabled for this repository")
            return

        if self.github_webhook.parent_committer in self.github_webhook.auto_verified_and_merged_users:
            self.logger.info(
                f"{self.log_prefix} Committer {self.github_webhook.parent_committer} is part of "
                f"{self.github_webhook.auto_verified_and_merged_users}, will not create issue."
            )
            return

        self.logger.info(f"{self.log_prefix} Creating issue for new PR: {pull_request.title}")
        assignee_login = await github_api_call(
            lambda: pull_request.user.login, logger=self.logger, log_prefix=self.log_prefix
        )
        await github_api_call(
            self.repository.create_issue,
            title=self._generate_issue_title(pull_request=pull_request),
            body=self._generate_issue_body(pull_request=pull_request),
            assignee=assignee_login,
            logger=self.logger,
            log_prefix=self.log_prefix,
        )

    def _generate_issue_title(self, pull_request: PullRequest) -> str:
        return f"{pull_request.title} - {pull_request.number}"

    def _generate_issue_body(self, pull_request: PullRequest) -> str:
        return f"[Auto generated]\nNumber: [#{pull_request.number}]"

    async def set_pull_request_automerge(self, pull_request: PullRequest) -> None:
        set_auto_merge_base_branch = pull_request.base.ref in self.github_webhook.set_auto_merge_prs
        self.logger.debug(f"{self.log_prefix} set auto merge for base branch is {set_auto_merge_base_branch}")
        parent_committer_in_auto_merge_users = (
            self.github_webhook.parent_committer in self.github_webhook.auto_verified_and_merged_users
        )
        self.logger.debug(
            f"{self.log_prefix} parent committer {self.github_webhook.parent_committer} in auto merge users is "
            f"{parent_committer_in_auto_merge_users}"
        )

        auto_merge = set_auto_merge_base_branch or parent_committer_in_auto_merge_users

        self.logger.debug(f"{self.log_prefix} auto_merge: {auto_merge}, branch: {pull_request.base.ref}")

        # Security override: block auto-merge if PR modifies suspicious paths
        # Also disable already-enabled auto-merge (e.g., PR gained suspicious paths after auto-merge was set)
        if (auto_merge or pull_request.raw_data.get("auto_merge")) and self.github_webhook.security_suspicious_paths:
            changed_files = self.owners_file_handler.changed_files
            suspicious_matches = [
                f
                for f in changed_files
                if any(f.startswith(prefix) for prefix in self.github_webhook.security_suspicious_paths)
            ]
            if suspicious_matches:
                # Check if security check run was already overridden (set to success by maintainer)
                _check_runs = await github_api_call(
                    lambda: list(self.github_webhook.last_commit.get_check_runs()),
                    logger=self.logger,
                    log_prefix=self.log_prefix,
                )
                # Find the latest check run for security-suspicious-paths
                security_path_runs = [cr for cr in _check_runs if cr.name == SECURITY_SUSPICIOUS_PATHS_STR]
                # Check runs are returned newest-first by GitHub API
                security_check_passed = bool(security_path_runs) and security_path_runs[0].conclusion == SUCCESS_STR

                if not security_check_passed:
                    auto_merge = False
                    files_list = ", ".join(f"`{f}`" for f in suspicious_matches)
                    self.logger.info(
                        f"{self.log_prefix} Auto-merge blocked: "
                        f"PR modifies security-sensitive paths: {suspicious_matches}"
                    )

                    # Avoid posting duplicate comments on every synchronize event
                    existing_comments = await github_api_call(
                        lambda: list(pull_request.get_issue_comments()),
                        logger=self.logger,
                        log_prefix=self.log_prefix,
                    )
                    already_commented = any(
                        c.body.startswith("Auto-merge blocked: PR modifies security-sensitive paths:")
                        and c.user.login in self.github_webhook.auto_verified_and_merged_users
                        for c in existing_comments
                    )

                    if not already_commented:
                        await github_api_call(
                            pull_request.create_issue_comment,
                            f"Auto-merge blocked: PR modifies security-sensitive paths: {files_list}",
                            logger=self.logger,
                            log_prefix=self.log_prefix,
                        )

                    # Disable already-enabled auto-merge on the PR
                    if pull_request.raw_data.get("auto_merge"):
                        try:
                            self.logger.info(
                                f"{self.log_prefix} Suspicious paths detected, disabling existing auto-merge"
                            )
                            await github_api_call(
                                pull_request.disable_automerge, logger=self.logger, log_prefix=self.log_prefix
                            )
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            self.logger.exception(
                                f"{self.log_prefix} Failed to disable auto-merge for suspicious paths PR"
                            )
                else:
                    self.logger.info(
                        f"{self.log_prefix} Suspicious paths detected but security check already passed "
                        f"(maintainer override), allowing auto-merge"
                    )

        if auto_merge:
            # AI-resolved cherry-picks should NEVER be auto-merged
            labels = await github_api_call(
                lambda: list(pull_request.labels), logger=self.logger, log_prefix=self.log_prefix
            )
            if any(label.name == AI_RESOLVED_CONFLICTS_LABEL for label in labels):
                if pull_request.raw_data.get("auto_merge"):
                    try:
                        self.logger.info(
                            f"{self.log_prefix} AI-resolved cherry-pick has auto-merge enabled, disabling it"
                        )
                        await github_api_call(
                            pull_request.disable_automerge, logger=self.logger, log_prefix=self.log_prefix
                        )
                    except Exception:
                        self.logger.exception(
                            f"{self.log_prefix} Failed to disable auto-merge for AI-resolved cherry-pick"
                        )
                else:
                    self.logger.info(f"{self.log_prefix} AI-resolved cherry-pick detected, skipping auto-merge")
                return

            try:
                if not pull_request.raw_data.get("auto_merge"):
                    self.logger.info(
                        f"{self.log_prefix} will be merged automatically. "
                        f"owner: {self.github_webhook.parent_committer} "
                        f"is part of auto merge enabled rules"
                    )

                    await github_api_call(
                        pull_request.enable_automerge,
                        merge_method="SQUASH",
                        logger=self.logger,
                        log_prefix=self.log_prefix,
                    )
                else:
                    self.logger.debug(f"{self.log_prefix} is already set to auto merge")

            except Exception as exp:
                self.logger.error(f"{self.log_prefix} Exception while setting auto merge: {exp}")

    async def remove_labels_when_pull_request_sync(self, pull_request: PullRequest) -> None:
        tasks: list[Coroutine[Any, Any, Any]] = []
        labels = await github_api_call(
            lambda: list(pull_request.labels), logger=self.logger, log_prefix=self.log_prefix
        )
        for _label in labels:
            _label_name = _label.name
            if (
                _label_name.startswith(APPROVED_BY_LABEL_PREFIX)
                or _label_name.startswith(COMMENTED_BY_LABEL_PREFIX)
                or _label_name.startswith(CHANGED_REQUESTED_BY_LABEL_PREFIX)
                or _label_name.startswith(LGTM_BY_LABEL_PREFIX)
            ):
                tasks.append(
                    self.labels_handler._remove_label(
                        pull_request=pull_request,
                        label=_label_name,
                    )
                )

        results = await asyncio.gather(*tasks, return_exceptions=True)

        for result in results:
            if isinstance(result, Exception):
                self.logger.error(f"{self.log_prefix} Async task failed: {result}")

    async def _compare_branches(self, base_ref: str, head_ref_full: str) -> dict[str, Any] | None:
        """Call GitHub Compare API to get branch comparison data for rebase detection.

        This API is used ONLY for detecting if a PR is behind/diverged from base branch.
        It does NOT provide conflict information - use pull_request.mergeable for conflicts.

        Args:
            base_ref: Base branch reference (e.g., "main").
            head_ref_full: Full head reference including owner (e.g., "user:branch").

        Returns:
            Compare API response data or None if API call fails.

        Results (including failures) are cached on the handler instance for the duration of the
        webhook event, so callers within one event share a single API call.

        Compare API Reference:
            GET /repos/{owner}/{repo}/compare/{base}...{head}
            Response fields used:
                - behind_by: int - commits behind base branch
                - status: str - "ahead", "behind", "diverged", "identical"

            NOTE: This API does NOT return conflict information (mergeable/mergeable_state).
        """
        cache_key = (base_ref, head_ref_full)
        if cache_key in self._compare_cache:
            self.logger.debug(f"{self.log_prefix} Compare API cache hit for {base_ref}...{head_ref_full}")
            return self._compare_cache[cache_key]

        try:
            _, data = await github_api_call(
                self.repository._requester.requestJsonAndCheck,
                "GET",
                f"{self.repository.url}/compare/{base_ref}...{head_ref_full}",
                logger=self.logger,
                log_prefix=self.log_prefix,
            )
        except GithubException:
            self.logger.exception(f"{self.log_prefix} Failed to call Compare API for {base_ref}...{head_ref_full}")
            data = None
        except Exception:
            self.logger.exception(f"{self.log_prefix} Unexpected error calling Compare API")
            data = None

        self._compare_cache[cache_key] = data
        return data

    async def label_pull_request_by_merge_state(
        self, pull_request: PullRequest, add_only: bool = False, mergeable: bool | None = None
    ) -> bool:
        """Label pull request based on merge state.

        Flow:
            1. Check pull_request.mergeable for conflicts
            2. If has conflicts → add has-conflicts label, exit
            3. If mergeable unknown → skip has-conflicts update
            4. If no conflicts and not add_only → remove has-conflicts
            5. Check branch protection required_status_checks.strict; if not enabled,
               skip Compare API (and remove stale needs-rebase when strictly False and not add_only)
            6. Check Compare API for rebase status
            7. Update needs-rebase label (add only when add_only=True)

        Uses both GitHub APIs for accurate labeling:
        - has-conflicts: pull_request.mergeable == False (true merge conflict detection)
        - needs-rebase: Compare API behind_by > 0 or status == "diverged" (only checked/applied
          when required_status_checks.strict is enabled on the base branch)

        Both labels can coexist - they both reflect the actual PR state.

        Args:
            pull_request: The GitHub pull request object to label.
            add_only: When True, only add labels, never remove them. Used when
                checking all open PRs after a merge, where GitHub data may be stale.

        Returns:
            True when the needs-rebase label was just added, meaning the PR fell behind its base
            branch during this call. Callers use that to re-evaluate merge eligibility, which is no
            longer valid once the base branch moved forward.
        """
        if self.ctx:
            self.ctx.start_step("label_merge_state")

        try:
            # Get current labels (single API call for optimization)
            current_labels = await self.labels_handler.pull_request_labels_names(pull_request=pull_request)
            has_conflicts_label_exists = HAS_CONFLICTS_LABEL_STR in current_labels
            needs_rebase_label_exists = NEEDS_REBASE_LABEL_STR in current_labels

            # Step 1: Check for conflicts first. Callers in the PR workflow pass
            # their boundary snapshot; standalone callers obtain one here.
            if mergeable is None:
                mergeable = await self._get_definitive_mergeable(pull_request=pull_request)

            if mergeable is None:
                self.logger.warning(
                    f"{self.log_prefix} PR mergeable status still None after retries, skipping label update"
                )
                if self.ctx:
                    self.ctx.complete_step("label_merge_state", mergeable_unknown=True)

            if mergeable is not None:
                has_conflicts = mergeable is False

                if has_conflicts:
                    # Has conflicts - add has-conflicts label and exit
                    self.logger.debug(f"{self.log_prefix} PR has conflicts. {mergeable=}")

                    if not has_conflicts_label_exists:
                        self.logger.debug(f"{self.log_prefix} Adding {HAS_CONFLICTS_LABEL_STR} label")
                        await self.labels_handler._add_label(pull_request=pull_request, label=HAS_CONFLICTS_LABEL_STR)

                    if self.ctx:
                        self.ctx.complete_step("label_merge_state", has_conflicts=True)
                    return False  # Exit early - conflicts take precedence

                # No conflicts - remove has-conflicts label if present (skip in add_only mode)
                if has_conflicts_label_exists and not add_only:
                    self.logger.debug(f"{self.log_prefix} Removing {HAS_CONFLICTS_LABEL_STR} label")
                    await self.labels_handler._remove_label(pull_request=pull_request, label=HAS_CONFLICTS_LABEL_STR)
            else:
                self.logger.debug(f"{self.log_prefix} Mergeable status unknown, skipping has-conflicts label update")

            if not self.labels_handler.is_label_enabled(NEEDS_REBASE_LABEL_STR):
                if self.ctx:
                    self.ctx.complete_step("label_merge_state", has_conflicts=False)
                return False

            requires_up_to_date = await self.check_run_handler.branch_protection_requires_up_to_date(
                pull_request=pull_request
            )
            if not requires_up_to_date:
                if requires_up_to_date is False and needs_rebase_label_exists and not add_only:
                    self.logger.debug(
                        f"{self.log_prefix} Removing {NEEDS_REBASE_LABEL_STR} label "
                        "(branch protection does not require up-to-date branch)"
                    )
                    await self.labels_handler._remove_label(pull_request=pull_request, label=NEEDS_REBASE_LABEL_STR)
                if self.ctx:
                    self.ctx.complete_step("label_merge_state", has_conflicts=False, needs_rebase=False)
                return False

            # Step 3: Check if needs rebase via Compare API
            base_ref, head_user_login, head_ref = await asyncio.gather(
                github_api_call(lambda: pull_request.base.ref, logger=self.logger, log_prefix=self.log_prefix),
                github_api_call(lambda: pull_request.head.user.login, logger=self.logger, log_prefix=self.log_prefix),
                github_api_call(lambda: pull_request.head.ref, logger=self.logger, log_prefix=self.log_prefix),
            )
            head_ref_full = f"{head_user_login}:{head_ref}"

            compare_data = await self._compare_branches(base_ref=base_ref, head_ref_full=head_ref_full)
            if compare_data is None:
                self.logger.warning(f"{self.log_prefix} Compare API failed, skipping rebase label update")
                if self.ctx:
                    self.ctx.complete_step("label_merge_state", compare_api_failed=True)
                return False

            behind_by = compare_data.get("behind_by", 0)
            status = compare_data.get("status", "")

            needs_rebase = behind_by > 0 or status == "diverged"

            self.logger.debug(
                f"{self.log_prefix} Compare API - behind_by: {behind_by}, "
                f"status: {status}, needs_rebase: {needs_rebase}"
            )

            # Step 4: Update needs-rebase label
            became_needs_rebase = False
            if needs_rebase and not needs_rebase_label_exists:
                self.logger.debug(f"{self.log_prefix} Adding {NEEDS_REBASE_LABEL_STR} label")
                await self.labels_handler._add_label(pull_request=pull_request, label=NEEDS_REBASE_LABEL_STR)
                became_needs_rebase = True
            elif not needs_rebase and needs_rebase_label_exists and not add_only:
                self.logger.debug(f"{self.log_prefix} Removing {NEEDS_REBASE_LABEL_STR} label")
                await self.labels_handler._remove_label(pull_request=pull_request, label=NEEDS_REBASE_LABEL_STR)

            if self.ctx:
                self.ctx.complete_step("label_merge_state", has_conflicts=False, needs_rebase=needs_rebase)

            return became_needs_rebase

        except asyncio.CancelledError:
            self.logger.debug(f"{self.log_prefix} Label merge state check cancelled")
            raise
        except Exception as ex:
            self.logger.exception(f"{self.log_prefix} Failed to label merge state")
            if self.ctx:
                self.ctx.fail_step("label_merge_state", ex, traceback.format_exc())
            raise

    async def _process_verified_for_update_or_new_pull_request(self, pull_request: PullRequest) -> None:
        if not self.github_webhook.verified_job:
            return

        # Check if this is a cherry-picked PR
        labels = await github_api_call(
            lambda: list(pull_request.labels), logger=self.logger, log_prefix=self.log_prefix
        )

        # AI-resolved cherry-picks are NEVER auto-verified (takes precedence over auto-verify-cherry-picked-prs)
        is_ai_resolved = any(label.name == AI_RESOLVED_CONFLICTS_LABEL for label in labels)
        if is_ai_resolved:
            self.logger.info(f"{self.log_prefix} AI-resolved cherry-pick detected, skipping auto-verification")
            await self.labels_handler._remove_label(pull_request=pull_request, label=VERIFIED_LABEL_STR)
            await self.check_run_handler.set_check_queued(name=VERIFIED_LABEL_STR)
            return

        is_cherry_picked = any(label.name.startswith(CHERRY_PICKED_LABEL) for label in labels)

        # If it's a cherry-picked PR and auto-verify is disabled for cherry-picks, skip auto-verification
        if is_cherry_picked and not self.github_webhook.auto_verify_cherry_picked_prs:
            self.logger.info(
                f"{self.log_prefix} Cherry-picked PR detected and auto-verify-cherry-picked-prs is disabled, "
                "skipping auto-verification"
            )
            await self.labels_handler._remove_label(pull_request=pull_request, label=VERIFIED_LABEL_STR)
            await self.check_run_handler.set_check_queued(name=VERIFIED_LABEL_STR)
            return

        if self.github_webhook.parent_committer in self.github_webhook.auto_verified_and_merged_users:
            self.logger.info(
                f"{self.log_prefix} Committer {self.github_webhook.parent_committer} "
                f"is part of {self.github_webhook.auto_verified_and_merged_users}, "
                f"Setting verified label"
            )
            await self.labels_handler._add_label(pull_request=pull_request, label=VERIFIED_LABEL_STR)
            await self.check_run_handler.set_check_success(name=VERIFIED_LABEL_STR)
        else:
            self.logger.info(f"{self.log_prefix} Processing reset {VERIFIED_LABEL_STR} label on new commit push")
            # Remove verified label
            await self.labels_handler._remove_label(pull_request=pull_request, label=VERIFIED_LABEL_STR)
            await self.check_run_handler.set_check_queued(name=VERIFIED_LABEL_STR)

    async def _sync_verified_check_for_clean_rebase(self, _pull_request: PullRequest, label_names: list[str]) -> None:
        """Sync the verified check run to the new commit SHA after a clean rebase.

        Unlike _process_verified_for_update_or_new_pull_request, this does NOT
        remove/re-add the verified label. It only refreshes the check run state
        to match the existing label on the new head commit.
        """
        if not self.github_webhook.verified_job:
            return

        if VERIFIED_LABEL_STR in label_names:
            await self.check_run_handler.set_check_success(name=VERIFIED_LABEL_STR)
        else:
            await self.check_run_handler.set_check_queued(name=VERIFIED_LABEL_STR)

    async def add_pull_request_owner_as_assingee(self, pull_request: PullRequest) -> None:
        try:
            self.logger.info(f"{self.log_prefix} Adding PR owner as assignee")
            assignee_login = await github_api_call(
                lambda: pull_request.user.login, logger=self.logger, log_prefix=self.log_prefix
            )
            await github_api_call(
                pull_request.add_to_assignees, assignee_login, logger=self.logger, log_prefix=self.log_prefix
            )
        except Exception as exp:
            self.logger.debug(f"{self.log_prefix} Exception while adding PR owner as assignee: {exp}")

            if self.owners_file_handler.root_approvers:
                self.logger.debug(f"{self.log_prefix} Falling back to first approver as assignee")
                await github_api_call(
                    pull_request.add_to_assignees,
                    self.owners_file_handler.root_approvers[0],
                    logger=self.logger,
                    log_prefix=self.log_prefix,
                )

    async def check_if_can_be_merged(self, pull_request: PullRequest, *, skip_automerge: bool = False) -> bool:
        """
        Check if PR can be merged and set the job for it.

        Check the following:
            None of the required status checks in progress.
            Has verified label.
            Has approved from one of the approvers.
            All required run check passed.
            PR status is not 'dirty'.
            PR has no changed requests from approvers.
            PR is not behind its base branch when branch protection requires up-to-date branches.

        Args:
            pull_request: Pull request to evaluate.
            skip_automerge: When True (used by `/merge`), tag the published success check run so
                the separate auto-merge check_run handler does not race the manual merge.

        Returns:
            True only when merge eligibility passes and `set_check_success` completes;
            False otherwise (already merged, failure reasons present, or an error occurred).
        """
        if self.ctx:
            self.ctx.start_step("check_merge_eligibility")

        if await self.skip_if_pull_request_already_merged(pull_request=pull_request):
            self.logger.debug(f"{self.log_prefix} Pull request already merged")
            if self.ctx:
                self.ctx.complete_step("check_merge_eligibility", can_merge=False, reason="already_merged")
            return False

        output: CheckRunOutput = {
            "title": "Check if can be merged",
            "summary": "",
            "text": None,
        }
        failure_output = ""

        try:
            self.logger.info(f"{self.log_prefix} Check if {CAN_BE_MERGED_STR}.")
            await self.check_run_handler.set_check_in_progress(name=CAN_BE_MERGED_STR)

            # Resolve mergeability BEFORE fetching check runs, statuses, review threads, and labels:
            # _get_definitive_mergeable() may poll up to 30s while GitHub computes conflicts, and
            # labels (e.g. `hold`) or check failures arriving during that wait must be reflected in
            # the snapshots below.
            is_pr_mergable = await self._get_definitive_mergeable(pull_request=pull_request)
            self.logger.debug(f"{self.log_prefix} PR mergeable is {is_pr_mergable}")
            if not is_pr_mergable:
                failure_output += f"PR is not mergeable: {is_pr_mergable}\n"

            # Fetch check runs, statuses, and optionally unresolved threads in parallel
            _check_runs_task = github_api_call(
                lambda: list(self.github_webhook.last_commit.get_check_runs()),
                logger=self.logger,
                log_prefix=self.log_prefix,
            )
            _statuses_task = github_api_call(
                lambda: list(self.github_webhook.last_commit.get_statuses()),
                logger=self.logger,
                log_prefix=self.log_prefix,
            )
            _unresolved_threads: list[dict[str, Any]] = []

            if self.github_webhook.required_conversation_resolution:
                _threads_task = self.github_webhook.get_unresolved_review_threads(pr_number=pull_request.number)
                last_commit_check_runs, last_commit_statuses, _unresolved_threads = await asyncio.gather(
                    _check_runs_task, _statuses_task, _threads_task
                )
            else:
                last_commit_check_runs, last_commit_statuses = await asyncio.gather(_check_runs_task, _statuses_task)
            self.logger.debug(
                f"{self.log_prefix} Fetched {len(last_commit_check_runs)} check runs "
                f"and {len(last_commit_statuses)} statuses"
            )
            if last_commit_statuses:
                status_names = [s.context for s in last_commit_statuses]
                self.logger.debug(f"{self.log_prefix} Commit statuses: {status_names}")
            _labels = await self.labels_handler.pull_request_labels_names(pull_request=pull_request)
            self.logger.debug(f"{self.log_prefix} check if can be merged. PR labels are: {_labels}")

            behind_failure_output = await self._check_if_base_branch_protection_blocks_behind_pr(
                pull_request=pull_request
            )
            if behind_failure_output:
                failure_output += behind_failure_output

            (
                required_check_in_progress_failure_output,
                check_runs_in_progress,
            ) = await self.check_run_handler.required_check_in_progress(
                pull_request=pull_request,
                last_commit_check_runs=last_commit_check_runs,
            )
            if required_check_in_progress_failure_output:
                failure_output += required_check_in_progress_failure_output
            self.logger.debug(f"{self.log_prefix} required_check_in_progress_failure_output: {failure_output}")

            labels_failure_output = self.labels_handler.wip_or_hold_labels_exists(labels=_labels)
            if labels_failure_output:
                failure_output += labels_failure_output
            self.logger.debug(f"{self.log_prefix} wip_or_hold_labels_exists: {failure_output}")

            required_check_failed_failure_output = await self.check_run_handler.required_check_failed_or_no_status(
                pull_request=pull_request,
                last_commit_check_runs=last_commit_check_runs,
                last_commit_statuses=last_commit_statuses,
                check_runs_in_progress=check_runs_in_progress,
            )
            if required_check_failed_failure_output:
                failure_output += required_check_failed_failure_output
            self.logger.debug(f"{self.log_prefix} required_check_failed_or_no_status: {failure_output}")

            labels_failure_output = self._check_labels_for_can_be_merged(labels=_labels)
            if labels_failure_output:
                failure_output += labels_failure_output
            self.logger.debug(f"{self.log_prefix} _check_labels_for_can_be_merged: {failure_output}")

            if self.github_webhook.required_conversation_resolution and _unresolved_threads:
                conversation_failure = f"PR has {len(_unresolved_threads)} unresolved review conversation(s):\n"
                for thread in _unresolved_threads:
                    path = thread.get("path", "unknown")
                    line = thread.get("line", "N/A")
                    url = thread.get("url")
                    outdated = " (outdated)" if thread.get("isOutdated") else ""
                    if url:
                        conversation_failure += f"  - {path}:{line}{outdated} ({url})\n"
                    else:
                        conversation_failure += f"  - {path}:{line}{outdated}\n"
                failure_output += conversation_failure
            self.logger.debug(f"{self.log_prefix} unresolved_conversations: {failure_output}")

            pr_approvered_failure_output = await self._check_if_pr_approved(labels=_labels)
            if pr_approvered_failure_output:
                failure_output += pr_approvered_failure_output
            self.logger.debug(f"{self.log_prefix} _check_if_pr_approved: {failure_output}")

            if not failure_output:
                success_written = (
                    await self.check_run_handler.set_check_success(
                        name=CAN_BE_MERGED_STR, external_id=MANUAL_MERGE_CHECK_RUN_EXTERNAL_ID
                    )
                    if skip_automerge
                    else await self.check_run_handler.set_check_success(name=CAN_BE_MERGED_STR)
                )
                if not success_written:
                    self.logger.warning(
                        f"{self.log_prefix} Failed to publish {CAN_BE_MERGED_STR} success check run; "
                        "reporting merge ineligible"
                    )
                    if self.ctx:
                        self.ctx.complete_step(
                            "check_merge_eligibility", can_merge=False, reason="failed_to_set_check_success"
                        )
                    return False
                try:
                    await self.labels_handler._add_label(pull_request=pull_request, label=CAN_BE_MERGED_STR)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # The authoritative success check run is already published; a transient label
                    # update error must not fall through to publish a contradicting failure check.
                    self.logger.exception(
                        f"{self.log_prefix} Failed to add {CAN_BE_MERGED_STR} label after publishing success check run"
                    )
                self.logger.info(f"{self.log_prefix} Pull request can be merged")
                if self.ctx:
                    self.ctx.complete_step("check_merge_eligibility", can_merge=True)
                return True

            self.logger.debug(f"{self.log_prefix} cannot be merged: {failure_output}")
            output["text"] = failure_output
            await self.labels_handler._remove_label(pull_request=pull_request, label=CAN_BE_MERGED_STR)
            await self.check_run_handler.set_check_failure(name=CAN_BE_MERGED_STR, output=output)
            if self.ctx:
                self.ctx.complete_step("check_merge_eligibility", can_merge=False, reason=failure_output)

        except asyncio.CancelledError:
            self.logger.debug(f"{self.log_prefix} Merge check cancelled")
            raise
        except Exception as ex:
            self.logger.exception(f"{self.log_prefix} Failed to check if can be merged, set check run to {FAILURE_STR}")
            _err = "Failed to check if can be merged, check logs"
            output["text"] = _err
            await self.labels_handler._remove_label(pull_request=pull_request, label=CAN_BE_MERGED_STR)
            await self.check_run_handler.set_check_failure(name=CAN_BE_MERGED_STR, output=output)
            if self.ctx:
                self.ctx.fail_step("check_merge_eligibility", ex, traceback.format_exc())

        return False

    async def _check_if_pr_approved(self, labels: list[str]) -> str:
        self.logger.info(f"{self.log_prefix} Check if pull request is approved by pull request labels.")
        self.logger.debug(f"{self.log_prefix} labels are {labels}")

        error: str = ""
        approved_by = []
        lgtm_count: int = 0

        all_reviewers = (
            self.owners_file_handler.all_pull_request_reviewers.copy()
            + self.owners_file_handler.root_approvers.copy()
            + self.owners_file_handler.root_reviewers.copy()
        )
        self.logger.debug(f"{self.log_prefix} all_reviewers: {all_reviewers}")
        all_reviewers_without_pr_owner = {
            _reviewer for _reviewer in all_reviewers if _reviewer != self.github_webhook.parent_committer
        }
        self.logger.debug(f"{self.log_prefix} all_reviewers_without_pr_owner: {all_reviewers_without_pr_owner}")

        all_reviewers_without_pr_owner_and_lgtmed = all_reviewers_without_pr_owner.copy()

        if self.github_webhook.minimum_lgtm:
            for _label in labels:
                if _label.lower().startswith(LGTM_BY_LABEL_PREFIX.lower()):
                    reviewer = _label[len(LGTM_BY_LABEL_PREFIX) :]
                    if reviewer in all_reviewers_without_pr_owner:
                        lgtm_count += 1
                        if reviewer in all_reviewers_without_pr_owner_and_lgtmed:
                            all_reviewers_without_pr_owner_and_lgtmed.remove(reviewer)
        self.logger.debug(f"{self.log_prefix} lgtm_count: {lgtm_count}")

        for _label in labels:
            if _label.lower().startswith(APPROVED_BY_LABEL_PREFIX.lower()):
                approved_by.append(_label[len(APPROVED_BY_LABEL_PREFIX) :])
        self.logger.debug(f"{self.log_prefix} approved_by: {approved_by}")

        missing_approvers = list(set(self.owners_file_handler.all_pull_request_approvers.copy()))
        self.logger.debug(f"{self.log_prefix} missing_approvers: {missing_approvers}")
        owners_data_changed_files = await self.owners_file_handler.owners_data_for_changed_files
        self.logger.debug(f"{self.log_prefix} owners_data_changed_files: {owners_data_changed_files}")

        # If any of root approvers is in approved_by list, the pull request is approved
        for _approver in approved_by:
            if _approver in self.owners_file_handler.root_approvers:
                missing_approvers = []
                break

        if missing_approvers:
            for data in owners_data_changed_files.values():
                required_pr_approvers = data.get("approvers", [])

                for required_pr_approver in required_pr_approvers:
                    if required_pr_approver in approved_by:
                        # Once we found approver in approved_by list, we remove all approvers "
                        # from missing_approvers list for this owners file
                        for _approver in required_pr_approvers:
                            if _approver in missing_approvers:
                                missing_approvers.remove(_approver)

                        break

        missing_approvers = list(set(missing_approvers))
        self.logger.debug(f"{self.log_prefix} missing_approvers after check: {missing_approvers}")

        if missing_approvers:
            error += f"Missing approved from approvers: {', '.join(missing_approvers)}\n"

        if lgtm_count < self.github_webhook.minimum_lgtm:
            if lgtm_count == len(all_reviewers_without_pr_owner):
                self.logger.debug(
                    f"{self.log_prefix} minimum_lgtm is {self.github_webhook.minimum_lgtm}, "
                    f"but number of reviewers is {len(all_reviewers_without_pr_owner)}. "
                    f"PR approved."
                )
            else:
                reviewers_str = ", ".join(all_reviewers_without_pr_owner)
                error += (
                    "Missing lgtm from reviewers. "
                    f"Minimum {self.github_webhook.minimum_lgtm} required, "
                    f"({lgtm_count} given). Reviewers: {reviewers_str}.\n"
                )

        return error

    def _check_labels_for_can_be_merged(self, labels: list[str]) -> str:
        self.logger.debug(f"{self.log_prefix} _check_labels_for_can_be_merged.")
        failure_output = ""

        for _label in labels:
            if _label.lower().startswith(CHANGED_REQUESTED_BY_LABEL_PREFIX.lower()):
                change_request_user = _label[len(CHANGED_REQUESTED_BY_LABEL_PREFIX) :]
                if change_request_user in self.owners_file_handler.all_pull_request_approvers:
                    failure_output += "PR has changed requests from approvers\n"
                    self.logger.debug(f"{self.log_prefix} Found changed request by {change_request_user}")

        missing_required_labels = []
        for _req_label in self.github_webhook.can_be_merged_required_labels:
            if _req_label not in labels:
                missing_required_labels.append(_req_label)
                self.logger.debug(f"{self.log_prefix} Missing required label {_req_label}")

        if missing_required_labels:
            failure_output += f"Missing required labels: {', '.join(missing_required_labels)}\n"

        return failure_output

    async def skip_if_pull_request_already_merged(self, pull_request: PullRequest) -> bool:
        if await github_api_call(lambda: pull_request.is_merged(), logger=self.logger, log_prefix=self.log_prefix):
            self.logger.info(f"{self.log_prefix}: PR is merged, not processing")
            return True

        return False

    async def _welcome_comment_exists(self, pull_request: PullRequest) -> bool:
        """Check if welcome message already exists for this PR."""

        def check_comments() -> bool:
            return any(
                self.github_webhook.issue_url_for_welcome_msg in comment.body
                for comment in pull_request.get_issue_comments()
            )

        return await github_api_call(check_comments, logger=self.logger, log_prefix=self.log_prefix)

    async def regenerate_welcome_message(self, pull_request: PullRequest) -> None:
        """Regenerate and update the welcome message for this PR.

        If a welcome message exists, it will be updated.
        If no welcome message exists, a new one will be created.
        """
        await self.github_webhook.load_welcome_extra_info_from_file()
        welcome_msg = self._prepare_welcome_comment()

        def find_and_update_welcome_comment() -> bool:
            """Find existing welcome comment and update it. Returns True if updated, False if not found."""
            for comment in pull_request.get_issue_comments():
                if self.github_webhook.issue_url_for_welcome_msg in comment.body:
                    comment.edit(body=welcome_msg)
                    return True
            return False

        updated = await github_api_call(find_and_update_welcome_comment, logger=self.logger, log_prefix=self.log_prefix)

        if updated:
            self.logger.info(f"{self.log_prefix} Updated existing welcome message")
        else:
            self.logger.info(f"{self.log_prefix} Creating new welcome message")
            await github_api_call(
                pull_request.create_issue_comment, body=welcome_msg, logger=self.logger, log_prefix=self.log_prefix
            )

    async def _tracking_issue_exists(self, pull_request: PullRequest) -> bool:
        """Check if tracking issue already exists for this PR."""
        expected_body = self._generate_issue_body(pull_request=pull_request)

        def check_issues() -> bool:
            return any(issue.body == expected_body for issue in self.repository.get_issues())

        return await github_api_call(check_issues, logger=self.logger, log_prefix=self.log_prefix)

    async def process_new_or_reprocess_pull_request(self, pull_request: PullRequest) -> None:
        """Process a new or reprocessed PR - handles welcome message, tracking issue, and full workflow.

        This method extracts the core logic from the "opened" event handler to make it reusable
        for both new PRs and the /reprocess command. It includes duplicate prevention checks.
        """
        tasks: list[Coroutine[Any, Any, Any]] = []

        # Add welcome message if it doesn't exist yet
        if not await self._welcome_comment_exists(pull_request=pull_request):
            # Load file-based welcome extra info only when building the welcome message
            await self.github_webhook.load_welcome_extra_info_from_file()
            self.logger.info(f"{self.log_prefix} Adding welcome message to PR")
            welcome_msg = self._prepare_welcome_comment()
            tasks.append(
                github_api_call(
                    pull_request.create_issue_comment, body=welcome_msg, logger=self.logger, log_prefix=self.log_prefix
                )
            )
        else:
            self.logger.info(f"{self.log_prefix} Welcome message already exists, skipping")

        # Add tracking issue if it doesn't exist yet
        if not await self._tracking_issue_exists(pull_request=pull_request):
            self.logger.info(f"{self.log_prefix} Creating tracking issue for PR")
            tasks.append(self.create_issue_for_new_pull_request(pull_request=pull_request))
        else:
            self.logger.info(f"{self.log_prefix} Tracking issue already exists, skipping")

        # Always run these tasks
        tasks.append(self.set_wip_label_based_on_title(pull_request=pull_request))
        tasks.append(self.process_opened_or_synchronize_pull_request(pull_request=pull_request))

        results = await asyncio.gather(*tasks, return_exceptions=True)
        for result in results:
            if isinstance(result, Exception):
                self.logger.error(f"{self.log_prefix} Async task failed: {result}")

        # Set auto merge only after all initialization is done
        await self.set_pull_request_automerge(pull_request=pull_request)

    async def process_command_reprocess(self, pull_request: PullRequest) -> None:
        """Handle /reprocess command - triggers full PR workflow from scratch."""
        # Check if PR is already merged - skip if merged
        if await github_api_call(lambda: pull_request.is_merged(), logger=self.logger, log_prefix=self.log_prefix):
            self.logger.info(f"{self.log_prefix} PR is already merged, skipping reprocess")
            return

        self.logger.info(f"{self.log_prefix} Executing full PR reprocessing workflow")

        # Call the extracted reusable method
        await self.process_new_or_reprocess_pull_request(pull_request=pull_request)
