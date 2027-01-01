import asyncio
import io
import os
import re
import shlex
import time
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest
from github import GithubException
from github.GithubException import UnknownObjectException

from webhook_server.libs.ai_cli import AIResult
from webhook_server.libs.handlers.runner_handler import (
    _ACTIVE_CONTAINER_BUILDS,
    _PODMAN_BUGS,
    CheckConfig,
    RunnerHandler,
    _ActiveBuild,
)
from webhook_server.utils.check_concurrency import check_slots_dir as _real_check_slots_dir
from webhook_server.utils.constants import (
    BUILD_CONTAINER_STR,
    CHECK_COMMAND_TIMEOUT_SECONDS,
    CONTAINER_COMMAND_TIMEOUT_SECONDS,
    CONVENTIONAL_TITLE_STR,
    PRE_COMMIT_STR,
    PYTHON_MODULE_INSTALL_STR,
    QUEUED_STR,
    TOX_STR,
)
from webhook_server.utils.helpers import run_command
from webhook_server.utils.podman import BOOT_ID_MISMATCH_ERROR, NAMESPACE_REEXEC_ERROR

# Where a pushed-marker signature points when a test only cares that it differs or stays stable
PUSH_DESTINATION = "ghcr.io/org/repo:latest:"


@pytest.fixture(autouse=True)
def clear_active_container_builds(tmp_path: Path) -> Generator[None]:
    """Keep the build registry and check-slot directory isolated per test."""
    _ACTIVE_CONTAINER_BUILDS.clear()
    default_slot_dir = tmp_path / "default-check-slots"

    def _isolated_check_slots_dir(data_dir: str | None = None) -> Path:
        if data_dir:
            return _real_check_slots_dir(data_dir=data_dir)
        return default_slot_dir

    with patch("webhook_server.libs.handlers.runner_handler.check_slots_dir", side_effect=_isolated_check_slots_dir):
        yield
    _ACTIVE_CONTAINER_BUILDS.clear()


@pytest.fixture
def real_build_lock() -> None:
    """Opt out of :func:`fake_build_lock` to exercise the real flock helpers."""


@pytest.fixture(autouse=True)
def fake_build_lock(request: pytest.FixtureRequest, tmp_path: Path) -> Generator[None]:
    """Keep the real flock and sidecar files out of /tmp in unit tests.

    Every build for one PR shares /tmp/...lock (and its .meta/.cancel sidecars) across xdist
    workers, so a test that leaves a build running or sidecar behind would make the next test for
    that PR see stale metadata, skip as a duplicate, or block forever.
    """
    if "real_build_lock" in request.fixturenames:
        yield
        return
    with (
        patch.object(RunnerHandler, "_acquire_build_lock", return_value=io.StringIO()),
        patch.object(RunnerHandler, "_release_build_lock"),
        patch.object(
            RunnerHandler,
            "_meta_path",
            staticmethod(lambda lock_path: str(tmp_path / f"{Path(lock_path).name}.meta")),
        ),
        patch.object(
            RunnerHandler,
            "_cancel_path",
            staticmethod(lambda lock_path: str(tmp_path / f"{Path(lock_path).name}.cancel")),
        ),
        patch.object(
            RunnerHandler,
            "_state_path",
            staticmethod(lambda lock_path: str(tmp_path / f"{Path(lock_path).name}.state")),
        ),
    ):
        yield


@pytest.fixture
def real_pushed_marker() -> None:
    """Opt out of :func:`fake_pushed_marker` to exercise the real marker helpers."""


@pytest.fixture(autouse=True)
def fake_pushed_marker(request: pytest.FixtureRequest) -> Generator[None]:
    """Keep the /tmp pushed marker out of unit tests.

    The marker path is keyed by a repository digest and the PR number only, so every test shares it:
    a push recorded by one test (or a previous run) would make the next push for that sha skip both
    the build and the push.
    """
    if "real_pushed_marker" in request.fixturenames:
        yield
        return
    with (
        patch.object(RunnerHandler, "_was_pushed", return_value=False),
        patch.object(RunnerHandler, "_record_pushed"),
    ):
        yield


async def inline_github_api_call(func: Any, *args: Any, **kwargs: Any) -> Any:
    """Run the wrapped GitHub call in-process so a PR comment is recorded without a worker thread."""
    return func(*args)


@dataclass
class CherryPickMocks:
    set_progress: Mock
    set_success: Mock
    set_failure: Mock
    checkout: Mock
    restore_author: AsyncMock
    run_cmd: Mock
    comment: Mock
    to_thread: Mock


def _build_mock_github_webhook(tmp_path: Path) -> Mock:
    """Create a baseline mock GithubWebhook instance shared across runner test classes."""
    mock_webhook = Mock()
    mock_webhook.hook_data = {"action": "opened"}
    mock_webhook.logger = Mock()
    mock_webhook.log_prefix = "[TEST]"
    mock_webhook.repository = Mock()
    mock_webhook.repository.clone_url = "https://github.com/test/repo.git"
    mock_webhook.repository.owner.login = "test-owner"
    mock_webhook.repository.owner.email = "test@example.com"
    mock_webhook.last_commit = Mock(sha="abc123")
    mock_webhook.active_check_runs = {}
    mock_webhook.token = "test-token"
    mock_webhook.clone_repo_dir = "/tmp/test-repo"
    mock_webhook.mask_sensitive = True
    mock_webhook.tox = {"main": "all"}
    mock_webhook.tox_python_version = "3.12"
    mock_webhook.tox_args = ""
    mock_webhook.pre_commit = True
    mock_webhook.build_and_push_container = True
    mock_webhook.pypi = {"token": "dummy"}
    mock_webhook.conventional_title = "feat,fix,docs,style,refactor,perf,test,build,ci,chore,revert"
    mock_webhook.container_repository = "ghcr.io/test/repo"
    mock_webhook.container_tag = "latest"
    mock_webhook.container_repository_username = "test-user"
    mock_webhook.container_repository_password = "test-pass"  # pragma: allowlist secret
    mock_webhook.slack_webhook_url = "https://hooks.slack.com/test"
    mock_webhook.repository_full_name = "test/repo"
    mock_webhook.repository_name = "repo"
    mock_webhook.dockerfile = "Dockerfile"
    mock_webhook.container_context = ""
    mock_webhook.container_build_args = []
    mock_webhook.container_command_args = []
    mock_webhook.container_oci_annotations_enabled = False
    mock_webhook.container_oci_static_annotations = {}
    mock_webhook.container_oci_auto_annotations = {
        "created": True,
        "source": True,
        "revision": True,
        "version": True,
        "title": True,
    }
    mock_webhook.ctx = None
    mock_webhook.custom_check_runs = []
    mock_webhook.ai_features = None
    mock_webhook.config = Mock()
    mock_webhook.config.data_dir = str(tmp_path / "check-slot-data")
    mock_webhook.config.get_value = Mock(return_value=None)
    mock_webhook.max_concurrent_checks = 20
    return mock_webhook


