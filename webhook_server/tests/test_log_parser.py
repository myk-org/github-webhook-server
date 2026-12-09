"""Tests for log parsing and filtering functionality."""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from webhook_server.libs.log_parser import LogEntry, LogFilter, LogParser


async def _collect_with_sync(
    async_gen: AsyncIterator[LogEntry],
    max_entries: int,
    on_append: Any,
    max_polls: int = 5,
) -> list[LogEntry]:
    """Drive a tailing/monitoring generator deterministically without fixed sleeps.

    Intercepts ``log_parser.asyncio.sleep`` (which triggers right after seek-to-EOF)
    to append new log lines on the first poll, then collects ``max_entries`` items
    with bounded poll iterations and an ``asyncio.wait_for`` deadline.
    """
    appended = False
    polls = 0
    real_sleep = asyncio.sleep

    async def _trigger_append(_delay: float) -> None:
        nonlocal appended, polls
        if not appended:
            appended = True
            on_append()
        else:
            polls += 1
            if polls > max_polls:
                raise TimeoutError(f"Expected {max_entries} entries, got {len(entries)} after {max_polls} polls")
        await real_sleep(0)

    entries: list[LogEntry] = []

    async def _drain() -> None:
        async for entry in async_gen:
            entries.append(entry)
            if len(entries) >= max_entries:
                break

    with patch("webhook_server.libs.log_parser.asyncio.sleep", side_effect=_trigger_append):
        await asyncio.wait_for(_drain(), timeout=5.0)
    return entries


