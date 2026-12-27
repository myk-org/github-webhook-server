"""Tests for webhook_server.utils.startup_recovery (post-startup recovery of interrupted check runs)."""

import asyncio
import contextlib
import json
import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest

from webhook_server.utils.constants import (
    CAN_BE_MERGED_STR,
    FAILURE_STR,
    IN_PROGRESS_STR,
    QUEUED_STR,
    STARTUP_RECOVERED_EXTERNAL_ID,
    STARTUP_RECOVERY_FILE_ENV,
    TOX_STR,
)
from webhook_server.utils.github_repository_settings import InterruptedCheckRun, InterruptedPullRequest
from webhook_server.utils.startup_recovery import (
    _conclude_single_check_run,
    _recover_pull_request,
    claim_startup_recovery_manifest,
    recover_interrupted_pull_requests,
    write_startup_recovery_manifest,
)

_HEAD_SHA = "abc1234590abcdef1234567890abcdef12345678"  # pragma: allowlist secret
_MOVED_SHA = "defc98765432109876543210987654321098abcde"  # pragma: allowlist secret
_CLONE_DIR = "/tmp/fake-clone"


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


def _stamp_calls(run: Mock) -> list[Any]:
    """Calls to run.edit that carry the startup-recovery stamp."""
    return [call for call in run.edit.call_args_list if call.kwargs.get("external_id") == STARTUP_RECOVERED_EXTERNAL_ID]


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
        run.name = check.check_name
        # _seed_active_check_runs inspects live status/external_id before seeding
        run.status = IN_PROGRESS_STR
        run.external_id = None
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
    wh.clone_repo_dir = _CLONE_DIR
    wh.prepare_log_prefix = Mock(return_value=f"[TEST] PR:{item.pr_number}")
    wh.current_pull_request_supported_retest = supported_retests
    wh.app_bot_login = "test-bot"
    wh.get_api_users = AsyncMock(return_value=["user1"])
    wh.auto_verified_and_merged_users = []
    wh._build_trusted_committers = AsyncMock()
    wh._clone_repository = AsyncMock()
    wh.cleanup = AsyncMock()
    return wh, pull_request, check_run_mocks