class TestRunnerHandler:
    """Test suite for RunnerHandler class."""

    @pytest.fixture
    def mock_github_webhook(self, tmp_path: Path) -> Mock:
        """Create a mock GithubWebhook instance."""
        return _build_mock_github_webhook(tmp_path)

    @pytest.fixture
    def mock_owners_file_handler(self) -> Mock:
        """Create a mock OwnersFileHandler instance."""
        mock_handler = Mock()
        mock_handler.is_user_valid_to_run_commands = AsyncMock(return_value=True)
        return mock_handler

    @pytest.fixture
    def runner_handler(self, mock_github_webhook: Mock, mock_owners_file_handler: Mock) -> RunnerHandler:
        """Create a RunnerHandler instance with mocked dependencies."""
        return RunnerHandler(mock_github_webhook, mock_owners_file_handler)

    @pytest.fixture
    def mock_pull_request(self) -> Mock:
        """Create a mock PullRequest instance."""
        mock_pr = Mock()
        mock_pr.number = 123
        mock_pr.title = "feat: Test PR"
        mock_pr.base.ref = "main"
        mock_pr.head.ref = "feature-branch"
        mock_pr.head.sha = "pr-head-sha"
        mock_pr.merge_commit_sha = "abc123"
        mock_pr.html_url = "https://github.com/test/repo/pull/123"
        mock_pr.user = Mock()
        mock_pr.user.login = "test-pr-author"
        mock_pr.create_issue_comment = Mock()
        return mock_pr

    @pytest.fixture(autouse=True)
    def patch_check_run_text(self) -> Generator[None]:
        with (
            patch(
                "webhook_server.libs.handlers.check_run_handler.CheckRunHandler.get_check_run_text",
                return_value="dummy output",
            ),
            patch(
                "webhook_server.libs.handlers.check_run_handler.CheckRunHandler.get_check_run_summary",
                return_value="",
            ),
        ):
            yield

    @pytest.fixture(autouse=True)
    def patch_shutil_rmtree(self) -> Generator[None]:
        with patch("shutil.rmtree"):
            yield

    @staticmethod
    def _worktree_checkout() -> AsyncMock:
        """Async context manager stub for _checkout_worktree."""
        checkout_cm = AsyncMock()
        checkout_cm.__aenter__ = AsyncMock(return_value=(True, "/tmp/worktree-path", "", ""))
        checkout_cm.__aexit__ = AsyncMock(return_value=None)
        return checkout_cm

    @pytest.mark.parametrize(
        ("err", "expected"),
        [
            *[pytest.param(f"some output\n{bug}\n", True, id=f"wrapped-{idx}") for idx, bug in enumerate(_PODMAN_BUGS)],
            pytest.param(BOOT_ID_MISMATCH_ERROR, True, id="bare-boot-id"),
            pytest.param("Some other error message", False, id="other-error"),
        ],
    )
    def test_is_podman_bug(self, runner_handler: RunnerHandler, err: str, expected: bool) -> None:
        assert runner_handler.is_podman_bug(err) is expected

    @pytest.mark.parametrize(
        ("err", "expect_storage_removed"),
        [
            pytest.param(BOOT_ID_MISMATCH_ERROR, True, id="boot-id-mismatch"),
            pytest.param(NAMESPACE_REEXEC_ERROR, False, id="namespace-reexec"),
        ],
    )
    @patch("shutil.rmtree")
    def test_fix_podman_bug(
        self,
        mock_rmtree: Mock,
        runner_handler: RunnerHandler,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        err: str,
        expect_storage_removed: bool,
    ) -> None:
        runtime_dir = tmp_path / "runtime"
        pid_path = runtime_dir / "libpod/tmp/pause.pid"
        pid_path.parent.mkdir(parents=True)
        pid_path.write_text("0")
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime_dir))

        removed = runner_handler.fix_podman_bug(err=err)

        assert not pid_path.exists()
        if expect_storage_removed:
            assert removed == ["/tmp/storage-run-1000/containers", "/tmp/storage-run-1000/libpod/tmp", str(pid_path)]
            assert mock_rmtree.call_count == 2
        else:
            assert removed == [str(pid_path)]
            mock_rmtree.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("side_effect", "timeout_arg", "expected_rc", "expected_fix_calls", "expected_timeouts"),
        [
            pytest.param([(True, "success", "")], None, True, 0, [CONTAINER_COMMAND_TIMEOUT_SECONDS], id="success"),
            pytest.param(
                [(False, "output", "other error")], None, False, 0, [CONTAINER_COMMAND_TIMEOUT_SECONDS], id="other-err"
            ),
            pytest.param(
                [(False, "output", BOOT_ID_MISMATCH_ERROR), (True, "success after fix", "")],
                None,
                True,
                1,
                [CONTAINER_COMMAND_TIMEOUT_SECONDS, CONTAINER_COMMAND_TIMEOUT_SECONDS],
                id="podman-bug-default-timeout",
            ),
            pytest.param(
                [(False, "output", BOOT_ID_MISMATCH_ERROR), (True, "success after fix", "")],
                42,
                True,
                1,
                [42, 42],
                id="podman-bug-explicit-timeout",
            ),
        ],
    )
    async def test_run_podman_command(
        self,
        runner_handler: RunnerHandler,
        side_effect: list[tuple[bool, str, str]],
        timeout_arg: int | None,
        expected_rc: bool,
        expected_fix_calls: int,
        expected_timeouts: list[int],
    ) -> None:
        with (
            patch(
                "webhook_server.libs.handlers.runner_handler.run_command", new=AsyncMock(side_effect=side_effect)
            ) as mock_run_command,
            patch.object(runner_handler, "fix_podman_bug") as mock_fix,
        ):
            kwargs: dict[str, Any] = {"timeout": timeout_arg} if timeout_arg is not None else {}
            rc, _, _ = await runner_handler.run_podman_command("podman build .", **kwargs)

        assert rc is expected_rc
        assert mock_fix.call_count == expected_fix_calls
        assert [call.kwargs["timeout"] for call in mock_run_command.await_args_list] == expected_timeouts

    @pytest.mark.asyncio
    @pytest.mark.parametrize("feature", ["tox", "pre_commit", "build_container", "pypi"])
    async def test_check_disabled_returns_early(
        self, runner_handler: RunnerHandler, mock_pull_request: Mock, feature: str
    ) -> None:
        with (
            patch.object(runner_handler, "run_check", new=AsyncMock()) as mock_run_check,
            patch.object(runner_handler, "run_podman_command", new=AsyncMock()) as mock_podman,
        ):
            if feature == "tox":
                runner_handler.github_webhook.tox = {}
                await runner_handler.run_tox(mock_pull_request)
            elif feature == "pre_commit":
                runner_handler.github_webhook.pre_commit = False
                await runner_handler.run_pre_commit(mock_pull_request)
            elif feature == "build_container":
                runner_handler.github_webhook.build_and_push_container = False
                await runner_handler.run_build_container()
            else:
                runner_handler.github_webhook.pypi = {}
                await runner_handler.run_install_python_module(mock_pull_request)

        mock_run_check.assert_not_awaited()
        mock_podman.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("in_progress", "checkout_ok", "cmd_ok", "expected_title"),
        [
            pytest.param(False, True, True, "Tox passed", id="success"),
            pytest.param(True, True, True, "Tox passed", id="in-progress-reruns"),
            pytest.param(False, True, False, "Tox failed", id="command-failure"),
            pytest.param(False, False, False, "Tox failed", id="prepare-failure"),
        ],
    )
    async def test_run_tox(
        self,
        runner_handler: RunnerHandler,
        mock_pull_request: Mock,
        in_progress: bool,
        checkout_ok: bool,
        cmd_ok: bool,
        expected_title: str,
    ) -> None:
        checkout_cm = AsyncMock()
        checkout_cm.__aenter__ = AsyncMock(return_value=(checkout_ok, "/tmp/worktree-path", "out", "err"))
        checkout_cm.__aexit__ = AsyncMock(return_value=None)

        with (
            patch.object(
                runner_handler.check_run_handler, "is_check_run_in_progress", new=AsyncMock(return_value=in_progress)
            ),
            patch.object(
                runner_handler.check_run_handler, "set_check_in_progress", new=AsyncMock()
            ) as mock_set_progress,
            patch.object(runner_handler.check_run_handler, "set_check_success", new=AsyncMock()) as mock_set_success,
            patch.object(runner_handler.check_run_handler, "set_check_failure", new=AsyncMock()) as mock_set_failure,
            patch.object(runner_handler, "_checkout_worktree", return_value=checkout_cm),
            patch(
                "webhook_server.libs.handlers.runner_handler.run_command",
                new=AsyncMock(return_value=(cmd_ok, "out", "" if cmd_ok else "err")),
            ) as mock_run_command,
        ):
            await runner_handler.run_tox(mock_pull_request)

        mock_set_progress.assert_awaited_once_with(name=TOX_STR)
        if checkout_ok:
            mock_run_command.assert_awaited_once()
            assert mock_run_command.call_args.kwargs["command"] == (
                f"uvx --python=3.12 {TOX_STR} --workdir /tmp/worktree-path/.tox "
                "--root /tmp/worktree-path -c /tmp/worktree-path"
            )
        target = mock_set_success if (checkout_ok and cmd_ok) else mock_set_failure
        target.assert_awaited_once_with(
            name=TOX_STR, output={"title": expected_title, "summary": "", "text": "dummy output"}
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("tox_cfg", "tox_args", "expected_substrings", "absent_substrings"),
        [
            pytest.param({"main": "all"}, "", ["--workdir {worktree_path}/.tox"], ["-e ", "-- -k"], id="no-args"),
            pytest.param({"main": "all"}, "-- -k test_something", ["-- -k test_something"], ["-e "], id="with-args"),
            pytest.param(
                {"main": "py312,lint"}, "--parallel", ["-e py312,lint", "--parallel"], [], id="specific-tests-and-args"
            ),
        ],
    )
    async def test_run_tox_args(
        self,
        runner_handler: RunnerHandler,
        mock_pull_request: Mock,
        tox_cfg: dict[str, str],
        tox_args: str,
        expected_substrings: list[str],
        absent_substrings: list[str],
    ) -> None:
        runner_handler.github_webhook.tox = tox_cfg
        runner_handler.github_webhook.tox_args = tox_args
        with patch.object(runner_handler, "run_check", new_callable=AsyncMock) as mock_run_check:
            await runner_handler.run_tox(mock_pull_request)

        cmd = mock_run_check.call_args.kwargs["check_config"].command
        for sub in expected_substrings:
            assert sub in cmd
        for sub in absent_substrings:
            assert sub not in cmd

    @pytest.mark.asyncio
    async def test_run_pre_commit_success(self, runner_handler: RunnerHandler, mock_pull_request: Mock) -> None:
        with (
            patch.object(
                runner_handler.check_run_handler, "is_check_run_in_progress", new=AsyncMock(return_value=False)
            ),
            patch.object(
                runner_handler.check_run_handler, "set_check_in_progress", new=AsyncMock()
            ) as mock_set_progress,
            patch.object(runner_handler.check_run_handler, "set_check_success", new=AsyncMock()) as mock_set_success,
            patch.object(runner_handler, "_checkout_worktree", return_value=self._worktree_checkout()),
            patch(
                "webhook_server.libs.handlers.runner_handler.run_command",
                new=AsyncMock(return_value=(True, "success", "")),
            ),
        ):
            await runner_handler.run_pre_commit(mock_pull_request)

        mock_set_progress.assert_awaited_once_with(name=PRE_COMMIT_STR)
        mock_set_success.assert_awaited_once_with(
            name=PRE_COMMIT_STR,
            output={"title": "Pre-Commit passed", "summary": "", "text": "dummy output"},
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("context", "call_kwargs", "in_progress", "expected_in_build_cmd", "expect_push", "expect_in_progress_checked"),
        [
            pytest.param("", {"push": False}, False, "/tmp/worktree-path -t", False, True, id="report-only-no-context"),
            pytest.param("", {"push": True}, False, "/tmp/worktree-path -t", True, True, id="with-push"),
            pytest.param("src/app", {}, False, "/tmp/worktree-path/src/app", False, True, id="with-context"),
            pytest.param("", {"command_args": "--extra-arg"}, False, "--extra-arg", False, True, id="command-args"),
            pytest.param(
                "", {"is_merged": True}, True, "/tmp/worktree-path", False, False, id="merged-ignores-in-progress"
            ),
            pytest.param(
                "", {"force": True}, True, "/tmp/worktree-path", False, False, id="force-bypasses-in-progress"
            ),
        ],
    )
    async def test_run_build_container_success_variants(
        self,
        runner_handler: RunnerHandler,
        mock_pull_request: Mock,
        context: str,
        call_kwargs: dict[str, Any],
        in_progress: bool,
        expected_in_build_cmd: str,
        expect_push: bool,
        expect_in_progress_checked: bool,
    ) -> None:
        runner_handler.github_webhook.container_context = context
        with (
            patch("webhook_server.libs.handlers.runner_handler.github_api_call", new=inline_github_api_call),
            patch.object(
                runner_handler.github_webhook, "container_repository_and_tag", return_value="test/repo:latest"
            ),
            patch.object(
                runner_handler.check_run_handler, "is_check_run_in_progress", new=AsyncMock(return_value=in_progress)
            ) as mock_in_progress,
            patch.object(
                runner_handler.check_run_handler, "set_check_in_progress", new=AsyncMock()
            ) as mock_set_progress,
            patch.object(runner_handler.check_run_handler, "set_check_success", new=AsyncMock()) as mock_set_success,
            patch.object(runner_handler.check_run_handler, "set_check_failure", new=AsyncMock()) as mock_set_failure,
            patch.object(runner_handler, "_checkout_worktree", return_value=self._worktree_checkout()),
            patch.object(
                runner_handler, "run_podman_command", new=AsyncMock(return_value=(True, "success", ""))
            ) as mock_podman,
            patch("webhook_server.libs.handlers.runner_handler.send_slack_message"),
        ):
            await runner_handler.run_build_container(pull_request=mock_pull_request, **call_kwargs)

        if expect_in_progress_checked:
            mock_in_progress.assert_awaited()
        else:
            mock_in_progress.assert_not_awaited()
        mock_set_progress.assert_awaited_once_with(name=BUILD_CONTAINER_STR)
        mock_set_success.assert_awaited_once()
        mock_set_failure.assert_not_awaited()
        commands = [call.kwargs["command"] for call in mock_podman.await_args_list]
        assert expected_in_build_cmd in commands[0]
        assert "/tmp/worktree-path/Dockerfile" in commands[0]
        push_cmds = [c for c in commands if c.startswith("podman push")]
        assert len(push_cmds) == (1 if expect_push else 0)
        assert _ACTIVE_CONTAINER_BUILDS == {}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("scenario", ["unauthorized", "context-traversal", "prepare-failure", "push-failure"])
    async def test_run_build_container_aborts_and_failures(
        self, runner_handler: RunnerHandler, mock_pull_request: Mock, scenario: str
    ) -> None:
        if scenario == "unauthorized":
            with (
                patch.object(
                    runner_handler.owners_file_handler,
                    "is_user_valid_to_run_commands",
                    new=AsyncMock(return_value=False),
                ),
                patch.object(runner_handler, "run_podman_command", new=AsyncMock()) as mock_podman,
            ):
                await runner_handler.run_build_container(pull_request=mock_pull_request, reviewed_user="unauthorized")
            mock_podman.assert_not_awaited()
            return

        if scenario == "context-traversal":
            runner_handler.github_webhook.container_context = "../../etc"
        checkout_cm = self._worktree_checkout()
        if scenario == "prepare-failure":
            checkout_cm.__aenter__ = AsyncMock(return_value=(False, "/tmp/worktree-path", "out", "checkout err"))

        podman_side_effect = (
            [(True, "build success", ""), (False, "push out", "push error")]
            if scenario == "push-failure"
            else [(True, "ok", "")]
        )
        with (
            patch("webhook_server.libs.handlers.runner_handler.github_api_call", new=inline_github_api_call),
            patch.object(
                runner_handler.github_webhook, "container_repository_and_tag", return_value="test/repo:latest"
            ),
            patch.object(
                runner_handler.check_run_handler, "is_check_run_in_progress", new=AsyncMock(return_value=False)
            ),
            patch.object(runner_handler.check_run_handler, "set_check_in_progress", new=AsyncMock()),
            patch.object(runner_handler.check_run_handler, "set_check_success", new=AsyncMock()) as mock_set_success,
            patch.object(runner_handler.check_run_handler, "set_check_failure", new=AsyncMock()) as mock_set_failure,
            patch.object(runner_handler, "_checkout_worktree", return_value=checkout_cm),
            patch.object(
                runner_handler, "run_podman_command", new=AsyncMock(side_effect=podman_side_effect)
            ) as mock_podman,
            patch.object(mock_pull_request, "create_issue_comment", new=Mock()) as mock_comment,
            patch("webhook_server.libs.handlers.runner_handler.send_slack_message"),
        ):
            await runner_handler.run_build_container(pull_request=mock_pull_request, push=(scenario == "push-failure"))

        mock_set_success.assert_not_awaited()
        mock_set_failure.assert_awaited_once()
        output = mock_set_failure.await_args.kwargs["output"]
        if scenario == "context-traversal":
            mock_podman.assert_not_awaited()
            assert "escapes repository root" in output["text"]
        elif scenario == "prepare-failure":
            mock_podman.assert_not_awaited()
            assert output["title"] == "Build container failed"
        else:
            assert output["summary"] == "Failed to push test/repo:latest"
            assert output["text"] == "dummy output"
            mock_comment.assert_called_once_with("Failed to build and push test/repo:latest")

    @pytest.mark.asyncio
    async def test_run_build_container_new_sha_cancels_superseded_build(
        self, runner_handler: RunnerHandler, mock_pull_request: Mock
    ) -> None:
        """A new commit for the same PR cancels the build still running on the obsolete sha."""
        build_key = ("test/repo", "test/repo:latest")
        first_build_started = asyncio.Event()
        never = asyncio.Event()
        podman_calls: list[str] = []
        registry_during_second_build: list[dict[tuple[str, str], _ActiveBuild]] = []

        async def fake_podman(command: str, **kwargs: Any) -> tuple[bool, str, str]:
            podman_calls.append(command)
            if len(podman_calls) == 1:
                first_build_started.set()
                await never.wait()
            registry_during_second_build.append(dict(_ACTIVE_CONTAINER_BUILDS))
            return True, "success", ""

        mock_pull_request.head.sha = "sha-first"
        with (
            patch.object(
                runner_handler.check_run_handler, "is_check_run_in_progress", new=AsyncMock(return_value=False)
            ),
            patch.object(runner_handler.check_run_handler, "set_check_in_progress", new=AsyncMock()),
            patch.object(runner_handler.check_run_handler, "set_check_success", new=AsyncMock()),
            patch.object(
                runner_handler.github_webhook, "container_repository_and_tag", return_value="test/repo:latest"
            ),
            patch.object(runner_handler, "_checkout_worktree", return_value=self._worktree_checkout()),
            patch.object(runner_handler, "run_podman_command", new=AsyncMock(side_effect=fake_podman)),
        ):
            first_build = asyncio.create_task(runner_handler.run_build_container(pull_request=mock_pull_request))
            await first_build_started.wait()
            mock_pull_request.head.sha = "sha-second"
            await runner_handler.run_build_container(pull_request=mock_pull_request)

        assert first_build.done() and first_build.cancelled()
        assert len(podman_calls) == 2
        assert registry_during_second_build[0][build_key].sha == "sha-second"
        assert _ACTIVE_CONTAINER_BUILDS == {}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("scenario", "in_progress", "force", "active_push", "queued_specs", "expect_exception_logged"),
        [
            pytest.param(
                "in-progress-skip", True, False, False, ["queued"], False, id="in-progress-neutralizes-queued"
            ),
            pytest.param(
                "registry-queued", False, False, False, ["completed", "queued"], False, id="registry-neutralizes-queued"
            ),
            pytest.param("registry-no-queued", False, False, False, ["completed"], False, id="registry-no-queued"),
            pytest.param(
                "registry-edit-fails",
                False,
                False,
                False,
                ["failing-queued", "queued"],
                True,
                id="failing-edit-continues",
            ),
            pytest.param("registry-force", False, True, False, [], False, id="force-still-skips-active-registry"),
            pytest.param("registry-active-push", False, False, True, [], False, id="active-push-skips-same-sha"),
        ],
    )
    async def test_run_build_container_skips_duplicate_and_neutralizes_queued_runs(
        self,
        runner_handler: RunnerHandler,
        mock_pull_request: Mock,
        scenario: str,
        in_progress: bool,
        force: bool,
        active_push: bool,
        queued_specs: list[str],
        expect_exception_logged: bool,
    ) -> None:
        runs: list[Mock] = []
        for idx, spec in enumerate(queued_specs):
            run = Mock(id=10 + idx, spec=["id", "name", "status", "edit"])
            run.name = BUILD_CONTAINER_STR
            run.status = "completed" if spec == "completed" else QUEUED_STR
            if spec == "failing-queued":
                run.edit = Mock(side_effect=GithubException(422, {"message": "unprocessable"}))
            runs.append(run)

        runner_handler.github_webhook.last_commit = Mock(sha="same-sha")
        runner_handler.github_webhook.repository_by_github_app = Mock(
            get_commit=Mock(return_value=Mock(get_check_runs=Mock(return_value=runs)))
        )
        mock_pull_request.head.sha = "same-sha"

        active_task = None
        build_key = ("test/repo", f"pr-{mock_pull_request.number}")
        if not in_progress:
            never = asyncio.Event()
            active_task = asyncio.create_task(never.wait())
            _ACTIVE_CONTAINER_BUILDS[build_key] = _ActiveBuild("same-sha", active_task, push=active_push)

        try:
            with (
                patch.object(
                    runner_handler.check_run_handler,
                    "is_check_run_in_progress",
                    new=AsyncMock(return_value=in_progress),
                ),
                patch.object(
                    runner_handler.check_run_handler, "set_check_in_progress", new=AsyncMock()
                ) as mock_progress,
                patch.object(runner_handler, "run_podman_command", new=AsyncMock()) as mock_podman,
                patch.object(runner_handler, "_checkout_worktree") as mock_checkout,
            ):
                await runner_handler.run_build_container(pull_request=mock_pull_request, force=force)
            if active_task is not None:
                assert not active_task.cancelled()
                assert _ACTIVE_CONTAINER_BUILDS[build_key].task is active_task
        finally:
            if active_task is not None:
                active_task.cancel()
                with suppress(asyncio.CancelledError):
                    await active_task

        mock_podman.assert_not_awaited()
        mock_progress.assert_not_awaited()
        mock_checkout.assert_not_called()
        for spec, run in zip(queued_specs, runs, strict=True):
            if spec == "completed":
                run.edit.assert_not_called()
            else:
                run.edit.assert_called_once()
                if spec == "queued":
                    assert run.edit.call_args.kwargs["status"] == "completed"
                    assert run.edit.call_args.kwargs["conclusion"] == "neutral"
        if expect_exception_logged:
            runner_handler.logger.exception.assert_called_once()
        else:
            runner_handler.logger.exception.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("set_check", [True, False], ids=["with-check", "without-check"])
    async def test_run_build_container_same_sha_push_cancels_and_builds(
        self, runner_handler: RunnerHandler, mock_pull_request: Mock, set_check: bool
    ) -> None:
        """An explicit push for the same sha cancels the running build, builds, pushes, and concludes check."""
        order: list[str] = []
        first_build_started = asyncio.Event()
        never = asyncio.Event()

        async def fake_podman(command: str, **kwargs: Any) -> tuple[bool, str, str]:
            if command.startswith("podman push"):
                order.append("push")
                return True, "success", ""
            order.append("build")
            if len(order) == 1:
                first_build_started.set()
                await never.wait()
            return True, "success", ""

        async def fake_set_success(**kwargs: Any) -> None:
            order.append("set_check_success")

        mock_pull_request.head.sha = "same-sha"
        with (
            patch.object(
                runner_handler.check_run_handler, "is_check_run_in_progress", new=AsyncMock(return_value=False)
            ) as mock_in_progress,
            patch.object(runner_handler.check_run_handler, "set_check_in_progress", new=AsyncMock()) as mock_progress,
            patch.object(
                runner_handler.check_run_handler, "set_check_success", new=AsyncMock(side_effect=fake_set_success)
            ) as mock_set_success,
            patch.object(
                runner_handler.github_webhook, "container_repository_and_tag", return_value="test/repo:latest"
            ),
            patch.object(runner_handler, "_checkout_worktree", return_value=self._worktree_checkout()),
            patch.object(runner_handler, "run_podman_command", new=AsyncMock(side_effect=fake_podman)),
            patch("webhook_server.libs.handlers.runner_handler.send_slack_message"),
        ):
            first_build = asyncio.create_task(runner_handler.run_build_container(pull_request=mock_pull_request))
            await first_build_started.wait()
            await runner_handler.run_build_container(pull_request=mock_pull_request, push=True, set_check=set_check)

        assert first_build.done() and first_build.cancelled()
        assert mock_in_progress.await_count == 1
        assert mock_progress.await_count == 2
        assert order == ["build", "build", "push", "set_check_success"]
        mock_set_success.assert_awaited_once()
        assert _ACTIVE_CONTAINER_BUILDS == {}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("raise_exc", [False, True], ids=["completion", "exception"])
    async def test_run_build_container_deregisters_slot(
        self, runner_handler: RunnerHandler, mock_pull_request: Mock, raise_exc: bool
    ) -> None:
        build_key = ("test/repo", "test/repo:latest")
        registered: list[dict[tuple[str, str], _ActiveBuild]] = []

        async def fake_podman(command: str, **kwargs: Any) -> tuple[bool, str, str]:
            registered.append(dict(_ACTIVE_CONTAINER_BUILDS))
            if raise_exc:
                raise RuntimeError("build exploded")
            return True, "success", ""

        mock_pull_request.head.sha = "sha-slot"
        with (
            patch.object(
                runner_handler.check_run_handler, "is_check_run_in_progress", new=AsyncMock(return_value=False)
            ),
            patch.object(runner_handler.check_run_handler, "set_check_in_progress", new=AsyncMock()),
            patch.object(runner_handler.check_run_handler, "set_check_success", new=AsyncMock()),
            patch.object(
                runner_handler.github_webhook, "container_repository_and_tag", return_value="test/repo:latest"
            ),
            patch.object(runner_handler, "_checkout_worktree", return_value=self._worktree_checkout()),
            patch.object(runner_handler, "run_podman_command", new=AsyncMock(side_effect=fake_podman)),
        ):
            if raise_exc:
                with pytest.raises(RuntimeError, match="build exploded"):
                    await runner_handler.run_build_container(pull_request=mock_pull_request)
            else:
                await runner_handler.run_build_container(pull_request=mock_pull_request)

        assert registered[0][build_key].sha == "sha-slot"
        assert build_key not in _ACTIVE_CONTAINER_BUILDS

    @pytest.mark.asyncio
    async def test_run_build_container_cancelled_build_keeps_replacement_registered(
        self, runner_handler: RunnerHandler, mock_pull_request: Mock
    ) -> None:
        """A cancelled build's finally block must not deregister the build that replaced it."""
        build_key = ("test/repo", "test/repo:latest")
        build_started = asyncio.Event()
        never = asyncio.Event()

        async def fake_podman(command: str, **kwargs: Any) -> tuple[bool, str, str]:
            build_started.set()
            await never.wait()
            return True, "success", ""

        mock_pull_request.head.sha = "sha-old"
        with (
            patch.object(
                runner_handler.check_run_handler, "is_check_run_in_progress", new=AsyncMock(return_value=False)
            ),
            patch.object(runner_handler.check_run_handler, "set_check_in_progress", new=AsyncMock()),
            patch.object(
                runner_handler.github_webhook, "container_repository_and_tag", return_value="test/repo:latest"
            ),
            patch.object(runner_handler, "_checkout_worktree", return_value=self._worktree_checkout()),
            patch.object(runner_handler, "run_podman_command", new=AsyncMock(side_effect=fake_podman)),
        ):
            stale_build = asyncio.create_task(runner_handler.run_build_container(pull_request=mock_pull_request))
            await build_started.wait()
            replacement = asyncio.create_task(never.wait())
            _ACTIVE_CONTAINER_BUILDS[build_key] = _ActiveBuild("sha-new", replacement)
            stale_build.cancel()
            with suppress(asyncio.CancelledError):
                await stale_build
            try:
                assert _ACTIVE_CONTAINER_BUILDS[build_key] == _ActiveBuild("sha-new", replacement)
            finally:
                replacement.cancel()
                with suppress(asyncio.CancelledError):
                    await replacement

    @pytest.mark.asyncio
    async def test_build_lock_helpers(
        self, runner_handler: RunnerHandler, tmp_path: Path, real_build_lock: None
    ) -> None:
        """Lock path hashing, non-blocking acquire/release, and async wait timeout."""
        hashed = RunnerHandler._build_lock_path(("owner/my repo", "pr-17"))
        assert re.fullmatch(r"/tmp/webhook-container-build-[0-9a-f]{16}\.lock", hashed)
        assert RunnerHandler._build_lock_path(("owner/my repo", "pr-17")) == hashed
        assert RunnerHandler._build_lock_path(("owner/my-repo", "pr-17")) != hashed
        assert RunnerHandler._build_lock_path(("owner/my repo", "pr-18")) != hashed
        assert RunnerHandler._build_lock_path(("a/b", "c")) != RunnerHandler._build_lock_path(("a", "b/c"))

        lock_path = str(tmp_path / "pr-1.lock")
        held = RunnerHandler._acquire_build_lock(lock_path)
        assert held is not None
        try:
            assert RunnerHandler._acquire_build_lock(lock_path) is None
        finally:
            RunnerHandler._release_build_lock(held)
        assert held.closed
        reclaimed = RunnerHandler._acquire_build_lock(lock_path)
        assert reclaimed is not None
        RunnerHandler._release_build_lock(reclaimed)

        with patch.object(RunnerHandler, "_acquire_build_lock_blocking", return_value=None) as mock_blocking:
            assert await runner_handler._acquire_build_lock_waiting("/tmp/pr-3.lock", timeout_seconds=7) is None
        mock_blocking.assert_called_once_with("/tmp/pr-3.lock", 7)

    def test_pushed_marker_and_signature_helpers(
        self, runner_handler: RunnerHandler, tmp_path: Path, real_pushed_marker: None
    ) -> None:
        """Pushed markers compare full signature, expire past timeout, and include destination/dockerfile."""
        lock_path = str(tmp_path / "pr-4.lock")
        sig = RunnerHandler._push_signature("sha-same", "", [], PUSH_DESTINATION)
        assert RunnerHandler._was_pushed(lock_path, sig) is False

        RunnerHandler._record_pushed(lock_path, sig)
        assert RunnerHandler._was_pushed(lock_path, sig) is True
        assert (
            RunnerHandler._was_pushed(lock_path, RunnerHandler._push_signature("sha-newer", "", [], PUSH_DESTINATION))
            is False
        )

        marker = Path(RunnerHandler._pushed_marker_path(lock_path))
        expired_at = time.time() - CONTAINER_COMMAND_TIMEOUT_SECONDS - 1
        os.utime(marker, (expired_at, expired_at))
        assert RunnerHandler._was_pushed(lock_path, sig) is False

        assert sig != RunnerHandler._push_signature("sha-same", "--extra-arg", [], PUSH_DESTINATION)
        assert sig != RunnerHandler._push_signature("sha-same", "", ["ARG1=1"], PUSH_DESTINATION)
        assert sig != RunnerHandler._push_signature("sha-same", "", [], "ghcr.io/org/other:latest:")
        assert sig != RunnerHandler._push_signature("sha-same", "", [], "ghcr.io/org/repo:v1:")

        runner_handler.github_webhook.container_repository = "ghcr.io/org/repo"
        runner_handler.github_webhook.container_tag = "v1"
        runner_handler.github_webhook.dockerfile = "docker/Dockerfile.custom"
        assert runner_handler._push_destination() == "ghcr.io/org/repo:v1:docker/Dockerfile.custom"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("push", "force", "write_meta", "expected_log_suffix"),
        [
            pytest.param(True, False, False, "to run the requested push", id="push-waits"),
            pytest.param(False, True, False, "to run the requested retest", id="force-waits-no-meta"),
            pytest.param(False, True, True, "to run the requested retest", id="force-waits-with-meta"),
        ],
    )
    async def test_run_build_container_push_or_force_waits_for_lock_and_builds(
        self,
        runner_handler: RunnerHandler,
        mock_pull_request: Mock,
        tmp_path: Path,
        push: bool,
        force: bool,
        write_meta: bool,
        expected_log_suffix: str,
    ) -> None:
        """An explicit push or retest (force=True) waits for another worker's lock without cancelling it."""
        mock_pull_request.head.sha = "sha-locked"
        lock_path = (
            str(tmp_path / "pr123.lock")
            if write_meta
            else RunnerHandler._build_lock_path(("test/repo", "test/repo:latest"))
        )
        if write_meta:
            RunnerHandler._write_build_meta(
                lock_path=lock_path, token="tok-old", sha="sha-locked", push=False, is_merged=False, pid=111, pgid=222
            )

        with (
            patch.object(RunnerHandler, "_build_lock_path", return_value=lock_path),
            patch.object(RunnerHandler, "_acquire_build_lock", return_value=None),
            patch.object(RunnerHandler, "_kill_process_group") as mock_kill_pg,
            patch.object(
                runner_handler, "_acquire_build_lock_waiting", new=AsyncMock(return_value=io.StringIO())
            ) as mock_waiting,
            patch.object(
                runner_handler.check_run_handler, "is_check_run_in_progress", new=AsyncMock(return_value=force)
            ) as mock_in_progress,
            patch.object(runner_handler.check_run_handler, "set_check_in_progress", new=AsyncMock()),
            patch.object(runner_handler.check_run_handler, "set_check_success", new=AsyncMock()) as mock_success,
            patch.object(
                runner_handler.github_webhook, "container_repository_and_tag", return_value="test/repo:latest"
            ),
            patch.object(runner_handler, "_checkout_worktree", return_value=self._worktree_checkout()),
            patch.object(
                runner_handler, "run_podman_command", new=AsyncMock(return_value=(True, "success", ""))
            ) as mock_podman,
            patch("webhook_server.libs.handlers.runner_handler.send_slack_message"),
        ):
            await runner_handler.run_build_container(pull_request=mock_pull_request, push=push, force=force)

        mock_kill_pg.assert_not_called()
        mock_waiting.assert_awaited_once_with(lock_path)
        if force:
            mock_in_progress.assert_not_awaited()
        commands = [call.kwargs["command"] for call in mock_podman.await_args_list]
        assert len([cmd for cmd in commands if cmd.startswith("podman build")]) == 1
        assert len([cmd for cmd in commands if cmd.startswith("podman push")]) == (1 if push else 0)
        mock_success.assert_awaited_once()
        runner_handler.logger.info.assert_any_call(
            f"[TEST] {BUILD_CONTAINER_STR} is running in another worker; waiting up to "
            f"{CONTAINER_COMMAND_TIMEOUT_SECONDS}s {expected_log_suffix}"
        )
        assert _ACTIVE_CONTAINER_BUILDS == {}

    @pytest.mark.asyncio
    async def test_run_build_container_stale_event_skips_without_cancelling(
        self, runner_handler: RunnerHandler, mock_pull_request: Mock
    ) -> None:
        """An event for an older sha must not cancel the build running on the current head."""
        build_key = ("test/repo", f"pr-{mock_pull_request.number}")
        # A revision build arg makes the sha come from its own lookup, which can lag the head sha
        runner_handler.github_webhook.container_build_args = ["REV={revision}"]
        runner_handler.github_webhook.last_commit = Mock(sha="sha-stale")
        never = asyncio.Event()
        active_build = asyncio.create_task(never.wait())
        _ACTIVE_CONTAINER_BUILDS[build_key] = _ActiveBuild("sha-head", active_build)
        try:
            with (
                # revision lookup -> stale sha, head lookup -> the sha the running build uses,
                # then _complete_queued_build_check calls get_commit and list(get_check_runs())
                patch(
                    "webhook_server.libs.handlers.runner_handler.github_api_call",
                    new=AsyncMock(side_effect=["sha-stale", "sha-head", Mock(), []]),
                ),
                patch.object(runner_handler.check_run_handler, "set_check_in_progress", new=AsyncMock()),
                patch.object(runner_handler, "run_podman_command", new=AsyncMock()) as mock_podman,
            ):
                await runner_handler.run_build_container(pull_request=mock_pull_request)
                assert not active_build.cancelled()
                assert _ACTIVE_CONTAINER_BUILDS[build_key] == _ActiveBuild("sha-head", active_build)
        finally:
            active_build.cancel()
            with suppress(asyncio.CancelledError):
                await active_build

        mock_podman.assert_not_awaited()
        runner_handler.logger.info.assert_any_call(
            "[TEST] Event for sha-stale is not the current head (sha-head), not cancelling the build for sha-head"
        )

    @pytest.mark.asyncio
    async def test_run_build_container_newer_commit_does_not_cancel_push_build(
        self, runner_handler: RunnerHandler, mock_pull_request: Mock
    ) -> None:
        """A newer commit waits for the running push build instead of cancelling it or building alongside."""
        build_key = ("test/repo", "test/repo:latest")
        order: list[str] = []
        push_build_started = asyncio.Event()
        release_push_build = asyncio.Event()

        async def fake_podman(command: str, **kwargs: Any) -> tuple[bool, str, str]:
            order.append("push" if command.startswith("podman push") else "build")
            if len(order) == 1:
                push_build_started.set()
                await release_push_build.wait()  # the newer commit's build must not cancel this one
            return True, "success", ""

        mock_pull_request.head.sha = "sha-old"
        with (
            patch.object(
                runner_handler.github_webhook, "container_repository_and_tag", return_value="test/repo:latest"
            ),
            patch.object(runner_handler, "_checkout_worktree", return_value=self._worktree_checkout()),
            patch.object(runner_handler, "run_podman_command", new=AsyncMock(side_effect=fake_podman)),
            patch("webhook_server.libs.handlers.runner_handler.send_slack_message"),
        ):
            push_build = asyncio.create_task(
                runner_handler.run_build_container(pull_request=mock_pull_request, push=True, set_check=False)
            )
            newer_build = None
            try:
                await push_build_started.wait()
                mock_pull_request.head.sha = "sha-new"
                newer_build = asyncio.create_task(
                    runner_handler.run_build_container(pull_request=mock_pull_request, set_check=False)
                )
                # The head-sha lookup runs in a thread, so the newer commit needs more than one loop
                # turn to reach the build guard; it must park there instead of building alongside.
                for _ in range(1000):
                    if _ACTIVE_CONTAINER_BUILDS[build_key].sha == "sha-new":
                        break
                    await asyncio.sleep(0)
                assert _ACTIVE_CONTAINER_BUILDS[build_key].sha == "sha-new"
                assert not push_build.done()
                assert not newer_build.done()
                assert order == ["build"]
                release_push_build.set()
                await newer_build
                await push_build
            finally:
                release_push_build.set()
                if newer_build is not None:
                    newer_build.cancel()
                    with suppress(asyncio.CancelledError):
                        await newer_build
                push_build.cancel()
                with suppress(asyncio.CancelledError):
                    await push_build

        assert not push_build.cancelled()
        # One build at a time: the push build finished publishing before the new commit started
        assert order == ["build", "push", "build"]
        runner_handler.logger.info.assert_any_call(
            f"[TEST] {BUILD_CONTAINER_STR} for sha-old is publishing; waiting for it before building sha-new"
        )
        assert _ACTIVE_CONTAINER_BUILDS == {}

    @pytest.mark.asyncio
    async def test_run_build_container_push_skips_when_commit_already_pushed(
        self, runner_handler: RunnerHandler, mock_pull_request: Mock
    ) -> None:
        """A push whose commit another worker already published concludes the check without building."""
        mock_pull_request.head.sha = "sha-pushed"
        lock_path = RunnerHandler._build_lock_path(("test/repo", f"pr-{mock_pull_request.number}"))

        with (
            patch.object(RunnerHandler, "_was_pushed", return_value=True) as mock_was_pushed,
            patch.object(runner_handler.check_run_handler, "set_check_success", new=AsyncMock()) as mock_success,
            patch.object(runner_handler, "run_podman_command", new=AsyncMock()) as mock_podman,
            patch.object(runner_handler, "_checkout_worktree") as mock_checkout,
        ):
            await runner_handler.run_build_container(pull_request=mock_pull_request, push=True)

        mock_was_pushed.assert_called_once_with(
            lock_path, RunnerHandler._push_signature("sha-pushed", "", [], runner_handler._push_destination())
        )
        mock_podman.assert_not_awaited()
        mock_checkout.assert_not_called()
        mock_success.assert_awaited_once_with(
            name=BUILD_CONTAINER_STR, output={"title": "Build container", "summary": "", "text": None}
        )
        runner_handler.logger.info.assert_any_call(
            f"[TEST] {BUILD_CONTAINER_STR} for sha-pushed was already pushed by a concurrent request; not rebuilding it"
        )
        assert _ACTIVE_CONTAINER_BUILDS == {}

    @pytest.mark.asyncio
    async def test_run_build_container_push_records_the_pushed_sha(
        self, runner_handler: RunnerHandler, mock_pull_request: Mock
    ) -> None:
        """A successful push records its commit so a later push for the same sha is not repeated."""
        mock_pull_request.head.sha = "sha-published"
        lock_path = RunnerHandler._build_lock_path(("test/repo", "test/repo:latest"))

        with (
            patch.object(RunnerHandler, "_record_pushed") as mock_record_pushed,
            patch.object(
                runner_handler.check_run_handler, "is_check_run_in_progress", new=AsyncMock(return_value=False)
            ),
            patch.object(runner_handler.check_run_handler, "set_check_in_progress", new=AsyncMock()),
            patch.object(runner_handler.check_run_handler, "set_check_success", new=AsyncMock()),
            patch.object(
                runner_handler.github_webhook, "container_repository_and_tag", return_value="test/repo:latest"
            ),
            patch.object(runner_handler, "_checkout_worktree", return_value=self._worktree_checkout()),
            patch.object(
                runner_handler, "run_podman_command", new=AsyncMock(return_value=(True, "success", ""))
            ) as mock_podman,
            patch("webhook_server.libs.handlers.runner_handler.send_slack_message"),
        ):
            await runner_handler.run_build_container(pull_request=mock_pull_request, push=True)

        commands = [call.kwargs["command"] for call in mock_podman.await_args_list]
        assert len([cmd for cmd in commands if cmd.startswith("podman push")]) == 1
        mock_record_pushed.assert_called_once_with(
            lock_path, RunnerHandler._push_signature("sha-published", "", [], runner_handler._push_destination())
        )

    @pytest.mark.parametrize(
        "variant",
        [
            {"command_args": "--extra-arg"},
            {"container_build_args": ["ARG1=1"]},
            {"container_repository": "ghcr.io/new/repo"},
        ],
        ids=["command_args", "container_build_args", "destination_change"],
    )
    @pytest.mark.asyncio
    async def test_run_build_container_push_with_changed_signature_is_not_skipped(
        self, runner_handler: RunnerHandler, mock_pull_request: Mock, variant: dict[str, Any]
    ) -> None:
        """A push for the same sha with different args or destination publishes a new image."""
        mock_pull_request.head.sha = "sha-pushed"
        published = RunnerHandler._push_signature("sha-pushed", "", [], runner_handler._push_destination())
        runner_handler.github_webhook.container_build_args = variant.get("container_build_args", [])
        if "container_repository" in variant:
            runner_handler.github_webhook.container_repository = variant["container_repository"]

        with (
            patch.object(RunnerHandler, "_was_pushed", side_effect=lambda _, signature: signature == published),
            patch.object(runner_handler.check_run_handler, "set_check_success", new=AsyncMock()),
            patch.object(runner_handler.check_run_handler, "set_check_in_progress", new=AsyncMock()),
            patch.object(
                runner_handler.check_run_handler, "is_check_run_in_progress", new=AsyncMock(return_value=False)
            ),
            patch.object(
                runner_handler.github_webhook, "container_repository_and_tag", return_value="test/repo:latest"
            ),
            patch.object(runner_handler, "_checkout_worktree", return_value=self._worktree_checkout()),
            patch.object(
                runner_handler, "run_podman_command", new=AsyncMock(return_value=(True, "success", ""))
            ) as mock_podman,
            patch("webhook_server.libs.handlers.runner_handler.send_slack_message"),
        ):
            await runner_handler.run_build_container(
                pull_request=mock_pull_request, push=True, command_args=variant.get("command_args", "")
            )

        commands = [call.kwargs["command"] for call in mock_podman.await_args_list]
        assert len([cmd for cmd in commands if cmd.startswith("podman build")]) == 1
        assert len([cmd for cmd in commands if cmd.startswith("podman push")]) == 1

    @pytest.mark.asyncio
    async def test_run_build_container_builds_when_the_publishing_push_wait_times_out(
        self, runner_handler: RunnerHandler, mock_pull_request: Mock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A publishing push that never finishes is logged and the newer commit still builds."""
        build_key = ("test/repo", "test/repo:latest")
        mock_pull_request.head.sha = "sha-new"
        never = asyncio.Event()
        publishing = asyncio.create_task(never.wait())
        _ACTIVE_CONTAINER_BUILDS[build_key] = _ActiveBuild("sha-old", publishing, push=True)
        monkeypatch.setattr("webhook_server.libs.handlers.runner_handler.CONTAINER_COMMAND_TIMEOUT_SECONDS", 0.05)
        try:
            with (
                patch.object(
                    runner_handler.check_run_handler, "is_check_run_in_progress", new=AsyncMock(return_value=False)
                ),
                patch.object(runner_handler.check_run_handler, "set_check_in_progress", new=AsyncMock()),
                patch.object(runner_handler.check_run_handler, "set_check_success", new=AsyncMock()),
                patch.object(
                    runner_handler.github_webhook, "container_repository_and_tag", return_value="test/repo:latest"
                ),
                patch.object(runner_handler, "_checkout_worktree", return_value=self._worktree_checkout()),
                patch.object(
                    runner_handler, "run_podman_command", new=AsyncMock(return_value=(True, "success", ""))
                ) as mock_podman,
            ):
                await runner_handler.run_build_container(pull_request=mock_pull_request)
        finally:
            publishing.cancel()
            with suppress(asyncio.CancelledError):
                await publishing

        assert mock_podman.await_count == 1
        assert mock_podman.await_args_list[0].kwargs["command"].startswith("podman build")
        runner_handler.logger.error.assert_any_call(
            f"[TEST] The publishing {BUILD_CONTAINER_STR} did not finish within 0.05s; building sha-new anyway"
        )
        assert _ACTIVE_CONTAINER_BUILDS == {}

    @pytest.mark.parametrize("set_check", [True, False])
    @pytest.mark.asyncio
    async def test_run_build_container_lock_timeout_fails_loudly(
        self, runner_handler: RunnerHandler, mock_pull_request: Mock, set_check: bool
    ) -> None:
        """A requested push that cannot take the lock reports it instead of silently neutralising the check."""
        mock_pull_request.head.sha = "sha-locked"
        lock_path = RunnerHandler._build_lock_path(("test/repo", f"pr-{mock_pull_request.number}"))
        queued_run = Mock(id=30, spec=["id", "name", "status", "edit"])
        queued_run.name = BUILD_CONTAINER_STR
        queued_run.status = QUEUED_STR
        runner_handler.github_webhook.last_commit = Mock(sha="sha-locked")
        runner_handler.github_webhook.repository_by_github_app = Mock(
            get_commit=Mock(return_value=Mock(get_check_runs=Mock(return_value=[queued_run])))
        )
        notify = (
            f"Timed out after {CONTAINER_COMMAND_TIMEOUT_SECONDS}s waiting for the build already running "
            f"for this PR; the requested push for sha-locked was not run"
        )

        with (
            patch("webhook_server.libs.handlers.runner_handler.github_api_call", new=inline_github_api_call),
            patch.object(RunnerHandler, "_acquire_build_lock", return_value=None),
            patch.object(
                runner_handler, "_acquire_build_lock_waiting", new=AsyncMock(return_value=None)
            ) as mock_waiting,
            patch.object(runner_handler.check_run_handler, "set_check_failure", new=AsyncMock()) as mock_failure,
            patch.object(runner_handler, "run_podman_command", new=AsyncMock()) as mock_podman,
        ):
            await runner_handler.run_build_container(pull_request=mock_pull_request, push=True, set_check=set_check)

        mock_waiting.assert_awaited_once_with(lock_path)
        mock_pull_request.create_issue_comment.assert_called_once_with(notify)
        mock_podman.assert_not_awaited()
        runner_handler.logger.error.assert_any_call(f"[TEST] {notify}")
        if set_check:
            mock_failure.assert_awaited_once_with(
                name=BUILD_CONTAINER_STR, output={"title": "Build container", "summary": "", "text": notify}
            )
        else:
            # The /build-and-push-container path concludes no check, but must not pass silently either
            mock_failure.assert_not_awaited()
        # The run this event queued must reach a conclusion, or the merge gate keeps seeing it as
        # queued forever; the failure above is reported separately, so neutral is the honest outcome
        # for this duplicate run.
        queued_run.edit.assert_called_once()
        assert _ACTIVE_CONTAINER_BUILDS == {}

    @pytest.mark.asyncio
    async def test_run_build_container_build_after_publishing_overrun_cannot_lock_fails_loudly(
        self, runner_handler: RunnerHandler, mock_pull_request: Mock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A newer commit that waited out a publishing build is not neutralised when it still cannot lock."""
        build_key = ("test/repo", f"pr-{mock_pull_request.number}")
        mock_pull_request.head.sha = "sha-new"
        never = asyncio.Event()
        publishing = asyncio.create_task(never.wait())
        _ACTIVE_CONTAINER_BUILDS[build_key] = _ActiveBuild("sha-old", publishing, push=True)
        notify = (
            "Timed out after 0.05s waiting for the build already running for this PR; "
            "this build for sha-new was not run"
        )
        monkeypatch.setattr("webhook_server.libs.handlers.runner_handler.CONTAINER_COMMAND_TIMEOUT_SECONDS", 0.05)
        try:
            with (
                patch("webhook_server.libs.handlers.runner_handler.github_api_call", new=inline_github_api_call),
                patch.object(RunnerHandler, "_acquire_build_lock", return_value=None),
                patch.object(
                    runner_handler, "_acquire_build_lock_waiting", new=AsyncMock(return_value=None)
                ) as mock_waiting,
                patch.object(runner_handler.check_run_handler, "set_check_failure", new=AsyncMock()) as mock_failure,
                patch.object(runner_handler, "run_podman_command", new=AsyncMock()) as mock_podman,
            ):
                await runner_handler.run_build_container(pull_request=mock_pull_request)
                # The publishing build is left alone: it is waited for, never cancelled
                assert not publishing.done()
        finally:
            publishing.cancel()
            with suppress(asyncio.CancelledError):
                await publishing

        mock_waiting.assert_awaited_once_with(RunnerHandler._build_lock_path(build_key))
        mock_pull_request.create_issue_comment.assert_called_once_with(notify)
        mock_podman.assert_not_awaited()
        mock_failure.assert_awaited_once_with(
            name=BUILD_CONTAINER_STR, output={"title": "Build container", "summary": "", "text": notify}
        )
        assert _ACTIVE_CONTAINER_BUILDS == {}

    @pytest.mark.asyncio
    async def test_run_build_container_lock_timeout_comment_failure_still_fails_the_check(
        self, runner_handler: RunnerHandler, mock_pull_request: Mock
    ) -> None:
        """A rejected timeout comment must not strand the check run or the queued duplicate run."""
        mock_pull_request.head.sha = "sha-locked"
        queued_run = Mock(id=31, spec=["id", "name", "status", "edit"])
        queued_run.name = BUILD_CONTAINER_STR
        queued_run.status = QUEUED_STR
        runner_handler.github_webhook.last_commit = Mock(sha="sha-locked")
        runner_handler.github_webhook.repository_by_github_app = Mock(
            get_commit=Mock(return_value=Mock(get_check_runs=Mock(return_value=[queued_run])))
        )
        notify = (
            f"Timed out after {CONTAINER_COMMAND_TIMEOUT_SECONDS}s waiting for the build already running "
            f"for this PR; the requested push for sha-locked was not run"
        )
        mock_pull_request.create_issue_comment = Mock(side_effect=GithubException(403, "API error", {}))

        with (
            patch("webhook_server.libs.handlers.runner_handler.github_api_call", new=inline_github_api_call),
            patch.object(RunnerHandler, "_acquire_build_lock", return_value=None),
            patch.object(runner_handler, "_acquire_build_lock_waiting", new=AsyncMock(return_value=None)),
            patch.object(runner_handler.check_run_handler, "set_check_failure", new=AsyncMock()) as mock_failure,
            patch.object(runner_handler, "run_podman_command", new=AsyncMock()) as mock_podman,
        ):
            await runner_handler.run_build_container(pull_request=mock_pull_request, push=True)

        mock_pull_request.create_issue_comment.assert_called_once_with(notify)
        mock_failure.assert_awaited_once_with(
            name=BUILD_CONTAINER_STR, output={"title": "Build container", "summary": "", "text": notify}
        )
        runner_handler.logger.exception.assert_any_call("[TEST] Failed to report the container build timeout on the PR")
        queued_run.edit.assert_called_once()
        mock_podman.assert_not_awaited()
        assert _ACTIVE_CONTAINER_BUILDS == {}

    @pytest.mark.asyncio
    async def test_complete_queued_build_check_uses_github_app_not_last_commit(
        self, runner_handler: RunnerHandler
    ) -> None:
        """_complete_queued_build_check fetches check runs via repository_by_github_app, not last_commit (#1306)."""
        queued_run = Mock(id=55, spec=["id", "name", "status", "edit"])
        queued_run.name = BUILD_CONTAINER_STR
        queued_run.status = QUEUED_STR
        app_commit = Mock(get_check_runs=Mock(return_value=[queued_run]))
        repo_by_app = Mock(get_commit=Mock(return_value=app_commit))
        runner_handler.github_webhook.last_commit = Mock(sha="sha-1306", get_check_runs=Mock())
        runner_handler.github_webhook.repository_by_github_app = repo_by_app

        with patch("webhook_server.libs.handlers.runner_handler.github_api_call", new=inline_github_api_call):
            await runner_handler._complete_queued_build_check()

        repo_by_app.get_commit.assert_called_once_with("sha-1306")
        app_commit.get_check_runs.assert_called_once_with()
        queued_run.edit.assert_called_once()
        assert queued_run.edit.call_args.kwargs["status"] == "completed"
        assert queued_run.edit.call_args.kwargs["conclusion"] == "neutral"
        runner_handler.github_webhook.last_commit.get_check_runs.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("initial_pgid", "refreshed_pgid", "expected_pgid"),
        [
            pytest.param(222, None, 222, id="pgid-present"),
            pytest.param(None, 333, 333, id="pgid-refreshed-after-cancel"),
        ],
    )
    async def test_run_build_container_cross_worker_superseded_sha_kills_and_builds(
        self,
        runner_handler: RunnerHandler,
        mock_pull_request: Mock,
        tmp_path: Path,
        initial_pgid: int | None,
        refreshed_pgid: int | None,
        expected_pgid: int,
    ) -> None:
        """Cross-worker superseded SHA writes .cancel, kills active pgid (refreshing if None), waits, and builds."""
        lock_path = str(tmp_path / "pr123.lock")
        RunnerHandler._write_build_meta(
            lock_path=lock_path, token="tok-old", sha="sha-old", push=False, is_merged=False, pid=111, pgid=initial_pgid
        )
        mock_pull_request.head.sha = "sha-new"
        cancel_token_seen: list[str] = []
        orig_write_cancel = RunnerHandler._write_cancel_marker

        def write_cancel_hook(path: str, token: str, **_kwargs: Any) -> None:
            orig_write_cancel(path, token)
            if refreshed_pgid is not None:
                RunnerHandler._update_build_meta_pgid(path, token, refreshed_pgid)

        async def wait_for_lock(path: str) -> io.StringIO:
            cancel_token_seen.append(Path(RunnerHandler._cancel_path(path)).read_text(encoding="utf-8"))
            return io.StringIO()

        with (
            patch.object(RunnerHandler, "_build_lock_path", return_value=lock_path),
            patch.object(RunnerHandler, "_acquire_build_lock", return_value=None),
            patch.object(RunnerHandler, "_write_cancel_marker", side_effect=write_cancel_hook),
            patch.object(RunnerHandler, "_kill_process_group") as mock_kill_pg,
            patch.object(
                runner_handler, "_acquire_build_lock_waiting", new=AsyncMock(side_effect=wait_for_lock)
            ) as mock_waiting,
            patch.object(runner_handler, "_complete_queued_build_check", new=AsyncMock()) as mock_complete_queued,
            patch.object(
                runner_handler.check_run_handler, "is_check_run_in_progress", new=AsyncMock(return_value=False)
            ),
            patch.object(runner_handler.check_run_handler, "set_check_in_progress", new=AsyncMock()),
            patch.object(runner_handler.check_run_handler, "set_check_success", new=AsyncMock()) as mock_success,
            patch.object(
                runner_handler.github_webhook, "container_repository_and_tag", return_value="test/repo:latest"
            ),
            patch.object(runner_handler, "_checkout_worktree", return_value=self._worktree_checkout()),
            patch.object(
                runner_handler, "run_podman_command", new=AsyncMock(return_value=(True, "success", ""))
            ) as mock_podman,
        ):
            await runner_handler.run_build_container(pull_request=mock_pull_request)

        assert cancel_token_seen == ["tok-old"]
        mock_kill_pg.assert_called_once_with(
            expected_pgid,
            expected_starttime=None,
            logger=runner_handler.logger,
            log_prefix=runner_handler.log_prefix,
        )
        mock_waiting.assert_awaited_once_with(lock_path)
        mock_complete_queued.assert_not_awaited()
        assert mock_podman.await_count == 1
        mock_success.assert_awaited_once()
        assert _ACTIVE_CONTAINER_BUILDS == {}

    @pytest.mark.asyncio
    async def test_run_build_container_cross_worker_same_sha_skips_and_neutralizes_queued_run(
        self, runner_handler: RunnerHandler, mock_pull_request: Mock, tmp_path: Path
    ) -> None:
        """Cross-worker same SHA skips as duplicate and concludes the queued check run as neutral (#1307)."""
        lock_path = str(tmp_path / "pr123.lock")
        RunnerHandler._write_build_meta(
            lock_path=lock_path,
            token="tok-old",
            sha="same-sha",
            push=False,
            is_merged=False,
            pid=111,
            pgid=222,
        )
        queued_run = Mock(id=40, spec=["id", "name", "status", "edit"])
        queued_run.name = BUILD_CONTAINER_STR
        queued_run.status = QUEUED_STR
        runner_handler.github_webhook.last_commit = Mock(sha="same-sha")
        runner_handler.github_webhook.repository_by_github_app = Mock(
            get_commit=Mock(return_value=Mock(get_check_runs=Mock(return_value=[queued_run])))
        )
        mock_pull_request.head.sha = "same-sha"

        with (
            patch.object(RunnerHandler, "_build_lock_path", return_value=lock_path),
            patch.object(RunnerHandler, "_acquire_build_lock", return_value=None),
            patch.object(RunnerHandler, "_kill_process_group") as mock_kill_pg,
            patch.object(runner_handler, "_acquire_build_lock_waiting", new=AsyncMock()) as mock_waiting,
            patch.object(runner_handler, "run_podman_command", new=AsyncMock()) as mock_podman,
        ):
            await runner_handler.run_build_container(pull_request=mock_pull_request)

        mock_kill_pg.assert_not_called()
        assert not Path(RunnerHandler._cancel_path(lock_path)).exists()
        mock_waiting.assert_not_awaited()
        mock_podman.assert_not_awaited()
        queued_run.edit.assert_called_once()
        assert queued_run.edit.call_args.kwargs["status"] == "completed"
        assert queued_run.edit.call_args.kwargs["conclusion"] == "neutral"
        assert _ACTIVE_CONTAINER_BUILDS == {}

    @pytest.mark.asyncio
    async def test_run_build_container_superseded_during_build_exits_cleanly_without_alerts(
        self, runner_handler: RunnerHandler, mock_pull_request: Mock, tmp_path: Path
    ) -> None:
        """A build superseded via .cancel during podman build exits silently with no bug-fix or alerts (#1307)."""
        lock_path = str(tmp_path / "pr123.lock")
        mock_pull_request.head.sha = "sha-old"

        async def fake_run_command(command: str, **kwargs: Any) -> tuple[bool, str, str]:
            meta = RunnerHandler._read_build_meta(lock_path)
            assert meta is not None
            RunnerHandler._write_cancel_marker(lock_path, str(meta["token"]))
            return False, "", BOOT_ID_MISMATCH_ERROR

        with (
            patch.object(RunnerHandler, "_build_lock_path", return_value=lock_path),
            patch(
                "webhook_server.libs.handlers.runner_handler.run_command",
                new=AsyncMock(side_effect=fake_run_command),
            ),
            patch.object(runner_handler, "fix_podman_bug") as mock_fix_podman,
            patch.object(
                runner_handler.check_run_handler, "is_check_run_in_progress", new=AsyncMock(return_value=False)
            ),
            patch.object(runner_handler.check_run_handler, "set_check_in_progress", new=AsyncMock()),
            patch.object(runner_handler.check_run_handler, "set_check_failure", new=AsyncMock()) as mock_set_failure,
            patch.object(runner_handler.check_run_handler, "set_check_success", new=AsyncMock()) as mock_set_success,
            patch.object(
                runner_handler.github_webhook, "container_repository_and_tag", return_value="test/repo:latest"
            ),
            patch.object(runner_handler, "_checkout_worktree", return_value=self._worktree_checkout()),
            patch("webhook_server.libs.handlers.runner_handler.send_slack_message") as mock_send_slack,
        ):
            await runner_handler.run_build_container(pull_request=mock_pull_request, push=True)

        mock_fix_podman.assert_not_called()
        mock_set_failure.assert_not_awaited()
        mock_set_success.assert_not_awaited()
        mock_pull_request.create_issue_comment.assert_not_called()
        mock_send_slack.assert_not_called()
        assert not Path(RunnerHandler._meta_path(lock_path)).exists()
        assert not Path(RunnerHandler._cancel_path(lock_path)).exists()
        assert _ACTIVE_CONTAINER_BUILDS == {}

    @pytest.mark.asyncio
    async def test_run_build_container_merged_pr2_kills_in_process_pr1_on_same_tag(
        self, runner_handler: RunnerHandler
    ) -> None:
        """Newer merged PR2 targeting the same tag kills in-process PR1 silently and runs PR2 (#1308)."""
        pr1 = Mock(number=1, merge_commit_sha="1111111", create_issue_comment=Mock())
        pr2 = Mock(number=2, merge_commit_sha="2222222", create_issue_comment=Mock())
        pr1_started = asyncio.Event()
        never = asyncio.Event()
        podman_calls: list[str] = []

        async def fake_podman(command: str, **kwargs: Any) -> tuple[bool, str, str]:
            podman_calls.append(command)
            if len(podman_calls) == 1:
                pr1_started.set()
                await never.wait()
            return True, "success", ""

        with (
            patch("webhook_server.libs.handlers.runner_handler.github_api_call", new=inline_github_api_call),
            patch.object(
                runner_handler.github_webhook, "container_repository_and_tag", return_value="test/repo:latest"
            ),
            patch.object(runner_handler, "_commit_relation", new=AsyncMock(return_value="newer")),
            patch.object(runner_handler, "_checkout_worktree", return_value=self._worktree_checkout()),
            patch.object(runner_handler, "run_podman_command", new=AsyncMock(side_effect=fake_podman)),
            patch("webhook_server.libs.handlers.runner_handler.send_slack_message") as mock_send_slack,
        ):
            pr1_task = asyncio.create_task(
                runner_handler.run_build_container(pull_request=pr1, is_merged=True, push=True, set_check=False)
            )
            await pr1_started.wait()
            await runner_handler.run_build_container(pull_request=pr2, is_merged=True, push=True, set_check=False)

        assert pr1_task.done()
        assert pr1_task.cancelled()
        pr1.create_issue_comment.assert_not_called()
        pr2.create_issue_comment.assert_called_once_with("New container for test/repo:latest published")
        mock_send_slack.assert_called_once()
        assert len([cmd for cmd in podman_calls if cmd.startswith("podman build")]) == 2
        assert len([cmd for cmd in podman_calls if cmd.startswith("podman push")]) == 1
        assert _ACTIVE_CONTAINER_BUILDS == {}

    @pytest.mark.asyncio
    async def test_run_build_container_merged_pr2_kills_cross_worker_pr1_on_same_tag(
        self, runner_handler: RunnerHandler, tmp_path: Path
    ) -> None:
        """Merged PR2 targeting the same tag kills a cross-worker PR1 build via .cancel/pgid and runs PR2 (#1308)."""
        lock_path = str(tmp_path / "latest.lock")
        RunnerHandler._write_build_meta(
            lock_path=lock_path,
            token="tok-pr1",
            sha="1111111",
            push=True,
            is_merged=True,
            pid=300,
            pgid=400,
        )
        pr2 = Mock(number=2, merge_commit_sha="2222222", create_issue_comment=Mock())
        cancel_token_seen: list[str] = []

        async def wait_for_lock(path: str) -> io.StringIO:
            cancel_token_seen.append(Path(RunnerHandler._cancel_path(path)).read_text(encoding="utf-8"))
            return io.StringIO()

        with (
            patch("webhook_server.libs.handlers.runner_handler.github_api_call", new=inline_github_api_call),
            patch.object(RunnerHandler, "_build_lock_path", return_value=lock_path),
            patch.object(RunnerHandler, "_acquire_build_lock", return_value=None),
            patch.object(RunnerHandler, "_kill_process_group") as mock_kill_pg,
            patch.object(
                runner_handler, "_acquire_build_lock_waiting", new=AsyncMock(side_effect=wait_for_lock)
            ) as mock_waiting,
            patch.object(
                runner_handler.github_webhook, "container_repository_and_tag", return_value="test/repo:latest"
            ),
            patch.object(runner_handler, "_commit_relation", new=AsyncMock(return_value="newer")),
            patch.object(runner_handler, "_checkout_worktree", return_value=self._worktree_checkout()),
            patch.object(
                runner_handler, "run_podman_command", new=AsyncMock(return_value=(True, "success", ""))
            ) as mock_podman,
            patch("webhook_server.libs.handlers.runner_handler.send_slack_message"),
        ):
            await runner_handler.run_build_container(pull_request=pr2, is_merged=True, push=True, set_check=False)

        assert cancel_token_seen == ["tok-pr1"]
        mock_kill_pg.assert_called_once_with(
            400,
            expected_starttime=None,
            logger=runner_handler.logger,
            log_prefix=runner_handler.log_prefix,
        )
        mock_waiting.assert_awaited_once_with(lock_path)
        assert any(call.kwargs["command"].startswith("podman build") for call in mock_podman.await_args_list)
        assert _ACTIVE_CONTAINER_BUILDS == {}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("active_sha", "incoming_sha"),
        [
            pytest.param("2222222", "1111111", id="older-ancestor"),
            pytest.param("1111111", "1111111", id="same-sha-redelivery"),
        ],
    )
    async def test_run_build_container_merged_older_or_same_sha_skips(
        self, runner_handler: RunnerHandler, active_sha: str, incoming_sha: str
    ) -> None:
        """An older or redelivered merged PR skips without cancelling the running build (#1308)."""
        build_key = ("test/repo", "test/repo:latest")
        never = asyncio.Event()
        active_build = asyncio.create_task(never.wait())
        _ACTIVE_CONTAINER_BUILDS[build_key] = _ActiveBuild(active_sha, active_build, push=True)
        pr = Mock(number=1, merge_commit_sha=incoming_sha)
        try:
            with (
                patch("webhook_server.libs.handlers.runner_handler.github_api_call", new=inline_github_api_call),
                patch.object(
                    runner_handler.github_webhook, "container_repository_and_tag", return_value="test/repo:latest"
                ),
                patch.object(runner_handler, "_commit_relation", new=AsyncMock(return_value="older")),
                patch.object(runner_handler, "_complete_queued_build_check", new=AsyncMock()) as mock_complete_queued,
                patch.object(runner_handler, "run_podman_command", new=AsyncMock()) as mock_podman,
            ):
                await runner_handler.run_build_container(pull_request=pr, is_merged=True, push=True, set_check=False)
                assert not active_build.cancelled()
                assert _ACTIVE_CONTAINER_BUILDS[build_key].sha == active_sha
        finally:
            active_build.cancel()
            with suppress(asyncio.CancelledError):
                await active_build

        mock_podman.assert_not_awaited()
        mock_complete_queued.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_run_build_container_tag_build_supersedes_in_process_on_same_tag(
        self, runner_handler: RunnerHandler
    ) -> None:
        """Newer tag build targeting the same tag cancels an in-process older tag build silently."""
        runner_handler.github_webhook.hook_data = {"head_commit": {"id": "1111111"}}
        build1_started = asyncio.Event()
        never = asyncio.Event()
        podman_calls: list[str] = []

        async def fake_podman(command: str, **kwargs: Any) -> tuple[bool, str, str]:
            podman_calls.append(command)
            if len(podman_calls) == 1:
                build1_started.set()
                await never.wait()
            return True, "success", ""

        with (
            patch.object(
                runner_handler.github_webhook, "container_repository_and_tag", return_value="test/repo:v1.0.0"
            ),
            patch.object(
                runner_handler, "_commit_relation", new=AsyncMock(return_value="newer")
            ) as mock_commit_relation,
            patch.object(runner_handler, "_checkout_worktree", return_value=self._worktree_checkout()),
            patch.object(runner_handler, "run_podman_command", new=AsyncMock(side_effect=fake_podman)),
            patch("webhook_server.libs.handlers.runner_handler.send_slack_message") as mock_send_slack,
        ):
            tag1_task = asyncio.create_task(
                runner_handler.run_build_container(push=True, set_check=False, tag="v1.0.0")
            )
            await build1_started.wait()
            runner_handler.github_webhook.hook_data = {"head_commit": {"id": "2222222"}}
            await runner_handler.run_build_container(push=True, set_check=False, tag="v1.0.0")

        assert tag1_task.done()
        assert tag1_task.cancelled()
        mock_commit_relation.assert_any_await("2222222", "1111111")
        mock_send_slack.assert_called_once()
        slack_message = mock_send_slack.call_args.kwargs["message"]
        assert "New container for test/repo:v1.0.0 published" in slack_message
        assert "Failed to build and push" not in slack_message
        build_cmds = [cmd for cmd in podman_calls if cmd.startswith("podman build")]
        push_cmds = [cmd for cmd in podman_calls if cmd.startswith("podman push")]
        assert len(build_cmds) == 2
        assert len(push_cmds) == 1
        assert push_cmds[0].endswith("test/repo:v1.0.0")
        assert _ACTIVE_CONTAINER_BUILDS == {}

    @pytest.mark.asyncio
    async def test_run_build_container_tag_build_supersedes_cross_worker_on_same_tag(
        self, runner_handler: RunnerHandler, tmp_path: Path
    ) -> None:
        """Newer tag build supersedes a cross-worker tag build via .cancel and pgid starttime check."""
        lock_path = str(tmp_path / "v1.0.0.lock")
        RunnerHandler._write_build_meta(
            lock_path=lock_path,
            token="tok-tag1",
            sha="1111111",
            push=True,
            is_merged=False,
            pid=300,
            pgid=500,
            pgid_starttime="12345",
        )
        runner_handler.github_webhook.hook_data = {"after": "2222222"}
        cancel_token_seen: list[str] = []

        async def wait_for_lock(path: str) -> io.StringIO:
            cancel_token_seen.append(Path(RunnerHandler._cancel_path(path)).read_text(encoding="utf-8"))
            return io.StringIO()

        with (
            patch.object(RunnerHandler, "_build_lock_path", return_value=lock_path),
            patch.object(RunnerHandler, "_acquire_build_lock", return_value=None),
            patch.object(RunnerHandler, "_kill_process_group") as mock_kill_pg,
            patch.object(
                runner_handler, "_acquire_build_lock_waiting", new=AsyncMock(side_effect=wait_for_lock)
            ) as mock_waiting,
            patch.object(
                runner_handler.github_webhook, "container_repository_and_tag", return_value="test/repo:v1.0.0"
            ),
            patch.object(
                runner_handler, "_commit_relation", new=AsyncMock(return_value="newer")
            ) as mock_commit_relation,
            patch.object(runner_handler, "_checkout_worktree", return_value=self._worktree_checkout()),
            patch.object(
                runner_handler, "run_podman_command", new=AsyncMock(return_value=(True, "success", ""))
            ) as mock_podman,
            patch("webhook_server.libs.handlers.runner_handler.send_slack_message") as mock_send_slack,
        ):
            await runner_handler.run_build_container(push=True, set_check=False, tag="v1.0.0")

        mock_commit_relation.assert_awaited_once_with("2222222", "1111111")
        assert cancel_token_seen == ["tok-tag1"]
        mock_kill_pg.assert_called_once_with(
            500,
            expected_starttime="12345",
            logger=runner_handler.logger,
            log_prefix=runner_handler.log_prefix,
        )
        mock_waiting.assert_awaited_once_with(lock_path)
        commands = [call.kwargs["command"] for call in mock_podman.await_args_list]
        assert any(cmd.startswith("podman build") and "-t test/repo:v1.0.0" in cmd for cmd in commands)
        assert any(cmd.startswith("podman push") and cmd.endswith("test/repo:v1.0.0") for cmd in commands)
        mock_send_slack.assert_called_once()
        assert _ACTIVE_CONTAINER_BUILDS == {}

    @pytest.mark.asyncio
    async def test_run_build_container_tag_ancestor_skips_without_killing_newer(
        self, runner_handler: RunnerHandler
    ) -> None:
        """An out-of-order ancestor tag build skips without cancelling the newer active tag build."""
        build_key = ("test/repo", "test/repo:v1.0.0")
        never = asyncio.Event()
        newer_build = asyncio.create_task(never.wait())
        _ACTIVE_CONTAINER_BUILDS[build_key] = _ActiveBuild("2222222", newer_build, push=True)
        runner_handler.github_webhook.hook_data = {"head_commit": {"id": "1111111"}}
        try:
            with (
                patch.object(
                    runner_handler.github_webhook, "container_repository_and_tag", return_value="test/repo:v1.0.0"
                ),
                patch.object(
                    runner_handler, "_commit_relation", new=AsyncMock(return_value="older")
                ) as mock_commit_relation,
                patch.object(runner_handler, "run_podman_command", new=AsyncMock()) as mock_podman,
            ):
                await runner_handler.run_build_container(push=True, set_check=False, tag="v1.0.0")
                assert not newer_build.cancelled()
                assert _ACTIVE_CONTAINER_BUILDS[build_key].sha == "2222222"
        finally:
            newer_build.cancel()
            with suppress(asyncio.CancelledError):
                await newer_build

        mock_commit_relation.assert_awaited_once_with("1111111", "2222222")
        mock_podman.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_commit_relation_classifies_older_newer_and_unknown(
        self, runner_handler: RunnerHandler, tmp_path: Path
    ) -> None:
        """_commit_relation validates SHAs, fetches missing commits, and returns older/newer/unknown."""
        runner_handler.github_webhook.clone_repo_dir = str(tmp_path)
        sha_old = "1111111"
        sha_new = "2222222"

        # Invalid SHA -> unknown without running git
        with patch("webhook_server.libs.handlers.runner_handler.run_command", new=AsyncMock()) as mock_cmd:
            assert await runner_handler._commit_relation("not-a-sha", sha_new) == "unknown"
            mock_cmd.assert_not_awaited()

        # Fetch missing sha_new, then older
        async def fake_older(command: str, **_kwargs: Any) -> tuple[bool, str, str]:
            if f"cat-file -e {sha_new}" in command:
                fake_older.cat_calls += 1  # type: ignore[attr-defined]
                return (fake_older.cat_calls > 1, "", "")  # type: ignore[attr-defined]
            if f"cat-file -e {sha_old}" in command or f"fetch origin {sha_new}" in command:
                return (True, "", "")
            if f"merge-base --is-ancestor {sha_old} {sha_new}" in command:
                return (True, "", "")
            return (False, "", "")

        fake_older.cat_calls = 0  # type: ignore[attr-defined]
        with patch("webhook_server.libs.handlers.runner_handler.run_command", new=AsyncMock(side_effect=fake_older)):
            assert await runner_handler._commit_relation(sha_old, sha_new) == "older"

        # Newer when active is ancestor of candidate
        async def fake_newer(command: str, **_kwargs: Any) -> tuple[bool, str, str]:
            if "cat-file -e" in command:
                return (True, "", "")
            if f"merge-base --is-ancestor {sha_old} {sha_new}" in command:
                return (True, "", "")
            return (False, "", "")

        with patch("webhook_server.libs.handlers.runner_handler.run_command", new=AsyncMock(side_effect=fake_newer)):
            assert await runner_handler._commit_relation(sha_new, sha_old) == "newer"

        # Unknown when neither is ancestor
        with patch(
            "webhook_server.libs.handlers.runner_handler.run_command",
            new=AsyncMock(side_effect=lambda command, **_kw: ("cat-file -e" in command, "", "")),
        ):
            assert await runner_handler._commit_relation(sha_old, sha_new) == "unknown"

    @pytest.mark.asyncio
    async def test_run_build_container_merged_unknown_relation_waits_without_killing(
        self, runner_handler: RunnerHandler, tmp_path: Path
    ) -> None:
        """Unknown commit relationship waits rather than killing the active build."""
        # Cross-worker path
        lock_path = str(tmp_path / "latest.lock")
        RunnerHandler._write_build_meta(
            lock_path=lock_path,
            token="tok-pr1",
            sha="1111111",
            push=True,
            is_merged=True,
            pid=300,
            pgid=400,
        )
        pr2 = Mock(number=2, merge_commit_sha="2222222", create_issue_comment=Mock())

        with (
            patch("webhook_server.libs.handlers.runner_handler.github_api_call", new=inline_github_api_call),
            patch.object(RunnerHandler, "_build_lock_path", return_value=lock_path),
            patch.object(RunnerHandler, "_acquire_build_lock", return_value=None),
            patch.object(RunnerHandler, "_kill_process_group") as mock_kill_pg,
            patch.object(
                runner_handler, "_acquire_build_lock_waiting", new=AsyncMock(return_value=io.StringIO())
            ) as mock_waiting,
            patch.object(
                runner_handler.github_webhook, "container_repository_and_tag", return_value="test/repo:latest"
            ),
            patch.object(runner_handler, "_commit_relation", new=AsyncMock(return_value="unknown")),
            patch.object(runner_handler, "_checkout_worktree", return_value=self._worktree_checkout()),
            patch.object(runner_handler, "run_podman_command", new=AsyncMock(return_value=(True, "success", ""))),
            patch("webhook_server.libs.handlers.runner_handler.send_slack_message"),
        ):
            await runner_handler.run_build_container(pull_request=pr2, is_merged=True, push=True, set_check=False)

        mock_kill_pg.assert_not_called()
        assert not Path(RunnerHandler._cancel_path(lock_path)).exists()
        mock_waiting.assert_awaited_once_with(lock_path)

    @pytest.mark.asyncio
    async def test_run_build_container_missing_meta_retries_and_waits_for_lock(
        self, runner_handler: RunnerHandler, mock_pull_request: Mock
    ) -> None:
        """Missing .meta retries briefly and waits for the lock instead of skipping new commits."""
        mock_pull_request.head.sha = "sha-new"

        with (
            patch.object(RunnerHandler, "_acquire_build_lock", return_value=None),
            patch.object(RunnerHandler, "_read_build_meta", return_value=None) as mock_read_meta,
            patch("webhook_server.libs.handlers.runner_handler.asyncio.sleep", new=AsyncMock()) as mock_sleep,
            patch.object(
                runner_handler, "_acquire_build_lock_waiting", new=AsyncMock(return_value=io.StringIO())
            ) as mock_waiting,
            patch.object(
                runner_handler.check_run_handler, "is_check_run_in_progress", new=AsyncMock(return_value=False)
            ),
            patch.object(runner_handler.check_run_handler, "set_check_in_progress", new=AsyncMock()),
            patch.object(runner_handler.check_run_handler, "set_check_success", new=AsyncMock()),
            patch.object(
                runner_handler.github_webhook, "container_repository_and_tag", return_value="test/repo:latest"
            ),
            patch.object(runner_handler, "_checkout_worktree", return_value=self._worktree_checkout()),
            patch.object(
                runner_handler, "run_podman_command", new=AsyncMock(return_value=(True, "success", ""))
            ) as mock_podman,
        ):
            await runner_handler.run_build_container(pull_request=mock_pull_request)

        assert mock_read_meta.call_count == 7
        assert mock_sleep.await_count == 5
        mock_waiting.assert_awaited_once()
        assert mock_podman.await_count == 1

    def test_sidecar_writes_log_warning_on_oserror(self, tmp_path: Path) -> None:
        """Sidecar writers log a warning and clean up temp files when OSError occurs."""
        logger = Mock()
        lock_path = str(tmp_path / "test.lock")

        with patch("webhook_server.libs.handlers.runner_handler.os.replace", side_effect=OSError("disk full")):
            RunnerHandler._write_build_meta(
                lock_path=lock_path,
                token="tok",
                sha="abc1234",
                push=False,
                is_merged=False,
                pid=1,
                pgid=None,
                logger=logger,
                log_prefix="[TEST]",
            )
            RunnerHandler._write_cancel_marker(lock_path, "tok", logger=logger, log_prefix="[TEST]")
            RunnerHandler._write_target_state(lock_path, "abc1234", None, logger=logger, log_prefix="[TEST]")

        assert logger.warning.call_count == 3
        assert list(tmp_path.glob("*.tmp")) == []

    def test_read_proc_starttime_and_kill_process_group_identity_check(self, tmp_path: Path) -> None:
        """_kill_process_group verifies /proc/<pid>/stat starttime before sending SIGKILL."""
        stat_line = "123 (podman (build)) S 1 123 123 0 -1 4194304 0 0 0 0 0 0 0 0 20 0 1 0 987654 0 0"
        stat_file = tmp_path / "stat"
        stat_file.write_text(stat_line, encoding="utf-8")

        with patch("webhook_server.libs.handlers.runner_handler.Path", return_value=stat_file):
            assert RunnerHandler._read_proc_starttime(123) == "987654"

        with (
            patch.object(RunnerHandler, "_read_proc_starttime", return_value="999999"),
            patch("webhook_server.libs.handlers.runner_handler.os.killpg") as mock_killpg,
        ):
            RunnerHandler._kill_process_group(123, expected_starttime="987654", logger=Mock(), log_prefix="[TEST]")
            mock_killpg.assert_not_called()

        with (
            patch.object(RunnerHandler, "_read_proc_starttime", return_value="987654"),
            patch("webhook_server.libs.handlers.runner_handler.os.killpg") as mock_killpg,
        ):
            RunnerHandler._kill_process_group(123, expected_starttime="987654")
            mock_killpg.assert_called_once()

        lock_path = str(tmp_path / "pgid.lock")
        RunnerHandler._write_build_meta(
            lock_path=lock_path,
            token="tok",
            sha="abc1234",
            push=False,
            is_merged=False,
            pid=10,
            pgid=123,
            pgid_starttime="987654",
        )
        RunnerHandler._clear_build_meta_pgid(lock_path, "tok", pid=123)
        meta = RunnerHandler._read_build_meta(lock_path)
        assert meta is not None
        assert meta["pgid"] is None
        assert meta["pgid_starttime"] is None

    @pytest.mark.asyncio
    async def test_run_build_container_superseded_during_checkout_exits_silently(
        self, runner_handler: RunnerHandler, mock_pull_request: Mock, tmp_path: Path
    ) -> None:
        """Checkout killed by supersession exits silently without failing the check run."""
        lock_path = str(tmp_path / "pr123.lock")
        mock_pull_request.head.sha = "sha-old"

        @asynccontextmanager
        async def superseded_checkout(**kwargs: Any) -> AsyncGenerator[tuple[bool, str, str, str]]:
            assert "on_start" in kwargs
            assert "on_finish" in kwargs
            assert kwargs["timeout"] == CONTAINER_COMMAND_TIMEOUT_SECONDS
            meta = RunnerHandler._read_build_meta(lock_path)
            assert meta is not None
            RunnerHandler._write_cancel_marker(lock_path, str(meta["token"]))
            yield (False, "", "", "killed")

        with (
            patch.object(RunnerHandler, "_build_lock_path", return_value=lock_path),
            patch.object(
                runner_handler.check_run_handler, "is_check_run_in_progress", new=AsyncMock(return_value=False)
            ),
            patch.object(runner_handler.check_run_handler, "set_check_in_progress", new=AsyncMock()),
            patch.object(runner_handler.check_run_handler, "set_check_failure", new=AsyncMock()) as mock_failure,
            patch.object(
                runner_handler.github_webhook, "container_repository_and_tag", return_value="test/repo:latest"
            ),
            patch.object(runner_handler, "_checkout_worktree", side_effect=superseded_checkout),
            patch.object(runner_handler, "run_podman_command", new=AsyncMock()) as mock_podman,
        ):
            await runner_handler.run_build_container(pull_request=mock_pull_request)

        mock_failure.assert_not_awaited()
        mock_podman.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_run_build_container_revalidates_target_state_after_waiting(
        self, runner_handler: RunnerHandler, tmp_path: Path
    ) -> None:
        """Out-of-order merged build skips after lock acquisition when .state shows a newer SHA."""
        lock_path = str(tmp_path / "latest.lock")
        RunnerHandler._write_build_meta(
            lock_path=lock_path,
            token="tok-pr1",
            sha="1111111",
            push=True,
            is_merged=True,
            pid=300,
            pgid=400,
        )
        pr_old = Mock(number=2, merge_commit_sha="2222222", create_issue_comment=Mock())

        async def wait_and_advance_state(path: str) -> io.StringIO:
            RunnerHandler._write_target_state(path, latest_sha="3333333", completed_sha=None)
            return io.StringIO()

        async def fake_relation(candidate: str, active: str) -> str:
            if candidate == "2222222" and active == "1111111":
                return "unknown"
            if candidate == "2222222" and active == "3333333":
                return "older"
            return "unknown"

        with (
            patch("webhook_server.libs.handlers.runner_handler.github_api_call", new=inline_github_api_call),
            patch.object(RunnerHandler, "_build_lock_path", return_value=lock_path),
            patch.object(RunnerHandler, "_acquire_build_lock", return_value=None),
            patch.object(
                runner_handler, "_acquire_build_lock_waiting", new=AsyncMock(side_effect=wait_and_advance_state)
            ),
            patch.object(
                runner_handler.github_webhook, "container_repository_and_tag", return_value="test/repo:latest"
            ),
            patch.object(runner_handler, "_commit_relation", new=AsyncMock(side_effect=fake_relation)),
            patch.object(runner_handler, "run_podman_command", new=AsyncMock()) as mock_podman,
        ):
            await runner_handler.run_build_container(pull_request=pr_old, is_merged=True, push=True, set_check=False)

        mock_podman.assert_not_awaited()
        # Did not overwrite active .meta with pr_old's metadata
        meta = RunnerHandler._read_build_meta(lock_path)
        assert meta is not None
        assert meta["token"] == "tok-pr1"

    @pytest.mark.asyncio
    async def test_run_build_container_push_not_skipped_when_latest_sha_advances_while_waiting(
        self, runner_handler: RunnerHandler, mock_pull_request: Mock, tmp_path: Path
    ) -> None:
        """An explicit PR push that waited for another build is not skipped when latest_sha advances."""
        lock_path = str(tmp_path / "pr123.lock")
        RunnerHandler._write_build_meta(
            lock_path=lock_path,
            token="tok-active",
            sha="sha-active",
            push=True,
            is_merged=False,
            pid=300,
            pgid=400,
        )
        mock_pull_request.head.sha = "sha-push"

        async def wait_and_advance_state(path: str) -> io.StringIO:
            RunnerHandler._write_target_state(path, latest_sha="sha-newer", completed_sha=None)
            return io.StringIO()

        with (
            patch("webhook_server.libs.handlers.runner_handler.github_api_call", new=inline_github_api_call),
            patch.object(RunnerHandler, "_build_lock_path", return_value=lock_path),
            patch.object(RunnerHandler, "_acquire_build_lock", return_value=None),
            patch.object(
                runner_handler, "_acquire_build_lock_waiting", new=AsyncMock(side_effect=wait_and_advance_state)
            ),
            patch.object(
                runner_handler.check_run_handler, "is_check_run_in_progress", new=AsyncMock(return_value=False)
            ),
            patch.object(runner_handler.check_run_handler, "set_check_in_progress", new=AsyncMock()),
            patch.object(runner_handler.check_run_handler, "set_check_success", new=AsyncMock()),
            patch.object(
                runner_handler.github_webhook, "container_repository_and_tag", return_value="test/repo:latest"
            ),
            patch.object(runner_handler, "_checkout_worktree", return_value=self._worktree_checkout()),
            patch.object(
                runner_handler, "run_podman_command", new=AsyncMock(return_value=(True, "success", ""))
            ) as mock_podman,
            patch("webhook_server.libs.handlers.runner_handler.send_slack_message"),
        ):
            await runner_handler.run_build_container(pull_request=mock_pull_request, push=True)

        commands = [call.kwargs["command"] for call in mock_podman.await_args_list]
        assert len([cmd for cmd in commands if cmd.startswith("podman build")]) == 1
        assert len([cmd for cmd in commands if cmd.startswith("podman push")]) == 1

    @pytest.mark.parametrize("post_wait_relation", ["unknown", "newer"])
    @pytest.mark.asyncio
    async def test_run_build_container_tag_post_wait_non_older_relation_still_builds(
        self, runner_handler: RunnerHandler, tmp_path: Path, post_wait_relation: str
    ) -> None:
        """Tag/merged build proceeds after waiting when relation to latest_sha is unknown or newer."""
        lock_path = str(tmp_path / "tag.lock")
        RunnerHandler._write_build_meta(
            lock_path=lock_path,
            token="tok-tag1",
            sha="1111111",
            push=True,
            is_merged=False,
            pid=300,
            pgid=400,
        )
        runner_handler.github_webhook.hook_data = {"head_commit": {"id": "2222222"}}

        async def wait_and_advance_state(path: str) -> io.StringIO:
            RunnerHandler._write_target_state(path, latest_sha="3333333", completed_sha=None)
            return io.StringIO()

        async def fake_relation(candidate: str, active: str) -> str:
            if candidate == "2222222" and active == "3333333":
                return post_wait_relation
            return "unknown"

        with (
            patch.object(RunnerHandler, "_build_lock_path", return_value=lock_path),
            patch.object(RunnerHandler, "_acquire_build_lock", return_value=None),
            patch.object(
                runner_handler, "_acquire_build_lock_waiting", new=AsyncMock(side_effect=wait_and_advance_state)
            ),
            patch.object(
                runner_handler.github_webhook, "container_repository_and_tag", return_value="test/repo:v1.0.0"
            ),
            patch.object(runner_handler, "_commit_relation", new=AsyncMock(side_effect=fake_relation)),
            patch.object(runner_handler, "_checkout_worktree", return_value=self._worktree_checkout()),
            patch.object(
                runner_handler, "run_podman_command", new=AsyncMock(return_value=(True, "success", ""))
            ) as mock_podman,
            patch("webhook_server.libs.handlers.runner_handler.send_slack_message"),
        ):
            await runner_handler.run_build_container(push=True, set_check=False, tag="v1.0.0")

        commands = [call.kwargs["command"] for call in mock_podman.await_args_list]
        assert len([cmd for cmd in commands if cmd.startswith("podman build")]) == 1
        assert len([cmd for cmd in commands if cmd.startswith("podman push")]) == 1
        state = RunnerHandler._read_target_state(lock_path)
        assert state is not None
        expected_latest = "2222222" if post_wait_relation == "newer" else "3333333"
        assert state["latest_sha"] == expected_latest

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("cmd_ok", "expected_title"),
        [
            pytest.param(True, "Python module installation passed", id="success"),
            pytest.param(False, "Python module installation failed", id="failure"),
        ],
    )
    async def test_run_install_python_module(
        self, runner_handler: RunnerHandler, mock_pull_request: Mock, cmd_ok: bool, expected_title: str
    ) -> None:
        runner_handler.github_webhook.pypi = {"token": "dummy"}
        with (
            patch.object(
                runner_handler.check_run_handler, "is_check_run_in_progress", new=AsyncMock(return_value=False)
            ),
            patch.object(
                runner_handler.check_run_handler, "set_check_in_progress", new=AsyncMock()
            ) as mock_set_progress,
            patch.object(runner_handler.check_run_handler, "set_check_success", new=AsyncMock()) as mock_set_success,
            patch.object(runner_handler.check_run_handler, "set_check_failure", new=AsyncMock()) as mock_set_failure,
            patch.object(runner_handler, "_checkout_worktree", return_value=self._worktree_checkout()),
            patch(
                "webhook_server.libs.handlers.runner_handler.run_command",
                new=AsyncMock(return_value=(cmd_ok, "out", "" if cmd_ok else "err")),
            ),
        ):
            await runner_handler.run_install_python_module(mock_pull_request)

        mock_set_progress.assert_awaited_once_with(name=PYTHON_MODULE_INSTALL_STR)
        target = mock_set_success if cmd_ok else mock_set_failure
        other = mock_set_failure if cmd_ok else mock_set_success
        target.assert_awaited_once_with(
            name=PYTHON_MODULE_INSTALL_STR,
            output={"title": expected_title, "summary": "", "text": "dummy output"},
        )
        other.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("conventional_cfg", "title", "should_pass"),
        [
            # Standard types: basic, scoped, breaking, scoped+breaking, UTF-8 / numbers
            pytest.param(None, "feat: add authentication", True, id="basic-feat"),
            pytest.param(None, "fix(parser): handle edge case", True, id="scoped-fix"),
            pytest.param(None, "feat!: breaking API change", True, id="breaking"),
            pytest.param(None, "fix(CVE-2023-1234)!: UTF-8 日本語 #123", True, id="scoped-breaking-utf8"),
            # Invalid standard formats (sharp boundary cases)
            pytest.param(None, "feat:no space", False, id="missing-space"),
            pytest.param(None, "feat:", False, id="empty-description"),
            pytest.param(None, "feat: ", False, id="whitespace-description"),
            pytest.param(None, "FEAT: uppercase type", False, id="uppercase-type"),
            pytest.param(None, "bugfix: unknown type", False, id="unknown-type"),
            pytest.param(None, "feat add auth", False, id="missing-colon"),
            pytest.param(None, "feat(): empty scope", False, id="empty-scope"),
            pytest.param(None, "feat(a)(b): multi scope", False, id="multiple-scopes"),
            pytest.param(None, "feat", False, id="type-only"),
            # Custom configured types
            pytest.param("my-title,hotfix", "my-title(api)!: custom breaking", True, id="custom-type-valid"),
            pytest.param("my-title,hotfix", "feat: not in custom list", False, id="custom-type-rejected"),
            # Wildcard '*'
            pytest.param("*", "custom-type(scope)!: wildcard ok", True, id="wildcard-valid"),
            pytest.param("*", ": empty type", False, id="wildcard-empty-type"),
            pytest.param("*", "no-colon-space here", False, id="wildcard-missing-colon"),
        ],
    )
    async def test_conventional_title_validation(
        self,
        runner_handler: RunnerHandler,
        mock_pull_request: Mock,
        conventional_cfg: str | None,
        title: str,
        should_pass: bool,
    ) -> None:
        if conventional_cfg is not None:
            runner_handler.github_webhook.conventional_title = conventional_cfg
        mock_pull_request.title = title

        with (
            patch.object(
                runner_handler.check_run_handler, "is_check_run_in_progress", new=AsyncMock(return_value=False)
            ),
            patch.object(
                runner_handler.check_run_handler, "set_check_in_progress", new=AsyncMock()
            ) as mock_set_progress,
            patch.object(runner_handler.check_run_handler, "set_check_success", new=AsyncMock()) as mock_set_success,
            patch.object(runner_handler.check_run_handler, "set_check_failure", new=AsyncMock()) as mock_set_failure,
        ):
            await runner_handler.run_conventional_title_check(mock_pull_request)

        mock_set_progress.assert_awaited_once_with(name=CONVENTIONAL_TITLE_STR)
        if should_pass:
            mock_set_success.assert_awaited_once()
            mock_set_failure.assert_not_awaited()
        else:
            mock_set_failure.assert_awaited_once()
            mock_set_success.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("conventional_cfg", "in_progress", "expect_ran"),
        [
            pytest.param("", False, False, id="disabled"),
            pytest.param("feat,fix", True, True, id="already-in-progress-still-runs"),
        ],
    )
    async def test_run_conventional_title_check_disabled_and_in_progress(
        self,
        runner_handler: RunnerHandler,
        mock_pull_request: Mock,
        conventional_cfg: str,
        in_progress: bool,
        expect_ran: bool,
    ) -> None:
        runner_handler.github_webhook.conventional_title = conventional_cfg
        mock_pull_request.title = "feat: test feature"

        with (
            patch.object(
                runner_handler.check_run_handler, "is_check_run_in_progress", new=AsyncMock(return_value=in_progress)
            ),
            patch.object(
                runner_handler.check_run_handler, "set_check_in_progress", new=AsyncMock()
            ) as mock_set_progress,
            patch.object(runner_handler.check_run_handler, "set_check_success", new=AsyncMock()) as mock_set_success,
            patch.object(runner_handler.check_run_handler, "set_check_failure", new=AsyncMock()) as mock_set_failure,
        ):
            await runner_handler.run_conventional_title_check(mock_pull_request)

        if expect_ran:
            mock_set_progress.assert_awaited_once_with(name=CONVENTIONAL_TITLE_STR)
            mock_set_success.assert_awaited_once()
        else:
            mock_set_progress.assert_not_awaited()
            mock_set_success.assert_not_awaited()
            mock_set_failure.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("mode", "edit_raises", "expect_success", "expected_text"),
        [
            pytest.param("suggest", False, False, "AI-Suggested Title", id="suggest-mode"),
            pytest.param("fix", False, True, "AI Auto-Fix Applied", id="fix-mode-success"),
            pytest.param("fix", True, False, "AI Auto-Fix Failed", id="fix-mode-edit-failure"),
        ],
    )
    async def test_conventional_title_ai_suggest_and_fix(
        self,
        runner_handler: RunnerHandler,
        mock_pull_request: Mock,
        mode: str,
        edit_raises: bool,
        expect_success: bool,
        expected_text: str,
    ) -> None:
        runner_handler.github_webhook.conventional_title = "feat,fix"
        mock_pull_request.title = "bad title"
        runner_handler.github_webhook.ai_features = {
            "ai-provider": "claude",
            "ai-model": "sonnet",
            "conventional-title": {"enabled": True, "mode": mode},
        }

        async def mock_to_thread_side_effect(func: Any, *args: Any, **kwargs: Any) -> Any:
            if edit_raises and func == mock_pull_request.edit:
                raise RuntimeError("GitHub API error")
            return func(*args, **kwargs)

        with (
            patch.object(
                runner_handler.check_run_handler, "is_check_run_in_progress", new=AsyncMock(return_value=False)
            ),
            patch.object(runner_handler.check_run_handler, "set_check_in_progress", new=AsyncMock()),
            patch.object(runner_handler.check_run_handler, "set_check_success", new=AsyncMock()) as mock_set_success,
            patch.object(runner_handler.check_run_handler, "set_check_failure", new=AsyncMock()) as mock_set_failure,
            patch.object(runner_handler, "_checkout_worktree", return_value=self._worktree_checkout()),
            patch(
                "webhook_server.libs.handlers.runner_handler.call_ai",
                new_callable=AsyncMock,
                return_value=AIResult(success=True, text="fix: correct the title"),
            ) as mock_ai,
            patch("asyncio.to_thread", new_callable=AsyncMock, side_effect=mock_to_thread_side_effect) as mock_thread,
        ):
            await runner_handler.run_conventional_title_check(mock_pull_request)

        mock_ai.assert_awaited_once()
        assert mock_ai.call_args.kwargs["cwd"] == "/tmp/worktree-path"
        assert mock_ai.call_args.kwargs["timeout_minutes"] == 10
        if mode == "fix" and not edit_raises:
            mock_thread.assert_any_call(mock_pull_request.edit, title="fix: correct the title")
        target = mock_set_success if expect_success else mock_set_failure
        other = mock_set_failure if expect_success else mock_set_success
        target.assert_awaited_once()
        other.assert_not_awaited()
        assert expected_text in target.call_args.kwargs["output"]["text"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("ai_features", "ai_side_effect", "expect_ai_called"),
        [
            pytest.param(None, None, False, id="ai-not-configured"),
            pytest.param(
                {"ai-provider": "claude", "ai-model": "sonnet", "conventional-title": {"enabled": False}},
                None,
                False,
                id="ai-disabled",
            ),
            pytest.param(
                {
                    "ai-provider": "claude",
                    "ai-model": "sonnet",
                    "conventional-title": {"enabled": True, "mode": "suggest"},
                },
                AIResult(success=False, text="CLI timeout"),
                True,
                id="ai-failure",
            ),
            pytest.param(
                {
                    "ai-provider": "claude",
                    "ai-model": "sonnet",
                    "conventional-title": {"enabled": True, "mode": "suggest"},
                },
                RuntimeError("boom"),
                True,
                id="ai-exception",
            ),
        ],
    )
    async def test_conventional_title_ai_no_suggestion(
        self,
        runner_handler: RunnerHandler,
        mock_pull_request: Mock,
        ai_features: dict[str, Any] | None,
        ai_side_effect: AIResult | Exception | None,
        expect_ai_called: bool,
    ) -> None:
        runner_handler.github_webhook.conventional_title = "feat,fix"
        mock_pull_request.title = "bad title"
        runner_handler.github_webhook.ai_features = ai_features

        call_ai_mock = (
            AsyncMock(side_effect=ai_side_effect)
            if isinstance(ai_side_effect, Exception)
            else AsyncMock(return_value=ai_side_effect)
        )
        with (
            patch.object(
                runner_handler.check_run_handler, "is_check_run_in_progress", new=AsyncMock(return_value=False)
            ),
            patch.object(runner_handler.check_run_handler, "set_check_in_progress", new=AsyncMock()),
            patch.object(runner_handler.check_run_handler, "set_check_success", new=AsyncMock()),
            patch.object(runner_handler.check_run_handler, "set_check_failure", new=AsyncMock()) as mock_set_failure,
            patch.object(runner_handler, "_checkout_worktree", return_value=self._worktree_checkout()),
            patch("webhook_server.libs.handlers.runner_handler.call_ai", new=call_ai_mock) as mock_ai,
        ):
            await runner_handler.run_conventional_title_check(mock_pull_request)

        mock_set_failure.assert_awaited_once()
        assert "AI-Suggested Title" not in mock_set_failure.call_args.kwargs["output"]["text"]
        if expect_ai_called:
            mock_ai.assert_awaited_once()
        else:
            mock_ai.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_is_branch_exists(self, runner_handler: RunnerHandler) -> None:
        """is_branch_exists returns True when branch exists, False on 404."""
        with patch("asyncio.to_thread", new=AsyncMock(return_value=Mock())):
            assert await runner_handler.is_branch_exists("main") is True

        with patch(
            "asyncio.to_thread", new=AsyncMock(side_effect=GithubException(status=404, data="not found", headers={}))
        ):
            assert await runner_handler.is_branch_exists("non-existent-branch") is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("kwargs", "worktree_result", "run_cmd_result", "expect_success", "check_no_merge"),
        [
            pytest.param({}, (True, "/tmp/worktree-path", "ok", ""), (True, "ok", ""), True, False, id="default"),
            pytest.param({}, (False, "", "output", "error"), (True, "ok", ""), False, False, id="worktree-failure"),
            pytest.param(
                {"checkout": "feature-branch"},
                (True, "/tmp/worktree-path", "ok", ""),
                (True, "main\n", ""),
                True,
                False,
                id="different-branch",
            ),
            pytest.param(
                {"tag_name": "v1.0.0"}, (True, "/tmp/worktree-path", "ok", ""), (True, "ok", ""), True, False, id="tag"
            ),
            pytest.param(
                {"is_merged": True},
                (True, "/tmp/worktree-path", "ok", ""),
                (True, "ok", ""),
                True,
                False,
                id="merged-pr",
            ),
            pytest.param(
                {},
                (True, "/tmp/worktree-path", "ok", ""),
                (False, "fail", "merge conflict"),
                False,
                False,
                id="merge-fail",
            ),
            pytest.param(
                {"skip_merge": True},
                (True, "/tmp/worktree-path", "ok", ""),
                (True, "some-branch", ""),
                True,
                True,
                id="skip-merge",
            ),
        ],
    )
    async def test_checkout_worktree(
        self,
        runner_handler: RunnerHandler,
        mock_pull_request: Mock,
        kwargs: dict[str, Any],
        worktree_result: tuple[bool, str, str, str],
        run_cmd_result: tuple[bool, str, str],
        expect_success: bool,
        check_no_merge: bool,
    ) -> None:
        with (
            patch("webhook_server.utils.helpers.git_worktree_checkout") as mock_git_worktree,
            patch(
                "webhook_server.libs.handlers.runner_handler.run_command",
                new=AsyncMock(return_value=run_cmd_result),
            ) as mock_run_cmd,
        ):
            mock_git_worktree.return_value.__aenter__ = AsyncMock(return_value=worktree_result)
            mock_git_worktree.return_value.__aexit__ = AsyncMock(return_value=None)
            async with runner_handler._checkout_worktree(pull_request=mock_pull_request, **kwargs) as result:
                success, worktree_path, _, _ = result
                assert success is expect_success
                if expect_success:
                    assert worktree_path == "/tmp/worktree-path"
                    mock_git_worktree.assert_called_once()
                if check_no_merge:
                    for call in mock_run_cmd.call_args_list:
                        cmd = call.kwargs.get("command", call.args[0] if call.args else "")
                        assert "merge" not in cmd

    @pytest.mark.asyncio
    @pytest.mark.parametrize("checkout_ref", ["main", "origin/main"])
    async def test_checkout_worktree_already_checked_out_uses_main_clone(
        self, runner_handler: RunnerHandler, mock_pull_request: Mock, checkout_ref: str
    ) -> None:
        with patch(
            "webhook_server.libs.handlers.runner_handler.run_command",
            new=AsyncMock(return_value=(True, "main\n", "")),
        ):
            async with runner_handler._checkout_worktree(
                pull_request=mock_pull_request, checkout=checkout_ref
            ) as result:
                assert result == (True, runner_handler.github_webhook.clone_repo_dir, "", "")

    @pytest.mark.asyncio
    async def test_checkout_worktree_fetches_explicit_sha_before_creating_worktree(
        self, runner_handler: RunnerHandler, mock_pull_request: Mock
    ) -> None:
        """Fetch an explicit commit SHA before creating its worktree when it is missing locally."""
        sha = "a" * 40
        repo_dir = runner_handler.github_webhook.clone_repo_dir
        rev_parse_command = f"git -C {repo_dir} rev-parse --abbrev-ref HEAD"
        cat_file_command = f"git -C {repo_dir} cat-file -e {sha}^{{commit}}"
        fetch_command = f"git -C {repo_dir} fetch origin {sha}"
        events: list[str] = []

        async def mock_run_command(command: str, **kwargs: Any) -> tuple[bool, str, str]:
            events.append(command)
            if command == rev_parse_command:
                return (True, "main\n", "")
            if command == cat_file_command:
                return (False, "", "missing commit")
            if command == fetch_command:
                return (True, "", "")
            pytest.fail(f"Unexpected git command: {command}")

        async def enter_worktree() -> tuple[bool, str, str, str]:
            events.append("worktree")
            return (True, "/tmp/worktree-path", "", "")

        with (
            patch("asyncio.to_thread", new=AsyncMock(side_effect=lambda fn, *a, **kw: fn(*a, **kw))),
            patch(
                "webhook_server.libs.handlers.runner_handler.run_command",
                new=AsyncMock(side_effect=mock_run_command),
            ),
            patch("webhook_server.utils.helpers.git_worktree_checkout") as mock_git_worktree,
        ):
            mock_git_worktree.return_value.__aenter__ = AsyncMock(side_effect=enter_worktree)
            mock_git_worktree.return_value.__aexit__ = AsyncMock(return_value=None)
            async with runner_handler._checkout_worktree(pull_request=mock_pull_request, checkout=sha, skip_merge=True):
                pass

        mock_git_worktree.assert_called_once()
        assert events[0] == rev_parse_command
        assert events.index(cat_file_command) < events.index(fetch_command) < events.index("worktree")

    @staticmethod
    @asynccontextmanager
    async def cherry_pick_setup(
        runner_handler: RunnerHandler,
        mock_pull_request: Mock,
    ) -> AsyncGenerator[CherryPickMocks]:
        """Common setup for cherry-pick tests."""
        runner_handler.github_webhook.pypi = {"token": "dummy"}

        async def _run_command_side_effect(command: str, **kwargs: Any) -> tuple[bool, str, str]:
            if "gh pr create" in command:
                return (True, "https://github.com/test-org/test-repo/pull/99", "")
            return (True, "success", "")

        with (
            patch.object(
                runner_handler, "_restore_original_author_for_cherry_pick", new=AsyncMock(return_value=False)
            ) as mock_restore_author,
            patch.object(runner_handler, "is_branch_exists", new=AsyncMock(return_value=Mock())),
            patch.object(runner_handler.check_run_handler, "set_check_in_progress") as mock_set_progress,
            patch.object(runner_handler.check_run_handler, "set_check_success") as mock_set_success,
            patch.object(runner_handler.check_run_handler, "set_check_failure") as mock_set_failure,
            patch.object(
                runner_handler, "_checkout_worktree", return_value=TestRunnerHandler._worktree_checkout()
            ) as mock_checkout,
            patch(
                "webhook_server.libs.handlers.runner_handler.run_command",
                new=AsyncMock(side_effect=_run_command_side_effect),
            ) as mock_run_cmd,
            patch.object(mock_pull_request, "create_issue_comment", new=Mock()) as mock_comment,
            patch(
                "asyncio.to_thread",
                new=AsyncMock(side_effect=lambda fn, *a, **kw: fn(*a, **kw) if a or kw else fn()),
            ) as mock_to_thread,
            patch(
                "webhook_server.libs.handlers.runner_handler.get_repository_github_app_token",
                return_value=None,
            ),
        ):
            yield CherryPickMocks(
                set_progress=mock_set_progress,
                set_success=mock_set_success,
                set_failure=mock_set_failure,
                checkout=mock_checkout,
                restore_author=mock_restore_author,
                run_cmd=mock_run_cmd,
                comment=mock_comment,
                to_thread=mock_to_thread,
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("scenario", ["branch-missing", "prepare-failure", "command-failure"])
    async def test_cherry_pick_failures(
        self, runner_handler: RunnerHandler, mock_pull_request: Mock, scenario: str
    ) -> None:
        if scenario == "branch-missing":
            with (
                patch.object(runner_handler, "is_branch_exists", new=AsyncMock(return_value=False)),
                patch.object(mock_pull_request, "create_issue_comment", new=Mock()) as mock_comment,
            ):
                await runner_handler.cherry_pick(mock_pull_request, "non-existent-branch")
                mock_comment.assert_called_once()
            return

        async with self.cherry_pick_setup(runner_handler, mock_pull_request) as mocks:
            if scenario == "prepare-failure":
                bad_checkout = AsyncMock()
                bad_checkout.__aenter__ = AsyncMock(return_value=(False, "/tmp/worktree-path", "out", "err"))
                bad_checkout.__aexit__ = AsyncMock(return_value=None)
                mocks.checkout.return_value = bad_checkout
            else:
                mocks.run_cmd.side_effect = AsyncMock(return_value=(False, "fail", "err"))

            await runner_handler.cherry_pick(mock_pull_request, "main")
            mocks.set_progress.assert_called_once()
            assert mocks.set_failure.call_count >= 1
            if scenario == "command-failure":
                mocks.comment.assert_called_once()

    @pytest.mark.asyncio
    async def test_cherry_pick_success_skip_merge_and_assigns_author(
        self, runner_handler: RunnerHandler, mock_pull_request: Mock
    ) -> None:
        async with self.cherry_pick_setup(runner_handler, mock_pull_request) as mocks:
            await runner_handler.cherry_pick(mock_pull_request, "main")

            mocks.checkout.assert_called_once_with(pull_request=mock_pull_request, skip_merge=True)
            mocks.restore_author.assert_awaited_once()
            mocks.set_progress.assert_called_once()
            mocks.set_success.assert_called_once()
            mocks.comment.assert_called_once()
            gh_cmd = next(
                (
                    c.kwargs.get("command", c.args[0] if c.args else "")
                    for c in mocks.run_cmd.call_args_list
                    if "gh pr create" in str(c)
                ),
                "",
            )
            assert "Cherry-pick from" in gh_cmd
            assert mock_pull_request.html_url in gh_cmd
            assert "test-pr-author" in gh_cmd
            assert "--assignee" not in gh_cmd
            runner_handler.repository.get_pull.return_value.add_to_assignees.assert_called_once_with("test-pr-author")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("scenario", "with_conflicts", "get_side_effect", "create_side_effect", "pr_create_ok"),
        [
            pytest.param(
                "missing-cherry-pick-label",
                False,
                UnknownObjectException(404, "Not found"),
                None,
                True,
                id="missing-cherry-pick-label",
            ),
            pytest.param(
                "missing-both-with-ai-conflicts",
                True,
                UnknownObjectException(404, "Not found"),
                None,
                True,
                id="missing-both-with-ai-conflicts",
            ),
            pytest.param(
                "concurrent-already-exists",
                False,
                UnknownObjectException(404, "Not found"),
                GithubException(
                    422,
                    {
                        "message": "Validation Failed",
                        "errors": [{"resource": "Label", "code": "already_exists", "field": "name"}],
                    },
                ),
                True,
                id="concurrent-already-exists",
            ),
            pytest.param(
                "existing-label-no-create",
                False,
                None,
                None,
                True,
                id="existing-label-no-create",
            ),
            pytest.param(
                "create-error-falls-through-to-pr-create",
                False,
                UnknownObjectException(404, "Not found"),
                GithubException(403, {"message": "Forbidden"}),
                False,
                id="create-error-falls-through-to-pr-create",
            ),
            pytest.param(
                "webhook-403-retries-with-app-token",
                False,
                UnknownObjectException(404, "Not found"),
                GithubException(403, {"message": "Forbidden"}),
                True,
                id="webhook-403-retries-with-app-token",
            ),
        ],
    )
    async def test_cherry_pick_ensures_repository_labels_before_pr_create(
        self,
        runner_handler: RunnerHandler,
        mock_pull_request: Mock,
        scenario: str,
        with_conflicts: bool,
        get_side_effect: Exception | None,
        create_side_effect: Exception | None,
        pr_create_ok: bool,
    ) -> None:
        """Missing CherryPicked-from-<branch> and ai-resolved-conflicts labels are created before gh pr create."""
        mock_pull_request.base.ref = "v5.0"
        runner_handler.github_webhook.label_colors = {"CherryPicked-from-": "blue"}

        events: list[tuple[str, str]] = []
        existing_label = Mock()
        existing_label.name = "CherryPicked-from-v5.0"
        runner_handler.repository.get_label = (
            Mock(side_effect=get_side_effect) if get_side_effect else Mock(return_value=existing_label)
        )

        def _create_label(*, name: str, color: str) -> None:
            events.append(("create_label", f"{name}:{color}"))
            if create_side_effect:
                raise create_side_effect

        runner_handler.repository.create_label = Mock(side_effect=_create_label)

        app_client = Mock()
        app_repo = Mock()
        app_repo.get_label = Mock(side_effect=UnknownObjectException(404, "Not found"))
        app_repo.create_label = Mock(
            side_effect=lambda *, name, color: events.append(("app_create_label", f"{name}:{color}"))
        )
        app_client.get_repo = Mock(return_value=app_repo)

        if with_conflicts:
            runner_handler.github_webhook.ai_features = {
                "ai-provider": "claude",
                "ai-model": "sonnet",
                "resolve-cherry-pick-conflicts-with-ai": {"enabled": True, "timeout-minutes": 10},
            }

        async def _run_command_side_effect(command: str, **kwargs: Any) -> tuple[bool, str, str]:
            if (
                with_conflicts
                and "cherry-pick" in command
                and "--continue" not in command
                and "rev-parse" not in command
            ):
                return (False, "", "CONFLICT (content): Merge conflict in file.py")
            if with_conflicts and "rev-parse --verify CHERRY_PICK_HEAD" in command:
                return (True, "abc123", "")
            if "gh pr create" in command:
                events.append(("gh_pr_create", command))
                if pr_create_ok:
                    return (True, "https://github.com/test-org/test-repo/pull/99", "")
                return (False, "", "could not add label: 'CherryPicked-from-v5.0' not found")
            return (True, "success", "")

        async with self.cherry_pick_setup(runner_handler, mock_pull_request) as mocks:
            mocks.run_cmd.side_effect = _run_command_side_effect
            app_token_val = "ghs_app_token_123" if scenario == "webhook-403-retries-with-app-token" else None
            with (
                patch(
                    "webhook_server.libs.handlers.runner_handler.call_ai",
                    new=AsyncMock(return_value=AIResult(success=True, text="resolved")),
                ),
                patch(
                    "webhook_server.libs.handlers.runner_handler.get_repository_github_app_token",
                    return_value=app_token_val,
                ),
                patch(
                    "webhook_server.libs.handlers.runner_handler.get_github_client",
                    return_value=app_client,
                ) as mock_get_client,
            ):
                await runner_handler.cherry_pick(mock_pull_request, "v4.20")

            if pr_create_ok:
                mocks.set_success.assert_called_once()
                mocks.set_failure.assert_not_called()
            else:
                mocks.set_failure.assert_called_once()
                mocks.set_success.assert_not_called()

            gh_idx = next(i for i, (kind, _) in enumerate(events) if kind == "gh_pr_create")
            if scenario == "existing-label-no-create":
                runner_handler.repository.create_label.assert_not_called()
                existing_label.edit.assert_not_called()
            elif scenario == "missing-both-with-ai-conflicts":
                assert events[:gh_idx] == [
                    ("create_label", "CherryPicked-from-v5.0:0000ff"),
                    ("create_label", "ai-resolved-conflicts:FFA500"),
                ]
            elif scenario == "webhook-403-retries-with-app-token":
                mock_get_client.assert_called_once_with("ghs_app_token_123")
                app_client.close.assert_called_once()
                assert events[:gh_idx] == [
                    ("create_label", "CherryPicked-from-v5.0:0000ff"),
                    ("app_create_label", "CherryPicked-from-v5.0:0000ff"),
                ]
            else:
                assert events[:gh_idx] == [("create_label", "CherryPicked-from-v5.0:0000ff")]

    @pytest.mark.asyncio
    async def test_cherry_pick_assignee_fallback_to_approver(
        self, runner_handler: RunnerHandler, mock_pull_request: Mock
    ) -> None:
        """Falls back to OWNERS approver when PR author cannot be assigned."""
        async with self.cherry_pick_setup(runner_handler, mock_pull_request) as mocks:
            cherry_pick_pr_mock = runner_handler.repository.get_pull.return_value
            cherry_pick_pr_mock.add_to_assignees = Mock(side_effect=[Exception("could not assign user"), None])
            mock_owners = Mock(root_approvers=["maintainer-1", "maintainer-2"])
            runner_handler.owners_file_handler = mock_owners

            await runner_handler.cherry_pick(mock_pull_request, "main")

            mocks.set_success.assert_called_once()
            assert cherry_pick_pr_mock.add_to_assignees.call_count == 2
            cherry_pick_pr_mock.add_to_assignees.assert_any_call("test-pr-author")
            cherry_pick_pr_mock.add_to_assignees.assert_any_call("maintainer-1")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("conflict_err", "cherry_pick_head_exists"),
        [
            pytest.param("CONFLICT (content): Merge conflict in file.py", True, id="content-conflict"),
            pytest.param(
                "CONFLICT (modify/delete): file.sh deleted in HEAD and modified in abc1234",
                False,
                id="modify-delete-auto-complete",
            ),
        ],
    )
    async def test_cherry_pick_ai_resolves_conflicts(
        self,
        runner_handler: RunnerHandler,
        mock_pull_request: Mock,
        conflict_err: str,
        cherry_pick_head_exists: bool,
    ) -> None:
        """AI resolves content & modify/delete conflicts, passes prompt/tools, labels PR, and mentions author."""
        runner_handler.github_webhook.ai_features = {
            "ai-provider": "claude",
            "ai-model": "sonnet",
            "resolve-cherry-pick-conflicts-with-ai": {"enabled": True, "timeout-minutes": 10},
        }

        async def run_command_side_effect(command: str, **kwargs: Any) -> tuple[bool, str, str]:
            if "cherry-pick" in command and "--continue" not in command and "rev-parse" not in command:
                return (False, "", conflict_err)
            if "rev-parse --verify CHERRY_PICK_HEAD" in command:
                return (
                    (True, "abc123", "") if cherry_pick_head_exists else (False, "", "fatal: Needed a single revision")
                )
            if "gh pr create" in command:
                return (True, "https://github.com/test-org/test-repo/pull/99", "")
            return (True, "success", "")

        async with self.cherry_pick_setup(runner_handler, mock_pull_request) as mocks:
            mocks.run_cmd.side_effect = run_command_side_effect
            with patch(
                "webhook_server.libs.handlers.runner_handler.call_ai",
                new=AsyncMock(return_value=AIResult(success=True, text="resolved")),
            ) as mock_ai:
                await runner_handler.cherry_pick(mock_pull_request, "main")

            mocks.restore_author.assert_awaited_once()
            mocks.set_success.assert_called_once()
            mock_ai.assert_called_once()
            assert "abc123" in str(mock_ai.call_args)
            assert "main" in str(mock_ai.call_args)
            assert mock_ai.call_args.kwargs.get("system_prompt")
            assert mock_ai.call_args.kwargs.get("tools")

            continue_calls = [c for c in mocks.run_cmd.call_args_list if "cherry-pick --continue" in str(c)]
            if cherry_pick_head_exists:
                assert continue_calls
            else:
                assert not continue_calls
                assert any("rev-parse" in str(c) for c in mocks.run_cmd.call_args_list)

            gh_cmd_str = str([c for c in mocks.run_cmd.call_args_list if "gh pr create" in str(c)][-1])
            assert "--label" in gh_cmd_str
            assert "ai-resolved-conflicts" in gh_cmd_str
            assert "CherryPicked-from-main" in gh_cmd_str

            assert any("@test-pr-author" in str(c) for c in mocks.comment.call_args_list)
            assert any("Cherry-pick conflicts were resolved by AI" in str(c) for c in mocks.comment.call_args_list)
            cp_comments = runner_handler.repository.get_pull.return_value.create_issue_comment.call_args_list
            assert any("@test-pr-author" in str(c) for c in cp_comments)
            assert any("AI automatically resolved merge conflicts" in str(c) for c in cp_comments)

    @pytest.mark.asyncio
    async def test_cherry_pick_ai_resolved_comment_failure_does_not_crash(
        self, runner_handler: RunnerHandler, mock_pull_request: Mock
    ) -> None:
        runner_handler.github_webhook.ai_features = {
            "ai-provider": "claude",
            "ai-model": "test-model",
            "resolve-cherry-pick-conflicts-with-ai": {"enabled": True},
        }

        async def run_command_side_effect(command: str, **kwargs: Any) -> tuple[bool, str, str]:
            if "cherry-pick" in command and "--continue" not in command:
                return (False, "", "CONFLICT (content): Merge conflict")
            if "gh pr create" in command:
                return (True, "https://github.com/test-org/test-repo/pull/99", "")
            return (True, "success", "")

        async with self.cherry_pick_setup(runner_handler, mock_pull_request) as mocks:
            mocks.run_cmd.side_effect = run_command_side_effect
            runner_handler.repository.get_pull.return_value.create_issue_comment = Mock(
                side_effect=GithubException(403, "API error", {})
            )
            with patch.object(
                runner_handler,
                "_resolve_cherry_pick_with_ai",
                new=AsyncMock(return_value=(True, " 2 files changed", "")),
            ):
                await runner_handler.cherry_pick(mock_pull_request, "main")

            mocks.set_success.assert_called_once()
            mocks.comment.assert_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("ai_features", "ai_result", "continue_empty", "expect_ai_called"),
        [
            pytest.param(None, None, False, False, id="not-configured"),
            pytest.param(
                {
                    "ai-provider": "claude",
                    "ai-model": "sonnet",
                    "resolve-cherry-pick-conflicts-with-ai": {"enabled": False},
                },
                None,
                False,
                False,
                id="disabled",
            ),
            pytest.param(
                {
                    "ai-provider": "claude",
                    "ai-model": "sonnet",
                    "resolve-cherry-pick-conflicts-with-ai": {"enabled": True, "timeout-minutes": 10},
                },
                AIResult(success=False, text="AI failed"),
                False,
                True,
                id="ai-fails",
            ),
            pytest.param(
                {
                    "ai-provider": "claude",
                    "ai-model": "sonnet",
                    "resolve-cherry-pick-conflicts-with-ai": {"enabled": True, "timeout-minutes": 10},
                },
                AIResult(success=True, text="resolved"),
                True,
                True,
                id="empty-resolution",
            ),
        ],
    )
    async def test_cherry_pick_ai_fallback_to_manual(
        self,
        runner_handler: RunnerHandler,
        mock_pull_request: Mock,
        ai_features: dict[str, Any] | None,
        ai_result: AIResult | None,
        continue_empty: bool,
        expect_ai_called: bool,
    ) -> None:
        runner_handler.github_webhook.ai_features = ai_features

        async def run_command_side_effect(command: str, **kwargs: Any) -> tuple[bool, str, str]:
            if "cherry-pick" in command and "--continue" not in command and "rev-parse" not in command:
                return (False, "", "CONFLICT (content): Merge conflict in file.py")
            if "rev-parse --verify CHERRY_PICK_HEAD" in command:
                return (True, "abc123", "")
            if continue_empty and "cherry-pick --continue" in command:
                return (False, "", "The previous cherry-pick is now empty\n    git commit --allow-empty\n")
            return (True, "success", "")

        async with self.cherry_pick_setup(runner_handler, mock_pull_request) as mocks:
            mocks.run_cmd.side_effect = run_command_side_effect
            with patch(
                "webhook_server.libs.handlers.runner_handler.call_ai",
                new=AsyncMock(return_value=ai_result),
            ) as mock_ai:
                await runner_handler.cherry_pick(mock_pull_request, "main")

            mocks.set_failure.assert_called()
            if expect_ai_called:
                mock_ai.assert_called_once()
                assert any("Manual cherry-pick is needed" in str(c) for c in mocks.comment.call_args_list)
                assert not any("AI conflict resolution rejected:" in str(c) for c in mocks.comment.call_args_list)
            else:
                mock_ai.assert_not_called()
            if continue_empty:
                assert not any("commit --allow-empty" in str(c) for c in mocks.run_cmd.call_args_list)

    @pytest.mark.asyncio
    async def test_cherry_pick_ai_passes_context_and_verifies_scope(
        self, runner_handler: RunnerHandler, mock_pull_request: Mock
    ) -> None:
        """Verifies commit_hash/target_branch/pr_title forwarding and scope-reduction warning."""
        runner_handler.github_webhook.ai_features = {
            "ai-provider": "claude",
            "ai-model": "sonnet",
            "resolve-cherry-pick-conflicts-with-ai": {"enabled": True},
        }
        original_stat = " file1.py | 10 +\n file2.py | 5 +\n 2 files changed, 15 insertions(+)"

        async def run_command_side_effect(command: str, **kwargs: Any) -> tuple[bool, str, str]:
            if "cherry-pick" in command and "--continue" not in command and "rev-parse" not in command:
                return (False, "", "CONFLICT (content): Merge conflict in file.py")
            if "gh pr create" in command:
                return (True, "https://github.com/test-org/test-repo/pull/99", "")
            if "diff HEAD^..HEAD --stat" in command:
                return (True, " file1.py | 8 +\n 1 file changed, 8 insertions(+)", "")
            return (True, "success", "")

        async with self.cherry_pick_setup(runner_handler, mock_pull_request) as mocks:
            mocks.run_cmd.side_effect = run_command_side_effect
            with (
                patch.object(
                    runner_handler,
                    "_resolve_cherry_pick_with_ai",
                    new=AsyncMock(return_value=(True, original_stat, "")),
                ) as mock_resolve_ai,
                patch.object(runner_handler.logger, "warning") as mock_warn,
            ):
                await runner_handler.cherry_pick(mock_pull_request, "release-v2")

            mock_resolve_ai.assert_awaited_once()
            assert mock_resolve_ai.call_args.kwargs["commit_hash"] == "abc123"
            assert mock_resolve_ai.call_args.kwargs["target_branch"] == "release-v2"
            assert mock_resolve_ai.call_args.kwargs["pr_title"] == "feat: Test PR"
            assert any("Cherry-pick scope reduced" in str(c) for c in mock_warn.call_args_list)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("orig_name_status_result", "porcelain_status", "expect_git_rm"),
        [
            pytest.param(
                (True, "M\tfile.py\n", ""),
                "UU file.py",
                False,
                id="pure-content-conflict",
            ),
            pytest.param(
                (True, "D\told.py\n", ""),
                "UD old.py",
                True,
                id="original-commit-deleted-file",
            ),
            pytest.param(
                (True, "R100\told.py\tnew.py\n", ""),
                "UU new.py",
                True,
                id="original-commit-renamed-file",
            ),
            pytest.param(
                (True, "M\tfile.sh\n", ""),
                "DU file.sh",
                True,
                id="modify-delete-conflict",
            ),
            pytest.param(
                (False, "", "fatal: bad object"),
                "UU file.py",
                False,
                id="orig-name-status-fails",
            ),
        ],
    )
    async def test_cherry_pick_ai_git_rm_gating_and_prompt_context(
        self,
        runner_handler: RunnerHandler,
        mock_pull_request: Mock,
        orig_name_status_result: tuple[bool, str, str],
        porcelain_status: str,
        expect_git_rm: bool,
    ) -> None:
        """Gates git_rm custom tool and prompt guidance based on original commit statuses and porcelain conflicts."""
        runner_handler.github_webhook.ai_features = {
            "ai-provider": "claude",
            "ai-model": "sonnet",
            "resolve-cherry-pick-conflicts-with-ai": {"enabled": True, "timeout-minutes": 10},
        }

        async def run_command_side_effect(command: str, **kwargs: Any) -> tuple[bool, str, str]:
            if "cherry-pick abc123" in command:
                return (False, "", "CONFLICT (content): Merge conflict")
            if "show --diff-merges=first-parent --format= --name-status -M" in command and command.endswith(" abc123"):
                return orig_name_status_result
            if "show --diff-merges=first-parent --format= --name-status -M" in command and command.endswith(" HEAD"):
                return orig_name_status_result if orig_name_status_result[0] else (True, "M\tfile.py\n", "")
            if "status --porcelain" in command:
                return (True, f"{porcelain_status}\n", "")
            if "ls-files -u" in command:
                return (True, "", "")
            if "ls-tree --full-tree -l HEAD" in command:
                return (
                    True,
                    "100644 blob deadbeef     42\tfile.py\n"
                    "100644 blob deadbeef     42\tfile.sh\n"
                    "100644 blob deadbeef     42\tnew.py\n",
                    "",
                )
            if "diff HEAD^..HEAD --check" in command:
                return (True, "", "")
            if "gh pr create" in command:
                return (True, "https://github.com/test-org/test-repo/pull/99", "")
            return (True, "success", "")

        async with self.cherry_pick_setup(runner_handler, mock_pull_request) as mocks:
            mocks.run_cmd.side_effect = run_command_side_effect
            with patch(
                "webhook_server.libs.handlers.runner_handler.call_ai",
                new=AsyncMock(return_value=AIResult(success=True, text="resolved")),
            ) as mock_ai:
                await runner_handler.cherry_pick(mock_pull_request, "main")

            mock_ai.assert_awaited_once()
            custom_tool_names = [tool["name"] for tool in mock_ai.call_args.kwargs["custom_tools"]]
            assert ("git_rm" in custom_tool_names) is expect_git_rm
            assert {"git_diff", "git_log", "git_show", "git_status"}.issubset(custom_tool_names)

            prompt = mock_ai.call_args.kwargs["prompt"]
            if orig_name_status_result[0]:
                assert orig_name_status_result[1].strip() in prompt
            else:
                assert "File statuses in original commit" not in prompt
            assert porcelain_status in prompt
            assert ("git_rm" in prompt) is expect_git_rm
            mocks.set_success.assert_called_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "orig_name_status",
            "head_name_status_result",
            "ls_files_u_out",
            "head_ls_tree_out",
            "orig_ls_tree_result",
            "diff_check_result",
            "expect_success",
            "expect_head_ls_tree_called",
        ),
        [
            pytest.param(
                "M\ttest.py",
                (True, "D\ttest.py\n", ""),
                "",
                "",
                (True, "", ""),
                (True, "", ""),
                False,
                False,
                id="reject-unexpected-deletion",
            ),
            pytest.param(
                "M\ttest.py",
                (True, "M\ttest.py\n", ""),
                "",
                "100644 blob e69de29bb2d1d6434b8b29ae775ad8c2e48c5391       0\ttest.py\n",
                (True, "100644 blob deadbeef1234567890abcdef1234567890abcdef     120\ttest.py\n", ""),
                (True, "", ""),
                False,
                True,
                id="reject-emptied-modified-file",
            ),
            pytest.param(
                "A\tnew.py",
                (True, "A\tnew.py\n", ""),
                "",
                "100644 blob e69de29bb2d1d6434b8b29ae775ad8c2e48c5391       0\tnew.py\n",
                (True, "100644 blob deadbeef1234567890abcdef1234567890abcdef     120\tnew.py\n", ""),
                (True, "", ""),
                False,
                True,
                id="reject-emptied-added-file",
            ),
            pytest.param(
                "A\tpkg/__init__.py",
                (True, "A\tpkg/__init__.py\n", ""),
                "",
                "100644 blob e69de29bb2d1d6434b8b29ae775ad8c2e48c5391       0\tpkg/__init__.py\n",
                (True, "100644 blob e69de29bb2d1d6434b8b29ae775ad8c2e48c5391       0\tpkg/__init__.py\n", ""),
                (True, "", ""),
                True,
                True,
                id="allow-legitimately-empty-added-file",
            ),
            pytest.param(
                "R100\told.py\tnew.py",
                (True, "R100\told.py\tnew.py\n", ""),
                "",
                "100644 blob e69de29bb2d1d6434b8b29ae775ad8c2e48c5391       0\tnew.py\n",
                (True, "100644 blob deadbeef1234567890abcdef1234567890abcdef     120\tnew.py\n", ""),
                (True, "", ""),
                False,
                True,
                id="reject-emptied-rename-destination",
            ),
            pytest.param(
                "M\ttest.py",
                (True, "M\ttest.py\n", ""),
                "100644 deadbeef 1\ttest.py\n",
                "",
                (True, "", ""),
                (True, "", ""),
                False,
                False,
                id="reject-unmerged-index-entry",
            ),
            pytest.param(
                "M\ttest.py",
                (True, "M\ttest.py\n", ""),
                "",
                "100644 blob deadbeef1234567890abcdef1234567890abcdef     120\ttest.py\n",
                (True, "", ""),
                (False, "test.py:12: leftover conflict marker\n", ""),
                False,
                True,
                id="reject-leftover-conflict-markers",
            ),
            pytest.param(
                "M\ttest.py",
                (True, "M\ttest.py\n", ""),
                "",
                "100644 blob deadbeef1234567890abcdef1234567890abcdef     120\ttest.py\n",
                (True, "", ""),
                (False, "", "fatal: bad object HEAD^"),
                False,
                True,
                id="reject-diff-check-fatal-error",
            ),
            pytest.param(
                "M\ttest.py",
                (True, "M\ttest.py\n", ""),
                "",
                "100644 blob e69de29bb2d1d6434b8b29ae775ad8c2e48c5391       0\ttest.py\n",
                (False, "", "fatal: bad revision"),
                (True, "", ""),
                False,
                True,
                id="reject-orig-ls-tree-fails",
            ),
            pytest.param(
                "M\ttest.py",
                (False, "", "fatal: bad object HEAD"),
                "",
                "",
                (True, "", ""),
                (True, "", ""),
                False,
                False,
                id="reject-head-name-status-fails",
            ),
            pytest.param(
                "M\ttest.py",
                (True, 'M\t"bad\\tfile.py"\n', ""),
                "",
                "",
                (True, "", ""),
                (True, "", ""),
                False,
                False,
                id="reject-c-quoted-path",
            ),
            pytest.param(
                "D\told.py",
                (True, "D\told.py\n", ""),
                "",
                "",
                (True, "", ""),
                (True, "", ""),
                True,
                False,
                id="allow-expected-deletion",
            ),
            pytest.param(
                "M\ttest.py",
                (True, "M\ttest.py\n", ""),
                "",
                "100644 blob deadbeef1234567890abcdef1234567890abcdef     120\ttest.py\n",
                (True, "", ""),
                (False, "test.py:5: trailing whitespace.\n", ""),
                True,
                True,
                id="allow-trailing-whitespace-only",
            ),
            pytest.param(
                "M\ttest.py",
                (True, "M\ttest.py\n", ""),
                "",
                "100644 blob deadbeef1234567890abcdef1234567890abcdef     120\ttest.py\n",
                (True, "", ""),
                (False, 'test.py:5: trailing whitespace.\n+    "leftover conflict marker"\n', ""),
                True,
                True,
                id="allow-echoed-marker-text-in-whitespace-diff",
            ),
            pytest.param(
                "M\ttest.py",
                (True, "M\ttest.py\n", ""),
                "",
                "100644 blob deadbeef1234567890abcdef1234567890abcdef     120\ttest.py\n",
                (True, "", ""),
                (False, "test.py:5: trailing whitespace.\n", "warning: something benign\n"),
                True,
                True,
                id="allow-nonfatal-stderr-warning-with-whitespace",
            ),
            pytest.param(
                "M\t__init__.py",
                (True, "M\t__init__.py\n", ""),
                "",
                "100644 blob e69de29bb2d1d6434b8b29ae775ad8c2e48c5391       0\t__init__.py\n",
                (True, "100644 blob e69de29bb2d1d6434b8b29ae775ad8c2e48c5391       0\t__init__.py\n", ""),
                (True, "", ""),
                True,
                True,
                id="allow-preexisting-zero-byte-file",
            ),
        ],
    )
    async def test_cherry_pick_ai_post_validation(
        self,
        runner_handler: RunnerHandler,
        mock_pull_request: Mock,
        orig_name_status: str,
        head_name_status_result: tuple[bool, str, str],
        ls_files_u_out: str,
        head_ls_tree_out: str,
        orig_ls_tree_result: tuple[bool, str, str],
        diff_check_result: tuple[bool, str, str],
        expect_success: bool,
        expect_head_ls_tree_called: bool,
    ) -> None:
        """Validates post-AI cherry-pick commit integrity and falls back to manual cherry-pick on bad resolutions."""
        runner_handler.github_webhook.ai_features = {
            "ai-provider": "claude",
            "ai-model": "sonnet",
            "resolve-cherry-pick-conflicts-with-ai": {"enabled": True, "timeout-minutes": 10},
        }

        async def run_command_side_effect(command: str, **kwargs: Any) -> tuple[bool, str, str]:
            if "cherry-pick abc123" in command:
                return (False, "", "CONFLICT (content): Merge conflict")
            if "show --diff-merges=first-parent --format= --name-status -M" in command and command.endswith(" abc123"):
                return (True, f"{orig_name_status}\n", "")
            if "show --diff-merges=first-parent --format= --name-status -M" in command and command.endswith(" HEAD"):
                return head_name_status_result
            if "status --porcelain" in command:
                return (True, "UU test.py\n", "")
            if "ls-files -u" in command:
                return (True, ls_files_u_out, "")
            if "rev-parse --verify CHERRY_PICK_HEAD" in command:
                return (True, "abc123", "")
            if "ls-tree --full-tree -l HEAD" in command:
                return (True, head_ls_tree_out, "")
            if "ls-tree --full-tree -l abc123" in command:
                return orig_ls_tree_result
            if "diff HEAD^..HEAD --check" in command:
                return diff_check_result
            if "gh pr create" in command:
                return (True, "https://github.com/test-org/test-repo/pull/99", "")
            return (True, "success", "")

        async with self.cherry_pick_setup(runner_handler, mock_pull_request) as mocks:
            mocks.run_cmd.side_effect = run_command_side_effect
            with patch(
                "webhook_server.libs.handlers.runner_handler.call_ai",
                new=AsyncMock(return_value=AIResult(success=True, text="resolved")),
            ):
                await runner_handler.cherry_pick(mock_pull_request, "main")

            executed_cmds = [c.kwargs.get("command", c.args[0] if c.args else "") for c in mocks.run_cmd.call_args_list]
            if ls_files_u_out:
                assert not any("cherry-pick --continue" in cmd for cmd in executed_cmds)
            else:
                assert any("cherry-pick --continue" in cmd for cmd in executed_cmds)
            assert any("ls-tree --full-tree -l HEAD" in cmd for cmd in executed_cmds) is expect_head_ls_tree_called

            if expect_success:
                mocks.set_success.assert_called_once()
                mocks.set_failure.assert_not_called()
                assert any("push origin" in cmd for cmd in executed_cmds)
                assert any("gh pr create" in cmd for cmd in executed_cmds)
            else:
                mocks.set_failure.assert_called_once()
                mocks.set_success.assert_not_called()
                assert not any("push origin" in cmd for cmd in executed_cmds)
                assert not any("gh pr create" in cmd for cmd in executed_cmds)
                assert any("Manual cherry-pick is needed" in str(c) for c in mocks.comment.call_args_list)
                summary = mocks.set_failure.call_args.kwargs["output"]["summary"]
                assert "AI conflict resolution rejected:" in summary
                assert any("AI conflict resolution rejected:" in str(c) for c in mocks.comment.call_args_list)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("pre_commit_enabled", "prek_fails", "diff_output", "expect_prek", "expect_autofix_commit"),
        [
            pytest.param(True, False, "", True, False, id="enabled-clean"),
            pytest.param(False, False, "", False, False, id="disabled-skips"),
            pytest.param(True, True, "file1.py\nfile2.py", True, True, id="autofix-committed-with-signoff"),
        ],
    )
    async def test_cherry_pick_pre_commit_flow(
        self,
        runner_handler: RunnerHandler,
        mock_pull_request: Mock,
        pre_commit_enabled: bool,
        prek_fails: bool,
        diff_output: str,
        expect_prek: bool,
        expect_autofix_commit: bool,
    ) -> None:
        runner_handler.github_webhook.pre_commit = pre_commit_enabled
        commands_executed: list[str] = []

        async def run_command_side_effect(*args: Any, **kwargs: Any) -> tuple[bool, str, str]:
            cmd = kwargs.get("command", args[0] if args else "")
            commands_executed.append(cmd)
            if prek_fails and "prek" in cmd and "run" in cmd:
                return (False, "", "Fixing files...")
            if diff_output and "diff --name-only" in cmd:
                return (True, diff_output, "")
            if "gh pr create" in cmd:
                return (True, "https://github.com/test-org/test-repo/pull/99", "")
            return (True, "success", "")

        async with self.cherry_pick_setup(runner_handler, mock_pull_request) as mocks:
            mocks.run_cmd.side_effect = run_command_side_effect
            await runner_handler.cherry_pick(mock_pull_request, "main")

        prek_cmds = [c for c in commands_executed if "prek" in c and "run" in c]
        assert bool(prek_cmds) is expect_prek
        if expect_autofix_commit:
            assert any("add -A" in c for c in commands_executed)
            commit_cmds = [c for c in commands_executed if "pre-commit auto-fix" in c]
            assert commit_cmds
            assert any("--signoff" in c for c in commit_cmds)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("diff_output", "git_add_ok", "expected_comment_substring"),
        [
            pytest.param("", True, "unfixable", id="unfixable-aborts"),
            pytest.param("file1.py", False, "git add", id="git-add-failure-aborts"),
        ],
    )
    async def test_cherry_pick_pre_commit_aborts_on_failure(
        self,
        runner_handler: RunnerHandler,
        mock_pull_request: Mock,
        diff_output: str,
        git_add_ok: bool,
        expected_comment_substring: str,
    ) -> None:
        async def run_command_side_effect(*args: Any, **kwargs: Any) -> tuple[bool, str, str]:
            cmd = kwargs.get("command", args[0] if args else "")
            if "prek" in cmd and "run" in cmd:
                return (False, "lint error", "unfixable error")
            if "diff --name-only" in cmd:
                return (True, diff_output, "")
            if not git_add_ok and "add -A" in cmd:
                return (False, "", "git add failed")
            return (True, "success", "")

        async with self.cherry_pick_setup(runner_handler, mock_pull_request) as mocks:
            mocks.run_cmd.side_effect = run_command_side_effect
            await runner_handler.cherry_pick(mock_pull_request, "main")

        mocks.set_failure.assert_called()
        mocks.set_success.assert_not_called()
        assert any(expected_comment_substring in str(c).lower() for c in mocks.comment.call_args_list)


