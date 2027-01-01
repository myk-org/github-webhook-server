"""Tests for custom check runs validation, mandatory filtering, queuing, and execution."""

import shlex
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest

from webhook_server.libs.github_api import GithubWebhook
from webhook_server.libs.handlers.check_run_handler import CheckRunHandler
from webhook_server.libs.handlers.pull_request_handler import PullRequestHandler
from webhook_server.libs.handlers.runner_handler import RunnerHandler
from webhook_server.utils.constants import CHECK_COMMAND_TIMEOUT_SECONDS


@pytest.fixture
def mock_github_webhook(tmp_path: Path) -> Mock:
    mock_webhook = Mock()
    mock_webhook.hook_data = {}
    mock_webhook.logger = Mock()
    mock_webhook.log_prefix = "[TEST]"
    mock_webhook.repository = Mock()
    mock_webhook.repository_by_github_app = Mock()
    mock_webhook.last_commit = Mock()
    mock_webhook.last_commit.sha = "test-sha-123"
    mock_webhook.clone_repo_dir = str(tmp_path / "test-repo")
    mock_webhook.mask_sensitive = True
    mock_webhook.token = "test-token"
    mock_webhook.pypi = {}
    mock_webhook.container_repository_username = "test-user"
    mock_webhook.container_repository_password = "test-pass"  # pragma: allowlist secret
    mock_webhook.security_suspicious_paths = []
    mock_webhook.security_committer_identity_check = False
    mock_webhook.security_mandatory = False
    mock_webhook.custom_check_runs = []
    mock_webhook.last_commit = Mock(sha="abc123")
    mock_webhook.config = Mock(data_dir=str(tmp_path))
    mock_webhook.max_concurrent_checks = 20
    return mock_webhook


@pytest.mark.parametrize(
    ("raw_checks", "known_executables", "expected_names"),
    [
        pytest.param([], set(), [], id="empty-list"),
        pytest.param(
            [{"name": "my-custom-check", "command": "uv tool run --from ruff ruff check"}],
            {"uv"},
            ["my-custom-check"],
            id="basic",
        ),
        pytest.param(
            [
                {"name": "mandatory-check", "command": "echo test", "mandatory": True},
                {"name": "optional-check", "command": "echo test", "mandatory": False},
            ],
            {"echo"},
            ["mandatory-check", "optional-check"],
            id="mandatory-and-optional",
        ),
        pytest.param(
            [
                {"name": "a", "command": "echo ok"},
                {"name": "a" * 64, "command": "echo ok"},
                {"name": "my_check.v1-2", "command": "echo ok"},
            ],
            {"echo"},
            ["a", "a" * 64, "my_check.v1-2"],
            id="valid-name-patterns",
        ),
        pytest.param(
            [{"name": "complex-check", "command": 'python -c "\nimport sys\nsys.exit(0)\n"'}],
            {"python"},
            ["complex-check"],
            id="multiline-command",
        ),
        pytest.param(
            [{"name": "full-path", "command": "/usr/local/bin/custom_tool --arg"}],
            {"/usr/local/bin/custom_tool"},
            ["full-path"],
            id="full-path-executable",
        ),
        pytest.param(
            [
                {"name": "env-prefixed", "command": "TOKEN=xyz PATH=/x/bin echo hi"},
                {"name": "single-env", "command": "DEBUG=true uv run pytest"},
            ],
            {"echo", "uv"},
            ["env-prefixed", "single-env"],
            id="env-var-prefixed",
        ),
    ],
)
def test_validate_custom_check_runs_valid(
    mock_github_webhook: Mock,
    raw_checks: list[dict[str, Any]],
    known_executables: set[str],
    expected_names: list[str],
) -> None:
    def mock_which(cmd: str) -> str | None:
        return f"/usr/bin/{cmd}" if cmd in known_executables else None

    with patch("shutil.which", side_effect=mock_which):
        validated = GithubWebhook._validate_custom_check_runs(mock_github_webhook, raw_checks)

    assert validated == raw_checks
    assert [c["name"] for c in validated] == expected_names
    mock_github_webhook.logger.warning.assert_not_called()


