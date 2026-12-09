from __future__ import annotations

import asyncio
import re
import traceback
from asyncio import Task
from collections.abc import Coroutine, Iterable
from typing import TYPE_CHECKING, Any

from github.CheckRun import CheckRun
from github.GithubException import GithubException
from github.PullRequest import PullRequest
from github.Repository import Repository

from webhook_server.libs.handlers.check_run_handler import CheckRunHandler, CheckRunOutput
from webhook_server.libs.handlers.labels_handler import LabelsHandler
from webhook_server.libs.handlers.owners_files_handler import OwnersFileHandler
from webhook_server.libs.handlers.pull_request_handler import PullRequestHandler
from webhook_server.libs.handlers.runner_handler import RunnerHandler
from webhook_server.test_oracle import call_test_oracle
from webhook_server.utils.constants import (
    APPROVE_STR,
    AUTOMERGE_LABEL_STR,
    BUILD_AND_PUSH_CONTAINER_STR,
    CAN_BE_MERGED_STR,
    CHERRY_PICK_LABEL_PREFIX,
    COMMAND_ADD_ALLOWED_USER_STR,
    COMMAND_ASSIGN_REVIEWER_STR,
    COMMAND_ASSIGN_REVIEWERS_STR,
    COMMAND_CHECK_CAN_MERGE_STR,
    COMMAND_CHERRY_PICK_RETRY_STR,
    COMMAND_CHERRY_PICK_STR,
    COMMAND_MERGE_STR,
    COMMAND_REBASE_STR,
    COMMAND_REGENERATE_WELCOME_STR,
    COMMAND_REPROCESS_STR,
    COMMAND_RETEST_STR,
    COMMAND_SECURITY_OVERRIDE_STR,
    COMMAND_TEST_ORACLE_STR,
    HOLD_LABEL_STR,
    REACTIONS,
    SECURITY_COMMITTER_IDENTITY_STR,
    SECURITY_SUSPICIOUS_PATHS_STR,
    SUCCESS_STR,
    USER_LABELS_DICT,
    VERIFIED_LABEL_STR,
    WIP_STR,
)
from webhook_server.utils.github_retry import github_api_call

if TYPE_CHECKING:
    from webhook_server.libs.github_api import GithubWebhook
    from webhook_server.utils.context import WebhookContext

_background_tasks: set[asyncio.Task[Any]] = set()

# Commands whose only accepted argument is exactly "cancel"; anything else is refused.
_NO_ARGUMENT_COMMANDS: frozenset[str] = frozenset({
    *USER_LABELS_DICT,
    COMMAND_SECURITY_OVERRIDE_STR,
    COMMAND_REPROCESS_STR,
    COMMAND_REGENERATE_WELCOME_STR,
    COMMAND_CHECK_CAN_MERGE_STR,
    COMMAND_ASSIGN_REVIEWERS_STR,
    COMMAND_REBASE_STR,
    COMMAND_TEST_ORACLE_STR,
})