class TestRunCommandCancellation:
    """run_command must clean up the whole process group when the surrounding task is cancelled."""

    @pytest.mark.asyncio
    async def test_run_command_kills_process_tree_on_cancel(self) -> None:
        """Cancelling a check must not leave podman/pytest grandchildren running."""
        subprocess_started = asyncio.Event()
        fake_process = Mock()
        fake_process.pid = 4242
        fake_process.returncode = None

        async def fake_communicate(**kwargs: Any) -> tuple[bytes, bytes]:
            subprocess_started.set()
            await asyncio.Event().wait()  # blocks until the task is cancelled
            return b"", b""

        fake_process.communicate = fake_communicate
        fake_process.wait = AsyncMock(return_value=0)

        with (
            patch(
                "webhook_server.utils.helpers.asyncio.create_subprocess_exec",
                new=AsyncMock(return_value=fake_process),
            ),
            patch("webhook_server.utils.helpers._kill_process_tree") as mock_kill_process_tree,
        ):
            task = asyncio.create_task(run_command("podman build .", log_prefix="[TEST]"))
            await subprocess_started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        mock_kill_process_tree.assert_called_once_with(fake_process)


class TestRestoreOriginalAuthorForCherryPick:
    """Test suite for _restore_original_author_for_cherry_pick method."""

    GIT_CMD = "git --work-tree=/tmp/test --git-dir=/tmp/test/.git"

    @pytest.fixture
    def runner_handler(self) -> RunnerHandler:
        mock_webhook = Mock()
        mock_webhook.hook_data = {"action": "opened"}
        mock_webhook.logger = Mock()
        mock_webhook.log_prefix = "[TEST]"
        mock_webhook.repository = Mock()
        mock_webhook.token = "test-token"  # pragma: allowlist secret
        mock_webhook.clone_repo_dir = "/tmp/test-repo"
        mock_webhook.mask_sensitive = False
        return RunnerHandler(mock_webhook, Mock())

    @staticmethod
    def _make_merged_pr(
        merge_commit_msg: str,
        author_name: str = "Test User",
        author_email: str = "test@example.com",
        merge_commit_sha: str = "abc123",
    ) -> tuple[Mock, Mock]:
        mock_pr = Mock(merge_commit_sha=merge_commit_sha)
        mock_merge_commit = Mock()
        mock_merge_commit.commit.message = merge_commit_msg
        mock_merge_commit.commit.author.name = author_name
        mock_merge_commit.commit.author.email = author_email
        return mock_pr, mock_merge_commit

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "merge_msg",
            "pr_commit_msg",
            "author_name",
            "author_email",
            "current_author",
            "current_msg",
            "expected_in_amend",
            "expect_warning",
        ),
        [
            pytest.param(
                "[Storage] Update owners\n\nSigned-off-by: Jenia Peimer <jpeimer@redhat.com>\n",
                None,
                "Jenia Peimer",
                "jpeimer@redhat.com",
                (True, "jpeimer\n86722603+jpeimer@users.noreply.github.com", ""),
                (True, "[Storage] Update owners\n\nSigned-off-by: jpeimer <jpeimer@redhat.com>\n", ""),
                ["Jenia Peimer <jpeimer@redhat.com>", "-m", "Signed-off-by: Jenia Peimer <jpeimer@redhat.com>"],
                False,
                id="email-mismatch",
            ),
            pytest.param(
                "Merge pull request #42 from user/branch",
                "feat: add feature\n\nSigned-off-by: Test User <test@example.com>\n",
                "Test User",
                "test@example.com",
                (True, "noreply\nnoreply@github.com", ""),
                (True, "feat: add feature\n\nSigned-off-by: noreply <noreply@github.com>\n", ""),
                ["Test User <test@example.com>"],
                False,
                id="fallback-to-pr-commits",
            ),
            pytest.param(
                "feat: test\n\nSigned-off-by: User <user@example.com>\n",
                None,
                "User",
                "user@example.com",
                (False, "", "fatal: bad revision"),
                (True, "feat: test\n\nSigned-off-by: noreply <noreply@github.com>\n", ""),
                ["User <user@example.com>"],
                True,
                id="author-read-failure-still-amends",
            ),
            pytest.param(
                "docs: update docs\n\nSigned-off-by: rnetser <rnetser@redhat.com>\n",
                None,
                "Ruth Netser",
                "rnetser@redhat.com",
                (True, "rnetser\nrnetser@redhat.com", ""),
                (True, "docs: update docs\n\nSigned-off-by: rnetser <rnetser@redhat.com>\n", ""),
                ["Ruth Netser <rnetser@redhat.com>"],
                False,
                id="signoff-name-mismatch-uses-merge-author",
            ),
            pytest.param(
                "feat: test\n\nSigned-off-by: User <user@example.com>\n",
                None,
                "User",
                "user@example.com",
                (True, "noreply\nnoreply@github.com", ""),
                (False, "", "fatal: could not read"),
                ["--no-edit", "User <user@example.com>"],
                True,
                id="message-read-failure-no-edit",
            ),
        ],
    )
    async def test_restore_author_amends(
        self,
        runner_handler: RunnerHandler,
        merge_msg: str,
        pr_commit_msg: str | None,
        author_name: str,
        author_email: str,
        current_author: tuple[bool, str, str],
        current_msg: tuple[bool, str, str],
        expected_in_amend: list[str],
        expect_warning: bool,
    ) -> None:
        mock_pr, mock_merge_commit = self._make_merged_pr(merge_msg, author_name, author_email)
        runner_handler.github_webhook.repository.get_commit.return_value = mock_merge_commit
        if pr_commit_msg is not None:
            pr_commit = Mock()
            pr_commit.commit.message = pr_commit_msg
            pr_commit.commit.author.name = author_name
            pr_commit.commit.author.email = author_email
            mock_pr.get_commits.return_value = [pr_commit]

        amend_commands: list[str] = []

        async def run_command_side_effect(command: str, **kwargs: Any) -> tuple[bool, str, str]:
            if "log -1 --format=%an%n%ae" in command:
                return current_author
            if "log -1 --format=%B" in command:
                return current_msg
            if "commit --amend" in command:
                amend_commands.append(command)
                return (True, "success", "")
            return (True, "", "")

        with (
            patch(
                "webhook_server.libs.handlers.runner_handler.run_command",
                new=AsyncMock(side_effect=run_command_side_effect),
            ),
            patch("asyncio.to_thread", new=AsyncMock(side_effect=lambda fn, *a, **kw: fn(*a, **kw))),
        ):
            result = await runner_handler._restore_original_author_for_cherry_pick(
                pull_request=mock_pr,
                git_cmd=self.GIT_CMD,
                github_token="test-token",  # pragma: allowlist secret
            )

        assert result is True
        assert len(amend_commands) == 1
        for expected in expected_in_amend:
            assert expected in amend_commands[0]
        if expect_warning:
            runner_handler.github_webhook.logger.warning.assert_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "scenario",
        ["already-matching", "no-signoff", "amend-fails", "api-error"],
    )
    async def test_restore_author_returns_false(self, runner_handler: RunnerHandler, scenario: str) -> None:
        if scenario == "api-error":
            mock_pr = Mock(merge_commit_sha="abc123")
            with patch(
                "webhook_server.libs.handlers.runner_handler.github_api_call",
                new=AsyncMock(side_effect=RuntimeError("GitHub API unavailable")),
            ):
                result = await runner_handler._restore_original_author_for_cherry_pick(
                    pull_request=mock_pr,
                    git_cmd=self.GIT_CMD,
                    github_token="test-token",  # pragma: allowlist secret
                )
            assert result is False
            runner_handler.github_webhook.logger.exception.assert_called()
            return

        if scenario == "no-signoff":
            mock_pr, mock_merge_commit = self._make_merged_pr("Merge pull request #42 from user/branch")
            pr_commit = Mock()
            pr_commit.commit.message = "feat: no sign-off"
            mock_pr.get_commits.return_value = [pr_commit]
        else:
            mock_pr, mock_merge_commit = self._make_merged_pr(
                "feat: something\n\nSigned-off-by: Test User <test@example.com>\n",
                author_name="Test User",
                author_email="test@example.com",
            )
        runner_handler.github_webhook.repository.get_commit.return_value = mock_merge_commit

        async def run_command_side_effect(command: str, **kwargs: Any) -> tuple[bool, str, str]:
            if scenario == "already-matching":
                if "log -1 --format=%an%n%ae" in command:
                    return (True, "Test User\ntest@example.com", "")
                if "log -1 --format=%B" in command:
                    return (True, "feat: something\n\nSigned-off-by: Test User <test@example.com>\n", "")
            else:
                if "log -1 --format=%an%n%ae" in command:
                    return (True, "noreply\nnoreply@github.com", "")
                if "log -1 --format=%B" in command:
                    return (True, "feat: something\n\nSigned-off-by: noreply <noreply@github.com>\n", "")
                if "commit --amend" in command:
                    return (False, "", "error: could not amend")
            return (True, "", "")

        with (
            patch(
                "webhook_server.libs.handlers.runner_handler.run_command",
                new=AsyncMock(side_effect=run_command_side_effect),
            ),
            patch("asyncio.to_thread", new=AsyncMock(side_effect=lambda fn, *a, **kw: fn(*a, **kw))),
        ):
            result = await runner_handler._restore_original_author_for_cherry_pick(
                pull_request=mock_pr,
                git_cmd=self.GIT_CMD,
                github_token="test-token",  # pragma: allowlist secret
            )
        assert result is False

    @pytest.mark.asyncio
    async def test_cancelled_error_is_reraised(self, runner_handler: RunnerHandler) -> None:
        """asyncio.CancelledError is re-raised, not swallowed."""
        mock_pr = Mock(merge_commit_sha="abc123")
        with (
            patch(
                "webhook_server.libs.handlers.runner_handler.github_api_call",
                new=AsyncMock(side_effect=asyncio.CancelledError()),
            ),
            pytest.raises(asyncio.CancelledError),
        ):
            await runner_handler._restore_original_author_for_cherry_pick(
                pull_request=mock_pr,
                git_cmd=self.GIT_CMD,
                github_token="test-token",  # pragma: allowlist secret
            )


