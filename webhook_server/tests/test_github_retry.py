"""Tests for webhook_server.utils.github_retry module."""

import asyncio
import logging
from unittest.mock import AsyncMock, Mock, patch

import pytest
from github.GithubException import BadCredentialsException, GithubException, UnknownObjectException
from requests.exceptions import ConnectionError as RequestsConnectionError
from urllib3.exceptions import MaxRetryError, ResponseError

from webhook_server.utils.github_retry import (
    ThreadInFlightTracker,
    _run_tracked,
    bind_thread_tracker,
    github_api_call,
    github_api_call_sync,
    reset_thread_tracker,
)

LOG_PREFIX = "[test/repo #1]"


@pytest.fixture()
def mock_logger() -> logging.Logger:
    """Provide a mock logger for github_api_call tests."""
    return Mock(spec=logging.Logger)


class TestGithubApiCall:
    @patch("webhook_server.utils.github_retry.asyncio.sleep", new_callable=AsyncMock)
    async def test_success_and_arg_forwarding(self, mock_sleep: AsyncMock, mock_logger: Mock) -> None:
        func = Mock(return_value="done")
        result = await github_api_call(
            func, "pos_arg", logger=mock_logger, log_prefix=LOG_PREFIX, key1="val1", key2="val2"
        )
        assert result == "done"
        func.assert_called_once_with("pos_arg", key1="val1", key2="val2")

        assert (
            await github_api_call(lambda: "lambda_value", logger=mock_logger, log_prefix=LOG_PREFIX) == "lambda_value"
        )
        mock_sleep.assert_not_called()

    @pytest.mark.parametrize(
        "exc",
        [
            pytest.param(GithubException(status=500, data={"message": "Internal Server Error"}), id="http-500"),
            pytest.param(GithubException(status=502, data={"message": "Bad Gateway"}), id="http-502"),
            pytest.param(GithubException(status=503, data={"message": "Service Unavailable"}), id="http-503"),
            pytest.param(GithubException(status=504, data={"message": "Gateway Timeout"}), id="http-504"),
            pytest.param(RequestsConnectionError("Connection refused"), id="connection-error"),
            pytest.param(MaxRetryError(pool=Mock(), url="https://api.github.com"), id="max-retry-error"),
            pytest.param(ResponseError("too many 500 error responses"), id="response-error"),
            pytest.param(Exception("Got 500 error responses from server"), id="msg-500-error-responses"),
            pytest.param(Exception("Max retries exceeded with url: /repos/org/repo"), id="msg-max-retries"),
        ],
    )
    @patch("webhook_server.utils.github_retry.asyncio.sleep", new_callable=AsyncMock)
    async def test_retries_transient_errors(self, mock_sleep: AsyncMock, mock_logger: Mock, exc: Exception) -> None:
        func = Mock(side_effect=[exc, "ok"])
        result = await github_api_call(func, logger=mock_logger, log_prefix=LOG_PREFIX)
        assert result == "ok"
        assert func.call_count == 2
        mock_sleep.assert_called_once_with(2)

    @pytest.mark.parametrize(
        "exc",
        [
            pytest.param(UnknownObjectException(status=404, data={"message": "Not Found"}), id="http-404"),
            pytest.param(BadCredentialsException(status=401, data={"message": "Bad credentials"}), id="http-401"),
            pytest.param(GithubException(status=403, data={"message": "Forbidden"}), id="http-403"),
            pytest.param(GithubException(status=422, data={"message": "Unprocessable Entity"}), id="http-422"),
            # Non-standard status exercises _is_retryable's unknown-status fallback (github_retry.py:L69)
            pytest.param(GithubException(status=418, data={"message": "I'm a teapot"}), id="http-418-unknown"),
            pytest.param(ValueError("bad value"), id="value-error"),
            pytest.param(asyncio.CancelledError(), id="cancelled-error"),
        ],
    )
    @patch("webhook_server.utils.github_retry.asyncio.sleep", new_callable=AsyncMock)
    async def test_no_retry_on_permanent_errors(
        self, mock_sleep: AsyncMock, mock_logger: Mock, exc: BaseException
    ) -> None:
        func = Mock(side_effect=exc)
        with pytest.raises(type(exc)):
            await github_api_call(func, logger=mock_logger, log_prefix=LOG_PREFIX)
        func.assert_called_once()
        mock_sleep.assert_not_called()

    @patch("webhook_server.utils.github_retry.asyncio.sleep", new_callable=AsyncMock)
    async def test_exhausted_retries_exponential_backoff_and_warning_log(
        self, mock_sleep: AsyncMock, mock_logger: Mock
    ) -> None:
        ex = GithubException(status=500, data={"message": "Internal Server Error"})
        func = Mock(side_effect=ex)
        with pytest.raises(GithubException, match="Internal Server Error"):
            await github_api_call(func, logger=mock_logger, log_prefix=LOG_PREFIX)

        # _MAX_RETRIES + 1 total attempts = 5; delays: 2, 4, 8, 16
        assert func.call_count == 5
        assert [call.args[0] for call in mock_sleep.call_args_list] == [2, 4, 8, 16]
        assert mock_logger.warning.call_count == 4
        assert mock_logger.warning.call_args_list[0].args[1] == f"{LOG_PREFIX} "
        assert [c.args[2] for c in mock_logger.warning.call_args_list] == [1, 2, 3, 4]
        assert mock_logger.warning.call_args_list[0].args[3] == 5


