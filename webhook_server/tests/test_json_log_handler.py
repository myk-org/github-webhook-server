"""Tests for webhook_server/utils/json_log_handler.py and log file routing."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from webhook_server.libs.config import Config
from webhook_server.utils.context import clear_context, create_context
from webhook_server.utils.helpers import get_log_file_path, get_logger_with_params
from webhook_server.utils.json_log_handler import JsonLogHandler


@pytest.fixture(autouse=True)
def cleanup_context() -> Iterator[None]:
    """Clean up context after each test."""
    yield
    clear_context()


@pytest.fixture
def log_dir(tmp_path: Path) -> Path:
    """Return a temporary log directory path."""
    return tmp_path / "logs"


@pytest.fixture
def handler(log_dir: Path) -> JsonLogHandler:
    """Create a JsonLogHandler pointing at a temporary directory."""
    return JsonLogHandler(log_dir=str(log_dir))


@pytest.fixture
def logger_with_handler(handler: JsonLogHandler) -> logging.Logger:
    """Create a stdlib logger wired to the JsonLogHandler."""
    logger = logging.getLogger("test_json_log_handler")
    logger.setLevel(logging.DEBUG)
    logger.handlers.clear()
    logger.addHandler(handler)
    return logger


def _read_log_lines(log_dir: Path) -> list[dict[str, Any]]:
    """Read all JSONL lines from the current-date log file in *log_dir*."""
    date_str = datetime.now(UTC).strftime("%Y-%m-%d")
    log_file = log_dir / f"webhooks_{date_str}.json"
    assert log_file.exists(), f"Expected log file {log_file} to exist"
    lines = log_file.read_text(encoding="utf-8").strip().splitlines()
    return [json.loads(line) for line in lines]


class TestJsonLogHandler:
    """Tests for JsonLogHandler initialization, emission, enrichment, and resilience."""

    def test_init_creates_or_reuses_log_dir(self, tmp_path: Path) -> None:
        """Handler __init__ creates missing directories and reuses existing ones."""
        new_dir = tmp_path / "nonexistent" / "logs"
        assert not new_dir.exists()
        created = JsonLogHandler(log_dir=str(new_dir))
        assert new_dir.is_dir()
        assert created.log_dir == new_dir

        reused = JsonLogHandler(log_dir=str(new_dir))
        assert reused.log_dir == new_dir

    def test_emit_format_date_file_and_append(self, logger_with_handler: logging.Logger, log_dir: Path) -> None:
        """Emits write valid JSONL with mandatory fields to webhooks_YYYY-MM-DD.json and append."""
        logger_with_handler.warning("first event")
        logger_with_handler.info("second event")

        entries = _read_log_lines(log_dir)
        assert len(entries) == 2

        first = entries[0]
        assert first["type"] == "log_entry"
        datetime.fromisoformat(first["timestamp"])
        assert first["level"] == "WARNING"
        assert first["logger_name"] == "test_json_log_handler"
        assert first["message"] == "first event"
        assert "exc_info" not in first
        assert entries[1]["message"] == "second event"

    @pytest.mark.parametrize(
        ("method", "expected_level"),
        [
            ("debug", "DEBUG"),
            ("info", "INFO"),
            ("warning", "WARNING"),
            ("error", "ERROR"),
        ],
    )
    def test_level_is_recorded(
        self,
        logger_with_handler: logging.Logger,
        log_dir: Path,
        method: str,
        expected_level: str,
    ) -> None:
        """Log level is correctly captured in the entry."""
        getattr(logger_with_handler, method)("test message")
        assert _read_log_lines(log_dir)[0]["level"] == expected_level

    @pytest.mark.parametrize(
        ("raw_message", "expected_message"),
        [
            ("\x1b[31mRed text\x1b[0m and \x1b[1;32mbold green\x1b[0m", "Red text and bold green"),
            ("plain message", "plain message"),
        ],
    )
    def test_ansi_stripping(
        self,
        logger_with_handler: logging.Logger,
        log_dir: Path,
        raw_message: str,
        expected_message: str,
    ) -> None:
        """ANSI escape codes are stripped while plain messages pass through unchanged."""
        logger_with_handler.info(raw_message)
        entry = _read_log_lines(log_dir)[0]
        assert "\x1b" not in entry["message"]
        assert entry["message"] == expected_message

    def test_context_enrichment_present_and_absent(self, logger_with_handler: logging.Logger, log_dir: Path) -> None:
        """Context fields appear only when a WebhookContext is active."""
        logger_with_handler.info("no context here")
        ctx = create_context(
            hook_id="delivery-abc",
            event_type="pull_request",
            repository="org/repo",
            repository_full_name="org/repo",
            action="opened",
            sender="user1",
            api_user="bot-user",
        )
        ctx.pr_number = 42
        logger_with_handler.info("processing webhook")

        without_ctx, with_ctx = _read_log_lines(log_dir)
        for field in ("hook_id", "event_type", "repository", "pr_number", "api_user"):
            assert field not in without_ctx

        assert with_ctx["hook_id"] == "delivery-abc"
        assert with_ctx["event_type"] == "pull_request"
        assert with_ctx["repository"] == "org/repo"
        assert with_ctx["pr_number"] == 42
        assert with_ctx["api_user"] == "bot-user"

    def test_emit_with_exception_includes_traceback(self, logger_with_handler: logging.Logger, log_dir: Path) -> None:
        """Exception info and traceback are included in JSON entry."""
        try:
            raise ValueError("test error")
        except ValueError:
            logger_with_handler.exception("Something failed")

        entry = _read_log_lines(log_dir)[0]
        assert entry["level"] == "ERROR"
        assert "Something failed" in entry["message"]
        assert "ValueError" in entry["exc_info"]
        assert "test error" in entry["exc_info"]
        assert "Traceback" in entry["exc_info"]

    @pytest.mark.parametrize("target", ["append", "open"])
    def test_emit_does_not_crash_on_io_failure(self, handler: JsonLogHandler, target: str) -> None:
        """Handler silently absorbs write and open OSErrors via handleError."""
        record = logging.LogRecord(
            name="test",
            level=logging.INFO,
            pathname="",
            lineno=0,
            msg="test message",
            args=(),
            exc_info=None,
        )
        if target == "append":
            with patch.object(handler, "_append_to_file", side_effect=OSError("Disk full")):
                handler.emit(record)
        else:
            with patch("builtins.open", side_effect=OSError("Permission denied")):
                handler.emit(record)

    @pytest.mark.parametrize("has_fcntl", [True, False])
    def test_file_locking_behavior(self, logger_with_handler: logging.Logger, log_dir: Path, has_fcntl: bool) -> None:
        """Uses fcntl.flock when HAS_FCNTL is True and still writes when False."""
        with (
            patch("webhook_server.utils.json_log_handler.HAS_FCNTL", new=has_fcntl),
            patch("fcntl.flock") as mock_flock,
        ):
            logger_with_handler.info("locking test")
            if has_fcntl:
                assert mock_flock.call_count >= 2
            else:
                mock_flock.assert_not_called()

        assert _read_log_lines(log_dir)[0]["message"] == "locking test"

    def test_unicode_preserved_in_message_and_context(self, logger_with_handler: logging.Logger, log_dir: Path) -> None:
        """Unicode characters in both message and WebhookContext fields are preserved."""
        create_context(
            hook_id="hook-unicode",
            event_type="pull_request",
            repository="org/日本語リポ",
            repository_full_name="org/日本語リポ",
            api_user="用户",
        )
        logger_with_handler.info("测试 emoji 🚀 and accents: éàü")

        entry = _read_log_lines(log_dir)[0]
        assert "测试 emoji 🚀 and accents: éàü" in entry["message"]
        assert entry["repository"] == "org/日本語リポ"
        assert entry["api_user"] == "用户"


class TestLogFileRoutingAndHandlerAttachment:
    """Tests for get_log_file_path and conditional JsonLogHandler attachment."""

    @pytest.mark.parametrize(
        ("log_file", "expected", "expect_makedirs"),
        [
            ("/absolute/path.log", "/absolute/path.log", False),
            ("server.log", "/tmp/data/logs/server.log", True),
            (None, None, False),
        ],
    )
    def test_get_log_file_path(self, log_file: str | None, expected: str | None, expect_makedirs: bool) -> None:
        """Resolves absolute, relative (creating logs dir), and None log file paths."""
        config = MagicMock(spec=Config)
        config.data_dir = "/tmp/data"
        with patch("os.path.isdir", return_value=False), patch("os.makedirs") as mock_makedirs:
            assert get_log_file_path(config, log_file) == expected
            if expect_makedirs:
                mock_makedirs.assert_called_once_with("/tmp/data/logs", exist_ok=True)
            else:
                mock_makedirs.assert_not_called()

    def test_json_handler_skipped_for_explicit_infrastructure_log_file(self) -> None:
        """get_logger_with_params with explicit log_file_name must not attach JsonLogHandler."""
        with (
            patch("webhook_server.utils.helpers.Config") as mock_config_cls,
            patch("webhook_server.utils.helpers.get_logger") as mock_get_logger,
        ):
            mock_config = mock_config_cls.return_value
            mock_config.data_dir = "/tmp/data"
            mock_config.get_value.side_effect = lambda value, return_on_none=None: return_on_none

            mock_logger = MagicMock()
            mock_logger.handlers = []
            mock_get_logger.return_value = mock_logger

            get_logger_with_params(log_file_name="mcp_server.log")
            mock_logger.addHandler.assert_not_called()

    def test_json_handler_attached_for_default_webhook_logger(self, tmp_path: Path) -> None:
        """get_logger_with_params without explicit log_file_name must attach JsonLogHandler."""
        with (
            patch("webhook_server.utils.helpers.Config") as mock_config_cls,
            patch("webhook_server.utils.helpers.get_logger") as mock_get_logger,
        ):
            mock_config = mock_config_cls.return_value
            mock_config.data_dir = str(tmp_path)
            mock_config.get_value.side_effect = lambda value, return_on_none=None: (
                "webhook_server.log" if value == "log-file" else return_on_none
            )

            mock_logger = MagicMock()
            mock_logger.handlers = []
            mock_get_logger.return_value = mock_logger

            get_logger_with_params()
            mock_logger.addHandler.assert_called_once()
            assert isinstance(mock_logger.addHandler.call_args[0][0], JsonLogHandler)
