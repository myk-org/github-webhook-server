"""Tests for structured logger functionality."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest

from webhook_server.libs.config import Config
from webhook_server.utils.context import WebhookContext
from webhook_server.utils.structured_logger import StructuredLogWriter, write_webhook_log


def _read_jsonl_entries(tmp_path: Path) -> list[dict[str, Any]]:
    """Read all JSONL entries written to today's webhook log file."""
    log_file = tmp_path / "logs" / f"webhooks_{datetime.now(UTC).strftime('%Y-%m-%d')}.json"
    assert log_file.exists(), f"Expected log file {log_file} to exist"
    return [json.loads(line) for line in log_file.read_text(encoding="utf-8").strip().splitlines()]


@pytest.fixture
def mock_config(tmp_path: Path) -> Mock:
    """Create a mock Config with temporary data directory."""
    config = Mock(spec=Config)
    config.data_dir = str(tmp_path)
    return config


@pytest.fixture
def mock_logger() -> Mock:
    """Create a mock logger."""
    return Mock()


@pytest.fixture
def log_writer(mock_config: Mock, mock_logger: Mock) -> StructuredLogWriter:
    """Create StructuredLogWriter instance with mocks."""
    return StructuredLogWriter(config=mock_config, logger=mock_logger)


@pytest.fixture
def sample_context() -> WebhookContext:
    """Create a sample WebhookContext for testing."""
    return WebhookContext(
        hook_id="test-hook-123",
        event_type="pull_request",
        repository="org/repo",
        repository_full_name="org/repo",
        action="opened",
        sender="test-user",
        pr_number=42,
        pr_title="Test PR",
        pr_author="pr-author",
        api_user="api-bot",
    )