@pytest.mark.parametrize(
    ("raw_checks", "known_executables", "expected_names", "expected_diagnostics"),
    [
        pytest.param("not-a-list", {"echo"}, [], ["not a list"], id="non-list-root"),
        pytest.param(["not-a-dict"], {"echo"}, [], ["not a mapping"], id="non-dict-entry"),
        pytest.param([{"command": "echo test"}], {"echo"}, [], ["missing required 'name'"], id="missing-name"),
        pytest.param([{"name": 123, "command": "echo test"}], {"echo"}, [], ["not a string"], id="non-str-name"),
        pytest.param(
            [
                {"name": "check with spaces", "command": "echo test"},
                {"name": "check;injection", "command": "echo test"},
                {"name": "check$(cmd)", "command": "echo test"},
                {"name": "", "command": "echo test"},
                {"name": "a" * 65, "command": "echo test"},
            ],
            {"echo"},
            [],
            ["check with spaces", "check;injection", "check$(cmd)", "missing required 'name'", "a" * 65],
            id="unsafe-or-invalid-names",
        ),
        pytest.param(
            [{"name": "tox", "command": "echo test"}],
            {"echo"},
            [],
            ["tox", "conflicts with built-in"],
            id="builtin-collision",
        ),
        pytest.param(
            [
                {"name": "dup", "command": "echo 1"},
                {"name": "dup", "command": "echo 2"},
            ],
            {"echo"},
            ["dup"],
            ["Duplicate custom check name 'dup'"],
            id="duplicate-name",
        ),
        pytest.param(
            [
                {"name": "no-cmd"},
                {"name": "empty-cmd", "command": ""},
                {"name": "int-cmd", "command": 42},
                {"name": "whitespace-cmd", "command": "   \t\n"},
                {"name": "bad-quote", "command": "echo 'unterminated"},
                {"name": "only-env", "command": "VAR1=a VAR2=b"},
                {"name": "missing-exec", "command": "nonexistent_tool --arg"},
                {"name": "good-check", "command": "echo valid"},
            ],
            {"echo"},
            ["good-check"],
            [
                "no-cmd",
                "empty-cmd",
                "int-cmd",
                "whitespace-cmd",
                "bad-quote",
                "only-env",
                "missing-exec",
                "nonexistent_tool",
            ],
            id="invalid-commands-and-mixed-batch",
        ),
    ],
)
def test_validate_custom_check_runs_invalid(
    mock_github_webhook: Mock,
    raw_checks: object,
    known_executables: set[str],
    expected_names: list[str],
    expected_diagnostics: list[str],
) -> None:
    def mock_which(cmd: str) -> str | None:
        return f"/usr/bin/{cmd}" if cmd in known_executables else None

    with patch("shutil.which", side_effect=mock_which):
        validated = GithubWebhook._validate_custom_check_runs(mock_github_webhook, raw_checks)

    assert [c["name"] for c in validated] == expected_names
    per_check_warnings = [
        str(call.args[0])
        for call in mock_github_webhook.logger.warning.call_args_list
        if not str(call.args[0]).startswith("Skipped ")
    ]
    assert per_check_warnings
    for token in expected_diagnostics:
        assert any(token in msg for msg in per_check_warnings), (
            f"Expected diagnostic {token!r} in per-check warnings: {per_check_warnings}"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "command", "checkout_ok", "cmd_result", "expect_success", "expected_failure_text"),
    [
        pytest.param(
            "build", "uv tool run --from build python -m build", True, (True, "ok", ""), True, None, id="simple-ok"
        ),
        pytest.param(
            "long-check",
            "python -c \"\nimport sys\nprint('Running check')\nsys.exit(0)\n\"",
            True,
            (True, "ok", ""),
            True,
            None,
            id="multiline-ok",
        ),
        pytest.param(
            "sec", "uv tool run --from bandit bandit -r .", True, (False, "", "boom"), False, "boom", id="failure"
        ),
        pytest.param(
            "slow",
            "uv tool run --from pkg slow",
            True,
            (False, "", f"Command timed out after {CHECK_COMMAND_TIMEOUT_SECONDS}s"),
            False,
            f"Command timed out after {CHECK_COMMAND_TIMEOUT_SECONDS}s",
            id="timeout",
        ),
        pytest.param(
            "lint", "uv tool run --from pytest pytest", False, None, False, "checkout-err", id="checkout-failure"
        ),
    ],
)
async def test_run_custom_check(
    mock_github_webhook: Mock,
    tmp_path: Path,
    name: str,
    command: str,
    checkout_ok: bool,
    cmd_result: tuple[bool, str, str] | None,
    expect_success: bool,
    expected_failure_text: str | None,
) -> None:
    runner_handler = RunnerHandler(mock_github_webhook)
    runner_handler.check_run_handler.is_check_run_in_progress = AsyncMock(return_value=False)
    runner_handler.check_run_handler.set_check_in_progress = AsyncMock()
    runner_handler.check_run_handler.set_check_success = AsyncMock()
    runner_handler.check_run_handler.set_check_failure = AsyncMock()

    mock_pull_request = Mock(number=123)
    mock_pull_request.base = Mock(ref="main")

    worktree = tmp_path / "worktree"
    mock_checkout_cm = AsyncMock()
    mock_checkout_cm.__aenter__ = AsyncMock(
        return_value=(checkout_ok, str(worktree) if checkout_ok else "", "out", "checkout-err")
    )
    mock_checkout_cm.__aexit__ = AsyncMock(return_value=None)

    with (
        patch.object(runner_handler, "_checkout_worktree", return_value=mock_checkout_cm),
        patch(
            "webhook_server.libs.handlers.runner_handler.run_command",
            new=AsyncMock(return_value=cmd_result or (False, "", "")),
        ) as mock_run,
    ):
        await runner_handler.run_custom_check(
            pull_request=mock_pull_request,
            check_config={"name": name, "command": command},
        )

    runner_handler.check_run_handler.set_check_in_progress.assert_awaited_once_with(name=name)
    if checkout_ok:
        mock_run.assert_awaited_once()
        assert mock_run.call_args.kwargs["command"] == f"/bin/sh -c {shlex.quote(command)}"
        assert mock_run.call_args.kwargs["cwd"] == str(worktree)
    else:
        mock_run.assert_not_awaited()

    if expect_success:
        runner_handler.check_run_handler.set_check_success.assert_awaited_once()
        runner_handler.check_run_handler.set_check_failure.assert_not_awaited()
    else:
        runner_handler.check_run_handler.set_check_failure.assert_awaited_once()
        runner_handler.check_run_handler.set_check_success.assert_not_awaited()
        output = runner_handler.check_run_handler.set_check_failure.call_args.kwargs["output"]
        assert expected_failure_text is not None
        assert expected_failure_text in output["summary"]
        assert expected_failure_text in output["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("custom_checks", "expected_required"),
    [
        pytest.param(
            [
                {"name": "mandatory-1", "command": "echo 1", "mandatory": True},
                {"name": "optional-1", "command": "echo 2", "mandatory": False},
                {"name": "default-mandatory", "command": "echo 3"},
            ],
            {"mandatory-1", "default-mandatory"},
            id="mixed-mandatory-optional-and-default",
        ),
        pytest.param([], set(), id="no-custom-checks"),
    ],
)
async def test_all_required_status_checks_mandatory_filtering(
    mock_github_webhook: Mock, custom_checks: list[dict[str, Any]], expected_required: set[str]
) -> None:
    mock_github_webhook.custom_check_runs = custom_checks
    mock_github_webhook.tox = None
    mock_github_webhook.verified_job = None
    mock_github_webhook.build_and_push_container = None
    mock_github_webhook.pypi = None
    mock_github_webhook.conventional_title = None

    check_run_handler = CheckRunHandler(mock_github_webhook)
    check_run_handler._all_required_status_checks = {}
    mock_pull_request = Mock()
    mock_pull_request.base.ref = "main"

    with patch.object(check_run_handler, "get_branch_required_status_checks", return_value=[]):
        result = await check_run_handler.all_required_status_checks(pull_request=mock_pull_request)

    assert set(result) == expected_required


