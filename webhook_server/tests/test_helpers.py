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
        api.get_rate_limit.assert_not_called()

    def test_probe_token_never_reuses_cached_budget(self) -> None:
        """A cached budget may describe a window that earlier webhooks already spent."""
        api = Mock()
        api.get_user.return_value.login = "user1"
        api.rate_limiting = (4321, 5000)
        probe_token(api, "stale-budget-token", logger=Mock(), log_prefix="")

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
        assert slow_api.get_user.call_count == 1
        assert other_api.get_user.call_count == 0

    def test_probe_token_materialises_request_before_reading_rate_limit(self) -> None:
        """rate_limiting must be read AFTER .login, or it is PyGithub's default."""

        class _LazyAuthenticatedUser:
            def __init__(self, api: Mock) -> None:
                self._api = api

            @property
            def login(self) -> str:
                self._api.rate_limiting = (1234, 5000)
                return "real-user"

        api = Mock()
        api.rate_limiting = (5000, 5000)
        api.get_user.return_value = _LazyAuthenticatedUser(api)

        probe = probe_token(api, "lazy-token", logger=Mock(), log_prefix="")
        assert probe.remaining == 1234
        assert probe.login == "real-user"

    def test_probe_token_raises_on_rate_limit(self) -> None:
        """An exhausted token raises and is not cached."""
        api = Mock()
        api.get_user.side_effect = GithubException(403, {"message": "API rate limit exceeded"}, None)

        with pytest.raises(GithubException):
            probe_token(api, "exhausted-token", logger=Mock(), log_prefix="")

        assert "exhausted-token" not in helpers_module._token_probe_cache

    @pytest.mark.parametrize(
        ("user_obj", "expected_user_id"),
        [
            pytest.param(Mock(login="user1", id=987654), 987654, id="valid-int-id"),
            pytest.param(Mock(spec=["login"], login="user1"), 0, id="missing-id"),
            pytest.param(Mock(login="user1", id=True), 0, id="bool-true"),
            pytest.param(Mock(login="user1", id=False), 0, id="bool-false"),
            pytest.param(Mock(login="user1", id=Mock()), 0, id="mock-id"),
            pytest.param(Mock(login="user1", id="123"), 0, id="str-id"),
            pytest.param(Mock(login="user1", id=None), 0, id="none-id"),
        ],
    )
    def test_probe_token_user_id_extraction(self, user_obj: Mock, expected_user_id: int) -> None:
        """probe_token() extracts integer user.id and falls back to 0 for missing/non-int values."""
        api = Mock()
        api.get_user.return_value = user_obj
        api.rate_limiting = (4321, 5000)

        probe = probe_token(api, "user-id-token", logger=Mock(), log_prefix="")
        assert probe.user_id == expected_user_id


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

    def test_get_logger_with_params_basics_and_log_dir(self, tmp_path: Path) -> None:
        """Test logger creation defaults, repository param, and relative log file directory creation."""
        assert isinstance(get_logger_with_params(), logging.Logger)
        assert isinstance(get_logger_with_params(repository_name="test-repo"), logging.Logger)

        with patch("webhook_server.utils.helpers.Config") as mock_config:
            mock_config.return_value.get_value.side_effect = lambda value, **kwargs: (
                "test.log" if value == "log-file" else "INFO"
            )
            mock_config.return_value.data_dir = str(tmp_path)
            logger = get_logger_with_params(repository_name="repo")
            assert isinstance(logger, logging.Logger)
            assert (tmp_path / "logs").exists()

    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    def test_get_apis_and_tokes_from_config(self) -> None:
        """Test getting APIs and tokens from configuration."""
        config = Config(repository="test-repo")
        apis_and_tokens = get_apis_and_tokes_from_config(config=config)
        assert isinstance(apis_and_tokens, list)
        for api, token in apis_and_tokens:
            assert isinstance(token, str)
            assert hasattr(api, "get_user")

    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    @patch("webhook_server.utils.helpers.get_apis_and_tokes_from_config")
    @patch("webhook_server.utils.helpers.log_rate_limit")
    def test_get_api_with_highest_rate_limit(self, mock_log_rate_limit: Mock, mock_get_apis: Mock) -> None:
        """Test the token with the most calls left is selected."""
        mock_api1 = Mock(rate_limiting=[100, 5000])
        mock_api1.get_user.return_value.login = "user1"
        mock_api2 = Mock(rate_limiting=[200, 5000])
        mock_api2.get_user.return_value.login = "user2"
        mock_get_apis.return_value = [(mock_api1, "token1"), (mock_api2, "token2")]

        api, token, selected = get_api_with_highest_rate_limit(
            config=Config(repository="test-repo"), repository_name="test-repo"
        )
        assert (api, token, selected.login) == (mock_api2, "token2", "user2")
        mock_api1.get_user.assert_called_once()
        mock_api2.get_user.assert_called_once()

    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    @patch("webhook_server.utils.helpers.get_apis_and_tokes_from_config")
    def test_get_api_with_highest_rate_limit_ignores_stale_cache(self, mock_get_apis: Mock) -> None:
        """Selection must use fresh probes, never a cached ranking."""
        mock_api1 = Mock(rate_limiting=[50, 5000])
        mock_api1.get_user.return_value.login = "user1"
        mock_api2 = Mock(rate_limiting=[4800, 5000])
        mock_api2.get_user.return_value.login = "user2"
        mock_get_apis.return_value = [(mock_api1, "token1"), (mock_api2, "token2")]
        helpers_module._token_probe_cache["token1"] = helpers_module.TokenProbe("user1", 5000, 5000, 0.0)
        helpers_module._token_probe_cache["token2"] = helpers_module.TokenProbe("user2", 10, 5000, 0.0)

        api, token, selected = get_api_with_highest_rate_limit(
            config=Config(repository="test-repo"), repository_name="test-repo"
        )
        assert (api, token, selected.login) == (mock_api2, "token2", "user2")

    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    @patch("webhook_server.utils.helpers.get_apis_and_tokes_from_config")
    def test_get_api_with_highest_rate_limit_falls_back(self, mock_get_apis: Mock) -> None:
        """A token that cannot be probed must be skipped, not selected."""
        dead_api = Mock()
        dead_api.get_user.side_effect = GithubException(403, {"message": "API rate limit exceeded"}, None)
        thin_api = Mock(rate_limiting=[10, 5000])
        thin_api.get_user.return_value.login = "thin"
        healthy_api = Mock(rate_limiting=[4000, 5000])
        healthy_api.get_user.return_value.login = "healthy"
        mock_get_apis.return_value = [
            (dead_api, "dead-token"),
            (thin_api, "thin-token"),
            (healthy_api, "healthy-token"),
        ]

        api, token, selected = get_api_with_highest_rate_limit(
            config=Config(repository="test-repo"), repository_name="test-repo"
        )
        assert (api, token, selected.login) == (healthy_api, "healthy-token", "healthy")

    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    @patch("webhook_server.utils.helpers.get_apis_and_tokes_from_config")
    def test_exhausted_token_rank_is_corrected(self, mock_get_apis: Mock) -> None:
        """A token that fails must lose its top rank, not stay preferred forever."""
        exhausted_api = Mock()
        exhausted_api.get_user.side_effect = GithubException(403, {"message": "API rate limit exceeded"}, None)
        healthy_api = Mock(rate_limiting=[10, 5000])
        healthy_api.get_user.return_value.login = "healthy"

        mock_get_apis.return_value = [(exhausted_api, "exhausted"), (healthy_api, "healthy")]
        helpers_module._token_probe_cache["exhausted"] = helpers_module.TokenProbe("exhausted", 5000, 5000, 0.0)
        helpers_module._token_probe_cache["healthy"] = helpers_module.TokenProbe("healthy", 10, 5000, 0.0)

        api, _, _ = get_api_with_highest_rate_limit(config=Config(repository="test-repo"), repository_name="test-repo")
        assert api == healthy_api
        assert cached_token_probe("exhausted") is None
        assert cached_token_probe("healthy") is not None

    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    @patch("webhook_server.utils.helpers.get_apis_and_tokes_from_config")
    def test_get_api_with_highest_rate_limit_no_apis(self, mock_get_apis: Mock) -> None:
        """Raises NoApiTokenError when no APIs are configured."""
        mock_get_apis.return_value = []
        with pytest.raises(NoApiTokenError, match="Failed to get API with highest rate limit"):
            get_api_with_highest_rate_limit(config=Config(repository="test-repo"), repository_name="test-repo")

    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    @patch("webhook_server.utils.helpers.get_apis_and_tokes_from_config")
    def test_get_api_with_highest_rate_limit_skips_retry_backoff(self, mock_get_apis: Mock) -> None:
        """A transiently failing token must not park selection through retry backoff."""
        healthy_api = Mock(rate_limiting=[4000, 5000])
        healthy_api.get_user.return_value.login = "healthy"
        sick_api = Mock()
        sick_api.get_user.side_effect = GithubException(500, {"message": "Internal Server Error"})
        mock_get_apis.return_value = [(healthy_api, "healthy-token"), (sick_api, "sick-token")]

        with patch("webhook_server.utils.github_retry.time.sleep") as mock_sleep:
            api, token, selected = get_api_with_highest_rate_limit(
                config=Config(repository="test-repo"), repository_name="test-repo"
            )

        assert (api, token, selected.login) == (healthy_api, "healthy-token", "healthy")
        assert sick_api.get_user.call_count == 1
        mock_sleep.assert_not_called()

    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    @patch("webhook_server.utils.helpers.get_apis_and_tokes_from_config")
    def test_get_api_with_highest_rate_limit_skips_spent_token(self, mock_get_apis: Mock) -> None:
        """A token with zero remaining budget is skipped in favour of a healthy token."""
        spent_api = Mock(rate_limiting=[0, 5000])
        spent_api.get_user.return_value.login = "spent"
        healthy_api = Mock(rate_limiting=[40, 5000])
        healthy_api.get_user.return_value.login = "healthy"
        mock_get_apis.return_value = [(spent_api, "spent-token"), (healthy_api, "healthy-token")]

        api, token, selected = get_api_with_highest_rate_limit(
            config=Config(repository="test-repo"), repository_name="test-repo"
        )
        assert (api, token, selected.login) == (healthy_api, "healthy-token", "healthy")

    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    @patch("webhook_server.utils.helpers.get_apis_and_tokes_from_config")
    def test_all_spent_tokens_raises(self, mock_get_apis: Mock) -> None:
        """Every probe reporting zero remaining raises NoApiTokenError."""
        apis = []
        for index in range(3):
            api = Mock(rate_limiting=[0, 5000])
            api.get_user.return_value.login = f"spent{index}"
            apis.append((api, f"spent-token-{index}"))
        mock_get_apis.return_value = apis

        with pytest.raises(NoApiTokenError, match="Failed to get API with highest rate limit"):
            get_api_with_highest_rate_limit(config=Config(repository="test-repo"), repository_name="test-repo")

    @pytest.mark.parametrize(
        "error",
        [
            pytest.param(RequestsConnectionError("connection reset"), id="connection-error"),
            pytest.param(MaxRetryError(None, "https://api.github.com/user"), id="max-retry-error"),
            pytest.param(ResponseError("too many 500 error responses"), id="response-error"),
        ],
    )
    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    @patch("webhook_server.utils.helpers.get_apis_and_tokes_from_config")
    def test_network_blip_does_not_drop_the_webhook(self, mock_get_apis: Mock, error: Exception) -> None:
        """A transport failure on one token skips it rather than aborting selection."""
        healthy_api = Mock(rate_limiting=[4000, 5000])
        healthy_api.get_user.return_value.login = "healthy"
        sick_api = Mock()
        sick_api.get_user.side_effect = error
        mock_get_apis.return_value = [(sick_api, "sick-token"), (healthy_api, "healthy-token")]

        api, token, selected = get_api_with_highest_rate_limit(
            config=Config(repository="test-repo"), repository_name="test-repo"
        )
        assert (api, token, selected.login) == (healthy_api, "healthy-token", "healthy")

    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    @patch("webhook_server.utils.helpers.get_apis_and_tokes_from_config")
    @patch("webhook_server.utils.helpers.log_rate_limit")
    def test_get_api_with_highest_rate_limit_single_token(self, mock_log_rate_limit: Mock, mock_get_apis: Mock) -> None:
        """Single-token short-circuit returns the TokenProbe directly and logs rate limit."""
        mock_api = Mock(rate_limiting=[4500, 5000])
        mock_api.get_user.return_value.login = "user1"
        mock_get_apis.return_value = [(mock_api, "single-token")]

        api, token, selected = get_api_with_highest_rate_limit(
            config=Config(repository="test-repo"), repository_name="test-repo"
        )

        assert (api, token) == (mock_api, "single-token")
        assert isinstance(selected, helpers_module.TokenProbe)
        assert (selected.login, selected.remaining) == ("user1", 4500)
        mock_api.get_rate_limit.assert_not_called()
        mock_log_rate_limit.assert_called_once()
        assert "test-repo" in mock_log_rate_limit.call_args.kwargs["log_prefix"]

    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    @patch("webhook_server.utils.helpers.get_apis_and_tokes_from_config")
    def test_get_api_with_highest_rate_limit_single_token_invalid(self, mock_get_apis: Mock) -> None:
        """Single-token path rejects a token whose probe fails."""
        mock_api = Mock()
        mock_api.get_user.side_effect = GithubException(401, {"message": "Bad credentials"}, None)
        mock_get_apis.return_value = [(mock_api, "invalid_token")]

        with pytest.raises(NoApiTokenError, match="Single configured token is invalid"):
            get_api_with_highest_rate_limit(config=Config(repository="test-repo"), repository_name="test-repo")

    def test_get_github_repo_api_success_and_error(self) -> None:
        """Test get_github_repo_api returns repo on success and propagates exceptions."""
        mock_github_api = Mock()
        mock_repo = Mock()
        mock_github_api.get_repo.return_value = mock_repo
        assert get_github_repo_api(github_app_api=mock_github_api, repository="owner/repo") == mock_repo
        mock_github_api.get_repo.assert_called_once_with("owner/repo")

        mock_github_api.get_repo.side_effect = RuntimeError("Repository not found")
        with pytest.raises(RuntimeError, match="Repository not found"):
            get_github_repo_api(github_app_api=mock_github_api, repository="owner/repo")

    def test_get_logger_with_params_uses_multiprocess_rotating_handler(self, tmp_path: Path) -> None:
        """Test get_logger_with_params uses MultiProcessRotatingFileHandler."""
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
            ctx.Process(target=_multiprocess_log_worker, args=(str(tmp_path), log_name, worker_id, barrier))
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

            line_pattern = re.compile(r"^(\S+)\s+.*worker=(\d+)\s+(?:msg|pad)=(\d+)")
            last_msg_by_worker: dict[int, int] = {}
            for log_path in [*backup_paths, base_log]:
                lines = log_path.read_text(encoding="utf-8").splitlines()
                assert lines
                for line in lines:
                    match = line_pattern.match(line)
                    assert match is not None, f"Unparseable or interleaved log line in {log_path}: {line!r}"
                    ts_str, worker_str, seq_str = match.groups()
                    datetime.fromisoformat(ts_str)
                    if " msg=" in line:
                        w_id, seq = int(worker_str), int(seq_str)
                        assert seq > last_msg_by_worker.get(w_id, -1)
                        last_msg_by_worker[w_id] = seq
        finally:
            for worker in workers:
                if worker.is_alive():
                    worker.terminate()
                    worker.join(timeout=5)
            simple_logger_module.LOGGERS.pop(log_name, None)
            logging.Logger.manager.loggerDict.pop(log_name, None)

    @pytest.mark.parametrize(
        ("config_val", "expected_mask"),
        [
            pytest.param(None, True, id="default-enabled"),
            pytest.param(False, False, id="explicit-disabled"),
            pytest.param(True, True, id="explicit-enabled"),
        ],
    )
    def test_get_logger_with_params_mask_sensitive(
        self, tmp_path: Path, config_val: bool | None, expected_mask: bool
    ) -> None:
        """Test get_logger_with_params forwards mask-sensitive-data config to get_logger."""
        with patch("webhook_server.utils.helpers.Config") as mock_config:

            def get_value_side_effect(value: str, **kwargs: Any) -> Any:
                if value == "log-file":
                    return "test.log"
                if value == "log-level":
                    return "INFO"
                if value == "mask-sensitive-data":
                    return kwargs.get("return_on_none", True) if config_val is None else config_val
                return kwargs.get("return_on_none")

            mock_config.return_value.get_value.side_effect = get_value_side_effect
            mock_config.return_value.data_dir = str(tmp_path)

            with patch("webhook_server.utils.helpers.get_logger") as mock_get_logger:
                get_logger_with_params()
                mock_get_logger.assert_called_once()
                assert mock_get_logger.call_args.kwargs["mask_sensitive"] is expected_mask

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("command", "kwargs", "expected_ok", "expected_stdout", "expected_stderr"),
        [
            pytest.param("echo hello", {}, True, "hello", "", id="success"),
            pytest.param("false", {}, False, "", "", id="failure"),
            pytest.param(
                f"{sys.executable} -c \"import sys; sys.stderr.write('err')\"",
                {"verify_stderr": True},
                False,
                "",
                "err",
                id="verify-stderr",
            ),
            pytest.param("nonexistent_command_xyz", {}, False, "", "", id="nonexistent-cmd"),
        ],
    )
    async def test_run_command_basic_outcomes(
        self,
        command: str,
        kwargs: dict[str, Any],
        expected_ok: bool,
        expected_stdout: str,
        expected_stderr: str,
    ) -> None:
        """Test run_command across success, failure, verify_stderr, and missing executable."""
        ok, stdout, stderr = await run_command(command, log_prefix="[TEST]", **kwargs)
        assert ok is expected_ok
        if expected_stdout:
            assert expected_stdout in stdout
        if expected_stderr:
            assert expected_stderr in stderr

    @pytest.mark.asyncio
    async def test_run_command_failure_log_error_false(self) -> None:
        """Test run_command with log_error=False logs at DEBUG rather than ERROR."""
        with patch("webhook_server.utils.helpers.get_logger_with_params") as mock_get_logger:
            mock_logger = Mock()
            mock_get_logger.return_value = mock_logger
            success, stdout, stderr = await run_command("false", log_prefix="[TEST]", log_error=False)
            assert (success, stdout, stderr) == (False, "", "")
            mock_logger.error.assert_not_called()
            debug_messages = [c.args[0] for c in mock_logger.debug.call_args_list]
            assert any("Failed to run" in msg and "rc: 1" in msg for msg in debug_messages)

    def test_log_rate_limit_all_branches(self) -> None:
        """Test log_rate_limit warns below the minimum and logs debug above it."""
        with patch("webhook_server.utils.helpers.get_logger_with_params") as mock_get_logger:
            mock_logger = Mock()
            mock_get_logger.return_value = mock_logger
            log_rate_limit(600, 5000, api_user="user1")
            log_rate_limit(1000, 5000, api_user="user2")
            log_rate_limit(3000, 5000, api_user="user3")
            assert mock_logger.warning.called
            assert mock_logger.debug.called

    def test_get_future_results_all_branches(self) -> None:
        """Test get_future_results handles success, failure, generic exceptions, and archived GithubException."""

        class DummyFuture:
            def __init__(self, outcome: tuple[bool, str] | Exception) -> None:
                self._outcome = outcome
                self.logged: str | None = None

            def result(self) -> Any:
                if isinstance(self._outcome, Exception):
                    raise self._outcome
                ok, msg = self._outcome
                return (ok, msg, self._log)

            def exception(self) -> Exception | None:
                return self._outcome if isinstance(self._outcome, Exception) else None

            def _log(self, msg: str) -> None:
                self.logged = msg

        f_ok = DummyFuture((True, "success"))
        f_fail = DummyFuture((False, "fail"))
        f_err = DummyFuture(RuntimeError("Repository configuration crashed"))
        f_gh = DummyFuture(GithubException(403, {"message": "Repository was archived so is read-only."}, None))
        futures = [f_ok, f_fail, f_err, f_gh]

        with (
            patch("webhook_server.utils.helpers.as_completed", return_value=futures),
            patch("webhook_server.utils.helpers.get_logger_with_params") as mock_get_logger,
        ):
            mock_logger = Mock()
            mock_get_logger.return_value = mock_logger
            get_future_results(futures)

            assert f_ok.logged == "success"
            assert f_fail.logged == "fail"
            assert mock_logger.exception.call_count == 2
            exc_msgs = [call.args[0] for call in mock_logger.exception.call_args_list]
            assert any("RuntimeError: Repository configuration crashed" in m for m in exc_msgs)
            assert any("GithubException" in m and "Repository was archived" in m for m in exc_msgs)

    @pytest.mark.asyncio
    async def test_run_command_timeout_keeps_partial_output(self) -> None:
        """A timed-out command still reports what it printed before the kill."""
        result = await run_command("bash -c 'echo partial-output-here; sleep 30'", log_prefix="[TEST]", timeout=1)
        assert result[0] is False
        assert "partial-output-here" in result[1]
        assert "timed out" in result[2].lower()

    @pytest.mark.asyncio
    async def test_run_command_timeout_kills_the_whole_process_tree(self, tmp_path: Path) -> None:
        """Descendants must die with the command when the process group is killed on timeout."""
        marker = tmp_path / "child-alive"
        script = f"( sleep 30; touch {marker} ) & echo started; sleep 30"
        result = await run_command(f"bash -c '{script}'", log_prefix="[TEST]", timeout=1)

        assert result[0] is False
        assert "started" in result[1]
        await asyncio.sleep(2)
        assert not marker.exists(), "the background child outlived the killed process group"

    @pytest.mark.asyncio
    async def test_run_command_returns_when_a_descendant_holds_the_pipe_open(self, tmp_path: Path) -> None:
        """A command exiting while a background descendant keeps stdout open must return and kill the descendant."""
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
        deadline = time.monotonic() + 5
        while True:
            try:
                os.kill(descendant_pid, 0)
            except ProcessLookupError:
                break
            assert time.monotonic() < deadline, f"the background descendant (pid {descendant_pid}) survived run_command"
            await asyncio.sleep(0.05)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("command", "stdin_input"),
        [
            pytest.param("sleep 100", None, id="plain-sleep"),
            pytest.param(
                f"{sys.executable} -c 'import sys, time; sys.stdin.read(); time.sleep(10)'",
                "test data",
                id="with-stdin",
            ),
        ],
    )
    async def test_run_command_cancelled_cleanup(self, command: str, stdin_input: str | None) -> None:
        """Test that cancelling run_command (with or without stdin) raises CancelledError and cleans up."""
        task = asyncio.create_task(run_command(command, log_prefix="[TEST]", stdin_input=stdin_input))
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    @pytest.mark.asyncio
    async def test_run_command_no_zombie_processes(self) -> None:
        """Concurrent timeouts, OSErrors, and failures reap every child spawned by this process."""
        started_pids: list[int] = []
        tasks = [
            *(
                run_command("sleep 10", log_prefix="[TEST]", timeout=0.5, on_start=started_pids.append)
                for _ in range(5)
            ),
            run_command("nonexistent_cmd", log_prefix="[TEST]", on_start=started_pids.append),
            run_command("false", log_prefix="[TEST]", on_start=started_pids.append),
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for result in results:
            if isinstance(result, tuple):
                assert result[0] is False

        assert len(started_pids) >= 6

        # Every child started by run_command must be reaped (no longer exists in the process table).
        deadline = time.monotonic() + 5
        for pid in started_pids:
            while True:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                assert time.monotonic() < deadline, f"Child process {pid} survived or remained a zombie"
                await asyncio.sleep(0.05)

        # Also verify this worker process itself has zero defunct direct children.
        try:
            proc = sp.run(["ps", "-o", "pid=,ppid=,stat=", "-e"], capture_output=True, text=True, timeout=5)
        except Exception:
            return
        my_pid = str(os.getpid())
        own_zombies = [
            line.strip()
            for line in proc.stdout.splitlines()
            if len(parts := line.split()) >= 3 and parts[1] == my_pid and "Z" in parts[2]
        ]
        assert own_zombies == [], f"Defunct children of current worker {my_pid}: {own_zombies}"

    @pytest.mark.asyncio
    async def test_run_command_calls_on_start_and_on_finish_with_pid(self) -> None:
        """run_command invokes on_start(pid) and on_finish(pid) with the child PID (#1307)."""
        started_pids: list[int] = []
        finished_pids: list[int] = []
        rc, out, _ = await run_command(
            f"{sys.executable} -c 'import os; print(os.getpid())'",
            log_prefix="[TEST]",
            on_start=started_pids.append,
            on_finish=finished_pids.append,
        )

        expected_pid = int(out.strip())
        assert rc is True
        assert started_pids == [expected_pid]
        assert finished_pids == [expected_pid]