class IssueCommentHandler:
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
        self.check_run_handler = CheckRunHandler(github_webhook=self.github_webhook)
        self.pull_request_handler = PullRequestHandler(
            github_webhook=self.github_webhook, owners_file_handler=self.owners_file_handler
        )
        self.runner_handler = RunnerHandler(
            github_webhook=self.github_webhook, owners_file_handler=self.owners_file_handler
        )

    async def process_comment_webhook_data(self, pull_request: PullRequest) -> None:
        if self.ctx:
            self.ctx.start_step("issue_comment_handler")

        try:
            comment_action = self.hook_data["action"]

            if comment_action in ("edited", "deleted"):
                self.logger.debug(f"{self.log_prefix} Not processing comment. action is {comment_action}")
                if self.ctx:
                    self.ctx.complete_step("issue_comment_handler")
                return

            self.logger.info(f"{self.log_prefix} Processing issue {self.hook_data['issue']['number']}")

            body: str = self.hook_data["comment"]["body"]

            if self.github_webhook.issue_url_for_welcome_msg in body:
                self.logger.debug(
                    f"{self.log_prefix} Welcome message found in issue {pull_request.title}. Not processing"
                )
                if self.ctx:
                    self.ctx.complete_step("issue_comment_handler")
                return

            _user_commands: list[str] = [_cmd.strip("/") for _cmd in body.strip().splitlines() if _cmd.startswith("/")]

            user_login: str = self.hook_data["sender"]["login"]

            # Execute all commands in parallel
            if _user_commands:
                # Cache draft status once to avoid repeated API calls
                is_draft = await github_api_call(
                    lambda: pull_request.draft, logger=self.logger, log_prefix=self.log_prefix
                )

                tasks: list[Coroutine[Any, Any, Any] | Task[Any]] = []
                # /merge is terminal and head-sensitive: it evaluates the PR's current head
                # and merges it, so it must not race head-changing commands from the same
                # comment (e.g. /rebase). Other commands run concurrently; /merge commands
                # run afterwards, sequentially, in comment order.
                scheduled_commands: list[str] = []
                merge_commands: list[str] = []
                for user_command in _user_commands:
                    if user_command.split(" ", 1)[0] == COMMAND_MERGE_STR:
                        merge_commands.append(user_command)
                    else:
                        scheduled_commands.append(user_command)

                for user_command in scheduled_commands:
                    task = asyncio.create_task(
                        self.user_commands(
                            pull_request=pull_request,
                            command=user_command,
                            reviewed_user=user_login,
                            issue_comment_id=self.hook_data["comment"]["id"],
                            is_draft=is_draft,
                        )
                    )
                    tasks.append(task)

                # Execute all non-merge commands concurrently
                results = list(await asyncio.gather(*tasks, return_exceptions=True))

                # Execute /merge commands sequentially after the others have settled
                for user_command in merge_commands:
                    try:
                        await self.user_commands(
                            pull_request=pull_request,
                            command=user_command,
                            reviewed_user=user_login,
                            issue_comment_id=self.hook_data["comment"]["id"],
                            is_draft=is_draft,
                        )
                        results.append(None)
                    except asyncio.CancelledError:
                        raise
                    except Exception as ex:
                        results.append(ex)

                executed_commands = scheduled_commands + merge_commands

                # Check if any command failed
                failed_commands: list[tuple[str, Exception]] = []
                for idx, result in enumerate(results):
                    user_command = executed_commands[idx]
                    if isinstance(result, asyncio.CancelledError):
                        raise result
                    if isinstance(result, Exception):
                        self.logger.error(f"{self.log_prefix} Command execution failed: /{user_command} - {result}")
                        failed_commands.append((user_command, result))

                # If any command failed, mark step as failed
                if failed_commands:
                    # Use first exception for context failure
                    first_failed_command, first_exception = failed_commands[0]
                    error_msg = f"Command /{first_failed_command} failed: {first_exception}"
                    if self.ctx:
                        # Format traceback from the actual exception object
                        tb_lines = traceback.format_exception(
                            type(first_exception), first_exception, first_exception.__traceback__
                        )
                        tb_str = "".join(tb_lines)
                        self.ctx.fail_step("issue_comment_handler", first_exception, tb_str)
                    raise RuntimeError(error_msg) from first_exception

            if self.ctx:
                self.ctx.complete_step("issue_comment_handler")

        except asyncio.CancelledError:
            # Always let cancellation propagate
            raise
        except Exception as ex:
            # If step not already failed, mark it as failed
            if self.ctx and not self.ctx.workflow_steps.get("issue_comment_handler", {}).get("status") == "failed":
                self.ctx.fail_step("issue_comment_handler", ex, traceback.format_exc())
            raise

    async def user_commands(
        self, pull_request: PullRequest, command: str, reviewed_user: str, issue_comment_id: int, *, is_draft: bool
    ) -> None:
        available_commands: list[str] = [
            COMMAND_RETEST_STR,
            COMMAND_REPROCESS_STR,
            COMMAND_CHERRY_PICK_STR,
            COMMAND_CHERRY_PICK_RETRY_STR,
            COMMAND_REBASE_STR,
            COMMAND_ASSIGN_REVIEWERS_STR,
            COMMAND_CHECK_CAN_MERGE_STR,
            COMMAND_MERGE_STR,
            BUILD_AND_PUSH_CONTAINER_STR,
            COMMAND_ASSIGN_REVIEWER_STR,
            COMMAND_ADD_ALLOWED_USER_STR,
            COMMAND_REGENERATE_WELCOME_STR,
            COMMAND_TEST_ORACLE_STR,
            COMMAND_SECURITY_OVERRIDE_STR,
        ]

        command_and_args: list[str] = command.split(" ", 1)
        _command = command_and_args[0]
        _args: str = command_and_args[1] if len(command_and_args) > 1 else ""

        # Check if command is allowed on draft PRs
        if is_draft and _command != COMMAND_TEST_ORACLE_STR:
            allow_commands_on_draft = self.github_webhook.config.get_value("allow-commands-on-draft-prs")
            if not isinstance(allow_commands_on_draft, list):
                self.logger.debug(
                    f"{self.log_prefix} Command {_command} blocked: "
                    "draft PR and allow-commands-on-draft-prs not configured"
                )
                return
            # Empty list means all commands allowed; non-empty list means only those commands
            if len(allow_commands_on_draft) > 0:
                # Sanitize: ensure all entries are strings for safe join and comparison
                allow_commands_on_draft = [str(cmd) for cmd in allow_commands_on_draft]
                if _command not in allow_commands_on_draft:
                    self.logger.debug(
                        f"{self.log_prefix} Command {_command} is not allowed on draft PRs. "
                        f"Allowed commands: {allow_commands_on_draft}"
                    )
                    await github_api_call(
                        pull_request.create_issue_comment,
                        f"Command `/{_command}` is not allowed on draft PRs.\n"
                        f"Allowed commands on draft PRs: {', '.join(allow_commands_on_draft)}",
                        logger=self.logger,
                        log_prefix=self.log_prefix,
                    )
                    return

        self.logger.debug(
            f"{self.log_prefix} User: {reviewed_user}, Command: {_command}, Command args: {_args or 'None'}"
        )
        if _command not in available_commands + list(USER_LABELS_DICT.keys()):
            self.logger.debug(f"{self.log_prefix} Command {command} is not supported.")
            return

        self.logger.info(f"{self.log_prefix} Processing label/user command {command} by user {reviewed_user}")
        self.logger.debug(f"{self.log_prefix} Command {command} is supported.")

        if remove := len(command_and_args) > 1 and _args == "cancel":
            self.logger.debug(f"{self.log_prefix} User requested 'cancel' for command {_command}")

        if (
            _command
            in (
                COMMAND_RETEST_STR,
                COMMAND_ASSIGN_REVIEWER_STR,
                COMMAND_ADD_ALLOWED_USER_STR,
                COMMAND_CHERRY_PICK_RETRY_STR,
            )
            and not _args
        ):
            missing_command_arg_comment_msg: str = f"{_command} requires an argument"
            error_msg: str = f"{self.log_prefix} {missing_command_arg_comment_msg}"
            self.logger.debug(error_msg)
            await github_api_call(
                pull_request.create_issue_comment,
                body=missing_command_arg_comment_msg,
                logger=self.logger,
                log_prefix=self.log_prefix,
            )
            return

        if _command in _NO_ARGUMENT_COMMANDS and _args and _args != "cancel":
            msg = f"`/{_command}` takes no arguments other than `cancel`"
            self.logger.debug(f"{self.log_prefix} {msg}")
            await github_api_call(
                pull_request.create_issue_comment, body=msg, logger=self.logger, log_prefix=self.log_prefix
            )
            return

        if _command == AUTOMERGE_LABEL_STR:
            if not await self.owners_file_handler.is_user_repository_maintainer(
                reviewed_user
            ) and reviewed_user not in (
                await self.owners_file_handler.get_all_repository_maintainers()
                + self.owners_file_handler.all_repository_approvers
            ):
                msg = "Only maintainers or approvers can set pull request to auto-merge"
                self.logger.debug(f"{self.log_prefix} {msg}")
                await github_api_call(
                    pull_request.create_issue_comment, body=msg, logger=self.logger, log_prefix=self.log_prefix
                )
                return

            if remove:
                await self.labels_handler._remove_label(pull_request=pull_request, label=AUTOMERGE_LABEL_STR)
            else:
                await self.labels_handler._add_label(pull_request=pull_request, label=AUTOMERGE_LABEL_STR)

        await self.create_comment_reaction(
            pull_request=pull_request, issue_comment_id=issue_comment_id, reaction=REACTIONS.ok
        )
        self.logger.debug(f"{self.log_prefix} Added reaction to comment.")

        if _command == COMMAND_ASSIGN_REVIEWER_STR:
            if not await self.owners_file_handler.is_user_valid_to_run_commands(
                pull_request=pull_request, reviewed_user=reviewed_user
            ):
                return
            await self._add_reviewer_by_user_comment(pull_request=pull_request, reviewer=_args)

        elif _command == COMMAND_ADD_ALLOWED_USER_STR:
            # The vouch scan only honours `/add-allowed-user @<login>`, so reject extra tokens here
            # instead of acking a grant that will never take effect.
            allowed_user_arg = _args.strip()
            if not re.fullmatch(r"@[A-Za-z0-9][A-Za-z0-9-]{0,38}", allowed_user_arg):
                msg = f"`{_command}` takes exactly one argument: `@<github-login>`"
                self.logger.debug(f"{self.log_prefix} {msg}")
                await github_api_call(
                    pull_request.create_issue_comment, body=msg, logger=self.logger, log_prefix=self.log_prefix
                )
                return

            if not await self.owners_file_handler.is_root_approver(
                reviewed_user
            ) and not await self.owners_file_handler.is_user_repository_maintainer(reviewed_user):
                msg = "Only effective maintainers or root OWNERS approvers can allow a user to run commands"
                self.logger.debug(f"{self.log_prefix} {msg}")
                await github_api_call(
                    pull_request.create_issue_comment, body=msg, logger=self.logger, log_prefix=self.log_prefix
                )
                return

            await github_api_call(
                pull_request.create_issue_comment,
                body=f"{allowed_user_arg} is now allowed to run commands",
                logger=self.logger,
                log_prefix=self.log_prefix,
            )

        elif _command == COMMAND_ASSIGN_REVIEWERS_STR:
            if not await self.owners_file_handler.is_user_valid_to_run_commands(
                pull_request=pull_request, reviewed_user=reviewed_user
            ):
                return
            await self.owners_file_handler.assign_reviewers(pull_request=pull_request)

        elif _command == COMMAND_CHECK_CAN_MERGE_STR:
            if not await self.owners_file_handler.is_user_valid_to_run_commands(
                pull_request=pull_request, reviewed_user=reviewed_user
            ):
                return
            await self.pull_request_handler.check_if_can_be_merged(pull_request=pull_request)

        elif _command == COMMAND_MERGE_STR:
            if not await self.owners_file_handler.is_user_valid_to_run_commands(
                pull_request=pull_request, reviewed_user=reviewed_user
            ):
                return
            await self.process_merge_command(
                pull_request=pull_request,
                reviewed_user=reviewed_user,
                is_draft=is_draft,
                command_args=_args,
            )

        elif _command == COMMAND_CHERRY_PICK_STR:
            if not await self.owners_file_handler.is_user_valid_to_run_commands(
                pull_request=pull_request, reviewed_user=reviewed_user
            ):
                return
            await self.process_cherry_pick_command(
                pull_request=pull_request, command_args=_args, reviewed_user=reviewed_user
            )

        elif _command == COMMAND_CHERRY_PICK_RETRY_STR:
            if not await self.owners_file_handler.is_user_valid_to_run_commands(
                pull_request=pull_request, reviewed_user=reviewed_user
            ):
                return
            await self.process_cherry_pick_retry_command(
                pull_request=pull_request, command_args=_args, reviewed_user=reviewed_user
            )

        elif _command == COMMAND_REBASE_STR:
            if not await self.owners_file_handler.is_user_valid_to_run_commands(
                pull_request=pull_request, reviewed_user=reviewed_user
            ):
                return
            await self.runner_handler.rebase_pr(pull_request=pull_request, reviewed_user=reviewed_user)

        elif _command == COMMAND_RETEST_STR:
            await self.process_retest_command(
                pull_request=pull_request, command_args=_args, reviewed_user=reviewed_user
            )

        elif _command == COMMAND_REPROCESS_STR:
            if not await self.owners_file_handler.is_user_valid_to_run_commands(
                pull_request=pull_request, reviewed_user=reviewed_user
            ):
                return
            await self.pull_request_handler.process_command_reprocess(pull_request=pull_request)

        elif _command == COMMAND_REGENERATE_WELCOME_STR:
            if not await self.owners_file_handler.is_user_valid_to_run_commands(
                pull_request=pull_request, reviewed_user=reviewed_user
            ):
                return
            self.logger.info(f"{self.log_prefix} Regenerating welcome message")
            await self.pull_request_handler.regenerate_welcome_message(pull_request=pull_request)

        elif _command == COMMAND_TEST_ORACLE_STR:
            if not await self.owners_file_handler.is_user_valid_to_run_commands(
                pull_request=pull_request, reviewed_user=reviewed_user
            ):
                return
            task = asyncio.create_task(
                call_test_oracle(
                    github_webhook=self.github_webhook,
                    pull_request=pull_request,
                )
            )
            _background_tasks.add(task)
            task.add_done_callback(_background_tasks.discard)

        elif _command == BUILD_AND_PUSH_CONTAINER_STR:
            if self.github_webhook.build_and_push_container:
                await self.runner_handler.run_build_container(
                    push=True,
                    set_check=False,
                    command_args=_args,
                    reviewed_user=reviewed_user,
                    pull_request=pull_request,
                )
            else:
                msg = f"No {BUILD_AND_PUSH_CONTAINER_STR} configured for this repository"
                error_msg = f"{self.log_prefix} {msg}"
                self.logger.debug(error_msg)
                await github_api_call(
                    pull_request.create_issue_comment, msg, logger=self.logger, log_prefix=self.log_prefix
                )

        elif _command == COMMAND_SECURITY_OVERRIDE_STR:
            if not await self.owners_file_handler.is_user_repository_maintainer(
                reviewed_user
            ) and not await self.owners_file_handler.is_root_approver(reviewed_user):
                msg = "Only maintainers can use `/security-override`"
                self.logger.debug(f"{self.log_prefix} {msg}")
                await github_api_call(
                    pull_request.create_issue_comment, body=msg, logger=self.logger, log_prefix=self.log_prefix
                )
                return

            if remove:
                # Re-run security checks to re-evaluate
                await self.runner_handler.run_security_suspicious_paths()
                await self.runner_handler.run_security_committer_identity()
                self.logger.info(f"{self.log_prefix} Security checks re-run by {reviewed_user}")
                await github_api_call(
                    pull_request.create_issue_comment,
                    body=f"Security override removed by @{reviewed_user}. Security checks re-run.",
                    logger=self.logger,
                    log_prefix=self.log_prefix,
                )
            else:
                # Set security check runs to success (override)
                if (
                    not self.github_webhook.security_suspicious_paths
                    and not self.github_webhook.security_committer_identity_check
                ):
                    msg = "No security checks are enabled — nothing to override."
                    self.logger.debug(f"{self.log_prefix} {msg}")
                    await github_api_call(
                        pull_request.create_issue_comment, body=msg, logger=self.logger, log_prefix=self.log_prefix
                    )
                    return

                override_output: CheckRunOutput = {
                    "title": f"Overridden by maintainer @{reviewed_user}",
                    "summary": "Security check overridden by maintainer",
                    "text": (
                        f"This security check was overridden by maintainer @{reviewed_user}.\n\n"
                        "Use `/security-override cancel` to re-run security checks."
                    ),
                }
                if self.github_webhook.security_suspicious_paths:
                    await self.check_run_handler.set_check_success(
                        name=SECURITY_SUSPICIOUS_PATHS_STR, output=override_output
                    )
                if self.github_webhook.security_committer_identity_check:
                    await self.check_run_handler.set_check_success(
                        name=SECURITY_COMMITTER_IDENTITY_STR, output=override_output
                    )
                self.logger.info(f"{self.log_prefix} Security override applied by {reviewed_user}")
                await github_api_call(
                    pull_request.create_issue_comment,
                    body=f"Security checks overridden by @{reviewed_user}. Security check runs set to pass.",
                    logger=self.logger,
                    log_prefix=self.log_prefix,
                )

        elif _command == WIP_STR:
            if not await self._can_manage_pr_status_label(pull_request=pull_request, reviewed_user=reviewed_user):
                return
            wip_for_title: str = f"{WIP_STR.upper()}:"
            if remove:
                label_changed = await self.labels_handler._remove_label(pull_request=pull_request, label=WIP_STR)
                if label_changed:
                    pr_title = await github_api_call(
                        lambda: pull_request.title, logger=self.logger, log_prefix=self.log_prefix
                    )
                    # Case-insensitive check and removal of WIP prefix
                    pr_title_upper = pr_title.upper()
                    if pr_title_upper.startswith("WIP: "):
                        new_title = pr_title[5:]  # Remove "WIP: " (5 chars)
                        await github_api_call(
                            pull_request.edit, title=new_title, logger=self.logger, log_prefix=self.log_prefix
                        )
                    elif pr_title_upper.startswith("WIP:"):
                        new_title = pr_title[4:]  # Remove "WIP:" (4 chars)
                        await github_api_call(
                            pull_request.edit, title=new_title, logger=self.logger, log_prefix=self.log_prefix
                        )
            else:
                label_changed = await self.labels_handler._add_label(pull_request=pull_request, label=WIP_STR)
                if label_changed:
                    pr_title = await github_api_call(
                        lambda: pull_request.title, logger=self.logger, log_prefix=self.log_prefix
                    )
                    # Case-insensitive check: only prepend if prefix is not already there (idempotent)
                    if not pr_title.upper().startswith("WIP:"):
                        await github_api_call(
                            pull_request.edit,
                            title=f"{wip_for_title} {pr_title}",
                            logger=self.logger,
                            log_prefix=self.log_prefix,
                        )

        elif _command == HOLD_LABEL_STR:
            if not await self._can_manage_hold_label(pull_request=pull_request, reviewed_user=reviewed_user):
                return
            if remove:
                await self.labels_handler._remove_label(pull_request=pull_request, label=HOLD_LABEL_STR)
            else:
                await self.labels_handler._add_label(pull_request=pull_request, label=HOLD_LABEL_STR)

        elif _command == VERIFIED_LABEL_STR:
            if not await self._can_manage_pr_status_label(pull_request=pull_request, reviewed_user=reviewed_user):
                return
            if remove:
                await self.labels_handler._remove_label(pull_request=pull_request, label=VERIFIED_LABEL_STR)
                await self.check_run_handler.set_check_queued(name=VERIFIED_LABEL_STR)
            else:
                await self.labels_handler._add_label(pull_request=pull_request, label=VERIFIED_LABEL_STR)
                await self.check_run_handler.set_check_success(name=VERIFIED_LABEL_STR)

        elif _command != AUTOMERGE_LABEL_STR:
            await self.labels_handler.label_by_user_comment(
                pull_request=pull_request,
                user_requested_label=_command,
                remove=remove,
                reviewed_user=reviewed_user,
            )
            if _command == APPROVE_STR and not remove:
                task = asyncio.create_task(
                    call_test_oracle(
                        github_webhook=self.github_webhook,
                        pull_request=pull_request,
                        trigger="approved",
                    )
                )
                _background_tasks.add(task)
                task.add_done_callback(_background_tasks.discard)

    async def process_merge_command(
        self, pull_request: PullRequest, reviewed_user: str, *, is_draft: bool, command_args: str = ""
    ) -> None:
        """Process `/merge` command — one-time merge for local approvers.

        Allowed only when every OWNERS dir matching the changed files explicitly sets
        `root-approvers: false` and the user is an approver of every one of those dirs —
        a PR touching dirs the user cannot approve is not mergeable by them. The merge is
        evaluated once, at the moment the command is sent: if the latest server `can-be-merged`
        check run on the current head SHA is already green, the PR is merged immediately;
        otherwise the server re-evaluates `check_if_can_be_merged` live to handle in-progress,
        queued, stale, or missing runs (e.g. same-comment `/approve` + `/merge`). If the live
        check still does not pass, a comment is posted and nothing else happens — no label is
        added and no future merge is armed. Never allowed on draft PRs. Opt-in: the command
        works only when `allow-merge-command` is enabled for the repository (repo level or
        global). The PR is merged with the method configured via `merge-command-method`
        (default: squash).
        """
        if not self.github_webhook.allow_merge_command:
            msg = (
                "`/merge` is not enabled for this repository "
                "(set `allow-merge-command: true` in the webhook server config)"
            )
            self.logger.debug(f"{self.log_prefix} {msg}")
            await github_api_call(
                pull_request.create_issue_comment, body=msg, logger=self.logger, log_prefix=self.log_prefix
            )
            return

        if command_args:
            msg = "`/merge` takes no arguments"
            self.logger.debug(f"{self.log_prefix} {msg}")
            await github_api_call(
                pull_request.create_issue_comment, body=msg, logger=self.logger, log_prefix=self.log_prefix
            )
            return

        if is_draft:
            msg = "`/merge` is not allowed on draft PRs"
            self.logger.debug(f"{self.log_prefix} {msg}")
            await github_api_call(
                pull_request.create_issue_comment, body=msg, logger=self.logger, log_prefix=self.log_prefix
            )
            return

        root_approvers_required = await self.owners_file_handler.get_root_approvers_required_for_pr()
        if root_approvers_required:
            msg = (
                "`/merge` is allowed only when `root-approvers: false` is set "
                "for every OWNERS dir covering the changed files"
            )
            self.logger.debug(f"{self.log_prefix} {msg}. user: {reviewed_user}")
            await github_api_call(
                pull_request.create_issue_comment, body=msg, logger=self.logger, log_prefix=self.log_prefix
            )
            return

        # Maintainers and root approvers may merge regardless of per-dir ownership.
        if not await self.owners_file_handler.is_user_repository_maintainer(
            reviewed_user
        ) and not await self.owners_file_handler.is_root_approver(reviewed_user):
            # The sender must be an approver of every matched OWNERS dir, not of any one of them
            # (the union) — a PR touching dirs the sender cannot approve is not mergeable by them.
            approvers_by_dir = await self.owners_file_handler.get_local_approvers_by_dir()
            missing_dirs = [
                _dir
                for _dir, _approvers in approvers_by_dir.items()
                if not self._is_user_in_approvers(reviewed_user=reviewed_user, approvers=_approvers)
            ]
            if missing_dirs:
                msg = (
                    f"`/merge` is allowed only for approvers of every OWNERS dir covering the changed files. "
                    f"{reviewed_user} is not an approver of: {', '.join(sorted(missing_dirs))}"
                )
                self.logger.debug(f"{self.log_prefix} {msg}")
                await github_api_call(
                    pull_request.create_issue_comment, body=msg, logger=self.logger, log_prefix=self.log_prefix
                )
                return

        # Refresh the PR from GitHub and verify the head still matches the commit whose data
        # the webhook loaded: commits pushed since then invalidate the can-be-merged evaluation,
        # and the merge must never run against stale head data.
        await github_api_call(pull_request.update, logger=self.logger, log_prefix=self.log_prefix)
        current_head_sha = await github_api_call(
            lambda: pull_request.head.sha, logger=self.logger, log_prefix=self.log_prefix
        )
        last_commit_sha = await github_api_call(
            lambda: self.github_webhook.last_commit.sha, logger=self.logger, log_prefix=self.log_prefix
        )
        if current_head_sha != last_commit_sha:
            msg = (
                "New commits were pushed since the can-be-merged check. "
                "Re-run `/check-can-merge` and send `/merge` again once green"
            )
            self.logger.info(f"{self.log_prefix} {msg}")
            await github_api_call(
                pull_request.create_issue_comment, body=msg, logger=self.logger, log_prefix=self.log_prefix
            )
            return

        # Required labels are re-verified at merge time: the green check run is a snapshot,
        # and removing a required label after it passed must not leave the PR mergeable.
        required_labels = self.github_webhook.can_be_merged_required_labels
        if required_labels:
            current_labels = await github_api_call(
                lambda: [_label.name for _label in pull_request.labels],
                logger=self.logger,
                log_prefix=self.log_prefix,
            )
            removed_labels = [_label for _label in required_labels if _label not in current_labels]
            if removed_labels:
                msg = (
                    f"Required label(s) missing since the {CAN_BE_MERGED_STR} check: "
                    f"{', '.join(removed_labels)}. Add them and re-run `/check-can-merge` before `/merge`"
                )
                self.logger.info(f"{self.log_prefix} {msg}")
                await github_api_call(
                    pull_request.create_issue_comment, body=msg, logger=self.logger, log_prefix=self.log_prefix
                )
                return

        # Serialize concurrent /merge calls and hold off auto-merge while /merge evaluates
        # and submits its SHA-pinned merge with the configured merge method.
        try:
            manual_lock_fd, waited_for_lock = await self.check_run_handler.acquire_manual_merge_lock(
                pr_number=pull_request.number
            )
        except OSError:
            self.logger.exception(
                f"{self.log_prefix} Failed to acquire manual merge lock for pull request #{pull_request.number}"
            )
            await github_api_call(
                pull_request.create_issue_comment,
                body="Failed to merge, check server logs for details",
                logger=self.logger,
                log_prefix=self.log_prefix,
            )
            return

        if manual_lock_fd is None:
            try:
                if await github_api_call(pull_request.is_merged, logger=self.logger, log_prefix=self.log_prefix):
                    self.logger.info(f"{self.log_prefix} Pull request #{pull_request.number} already merged")
                    return
            except asyncio.CancelledError:
                raise
            except Exception:
                self.logger.exception(f"{self.log_prefix} Failed to check if pull request already merged")
            msg = "A merge is already in progress for this pull request; try `/merge` again once it finishes"
            self.logger.info(f"{self.log_prefix} {msg} (PR #{pull_request.number})")
            await github_api_call(
                pull_request.create_issue_comment, body=msg, logger=self.logger, log_prefix=self.log_prefix
            )
            return

        try:
            if waited_for_lock:
                # A previous /merge finished while we waited; return silently if the PR is now merged.
                try:
                    if await github_api_call(pull_request.is_merged, logger=self.logger, log_prefix=self.log_prefix):
                        self.logger.info(f"{self.log_prefix} Pull request #{pull_request.number} already merged")
                        return
                except asyncio.CancelledError:
                    raise
                except Exception:
                    self.logger.exception(f"{self.log_prefix} Failed to check if pull request already merged")

            latest_conclusion = await github_api_call(
                self._latest_server_can_be_merged_conclusion, logger=self.logger, log_prefix=self.log_prefix
            )
            if latest_conclusion != SUCCESS_STR:
                self.logger.info(
                    f"{self.log_prefix} Latest server {CAN_BE_MERGED_STR} conclusion is {latest_conclusion!r}, "
                    f"re-evaluating {CAN_BE_MERGED_STR} live"
                )
                try:
                    can_merge = await self.pull_request_handler.check_if_can_be_merged(
                        pull_request=pull_request, skip_automerge=True
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    self.logger.exception(
                        f"{self.log_prefix} Failed to evaluate {CAN_BE_MERGED_STR} for pull request "
                        f"#{pull_request.number}"
                    )
                    msg = (
                        f"Failed to evaluate {CAN_BE_MERGED_STR} check for the current head commit, "
                        "not merging. Check server logs for details"
                    )
                    await github_api_call(
                        pull_request.create_issue_comment, body=msg, logger=self.logger, log_prefix=self.log_prefix
                    )
                    return

                if not can_merge:
                    try:
                        if await github_api_call(
                            pull_request.is_merged, logger=self.logger, log_prefix=self.log_prefix
                        ):
                            self.logger.info(f"{self.log_prefix} Pull request #{pull_request.number} already merged")
                            return
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        self.logger.exception(f"{self.log_prefix} Failed to check if pull request already merged")
                    msg = f"{CAN_BE_MERGED_STR} check is not green for the current head commit, not merging"
                    self.logger.info(f"{self.log_prefix} {msg}")
                    await github_api_call(
                        pull_request.create_issue_comment, body=msg, logger=self.logger, log_prefix=self.log_prefix
                    )
                    return

            try:
                # Pin the merge to the head SHA whose check runs were validated: GitHub rejects
                # the merge with 409 if the PR head has moved since, so commits pushed after the
                # can-be-merged evaluation can never be merged under a stale green run.
                # Shield the merge task and defer lock release until it actually completes so
                # cancellation during shutdown never releases the lock while the HTTP merge
                # request is still executing in its worker thread.
                merge_task: asyncio.Task[Any] = asyncio.create_task(
                    github_api_call(
                        pull_request.merge,
                        merge_method=self.github_webhook.merge_command_method,
                        sha=last_commit_sha,
                        logger=self.logger,
                        log_prefix=self.log_prefix,
                    )
                )
                _background_tasks.add(merge_task)
                merge_lock_fd = manual_lock_fd
                manual_lock_fd = None
                released = False

                def _release_once() -> None:
                    nonlocal released
                    if not released:
                        released = True
                        self.check_run_handler.release_manual_merge_lock(merge_lock_fd)

                def _on_merge_done(task: asyncio.Task[Any]) -> None:
                    _background_tasks.discard(task)
                    if not task.cancelled():
                        task.exception()
                    _release_once()

                merge_task.add_done_callback(_on_merge_done)
                try:
                    merge_status = await asyncio.shield(merge_task)
                finally:
                    if merge_task.done():
                        _release_once()

                # A 200 response can still carry merged=false — treat that as a failure instead of
                # reporting success just because no exception was raised.
                merged = bool(merge_status) and bool(
                    await github_api_call(lambda: merge_status.merged, logger=self.logger, log_prefix=self.log_prefix)
                )
                if not merged:
                    msg = (
                        "GitHub reported the merge as not completed — "
                        "check the pull request state and send `/merge` again"
                    )
                    self.logger.warning(f"{self.log_prefix} {msg}")
                    await github_api_call(
                        pull_request.create_issue_comment, body=msg, logger=self.logger, log_prefix=self.log_prefix
                    )
                    return
                self.logger.info(f"{self.log_prefix} Merged pull request #{pull_request.number} by /merge command")
            except Exception as ex:
                # A parallel /merge task (duplicate command lines in one comment) may have already
                # merged the PR. The shared PullRequest object caches its attributes, so refresh
                # from GitHub before reading `merged` (best-effort: must not mask the original error).
                try:
                    await github_api_call(pull_request.update, logger=self.logger, log_prefix=self.log_prefix)
                    if await github_api_call(
                        lambda: pull_request.merged, logger=self.logger, log_prefix=self.log_prefix
                    ):
                        self.logger.info(f"{self.log_prefix} Pull request #{pull_request.number} already merged")
                        return
                except Exception:
                    self.logger.exception(f"{self.log_prefix} Failed to check if pull request already merged")

                if isinstance(ex, GithubException) and ex.status in (405, 409):
                    # 409: head moved or a merge conflict from a base advance. 405 covers several
                    # distinct causes that need different advice: a parallel /merge that won
                    # before the merged flag propagated to a fresh read; the configured merge
                    # method disabled by repository policy (no retry can succeed there); and
                    # branch protection (missing required reviews or status checks), which
                    # re-sending /merge alone cannot fix.
                    error_message = str(ex.data.get("message", "")) if isinstance(ex.data, dict) else ""
                    _method = self.github_webhook.merge_command_method
                    _error_lower = error_message.lower()
                    if ex.status == 405 and "disabled" in _error_lower and _method in _error_lower:
                        msg = (
                            f"Merge rejected — {_method} merges are disabled for this repository by its policy; "
                            f"`/merge` uses the {_method} method and cannot work here"
                        )
                    elif ex.status == 405:
                        msg = (
                            "Merge rejected — GitHub refused the merge. This is commonly branch protection "
                            "(missing required reviews or status checks) or a parallel merge that already "
                            "completed. Check the pull request's merge requirements and send `/merge` again "
                            "once they are met"
                        )
                    else:
                        msg = (
                            "Merge rejected — the PR head changed or a merge conflict appeared since the "
                            "can-be-merged check. Re-run `/check-can-merge` and send `/merge` again once green"
                        )
                    self.logger.info(f"{self.log_prefix} {msg}")
                    await github_api_call(
                        pull_request.create_issue_comment, body=msg, logger=self.logger, log_prefix=self.log_prefix
                    )
                    return
                self.logger.exception(f"{self.log_prefix} Failed to merge pull request #{pull_request.number}")
                await github_api_call(
                    pull_request.create_issue_comment,
                    body="Failed to merge, check server logs for details",
                    logger=self.logger,
                    log_prefix=self.log_prefix,
                )
        finally:
            if manual_lock_fd is not None:
                self.check_run_handler.release_manual_merge_lock(manual_lock_fd)

    @staticmethod
    def _normalized_login(user: str) -> str:
        """Normalize a GitHub login for comparison (strip @, trim, casefold)."""
        return user.lstrip("@").strip().casefold()

    def _latest_server_can_be_merged_conclusion(self) -> str | None:
        """Return the conclusion of the latest server-run can-be-merged check (plain value).

        Must be called through github_api_call, so every PyGithub read below (check-run
        listing, app identity, name, id, conclusion) is covered by the retry policy.
        Every status update creates a new check run, so multiple `can-be-merged` runs can
        exist for one head SHA — pick the latest by id, independent of API ordering. Only
        runs created by this server's GitHub App count: a PR branch could otherwise add a
        job named `can-be-merged` and unlock the merge under its own green run.
        """
        check_runs = list(self.github_webhook.last_commit.get_check_runs())
        server_runs = [
            _check_run
            for _check_run in check_runs
            if _check_run.name == CAN_BE_MERGED_STR and self._is_server_check_run(_check_run)
        ]
        latest_run = max(server_runs, key=lambda _check_run: _check_run.id, default=None)
        return latest_run.conclusion if latest_run is not None else None

    def _is_server_check_run(self, check_run: CheckRun) -> bool:
        """Return True if the check run was created by this server's GitHub App."""
        return self.check_run_handler.is_server_check_run(check_run)

    def _is_user_in_approvers(self, reviewed_user: str, approvers: Iterable[str]) -> bool:
        """Return True if the user is in the given approvers list (login-normalized)."""
        return self._normalized_login(reviewed_user) in {self._normalized_login(_approver) for _approver in approvers}

    def _is_pull_request_approver(self, reviewed_user: str) -> bool:
        """Return True if the user is an approver of the PR's changed files (per OWNERS)."""
        return self._is_user_in_approvers(
            reviewed_user=reviewed_user, approvers=self.owners_file_handler.all_pull_request_approvers
        )

    async def create_comment_reaction(self, pull_request: PullRequest, issue_comment_id: int, reaction: str) -> None:
        _comment = await github_api_call(
            pull_request.get_issue_comment, issue_comment_id, logger=self.logger, log_prefix=self.log_prefix
        )
        await github_api_call(_comment.create_reaction, reaction, logger=self.logger, log_prefix=self.log_prefix)

    async def _can_manage_pr_status_label(self, pull_request: PullRequest, reviewed_user: str) -> bool:
        """Allow /verified and /wip for the PR author or users allowed to run commands.

        Status labels are intentionally usable by the PR author without requiring
        collaborators/OWNERS membership, but random commenters must not set them.
        Hold uses the narrower `_can_manage_hold_label` gate.
        """
        normalized_user = reviewed_user.lstrip("@").strip()
        if normalized_user.casefold() == self.github_webhook.parent_committer.casefold():
            return True
        return await self.owners_file_handler.is_user_valid_to_run_commands(
            pull_request=pull_request, reviewed_user=reviewed_user
        )

    async def _can_manage_hold_label(self, pull_request: PullRequest, reviewed_user: str) -> bool:
        """Allow /hold for the PR author or OWNERS approvers.

        Hold is merge-blocking, so it is narrower than /verified and /wip
        (which use `_can_manage_pr_status_label`). Authors may hold their own
        PR; other users must be pull-request approvers.
        """
        normalized_user = reviewed_user.lstrip("@").strip()
        if normalized_user.casefold() == self.github_webhook.parent_committer.casefold():
            return True
        if self._is_pull_request_approver(reviewed_user=reviewed_user):
            return True
        self.logger.debug(
            f"{self.log_prefix} {reviewed_user} is not the PR author or an approver, "
            f"not changing {HOLD_LABEL_STR} label"
        )
        await github_api_call(
            pull_request.create_issue_comment,
            f"{reviewed_user} cannot manage hold — only the PR author or approvers can mark a pull request with hold",
            logger=self.logger,
            log_prefix=self.log_prefix,
        )
        return False

    async def _add_reviewer_by_user_comment(self, pull_request: PullRequest, reviewer: str) -> None:
        reviewer = reviewer.strip("@")
        self.logger.info(f"{self.log_prefix} Adding reviewer {reviewer} by user comment")
        repo_collaborators = await github_api_call(
            lambda: list(self.repository.get_collaborators()),
            logger=self.logger,
            log_prefix=self.log_prefix,
        )
        self.logger.debug(f"{self.log_prefix} Found {len(repo_collaborators)} repo collaborators")

        for collaborator in repo_collaborators:
            if collaborator.login == reviewer:
                await github_api_call(
                    pull_request.create_review_request, [reviewer], logger=self.logger, log_prefix=self.log_prefix
                )
                return

        _err = f"not adding reviewer {reviewer} by user comment, {reviewer} is not a repository collaborator"
        self.logger.debug(f"{self.log_prefix} {_err}")
        await github_api_call(pull_request.create_issue_comment, _err, logger=self.logger, log_prefix=self.log_prefix)

    async def process_cherry_pick_command(
        self, pull_request: PullRequest, command_args: str, reviewed_user: str
    ) -> None:
        """Process cherry-pick command for pull requests.

        This method handles cherry-pick requests for both unmerged and merged PRs.
        Cherry-pick labels (cherry-pick-<branch-name>) are added in BOTH scenarios:

        **Unmerged PRs:**
        - Labels indicate which branches need cherry-picking after the PR is merged
        - Labels act as a TODO list for automatic cherry-picking
        - When the PR is merged, the PR handler detects these labels and triggers cherry-picks

        **Merged PRs:**
        - Cherry-picks are executed immediately for all target branches
        - Labels are added to track which branches have been cherry-picked to
        - Labels serve as a historical record of completed cherry-pick operations
        - Helps with auditing and tracking which releases include this change

        Args:
            pull_request: The pull request to cherry-pick
            command_args: Space-separated list of target branches (e.g., "v1.0 v2.0")
            reviewed_user: User who requested the cherry-pick

        Example:
            # Unmerged PR: /cherry-pick v1.0 v2.0
            # - Adds labels: cherry-pick-v1.0, cherry-pick-v2.0
            # - Posts comment explaining labels will trigger auto cherry-pick on merge

            # Merged PR: /cherry-pick v1.0 v2.0
            # - Adds labels: cherry-pick-v1.0, cherry-pick-v2.0 as idempotency markers
            # - Executes cherry-pick to v1.0 and v2.0 immediately
            # - Remove the label to retry a failed cherry-pick

        Duplicate prevention:
            If a cherry-pick label already exists for a target branch, that branch is
            skipped. To re-trigger a cherry-pick, remove the label and run the command again.
        """
        _target_branches: list[str] = command_args.split()
        _exits_target_branches: set[str] = set()
        _non_exits_target_branches_msg: str = ""
        self.logger.debug(f"{self.log_prefix} Processing cherry pick for branches {_target_branches}")

        for _target_branch in _target_branches:
            try:
                await github_api_call(
                    self.repository.get_branch, _target_branch, logger=self.logger, log_prefix=self.log_prefix
                )
                _exits_target_branches.add(_target_branch)
            except Exception:
                _non_exits_target_branches_msg += f"Target branch `{_target_branch}` does not exist\n"
        self.logger.debug(
            f"{self.log_prefix} Found target branches {_exits_target_branches} "
            f"and not found {_non_exits_target_branches_msg}"
        )

        if _non_exits_target_branches_msg:
            self.logger.info(f"{self.log_prefix} {_non_exits_target_branches_msg}")
            await github_api_call(
                pull_request.create_issue_comment,
                _non_exits_target_branches_msg,
                logger=self.logger,
                log_prefix=self.log_prefix,
            )

        if not _exits_target_branches:
            return

        # Filter out branches that already have cherry-pick labels
        existing_labels = {
            label.name
            for label in await github_api_call(
                lambda: list(pull_request.labels), logger=self.logger, log_prefix=self.log_prefix
            )
        }
        _already_cherry_picked: list[str] = []
        _branches_to_process: set[str] = set()

        for _branch in _exits_target_branches:
            label_name = f"{CHERRY_PICK_LABEL_PREFIX}{_branch}"
            if label_name in existing_labels:
                _already_cherry_picked.append(_branch)
            else:
                _branches_to_process.add(_branch)

        if _already_cherry_picked:
            already_msg = ", ".join(f"`{b}`" for b in _already_cherry_picked)
            await github_api_call(
                pull_request.create_issue_comment,
                f"Cherry-pick label already present for: {already_msg}\n"
                "To re-trigger, remove the cherry-pick label(s) and run the command again.",
                logger=self.logger,
                log_prefix=self.log_prefix,
            )

        if not _branches_to_process:
            return

        cp_labels: list[str] = [f"{CHERRY_PICK_LABEL_PREFIX}{_branch}" for _branch in _branches_to_process]

        is_merged = await github_api_call(lambda: pull_request.merged, logger=self.logger, log_prefix=self.log_prefix)
        if not is_merged:
            info_msg: str = f"""
Cherry-pick requested for PR: `{pull_request.title}` by user `{reviewed_user}`
Adding label/s `{" ".join(cp_labels)}` for automatic cherry-pick once the PR is merged
"""

            self.logger.info(f"{self.log_prefix} {info_msg}")
            await github_api_call(
                pull_request.create_issue_comment, info_msg, logger=self.logger, log_prefix=self.log_prefix
            )
        else:
            for _branch in _branches_to_process:
                label_added = await self.labels_handler._add_label(
                    pull_request=pull_request,
                    label=f"{CHERRY_PICK_LABEL_PREFIX}{_branch}",
                )
                if not label_added:
                    self.logger.info(
                        f"{self.log_prefix} Skipping cherry-pick for {_branch},"
                        " label already exists or could not be added"
                    )
                    continue
                await self.runner_handler.cherry_pick(
                    pull_request=pull_request,
                    target_branch=_branch,
                    assign_to_pr_owner=self.github_webhook.cherry_pick_assign_to_pr_author,
                )
            return

        for _cp_label in cp_labels:
            await self.labels_handler._add_label(pull_request=pull_request, label=_cp_label)

    async def process_cherry_pick_retry_command(
        self, pull_request: PullRequest, command_args: str, reviewed_user: str
    ) -> None:
        """Process cherry-pick-retry command on a merged PR.

        Retries a cherry-pick for a specific branch when the original cherry-pick
        failed or the cherry-pick PR has issues. Only works on merged PRs where
        the cherry-pick label already exists.

        Steps:
        1. Validate the PR is merged
        2. Validate the cherry-pick label exists (this is a retry, not a new cherry-pick)
        3. Close any existing failed cherry-pick PR for that branch (created by bot)
        4. Re-run cherry_pick() for the target branch

        Args:
            pull_request: The original merged pull request
            command_args: Target branch name to retry cherry-pick for
            reviewed_user: User who requested the retry
        """
        target_branch = command_args.strip()

        if not target_branch:
            msg = "cherry-pick-retry requires a branch name"
            self.logger.debug(f"{self.log_prefix} {msg}")
            await github_api_call(
                pull_request.create_issue_comment, msg, logger=self.logger, log_prefix=self.log_prefix
            )
            return

        # Validate exactly one branch name
        if " " in target_branch:
            msg = "cherry-pick-retry accepts exactly one branch name"
            self.logger.debug(f"{self.log_prefix} {msg}")
            await github_api_call(
                pull_request.create_issue_comment, msg, logger=self.logger, log_prefix=self.log_prefix
            )
            return

        self.logger.info(f"{self.log_prefix} Processing cherry-pick retry for branch {target_branch}")

        # Validate PR is merged
        is_merged = await github_api_call(lambda: pull_request.merged, logger=self.logger, log_prefix=self.log_prefix)
        if not is_merged:
            msg = "Cherry-pick retry can only be used on merged PRs"
            self.logger.debug(f"{self.log_prefix} {msg}")
            await github_api_call(
                pull_request.create_issue_comment, msg, logger=self.logger, log_prefix=self.log_prefix
            )
            return

        # Validate the cherry-pick label exists (this is a retry, not a new cherry-pick)
        cherry_pick_label = f"{CHERRY_PICK_LABEL_PREFIX}{target_branch}"
        existing_labels = {
            label.name
            for label in await github_api_call(
                lambda: list(pull_request.labels), logger=self.logger, log_prefix=self.log_prefix
            )
        }
        if cherry_pick_label not in existing_labels:
            msg = (
                f"Cherry-pick label `{cherry_pick_label}` not found on this PR.\n"
                f"Use `/{COMMAND_CHERRY_PICK_STR} {target_branch}` to create a new cherry-pick."
            )
            self.logger.debug(f"{self.log_prefix} {msg}")
            await github_api_call(
                pull_request.create_issue_comment, msg, logger=self.logger, log_prefix=self.log_prefix
            )
            return

        # Find and close existing failed cherry-pick PR for this branch (created by bot)
        pr_title_prefix = f"CherryPicked: [{target_branch}]"
        original_pr_url = await github_api_call(
            lambda: pull_request.html_url, logger=self.logger, log_prefix=self.log_prefix
        )
        self.logger.debug(
            f"{self.log_prefix} Cherry-pick retry: looking for open PRs with title prefix "
            f"'{pr_title_prefix}' referencing {original_pr_url}"
        )
        # Convert PaginatedList to list inside github_api_call to avoid blocking iteration.
        # After materialization, basic properties (.title, .number, .user.login, .body) are cached.
        open_pulls = await github_api_call(
            lambda: list(self.repository.get_pulls(state="open")),
            logger=self.logger,
            log_prefix=self.log_prefix,
        )
        self.logger.debug(f"{self.log_prefix} Cherry-pick retry: found {len(open_pulls)} open PRs to scan")
        closed_old_pr = False
        for open_pr in open_pulls:
            if not open_pr.title.startswith(pr_title_prefix):
                self.logger.debug(
                    f"{self.log_prefix} Cherry-pick retry: PR #{open_pr.number} title "
                    f"'{open_pr.title}' does not match prefix '{pr_title_prefix}', skipping"
                )
                continue

            self.logger.debug(f"{self.log_prefix} Cherry-pick retry: PR #{open_pr.number} title matches prefix")

            # Verify the PR was created by our app's bot
            # If app_bot_login is not set, skip the close step entirely — can't verify ownership
            if not self.github_webhook.app_bot_login:
                self.logger.error(
                    f"{self.log_prefix} Cherry-pick retry: app_bot_login not set — "
                    "cannot verify PR ownership, skipping close step"
                )
                break

            if open_pr.user.login != self.github_webhook.app_bot_login:
                self.logger.debug(
                    f"{self.log_prefix} Cherry-pick retry: PR #{open_pr.number} author "
                    f"'{open_pr.user.login}' is not our app bot "
                    f"'{self.github_webhook.app_bot_login}', skipping"
                )
                continue

            self.logger.debug(f"{self.log_prefix} Cherry-pick retry: PR #{open_pr.number} author matches our app bot")

            # Check if the PR body references the original PR
            pr_body = open_pr.body or ""
            if original_pr_url not in pr_body:
                self.logger.debug(
                    f"{self.log_prefix} Cherry-pick retry: PR #{open_pr.number} body does not "
                    f"contain original PR URL '{original_pr_url}', skipping"
                )
                continue

            self.logger.info(f"{self.log_prefix} Closing existing cherry-pick PR #{open_pr.number} for retry")
            await github_api_call(
                open_pr.edit,
                state="closed",
                logger=self.logger,
                log_prefix=self.log_prefix,
            )
            await github_api_call(
                open_pr.create_issue_comment,
                f"Closed by cherry-pick retry requested by @{reviewed_user} on {original_pr_url}",
                logger=self.logger,
                log_prefix=self.log_prefix,
            )
            closed_old_pr = True
            break

        if not closed_old_pr:
            self.logger.debug(f"{self.log_prefix} Cherry-pick retry: no existing cherry-pick PR found to close")

        # Re-run cherry-pick for the target branch
        self.logger.info(f"{self.log_prefix} Retrying cherry-pick to {target_branch}")
        await github_api_call(
            pull_request.create_issue_comment,
            f"Retrying cherry-pick to `{target_branch}` requested by @{reviewed_user}",
            logger=self.logger,
            log_prefix=self.log_prefix,
        )
        await self.runner_handler.cherry_pick(
            pull_request=pull_request,
            target_branch=target_branch,
            assign_to_pr_owner=self.github_webhook.cherry_pick_assign_to_pr_author,
        )

    async def process_retest_command(
        self, pull_request: PullRequest, command_args: str, reviewed_user: str, automerge: bool = False
    ) -> None:
        if not await self.owners_file_handler.is_user_valid_to_run_commands(
            pull_request=pull_request, reviewed_user=reviewed_user
        ):
            return

        _target_tests: list[str] = command_args.split()
        self.logger.debug(f"{self.log_prefix} Target tests for re-test: {_target_tests}")
        _not_supported_retests: list[str] = []
        _supported_retests: list[str] = []

        if not _target_tests:
            msg = "No test defined to retest"
            error_msg = f"{self.log_prefix} {msg}."
            self.logger.debug(error_msg)
            await github_api_call(
                pull_request.create_issue_comment, msg, logger=self.logger, log_prefix=self.log_prefix
            )
            return

        if "all" in command_args:
            if len(_target_tests) > 1:
                msg = "Invalid command. `all` cannot be used with other tests"
                error_msg = f"{self.log_prefix} {msg}."
                self.logger.debug(error_msg)
                await github_api_call(
                    pull_request.create_issue_comment, msg, logger=self.logger, log_prefix=self.log_prefix
                )
                return

            else:
                _supported_retests = self.github_webhook.current_pull_request_supported_retest
                self.logger.debug(f"{self.log_prefix} running all supported retests: {_supported_retests}")

        else:
            for _test in _target_tests:
                if _test in self.github_webhook.current_pull_request_supported_retest:
                    _supported_retests.append(_test)

                else:
                    _not_supported_retests.append(_test)
        self.logger.debug(f"{self.log_prefix} Supported retests are {_supported_retests}")
        self.logger.debug(f"{self.log_prefix} Not supported retests are {_not_supported_retests}")

        if _not_supported_retests:
            msg = f"No {' '.join(_not_supported_retests)} configured for this repository"
            error_msg = f"{self.log_prefix} {msg}."
            self.logger.debug(error_msg)
            await github_api_call(
                pull_request.create_issue_comment, msg, logger=self.logger, log_prefix=self.log_prefix
            )

        if _supported_retests:
            # Use runner_handler.run_retests() to avoid duplication
            await self.runner_handler.run_retests(
                supported_retests=_supported_retests,
                pull_request=pull_request,
            )

        if automerge:
            await self.labels_handler._add_label(pull_request=pull_request, label=AUTOMERGE_LABEL_STR)
