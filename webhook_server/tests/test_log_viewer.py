"""Tests for LogViewerController, log viewer FastAPI/WebSocket endpoints, and logging separation."""

from __future__ import annotations

import copy
import datetime
import json
import os
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from fastapi import HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.testclient import TestClient
from fastapi.websockets import WebSocketDisconnect

from webhook_server.app import FASTAPI_APP, get_log_viewer_controller, lifespan
from webhook_server.libs.log_parser import LogEntry
from webhook_server.web.log_viewer import LogViewerController


async def _async_gen(items: list[Any]) -> AsyncIterator[Any]:
    """Yield items from a list as an async iterator."""
    for item in items:
        yield item


@pytest.fixture
def controller(mock_logger: Mock, tmp_path: Path) -> LogViewerController:
    """Create a LogViewerController pointing at a temporary data directory."""
    with patch("webhook_server.web.log_viewer.Config") as mock_config:
        mock_config_instance = Mock()
        mock_config_instance.data_dir = str(tmp_path)
        mock_config.return_value = mock_config_instance
        return LogViewerController(logger=mock_logger)


@pytest.fixture
def json_webhook_data_simple(sample_json_webhook_data: dict[str, Any]) -> dict[str, Any]:
    """Adapt shared sample_json_webhook_data with simple step1/step2 workflow steps."""
    data = copy.deepcopy(sample_json_webhook_data)
    data["workflow_steps"] = {
        "step1": {"timestamp": "2025-01-05T10:00:01.000000Z", "status": "completed", "duration_ms": 1000},
        "step2": {"timestamp": "2025-01-05T10:00:03.000000Z", "status": "completed", "duration_ms": 2000},
    }
    data["success"] = True
    return data


class TestLogViewerStreaming:
    """Test cases for JSON, text, and unified log entry streaming."""

    async def test_stream_json_log_entries_yields_newest_first(
        self,
        controller: LogViewerController,
        tmp_path: Path,
        json_webhook_data_simple: dict[str, Any],
        create_json_log_file: Callable[..., Path],
    ) -> None:
        """Yields JSONL entries newest-first within a file and skips invalid/whitespace lines."""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()

        entry1 = copy.deepcopy(json_webhook_data_simple)
        entry2 = copy.deepcopy(json_webhook_data_simple)
        entry2["hook_id"] = "test-hook-456"
        entry2["pr"]["number"] = 789
        create_json_log_file(log_dir, "webhooks_2025-01-05.json", [entry1, entry2])

        entries = [e async for e in controller._stream_json_log_entries(max_files=10, max_entries=100)]
        assert [e["hook_id"] for e in entries] == ["test-hook-456", "test-hook-123"]

        # Mixed valid, invalid, and whitespace-only lines
        log_file = log_dir / "webhooks_2025-01-05.json"
        log_file.write_text(
            f'{json.dumps(entry1)}\n   \nnot valid json\n\t\n{{"incomplete":\n{json.dumps(entry2)}\n',
            encoding="utf-8",
        )
        entries = [e async for e in controller._stream_json_log_entries(max_files=10, max_entries=100)]
        assert [e["hook_id"] for e in entries] == ["test-hook-456", "test-hook-123"]

    async def test_stream_json_log_entries_respects_limits_and_file_mtime_order(
        self,
        controller: LogViewerController,
        tmp_path: Path,
        json_webhook_data_simple: dict[str, Any],
        create_json_log_file: Callable[..., Path],
    ) -> None:
        """Respects max_files, max_entries, and orders files by newest mtime first."""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()

        base_mtime = 1_700_000_000.0
        for i in range(5):
            entries_data = []
            for j in range(3):
                item = copy.deepcopy(json_webhook_data_simple)
                item["hook_id"] = f"file-{i}-entry-{j}"
                entries_data.append(item)
            path = create_json_log_file(log_dir, f"webhooks_2025-01-0{i + 1}.json", entries_data)
            os.utime(path, (base_mtime + i * 10, base_mtime + i * 10))

        by_files = [e async for e in controller._stream_json_log_entries(max_files=2, max_entries=100)]
        assert len(by_files) == 6
        assert by_files[0]["hook_id"] == "file-4-entry-2"

        by_entries = [e async for e in controller._stream_json_log_entries(max_files=10, max_entries=5)]
        assert len(by_entries) == 5

    @pytest.mark.parametrize("create_dir", [False, True])
    async def test_stream_json_log_entries_missing_or_empty_dir(
        self, controller: LogViewerController, tmp_path: Path, create_dir: bool
    ) -> None:
        """Yields nothing when logs dir is missing or empty."""
        if create_dir:
            (tmp_path / "logs").mkdir()
        assert [e async for e in controller._stream_json_log_entries(max_files=10, max_entries=100)] == []

    async def test_stream_json_log_entries_skips_unreadable_files(
        self,
        controller: LogViewerController,
        tmp_path: Path,
        json_webhook_data_simple: dict[str, Any],
        create_json_log_file: Callable[..., Path],
    ) -> None:
        """Skips unreadable JSON files and yields entries from valid files."""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()

        create_json_log_file(log_dir, "webhooks_valid.json", [json_webhook_data_simple])
        bad_file = log_dir / "webhooks_bad.json"
        bad_file.write_text(json.dumps(json_webhook_data_simple), encoding="utf-8")
        bad_file.chmod(0o000)
        try:
            entries = [e async for e in controller._stream_json_log_entries(max_files=10, max_entries=100)]
            assert any(e.get("hook_id") == "test-hook-123" for e in entries)
        finally:
            bad_file.chmod(0o644)

    @pytest.mark.parametrize(
        "content",
        [
            pytest.param("", id="empty"),
            pytest.param(
                '{"hook_id": "hook-1", "event_type": "pull_request", "repository": "org/repo"}\n',
                id="missing-timing",
            ),
            pytest.param(
                json.dumps({"hook_id": "hook-1", "event_type": "pull_request"}, indent=2)
                + "\n\n"
                + json.dumps({"hook_id": "hook-2", "event_type": "check_run"}, indent=2),
                id="pretty-printed-multiline",
            ),
        ],
    )
    async def test_stream_log_entries_handles_unparseable_and_empty_json(
        self, controller: LogViewerController, tmp_path: Path, content: str
    ) -> None:
        """Gracefully yields no entries for empty, timing-less, or multi-line JSON files."""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        (log_dir / "webhooks_2025-01-05.json").write_text(content, encoding="utf-8")

        entries = [e async for e in controller._stream_log_entries(max_files=10, max_entries=100)]
        assert entries == []

    async def test_stream_log_entries_text_limits_and_unreadable_file(
        self, controller: LogViewerController, tmp_path: Path
    ) -> None:
        """Streams text log files newest-first, enforces max_entries, and skips unreadable files."""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()

        valid_file = log_dir / "webhook-server.log"
        valid_file.write_text(
            "".join(
                f"2025-01-05T10:00:{i:02d}.000000 GithubWebhook INFO org/repo "
                f"[pull_request][hook-{i}][user][PR {i}]: Test\n"
                for i in range(20)
            ),
            encoding="utf-8",
        )
        bad_file = log_dir / "bad.log"
        bad_file.write_text("unreadable", encoding="utf-8")
        bad_file.chmod(0o000)

        try:
            entries = [e async for e in controller._stream_log_entries(max_files=10, max_entries=10)]
            assert len(entries) == 10
            assert entries[0].hook_id == "hook-19"
        finally:
            bad_file.chmod(0o644)

    async def test_stream_text_log_entries_reads_only_log_files_and_respects_limits(
        self, controller: LogViewerController, tmp_path: Path, create_text_log_file: Callable[..., Path]
    ) -> None:
        """Reads .log files newest-first, ignores .json, enforces max_entries, and skips unreadable files."""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()

        create_text_log_file(
            log_dir,
            "webhook-server.log",
            [
                f"2026-02-17T13:31:{i:02d}.000000 GithubWebhook INFO org/repo "
                f"[pull_request][text-hook-{i}][user][PR {i}]: Line {i}"
                for i in range(10)
            ],
        )
        (log_dir / "webhooks_2026-02-17.json").write_text('{"hook_id": "json-hook-999"}\n', encoding="utf-8")

        bad_file = log_dir / "bad.log"
        bad_file.write_text("bad", encoding="utf-8")
        bad_file.chmod(0o000)
        try:
            all_entries = [e async for e in controller._stream_text_log_entries(max_files=10, max_entries=100)]
            assert len(all_entries) == 10
            assert all_entries[0].hook_id == "text-hook-9"
            assert "json-hook-999" not in {e.hook_id for e in all_entries}

            limited = [e async for e in controller._stream_text_log_entries(max_files=10, max_entries=4)]
            assert len(limited) == 4
        finally:
            bad_file.chmod(0o644)

    @pytest.mark.parametrize("create_dir", [False, True])
    async def test_stream_text_log_entries_missing_or_empty_dir(
        self, controller: LogViewerController, tmp_path: Path, create_dir: bool
    ) -> None:
        """_stream_text_log_entries yields nothing when log dir is absent or empty."""
        if create_dir:
            (tmp_path / "logs").mkdir()
        assert [e async for e in controller._stream_text_log_entries(max_files=10, max_entries=100)] == []


