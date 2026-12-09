import asyncio
import contextlib
import logging
import os
import threading
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest
from github import GithubException
from github.CheckRun import CheckRun
from github.CommitStatus import CommitStatus
from starlette.datastructures import Headers

from webhook_server.libs.github_api import GithubWebhook
from webhook_server.libs.handlers.check_run_handler import CheckRunHandler
from webhook_server.utils.constants import (
    AUTOMERGE_LABEL_STR,
    BUILD_CONTAINER_STR,
    CAN_BE_MERGED_STR,
    CHERRY_PICKED_LABEL,
    CONVENTIONAL_TITLE_STR,
    FAILURE_STR,
    IN_PROGRESS_STR,
    MANUAL_MERGE_CHECK_RUN_EXTERNAL_ID,
    PRE_COMMIT_STR,
    PYTHON_MODULE_INSTALL_STR,
    QUEUED_STR,
    SUCCESS_STR,
    TOX_STR,
    VERIFIED_LABEL_STR,
)
from webhook_server.utils.helpers import TokenProbe


async def _inline_to_thread(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run a to_thread target inline so mocks never reach a real worker thread."""
    return fn(*args, **kwargs)


def _make_check_run(
    name: str,
    conclusion: str | None = SUCCESS_STR,
    *,
    status: str = "completed",
    app_id: int = 12345,
    run_id: int = 1,
) -> Mock:
    run = Mock(spec=CheckRun)
    run.name = name
    run.conclusion = conclusion
    run.status = status
    run.app = Mock(id=app_id)
    run.id = run_id
    return run


class TestCheckRunHandler:
    """Test suite for CheckRunHandler class."""

    @pytest.fixture
    def mock_github_webhook(self, tmp_path: Path) -> Mock:
        mock_webhook = Mock()
        mock_webhook.config = Mock()
        mock_webhook.config.data_dir = str(tmp_path)
        mock_webhook.config.get_value.return_value = "test-webhook-secret"
        mock_webhook.hook_data = {}
        mock_webhook.logger = Mock()
        mock_webhook.log_prefix = "[TEST]"
        mock_webhook.repository = Mock()
        mock_webhook.repository_full_name = "test-org/test-repo"
        mock_webhook.repository_by_github_app = Mock()
        mock_webhook.last_commit = Mock()
        mock_webhook.last_commit.sha = "test-sha"
        mock_webhook.tox = True
        mock_webhook.pre_commit = True
        mock_webhook.verified_job = True
        mock_webhook.build_and_push_container = True
        mock_webhook.pypi = {"token": "test-token"}
        mock_webhook.conventional_title = "feat,fix"
        mock_webhook.token = "test-token"
        mock_webhook.container_repository_username = "test-user"
        mock_webhook.container_repository_password = "test-pass"  # pragma: allowlist secret
        mock_webhook.ctx = None
        mock_webhook.custom_check_runs = []
        mock_webhook.security_suspicious_paths = []
        mock_webhook.security_committer_identity_check = False
        mock_webhook.security_mandatory = False
        mock_webhook.github_app_id = "12345"
        return mock_webhook

    @pytest.fixture
    def check_run_handler(self, mock_github_webhook: Mock) -> CheckRunHandler:
        return CheckRunHandler(mock_github_webhook)

    @pytest.fixture
    def mock_pull_request(self) -> Mock:
        mock_pr = Mock()
        mock_pr.base.ref = "main"
        return mock_pr

    @staticmethod
    def _configure_automerge(check_run_handler: CheckRunHandler, mock_pull_request: Mock) -> None:
        check_run_handler.hook_data = {
            "action": "completed",
            "check_run": {"name": CAN_BE_MERGED_STR, "status": "completed", "conclusion": SUCCESS_STR},
        }
        mock_pull_request.number = 42
        mock_pull_request.merged = False
        mock_pull_request.head.ref = "feature-branch"
        mock_pull_request.base.ref = "main"
        mock_pull_request.merge.return_value.merged = True
        mock_pull_request.get_issue_comments.return_value = []
        check_run_handler.labels_handler = Mock()
        check_run_handler.labels_handler.label_exists_in_pull_request = AsyncMock(return_value=True)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("hook_data", "expected"),
        [
            (
                {
                    "action": "completed",
                    "check_run": {"name": "test-check", "status": "completed", "conclusion": "success"},
                },
                True,
            ),
            (
                {"action": "created", "check_run": {"name": "test-check", "status": "in_progress", "conclusion": None}},
                False,
            ),
            (
                {
                    "action": "completed",
                    "check_run": {"name": CAN_BE_MERGED_STR, "status": "completed", "conclusion": "success"},
                },
                False,
            ),
        ],
    )
    async def test_process_pull_request_check_run_webhook_data_routing(
        self, check_run_handler: CheckRunHandler, hook_data: dict[str, Any], expected: bool
    ) -> None:
        check_run_handler.hook_data = hook_data
        assert await check_run_handler.process_pull_request_check_run_webhook_data() is expected

    @pytest.mark.asyncio
    async def test_automerge_success(self, check_run_handler: CheckRunHandler, mock_pull_request: Mock) -> None:
        self._configure_automerge(check_run_handler, mock_pull_request)
        with patch("asyncio.to_thread", side_effect=_inline_to_thread):
            result = await check_run_handler.process_pull_request_check_run_webhook_data(pull_request=mock_pull_request)

        assert result is False
        check_run_handler.labels_handler.label_exists_in_pull_request.assert_awaited_once_with(
            label=AUTOMERGE_LABEL_STR, pull_request=mock_pull_request
        )
        mock_pull_request.update.assert_called_once_with()
        mock_pull_request.merge.assert_called_once_with(merge_method="squash")
        mock_pull_request.create_issue_comment.assert_called_once_with(
            "Successfully merged `feature-branch` into `main` ✅"
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("refresh_sets_merged", [False, True])
    async def test_automerge_skips_when_already_merged(
        self, check_run_handler: CheckRunHandler, mock_pull_request: Mock, refresh_sets_merged: bool
    ) -> None:
        """Auto-merge refreshes via update() before checking merged, and skips merge+comment when merged."""
        self._configure_automerge(check_run_handler, mock_pull_request)
        if refresh_sets_merged:
            mock_pull_request.merged = False
            mock_pull_request.update.side_effect = lambda: setattr(mock_pull_request, "merged", True)
        else:
            mock_pull_request.merged = True

        with patch("asyncio.to_thread", side_effect=_inline_to_thread):
            result = await check_run_handler.process_pull_request_check_run_webhook_data(pull_request=mock_pull_request)

        assert result is False
        mock_pull_request.update.assert_called_once_with()
        mock_pull_request.merge.assert_not_called()
        mock_pull_request.create_issue_comment.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("comment_raises", [False, True])
    async def test_automerge_not_completed_posts_comment(
        self, check_run_handler: CheckRunHandler, mock_pull_request: Mock, comment_raises: bool
    ) -> None:
        self._configure_automerge(check_run_handler, mock_pull_request)
        mock_pull_request.merge.return_value.merged = False
        if comment_raises:
            mock_pull_request.create_issue_comment.side_effect = RuntimeError("comment API error")

        with patch("asyncio.to_thread", side_effect=_inline_to_thread):
            result = await check_run_handler.process_pull_request_check_run_webhook_data(pull_request=mock_pull_request)

        assert result is False
        mock_pull_request.merge.assert_called_once_with(merge_method="squash")
        mock_pull_request.create_issue_comment.assert_called_once_with(
            "GitHub reported that auto-merge did not complete — "
            "check the pull request state and re-run `/check-can-merge` or merge manually."
        )
        check_run_handler.logger.warning.assert_called_once()
        assert check_run_handler.logger.exception.call_count == (1 if comment_raises else 0)

    @pytest.mark.asyncio
    async def test_automerge_deduplicates_comment_and_short_circuits_iterator(
        self, check_run_handler: CheckRunHandler, mock_pull_request: Mock
    ) -> None:
        self._configure_automerge(check_run_handler, mock_pull_request)
        consumed = 0

        def _comments() -> Iterator[Mock]:
            nonlocal consumed
            consumed += 1
            yield Mock(body="Successfully merged `feature-branch` into `main` ✅")
            consumed += 1
            raise AssertionError("iterator was not short-circuited")

        mock_pull_request.get_issue_comments.return_value = _comments()

        with patch("asyncio.to_thread", side_effect=_inline_to_thread):
            result = await check_run_handler.process_pull_request_check_run_webhook_data(pull_request=mock_pull_request)

        assert result is False
        assert consumed == 1
        mock_pull_request.merge.assert_called_once_with(merge_method="squash")
        mock_pull_request.create_issue_comment.assert_not_called()

    @pytest.mark.asyncio
    async def test_automerge_comment_failure_still_returns_false(
        self, check_run_handler: CheckRunHandler, mock_pull_request: Mock
    ) -> None:
        self._configure_automerge(check_run_handler, mock_pull_request)
        mock_pull_request.create_issue_comment.side_effect = RuntimeError("comment API error")

        with patch("asyncio.to_thread", side_effect=_inline_to_thread):
            result = await check_run_handler.process_pull_request_check_run_webhook_data(pull_request=mock_pull_request)

        assert result is False
        mock_pull_request.merge.assert_called_once_with(merge_method="squash")
        mock_pull_request.create_issue_comment.assert_called_once_with(
            "Successfully merged `feature-branch` into `main` ✅"
        )
        check_run_handler.logger.exception.assert_called_once()

    @pytest.mark.asyncio
    async def test_automerge_merge_exception_returns_true_and_releases_lock(
        self, check_run_handler: CheckRunHandler, mock_pull_request: Mock
    ) -> None:
        self._configure_automerge(check_run_handler, mock_pull_request)
        mock_pull_request.merge.side_effect = RuntimeError("merge API error")

        with patch("asyncio.to_thread", side_effect=_inline_to_thread):
            result = await check_run_handler.process_pull_request_check_run_webhook_data(pull_request=mock_pull_request)

        assert result is True
        mock_pull_request.create_issue_comment.assert_not_called()
        check_run_handler.logger.exception.assert_called_once()

        lock_path = check_run_handler._get_automerge_lock_path(pr_number=42)
        lock_fd = CheckRunHandler._acquire_automerge_lock(lock_path)
        try:
            assert isinstance(lock_fd, int)
        finally:
            if lock_fd is not None:
                CheckRunHandler._release_automerge_lock(lock_fd)

    @pytest.mark.asyncio
    async def test_automerge_skips_when_lock_held(
        self, check_run_handler: CheckRunHandler, mock_pull_request: Mock
    ) -> None:
        self._configure_automerge(check_run_handler, mock_pull_request)
        lock_path = check_run_handler._get_automerge_lock_path(pr_number=42)
        lock_fd = CheckRunHandler._acquire_automerge_lock(lock_path)
        assert isinstance(lock_fd, int)
        try:
            with patch("asyncio.to_thread", side_effect=_inline_to_thread):
                result = await check_run_handler.process_pull_request_check_run_webhook_data(
                    pull_request=mock_pull_request
                )
        finally:
            CheckRunHandler._release_automerge_lock(lock_fd)

        assert result is False
        mock_pull_request.update.assert_not_called()
        mock_pull_request.merge.assert_not_called()
        mock_pull_request.create_issue_comment.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("hazard", ["fifo", "symlink_file", "symlink_dir"])
    async def test_automerge_rejects_unsafe_lock_paths(
        self, check_run_handler: CheckRunHandler, mock_pull_request: Mock, tmp_path: Path, hazard: str
    ) -> None:
        self._configure_automerge(check_run_handler, mock_pull_request)
        if hazard == "fifo":
            lock_path = Path(check_run_handler._get_automerge_lock_path(pr_number=42))
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            os.mkfifo(lock_path)
        elif hazard == "symlink_file":
            lock_path = Path(check_run_handler._get_automerge_lock_path(pr_number=42))
            target_file = tmp_path / "target.txt"
            target_file.write_text("target", encoding="utf-8")
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            lock_path.symlink_to(target_file)
        else:
            other_dir = tmp_path / "other-dir"
            other_dir.mkdir()
            (tmp_path / "logs").mkdir(exist_ok=True)
            (tmp_path / "logs" / ".automerge-locks").symlink_to(other_dir)

        with patch("asyncio.to_thread", side_effect=_inline_to_thread):
            result = await check_run_handler.process_pull_request_check_run_webhook_data(pull_request=mock_pull_request)

        assert result is False
        check_run_handler.logger.exception.assert_called_once()
        mock_pull_request.merge.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method_name", "check_name", "output", "expected_kwargs"),
        [
            (
                "set_check_queued",
                VERIFIED_LABEL_STR,
                None,
                {"check_run": VERIFIED_LABEL_STR, "status": QUEUED_STR, "output": None},
            ),
            (
                "set_check_queued",
                CAN_BE_MERGED_STR,
                {"title": "Merge", "summary": "S"},
                {"check_run": CAN_BE_MERGED_STR, "status": QUEUED_STR, "output": {"title": "Merge", "summary": "S"}},
            ),
            ("set_check_queued", TOX_STR, None, {"check_run": TOX_STR, "status": QUEUED_STR, "output": None}),
            (
                "set_check_queued",
                PRE_COMMIT_STR,
                None,
                {"check_run": PRE_COMMIT_STR, "status": QUEUED_STR, "output": None},
            ),
            (
                "set_check_queued",
                BUILD_CONTAINER_STR,
                None,
                {"check_run": BUILD_CONTAINER_STR, "status": QUEUED_STR, "output": None},
            ),
            (
                "set_check_queued",
                PYTHON_MODULE_INSTALL_STR,
                None,
                {"check_run": PYTHON_MODULE_INSTALL_STR, "status": QUEUED_STR, "output": None},
            ),
            (
                "set_check_queued",
                CONVENTIONAL_TITLE_STR,
                None,
                {"check_run": CONVENTIONAL_TITLE_STR, "status": QUEUED_STR, "output": None},
            ),
            ("set_check_in_progress", TOX_STR, None, {"check_run": TOX_STR, "status": IN_PROGRESS_STR}),
            (
                "set_check_in_progress",
                CHERRY_PICKED_LABEL,
                None,
                {"check_run": CHERRY_PICKED_LABEL, "status": IN_PROGRESS_STR},
            ),
            (
                "set_check_success",
                VERIFIED_LABEL_STR,
                None,
                {"check_run": VERIFIED_LABEL_STR, "conclusion": SUCCESS_STR, "output": None},
            ),
            (
                "set_check_success",
                PRE_COMMIT_STR,
                {"title": "Pass", "summary": "S"},
                {"check_run": PRE_COMMIT_STR, "conclusion": SUCCESS_STR, "output": {"title": "Pass", "summary": "S"}},
            ),
            (
                "set_check_failure",
                CAN_BE_MERGED_STR,
                None,
                {"check_run": CAN_BE_MERGED_STR, "conclusion": FAILURE_STR, "output": None},
            ),
            (
                "set_check_failure",
                CHERRY_PICKED_LABEL,
                {"title": "Fail", "summary": "S"},
                {
                    "check_run": CHERRY_PICKED_LABEL,
                    "conclusion": FAILURE_STR,
                    "output": {"title": "Fail", "summary": "S"},
                },
            ),
        ],
    )
    async def test_set_check_wrappers(
        self,
        check_run_handler: CheckRunHandler,
        method_name: str,
        check_name: str,
        output: dict[str, str] | None,
        expected_kwargs: dict[str, Any],
    ) -> None:
        with patch.object(check_run_handler, "set_check_run_status", new=AsyncMock()) as mock_set_status:
            method = getattr(check_run_handler, method_name)
            if method_name == "set_check_in_progress":
                await method(name=check_name)
            elif output is not None:
                await method(name=check_name, output=output)
            else:
                await method(name=check_name)
            mock_set_status.assert_awaited_once_with(**expected_kwargs)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("status", "conclusion", "output", "expect_info"),
        [
            ("queued", "", None, False),
            ("", "success", None, True),
            ("queued", "", {"title": "Test", "summary": "Summary"}, False),
        ],
    )
    async def test_set_check_run_status_normal(
        self,
        check_run_handler: CheckRunHandler,
        status: str,
        conclusion: str,
        output: dict[str, str] | None,
        expect_info: bool,
    ) -> None:
        wh = check_run_handler.github_webhook
        wh.active_check_runs = {}
        with (
            patch("asyncio.to_thread", new=_inline_to_thread),
            patch.object(
                check_run_handler.github_webhook.repository_by_github_app, "create_check_run", return_value=Mock()
            ),
            patch.object(check_run_handler.github_webhook.logger, "info") as mock_info,
        ):
            await check_run_handler.set_check_run_status(
                check_run="test-check", status=status, conclusion=conclusion, output=output
            )
            assert mock_info.called is expect_info
        # Only a non-concluded created check run is tracked for later in-place edits
        assert (("test-sha", "test-check") in wh.active_check_runs) is (conclusion == "")

    @pytest.mark.asyncio
    async def test_set_check_run_status_inplace_lifecycle(self, check_run_handler: CheckRunHandler) -> None:
        """First non-concluded status creates and stores; later transitions edit in place and pop on conclusion."""
        wh = check_run_handler.github_webhook
        wh.active_check_runs = {}
        created = Mock()
        wh.repository_by_github_app.create_check_run = Mock(return_value=created)

        with patch("asyncio.to_thread", new=_inline_to_thread):
            assert await check_run_handler.set_check_run_status(check_run="tox", status=QUEUED_STR) is True
        wh.repository_by_github_app.create_check_run.assert_called_once_with(
            name="tox", head_sha="test-sha", status=QUEUED_STR
        )
        assert wh.active_check_runs[("test-sha", "tox")] is created

        with patch("asyncio.to_thread", new=_inline_to_thread):
            assert await check_run_handler.set_check_run_status(check_run="tox", status=IN_PROGRESS_STR) is True
            assert await check_run_handler.set_check_run_status(check_run="tox", conclusion=SUCCESS_STR) is True
        created.edit.assert_any_call(status=IN_PROGRESS_STR)
        assert created.edit.call_args.kwargs == {"conclusion": SUCCESS_STR, "status": "completed"}
        assert wh.repository_by_github_app.create_check_run.call_count == 1
        assert ("test-sha", "tox") not in wh.active_check_runs

        # After conclusion popped the run, a later fresh status creates a new check run
        fresh = Mock()
        wh.repository_by_github_app.create_check_run = Mock(return_value=fresh)
        with patch("asyncio.to_thread", new=_inline_to_thread):
            assert await check_run_handler.set_check_run_status(check_run="tox", status=QUEUED_STR) is True
        assert wh.active_check_runs[("test-sha", "tox")] is fresh
        fresh.edit.assert_not_called()

    @pytest.mark.asyncio
    async def test_overlapping_status_calls_serialize_via_check_run_lock(
        self, check_run_handler: CheckRunHandler
    ) -> None:
        """Two overlapping calls for the same (head_sha, check run) serialize via _check_run_locks:
        only one create_check_run is issued; the second caller edits that run in place."""
        wh = check_run_handler.github_webhook
        wh.active_check_runs = {}
        wh._check_run_locks = {}
        created = Mock()
        create_entered = asyncio.Event()
        create_gate = asyncio.Event()
        wh.repository_by_github_app.create_check_run = Mock(return_value=created)

        async def _gated_to_thread(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
            # Hold the first caller inside the lock while the second one arrives
            if fn is wh.repository_by_github_app.create_check_run:
                create_entered.set()
                await create_gate.wait()
            return fn(*args, **kwargs)

        with patch("asyncio.to_thread", new=_gated_to_thread):
            first = asyncio.create_task(check_run_handler.set_check_run_status(check_run="tox", status=QUEUED_STR))
            await create_entered.wait()
            # Without the lock, the second caller would also miss active_check_runs and create a duplicate
            second = asyncio.create_task(
                check_run_handler.set_check_run_status(check_run="tox", status=IN_PROGRESS_STR)
            )
            await asyncio.sleep(0)  # let the second call park on the per-run lock

            create_gate.set()
            assert await asyncio.gather(first, second) == [True, True]

        wh.repository_by_github_app.create_check_run.assert_called_once()
        assert created.edit.call_count == 1
        assert created.edit.call_args.kwargs["status"] == IN_PROGRESS_STR
        assert wh.active_check_runs == {("test-sha", "tox"): created}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("external_id", [MANUAL_MERGE_CHECK_RUN_EXTERNAL_ID, None], ids=["override", "none"])
    async def test_set_check_run_status_edit_external_id(
        self, check_run_handler: CheckRunHandler, external_id: str | None
    ) -> None:
        """In-place edit forwards an explicit external_id and never overwrites one with None."""
        wh = check_run_handler.github_webhook
        existing = Mock()
        wh.active_check_runs = {("test-sha", CAN_BE_MERGED_STR): existing}

        with patch("asyncio.to_thread", new=_inline_to_thread):
            assert await check_run_handler.set_check_success(name=CAN_BE_MERGED_STR, external_id=external_id) is True

        kwargs = existing.edit.call_args.kwargs
        assert kwargs["conclusion"] == SUCCESS_STR
        assert kwargs["status"] == "completed"
        assert "name" not in kwargs
        assert "head_sha" not in kwargs
        if external_id is None:
            assert "external_id" not in kwargs
        else:
            assert kwargs["external_id"] == external_id
        wh.repository_by_github_app.create_check_run.assert_not_called()
        assert ("test-sha", CAN_BE_MERGED_STR) not in wh.active_check_runs

    @pytest.mark.asyncio
    async def test_set_check_run_status_inplace_failure_fallback(self, check_run_handler: CheckRunHandler) -> None:
        """A rejected in-place edit retries with capped output and failure conclusion, then pops the run."""
        wh = check_run_handler.github_webhook
        existing = Mock(edit=Mock(side_effect=[RuntimeError("summary exceeds a maximum bytesize of 65535"), None]))
        wh.active_check_runs = {("test-sha", "tox"): existing}

        with patch("asyncio.to_thread", new=_inline_to_thread):
            result = await check_run_handler.set_check_run_status(
                check_run="tox",
                conclusion=FAILURE_STR,
                output={"title": "Tox", "summary": "reason", "text": "x" * 70000},
            )

        assert result is False
        assert existing.edit.call_count == 2
        retry_kwargs = existing.edit.call_args.kwargs
        assert retry_kwargs["conclusion"] == FAILURE_STR
        assert retry_kwargs["status"] == "completed"
        assert retry_kwargs["output"] == {"title": "Tox", "summary": "reason"}
        assert ("test-sha", "tox") not in wh.active_check_runs
        wh.repository_by_github_app.create_check_run.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("cancel_stage", ["first-call", "retry"], ids=["cancel-on-edit", "cancel-on-retry"])
    async def test_set_check_run_status_reraises_cancelled_error(
        self, check_run_handler: CheckRunHandler, cancel_stage: str
    ) -> None:
        """CancelledError from the edit or its failure fallback always propagates."""
        wh = check_run_handler.github_webhook
        existing = Mock()
        wh.active_check_runs = {("test-sha", "tox"): existing}
        if cancel_stage == "first-call":
            existing.edit = Mock(side_effect=asyncio.CancelledError)
        else:
            existing.edit = Mock(side_effect=[RuntimeError("rejected"), asyncio.CancelledError])

        with (
            patch("asyncio.to_thread", new=_inline_to_thread),
            pytest.raises(asyncio.CancelledError),
        ):
            await check_run_handler.set_check_run_status(
                check_run="tox", conclusion=FAILURE_STR, output={"title": "Tox"}
            )

    @pytest.mark.asyncio
    async def test_set_check_run_status_fallback_and_errors(self, check_run_handler: CheckRunHandler) -> None:
        """Rejected payload retries without text; double failure raises; external_id forwards on success."""
        attempts: list[dict[str, Any]] = []

        def _reject_first(*_args: object, **kwargs: Any) -> None:
            attempts.append(kwargs)
            if len(attempts) == 1:
                raise RuntimeError("summary exceeds a maximum bytesize of 65535")

        with (
            patch("asyncio.to_thread", new=_inline_to_thread),
            patch.object(
                check_run_handler.github_webhook.repository_by_github_app,
                "create_check_run",
                side_effect=_reject_first,
            ),
        ):
            await check_run_handler.set_check_run_status(
                check_run="tox",
                conclusion=FAILURE_STR,
                output={"title": "Tox", "summary": "reason", "text": "x" * 70000},
            )
        assert len(attempts) == 2
        assert attempts[1]["conclusion"] == FAILURE_STR
        assert attempts[1]["status"] == "completed"
        assert attempts[1]["output"] == {"title": "Tox", "summary": "reason"}
        assert "text" not in attempts[1]["output"]

        # Both attempts fail -> raises
        with (
            patch("asyncio.to_thread", new=_inline_to_thread),
            patch.object(
                check_run_handler.github_webhook.repository_by_github_app,
                "create_check_run",
                side_effect=RuntimeError("API is down"),
            ),
            patch.object(check_run_handler.logger, "exception") as mock_exception,
            pytest.raises(RuntimeError, match="API is down"),
        ):
            await check_run_handler.set_check_run_status(
                check_run="tox", conclusion=FAILURE_STR, output={"title": "Tox"}
            )
        assert mock_exception.call_count == 2

        # set_check_success fallback returns False
        check_run_handler.github_webhook.repository_by_github_app.create_check_run = Mock(
            side_effect=[RuntimeError("rejected"), None]
        )
        with patch("asyncio.to_thread", new=_inline_to_thread):
            assert await check_run_handler.set_check_success(name=CAN_BE_MERGED_STR) is False
        assert (
            check_run_handler.github_webhook.repository_by_github_app.create_check_run.call_args_list[1].kwargs[
                "conclusion"
            ]
            == FAILURE_STR
        )

        # set_check_success forwards external_id
        check_run_handler.github_webhook.repository_by_github_app.create_check_run = Mock(return_value=None)
        with patch("asyncio.to_thread", new=_inline_to_thread):
            assert (
                await check_run_handler.set_check_success(
                    name=CAN_BE_MERGED_STR, external_id=MANUAL_MERGE_CHECK_RUN_EXTERNAL_ID
                )
                is True
            )
        kwargs = check_run_handler.github_webhook.repository_by_github_app.create_check_run.call_args.kwargs
        assert kwargs["external_id"] == MANUAL_MERGE_CHECK_RUN_EXTERNAL_ID
        assert kwargs["conclusion"] == SUCCESS_STR

    def test_get_check_run_text_normal_truncation_and_budget(self, check_run_handler: CheckRunHandler) -> None:
        """Covers normal formatting, UTF-8 byte cap, tail retention, huge-line cap, gap markers, and budget fill."""
        assert check_run_handler.get_check_run_text("Error message", "Output message") == (
            "```\nError message\n\nOutput message\n```"
        )

        # Multi-byte UTF-8 truncation keeps tail + closing fence <= 65535 bytes
        long_out = ("tox: OK \u2714 / FAIL \u2716\n" * 5000) + "FAILED test_x.py::test_y\n"
        result = check_run_handler.get_check_run_text("Error line", long_out)
        assert len(result.encode("utf-8")) <= 65535
        assert result.startswith("```\n") and result.endswith("\n```")
        assert "FAILED test_x.py::test_y" in result and "bytes omitted" in result

        # Tail over head without pytest section headers
        tail_out = "SETUP-NOISE\n" + "\n".join(f"PASSED test_{i}" for i in range(6000)) + "\nREAL-FAILURE-REASON\n"
        tail_res = check_run_handler.get_check_run_text("", tail_out)
        assert "REAL-FAILURE-REASON" in tail_res
        assert "bytes omitted from the middle" in tail_res or "bytes omitted before" in tail_res
        assert len(tail_res.encode("utf-8")) <= 65535

        # Single 70k line collapsed in place
        huge_line = check_run_handler.get_check_run_text("", "SETUP\n" + ("x" * 70_000) + "\nREAL-FAILURE-REASON\n")
        assert "[line 70000 chars]" in huge_line and "REAL-FAILURE-REASON" in huge_line
        assert len(huge_line.encode("utf-8")) <= 65535

        # Head and middle gaps marked separately
        gapped = (
            "\n".join(f"PASSED test_{i}" for i in range(3000))
            + "\n==================== FAILURES ====================\n"
            + "\n".join(f"failure detail {i} " + "z" * 60 for i in range(3000))
            + "\n"
            + "\n".join(f"COVERAGE {i}" for i in range(2000))
            + "\nVERDICT\n"
        )
        gapped_res = check_run_handler.get_check_run_text("", gapped)
        assert "bytes omitted before the failure" in gapped_res
        assert "bytes omitted from the middle of the output" in gapped_res
        assert "VERDICT" in gapped_res and len(gapped_res.encode("utf-8")) <= 65535

        # Fills >60KB of the 65KB budget when failed-test list is small
        budget_out = (
            "\n".join(f"PASSED test_{i}" for i in range(1000))
            + "\n==================== FAILURES ====================\n"
            + "\n".join(f"failure detail {i} " + "z" * 60 for i in range(3000))
            + "\n=========================== short test summary info ============================\n"
            + "FAILED tests/test_one.py::test_it - AssertionError: boom\n1 failed, 1000 passed in 2.51s\n"
        )
        budget_res = check_run_handler.get_check_run_text("", budget_out)
        assert 60_000 < len(budget_res.encode()) <= 65535
        assert budget_res.index("==================== FAILURES") < 200
        assert "FAILED tests/test_one.py::test_it" in budget_res

    def test_get_check_run_text_failure_anchoring(self, check_run_handler: CheckRunHandler) -> None:
        """Covers FAILURES priority, explanation retention, progress skipping, and multi/400-failure lists."""
        # Buried FAILURES section leads ahead of tail
        buried = (
            "\n".join(f"PASSED test_{i}" for i in range(5000))
            + "\n=================================== FAILURES ===================================\n"
            + "_____________________ test_buried_failure _____________________\n"
            + "E   AssertionError: "
            + "y" * 40_000
            + "\n"
            + "\n".join(f"COVERAGE-LINE {i}" for i in range(2000))
            + "\nVERDICT-LINE\n"
        )
        buried_res = check_run_handler.get_check_run_text("", buried)
        assert buried_res.index("==== FAILURES ====") < 200
        assert "test_buried_failure" in buried_res and "VERDICT-LINE" in buried_res
        assert len(buried_res.encode("utf-8")) <= 65535

        # Failure section itself over budget keeps head once and does not duplicate tail
        huge_fail = (
            "\n".join(f"PASSED test_{i}" for i in range(3000))
            + "\n==================== FAILURES ====================\n"
            + "\n".join(f"failure detail {i}" for i in range(20000))
            + "\nVERDICT-LINE\n"
        )
        huge_fail_res = check_run_handler.get_check_run_text("", huge_fail)
        assert "failure section truncated:" in huge_fail_res
        assert huge_fail_res.count("VERDICT-LINE") == 1
        detail = next(line for line in huge_fail_res.splitlines() if line.startswith("failure detail "))
        assert huge_fail_res.count(detail) == 1
        assert len(huge_fail_res.encode("utf-8")) <= 65535

        # Prefers FAILURES over early generic 'error:' and over pytest progress line
        early_err = (
            "error: could not read optional config\n"
            + "\n".join(f"PASSED test_{i}" for i in range(500))
            + "\ntests/test_x.py::test_it FAILED [ 47%]\n"
            + "\n".join(f"PASSED test_{i}" for i in range(500, 3000))
            + "\n==================== FAILURES ====================\n"
            + "____ test_it ____\ntests/test_x.py:9: in test_it\nE   AssertionError: the diagnosis\n"
            + "\n".join(f"detail {i} " + "z" * 60 for i in range(3000))
            + "\n1 failed in 2s\n"
        )
        early_res = check_run_handler.get_check_run_text("", early_err)
        assert "the diagnosis" in early_res and "==== FAILURES ====" in early_res[:400]
        assert "test_it FAILED [ 47%]" not in early_res[:400]

        # Explanation before bare FAILED stays in both text and summary
        explained = (
            "\n".join(f"step {i} ok" for i in range(3000))
            + "\nERROR: disk quota exceeded\nthe volume holding /tmp has 0 bytes free\nFAILED\n"
            + "\n".join(f"detail {i} " + "z" * 60 for i in range(3000))
            + "\nerror: cleanup also reported\nexit status 1\n"
        )
        exp_text = check_run_handler.get_check_run_text("", explained)
        exp_sum = check_run_handler.get_check_run_summary("", explained)
        assert exp_text.index("disk quota exceeded") < 1500 and "0 bytes free" in exp_text
        assert "disk quota exceeded" in exp_sum and "0 bytes free" in exp_sum

        # Bare FAILED line without section header anchors near top, and outranks a later generic error:
        bare = (
            "\n".join(f"step {i} ok" for i in range(4000))
            + "\nFAILED - the diagnosis is right here\n"
            + "\n".join(f"detail {i} " + "z" * 60 for i in range(3000))
            + "\nerror: cleanup also reported a problem\nexit status 1\n"
        )
        bare_res = check_run_handler.get_check_run_text("", bare)
        assert bare_res.index("FAILED - the diagnosis is right here") < 1500

        # Multi-environment failed lists keep earlier + later lists
        first = "\n".join(f"FAILED tests/a.py::test_{i} - boom" for i in range(50))
        second = "\n".join(f"FAILED tests/b.py::test_{i} - boom" for i in range(50))
        multi = (
            "\n".join(f"PASSED test_{i}" for i in range(3000))
            + "\n==================== FAILURES ====================\n"
            + "\n".join(f"failure detail {i} " + "z" * 60 for i in range(2000))
            + "\n=========================== short test summary info ============================\n"
            + first
            + "\n=========================== short test summary info ============================\n"
            + second
            + "\n100 failed in 2s\n"
        )
        multi_res = check_run_handler.get_check_run_text("", multi)
        assert "FAILED tests/a.py::test_0" in multi_res and "FAILED tests/b.py::test_0" in multi_res

        # Complete 400-failure list survives intact
        failures_400 = "\n".join(
            f"FAILED tests/test_many.py::test_failure_{i:03d} - AssertionError: E2E-FAIL-{i:03d}" for i in range(400)
        )
        many = (
            "\n".join(f"PASSED test_{i}" for i in range(2000))
            + "\n==================== FAILURES ====================\n"
            + "\n".join(f"failure detail {i} " + "z" * 60 for i in range(3000))
            + "\n=========================== short test summary info ============================\n"
            + failures_400
            + "\n400 failed, 16 passed in 2.51s\n"
        )
        many_res = check_run_handler.get_check_run_text("", many)
        assert many_res.count("FAILED tests/test_many.py::test_failure_") == 400
        assert "==== FAILURES ====" in many_res and len(many_res.encode("utf-8")) <= 65535

    def test_get_check_run_fences_and_budget(self, check_run_handler: CheckRunHandler) -> None:
        """Code fences lengthen to prevent escape and stay within GitHub's 65535-byte budget."""
        tilde_summary = check_run_handler.get_check_run_summary("", "before\n~~~\n**markdown**\n~~~\nafter")
        fence = tilde_summary.splitlines()[0]
        assert set(fence) == {"~"} and len(fence) > 3
        assert tilde_summary.startswith(fence + "\n") and tilde_summary.endswith("\n" + fence)

        bt_summary = check_run_handler.get_check_run_summary("", "```\nnot a fence\n```")
        assert bt_summary.startswith("~~~\n") and bt_summary.endswith("\n~~~") and "not a fence" in bt_summary

        text_bt = check_run_handler.get_check_run_text(
            "", "\n".join(f"line {i}" for i in range(8000)) + "\n```\nfake\n```\n"
        )
        tfence = text_bt.splitlines()[0]
        assert set(tfence) == {"`"} and len(tfence) > 3 and text_bt.endswith("\n" + tfence)

        long_fence_body = ("x" * 60 + "\n") * 1000 + "`" * 2000 + "\n"
        long_fence_res = check_run_handler.get_check_run_text("", long_fence_body)
        assert len(long_fence_res.encode()) <= 65535
        assert len(long_fence_res.splitlines()[0]) == 2001

    def test_get_check_run_redaction_and_logging(self, check_run_handler: CheckRunHandler) -> None:
        """Secrets are redacted in text, summary, and full-output INFO logs; short output skips full dump."""
        text = check_run_handler.get_check_run_text(
            "Error with token: test-token user: test-user", "Output pass: test-pass"
        )
        assert "test-token" not in text and "test-user" not in text and "test-pass" not in text
        assert "*****" in text
        assert not any("Full check run output" in str(c) for c in check_run_handler.logger.debug.call_args_list)

        summary = check_run_handler.get_check_run_summary("failed with token test-token", "")
        assert "test-token" not in summary and "*****" in summary

        long_out = "\n".join("O" * 200 for _ in range(500))
        check_run_handler.get_check_run_text(
            "Error: auth failed with token test-token and user test-user",  # pragma: allowlist secret
            long_out,
        )
        info_calls = [str(c) for c in check_run_handler.logger.info.call_args_list]
        full_logs = [c for c in info_calls if "Full check run output" in c and "GitHub limit is" in c]
        assert full_logs
        assert any("exceeds the GitHub limit" in c for c in info_calls)
        assert any("omitted" in c for c in info_calls)
        for call in full_logs:
            assert "test-token" not in call and "test-user" not in call and "*****" in call

    def test_get_check_run_summary(self, check_run_handler: CheckRunHandler) -> None:
        assert check_run_handler.get_check_run_summary("", "") == ""
        assert check_run_handler.get_check_run_summary("   \n", "\n") == ""

        tail = check_run_handler.get_check_run_summary(
            "", "\n".join(f"PASSED test_{i}" for i in range(500)) + "\nFAILED test_last.py::test_x"
        )
        assert tail.startswith("~~~\n") and tail.endswith("\n~~~")
        assert "FAILED test_last.py::test_x" in tail and "PASSED test_0" not in tail
        assert len(tail.encode("utf-8")) <= 65535

        both = check_run_handler.get_check_run_summary("Traceback: boom", "collected 3 items")
        assert "collected 3 items" in both and "Traceback: boom" in both

        fail_out = (
            "\n".join(f"PASSED test_{i}" for i in range(300))
            + "\n==================== FAILURES ====================\n"
            + "_____________________ test_the_real_problem _____________________\n"
            + "E   AssertionError: expected 1 got 2\n"
            + "\n".join(f"coverage noise {i}" for i in range(200))
            + "\n1 failed, 300 passed\n"
        )
        fail_summary = check_run_handler.get_check_run_summary("", fail_out)
        assert fail_summary.index("FAILURES") < 200
        assert "expected 1 got 2" in fail_summary and "1 failed, 300 passed" in fail_summary

    @pytest.mark.parametrize(
        ("out", "passed", "expected"),
        [
            ("16 passed", True, "Tox passed"),
            ("boom", False, "Tox failed"),
            (
                "PASSED a\nFAILED tests/test_x.py::test_y\n  evaluation failed :(",
                False,
                "FAILED tests/test_x.py::test_y",
            ),
            ("FAILED tests/test_x.py::test_0\n400 failed, 16 passed in 2.51s", False, "400 failed, 16 passed in 2.51s"),
        ],
    )
    def test_get_check_run_title(
        self, check_run_handler: CheckRunHandler, out: str, passed: bool, expected: str
    ) -> None:
        assert check_run_handler.get_check_run_title("Tox", "", out, passed=passed) == expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("status", "has_commit", "expected"),
        [
            (IN_PROGRESS_STR, True, True),
            ("completed", True, False),
            (IN_PROGRESS_STR, False, False),
        ],
    )
    async def test_is_check_run_in_progress(
        self, check_run_handler: CheckRunHandler, status: str, has_commit: bool, expected: bool
    ) -> None:
        if not has_commit:
            check_run_handler.github_webhook.last_commit = None
            assert await check_run_handler.is_check_run_in_progress("test-check") is False
            return

        run = _make_check_run("test-check", status=status)
        with (
            patch("asyncio.to_thread", new=_inline_to_thread),
            patch.object(check_run_handler.github_webhook.last_commit, "get_check_runs", return_value=[run]),
        ):
            assert await check_run_handler.is_check_run_in_progress("test-check") is expected

    @pytest.mark.asyncio
    async def test_all_required_status_checks(self, check_run_handler: CheckRunHandler) -> None:
        with patch.object(check_run_handler, "get_branch_required_status_checks", return_value=["branch-check"]):
            result = await check_run_handler.all_required_status_checks(Mock())
            expected = [
                TOX_STR,
                VERIFIED_LABEL_STR,
                BUILD_CONTAINER_STR,
                PYTHON_MODULE_INSTALL_STR,
                CONVENTIONAL_TITLE_STR,
                "branch-check",
            ]
            assert all(check in result for check in expected)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("is_private", "contexts", "expected"),
        [
            (False, ["branch-check-1", "branch-check-2"], ["branch-check-1", "branch-check-2"]),
            (False, None, []),
            (True, ["branch-check-1"], []),
        ],
    )
    async def test_get_branch_required_status_checks(
        self,
        check_run_handler: CheckRunHandler,
        mock_pull_request: Mock,
        is_private: bool,
        contexts: list[str] | None,
        expected: list[str],
    ) -> None:
        mock_protection = Mock()
        if contexts is None:
            mock_protection.required_status_checks = None
        else:
            mock_protection.required_status_checks.contexts = contexts
        mock_branch = Mock(get_protection=Mock(return_value=mock_protection))

        with (
            patch("asyncio.to_thread", new=_inline_to_thread),
            patch.object(check_run_handler.repository, "private", is_private),
            patch.object(check_run_handler.repository, "get_branch", return_value=mock_branch),
        ):
            assert await check_run_handler.get_branch_required_status_checks(mock_pull_request) == expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("is_private", "protection_setup", "expected"),
        [
            (False, "strict_true", True),
            (False, "strict_false", False),
            (False, "no_rsc", False),
            (True, "strict_true", True),
            (False, "404", None),
            (False, "403", None),
            (False, "rsc_error", None),
            (False, "strict_error", None),
        ],
    )
    async def test_branch_protection_requires_up_to_date(
        self,
        check_run_handler: CheckRunHandler,
        mock_pull_request: Mock,
        is_private: bool,
        protection_setup: str,
        expected: bool | None,
    ) -> None:
        mock_branch = Mock()
        if protection_setup == "404":
            mock_branch.get_protection.side_effect = GithubException(404, "Branch not protected", None)
        elif protection_setup == "403":
            mock_branch.get_protection.side_effect = GithubException(403, "Resource not accessible", None)
        elif protection_setup in ("rsc_error", "strict_error"):

            class _UnreadableChecks:
                @property
                def strict(self) -> bool:
                    raise RuntimeError("strict unreadable")

            class _Protection:
                @property
                def required_status_checks(self) -> Any:
                    if protection_setup == "rsc_error":
                        raise RuntimeError("required status checks unreadable")
                    return _UnreadableChecks()

            mock_branch.get_protection.return_value = _Protection()
        else:
            prot = Mock()
            if protection_setup == "no_rsc":
                prot.required_status_checks = None
            else:
                prot.required_status_checks.strict = protection_setup == "strict_true"
                prot.required_status_checks.contexts = ["can-be-merged"]
            mock_branch.get_protection.return_value = prot

        with (
            patch("asyncio.to_thread", new=_inline_to_thread),
            patch.object(check_run_handler.repository, "private", is_private),
            patch.object(check_run_handler.repository, "get_branch", return_value=mock_branch),
        ):
            assert await check_run_handler.branch_protection_requires_up_to_date(mock_pull_request) is expected

    @pytest.mark.asyncio
    async def test_branch_protection_caching_and_fail_closed(self, check_run_handler: CheckRunHandler) -> None:
        """Contexts & strict share one fetch; failed reads cache unknown for up_to_date but fail closed for contexts."""
        pr1, pr2 = Mock(), Mock()
        pr1.base.ref = "main"
        pr2.base.ref = "main"

        # Successful protection shared across contexts and strict
        prot = Mock()
        prot.required_status_checks.strict = True
        prot.required_status_checks.contexts = ["can-be-merged"]
        branch_ok = Mock(get_protection=Mock(return_value=prot))
        with (
            patch("asyncio.to_thread", new=_inline_to_thread),
            patch.object(check_run_handler.repository, "private", False),
            patch.object(check_run_handler.repository, "get_branch", return_value=branch_ok),
        ):
            assert await check_run_handler.get_branch_required_status_checks(pr1) == ["can-be-merged"]
            assert await check_run_handler.branch_protection_requires_up_to_date(pr1) is True
        branch_ok.get_protection.assert_called_once()

        # Failed read on another branch caches None for up_to_date, but contexts still fails closed & uncached
        pr_rel1, pr_rel2 = Mock(), Mock()
        pr_rel1.base.ref = "release"
        pr_rel2.base.ref = "release"
        branch_err = Mock(get_protection=Mock(side_effect=GithubException(404, "Branch not protected", None)))
        with (
            patch("asyncio.to_thread", new=_inline_to_thread),
            patch.object(check_run_handler.repository, "private", False),
            patch.object(check_run_handler.repository, "get_branch", return_value=branch_err) as mock_get_branch,
        ):
            assert await check_run_handler.branch_protection_requires_up_to_date(pr_rel1) is None
            assert await check_run_handler.branch_protection_requires_up_to_date(pr_rel2) is None
            mock_get_branch.assert_called_once_with("release")
            with pytest.raises(GithubException):
                await check_run_handler.get_branch_required_status_checks(pr_rel2)
        assert mock_get_branch.call_count == 2
        assert "release" not in check_run_handler._branch_required_status_checks

    @pytest.mark.asyncio
    async def test_branch_protection_caches_are_keyed_by_base_ref(self, check_run_handler: CheckRunHandler) -> None:
        pr_main, pr_release = Mock(), Mock()
        pr_main.base.ref = "main"
        pr_release.base.ref = "release"
        main_prot = Mock()
        main_prot.required_status_checks.strict = True
        main_prot.required_status_checks.contexts = ["main-check"]
        rel_prot = Mock()
        rel_prot.required_status_checks.strict = False
        rel_prot.required_status_checks.contexts = ["release-check"]
        main_branch = Mock(get_protection=Mock(return_value=main_prot))
        rel_branch = Mock(get_protection=Mock(return_value=rel_prot))

        with (
            patch("asyncio.to_thread", new=_inline_to_thread),
            patch.object(check_run_handler.repository, "private", False),
            patch.object(
                check_run_handler.repository,
                "get_branch",
                side_effect=lambda ref: main_branch if ref == "main" else rel_branch,
            ),
        ):
            assert await check_run_handler.get_branch_required_status_checks(pr_main) == ["main-check"]
            assert await check_run_handler.get_branch_required_status_checks(pr_release) == ["release-check"]
            assert await check_run_handler.branch_protection_requires_up_to_date(pr_main) is True
            assert await check_run_handler.branch_protection_requires_up_to_date(pr_release) is False

        main_branch.get_protection.assert_called_once()
        rel_branch.get_protection.assert_called_once()

    @pytest.mark.asyncio
    async def test_required_check_in_progress_and_foreign_provenance(self, check_run_handler: CheckRunHandler) -> None:
        """Reports required in-progress checks, excludes can-be-merged, and ignores foreign server-owned checks."""
        pr = Mock()
        normal_run = _make_check_run("test-check", status=IN_PROGRESS_STR)
        cbm_run = _make_check_run(CAN_BE_MERGED_STR, status=IN_PROGRESS_STR)
        foreign_tox = _make_check_run(TOX_STR, status=IN_PROGRESS_STR, app_id=99999)
        server_verified = _make_check_run(VERIFIED_LABEL_STR, status=IN_PROGRESS_STR, app_id=12345)

        with patch.object(
            check_run_handler, "all_required_status_checks", return_value=["test-check", CAN_BE_MERGED_STR]
        ):
            msg, checks = await check_run_handler.required_check_in_progress(pr, [normal_run, cbm_run])
            assert checks == ["test-check"] and "test-check" in msg and CAN_BE_MERGED_STR not in msg

        with patch.object(check_run_handler, "all_required_status_checks", return_value=[TOX_STR, VERIFIED_LABEL_STR]):
            msg, checks = await check_run_handler.required_check_in_progress(pr, [foreign_tox])
            assert msg == "" and checks == []

            msg, checks = await check_run_handler.required_check_in_progress(pr, [foreign_tox, server_verified])
            assert checks == [VERIFIED_LABEL_STR] and VERIFIED_LABEL_STR in msg

    @pytest.mark.parametrize(
        ("conclusion", "blocks"),
        [
            ("neutral", False),
            ("skipped", False),
            (FAILURE_STR, True),
            ("cancelled", True),
            ("timed_out", True),
            ("action_required", True),
        ],
    )
    @pytest.mark.asyncio
    async def test_required_check_failed_or_no_status_conclusion_blocking(
        self, check_run_handler: CheckRunHandler, conclusion: str, blocks: bool
    ) -> None:
        """Only GitHub's blocking conclusions fail a required check: neutral and skipped pass (#1300)."""
        run = _make_check_run(TOX_STR, conclusion=conclusion)
        with patch.object(check_run_handler, "all_required_status_checks", return_value=[TOX_STR]):
            result = await check_run_handler.required_check_failed_or_no_status(Mock(), [run], [], [])
        assert result == (f"Some check runs failed: {TOX_STR}\n" if blocks else "")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("required", "runs", "in_progress", "expected_substrings", "excluded_substrings", "exact"),
        [
            (
                [TOX_STR, VERIFIED_LABEL_STR, BUILD_CONTAINER_STR],
                [_make_check_run(TOX_STR), _make_check_run(VERIFIED_LABEL_STR), _make_check_run(BUILD_CONTAINER_STR)],
                [],
                [],
                [],
                "",
            ),
            (
                [TOX_STR],
                [_make_check_run(TOX_STR), _make_check_run(BUILD_CONTAINER_STR)],
                [],
                [],
                [VERIFIED_LABEL_STR],
                "",
            ),
            (
                [TOX_STR, CAN_BE_MERGED_STR],
                [_make_check_run(TOX_STR), _make_check_run(CAN_BE_MERGED_STR, FAILURE_STR)],
                [],
                [],
                [CAN_BE_MERGED_STR],
                "",
            ),
            (
                [TOX_STR, VERIFIED_LABEL_STR, BUILD_CONTAINER_STR],
                [_make_check_run(VERIFIED_LABEL_STR)],
                [],
                [TOX_STR, BUILD_CONTAINER_STR, "not started"],
                [VERIFIED_LABEL_STR],
                None,
            ),
            (
                [TOX_STR, VERIFIED_LABEL_STR],
                [_make_check_run(TOX_STR, FAILURE_STR), _make_check_run(VERIFIED_LABEL_STR, None, status=QUEUED_STR)],
                [],
                [],
                [],
                f"Some check runs failed: {TOX_STR}\nSome check runs not started: {VERIFIED_LABEL_STR}\n",
            ),
            (
                [TOX_STR, VERIFIED_LABEL_STR, BUILD_CONTAINER_STR, PYTHON_MODULE_INSTALL_STR],
                [
                    _make_check_run(TOX_STR, FAILURE_STR),
                    _make_check_run(VERIFIED_LABEL_STR, None, status=QUEUED_STR),
                    _make_check_run(BUILD_CONTAINER_STR, SUCCESS_STR),
                ],
                [],
                [TOX_STR, "failed", VERIFIED_LABEL_STR, PYTHON_MODULE_INSTALL_STR, "not started"],
                [BUILD_CONTAINER_STR],
                None,
            ),
            (
                [TOX_STR, VERIFIED_LABEL_STR],
                [_make_check_run(TOX_STR, FAILURE_STR), _make_check_run(VERIFIED_LABEL_STR)],
                [TOX_STR],
                ["not started", TOX_STR],
                [VERIFIED_LABEL_STR],
                None,
            ),
        ],
    )
    async def test_required_check_failed_or_no_status_states(
        self,
        check_run_handler: CheckRunHandler,
        required: list[str],
        runs: list[Mock],
        in_progress: list[str],
        expected_substrings: list[str],
        excluded_substrings: list[str],
        exact: str | None,
    ) -> None:
        with patch.object(check_run_handler, "all_required_status_checks", return_value=required):
            result = await check_run_handler.required_check_failed_or_no_status(Mock(), runs, [], in_progress)
        if exact is not None:
            assert result == exact
        for sub in expected_substrings:
            assert sub in result
        for sub in excluded_substrings:
            assert sub not in result

    @pytest.mark.asyncio
    async def test_required_check_failed_or_no_status_with_commit_statuses(
        self, check_run_handler: CheckRunHandler, mock_pull_request: Mock
    ) -> None:
        """Commit statuses (e.g. pre-commit.ci) satisfy required checks alongside check runs."""
        required = [TOX_STR, VERIFIED_LABEL_STR, "pre-commit.ci - pr", BUILD_CONTAINER_STR]
        runs = [
            _make_check_run(TOX_STR),
            _make_check_run(VERIFIED_LABEL_STR, None),
            _make_check_run(BUILD_CONTAINER_STR),
        ]
        st_precommit = Mock(spec=CommitStatus, context="pre-commit.ci - pr", state="success", id=1)
        st_other = Mock(spec=CommitStatus, context="CodeRabbit", state="success", id=2)

        with patch.object(check_run_handler, "all_required_status_checks", new=AsyncMock(return_value=required)):
            result = await check_run_handler.required_check_failed_or_no_status(
                pull_request=mock_pull_request,
                last_commit_check_runs=runs,
                last_commit_statuses=[st_precommit, st_other],
                check_runs_in_progress=[],
            )
        assert VERIFIED_LABEL_STR in result and "Some check runs not started" in result
        assert "pre-commit.ci - pr" not in result and "CodeRabbit" not in result

    @pytest.mark.asyncio
    async def test_required_check_failed_or_no_status_rejects_spoofed_server_check_and_status(
        self, check_run_handler: CheckRunHandler, mock_pull_request: Mock
    ) -> None:
        """Security: foreign check runs and commit statuses must not satisfy or override required checks."""
        required = [TOX_STR, VERIFIED_LABEL_STR, "external-ci"]
        foreign_tox = _make_check_run(TOX_STR, SUCCESS_STR, app_id=99999)
        failed_verified = _make_check_run(VERIFIED_LABEL_STR, FAILURE_STR, app_id=12345)
        failed_external = _make_check_run("external-ci", FAILURE_STR, app_id=88888)
        statuses = [
            Mock(spec=CommitStatus, context=VERIFIED_LABEL_STR, state="success", id=10),
            Mock(spec=CommitStatus, context=TOX_STR, state="success", id=11),
            Mock(spec=CommitStatus, context="external-ci", state="success", id=12),
        ]

        with patch.object(check_run_handler, "all_required_status_checks", new=AsyncMock(return_value=required)):
            result = await check_run_handler.required_check_failed_or_no_status(
                pull_request=mock_pull_request,
                last_commit_check_runs=[foreign_tox, failed_verified, failed_external],
                last_commit_statuses=statuses,
                check_runs_in_progress=[],
            )
        assert f"Some check runs not started: {TOX_STR}" in result
        assert VERIFIED_LABEL_STR in result and "external-ci" in result and "Some check runs failed:" in result

    @pytest.mark.asyncio
    async def test_automerge_skips_for_manual_merge_check_run(
        self, check_run_handler: CheckRunHandler, mock_pull_request: Mock
    ) -> None:
        self._configure_automerge(check_run_handler, mock_pull_request)
        check_run_handler.hook_data["check_run"]["external_id"] = MANUAL_MERGE_CHECK_RUN_EXTERNAL_ID

        with patch("asyncio.to_thread", side_effect=_inline_to_thread):
            result = await check_run_handler.process_pull_request_check_run_webhook_data(pull_request=mock_pull_request)
        assert result is False
        mock_pull_request.merge.assert_not_called()
        mock_pull_request.update.assert_not_called()

    @pytest.mark.asyncio
    async def test_automerge_waits_for_manual_merge_lock(
        self, check_run_handler: CheckRunHandler, mock_pull_request: Mock
    ) -> None:
        self._configure_automerge(check_run_handler, mock_pull_request)
        manual_fd, waited = await check_run_handler.acquire_manual_merge_lock(pr_number=42)
        assert manual_fd is not None and waited is False

        orig_sleep = asyncio.sleep
        wait_observed = asyncio.Event()
        manual_released = False

        async def _fast_sleep(_delay: float) -> None:
            wait_observed.set()
            await orig_sleep(0)

        async def _release_after_wait() -> None:
            nonlocal manual_released
            await wait_observed.wait()
            mock_pull_request.merged = True
            check_run_handler.release_manual_merge_lock(manual_fd)
            manual_released = True

        release_task = asyncio.create_task(_release_after_wait())
        try:
            with (
                patch("asyncio.to_thread", side_effect=_inline_to_thread),
                patch("webhook_server.libs.handlers.check_run_handler.asyncio.sleep", side_effect=_fast_sleep),
            ):
                result = await check_run_handler.process_pull_request_check_run_webhook_data(
                    pull_request=mock_pull_request
                )
        finally:
            if not release_task.done():
                release_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await release_task
            else:
                await release_task
            if not manual_released:
                check_run_handler.release_manual_merge_lock(manual_fd)

        assert result is False and wait_observed.is_set()
        mock_pull_request.merge.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("reason", ["check_failed", "head_moved", "automerge_removed"])
    async def test_automerge_skips_on_stale_state_after_wait(
        self, check_run_handler: CheckRunHandler, mock_pull_request: Mock, reason: str
    ) -> None:
        """Auto-merge skips if check failed, head moved, or automerge label was removed during manual lock wait."""
        self._configure_automerge(check_run_handler, mock_pull_request)
        check_run_handler.hook_data["check_run"]["head_sha"] = "head-sha-1"
        mock_pull_request.head.sha = "head-sha-2" if reason == "head_moved" else "head-sha-1"
        mock_pull_request.merged = False
        if reason == "automerge_removed":
            check_run_handler.labels_handler.label_exists_in_pull_request = AsyncMock(side_effect=[True, False])
        elif reason == "check_failed":
            failed_run = _make_check_run(CAN_BE_MERGED_STR, FAILURE_STR, run_id=999)
            check_run_handler.github_webhook.last_commit.get_check_runs.return_value = [failed_run]

        with (
            patch("asyncio.to_thread", side_effect=_inline_to_thread),
            patch.object(check_run_handler, "acquire_manual_merge_lock", new=AsyncMock(return_value=(790, True))),
            patch.object(check_run_handler, "release_manual_merge_lock") as mock_release,
        ):
            result = await check_run_handler.process_pull_request_check_run_webhook_data(pull_request=mock_pull_request)

        assert result is False
        mock_release.assert_called_once_with(790)
        mock_pull_request.merge.assert_not_called()

    @pytest.mark.asyncio
    async def test_automerge_pins_event_head_sha(
        self, check_run_handler: CheckRunHandler, mock_pull_request: Mock
    ) -> None:
        self._configure_automerge(check_run_handler, mock_pull_request)
        check_run_handler.hook_data["check_run"]["head_sha"] = "verified-head-sha"
        mock_pull_request.merged = False
        mock_pull_request.merge.return_value = Mock(merged=True)

        with patch("asyncio.to_thread", side_effect=_inline_to_thread):
            result = await check_run_handler.process_pull_request_check_run_webhook_data(pull_request=mock_pull_request)
        assert result is False
        mock_pull_request.merge.assert_called_once_with(merge_method="squash", sha="verified-head-sha")

    @pytest.mark.asyncio
    async def test_automerge_newer_commit_not_dropped_during_manual_wait(
        self, check_run_handler: CheckRunHandler, mock_pull_request: Mock
    ) -> None:
        self._configure_automerge(check_run_handler, mock_pull_request)
        check_run_handler.hook_data["check_run"]["head_sha"] = "old-sha"

        newer_run = _make_check_run(CAN_BE_MERGED_STR, SUCCESS_STR, run_id=200)
        newer_webhook = Mock(
            config=check_run_handler.github_webhook.config,
            logger=Mock(),
            log_prefix="[TEST-NEW]",
            repository=check_run_handler.github_webhook.repository,
            repository_full_name=check_run_handler.github_webhook.repository_full_name,
            github_app_id="12345",
            ctx=None,
            last_commit=Mock(sha="new-sha", get_check_runs=Mock(return_value=[newer_run])),
            hook_data={
                "action": "completed",
                "check_run": {
                    "name": CAN_BE_MERGED_STR,
                    "status": "completed",
                    "conclusion": SUCCESS_STR,
                    "head_sha": "new-sha",
                },
            },
        )
        newer_handler = CheckRunHandler(newer_webhook)
        newer_handler.labels_handler = check_run_handler.labels_handler

        mock_pull_request.head.sha = "new-sha"
        mock_pull_request.merged = False
        mock_pull_request.merge.return_value = Mock(merged=True)

        manual_fd, _ = await check_run_handler.acquire_manual_merge_lock(pr_number=42)
        assert manual_fd is not None
        orig_sleep = asyncio.sleep
        both_waiting = asyncio.Event()
        waiters = 0
        manual_released = False

        async def _fast_sleep(_delay: float) -> None:
            nonlocal waiters
            waiters += 1
            if waiters >= 2:
                both_waiting.set()
            await orig_sleep(0)

        async def _release_when_both_waiting() -> None:
            nonlocal manual_released
            await both_waiting.wait()
            check_run_handler.release_manual_merge_lock(manual_fd)
            manual_released = True

        release_task = asyncio.create_task(_release_when_both_waiting())
        try:
            with (
                patch("asyncio.to_thread", side_effect=_inline_to_thread),
                patch("webhook_server.libs.handlers.check_run_handler.asyncio.sleep", side_effect=_fast_sleep),
            ):
                await asyncio.gather(
                    check_run_handler.process_pull_request_check_run_webhook_data(pull_request=mock_pull_request),
                    newer_handler.process_pull_request_check_run_webhook_data(pull_request=mock_pull_request),
                )
        finally:
            if not release_task.done():
                release_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await release_task
            else:
                await release_task
            if not manual_released:
                check_run_handler.release_manual_merge_lock(manual_fd)

        mock_pull_request.merge.assert_called_once_with(merge_method="squash", sha="new-sha")

    @pytest.mark.asyncio
    async def test_automerge_holds_locks_on_cancel_until_thread_exits(
        self, check_run_handler: CheckRunHandler, mock_pull_request: Mock
    ) -> None:
        self._configure_automerge(check_run_handler, mock_pull_request)
        mock_pull_request.merged = False
        merge_started = threading.Event()
        allow_merge_finish = threading.Event()
        locks_released = threading.Event()

        def _blocking_merge(**_kwargs: Any) -> Mock:
            merge_started.set()
            allow_merge_finish.wait(timeout=2.0)
            return Mock(merged=True)

        mock_pull_request.merge.side_effect = _blocking_merge
        orig_release_manual = check_run_handler.release_manual_merge_lock

        def _track_release_manual(lock_fd: int) -> None:
            orig_release_manual(lock_fd)
            locks_released.set()

        try:
            with patch.object(check_run_handler, "release_manual_merge_lock", side_effect=_track_release_manual):
                task = asyncio.create_task(
                    check_run_handler.process_pull_request_check_run_webhook_data(pull_request=mock_pull_request)
                )
                assert await asyncio.to_thread(merge_started.wait, 2.0)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

                auto_lock_path = check_run_handler._get_automerge_lock_path(pr_number=42)
                assert CheckRunHandler._acquire_automerge_lock(auto_lock_path) is None
                contender_manual, _ = await check_run_handler.acquire_manual_merge_lock(pr_number=42, timeout=0.0)
                assert contender_manual is None
                assert not locks_released.is_set()

                allow_merge_finish.set()
                assert await asyncio.to_thread(locks_released.wait, 2.0)
                after_auto = CheckRunHandler._acquire_automerge_lock(auto_lock_path)
                assert after_auto is not None
                CheckRunHandler._release_automerge_lock(after_auto)
                after_manual, _ = await check_run_handler.acquire_manual_merge_lock(pr_number=42, timeout=0.0)
                assert after_manual is not None
                orig_release_manual(after_manual)
        finally:
            allow_merge_finish.set()


