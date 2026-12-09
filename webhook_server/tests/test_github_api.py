import asyncio
import logging
import os
import tempfile
from collections.abc import Awaitable, Callable, Generator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from github.GithubException import GithubException, UnknownObjectException
from simple_logger.logger import get_logger
from starlette.datastructures import Headers

from webhook_server.libs.exceptions import RepositoryNotFoundInConfigError
from webhook_server.libs.github_api import GithubWebhook
from webhook_server.libs.handlers.owners_files_handler import OwnersFileHandler
from webhook_server.tests.conftest import TEST_GITHUB_TOKEN
from webhook_server.utils.constants import SECURITY_COMMITTER_IDENTITY_STR, SECURITY_SUSPICIOUS_PATHS_STR
from webhook_server.utils.context import WebhookContext
from webhook_server.utils.helpers import TokenProbe


class TestGithubWebhook:
    """Test suite for GitHub webhook processing and API integration."""

    @pytest.fixture
    def webhook_headers(self) -> Headers:
        """Standard webhook headers for testing."""
        return Headers({
            "X-GitHub-Event": "pull_request",
            "X-GitHub-Delivery": "test-delivery-123",
            "Content-Type": "application/json",
        })

    @pytest.fixture
    def pull_request_payload(self) -> dict[str, Any]:
        """Pull request webhook payload."""
        return {
            "action": "opened",
            "repository": {"name": "test-repo", "full_name": "my-org/test-repo"},
            "pull_request": {
                "number": 123,
                "title": "Test PR",
                "user": {"login": "testuser"},
                "base": {"ref": "main", "sha": "base123"},
                "head": {"sha": "abc123"},
            },
        }

    @pytest.fixture
    def push_payload(self) -> dict[str, Any]:
        """Push webhook payload for tag push (the only push type that triggers cloning)."""
        return {
            "repository": {"name": "test-repo", "full_name": "my-org/test-repo"},
            "ref": "refs/tags/v1.0.0",
            "commits": [{"id": "abc123", "message": "Test commit", "author": {"name": "Test User"}}],
        }

    @pytest.fixture
    def issue_comment_payload(self) -> dict[str, Any]:
        """Issue comment webhook payload."""
        return {
            "action": "created",
            "repository": {"name": "test-repo", "full_name": "my-org/test-repo"},
            "issue": {"number": 123, "pull_request": {"url": "https://api.github.com/repos/test/pull/123"}},
            "comment": {"body": "/retest all", "user": {"login": "testuser"}},
        }

    @pytest.fixture
    def minimal_hook_data(self) -> dict[str, Any]:
        return {
            "repository": {"name": "test-repo", "full_name": "org/test-repo"},
            "number": 1,
        }

    @pytest.fixture
    def minimal_headers(self) -> Headers:
        return Headers({"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": "abc"})

    @pytest.fixture
    def logger(self):
        return get_logger(name="test")

    @pytest.fixture
    def to_thread_sync(self) -> Callable[..., Awaitable[object]]:
        """Async helper to make asyncio.to_thread awaitable while executing inline."""

        async def _to_thread_sync(fn: Callable[..., object], *args: object, **kwargs: object) -> object:
            return fn(*args, **kwargs)

        return _to_thread_sync

    @pytest.fixture
    def get_value_side_effect(self) -> Callable[..., object]:
        """Side effect function for Config.get_value mock in clone tests."""

        def _get_value_side_effect(value: str, *_args: object, **_kwargs: object) -> bool | dict[str, object] | None:
            if value == "mask-sensitive-data":
                return True
            if value == "container":
                return {}
            if value == "pypi":
                return {}
            if value == "tox":
                return {}
            if value == "verified-job":
                return True
            if value == "custom-check-runs":
                return []
            return None

        return _get_value_side_effect

    @patch("webhook_server.libs.github_api.Config")
    @patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit")
    @patch("webhook_server.libs.github_api.get_github_repo_api")
    @patch("webhook_server.libs.github_api.get_repository_github_app_api")
    @patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix")
    def test_init_success(
        self,
        mock_color,
        mock_get_app_api,
        mock_get_repo_api,
        mock_get_api,
        mock_config,
        minimal_hook_data,
        minimal_headers,
        logger,
    ):
        mock_config.return_value.repository = True
        mock_config.return_value.repository_local_data.return_value = {}
        mock_get_api.return_value = (Mock(), "token", TokenProbe(login="apiuser", remaining=5000, limit=5000))
        mock_get_repo_api.return_value = Mock(name="repo_api")
        mock_get_app_api.return_value = Mock()
        mock_color.return_value = "test-repo"
        gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)
        assert gh.repository_name == "test-repo"
        assert gh.repository_full_name == "org/test-repo"
        assert hasattr(gh, "repository")
        assert hasattr(gh, "repository_by_github_app")
        assert gh.log_prefix

    @patch("webhook_server.libs.github_api.Config")
    @patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit")
    @patch("webhook_server.libs.github_api.get_github_repo_api")
    @patch("webhook_server.libs.github_api.get_repository_github_app_api")
    @patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix")
    def test_init_sets_api_user_id_from_probe(
        self,
        mock_color: Mock,
        mock_get_app_api: Mock,
        mock_get_repo_api: Mock,
        mock_get_api: Mock,
        mock_config: Mock,
        minimal_hook_data: dict[str, Any],
        minimal_headers: Headers,
        logger: logging.Logger,
    ) -> None:
        """Test that GithubWebhook.__init__ sets api_user_id from selected_probe.user_id."""
        mock_config.return_value.repository = True
        mock_config.return_value.repository_local_data.return_value = {}
        mock_get_api.return_value = (
            Mock(),
            "token",
            TokenProbe(login="apiuser", remaining=5000, limit=5000, user_id=123456),
        )
        mock_get_repo_api.return_value = Mock(name="repo_api")
        mock_get_app_api.return_value = Mock()
        mock_color.return_value = "test-repo"

        gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)

        assert gh.api_user == "apiuser"
        assert gh.api_user_id == 123456

    @patch("webhook_server.libs.github_api.Config")
    def test_init_missing_repo(self, mock_config, minimal_hook_data, minimal_headers, logger):
        mock_config.return_value.repository = "repo"
        mock_config.return_value.repository_data = {}
        with pytest.raises(RepositoryNotFoundInConfigError):
            GithubWebhook(minimal_hook_data, minimal_headers, logger)

    @patch("webhook_server.libs.github_api.Config")
    @patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit")
    @patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix")
    def test_init_no_api_token(self, mock_color, mock_get_api, mock_config, minimal_hook_data, minimal_headers, logger):
        mock_config.return_value.repository = True
        mock_get_api.return_value = (None, None, None)
        mock_color.return_value = "test-repo"
        gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)
        assert not hasattr(gh, "repository")

    @patch("webhook_server.libs.github_api.Config")
    @patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit")
    @patch("webhook_server.libs.github_api.get_github_repo_api")
    @patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix")
    def test_init_no_github_app_api(
        self, mock_color, mock_get_repo_api, mock_get_api, mock_config, minimal_hook_data, minimal_headers, logger
    ):
        mock_config.return_value.repository = True
        mock_get_api.return_value = (Mock(), "token", TokenProbe(login="apiuser", remaining=5000, limit=5000))
        mock_get_repo_api.return_value = Mock()
        mock_color.return_value = "test-repo"
        with patch("webhook_server.libs.github_api.get_repository_github_app_api", return_value=None):
            gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)
            assert hasattr(gh, "repository")
            assert not hasattr(gh, "repository_by_github_app")

    @patch("webhook_server.libs.github_api.Config")
    @patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit")
    @patch("webhook_server.libs.github_api.get_github_repo_api")
    @patch("webhook_server.libs.github_api.get_repository_github_app_api")
    @patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix")
    def test_init_no_repository_objects(
        self,
        mock_color,
        mock_get_app_api,
        mock_get_repo_api,
        mock_get_api,
        mock_config,
        minimal_hook_data,
        minimal_headers,
        logger,
    ):
        mock_config.return_value.repository = True
        mock_get_api.return_value = (Mock(), "token", TokenProbe(login="apiuser", remaining=5000, limit=5000))
        mock_get_repo_api.return_value = None
        mock_get_app_api.return_value = None
        mock_color.return_value = "test-repo"
        gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)
        assert not hasattr(gh, "repository_by_github_app")

    @patch("webhook_server.libs.github_api.PullRequest")
    @patch("webhook_server.libs.github_api.PushHandler")
    @patch("webhook_server.libs.github_api.IssueCommentHandler")
    @patch("webhook_server.libs.github_api.PullRequestHandler")
    @patch("webhook_server.libs.github_api.PullRequestReviewHandler")
    @patch("webhook_server.libs.github_api.CheckRunHandler")
    @patch("webhook_server.libs.github_api.OwnersFileHandler")
    @patch("webhook_server.libs.github_api.Config")
    @patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit")
    @patch("webhook_server.libs.github_api.get_github_repo_api")
    @patch("webhook_server.libs.github_api.get_repository_github_app_api")
    @patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix")
    def test_process_ping_event(
        self,
        mock_color,
        mock_get_app_api,
        mock_get_repo_api,
        mock_get_api,
        mock_config,
        mock_owners,
        mock_checkrun,
        mock_review,
        mock_pr_handler,
        mock_issue,
        mock_push,
        mock_pr,
        minimal_hook_data,
        minimal_headers,
        logger,
    ):
        mock_config.return_value.repository = True
        mock_get_api.return_value = (Mock(), "token", TokenProbe(login="apiuser", remaining=5000, limit=5000))
        mock_get_repo_api.return_value = Mock()
        mock_get_app_api.return_value = Mock()
        mock_color.return_value = "test-repo"
        headers = Headers({"X-GitHub-Event": "ping", "X-GitHub-Delivery": "abc"})
        gh = GithubWebhook(minimal_hook_data, headers, logger)
        result = asyncio.run(gh.process())
        assert result is None

    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    @patch("webhook_server.libs.github_api.get_repository_github_app_api")
    @patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit")
    @patch("webhook_server.libs.handlers.pull_request_handler.PullRequestHandler.process_pull_request_webhook_data")
    @patch("webhook_server.utils.helpers.get_apis_and_tokes_from_config")
    @patch("webhook_server.libs.config.Config.repository_local_data")
    @patch("webhook_server.libs.github_api.GithubWebhook.get_api_users", return_value=())
    async def test_process_pull_request_event(
        self,
        mock_auto_verified_prop: Mock,
        mock_repo_local_data: Mock,
        mock_get_apis: Mock,
        mock_process_pr: Mock,
        mock_api_rate_limit: Mock,
        mock_repo_api: Mock,
        pull_request_payload: dict[str, Any],
        webhook_headers: Headers,
    ) -> None:
        """Test processing pull_request event."""
        # Mock GitHub API to prevent network calls
        mock_api = Mock()
        mock_api.rate_limiting = [100, 5000]
        mock_user = Mock()
        mock_user.login = "test-user"
        mock_api.get_user.return_value = mock_user

        mock_api_rate_limit.return_value = (mock_api, "TOKEN", TokenProbe(login="USER", remaining=5000, limit=5000))
        mock_repo_api.return_value = Mock()
        mock_get_apis.return_value = []  # Return empty list to skip the problematic property code
        mock_repo_local_data.return_value = {}
        mock_process_pr.return_value = None

        webhook = GithubWebhook(hook_data=pull_request_payload, headers=webhook_headers, logger=Mock())

        # Mock get_pull_request to return a valid pull request object
        mock_pr = Mock()
        mock_pr.draft = False  # Not a draft, so processing should continue
        mock_pr.user.login = "testuser"  # Mock PR user
        mock_pr.base.ref = "main"  # Mock base reference
        mock_commit = Mock()  # Mock commit object
        mock_pr.get_commits.return_value = [mock_commit]  # Return iterable list
        mock_file = Mock()
        mock_file.filename = "test_file.py"
        mock_pr.get_files.return_value = [mock_file]  # Return iterable list of files

        # Mock the repository git tree operations for owners file handler
        mock_tree = Mock()
        mock_tree_element = Mock()
        mock_tree_element.path = "OWNERS"
        mock_tree_element.type = "blob"
        mock_tree.tree = [mock_tree_element]  # Make tree.tree iterable

        with (
            patch.object(webhook, "get_pull_request", return_value=mock_pr),
            patch.object(webhook.repository, "get_git_tree", return_value=mock_tree),
            patch.object(
                webhook.repository,
                "get_contents",
                return_value=Mock(decoded_content=b"approvers:\n  - user1\nreviewers:\n  - user2"),
            ),
            patch.object(webhook, "_clone_repository", new=AsyncMock(return_value=None)),
            patch.object(
                OwnersFileHandler,
                "initialize",
                new=AsyncMock(return_value=None),
            ),
        ):
            await webhook.process()
            mock_process_pr.assert_called_once()

    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    @patch("webhook_server.libs.github_api.get_github_repo_api")
    @patch("webhook_server.libs.github_api.get_repository_github_app_api")
    @patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit")
    @patch("webhook_server.libs.handlers.push_handler.PushHandler.process_push_webhook_data")
    @patch("webhook_server.utils.helpers.get_apis_and_tokes_from_config")
    @patch("webhook_server.libs.config.Config.repository_local_data")
    @patch("webhook_server.libs.github_api.GithubWebhook.get_api_users", return_value=())
    async def test_process_push_event(
        self,
        mock_auto_verified_prop: Mock,
        mock_repo_local_data: Mock,
        mock_get_apis: Mock,
        mock_process_push: Mock,
        mock_api_rate_limit: Mock,
        mock_repo_api: Mock,
        mock_get_repo: Mock,
        push_payload: dict[str, Any],
    ) -> None:
        """Test processing tag push event triggers cloning and PushHandler."""
        # Mock GitHub API to prevent network calls
        mock_api = Mock()
        mock_api.rate_limiting = [100, 5000]
        mock_user = Mock()
        mock_user.login = "test-user"
        mock_api.get_user.return_value = mock_user

        # Mock repository with proper clone_url
        mock_repository = Mock()
        mock_repository.clone_url = "https://github.com/test/repo.git"

        mock_api_rate_limit.return_value = (mock_api, "TOKEN", TokenProbe(login="USER", remaining=5000, limit=5000))
        mock_repo_api.return_value = Mock()
        mock_get_repo.return_value = mock_repository
        mock_get_apis.return_value = []  # Return empty list to skip the problematic property code
        mock_repo_local_data.return_value = {}
        mock_process_push.return_value = None

        headers = Headers({"X-GitHub-Event": "push"})
        webhook = GithubWebhook(hook_data=push_payload, headers=headers, logger=Mock())

        with patch.object(webhook, "_clone_repository", new=AsyncMock(return_value=None)):
            await webhook.process()
        mock_process_push.assert_called_once()

    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    @patch("webhook_server.libs.github_api.get_repository_github_app_api")
    @patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit")
    @patch("webhook_server.libs.handlers.issue_comment_handler.IssueCommentHandler.process_comment_webhook_data")
    @patch("webhook_server.utils.helpers.get_apis_and_tokes_from_config")
    @patch("webhook_server.libs.config.Config.repository_local_data")
    @patch("webhook_server.libs.github_api.GithubWebhook.get_api_users", return_value=())
    async def test_process_issue_comment_event(
        self,
        mock_auto_verified_prop: Mock,
        mock_repo_local_data: Mock,
        mock_get_apis: Mock,
        mock_process_comment: Mock,
        mock_api_rate_limit: Mock,
        mock_repo_api: Mock,
        issue_comment_payload: dict[str, Any],
    ) -> None:
        """Test processing issue_comment event."""
        # Mock GitHub API to prevent network calls
        mock_api = Mock()
        mock_api.rate_limiting = [100, 5000]
        mock_user = Mock()
        mock_user.login = "test-user"
        mock_api.get_user.return_value = mock_user

        mock_api_rate_limit.return_value = (mock_api, "TOKEN", TokenProbe(login="USER", remaining=5000, limit=5000))
        mock_repo_api.return_value = Mock()
        mock_get_apis.return_value = []  # Return empty list to skip the problematic property code
        mock_repo_local_data.return_value = {}
        mock_process_comment.return_value = None

        headers = Headers({"X-GitHub-Event": "issue_comment"})
        webhook = GithubWebhook(hook_data=issue_comment_payload, headers=headers, logger=Mock())

        # Mock get_pull_request to return a valid pull request object
        mock_pr = Mock()
        mock_pr.draft = False  # Not a draft, so processing should continue
        mock_pr.user.login = "testuser"  # Mock PR user
        mock_pr.base.ref = "main"  # Mock base reference
        mock_commit = Mock()  # Mock commit object
        mock_pr.get_commits.return_value = [mock_commit]  # Return iterable list
        mock_file = Mock()
        mock_file.filename = "test_file.py"
        mock_pr.get_files.return_value = [mock_file]  # Return iterable list of files

        # Mock the repository git tree operations for owners file handler
        mock_tree = Mock()
        mock_tree_element = Mock()
        mock_tree_element.path = "OWNERS"
        mock_tree_element.type = "blob"
        mock_tree.tree = [mock_tree_element]  # Make tree.tree iterable

        with (
            patch.object(webhook, "get_pull_request", return_value=mock_pr),
            patch.object(webhook.repository, "get_git_tree", return_value=mock_tree),
            patch.object(
                webhook.repository,
                "get_contents",
                return_value=Mock(decoded_content=b"approvers:\n  - user1\nreviewers:\n  - user2"),
            ),
            patch.object(webhook, "_clone_repository", new=AsyncMock(return_value=None)),
            patch.object(
                OwnersFileHandler,
                "initialize",
                new=AsyncMock(return_value=None),
            ),
        ):
            await webhook.process()
            mock_process_comment.assert_called_once()

    @pytest.mark.asyncio
    async def test_pr_sha_storage_from_webhook_payload(
        self,
        pull_request_payload: dict[str, Any],
        webhook_headers: Headers,
        to_thread_sync: Callable[..., Awaitable[object]],
    ) -> None:
        """Test pr_base_sha/pr_head_sha use payload SHAs when the target branch is unchanged."""
        pull_request_payload["pull_request"]["base"]["sha"] = "base-sha-from-payload"
        pull_request_payload["pull_request"]["head"]["sha"] = "head-sha-from-payload"
        pull_request_payload["pull_request"]["base"]["ref"] = "main"

        with (
            patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"}),
            patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_api_rate_limit,
            patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_repo_api,
            patch("webhook_server.utils.helpers.get_apis_and_tokes_from_config") as mock_get_apis,
            patch("webhook_server.libs.config.Config.repository_local_data") as mock_repo_local_data,
            patch("webhook_server.libs.github_api.GithubWebhook.get_api_users", return_value=()),
        ):
            mock_api = Mock()
            mock_api.rate_limiting = [100, 5000]
            mock_user = Mock()
            mock_user.login = "test-user"
            mock_api.get_user.return_value = mock_user
            mock_api_rate_limit.return_value = (mock_api, "TOKEN", TokenProbe(login="USER", remaining=5000, limit=5000))
            mock_repo_api.return_value = Mock()
            mock_get_apis.return_value = []
            mock_repo_local_data.return_value = {}

            webhook = GithubWebhook(hook_data=pull_request_payload, headers=webhook_headers, logger=Mock())

            mock_pr = Mock()
            mock_pr.draft = False
            mock_pr.user.login = "testuser"
            mock_pr.base.ref = "main"
            mock_pr.base.sha = "api-base-sha-should-not-be-used"
            mock_pr.head.sha = "api-head-sha-should-not-be-used"
            mock_commit = Mock()
            mock_pr.get_commits.return_value = [mock_commit]

            with (
                patch.object(webhook, "get_pull_request", return_value=mock_pr),
                patch.object(webhook, "_clone_repository", new=AsyncMock(return_value=None)),
                patch.object(OwnersFileHandler, "initialize", new=AsyncMock(return_value=None)),
                patch(
                    "webhook_server.libs.handlers.pull_request_handler.PullRequestHandler.process_pull_request_webhook_data",
                    new=AsyncMock(return_value=None),
                ),
                patch("asyncio.to_thread", side_effect=to_thread_sync),
            ):
                await webhook.process()

                assert webhook.pr_base_sha == "base-sha-from-payload"
                assert webhook.pr_head_sha == "head-sha-from-payload"
                assert webhook.pr_base_ref == "main"
                assert webhook.pull_request is mock_pr

    @pytest.mark.asyncio
    async def test_pr_sha_storage_retargeted_pr_uses_live_base_ref_and_sha(
        self,
        pull_request_payload: dict[str, Any],
        webhook_headers: Headers,
        to_thread_sync: Callable[..., Awaitable[object]],
    ) -> None:
        """Retargeted PR: live base ref/sha win over stale payload values; head SHA stays from payload."""
        pull_request_payload["pull_request"]["base"]["ref"] = "old-target"
        pull_request_payload["pull_request"]["base"]["sha"] = "old-target-sha"
        pull_request_payload["pull_request"]["head"]["sha"] = "head-sha-from-payload"

        with (
            patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"}),
            patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_api_rate_limit,
            patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_repo_api,
            patch("webhook_server.utils.helpers.get_apis_and_tokes_from_config") as mock_get_apis,
            patch("webhook_server.libs.config.Config.repository_local_data") as mock_repo_local_data,
            patch("webhook_server.libs.github_api.GithubWebhook.get_api_users", return_value=()),
        ):
            mock_api = Mock()
            mock_api.rate_limiting = [100, 5000]
            mock_user = Mock()
            mock_user.login = "test-user"
            mock_api.get_user.return_value = mock_user
            mock_api_rate_limit.return_value = (mock_api, "TOKEN", TokenProbe(login="USER", remaining=5000, limit=5000))
            mock_repo_api.return_value = Mock()
            mock_get_apis.return_value = []
            mock_repo_local_data.return_value = {}

            webhook = GithubWebhook(hook_data=pull_request_payload, headers=webhook_headers, logger=Mock())

            mock_pr = Mock()
            mock_pr.draft = False
            mock_pr.user.login = "testuser"
            mock_pr.base.ref = "new-target"
            mock_pr.base.sha = "new-target-live-sha"
            mock_pr.head.sha = "api-head-sha-should-not-be-used"
            mock_commit = Mock()
            mock_pr.get_commits.return_value = [mock_commit]

            with (
                patch.object(webhook, "get_pull_request", return_value=mock_pr),
                patch.object(webhook, "_clone_repository", new=AsyncMock(return_value=None)),
                patch.object(OwnersFileHandler, "initialize", new=AsyncMock(return_value=None)),
                patch(
                    "webhook_server.libs.handlers.pull_request_handler.PullRequestHandler.process_pull_request_webhook_data",
                    new=AsyncMock(return_value=None),
                ),
                patch("asyncio.to_thread", side_effect=to_thread_sync),
            ):
                await webhook.process()

                assert webhook.pr_base_ref == "new-target"
                assert webhook.pr_base_sha == "new-target-live-sha"
                assert webhook.pr_head_sha == "head-sha-from-payload"
                assert webhook.pull_request is mock_pr

    @pytest.mark.asyncio
    async def test_pr_sha_storage_fallback_for_non_pr_events(self, issue_comment_payload: dict[str, Any]) -> None:
        """Test that pr_base_sha/pr_head_sha fall back to API for non-pull_request events.

        issue_comment payloads have no top-level 'pull_request' dict with SHAs,
        so the code must fall back to the PullRequest object's base.sha/head.sha.
        """
        with (
            patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"}),
            patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_api_rate_limit,
            patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_repo_api,
            patch("webhook_server.utils.helpers.get_apis_and_tokes_from_config") as mock_get_apis,
            patch("webhook_server.libs.config.Config.repository_local_data") as mock_repo_local_data,
            patch("webhook_server.libs.github_api.GithubWebhook.get_api_users", return_value=()),
        ):
            mock_api = Mock()
            mock_api.rate_limiting = [100, 5000]
            mock_user = Mock()
            mock_user.login = "test-user"
            mock_api.get_user.return_value = mock_user
            mock_api_rate_limit.return_value = (mock_api, "TOKEN", TokenProbe(login="USER", remaining=5000, limit=5000))
            mock_repo_api.return_value = Mock()
            mock_get_apis.return_value = []
            mock_repo_local_data.return_value = {}

            headers = Headers({"X-GitHub-Event": "issue_comment"})
            webhook = GithubWebhook(hook_data=issue_comment_payload, headers=headers, logger=Mock())

            mock_pr = Mock()
            mock_pr.draft = False
            mock_pr.user.login = "testuser"
            # These API values SHOULD be used (no payload values for issue_comment)
            mock_pr.base.ref = "api-base-ref-fallback"
            mock_pr.base.sha = "api-base-sha-fallback"
            mock_pr.head.sha = "api-head-sha-fallback"
            mock_commit = Mock()
            mock_pr.get_commits.return_value = [mock_commit]

            with (
                patch.object(webhook, "get_pull_request", return_value=mock_pr),
                patch.object(webhook, "_clone_repository", new=AsyncMock(return_value=None)),
                patch.object(OwnersFileHandler, "initialize", new=AsyncMock(return_value=None)),
                patch(
                    "webhook_server.libs.handlers.issue_comment_handler.IssueCommentHandler.process_comment_webhook_data",
                    new=AsyncMock(return_value=None),
                ),
            ):
                await webhook.process()

                # Verify SHAs and base ref came from API fallback (no payload values for issue_comment)
                assert webhook.pr_base_sha == "api-base-sha-fallback"
                assert webhook.pr_head_sha == "api-head-sha-fallback"
                assert webhook.pr_base_ref == "api-base-ref-fallback"
                assert webhook.pull_request is mock_pr

    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    @patch("webhook_server.libs.github_api.get_repository_github_app_api")
    @patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit")
    @patch("webhook_server.utils.helpers.get_apis_and_tokes_from_config")
    @patch("webhook_server.libs.config.Config.repository_local_data")
    @patch("webhook_server.libs.github_api.GithubWebhook.get_api_users", return_value=())
    async def test_process_unsupported_event(
        self,
        mock_auto_verified_prop: Mock,
        mock_repo_local_data: Mock,
        mock_get_apis: Mock,
        mock_api_rate_limit: Mock,
        mock_repo_api: Mock,
        pull_request_payload: dict[str, Any],
    ) -> None:
        """Test processing of unsupported event types."""
        # Mock GitHub API to prevent network calls
        mock_api = Mock()
        mock_api.rate_limiting = [100, 5000]
        mock_user = Mock()
        mock_user.login = "test-user"
        mock_api.get_user.return_value = mock_user

        mock_api_rate_limit.return_value = (mock_api, "TOKEN", TokenProbe(login="USER", remaining=5000, limit=5000))
        mock_repo_api.return_value = Mock()
        mock_get_apis.return_value = []  # Return empty list to skip the problematic property code
        mock_repo_local_data.return_value = {}

        headers = Headers({"X-GitHub-Event": "unsupported_event"})
        webhook = GithubWebhook(hook_data=pull_request_payload, headers=headers, logger=Mock())

        # Should not raise an exception, just skip processing
        await webhook.process()

    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    @patch("webhook_server.libs.github_api.get_github_repo_api")
    @patch("webhook_server.libs.github_api.get_repository_github_app_api")
    @patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit")
    @patch("webhook_server.utils.helpers.get_apis_and_tokes_from_config")
    @patch("webhook_server.libs.config.Config.repository_local_data")
    @patch("webhook_server.libs.github_api.GithubWebhook.get_api_users", return_value=[])
    @patch("webhook_server.libs.github_api.get_github_app_slug", return_value="manage-repositories-app")
    async def test_process_initializes_app_bot_login_from_slug(
        self,
        mock_get_slug: Mock,
        mock_auto_verified_prop: Mock,
        mock_repo_local_data: Mock,
        mock_get_apis: Mock,
        mock_api_rate_limit: Mock,
        mock_repo_github_app_api: Mock,
        mock_repo_api: Mock,
        pull_request_payload: dict[str, Any],
    ) -> None:
        """Test app_bot_login is initialized from get_github_app_slug."""
        mock_api = Mock()
        mock_api.rate_limiting = [100, 5000]
        mock_user = Mock()
        mock_user.login = "test-user"
        mock_api.get_user.return_value = mock_user

        mock_api_rate_limit.return_value = (mock_api, "TOKEN", TokenProbe(login="USER", remaining=5000, limit=5000))
        mock_repo_api.return_value = Mock()
        mock_repo_github_app_api.return_value = Mock()
        mock_get_apis.return_value = []
        mock_repo_local_data.return_value = {}

        headers = Headers({"X-GitHub-Event": "unsupported_event"})
        webhook = GithubWebhook(hook_data=pull_request_payload, headers=headers, logger=Mock())
        webhook.app_bot_login = ""

        await webhook.process()
        assert webhook.app_bot_login == "manage-repositories-app[bot]"
        mock_api.get_user.assert_not_called()

    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    @patch("webhook_server.libs.github_api.get_github_repo_api")
    @patch("webhook_server.libs.github_api.get_repository_github_app_api")
    @patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit")
    @patch("webhook_server.utils.helpers.get_apis_and_tokes_from_config")
    @patch("webhook_server.libs.config.Config.repository_local_data")
    @patch("webhook_server.libs.github_api.GithubWebhook.get_api_users", return_value=[])
    @patch("webhook_server.libs.github_api.get_github_app_slug", return_value="other-app")
    async def test_process_app_bot_login_skips_when_already_set(
        self,
        mock_get_slug: Mock,
        mock_auto_verified_prop: Mock,
        mock_repo_local_data: Mock,
        mock_get_apis: Mock,
        mock_api_rate_limit: Mock,
        mock_repo_github_app_api: Mock,
        mock_repo_api: Mock,
        pull_request_payload: dict[str, Any],
    ) -> None:
        """Test app_bot_login is not overwritten when already set."""
        mock_api = Mock()
        mock_api.rate_limiting = [100, 5000]
        mock_user = Mock()
        mock_user.login = "test-user"
        mock_api.get_user.return_value = mock_user

        mock_api_rate_limit.return_value = (mock_api, "TOKEN", TokenProbe(login="USER", remaining=5000, limit=5000))
        mock_repo_api.return_value = Mock()
        mock_repo_github_app_api.return_value = Mock()
        mock_get_apis.return_value = []
        mock_repo_local_data.return_value = {}

        headers = Headers({"X-GitHub-Event": "unsupported_event"})
        webhook = GithubWebhook(hook_data=pull_request_payload, headers=headers, logger=Mock())
        webhook.app_bot_login = "existing-app[bot]"

        await webhook.process()
        assert webhook.app_bot_login == "existing-app[bot]"
        mock_get_slug.assert_not_called()
        mock_api.get_user.assert_not_called()

    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    @patch("webhook_server.libs.github_api.get_github_repo_api")
    @patch("webhook_server.libs.github_api.get_repository_github_app_api")
    @patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit")
    @patch("webhook_server.utils.helpers.get_apis_and_tokes_from_config")
    @patch("webhook_server.libs.config.Config.repository_local_data")
    @patch("webhook_server.libs.github_api.GithubWebhook.get_api_users", return_value=[])
    @patch("webhook_server.libs.github_api.get_github_app_slug", side_effect=Exception("PEM not found"))
    async def test_process_app_bot_login_handles_slug_failure(
        self,
        mock_get_slug: Mock,
        mock_auto_verified_prop: Mock,
        mock_repo_local_data: Mock,
        mock_get_apis: Mock,
        mock_api_rate_limit: Mock,
        mock_repo_github_app_api: Mock,
        mock_repo_api: Mock,
        pull_request_payload: dict[str, Any],
    ) -> None:
        """Test app_bot_login handles slug retrieval failure gracefully."""
        mock_api = Mock()
        mock_api.rate_limiting = [100, 5000]
        mock_user = Mock()
        mock_user.login = "test-user"
        mock_api.get_user.return_value = mock_user

        mock_api_rate_limit.return_value = (mock_api, "TOKEN", TokenProbe(login="USER", remaining=5000, limit=5000))
        mock_repo_api.return_value = Mock()
        mock_repo_github_app_api.return_value = Mock()
        mock_get_apis.return_value = []
        mock_repo_local_data.return_value = {}

        headers = Headers({"X-GitHub-Event": "unsupported_event"})
        mock_logger = Mock()
        webhook = GithubWebhook(hook_data=pull_request_payload, headers=headers, logger=mock_logger)
        webhook.app_bot_login = ""

        await webhook.process()
        assert webhook.app_bot_login == ""
        mock_logger.exception.assert_called_once()
        mock_api.get_user.assert_not_called()

    @patch("webhook_server.libs.github_api.get_repository_github_app_api")
    @patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit")
    @patch("webhook_server.libs.github_api.get_github_repo_api")
    @patch("webhook_server.libs.github_api.get_repository_github_app_api")
    @patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix")
    @patch("webhook_server.libs.github_api.get_apis_and_tokes_from_config")
    def test_event_filtering_by_configuration(
        self,
        mock_get_apis,
        mock_color,
        mock_get_app_api,
        mock_get_repo_api,
        mock_get_api,
        mock_config,
        minimal_hook_data,
        minimal_headers,
        logger,
    ) -> None:
        """Test that events are filtered based on repository configuration."""
        # Mock GitHub API to prevent network calls
        mock_config.return_value.repository = True
        mock_config.return_value.repository_local_data.return_value = {}
        mock_get_api.return_value = (Mock(), "token", TokenProbe(login="apiuser", remaining=5000, limit=5000))
        mock_get_repo_api.return_value = Mock()
        mock_get_app_api.return_value = Mock()
        mock_color.return_value = "test-repo"
        mock_get_apis.return_value = []  # Return empty list to skip the problematic property code

        webhook = GithubWebhook(hook_data=minimal_hook_data, headers=minimal_headers, logger=Mock())

        # The test config includes pull_request in events list, so should be processed
        assert webhook.repository_name == "test-repo"

    @patch("webhook_server.libs.github_api.get_repository_github_app_api")
    @patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit")
    @patch("webhook_server.libs.github_api.get_github_repo_api")
    @patch("webhook_server.libs.github_api.get_repository_github_app_api")
    @patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix")
    @patch("webhook_server.libs.github_api.get_apis_and_tokes_from_config")
    def test_webhook_data_extraction(
        self,
        mock_get_apis,
        mock_color,
        mock_get_app_api,
        mock_get_repo_api,
        mock_get_api,
        mock_config,
        minimal_hook_data,
        minimal_headers,
        logger,
    ) -> None:
        """Test that webhook data is properly extracted."""
        # Mock GitHub API to prevent network calls
        mock_config.return_value.repository = True
        mock_config.return_value.repository_local_data.return_value = {}
        mock_get_api.return_value = (Mock(), "token", TokenProbe(login="apiuser", remaining=5000, limit=5000))
        mock_get_repo_api.return_value = Mock()
        mock_get_app_api.return_value = Mock()
        mock_color.return_value = "test-repo"
        mock_get_apis.return_value = []  # Return empty list to skip the problematic property code

        webhook = GithubWebhook(hook_data=minimal_hook_data, headers=minimal_headers, logger=Mock())

        # Verify data extraction
        assert webhook.repository_name == "test-repo"
        assert webhook.repository_full_name == "org/test-repo"
        assert webhook.github_event == "pull_request"
        assert webhook.x_github_delivery == "abc"

    @patch("webhook_server.libs.github_api.get_repository_github_app_api")
    @patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit")
    @patch("webhook_server.libs.github_api.get_github_repo_api")
    @patch("webhook_server.libs.github_api.get_repository_github_app_api")
    @patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix")
    @patch("webhook_server.libs.github_api.get_apis_and_tokes_from_config")
    def test_api_rate_limit_selection(
        self,
        mock_get_apis,
        mock_color,
        mock_get_app_api,
        mock_get_repo_api,
        mock_get_api,
        mock_config,
        minimal_hook_data,
        minimal_headers,
        logger,
    ) -> None:
        """Test that API with highest rate limit is selected."""
        # Mock GitHub API to prevent network calls
        mock_config.return_value.repository = True
        mock_config.return_value.repository_local_data.return_value = {}
        mock_get_api.return_value = (Mock(), "token", TokenProbe(login="apiuser", remaining=5000, limit=5000))
        mock_get_repo_api.return_value = Mock()
        mock_get_app_api.return_value = Mock()
        mock_color.return_value = "test-repo"
        mock_get_apis.return_value = []  # Return empty list to skip the problematic property code

        webhook = GithubWebhook(hook_data=minimal_hook_data, headers=minimal_headers, logger=Mock())

        # Verify API selection
        assert webhook.api_user == "apiuser"
        assert webhook.token == "token"

    @patch("webhook_server.libs.github_api.Config")
    @patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit")
    @patch("webhook_server.libs.github_api.get_github_repo_api")
    @patch("webhook_server.libs.github_api.get_repository_github_app_api")
    @patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix")
    @patch("webhook_server.libs.github_api.get_apis_and_tokes_from_config")
    def test_repository_api_initialization(
        self,
        mock_get_apis,
        mock_color,
        mock_get_app_api,
        mock_get_repo_api,
        mock_get_api,
        mock_config,
        minimal_hook_data,
        minimal_headers,
        logger,
    ) -> None:
        """Test that repository API is properly initialized."""
        # Mock GitHub API to prevent network calls
        mock_config.return_value.repository = True
        mock_config.return_value.repository_local_data.return_value = {}
        mock_get_api.return_value = (Mock(), "token", TokenProbe(login="apiuser", remaining=5000, limit=5000))
        mock_get_repo_api.return_value = Mock()
        mock_get_app_api.return_value = Mock()
        mock_color.return_value = "test-repo"
        mock_get_apis.return_value = []  # Return empty list to skip the problematic property code

        webhook = GithubWebhook(hook_data=minimal_hook_data, headers=minimal_headers, logger=Mock())

        # Should be called twice: once for main repo, once for github app repo
        assert mock_get_repo_api.call_count == 2
        assert webhook.repository_by_github_app == mock_get_repo_api.return_value

    @patch("webhook_server.libs.github_api.Config")
    @patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit")
    @patch("webhook_server.libs.github_api.get_github_repo_api")
    @patch("webhook_server.libs.github_api.get_repository_github_app_api")
    @patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix")
    @patch("webhook_server.libs.github_api.get_apis_and_tokes_from_config")
    def test_init_failed_repository_objects(
        self,
        mock_get_apis,
        mock_color,
        mock_get_app_api,
        mock_get_repo_api,
        mock_get_api,
        mock_config,
        minimal_hook_data,
        minimal_headers,
        logger,
    ) -> None:
        """Test initialization when both repository objects fail to be created."""
        mock_config.return_value.repository = True
        mock_config.return_value.repository_local_data.return_value = {}
        mock_get_api.return_value = (Mock(), "token", TokenProbe(login="apiuser", remaining=5000, limit=5000))
        mock_get_repo_api.return_value = None
        mock_get_app_api.return_value = None
        mock_color.return_value = "test-repo"
        mock_get_apis.return_value = []  # Return empty list to skip the problematic property code
        gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)
        # Should have repository attribute but not repository_by_github_app
        assert gh.repository is None
        assert not hasattr(gh, "repository_by_github_app")

    @pytest.mark.asyncio
    @patch("webhook_server.libs.github_api.Config")
    @patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit")
    @patch("webhook_server.libs.github_api.get_github_repo_api")
    @patch("webhook_server.libs.github_api.get_repository_github_app_api")
    @patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix")
    @patch("webhook_server.libs.github_api.get_apis_and_tokes_from_config")
    async def test_get_api_users(
        self,
        mock_get_apis,
        mock_color,
        mock_get_app_api,
        mock_get_repo_api,
        mock_get_api,
        mock_config,
        minimal_hook_data,
        minimal_headers,
        logger,
    ) -> None:
        """Test the get_api_users method."""
        mock_config.return_value.repository = True
        mock_config.return_value.repository_local_data.return_value = {}
        mock_get_api.return_value = (Mock(), "token", TokenProbe(login="apiuser", remaining=5000, limit=5000))
        mock_get_repo_api.return_value = Mock()
        mock_get_app_api.return_value = Mock()
        mock_color.return_value = "test-repo"

        def get_value_side_effect(value, *args, **kwargs):
            if value == "auto-verified-and-merged-users":
                return []
            if value == "container":
                return {}
            if value == "can-be-merged-required-labels":
                return []
            if value == "set-auto-merge-prs":
                return []
            if value == "minimum-lgtm":
                return 0
            if value == "create-issue-for-new-pr":
                return True
            if value == "pypi":
                return {}
            if value == "tox":
                return {}
            if value == "slack-webhook-url":
                return ""
            if value == "conventional-title":
                return ""
            if value == "tox-python-version":
                return ""
            if value == "verified-job":
                return True
            if value == "pre-commit":
                return False
            if value == "github-app-id":
                return ""
            if value == "custom-check-runs":
                return []
            return None

        mock_config.return_value.get_value.side_effect = get_value_side_effect
        # Use a valid rate limit (not 60)
        mock_api = Mock()
        mock_api.rate_limiting = [5000, 5000]  # Valid rate limit
        mock_user = Mock()
        mock_user.login = "test-user"
        mock_api.get_user.return_value = mock_user
        mock_get_apis.return_value = [(mock_api, TEST_GITHUB_TOKEN)]
        gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)
        api_users = await gh.get_api_users()
        gh.auto_verified_and_merged_users.extend(user for user in api_users if user is not None)
        assert "test-user" in gh.auto_verified_and_merged_users

    @patch("webhook_server.libs.github_api.get_apis_and_tokes_from_config")
    @patch("webhook_server.libs.github_api.get_repository_github_app_api")
    @patch("webhook_server.libs.github_api.get_github_repo_api")
    @patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit")
    @patch("webhook_server.libs.github_api.Config")
    def test_prepare_log_prefix_with_color_file(
        self,
        mock_config,
        mock_get_api,
        mock_get_repo_api,
        mock_get_app_api,
        mock_get_apis,
        minimal_hook_data,
        minimal_headers,
        logger,
    ) -> None:
        """Test prepare_log_prefix with repository color functionality."""
        with tempfile.TemporaryDirectory() as temp_dir:
            mock_config.return_value.repository = True
            mock_config.return_value.repository_local_data.return_value = {}
            mock_config.return_value.data_dir = temp_dir

            mock_get_api.return_value = (Mock(), "token", TokenProbe(login="apiuser", remaining=5000, limit=5000))
            mock_get_repo_api.return_value = Mock()
            mock_get_app_api.return_value = Mock()

            # Create proper mock API objects
            mock_api1 = Mock()
            mock_api1.rate_limiting = [0, 5000]
            mock_api1.get_user.return_value.login = "user1"
            mock_api2 = Mock()
            mock_api2.rate_limiting = [0, 5000]
            mock_api2.get_user.return_value.login = "user2"
            mock_get_apis.return_value = [(mock_api1, "token1"), (mock_api2, "token2")]

            # Use a minimal_hook_data with repo name matching the test
            hook_data = {"repository": {"name": "test-repo", "full_name": "test-repo"}}
            webhook = GithubWebhook(hook_data, minimal_headers, logger)
            result = webhook.prepare_log_prefix()
            # Call again to ensure file is read after being created
            result2 = webhook.prepare_log_prefix()

            # Check that a color file was created
            color_file = os.path.join(temp_dir, "log-colors.json")
            assert os.path.exists(color_file)
            assert result is not None
            assert result2 is not None

    @pytest.mark.asyncio
    async def test_process_check_run_event(self) -> None:
        """Test processing check run event."""
        logger = Mock()
        check_run_data = {
            "action": "completed",
            "repository": {"name": "test-repo", "full_name": "org/test-repo"},
            "check_run": {"name": "test-check", "head_sha": "abc123", "status": "completed", "conclusion": "success"},
        }
        headers = Headers({"X-GitHub-Event": "check_run", "X-GitHub-Delivery": "abc"})

        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("webhook_server.libs.github_api.Config") as mock_config:
                mock_config.return_value.repository = True
                mock_config.return_value.repository_local_data.return_value = {}
                mock_config.return_value.data_dir = temp_dir

                with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                    mock_get_api.return_value = (
                        Mock(),
                        "token",
                        TokenProbe(login="apiuser", remaining=5000, limit=5000),
                    )

                    # Mock repository and get_pulls to return a PR with matching head.sha
                    mock_repo = Mock()
                    mock_repo.get_git_tree.return_value.tree = []
                    mock_pr = Mock()
                    mock_pr.head.sha = "abc123"
                    mock_pr.title = "Test PR"
                    mock_pr.number = 42
                    mock_pr.draft = False
                    mock_pr.user.login = "testuser"
                    mock_pr.base.ref = "main"
                    mock_pr.get_commits.return_value = [Mock()]
                    mock_pr.get_files.return_value = []
                    mock_repo.get_pulls.return_value = [mock_pr]
                    mock_repo.get_pull.return_value = mock_pr
                    with patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api:
                        mock_get_repo_api.return_value = mock_repo

                        with patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api:
                            mock_get_app_api.return_value = Mock()

                            with patch(
                                "webhook_server.libs.github_api.get_apis_and_tokes_from_config"
                            ) as mock_get_apis:
                                # Create proper mock API objects
                                mock_api1 = Mock()
                                mock_api1.rate_limiting = [0, 5000]
                                mock_api1.get_user.return_value.login = "user1"
                                mock_api2 = Mock()
                                mock_api2.rate_limiting = [0, 5000]
                                mock_api2.get_user.return_value.login = "user2"
                                mock_get_apis.return_value = [(mock_api1, "token1"), (mock_api2, "token2")]

                                with (
                                    patch("webhook_server.libs.github_api.CheckRunHandler") as mock_check_handler,
                                    patch("webhook_server.libs.github_api.PullRequestHandler") as mock_pr_handler,
                                    patch(
                                        "webhook_server.libs.github_api.is_stale_for_pr",
                                        new_callable=AsyncMock,
                                        return_value=False,
                                    ),
                                    patch("webhook_server.libs.github_api._merge_check_debouncer") as mock_debouncer,
                                ):
                                    mock_check_handler.return_value.process_pull_request_check_run_webhook_data = (
                                        AsyncMock(return_value=True)
                                    )
                                    mock_pr_handler.return_value.check_if_can_be_merged = AsyncMock(return_value=None)

                                    async def immediate_schedule(
                                        repo_full_name: str,
                                        pr_number: int,
                                        callback: Callable[[], Awaitable[None]],
                                        logger: logging.Logger,
                                        log_prefix: str,
                                    ) -> None:
                                        await callback()

                                    mock_debouncer.schedule = AsyncMock(side_effect=immediate_schedule)

                                    webhook = GithubWebhook(check_run_data, headers, logger)
                                    with (
                                        patch.object(webhook, "_clone_repository", new=AsyncMock(return_value=None)),
                                        patch.object(
                                            OwnersFileHandler,
                                            "initialize",
                                            new=AsyncMock(return_value=None),
                                        ),
                                    ):
                                        await webhook.process()

                                    mock_check_handler.return_value.process_pull_request_check_run_webhook_data.assert_awaited_once()
                                    mock_pr_handler.return_value.check_if_can_be_merged.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_process_check_run_stale_skips_processing(self) -> None:
        """Test that stale check_run events are skipped before cloning."""
        logger = Mock()
        check_run_data = {
            "action": "completed",
            "repository": {"name": "test-repo", "full_name": "org/test-repo"},
            "check_run": {
                "name": "test-check",
                "head_sha": "old_sha_0000000000000000000000000000000000",
                "status": "completed",
                "conclusion": "success",
            },
        }
        headers = Headers({"X-GitHub-Event": "check_run", "X-GitHub-Delivery": "abc"})

        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("webhook_server.libs.github_api.Config") as mock_config:
                mock_config.return_value.repository = True
                mock_config.return_value.repository_local_data.return_value = {}
                mock_config.return_value.data_dir = temp_dir

                with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                    mock_get_api.return_value = (
                        Mock(),
                        "token",
                        TokenProbe(login="apiuser", remaining=5000, limit=5000),
                    )

                    mock_repo = Mock()
                    mock_repo.get_git_tree.return_value.tree = []
                    mock_pr = Mock()
                    mock_pr.head.sha = "new_sha_0000000000000000000000000000000000"
                    mock_pr.title = "Test PR"
                    mock_pr.number = 42
                    mock_pr.draft = False
                    mock_pr.user.login = "testuser"
                    mock_pr.base.ref = "main"
                    mock_pr.get_commits.return_value = [Mock()]
                    mock_pr.get_files.return_value = []
                    mock_repo.get_pulls.return_value = [mock_pr]
                    mock_repo.get_pull.return_value = mock_pr
                    with patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api:
                        mock_get_repo_api.return_value = mock_repo

                        with patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api:
                            mock_get_app_api.return_value = Mock()

                            with patch(
                                "webhook_server.libs.github_api.get_apis_and_tokes_from_config"
                            ) as mock_get_apis:
                                mock_api1 = Mock()
                                mock_api1.rate_limiting = [0, 5000]
                                mock_api1.get_user.return_value.login = "user1"
                                mock_get_apis.return_value = [(mock_api1, "token1")]

                                with (
                                    patch(
                                        "webhook_server.libs.github_api.is_stale_for_pr",
                                        new_callable=AsyncMock,
                                        return_value=True,
                                    ),
                                    patch("webhook_server.libs.github_api.CheckRunHandler") as mock_check_handler,
                                ):
                                    webhook = GithubWebhook(check_run_data, headers, logger)
                                    with (
                                        patch.object(
                                            webhook, "_clone_repository", new=AsyncMock(return_value=None)
                                        ) as mock_clone,
                                        patch.object(
                                            webhook,
                                            "get_pull_request",
                                            new=AsyncMock(return_value=mock_pr),
                                        ),
                                    ):
                                        await webhook.process()

                                    # Clone should NOT be called for stale events
                                    mock_clone.assert_not_called()
                                    # Handler should NOT be called
                                    mock_check_handler.return_value.process_pull_request_check_run_webhook_data.assert_not_called()

    @pytest.mark.asyncio
    async def test_process_synchronize_stale_skips_clone(self) -> None:
        """Test that stale synchronize events are skipped before cloning."""
        logger = Mock()
        sync_data = {
            "action": "synchronize",
            "before": "old_before_sha_0000000000000000000000000000",
            "after": "old_after_sha_00000000000000000000000000000",
            "repository": {"name": "test-repo", "full_name": "org/test-repo"},
            "pull_request": {
                "number": 42,
                "title": "Test PR",
                "user": {"login": "testuser"},
                "base": {"ref": "main", "sha": "base123"},
                "head": {"sha": "old_after_sha_00000000000000000000000000000"},
            },
        }
        headers = Headers({"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": "abc"})

        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("webhook_server.libs.github_api.Config") as mock_config:
                mock_config.return_value.repository = True
                mock_config.return_value.repository_local_data.return_value = {}
                mock_config.return_value.data_dir = temp_dir

                with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                    mock_get_api.return_value = (
                        Mock(),
                        "token",
                        TokenProbe(login="apiuser", remaining=5000, limit=5000),
                    )

                    mock_repo = Mock()
                    mock_repo.get_git_tree.return_value.tree = []
                    mock_pr = Mock()
                    mock_pr.head.sha = "new_sha_0000000000000000000000000000000000"
                    mock_pr.title = "Test PR"
                    mock_pr.number = 42
                    mock_pr.draft = False
                    mock_pr.user.login = "testuser"
                    mock_pr.base.ref = "main"
                    mock_pr.base.sha = "base123"
                    mock_pr.get_commits.return_value = [Mock()]
                    mock_pr.get_files.return_value = []
                    mock_repo.get_pull.return_value = mock_pr
                    with patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api:
                        mock_get_repo_api.return_value = mock_repo

                        with patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api:
                            mock_get_app_api.return_value = Mock()

                            with patch(
                                "webhook_server.libs.github_api.get_apis_and_tokes_from_config"
                            ) as mock_get_apis:
                                mock_api1 = Mock()
                                mock_api1.rate_limiting = [0, 5000]
                                mock_api1.get_user.return_value.login = "user1"
                                mock_get_apis.return_value = [(mock_api1, "token1")]

                                with (
                                    patch(
                                        "webhook_server.libs.github_api.is_stale_for_pr",
                                        new_callable=AsyncMock,
                                        return_value=True,
                                    ),
                                    patch("webhook_server.libs.github_api.PullRequestHandler") as mock_pr_handler,
                                ):
                                    webhook = GithubWebhook(sync_data, headers, logger)
                                    with (
                                        patch.object(
                                            webhook, "_clone_repository", new=AsyncMock(return_value=None)
                                        ) as mock_clone,
                                        patch.object(
                                            webhook,
                                            "get_pull_request",
                                            new=AsyncMock(return_value=mock_pr),
                                        ),
                                    ):
                                        await webhook.process()

                                    # Clone should NOT be called for stale synchronize
                                    mock_clone.assert_not_called()
                                    # PR handler should NOT be called
                                    mock_pr_handler.assert_not_called()

    @pytest.mark.asyncio
    async def test_process_status_stale_skips_processing(self) -> None:
        """Test that stale status events are skipped before merge check."""
        logger = Mock()
        status_data = {
            "state": "success",
            "context": "pre-commit.ci",
            "sha": "old_sha_0000000000000000000000000000000000",
            "repository": {"name": "test-repo", "full_name": "org/test-repo"},
        }
        headers = Headers({"X-GitHub-Event": "status", "X-GitHub-Delivery": "abc"})

        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("webhook_server.libs.github_api.Config") as mock_config:
                mock_config.return_value.repository = True
                mock_config.return_value.repository_local_data.return_value = {}
                mock_config.return_value.data_dir = temp_dir

                with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                    mock_get_api.return_value = (
                        Mock(),
                        "token",
                        TokenProbe(login="apiuser", remaining=5000, limit=5000),
                    )

                    mock_repo = Mock()
                    mock_repo.get_git_tree.return_value.tree = []
                    mock_pr = Mock()
                    mock_pr.head.sha = "new_sha_0000000000000000000000000000000000"
                    mock_pr.title = "Test PR"
                    mock_pr.number = 42
                    mock_pr.draft = False
                    mock_pr.user.login = "testuser"
                    mock_pr.base.ref = "main"
                    mock_pr.get_commits.return_value = [Mock()]
                    mock_pr.get_files.return_value = []
                    mock_repo.get_pulls.return_value = [mock_pr]
                    with patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api:
                        mock_get_repo_api.return_value = mock_repo

                        with patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api:
                            mock_get_app_api.return_value = Mock()

                            with patch(
                                "webhook_server.libs.github_api.get_apis_and_tokes_from_config"
                            ) as mock_get_apis:
                                mock_api1 = Mock()
                                mock_api1.rate_limiting = [0, 5000]
                                mock_api1.get_user.return_value.login = "user1"
                                mock_get_apis.return_value = [(mock_api1, "token1")]

                                with (
                                    patch(
                                        "webhook_server.libs.github_api.is_stale_for_pr",
                                        new_callable=AsyncMock,
                                        return_value=True,
                                    ),
                                    patch.object(
                                        GithubWebhook, "_clone_repository", new_callable=AsyncMock
                                    ) as mock_clone,
                                ):
                                    webhook = GithubWebhook(status_data, headers, logger)
                                    with patch.object(
                                        webhook,
                                        "get_api_users",
                                        new_callable=AsyncMock,
                                        return_value=(),
                                    ):
                                        with patch.object(
                                            webhook,
                                            "get_pull_request",
                                            new_callable=AsyncMock,
                                        ) as mock_get_pr:
                                            mock_get_pr.return_value = mock_pr
                                            await webhook.process()

                                    # Clone should NOT be called for stale status
                                    mock_clone.assert_not_called()

    @pytest.mark.asyncio
    async def test_get_pull_request_check_run_fast_path_match(self) -> None:
        """Test check_run fast-path finds PR via payload pull_requests array."""
        logger = Mock()
        check_run_data = {
            "repository": {"name": "test-repo", "full_name": "org/test-repo"},
            "check_run": {
                "name": "test-check",
                "head_sha": "abc123",  # pragma: allowlist secret
                "pull_requests": [{"number": 42}],
            },
        }
        headers = Headers({"X-GitHub-Event": "check_run", "X-GitHub-Delivery": "abc"})

        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("webhook_server.libs.github_api.Config") as mock_config:
                mock_config.return_value.repository = True
                mock_config.return_value.repository_local_data.return_value = {}
                mock_config.return_value.data_dir = temp_dir

                with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                    mock_get_api.return_value = (
                        Mock(),
                        "token",
                        TokenProbe(login="apiuser", remaining=5000, limit=5000),
                    )

                    mock_repo = Mock()
                    mock_pr = Mock()
                    mock_pr.head.sha = "abc123"  # pragma: allowlist secret
                    mock_pr.number = 42
                    mock_pr.title = "Test PR"
                    mock_repo.get_pull.return_value = mock_pr
                    # get_pulls should NOT be called (fast-path avoids it)
                    mock_repo.get_pulls = Mock(side_effect=AssertionError("should not be called"))

                    with patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api:
                        mock_get_repo_api.return_value = mock_repo

                        with patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api:
                            mock_get_app_api.return_value = Mock()

                            webhook = GithubWebhook(check_run_data, headers, logger)

                            async def _to_thread_inline(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
                                return fn(*args, **kwargs)

                            with patch("asyncio.to_thread", side_effect=_to_thread_inline):
                                result = await webhook.get_pull_request()

                            assert result == mock_pr
                            assert webhook._check_run_sha_verified is True
                            mock_repo.get_pull.assert_called_once_with(42)

    @pytest.mark.asyncio
    async def test_get_pull_request_check_run_fast_path_stale(self) -> None:
        """Test check_run fast-path returns None when SHA is stale."""
        logger = Mock()
        check_run_data = {
            "repository": {"name": "test-repo", "full_name": "org/test-repo"},
            "check_run": {
                "name": "test-check",
                "head_sha": "old_sha_0000000000000000000000000000000000",
                "pull_requests": [{"number": 42}],
            },
        }
        headers = Headers({"X-GitHub-Event": "check_run", "X-GitHub-Delivery": "abc"})

        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("webhook_server.libs.github_api.Config") as mock_config:
                mock_config.return_value.repository = True
                mock_config.return_value.repository_local_data.return_value = {}
                mock_config.return_value.data_dir = temp_dir

                with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                    mock_get_api.return_value = (
                        Mock(),
                        "token",
                        TokenProbe(login="apiuser", remaining=5000, limit=5000),
                    )

                    mock_repo = Mock()
                    mock_pr = Mock()
                    mock_pr.head.sha = "new_sha_0000000000000000000000000000000000"
                    mock_pr.number = 42
                    mock_repo.get_pull.return_value = mock_pr

                    with patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api:
                        mock_get_repo_api.return_value = mock_repo

                        with patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api:
                            mock_get_app_api.return_value = Mock()

                            webhook = GithubWebhook(check_run_data, headers, logger)

                            async def _to_thread_inline(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
                                return fn(*args, **kwargs)

                            with patch("asyncio.to_thread", side_effect=_to_thread_inline):
                                result = await webhook.get_pull_request()

                            # Should return None since SHA doesn't match
                            assert result is None
                            assert webhook._check_run_sha_verified is False

    @pytest.mark.asyncio
    async def test_get_pull_request_check_run_fast_path_fallback(self) -> None:
        """Test check_run fast-path falls back to slow path on exception."""
        logger = Mock()
        check_run_data = {
            "repository": {"name": "test-repo", "full_name": "org/test-repo"},
            "check_run": {
                "name": "test-check",
                "head_sha": "abc123",  # pragma: allowlist secret
                "pull_requests": [{"number": 99}],
            },
        }
        headers = Headers({"X-GitHub-Event": "check_run", "X-GitHub-Delivery": "abc"})

        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("webhook_server.libs.github_api.Config") as mock_config:
                mock_config.return_value.repository = True
                mock_config.return_value.repository_local_data.return_value = {}
                mock_config.return_value.data_dir = temp_dir

                with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                    mock_get_api.return_value = (
                        Mock(),
                        "token",
                        TokenProbe(login="apiuser", remaining=5000, limit=5000),
                    )

                    mock_repo = Mock()
                    # Fast-path get_pull raises exception
                    mock_repo.get_pull.side_effect = Exception("API error")
                    # Slow-path should find the PR
                    mock_pr = Mock()
                    mock_pr.head.sha = "abc123"  # pragma: allowlist secret
                    mock_pr.number = 42
                    mock_pr.title = "Test PR"
                    mock_repo.get_pulls.return_value = [mock_pr]

                    with patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api:
                        mock_get_repo_api.return_value = mock_repo

                        with patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api:
                            mock_get_app_api.return_value = Mock()

                            webhook = GithubWebhook(check_run_data, headers, logger)

                            async def _to_thread_inline(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
                                return fn(*args, **kwargs)

                            with patch("asyncio.to_thread", side_effect=_to_thread_inline):
                                result = await webhook.get_pull_request()

                            # Should fall back to slow path and find the PR
                            assert result == mock_pr
                            assert webhook._check_run_sha_verified is False

    @pytest.mark.asyncio
    async def test_recheck_merge_eligibility_debounced(self) -> None:
        """Test _recheck_merge_eligibility_debounced delegates to debouncer."""
        logger = Mock()
        hook_data = {
            "repository": {"name": "test-repo", "full_name": "org/test-repo"},
        }
        headers = Headers({"X-GitHub-Event": "status", "X-GitHub-Delivery": "abc"})

        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("webhook_server.libs.github_api.Config") as mock_config:
                mock_config.return_value.repository = True
                mock_config.return_value.repository_local_data.return_value = {}
                mock_config.return_value.data_dir = temp_dir

                with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                    mock_get_api.return_value = (
                        Mock(),
                        "token",
                        TokenProbe(login="apiuser", remaining=5000, limit=5000),
                    )

                    mock_repo = Mock()
                    with patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api:
                        mock_get_repo_api.return_value = mock_repo

                        with patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api:
                            mock_get_app_api.return_value = Mock()

                            with patch("webhook_server.libs.github_api._merge_check_debouncer") as mock_debouncer:

                                async def immediate_schedule(
                                    repo_full_name: str,
                                    pr_number: int,
                                    callback: Callable[[], Awaitable[None]],
                                    logger: logging.Logger,
                                    log_prefix: str,
                                ) -> None:
                                    await callback()

                                mock_debouncer.schedule = AsyncMock(side_effect=immediate_schedule)

                                webhook = GithubWebhook(hook_data, headers, logger)

                                mock_pr = Mock()
                                mock_pr.number = 42

                                with (
                                    patch.object(
                                        webhook, "_recheck_merge_eligibility", new=AsyncMock()
                                    ) as mock_recheck,
                                ):
                                    await webhook._recheck_merge_eligibility_debounced(mock_pr)

                                    mock_debouncer.schedule.assert_called_once()
                                    mock_recheck.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_process_check_run_no_pr_found(self) -> None:
        """Test check_run event when no PR is found (stale commit, no open PRs)."""
        logger = Mock()
        check_run_data = {
            "action": "completed",
            "repository": {"name": "test-repo", "full_name": "org/test-repo"},
            "check_run": {
                "name": "test-check",
                "head_sha": "orphan_sha_000000000000000000000000000000",
                "status": "completed",
                "conclusion": "success",
                "pull_requests": [],
            },
        }
        headers = Headers({"X-GitHub-Event": "check_run", "X-GitHub-Delivery": "abc"})

        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("webhook_server.libs.github_api.Config") as mock_config:
                mock_config.return_value.repository = True
                mock_config.return_value.repository_local_data.return_value = {}
                mock_config.return_value.data_dir = temp_dir

                with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                    mock_get_api.return_value = (
                        Mock(),
                        "token",
                        TokenProbe(login="apiuser", remaining=5000, limit=5000),
                    )

                    mock_repo = Mock()
                    mock_repo.get_git_tree.return_value.tree = []
                    # No open PRs
                    mock_repo.get_pulls.return_value = []

                    with patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api:
                        mock_get_repo_api.return_value = mock_repo

                        with patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api:
                            mock_get_app_api.return_value = Mock()

                            with patch(
                                "webhook_server.libs.github_api.get_apis_and_tokes_from_config"
                            ) as mock_get_apis:
                                mock_api1 = Mock()
                                mock_api1.rate_limiting = [0, 5000]
                                mock_api1.get_user.return_value.login = "user1"
                                mock_get_apis.return_value = [(mock_api1, "token1")]

                                webhook = GithubWebhook(check_run_data, headers, logger)
                                result = await webhook.process()

                                # Should log "No pull request found" and return None
                                assert result is None

    @pytest.mark.asyncio
    async def test_process_pull_request_review_event(self) -> None:
        """Test processing pull_request_review event reaches the handler."""
        logger = Mock()
        review_data = {
            "action": "submitted",
            "review": {
                "user": {"login": "reviewer1"},
                "state": "approved",
                "body": "LGTM",
            },
            "repository": {"name": "test-repo", "full_name": "org/test-repo"},
            "pull_request": {
                "number": 42,
                "title": "Test PR",
                "user": {"login": "testuser"},
                "base": {"ref": "main", "sha": "base123"},
                "head": {"sha": "head456"},
            },
        }
        headers = Headers({"X-GitHub-Event": "pull_request_review", "X-GitHub-Delivery": "abc"})

        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("webhook_server.libs.github_api.Config") as mock_config:
                mock_config.return_value.repository = True
                mock_config.return_value.repository_local_data.return_value = {}
                mock_config.return_value.data_dir = temp_dir

                with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                    mock_get_api.return_value = (
                        Mock(),
                        "token",
                        TokenProbe(login="apiuser", remaining=5000, limit=5000),
                    )

                    mock_repo = Mock()
                    mock_repo.get_git_tree.return_value.tree = []
                    mock_pr = Mock()
                    mock_pr.head.sha = "head456"
                    mock_pr.title = "Test PR"
                    mock_pr.number = 42
                    mock_pr.draft = False
                    mock_pr.user.login = "testuser"
                    mock_pr.base.ref = "main"
                    mock_pr.get_commits.return_value = [Mock()]
                    mock_pr.get_files.return_value = []
                    mock_repo.get_pull.return_value = mock_pr

                    with patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api:
                        mock_get_repo_api.return_value = mock_repo

                        with patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api:
                            mock_get_app_api.return_value = Mock()

                            with patch(
                                "webhook_server.libs.github_api.get_apis_and_tokes_from_config"
                            ) as mock_get_apis:
                                mock_api1 = Mock()
                                mock_api1.rate_limiting = [0, 5000]
                                mock_api1.get_user.return_value.login = "user1"
                                mock_get_apis.return_value = [(mock_api1, "token1")]

                                with patch(
                                    "webhook_server.libs.github_api.PullRequestReviewHandler"
                                ) as mock_review_handler:
                                    mock_review_handler.return_value.process_pull_request_review_webhook_data = (
                                        AsyncMock(return_value=None)
                                    )

                                    with patch(
                                        "webhook_server.libs.github_api.OwnersFileHandler"
                                    ) as mock_owners_handler:
                                        mock_owners_instance = Mock()
                                        mock_owners_instance.initialize = AsyncMock(return_value=mock_owners_instance)
                                        mock_owners_handler.return_value = mock_owners_instance

                                        webhook = GithubWebhook(review_data, headers, logger)

                                        with patch.object(
                                            webhook, "_clone_repository", new=AsyncMock(return_value=None)
                                        ):
                                            with patch.object(
                                                webhook,
                                                "get_pull_request",
                                                new=AsyncMock(return_value=mock_pr),
                                            ):
                                                result = await webhook.process()

                                        assert result is None
                                        mock_review_handler.return_value.process_pull_request_review_webhook_data.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("state", "should_recheck"),
        [
            ("success", True),
            ("pending", False),
            ("failure", True),
            ("error", True),
        ],
    )
    async def test_process_status_event(self, state: str, should_recheck: bool) -> None:
        """Test processing status event with various states."""
        logger = Mock()
        status_data = {
            "state": state,
            "context": "pre-commit.ci",
            "sha": "abc123",
            "repository": {"name": "test-repo", "full_name": "org/test-repo"},
        }
        headers = Headers({"X-GitHub-Event": "status", "X-GitHub-Delivery": "abc"})

        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("webhook_server.libs.github_api.Config") as mock_config:
                mock_config.return_value.repository = True
                mock_config.return_value.repository_local_data.return_value = {}
                mock_config.return_value.data_dir = temp_dir

                with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                    mock_get_api.return_value = (
                        Mock(),
                        "token",
                        TokenProbe(login="apiuser", remaining=5000, limit=5000),
                    )

                    mock_repo = Mock()
                    mock_repo.get_git_tree.return_value.tree = []
                    mock_pr = Mock()
                    mock_pr.head.sha = "abc123"
                    mock_pr.title = "Test PR"
                    mock_pr.number = 42
                    mock_pr.draft = False
                    mock_pr.user.login = "testuser"
                    mock_pr.base.ref = "main"
                    mock_pr.get_commits.return_value = [Mock()]
                    mock_pr.get_files.return_value = []
                    mock_repo.get_pulls.return_value = [mock_pr]
                    mock_repo.get_pull.return_value = mock_pr
                    with patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api:
                        mock_get_repo_api.return_value = mock_repo

                        with patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api:
                            mock_get_app_api.return_value = Mock()

                            with patch(
                                "webhook_server.libs.github_api.get_apis_and_tokes_from_config"
                            ) as mock_get_apis:
                                mock_api1 = Mock()
                                mock_api1.rate_limiting = [0, 5000]
                                mock_api1.get_user.return_value.login = "user1"
                                mock_get_apis.return_value = [(mock_api1, "token1")]

                                with (
                                    patch("webhook_server.libs.github_api.PullRequestHandler") as mock_pr_handler,
                                    patch(
                                        "webhook_server.libs.github_api.is_stale_for_pr",
                                        new_callable=AsyncMock,
                                        return_value=False,
                                    ),
                                ):
                                    mock_pr_handler.return_value.check_if_can_be_merged = AsyncMock(return_value=None)

                                    with patch(
                                        "webhook_server.libs.github_api.OwnersFileHandler"
                                    ) as mock_owners_handler:
                                        mock_owners_instance = Mock()
                                        mock_owners_instance.initialize = AsyncMock(return_value=mock_owners_instance)
                                        mock_owners_handler.return_value = mock_owners_instance

                                        with patch.object(
                                            GithubWebhook, "_clone_repository", new_callable=AsyncMock
                                        ) as mock_clone:
                                            webhook = GithubWebhook(status_data, headers, logger)
                                            webhook._recheck_merge_eligibility_debounced = (
                                                webhook._recheck_merge_eligibility
                                            )

                                            with patch.object(
                                                webhook,
                                                "get_api_users",
                                                new_callable=AsyncMock,
                                                return_value=(),
                                            ) as mock_add_api_users:
                                                with patch.object(
                                                    webhook,
                                                    "get_pull_request",
                                                    new_callable=AsyncMock,
                                                ) as mock_get_pr:
                                                    mock_get_pr.return_value = mock_pr
                                                    await webhook.process()

                                                    if should_recheck:
                                                        mock_add_api_users.assert_awaited_once()
                                                        mock_get_pr.assert_awaited()
                                                        mock_clone.assert_awaited_once()
                                                        mock_owners_instance.initialize.assert_awaited_once()
                                                        mock_pr_handler.assert_called_once_with(
                                                            github_webhook=webhook,
                                                            owners_file_handler=mock_owners_instance,
                                                        )
                                                        mock_pr_handler.return_value.check_if_can_be_merged.assert_awaited_once()
                                                    else:
                                                        mock_add_api_users.assert_not_awaited()
                                                        mock_get_pr.assert_not_awaited()
                                                        mock_clone.assert_not_awaited()
                                                        mock_owners_instance.initialize.assert_not_awaited()
                                                        mock_pr_handler.assert_not_called()
                                                        mock_pr_handler.return_value.check_if_can_be_merged.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_get_pull_request_from_status_sha(self) -> None:
        """Test status commit fast-path finds PR via commit.get_pulls()."""
        logger = Mock()
        status_data = {
            "state": "success",
            "context": "pre-commit.ci",
            "sha": "status-sha-123",
            "commit": {"sha": "status-sha-123"},  # Real payloads include this
            "repository": {"name": "test-repo", "full_name": "org/test-repo"},
        }
        headers = Headers({"X-GitHub-Event": "status", "X-GitHub-Delivery": "abc"})

        with patch("webhook_server.libs.github_api.Config") as mock_config:
            mock_config.return_value.repository = True
            mock_config.return_value.repository_local_data.return_value = {}

            with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                mock_get_api.return_value = (Mock(), "token", TokenProbe(login="apiuser", remaining=5000, limit=5000))

                with patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api:
                    mock_repo = Mock()
                    mock_pr = Mock()
                    mock_pr.state = "open"
                    mock_pr.head.sha = "status-sha-123"
                    mock_pr.title = "Test PR"
                    mock_pr.number = 42
                    # Open-PR scan should NOT be called (fast-path avoids it)
                    mock_repo.get_pulls = Mock(side_effect=AssertionError("should not be called"))

                    mock_commit = Mock()
                    mock_commit.get_pulls.return_value = [mock_pr]
                    mock_repo.get_commit.return_value = mock_commit

                    mock_get_repo_api.return_value = mock_repo

                    with patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api:
                        mock_get_app_api.return_value = Mock()

                        with patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix") as mock_color:
                            mock_color.return_value = "test-repo"

                            gh = GithubWebhook(status_data, headers, logger)

                            async def _to_thread_inline(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
                                return fn(*args, **kwargs)

                            with patch("asyncio.to_thread", side_effect=_to_thread_inline):
                                result = await gh.get_pull_request()

                            assert result == mock_pr
                            mock_repo.get_commit.assert_called_once_with("status-sha-123")
                            mock_commit.get_pulls.assert_called_once()

    @pytest.mark.asyncio
    async def test_get_pull_request_status_fast_path_stale(self) -> None:
        """Test status fast-path returns None when SHA is stale."""
        logger = Mock()
        status_data = {
            "state": "success",
            "context": "ci/test",
            "sha": "old_sha_0000000000000000000000000000000000",
            "repository": {"name": "test-repo", "full_name": "org/test-repo"},
        }
        headers = Headers({"X-GitHub-Event": "status", "X-GitHub-Delivery": "abc"})

        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("webhook_server.libs.github_api.Config") as mock_config:
                mock_config.return_value.repository = True
                mock_config.return_value.repository_local_data.return_value = {}
                mock_config.return_value.data_dir = temp_dir

                with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                    mock_get_api.return_value = (
                        Mock(),
                        "token",
                        TokenProbe(login="apiuser", remaining=5000, limit=5000),
                    )

                    mock_repo = Mock()
                    # Fast-path: commit.get_pulls() returns a PR with different HEAD
                    mock_commit = Mock()
                    mock_pr = Mock()
                    mock_pr.state = "open"
                    mock_pr.head.sha = "new_sha_0000000000000000000000000000000000"
                    mock_pr.number = 42
                    mock_commit.get_pulls.return_value = [mock_pr]
                    mock_repo.get_commit.return_value = mock_commit

                    with patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api:
                        mock_get_repo_api.return_value = mock_repo

                        with patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api:
                            mock_get_app_api.return_value = Mock()

                            async def _inline_thread(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
                                return fn(*args, **kwargs)

                            with patch("asyncio.to_thread", side_effect=_inline_thread):
                                webhook = GithubWebhook(status_data, headers, logger)
                                result = await webhook.get_pull_request()

                            # Stale — should return None
                            assert result is None

    @pytest.mark.asyncio
    async def test_get_pull_request_status_fast_path_no_open_prs(self) -> None:
        """Test status fast-path when commit has no open PRs."""
        logger = Mock()
        status_data = {
            "state": "success",
            "context": "ci/test",
            "sha": "abc123",  # pragma: allowlist secret
            "repository": {"name": "test-repo", "full_name": "org/test-repo"},
        }
        headers = Headers({"X-GitHub-Event": "status", "X-GitHub-Delivery": "abc"})

        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("webhook_server.libs.github_api.Config") as mock_config:
                mock_config.return_value.repository = True
                mock_config.return_value.repository_local_data.return_value = {}
                mock_config.return_value.data_dir = temp_dir

                with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                    mock_get_api.return_value = (
                        Mock(),
                        "token",
                        TokenProbe(login="apiuser", remaining=5000, limit=5000),
                    )

                    mock_repo = Mock()
                    mock_commit = Mock()
                    mock_commit.get_pulls.return_value = []
                    mock_repo.get_commit.return_value = mock_commit

                    with patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api:
                        mock_get_repo_api.return_value = mock_repo

                        with patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api:
                            mock_get_app_api.return_value = Mock()

                            async def _inline_thread(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
                                return fn(*args, **kwargs)

                            with patch("asyncio.to_thread", side_effect=_inline_thread):
                                webhook = GithubWebhook(status_data, headers, logger)
                                result = await webhook.get_pull_request()

                            # No open PRs found
                            assert result is None

    @pytest.mark.asyncio
    async def test_get_pull_request_status_fast_path_closed_pr_skipped(self) -> None:
        """Test status fast-path skips closed PRs."""
        logger = Mock()
        status_data = {
            "state": "success",
            "context": "ci/test",
            "sha": "abc123",  # pragma: allowlist secret
            "repository": {"name": "test-repo", "full_name": "org/test-repo"},
        }
        headers = Headers({"X-GitHub-Event": "status", "X-GitHub-Delivery": "abc"})

        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("webhook_server.libs.github_api.Config") as mock_config:
                mock_config.return_value.repository = True
                mock_config.return_value.repository_local_data.return_value = {}
                mock_config.return_value.data_dir = temp_dir

                with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                    mock_get_api.return_value = (
                        Mock(),
                        "token",
                        TokenProbe(login="apiuser", remaining=5000, limit=5000),
                    )

                    mock_repo = Mock()
                    mock_commit = Mock()
                    # One closed PR, one open PR with matching SHA
                    mock_closed_pr = Mock()
                    mock_closed_pr.state = "closed"
                    mock_open_pr = Mock()
                    mock_open_pr.state = "open"
                    mock_open_pr.head.sha = "abc123"  # pragma: allowlist secret
                    mock_open_pr.number = 42
                    mock_commit.get_pulls.return_value = [mock_closed_pr, mock_open_pr]
                    mock_repo.get_commit.return_value = mock_commit

                    with patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api:
                        mock_get_repo_api.return_value = mock_repo

                        with patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api:
                            mock_get_app_api.return_value = Mock()

                            async def _inline_thread(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
                                return fn(*args, **kwargs)

                            with patch("asyncio.to_thread", side_effect=_inline_thread):
                                webhook = GithubWebhook(status_data, headers, logger)
                                result = await webhook.get_pull_request()

                            # Should skip closed PR and return the open one
                            assert result == mock_open_pr

    @pytest.mark.asyncio
    async def test_get_pull_request_status_fallback_to_slow_path(self) -> None:
        """Test status falls back to slow path when fast-path raises exception."""
        logger = Mock()
        status_data = {
            "state": "success",
            "context": "ci/test",
            "sha": "abc123",  # pragma: allowlist secret
            "repository": {"name": "test-repo", "full_name": "org/test-repo"},
        }
        headers = Headers({"X-GitHub-Event": "status", "X-GitHub-Delivery": "abc"})

        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("webhook_server.libs.github_api.Config") as mock_config:
                mock_config.return_value.repository = True
                mock_config.return_value.repository_local_data.return_value = {}
                mock_config.return_value.data_dir = temp_dir

                with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                    mock_get_api.return_value = (
                        Mock(),
                        "token",
                        TokenProbe(login="apiuser", remaining=5000, limit=5000),
                    )

                    mock_repo = Mock()
                    # Fast-path fails
                    mock_repo.get_commit.side_effect = Exception("API error")
                    # Slow-path finds the PR
                    mock_pr = Mock()
                    mock_pr.head.sha = "abc123"  # pragma: allowlist secret
                    mock_pr.number = 42
                    mock_pr.title = "Test PR"
                    mock_repo.get_pulls.return_value = [mock_pr]

                    with patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api:
                        mock_get_repo_api.return_value = mock_repo

                        with patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api:
                            mock_get_app_api.return_value = Mock()

                            async def _inline_thread(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
                                return fn(*args, **kwargs)

                            with patch("asyncio.to_thread", side_effect=_inline_thread):
                                webhook = GithubWebhook(status_data, headers, logger)
                                result = await webhook.get_pull_request()

                            # Should fall back to slow path and find PR
                            assert result == mock_pr

    @pytest.mark.asyncio
    async def test_get_pull_request_by_number(
        self, minimal_hook_data: dict, minimal_headers: Headers, logger: Mock
    ) -> None:
        """Test getting pull request by number."""
        with patch("webhook_server.libs.github_api.Config") as mock_config:
            mock_config.return_value.repository = True
            mock_config.return_value.repository_local_data.return_value = {}

            with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                mock_get_api.return_value = (Mock(), "token", TokenProbe(login="apiuser", remaining=5000, limit=5000))

                with patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api:
                    mock_repo = Mock()
                    mock_get_repo_api.return_value = mock_repo

                    with patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api:
                        mock_get_app_api.return_value = Mock()

                        with patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix") as mock_color:
                            mock_color.return_value = "test-repo"

                            mock_pr = Mock()
                            mock_repo.get_pull.return_value = mock_pr

                            gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)
                            result = await gh.get_pull_request(number=123)
                            assert result == mock_pr
                            mock_repo.get_pull.assert_called_once_with(123)

    @pytest.mark.asyncio
    async def test_get_pull_request_github_exception(
        self, minimal_hook_data: dict, minimal_headers: Headers, logger: Mock
    ) -> None:
        """Test getting pull request with GithubException."""

        with patch("webhook_server.libs.github_api.Config") as mock_config:
            mock_config.return_value.repository = True
            mock_config.return_value.repository_local_data.return_value = {}

            with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                mock_get_api.return_value = (Mock(), "token", TokenProbe(login="apiuser", remaining=5000, limit=5000))

                with patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api:
                    mock_repo = Mock()
                    mock_get_repo_api.return_value = mock_repo

                    with patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api:
                        mock_get_app_api.return_value = Mock()

                        with patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix") as mock_color:
                            mock_color.return_value = "test-repo"

                            mock_repo.get_pull.side_effect = GithubException(404, "Not found")

                            gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)
                            result = await gh.get_pull_request()
                            assert result is None

    @pytest.mark.asyncio
    async def test_get_pull_request_by_commit_with_pulls(self, minimal_headers: Headers, logger: Mock) -> None:
        """Test getting pull request by commit with pulls."""
        commit_data = {
            "repository": {"name": "test-repo", "full_name": "my-org/test-repo"},
            "commit": {"sha": "abc123"},
        }

        with patch("webhook_server.libs.github_api.Config") as mock_config:
            mock_config.return_value.repository = True
            mock_config.return_value.repository_local_data.return_value = {}

            with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                mock_get_api.return_value = (Mock(), "token", TokenProbe(login="apiuser", remaining=5000, limit=5000))

                with patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api:
                    mock_repo = Mock()
                    mock_get_repo_api.return_value = mock_repo

                    with patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api:
                        mock_get_app_api.return_value = Mock()

                        with patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix") as mock_color:
                            mock_color.return_value = "test-repo"

                            mock_commit = Mock()
                            mock_repo.get_commit.return_value = mock_commit

                            mock_pr = Mock()
                            mock_commit.get_pulls.return_value = [mock_pr]

                            gh = GithubWebhook(commit_data, minimal_headers, logger)
                            result = await gh.get_pull_request()
                            assert result == mock_pr

    def test_container_repository_and_tag_with_tag(
        self, minimal_hook_data: dict, minimal_headers: Headers, logger: Mock
    ) -> None:
        """Test container_repository_and_tag with provided tag."""
        with patch("webhook_server.libs.github_api.Config") as mock_config:
            mock_config.return_value.repository = True
            mock_config.return_value.repository_local_data.return_value = {}

            with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                mock_get_api.return_value = (Mock(), "token", TokenProbe(login="apiuser", remaining=5000, limit=5000))

                with patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api:
                    mock_get_repo_api.return_value = Mock()

                    with patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api:
                        mock_get_app_api.return_value = Mock()

                        with patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix") as mock_color:
                            mock_color.return_value = "test-repo"

                            gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)
                            gh.container_repository = "test-repo"

                            result = gh.container_repository_and_tag(tag="v1.0.0")
                            assert result == "test-repo:v1.0.0"

    def test_container_repository_and_tag_with_pull_request(
        self, minimal_hook_data: dict, minimal_headers: Headers, logger: Mock
    ) -> None:
        """Test container_repository_and_tag with pull request."""
        with patch("webhook_server.libs.github_api.Config") as mock_config:
            mock_config.return_value.repository = True
            mock_config.return_value.repository_local_data.return_value = {}

            with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                mock_get_api.return_value = (Mock(), "token", TokenProbe(login="apiuser", remaining=5000, limit=5000))

                with patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api:
                    mock_get_repo_api.return_value = Mock()

                    with patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api:
                        mock_get_app_api.return_value = Mock()

                        with patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix") as mock_color:
                            mock_color.return_value = "test-repo"

                            gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)
                            gh.container_repository = "test-repo"

                            mock_pr = Mock()
                            mock_pr.number = 123

                            result = gh.container_repository_and_tag(pull_request=mock_pr)
                            assert result == "test-repo:pr-123"

    def test_container_repository_and_tag_merged_pr(
        self, minimal_hook_data: dict, minimal_headers: Headers, logger: Mock
    ) -> None:
        """Test container_repository_and_tag with merged pull request."""
        with patch("webhook_server.libs.github_api.Config") as mock_config:
            mock_config.return_value.repository = True
            mock_config.return_value.repository_local_data.return_value = {}

            with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                mock_get_api.return_value = (Mock(), "token", TokenProbe(login="apiuser", remaining=5000, limit=5000))

                with patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api:
                    mock_get_repo_api.return_value = Mock()

                    with patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api:
                        mock_get_app_api.return_value = Mock()

                        with patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix") as mock_color:
                            mock_color.return_value = "test-repo"

                            gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)
                            gh.container_repository = "test-repo"
                            gh.container_tag = "latest"

                            mock_pr = Mock()
                            mock_pr.base.ref = "develop"

                            result = gh.container_repository_and_tag(is_merged=True, pull_request=mock_pr)
                            assert result == "test-repo:develop"

    def test_container_repository_and_tag_no_pull_request(
        self, minimal_hook_data: dict, minimal_headers: Headers, logger: Mock
    ) -> None:
        """Test container_repository_and_tag without pull request."""
        with patch("webhook_server.libs.github_api.Config") as mock_config:
            mock_config.return_value.repository = True
            mock_config.return_value.repository_local_data.return_value = {}

            with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                mock_get_api.return_value = (Mock(), "token", TokenProbe(login="apiuser", remaining=5000, limit=5000))

                with patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api:
                    mock_get_repo_api.return_value = Mock()

                    with patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api:
                        mock_get_app_api.return_value = Mock()

                        with patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix") as mock_color:
                            mock_color.return_value = "test-repo"

                            gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)

                            result = gh.container_repository_and_tag()
                            assert result is None

    def test_current_pull_request_supported_retest_property(
        self, minimal_hook_data: dict, minimal_headers: Headers, logger: Mock
    ) -> None:
        """Test _current_pull_request_supported_retest property."""
        with patch("webhook_server.libs.github_api.Config") as mock_config:
            mock_config.return_value.repository = True
            mock_config.return_value.repository_local_data.return_value = {}

            with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                mock_get_api.return_value = (Mock(), "token", TokenProbe(login="apiuser", remaining=5000, limit=5000))

                with patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api:
                    mock_get_repo_api.return_value = Mock()

                    with patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api:
                        mock_get_app_api.return_value = Mock()

                        with patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix") as mock_color:
                            mock_color.return_value = "test-repo"

                            gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)

                            # Test with all features enabled
                            gh.tox = {"main": "all"}
                            gh.build_and_push_container = {"repository": "test"}
                            gh.pypi = {"username": "test"}
                            gh.pre_commit = True
                            gh.conventional_title = "conventional"

                            result = gh._current_pull_request_supported_retest
                            assert "tox" in result
                            assert "build-container" in result
                            assert "python-module-install" in result
                            assert "pre-commit" in result
                            assert "conventional-title" in result

    def test_supported_retest_includes_security_checks(
        self, minimal_hook_data: dict[str, Any], minimal_headers: Headers, logger: Mock
    ) -> None:
        """Test that security checks are included in supported retests when enabled."""
        with patch("webhook_server.libs.github_api.Config") as mock_config:
            mock_config.return_value.repository = True
            mock_config.return_value.repository_local_data.return_value = {}

            with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                mock_get_api.return_value = (Mock(), "token", TokenProbe(login="apiuser", remaining=5000, limit=5000))

                with patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api:
                    mock_get_repo_api.return_value = Mock()

                    with patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api:
                        mock_get_app_api.return_value = Mock()

                        with patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix") as mock_color:
                            mock_color.return_value = "test-repo"

                            gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)

                            gh.security_committer_identity_check = True
                            gh.security_suspicious_paths = ["Dockerfile", ".github/"]
                            gh.tox = False
                            gh.build_and_push_container = False
                            gh.pypi = False
                            gh.pre_commit = False
                            gh.conventional_title = False
                            gh.custom_check_runs = []

                            result = gh._current_pull_request_supported_retest
                            assert SECURITY_COMMITTER_IDENTITY_STR in result
                            assert SECURITY_SUSPICIOUS_PATHS_STR in result

    def test_supported_retest_excludes_disabled_security_checks(
        self, minimal_hook_data: dict[str, Any], minimal_headers: Headers, logger: Mock
    ) -> None:
        """Test that disabled security checks are excluded from supported retests."""
        with patch("webhook_server.libs.github_api.Config") as mock_config:
            mock_config.return_value.repository = True
            mock_config.return_value.repository_local_data.return_value = {}

            with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                mock_get_api.return_value = (Mock(), "token", TokenProbe(login="apiuser", remaining=5000, limit=5000))

                with patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api:
                    mock_get_repo_api.return_value = Mock()

                    with patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api:
                        mock_get_app_api.return_value = Mock()

                        with patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix") as mock_color:
                            mock_color.return_value = "test-repo"

                            gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)

                            gh.security_committer_identity_check = False
                            gh.security_suspicious_paths = []
                            gh.tox = False
                            gh.build_and_push_container = False
                            gh.pypi = False
                            gh.pre_commit = False
                            gh.conventional_title = False
                            gh.custom_check_runs = []

                            result = gh._current_pull_request_supported_retest
                            assert SECURITY_COMMITTER_IDENTITY_STR not in result
                            assert SECURITY_SUSPICIOUS_PATHS_STR not in result

    @pytest.mark.asyncio
    async def test_get_last_commit(self, minimal_hook_data: dict, minimal_headers: Headers, logger: Mock) -> None:
        """Test _get_last_commit method."""
        with patch("webhook_server.libs.github_api.Config") as mock_config:
            mock_config.return_value.repository = True
            mock_config.return_value.repository_local_data.return_value = {}

            with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                mock_get_api.return_value = (Mock(), "token", TokenProbe(login="apiuser", remaining=5000, limit=5000))

                with patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api:
                    mock_get_repo_api.return_value = Mock()

                    with patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api:
                        mock_get_app_api.return_value = Mock()

                        with patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix") as mock_color:
                            mock_color.return_value = "test-repo"

                            gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)

                            mock_pr = Mock()
                            mock_commits = [Mock(), Mock(), Mock()]
                            mock_pr.get_commits.return_value = mock_commits

                            result = await gh._get_last_commit(mock_pr)
                            assert result == mock_commits[-1]

    @pytest.mark.asyncio
    async def test_clone_repository_success(
        self,
        minimal_hook_data: dict,
        minimal_headers: Headers,
        logger: Mock,
        get_value_side_effect: Callable[..., object],
        to_thread_sync: Callable[..., Awaitable[object]],
    ) -> None:
        """Test successful repository clone for PR."""
        with patch("webhook_server.libs.github_api.Config") as mock_config:
            mock_config.return_value.repository = True
            mock_config.return_value.repository_local_data.return_value = {}
            mock_config.return_value.get_value.side_effect = get_value_side_effect

            with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                mock_get_api.return_value = (
                    Mock(),
                    "test-token",
                    TokenProbe(login="apiuser", remaining=5000, limit=5000),
                )

                with patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api:
                    mock_repo = Mock()
                    mock_repo.clone_url = "https://github.com/org/test-repo.git"
                    mock_owner = Mock()
                    mock_owner.login = "test-owner"
                    mock_repo.owner = mock_owner
                    mock_get_repo_api.return_value = mock_repo

                    with patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api:
                        mock_get_app_api.return_value = Mock()

                        with patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix") as mock_color:
                            mock_color.return_value = "test-repo"

                            gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)

                            # Mock pull request
                            mock_pr = Mock()
                            mock_base = Mock()
                            mock_base.ref = "main"
                            mock_pr.base = mock_base

                            # Mock run_command to succeed for all git operations
                            async def mock_run_command(*_args: object, **_kwargs: object) -> tuple[bool, str, str]:
                                return (True, "", "")

                            with (
                                patch("webhook_server.libs.github_api.run_command", side_effect=mock_run_command),
                                patch("asyncio.to_thread", side_effect=to_thread_sync),
                            ):
                                await gh._clone_repository(pull_request=mock_pr)

                                # Verify clone succeeded
                                assert gh._repo_cloned is True

    @pytest.mark.asyncio
    async def test_clone_repository_already_cloned(
        self, minimal_hook_data: dict, minimal_headers: Headers, logger: Mock
    ) -> None:
        """Test early return when repository already cloned."""
        with patch("webhook_server.libs.github_api.Config") as mock_config:
            mock_config.return_value.repository = True
            mock_config.return_value.repository_local_data.return_value = {}

            with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                mock_get_api.return_value = (
                    Mock(),
                    "test-token",
                    TokenProbe(login="apiuser", remaining=5000, limit=5000),
                )

                with patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api:
                    mock_get_repo_api.return_value = Mock()

                    with patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api:
                        mock_get_app_api.return_value = Mock()

                        with patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix") as mock_color:
                            mock_color.return_value = "test-repo"

                            gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)
                            gh._repo_cloned = True  # Mark as already cloned

                            mock_pr = Mock()

                            with patch("webhook_server.libs.github_api.run_command") as mock_run_cmd:
                                await gh._clone_repository(pull_request=mock_pr)

                                # Verify run_command was never called
                                mock_run_cmd.assert_not_called()

    @pytest.mark.asyncio
    async def test_clone_repository_clone_failure(
        self,
        minimal_hook_data: dict,
        minimal_headers: Headers,
        logger: Mock,
        get_value_side_effect: Callable[..., object],
    ) -> None:
        """Test RuntimeError raised when git clone fails."""
        with patch("webhook_server.libs.github_api.Config") as mock_config:
            mock_config.return_value.repository = True
            mock_config.return_value.repository_local_data.return_value = {}
            mock_config.return_value.get_value.side_effect = get_value_side_effect

            with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                mock_get_api.return_value = (
                    Mock(),
                    "test-token",
                    TokenProbe(login="apiuser", remaining=5000, limit=5000),
                )

                with patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api:
                    mock_repo = Mock()
                    mock_repo.clone_url = "https://github.com/org/test-repo.git"
                    mock_get_repo_api.return_value = mock_repo

                    with patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api:
                        mock_get_app_api.return_value = Mock()

                        with patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix") as mock_color:
                            mock_color.return_value = "test-repo"

                            gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)

                            mock_pr = Mock()

                            # Mock run_command to fail on clone
                            async def mock_run_command(
                                command: str, log_prefix: str, **_kwargs: object
                            ) -> tuple[bool, str, str]:
                                del log_prefix  # unused
                                if "git clone" in command:
                                    return (False, "", "Permission denied")
                                return (True, "", "")

                            with (
                                patch("webhook_server.libs.github_api.run_command", side_effect=mock_run_command),
                                pytest.raises(RuntimeError, match="Failed to clone repository"),
                            ):
                                await gh._clone_repository(pull_request=mock_pr)

    @pytest.mark.asyncio
    async def test_clone_repository_checkout_failure(
        self,
        minimal_hook_data: dict,
        minimal_headers: Headers,
        logger: Mock,
        get_value_side_effect: Callable[..., object],
        to_thread_sync: Callable[..., Awaitable[object]],
    ) -> None:
        """Test RuntimeError raised when git checkout fails."""
        with patch("webhook_server.libs.github_api.Config") as mock_config:
            mock_config.return_value.repository = True
            mock_config.return_value.repository_local_data.return_value = {}
            mock_config.return_value.get_value.side_effect = get_value_side_effect

            with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                mock_get_api.return_value = (
                    Mock(),
                    "test-token",
                    TokenProbe(login="apiuser", remaining=5000, limit=5000),
                )

                with patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api:
                    mock_repo = Mock()
                    mock_repo.clone_url = "https://github.com/org/test-repo.git"
                    mock_owner = Mock()
                    mock_owner.login = "test-owner"
                    mock_repo.owner = mock_owner
                    mock_get_repo_api.return_value = mock_repo

                    with patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api:
                        mock_get_app_api.return_value = Mock()

                        with patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix") as mock_color:
                            mock_color.return_value = "test-repo"

                            gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)

                            # Mock pull request
                            mock_pr = Mock()
                            mock_base = Mock()
                            mock_base.ref = "main"
                            mock_pr.base = mock_base

                            # Mock run_command: succeed for clone/config, fail for checkout
                            async def mock_run_command(
                                command: str, log_prefix: str, **_kwargs: object
                            ) -> tuple[bool, str, str]:
                                del log_prefix  # unused
                                # PR checkout uses `git checkout -B main refs/webhook-base/main`,
                                # so match checkout and branch separately
                                if "checkout" in command and "main" in command:
                                    return (False, "", "Branch not found")
                                return (True, "", "")

                            with (
                                patch("webhook_server.libs.github_api.run_command", side_effect=mock_run_command),
                                patch("asyncio.to_thread", side_effect=to_thread_sync),
                                pytest.raises(RuntimeError, match="Failed to checkout"),
                            ):
                                await gh._clone_repository(pull_request=mock_pr)

    @pytest.mark.asyncio
    async def test_clone_repository_git_config_warnings(
        self,
        minimal_hook_data: dict,
        minimal_headers: Headers,
        logger: Mock,
        get_value_side_effect: Callable[..., object],
        to_thread_sync: Callable[..., Awaitable[object]],
    ) -> None:
        """Test that git config failures log warnings but don't raise exceptions."""
        with patch("webhook_server.libs.github_api.Config") as mock_config:
            mock_config.return_value.repository = True
            mock_config.return_value.repository_local_data.return_value = {}
            mock_config.return_value.get_value.side_effect = get_value_side_effect

            with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                mock_get_api.return_value = (
                    Mock(),
                    "test-token",
                    TokenProbe(login="apiuser", remaining=5000, limit=5000),
                )

                with patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api:
                    mock_repo = Mock()
                    mock_repo.clone_url = "https://github.com/org/test-repo.git"
                    mock_owner = Mock()
                    mock_owner.login = "test-owner"
                    mock_repo.owner = mock_owner
                    mock_get_repo_api.return_value = mock_repo

                    with patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api:
                        mock_get_app_api.return_value = Mock()

                        with patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix") as mock_color:
                            mock_color.return_value = "test-repo"

                            gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)

                            # Mock pull request
                            mock_pr = Mock()
                            mock_base = Mock()
                            mock_base.ref = "main"
                            mock_pr.base = mock_base
                            mock_pr.number = 123

                            # Mock run_command: succeed for clone/checkout, fail for config commands only
                            async def mock_run_command(
                                command: str, log_prefix: str, **_kwargs: object
                            ) -> tuple[bool, str, str]:
                                del log_prefix  # unused
                                if "config user.name" in command or "config user.email" in command:
                                    return (False, "", "Config failed")
                                return (True, "", "")

                            mock_logger = Mock()

                            with (
                                patch("webhook_server.libs.github_api.run_command", side_effect=mock_run_command),
                                patch("asyncio.to_thread", side_effect=to_thread_sync),
                                patch.object(gh, "logger", mock_logger),
                            ):
                                await gh._clone_repository(pull_request=mock_pr)

                                # Verify clone succeeded despite config failures
                                assert gh._repo_cloned is True

                                # Verify warnings were logged for each config failure
                                warning_calls = [call for call in mock_logger.warning.call_args_list]
                                assert len(warning_calls) == 2  # user.name, user.email

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("api_user", "api_user_id", "expected_name", "expected_email"),
        [
            pytest.param(
                "apiuser",
                123456,
                "apiuser",
                "123456+apiuser@users.noreply.github.com",
                id="api-user-with-id",
            ),
            pytest.param(
                "apiuser",
                0,
                "apiuser",
                "apiuser@users.noreply.github.com",
                id="api-user-zero-id",
            ),
            pytest.param(
                "",
                0,
                "test-owner",
                "test-owner@users.noreply.github.com",
                id="empty-api-user-owner-fallback",
            ),
        ],
    )
    async def test_clone_repository_git_config_user_identity(
        self,
        minimal_hook_data: dict[str, Any],
        minimal_headers: Headers,
        logger: logging.Logger,
        get_value_side_effect: Callable[..., object],
        to_thread_sync: Callable[..., Awaitable[object]],
        api_user: str,
        api_user_id: int,
        expected_name: str,
        expected_email: str,
    ) -> None:
        """Test _clone_repository configures git user.name and user.email from api_user/id or owner."""
        with (
            patch("webhook_server.libs.github_api.Config") as mock_config,
            patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api,
            patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api,
            patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api,
            patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix") as mock_color,
        ):
            mock_config.return_value.repository = True
            mock_config.return_value.repository_local_data.return_value = {}
            mock_config.return_value.get_value.side_effect = get_value_side_effect
            mock_get_api.return_value = (
                Mock(),
                "test-token",
                TokenProbe(login=api_user, remaining=5000, limit=5000, user_id=api_user_id),
            )
            mock_repo = Mock()
            mock_repo.clone_url = "https://github.com/org/test-repo.git"
            mock_owner = Mock()
            mock_owner.login = "test-owner"
            mock_repo.owner = mock_owner
            mock_get_repo_api.return_value = mock_repo
            mock_get_app_api.return_value = Mock()
            mock_color.return_value = "test-repo"

            gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)

            mock_pr = Mock()
            mock_base = Mock()
            mock_base.ref = "main"
            mock_pr.base = mock_base
            mock_pr.number = 123

            executed_commands: list[str] = []

            async def mock_run_command(command: str, **_kwargs: object) -> tuple[bool, str, str]:
                executed_commands.append(command)
                return (True, "", "")

            with (
                patch("webhook_server.libs.github_api.run_command", side_effect=mock_run_command),
                patch("asyncio.to_thread", side_effect=to_thread_sync),
            ):
                await gh._clone_repository(pull_request=mock_pr)

            assert gh._repo_cloned is True
            git_cmd = f"git -C {gh.clone_repo_dir}"
            assert f"{git_cmd} config user.name {expected_name}" in executed_commands
            assert f"{git_cmd} config user.email {expected_email}" in executed_commands

    @pytest.mark.asyncio
    async def test_clone_repository_pr_ref_fetch_failure_raises(
        self,
        minimal_hook_data: dict,
        minimal_headers: Headers,
        logger: Mock,
        get_value_side_effect: Callable[..., object],
        to_thread_sync: Callable[..., Awaitable[object]],
    ) -> None:
        """Test that PR ref fetch failure raises RuntimeError (fatal error)."""
        with patch("webhook_server.libs.github_api.Config") as mock_config:
            mock_config.return_value.repository = True
            mock_config.return_value.repository_local_data.return_value = {}
            mock_config.return_value.get_value.side_effect = get_value_side_effect

            with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                mock_get_api.return_value = (
                    Mock(),
                    "test-token",
                    TokenProbe(login="apiuser", remaining=5000, limit=5000),
                )

                with patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api:
                    mock_repo = Mock()
                    mock_repo.clone_url = "https://github.com/org/test-repo.git"
                    mock_owner = Mock()
                    mock_owner.login = "test-owner"
                    mock_repo.owner = mock_owner
                    mock_get_repo_api.return_value = mock_repo

                    with patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api:
                        mock_get_app_api.return_value = Mock()

                        with patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix") as mock_color:
                            mock_color.return_value = "test-repo"

                            gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)

                            # Mock pull request
                            mock_pr = Mock()
                            mock_base = Mock()
                            mock_base.ref = "main"
                            mock_pr.base = mock_base
                            mock_pr.number = 456

                            # Mock run_command: succeed for clone, fail for PR ref fetch
                            async def mock_run_command(
                                command: str, log_prefix: str, **_kwargs: object
                            ) -> tuple[bool, str, str]:
                                del log_prefix  # unused
                                if "fetch origin +refs/pull/" in command:
                                    return (False, "", "Fetch failed: PR ref not found")
                                return (True, "", "")

                            mock_logger = Mock()

                            with (
                                patch("webhook_server.libs.github_api.run_command", side_effect=mock_run_command),
                                patch("asyncio.to_thread", side_effect=to_thread_sync),
                                patch.object(gh, "logger", mock_logger),
                            ):
                                with pytest.raises(RuntimeError) as exc_info:
                                    await gh._clone_repository(pull_request=mock_pr)

                                # Verify error message contains PR number and error
                                assert "456" in str(exc_info.value)
                                assert "Failed to fetch PR" in str(exc_info.value)

                                # Verify error was logged
                                error_calls = list(mock_logger.error.call_args_list)
                                assert len(error_calls) >= 1

    @pytest.mark.asyncio
    async def test_clone_repository_general_exception(
        self,
        minimal_hook_data: dict,
        minimal_headers: Headers,
        logger: Mock,
        get_value_side_effect: Callable[..., object],
    ) -> None:
        """Test exception handling during clone operation."""
        with patch("webhook_server.libs.github_api.Config") as mock_config:
            mock_config.return_value.repository = True
            mock_config.return_value.repository_local_data.return_value = {}
            mock_config.return_value.get_value.side_effect = get_value_side_effect

            with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                mock_get_api.return_value = (
                    Mock(),
                    "test-token",
                    TokenProbe(login="apiuser", remaining=5000, limit=5000),
                )

                with patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api:
                    mock_repo = Mock()
                    mock_repo.clone_url = "https://github.com/org/test-repo.git"
                    mock_get_repo_api.return_value = mock_repo

                    with patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api:
                        mock_get_app_api.return_value = Mock()

                        with patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix") as mock_color:
                            mock_color.return_value = "test-repo"

                            gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)

                            mock_pr = Mock()

                            # Mock run_command to raise an exception
                            async def mock_run_command(*_args: object, **_kwargs: object) -> tuple[bool, str, str]:
                                raise ValueError("Unexpected error during git operation")

                            with (
                                patch("webhook_server.libs.github_api.run_command", side_effect=mock_run_command),
                                pytest.raises(RuntimeError, match="Repository clone failed"),
                            ):
                                await gh._clone_repository(pull_request=mock_pr)

    @pytest.mark.asyncio
    async def test_clone_repository_no_arguments(
        self, minimal_hook_data: dict, minimal_headers: Headers, logger: Mock
    ) -> None:
        """Test _clone_repository raises ValueError when no arguments provided."""
        with patch("webhook_server.libs.github_api.Config") as mock_config:
            mock_config.return_value.repository = True
            mock_config.return_value.repository_local_data.return_value = {}

            with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                mock_get_api.return_value = (
                    Mock(),
                    "test-token",
                    TokenProbe(login="apiuser", remaining=5000, limit=5000),
                )

                with patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api:
                    mock_get_repo_api.return_value = Mock()

                    with patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api:
                        mock_get_app_api.return_value = Mock()

                        with patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix") as mock_color:
                            mock_color.return_value = "test-repo"

                            gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)

                            # Test that calling _clone_repository with no arguments raises ValueError
                            with pytest.raises(ValueError, match="requires either pull_request or checkout_ref"):
                                await gh._clone_repository()

    @pytest.mark.asyncio
    async def test_clone_repository_empty_checkout_ref(
        self,
        minimal_hook_data: dict,
        minimal_headers: Headers,
        logger: Mock,
        tmp_path: Path,
        get_value_side_effect: Callable[..., object],
    ) -> None:
        """Test _clone_repository raises ValueError when checkout_ref is empty string."""
        with (
            patch("webhook_server.libs.github_api.Config") as mock_config_cls,
            patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api,
            patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo,
            patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_github_app_api,
        ):
            # Setup mocks
            mock_config = Mock()
            mock_config.repository_data = {"enabled": True}
            mock_config.get_value.side_effect = get_value_side_effect
            mock_config.data_dir = str(tmp_path)
            mock_config_cls.return_value = mock_config

            mock_api = Mock()
            mock_api.get_rate_limit.return_value = Mock(rate=Mock(remaining=5000, limit=5000))
            mock_get_api.return_value = (
                mock_api,
                "test-token",
                TokenProbe(login="test-user", remaining=5000, limit=5000),
            )

            mock_repository = Mock()
            mock_repository.clone_url = "https://github.com/test/repo.git"
            mock_get_repo.return_value = mock_repository
            mock_get_github_app_api.return_value = mock_api

            # Create webhook
            webhook = GithubWebhook(
                hook_data=minimal_hook_data,
                headers=minimal_headers,
                logger=logger,
            )

            # Test that calling _clone_repository with empty string raises ValueError
            with pytest.raises(ValueError, match="requires either pull_request or checkout_ref"):
                await webhook._clone_repository(checkout_ref="")

    @pytest.mark.asyncio
    async def test_clone_repository_checkout_ref_fetch_path_for_tag(
        self,
        minimal_hook_data: dict,
        minimal_headers: Headers,
        logger: Mock,
        get_value_side_effect: Callable[..., object],
        to_thread_sync: Callable[..., Awaitable[object]],
    ) -> None:
        """Test _clone_repository with checkout_ref fetches and checks out the correct tag.

        Note: checkout_ref is now only used for tags, as branch pushes skip cloning.

        Verifies that when checkout_ref="refs/tags/v1.0.0" is provided:
        1. git fetch origin refs/tags/v1.0.0:refs/tags/v1.0.0 is called
        2. git checkout v1.0.0 is called
        """
        with patch("webhook_server.libs.github_api.Config") as mock_config:
            mock_config.return_value.repository = True
            mock_config.return_value.repository_local_data.return_value = {}
            mock_config.return_value.get_value.side_effect = get_value_side_effect

            with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                mock_get_api.return_value = (
                    Mock(),
                    "test-token",
                    TokenProbe(login="apiuser", remaining=5000, limit=5000),
                )

                with patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api:
                    mock_repo = Mock()
                    mock_repo.clone_url = "https://github.com/org/test-repo.git"
                    mock_owner = Mock()
                    mock_owner.login = "test-owner"
                    mock_repo.owner = mock_owner
                    mock_get_repo_api.return_value = mock_repo

                    with patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api:
                        mock_get_app_api.return_value = Mock()

                        with patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix") as mock_color:
                            mock_color.return_value = "test-repo"

                            gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)

                            # Track commands executed
                            executed_commands: list[str] = []

                            async def mock_run_command(command: str, **_kwargs: object) -> tuple[bool, str, str]:
                                executed_commands.append(command)
                                return (True, "", "")

                            with (
                                patch(
                                    "webhook_server.libs.github_api.run_command",
                                    side_effect=mock_run_command,
                                ),
                                patch("asyncio.to_thread", side_effect=to_thread_sync),
                            ):
                                await gh._clone_repository(checkout_ref="refs/tags/v1.0.0")

                                # Verify clone succeeded
                                assert gh._repo_cloned is True

                                # Verify tag fetch command contains the expected refspec
                                # Using flexible matching to tolerate added git flags
                                tag_refspec = "refs/tags/v1.0.0:refs/tags/v1.0.0"
                                fetch_commands = [cmd for cmd in executed_commands if tag_refspec in cmd]
                                assert len(fetch_commands) == 1, (
                                    f"Expected exactly one fetch command containing refspec '{tag_refspec}', "
                                    f"got: {fetch_commands}"
                                )

                                # Verify checkout command contains the tag name
                                checkout_commands = [
                                    cmd for cmd in executed_commands if "checkout" in cmd and "v1.0.0" in cmd
                                ]
                                assert len(checkout_commands) == 1, (
                                    f"Expected exactly one checkout command for v1.0.0, got: {checkout_commands}"
                                )

    @pytest.mark.asyncio
    async def test_clone_repository_fetches_base_branch_for_pr(
        self,
        minimal_hook_data: dict,
        minimal_headers: Headers,
        logger: Mock,
        get_value_side_effect: Callable[..., object],
        to_thread_sync: Callable[..., Awaitable[object]],
    ) -> None:
        """Test _clone_repository fetches base branch before PR ref when pull_request is provided.

        Verifies that when _clone_repository is called with a pull_request:
        1. git fetch origin {base_ref} is called first (base branch fetch)
        2. git fetch origin +refs/pull/{pr_number}/head:refs/remotes/origin/pr/{pr_number} is called
        3. The base branch fetch happens BEFORE the PR ref fetch
        """
        with patch("webhook_server.libs.github_api.Config") as mock_config:
            mock_config.return_value.repository = True
            mock_config.return_value.repository_local_data.return_value = {}
            mock_config.return_value.get_value.side_effect = get_value_side_effect

            with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                mock_get_api.return_value = (
                    Mock(),
                    "test-token",
                    TokenProbe(login="apiuser", remaining=5000, limit=5000),
                )

                with patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api:
                    mock_repo = Mock()
                    mock_repo.clone_url = "https://github.com/org/test-repo.git"
                    mock_owner = Mock()
                    mock_owner.login = "test-owner"
                    mock_repo.owner = mock_owner
                    mock_get_repo_api.return_value = mock_repo

                    with patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api:
                        mock_get_app_api.return_value = Mock()

                        with patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix") as mock_color:
                            mock_color.return_value = "test-repo"

                            gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)

                            # Mock pull request with base.ref = "release-1.0" and number = 123
                            mock_pr = Mock()
                            mock_base = Mock()
                            mock_base.ref = "release-1.0"
                            mock_pr.base = mock_base
                            mock_pr.number = 123

                            # Pre-set a stale value to verify _clone_repository uses the live base.ref
                            gh.pr_base_ref = "stale-branch"

                            # Track commands executed in order
                            executed_commands: list[str] = []

                            async def mock_run_command(command: str, **_kwargs: object) -> tuple[bool, str, str]:
                                executed_commands.append(command)
                                return (True, "", "")

                            with (
                                patch(
                                    "webhook_server.libs.github_api.run_command",
                                    side_effect=mock_run_command,
                                ),
                                patch("asyncio.to_thread", side_effect=to_thread_sync),
                            ):
                                await gh._clone_repository(pull_request=mock_pr)

                                # Verify clone succeeded
                                assert gh._repo_cloned is True

                                # Verify base branch fetch command contains the branch name
                                # Using flexible matching to tolerate added git flags
                                base_branch = "release-1.0"
                                base_fetch_commands = [
                                    cmd
                                    for cmd in executed_commands
                                    if "fetch" in cmd and base_branch in cmd and "refs/pull" not in cmd
                                ]
                                assert len(base_fetch_commands) == 1, (
                                    f"Expected exactly one fetch command for base branch '{base_branch}', "
                                    f"got: {base_fetch_commands}"
                                )

                                # Base ref must be fetched by exact refspec so the live base branch is available
                                base_refspec = "+refs/heads/release-1.0:refs/remotes/origin/release-1.0"
                                assert base_refspec in base_fetch_commands[0], (
                                    f"Base fetch command should contain refspec '{base_refspec}', "
                                    f"got: {base_fetch_commands[0]}"
                                )

                                # And mirrored under refs/webhook-base for the PR checkout
                                webhook_base_refspec = "+refs/heads/release-1.0:refs/webhook-base/release-1.0"
                                assert webhook_base_refspec in base_fetch_commands[0], (
                                    f"Base fetch command should contain refspec '{webhook_base_refspec}', "
                                    f"got: {base_fetch_commands[0]}"
                                )

                                # PR checkout uses the webhook-base ref, not the remote ref
                                checkout_refspec = "checkout -B release-1.0 refs/webhook-base/release-1.0"
                                checkout_commands = [cmd for cmd in executed_commands if checkout_refspec in cmd]
                                assert len(checkout_commands) == 1, (
                                    f"Expected exactly one checkout command containing '{checkout_refspec}', "
                                    f"got: {checkout_commands}"
                                )

                                # Verify PR ref fetch command contains the expected refspec
                                pr_refspec = "+refs/pull/123/head:refs/remotes/origin/pr/123"
                                pr_fetch_commands = [cmd for cmd in executed_commands if pr_refspec in cmd]
                                assert len(pr_fetch_commands) == 1, (
                                    f"Expected exactly one PR ref fetch command containing '{pr_refspec}', "
                                    f"got: {pr_fetch_commands}"
                                )

                                # Verify order: base branch fetch should come BEFORE PR ref fetch
                                # Use index into executed_commands for ordering check
                                base_fetch_index = next(
                                    i
                                    for i, cmd in enumerate(executed_commands)
                                    if "fetch" in cmd and base_branch in cmd and "refs/pull" not in cmd
                                )
                                pr_fetch_index = next(i for i, cmd in enumerate(executed_commands) if pr_refspec in cmd)
                                assert base_fetch_index < pr_fetch_index, (
                                    f"Base branch fetch (index {base_fetch_index}) should come before "
                                    f"PR ref fetch (index {pr_fetch_index}). "
                                    f"Commands: {executed_commands}"
                                )

                                # Base ref and PR object are stored for later live base diffing;
                                # the stale value was replaced by the live base.ref
                                assert gh.pr_base_ref == "release-1.0"
                                assert gh.pull_request is mock_pr

    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    @patch("webhook_server.libs.github_api.get_github_repo_api")
    @patch("webhook_server.libs.github_api.get_repository_github_app_api")
    @patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit")
    @patch("webhook_server.utils.helpers.get_apis_and_tokes_from_config")
    @patch("webhook_server.libs.config.Config.repository_local_data")
    @patch("webhook_server.libs.github_api.GithubWebhook.get_api_users", return_value=())
    async def test_process_push_event_deletion(
        self,
        mock_auto_verified_prop: Mock,
        mock_repo_local_data: Mock,
        mock_get_apis: Mock,
        mock_api_rate_limit: Mock,
        mock_repo_api: Mock,
        mock_get_repo: Mock,
    ) -> None:
        """Test that push event with deletion=True is skipped without cloning repository.

        Verifies:
        - Processing is skipped when hook_data["deleted"] == True
        - _clone_repository is NOT called
        - Appropriate log messages are generated
        - Returns None
        """
        # Prepare deletion push payload
        push_deletion_payload = {
            "repository": {"name": "test-repo", "full_name": "my-org/test-repo"},
            "ref": "refs/heads/feature-branch",
            "deleted": True,  # Key field indicating deletion
            "commits": [],
        }

        # Mock GitHub API to prevent network calls
        mock_api = Mock()
        mock_api.rate_limiting = [100, 5000]
        mock_user = Mock()
        mock_user.login = "test-user"
        mock_api.get_user.return_value = mock_user
        mock_api.get_rate_limit.return_value = Mock(rate=Mock(remaining=4990))

        # Mock repository with proper clone_url
        mock_repository = Mock()
        mock_repository.clone_url = "https://github.com/test/repo.git"

        mock_api_rate_limit.return_value = (mock_api, "TOKEN", TokenProbe(login="USER", remaining=5000, limit=5000))
        mock_repo_api.return_value = Mock()
        mock_get_repo.return_value = mock_repository
        mock_get_apis.return_value = []  # Return empty list to skip the problematic property code
        mock_repo_local_data.return_value = {}

        headers = Headers({"X-GitHub-Event": "push", "X-GitHub-Delivery": "test-deletion-123"})

        # Create mock logger to verify log messages
        mock_logger = Mock()
        webhook = GithubWebhook(hook_data=push_deletion_payload, headers=headers, logger=mock_logger)

        # Mock _clone_repository to verify it's NOT called
        with patch.object(webhook, "_clone_repository", new=AsyncMock()) as mock_clone:
            result = await webhook.process()

            # Verify _clone_repository was NOT called (deletion should skip cloning)
            mock_clone.assert_not_called()

            # Verify return value is None (process() returns None now)
            assert result is None

            # Verify appropriate log messages
            # Check that deletion detection was logged
            info_calls = [str(call) for call in mock_logger.info.call_args_list]
            assert any("deletion detected" in call.lower() for call in info_calls), (
                f"Expected 'deletion detected' in info logs. Got: {info_calls}"
            )

            # Verify completion log with "deletion event (skipped)" message
            assert any("deletion event (skipped)" in call.lower() for call in info_calls), (
                f"Expected 'deletion event (skipped)' in info logs. Got: {info_calls}"
            )

    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    @patch("webhook_server.libs.github_api.get_github_repo_api")
    @patch("webhook_server.libs.github_api.get_repository_github_app_api")
    @patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit")
    @patch("webhook_server.libs.handlers.push_handler.PushHandler.process_push_webhook_data")
    @patch("webhook_server.utils.helpers.get_apis_and_tokes_from_config")
    @patch("webhook_server.libs.config.Config.repository_local_data")
    @patch("webhook_server.libs.github_api.GithubWebhook.get_api_users", return_value=())
    async def test_process_push_event_branch_push_skips_clone(
        self,
        mock_auto_verified_prop: Mock,
        mock_repo_local_data: Mock,
        mock_get_apis: Mock,
        mock_process_push: Mock,
        mock_api_rate_limit: Mock,
        mock_repo_api: Mock,
        mock_get_repo: Mock,
    ) -> None:
        """Test that branch push event skips cloning.

        Branch pushes don't require cloning because PushHandler only
        processes tags (PyPI upload, container build).

        Verifies:
        - _clone_repository is NOT called for branch pushes
        - PushHandler.process_push_webhook_data is NOT called
        - Returns None
        """
        # Branch push payload
        push_branch_payload = {
            "repository": {"name": "test-repo", "full_name": "my-org/test-repo"},
            "ref": "refs/heads/main",
            "deleted": False,
            "commits": [{"id": "abc123", "message": "Test commit", "author": {"name": "Test User"}}],
        }

        # Mock GitHub API to prevent network calls
        mock_api = Mock()
        mock_api.rate_limiting = [100, 5000]
        mock_user = Mock()
        mock_user.login = "test-user"
        mock_api.get_user.return_value = mock_user

        # Mock repository with proper clone_url
        mock_repository = Mock()
        mock_repository.clone_url = "https://github.com/test/repo.git"

        mock_api_rate_limit.return_value = (mock_api, "TOKEN", TokenProbe(login="USER", remaining=5000, limit=5000))
        mock_repo_api.return_value = Mock()
        mock_get_repo.return_value = mock_repository
        mock_get_apis.return_value = []
        mock_repo_local_data.return_value = {}

        headers = Headers({"X-GitHub-Event": "push", "X-GitHub-Delivery": "test-branch-push-456"})
        mock_logger = Mock()
        webhook = GithubWebhook(hook_data=push_branch_payload, headers=headers, logger=mock_logger)

        # Mock _clone_repository to verify it is NOT called for branch pushes
        with patch.object(webhook, "_clone_repository", new=AsyncMock(return_value=None)) as mock_clone:
            result = await webhook.process()

            # Verify _clone_repository was NOT called (branch push skips cloning)
            mock_clone.assert_not_called()

            # Verify PushHandler.process_push_webhook_data was NOT called
            mock_process_push.assert_not_called()

            # Verify return value is None
            assert result is None

    @pytest.mark.asyncio
    async def test_cleanup(
        self,
        minimal_hook_data: dict,
        minimal_headers: Headers,
        to_thread_sync: Callable[..., Awaitable[object]],
    ) -> None:
        """Test cleanup method removes temporary directory."""
        mock_logger = Mock()
        with patch("webhook_server.libs.github_api.Config") as mock_config:
            mock_config.return_value.repository = True
            mock_config.return_value.repository_local_data.return_value = {}

            with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                mock_get_api.return_value = (Mock(), "token", TokenProbe(login="apiuser", remaining=5000, limit=5000))

                with patch("webhook_server.libs.github_api.get_github_repo_api"):
                    with patch("webhook_server.libs.github_api.get_repository_github_app_api"):
                        with patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix"):
                            gh = GithubWebhook(minimal_hook_data, minimal_headers, mock_logger)

                            # Set a fake clone dir
                            gh.clone_repo_dir = "/tmp/fake-clone-dir"

                            with patch("os.path.exists", return_value=True):
                                with patch("shutil.rmtree") as mock_rmtree:
                                    with patch("asyncio.to_thread", side_effect=to_thread_sync):
                                        await gh.cleanup()

                                        mock_rmtree.assert_called_once_with("/tmp/fake-clone-dir", ignore_errors=True)
                                        mock_logger.debug.assert_called()

    @pytest.mark.asyncio
    async def test_cleanup_exception(
        self,
        minimal_hook_data: dict,
        minimal_headers: Headers,
        to_thread_sync: Callable[..., Awaitable[object]],
    ) -> None:
        """Test cleanup method handles exceptions."""
        mock_logger = Mock()
        with patch("webhook_server.libs.github_api.Config") as mock_config:
            mock_config.return_value.repository = True
            mock_config.return_value.repository_local_data.return_value = {}

            with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                mock_get_api.return_value = (Mock(), "token", TokenProbe(login="apiuser", remaining=5000, limit=5000))

                with patch("webhook_server.libs.github_api.get_github_repo_api"):
                    with patch("webhook_server.libs.github_api.get_repository_github_app_api"):
                        with patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix"):
                            gh = GithubWebhook(minimal_hook_data, minimal_headers, mock_logger)

                            gh.clone_repo_dir = "/tmp/fake-clone-dir"

                            with patch("os.path.exists", return_value=True):

                                def rmtree_fail(*args, **kwargs):
                                    raise PermissionError("Access denied")

                                with patch("shutil.rmtree", side_effect=rmtree_fail):
                                    with patch("asyncio.to_thread", side_effect=to_thread_sync):
                                        await gh.cleanup()

                                        mock_logger.warning.assert_called()

    @patch("webhook_server.libs.github_api.Config")
    @patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit")
    @patch("webhook_server.libs.github_api.get_github_repo_api")
    @patch("webhook_server.libs.github_api.get_repository_github_app_api")
    @patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix")
    def test_enabled_labels_with_non_string_entries_logs_warning(
        self,
        mock_color: Mock,
        mock_get_app_api: Mock,
        mock_get_repo_api: Mock,
        mock_get_api: Mock,
        mock_config: Mock,
        minimal_hook_data: dict,
        minimal_headers: Headers,
    ) -> None:
        """Test that non-string entries in enabled-labels are sanitized and logged."""
        mock_logger = Mock()

        # Configure mock to return enabled-labels with non-string items
        def get_value_side_effect(value: str, *_args: object, **kwargs: object) -> object:
            if value == "labels":
                # Return labels config with non-string entries in enabled-labels
                return {
                    "enabled-labels": [
                        "verified",  # Valid string - valid category
                        {"key1": "val1", "key2": "val2"},  # Dict - should be sanitized
                        ["nested", "list"],  # List - should be sanitized
                        12345,  # Integer - should be sanitized
                    ]
                }
            if value == "mask-sensitive-data":
                return True
            return kwargs.get("return_on_none")

        mock_config.return_value.repository = True
        mock_config.return_value.repository_local_data.return_value = {}
        mock_config.return_value.get_value.side_effect = get_value_side_effect
        mock_get_api.return_value = (Mock(), "token", TokenProbe(login="apiuser", remaining=5000, limit=5000))
        mock_get_repo_api.return_value = Mock()
        mock_get_app_api.return_value = Mock()
        mock_color.return_value = "test-repo"

        gh = GithubWebhook(minimal_hook_data, minimal_headers, mock_logger)

        # Verify warning was logged about non-string entries
        mock_logger.warning.assert_called()
        # Search through all warning calls for the non-string entries warning
        warning_calls = [call[0][0] for call in mock_logger.warning.call_args_list]
        non_string_warning = next(
            (msg for msg in warning_calls if "Non-string entries in enabled-labels were ignored" in msg),
            None,
        )
        assert non_string_warning is not None, (
            f"Expected warning about non-string entries not found in: {warning_calls}"
        )
        assert "dict(keys=" in non_string_warning
        assert "list(len=2)" in non_string_warning
        assert "int(" in non_string_warning

        # Verify only valid string entries are kept (and filtered to valid categories)
        assert gh.enabled_labels is not None
        assert "verified" in gh.enabled_labels

    def test_validate_custom_check_runs_builtin_collision(
        self, minimal_hook_data: dict[str, Any], minimal_headers: Headers
    ) -> None:
        """Test that custom checks with names colliding with built-in checks are rejected."""
        with patch("webhook_server.libs.github_api.Config") as mock_config:
            mock_config.return_value.repository = True
            mock_config.return_value.repository_local_data.return_value = {}

            # Mock get_value to return custom checks with colliding names
            def get_value_side_effect(
                value: str, *_args: object, **_kwargs: object
            ) -> list[dict[str, str]] | dict[str, object] | None:
                if value == "custom-check-runs":
                    return [
                        {"name": "tox", "command": "tox -e py39"},  # Collision with TOX_STR
                        {"name": "pre-commit", "command": "pre-commit run"},  # Collision with PRE_COMMIT_STR
                        {"name": "build-container", "command": "docker build"},  # Collision with BUILD_CONTAINER_STR
                        {"name": "python-module-install", "command": "pip install"},  # Collision
                        {"name": "conventional-title", "command": "commitlint"},  # Collision
                        {"name": "valid-custom-check", "command": "pytest"},  # Valid custom check
                    ]
                if value == "container":
                    return {}
                if value == "pypi":
                    return {}
                return None

            mock_config.return_value.get_value.side_effect = get_value_side_effect

            with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                mock_get_api.return_value = (
                    Mock(),
                    TEST_GITHUB_TOKEN,
                    TokenProbe(login="apiuser", remaining=5000, limit=5000),
                )

                with patch("webhook_server.libs.github_api.get_github_repo_api"):
                    with patch("webhook_server.libs.github_api.get_repository_github_app_api"):
                        with patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix"):
                            # Mock shutil.which to return True for all executables
                            with patch("shutil.which", return_value="/usr/bin/command"):
                                mock_logger = Mock()
                                gh = GithubWebhook(minimal_hook_data, minimal_headers, mock_logger)

                                # Verify that only the valid custom check was accepted
                                assert len(gh.custom_check_runs) == 1
                                assert gh.custom_check_runs[0]["name"] == "valid-custom-check"

                                # Verify that warnings were logged for each collision
                                # Extract actual message strings from call args (first positional argument)
                                warning_messages = [args[0] for args, _ in mock_logger.warning.call_args_list if args]
                                assert any("'tox' conflicts with built-in check" in msg for msg in warning_messages)
                                assert any(
                                    "'pre-commit' conflicts with built-in check" in msg for msg in warning_messages
                                )
                                assert any(
                                    "'build-container' conflicts with built-in check" in msg for msg in warning_messages
                                )
                                assert any(
                                    "'python-module-install' conflicts with built-in check" in msg
                                    for msg in warning_messages
                                )
                                assert any(
                                    "'conventional-title' conflicts with built-in check" in msg
                                    for msg in warning_messages
                                )

    def test_validate_custom_check_runs_duplicate_names(
        self, minimal_hook_data: dict[str, Any], minimal_headers: Headers
    ) -> None:
        """Test that duplicate custom check names are rejected."""
        with patch("webhook_server.libs.github_api.Config") as mock_config:
            mock_config.return_value.repository = True
            mock_config.return_value.repository_local_data.return_value = {}

            # Mock get_value to return custom checks with duplicate names
            def get_value_side_effect(
                value: str, *_args: object, **_kwargs: object
            ) -> list[dict[str, str]] | dict[str, object] | None:
                if value == "custom-check-runs":
                    return [
                        {"name": "my-check", "command": "pytest"},
                        {"name": "my-check", "command": "ruff check"},  # Duplicate name
                        {"name": "another-check", "command": "mypy"},
                    ]
                if value == "container":
                    return {}
                if value == "pypi":
                    return {}
                return None

            mock_config.return_value.get_value.side_effect = get_value_side_effect

            with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                mock_get_api.return_value = (
                    Mock(),
                    TEST_GITHUB_TOKEN,
                    TokenProbe(login="apiuser", remaining=5000, limit=5000),
                )

                with patch("webhook_server.libs.github_api.get_github_repo_api"):
                    with patch("webhook_server.libs.github_api.get_repository_github_app_api"):
                        with patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix"):
                            # Mock shutil.which to return True for all executables
                            with patch("shutil.which", return_value="/usr/bin/command"):
                                mock_logger = Mock()
                                gh = GithubWebhook(minimal_hook_data, minimal_headers, mock_logger)

                                # Verify that only unique names are kept (first occurrence wins)
                                assert len(gh.custom_check_runs) == 2
                                check_names = [c["name"] for c in gh.custom_check_runs]
                                assert "my-check" in check_names
                                assert "another-check" in check_names

                                # Verify that warning was logged for duplicate
                                warning_messages = [
                                    call.args[0] for call in mock_logger.warning.call_args_list if call.args
                                ]
                                assert any("Duplicate custom check name 'my-check'" in msg for msg in warning_messages)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("action", "should_recheck"),
        [
            ("resolved", True),
            ("unresolved", True),
            ("created", False),
        ],
    )
    async def test_process_review_thread_event(self, action: str, should_recheck: bool) -> None:
        """Test processing pull_request_review_thread event with various actions."""
        logger = Mock()
        review_thread_data = {
            "action": action,
            "pull_request": {"number": 42},
            "repository": {"name": "test-repo", "full_name": "org/test-repo"},
        }
        headers = Headers({"X-GitHub-Event": "pull_request_review_thread", "X-GitHub-Delivery": "abc"})

        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("webhook_server.libs.github_api.Config") as mock_config:
                mock_config.return_value.repository = True
                mock_config.return_value.repository_local_data.return_value = {}
                mock_config.return_value.data_dir = temp_dir

                with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                    mock_get_api.return_value = (
                        Mock(),
                        "token",
                        TokenProbe(login="apiuser", remaining=5000, limit=5000),
                    )

                    mock_repo = Mock()
                    mock_repo.get_git_tree.return_value.tree = []
                    mock_pr = Mock()
                    mock_pr.head.sha = "abc123"
                    mock_pr.title = "Test PR"
                    mock_pr.number = 42
                    mock_pr.draft = False
                    mock_pr.user.login = "testuser"
                    mock_pr.base.ref = "main"
                    mock_pr.get_commits.return_value = [Mock()]
                    mock_pr.get_files.return_value = []
                    mock_repo.get_pull.return_value = mock_pr
                    with patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api:
                        mock_get_repo_api.return_value = mock_repo

                        with patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api:
                            mock_get_app_api.return_value = Mock()

                            with patch(
                                "webhook_server.libs.github_api.get_apis_and_tokes_from_config"
                            ) as mock_get_apis:
                                mock_api1 = Mock()
                                mock_api1.rate_limiting = [0, 5000]
                                mock_api1.get_user.return_value.login = "user1"
                                mock_get_apis.return_value = [(mock_api1, "token1")]

                                with patch("webhook_server.libs.github_api.PullRequestHandler") as mock_pr_handler:
                                    mock_pr_handler.return_value.check_if_can_be_merged = AsyncMock(return_value=None)

                                    with patch(
                                        "webhook_server.libs.github_api.OwnersFileHandler"
                                    ) as mock_owners_handler:
                                        mock_owners_instance = Mock()
                                        mock_owners_instance.initialize = AsyncMock(return_value=mock_owners_instance)
                                        mock_owners_handler.return_value = mock_owners_instance

                                        with patch.object(
                                            GithubWebhook, "_clone_repository", new_callable=AsyncMock
                                        ) as mock_clone:
                                            webhook = GithubWebhook(review_thread_data, headers, logger)
                                            webhook._recheck_merge_eligibility_debounced = (
                                                webhook._recheck_merge_eligibility
                                            )

                                            with patch.object(
                                                webhook,
                                                "get_api_users",
                                                new_callable=AsyncMock,
                                                return_value=(),
                                            ) as mock_add_api_users:
                                                with patch.object(
                                                    webhook, "get_pull_request", new_callable=AsyncMock
                                                ) as mock_get_pr:
                                                    mock_get_pr.return_value = mock_pr
                                                    await webhook.process()

                                                    if should_recheck:
                                                        mock_add_api_users.assert_awaited_once()
                                                        mock_get_pr.assert_awaited()
                                                        mock_clone.assert_awaited_once()
                                                        mock_owners_instance.initialize.assert_awaited_once()
                                                        mock_pr_handler.assert_called_once_with(
                                                            github_webhook=webhook,
                                                            owners_file_handler=mock_owners_instance,
                                                        )
                                                        mock_pr_handler.return_value.check_if_can_be_merged.assert_awaited_once()
                                                    else:
                                                        # Early exit before add_api_users saves rate limit
                                                        mock_add_api_users.assert_not_awaited()
                                                        mock_get_pr.assert_not_awaited()
                                                        mock_clone.assert_not_awaited()
                                                        mock_owners_instance.initialize.assert_not_awaited()
                                                        mock_pr_handler.assert_not_called()
                                                        mock_pr_handler.return_value.check_if_can_be_merged.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "action",
        ["resolved", "unresolved"],
    )
    async def test_process_review_thread_skips_when_conversation_resolution_disabled(self, action: str) -> None:
        """Test review thread events skipped when required_conversation_resolution is disabled."""
        logger = Mock()
        review_thread_data = {
            "action": action,
            "pull_request": {"number": 42},
            "repository": {"name": "test-repo", "full_name": "org/test-repo"},
        }
        headers = Headers({"X-GitHub-Event": "pull_request_review_thread", "X-GitHub-Delivery": "abc"})

        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("webhook_server.libs.github_api.Config") as mock_config:
                mock_config.return_value.repository = True
                mock_config.return_value.repository_local_data.return_value = {}
                mock_config.return_value.data_dir = temp_dir

                with patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit") as mock_get_api:
                    mock_get_api.return_value = (
                        Mock(),
                        "token",
                        TokenProbe(login="apiuser", remaining=5000, limit=5000),
                    )

                    mock_repo = Mock()
                    mock_repo.get_git_tree.return_value.tree = []
                    with patch("webhook_server.libs.github_api.get_github_repo_api") as mock_get_repo_api:
                        mock_get_repo_api.return_value = mock_repo

                        with patch("webhook_server.libs.github_api.get_repository_github_app_api") as mock_get_app_api:
                            mock_get_app_api.return_value = Mock()

                            with patch(
                                "webhook_server.libs.github_api.get_apis_and_tokes_from_config"
                            ) as mock_get_apis:
                                mock_get_apis.return_value = []

                                webhook = GithubWebhook(review_thread_data, headers, logger)
                                # Override required_conversation_resolution to False
                                webhook.required_conversation_resolution = False

                                with patch.object(
                                    webhook,
                                    "get_api_users",
                                    new_callable=AsyncMock,
                                    return_value=(),
                                ) as mock_add_api_users:
                                    with patch.object(
                                        webhook, "get_pull_request", new_callable=AsyncMock
                                    ) as mock_get_pr:
                                        await webhook.process()

                                        # Early exit: no rate limit burned, no PR fetched
                                        mock_add_api_users.assert_not_awaited()
                                        mock_get_pr.assert_not_awaited()

    @patch("webhook_server.libs.github_api.Config")
    @patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit")
    @patch("webhook_server.libs.github_api.get_github_repo_api")
    @patch("webhook_server.libs.github_api.get_repository_github_app_api")
    @patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix")
    def test_oci_annotations_config_parsing(
        self,
        mock_color: Mock,
        mock_get_app_api: Mock,
        mock_get_repo_api: Mock,
        mock_get_api: Mock,
        mock_config: Mock,
        minimal_hook_data: dict,
        minimal_headers: Headers,
        logger: Mock,
    ) -> None:
        """Test OCI annotations are correctly parsed from container config."""
        container_config = {
            "username": "user",
            "password": "pass",  # pragma: allowlist secret
            "repository": "quay.io/org/img",
            "oci-annotations": {
                "enabled": True,
                "static": {
                    "org.opencontainers.image.vendor": "Test Corp",
                    "org.opencontainers.image.licenses": "MIT",
                },
                "auto": {
                    "created": True,
                    "source": False,
                    "revision": True,
                    "version": False,
                    "title": True,
                },
            },
        }

        def mock_get_value(value: str, return_on_none: Any = None, extra_dict: Any = None) -> Any:
            if value == "container":
                return container_config
            return return_on_none

        mock_config.return_value.repository = True
        mock_config.return_value.repository_local_data.return_value = {}
        mock_config.return_value.get_value = mock_get_value
        mock_get_api.return_value = (Mock(), "token", TokenProbe(login="apiuser", remaining=5000, limit=5000))
        mock_get_repo_api.return_value = Mock()
        mock_get_app_api.return_value = Mock()
        mock_color.return_value = "test-repo"

        gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)

        assert gh.container_oci_annotations_enabled is True
        assert gh.container_oci_static_annotations == {
            "org.opencontainers.image.vendor": "Test Corp",
            "org.opencontainers.image.licenses": "MIT",
        }
        assert gh.container_oci_auto_annotations == {
            "created": True,
            "source": False,
            "revision": True,
            "version": False,
            "title": True,
        }

    @patch("webhook_server.libs.github_api.Config")
    @patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit")
    @patch("webhook_server.libs.github_api.get_github_repo_api")
    @patch("webhook_server.libs.github_api.get_repository_github_app_api")
    @patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix")
    def test_oci_annotations_defaults_when_not_configured(
        self,
        mock_color: Mock,
        mock_get_app_api: Mock,
        mock_get_repo_api: Mock,
        mock_get_api: Mock,
        mock_config: Mock,
        minimal_hook_data: dict,
        minimal_headers: Headers,
        logger: Mock,
    ) -> None:
        """Test OCI annotations defaults when container has no oci-annotations key."""
        container_config = {
            "username": "user",
            "password": "pass",  # pragma: allowlist secret
            "repository": "quay.io/org/img",
        }

        def mock_get_value(value: str, return_on_none: Any = None, extra_dict: Any = None) -> Any:
            if value == "container":
                return container_config
            return return_on_none

        mock_config.return_value.repository = True
        mock_config.return_value.repository_local_data.return_value = {}
        mock_config.return_value.get_value = mock_get_value
        mock_get_api.return_value = (Mock(), "token", TokenProbe(login="apiuser", remaining=5000, limit=5000))
        mock_get_repo_api.return_value = Mock()
        mock_get_app_api.return_value = Mock()
        mock_color.return_value = "test-repo"

        gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)

        assert gh.container_oci_annotations_enabled is False
        assert gh.container_oci_static_annotations == {}
        assert gh.container_oci_auto_annotations == {
            "created": True,
            "source": True,
            "revision": True,
            "version": True,
            "title": True,
        }


