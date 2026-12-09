"""Tests for webhook_server.utils.startup_recovery (post-startup recovery of interrupted check runs)."""

import asyncio
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest

from webhook_server.utils.constants import CAN_BE_MERGED_STR, FAILURE_STR, TOX_STR
from webhook_server.utils.github_repository_settings import InterruptedCheckRun, InterruptedPullRequest
from webhook_server.utils.startup_recovery import recover_interrupted_pull_requests, start_startup_recovery

_HEAD_SHA = "abc1234590abcdef1234567890abcdef12345678"  # pragma: allowlist secret


async def _inline_to_thread(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run to_thread targets inline so mocks never reach a real worker thread."""
    return fn(*args, **kwargs)


def _item(checks: list[tuple[str, int]], *, pr_number: int = 42) -> InterruptedPullRequest:
    return InterruptedPullRequest(
        repository="org/repo",
        pr_number=pr_number,
        head_sha=_HEAD_SHA,
        checks=[InterruptedCheckRun(check_name=name, check_run_id=run_id) for name, run_id in checks],
    )


def _make_github_webhook(
    item: InterruptedPullRequest,
    supported_retests: list[str],
    *,
    get_check_run_errors: frozenset[int] = frozenset(),
    check_run_edit_errors: frozenset[int] = frozenset(),
) -> tuple[Mock, Mock, dict[int, Mock]]:
    """Build the GithubWebhook mock the recovery coroutine works against, its live PR mock and
    the per-check-run-id mock objects it seeds."""
    pull_request = Mock()
    pull_request.number = item.pr_number
    pull_request.state = "open"
    pull_request.head = Mock(sha=_HEAD_SHA)
    pull_request.base = Mock(ref="main", sha="base-sha")
    pull_request.user = Mock(login="pr-author")

    check_run_mocks: dict[int, Mock] = {}
    for check in item.checks:
        run = Mock()
        if check.check_run_id in check_run_edit_errors:
            run.edit = Mock(side_effect=RuntimeError("edit failed"))
        check_run_mocks[check.check_run_id] = run
    wh = Mock()
    wh.repository = Mock()
    wh.repository.get_pull = Mock(return_value=pull_request)
    wh.repository.get_commit = Mock(return_value=Mock(committer=Mock(login="committer", id=11)))
    wh.repository_by_github_app = Mock()

    def _get_check_run(cid: int) -> Mock:
        if cid in get_check_run_errors:
            raise RuntimeError("fetch failed")
        return check_run_mocks[cid]

    wh.repository_by_github_app.get_check_run = Mock(side_effect=_get_check_run)
    wh.active_check_runs = {}
    wh.logger = Mock()
    wh.log_prefix = "[TEST]"
    wh.prepare_log_prefix = Mock(return_value=f"[TEST] PR:{item.pr_number}")
    wh.current_pull_request_supported_retest = supported_retests
    wh.app_bot_login = "test-bot"
    wh.get_api_users = AsyncMock(return_value=["user1"])
    wh.auto_verified_and_merged_users = []
    wh._build_trusted_committers = AsyncMock()
    wh._clone_repository = AsyncMock()
    wh.cleanup = AsyncMock()
    return wh, pull_request, check_run_mocks


class TestRecoverInterruptedPullRequests:
    """recover_interrupted_pull_requests drives bootstrap, re-execution and cleanup per PR."""

    @pytest.fixture
    def stack(self) -> Iterator[dict[str, Mock]]:
        """Patch the recovery module's collaborator classes; tests set return values on them."""
        patches: dict[str, Mock] = {}
        with (
            patch("webhook_server.utils.startup_recovery.OwnersFileHandler") as owners_file_cls,
            patch("webhook_server.utils.startup_recovery.RunnerHandler") as runner_cls,
            patch("webhook_server.utils.startup_recovery.PullRequestHandler") as pull_request_cls,
        ):
            patches["owners_file_cls"] = owners_file_cls
            patches["runner_cls"] = runner_cls
            patches["pull_request_cls"] = pull_request_cls
            patches["owners_file_cls"].return_value.initialize = AsyncMock()
            patches["runner_cls"].return_value.run_retests = AsyncMock()
            patches["pull_request_cls"].return_value.check_if_can_be_merged = AsyncMock()
            yield patches

    async def test_empty_list_is_noop(self) -> None:
        with patch("webhook_server.utils.startup_recovery.GithubWebhook") as mock_gw_cls:
            await recover_interrupted_pull_requests([])
        mock_gw_cls.assert_not_called()

    async def test_reexecutes_runnable_checks_and_can_be_merged(self, stack: dict[str, Mock]) -> None:
        """Runnable checks go to RunnerHandler.run_retests, can-be-merged to PullRequestHandler, cleanup always runs."""
        item = _item([(TOX_STR, 1), (CAN_BE_MERGED_STR, 2)])
        wh, pull_request, _check_run_mocks = _make_github_webhook(item, supported_retests=[TOX_STR])

        with (
            patch("webhook_server.utils.startup_recovery.GithubWebhook", return_value=wh),
            patch("asyncio.to_thread", new=_inline_to_thread),
        ):
            await recover_interrupted_pull_requests([item])

        stack["runner_cls"].return_value.run_retests.assert_awaited_once_with(
            supported_retests=[TOX_STR], pull_request=pull_request
        )
        stack["pull_request_cls"].return_value.check_if_can_be_merged.assert_awaited_once_with(
            pull_request=pull_request
        )
        wh._clone_repository.assert_awaited_once()
        wh.cleanup.assert_awaited_once()
        assert wh.active_check_runs == {}

    @pytest.mark.parametrize(
        ("pr_state", "live_head_sha", "expected_reason"),
        [
            pytest.param("closed", _HEAD_SHA, "no longer open", id="pr-closed"),
            pytest.param(
                "open",
                "defc98765432109876543210987654321098abcde",  # pragma: allowlist secret
                "head moved",
                id="head-moved",
            ),
        ],
    )
    async def test_stale_pr_cancels_recovered_runs_in_place(
        self, stack: dict[str, Mock], pr_state: str, live_head_sha: str, expected_reason: str
    ) -> None:
        """A closed PR or moved head cancels seeded check runs without cloning or running tests."""
        item = _item([(TOX_STR, 1)])
        wh, _, _check_run_mocks = _make_github_webhook(item, supported_retests=[TOX_STR])
        wh.repository.get_pull.return_value = Mock(state=pr_state, head=Mock(sha=live_head_sha))

        with (
            patch("webhook_server.utils.startup_recovery.GithubWebhook", return_value=wh),
            patch("asyncio.to_thread", new=_inline_to_thread),
        ):
            await recover_interrupted_pull_requests([item])

        stack["runner_cls"].assert_not_called()
        wh._clone_repository.assert_not_awaited()
        cancelled_kwargs = _check_run_mocks[1].edit.call_args.kwargs
        assert cancelled_kwargs["status"] == "completed"
        assert cancelled_kwargs["conclusion"] == "cancelled"
        assert cancelled_kwargs["output"]["title"] == "Startup recovery cancelled"
        assert expected_reason in cancelled_kwargs["output"]["summary"]
        assert wh.active_check_runs == {}

    async def test_unsupported_check_name_is_cancelled(self, stack: dict[str, Mock]) -> None:
        """A check name missing from the repository's supported retests is cancelled in place."""
        item = _item([(TOX_STR, 1)])
        wh, _, _check_run_mocks = _make_github_webhook(item, supported_retests=["some-other-check"])

        with (
            patch("webhook_server.utils.startup_recovery.GithubWebhook", return_value=wh),
            patch("asyncio.to_thread", new=_inline_to_thread),
        ):
            await recover_interrupted_pull_requests([item])

        stack["runner_cls"].assert_not_called()
        wh.get_api_users.assert_not_awaited()
        wh._clone_repository.assert_not_awaited()
        check_run_obj = _check_run_mocks[1]
        cancelled_kwargs = check_run_obj.edit.call_args.kwargs
        assert cancelled_kwargs["conclusion"] == "cancelled"
        assert cancelled_kwargs["output"]["title"] == f"{TOX_STR} not configured"
        assert wh.active_check_runs == {}

    async def test_orphan_safety_net_concludes_unfinished_runs(self, stack: dict[str, Mock]) -> None:
        """A crashing runner still leaves every seeded run concluded as failure and cleanup called."""
        item = _item([(TOX_STR, 1)])
        wh, _, _check_run_mocks = _make_github_webhook(item, supported_retests=[TOX_STR])
        stack["runner_cls"].return_value.run_retests = AsyncMock(side_effect=RuntimeError("runner exploded"))

        with (
            patch("webhook_server.utils.startup_recovery.GithubWebhook", return_value=wh),
            patch("asyncio.to_thread", new=_inline_to_thread),
        ):
            await recover_interrupted_pull_requests([item])  # must not raise

        wh.logger.exception.assert_called_once()
        failed_kwargs = _check_run_mocks[1].edit.call_args.kwargs
        assert failed_kwargs["status"] == "completed"
        assert failed_kwargs["conclusion"] == FAILURE_STR
        wh.cleanup.assert_awaited_once()
        assert wh.active_check_runs == {}

    async def test_github_webhook_init_failure_is_skipped(self, stack: dict[str, Mock]) -> None:
        item = _item([(TOX_STR, 1)])
        with (
            patch("webhook_server.utils.startup_recovery.GithubWebhook", side_effect=RuntimeError("init failed")),
            patch("asyncio.to_thread", new=_inline_to_thread),
        ):
            await recover_interrupted_pull_requests([item])  # must not raise
        stack["runner_cls"].assert_not_called()

    @pytest.mark.parametrize(
        "weaken",
        [pytest.param("repository", id="no-repository"), pytest.param("repository_by_github_app", id="no-app-api")],
    )
    async def test_missing_repo_apis_returns_early(self, stack: dict[str, Mock], weaken: str) -> None:
        item = _item([(TOX_STR, 1)])
        wh, _, _check_run_mocks = _make_github_webhook(item, supported_retests=[TOX_STR])
        setattr(wh, weaken, None)

        with (
            patch("webhook_server.utils.startup_recovery.GithubWebhook", return_value=wh),
            patch("asyncio.to_thread", new=_inline_to_thread),
        ):
            await recover_interrupted_pull_requests([item])

        if weaken == "repository_by_github_app":
            wh.repository.get_pull.assert_not_called()
        wh.cleanup.assert_awaited_once()

    async def test_get_check_run_failure_returns_early(self, stack: dict[str, Mock]) -> None:
        item = _item([(TOX_STR, 1)])
        wh, _, _ = _make_github_webhook(item, supported_retests=[TOX_STR], get_check_run_errors=frozenset({1}))

        with (
            patch("webhook_server.utils.startup_recovery.GithubWebhook", return_value=wh),
            patch("asyncio.to_thread", new=_inline_to_thread),
        ):
            await recover_interrupted_pull_requests([item])

        wh.logger.exception.assert_called_once()
        wh.repository.get_pull.assert_not_called()
        wh.cleanup.assert_awaited_once()

    async def test_failed_seed_check_run_is_skipped(self, stack: dict[str, Mock]) -> None:
        """A check run that failed to re-fetch is skipped; sibling checks still re-execute."""
        item = _item([(TOX_STR, 1), (CAN_BE_MERGED_STR, 2)])
        wh, pull_request, check_run_mocks = _make_github_webhook(
            item, supported_retests=[TOX_STR], get_check_run_errors=frozenset({1})
        )

        with (
            patch("webhook_server.utils.startup_recovery.GithubWebhook", return_value=wh),
            patch("asyncio.to_thread", new=_inline_to_thread),
        ):
            await recover_interrupted_pull_requests([item])

        wh.logger.exception.assert_called_once()
        stack["runner_cls"].return_value.run_retests.assert_not_awaited()
        stack["pull_request_cls"].return_value.check_if_can_be_merged.assert_awaited_once_with(
            pull_request=pull_request
        )
        assert check_run_mocks[1].edit.call_count == 0
        assert check_run_mocks[2].edit.call_args.kwargs["conclusion"] == FAILURE_STR
        assert wh.active_check_runs == {}

    @pytest.mark.parametrize("succeeds", [True, False], ids=["app-slug", "slug-error"])
    async def test_missing_app_bot_login_resolved_or_logged(self, stack: dict[str, Mock], succeeds: bool) -> None:
        """Without app_bot_login the slug is resolved (or the miss logged) before retests run."""
        item = _item([(TOX_STR, 1)])
        wh, _, _ = _make_github_webhook(item, supported_retests=[TOX_STR])
        wh.app_bot_login = ""
        # A bare string side_effect would be iterated char-by-char on each call
        slug_side_effect: Any = (lambda *_args, **_kwargs: "the-app") if succeeds else RuntimeError("slug fetch failed")

        with (
            patch("webhook_server.utils.startup_recovery.GithubWebhook", return_value=wh),
            patch("asyncio.to_thread", new=_inline_to_thread),
            patch(
                "webhook_server.utils.startup_recovery.get_github_app_slug",
                side_effect=slug_side_effect,
            ) as mock_slug,
        ):
            await recover_interrupted_pull_requests([item])

        mock_slug.assert_called_once()
        wh.cleanup.assert_awaited_once()
        if succeeds:
            assert wh.app_bot_login == "the-app[bot]"
        else:
            assert wh.logger.exception.called

    async def test_conclude_failure_still_cleans_up(self, stack: dict[str, Mock]) -> None:
        """A seeded check run whose conclude edit fails is popped, logged, and cleanup still runs."""
        item = _item([(TOX_STR, 1)])
        wh, _, _ = _make_github_webhook(item, supported_retests=[], check_run_edit_errors=frozenset({1}))

        with (
            patch("webhook_server.utils.startup_recovery.GithubWebhook", return_value=wh),
            patch("asyncio.to_thread", new=_inline_to_thread),
        ):
            await recover_interrupted_pull_requests([item])  # must not raise

        wh.logger.exception.assert_called_once()
        assert wh.active_check_runs == {}
        wh.cleanup.assert_awaited_once()

    @pytest.mark.parametrize("cancel_point", ["seed", "body"], ids=["cancel-in-seed", "cancel-in-body"])
    async def test_cancelled_error_still_cleans_up_and_reraises(
        self, stack: dict[str, Mock], cancel_point: str
    ) -> None:
        """CancelError at any stage concludes surviving runs (body case) and never skips cleanup."""
        item = _item([(TOX_STR, 1)])
        wh, _, check_run_mocks = _make_github_webhook(item, supported_retests=[TOX_STR])
        if cancel_point == "seed":
            wh.repository_by_github_app.get_check_run = Mock(side_effect=asyncio.CancelledError)
        else:
            stack["owners_file_cls"].return_value.initialize = AsyncMock(side_effect=asyncio.CancelledError)

        with (
            patch("webhook_server.utils.startup_recovery.GithubWebhook", return_value=wh),
            patch("asyncio.to_thread", new=_inline_to_thread),
            pytest.raises(asyncio.CancelledError),
        ):
            await recover_interrupted_pull_requests([item])

        if cancel_point == "body":
            assert check_run_mocks[1].edit.call_args.kwargs["conclusion"] == FAILURE_STR
        wh.cleanup.assert_awaited_once()

    async def test_cancelled_error_is_reraised(self, stack: dict[str, Mock]) -> None:
        item = _item([(TOX_STR, 1)])
        with (
            patch("webhook_server.utils.startup_recovery.GithubWebhook", side_effect=asyncio.CancelledError),
            patch("asyncio.to_thread", new=_inline_to_thread),
            pytest.raises(asyncio.CancelledError),
        ):
            await recover_interrupted_pull_requests([item])


class TestStartStartupRecovery:
    """start_startup_recovery launches recovery off the main thread without blocking startup."""

    def test_empty_list_returns_none(self) -> None:
        assert start_startup_recovery([]) is None

    def test_starts_named_daemon_thread(self) -> None:
        item = _item([(TOX_STR, 1)])
        with patch(
            "webhook_server.utils.startup_recovery.recover_interrupted_pull_requests", new=AsyncMock()
        ) as mock_recover:
            thread = start_startup_recovery([item])

        assert thread is not None
        assert thread.name == "startup-recovery"
        assert thread.daemon is True
        thread.join(timeout=30)  # bounded so a stuck recovery thread cannot hang the suite
        mock_recover.assert_awaited_once_with([item])

    def test_recovery_thread_failure_is_contained(self) -> None:
        """A raising recovery never crashes the background thread; it joins cleanly."""
        item = _item([(TOX_STR, 1)])
        with patch(
            "webhook_server.utils.startup_recovery.recover_interrupted_pull_requests",
            new=AsyncMock(side_effect=RuntimeError("recovery boom")),
        ):
            thread = start_startup_recovery([item])

        assert thread is not None
        thread.join(timeout=30)
        assert not thread.is_alive()