class TestCheckRunRepositoryCloning:
    """Tests that check_run events only clone the repository when processing is actually needed."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("action", "check_name", "conclusion", "expect_clone"),
        [
            ("queued", "test-check", None, False),
            ("in_progress", "test-check", None, False),
            ("created", "test-check", None, False),
            ("requested", "test-check", None, False),
            ("completed", CAN_BE_MERGED_STR, "failure", False),
            ("completed", CAN_BE_MERGED_STR, "cancelled", False),
            ("completed", CAN_BE_MERGED_STR, "timed_out", False),
            ("completed", CAN_BE_MERGED_STR, "action_required", False),
            ("completed", CAN_BE_MERGED_STR, "neutral", False),
            ("completed", CAN_BE_MERGED_STR, "skipped", False),
            ("completed", "test-check", "success", True),
            ("completed", CAN_BE_MERGED_STR, "success", True),
        ],
    )
    async def test_check_run_clone_gating(
        self, action: str, check_name: str, conclusion: str | None, expect_clone: bool
    ) -> None:
        mock_logger = Mock()
        mock_logger.name = "GithubWebhook"
        mock_pr = Mock(number=123, draft=False)
        mock_pr.base.ref = "main"
        mock_pr.user.login = "test-user"
        mock_commit = Mock(sha="abc123")
        mock_commit.committer.login = "test-committer"

        hook_data = {
            "action": action,
            "check_run": {
                "name": check_name,
                "status": "completed" if action == "completed" else action,
                "conclusion": conclusion,
                "head_sha": "abc123",
            },
            "repository": {"name": "test-repo", "full_name": "my-org/test-repo"},
        }
        headers = Headers({"X-GitHub-Event": "check_run", "X-GitHub-Delivery": "test-delivery-id"})

        async def _immediate_schedule(
            repo_full_name: str,
            pr_number: int,
            callback: Callable[[], Awaitable[None]],
            logger: logging.Logger,
            log_prefix: str,
        ) -> None:
            await callback()

        with (
            patch("webhook_server.utils.helpers.get_repository_color_for_log_prefix", return_value="test-repo"),
            patch("webhook_server.libs.github_api.get_repository_github_app_api", return_value=Mock()),
            patch("webhook_server.libs.github_api.get_github_repo_api", return_value=Mock()),
            patch(
                "webhook_server.libs.github_api.get_api_with_highest_rate_limit",
                return_value=(Mock(), "test-token", TokenProbe(login="test-user", remaining=5000, limit=5000)),
            ),
            patch("webhook_server.libs.github_api.Config") as mock_config,
            patch("webhook_server.libs.github_api.CheckRunHandler") as mock_cr_cls,
            patch("webhook_server.libs.github_api.OwnersFileHandler") as mock_owners_cls,
            patch("webhook_server.libs.github_api.PullRequestHandler") as mock_pr_cls,
            patch("webhook_server.libs.github_api.is_stale_for_pr", new_callable=AsyncMock, return_value=False),
            patch("webhook_server.libs.github_api._merge_check_debouncer") as mock_debouncer,
        ):
            mock_config.return_value.repository = True
            mock_config.return_value.repository_data = {"test": "data"}
            mock_config.return_value.repository_local_data.return_value = {}
            mock_cr_cls.return_value = AsyncMock(
                process_pull_request_check_run_webhook_data=AsyncMock(return_value=True)
            )
            mock_owners = AsyncMock()
            mock_owners.initialize = AsyncMock(return_value=mock_owners)
            mock_owners_cls.return_value = mock_owners
            mock_pr_cls.return_value = AsyncMock(check_if_can_be_merged=AsyncMock())
            mock_debouncer.schedule = AsyncMock(side_effect=_immediate_schedule)

            github_webhook = GithubWebhook(hook_data=hook_data, headers=headers, logger=mock_logger)
            with (
                patch.object(github_webhook, "_clone_repository", new=AsyncMock()) as mock_clone,
                patch.object(github_webhook, "_get_token_metrics", new=AsyncMock(return_value="mock-metrics")),
                patch.object(github_webhook, "_get_last_commit", new=AsyncMock(return_value=mock_commit)),
                patch.object(github_webhook, "get_pull_request", new=AsyncMock(return_value=mock_pr)),
            ):
                assert await github_webhook.process() is None
                if expect_clone:
                    mock_clone.assert_awaited_once_with(pull_request=mock_pr)
                else:
                    mock_clone.assert_not_awaited()