class TestLogParser:
    """Test cases for LogParser text parsing, file reading, and async tailing."""

    @pytest.mark.parametrize(
        ("log_line", "expected"),
        [
            pytest.param(
                "2025-07-31T10:30:00.123000 GithubWebhook INFO "
                "test-repo [pull_request][abc123-def456][test-user]: Processing webhook",
                {
                    "timestamp": datetime.datetime(2025, 7, 31, 10, 30, 0, 123000, tzinfo=datetime.UTC),
                    "level": "INFO",
                    "logger_name": "GithubWebhook",
                    "hook_id": "abc123-def456",
                    "event_type": "pull_request",
                    "github_user": "test-user",
                    "repository": "test-repo",
                    "pr_number": None,
                    "message": "Processing webhook",
                },
                id="hook-context",
            ),
            pytest.param(
                "2025-07-31T11:15:30.456000 GithubWebhook DEBUG "
                "test-repo [pull_request.opened][xyz789][test-user][PR 123]: Processing webhook",
                {
                    "hook_id": "xyz789",
                    "event_type": "pull_request.opened",
                    "github_user": "test-user",
                    "repository": "test-repo",
                    "pr_number": 123,
                    "message": "Processing webhook",
                },
                id="with-pr-number",
            ),
            pytest.param(
                "2025-07-31T12:45:00.789000 helpers WARNING API rate limit remaining: 1500",
                {
                    "timestamp": datetime.datetime(2025, 7, 31, 12, 45, 0, 789000, tzinfo=datetime.UTC),
                    "level": "WARNING",
                    "logger_name": "helpers",
                    "hook_id": None,
                    "event_type": None,
                    "pr_number": None,
                    "message": "API rate limit remaining: 1500",
                },
                id="without-hook-context",
            ),
            pytest.param(
                "2025-07-21T06:05:48.278206 GithubWebhook \x1b[32mINFO\x1b[0m "
                "\x1b[38;5;160mgithub-webhook-server\x1b[0m "
                "[check_run][9948e8d0-65df-11f0-9e82-d8c2969b6368][myakove-bot]: "
                "Processing webhook\x1b[0m",
                {
                    "level": "INFO",
                    "hook_id": "9948e8d0-65df-11f0-9e82-d8c2969b6368",
                    "event_type": "check_run",
                    "github_user": "myakove-bot",
                    "repository": "github-webhook-server",
                    "message": "Processing webhook",
                },
                id="ansi-info",
            ),
            pytest.param(
                "2025-07-21T06:05:53.415209 GithubWebhook \x1b[36mDEBUG\x1b[0m "
                "\x1b[38;5;160mgithub-webhook-server\x1b[0m [check_run][96d21c70-65df-11f0-89ca-d82effeb540d]"
                "[myakove-bot][PR 825]: Changed files: ['uv.lock']\x1b[0m",
                {
                    "level": "DEBUG",
                    "hook_id": "96d21c70-65df-11f0-89ca-d82effeb540d",
                    "pr_number": 825,
                    "message": "Changed files: ['uv.lock']",
                },
                id="complex-ansi-with-pr",
            ),
            pytest.param(
                "2025-07-31T10:00:00.000000 GithubWebhook INFO "
                "test-repo [pull_request][hook1][user][PR abc]: Invalid PR number",
                {"pr_number": None},
                id="invalid-pr-number",
            ),
            pytest.param(
                "2025-07-31T10:00:00.000000 GithubWebhook INFO "
                "test-repo [pull_request][hook1][user]: "
                "[task_id=test\\[id\\]] [task_type=ci\\]check] [task_status=started] Message",
                {
                    "task_id": "test[id]",
                    "task_type": "ci]check",
                    "task_status": "started",
                    "message": "Message",
                },
                id="escaped-task-brackets",
            ),
            pytest.param(
                "2025-11-07T14:43:56.299809 GithubWebhook INFO "
                "github-webhook-server [issue_comment][6143a030-bbd7-11f0-95bd-b07354b8711c][myakove-bot][PR 890]: "
                "token *****  23 API calls (initial: 2103, final: 2080, remaining: 2080)",
                {
                    "token_spend": 23,
                    "hook_id": "6143a030-bbd7-11f0-95bd-b07354b8711c",
                    "pr_number": 890,
                },
                id="token-spend-line",
            ),
        ],
    )
    def test_parse_log_entry_variants(self, log_line: str, expected: dict[str, Any]) -> None:
        """Parses plain, PR-annotated, ANSI-colored, task-tagged, and token-spend text log lines."""
        entry = LogParser().parse_log_entry(log_line)

        assert entry is not None
        assert entry.timestamp.tzinfo is not None
        assert "\x1b" not in entry.message
        for attr, value in expected.items():
            assert getattr(entry, attr) == value

    @pytest.mark.parametrize(
        "line",
        [
            "Not a valid log line",
            "2025-07-31 - incomplete",
            "",
            "2025-13-45 25:70:99,999 - invalid - ERROR - Invalid timestamp",
        ],
    )
    def test_parse_malformed_log_entry_returns_none(self, line: str) -> None:
        """Malformed log lines return None."""
        assert LogParser().parse_log_entry(line) is None

    def test_parse_log_file_skips_invalid_lines(self, tmp_path: Path) -> None:
        """Parses valid lines from a text log file and skips malformed lines."""
        log_file = tmp_path / "webhook.log"
        log_file.write_text(
            "2025-07-31T10:00:00.000000 GithubWebhook INFO test-repo [push][delivery1][user1]: Start\n"
            "2025-07-31T10:00:01.000000 GithubWebhook DEBUG test-repo [push][delivery1][user1]: Validate\n"
            "Invalid log line\n"
            "2025-07-31T10:01:00.000000 GithubWebhook ERROR test-repo "
            "[pull_request][delivery2][user2][PR 456]: Failed\n",
            encoding="utf-8",
        )

        entries = LogParser().parse_log_file(log_file)
        assert len(entries) == 3
        assert entries[0].hook_id == "delivery1"
        assert entries[0].repository == "test-repo"
        assert entries[2].pr_number == 456
        assert entries[2].level == "ERROR"

    @pytest.mark.parametrize(
        "exc",
        [
            OSError("Permission denied"),
            UnicodeDecodeError("utf-8", b"", 0, 1, "invalid"),
        ],
    )
    def test_parse_log_file_handles_read_errors(self, caplog: pytest.LogCaptureFixture, exc: Exception) -> None:
        """OSError and UnicodeDecodeError are caught and return an empty list."""
        caplog.set_level(logging.ERROR)
        with patch("builtins.open", side_effect=exc):
            assert LogParser().parse_log_file(Path("/fake/path/test.log")) == []

    @pytest.mark.asyncio
    async def test_tail_log_file_no_follow_and_nonexistent(self, tmp_path: Path) -> None:
        """tail_log_file returns empty for nonexistent files and existing files with follow=False."""
        parser = LogParser()
        existing = tmp_path / "app.log"
        existing.write_text("2025-07-31T10:00:00.000000 main INFO Existing\n", encoding="utf-8")

        assert [e async for e in parser.tail_log_file(tmp_path / "missing.log", follow=False)] == []
        assert [e async for e in parser.tail_log_file(existing, follow=False)] == []

    @pytest.mark.asyncio
    async def test_tail_log_file_follows_new_content(self, tmp_path: Path) -> None:
        """tail_log_file with follow=True yields lines appended after seeking to EOF."""
        log_file = tmp_path / "app.log"
        log_file.write_text("2025-07-31T10:00:00.000000 main INFO Initial entry\n", encoding="utf-8")

        def _append() -> None:
            with open(log_file, "a", encoding="utf-8") as fh:
                fh.write("2025-07-31T10:01:00.000000 main DEBUG New entry 1\n")
                fh.write("2025-07-31T10:02:00.000000 main ERROR New entry 2\n")

        entries = await _collect_with_sync(LogParser().tail_log_file(log_file, follow=True), 2, _append)
        assert [e.level for e in entries] == ["DEBUG", "ERROR"]

    @pytest.mark.asyncio
    async def test_tail_json_log_file_nonexistent_and_no_follow(self, tmp_path: Path) -> None:
        """tail_json_log_file exits cleanly for missing files and follow=False."""
        parser = LogParser()
        log_file = tmp_path / "webhooks_tail.json"
        log_file.write_text('{"hook_id":"old"}\n', encoding="utf-8")

        assert [e async for e in parser.tail_json_log_file(tmp_path / "missing.json", follow=False)] == []
        assert [e async for e in parser.tail_json_log_file(log_file, follow=False)] == []

    @pytest.mark.asyncio
    async def test_monitor_log_directory_empty_and_nonexistent(self, tmp_path: Path) -> None:
        """monitor_log_directory yields nothing for empty or nonexistent directories."""
        parser = LogParser()
        assert [e async for e in parser.monitor_log_directory(tmp_path)] == []
        assert [e async for e in parser.monitor_log_directory(tmp_path / "missing")] == []

    @pytest.mark.asyncio
    async def test_monitor_log_directory_ignores_rotated_files(self, tmp_path: Path) -> None:
        """monitor_log_directory tails the active .log file and ignores rotated .log.N files."""
        current_log = tmp_path / "app.log"
        current_log.write_text("2025-07-31T10:00:00.000000 main INFO Initial\n", encoding="utf-8")
        (tmp_path / "app.log.1").write_text("2025-07-31T09:00:00.000000 main INFO Old\n", encoding="utf-8")

        def _append() -> None:
            with open(current_log, "a", encoding="utf-8") as fh:
                fh.write("2025-07-31T10:01:00.000000 main INFO New entry after monitoring started\n")

        entries = await _collect_with_sync(
            LogParser().monitor_log_directory(tmp_path, pattern="*.log"),
            1,
            _append,
        )
        assert len(entries) == 1
        assert entries[0].message == "New entry after monitoring started"

    @pytest.mark.asyncio
    async def test_monitor_log_directory_json_file(self, tmp_path: Path) -> None:
        """monitor_log_directory selects webhooks_*.json and parses appended JSON entries."""
        json_log = tmp_path / "webhooks_2025-07-31.json"
        json_log.write_text("", encoding="utf-8")
        payload = json.dumps({
            "hook_id": "monitor-json",
            "event_type": "push",
            "repository": "org/repo",
            "level": "COMPLETED",
            "success": True,
            "timing": {"started_at": "2025-07-31T10:00:00Z"},
        })

        def _append() -> None:
            with open(json_log, "a", encoding="utf-8") as fh:
                fh.write(f"{payload}\n")

        entries = await _collect_with_sync(
            LogParser().monitor_log_directory(tmp_path, pattern="webhooks_*.json"),
            1,
            _append,
        )
        assert len(entries) == 1
        assert entries[0].hook_id == "monitor-json"


