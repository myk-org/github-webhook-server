"""Tests for webhook_server/utils/context.py."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any
from unittest.mock import patch

import pytest

from webhook_server.utils.context import (
    WebhookContext,
    _format_duration,
    clear_context,
    create_context,
    get_context,
)


@pytest.fixture
def mock_datetime() -> Iterator[datetime]:
    """Mock datetime.now(UTC) for deterministic tests."""
    base_time = datetime(2024, 1, 15, 10, 30, 0, tzinfo=UTC)

    def mock_now(tz: tzinfo | None = None) -> datetime:
        if tz == UTC:
            return base_time
        return datetime.now(tz)

    with patch("webhook_server.utils.context.datetime") as mock_dt:
        mock_dt.now = mock_now
        mock_dt.side_effect = lambda *args, **kwargs: datetime(*args, **kwargs)
        yield base_time


@pytest.fixture(autouse=True)
def cleanup_context() -> Iterator[None]:
    """Clean up context after each test."""
    yield
    clear_context()


def _make_ctx(**overrides: Any) -> WebhookContext:
    defaults: dict[str, Any] = {
        "hook_id": "hook-1",
        "event_type": "pull_request",
        "repository": "owner/repo",
        "repository_full_name": "owner/repo",
    }
    defaults.update(overrides)
    return WebhookContext(**defaults)


class TestWebhookContext:
    """Tests for WebhookContext lifecycle, serialization, filtering, and summaries."""

    def test_initialization_full_and_minimal(self, mock_datetime: datetime) -> None:
        """Test WebhookContext initialization with full and minimal parameters."""
        full = _make_ctx(
            hook_id="test-hook-123",
            action="opened",
            sender="testuser",
            pr_number=42,
            pr_title="Test PR",
            pr_author="prauthor",
            api_user="api-bot",
            token_spend=10,
            initial_rate_limit=5000,
            final_rate_limit=4990,
        )
        assert full.hook_id == "test-hook-123"
        assert full.action == "opened"
        assert full.sender == "testuser"
        assert full.pr_number == 42
        assert full.pr_title == "Test PR"
        assert full.pr_author == "prauthor"
        assert full.api_user == "api-bot"
        assert full.started_at == mock_datetime
        assert full.completed_at is None
        assert full.workflow_steps == {}
        assert full._step_start_times == {}
        assert (full.token_spend, full.initial_rate_limit, full.final_rate_limit) == (10, 5000, 4990)
        assert full.success is True
        assert full.error is None

        minimal = _make_ctx(hook_id="test-hook-456", event_type="check_run")
        assert minimal.action is None
        assert minimal.sender is None
        assert minimal.pr_number is None
        assert minimal.api_user == ""
        assert minimal.started_at == mock_datetime
        assert minimal.success is True

    def test_start_and_complete_step_lifecycle(self, mock_datetime: datetime) -> None:
        """Test start_step and complete_step with metadata, duration calculation, and unstarted edge case."""
        ctx = _make_ctx()
        ctx.start_step("assign_reviewers")
        assert ctx.workflow_steps["assign_reviewers"] == {
            "timestamp": mock_datetime.isoformat(),
            "status": "started",
            "error": None,
        }

        with patch("webhook_server.utils.context.datetime") as mock_dt:
            mock_dt.now.return_value = mock_datetime
            ctx.start_step("build_container", branch="main")
            mock_dt.now.return_value = mock_datetime + timedelta(seconds=2, microseconds=500000)
            ctx.complete_step("build_container", image_tag="v1.2.3", size_mb=150)

        step = ctx.workflow_steps["build_container"]
        assert step["status"] == "completed"
        assert step["duration_ms"] == 2500
        assert step["branch"] == "main"
        assert step["image_tag"] == "v1.2.3"
        assert step["size_mb"] == 150

        # Completing an unstarted step records duration_ms=None
        ctx.complete_step("never_started", result="ok")
        assert ctx.workflow_steps["never_started"]["status"] == "completed"
        assert ctx.workflow_steps["never_started"]["duration_ms"] is None
        assert ctx.workflow_steps["never_started"]["result"] == "ok"

    def test_fail_step_started_and_unstarted(self, mock_datetime: datetime) -> None:
        """Test fail_step sets step-level and top-level error data and marks success=False."""
        ctx = _make_ctx()
        with patch("webhook_server.utils.context.datetime") as mock_dt:
            mock_dt.now.return_value = mock_datetime
            ctx.start_step("run_tests")
            mock_dt.now.return_value = mock_datetime + timedelta(seconds=1, microseconds=500000)
            ctx.fail_step(
                "run_tests",
                exception=ValueError("Test failed"),
                traceback_str="Traceback...",
                failed_test="test_auth",
            )

        step = ctx.workflow_steps["run_tests"]
        assert step["status"] == "failed"
        assert step["duration_ms"] == 1500
        assert step["error"] == {"type": "ValueError", "message": "Test failed", "traceback": "Traceback..."}
        assert step["failed_test"] == "test_auth"
        assert ctx.error == step["error"]
        assert ctx.success is False

        # Failing an unstarted step still records error with duration_ms=None
        ctx2 = _make_ctx()
        ctx2.fail_step("never_started", exception=RuntimeError("Missing key"), traceback_str="TB")
        assert ctx2.workflow_steps["never_started"]["duration_ms"] is None
        assert ctx2.workflow_steps["never_started"]["error"]["type"] == "RuntimeError"
        assert ctx2.success is False

    def test_to_dict_completed_with_and_without_pr_and_error(self, mock_datetime: datetime) -> None:
        """Test to_dict serialization for completed PR context, incomplete context, and failed context."""
        ctx = _make_ctx(
            hook_id="hook-8",
            repository="repo",
            repository_full_name="owner/repo",
            action="opened",
            sender="testuser",
            pr_number=123,
            pr_title="Add feature",
            pr_author="contributor",
            api_user="bot-user",
            token_spend=15,
            initial_rate_limit=5000,
            final_rate_limit=4985,
        )
        ctx.start_step("test_step")
        ctx.complete_step("test_step", result="success")
        ctx.completed_at = mock_datetime + timedelta(seconds=5)

        data = ctx.to_dict()
        assert data["hook_id"] == "hook-8"
        assert data["repository"] == "repo"
        assert data["repository_full_name"] == "owner/repo"
        assert data["api_user"] == "bot-user"
        assert data["pr"] == {"number": 123, "title": "Add feature", "author": "contributor"}
        assert data["timing"] == {
            "started_at": mock_datetime.isoformat(),
            "completed_at": ctx.completed_at.isoformat(),
            "duration_ms": 5000,
        }
        assert (data["token_spend"], data["initial_rate_limit"], data["final_rate_limit"]) == (15, 5000, 4985)
        assert data["level"] == "COMPLETED"
        assert data["status"] == "success"
        assert data["success"] is True
        assert data["error"] is None
        assert data["summary"] is not None
        assert data["summary"].startswith("[SUCCESS] Webhook completed PR#123 [5s, tokens:15 (bot-user)] steps=[")

        # Incomplete context without PR
        incomplete = _make_ctx(event_type="check_run").to_dict()
        assert incomplete["pr"] is None
        assert incomplete["timing"]["completed_at"] is None
        assert incomplete["timing"]["duration_ms"] is None
        assert incomplete["summary"] is None

        # Failed context
        failed_ctx = _make_ctx()
        failed_ctx.fail_step("failed_step", exception=ValueError("boom"), traceback_str="TB")
        failed = failed_ctx.to_dict()
        assert failed["status"] == "failed"
        assert failed["success"] is False
        assert failed["error"]["type"] == "ValueError"

    def test_derive_level_always_completed(self) -> None:
        """_derive_level always returns COMPLETED regardless of step or context failure state."""
        ctx = _make_ctx()
        assert ctx._derive_level() == "COMPLETED"
        ctx.workflow_steps["s1"] = {"status": "failed"}
        assert ctx._derive_level() == "COMPLETED"
        ctx.success = False
        assert ctx._derive_level() == "COMPLETED"
        ctx.workflow_steps["s2"] = {"status": "completed", "can_merge": False}
        assert ctx._derive_level() == "COMPLETED"

    @pytest.mark.parametrize(
        ("success", "steps", "expected"),
        [
            pytest.param(True, {}, "success", id="no-steps"),
            pytest.param(
                True,
                {"s1": {"status": "completed", "can_merge": True}, "s2": {"status": "completed", "success": True}},
                "success",
                id="all-ok",
            ),
            pytest.param(False, {}, "failed", id="overall-failed"),
            pytest.param(
                True,
                {"good": {"status": "completed", "success": True}, "bad": {"status": "failed"}},
                "partial",
                id="step-failed",
            ),
            pytest.param(
                True, {"merge_check": {"status": "completed", "can_merge": False}}, "partial", id="can-merge-false"
            ),
            pytest.param(
                True,
                {"step": {"status": "completed", "error": "something went wrong"}},
                "partial",
                id="completed-with-error",
            ),
        ],
    )
    def test_derive_status(
        self,
        success: bool,
        steps: dict[str, dict[str, Any]],
        expected: str,
    ) -> None:
        """Test _derive_status across success, partial, and failed states."""
        ctx = _make_ctx()
        ctx.success = success
        ctx.workflow_steps = steps
        assert ctx._derive_status() == expected

    @pytest.mark.parametrize(
        ("kwargs", "expected_values", "expected_absent"),
        [
            pytest.param({"can_merge": True, "reason": "ok"}, {"can_merge": True}, ["reason"], id="can-merge-true"),
            pytest.param(
                {"can_merge": False, "reason": "missing approver"},
                {"can_merge": False, "reason": "missing approver"},
                [],
                id="can-merge-false",
            ),
            pytest.param({"success": True, "reason": "ok"}, {"success": True}, ["reason"], id="success-true"),
            pytest.param(
                {"success": False, "reason": "bad"},
                {"success": False, "reason": "bad"},
                [],
                id="success-false",
            ),
            pytest.param(
                {
                    "verbose_fields": ["build_log", "debug_info"],
                    "success": True,
                    "build_log": "log",
                    "debug_info": "dbg",
                    "image_tag": "v1",
                },
                {"success": True, "image_tag": "v1"},
                ["build_log", "debug_info"],
                id="custom-verbose-filtered-on-success",
            ),
            pytest.param(
                {
                    "verbose_fields": ["build_log", "debug_info"],
                    "success": False,
                    "build_log": "err",
                    "debug_info": "tb",
                    "image_tag": "v1",
                },
                {"success": False, "image_tag": "v1", "build_log": "err", "debug_info": "tb"},
                [],
                id="custom-verbose-kept-on-failure",
            ),
            pytest.param(
                {"build_success": True, "reason": "ok"},
                {"build_success": True},
                ["reason"],
                id="suffix-success-true",
            ),
            pytest.param(
                {"build_failed": False, "reason": "ok"},
                {"build_failed": False},
                ["reason"],
                id="suffix-failed-false",
            ),
            pytest.param(
                {"build_success": False, "reason": "fail"},
                {"build_success": False, "reason": "fail"},
                [],
                id="suffix-success-false",
            ),
            pytest.param(
                {"build_failed": True, "reason": "fail"},
                {"build_failed": True, "reason": "fail"},
                [],
                id="suffix-failed-true",
            ),
            pytest.param(
                {"count": 5, "reason": "processed"},
                {"count": 5},
                ["reason"],
                id="default-success-no-indicators",
            ),
            pytest.param(
                {"verbose_fields": [], "can_merge": True, "reason": "kept"},
                {"can_merge": True, "reason": "kept"},
                [],
                id="empty-verbose-fields-no-filter",
            ),
            pytest.param(
                {
                    "verbose_fields": ["reason", "details", "debug"],
                    "can_merge": True,
                    "reason": "ok",
                    "details": "d",
                    "debug": "x",
                    "count": 10,
                },
                {"can_merge": True, "count": 10},
                ["reason", "details", "debug"],
                id="multi-verbose-filtered",
            ),
            pytest.param(
                {"can_merge": True, "error": "boom", "reason": "kept"},
                {"can_merge": True, "error": "boom", "reason": "kept"},
                [],
                id="error-overrides-can-merge",
            ),
        ],
    )
    def test_complete_step_smart_filtering(
        self,
        kwargs: dict[str, Any],
        expected_values: dict[str, Any],
        expected_absent: list[str],
    ) -> None:
        """Test complete_step filters verbose fields on success and preserves exact values on failure."""
        ctx = _make_ctx()
        ctx.start_step("step")
        ctx.complete_step("step", **kwargs)
        step = ctx.workflow_steps["step"]
        for key, expected_val in expected_values.items():
            assert step[key] == expected_val
        for key in expected_absent:
            assert key not in step

    def test_build_summary_variants(self) -> None:
        """Test _build_summary formatting across PR/non-PR, failed steps, missing duration, api_user, and notes."""
        start = datetime(2024, 1, 15, 10, 0, 0, tzinfo=UTC)

        # Without completed_at -> None
        assert _make_ctx()._build_summary() is None

        # With PR, token spend, api_user, and multiple steps
        with patch("webhook_server.utils.context.datetime") as mock_dt:
            mock_dt.now.return_value = start
            ctx = _make_ctx(pr_number=968, token_spend=4, api_user="myakove-bot")
            ctx.start_step("webhook_routing")
            mock_dt.now.return_value = start + timedelta(seconds=2, microseconds=547000)
            ctx.complete_step("webhook_routing")
            ctx.start_step("push_handler")
            ctx.complete_step("push_handler")
        ctx.completed_at = start + timedelta(seconds=7, microseconds=712000)
        summary = ctx._build_summary()
        assert summary is not None
        assert summary.startswith("[SUCCESS] Webhook completed PR#968 [7s712ms, tokens:4 (myakove-bot)] steps=[")
        assert "webhook_routing:completed(2s547ms)" in summary
        assert "push_handler:completed(0ms)" in summary

        # Without PR, with api_user and note
        no_pr = _make_ctx(event_type="ping", token_spend=4, api_user="deadlock1bot")
        no_pr.started_at = start
        no_pr.completed_at = start + timedelta(seconds=3)
        no_pr.add_note("Skipped without API calls: ping")
        no_pr_summary = no_pr._build_summary()
        assert no_pr_summary is not None
        assert "PR#" not in no_pr_summary
        assert "deadlock1bot" in no_pr_summary
        assert "steps=[no steps recorded]" in no_pr_summary
        assert "Skipped without API calls: ping" in no_pr_summary
        assert no_pr.to_dict()["note"] == "Skipped without API calls: ping"

        # Without PR or token spend, with step missing duration_ms
        no_dur = _make_ctx(event_type="check_run")
        no_dur.started_at = start
        no_dur.completed_at = start + timedelta(seconds=1)
        no_dur.workflow_steps["test_step"] = {"status": "completed", "duration_ms": None}
        no_dur_summary = no_dur._build_summary()
        assert no_dur_summary is not None
        assert "tokens:" not in no_dur_summary
        assert "test_step:completed" in no_dur_summary
        assert "test_step:completed(" not in no_dur_summary

        # Failed step summary
        with patch("webhook_server.utils.context.datetime") as mock_dt:
            mock_dt.now.return_value = start
            failed = _make_ctx(pr_number=123)
            failed.start_step("build_container")
            mock_dt.now.return_value = start + timedelta(seconds=5)
            failed.fail_step("build_container", exception=RuntimeError("Build failed"), traceback_str="TB")
        failed.completed_at = start + timedelta(seconds=5)
        failed_summary = failed._build_summary()
        assert failed_summary is not None
        assert failed_summary.startswith("[FAILED] Webhook completed PR#123 [5s] steps=[")
        assert "build_container:failed(5s)" in failed_summary


class TestContextManagement:
    """Tests for module-level ContextVar helpers and multi-step sequences."""

    def test_create_get_replace_and_clear_context(self, mock_datetime: datetime) -> None:
        """Test create_context, get_context, replacement isolation, and clear_context."""
        assert get_context() is None

        ctx1 = create_context(
            hook_id="delivery-123",
            event_type="pull_request",
            repository="myorg/myrepo",
            repository_full_name="myorg/myrepo",
            action="synchronize",
            sender="devuser",
            api_user="github-bot",
        )
        assert get_context() is ctx1
        assert ctx1.started_at == mock_datetime
        assert ctx1.api_user == "github-bot"

        ctx2 = create_context(
            hook_id="delivery-456",
            event_type="check_run",
            repository="org/project",
            repository_full_name="org/project",
        )
        assert get_context() is ctx2
        assert ctx2 is not ctx1
        assert ctx2.action is None
        assert ctx2.api_user == ""

        clear_context()
        assert get_context() is None

    def test_multi_step_workflow_sequence_success_and_failure(self) -> None:
        """Test multi-step sequences tracking durations and failure propagation."""
        base = datetime(2024, 1, 15, 10, 0, 0, tzinfo=UTC)
        ctx = create_context(
            hook_id="workflow-1",
            event_type="pull_request",
            repository="owner/repo",
            repository_full_name="owner/repo",
            action="opened",
        )
        with patch("webhook_server.utils.context.datetime") as mock_dt:
            mock_dt.now.return_value = base
            ctx.start_step("clone_repository", branch="main")
            mock_dt.now.return_value = base + timedelta(seconds=5)
            ctx.complete_step("clone_repository", commit_sha="abc123")
            ctx.start_step("run_tests")
            mock_dt.now.return_value = base + timedelta(seconds=15)
            ctx.fail_step("run_tests", exception=AssertionError("fail"), traceback_str="TB")

        assert ctx.workflow_steps["clone_repository"]["status"] == "completed"
        assert ctx.workflow_steps["clone_repository"]["duration_ms"] == 5000
        assert ctx.workflow_steps["run_tests"]["status"] == "failed"
        assert ctx.workflow_steps["run_tests"]["duration_ms"] == 10000
        assert ctx.success is False
        assert ctx.error is not None
        assert ctx.error["type"] == "AssertionError"


@pytest.mark.parametrize(
    ("duration_ms", "expected"),
    [
        pytest.param(500, "500ms", id="ms"),
        pytest.param(2000, "2s", id="exact-seconds"),
        pytest.param(2500, "2s500ms", id="seconds-ms"),
        pytest.param(75000, "1m15s", id="minutes-seconds"),
        pytest.param(120000, "2m", id="exact-minutes"),
        pytest.param(3900000, "1h5m", id="hours-minutes"),
        pytest.param(7200000, "2h", id="exact-hours"),
    ],
)
def test_format_duration(duration_ms: int, expected: str) -> None:
    """Test _format_duration formatting across ms, s, m, and h ranges."""
    assert _format_duration(duration_ms) == expected
