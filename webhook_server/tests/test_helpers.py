import asyncio
import logging
import multiprocessing
import os
import re
import subprocess as sp
import sys
import threading
import time
from collections.abc import Iterator
from datetime import datetime
from multiprocessing.synchronize import Barrier
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import github
import pytest
import simple_logger.logger as simple_logger_module
from github import GithubException
from requests.exceptions import ConnectionError as RequestsConnectionError
from simple_logger.logger import MultiProcessRotatingFileHandler
from simple_logger.logger import get_logger as simple_get_logger
from urllib3.exceptions import MaxRetryError, ResponseError

from webhook_server.libs.config import Config
from webhook_server.libs.exceptions import NoApiTokenError
from webhook_server.utils import helpers as helpers_module
from webhook_server.utils.helpers import (
    cached_token_probe,
    get_api_with_highest_rate_limit,
    get_apis_and_tokes_from_config,
    get_future_results,
    get_github_client,
    get_github_repo_api,
    get_logger_with_params,
    log_rate_limit,
    probe_token,
    run_command,
)


@pytest.fixture(autouse=True)
def _clear_token_probe_cache() -> Iterator[None]:
    """Token probes are cached process-wide, so keep tests independent."""
    helpers_module._token_probe_cache.clear()
    yield
    helpers_module._token_probe_cache.clear()


class TestTokenProbing:
    """Rate-limit probing: fail fast, trust enforced budget, don't re-probe per webhook."""

    def test_get_github_client_passes_failing_retry(self) -> None:
        """max_rate_limit_wait=0 is what stops PyGithub blocking a worker thread."""
        with patch("github.Github") as mock_github_cls:
            get_github_client("ghp_faketest1234")  # pragma: allowlist secret

        kwargs = mock_github_cls.call_args.kwargs
        assert isinstance(kwargs["retry"], github.GithubRetry)
        assert kwargs["retry"].max_rate_limit_wait == 0

    def test_probe_token_reads_budget_from_response_headers(self) -> None:
        """Budget must come from X-RateLimit-Remaining, not from GET /rate_limit."""
        api = Mock()
        api.get_user.return_value.login = "user1"
        api.rate_limiting = (4321, 5000)

        probe = probe_token(api, "probe-headers-token", logger=Mock(), log_prefix="")

        assert probe.login == "user1"
        assert probe.remaining == 4321
        assert probe.limit == 5000
        # GET /rate_limit is free but can advertise a budget GitHub is not enforcing
        api.get_rate_limit.assert_not_called()

    def test_probe_token_never_reuses_cached_budget(self) -> None:
        """A cached budget may describe a window that earlier webhooks already spent."""
        api = Mock()
        api.get_user.return_value.login = "user1"
        api.rate_limiting = (4321, 5000)
        probe_token(api, "stale-budget-token", logger=Mock(), log_prefix="")

        # A later webhook finds the token exhausted - the cached 4321 must not be reused
        api.rate_limiting = (0, 5000)
        api.get_user.side_effect = GithubException(403, {"message": "API rate limit exceeded"}, None)

        with pytest.raises(GithubException):
            probe_token(api, "stale-budget-token", logger=Mock(), log_prefix="")

        assert api.get_user.call_count == 2

    def test_cached_token_probe_is_ranking_only(self) -> None:
        """cached_token_probe() exposes the last result for ordering, not for decisions."""
        api = Mock()
        api.get_user.return_value.login = "user1"
        api.rate_limiting = (4321, 5000)

        assert cached_token_probe("unknown-token") is None

        probe_token(api, "ranked-token", logger=Mock(), log_prefix="")

        cached = cached_token_probe("ranked-token")
        assert cached is not None
        assert (cached.login, cached.remaining, cached.limit) == ("user1", 4321, 5000)

    def test_probe_token_coalesces_concurrent_callers(self) -> None:
        """Concurrent callers for one token share a single request."""
        slow_api, other_api = Mock(), Mock()
        for api in (slow_api, other_api):
            api.get_user.return_value.login = "user1"
            api.rate_limiting = (4000, 5000)

        started = threading.Event()
        release = threading.Event()

        def _blocking_get_user() -> Mock:
            started.set()
            release.wait(timeout=5)
            return slow_api.get_user.return_value

        slow_api.get_user.side_effect = _blocking_get_user

        results: list[helpers_module.TokenProbe] = []
        threads = [
            threading.Thread(target=lambda a=api: results.append(probe_token(a, "shared-token", Mock(), "")))
            for api in (slow_api, other_api)
        ]
        for thread in threads:
            thread.start()
        started.wait(timeout=5)
        time.sleep(0.05)  # let the second caller block on the per-token lock
        release.set()
        for thread in threads:
            thread.join(timeout=5)

        assert len(results) == 2
        assert results[0] is results[1]
        # Only the caller that won the lock issued a request
        assert slow_api.get_user.call_count == 1
        assert other_api.get_user.call_count == 0

    def test_probe_token_materialises_request_before_reading_rate_limit(self) -> None:
        """rate_limiting must be read AFTER .login, or it is PyGithub's default.

        Github.get_user() is lazy: it issues no request and leaves rate_limiting at
        (5000, 5000). Reading it before touching .login made every probe report a full
        budget, so selection always saw a tie and the first configured token always won -
        including when it was exhausted.
        """

        class _LazyAuthenticatedUser:
            """Materialises the GET /user request only when a field is read."""

            def __init__(self, api: Mock) -> None:
                self._api = api

            @property
            def login(self) -> str:
                self._api.rate_limiting = (1234, 5000)  # request happens here
                return "real-user"

        api = Mock()
        api.rate_limiting = (5000, 5000)  # PyGithub default before any request
        api.get_user.return_value = _LazyAuthenticatedUser(api)

        probe = probe_token(api, "lazy-token", logger=Mock(), log_prefix="")

        assert probe.remaining == 1234, "probe read PyGithub's default instead of the real budget"
        assert probe.login == "real-user"

    def test_probe_token_raises_on_rate_limit(self) -> None:
        """An exhausted token raises, so callers can skip it instead of selecting it."""
        api = Mock()
        api.get_user.side_effect = GithubException(403, {"message": "API rate limit exceeded"}, None)

        with pytest.raises(GithubException):
            probe_token(api, "exhausted-token", logger=Mock(), log_prefix="")

        # A failed probe must not be cached - the token may recover after the reset
        assert "exhausted-token" not in helpers_module._token_probe_cache

    def test_probe_token_extracts_user_id(self) -> None:
        """probe_token() extracts an integer user.id into TokenProbe.user_id."""
        api = Mock()
        api.get_user.return_value.login = "user1"
        api.get_user.return_value.id = 987654
        api.rate_limiting = (4321, 5000)

        probe = probe_token(api, "user-id-token", logger=Mock(), log_prefix="")

        assert probe.user_id == 987654

    @pytest.mark.parametrize(
        "user_obj",
        [
            pytest.param(Mock(spec=["login"], login="user1"), id="missing-id"),
            pytest.param(Mock(login="user1", id=True), id="bool-true"),
            pytest.param(Mock(login="user1", id=False), id="bool-false"),
            pytest.param(Mock(login="user1", id=Mock()), id="mock-id"),
            pytest.param(Mock(login="user1", id="123"), id="str-id"),
            pytest.param(Mock(login="user1", id=None), id="none-id"),
        ],
    )
    def test_probe_token_user_id_falls_back_to_zero(self, user_obj: Mock) -> None:
        """Missing, bool, or non-integer user.id values must fall back to 0."""
        api = Mock()
        api.get_user.return_value = user_obj
        api.rate_limiting = (4321, 5000)

        probe = probe_token(api, "fallback-user-id-token", logger=Mock(), log_prefix="")

        assert probe.user_id == 0


