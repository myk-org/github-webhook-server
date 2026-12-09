"""Tests for webhook_server.utils.staleness — staleness detection and debounce."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest

from webhook_server.utils.staleness import MergeCheckDebouncer, is_stale_for_pr


async def _wait_for_event_or_fail(
    event: asyncio.Event,
    watched_tasks: list[asyncio.Task[Any]],
    *,
    timeout: float = 5.0,
) -> None:
    """Wait until *event* is set, failing immediately if a watched task exits early or times out."""
    waiter = asyncio.create_task(event.wait())
    try:
        done, _ = await asyncio.wait(
            [waiter, *watched_tasks],
            timeout=timeout,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if not done:
            raise TimeoutError("Timed out waiting for debounce sleep event")
        if not event.is_set():
            for task in watched_tasks:
                if task.done():
                    exc = task.exception()
                    if exc is not None:
                        raise exc
                    raise AssertionError("Scheduled debounce task completed before entering sleep")
            raise AssertionError("Debounce wait exited before event was set")
    finally:
        if not waiter.done():
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)


class TestIsStaleForPr:
    """Tests for the is_stale_for_pr staleness utility."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("current_head", "webhook_sha", "expected_stale"),
        [
            pytest.param(
                "abc1234567890abc1234567890abc1234567890ab",  # pragma: allowlist secret
                "abc1234567890abc1234567890abc1234567890ab",  # pragma: allowlist secret
                False,
                id="matching-sha",
            ),
            pytest.param(
                "new_head_sha_0000000000000000000000000000000",
                "old_sha_000000000000000000000000000000000000",
                True,
                id="differing-sha",
            ),
        ],
    )
    async def test_is_stale_for_pr(self, current_head: str, webhook_sha: str, expected_stale: bool) -> None:
        pr = Mock()
        logger = Mock()
        with patch("webhook_server.utils.staleness.github_api_call", new_callable=AsyncMock) as mock_api:
            mock_api.return_value = current_head

            result = await is_stale_for_pr(
                pull_request=pr,
                webhook_sha=webhook_sha,
                logger=logger,
                log_prefix="[TEST]",
            )

        assert result is expected_stale
        mock_api.assert_awaited_once()
        _, kwargs = mock_api.call_args
        assert kwargs["logger"] is logger
        assert kwargs["log_prefix"] == "[TEST]"
        if expected_stale:
            logger.info.assert_called_once()
            call_str = str(logger.info.call_args)
            assert webhook_sha[:7] in call_str
            assert current_head[:7] in call_str
        else:
            logger.info.assert_not_called()