class TestLogFilter:
    """Test cases for LogFilter criteria, pagination, and aggregations."""

    @pytest.fixture
    def sample_entries(self) -> list[LogEntry]:
        return [
            LogEntry(
                timestamp=datetime.datetime(2025, 7, 31, 10, 0, 0),
                level="INFO",
                logger_name="main",
                message="Processing webhook",
                hook_id="hook1",
                event_type="push",
                repository="org/repo1",
                pr_number=None,
                github_user="user1",
            ),
            LogEntry(
                timestamp=datetime.datetime(2025, 7, 31, 10, 1, 0),
                level="DEBUG",
                logger_name="main",
                message="Processing PR #123",
                hook_id="hook2",
                event_type="pull_request.opened",
                repository="org/repo1",
                pr_number=123,
                github_user="user2",
            ),
            LogEntry(
                timestamp=datetime.datetime(2025, 7, 31, 10, 2, 0),
                level="ERROR",
                logger_name="helpers",
                message="API error occurred",
                hook_id=None,
                event_type=None,
                repository=None,
                pr_number=None,
                github_user=None,
            ),
            LogEntry(
                timestamp=datetime.datetime(2025, 7, 31, 11, 0, 0),
                level="INFO",
                logger_name="main",
                message="Processing PR #456",
                hook_id="hook3",
                event_type="pull_request.closed",
                repository="org/repo2",
                pr_number=456,
                github_user="user1",
            ),
        ]

    @pytest.mark.parametrize(
        ("kwargs", "expected_hooks"),
        [
            ({"hook_id": "hook2"}, ["hook2"]),
            ({"hook_id": "nonexistent"}, []),
            ({"pr_number": 123}, ["hook2"]),
            ({"pr_number": 999}, []),
            ({"repository": "org/repo1"}, ["hook1", "hook2"]),
            ({"event_type": "pull_request.opened"}, ["hook2"]),
            ({"github_user": "user1"}, ["hook1", "hook3"]),
            ({"github_user": "nobody"}, []),
            ({"level": "INFO"}, ["hook1", "hook3"]),
            (
                {
                    "start_time": datetime.datetime(2025, 7, 31, 10, 0, 30),
                    "end_time": datetime.datetime(2025, 7, 31, 10, 1, 30),
                },
                ["hook2"],
            ),
            ({"search_text": "API"}, [None]),
            ({"search_text": "Processing"}, ["hook1", "hook2", "hook3"]),
            ({"repository": "org/repo1", "event_type": "pull_request.opened"}, ["hook2"]),
            ({"repository": "org/repo1", "level": "ERROR"}, []),
        ],
    )
    def test_filter_entries_criteria(
        self, sample_entries: list[LogEntry], kwargs: dict[str, Any], expected_hooks: list[str | None]
    ) -> None:
        """Filters entries accurately across single and combined criteria."""
        filtered = LogFilter().filter_entries(sample_entries, **kwargs)
        assert [entry.hook_id for entry in filtered] == expected_hooks

    def test_pagination_and_aggregations(self, sample_entries: list[LogEntry]) -> None:
        """Supports limit/offset pagination, unique values, and field counts."""
        log_filter = LogFilter()

        assert len(log_filter.filter_entries(sample_entries, limit=2)) == 2
        page = log_filter.filter_entries(sample_entries, offset=1, limit=2)
        assert page == sample_entries[1:3]
        assert log_filter.filter_entries(sample_entries, offset=10) == []

        assert sorted(log_filter.get_unique_values(sample_entries, "repository")) == ["org/repo1", "org/repo2"]
        assert log_filter.get_entry_count_by_field(sample_entries, "level") == {"INFO": 2, "DEBUG": 1, "ERROR": 1}


