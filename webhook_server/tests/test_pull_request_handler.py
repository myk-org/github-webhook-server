import asyncio
import io
import logging
from collections.abc import Callable, Generator
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, call, patch

import httpx
import pytest
from github import GithubException
from github.PullRequest import PullRequest

from webhook_server.libs.github_api import GithubWebhook
from webhook_server.libs.handlers.check_run_handler import CheckRunHandler
from webhook_server.libs.handlers.owners_files_handler import OwnersFileHandler
from webhook_server.libs.handlers.pull_request_handler import CONFLICT_COMMENT_MARKER, PullRequestHandler
from webhook_server.tests.conftest import TEST_GITHUB_TOKEN
from webhook_server.utils.constants import (
    AI_RESOLVED_CONFLICTS_LABEL,
    APPROVED_BY_LABEL_PREFIX,
    CAN_BE_MERGED_STR,
    CHANGED_REQUESTED_BY_LABEL_PREFIX,
    CHERRY_PICK_LABEL_PREFIX,
    CHERRY_PICKED_LABEL,
    COMMENTED_BY_LABEL_PREFIX,
    HAS_CONFLICTS_LABEL_STR,
    HOLD_LABEL_STR,
    LGTM_BY_LABEL_PREFIX,
    MANUAL_MERGE_CHECK_RUN_EXTERNAL_ID,
    NEEDS_REBASE_LABEL_STR,
    TOX_STR,
    VERIFIED_LABEL_STR,
    WIP_STR,
)


class _AwaitableValue:
    def __init__(self, return_value: dict | None = None) -> None:
        self._value = return_value or {}

    def __await__(self):
        async def _inner() -> dict:
            return self._value

        return _inner().__await__()


def _owners_data_coroutine(return_value: dict | None = None) -> _AwaitableValue:
    return _AwaitableValue(return_value)


class _Unset:
    """Sentinel distinguishing 'argument not given' from an explicit None."""

    def __repr__(self) -> str:
        return "<unset>"


_UNSET = _Unset()


