import asyncio
import threading
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest
from github.GithubException import GithubException

from webhook_server.libs.handlers.issue_comment_handler import IssueCommentHandler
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
    LGTM_STR,
    REACTIONS,
    SUCCESS_STR,
    TOX_STR,
    VERIFIED_LABEL_STR,
    WIP_STR,
)


async def _inline_to_thread(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run a to_thread target inline so PyGithub mocks never spawn worker threads."""
    return fn(*args, **kwargs)


class TestIssueCommentHandler:
    """Test suite for IssueCommentHandler class."""

    @pytest.fixture
    def mock_github_webhook(self, tmp_path: Path) -> Mock:
        mock_webhook = Mock()
        mock_webhook.hook_data = {
            "action": "created",
            "issue": {"number": 123},
            "comment": {"body": "/test", "id": 456},
            "sender": {"login": "test-user"},
        }
        mock_webhook.logger = Mock()
        mock_webhook.log_prefix = "[TEST]"
        mock_webhook.repository = Mock()
        mock_webhook.repository_full_name = "test-org/test-repo"
        mock_webhook.issue_url_for_welcome_msg = "welcome-message-url"
        mock_webhook.build_and_push_container = True
        mock_webhook.current_pull_request_supported_retest = [TOX_STR, "pre-commit"]
        mock_webhook.ctx = None
        mock_webhook.custom_check_runs = []
        mock_webhook.cherry_pick_assign_to_pr_author = True
        mock_webhook.allow_merge_command = True
        mock_webhook.merge_command_method = "squash"
        mock_webhook.can_be_merged_required_labels = []
        mock_webhook.last_commit = Mock(sha="head-sha-1")
        mock_webhook.github_app_id = "12345"
        mock_webhook.parent_committer = "pr-author"
        mock_webhook.config = Mock()
        mock_webhook.config.data_dir = str(tmp_path)
        mock_webhook.config.get_value = Mock(return_value=None)
        return mock_webhook

    @pytest.fixture
    def mock_owners_file_handler(self) -> Mock:
        mock_handler = Mock()
        mock_handler.all_pull_request_approvers = ["approver1", "approver2"]
        mock_handler.is_user_valid_to_run_commands = AsyncMock(return_value=True)
        mock_handler.is_user_repository_maintainer = AsyncMock(return_value=False)
        mock_handler.is_root_approver = AsyncMock(return_value=False)
        return mock_handler

    @pytest.fixture
    def issue_comment_handler(self, mock_github_webhook: Mock, mock_owners_file_handler: Mock) -> IssueCommentHandler:
        return IssueCommentHandler(mock_github_webhook, mock_owners_file_handler)

    @staticmethod
    def _server_check_run(run_id: int, conclusion: str | None, *, status: str = "completed") -> Mock:
        check_run = Mock()
        check_run.name = CAN_BE_MERGED_STR
        check_run.status = status
        check_run.conclusion = conclusion
        check_run.id = run_id
        check_run.app = Mock(id=12345)
        return check_run

    @staticmethod
    def _passthrough_api_call() -> AsyncMock:
        def _run(func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
            call_kwargs = {k: v for k, v in kwargs.items() if k not in ("logger", "log_prefix")}
            return func(*args, **call_kwargs)

        return AsyncMock(side_effect=_run)

    # --- Webhook parsing, parallelism, and /merge ordering ---

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("action", "body", "expected_calls"),
        [
            ("edited", "/retest tox", 0),
            ("deleted", "/retest tox", 0),
            ("created", "welcome-message-url", 0),
            ("created", "Just a regular comment", 0),
            ("created", "/retest tox", 1),
            ("created", "/retest tox\n/assign reviewer", 2),
        ],
    )
    async def test_process_comment_webhook_data_routing(
        self, issue_comment_handler: IssueCommentHandler, action: str, body: str, expected_calls: int
    ) -> None:
        issue_comment_handler.hook_data["action"] = action
        issue_comment_handler.hook_data["comment"]["body"] = body
        with patch.object(issue_comment_handler, "user_commands", new_callable=AsyncMock) as mock_user_commands:
            await issue_comment_handler.process_comment_webhook_data(Mock())
            assert mock_user_commands.await_count == expected_calls

    @pytest.mark.asyncio
    async def test_process_comment_webhook_data_parallel_execution(
        self, issue_comment_handler: IssueCommentHandler
    ) -> None:
        """Multiple commands start concurrently and one failure does not cancel sibling commands."""
        issue_comment_handler.hook_data["comment"]["body"] = "/verified\n/approved\n/hold"
        started: list[str] = []
        completed: list[str] = []
        all_started = asyncio.Event()

        async def _mock_cmd(
            pull_request: Mock,  # noqa: ARG001
            command: str,
            reviewed_user: str,  # noqa: ARG001
            issue_comment_id: int,  # noqa: ARG001
            is_draft: bool,  # noqa: ARG001
        ) -> None:
            started.append(command)
            if len(started) == 3:
                all_started.set()
            await asyncio.wait_for(all_started.wait(), timeout=1.0)
            if command == "approved":
                raise ValueError("Simulated error in approved")
            completed.append(command)

        with patch.object(issue_comment_handler, "user_commands", side_effect=_mock_cmd):
            with pytest.raises(RuntimeError, match="Command /approved failed"):
                await issue_comment_handler.process_comment_webhook_data(Mock())

        assert set(started) == {"verified", "approved", "hold"}
        assert set(completed) == {"verified", "hold"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("body", "expected_order"),
        [
            ("/rebase\n/merge", ["rebase", "merge"]),
            ("/merge\n/merge cancel", ["merge", "merge cancel"]),
        ],
    )
    async def test_process_comment_webhook_data_merge_ordering(
        self, issue_comment_handler: IssueCommentHandler, body: str, expected_order: list[str]
    ) -> None:
        """/merge waits for non-merge commands to settle and runs repeated /merge lines sequentially."""
        issue_comment_handler.hook_data["comment"]["body"] = body
        execution_order: list[str] = []

        async def _mock_cmd(
            pull_request: Mock,  # noqa: ARG001
            command: str,
            reviewed_user: str,  # noqa: ARG001
            issue_comment_id: int,  # noqa: ARG001
            is_draft: bool,  # noqa: ARG001
        ) -> None:
            if command == "rebase":
                await asyncio.sleep(0)
            execution_order.append(command)

        with patch.object(issue_comment_handler, "user_commands", side_effect=_mock_cmd):
            await issue_comment_handler.process_comment_webhook_data(Mock())

        assert execution_order == expected_order

    # --- Command dispatch & validation ---

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("command", "expect_comment", "expect_reaction", "comment_substr"),
        [
            ("unsupported", False, False, ""),
            (COMMAND_RETEST_STR, True, False, ""),
            (COMMAND_ASSIGN_REVIEWER_STR, True, False, ""),
            (COMMAND_CHERRY_PICK_RETRY_STR, True, False, "requires an argument"),
        ],
    )
    async def test_user_commands_unsupported_and_missing_args(
        self,
        issue_comment_handler: IssueCommentHandler,
        command: str,
        expect_comment: bool,
        expect_reaction: bool,
        comment_substr: str,
    ) -> None:
        mock_pr = Mock()
        with (
            patch("asyncio.to_thread", side_effect=_inline_to_thread),
            patch.object(issue_comment_handler, "create_comment_reaction", new_callable=AsyncMock) as mock_reaction,
        ):
            await issue_comment_handler.user_commands(
                pull_request=mock_pr, command=command, reviewed_user="test-user", issue_comment_id=123, is_draft=False
            )
            assert mock_pr.create_issue_comment.called is expect_comment
            if comment_substr:
                assert comment_substr in str(mock_pr.create_issue_comment.call_args)
            assert mock_reaction.await_count == (1 if expect_reaction else 0)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("command", "owner", "target_method", "expected_kwargs"),
        [
            (
                f"{COMMAND_ASSIGN_REVIEWER_STR} reviewer1",
                None,
                "_add_reviewer_by_user_comment",
                {"reviewer": "reviewer1"},
            ),
            (COMMAND_ASSIGN_REVIEWERS_STR, "owners_file_handler", "assign_reviewers", {}),
            (COMMAND_CHECK_CAN_MERGE_STR, "pull_request_handler", "check_if_can_be_merged", {}),
            (
                f"{COMMAND_CHERRY_PICK_STR} branch1 branch2",
                None,
                "process_cherry_pick_command",
                {"command_args": "branch1 branch2", "reviewed_user": "test-user"},
            ),
            (
                f"{COMMAND_CHERRY_PICK_RETRY_STR} release-1.0",
                None,
                "process_cherry_pick_retry_command",
                {"command_args": "release-1.0", "reviewed_user": "test-user"},
            ),
            (
                f"{COMMAND_RETEST_STR} tox",
                None,
                "process_retest_command",
                {"command_args": "tox", "reviewed_user": "test-user"},
            ),
            (COMMAND_REBASE_STR, "runner_handler", "rebase_pr", {"reviewed_user": "test-user"}),
            (COMMAND_REPROCESS_STR, "pull_request_handler", "process_command_reprocess", {}),
            (COMMAND_REGENERATE_WELCOME_STR, "pull_request_handler", "regenerate_welcome_message", {}),
            (
                f"{BUILD_AND_PUSH_CONTAINER_STR} args",
                "runner_handler",
                "run_build_container",
                {"push": True, "set_check": False, "command_args": "args", "reviewed_user": "test-user"},
            ),
            (
                COMMAND_MERGE_STR,
                None,
                "process_merge_command",
                {"reviewed_user": "test-user", "is_draft": False, "command_args": ""},
            ),
            (
                f"{COMMAND_MERGE_STR} cancel",
                None,
                "process_merge_command",
                {"reviewed_user": "test-user", "is_draft": False, "command_args": "cancel"},
            ),
        ],
    )
    async def test_user_commands_dispatch(
        self,
        issue_comment_handler: IssueCommentHandler,
        command: str,
        owner: str | None,
        target_method: str,
        expected_kwargs: dict[str, Any],
    ) -> None:
        mock_pr = Mock()
        target_obj = issue_comment_handler if owner is None else getattr(issue_comment_handler, owner)
        with (
            patch.object(issue_comment_handler, "create_comment_reaction", new_callable=AsyncMock) as mock_reaction,
            patch.object(target_obj, target_method, new_callable=AsyncMock) as mock_target,
        ):
            await issue_comment_handler.user_commands(
                pull_request=mock_pr, command=command, reviewed_user="test-user", issue_comment_id=456, is_draft=False
            )
            mock_target.assert_awaited_once_with(pull_request=mock_pr, **expected_kwargs)
            mock_reaction.assert_awaited_once_with(pull_request=mock_pr, issue_comment_id=456, reaction=REACTIONS.ok)

    @pytest.mark.asyncio
    async def test_user_commands_build_container_disabled_and_custom_label(
        self, issue_comment_handler: IssueCommentHandler
    ) -> None:
        mock_pr = Mock()
        with (
            patch("asyncio.to_thread", side_effect=_inline_to_thread),
            patch.object(issue_comment_handler.github_webhook, "build_and_push_container", False),
            patch.object(issue_comment_handler, "create_comment_reaction", new_callable=AsyncMock) as mock_reaction,
        ):
            await issue_comment_handler.user_commands(
                pull_request=mock_pr,
                command=BUILD_AND_PUSH_CONTAINER_STR,
                reviewed_user="test-user",
                issue_comment_id=123,
                is_draft=False,
            )
            mock_pr.create_issue_comment.assert_called_once()
            mock_reaction.assert_awaited_once()

        with (
            patch("webhook_server.libs.handlers.issue_comment_handler.USER_LABELS_DICT", {"bug": "Bug label"}),
            patch.object(issue_comment_handler, "create_comment_reaction", new_callable=AsyncMock) as mock_reaction,
            patch.object(
                issue_comment_handler.labels_handler, "label_by_user_comment", new_callable=AsyncMock
            ) as mock_label,
        ):
            await issue_comment_handler.user_commands(
                pull_request=mock_pr, command="bug", reviewed_user="test-user", issue_comment_id=123, is_draft=False
            )
            mock_label.assert_awaited_once_with(
                pull_request=mock_pr, user_requested_label="bug", remove=False, reviewed_user="test-user"
            )
            mock_reaction.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("command", "initial_title", "expect_add", "expected_edited_title"),
        [
            (WIP_STR, "Test PR", True, "WIP: Test PR"),
            (WIP_STR, "WIP: Test PR", True, None),
            (f"{WIP_STR} cancel", "WIP: Test PR", False, "Test PR"),
            (f"{WIP_STR} cancel", "WIP:Test PR", False, "Test PR"),
            (f"{WIP_STR} cancel", "Test PR", False, None),
        ],
    )
    async def test_user_commands_wip(
        self,
        issue_comment_handler: IssueCommentHandler,
        command: str,
        initial_title: str,
        expect_add: bool,
        expected_edited_title: str | None,
    ) -> None:
        mock_pr = Mock(title=initial_title)
        with (
            patch("asyncio.to_thread", side_effect=_inline_to_thread),
            patch.object(issue_comment_handler, "create_comment_reaction", new_callable=AsyncMock) as mock_reaction,
            patch.object(
                issue_comment_handler.labels_handler, "_add_label", new_callable=AsyncMock, return_value=True
            ) as mock_add,
            patch.object(
                issue_comment_handler.labels_handler, "_remove_label", new_callable=AsyncMock, return_value=True
            ) as mock_remove,
        ):
            await issue_comment_handler.user_commands(
                pull_request=mock_pr, command=command, reviewed_user="test-user", issue_comment_id=123, is_draft=False
            )
            if expect_add:
                mock_add.assert_awaited_once_with(pull_request=mock_pr, label=WIP_STR)
            else:
                mock_remove.assert_awaited_once_with(pull_request=mock_pr, label=WIP_STR)
            if expected_edited_title is None:
                mock_pr.edit.assert_not_called()
            else:
                assert mock_pr.edit.call_args.kwargs["title"].strip() == expected_edited_title
            mock_reaction.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("cancel", [False, True])
    async def test_user_commands_verified(self, issue_comment_handler: IssueCommentHandler, cancel: bool) -> None:
        mock_pr = Mock()
        cmd = f"{VERIFIED_LABEL_STR} cancel" if cancel else VERIFIED_LABEL_STR
        with (
            patch.object(issue_comment_handler, "create_comment_reaction", new_callable=AsyncMock) as mock_reaction,
            patch.object(issue_comment_handler.labels_handler, "_add_label", new_callable=AsyncMock) as mock_add,
            patch.object(issue_comment_handler.labels_handler, "_remove_label", new_callable=AsyncMock) as mock_remove,
            patch.object(
                issue_comment_handler.check_run_handler, "set_check_success", new_callable=AsyncMock
            ) as mock_success,
            patch.object(
                issue_comment_handler.check_run_handler, "set_check_queued", new_callable=AsyncMock
            ) as mock_queued,
        ):
            await issue_comment_handler.user_commands(
                pull_request=mock_pr, command=cmd, reviewed_user="test-user", issue_comment_id=123, is_draft=False
            )
            if cancel:
                mock_remove.assert_awaited_once_with(pull_request=mock_pr, label=VERIFIED_LABEL_STR)
                mock_queued.assert_awaited_once_with(name=VERIFIED_LABEL_STR)
            else:
                mock_add.assert_awaited_once_with(pull_request=mock_pr, label=VERIFIED_LABEL_STR)
                mock_success.assert_awaited_once_with(name=VERIFIED_LABEL_STR)
            mock_reaction.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("command", "user", "maintainers", "is_effective", "approvers", "expected_op"),
        [
            (AUTOMERGE_LABEL_STR, "maintainer1", ["maintainer1"], False, ["approver1"], "add"),
            (f"{AUTOMERGE_LABEL_STR} cancel", "maintainer1", ["maintainer1"], False, ["approver1"], "remove"),
            (AUTOMERGE_LABEL_STR, "org-admin", [], True, ["approver1"], "add_effective"),
            (AUTOMERGE_LABEL_STR, "approver1", [], False, ["approver1"], "add"),
            (f"{AUTOMERGE_LABEL_STR} cancel", "random-commenter", ["maintainer1"], False, ["approver1"], "reject"),
        ],
    )
    async def test_user_commands_automerge(
        self,
        issue_comment_handler: IssueCommentHandler,
        command: str,
        user: str,
        maintainers: list[str],
        is_effective: bool,
        approvers: list[str],
        expected_op: str,
    ) -> None:
        mock_pr = Mock()
        issue_comment_handler.owners_file_handler.get_all_repository_maintainers = AsyncMock(return_value=maintainers)
        issue_comment_handler.owners_file_handler.is_user_repository_maintainer = AsyncMock(return_value=is_effective)
        issue_comment_handler.owners_file_handler.all_repository_approvers = approvers

        with (
            patch(
                "webhook_server.libs.handlers.issue_comment_handler.github_api_call", new_callable=AsyncMock
            ) as mock_api,
            patch.object(issue_comment_handler, "create_comment_reaction", new_callable=AsyncMock) as mock_reaction,
            patch.object(issue_comment_handler.labels_handler, "_add_label", new_callable=AsyncMock) as mock_add,
            patch.object(issue_comment_handler.labels_handler, "_remove_label", new_callable=AsyncMock) as mock_remove,
        ):
            await issue_comment_handler.user_commands(
                pull_request=mock_pr, command=command, reviewed_user=user, issue_comment_id=123, is_draft=False
            )
            if expected_op == "reject":
                mock_add.assert_not_awaited()
                mock_remove.assert_not_awaited()
                mock_reaction.assert_not_awaited()
                assert mock_api.call_args.kwargs["body"] == (
                    "Only maintainers or approvers can set pull request to auto-merge"
                )
            elif expected_op == "remove":
                mock_remove.assert_awaited_once_with(pull_request=mock_pr, label=AUTOMERGE_LABEL_STR)
                mock_add.assert_not_awaited()
                mock_reaction.assert_awaited_once()
            else:
                mock_add.assert_awaited_once_with(pull_request=mock_pr, label=AUTOMERGE_LABEL_STR)
                mock_remove.assert_not_awaited()
                mock_reaction.assert_awaited_once()
                if expected_op == "add_effective":
                    issue_comment_handler.owners_file_handler.get_all_repository_maintainers.assert_not_awaited()
                    issue_comment_handler.owners_file_handler.is_user_repository_maintainer.assert_awaited_once_with(
                        user
                    )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("args", "author", "is_root", "is_maintainer", "expected_body", "expect_perm_check"),
        [
            (
                "@bob please",
                "random",
                True,
                True,
                f"`{COMMAND_ADD_ALLOWED_USER_STR}` takes exactly one argument: `@<github-login>`",
                False,
            ),
            (
                "bob",
                "random",
                True,
                True,
                f"`{COMMAND_ADD_ALLOWED_USER_STR}` takes exactly one argument: `@<github-login>`",
                False,
            ),
            (
                "@bob.extra!",
                "random",
                True,
                True,
                f"`{COMMAND_ADD_ALLOWED_USER_STR}` takes exactly one argument: `@<github-login>`",
                False,
            ),
            (
                "@newuser",
                "random-commenter",
                False,
                False,
                "Only effective maintainers or root OWNERS approvers can allow a user to run commands",
                True,
            ),
            ("  @bob ", "root-approver", True, False, "@bob is now allowed to run commands", True),
            ("@newuser", "org-admin", False, True, "@newuser is now allowed to run commands", True),
        ],
    )
    async def test_user_commands_add_allowed_user(
        self,
        issue_comment_handler: IssueCommentHandler,
        args: str,
        author: str,
        is_root: bool,
        is_maintainer: bool,
        expected_body: str,
        expect_perm_check: bool,
    ) -> None:
        mock_pr = Mock()
        issue_comment_handler.owners_file_handler.is_root_approver = AsyncMock(return_value=is_root)
        issue_comment_handler.owners_file_handler.is_user_repository_maintainer = AsyncMock(return_value=is_maintainer)

        with (
            patch(
                "webhook_server.libs.handlers.issue_comment_handler.github_api_call", new_callable=AsyncMock
            ) as mock_api,
            patch.object(issue_comment_handler, "create_comment_reaction", new_callable=AsyncMock) as mock_reaction,
        ):
            await issue_comment_handler.user_commands(
                pull_request=mock_pr,
                command=f"{COMMAND_ADD_ALLOWED_USER_STR} {args}",
                reviewed_user=author,
                issue_comment_id=123,
                is_draft=False,
            )
            bodies = [c.kwargs["body"] for c in mock_api.call_args_list if "body" in c.kwargs]
            assert bodies == [expected_body]
            mock_reaction.assert_awaited_once()
            if not expect_perm_check:
                issue_comment_handler.owners_file_handler.is_root_approver.assert_not_awaited()
                issue_comment_handler.owners_file_handler.is_user_repository_maintainer.assert_not_awaited()
            else:
                issue_comment_handler.owners_file_handler.is_root_approver.assert_awaited_once_with(author)
                if is_root:
                    issue_comment_handler.owners_file_handler.is_user_repository_maintainer.assert_not_awaited()
                else:
                    issue_comment_handler.owners_file_handler.is_user_repository_maintainer.assert_awaited_once_with(
                        author
                    )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("command", "owner", "target_method"),
        [
            (COMMAND_REPROCESS_STR, "pull_request_handler", "process_command_reprocess"),
            (f"{COMMAND_CHERRY_PICK_STR} branch1", None, "process_cherry_pick_command"),
            (f"{COMMAND_CHERRY_PICK_RETRY_STR} branch1", None, "process_cherry_pick_retry_command"),
            (f"{COMMAND_ASSIGN_REVIEWER_STR} @someuser", None, "_add_reviewer_by_user_comment"),
            (COMMAND_ASSIGN_REVIEWERS_STR, "owners_file_handler", "assign_reviewers"),
            (COMMAND_CHECK_CAN_MERGE_STR, "pull_request_handler", "check_if_can_be_merged"),
            (COMMAND_REBASE_STR, "runner_handler", "rebase_pr"),
            (COMMAND_MERGE_STR, None, "process_merge_command"),
            (COMMAND_TEST_ORACLE_STR, "module", "call_test_oracle"),
        ],
    )
    async def test_user_commands_unauthorized_user_blocked(
        self, issue_comment_handler: IssueCommentHandler, command: str, owner: str | None, target_method: str
    ) -> None:
        mock_pr = Mock()
        issue_comment_handler.owners_file_handler.is_user_valid_to_run_commands = AsyncMock(return_value=False)

        with ExitStack() as stack:
            mock_reaction = stack.enter_context(
                patch.object(issue_comment_handler, "create_comment_reaction", new_callable=AsyncMock)
            )
            if owner == "module":
                mock_target = stack.enter_context(
                    patch(f"webhook_server.libs.handlers.issue_comment_handler.{target_method}", new_callable=AsyncMock)
                )
            else:
                target_obj = issue_comment_handler if owner is None else getattr(issue_comment_handler, owner)
                mock_target = stack.enter_context(patch.object(target_obj, target_method, new_callable=AsyncMock))

            await issue_comment_handler.user_commands(
                pull_request=mock_pr,
                command=command,
                reviewed_user="unauthorized-user",
                issue_comment_id=123,
                is_draft=False,
            )
            issue_comment_handler.owners_file_handler.is_user_valid_to_run_commands.assert_awaited_once_with(
                pull_request=mock_pr, reviewed_user="unauthorized-user"
            )
            mock_target.assert_not_called()
            mock_reaction.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("command", "parent", "user", "expect_allowed"),
        [
            (HOLD_LABEL_STR, "pr-author", "approver1", True),
            (f"{HOLD_LABEL_STR} cancel", "pr-author", "approver1", True),
            (HOLD_LABEL_STR, "pr-author", "pr-author", True),
            (f"{HOLD_LABEL_STR} cancel", "pr-author", "pr-author", True),
            (HOLD_LABEL_STR, "Pr-Author", "@pr-author", True),
            (HOLD_LABEL_STR, "pr-author", "random-commenter", False),
            (VERIFIED_LABEL_STR, "pr-author", "pr-author", True),
            (VERIFIED_LABEL_STR, "Pr-Author", "@pr-author", True),
            (VERIFIED_LABEL_STR, "pr-author", "random-commenter", False),
            (WIP_STR, "pr-author", "pr-author", True),
            (WIP_STR, "pr-author", "random-commenter", False),
        ],
    )
    async def test_pr_author_bypass_and_unrelated_block(
        self, issue_comment_handler: IssueCommentHandler, command: str, parent: str, user: str, expect_allowed: bool
    ) -> None:
        mock_pr = Mock(title="Test PR")
        issue_comment_handler.github_webhook.parent_committer = parent
        issue_comment_handler.owners_file_handler.is_user_valid_to_run_commands = AsyncMock(return_value=False)

        with (
            patch("asyncio.to_thread", side_effect=_inline_to_thread),
            patch(
                "webhook_server.libs.handlers.issue_comment_handler.github_api_call", new=self._passthrough_api_call()
            ) as mock_api,
            patch.object(
                issue_comment_handler.labels_handler, "_add_label", new_callable=AsyncMock, return_value=True
            ) as mock_add,
            patch.object(issue_comment_handler.labels_handler, "_remove_label", new_callable=AsyncMock) as mock_remove,
            patch.object(
                issue_comment_handler.check_run_handler, "set_check_success", new_callable=AsyncMock
            ) as mock_success,
            patch.object(issue_comment_handler, "create_comment_reaction", new_callable=AsyncMock) as mock_reaction,
        ):
            await issue_comment_handler.user_commands(
                pull_request=mock_pr, command=command, reviewed_user=user, issue_comment_id=123, is_draft=False
            )
            mock_reaction.assert_awaited_once()
            is_cancel = command.endswith(" cancel")
            base_cmd = command.split()[0]
            if expect_allowed:
                if is_cancel:
                    mock_remove.assert_awaited_once_with(pull_request=mock_pr, label=base_cmd)
                else:
                    mock_add.assert_awaited_once_with(pull_request=mock_pr, label=base_cmd)
                    if base_cmd == VERIFIED_LABEL_STR:
                        mock_success.assert_awaited_once_with(name=VERIFIED_LABEL_STR)
            else:
                mock_add.assert_not_awaited()
                mock_remove.assert_not_awaited()
                if base_cmd == HOLD_LABEL_STR:
                    deny_calls = [
                        c for c in mock_api.await_args_list if c.args and c.args[0] is mock_pr.create_issue_comment
                    ]
                    assert deny_calls and "cannot manage hold" in deny_calls[0].args[1]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("draft_config", "command", "is_draft", "expect_executed", "expect_block_comment"),
        [
            (["wip", "hold"], COMMAND_CHECK_CAN_MERGE_STR, True, False, True),
            (None, COMMAND_CHECK_CAN_MERGE_STR, True, False, False),
            (None, COMMAND_MERGE_STR, True, False, False),
            (["wip"], WIP_STR, True, True, False),
            ([], COMMAND_CHECK_CAN_MERGE_STR, True, True, False),
            (["wip"], COMMAND_CHECK_CAN_MERGE_STR, False, True, False),
        ],
    )
    async def test_user_commands_draft_pr_filtering(
        self,
        issue_comment_handler: IssueCommentHandler,
        draft_config: list[str] | None,
        command: str,
        is_draft: bool,
        expect_executed: bool,
        expect_block_comment: bool,
    ) -> None:
        mock_pr = Mock(title="Test PR", draft=is_draft)
        issue_comment_handler.github_webhook.config.get_value = Mock(return_value=draft_config)

        with (
            patch("asyncio.to_thread", side_effect=_inline_to_thread),
            patch.object(
                issue_comment_handler.labels_handler, "_add_label", new_callable=AsyncMock, return_value=True
            ) as mock_add,
            patch.object(
                issue_comment_handler.pull_request_handler, "check_if_can_be_merged", new_callable=AsyncMock
            ) as mock_check,
            patch.object(issue_comment_handler, "process_merge_command", new_callable=AsyncMock) as mock_merge,
            patch.object(issue_comment_handler, "create_comment_reaction", new_callable=AsyncMock) as mock_reaction,
        ):
            await issue_comment_handler.user_commands(
                pull_request=mock_pr,
                command=command,
                reviewed_user="test-user",
                issue_comment_id=123,
                is_draft=is_draft,
            )
            assert mock_reaction.await_count == (1 if expect_executed else 0)
            assert mock_pr.create_issue_comment.called is expect_block_comment
            if expect_block_comment:
                comment_body = mock_pr.create_issue_comment.call_args[0][0]
                assert f"Command `/{command}` is not allowed on draft PRs" in comment_body
                for allowed_cmd in draft_config or []:
                    assert allowed_cmd in comment_body
            if not expect_executed:
                mock_add.assert_not_awaited()
                mock_check.assert_not_awaited()
                mock_merge.assert_not_awaited()
            elif command == WIP_STR:
                mock_add.assert_awaited_once_with(pull_request=mock_pr, label=WIP_STR)
            else:
                mock_check.assert_awaited_once_with(pull_request=mock_pr)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("command", "expected_trigger"),
        [
            (COMMAND_TEST_ORACLE_STR, None),
            (APPROVE_STR, "approved"),
            (f"{APPROVE_STR} cancel", "SKIP"),
        ],
    )
    async def test_test_oracle_command_and_approve_triggers(
        self, issue_comment_handler: IssueCommentHandler, command: str, expected_trigger: str | None
    ) -> None:
        mock_pr = Mock(draft=False)
        with (
            patch("asyncio.to_thread", side_effect=_inline_to_thread),
            patch.object(issue_comment_handler, "create_comment_reaction", new_callable=AsyncMock) as mock_reaction,
            patch.object(issue_comment_handler.labels_handler, "label_by_user_comment", new_callable=AsyncMock),
            patch(
                "webhook_server.libs.handlers.issue_comment_handler.call_test_oracle", new_callable=AsyncMock
            ) as mock_oracle,
            patch("asyncio.create_task") as mock_create_task,
        ):
            await issue_comment_handler.user_commands(
                pull_request=mock_pr, command=command, reviewed_user="test-user", issue_comment_id=456, is_draft=False
            )
            mock_reaction.assert_awaited_once()
            if expected_trigger == "SKIP":
                mock_oracle.assert_not_called()
                mock_create_task.assert_not_called()
            else:
                expected_kw: dict[str, Any] = {
                    "github_webhook": issue_comment_handler.github_webhook,
                    "pull_request": mock_pr,
                }
                if expected_trigger is not None:
                    expected_kw["trigger"] = expected_trigger
                mock_oracle.assert_called_once_with(**expected_kw)
                mock_create_task.assert_called_once()
                coro = mock_create_task.call_args.args[0]
                assert asyncio.iscoroutine(coro)
                coro.close()

    # --- /merge command: prechecks, authority, method, errors, provenance, live re-eval & locks ---

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("allow_merge", "is_draft", "command_args", "expected_substr"),
        [
            (False, False, "", "not enabled"),
            (False, True, "", "not enabled"),
            (True, False, "cancel", "takes no arguments"),
            (True, True, "", "draft"),
        ],
    )
    async def test_process_merge_command_prechecks_rejected(
        self,
        issue_comment_handler: IssueCommentHandler,
        allow_merge: bool,
        is_draft: bool,
        command_args: str,
        expected_substr: str,
    ) -> None:
        mock_pr = Mock()
        issue_comment_handler.github_webhook.allow_merge_command = allow_merge
        issue_comment_handler.owners_file_handler.get_local_approvers_by_dir = AsyncMock(
            return_value={"dir1": ["approver1"]}
        )
        issue_comment_handler.owners_file_handler.get_root_approvers_required_for_pr = AsyncMock(return_value=False)

        with patch(
            "webhook_server.libs.handlers.issue_comment_handler.github_api_call", new_callable=AsyncMock
        ) as mock_api:
            await issue_comment_handler.process_merge_command(
                pull_request=mock_pr, reviewed_user="approver1", is_draft=is_draft, command_args=command_args
            )
            assert len(mock_api.call_args_list) == 1
            assert mock_api.call_args.args[0] is mock_pr.create_issue_comment
            assert expected_substr in mock_api.call_args.kwargs["body"].lower()
            issue_comment_handler.owners_file_handler.get_local_approvers_by_dir.assert_not_awaited()
            issue_comment_handler.owners_file_handler.get_root_approvers_required_for_pr.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "user",
            "is_maintainer",
            "is_root",
            "root_required",
            "local_approvers",
            "merge_method",
            "expect_merge",
            "expect_per_dir_lookup",
            "reject_substr",
            "reject_excluded",
        ),
        [
            ("approver1", False, False, False, {"dir1": ["approver1"]}, "squash", True, True, "", ""),
            ("approver1", False, False, False, {"dir1": ["approver1"]}, "rebase", True, True, "", ""),
            (
                "sig-owner",
                False,
                False,
                False,
                {"dir1": ["sig-owner"], "dir2": ["sig-owner"]},
                "squash",
                True,
                True,
                "",
                "",
            ),
            (
                "approver1",
                False,
                False,
                False,
                {"xx": ["approver1", "other"], "xx/yy": ["approver1"]},
                "squash",
                True,
                True,
                "",
                "",
            ),
            ("org-admin", True, False, False, {"dir1": ["other"], "dir2": ["other"]}, "squash", True, False, "", ""),
            ("root-approver", False, True, False, {"dir1": ["other"]}, "squash", True, False, "", ""),
            (
                "org-admin",
                True,
                False,
                True,
                {"dir1": ["org-admin"]},
                "squash",
                False,
                False,
                "`root-approvers: false`",
                "",
            ),
            (
                "approver1",
                False,
                False,
                True,
                {"dir1": ["approver1"]},
                "squash",
                False,
                False,
                "`root-approvers: false`",
                "",
            ),
            ("random-commenter", False, False, False, {"dir1": ["approver1"]}, "squash", False, True, "dir1", ""),
            (
                "approver1",
                False,
                False,
                False,
                {"dir1": ["approver1"], "dir2": ["other"]},
                "squash",
                False,
                True,
                "not an approver of: dir2",
                "dir1",
            ),
            (
                "approver1",
                False,
                False,
                False,
                {"xx": ["other"], "xx/yy": ["approver1"]},
                "squash",
                False,
                True,
                "xx",
                "xx/yy",
            ),
            ("approver1", False, False, False, {"xx": [], "xx/yy": ["approver1"]}, "squash", False, True, "xx", ""),
        ],
    )
    async def test_process_merge_command_authority_and_method(
        self,
        issue_comment_handler: IssueCommentHandler,
        user: str,
        is_maintainer: bool,
        is_root: bool,
        root_required: bool,
        local_approvers: dict[str, list[str]],
        merge_method: str,
        expect_merge: bool,
        expect_per_dir_lookup: bool,
        reject_substr: str,
        reject_excluded: str,
    ) -> None:
        mock_pr = Mock()
        mock_pr.head.sha = "head-sha-1"
        issue_comment_handler.github_webhook.merge_command_method = merge_method
        issue_comment_handler.owners_file_handler.is_user_repository_maintainer = AsyncMock(return_value=is_maintainer)
        issue_comment_handler.owners_file_handler.is_root_approver = AsyncMock(return_value=is_root)
        issue_comment_handler.owners_file_handler.get_root_approvers_required_for_pr = AsyncMock(
            return_value=root_required
        )
        issue_comment_handler.owners_file_handler.get_local_approvers_by_dir = AsyncMock(return_value=local_approvers)

        with (
            patch(
                "webhook_server.libs.handlers.issue_comment_handler.github_api_call", new_callable=AsyncMock
            ) as mock_api,
            patch.object(
                issue_comment_handler.pull_request_handler, "check_if_can_be_merged", new_callable=AsyncMock
            ) as mock_recheck,
        ):
            if expect_merge:
                mock_api.side_effect = [None, "head-sha-1", "head-sha-1", SUCCESS_STR, Mock(merged=True), True]

            await issue_comment_handler.process_merge_command(pull_request=mock_pr, reviewed_user=user, is_draft=False)

            assert issue_comment_handler.owners_file_handler.get_local_approvers_by_dir.await_count == (
                1 if expect_per_dir_lookup else 0
            )
            merge_calls = [c for c in mock_api.call_args_list if c.args and c.args[0] is mock_pr.merge]
            comment_calls = [c for c in mock_api.call_args_list if c.args and c.args[0] is mock_pr.create_issue_comment]

            if expect_merge:
                mock_recheck.assert_not_awaited()
                assert len(merge_calls) == 1
                assert merge_calls[0].kwargs.get("merge_method") == merge_method
                assert merge_calls[0].kwargs.get("sha") == "head-sha-1"
                assert not comment_calls
                if is_maintainer:
                    issue_comment_handler.owners_file_handler.is_root_approver.assert_not_awaited()
            else:
                assert not merge_calls
                assert len(comment_calls) == 1
                body = comment_calls[0].kwargs.get("body", "")
                assert reject_substr in body
                if reject_excluded:
                    assert reject_excluded not in body

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("required_labels", "api_side_effect", "expected_substr"),
        [
            ([], [None, "new-head-sha", "head-sha-1", None], "New commits were pushed"),
            (["ready-to-merge"], [None, "head-sha-1", "head-sha-1", ["other-label"], None], "ready-to-merge"),
        ],
    )
    async def test_process_merge_command_pre_merge_guards(
        self,
        issue_comment_handler: IssueCommentHandler,
        required_labels: list[str],
        api_side_effect: list[Any],
        expected_substr: str,
    ) -> None:
        mock_pr = Mock()
        issue_comment_handler.github_webhook.can_be_merged_required_labels = required_labels
        issue_comment_handler.owners_file_handler.get_local_approvers_by_dir = AsyncMock(
            return_value={"dir1": ["approver1"]}
        )
        issue_comment_handler.owners_file_handler.get_root_approvers_required_for_pr = AsyncMock(return_value=False)

        with patch(
            "webhook_server.libs.handlers.issue_comment_handler.github_api_call", new_callable=AsyncMock
        ) as mock_api:
            mock_api.side_effect = api_side_effect
            await issue_comment_handler.process_merge_command(
                pull_request=mock_pr, reviewed_user="approver1", is_draft=False
            )
            assert not [c for c in mock_api.call_args_list if c.args and c.args[0] is mock_pr.merge]
            comment_calls = [c for c in mock_api.call_args_list if c.args and c.args[0] is mock_pr.create_issue_comment]
            assert len(comment_calls) == 1
            assert expected_substr in comment_calls[0].kwargs.get("body", "")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("merge_method", "merge_outcome", "already_merged", "expected_substr", "excluded_substr"),
        [
            ("squash", GithubException(409, {"message": "head moved"}, {}), False, "Re-run `/check-can-merge`", ""),
            (
                "squash",
                GithubException(405, {"message": "The base repository policy has disabled squash commits"}, {}),
                False,
                "squash merges are disabled",
                "Re-run `/check-can-merge`",
            ),
            (
                "merge",
                GithubException(405, {"message": "The base repository policy has disabled merge merges"}, {}),
                False,
                "merge merges are disabled",
                "Re-run `/check-can-merge`",
            ),
            (
                "rebase",
                GithubException(405, {"message": "The base repository policy has disabled rebase merges"}, {}),
                False,
                "rebase merges are disabled",
                "Re-run `/check-can-merge`",
            ),
            (
                "rebase",
                GithubException(405, {"message": "The base repository policy has disabled merge commits"}, {}),
                False,
                "branch protection",
                "rebase merges are disabled",
            ),
            (
                "squash",
                GithubException(405, {"message": "At least 1 approving review is required"}, {}),
                False,
                "branch protection",
                "Re-run `/check-can-merge`",
            ),
            ("squash", GithubException(403, {"message": "forbidden"}, {}), False, "check server logs", "forbidden"),
            ("squash", GithubException(405, {"message": "Pull Request is not mergeable"}, {}), True, "", ""),
            ("squash", Mock(merged=False), False, "not completed", ""),
        ],
    )
    async def test_process_merge_command_merge_api_outcomes(
        self,
        issue_comment_handler: IssueCommentHandler,
        merge_method: str,
        merge_outcome: Any,
        already_merged: bool,
        expected_substr: str,
        excluded_substr: str,
    ) -> None:
        mock_pr = Mock()
        mock_pr.head.sha = "head-sha-1"
        issue_comment_handler.github_webhook.merge_command_method = merge_method
        issue_comment_handler.owners_file_handler.get_local_approvers_by_dir = AsyncMock(
            return_value={"dir1": ["approver1"]}
        )
        issue_comment_handler.owners_file_handler.get_root_approvers_required_for_pr = AsyncMock(return_value=False)

        with patch(
            "webhook_server.libs.handlers.issue_comment_handler.github_api_call", new_callable=AsyncMock
        ) as mock_api:
            if isinstance(merge_outcome, Exception):
                side_effect: list[Any] = [
                    None,
                    "head-sha-1",
                    "head-sha-1",
                    SUCCESS_STR,
                    merge_outcome,
                    None,
                    already_merged,
                ]
                if not already_merged:
                    side_effect.append(None)
            else:
                side_effect = [None, "head-sha-1", "head-sha-1", SUCCESS_STR, merge_outcome, False, None]
            mock_api.side_effect = side_effect

            await issue_comment_handler.process_merge_command(
                pull_request=mock_pr, reviewed_user="approver1", is_draft=False
            )
            comment_calls = [c for c in mock_api.call_args_list if c.args and c.args[0] is mock_pr.create_issue_comment]
            if already_merged:
                update_calls = [c for c in mock_api.call_args_list if c.args and c.args[0] is mock_pr.update]
                assert len(update_calls) == 2
                assert not comment_calls
            else:
                assert len(comment_calls) == 1
                body = comment_calls[0].kwargs.get("body", "")
                assert expected_substr in body
                if excluded_substr:
                    assert excluded_substr not in body

    def test_server_check_run_provenance(self, issue_comment_handler: IssueCommentHandler) -> None:
        """is_server_check_run and _latest_server_can_be_merged_conclusion enforce app-ID provenance and latest ID."""
        server_run = self._server_check_run(100, SUCCESS_STR)
        newer_failed = self._server_check_run(200, "failure")
        foreign_green = Mock(name=CAN_BE_MERGED_STR, conclusion=SUCCESS_STR, id=300, app=Mock(id=99999))
        foreign_green.name = CAN_BE_MERGED_STR
        no_app_run = Mock(app=None)

        assert issue_comment_handler._is_server_check_run(server_run) is True
        assert issue_comment_handler._is_server_check_run(foreign_green) is False
        assert issue_comment_handler._is_server_check_run(no_app_run) is False

        for runs in ([server_run, newer_failed], [newer_failed, server_run]):
            issue_comment_handler.github_webhook.last_commit.get_check_runs.return_value = runs
            assert issue_comment_handler._latest_server_can_be_merged_conclusion() == "failure"

        issue_comment_handler.github_webhook.last_commit.get_check_runs.return_value = [foreign_green]
        assert issue_comment_handler._latest_server_can_be_merged_conclusion() is None

        issue_comment_handler.github_webhook.last_commit.get_check_runs.return_value = []
        assert issue_comment_handler._latest_server_can_be_merged_conclusion() is None

        for bad_id in (None, "not-a-number"):
            issue_comment_handler.github_webhook.github_app_id = bad_id
            assert issue_comment_handler._is_server_check_run(server_run) is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("latest_conclusion", "recheck_result", "is_merged_outcome", "expect_merge", "expected_comment"),
        [
            (
                "failure",
                False,
                False,
                False,
                f"{CAN_BE_MERGED_STR} check is not green for the current head commit, not merging",
            ),
            (
                None,
                False,
                False,
                False,
                f"{CAN_BE_MERGED_STR} check is not green for the current head commit, not merging",
            ),
            (None, True, None, True, ""),
            ("failure", True, None, True, ""),
            (None, False, True, False, ""),
            (
                None,
                False,
                RuntimeError("transient error"),
                False,
                f"{CAN_BE_MERGED_STR} check is not green for the current head commit, not merging",
            ),
            (
                None,
                RuntimeError("check evaluation crashed"),
                None,
                False,
                f"Failed to evaluate {CAN_BE_MERGED_STR} check",
            ),
        ],
    )
    async def test_process_merge_command_live_reevaluation(
        self,
        issue_comment_handler: IssueCommentHandler,
        latest_conclusion: str | None,
        recheck_result: Any,
        is_merged_outcome: Any,
        expect_merge: bool,
        expected_comment: str,
    ) -> None:
        mock_pr = Mock(number=42)
        mock_pr.head.sha = "head-sha-1"
        issue_comment_handler.owners_file_handler.get_local_approvers_by_dir = AsyncMock(
            return_value={"dir1": ["approver1"]}
        )
        issue_comment_handler.owners_file_handler.get_root_approvers_required_for_pr = AsyncMock(return_value=False)

        recheck_mock = (
            AsyncMock(side_effect=recheck_result)
            if isinstance(recheck_result, Exception)
            else AsyncMock(return_value=recheck_result)
        )
        side_effect: list[Any] = [None, "head-sha-1", "head-sha-1", latest_conclusion]
        if isinstance(recheck_result, Exception):
            side_effect.append(None)
        elif expect_merge:
            side_effect.extend([Mock(merged=True), True])
        else:
            side_effect.append(is_merged_outcome)
            if expected_comment:
                side_effect.append(None)

        with (
            patch(
                "webhook_server.libs.handlers.issue_comment_handler.github_api_call",
                new_callable=AsyncMock,
                side_effect=side_effect,
            ) as mock_api,
            patch.object(issue_comment_handler.pull_request_handler, "check_if_can_be_merged", new=recheck_mock),
        ):
            await issue_comment_handler.process_merge_command(
                pull_request=mock_pr, reviewed_user="approver1", is_draft=False
            )
            recheck_mock.assert_awaited_once_with(pull_request=mock_pr, skip_automerge=True)
            merge_calls = [c for c in mock_api.call_args_list if c.args and c.args[0] is mock_pr.merge]
            comment_calls = [c for c in mock_api.call_args_list if c.args and c.args[0] is mock_pr.create_issue_comment]

            assert len(merge_calls) == (1 if expect_merge else 0)
            if expect_merge:
                assert merge_calls[0].kwargs.get("sha") == "head-sha-1"
            if expected_comment:
                assert len(comment_calls) == 1
                assert expected_comment in comment_calls[0].kwargs.get("body", "")
            else:
                assert not comment_calls
            if isinstance(recheck_result, Exception) or isinstance(is_merged_outcome, Exception):
                issue_comment_handler.logger.exception.assert_called_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("check_run_app_id", "status", "conclusion", "recheck_return", "expect_merge"),
        [
            (99999, "completed", SUCCESS_STR, False, False),  # foreign green run must NOT bypass re-evaluation
            (12345, "in_progress", None, True, True),
            (12345, "queued", None, True, True),
        ],
    )
    async def test_process_merge_command_reeval_provenance_and_active_runs(
        self,
        issue_comment_handler: IssueCommentHandler,
        check_run_app_id: int,
        status: str,
        conclusion: str | None,
        recheck_return: bool,
        expect_merge: bool,
    ) -> None:
        mock_pr = Mock()
        mock_pr.head.sha = "head-sha-1"
        mock_pr.is_merged.return_value = False
        mock_pr.merge.return_value = Mock(merged=True)

        run = self._server_check_run(500, conclusion, status=status)
        run.app = Mock(id=check_run_app_id)
        issue_comment_handler.github_webhook.last_commit.get_check_runs.return_value = [run]
        issue_comment_handler.owners_file_handler.get_local_approvers_by_dir = AsyncMock(
            return_value={"dir1": ["approver1"]}
        )
        issue_comment_handler.owners_file_handler.get_root_approvers_required_for_pr = AsyncMock(return_value=False)

        with (
            patch(
                "webhook_server.libs.handlers.issue_comment_handler.github_api_call", new=self._passthrough_api_call()
            ),
            patch.object(
                issue_comment_handler.pull_request_handler,
                "check_if_can_be_merged",
                new_callable=AsyncMock,
                return_value=recheck_return,
            ) as mock_recheck,
        ):
            await issue_comment_handler.process_merge_command(
                pull_request=mock_pr, reviewed_user="approver1", is_draft=False
            )
            mock_recheck.assert_awaited_once_with(pull_request=mock_pr, skip_automerge=True)
            if expect_merge:
                mock_pr.merge.assert_called_once_with(merge_method="squash", sha="head-sha-1")
                mock_pr.create_issue_comment.assert_not_called()
            else:
                mock_pr.merge.assert_not_called()
                mock_pr.create_issue_comment.assert_called_once_with(
                    body=f"{CAN_BE_MERGED_STR} check is not green for the current head commit, not merging"
                )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("cancel_at", ["recheck", "is_merged"])
    async def test_process_merge_command_reeval_cancelled_reraises(
        self, issue_comment_handler: IssueCommentHandler, cancel_at: str
    ) -> None:
        mock_pr = Mock(number=42)
        mock_pr.head.sha = "head-sha-1"
        issue_comment_handler.owners_file_handler.get_local_approvers_by_dir = AsyncMock(
            return_value={"dir1": ["approver1"]}
        )
        issue_comment_handler.owners_file_handler.get_root_approvers_required_for_pr = AsyncMock(return_value=False)

        recheck_mock = (
            AsyncMock(side_effect=asyncio.CancelledError()) if cancel_at == "recheck" else AsyncMock(return_value=False)
        )
        side_effect: list[Any] = [None, "head-sha-1", "head-sha-1", None]
        if cancel_at == "is_merged":
            side_effect.append(asyncio.CancelledError())

        with (
            patch(
                "webhook_server.libs.handlers.issue_comment_handler.github_api_call",
                new_callable=AsyncMock,
                side_effect=side_effect,
            ) as mock_api,
            patch.object(issue_comment_handler.pull_request_handler, "check_if_can_be_merged", new=recheck_mock),
            pytest.raises(asyncio.CancelledError),
        ):
            await issue_comment_handler.process_merge_command(
                pull_request=mock_pr, reviewed_user="approver1", is_draft=False
            )
        assert not [c for c in mock_api.call_args_list if c.args and c.args[0] is mock_pr.create_issue_comment]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("required_labels", "api_side_effect", "expect_comment_substr"),
        [
            ([], [True], ""),
            (["security-reviewed"], [False, None, "head-sha-1", "head-sha-1", [], None], "security-reviewed"),
        ],
    )
    async def test_process_merge_command_lock_wait_revalidation(
        self,
        issue_comment_handler: IssueCommentHandler,
        required_labels: list[str],
        api_side_effect: list[Any],
        expect_comment_substr: str,
    ) -> None:
        """After waiting on the manual lock, already-merged stays silent and removed required labels block merge."""
        mock_pr = Mock(number=91)
        mock_pr.head.sha = "head-sha-1"
        issue_comment_handler.github_webhook.can_be_merged_required_labels = required_labels
        issue_comment_handler.owners_file_handler.get_local_approvers_by_dir = AsyncMock(
            return_value={"dir1": ["approver1"]}
        )
        issue_comment_handler.owners_file_handler.get_root_approvers_required_for_pr = AsyncMock(return_value=False)

        with (
            patch(
                "webhook_server.libs.handlers.issue_comment_handler.github_api_call",
                new_callable=AsyncMock,
                side_effect=api_side_effect,
            ) as mock_api,
            patch.object(
                issue_comment_handler.check_run_handler,
                "acquire_manual_merge_lock",
                new=AsyncMock(return_value=(123, True)),
            ),
            patch.object(issue_comment_handler.check_run_handler, "release_manual_merge_lock") as mock_release,
        ):
            await issue_comment_handler.process_merge_command(
                pull_request=mock_pr, reviewed_user="approver1", is_draft=False
            )
            mock_release.assert_called_once_with(123)
            assert not [c for c in mock_api.call_args_list if c.args and c.args[0] is mock_pr.merge]
            comment_calls = [c for c in mock_api.call_args_list if c.args and c.args[0] is mock_pr.create_issue_comment]
            if expect_comment_substr:
                assert len(comment_calls) == 1
                assert expect_comment_substr in comment_calls[0].kwargs.get("body", "")
            else:
                assert not comment_calls

    @pytest.mark.asyncio
    async def test_process_merge_command_keeps_manual_lock_held_until_in_flight_merge_finishes_on_cancel(
        self, issue_comment_handler: IssueCommentHandler
    ) -> None:
        """Cancellation during pull_request.merge() holds the lock until the thread finishes, then releases it."""
        mock_pr = Mock(number=92)
        mock_pr.head.sha = "head-sha-1"
        issue_comment_handler.github_webhook.last_commit.get_check_runs.return_value = [
            self._server_check_run(100, SUCCESS_STR)
        ]
        issue_comment_handler.owners_file_handler.get_local_approvers_by_dir = AsyncMock(
            return_value={"dir1": ["approver1"]}
        )
        issue_comment_handler.owners_file_handler.get_root_approvers_required_for_pr = AsyncMock(return_value=False)

        merge_started = threading.Event()
        allow_merge_finish = threading.Event()
        lock_released = threading.Event()

        def _blocking_merge(**_kwargs: Any) -> Mock:
            merge_started.set()
            allow_merge_finish.wait(timeout=2.0)
            return Mock(merged=True)

        mock_pr.merge.side_effect = _blocking_merge
        orig_release = issue_comment_handler.check_run_handler.release_manual_merge_lock

        def _track_release(lock_fd: int) -> None:
            orig_release(lock_fd)
            lock_released.set()

        try:
            with patch.object(
                issue_comment_handler.check_run_handler, "release_manual_merge_lock", side_effect=_track_release
            ):
                cmd_task = asyncio.create_task(
                    issue_comment_handler.process_merge_command(
                        pull_request=mock_pr, reviewed_user="approver1", is_draft=False
                    )
                )
                assert await asyncio.to_thread(merge_started.wait, 2.0)
                cmd_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await cmd_task

                contender_fd, _ = await issue_comment_handler.check_run_handler.acquire_manual_merge_lock(
                    pr_number=92, timeout=0.0
                )
                assert contender_fd is None and not lock_released.is_set()

                allow_merge_finish.set()
                assert await asyncio.to_thread(lock_released.wait, 2.0)
                after_fd, _ = await issue_comment_handler.check_run_handler.acquire_manual_merge_lock(
                    pr_number=92, timeout=0.0
                )
                assert after_fd is not None
                orig_release(after_fd)
        finally:
            allow_merge_finish.set()

    # --- Reaction, reviewer, cherry-pick, retest, and cherry-pick-retry helpers ---

    @pytest.mark.asyncio
    async def test_create_comment_reaction(self, issue_comment_handler: IssueCommentHandler) -> None:
        mock_pr = Mock()
        mock_comment = Mock()
        mock_pr.get_issue_comment.return_value = mock_comment
        with patch("asyncio.to_thread", side_effect=_inline_to_thread):
            await issue_comment_handler.create_comment_reaction(
                pull_request=mock_pr, issue_comment_id=123, reaction=REACTIONS.ok
            )
            mock_pr.get_issue_comment.assert_called_once_with(123)
            mock_comment.create_reaction.assert_called_once_with(REACTIONS.ok)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("collaborator_login", "requested", "expect_review_request"),
        [
            ("reviewer1", "@reviewer1", True),
            ("other-user", "reviewer1", False),
        ],
    )
    async def test_add_reviewer_by_user_comment(
        self,
        issue_comment_handler: IssueCommentHandler,
        collaborator_login: str,
        requested: str,
        expect_review_request: bool,
    ) -> None:
        mock_pr = Mock()
        issue_comment_handler.repository.get_collaborators.return_value = [Mock(login=collaborator_login)]
        with patch("asyncio.to_thread", side_effect=_inline_to_thread):
            await issue_comment_handler._add_reviewer_by_user_comment(pull_request=mock_pr, reviewer=requested)
            if expect_review_request:
                mock_pr.create_review_request.assert_called_once_with(["reviewer1"])
                mock_pr.create_issue_comment.assert_not_called()
            else:
                mock_pr.create_issue_comment.assert_called_once()
                mock_pr.create_review_request.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("branch_exists", "existing_labels", "command_args", "expected_added", "expect_already_comment"),
        [
            (True, [], "branch1 branch2", ["branch1", "branch2"], False),
            (False, [], "branch1 branch2", [], False),
            (True, [f"{CHERRY_PICK_LABEL_PREFIX}branch1"], "branch1 branch2", ["branch2"], True),
        ],
    )
    async def test_process_cherry_pick_unmerged_and_invalid_branches(
        self,
        issue_comment_handler: IssueCommentHandler,
        branch_exists: bool,
        existing_labels: list[str],
        command_args: str,
        expected_added: list[str],
        expect_already_comment: bool,
    ) -> None:
        mock_pr = Mock(title="Test PR", merged=False)
        mock_pr.labels = [Mock() for _ in existing_labels]
        for lbl, name in zip(mock_pr.labels, existing_labels, strict=True):
            lbl.name = name

        get_branch_kw = {} if branch_exists else {"side_effect": Exception("Branch not found")}
        with (
            patch("asyncio.to_thread", side_effect=_inline_to_thread),
            patch.object(issue_comment_handler.repository, "get_branch", **get_branch_kw) as mock_get_branch,
            patch.object(issue_comment_handler.labels_handler, "_add_label", new_callable=AsyncMock) as mock_add,
        ):
            await issue_comment_handler.process_cherry_pick_command(
                pull_request=mock_pr, command_args=command_args, reviewed_user="test-user"
            )
            for branch in command_args.split():
                mock_get_branch.assert_any_call(branch)
            assert mock_add.await_count == len(expected_added)
            assert {c.kwargs["label"] for c in mock_add.await_args_list} == {
                f"{CHERRY_PICK_LABEL_PREFIX}{b}" for b in expected_added
            }
            assert mock_pr.create_issue_comment.called
            if expect_already_comment:
                assert any(
                    "already present" in c.args[0] and "branch1" in c.args[0]
                    for c in mock_pr.create_issue_comment.call_args_list
                )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("command_args", "assign_to_author", "expected_branches"),
        [
            ("branch1", True, ["branch1"]),
            ("branch1 branch2 branch3", True, ["branch1", "branch2", "branch3"]),
            ("branch1", False, ["branch1"]),
        ],
    )
    async def test_process_cherry_pick_merged_branches(
        self,
        issue_comment_handler: IssueCommentHandler,
        command_args: str,
        assign_to_author: bool,
        expected_branches: list[str],
    ) -> None:
        issue_comment_handler.github_webhook.cherry_pick_assign_to_pr_author = assign_to_author
        mock_pr = Mock(title="Test PR", labels=[], merged=True)
        with (
            patch("asyncio.to_thread", side_effect=_inline_to_thread),
            patch.object(issue_comment_handler.repository, "get_branch"),
            patch.object(issue_comment_handler.runner_handler, "cherry_pick", new_callable=AsyncMock) as mock_cp,
            patch.object(
                issue_comment_handler.labels_handler, "_add_label", new_callable=AsyncMock, return_value=True
            ) as mock_add,
        ):
            await issue_comment_handler.process_cherry_pick_command(
                pull_request=mock_pr, command_args=command_args, reviewed_user="test-user"
            )
            assert mock_cp.await_count == len(expected_branches)
            assert {c.kwargs["target_branch"] for c in mock_cp.await_args_list} == set(expected_branches)
            assert all(
                c.kwargs["pull_request"] is mock_pr and c.kwargs["assign_to_pr_owner"] is assign_to_author
                for c in mock_cp.await_args_list
            )
            assert mock_add.await_count == len(expected_branches)
            assert {c.kwargs["label"] for c in mock_add.await_args_list} == {
                f"{CHERRY_PICK_LABEL_PREFIX}{b}" for b in expected_branches
            }

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("existing_labels", "add_label_return", "expected_picked", "expect_already_comment"),
        [
            ([f"{CHERRY_PICK_LABEL_PREFIX}branch1"], True, ["branch2"], True),
            ([f"{CHERRY_PICK_LABEL_PREFIX}branch1", f"{CHERRY_PICK_LABEL_PREFIX}branch2"], True, [], True),
            ([], False, [], False),  # TOCTOU: _add_label returning False skips cherry_pick
        ],
    )
    async def test_process_cherry_pick_merged_skips_and_toctou(
        self,
        issue_comment_handler: IssueCommentHandler,
        existing_labels: list[str],
        add_label_return: bool,
        expected_picked: list[str],
        expect_already_comment: bool,
    ) -> None:
        mock_pr = Mock(title="Test PR", merged=True)
        mock_pr.labels = [Mock() for _ in existing_labels]
        for lbl, name in zip(mock_pr.labels, existing_labels, strict=True):
            lbl.name = name

        with (
            patch("asyncio.to_thread", side_effect=_inline_to_thread),
            patch.object(issue_comment_handler.repository, "get_branch"),
            patch.object(issue_comment_handler.runner_handler, "cherry_pick", new_callable=AsyncMock) as mock_cp,
            patch.object(
                issue_comment_handler.labels_handler,
                "_add_label",
                new_callable=AsyncMock,
                return_value=add_label_return,
            ),
        ):
            await issue_comment_handler.process_cherry_pick_command(
                pull_request=mock_pr, command_args="branch1 branch2", reviewed_user="test-user"
            )
            assert mock_cp.await_count == len(expected_picked)
            assert {c.kwargs["target_branch"] for c in mock_cp.await_args_list} == set(expected_picked)
            if expect_already_comment:
                assert any("already present" in c.args[0] for c in mock_pr.create_issue_comment.call_args_list)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("command_args", "user_valid", "expect_tox", "expect_pre_commit", "expect_comment"),
        [
            ("", True, False, False, True),
            ("all tox", True, False, False, True),
            ("all", True, True, True, False),
            ("tox unsupported-test", True, True, False, True),
            ("unsupported1 unsupported2", True, False, False, True),
            ("tox", False, False, False, False),
        ],
    )
    async def test_process_retest_command(
        self,
        issue_comment_handler: IssueCommentHandler,
        command_args: str,
        user_valid: bool,
        expect_tox: bool,
        expect_pre_commit: bool,
        expect_comment: bool,
    ) -> None:
        mock_pr = Mock()
        issue_comment_handler.owners_file_handler.is_user_valid_to_run_commands = AsyncMock(return_value=user_valid)
        with (
            patch("asyncio.to_thread", side_effect=_inline_to_thread),
            patch.object(issue_comment_handler.runner_handler, "run_tox", new_callable=AsyncMock) as mock_tox,
            patch.object(issue_comment_handler.runner_handler, "run_pre_commit", new_callable=AsyncMock) as mock_pc,
        ):
            await issue_comment_handler.process_retest_command(
                pull_request=mock_pr, command_args=command_args, reviewed_user="test-user"
            )
            assert mock_tox.await_count == (1 if expect_tox else 0)
            assert mock_pc.await_count == (1 if expect_pre_commit else 0)
            assert mock_pr.create_issue_comment.called is expect_comment

    @pytest.mark.asyncio
    async def test_process_retest_command_async_task_exception(
        self, issue_comment_handler: IssueCommentHandler
    ) -> None:
        with (
            patch.object(
                issue_comment_handler.runner_handler,
                "run_tox",
                new_callable=AsyncMock,
                side_effect=RuntimeError("boom"),
            ),
            patch.object(issue_comment_handler.logger, "error") as mock_error,
        ):
            await issue_comment_handler.process_retest_command(
                pull_request=Mock(), command_args="tox", reviewed_user="test-user"
            )
            mock_error.assert_called_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("command_args", "merged", "has_label", "expected_substr"),
        [
            ("branch1 branch2", True, True, "exactly one"),
            ("release-1.0", False, True, "merged"),
            ("release-1.0", True, False, f"{CHERRY_PICK_LABEL_PREFIX}release-1.0"),
        ],
    )
    async def test_process_cherry_pick_retry_rejections(
        self,
        issue_comment_handler: IssueCommentHandler,
        command_args: str,
        merged: bool,
        has_label: bool,
        expected_substr: str,
    ) -> None:
        mock_pr = Mock(merged=merged, labels=[])
        if has_label:
            lbl = Mock()
            lbl.name = f"{CHERRY_PICK_LABEL_PREFIX}release-1.0"
            mock_pr.labels = [lbl]

        with patch("asyncio.to_thread", side_effect=_inline_to_thread):
            await issue_comment_handler.process_cherry_pick_retry_command(
                pull_request=mock_pr, command_args=command_args, reviewed_user="test-user"
            )
            mock_pr.create_issue_comment.assert_called_once()
            assert expected_substr in str(mock_pr.create_issue_comment.call_args).lower()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("existing_pr_spec", "expect_closed"),
        [
            (
                {"login": "manage-repositories-app[bot]", "body": "original PR: https://github.com/test/repo/pull/123"},
                True,
            ),
            (None, False),
            (
                {"login": "manage-repositories-app[bot]", "body": "original PR: https://github.com/test/repo/pull/999"},
                False,
            ),
            ({"login": "human-user", "body": "original PR: https://github.com/test/repo/pull/123"}, False),
        ],
    )
    async def test_process_cherry_pick_retry_execution(
        self,
        issue_comment_handler: IssueCommentHandler,
        existing_pr_spec: dict[str, str] | None,
        expect_closed: bool,
    ) -> None:
        mock_pr = Mock(html_url="https://github.com/test/repo/pull/123", merged=True)
        lbl = Mock()
        lbl.name = f"{CHERRY_PICK_LABEL_PREFIX}release-1.0"
        mock_pr.labels = [lbl]
        issue_comment_handler.github_webhook.app_bot_login = "manage-repositories-app[bot]"

        existing_prs: list[Mock] = []
        existing_cp_pr: Mock | None = None
        if existing_pr_spec is not None:
            existing_cp_pr = Mock(
                number=456,
                title="CherryPicked: [release-1.0] Some commit",
                body=existing_pr_spec["body"],
            )
            existing_cp_pr.user.login = existing_pr_spec["login"]
            existing_prs.append(existing_cp_pr)
        issue_comment_handler.repository.get_pulls = Mock(return_value=existing_prs)

        with (
            patch("asyncio.to_thread", side_effect=_inline_to_thread),
            patch.object(issue_comment_handler.runner_handler, "cherry_pick", new_callable=AsyncMock) as mock_cp,
        ):
            await issue_comment_handler.process_cherry_pick_retry_command(
                pull_request=mock_pr, command_args="release-1.0", reviewed_user="test-user"
            )
            if existing_cp_pr is not None:
                if expect_closed:
                    existing_cp_pr.edit.assert_called_once_with(state="closed")
                else:
                    existing_cp_pr.edit.assert_not_called()
            mock_cp.assert_awaited_once_with(
                pull_request=mock_pr,
                target_branch="release-1.0",
                assign_to_pr_owner=issue_comment_handler.github_webhook.cherry_pick_assign_to_pr_author,
            )

    # --- No-argument commands: junk arguments must be refused (#1277) ---

    _ACTION_TARGETS: tuple[tuple[str | None, str], ...] = (
        ("labels_handler", "_add_label"),
        ("labels_handler", "_remove_label"),
        ("labels_handler", "label_by_user_comment"),
        ("check_run_handler", "set_check_success"),
        ("check_run_handler", "set_check_queued"),
        ("pull_request_handler", "check_if_can_be_merged"),
        ("pull_request_handler", "process_command_reprocess"),
        ("pull_request_handler", "regenerate_welcome_message"),
        ("owners_file_handler", "assign_reviewers"),
        ("runner_handler", "rebase_pr"),
        ("runner_handler", "run_security_suspicious_paths"),
        ("runner_handler", "run_security_committer_identity"),
        ("runner_handler", "run_build_container"),
        (None, "_can_manage_pr_status_label"),
        (None, "_can_manage_hold_label"),
        (None, "create_comment_reaction"),
    )

    _NORMAL_AND_CANCEL_ACTIONS: dict[str, tuple[str, str]] = {
        COMMAND_SECURITY_OVERRIDE_STR: ("set_check_success", "run_security_suspicious_paths"),
        AUTOMERGE_LABEL_STR: ("_add_label", "_remove_label"),
        VERIFIED_LABEL_STR: ("_add_label", "_remove_label"),
        WIP_STR: ("_add_label", "_remove_label"),
        HOLD_LABEL_STR: ("_add_label", "_remove_label"),
        LGTM_STR: ("label_by_user_comment", "label_by_user_comment"),
        COMMAND_REPROCESS_STR: ("process_command_reprocess", "process_command_reprocess"),
        COMMAND_REGENERATE_WELCOME_STR: ("regenerate_welcome_message", "regenerate_welcome_message"),
        COMMAND_CHECK_CAN_MERGE_STR: ("check_if_can_be_merged", "check_if_can_be_merged"),
        COMMAND_REBASE_STR: ("rebase_pr", "rebase_pr"),
    }

    @staticmethod
    def _patch_actions(handler: IssueCommentHandler) -> tuple[ExitStack, dict[str, AsyncMock]]:
        stack = ExitStack()
        mocks = {
            name: stack.enter_context(
                patch.object(handler if owner is None else getattr(handler, owner), name, new_callable=AsyncMock)
            )
            for owner, name in TestIssueCommentHandler._ACTION_TARGETS
        }
        return stack, mocks

    @staticmethod
    def _prepare_command(handler: IssueCommentHandler, command: str) -> None:
        if command == AUTOMERGE_LABEL_STR:
            handler.owners_file_handler.is_user_repository_maintainer = AsyncMock(return_value=True)
        elif command == COMMAND_SECURITY_OVERRIDE_STR:
            handler.owners_file_handler.is_user_repository_maintainer = AsyncMock(return_value=True)
            handler.owners_file_handler.is_root_approver = AsyncMock(return_value=True)
            handler.github_webhook.security_suspicious_paths = True
            handler.github_webhook.security_committer_identity_check = True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("junk_args", ["thanks", "please", "@test-user"])
    @pytest.mark.parametrize("command", list(_NORMAL_AND_CANCEL_ACTIONS))
    async def test_no_argument_command_refuses_junk_args(
        self, issue_comment_handler: IssueCommentHandler, command: str, junk_args: str
    ) -> None:
        """Junk arguments on a no-argument command post the refusal and take no action."""
        mock_pr = Mock()
        stack, actions = self._patch_actions(issue_comment_handler)
        with (
            stack,
            patch(
                "webhook_server.libs.handlers.issue_comment_handler.github_api_call", new_callable=AsyncMock
            ) as mock_api,
        ):
            await issue_comment_handler.user_commands(
                pull_request=mock_pr,
                command=f"{command} {junk_args}",
                reviewed_user="test-user",
                issue_comment_id=123,
                is_draft=False,
            )
            mock_api.assert_awaited_once()
            assert mock_api.call_args.kwargs["body"] == f"`/{command}` takes no arguments other than `cancel`"
            for name, action in actions.items():
                assert not action.await_count and not action.called, f"{name} must not run for `/{command} {junk_args}`"
            mock_pr.create_issue_comment.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("cancel", [False, True])
    @pytest.mark.parametrize("command", list(_NORMAL_AND_CANCEL_ACTIONS))
    async def test_no_argument_command_normal_and_cancel_paths(
        self, issue_comment_handler: IssueCommentHandler, command: str, cancel: bool
    ) -> None:
        """Bare `/cmd` and `/cmd cancel` bypass junk-arg refusal and reach their target handlers."""
        self._prepare_command(issue_comment_handler, command)
        expected_action = self._NORMAL_AND_CANCEL_ACTIONS[command][1 if cancel else 0]
        stack, actions = self._patch_actions(issue_comment_handler)
        with (
            stack,
            patch(
                "webhook_server.libs.handlers.issue_comment_handler.github_api_call", new=self._passthrough_api_call()
            ) as mock_api,
        ):
            await issue_comment_handler.user_commands(
                pull_request=Mock(title="WIP: Test PR"),
                command=f"{command} cancel" if cancel else command,
                reviewed_user="test-user",
                issue_comment_id=123,
                is_draft=False,
            )
            refusal = f"`/{command}` takes no arguments other than `cancel`"
            assert refusal not in [call.kwargs.get("body") for call in mock_api.call_args_list]
            assert actions[expected_action].await_count
            if not cancel:
                actions["create_comment_reaction"].assert_awaited_once()