def test_check_config_dataclass() -> None:
    """CheckConfig defaults, use_cwd flag, placeholder formatting, and immutability."""
    basic = CheckConfig(name="tox", command="tox --root {worktree_path}", title="Tox")
    assert basic.use_cwd is False
    assert basic.command.format(worktree_path="/tmp/wt") == "tox --root /tmp/wt"

    cwd_cfg = CheckConfig(name="custom", command="run test", title="Custom", use_cwd=True)
    assert cwd_cfg.use_cwd is True

    with pytest.raises(AttributeError):
        basic.name = "new-name"  # type: ignore[misc]


class TestRunCheck:
    """Test suite for the unified run_check method."""

    @pytest.fixture
    def runner_handler(self) -> RunnerHandler:
        mock_webhook = Mock()
        mock_webhook.hook_data = {"action": "opened"}
        mock_webhook.logger = Mock()
        mock_webhook.log_prefix = "[TEST]"
        mock_webhook.repository = Mock()
        mock_webhook.clone_repo_dir = "/tmp/test-repo"
        mock_webhook.mask_sensitive = True
        mock_webhook.token = "test-token"
        mock_webhook.pypi = {}
        mock_webhook.container_repository_username = "test-user"
        mock_webhook.container_repository_password = "test-pass"  # pragma: allowlist secret
        mock_webhook.ctx = None
        handler = RunnerHandler(mock_webhook)
        handler.check_run_handler.is_check_run_in_progress = AsyncMock(return_value=False)
        handler.check_run_handler.set_check_in_progress = AsyncMock()
        handler.check_run_handler.set_check_success = AsyncMock()
        handler.check_run_handler.set_check_failure = AsyncMock()
        handler.check_run_handler.get_check_run_text = Mock(return_value="output text")
        return handler

    @pytest.fixture
    def mock_pull_request(self) -> Mock:
        mock_pr = Mock(number=123)
        mock_pr.base = Mock(ref="main")
        mock_pr.head = Mock(ref="feature-branch", sha="pr-head-sha")
        return mock_pr

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("check_config", "in_progress", "checkout_ok", "cmd_result", "expected_cmd", "expected_cwd", "expect_success"),
        [
            pytest.param(
                CheckConfig(name="my-check", command="echo {worktree_path}", title="My Check"),
                False,
                True,
                (True, "ok", ""),
                "echo /tmp/worktree",
                None,
                True,
                id="success-with-placeholder",
            ),
            pytest.param(
                CheckConfig(name="cwd-check", command="run-in-dir", title="CWD Check", use_cwd=True),
                False,
                True,
                (True, "ok", ""),
                "run-in-dir",
                "/tmp/worktree",
                True,
                id="success-with-cwd",
            ),
            pytest.param(
                CheckConfig(name="rerun-check", command="echo test", title="Rerun"),
                True,
                True,
                (True, "ok", ""),
                "echo test",
                None,
                True,
                id="in-progress-rerun",
            ),
            pytest.param(
                CheckConfig(name="failing-check", command="false", title="Fail"),
                False,
                True,
                (False, "output", "error"),
                "false",
                None,
                False,
                id="command-failure",
            ),
            pytest.param(
                CheckConfig(name="checkout-fail", command="echo test", title="Fail"),
                False,
                False,
                None,
                None,
                None,
                False,
                id="checkout-failure",
            ),
        ],
    )
    async def test_run_check_lifecycle(
        self,
        runner_handler: RunnerHandler,
        mock_pull_request: Mock,
        check_config: CheckConfig,
        in_progress: bool,
        checkout_ok: bool,
        cmd_result: tuple[bool, str, str] | None,
        expected_cmd: str | None,
        expected_cwd: str | None,
        expect_success: bool,
    ) -> None:
        runner_handler.check_run_handler.is_check_run_in_progress = AsyncMock(return_value=in_progress)
        mock_checkout_cm = AsyncMock()
        mock_checkout_cm.__aenter__ = AsyncMock(
            return_value=(checkout_ok, "/tmp/worktree" if checkout_ok else "", "out", "err")
        )
        mock_checkout_cm.__aexit__ = AsyncMock(return_value=None)

        with (
            patch.object(runner_handler, "_checkout_worktree", return_value=mock_checkout_cm),
            patch(
                "webhook_server.libs.handlers.runner_handler.run_command",
                new=AsyncMock(return_value=cmd_result or (False, "", "")),
            ) as mock_run,
        ):
            await runner_handler.run_check(pull_request=mock_pull_request, check_config=check_config)

        runner_handler.check_run_handler.set_check_in_progress.assert_awaited_once_with(name=check_config.name)
        if checkout_ok:
            mock_run.assert_awaited_once()
            assert mock_run.call_args.kwargs["command"] == expected_cmd
            assert mock_run.call_args.kwargs["cwd"] == expected_cwd
            assert mock_run.call_args.kwargs["timeout"] == CHECK_COMMAND_TIMEOUT_SECONDS
        else:
            mock_run.assert_not_awaited()

        if expect_success:
            runner_handler.check_run_handler.set_check_success.assert_awaited_once()
            runner_handler.check_run_handler.set_check_failure.assert_not_awaited()
        else:
            runner_handler.check_run_handler.set_check_failure.assert_awaited_once()
            runner_handler.check_run_handler.set_check_success.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("stdout", "stderr", "expected_in_summary", "not_in_summary"),
        [
            pytest.param(
                "\n".join(f"PASSED test_{i}" for i in range(200)) + "\nFAILED test_last.py::test_x",
                "",
                "FAILED test_last.py::test_x",
                "PASSED test_0",
                id="tail-truncated-failure-summary",
            ),
            pytest.param(
                "",
                "Command timed out after 3600s",
                "Command timed out after 3600s",
                None,
                id="timeout-in-summary",
            ),
        ],
    )
    async def test_run_check_failure_populates_summary(
        self,
        runner_handler: RunnerHandler,
        mock_pull_request: Mock,
        stdout: str,
        stderr: str,
        expected_in_summary: str,
        not_in_summary: str | None,
    ) -> None:
        """Failing/timed-out checks populate summary with the tail error shown inline on GitHub."""
        check_config = CheckConfig(name="tox", command="tox", title="Tox")
        with (
            patch.object(runner_handler, "_checkout_worktree", return_value=TestRunnerHandler._worktree_checkout()),
            patch(
                "webhook_server.libs.handlers.runner_handler.run_command",
                new=AsyncMock(return_value=(False, stdout, stderr)),
            ),
        ):
            await runner_handler.run_check(pull_request=mock_pull_request, check_config=check_config)

        output = runner_handler.check_run_handler.set_check_failure.call_args.kwargs["output"]
        assert expected_in_summary in output["summary"]
        assert output["summary"].startswith("~~~")
        if not_in_summary is not None:
            assert not_in_summary not in output["summary"]