async def _inline_to_thread(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run a to_thread target inline so mocks never reach a real worker thread."""
    return fn(*args, **kwargs)


def _create_mock_github_webhook() -> Mock:
    """Create a mock GithubWebhook instance for testing."""
    mock_webhook = Mock(spec=GithubWebhook)
    mock_webhook.hook_data = {
        "action": "opened",
        "pull_request": {"number": 123, "merged": False, "title": "Test PR"},
        "sender": {"login": "test-user"},
        "label": {"name": "bug"},
    }
    mock_webhook.logger = MagicMock()
    mock_webhook.log_prefix = "[TEST]"
    mock_webhook.repository_full_name = "test-org/test-repo"
    mock_webhook.repository = Mock()
    mock_webhook.issue_url_for_welcome_msg = "welcome-message-url"
    mock_webhook.parent_committer = "test-user"
    mock_webhook.auto_verified_and_merged_users = ["test-user"]
    mock_webhook.create_issue_for_new_pr = True
    mock_webhook.verified_job = True
    mock_webhook.build_and_push_container = True
    mock_webhook.container_repository_and_tag = Mock(return_value="test-repo:pr-123")
    mock_webhook.can_be_merged_required_labels = []
    mock_webhook.set_auto_merge_prs = []
    mock_webhook.auto_merge_enabled = True
    mock_webhook.container_repository = "docker.io/org/repo"
    mock_webhook.conventional_title = False
    mock_webhook.minimum_lgtm = 1
    mock_webhook.container_repository_username = "test-user"
    mock_webhook.container_repository_password = "test-password"  # pragma: allowlist secret
    mock_webhook.mask_sensitive = True
    mock_webhook.github_api = Mock()
    mock_webhook.tox = True
    mock_webhook.pre_commit = True
    mock_webhook.python_module_install = False
    mock_webhook.pypi = False
    mock_webhook.token = TEST_GITHUB_TOKEN
    mock_webhook.auto_verify_cherry_picked_prs = True
    mock_webhook.cherry_pick_assign_to_pr_author = True
    mock_webhook.allow_merge_command = False
    mock_webhook.last_commit = Mock()
    mock_webhook.ctx = None
    mock_webhook.enabled_labels = None
    mock_webhook.custom_check_runs = []
    mock_webhook.ai_features = None
    mock_webhook.required_conversation_resolution = False
    mock_webhook.security_suspicious_paths = []
    mock_webhook.security_committer_identity_check = True
    mock_webhook.security_mandatory = True
    mock_webhook.security_trusted_committers = ["github-webhook[bot]"]
    mock_webhook.app_bot_login = "github-webhook[bot]"
    mock_webhook.last_committer = "test-user"
    mock_webhook.welcome_extra_info = ""
    mock_webhook.config = Mock()
    mock_webhook.config.get_value = Mock(return_value=None)
    return mock_webhook


def _create_mock_owners_file_handler() -> Mock:
    """Create a mock OwnersFileHandler instance for testing."""
    mock_handler = Mock(spec=OwnersFileHandler)
    mock_handler.all_pull_request_approvers = ["approver1", "approver2"]
    mock_handler.all_pull_request_reviewers = ["reviewer1", "reviewer2"]
    mock_handler.root_approvers = ["root-approver"]
    mock_handler.root_reviewers = ["root-reviewer"]
    mock_handler.assign_reviewers = AsyncMock()
    return mock_handler


class TestPullRequestHandler:
    """Test suite for PullRequestHandler class."""

    @pytest.fixture(autouse=True)
    def run_github_calls_inline(self) -> Generator[AsyncMock]:
        """Run GitHub calls inline."""

        async def _run_inline(function: Any, *args: Any, **kwargs: Any) -> Any:
            return function(*args, **kwargs)

        with patch(
            "asyncio.to_thread",
            new_callable=AsyncMock,
            side_effect=_run_inline,
        ) as mock_to_thread:
            yield mock_to_thread

    @pytest.fixture
    def mock_github_webhook(self) -> Mock:
        """Create a mock GithubWebhook instance."""
        return _create_mock_github_webhook()

    @pytest.fixture
    def mock_owners_file_handler(self) -> Mock:
        """Create a mock OwnersFileHandler instance."""
        return _create_mock_owners_file_handler()

    @pytest.fixture
    def pull_request_handler(self, mock_github_webhook: Mock, mock_owners_file_handler: Mock) -> PullRequestHandler:
        """Create a PullRequestHandler instance with mocked dependencies."""
        # Create handler instance first
        handler = PullRequestHandler(mock_github_webhook, mock_owners_file_handler)

        # Replace handler instances with mocks that have async methods
        handler.labels_handler = Mock()
        handler.labels_handler._add_label = AsyncMock()
        handler.labels_handler._remove_label = AsyncMock()
        handler.labels_handler.add_size_label = AsyncMock()
        handler.labels_handler.pull_request_labels_names = AsyncMock(return_value=[])
        handler.labels_handler.wip_or_hold_labels_exists = Mock(return_value=False)
        handler.labels_handler.is_label_enabled = Mock(return_value=True)

        handler.check_run_handler = Mock()
        handler.check_run_handler.set_check_queued = AsyncMock()
        handler.check_run_handler.set_check_in_progress = AsyncMock()
        handler.check_run_handler.set_check_success = AsyncMock()
        handler.check_run_handler.set_check_failure = AsyncMock()
        handler.check_run_handler.branch_protection_requires_up_to_date = AsyncMock(return_value=True)

        handler.runner_handler = Mock()
        handler.runner_handler.run_container_build = AsyncMock()
        handler.runner_handler.run_tox = AsyncMock()
        handler.runner_handler.run_pre_commit = AsyncMock()
        handler.runner_handler.run_conventional_title_check = AsyncMock()
        handler.runner_handler.run_build_container = AsyncMock()
        handler.runner_handler.run_install_python_module = AsyncMock()
        handler.runner_handler.run_security_suspicious_paths = AsyncMock()
        handler.runner_handler.run_security_committer_identity = AsyncMock()
        handler.runner_handler.run_podman_command = AsyncMock(return_value=(0, "", ""))
        handler.runner_handler.cherry_pick = AsyncMock()

        return handler

    @pytest.fixture
    def mock_pull_request(self) -> Mock:
        """Create a mock PullRequest instance."""
        mock_pr = MagicMock()
        mock_pr.number = 123
        mock_pr.title = "Test PR"
        mock_pr.body = "Test PR body"
        mock_pr.html_url = "https://github.com/test/repo/pull/123"
        mock_pr.labels = []
        mock_pr.create_issue_comment = Mock()
        mock_pr.edit = Mock()
        mock_pr.is_merged = Mock(return_value=False)
        mock_pr.base = Mock()
        mock_pr.base.ref = "main"
        mock_pr.user = Mock()
        mock_pr.user.login = "owner1"
        mock_pr.mergeable = True
        mock_pr.mergeable_state = "clean"
        mock_pr.enable_automerge = Mock()
        mock_pr.add_to_assignees = Mock()
        mock_pr.get_issue_comments = Mock(return_value=[])
        return mock_pr

    @pytest.mark.asyncio
    async def test_process_pull_request_webhook_data_edited_action(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test processing pull request webhook data when action is edited."""
        pull_request_handler.hook_data["action"] = "edited"
        pull_request_handler.hook_data["changes"] = {}

        with patch.object(pull_request_handler, "set_wip_label_based_on_title") as mock_set_wip:
            await pull_request_handler.process_pull_request_webhook_data(mock_pull_request)
            mock_set_wip.assert_called_once_with(pull_request=mock_pull_request)

    @pytest.mark.asyncio
    async def test_process_pull_request_webhook_data_edited_action_title_changed(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test processing pull request webhook data when action is edited and title is changed."""
        pull_request_handler.hook_data["action"] = "edited"
        pull_request_handler.hook_data["changes"] = {"title": {"from": "old title"}}
        pull_request_handler.github_webhook.conventional_title = True

        await pull_request_handler.process_pull_request_webhook_data(mock_pull_request)
        pull_request_handler.runner_handler.run_conventional_title_check.assert_called_once_with(
            pull_request=mock_pull_request
        )

    @pytest.mark.asyncio
    async def test_process_pull_request_webhook_data_opened_action(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test processing pull request webhook data when action is opened."""
        pull_request_handler.hook_data["action"] = "opened"

        with patch.object(pull_request_handler, "create_issue_for_new_pull_request") as mock_create_issue:
            with patch.object(pull_request_handler, "set_wip_label_based_on_title") as mock_set_wip:
                with patch.object(pull_request_handler, "process_opened_or_synchronize_pull_request") as mock_process:
                    with patch.object(pull_request_handler, "set_pull_request_automerge") as mock_automerge:
                        await pull_request_handler.process_pull_request_webhook_data(mock_pull_request)
                        mock_create_issue.assert_called_once_with(pull_request=mock_pull_request)
                        mock_set_wip.assert_called_once_with(pull_request=mock_pull_request)
                        mock_process.assert_called_once_with(pull_request=mock_pull_request)
                        mock_automerge.assert_called_once_with(pull_request=mock_pull_request)

    @pytest.mark.asyncio
    async def test_process_pull_request_webhook_data_reopened_action(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test processing pull request webhook data when action is reopened."""
        pull_request_handler.hook_data["action"] = "reopened"

        with patch.object(pull_request_handler, "create_issue_for_new_pull_request") as mock_create_issue:
            with patch.object(pull_request_handler, "set_wip_label_based_on_title") as mock_set_wip:
                with patch.object(pull_request_handler, "process_opened_or_synchronize_pull_request") as mock_process:
                    with patch.object(pull_request_handler, "set_pull_request_automerge") as mock_automerge:
                        await pull_request_handler.process_pull_request_webhook_data(mock_pull_request)
                        mock_create_issue.assert_called_once_with(pull_request=mock_pull_request)
                        mock_set_wip.assert_called_once_with(pull_request=mock_pull_request)
                        mock_process.assert_called_once_with(pull_request=mock_pull_request)
                        mock_automerge.assert_called_once_with(pull_request=mock_pull_request)

    @pytest.mark.asyncio
    async def test_process_pull_request_webhook_data_ready_for_review_action(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test processing pull request webhook data when action is ready_for_review."""
        pull_request_handler.hook_data["action"] = "ready_for_review"

        with patch.object(pull_request_handler, "create_issue_for_new_pull_request") as mock_create_issue:
            with patch.object(pull_request_handler, "set_wip_label_based_on_title") as mock_set_wip:
                with patch.object(pull_request_handler, "process_opened_or_synchronize_pull_request") as mock_process:
                    with patch.object(pull_request_handler, "set_pull_request_automerge") as mock_automerge:
                        await pull_request_handler.process_pull_request_webhook_data(mock_pull_request)
                        mock_create_issue.assert_called_once_with(pull_request=mock_pull_request)
                        mock_set_wip.assert_called_once_with(pull_request=mock_pull_request)
                        mock_process.assert_called_once_with(pull_request=mock_pull_request)
                        mock_automerge.assert_called_once_with(pull_request=mock_pull_request)

    @pytest.mark.asyncio
    async def test_process_pull_request_webhook_data_synchronize_action(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test processing pull request webhook data when action is synchronize."""
        pull_request_handler.hook_data["action"] = "synchronize"
        pull_request_handler.hook_data["before"] = "aaa1111111111111111111111111111111111111"
        pull_request_handler.hook_data["after"] = "bbb2222222222222222222222222222222222222"

        with (
            patch.object(pull_request_handler, "_is_clean_rebase", new_callable=AsyncMock, return_value=False),
            patch.object(pull_request_handler, "process_opened_or_synchronize_pull_request") as mock_process,
            patch.object(pull_request_handler, "remove_labels_when_pull_request_sync") as mock_remove_labels,
        ):
            await pull_request_handler.process_pull_request_webhook_data(mock_pull_request)
            mock_process.assert_called_once_with(
                pull_request=mock_pull_request, is_clean_rebase=False, cleanup_conflict_labels=False
            )
            mock_remove_labels.assert_called_once_with(pull_request=mock_pull_request)

    @pytest.mark.asyncio
    async def test_process_pull_request_webhook_data_closed_action_not_merged(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test processing pull request webhook data when action is closed and not merged."""
        pull_request_handler.hook_data["action"] = "closed"
        pull_request_handler.hook_data["pull_request"]["merged"] = False

        with patch.object(pull_request_handler, "close_issue_for_merged_or_closed_pr") as mock_close_issue:
            with patch.object(pull_request_handler, "delete_remote_tag_for_merged_or_closed_pr") as mock_delete_tag:
                await pull_request_handler.process_pull_request_webhook_data(mock_pull_request)
                mock_close_issue.assert_called_once_with(pull_request=mock_pull_request, hook_action="closed")
                mock_delete_tag.assert_called_once_with(pull_request=mock_pull_request)

    @pytest.mark.asyncio
    async def test_process_pull_request_webhook_data_closed_action_merged(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test processing pull request webhook data when action is closed and merged."""
        pull_request_handler.hook_data["action"] = "closed"
        pull_request_handler.hook_data["pull_request"]["merged"] = True

        # Mock labels
        mock_label = Mock()
        mock_label.name = f"{CHERRY_PICK_LABEL_PREFIX}branch1"
        mock_pull_request.labels = [mock_label]

        with patch.object(pull_request_handler, "close_issue_for_merged_or_closed_pr") as mock_close_issue:
            with patch.object(pull_request_handler, "delete_remote_tag_for_merged_or_closed_pr") as mock_delete_tag:
                with patch.object(
                    pull_request_handler.runner_handler, "cherry_pick", new_callable=AsyncMock
                ) as mock_cherry_pick:
                    with patch.object(
                        pull_request_handler.runner_handler, "run_build_container", new_callable=AsyncMock
                    ) as mock_build:
                        with patch.object(
                            pull_request_handler, "label_all_opened_pull_requests_merge_state_after_merged"
                        ) as mock_label_all:
                            await pull_request_handler.process_pull_request_webhook_data(mock_pull_request)
                            mock_close_issue.assert_called_once_with(
                                pull_request=mock_pull_request, hook_action="closed"
                            )
                            mock_delete_tag.assert_called_once_with(pull_request=mock_pull_request)
                            mock_cherry_pick.assert_called_once_with(
                                pull_request=mock_pull_request,
                                target_branch="branch1",
                                assign_to_pr_owner=True,
                            )
                            mock_build.assert_called_once_with(
                                push=True,
                                set_check=False,
                                is_merged=True,
                                pull_request=mock_pull_request,
                            )
                            mock_label_all.assert_called_once()

    @pytest.mark.asyncio
    async def test_process_pull_request_cherry_pick_label_multiple_branches(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test cherry-pick is triggered for each cherry-pick label on merge."""
        pull_request_handler.hook_data["action"] = "closed"
        pull_request_handler.hook_data["pull_request"]["merged"] = True

        mock_label1 = Mock()
        mock_label1.name = f"{CHERRY_PICK_LABEL_PREFIX}branch1"
        mock_label2 = Mock()
        mock_label2.name = f"{CHERRY_PICK_LABEL_PREFIX}branch2"
        mock_pull_request.labels = [mock_label1, mock_label2]

        with patch.object(pull_request_handler, "close_issue_for_merged_or_closed_pr"):
            with patch.object(pull_request_handler, "delete_remote_tag_for_merged_or_closed_pr"):
                with patch.object(
                    pull_request_handler.runner_handler, "cherry_pick", new_callable=AsyncMock
                ) as mock_cherry_pick:
                    with patch.object(
                        pull_request_handler.runner_handler, "run_build_container", new_callable=AsyncMock
                    ):
                        with patch.object(
                            pull_request_handler, "label_all_opened_pull_requests_merge_state_after_merged"
                        ):
                            await pull_request_handler.process_pull_request_webhook_data(mock_pull_request)
                            assert mock_cherry_pick.call_count == 2
                            mock_cherry_pick.assert_any_call(
                                pull_request=mock_pull_request,
                                target_branch="branch1",
                                assign_to_pr_owner=True,
                            )
                            mock_cherry_pick.assert_any_call(
                                pull_request=mock_pull_request,
                                target_branch="branch2",
                                assign_to_pr_owner=True,
                            )

    @pytest.mark.asyncio
    async def test_process_pull_request_cherry_pick_label_assign_disabled(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test cherry-pick passes assign_to_pr_owner=False when config disabled."""
        pull_request_handler.hook_data["action"] = "closed"
        pull_request_handler.hook_data["pull_request"]["merged"] = True
        pull_request_handler.github_webhook.cherry_pick_assign_to_pr_author = False

        mock_label = Mock()
        mock_label.name = f"{CHERRY_PICK_LABEL_PREFIX}target-branch"
        mock_pull_request.labels = [mock_label]

        with patch.object(pull_request_handler, "close_issue_for_merged_or_closed_pr"):
            with patch.object(pull_request_handler, "delete_remote_tag_for_merged_or_closed_pr"):
                with patch.object(
                    pull_request_handler.runner_handler, "cherry_pick", new_callable=AsyncMock
                ) as mock_cherry_pick:
                    with patch.object(
                        pull_request_handler.runner_handler, "run_build_container", new_callable=AsyncMock
                    ):
                        with patch.object(
                            pull_request_handler, "label_all_opened_pull_requests_merge_state_after_merged"
                        ):
                            await pull_request_handler.process_pull_request_webhook_data(mock_pull_request)
                            mock_cherry_pick.assert_called_once_with(
                                pull_request=mock_pull_request,
                                target_branch="target-branch",
                                assign_to_pr_owner=False,
                            )

    @pytest.mark.asyncio
    async def test_process_pull_request_webhook_data_labeled_action(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test processing pull request webhook data when action is labeled."""
        pull_request_handler.hook_data["action"] = "labeled"
        pull_request_handler.hook_data["label"] = {"name": "approved-approver1"}
        # Set up the conditions that trigger _check_for_merge = True
        with (
            patch.object(pull_request_handler.owners_file_handler, "all_pull_request_approvers", ["approver1"]),
            patch.object(pull_request_handler.owners_file_handler, "all_pull_request_reviewers", ["approver1"]),
            patch.object(pull_request_handler.owners_file_handler, "root_approvers", ["approver1"]),
            patch.object(pull_request_handler.github_webhook, "verified_job", False),
            patch.object(pull_request_handler, "check_if_can_be_merged", new=AsyncMock()) as mock_check_merge,
        ):
            await pull_request_handler.process_pull_request_webhook_data(mock_pull_request)
            mock_check_merge.assert_awaited_once_with(pull_request=mock_pull_request)

    @pytest.mark.asyncio
    async def test_process_pull_request_webhook_data_labeled_verified(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test processing pull request webhook data when verified label is added."""
        pull_request_handler.hook_data["action"] = "labeled"
        pull_request_handler.hook_data["label"] = {"name": VERIFIED_LABEL_STR}

        with patch.object(pull_request_handler, "check_if_can_be_merged") as mock_check_merge:
            with patch.object(pull_request_handler.check_run_handler, "set_check_success") as mock_success:
                await pull_request_handler.process_pull_request_webhook_data(mock_pull_request)
                mock_check_merge.assert_called_once_with(pull_request=mock_pull_request)
                mock_success.assert_called_once_with(name=VERIFIED_LABEL_STR)

    @pytest.mark.asyncio
    async def test_labeled_needs_rebase_rechecks_merge_readiness(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test that adding needs-rebase recomputes merge readiness.

        A green can-be-merged from before the base branch moved must not survive the label that
        contradicts it, and the label event is the recomputation point that also recovers from a
        transient failure of the post-merge recheck.
        """
        pull_request_handler.hook_data["action"] = "labeled"
        pull_request_handler.hook_data["label"] = {"name": NEEDS_REBASE_LABEL_STR}

        with patch.object(pull_request_handler, "check_if_can_be_merged", new=AsyncMock()) as mock_check_merge:
            await pull_request_handler.process_pull_request_webhook_data(mock_pull_request)
            mock_check_merge.assert_awaited_once_with(pull_request=mock_pull_request)

    @pytest.mark.asyncio
    async def test_unlabeled_needs_rebase_rechecks_merge_readiness(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test that removing needs-rebase recomputes merge readiness, so the check can go green again."""
        pull_request_handler.hook_data["action"] = "unlabeled"
        pull_request_handler.hook_data["label"] = {"name": NEEDS_REBASE_LABEL_STR}

        with patch.object(pull_request_handler, "check_if_can_be_merged", new=AsyncMock()) as mock_check_merge:
            await pull_request_handler.process_pull_request_webhook_data(mock_pull_request)
            mock_check_merge.assert_awaited_once_with(pull_request=mock_pull_request)

    @pytest.mark.asyncio
    async def test_labeled_has_conflicts_rechecks_merge_readiness(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test that adding has-conflicts recomputes merge readiness."""
        pull_request_handler.hook_data["action"] = "labeled"
        pull_request_handler.hook_data["label"] = {"name": HAS_CONFLICTS_LABEL_STR}

        with patch.object(pull_request_handler, "check_if_can_be_merged", new=AsyncMock()) as mock_check_merge:
            await pull_request_handler.process_pull_request_webhook_data(mock_pull_request)
            mock_check_merge.assert_awaited_once_with(pull_request=mock_pull_request)

    @pytest.mark.asyncio
    async def test_labeled_unrelated_label_does_not_recheck_merge_readiness(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test that an unrelated label does not trigger a merge readiness recomputation."""
        pull_request_handler.hook_data["action"] = "labeled"
        pull_request_handler.hook_data["label"] = {"name": "size/M"}

        with patch.object(pull_request_handler, "check_if_can_be_merged", new=AsyncMock()) as mock_check_merge:
            await pull_request_handler.process_pull_request_webhook_data(mock_pull_request)
            mock_check_merge.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_process_pull_request_webhook_data_unlabeled_verified(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test processing pull request webhook data when verified label is removed."""
        pull_request_handler.hook_data["action"] = "unlabeled"
        pull_request_handler.hook_data["label"] = {"name": VERIFIED_LABEL_STR}

        with patch.object(pull_request_handler, "check_if_can_be_merged") as mock_check_merge:
            with patch.object(pull_request_handler.check_run_handler, "set_check_queued") as mock_queued:
                await pull_request_handler.process_pull_request_webhook_data(mock_pull_request)
                mock_check_merge.assert_called_once_with(pull_request=mock_pull_request)
                mock_queued.assert_called_once_with(name=VERIFIED_LABEL_STR)

    @pytest.mark.asyncio
    async def test_set_wip_label_based_on_title_with_wip(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test setting WIP label when title contains WIP."""
        mock_pull_request.title = "WIP: Test PR"

        with patch.object(pull_request_handler.labels_handler, "_add_label") as mock_add_label:
            await pull_request_handler.set_wip_label_based_on_title(pull_request=mock_pull_request)
            mock_add_label.assert_called_once_with(pull_request=mock_pull_request, label=WIP_STR)

    @pytest.mark.asyncio
    async def test_set_wip_label_based_on_title_without_wip(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test removing WIP label when title doesn't contain WIP."""
        mock_pull_request.title = "Test PR"

        with patch.object(
            pull_request_handler.labels_handler, "_remove_label", new_callable=AsyncMock
        ) as mock_remove_label:
            await pull_request_handler.set_wip_label_based_on_title(pull_request=mock_pull_request)
            mock_remove_label.assert_called_once_with(pull_request=mock_pull_request, label=WIP_STR)

    def test_prepare_welcome_comment_auto_verified_user(self, pull_request_handler: PullRequestHandler) -> None:
        """Test preparing welcome comment for auto-verified user."""
        pull_request_handler.github_webhook.allow_merge_command = True
        pull_request_handler.github_webhook.merge_command_method = "squash"
        result = pull_request_handler._prepare_welcome_comment()
        assert "auto-verified user" in result
        assert "Issue Creation" in result
        assert (
            "* `/automerge` - Enable automatic merging when all requirements are met "
            "(effective maintainers and approvers only)"
        ) in result
        assert "* `/automerge cancel` - Remove automerge label (effective maintainers and approvers only)" in result
        assert (
            "(opt-in via `allow-merge-command`; effective maintainers, root approvers, or approvers of every "
            "matched dir — and `root-approvers: false` for all of them)"
        ) in result

    def test_prepare_welcome_comment_non_auto_verified_user(self, pull_request_handler: PullRequestHandler) -> None:
        """Test preparing welcome comment for non-auto-verified user."""
        pull_request_handler.github_webhook.parent_committer = "other-user"
        result = pull_request_handler._prepare_welcome_comment()
        assert "auto-verified user" not in result
        assert "Issue Creation" in result

    def test_prepare_welcome_comment_issue_creation_disabled(self, pull_request_handler: PullRequestHandler) -> None:
        """Test preparing welcome comment when issue creation is disabled."""
        pull_request_handler.github_webhook.create_issue_for_new_pr = False
        result = pull_request_handler._prepare_welcome_comment()
        assert "Disabled for this repository" in result

    def test_prepare_ai_features_section_no_features(self, pull_request_handler: PullRequestHandler) -> None:
        """Test AI features section is empty when no features are configured."""
        pull_request_handler.github_webhook.ai_features = None
        result = pull_request_handler._prepare_ai_features_welcome_section
        assert result == ""

    def test_prepare_ai_features_section_with_conventional_title(
        self, pull_request_handler: PullRequestHandler
    ) -> None:
        """Test AI features section shows conventional title when enabled."""
        pull_request_handler.github_webhook.ai_features = {
            "ai-provider": "claude",
            "ai-model": "claude-opus-4-6",
            "conventional-title": {"enabled": True, "mode": "fix"},
        }
        result = pull_request_handler._prepare_ai_features_welcome_section
        assert "AI Features" in result
        assert "Conventional Title" in result
        assert "Mode: `fix`" in result
        assert "(claude/claude-opus-4-6)" in result

    def test_prepare_ai_features_section_with_cherry_pick_ai(self, pull_request_handler: PullRequestHandler) -> None:
        """Test AI features section shows cherry-pick conflict resolution when enabled."""
        pull_request_handler.github_webhook.ai_features = {
            "ai-provider": "gemini",
            "ai-model": "gemini-2.5-pro",
            "resolve-cherry-pick-conflicts-with-ai": {"enabled": True},
        }
        result = pull_request_handler._prepare_ai_features_welcome_section
        assert "Cherry-Pick Conflict Resolution" in result
        assert "Enabled" in result
        assert "(gemini/gemini-2.5-pro)" in result

    def test_prepare_ai_features_section_with_test_oracle(self, pull_request_handler: PullRequestHandler) -> None:
        """Test AI features section shows test oracle when configured."""

        def _get_value_side_effect(key: str, **_kwargs: object) -> dict[str, Any] | None:
            if key == "test-oracle":
                return {
                    "ai-provider": "claude",
                    "ai-model": "sonnet",
                    "triggers": ["approved", "pr-opened"],
                }
            return None

        pull_request_handler.github_webhook.config.get_value = Mock(side_effect=_get_value_side_effect)
        result = pull_request_handler._prepare_ai_features_welcome_section
        assert "Test Oracle" in result
        assert "`approved`" in result
        assert "`pr-opened`" in result
        assert "(claude/sonnet)" in result
        assert "/test-oracle" in result

    def test_prepare_ai_features_section_all_features(self, pull_request_handler: PullRequestHandler) -> None:
        """Test AI features section shows all features when all are configured."""
        pull_request_handler.github_webhook.ai_features = {
            "ai-provider": "claude",
            "ai-model": "claude-opus-4-6",
            "conventional-title": {"enabled": True, "mode": "suggest"},
            "resolve-cherry-pick-conflicts-with-ai": {"enabled": True},
        }

        def _get_value_side_effect(key: str, **_kwargs: object) -> dict[str, Any] | None:
            if key == "test-oracle":
                return {
                    "ai-provider": "gemini",
                    "ai-model": "gemini-2.5-pro",
                    "triggers": ["approved"],
                }
            return None

        pull_request_handler.github_webhook.config.get_value = Mock(side_effect=_get_value_side_effect)
        result = pull_request_handler._prepare_ai_features_welcome_section
        assert "Conventional Title" in result
        assert "Cherry-Pick Conflict Resolution" in result
        assert "Test Oracle" in result
        assert "/test-oracle" in result

    def test_prepare_ai_features_section_disabled_features(self, pull_request_handler: PullRequestHandler) -> None:
        """Test AI features section is empty when features exist but are disabled."""
        pull_request_handler.github_webhook.ai_features = {
            "ai-provider": "claude",
            "ai-model": "claude-opus-4-6",
            "conventional-title": {"enabled": False},
            "resolve-cherry-pick-conflicts-with-ai": {"enabled": False},
        }
        result = pull_request_handler._prepare_ai_features_welcome_section
        assert result == ""

    def test_prepare_owners_welcome_comment(self, pull_request_handler: PullRequestHandler) -> None:
        """Test preparing owners welcome comment."""
        result = pull_request_handler._prepare_owners_welcome_comment()
        assert "Approvers" in result
        assert "approver1" in result
        assert "approver2" in result

    def test_prepare_retest_welcome_comment(self, pull_request_handler: PullRequestHandler) -> None:
        """Test preparing retest welcome comment."""
        result = pull_request_handler._prepare_retest_welcome_comment
        assert TOX_STR in result
        assert "pre-commit" in result

    def test_prepare_merge_requirements_all_enabled(self, pull_request_handler: PullRequestHandler) -> None:
        """Test merge requirements when all features are enabled."""
        pull_request_handler.labels_handler.is_label_enabled = Mock(return_value=True)
        pull_request_handler.github_webhook.minimum_lgtm = 2
        pull_request_handler.github_webhook.verified_job = True
        result = pull_request_handler._prepare_merge_requirements
        assert "1. **Approval**" in result
        assert "2. **LGTM Count**: Minimum 2" in result
        assert "3. **Status Checks**" in result
        assert (
            "4. **No Blockers**: No wip, hold, has-conflicts labels and PR must be mergeable (no conflicts)" in result
        )
        assert "5. **Verified**" in result

    def test_prepare_merge_requirements_lgtm_zero(self, pull_request_handler: PullRequestHandler) -> None:
        """Test merge requirements when minimum_lgtm is 0 (LGTM line omitted)."""
        pull_request_handler.labels_handler.is_label_enabled = Mock(return_value=True)
        pull_request_handler.github_webhook.minimum_lgtm = 0
        pull_request_handler.github_webhook.verified_job = True
        result = pull_request_handler._prepare_merge_requirements
        assert "LGTM Count" not in result
        assert "1. **Approval**" in result
        assert "2. **Status Checks**" in result
        assert "3. **No Blockers**" in result
        assert "4. **Verified**" in result

    def test_prepare_merge_requirements_verified_disabled(self, pull_request_handler: PullRequestHandler) -> None:
        """Test merge requirements when verified_job is disabled."""
        pull_request_handler.labels_handler.is_label_enabled = Mock(return_value=True)
        pull_request_handler.github_webhook.minimum_lgtm = 1
        pull_request_handler.github_webhook.verified_job = False
        result = pull_request_handler._prepare_merge_requirements
        assert "Verified" not in result
        assert "1. **Approval**" in result
        assert "2. **LGTM Count**" in result
        assert "3. **Status Checks**" in result
        assert "4. **No Blockers**" in result

    def test_prepare_merge_requirements_wip_disabled(self, pull_request_handler: PullRequestHandler) -> None:
        """Test merge requirements blockers when wip is disabled."""
        pull_request_handler.labels_handler.is_label_enabled = Mock(side_effect=lambda label: label != WIP_STR)
        pull_request_handler.github_webhook.minimum_lgtm = 1
        pull_request_handler.github_webhook.verified_job = False
        result = pull_request_handler._prepare_merge_requirements
        assert "wip" not in result
        assert "hold" in result
        assert "has-conflicts" in result

    def test_prepare_merge_requirements_hold_disabled(self, pull_request_handler: PullRequestHandler) -> None:
        """Test merge requirements blockers when hold is disabled."""
        pull_request_handler.labels_handler.is_label_enabled = Mock(side_effect=lambda label: label != HOLD_LABEL_STR)
        pull_request_handler.github_webhook.minimum_lgtm = 1
        pull_request_handler.github_webhook.verified_job = False
        result = pull_request_handler._prepare_merge_requirements
        assert "wip" in result
        assert "hold" not in result
        assert "has-conflicts" in result

    def test_prepare_merge_requirements_both_blockers_disabled(self, pull_request_handler: PullRequestHandler) -> None:
        """Test merge requirements blockers when both wip and hold are disabled."""
        pull_request_handler.labels_handler.is_label_enabled = Mock(
            side_effect=lambda label: label not in (WIP_STR, HOLD_LABEL_STR)
        )
        pull_request_handler.github_webhook.minimum_lgtm = 0
        pull_request_handler.github_webhook.verified_job = False
        result = pull_request_handler._prepare_merge_requirements
        assert "wip" not in result
        assert "hold" not in result
        assert "has-conflicts" in result
        assert "No has-conflicts labels and PR must be mergeable (no conflicts)" in result

    def test_prepare_merge_requirements_minimal(self, pull_request_handler: PullRequestHandler) -> None:
        """Test merge requirements with minimum features (no LGTM, no verified)."""
        pull_request_handler.labels_handler.is_label_enabled = Mock(
            side_effect=lambda label: label not in (WIP_STR, HOLD_LABEL_STR)
        )
        pull_request_handler.github_webhook.minimum_lgtm = 0
        pull_request_handler.github_webhook.verified_job = False
        result = pull_request_handler._prepare_merge_requirements
        assert "LGTM Count" not in result
        assert "Verified" not in result
        # Should have exactly 3 items numbered 1-3
        assert "1. **Approval**" in result
        assert "2. **Status Checks**" in result
        assert "3. **No Blockers**" in result

    @pytest.mark.asyncio
    async def test_label_all_opened_pull_requests_merge_state_after_merged(
        self, pull_request_handler: PullRequestHandler
    ) -> None:
        """Test labeling all opened pull requests merge state after merged."""
        mock_pr1 = Mock()
        mock_pr2 = Mock()
        mock_pr1.number = 1
        mock_pr2.number = 2

        with patch.object(pull_request_handler.repository, "get_pulls", return_value=[mock_pr1, mock_pr2]):
            with patch.object(
                pull_request_handler, "label_pull_request_by_merge_state", new=AsyncMock(return_value=False)
            ) as mock_label:
                with patch.object(pull_request_handler, "check_if_can_be_merged", new=AsyncMock()) as mock_check:
                    with patch("asyncio.sleep", new=AsyncMock()):
                        await pull_request_handler.label_all_opened_pull_requests_merge_state_after_merged()
                        mock_label.assert_any_await(pull_request=mock_pr1, add_only=True)
                        mock_label.assert_any_await(pull_request=mock_pr2, add_only=True)
                        assert mock_label.await_count == 2
                        # Nothing fell behind, so no merge eligibility re-evaluation is needed
                        mock_check.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_label_all_opened_pull_requests_rechecks_merge_when_pr_becomes_needs_rebase(
        self, pull_request_handler: PullRequestHandler
    ) -> None:
        """Test that a PR that just became needs-rebase gets its merge eligibility re-evaluated.

        The merge that triggered this pass moved the base branch forward, so a can-be-merged that was
        green before the merge no longer reflects the current state.
        """
        became_behind = Mock()
        became_behind.number = 7
        stayed_current = Mock()
        stayed_current.number = 8

        with patch.object(pull_request_handler.repository, "get_pulls", return_value=[became_behind, stayed_current]):
            with patch.object(
                pull_request_handler,
                "label_pull_request_by_merge_state",
                new=AsyncMock(side_effect=[True, False]),
            ):
                with patch.object(pull_request_handler, "check_if_can_be_merged", new=AsyncMock()) as mock_check:
                    with patch("asyncio.sleep", new=AsyncMock()):
                        await pull_request_handler.label_all_opened_pull_requests_merge_state_after_merged()
                        mock_check.assert_awaited_once_with(pull_request=became_behind)

    @pytest.mark.asyncio
    async def test_post_merge_recheck_runs_against_open_pull_request_head(
        self, pull_request_handler: PullRequestHandler
    ) -> None:
        """Test that a post-merge recheck reads and writes the open PR's head commit, not the merged one.

        During a merged event github_webhook.last_commit belongs to the PR that was just merged.
        Without rebinding it, the recheck would read another PR's statuses and publish the verdict
        onto the merged PR's commit. The real merge check runs here - mocking it would hide exactly
        this mismatch.
        """
        created_check_runs: list[dict[str, Any]] = []
        statuses_read: list[str] = []

        def _record_check_run(**kwargs: Any) -> Mock:
            created_check_runs.append(kwargs)
            return Mock()

        def _status_reader(sha: str) -> Any:
            def _get_statuses() -> list[Mock]:
                statuses_read.append(sha)
                return []

            return _get_statuses

        open_pr = Mock()
        open_pr.number = 7
        open_pr.base.ref = "main"

        merged_event_commit = Mock(
            sha="merged-sha",
            get_check_runs=Mock(return_value=[]),
            get_statuses=Mock(side_effect=_status_reader("merged-sha")),
        )
        open_pr_head = Mock(
            sha="open-pr-sha",
            get_check_runs=Mock(return_value=[]),
            get_statuses=Mock(side_effect=_status_reader("open-pr-sha")),
        )
        open_pr.get_commits.return_value = [open_pr_head]
        open_pr.head.sha = "open-pr-sha"
        pull_request_handler.repository.get_commit = Mock(return_value=open_pr_head)

        pull_request_handler.github_webhook.last_commit = merged_event_commit
        # Mock(spec=GithubWebhook) has no repository_by_github_app (set in __init__), so assign it
        pull_request_handler.github_webhook.repository_by_github_app = Mock(create_check_run=_record_check_run)
        # The fixture replaces check_run_handler with a Mock, which would swallow the very check-run
        # writes this test exists to assert, so use a real one bound to the same webhook
        pull_request_handler.check_run_handler = CheckRunHandler(
            github_webhook=pull_request_handler.github_webhook,
            owners_file_handler=pull_request_handler.owners_file_handler,
        )

        with (
            patch.object(pull_request_handler.repository, "get_pulls", return_value=[open_pr]),
            patch.object(pull_request_handler, "label_pull_request_by_merge_state", new=AsyncMock(return_value=True)),
            patch("asyncio.to_thread", new=_inline_to_thread),
            patch("asyncio.sleep", new=AsyncMock()),
            patch.object(pull_request_handler.github_webhook, "required_conversation_resolution", False),
            patch.object(
                pull_request_handler, "skip_if_pull_request_already_merged", new=AsyncMock(return_value=False)
            ),
            patch.object(pull_request_handler, "_check_if_pr_approved", new=AsyncMock(return_value="")),
            patch.object(pull_request_handler, "_check_labels_for_can_be_merged", return_value=""),
            patch.object(pull_request_handler.labels_handler, "wip_or_hold_labels_exists", return_value=""),
            patch.object(
                pull_request_handler.labels_handler, "pull_request_labels_names", new=AsyncMock(return_value=[])
            ),
            patch.object(pull_request_handler.labels_handler, "_add_label", new=AsyncMock()),
            patch.object(
                pull_request_handler.check_run_handler,
                "required_check_in_progress",
                new=AsyncMock(return_value=("", [])),
            ),
            patch.object(
                pull_request_handler.check_run_handler,
                "required_check_failed_or_no_status",
                new=AsyncMock(return_value=""),
            ),
            patch.object(
                pull_request_handler.check_run_handler,
                "branch_protection_requires_up_to_date",
                new=AsyncMock(return_value=True),
            ),
            patch.object(
                pull_request_handler,
                "_compare_branches",
                new=AsyncMock(return_value={"behind_by": 2, "status": "behind"}),
            ),
        ):
            await pull_request_handler.label_all_opened_pull_requests_merge_state_after_merged()

        assert statuses_read, "the real merge check should have read commit statuses"
        assert "merged-sha" not in statuses_read, "the merged PR's commit must not be read during another PR's recheck"
        assert set(statuses_read) == {"open-pr-sha"}
        assert created_check_runs, "the real merge check should have written check runs"
        assert {run["head_sha"] for run in created_check_runs} == {"open-pr-sha"}
        # The head commit is fetched by SHA, not by listing the PR's whole commit history
        pull_request_handler.repository.get_commit.assert_called_once_with("open-pr-sha")
        open_pr.get_commits.assert_not_called()
        # The merged event's own commit must be restored for whatever runs after this pass
        assert pull_request_handler.github_webhook.last_commit is merged_event_commit

    @pytest.mark.asyncio
    async def test_post_merge_recheck_failure_does_not_abort_remaining_pull_requests(
        self, pull_request_handler: PullRequestHandler
    ) -> None:
        """Test that one failing recheck is logged and the pass continues with later pull requests."""
        failing_pr = Mock()
        failing_pr.number = 7
        failing_pr.head.sha = "failing-sha"
        later_pr = Mock()
        later_pr.number = 8
        later_pr.head.sha = "later-sha"
        later_head = Mock()

        merged_event_commit = Mock(sha="merged-sha")

        with (
            patch.object(pull_request_handler.repository, "get_pulls", return_value=[failing_pr, later_pr]),
            patch.object(pull_request_handler, "label_pull_request_by_merge_state", new=AsyncMock(return_value=True)),
            patch.object(
                pull_request_handler.repository,
                "get_commit",
                side_effect=[GithubException(404, "Not Found", None), later_head],
            ),
            patch.object(pull_request_handler, "check_if_can_be_merged", new=AsyncMock()) as mock_check,
            patch.object(pull_request_handler.logger, "exception") as mock_exception,
            patch("asyncio.to_thread", new=_inline_to_thread),
            patch("asyncio.sleep", new=AsyncMock()),
        ):
            pull_request_handler.github_webhook.last_commit = merged_event_commit
            await pull_request_handler.label_all_opened_pull_requests_merge_state_after_merged()

        mock_exception.assert_called_once()
        # The later pull request was still labeled and rechecked
        mock_check.assert_awaited_once_with(pull_request=later_pr)
        # And the merged event's commit is bound again, not the failing PR's head
        assert pull_request_handler.github_webhook.last_commit is merged_event_commit

    @pytest.mark.asyncio
    async def test_post_merge_label_failure_does_not_abort_remaining_pull_requests(
        self, pull_request_handler: PullRequestHandler
    ) -> None:
        """Test that a failing label update is logged and later pull requests are still rechecked.

        label_pull_request_by_merge_state is the first GitHub call of the loop, so a failure there used
        to escape the per-pull-request guard and leave every later pull request with a stale
        can-be-merged - exactly the state the merge that triggered this pass invalidated.
        """
        failing_pr = Mock()
        failing_pr.number = 7
        later_pr = Mock()
        later_pr.number = 8
        merged_event_commit = Mock(sha="merged-sha")

        async def _label(pull_request: Mock, add_only: bool = False) -> bool:
            if pull_request is failing_pr:
                raise GithubException(404, "Not Found", None)
            return True

        with (
            patch.object(pull_request_handler.repository, "get_pulls", return_value=[failing_pr, later_pr]),
            patch.object(
                pull_request_handler,
                "label_pull_request_by_merge_state",
                new=AsyncMock(side_effect=_label),
            ),
            patch.object(pull_request_handler, "_check_can_be_merged_on_own_head", new=AsyncMock()) as mock_recheck,
            patch.object(pull_request_handler.logger, "exception") as mock_exception,
            patch("asyncio.to_thread", new=_inline_to_thread),
            patch("asyncio.sleep", new=AsyncMock()),
        ):
            pull_request_handler.github_webhook.last_commit = merged_event_commit
            await pull_request_handler.label_all_opened_pull_requests_merge_state_after_merged()

        mock_exception.assert_called_once()
        # The later pull request was still labeled and rechecked
        mock_recheck.assert_awaited_once_with(pull_request=later_pr)
        # And the merged event's commit is bound again after the failed label update
        assert pull_request_handler.github_webhook.last_commit is merged_event_commit

    @pytest.mark.asyncio
    async def test_failed_post_merge_recheck_is_recovered_by_the_needs_rebase_label_event(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test that a PR left unrechecked by a failed recheck is recovered by its label event.

        The post-merge pass could not evaluate merge readiness for this PR. The needs-rebase label
        it added emits a labeled event, and that event is what recomputes merge readiness with the
        PR's own head commit - so the failure cannot leave a green can-be-merged standing.
        """
        mock_pull_request.head.sha = "pr-head-sha"
        pull_request_handler.repository.get_commit = Mock(side_effect=GithubException(404, "Not Found", None))

        with (
            patch.object(pull_request_handler.repository, "get_pulls", return_value=[mock_pull_request]),
            patch.object(pull_request_handler, "label_pull_request_by_merge_state", new=AsyncMock(return_value=True)),
            patch.object(pull_request_handler, "check_if_can_be_merged", new=AsyncMock()) as mock_check,
            patch.object(pull_request_handler.logger, "exception"),
            patch("asyncio.to_thread", new=_inline_to_thread),
            patch("asyncio.sleep", new=AsyncMock()),
        ):
            await pull_request_handler.label_all_opened_pull_requests_merge_state_after_merged()
            # The in-pass recheck could not run
            mock_check.assert_not_awaited()

            # The labeled event the pass triggered is what recomputes merge readiness
            pull_request_handler.hook_data["action"] = "labeled"
            pull_request_handler.hook_data["label"] = {"name": NEEDS_REBASE_LABEL_STR}
            pull_request_handler.repository.get_commit = Mock(return_value=Mock(sha="pr-head-sha"))
            await pull_request_handler.process_pull_request_webhook_data(mock_pull_request)

            mock_check.assert_awaited_once_with(pull_request=mock_pull_request)

    @pytest.mark.asyncio
    async def test_label_pull_request_by_merge_state_reports_new_needs_rebase(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test that adding the needs-rebase label is reported back to the caller."""
        with (
            patch.object(
                pull_request_handler.labels_handler,
                "pull_request_labels_names",
                new=AsyncMock(return_value=[]),
            ),
            patch.object(pull_request_handler.labels_handler, "_add_label", new=AsyncMock()) as mock_add,
            patch.object(pull_request_handler, "_get_definitive_mergeable", new=AsyncMock(return_value=True)),
            patch.object(
                pull_request_handler,
                "_compare_branches",
                new=AsyncMock(return_value={"behind_by": 2, "status": "behind"}),
            ),
        ):
            became_needs_rebase = await pull_request_handler.label_pull_request_by_merge_state(
                pull_request=mock_pull_request
            )

        assert became_needs_rebase is True
        mock_add.assert_awaited_once_with(pull_request=mock_pull_request, label=NEEDS_REBASE_LABEL_STR)

    @pytest.mark.asyncio
    async def test_label_pull_request_by_merge_state_reports_no_change_when_up_to_date(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test that an up-to-date PR does not report a needs-rebase transition."""
        with (
            patch.object(
                pull_request_handler.labels_handler,
                "pull_request_labels_names",
                new=AsyncMock(return_value=[]),
            ),
            patch.object(pull_request_handler.labels_handler, "_add_label", new=AsyncMock()),
            patch.object(pull_request_handler, "_get_definitive_mergeable", new=AsyncMock(return_value=True)),
            patch.object(
                pull_request_handler,
                "_compare_branches",
                new=AsyncMock(return_value={"behind_by": 0, "status": "ahead"}),
            ),
        ):
            became_needs_rebase = await pull_request_handler.label_pull_request_by_merge_state(
                pull_request=mock_pull_request
            )

        assert became_needs_rebase is False

    @pytest.mark.asyncio
    async def test_delete_remote_tag_for_merged_or_closed_pr_with_tag(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        mock_pull_request.title = "Test PR"
        mock_pull_request.number = 123
        with (
            patch.object(pull_request_handler.github_webhook, "build_and_push_container", True),
            patch.object(
                pull_request_handler.github_webhook,
                "container_repository_and_tag",
                return_value="docker.io/org/repo:pr-123",
            ),
            patch.object(pull_request_handler.github_webhook, "container_repository", "docker.io/org/repo"),
            patch.object(pull_request_handler.github_webhook, "container_repository_username", "test"),
            patch.object(pull_request_handler.github_webhook, "container_repository_password", "test"),
            patch.object(
                pull_request_handler.runner_handler,
                "run_podman_command",
                new=AsyncMock(side_effect=[(True, "", ""), (True, "tag exists", ""), (True, "", ""), (True, "", "")]),
            ),
            patch.object(mock_pull_request, "create_issue_comment", new=Mock()),
        ):
            await pull_request_handler.delete_remote_tag_for_merged_or_closed_pr(pull_request=mock_pull_request)
            # The method uses runner_handler.run_podman_command, not repository.delete_tag

    @pytest.mark.asyncio
    async def test_close_issue_for_merged_or_closed_pr_with_issue(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        mock_pull_request.title = "Test PR"
        mock_pull_request.number = 123
        with patch.object(pull_request_handler.repository, "get_issues", return_value=[]) as mock_get_issues:
            mock_issue = Mock()
            mock_issue.title = "PR #123: Test PR"
            mock_issue.number = 456
            mock_issue.body = "[Auto generated]\nNumber: [#123]"
            mock_issue.edit = Mock()
            mock_get_issues.return_value = [mock_issue]
            await pull_request_handler.close_issue_for_merged_or_closed_pr(
                pull_request=mock_pull_request, hook_action="closed"
            )
            mock_issue.edit.assert_called_once_with(state="closed")

    @pytest.mark.asyncio
    async def test_process_opened_or_synchronize_pull_request_skips_ci_for_new_conflict(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        with (
            patch.object(pull_request_handler, "_pull_request_has_conflicts", new=AsyncMock(return_value=True)),
            patch.object(
                pull_request_handler.labels_handler,
                "pull_request_labels_names",
                new=AsyncMock(return_value=[]),
            ),
            patch.object(
                pull_request_handler.labels_handler, "_add_label", new=AsyncMock(return_value=True)
            ) as mock_add_label,
            patch.object(
                pull_request_handler, "remove_labels_when_pull_request_sync", new=AsyncMock()
            ) as mock_remove_review_labels,
        ):
            skipped = await pull_request_handler.process_opened_or_synchronize_pull_request(
                pull_request=mock_pull_request
            )

        assert skipped is True
        mock_add_label.assert_awaited_once_with(pull_request=mock_pull_request, label=HAS_CONFLICTS_LABEL_STR)
        comment_body = mock_pull_request.create_issue_comment.call_args.kwargs["body"]
        assert CONFLICT_COMMENT_MARKER in comment_body
        mock_remove_review_labels.assert_awaited_once_with(pull_request=mock_pull_request)
        pull_request_handler.check_run_handler.set_check_queued.assert_not_awaited()
        pull_request_handler.runner_handler.run_tox.assert_not_awaited()
        pull_request_handler.owners_file_handler.assign_reviewers.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_conflicted_workflow_posts_notification_despite_trusted_marker_without_listing_comments(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        mock_pull_request.get_issue_comments.side_effect = AssertionError("comments must not be listed")

        with (
            patch.object(pull_request_handler, "_pull_request_has_conflicts", new=AsyncMock(return_value=True)),
            patch.object(
                pull_request_handler.labels_handler,
                "pull_request_labels_names",
                new=AsyncMock(return_value=[HAS_CONFLICTS_LABEL_STR]),
            ),
            patch.object(pull_request_handler, "remove_labels_when_pull_request_sync", new=AsyncMock()),
        ):
            skipped = await pull_request_handler.process_opened_or_synchronize_pull_request(
                pull_request=mock_pull_request
            )

        assert skipped is True
        mock_pull_request.create_issue_comment.assert_called_once()
        assert CONFLICT_COMMENT_MARKER in mock_pull_request.create_issue_comment.call_args.kwargs["body"]
        mock_pull_request.get_issue_comments.assert_not_called()

    @pytest.mark.asyncio
    async def test_conflicting_non_clean_synchronize_removes_review_labels_once(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        pull_request_handler.hook_data["action"] = "synchronize"

        with (
            patch.object(pull_request_handler, "_is_clean_rebase", new=AsyncMock(return_value=False)),
            patch.object(pull_request_handler, "_pull_request_has_conflicts", new=AsyncMock(return_value=True)),
            patch.object(
                pull_request_handler.labels_handler,
                "pull_request_labels_names",
                new=AsyncMock(return_value=[HAS_CONFLICTS_LABEL_STR]),
            ),
            patch.object(
                pull_request_handler, "remove_labels_when_pull_request_sync", new=AsyncMock()
            ) as mock_remove_review_labels,
        ):
            await pull_request_handler.process_pull_request_webhook_data(mock_pull_request)

        mock_remove_review_labels.assert_awaited_once_with(pull_request=mock_pull_request)

    @pytest.mark.asyncio
    async def test_process_opened_or_synchronize_pull_request_posts_despite_trusted_conflict_comment(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        mock_pull_request.get_issue_comments.side_effect = AssertionError("comments must not be listed")

        with (
            patch.object(pull_request_handler, "_pull_request_has_conflicts", new=AsyncMock(return_value=True)),
            patch.object(
                pull_request_handler.labels_handler,
                "pull_request_labels_names",
                new=AsyncMock(return_value=[HAS_CONFLICTS_LABEL_STR]),
            ),
            patch.object(
                pull_request_handler, "remove_labels_when_pull_request_sync", new=AsyncMock()
            ) as mock_remove_review_labels,
        ):
            skipped = await pull_request_handler.process_opened_or_synchronize_pull_request(
                pull_request=mock_pull_request
            )

        assert skipped is True
        pull_request_handler.labels_handler._add_label.assert_not_awaited()
        mock_pull_request.create_issue_comment.assert_called_once()
        assert CONFLICT_COMMENT_MARKER in mock_pull_request.create_issue_comment.call_args.kwargs["body"]
        mock_pull_request.get_issue_comments.assert_not_called()
        mock_remove_review_labels.assert_awaited_once_with(pull_request=mock_pull_request)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("trusted_committers", "app_bot_login"),
        [
            (["github-webhook[bot]"], "github-webhook[bot]"),
            ([], ""),
        ],
        ids=["configured-trusted-identities", "no-trusted-identities"],
    )
    async def test_untrusted_conflict_marker_does_not_suppress_authoritative_comment(
        self,
        pull_request_handler: PullRequestHandler,
        mock_pull_request: Mock,
        trusted_committers: list[str],
        app_bot_login: str,
    ) -> None:
        pull_request_handler.github_webhook.security_trusted_committers = trusted_committers
        pull_request_handler.github_webhook.app_bot_login = app_bot_login
        mock_pull_request.get_issue_comments.return_value = [
            Mock(body=f"Spoofed marker\n{CONFLICT_COMMENT_MARKER}", user=Mock(login="untrusted-user"))
        ]

        with (
            patch.object(pull_request_handler, "_pull_request_has_conflicts", new=AsyncMock(return_value=True)),
            patch.object(
                pull_request_handler.labels_handler,
                "pull_request_labels_names",
                new=AsyncMock(return_value=[HAS_CONFLICTS_LABEL_STR]),
            ),
            patch.object(pull_request_handler, "remove_labels_when_pull_request_sync", new=AsyncMock()),
        ):
            skipped = await pull_request_handler.process_opened_or_synchronize_pull_request(
                pull_request=mock_pull_request
            )

        assert skipped is True
        comment_body = mock_pull_request.create_issue_comment.call_args.kwargs["body"]
        assert CONFLICT_COMMENT_MARKER in comment_body

    @pytest.mark.asyncio
    async def test_existing_conflict_label_without_marker_still_gets_comment(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        pull_request_handler.github_webhook.security_trusted_committers = ["github-webhook[bot]"]
        pull_request_handler.github_webhook.app_bot_login = "github-webhook[bot]"
        mock_pull_request.get_issue_comments.return_value = [
            Mock(body="A different bot comment", user=Mock(login="github-webhook[bot]"))
        ]

        with (
            patch.object(pull_request_handler, "_pull_request_has_conflicts", new=AsyncMock(return_value=True)),
            patch.object(
                pull_request_handler.labels_handler,
                "pull_request_labels_names",
                new=AsyncMock(return_value=[HAS_CONFLICTS_LABEL_STR]),
            ),
            patch.object(pull_request_handler, "remove_labels_when_pull_request_sync", new=AsyncMock()),
        ):
            skipped = await pull_request_handler.process_opened_or_synchronize_pull_request(
                pull_request=mock_pull_request
            )

        assert skipped is True
        pull_request_handler.labels_handler._add_label.assert_not_awaited()
        comment_body = mock_pull_request.create_issue_comment.call_args.kwargs["body"]
        assert CONFLICT_COMMENT_MARKER in comment_body

    @pytest.mark.asyncio
    async def test_process_opened_or_synchronize_pull_request_comments_when_conflict_label_is_disabled(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        with (
            patch.object(pull_request_handler, "_pull_request_has_conflicts", new=AsyncMock(return_value=True)),
            patch.object(
                pull_request_handler.labels_handler,
                "pull_request_labels_names",
                new=AsyncMock(return_value=[]),
            ),
            patch.object(
                pull_request_handler.labels_handler, "_add_label", new=AsyncMock(return_value=False)
            ) as mock_add_label,
            patch.object(
                pull_request_handler, "remove_labels_when_pull_request_sync", new=AsyncMock()
            ) as mock_remove_review_labels,
        ):
            skipped = await pull_request_handler.process_opened_or_synchronize_pull_request(
                pull_request=mock_pull_request
            )

        assert skipped is True
        mock_add_label.assert_awaited_once_with(pull_request=mock_pull_request, label=HAS_CONFLICTS_LABEL_STR)
        comment_body = mock_pull_request.create_issue_comment.call_args.kwargs["body"]
        assert CONFLICT_COMMENT_MARKER in comment_body
        mock_remove_review_labels.assert_awaited_once_with(pull_request=mock_pull_request)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure_point", ["label", "comment"])
    async def test_conflict_notification_failure_does_not_skip_cleanup(
        self,
        pull_request_handler: PullRequestHandler,
        mock_pull_request: Mock,
        failure_point: str,
    ) -> None:
        add_label = AsyncMock()
        create_comment = Mock()
        if failure_point == "label":
            add_label.side_effect = RuntimeError("label failed")
        else:
            create_comment.side_effect = RuntimeError("comment failed")
        mock_pull_request.create_issue_comment = create_comment
        pull_request_handler.ctx = Mock()

        with (
            patch.object(pull_request_handler, "_pull_request_has_conflicts", new=AsyncMock(return_value=True)),
            patch.object(
                pull_request_handler.labels_handler,
                "pull_request_labels_names",
                new=AsyncMock(return_value=[]),
            ),
            patch.object(pull_request_handler.labels_handler, "_add_label", new=add_label),
            patch.object(
                pull_request_handler, "remove_labels_when_pull_request_sync", new=AsyncMock()
            ) as mock_remove_review_labels,
        ):
            skipped = await pull_request_handler.process_opened_or_synchronize_pull_request(
                pull_request=mock_pull_request
            )

        assert skipped is True
        mock_remove_review_labels.assert_awaited_once_with(pull_request=mock_pull_request)
        pull_request_handler.ctx.complete_step.assert_called_once_with(
            "pr_workflow_setup", skipped_due_to_conflicts=True
        )
        pull_request_handler.logger.exception.assert_called_once()

    @pytest.mark.asyncio
    async def test_opened_workflow_cancellation_is_reraised_without_scheduling_test_oracle(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        pull_request_handler.hook_data["action"] = "opened"

        with (
            patch.object(pull_request_handler, "create_issue_for_new_pull_request", new=AsyncMock()),
            patch.object(pull_request_handler, "set_wip_label_based_on_title", new=AsyncMock()),
            patch.object(
                pull_request_handler,
                "process_opened_or_synchronize_pull_request",
                new=AsyncMock(side_effect=asyncio.CancelledError),
            ),
            patch.object(pull_request_handler, "set_pull_request_automerge", new=AsyncMock()),
            patch("webhook_server.libs.handlers.pull_request_handler.call_test_oracle") as mock_test_oracle,
            patch("asyncio.create_task") as mock_create_task,
        ):
            with pytest.raises(asyncio.CancelledError):
                await pull_request_handler.process_pull_request_webhook_data(mock_pull_request)

        mock_test_oracle.assert_not_called()
        mock_create_task.assert_not_called()

    @pytest.mark.asyncio
    async def test_synchronize_workflow_cancellation_is_reraised_without_scheduling_test_oracle(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        pull_request_handler.hook_data.update({
            "action": "synchronize",
            "before": "aaa1111111111111111111111111111111111",
            "after": "bbb2222222222222222222222222222222222",
        })

        with (
            patch.object(pull_request_handler, "_is_clean_rebase", new=AsyncMock(return_value=False)),
            patch.object(
                pull_request_handler,
                "process_opened_or_synchronize_pull_request",
                new=AsyncMock(side_effect=asyncio.CancelledError),
            ),
            patch.object(pull_request_handler, "remove_labels_when_pull_request_sync", new=AsyncMock()),
            patch("webhook_server.libs.handlers.pull_request_handler.call_test_oracle") as mock_test_oracle,
            patch("asyncio.create_task") as mock_create_task,
        ):
            with pytest.raises(asyncio.CancelledError):
                await pull_request_handler.process_pull_request_webhook_data(mock_pull_request)

        mock_test_oracle.assert_not_called()
        mock_create_task.assert_not_called()

    @pytest.mark.asyncio
    async def test_unknown_mergeability_does_not_schedule_opened_test_oracle(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        pull_request_handler.hook_data["action"] = "opened"

        with (
            patch.object(pull_request_handler, "create_issue_for_new_pull_request", new=AsyncMock()),
            patch.object(pull_request_handler, "set_wip_label_based_on_title", new=AsyncMock()),
            patch.object(pull_request_handler, "_get_definitive_mergeable", new=AsyncMock(return_value=None)),
            patch.object(pull_request_handler, "set_pull_request_automerge", new=AsyncMock()),
            patch(
                "webhook_server.libs.handlers.pull_request_handler.call_test_oracle",
                new_callable=AsyncMock,
            ) as mock_test_oracle,
            patch("asyncio.create_task") as mock_create_task,
        ):
            await pull_request_handler.process_pull_request_webhook_data(mock_pull_request)

        mock_test_oracle.assert_not_called()
        mock_create_task.assert_not_called()

    @pytest.mark.asyncio
    async def test_unknown_mergeability_does_not_schedule_synchronize_test_oracle(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        pull_request_handler.hook_data.update({
            "action": "synchronize",
            "before": "aaa1111111111111111111111111111111111111",
            "after": "bbb2222222222222222222222222222222222222",
        })

        with (
            patch.object(pull_request_handler, "_is_clean_rebase", new=AsyncMock(return_value=False)),
            patch.object(pull_request_handler, "_get_definitive_mergeable", new=AsyncMock(return_value=None)),
            patch.object(pull_request_handler, "remove_labels_when_pull_request_sync", new=AsyncMock()),
            patch(
                "webhook_server.libs.handlers.pull_request_handler.call_test_oracle",
                new_callable=AsyncMock,
            ) as mock_test_oracle,
            patch("asyncio.create_task") as mock_create_task,
        ):
            await pull_request_handler.process_pull_request_webhook_data(mock_pull_request)

        mock_test_oracle.assert_not_called()
        mock_create_task.assert_not_called()

    @pytest.mark.asyncio
    async def test_conflict_cleanup_failure_preserves_skip_and_does_not_schedule_opened_test_oracle(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        pull_request_handler.hook_data["action"] = "opened"

        with (
            patch.object(pull_request_handler, "create_issue_for_new_pull_request", new=AsyncMock()),
            patch.object(pull_request_handler, "set_wip_label_based_on_title", new=AsyncMock()),
            patch.object(pull_request_handler, "set_pull_request_automerge", new=AsyncMock()),
            patch.object(pull_request_handler, "_pull_request_has_conflicts", new=AsyncMock(return_value=True)),
            patch.object(
                pull_request_handler.labels_handler,
                "pull_request_labels_names",
                new=AsyncMock(return_value=[HAS_CONFLICTS_LABEL_STR]),
            ),
            patch.object(
                pull_request_handler,
                "remove_labels_when_pull_request_sync",
                new=AsyncMock(side_effect=RuntimeError("cleanup failed")),
            ),
            patch(
                "webhook_server.libs.handlers.pull_request_handler.call_test_oracle",
                new_callable=AsyncMock,
            ) as mock_test_oracle,
            patch("asyncio.create_task") as mock_create_task,
        ):
            await pull_request_handler.process_pull_request_webhook_data(mock_pull_request)

        mock_test_oracle.assert_not_called()
        mock_create_task.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "mergeability",
        [None, RuntimeError("GitHub unavailable")],
        ids=["unknown", "api-error"],
    )
    async def test_unknown_mergeability_is_explicit_and_skips_ci(
        self,
        pull_request_handler: PullRequestHandler,
        mock_pull_request: Mock,
        mergeability: bool | Exception | None,
    ) -> None:
        with (
            patch.object(
                pull_request_handler,
                "_get_definitive_mergeable",
                new=AsyncMock(side_effect=mergeability),
            ),
            patch.object(pull_request_handler, "_queue_pull_request_setup_tasks", new=AsyncMock()) as mock_setup,
            patch.object(pull_request_handler, "_run_pull_request_ci_tasks", new=AsyncMock()) as mock_ci,
        ):
            assert await pull_request_handler._pull_request_has_conflicts(pull_request=mock_pull_request) is None
            skipped = await pull_request_handler.process_opened_or_synchronize_pull_request(
                pull_request=mock_pull_request
            )

        assert skipped is True
        mock_setup.assert_not_awaited()
        mock_ci.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_workflow_passes_its_mergeability_snapshot_to_merge_state_labeling(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        with (
            patch.object(
                pull_request_handler, "_get_definitive_mergeable", new=AsyncMock(return_value=True)
            ) as mock_get,
            patch.object(
                pull_request_handler, "label_pull_request_by_merge_state", new=AsyncMock()
            ) as mock_label_merge_state,
            patch.object(pull_request_handler, "_process_verified_for_update_or_new_pull_request", new=AsyncMock()),
            patch.object(pull_request_handler, "add_pull_request_owner_as_assingee", new=AsyncMock()),
            patch.object(pull_request_handler.owners_file_handler, "assign_reviewers", new=AsyncMock()),
        ):
            await pull_request_handler.process_opened_or_synchronize_pull_request(pull_request=mock_pull_request)

        mock_get.assert_awaited_once_with(pull_request=mock_pull_request)
        mock_label_merge_state.assert_awaited_once_with(pull_request=mock_pull_request, mergeable=True)

    @pytest.mark.asyncio
    async def test_process_opened_or_synchronize_pull_request_runs_ci_without_conflicts(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        mock_pull_request.mergeable = True

        with (
            patch.object(
                pull_request_handler, "_process_verified_for_update_or_new_pull_request", new=AsyncMock()
            ) as mock_process_verified,
            patch.object(
                pull_request_handler, "add_pull_request_owner_as_assingee", new=AsyncMock()
            ) as mock_add_assignee,
            patch.object(pull_request_handler, "label_pull_request_by_merge_state", new=AsyncMock()) as mock_label,
            patch.object(pull_request_handler.owners_file_handler, "assign_reviewers", new=AsyncMock()),
        ):
            await pull_request_handler.process_opened_or_synchronize_pull_request(pull_request=mock_pull_request)

        mock_process_verified.assert_awaited_once_with(pull_request=mock_pull_request)
        mock_add_assignee.assert_awaited_once_with(pull_request=mock_pull_request)
        mock_label.assert_awaited_once_with(pull_request=mock_pull_request, mergeable=True)
        pull_request_handler.check_run_handler.set_check_queued.assert_any_await(name=CAN_BE_MERGED_STR)
        pull_request_handler.runner_handler.run_tox.assert_awaited_once_with(pull_request=mock_pull_request)
        mock_pull_request.create_issue_comment.assert_not_called()

    @pytest.mark.asyncio
    async def test_mergeability_api_failure_skips_ci_flow(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        with (
            patch(
                "webhook_server.libs.handlers.pull_request_handler.github_api_call",
                new=AsyncMock(side_effect=Exception("GitHub unavailable")),
            ),
            patch.object(pull_request_handler, "_process_verified_for_update_or_new_pull_request", new=AsyncMock()),
            patch.object(pull_request_handler, "add_pull_request_owner_as_assingee", new=AsyncMock()),
            patch.object(pull_request_handler, "label_pull_request_by_merge_state", new=AsyncMock()),
            patch.object(pull_request_handler.owners_file_handler, "assign_reviewers", new=AsyncMock()),
        ):
            has_conflicts = await pull_request_handler._pull_request_has_conflicts(pull_request=mock_pull_request)
            await pull_request_handler.process_opened_or_synchronize_pull_request(pull_request=mock_pull_request)

        assert has_conflicts is None
        pull_request_handler.logger.exception.assert_called_with(
            "[TEST] Failed to determine mergeable state; skipping CI"
        )
        pull_request_handler.check_run_handler.set_check_queued.assert_not_awaited()
        pull_request_handler.runner_handler.run_tox.assert_not_awaited()
        mock_pull_request.create_issue_comment.assert_not_called()

    @pytest.mark.asyncio
    async def test_get_definitive_mergeable_reraises_cancellation(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        mock_pull_request.mergeable = None
        pull_request_handler.repository.get_pull.return_value = Mock(mergeable=None)

        with patch("asyncio.sleep", new=AsyncMock(side_effect=asyncio.CancelledError)):
            with pytest.raises(asyncio.CancelledError):
                await pull_request_handler._get_definitive_mergeable(pull_request=mock_pull_request)

        pull_request_handler.repository.get_pull.assert_called_once_with(mock_pull_request.number)

    @pytest.mark.asyncio
    async def test_pull_request_has_conflicts_polls_until_definitive(
        self,
        pull_request_handler: PullRequestHandler,
        mock_pull_request: Mock,
        run_github_calls_inline: AsyncMock,
    ) -> None:
        mock_pull_request.mergeable = None
        pull_request_handler.repository.get_pull.side_effect = [Mock(mergeable=None), Mock(mergeable=False)]

        with patch("asyncio.sleep", new_callable=AsyncMock) as mock_async_sleep:
            result = await pull_request_handler._pull_request_has_conflicts(pull_request=mock_pull_request)

        assert result is True
        assert pull_request_handler.repository.get_pull.call_count == 2
        pull_request_handler.repository.get_pull.assert_called_with(mock_pull_request.number)
        assert run_github_calls_inline.await_count == 4
        mock_async_sleep.assert_awaited_once_with(5)

    @pytest.mark.asyncio
    async def test_get_definitive_mergeable_retries_transient_github_error(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        mock_pull_request.mergeable = None
        pull_request_handler.repository.get_pull.side_effect = [
            GithubException(status=503, data={"message": "Service unavailable"}),
            Mock(mergeable=True),
        ]

        with patch("asyncio.sleep", new_callable=AsyncMock) as mock_async_sleep:
            result = await pull_request_handler._get_definitive_mergeable(pull_request=mock_pull_request)

        assert result is True
        assert pull_request_handler.repository.get_pull.call_count == 2
        mock_async_sleep.assert_awaited_once_with(2)

    @pytest.mark.asyncio
    async def test_pull_request_has_conflicts_treats_bounded_polling_unknown_as_no_conflict(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        mock_pull_request.mergeable = None
        pull_request_handler.repository.get_pull.return_value = Mock(mergeable=None)
        loop = Mock()
        loop.time.side_effect = [0, 0, 5, 10, 15, 20, 25, 30]

        with (
            patch("asyncio.get_running_loop", return_value=loop),
            patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
        ):
            result = await pull_request_handler._pull_request_has_conflicts(pull_request=mock_pull_request)

        assert result is None
        assert pull_request_handler.repository.get_pull.call_count == 6
        assert mock_sleep.await_count == 6
        mock_sleep.assert_awaited_with(5)
        pull_request_handler.logger.debug.assert_called_with(
            "[TEST] PR mergeable status still None after retries; skipping CI"
        )

    @pytest.mark.asyncio
    async def test_set_pull_request_automerge_enabled(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        with (
            patch.object(pull_request_handler.github_webhook, "auto_merge_enabled", True),
            patch.object(pull_request_handler.github_webhook, "auto_verified_and_merged_users", ["test-user"]),
            patch.object(pull_request_handler.github_webhook, "parent_committer", "test-user"),
            patch.object(pull_request_handler.github_webhook, "set_auto_merge_prs", []),
        ):
            mock_pull_request.base.ref = "main"
            mock_pull_request.raw_data = {}
            mock_pull_request.enable_automerge = Mock()
            await pull_request_handler.set_pull_request_automerge(pull_request=mock_pull_request)
            mock_pull_request.enable_automerge.assert_called_once_with(merge_method="SQUASH")

    @pytest.mark.asyncio
    async def test_set_pull_request_automerge_disabled(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        with patch.object(pull_request_handler.github_webhook, "auto_merge_enabled", False):
            with patch.object(mock_pull_request, "enable_automerge", new=AsyncMock()) as mock_enable:
                await pull_request_handler.set_pull_request_automerge(pull_request=mock_pull_request)
                mock_enable.assert_not_called()

    @pytest.mark.asyncio
    async def test_remove_labels_when_pull_request_sync(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        mock_label1 = Mock()
        mock_label1.name = f"{APPROVED_BY_LABEL_PREFIX}approver1"
        mock_label2 = Mock()
        mock_label2.name = f"{LGTM_BY_LABEL_PREFIX}reviewer1"
        mock_pull_request.labels = [mock_label1, mock_label2]
        with patch.object(pull_request_handler.labels_handler, "_remove_label", new=AsyncMock()) as mock_remove_label:
            await pull_request_handler.remove_labels_when_pull_request_sync(pull_request=mock_pull_request)
            assert mock_remove_label.await_count == 2

    @pytest.mark.asyncio
    async def test_label_pull_request_by_merge_state_mergeable(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test labeling pull request when mergeable and up-to-date."""
        mock_pull_request.mergeable = True
        mock_pull_request.base.ref = "main"
        mock_pull_request.head.user.login = "test-user"
        mock_pull_request.head.ref = "feature-branch"

        # Mock existing labels - PR currently has both labels that need to be removed
        mock_label1 = Mock()
        mock_label1.name = HAS_CONFLICTS_LABEL_STR
        mock_label2 = Mock()
        mock_label2.name = NEEDS_REBASE_LABEL_STR
        mock_pull_request.labels = [mock_label1, mock_label2]

        # Mock Compare API response - up-to-date
        mock_compare_data = {"behind_by": 0, "status": "ahead"}
        pull_request_handler.repository._requester.requestJsonAndCheck = Mock(return_value=({}, mock_compare_data))

        with (
            patch.object(
                pull_request_handler.labels_handler,
                "pull_request_labels_names",
                new=AsyncMock(return_value=[HAS_CONFLICTS_LABEL_STR, NEEDS_REBASE_LABEL_STR]),
            ),
            patch.object(pull_request_handler.labels_handler, "_remove_label", new=AsyncMock()) as mock_remove_label,
        ):
            await pull_request_handler.label_pull_request_by_merge_state(pull_request=mock_pull_request)
            assert mock_remove_label.await_count == 2

    @pytest.mark.asyncio
    async def test_label_pull_request_by_merge_state_needs_rebase(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test labeling pull request by merge state when needs rebase."""
        mock_pull_request.mergeable = True
        mock_pull_request.base.ref = "main"
        mock_pull_request.head.user.login = "test-user"
        mock_pull_request.head.ref = "feature-branch"

        # Mock existing labels - PR has no labels currently
        mock_pull_request.labels = []

        # Mock Compare API response - behind
        mock_compare_data = {"behind_by": 5, "status": "behind"}
        pull_request_handler.repository._requester.requestJsonAndCheck = Mock(return_value=({}, mock_compare_data))

        with (
            patch.object(
                pull_request_handler.labels_handler,
                "pull_request_labels_names",
                new=AsyncMock(return_value=[]),
            ),
            patch.object(pull_request_handler.labels_handler, "_add_label") as mock_add_label,
        ):
            await pull_request_handler.label_pull_request_by_merge_state(pull_request=mock_pull_request)
            mock_add_label.assert_called_once_with(pull_request=mock_pull_request, label=NEEDS_REBASE_LABEL_STR)

    @pytest.mark.asyncio
    async def test_label_pull_request_by_merge_state_skips_disabled_needs_rebase_label(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test needs-rebase is not changed when its label category is disabled."""
        pull_request_handler.github_webhook.enabled_labels = {"has-conflicts"}
        pull_request_handler.labels_handler.is_label_enabled = Mock(return_value=False)
        mock_pull_request.mergeable = True
        mock_pull_request.base.ref = "main"
        mock_pull_request.head.user.login = "test-user"
        mock_pull_request.head.ref = "feature-branch"
        pull_request_handler.repository._requester.requestJsonAndCheck = Mock(
            return_value=({}, {"behind_by": 5, "status": "behind"})
        )

        with (
            patch.object(
                pull_request_handler.labels_handler,
                "pull_request_labels_names",
                new=AsyncMock(return_value=[]),
            ),
            patch.object(pull_request_handler.labels_handler, "_add_label", new=AsyncMock()) as mock_add_label,
            patch.object(pull_request_handler.labels_handler, "_remove_label", new=AsyncMock()) as mock_remove_label,
            patch("asyncio.to_thread", new=_inline_to_thread),
        ):
            await pull_request_handler.label_pull_request_by_merge_state(pull_request=mock_pull_request)

        assert all(args.kwargs["label"] != NEEDS_REBASE_LABEL_STR for args in mock_add_label.await_args_list)
        assert all(args.kwargs["label"] != NEEDS_REBASE_LABEL_STR for args in mock_remove_label.await_args_list)

    @pytest.mark.asyncio
    async def test_label_pull_request_by_merge_state_not_strict_skips_compare_api(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test the Compare API is not called when branch protection does not require up-to-date."""
        mock_pull_request.mergeable = True
        pull_request_handler.check_run_handler.branch_protection_requires_up_to_date = AsyncMock(return_value=False)

        request_json_and_check = Mock(return_value=({}, {"behind_by": 5, "status": "behind"}))
        pull_request_handler.repository._requester.requestJsonAndCheck = request_json_and_check

        with (
            patch.object(
                pull_request_handler.labels_handler,
                "pull_request_labels_names",
                new=AsyncMock(return_value=[]),
            ),
            patch.object(pull_request_handler.labels_handler, "_add_label", new=AsyncMock()) as mock_add_label,
            patch.object(pull_request_handler.labels_handler, "_remove_label", new=AsyncMock()) as mock_remove_label,
            patch("asyncio.to_thread", new=_inline_to_thread),
        ):
            became_needs_rebase = await pull_request_handler.label_pull_request_by_merge_state(
                pull_request=mock_pull_request
            )

        assert became_needs_rebase is False
        request_json_and_check.assert_not_called()
        pull_request_handler.check_run_handler.branch_protection_requires_up_to_date.assert_awaited_once_with(
            pull_request=mock_pull_request
        )
        mock_add_label.assert_not_awaited()
        mock_remove_label.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_label_pull_request_by_merge_state_not_strict_removes_stale_needs_rebase(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test a stale needs-rebase label is removed when up-to-date is not required."""
        mock_pull_request.mergeable = True
        pull_request_handler.check_run_handler.branch_protection_requires_up_to_date = AsyncMock(return_value=False)

        request_json_and_check = Mock(return_value=({}, {"behind_by": 5, "status": "behind"}))
        pull_request_handler.repository._requester.requestJsonAndCheck = request_json_and_check

        with (
            patch.object(
                pull_request_handler.labels_handler,
                "pull_request_labels_names",
                new=AsyncMock(return_value=[NEEDS_REBASE_LABEL_STR]),
            ),
            patch.object(pull_request_handler.labels_handler, "_add_label", new=AsyncMock()) as mock_add_label,
            patch.object(pull_request_handler.labels_handler, "_remove_label", new=AsyncMock()) as mock_remove_label,
            patch("asyncio.to_thread", new=_inline_to_thread),
        ):
            became_needs_rebase = await pull_request_handler.label_pull_request_by_merge_state(
                pull_request=mock_pull_request
            )

        assert became_needs_rebase is False
        request_json_and_check.assert_not_called()
        mock_add_label.assert_not_awaited()
        mock_remove_label.assert_awaited_once_with(pull_request=mock_pull_request, label=NEEDS_REBASE_LABEL_STR)

    @pytest.mark.asyncio
    async def test_label_pull_request_by_merge_state_not_strict_add_only_keeps_needs_rebase(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test add_only keeps an existing needs-rebase label when up-to-date is not required."""
        mock_pull_request.mergeable = True
        pull_request_handler.check_run_handler.branch_protection_requires_up_to_date = AsyncMock(return_value=False)

        request_json_and_check = Mock(return_value=({}, {"behind_by": 5, "status": "behind"}))
        pull_request_handler.repository._requester.requestJsonAndCheck = request_json_and_check

        with (
            patch.object(
                pull_request_handler.labels_handler,
                "pull_request_labels_names",
                new=AsyncMock(return_value=[NEEDS_REBASE_LABEL_STR]),
            ),
            patch.object(pull_request_handler.labels_handler, "_add_label", new=AsyncMock()) as mock_add_label,
            patch.object(pull_request_handler.labels_handler, "_remove_label", new=AsyncMock()) as mock_remove_label,
            patch("asyncio.to_thread", new=_inline_to_thread),
        ):
            became_needs_rebase = await pull_request_handler.label_pull_request_by_merge_state(
                pull_request=mock_pull_request, add_only=True
            )

        assert became_needs_rebase is False
        request_json_and_check.assert_not_called()
        mock_add_label.assert_not_awaited()
        mock_remove_label.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("existing_labels", [[], [NEEDS_REBASE_LABEL_STR]], ids=["absent", "present"])
    async def test_label_pull_request_by_merge_state_unknown_strict_leaves_needs_rebase_untouched(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock, existing_labels: list[str]
    ) -> None:
        """Test an unreadable up-to-date setting neither adds nor removes the needs-rebase label."""
        mock_pull_request.mergeable = True
        pull_request_handler.check_run_handler.branch_protection_requires_up_to_date = AsyncMock(return_value=None)

        request_json_and_check = Mock(return_value=({}, {"behind_by": 5, "status": "behind"}))
        pull_request_handler.repository._requester.requestJsonAndCheck = request_json_and_check

        with (
            patch.object(
                pull_request_handler.labels_handler,
                "pull_request_labels_names",
                new=AsyncMock(return_value=existing_labels),
            ),
            patch.object(pull_request_handler.labels_handler, "_add_label", new=AsyncMock()) as mock_add_label,
            patch.object(pull_request_handler.labels_handler, "_remove_label", new=AsyncMock()) as mock_remove_label,
            patch("asyncio.to_thread", new=_inline_to_thread),
        ):
            became_needs_rebase = await pull_request_handler.label_pull_request_by_merge_state(
                pull_request=mock_pull_request
            )

        assert became_needs_rebase is False
        request_json_and_check.assert_not_called()
        mock_add_label.assert_not_awaited()
        mock_remove_label.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_label_pull_request_by_merge_state_has_conflicts(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test labeling pull request by merge state when has conflicts.

        Uses pull_request.mergeable == False to detect conflicts.
        When mergeable is False, has-conflicts label is set and method returns early
        without checking Compare API for needs-rebase.
        """
        mock_pull_request.mergeable = False  # Conflict detected via mergeable

        # Mock existing labels - PR has no labels currently
        mock_pull_request.labels = []

        with (
            patch.object(
                pull_request_handler.labels_handler,
                "pull_request_labels_names",
                new=AsyncMock(return_value=[]),
            ),
            patch.object(pull_request_handler.labels_handler, "_add_label", new_callable=AsyncMock) as mock_add_label,
        ):
            await pull_request_handler.label_pull_request_by_merge_state(pull_request=mock_pull_request)
            # When mergeable is False, has-conflicts label is set and method exits early
            mock_add_label.assert_called_once_with(pull_request=mock_pull_request, label=HAS_CONFLICTS_LABEL_STR)

    @pytest.mark.asyncio
    async def test_process_verified_for_update_or_new_pull_request_auto_verified(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test processing verified for update or new pull request for auto-verified user."""
        with patch.object(pull_request_handler.labels_handler, "_add_label", new_callable=AsyncMock) as mock_add_label:
            with patch.object(pull_request_handler.check_run_handler, "set_check_success") as mock_success:
                await pull_request_handler._process_verified_for_update_or_new_pull_request(
                    pull_request=mock_pull_request
                )
                mock_add_label.assert_called_once_with(pull_request=mock_pull_request, label=VERIFIED_LABEL_STR)
                mock_success.assert_called_once_with(name=VERIFIED_LABEL_STR)

    @pytest.mark.asyncio
    async def test_process_verified_for_update_or_new_pull_request_not_auto_verified(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test processing verified for update or new pull request for non-auto-verified user."""
        pull_request_handler.github_webhook.parent_committer = "other-user"

        with patch.object(pull_request_handler.labels_handler, "_add_label", new_callable=AsyncMock) as mock_add_label:
            with patch.object(pull_request_handler.check_run_handler, "set_check_success") as mock_success:
                await pull_request_handler._process_verified_for_update_or_new_pull_request(
                    pull_request=mock_pull_request
                )
                mock_add_label.assert_not_called()
                mock_success.assert_not_called()

    @pytest.mark.asyncio
    async def test_process_verified_cherry_picked_pr_auto_verify_enabled(
        self, pull_request_handler: PullRequestHandler
    ) -> None:
        """Test cherry-picked PR with auto-verify enabled (default behavior)."""

        mock_pull_request = Mock(spec=PullRequest)
        mock_label = Mock()
        mock_label.name = f"{CHERRY_PICKED_LABEL}-from-main"
        mock_pull_request.labels = [mock_label]

        with (
            patch.object(pull_request_handler.github_webhook, "auto_verify_cherry_picked_prs", new=True),
            patch.object(pull_request_handler.labels_handler, "_add_label") as mock_add_label,
            patch.object(pull_request_handler.check_run_handler, "set_check_success") as mock_set_success,
        ):
            await pull_request_handler._process_verified_for_update_or_new_pull_request(mock_pull_request)
            # Should auto-verify since auto_verify_cherry_picked_prs is True and user is in auto_verified list
            mock_add_label.assert_awaited_once()
            mock_set_success.assert_awaited_once_with(name=VERIFIED_LABEL_STR)

    @pytest.mark.asyncio
    async def test_process_verified_cherry_picked_pr_auto_verify_disabled(
        self, pull_request_handler: PullRequestHandler
    ) -> None:
        """Test cherry-picked PR with auto-verify disabled."""

        mock_pull_request = Mock(spec=PullRequest)
        mock_label = Mock()
        mock_label.name = f"{CHERRY_PICKED_LABEL}-from-main"
        mock_pull_request.labels = [mock_label]

        with (
            patch.object(pull_request_handler.github_webhook, "auto_verify_cherry_picked_prs", new=False),
            patch.object(pull_request_handler.labels_handler, "_add_label") as mock_add_label,
            patch.object(pull_request_handler.labels_handler, "_remove_label") as mock_remove_label,
            patch.object(pull_request_handler.check_run_handler, "set_check_queued") as mock_set_queued,
        ):
            await pull_request_handler._process_verified_for_update_or_new_pull_request(mock_pull_request)
            # Should NOT auto-verify since auto_verify_cherry_picked_prs is False
            mock_add_label.assert_not_awaited()
            mock_remove_label.assert_awaited_once_with(pull_request=mock_pull_request, label=VERIFIED_LABEL_STR)
            mock_set_queued.assert_awaited_once_with(name=VERIFIED_LABEL_STR)

    @pytest.mark.asyncio
    async def test_verified_skipped_for_ai_resolved_cherry_pick(self, pull_request_handler: PullRequestHandler) -> None:
        """Test that AI-resolved cherry-picks are never auto-verified."""

        mock_pull_request = Mock(spec=PullRequest)
        cherry_picked_label = Mock()
        cherry_picked_label.name = f"{CHERRY_PICKED_LABEL}-from-main"
        ai_resolved_label = Mock()
        ai_resolved_label.name = AI_RESOLVED_CONFLICTS_LABEL
        mock_pull_request.labels = [cherry_picked_label, ai_resolved_label]

        with (
            patch.object(pull_request_handler.github_webhook, "auto_verify_cherry_picked_prs", new=True),
            patch.object(pull_request_handler.labels_handler, "_add_label") as _mock_add_label,
            patch.object(pull_request_handler.labels_handler, "_remove_label") as mock_remove_label,
            patch.object(pull_request_handler.check_run_handler, "set_check_queued") as mock_set_queued,
            patch.object(pull_request_handler.check_run_handler, "set_check_success") as mock_set_success,
        ):
            await pull_request_handler._process_verified_for_update_or_new_pull_request(mock_pull_request)
            # Should set check as queued (not success) since AI-resolved cherry-picks skip auto-verification
            mock_remove_label.assert_awaited_once_with(pull_request=mock_pull_request, label=VERIFIED_LABEL_STR)
            mock_set_queued.assert_awaited_once_with(name=VERIFIED_LABEL_STR)
            mock_set_success.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_ai_resolved_takes_precedence_over_auto_verify(
        self, pull_request_handler: PullRequestHandler
    ) -> None:
        """Test that AI-resolved label takes precedence over auto-verify-cherry-picked-prs."""

        mock_pull_request = Mock(spec=PullRequest)
        cherry_picked_label = Mock()
        cherry_picked_label.name = f"{CHERRY_PICKED_LABEL}-from-main"
        ai_resolved_label = Mock()
        ai_resolved_label.name = AI_RESOLVED_CONFLICTS_LABEL
        mock_pull_request.labels = [cherry_picked_label, ai_resolved_label]

        with (
            patch.object(pull_request_handler.github_webhook, "auto_verify_cherry_picked_prs", new=True),
            patch.object(pull_request_handler.labels_handler, "_add_label") as mock_add_label,
            patch.object(pull_request_handler.labels_handler, "_remove_label") as mock_remove_label,
            patch.object(pull_request_handler.check_run_handler, "set_check_queued") as mock_set_queued,
            patch.object(pull_request_handler.check_run_handler, "set_check_success") as mock_set_success,
        ):
            await pull_request_handler._process_verified_for_update_or_new_pull_request(mock_pull_request)
            # AI-resolved should prevent auto-verification even though auto_verify_cherry_picked_prs is True
            # and parent_committer is in auto_verified_and_merged_users
            mock_add_label.assert_not_awaited()
            mock_remove_label.assert_awaited_once_with(pull_request=mock_pull_request, label=VERIFIED_LABEL_STR)
            mock_set_queued.assert_awaited_once_with(name=VERIFIED_LABEL_STR)
            mock_set_success.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_add_pull_request_owner_as_assingee(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test adding pull request owner as assignee."""
        mock_pull_request.user.login = "owner1"

        with patch.object(mock_pull_request, "add_to_assignees") as mock_add_assignee:
            await pull_request_handler.add_pull_request_owner_as_assingee(pull_request=mock_pull_request)
            mock_add_assignee.assert_called_once_with("owner1")

    @pytest.mark.asyncio
    async def test_check_if_can_be_merged_already_merged(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test checking if can be merged when already merged."""
        # Patch is_merged as a method that returns True
        with patch.object(mock_pull_request, "is_merged", new=Mock(return_value=True)):
            with patch.object(pull_request_handler, "_check_if_pr_approved") as mock_check_approved:
                result = await pull_request_handler.check_if_can_be_merged(pull_request=mock_pull_request)
                assert result is False
                mock_check_approved.assert_not_called()

    @pytest.mark.asyncio
    async def test_check_if_can_be_merged_not_approved(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test checking if can be merged when not approved."""
        # Patch is_merged as a method that returns False
        with patch.object(mock_pull_request, "is_merged", new=Mock(return_value=False)):
            mock_pull_request.labels = []

            with patch.object(pull_request_handler, "_check_if_pr_approved", return_value="not_approved"):
                with patch.object(
                    pull_request_handler.labels_handler, "_remove_label", new_callable=AsyncMock
                ) as mock_remove_label:
                    result = await pull_request_handler.check_if_can_be_merged(pull_request=mock_pull_request)
                    assert result is False
                    mock_remove_label.assert_called_once_with(pull_request=mock_pull_request, label=CAN_BE_MERGED_STR)

    @pytest.mark.asyncio
    async def test_check_if_can_be_merged_returns_false_on_exception(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test check_if_can_be_merged returns False and marks check failure on unexpected exception."""
        with (
            patch.object(
                pull_request_handler,
                "skip_if_pull_request_already_merged",
                new=AsyncMock(return_value=False),
            ),
            patch.object(
                pull_request_handler.check_run_handler,
                "set_check_in_progress",
                new=AsyncMock(side_effect=RuntimeError("boom")),
            ),
            patch.object(pull_request_handler.labels_handler, "_remove_label", new=AsyncMock()) as mock_remove_label,
            patch.object(
                pull_request_handler.check_run_handler, "set_check_failure", new=AsyncMock()
            ) as mock_set_failure,
        ):
            result = await pull_request_handler.check_if_can_be_merged(pull_request=mock_pull_request)
            assert result is False
            mock_remove_label.assert_awaited_once_with(pull_request=mock_pull_request, label=CAN_BE_MERGED_STR)
            mock_set_failure.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_check_if_can_be_merged_approved(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        with (
            patch.object(mock_pull_request, "is_merged", new=Mock(return_value=False)),
            patch.object(mock_pull_request, "mergeable", True),
            patch.object(pull_request_handler, "_check_if_pr_approved", new=AsyncMock(return_value="")),
            patch.object(pull_request_handler, "_check_labels_for_can_be_merged", return_value=""),
            patch.object(pull_request_handler.labels_handler, "_add_label", new=AsyncMock()) as mock_add_label,
            patch.object(
                pull_request_handler.owners_file_handler,
                "owners_data_for_changed_files",
                _owners_data_coroutine(),
            ),
            patch.object(pull_request_handler.github_webhook, "minimum_lgtm", 0),
            patch.object(pull_request_handler.check_run_handler, "set_check_in_progress", new=AsyncMock()),
            patch.object(
                pull_request_handler.check_run_handler, "set_check_success", new=AsyncMock()
            ) as mock_set_success,
            patch.object(
                pull_request_handler.check_run_handler,
                "required_check_in_progress",
                new=AsyncMock(return_value=("", [])),
            ),
            patch.object(
                pull_request_handler.check_run_handler,
                "required_check_failed_or_no_status",
                new=AsyncMock(return_value=""),
            ),
            patch.object(pull_request_handler.labels_handler, "wip_or_hold_labels_exists", return_value=""),
            patch.object(
                pull_request_handler.labels_handler, "pull_request_labels_names", new=AsyncMock(return_value=[])
            ),
            patch.object(
                pull_request_handler.github_webhook,
                "last_commit",
                Mock(get_check_runs=Mock(return_value=[]), get_statuses=Mock(return_value=[])),
            ),
            patch.object(
                pull_request_handler.check_run_handler,
                "branch_protection_requires_up_to_date",
                new=AsyncMock(return_value=False),
            ),
            patch.object(pull_request_handler, "_compare_branches", new=AsyncMock(return_value={})),
        ):
            result = await pull_request_handler.check_if_can_be_merged(pull_request=mock_pull_request)
            assert result is True
            mock_add_label.assert_awaited_once_with(pull_request=mock_pull_request, label=CAN_BE_MERGED_STR)
            mock_set_success.assert_awaited_once_with(name=CAN_BE_MERGED_STR)

    @pytest.mark.asyncio
    async def test_check_if_can_be_merged_returns_false_when_set_check_success_falls_back(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """check_if_can_be_merged returns False without adding or deleting the label if set_check_success falls back."""
        with (
            self._can_be_merged_patch_context(
                pull_request_handler,
                mock_pull_request,
                required_conversation_resolution=False,
            ) as mocks,
            patch.object(
                pull_request_handler.check_run_handler,
                "set_check_success",
                new=AsyncMock(return_value=False),
            ) as mock_set_success,
        ):
            result = await pull_request_handler.check_if_can_be_merged(pull_request=mock_pull_request)
            assert result is False
            mock_set_success.assert_awaited_once_with(name=CAN_BE_MERGED_STR)
            mocks["add_label"].assert_not_awaited()
            mocks["remove_label"].assert_not_awaited()

    @pytest.mark.asyncio
    async def test_check_if_can_be_merged_skip_automerge_sets_external_id(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """check_if_can_be_merged(skip_automerge=True) tags the success check run with external_id."""
        with (
            self._can_be_merged_patch_context(
                pull_request_handler,
                mock_pull_request,
                required_conversation_resolution=False,
            ) as mocks,
            patch.object(
                pull_request_handler.check_run_handler,
                "set_check_success",
                new=AsyncMock(return_value=True),
            ) as mock_set_success,
        ):
            result = await pull_request_handler.check_if_can_be_merged(
                pull_request=mock_pull_request, skip_automerge=True
            )
            assert result is True
            mock_set_success.assert_awaited_once_with(
                name=CAN_BE_MERGED_STR, external_id=MANUAL_MERGE_CHECK_RUN_EXTERNAL_ID
            )
            mocks["add_label"].assert_awaited_once_with(pull_request=mock_pull_request, label=CAN_BE_MERGED_STR)

    @pytest.mark.asyncio
    async def test_check_if_can_be_merged_fetches_labels_after_mergeable_poll(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Labels (e.g. hold) added while GitHub computes mergeability are observed because polling runs first."""
        call_order: list[str] = []

        async def _poll_mergeable(*, pull_request: PullRequest) -> bool:
            call_order.append("mergeable")
            return True

        async def _fetch_labels(*, pull_request: PullRequest) -> list[str]:
            call_order.append("labels")
            return [HOLD_LABEL_STR]

        with (
            self._can_be_merged_patch_context(
                pull_request_handler,
                mock_pull_request,
                required_conversation_resolution=False,
            ) as mocks,
            patch.object(pull_request_handler, "_get_definitive_mergeable", new=AsyncMock(side_effect=_poll_mergeable)),
            patch.object(
                pull_request_handler.labels_handler,
                "pull_request_labels_names",
                new=AsyncMock(side_effect=_fetch_labels),
            ),
            patch.object(
                pull_request_handler.labels_handler,
                "wip_or_hold_labels_exists",
                return_value="Hold label exists\n",
            ),
        ):
            result = await pull_request_handler.check_if_can_be_merged(pull_request=mock_pull_request)
            assert result is False
            assert call_order == ["mergeable", "labels"]
            mocks["set_check_failure"].assert_awaited_once()

    @pytest.mark.asyncio
    async def test_check_if_can_be_merged_label_error_after_success_does_not_publish_failure(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """A transient _add_label error after set_check_success does not publish a contradicting failure check."""
        with (
            self._can_be_merged_patch_context(
                pull_request_handler,
                mock_pull_request,
                required_conversation_resolution=False,
            ) as mocks,
            patch.object(
                pull_request_handler.check_run_handler,
                "set_check_success",
                new=AsyncMock(return_value=True),
            ) as mock_set_success,
            patch.object(
                pull_request_handler.labels_handler,
                "_add_label",
                new=AsyncMock(side_effect=RuntimeError("label API failed")),
            ),
        ):
            result = await pull_request_handler.check_if_can_be_merged(pull_request=mock_pull_request)
            assert result is True
            mock_set_success.assert_awaited_once_with(name=CAN_BE_MERGED_STR)
            mocks["set_check_failure"].assert_not_awaited()
            pull_request_handler.logger.exception.assert_called_once()

    @pytest.mark.asyncio
    async def test_check_if_can_be_merged_refreshes_pending_mergeable_state(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """check_if_can_be_merged polls mergeable when GitHub initially reports None."""
        mock_pull_request.number = 42
        pull_request_handler.github_webhook.repository.get_pull.return_value = Mock(mergeable=True)
        with (
            self._can_be_merged_patch_context(
                pull_request_handler,
                mock_pull_request,
                required_conversation_resolution=False,
            ),
            patch.object(mock_pull_request, "mergeable", new=None),
            patch("asyncio.to_thread", new=_inline_to_thread),
            patch.object(
                pull_request_handler.check_run_handler,
                "set_check_success",
                new=AsyncMock(return_value=True),
            ),
        ):
            result = await pull_request_handler.check_if_can_be_merged(pull_request=mock_pull_request)
            assert result is True
            pull_request_handler.github_webhook.repository.get_pull.assert_called_once_with(42)

    @staticmethod
    @contextmanager
    def _can_be_merged_patch_context(
        pull_request_handler: PullRequestHandler,
        mock_pull_request: Mock,
        *,
        required_conversation_resolution: bool,
        unresolved_threads: list[dict[str, Any]] | None = None,
        strict_up_to_date: bool | None = False,
        compare_data: dict[str, Any] | None | _Unset = _UNSET,
    ) -> Generator[dict[str, AsyncMock]]:
        """Shared patch context for check_if_can_be_merged tests.

        Args:
            pull_request_handler: The handler under test.
            mock_pull_request: Mock PR object.
            required_conversation_resolution: Whether the feature is enabled.
            unresolved_threads: Return value for get_unresolved_review_threads.
            strict_up_to_date: Return value for branch_protection_requires_up_to_date.
            compare_data: Return value for _compare_branches. Defaults to an empty response;
                pass None explicitly to exercise the Compare API failure path.
        """
        if unresolved_threads is None:
            unresolved_threads = []
        if isinstance(compare_data, _Unset):
            compare_data = {}

        with (
            patch.object(mock_pull_request, "is_merged", new=Mock(return_value=False)),
            patch.object(mock_pull_request, "mergeable", new=True),
            patch.object(pull_request_handler, "_check_if_pr_approved", new=AsyncMock(return_value="")),
            patch.object(pull_request_handler, "_check_labels_for_can_be_merged", return_value=""),
            patch.object(pull_request_handler.labels_handler, "_add_label", new=AsyncMock()) as mock_add_label,
            patch.object(pull_request_handler.labels_handler, "_remove_label", new=AsyncMock()) as mock_remove_label,
            patch.object(
                pull_request_handler.owners_file_handler,
                "owners_data_for_changed_files",
                _owners_data_coroutine(),
            ),
            patch.object(pull_request_handler.github_webhook, "minimum_lgtm", new=0),
            patch.object(
                pull_request_handler.github_webhook,
                "required_conversation_resolution",
                new=required_conversation_resolution,
            ),
            patch.object(pull_request_handler.check_run_handler, "set_check_in_progress", new=AsyncMock()),
            patch.object(
                pull_request_handler.check_run_handler,
                "required_check_in_progress",
                new=AsyncMock(return_value=("", [])),
            ),
            patch.object(
                pull_request_handler.check_run_handler,
                "required_check_failed_or_no_status",
                new=AsyncMock(return_value=""),
            ),
            patch.object(pull_request_handler.labels_handler, "wip_or_hold_labels_exists", return_value=""),
            patch.object(
                pull_request_handler.labels_handler, "pull_request_labels_names", new=AsyncMock(return_value=[])
            ),
            patch.object(
                pull_request_handler.github_webhook,
                "last_commit",
                Mock(get_check_runs=Mock(return_value=[]), get_statuses=Mock(return_value=[])),
            ),
            patch.object(
                pull_request_handler.github_webhook,
                "get_unresolved_review_threads",
                new=AsyncMock(return_value=unresolved_threads),
            ) as mock_get_threads,
            patch.object(
                pull_request_handler.check_run_handler, "set_check_failure", new=AsyncMock()
            ) as mock_set_check_failure,
            patch.object(
                pull_request_handler.check_run_handler,
                "branch_protection_requires_up_to_date",
                new=AsyncMock(return_value=strict_up_to_date),
            ) as mock_requires_up_to_date,
            patch.object(
                pull_request_handler, "_compare_branches", new=AsyncMock(return_value=compare_data)
            ) as mock_compare_branches,
        ):
            yield {
                "add_label": mock_add_label,
                "remove_label": mock_remove_label,
                "get_threads": mock_get_threads,
                "set_check_failure": mock_set_check_failure,
                "requires_up_to_date": mock_requires_up_to_date,
                "compare_branches": mock_compare_branches,
            }

    @pytest.mark.asyncio
    async def test_can_be_merged_conversation_resolution_disabled(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test that get_unresolved_review_threads is NOT called when feature is disabled."""
        with self._can_be_merged_patch_context(
            pull_request_handler, mock_pull_request, required_conversation_resolution=False
        ) as mocks:
            await pull_request_handler.check_if_can_be_merged(pull_request=mock_pull_request)
            mocks["add_label"].assert_awaited_once_with(pull_request=mock_pull_request, label=CAN_BE_MERGED_STR)
            mocks["get_threads"].assert_not_awaited()

    @pytest.mark.asyncio
    async def test_can_be_merged_no_unresolved_threads(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test that PR can be merged when conversation resolution is enabled but no unresolved threads."""
        with self._can_be_merged_patch_context(
            pull_request_handler, mock_pull_request, required_conversation_resolution=True
        ) as mocks:
            await pull_request_handler.check_if_can_be_merged(pull_request=mock_pull_request)
            mocks["add_label"].assert_awaited_once_with(pull_request=mock_pull_request, label=CAN_BE_MERGED_STR)
            mocks["get_threads"].assert_awaited_once_with(pr_number=mock_pull_request.number)

    @pytest.mark.asyncio
    async def test_can_be_merged_unresolved_threads_present(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test that PR cannot be merged when unresolved review threads exist."""
        unresolved_threads = [
            {
                "path": "src/main.py",
                "line": 42,
                "url": "https://github.com/test-org/test-repo/pull/123#discussion_r100",
                "isOutdated": False,
            },
            {
                "path": "src/utils.py",
                "line": 10,
                "url": "https://github.com/test-org/test-repo/pull/123#discussion_r101",
                "isOutdated": False,
            },
        ]
        with self._can_be_merged_patch_context(
            pull_request_handler,
            mock_pull_request,
            required_conversation_resolution=True,
            unresolved_threads=unresolved_threads,
        ) as mocks:
            await pull_request_handler.check_if_can_be_merged(pull_request=mock_pull_request)
            mocks["remove_label"].assert_awaited_once_with(pull_request=mock_pull_request, label=CAN_BE_MERGED_STR)
            mocks["set_check_failure"].assert_awaited_once()
            failure_output = mocks["set_check_failure"].call_args[1]["output"]["text"]
            assert "2 unresolved review conversation(s)" in failure_output
            assert "src/main.py:42" in failure_output
            assert "https://github.com/test-org/test-repo/pull/123#discussion_r100" in failure_output

    @pytest.mark.asyncio
    async def test_can_be_merged_multiple_unresolved_threads(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test that all unresolved threads are listed without truncation."""
        unresolved_threads = [
            {
                "path": f"src/file{i}.py",
                "line": i * 10,
                "url": f"https://github.com/test-org/test-repo/pull/123#discussion_r{i}",
                "isOutdated": False,
            }
            for i in range(7)
        ]
        with self._can_be_merged_patch_context(
            pull_request_handler,
            mock_pull_request,
            required_conversation_resolution=True,
            unresolved_threads=unresolved_threads,
        ) as mocks:
            await pull_request_handler.check_if_can_be_merged(pull_request=mock_pull_request)
            mocks["remove_label"].assert_awaited_once_with(pull_request=mock_pull_request, label=CAN_BE_MERGED_STR)
            mocks["set_check_failure"].assert_awaited_once()
            failure_output = mocks["set_check_failure"].call_args[1]["output"]["text"]
            assert "7 unresolved review conversation(s)" in failure_output
            for i in range(7):
                assert f"src/file{i}.py:{i * 10}" in failure_output
                assert f"discussion_r{i}" in failure_output

    @pytest.mark.asyncio
    async def test_can_be_merged_fails_when_strict_protection_and_pr_behind(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test that a PR behind base fails when branch protection requires up-to-date branches."""
        with self._can_be_merged_patch_context(
            pull_request_handler,
            mock_pull_request,
            required_conversation_resolution=False,
            strict_up_to_date=True,
            compare_data={"behind_by": 3, "status": "diverged"},
        ) as mocks:
            await pull_request_handler.check_if_can_be_merged(pull_request=mock_pull_request)
            mocks["remove_label"].assert_awaited_once_with(pull_request=mock_pull_request, label=CAN_BE_MERGED_STR)
            mocks["set_check_failure"].assert_awaited_once()
            failure_output = mocks["set_check_failure"].call_args[1]["output"]["text"]
            assert "PR is not up to date with base branch main" in failure_output
            assert "behind_by=3" in failure_output

    @pytest.mark.asyncio
    async def test_can_be_merged_passes_when_strict_protection_and_pr_up_to_date(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test that an up-to-date PR passes even when branch protection requires up-to-date branches."""
        with self._can_be_merged_patch_context(
            pull_request_handler,
            mock_pull_request,
            required_conversation_resolution=False,
            strict_up_to_date=True,
            compare_data={"behind_by": 0, "status": "ahead"},
        ) as mocks:
            await pull_request_handler.check_if_can_be_merged(pull_request=mock_pull_request)
            mocks["add_label"].assert_awaited_once_with(pull_request=mock_pull_request, label=CAN_BE_MERGED_STR)
            mocks["set_check_failure"].assert_not_awaited()

    @pytest.mark.asyncio
    async def test_can_be_merged_passes_when_protection_not_strict_even_if_behind(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test that a behind PR passes when branch protection does not require up-to-date branches."""
        with self._can_be_merged_patch_context(
            pull_request_handler,
            mock_pull_request,
            required_conversation_resolution=False,
            strict_up_to_date=False,
            compare_data={"behind_by": 3, "status": "diverged"},
        ) as mocks:
            await pull_request_handler.check_if_can_be_merged(pull_request=mock_pull_request)
            mocks["add_label"].assert_awaited_once_with(pull_request=mock_pull_request, label=CAN_BE_MERGED_STR)
            mocks["compare_branches"].assert_not_awaited()

    @pytest.mark.asyncio
    async def test_can_be_merged_skips_behind_check_when_protection_unknown(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test that an unreadable branch protection skips the check instead of failing the PR."""
        with self._can_be_merged_patch_context(
            pull_request_handler,
            mock_pull_request,
            required_conversation_resolution=False,
            strict_up_to_date=None,
            compare_data={"behind_by": 3, "status": "diverged"},
        ) as mocks:
            await pull_request_handler.check_if_can_be_merged(pull_request=mock_pull_request)
            mocks["add_label"].assert_awaited_once_with(pull_request=mock_pull_request, label=CAN_BE_MERGED_STR)
            mocks["compare_branches"].assert_not_awaited()

    @pytest.mark.asyncio
    async def test_can_be_merged_skips_behind_check_when_compare_api_fails(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test that a failed Compare API call skips the behind check instead of failing the PR."""
        with self._can_be_merged_patch_context(
            pull_request_handler,
            mock_pull_request,
            required_conversation_resolution=False,
            strict_up_to_date=True,
            compare_data=None,
        ) as mocks:
            with patch.object(pull_request_handler.logger, "warning") as mock_warning:
                await pull_request_handler.check_if_can_be_merged(pull_request=mock_pull_request)
            assert any("Compare API failed" in call.args[0] for call in mock_warning.call_args_list)
            mocks["add_label"].assert_awaited_once_with(pull_request=mock_pull_request, label=CAN_BE_MERGED_STR)
            mocks["set_check_failure"].assert_not_awaited()

    @pytest.mark.asyncio
    async def test_behind_check_ignores_needs_rebase_label_state(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test that the behind check is driven by GitHub state, not by our needs-rebase label."""
        with self._can_be_merged_patch_context(
            pull_request_handler,
            mock_pull_request,
            required_conversation_resolution=False,
            strict_up_to_date=True,
            compare_data={"behind_by": 5, "status": "behind"},
        ) as mocks:
            # needs-rebase label is absent - GitHub still reports the PR as behind
            await pull_request_handler.check_if_can_be_merged(pull_request=mock_pull_request)
            mocks["remove_label"].assert_awaited_once_with(pull_request=mock_pull_request, label=CAN_BE_MERGED_STR)
            failure_output = mocks["set_check_failure"].call_args[1]["output"]["text"]
            assert "behind_by=5" in failure_output

    @pytest.mark.asyncio
    async def test_compare_branches_caches_per_base_and_head(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test that Compare API is called once per (base, head) pair within one event."""
        requester = Mock()
        requester.requestJsonAndCheck = Mock(return_value=(200, {"behind_by": 1, "status": "behind"}))
        pull_request_handler.repository = Mock(_requester=requester, url="https://api.github.com/repos/o/r")

        with patch("asyncio.to_thread", new=_inline_to_thread):
            first = await pull_request_handler._compare_branches(base_ref="main", head_ref_full="user:feature")
            second = await pull_request_handler._compare_branches(base_ref="main", head_ref_full="user:feature")
            other_head = await pull_request_handler._compare_branches(base_ref="main", head_ref_full="user:other")

        assert first == {"behind_by": 1, "status": "behind"}
        assert second is first
        assert other_head == {"behind_by": 1, "status": "behind"}
        assert requester.requestJsonAndCheck.call_count == 2

    @pytest.mark.asyncio
    async def test_compare_branches_caches_failure(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test that a Compare API failure is cached so one event does not retry per caller."""
        requester = Mock()
        requester.requestJsonAndCheck = Mock(side_effect=GithubException(404, "Not Found", None))
        pull_request_handler.repository = Mock(_requester=requester, url="https://api.github.com/repos/o/r")

        with patch("asyncio.to_thread", new=_inline_to_thread):
            first = await pull_request_handler._compare_branches(base_ref="main", head_ref_full="user:feature")
            second = await pull_request_handler._compare_branches(base_ref="main", head_ref_full="user:feature")

        assert first is None
        assert second is None
        assert requester.requestJsonAndCheck.call_count == 1

    @pytest.mark.asyncio
    async def test_get_unresolved_review_threads_filters_resolved(
        self, pull_request_handler: PullRequestHandler
    ) -> None:
        """Test that resolved threads are filtered out."""
        mock_response_data = {
            "data": {
                "repository": {
                    "pullRequest": {
                        "reviewThreads": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "nodes": [
                                {
                                    "isResolved": False,
                                    "isOutdated": False,
                                    "comments": {
                                        "nodes": [
                                            {"url": "https://github.com/test/pull/1#r1", "path": "file1.py", "line": 10}
                                        ]
                                    },
                                },
                                {
                                    "isResolved": True,
                                    "isOutdated": False,
                                    "comments": {
                                        "nodes": [
                                            {"url": "https://github.com/test/pull/1#r2", "path": "file2.py", "line": 20}
                                        ]
                                    },
                                },
                                {
                                    "isResolved": False,
                                    "isOutdated": False,
                                    "comments": {
                                        "nodes": [
                                            {"url": "https://github.com/test/pull/1#r3", "path": "file3.py", "line": 30}
                                        ]
                                    },
                                },
                            ],
                        }
                    }
                }
            }
        }
        # Use Mock (not AsyncMock) for response since httpx response.json() and
        # response.raise_for_status() are synchronous methods.
        mock_response = Mock()
        mock_response.json.return_value = mock_response_data
        mock_response.raise_for_status = Mock()

        mock_client = AsyncMock()
        mock_client.post.return_value = mock_response
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)

        # Bind the real method to the mock object
        pull_request_handler.github_webhook.get_unresolved_review_threads = (
            GithubWebhook.get_unresolved_review_threads.__get__(pull_request_handler.github_webhook)
        )
        pull_request_handler.github_webhook.repository_full_name = "test-org/test-repo"
        pull_request_handler.github_webhook.token = TEST_GITHUB_TOKEN

        with patch("webhook_server.libs.github_api.httpx.AsyncClient", return_value=mock_client):
            result = await pull_request_handler.github_webhook.get_unresolved_review_threads(pr_number=123)

        assert len(result) == 2
        assert result[0]["path"] == "file1.py"
        assert result[0]["url"] == "https://github.com/test/pull/1#r1"
        assert result[0]["isOutdated"] is False
        assert result[1]["path"] == "file3.py"
        assert result[1]["url"] == "https://github.com/test/pull/1#r3"
        assert result[1]["isOutdated"] is False

    @pytest.mark.asyncio
    async def test_get_unresolved_review_threads_filters_outdated(
        self, pull_request_handler: PullRequestHandler
    ) -> None:
        """Test that outdated unresolved threads are included with isOutdated flag."""
        mock_response_data = {
            "data": {
                "repository": {
                    "pullRequest": {
                        "reviewThreads": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "nodes": [
                                {
                                    "isResolved": False,
                                    "isOutdated": False,
                                    "comments": {
                                        "nodes": [
                                            {"url": "https://github.com/test/pull/1#r1", "path": "file1.py", "line": 10}
                                        ]
                                    },
                                },
                                {
                                    "isResolved": False,
                                    "isOutdated": True,
                                    "comments": {
                                        "nodes": [
                                            {"url": "https://github.com/test/pull/1#r2", "path": "file2.py", "line": 20}
                                        ]
                                    },
                                },
                                {
                                    "isResolved": False,
                                    "isOutdated": False,
                                    "comments": {
                                        "nodes": [
                                            {"url": "https://github.com/test/pull/1#r3", "path": "file3.py", "line": 30}
                                        ]
                                    },
                                },
                            ],
                        }
                    }
                }
            }
        }
        mock_response = Mock()
        mock_response.json.return_value = mock_response_data
        mock_response.raise_for_status = Mock()

        mock_client = AsyncMock()
        mock_client.post.return_value = mock_response
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)

        pull_request_handler.github_webhook.get_unresolved_review_threads = (
            GithubWebhook.get_unresolved_review_threads.__get__(pull_request_handler.github_webhook)
        )
        pull_request_handler.github_webhook.repository_full_name = "test-org/test-repo"
        pull_request_handler.github_webhook.token = TEST_GITHUB_TOKEN

        with patch("webhook_server.libs.github_api.httpx.AsyncClient", return_value=mock_client):
            result = await pull_request_handler.github_webhook.get_unresolved_review_threads(pr_number=123)

        assert len(result) == 3
        assert result[0]["path"] == "file1.py"
        assert result[0]["isOutdated"] is False
        assert result[1]["path"] == "file2.py"
        assert result[1]["isOutdated"] is True
        assert result[2]["path"] == "file3.py"
        assert result[2]["isOutdated"] is False

    @pytest.mark.asyncio
    async def test_get_unresolved_review_threads_pagination(self, pull_request_handler: PullRequestHandler) -> None:
        """Test that pagination fetches threads across multiple pages."""
        page1_data = {
            "data": {
                "repository": {
                    "pullRequest": {
                        "reviewThreads": {
                            "pageInfo": {"hasNextPage": True, "endCursor": "cursor_abc"},
                            "nodes": [
                                {
                                    "isResolved": False,
                                    "isOutdated": False,
                                    "comments": {
                                        "nodes": [
                                            {"url": "https://github.com/test/pull/1#r1", "path": "page1.py", "line": 1}
                                        ]
                                    },
                                },
                            ],
                        }
                    }
                }
            }
        }
        page2_data = {
            "data": {
                "repository": {
                    "pullRequest": {
                        "reviewThreads": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "nodes": [
                                {
                                    "isResolved": False,
                                    "isOutdated": False,
                                    "comments": {
                                        "nodes": [
                                            {"url": "https://github.com/test/pull/1#r2", "path": "page2.py", "line": 2}
                                        ]
                                    },
                                },
                            ],
                        }
                    }
                }
            }
        }

        mock_response1 = Mock()
        mock_response1.json.return_value = page1_data
        mock_response1.raise_for_status = Mock()

        mock_response2 = Mock()
        mock_response2.json.return_value = page2_data
        mock_response2.raise_for_status = Mock()

        mock_client = AsyncMock()
        mock_client.post.side_effect = [mock_response1, mock_response2]
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)

        pull_request_handler.github_webhook.get_unresolved_review_threads = (
            GithubWebhook.get_unresolved_review_threads.__get__(pull_request_handler.github_webhook)
        )
        pull_request_handler.github_webhook.repository_full_name = "test-org/test-repo"
        pull_request_handler.github_webhook.token = TEST_GITHUB_TOKEN

        with patch("webhook_server.libs.github_api.httpx.AsyncClient", return_value=mock_client):
            result = await pull_request_handler.github_webhook.get_unresolved_review_threads(pr_number=123)

        assert len(result) == 2
        assert result[0]["path"] == "page1.py"
        assert result[0]["isOutdated"] is False
        assert result[1]["path"] == "page2.py"
        assert result[1]["isOutdated"] is False
        assert mock_client.post.call_count == 2
        # Verify second call used the cursor from first page
        second_call_json = mock_client.post.call_args_list[1][1]["json"]
        assert second_call_json["variables"]["cursor"] == "cursor_abc"

    @pytest.mark.asyncio
    async def test_get_unresolved_review_threads_empty_comments(self, pull_request_handler: PullRequestHandler) -> None:
        """Test that threads with empty comments arrays return None fields."""
        mock_response_data = {
            "data": {
                "repository": {
                    "pullRequest": {
                        "reviewThreads": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "nodes": [
                                {
                                    "isResolved": False,
                                    "isOutdated": False,
                                    "comments": {"nodes": []},
                                },
                            ],
                        }
                    }
                }
            }
        }
        mock_response = Mock()
        mock_response.json.return_value = mock_response_data
        mock_response.raise_for_status = Mock()

        mock_client = AsyncMock()
        mock_client.post.return_value = mock_response
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)

        pull_request_handler.github_webhook.get_unresolved_review_threads = (
            GithubWebhook.get_unresolved_review_threads.__get__(pull_request_handler.github_webhook)
        )
        pull_request_handler.github_webhook.repository_full_name = "test-org/test-repo"
        pull_request_handler.github_webhook.token = TEST_GITHUB_TOKEN

        with patch("webhook_server.libs.github_api.httpx.AsyncClient", return_value=mock_client):
            result = await pull_request_handler.github_webhook.get_unresolved_review_threads(pr_number=123)

        assert len(result) == 1
        assert result[0]["path"] is None
        assert result[0]["line"] is None
        assert result[0]["url"] is None
        assert result[0]["isOutdated"] is False

    @pytest.mark.asyncio
    async def test_get_unresolved_review_threads_api_error(self, pull_request_handler: PullRequestHandler) -> None:
        """Test that HTTP errors propagate (fail-fast)."""
        pull_request_handler.github_webhook.get_unresolved_review_threads = (
            GithubWebhook.get_unresolved_review_threads.__get__(pull_request_handler.github_webhook)
        )
        pull_request_handler.github_webhook.repository_full_name = "test-org/test-repo"
        pull_request_handler.github_webhook.token = TEST_GITHUB_TOKEN

        mock_response = Mock()
        mock_response.raise_for_status.side_effect = httpx.HTTPStatusError(
            "403 Forbidden", request=Mock(), response=Mock(status_code=403)
        )

        mock_client = AsyncMock()
        mock_client.post.return_value = mock_response
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)

        with patch("webhook_server.libs.github_api.httpx.AsyncClient", return_value=mock_client):
            with pytest.raises(httpx.HTTPStatusError):
                await pull_request_handler.github_webhook.get_unresolved_review_threads(pr_number=123)

    @pytest.mark.asyncio
    async def test_get_unresolved_review_threads_graphql_errors(self, pull_request_handler: PullRequestHandler) -> None:
        """Test that GraphQL errors raise ValueError (fail-fast)."""
        pull_request_handler.github_webhook.get_unresolved_review_threads = (
            GithubWebhook.get_unresolved_review_threads.__get__(pull_request_handler.github_webhook)
        )
        pull_request_handler.github_webhook.repository_full_name = "test-org/test-repo"
        pull_request_handler.github_webhook.token = TEST_GITHUB_TOKEN

        mock_response_data = {"errors": [{"message": "Field 'reviewThreads' doesn't exist on type 'PullRequest'"}]}
        mock_response = Mock()
        mock_response.json.return_value = mock_response_data
        mock_response.raise_for_status = Mock()

        mock_client = AsyncMock()
        mock_client.post.return_value = mock_response
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)

        with patch("webhook_server.libs.github_api.httpx.AsyncClient", return_value=mock_client):
            with pytest.raises(ValueError, match="GraphQL errors"):
                await pull_request_handler.github_webhook.get_unresolved_review_threads(pr_number=123)

    @pytest.mark.asyncio
    async def test_get_unresolved_review_threads_pr_not_found(self, pull_request_handler: PullRequestHandler) -> None:
        """Test that missing PR in response raises ValueError (fail-fast)."""
        pull_request_handler.github_webhook.get_unresolved_review_threads = (
            GithubWebhook.get_unresolved_review_threads.__get__(pull_request_handler.github_webhook)
        )
        pull_request_handler.github_webhook.repository_full_name = "test-org/test-repo"
        pull_request_handler.github_webhook.token = TEST_GITHUB_TOKEN

        mock_response_data = {"data": {"repository": {"pullRequest": None}}}
        mock_response = Mock()
        mock_response.json.return_value = mock_response_data
        mock_response.raise_for_status = Mock()

        mock_client = AsyncMock()
        mock_client.post.return_value = mock_response
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)

        with patch("webhook_server.libs.github_api.httpx.AsyncClient", return_value=mock_client):
            with pytest.raises(ValueError, match="Pull request #123 not found"):
                await pull_request_handler.github_webhook.get_unresolved_review_threads(pr_number=123)

    @pytest.mark.asyncio
    async def test_get_unresolved_review_threads_repo_not_found(self, pull_request_handler: PullRequestHandler) -> None:
        """Test that null repository in response raises ValueError (fail-fast)."""
        pull_request_handler.github_webhook.get_unresolved_review_threads = (
            GithubWebhook.get_unresolved_review_threads.__get__(pull_request_handler.github_webhook)
        )
        pull_request_handler.github_webhook.repository_full_name = "test-org/test-repo"
        pull_request_handler.github_webhook.token = TEST_GITHUB_TOKEN

        mock_response_data = {"data": {"repository": None}}
        mock_response = Mock()
        mock_response.json.return_value = mock_response_data
        mock_response.raise_for_status = Mock()

        mock_client = AsyncMock()
        mock_client.post.return_value = mock_response
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)

        with patch("webhook_server.libs.github_api.httpx.AsyncClient", return_value=mock_client):
            with pytest.raises(ValueError, match="Repository test-org/test-repo not found or inaccessible"):
                await pull_request_handler.github_webhook.get_unresolved_review_threads(pr_number=123)

    @pytest.mark.asyncio
    async def test_check_if_pr_approved_no_labels(self, pull_request_handler: PullRequestHandler) -> None:
        with (
            patch.object(
                pull_request_handler.owners_file_handler,
                "owners_data_for_changed_files",
                _owners_data_coroutine(),
            ),
            patch.object(pull_request_handler.github_webhook, "minimum_lgtm", 0),
            patch.object(pull_request_handler.owners_file_handler, "all_pull_request_approvers", []),
            patch.object(pull_request_handler.owners_file_handler, "root_approvers", []),
            patch.object(pull_request_handler.owners_file_handler, "root_reviewers", []),
            patch.object(pull_request_handler.owners_file_handler, "all_pull_request_reviewers", []),
        ):
            result = await pull_request_handler._check_if_pr_approved(labels=[])
            assert result == ""  # Empty string means no errors

    @pytest.mark.asyncio
    async def test_check_if_pr_approved_approved_label(self, pull_request_handler: PullRequestHandler) -> None:
        with (
            patch.object(
                pull_request_handler.owners_file_handler,
                "owners_data_for_changed_files",
                _owners_data_coroutine(),
            ),
            patch.object(pull_request_handler.github_webhook, "minimum_lgtm", 0),
            patch.object(pull_request_handler.owners_file_handler, "all_pull_request_approvers", []),
            patch.object(pull_request_handler.owners_file_handler, "root_approvers", []),
            patch.object(pull_request_handler.owners_file_handler, "root_reviewers", []),
            patch.object(pull_request_handler.owners_file_handler, "all_pull_request_reviewers", []),
        ):
            result = await pull_request_handler._check_if_pr_approved(labels=[f"{APPROVED_BY_LABEL_PREFIX}approver1"])
            assert result == ""  # Empty string means no errors

    @pytest.mark.asyncio
    async def test_check_if_pr_approved_lgtm_label(self, pull_request_handler: PullRequestHandler) -> None:
        with (
            patch.object(
                pull_request_handler.owners_file_handler,
                "owners_data_for_changed_files",
                _owners_data_coroutine(),
            ),
            patch.object(pull_request_handler.github_webhook, "minimum_lgtm", 0),
            patch.object(pull_request_handler.owners_file_handler, "all_pull_request_approvers", []),
            patch.object(pull_request_handler.owners_file_handler, "root_approvers", []),
            patch.object(pull_request_handler.owners_file_handler, "root_reviewers", []),
            patch.object(pull_request_handler.owners_file_handler, "all_pull_request_reviewers", []),
        ):
            result = await pull_request_handler._check_if_pr_approved(labels=[f"{LGTM_BY_LABEL_PREFIX}approver1"])
            assert result == ""  # Empty string means no errors

    @pytest.mark.asyncio
    async def test_check_if_pr_approved_changes_requested(self, pull_request_handler: PullRequestHandler) -> None:
        with (
            patch.object(
                pull_request_handler.owners_file_handler,
                "owners_data_for_changed_files",
                _owners_data_coroutine(),
            ),
            patch.object(pull_request_handler.github_webhook, "minimum_lgtm", 0),
            patch.object(pull_request_handler.owners_file_handler, "all_pull_request_approvers", []),
            patch.object(pull_request_handler.owners_file_handler, "root_approvers", []),
            patch.object(pull_request_handler.owners_file_handler, "root_reviewers", []),
            patch.object(pull_request_handler.owners_file_handler, "all_pull_request_reviewers", []),
        ):
            result = await pull_request_handler._check_if_pr_approved(
                labels=[f"{CHANGED_REQUESTED_BY_LABEL_PREFIX}reviewer1"]
            )
            assert result == ""  # Empty string means no errors

    @pytest.mark.asyncio
    async def test_check_if_pr_approved_commented(self, pull_request_handler: PullRequestHandler) -> None:
        with (
            patch.object(
                pull_request_handler.owners_file_handler,
                "owners_data_for_changed_files",
                _owners_data_coroutine(),
            ),
            patch.object(pull_request_handler.github_webhook, "minimum_lgtm", 0),
            patch.object(pull_request_handler.owners_file_handler, "all_pull_request_approvers", []),
            patch.object(pull_request_handler.owners_file_handler, "root_approvers", []),
            patch.object(pull_request_handler.owners_file_handler, "root_reviewers", []),
            patch.object(pull_request_handler.owners_file_handler, "all_pull_request_reviewers", []),
        ):
            result = await pull_request_handler._check_if_pr_approved(labels=[f"{COMMENTED_BY_LABEL_PREFIX}reviewer1"])
            assert result == ""  # Empty string means no errors

    @pytest.mark.asyncio
    async def test_check_if_pr_approved_lgtm_hyphenated_username(
        self, pull_request_handler: PullRequestHandler
    ) -> None:
        """Test that LGTM labels with hyphenated usernames are parsed correctly."""
        hyphenated_user = "Ahmad-Hafe"
        with (
            patch.object(
                pull_request_handler.owners_file_handler,
                "owners_data_for_changed_files",
                _owners_data_coroutine(),
            ),
            patch.object(pull_request_handler.github_webhook, "minimum_lgtm", 1),
            patch.object(pull_request_handler.owners_file_handler, "all_pull_request_approvers", []),
            patch.object(pull_request_handler.owners_file_handler, "root_approvers", []),
            patch.object(pull_request_handler.owners_file_handler, "root_reviewers", []),
            patch.object(pull_request_handler.owners_file_handler, "all_pull_request_reviewers", [hyphenated_user]),
            patch.object(pull_request_handler.github_webhook, "parent_committer", "someone-else"),
        ):
            result = await pull_request_handler._check_if_pr_approved(
                labels=[f"{LGTM_BY_LABEL_PREFIX}{hyphenated_user}"]
            )
            assert result == ""  # Hyphenated username should be recognized as a valid reviewer

    @pytest.mark.asyncio
    async def test_check_if_pr_approved_approved_hyphenated_username(
        self, pull_request_handler: PullRequestHandler
    ) -> None:
        """Test that approved labels with hyphenated usernames are parsed correctly."""
        hyphenated_user = "Ahmad-Hafe"
        with (
            patch.object(
                pull_request_handler.owners_file_handler,
                "owners_data_for_changed_files",
                _owners_data_coroutine(),
            ),
            patch.object(pull_request_handler.github_webhook, "minimum_lgtm", 0),
            patch.object(pull_request_handler.owners_file_handler, "all_pull_request_approvers", [hyphenated_user]),
            patch.object(pull_request_handler.owners_file_handler, "root_approvers", [hyphenated_user]),
            patch.object(pull_request_handler.owners_file_handler, "root_reviewers", []),
            patch.object(pull_request_handler.owners_file_handler, "all_pull_request_reviewers", []),
        ):
            result = await pull_request_handler._check_if_pr_approved(
                labels=[f"{APPROVED_BY_LABEL_PREFIX}{hyphenated_user}"]
            )
            assert result == ""  # Hyphenated username should be recognized as an approver

    def test_check_labels_for_can_be_merged_changes_requested_hyphenated_username(
        self, pull_request_handler: PullRequestHandler
    ) -> None:
        """Test that changes-requested labels with hyphenated usernames are parsed correctly."""
        hyphenated_user = "Ahmad-Hafe"
        with patch.object(pull_request_handler.owners_file_handler, "all_pull_request_approvers", [hyphenated_user]):
            result = pull_request_handler._check_labels_for_can_be_merged(
                labels=[f"{CHANGED_REQUESTED_BY_LABEL_PREFIX}{hyphenated_user}"]
            )
            assert "PR has changed requests from approvers" in result

    def test_check_labels_for_can_be_merged_approved(self, pull_request_handler: PullRequestHandler) -> None:
        # Mock the logic to return empty string (no errors) when appropriate
        with patch.object(pull_request_handler, "_check_if_pr_approved", return_value=""):
            result = pull_request_handler._check_labels_for_can_be_merged(
                labels=[f"{APPROVED_BY_LABEL_PREFIX}approver1"]
            )
            assert result == ""  # Empty string means no errors

    def test_check_labels_for_can_be_merged_changes_requested(self, pull_request_handler: PullRequestHandler) -> None:
        # Set up the conditions that trigger the error message
        with patch.object(pull_request_handler.owners_file_handler, "all_pull_request_approvers", ["reviewer1"]):
            result = pull_request_handler._check_labels_for_can_be_merged(
                labels=[f"{CHANGED_REQUESTED_BY_LABEL_PREFIX}reviewer1"]
            )
            assert "PR has changed requests from approvers" in result

    def test_check_labels_for_can_be_merged_commented(self, pull_request_handler: PullRequestHandler) -> None:
        # Mock the logic to return empty string (no errors) when appropriate
        with patch.object(pull_request_handler, "_check_if_pr_approved", return_value=""):
            result = pull_request_handler._check_labels_for_can_be_merged(
                labels=[f"{COMMENTED_BY_LABEL_PREFIX}reviewer1"]
            )
            assert result == ""  # Empty string means no errors

    def test_check_labels_for_can_be_merged_not_approved(self, pull_request_handler: PullRequestHandler) -> None:
        # Mock the logic to return empty string (no errors) when appropriate
        with patch.object(pull_request_handler, "_check_if_pr_approved", return_value=""):
            result = pull_request_handler._check_labels_for_can_be_merged(labels=["other-label"])
            assert result == ""  # Empty string means no errors

    @pytest.mark.asyncio
    async def test_check_if_pr_approved_lgtm_label_only_matches_prefix(
        self, pull_request_handler: PullRequestHandler
    ) -> None:
        """Test that only labels starting with LGTM prefix are counted as LGTM."""
        reviewer = "reviewer1"
        with (
            patch.object(
                pull_request_handler.owners_file_handler,
                "owners_data_for_changed_files",
                _owners_data_coroutine(),
            ),
            patch.object(pull_request_handler.github_webhook, "minimum_lgtm", 1),
            patch.object(pull_request_handler.owners_file_handler, "all_pull_request_approvers", []),
            patch.object(pull_request_handler.owners_file_handler, "root_approvers", []),
            patch.object(pull_request_handler.owners_file_handler, "root_reviewers", []),
            patch.object(pull_request_handler.owners_file_handler, "all_pull_request_reviewers", [reviewer]),
            patch.object(pull_request_handler.github_webhook, "parent_committer", "someone-else"),
        ):
            # Valid LGTM label starting with prefix should count
            result = await pull_request_handler._check_if_pr_approved(labels=[f"{LGTM_BY_LABEL_PREFIX}{reviewer}"])
            assert result == ""

            # Label containing prefix in the middle should NOT count
            result = await pull_request_handler._check_if_pr_approved(labels=[f"not-{LGTM_BY_LABEL_PREFIX}{reviewer}"])
            assert "Missing lgtm from reviewers" in result

    @pytest.mark.asyncio
    async def test_check_if_pr_approved_approved_label_only_matches_prefix(
        self, pull_request_handler: PullRequestHandler
    ) -> None:
        """Test that only labels starting with approved prefix are matched."""
        approver = "approver1"
        with (
            patch.object(
                pull_request_handler.owners_file_handler,
                "owners_data_for_changed_files",
                _owners_data_coroutine({"repo/OWNERS": {"approvers": [approver]}}),
            ),
            patch.object(pull_request_handler.github_webhook, "minimum_lgtm", 0),
            patch.object(pull_request_handler.owners_file_handler, "all_pull_request_approvers", [approver]),
            patch.object(pull_request_handler.owners_file_handler, "root_approvers", []),
            patch.object(pull_request_handler.owners_file_handler, "root_reviewers", []),
            patch.object(pull_request_handler.owners_file_handler, "all_pull_request_reviewers", []),
        ):
            result = await pull_request_handler._check_if_pr_approved(labels=[f"{APPROVED_BY_LABEL_PREFIX}{approver}"])
            assert result == ""

            result = await pull_request_handler._check_if_pr_approved(
                labels=[f"not-{APPROVED_BY_LABEL_PREFIX}{approver}"]
            )
            assert "Missing approved from approvers" in result

    def test_check_labels_for_can_be_merged_changes_requested_label_only_matches_prefix(
        self, pull_request_handler: PullRequestHandler
    ) -> None:
        """Test that only labels starting with changes-requested prefix are matched."""
        approver = "reviewer1"
        with patch.object(pull_request_handler.owners_file_handler, "all_pull_request_approvers", [approver]):
            # Valid changes-requested label should trigger the check
            result = pull_request_handler._check_labels_for_can_be_merged(
                labels=[f"{CHANGED_REQUESTED_BY_LABEL_PREFIX}{approver}"]
            )
            assert "PR has changed requests from approvers" in result

            # Label containing prefix in the middle should NOT trigger
            result = pull_request_handler._check_labels_for_can_be_merged(
                labels=[f"not-{CHANGED_REQUESTED_BY_LABEL_PREFIX}{approver}"]
            )
            assert result == ""

    @pytest.mark.asyncio
    async def test_skip_if_pull_request_already_merged_merged(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test skipping if pull request is already merged."""
        # Patch is_merged as a method that returns True
        with patch.object(mock_pull_request, "is_merged", new=Mock(return_value=True)):
            result = await pull_request_handler.skip_if_pull_request_already_merged(pull_request=mock_pull_request)
            assert result is True

    @pytest.mark.asyncio
    async def test_skip_if_pull_request_already_merged_not_merged(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test skipping if pull request is not merged."""
        # Patch is_merged as a method that returns False
        with patch.object(mock_pull_request, "is_merged", new=Mock(return_value=False)):
            result = await pull_request_handler.skip_if_pull_request_already_merged(pull_request=mock_pull_request)
            assert result is False

    @pytest.mark.asyncio
    async def test_delete_remote_tag_for_merged_or_closed_pr_without_tag(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test deleting remote tag for merged or closed PR without tag."""
        mock_pull_request.title = "Test PR"
        mock_pull_request.number = 123

        with patch.object(pull_request_handler.github_webhook, "build_and_push_container", False):
            await pull_request_handler.delete_remote_tag_for_merged_or_closed_pr(pull_request=mock_pull_request)
            # Should return early when build_and_push_container is False

    @pytest.mark.asyncio
    async def test_delete_remote_tag_for_merged_or_closed_pr_failed_deletion(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test deleting remote tag when deletion fails."""
        mock_pull_request.title = "Test PR"
        mock_pull_request.number = 123
        with (
            patch.object(pull_request_handler.github_webhook, "build_and_push_container", True),
            patch.object(
                pull_request_handler.github_webhook,
                "container_repository_and_tag",
                return_value="docker.io/org/repo:pr-123",
            ),
            patch.object(pull_request_handler.github_webhook, "container_repository", "docker.io/org/repo"),
            patch.object(pull_request_handler.github_webhook, "container_repository_username", "test"),
            patch.object(pull_request_handler.github_webhook, "container_repository_password", "test"),
            patch.object(
                pull_request_handler.runner_handler,
                "run_podman_command",
                new=AsyncMock(
                    side_effect=[(True, "", ""), (True, "tag exists", ""), (False, "out", "err"), (True, "", "")]
                ),
            ),
        ):
            await pull_request_handler.delete_remote_tag_for_merged_or_closed_pr(pull_request=mock_pull_request)
            # Verify error was logged
            assert pull_request_handler.logger.error.called

    @pytest.mark.asyncio
    async def test_delete_remote_tag_for_merged_or_closed_pr_login_failed(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test deleting remote tag when registry login fails."""
        mock_pull_request.title = "Test PR"
        mock_pull_request.number = 123
        with (
            patch.object(pull_request_handler.github_webhook, "build_and_push_container", True),
            patch.object(
                pull_request_handler.github_webhook,
                "container_repository_and_tag",
                return_value="docker.io/org/repo:pr-123",
            ),
            patch.object(pull_request_handler.github_webhook, "container_repository", "docker.io/org/repo"),
            patch.object(pull_request_handler.github_webhook, "container_repository_username", "test"),
            patch.object(pull_request_handler.github_webhook, "container_repository_password", "test"),
            patch.object(
                pull_request_handler.runner_handler,
                "run_podman_command",
                new=AsyncMock(return_value=(False, "login failed", "error")),
            ),
            patch.object(mock_pull_request, "create_issue_comment", new=Mock()),
        ):
            await pull_request_handler.delete_remote_tag_for_merged_or_closed_pr(pull_request=mock_pull_request)
            # Verify error was logged
            assert pull_request_handler.logger.error.called

    @pytest.mark.asyncio
    async def test_delete_remote_tag_for_merged_or_closed_pr_ghcr_success(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test deleting GHCR tag successfully."""
        mock_pull_request.title = "Test PR"
        mock_pull_request.number = 123
        mock_requester = Mock()
        mock_requester.requestJsonAndCheck = Mock(
            side_effect=[
                ({}, [{"id": 1, "metadata": {"container": {"tags": ["pr-123"]}}}]),
                None,  # DELETE call returns None
            ]
        )
        with (
            patch.object(pull_request_handler.github_webhook, "build_and_push_container", True),
            patch.object(
                pull_request_handler.github_webhook,
                "container_repository_and_tag",
                return_value="ghcr.io/org/repo:pr-123",
            ),
            patch.object(pull_request_handler.github_webhook, "container_repository", "ghcr.io/org/repo"),
            patch.object(pull_request_handler.github_webhook, "container_repository_password", ""),
            patch.object(pull_request_handler.github_webhook, "github_api", Mock(requester=mock_requester)),
            patch.object(pull_request_handler.github_webhook, "token", "test-token"),  # pragma: allowlist secret
            patch.object(mock_pull_request, "create_issue_comment", new=Mock()),
        ):
            await pull_request_handler.delete_remote_tag_for_merged_or_closed_pr(pull_request=mock_pull_request)
            assert mock_pull_request.create_issue_comment.called

    @pytest.mark.asyncio
    async def test_delete_remote_tag_for_merged_or_closed_pr_ghcr_users_scope_fallback(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test deleting GHCR tag when package is found under /users/{owner} scope (not /orgs/{owner})."""
        mock_pull_request.title = "Test PR"
        mock_pull_request.number = 123
        mock_requester = Mock()
        # First call to /orgs/{owner}/packages/... returns 404 (not found)
        # Second call to /users/{owner}/packages/... returns versions (found)
        # Third call is the DELETE operation
        org_404_exception = GithubException(404, {}, {})
        mock_requester.requestJsonAndCheck = Mock(
            side_effect=[
                org_404_exception,  # /orgs/{owner}/packages/... returns 404
                ({}, [{"id": 1, "metadata": {"container": {"tags": ["pr-123"]}}}]),  # /users/{owner}/packages/...
                None,  # DELETE call returns None
            ]
        )
        with (
            patch.object(pull_request_handler.github_webhook, "build_and_push_container", True),
            patch.object(
                pull_request_handler.github_webhook,
                "container_repository_and_tag",
                return_value="ghcr.io/org/repo:pr-123",
            ),
            patch.object(pull_request_handler.github_webhook, "container_repository", "ghcr.io/org/repo"),
            patch.object(pull_request_handler.github_webhook, "container_repository_password", ""),
            patch.object(pull_request_handler.github_webhook, "github_api", Mock(requester=mock_requester)),
            patch.object(pull_request_handler.github_webhook, "token", "test-token"),  # pragma: allowlist secret
            patch.object(mock_pull_request, "create_issue_comment", new=Mock()),
        ):
            await pull_request_handler.delete_remote_tag_for_merged_or_closed_pr(pull_request=mock_pull_request)
            # Verify the deletion was successful
            assert mock_pull_request.create_issue_comment.called
            # Verify requestJsonAndCheck was called 3 times (orgs GET, users GET, DELETE)
            assert mock_requester.requestJsonAndCheck.call_count == 3

    @pytest.mark.asyncio
    async def test_delete_remote_tag_for_merged_or_closed_pr_ghcr_package_not_found(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test deleting GHCR tag when package is not found (404)."""
        mock_pull_request.title = "Test PR"
        mock_pull_request.number = 123
        mock_requester = Mock()
        ex = GithubException(404, {}, {})
        mock_requester.requestJsonAndCheck = Mock(side_effect=ex)
        with (
            patch.object(pull_request_handler.github_webhook, "build_and_push_container", True),
            patch.object(
                pull_request_handler.github_webhook,
                "container_repository_and_tag",
                return_value="ghcr.io/org/repo:pr-123",
            ),
            patch.object(pull_request_handler.github_webhook, "container_repository", "ghcr.io/org/repo"),
            patch.object(pull_request_handler.github_webhook, "container_repository_password", ""),
            patch.object(pull_request_handler.github_webhook, "github_api", Mock(requester=mock_requester)),
            patch.object(pull_request_handler.github_webhook, "token", "test-token"),  # pragma: allowlist secret
        ):
            await pull_request_handler.delete_remote_tag_for_merged_or_closed_pr(pull_request=mock_pull_request)
            assert pull_request_handler.logger.warning.called

    @pytest.mark.asyncio
    async def test_delete_remote_tag_for_merged_or_closed_pr_ghcr_tag_not_found(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test deleting GHCR tag when tag is not found in package versions."""
        mock_pull_request.title = "Test PR"
        mock_pull_request.number = 123
        mock_requester = Mock()
        mock_requester.requestJsonAndCheck = Mock(
            return_value=({}, [{"id": 1, "metadata": {"container": {"tags": ["other-tag"]}}}])
        )
        with (
            patch.object(pull_request_handler.github_webhook, "build_and_push_container", True),
            patch.object(
                pull_request_handler.github_webhook,
                "container_repository_and_tag",
                return_value="ghcr.io/org/repo:pr-123",
            ),
            patch.object(pull_request_handler.github_webhook, "container_repository", "ghcr.io/org/repo"),
            patch.object(pull_request_handler.github_webhook, "container_repository_password", ""),
            patch.object(pull_request_handler.github_webhook, "github_api", Mock(requester=mock_requester)),
            patch.object(pull_request_handler.github_webhook, "token", "test-token"),  # pragma: allowlist secret
        ):
            await pull_request_handler.delete_remote_tag_for_merged_or_closed_pr(pull_request=mock_pull_request)
            assert pull_request_handler.logger.warning.called

    @pytest.mark.asyncio
    async def test_delete_remote_tag_for_merged_or_closed_pr_ghcr_api_failure(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test deleting GHCR tag when API call fails."""
        mock_pull_request.title = "Test PR"
        mock_pull_request.number = 123
        mock_requester = Mock()
        ex = GithubException(400, {}, {})
        mock_requester.requestJsonAndCheck = Mock(side_effect=ex)
        with (
            patch.object(pull_request_handler.github_webhook, "build_and_push_container", True),
            patch.object(
                pull_request_handler.github_webhook,
                "container_repository_and_tag",
                return_value="ghcr.io/org/repo:pr-123",
            ),
            patch.object(pull_request_handler.github_webhook, "container_repository", "ghcr.io/org/repo"),
            patch.object(pull_request_handler.github_webhook, "container_repository_password", ""),
            patch.object(pull_request_handler.github_webhook, "github_api", Mock(requester=mock_requester)),
            patch.object(pull_request_handler.github_webhook, "token", "test-token"),  # pragma: allowlist secret
        ):
            await pull_request_handler.delete_remote_tag_for_merged_or_closed_pr(pull_request=mock_pull_request)
            assert pull_request_handler.logger.error.called
            pull_request_handler.logger.exception.assert_not_called()

    @pytest.mark.asyncio
    async def test_delete_remote_tag_for_merged_or_closed_pr_ghcr_no_api(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test deleting GHCR tag when GitHub API is not available."""
        mock_pull_request.title = "Test PR"
        mock_pull_request.number = 123
        with (
            patch.object(pull_request_handler.github_webhook, "build_and_push_container", True),
            patch.object(
                pull_request_handler.github_webhook,
                "container_repository_and_tag",
                return_value="ghcr.io/org/repo:pr-123",
            ),
            patch.object(pull_request_handler.github_webhook, "container_repository", "ghcr.io/org/repo"),
            patch.object(pull_request_handler.github_webhook, "container_repository_password", ""),
            patch.object(pull_request_handler.github_webhook, "github_api", None),
            patch.object(pull_request_handler.github_webhook, "token", "test-token"),  # pragma: allowlist secret
        ):
            await pull_request_handler.delete_remote_tag_for_merged_or_closed_pr(pull_request=mock_pull_request)
            assert pull_request_handler.logger.error.called

    @pytest.mark.asyncio
    async def test_delete_remote_tag_for_merged_or_closed_pr_ghcr_invalid_format(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test deleting GHCR tag with invalid repository format."""
        mock_pull_request.title = "Test PR"
        mock_pull_request.number = 123
        mock_requester = Mock()
        with (
            patch.object(pull_request_handler.github_webhook, "build_and_push_container", True),
            patch.object(
                pull_request_handler.github_webhook,
                "container_repository_and_tag",
                return_value="ghcr.io/invalid:pr-123",
            ),
            patch.object(pull_request_handler.github_webhook, "container_repository", "ghcr.io/invalid"),
            patch.object(pull_request_handler.github_webhook, "container_repository_password", ""),
            patch.object(pull_request_handler.github_webhook, "github_api", Mock(requester=mock_requester)),
            patch.object(pull_request_handler.github_webhook, "token", "test-token"),  # pragma: allowlist secret
        ):
            # Directly call _delete_ghcr_tag_via_github_api to test invalid format check
            await pull_request_handler._delete_ghcr_tag_via_github_api(
                pull_request=mock_pull_request,
                repository_full_tag="ghcr.io/invalid:pr-123",
                pr_tag="pr-123",
            )
            assert pull_request_handler.logger.error.called

    @pytest.mark.asyncio
    async def test_delete_remote_tag_for_merged_or_closed_pr_ghcr_delete_404(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test deleting GHCR tag when version deletion returns 404 (already deleted)."""
        mock_pull_request.title = "Test PR"
        mock_pull_request.number = 123
        mock_requester = Mock()
        ex = GithubException(404, {}, {})
        mock_requester.requestJsonAndCheck = Mock(
            side_effect=[
                ({}, [{"id": 1, "metadata": {"container": {"tags": ["pr-123"]}}}]),
                ex,  # DELETE call returns 404
            ]
        )
        with (
            patch.object(pull_request_handler.github_webhook, "build_and_push_container", True),
            patch.object(
                pull_request_handler.github_webhook,
                "container_repository_and_tag",
                return_value="ghcr.io/org/repo:pr-123",
            ),
            patch.object(pull_request_handler.github_webhook, "container_repository", "ghcr.io/org/repo"),
            patch.object(pull_request_handler.github_webhook, "container_repository_password", ""),
            patch.object(pull_request_handler.github_webhook, "github_api", Mock(requester=mock_requester)),
            patch.object(pull_request_handler.github_webhook, "token", "test-token"),  # pragma: allowlist secret
            patch.object(mock_pull_request, "create_issue_comment", new=Mock()),
        ):
            await pull_request_handler.delete_remote_tag_for_merged_or_closed_pr(pull_request=mock_pull_request)
            assert pull_request_handler.logger.warning.called
            mock_pull_request.create_issue_comment.assert_not_called()

    @pytest.mark.asyncio
    async def test_delete_remote_tag_for_merged_or_closed_pr_ghcr_dedicated_container_token(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test GHCR deletion uses dedicated stripped container_repository_password token and closes client."""
        mock_pull_request.title = "Test PR"
        mock_pull_request.number = 123
        mock_ghcr_requester = Mock()
        mock_ghcr_requester.requestJsonAndCheck = Mock(
            side_effect=[
                ({}, [{"id": 42, "metadata": {"container": {"tags": ["pr-123"]}}}]),
                None,
            ]
        )
        mock_ghcr_client = Mock(requester=mock_ghcr_requester)
        mock_fallback_requester = Mock()

        with (
            patch.object(pull_request_handler.github_webhook, "build_and_push_container", True),
            patch.object(
                pull_request_handler.github_webhook,
                "container_repository_and_tag",
                return_value="ghcr.io/org/repo:pr-123",
            ),
            patch.object(pull_request_handler.github_webhook, "container_repository", "ghcr.io/org/repo"),
            patch.object(
                pull_request_handler.github_webhook,
                "container_repository_password",
                "  ghp_container_secret_token  ",  # pragma: allowlist secret
            ),
            patch.object(pull_request_handler.github_webhook, "github_api", Mock(requester=mock_fallback_requester)),
            patch.object(pull_request_handler.github_webhook, "token", "fallback-token"),  # pragma: allowlist secret
            patch.object(mock_pull_request, "create_issue_comment", new=Mock()),
            patch(
                "webhook_server.libs.handlers.pull_request_handler.get_github_client",
                return_value=mock_ghcr_client,
            ) as mock_get_github_client,
        ):
            await pull_request_handler.delete_remote_tag_for_merged_or_closed_pr(pull_request=mock_pull_request)

            mock_get_github_client.assert_called_once_with(
                "ghp_container_secret_token"  # pragma: allowlist secret
            )
            assert mock_ghcr_requester.requestJsonAndCheck.call_count == 2
            mock_fallback_requester.requestJsonAndCheck.assert_not_called()
            mock_ghcr_client.close.assert_called_once()
            mock_pull_request.create_issue_comment.assert_called_once_with(
                "Successfully removed PR tag: ghcr.io/org/repo:pr-123."
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("container_password", ["", "   ", None])
    async def test_delete_remote_tag_for_merged_or_closed_pr_ghcr_fallback_on_blank_password(
        self,
        pull_request_handler: PullRequestHandler,
        mock_pull_request: Mock,
        container_password: str | None,
    ) -> None:
        """Test GHCR deletion falls back to github_api.requester when container_repository_password is blank."""
        mock_pull_request.title = "Test PR"
        mock_pull_request.number = 123
        mock_requester = Mock()
        mock_requester.requestJsonAndCheck = Mock(
            side_effect=[
                ({}, [{"id": 1, "metadata": {"container": {"tags": ["pr-123"]}}}]),
                None,
            ]
        )

        with (
            patch.object(pull_request_handler.github_webhook, "build_and_push_container", True),
            patch.object(
                pull_request_handler.github_webhook,
                "container_repository_and_tag",
                return_value="ghcr.io/org/repo:pr-123",
            ),
            patch.object(pull_request_handler.github_webhook, "container_repository", "ghcr.io/org/repo"),
            patch.object(pull_request_handler.github_webhook, "container_repository_password", container_password),
            patch.object(pull_request_handler.github_webhook, "github_api", Mock(requester=mock_requester)),
            patch.object(pull_request_handler.github_webhook, "token", "fallback-token"),  # pragma: allowlist secret
            patch.object(mock_pull_request, "create_issue_comment", new=Mock()),
            patch("webhook_server.libs.handlers.pull_request_handler.get_github_client") as mock_get_github_client,
        ):
            await pull_request_handler.delete_remote_tag_for_merged_or_closed_pr(pull_request=mock_pull_request)

            mock_get_github_client.assert_not_called()
            assert mock_requester.requestJsonAndCheck.call_count == 2
            mock_pull_request.create_issue_comment.assert_called_once()

    @pytest.mark.asyncio
    async def test_delete_remote_tag_for_merged_or_closed_pr_ghcr_stops_pagination_on_page_1_match(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test GHCR pagination stops immediately after page 1 when pr-123 is found on a full page."""
        mock_pull_request.title = "Test PR"
        mock_pull_request.number = 123
        page_1 = [
            {"id": idx, "metadata": {"container": {"tags": ["pr-123"] if idx == 50 else [f"other-{idx}"]}}}
            for idx in range(1, 101)
        ]
        mock_requester = Mock()
        mock_requester.requestJsonAndCheck = Mock(
            side_effect=[
                ({}, page_1),
                None,
            ]
        )

        with (
            patch.object(pull_request_handler.github_webhook, "build_and_push_container", True),
            patch.object(
                pull_request_handler.github_webhook,
                "container_repository_and_tag",
                return_value="ghcr.io/org/repo:pr-123",
            ),
            patch.object(pull_request_handler.github_webhook, "container_repository", "ghcr.io/org/repo"),
            patch.object(pull_request_handler.github_webhook, "container_repository_password", ""),
            patch.object(pull_request_handler.github_webhook, "github_api", Mock(requester=mock_requester)),
            patch.object(pull_request_handler.github_webhook, "token", "test-token"),  # pragma: allowlist secret
            patch.object(mock_pull_request, "create_issue_comment", new=Mock()),
        ):
            await pull_request_handler.delete_remote_tag_for_merged_or_closed_pr(pull_request=mock_pull_request)

            assert mock_requester.requestJsonAndCheck.call_count == 2
            assert mock_requester.requestJsonAndCheck.call_args_list == [
                call("GET", "/orgs/org/packages/container/repo/versions", parameters={"per_page": 100, "page": 1}),
                call("DELETE", "/orgs/org/packages/container/repo/versions/50"),
            ]
            mock_pull_request.create_issue_comment.assert_called_once_with(
                "Successfully removed PR tag: ghcr.io/org/repo:pr-123."
            )

    @pytest.mark.asyncio
    async def test_delete_remote_tag_for_merged_or_closed_pr_ghcr_multipage_lookup(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test GHCR pagination fetches page 2 and stops early without fetching page 3 once pr-123 is found."""
        mock_pull_request.title = "Test PR"
        mock_pull_request.number = 123
        page_1 = [{"id": idx, "metadata": {"container": {"tags": [f"other-{idx}"]}}} for idx in range(1, 101)]
        page_2 = [
            {"id": idx, "metadata": {"container": {"tags": ["pr-123"] if idx == 150 else [f"other-{idx}"]}}}
            for idx in range(101, 201)
        ]
        mock_requester = Mock()
        mock_requester.requestJsonAndCheck = Mock(
            side_effect=[
                ({}, page_1),
                ({}, page_2),
                None,
            ]
        )

        with (
            patch.object(pull_request_handler.github_webhook, "build_and_push_container", True),
            patch.object(
                pull_request_handler.github_webhook,
                "container_repository_and_tag",
                return_value="ghcr.io/org/repo:pr-123",
            ),
            patch.object(pull_request_handler.github_webhook, "container_repository", "ghcr.io/org/repo"),
            patch.object(pull_request_handler.github_webhook, "container_repository_password", ""),
            patch.object(pull_request_handler.github_webhook, "github_api", Mock(requester=mock_requester)),
            patch.object(pull_request_handler.github_webhook, "token", "test-token"),  # pragma: allowlist secret
            patch.object(mock_pull_request, "create_issue_comment", new=Mock()),
        ):
            await pull_request_handler.delete_remote_tag_for_merged_or_closed_pr(pull_request=mock_pull_request)

            assert mock_requester.requestJsonAndCheck.call_count == 3
            assert mock_requester.requestJsonAndCheck.call_args_list == [
                call("GET", "/orgs/org/packages/container/repo/versions", parameters={"per_page": 100, "page": 1}),
                call("GET", "/orgs/org/packages/container/repo/versions", parameters={"per_page": 100, "page": 2}),
                call("DELETE", "/orgs/org/packages/container/repo/versions/150"),
            ]
            mock_pull_request.create_issue_comment.assert_called_once_with(
                "Successfully removed PR tag: ghcr.io/org/repo:pr-123."
            )

    @pytest.mark.asyncio
    async def test_delete_remote_tag_for_merged_or_closed_pr_ghcr_multipage_empty_second_page(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test GHCR pagination stops cleanly on an empty page after a full 100-item page."""
        mock_pull_request.title = "Test PR"
        mock_pull_request.number = 123
        page_1 = [{"id": idx, "metadata": {"container": {"tags": [f"other-{idx}"]}}} for idx in range(1, 101)]
        mock_requester = Mock()
        mock_requester.requestJsonAndCheck = Mock(
            side_effect=[
                ({}, page_1),
                ({}, []),
            ]
        )

        with (
            patch.object(pull_request_handler.github_webhook, "build_and_push_container", True),
            patch.object(
                pull_request_handler.github_webhook,
                "container_repository_and_tag",
                return_value="ghcr.io/org/repo:pr-123",
            ),
            patch.object(pull_request_handler.github_webhook, "container_repository", "ghcr.io/org/repo"),
            patch.object(pull_request_handler.github_webhook, "container_repository_password", ""),
            patch.object(pull_request_handler.github_webhook, "github_api", Mock(requester=mock_requester)),
            patch.object(pull_request_handler.github_webhook, "token", "test-token"),  # pragma: allowlist secret
            patch.object(mock_pull_request, "create_issue_comment", new=Mock()),
        ):
            await pull_request_handler.delete_remote_tag_for_merged_or_closed_pr(pull_request=mock_pull_request)

            assert mock_requester.requestJsonAndCheck.call_args_list == [
                call("GET", "/orgs/org/packages/container/repo/versions", parameters={"per_page": 100, "page": 1}),
                call("GET", "/orgs/org/packages/container/repo/versions", parameters={"per_page": 100, "page": 2}),
            ]
            pull_request_handler.logger.warning.assert_called_once_with(
                "[TEST] Tag pr-123 not found in package repo versions"
            )
            mock_pull_request.create_issue_comment.assert_not_called()

    @pytest.mark.asyncio
    async def test_delete_remote_tag_for_merged_or_closed_pr_ghcr_deduplicates_version_ids(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test duplicate matching version IDs within a page are deleted only once."""
        mock_pull_request.title = "Test PR"
        mock_pull_request.number = 123
        page_1 = [
            {"id": 50, "metadata": {"container": {"tags": ["pr-123"]}}},
            {"id": 50, "metadata": {"container": {"tags": ["pr-123"]}}},
            {"id": 51, "metadata": {"container": {"tags": ["other-51"]}}},
        ]
        mock_requester = Mock()
        mock_requester.requestJsonAndCheck = Mock(
            side_effect=[
                ({}, page_1),
                None,
            ]
        )

        with (
            patch.object(pull_request_handler.github_webhook, "build_and_push_container", True),
            patch.object(
                pull_request_handler.github_webhook,
                "container_repository_and_tag",
                return_value="ghcr.io/org/repo:pr-123",
            ),
            patch.object(pull_request_handler.github_webhook, "container_repository", "ghcr.io/org/repo"),
            patch.object(pull_request_handler.github_webhook, "container_repository_password", ""),
            patch.object(pull_request_handler.github_webhook, "github_api", Mock(requester=mock_requester)),
            patch.object(pull_request_handler.github_webhook, "token", "test-token"),  # pragma: allowlist secret
            patch.object(mock_pull_request, "create_issue_comment", new=Mock()),
        ):
            await pull_request_handler.delete_remote_tag_for_merged_or_closed_pr(pull_request=mock_pull_request)

            assert mock_requester.requestJsonAndCheck.call_args_list == [
                call("GET", "/orgs/org/packages/container/repo/versions", parameters={"per_page": 100, "page": 1}),
                call("DELETE", "/orgs/org/packages/container/repo/versions/50"),
            ]
            mock_pull_request.create_issue_comment.assert_called_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("version_tags", "shared_tag"),
        [
            (["pr-123", "latest"], "latest"),
            (["pr-123", "v1.2.3"], "v1.2.3"),
            (["pr-123", "pr-456"], "pr-456"),
        ],
    )
    async def test_delete_remote_tag_for_merged_or_closed_pr_ghcr_skips_shared_tags(
        self,
        pull_request_handler: PullRequestHandler,
        mock_pull_request: Mock,
        version_tags: list[str],
        shared_tag: str,
    ) -> None:
        """Test GHCR version deletion is skipped when version is shared with other tags."""
        mock_pull_request.title = "Test PR"
        mock_pull_request.number = 123
        mock_requester = Mock()
        mock_requester.requestJsonAndCheck = Mock(
            return_value=({}, [{"id": 7, "metadata": {"container": {"tags": version_tags}}}])
        )

        with (
            patch.object(pull_request_handler.github_webhook, "build_and_push_container", True),
            patch.object(
                pull_request_handler.github_webhook,
                "container_repository_and_tag",
                return_value="ghcr.io/org/repo:pr-123",
            ),
            patch.object(pull_request_handler.github_webhook, "container_repository", "ghcr.io/org/repo"),
            patch.object(pull_request_handler.github_webhook, "container_repository_password", ""),
            patch.object(pull_request_handler.github_webhook, "github_api", Mock(requester=mock_requester)),
            patch.object(pull_request_handler.github_webhook, "token", "test-token"),  # pragma: allowlist secret
            patch.object(mock_pull_request, "create_issue_comment", new=Mock()),
        ):
            await pull_request_handler.delete_remote_tag_for_merged_or_closed_pr(pull_request=mock_pull_request)

            assert mock_requester.requestJsonAndCheck.call_count == 1
            pull_request_handler.logger.warning.assert_called_once()
            warning_msg = pull_request_handler.logger.warning.call_args[0][0]
            assert shared_tag in warning_msg
            mock_pull_request.create_issue_comment.assert_not_called()

    @pytest.mark.asyncio
    async def test_delete_remote_tag_for_merged_or_closed_pr_ghcr_github_exception_redacts_secret(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test GithubException logs status and redacted data and closes dedicated GHCR client."""
        mock_pull_request.title = "Test PR"
        mock_pull_request.number = 123
        secret = "ghp_super_secret_ghcr_token"  # pragma: allowlist secret
        mock_ghcr_requester = Mock()
        mock_ghcr_requester.requestJsonAndCheck = Mock(
            side_effect=GithubException(403, {"message": "Forbidden", "leak": secret}, {})
        )
        mock_ghcr_client = Mock(requester=mock_ghcr_requester)

        with (
            patch.object(pull_request_handler.github_webhook, "build_and_push_container", True),
            patch.object(
                pull_request_handler.github_webhook,
                "container_repository_and_tag",
                return_value="ghcr.io/org/repo:pr-123",
            ),
            patch.object(pull_request_handler.github_webhook, "container_repository", "ghcr.io/org/repo"),
            patch.object(pull_request_handler.github_webhook, "container_repository_password", secret),
            patch.object(pull_request_handler.github_webhook, "mask_sensitive", True),
            patch(
                "webhook_server.libs.handlers.pull_request_handler.get_github_client",
                return_value=mock_ghcr_client,
            ),
        ):
            await pull_request_handler.delete_remote_tag_for_merged_or_closed_pr(pull_request=mock_pull_request)

            pull_request_handler.logger.error.assert_called_once()
            pull_request_handler.logger.exception.assert_not_called()
            log_msg = pull_request_handler.logger.error.call_args[0][0]
            assert "status=403" in log_msg
            assert "Forbidden" in log_msg
            assert "***REDACTED***" in log_msg
            assert secret not in log_msg
            mock_ghcr_client.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_delete_remote_tag_for_merged_or_closed_pr_ghcr_generic_exception_redacts_secret(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test generic Exception redacts secret in log message and closes dedicated GHCR client."""
        mock_pull_request.title = "Test PR"
        mock_pull_request.number = 123
        secret = "ghp_super_secret_ghcr_token"  # pragma: allowlist secret
        mock_ghcr_requester = Mock()
        mock_ghcr_requester.requestJsonAndCheck = Mock(side_effect=RuntimeError(f"boom {secret}"))
        mock_ghcr_client = Mock(requester=mock_ghcr_requester)

        with (
            patch.object(pull_request_handler.github_webhook, "build_and_push_container", True),
            patch.object(
                pull_request_handler.github_webhook,
                "container_repository_and_tag",
                return_value="ghcr.io/org/repo:pr-123",
            ),
            patch.object(pull_request_handler.github_webhook, "container_repository", "ghcr.io/org/repo"),
            patch.object(pull_request_handler.github_webhook, "container_repository_password", secret),
            patch.object(pull_request_handler.github_webhook, "mask_sensitive", True),
            patch(
                "webhook_server.libs.handlers.pull_request_handler.get_github_client",
                return_value=mock_ghcr_client,
            ),
        ):
            await pull_request_handler.delete_remote_tag_for_merged_or_closed_pr(pull_request=mock_pull_request)

            pull_request_handler.logger.error.assert_called_once()
            pull_request_handler.logger.exception.assert_not_called()
            log_msg = pull_request_handler.logger.error.call_args[0][0]
            assert "boom" in log_msg
            assert "***REDACTED***" in log_msg
            assert secret not in log_msg
            mock_ghcr_client.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_delete_remote_tag_for_merged_or_closed_pr_ghcr_exception_no_redaction_when_mask_disabled(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test GithubException data is not redacted when mask_sensitive is False."""
        mock_pull_request.title = "Test PR"
        mock_pull_request.number = 123
        secret = "ghp_super_secret_ghcr_token"  # pragma: allowlist secret
        mock_ghcr_requester = Mock()
        mock_ghcr_requester.requestJsonAndCheck = Mock(
            side_effect=GithubException(403, {"message": "Forbidden", "leak": secret}, {})
        )
        mock_ghcr_client = Mock(requester=mock_ghcr_requester)

        with (
            patch.object(pull_request_handler.github_webhook, "build_and_push_container", True),
            patch.object(
                pull_request_handler.github_webhook,
                "container_repository_and_tag",
                return_value="ghcr.io/org/repo:pr-123",
            ),
            patch.object(pull_request_handler.github_webhook, "container_repository", "ghcr.io/org/repo"),
            patch.object(pull_request_handler.github_webhook, "container_repository_password", secret),
            patch.object(pull_request_handler.github_webhook, "mask_sensitive", False),
            patch(
                "webhook_server.libs.handlers.pull_request_handler.get_github_client",
                return_value=mock_ghcr_client,
            ),
        ):
            await pull_request_handler.delete_remote_tag_for_merged_or_closed_pr(pull_request=mock_pull_request)

            pull_request_handler.logger.error.assert_called_once()
            pull_request_handler.logger.exception.assert_not_called()
            log_msg = pull_request_handler.logger.error.call_args[0][0]
            assert "status=403" in log_msg
            assert "Forbidden" in log_msg
            assert secret in log_msg
            assert "***REDACTED***" not in log_msg
            mock_ghcr_client.close.assert_called_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "exception_factory",
        [
            pytest.param(
                lambda token: GithubException(403, {"message": "Forbidden", "leak": token}, {}),
                id="github-exception",
            ),
            pytest.param(
                lambda token: RuntimeError(f"boom {token}"),
                id="generic-exception",
            ),
        ],
    )
    async def test_delete_remote_tag_for_merged_or_closed_pr_ghcr_real_logger_redacts_exception_and_traceback(
        self,
        pull_request_handler: PullRequestHandler,
        mock_pull_request: Mock,
        exception_factory: Callable[[str], Exception],
    ) -> None:
        """Test real logging output redacts secrets in message and traceback with no exc_info attached."""
        mock_pull_request.title = "Test PR"
        mock_pull_request.number = 123
        secret = "ghp_super_secret_ghcr_token"  # pragma: allowlist secret
        mock_ghcr_requester = Mock()
        mock_ghcr_requester.requestJsonAndCheck = Mock(side_effect=exception_factory(secret))
        mock_ghcr_client = Mock(requester=mock_ghcr_requester)

        stream = io.StringIO()
        records: list[logging.LogRecord] = []

        def _capture_record(record: logging.LogRecord) -> bool:
            records.append(record)
            return True

        real_logger = logging.Logger("test-ghcr-redaction", level=logging.DEBUG)
        real_logger.propagate = False
        handler = logging.StreamHandler(stream)
        handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
        handler.addFilter(_capture_record)
        real_logger.addHandler(handler)

        with (
            patch.object(pull_request_handler, "logger", real_logger),
            patch.object(pull_request_handler.github_webhook, "build_and_push_container", True),
            patch.object(
                pull_request_handler.github_webhook,
                "container_repository_and_tag",
                return_value="ghcr.io/org/repo:pr-123",
            ),
            patch.object(pull_request_handler.github_webhook, "container_repository", "ghcr.io/org/repo"),
            patch.object(pull_request_handler.github_webhook, "container_repository_password", secret),
            patch.object(pull_request_handler.github_webhook, "mask_sensitive", True),
            patch(
                "webhook_server.libs.handlers.pull_request_handler.get_github_client",
                return_value=mock_ghcr_client,
            ),
        ):
            await pull_request_handler.delete_remote_tag_for_merged_or_closed_pr(pull_request=mock_pull_request)

        formatted_output = stream.getvalue()
        assert "***REDACTED***" in formatted_output
        assert secret not in formatted_output
        assert "Traceback (most recent call last):" in formatted_output
        error_records = [record for record in records if record.levelno == logging.ERROR]
        assert len(error_records) == 1
        assert error_records[0].exc_info is None
        mock_ghcr_client.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_close_issue_for_merged_or_closed_pr_without_issue(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test closing issue for merged or closed PR without issue."""
        mock_pull_request.title = "Test PR"

        with patch.object(pull_request_handler.repository, "get_issues", return_value=[]):
            await pull_request_handler.close_issue_for_merged_or_closed_pr(
                pull_request=mock_pull_request, hook_action="closed"
            )
            # Should not find any matching issues

    # /reprocess command tests

    @pytest.mark.asyncio
    async def test_process_command_reprocess_merged_pr(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test /reprocess command on merged PR - should reject and skip."""
        # Mock is_merged to return True
        with (
            patch.object(mock_pull_request, "is_merged", new=Mock(return_value=True)),
            patch.object(
                pull_request_handler, "process_new_or_reprocess_pull_request", new=AsyncMock()
            ) as mock_process_new,
        ):
            await pull_request_handler.process_command_reprocess(pull_request=mock_pull_request)

            # Verify is_merged was checked
            mock_pull_request.is_merged.assert_called_once()

            # Verify workflow was NOT executed
            mock_process_new.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_process_command_reprocess_open_pr_success(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test /reprocess command on open PR - should trigger full workflow."""
        # Mock is_merged to return False
        with (
            patch.object(mock_pull_request, "is_merged", new=Mock(return_value=False)),
            patch.object(
                pull_request_handler, "process_new_or_reprocess_pull_request", new=AsyncMock()
            ) as mock_process_new,
        ):
            await pull_request_handler.process_command_reprocess(pull_request=mock_pull_request)

            # Verify is_merged was checked
            mock_pull_request.is_merged.assert_called_once()

            # Verify workflow was executed
            mock_process_new.assert_awaited_once_with(pull_request=mock_pull_request)

    @pytest.mark.asyncio
    async def test_welcome_comment_exists_true(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test _welcome_comment_exists returns True when welcome message exists."""
        mock_comment = Mock()
        mock_comment.body = f"Some text {pull_request_handler.github_webhook.issue_url_for_welcome_msg} more text"

        with patch.object(mock_pull_request, "get_issue_comments", return_value=[mock_comment]):
            result = await pull_request_handler._welcome_comment_exists(pull_request=mock_pull_request)
            assert result is True

    @pytest.mark.asyncio
    async def test_welcome_comment_exists_false(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test _welcome_comment_exists returns False when no welcome message."""
        mock_comment = Mock()
        mock_comment.body = "Regular comment without welcome URL"

        with patch.object(mock_pull_request, "get_issue_comments", return_value=[mock_comment]):
            result = await pull_request_handler._welcome_comment_exists(pull_request=mock_pull_request)
            assert result is False

    @pytest.mark.asyncio
    async def test_welcome_comment_exists_empty_comments(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test _welcome_comment_exists returns False when no comments."""
        with patch.object(mock_pull_request, "get_issue_comments", return_value=[]):
            result = await pull_request_handler._welcome_comment_exists(pull_request=mock_pull_request)
            assert result is False

    @pytest.mark.asyncio
    async def test_tracking_issue_exists_true(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test _tracking_issue_exists returns True when tracking issue exists."""
        mock_pull_request.number = 123
        expected_body = pull_request_handler._generate_issue_body(pull_request=mock_pull_request)

        mock_issue = Mock()
        mock_issue.body = expected_body

        with patch.object(pull_request_handler.repository, "get_issues", return_value=[mock_issue]):
            result = await pull_request_handler._tracking_issue_exists(pull_request=mock_pull_request)
            assert result is True

    @pytest.mark.asyncio
    async def test_tracking_issue_exists_false(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test _tracking_issue_exists returns False when no tracking issue."""
        mock_issue = Mock()
        mock_issue.body = "Some other issue body"

        with patch.object(pull_request_handler.repository, "get_issues", return_value=[mock_issue]):
            result = await pull_request_handler._tracking_issue_exists(pull_request=mock_pull_request)
            assert result is False

    @pytest.mark.asyncio
    async def test_tracking_issue_exists_empty_issues(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test _tracking_issue_exists returns False when no issues."""
        with patch.object(pull_request_handler.repository, "get_issues", return_value=[]):
            result = await pull_request_handler._tracking_issue_exists(pull_request=mock_pull_request)
            assert result is False

    @pytest.mark.asyncio
    async def test_process_new_or_reprocess_pull_request_full_workflow(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test process_new_or_reprocess_pull_request - full workflow without duplicates."""
        # Mock welcome message and tracking issue don't exist
        with (
            patch.object(
                pull_request_handler, "_welcome_comment_exists", new=AsyncMock(return_value=False)
            ) as mock_welcome_check,
            patch.object(
                pull_request_handler, "_tracking_issue_exists", new=AsyncMock(return_value=False)
            ) as mock_issue_check,
            patch.object(mock_pull_request, "create_issue_comment", new=Mock()) as mock_comment,
            patch.object(
                pull_request_handler, "create_issue_for_new_pull_request", new=AsyncMock()
            ) as mock_create_issue,
            patch.object(pull_request_handler, "set_wip_label_based_on_title", new=AsyncMock()) as mock_wip,
            patch.object(
                pull_request_handler, "process_opened_or_synchronize_pull_request", new=AsyncMock()
            ) as mock_process,
            patch.object(pull_request_handler, "set_pull_request_automerge", new=AsyncMock()) as mock_automerge,
        ):
            await pull_request_handler.process_new_or_reprocess_pull_request(pull_request=mock_pull_request)

            # Verify duplicate checks were called
            mock_welcome_check.assert_awaited_once_with(pull_request=mock_pull_request)
            mock_issue_check.assert_awaited_once_with(pull_request=mock_pull_request)

            # Verify welcome message was created with the correct marker
            mock_comment.assert_called_once()
            assert pull_request_handler.github_webhook.issue_url_for_welcome_msg in mock_comment.call_args[1]["body"]

            # Verify tracking issue was created
            mock_create_issue.assert_awaited_once_with(pull_request=mock_pull_request)

            # Verify other tasks were executed
            mock_wip.assert_awaited_once_with(pull_request=mock_pull_request)
            mock_process.assert_awaited_once_with(pull_request=mock_pull_request)
            mock_automerge.assert_awaited_once_with(pull_request=mock_pull_request)

    @pytest.mark.asyncio
    async def test_process_new_or_reprocess_pull_request_skip_welcome_duplicate(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test process_new_or_reprocess_pull_request - skip welcome if already exists."""
        # Mock welcome message exists, tracking issue doesn't
        with (
            patch.object(
                pull_request_handler, "_welcome_comment_exists", new=AsyncMock(return_value=True)
            ) as mock_welcome_check,
            patch.object(pull_request_handler, "_tracking_issue_exists", new=AsyncMock(return_value=False)),
            patch.object(mock_pull_request, "create_issue_comment", new=Mock()) as mock_comment,
            patch.object(pull_request_handler, "create_issue_for_new_pull_request", new=AsyncMock()),
            patch.object(pull_request_handler, "set_wip_label_based_on_title", new=AsyncMock()),
            patch.object(pull_request_handler, "process_opened_or_synchronize_pull_request", new=AsyncMock()),
            patch.object(pull_request_handler, "set_pull_request_automerge", new=AsyncMock()),
        ):
            await pull_request_handler.process_new_or_reprocess_pull_request(pull_request=mock_pull_request)

            # Verify welcome check was called
            mock_welcome_check.assert_awaited_once_with(pull_request=mock_pull_request)

            # Verify welcome message was NOT created (already exists)
            mock_comment.assert_not_called()

    @pytest.mark.asyncio
    async def test_process_new_or_reprocess_pull_request_skip_issue_duplicate(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test process_new_or_reprocess_pull_request - skip tracking issue if already exists."""
        # Mock welcome doesn't exist, tracking issue exists
        with (
            patch.object(pull_request_handler, "_welcome_comment_exists", new=AsyncMock(return_value=False)),
            patch.object(
                pull_request_handler, "_tracking_issue_exists", new=AsyncMock(return_value=True)
            ) as mock_issue_check,
            patch.object(mock_pull_request, "create_issue_comment", new=Mock()),
            patch.object(
                pull_request_handler, "create_issue_for_new_pull_request", new=AsyncMock()
            ) as mock_create_issue,
            patch.object(pull_request_handler, "set_wip_label_based_on_title", new=AsyncMock()),
            patch.object(pull_request_handler, "process_opened_or_synchronize_pull_request", new=AsyncMock()),
            patch.object(pull_request_handler, "set_pull_request_automerge", new=AsyncMock()),
        ):
            await pull_request_handler.process_new_or_reprocess_pull_request(pull_request=mock_pull_request)

            # Verify issue check was called
            mock_issue_check.assert_awaited_once_with(pull_request=mock_pull_request)

            # Verify tracking issue was NOT created (already exists)
            mock_create_issue.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_process_new_or_reprocess_pull_request_skip_both_duplicates(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test process_new_or_reprocess_pull_request - skip both welcome and issue if exist."""
        # Mock both already exist
        with (
            patch.object(pull_request_handler, "_welcome_comment_exists", new=AsyncMock(return_value=True)),
            patch.object(pull_request_handler, "_tracking_issue_exists", new=AsyncMock(return_value=True)),
            patch.object(mock_pull_request, "create_issue_comment", new=Mock()) as mock_comment,
            patch.object(
                pull_request_handler, "create_issue_for_new_pull_request", new=AsyncMock()
            ) as mock_create_issue,
            patch.object(pull_request_handler, "set_wip_label_based_on_title", new=AsyncMock()) as mock_wip,
            patch.object(
                pull_request_handler, "process_opened_or_synchronize_pull_request", new=AsyncMock()
            ) as mock_process,
            patch.object(pull_request_handler, "set_pull_request_automerge", new=AsyncMock()),
        ):
            await pull_request_handler.process_new_or_reprocess_pull_request(pull_request=mock_pull_request)

            # Verify neither welcome nor issue were created
            mock_comment.assert_not_called()
            mock_create_issue.assert_not_awaited()

            # Verify workflow tasks still executed
            mock_wip.assert_awaited_once()
            mock_process.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_process_new_or_reprocess_pull_request_parallel_execution(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test process_new_or_reprocess_pull_request executes tasks in parallel."""

        # Track that asyncio.gather was used while still executing the real gather
        real_gather = asyncio.gather
        gather_calls: dict[str, int] = {"count": 0}

        async def tracking_gather(*args, **kwargs):  # type: ignore[unused-argument]
            gather_calls["count"] += 1
            return await real_gather(*args, **kwargs)

        # Mock nothing exists - full workflow
        with (
            patch.object(pull_request_handler, "_welcome_comment_exists", new=AsyncMock(return_value=False)),
            patch.object(pull_request_handler, "_tracking_issue_exists", new=AsyncMock(return_value=False)),
            patch.object(mock_pull_request, "create_issue_comment", new=Mock()),
            patch.object(pull_request_handler, "create_issue_for_new_pull_request", new=AsyncMock()),
            patch.object(pull_request_handler, "set_wip_label_based_on_title", new=AsyncMock()),
            patch.object(pull_request_handler, "process_opened_or_synchronize_pull_request", new=AsyncMock()),
            patch.object(pull_request_handler, "set_pull_request_automerge", new=AsyncMock()),
            patch("asyncio.gather", new=tracking_gather),
        ):
            await pull_request_handler.process_new_or_reprocess_pull_request(pull_request=mock_pull_request)

            # Verify asyncio.gather was called (parallel execution)
            assert gather_calls["count"] >= 1

    @pytest.mark.asyncio
    async def test_process_new_or_reprocess_pull_request_exception_handling(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test process_new_or_reprocess_pull_request handles exceptions gracefully."""

        async def failing_create_issue(*args, **kwargs):  # type: ignore[unused-argument]
            raise Exception("Test error")

        async def always_false(*args, **kwargs) -> bool:  # type: ignore[unused-argument]
            return False

        def mock_create_issue_comment(*args, **kwargs):  # type: ignore[unused-argument]
            return None

        calls: dict[str, int] = {
            "set_wip": 0,
            "process_opened": 0,
            "set_automerge": 0,
        }

        async def set_wip_stub(*args, **kwargs):  # type: ignore[unused-argument]
            calls["set_wip"] += 1

        async def process_opened_stub(*args, **kwargs):  # type: ignore[unused-argument]
            calls["process_opened"] += 1

        async def set_automerge_stub(*args, **kwargs):  # type: ignore[unused-argument]
            calls["set_automerge"] += 1

        # Mock one task failing while others still execute
        with (
            patch.object(pull_request_handler, "_welcome_comment_exists", new=always_false),
            patch.object(pull_request_handler, "_tracking_issue_exists", new=always_false),
            patch.object(mock_pull_request, "create_issue_comment", new=mock_create_issue_comment),
            patch.object(
                pull_request_handler,
                "create_issue_for_new_pull_request",
                new=failing_create_issue,
            ),
            patch.object(pull_request_handler, "set_wip_label_based_on_title", new=set_wip_stub),
            patch.object(
                pull_request_handler,
                "process_opened_or_synchronize_pull_request",
                new=process_opened_stub,
            ),
            patch.object(pull_request_handler, "set_pull_request_automerge", new=set_automerge_stub),
        ):
            # Should not raise exception - errors are caught and logged
            await pull_request_handler.process_new_or_reprocess_pull_request(pull_request=mock_pull_request)

            # Verify automerge and other tasks were called despite error in one task
            assert calls["set_automerge"] == 1

    @pytest.mark.asyncio
    async def test_process_opened_async_exception(
        self, pull_request_handler: PullRequestHandler, mock_github_webhook: Mock, mock_pull_request: Mock
    ) -> None:
        """Test exception handling in async tasks for opened event."""
        mock_github_webhook.hook_data["action"] = "opened"

        # Mock methods to raise exception
        with (
            patch.object(
                pull_request_handler,
                "create_issue_for_new_pull_request",
                new=AsyncMock(side_effect=Exception("Task failed")),
            ),
            patch.object(pull_request_handler, "set_wip_label_based_on_title", new=AsyncMock()),
            patch.object(pull_request_handler, "process_opened_or_synchronize_pull_request", new=AsyncMock()),
            patch.object(pull_request_handler, "set_pull_request_automerge", new=AsyncMock()),
            patch.object(pull_request_handler, "_prepare_welcome_comment", return_value="welcome"),
        ):
            await pull_request_handler.process_pull_request_webhook_data(mock_pull_request)

            # Verify error logging
            pull_request_handler.logger.error.assert_called_with("[TEST] Async task failed: Task failed")

    @pytest.mark.asyncio
    async def test_process_synchronize_async_exception(
        self, pull_request_handler: PullRequestHandler, mock_github_webhook: Mock, mock_pull_request: Mock
    ) -> None:
        """Test exception handling in async tasks for synchronize event."""
        mock_github_webhook.hook_data["action"] = "synchronize"
        mock_github_webhook.hook_data["before"] = "aaa1111111111111111111111111111111111111"
        mock_github_webhook.hook_data["after"] = "bbb2222222222222222222222222222222222222"

        with (
            patch.object(pull_request_handler, "_is_clean_rebase", new_callable=AsyncMock, return_value=False),
            patch.object(
                pull_request_handler,
                "process_opened_or_synchronize_pull_request",
                new=AsyncMock(side_effect=Exception("Sync failed")),
            ),
            patch.object(pull_request_handler, "remove_labels_when_pull_request_sync", new=AsyncMock()),
        ):
            await pull_request_handler.process_pull_request_webhook_data(mock_pull_request)

            pull_request_handler.logger.error.assert_called_with("[TEST] Async task failed: Sync failed")

    @pytest.mark.asyncio
    async def test_process_labeled_can_be_merged(
        self, pull_request_handler: PullRequestHandler, mock_github_webhook: Mock, mock_pull_request: Mock
    ) -> None:
        """Test labeled event with can-be-merged label (should skip)."""
        mock_github_webhook.hook_data["action"] = "labeled"
        mock_github_webhook.hook_data["label"] = {"name": CAN_BE_MERGED_STR}
        mock_github_webhook.verified_job = False

        await pull_request_handler.process_pull_request_webhook_data(mock_pull_request)

    @pytest.mark.asyncio
    async def test_process_labeled_wip(
        self, pull_request_handler: PullRequestHandler, mock_github_webhook: Mock, mock_pull_request: Mock
    ) -> None:
        """Test labeled event with WIP label."""
        mock_github_webhook.hook_data["action"] = "labeled"
        mock_github_webhook.hook_data["label"] = {"name": WIP_STR}
        mock_github_webhook.verified_job = False

        # Mock labels
        mock_label = MagicMock()
        mock_label.name = WIP_STR
        mock_pull_request.labels = [mock_label]

        with patch.object(pull_request_handler, "check_if_can_be_merged", new=AsyncMock()) as mock_check_merge:
            with patch("asyncio.to_thread", side_effect=lambda f, *args: f(*args) if callable(f) else None):
                await pull_request_handler.process_pull_request_webhook_data(mock_pull_request)
            mock_check_merge.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_process_unhandled_action(
        self, pull_request_handler: PullRequestHandler, mock_github_webhook: Mock, mock_pull_request: Mock
    ) -> None:
        """Test unhandled action."""
        mock_github_webhook.hook_data["action"] = "unknown_action"

        await pull_request_handler.process_pull_request_webhook_data(mock_pull_request)

    @pytest.mark.asyncio
    async def test_delete_ghcr_tag_exceptions(
        self, pull_request_handler: PullRequestHandler, mock_github_webhook: Mock, mock_pull_request: Mock
    ) -> None:
        """Test exceptions in _delete_ghcr_tag_via_github_api."""
        mock_github_webhook.build_and_push_container = True
        mock_github_webhook.container_repository = "ghcr.io/org/pkg"
        mock_github_webhook.container_repository_password = ""
        mock_github_webhook.container_repository_and_tag = MagicMock(return_value="ghcr.io/org/pkg:123")
        mock_github_webhook.github_api = MagicMock()
        mock_github_webhook.token = "token"  # pragma: allowlist secret

        mock_pull_request.number = 123

        # 1. Invalid repository format - call directly to bypass parent check
        mock_github_webhook.container_repository = "ghcr.io/invalid"
        await pull_request_handler._delete_ghcr_tag_via_github_api(mock_pull_request, "ghcr.io/invalid", "123")
        pull_request_handler.logger.error.assert_called_with(
            "[TEST] Invalid container repository format: ghcr.io/invalid"
        )

        # 2. Package not found (GithubException 404)
        mock_github_webhook.container_repository = "ghcr.io/org/pkg"
        mock_github_webhook.github_api.requester.requestJsonAndCheck = MagicMock(
            side_effect=GithubException(404, "Not Found")
        )

        with patch(
            "asyncio.to_thread", side_effect=lambda f, *args, **kwargs: f(*args, **kwargs) if callable(f) else None
        ):
            await pull_request_handler._delete_ghcr_tag_via_github_api(mock_pull_request, "ghcr.io/org/pkg:123", "123")

        pull_request_handler.logger.warning.assert_called_with("[TEST] Package pkg not found for owner org on GHCR")

    @pytest.mark.asyncio
    async def test_add_assignee_exception(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test exception in add_pull_request_owner_as_assingee."""
        mock_pull_request.user.login = "user"

        # Set side_effect to raise first time, then succeed (or return None) second time
        mock_pull_request.add_to_assignees.side_effect = [Exception("Failed"), None]

        pull_request_handler.owners_file_handler.root_approvers = ["approver1"]

        with patch(
            "asyncio.to_thread", side_effect=lambda f, *args, **kwargs: f(*args, **kwargs) if callable(f) else None
        ):
            await pull_request_handler.add_pull_request_owner_as_assingee(mock_pull_request)

        pull_request_handler.logger.debug.assert_any_call("[TEST] Exception while adding PR owner as assignee: Failed")
        pull_request_handler.logger.debug.assert_any_call("[TEST] Falling back to first approver as assignee")
        # Should verify add_to_assignees called twice
        assert mock_pull_request.add_to_assignees.call_count == 2

    @pytest.mark.asyncio
    async def test_process_opened_setup_task_failure(
        self, pull_request_handler: PullRequestHandler, mock_github_webhook: Mock, mock_pull_request: Mock
    ) -> None:
        """Test setup task failure in process_opened_or_synchronize_pull_request."""
        mock_github_webhook.conventional_title = True

        pull_request_handler.owners_file_handler.assign_reviewers = AsyncMock(side_effect=Exception("Setup failed"))
        # Mock other methods to return coroutines
        with (
            patch.object(pull_request_handler.labels_handler, "_add_label", new=AsyncMock()),
            patch.object(pull_request_handler, "label_pull_request_by_merge_state", new=AsyncMock()),
            patch.object(pull_request_handler.check_run_handler, "set_check_queued", new=AsyncMock()),
            patch.object(pull_request_handler, "_process_verified_for_update_or_new_pull_request", new=AsyncMock()),
            patch.object(pull_request_handler.labels_handler, "add_size_label", new=AsyncMock()),
            patch.object(pull_request_handler, "add_pull_request_owner_as_assingee", new=AsyncMock()),
            patch.object(pull_request_handler.runner_handler, "run_tox", new=AsyncMock()),
            patch.object(pull_request_handler.runner_handler, "run_pre_commit", new=AsyncMock()),
            patch.object(pull_request_handler.runner_handler, "run_install_python_module", new=AsyncMock()),
            patch.object(pull_request_handler.runner_handler, "run_build_container", new=AsyncMock()),
            patch.object(pull_request_handler.runner_handler, "run_conventional_title_check", new=AsyncMock()),
            patch.object(pull_request_handler.runner_handler, "run_security_suspicious_paths", new=AsyncMock()),
            patch.object(pull_request_handler.runner_handler, "run_security_committer_identity", new=AsyncMock()),
        ):
            await pull_request_handler.process_opened_or_synchronize_pull_request(mock_pull_request)

            pull_request_handler.logger.error.assert_any_call("[TEST] Setup task failed: Setup failed")

    @pytest.mark.asyncio
    async def test_process_opened_ci_task_failure(
        self, pull_request_handler: PullRequestHandler, mock_github_webhook: Mock, mock_pull_request: Mock
    ) -> None:
        """Test CI task failure in process_opened_or_synchronize_pull_request."""
        mock_github_webhook.conventional_title = False

        # Mock setup tasks to succeed
        pull_request_handler.owners_file_handler.assign_reviewers = AsyncMock()

        with (
            patch.object(pull_request_handler.labels_handler, "_add_label", new=AsyncMock()),
            patch.object(pull_request_handler, "label_pull_request_by_merge_state", new=AsyncMock()),
            patch.object(pull_request_handler.check_run_handler, "set_check_queued", new=AsyncMock()),
            patch.object(pull_request_handler, "_process_verified_for_update_or_new_pull_request", new=AsyncMock()),
            patch.object(pull_request_handler.labels_handler, "add_size_label", new=AsyncMock()),
            patch.object(pull_request_handler, "add_pull_request_owner_as_assingee", new=AsyncMock()),
            patch.object(
                pull_request_handler.runner_handler, "run_tox", new=AsyncMock(side_effect=Exception("CI failed"))
            ),
            patch.object(pull_request_handler.runner_handler, "run_pre_commit", new=AsyncMock()),
            patch.object(pull_request_handler.runner_handler, "run_install_python_module", new=AsyncMock()),
            patch.object(pull_request_handler.runner_handler, "run_build_container", new=AsyncMock()),
            patch.object(pull_request_handler.runner_handler, "run_security_suspicious_paths", new=AsyncMock()),
            patch.object(pull_request_handler.runner_handler, "run_security_committer_identity", new=AsyncMock()),
        ):
            await pull_request_handler.process_opened_or_synchronize_pull_request(mock_pull_request)

            pull_request_handler.logger.error.assert_any_call("[TEST] CI/CD task failed: CI failed")

    @pytest.mark.asyncio
    async def test_create_issue_for_new_pr_disabled(
        self, pull_request_handler: PullRequestHandler, mock_github_webhook: Mock, mock_pull_request: Mock
    ) -> None:
        """Test create_issue_for_new_pull_request when disabled."""
        mock_github_webhook.create_issue_for_new_pr = False

        await pull_request_handler.create_issue_for_new_pull_request(mock_pull_request)

        pull_request_handler.logger.info.assert_called_with(
            "[TEST] Issue creation for new PRs is disabled for this repository"
        )

    @pytest.mark.asyncio
    async def test_create_issue_for_new_pr_auto_verified(
        self, pull_request_handler: PullRequestHandler, mock_github_webhook: Mock, mock_pull_request: Mock
    ) -> None:
        """Test create_issue_for_new_pull_request for auto-verified user."""
        mock_github_webhook.create_issue_for_new_pr = True
        mock_github_webhook.parent_committer = "user"
        mock_github_webhook.auto_verified_and_merged_users = ["user"]

        await pull_request_handler.create_issue_for_new_pull_request(mock_pull_request)

        pull_request_handler.logger.info.assert_called_with(
            "[TEST] Committer user is part of ['user'], will not create issue."
        )

    @pytest.mark.asyncio
    async def test_set_pull_request_automerge_exception(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test exception in set_pull_request_automerge."""
        # Make enable_automerge raise exception
        mock_pull_request.enable_automerge.side_effect = Exception("Automerge failed")
        mock_pull_request.raw_data = {}

        pull_request_handler.github_webhook.set_auto_merge_prs = ["main"]
        mock_pull_request.base.ref = "main"

        with patch(
            "asyncio.to_thread", side_effect=lambda f, *args, **kwargs: f(*args, **kwargs) if callable(f) else None
        ):
            await pull_request_handler.set_pull_request_automerge(mock_pull_request)

        pull_request_handler.logger.error.assert_called_with(
            "[TEST] Exception while setting auto merge: Automerge failed"
        )

    @pytest.mark.asyncio
    async def test_label_pull_request_by_merge_state_unknown(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """An unknown mergeable state leaves conflict labels unchanged."""
        mock_pull_request.mergeable = None  # Not yet computed by GitHub
        mock_pull_request.number = 123
        mock_pull_request.base.ref = "main"
        mock_pull_request.head.user.login = "test-user"
        mock_pull_request.head.ref = "feature-branch"

        # Mock Compare API response - up-to-date (no rebase needed)
        mock_compare_data = {"behind_by": 0, "status": "ahead"}
        pull_request_handler.repository._requester.requestJsonAndCheck = Mock(return_value=({}, mock_compare_data))

        with (
            patch.object(
                pull_request_handler.labels_handler,
                "pull_request_labels_names",
                new=AsyncMock(return_value=[]),
            ),
            patch.object(pull_request_handler.labels_handler, "_add_label", new=AsyncMock()) as mock_add_label,
            patch.object(pull_request_handler.labels_handler, "_remove_label", new=AsyncMock()) as mock_remove_label,
            patch.object(
                pull_request_handler,
                "_get_definitive_mergeable",
                new=AsyncMock(return_value=None),
            ),
        ):
            await pull_request_handler.label_pull_request_by_merge_state(mock_pull_request)
            # has-conflicts label unchanged (mergeable is None), no rebase needed
            mock_add_label.assert_not_awaited()
            mock_remove_label.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_label_pull_request_by_merge_state_mergeable_none_with_existing_conflicts_label(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """An unknown mergeable state preserves an existing conflict label."""
        mock_pull_request.mergeable = None  # Not yet computed by GitHub
        mock_pull_request.number = 123
        mock_pull_request.base.ref = "main"
        mock_pull_request.head.user.login = "test-user"
        mock_pull_request.head.ref = "feature-branch"

        # Mock Compare API response - up-to-date (no rebase needed)
        mock_compare_data = {"behind_by": 0, "status": "ahead"}
        pull_request_handler.repository._requester.requestJsonAndCheck = Mock(return_value=({}, mock_compare_data))

        with (
            patch.object(
                pull_request_handler.labels_handler,
                "pull_request_labels_names",
                new=AsyncMock(return_value=[HAS_CONFLICTS_LABEL_STR]),
            ),
            patch.object(pull_request_handler.labels_handler, "_add_label", new=AsyncMock()) as mock_add_label,
            patch.object(pull_request_handler.labels_handler, "_remove_label", new=AsyncMock()) as mock_remove_label,
            patch.object(
                pull_request_handler,
                "_get_definitive_mergeable",
                new=AsyncMock(return_value=None),
            ),
        ):
            await pull_request_handler.label_pull_request_by_merge_state(pull_request=mock_pull_request)
            # has-conflicts label preserved (mergeable is None), no rebase needed
            mock_add_label.assert_not_awaited()
            mock_remove_label.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_label_pull_request_by_merge_state_polling_resolves_to_conflicts(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test that polling resolves mergeable=False correctly adds has-conflicts label.

        After adding has-conflicts, the method returns early without checking Compare API.
        """
        mock_pull_request.mergeable = None  # Triggers polling
        mock_pull_request.number = 123

        with (
            patch.object(
                pull_request_handler.labels_handler,
                "pull_request_labels_names",
                new=AsyncMock(return_value=[]),
            ),
            patch.object(pull_request_handler.labels_handler, "_add_label", new=AsyncMock()) as mock_add,
            patch.object(
                pull_request_handler,
                "_get_definitive_mergeable",
                new=AsyncMock(return_value=False),
            ),
        ):
            await pull_request_handler.label_pull_request_by_merge_state(pull_request=mock_pull_request)
            # has-conflicts should be added (mergeable=False means conflicts), then early return
            mock_add.assert_awaited_once_with(pull_request=mock_pull_request, label=HAS_CONFLICTS_LABEL_STR)

    @pytest.mark.asyncio
    async def test_label_pull_request_by_merge_state_polling_resolves_to_mergeable(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test that polling resolves mergeable=True correctly removes has-conflicts label."""
        mock_pull_request.mergeable = None  # Triggers polling
        mock_pull_request.number = 123
        mock_pull_request.base.ref = "main"
        mock_pull_request.head.user.login = "test-user"
        mock_pull_request.head.ref = "feature-branch"

        with (
            patch.object(
                pull_request_handler.labels_handler,
                "pull_request_labels_names",
                new=AsyncMock(return_value=[HAS_CONFLICTS_LABEL_STR]),
            ),
            patch.object(pull_request_handler.labels_handler, "_add_label", new=AsyncMock()) as mock_add,
            patch.object(pull_request_handler.labels_handler, "_remove_label", new=AsyncMock()) as mock_remove,
            patch.object(
                pull_request_handler,
                "_get_definitive_mergeable",
                new=AsyncMock(return_value=True),
            ),
            patch.object(
                pull_request_handler,
                "_compare_branches",
                new=AsyncMock(return_value={"behind_by": 0, "status": "identical"}),
            ),
        ):
            await pull_request_handler.label_pull_request_by_merge_state(pull_request=mock_pull_request)
            # has-conflicts should be removed (mergeable=True means no conflicts)
            mock_remove.assert_awaited_once_with(pull_request=mock_pull_request, label=HAS_CONFLICTS_LABEL_STR)
            # No labels should be added (no conflicts, no rebase needed)
            mock_add.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_label_pull_request_by_merge_state_diverged(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test labeling pull request when diverged from base.

        Uses Compare API status='diverged' to detect needs-rebase.
        When status='diverged', only needs-rebase label is set (no conflicts via mergeable).
        """
        mock_pull_request.mergeable = True  # No conflicts
        mock_pull_request.base.ref = "main"
        mock_pull_request.head.user.login = "test-user"
        mock_pull_request.head.ref = "feature-branch"

        # Mock existing labels - PR has no labels currently
        mock_pull_request.labels = []

        # Mock Compare API response - diverged (needs rebase)
        mock_compare_data = {"behind_by": 3, "status": "diverged"}
        pull_request_handler.repository._requester.requestJsonAndCheck = Mock(return_value=({}, mock_compare_data))

        with (
            patch.object(
                pull_request_handler.labels_handler,
                "pull_request_labels_names",
                new=AsyncMock(return_value=[]),
            ),
            patch.object(pull_request_handler.labels_handler, "_add_label", new_callable=AsyncMock) as mock_add_label,
        ):
            await pull_request_handler.label_pull_request_by_merge_state(pull_request=mock_pull_request)
            # When diverged and no conflicts, only needs-rebase label is set
            mock_add_label.assert_called_once_with(pull_request=mock_pull_request, label=NEEDS_REBASE_LABEL_STR)

    @pytest.mark.asyncio
    async def test_label_pull_request_by_merge_state_diverged_zero_behind(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test diverged status with zero behind_by (edge case).

        When status is 'diverged' but behind_by is 0, needs_rebase should still be True
        because diverged means the branch has both commits ahead AND commits that differ
        from the base branch.
        """
        mock_pull_request.mergeable = True  # No conflicts
        mock_pull_request.base.ref = "main"
        mock_pull_request.head.user.login = "test-user"
        mock_pull_request.head.ref = "feature-branch"
        mock_pull_request.labels = []  # No existing labels

        # Edge case: diverged but behind_by=0
        mock_compare_data = {"behind_by": 0, "status": "diverged"}
        pull_request_handler.repository._requester.requestJsonAndCheck = Mock(return_value=({}, mock_compare_data))

        with (
            patch.object(
                pull_request_handler.labels_handler,
                "pull_request_labels_names",
                new=AsyncMock(return_value=[]),
            ),
            patch.object(pull_request_handler.labels_handler, "_add_label", new_callable=AsyncMock) as mock_add_label,
        ):
            await pull_request_handler.label_pull_request_by_merge_state(pull_request=mock_pull_request)

            # Should add needs-rebase because status="diverged" (even with behind_by=0)
            mock_add_label.assert_called_once_with(pull_request=mock_pull_request, label=NEEDS_REBASE_LABEL_STR)

    @pytest.mark.asyncio
    async def test_label_pull_request_by_merge_state_behind_and_conflicts(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test labeling pull request when behind and has conflicts.

        Uses pull_request.mergeable == False to detect conflicts.
        When conflicts are detected, has-conflicts label is set and method returns early
        without checking Compare API for needs-rebase.
        """
        mock_pull_request.mergeable = False  # Conflict detected via mergeable

        # Mock existing labels - PR has no labels currently
        mock_pull_request.labels = []

        with (
            patch.object(
                pull_request_handler.labels_handler,
                "pull_request_labels_names",
                new=AsyncMock(return_value=[]),
            ),
            patch.object(pull_request_handler.labels_handler, "_add_label", new_callable=AsyncMock) as mock_add_label,
        ):
            await pull_request_handler.label_pull_request_by_merge_state(pull_request=mock_pull_request)
            # Only has-conflicts label is set; method returns early without checking Compare API
            mock_add_label.assert_called_once_with(pull_request=mock_pull_request, label=HAS_CONFLICTS_LABEL_STR)

    @pytest.mark.asyncio
    async def test_delete_registry_tag_via_regctl_failure(
        self, pull_request_handler: PullRequestHandler, mock_github_webhook: Mock, mock_pull_request: Mock
    ) -> None:
        """Test failures in _delete_registry_tag_via_regctl."""
        mock_github_webhook.container_repository_username = "user"
        mock_github_webhook.container_repository_password = "pass"  # pragma: allowlist secret
        mock_github_webhook.container_repository = "registry.io/repo"

        # 1. Login failure
        pull_request_handler.runner_handler.run_podman_command = AsyncMock(
            return_value=(False, "Login failed", "Error")
        )

        await pull_request_handler._delete_registry_tag_via_regctl(mock_pull_request, "tag", "pr-123", "registry.io")
        pull_request_handler.logger.error.assert_called_with(
            "[TEST] Failed to delete tag: tag. OUT:Login failed. ERR:Error"
        )

        # 2. Tag delete failure
        pull_request_handler.runner_handler.run_podman_command = AsyncMock(
            side_effect=[
                (True, "Login success", ""),  # login
                (True, "pr-123", ""),  # tag ls
                (False, "Delete failed", "Error"),  # tag delete
                (True, "", ""),  # logout
            ]
        )

        await pull_request_handler._delete_registry_tag_via_regctl(mock_pull_request, "tag", "pr-123", "registry.io")
        pull_request_handler.logger.error.assert_called_with(
            "[TEST] Failed to delete tag: tag. OUT:Delete failed. ERR:Error"
        )

    @pytest.mark.asyncio
    async def test_label_pull_request_by_merge_state_compare_api_failure(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test handling of Compare API failure - should log warning and return without updating labels."""
        mock_pull_request.mergeable = True  # No conflicts (not used anymore)
        mock_pull_request.base.ref = "main"
        mock_pull_request.head.user.login = "test-user"
        mock_pull_request.head.ref = "feature-branch"

        # Mock existing labels
        mock_pull_request.labels = []

        # Mock Compare API to raise GithubException
        pull_request_handler.repository._requester.requestJsonAndCheck = Mock(
            side_effect=GithubException(500, {"message": "API error"}, None)
        )

        # Reset mocks
        pull_request_handler.labels_handler._add_label.reset_mock()
        pull_request_handler.labels_handler._remove_label.reset_mock()

        with patch.object(
            pull_request_handler.labels_handler,
            "pull_request_labels_names",
            new=AsyncMock(return_value=[]),
        ):
            await pull_request_handler.label_pull_request_by_merge_state(mock_pull_request)

        # With new simplified logic: if Compare API fails, no label updates at all
        pull_request_handler.labels_handler._remove_label.assert_not_called()
        pull_request_handler.labels_handler._add_label.assert_not_called()

    @pytest.mark.asyncio
    async def test_label_pull_request_by_merge_state_incomplete_compare_data(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test handling of incomplete Compare API response.

        With combined logic, pull_request.mergeable is used for conflicts.
        If Compare API has missing behind_by but mergeable is False, conflict label is still added.
        """
        mock_pull_request.mergeable = False  # Conflict detected via mergeable
        mock_pull_request.base.ref = "main"
        mock_pull_request.head.user.login = "test-user"
        mock_pull_request.head.ref = "feature-branch"

        # Mock existing labels - PR has no labels currently
        mock_pull_request.labels = []

        # Mock Compare API with missing behind_by key - status is 'behind' (not diverged)
        mock_compare_data: dict[str, Any] = {"status": "behind"}  # Missing behind_by
        pull_request_handler.repository._requester.requestJsonAndCheck = Mock(return_value=({}, mock_compare_data))

        # Reset mocks
        pull_request_handler.labels_handler._add_label.reset_mock()
        pull_request_handler.labels_handler._remove_label.reset_mock()

        with patch.object(
            pull_request_handler.labels_handler,
            "pull_request_labels_names",
            new=AsyncMock(return_value=[]),
        ):
            await pull_request_handler.label_pull_request_by_merge_state(mock_pull_request)

        # mergeable is False, so conflict label should be added
        pull_request_handler.labels_handler._add_label.assert_called_once_with(
            pull_request=mock_pull_request, label=HAS_CONFLICTS_LABEL_STR
        )

    @pytest.mark.asyncio
    async def test_label_merge_state_add_only_does_not_remove_has_conflicts(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test that add_only=True prevents removal of has-conflicts label.

        When mergeable=True and has-conflicts label exists, normal mode removes it.
        With add_only=True, the label should be preserved (stale data protection).
        """
        mock_pull_request.mergeable = True
        mock_pull_request.base.ref = "main"
        mock_pull_request.head.user.login = "test-user"
        mock_pull_request.head.ref = "feature-branch"

        # Mock Compare API response - up-to-date (no rebase needed)
        mock_compare_data = {"behind_by": 0, "status": "ahead"}
        pull_request_handler.repository._requester.requestJsonAndCheck = Mock(return_value=({}, mock_compare_data))

        with (
            patch.object(
                pull_request_handler.labels_handler,
                "pull_request_labels_names",
                new=AsyncMock(return_value=[HAS_CONFLICTS_LABEL_STR]),
            ),
            patch.object(pull_request_handler.labels_handler, "_remove_label", new=AsyncMock()) as mock_remove_label,
            patch.object(pull_request_handler.labels_handler, "_add_label", new=AsyncMock()) as mock_add_label,
        ):
            await pull_request_handler.label_pull_request_by_merge_state(pull_request=mock_pull_request, add_only=True)
            mock_remove_label.assert_not_awaited()
            mock_add_label.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_label_merge_state_add_only_does_not_remove_needs_rebase(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test that add_only=True prevents removal of needs-rebase label.

        When Compare API shows no rebase needed and needs-rebase label exists,
        normal mode removes it. With add_only=True, the label should be preserved.
        """
        mock_pull_request.mergeable = True
        mock_pull_request.base.ref = "main"
        mock_pull_request.head.user.login = "test-user"
        mock_pull_request.head.ref = "feature-branch"

        # Mock Compare API response - up-to-date (no rebase needed)
        mock_compare_data = {"behind_by": 0, "status": "ahead"}
        pull_request_handler.repository._requester.requestJsonAndCheck = Mock(return_value=({}, mock_compare_data))

        with (
            patch.object(
                pull_request_handler.labels_handler,
                "pull_request_labels_names",
                new=AsyncMock(return_value=[NEEDS_REBASE_LABEL_STR]),
            ),
            patch.object(pull_request_handler.labels_handler, "_remove_label", new=AsyncMock()) as mock_remove_label,
            patch.object(pull_request_handler.labels_handler, "_add_label", new=AsyncMock()) as mock_add_label,
        ):
            await pull_request_handler.label_pull_request_by_merge_state(pull_request=mock_pull_request, add_only=True)
            mock_remove_label.assert_not_awaited()
            mock_add_label.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_regenerate_welcome_message_existing_comment_updated(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test regenerating welcome message when existing welcome comment is found and updated."""
        # Create a mock existing comment containing the welcome message URL
        mock_comment = Mock()
        mock_comment.body = "Some text welcome-message-url more text"
        mock_comment.edit = Mock()
        mock_pull_request.get_issue_comments = Mock(return_value=[mock_comment])

        with patch.object(pull_request_handler, "_prepare_welcome_comment", return_value="New welcome message"):
            await pull_request_handler.regenerate_welcome_message(mock_pull_request)

        # Verify comment.edit was called with new welcome message
        mock_comment.edit.assert_called_once_with(body="New welcome message")
        # Verify create_issue_comment was NOT called since existing comment was found
        mock_pull_request.create_issue_comment.assert_not_called()
        # Verify logging
        pull_request_handler.logger.info.assert_called_with("[TEST] Updated existing welcome message")

    @pytest.mark.asyncio
    async def test_regenerate_welcome_message_no_existing_comment_creates_new(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test regenerating welcome message when no existing welcome comment is found."""
        # Empty comment list - no welcome message exists
        mock_pull_request.get_issue_comments = Mock(return_value=[])

        with patch.object(pull_request_handler, "_prepare_welcome_comment", return_value="New welcome message"):
            await pull_request_handler.regenerate_welcome_message(mock_pull_request)

        # Verify create_issue_comment was called with new welcome message
        mock_pull_request.create_issue_comment.assert_called_once_with(body="New welcome message")
        # Verify logging
        pull_request_handler.logger.info.assert_called_with("[TEST] Creating new welcome message")

    @pytest.mark.asyncio
    async def test_regenerate_welcome_message_other_comments_not_matched(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test regenerating welcome message ignores comments without welcome URL marker."""
        # Create comments that don't contain the welcome message URL
        mock_comment1 = Mock()
        mock_comment1.body = "Some unrelated comment"
        mock_comment1.edit = Mock()

        mock_comment2 = Mock()
        mock_comment2.body = "Another unrelated comment"
        mock_comment2.edit = Mock()

        mock_pull_request.get_issue_comments = Mock(return_value=[mock_comment1, mock_comment2])

        with patch.object(pull_request_handler, "_prepare_welcome_comment", return_value="New welcome message"):
            await pull_request_handler.regenerate_welcome_message(mock_pull_request)

        # Verify neither comment was edited
        mock_comment1.edit.assert_not_called()
        mock_comment2.edit.assert_not_called()
        # Verify new comment was created
        mock_pull_request.create_issue_comment.assert_called_once_with(body="New welcome message")

    @pytest.mark.asyncio
    async def test_regenerate_welcome_message_finds_correct_comment_among_many(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test that regenerate finds the correct welcome comment among multiple comments."""
        # Create multiple comments, only one with the welcome URL
        mock_comment1 = Mock()
        mock_comment1.body = "Some unrelated comment"
        mock_comment1.edit = Mock()

        mock_welcome_comment = Mock()
        mock_welcome_comment.body = "welcome-message-url\n## Welcome!"
        mock_welcome_comment.edit = Mock()

        mock_comment3 = Mock()
        mock_comment3.body = "Another comment"
        mock_comment3.edit = Mock()

        mock_pull_request.get_issue_comments = Mock(return_value=[mock_comment1, mock_welcome_comment, mock_comment3])

        with patch.object(pull_request_handler, "_prepare_welcome_comment", return_value="Updated welcome"):
            await pull_request_handler.regenerate_welcome_message(mock_pull_request)

        # Verify only the welcome comment was edited
        mock_comment1.edit.assert_not_called()
        mock_welcome_comment.edit.assert_called_once_with(body="Updated welcome")
        mock_comment3.edit.assert_not_called()
        # Verify no new comment was created
        mock_pull_request.create_issue_comment.assert_not_called()

    @pytest.mark.asyncio
    async def test_process_opened_action_calls_test_oracle_with_pr_opened_trigger(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test that call_test_oracle is fired as a background task with trigger='pr-opened' when a PR is opened."""
        pull_request_handler.hook_data["action"] = "opened"

        with (
            patch.object(pull_request_handler, "create_issue_for_new_pull_request"),
            patch.object(pull_request_handler, "set_wip_label_based_on_title"),
            patch.object(pull_request_handler, "process_opened_or_synchronize_pull_request"),
            patch.object(pull_request_handler, "set_pull_request_automerge"),
            patch(
                "webhook_server.libs.handlers.pull_request_handler.call_test_oracle",
                new_callable=AsyncMock,
            ) as mock_test_oracle,
            patch("asyncio.create_task") as mock_create_task,
        ):
            await pull_request_handler.process_pull_request_webhook_data(mock_pull_request)
            mock_test_oracle.assert_called_once_with(
                github_webhook=pull_request_handler.github_webhook,
                pull_request=mock_pull_request,
                trigger="pr-opened",
            )
            mock_create_task.assert_called_once()
            assert asyncio.iscoroutine(mock_create_task.call_args.args[0])

    @pytest.mark.asyncio
    async def test_process_synchronize_action_calls_test_oracle_with_pr_synchronized_trigger(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test that call_test_oracle is fired as a background task.

        Verifies trigger='pr-synchronized' when a PR is synchronized.
        """
        pull_request_handler.hook_data["action"] = "synchronize"
        pull_request_handler.hook_data["before"] = "aaa1111111111111111111111111111111111111"
        pull_request_handler.hook_data["after"] = "bbb2222222222222222222222222222222222222"

        with (
            patch.object(pull_request_handler, "_is_clean_rebase", new_callable=AsyncMock, return_value=False),
            patch.object(pull_request_handler, "process_opened_or_synchronize_pull_request"),
            patch.object(pull_request_handler, "remove_labels_when_pull_request_sync"),
            patch(
                "webhook_server.libs.handlers.pull_request_handler.call_test_oracle",
                new_callable=AsyncMock,
            ) as mock_test_oracle,
            patch("asyncio.create_task") as mock_create_task,
        ):
            await pull_request_handler.process_pull_request_webhook_data(mock_pull_request)
            mock_test_oracle.assert_called_once_with(
                github_webhook=pull_request_handler.github_webhook,
                pull_request=mock_pull_request,
                trigger="pr-synchronized",
            )
            mock_create_task.assert_called_once()
            assert asyncio.iscoroutine(mock_create_task.call_args.args[0])

    @pytest.mark.asyncio
    async def test_process_opened_action_skips_test_oracle_for_conflicted_pr(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        pull_request_handler.hook_data["action"] = "opened"

        with (
            patch.object(pull_request_handler, "create_issue_for_new_pull_request"),
            patch.object(pull_request_handler, "set_wip_label_based_on_title"),
            patch.object(
                pull_request_handler,
                "process_opened_or_synchronize_pull_request",
                new=AsyncMock(return_value=True),
            ),
            patch.object(pull_request_handler, "set_pull_request_automerge"),
            patch(
                "webhook_server.libs.handlers.pull_request_handler.call_test_oracle",
                new_callable=AsyncMock,
            ) as mock_test_oracle,
            patch("asyncio.create_task") as mock_create_task,
        ):
            await pull_request_handler.process_pull_request_webhook_data(mock_pull_request)

        mock_test_oracle.assert_not_called()
        mock_create_task.assert_not_called()

    @pytest.mark.asyncio
    async def test_process_synchronize_action_skips_test_oracle_for_conflicted_pr(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        pull_request_handler.hook_data["action"] = "synchronize"
        pull_request_handler.hook_data["before"] = "aaa1111111111111111111111111111111111111"
        pull_request_handler.hook_data["after"] = "bbb2222222222222222222222222222222222222"

        with (
            patch.object(pull_request_handler, "_is_clean_rebase", new_callable=AsyncMock, return_value=False),
            patch.object(
                pull_request_handler,
                "process_opened_or_synchronize_pull_request",
                new=AsyncMock(return_value=True),
            ),
            patch.object(pull_request_handler, "remove_labels_when_pull_request_sync"),
            patch(
                "webhook_server.libs.handlers.pull_request_handler.call_test_oracle",
                new_callable=AsyncMock,
            ) as mock_test_oracle,
            patch("asyncio.create_task") as mock_create_task,
        ):
            await pull_request_handler.process_pull_request_webhook_data(mock_pull_request)

        mock_test_oracle.assert_not_called()
        mock_create_task.assert_not_called()

    @pytest.mark.asyncio
    async def test_process_reopened_action_does_not_call_test_oracle(
        self, pull_request_handler: PullRequestHandler, mock_pull_request: Mock
    ) -> None:
        """Test that call_test_oracle is NOT called when a PR is reopened."""
        pull_request_handler.hook_data["action"] = "reopened"

        with (
            patch.object(pull_request_handler, "create_issue_for_new_pull_request"),
            patch.object(pull_request_handler, "set_wip_label_based_on_title"),
            patch.object(pull_request_handler, "process_opened_or_synchronize_pull_request"),
            patch.object(pull_request_handler, "set_pull_request_automerge"),
            patch(
                "webhook_server.libs.handlers.pull_request_handler.call_test_oracle",
            ) as mock_test_oracle,
            patch("asyncio.create_task") as mock_create_task,
        ):
            await pull_request_handler.process_pull_request_webhook_data(mock_pull_request)
            mock_test_oracle.assert_not_called()
            mock_create_task.assert_not_called()


class TestPrepareExtraInfoWelcomeSection:
    """Tests for _prepare_extra_info_welcome_section."""

    @pytest.fixture
    def mock_github_webhook(self) -> Mock:
        """Create a mock GithubWebhook instance."""
        return _create_mock_github_webhook()

    @pytest.fixture
    def mock_owners_file_handler(self) -> Mock:
        """Create a mock OwnersFileHandler instance."""
        return _create_mock_owners_file_handler()

    @pytest.fixture
    def pull_request_handler(self, mock_github_webhook: Mock, mock_owners_file_handler: Mock) -> PullRequestHandler:
        """Create a PullRequestHandler instance with mocked dependencies."""
        handler = PullRequestHandler(mock_github_webhook, mock_owners_file_handler)
        handler.labels_handler = Mock()
        handler.labels_handler.is_label_enabled = Mock(return_value=True)
        return handler

    def test_extra_info_present(self, pull_request_handler: PullRequestHandler) -> None:
        """Test extra info section is rendered when welcome_extra_info is set."""
        pull_request_handler.github_webhook.welcome_extra_info = "Custom info text"
        result = pull_request_handler._prepare_extra_info_welcome_section
        assert "### \U0001f4cc Additional Information\n\n" in result
        assert "Custom info text" in result

    def test_extra_info_empty(self, pull_request_handler: PullRequestHandler) -> None:
        """Test extra info section is empty when welcome_extra_info is empty."""
        pull_request_handler.github_webhook.welcome_extra_info = ""
        result = pull_request_handler._prepare_extra_info_welcome_section
        assert result == ""

    def test_extra_info_none(self, pull_request_handler: PullRequestHandler) -> None:
        """Test extra info section is empty when welcome_extra_info is None."""
        pull_request_handler.github_webhook.welcome_extra_info = None
        result = pull_request_handler._prepare_extra_info_welcome_section
        assert result == ""

    def test_extra_info_multiline_markdown(self, pull_request_handler: PullRequestHandler) -> None:
        """Test extra info section renders multiline markdown correctly."""
        pull_request_handler.github_webhook.welcome_extra_info = "**Bold** and *italic*\n- Item 1\n- Item 2"
        result = pull_request_handler._prepare_extra_info_welcome_section
        assert "### \U0001f4cc Additional Information\n\n" in result
        assert "**Bold** and *italic*" in result
        assert "- Item 1" in result
