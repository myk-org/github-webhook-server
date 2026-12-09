"""Tests for webhook_server.libs.handlers.pull_request_review_handler module."""

import asyncio
from unittest.mock import AsyncMock, Mock, patch

import pytest
from github.PullRequest import PullRequest

from webhook_server.libs.handlers.pull_request_review_handler import PullRequestReviewHandler
from webhook_server.utils.constants import ADD_STR, APPROVE_STR


class TestPullRequestReviewHandler:
    """Test suite for PullRequestReviewHandler class."""

    @pytest.fixture
    def review_handler(self) -> PullRequestReviewHandler:
        """Create a PullRequestReviewHandler instance with mocked dependencies."""
        webhook = Mock()
        webhook.hook_data = {
            "action": "submitted",
            "review": {"user": {"login": "test-reviewer"}, "state": "approved", "body": "Great work!\n/approve"},
        }
        webhook.logger = Mock()
        webhook.log_prefix = "[TEST]"
        webhook.ctx = None
        owners = Mock(all_pull_request_approvers=["approver1", "approver2"])
        owners.is_user_valid_to_run_commands = AsyncMock(return_value=True)
        return PullRequestReviewHandler(webhook, owners)

    @pytest.mark.asyncio
    async def test_non_submitted_action_ignored(self, review_handler: PullRequestReviewHandler) -> None:
        """Non-submitted review actions do not update labels or trigger the test oracle."""
        mock_pr = Mock(spec=PullRequest)
        review_handler.hook_data["action"] = "edited"

        with (
            patch.object(review_handler.labels_handler, "manage_reviewed_by_label", new_callable=AsyncMock) as mock_mgr,
            patch.object(review_handler.labels_handler, "label_by_user_comment", new_callable=AsyncMock) as mock_lbl,
            patch(
                "webhook_server.libs.handlers.pull_request_review_handler.call_test_oracle", new_callable=AsyncMock
            ) as mock_oracle,
        ):
            await review_handler.process_pull_request_review_webhook_data(mock_pr)

        mock_mgr.assert_not_awaited()
        mock_lbl.assert_not_awaited()
        mock_oracle.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("review_state", "reviewer", "body", "expect_approve"),
        [
            pytest.param("approved", "test-reviewer", "Great work!\n/approve", True, id="submitted-approve"),
            pytest.param("approved", "user1", "/approve", True, id="exact-approve"),
            pytest.param("approved", "maintainer", "LGTM\n/approve\nthanks", True, id="multiline-approve"),
            pytest.param("approved", "contributor", "  /approve  ", True, id="padded-approve"),
            pytest.param("commented", "test-reviewer", "/approve", True, id="commented-approve"),
            pytest.param("changes_requested", "test-reviewer", "/approve", True, id="changes-requested-approve"),
            pytest.param("dismissed", "test-reviewer", "/approve", True, id="dismissed-approve"),
            pytest.param("approved", "test-reviewer", None, False, id="none-body"),
            pytest.param("approved", "test-reviewer", "", False, id="empty-body"),
            pytest.param("approved", "test-reviewer", "Good work, needs changes", False, id="no-approve-cmd"),
        ],
    )
    async def test_submitted_review_labels_and_approve_command(
        self,
        review_handler: PullRequestReviewHandler,
        review_state: str,
        reviewer: str,
        body: str | None,
        expect_approve: bool,
    ) -> None:
        """Submitted reviews record the review state label and only process standalone /approve lines."""
        mock_pr = Mock(spec=PullRequest)
        review_handler.hook_data["review"] = {"user": {"login": reviewer}, "state": review_state, "body": body}

        with (
            patch.object(review_handler.labels_handler, "manage_reviewed_by_label", new_callable=AsyncMock) as mock_mgr,
            patch.object(review_handler.labels_handler, "label_by_user_comment", new_callable=AsyncMock) as mock_lbl,
            patch("webhook_server.libs.handlers.pull_request_review_handler.call_test_oracle", new_callable=AsyncMock),
        ):
            await review_handler.process_pull_request_review_webhook_data(mock_pr)

        mock_mgr.assert_awaited_once_with(
            pull_request=mock_pr, review_state=review_state, action=ADD_STR, reviewed_user=reviewer
        )
        if expect_approve:
            mock_lbl.assert_awaited_once_with(
                pull_request=mock_pr, user_requested_label=APPROVE_STR, remove=False, reviewed_user=reviewer
            )
        else:
            mock_lbl.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("review_state", "body", "expect_oracle"),
        [
            pytest.param("approved", "Great work!\n/approve", True, id="approve-command-triggers-oracle"),
            pytest.param("approved", "", False, id="github-approved-without-command-skips-oracle"),
            pytest.param("commented", "Looks good", False, id="non-approval-skips-oracle"),
        ],
    )
    async def test_test_oracle_trigger_on_review(
        self,
        review_handler: PullRequestReviewHandler,
        review_state: str,
        body: str,
        expect_oracle: bool,
    ) -> None:
        """Test oracle is scheduled as a background task only when /approve appears in the review body."""
        mock_pr = Mock(spec=PullRequest)
        review_handler.hook_data["review"]["state"] = review_state
        review_handler.hook_data["review"]["body"] = body

        with (
            patch.object(review_handler.labels_handler, "manage_reviewed_by_label", new_callable=AsyncMock),
            patch.object(review_handler.labels_handler, "label_by_user_comment", new_callable=AsyncMock),
            patch(
                "webhook_server.libs.handlers.pull_request_review_handler.call_test_oracle", new_callable=AsyncMock
            ) as mock_oracle,
            patch("asyncio.create_task") as mock_create_task,
        ):
            await review_handler.process_pull_request_review_webhook_data(mock_pr)

        if expect_oracle:
            mock_oracle.assert_called_once_with(
                github_webhook=review_handler.github_webhook, pull_request=mock_pr, trigger="approved"
            )
            mock_create_task.assert_called_once()
            coro = mock_create_task.call_args.args[0]
            assert asyncio.iscoroutine(coro)
            coro.close()
        else:
            mock_oracle.assert_not_called()
            mock_create_task.assert_not_called()