class TestLogEntryAndWorkflowHelpers:
    """Test cases for LogEntry serialization, workflow step detection, and token spend extraction."""

    def test_log_entry_to_dict(self) -> None:
        """Serializes LogEntry to dictionary with ISO timestamp and optional fields."""
        entry = LogEntry(
            timestamp=datetime.datetime(2025, 7, 31, 10, 30, 0),
            level="ERROR",
            logger_name="main",
            message="Test error",
            hook_id="hook123",
            event_type="push",
            repository="org/repo",
            pr_number=None,
        )
        assert entry.to_dict() == {
            "timestamp": "2025-07-31T10:30:00",
            "level": "ERROR",
            "logger_name": "main",
            "message": "Test error",
            "hook_id": "hook123",
            "event_type": "push",
            "repository": "org/repo",
            "pr_number": None,
            "github_user": None,
            "task_id": None,
            "task_type": None,
            "task_status": None,
            "token_spend": None,
        }

    @pytest.mark.parametrize(
        ("task_id", "task_status", "expected"),
        [
            ("webhook_processing", "started", True),
            (None, None, False),
            ("webhook_processing", None, False),
        ],
    )
    def test_is_workflow_step(self, task_id: str | None, task_status: str | None, expected: bool) -> None:
        """is_workflow_step requires both task_id and task_status."""
        entry = LogEntry(
            timestamp=datetime.datetime(2025, 7, 31, 12, 0, 0),
            level="INFO",
            logger_name="test_logger",
            message="msg",
            hook_id="hook-123",
            task_id=task_id,
            task_status=task_status,
        )
        assert LogParser().is_workflow_step(entry) is expected

    def test_extract_workflow_steps(self) -> None:
        """Extracts only workflow step entries matching the target hook_id."""
        parser = LogParser()
        entries = [
            LogEntry(
                timestamp=datetime.datetime(2025, 7, 31, 12, 0, 0),
                level="INFO",
                logger_name="t",
                message="Starting workflow",
                hook_id="hook-123",
                task_id="wp",
                task_status="started",
            ),
            LogEntry(
                timestamp=datetime.datetime(2025, 7, 31, 12, 0, 1),
                level="INFO",
                logger_name="t",
                message="Regular info",
                hook_id="hook-123",
            ),
            LogEntry(
                timestamp=datetime.datetime(2025, 7, 31, 12, 0, 2),
                level="INFO",
                logger_name="t",
                message="Processing stage",
                hook_id="hook-123",
                task_id="wp",
                task_status="processing",
            ),
            LogEntry(
                timestamp=datetime.datetime(2025, 7, 31, 12, 0, 3),
                level="INFO",
                logger_name="t",
                message="Other hook",
                hook_id="hook-456",
                task_id="wp",
                task_status="started",
            ),
        ]

        steps = parser.extract_workflow_steps(entries, "hook-123")
        assert [s.message for s in steps] == ["Starting workflow", "Processing stage"]
        assert parser.extract_workflow_steps(entries, "hook-none") == []
        assert parser.extract_workflow_steps([], "hook-123") == []

    @pytest.mark.parametrize(
        ("message", "expected"),
        [
            ("Token spend: 35 API calls (initial: 2831, final: 2796, remaining: 2796)", 35),
            ("token *****  23 API calls (initial: 2103, final: 2080, remaining: 2080)", 23),
            ("token *****: 50 API calls (initial: 2269, final: 2219, remaining: 2219)", 50),
            ("API spend: deadlock1bot 35 API calls (initial: 4999, remaining: 4964, reset in 3595s)", 35),
            ("competing job ran 35 API calls today", None),
            ("repos: 12 API calls available", None),
            ("Token spend: abc API calls", None),
            ("Some other log message", None),
        ],
    )
    def test_extract_token_spend(self, message: str, expected: int | None) -> None:
        """Extracts spend across legacy, masked, and API spend formats without false positives."""
        assert LogParser().extract_token_spend(message) == expected


