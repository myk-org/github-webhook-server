import contextlib
import logging
import os
import tempfile
import threading
from collections.abc import Awaitable, Callable, Generator, Iterator
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, call, patch

import pytest
from github import GithubException
from github.GithubException import UnknownObjectException
from simple_logger.logger import get_logger
from starlette.datastructures import Headers

from webhook_server.libs.exceptions import RepositoryNotFoundInConfigError
from webhook_server.libs.github_api import CountingRequester, GithubWebhook
from webhook_server.libs.handlers.owners_files_handler import OwnersFileHandler
from webhook_server.tests.conftest import TEST_GITHUB_TOKEN
from webhook_server.utils import helpers as helpers_module
from webhook_server.utils.constants import SECURITY_COMMITTER_IDENTITY_STR, SECURITY_SUSPICIOUS_PATHS_STR
from webhook_server.utils.context import WebhookContext
from webhook_server.utils.helpers import TokenProbe


async def _inline_to_thread(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run a to_thread target inline so mocks never reach a real worker thread."""
    return fn(*args, **kwargs)


@dataclass
class _WebhookDeps:
    config: Mock
    github_api: Mock
    repo: Mock
    app_api: Mock
    get_repo_api: Mock
    get_apis: Mock


@contextlib.contextmanager
def _patched_webhook_deps(
    *,
    token: str = "token",
    probe: TokenProbe | None = None,
    repo: Mock | None = None,
    app_api: Mock | None = None,
    get_value_side_effect: Callable[..., Any] | None = None,
    data_dir: str | None = None,
    api_list: list[tuple[Mock, str]] | None = None,
    github_api: Mock | None = None,
    patch_color: bool = True,
) -> Generator[_WebhookDeps]:
    """Patch GithubWebhook constructor dependencies without nested 6-level with-pyramids."""
    mock_github_api = github_api if github_api is not None else Mock()
    if github_api is None:
        mock_github_api.rate_limiting = [100, 5000]
        mock_github_api.get_user.return_value = Mock(login="test-user")
        mock_github_api.get_rate_limit.return_value.rate.remaining = 5000
    mock_repo = repo if repo is not None else Mock()
    if repo is None:
        mock_repo.clone_url = "https://github.com/org/test-repo.git"
        mock_repo.owner = Mock(login="test-owner")
        mock_repo.get_git_tree.return_value.tree = []
    mock_app_api = app_api if app_api is not None else Mock()
    selected_probe = probe if probe is not None else TokenProbe(login="apiuser", remaining=5000, limit=5000)

    with contextlib.ExitStack() as stack:
        mock_config_cls = stack.enter_context(patch("webhook_server.libs.github_api.Config"))
        mock_get_api = stack.enter_context(patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit"))
        mock_get_repo_api = stack.enter_context(patch("webhook_server.libs.github_api.get_github_repo_api"))
        mock_get_app_api = stack.enter_context(patch("webhook_server.libs.github_api.get_repository_github_app_api"))
        if patch_color:
            stack.enter_context(
                patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix", return_value="test-repo")
            )
        mock_get_apis = stack.enter_context(patch("webhook_server.libs.github_api.get_apis_and_tokes_from_config"))

        cfg = mock_config_cls.return_value
        cfg.repository = True
        cfg.repository_local_data.return_value = {}
        if data_dir is not None:
            cfg.data_dir = data_dir
        if get_value_side_effect is not None:
            cfg.get_value.side_effect = get_value_side_effect
        mock_get_api.return_value = (mock_github_api, token, selected_probe)
        mock_get_repo_api.return_value = mock_repo
        mock_get_app_api.return_value = mock_app_api
        mock_get_apis.return_value = api_list if api_list is not None else []
        yield _WebhookDeps(
            config=cfg,
            github_api=mock_github_api,
            repo=mock_repo,
            app_api=mock_app_api,
            get_repo_api=mock_get_repo_api,
            get_apis=mock_get_apis,
        )


def _mock_pr(
    *,
    number: int = 42,
    head_sha: str = "abc123",
    base_ref: str = "main",
    base_sha: str = "base123",
    state: str = "open",
) -> Mock:
    pr = Mock()
    pr.number = number
    pr.title = "Test PR"
    pr.draft = False
    pr.state = state
    pr.user.login = "testuser"
    pr.base.ref = base_ref
    pr.base.sha = base_sha
    pr.head.sha = head_sha
    pr.get_commits.return_value = [Mock()]
    pr.get_files.return_value = []
    return pr


def _manifest_webhook_patches() -> contextlib.AbstractContextManager[Any]:
    """Context manager for tests using the manifest config fixture directory."""
    mock_api = Mock()
    mock_api.rate_limiting = [100, 5000]
    mock_api.get_user.return_value = Mock(login="test-user")
    mock_api.get_rate_limit.return_value = Mock(rate=Mock(remaining=4990))
    mock_repo = Mock()
    mock_repo.clone_url = "https://github.com/test/repo.git"
    stack = contextlib.ExitStack()
    stack.enter_context(patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"}))
    stack.enter_context(patch("webhook_server.libs.github_api.get_github_repo_api", return_value=mock_repo))
    stack.enter_context(patch("webhook_server.libs.github_api.get_repository_github_app_api", return_value=Mock()))
    stack.enter_context(
        patch(
            "webhook_server.libs.github_api.get_api_with_highest_rate_limit",
            return_value=(mock_api, "TOKEN", TokenProbe(login="USER", remaining=5000, limit=5000)),
        )
    )
    stack.enter_context(patch("webhook_server.utils.helpers.get_apis_and_tokes_from_config", return_value=[]))
    stack.enter_context(patch("webhook_server.libs.config.Config.repository_local_data", return_value={}))
    stack.enter_context(patch("webhook_server.libs.github_api.GithubWebhook.get_api_users", return_value=()))
    return stack


class TestGithubWebhook:
    """Test suite for GitHub webhook processing and API integration."""

    @pytest.fixture
    def webhook_headers(self) -> Headers:
        return Headers({
            "X-GitHub-Event": "pull_request",
            "X-GitHub-Delivery": "test-delivery-123",
            "Content-Type": "application/json",
        })

    @pytest.fixture
    def pull_request_payload(self) -> dict[str, Any]:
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
    def issue_comment_payload(self) -> dict[str, Any]:
        return {
            "action": "created",
            "repository": {"name": "test-repo", "full_name": "my-org/test-repo"},
            "issue": {"number": 123, "pull_request": {"url": "https://api.github.com/repos/test/pull/123"}},
            "comment": {"body": "/retest all", "user": {"login": "testuser"}},
        }

    @pytest.fixture
    def minimal_hook_data(self) -> dict[str, Any]:
        return {"repository": {"name": "test-repo", "full_name": "org/test-repo"}, "number": 1}

    @pytest.fixture
    def minimal_headers(self) -> Headers:
        return Headers({"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": "abc"})

    @pytest.fixture
    def logger(self) -> logging.Logger:
        return get_logger(name="test")

    @pytest.fixture
    def get_value_side_effect(self) -> Callable[..., object]:
        defaults: dict[str, Any] = {
            "mask-sensitive-data": True,
            "container": {},
            "pypi": {},
            "tox": {},
            "verified-job": True,
            "custom-check-runs": [],
        }

        def _get_value_side_effect(value: str, *_args: object, **_kwargs: object) -> Any:
            return defaults.get(value)

        return _get_value_side_effect

    def test_init_success_populates_attributes_and_apis(
        self, minimal_hook_data: dict[str, Any], minimal_headers: Headers, logger: logging.Logger
    ) -> None:
        probe = TokenProbe(login="apiuser", remaining=5000, limit=5000, user_id=123456)
        with _patched_webhook_deps(probe=probe) as deps:
            gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)

        assert gh.repository_name == "test-repo"
        assert gh.repository_full_name == "org/test-repo"
        assert gh.github_event == "pull_request"
        assert gh.x_github_delivery == "abc"
        assert gh.api_user == "apiuser"
        assert gh.api_user_id == 123456
        assert gh.token == "token"
        assert gh.log_prefix
        assert deps.get_repo_api.call_count == 2
        assert gh.repository is deps.repo
        assert gh.repository_by_github_app is deps.repo

    @patch("webhook_server.libs.github_api.Config")
    def test_init_missing_repo_raises(
        self,
        mock_config: Mock,
        minimal_hook_data: dict[str, Any],
        minimal_headers: Headers,
        logger: logging.Logger,
    ) -> None:
        mock_config.return_value.repository = "repo"
        mock_config.return_value.repository_data = {}
        with pytest.raises(RepositoryNotFoundInConfigError):
            GithubWebhook(minimal_hook_data, minimal_headers, logger)

    @pytest.mark.parametrize(
        ("api_tuple", "repo_obj", "app_api", "has_repo", "repo_is_none", "has_app_repo"),
        [
            pytest.param((None, None, None), Mock(), Mock(), False, False, False, id="no-api-token"),
            pytest.param(
                (Mock(), "token", TokenProbe(login="apiuser", remaining=5000, limit=5000)),
                Mock(),
                None,
                True,
                False,
                False,
                id="no-github-app-api",
            ),
            pytest.param(
                (Mock(), "token", TokenProbe(login="apiuser", remaining=5000, limit=5000)),
                None,
                None,
                True,
                True,
                False,
                id="no-repository-objects",
            ),
        ],
    )
    def test_init_missing_api_or_repo_objects(
        self,
        minimal_hook_data: dict[str, Any],
        minimal_headers: Headers,
        logger: logging.Logger,
        api_tuple: tuple[Any, Any, Any],
        repo_obj: Mock | None,
        app_api: Mock | None,
        has_repo: bool,
        repo_is_none: bool,
        has_app_repo: bool,
    ) -> None:
        with (
            patch("webhook_server.libs.github_api.Config") as mock_config,
            patch("webhook_server.libs.github_api.get_api_with_highest_rate_limit", return_value=api_tuple),
            patch("webhook_server.libs.github_api.get_github_repo_api", return_value=repo_obj),
            patch("webhook_server.libs.github_api.get_repository_github_app_api", return_value=app_api),
            patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix", return_value="test-repo"),
        ):
            mock_config.return_value.repository = True
            mock_config.return_value.repository_local_data.return_value = {}
            gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)

        assert hasattr(gh, "repository") is has_repo
        if has_repo:
            assert (gh.repository is None) is repo_is_none
        assert hasattr(gh, "repository_by_github_app") is has_app_repo

    @pytest.mark.parametrize("event_name", ["ping", "unsupported_event"])
    @pytest.mark.asyncio
    async def test_process_ignored_events(
        self, minimal_hook_data: dict[str, Any], logger: logging.Logger, event_name: str
    ) -> None:
        with _patched_webhook_deps():
            headers = Headers({"X-GitHub-Event": event_name, "X-GitHub-Delivery": "abc"})
            gh = GithubWebhook(minimal_hook_data, headers, logger)
            assert await gh.process() is None

    @pytest.mark.parametrize(
        ("event_name", "handler_target"),
        [
            pytest.param(
                "pull_request",
                "webhook_server.libs.handlers.pull_request_handler.PullRequestHandler.process_pull_request_webhook_data",
                id="pull-request",
            ),
            pytest.param(
                "issue_comment",
                "webhook_server.libs.handlers.issue_comment_handler.IssueCommentHandler.process_comment_webhook_data",
                id="issue-comment",
            ),
            pytest.param(
                "pull_request_review",
                "webhook_server.libs.handlers.pull_request_review_handler.PullRequestReviewHandler.process_pull_request_review_webhook_data",
                id="pull-request-review",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_process_routes_pr_events_to_handler(
        self,
        pull_request_payload: dict[str, Any],
        issue_comment_payload: dict[str, Any],
        event_name: str,
        handler_target: str,
    ) -> None:
        payloads: dict[str, dict[str, Any]] = {
            "pull_request": pull_request_payload,
            "issue_comment": issue_comment_payload,
            "pull_request_review": {
                **pull_request_payload,
                "action": "submitted",
                "review": {"user": {"login": "reviewer1"}, "state": "approved", "body": "LGTM"},
            },
        }
        mock_pr = _mock_pr(number=123)

        with (
            _manifest_webhook_patches(),
            patch(handler_target, new=AsyncMock(return_value=None)) as mock_handler,
        ):
            headers = Headers({"X-GitHub-Event": event_name, "X-GitHub-Delivery": "abc"})
            webhook = GithubWebhook(hook_data=payloads[event_name], headers=headers, logger=Mock())
            with (
                patch.object(webhook, "get_pull_request", new=AsyncMock(return_value=mock_pr)),
                patch.object(webhook, "_clone_repository", new=AsyncMock(return_value=None)),
                patch.object(OwnersFileHandler, "initialize", new=AsyncMock(return_value=None)),
            ):
                await webhook.process()

        mock_handler.assert_awaited_once()

    @pytest.mark.parametrize(
        ("event_name", "payload_base_ref", "payload_base_sha", "live_base_ref", "live_base_sha", "expected"),
        [
            pytest.param(
                "pull_request",
                "main",
                "base-sha-from-payload",
                "main",
                "api-base-sha-unused",
                ("main", "base-sha-from-payload", "head-sha-from-payload"),
                id="same-target-uses-payload-shas",
            ),
            pytest.param(
                "pull_request",
                "old-target",
                "old-target-sha",
                "new-target",
                "new-target-live-sha",
                ("new-target", "new-target-live-sha", "head-sha-from-payload"),
                id="retargeted-pr-uses-live-base",
            ),
            pytest.param(
                "issue_comment",
                None,
                None,
                "api-base-ref-fallback",
                "api-base-sha-fallback",
                ("api-base-ref-fallback", "api-base-sha-fallback", "api-head-sha-fallback"),
                id="non-pr-event-falls-back-to-api",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_pr_sha_storage(
        self,
        pull_request_payload: dict[str, Any],
        issue_comment_payload: dict[str, Any],
        event_name: str,
        payload_base_ref: str | None,
        payload_base_sha: str | None,
        live_base_ref: str,
        live_base_sha: str,
        expected: tuple[str, str, str],
    ) -> None:
        if event_name == "pull_request":
            payload = pull_request_payload
            payload["pull_request"]["base"]["ref"] = payload_base_ref
            payload["pull_request"]["base"]["sha"] = payload_base_sha
            payload["pull_request"]["head"]["sha"] = "head-sha-from-payload"
            handler_path = (
                "webhook_server.libs.handlers.pull_request_handler.PullRequestHandler.process_pull_request_webhook_data"
            )
        else:
            payload = issue_comment_payload
            handler_path = (
                "webhook_server.libs.handlers.issue_comment_handler.IssueCommentHandler.process_comment_webhook_data"
            )

        mock_pr = _mock_pr(base_ref=live_base_ref, base_sha=live_base_sha, head_sha="api-head-sha-fallback")

        with (
            _manifest_webhook_patches(),
            patch("asyncio.to_thread", side_effect=_inline_to_thread),
            patch(handler_path, new=AsyncMock(return_value=None)),
        ):
            webhook = GithubWebhook(hook_data=payload, headers=Headers({"X-GitHub-Event": event_name}), logger=Mock())
            with (
                patch.object(webhook, "get_pull_request", new=AsyncMock(return_value=mock_pr)),
                patch.object(webhook, "_clone_repository", new=AsyncMock(return_value=None)),
                patch.object(OwnersFileHandler, "initialize", new=AsyncMock(return_value=None)),
            ):
                await webhook.process()

        assert (webhook.pr_base_ref, webhook.pr_base_sha, webhook.pr_head_sha) == expected
        assert webhook.pull_request is mock_pr

    @pytest.mark.parametrize(
        ("initial_login", "slug_effect", "expected_login", "expect_slug_call", "expect_exception_log"),
        [
            pytest.param("", "manage-repositories-app", "manage-repositories-app[bot]", True, False, id="from-slug"),
            pytest.param("existing-app[bot]", "other-app", "existing-app[bot]", False, False, id="already-set"),
            pytest.param("", Exception("PEM not found"), "", True, True, id="slug-failure"),
        ],
    )
    @pytest.mark.asyncio
    async def test_process_app_bot_login_resolution(
        self,
        pull_request_payload: dict[str, Any],
        initial_login: str,
        slug_effect: Any,
        expected_login: str,
        expect_slug_call: bool,
        expect_exception_log: bool,
    ) -> None:
        slug_patch = (
            patch("webhook_server.libs.github_api.get_github_app_slug", side_effect=slug_effect)
            if isinstance(slug_effect, Exception)
            else patch("webhook_server.libs.github_api.get_github_app_slug", return_value=slug_effect)
        )
        mock_logger = Mock()
        with _manifest_webhook_patches(), slug_patch as mock_get_slug:
            webhook = GithubWebhook(
                hook_data=pull_request_payload,
                headers=Headers({"X-GitHub-Event": "unsupported_event"}),
                logger=mock_logger,
            )
            webhook.app_bot_login = initial_login
            await webhook.process()

        assert webhook.app_bot_login == expected_login
        assert mock_get_slug.called is expect_slug_call
        assert mock_logger.exception.called is expect_exception_log

    def test_prepare_log_prefix_with_color_file(self, minimal_headers: Headers, logger: logging.Logger) -> None:
        with tempfile.TemporaryDirectory() as temp_dir, _patched_webhook_deps(data_dir=temp_dir, patch_color=False):
            hook_data = {"repository": {"name": "test-repo", "full_name": "test-repo"}}
            webhook = GithubWebhook(hook_data, minimal_headers, logger)
            result1 = webhook.prepare_log_prefix()
            result2 = webhook.prepare_log_prefix()
            assert os.path.exists(os.path.join(temp_dir, "log-colors.json"))
            assert result1 is not None
            assert result2 is not None

    @pytest.mark.asyncio
    async def test_process_check_run_event_and_no_pr_found(self) -> None:
        headers = Headers({"X-GitHub-Event": "check_run", "X-GitHub-Delivery": "abc"})
        check_run_data = {
            "action": "completed",
            "repository": {"name": "test-repo", "full_name": "org/test-repo"},
            "check_run": {"name": "test-check", "head_sha": "abc123", "status": "completed", "conclusion": "success"},
        }
        mock_pr = _mock_pr(head_sha="abc123")

        with tempfile.TemporaryDirectory() as temp_dir, _patched_webhook_deps(data_dir=temp_dir) as deps:
            deps.repo.get_pulls.return_value = [mock_pr]
            deps.repo.get_pull.return_value = mock_pr

            async def _immediate_schedule(
                repo_full_name: str,
                pr_number: int,
                callback: Callable[[], Awaitable[None]],
                logger: logging.Logger,
                log_prefix: str,
            ) -> None:
                await callback()

            with (
                patch("webhook_server.libs.github_api.CheckRunHandler") as mock_check_handler,
                patch("webhook_server.libs.github_api.PullRequestHandler") as mock_pr_handler,
                patch("webhook_server.libs.github_api.is_stale_for_pr", new_callable=AsyncMock, return_value=False),
                patch("webhook_server.libs.github_api._merge_check_debouncer") as mock_debouncer,
            ):
                mock_check_handler.return_value.process_pull_request_check_run_webhook_data = AsyncMock(
                    return_value=True
                )
                mock_pr_handler.return_value.check_if_can_be_merged = AsyncMock(return_value=None)
                mock_debouncer.schedule = AsyncMock(side_effect=_immediate_schedule)

                webhook = GithubWebhook(check_run_data, headers, Mock())
                with (
                    patch.object(webhook, "_clone_repository", new=AsyncMock(return_value=None)),
                    patch.object(OwnersFileHandler, "initialize", new=AsyncMock(return_value=None)),
                ):
                    await webhook.process()

                mock_check_handler.return_value.process_pull_request_check_run_webhook_data.assert_awaited_once()
                mock_pr_handler.return_value.check_if_can_be_merged.assert_awaited_once()

            # No open PRs -> returns None cleanly
            deps.repo.get_pulls.return_value = []
            orphan_data = {
                **check_run_data,
                "check_run": {**check_run_data["check_run"], "head_sha": "orphan_sha", "pull_requests": []},
            }
            assert await GithubWebhook(orphan_data, headers, Mock()).process() is None

    @pytest.mark.parametrize(
        ("event_name", "payload"),
        [
            pytest.param(
                "check_run",
                {
                    "action": "completed",
                    "repository": {"name": "test-repo", "full_name": "org/test-repo"},
                    "check_run": {
                        "name": "test-check",
                        "head_sha": "old_sha",
                        "status": "completed",
                        "conclusion": "success",
                    },
                },
                id="stale-check-run",
            ),
            pytest.param(
                "pull_request",
                {
                    "action": "synchronize",
                    "before": "old_before",
                    "after": "old_after",
                    "repository": {"name": "test-repo", "full_name": "org/test-repo"},
                    "pull_request": {
                        "number": 42,
                        "title": "Test PR",
                        "user": {"login": "testuser"},
                        "base": {"ref": "main", "sha": "base123"},
                        "head": {"sha": "old_after"},
                    },
                },
                id="stale-synchronize",
            ),
            pytest.param(
                "status",
                {
                    "state": "success",
                    "context": "pre-commit.ci",
                    "sha": "old_sha",
                    "repository": {"name": "test-repo", "full_name": "org/test-repo"},
                },
                id="stale-status",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_process_stale_events_skip_clone_and_handlers(self, event_name: str, payload: dict[str, Any]) -> None:
        headers = Headers({"X-GitHub-Event": event_name, "X-GitHub-Delivery": "abc"})
        mock_pr = _mock_pr(head_sha="new_sha")

        with (
            tempfile.TemporaryDirectory() as temp_dir,
            _patched_webhook_deps(data_dir=temp_dir),
            patch("webhook_server.libs.github_api.is_stale_for_pr", new_callable=AsyncMock, return_value=True),
            patch("webhook_server.libs.github_api.CheckRunHandler") as mock_check_handler,
            patch("webhook_server.libs.github_api.PullRequestHandler") as mock_pr_handler,
        ):
            webhook = GithubWebhook(payload, headers, Mock())
            with (
                patch.object(webhook, "_clone_repository", new=AsyncMock(return_value=None)) as mock_clone,
                patch.object(webhook, "get_pull_request", new=AsyncMock(return_value=mock_pr)),
            ):
                await webhook.process()

            mock_clone.assert_not_awaited()
            mock_check_handler.assert_not_called()
            mock_pr_handler.assert_not_called()

    @pytest.mark.parametrize(
        ("mode", "expected_found", "expected_verified"),
        [
            pytest.param("match", True, True, id="fast-path-match"),
            pytest.param("stale", False, False, id="fast-path-stale"),
            pytest.param("fallback", True, False, id="fast-path-exception-fallback"),
        ],
    )
    @pytest.mark.asyncio
    async def test_get_pull_request_check_run_fast_path(
        self, mode: str, expected_found: bool, expected_verified: bool
    ) -> None:
        check_run_data = {
            "repository": {"name": "test-repo", "full_name": "org/test-repo"},
            "check_run": {
                "name": "test-check",
                "head_sha": "abc123",  # pragma: allowlist secret
                "pull_requests": [{"number": 42}],
            },
        }
        headers = Headers({"X-GitHub-Event": "check_run", "X-GitHub-Delivery": "abc"})
        mock_pr = _mock_pr(head_sha="abc123" if mode != "stale" else "new_sha")

        with tempfile.TemporaryDirectory() as temp_dir, _patched_webhook_deps(data_dir=temp_dir) as deps:
            if mode == "match":
                deps.repo.get_pull.return_value = mock_pr
                deps.repo.get_pulls = Mock(side_effect=AssertionError("should not be called"))
            elif mode == "stale":
                deps.repo.get_pull.return_value = mock_pr
            else:
                deps.repo.get_pull.side_effect = Exception("API error")
                deps.repo.get_pulls.return_value = [mock_pr]

            webhook = GithubWebhook(check_run_data, headers, Mock())
            with patch("asyncio.to_thread", side_effect=_inline_to_thread):
                result = await webhook.get_pull_request()

        assert result == (mock_pr if expected_found else None)
        assert webhook._check_run_sha_verified is expected_verified

    @pytest.mark.asyncio
    async def test_recheck_merge_eligibility_debounced(self) -> None:
        hook_data = {"repository": {"name": "test-repo", "full_name": "org/test-repo"}}
        headers = Headers({"X-GitHub-Event": "status", "X-GitHub-Delivery": "abc"})

        async def _immediate_schedule(
            repo_full_name: str,
            pr_number: int,
            callback: Callable[[], Awaitable[None]],
            logger: logging.Logger,
            log_prefix: str,
        ) -> None:
            await callback()

        with (
            tempfile.TemporaryDirectory() as temp_dir,
            _patched_webhook_deps(data_dir=temp_dir),
            patch("webhook_server.libs.github_api._merge_check_debouncer") as mock_debouncer,
        ):
            mock_debouncer.schedule = AsyncMock(side_effect=_immediate_schedule)
            webhook = GithubWebhook(hook_data, headers, Mock())
            with patch.object(webhook, "_recheck_merge_eligibility", new=AsyncMock()) as mock_recheck:
                await webhook._recheck_merge_eligibility_debounced(_mock_pr())

        mock_debouncer.schedule.assert_called_once()
        mock_recheck.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("state", "should_recheck"),
        [("success", True), ("pending", False), ("failure", True), ("error", True)],
    )
    async def test_process_status_event(self, state: str, should_recheck: bool) -> None:
        status_data = {
            "state": state,
            "context": "pre-commit.ci",
            "sha": "abc123",
            "repository": {"name": "test-repo", "full_name": "org/test-repo"},
        }
        headers = Headers({"X-GitHub-Event": "status", "X-GitHub-Delivery": "abc"})
        mock_pr = _mock_pr(head_sha="abc123")

        with (
            tempfile.TemporaryDirectory() as temp_dir,
            _patched_webhook_deps(data_dir=temp_dir),
            patch("webhook_server.libs.github_api.PullRequestHandler") as mock_pr_handler,
            patch("webhook_server.libs.github_api.is_stale_for_pr", new_callable=AsyncMock, return_value=False),
            patch("webhook_server.libs.github_api.OwnersFileHandler") as mock_owners_handler,
            patch.object(GithubWebhook, "_clone_repository", new_callable=AsyncMock) as mock_clone,
        ):
            mock_pr_handler.return_value.check_if_can_be_merged = AsyncMock(return_value=None)
            mock_owners_instance = Mock()
            mock_owners_instance.initialize = AsyncMock(return_value=mock_owners_instance)
            mock_owners_handler.return_value = mock_owners_instance

            webhook = GithubWebhook(status_data, headers, Mock())
            webhook._recheck_merge_eligibility_debounced = webhook._recheck_merge_eligibility

            with (
                patch.object(webhook, "get_api_users", new_callable=AsyncMock, return_value=()) as mock_add_api_users,
                patch.object(webhook, "get_pull_request", new_callable=AsyncMock, return_value=mock_pr) as mock_get_pr,
            ):
                await webhook.process()

            if should_recheck:
                mock_add_api_users.assert_awaited_once()
                mock_get_pr.assert_awaited()
                mock_clone.assert_awaited_once()
                mock_pr_handler.return_value.check_if_can_be_merged.assert_awaited_once()
            else:
                mock_add_api_users.assert_not_awaited()
                mock_get_pr.assert_not_awaited()
                mock_clone.assert_not_awaited()
                mock_pr_handler.assert_not_called()

    @pytest.mark.parametrize(
        "scenario",
        ["fast-path-match", "fast-path-stale", "no-open-prs", "closed-pr-skipped", "slow-path-fallback"],
    )
    @pytest.mark.asyncio
    async def test_get_pull_request_status(self, scenario: str) -> None:
        """Status event PR resolution across fast-path match/stale/empty/closed-skip and slow-path fallback."""
        sha = "status-sha-123"
        status_data: dict[str, Any] = {
            "state": "success",
            "context": "ci/test",
            "sha": sha,
            "repository": {"name": "test-repo", "full_name": "org/test-repo"},
        }
        if scenario == "fast-path-match":
            status_data["commit"] = {"sha": sha}
        headers = Headers({"X-GitHub-Event": "status", "X-GitHub-Delivery": "abc"})
        open_pr = _mock_pr(head_sha=sha, state="open")
        stale_pr = _mock_pr(head_sha="newer-sha", state="open")
        closed_pr = _mock_pr(head_sha=sha, state="closed")

        with tempfile.TemporaryDirectory() as temp_dir, _patched_webhook_deps(data_dir=temp_dir) as deps:
            mock_commit = Mock()
            if scenario == "fast-path-match":
                mock_commit.get_pulls.return_value = [open_pr]
                deps.repo.get_commit.return_value = mock_commit
                deps.repo.get_pulls = Mock(side_effect=AssertionError("should not be called"))
                expected = open_pr
            elif scenario == "fast-path-stale":
                mock_commit.get_pulls.return_value = [stale_pr]
                deps.repo.get_commit.return_value = mock_commit
                expected = None
            elif scenario == "no-open-prs":
                mock_commit.get_pulls.return_value = []
                deps.repo.get_commit.return_value = mock_commit
                expected = None
            elif scenario == "closed-pr-skipped":
                mock_commit.get_pulls.return_value = [closed_pr, open_pr]
                deps.repo.get_commit.return_value = mock_commit
                expected = open_pr
            else:
                deps.repo.get_commit.side_effect = Exception("API error")
                deps.repo.get_pulls.return_value = [open_pr]
                expected = open_pr

            gh = GithubWebhook(status_data, headers, Mock())
            with patch("asyncio.to_thread", side_effect=_inline_to_thread):
                result = await gh.get_pull_request()

        assert result == expected
        if scenario == "fast-path-match":
            deps.repo.get_commit.assert_called_once_with(sha)
            mock_commit.get_pulls.assert_called_once()

    @pytest.mark.parametrize("mode", ["by-number", "github-exception", "by-commit"])
    @pytest.mark.asyncio
    async def test_get_pull_request_lookup(
        self, minimal_hook_data: dict[str, Any], minimal_headers: Headers, logger: logging.Logger, mode: str
    ) -> None:
        mock_pr = _mock_pr()
        hook_data = (
            {"repository": {"name": "test-repo", "full_name": "my-org/test-repo"}, "commit": {"sha": "abc123"}}
            if mode == "by-commit"
            else minimal_hook_data
        )
        with _patched_webhook_deps() as deps:
            if mode == "by-number":
                deps.repo.get_pull.return_value = mock_pr
            elif mode == "github-exception":
                deps.repo.get_pull.side_effect = GithubException(404, "Not found")
            else:
                deps.repo.get_commit.return_value.get_pulls.return_value = [mock_pr]

            gh = GithubWebhook(hook_data, minimal_headers, logger)
            result = await gh.get_pull_request(number=123 if mode == "by-number" else None)

        if mode == "by-number":
            assert result == mock_pr
            deps.repo.get_pull.assert_called_once_with(123)
        elif mode == "github-exception":
            assert result is None
        else:
            assert result == mock_pr

    @pytest.mark.parametrize(
        ("kwargs", "expected"),
        [
            pytest.param({"tag": "v1.0.0"}, "test-repo:v1.0.0", id="explicit-tag"),
            pytest.param({"pull_request": Mock(number=123)}, "test-repo:pr-123", id="open-pr"),
            pytest.param(
                {"is_merged": True, "pull_request": Mock(base=Mock(ref="develop"))},
                "test-repo:develop",
                id="merged-pr",
            ),
            pytest.param({}, None, id="no-args"),
        ],
    )
    def test_container_repository_and_tag(
        self,
        minimal_hook_data: dict[str, Any],
        minimal_headers: Headers,
        logger: logging.Logger,
        kwargs: dict[str, Any],
        expected: str | None,
    ) -> None:
        with _patched_webhook_deps():
            gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)
            if kwargs:
                gh.container_repository = "test-repo"
                gh.container_tag = "latest"
            assert gh.container_repository_and_tag(**kwargs) == expected

    @pytest.mark.parametrize(
        ("attrs", "expected_present", "expected_absent"),
        [
            pytest.param(
                {
                    "tox": {"main": "all"},
                    "build_and_push_container": {"repository": "test"},
                    "pypi": {"username": "test"},
                    "pre_commit": True,
                    "conventional_title": "conventional",
                },
                ["tox", "build-container", "python-module-install", "pre-commit", "conventional-title"],
                [],
                id="all-builtin-features",
            ),
            pytest.param(
                {
                    "security_committer_identity_check": True,
                    "security_suspicious_paths": ["Dockerfile", ".github/"],
                    "tox": False,
                    "build_and_push_container": False,
                    "pypi": False,
                    "pre_commit": False,
                    "conventional_title": False,
                    "custom_check_runs": [],
                },
                [SECURITY_COMMITTER_IDENTITY_STR, SECURITY_SUSPICIOUS_PATHS_STR],
                [],
                id="security-checks-enabled",
            ),
            pytest.param(
                {
                    "security_committer_identity_check": False,
                    "security_suspicious_paths": [],
                    "tox": False,
                    "build_and_push_container": False,
                    "pypi": False,
                    "pre_commit": False,
                    "conventional_title": False,
                    "custom_check_runs": [],
                },
                [],
                [SECURITY_COMMITTER_IDENTITY_STR, SECURITY_SUSPICIOUS_PATHS_STR],
                id="security-checks-disabled",
            ),
        ],
    )
    def test_current_pull_request_supported_retest(
        self,
        minimal_hook_data: dict[str, Any],
        minimal_headers: Headers,
        logger: logging.Logger,
        attrs: dict[str, Any],
        expected_present: list[str],
        expected_absent: list[str],
    ) -> None:
        with _patched_webhook_deps():
            gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)
            for k, v in attrs.items():
                setattr(gh, k, v)
            result = gh._current_pull_request_supported_retest

        for item in expected_present:
            assert item in result
        for item in expected_absent:
            assert item not in result

    @pytest.mark.asyncio
    async def test_get_last_commit(
        self, minimal_hook_data: dict[str, Any], minimal_headers: Headers, logger: logging.Logger
    ) -> None:
        with _patched_webhook_deps():
            gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)
            mock_commits = [Mock(), Mock(), Mock()]
            mock_pr = Mock()
            mock_pr.get_commits.return_value = mock_commits
            assert await gh._get_last_commit(mock_pr) == mock_commits[-1]

    @pytest.mark.asyncio
    async def test_clone_repository_success_and_already_cloned(
        self,
        minimal_hook_data: dict[str, Any],
        minimal_headers: Headers,
        logger: logging.Logger,
        get_value_side_effect: Callable[..., object],
    ) -> None:
        with _patched_webhook_deps(token="test-token", get_value_side_effect=get_value_side_effect):
            gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)
            mock_pr = _mock_pr()

            with (
                patch("webhook_server.libs.github_api.run_command", new=AsyncMock(return_value=(True, "", ""))) as cmd,
                patch("asyncio.to_thread", side_effect=_inline_to_thread),
            ):
                await gh._clone_repository(pull_request=mock_pr)
                assert gh._repo_cloned is True
                call_count = cmd.await_count
                await gh._clone_repository(pull_request=mock_pr)
                assert cmd.await_count == call_count

    @pytest.mark.parametrize(
        ("fail_match", "exc_to_raise", "expected_error"),
        [
            pytest.param("git clone", None, "Failed to clone repository", id="clone-failure"),
            pytest.param("checkout", None, "Failed to checkout", id="checkout-failure"),
            pytest.param("fetch origin +refs/pull/", None, "Failed to fetch PR", id="pr-ref-fetch-failure"),
            pytest.param(None, ValueError("Unexpected error"), "Repository clone failed", id="general-exception"),
        ],
    )
    @pytest.mark.asyncio
    async def test_clone_repository_errors(
        self,
        minimal_hook_data: dict[str, Any],
        minimal_headers: Headers,
        get_value_side_effect: Callable[..., object],
        fail_match: str | None,
        exc_to_raise: Exception | None,
        expected_error: str,
    ) -> None:
        mock_logger = Mock()
        with _patched_webhook_deps(token="test-token", get_value_side_effect=get_value_side_effect):
            gh = GithubWebhook(minimal_hook_data, minimal_headers, mock_logger)
            mock_pr = _mock_pr(number=456)

            async def _run_cmd(command: str, **_kwargs: object) -> tuple[bool, str, str]:
                if exc_to_raise is not None:
                    raise exc_to_raise
                if fail_match is not None and fail_match in command:
                    return (False, "", "git error")
                return (True, "", "")

            with (
                patch("webhook_server.libs.github_api.run_command", side_effect=_run_cmd),
                patch("asyncio.to_thread", side_effect=_inline_to_thread),
                pytest.raises(RuntimeError, match=expected_error) as exc_info,
            ):
                await gh._clone_repository(pull_request=mock_pr)

        if fail_match == "fetch origin +refs/pull/":
            assert "456" in str(exc_info.value)
            assert len(mock_logger.error.call_args_list) >= 1

    @pytest.mark.parametrize("kwargs", [{}, {"checkout_ref": ""}], ids=["no-args", "empty-checkout-ref"])
    @pytest.mark.asyncio
    async def test_clone_repository_invalid_arguments(
        self,
        minimal_hook_data: dict[str, Any],
        minimal_headers: Headers,
        logger: logging.Logger,
        get_value_side_effect: Callable[..., object],
        kwargs: dict[str, Any],
    ) -> None:
        with _patched_webhook_deps(token="test-token", get_value_side_effect=get_value_side_effect):
            gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)
            with pytest.raises(ValueError, match="requires either pull_request or checkout_ref"):
                await gh._clone_repository(**kwargs)

    @pytest.mark.asyncio
    async def test_clone_repository_git_config_warnings(
        self,
        minimal_hook_data: dict[str, Any],
        minimal_headers: Headers,
        get_value_side_effect: Callable[..., object],
    ) -> None:
        mock_logger = Mock()
        with _patched_webhook_deps(token="test-token", get_value_side_effect=get_value_side_effect):
            gh = GithubWebhook(minimal_hook_data, minimal_headers, mock_logger)
            mock_logger.warning.reset_mock()

            async def _run_cmd(command: str, **_kwargs: object) -> tuple[bool, str, str]:
                if "config user.name" in command or "config user.email" in command:
                    return (False, "", "Config failed")
                return (True, "", "")

            with (
                patch("webhook_server.libs.github_api.run_command", side_effect=_run_cmd),
                patch("asyncio.to_thread", side_effect=_inline_to_thread),
            ):
                await gh._clone_repository(pull_request=_mock_pr(number=123))

        assert gh._repo_cloned is True
        assert len(mock_logger.warning.call_args_list) == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("api_user", "api_user_id", "expected_name", "expected_email"),
        [
            pytest.param(
                "apiuser", 123456, "apiuser", "123456+apiuser@users.noreply.github.com", id="api-user-with-id"
            ),
            pytest.param("apiuser", 0, "apiuser", "apiuser@users.noreply.github.com", id="api-user-zero-id"),
            pytest.param(
                "", 0, "test-owner", "test-owner@users.noreply.github.com", id="empty-api-user-owner-fallback"
            ),
        ],
    )
    async def test_clone_repository_git_config_user_identity(
        self,
        minimal_hook_data: dict[str, Any],
        minimal_headers: Headers,
        logger: logging.Logger,
        get_value_side_effect: Callable[..., object],
        api_user: str,
        api_user_id: int,
        expected_name: str,
        expected_email: str,
    ) -> None:
        probe = TokenProbe(login=api_user, remaining=5000, limit=5000, user_id=api_user_id)
        executed_commands: list[str] = []

        async def _run_cmd(command: str, **_kwargs: object) -> tuple[bool, str, str]:
            executed_commands.append(command)
            return (True, "", "")

        with _patched_webhook_deps(token="test-token", probe=probe, get_value_side_effect=get_value_side_effect):
            gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)
            with (
                patch("webhook_server.libs.github_api.run_command", side_effect=_run_cmd),
                patch("asyncio.to_thread", side_effect=_inline_to_thread),
            ):
                await gh._clone_repository(pull_request=_mock_pr(number=123))

        git_cmd = f"git -C {gh.clone_repo_dir}"
        assert f"{git_cmd} config user.name {expected_name}" in executed_commands
        assert f"{git_cmd} config user.email {expected_email}" in executed_commands

    @pytest.mark.asyncio
    async def test_clone_repository_checkout_ref_fetch_path_for_tag(
        self,
        minimal_hook_data: dict[str, Any],
        minimal_headers: Headers,
        logger: logging.Logger,
        get_value_side_effect: Callable[..., object],
    ) -> None:
        executed_commands: list[str] = []

        async def _run_cmd(command: str, **_kwargs: object) -> tuple[bool, str, str]:
            executed_commands.append(command)
            return (True, "", "")

        with _patched_webhook_deps(token="test-token", get_value_side_effect=get_value_side_effect):
            gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)
            with (
                patch("webhook_server.libs.github_api.run_command", side_effect=_run_cmd),
                patch("asyncio.to_thread", side_effect=_inline_to_thread),
            ):
                await gh._clone_repository(checkout_ref="refs/tags/v1.0.0")

        assert gh._repo_cloned is True
        assert len([c for c in executed_commands if "refs/tags/v1.0.0:refs/tags/v1.0.0" in c]) == 1
        assert len([c for c in executed_commands if "checkout" in c and "v1.0.0" in c]) == 1

    @pytest.mark.asyncio
    async def test_clone_repository_fetches_base_branch_for_pr(
        self,
        minimal_hook_data: dict[str, Any],
        minimal_headers: Headers,
        logger: logging.Logger,
        get_value_side_effect: Callable[..., object],
    ) -> None:
        """PR clone fetches live base branch (mirrored to refs/webhook-base) before PR ref."""
        executed_commands: list[str] = []

        async def _run_cmd(command: str, **_kwargs: object) -> tuple[bool, str, str]:
            executed_commands.append(command)
            return (True, "", "")

        with _patched_webhook_deps(token="test-token", get_value_side_effect=get_value_side_effect):
            gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)
            gh.pr_base_ref = "stale-branch"
            mock_pr = _mock_pr(number=123, base_ref="release-1.0")
            with (
                patch("webhook_server.libs.github_api.run_command", side_effect=_run_cmd),
                patch("asyncio.to_thread", side_effect=_inline_to_thread),
            ):
                await gh._clone_repository(pull_request=mock_pr)

        assert gh._repo_cloned is True
        base_fetches = [c for c in executed_commands if "fetch" in c and "release-1.0" in c and "refs/pull" not in c]
        assert len(base_fetches) == 1
        assert "+refs/heads/release-1.0:refs/remotes/origin/release-1.0" in base_fetches[0]
        assert "+refs/heads/release-1.0:refs/webhook-base/release-1.0" in base_fetches[0]
        assert len([c for c in executed_commands if "checkout -B release-1.0 refs/webhook-base/release-1.0" in c]) == 1

        pr_refspec = "+refs/pull/123/head:refs/remotes/origin/pr/123"
        assert len([c for c in executed_commands if pr_refspec in c]) == 1
        assert executed_commands.index(base_fetches[0]) < next(
            i for i, c in enumerate(executed_commands) if pr_refspec in c
        )
        assert gh.pr_base_ref == "release-1.0"
        assert gh.pull_request is mock_pr

    @pytest.mark.parametrize(
        ("ref", "deleted", "expect_clone_and_handler"),
        [
            pytest.param("refs/tags/v1.0.0", False, True, id="tag-push"),
            pytest.param("refs/heads/feature-branch", True, False, id="deletion"),
            pytest.param("refs/heads/main", False, False, id="branch-push-skips-clone"),
        ],
    )
    @pytest.mark.asyncio
    async def test_process_push_event(self, ref: str, deleted: bool, expect_clone_and_handler: bool) -> None:
        payload = {
            "repository": {"name": "test-repo", "full_name": "my-org/test-repo"},
            "ref": ref,
            "deleted": deleted,
            "commits": [] if deleted else [{"id": "abc123", "message": "Test commit", "author": {"name": "Test User"}}],
        }
        mock_logger = Mock()
        with (
            _manifest_webhook_patches(),
            patch(
                "webhook_server.libs.handlers.push_handler.PushHandler.process_push_webhook_data",
                new=AsyncMock(return_value=None),
            ) as mock_process_push,
        ):
            webhook = GithubWebhook(hook_data=payload, headers=Headers({"X-GitHub-Event": "push"}), logger=mock_logger)
            with patch.object(webhook, "_clone_repository", new=AsyncMock(return_value=None)) as mock_clone:
                assert await webhook.process() is None

        if expect_clone_and_handler:
            mock_clone.assert_awaited_once()
            mock_process_push.assert_awaited_once()
        else:
            mock_clone.assert_not_awaited()
            mock_process_push.assert_not_awaited()
        if deleted:
            info_calls = [str(call).lower() for call in mock_logger.info.call_args_list]
            assert any("deletion detected" in c for c in info_calls)
            assert any("deletion event (skipped)" in c for c in info_calls)

    @pytest.mark.parametrize("rmtree_fails", [False, True], ids=["success", "permission-error"])
    @pytest.mark.asyncio
    async def test_cleanup(
        self, minimal_hook_data: dict[str, Any], minimal_headers: Headers, rmtree_fails: bool
    ) -> None:
        mock_logger = Mock()
        with _patched_webhook_deps():
            gh = GithubWebhook(minimal_hook_data, minimal_headers, mock_logger)
            gh.clone_repo_dir = "/tmp/fake-clone-dir"
            side_effect = PermissionError("Access denied") if rmtree_fails else None
            with (
                patch("os.path.exists", return_value=True),
                patch("shutil.rmtree", side_effect=side_effect) as mock_rmtree,
                patch("asyncio.to_thread", side_effect=_inline_to_thread),
            ):
                await gh.cleanup()

        # Other tests' GithubWebhook objects can be GC'd inside this patch window; their
        # __del__ rmtree of the mkdtemp dir the constructor now makes lands on the same
        # patched mock. Only this instance's controlled dir is under test.
        expected_call = call("/tmp/fake-clone-dir", ignore_errors=True)
        assert mock_rmtree.call_args_list.count(expected_call) == 1
        if rmtree_fails:
            mock_logger.warning.assert_called()
        else:
            mock_logger.debug.assert_called()

    def test_enabled_labels_with_non_string_entries_logs_warning(
        self, minimal_hook_data: dict[str, Any], minimal_headers: Headers
    ) -> None:
        mock_logger = Mock()

        def _get_value(value: str, *_args: object, **kwargs: object) -> object:
            if value == "labels":
                return {"enabled-labels": ["verified", {"key1": "val1", "key2": "val2"}, ["nested", "list"], 12345]}
            if value == "mask-sensitive-data":
                return True
            return kwargs.get("return_on_none")

        with _patched_webhook_deps(get_value_side_effect=_get_value):
            gh = GithubWebhook(minimal_hook_data, minimal_headers, mock_logger)

        warning_calls = [call[0][0] for call in mock_logger.warning.call_args_list]
        non_string_warning = next(
            (msg for msg in warning_calls if "Non-string entries in enabled-labels were ignored" in msg), None
        )
        assert non_string_warning is not None
        assert "dict(keys=" in non_string_warning
        assert "list(len=2)" in non_string_warning
        assert "int(" in non_string_warning
        assert gh.enabled_labels is not None
        assert "verified" in gh.enabled_labels

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            pytest.param({"tox": ["**/*.md"], "lint": ["a"]}, {"tox": ["**/*.md"], "lint": ["a"]}, id="valid"),
            pytest.param(None, {}, id="null-does-not-inherit"),
            pytest.param({}, {}, id="opt-out-does-not-inherit"),
            pytest.param(["tox"], {}, id="not-a-mapping"),
            pytest.param({"tox": "**/*.md", "lint": ["a"]}, {"lint": ["a"]}, id="string-not-list"),
            pytest.param({"tox": ["a", 1]}, {}, id="non-string-pattern"),
            pytest.param({"tox": ["a", " "]}, {}, id="blank-pattern"),
            pytest.param({"tox": []}, {}, id="no-patterns"),
            *[
                pytest.param({name: ["**"]}, {}, id=name)
                for name in (
                    "can-be-merged",
                    "verified",
                    "conventional-title",
                    "security-suspicious-paths",
                    "security-committer-identity",
                )
            ],
        ],
    )
    def test_skip_checks_if_only_changed(
        self,
        minimal_hook_data: dict[str, Any],
        minimal_headers: Headers,
        raw: object,
        expected: dict[str, list[str]],
    ) -> None:
        """The most specific level wins as a whole, and an invalid rule is dropped so that its check runs."""
        setting = "skip-checks-if-only-changed"
        with _patched_webhook_deps(token=TEST_GITHUB_TOKEN) as deps:
            deps.config.repository_data = {"enabled": True, setting: {"pre-commit": ["repo"]}}
            deps.config.root_data = {setting: {"pre-commit": ["root"]}}
            deps.config.repository_local_data.return_value = {setting: raw}
            gh = GithubWebhook(minimal_hook_data, minimal_headers, Mock())
        assert gh.skip_checks_if_only_changed == expected

    @pytest.mark.parametrize(
        ("local", "expected"),
        [
            pytest.param({}, {"tox": ["*.md"]}, id="no-local-file-inherits"),
            pytest.param(RuntimeError("GitHub unavailable"), {}, id="unreadable-local-file-may-opt-out"),
        ],
    )
    def test_skip_checks_if_only_changed_inherited(
        self,
        minimal_hook_data: dict[str, Any],
        minimal_headers: Headers,
        local: dict[str, Any] | Exception,
        expected: dict[str, list[str]],
    ) -> None:
        with _patched_webhook_deps(token=TEST_GITHUB_TOKEN) as deps:
            deps.config.repository_data = {"enabled": True}
            deps.config.root_data = {"skip-checks-if-only-changed": {"tox": ["*.md"]}}
            deps.config.repository_local_data.side_effect = [local]
            gh = GithubWebhook(minimal_hook_data, minimal_headers, Mock())
        assert gh.skip_checks_if_only_changed == expected

    @pytest.mark.parametrize(
        ("custom_checks", "expected_names", "expected_warning_fragments"),
        [
            pytest.param(
                [
                    {"name": "tox", "command": "tox -e py39"},
                    {"name": "pre-commit", "command": "pre-commit run"},
                    {"name": "build-container", "command": "docker build"},
                    {"name": "python-module-install", "command": "pip install"},
                    {"name": "conventional-title", "command": "commitlint"},
                    {"name": "valid-custom-check", "command": "pytest"},
                ],
                ["valid-custom-check"],
                [
                    "'tox' conflicts with built-in check",
                    "'pre-commit' conflicts with built-in check",
                    "'build-container' conflicts with built-in check",
                    "'python-module-install' conflicts with built-in check",
                    "'conventional-title' conflicts with built-in check",
                ],
                id="builtin-collisions",
            ),
            pytest.param(
                [
                    {"name": "my-check", "command": "pytest"},
                    {"name": "my-check", "command": "ruff check"},
                    {"name": "another-check", "command": "mypy"},
                ],
                ["my-check", "another-check"],
                ["Duplicate custom check name 'my-check'"],
                id="duplicate-names",
            ),
        ],
    )
    def test_validate_custom_check_runs(
        self,
        minimal_hook_data: dict[str, Any],
        minimal_headers: Headers,
        custom_checks: list[dict[str, str]],
        expected_names: list[str],
        expected_warning_fragments: list[str],
    ) -> None:
        mock_logger = Mock()

        def _get_value(value: str, *_args: object, **_kwargs: object) -> Any:
            if value == "custom-check-runs":
                return custom_checks
            if value in ("container", "pypi"):
                return {}
            return None

        with (
            _patched_webhook_deps(token=TEST_GITHUB_TOKEN, get_value_side_effect=_get_value),
            patch("shutil.which", return_value="/usr/bin/command"),
        ):
            gh = GithubWebhook(minimal_hook_data, minimal_headers, mock_logger)

        assert [c["name"] for c in gh.custom_check_runs] == expected_names
        warning_messages = [call.args[0] for call in mock_logger.warning.call_args_list if call.args]
        for fragment in expected_warning_fragments:
            assert any(fragment in msg for msg in warning_messages)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("action", "conv_resolution_enabled", "should_recheck"),
        [
            pytest.param("resolved", True, True, id="resolved-enabled"),
            pytest.param("unresolved", True, True, id="unresolved-enabled"),
            pytest.param("created", True, False, id="created-ignored"),
            pytest.param("resolved", False, False, id="resolved-disabled"),
            pytest.param("unresolved", False, False, id="unresolved-disabled"),
        ],
    )
    async def test_process_review_thread_event(
        self, action: str, conv_resolution_enabled: bool, should_recheck: bool
    ) -> None:
        review_thread_data = {
            "action": action,
            "pull_request": {"number": 42},
            "repository": {"name": "test-repo", "full_name": "org/test-repo"},
        }
        headers = Headers({"X-GitHub-Event": "pull_request_review_thread", "X-GitHub-Delivery": "abc"})
        mock_pr = _mock_pr()

        with (
            tempfile.TemporaryDirectory() as temp_dir,
            _patched_webhook_deps(data_dir=temp_dir),
            patch("webhook_server.libs.github_api.PullRequestHandler") as mock_pr_handler,
            patch("webhook_server.libs.github_api.OwnersFileHandler") as mock_owners_handler,
            patch.object(GithubWebhook, "_clone_repository", new_callable=AsyncMock) as mock_clone,
        ):
            mock_pr_handler.return_value.check_if_can_be_merged = AsyncMock(return_value=None)
            mock_owners_instance = Mock()
            mock_owners_instance.initialize = AsyncMock(return_value=mock_owners_instance)
            mock_owners_handler.return_value = mock_owners_instance

            webhook = GithubWebhook(review_thread_data, headers, Mock())
            webhook.required_conversation_resolution = conv_resolution_enabled
            webhook._recheck_merge_eligibility_debounced = webhook._recheck_merge_eligibility

            with (
                patch.object(webhook, "get_api_users", new_callable=AsyncMock, return_value=()) as mock_add_api_users,
                patch.object(webhook, "get_pull_request", new_callable=AsyncMock, return_value=mock_pr) as mock_get_pr,
            ):
                await webhook.process()

            if should_recheck:
                mock_add_api_users.assert_awaited_once()
                mock_get_pr.assert_awaited()
                mock_clone.assert_awaited_once()
                mock_pr_handler.return_value.check_if_can_be_merged.assert_awaited_once()
            else:
                mock_add_api_users.assert_not_awaited()
                mock_get_pr.assert_not_awaited()
                mock_clone.assert_not_awaited()
                mock_pr_handler.assert_not_called()

    @pytest.mark.parametrize(
        ("oci_cfg", "expected_enabled", "expected_static", "expected_auto"),
        [
            pytest.param(
                {
                    "enabled": True,
                    "static": {
                        "org.opencontainers.image.vendor": "Test Corp",
                        "org.opencontainers.image.licenses": "MIT",
                    },
                    "auto": {"created": True, "source": False, "revision": True, "version": False, "title": True},
                },
                True,
                {"org.opencontainers.image.vendor": "Test Corp", "org.opencontainers.image.licenses": "MIT"},
                {"created": True, "source": False, "revision": True, "version": False, "title": True},
                id="configured",
            ),
            pytest.param(
                None,
                False,
                {},
                {"created": True, "source": True, "revision": True, "version": True, "title": True},
                id="defaults",
            ),
        ],
    )
    def test_oci_annotations_config(
        self,
        minimal_hook_data: dict[str, Any],
        minimal_headers: Headers,
        logger: logging.Logger,
        oci_cfg: dict[str, Any] | None,
        expected_enabled: bool,
        expected_static: dict[str, str],
        expected_auto: dict[str, bool],
    ) -> None:
        container_config: dict[str, Any] = {
            "username": "user",
            "password": "pass",  # pragma: allowlist secret
            "repository": "quay.io/org/img",
        }
        if oci_cfg is not None:
            container_config["oci-annotations"] = oci_cfg

        def _get_value(value: str, return_on_none: Any = None, extra_dict: Any = None) -> Any:
            return container_config if value == "container" else return_on_none

        with _patched_webhook_deps(get_value_side_effect=_get_value):
            gh = GithubWebhook(minimal_hook_data, minimal_headers, logger)

        assert gh.container_oci_annotations_enabled is expected_enabled
        assert gh.container_oci_static_annotations == expected_static
        assert gh.container_oci_auto_annotations == expected_auto


class TestPullRequestWithoutCommits:
    """Issue #1283: a PR whose head branch is level with its base branch has zero commits."""

    @pytest.fixture
    def pull_request_payload(self) -> dict[str, Any]:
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
        return {
            "action": "created",
            "repository": {"name": "test-repo", "full_name": "my-org/test-repo"},
            "issue": {"number": 1283, "pull_request": {"url": "https://api.github.com/pr/1283"}},
            "comment": {"body": "/review", "user": {"login": "testuser"}},
        }

    @staticmethod
    def _pull_request(commits: list[Mock]) -> Mock:
        pr = _mock_pr(number=1283, base_sha="base-sha-1283", head_sha="head-sha-1283")
        pr.title = "PR without commits"
        pr.get_commits.return_value = commits
        pr.create_issue_comment = Mock()
        return pr

    @staticmethod
    def _issue_comment_payload(body: str, sender: str | None, action: str = "created") -> dict[str, Any]:
        payload: dict[str, Any] = {
            "action": action,
            "repository": {"name": "test-repo", "full_name": "my-org/test-repo"},
            "issue": {"number": 1283, "pull_request": {"url": "https://api.github.com/pr/1283"}},
            "comment": {"body": body, "user": {"login": sender or "testuser"}},
        }
        if sender is not None:
            payload["sender"] = {"login": sender}
        return payload

    def _prepare_webhook(
        self, webhook: GithubWebhook, payload: dict[str, Any], event_type: str = "pull_request"
    ) -> WebhookContext:
        webhook.hook_data = payload
        webhook.github_event = event_type
        webhook.app_bot_login = "test-app[bot]"
        webhook.ctx = WebhookContext(
            hook_id="test-delivery-1283",
            event_type=event_type,
            repository="test-repo",
            repository_full_name="my-org/test-repo",
        )
        return webhook.ctx

    async def _process_empty_pr(
        self,
        webhook: GithubWebhook,
        payload: dict[str, Any],
        event_type: str = "issue_comment",
        api_users: tuple[str | None, ...] = (),
    ) -> Mock:
        ctx = self._prepare_webhook(webhook, payload, event_type=event_type)
        mock_pr = self._pull_request([])

        with (
            patch("asyncio.to_thread", side_effect=_inline_to_thread),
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

    @pytest.mark.asyncio
    async def test_process_skips_empty_pr(
        self,
        process_github_webhook: GithubWebhook,
        pull_request_payload: dict[str, Any],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        webhook = process_github_webhook
        ctx = self._prepare_webhook(webhook, pull_request_payload)
        mock_pr = self._pull_request([])

        with (
            patch("asyncio.to_thread", side_effect=_inline_to_thread),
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
            assert await webhook.process() is None

        assert webhook.last_committer == "unknown"
        assert webhook.last_committer_id == 0
        assert (webhook.pr_base_sha, webhook.pr_base_ref, webhook.pr_head_sha) == ("", "", "")
        mock_clone.assert_not_awaited()
        mock_process_pr.assert_not_awaited()
        mock_pr.create_issue_comment.assert_not_called()
        assert ctx.workflow_steps["webhook_routing"]["status"] == "completed"
        assert "Pull request #1283 has no commits" in caplog.text

    @pytest.mark.asyncio
    async def test_process_issue_comment_notice_failure_is_logged(
        self,
        process_github_webhook: GithubWebhook,
        issue_comment_payload: dict[str, Any],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        webhook = process_github_webhook
        ctx = self._prepare_webhook(webhook, issue_comment_payload, event_type="issue_comment")
        mock_pr = self._pull_request([])
        mock_pr.create_issue_comment = Mock(
            side_effect=GithubException(403, {"message": "Resource not accessible"}, {})
        )

        with (
            patch("asyncio.to_thread", side_effect=_inline_to_thread),
            patch.object(webhook, "get_pull_request", new=AsyncMock(return_value=mock_pr)),
            patch.object(webhook, "_clone_repository", new=AsyncMock()),
            caplog.at_level(logging.WARNING),
        ):
            assert await webhook.process() is None

        mock_pr.create_issue_comment.assert_called_once()
        assert "Could not post no-commits notice" in caplog.text
        assert "403" in caplog.text
        notice_records = [r for r in caplog.records if "Could not post no-commits notice" in r.getMessage()]
        assert len(notice_records) == 1
        assert notice_records[0].exc_info is not None
        assert ctx.workflow_steps["webhook_routing"]["status"] == "completed"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("action", "body", "sender", "api_users", "expect_notice"),
        [
            pytest.param(
                "created", "/assign-reviewers", "myakove", ("myakove-bot", "deadlock1bot"), True, id="human-command"
            ),
            pytest.param("created", "  /review", "myakove", ("myakove-bot",), True, id="leading-whitespace-command"),
            pytest.param(
                "created", "please /review", "myakove", ("myakove-bot",), False, id="prose-mentioning-command"
            ),
            pytest.param("created", "", "myakove", ("myakove-bot",), False, id="empty-body"),
            pytest.param(
                "created",
                "This pull request has no commits, so commands are not processed.",
                "myakove",
                ("myakove-bot",),
                False,
                id="loop-guard-prose-body",
            ),
            pytest.param("created", "/assign-reviewers", "myakove-bot[bot]", ("myakove-bot",), False, id="app-bot"),
            pytest.param("created", "/review", "app-bot", (), True, id="bare-app-bot-not-in-api-users"),
            pytest.param("created", "/assign-reviewers", "myakove-bot", ("myakove-bot",), False, id="api-user-exact"),
            pytest.param(
                "created", "/assign-reviewers", "MyAkove-Bot", ("myakove-bot",), False, id="api-user-case-insensitive"
            ),
            pytest.param(
                "created", "/wip", "deadlock1bot", ("myakove-bot", "deadlock1bot"), False, id="non-selected-token-user"
            ),
            pytest.param("created", "/review", None, ("myakove-bot",), True, id="missing-sender"),
            pytest.param("edited", "/assign-reviewers", "myakove", ("myakove-bot",), False, id="edited-comment"),
            pytest.param("deleted", "/assign-reviewers", "myakove", ("myakove-bot",), False, id="deleted-comment"),
        ],
    )
    async def test_process_empty_pr_notice_gate(
        self,
        process_github_webhook: GithubWebhook,
        action: str,
        body: str,
        sender: str | None,
        api_users: tuple[str, ...],
        expect_notice: bool,
    ) -> None:
        """Only a freshly created command from someone other than us earns the no-commits notice."""
        payload = self._issue_comment_payload(body=body, sender=sender, action=action)
        mock_pr = await self._process_empty_pr(process_github_webhook, payload, api_users=api_users)

        if expect_notice:
            mock_pr.create_issue_comment.assert_called_once_with(
                "This pull request has no commits, so commands are not processed."
            )
        else:
            mock_pr.create_issue_comment.assert_not_called()

    @pytest.mark.asyncio
    async def test_process_pull_request_event_with_command_body_posts_no_notice(
        self, process_github_webhook: GithubWebhook, pull_request_payload: dict[str, Any]
    ) -> None:
        payload = {**pull_request_payload, "comment": {"body": "/assign-reviewers"}}
        mock_pr = await self._process_empty_pr(process_github_webhook, payload, event_type="pull_request")
        mock_pr.create_issue_comment.assert_not_called()

    @pytest.mark.asyncio
    async def test_process_resolves_last_committer_from_commit(
        self, process_github_webhook: GithubWebhook, pull_request_payload: dict[str, Any]
    ) -> None:
        webhook = process_github_webhook
        self._prepare_webhook(webhook, pull_request_payload)

        commit = Mock()
        commit.committer.login = "commit-author"
        commit.committer.id = 424242
        mock_pr = self._pull_request([commit])

        with (
            patch("asyncio.to_thread", side_effect=_inline_to_thread),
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
            assert await webhook.process() is None

        assert webhook.last_commit is commit
        assert webhook.last_committer == "commit-author"
        assert webhook.last_committer_id == 424242
        mock_process_pr.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_get_last_commit_returns_none_without_commits(
        self, process_github_webhook: GithubWebhook, caplog: pytest.LogCaptureFixture
    ) -> None:
        mock_pr = self._pull_request([])
        with patch("asyncio.to_thread", side_effect=_inline_to_thread), caplog.at_level(logging.WARNING):
            assert await process_github_webhook._get_last_commit(pull_request=mock_pr) is None
        assert "Pull request #1283 has no commits" in caplog.text


class TestLoadWelcomeExtraInfoFromFile:
    """Tests for load_welcome_extra_info_from_file."""

    @pytest.fixture()
    def github_webhook(self, process_github_webhook: GithubWebhook) -> GithubWebhook:
        gw = process_github_webhook
        gw.welcome_extra_info = "config value"
        gw.repository = MagicMock()
        return gw

    @pytest.fixture(autouse=True)
    def patch_to_thread(self) -> Generator[None]:
        with patch("asyncio.to_thread", side_effect=_inline_to_thread):
            yield

    @pytest.mark.parametrize(
        ("get_contents_return", "get_contents_exc", "expected"),
        [
            pytest.param(
                MagicMock(size=100, decoded_content=b"# Custom welcome\nSome info"),
                None,
                "# Custom welcome\nSome info",
                id="success",
            ),
            pytest.param(MagicMock(size=20000), None, "config value", id="too-large"),
            pytest.param(None, UnknownObjectException(404, "Not found", None), "config value", id="not-found"),
            pytest.param(None, Exception("API error"), "config value", id="exception"),
            pytest.param(MagicMock(size=0, decoded_content=b""), None, "", id="empty"),
            pytest.param(
                [MagicMock(size=50, decoded_content=b"List content")], None, "List content", id="list-response"
            ),
            pytest.param(
                MagicMock(size=10, decoded_content=b"\xff\xfe invalid"), None, "config value", id="unicode-error"
            ),
        ],
    )
    @pytest.mark.asyncio()
    async def test_load_from_file(
        self,
        github_webhook: GithubWebhook,
        get_contents_return: Any,
        get_contents_exc: Exception | None,
        expected: str,
    ) -> None:
        if get_contents_exc is not None:
            github_webhook.repository.get_contents.side_effect = get_contents_exc
        else:
            github_webhook.repository.get_contents.return_value = get_contents_return

        await github_webhook.load_welcome_extra_info_from_file()
        assert github_webhook.welcome_extra_info == expected


class TestAllowMergeCommandConfig:
    """Tests for the server-side-only resolution of merge-security config keys."""

    @pytest.mark.parametrize(
        ("config_key", "local_val", "server_val", "attr_name"),
        [
            pytest.param("allow-merge-command", True, False, "allow_merge_command", id="allow-merge-command"),
            pytest.param("github-app-id", 99999, "12345", "github_app_id", id="github-app-id"),
            pytest.param("merge-command-method", "rebase", "squash", "merge_command_method", id="merge-command-method"),
        ],
    )
    def test_server_only_config_keys_ignore_repository_local_config(
        self,
        process_github_webhook: GithubWebhook,
        config_key: str,
        local_val: Any,
        server_val: Any,
        attr_name: str,
    ) -> None:
        """Server-only trust keys must always resolve with extra_dict=None, ignoring repo-local overrides."""
        local_config = {config_key: local_val}
        get_value_calls: list[tuple[str, dict[str, Any] | None]] = []

        def fake_get_value(
            value: str = "", return_on_none: Any = None, extra_dict: dict[str, Any] | None = None
        ) -> Any:
            get_value_calls.append((value, extra_dict))
            if value == config_key:
                return server_val
            return return_on_none

        process_github_webhook.config.get_value = MagicMock(side_effect=fake_get_value)
        process_github_webhook._repo_data_from_config(repository_config=local_config)

        assert getattr(process_github_webhook, attr_name) == server_val
        key_extra_dicts = [extra_dict for value, extra_dict in get_value_calls if value == config_key]
        assert key_extra_dicts == [None]
        if config_key == "allow-merge-command":
            verified_extra_dicts = [extra_dict for value, extra_dict in get_value_calls if value == "verified-job"]
            assert verified_extra_dicts == [local_config]

    @pytest.mark.parametrize(
        ("root_value", "local_value", "expected"),
        [
            pytest.param(None, 99, 20, id="default-ignores-local"),
            pytest.param(2, 50, 2, id="root-value-ignores-local"),
        ],
    )
    def test_max_concurrent_checks_uses_root_config_only(
        self,
        process_github_webhook: GithubWebhook,
        root_value: int | None,
        local_value: int,
        expected: int,
    ) -> None:
        """max-concurrent-checks is server-wide and ignores repo-local overrides."""
        root_data: dict[str, Any] = {"repositories": {"test-repo": {"name": "org/test-repo"}}}
        if root_value is not None:
            root_data["max-concurrent-checks"] = root_value
        with patch.object(type(process_github_webhook.config), "root_data", root_data):
            process_github_webhook._repo_data_from_config(repository_config={"max-concurrent-checks": local_value})
        assert process_github_webhook.max_concurrent_checks == expected


class TestWelcomeExtraInfoConfigGuard:
    """Tests for welcome-extra-info runtime guard in _repo_data_from_config."""

    @pytest.mark.parametrize(
        ("raw_value", "expected"),
        [
            pytest.param("é" * 5121, "", id="oversized-utf8-bytes"),
            pytest.param(12345, "", id="not-string"),
            pytest.param("Valid info", "Valid info", id="valid"),
        ],
    )
    def test_config_welcome_extra_info_guard(
        self, process_github_webhook: GithubWebhook, raw_value: Any, expected: str
    ) -> None:
        process_github_webhook.config.get_value = MagicMock(
            side_effect=lambda value="", return_on_none=None, extra_dict=None: (
                raw_value if value == "welcome-extra-info" else MagicMock()
            )
        )
        process_github_webhook._repo_data_from_config(repository_config={})
        assert process_github_webhook.welcome_extra_info == expected


class TestCountingRequester:
    """Folded tests for CountingRequester (formerly test_github_api_metrics.py & test_api_call_counting.py)."""

    def test_counting_requester_behavior_and_lazy_sharing(self) -> None:
        requester = Mock()
        requester.requestJsonAndCheck = Mock(return_value="result")
        requester.requestMultipartAndCheck = Mock(return_value="multipart")
        requester.other_method = Mock(return_value="other")
        lazy_requester = Mock()
        lazy_requester.requestJsonAndCheck = Mock(return_value="lazy_result")
        requester.withLazy = Mock(return_value=lazy_requester)

        wrapper = CountingRequester(requester)
        assert wrapper._requester == requester
        assert wrapper.count == 0
        assert wrapper._shared_count == [0]
        assert isinstance(wrapper._thread_lock, type(threading.Lock()))

        assert wrapper.requestJsonAndCheck("arg", key="value") == "result"
        assert wrapper.count == 1
        requester.requestJsonAndCheck.assert_called_once_with("arg", key="value")

        assert wrapper.other_method() == "other"
        assert wrapper.count == 1

        assert wrapper.requestMultipartAndCheck("POST", "/bar") == "multipart"
        assert wrapper.count == 2

        lazy_wrapper = wrapper.withLazy(True)
        assert lazy_wrapper.requestJsonAndCheck("arg2") == "lazy_result"
        assert wrapper.count == 3
        assert lazy_wrapper.count == 3

    def test_counting_requester_thread_safety(self) -> None:
        requester = Mock()
        requester.requestJson = Mock()
        wrapper = CountingRequester(requester)

        def make_requests() -> None:
            for _ in range(100):
                wrapper.requestJson()

        threads = [threading.Thread(target=make_requests) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert wrapper.count == 1000


class TestGithubWebhookMetrics:
    """Folded requester-wrapping and token-metrics tests (formerly test_github_api_metrics.py)."""

    @pytest.fixture
    def minimal_hook_data(self) -> dict[str, Any]:
        return {"repository": {"name": "test-repo", "full_name": "org/test-repo"}, "number": 1}

    @pytest.fixture
    def minimal_headers(self) -> Headers:
        return Headers({"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": "abc"})

    def test_init_wraps_unwraps_and_isolates_concurrent_webhooks(
        self, minimal_hook_data: dict[str, Any], minimal_headers: Headers
    ) -> None:
        """Wraps fresh requesters, unwraps prior wrappers, and isolates concurrent webhooks (#970)."""
        inner_requester = Mock()
        inner_requester.requestJsonAndCheck = Mock(return_value="result")
        mock_github_api = Mock()
        mock_github_api._Github__requester = inner_requester
        mock_github_api.get_rate_limit.return_value.rate.remaining = 5000

        with _patched_webhook_deps(github_api=mock_github_api):
            gh1 = GithubWebhook(minimal_hook_data, minimal_headers, Mock())
            assert isinstance(gh1.requester_wrapper, CountingRequester)
            assert mock_github_api._Github__requester is gh1.requester_wrapper

            gh1.requester_wrapper.count = 5
            gh2 = GithubWebhook(minimal_hook_data, minimal_headers, Mock())
            assert isinstance(gh2.requester_wrapper, CountingRequester)
            assert gh2.requester_wrapper is not gh1.requester_wrapper
            assert gh2.requester_wrapper.count == 0
            assert gh2.requester_wrapper._requester is inner_requester

            gh1.requester_wrapper.requestJsonAndCheck("a")
            gh2.requester_wrapper.requestJsonAndCheck("b")
            assert gh1.requester_wrapper.count == 6
            assert gh2.requester_wrapper.count == 1

    @pytest.mark.asyncio
    async def test_get_token_metrics_with_wrapper_and_fallback_reset(
        self, minimal_hook_data: dict[str, Any], minimal_headers: Headers
    ) -> None:
        mock_github_api = Mock()
        mock_github_api._Github__requester = Mock()
        mock_github_api.get_rate_limit.return_value.rate.remaining = 4000

        with (
            _patched_webhook_deps(github_api=mock_github_api),
            patch("asyncio.to_thread", new=_inline_to_thread),
        ):
            gh = GithubWebhook(minimal_hook_data, minimal_headers, Mock())
            assert gh.requester_wrapper is not None
            assert gh.requester_wrapper.count == 0
            gh.requester_wrapper.count = 10

            metrics = await gh._get_token_metrics()
            assert "API spend: apiuser 10 API calls" in metrics
            assert "initial: 5000" in metrics
            assert "remaining: 4990" in metrics
            assert "reset in " in metrics

        # Fallback path when wrapper is absent and rate limit reset occurred (final > initial)
        reset_api = Mock()
        reset_api._Github__requester = Mock()
        reset_api.get_rate_limit.return_value.rate.remaining = 100
        with (
            _patched_webhook_deps(github_api=reset_api, probe=TokenProbe(login="apiuser", remaining=100, limit=5000)),
            patch("asyncio.to_thread", new=_inline_to_thread),
        ):
            gh_reset = GithubWebhook(minimal_hook_data, minimal_headers, Mock())
            gh_reset.requester_wrapper = None
            reset_api.get_rate_limit.return_value.rate.remaining = 5000

            reset_metrics = await gh_reset._get_token_metrics()
            assert "rate limit reset occurred" in reset_metrics
            assert "initial: 100" in reset_metrics
            assert "final: 5000" in reset_metrics

    def test_del_cleanup_without_clone_dir(self) -> None:
        gh = GithubWebhook.__new__(GithubWebhook)
        GithubWebhook.__del__(gh)


class TestRepoDataFromConfig:
    """Folded tests for GithubWebhook._repo_data_from_config (formerly test_repo_data_from_config.py)."""

    def test_repo_data_from_config_fields_container_context_and_tox_immutability(
        self, process_github_webhook: GithubWebhook
    ) -> None:
        process_github_webhook._repo_data_from_config(repository_config={})

        assert process_github_webhook.repository_full_name == "my-org/test-repo"
        assert process_github_webhook.github_app_id == 123456
        assert process_github_webhook.pypi == {"token": "PYPI TOKEN"}
        assert process_github_webhook.verified_job
        assert process_github_webhook.tox_python_version == "3.8"
        assert process_github_webhook.tox_args == "-x --no-header"
        assert "args" not in process_github_webhook.tox
        assert "python-version" not in process_github_webhook.tox
        assert process_github_webhook.slack_webhook_url == "Slack webhook url"
        assert process_github_webhook.container_repository_username == "registry username"
        assert process_github_webhook.container_repository_password == "registry_password"  # pragma: allowlist secret
        assert process_github_webhook.container_repository == "registry_repository_full_path"
        assert process_github_webhook.dockerfile == "Dockerfile"
        assert process_github_webhook.container_context == ""
        assert process_github_webhook.container_tag == "image_tag"
        assert process_github_webhook.container_build_args == ["my-build-arg1=1", "my-build-arg2=2"]
        assert process_github_webhook.container_command_args == ["--format docker"]
        assert process_github_webhook.container_release
        assert process_github_webhook.pre_commit
        assert process_github_webhook.auto_verified_and_merged_users == ["my[bot]"]
        assert process_github_webhook.can_be_merged_required_labels == ["my-label1", "my-label2"]
        assert process_github_webhook.minimum_lgtm == 0

        # Custom container.context and non-mutation of shared tox dict
        shared_tox_dict = {"main": "all", "args": "-v", "python-version": "3.10"}
        original_get_value = process_github_webhook.config.get_value

        def _patched_get_value(value: str, *args: Any, **kwargs: Any) -> Any:
            if value == "tox":
                return shared_tox_dict
            if value == "container":
                return {
                    "username": "user",
                    "password": "pass",  # pragma: allowlist secret
                    "repository": "registry/repo",
                    "context": "src/app",
                }
            return original_get_value(value, *args, **kwargs)

        with patch.object(process_github_webhook.config, "get_value", side_effect=_patched_get_value):
            process_github_webhook._repo_data_from_config(repository_config={})

        assert process_github_webhook.container_context == "src/app"
        assert shared_tox_dict == {"main": "all", "args": "-v", "python-version": "3.10"}

    @pytest.mark.parametrize(
        ("tox_override", "legacy_version", "expected_version", "expect_warning"),
        [
            pytest.param(None, None, "3.8", False, id="nested-default-no-warning"),
            pytest.param({"args": "-x --no-header"}, "3.11", "3.11", True, id="legacy-logs-deprecation"),
            pytest.param(
                {"args": "-x --no-header", "python-version": "3.12"},
                "3.9",
                "3.12",
                False,
                id="nested-takes-priority-over-legacy",
            ),
            pytest.param(
                {"args": "-x", "python-version": ""},
                "3.11",
                "",
                False,
                id="empty-string-presence-wins-over-legacy",
            ),
        ],
    )
    def test_tox_python_version_precedence_and_deprecation(
        self,
        process_github_webhook: GithubWebhook,
        caplog: pytest.LogCaptureFixture,
        tox_override: dict[str, Any] | None,
        legacy_version: str | None,
        expected_version: str,
        expect_warning: bool,
    ) -> None:
        original_get_value = process_github_webhook.config.get_value

        def _patched_get_value(value: str, *args: Any, **kwargs: Any) -> Any:
            if value == "tox" and tox_override is not None:
                return tox_override
            if value == "tox-python-version" and legacy_version is not None:
                return legacy_version
            return original_get_value(value, *args, **kwargs)

        with (
            patch.object(process_github_webhook.config, "get_value", side_effect=_patched_get_value),
            caplog.at_level(logging.WARNING),
        ):
            process_github_webhook._repo_data_from_config(repository_config={})

        assert process_github_webhook.tox_python_version == expected_version
        has_deprecation = any(
            "tox-python-version" in r.getMessage() and "deprecated" in r.getMessage().lower() for r in caplog.records
        )
        assert has_deprecation is expect_warning


class TestGetApiUsers:
    """Folded tests for GithubWebhook.get_api_users (formerly test_get_api_users.py).

    Exercises real validate_token() execution via _inline_to_thread so exhausted and revoked
    tokens are verified end-to-end without spawning worker threads.
    """

    @pytest.fixture(autouse=True)
    def _clear_token_probe_cache(self) -> Iterator[None]:
        """Token probes are cached process-wide, so keep tests independent."""
        helpers_module._token_probe_cache.clear()
        yield
        helpers_module._token_probe_cache.clear()

    @staticmethod
    def _mock_hook() -> Mock:
        hook = Mock(spec=GithubWebhook)
        hook.logger = Mock()
        hook.log_prefix = ""
        hook.config = Mock()
        return hook

    @pytest.mark.asyncio
    async def test_get_api_users_probes_uncached_token(self) -> None:
        """Cache-miss healthy token calls probe_token() via real validate_token() and returns its login."""
        hook = self._mock_hook()
        api = Mock()
        api.get_user.return_value = Mock(login="uncached-user", id=42)
        api.rate_limiting = (4500, 5000)

        with (
            patch("asyncio.to_thread", new=_inline_to_thread),
            patch(
                "webhook_server.libs.github_api.get_apis_and_tokes_from_config",
                return_value=[(api, "uncached-token")],
            ),
        ):
            users = await GithubWebhook.get_api_users(hook)

        assert users == ["uncached-user"]
        api.get_rate_limit.assert_called_once()
        api.get_user.assert_called_once()
        cached = helpers_module._token_probe_cache.get("uncached-token")
        assert cached is not None
        assert cached.login == "uncached-user"
        assert cached.remaining == 4500

    @pytest.mark.asyncio
    async def test_get_api_users_warm_cache_returns_login_without_core_budget(self) -> None:
        """Per-webhook validation authenticates via GET /rate_limit without spending GET /user budget."""
        hook = self._mock_hook()
        api = Mock()
        helpers_module._token_probe_cache["warm-token"] = TokenProbe("warm-user", 4990, 5000, 0.0)

        with (
            patch("asyncio.to_thread", new=_inline_to_thread),
            patch("webhook_server.libs.github_api.get_apis_and_tokes_from_config", return_value=[(api, "warm-token")]),
        ):
            users = await GithubWebhook.get_api_users(hook)

        assert users == ["warm-user"]
        api.get_rate_limit.assert_called_once()
        api.get_user.assert_not_called()

    @pytest.mark.asyncio
    async def test_get_api_users_skips_exhausted_token(self) -> None:
        """Real validate_token() rejects remaining=0 tokens and masks the logged token."""
        hook = self._mock_hook()
        exhausted_api, healthy_api = Mock(), Mock()
        helpers_module._token_probe_cache["exhausted-token"] = TokenProbe("exhausted-user", 0, 5000, 0.0)
        helpers_module._token_probe_cache["healthy-token"] = TokenProbe("healthy-user", 4000, 5000, 0.0)

        with (
            patch("asyncio.to_thread", new=_inline_to_thread),
            patch(
                "webhook_server.libs.github_api.get_apis_and_tokes_from_config",
                return_value=[(exhausted_api, "exhausted-token"), (healthy_api, "healthy-token")],
            ),
        ):
            users = await GithubWebhook.get_api_users(hook)

        assert users == [None, "healthy-user"]
        exhausted_api.get_rate_limit.assert_called_once()
        exhausted_api.get_user.assert_not_called()
        hook.logger.exception.assert_called_once()
        logged = hook.logger.exception.call_args.args[0]
        assert "...oken" in logged
        assert "API rate limit exceeded" in logged

    @pytest.mark.asyncio
    async def test_get_api_users_never_reuses_cached_login_when_revoked(self) -> None:
        """Real validate_token() re-authenticates via GET /rate_limit and drops a revoked (401) token."""
        hook = self._mock_hook()
        api = Mock()
        helpers_module._token_probe_cache["revoked-token"] = TokenProbe("revoked-user", 5000, 5000, 0.0)
        api.get_rate_limit.side_effect = GithubException(401, {"message": "Bad credentials"}, None)

        with (
            patch("asyncio.to_thread", new=_inline_to_thread),
            patch(
                "webhook_server.libs.github_api.get_apis_and_tokes_from_config",
                return_value=[(api, "revoked-token")],
            ),
        ):
            users = await GithubWebhook.get_api_users(hook)

        assert users == [None]
        api.get_rate_limit.assert_called_once()
        api.get_user.assert_not_called()