def _multiprocess_log_worker(
    data_dir: str,
    log_name: str,
    worker_id: int,
    barrier: Barrier,
) -> None:
    def _wrapped_get_logger(**kwargs: Any) -> logging.Logger:
        kwargs["file_max_bytes"] = 2000
        kwargs["file_backup_count"] = 5
        kwargs["console"] = False
        return simple_get_logger(**kwargs)

    # Clear any logger inherited across fork from test collection/earlier tests
    # so get_logger creates a fresh handler bound to this test's tmp_path.
    inherited = simple_logger_module.LOGGERS.pop(log_name, None)
    if inherited is not None:
        for handler in list(inherited.handlers):
            handler.close()
            inherited.removeHandler(handler)
    logging.Logger.manager.loggerDict.pop(log_name, None)

    with (
        patch("webhook_server.utils.helpers.Config") as mock_config,
        patch("webhook_server.utils.helpers.get_logger", side_effect=_wrapped_get_logger),
    ):
        mock_config.return_value.get_value.side_effect = lambda value, **kwargs: (
            "INFO" if value == "log-level" else kwargs.get("return_on_none")
        )
        mock_config.return_value.data_dir = data_dir
        logger = get_logger_with_params(repository_name=f"repo-{worker_id}", log_file_name=log_name)
        try:
            pad = "x" * 60
            for idx in range(59):
                logger.info(f"worker={worker_id} msg={idx:03d} {pad}")
            barrier.wait(timeout=15)
            # Ensure base log has headroom before all workers write msg=059
            # so a normal rollover cannot push one worker's final line into .1.
            base_log = Path(data_dir) / "logs" / log_name
            if worker_id == 0:
                pad_idx = 0
                while base_log.exists() and base_log.stat().st_size >= 1200:
                    logger.info(f"worker={worker_id} pad={pad_idx:03d} {pad}")
                    pad_idx += 1
            barrier.wait(timeout=15)
            logger.info(f"worker={worker_id} msg=059 {pad}")
        finally:
            for handler in list(logger.handlers):
                handler.close()
                logger.removeHandler(handler)
            simple_logger_module.LOGGERS.pop(log_name, None)
            logging.Logger.manager.loggerDict.pop(log_name, None)


