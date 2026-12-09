import asyncio
import contextlib
import logging
import os
import threading
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest
from github import GithubException
from github.CheckRun import CheckRun
from github.CommitStatus import CommitStatus
from starlette.datastructures import Headers

from webhook_server.libs.github_api import GithubWebhook
from webhook_server.libs.handlers.check_run_handler import CheckRunHandler
from webhook_server.utils.constants import (
    AUTOMERGE_LABEL_STR,
    BUILD_CONTAINER_STR,
    CAN_BE_MERGED_STR,
    CHERRY_PICKED_LABEL,
    CONVENTIONAL_TITLE_STR,
    FAILURE_STR,
    IN_PROGRESS_STR,
    MANUAL_MERGE_CHECK_RUN_EXTERNAL_ID,
    PRE_COMMIT_STR,
    PYTHON_MODULE_INSTALL_STR,
    QUEUED_STR,
    SUCCESS_STR,
    TOX_STR,
    VERIFIED_LABEL_STR,
)
from webhook_server.utils.helpers import TokenProbe


async def _inline_to_thread(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run a to_thread target inline so mocks never reach a real worker thread."""
    return fn(*args, **kwargs)


class TestCheckRunHandler:
    """Test suite for CheckRunHandler class."""

    @pytest.fixture
    def mock_github_webhook(self, tmp_path: Path) -> Mock:
        """Create a mock GithubWebhook instance."""
        mock_webhook = Mock()
        mock_webhook.config = Mock()
        mock_webhook.config.data_dir = str(tmp_path)
        mock_webhook.config.get_value.return_value = "test-webhook-secret"
        mock_webhook.hook_data = {}
        mock_webhook.logger = Mock()
        mock_webhook.log_prefix = "[TEST]"
        mock_webhook.repository = Mock()
        mock_webhook.repository_full_name = "test-org/test-repo"
        mock_webhook.repository_by_github_app = Mock()
        mock_webhook.last_commit = Mock()
        mock_webhook.last_commit.sha = "test-sha"
        mock_webhook.tox = True
        mock_webhook.pre_commit = True
        mock_webhook.verified_job = True
        mock_webhook.build_and_push_container = True
        mock_webhook.pypi = {"token": "test-token"}
        mock_webhook.conventional_title = "feat,fix"
        mock_webhook.token = "test-token"
        mock_webhook.container_repository_username = "test-user"
        mock_webhook.container_repository_password = "test-pass"  # pragma: allowlist secret
        mock_webhook.ctx = None
        mock_webhook.custom_check_runs = []
        mock_webhook.security_suspicious_paths = []
        mock_webhook.security_committer_identity_check = False
        mock_webhook.security_mandatory = False
        mock_webhook.github_app_id = "12345"
        return mock_webhook

    @pytest.fixture
    def check_run_handler(self, mock_github_webhook: Mock) -> CheckRunHandler:
        """Create a CheckRunHandler instance with mocked dependencies."""
        return CheckRunHandler(mock_github_webhook)

    @pytest.fixture
    def mock_pull_request(self) -> Mock:
        """Create a mock PullRequest instance."""
        mock_pr = Mock()
        mock_pr.base.ref = "main"
        return mock_pr

    @pytest.mark.asyncio
    async def test_process_pull_request_check_run_webhook_data_completed(
        self, check_run_handler: CheckRunHandler
    ) -> None:
        """Test processing check run webhook data when action is completed."""
        check_run_handler.hook_data = {
            "action": "completed",
            "check_run": {"name": "test-check", "status": "completed", "conclusion": "success"},
        }

        result = await check_run_handler.process_pull_request_check_run_webhook_data()
        assert result is True

    @pytest.mark.asyncio
    async def test_process_pull_request_check_run_webhook_data_not_completed(
        self, check_run_handler: CheckRunHandler
    ) -> None:
        """Test processing check run webhook data when action is not completed."""
        check_run_handler.hook_data = {
            "action": "created",
            "check_run": {"name": "test-check", "status": "in_progress", "conclusion": None},
        }

        result = await check_run_handler.process_pull_request_check_run_webhook_data()
        assert result is False

    @pytest.mark.asyncio
    async def test_process_pull_request_check_run_webhook_data_can_be_merged(
        self, check_run_handler: CheckRunHandler
    ) -> None:
        """Test processing check run webhook data when check run is can-be-merged."""
        check_run_handler.hook_data = {
            "action": "completed",
            "check_run": {"name": CAN_BE_MERGED_STR, "status": "completed", "conclusion": "success"},
        }

        result = await check_run_handler.process_pull_request_check_run_webhook_data()
        assert result is False

    @staticmethod
    def _configure_automerge(check_run_handler: CheckRunHandler, mock_pull_request: Mock) -> None:
        """Configure handler and mock PR for a successful can-be-merged automerge check run."""
        check_run_handler.hook_data = {
            "action": "completed",
            "check_run": {"name": CAN_BE_MERGED_STR, "status": "completed", "conclusion": SUCCESS_STR},
        }
        mock_pull_request.number = 42
        mock_pull_request.merged = False
        mock_pull_request.head.ref = "feature-branch"
        mock_pull_request.base.ref = "main"
        mock_pull_request.merge.return_value.merged = True
        mock_pull_request.get_issue_comments.return_value = []
        check_run_handler.labels_handler = Mock()
        check_run_handler.labels_handler.label_exists_in_pull_request = AsyncMock(return_value=True)

    @pytest.mark.asyncio
    async def test_process_pull_request_check_run_webhook_data_can_be_merged_automerge(
        self, check_run_handler: CheckRunHandler, mock_pull_request: Mock
    ) -> None:
        """Test can-be-merged check run auto-merges PR and posts merge comment."""
        self._configure_automerge(check_run_handler, mock_pull_request)

        with patch("asyncio.to_thread", side_effect=_inline_to_thread):
            result = await check_run_handler.process_pull_request_check_run_webhook_data(pull_request=mock_pull_request)

        assert result is False
        check_run_handler.labels_handler.label_exists_in_pull_request.assert_awaited_once_with(
            label=AUTOMERGE_LABEL_STR, pull_request=mock_pull_request
        )
        mock_pull_request.update.assert_called_once_with()
        mock_pull_request.merge.assert_called_once_with(merge_method="squash")
        mock_pull_request.create_issue_comment.assert_called_once_with(
            "Successfully merged `feature-branch` into `main` ✅"
        )

    @pytest.mark.asyncio
    async def test_process_pull_request_check_run_webhook_data_automerge_skips_when_already_merged(
        self, check_run_handler: CheckRunHandler, mock_pull_request: Mock
    ) -> None:
        """Test automerge skips merge and comment when PR is already merged."""
        self._configure_automerge(check_run_handler, mock_pull_request)
        mock_pull_request.merged = True

        with patch("asyncio.to_thread", side_effect=_inline_to_thread):
            result = await check_run_handler.process_pull_request_check_run_webhook_data(pull_request=mock_pull_request)

        assert result is False
        mock_pull_request.update.assert_called_once_with()
        mock_pull_request.merge.assert_not_called()
        mock_pull_request.create_issue_comment.assert_not_called()

    @pytest.mark.asyncio
    async def test_process_pull_request_check_run_webhook_data_automerge_not_completed_posts_comment(
        self, check_run_handler: CheckRunHandler, mock_pull_request: Mock
    ) -> None:
        """Test automerge warns, posts failure comment, and returns False when merge does not complete."""
        self._configure_automerge(check_run_handler, mock_pull_request)
        mock_pull_request.merge.return_value.merged = False

        with patch("asyncio.to_thread", side_effect=_inline_to_thread):
            result = await check_run_handler.process_pull_request_check_run_webhook_data(pull_request=mock_pull_request)

        assert result is False
        mock_pull_request.merge.assert_called_once_with(merge_method="squash")
        mock_pull_request.create_issue_comment.assert_called_once_with(
            "GitHub reported that auto-merge did not complete — "
            "check the pull request state and re-run `/check-can-merge` or merge manually."
        )
        check_run_handler.logger.warning.assert_called_once()

    @pytest.mark.asyncio
    async def test_process_pull_request_check_run_webhook_data_automerge_not_completed_comment_failure_returns_false(
        self, check_run_handler: CheckRunHandler, mock_pull_request: Mock
    ) -> None:
        """Test automerge logs exception and returns False when failure comment fails to post."""
        self._configure_automerge(check_run_handler, mock_pull_request)
        mock_pull_request.merge.return_value.merged = False
        mock_pull_request.create_issue_comment.side_effect = RuntimeError("comment API error")

        with patch("asyncio.to_thread", side_effect=_inline_to_thread):
            result = await check_run_handler.process_pull_request_check_run_webhook_data(pull_request=mock_pull_request)

        assert result is False
        mock_pull_request.merge.assert_called_once_with(merge_method="squash")
        mock_pull_request.create_issue_comment.assert_called_once_with(
            "GitHub reported that auto-merge did not complete — "
            "check the pull request state and re-run `/check-can-merge` or merge manually."
        )
        check_run_handler.logger.warning.assert_called_once()
        check_run_handler.logger.exception.assert_called_once()

    @pytest.mark.asyncio
    async def test_process_pull_request_check_run_webhook_data_automerge_deduplicates_comment(
        self, check_run_handler: CheckRunHandler, mock_pull_request: Mock
    ) -> None:
        """Test automerge skips posting merge comment when identical comment already exists."""
        self._configure_automerge(check_run_handler, mock_pull_request)
        mock_pull_request.get_issue_comments.return_value = [
            Mock(body="Successfully merged `feature-branch` into `main` ✅")
        ]

        with patch("asyncio.to_thread", side_effect=_inline_to_thread):
            result = await check_run_handler.process_pull_request_check_run_webhook_data(pull_request=mock_pull_request)

        assert result is False
        mock_pull_request.merge.assert_called_once_with(merge_method="squash")
        mock_pull_request.create_issue_comment.assert_not_called()

    @pytest.mark.asyncio
    async def test_process_pull_request_check_run_webhook_data_automerge_dedup_short_circuits_iterator(
        self, check_run_handler: CheckRunHandler, mock_pull_request: Mock
    ) -> None:
        """Test automerge comment deduplication stops iterating on the first matching comment."""
        self._configure_automerge(check_run_handler, mock_pull_request)
        consumed = 0

        def _comments() -> Iterator[Mock]:
            nonlocal consumed
            consumed += 1
            yield Mock(body="Successfully merged `feature-branch` into `main` ✅")
            consumed += 1
            raise AssertionError("iterator was not short-circuited")

        mock_pull_request.get_issue_comments.return_value = _comments()

        with patch("asyncio.to_thread", side_effect=_inline_to_thread):
            result = await check_run_handler.process_pull_request_check_run_webhook_data(pull_request=mock_pull_request)

        assert result is False
        assert consumed == 1
        mock_pull_request.create_issue_comment.assert_not_called()

    @pytest.mark.asyncio
    async def test_process_pull_request_check_run_webhook_data_automerge_comment_failure_still_returns_false(
        self, check_run_handler: CheckRunHandler, mock_pull_request: Mock
    ) -> None:
        """Test automerge logs exception and still returns False when posting comment fails."""
        self._configure_automerge(check_run_handler, mock_pull_request)
        mock_pull_request.create_issue_comment.side_effect = RuntimeError("comment API error")

        with patch("asyncio.to_thread", side_effect=_inline_to_thread):
            result = await check_run_handler.process_pull_request_check_run_webhook_data(pull_request=mock_pull_request)

        assert result is False
        mock_pull_request.merge.assert_called_once_with(merge_method="squash")
        mock_pull_request.create_issue_comment.assert_called_once_with(
            "Successfully merged `feature-branch` into `main` ✅"
        )
        check_run_handler.logger.exception.assert_called_once()

    @pytest.mark.asyncio
    async def test_process_pull_request_check_run_webhook_data_automerge_merge_exception_returns_true(
        self, check_run_handler: CheckRunHandler, mock_pull_request: Mock
    ) -> None:
        """Test automerge skips comment and returns True when merge raises an exception."""
        self._configure_automerge(check_run_handler, mock_pull_request)
        mock_pull_request.merge.side_effect = RuntimeError("merge API error")

        with patch("asyncio.to_thread", side_effect=_inline_to_thread):
            result = await check_run_handler.process_pull_request_check_run_webhook_data(pull_request=mock_pull_request)

        assert result is True
        mock_pull_request.create_issue_comment.assert_not_called()
        check_run_handler.logger.exception.assert_called_once()

    @pytest.mark.asyncio
    async def test_process_pull_request_check_run_webhook_data_automerge_skips_when_lock_held(
        self, check_run_handler: CheckRunHandler, mock_pull_request: Mock
    ) -> None:
        """Test automerge skips update, merge, and comment when another worker holds the lock."""
        self._configure_automerge(check_run_handler, mock_pull_request)
        lock_path = check_run_handler._get_automerge_lock_path(pr_number=42)
        lock_fd = CheckRunHandler._acquire_automerge_lock(lock_path)
        assert lock_fd is not None
        assert isinstance(lock_fd, int)
        try:
            with patch("asyncio.to_thread", side_effect=_inline_to_thread):
                result = await check_run_handler.process_pull_request_check_run_webhook_data(
                    pull_request=mock_pull_request
                )
        finally:
            CheckRunHandler._release_automerge_lock(lock_fd)

        assert result is False
        mock_pull_request.update.assert_not_called()
        mock_pull_request.merge.assert_not_called()
        mock_pull_request.create_issue_comment.assert_not_called()

    @pytest.mark.asyncio
    async def test_process_pull_request_check_run_webhook_data_automerge_releases_lock_after_exception(
        self, check_run_handler: CheckRunHandler, mock_pull_request: Mock
    ) -> None:
        """Test automerge releases the flock even when merge raises an exception."""
        self._configure_automerge(check_run_handler, mock_pull_request)
        mock_pull_request.merge.side_effect = RuntimeError("merge API error")

        with patch("asyncio.to_thread", side_effect=_inline_to_thread):
            result = await check_run_handler.process_pull_request_check_run_webhook_data(pull_request=mock_pull_request)

        assert result is True
        lock_path = check_run_handler._get_automerge_lock_path(pr_number=42)
        lock_fd = CheckRunHandler._acquire_automerge_lock(lock_path)
        try:
            assert lock_fd is not None
            assert isinstance(lock_fd, int)
        finally:
            if lock_fd is not None:
                CheckRunHandler._release_automerge_lock(lock_fd)

    @pytest.mark.asyncio
    async def test_process_pull_request_check_run_webhook_data_automerge_rejects_fifo_lock_file(
        self, check_run_handler: CheckRunHandler, mock_pull_request: Mock
    ) -> None:
        """Test automerge rejects a FIFO at the lock path without blocking."""
        self._configure_automerge(check_run_handler, mock_pull_request)
        lock_path = Path(check_run_handler._get_automerge_lock_path(pr_number=42))
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        os.mkfifo(lock_path)

        with patch("asyncio.to_thread", side_effect=_inline_to_thread):
            result = await check_run_handler.process_pull_request_check_run_webhook_data(pull_request=mock_pull_request)

        assert result is False
        check_run_handler.logger.exception.assert_called_once()
        mock_pull_request.merge.assert_not_called()

    @pytest.mark.asyncio
    async def test_process_pull_request_check_run_webhook_data_automerge_rejects_symlink_lock_file(
        self, check_run_handler: CheckRunHandler, mock_pull_request: Mock, tmp_path: Path
    ) -> None:
        """Test automerge rejects a symlink at the lock path."""
        self._configure_automerge(check_run_handler, mock_pull_request)
        target_file = tmp_path / "target.txt"
        target_file.write_text("target", encoding="utf-8")
        lock_path = Path(check_run_handler._get_automerge_lock_path(pr_number=42))
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path.symlink_to(target_file)

        with patch("asyncio.to_thread", side_effect=_inline_to_thread):
            result = await check_run_handler.process_pull_request_check_run_webhook_data(pull_request=mock_pull_request)

        assert result is False
        check_run_handler.logger.exception.assert_called_once()
        mock_pull_request.merge.assert_not_called()

    @pytest.mark.asyncio
    async def test_process_pull_request_check_run_webhook_data_automerge_handles_symlinked_lock_dir(
        self, check_run_handler: CheckRunHandler, mock_pull_request: Mock, tmp_path: Path
    ) -> None:
        """Test automerge fails safely when the lock directory is a symlink."""
        self._configure_automerge(check_run_handler, mock_pull_request)
        other_dir = tmp_path / "other-dir"
        other_dir.mkdir()
        (tmp_path / "logs").mkdir()
        (tmp_path / "logs" / ".automerge-locks").symlink_to(other_dir)

        with patch("asyncio.to_thread", side_effect=_inline_to_thread):
            result = await check_run_handler.process_pull_request_check_run_webhook_data(pull_request=mock_pull_request)

        assert result is False
        check_run_handler.logger.exception.assert_called_once()
        check_run_handler.logger.info.assert_not_called()
        mock_pull_request.merge.assert_not_called()

    @pytest.mark.asyncio
    async def test_process_pull_request_check_run_webhook_data_automerge_refreshes_pr_before_merged_check(
        self, check_run_handler: CheckRunHandler, mock_pull_request: Mock
    ) -> None:
        """Test automerge refreshes PR state via update() before checking pull_request.merged."""
        self._configure_automerge(check_run_handler, mock_pull_request)
        mock_pull_request.merged = False

        def _mark_merged() -> None:
            mock_pull_request.merged = True

        mock_pull_request.update.side_effect = _mark_merged

        with patch("asyncio.to_thread", side_effect=_inline_to_thread):
            result = await check_run_handler.process_pull_request_check_run_webhook_data(pull_request=mock_pull_request)

        assert result is False
        mock_pull_request.update.assert_called_once_with()
        mock_pull_request.merge.assert_not_called()

    @pytest.mark.asyncio
    async def test_process_pull_request_check_run_webhook_data_completed_normal(
        self, check_run_handler: CheckRunHandler
    ) -> None:
        """Test processing check run webhook data when action is completed (normal check run)."""
        check_run_handler.hook_data = {
            "action": "completed",
            "check_run": {"name": "test-check", "status": "completed", "conclusion": "success"},
        }

        result = await check_run_handler.process_pull_request_check_run_webhook_data()
        assert result is True

    @pytest.mark.asyncio
    async def test_set_check_queued_verified(self, check_run_handler: CheckRunHandler) -> None:
        """Test setting verified check to queued status using generic method."""
        with patch.object(check_run_handler, "set_check_run_status") as mock_set_status:
            await check_run_handler.set_check_queued(name=VERIFIED_LABEL_STR)
            mock_set_status.assert_called_once_with(check_run=VERIFIED_LABEL_STR, status=QUEUED_STR, output=None)

    @pytest.mark.asyncio
    async def test_set_check_success_verified(self, check_run_handler: CheckRunHandler) -> None:
        """Test setting verified check to success status using generic method."""
        with patch.object(check_run_handler, "set_check_run_status") as mock_set_status:
            await check_run_handler.set_check_success(name=VERIFIED_LABEL_STR)
            mock_set_status.assert_called_once_with(check_run=VERIFIED_LABEL_STR, conclusion=SUCCESS_STR, output=None)

    @pytest.mark.asyncio
    async def test_set_check_queued_tox(self, check_run_handler: CheckRunHandler) -> None:
        """Test setting tox check to queued status."""
        with patch.object(check_run_handler, "set_check_run_status") as mock_set_status:
            await check_run_handler.set_check_queued(name=TOX_STR)
            mock_set_status.assert_called_once_with(check_run=TOX_STR, status=QUEUED_STR, output=None)

    @pytest.mark.asyncio
    async def test_set_check_in_progress_tox(self, check_run_handler: CheckRunHandler) -> None:
        """Test setting tox check to in progress status."""
        with patch.object(check_run_handler, "set_check_run_status") as mock_set_status:
            await check_run_handler.set_check_in_progress(name=TOX_STR)
            mock_set_status.assert_called_once_with(check_run=TOX_STR, status=IN_PROGRESS_STR)

    @pytest.mark.asyncio
    async def test_set_check_failure_tox(self, check_run_handler: CheckRunHandler) -> None:
        """Test setting tox check to failure status."""
        output = {"title": "Test failed", "summary": "Test summary"}
        with patch.object(check_run_handler, "set_check_run_status") as mock_set_status:
            await check_run_handler.set_check_failure(name=TOX_STR, output=output)
            mock_set_status.assert_called_once_with(check_run=TOX_STR, conclusion=FAILURE_STR, output=output)

    @pytest.mark.asyncio
    async def test_set_check_success_tox(self, check_run_handler: CheckRunHandler) -> None:
        """Test setting tox check to success status."""
        output = {"title": "Test passed", "summary": "Test summary"}
        with patch.object(check_run_handler, "set_check_run_status") as mock_set_status:
            await check_run_handler.set_check_success(name=TOX_STR, output=output)
            mock_set_status.assert_called_once_with(check_run=TOX_STR, conclusion=SUCCESS_STR, output=output)

    @pytest.mark.asyncio
    async def test_set_check_queued_pre_commit(self, check_run_handler: CheckRunHandler) -> None:
        """Test setting pre-commit check to queued status."""
        with patch.object(check_run_handler, "set_check_run_status") as mock_set_status:
            await check_run_handler.set_check_queued(name=PRE_COMMIT_STR)
            mock_set_status.assert_called_once_with(check_run=PRE_COMMIT_STR, status=QUEUED_STR, output=None)

    @pytest.mark.asyncio
    async def test_set_check_in_progress_pre_commit(self, check_run_handler: CheckRunHandler) -> None:
        """Test setting pre-commit check to in progress status."""
        with patch.object(check_run_handler, "set_check_run_status") as mock_set_status:
            await check_run_handler.set_check_in_progress(name=PRE_COMMIT_STR)
            mock_set_status.assert_called_once_with(check_run=PRE_COMMIT_STR, status=IN_PROGRESS_STR)

    @pytest.mark.asyncio
    async def test_set_check_failure_pre_commit(self, check_run_handler: CheckRunHandler) -> None:
        """Test setting pre-commit check to failure status."""
        output = {"title": "Pre-commit failed", "summary": "Pre-commit summary"}
        with patch.object(check_run_handler, "set_check_run_status") as mock_set_status:
            await check_run_handler.set_check_failure(name=PRE_COMMIT_STR, output=output)
            mock_set_status.assert_called_once_with(check_run=PRE_COMMIT_STR, conclusion=FAILURE_STR, output=output)

    @pytest.mark.asyncio
    async def test_set_check_failure_pre_commit_no_output(self, check_run_handler: CheckRunHandler) -> None:
        """Test setting pre-commit check to failure status without output."""
        with patch.object(check_run_handler, "set_check_run_status") as mock_set_status:
            await check_run_handler.set_check_failure(name=PRE_COMMIT_STR)
            mock_set_status.assert_called_once_with(check_run=PRE_COMMIT_STR, conclusion=FAILURE_STR, output=None)

    @pytest.mark.asyncio
    async def test_set_check_success_pre_commit(self, check_run_handler: CheckRunHandler) -> None:
        """Test setting pre-commit check to success status."""
        output = {"title": "Pre-commit passed", "summary": "Pre-commit summary"}
        with patch.object(check_run_handler, "set_check_run_status") as mock_set_status:
            await check_run_handler.set_check_success(name=PRE_COMMIT_STR, output=output)
            mock_set_status.assert_called_once_with(check_run=PRE_COMMIT_STR, conclusion=SUCCESS_STR, output=output)

    @pytest.mark.asyncio
    async def test_set_check_success_pre_commit_no_output(self, check_run_handler: CheckRunHandler) -> None:
        """Test setting pre-commit check to success status without output."""
        with patch.object(check_run_handler, "set_check_run_status") as mock_set_status:
            await check_run_handler.set_check_success(name=PRE_COMMIT_STR)
            mock_set_status.assert_called_once_with(check_run=PRE_COMMIT_STR, conclusion=SUCCESS_STR, output=None)

    @pytest.mark.asyncio
    async def test_set_check_queued_can_be_merged(self, check_run_handler: CheckRunHandler) -> None:
        """Test setting can-be-merged check to queued status using generic method."""
        output = {"title": "Merge check", "summary": "Merge summary"}
        with patch.object(check_run_handler, "set_check_run_status") as mock_set_status:
            await check_run_handler.set_check_queued(name=CAN_BE_MERGED_STR, output=output)
            mock_set_status.assert_called_once_with(check_run=CAN_BE_MERGED_STR, status=QUEUED_STR, output=output)

    @pytest.mark.asyncio
    async def test_set_check_queued_can_be_merged_no_output(self, check_run_handler: CheckRunHandler) -> None:
        """Test setting can-be-merged check to queued status without output using generic method."""
        with patch.object(check_run_handler, "set_check_run_status") as mock_set_status:
            await check_run_handler.set_check_queued(name=CAN_BE_MERGED_STR)
            mock_set_status.assert_called_once_with(check_run=CAN_BE_MERGED_STR, status=QUEUED_STR, output=None)

    @pytest.mark.asyncio
    async def test_set_check_in_progress_can_be_merged(self, check_run_handler: CheckRunHandler) -> None:
        """Test setting can-be-merged check to in progress status using generic method."""
        with patch.object(check_run_handler, "set_check_run_status") as mock_set_status:
            await check_run_handler.set_check_in_progress(name=CAN_BE_MERGED_STR)
            mock_set_status.assert_called_once_with(check_run=CAN_BE_MERGED_STR, status=IN_PROGRESS_STR)

    @pytest.mark.asyncio
    async def test_set_check_success_can_be_merged(self, check_run_handler: CheckRunHandler) -> None:
        """Test setting can-be-merged check to success status using generic method."""
        with patch.object(check_run_handler, "set_check_run_status") as mock_set_status:
            await check_run_handler.set_check_success(name=CAN_BE_MERGED_STR)
            mock_set_status.assert_called_once_with(check_run=CAN_BE_MERGED_STR, conclusion=SUCCESS_STR, output=None)

    @pytest.mark.asyncio
    async def test_set_check_failure_can_be_merged(self, check_run_handler: CheckRunHandler) -> None:
        """Test setting can-be-merged check to failure status using generic method."""
        output = {"title": "Merge failed", "summary": "Merge summary"}
        with patch.object(check_run_handler, "set_check_run_status") as mock_set_status:
            await check_run_handler.set_check_failure(name=CAN_BE_MERGED_STR, output=output)
            mock_set_status.assert_called_once_with(check_run=CAN_BE_MERGED_STR, conclusion=FAILURE_STR, output=output)

    @pytest.mark.asyncio
    async def test_set_check_queued_container_build(self, check_run_handler: CheckRunHandler) -> None:
        """Test setting container build check to queued status."""
        with patch.object(check_run_handler, "set_check_run_status") as mock_set_status:
            await check_run_handler.set_check_queued(name=BUILD_CONTAINER_STR)
            mock_set_status.assert_called_once_with(check_run=BUILD_CONTAINER_STR, status=QUEUED_STR, output=None)

    @pytest.mark.asyncio
    async def test_set_check_in_progress_container_build(self, check_run_handler: CheckRunHandler) -> None:
        """Test setting container build check to in progress status."""
        with patch.object(check_run_handler, "set_check_run_status") as mock_set_status:
            await check_run_handler.set_check_in_progress(name=BUILD_CONTAINER_STR)
            mock_set_status.assert_called_once_with(check_run=BUILD_CONTAINER_STR, status=IN_PROGRESS_STR)

    @pytest.mark.asyncio
    async def test_set_check_success_container_build(self, check_run_handler: CheckRunHandler) -> None:
        """Test setting container build check to success status."""
        output = {"title": "Container built", "summary": "Container summary"}
        with patch.object(check_run_handler, "set_check_run_status") as mock_set_status:
            await check_run_handler.set_check_success(name=BUILD_CONTAINER_STR, output=output)
            mock_set_status.assert_called_once_with(
                check_run=BUILD_CONTAINER_STR, conclusion=SUCCESS_STR, output=output
            )

    @pytest.mark.asyncio
    async def test_set_check_failure_container_build(self, check_run_handler: CheckRunHandler) -> None:
        """Test setting container build check to failure status."""
        output = {"title": "Container build failed", "summary": "Container summary"}
        with patch.object(check_run_handler, "set_check_run_status") as mock_set_status:
            await check_run_handler.set_check_failure(name=BUILD_CONTAINER_STR, output=output)
            mock_set_status.assert_called_once_with(
                check_run=BUILD_CONTAINER_STR, conclusion=FAILURE_STR, output=output
            )

    @pytest.mark.asyncio
    async def test_set_check_queued_python_module_install(self, check_run_handler: CheckRunHandler) -> None:
        """Test setting python module install check to queued status."""
        with patch.object(check_run_handler, "set_check_run_status") as mock_set_status:
            await check_run_handler.set_check_queued(name=PYTHON_MODULE_INSTALL_STR)
            mock_set_status.assert_called_once_with(check_run=PYTHON_MODULE_INSTALL_STR, status=QUEUED_STR, output=None)

    @pytest.mark.asyncio
    async def test_set_check_in_progress_python_module_install(self, check_run_handler: CheckRunHandler) -> None:
        """Test setting python module install check to in progress status."""
        with patch.object(check_run_handler, "set_check_run_status") as mock_set_status:
            await check_run_handler.set_check_in_progress(name=PYTHON_MODULE_INSTALL_STR)
            mock_set_status.assert_called_once_with(check_run=PYTHON_MODULE_INSTALL_STR, status=IN_PROGRESS_STR)

    @pytest.mark.asyncio
    async def test_set_check_success_python_module_install(self, check_run_handler: CheckRunHandler) -> None:
        """Test setting python module install check to success status."""
        output = {"title": "Module installed", "summary": "Module summary"}
        with patch.object(check_run_handler, "set_check_run_status") as mock_set_status:
            await check_run_handler.set_check_success(name=PYTHON_MODULE_INSTALL_STR, output=output)
            mock_set_status.assert_called_once_with(
                check_run=PYTHON_MODULE_INSTALL_STR, conclusion=SUCCESS_STR, output=output
            )

    @pytest.mark.asyncio
    async def test_set_check_failure_python_module_install(self, check_run_handler: CheckRunHandler) -> None:
        """Test setting python module install check to failure status."""
        output = {"title": "Module install failed", "summary": "Module summary"}
        with patch.object(check_run_handler, "set_check_run_status") as mock_set_status:
            await check_run_handler.set_check_failure(name=PYTHON_MODULE_INSTALL_STR, output=output)
            mock_set_status.assert_called_once_with(
                check_run=PYTHON_MODULE_INSTALL_STR, conclusion=FAILURE_STR, output=output
            )

    @pytest.mark.asyncio
    async def test_set_check_queued_conventional_title(self, check_run_handler: CheckRunHandler) -> None:
        """Test setting conventional title check to queued status."""
        with patch.object(check_run_handler, "set_check_run_status") as mock_set_status:
            await check_run_handler.set_check_queued(name=CONVENTIONAL_TITLE_STR)
            mock_set_status.assert_called_once_with(check_run=CONVENTIONAL_TITLE_STR, status=QUEUED_STR, output=None)

    @pytest.mark.asyncio
    async def test_set_check_in_progress_conventional_title(self, check_run_handler: CheckRunHandler) -> None:
        """Test setting conventional title check to in progress status."""
        with patch.object(check_run_handler, "set_check_run_status") as mock_set_status:
            await check_run_handler.set_check_in_progress(name=CONVENTIONAL_TITLE_STR)
            mock_set_status.assert_called_once_with(check_run=CONVENTIONAL_TITLE_STR, status=IN_PROGRESS_STR)

    @pytest.mark.asyncio
    async def test_set_check_success_conventional_title(self, check_run_handler: CheckRunHandler) -> None:
        """Test setting conventional title check to success status."""
        output = {"title": "Title valid", "summary": "Title summary"}
        with patch.object(check_run_handler, "set_check_run_status") as mock_set_status:
            await check_run_handler.set_check_success(name=CONVENTIONAL_TITLE_STR, output=output)
            mock_set_status.assert_called_once_with(
                check_run=CONVENTIONAL_TITLE_STR, conclusion=SUCCESS_STR, output=output
            )

    @pytest.mark.asyncio
    async def test_set_check_failure_conventional_title(self, check_run_handler: CheckRunHandler) -> None:
        """Test setting conventional title check to failure status."""
        output = {"title": "Title invalid", "summary": "Title summary"}
        with patch.object(check_run_handler, "set_check_run_status") as mock_set_status:
            await check_run_handler.set_check_failure(name=CONVENTIONAL_TITLE_STR, output=output)
            mock_set_status.assert_called_once_with(
                check_run=CONVENTIONAL_TITLE_STR, conclusion=FAILURE_STR, output=output
            )

    @pytest.mark.asyncio
    async def test_set_check_in_progress_cherry_picked(self, check_run_handler: CheckRunHandler) -> None:
        """Test setting cherry pick check to in progress status using generic method."""
        with patch.object(check_run_handler, "set_check_run_status") as mock_set_status:
            await check_run_handler.set_check_in_progress(name=CHERRY_PICKED_LABEL)
            mock_set_status.assert_called_once_with(check_run=CHERRY_PICKED_LABEL, status=IN_PROGRESS_STR)

    @pytest.mark.asyncio
    async def test_set_check_success_cherry_picked(self, check_run_handler: CheckRunHandler) -> None:
        """Test setting cherry pick check to success status using generic method."""
        output = {"title": "Cherry pick successful", "summary": "Cherry pick summary"}
        with patch.object(check_run_handler, "set_check_run_status") as mock_set_status:
            await check_run_handler.set_check_success(name=CHERRY_PICKED_LABEL, output=output)
            mock_set_status.assert_called_once_with(
                check_run=CHERRY_PICKED_LABEL, conclusion=SUCCESS_STR, output=output
            )

    @pytest.mark.asyncio
    async def test_set_check_failure_cherry_picked(self, check_run_handler: CheckRunHandler) -> None:
        """Test setting cherry pick check to failure status using generic method."""
        output = {"title": "Cherry pick failed", "summary": "Cherry pick summary"}
        with patch.object(check_run_handler, "set_check_run_status") as mock_set_status:
            await check_run_handler.set_check_failure(name=CHERRY_PICKED_LABEL, output=output)
            mock_set_status.assert_called_once_with(
                check_run=CHERRY_PICKED_LABEL, conclusion=FAILURE_STR, output=output
            )

    @pytest.mark.asyncio
    async def test_set_check_run_status_success(self, check_run_handler: CheckRunHandler) -> None:
        """Test setting check run status successfully."""
        with patch.object(
            check_run_handler.github_webhook.repository_by_github_app, "create_check_run", return_value=None
        ):
            with patch.object(check_run_handler.github_webhook.logger, "info") as mock_info:
                await check_run_handler.set_check_run_status(
                    check_run="test-check", status="queued", conclusion="", output=None
                )
                mock_info.assert_not_called()  # Only called for certain conclusions

    @pytest.mark.asyncio
    async def test_set_check_run_status_with_conclusion(self, check_run_handler: CheckRunHandler) -> None:
        """Test setting check run status with conclusion."""
        with patch.object(
            check_run_handler.github_webhook.repository_by_github_app, "create_check_run", return_value=None
        ):
            with patch.object(check_run_handler.github_webhook.logger, "info") as mock_info:
                await check_run_handler.set_check_run_status(
                    check_run="test-check", status="", conclusion="success", output=None
                )
                mock_info.assert_called_once()

    @pytest.mark.asyncio
    async def test_set_check_run_status_with_output(self, check_run_handler: CheckRunHandler) -> None:
        """Test setting check run status with output."""
        with patch.object(
            check_run_handler.github_webhook.repository_by_github_app, "create_check_run", return_value=None
        ):
            with patch.object(check_run_handler.github_webhook.logger, "info") as mock_info:
                output = {"title": "Test", "summary": "Summary"}
                await check_run_handler.set_check_run_status(
                    check_run="test-check", status="queued", conclusion="", output=output
                )
                mock_info.assert_not_called()

    @pytest.mark.asyncio
    async def test_set_check_run_status_exception_handling(self, check_run_handler: CheckRunHandler) -> None:
        """Test setting check run status with exception handling."""
        # Patch create_check_run as a real function that raises, then succeeds
        call_count = {"count": 0}

        def create_check_run_side_effect(*args: object, **kwargs: object) -> None:
            if call_count["count"] == 0:
                call_count["count"] += 1
                raise Exception("API Error")
            call_count["count"] += 1
            return None

        with patch.object(
            check_run_handler.github_webhook.repository_by_github_app,
            "create_check_run",
            side_effect=create_check_run_side_effect,
        ):
            with patch.object(check_run_handler.github_webhook.logger, "debug") as mock_debug:
                await check_run_handler.set_check_run_status(
                    check_run="test-check", status="queued", conclusion="", output=None
                )
                # Should be called twice - once for the original attempt, once for the fallback
                assert call_count["count"] == 2
                mock_debug.assert_called()

    @pytest.mark.asyncio
    async def test_set_check_run_status_fallback_drops_rejected_output(
        self, check_run_handler: CheckRunHandler
    ) -> None:
        """A payload GitHub rejected is retried without its detail so the check still completes.

        Retrying the identical oversized output fails the same way and leaves the check stuck
        in_progress with nothing reported.
        """
        attempts: list[dict[str, Any]] = []

        def create_check_run_side_effect(*args: object, **kwargs: Any) -> None:
            attempts.append(kwargs)
            if len(attempts) == 1:
                raise Exception("summary exceeds a maximum bytesize of 65535")
            return None

        with patch.object(
            check_run_handler.github_webhook.repository_by_github_app,
            "create_check_run",
            side_effect=create_check_run_side_effect,
        ):
            await check_run_handler.set_check_run_status(
                check_run="tox",
                conclusion=FAILURE_STR,
                output={"title": "Tox", "summary": "reason", "text": "x" * 70000},
            )

        assert len(attempts) == 2
        assert attempts[1]["conclusion"] == FAILURE_STR
        assert attempts[1]["status"] == "completed"
        assert attempts[1]["output"] == {"title": "Tox", "summary": "reason"}
        assert "text" not in attempts[1]["output"]

    @pytest.mark.asyncio
    async def test_set_check_run_status_fallback_failure_is_raised(self, check_run_handler: CheckRunHandler) -> None:
        """When both attempts fail the caller must learn that reporting failed."""

        def create_check_run_side_effect(*args: object, **kwargs: Any) -> None:
            raise Exception("API is down")

        with patch.object(
            check_run_handler.github_webhook.repository_by_github_app,
            "create_check_run",
            side_effect=create_check_run_side_effect,
        ):
            with patch.object(check_run_handler.logger, "exception") as mock_exception:
                with pytest.raises(Exception, match="API is down"):
                    await check_run_handler.set_check_run_status(
                        check_run="tox", conclusion=FAILURE_STR, output={"title": "Tox"}
                    )
                assert mock_exception.call_count == 2

    def test_get_check_run_text_normal_length(self, check_run_handler: CheckRunHandler) -> None:
        """Test getting check run text with normal length."""
        err = "Error message"
        out = "Output message"

        result = check_run_handler.get_check_run_text(err, out)

        expected = "```\nError message\n\nOutput message\n```"
        assert result == expected

    def test_get_check_run_text_long_length(self, check_run_handler: CheckRunHandler) -> None:
        """Output over the GitHub limit keeps the tail, the closing fence and an elision marker."""
        # Every line carries a 3-byte glyph: at 65534 characters this used to take the payload
        # over GitHub's 65535 *byte* cap, which silently ate the end of the log.
        long_out = ("tox: OK \u2714 / FAIL \u2716\n" * 5000) + "FAILED test_x.py::test_y\n"

        result = check_run_handler.get_check_run_text("Error line", long_out)

        assert len(result.encode("utf-8")) <= 65535, "Payload must stay within GitHub's byte limit"
        assert result.startswith("```\n")
        assert result.endswith("\n```"), "Closing fence must never be truncated away"
        assert "FAILED test_x.py::test_y" in result, "Tail of the log must survive truncation"
        assert "bytes omitted" in result

    def test_get_check_run_text_truncation_keeps_tail_not_head(self, check_run_handler: CheckRunHandler) -> None:
        """The tail is the verdict, so it is what survives; setup noise at the head goes first."""
        out = "SETUP-NOISE\n" + "\n".join(f"PASSED test_{i}" for i in range(6000)) + "\nREAL-FAILURE-REASON\n"

        result = check_run_handler.get_check_run_text("", out)

        assert "REAL-FAILURE-REASON" in result
        # Both anchors are pytest-less here, so the failure marker is the only one: the omitted
        # range is the middle of the log.
        assert "bytes omitted from the middle" in result or "bytes omitted before" in result
        assert len(result.encode("utf-8")) <= 65535

    def test_get_check_run_text_caps_a_single_huge_line(self, check_run_handler: CheckRunHandler) -> None:
        """One pathological line must not eat the budget - it is collapsed in place instead.

        A 70 000-character line used to consume the whole window, leaving room for nothing else.
        """
        out = "SETUP-NOISE\n" + ("x" * 70_000) + "\nREAL-FAILURE-REASON\n"

        result = check_run_handler.get_check_run_text("", out)

        assert "[line 70000 chars]" in result
        assert "REAL-FAILURE-REASON" in result
        assert len(result.encode("utf-8")) <= 65535

    def test_get_check_run_text_keeps_failure_section_ahead_of_the_tail(
        self, check_run_handler: CheckRunHandler
    ) -> None:
        """A failure section buried behind thousands of passing lines is kept, not truncated away."""
        out = (
            "\n".join(f"PASSED test_{i}" for i in range(5000))
            + "\n=================================== FAILURES ===================================\n"
            + "_____________________ test_buried_failure _____________________\n"
            + "tests/test_x.py:5: in test_buried_failure\n"
            + "E   AssertionError: "
            + "y" * 40_000
            + "\n"
            + "\n".join(f"COVERAGE-LINE {i}" for i in range(2000))
            + "\nVERDICT-LINE\n"
        )

        result = check_run_handler.get_check_run_text("", out)

        assert result.index("==== FAILURES ====") < 200, "failure section must come first"
        assert "test_buried_failure" in result
        assert "VERDICT-LINE" in result, "the verdict at the end must still be there"
        assert len(result.encode("utf-8")) <= 65535

    def test_get_check_run_text_failure_section_over_budget(self, check_run_handler: CheckRunHandler) -> None:
        """When the failure section itself is over budget, keep its head and name the cut.

        Its tail is the end of the log, which is kept anyway, so keeping it here would print the
        same bytes twice.
        """
        out = (
            "\n".join(f"PASSED test_{i}" for i in range(3000))
            + "\n==================== FAILURES ====================\n"
            + "\n".join(f"failure detail {i}" for i in range(20000))
            + "\nVERDICT-LINE\n"
        )

        result = check_run_handler.get_check_run_text("", out)

        assert "failure section truncated:" in result
        assert "==================== FAILURES ====================" in result
        assert result.count("VERDICT-LINE") == 1, "the log tail must not be duplicated"

        # The kept head must also appear exactly once - the old head+tail split printed it twice.
        detail = next(line for line in result.splitlines() if line.startswith("failure detail "))
        assert result.count(detail) == 1 or len(result.splitlines()) < 10
        assert len(result.encode("utf-8")) <= 65535

    def test_get_check_run_text_prefers_failures_section_over_an_early_generic_error(
        self, check_run_handler: CheckRunHandler
    ) -> None:
        """An early generic 'error:' line must not anchor ahead of the real pytest failure block."""
        out = (
            "error: could not read optional config\n"
            + "\n".join(f"PASSED test_{i}" for i in range(3000))
            + "\n==================== FAILURES ====================\n"
            + "____ test_it ____\ntests/test_x.py:9: in test_it\nE   AssertionError: the diagnosis\n"
            + "\n".join(f"detail {i} " + "z" * 60 for i in range(3000))
            + "\n1 failed in 2s\n"
        )

        result = check_run_handler.get_check_run_text("", out)

        assert "the diagnosis" in result, "the traceback must be inside the window"
        assert "==== FAILURES ====" in result[:400]

    def test_get_check_run_text_keeps_the_explanation_before_a_verdict(
        self, check_run_handler: CheckRunHandler
    ) -> None:
        """A custom check often explains itself before printing FAILED; that explanation must stay."""
        out = (
            "\n".join(f"step {i} ok" for i in range(3000))
            + "\nERROR: disk quota exceeded\n"
            + "the volume holding /tmp has 0 bytes free\n"
            + "FAILED\n"
            + "\n".join(f"detail {i} " + "z" * 60 for i in range(3000))
            + "\nexit status 1\n"
        )

        result = check_run_handler.get_check_run_text("", out)
        summary = check_run_handler.get_check_run_summary("", out)

        assert "disk quota exceeded" in result
        assert "0 bytes free" in result
        assert result.index("disk quota exceeded") < 1500
        assert "disk quota exceeded" in summary, "the inline summary must carry the explanation"
        assert "0 bytes free" in summary

    def test_get_check_run_text_keeps_an_early_custom_failure_over_a_later_error(
        self, check_run_handler: CheckRunHandler
    ) -> None:
        """A later generic 'error:' must not supersede an earlier custom-check failure."""
        out = (
            "\n".join(f"step {i} ok" for i in range(3000))
            + "\nFAILED - the real diagnosis is here\n"
            + "\n".join(f"detail {i} " + "z" * 60 for i in range(3000))
            + "\nerror: cleanup also reported a problem\n"
            + "\nexit status 1\n"
        )

        result = check_run_handler.get_check_run_text("", out)

        assert "the real diagnosis is here" in result
        assert result.index("the real diagnosis is here") < 1500

    def test_get_check_run_text_prefers_the_failure_section_over_progress_lines(
        self, check_run_handler: CheckRunHandler
    ) -> None:
        """A pytest progress line must not become the anchor and push the tracebacks out.

        'tests/x.py::test FAILED [ 47%]' appears long before '==== FAILURES ===='; anchoring on the
        progress line kept thousands of PASSED/FAILED lines and cut the tracebacks instead.
        """
        out = (
            "\n".join(f"PASSED test_{i}" for i in range(500))
            + "\ntests/test_x.py::test_it FAILED [ 47%]\n"
            + "\n".join(f"PASSED test_{i}" for i in range(500, 3000))
            + "\n==================== FAILURES ====================\n"
            + "____ test_it ____\ntests/test_x.py:9: in test_it\nE   AssertionError: the diagnosis\n"
            + "\n".join(f"detail {i} " + "z" * 60 for i in range(3000))
            + "\n1 failed in 2s\n"
        )

        result = check_run_handler.get_check_run_text("", out)

        head = result[:400]
        assert "==== FAILURES ====" in head or "the diagnosis" in head
        assert "test_it FAILED [ 47%]" not in head, "the progress line must not be the anchor"

    def test_get_check_run_text_anchors_on_a_bare_failed_line(self, check_run_handler: CheckRunHandler) -> None:
        """A custom check prints 'FAILED ...' with no pytest section header and must still anchor."""
        out = (
            "\n".join(f"step {i} ok" for i in range(4000))
            + "\nFAILED - the diagnosis is right here\n"
            + "\n".join(f"noise {i}" for i in range(4000))
        )

        result = check_run_handler.get_check_run_text("", out)

        assert "FAILED - the diagnosis is right here" in result
        # The anchor reaches back over the explanation block, so the verdict is a few hundred bytes
        # in rather than at byte 0 - still far from being buried in the log.
        assert result.index("FAILED - the diagnosis") < 1500, "the verdict line must lead the page"

    def test_get_check_run_text_marks_head_and_middle_gaps_separately(self, check_run_handler: CheckRunHandler) -> None:
        """Bytes omitted before the failure and after it are different ranges and are both marked."""
        out = (
            "\n".join(f"PASSED test_{i}" for i in range(3000))
            + "\n==================== FAILURES ====================\n"
            + "\n".join(f"failure detail {i} " + "z" * 60 for i in range(3000))
            + "\nmore failure output\n"
            + "\n".join(f"COVERAGE {i}" for i in range(2000))
            + "\nVERDICT\n"
        )

        result = check_run_handler.get_check_run_text("", out)

        assert "bytes omitted before the failure" in result
        assert "bytes omitted from the middle of the output" in result
        assert "VERDICT" in result
        assert len(result.encode("utf-8")) <= 65535

    def test_get_check_run_text_keeps_earlier_of_several_failed_lists(self, check_run_handler: CheckRunHandler) -> None:
        """Multi-environment runs emit several summaries; earlier ones must not be discarded."""
        first = "\n".join(f"FAILED tests/a.py::test_{i} - boom" for i in range(50))
        second = "\n".join(f"FAILED tests/b.py::test_{i} - boom" for i in range(50))
        out = (
            "\n".join(f"PASSED test_{i}" for i in range(3000))
            + "\n==================== FAILURES ====================\n"
            + "\n".join(f"failure detail {i} " + "z" * 60 for i in range(2000))
            + "\n=========================== short test summary info ============================\n"
            + first
            + "\n=========================== short test summary info ============================\n"
            + second
            + "\n100 failed in 2s\n"
        )

        result = check_run_handler.get_check_run_text("", out)

        assert "FAILED tests/a.py::test_0" in result, "the earlier failed-test list must survive"
        assert "FAILED tests/b.py::test_0" in result

    def test_get_check_run_summary_fence_cannot_be_closed_by_output(self, check_run_handler: CheckRunHandler) -> None:
        """A check that prints the fence characters must not be able to escape the code block."""
        out = "before\n~~~\n**rendered as markdown, not a log**\n~~~\nafter"

        summary = check_run_handler.get_check_run_summary("", out)

        fence = summary.splitlines()[0]
        assert set(fence) == {"~"}
        assert len(fence) > 3, "fence must be longer than anything in the excerpt"
        assert summary.startswith(fence + "\n") and summary.endswith("\n" + fence)

    def test_get_check_run_text_reserves_room_for_its_own_fence(self, check_run_handler: CheckRunHandler) -> None:
        """A long fence must not push a near-limit payload over GitHub's cap.

        Overshooting the limit sends an otherwise passing check through the rejected-payload
        fallback, which reports failure with no text at all.
        """
        # A 2 000-backtick line survives the per-line cap and forces a 2 001-byte fence per end.
        body = ("x" * 60 + "\n") * 1000 + "`" * 2000 + "\n"

        result = check_run_handler.get_check_run_text("", body)
        size = len(result.encode())

        assert size <= 65535, f"payload is {size} bytes, over GitHub's limit"
        fence = result.splitlines()[0]
        assert len(fence) == 2001, "the fence must still out-run the content"

    def test_get_check_run_text_fence_cannot_be_closed_by_output(self, check_run_handler: CheckRunHandler) -> None:
        """Same for the details block: output containing ``` gets a longer fence."""
        out = "\n".join(f"line {i}" for i in range(8000)) + "\n```\nfake fence\n```\n"

        result = check_run_handler.get_check_run_text("", out)

        fence = result.splitlines()[0]
        assert set(fence) == {"`"}
        assert len(fence) > 3
        assert result.endswith("\n" + fence)

    def test_get_check_run_text_fills_the_budget(self, check_run_handler: CheckRunHandler) -> None:
        """A small failed-test list must not leave most of the allowance unused.

        A 300 KB failure section plus a one-line failed list used to post 28 KB of a 65 KB
        allowance because the failure section was capped independently of the list.
        """
        out = (
            "\n".join(f"PASSED test_{i}" for i in range(1000))
            + "\n==================== FAILURES ===================="
            + "\n"
            + "\n".join(f"failure detail {i} " + "z" * 60 for i in range(3000))
            + "\n=========================== short test summary info ============================"
            + "\nFAILED tests/test_one.py::test_it - AssertionError: boom"
            + "\n1 failed, 1000 passed in 2.51s"
            + "\n"
        )

        result = check_run_handler.get_check_run_text("", out)
        size = len(result.encode())

        assert size <= 65535
        assert size > 60_000, f"budget left unused: only {size} bytes posted"
        assert result.index("==================== FAILURES") < 200, "failure section must lead the page"
        assert "FAILED tests/test_one.py::test_it" in result

    def test_get_check_run_text_logs_full_redacted_output_before_truncation(
        self, check_run_handler: CheckRunHandler
    ) -> None:
        """The complete output reaches the server log at the default INFO level.

        The GitHub payload only carries a window of it, so the log is the only place the rest can
        survive (issue #1090) - a DEBUG-only dump is never written at the default log level.
        """
        long_err = "\n".join("E" * 200 for _ in range(50))
        long_out = "\n".join("O" * 200 for _ in range(500))

        check_run_handler.get_check_run_text(long_err, long_out)

        info_calls = [str(call) for call in check_run_handler.logger.info.call_args_list]
        full_output_logged = any("Full check run output" in call and "GitHub limit is" in call for call in info_calls)
        assert full_output_logged, "Expected an INFO log with the full output before truncation"

    def test_get_check_run_text_logs_truncation_size_at_info(self, check_run_handler: CheckRunHandler) -> None:
        """Truncation is recorded at INFO so the server log says what GitHub did not receive."""
        check_run_handler.get_check_run_text("", "\n".join("O" * 200 for _ in range(500)))

        info_calls = [str(call) for call in check_run_handler.logger.info.call_args_list]
        assert any("exceeds the GitHub limit" in call for call in info_calls)
        assert any("omitted" in call for call in info_calls)

    def test_get_check_run_text_full_log_has_secrets_redacted(self, check_run_handler: CheckRunHandler) -> None:
        """The full-output log entry redacts secrets before writing."""
        long_out = "\n".join("O" * 200 for _ in range(500))
        err_with_secret = "Error: auth failed with token test-token and user test-user"  # pragma: allowlist secret

        check_run_handler.get_check_run_text(err_with_secret, long_out)

        info_calls = [str(call) for call in check_run_handler.logger.info.call_args_list]
        full_log_calls = [c for c in info_calls if "Full check run output" in c]
        assert full_log_calls, "Expected full output log entry"
        for call in full_log_calls:
            assert "test-token" not in call, "Secret token leaked in the log"
            assert "test-user" not in call, "Username leaked in the log"
            assert "*****" in call, "Expected redacted placeholder in the log"

    def test_get_check_run_text_no_log_when_not_truncated(self, check_run_handler: CheckRunHandler) -> None:
        """Test that no full output debug log is emitted when output fits within limit."""
        err = "Short error"
        out = "Short output"

        check_run_handler.logger.debug.reset_mock()
        check_run_handler.get_check_run_text(err, out)

        # Debug should NOT contain "Full check run output" for short text
        debug_calls = [str(call) for call in check_run_handler.logger.debug.call_args_list]
        full_output_logged = any("Full check run output" in call for call in debug_calls)
        assert not full_output_logged, "Should not log full output when no truncation needed"

    def test_get_check_run_text_token_replacement(self, check_run_handler: CheckRunHandler) -> None:
        """Test that sensitive tokens are replaced in check run text."""
        err = "Error with token: test-token"
        out = "Output with token: test-token"

        result = check_run_handler.get_check_run_text(err, out)

        # Tokens should be replaced with *****
        assert "test-token" not in result
        assert "*****" in result

    def test_get_check_run_text_container_credentials_replacement(self, check_run_handler: CheckRunHandler) -> None:
        """Test that container credentials are replaced in check run text."""
        err = "Error with user: test-user"
        out = "Output with pass: test-pass"

        result = check_run_handler.get_check_run_text(err, out)

        # Credentials should be replaced with *****
        assert "test-user" not in result
        assert "test-pass" not in result
        assert "*****" in result

    def test_get_check_run_summary_empty_streams(self, check_run_handler: CheckRunHandler) -> None:
        """No output means no summary rather than an empty code fence."""
        assert check_run_handler.get_check_run_summary("", "") == ""
        assert check_run_handler.get_check_run_summary("   \n", "\n") == ""

    def test_get_check_run_summary_is_tail_only(self, check_run_handler: CheckRunHandler) -> None:
        """The summary is the end of each stream - the part that says why a check failed."""
        out = "\n".join(f"PASSED test_{i}" for i in range(500)) + "\nFAILED test_last.py::test_x"

        summary = check_run_handler.get_check_run_summary("", out)

        assert summary.startswith("~~~\n")
        assert summary.endswith("\n~~~")
        assert "FAILED test_last.py::test_x" in summary
        assert "PASSED test_0" not in summary, "Summary must not carry the whole log"
        assert len(summary.encode("utf-8")) <= 65535

    def test_get_check_run_summary_includes_stderr(self, check_run_handler: CheckRunHandler) -> None:
        """Both streams can carry the reason, so the excerpt covers both."""
        summary = check_run_handler.get_check_run_summary("Traceback: boom", "collected 3 items")

        assert "collected 3 items" in summary
        assert "Traceback: boom" in summary

    def test_get_check_run_summary_leads_with_the_failure_section(self, check_run_handler: CheckRunHandler) -> None:
        """The inline summary must state the failure, not just the last lines of noise."""
        out = (
            "\n".join(f"PASSED test_{i}" for i in range(300))
            + "\n==================== FAILURES ====================\n"
            + "_____________________ test_the_real_problem _____________________\n"
            + "tests/test_x.py:9: in test_the_real_problem\n"
            + "E   AssertionError: expected 1 got 2\n"
            + "\n".join(f"coverage noise {i}" for i in range(200))
            + "\n1 failed, 300 passed\n"
        )

        summary = check_run_handler.get_check_run_summary("", out)

        assert "test_the_real_problem" in summary
        assert "expected 1 got 2" in summary
        assert summary.index("FAILURES") < 200
        assert "1 failed, 300 passed" in summary, "the verdict must still be visible"

    def test_get_check_run_title_reports_the_verdict(self, check_run_handler: CheckRunHandler) -> None:
        """The heading must not repeat the check name GitHub already shows above it."""
        assert check_run_handler.get_check_run_title("Tox", "", "16 passed", passed=True) == "Tox passed"
        assert check_run_handler.get_check_run_title("Tox", "", "boom", passed=False) == "Tox failed"

    def test_get_check_run_title_uses_the_failure_line(self, check_run_handler: CheckRunHandler) -> None:
        """On failure the heading names what failed."""
        out = "PASSED a\nFAILED tests/test_x.py::test_y\n  evaluation failed :("

        title = check_run_handler.get_check_run_title("Tox", "", out, passed=False)

        assert title == "FAILED tests/test_x.py::test_y"

    def test_get_check_run_title_counts_hundreds_of_failures(self, check_run_handler: CheckRunHandler) -> None:
        """With more failures than the window can show, the count is the useful heading."""
        out = "FAILED tests/test_x.py::test_0\nFAILED tests/test_x.py::test_399\n400 failed, 16 passed in 2.51s"

        title = check_run_handler.get_check_run_title("Tox", "", out, passed=False)

        assert title == "400 failed, 16 passed in 2.51s"

    def test_get_check_run_text_keeps_the_whole_failed_list(self, check_run_handler: CheckRunHandler) -> None:
        """Hundreds of failures: the list of what failed must survive whole, not cut mid-list."""
        failures = "\n".join(
            f"FAILED tests/test_many.py::test_failure_{i:03d} - AssertionError: E2E-FAIL-{i:03d}" for i in range(400)
        )
        out = (
            "\n".join(f"PASSED test_{i}" for i in range(2000))
            + "\n==================== FAILURES ====================\n"
            + "\n".join(f"failure detail {i} " + "z" * 60 for i in range(3000))
            + "\n=========================== short test summary info ============================\n"
            + failures
            + "\n400 failed, 16 passed in 2.51s\n"
        )

        result = check_run_handler.get_check_run_text("", out)

        assert result.count("FAILED tests/test_many.py::test_failure_") == 400, "failed list must be complete"
        assert "test_failure_000" in result and "test_failure_399" in result
        assert "==== FAILURES ====" in result, "the first failure detail must lead the page"
        assert "400 failed, 16 passed" in result
        assert len(result.encode("utf-8")) <= 65535

    def test_get_check_run_summary_redacts_secrets(self, check_run_handler: CheckRunHandler) -> None:
        """The summary is posted to GitHub, so it gets the same redaction as the text."""
        summary = check_run_handler.get_check_run_summary("failed with token test-token", "")

        assert "test-token" not in summary
        assert "*****" in summary

    def test_get_check_run_summary_survives_backtick_fences(self, check_run_handler: CheckRunHandler) -> None:
        """Output containing ``` must not break the summary fence."""
        summary = check_run_handler.get_check_run_summary("", "```\nnot a fence\n```")

        assert summary.startswith("~~~\n")
        assert summary.endswith("\n~~~")
        assert "not a fence" in summary

    @pytest.mark.asyncio
    async def test_is_check_run_in_progress_true(self, check_run_handler: CheckRunHandler) -> None:
        """Test checking if check run is in progress - returns True."""
        mock_check_run = Mock()
        mock_check_run.name = "test-check"
        mock_check_run.status = IN_PROGRESS_STR

        def get_check_runs() -> list:
            return [mock_check_run]

        with patch.object(check_run_handler.github_webhook.last_commit, "get_check_runs", side_effect=get_check_runs):
            result = await check_run_handler.is_check_run_in_progress("test-check")
            assert result is True

    @pytest.mark.asyncio
    async def test_is_check_run_in_progress_false(self, check_run_handler: CheckRunHandler) -> None:
        """Test checking if check run is in progress - returns False."""
        mock_check_run = Mock()
        mock_check_run.name = "test-check"
        mock_check_run.status = "completed"

        def get_check_runs() -> list:
            return [mock_check_run]

        with patch.object(check_run_handler.github_webhook.last_commit, "get_check_runs", side_effect=get_check_runs):
            result = await check_run_handler.is_check_run_in_progress("test-check")
            assert result is False

    @pytest.mark.asyncio
    async def test_is_check_run_in_progress_no_last_commit(self, check_run_handler: CheckRunHandler) -> None:
        """Test checking if check run is in progress when no last commit."""
        with patch.object(check_run_handler.github_webhook, "last_commit", None):
            result = await check_run_handler.is_check_run_in_progress("test-check")
            assert result is False

    @pytest.mark.asyncio
    async def test_required_check_failed_or_no_status(self, check_run_handler: CheckRunHandler) -> None:
        """Test checking for failed or no status checks."""
        mock_pull_request = Mock()
        mock_check_run = Mock()
        mock_check_run.name = "test-check"
        mock_check_run.conclusion = FAILURE_STR

        with patch.object(check_run_handler, "all_required_status_checks", return_value=["test-check"]):
            result = await check_run_handler.required_check_failed_or_no_status(
                mock_pull_request, [mock_check_run], [], []
            )

            assert "test-check" in result

    @pytest.mark.asyncio
    async def test_all_required_status_checks(self, check_run_handler: CheckRunHandler) -> None:
        """Test getting all required status checks."""
        mock_pull_request = Mock()

        with patch.object(check_run_handler, "get_branch_required_status_checks", return_value=["branch-check"]):
            result = await check_run_handler.all_required_status_checks(mock_pull_request)

            # Should include all enabled checks plus branch checks
            expected_checks = [
                TOX_STR,
                VERIFIED_LABEL_STR,
                BUILD_CONTAINER_STR,
                PYTHON_MODULE_INSTALL_STR,
                CONVENTIONAL_TITLE_STR,
                "branch-check",
            ]
            assert all(check in result for check in expected_checks)

    @pytest.mark.asyncio
    async def test_get_branch_required_status_checks_public_repo(self, check_run_handler: CheckRunHandler) -> None:
        """Test getting branch required status checks for public repository."""
        mock_pull_request = Mock()
        mock_pull_request.base.ref = "main"
        mock_branch = Mock()
        mock_branch_protection = Mock()
        mock_branch_protection.required_status_checks.contexts = ["branch-check-1", "branch-check-2"]
        with patch.object(check_run_handler.repository, "private", False):

            def get_branch(ref: object) -> Mock:
                return mock_branch

            def get_protection() -> Mock:
                return mock_branch_protection

            with patch.object(check_run_handler.repository, "get_branch", side_effect=get_branch):
                with patch.object(mock_branch, "get_protection", side_effect=get_protection):
                    result = await check_run_handler.get_branch_required_status_checks(mock_pull_request)
                    assert result == ["branch-check-1", "branch-check-2"]

    @pytest.mark.asyncio
    async def test_get_branch_required_status_checks_private_repo(self, check_run_handler: CheckRunHandler) -> None:
        """Test getting branch required status checks for private repository."""
        mock_pull_request = Mock()
        with patch.object(check_run_handler.repository, "private", True):
            with patch.object(check_run_handler.github_webhook.logger, "info") as mock_info:
                result = await check_run_handler.get_branch_required_status_checks(mock_pull_request)
                assert result == []
                mock_info.assert_called_once()

    @pytest.mark.asyncio
    async def test_branch_protection_requires_up_to_date_strict(self, check_run_handler: CheckRunHandler) -> None:
        """Test that the strict required status checks setting is read from GitHub."""
        mock_pull_request = Mock()
        mock_pull_request.base.ref = "main"
        mock_branch_protection = Mock()
        mock_branch_protection.required_status_checks.strict = True
        mock_branch_protection.required_status_checks.contexts = ["can-be-merged"]

        with (
            patch("asyncio.to_thread", new=_inline_to_thread),
            patch.object(check_run_handler.repository, "get_branch", return_value=Mock()),
            patch.object(
                check_run_handler.repository.get_branch.return_value,  # type: ignore[attr-defined]
                "get_protection",
                return_value=mock_branch_protection,
            ),
        ):
            assert await check_run_handler.branch_protection_requires_up_to_date(mock_pull_request) is True

    @pytest.mark.asyncio
    async def test_branch_protection_requires_up_to_date_not_strict(self, check_run_handler: CheckRunHandler) -> None:
        """Test that strict=False is reported as False."""
        mock_pull_request = Mock()
        mock_pull_request.base.ref = "main"
        mock_branch_protection = Mock()
        mock_branch_protection.required_status_checks.strict = False

        with (
            patch("asyncio.to_thread", new=_inline_to_thread),
            patch.object(check_run_handler.repository, "get_branch", return_value=Mock()),
            patch.object(
                check_run_handler.repository.get_branch.return_value,  # type: ignore[attr-defined]
                "get_protection",
                return_value=mock_branch_protection,
            ),
        ):
            assert await check_run_handler.branch_protection_requires_up_to_date(mock_pull_request) is False

    @pytest.mark.asyncio
    async def test_branch_protection_requires_up_to_date_no_required_status_checks(
        self, check_run_handler: CheckRunHandler
    ) -> None:
        """Test that protection without required status checks cannot gate merging."""
        mock_pull_request = Mock()
        mock_pull_request.base.ref = "main"
        mock_branch_protection = Mock()
        mock_branch_protection.required_status_checks = None

        with (
            patch("asyncio.to_thread", new=_inline_to_thread),
            patch.object(check_run_handler.repository, "get_branch", return_value=Mock()),
            patch.object(
                check_run_handler.repository.get_branch.return_value,  # type: ignore[attr-defined]
                "get_protection",
                return_value=mock_branch_protection,
            ),
        ):
            assert await check_run_handler.branch_protection_requires_up_to_date(mock_pull_request) is False

    @pytest.mark.asyncio
    async def test_branch_protection_requires_up_to_date_unreadable_protection(
        self, check_run_handler: CheckRunHandler
    ) -> None:
        """Test that unreadable branch protection returns None instead of a guessed value."""
        mock_pull_request = Mock()
        mock_pull_request.base.ref = "main"
        mock_branch = Mock()
        mock_branch.get_protection.side_effect = GithubException(404, "Branch not protected", None)

        with (
            patch("asyncio.to_thread", new=_inline_to_thread),
            patch.object(check_run_handler.repository, "get_branch", return_value=mock_branch),
        ):
            assert await check_run_handler.branch_protection_requires_up_to_date(mock_pull_request) is None

    @pytest.mark.asyncio
    async def test_branch_protection_requires_up_to_date_permission_error_is_unknown(
        self, check_run_handler: CheckRunHandler
    ) -> None:
        """Test that a permissions error is reported as unknown, not as a missing setting."""
        mock_pull_request = Mock()
        mock_pull_request.base.ref = "main"
        mock_branch = Mock()
        mock_branch.get_protection.side_effect = GithubException(403, "Resource not accessible", None)

        with (
            patch("asyncio.to_thread", new=_inline_to_thread),
            patch.object(check_run_handler.repository, "get_branch", return_value=mock_branch),
        ):
            assert await check_run_handler.branch_protection_requires_up_to_date(mock_pull_request) is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("fail_on", ["required_status_checks", "strict"])
    async def test_branch_protection_requires_up_to_date_status_check_read_error_is_unknown(
        self, check_run_handler: CheckRunHandler, fail_on: str
    ) -> None:
        """Test that a failure while reading the setting itself is also reported as unknown.

        PyGithub reads protection attributes lazily, so the failure can surface after
        _fetch_branch_protection already succeeded. Guessing a value there would either fail a
        mergeable pull request or silently drop the behind check.
        """

        class _UnreadableChecks:
            @property
            def strict(self) -> bool:
                raise RuntimeError("strict unreadable")

        class _Protection:
            @property
            def required_status_checks(self) -> Any:
                if fail_on == "required_status_checks":
                    raise RuntimeError("required status checks unreadable")
                return _UnreadableChecks()

        mock_pull_request = Mock()
        mock_pull_request.base.ref = "main"
        mock_branch = Mock()
        mock_branch.get_protection.return_value = _Protection()

        with (
            patch("asyncio.to_thread", new=_inline_to_thread),
            patch.object(check_run_handler.repository, "get_branch", return_value=mock_branch),
        ):
            assert await check_run_handler.branch_protection_requires_up_to_date(mock_pull_request) is None

    @pytest.mark.asyncio
    async def test_failed_branch_protection_read_is_cached_for_the_up_to_date_gate(
        self, check_run_handler: CheckRunHandler
    ) -> None:
        """Test that an unreadable protection is remembered as unknown for the rest of the event.

        The post-merge pass reuses one handler for every open pull request, so a second pull request
        on the same base branch must not pay for the same failing read again. The contexts read still
        fails closed and never caches its failure, because an empty answer would let a pull request
        merge with GitHub-required checks never evaluated.
        """
        first_pull_request = Mock()
        first_pull_request.base.ref = "main"
        second_pull_request = Mock()
        second_pull_request.base.ref = "main"
        mock_branch = Mock()
        mock_branch.get_protection.side_effect = GithubException(404, "Branch not protected", None)

        with (
            patch("asyncio.to_thread", new=_inline_to_thread),
            patch.object(check_run_handler.repository, "private", False),
            patch.object(check_run_handler.repository, "get_branch", return_value=mock_branch) as mock_get_branch,
        ):
            assert await check_run_handler.branch_protection_requires_up_to_date(first_pull_request) is None
            assert check_run_handler._branch_protection_requires_up_to_date["main"] is None

            assert await check_run_handler.branch_protection_requires_up_to_date(second_pull_request) is None
            # The cached failure answered the second pull request without asking GitHub again
            mock_get_branch.assert_called_once_with("main")
            mock_branch.get_protection.assert_called_once()

            with pytest.raises(GithubException):
                await check_run_handler.get_branch_required_status_checks(second_pull_request)

        # The contexts read went back to GitHub instead of reusing the cached unknown
        assert mock_get_branch.call_count == 2
        # ... and nothing was cached for it: an empty list would mean "no required checks"
        assert "main" not in check_run_handler._branch_required_status_checks

    @pytest.mark.asyncio
    async def test_branch_protection_requires_up_to_date_private_repo_is_not_skipped(
        self, check_run_handler: CheckRunHandler
    ) -> None:
        """Test that private repositories still get the strict setting, unlike contexts."""
        mock_pull_request = Mock()
        mock_pull_request.base.ref = "main"
        mock_branch_protection = Mock()
        mock_branch_protection.required_status_checks.strict = True
        mock_branch = Mock()
        mock_branch.get_protection.return_value = mock_branch_protection

        with (
            patch("asyncio.to_thread", new=_inline_to_thread),
            patch.object(check_run_handler.repository, "private", True),
            patch.object(check_run_handler.repository, "get_branch", return_value=mock_branch),
        ):
            assert await check_run_handler.branch_protection_requires_up_to_date(mock_pull_request) is True

    @pytest.mark.asyncio
    async def test_branch_protection_is_fetched_once_per_handler(self, check_run_handler: CheckRunHandler) -> None:
        """Test that both the contexts and the strict setting share a single protection fetch."""
        mock_pull_request = Mock()
        mock_pull_request.base.ref = "main"
        mock_branch_protection = Mock()
        mock_branch_protection.required_status_checks.strict = True
        mock_branch_protection.required_status_checks.contexts = ["can-be-merged"]
        mock_branch = Mock()
        mock_branch.get_protection.return_value = mock_branch_protection

        with (
            patch("asyncio.to_thread", new=_inline_to_thread),
            patch.object(check_run_handler.repository, "private", False),
            patch.object(check_run_handler.repository, "get_branch", return_value=mock_branch),
        ):
            contexts = await check_run_handler.get_branch_required_status_checks(mock_pull_request)
            strict = await check_run_handler.branch_protection_requires_up_to_date(mock_pull_request)

        assert contexts == ["can-be-merged"]
        assert strict is True
        mock_branch.get_protection.assert_called_once()

    @pytest.mark.asyncio
    async def test_get_branch_required_status_checks_protection_read_error_fails_closed(
        self, check_run_handler: CheckRunHandler
    ) -> None:
        """Test that an unreadable branch protection raises instead of reporting no required checks.

        Returning an empty list here would let check_if_can_be_merged pass while GitHub-required
        checks were never evaluated, so the error must propagate to the failure handler.
        """
        mock_pull_request = Mock()
        mock_pull_request.base.ref = "main"
        mock_branch = Mock()
        mock_branch.get_protection.side_effect = GithubException(404, "Branch not protected", None)

        with (
            patch("asyncio.to_thread", new=_inline_to_thread),
            patch.object(check_run_handler.repository, "private", False),
            patch.object(check_run_handler.repository, "get_branch", return_value=mock_branch),
        ):
            with pytest.raises(GithubException):
                await check_run_handler.get_branch_required_status_checks(mock_pull_request)

        # The failure must not be cached as an empty answer for the rest of the event
        assert "main" not in check_run_handler._branch_required_status_checks

    @pytest.mark.asyncio
    async def test_get_branch_required_status_checks_no_required_status_checks(
        self, check_run_handler: CheckRunHandler
    ) -> None:
        """Test that protection without required status checks yields no contexts."""
        mock_pull_request = Mock()
        mock_pull_request.base.ref = "main"
        mock_branch_protection = Mock()
        mock_branch_protection.required_status_checks = None
        mock_branch = Mock()
        mock_branch.get_protection.return_value = mock_branch_protection

        with (
            patch("asyncio.to_thread", new=_inline_to_thread),
            patch.object(check_run_handler.repository, "private", False),
            patch.object(check_run_handler.repository, "get_branch", return_value=mock_branch),
        ):
            assert await check_run_handler.get_branch_required_status_checks(mock_pull_request) == []

    @pytest.mark.asyncio
    async def test_branch_protection_caches_are_keyed_by_base_ref(self, check_run_handler: CheckRunHandler) -> None:
        """Test that two base branches in one handler never share protection rules.

        The post-merge pass reuses one handler for every open pull request, so a cache keyed by
        anything other than the base ref would evaluate a PR against another branch's settings.
        """
        pr_main = Mock()
        pr_main.base.ref = "main"
        pr_release = Mock()
        pr_release.base.ref = "release"

        main_protection = Mock()
        main_protection.required_status_checks.strict = True
        main_protection.required_status_checks.contexts = ["main-check"]
        release_protection = Mock()
        release_protection.required_status_checks.strict = False
        release_protection.required_status_checks.contexts = ["release-check"]

        main_branch = Mock()
        main_branch.get_protection.return_value = main_protection
        release_branch = Mock()
        release_branch.get_protection.return_value = release_protection

        def _branch_for(ref: str) -> Mock:
            return main_branch if ref == "main" else release_branch

        with (
            patch("asyncio.to_thread", new=_inline_to_thread),
            patch.object(check_run_handler.repository, "private", False),
            patch.object(
                check_run_handler.repository,
                "get_branch",
                side_effect=_branch_for,
            ),
        ):
            assert await check_run_handler.get_branch_required_status_checks(pr_main) == ["main-check"]
            assert await check_run_handler.get_branch_required_status_checks(pr_release) == ["release-check"]
            assert await check_run_handler.branch_protection_requires_up_to_date(pr_main) is True
            assert await check_run_handler.branch_protection_requires_up_to_date(pr_release) is False

        # Each base ref read its own protection exactly once
        main_branch.get_protection.assert_called_once()
        release_branch.get_protection.assert_called_once()

    @pytest.mark.asyncio
    async def test_required_check_in_progress(self, check_run_handler: CheckRunHandler) -> None:
        """Test checking for required checks in progress."""
        mock_pull_request = Mock()
        mock_check_run = Mock()
        mock_check_run.name = "test-check"
        mock_check_run.status = IN_PROGRESS_STR

        with patch.object(check_run_handler, "all_required_status_checks", return_value=["test-check"]):
            msg, in_progress_checks = await check_run_handler.required_check_in_progress(
                mock_pull_request, [mock_check_run]
            )

            assert "test-check" in msg
            assert "test-check" in in_progress_checks

    @pytest.mark.asyncio
    async def test_required_check_in_progress_can_be_merged(self, check_run_handler: CheckRunHandler) -> None:
        """Test checking for required checks in progress excluding can-be-merged."""
        mock_pull_request = Mock()
        mock_check_run = Mock()
        mock_check_run.name = CAN_BE_MERGED_STR
        mock_check_run.status = IN_PROGRESS_STR

        with patch.object(check_run_handler, "all_required_status_checks", return_value=[CAN_BE_MERGED_STR]):
            msg, in_progress_checks = await check_run_handler.required_check_in_progress(
                mock_pull_request, [mock_check_run]
            )

            assert msg == ""
            assert in_progress_checks == []

    @pytest.mark.asyncio
    async def test_required_check_in_progress_ignores_foreign_server_owned_check(
        self, check_run_handler: CheckRunHandler
    ) -> None:
        """Foreign in-progress runs named like server-owned checks are ignored; server runs are reported."""
        mock_pull_request = Mock()

        foreign_tox = Mock(spec=CheckRun)
        foreign_tox.name = TOX_STR
        foreign_tox.status = IN_PROGRESS_STR
        foreign_tox.app = Mock(id=99999)

        server_verified = Mock(spec=CheckRun)
        server_verified.name = VERIFIED_LABEL_STR
        server_verified.status = IN_PROGRESS_STR
        server_verified.app = Mock(id=12345)

        with patch.object(check_run_handler, "all_required_status_checks", return_value=[TOX_STR, VERIFIED_LABEL_STR]):
            msg, in_progress_checks = await check_run_handler.required_check_in_progress(
                mock_pull_request, [foreign_tox]
            )
            assert msg == ""
            assert in_progress_checks == []

            msg_server, in_progress_server = await check_run_handler.required_check_in_progress(
                mock_pull_request, [foreign_tox, server_verified]
            )
            assert VERIFIED_LABEL_STR in msg_server
            assert in_progress_server == [VERIFIED_LABEL_STR]

    @pytest.mark.asyncio
    async def test_required_check_failed_or_no_status_missing_required_check(
        self, check_run_handler: CheckRunHandler
    ) -> None:
        """Test that missing required checks are detected and appear in error message."""
        mock_pull_request = Mock()

        # Setup: "tox" is required but completely missing from check runs
        required_checks = [TOX_STR, VERIFIED_LABEL_STR]

        # Only verified check exists, tox is missing
        mock_verified_check = Mock()
        mock_verified_check.name = VERIFIED_LABEL_STR
        mock_verified_check.conclusion = SUCCESS_STR
        mock_verified_check.app = Mock(id=12345)

        with patch.object(check_run_handler, "all_required_status_checks", return_value=required_checks):
            result = await check_run_handler.required_check_failed_or_no_status(
                mock_pull_request, [mock_verified_check], [], []
            )

            assert TOX_STR in result
            assert "not started" in result
            # verified check is successful, should not appear in error
            assert VERIFIED_LABEL_STR not in result

    @pytest.mark.asyncio
    async def test_required_check_failed_or_no_status_queued_required_check(
        self, check_run_handler: CheckRunHandler
    ) -> None:
        """Test that queued required checks (status=queued, conclusion=None) appear in error message."""
        mock_pull_request = Mock()

        # Setup: "tox" is required and queued (conclusion=None)
        required_checks = [TOX_STR, VERIFIED_LABEL_STR]

        mock_tox_check = Mock()
        mock_tox_check.name = TOX_STR
        mock_tox_check.status = QUEUED_STR
        mock_tox_check.conclusion = None
        mock_tox_check.app = Mock(id=12345)

        mock_verified_check = Mock()
        mock_verified_check.name = VERIFIED_LABEL_STR
        mock_verified_check.conclusion = SUCCESS_STR
        mock_verified_check.app = Mock(id=12345)

        with patch.object(check_run_handler, "all_required_status_checks", return_value=required_checks):
            result = await check_run_handler.required_check_failed_or_no_status(
                mock_pull_request, [mock_tox_check, mock_verified_check], [], []
            )

            assert TOX_STR in result
            assert "not started" in result
            # verified check is successful, should not appear in error
            assert VERIFIED_LABEL_STR not in result

    @pytest.mark.parametrize(
        ("conclusion", "blocks"),
        [
            ("neutral", False),
            ("skipped", False),
            (FAILURE_STR, True),
            ("cancelled", True),
            ("timed_out", True),
            ("action_required", True),
        ],
    )
    @pytest.mark.asyncio
    async def test_required_check_failed_or_no_status_conclusion_blocking(
        self, check_run_handler: CheckRunHandler, conclusion: str, blocks: bool
    ) -> None:
        """Only GitHub's blocking conclusions fail a required check: neutral and skipped pass (#1300)."""
        mock_pull_request = Mock()
        mock_tox_check = Mock()
        mock_tox_check.name = TOX_STR
        mock_tox_check.conclusion = conclusion
        mock_tox_check.app = Mock(id=12345)

        with patch.object(check_run_handler, "all_required_status_checks", return_value=[TOX_STR]):
            result = await check_run_handler.required_check_failed_or_no_status(
                mock_pull_request, [mock_tox_check], [], []
            )

        if blocks:
            assert result == f"Some check runs failed: {TOX_STR}\n"
        else:
            assert result == ""

    @pytest.mark.asyncio
    async def test_required_check_failed_or_no_status_no_conclusion_and_message_shape(
        self, check_run_handler: CheckRunHandler
    ) -> None:
        """A required run with no conclusion is reported as not started, next to a blocking failure."""
        mock_pull_request = Mock()
        failed_check = Mock()
        failed_check.name = TOX_STR
        failed_check.conclusion = FAILURE_STR
        failed_check.app = Mock(id=12345)
        never_started_check = Mock()
        never_started_check.name = VERIFIED_LABEL_STR
        never_started_check.conclusion = None
        never_started_check.app = Mock(id=12345)

        with patch.object(check_run_handler, "all_required_status_checks", return_value=[TOX_STR, VERIFIED_LABEL_STR]):
            result = await check_run_handler.required_check_failed_or_no_status(
                mock_pull_request, [failed_check, never_started_check], [], []
            )

        expected_msg = f"Some check runs failed: {TOX_STR}\nSome check runs not started: {VERIFIED_LABEL_STR}\n"
        assert result == expected_msg

    @pytest.mark.asyncio
    async def test_required_check_failed_or_no_status_failed_required_check(
        self, check_run_handler: CheckRunHandler
    ) -> None:
        """Test that failed required checks (conclusion=failure) appear in error message."""
        mock_pull_request = Mock()

        # Setup: "tox" is required and failed
        required_checks = [TOX_STR, VERIFIED_LABEL_STR]

        mock_tox_check = Mock()
        mock_tox_check.name = TOX_STR
        mock_tox_check.conclusion = FAILURE_STR
        mock_tox_check.app = Mock(id=12345)

        mock_verified_check = Mock()
        mock_verified_check.name = VERIFIED_LABEL_STR
        mock_verified_check.conclusion = SUCCESS_STR
        mock_verified_check.app = Mock(id=12345)

        with patch.object(check_run_handler, "all_required_status_checks", return_value=required_checks):
            result = await check_run_handler.required_check_failed_or_no_status(
                mock_pull_request, [mock_tox_check, mock_verified_check], [], []
            )

            assert TOX_STR in result
            assert "failed" in result
            # verified check is successful, should not appear in error
            assert VERIFIED_LABEL_STR not in result

    @pytest.mark.asyncio
    async def test_required_check_failed_or_no_status_all_successful(self, check_run_handler: CheckRunHandler) -> None:
        """Test that all successful required checks return empty string (no error)."""
        mock_pull_request = Mock()

        # Setup: All required checks are successful
        required_checks = [TOX_STR, VERIFIED_LABEL_STR, BUILD_CONTAINER_STR]

        mock_tox_check = Mock()
        mock_tox_check.name = TOX_STR
        mock_tox_check.conclusion = SUCCESS_STR
        mock_tox_check.app = Mock(id=12345)

        mock_verified_check = Mock()
        mock_verified_check.name = VERIFIED_LABEL_STR
        mock_verified_check.conclusion = SUCCESS_STR
        mock_verified_check.app = Mock(id=12345)

        mock_container_check = Mock()
        mock_container_check.name = BUILD_CONTAINER_STR
        mock_container_check.conclusion = SUCCESS_STR
        mock_container_check.app = Mock(id=12345)

        with patch.object(check_run_handler, "all_required_status_checks", return_value=required_checks):
            result = await check_run_handler.required_check_failed_or_no_status(
                mock_pull_request, [mock_tox_check, mock_verified_check, mock_container_check], [], []
            )

            # No errors expected - all checks successful
            assert result == ""

    @pytest.mark.asyncio
    async def test_required_check_failed_or_no_status_missing_non_required_check(
        self, check_run_handler: CheckRunHandler
    ) -> None:
        """Test that missing non-required checks do NOT cause an error."""
        mock_pull_request = Mock()

        # Setup: Only TOX_STR is required, other checks are not
        required_checks = [TOX_STR]

        mock_tox_check = Mock()
        mock_tox_check.name = TOX_STR
        mock_tox_check.conclusion = SUCCESS_STR
        mock_tox_check.app = Mock(id=12345)

        # BUILD_CONTAINER_STR exists but is not required
        mock_container_check = Mock()
        mock_container_check.name = BUILD_CONTAINER_STR
        mock_container_check.conclusion = SUCCESS_STR
        mock_container_check.app = Mock(id=12345)

        # VERIFIED_LABEL_STR is missing but not required

        with patch.object(check_run_handler, "all_required_status_checks", return_value=required_checks):
            result = await check_run_handler.required_check_failed_or_no_status(
                mock_pull_request, [mock_tox_check, mock_container_check], [], []
            )

            # No errors expected - only required check (tox) is successful
            assert result == ""
            # Missing non-required check should not appear in error
            assert VERIFIED_LABEL_STR not in result

    @pytest.mark.asyncio
    async def test_required_check_failed_or_no_status_multiple_missing_checks(
        self, check_run_handler: CheckRunHandler
    ) -> None:
        """Test that multiple missing required checks all appear in error message."""
        mock_pull_request = Mock()

        # Setup: Multiple required checks, some missing
        required_checks = [TOX_STR, VERIFIED_LABEL_STR, BUILD_CONTAINER_STR, PYTHON_MODULE_INSTALL_STR]

        # Only verified check exists
        mock_verified_check = Mock()
        mock_verified_check.name = VERIFIED_LABEL_STR
        mock_verified_check.conclusion = SUCCESS_STR
        mock_verified_check.app = Mock(id=12345)

        with patch.object(check_run_handler, "all_required_status_checks", return_value=required_checks):
            result = await check_run_handler.required_check_failed_or_no_status(
                mock_pull_request, [mock_verified_check], [], []
            )

            # All missing checks should appear in error
            assert TOX_STR in result
            assert BUILD_CONTAINER_STR in result
            assert PYTHON_MODULE_INSTALL_STR in result
            assert "not started" in result
            # Successful check should not appear
            assert VERIFIED_LABEL_STR not in result

    @pytest.mark.asyncio
    async def test_required_check_failed_or_no_status_mixed_states(self, check_run_handler: CheckRunHandler) -> None:
        """Test mixed check states: missing, queued, failed, and successful."""
        mock_pull_request = Mock()

        # Setup: Multiple required checks in different states
        required_checks = [TOX_STR, VERIFIED_LABEL_STR, BUILD_CONTAINER_STR, PYTHON_MODULE_INSTALL_STR]

        mock_tox_check = Mock()
        mock_tox_check.name = TOX_STR
        mock_tox_check.conclusion = FAILURE_STR  # Failed
        mock_tox_check.app = Mock(id=12345)

        mock_verified_check = Mock()
        mock_verified_check.name = VERIFIED_LABEL_STR
        mock_verified_check.conclusion = None  # Queued/In progress
        mock_verified_check.status = QUEUED_STR
        mock_verified_check.app = Mock(id=12345)

        mock_container_check = Mock()
        mock_container_check.name = BUILD_CONTAINER_STR
        mock_container_check.conclusion = SUCCESS_STR  # Successful
        mock_container_check.app = Mock(id=12345)

        # PYTHON_MODULE_INSTALL_STR is missing entirely

        with patch.object(check_run_handler, "all_required_status_checks", return_value=required_checks):
            result = await check_run_handler.required_check_failed_or_no_status(
                mock_pull_request, [mock_tox_check, mock_verified_check, mock_container_check], [], []
            )

            # Failed check should appear
            assert TOX_STR in result
            assert "failed" in result

            # Queued check should appear as not started
            assert VERIFIED_LABEL_STR in result
            assert "not started" in result

            # Missing check should appear as not started
            assert PYTHON_MODULE_INSTALL_STR in result

            # Successful check should not appear
            # BUILD_CONTAINER_STR should not be in the error portion
            assert result.count(BUILD_CONTAINER_STR) == 0

    @pytest.mark.asyncio
    async def test_required_check_failed_or_no_status_in_progress_blocks(
        self, check_run_handler: CheckRunHandler
    ) -> None:
        """A required check still in progress blocks, and is reported as not started, not as failed."""
        mock_pull_request = Mock()

        # Setup: Failed check that is also in progress (being rerun)
        required_checks = [TOX_STR, VERIFIED_LABEL_STR]

        mock_tox_check = Mock()
        mock_tox_check.name = TOX_STR
        mock_tox_check.conclusion = FAILURE_STR  # Failed but in progress
        mock_tox_check.app = Mock(id=12345)

        mock_verified_check = Mock()
        mock_verified_check.name = VERIFIED_LABEL_STR
        mock_verified_check.conclusion = SUCCESS_STR
        mock_verified_check.app = Mock(id=12345)

        # TOX_STR is in the in_progress list (being rerun)
        check_runs_in_progress = [TOX_STR]

        with patch.object(check_run_handler, "all_required_status_checks", return_value=required_checks):
            result = await check_run_handler.required_check_failed_or_no_status(
                mock_pull_request, [mock_tox_check, mock_verified_check], [], check_runs_in_progress
            )

            # The rerun blocks the merge: a merge must never slip through under a running check
            assert "not started" in result
            assert TOX_STR in result
            # ...but it is not reported as a failure while the new result is pending
            assert result.count(TOX_STR) == 1
            assert VERIFIED_LABEL_STR not in result

    @pytest.mark.asyncio
    async def test_required_check_failed_or_no_status_can_be_merged_ignored(
        self, check_run_handler: CheckRunHandler
    ) -> None:
        """Test that can-be-merged check is ignored even if it fails."""
        mock_pull_request = Mock()

        # Setup: can-be-merged is in required checks but should be ignored
        required_checks = [TOX_STR, CAN_BE_MERGED_STR]

        mock_tox_check = Mock()
        mock_tox_check.name = TOX_STR
        mock_tox_check.conclusion = SUCCESS_STR
        mock_tox_check.app = Mock(id=12345)

        mock_merge_check = Mock()
        mock_merge_check.name = CAN_BE_MERGED_STR
        mock_merge_check.conclusion = FAILURE_STR  # Failed, but should be ignored
        mock_merge_check.app = Mock(id=12345)

        with patch.object(check_run_handler, "all_required_status_checks", return_value=required_checks):
            result = await check_run_handler.required_check_failed_or_no_status(
                mock_pull_request, [mock_tox_check, mock_merge_check], [], []
            )

            # No errors expected - can-be-merged is ignored
            assert result == ""
            assert CAN_BE_MERGED_STR not in result

    @pytest.mark.asyncio
    async def test_required_check_failed_or_no_status_with_commit_statuses(
        self, check_run_handler: CheckRunHandler, mock_pull_request: Mock
    ) -> None:
        """Test that commit statuses (legacy API) are validated alongside check runs.

        Simulates PR #928 where pre-commit.ci uses GitHub Statuses API (not Check Runs API).
        This test verifies:
        1. External services like pre-commit.ci use Statuses API, not Check Runs API
        2. Both Check Runs and Statuses are validated together
        3. Status state mapping (success/pending/failure/error) to check outcomes
        4. Non-required statuses are ignored
        5. Queued check runs are still reported correctly
        6. Combined check runs + statuses validation works
        """
        # Mock required checks including a status-based check
        required_checks = [TOX_STR, VERIFIED_LABEL_STR, "pre-commit.ci - pr", BUILD_CONTAINER_STR]

        # Create mock check runs (webhook server checks)
        mock_check_run_tox = Mock(spec=CheckRun)
        mock_check_run_tox.name = TOX_STR
        mock_check_run_tox.conclusion = SUCCESS_STR
        mock_check_run_tox.app = Mock(id=12345)

        mock_check_run_verified = Mock(spec=CheckRun)
        mock_check_run_verified.name = VERIFIED_LABEL_STR
        mock_check_run_verified.conclusion = None  # Queued
        mock_check_run_verified.app = Mock(id=12345)

        mock_check_run_container = Mock(spec=CheckRun)
        mock_check_run_container.name = BUILD_CONTAINER_STR
        mock_check_run_container.conclusion = SUCCESS_STR
        mock_check_run_container.app = Mock(id=12345)

        check_runs = [mock_check_run_tox, mock_check_run_verified, mock_check_run_container]

        # Create mock commit statuses (external service checks)
        mock_status_precommit = Mock(spec=CommitStatus)
        mock_status_precommit.context = "pre-commit.ci - pr"
        mock_status_precommit.state = "success"
        mock_status_precommit.id = 1

        mock_status_coderabbit = Mock(spec=CommitStatus)
        mock_status_coderabbit.context = "CodeRabbit"
        mock_status_coderabbit.state = "success"
        mock_status_coderabbit.id = 2

        statuses = [mock_status_precommit, mock_status_coderabbit]

        with patch.object(check_run_handler, "all_required_status_checks", new=AsyncMock(return_value=required_checks)):
            result = await check_run_handler.required_check_failed_or_no_status(
                pull_request=mock_pull_request,
                last_commit_check_runs=check_runs,
                last_commit_statuses=statuses,
                check_runs_in_progress=[],
            )

        # Verify: Should only report 'verified' as not started, NOT 'pre-commit.ci - pr'
        assert VERIFIED_LABEL_STR in result
        assert "pre-commit.ci - pr" not in result
        assert "Some check runs not started" in result
        assert VERIFIED_LABEL_STR in result
        assert "CodeRabbit" not in result  # Not required, should be ignored

    @pytest.mark.asyncio
    async def test_required_check_failed_or_no_status_rejects_spoofed_server_check_and_status(
        self, check_run_handler: CheckRunHandler, mock_pull_request: Mock
    ) -> None:
        """Security: foreign check runs and commit statuses must not satisfy or override required checks."""
        required_checks = [TOX_STR, VERIFIED_LABEL_STR, "external-ci"]

        # Foreign app green check run impersonating server-owned `tox`
        foreign_tox = Mock(spec=CheckRun)
        foreign_tox.name = TOX_STR
        foreign_tox.conclusion = SUCCESS_STR
        foreign_tox.app = Mock(id=99999)

        # Server-owned `verified` failed, accompanied by a spoofed green commit status
        failed_verified = Mock(spec=CheckRun)
        failed_verified.name = VERIFIED_LABEL_STR
        failed_verified.conclusion = FAILURE_STR
        failed_verified.app = Mock(id=12345)

        # External check run failed, accompanied by a green commit status of the same name
        failed_external = Mock(spec=CheckRun)
        failed_external.name = "external-ci"
        failed_external.conclusion = FAILURE_STR
        failed_external.app = Mock(id=88888)

        spoofed_verified_status = Mock(spec=CommitStatus)
        spoofed_verified_status.context = VERIFIED_LABEL_STR
        spoofed_verified_status.state = "success"
        spoofed_verified_status.id = 10

        spoofed_tox_status = Mock(spec=CommitStatus)
        spoofed_tox_status.context = TOX_STR
        spoofed_tox_status.state = "success"
        spoofed_tox_status.id = 11

        conflicting_external_status = Mock(spec=CommitStatus)
        conflicting_external_status.context = "external-ci"
        conflicting_external_status.state = "success"
        conflicting_external_status.id = 12

        with patch.object(check_run_handler, "all_required_status_checks", new=AsyncMock(return_value=required_checks)):
            result = await check_run_handler.required_check_failed_or_no_status(
                pull_request=mock_pull_request,
                last_commit_check_runs=[foreign_tox, failed_verified, failed_external],
                last_commit_statuses=[spoofed_verified_status, spoofed_tox_status, conflicting_external_status],
                check_runs_in_progress=[],
            )

        assert f"Some check runs not started: {TOX_STR}" in result
        assert VERIFIED_LABEL_STR in result
        assert "external-ci" in result
        assert "Some check runs failed:" in result

    @pytest.mark.asyncio
    async def test_set_check_success_returns_false_on_fallback_failure(
        self, check_run_handler: CheckRunHandler
    ) -> None:
        """set_check_success returns False when initial write fails and falls back to publishing failure."""
        check_run_handler.github_webhook.repository_by_github_app.create_check_run = Mock(
            side_effect=[RuntimeError("rejected"), None]
        )

        with patch("asyncio.to_thread", new=_inline_to_thread):
            result = await check_run_handler.set_check_success(name=CAN_BE_MERGED_STR)

        assert result is False
        assert check_run_handler.github_webhook.repository_by_github_app.create_check_run.call_count == 2
        fallback_kwargs = check_run_handler.github_webhook.repository_by_github_app.create_check_run.call_args_list[
            1
        ].kwargs
        assert fallback_kwargs["conclusion"] == FAILURE_STR

    @pytest.mark.asyncio
    async def test_set_check_success_passes_external_id_when_provided(self, check_run_handler: CheckRunHandler) -> None:
        """set_check_success forwards external_id to create_check_run when explicitly set."""
        check_run_handler.github_webhook.repository_by_github_app.create_check_run = Mock(return_value=None)

        with patch("asyncio.to_thread", new=_inline_to_thread):
            result = await check_run_handler.set_check_success(
                name=CAN_BE_MERGED_STR, external_id=MANUAL_MERGE_CHECK_RUN_EXTERNAL_ID
            )

        assert result is True
        kwargs = check_run_handler.github_webhook.repository_by_github_app.create_check_run.call_args.kwargs
        assert kwargs["external_id"] == MANUAL_MERGE_CHECK_RUN_EXTERNAL_ID
        assert kwargs["conclusion"] == SUCCESS_STR

    @pytest.mark.asyncio
    async def test_process_pull_request_check_run_webhook_data_skips_automerge_for_manual_merge_check_run(
        self, check_run_handler: CheckRunHandler, mock_pull_request: Mock
    ) -> None:
        """Auto-merge skips can-be-merged check runs tagged with MANUAL_MERGE_CHECK_RUN_EXTERNAL_ID."""
        self._configure_automerge(check_run_handler, mock_pull_request)
        check_run_handler.hook_data["check_run"]["external_id"] = MANUAL_MERGE_CHECK_RUN_EXTERNAL_ID

        with patch("asyncio.to_thread", side_effect=_inline_to_thread):
            result = await check_run_handler.process_pull_request_check_run_webhook_data(pull_request=mock_pull_request)

        assert result is False
        mock_pull_request.merge.assert_not_called()
        mock_pull_request.update.assert_not_called()

    @pytest.mark.asyncio
    async def test_process_pull_request_check_run_webhook_data_automerge_waits_for_manual_merge_lock(
        self, check_run_handler: CheckRunHandler, mock_pull_request: Mock
    ) -> None:
        """Auto-merge waits for an active manual /merge lock and sees pull_request.merged=True after release."""
        self._configure_automerge(check_run_handler, mock_pull_request)
        manual_fd, waited = await check_run_handler.acquire_manual_merge_lock(pr_number=42)
        assert manual_fd is not None
        assert waited is False

        orig_sleep = asyncio.sleep
        wait_observed = asyncio.Event()
        manual_released = False

        async def _fast_sleep(_delay: float) -> None:
            wait_observed.set()
            await orig_sleep(0)

        async def _release_after_wait() -> None:
            nonlocal manual_released
            await wait_observed.wait()
            mock_pull_request.merged = True
            check_run_handler.release_manual_merge_lock(manual_fd)
            manual_released = True

        release_task = asyncio.create_task(_release_after_wait())
        try:
            with (
                patch("asyncio.to_thread", side_effect=_inline_to_thread),
                patch("webhook_server.libs.handlers.check_run_handler.asyncio.sleep", side_effect=_fast_sleep),
            ):
                result = await check_run_handler.process_pull_request_check_run_webhook_data(
                    pull_request=mock_pull_request
                )
        finally:
            if not release_task.done():
                release_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await release_task
            else:
                await release_task
            if not manual_released:
                check_run_handler.release_manual_merge_lock(manual_fd)

        assert result is False
        assert wait_observed.is_set()
        mock_pull_request.merge.assert_not_called()

    @pytest.mark.asyncio
    async def test_process_pull_request_check_run_webhook_data_automerge_skips_when_check_failed_during_lock_wait(
        self, check_run_handler: CheckRunHandler, mock_pull_request: Mock
    ) -> None:
        """Auto-merge revalidates latest server can-be-merged conclusion after waiting on manual lock."""
        self._configure_automerge(check_run_handler, mock_pull_request)
        check_run_handler.hook_data["check_run"]["head_sha"] = "head-sha-1"
        mock_pull_request.head.sha = "head-sha-1"
        mock_pull_request.merged = False

        failed_run = Mock(spec=CheckRun)
        failed_run.name = CAN_BE_MERGED_STR
        failed_run.conclusion = FAILURE_STR
        failed_run.id = 999
        failed_run.app = Mock(id=12345)
        check_run_handler.github_webhook.last_commit.get_check_runs.return_value = [failed_run]

        with (
            patch("asyncio.to_thread", side_effect=_inline_to_thread),
            patch.object(
                check_run_handler,
                "acquire_manual_merge_lock",
                new=AsyncMock(return_value=(789, True)),
            ),
            patch.object(check_run_handler, "release_manual_merge_lock") as mock_release,
        ):
            result = await check_run_handler.process_pull_request_check_run_webhook_data(pull_request=mock_pull_request)

        assert result is False
        mock_release.assert_called_once_with(789)
        mock_pull_request.merge.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("reason", ["head_moved", "automerge_removed"])
    async def test_process_pull_request_check_run_webhook_data_automerge_skips_on_stale_state_after_wait(
        self, check_run_handler: CheckRunHandler, mock_pull_request: Mock, reason: str
    ) -> None:
        """Auto-merge skips if head SHA moved or automerge label was removed during manual lock wait."""
        self._configure_automerge(check_run_handler, mock_pull_request)
        check_run_handler.hook_data["check_run"]["head_sha"] = "head-sha-1"
        mock_pull_request.head.sha = "head-sha-2" if reason == "head_moved" else "head-sha-1"
        mock_pull_request.merged = False
        if reason == "automerge_removed":
            check_run_handler.labels_handler.label_exists_in_pull_request = AsyncMock(side_effect=[True, False])

        with (
            patch("asyncio.to_thread", side_effect=_inline_to_thread),
            patch.object(
                check_run_handler,
                "acquire_manual_merge_lock",
                new=AsyncMock(return_value=(790, True)),
            ),
            patch.object(check_run_handler, "release_manual_merge_lock") as mock_release,
        ):
            result = await check_run_handler.process_pull_request_check_run_webhook_data(pull_request=mock_pull_request)

        assert result is False
        mock_release.assert_called_once_with(790)
        mock_pull_request.merge.assert_not_called()

    @pytest.mark.asyncio
    async def test_process_pull_request_check_run_webhook_data_automerge_pins_event_head_sha(
        self, check_run_handler: CheckRunHandler, mock_pull_request: Mock
    ) -> None:
        """Auto-merge passes sha=head_sha from the check_run payload so a concurrent push cannot slip in."""
        self._configure_automerge(check_run_handler, mock_pull_request)
        check_run_handler.hook_data["check_run"]["head_sha"] = "verified-head-sha"
        mock_pull_request.merged = False
        mock_pull_request.merge.return_value = Mock(merged=True)

        with patch("asyncio.to_thread", side_effect=_inline_to_thread):
            result = await check_run_handler.process_pull_request_check_run_webhook_data(pull_request=mock_pull_request)

        assert result is False
        mock_pull_request.merge.assert_called_once_with(merge_method="squash", sha="verified-head-sha")

    @pytest.mark.asyncio
    async def test_process_pull_request_check_run_webhook_data_automerge_newer_commit_not_dropped_during_manual_wait(
        self, check_run_handler: CheckRunHandler, mock_pull_request: Mock
    ) -> None:
        """An older auto-merge waiting on the manual lock does not hold the auto-merge lock and drop a newer commit."""
        self._configure_automerge(check_run_handler, mock_pull_request)
        check_run_handler.hook_data["check_run"]["head_sha"] = "old-sha"

        newer_webhook = Mock()
        newer_webhook.config = check_run_handler.github_webhook.config
        newer_webhook.logger = Mock()
        newer_webhook.log_prefix = "[TEST-NEW]"
        newer_webhook.repository = check_run_handler.github_webhook.repository
        newer_webhook.repository_full_name = check_run_handler.github_webhook.repository_full_name
        newer_webhook.github_app_id = "12345"
        newer_webhook.ctx = None
        newer_run = Mock(spec=CheckRun)
        newer_run.name = CAN_BE_MERGED_STR
        newer_run.conclusion = SUCCESS_STR
        newer_run.id = 200
        newer_run.app = Mock(id=12345)
        newer_webhook.last_commit = Mock(sha="new-sha", get_check_runs=Mock(return_value=[newer_run]))
        newer_webhook.hook_data = {
            "action": "completed",
            "check_run": {
                "name": CAN_BE_MERGED_STR,
                "status": "completed",
                "conclusion": SUCCESS_STR,
                "head_sha": "new-sha",
            },
        }
        newer_handler = CheckRunHandler(newer_webhook)
        newer_handler.labels_handler = check_run_handler.labels_handler

        mock_pull_request.head.sha = "new-sha"
        mock_pull_request.merged = False
        mock_pull_request.merge.return_value = Mock(merged=True)

        manual_fd, _ = await check_run_handler.acquire_manual_merge_lock(pr_number=42)
        assert manual_fd is not None
        orig_sleep = asyncio.sleep
        both_waiting = asyncio.Event()
        waiters = 0
        manual_released = False

        async def _fast_sleep(_delay: float) -> None:
            nonlocal waiters
            waiters += 1
            if waiters >= 2:
                both_waiting.set()
            await orig_sleep(0)

        async def _release_when_both_waiting() -> None:
            nonlocal manual_released
            await both_waiting.wait()
            check_run_handler.release_manual_merge_lock(manual_fd)
            manual_released = True

        release_task = asyncio.create_task(_release_when_both_waiting())
        try:
            with (
                patch("asyncio.to_thread", side_effect=_inline_to_thread),
                patch("webhook_server.libs.handlers.check_run_handler.asyncio.sleep", side_effect=_fast_sleep),
            ):
                await asyncio.gather(
                    check_run_handler.process_pull_request_check_run_webhook_data(pull_request=mock_pull_request),
                    newer_handler.process_pull_request_check_run_webhook_data(pull_request=mock_pull_request),
                )
        finally:
            if not release_task.done():
                release_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await release_task
            else:
                await release_task
            if not manual_released:
                check_run_handler.release_manual_merge_lock(manual_fd)

        mock_pull_request.merge.assert_called_once_with(merge_method="squash", sha="new-sha")

    @pytest.mark.asyncio
    async def test_process_pull_request_check_run_webhook_data_automerge_holds_locks_on_cancel_until_thread_exits(
        self, check_run_handler: CheckRunHandler, mock_pull_request: Mock
    ) -> None:
        """Cancellation during auto-merge holds both locks while pull_request.merge runs, then releases both."""
        self._configure_automerge(check_run_handler, mock_pull_request)
        mock_pull_request.merged = False
        merge_started = threading.Event()
        allow_merge_finish = threading.Event()
        locks_released = threading.Event()

        def _blocking_merge(**_kwargs: Any) -> Mock:
            merge_started.set()
            allow_merge_finish.wait(timeout=2.0)
            return Mock(merged=True)

        mock_pull_request.merge.side_effect = _blocking_merge
        orig_release_manual = check_run_handler.release_manual_merge_lock

        def _track_release_manual(lock_fd: int) -> None:
            orig_release_manual(lock_fd)
            locks_released.set()

        try:
            with patch.object(
                check_run_handler,
                "release_manual_merge_lock",
                side_effect=_track_release_manual,
            ):
                task = asyncio.create_task(
                    check_run_handler.process_pull_request_check_run_webhook_data(pull_request=mock_pull_request)
                )
                assert await asyncio.to_thread(merge_started.wait, 2.0)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

                # Both locks MUST still be held while the executor thread is running pull_request.merge()
                auto_lock_path = check_run_handler._get_automerge_lock_path(pr_number=42)
                assert CheckRunHandler._acquire_automerge_lock(auto_lock_path) is None
                contender_manual, _ = await check_run_handler.acquire_manual_merge_lock(pr_number=42, timeout=0.0)
                assert contender_manual is None
                assert not locks_released.is_set()

                # Once the executor thread returns, BOTH locks must be released immediately
                allow_merge_finish.set()
                assert await asyncio.to_thread(locks_released.wait, 2.0)
                after_auto = CheckRunHandler._acquire_automerge_lock(auto_lock_path)
                assert after_auto is not None
                CheckRunHandler._release_automerge_lock(after_auto)
                after_manual, _ = await check_run_handler.acquire_manual_merge_lock(pr_number=42, timeout=0.0)
                assert after_manual is not None
                orig_release_manual(after_manual)
        finally:
            allow_merge_finish.set()


class TestCheckRunRepositoryCloning:
    """Test suite for check_run repository cloning optimization.

    Tests verify the optimization that moves repository cloning into the check_run
    event handler with early exits for:
    - action != "completed" (webhook_server/libs/github_api.py lines 536-547)
    - can-be-merged with non-success conclusion (lines 549-563)
    - Clone only happens at line 570 when processing is actually needed
    """

    @pytest.fixture
    def mock_logger(self) -> Mock:
        """Create a mock logger."""
        logger = Mock()
        logger.name = "GithubWebhook"
        return logger

    @pytest.fixture
    def mock_pull_request(self) -> Mock:
        """Create a mock PullRequest instance."""
        mock_pr = Mock()
        mock_pr.number = 123
        mock_pr.base.ref = "main"
        mock_pr.draft = False  # Not a draft PR
        mock_pr.user = Mock()
        mock_pr.user.login = "test-user"
        return mock_pr

    @pytest.mark.asyncio
    @patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix")
    @patch("webhook_server.libs.github_api.get_repository_github_app_api")
    @patch("webhook_server.libs.github_api.get_github_repo_api")
    @patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit")
    @patch("webhook_server.libs.github_api.Config")
    async def test_check_run_action_not_completed_skips_clone(
        self,
        mock_config: Mock,
        mock_get_api: Mock,
        mock_get_repo: Mock,
        mock_get_app_api: Mock,
        mock_color: Mock,
        mock_logger: Mock,
        mock_pull_request: Mock,
    ) -> None:
        """Test that action != 'completed' skips repository cloning.

        When check_run action is 'queued', 'in_progress', or 'created',
        _clone_repository should NOT be called and webhook processing
        should complete successfully with skipped status.
        """
        # Setup mocks for GithubWebhook initialization
        mock_config.return_value.repository = True
        mock_config.return_value.repository_data = {"test": "data"}
        mock_config.return_value.repository_local_data.return_value = {}
        mock_get_api.return_value = (Mock(), "test-token", TokenProbe(login="test-user", remaining=5000, limit=5000))
        mock_get_repo.return_value = Mock()
        mock_get_app_api.return_value = Mock()
        mock_color.return_value = "test-repo"

        # Test various non-completed actions
        for action in ["queued", "in_progress", "created", "requested"]:
            # Setup webhook data for non-completed action
            hook_data = {
                "action": action,
                "check_run": {"name": "test-check", "status": action, "conclusion": None},
                "repository": {"name": "test-repo", "full_name": "my-org/test-repo"},
            }

            # Create Headers with check_run event
            headers = Headers({"X-GitHub-Event": "check_run", "X-GitHub-Delivery": "test-delivery-id"})

            # Create GithubWebhook instance
            github_webhook = GithubWebhook(hook_data=hook_data, headers=headers, logger=mock_logger)

            # Mock _clone_repository to track if it was called
            with patch.object(github_webhook, "_clone_repository", new=AsyncMock()) as mock_clone:
                # Mock _get_token_metrics to avoid API calls
                with patch.object(github_webhook, "_get_token_metrics", new=AsyncMock(return_value="mock-metrics")):
                    # Mock _get_last_commit to provide commit data (needed before check_run early exit)
                    mock_commit = Mock()
                    mock_commit.sha = "abc123"
                    mock_commit.committer = Mock()
                    mock_commit.committer.login = "test-committer"
                    with patch.object(github_webhook, "_get_last_commit", new=AsyncMock(return_value=mock_commit)):
                        # Mock get_pull_request to return mock PR
                        with patch.object(
                            github_webhook, "get_pull_request", new=AsyncMock(return_value=mock_pull_request)
                        ):
                            # Process the webhook
                            result = await github_webhook.process()

                            # Verify: _clone_repository was NOT called
                            mock_clone.assert_not_called()

                            # Verify: Result is None (skipped processing)
                            assert result is None

    @pytest.mark.asyncio
    @patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix")
    @patch("webhook_server.libs.github_api.get_repository_github_app_api")
    @patch("webhook_server.libs.github_api.get_github_repo_api")
    @patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit")
    @patch("webhook_server.libs.github_api.Config")
    async def test_can_be_merged_non_success_skips_clone(
        self,
        mock_config: Mock,
        mock_get_api: Mock,
        mock_get_repo: Mock,
        mock_get_app_api: Mock,
        mock_color: Mock,
        mock_logger: Mock,
        mock_pull_request: Mock,
    ) -> None:
        """Test that can-be-merged with non-success conclusion skips repository cloning.

        When check_run name is 'can-be-merged' and conclusion is not 'success',
        _clone_repository should NOT be called and webhook processing should
        complete successfully with skipped status.
        """
        # Setup mocks for GithubWebhook initialization
        mock_config.return_value.repository = True
        mock_config.return_value.repository_data = {"test": "data"}
        mock_config.return_value.repository_local_data.return_value = {}
        mock_get_api.return_value = (Mock(), "test-token", TokenProbe(login="test-user", remaining=5000, limit=5000))
        mock_get_repo.return_value = Mock()
        mock_get_app_api.return_value = Mock()
        mock_color.return_value = "test-repo"

        # Test various non-success conclusions for can-be-merged
        for conclusion in ["failure", "cancelled", "timed_out", "action_required", "neutral", "skipped"]:
            # Setup webhook data for can-be-merged with non-success conclusion
            hook_data = {
                "action": "completed",
                "check_run": {"name": CAN_BE_MERGED_STR, "status": "completed", "conclusion": conclusion},
                "repository": {"name": "test-repo", "full_name": "my-org/test-repo"},
            }

            # Create Headers with check_run event
            headers = Headers({"X-GitHub-Event": "check_run", "X-GitHub-Delivery": "test-delivery-id"})

            # Create GithubWebhook instance
            github_webhook = GithubWebhook(hook_data=hook_data, headers=headers, logger=mock_logger)

            # Mock _clone_repository to track if it was called
            with patch.object(github_webhook, "_clone_repository", new=AsyncMock()) as mock_clone:
                # Mock _get_token_metrics to avoid API calls
                with patch.object(github_webhook, "_get_token_metrics", new=AsyncMock(return_value="mock-metrics")):
                    # Mock _get_last_commit to provide commit data (needed before check_run early exit)
                    mock_commit = Mock()
                    mock_commit.sha = "abc123"
                    mock_commit.committer = Mock()
                    mock_commit.committer.login = "test-committer"
                    with patch.object(github_webhook, "_get_last_commit", new=AsyncMock(return_value=mock_commit)):
                        # Mock get_pull_request to return mock PR
                        with patch.object(
                            github_webhook, "get_pull_request", new=AsyncMock(return_value=mock_pull_request)
                        ):
                            # Process the webhook
                            result = await github_webhook.process()

                            # Verify: _clone_repository was NOT called
                            mock_clone.assert_not_called()

                            # Verify: Result is None (skipped processing)
                            assert result is None

    @pytest.mark.asyncio
    @patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix")
    @patch("webhook_server.libs.github_api.get_repository_github_app_api")
    @patch("webhook_server.libs.github_api.get_github_repo_api")
    @patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit")
    @patch("webhook_server.libs.github_api.Config")
    async def test_check_run_completed_normal_clones_repository(
        self,
        mock_config: Mock,
        mock_get_api: Mock,
        mock_get_repo: Mock,
        mock_get_app_api: Mock,
        mock_color: Mock,
        mock_logger: Mock,
        mock_pull_request: Mock,
    ) -> None:
        """Test that action='completed' with normal check DOES clone repository.

        When check_run action is 'completed' and check is not can-be-merged,
        _clone_repository should be called exactly once BEFORE processing check_run.
        """
        # Setup mocks for GithubWebhook initialization
        mock_config.return_value.repository = True
        mock_config.return_value.repository_data = {"test": "data"}
        mock_config.return_value.repository_local_data.return_value = {}
        mock_get_api.return_value = (Mock(), "test-token", TokenProbe(login="test-user", remaining=5000, limit=5000))
        mock_get_repo.return_value = Mock()
        mock_get_app_api.return_value = Mock()
        mock_color.return_value = "test-repo"

        # Setup webhook data for completed normal check
        hook_data = {
            "action": "completed",
            "check_run": {
                "name": "test-check",
                "status": "completed",
                "conclusion": "success",
                "head_sha": "abc123",
            },
            "repository": {"name": "test-repo", "full_name": "my-org/test-repo"},
        }

        # Create Headers with check_run event
        headers = Headers({"X-GitHub-Event": "check_run", "X-GitHub-Delivery": "test-delivery-id"})

        # Create GithubWebhook instance
        github_webhook = GithubWebhook(hook_data=hook_data, headers=headers, logger=mock_logger)

        # Mock _clone_repository to track if it was called
        with patch.object(github_webhook, "_clone_repository", new=AsyncMock()) as mock_clone:
            # Mock _get_token_metrics to avoid API calls
            with patch.object(github_webhook, "_get_token_metrics", new=AsyncMock(return_value="mock-metrics")):
                # Mock _get_last_commit to provide commit data
                mock_commit = Mock()
                mock_commit.sha = "abc123"
                mock_commit.committer = Mock()
                mock_commit.committer.login = "test-committer"
                with patch.object(github_webhook, "_get_last_commit", new=AsyncMock(return_value=mock_commit)):
                    # Mock CheckRunHandler to avoid actual processing
                    with patch("webhook_server.libs.github_api.CheckRunHandler") as mock_handler_class:
                        mock_handler = AsyncMock()
                        mock_handler.process_pull_request_check_run_webhook_data = AsyncMock(return_value=True)
                        mock_handler_class.return_value = mock_handler

                        # Mock OwnersFileHandler to avoid actual initialization
                        with patch("webhook_server.libs.github_api.OwnersFileHandler") as mock_owners_class:
                            mock_owners = AsyncMock()
                            mock_owners.initialize = AsyncMock(return_value=mock_owners)
                            mock_owners_class.return_value = mock_owners

                            # Mock PullRequestHandler to avoid actual check_if_can_be_merged
                            with (
                                patch("webhook_server.libs.github_api.PullRequestHandler") as mock_pr_handler_class,
                                patch(
                                    "webhook_server.libs.github_api.is_stale_for_pr",
                                    new_callable=AsyncMock,
                                    return_value=False,
                                ),
                                patch("webhook_server.libs.github_api._merge_check_debouncer") as mock_debouncer,
                            ):
                                mock_pr_handler = AsyncMock()
                                mock_pr_handler.check_if_can_be_merged = AsyncMock()
                                mock_pr_handler_class.return_value = mock_pr_handler

                                async def immediate_schedule(
                                    repo_full_name: str,
                                    pr_number: int,
                                    callback: Callable[[], Awaitable[None]],
                                    logger: logging.Logger,
                                    log_prefix: str,
                                ) -> None:
                                    await callback()

                                mock_debouncer.schedule = AsyncMock(side_effect=immediate_schedule)

                                # Mock get_pull_request to return mock PR
                                with patch.object(
                                    github_webhook, "get_pull_request", new=AsyncMock(return_value=mock_pull_request)
                                ):
                                    # Process the webhook
                                    result = await github_webhook.process()

                                    # Verify: _clone_repository was called exactly once
                                    mock_clone.assert_called_once_with(pull_request=mock_pull_request)

                                    # Verify: Result is None (successful processing)
                                    assert result is None

    @pytest.mark.asyncio
    @patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix")
    @patch("webhook_server.libs.github_api.get_repository_github_app_api")
    @patch("webhook_server.libs.github_api.get_github_repo_api")
    @patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit")
    @patch("webhook_server.libs.github_api.Config")
    async def test_can_be_merged_success_clones_repository(
        self,
        mock_config: Mock,
        mock_get_api: Mock,
        mock_get_repo: Mock,
        mock_get_app_api: Mock,
        mock_color: Mock,
        mock_logger: Mock,
        mock_pull_request: Mock,
    ) -> None:
        """Test that can-be-merged with 'success' conclusion DOES clone repository.

        When check_run name is 'can-be-merged' and conclusion is 'success',
        _clone_repository should be called for potential automerge processing.
        """
        # Setup mocks for GithubWebhook initialization
        mock_config.return_value.repository = True
        mock_config.return_value.repository_data = {"test": "data"}
        mock_config.return_value.repository_local_data.return_value = {}
        mock_get_api.return_value = (Mock(), "test-token", TokenProbe(login="test-user", remaining=5000, limit=5000))
        mock_get_repo.return_value = Mock()
        mock_get_app_api.return_value = Mock()
        mock_color.return_value = "test-repo"

        # Setup webhook data for can-be-merged with success conclusion
        hook_data = {
            "action": "completed",
            "check_run": {
                "name": CAN_BE_MERGED_STR,
                "status": "completed",
                "conclusion": "success",
                "head_sha": "abc123",
            },
            "repository": {"name": "test-repo", "full_name": "my-org/test-repo"},
        }

        # Create Headers with check_run event
        headers = Headers({"X-GitHub-Event": "check_run", "X-GitHub-Delivery": "test-delivery-id"})

        # Create GithubWebhook instance
        github_webhook = GithubWebhook(hook_data=hook_data, headers=headers, logger=mock_logger)

        # Mock _clone_repository to track if it was called
        with patch.object(github_webhook, "_clone_repository", new=AsyncMock()) as mock_clone:
            # Mock _get_token_metrics to avoid API calls
            with patch.object(github_webhook, "_get_token_metrics", new=AsyncMock(return_value="mock-metrics")):
                # Mock _get_last_commit to provide commit data
                mock_commit = Mock()
                mock_commit.sha = "abc123"
                mock_commit.committer = Mock()
                mock_commit.committer.login = "test-committer"
                with patch.object(github_webhook, "_get_last_commit", new=AsyncMock(return_value=mock_commit)):
                    # Mock CheckRunHandler to avoid actual processing
                    with patch("webhook_server.libs.github_api.CheckRunHandler") as mock_handler_class:
                        mock_handler = AsyncMock()
                        mock_handler.process_pull_request_check_run_webhook_data = AsyncMock(return_value=True)
                        mock_handler_class.return_value = mock_handler

                        # Mock OwnersFileHandler to avoid actual initialization
                        with (
                            patch("webhook_server.libs.github_api.OwnersFileHandler") as mock_owners_class,
                            patch(
                                "webhook_server.libs.github_api.is_stale_for_pr",
                                new_callable=AsyncMock,
                                return_value=False,
                            ),
                        ):
                            mock_owners = AsyncMock()
                            mock_owners.initialize = AsyncMock(return_value=mock_owners)
                            mock_owners_class.return_value = mock_owners

                            # Mock get_pull_request to return mock PR
                            with patch.object(
                                github_webhook, "get_pull_request", new=AsyncMock(return_value=mock_pull_request)
                            ):
                                # Process the webhook
                                result = await github_webhook.process()

                                # Verify: _clone_repository was called exactly once
                                mock_clone.assert_called_once_with(pull_request=mock_pull_request)

                                # Verify: Result is None (successful processing)
                                assert result is None