class TestPullRequestWithoutCommits:
    """Issue #1283: a PR whose head branch is level with its base branch has zero commits."""

    @pytest.fixture
    def pull_request_payload(self) -> dict[str, Any]:
        """Opened pull_request delivery for a commit-less PR."""
        return {
            "action": "opened",
            "repository": {"name": "test-repo", "full_name": "my-org/test-repo"},
            "pull_request": {
                "number": 1283,
                "title": "PR without commits",
                "user": {"login": "testuser"},
                "base": {"ref": "main", "sha": "base-sha-1283"},
                "head": {"sha": "head-sha-1283"},
            },
        }

    @pytest.fixture
    def issue_comment_payload(self) -> dict[str, Any]:
        """issue_comment delivery aiming a command at a commit-less PR."""
        return {
            "action": "created",
            "repository": {"name": "test-repo", "full_name": "my-org/test-repo"},
            "issue": {"number": 1283, "pull_request": {"url": "https://api.github.com/pr/1283"}},
            "comment": {"body": "/review", "user": {"login": "testuser"}},
        }

    @staticmethod
    def _pull_request(commits: list[Mock]) -> Mock:
        """Build a non-draft PR mock whose get_commits() returns *commits*."""
        pr = Mock()
        pr.number = 1283
        pr.title = "PR without commits"
        pr.draft = False
        pr.user.login = "testuser"
        pr.base.sha = "base-sha-1283"
        pr.head.sha = "head-sha-1283"
        pr.get_commits.return_value = commits
        pr.create_issue_comment = Mock()
        return pr

    @staticmethod
    async def _to_thread_inline(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Run the github_api_call body inline instead of in a thread."""
        return fn(*args, **kwargs)

    @staticmethod
    def _issue_comment_payload(body: str, sender: str, action: str = "created") -> dict[str, Any]:
        """issue_comment delivery with an explicit *body*, *sender* login and *action*."""
        return {
            "action": action,
            "repository": {"name": "test-repo", "full_name": "my-org/test-repo"},
            "issue": {"number": 1283, "pull_request": {"url": "https://api.github.com/pr/1283"}},
            "comment": {"body": body, "user": {"login": sender}},
            "sender": {"login": sender},
        }

    async def _process_empty_pr(
        self,
        webhook: GithubWebhook,
        payload: dict[str, Any],
        event_type: str = "issue_comment",
        api_users: tuple[str | None, ...] = (),
    ) -> Mock:
        """Run process() on a commit-less PR and return the mocked pull request."""
        ctx = self._prepare_webhook(webhook, payload, event_type=event_type)
        mock_pr = self._pull_request([])

        with (
            patch("asyncio.to_thread", side_effect=self._to_thread_inline),
            patch.object(webhook, "get_api_users", new=AsyncMock(return_value=list(api_users))),
            patch.object(webhook, "get_pull_request", new=AsyncMock(return_value=mock_pr)),
            patch.object(webhook, "_clone_repository", new=AsyncMock()) as mock_clone,
            patch("webhook_server.libs.github_api.IssueCommentHandler") as mock_issue_comment_handler,
        ):
            assert await webhook.process() is None

        mock_clone.assert_not_awaited()
        mock_issue_comment_handler.assert_not_called()
        assert ctx.workflow_steps["webhook_routing"]["status"] == "completed"
        return mock_pr

    def _prepare_webhook(
        self, webhook: GithubWebhook, payload: dict[str, Any], event_type: str = "pull_request"
    ) -> WebhookContext:
        """Point the webhook at *event_type* delivery and attach a fresh context."""
        webhook.hook_data = payload
        webhook.github_event = event_type
        webhook.app_bot_login = "test-app[bot]"  # already resolved, skip the app-slug lookup
        webhook.ctx = WebhookContext(
            hook_id="test-delivery-1283",
            event_type=event_type,
            repository="test-repo",
            repository_full_name="my-org/test-repo",
        )
        return webhook.ctx

    @pytest.mark.asyncio
    async def test_process_skips_empty_pr(
        self,
        process_github_webhook: GithubWebhook,
        pull_request_payload: dict[str, Any],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """process() returns None for a commit-less PR and touches nothing downstream."""
        webhook = process_github_webhook
        ctx = self._prepare_webhook(webhook, pull_request_payload)
        mock_pr = self._pull_request([])

        with (
            patch("asyncio.to_thread", side_effect=self._to_thread_inline),
            patch.object(webhook, "get_pull_request", new=AsyncMock(return_value=mock_pr)),
            patch.object(webhook, "_clone_repository", new=AsyncMock()) as mock_clone,
            patch.object(webhook, "load_welcome_extra_info_from_file", new=AsyncMock()),
            patch(
                "webhook_server.libs.handlers.pull_request_handler.PullRequestHandler.process_pull_request_webhook_data",
                new=AsyncMock(),
            ) as mock_process_pr,
            patch.object(OwnersFileHandler, "initialize", new=AsyncMock()),
            caplog.at_level(logging.WARNING),
        ):
            result = await webhook.process()

        assert result is None
        # Nothing was resolved from a (non-existent) commit
        assert webhook.last_committer == "unknown"
        assert webhook.last_committer_id == 0
        assert webhook.pr_base_sha == ""
        assert webhook.pr_base_ref == ""
        assert webhook.pr_head_sha == ""
        # No clone, no owners handling, no handlers
        mock_clone.assert_not_awaited()
        mock_process_pr.assert_not_awaited()
        # The context step is closed so the delivery is logged as handled
        assert ctx.workflow_steps["webhook_routing"]["status"] == "completed"
        assert "Pull request #1283 has no commits" in caplog.text

    @pytest.mark.asyncio
    async def test_process_issue_comment_on_empty_pr_posts_notice(
        self,
        process_github_webhook: GithubWebhook,
        issue_comment_payload: dict[str, Any],
    ) -> None:
        """A command on a commit-less PR gets one explanatory comment and no command handling."""
        webhook = process_github_webhook
        ctx = self._prepare_webhook(webhook, issue_comment_payload, event_type="issue_comment")
        mock_pr = self._pull_request([])

        with (
            patch("asyncio.to_thread", side_effect=self._to_thread_inline),
            patch.object(webhook, "get_pull_request", new=AsyncMock(return_value=mock_pr)),
            patch.object(webhook, "_clone_repository", new=AsyncMock()) as mock_clone,
            patch("webhook_server.libs.github_api.IssueCommentHandler") as mock_issue_comment_handler,
        ):
            assert await webhook.process() is None

        mock_pr.create_issue_comment.assert_called_once_with(
            "This pull request has no commits, so commands are not processed."
        )
        mock_issue_comment_handler.assert_not_called()
        mock_clone.assert_not_awaited()
        assert ctx.workflow_steps["webhook_routing"]["status"] == "completed"

    @pytest.mark.asyncio
    async def test_process_issue_comment_notice_failure_is_logged(
        self,
        process_github_webhook: GithubWebhook,
        issue_comment_payload: dict[str, Any],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A missing issue-write permission must not fail the webhook delivery."""
        webhook = process_github_webhook
        ctx = self._prepare_webhook(webhook, issue_comment_payload, event_type="issue_comment")
        mock_pr = self._pull_request([])
        mock_pr.create_issue_comment = Mock(
            side_effect=GithubException(403, {"message": "Resource not accessible"}, {})
        )

        with (
            patch("asyncio.to_thread", side_effect=self._to_thread_inline),
            patch.object(webhook, "get_pull_request", new=AsyncMock(return_value=mock_pr)),
            patch.object(webhook, "_clone_repository", new=AsyncMock()),
            caplog.at_level(logging.WARNING),
        ):
            assert await webhook.process() is None

        mock_pr.create_issue_comment.assert_called_once()
        assert "Could not post no-commits notice" in caplog.text
        assert "403" in caplog.text
        # The traceback is what makes a swallowed GithubException debuggable
        notice_records = [r for r in caplog.records if "Could not post no-commits notice" in r.getMessage()]
        assert len(notice_records) == 1
        assert notice_records[0].exc_info is not None
        assert ctx.workflow_steps["webhook_routing"]["status"] == "completed"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("action", "body", "sender", "expect_notice"),
        [
            # api_users is set to {"myakove-bot", "deadlock1bot"} in the test body: another human
            # still gets the notice
            pytest.param("created", "/assign-reviewers", "myakove", True, id="command-from-other-human"),
            pytest.param(
                "created",
                "This pull request has no commits, so commands are not processed.",
                "myakove",
                False,
                id="loop-guard-prose-body-never-answered",
            ),
            pytest.param("created", "/assign-reviewers", "myakove-bot[bot]", False, id="app-bot-sender"),
            # This deployment posts as "myakove-bot" - a token user with no "[bot]" suffix.
            # Answering it would loop on our own notice, so the api_users logins are excluded too.
            pytest.param(
                "created",
                "/assign-reviewers",
                "myakove-bot",
                False,
                id="sender-is-api-user-without-[bot]-suffix-is-not-answered",
            ),
            # Regression: a second configured token must count as us even when the other
            # token was the one selected for this delivery by rate limit.
            pytest.param(
                "created",
                "/wip",
                "deadlock1bot",
                False,
                id="sender-is-non-selected-token-user-is-not-answered",
            ),
            pytest.param("edited", "/assign-reviewers", "myakove", False, id="edited-comment"),
            pytest.param("deleted", "/assign-reviewers", "myakove", False, id="deleted-comment"),
        ],
    )
    async def test_process_empty_pr_notice_gate(
        self,
        process_github_webhook: GithubWebhook,
        action: str,
        body: str,
        sender: str,
        expect_notice: bool,
    ) -> None:
        """Only a freshly created command from someone other than us earns the no-commits notice."""
        payload = self._issue_comment_payload(body=body, sender=sender, action=action)

        mock_pr = await self._process_empty_pr(
            process_github_webhook, payload, api_users=("myakove-bot", "deadlock1bot")
        )

        if expect_notice:
            mock_pr.create_issue_comment.assert_called_once_with(
                "This pull request has no commits, so commands are not processed."
            )
        else:
            mock_pr.create_issue_comment.assert_not_called()

    @pytest.mark.asyncio
    async def test_process_pull_request_event_with_command_body_posts_no_notice(
        self,
        process_github_webhook: GithubWebhook,
        pull_request_payload: dict[str, Any],
    ) -> None:
        """A command-looking body on a non-issue_comment delivery is still not answered."""
        payload = {**pull_request_payload, "comment": {"body": "/assign-reviewers"}}

        mock_pr = await self._process_empty_pr(process_github_webhook, payload, event_type="pull_request")

        mock_pr.create_issue_comment.assert_not_called()

    @pytest.mark.parametrize(
        ("event_type", "action", "body", "sender", "expected"),
        [
            pytest.param("issue_comment", "created", "/assign-reviewers", "myakove", True, id="all-conditions-met"),
            pytest.param("pull_request", "created", "/assign-reviewers", "myakove", False, id="wrong-event"),
            pytest.param("issue_comment", "edited", "/assign-reviewers", "myakove", False, id="not-created"),
            pytest.param("issue_comment", "created", "  /review", "myakove", True, id="stripped-command"),
            pytest.param("issue_comment", "created", "please /review", "myakove", False, id="prose-mentioning-command"),
            pytest.param("issue_comment", "created", "", "myakove", False, id="empty-body"),
            pytest.param("issue_comment", "created", "/review", "app[bot]", False, id="bot-sender"),
            pytest.param("issue_comment", "created", "/review", "app-bot", True, id="bare-bot-name-is-not-a-bot"),
        ],
    )
    def test_should_answer_empty_pr_command(
        self,
        process_github_webhook: GithubWebhook,
        event_type: str,
        action: str,
        body: str,
        sender: str,
        expected: bool,
    ) -> None:
        """Each of the four gate conditions is load-bearing on its own."""
        webhook = process_github_webhook
        webhook.github_event = event_type
        webhook.hook_data = self._issue_comment_payload(body=body, sender=sender, action=action)

        assert webhook._should_answer_empty_pr_command() is expected

    def test_should_answer_empty_pr_command_handles_payload_without_sender(
        self, process_github_webhook: GithubWebhook, issue_comment_payload: dict[str, Any]
    ) -> None:
        """A delivery without a sender key is answered (login defaults to empty, not a bot)."""
        process_github_webhook.github_event = "issue_comment"
        process_github_webhook.hook_data = issue_comment_payload

        assert process_github_webhook._should_answer_empty_pr_command() is True

    @pytest.mark.parametrize(
        ("api_users", "sender", "expected"),
        [
            pytest.param({"myakove-bot"}, "myakove-bot", False, id="sender-is-api-user"),
            pytest.param({"myakove-bot"}, "MyAkove-Bot", False, id="sender-is-api-user-different-casing"),
            pytest.param({"myakove-bot"}, "myakove", True, id="sender-is-different-user"),
            pytest.param(
                {"myakove-bot", "deadlock1bot"},
                "deadlock1bot",
                False,
                id="sender-is-non-selected-token-user",
            ),
            pytest.param(set(), "myakove-bot", True, id="no-api-users-bare-bot-name-is-answered"),
            pytest.param(set(), "app[bot]", False, id="no-api-users-bot-suffix-still-decides"),
        ],
    )
    def test_should_answer_empty_pr_command_never_answers_api_user(
        self,
        process_github_webhook: GithubWebhook,
        api_users: set[str],
        sender: str,
        expected: bool,
    ) -> None:
        """Every configured token login is treated as us, case-insensitively."""
        webhook = process_github_webhook
        webhook.github_event = "issue_comment"
        webhook.api_users = api_users
        webhook.hook_data = self._issue_comment_payload(body="/review", sender=sender)

        assert webhook._should_answer_empty_pr_command() is expected

    @pytest.mark.asyncio
    async def test_process_non_issue_comment_event_posts_no_notice(
        self,
        process_github_webhook: GithubWebhook,
        pull_request_payload: dict[str, Any],
    ) -> None:
        """Non-command events on a commit-less PR stay silent, as before."""
        webhook = process_github_webhook
        ctx = self._prepare_webhook(webhook, pull_request_payload)
        mock_pr = self._pull_request([])

        with (
            patch("asyncio.to_thread", side_effect=self._to_thread_inline),
            patch.object(webhook, "get_pull_request", new=AsyncMock(return_value=mock_pr)),
            patch.object(webhook, "_clone_repository", new=AsyncMock()),
            patch("webhook_server.libs.github_api.IssueCommentHandler") as mock_issue_comment_handler,
        ):
            assert await webhook.process() is None

        mock_pr.create_issue_comment.assert_not_called()
        mock_issue_comment_handler.assert_not_called()
        assert ctx.workflow_steps["webhook_routing"]["status"] == "completed"

    @pytest.mark.asyncio
    async def test_process_resolves_last_committer_from_commit(
        self,
        process_github_webhook: GithubWebhook,
        pull_request_payload: dict[str, Any],
    ) -> None:
        """Regression guard: a PR with one commit still resolves the committer and runs handlers."""
        webhook = process_github_webhook
        self._prepare_webhook(webhook, pull_request_payload)

        commit = Mock()
        commit.committer.login = "commit-author"
        commit.committer.id = 424242
        mock_pr = self._pull_request([commit])

        with (
            patch("asyncio.to_thread", side_effect=self._to_thread_inline),
            patch.object(webhook, "get_pull_request", new=AsyncMock(return_value=mock_pr)),
            patch.object(webhook, "_clone_repository", new=AsyncMock()),
            patch.object(webhook, "load_welcome_extra_info_from_file", new=AsyncMock()),
            patch(
                "webhook_server.libs.handlers.pull_request_handler.PullRequestHandler.process_pull_request_webhook_data",
                new=AsyncMock(),
            ) as mock_process_pr,
            patch.object(OwnersFileHandler, "initialize", new=AsyncMock()),
        ):
            assert await webhook._get_last_commit(pull_request=mock_pr) is commit
            result = await webhook.process()

        assert result is None
        assert webhook.last_commit is commit
        assert webhook.last_committer == "commit-author"
        assert webhook.last_committer_id == 424242
        mock_process_pr.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_get_last_commit_returns_none_without_commits(
        self, process_github_webhook: GithubWebhook, caplog: pytest.LogCaptureFixture
    ) -> None:
        """_get_last_commit() logs and returns None instead of raising IndexError."""
        mock_pr = self._pull_request([])

        with (
            patch("asyncio.to_thread", side_effect=self._to_thread_inline),
            caplog.at_level(logging.WARNING),
        ):
            assert await process_github_webhook._get_last_commit(pull_request=mock_pr) is None

        assert "Pull request #1283 has no commits" in caplog.text