class TestLogViewerWorkflowSteps:
    """Test cases for get_workflow_steps, get_workflow_steps_json, and timeline building."""

    async def test_get_workflow_steps_json_returns_frontend_format(
        self,
        controller: LogViewerController,
        tmp_path: Path,
        json_webhook_data_simple: dict[str, Any],
        create_json_log_file: Callable[..., Path],
    ) -> None:
        """Transforms JSON webhook entry into frontend timeline format across multiple entries/files."""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()

        other = copy.deepcopy(json_webhook_data_simple)
        other["hook_id"] = "other-hook"
        create_json_log_file(log_dir, "webhooks_2025-01-01.json", [other])

        target = copy.deepcopy(json_webhook_data_simple)
        target["workflow_steps"]["failed_step"] = {
            "timestamp": "2025-01-05T10:00:04.000000Z",
            "status": "failed",
            "duration_ms": 500,
            "error": {"type": "ValueError", "message": "Test error occurred"},
        }
        create_json_log_file(log_dir, "webhooks_2025-01-05.json", [other, target])

        result = await controller.get_workflow_steps("test-hook-123")
        assert result["hook_id"] == "test-hook-123"
        assert result["start_time"] == "2025-01-05T10:00:00.000000Z"
        assert result["total_duration_ms"] == 5000
        assert result["step_count"] == 3
        assert result["token_spend"] == 35
        assert {s["step_name"] for s in result["steps"]} == {"step1", "step2", "failed_step"}

        expected_rel_ms = {"step1": 1000, "step2": 3000, "failed_step": 4000}
        for step in result["steps"]:
            assert step["message"]
            assert step["level"] in {"INFO", "ERROR"}
            assert step["repository"] == "org/test-repo"
            assert step["event_type"] == "pull_request"
            assert step["pr_number"] == 456
            assert step["task_status"] in {"completed", "failed"}
            assert step["relative_time_ms"] == expected_rel_ms[step["step_name"]]

        failed = next(s for s in result["steps"] if s["task_status"] == "failed")
        assert failed["level"] == "ERROR"
        assert failed["error"]["message"] == "Test error occurred"
        assert failed["pr_number"] == 456

    async def test_get_workflow_steps_json_not_found(
        self,
        controller: LogViewerController,
        tmp_path: Path,
        json_webhook_data_simple: dict[str, Any],
        create_json_log_file: Callable[..., Path],
    ) -> None:
        """Raises 404 when no files exist or hook_id is absent."""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()

        with pytest.raises(HTTPException) as exc:
            await controller.get_workflow_steps_json("test-hook-123")
        assert exc.value.status_code == 404

        create_json_log_file(log_dir, "webhooks_2025-01-05.json", [json_webhook_data_simple])
        with pytest.raises(HTTPException) as exc:
            await controller.get_workflow_steps_json("non-existent-hook")
        assert exc.value.status_code == 404
        assert "No JSON log entry found" in str(exc.value.detail)

    @pytest.mark.parametrize(
        "malformed_entry",
        [
            pytest.param({"hook_id": "bad-hook"}, id="missing-required-fields"),
            pytest.param(
                {
                    "hook_id": "bad-hook",
                    "event_type": "pull_request",
                    "repository": "org/repo",
                    "timing": {"started_at": "2025-01-05T10:00:00.000000Z", "duration_ms": 5000},
                    "workflow_steps": {
                        "ok": {"timestamp": "2025-01-05T10:00:01.000000Z", "status": "completed"},
                        "missing_ts": {"status": "completed", "duration_ms": 500},
                    },
                },
                id="step-missing-timestamp",
            ),
        ],
    )
    async def test_get_workflow_steps_json_fails_fast_on_malformed_data(
        self,
        controller: LogViewerController,
        tmp_path: Path,
        create_json_log_file: Callable[..., Path],
        malformed_entry: dict[str, Any],
    ) -> None:
        """Raises 500 Malformed log entry when required fields or step timestamps are missing."""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        create_json_log_file(log_dir, "webhooks_2025-01-05.json", [malformed_entry])

        with pytest.raises(HTTPException) as exc:
            await controller.get_workflow_steps_json("bad-hook")
        assert exc.value.status_code == 500
        assert exc.value.detail == "Malformed log entry"

    async def test_get_workflow_steps_falls_back_to_text_logs_and_404(
        self, controller: LogViewerController, tmp_path: Path
    ) -> None:
        """Falls back to text logs when JSON entry is missing, and raises 404 if neither has hook."""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()

        (log_dir / "webhook-server.log").write_text(
            "2025-01-05T10:00:00.000000 GithubWebhook INFO org/test-repo "
            "[pull_request][fallback-hook][test-user][PR 123]: Processing webhook "
            "[task_id=task1][task_type=webhook][task_status=started]\n"
            "2025-01-05T10:00:01.000000 GithubWebhook INFO org/test-repo "
            "[pull_request][fallback-hook][test-user][PR 123]: Validation complete "
            "[task_id=task2][task_type=validation][task_status=completed]\n"
            "2025-01-05T10:00:02.000000 GithubWebhook INFO org/test-repo "
            "[pull_request][fallback-hook][test-user][PR 123]: Token spend: 15 API calls\n",
            encoding="utf-8",
        )

        result = await controller.get_workflow_steps("fallback-hook")
        assert result["hook_id"] == "fallback-hook"
        assert len(result["steps"]) == 2
        assert result["token_spend"] == 15

        with pytest.raises(HTTPException) as exc:
            await controller.get_workflow_steps("nonexistent-hook")
        assert exc.value.status_code == 404

    async def test_get_workflow_steps_token_spend_extraction_fallback_and_minimal_context(
        self, controller: LogViewerController
    ) -> None:
        """Covers fallback token_spend extraction from message and logging without full context."""
        step_entry = LogEntry(
            timestamp=datetime.datetime(2025, 7, 31, 10, 0, 0),
            level="STEP",
            logger_name="main",
            message="Step 1",
            hook_id="hook-fb",
            repository="test-repo",
            event_type="check_run",
            github_user="test-user",
            pr_number=456,
        )
        spend_entry = LogEntry(
            timestamp=datetime.datetime(2025, 7, 31, 10, 0, 1),
            level="INFO",
            logger_name="main",
            message="token ***** 30 API calls (initial: 1000, final: 970, remaining: 970)",
            hook_id="hook-fb",
            token_spend=None,
        )

        with (
            patch.object(controller, "get_workflow_steps_json", side_effect=HTTPException(status_code=404)),
            patch.object(controller, "_stream_log_entries", return_value=_async_gen([step_entry, spend_entry])),
            patch.object(controller.log_parser, "extract_workflow_steps", return_value=[step_entry]),
            patch.object(controller.log_parser, "extract_token_spend", return_value=30),
            patch.object(controller, "_build_workflow_timeline", return_value={"steps": []}),
        ):
            result = await controller.get_workflow_steps("hook-fb")
            assert result["token_spend"] == 30
            assert controller.logger.warning.called
            assert controller.logger.info.called

        minimal = LogEntry(
            timestamp=datetime.datetime(2025, 7, 31, 10, 0, 0),
            level="STEP",
            logger_name="main",
            message="Step 1",
            hook_id="hook-min",
            token_spend=15,
        )
        with (
            patch.object(controller, "get_workflow_steps_json", side_effect=HTTPException(status_code=404)),
            patch.object(controller, "_stream_log_entries", return_value=_async_gen([minimal])),
            patch.object(controller.log_parser, "extract_workflow_steps", return_value=[minimal]),
            patch.object(controller, "_build_workflow_timeline", return_value={"steps": []}),
        ):
            result = await controller.get_workflow_steps("hook-min")
            assert result["token_spend"] == 15

    def test_build_workflow_timeline(self, controller: LogViewerController) -> None:
        """Builds timeline metadata for empty and multi-step sequences."""
        empty = controller._build_workflow_timeline([], "hook1")
        assert empty["hook_id"] == "hook1"
        assert empty["step_count"] == 0
        assert empty["start_time"] is None

        steps = [
            LogEntry(datetime.datetime(2025, 7, 31, 10, 0, 0), "STEP", "main", "Step 1", hook_id="hook1"),
            LogEntry(datetime.datetime(2025, 7, 31, 10, 0, 5), "STEP", "main", "Step 2", hook_id="hook1"),
        ]
        timeline = controller._build_workflow_timeline(steps, "hook1")
        assert timeline["step_count"] == 2
        assert timeline["total_duration_ms"] == 5000
        assert len(timeline["steps"]) == 2