class TestJSONLogParsing:
    """Test cases for JSONL webhook_summary, log_entry, file, and raw parsing."""

    @pytest.mark.parametrize(
        ("payload", "expected_attrs", "expected_substrings"),
        [
            pytest.param(
                {
                    "hook_id": "h1",
                    "event_type": "pull_request",
                    "action": "opened",
                    "repository": "org/test-repo",
                    "api_user": "test-user",
                    "level": "COMPLETED",
                    "success": True,
                    "token_spend": 35,
                    "timing": {"started_at": "2025-07-31T10:30:00.123000Z"},
                    "pr": {"number": 123, "title": "Test PR"},
                },
                {
                    "timestamp": datetime.datetime(2025, 7, 31, 10, 30, 0, 123000, tzinfo=datetime.UTC),
                    "level": "COMPLETED",
                    "logger_name": "GithubWebhook",
                    "hook_id": "h1",
                    "event_type": "pull_request",
                    "repository": "org/test-repo",
                    "github_user": "test-user",
                    "pr_number": 123,
                    "task_status": "success",
                    "token_spend": 35,
                },
                ["pull_request/opened", "org/test-repo", "PR #123", "completed successfully"],
                id="pr-success",
            ),
            pytest.param(
                {
                    "hook_id": "h2",
                    "event_type": "issue_comment",
                    "action": "created",
                    "repository": "org/repo",
                    "api_user": "user1",
                    "success": False,
                    "token_spend": 10,
                    "timing": {"started_at": "2025-07-31T11:00:00+00:00"},
                    "error": {"type": "ValidationError"},
                    "pr": {"number": 456},
                },
                {
                    "timestamp": datetime.datetime(2025, 7, 31, 11, 0, 0, tzinfo=datetime.UTC),
                    "hook_id": "h2",
                    "event_type": "issue_comment",
                    "repository": "org/repo",
                    "github_user": "user1",
                    "pr_number": 456,
                    "task_status": "failed",
                    "token_spend": 10,
                },
                ["failed", "ValidationError"],
                id="failed-with-error",
            ),
            pytest.param(
                {
                    "hook_id": "h3",
                    "event_type": "push",
                    "repository": "org/repo",
                    "status": "partial",
                    "success": True,
                    "timing": {"started_at": "2025-07-31T12:00:00"},
                    "pr": None,
                },
                {
                    "timestamp": datetime.datetime(2025, 7, 31, 12, 0, 0, tzinfo=datetime.UTC),
                    "hook_id": "h3",
                    "event_type": "push",
                    "repository": "org/repo",
                    "pr_number": None,
                    "task_status": "partial",
                },
                ["push for org/repo", "completed with partial failures"],
                id="partial-naive-ts-no-pr",
            ),
            pytest.param(
                {
                    "hook_id": "h4",
                    "event_type": "push",
                    "repository": "org/repo",
                    "status": "failed",
                    "success": False,
                    "error": {"type": "RuntimeError"},
                    "timing": {"started_at": "2025-07-31T12:00:00Z"},
                },
                {
                    "timestamp": datetime.datetime(2025, 7, 31, 12, 0, 0, tzinfo=datetime.UTC),
                    "hook_id": "h4",
                    "event_type": "push",
                    "repository": "org/repo",
                    "pr_number": None,
                    "task_status": "failed",
                },
                ["failed", "RuntimeError"],
                id="explicit-status-failed",
            ),
            pytest.param(
                {
                    "hook_id": "h5",
                    "event_type": "push",
                    "repository": "org/repo",
                    "timing": {"started_at": "2025-07-31T12:00:00Z"},
                },
                {
                    "timestamp": datetime.datetime(2025, 7, 31, 12, 0, 0, tzinfo=datetime.UTC),
                    "hook_id": "h5",
                    "event_type": "push",
                    "repository": "org/repo",
                    "pr_number": None,
                    "task_status": None,
                },
                ["push for org/repo"],
                id="missing-success-and-status",
            ),
        ],
    )
    def test_parse_json_webhook_summary_variants(
        self,
        payload: dict[str, Any],
        expected_attrs: dict[str, Any],
        expected_substrings: list[str],
    ) -> None:
        """Parses webhook_summary JSON entries across status, timezone, metadata, PR, and action combinations."""
        entry = LogParser().parse_json_log_entry(json.dumps(payload))

        assert entry is not None
        assert entry.timestamp.tzinfo is not None
        for attr, value in expected_attrs.items():
            assert getattr(entry, attr) == value
        for sub in expected_substrings:
            assert sub in entry.message

    @pytest.mark.parametrize(
        "raw_line",
        [
            "not json at all",
            "{incomplete json",
            "",
            "   ",
            "[]",
            '"hello"',
            "42",
            "true",
            "null",
            json.dumps({"hook_id": "no-ts", "event_type": "push"}),
            json.dumps({"hook_id": "empty-timing", "timing": {}}),
            json.dumps({"hook_id": "bad-ts", "timing": {"started_at": "not-a-timestamp"}}),
            json.dumps({"hook_id": "null-ts", "timing": {"started_at": None}}),
            json.dumps({"type": "log_entry", "timestamp": "", "message": "empty ts"}),
            json.dumps({"type": "log_entry", "timestamp": "not-a-date", "message": "bad ts"}),
        ],
    )
    def test_parse_json_log_entry_invalid_returns_none(self, raw_line: str) -> None:
        """Invalid JSON, non-dict JSON, and missing/bad timestamps return None."""
        assert LogParser().parse_json_log_entry(raw_line) is None

    @pytest.mark.parametrize(
        ("payload", "expected"),
        [
            pytest.param(
                {
                    "type": "log_entry",
                    "timestamp": "2026-03-15T12:00:00+00:00",
                    "level": "WARNING",
                    "logger_name": "PullRequestHandler",
                    "message": "PR labels updated",
                    "hook_id": "delivery-999",
                    "event_type": "pull_request",
                    "repository": "org/my-repo",
                    "pr_number": 77,
                    "api_user": "bot-user",
                },
                {
                    "timestamp": datetime.datetime(2026, 3, 15, 12, 0, 0, tzinfo=datetime.UTC),
                    "level": "WARNING",
                    "logger_name": "PullRequestHandler",
                    "message": "PR labels updated",
                    "hook_id": "delivery-999",
                    "event_type": "pull_request",
                    "repository": "org/my-repo",
                    "pr_number": 77,
                    "github_user": "bot-user",
                    "task_id": None,
                    "token_spend": None,
                },
                id="plain-log-entry",
            ),
            pytest.param(
                {
                    "type": "log_entry",
                    "timestamp": "2025-07-31T10:00:00",
                    "level": "INFO",
                    "logger_name": "GithubWebhook",
                    "message": "[task_id=check_tox] [task_type=ci_check] [task_status=started] Running tox",
                },
                {
                    "task_id": "check_tox",
                    "task_type": "ci_check",
                    "task_status": "started",
                    "message": "Running tox",
                },
                id="naive-ts-and-task-fields",
            ),
            pytest.param(
                {
                    "type": "log_entry",
                    "timestamp": "2026-03-15T12:00:00+00:00",
                    "level": "INFO",
                    "logger_name": "GithubWebhook",
                    "message": "Token spend: 35 API calls (initial: 2831, final: 2796)",
                },
                {"token_spend": 35},
                id="token-spend-extraction",
            ),
        ],
    )
    def test_parse_json_log_line_variants(self, payload: dict[str, Any], expected: dict[str, Any]) -> None:
        """Routes type='log_entry' records and extracts task metadata, token spend, and UTC tz."""
        entry = LogParser().parse_json_log_entry(json.dumps(payload))

        assert entry is not None
        assert entry.timestamp.tzinfo is not None
        for attr, value in expected.items():
            assert getattr(entry, attr) == value

    def test_parse_json_log_file_jsonl_mixed_pretty_and_empty(self, tmp_path: Path) -> None:
        """Parses JSONL (mixed types + skipping bad lines), pretty-printed blocks, and empty files."""
        parser = LogParser()

        empty_file = tmp_path / "empty.json"
        empty_file.write_text("", encoding="utf-8")
        assert parser.parse_json_log_file(empty_file) == []

        mixed_file = tmp_path / "mixed.json"
        mixed_file.write_text(
            "\n".join([
                json.dumps({
                    "type": "log_entry",
                    "timestamp": "2026-03-15T09:00:00+00:00",
                    "level": "INFO",
                    "logger_name": "GithubWebhook",
                    "message": "Started",
                    "hook_id": "mixed-1",
                }),
                "not valid json",
                '{"missing_timestamp": true}',
                json.dumps({
                    "type": "webhook_summary",
                    "hook_id": "mixed-2",
                    "event_type": "pull_request",
                    "repository": "org/repo",
                    "success": True,
                    "timing": {"started_at": "2026-03-15T09:01:00+00:00"},
                    "pr": {"number": 10},
                }),
            ])
            + "\n",
            encoding="utf-8",
        )
        mixed_entries = parser.parse_json_log_file(mixed_file)
        assert [e.hook_id for e in mixed_entries] == ["mixed-1", "mixed-2"]
        assert mixed_entries[1].pr_number == 10

        pretty_file = tmp_path / "pretty.json"
        pretty_block = lambda hid: json.dumps(  # noqa: E731
            {
                "hook_id": hid,
                "event_type": "push",
                "repository": "org/repo",
                "success": True,
                "timing": {"started_at": "2025-07-31T10:00:00Z"},
            },
            indent=2,
        )
        pretty_file.write_text(f"{pretty_block('pretty1')}\n\n{pretty_block('pretty2')}", encoding="utf-8")
        assert [e.hook_id for e in parser.parse_json_log_file(pretty_file)] == ["pretty1", "pretty2"]

    def test_parse_json_log_file_handles_os_and_unicode_errors(self, tmp_path: Path) -> None:
        """Missing files and invalid UTF-8 bytes return an empty list without raising."""
        parser = LogParser()
        assert parser.parse_json_log_file(tmp_path / "nonexistent.json") == []

        bad_utf8 = tmp_path / "invalid_utf8.json"
        bad_utf8.write_bytes(b"\x80\x81\x82\x83")
        assert parser.parse_json_log_file(bad_utf8) == []

    def test_get_raw_json_entry(self) -> None:
        """Returns parsed dict for valid JSON objects and None for invalid or non-dict JSON."""
        parser = LogParser()
        raw = json.dumps({"hook_id": "complex", "nested": {"k": "v"}, "labels": ["bug"], "error": None})
        parsed = parser.get_raw_json_entry(raw)
        assert parsed == {"hook_id": "complex", "nested": {"k": "v"}, "labels": ["bug"], "error": None}

        for invalid in ("not json", "{bad", "", "   ", "[]", '"str"', "42", "true", "null"):
            assert parser.get_raw_json_entry(invalid) is None