class TestLoadWelcomeExtraInfoFromFile:
    """Tests for load_welcome_extra_info_from_file."""

    @pytest.fixture()
    def github_webhook(self, process_github_webhook: GithubWebhook) -> GithubWebhook:
        """Create a GithubWebhook instance for welcome extra info tests."""
        gw = process_github_webhook
        gw.welcome_extra_info = "config value"
        gw.repository = MagicMock()
        return gw

    @pytest.fixture(autouse=True)
    def patch_to_thread(self) -> Generator[None]:
        async def mock_to_thread(func: Any, *args: Any, **kwargs: Any) -> Any:
            return func(*args, **kwargs) if callable(func) else func

        with patch("asyncio.to_thread", side_effect=mock_to_thread):
            yield

    @pytest.mark.asyncio()
    async def test_load_from_file_success(self, github_webhook: GithubWebhook) -> None:
        """Test successful loading of welcome extra info from repository file."""
        content_file = MagicMock()
        content_file.size = 100
        content_file.decoded_content = b"# Custom welcome\nSome info"

        github_webhook.repository.get_contents.return_value = content_file
        await github_webhook.load_welcome_extra_info_from_file()

        assert github_webhook.welcome_extra_info == "# Custom welcome\nSome info"

    @pytest.mark.asyncio()
    async def test_load_from_file_too_large(self, github_webhook: GithubWebhook) -> None:
        """Test that oversized files are rejected with a warning."""
        content_file = MagicMock()
        content_file.size = 20000

        github_webhook.repository.get_contents.return_value = content_file
        await github_webhook.load_welcome_extra_info_from_file()

        assert github_webhook.welcome_extra_info == "config value"

    @pytest.mark.asyncio()
    async def test_load_from_file_not_found(self, github_webhook: GithubWebhook) -> None:
        """Test graceful handling when welcome message file does not exist."""
        github_webhook.repository.get_contents.side_effect = UnknownObjectException(404, "Not found", None)
        await github_webhook.load_welcome_extra_info_from_file()

        assert github_webhook.welcome_extra_info == "config value"

    @pytest.mark.asyncio()
    async def test_load_from_file_exception(self, github_webhook: GithubWebhook) -> None:
        """Test graceful handling of unexpected exceptions during file loading."""
        github_webhook.repository.get_contents.side_effect = Exception("API error")
        await github_webhook.load_welcome_extra_info_from_file()

        assert github_webhook.welcome_extra_info == "config value"

    @pytest.mark.asyncio()
    async def test_load_from_file_empty(self, github_webhook: GithubWebhook) -> None:
        """Test that empty file content is handled correctly."""
        content_file = MagicMock()
        content_file.size = 0
        content_file.decoded_content = b""

        github_webhook.repository.get_contents.return_value = content_file
        await github_webhook.load_welcome_extra_info_from_file()

        assert github_webhook.welcome_extra_info == ""

    @pytest.mark.asyncio()
    async def test_load_from_file_list_response(self, github_webhook: GithubWebhook) -> None:
        """Test handling of unexpected list response from GitHub API."""
        content_file = MagicMock()
        content_file.size = 50
        content_file.decoded_content = b"List content"

        github_webhook.repository.get_contents.return_value = [content_file]
        await github_webhook.load_welcome_extra_info_from_file()

        assert github_webhook.welcome_extra_info == "List content"

    @pytest.mark.asyncio()
    async def test_load_from_file_unicode_error(self, github_webhook: GithubWebhook) -> None:
        """Test handling of unicode decode errors in file content."""
        content_file = MagicMock()
        content_file.size = 10
        content_file.decoded_content = b"\xff\xfe invalid"

        github_webhook.repository.get_contents.return_value = content_file
        await github_webhook.load_welcome_extra_info_from_file()

        assert github_webhook.welcome_extra_info == "config value"


