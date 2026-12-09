"""Tests for webhook_server.utils.webhook module."""

from concurrent.futures import Future
from typing import Any
from unittest.mock import Mock, patch

import pytest

from webhook_server.utils.webhook import create_webhook, process_github_webhook


class TestProcessGithubWebhook:
    """Test suite for process_github_webhook function."""

    @pytest.fixture
    def sample_data(self) -> dict[str, Any]:
        """Sample repository data for testing."""
        return {"name": "owner/test-repo", "events": ["push", "pull_request"]}

    @pytest.fixture
    def apis_dict(self) -> dict[str, dict[str, Any]]:
        """Sample APIs dictionary for testing."""
        return {"test-repo": {"api": Mock(), "user": "test-user"}}

    @pytest.fixture
    def mock_repo(self) -> Mock:
        """Mock GitHub repository object."""
        repo = Mock()
        repo.get_hooks.return_value = []
        repo.create_hook = Mock()
        return repo

    @pytest.mark.parametrize(
        ("data", "secret", "expected_config", "expected_events"),
        [
            pytest.param(
                {"name": "owner/test-repo", "events": ["push", "pull_request"]},
                None,
                {"url": "http://example.com", "content_type": "json"},
                ["push", "pull_request"],
                id="explicit-events-no-secret",
            ),
            pytest.param(
                {"name": "owner/test-repo", "events": ["push", "pull_request"]},
                "test-secret",  # pragma: allowlist secret
                {
                    "url": "http://example.com",
                    "content_type": "json",
                    "secret": "test-secret",  # pragma: allowlist secret
                },
                ["push", "pull_request"],
                id="with-secret",
            ),
            pytest.param(
                {"name": "owner/test-repo"},
                None,
                {"url": "http://example.com", "content_type": "json"},
                ["*"],
                id="default-events",
            ),
        ],
    )
    @patch("webhook_server.utils.webhook.get_github_repo_api")
    def test_create_new_hook(
        self,
        mock_get_repo_api: Mock,
        apis_dict: dict[str, dict[str, Any]],
        mock_repo: Mock,
        data: dict[str, Any],
        secret: str | None,
        expected_config: dict[str, str],
        expected_events: list[str],
    ) -> None:
        """Test creating a new webhook when none exists (with/without secret and default events)."""
        mock_get_repo_api.return_value = mock_repo

        success, message, _ = process_github_webhook(
            repository_name="test-repo",
            data=data,
            webhook_ip="http://example.com",
            apis_dict=apis_dict,
            secret=secret,
        )

        assert success is True
        assert "Create webhook is done" in message
        assert "test-user" in message
        assert "owner/test-repo" in message
        mock_repo.create_hook.assert_called_once_with(
            name="web",
            config=expected_config,
            events=expected_events,
            active=True,
        )

    @patch("webhook_server.utils.webhook.get_github_repo_api")
    def test_existing_hook_same_config_leaves_other_hooks_untouched(
        self,
        mock_get_repo_api: Mock,
        sample_data: dict[str, Any],
        apis_dict: dict[str, dict[str, Any]],
        mock_repo: Mock,
    ) -> None:
        """Test existing matching hook is left intact and non-matching hooks are ignored."""
        matching_hook = Mock()
        matching_hook.config = {"url": "http://example.com", "content_type": "json"}
        matching_hook.events = ["push", "pull_request"]

        non_matching_hook = Mock()
        non_matching_hook.config = {"url": "http://different.com", "content_type": "json"}

        mock_repo.get_hooks.return_value = [matching_hook, non_matching_hook]
        mock_get_repo_api.return_value = mock_repo

        success, message, _ = process_github_webhook(
            repository_name="test-repo",
            data=sample_data,
            webhook_ip="http://example.com",
            apis_dict=apis_dict,
        )

        assert success is True
        assert "Hook already exists" in message
        assert "test-user" in message
        matching_hook.delete.assert_not_called()
        matching_hook.edit.assert_not_called()
        non_matching_hook.delete.assert_not_called()
        mock_repo.create_hook.assert_not_called()

    @pytest.mark.parametrize(
        ("existing_config", "new_secret", "expected_config"),
        [
            pytest.param(
                {"url": "http://example.com", "content_type": "json"},
                "new-secret",  # pragma: allowlist secret
                {
                    "url": "http://example.com",
                    "content_type": "json",
                    "secret": "new-secret",  # pragma: allowlist secret
                },
                id="secret-added",
            ),
            pytest.param(
                {
                    "url": "http://example.com",
                    "content_type": "json",
                    "secret": "old-secret",  # pragma: allowlist secret
                },
                None,
                {"url": "http://example.com", "content_type": "json"},
                id="secret-removed",
            ),
        ],
    )
    @patch("webhook_server.utils.webhook.get_github_repo_api")
    def test_secret_change_recreates_hook(
        self,
        mock_get_repo_api: Mock,
        sample_data: dict[str, Any],
        apis_dict: dict[str, dict[str, Any]],
        mock_repo: Mock,
        existing_config: dict[str, str],
        new_secret: str | None,
        expected_config: dict[str, str],
    ) -> None:
        """Test adding or removing webhook secret deletes the old hook and creates a replacement."""
        existing_hook = Mock()
        existing_hook.config = existing_config
        mock_repo.get_hooks.return_value = [existing_hook]
        mock_get_repo_api.return_value = mock_repo

        success, _, _ = process_github_webhook(
            repository_name="test-repo",
            data=sample_data,
            webhook_ip="http://example.com",
            apis_dict=apis_dict,
            secret=new_secret,
        )

        assert success is True
        existing_hook.delete.assert_called_once()
        mock_repo.create_hook.assert_called_once_with(
            name="web",
            config=expected_config,
            events=["push", "pull_request"],
            active=True,
        )

    @pytest.mark.parametrize(
        ("hook_events", "config_events", "expect_update"),
        [
            pytest.param(["push"], ["push", "pull_request"], True, id="missing-event"),
            pytest.param(["*"], ["push", "pull_request"], True, id="wildcard-to-specific"),
            pytest.param(["push", "pull_request"], ["*"], True, id="specific-to-wildcard"),
            pytest.param(["pull_request", "push"], ["push", "pull_request"], False, id="same-events-different-order"),
        ],
    )
    @patch("webhook_server.utils.webhook.get_github_repo_api")
    def test_existing_hook_event_update(
        self,
        mock_get_repo_api: Mock,
        apis_dict: dict[str, dict[str, Any]],
        mock_repo: Mock,
        hook_events: list[str],
        config_events: list[str],
        expect_update: bool,
    ) -> None:
        """Test webhook event update/no-op for various existing vs configured event combinations."""
        existing_hook = Mock()
        existing_hook.config = {"url": "http://example.com", "content_type": "json"}
        existing_hook.events = hook_events

        mock_repo.get_hooks.return_value = [existing_hook]
        mock_get_repo_api.return_value = mock_repo

        success, message, _ = process_github_webhook(
            repository_name="test-repo",
            data={"name": "owner/test-repo", "events": config_events},
            webhook_ip="http://example.com",
            apis_dict=apis_dict,
        )

        assert success is True
        if expect_update:
            assert "Hook updated with new events" in message
            existing_hook.edit.assert_called_once_with(
                name="web",
                config={"url": "http://example.com", "content_type": "json"},
                events=sorted(set(config_events)),
                active=True,
            )
        else:
            assert "Hook already exists" in message
            existing_hook.edit.assert_not_called()
            existing_hook.delete.assert_not_called()

        mock_repo.create_hook.assert_not_called()

    def test_missing_api_returns_failure(self, sample_data: dict[str, Any]) -> None:
        """Test error handling when GitHub API is missing."""
        success, message, _ = process_github_webhook(
            repository_name="test-repo",
            data=sample_data,
            webhook_ip="http://example.com",
            apis_dict={"test-repo": {"user": "test-user"}},
        )

        assert success is False
        assert "Failed to get github api" in message
        assert "owner/test-repo" in message

    @patch("webhook_server.utils.webhook.get_github_repo_api")
    def test_repository_not_found_returns_failure(
        self,
        mock_get_repo_api: Mock,
        sample_data: dict[str, Any],
        apis_dict: dict[str, dict[str, Any]],
    ) -> None:
        """Test error handling when repository cannot be found."""
        mock_get_repo_api.return_value = None

        success, message, _ = process_github_webhook(
            repository_name="test-repo",
            data=sample_data,
            webhook_ip="http://example.com",
            apis_dict=apis_dict,
        )

        assert success is False
        assert "Could not find repository" in message
        assert "owner/test-repo" in message
        assert "test-user" in message

    @patch("webhook_server.utils.webhook.get_github_repo_api")
    def test_hooks_listing_error_returns_failure(
        self,
        mock_get_repo_api: Mock,
        sample_data: dict[str, Any],
        apis_dict: dict[str, dict[str, Any]],
        mock_repo: Mock,
    ) -> None:
        """Test error handling when listing hooks fails."""
        mock_repo.get_hooks.side_effect = Exception("Permission denied")
        mock_get_repo_api.return_value = mock_repo

        success, message, _ = process_github_webhook(
            repository_name="test-repo",
            data=sample_data,
            webhook_ip="http://example.com",
            apis_dict=apis_dict,
        )

        assert success is False
        assert "Could not list webhook" in message
        assert "Permission denied" in message
        assert "check token permissions" in message
        assert "test-user" in message