class TestMergeCheckDebouncer:
    """Tests for the MergeCheckDebouncer coalescing mechanism."""

    @pytest.mark.asyncio
    async def test_single_call_waits_window_logs_and_clears_pending(self) -> None:
        """A single scheduled callback waits the configured window, executes, logs info, and clears pending."""
        debouncer = MergeCheckDebouncer(window=0.3)
        logger = Mock()
        callback = AsyncMock()
        sleep_started = asyncio.Event()
        release_sleep = asyncio.Event()
        seen_delays: list[float] = []

        async def _gated_sleep(delay: float) -> None:
            seen_delays.append(delay)
            sleep_started.set()
            await release_sleep.wait()

        with patch("webhook_server.utils.staleness.asyncio.sleep", side_effect=_gated_sleep):
            task = asyncio.create_task(
                debouncer.schedule(
                    repo_full_name="org/test-repo",
                    pr_number=42,
                    callback=callback,
                    logger=logger,
                    log_prefix="[TEST]",
                )
            )
            await _wait_for_event_or_fail(sleep_started, [task])
            callback.assert_not_awaited()
            assert seen_delays == [0.3]

            release_sleep.set()
            await task

        callback.assert_awaited_once()
        assert ("org/test-repo", 42) not in debouncer._pending
        formatted_infos = [
            (c.args[0] % c.args[1:] if len(c.args) > 1 else str(c.args[0])).lower() for c in logger.info.call_args_list
        ]
        assert any("pr #42" in msg for msg in formatted_infos)

    @pytest.mark.asyncio
    async def test_rapid_calls_coalesce_to_last_and_log_supersession(self) -> None:
        """Multiple rapid calls for the same PR only execute the last one and log supersession."""
        debouncer = MergeCheckDebouncer(window=0.15)
        logger = Mock()
        callbacks = [AsyncMock(), AsyncMock(), AsyncMock()]
        real_sleep = asyncio.sleep
        last_sleeping = asyncio.Event()
        release_last = asyncio.Event()

        async def _sleep(_delay: float) -> None:
            last_sleeping.set()
            await release_last.wait()

        with patch("webhook_server.utils.staleness.asyncio.sleep", side_effect=_sleep):
            tasks = [
                asyncio.create_task(
                    debouncer.schedule(
                        repo_full_name="org/test-repo",
                        pr_number=42,
                        callback=cb,
                        logger=logger,
                        log_prefix="[TEST]",
                    )
                )
                for cb in callbacks
            ]
            # Let all 3 schedule() calls run and cancel predecessors before releasing the final sleep
            await real_sleep(0)
            await _wait_for_event_or_fail(last_sleeping, [tasks[-1]])
            release_last.set()
            await asyncio.gather(*tasks)

        callbacks[0].assert_not_awaited()
        callbacks[1].assert_not_awaited()
        callbacks[2].assert_awaited_once()
        debug_calls = [str(c).lower() for c in logger.debug.call_args_list]
        assert any("cancelled" in call or "superseded" in call for call in debug_calls)

    @pytest.mark.asyncio
    async def test_different_prs_and_repos_are_independent(self) -> None:
        """Calls for different PRs or different repos execute independently."""
        debouncer = MergeCheckDebouncer(window=0.1)
        logger = Mock()
        cb_repo_a_pr1, cb_repo_a_pr2, cb_repo_b_pr1 = AsyncMock(), AsyncMock(), AsyncMock()

        with patch("webhook_server.utils.staleness.asyncio.sleep", new_callable=AsyncMock):
            await asyncio.gather(
                debouncer.schedule("org/repo-a", 1, cb_repo_a_pr1, logger=logger, log_prefix="[TEST]"),
                debouncer.schedule("org/repo-a", 2, cb_repo_a_pr2, logger=logger, log_prefix="[TEST]"),
                debouncer.schedule("org/repo-b", 1, cb_repo_b_pr1, logger=logger, log_prefix="[TEST]"),
            )

        cb_repo_a_pr1.assert_awaited_once()
        cb_repo_a_pr2.assert_awaited_once()
        cb_repo_b_pr1.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_callback_exception_propagates_and_debouncer_recovers(self) -> None:
        """A callback exception propagates and leaves the debouncer usable for subsequent calls."""
        debouncer = MergeCheckDebouncer(window=0.05)
        logger = Mock()
        failing_callback = AsyncMock(side_effect=RuntimeError("merge check failed"))
        good_callback = AsyncMock()

        with patch("webhook_server.utils.staleness.asyncio.sleep", new_callable=AsyncMock):
            with pytest.raises(RuntimeError, match="merge check failed"):
                await debouncer.schedule("org/test-repo", 42, failing_callback, logger=logger, log_prefix="[TEST]")

            await debouncer.schedule("org/test-repo", 42, good_callback, logger=logger, log_prefix="[TEST]")

        good_callback.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_external_cancellation_propagates_without_running_callback(self) -> None:
        """Directly cancelling the internal task re-raises CancelledError without running the callback."""
        debouncer = MergeCheckDebouncer(window=5.0)
        logger = Mock()
        callback = AsyncMock()
        sleep_started = asyncio.Event()
        never_set = asyncio.Event()

        async def _blocking_sleep(_delay: float) -> None:
            sleep_started.set()
            await never_set.wait()

        with patch("webhook_server.utils.staleness.asyncio.sleep", side_effect=_blocking_sleep):
            schedule_task = asyncio.create_task(
                debouncer.schedule("org/test-repo", 42, callback, logger=logger, log_prefix="[TEST]")
            )
            await _wait_for_event_or_fail(sleep_started, [schedule_task])

            internal_task = debouncer._pending.get(("org/test-repo", 42))
            assert internal_task is not None
            internal_task.cancel()

            with pytest.raises(asyncio.CancelledError):
                await schedule_task

        callback.assert_not_awaited()