class TestBuildOciAnnotations:
    """Test suite for _build_oci_annotations and OCI revision handling in run_build_container."""

    @pytest.fixture
    def runner_handler(self) -> RunnerHandler:
        mock_webhook = Mock()
        mock_webhook.repository_full_name = "test-org/test-repo"
        mock_webhook.repository_name = "test-repo"
        mock_webhook.hook_data = {"head_commit": {"id": "push-sha-123"}}
        mock_webhook.container_oci_annotations_enabled = True
        mock_webhook.container_oci_static_annotations = {}
        mock_webhook.container_oci_auto_annotations = {
            "created": True,
            "source": True,
            "revision": True,
            "version": True,
            "title": True,
        }
        mock_webhook.container_build_args = []
        mock_webhook.container_command_args = []
        mock_webhook.container_context = ""
        mock_webhook.dockerfile = "Dockerfile"
        return RunnerHandler(mock_webhook, Mock())

    @pytest.mark.parametrize(
        ("enabled", "hook_data", "auto_cfg", "static_cfg", "kwargs", "expected_present", "expected_absent"),
        [
            pytest.param(False, {}, None, {}, {}, [], ["--annotation"], id="disabled"),
            pytest.param(
                True,
                {},
                None,
                {},
                {"revision": "pr-sha-abc123", "tag": "v1.0.0"},
                [
                    "--annotation",
                    "org.opencontainers.image.source=https://github.com/test-org/test-repo",
                    "org.opencontainers.image.revision=pr-sha-abc123",
                    "org.opencontainers.image.version=v1.0.0",
                    "org.opencontainers.image.title=test-repo",
                    "org.opencontainers.image.created=",
                ],
                [],
                id="auto-with-pr-and-tag",
            ),
            pytest.param(
                True,
                {"head_commit": {"id": "push-sha-123"}},
                None,
                {},
                {"tag": "v2.0.0"},
                ["org.opencontainers.image.revision=push-sha-123", "org.opencontainers.image.version=v2.0.0"],
                [],
                id="push-event",
            ),
            pytest.param(
                True,
                {"head_commit": None},
                None,
                {},
                {"tag": ""},
                ["org.opencontainers.image.source=https://github.com/test-org/test-repo"],
                ["org.opencontainers.image.revision", "org.opencontainers.image.version"],
                id="null-head-commit-and-empty-tag",
            ),
            pytest.param(
                True,
                {},
                None,
                {"org.opencontainers.image.revision": "static-rev", "org.opencontainers.image.vendor": "Test Corp"},
                {"revision": "generated-rev"},
                ["org.opencontainers.image.revision=static-rev", "org.opencontainers.image.vendor=Test Corp"],
                ["org.opencontainers.image.revision=generated-rev"],
                id="static-overrides-auto",
            ),
            pytest.param(
                True,
                {},
                {"created": False, "source": False, "revision": True, "version": True, "title": True},
                {},
                {"revision": "sha1", "tag": "v1.0"},
                ["org.opencontainers.image.revision=sha1", "org.opencontainers.image.version=v1.0"],
                ["org.opencontainers.image.created", "org.opencontainers.image.source"],
                id="selective-auto-disable",
            ),
            pytest.param(
                True,
                {},
                {"created": False, "source": False, "revision": False, "version": False, "title": False},
                {},
                {"revision": "sha1", "tag": "v1.0"},
                [],
                ["--annotation"],
                id="all-auto-disabled-no-static",
            ),
            pytest.param(
                True,
                {},
                {"created": False, "source": False, "revision": False, "version": False, "title": False},
                {"com.example.team": "platform", "com.example.build-id": "12345"},
                {},
                ["com.example.team=platform", "com.example.build-id=12345"],
                [],
                id="custom-annotation-keys",
            ),
        ],
    )
    def test_build_oci_annotations(
        self,
        runner_handler: RunnerHandler,
        enabled: bool,
        hook_data: dict[str, Any],
        auto_cfg: dict[str, bool] | None,
        static_cfg: dict[str, str],
        kwargs: dict[str, Any],
        expected_present: list[str],
        expected_absent: list[str],
    ) -> None:
        runner_handler.github_webhook.container_oci_annotations_enabled = enabled
        runner_handler.github_webhook.hook_data = hook_data
        if auto_cfg is not None:
            runner_handler.github_webhook.container_oci_auto_annotations = auto_cfg
        runner_handler.github_webhook.container_oci_static_annotations = static_cfg

        result = runner_handler._build_oci_annotations(**kwargs)
        for token in expected_present:
            assert token in result
        for token in expected_absent:
            assert token not in result

    def test_annotation_values_are_shell_safe(self, runner_handler: RunnerHandler) -> None:
        runner_handler.github_webhook.container_oci_static_annotations = {
            "org.opencontainers.image.description": "A test image; with special chars & more",
        }
        tokens = shlex.split(runner_handler._build_oci_annotations())
        assert "--annotation" in tokens
        assert "org.opencontainers.image.description=A test image; with special chars & more" in tokens

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("is_merged", "revision_mode", "expected_revision", "expected_checkout"),
        [
            (False, "auto", "pr-sha-abc123", "pr-sha-abc123"),
            (True, "auto", "merge-sha-def456", "merge-sha-def456"),
            (True, "static", "static-revision", "merge-sha-def456"),
            (True, "disabled", None, "merge-sha-def456"),
        ],
        ids=["open-pr", "merged-pr", "merged-static-revision", "merged-auto-revision-disabled"],
    )
    async def test_build_container_includes_oci_annotations(
        self,
        runner_handler: RunnerHandler,
        is_merged: bool,
        revision_mode: str,
        expected_revision: str | None,
        expected_checkout: str,
    ) -> None:
        """Build annotations and checkout use the same selected revision."""
        runner_handler.github_webhook.build_and_push_container = True
        runner_handler.github_webhook.container_build_args = []
        runner_handler.github_webhook.container_command_args = []
        runner_handler.github_webhook.container_context = ""
        runner_handler.github_webhook.dockerfile = "Dockerfile"
        runner_handler.github_webhook.container_repository_username = ""
        runner_handler.github_webhook.pypi = {}
        if revision_mode == "static":
            runner_handler.github_webhook.container_oci_static_annotations = {
                "org.opencontainers.image.revision": "static-revision"
            }
        elif revision_mode == "disabled":
            runner_handler.github_webhook.container_oci_auto_annotations["revision"] = False

        mock_pr = Mock(number=1, merge_commit_sha="merge-sha-def456")
        mock_pr.head.sha = "pr-sha-abc123"
        mock_pr.base.ref = "main"

        with (
            patch("asyncio.to_thread", new_callable=AsyncMock, side_effect=lambda fn, *a, **kw: fn(*a, **kw)),
            patch.object(
                runner_handler.github_webhook, "container_repository_and_tag", return_value="test/repo:latest"
            ),
            patch.object(
                runner_handler, "_checkout_worktree", return_value=TestRunnerHandler._worktree_checkout()
            ) as mock_checkout,
            patch.object(
                runner_handler, "run_podman_command", new=AsyncMock(return_value=(True, "ok", ""))
            ) as mock_cmd,
            patch.object(
                runner_handler.check_run_handler, "is_check_run_in_progress", new=AsyncMock(return_value=False)
            ),
            patch.object(runner_handler.check_run_handler, "get_check_run_text", return_value="test output"),
            patch.object(runner_handler.check_run_handler, "get_check_run_summary", return_value="test summary"),
            patch.object(runner_handler.check_run_handler, "set_check_in_progress", new=AsyncMock()),
            patch.object(runner_handler.check_run_handler, "set_check_success", new=AsyncMock()),
        ):
            await runner_handler.run_build_container(pull_request=mock_pr, is_merged=is_merged)

        cmd_arg = mock_cmd.call_args.kwargs["command"]
        assert "--annotation" in cmd_arg
        assert "org.opencontainers.image.source=https://github.com/test-org/test-repo" in cmd_arg
        if expected_revision is None:
            assert "org.opencontainers.image.revision=" not in cmd_arg
        else:
            assert f"org.opencontainers.image.revision={expected_revision}" in cmd_arg
        assert mock_checkout.call_args.kwargs["pull_request"] is mock_pr
        assert mock_checkout.call_args.kwargs.get("checkout", "") == expected_checkout

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("revision_mode", "set_check"),
        [
            pytest.param("auto", False, id="auto-no-check"),
            pytest.param("auto", True, id="auto-with-check"),
            pytest.param("static", False, id="static-revision"),
            pytest.param("disabled", False, id="auto-revision-disabled"),
        ],
    )
    async def test_merged_build_without_merge_commit_fails_before_build(
        self, runner_handler: RunnerHandler, revision_mode: str, set_check: bool
    ) -> None:
        runner_handler.github_webhook.build_and_push_container = True
        if revision_mode == "static":
            runner_handler.github_webhook.container_oci_static_annotations = {
                "org.opencontainers.image.revision": "static-revision"
            }
        elif revision_mode == "disabled":
            runner_handler.github_webhook.container_oci_auto_annotations["revision"] = False

        mock_pr = Mock(merge_commit_sha=None)
        mock_pr.base.ref = "main"

        with (
            patch("asyncio.to_thread", new_callable=AsyncMock, side_effect=lambda fn, *a, **kw: fn(*a, **kw)),
            patch.object(runner_handler, "_checkout_worktree") as mock_checkout,
            patch.object(runner_handler, "run_podman_command", new=AsyncMock()) as mock_cmd,
            patch.object(runner_handler.check_run_handler, "set_check_failure", new=AsyncMock()) as mock_failure,
        ):
            await runner_handler.run_build_container(pull_request=mock_pr, is_merged=True, set_check=set_check)

        if set_check:
            mock_failure.assert_awaited_once_with(
                name=BUILD_CONTAINER_STR,
                output={
                    "title": "Build container",
                    "summary": "",
                    "text": "Merged container build requires a merge commit SHA",
                },
            )
        else:
            mock_failure.assert_not_awaited()
        mock_checkout.assert_not_called()
        mock_cmd.assert_not_awaited()