class TestGithubApiCallSync:
    """The synchronous twin is used by token selection, which cannot await."""

    @patch("webhook_server.utils.github_retry.time.sleep")
    def test_success_and_arg_forwarding(self, mock_sleep: Mock, mock_logger: Mock) -> None:
        func = Mock(return_value="ok")
        result = github_api_call_sync(func, "positional", keyword="value", logger=mock_logger, log_prefix=LOG_PREFIX)
        assert result == "ok"
        func.assert_called_once_with("positional", keyword="value")
        mock_sleep.assert_not_called()

    @patch("webhook_server.utils.github_retry.time.sleep")
    def test_exponential_backoff_sequence(self, mock_sleep: Mock, mock_logger: Mock) -> None:
        """2, 4, 8, 16 - the full ladder before retries are exhausted."""
        ex = GithubException(status=503, data={"message": "Service Unavailable"})
        func = Mock(side_effect=[ex, ex, ex, ex, "ok"])

        result = github_api_call_sync(func, logger=mock_logger, log_prefix=LOG_PREFIX)

        assert result == "ok"
        assert [call.args[0] for call in mock_sleep.call_args_list] == [2, 4, 8, 16]

    @patch("webhook_server.utils.github_retry.time.sleep")
    def test_raises_after_retries_exhausted(self, mock_sleep: Mock, mock_logger: Mock) -> None:
        ex = GithubException(status=500, data={"message": "Internal Server Error"})
        func = Mock(side_effect=ex)

        with pytest.raises(GithubException):
            github_api_call_sync(func, logger=mock_logger, log_prefix=LOG_PREFIX)

        assert func.call_count == 5
        assert mock_sleep.call_count == 4
        assert mock_logger.warning.call_count == 4

    @pytest.mark.parametrize(
        "exc",
        [
            pytest.param(GithubException(status=403, data={"message": "API rate limit exceeded"}), id="http-403"),
            pytest.param(BadCredentialsException(status=401, data={"message": "Bad credentials"}), id="http-401"),
        ],
    )
    @patch("webhook_server.utils.github_retry.time.sleep")
    def test_no_retry_on_permanent_errors(self, mock_sleep: Mock, mock_logger: Mock, exc: Exception) -> None:
        func = Mock(side_effect=exc)
        with pytest.raises(type(exc)):
            github_api_call_sync(func, logger=mock_logger, log_prefix=LOG_PREFIX)
        func.assert_called_once()
        mock_sleep.assert_not_called()


class TestThreadInFlightTracker:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("exc", [RuntimeError("executor shutdown"), asyncio.CancelledError()])
    async def test_cleanup_runs_when_to_thread_rejected_or_cancelled_before_start(
        self, mock_logger: Mock, exc: BaseException
    ) -> None:
        """If executor submission fails or is cancelled before starting, cleanup still runs immediately."""
        cleaned = Mock()
        tracker = ThreadInFlightTracker(cleaned)
        token = bind_thread_tracker(tracker)
        func = Mock(return_value="never")
        try:
            with patch("asyncio.to_thread", new=AsyncMock(side_effect=exc)):
                with pytest.raises(type(exc)):
                    await github_api_call(func, logger=mock_logger, log_prefix=LOG_PREFIX)
        finally:
            reset_thread_tracker(token)
            tracker.mark_caller_done()

        func.assert_not_called()
        cleaned.assert_called_once()

    def test_run_tracked_aborts_without_calling_func_if_caller_already_done(self) -> None:
        """A queued call dequeued after caller cancellation aborts instead of executing func."""
        cleaned = Mock()
        tracker = ThreadInFlightTracker(cleaned)
        tracker.mark_caller_done()
        cleaned.assert_called_once()

        func = Mock(return_value="should-not-run")
        with pytest.raises(asyncio.CancelledError):
            _run_tracked(tracker, func)

        func.assert_not_called()
        cleaned.assert_called_once()