class TestStructuredLogWriter:
    """Test suite for StructuredLogWriter class."""

    def test_init_directory_and_default_logger(self, tmp_path: Path, mock_config: Mock, mock_logger: Mock) -> None:
        """__init__ creates missing log dir, reuses existing dir, and creates default logger if omitted."""
        log_dir = tmp_path / "logs"
        assert not log_dir.exists()

        writer = StructuredLogWriter(config=mock_config, logger=mock_logger)
        assert log_dir.is_dir()
        assert writer.log_dir == log_dir
        assert writer.logger is mock_logger

        default_writer = StructuredLogWriter(config=mock_config)
        assert default_writer.log_dir == log_dir
        assert default_writer.logger is not None

    def test_get_log_file_path_dates(self, log_writer: StructuredLogWriter, tmp_path: Path) -> None:
        """_get_log_file_path formats default and explicit UTC dates into distinct filenames."""
        expected_today = tmp_path / "logs" / f"webhooks_{datetime.now(UTC).strftime('%Y-%m-%d')}.json"
        assert log_writer._get_log_file_path() == expected_today

        path1 = log_writer._get_log_file_path(date=datetime(2026, 1, 5, 12, 30, tzinfo=UTC))
        path2 = log_writer._get_log_file_path(date=datetime(2026, 1, 6, 0, 0, tzinfo=UTC))
        assert path1 == tmp_path / "logs" / "webhooks_2026-01-05.json"
        assert path2 == tmp_path / "logs" / "webhooks_2026-01-06.json"
        assert path1 != path2

    def test_write_log_full_context_timing_steps_and_immutability(
        self,
        log_writer: StructuredLogWriter,
        sample_context: WebhookContext,
        mock_logger: Mock,
        tmp_path: Path,
    ) -> None:
        """write_log writes summary with timing, PR details, workflow steps, logs debug, and does not mutate context."""
        sample_context.started_at = datetime.now(UTC) - timedelta(seconds=5)
        sample_context.start_step("clone_repository", branch="main")
        sample_context.complete_step("clone_repository", commit_sha="abc123")
        assert sample_context.completed_at is None

        log_writer.write_log(sample_context)

        assert sample_context.completed_at is None
        entry = _read_jsonl_entries(tmp_path)[0]
        assert entry["type"] == "webhook_summary"
        assert entry["hook_id"] == "test-hook-123"
        assert entry["event_type"] == "pull_request"
        assert entry["repository"] == "org/repo"
        assert entry["action"] == "opened"
        assert entry["sender"] == "test-user"
        assert entry["pr"] == {"number": 42, "title": "Test PR", "author": "pr-author"}
        assert entry["workflow_steps"]["clone_repository"]["status"] == "completed"
        assert entry["workflow_steps"]["clone_repository"]["commit_sha"] == "abc123"

        completed_at = datetime.fromisoformat(entry["timing"]["completed_at"])
        assert completed_at.tzinfo is not None
        assert 4900 <= entry["timing"]["duration_ms"] <= 6000

        mock_logger.debug.assert_called_once()
        assert "test-hook-123" in str(mock_logger.debug.call_args)

    def test_write_log_append_unicode_and_minimal_contexts(
        self, log_writer: StructuredLogWriter, tmp_path: Path
    ) -> None:
        """Multiple writes append JSONL lines, preserve Unicode, and handle contexts without PR or timing."""
        unicode_ctx = WebhookContext(
            hook_id="hook-unicode",
            event_type="pull_request",
            repository="org/repo",
            repository_full_name="org/repo",
            pr_number=1,
            pr_title="测试 🚀 émojis",
            sender="用户",
        )
        no_pr_ctx = WebhookContext(
            hook_id="hook-push",
            event_type="push",
            repository="org/repo2",
            repository_full_name="org/repo2",
        )
        no_timing_ctx = Mock(spec=WebhookContext)
        no_timing_ctx.hook_id = "hook-no-timing"
        no_timing_ctx.event_type = "push"
        no_timing_ctx.repository = "org/repo"
        no_timing_ctx.started_at = None
        no_timing_ctx.completed_at = None
        no_timing_ctx.to_dict = Mock(return_value={"hook_id": "hook-no-timing", "event_type": "push"})

        log_writer.write_log(unicode_ctx)
        log_writer.write_log(no_pr_ctx)
        log_writer.write_log(no_timing_ctx)

        entries = _read_jsonl_entries(tmp_path)
        assert len(entries) == 3
        assert entries[0]["pr"]["title"] == "测试 🚀 émojis"
        assert entries[0]["sender"] == "用户"
        assert entries[1]["hook_id"] == "hook-push"
        assert entries[1]["pr"] is None
        assert entries[2]["hook_id"] == "hook-no-timing"

    def test_write_log_with_error_details(
        self, log_writer: StructuredLogWriter, sample_context: WebhookContext, tmp_path: Path
    ) -> None:
        """write_log records failed status and error details from context."""
        sample_context.success = False
        sample_context.error = {"type": "ValueError", "message": "Something went wrong", "traceback": "Traceback..."}

        log_writer.write_log(sample_context)

        entry = _read_jsonl_entries(tmp_path)[0]
        assert entry["success"] is False
        assert entry["error"]["type"] == "ValueError"
        assert entry["error"]["message"] == "Something went wrong"

    @pytest.mark.parametrize("has_fcntl", [True, False])
    def test_write_log_file_locking(
        self, log_writer: StructuredLogWriter, sample_context: WebhookContext, tmp_path: Path, has_fcntl: bool
    ) -> None:
        """Uses fcntl.flock when available and writes cleanly when unavailable."""
        with (
            patch("webhook_server.utils.structured_logger.HAS_FCNTL", new=has_fcntl),
            patch("fcntl.flock") as mock_flock,
        ):
            log_writer.write_log(sample_context)
            if has_fcntl:
                assert mock_flock.call_count >= 2
            else:
                mock_flock.assert_not_called()

        assert _read_jsonl_entries(tmp_path)[0]["hook_id"] == "test-hook-123"

    def test_write_log_error_handling_and_temp_cleanup(
        self, log_writer: StructuredLogWriter, sample_context: WebhookContext, mock_logger: Mock, tmp_path: Path
    ) -> None:
        """Handles mkstemp failures, cleans up temp files on fsync failure, and ignores unlink errors."""
        with patch("tempfile.mkstemp", side_effect=OSError("Disk full")):
            log_writer.write_log(sample_context)
        mock_logger.exception.assert_called_once()
        assert "Failed to write webhook log entry" in str(mock_logger.exception.call_args)

        with patch("os.fsync", side_effect=OSError("Sync failed")):
            log_writer.write_log(sample_context)
        assert list((tmp_path / "logs").glob(".webhooks_*.tmp")) == []

        with patch("os.unlink", side_effect=OSError("Permission denied")):
            log_writer.write_log(sample_context)
        assert _read_jsonl_entries(tmp_path)[0]["hook_id"] == "test-hook-123"

    def test_write_error_log_with_and_without_context(
        self, log_writer: StructuredLogWriter, sample_context: WebhookContext, tmp_path: Path
    ) -> None:
        """Handles partial context, preserves existing error, and creates minimal entry without context."""
        # 1. Partial context without prior error
        sample_context.success = True
        sample_context.error = None
        log_writer.write_error_log(
            hook_id="test-hook-123",
            event_type="pull_request",
            repository="org/repo",
            error_message="Early failure",
            context=sample_context,
        )

        # 2. Context with existing error (must be preserved)
        sample_context.error = {"type": "ExistingError", "message": "Original error", "traceback": "Original tb"}
        log_writer.write_error_log(
            hook_id="test-hook-123",
            event_type="pull_request",
            repository="org/repo",
            error_message="New error",
            context=sample_context,
        )

        # 3. No context
        log_writer.write_error_log(
            hook_id="test-hook-error",
            event_type="push",
            repository="org/repo",
            error_message="Critical error",
            context=None,
        )

        partial_entry, preserved_entry, minimal_entry = _read_jsonl_entries(tmp_path)
        assert partial_entry["success"] is False
        assert partial_entry["error"]["message"] == "Early failure"

        assert preserved_entry["error"]["type"] == "ExistingError"
        assert preserved_entry["error"]["message"] == "Original error"

        assert minimal_entry["type"] == "webhook_summary"
        assert minimal_entry["hook_id"] == "test-hook-error"
        assert minimal_entry["success"] is False
        assert minimal_entry["error"]["message"] == "Critical error"
        assert minimal_entry["pr"] is None
        assert minimal_entry["action"] is None

    def test_write_error_log_locking_and_io_error(self, log_writer: StructuredLogWriter, mock_logger: Mock) -> None:
        """write_error_log locks when HAS_FCNTL is True and logs exception on write failure."""
        with (
            patch("webhook_server.utils.structured_logger.HAS_FCNTL", new=True),
            patch("fcntl.flock") as mock_flock,
        ):
            log_writer.write_error_log(
                hook_id="test-hook",
                event_type="push",
                repository="org/repo",
                error_message="Error message",
                context=None,
            )
            assert mock_flock.call_count >= 1

        with patch("builtins.open", side_effect=OSError("Disk full")):
            log_writer.write_error_log(
                hook_id="test-hook",
                event_type="push",
                repository="org/repo",
                error_message="Error message",
                context=None,
            )
        mock_logger.exception.assert_called_once()