class TestRebasePr:
    """Test suite for rebase_pr method."""

    @pytest.fixture
    def runner_handler(self) -> RunnerHandler:
        mock_webhook = Mock()
        mock_webhook.hook_data = {"action": "opened"}
        mock_webhook.logger = Mock()
        mock_webhook.log_prefix = "[TEST]"
        mock_webhook.repository = Mock()
        mock_webhook.repository.clone_url = "https://github.com/test/repo.git"
        mock_webhook.token = "test-token"  # pragma: allowlist secret
        mock_webhook.clone_repo_dir = "/tmp/test-repo"
        mock_webhook.mask_sensitive = False
        mock_webhook.auto_verified_and_merged_users = ["bot-user[bot]"]
        mock_webhook.app_bot_login = "manage-repositories-app[bot]"
        mock_webhook.repository_full_name = "test/repo"
        mock_webhook.ctx = None
        mock_owners = Mock()
        mock_owners.is_user_valid_to_run_commands = AsyncMock(return_value=True)
        mock_owners.is_user_repository_maintainer = AsyncMock(
            side_effect=lambda username: username in ("maintainer1", "org-admin")
        )
        mock_owners.get_all_repository_maintainers = AsyncMock(return_value=[])
        return RunnerHandler(mock_webhook, mock_owners)

    @pytest.fixture
    def mock_pull_request(self) -> Mock:
        mock_pr = Mock(number=123, state="open", assignees=[], labels=[])
        mock_pr.base.ref = "main"
        mock_pr.head.ref = "feature-branch"
        mock_pr.head.repo = Mock(full_name="test/repo")
        mock_pr.user = Mock(login="test-user", type="User")
        mock_pr.create_issue_comment = Mock()
        return mock_pr

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("pr_user", "assignees", "reviewed_user", "check_effective_maintainer"),
        [
            pytest.param("test-user", [], "test-user", False, id="owner"),
            pytest.param("manage-repositories-app[bot]", ["test-user"], "test-user", False, id="bot-pr-assignee"),
            pytest.param("manage-repositories-app[bot]", ["orig"], "maintainer1", False, id="bot-pr-maintainer"),
            pytest.param("pr-owner", [], "org-admin", True, id="effective-maintainer"),
        ],
    )
    async def test_rebase_pr_allowed(
        self,
        runner_handler: RunnerHandler,
        mock_pull_request: Mock,
        pr_user: str,
        assignees: list[str],
        reviewed_user: str,
        check_effective_maintainer: bool,
    ) -> None:
        mock_pull_request.user.login = pr_user
        mock_pull_request.assignees = [Mock(login=a) for a in assignees]

        with (
            patch("asyncio.to_thread", new=AsyncMock(side_effect=lambda fn, *a, **kw: fn(*a, **kw))),
            patch.object(runner_handler, "_checkout_worktree", return_value=TestRunnerHandler._worktree_checkout()),
            patch(
                "webhook_server.libs.handlers.runner_handler.run_command",
                new=AsyncMock(return_value=(True, "success", "")),
            ),
        ):
            await runner_handler.rebase_pr(mock_pull_request, reviewed_user=reviewed_user)

        assert any("successfully" in str(c).lower() for c in mock_pull_request.create_issue_comment.call_args_list)
        if check_effective_maintainer:
            runner_handler.owners_file_handler.is_user_repository_maintainer.assert_awaited_once_with(reviewed_user)
            runner_handler.owners_file_handler.get_all_repository_maintainers.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("state", "head_repo", "pr_user", "assignees", "reviewed_user", "expected_substring"),
        [
            pytest.param("closed", "test/repo", "test-user", [], "test-user", "open", id="closed-pr"),
            pytest.param("open", "fork-owner/repo", "test-user", [], "test-user", "fork", id="fork-pr"),
            pytest.param(
                "open",
                "test/repo",
                "manage-repositories-app[bot]",
                ["orig"],
                "random-user",
                "not authorized",
                id="bot-pr-unauthorized",
            ),
            pytest.param(
                "open",
                "test/repo",
                "pr-owner",
                [],
                "random-user",
                "Only the PR owner or maintainers can rebase.",
                id="non-owner-non-maintainer",
            ),
        ],
    )
    async def test_rebase_pr_rejected(
        self,
        runner_handler: RunnerHandler,
        mock_pull_request: Mock,
        state: str,
        head_repo: str,
        pr_user: str,
        assignees: list[str],
        reviewed_user: str,
        expected_substring: str,
    ) -> None:
        mock_pull_request.state = state
        mock_pull_request.head.repo.full_name = head_repo
        mock_pull_request.user.login = pr_user
        mock_pull_request.assignees = [Mock(login=a) for a in assignees]

        with patch("asyncio.to_thread", new=AsyncMock(side_effect=lambda fn, *a, **kw: fn(*a, **kw))):
            await runner_handler.rebase_pr(mock_pull_request, reviewed_user=reviewed_user)

        mock_pull_request.create_issue_comment.assert_called_once()
        assert expected_substring.lower() in str(mock_pull_request.create_issue_comment.call_args).lower()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("checkout_ok", "expected_substring"),
        [
            pytest.param(True, "rebase failed", id="conflict"),
            pytest.param(False, "failed", id="worktree-failure"),
        ],
    )
    async def test_rebase_pr_failures(
        self,
        runner_handler: RunnerHandler,
        mock_pull_request: Mock,
        checkout_ok: bool,
        expected_substring: str,
    ) -> None:
        async def side_effect_rebase(*args: Any, **kwargs: Any) -> tuple[bool, str, str]:
            cmd = kwargs.get("command", args[0] if args else "")
            if "rebase origin/" in cmd:
                return (False, "", "CONFLICT (content): Merge conflict in file.py")
            return (True, "success", "")

        checkout_cm = AsyncMock()
        checkout_cm.__aenter__ = AsyncMock(
            return_value=(checkout_ok, "/tmp/worktree-path" if checkout_ok else "", "worktree error", "stderr")
        )
        checkout_cm.__aexit__ = AsyncMock(return_value=None)

        with (
            patch("asyncio.to_thread", new=AsyncMock(side_effect=lambda fn, *a, **kw: fn(*a, **kw))),
            patch.object(runner_handler, "_checkout_worktree", return_value=checkout_cm),
            patch(
                "webhook_server.libs.handlers.runner_handler.run_command",
                new=AsyncMock(side_effect=side_effect_rebase),
            ),
        ):
            await runner_handler.rebase_pr(mock_pull_request, reviewed_user="test-user")

        assert any(
            expected_substring in str(call).lower() for call in mock_pull_request.create_issue_comment.call_args_list
        )