class TestAllowMergeCommandConfig:
    """Tests for the server-side-only resolution of merge-security config keys."""

    @pytest.fixture()
    def github_webhook(self, process_github_webhook: GithubWebhook) -> GithubWebhook:
        """Create a GithubWebhook instance for config resolution tests."""
        return process_github_webhook

    def test_allow_merge_command_ignores_repository_local_config(self, github_webhook: GithubWebhook) -> None:
        """A repo-local .github-webhook-server.yaml `allow-merge-command: true` cannot enable /merge.

        The opt-in is a server trust decision: it must resolve from the server's global and
        per-repository configuration only, never from the maintainer-controlled local file.
        """
        local_config = {"allow-merge-command": True}
        get_value_calls: list[tuple[str, dict[str, Any] | None]] = []

        def fake_get_value(
            value: str = "", return_on_none: Any = None, extra_dict: dict[str, Any] | None = None
        ) -> Any:
            get_value_calls.append((value, extra_dict))
            if value == "allow-merge-command":
                # Server configuration leaves the opt-in disabled
                return False
            return return_on_none

        github_webhook.config.get_value = MagicMock(side_effect=fake_get_value)
        github_webhook._repo_data_from_config(repository_config=local_config)

        assert github_webhook.allow_merge_command is False
        # The opt-in is resolved without the repository-local extra_dict...
        merge_command_extra_dicts = [
            extra_dict for value, extra_dict in get_value_calls if value == "allow-merge-command"
        ]
        assert merge_command_extra_dicts == [None]
        # ...while maintainer-controlled keys still see the local config
        verified_job_extra_dicts = [extra_dict for value, extra_dict in get_value_calls if value == "verified-job"]
        assert verified_job_extra_dicts == [local_config]

    def test_github_app_id_ignores_repository_local_config(self, github_webhook: GithubWebhook) -> None:
        """A repo-local github-app-id override must not change the server's app identity.

        The app the server authenticates as is fixed by the server-held JWT; trusting a
        repo-local override here would let a foreign app's check runs satisfy /merge.
        """
        local_config = {"github-app-id": 99999}
        get_value_calls: list[tuple[str, dict[str, Any] | None]] = []

        def fake_get_value(
            value: str = "", return_on_none: Any = None, extra_dict: dict[str, Any] | None = None
        ) -> Any:
            get_value_calls.append((value, extra_dict))
            if value == "github-app-id":
                # Server configuration pins the app identity
                return "12345"
            return return_on_none

        github_webhook.config.get_value = MagicMock(side_effect=fake_get_value)
        github_webhook._repo_data_from_config(repository_config=local_config)

        assert github_webhook.github_app_id == "12345"
        app_id_extra_dicts = [extra_dict for value, extra_dict in get_value_calls if value == "github-app-id"]
        assert app_id_extra_dicts == [None]

    def test_merge_command_method_ignores_repository_local_config(self, github_webhook: GithubWebhook) -> None:
        """A repo-local merge-command-method override must not change the server's merge policy."""
        local_config = {"merge-command-method": "rebase"}
        get_value_calls: list[tuple[str, dict[str, Any] | None]] = []

        def fake_get_value(
            value: str = "", return_on_none: Any = None, extra_dict: dict[str, Any] | None = None
        ) -> Any:
            get_value_calls.append((value, extra_dict))
            if value == "merge-command-method":
                return "squash"
            return return_on_none

        github_webhook.config.get_value = MagicMock(side_effect=fake_get_value)
        github_webhook._repo_data_from_config(repository_config=local_config)

        assert github_webhook.merge_command_method == "squash"
        method_extra_dicts = [extra_dict for value, extra_dict in get_value_calls if value == "merge-command-method"]
        assert method_extra_dicts == [None]