class TestWriteWebhookLogFunction:
    """Test suite for write_webhook_log module-level function."""

    def test_write_webhook_log_context_sources(self, sample_context: WebhookContext, tmp_path: Path) -> None:
        """Uses explicit context or ContextVar, and raises ValueError when neither is available."""
        with patch("webhook_server.utils.structured_logger.Config") as mock_config_cls:
            mock_config_cls.return_value = Mock(data_dir=str(tmp_path))
            write_webhook_log(context=sample_context)

            with patch("webhook_server.utils.structured_logger.get_context", return_value=sample_context):
                write_webhook_log()

        entries = _read_jsonl_entries(tmp_path)
        assert len(entries) == 2
        assert all(entry["hook_id"] == "test-hook-123" for entry in entries)

        with (
            patch("webhook_server.utils.structured_logger.get_context", return_value=None),
            pytest.raises(ValueError, match="No webhook context available"),
        ):
            write_webhook_log()

    def test_write_webhook_log_wires_config_and_logger(self, sample_context: WebhookContext) -> None:
        """write_webhook_log instantiates Config, logger, and StructuredLogWriter."""
        with (
            patch("webhook_server.utils.structured_logger.Config") as mock_config_cls,
            patch("webhook_server.utils.structured_logger.get_logger") as mock_get_logger,
            patch("webhook_server.utils.structured_logger.StructuredLogWriter") as mock_writer_cls,
        ):
            write_webhook_log(context=sample_context)

            mock_config_cls.assert_called_once_with()
            mock_get_logger.assert_called_once_with(name="structured_logger")
            mock_writer_cls.assert_called_once_with(
                config=mock_config_cls.return_value,
                logger=mock_get_logger.return_value,
            )
            mock_writer_cls.return_value.write_log.assert_called_once_with(sample_context)