class TestBuildArgPlaceholders:
    """Test suite for container.build-args placeholder substitution."""

    @staticmethod
    def _handler() -> RunnerHandler:
        webhook = Mock()
        webhook.logger = Mock()
        webhook.log_prefix = "[TEST]"
        return RunnerHandler(webhook, Mock())

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("GIT_COMMIT={revision}", "GIT_COMMIT=sha-123"),
            ("GIT_REF={tag} BUILT_AT={created}", "GIT_REF=v1.0 BUILT_AT=2024-01-01T00:00:00Z"),
            ("REPO={repo} PR={pr_number}", "REPO=org/repo PR=42"),
            ("CMD=$(id) `id` ; echo", "CMD=$(id) `id` ; echo"),
        ],
    )
    def test_substitutes_known_placeholders_without_shell(self, value: str, expected: str) -> None:
        handler = self._handler()
        result = handler._substitute_build_arg_placeholders(
            value,
            {
                "revision": "sha-123",
                "tag": "v1.0",
                "created": "2024-01-01T00:00:00Z",
                "repo": "org/repo",
                "pr_number": "42",
            },
        )
        assert result == expected

    def test_unknown_placeholder_and_command_scope(self) -> None:
        handler = self._handler()
        assert handler._substitute_build_arg_placeholders("KEY={revison}", {"revision": "sha-123"}) == "KEY={revison}"
        handler.logger.warning.assert_called_once()
        assert "{revison}" in handler.logger.warning.call_args.args[0]

        result = handler._substitute_command_build_args(
            "--label example={tag} --build-arg KEY={tag} --build-arg=OTHER={tag}", {"tag": "pr-1"}
        )
        assert shlex.split(result) == [
            "--label",
            "example={tag}",
            "--build-arg",
            "KEY=pr-1",
            "--build-arg=OTHER=pr-1",
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("is_merged", "annotations_enabled", "static_created", "expected_revision", "image_ref", "expected_tag"),
        [
            (False, True, None, "pr-head-sha", "registry/repo:pr-123", "pr-123"),
            (True, True, None, "merge-sha", "registry/repo:main", "main"),
            (False, False, None, "pr-head-sha", "registry/repo:pr-123", "pr-123"),
            (False, True, "2020-01-01T00:00:00Z", "pr-head-sha", "registry/repo:pr-123", "pr-123"),
        ],
        ids=["open-auto-oci", "merged-auto-oci", "no-oci", "static-created-matches"],
    )
    async def test_build_command_gets_resolved_placeholders(
        self,
        is_merged: bool,
        annotations_enabled: bool,
        static_created: str | None,
        expected_revision: str,
        image_ref: str,
        expected_tag: str,
    ) -> None:
        webhook = Mock()
        webhook.logger = Mock()
        webhook.log_prefix = "[TEST]"
        webhook.repository_full_name = "org/repo"
        webhook.repository_name = "repo"
        webhook.hook_data = {}
        webhook.dockerfile = "Dockerfile"
        webhook.container_context = ""
        webhook.container_build_args = [
            "GIT_COMMIT={revision}",
            "GIT_REF={tag}",
            "REPO={repo}",
            "PR={pr_number}",
            "BUILT_AT={created}",
        ]
        webhook.container_command_args = []
        webhook.pypi = {}
        webhook.token = ""
        webhook.container_repository_username = ""
        webhook.container_repository_password = ""
        webhook.container_oci_annotations_enabled = annotations_enabled
        webhook.container_oci_static_annotations = (
            {"org.opencontainers.image.created": static_created} if static_created else {}
        )
        webhook.container_oci_auto_annotations = {
            "created": True,
            "source": True,
            "revision": True,
            "version": True,
            "title": True,
        }
        webhook.container_repository_and_tag = Mock(return_value=image_ref)
        handler = RunnerHandler(webhook, Mock())

        pull_request = Mock(number=123, merge_commit_sha="merge-sha")
        pull_request.head.sha = "pr-head-sha"

        with (
            patch.object(handler, "_checkout_worktree", return_value=TestRunnerHandler._worktree_checkout()),
            patch.object(
                handler, "run_podman_command", new=AsyncMock(return_value=(True, "success", ""))
            ) as run_podman,
            patch("asyncio.to_thread", new=AsyncMock(side_effect=lambda fn, *a, **kw: fn(*a, **kw))),
        ):
            await handler.run_build_container(
                pull_request=pull_request,
                is_merged=is_merged,
                set_check=False,
                command_args="--build-arg FROM_COMMAND={revision}",
            )

        command = run_podman.call_args.kwargs["command"]
        assert f"--build-arg GIT_COMMIT={expected_revision}" in command
        assert f"--build-arg GIT_REF={expected_tag}" in command
        assert "--build-arg REPO=org/repo" in command
        assert "--build-arg PR=123" in command
        assert f"--build-arg FROM_COMMAND={expected_revision}" in command
        if annotations_enabled:
            assert f"org.opencontainers.image.revision={expected_revision}" in command
            if static_created is not None:
                assert f"--build-arg BUILT_AT={static_created}" in command
                assert f"org.opencontainers.image.created={static_created}" in command
            else:
                created_annotation = re.search(r"org\.opencontainers\.image\.created=(\S+)", command)
                assert created_annotation is not None
                assert f"BUILT_AT={created_annotation.group(1)}" in command
        else:
            assert "org.opencontainers.image" not in command