def _fallback_app_api(check_run_mocks: dict[int, Mock]) -> Mock:
    """A GitHub App installation API mock yielding the seeded check run mocks from _fail_unseeded_check_runs."""
    app_repo = Mock()
    app_repo.get_check_run = Mock(side_effect=lambda cid: check_run_mocks[cid])
    app_api = Mock()
    app_api.get_repo = Mock(return_value=app_repo)
    return app_api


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
            patch(
                "webhook_server.utils.startup_recovery.run_command", new=AsyncMock(return_value=(True, _HEAD_SHA, ""))
            ) as run_command,
        ):
            patches["owners_file_cls"] = owners_file_cls
            patches["runner_cls"] = runner_cls
            patches["pull_request_cls"] = pull_request_cls
            patches["run_command"] = run_command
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
        wh, pull_request, check_run_mocks = _make_github_webhook(item, supported_retests=[TOX_STR])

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
        # Post-clone PR-ref verification: the fetched refs/remotes/origin/pr/{n} rev-parse matched
        stack["run_command"].assert_awaited_once()
        assert stack["run_command"].call_args.kwargs["command"] == (
            f"git -C {_CLONE_DIR} rev-parse refs/remotes/origin/pr/42"
        )
        # The one-retry stamp is applied exactly once per check, only in the execution phase (Qodo #1)
        for run in check_run_mocks.values():
            stamps = _stamp_calls(run)
            assert len(stamps) == 1
            assert stamps[0].kwargs["status"] == IN_PROGRESS_STR
            assert stamps[0].kwargs["output"]["title"].startswith(f"{run.name} restarting after server restart")

    async def test_queued_interrupted_check_stays_queued_when_stamped(self, stack: dict[str, Mock]) -> None:
        """Interrupted checks that were queued before restart remain queued until they acquire a check slot."""
        item = _item([(TOX_STR, 1)])
        wh, _, check_run_mocks = _make_github_webhook(item, supported_retests=[TOX_STR])
        check_run_mocks[1].status = QUEUED_STR

        with (
            patch("webhook_server.utils.startup_recovery.GithubWebhook", return_value=wh),
            patch("asyncio.to_thread", new=_inline_to_thread),
        ):
            await recover_interrupted_pull_requests([item])

        stamps = _stamp_calls(check_run_mocks[1])
        assert len(stamps) == 1
        assert stamps[0].kwargs["status"] == QUEUED_STR

    @pytest.mark.parametrize(
        ("pr_state", "live_head_sha", "expected_reason"),
        [
            pytest.param("closed", _HEAD_SHA, "no longer open", id="pr-closed"),
            pytest.param("open", _MOVED_SHA, "head moved", id="head-moved"),
        ],
    )
    async def test_stale_pr_cancels_recovered_runs_in_place(
        self, stack: dict[str, Mock], pr_state: str, live_head_sha: str, expected_reason: str
    ) -> None:
        """A closed PR or moved head cancels seeded check runs without cloning, stamping or running tests."""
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
        stack["run_command"].assert_not_awaited()
        assert _stamp_calls(_check_run_mocks[1]) == []
        cancelled_kwargs = _check_run_mocks[1].edit.call_args.kwargs
        assert cancelled_kwargs["status"] == "completed"
        assert cancelled_kwargs["conclusion"] == "cancelled"
        assert cancelled_kwargs["output"]["title"] == "Startup recovery cancelled"
        assert expected_reason in cancelled_kwargs["output"]["summary"]
        assert wh.active_check_runs == {}

    async def test_unsupported_check_name_is_cancelled(self, stack: dict[str, Mock]) -> None:
        """A check name missing from the repository's supported retests is cancelled without being stamped."""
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
        assert _stamp_calls(_check_run_mocks[1]) == []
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

    async def test_child_retest_cancel_concludes_runnable_and_still_checks_merge(self, stack: dict[str, Mock]) -> None:
        """A CancelledError from the child retest (task not cancelling) concludes runnable checks as cancelled
        in place, yet check_if_can_be_merged still runs and clean cleanup completes."""
        item = _item([(TOX_STR, 1), (CAN_BE_MERGED_STR, 2)])
        wh, pull_request, check_run_mocks = _make_github_webhook(item, supported_retests=[TOX_STR])
        stack["runner_cls"].return_value.run_retests = AsyncMock(side_effect=asyncio.CancelledError())

        with (
            patch("webhook_server.utils.startup_recovery.GithubWebhook", return_value=wh),
            patch("asyncio.to_thread", new=_inline_to_thread),
        ):
            await recover_interrupted_pull_requests([item])  # must not raise CancelledError

        # The leftover runnable check run is concluded in place as cancelled (superseded)
        completed_edits = [
            call for call in check_run_mocks[1].edit.call_args_list if call.kwargs.get("status") == "completed"
        ]
        assert len(completed_edits) == 1
        superseded_kwargs = completed_edits[0].kwargs
        assert superseded_kwargs["conclusion"] == "cancelled"
        assert "superseded" in superseded_kwargs["output"]["title"]
        # can-be-merged still runs despite the child retest being cancelled
        stack["pull_request_cls"].return_value.check_if_can_be_merged.assert_awaited_once_with(
            pull_request=pull_request
        )
        wh.cleanup.assert_awaited_once()
        assert (item.head_sha, TOX_STR) not in wh.active_check_runs

    async def test_real_task_cancellation_during_retests_propagates(self, stack: dict[str, Mock]) -> None:
        """Cancelling the worker task while retests run re-raises CancelledError, concludes no check runs
        in place (only the stamp remains) and still awaits cleanup."""
        item = _item([(TOX_STR, 1), (CAN_BE_MERGED_STR, 2)])
        wh, _, check_run_mocks = _make_github_webhook(item, supported_retests=[TOX_STR])
        run_retests_reached = asyncio.Event()
        run_retests_blocker = asyncio.Event()

        async def _blocked_retests(**_kwargs: Any) -> None:
            run_retests_reached.set()
            await run_retests_blocker.wait()

        stack["runner_cls"].return_value.run_retests = AsyncMock(side_effect=_blocked_retests)

        with (
            patch("webhook_server.utils.startup_recovery.GithubWebhook", return_value=wh),
            patch("asyncio.to_thread", new=_inline_to_thread),
        ):
            task = asyncio.get_running_loop().create_task(
                _recover_pull_request(item=item, semaphore=asyncio.Semaphore(1))
            )
            try:
                await run_retests_reached.wait()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            finally:
                run_retests_blocker.set()

        for run in check_run_mocks.values():
            # Only the startup-recovery stamp happened; no terminal conclusion was stamped in place
            assert len(run.edit.call_args_list) == 1
            assert run.edit.call_args_list[0].kwargs.get("external_id") == STARTUP_RECOVERED_EXTERNAL_ID
        assert (item.head_sha, TOX_STR) in wh.active_check_runs
        assert (item.head_sha, CAN_BE_MERGED_STR) in wh.active_check_runs
        stack["pull_request_cls"].return_value.check_if_can_be_merged.assert_not_awaited()
        wh.cleanup.assert_awaited_once()

    async def test_webhook_init_failure_fails_unseeded_runs_via_app_api(self, stack: dict[str, Mock]) -> None:
        """GithubWebhook init failure falls back to failing each queued run directly via the GitHub App API."""
        item = _item([(TOX_STR, 1)])
        _, _, check_run_mocks = _make_github_webhook(item, supported_retests=[])

        with (
            patch("webhook_server.utils.startup_recovery.GithubWebhook", side_effect=RuntimeError("init failed")),
            patch("asyncio.to_thread", new=_inline_to_thread),
            patch("webhook_server.utils.startup_recovery.Config"),
            patch(
                "webhook_server.utils.startup_recovery.get_repository_github_app_api",
                return_value=_fallback_app_api(check_run_mocks),
            ) as mock_app_api,
        ):
            await recover_interrupted_pull_requests([item])  # must not raise

        stack["runner_cls"].assert_not_called()
        assert mock_app_api.call_args.kwargs["repository_name"] == "org/repo"
        failed_kwargs = check_run_mocks[1].edit.call_args.kwargs
        assert failed_kwargs["status"] == "completed"
        assert failed_kwargs["conclusion"] == FAILURE_STR
        assert failed_kwargs["output"]["title"] == "Startup recovery failed"

    @pytest.mark.parametrize("fails", [False, True], ids=["app-api-unavailable", "get-repo-error"])
    async def test_fallback_setup_failure_does_not_raise(self, stack: dict[str, Mock], fails: bool) -> None:
        """A fallback that cannot reach the GitHub App API logs and gives up without raising."""
        item = _item([(TOX_STR, 1)])
        app_api = None if not fails else Mock(get_repo=Mock(side_effect=RuntimeError("no repo")))

        with (
            patch("webhook_server.utils.startup_recovery.GithubWebhook", side_effect=RuntimeError("init failed")),
            patch("asyncio.to_thread", new=_inline_to_thread),
            patch("webhook_server.utils.startup_recovery.Config"),
            patch("webhook_server.utils.startup_recovery.get_repository_github_app_api", return_value=app_api),
            patch("webhook_server.utils.startup_recovery.get_logger_with_params") as mock_logger_factory,
        ):
            await recover_interrupted_pull_requests([item])  # must not raise

        logger = mock_logger_factory.return_value
        if fails:
            # Init failure and fallback failure are both logged with tracebacks
            assert logger.exception.call_count == 2
            assert "Fallback failed to initialize" in logger.exception.call_args.args[0]
        else:
            logger.error.assert_called_once()

    @pytest.mark.parametrize(
        "weaken",
        [pytest.param("repository", id="no-repository"), pytest.param("repository_by_github_app", id="no-app-api")],
    )
    async def test_missing_repo_apis_fails_unseeded_runs(self, stack: dict[str, Mock], weaken: str) -> None:
        """Without the repository API clients the recovery falls back to failing each run via the App API."""
        item = _item([(TOX_STR, 1)])
        wh, _, check_run_mocks = _make_github_webhook(item, supported_retests=[])
        setattr(wh, weaken, None)

        with (
            patch("webhook_server.utils.startup_recovery.GithubWebhook", return_value=wh),
            patch("asyncio.to_thread", new=_inline_to_thread),
            patch("webhook_server.utils.startup_recovery.Config"),
            patch(
                "webhook_server.utils.startup_recovery.get_repository_github_app_api",
                return_value=_fallback_app_api(check_run_mocks),
            ),
        ):
            await recover_interrupted_pull_requests([item])

        if weaken == "repository_by_github_app":
            wh.repository.get_pull.assert_not_called()
        assert check_run_mocks[1].edit.call_args.kwargs["conclusion"] == FAILURE_STR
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

    @pytest.mark.parametrize(
        ("live_status", "edit_fails"),
        [
            pytest.param(IN_PROGRESS_STR, False, id="in-progress-failed-in-place"),
            pytest.param(QUEUED_STR, False, id="queued-failed-in-place"),
            pytest.param(IN_PROGRESS_STR, True, id="circuit-breaker-edit-error-logged"),
        ],
    )
    async def test_circuit_broken_check_run_concluded_in_place_never_reseeded(
        self, stack: dict[str, Mock], live_status: str, edit_fails: bool
    ) -> None:
        """A still-pending run already stamped startup-recovered is concluded as failure in place
        (1-retry circuit breaker), never seeded, and an edit error is logged without crashing."""
        item = _item([(TOX_STR, 1)])
        wh, _, check_run_mocks = _make_github_webhook(
            item,
            supported_retests=[TOX_STR],
            check_run_edit_errors=frozenset({1}) if edit_fails else frozenset(),
        )
        check_run_mocks[1].status = live_status
        check_run_mocks[1].external_id = STARTUP_RECOVERED_EXTERNAL_ID

        with (
            patch("webhook_server.utils.startup_recovery.GithubWebhook", return_value=wh),
            patch("asyncio.to_thread", new=_inline_to_thread),
        ):
            await recover_interrupted_pull_requests([item])  # must not raise

        stack["runner_cls"].assert_not_called()
        stack["pull_request_cls"].assert_not_called()
        assert wh.active_check_runs == {}
        assert any("already recovered once" in call.args[0] for call in wh.logger.warning.call_args_list)
        if edit_fails:
            assert any(
                "Failed to fail circuit-broken check run" in call.args[0] for call in wh.logger.exception.call_args_list
            )
        else:
            circuit_kwargs = check_run_mocks[1].edit.call_args.kwargs
            assert circuit_kwargs["status"] == "completed"
            assert circuit_kwargs["conclusion"] == FAILURE_STR
            assert circuit_kwargs["output"]["title"] == f"{TOX_STR} interrupted by server restart"
        wh.cleanup.assert_awaited_once()

    async def test_completed_live_check_run_is_skipped_never_reseeded(self, stack: dict[str, Mock]) -> None:
        """A check run already completed on GitHub is skipped: never seeded, never edited, never reopened."""
        item = _item([(TOX_STR, 1)])
        wh, _, check_run_mocks = _make_github_webhook(item, supported_retests=[TOX_STR])
        check_run_mocks[1].status = "completed"

        with (
            patch("webhook_server.utils.startup_recovery.GithubWebhook", return_value=wh),
            patch("asyncio.to_thread", new=_inline_to_thread),
        ):
            await recover_interrupted_pull_requests([item])  # must not raise

        stack["runner_cls"].assert_not_called()
        wh._clone_repository.assert_not_awaited()
        check_run_mocks[1].edit.assert_not_called()  # never reopened, never concluded
        assert wh.active_check_runs == {}
        assert any("is already completed" in call.args[0] for call in wh.logger.info.call_args_list)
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

    async def test_conclude_failure_retains_entry_for_safety_net(self, stack: dict[str, Mock]) -> None:
        """A failed conclude edit keeps the run registered so the finally safety net retries it later."""
        item = _item([(TOX_STR, 1)])
        wh, _, check_run_mocks = _make_github_webhook(item, supported_retests=[], check_run_edit_errors=frozenset({1}))

        with (
            patch("webhook_server.utils.startup_recovery.GithubWebhook", return_value=wh),
            patch("asyncio.to_thread", new=_inline_to_thread),
        ):
            await recover_interrupted_pull_requests([item])  # must not raise

        assert wh.logger.exception.called
        assert wh.active_check_runs == {(_HEAD_SHA, TOX_STR): check_run_mocks[1]}
        wh.cleanup.assert_awaited_once()

    async def test_stamp_failure_skips_execution_and_leaves_run_for_safety_net(self, stack: dict[str, Mock]) -> None:
        """A failed startup-recovery stamp is logged, the check is not re-executed, and the run stays
        registered for the finally: cleanup to conclude."""
        item = _item([(TOX_STR, 1)])
        wh, _, check_run_mocks = _make_github_webhook(
            item, supported_retests=[TOX_STR], check_run_edit_errors=frozenset({1})
        )

        with (
            patch("webhook_server.utils.startup_recovery.GithubWebhook", return_value=wh),
            patch("asyncio.to_thread", new=_inline_to_thread),
        ):
            await recover_interrupted_pull_requests([item])  # must not raise

        stack["runner_cls"].return_value.run_retests.assert_not_awaited()
        assert wh.logger.exception.called
        assert wh.active_check_runs == {(_HEAD_SHA, TOX_STR): check_run_mocks[1]}
        wh.cleanup.assert_awaited_once()

    async def test_clone_head_mismatch_cancels_remaining_runs(self, stack: dict[str, Mock]) -> None:
        """A fetched PR ref that does not match the PR head SHA cancels the remaining runs and skips execution."""
        item = _item([(TOX_STR, 1), (CAN_BE_MERGED_STR, 2)])
        wh, _, check_run_mocks = _make_github_webhook(item, supported_retests=[TOX_STR])
        stack["run_command"].return_value = (True, _MOVED_SHA, "")

        with (
            patch("webhook_server.utils.startup_recovery.GithubWebhook", return_value=wh),
            patch("asyncio.to_thread", new=_inline_to_thread),
        ):
            await recover_interrupted_pull_requests([item])

        stack["runner_cls"].return_value.run_retests.assert_not_awaited()
        stack["pull_request_cls"].return_value.check_if_can_be_merged.assert_not_awaited()
        stack["owners_file_cls"].assert_not_called()
        assert stack["run_command"].await_count == 1
        assert stack["run_command"].call_args.kwargs["command"] == (
            f"git -C {_CLONE_DIR} rev-parse refs/remotes/origin/pr/42"
        )
        for run in check_run_mocks.values():
            # A head mismatch never burns the 1-retry stamp
            assert _stamp_calls(run) == []
            cancelled_kwargs = run.edit.call_args.kwargs
            assert cancelled_kwargs["status"] == "completed"
            assert cancelled_kwargs["conclusion"] == "cancelled"
            assert cancelled_kwargs["output"]["title"] == "Startup recovery cancelled"
            assert "head commit changed" in cancelled_kwargs["output"]["summary"]
        assert wh.active_check_runs == {}
        wh.cleanup.assert_awaited_once()

    async def test_rev_parse_failure_concludes_runs_as_failure(self, stack: dict[str, Mock]) -> None:
        """A HEAD verification that cannot run is logged and the queued runs are concluded as failures."""
        item = _item([(TOX_STR, 1)])
        wh, _, check_run_mocks = _make_github_webhook(item, supported_retests=[TOX_STR])
        stack["run_command"].return_value = (False, "", "fatal: not a git repository")

        with (
            patch("webhook_server.utils.startup_recovery.GithubWebhook", return_value=wh),
            patch("asyncio.to_thread", new=_inline_to_thread),
        ):
            await recover_interrupted_pull_requests([item])  # must not raise

        stack["runner_cls"].return_value.run_retests.assert_not_awaited()
        wh.logger.exception.assert_called_once()
        assert _stamp_calls(check_run_mocks[1]) == []
        failed_kwargs = check_run_mocks[1].edit.call_args.kwargs
        assert failed_kwargs["status"] == "completed"
        assert failed_kwargs["conclusion"] == FAILURE_STR
        wh.cleanup.assert_awaited_once()

    async def test_clone_failure_never_stamps_startup_recovered(self, stack: dict[str, Mock]) -> None:
        """A failure during _clone_repository never stamps `startup-recovered` (retry budget intact)."""
        item = _item([(TOX_STR, 1)])
        wh, _, check_run_mocks = _make_github_webhook(item, supported_retests=[TOX_STR])
        wh._clone_repository = AsyncMock(side_effect=RuntimeError("clone failed"))

        with (
            patch("webhook_server.utils.startup_recovery.GithubWebhook", return_value=wh),
            patch("asyncio.to_thread", new=_inline_to_thread),
        ):
            await recover_interrupted_pull_requests([item])  # must not raise

        stack["run_command"].assert_not_awaited()
        stack["owners_file_cls"].assert_not_called()
        stack["runner_cls"].assert_not_called()
        for run in check_run_mocks.values():
            assert _stamp_calls(run) == []
        assert check_run_mocks[1].edit.call_args.kwargs["conclusion"] == FAILURE_STR
        wh.cleanup.assert_awaited_once()

    async def test_owners_init_failure_never_stamps_startup_recovered(self, stack: dict[str, Mock]) -> None:
        """A failure during OwnersFileHandler.initialize() never stamps `startup-recovered`."""
        item = _item([(TOX_STR, 1)])
        wh, _, check_run_mocks = _make_github_webhook(item, supported_retests=[TOX_STR])
        stack["owners_file_cls"].return_value.initialize = AsyncMock(side_effect=RuntimeError("owners init failed"))

        with (
            patch("webhook_server.utils.startup_recovery.GithubWebhook", return_value=wh),
            patch("asyncio.to_thread", new=_inline_to_thread),
        ):
            await recover_interrupted_pull_requests([item])  # must not raise

        stack["runner_cls"].assert_not_called()
        stack["pull_request_cls"].assert_not_called()
        for run in check_run_mocks.values():
            assert _stamp_calls(run) == []
        assert check_run_mocks[1].edit.call_args.kwargs["conclusion"] == FAILURE_STR
        wh.cleanup.assert_awaited_once()

    async def test_stamp_happens_after_clone_pr_ref_and_owners_init(self, stack: dict[str, Mock]) -> None:
        """The startup-recovery stamp is the first edit and follows clone, rev-parse and owners-init."""
        item = _item([(TOX_STR, 1)])
        wh, _, check_run_mocks = _make_github_webhook(item, supported_retests=[TOX_STR])
        order: list[str] = []
        wh._clone_repository = AsyncMock(side_effect=lambda **_kwargs: order.append("clone"))
        stack["run_command"].side_effect = lambda **_kwargs: order.append("rev-parse") or (True, _HEAD_SHA, "")
        stack["owners_file_cls"].return_value.initialize = AsyncMock(side_effect=lambda: order.append("owners-init"))
        check_run_mocks[1].edit = Mock(side_effect=lambda *_args, **_kwargs: order.append("edit"))

        with (
            patch("webhook_server.utils.startup_recovery.GithubWebhook", return_value=wh),
            patch("asyncio.to_thread", new=_inline_to_thread),
        ):
            await recover_interrupted_pull_requests([item])

        # The first edit is the startup-recovery stamp, and it strictly follows the setup steps
        assert order[:4] == ["clone", "rev-parse", "owners-init", "edit"]
        assert _stamp_calls(check_run_mocks[1])

    async def test_recovery_unlinks_claimed_manifest_after_completion(
        self, stack: dict[str, Mock], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The claimed manifest stays on disk while recovery runs and is unlinked once it completes."""
        monkeypatch.delenv(STARTUP_RECOVERY_FILE_ENV, raising=False)
        item = _item([(TOX_STR, 1)])
        wh, pull_request, _check_run_mocks = _make_github_webhook(item, supported_retests=[TOX_STR])
        path = write_startup_recovery_manifest([item])
        assert path is not None
        try:
            claimed_path, interrupted_prs = claim_startup_recovery_manifest()
            assert interrupted_prs == [item]
            assert os.path.exists(claimed_path)  # survives on disk during recovery

            with (
                patch("webhook_server.utils.startup_recovery.GithubWebhook", return_value=wh),
                patch("asyncio.to_thread", new=_inline_to_thread),
            ):
                await recover_interrupted_pull_requests(interrupted_prs, manifest_path=claimed_path)

            assert not os.path.exists(claimed_path)
            stack["runner_cls"].return_value.run_retests.assert_awaited_once_with(
                supported_retests=[TOX_STR], pull_request=pull_request
            )
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(f"{path}.claimed-{os.getpid()}")
            os.environ.pop(STARTUP_RECOVERY_FILE_ENV, None)

    async def test_cancellation_restores_claimed_manifest_for_reclaim(
        self, stack: dict[str, Mock], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """CancelledError restores the claimed manifest to its base path (not deleted!) and re-raises,
        so a subsequent claim_startup_recovery_manifest() immediately reclaims it."""
        monkeypatch.delenv(STARTUP_RECOVERY_FILE_ENV, raising=False)
        item = _item([(TOX_STR, 1)])
        wh, _, _check_run_mocks = _make_github_webhook(item, supported_retests=[TOX_STR])
        wh.repository_by_github_app.get_check_run = Mock(side_effect=asyncio.CancelledError)
        path = write_startup_recovery_manifest([item])
        assert path is not None
        try:
            claimed_path, interrupted_prs = claim_startup_recovery_manifest()
            assert interrupted_prs == [item]

            with (
                patch("webhook_server.utils.startup_recovery.GithubWebhook", return_value=wh),
                patch("asyncio.to_thread", new=_inline_to_thread),
                pytest.raises(asyncio.CancelledError),
            ):
                await recover_interrupted_pull_requests(interrupted_prs, manifest_path=claimed_path)

            assert not os.path.exists(claimed_path)
            assert os.path.exists(path)  # renamed back to the base path, NOT deleted

            reclaimed_path, reclaimed_prs = claim_startup_recovery_manifest()
            assert reclaimed_path is not None
            assert reclaimed_prs == [item]  # immediately reclaimed for the next worker
        finally:
            for suffix in (f".claimed-{os.getpid()}", ""):
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(f"{path}{suffix}")
            os.environ.pop(STARTUP_RECOVERY_FILE_ENV, None)

    async def test_unhandled_gather_exception_logged_with_exc_info(self, stack: dict[str, Mock]) -> None:
        """An exception escaping _recover_pull_request (here: a crashing cleanup) is logged with traceback info."""
        item = _item([(TOX_STR, 1)])
        wh, _, _check_run_mocks = _make_github_webhook(item, supported_retests=[TOX_STR])
        wh.cleanup = AsyncMock(side_effect=RuntimeError("cleanup boom"))

        with (
            patch("webhook_server.utils.startup_recovery.GithubWebhook", return_value=wh),
            patch("asyncio.to_thread", new=_inline_to_thread),
            patch("webhook_server.utils.startup_recovery.get_logger_with_params") as mock_logger_factory,
        ):
            await recover_interrupted_pull_requests([item])  # must not raise

        logger = mock_logger_factory.return_value
        unhandled_calls = [
            call for call in logger.error.call_args_list if "Unhandled exception recovering" in call.args[0]
        ]
        assert len(unhandled_calls) == 1
        exc_info = unhandled_calls[0].kwargs["exc_info"]
        assert isinstance(exc_info, tuple) and len(exc_info) == 3
        assert exc_info[0] is RuntimeError

    @pytest.mark.parametrize(
        "cancel_point", ["seed", "clone", "body"], ids=["cancel-in-seed", "cancel-in-clone", "cancel-in-body"]
    )
    async def test_cancelled_error_still_cleans_up_and_reraises(
        self, stack: dict[str, Mock], cancel_point: str
    ) -> None:
        """CancelError at any stage re-raises and never skips cleanup, and the active check runs are
        left unconcluded (no failure edit) so the restored manifest resumes them on the replacement worker."""
        item = _item([(TOX_STR, 1)])
        wh, _, check_run_mocks = _make_github_webhook(item, supported_retests=[TOX_STR])
        if cancel_point == "seed":
            wh.repository_by_github_app.get_check_run = Mock(side_effect=asyncio.CancelledError)
        elif cancel_point == "clone":
            wh._clone_repository = AsyncMock(side_effect=asyncio.CancelledError)
        else:
            stack["owners_file_cls"].return_value.initialize = AsyncMock(side_effect=asyncio.CancelledError)

        with (
            patch("webhook_server.utils.startup_recovery.GithubWebhook", return_value=wh),
            patch("asyncio.to_thread", new=_inline_to_thread),
            pytest.raises(asyncio.CancelledError),
        ):
            await recover_interrupted_pull_requests([item])

        wh.cleanup.assert_awaited_once()
        for run in check_run_mocks.values():
            run.edit.assert_not_called()

    async def test_cancelled_error_is_reraised(self, stack: dict[str, Mock]) -> None:
        item = _item([(TOX_STR, 1)])
        with (
            patch("webhook_server.utils.startup_recovery.GithubWebhook", side_effect=asyncio.CancelledError),
            patch("asyncio.to_thread", new=_inline_to_thread),
            pytest.raises(asyncio.CancelledError),
        ):
            await recover_interrupted_pull_requests([item])


class TestConcludeSingleCheckRun:
    """_conclude_single_check_run pops the run only when the edit succeeded (Qodo #14)."""

    @pytest.fixture
    def github_webhook(self) -> Mock:
        return Mock(active_check_runs={}, logger=Mock(), log_prefix="[TEST]")

    async def test_success_pops_entry(self, github_webhook: Mock) -> None:
        run = Mock()
        github_webhook.active_check_runs[(_HEAD_SHA, TOX_STR)] = run

        with patch("asyncio.to_thread", new=_inline_to_thread):
            await _conclude_single_check_run(
                github_webhook=github_webhook,
                head_sha=_HEAD_SHA,
                check_name=TOX_STR,
                conclusion="cancelled",
                title="t",
                summary="s",
            )

        assert github_webhook.active_check_runs == {}

    async def test_edit_failure_retains_entry(self, github_webhook: Mock) -> None:
        """A failed conclude edit leaves the run registered so the finally safety net retries it."""
        run = Mock()
        run.edit = Mock(side_effect=RuntimeError("edit boom"))
        github_webhook.active_check_runs[(_HEAD_SHA, TOX_STR)] = run

        with patch("asyncio.to_thread", new=_inline_to_thread):
            await _conclude_single_check_run(
                github_webhook=github_webhook,
                head_sha=_HEAD_SHA,
                check_name=TOX_STR,
                conclusion=FAILURE_STR,
                title="t",
                summary="s",
            )

        assert github_webhook.active_check_runs[(_HEAD_SHA, TOX_STR)] is run
        github_webhook.logger.exception.assert_called_once()

    async def test_unknown_run_is_noop(self, github_webhook: Mock) -> None:
        with patch("asyncio.to_thread", new=_inline_to_thread):
            await _conclude_single_check_run(
                github_webhook=github_webhook,
                head_sha=_HEAD_SHA,
                check_name=TOX_STR,
                conclusion=FAILURE_STR,
                title="t",
                summary="s",
            )

        assert github_webhook.active_check_runs == {}


class TestWriteStartupRecoveryManifest:
    """write_startup_recovery_manifest persists interrupted PRs and exposes the path via env var."""

    @pytest.fixture
    def manifest_env(self, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
        """Isolate the manifest env var per test and scrub whatever production wrote."""
        monkeypatch.delenv(STARTUP_RECOVERY_FILE_ENV, raising=False)
        yield
        os.environ.pop(STARTUP_RECOVERY_FILE_ENV, None)

    def test_empty_list_clears_env_and_returns_none(self, manifest_env: None, tmp_path: Path) -> None:
        monkeypatch_path = str(tmp_path / "old-manifest.json")
        os.environ[STARTUP_RECOVERY_FILE_ENV] = monkeypatch_path

        assert write_startup_recovery_manifest([]) is None
        assert STARTUP_RECOVERY_FILE_ENV not in os.environ

    def test_non_empty_writes_manifest_and_sets_env(self, manifest_env: None) -> None:
        item = _item([(TOX_STR, 1), (CAN_BE_MERGED_STR, 2)])

        path = write_startup_recovery_manifest([item])

        assert path is not None
        assert os.environ[STARTUP_RECOVERY_FILE_ENV] == path
        assert os.path.exists(path)
        try:
            payload = json.loads(Path(path).read_text(encoding="utf-8"))
        finally:
            os.unlink(path)
        assert payload == [
            {
                "repository": "org/repo",
                "pr_number": 42,
                "head_sha": _HEAD_SHA,
                "checks": [
                    {"check_name": TOX_STR, "check_run_id": 1},
                    {"check_name": CAN_BE_MERGED_STR, "check_run_id": 2},
                ],
            }
        ]


class TestClaimStartupRecoveryManifest:
    """claim_startup_recovery_manifest atomically renames the manifest to .claimed-<pid> so one
    live worker owns it (and its on-disk file) until recovery finishes and unlinks it."""

    @pytest.fixture
    def manifest_env(self, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
        """Isolate the manifest env var per test and scrub whatever production wrote."""
        monkeypatch.delenv(STARTUP_RECOVERY_FILE_ENV, raising=False)
        yield
        os.environ.pop(STARTUP_RECOVERY_FILE_ENV, None)

    def test_no_env_var_returns_empty_tuple(self, manifest_env: None) -> None:
        assert claim_startup_recovery_manifest() == (None, [])

    def test_valid_manifest_is_claimed_and_kept_until_recovery(self, manifest_env: None) -> None:
        """A valid manifest is atomically renamed to .claimed-<pid>; the file stays on disk at
        claimed_path until recover_interrupted_pull_requests(..., manifest_path=claimed_path) finishes."""
        item = _item([(TOX_STR, 1)])
        path = write_startup_recovery_manifest([item])
        assert path is not None
        claimed_path = f"{path}.claimed-{os.getpid()}"

        try:
            claimed, interrupted_prs = claim_startup_recovery_manifest()

            assert claimed == claimed_path
            assert interrupted_prs == [item]
            assert not os.path.exists(path)
            assert os.path.exists(claimed_path)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(claimed_path)

    def test_second_concurrent_worker_gets_nothing(self, manifest_env: None) -> None:
        """After the first worker claimed (renamed) the manifest, a second worker gets (None, [])
        and cannot steal the first worker's claimed file."""
        item = _item([(TOX_STR, 1)])
        path = write_startup_recovery_manifest([item])
        assert path is not None
        first_claimed, interrupted_prs = claim_startup_recovery_manifest()
        assert interrupted_prs == [item]

        try:
            assert claim_startup_recovery_manifest() == (None, [])
            assert first_claimed == f"{path}.claimed-{os.getpid()}"
            assert os.path.exists(first_claimed)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(first_claimed)

    def test_stale_claim_from_dead_worker_is_reclaimed(self, manifest_env: None) -> None:
        """A .claimed-<dead_pid> file left behind by a dead worker is reclaimed via os.replace."""
        item = _item([(TOX_STR, 1)])
        path = write_startup_recovery_manifest([item])
        assert path is not None
        dead = subprocess.Popen(args=[sys.executable, "-c", "pass"])
        assert dead.wait() == 0  # reaped: os.kill(dead.pid, 0) raises ProcessLookupError
        stale_path = f"{path}.claimed-{dead.pid}"
        os.replace(path, stale_path)  # simulate the worker that claimed and then died

        try:
            claimed, interrupted_prs = claim_startup_recovery_manifest()

            assert claimed == f"{path}.claimed-{os.getpid()}"
            assert interrupted_prs == [item]
            assert not os.path.exists(stale_path)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(f"{path}.claimed-{os.getpid()}")

    def test_live_claim_from_running_worker_is_not_stolen(self, manifest_env: None) -> None:
        """A .claimed-<live_pid> file owned by a running worker (os.kill succeeds) is never stolen."""
        item = _item([(TOX_STR, 1)])
        path = write_startup_recovery_manifest([item])
        assert path is not None
        owner = subprocess.Popen(args=[sys.executable, "-c", "import time; time.sleep(60)"])
        live_path = f"{path}.claimed-{owner.pid}"
        os.replace(path, live_path)  # simulate the worker that claimed and is still alive

        try:
            assert claim_startup_recovery_manifest() == (None, [])
            assert os.path.exists(live_path)
            assert not os.path.exists(f"{path}.claimed-{os.getpid()}")
        finally:
            owner.kill()
            owner.wait()
            with contextlib.suppress(FileNotFoundError):
                os.unlink(live_path)

    def test_claim_by_unsignallable_pid_is_not_stolen(self, manifest_env: None) -> None:
        """A .claimed-1 file (os.kill(1, 0) raises PermissionError for unprivileged workers) is not stolen."""
        item = _item([(TOX_STR, 1)])
        path = write_startup_recovery_manifest([item])
        assert path is not None
        live_path = f"{path}.claimed-1"
        os.replace(path, live_path)  # a privileged worker (pid 1) owns the claim

        try:
            with patch("webhook_server.utils.startup_recovery.os.kill", side_effect=PermissionError):
                assert claim_startup_recovery_manifest() == (None, [])
            assert os.path.exists(live_path)
        finally:
            os.unlink(live_path)

    @pytest.mark.parametrize(
        ("raw_content", "expect_exception_log"),
        [
            pytest.param('{"repository": "not-a-list"}', False, id="invalid-root-type"),
            pytest.param("{corrupt json", True, id="corrupt-json"),
        ],
    )
    def test_invalid_manifest_returns_empty_list_and_unlinks(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, raw_content: str, expect_exception_log: bool
    ) -> None:
        path = tmp_path / "manifest.json"
        path.write_text(raw_content, encoding="utf-8")
        monkeypatch.setenv(STARTUP_RECOVERY_FILE_ENV, str(path))

        with patch("webhook_server.utils.startup_recovery.get_logger_with_params") as mock_logger_factory:
            assert claim_startup_recovery_manifest() == (None, [])

        logger = mock_logger_factory.return_value
        assert logger.exception.called is expect_exception_log
        assert not os.path.exists(path)
        assert not os.path.exists(f"{path}.claimed-{os.getpid()}")

    def test_missing_manifest_file_returns_empty_list(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        path = tmp_path / "missing.json"
        monkeypatch.setenv(STARTUP_RECOVERY_FILE_ENV, str(path))

        assert claim_startup_recovery_manifest() == (None, [])
