"""Tests for webhook_server.libs.handlers.push_handler module."""

from collections.abc import AsyncGenerator, Callable, Generator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest

from webhook_server.libs.handlers.push_handler import PushHandler


def _set_checkout_result(mock_checkout: Mock, result: tuple[bool, str, str, str]) -> None:
    """Configure the checkout mock to return an async context manager yielding result."""

    @asynccontextmanager
    async def _cm(*_args: Any, **_kwargs: Any) -> AsyncGenerator[tuple[bool, str, str, str]]:
        yield result

    mock_checkout.side_effect = lambda *_a, **_kw: _cm()


class TestPushHandler:
    """Test suite for PushHandler class."""

    @pytest.fixture(autouse=True)
    def run_github_calls_inline(self) -> Generator[AsyncMock]:
        """Run github_api_call targets inline so mocks never spawn worker threads."""

        async def _run_inline(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
            return fn(*args, **kwargs)

        with patch("asyncio.to_thread", new_callable=AsyncMock, side_effect=_run_inline) as mock_to_thread:
            yield mock_to_thread

    @pytest.fixture
    def push_handler(self) -> PushHandler:
        """Create a PushHandler instance with mocked dependencies."""
        webhook = Mock()
        webhook.hook_data = {"ref": "refs/tags/v1.0.0"}
        webhook.logger = Mock()
        webhook.log_prefix = "[TEST]"
        webhook.repository = Mock()
        webhook.pypi = {"token": "test-token"}
        webhook.build_and_push_container = True
        webhook.container_release = True
        webhook.clone_repo_dir = "/tmp/test-repo"
        webhook.slack_webhook_url = "https://hooks.slack.com/test"
        webhook.repository_name = "test-repo"
        webhook.container_repository_username = "test-user"
        webhook.container_repository_password = "test-password"  # pragma: allowlist secret
        webhook.token = "test-token"
        webhook.ctx = None
        webhook.custom_check_runs = []
        return PushHandler(webhook)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("ref", "pypi", "build_container", "release", "tag", "expect_pypi", "expect_container"),
        [
            pytest.param("refs/tags/v1.0.0", {"token": "t"}, True, True, "v1.0.0", True, True, id="tag-all"),
            pytest.param(
                "refs/tags/release/v1.0.0", {"token": "t"}, True, True, "release/v1.0.0", True, True, id="slash"
            ),
            pytest.param("refs/tags/v1.0.0", {}, True, True, "v1.0.0", False, True, id="no-pypi"),
            pytest.param("refs/tags/v1.0.0", {"token": "t"}, False, True, "v1.0.0", True, False, id="no-container"),
            pytest.param("refs/tags/v1.0.0", {"token": "t"}, True, False, "v1.0.0", True, False, id="no-release"),
            pytest.param("refs/heads/main", {"token": "t"}, True, True, None, False, False, id="non-tag"),
        ],
    )
    async def test_process_push_webhook_data(
        self,
        push_handler: PushHandler,
        ref: str,
        pypi: dict[str, str],
        build_container: bool,
        release: bool,
        tag: str | None,
        expect_pypi: bool,
        expect_container: bool,
    ) -> None:
        """Test tag dispatch to PyPI upload and container release across config combinations."""
        push_handler.hook_data["ref"] = ref
        push_handler.github_webhook.pypi = pypi
        push_handler.github_webhook.build_and_push_container = build_container
        push_handler.github_webhook.container_release = release

        with (
            patch.object(push_handler, "upload_to_pypi", new_callable=AsyncMock) as mock_upload,
            patch.object(push_handler.runner_handler, "run_build_container", new_callable=AsyncMock) as mock_build,
        ):
            await push_handler.process_push_webhook_data()

        if expect_pypi:
            mock_upload.assert_awaited_once_with(tag_name=tag)
        else:
            mock_upload.assert_not_awaited()
        if expect_container:
            mock_build.assert_awaited_once_with(push=True, set_check=False, tag=tag)
        else:
            mock_build.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("slack_url", ["https://hooks.slack.com/test", ""], ids=["with-slack", "without-slack"])
    async def test_upload_to_pypi_success(self, push_handler: PushHandler, slack_url: str) -> None:
        """Test upload_to_pypi checkout tag, command order, and Slack notification."""
        push_handler.github_webhook.slack_webhook_url = slack_url

        with (
            patch.object(push_handler.runner_handler, "_checkout_worktree") as mock_checkout,
            patch("webhook_server.libs.handlers.push_handler.run_command", new_callable=AsyncMock) as mock_run,
            patch("webhook_server.libs.handlers.push_handler.send_slack_message") as mock_slack,
        ):
            _set_checkout_result(mock_checkout, (True, "/tmp/worktree-path", "", ""))
            mock_run.side_effect = [(True, "", ""), (True, "package-1.0.0.tar.gz", ""), (True, "", ""), (True, "", "")]
            await push_handler.upload_to_pypi(tag_name="v1.0.0")

        mock_checkout.assert_called_once()
        assert mock_checkout.call_args.kwargs["checkout"] == "v1.0.0"
        cmds = [c.kwargs["command"] for c in mock_run.call_args_list]
        assert len(cmds) == 4
        assert "uv" in cmds[0] and "build" in cmds[0]
        assert "ls" in cmds[1]
        assert "twine check" in cmds[2]
        assert "twine upload" in cmds[3] and "package-1.0.0.tar.gz" in cmds[3]

        if slack_url:
            mock_slack.assert_called_once()
            kw = mock_slack.call_args.kwargs
            assert kw["webhook_url"] == slack_url
            assert "test-repo" in kw["message"] and "v1.0.0" in kw["message"] and "published to PYPI" in kw["message"]
            assert kw["logger"] == push_handler.logger and kw["log_prefix"] == push_handler.log_prefix
        else:
            mock_slack.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("checkout_result", "run_side_effect", "expected_title"),
        [
            pytest.param(
                (False, "/tmp/wt", "Clone failed", "Error details"), [], "Error details  Clone failed", id="clone"
            ),
            pytest.param((True, "/tmp/wt", "", ""), [(False, "Build failed", "Error")], "Build failed", id="build"),
            pytest.param(
                (True, "/tmp/wt", "", ""), [(True, "", ""), (False, "ls failed", "Error")], "ls failed", id="ls"
            ),
            pytest.param(
                (True, "/tmp/wt", "", ""),
                [(True, "", ""), (True, "pkg.tar.gz", ""), (False, "twine check failed", "Error")],
                "twine check failed",
                id="twine-check",
            ),
            pytest.param(
                (True, "/tmp/wt", "", ""),
                [(True, "", ""), (True, "pkg.tar.gz", ""), (True, "", ""), (False, "twine upload failed", "Error")],
                "twine upload failed",
                id="twine-upload",
            ),
        ],
    )
    async def test_upload_to_pypi_failures_create_issue(
        self,
        push_handler: PushHandler,
        checkout_result: tuple[bool, str, str, str],
        run_side_effect: list[tuple[bool, str, str]],
        expected_title: str,
    ) -> None:
        """Test that each failure stage during PyPI upload opens a sanitized GitHub issue."""
        with (
            patch.object(push_handler.runner_handler, "_checkout_worktree") as mock_checkout,
            patch("webhook_server.libs.handlers.push_handler.run_command", new_callable=AsyncMock) as mock_run,
            patch.object(push_handler.repository, "create_issue") as mock_create_issue,
        ):
            _set_checkout_result(mock_checkout, checkout_result)
            mock_run.side_effect = run_side_effect
            await push_handler.upload_to_pypi(tag_name="v1.0.0")

        mock_create_issue.assert_called_once()
        title = mock_create_issue.call_args.kwargs["title"]
        assert expected_title in title if checkout_result[0] else title == expected_title