class TestRunnerHandlerCheckConcurrency:
    """Integration tests for RunnerHandler check slot limiting, queueing, and stale PR skipping."""

    @staticmethod
    def _make_handler(
        tmp_path: Path,
        *,
        pr_number: int,
        sha: str,
        max_concurrent_checks: int = 2,
        live_state: str = "open",
        live_sha: str | None = None,
        active_checks: set[str] | None = None,
    ) -> tuple[RunnerHandler, Mock]:
        webhook = _build_mock_github_webhook(tmp_path)
        webhook.log_prefix = f"[PR:{pr_number}]"
        live_pr = Mock(state=live_state)
        live_pr.head = Mock(sha=live_sha or sha)
        webhook.repository.get_pull = Mock(return_value=live_pr)
        webhook.repository_by_github_app = Mock()
        webhook.last_commit = Mock(sha=sha)
        webhook.active_check_runs = {(sha, name): Mock() for name in (active_checks or set())}
        webhook.clone_repo_dir = str(tmp_path / f"clone-{pr_number}")
        webhook.tox_python_version = ""
        webhook.slack_webhook_url = ""
        webhook.container_repository_and_tag = Mock(return_value=f"ghcr.io/test/repo:pr-{pr_number}")
        webhook.config = Mock(data_dir=str(tmp_path / "shared-data"))
        webhook.max_concurrent_checks = max_concurrent_checks

        handler = RunnerHandler(webhook, Mock())
        handler.check_run_handler.is_check_run_in_progress = AsyncMock(return_value=False)
        handler.check_run_handler.set_check_queued = AsyncMock()
        handler.check_run_handler.set_check_in_progress = AsyncMock()
        handler.check_run_handler.set_check_success = AsyncMock(return_value=True)
        handler.check_run_handler.set_check_failure = AsyncMock()
        handler.check_run_handler.set_check_run_status = AsyncMock(return_value=True)

        pr = Mock(number=pr_number, title="feat: change", merge_commit_sha=sha)
        pr.base = Mock(ref="main")
        pr.head = Mock(sha=sha)
        return handler, pr

    async def test_heavy_checks_share_slots_while_cheap_checks_bypass(self, tmp_path: Path) -> None:
        """All heavy checks share the limit=2 slot pool, stay queued until active, and cheap checks do not wait."""
        active = 0
        peak = 0
        two_started = asyncio.Event()
        allow_finish = asyncio.Event()
        worktrees_created = 0
        in_progress_calls = 0
        timeouts_seen: list[int | None] = []

        @asynccontextmanager
        async def fake_checkout(*_args: Any, **_kwargs: Any) -> AsyncGenerator[tuple[bool, str, str, str]]:
            nonlocal worktrees_created
            worktrees_created += 1
            yield (True, str(tmp_path / "wt"), "", "")

        async def fake_run_command(*_args: Any, **kwargs: Any) -> tuple[bool, str, str]:
            nonlocal active, peak
            timeouts_seen.append(kwargs.get("timeout"))
            active += 1
            peak = max(peak, active)
            if active == 2 and not two_started.is_set():
                two_started.set()
            if not allow_finish.is_set():
                await allow_finish.wait()
            await asyncio.sleep(0)
            active -= 1
            return (True, "ok", "")

        handlers_and_prs = [
            self._make_handler(
                tmp_path,
                pr_number=i,
                sha=f"sha-{i}",
                max_concurrent_checks=2,
                active_checks={TOX_STR, PRE_COMMIT_STR, PYTHON_MODULE_INSTALL_STR, BUILD_CONTAINER_STR, "lint"},
            )
            for i in range(10)
        ]

        # Mix all 5 heavy check types across 10 PRs
        coros = []
        for idx, (handler, pr) in enumerate(handlers_and_prs):
            orig_in_progress = handler.check_run_handler.set_check_in_progress

            async def _track_in_progress(name: str, _orig: Any = orig_in_progress) -> None:
                nonlocal in_progress_calls
                in_progress_calls += 1
                await _orig(name=name)

            handler.check_run_handler.set_check_in_progress = AsyncMock(side_effect=_track_in_progress)
            if idx % 5 == 0:
                coros.append(handler.run_tox(pr))
            elif idx % 5 == 1:
                coros.append(handler.run_pre_commit(pr))
            elif idx % 5 == 2:
                coros.append(handler.run_install_python_module(pr))
            elif idx % 5 == 3:
                coros.append(handler.run_custom_check(pr, {"name": "lint", "command": "echo ok"}))
            else:
                coros.append(handler.run_build_container(pull_request=pr))

        cheap_handler, cheap_pr = self._make_handler(tmp_path, pr_number=99, sha="sha-99", max_concurrent_checks=2)

        with (
            patch.object(RunnerHandler, "_checkout_worktree", side_effect=fake_checkout),
            patch("webhook_server.libs.handlers.runner_handler.run_command", side_effect=fake_run_command),
            patch("asyncio.to_thread", new=inline_github_api_call),
        ):
            tasks = [asyncio.create_task(c) for c in coros]
            await asyncio.wait_for(two_started.wait(), timeout=5.0)
            await asyncio.sleep(0)

            # Only the 2 active checks transitioned to in_progress and created worktrees
            assert active == 2
            assert in_progress_calls == 2
            assert worktrees_created == 2

            # Cheap check runs immediately even while all heavy check slots are occupied
            await asyncio.wait_for(cheap_handler.run_conventional_title_check(cheap_pr), timeout=2.0)
            cheap_handler.check_run_handler.set_check_success.assert_awaited_once()

            allow_finish.set()
            await asyncio.wait_for(asyncio.gather(*tasks), timeout=5.0)

        assert peak == 2
        assert active == 0
        assert in_progress_calls == 10
        assert worktrees_created == 10
        # Full timeout was passed to every check command after acquiring its slot
        assert len(timeouts_seen) == 10
        assert all(t in (CHECK_COMMAND_TIMEOUT_SECONDS, CONTAINER_COMMAND_TIMEOUT_SECONDS) for t in timeouts_seen)
        # Already-queued PR checks did not emit redundant set_check_queued calls while waiting
        assert all(h.check_run_handler.set_check_queued.await_count == 0 for h, _ in handlers_and_prs)

    @pytest.mark.parametrize(
        ("check_kind", "live_state", "live_sha", "expected_summary_fragment"),
        [
            pytest.param("check", "closed", "sha-waiter", "no longer open", id="run_check-pr-closed"),
            pytest.param("check", "open", "sha-newer", "head moved", id="run_check-newer-commit"),
            pytest.param("container", "closed", "sha-waiter", "no longer open", id="build_container-pr-closed"),
            pytest.param("container", "open", "sha-newer", "head moved", id="build_container-newer-commit"),
        ],
    )
    async def test_waiting_check_skipped_when_pr_closed_or_superseded(
        self,
        tmp_path: Path,
        check_kind: str,
        live_state: str,
        live_sha: str,
        expected_summary_fragment: str,
    ) -> None:
        """A check that waited for a slot is skipped and cancelled if the PR closed or got a newer commit."""
        holder_started = asyncio.Event()
        release_holder = asyncio.Event()

        holder, holder_pr = self._make_handler(
            tmp_path, pr_number=1, sha="sha-holder", max_concurrent_checks=1, active_checks={TOX_STR}
        )
        waiter, waiter_pr = self._make_handler(
            tmp_path,
            pr_number=2,
            sha="sha-waiter",
            max_concurrent_checks=1,
            live_state=live_state,
            live_sha=live_sha,
            active_checks={TOX_STR, BUILD_CONTAINER_STR},
        )
        # Third check verifies the skipped waiter released its slot immediately
        third, third_pr = self._make_handler(
            tmp_path, pr_number=3, sha="sha-third", max_concurrent_checks=1, active_checks={TOX_STR}
        )

        @asynccontextmanager
        async def fake_checkout(*_args: Any, **_kwargs: Any) -> AsyncGenerator[tuple[bool, str, str, str]]:
            yield (True, str(tmp_path / "wt"), "", "")

        async def fake_run_command(*_args: Any, **_kwargs: Any) -> tuple[bool, str, str]:
            if not holder_started.is_set():
                holder_started.set()
                await release_holder.wait()
            return (True, "ok", "")

        with (
            patch.object(RunnerHandler, "_checkout_worktree", side_effect=fake_checkout) as mock_checkout,
            patch("webhook_server.libs.handlers.runner_handler.run_command", side_effect=fake_run_command),
            patch("asyncio.to_thread", new=inline_github_api_call),
        ):
            t_holder = asyncio.create_task(holder.run_tox(holder_pr))
            await asyncio.wait_for(holder_started.wait(), timeout=5.0)

            t_waiter = asyncio.create_task(
                waiter.run_tox(waiter_pr)
                if check_kind == "check"
                else waiter.run_build_container(pull_request=waiter_pr)
            )
            await asyncio.sleep(0)

            release_holder.set()
            await asyncio.wait_for(asyncio.gather(t_holder, t_waiter), timeout=5.0)

            # Waiter skipped without starting check or creating worktree (only holder created 1 worktree)
            assert mock_checkout.call_count == 1
            waiter.check_run_handler.set_check_in_progress.assert_not_awaited()
            waiter.check_run_handler.set_check_run_status.assert_awaited_once()
            status_kwargs = waiter.check_run_handler.set_check_run_status.call_args.kwargs
            assert status_kwargs["conclusion"] == "cancelled"
            assert expected_summary_fragment in status_kwargs["output"]["summary"]

            # Slot is free for the next check
            await asyncio.wait_for(third.run_tox(third_pr), timeout=5.0)
            third.check_run_handler.set_check_success.assert_awaited_once()

    async def test_merged_container_build_runs_after_waiting_even_though_pr_is_closed(self, tmp_path: Path) -> None:
        """A post-merge build-container run must not be skipped as stale when it waits for a slot."""
        holder_started = asyncio.Event()
        release_holder = asyncio.Event()
        holder, holder_pr = self._make_handler(
            tmp_path, pr_number=1, sha="sha-1", max_concurrent_checks=1, active_checks={TOX_STR}
        )
        merged_handler, merged_pr = self._make_handler(
            tmp_path, pr_number=2, sha="sha-merged", max_concurrent_checks=1, live_state="closed"
        )

        @asynccontextmanager
        async def fake_checkout(*_args: Any, **_kwargs: Any) -> AsyncGenerator[tuple[bool, str, str, str]]:
            yield (True, str(tmp_path / "wt"), "", "")

        async def fake_run_command(*_args: Any, **_kwargs: Any) -> tuple[bool, str, str]:
            if not holder_started.is_set():
                holder_started.set()
                await release_holder.wait()
            return (True, "ok", "")

        with (
            patch.object(RunnerHandler, "_checkout_worktree", side_effect=fake_checkout),
            patch("webhook_server.libs.handlers.runner_handler.run_command", side_effect=fake_run_command),
            patch.object(
                merged_handler, "run_podman_command", new=AsyncMock(return_value=(True, "built", ""))
            ) as mock_podman,
            patch("asyncio.to_thread", new=inline_github_api_call),
        ):
            t_holder = asyncio.create_task(holder.run_tox(holder_pr))
            await asyncio.wait_for(holder_started.wait(), timeout=5.0)
            t_merged = asyncio.create_task(
                merged_handler.run_build_container(pull_request=merged_pr, is_merged=True, set_check=False)
            )
            await asyncio.sleep(0)
            release_holder.set()
            await asyncio.wait_for(asyncio.gather(t_holder, t_merged), timeout=5.0)

        mock_podman.assert_awaited_once()

    async def test_retest_sets_queued_when_waiting_for_slot(self, tmp_path: Path) -> None:
        """A check without an existing queued run (such as /retest) marks itself queued while waiting."""
        holder_started = asyncio.Event()
        release_holder = asyncio.Event()
        holder, holder_pr = self._make_handler(
            tmp_path, pr_number=1, sha="sha-1", max_concurrent_checks=1, active_checks={TOX_STR}
        )
        # Empty active_checks simulates /retest where setup stage did not pre-queue the check
        retest, retest_pr = self._make_handler(
            tmp_path, pr_number=2, sha="sha-2", max_concurrent_checks=1, active_checks=set()
        )
        retest_queued = asyncio.Event()

        async def _mark_queued(name: str) -> None:
            retest_queued.set()

        retest.check_run_handler.set_check_queued = AsyncMock(side_effect=_mark_queued)

        @asynccontextmanager
        async def fake_checkout(*_args: Any, **_kwargs: Any) -> AsyncGenerator[tuple[bool, str, str, str]]:
            yield (True, str(tmp_path / "wt"), "", "")

        async def fake_run_command(*_args: Any, **_kwargs: Any) -> tuple[bool, str, str]:
            if not holder_started.is_set():
                holder_started.set()
                await release_holder.wait()
            return (True, "ok", "")

        with (
            patch.object(RunnerHandler, "_checkout_worktree", side_effect=fake_checkout),
            patch("webhook_server.libs.handlers.runner_handler.run_command", side_effect=fake_run_command),
            patch("asyncio.to_thread", new=inline_github_api_call),
        ):
            t_holder = asyncio.create_task(holder.run_tox(holder_pr))
            await asyncio.wait_for(holder_started.wait(), timeout=5.0)
            t_retest = asyncio.create_task(retest.run_tox(retest_pr))
            await asyncio.wait_for(retest_queued.wait(), timeout=5.0)
            retest.check_run_handler.set_check_in_progress.assert_not_awaited()
            release_holder.set()
            await asyncio.wait_for(asyncio.gather(t_holder, t_retest), timeout=5.0)

        retest.check_run_handler.set_check_queued.assert_awaited_once_with(name=TOX_STR)
        retest.check_run_handler.set_check_in_progress.assert_awaited_once_with(name=TOX_STR)
        retest.check_run_handler.set_check_success.assert_awaited_once()

    async def test_waiting_check_skips_when_live_pr_lookup_fails(self, tmp_path: Path) -> None:
        """If live PR state cannot be verified after waiting, the queued check is cancelled rather than started."""
        holder_started = asyncio.Event()
        release_holder = asyncio.Event()
        holder, holder_pr = self._make_handler(
            tmp_path, pr_number=1, sha="sha-1", max_concurrent_checks=1, active_checks={TOX_STR}
        )
        waiter, waiter_pr = self._make_handler(
            tmp_path, pr_number=2, sha="sha-2", max_concurrent_checks=1, active_checks={TOX_STR}
        )
        waiter.repository.get_pull = Mock(side_effect=RuntimeError("GitHub unavailable"))

        @asynccontextmanager
        async def fake_checkout(*_args: Any, **_kwargs: Any) -> AsyncGenerator[tuple[bool, str, str, str]]:
            yield (True, str(tmp_path / "wt"), "", "")

        async def fake_run_command(*_args: Any, **_kwargs: Any) -> tuple[bool, str, str]:
            if not holder_started.is_set():
                holder_started.set()
                await release_holder.wait()
            return (True, "ok", "")

        with (
            patch.object(RunnerHandler, "_checkout_worktree", side_effect=fake_checkout) as mock_checkout,
            patch("webhook_server.libs.handlers.runner_handler.run_command", side_effect=fake_run_command),
            patch("asyncio.to_thread", new=inline_github_api_call),
        ):
            t_holder = asyncio.create_task(holder.run_tox(holder_pr))
            await asyncio.wait_for(holder_started.wait(), timeout=5.0)
            t_waiter = asyncio.create_task(waiter.run_tox(waiter_pr))
            await asyncio.sleep(0)
            release_holder.set()
            await asyncio.wait_for(asyncio.gather(t_holder, t_waiter), timeout=5.0)

        assert mock_checkout.call_count == 1
        waiter.check_run_handler.set_check_in_progress.assert_not_awaited()
        waiter.check_run_handler.set_check_run_status.assert_awaited_once()
        assert waiter.check_run_handler.set_check_run_status.call_args.kwargs["conclusion"] == "cancelled"

    async def test_explicit_container_push_runs_after_waiting_and_does_not_hold_build_lock_while_queued(
        self, tmp_path: Path
    ) -> None:
        """Explicit /build-and-push-container survives head moves while queued and never holds build locks."""
        holder_started = asyncio.Event()
        release_holder = asyncio.Event()
        holder, holder_pr = self._make_handler(
            tmp_path, pr_number=1, sha="sha-1", max_concurrent_checks=1, active_checks={TOX_STR}
        )
        pusher, pusher_pr = self._make_handler(
            tmp_path,
            pr_number=2,
            sha="sha-old",
            live_sha="sha-newer",
            max_concurrent_checks=1,
            active_checks=set(),
        )
        pusher_pr.create_issue_comment = Mock()

        @asynccontextmanager
        async def fake_checkout(*_args: Any, **_kwargs: Any) -> AsyncGenerator[tuple[bool, str, str, str]]:
            yield (True, str(tmp_path / "wt"), "", "")

        async def fake_run_command(*_args: Any, **_kwargs: Any) -> tuple[bool, str, str]:
            if not holder_started.is_set():
                holder_started.set()
                await release_holder.wait()
            return (True, "ok", "")

        with (
            patch.object(RunnerHandler, "_checkout_worktree", side_effect=fake_checkout),
            patch("webhook_server.libs.handlers.runner_handler.run_command", side_effect=fake_run_command),
            patch.object(pusher, "run_podman_command", new=AsyncMock(return_value=(True, "ok", ""))) as mock_podman,
            patch("asyncio.to_thread", new=inline_github_api_call),
        ):
            t_holder = asyncio.create_task(holder.run_tox(holder_pr))
            await asyncio.wait_for(holder_started.wait(), timeout=5.0)
            t_push = asyncio.create_task(pusher.run_build_container(pull_request=pusher_pr, push=True, set_check=False))
            await asyncio.sleep(0)

            # While waiting for a check slot, the queued build must NOT be registered as an active build
            assert not _ACTIVE_CONTAINER_BUILDS

            release_holder.set()
            await asyncio.wait_for(asyncio.gather(t_holder, t_push), timeout=5.0)

        # Build + push both executed instead of being silently dropped
        assert mock_podman.await_count == 2


class TestSkipChecksIfOnlyChanged:
    """Deciding on and reporting checks that do not care about any file the PR touches."""

    ENABLED = (TOX_STR, PRE_COMMIT_STR, PYTHON_MODULE_INSTALL_STR, BUILD_CONTAINER_STR, "lint")

    @staticmethod
    def _open_pr(number: int, *, sha: str = "head-sha", base: str = "main") -> Mock:
        return Mock(number=number, head=Mock(sha=sha), base=Mock(ref=base))

    @pytest.fixture
    def handler(self, tmp_path: Path) -> RunnerHandler:
        webhook = _build_mock_github_webhook(tmp_path)
        webhook.last_commit = Mock(sha="head-sha")
        webhook.pr_head_sha = "head-sha"
        webhook.pr_base_ref = "main"
        webhook.current_pull_request_supported_retest = list(self.ENABLED)
        webhook.skip_checks_if_only_changed = {TOX_STR: ["**/*.md", "docs/**"]}
        webhook.repository.get_pulls = Mock(return_value=[self._open_pr(1)])
        handler = RunnerHandler(webhook, Mock(list_changed_files=AsyncMock(return_value=["README.md"])))
        handler.check_run_handler.set_check_run_status = AsyncMock(return_value=True)
        return handler

    @pytest.mark.parametrize(
        ("paths", "expected"),
        [
            pytest.param(["README.md", "a/b/.c/d.md", "docs/img/x.png"], {TOX_STR}, id="all-match"),
            pytest.param(["README.md", "src/app.py"], set(), id="one-does-not-match"),
            pytest.param(["docs/data.md", "src/data.py"], set(), id="rename-from-code"),
            pytest.param(["docs/é.md"], {TOX_STR}, id="non-ascii"),
            pytest.param(["docsx/a.txt"], set(), id="similar-folder"),
            pytest.param(["README.MD"], set(), id="case-sensitive"),
            pytest.param([], set(), id="empty-list"),
        ],
    )
    async def test_decision_by_paths(self, handler: RunnerHandler, paths: list[str], expected: set[str]) -> None:
        handler.owners_file_handler.list_changed_files.return_value = paths
        skippable, _ = await handler.find_skippable_checks(pull_request=Mock(number=1))
        assert skippable == expected
        handler.owners_file_handler.list_changed_files.assert_awaited_once_with(all_touched_paths=True)

    async def test_every_heavy_check_can_be_skipped_only_when_enabled(self, handler: RunnerHandler) -> None:
        handler.github_webhook.skip_checks_if_only_changed = {name: ["**/*.md"] for name in (*self.ENABLED, "typo")}
        skippable, paths = await handler.find_skippable_checks(pull_request=Mock(number=1))
        assert skippable == set(self.ENABLED)
        assert paths == ["README.md"]

        handler.github_webhook.current_pull_request_supported_retest = [PRE_COMMIT_STR]
        skippable, _ = await handler.find_skippable_checks(pull_request=Mock(number=1))
        assert skippable == {PRE_COMMIT_STR}

    async def test_no_setting_costs_nothing(self, handler: RunnerHandler) -> None:
        handler.github_webhook.skip_checks_if_only_changed = {}
        assert await handler.find_skippable_checks(pull_request=Mock(number=1)) == (set(), [])
        handler.owners_file_handler.list_changed_files.assert_not_awaited()
        handler.repository.get_pulls.assert_not_called()

    @pytest.mark.parametrize(
        "doubt", ["diff-error", "pulls-error", "shared-commit", "newer-commit", "retargeted", "pushed", "closed"]
    )
    async def test_checks_run_when_in_doubt(self, handler: RunnerHandler, doubt: str) -> None:
        if doubt == "diff-error":
            handler.owners_file_handler.list_changed_files.side_effect = RuntimeError("git diff failed")
        elif doubt == "pulls-error":
            handler.repository.get_pulls.side_effect = RuntimeError("API down")
        elif doubt == "shared-commit":
            handler.repository.get_pulls.return_value = [self._open_pr(1), self._open_pr(2, base="release")]
        elif doubt == "retargeted":
            handler.repository.get_pulls.return_value = [self._open_pr(1, base="release")]
        elif doubt == "pushed":
            handler.repository.get_pulls.return_value = [self._open_pr(1, sha="newer-sha")]
        elif doubt == "closed":
            handler.repository.get_pulls.return_value = [self._open_pr(2, sha="other-sha")]
        else:
            handler.github_webhook.last_commit.sha = "newer-sha"
        skippable, _ = await handler.find_skippable_checks(pull_request=Mock(number=1))
        assert skippable == set()

    async def test_decision_reraises_cancellation(self, handler: RunnerHandler) -> None:
        handler.owners_file_handler.list_changed_files.side_effect = asyncio.CancelledError
        with pytest.raises(asyncio.CancelledError):
            await handler.find_skippable_checks(pull_request=Mock(number=1))

    async def test_report_says_why_and_stays_within_github_limit(self, handler: RunnerHandler) -> None:
        paths = [f"docs/{index}-{'é' * 300}.md" for index in range(500)]
        await handler.report_skipped_check(check_name=TOX_STR, paths=paths)

        kwargs = handler.check_run_handler.set_check_run_status.await_args.kwargs
        assert kwargs["check_run"] == TOX_STR
        assert kwargs["conclusion"] == "skipped"
        assert "500" in kwargs["output"]["summary"]
        assert "/retest tox" in kwargs["output"]["summary"]
        assert "docs/0-" in kwargs["output"]["text"]
        assert "**/*.md" in kwargs["output"]["text"]
        assert len(kwargs["output"]["text"].encode()) < 65_535

    async def test_retest_ignores_the_setting(self, handler: RunnerHandler) -> None:
        """/retest and startup recovery share run_retests, which must always execute the check."""
        with patch.object(handler, "run_check", new=AsyncMock()) as run_check:
            await handler.run_retests(supported_retests=[PRE_COMMIT_STR], pull_request=Mock(number=1))
        run_check.assert_awaited_once()