class TestWelcomeExtraInfoConfigGuard:
    """Tests for welcome-extra-info runtime guard in _repo_data_from_config."""

    @pytest.fixture()
    def github_webhook(self, process_github_webhook: GithubWebhook) -> GithubWebhook:
        """Create a GithubWebhook instance for config guard tests."""
        return process_github_webhook

    def test_config_welcome_extra_info_oversized(self, github_webhook: GithubWebhook) -> None:
        """Test that oversized config value is cleared by the guard using byte length."""
        # Use 2-byte UTF-8 characters (é) so 5121 chars = 10242 bytes > 10240 limit
        oversized_value = "é" * 5121
        github_webhook.config.get_value = MagicMock(
            side_effect=lambda value="", return_on_none=None, extra_dict=None: (
                oversized_value if value == "welcome-extra-info" else MagicMock()
            )
        )
        github_webhook._repo_data_from_config(repository_config={})
        assert github_webhook.welcome_extra_info == ""

    def test_config_welcome_extra_info_not_string(self, github_webhook: GithubWebhook) -> None:
        """Test that non-string config value is cleared by the guard."""
        github_webhook.config.get_value = MagicMock(
            side_effect=lambda value="", return_on_none=None, extra_dict=None: (
                12345 if value == "welcome-extra-info" else MagicMock()
            )
        )
        github_webhook._repo_data_from_config(repository_config={})
        assert github_webhook.welcome_extra_info == ""

    def test_config_welcome_extra_info_valid(self, github_webhook: GithubWebhook) -> None:
        """Test that valid config value is kept."""
        github_webhook.config.get_value = MagicMock(
            side_effect=lambda value="", return_on_none=None, extra_dict=None: (
                "Valid info" if value == "welcome-extra-info" else MagicMock()
            )
        )
        github_webhook._repo_data_from_config(repository_config={})
        assert github_webhook.welcome_extra_info == "Valid info"