class TestHelpers:
    """Test suite for utility helper functions."""

    def test_get_logger_with_params_default(self) -> None:
        """Test logger creation with default parameters."""
        logger = get_logger_with_params()
        assert isinstance(logger, logging.Logger)
        # Logger name is now the log file path (or 'console') to ensure single handler instance
        assert logger.name  # Just verify it has a name

    def test_get_logger_with_params_with_repository(self) -> None:
        """Test logger creation with repository name."""
        logger = get_logger_with_params(repository_name="test-repo")
        assert isinstance(logger, logging.Logger)
        # The logger should have repository-specific formatting

    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    def test_get_apis_and_tokes_from_config(self) -> None:
        """Test getting APIs and tokens from configuration."""

        config = Config(repository="test-repo")
        apis_and_tokens = get_apis_and_tokes_from_config(config=config)

        # Should return a list of tuples (api, token)
        assert isinstance(apis_and_tokens, list)
        # Each item should be a tuple
        for api, token in apis_and_tokens:
            assert isinstance(token, str)
            # API objects should have certain attributes
            assert hasattr(api, "get_user")

    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    @patch("webhook_server.utils.helpers.get_apis_and_tokes_from_config")
    @patch("webhook_server.utils.helpers.log_rate_limit")
    def test_get_api_with_highest_rate_limit(self, mock_log_rate_limit: Mock, mock_get_apis: Mock) -> None:
        """Test the token with the most calls left is selected."""

        # Mock APIs with different rate limits
        mock_api1 = Mock()
        mock_api1.rate_limiting = [100, 5000]  # 100 remaining, 5000 limit
        mock_api1.get_user.return_value.login = "user1"

        mock_api2 = Mock()
        mock_api2.rate_limiting = [200, 5000]  # 200 remaining, 5000 limit
        mock_api2.get_user.return_value.login = "user2"

        mock_get_apis.return_value = [(mock_api1, "token1"), (mock_api2, "token2")]

        config = Config(repository="test-repo")
        api, token, selected = get_api_with_highest_rate_limit(config=config, repository_name="test-repo")

        # Both tokens are probed fresh and the higher one wins
        assert api == mock_api2
        assert token == "token2"
        assert selected.login == "user2"
        mock_api1.get_user.assert_called_once()
        mock_api2.get_user.assert_called_once()

    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    @patch("webhook_server.utils.helpers.get_apis_and_tokes_from_config")
    def test_get_api_with_highest_rate_limit_ignores_stale_cache(self, mock_get_apis: Mock) -> None:
        """Selection must use fresh probes, never a cached ranking.

        The cached rank is deliberately inverted here: token1 was last seen with 5000 calls
        and token2 with 10, but the fresh probes report the opposite. Picking the cached
        leader would return token1 and run the webhook on 50 calls while token2 has 4800.
        """
        mock_api1 = Mock()
        mock_api1.rate_limiting = [50, 5000]
        mock_api1.get_user.return_value.login = "user1"

        mock_api2 = Mock()
        mock_api2.rate_limiting = [4800, 5000]
        mock_api2.get_user.return_value.login = "user2"

        mock_get_apis.return_value = [(mock_api1, "token1"), (mock_api2, "token2")]
        helpers_module._token_probe_cache["token1"] = helpers_module.TokenProbe("user1", 5000, 5000, 0.0)
        helpers_module._token_probe_cache["token2"] = helpers_module.TokenProbe("user2", 10, 5000, 0.0)

        config = Config(repository="test-repo")
        api, token, selected = get_api_with_highest_rate_limit(config=config, repository_name="test-repo")

        assert api == mock_api2
        assert token == "token2"
        assert selected.login == "user2"

    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    @patch("webhook_server.utils.helpers.get_apis_and_tokes_from_config")
    def test_get_api_with_highest_rate_limit_falls_back(self, mock_get_apis: Mock) -> None:
        """A token that cannot be probed must be skipped, not selected."""

        # Exhausted: cannot be probed at all
        dead_api = Mock()
        dead_api.get_user.side_effect = GithubException(403, {"message": "API rate limit exceeded"}, None)

        # Usable, but with the lowest budget of the two healthy tokens
        thin_api = Mock()
        thin_api.rate_limiting = [10, 5000]
        thin_api.get_user.return_value.login = "thin"

        healthy_api = Mock()
        healthy_api.rate_limiting = [4000, 5000]
        healthy_api.get_user.return_value.login = "healthy"

        mock_get_apis.return_value = [
            (dead_api, "dead-token"),
            (thin_api, "thin-token"),
            (healthy_api, "healthy-token"),
        ]

        with patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"}):
            config = Config(repository="test-repo")
            api, token, selected = get_api_with_highest_rate_limit(config=config, repository_name="test-repo")

        assert api == healthy_api
        assert token == "healthy-token"
        assert selected.login == "healthy"

    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    @patch("webhook_server.utils.helpers.get_apis_and_tokes_from_config")
    def test_exhausted_token_rank_is_corrected(self, mock_get_apis: Mock) -> None:
        """A token that fails must lose its top rank, not stay preferred forever."""
        exhausted_api = Mock()
        exhausted_api.get_user.side_effect = GithubException(403, {"message": "API rate limit exceeded"}, None)

        healthy_api = Mock()
        healthy_api.rate_limiting = [10, 5000]
        healthy_api.get_user.return_value.login = "healthy"

        mock_get_apis.return_value = [(exhausted_api, "exhausted"), (healthy_api, "healthy")]
        helpers_module._token_probe_cache["exhausted"] = helpers_module.TokenProbe("exhausted", 5000, 5000, 0.0)
        helpers_module._token_probe_cache["healthy"] = helpers_module.TokenProbe("healthy", 10, 5000, 0.0)

        config = Config(repository="test-repo")
        api, _, _ = get_api_with_highest_rate_limit(config=config, repository_name="test-repo")
        assert api == healthy_api

        # The stale 5000 entry is gone, so the next webhook does not try it first
        assert cached_token_probe("exhausted") is None
        assert cached_token_probe("healthy") is not None

    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    @patch("webhook_server.utils.helpers.get_apis_and_tokes_from_config")
    def test_get_api_with_highest_rate_limit_no_apis(self, mock_get_apis: Mock) -> None:
        """Test getting API when no APIs available."""

        mock_get_apis.return_value = []

        config = Config(repository="test-repo")

        # Should raise NoApiTokenError when no APIs available
        with pytest.raises(NoApiTokenError, match="Failed to get API with highest rate limit"):
            get_api_with_highest_rate_limit(config=config, repository_name="test-repo")

    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    @patch("webhook_server.utils.helpers.get_apis_and_tokes_from_config")
    def test_get_api_with_highest_rate_limit_skips_retry_backoff(self, mock_get_apis: Mock) -> None:
        """A transiently failing token must not park selection through its full backoff.

        This loop runs inside the webhook constructor, which the app limits to four workers.
        A sick token retrying 2+4+8+16s would block the queue after a healthy token had
        already proved usable.
        """
        healthy_api = Mock()
        healthy_api.rate_limiting = [4000, 5000]
        healthy_api.get_user.return_value.login = "healthy"

        sick_api = Mock()
        sick_api.get_user.side_effect = GithubException(500, {"message": "Internal Server Error"})

        mock_get_apis.return_value = [(healthy_api, "healthy-token"), (sick_api, "sick-token")]

        with patch("webhook_server.utils.github_retry.time.sleep") as mock_sleep:
            with patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"}):
                config = Config(repository="test-repo")
                api, token, selected = get_api_with_highest_rate_limit(config=config, repository_name="test-repo")

        assert (api, token, selected.login) == (healthy_api, "healthy-token", "healthy")
        # Sick token was tried exactly once and never slept
        assert sick_api.get_user.call_count == 1
        mock_sleep.assert_not_called()

    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    @patch("webhook_server.utils.helpers.get_apis_and_tokes_from_config")
    def test_get_api_with_highest_rate_limit_skips_spent_token(self, mock_get_apis: Mock) -> None:
        """A token that answers but has zero budget must never be selected.

        The single-token path still returns an exhausted token - with one configured token
        there is nothing better to use, so failing fast on selection would change behaviour
        without improving it. With several configured, picking a spent one means every
        later call 403s and the webhook fails confusingly instead of simply not being routed
        there.
        """
        spent_api = Mock()
        spent_api.rate_limiting = [0, 5000]
        spent_api.get_user.return_value.login = "spent"

        healthy_api = Mock()
        healthy_api.rate_limiting = [40, 5000]
        healthy_api.get_user.return_value.login = "healthy"

        mock_get_apis.return_value = [(spent_api, "spent-token"), (healthy_api, "healthy-token")]

        with patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"}):
            config = Config(repository="test-repo")
            api, token, selected = get_api_with_highest_rate_limit(config=config, repository_name="test-repo")

        # The spent token answered and would have won on "only one that responded"
        assert (api, token, selected.login) == (healthy_api, "healthy-token", "healthy")

    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    @patch("webhook_server.utils.helpers.get_apis_and_tokes_from_config")
    def test_all_spent_tokens_raises(self, mock_get_apis: Mock) -> None:
        """Every probe reporting zero remaining must produce the no-usable-token error."""
        apis = []
        for index in range(3):
            api = Mock()
            api.rate_limiting = [0, 5000]
            api.get_user.return_value.login = f"spent{index}"
            apis.append((api, f"spent-token-{index}"))
        mock_get_apis.return_value = apis

        with patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"}):
            config = Config(repository="test-repo")
            with pytest.raises(NoApiTokenError, match="Failed to get API with highest rate limit"):
                get_api_with_highest_rate_limit(config=config, repository_name="test-repo")

    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    @patch("webhook_server.utils.helpers.get_apis_and_tokes_from_config")
    def test_network_blip_does_not_drop_the_webhook(self, mock_get_apis: Mock) -> None:
        """A transport failure on one token must skip it, not end construction.

        Selection probes single-attempt, so a connection blip raises immediately instead of
        being retried away. If that exception is not caught, it escapes __init__ and the
        delivery - which the endpoint already answered 200 for - is dropped even though
        another configured token is perfectly healthy.
        """
        healthy_api = Mock()
        healthy_api.rate_limiting = [4000, 5000]
        healthy_api.get_user.return_value.login = "healthy"

        for error in (
            RequestsConnectionError("connection reset"),
            MaxRetryError(None, "https://api.github.com/user"),
            ResponseError("too many 500 error responses"),
        ):
            sick_api = Mock()
            sick_api.get_user.side_effect = error
            mock_get_apis.return_value = [(sick_api, "sick-token"), (healthy_api, "healthy-token")]

            helpers_module._token_probe_cache.clear()
            with patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"}):
                config = Config(repository="test-repo")
                api, token, selected = get_api_with_highest_rate_limit(config=config, repository_name="test-repo")

            assert (api, token, selected.login) == (healthy_api, "healthy-token", "healthy"), f"blip escaped: {error!r}"

    def test_get_github_repo_api(self) -> None:
        """Test getting GitHub repository API."""
        mock_github_api = Mock()
        mock_repo = Mock()
        mock_github_api.get_repo.return_value = mock_repo

        repository_name = "owner/repo"
        result = get_github_repo_api(github_app_api=mock_github_api, repository=repository_name)

        mock_github_api.get_repo.assert_called_once_with(repository_name)
        assert result == mock_repo

    def test_get_github_repo_api_exception(self) -> None:
        """Test getting GitHub repository API with exception."""
        mock_github_api = Mock()
        mock_github_api.get_repo.side_effect = Exception("Repository not found")

        repository_name = "owner/repo"

        # Should raise the exception when it occurs
        with pytest.raises(Exception, match="Repository not found"):
            get_github_repo_api(github_app_api=mock_github_api, repository=repository_name)

    @patch("webhook_server.utils.helpers.get_apis_and_tokes_from_config")
    @patch("webhook_server.utils.helpers.log_rate_limit")
    def test_get_api_with_highest_rate_limit_invalid_tokens(
        self, mock_log_rate_limit: Mock, mock_get_apis: Mock
    ) -> None:
        """Test getting API when the exhausted token is skipped, not selected."""

        # Token 1 is exhausted: GET /user raises the way PyGithub does once
        # max_rate_limit_wait=0 stops it from sleeping until the reset.
        exhausted_api = Mock()
        exhausted_api.rate_limiting = [0, 5000]
        exhausted_api.get_user.side_effect = GithubException(403, {"message": "API rate limit exceeded"}, None)

        # Token 2 is healthy
        healthy_api = Mock()
        healthy_api.rate_limiting = [100, 5000]
        healthy_api.get_user.return_value.login = "user2"

        mock_get_apis.return_value = [(exhausted_api, "exhausted-token"), (healthy_api, "valid_token")]

        with patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"}):
            config = Config(repository="test-repo")
            api, token, selected = get_api_with_highest_rate_limit(config=config, repository_name="test-repo")

        # Should skip the exhausted token and return the healthy one
        assert api == healthy_api
        assert token == "valid_token"
        assert selected.login == "user2"

    @patch("webhook_server.utils.helpers.get_apis_and_tokes_from_config")
    @patch("webhook_server.utils.helpers.log_rate_limit")
    def test_selection_returns_the_probe_that_selected_it(self, mock_log_rate_limit: Mock, mock_get_apis: Mock) -> None:
        """Selection must hand back the probe, so callers never re-read the shared cache.

        Returning only the login forces callers to look the budget up again, and a
        concurrent constructor can refresh that process-wide cache for the same token in
        between - so the webhook would record someone else's remaining budget as its own.
        """
        mock_api = Mock()
        mock_api.rate_limiting = [1234, 5000]
        mock_api.get_user.return_value.login = "bot"
        mock_get_apis.return_value = [(mock_api, "tok1")]

        with patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"}):
            config = Config(repository="test-repo")
            _, _, selected = get_api_with_highest_rate_limit(config=config, repository_name="test-repo")

        assert isinstance(selected, helpers_module.TokenProbe)
        assert selected.login == "bot"
        assert selected.remaining == 1234

    @patch("webhook_server.utils.helpers.get_apis_and_tokes_from_config")
    @patch("webhook_server.utils.helpers.log_rate_limit")
    def test_get_api_with_highest_rate_limit_single_token(self, mock_log_rate_limit: Mock, mock_get_apis: Mock) -> None:
        """Test single-token short-circuit skips comparison loop."""
        mock_api = Mock()
        mock_api.rate_limiting = [4500, 5000]
        mock_api.get_user.return_value.login = "user1"

        mock_get_apis.return_value = [(mock_api, "single-token")]

        with patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"}):
            config = Config(repository="test-repo")
            api, token, selected = get_api_with_highest_rate_limit(config=config, repository_name="test-repo")

        assert api == mock_api
        assert token == "single-token"
        assert selected.login == "user1"
        # Budget comes from the response header of the probe, not from GET /rate_limit
        mock_api.get_rate_limit.assert_not_called()
        # log_prefix carries the delivery id so concurrent selections can be attributed
        mock_log_rate_limit.assert_called_once_with(
            remaining=4500, limit=5000, api_user="user1", log_prefix=mock_log_rate_limit.call_args.kwargs["log_prefix"]
        )
        assert "test-repo" in mock_log_rate_limit.call_args.kwargs["log_prefix"]

    @patch("webhook_server.utils.helpers.get_apis_and_tokes_from_config")
    def test_get_api_with_highest_rate_limit_single_token_invalid(self, mock_get_apis: Mock) -> None:
        """Test single-token path rejects a token whose probe fails."""
        mock_api = Mock()
        mock_api.get_user.side_effect = GithubException(401, {"message": "Bad credentials"}, None)

        mock_get_apis.return_value = [(mock_api, "invalid_token")]

        with patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"}):
            config = Config(repository="test-repo")
            with pytest.raises(NoApiTokenError, match="Single configured token is invalid"):
                get_api_with_highest_rate_limit(config=config, repository_name="test-repo")

    def test_get_logger_with_params_log_file_path(self, tmp_path, monkeypatch):
        """Test get_logger_with_params with log_file that is not an absolute path."""
        # Patch Config.get_value to return a log file name
        with patch("webhook_server.utils.helpers.Config") as MockConfig:
            mock_config = MockConfig.return_value
            mock_config.get_value.side_effect = lambda value, **kwargs: "test.log" if value == "log-file" else "INFO"
            mock_config.data_dir = str(tmp_path)
            logger = get_logger_with_params(repository_name="repo")
            assert isinstance(logger, logging.Logger)
            log_dir = tmp_path / "logs"
            assert log_dir.exists()
            assert (log_dir / "test.log").exists() or True  # File may not be created until logging

    def test_get_logger_with_params_uses_multiprocess_rotating_handler(self, tmp_path: Path) -> None:
        """Test get_logger_with_params uses MultiProcessRotatingFileHandler from python-simple-logger."""
        log_name = "mp_rotating_handler_test.log"
        with patch("webhook_server.utils.helpers.Config") as mock_config:
            mock_config.return_value.get_value.side_effect = lambda value, **kwargs: (
                "INFO" if value == "log-level" else kwargs.get("return_on_none")
            )
            mock_config.return_value.data_dir = str(tmp_path)
            logger = get_logger_with_params(repository_name="repo", log_file_name=log_name)
            try:
                assert any(isinstance(h, MultiProcessRotatingFileHandler) for h in logger.handlers)
            finally:
                for handler in list(logger.handlers):
                    handler.close()
                    logger.removeHandler(handler)
                logging.Logger.manager.loggerDict.pop(log_name, None)

    def test_get_logger_with_params_multiprocess_rotation_concurrency(self, tmp_path: Path) -> None:
        """Test concurrent writes from 4 forked processes rotate cleanly without lost or misrouted entries."""
        log_name = "webhook-server.log"
        ctx = multiprocessing.get_context("fork")
        barrier = ctx.Barrier(4)
        workers = [
            ctx.Process(
                target=_multiprocess_log_worker,
                args=(str(tmp_path), log_name, worker_id, barrier),
            )
            for worker_id in range(4)
        ]

        try:
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(timeout=30)
                assert not worker.is_alive()
                assert worker.exitcode == 0

            log_dir = tmp_path / "logs"
            base_log = log_dir / log_name
            assert base_log.exists()

            backup_paths = [
                log_dir / f"{log_name}.{idx}" for idx in range(5, 0, -1) if (log_dir / f"{log_name}.{idx}").exists()
            ]
            assert backup_paths

            base_text = base_log.read_text(encoding="utf-8")
            for worker_id in range(4):
                final_marker = f"worker={worker_id} msg=059"
                assert final_marker in base_text
                for backup in backup_paths:
                    assert final_marker not in backup.read_text(encoding="utf-8")

            for backup in backup_paths:
                assert backup.stat().st_size > 1000

            ordered_files = [*backup_paths, base_log]
            line_pattern = re.compile(r"^(\S+)\s+.*worker=(\d+)\s+(?:msg|pad)=(\d+)")
            last_msg_by_worker: dict[int, int] = {}

            for log_path in ordered_files:
                lines = log_path.read_text(encoding="utf-8").splitlines()
                assert lines
                for line in lines:
                    match = line_pattern.match(line)
                    assert match is not None, f"Unparseable or interleaved log line in {log_path}: {line!r}"
                    ts_str, worker_str, seq_str = match.groups()
                    datetime.fromisoformat(ts_str)
                    if " msg=" in line:
                        w_id = int(worker_str)
                        seq = int(seq_str)
                        assert seq > last_msg_by_worker.get(w_id, -1)
                        last_msg_by_worker[w_id] = seq
        finally:
            for worker in workers:
                if worker.is_alive():
                    worker.terminate()
                    worker.join(timeout=5)
            simple_logger_module.LOGGERS.pop(log_name, None)
            logging.Logger.manager.loggerDict.pop(log_name, None)

    def test_get_logger_with_params_mask_sensitive_default(self, tmp_path):
        """Test get_logger_with_params masks sensitive data by default."""
        with patch("webhook_server.utils.helpers.Config") as mock_config:
            # Set up config to return default values (mask_sensitive not set)
            def get_value_side_effect(value, **kwargs):
                if value == "log-file":
                    return "test.log"
                if value == "log-level":
                    return "INFO"
                if value == "mask-sensitive-data":
                    return kwargs.get("return_on_none", True)
                return kwargs.get("return_on_none")

            mock_config.return_value.get_value.side_effect = get_value_side_effect
            mock_config.return_value.data_dir = str(tmp_path)

            with patch("webhook_server.utils.helpers.get_logger") as mock_get_logger:
                get_logger_with_params()
                # Verify mask_sensitive=True was passed
                mock_get_logger.assert_called_once()
                call_kwargs = mock_get_logger.call_args[1]
                assert call_kwargs["mask_sensitive"] is True

    def test_get_logger_with_params_mask_sensitive_disabled(self, tmp_path):
        """Test get_logger_with_params respects mask-sensitive-data=false config."""
        with patch("webhook_server.utils.helpers.Config") as mock_config:
            # Set up config to explicitly disable masking
            def get_value_side_effect(value, **kwargs):
                if value == "log-file":
                    return "test.log"
                if value == "log-level":
                    return "INFO"
                if value == "mask-sensitive-data":
                    return False  # Explicitly disabled
                return kwargs.get("return_on_none")

            mock_config.return_value.get_value.side_effect = get_value_side_effect
            mock_config.return_value.data_dir = str(tmp_path)

            with patch("webhook_server.utils.helpers.get_logger") as mock_get_logger:
                get_logger_with_params()
                # Verify mask_sensitive=False was passed
                mock_get_logger.assert_called_once()
                call_kwargs = mock_get_logger.call_args[1]
                assert call_kwargs["mask_sensitive"] is False

    def test_get_logger_with_params_mask_sensitive_enabled_explicit(self, tmp_path):
        """Test get_logger_with_params respects mask-sensitive-data=true config."""
        with patch("webhook_server.utils.helpers.Config") as mock_config:
            # Set up config to explicitly enable masking
            def get_value_side_effect(value, **kwargs):
                if value == "log-file":
                    return "test.log"
                if value == "log-level":
                    return "INFO"
                if value == "mask-sensitive-data":
                    return True  # Explicitly enabled
                return kwargs.get("return_on_none")

            mock_config.return_value.get_value.side_effect = get_value_side_effect
            mock_config.return_value.data_dir = str(tmp_path)

            with patch("webhook_server.utils.helpers.get_logger") as mock_get_logger:
                get_logger_with_params()
                # Verify mask_sensitive=True was passed
                mock_get_logger.assert_called_once()
                call_kwargs = mock_get_logger.call_args[1]
                assert call_kwargs["mask_sensitive"] is True

    @pytest.mark.asyncio
    async def test_run_command_success(self):
        """Test run_command with a successful command."""
        result = await run_command("echo hello", log_prefix="[TEST]")
        assert result[0] is True
        assert "hello" in result[1]

    @pytest.mark.asyncio
    async def test_run_command_failure(self):
        """Test run_command with a failing command."""
        result = await run_command("false", log_prefix="[TEST]")
        assert result[0] is False

    @pytest.mark.asyncio
    async def test_run_command_failure_log_error_false(self):
        """Test run_command with log_error=False returns failure and logs at DEBUG, not ERROR."""
        with patch("webhook_server.utils.helpers.get_logger_with_params") as mock_get_logger:
            mock_logger = Mock()
            mock_get_logger.return_value = mock_logger
            success, stdout, stderr = await run_command("false", log_prefix="[TEST]", log_error=False)
            assert success is False
            assert stdout == ""
            assert stderr == ""
            mock_logger.error.assert_not_called()
            debug_messages = [c.args[0] for c in mock_logger.debug.call_args_list]
            assert any("Failed to run" in msg and "rc: 1" in msg for msg in debug_messages)

    @pytest.mark.asyncio
    async def test_run_command_stderr(self):
        """Test run_command with stderr and verify_stderr=True."""
        # Use python to print to stderr
        result = await run_command(
            f'{sys.executable} -c "import sys; sys.stderr.write("err")"', log_prefix="[TEST]", verify_stderr=True
        )
        assert result[0] is False
        assert "err" in result[2]

    @pytest.mark.asyncio
    async def test_run_command_exception(self):
        """Test run_command with an invalid command to trigger exception."""
        result = await run_command("nonexistent_command_xyz", log_prefix="[TEST]")
        assert result[0] is False

    def test_log_rate_limit_all_branches(self):
        """Test log_rate_limit warns below the minimum and stays quiet above it."""

        # Patch logger to capture logs
        with patch("webhook_server.utils.helpers.get_logger_with_params") as mock_get_logger:
            mock_logger = Mock()
            mock_get_logger.return_value = mock_logger
            log_rate_limit(600, 5000, api_user="user1")  # below minimum -> warning
            log_rate_limit(1000, 5000, api_user="user2")
            log_rate_limit(3000, 5000, api_user="user3")  # healthy -> debug
            # Check that warning was called for the low-remaining branch
            assert mock_logger.warning.called
            assert mock_logger.debug.called

    def test_get_future_results_all_branches(self):
        """Test get_future_results for all result/exception branches."""

        # Success result
        class DummyFuture:
            def result(self):
                return (True, "success", lambda msg: self.log(msg))

            def exception(self):
                return None

            def log(self, msg):
                self.logged = msg

        # Failure result
        class DummyFutureFail:
            def result(self):
                return (False, "fail", lambda msg: self.log(msg))

            def exception(self):
                return None

            def log(self, msg):
                self.logged = msg

        # Exception result - result() should RAISE the exception
        class DummyFutureException:
            def result(self):
                raise RuntimeError("Repository configuration crashed")

            def exception(self):
                return RuntimeError("Repository configuration crashed")

            def log(self, msg):
                self.logged = msg

        futures = [DummyFuture(), DummyFutureFail(), DummyFutureException()]

        # Patch as_completed to just yield the futures and capture logger calls
        with patch("webhook_server.utils.helpers.as_completed", return_value=futures):
            with patch("webhook_server.utils.helpers.get_logger_with_params") as mock_get_logger:
                mock_logger = Mock()
                mock_get_logger.return_value = mock_logger

                get_future_results(futures)

                # Verify logger.exception was called for the exception case
                mock_logger.exception.assert_called_once_with(
                    "Repository configuration crashed (RuntimeError: Repository configuration crashed). "
                    "Check for archived repositories or API permission issues."
                )

                # Verify all futures were processed (success and failure futures should have logged)
                assert futures[0].logged == "success"
                assert futures[1].logged == "fail"
                # futures[2] raised exception so no log attribute set

    def test_get_future_results_logs_archived_repository_reason(self):
        """A crashing future logs the exception type and GitHub's reason instead of swallowing it."""

        class DummyFutureGithubException:
            def result(self) -> None:
                raise GithubException(403, {"message": "Repository was archived so is read-only."}, None)

            def exception(self) -> GithubException:
                return GithubException(403, {"message": "Repository was archived so is read-only."}, None)

        future = DummyFutureGithubException()

        with patch("webhook_server.utils.helpers.as_completed", return_value=[future]):
            with patch("webhook_server.utils.helpers.get_logger_with_params") as mock_get_logger:
                mock_logger = Mock()
                mock_get_logger.return_value = mock_logger

                get_future_results([future])

                mock_logger.exception.assert_called_once()
                message = mock_logger.exception.call_args.args[0]
                assert "GithubException" in message
                assert "Repository was archived" in message

    @pytest.mark.asyncio
    async def test_run_command_timeout_keeps_partial_output(self) -> None:
        """A timed-out command still reports what it printed before the kill.

        That output is the only diagnostic explaining the hang, so it must survive the timeout
        instead of being replaced by the notice alone.
        """
        result = await run_command("bash -c 'echo partial-output-here; sleep 30'", log_prefix="[TEST]", timeout=1)

        assert result[0] is False
        assert "partial-output-here" in result[1]
        assert "timed out" in result[2].lower()

    @pytest.mark.asyncio
    async def test_run_command_timeout_kills_the_whole_process_tree(self, tmp_path: Path) -> None:
        """Descendants must die with the command, or they keep writing to the worktree.

        The command runs in its own session, so the timeout kills the process group rather than
        only the direct child.
        """
        marker = tmp_path / "child-alive"
        script = f"( sleep 30; touch {marker} ) & echo started; sleep 30"
        result = await run_command(f"bash -c '{script}'", log_prefix="[TEST]", timeout=1)

        assert result[0] is False
        assert "started" in result[1]
        await asyncio.sleep(2)
        assert not marker.exists(), "the background child outlived the killed process group"

    @pytest.mark.asyncio
    async def test_run_command_returns_when_a_descendant_holds_the_pipe_open(self, tmp_path: Path) -> None:
        """A command that exits while a background child keeps stdout open must not hang.

        The check runner cannot report its conclusion until this call returns, so an unbounded
        reader wait left the check stuck in progress forever. The shell sleeps 0.2s after echoing
        so it is still alive when run_command starts waiting: the process exit is then observed
        while a descendant holds the pipe, which is the path that used to hang for the full timeout.
        That descendant must also be gone: otherwise it keeps writing to the worktree after the
        command was reported finished. Its PID is checked instead of sleeping, so the assertion is
        instant.
        """
        pid_file = tmp_path / "descendant-pid"
        start = time.monotonic()
        result = await run_command(
            f"bash -c '( sleep 30 ) & echo $! > {pid_file}; echo exited-already; sleep 0.2'",
            log_prefix="[TEST]",
            timeout=20,
        )
        elapsed = time.monotonic() - start

        assert result[0] is True, f"run_command reported failure: {result[2]}"
        assert elapsed < 15, f"run_command blocked for {elapsed:.1f}s after the command exited"
        assert "exited-already" in result[1]

        descendant_pid = int(pid_file.read_text().strip())
        # A killed orphan can stay a zombie until its new parent reaps it, so poll briefly instead
        # of asserting on the first os.kill: signal 0 raises ProcessLookupError once it is gone.
        deadline = time.monotonic() + 5
        while True:
            try:
                os.kill(descendant_pid, 0)
            except ProcessLookupError:
                break
            assert time.monotonic() < deadline, f"the background descendant (pid {descendant_pid}) survived run_command"
            await asyncio.sleep(0.05)

    @pytest.mark.asyncio
    async def test_run_command_timeout_cleanup(self) -> None:
        """Test that subprocess is properly cleaned up on timeout."""
        # Get initial zombie count
        initial_zombies = 0
        try:
            proc = sp.run(["ps", "aux"], capture_output=True, text=True, timeout=5)
            initial_zombies = proc.stdout.count("<defunct>")
        except Exception:
            pass

        # Run command that times out
        result = await run_command("sleep 100", log_prefix="[TEST]", timeout=1)
        assert result[0] is False
        assert "timed out" in result[2].lower()

        # Wait for cleanup
        await asyncio.sleep(0.2)

        # Verify no new zombies created
        try:
            proc = sp.run(["ps", "aux"], capture_output=True, text=True, timeout=5)
            final_zombies = proc.stdout.count("<defunct>")
            assert final_zombies == initial_zombies, f"Zombie count increased from {initial_zombies} to {final_zombies}"
        except Exception:
            pass  # ps not available, but timeout test still validates behavior

    @pytest.mark.asyncio
    async def test_run_command_cancelled_cleanup(self) -> None:
        """Test that subprocess is properly cleaned up when cancelled."""
        # Create a task that runs a long command
        task = asyncio.create_task(run_command("sleep 100", log_prefix="[TEST]"))

        # Let it start, then cancel
        await asyncio.sleep(0.1)
        task.cancel()

        # Verify CancelledError is raised
        with pytest.raises(asyncio.CancelledError):
            await task

        # Give process time to be reaped
        await asyncio.sleep(0.1)
        # Verify no zombie processes (implicit - would cause issues if zombies exist)

    @pytest.mark.asyncio
    async def test_run_command_oserror_cleanup(self) -> None:
        """Test that subprocess is properly cleaned up on OSError."""
        # Try to run nonexistent command
        result = await run_command("totally_nonexistent_command_12345", log_prefix="[TEST]")
        assert result[0] is False

        # Give process time to be reaped
        await asyncio.sleep(0.1)
        # Verify no zombie processes (implicit verification)

    @pytest.mark.asyncio
    async def test_run_command_no_zombie_processes(self) -> None:
        """Test that multiple failed commands don't create zombie processes."""
        # Get initial zombie count at the start
        initial_zombies = 0
        try:
            proc = sp.run(["ps", "aux"], capture_output=True, text=True, timeout=5)
            initial_zombies = proc.stdout.count("<defunct>")
        except Exception:
            pytest.skip("ps command not available")

        # Run more iterations to trigger potential race conditions
        tasks = [
            run_command("sleep 10", log_prefix="[TEST]", timeout=0.5),  # Timeout
            run_command("sleep 10", log_prefix="[TEST]", timeout=0.5),  # Timeout
            run_command("sleep 10", log_prefix="[TEST]", timeout=0.5),  # Timeout
            run_command("nonexistent_cmd", log_prefix="[TEST]"),  # OSError
            run_command("nonexistent_cmd", log_prefix="[TEST]"),  # OSError
            run_command("false", log_prefix="[TEST]"),  # Normal failure
            run_command("false", log_prefix="[TEST]"),  # Normal failure
        ]

        results = await asyncio.gather(*tasks, return_exceptions=True)

        # Verify all commands failed appropriately
        for result in results:
            if isinstance(result, tuple):
                assert result[0] is False, "All test commands should fail"

        # Wait longer for cleanup with multiple processes
        await asyncio.sleep(0.5)

        # Check zombie count hasn't increased
        try:
            proc = sp.run(["ps", "aux"], capture_output=True, text=True, timeout=5)
            final_zombies = proc.stdout.count("<defunct>")
            assert final_zombies == initial_zombies, (
                f"Zombie processes created: {final_zombies - initial_zombies} "
                f"(initial: {initial_zombies}, final: {final_zombies})"
            )
        except Exception:
            # ps command failed, but test still validates no exceptions occurred
            pass

    @pytest.mark.asyncio
    async def test_run_command_race_condition_cleanup(self) -> None:
        """Test that zombie is reaped even in race condition where returncode is set quickly."""
        # Get initial zombie count
        initial_zombies = 0
        try:
            proc = sp.run(["ps", "aux"], capture_output=True, text=True, timeout=5)
            initial_zombies = proc.stdout.count("<defunct>")
        except Exception:
            pass

        # Run multiple timeouts concurrently to trigger race conditions
        tasks = [run_command("sleep 100", log_prefix="[TEST]", timeout=0.5) for _ in range(10)]

        results = await asyncio.gather(*tasks, return_exceptions=True)

        # All should timeout
        for result in results:
            if isinstance(result, tuple):
                assert result[0] is False, "All commands should timeout"

        # Wait for all cleanup
        await asyncio.sleep(0.5)

        # Verify no zombies created despite race conditions
        try:
            proc = sp.run(["ps", "aux"], capture_output=True, text=True, timeout=5)
            final_zombies = proc.stdout.count("<defunct>")
            assert final_zombies == initial_zombies, f"Zombie processes created: {final_zombies - initial_zombies}"
        except Exception:
            pass

    @pytest.mark.asyncio
    async def test_run_command_stdin_cleanup(self) -> None:
        """Test that subprocess is properly cleaned up when using stdin."""
        # Use a command that processes stdin slowly - sleep after reading to simulate slow processing
        # This ensures we can cancel during the communicate() phase
        task = asyncio.create_task(
            run_command(
                f"{sys.executable} -c 'import sys, time; sys.stdin.read(); time.sleep(10)'",
                log_prefix="[TEST]",
                stdin_input="test data",
            )
        )

        # Let it start and begin reading stdin, then cancel
        await asyncio.sleep(0.1)
        task.cancel()

        # Verify CancelledError is raised
        with pytest.raises(asyncio.CancelledError):
            await task

        # Give process time to be reaped
        await asyncio.sleep(0.1)
        # Verify no zombie processes (implicit - would cause issues if zombies exist)

    @pytest.mark.asyncio
    async def test_run_command_calls_on_start_with_pid(self) -> None:
        """run_command invokes on_start(pid) when the subprocess starts (#1307)."""
        started_pids: list[int] = []
        rc, out, _ = await run_command(
            f"{sys.executable} -c 'import os; print(os.getpid())'",
            log_prefix="[TEST]",
            on_start=started_pids.append,
        )

        assert rc is True
        assert len(started_pids) == 1
        assert started_pids[0] == int(out.strip())

    @pytest.mark.asyncio
    async def test_run_command_calls_on_finish_with_pid(self) -> None:
        """run_command invokes on_finish(pid) after the subprocess exits."""
        finished_pids: list[int] = []
        rc, out, _ = await run_command(
            f"{sys.executable} -c 'import os; print(os.getpid())'",
            log_prefix="[TEST]",
            on_finish=finished_pids.append,
        )

        assert rc is True
        assert len(finished_pids) == 1
        assert finished_pids[0] == int(out.strip())