@pytest.mark.asyncio
async def test_both_mandatory_and_optional_checks_are_queued(mock_github_webhook: Mock) -> None:
    """Both mandatory and optional custom checks are queued on PR open/sync."""
    mock_github_webhook.custom_check_runs = [
        {"name": "mandatory-check", "command": "echo 1", "mandatory": True},
        {"name": "optional-check", "command": "echo 2", "mandatory": False},
        {"name": "default-mandatory", "command": "echo 3"},
    ]
    mock_github_webhook.skip_checks_if_only_changed = {}
    pull_request_handler = PullRequestHandler(mock_github_webhook, Mock())
    mock_pull_request = Mock(number=123, mergeable=True)
    mock_pull_request.base = Mock(ref="main")

    with (
        patch.object(pull_request_handler.owners_file_handler, "assign_reviewers", new=AsyncMock()),
        patch.object(pull_request_handler.labels_handler, "_add_label", new=AsyncMock()),
        patch.object(pull_request_handler, "label_pull_request_by_merge_state", new=AsyncMock()),
        patch.object(pull_request_handler.check_run_handler, "set_check_queued", new=AsyncMock()) as mock_queued,
        patch.object(pull_request_handler, "_process_verified_for_update_or_new_pull_request", new=AsyncMock()),
        patch.object(pull_request_handler.labels_handler, "add_size_label", new=AsyncMock()),
        patch.object(pull_request_handler, "add_pull_request_owner_as_assingee", new=AsyncMock()),
        patch.object(pull_request_handler.runner_handler, "run_tox", new=AsyncMock()),
        patch.object(pull_request_handler.runner_handler, "run_pre_commit", new=AsyncMock()),
        patch.object(pull_request_handler.runner_handler, "run_install_python_module", new=AsyncMock()),
        patch.object(pull_request_handler.runner_handler, "run_build_container", new=AsyncMock()),
        patch.object(pull_request_handler.runner_handler, "run_custom_check", new=AsyncMock()),
    ):
        await pull_request_handler.process_opened_or_synchronize_pull_request(pull_request=mock_pull_request)

    queued_names = {call.kwargs["name"] for call in mock_queued.call_args_list}
    assert {"mandatory-check", "optional-check", "default-mandatory"}.issubset(queued_names)