class TestLogViewerGetLogEntries:
    """Test cases for get_log_entries filtering, pagination, validation, and errors."""

    async def test_get_log_entries_filters_and_search(self, controller: LogViewerController, tmp_path: Path) -> None:
        """Filters log entries by repository, event_type, level, pr_number, and full-text search."""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        (log_dir / "webhook-server.log").write_text(
            "2025-01-05T10:00:00.000000 GithubWebhook INFO org/repo1 "
            "[pull_request][hook-1][user1][PR 123]: Processing webhook with special keyword\n"
            "2025-01-05T10:00:01.000000 GithubWebhook INFO org/repo2 [check_run][hook-2][user2]: Check complete\n"
            "2025-01-05T10:00:02.000000 GithubWebhook ERROR org/repo1 "
            "[pull_request][hook-3][user1][PR 456]: Error occurred\n",
            encoding="utf-8",
        )

        repo_entries = (await controller.get_log_entries(repository="org/repo1"))["entries"]
        assert {e["hook_id"] for e in repo_entries} == {"hook-1", "hook-3"}
        assert all(e["repository"] == "org/repo1" for e in repo_entries)

        event_entries = (await controller.get_log_entries(event_type="pull_request"))["entries"]
        assert {e["hook_id"] for e in event_entries} == {"hook-1", "hook-3"}
        assert all(e["event_type"] == "pull_request" for e in event_entries)

        error_entries = (await controller.get_log_entries(level="ERROR"))["entries"]
        assert [e["hook_id"] for e in error_entries] == ["hook-3"]
        assert error_entries[0]["level"] == "ERROR"

        pr_entries = (await controller.get_log_entries(pr_number=123))["entries"]
        assert [e["hook_id"] for e in pr_entries] == ["hook-1"]
        assert pr_entries[0]["pr_number"] == 123

        search_res = await controller.get_log_entries(search="special keyword")
        assert [e["hook_id"] for e in search_res["entries"]] == ["hook-1"]
        assert "special keyword" in search_res["entries"][0]["message"]
        assert search_res["total_log_count_estimate"] is not None

    async def test_get_log_entries_pagination_and_partial_scan(
        self, controller: LogViewerController, tmp_path: Path
    ) -> None:
        """Supports limit/offset pagination and returns scan metadata fields."""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        (log_dir / "webhook-server.log").write_text(
            "".join(
                f"2025-01-05T10:00:{i:02d}.000000 GithubWebhook INFO org/repo "
                f"[pull_request][hook-{i}][user][PR {i}]: Test\n"
                for i in range(20)
            ),
            encoding="utf-8",
        )

        page1 = await controller.get_log_entries(limit=5, offset=0)
        assert len(page1["entries"]) == 5
        assert page1["filtered_count_min"] == 5
        assert "is_partial_scan" in page1
        assert "entries_processed" in page1

        page2 = await controller.get_log_entries(limit=5, offset=5)
        assert len(page2["entries"]) == 5
        assert page2["offset"] == 5
        assert page2["filtered_count_min"] == 10

    @pytest.mark.parametrize("kwargs", [{"limit": 0}, {"limit": 20000}, {"limit": 100, "offset": -1}])
    async def test_get_log_entries_invalid_params(
        self, controller: LogViewerController, kwargs: dict[str, int]
    ) -> None:
        """Rejects invalid limit or offset with HTTP 400."""
        with pytest.raises(HTTPException) as exc:
            await controller.get_log_entries(**kwargs)
        assert exc.value.status_code == 400

    async def test_get_log_entries_file_access_error(
        self, controller: LogViewerController, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Raises HTTP 500 on OSError while streaming logs."""

        async def _boom(*_args: object, **_kwargs: object) -> AsyncIterator[LogEntry]:
            raise OSError("Simulated file access error")
            yield  # pragma: no cover

        monkeypatch.setattr(controller, "_stream_log_entries", _boom)
        with pytest.raises(HTTPException) as exc:
            await controller.get_log_entries(limit=100, offset=0)
        assert exc.value.status_code == 500


class TestLogViewerExportLogs:
    """Test cases for export_logs method."""

    async def test_export_logs_json_and_filters(self, controller: LogViewerController, tmp_path: Path) -> None:
        """Returns StreamingResponse with JSON content-type and download header."""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        (log_dir / "webhook-server.log").write_text(
            "2025-01-05T10:00:00.000000 GithubWebhook INFO org/repo1 [pull_request][hook-1][user1][PR 123]: Test\n"
            "2025-01-05T10:00:01.000000 GithubWebhook INFO org/repo2 [check_run][hook-2][user2]: Test\n",
            encoding="utf-8",
        )

        response = await controller.export_logs(format_type="json", repository="org/repo1", limit=100)
        assert isinstance(response, StreamingResponse)
        assert hasattr(response, "body_iterator")
        assert response.status_code == 200
        assert response.media_type == "application/json"
        assert "webhook_logs_" in response.headers["Content-Disposition"]

        chunks = [
            chunk.decode("utf-8") if isinstance(chunk, bytes) else str(chunk) async for chunk in response.body_iterator
        ]
        exported = json.loads("".join(chunks))
        assert [e["hook_id"] for e in exported["log_entries"]] == ["hook-1"]

    @pytest.mark.parametrize(
        ("format_type", "limit", "expected_status", "expected_detail"),
        [
            ("csv", 100, 400, "Only 'json' is supported"),
            ("json", 100000, 413, "Result set too large"),
        ],
    )
    async def test_export_logs_validation_errors(
        self,
        controller: LogViewerController,
        format_type: str,
        limit: int,
        expected_status: int,
        expected_detail: str,
    ) -> None:
        """Rejects unsupported formats (400) and excessive limits (413)."""
        with pytest.raises(HTTPException) as exc:
            await controller.export_logs(format_type=format_type, limit=limit)
        assert exc.value.status_code == expected_status
        assert expected_detail in str(exc.value.detail)


class TestLogViewerWebSocketAndLifecycle:
    """Test cases for real handle_websocket, shutdown, and HTML page serving."""

    async def test_handle_websocket_missing_log_dir(self, controller: LogViewerController) -> None:
        """Sends error JSON when log directory does not exist."""
        mock_ws = AsyncMock()
        await controller.handle_websocket(mock_ws)

        mock_ws.accept.assert_called_once()
        mock_ws.send_json.assert_called_once_with({"error": "Log directory not found"})

    async def test_handle_websocket_streams_monitored_entries(
        self, controller: LogViewerController, tmp_path: Path
    ) -> None:
        """Streams entries from monitor_log_directory and handles WebSocketDisconnect cleanly."""
        (tmp_path / "logs").mkdir()
        mock_ws = AsyncMock()

        async def _mock_monitor(*_args: object, **_kwargs: object) -> AsyncIterator[LogEntry]:
            yield LogEntry(
                timestamp=datetime.datetime(2025, 7, 31, 10, 0, 0, tzinfo=datetime.UTC),
                level="INFO",
                logger_name="GithubWebhook",
                message="Live message",
                hook_id="live-hook",
            )
            raise WebSocketDisconnect()

        with patch.object(controller.log_parser, "monitor_log_directory", side_effect=_mock_monitor):
            await controller.handle_websocket(mock_ws)

        mock_ws.accept.assert_called_once()
        assert mock_ws.send_json.call_count == 1
        assert mock_ws.send_json.call_args[0][0]["hook_id"] == "live-hook"

    async def test_shutdown_closes_connections_and_handles_errors(self, controller: LogViewerController) -> None:
        """Shutdown closes active WebSockets, clears tracking set, and tolerates close errors."""
        ws_ok = AsyncMock()
        ws_fail = AsyncMock()
        ws_fail.close.side_effect = Exception("Connection already closed")
        controller._websocket_connections.update({ws_ok, ws_fail})

        await controller.shutdown()

        ws_ok.close.assert_called_once_with(code=1001, reason="Server shutdown")
        ws_fail.close.assert_called_once_with(code=1001, reason="Server shutdown")
        assert len(controller._websocket_connections) == 0

    async def test_get_log_page_success_fallback_and_error(self, controller: LogViewerController) -> None:
        """Serves HTML template, falls back on missing/unreadable template, and returns 500 on unexpected errors."""
        with patch.object(controller, "_get_log_viewer_html", new=AsyncMock(return_value="<html>OK</html>")):
            resp = await controller.get_log_page()
            assert resp.status_code == 200
            assert "OK" in resp.body.decode("utf-8")

        with patch.object(controller, "_get_log_viewer_html", new=AsyncMock(side_effect=RuntimeError("boom"))):
            with pytest.raises(HTTPException) as exc:
                await controller.get_log_page()
            assert exc.value.status_code == 500

    @pytest.mark.parametrize("exc_cls", [FileNotFoundError, OSError])
    async def test_get_log_viewer_html_fallback_on_io_error(
        self, controller: LogViewerController, exc_cls: type[OSError]
    ) -> None:
        """Returns fallback HTML when template cannot be opened."""
        with patch("webhook_server.web.log_viewer.aiofiles.open", side_effect=exc_cls("read error")):
            result = await controller._get_log_viewer_html()
        assert "Log Viewer Template Error" in result


class TestLogViewerHelpersAndCountEstimation:
    """Test cases for count estimation, lock-file filtering, log prefix, JSON export, and filter branches."""

    def test_estimate_total_log_count_formats_and_errors(
        self, controller: LogViewerController, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Formats 0, exact, K, M, extrapolated (>10 files), skips unreadable files, and returns Unknown on error."""
        assert controller._estimate_total_log_count() == "0"

        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        assert controller._estimate_total_log_count() == "0"

        # Extrapolation (>10 files)
        for i in range(12):
            (log_dir / f"webhook-server.log.{i}").write_text("x" * 2000, encoding="utf-8")
        extrap = controller._estimate_total_log_count()
        assert extrap not in {"0", "Unknown"}

        # K format
        for f in log_dir.iterdir():
            f.unlink()
        (log_dir / "webhook-server.log").write_text("x" * 300_000, encoding="utf-8")
        assert "K" in controller._estimate_total_log_count()

        # M format via sparse file
        with open(log_dir / "webhook-server.log", "wb") as fh:
            fh.truncate(200_200_000)
        assert "M" in controller._estimate_total_log_count()

        # Unreadable file skipped
        (log_dir / "webhook-server.log").write_text("x" * 2000, encoding="utf-8")
        bad = log_dir / "bad.log"
        bad.write_text("y" * 2000, encoding="utf-8")
        bad.chmod(0o000)
        try:
            assert controller._estimate_total_log_count() != "Unknown"
        finally:
            bad.chmod(0o644)

        # Unexpected error returns Unknown
        monkeypatch.setattr(controller, "_get_log_directory", Mock(side_effect=RuntimeError("broken")))
        assert controller._estimate_total_log_count() == "Unknown"

    async def test_lock_files_excluded_from_collection_streaming_and_estimation(
        self, controller: LogViewerController, tmp_path: Path
    ) -> None:
        """Regression: .log.lock sidecars must never displace real log files or inflate log count."""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()

        base_mtime = 1_700_000_000.0
        real_files = []
        padding = "a" * 120
        for i in range(26):
            filename = "webhook-server.log" if i == 0 else f"webhook-server.log.{i}"
            log_path = log_dir / filename
            log_path.write_text(
                f"2025-01-05T10:{i:02d}:00.000000 GithubWebhook INFO org/repo "
                f"[pull_request][hook-{i}][user][PR 1]: Entry from {filename} {padding}\n",
                encoding="utf-8",
            )
            os.utime(log_path, (base_mtime - i * 10, base_mtime - i * 10))
            real_files.append(log_path)

        for offset, lock_name in enumerate(("webhook-server.log.lock", "mcp_server.log.lock"), start=1):
            lock_path = log_dir / lock_name
            lock_path.write_text("x" * 200_000, encoding="utf-8")
            os.utime(lock_path, (base_mtime + offset * 10, base_mtime + offset * 10))

        collected = set(controller._collect_text_log_files(log_dir))
        assert collected == set(real_files)
        assert all(p.suffix != ".lock" for p in collected)

        expected_hooks = {f"hook-{i}" for i in range(25)}
        assert {e.hook_id async for e in controller._stream_log_entries(max_files=25)} == expected_hooks
        assert {e.hook_id async for e in controller._stream_text_log_entries(max_files=25)} == expected_hooks
        assert controller._estimate_total_log_count() == "26"

        # Only .lock files remaining -> estimate must be "0"
        for p in real_files:
            p.unlink()
        assert controller._estimate_total_log_count() == "0"

    @pytest.mark.parametrize(
        ("kwargs", "expected_parts"),
        [
            (
                {
                    "repository": "org/repo",
                    "event_type": "pull_request",
                    "hook_id": "hook-123",
                    "github_user": "user",
                    "pr_number": 456,
                },
                ["org/repo", "[pull_request][hook-123]", "[user]", "[PR 456]"],
            ),
            (
                {
                    "repository": None,
                    "event_type": None,
                    "hook_id": None,
                    "github_user": None,
                    "pr_number": None,
                },
                [],
            ),
        ],
    )
    def test_build_log_prefix_from_context(
        self, controller: LogViewerController, kwargs: dict[str, Any], expected_parts: list[str]
    ) -> None:
        """Builds full log prefix from context or empty string when all fields are None."""
        prefix = controller._build_log_prefix_from_context(**kwargs)
        if not expected_parts:
            assert prefix == ""
        else:
            for part in expected_parts:
                assert part in prefix

    def test_generate_json_export(self, controller: LogViewerController, sample_log_entries: list[LogEntry]) -> None:
        """Generates JSON export with metadata, filters_applied, and serialized entries."""
        entries = sample_log_entries[:3]
        data = json.loads(controller._generate_json_export(entries, {"repository": "test-repo-0"}))
        assert data["export_metadata"]["total_entries"] == 3
        assert data["export_metadata"]["filters_applied"] == {"repository": "test-repo-0"}
        assert len(data["log_entries"]) == 3

        data_none = json.loads(controller._generate_json_export(entries, None))
        assert data_none["export_metadata"]["filters_applied"] == {}

    def test_entry_matches_filters_user_and_time_bounds(self, controller: LogViewerController) -> None:
        """Checks github_user, start_time, and end_time filter boundaries."""
        entry = LogEntry(
            timestamp=datetime.datetime(2025, 1, 5, 10, 0, 0, tzinfo=datetime.UTC),
            level="INFO",
            logger_name="GithubWebhook",
            message="test",
            hook_id="hook-1",
            repository="org/repo",
            event_type="pull_request",
            github_user="alice",
        )
        before = datetime.datetime(2025, 1, 5, 9, 0, 0, tzinfo=datetime.UTC)
        after = datetime.datetime(2025, 1, 5, 11, 0, 0, tzinfo=datetime.UTC)

        assert controller._entry_matches_filters(entry, github_user="alice") is True
        assert controller._entry_matches_filters(entry, github_user="bob") is False
        assert controller._entry_matches_filters(entry, start_time=before, end_time=after) is True
        assert controller._entry_matches_filters(entry, start_time=after) is False
        assert controller._entry_matches_filters(entry, end_time=before) is False


class TestLogViewerGetStepLogs:
    """Test cases for get_step_logs method."""

    async def test_get_step_logs_returns_metadata_and_time_windowed_logs(
        self,
        controller: LogViewerController,
        tmp_path: Path,
        sample_json_webhook_data: dict[str, Any],
        create_json_log_file: Callable[..., Path],
        create_text_log_file: Callable[..., Path],
    ) -> None:
        """Returns step metadata and filters logs by both hook_id and step time window."""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        create_json_log_file(log_dir, "webhooks_2025-01-05.json", [sample_json_webhook_data])
        create_text_log_file(
            log_dir,
            "webhook-server.log",
            [
                "2025-01-05T09:59:00.000000 GithubWebhook INFO org/test-repo "
                "[pull_request][test-hook-123][test-user][PR 456]: Before step",
                "2025-01-05T10:00:01.100000 GithubWebhook INFO org/test-repo "
                "[pull_request][test-hook-123][test-user][PR 456]: Cloning repository...",
                "2025-01-05T10:00:01.200000 GithubWebhook INFO org/test-repo "
                "[pull_request][other-hook-999][other-user][PR 789]: Wrong hook",
                "2025-01-05T10:00:01.500000 GithubWebhook DEBUG org/test-repo "
                "[pull_request][test-hook-123][test-user][PR 456]: Clone completed",
                "2025-01-05T10:00:05.000000 GithubWebhook INFO org/test-repo "
                "[pull_request][test-hook-123][test-user][PR 456]: Processing complete",
            ],
        )

        result = await controller.get_step_logs("test-hook-123", "clone_repository")
        assert result["step"]["name"] == "clone_repository"
        assert result["step"]["status"] == "completed"
        assert result["step"]["duration_ms"] == 1500
        assert result["step"]["error"] is None
        assert result["log_count"] == 2
        messages = {log["message"] for log in result["logs"]}
        assert any("Cloning repository" in m for m in messages)
        assert any("Clone completed" in m for m in messages)

        # Failed step includes error metadata and empty logs when none match window
        failed_res = await controller.get_step_logs("test-hook-123", "apply_labels")
        assert failed_res["step"]["status"] == "failed"
        assert failed_res["step"]["error"]["message"] == "Label not found"
        assert failed_res["log_count"] == 0

    @pytest.mark.parametrize(
        ("hook_id", "step_name", "expected_detail"),
        [
            ("non-existent-hook", "clone_repository", "No JSON log entry found"),
            ("test-hook-123", "non_existent_step", "Step 'non_existent_step' not found"),
        ],
    )
    async def test_get_step_logs_not_found(
        self,
        controller: LogViewerController,
        tmp_path: Path,
        sample_json_webhook_data: dict[str, Any],
        create_json_log_file: Callable[..., Path],
        hook_id: str,
        step_name: str,
        expected_detail: str,
    ) -> None:
        """Raises 404 when either hook_id or step_name is not found."""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        create_json_log_file(log_dir, "webhooks_2025-01-05.json", [sample_json_webhook_data])

        with pytest.raises(HTTPException) as exc:
            await controller.get_step_logs(hook_id, step_name)
        assert exc.value.status_code == 404
        assert expected_detail in str(exc.value.detail)

    async def test_get_step_logs_default_duration_window(
        self,
        controller: LogViewerController,
        tmp_path: Path,
        create_json_log_file: Callable[..., Path],
        create_text_log_file: Callable[..., Path],
    ) -> None:
        """Uses 60s default window when step omits duration_ms."""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        create_json_log_file(
            log_dir,
            "webhooks_2025-01-05.json",
            [
                {
                    "hook_id": "test-hook-456",
                    "event_type": "pull_request",
                    "repository": "org/repo",
                    "pr": {"number": 789},
                    "timing": {"started_at": "2025-01-05T10:00:00.000000Z", "duration_ms": 5000},
                    "workflow_steps": {
                        "step_no_duration": {"timestamp": "2025-01-05T10:00:01.000000Z", "status": "completed"}
                    },
                }
            ],
        )
        create_text_log_file(
            log_dir,
            "webhook-server.log",
            [
                "2025-01-05T10:00:30.000000 GithubWebhook INFO org/repo "
                "[pull_request][test-hook-456][user][PR 789]: Within default window",
                "2025-01-05T10:02:00.000000 GithubWebhook INFO org/repo "
                "[pull_request][test-hook-456][user][PR 789]: Outside window",
            ],
        )

        result = await controller.get_step_logs("test-hook-456", "step_no_duration")
        assert result["step"]["duration_ms"] is None
        assert result["log_count"] == 1
        assert "Within default window" in result["logs"][0]["message"]

    @pytest.mark.parametrize(
        ("step_data", "expected_detail"),
        [
            (
                {"timestamp": "invalid-timestamp", "status": "completed", "duration_ms": 1000},
                "Invalid timestamp 'invalid-timestamp'",
            ),
            ({"status": "completed", "duration_ms": 1000}, "Malformed log entry"),
        ],
    )
    async def test_get_step_logs_invalid_or_missing_timestamp(
        self,
        controller: LogViewerController,
        tmp_path: Path,
        create_json_log_file: Callable[..., Path],
        step_data: dict[str, Any],
        expected_detail: str,
    ) -> None:
        """Raises 500 on invalid or missing step timestamp."""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        create_json_log_file(
            log_dir,
            "webhooks_2025-01-05.json",
            [
                {
                    "hook_id": "test-hook-bad-ts",
                    "event_type": "pull_request",
                    "repository": "org/repo",
                    "pr": {"number": 123},
                    "timing": {"started_at": "2025-01-05T10:00:00.000000Z", "duration_ms": 5000},
                    "workflow_steps": {"bad_step": step_data},
                }
            ],
        )

        with pytest.raises(HTTPException) as exc:
            await controller.get_step_logs("test-hook-bad-ts", "bad_step")
        assert exc.value.status_code == 500
        assert expected_detail in exc.value.detail


class TestPRFlowAnalysisAndLookup:
    """Test cases for _analyze_pr_flow and get_pr_flow_data."""

    def test_analyze_pr_flow_empty_success_error_and_unmatched(self, controller: LogViewerController) -> None:
        """Analyzes empty entries, matched stages, error stages, and non-matching messages."""
        empty = controller._analyze_pr_flow([], "hook-empty")
        assert empty["success"] is False
        assert empty["stages"] == []
        assert empty["error"] == "No log entries found"

        base = datetime.datetime(2025, 1, 5, 10, 0, 0, tzinfo=datetime.UTC)
        ok_entries = [
            LogEntry(base, "INFO", "GithubWebhook", "Processing webhook for org/repo", hook_id="h1"),
            LogEntry(base + datetime.timedelta(seconds=1), "INFO", "GithubWebhook", "Added reviewer u1", hook_id="h1"),
            LogEntry(
                base + datetime.timedelta(seconds=2),
                "INFO",
                "GithubWebhook",
                "Processing completed successfully",
                hook_id="h1",
            ),
        ]
        ok_res = controller._analyze_pr_flow(ok_entries, "h1")
        assert ok_res["success"] is True
        assert ok_res["total_duration_ms"] == 2000
        assert [s["name"] for s in ok_res["stages"]] == [
            "Webhook Received",
            "Validation Complete",
            "Reviewers Assigned",
            "Processing Complete",
        ]
        assert "error" not in ok_res

        err_entries = [
            LogEntry(base, "INFO", "GithubWebhook", "Processing webhook", hook_id="h2"),
            LogEntry(
                base + datetime.timedelta(seconds=2), "ERROR", "GithubWebhook", "label application error", hook_id="h2"
            ),
        ]
        err_res = controller._analyze_pr_flow(err_entries, "h2")
        assert err_res["success"] is False
        assert "error" in err_res

        unmatched = [
            LogEntry(base, "INFO", "GithubWebhook", "Unrelated message 1", hook_id="h3"),
            LogEntry(
                base + datetime.timedelta(seconds=3),
                "INFO",
                "GithubWebhook",
                "Unrelated message 2",
                hook_id="h3",
            ),
        ]
        unmatched_res = controller._analyze_pr_flow(unmatched, "h3")
        assert unmatched_res["success"] is True
        assert unmatched_res["stages"] == []
        assert unmatched_res["total_duration_ms"] == 3000

    @pytest.mark.parametrize(
        ("identifier", "log_line"),
        [
            (
                "hook-abc123",
                "2025-01-05T10:00:00.000000 GithubWebhook INFO org/repo "
                "[pull_request][abc123][user][PR 1]: Processing webhook",
            ),
            (
                "pr-42",
                "2025-01-05T10:00:00.000000 GithubWebhook INFO org/repo "
                "[pull_request][hook-1][user][PR 42]: Processing webhook",
            ),
            (
                "99",
                "2025-01-05T10:00:00.000000 GithubWebhook INFO org/repo "
                "[pull_request][hook-1][user][PR 99]: Processing webhook",
            ),
            (
                "my-plain-hook",
                "2025-01-05T10:00:00.000000 GithubWebhook INFO org/repo "
                "[pull_request][my-plain-hook][user][PR 1]: Processing webhook",
            ),
        ],
    )
    async def test_get_pr_flow_data_identifier_formats(
        self,
        controller: LogViewerController,
        tmp_path: Path,
        create_text_log_file: Callable[..., Path],
        identifier: str,
        log_line: str,
    ) -> None:
        """Resolves hook-prefix, pr-prefix, bare numeric PR, and plain hook_id identifiers."""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        create_text_log_file(log_dir, "webhook-server.log", [log_line])

        result = await controller.get_pr_flow_data(identifier)
        assert result["identifier"] == identifier

    async def test_get_pr_flow_data_not_found_and_internal_error(
        self, controller: LogViewerController, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Raises 404 when no entries match and 500 on unexpected errors."""
        (tmp_path / "logs").mkdir()
        with pytest.raises(HTTPException) as exc:
            await controller.get_pr_flow_data("hook-nonexistent")
        assert exc.value.status_code == 404

        async def _boom(*_args: object, **_kwargs: object) -> AsyncIterator[LogEntry]:
            raise RuntimeError("unexpected failure")
            yield  # pragma: no cover

        monkeypatch.setattr(controller, "_stream_log_entries", _boom)
        with pytest.raises(HTTPException) as exc:
            await controller.get_pr_flow_data("hook-x")
        assert exc.value.status_code == 500


class TestFastAPILogEndpointsAndLoggingSeparation:
    """FastAPI endpoint integration tests and infrastructure logging separation invariants."""

    def test_fastapi_get_logs_page(self) -> None:
        """GET /logs serves the HTML page from the singleton LogViewerController."""
        mock_instance = Mock()
        mock_instance.get_log_page = AsyncMock(
            return_value=HTMLResponse(content="<html><body>Log Viewer</body></html>")
        )
        mock_instance.shutdown = AsyncMock()
        mock_http_client = AsyncMock()
        mock_http_client.aclose = AsyncMock()

        async def _mock_wait(tasks: Any, timeout: Any = None, return_when: Any = None) -> tuple[set[Any], Any]:
            for task in tasks:
                task.cancel()
            return set(), tasks

        with (
            patch("webhook_server.app.get_log_viewer_controller", return_value=mock_instance),
            patch("webhook_server.app.httpx.AsyncClient", return_value=mock_http_client),
            patch("webhook_server.utils.app_utils.get_github_allowlist", new_callable=AsyncMock, return_value=[]),
            patch("webhook_server.utils.app_utils.get_cloudflare_allowlist", new_callable=AsyncMock, return_value=[]),
            patch("webhook_server.app.asyncio.wait", side_effect=_mock_wait),
            TestClient(FASTAPI_APP) as client,
        ):
            response = client.get("/logs")
            assert response.status_code == 200
            assert "Log Viewer" in response.text

    @pytest.mark.parametrize(
        ("hook_id", "steps"),
        [
            (
                "test-hook-123",
                [{"timestamp": "2025-07-31T12:00:00", "level": "STEP", "message": "Step 1", "step_number": 1}],
            ),
            ("test-hook-456", []),
        ],
    )
    def test_fastapi_get_workflow_steps_endpoint(self, hook_id: str, steps: list[dict[str, Any]]) -> None:
        """GET /logs/api/workflow-steps/{hook_id} delegates to LogViewerController."""
        payload = {"hook_id": hook_id, "steps": steps, "total_steps": len(steps), "timeline_html": "<div/>"}
        mock_instance = Mock()
        mock_instance.get_workflow_steps = AsyncMock(return_value=payload)
        mock_instance.shutdown = AsyncMock()
        mock_http_client = AsyncMock()
        mock_http_client.aclose = AsyncMock()

        with (
            patch("webhook_server.app.httpx.AsyncClient", return_value=mock_http_client),
            patch("webhook_server.app.get_log_viewer_controller", return_value=mock_instance),
            patch("webhook_server.app._log_viewer_controller_singleton", mock_instance),
        ):
            client = TestClient(FASTAPI_APP)
            response = client.get(f"/logs/api/workflow-steps/{hook_id}")

        assert response.status_code == 200
        assert response.json() == payload
        mock_instance.get_workflow_steps.assert_called_once_with(hook_id)

    @pytest.mark.parametrize(
        ("logger_name", "hook_id", "expected"),
        [
            ("mcp.server.streamable_http", None, True),
            ("logs_server.log", None, True),
            ("mcp_server.log", None, True),
            ("log_parser", None, True),
            ("mcp.server.streamable_http", "abc-123", False),
            ("GithubWebhook", None, False),
            ("GithubWebhook", "abc-123", False),
        ],
    )
    def test_is_infrastructure_noise(self, logger_name: str, hook_id: str | None, expected: bool) -> None:
        """Identifies unattributed infrastructure logger records as noise while preserving webhook logs."""
        entry = LogEntry(
            timestamp=datetime.datetime.now(tz=datetime.UTC),
            level="INFO",
            logger_name=logger_name,
            message="test message",
            hook_id=hook_id,
        )
        assert LogViewerController._is_infrastructure_noise(entry) is expected

    def test_log_viewer_controller_uses_dedicated_log_file(self) -> None:
        """get_log_viewer_controller configures a separate logger from logs-server-log-file."""
        with (
            patch("webhook_server.app._log_viewer_controller_singleton", None),
            patch("webhook_server.app.Config") as mock_config_cls,
            patch("webhook_server.app.get_logger_with_params") as mock_get_logger_params,
            patch("webhook_server.app.LogViewerController") as mock_controller_cls,
            patch("webhook_server.app.LOGGER"),
        ):
            mock_config_cls.return_value.get_value.side_effect = lambda value, return_on_none=None: (
                "logs_server.log" if value == "logs-server-log-file" else return_on_none
            )
            mock_logger = MagicMock()
            mock_get_logger_params.return_value = mock_logger

            get_log_viewer_controller()

            mock_get_logger_params.assert_called_with(log_file_name="logs_server.log")
            mock_controller_cls.assert_called_with(logger=mock_logger)

    @pytest.mark.asyncio
    async def test_mcp_logging_configuration_in_lifespan(self) -> None:
        """Lifespan routes MCP server logs to mcp-log-file and disables propagation."""
        mock_app = MagicMock()

        async def _mock_wait(tasks: Any, timeout: Any = None, return_when: Any = None) -> tuple[set[Any], Any]:
            for task in tasks:
                task.cancel()
            return set(), tasks

        with (
            patch("webhook_server.app.Config") as mock_config_cls,
            patch("webhook_server.app.MCP_SERVER_ENABLED", True),
            patch("webhook_server.app.logging.getLogger") as mock_get_logger,
            patch("webhook_server.app.get_logger_with_params") as mock_get_logger_params,
            patch("webhook_server.app.get_github_allowlist", new_callable=AsyncMock),
            patch("webhook_server.app.get_cloudflare_allowlist", new_callable=AsyncMock),
            patch("webhook_server.app.httpx.AsyncClient") as mock_client_cls,
            patch("webhook_server.app.LOGGER"),
            patch("webhook_server.app.asyncio.wait", side_effect=_mock_wait),
        ):
            mock_config_cls.return_value.root_data = {"mcp-log-file": "mcp_server.log", "verify-github-ips": False}
            mock_client_cls.return_value.aclose = AsyncMock()

            mcp_logger = MagicMock()
            mcp_logger.filters = []
            mock_get_logger.return_value = mcp_logger

            mcp_handler = MagicMock()
            mcp_file_logger = MagicMock(handlers=[mcp_handler], name="mcp_logger")
            mock_get_logger_params.return_value = mcp_file_logger

            async with lifespan(mock_app):
                pass

            mock_get_logger_params.assert_any_call(log_file_name="mcp_server.log")
            mcp_logger.addHandler.assert_called_with(mcp_handler)
            assert mcp_logger.propagate is False