class TestCreateWebhook:
    """Test suite for create_webhook function."""

    @pytest.fixture
    def mock_config(self) -> Mock:
        """Mock Config object for testing."""
        config = Mock()
        config.root_data = {
            "webhook-ip": "http://example.com",
            "repositories": {
                "repo1": {"name": "owner/repo1", "events": ["push"]},
                "repo2": {"name": "owner/repo2", "events": ["pull_request"]},
            },
        }
        return config

    @pytest.fixture
    def apis_dict(self) -> dict[str, dict[str, Any]]:
        """Sample APIs dictionary for testing."""
        return {"repo1": {"api": Mock(), "user": "user1"}, "repo2": {"api": Mock(), "user": "user2"}}

    @pytest.mark.parametrize(
        "secret",
        [
            pytest.param(None, id="no-secret"),
            pytest.param("test-secret", id="with-secret"),  # pragma: allowlist secret
        ],
    )
    @patch("webhook_server.utils.webhook.LOGGER")
    @patch("webhook_server.utils.webhook.get_future_results")
    @patch("webhook_server.utils.webhook.ThreadPoolExecutor")
    @patch("webhook_server.utils.webhook.process_github_webhook")
    def test_create_webhook_submits_all_repositories(
        self,
        mock_process_webhook: Mock,
        mock_thread_pool: Mock,
        mock_get_results: Mock,
        mock_logger: Mock,
        mock_config: Mock,
        apis_dict: dict[str, dict[str, Any]],
        secret: str | None,
    ) -> None:
        """Test webhook creation submits one future per repository and forwards secret."""
        mock_executor = Mock()
        mock_thread_pool.return_value.__enter__.return_value = mock_executor
        future1, future2 = Mock(spec=Future), Mock(spec=Future)
        mock_executor.submit.side_effect = [future1, future2]

        create_webhook(config=mock_config, apis_dict=apis_dict, secret=secret)

        mock_logger.info.assert_called_with("Preparing webhook configuration")
        mock_thread_pool.assert_called_once()
        calls = mock_executor.submit.call_args_list
        assert len(calls) == 2
        assert calls[0][0][0] == mock_process_webhook
        assert calls[0][1] == {
            "repository_name": "repo1",
            "data": {"name": "owner/repo1", "events": ["push"]},
            "webhook_ip": "http://example.com",
            "apis_dict": apis_dict,
            "secret": secret,
        }
        assert calls[1][0][0] == mock_process_webhook
        assert calls[1][1] == {
            "repository_name": "repo2",
            "data": {"name": "owner/repo2", "events": ["pull_request"]},
            "webhook_ip": "http://example.com",
            "apis_dict": apis_dict,
            "secret": secret,
        }
        mock_get_results.assert_called_once_with(futures=[future1, future2])

    @patch("webhook_server.utils.webhook.get_future_results")
    @patch("webhook_server.utils.webhook.ThreadPoolExecutor")
    @patch("webhook_server.utils.webhook.process_github_webhook")
    def test_create_webhook_empty_repositories(
        self,
        mock_process_webhook: Mock,
        mock_thread_pool: Mock,
        mock_get_results: Mock,
        apis_dict: dict[str, dict[str, Any]],
    ) -> None:
        """Test webhook creation with no repositories submits nothing."""
        config = Mock()
        config.root_data = {"webhook-ip": "http://example.com", "repositories": {}}
        mock_executor = Mock()
        mock_thread_pool.return_value.__enter__.return_value = mock_executor

        create_webhook(config=config, apis_dict=apis_dict)

        mock_executor.submit.assert_not_called()
        mock_get_results.assert_called_once_with(futures=[])
