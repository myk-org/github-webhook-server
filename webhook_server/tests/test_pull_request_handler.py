from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import re
import shlex
from collections.abc import Callable, Generator
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, call, patch

import httpx
import pytest
from github import GithubException
from github.PullRequest import PullRequest

from webhook_server.libs.github_api import GithubWebhook
from webhook_server.libs.handlers.check_run_handler import CheckRunHandler
from webhook_server.libs.handlers.owners_files_handler import OwnersFileHandler
from webhook_server.libs.handlers.pull_request_handler import CONFLICT_COMMENT_MARKER, PullRequestHandler
from webhook_server.tests.conftest import TEST_GITHUB_TOKEN
from webhook_server.utils.constants import (
    AI_RESOLVED_CONFLICTS_LABEL,
    APPROVED_BY_LABEL_PREFIX,
    CAN_BE_MERGED_STR,
    CHANGED_REQUESTED_BY_LABEL_PREFIX,
    CHERRY_PICK_LABEL_PREFIX,
    CHERRY_PICKED_LABEL,
    COMMENTED_BY_LABEL_PREFIX,
    HAS_CONFLICTS_LABEL_STR,
    HOLD_LABEL_STR,
    LGTM_BY_LABEL_PREFIX,
    MANUAL_MERGE_CHECK_RUN_EXTERNAL_ID,
    NEEDS_REBASE_LABEL_STR,
    VERIFIED_LABEL_STR,
    WIP_STR,
)

ORACLE_PATH = "webhook_server.libs.handlers.pull_request_handler.call_test_oracle"
GH_CLIENT_PATH = "webhook_server.libs.handlers.pull_request_handler.get_github_client"
RUN_CMD_PATH = "webhook_server.libs.handlers.pull_request_handler.run_command"
_AHEAD: dict[str, Any] = {"behind_by": 0, "status": "ahead"}
_GHCR_MATCH: tuple[dict[str, Any], list[dict[str, Any]]] = (
    {},
    [{"id": 1, "metadata": {"container": {"tags": ["pr-123"]}}}],
)
_GHCR_OTHER: tuple[dict[str, Any], list[dict[str, Any]]] = (
    {},
    [{"id": 1, "metadata": {"container": {"tags": ["other-tag"]}}}],
)
_GH404 = GithubException(404, {}, {})
_ROOT_APPRS = ["root_approver1", "root_approver2"]


class _AwaitableValue:
    def __init__(self, return_value: dict[str, Any] | None = None) -> None:
        self._value: dict[str, Any] = return_value or {}

    def __await__(self) -> Generator[Any, None, dict[str, Any]]:
        async def _inner() -> dict[str, Any]:
            return self._value

        return _inner().__await__()


def _owners_data(return_value: dict[str, Any] | None = None) -> _AwaitableValue:
    return _AwaitableValue(return_value)


class _Unset:
    """Sentinel distinguishing 'argument not given' from an explicit None."""

    def __repr__(self) -> str:
        return "<unset>"


_UNSET = _Unset()

_ALL_CHANGED_FILES = [
    "OWNERS",
    "folder1/OWNERS",
    "code/file.py",
    "README.md",
    "folder2/lib.py",
    "folder/folder4/another_file.txt",
    "folder5/file",
]

_REPO_OWNERS_TREE: dict[str, dict[str, Any]] = {
    ".": {"approvers": ["root_approver1", "root_approver2"], "reviewers": ["root_reviewer1", "root_reviewer2"]},
    "folder1": {
        "approvers": ["folder1_approver1", "folder1_approver2"],
        "reviewers": ["folder1_reviewer1", "folder1_reviewer2"],
    },
    "folder2": {},
    "folder/folder4": {
        "approvers": ["folder4_approver1", "folder4_approver2"],
        "reviewers": ["folder4_reviewer1", "folder4_reviewer2"],
    },
    "folder5": {
        "approvers": ["folder5_approver1", "folder5_approver2"],
        "reviewers": ["folder5_reviewer1", "folder5_reviewer2"],
        "root-approvers": False,
    },
}


def _make_graphql_thread(
    url: str | None = "https://github.com/test/pull/1#r1",
    path: str | None = "file1.py",
    line: int | None = 10,
    *,
    is_resolved: bool = False,
    is_outdated: bool = False,
    empty_comments: bool = False,
) -> dict[str, Any]:
    comments = [] if empty_comments else [{"url": url, "path": path, "line": line}]
    return {"isResolved": is_resolved, "isOutdated": is_outdated, "comments": {"nodes": comments}}


def _make_graphql_page(
    nodes: list[dict[str, Any]], *, has_next_page: bool = False, end_cursor: str | None = None
) -> dict[str, Any]:
    return {
        "data": {
            "repository": {
                "pullRequest": {
                    "reviewThreads": {
                        "pageInfo": {"hasNextPage": has_next_page, "endCursor": end_cursor},
                        "nodes": nodes,
                    }
                }
            }
        }
    }


def _close_task_coro(mock_create_task: Mock) -> None:
    """Assert asyncio.create_task received a coroutine and close it to avoid RuntimeWarning."""
    mock_create_task.assert_called_once()
    coro = mock_create_task.call_args.args[0]
    assert asyncio.iscoroutine(coro)
    coro.close()


def _configure_ghcr(
    handler: PullRequestHandler,
    *,
    repo: str = "ghcr.io/org/repo",
    password: str | None = "",
    requester: Mock | None = None,
    has_api: bool = True,
    mask_sensitive: bool = True,
) -> None:
    """Configure GithubWebhook attributes for GHCR tag deletion tests."""
    wh = handler.github_webhook
    wh.build_and_push_container = True
    wh.container_repository = repo
    wh.container_repository_and_tag = Mock(return_value=f"{repo}:pr-123")
    wh.container_repository_password = password
    wh.mask_sensitive = mask_sensitive
    wh.github_api = Mock(requester=requester) if has_api else None


@pytest.fixture(autouse=True)
def run_github_calls_inline() -> Generator[AsyncMock]:
    """Run github_api_call targets inline so mocks never reach a real worker thread."""

    async def _run_inline(function: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        return function(*args, **kwargs)

    with patch("asyncio.to_thread", new_callable=AsyncMock, side_effect=_run_inline) as mock_to_thread:
        yield mock_to_thread


class TestPullRequestHandler:
    """Test suite for PullRequestHandler class."""

    @pytest.fixture
    def handler(self) -> PullRequestHandler:
        """Create a PullRequestHandler instance with mocked dependencies."""
        wh = Mock(spec=GithubWebhook)
        wh.hook_data = {
            "action": "opened",
            "before": "aaa1111111111111111111111111111111111111",
            "after": "bbb2222222222222222222222222222222222222",
            "pull_request": {"number": 123, "merged": False, "title": "Test PR", "base": {"ref": "main"}},
            "sender": {"login": "test-user"},
            "label": {"name": "bug"},
        }
        wh.logger = MagicMock()
        wh.log_prefix = "[TEST]"
        wh.repository_full_name = "test-org/test-repo"
        wh.repository = Mock()
        wh.clone_repo_dir = "/tmp/test-clone-dir"
        wh._repo_cloned = True
        wh.issue_url_for_welcome_msg = "welcome-message-url"
        wh.parent_committer = "test-user"
        wh.auto_verified_and_merged_users = ["test-user"]
        wh.create_issue_for_new_pr = True
        wh.verified_job = True
        wh.build_and_push_container = True
        wh.container_repository_and_tag = Mock(return_value="test-repo:pr-123")
        wh.can_be_merged_required_labels = []
        wh.set_auto_merge_prs = []
        wh.auto_merge_enabled = True
        wh.container_repository = "docker.io/org/repo"
        wh.conventional_title = False
        wh.minimum_lgtm = 1
        wh.container_repository_username = "test-user"
        wh.container_repository_password = "test-password"  # pragma: allowlist secret
        wh.mask_sensitive = True
        wh.github_api = Mock()
        wh.tox = True
        wh.pre_commit = True
        wh.python_module_install = False
        wh.pypi = False
        wh.token = TEST_GITHUB_TOKEN
        wh.auto_verify_cherry_picked_prs = True
        wh.cherry_pick_assign_to_pr_author = True
        wh.allow_merge_command = False
        wh.merge_command_method = "squash"
        wh.last_commit = Mock()
        wh.ctx = None
        wh.enabled_labels = None
        wh.custom_check_runs = []
        wh.skip_checks_if_only_changed = {}
        wh.ai_features = None
        wh.required_conversation_resolution = False
        wh.security_suspicious_paths = []
        wh.security_committer_identity_check = True
        wh.security_mandatory = True
        wh.security_trusted_committers = ["github-webhook[bot]"]
        wh.app_bot_login = "github-webhook[bot]"
        wh.last_committer = "test-user"
        wh.welcome_extra_info = ""
        wh.config = Mock(get_value=Mock(return_value=None))

        owners = Mock(spec=OwnersFileHandler)
        owners.all_pull_request_approvers = ["approver1", "approver2"]
        owners.all_pull_request_reviewers = ["reviewer1", "reviewer2"]
        owners.root_approvers = ["root-approver"]
        owners.root_reviewers = ["root-reviewer"]
        owners.assign_reviewers = AsyncMock()

        pr_handler = PullRequestHandler(wh, owners)
        pr_handler.labels_handler = Mock(
            _add_label=AsyncMock(),
            _remove_label=AsyncMock(),
            add_size_label=AsyncMock(),
            pull_request_labels_names=AsyncMock(return_value=[]),
            wip_or_hold_labels_exists=Mock(return_value=False),
            is_label_enabled=Mock(return_value=True),
        )
        pr_handler.check_run_handler = Mock(
            set_check_queued=AsyncMock(),
            set_check_in_progress=AsyncMock(),
            set_check_success=AsyncMock(),
            set_check_failure=AsyncMock(),
            branch_protection_requires_up_to_date=AsyncMock(return_value=True),
        )
        pr_handler.runner_handler = Mock(
            run_container_build=AsyncMock(),
            run_tox=AsyncMock(),
            run_pre_commit=AsyncMock(),
            run_conventional_title_check=AsyncMock(),
            run_build_container=AsyncMock(),
            run_install_python_module=AsyncMock(),
            run_security_suspicious_paths=AsyncMock(),
            run_security_committer_identity=AsyncMock(),
            run_podman_command=AsyncMock(return_value=(0, "", "")),
            cherry_pick=AsyncMock(),
            find_skippable_checks=AsyncMock(return_value=(set(), [])),
            report_skipped_check=AsyncMock(),
            run_custom_check=AsyncMock(),
            run_retests=AsyncMock(),
        )
        return pr_handler

    @pytest.fixture
    def mock_pr(self) -> Mock:
        """Create a mock PullRequest instance."""
        pr = MagicMock()
        pr.number = 123
        pr.title = "Test PR"
        pr.body = "Test PR body"
        pr.html_url = "https://github.com/test/repo/pull/123"
        pr.labels = []
        pr.create_issue_comment = Mock()
        pr.edit = Mock()
        pr.is_merged = Mock(return_value=False)
        pr.base = Mock(ref="main")
        pr.head = Mock(ref="feature-branch", user=Mock(login="test-user"))
        pr.user = Mock(login="owner1")
        pr.mergeable = True
        pr.mergeable_state = "clean"
        pr.enable_automerge = Mock()
        pr.add_to_assignees = Mock()
        pr.get_issue_comments = Mock(return_value=[])
        pr.raw_data = {}
        return pr

    # ------------------------------------------------------------------
    # Webhook event dispatch & action routing
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("changes", "conventional_title", "expect_title_check"),
        [
            pytest.param({}, False, False, id="no-title-change"),
            pytest.param({"title": {"from": "old title"}}, True, True, id="title-changed"),
        ],
    )
    async def test_process_edited_action(
        self,
        handler: PullRequestHandler,
        mock_pr: Mock,
        changes: dict[str, Any],
        conventional_title: bool,
        expect_title_check: bool,
    ) -> None:
        """Test edited action updates WIP label and runs conventional title check when title changed."""
        handler.hook_data["action"] = "edited"
        handler.hook_data["changes"] = changes
        handler.github_webhook.conventional_title = conventional_title

        with patch.object(handler, "set_wip_label_based_on_title", new_callable=AsyncMock) as mock_wip:
            await handler.process_pull_request_webhook_data(mock_pr)

        mock_wip.assert_awaited_once_with(pull_request=mock_pr)
        if expect_title_check:
            handler.runner_handler.run_conventional_title_check.assert_awaited_once_with(pull_request=mock_pr)
        else:
            handler.runner_handler.run_conventional_title_check.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_ci_tasks_report_skippable_checks_instead_of_running_them(
        self, handler: PullRequestHandler, mock_pr: Mock
    ) -> None:
        runner = handler.runner_handler
        handler.github_webhook.custom_check_runs = [{"name": "lint", "command": "x"}, {"name": "scan", "command": "x"}]
        skippable = {"tox", "pre-commit", "python-module-install", "build-container", "lint"}
        runner.find_skippable_checks.return_value = (skippable, ["README.md"])

        await handler._run_pull_request_ci_tasks(pull_request=mock_pr)

        assert {c.kwargs["check_name"] for c in runner.report_skipped_check.await_args_list} == skippable
        for run in (runner.run_tox, runner.run_pre_commit, runner.run_install_python_module):
            run.assert_not_awaited()
        runner.run_build_container.assert_not_awaited()
        runner.run_custom_check.assert_awaited_once_with(
            pull_request=mock_pr, check_config={"name": "scan", "command": "x"}
        )
        runner.run_security_committer_identity.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("changes", "conclusions", "skippable", "expected_runs"),
        [
            pytest.param({"base": {}}, {"tox": ["skipped"]}, set(), ["tox"], id="no-longer-skippable"),
            pytest.param({"base": {}}, {"tox": ["skipped"], "lint": ["success"]}, set(), ["tox"], id="only-skipped"),
            pytest.param({"base": {}}, {"tox": ["skipped", "success"]}, set(), [], id="ran-after-the-skip"),
            pytest.param({"base": {}}, {"tox": ["skipped"]}, {"tox"}, [], id="still-skippable"),
            pytest.param({"base": {}}, {"other": ["skipped"]}, set(), [], id="check-not-enabled"),
            pytest.param({"base": {}}, {"verified": ["skipped"]}, set(), [], id="never-skipped-by-the-setting"),
            pytest.param({"base": {}}, None, set(), ["tox"], id="results-unreadable-runs-configured"),
            pytest.param({"body": {}}, {"tox": ["skipped"]}, set(), [], id="base-unchanged"),
        ],
    )
    async def test_base_branch_change_runs_skipped_checks(
        self,
        handler: PullRequestHandler,
        mock_pr: Mock,
        changes: dict[str, Any],
        conclusions: dict[str, list[str]] | None,
        skippable: set[str],
        expected_runs: list[str],
    ) -> None:
        """Conclusions are listed oldest first per check; GitHub's order must not matter."""
        handler.hook_data["action"] = "edited"
        handler.hook_data["changes"] = changes
        handler.github_webhook.skip_checks_if_only_changed = {"tox": ["*"]}
        handler.github_webhook.current_pull_request_supported_retest = ["tox", "lint", "verified"]
        handler.runner_handler.find_skippable_checks.return_value = (skippable, ["README.md"])
        handler.check_run_handler.is_server_check_run = Mock(return_value=True)
        if conclusions is None:
            handler.github_webhook.last_commit.get_check_runs.side_effect = RuntimeError("API down")
        else:
            runs = [
                SimpleNamespace(name=name, id=run_id, conclusion=conclusion)
                for name, history in conclusions.items()
                for run_id, conclusion in enumerate(history)
            ]
            handler.github_webhook.last_commit.get_check_runs.return_value = runs

        with patch.object(handler, "set_wip_label_based_on_title", new_callable=AsyncMock):
            await handler.process_pull_request_webhook_data(mock_pr)

        if expected_runs:
            handler.runner_handler.run_retests.assert_awaited_once_with(
                supported_retests=expected_runs, pull_request=mock_pr
            )
            queued = [c.kwargs["name"] for c in handler.check_run_handler.set_check_queued.await_args_list]
            assert queued == [CAN_BE_MERGED_STR, *expected_runs]
        else:
            handler.runner_handler.run_retests.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("action", ["opened", "reopened", "ready_for_review"])
    async def test_process_opened_reopened_ready_for_review_actions(
        self, handler: PullRequestHandler, mock_pr: Mock, action: str
    ) -> None:
        """Test opened/reopened/ready_for_review run setup tasks; only opened triggers test oracle."""
        handler.hook_data["action"] = action

        with (
            patch.object(handler, "create_issue_for_new_pull_request", new_callable=AsyncMock) as mock_issue,
            patch.object(handler, "set_wip_label_based_on_title", new_callable=AsyncMock) as mock_wip,
            patch.object(handler, "process_opened_or_synchronize_pull_request", new_callable=AsyncMock) as mock_proc,
            patch.object(handler, "set_pull_request_automerge", new_callable=AsyncMock) as mock_auto,
            patch(ORACLE_PATH, new_callable=AsyncMock) as mock_oracle,
            patch("asyncio.create_task") as mock_create_task,
        ):
            await handler.process_pull_request_webhook_data(mock_pr)

        mock_issue.assert_awaited_once_with(pull_request=mock_pr)
        mock_wip.assert_awaited_once_with(pull_request=mock_pr)
        mock_proc.assert_awaited_once_with(pull_request=mock_pr)
        mock_auto.assert_awaited_once_with(pull_request=mock_pr)
        if action == "opened":
            mock_oracle.assert_called_once_with(
                github_webhook=handler.github_webhook, pull_request=mock_pr, trigger="pr-opened"
            )
            _close_task_coro(mock_create_task)
        else:
            mock_oracle.assert_not_called()
            mock_create_task.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("merged", "branches", "assign"),
        [
            pytest.param(False, [], True, id="closed-not-merged"),
            pytest.param(True, ["branch1"], True, id="merged-single-cherry-pick"),
            pytest.param(True, ["branch1", "branch2"], True, id="merged-multiple-cherry-picks"),
            pytest.param(True, ["target-branch"], False, id="merged-cherry-pick-assign-disabled"),
        ],
    )
    async def test_process_closed_action(
        self, handler: PullRequestHandler, mock_pr: Mock, merged: bool, branches: list[str], assign: bool
    ) -> None:
        """Test closed action handles issue/tag cleanup and, when merged, cherry-picks, container, and open PRs."""
        handler.hook_data["action"] = "closed"
        handler.hook_data["pull_request"]["merged"] = merged
        handler.github_webhook.cherry_pick_assign_to_pr_author = assign
        mock_pr.labels = [Mock() for _ in branches]
        for lbl, branch in zip(mock_pr.labels, branches, strict=True):
            lbl.name = f"{CHERRY_PICK_LABEL_PREFIX}{branch}"

        with (
            patch.object(handler, "close_issue_for_merged_or_closed_pr", new_callable=AsyncMock) as mock_close,
            patch.object(handler, "delete_remote_tag_for_merged_or_closed_pr", new_callable=AsyncMock) as mock_del,
            patch.object(handler.runner_handler, "cherry_pick", new_callable=AsyncMock) as mock_cp,
            patch.object(handler.runner_handler, "run_build_container", new_callable=AsyncMock) as mock_build,
            patch.object(
                handler, "label_all_opened_pull_requests_merge_state_after_merged", new_callable=AsyncMock
            ) as mock_label_all,
        ):
            await handler.process_pull_request_webhook_data(mock_pr)

        mock_close.assert_awaited_once_with(pull_request=mock_pr, hook_action="closed")
        mock_del.assert_awaited_once_with(pull_request=mock_pr)
        if merged:
            assert mock_cp.await_count == len(branches)
            for branch in branches:
                mock_cp.assert_any_await(pull_request=mock_pr, target_branch=branch, assign_to_pr_owner=assign)
            mock_build.assert_awaited_once_with(push=True, set_check=False, is_merged=True, pull_request=mock_pr)
            mock_label_all.assert_awaited_once()
        else:
            mock_cp.assert_not_awaited()
            mock_build.assert_not_awaited()
            mock_label_all.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("action", "label_name", "verified_job", "expect_merge_check", "verified_check"),
        [
            pytest.param("labeled", "approved-approver1", False, True, None, id="labeled-approved"),
            pytest.param("labeled", VERIFIED_LABEL_STR, True, True, "success", id="labeled-verified"),
            pytest.param("unlabeled", VERIFIED_LABEL_STR, True, True, "queued", id="unlabeled-verified"),
            pytest.param("labeled", NEEDS_REBASE_LABEL_STR, True, True, None, id="labeled-needs-rebase"),
            pytest.param("unlabeled", NEEDS_REBASE_LABEL_STR, True, True, None, id="unlabeled-needs-rebase"),
            pytest.param("labeled", HAS_CONFLICTS_LABEL_STR, True, True, None, id="labeled-has-conflicts"),
            pytest.param("labeled", WIP_STR, False, True, None, id="labeled-wip"),
            pytest.param("labeled", "size/M", True, False, None, id="labeled-unrelated"),
            pytest.param("labeled", CAN_BE_MERGED_STR, False, False, None, id="labeled-can-be-merged-skipped"),
            pytest.param("unknown_action", "bug", True, False, None, id="unhandled-action"),
        ],
    )
    async def test_process_labeled_unlabeled_and_unhandled_actions(
        self,
        handler: PullRequestHandler,
        mock_pr: Mock,
        action: str,
        label_name: str,
        verified_job: bool,
        expect_merge_check: bool,
        verified_check: str | None,
    ) -> None:
        """Test labeled/unlabeled events trigger merge-readiness checks and verified check updates appropriately."""
        handler.hook_data["action"] = action
        handler.hook_data["label"] = {"name": label_name}
        handler.github_webhook.verified_job = verified_job
        handler.owners_file_handler.all_pull_request_approvers = ["approver1"]
        handler.owners_file_handler.all_pull_request_reviewers = ["approver1"]
        handler.owners_file_handler.root_approvers = ["approver1"]

        with patch.object(handler, "check_if_can_be_merged", new=AsyncMock()) as mock_check:
            await handler.process_pull_request_webhook_data(mock_pr)

        if expect_merge_check:
            mock_check.assert_awaited_once_with(pull_request=mock_pr)
        else:
            mock_check.assert_not_awaited()

        if verified_check == "success":
            handler.check_run_handler.set_check_success.assert_awaited_once_with(name=VERIFIED_LABEL_STR)
        elif verified_check == "queued":
            handler.check_run_handler.set_check_queued.assert_awaited_once_with(name=VERIFIED_LABEL_STR)
        else:
            handler.check_run_handler.set_check_success.assert_not_awaited()
            handler.check_run_handler.set_check_queued.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("action", "error_msg"), [("opened", "Task failed"), ("synchronize", "Sync failed")])
    async def test_process_opened_or_synchronize_async_exception(
        self, handler: PullRequestHandler, mock_pr: Mock, action: str, error_msg: str
    ) -> None:
        """Test async task failures in opened/synchronize events are logged via logger.error."""
        handler.hook_data["action"] = action
        issue_mock = AsyncMock(side_effect=Exception(error_msg)) if action == "opened" else AsyncMock()
        proc_mock = AsyncMock(side_effect=Exception(error_msg)) if action == "synchronize" else AsyncMock()

        with (
            patch.object(handler, "_is_clean_rebase", new=AsyncMock(return_value=False)),
            patch.object(handler, "create_issue_for_new_pull_request", new=issue_mock),
            patch.object(handler, "set_wip_label_based_on_title", new=AsyncMock()),
            patch.object(handler, "process_opened_or_synchronize_pull_request", new=proc_mock),
            patch.object(handler, "set_pull_request_automerge", new=AsyncMock()),
            patch.object(handler, "remove_labels_when_pull_request_sync", new=AsyncMock()),
            patch.object(handler, "_prepare_welcome_comment", return_value="welcome"),
            patch(ORACLE_PATH, new_callable=AsyncMock),
        ):
            await handler.process_pull_request_webhook_data(mock_pr)

        handler.logger.error.assert_called_with(f"[TEST] Async task failed: {error_msg}")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("action", ["opened", "synchronize"])
    async def test_workflow_cancellation_reraises_without_test_oracle(
        self, handler: PullRequestHandler, mock_pr: Mock, action: str
    ) -> None:
        """Test CancelledError in opened/synchronize workflow propagates without scheduling test oracle."""
        handler.hook_data["action"] = action

        with (
            patch.object(handler, "_is_clean_rebase", new=AsyncMock(return_value=False)),
            patch.object(handler, "create_issue_for_new_pull_request", new=AsyncMock()),
            patch.object(handler, "set_wip_label_based_on_title", new=AsyncMock()),
            patch.object(handler, "set_pull_request_automerge", new=AsyncMock()),
            patch.object(handler, "remove_labels_when_pull_request_sync", new=AsyncMock()),
            patch.object(
                handler, "process_opened_or_synchronize_pull_request", new=AsyncMock(side_effect=asyncio.CancelledError)
            ),
            patch(ORACLE_PATH) as mock_oracle,
            patch("asyncio.create_task") as mock_create_task,
        ):
            with pytest.raises(asyncio.CancelledError):
                await handler.process_pull_request_webhook_data(mock_pr)

        mock_oracle.assert_not_called()
        mock_create_task.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("action", "mode", "expected_trigger"),
        [
            pytest.param("synchronize", "normal", "pr-synchronized", id="sync-triggers-oracle"),
            pytest.param("opened", "conflicted", None, id="opened-conflicted-skips"),
            pytest.param("synchronize", "conflicted", None, id="sync-conflicted-skips"),
            pytest.param("opened", "unknown-mergeable", None, id="opened-unknown-mergeable-skips"),
            pytest.param("synchronize", "unknown-mergeable", None, id="sync-unknown-mergeable-skips"),
        ],
    )
    async def test_test_oracle_triggers_and_conflict_skips(
        self, handler: PullRequestHandler, mock_pr: Mock, action: str, mode: str, expected_trigger: str | None
    ) -> None:
        """Test oracle fires on clean opened/synchronize and is skipped on conflicts or unknown mergeability."""
        handler.hook_data["action"] = action
        mode_patch = (
            patch.object(handler, "_get_definitive_mergeable", new=AsyncMock(return_value=None))
            if mode == "unknown-mergeable"
            else patch.object(
                handler, "process_opened_or_synchronize_pull_request", new=AsyncMock(return_value=mode == "conflicted")
            )
        )

        with (
            patch.object(handler, "_is_clean_rebase", new=AsyncMock(return_value=False)),
            patch.object(handler, "create_issue_for_new_pull_request", new=AsyncMock()),
            patch.object(handler, "set_wip_label_based_on_title", new=AsyncMock()),
            patch.object(handler, "set_pull_request_automerge", new=AsyncMock()),
            patch.object(handler, "remove_labels_when_pull_request_sync", new=AsyncMock()),
            mode_patch,
            patch(ORACLE_PATH, new_callable=AsyncMock) as mock_oracle,
            patch("asyncio.create_task") as mock_create_task,
        ):
            await handler.process_pull_request_webhook_data(mock_pr)

        if expected_trigger is not None:
            mock_oracle.assert_called_once_with(
                github_webhook=handler.github_webhook, pull_request=mock_pr, trigger=expected_trigger
            )
            _close_task_coro(mock_create_task)
        else:
            mock_oracle.assert_not_called()
            mock_create_task.assert_not_called()

    @pytest.mark.asyncio
    async def test_conflict_cleanup_failure_preserves_skip_without_test_oracle(
        self, handler: PullRequestHandler, mock_pr: Mock
    ) -> None:
        """Failure removing review labels on a conflicted opened PR still skips test oracle."""
        handler.hook_data["action"] = "opened"

        with (
            patch.object(handler, "create_issue_for_new_pull_request", new=AsyncMock()),
            patch.object(handler, "set_wip_label_based_on_title", new=AsyncMock()),
            patch.object(handler, "set_pull_request_automerge", new=AsyncMock()),
            patch.object(handler, "_pull_request_has_conflicts", new=AsyncMock(return_value=True)),
            patch.object(
                handler.labels_handler,
                "pull_request_labels_names",
                new=AsyncMock(return_value=[HAS_CONFLICTS_LABEL_STR]),
            ),
            patch.object(
                handler,
                "remove_labels_when_pull_request_sync",
                new=AsyncMock(side_effect=RuntimeError("cleanup failed")),
            ),
            patch(ORACLE_PATH, new_callable=AsyncMock) as mock_oracle,
            patch("asyncio.create_task") as mock_create_task,
        ):
            await handler.process_pull_request_webhook_data(mock_pr)

        mock_oracle.assert_not_called()
        mock_create_task.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("title", "expect_add"), [("WIP: Test PR", True), ("Test PR", False)])
    async def test_set_wip_label_based_on_title(
        self, handler: PullRequestHandler, mock_pr: Mock, title: str, expect_add: bool
    ) -> None:
        """Test WIP label is added when title starts with WIP and removed otherwise."""
        mock_pr.title = title
        await handler.set_wip_label_based_on_title(pull_request=mock_pr)
        if expect_add:
            handler.labels_handler._add_label.assert_awaited_once_with(pull_request=mock_pr, label=WIP_STR)
        else:
            handler.labels_handler._remove_label.assert_awaited_once_with(pull_request=mock_pr, label=WIP_STR)

    # ------------------------------------------------------------------
    # Welcome comment, retest, AI features, merge requirements & regenerate
    # ------------------------------------------------------------------

    @pytest.mark.parametrize(
        ("overrides", "expected", "forbidden"),
        [
            pytest.param(
                {"allow_merge_command": True, "merge_command_method": "squash"},
                [
                    "auto-verified user",
                    "Issue Creation",
                    "* `/merge` - Merge now via squash",
                    "* `/automerge` - Enable automatic merging when all requirements are met "
                    "(effective maintainers and approvers only)",
                    "* `/automerge cancel` - Remove automerge label (effective maintainers and approvers only)",
                    "(opt-in via `allow-merge-command`; effective maintainers, root approvers, or approvers of every "
                    "matched dir — and `root-approvers: false` for all of them)",
                    "\n#### Container Operations\n",
                    "\n#### Cherry-pick Operations\n",
                ],
                [],
                id="auto-verified-squash-merge-container",
            ),
            pytest.param(
                {"allow_merge_command": True, "merge_command_method": "rebase", "parent_committer": "other-user"},
                ["Issue Creation", "* `/merge` - Merge now via rebase"],
                ["auto-verified user"],
                id="non-auto-verified-rebase-merge",
            ),
            pytest.param(
                {"create_issue_for_new_pr": False, "build_and_push_container": False, "allow_merge_command": False},
                ["Disabled for this repository", "\n#### Cherry-pick Operations\n"],
                ["`/merge`", "#### Container Operations", "all`#### Cherry-pick"],
                id="issue-container-disabled-structure",
            ),
        ],
    )
    def test_prepare_welcome_comment_and_structure(
        self, handler: PullRequestHandler, overrides: dict[str, Any], expected: list[str], forbidden: list[str]
    ) -> None:
        """Test welcome comment content, conditional sections, header line breaks, and section ordering."""
        for key, value in overrides.items():
            setattr(handler.github_webhook, key, value)

        result = handler._prepare_welcome_comment()
        for text in expected:
            assert text in result
        for text in forbidden:
            assert text not in result

        assert re.search(r"\n\s*\n\s*\n\s*\n", result) is None
        for match in re.finditer(r"#### [A-Za-z]", result):
            if match.start() > 0:
                assert result[match.start() - 1] == "\n"
        testing_pos = result.find("#### Testing & Validation")
        cherry_pick_pos = result.find("#### Cherry-pick Operations")
        assert 0 <= testing_pos < cherry_pick_pos
        if handler.github_webhook.build_and_push_container:
            container_pos = result.find("#### Container Operations")
            assert testing_pos < container_pos < cherry_pick_pos
            assert "/retest tox" in result[testing_pos:container_pos]

    @pytest.mark.parametrize(
        ("tox", "container", "pypi", "pre_commit", "conv_title", "expected"),
        [
            pytest.param(
                False, False, False, False, False, " * No retest actions are configured for this repository", id="none"
            ),
            pytest.param(
                True,
                False,
                False,
                False,
                False,
                " * `/retest tox` - Run Python test suite with tox\n * `/retest all` - Run all available tests\n",
                id="tox",
            ),
            pytest.param(
                False,
                True,
                False,
                False,
                False,
                " * `/retest build-container` - Rebuild and test container image\n"
                " * `/retest all` - Run all available tests\n",
                id="container",
            ),
            pytest.param(
                False,
                False,
                True,
                False,
                False,
                " * `/retest python-module-install` - Test Python package installation\n"
                " * `/retest all` - Run all available tests\n",
                id="pypi",
            ),
            pytest.param(
                False,
                False,
                False,
                True,
                False,
                " * `/retest pre-commit` - Run pre-commit hooks and checks\n"
                " * `/retest all` - Run all available tests\n",
                id="pre-commit",
            ),
            pytest.param(
                False,
                False,
                False,
                False,
                True,
                " * `/retest conventional-title` - Validate commit message format\n"
                " * `/retest all` - Run all available tests\n",
                id="conv-title",
            ),
            pytest.param(
                True,
                True,
                True,
                True,
                True,
                " * `/retest tox` - Run Python test suite with tox\n "
                "* `/retest build-container` - Rebuild and test container image\n "
                "* `/retest python-module-install` - Test Python package installation\n "
                "* `/retest pre-commit` - Run pre-commit hooks and checks\n "
                "* `/retest conventional-title` - Validate commit message format\n "
                "* `/retest all` - Run all available tests\n",
                id="all",
            ),
        ],
    )
    def test_prepare_retest_welcome_comment(
        self,
        handler: PullRequestHandler,
        tox: bool,
        container: bool,
        pypi: bool,
        pre_commit: bool,
        conv_title: bool,
        expected: str,
    ) -> None:
        """Test _prepare_retest_welcome_comment across all configured check combinations."""
        wh = handler.github_webhook
        wh.tox, wh.build_and_push_container, wh.pypi, wh.pre_commit, wh.conventional_title = (
            tox,
            container,
            pypi,
            pre_commit,
            conv_title,
        )
        assert handler._prepare_retest_welcome_comment == expected

    @pytest.mark.parametrize(
        ("ai_features", "oracle_cfg", "expected"),
        [
            pytest.param(None, None, [], id="none"),
            pytest.param(
                {
                    "ai-provider": "claude",
                    "ai-model": "claude-opus-4-6",
                    "conventional-title": {"enabled": False},
                    "resolve-cherry-pick-conflicts-with-ai": {"enabled": False},
                },
                None,
                [],
                id="all-disabled",
            ),
            pytest.param(
                {
                    "ai-provider": "claude",
                    "ai-model": "claude-opus-4-6",
                    "conventional-title": {"enabled": True, "mode": "fix"},
                },
                None,
                ["AI Features", "Conventional Title", "Mode: `fix`", "(claude/claude-opus-4-6)"],
                id="conventional-title",
            ),
            pytest.param(
                {
                    "ai-provider": "gemini",
                    "ai-model": "gemini-2.5-pro",
                    "resolve-cherry-pick-conflicts-with-ai": {"enabled": True},
                },
                None,
                ["Cherry-Pick Conflict Resolution", "Enabled", "(gemini/gemini-2.5-pro)"],
                id="cherry-pick-ai",
            ),
            pytest.param(
                None,
                {"ai-provider": "claude", "ai-model": "sonnet", "triggers": ["approved", "pr-opened"]},
                ["Test Oracle", "`approved`", "`pr-opened`", "(claude/sonnet)", "/test-oracle"],
                id="test-oracle",
            ),
            pytest.param(
                {
                    "ai-provider": "claude",
                    "ai-model": "claude-opus-4-6",
                    "conventional-title": {"enabled": True, "mode": "suggest"},
                    "resolve-cherry-pick-conflicts-with-ai": {"enabled": True},
                },
                {"ai-provider": "gemini", "ai-model": "gemini-2.5-pro", "triggers": ["approved"]},
                ["Conventional Title", "Cherry-Pick Conflict Resolution", "Test Oracle", "/test-oracle"],
                id="all-features",
            ),
        ],
    )
    def test_prepare_ai_features_welcome_section(
        self,
        handler: PullRequestHandler,
        ai_features: dict[str, Any] | None,
        oracle_cfg: dict[str, Any] | None,
        expected: list[str],
    ) -> None:
        """Test AI features welcome section formatting across enabled/disabled configurations."""
        handler.github_webhook.ai_features = ai_features
        handler.github_webhook.config.get_value = Mock(
            side_effect=lambda key, **_kw: oracle_cfg if key == "test-oracle" else None
        )
        result = handler._prepare_ai_features_welcome_section
        if not expected:
            assert result == ""
        else:
            for text in expected:
                assert text in result

    @pytest.mark.parametrize(
        ("disabled", "min_lgtm", "verified_job", "expected", "forbidden"),
        [
            pytest.param(
                set(),
                2,
                True,
                [
                    "1. **Approval**",
                    "2. **LGTM Count**: Minimum 2",
                    "3. **Status Checks**",
                    "4. **No Blockers**: No wip, hold, has-conflicts labels and PR must be mergeable (no conflicts)",
                    "5. **Verified**",
                ],
                [],
                id="all-enabled",
            ),
            pytest.param(
                set(),
                0,
                True,
                ["1. **Approval**", "2. **Status Checks**", "3. **No Blockers**", "4. **Verified**"],
                ["LGTM Count"],
                id="lgtm-zero",
            ),
            pytest.param(
                set(),
                1,
                False,
                ["1. **Approval**", "2. **LGTM Count**", "3. **Status Checks**", "4. **No Blockers**"],
                ["Verified"],
                id="verified-disabled",
            ),
            pytest.param({WIP_STR}, 1, False, ["hold", "has-conflicts"], ["wip"], id="wip-disabled"),
            pytest.param({HOLD_LABEL_STR}, 1, False, ["wip", "has-conflicts"], ["hold"], id="hold-disabled"),
            pytest.param(
                {WIP_STR, HOLD_LABEL_STR},
                0,
                False,
                [
                    "1. **Approval**",
                    "2. **Status Checks**",
                    "3. **No Blockers**",
                    "No has-conflicts labels and PR must be mergeable (no conflicts)",
                ],
                ["wip", "hold", "LGTM Count", "Verified"],
                id="minimal",
            ),
        ],
    )
    def test_prepare_merge_requirements(
        self,
        handler: PullRequestHandler,
        disabled: set[str],
        min_lgtm: int,
        verified_job: bool,
        expected: list[str],
        forbidden: list[str],
    ) -> None:
        """Test merge requirements numbering and blocker labels across config flags."""
        handler.labels_handler.is_label_enabled = Mock(side_effect=lambda lbl: lbl not in disabled)
        handler.github_webhook.minimum_lgtm = min_lgtm
        handler.github_webhook.verified_job = verified_job

        result = handler._prepare_merge_requirements
        for text in expected:
            assert text in result
        for text in forbidden:
            assert text not in result

    @pytest.mark.parametrize(
        ("extra_info", "expected"),
        [
            pytest.param(
                "Custom info text", ["### \U0001f4cc Additional Information\n\n", "Custom info text"], id="set"
            ),
            pytest.param(
                "**Bold** and *italic*\n- Item 1\n- Item 2",
                ["### \U0001f4cc Additional Information\n\n", "**Bold** and *italic*", "- Item 1"],
                id="multiline",
            ),
            pytest.param("", [], id="empty"),
            pytest.param(None, [], id="none"),
        ],
    )
    def test_prepare_extra_info_and_owners_welcome_sections(
        self, handler: PullRequestHandler, extra_info: str | None, expected: list[str]
    ) -> None:
        """Test _prepare_extra_info_welcome_section and _prepare_owners_welcome_comment."""
        handler.github_webhook.welcome_extra_info = extra_info
        result = handler._prepare_extra_info_welcome_section
        if not expected:
            assert result == ""
        else:
            for text in expected:
                assert text in result
        owners_section = handler._prepare_owners_welcome_comment()
        assert "Approvers" in owners_section and "approver1" in owners_section and "approver2" in owners_section

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("bodies", "edited_idx"),
        [
            pytest.param(["Some text welcome-message-url more text"], 0, id="single-match"),
            pytest.param(["Other", "welcome-message-url\n## Welcome!", "Another"], 1, id="match-among-many"),
            pytest.param([], None, id="empty-creates-new"),
            pytest.param(["Unrelated 1", "Unrelated 2"], None, id="no-match-creates-new"),
        ],
    )
    async def test_regenerate_welcome_message(
        self, handler: PullRequestHandler, mock_pr: Mock, bodies: list[str], edited_idx: int | None
    ) -> None:
        """Test regenerating welcome comment edits matching comment in place or posts a new one."""
        comments = [Mock(body=body, edit=Mock()) for body in bodies]
        mock_pr.get_issue_comments = Mock(return_value=comments)

        with patch.object(handler, "_prepare_welcome_comment", return_value="New welcome message"):
            await handler.regenerate_welcome_message(mock_pr)

        if edited_idx is not None:
            for idx, comment in enumerate(comments):
                if idx == edited_idx:
                    comment.edit.assert_called_once_with(body="New welcome message")
                else:
                    comment.edit.assert_not_called()
            mock_pr.create_issue_comment.assert_not_called()
            handler.logger.info.assert_called_with("[TEST] Updated existing welcome message")
        else:
            for comment in comments:
                comment.edit.assert_not_called()
            mock_pr.create_issue_comment.assert_called_once_with(body="New welcome message")
            handler.logger.info.assert_called_with("[TEST] Creating new welcome message")

    # ------------------------------------------------------------------
    # Post-merge recheck of open pull requests
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("label_results", "expect_recheck"), [([False, False], False), ([True, False], True)])
    async def test_label_all_opened_pull_requests_merge_state_after_merged(
        self, handler: PullRequestHandler, label_results: list[bool], expect_recheck: bool
    ) -> None:
        """Test post-merge pass labels all open PRs and rechecks merge readiness only for newly behind PRs."""
        pr1, pr2 = Mock(number=1), Mock(number=2)

        with (
            patch.object(handler.repository, "get_pulls", return_value=[pr1, pr2]),
            patch.object(
                handler, "label_pull_request_by_merge_state", new=AsyncMock(side_effect=label_results)
            ) as mock_lbl,
            patch.object(handler, "check_if_can_be_merged", new=AsyncMock()) as mock_check,
            patch("asyncio.sleep", new=AsyncMock()),
        ):
            await handler.label_all_opened_pull_requests_merge_state_after_merged()

        assert mock_lbl.await_count == 2
        mock_lbl.assert_any_await(pull_request=pr1, add_only=True)
        mock_lbl.assert_any_await(pull_request=pr2, add_only=True)
        if expect_recheck:
            mock_check.assert_awaited_once_with(pull_request=pr1)
        else:
            mock_check.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_post_merge_recheck_runs_against_open_pull_request_head(self, handler: PullRequestHandler) -> None:
        """Post-merge recheck reads/writes the open PR's head commit and restores merged last_commit."""
        created_check_runs: list[dict[str, Any]] = []
        statuses_read: list[str] = []

        def _status_reader(sha: str) -> Callable[[], list[Mock]]:
            def _get() -> list[Mock]:
                statuses_read.append(sha)
                return []

            return _get

        open_pr = Mock(number=7, base=Mock(ref="main"), head=Mock(sha="open-pr-sha"))
        merged_commit = Mock(
            sha="merged-sha",
            get_check_runs=Mock(return_value=[]),
            get_statuses=Mock(side_effect=_status_reader("merged-sha")),
        )
        open_head = Mock(
            sha="open-pr-sha",
            get_check_runs=Mock(return_value=[]),
            get_statuses=Mock(side_effect=_status_reader("open-pr-sha")),
        )
        open_pr.get_commits.return_value = [open_head]
        handler.repository.get_commit = Mock(return_value=open_head)
        handler.github_webhook.last_commit = merged_commit
        handler.github_webhook.repository_by_github_app = Mock(
            create_check_run=lambda **kw: created_check_runs.append(kw) or Mock()
        )
        handler.check_run_handler = CheckRunHandler(
            github_webhook=handler.github_webhook, owners_file_handler=handler.owners_file_handler
        )

        with (
            patch.object(handler.repository, "get_pulls", return_value=[open_pr]),
            patch.object(handler, "label_pull_request_by_merge_state", new=AsyncMock(return_value=True)),
            patch("asyncio.sleep", new=AsyncMock()),
            patch.object(handler.github_webhook, "required_conversation_resolution", False),
            patch.object(handler, "skip_if_pull_request_already_merged", new=AsyncMock(return_value=False)),
            patch.object(handler, "_check_if_pr_approved", new=AsyncMock(return_value="")),
            patch.object(handler, "_check_labels_for_can_be_merged", return_value=""),
            patch.object(handler.labels_handler, "wip_or_hold_labels_exists", return_value=""),
            patch.object(handler.labels_handler, "pull_request_labels_names", new=AsyncMock(return_value=[])),
            patch.object(handler.labels_handler, "_add_label", new=AsyncMock()),
            patch.object(handler.check_run_handler, "required_check_in_progress", new=AsyncMock(return_value=("", []))),
            patch.object(
                handler.check_run_handler, "required_check_failed_or_no_status", new=AsyncMock(return_value="")
            ),
            patch.object(
                handler.check_run_handler, "branch_protection_requires_up_to_date", new=AsyncMock(return_value=True)
            ),
            patch.object(
                handler, "_compare_branches", new=AsyncMock(return_value={"behind_by": 2, "status": "behind"})
            ),
        ):
            await handler.label_all_opened_pull_requests_merge_state_after_merged()

        assert set(statuses_read) == {"open-pr-sha"}
        assert {run["head_sha"] for run in created_check_runs} == {"open-pr-sha"}
        handler.repository.get_commit.assert_called_once_with("open-pr-sha")
        open_pr.get_commits.assert_not_called()
        assert handler.github_webhook.last_commit is merged_commit

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure_stage", ["recheck", "label"])
    async def test_post_merge_failure_does_not_abort_remaining_pull_requests(
        self, handler: PullRequestHandler, failure_stage: str
    ) -> None:
        """A per-PR error during labeling or rechecking is logged, later PRs continue, and last_commit is restored."""
        failing_pr = Mock(number=7, head=Mock(sha="failing-sha"))
        later_pr = Mock(number=8, head=Mock(sha="later-sha"))
        merged_commit = Mock(sha="merged-sha")
        handler.github_webhook.last_commit = merged_commit

        async def _label(pull_request: Mock, add_only: bool = False) -> bool:
            if failure_stage == "label" and pull_request is failing_pr:
                raise GithubException(404, "Not Found", None)
            return True

        commit_side_effect: list[Any] = (
            [GithubException(404, "Not Found", None), Mock()] if failure_stage == "recheck" else [Mock()]
        )
        with (
            patch.object(handler.repository, "get_pulls", return_value=[failing_pr, later_pr]),
            patch.object(handler, "label_pull_request_by_merge_state", new=AsyncMock(side_effect=_label)),
            patch.object(handler.repository, "get_commit", side_effect=commit_side_effect),
            patch.object(handler, "check_if_can_be_merged", new=AsyncMock()) as mock_check,
            patch.object(handler.logger, "exception") as mock_exc,
            patch("asyncio.sleep", new=AsyncMock()),
        ):
            await handler.label_all_opened_pull_requests_merge_state_after_merged()

        mock_exc.assert_called_once()
        mock_check.assert_awaited_once_with(pull_request=later_pr)
        assert handler.github_webhook.last_commit is merged_commit

    @pytest.mark.asyncio
    async def test_failed_post_merge_recheck_is_recovered_by_the_needs_rebase_label_event(
        self, handler: PullRequestHandler, mock_pr: Mock
    ) -> None:
        """A PR whose post-merge recheck failed is recovered by the subsequent needs-rebase labeled event."""
        mock_pr.head.sha = "pr-head-sha"
        handler.repository.get_commit = Mock(side_effect=GithubException(404, "Not Found", None))

        with (
            patch.object(handler.repository, "get_pulls", return_value=[mock_pr]),
            patch.object(handler, "label_pull_request_by_merge_state", new=AsyncMock(return_value=True)),
            patch.object(handler, "check_if_can_be_merged", new=AsyncMock()) as mock_check,
            patch.object(handler.logger, "exception"),
            patch("asyncio.sleep", new=AsyncMock()),
        ):
            await handler.label_all_opened_pull_requests_merge_state_after_merged()
            mock_check.assert_not_awaited()

            handler.hook_data["action"] = "labeled"
            handler.hook_data["label"] = {"name": NEEDS_REBASE_LABEL_STR}
            handler.repository.get_commit = Mock(return_value=Mock(sha="pr-head-sha"))
            await handler.process_pull_request_webhook_data(mock_pr)
            mock_check.assert_awaited_once_with(pull_request=mock_pr)

    # ------------------------------------------------------------------
    # Conflict handling, mergeability polling & opened/sync orchestration
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("existing_labels", "add_result", "forbid_comments", "trusted", "bot_login"),
        [
            pytest.param([], True, False, ["github-webhook[bot]"], "github-webhook[bot]", id="new-conflict"),
            pytest.param(
                [HAS_CONFLICTS_LABEL_STR],
                True,
                True,
                ["github-webhook[bot]"],
                "github-webhook[bot]",
                id="existing-label",
            ),
            pytest.param([], False, False, ["github-webhook[bot]"], "github-webhook[bot]", id="label-disabled"),
            pytest.param([HAS_CONFLICTS_LABEL_STR], True, False, [], "", id="no-trusted-identities"),
        ],
    )
    async def test_process_opened_or_synchronize_conflict_skips_ci_and_notifies(
        self,
        handler: PullRequestHandler,
        mock_pr: Mock,
        existing_labels: list[str],
        add_result: bool,
        forbid_comments: bool,
        trusted: list[str],
        bot_login: str,
    ) -> None:
        """Conflicted PRs post the authoritative conflict comment, remove review labels, and skip CI."""
        handler.github_webhook.security_trusted_committers = trusted
        handler.github_webhook.app_bot_login = bot_login
        if forbid_comments:
            mock_pr.get_issue_comments.side_effect = AssertionError("comments must not be listed")

        with (
            patch.object(handler, "_pull_request_has_conflicts", new=AsyncMock(return_value=True)),
            patch.object(
                handler.labels_handler, "pull_request_labels_names", new=AsyncMock(return_value=existing_labels)
            ),
            patch.object(handler.labels_handler, "_add_label", new=AsyncMock(return_value=add_result)) as mock_add,
            patch.object(handler, "remove_labels_when_pull_request_sync", new=AsyncMock()) as mock_remove_reviews,
        ):
            skipped = await handler.process_opened_or_synchronize_pull_request(pull_request=mock_pr)

        assert skipped is True
        if HAS_CONFLICTS_LABEL_STR in existing_labels:
            mock_add.assert_not_awaited()
        else:
            mock_add.assert_awaited_once_with(pull_request=mock_pr, label=HAS_CONFLICTS_LABEL_STR)
        mock_pr.create_issue_comment.assert_called_once()
        assert CONFLICT_COMMENT_MARKER in mock_pr.create_issue_comment.call_args.kwargs["body"]
        mock_pr.get_issue_comments.assert_not_called()
        mock_remove_reviews.assert_awaited_once_with(pull_request=mock_pr)
        handler.check_run_handler.set_check_queued.assert_not_awaited()
        handler.runner_handler.run_tox.assert_not_awaited()
        handler.owners_file_handler.assign_reviewers.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_conflicting_non_clean_synchronize_removes_review_labels_once(
        self, handler: PullRequestHandler, mock_pr: Mock
    ) -> None:
        """Non-clean synchronize with conflicts invokes remove_labels_when_pull_request_sync only once."""
        handler.hook_data["action"] = "synchronize"
        with (
            patch.object(handler, "_is_clean_rebase", new=AsyncMock(return_value=False)),
            patch.object(handler, "_pull_request_has_conflicts", new=AsyncMock(return_value=True)),
            patch.object(
                handler.labels_handler,
                "pull_request_labels_names",
                new=AsyncMock(return_value=[HAS_CONFLICTS_LABEL_STR]),
            ),
            patch.object(handler, "remove_labels_when_pull_request_sync", new=AsyncMock()) as mock_remove,
        ):
            await handler.process_pull_request_webhook_data(mock_pr)
        mock_remove.assert_awaited_once_with(pull_request=mock_pr)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure_point", ["label", "comment"])
    async def test_conflict_notification_failure_does_not_skip_cleanup(
        self, handler: PullRequestHandler, mock_pr: Mock, failure_point: str
    ) -> None:
        """Failure adding conflict label or posting conflict comment still completes cleanup and logs error."""
        add_label = AsyncMock(side_effect=RuntimeError("label failed") if failure_point == "label" else None)
        mock_pr.create_issue_comment = Mock(
            side_effect=RuntimeError("comment failed") if failure_point == "comment" else None
        )
        handler.ctx = Mock()

        with (
            patch.object(handler, "_pull_request_has_conflicts", new=AsyncMock(return_value=True)),
            patch.object(handler.labels_handler, "pull_request_labels_names", new=AsyncMock(return_value=[])),
            patch.object(handler.labels_handler, "_add_label", new=add_label),
            patch.object(handler, "remove_labels_when_pull_request_sync", new=AsyncMock()) as mock_remove,
        ):
            skipped = await handler.process_opened_or_synchronize_pull_request(pull_request=mock_pr)

        assert skipped is True
        mock_remove.assert_awaited_once_with(pull_request=mock_pr)
        handler.ctx.complete_step.assert_called_once_with("pr_workflow_setup", skipped_due_to_conflicts=True)
        handler.logger.exception.assert_called_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["definitive-none", "definitive-runtime-error", "github-api-call-error"])
    async def test_unknown_mergeability_and_api_failure_skip_ci(
        self, handler: PullRequestHandler, mock_pr: Mock, mode: str
    ) -> None:
        """Unknown mergeability or API errors return None from _pull_request_has_conflicts and skip CI."""
        if mode == "github-api-call-error":
            ctx_mgr: Any = patch(
                "webhook_server.libs.handlers.pull_request_handler.github_api_call",
                new=AsyncMock(side_effect=Exception("GitHub unavailable")),
            )
        else:
            se: Any = None if mode == "definitive-none" else RuntimeError("GitHub unavailable")
            ctx_mgr = patch.object(handler, "_get_definitive_mergeable", new=AsyncMock(side_effect=se))

        with (
            ctx_mgr,
            patch.object(handler, "_queue_pull_request_setup_tasks", new=AsyncMock()) as mock_setup,
            patch.object(handler, "_run_pull_request_ci_tasks", new=AsyncMock()) as mock_ci,
        ):
            assert await handler._pull_request_has_conflicts(pull_request=mock_pr) is None
            skipped = await handler.process_opened_or_synchronize_pull_request(pull_request=mock_pr)

        assert skipped is True
        mock_setup.assert_not_awaited()
        mock_ci.assert_not_awaited()
        mock_pr.create_issue_comment.assert_not_called()
        if mode == "github-api-call-error":
            handler.logger.exception.assert_called_with("[TEST] Failed to determine mergeable state; skipping CI")

    @pytest.mark.asyncio
    async def test_process_opened_or_synchronize_runs_ci_and_forwards_mergeability(
        self, handler: PullRequestHandler, mock_pr: Mock
    ) -> None:
        """Non-conflicted PR forwards its mergeability snapshot to merge-state labeling and runs setup + CI."""
        with (
            patch.object(handler, "_get_definitive_mergeable", new=AsyncMock(return_value=True)) as mock_get,
            patch.object(handler, "_process_verified_for_update_or_new_pull_request", new=AsyncMock()) as mock_verified,
            patch.object(handler, "add_pull_request_owner_as_assingee", new=AsyncMock()) as mock_assignee,
            patch.object(handler, "label_pull_request_by_merge_state", new=AsyncMock()) as mock_label,
            patch.object(handler.owners_file_handler, "assign_reviewers", new=AsyncMock()),
        ):
            await handler.process_opened_or_synchronize_pull_request(pull_request=mock_pr)

        mock_get.assert_awaited_once_with(pull_request=mock_pr)
        mock_verified.assert_awaited_once_with(pull_request=mock_pr)
        mock_assignee.assert_awaited_once_with(pull_request=mock_pr)
        mock_label.assert_awaited_once_with(pull_request=mock_pr, mergeable=True)
        handler.check_run_handler.set_check_queued.assert_any_await(name=CAN_BE_MERGED_STR)
        handler.runner_handler.run_tox.assert_awaited_once_with(pull_request=mock_pr)
        mock_pr.create_issue_comment.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("failure_phase", "expected_log"),
        [("setup", "[TEST] Setup task failed: Setup failed"), ("ci", "[TEST] CI/CD task failed: CI failed")],
    )
    async def test_process_opened_setup_and_ci_task_failure(
        self, handler: PullRequestHandler, mock_pr: Mock, failure_phase: str, expected_log: str
    ) -> None:
        """Task failures in setup or CI phases are logged without crashing the handler."""
        handler.github_webhook.conventional_title = failure_phase == "setup"
        handler.owners_file_handler.assign_reviewers = AsyncMock(
            side_effect=Exception("Setup failed") if failure_phase == "setup" else None
        )
        run_tox = AsyncMock(side_effect=Exception("CI failed") if failure_phase == "ci" else None)

        with (
            patch.object(handler, "label_pull_request_by_merge_state", new=AsyncMock()),
            patch.object(handler, "_process_verified_for_update_or_new_pull_request", new=AsyncMock()),
            patch.object(handler, "add_pull_request_owner_as_assingee", new=AsyncMock()),
            patch.object(handler.runner_handler, "run_tox", new=run_tox),
        ):
            await handler.process_opened_or_synchronize_pull_request(mock_pr)

        handler.logger.error.assert_any_call(expected_log)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("side_effect", "expected", "calls", "sleep_sec", "use_loop"),
        [
            pytest.param([Mock(mergeable=None), Mock(mergeable=False)], True, 2, 5, False, id="polls-until-conflict"),
            pytest.param(
                [GithubException(status=503, data={"message": "Service unavailable"}), Mock(mergeable=True)],
                False,
                2,
                2,
                False,
                id="retries-transient-503",
            ),
            pytest.param([Mock(mergeable=None)] * 6, None, 6, 5, True, id="bounded-timeout-returns-none"),
        ],
    )
    async def test_pull_request_has_conflicts_polling(
        self,
        handler: PullRequestHandler,
        mock_pr: Mock,
        side_effect: list[Any],
        expected: bool | None,
        calls: int,
        sleep_sec: int,
        use_loop: bool,
    ) -> None:
        """Test mergeable polling resolves conflicts, retries transient 503s, and bounds total wait time."""
        mock_pr.mergeable = None
        handler.repository.get_pull.side_effect = side_effect
        loop = Mock(time=Mock(side_effect=[0, 0, 5, 10, 15, 20, 25, 30]))
        loop_ctx = patch("asyncio.get_running_loop", return_value=loop) if use_loop else nullcontext()

        with loop_ctx, patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            result = await handler._pull_request_has_conflicts(pull_request=mock_pr)

        assert result is expected
        assert handler.repository.get_pull.call_count == calls
        mock_sleep.assert_awaited_with(sleep_sec)
        if use_loop:
            handler.logger.debug.assert_called_with("[TEST] PR mergeable status still None after retries; skipping CI")

    @pytest.mark.asyncio
    async def test_get_definitive_mergeable_reraises_cancellation(
        self, handler: PullRequestHandler, mock_pr: Mock
    ) -> None:
        """Test _get_definitive_mergeable propagates asyncio.CancelledError."""
        mock_pr.mergeable = None
        handler.repository.get_pull.return_value = Mock(mergeable=None)
        with patch("asyncio.sleep", new=AsyncMock(side_effect=asyncio.CancelledError)):
            with pytest.raises(asyncio.CancelledError):
                await handler._get_definitive_mergeable(pull_request=mock_pr)
        handler.repository.get_pull.assert_called_once_with(mock_pr.number)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("committer", "auto_branches", "side_effect", "expect_called", "expect_err"),
        [
            pytest.param("test-user", [], None, True, False, id="enabled-auto-verified-user"),
            pytest.param("other-user", [], None, False, False, id="disabled"),
            pytest.param("test-user", ["main"], Exception("Automerge failed"), True, True, id="exception-logged"),
        ],
    )
    async def test_set_pull_request_automerge(
        self,
        handler: PullRequestHandler,
        mock_pr: Mock,
        committer: str,
        auto_branches: list[str],
        side_effect: Exception | None,
        expect_called: bool,
        expect_err: bool,
    ) -> None:
        """Test enabling automerge, skipping when ineligible, and logging API exceptions."""
        handler.github_webhook.parent_committer = committer
        handler.github_webhook.set_auto_merge_prs = auto_branches
        mock_pr.enable_automerge = Mock(side_effect=side_effect)

        await handler.set_pull_request_automerge(pull_request=mock_pr)

        if expect_called:
            mock_pr.enable_automerge.assert_called_once_with(merge_method="SQUASH")
        else:
            mock_pr.enable_automerge.assert_not_called()
        if expect_err:
            handler.logger.error.assert_called_with("[TEST] Exception while setting auto merge: Automerge failed")

    @pytest.mark.asyncio
    async def test_remove_labels_when_pull_request_sync(self, handler: PullRequestHandler, mock_pr: Mock) -> None:
        """Test sync removes approval and LGTM review labels."""
        lbl1, lbl2 = Mock(), Mock()
        lbl1.name = f"{APPROVED_BY_LABEL_PREFIX}approver1"
        lbl2.name = f"{LGTM_BY_LABEL_PREFIX}reviewer1"
        mock_pr.labels = [lbl1, lbl2]

        await handler.remove_labels_when_pull_request_sync(pull_request=mock_pr)
        assert handler.labels_handler._remove_label.await_count == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("owner_fails", [False, True], ids=["owner-added", "fallback-to-root-approver"])
    async def test_add_pull_request_owner_as_assignee(
        self, handler: PullRequestHandler, mock_pr: Mock, owner_fails: bool
    ) -> None:
        """Test assigning PR owner directly and falling back to first root approver on error."""
        mock_pr.user.login = "owner1"
        handler.owners_file_handler.root_approvers = ["approver1"]
        mock_pr.add_to_assignees = Mock(side_effect=[Exception("Failed"), None] if owner_fails else None)

        await handler.add_pull_request_owner_as_assingee(pull_request=mock_pr)

        if owner_fails:
            assert mock_pr.add_to_assignees.call_count == 2
            handler.logger.debug.assert_any_call("[TEST] Exception while adding PR owner as assignee: Failed")
            handler.logger.debug.assert_any_call("[TEST] Falling back to first approver as assignee")
        else:
            mock_pr.add_to_assignees.assert_called_once_with("owner1")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("enabled", "expected_log"),
        [
            pytest.param(False, "[TEST] Issue creation for new PRs is disabled for this repository", id="disabled"),
            pytest.param(
                True, "[TEST] Committer test-user is part of ['test-user'], will not create issue.", id="auto-verified"
            ),
        ],
    )
    async def test_create_issue_for_new_pr_skip_conditions(
        self, handler: PullRequestHandler, mock_pr: Mock, enabled: bool, expected_log: str
    ) -> None:
        """Test tracking issue creation is skipped when disabled or committer is auto-verified."""
        handler.github_webhook.create_issue_for_new_pr = enabled
        await handler.create_issue_for_new_pull_request(mock_pr)
        handler.logger.info.assert_called_with(expected_log)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("has_issue", [True, False], ids=["closes-matching-issue", "no-matching-issue"])
    async def test_close_issue_for_merged_or_closed_pr(
        self, handler: PullRequestHandler, mock_pr: Mock, has_issue: bool
    ) -> None:
        """Test closing tracking issue on PR close when present and no-op when absent."""
        issue = Mock(title="PR #123: Test PR", number=456, body="[Auto generated]\nNumber: [#123]", edit=Mock())
        with patch.object(handler.repository, "get_issues", return_value=[issue] if has_issue else []):
            await handler.close_issue_for_merged_or_closed_pr(pull_request=mock_pr, hook_action="closed")
        if has_issue:
            issue.edit.assert_called_once_with(state="closed")
        else:
            issue.edit.assert_not_called()

    # ------------------------------------------------------------------
    # label_pull_request_by_merge_state (2 parametrized matrices)
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("init_m", "polled_m", "existing", "compare", "add_only", "exp_add", "exp_rem", "exp_ret"),
        [
            pytest.param(
                True,
                True,
                [HAS_CONFLICTS_LABEL_STR, NEEDS_REBASE_LABEL_STR],
                _AHEAD,
                False,
                [],
                [HAS_CONFLICTS_LABEL_STR, NEEDS_REBASE_LABEL_STR],
                False,
                id="up-to-date",
            ),
            pytest.param(
                True,
                True,
                [],
                {"behind_by": 2, "status": "behind"},
                False,
                [NEEDS_REBASE_LABEL_STR],
                [],
                True,
                id="behind",
            ),
            pytest.param(
                True,
                True,
                [],
                {"behind_by": 3, "status": "diverged"},
                False,
                [NEEDS_REBASE_LABEL_STR],
                [],
                True,
                id="diverged",
            ),
            pytest.param(
                True,
                True,
                [],
                {"behind_by": 0, "status": "diverged"},
                False,
                [NEEDS_REBASE_LABEL_STR],
                [],
                True,
                id="diverged-zero",
            ),
            pytest.param(
                False,
                False,
                [],
                {"status": "behind"},
                False,
                [HAS_CONFLICTS_LABEL_STR],
                [],
                False,
                id="conflicts-early-return",
            ),
            pytest.param(None, None, [], _AHEAD, False, [], [], False, id="unknown-empty"),
            pytest.param(
                None, None, [HAS_CONFLICTS_LABEL_STR], _AHEAD, False, [], [], False, id="unknown-preserves-conflicts"
            ),
            pytest.param(None, False, [], _AHEAD, False, [HAS_CONFLICTS_LABEL_STR], [], False, id="polling-conflicts"),
            pytest.param(
                None,
                True,
                [HAS_CONFLICTS_LABEL_STR],
                {"behind_by": 0, "status": "identical"},
                False,
                [],
                [HAS_CONFLICTS_LABEL_STR],
                False,
                id="polling-mergeable",
            ),
            pytest.param(
                True,
                True,
                [],
                GithubException(500, {"message": "API error"}, None),
                False,
                [],
                [],
                False,
                id="compare-api-500",
            ),
            pytest.param(True, True, [HAS_CONFLICTS_LABEL_STR], _AHEAD, True, [], [], False, id="add-only-conflicts"),
            pytest.param(True, True, [NEEDS_REBASE_LABEL_STR], _AHEAD, True, [], [], False, id="add-only-needs-rebase"),
        ],
    )
    async def test_label_pull_request_by_merge_state_matrix(
        self,
        handler: PullRequestHandler,
        mock_pr: Mock,
        init_m: bool | None,
        polled_m: bool | None,
        existing: list[str],
        compare: dict[str, Any] | Exception,
        add_only: bool,
        exp_add: list[str],
        exp_rem: list[str],
        exp_ret: bool,
    ) -> None:
        """Test conflict/rebase labeling across mergeable states, Compare API outcomes, and add_only."""
        mock_pr.mergeable = init_m
        handler.repository._requester.requestJsonAndCheck = (
            Mock(side_effect=compare) if isinstance(compare, Exception) else Mock(return_value=({}, compare))
        )

        with (
            patch("asyncio.sleep", new=AsyncMock()),
            patch.object(handler.labels_handler, "pull_request_labels_names", new=AsyncMock(return_value=existing)),
            patch.object(handler, "_get_definitive_mergeable", new=AsyncMock(return_value=polled_m)),
        ):
            result = await handler.label_pull_request_by_merge_state(pull_request=mock_pr, add_only=add_only)

        assert result is exp_ret
        assert [c.kwargs["label"] for c in handler.labels_handler._add_label.await_args_list] == exp_add
        assert [c.kwargs["label"] for c in handler.labels_handler._remove_label.await_args_list] == exp_rem

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("strict", "label_enabled", "existing", "add_only", "exp_rem"),
        [
            pytest.param(True, False, [], False, [], id="needs-rebase-disabled"),
            pytest.param(False, True, [], False, [], id="not-strict-skips-compare"),
            pytest.param(
                False, True, [NEEDS_REBASE_LABEL_STR], False, [NEEDS_REBASE_LABEL_STR], id="not-strict-removes-stale"
            ),
            pytest.param(False, True, [NEEDS_REBASE_LABEL_STR], True, [], id="not-strict-add-only-keeps"),
            pytest.param(None, True, [], False, [], id="unknown-strict-absent"),
            pytest.param(None, True, [NEEDS_REBASE_LABEL_STR], False, [], id="unknown-strict-present"),
        ],
    )
    async def test_label_pull_request_by_merge_state_strict_and_enabled_guards(
        self,
        handler: PullRequestHandler,
        mock_pr: Mock,
        strict: bool | None,
        label_enabled: bool,
        existing: list[str],
        add_only: bool,
        exp_rem: list[str],
    ) -> None:
        """Test branch-protection strictness and label-enabled guards skip Compare API when unneeded."""
        mock_pr.mergeable = True
        handler.labels_handler.is_label_enabled = Mock(return_value=label_enabled)
        handler.check_run_handler.branch_protection_requires_up_to_date = AsyncMock(return_value=strict)
        request_mock = Mock(return_value=({}, {"behind_by": 5, "status": "behind"}))
        handler.repository._requester.requestJsonAndCheck = request_mock

        with patch.object(handler.labels_handler, "pull_request_labels_names", new=AsyncMock(return_value=existing)):
            result = await handler.label_pull_request_by_merge_state(pull_request=mock_pr, add_only=add_only)

        assert result is False
        if strict is not True:
            request_mock.assert_not_called()
        handler.labels_handler._add_label.assert_not_awaited()
        assert [c.kwargs["label"] for c in handler.labels_handler._remove_label.await_args_list] == exp_rem

    # ------------------------------------------------------------------
    # Verified label processing
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("committer", "pr_labels", "auto_verify_cp", "expect_verified"),
        [
            pytest.param("test-user", [], True, True, id="auto-verified"),
            pytest.param("other-user", [], True, False, id="not-auto-verified"),
            pytest.param("test-user", [f"{CHERRY_PICKED_LABEL}-from-main"], True, True, id="cherry-pick-enabled"),
            pytest.param("test-user", [f"{CHERRY_PICKED_LABEL}-from-main"], False, False, id="cherry-pick-disabled"),
            pytest.param(
                "test-user",
                [f"{CHERRY_PICKED_LABEL}-from-main", AI_RESOLVED_CONFLICTS_LABEL],
                True,
                False,
                id="ai-resolved-overrides",
            ),
        ],
    )
    async def test_process_verified_for_update_or_new_pull_request(
        self,
        handler: PullRequestHandler,
        committer: str,
        pr_labels: list[str],
        auto_verify_cp: bool,
        expect_verified: bool,
    ) -> None:
        """Test verified label/check handling for regular, cherry-picked, and AI-resolved PRs."""
        handler.github_webhook.parent_committer = committer
        handler.github_webhook.auto_verify_cherry_picked_prs = auto_verify_cp
        pr = Mock(spec=PullRequest)
        pr.labels = [Mock() for _ in pr_labels]
        for lbl, name in zip(pr.labels, pr_labels, strict=True):
            lbl.name = name

        await handler._process_verified_for_update_or_new_pull_request(pull_request=pr)

        if expect_verified:
            handler.labels_handler._add_label.assert_awaited_once_with(pull_request=pr, label=VERIFIED_LABEL_STR)
            handler.check_run_handler.set_check_success.assert_awaited_once_with(name=VERIFIED_LABEL_STR)
        else:
            handler.labels_handler._add_label.assert_not_awaited()
            handler.check_run_handler.set_check_success.assert_not_awaited()
            handler.labels_handler._remove_label.assert_awaited_once_with(pull_request=pr, label=VERIFIED_LABEL_STR)
            handler.check_run_handler.set_check_queued.assert_awaited_once_with(name=VERIFIED_LABEL_STR)

    # ------------------------------------------------------------------
    # check_if_can_be_merged, _compare_branches & unresolved threads
    # ------------------------------------------------------------------

    @staticmethod
    @contextmanager
    def _can_be_merged_ctx(
        handler: PullRequestHandler,
        mock_pr: Mock,
        *,
        req_conv: bool = False,
        unresolved: list[dict[str, Any]] | None = None,
        strict: bool | None = False,
        compare_data: dict[str, Any] | None | _Unset = _UNSET,
    ) -> Generator[dict[str, AsyncMock]]:
        """Shared patch context for check_if_can_be_merged tests."""
        if unresolved is None:
            unresolved = []
        if isinstance(compare_data, _Unset):
            compare_data = {}

        with (
            patch.object(mock_pr, "is_merged", new=Mock(return_value=False)),
            patch.object(mock_pr, "mergeable", new=True),
            patch.object(handler, "_check_if_pr_approved", new=AsyncMock(return_value="")),
            patch.object(handler, "_check_labels_for_can_be_merged", return_value=""),
            patch.object(handler.labels_handler, "_add_label", new=AsyncMock()) as mock_add,
            patch.object(handler.labels_handler, "_remove_label", new=AsyncMock()) as mock_rem,
            patch.object(handler.owners_file_handler, "owners_data_for_changed_files", _owners_data()),
            patch.object(handler.github_webhook, "minimum_lgtm", new=0),
            patch.object(handler.github_webhook, "required_conversation_resolution", new=req_conv),
            patch.object(handler.check_run_handler, "set_check_in_progress", new=AsyncMock()),
            patch.object(handler.check_run_handler, "required_check_in_progress", new=AsyncMock(return_value=("", []))),
            patch.object(
                handler.check_run_handler, "required_check_failed_or_no_status", new=AsyncMock(return_value="")
            ),
            patch.object(handler.labels_handler, "wip_or_hold_labels_exists", return_value=""),
            patch.object(handler.labels_handler, "pull_request_labels_names", new=AsyncMock(return_value=[])),
            patch.object(
                handler.github_webhook,
                "last_commit",
                Mock(get_check_runs=Mock(return_value=[]), get_statuses=Mock(return_value=[])),
            ),
            patch.object(
                handler.github_webhook, "get_unresolved_review_threads", new=AsyncMock(return_value=unresolved)
            ) as mock_threads,
            patch.object(handler.check_run_handler, "set_check_failure", new=AsyncMock()) as mock_fail,
            patch.object(
                handler.check_run_handler, "branch_protection_requires_up_to_date", new=AsyncMock(return_value=strict)
            ) as mock_strict,
            patch.object(handler, "_compare_branches", new=AsyncMock(return_value=compare_data)) as mock_cmp,
        ):
            yield {
                "add_label": mock_add,
                "remove_label": mock_rem,
                "get_threads": mock_threads,
                "set_check_failure": mock_fail,
                "requires_up_to_date": mock_strict,
                "compare_branches": mock_cmp,
            }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("scenario", ["already-merged", "not-approved", "unexpected-exception", "success-fallback"])
    async def test_check_if_can_be_merged_negative_and_error_paths(
        self, handler: PullRequestHandler, mock_pr: Mock, scenario: str
    ) -> None:
        """Test early exits, unapproved state, unexpected exceptions, and set_check_success fallback."""
        if scenario == "already-merged":
            mock_pr.is_merged = Mock(return_value=True)
            with patch.object(handler, "_check_if_pr_approved") as mock_approved:
                assert await handler.check_if_can_be_merged(pull_request=mock_pr) is False
                mock_approved.assert_not_called()
        elif scenario == "not-approved":
            with patch.object(handler, "_check_if_pr_approved", new=AsyncMock(return_value="not_approved")):
                assert await handler.check_if_can_be_merged(pull_request=mock_pr) is False
            handler.labels_handler._remove_label.assert_awaited_once_with(pull_request=mock_pr, label=CAN_BE_MERGED_STR)
        elif scenario == "unexpected-exception":
            with (
                patch.object(handler, "skip_if_pull_request_already_merged", new=AsyncMock(return_value=False)),
                patch.object(
                    handler.check_run_handler, "set_check_in_progress", new=AsyncMock(side_effect=RuntimeError("boom"))
                ),
            ):
                assert await handler.check_if_can_be_merged(pull_request=mock_pr) is False
            handler.labels_handler._remove_label.assert_awaited_once_with(pull_request=mock_pr, label=CAN_BE_MERGED_STR)
            handler.check_run_handler.set_check_failure.assert_awaited_once()
        else:
            with (
                self._can_be_merged_ctx(handler, mock_pr) as mocks,
                patch.object(
                    handler.check_run_handler, "set_check_success", new=AsyncMock(return_value=False)
                ) as mock_ok,
            ):
                assert await handler.check_if_can_be_merged(pull_request=mock_pr) is False
                mock_ok.assert_awaited_once_with(name=CAN_BE_MERGED_STR)
                mocks["add_label"].assert_not_awaited()
                mocks["remove_label"].assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("skip_automerge", [False, True], ids=["normal", "skip-automerge"])
    async def test_check_if_can_be_merged_success_and_skip_automerge(
        self, handler: PullRequestHandler, mock_pr: Mock, skip_automerge: bool
    ) -> None:
        """Test check_if_can_be_merged adds label and tags external_id when skip_automerge=True."""
        with (
            self._can_be_merged_ctx(handler, mock_pr) as mocks,
            patch.object(handler.check_run_handler, "set_check_success", new=AsyncMock(return_value=True)) as mock_ok,
        ):
            assert await handler.check_if_can_be_merged(pull_request=mock_pr, skip_automerge=skip_automerge) is True

        mocks["add_label"].assert_awaited_once_with(pull_request=mock_pr, label=CAN_BE_MERGED_STR)
        if skip_automerge:
            mock_ok.assert_awaited_once_with(name=CAN_BE_MERGED_STR, external_id=MANUAL_MERGE_CHECK_RUN_EXTERNAL_ID)
        else:
            mock_ok.assert_awaited_once_with(name=CAN_BE_MERGED_STR)

    @pytest.mark.asyncio
    async def test_check_if_can_be_merged_fetches_labels_after_mergeable_poll(
        self, handler: PullRequestHandler, mock_pr: Mock
    ) -> None:
        """Labels added while GitHub computes mergeability are observed because mergeable polling runs first."""
        order: list[str] = []

        async def _poll(*, pull_request: PullRequest) -> bool:
            order.append("mergeable")
            return True

        async def _labels(*, pull_request: PullRequest) -> list[str]:
            order.append("labels")
            return [HOLD_LABEL_STR]

        with (
            self._can_be_merged_ctx(handler, mock_pr) as mocks,
            patch.object(handler, "_get_definitive_mergeable", new=AsyncMock(side_effect=_poll)),
            patch.object(handler.labels_handler, "pull_request_labels_names", new=AsyncMock(side_effect=_labels)),
            patch.object(handler.labels_handler, "wip_or_hold_labels_exists", return_value="Hold label exists\n"),
        ):
            assert await handler.check_if_can_be_merged(pull_request=mock_pr) is False
            assert order == ["mergeable", "labels"]
            mocks["set_check_failure"].assert_awaited_once()

    @pytest.mark.asyncio
    async def test_check_if_can_be_merged_label_error_after_success_does_not_publish_failure(
        self, handler: PullRequestHandler, mock_pr: Mock
    ) -> None:
        """A transient _add_label error after set_check_success does not publish a contradicting failure check."""
        with (
            self._can_be_merged_ctx(handler, mock_pr) as mocks,
            patch.object(handler.check_run_handler, "set_check_success", new=AsyncMock(return_value=True)) as mock_ok,
            patch.object(handler.labels_handler, "_add_label", new=AsyncMock(side_effect=RuntimeError("label failed"))),
        ):
            assert await handler.check_if_can_be_merged(pull_request=mock_pr) is True
            mock_ok.assert_awaited_once_with(name=CAN_BE_MERGED_STR)
            mocks["set_check_failure"].assert_not_awaited()
            handler.logger.exception.assert_called_once()

    @pytest.mark.asyncio
    async def test_check_if_can_be_merged_refreshes_pending_mergeable_state(
        self, handler: PullRequestHandler, mock_pr: Mock
    ) -> None:
        """check_if_can_be_merged polls repository.get_pull when GitHub initially reports mergeable=None."""
        mock_pr.number = 42
        handler.github_webhook.repository.get_pull.return_value = Mock(mergeable=True)
        with (
            self._can_be_merged_ctx(handler, mock_pr),
            patch.object(mock_pr, "mergeable", new=None),
            patch.object(handler.check_run_handler, "set_check_success", new=AsyncMock(return_value=True)),
        ):
            assert await handler.check_if_can_be_merged(pull_request=mock_pr) is True
            handler.github_webhook.repository.get_pull.assert_called_once_with(42)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("enabled", "count"),
        [
            pytest.param(False, 0, id="disabled"),
            pytest.param(True, 0, id="no-threads"),
            pytest.param(True, 2, id="two-threads"),
            pytest.param(True, 7, id="seven-threads-no-truncation"),
        ],
    )
    async def test_check_if_can_be_merged_conversation_resolution(
        self, handler: PullRequestHandler, mock_pr: Mock, enabled: bool, count: int
    ) -> None:
        """Test conversation resolution gating and full listing of unresolved threads in failure output."""
        threads = [
            {
                "path": f"src/file{i}.py",
                "line": (i + 1) * 10,
                "url": f"https://github.com/o/r/pull/123#discussion_r{i}",
                "isOutdated": False,
            }
            for i in range(count)
        ]
        with self._can_be_merged_ctx(handler, mock_pr, req_conv=enabled, unresolved=threads) as mocks:
            await handler.check_if_can_be_merged(pull_request=mock_pr)
            if not enabled:
                mocks["get_threads"].assert_not_awaited()
                mocks["add_label"].assert_awaited_once_with(pull_request=mock_pr, label=CAN_BE_MERGED_STR)
            elif count == 0:
                mocks["get_threads"].assert_awaited_once_with(pr_number=mock_pr.number)
                mocks["add_label"].assert_awaited_once_with(pull_request=mock_pr, label=CAN_BE_MERGED_STR)
            else:
                mocks["remove_label"].assert_awaited_once_with(pull_request=mock_pr, label=CAN_BE_MERGED_STR)
                out = mocks["set_check_failure"].call_args.kwargs["output"]["text"]
                assert f"{count} unresolved review conversation(s)" in out
                for i in range(count):
                    assert f"src/file{i}.py:{(i + 1) * 10}" in out and f"discussion_r{i}" in out

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("strict", "compare", "expect_pass", "expect_cmp", "expected_text"),
        [
            pytest.param(
                True, {"behind_by": 3, "status": "diverged"}, False, True, "behind_by=3", id="strict-diverged"
            ),
            pytest.param(True, {"behind_by": 5, "status": "behind"}, False, True, "behind_by=5", id="strict-behind"),
            pytest.param(True, {"behind_by": 0, "status": "ahead"}, True, True, None, id="strict-up-to-date"),
            pytest.param(False, {"behind_by": 3, "status": "diverged"}, True, False, None, id="not-strict-skips"),
            pytest.param(None, {"behind_by": 3, "status": "diverged"}, True, False, None, id="unknown-strict-skips"),
            pytest.param(True, None, True, True, "Compare API failed", id="compare-api-failed-skips"),
        ],
    )
    async def test_check_if_can_be_merged_strict_up_to_date(
        self,
        handler: PullRequestHandler,
        mock_pr: Mock,
        strict: bool | None,
        compare: dict[str, Any] | None,
        expect_pass: bool,
        expect_cmp: bool,
        expected_text: str | None,
    ) -> None:
        """Test behind-base check respects strict branch protection and degrades gracefully on Compare API failure."""
        with (
            self._can_be_merged_ctx(handler, mock_pr, strict=strict, compare_data=compare) as mocks,
            patch.object(handler.logger, "warning") as mock_warn,
        ):
            await handler.check_if_can_be_merged(pull_request=mock_pr)
            if expect_cmp:
                mocks["compare_branches"].assert_awaited_once()
            else:
                mocks["compare_branches"].assert_not_awaited()
            if expect_pass:
                mocks["add_label"].assert_awaited_once_with(pull_request=mock_pr, label=CAN_BE_MERGED_STR)
                mocks["set_check_failure"].assert_not_awaited()
                if expected_text:
                    assert any(expected_text in c.args[0] for c in mock_warn.call_args_list)
            else:
                mocks["remove_label"].assert_awaited_once_with(pull_request=mock_pr, label=CAN_BE_MERGED_STR)
                out = mocks["set_check_failure"].call_args.kwargs["output"]["text"]
                assert "PR is not up to date with base branch main" in out
                assert expected_text is not None and expected_text in out

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("resp_or_exc", "expected_first", "expected_calls"),
        [
            pytest.param(
                (200, {"behind_by": 1, "status": "behind"}),
                {"behind_by": 1, "status": "behind"},
                2,
                id="caches-per-pair",
            ),
            pytest.param(GithubException(404, "Not Found", None), None, 1, id="caches-404"),
            pytest.param(GithubException(500, "Server Error", None), None, 5, id="caches-500-after-retries"),
        ],
    )
    async def test_compare_branches_caching_and_failure_paths(
        self,
        handler: PullRequestHandler,
        resp_or_exc: tuple[int, dict[str, Any]] | Exception,
        expected_first: dict[str, Any] | None,
        expected_calls: int,
    ) -> None:
        """Test _compare_branches caches both successful responses and GithubException failures per (base, head)."""
        requester = Mock(
            requestJsonAndCheck=Mock(side_effect=resp_or_exc)
            if isinstance(resp_or_exc, Exception)
            else Mock(return_value=resp_or_exc)
        )
        handler.repository = Mock(_requester=requester, url="https://api.github.com/repos/o/r")

        with patch("asyncio.sleep", new=AsyncMock()):
            first = await handler._compare_branches(base_ref="main", head_ref_full="user:feature")
            second = await handler._compare_branches(base_ref="main", head_ref_full="user:feature")
            assert first == expected_first and second is first
            if not isinstance(resp_or_exc, Exception):
                assert await handler._compare_branches(base_ref="main", head_ref_full="user:other") == expected_first
        assert requester.requestJsonAndCheck.call_count == expected_calls

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("pages", "expected_items", "expected_cursor"),
        [
            pytest.param(
                [
                    _make_graphql_page([
                        _make_graphql_thread(path="file1.py", line=10, url="https://github.com/test/pull/1#r1"),
                        _make_graphql_thread(
                            path="file2.py", line=20, url="https://github.com/test/pull/1#r2", is_resolved=True
                        ),
                        _make_graphql_thread(path="file3.py", line=30, url="https://github.com/test/pull/1#r3"),
                    ])
                ],
                [
                    ("file1.py", 10, "https://github.com/test/pull/1#r1", False),
                    ("file3.py", 30, "https://github.com/test/pull/1#r3", False),
                ],
                None,
                id="filters-resolved",
            ),
            pytest.param(
                [
                    _make_graphql_page([
                        _make_graphql_thread(path="file1.py", line=10, url="https://github.com/test/pull/1#r1"),
                        _make_graphql_thread(
                            path="file2.py", line=20, url="https://github.com/test/pull/1#r2", is_outdated=True
                        ),
                    ])
                ],
                [
                    ("file1.py", 10, "https://github.com/test/pull/1#r1", False),
                    ("file2.py", 20, "https://github.com/test/pull/1#r2", True),
                ],
                None,
                id="preserves-outdated",
            ),
            pytest.param(
                [_make_graphql_page([_make_graphql_thread(empty_comments=True)])],
                [(None, None, None, False)],
                None,
                id="empty-comments",
            ),
            pytest.param(
                [
                    _make_graphql_page(
                        [_make_graphql_thread(path="page1.py", line=1, url="https://github.com/test/pull/1#r1")],
                        has_next_page=True,
                        end_cursor="cursor_abc",
                    ),
                    _make_graphql_page([
                        _make_graphql_thread(path="page2.py", line=2, url="https://github.com/test/pull/1#r2")
                    ]),
                ],
                [
                    ("page1.py", 1, "https://github.com/test/pull/1#r1", False),
                    ("page2.py", 2, "https://github.com/test/pull/1#r2", False),
                ],
                "cursor_abc",
                id="multipage-pagination",
            ),
        ],
    )
    async def test_get_unresolved_review_threads_filtering_and_pagination(
        self,
        handler: PullRequestHandler,
        pages: list[dict[str, Any]],
        expected_items: list[tuple[str | None, int | None, str | None, bool]],
        expected_cursor: str | None,
    ) -> None:
        """Test GithubWebhook.get_unresolved_review_threads filters resolved, keeps outdated/empty, and paginates."""
        responses = [Mock(json=Mock(return_value=p), raise_for_status=Mock()) for p in pages]
        client = AsyncMock()
        client.post.side_effect = responses
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        handler.github_webhook.get_unresolved_review_threads = GithubWebhook.get_unresolved_review_threads.__get__(
            handler.github_webhook
        )

        with patch("webhook_server.libs.github_api.httpx.AsyncClient", return_value=client):
            result = await handler.github_webhook.get_unresolved_review_threads(pr_number=123)

        assert [(r["path"], r["line"], r["url"], r["isOutdated"]) for r in result] == expected_items
        assert client.post.call_count == len(pages)
        if expected_cursor is not None:
            assert client.post.call_args_list[1].kwargs["json"]["variables"]["cursor"] == expected_cursor

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("http_err", "resp_json", "exc_cls", "match"),
        [
            pytest.param(
                httpx.HTTPStatusError("403", request=Mock(), response=Mock(status_code=403)),
                None,
                httpx.HTTPStatusError,
                None,
                id="http-error",
            ),
            pytest.param(
                None, {"errors": [{"message": "bad field"}]}, ValueError, "GraphQL errors", id="graphql-errors"
            ),
            pytest.param(
                None,
                {"data": {"repository": {"pullRequest": None}}},
                ValueError,
                "Pull request #123 not found",
                id="pr-none",
            ),
            pytest.param(
                None,
                {"data": {"repository": None}},
                ValueError,
                "Repository test-org/test-repo not found or inaccessible",
                id="repo-none",
            ),
        ],
    )
    async def test_get_unresolved_review_threads_errors(
        self,
        handler: PullRequestHandler,
        http_err: Exception | None,
        resp_json: dict[str, Any] | None,
        exc_cls: type[Exception],
        match: str | None,
    ) -> None:
        """Test GithubWebhook.get_unresolved_review_threads fails fast on HTTP, GraphQL, PR, and repo errors."""
        resp = Mock(
            raise_for_status=Mock(side_effect=http_err) if http_err else Mock(), json=Mock(return_value=resp_json)
        )
        client = AsyncMock()
        client.post.return_value = resp
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        handler.github_webhook.get_unresolved_review_threads = GithubWebhook.get_unresolved_review_threads.__get__(
            handler.github_webhook
        )

        with patch("webhook_server.libs.github_api.httpx.AsyncClient", return_value=client):
            with pytest.raises(exc_cls, match=match):
                await handler.github_webhook.get_unresolved_review_threads(pr_number=123)

    # ------------------------------------------------------------------
    # Approval & label checks (including folded OWNERS folder hierarchy)
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("labels", "owners_map", "min_lgtm", "approvers", "root_approvers", "reviewers", "exp_substr"),
        [
            pytest.param([], {}, 0, [], [], [], "", id="no-labels"),
            pytest.param([f"{APPROVED_BY_LABEL_PREFIX}approver1"], {}, 0, [], [], [], "", id="approved"),
            pytest.param([f"{LGTM_BY_LABEL_PREFIX}approver1"], {}, 0, [], [], [], "", id="lgtm"),
            pytest.param([f"{CHANGED_REQUESTED_BY_LABEL_PREFIX}r1"], {}, 0, [], [], [], "", id="changes-requested"),
            pytest.param([f"{COMMENTED_BY_LABEL_PREFIX}r1"], {}, 0, [], [], [], "", id="commented"),
            pytest.param([f"{LGTM_BY_LABEL_PREFIX}Ahmad-Hafe"], {}, 1, [], [], ["Ahmad-Hafe"], "", id="lgtm-hyphen"),
            pytest.param(
                [f"{APPROVED_BY_LABEL_PREFIX}Ahmad-Hafe"],
                {},
                0,
                ["Ahmad-Hafe"],
                ["Ahmad-Hafe"],
                [],
                "",
                id="approved-hyphen",
            ),
            pytest.param(
                [f"not-{LGTM_BY_LABEL_PREFIX}r1"],
                {},
                1,
                [],
                [],
                ["r1"],
                "Missing lgtm from reviewers",
                id="lgtm-prefix-only",
            ),
            pytest.param(
                [f"{APPROVED_BY_LABEL_PREFIX}a1"],
                {"repo/OWNERS": {"approvers": ["a1"]}},
                0,
                ["a1"],
                [],
                [],
                "",
                id="approved-valid",
            ),
            pytest.param(
                [f"not-{APPROVED_BY_LABEL_PREFIX}a1"],
                {"repo/OWNERS": {"approvers": ["a1"]}},
                0,
                ["a1"],
                [],
                [],
                "Missing approved from approvers",
                id="approved-prefix-only",
            ),
        ],
    )
    async def test_check_if_pr_approved_labels_and_prefixes(
        self,
        handler: PullRequestHandler,
        labels: list[str],
        owners_map: dict[str, Any],
        min_lgtm: int,
        approvers: list[str],
        root_approvers: list[str],
        reviewers: list[str],
        exp_substr: str,
    ) -> None:
        """Test _check_if_pr_approved label parsing, hyphenated usernames, and strict prefix matching."""
        with (
            patch.object(handler.owners_file_handler, "owners_data_for_changed_files", _owners_data(owners_map)),
            patch.object(handler.github_webhook, "minimum_lgtm", min_lgtm),
            patch.object(handler.github_webhook, "parent_committer", "someone-else"),
            patch.object(handler.owners_file_handler, "all_pull_request_approvers", approvers),
            patch.object(handler.owners_file_handler, "root_approvers", root_approvers),
            patch.object(handler.owners_file_handler, "root_reviewers", []),
            patch.object(handler.owners_file_handler, "all_pull_request_reviewers", reviewers),
        ):
            result = await handler._check_if_pr_approved(labels=labels)
        assert (exp_substr in result) if exp_substr else (result == "")

    @pytest.mark.parametrize(
        ("labels", "approvers", "exp_substr"),
        [
            pytest.param([f"{APPROVED_BY_LABEL_PREFIX}a1"], ["a1"], "", id="approved"),
            pytest.param([f"{COMMENTED_BY_LABEL_PREFIX}r1"], ["a1"], "", id="commented"),
            pytest.param(["other-label"], ["a1"], "", id="other"),
            pytest.param(
                [f"{CHANGED_REQUESTED_BY_LABEL_PREFIX}r1"],
                ["r1"],
                "PR has changed requests from approvers",
                id="changes-requested",
            ),
            pytest.param(
                [f"{CHANGED_REQUESTED_BY_LABEL_PREFIX}Ahmad-Hafe"],
                ["Ahmad-Hafe"],
                "PR has changed requests from approvers",
                id="changes-requested-hyphen",
            ),
            pytest.param([f"not-{CHANGED_REQUESTED_BY_LABEL_PREFIX}r1"], ["r1"], "", id="prefix-only"),
        ],
    )
    def test_check_labels_for_can_be_merged(
        self, handler: PullRequestHandler, labels: list[str], approvers: list[str], exp_substr: str
    ) -> None:
        """Test _check_labels_for_can_be_merged flags approver change requests with strict prefix matching."""
        with patch.object(handler.owners_file_handler, "all_pull_request_approvers", approvers):
            result = handler._check_labels_for_can_be_merged(labels=labels)
        assert (exp_substr in result) if exp_substr else (result == "")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("is_merged", [True, False], ids=["merged", "not-merged"])
    async def test_skip_if_pull_request_already_merged(
        self, handler: PullRequestHandler, mock_pr: Mock, is_merged: bool
    ) -> None:
        """Test skip_if_pull_request_already_merged mirrors pull_request.is_merged()."""
        mock_pr.is_merged = Mock(return_value=is_merged)
        assert await handler.skip_if_pull_request_already_merged(pull_request=mock_pr) is is_merged

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("changed_files", "approved_users", "expected_missing"),
        [
            pytest.param(
                _ALL_CHANGED_FILES,
                [
                    *_ROOT_APPRS,
                    "folder1_approver1",
                    "folder1_approver2",
                    "folder4_approver1",
                    "folder4_approver2",
                    "folder5_approver1",
                    "folder5_approver2",
                ],
                [],
                id="all-approvers",
            ),
            pytest.param(
                _ALL_CHANGED_FILES,
                ["root_approver1", "folder1_approver1", "folder4_approver1", "folder5_approver1"],
                [],
                id="min-per-folder",
            ),
            pytest.param(
                _ALL_CHANGED_FILES,
                ["folder1_approver1"],
                ["folder4_approver1", "folder4_approver2", "folder5_approver1", "folder5_approver2", *_ROOT_APPRS],
                id="not-approved",
            ),
            pytest.param(
                _ALL_CHANGED_FILES,
                ["folder1_approver1", "folder4_approver2"],
                ["folder5_approver1", "folder5_approver2", *_ROOT_APPRS],
                id="partial",
            ),
            pytest.param(
                ["file_in_root", "folder2", "folder/folder4/another_file.txt"],
                ["root_approver1", "folder4_approver1"],
                [],
                id="specific-folder",
            ),
            pytest.param(
                ["file_in_root", "folder2", "folder/another_file.txt"], ["root_approver1"], [], id="nested-no-owners"
            ),
            pytest.param(["folder1/file"], ["folder1_approver1"], _ROOT_APPRS, id="folder-requires-root"),
            pytest.param(["folder5/file"], ["folder5_approver1"], [], id="folder-no-root"),
            pytest.param(["folder5/sub_folder5/file"], ["folder5_approver1"], [], id="subfolder-no-root"),
            pytest.param(
                ["folder_with_no_owners/file"], ["folder5_approver1"], _ROOT_APPRS, id="no-owners-missing-root"
            ),
            pytest.param(["folder_with_no_owners/file"], ["root_approver1"], [], id="no-owners-approved"),
            pytest.param(
                ["folder_with_no_owners/file", "folder5/file"],
                ["root_approver1", "folder5_approver1"],
                [],
                id="mixed-approved",
            ),
            pytest.param(
                ["folder_with_no_owners/file", "folder5/file"],
                ["folder5_approver1"],
                _ROOT_APPRS,
                id="mixed-missing-root",
            ),
        ],
    )
    async def test_check_if_pr_approved_owners_folder_hierarchy(
        self,
        process_github_webhook: GithubWebhook,
        owners_file_handler: OwnersFileHandler,
        changed_files: list[str],
        approved_users: list[str],
        expected_missing: list[str],
    ) -> None:
        """Test _check_if_pr_approved across nested OWNERS folders and root-approvers: False."""
        owners_file_handler.changed_files = changed_files
        owners_file_handler.all_repository_approvers_and_reviewers = _REPO_OWNERS_TREE
        owners_file_handler.all_pull_request_approvers = await owners_file_handler.get_all_pull_request_approvers()
        owners_file_handler.all_pull_request_reviewers = await owners_file_handler.get_all_pull_request_reviewers()
        process_github_webhook.parent_committer = "test"
        pr_handler = PullRequestHandler(github_webhook=process_github_webhook, owners_file_handler=owners_file_handler)

        result = await pr_handler._check_if_pr_approved(
            labels=[f"{APPROVED_BY_LABEL_PREFIX}{u}" for u in approved_users]
        )
        if not expected_missing:
            assert result == ""
        else:
            missing = sorted(a.strip() for a in result.split(":")[-1].strip().split(","))
            assert missing == sorted(expected_missing)

    # ------------------------------------------------------------------
    # Container tag deletion (regctl & GHCR, pagination & redaction)
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("enabled", "side_effect", "expected_comment", "expected_error"),
        [
            pytest.param(False, [], None, None, id="disabled"),
            pytest.param(
                True,
                [(True, "", ""), (True, "pr-123", ""), (True, "", ""), (True, "", "")],
                "Successfully removed PR tag: docker.io/org/repo:pr-123.",
                None,
                id="regctl-success",
            ),
            pytest.param(
                True,
                [(False, "Login failed", "Error")],
                "Failed to delete tag: docker.io/org/repo:pr-123. Please delete it manually.",
                "[TEST] Failed to delete tag: docker.io/org/repo:pr-123. OUT:Login failed. ERR:Error",
                id="regctl-login-failed",
            ),
            pytest.param(
                True,
                [(True, "ok", ""), (True, "pr-123", ""), (False, "Delete failed", "Error"), (True, "", "")],
                None,
                "[TEST] Failed to delete tag: docker.io/org/repo:pr-123. OUT:Delete failed. ERR:Error",
                id="regctl-delete-failed",
            ),
        ],
    )
    async def test_delete_remote_tag_regctl(
        self,
        handler: PullRequestHandler,
        mock_pr: Mock,
        enabled: bool,
        side_effect: list[tuple[bool, str, str]],
        expected_comment: str | None,
        expected_error: str | None,
    ) -> None:
        """Test regctl container tag deletion on PR close/merge for disabled, success, and failure paths."""
        handler.github_webhook.build_and_push_container = enabled
        handler.github_webhook.container_repository = "docker.io/org/repo"
        handler.github_webhook.container_repository_and_tag = Mock(return_value="docker.io/org/repo:pr-123")
        handler.runner_handler.run_podman_command = AsyncMock(side_effect=side_effect)

        await handler.delete_remote_tag_for_merged_or_closed_pr(pull_request=mock_pr)

        assert handler.runner_handler.run_podman_command.await_count == len(side_effect)
        if expected_comment is not None:
            mock_pr.create_issue_comment.assert_called_once_with(expected_comment)
        else:
            mock_pr.create_issue_comment.assert_not_called()
        if expected_error is not None:
            handler.logger.error.assert_called_with(expected_error)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("repo", "has_api", "side_effect", "expect_comment", "log_level", "exp_calls"),
        [
            pytest.param("ghcr.io/org/repo", True, [_GHCR_MATCH, None], True, None, 2, id="orgs-success"),
            pytest.param("ghcr.io/org/repo", True, [_GH404, _GHCR_MATCH, None], True, None, 3, id="users-fallback"),
            pytest.param("ghcr.io/org/repo", True, [_GH404, _GH404], False, "warning", 2, id="package-404"),
            pytest.param("ghcr.io/org/repo", True, [_GHCR_OTHER], False, "warning", 1, id="tag-not-found"),
            pytest.param("ghcr.io/org/repo", True, [GithubException(400, {}, {})], False, "error", 1, id="api-400"),
            pytest.param("ghcr.io/org/repo", False, [], False, "error", 0, id="no-api"),
            pytest.param("ghcr.io/invalid", True, [], False, "error", 0, id="invalid-format"),
            pytest.param("ghcr.io/org/repo", True, [_GHCR_MATCH, _GH404], False, "warning", 2, id="delete-404"),
        ],
    )
    async def test_delete_remote_tag_ghcr_outcomes(
        self,
        handler: PullRequestHandler,
        mock_pr: Mock,
        repo: str,
        has_api: bool,
        side_effect: list[Any],
        expect_comment: bool,
        log_level: str | None,
        exp_calls: int,
    ) -> None:
        """Test GHCR deletion across org/user scopes, missing packages/tags, invalid format, and API errors."""
        requester = Mock(requestJsonAndCheck=Mock(side_effect=side_effect))
        _configure_ghcr(handler, repo=repo, requester=requester, has_api=has_api)

        if repo == "ghcr.io/invalid":
            await handler._delete_ghcr_tag_via_github_api(
                pull_request=mock_pr, repository_full_tag=f"{repo}:pr-123", pr_tag="pr-123"
            )
        else:
            await handler.delete_remote_tag_for_merged_or_closed_pr(pull_request=mock_pr)

        assert requester.requestJsonAndCheck.call_count == exp_calls
        assert mock_pr.create_issue_comment.called is expect_comment
        if log_level == "warning":
            assert handler.logger.warning.called
        elif log_level == "error":
            assert handler.logger.error.called
            handler.logger.exception.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("password", "expect_dedicated"),
        [
            pytest.param("  ghp_container_secret_token  ", True, id="dedicated-token"),  # pragma: allowlist secret
            pytest.param("", False, id="empty-fallback"),
            pytest.param("   ", False, id="whitespace-fallback"),
            pytest.param(None, False, id="none-fallback"),
        ],
    )
    async def test_delete_remote_tag_ghcr_token_handling(
        self, handler: PullRequestHandler, mock_pr: Mock, password: str | None, expect_dedicated: bool
    ) -> None:
        """Test GHCR uses a dedicated closed client for non-blank container password and falls back otherwise."""
        versions = [({}, [{"id": 42, "metadata": {"container": {"tags": ["pr-123"]}}}]), None]
        dedicated_req = Mock(requestJsonAndCheck=Mock(side_effect=versions))
        dedicated_client = Mock(requester=dedicated_req)
        fallback_req = Mock(requestJsonAndCheck=Mock(side_effect=versions))
        _configure_ghcr(handler, password=password, requester=fallback_req)

        with patch(GH_CLIENT_PATH, return_value=dedicated_client) as mock_get_client:
            await handler.delete_remote_tag_for_merged_or_closed_pr(pull_request=mock_pr)

        if expect_dedicated:
            mock_get_client.assert_called_once_with("ghp_container_secret_token")  # pragma: allowlist secret
            assert dedicated_req.requestJsonAndCheck.call_count == 2
            fallback_req.requestJsonAndCheck.assert_not_called()
            dedicated_client.close.assert_called_once()
            mock_pr.create_issue_comment.assert_called_once_with(
                "Successfully removed PR tag: ghcr.io/org/repo:pr-123."
            )
        else:
            mock_get_client.assert_not_called()
            assert fallback_req.requestJsonAndCheck.call_count == 2
            mock_pr.create_issue_comment.assert_called_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("scenario", ["page-1-early-stop", "page-2-lookup", "empty-page-2", "dedup-version-ids"])
    async def test_delete_remote_tag_ghcr_pagination_and_dedup(
        self, handler: PullRequestHandler, mock_pr: Mock, scenario: str
    ) -> None:
        """Test GHCR pagination stops early on match, handles empty trailing page, and deduplicates version IDs."""
        ver_url = "/orgs/org/packages/container/repo/versions"
        if scenario == "page-1-early-stop":
            p1 = [
                {"id": i, "metadata": {"container": {"tags": ["pr-123"] if i == 50 else [f"other-{i}"]}}}
                for i in range(1, 101)
            ]
            side_effect: list[Any] = [({}, p1), None]
            expected_calls = [
                call("GET", ver_url, parameters={"per_page": 100, "page": 1}),
                call("DELETE", f"{ver_url}/50"),
            ]
        elif scenario == "page-2-lookup":
            p1 = [{"id": i, "metadata": {"container": {"tags": [f"other-{i}"]}}} for i in range(1, 101)]
            p2 = [
                {"id": i, "metadata": {"container": {"tags": ["pr-123"] if i == 150 else [f"other-{i}"]}}}
                for i in range(101, 201)
            ]
            side_effect = [({}, p1), ({}, p2), None]
            expected_calls = [
                call("GET", ver_url, parameters={"per_page": 100, "page": 1}),
                call("GET", ver_url, parameters={"per_page": 100, "page": 2}),
                call("DELETE", f"{ver_url}/150"),
            ]
        elif scenario == "empty-page-2":
            p1 = [{"id": i, "metadata": {"container": {"tags": [f"other-{i}"]}}} for i in range(1, 101)]
            side_effect = [({}, p1), ({}, [])]
            expected_calls = [
                call("GET", ver_url, parameters={"per_page": 100, "page": 1}),
                call("GET", ver_url, parameters={"per_page": 100, "page": 2}),
            ]
        else:
            p1 = [
                {"id": 50, "metadata": {"container": {"tags": ["pr-123"]}}},
                {"id": 50, "metadata": {"container": {"tags": ["pr-123"]}}},
                {"id": 51, "metadata": {"container": {"tags": ["other-51"]}}},
            ]
            side_effect = [({}, p1), None]
            expected_calls = [
                call("GET", ver_url, parameters={"per_page": 100, "page": 1}),
                call("DELETE", f"{ver_url}/50"),
            ]

        requester = Mock(requestJsonAndCheck=Mock(side_effect=side_effect))
        _configure_ghcr(handler, requester=requester)
        await handler.delete_remote_tag_for_merged_or_closed_pr(pull_request=mock_pr)

        assert requester.requestJsonAndCheck.call_args_list == expected_calls
        if scenario == "empty-page-2":
            handler.logger.warning.assert_called_once_with("[TEST] Tag pr-123 not found in package repo versions")
            mock_pr.create_issue_comment.assert_not_called()
        else:
            mock_pr.create_issue_comment.assert_called_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("tags", "shared"),
        [(["pr-123", "latest"], "latest"), (["pr-123", "v1.2.3"], "v1.2.3"), (["pr-123", "pr-456"], "pr-456")],
    )
    async def test_delete_remote_tag_ghcr_skips_shared_tags(
        self, handler: PullRequestHandler, mock_pr: Mock, tags: list[str], shared: str
    ) -> None:
        """GHCR deletion is skipped when the package version is shared with other tags."""
        requester = Mock(
            requestJsonAndCheck=Mock(return_value=({}, [{"id": 7, "metadata": {"container": {"tags": tags}}}]))
        )
        _configure_ghcr(handler, requester=requester)

        await handler.delete_remote_tag_for_merged_or_closed_pr(pull_request=mock_pr)

        assert requester.requestJsonAndCheck.call_count == 1
        assert shared in handler.logger.warning.call_args.args[0]
        mock_pr.create_issue_comment.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("exc_factory", "mask_sensitive", "marker"),
        [
            pytest.param(
                lambda t: GithubException(403, {"message": "Forbidden", "leak": t}, {}),
                True,
                "status=403",
                id="gh-masked",
            ),
            pytest.param(lambda t: RuntimeError(f"boom {t}"), True, "boom", id="generic-masked"),
            pytest.param(
                lambda t: GithubException(403, {"message": "Forbidden", "leak": t}, {}),
                False,
                "status=403",
                id="gh-unmasked",
            ),
            pytest.param(lambda t: RuntimeError(f"boom {t}"), False, "boom", id="generic-unmasked"),
        ],
    )
    async def test_delete_remote_tag_ghcr_secret_redaction(
        self,
        handler: PullRequestHandler,
        mock_pr: Mock,
        exc_factory: Callable[[str], Exception],
        mask_sensitive: bool,
        marker: str,
    ) -> None:
        """Test GHCR exception logging respects mask_sensitive and always closes dedicated client."""
        secret = "ghp_super_secret_ghcr_token"  # pragma: allowlist secret
        ghcr_client = Mock(requester=Mock(requestJsonAndCheck=Mock(side_effect=exc_factory(secret))))
        _configure_ghcr(handler, password=secret, mask_sensitive=mask_sensitive)

        with patch(GH_CLIENT_PATH, return_value=ghcr_client):
            await handler.delete_remote_tag_for_merged_or_closed_pr(pull_request=mock_pr)

        handler.logger.error.assert_called_once()
        handler.logger.exception.assert_not_called()
        log_msg = handler.logger.error.call_args.args[0]
        assert marker in log_msg
        if mask_sensitive:
            assert "***REDACTED***" in log_msg and secret not in log_msg
        else:
            assert secret in log_msg and "***REDACTED***" not in log_msg
        ghcr_client.close.assert_called_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "exc_factory",
        [
            pytest.param(
                lambda t: GithubException(403, {"message": "Forbidden", "leak": t}, {}), id="github-exception"
            ),
            pytest.param(lambda t: RuntimeError(f"boom {t}"), id="generic-exception"),
        ],
    )
    async def test_delete_remote_tag_ghcr_real_logger_redacts_exception_and_traceback(
        self, handler: PullRequestHandler, mock_pr: Mock, exc_factory: Callable[[str], Exception]
    ) -> None:
        """Real logging output redacts secrets in message and traceback with no exc_info attached."""
        secret = "ghp_super_secret_ghcr_token"  # pragma: allowlist secret
        ghcr_client = Mock(requester=Mock(requestJsonAndCheck=Mock(side_effect=exc_factory(secret))))
        stream = io.StringIO()
        records: list[logging.LogRecord] = []

        real_logger = logging.Logger("test-ghcr-redaction", level=logging.DEBUG)
        real_logger.propagate = False
        sh = logging.StreamHandler(stream)
        sh.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
        sh.addFilter(lambda rec: records.append(rec) or True)
        real_logger.addHandler(sh)
        _configure_ghcr(handler, password=secret, mask_sensitive=True)

        with patch.object(handler, "logger", real_logger), patch(GH_CLIENT_PATH, return_value=ghcr_client):
            await handler.delete_remote_tag_for_merged_or_closed_pr(pull_request=mock_pr)

        output = stream.getvalue()
        assert "***REDACTED***" in output and secret not in output and "Traceback (most recent call last):" in output
        err_records = [r for r in records if r.levelno == logging.ERROR]
        assert len(err_records) == 1 and err_records[0].exc_info is None
        ghcr_client.close.assert_called_once()

    # ------------------------------------------------------------------
    # /reprocess command & duplicate detection
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    @pytest.mark.parametrize("is_merged", [True, False], ids=["merged-skipped", "open-reprocessed"])
    async def test_process_command_reprocess(self, handler: PullRequestHandler, mock_pr: Mock, is_merged: bool) -> None:
        """Test /reprocess skips merged PRs and triggers full workflow for open PRs."""
        mock_pr.is_merged = Mock(return_value=is_merged)
        with patch.object(handler, "process_new_or_reprocess_pull_request", new=AsyncMock()) as mock_reprocess:
            await handler.process_command_reprocess(pull_request=mock_pr)

        mock_pr.is_merged.assert_called_once()
        if is_merged:
            mock_reprocess.assert_not_awaited()
        else:
            mock_reprocess.assert_awaited_once_with(pull_request=mock_pr)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("check_type", "bodies", "expected"),
        [
            pytest.param("welcome", ["prefix welcome-message-url suffix"], True, id="welcome-present"),
            pytest.param("welcome", ["regular comment"], False, id="welcome-absent"),
            pytest.param("welcome", [], False, id="welcome-empty"),
            pytest.param("issue", ["[Auto generated]\nNumber: [#123]"], True, id="issue-present"),
            pytest.param("issue", ["some other issue body"], False, id="issue-absent"),
            pytest.param("issue", [], False, id="issue-empty"),
        ],
    )
    async def test_welcome_comment_and_tracking_issue_exist_checks(
        self, handler: PullRequestHandler, mock_pr: Mock, check_type: str, bodies: list[str], expected: bool
    ) -> None:
        """Test _welcome_comment_exists and _tracking_issue_exists across match, non-match, and empty lists."""
        items = [Mock(body=b) for b in bodies]
        if check_type == "welcome":
            with patch.object(mock_pr, "get_issue_comments", return_value=items):
                assert await handler._welcome_comment_exists(pull_request=mock_pr) is expected
        else:
            with patch.object(handler.repository, "get_issues", return_value=items):
                assert await handler._tracking_issue_exists(pull_request=mock_pr) is expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("welcome_exists", "issue_exists"), [(False, False), (True, False), (False, True), (True, True)]
    )
    async def test_process_new_or_reprocess_pull_request_duplicate_matrix(
        self, handler: PullRequestHandler, mock_pr: Mock, welcome_exists: bool, issue_exists: bool
    ) -> None:
        """Test process_new_or_reprocess_pull_request skips existing welcome/issue while running other tasks."""
        with (
            patch.object(handler, "_welcome_comment_exists", new=AsyncMock(return_value=welcome_exists)) as mock_w,
            patch.object(handler, "_tracking_issue_exists", new=AsyncMock(return_value=issue_exists)) as mock_i,
            patch.object(mock_pr, "create_issue_comment", new=Mock()) as mock_comment,
            patch.object(handler, "create_issue_for_new_pull_request", new=AsyncMock()) as mock_create,
            patch.object(handler, "set_wip_label_based_on_title", new=AsyncMock()) as mock_wip,
            patch.object(handler, "process_opened_or_synchronize_pull_request", new=AsyncMock()) as mock_proc,
            patch.object(handler, "set_pull_request_automerge", new=AsyncMock()) as mock_auto,
        ):
            await handler.process_new_or_reprocess_pull_request(pull_request=mock_pr)

        mock_w.assert_awaited_once_with(pull_request=mock_pr)
        mock_i.assert_awaited_once_with(pull_request=mock_pr)
        if welcome_exists:
            mock_comment.assert_not_called()
        else:
            assert handler.github_webhook.issue_url_for_welcome_msg in mock_comment.call_args.kwargs["body"]
        if issue_exists:
            mock_create.assert_not_awaited()
        else:
            mock_create.assert_awaited_once_with(pull_request=mock_pr)
        mock_wip.assert_awaited_once_with(pull_request=mock_pr)
        mock_proc.assert_awaited_once_with(pull_request=mock_pr)
        mock_auto.assert_awaited_once_with(pull_request=mock_pr)

    @pytest.mark.asyncio
    async def test_process_new_or_reprocess_pull_request_parallel_and_exception_isolation(
        self, handler: PullRequestHandler, mock_pr: Mock
    ) -> None:
        """Test reprocess runs tasks via asyncio.gather and isolates exceptions in individual tasks."""
        real_gather = asyncio.gather
        gather_count = 0

        async def _tracking_gather(*args: Any, **kwargs: Any) -> Any:
            nonlocal gather_count
            gather_count += 1
            return await real_gather(*args, **kwargs)

        with (
            patch.object(handler, "_welcome_comment_exists", new=AsyncMock(return_value=False)),
            patch.object(handler, "_tracking_issue_exists", new=AsyncMock(return_value=False)),
            patch.object(mock_pr, "create_issue_comment", new=Mock()),
            patch.object(handler, "create_issue_for_new_pull_request", new=AsyncMock(side_effect=Exception("boom"))),
            patch.object(handler, "set_wip_label_based_on_title", new=AsyncMock()),
            patch.object(handler, "process_opened_or_synchronize_pull_request", new=AsyncMock()),
            patch.object(handler, "set_pull_request_automerge", new=AsyncMock()) as mock_auto,
            patch("asyncio.gather", new=_tracking_gather),
        ):
            await handler.process_new_or_reprocess_pull_request(pull_request=mock_pr)

        assert gather_count >= 1
        mock_auto.assert_awaited_once_with(pull_request=mock_pr)

    # ------------------------------------------------------------------
    # Clean rebase detection (folded from test_clean_rebase_detection.py)
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("old_diff", "new_diff", "base_ref", "expected"),
        [
            pytest.param("diff a\n+hi\n", "diff a\n+hi\n", "main", True, id="match"),
            pytest.param("diff a\n+1\n", "diff a\n+1\n+2\n", "develop", False, id="mismatch-custom-base"),
        ],
    )
    async def test_is_clean_rebase_diff_comparison_and_git_commands(
        self, handler: PullRequestHandler, mock_pr: Mock, old_diff: str, new_diff: str, base_ref: str, expected: bool
    ) -> None:
        """Test _is_clean_rebase compares sha256 hashes of --binary diffs with quoted args and timeout=60."""
        handler.hook_data["pull_request"]["base"]["ref"] = base_ref
        before_sha, after_sha = handler.hook_data["before"], handler.hook_data["after"]
        commands: list[str] = []
        timeouts: list[int | None] = []

        async def _mock_run(command: str, log_prefix: str, **kwargs: Any) -> tuple[bool, str, str]:
            commands.append(command)
            timeouts.append(kwargs.get("timeout"))
            if f"fetch origin {shlex.quote(before_sha)}" in command:
                return (True, "", "")
            if "merge-base" in command:
                return (True, "old_mb\n" if before_sha in command else "new_mb\n", "")
            if "diff" in command:
                return (True, old_diff if "old_mb" in command else new_diff, "")
            return (False, "", "unexpected")

        with (
            patch(RUN_CMD_PATH, side_effect=_mock_run),
            patch("webhook_server.libs.handlers.pull_request_handler.hashlib.sha256", wraps=hashlib.sha256) as mock_sha,
        ):
            result = await handler._is_clean_rebase(mock_pr)

        assert result is expected
        assert mock_sha.call_count == 2
        # Verify every git subprocess call carries the 60s timeout and both diffs pass --binary
        assert timeouts == [60, 60, 60, 60, 60]
        clone_q, base_q = shlex.quote(handler.github_webhook.clone_repo_dir), shlex.quote(f"origin/{base_ref}")
        before_q, after_q = shlex.quote(before_sha), shlex.quote(after_sha)
        assert commands == [
            f"git -C {clone_q} fetch origin {before_q}",
            f"git -C {clone_q} merge-base {base_q} {before_q}",
            f"git -C {clone_q} merge-base {base_q} {after_q}",
            f"git -C {clone_q} diff --binary {shlex.quote('old_mb')}..{before_q}",
            f"git -C {clone_q} diff --binary {shlex.quote('new_mb')}..{after_q}",
        ]
        diff_cmds = [cmd for cmd in commands if " diff " in cmd]
        assert len(diff_cmds) == 2 and all("--binary" in cmd for cmd in diff_cmds)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("fail_step", "empty_mb"),
        [
            ("fetch", False),
            ("old-mb-fail", False),
            ("new-mb-fail", False),
            ("old-mb-empty", True),
            ("new-mb-empty", True),
            ("old-diff", False),
            ("new-diff", False),
        ],
    )
    async def test_is_clean_rebase_command_failures(
        self, handler: PullRequestHandler, mock_pr: Mock, fail_step: str, empty_mb: bool
    ) -> None:
        """Test _is_clean_rebase returns False and logs warning on any git command failure or empty merge-base."""
        before_sha, after_sha = handler.hook_data["before"], handler.hook_data["after"]

        async def _mock_run(command: str, log_prefix: str, **kwargs: Any) -> tuple[bool, str, str]:
            if "fetch" in command:
                return (False, "", "err") if fail_step == "fetch" else (True, "", "")
            if "merge-base" in command and before_sha in command:
                return {"old-mb-fail": (False, "", "bad"), "old-mb-empty": (True, "  \n", "")}.get(
                    fail_step, (True, "old_mb\n", "")
                )
            if "merge-base" in command and after_sha in command:
                return {"new-mb-fail": (False, "", "bad"), "new-mb-empty": (True, "\n", "")}.get(
                    fail_step, (True, "new_mb\n", "")
                )
            if "diff" in command and "old_mb" in command:
                return (False, "", "bad") if fail_step == "old-diff" else (True, "diff\n", "")
            if "diff" in command and "new_mb" in command:
                return (False, "", "bad") if fail_step == "new-diff" else (True, "diff\n", "")
            return (True, "", "")

        with patch(RUN_CMD_PATH, side_effect=_mock_run):
            assert await handler._is_clean_rebase(mock_pr) is False
        handler.logger.warning.assert_called()
        if empty_mb:
            assert "empty merge-base" in str(handler.logger.warning.call_args)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["not-cloned", "runtime-error"])
    async def test_is_clean_rebase_early_exit_and_exceptions(
        self, handler: PullRequestHandler, mock_pr: Mock, mode: str
    ) -> None:
        """Test _is_clean_rebase returns False early when uncloned and catches unexpected exceptions."""
        if mode == "not-cloned":
            handler.github_webhook._repo_cloned = False
            with patch(RUN_CMD_PATH, new_callable=AsyncMock) as mock_cmd:
                assert await handler._is_clean_rebase(mock_pr) is False
            mock_cmd.assert_not_awaited()
            handler.logger.debug.assert_called()
        else:
            with patch(RUN_CMD_PATH, new=AsyncMock(side_effect=RuntimeError("unexpected git failure"))):
                assert await handler._is_clean_rebase(mock_pr) is False
            handler.logger.exception.assert_called_once()
            assert "treating as non-clean" in str(handler.logger.exception.call_args)

    @pytest.mark.asyncio
    async def test_is_clean_rebase_reraises_cancelled_error(self, handler: PullRequestHandler, mock_pr: Mock) -> None:
        """Test _is_clean_rebase re-raises asyncio.CancelledError."""
        with (
            patch(RUN_CMD_PATH, new=AsyncMock(side_effect=asyncio.CancelledError())),
            pytest.raises(asyncio.CancelledError),
        ):
            await handler._is_clean_rebase(mock_pr)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("is_clean_rebase", [True, False], ids=["clean-rebase", "non-clean-rebase"])
    async def test_synchronize_clean_vs_non_clean_rebase(
        self, handler: PullRequestHandler, mock_pr: Mock, is_clean_rebase: bool
    ) -> None:
        """Clean rebase reads labels from payload and skips label removal; non-clean removes review labels."""
        label_names = [VERIFIED_LABEL_STR, f"{APPROVED_BY_LABEL_PREFIX}reviewer1"]
        handler.hook_data["action"] = "synchronize"
        handler.hook_data["pull_request"]["labels"] = [{"name": n} for n in label_names]

        with (
            patch.object(handler, "_is_clean_rebase", new=AsyncMock(return_value=is_clean_rebase)),
            patch.object(handler, "process_opened_or_synchronize_pull_request", new_callable=AsyncMock) as mock_proc,
            patch.object(handler, "remove_labels_when_pull_request_sync", new_callable=AsyncMock) as mock_rem,
            patch(ORACLE_PATH, new_callable=AsyncMock),
        ):
            await handler.process_pull_request_webhook_data(mock_pr)

        if is_clean_rebase:
            handler.labels_handler.pull_request_labels_names.assert_not_awaited()
            mock_proc.assert_awaited_once_with(pull_request=mock_pr, is_clean_rebase=True, label_names=label_names)
            mock_rem.assert_not_awaited()
        else:
            mock_proc.assert_awaited_once_with(
                pull_request=mock_pr, is_clean_rebase=False, cleanup_conflict_labels=False
            )
            mock_rem.assert_awaited_once_with(pull_request=mock_pr)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("label_names", "expected_in", "forbidden_in"),
        [
            pytest.param(
                [f"{APPROVED_BY_LABEL_PREFIX}r1", f"{LGTM_BY_LABEL_PREFIX}r2", "bug"],
                [f"`{APPROVED_BY_LABEL_PREFIX}r1`", f"`{LGTM_BY_LABEL_PREFIX}r2`"],
                ["bug"],
                id="approved-lgtm",
            ),
            pytest.param([VERIFIED_LABEL_STR], [f"`{VERIFIED_LABEL_STR}`"], [], id="verified"),
            pytest.param(
                [f"{CHANGED_REQUESTED_BY_LABEL_PREFIX}r1"],
                [f"`{CHANGED_REQUESTED_BY_LABEL_PREFIX}r1`"],
                [],
                id="changes-requested",
            ),
            pytest.param([f"{COMMENTED_BY_LABEL_PREFIX}r1"], [f"`{COMMENTED_BY_LABEL_PREFIX}r1`"], [], id="commented"),
            pytest.param(["bug"], [], ["preserved"], id="no-review-labels"),
        ],
    )
    async def test_synchronize_clean_rebase_comment_labels(
        self,
        handler: PullRequestHandler,
        mock_pr: Mock,
        label_names: list[str],
        expected_in: list[str],
        forbidden_in: list[str],
    ) -> None:
        """Clean rebase comment lists preserved review labels from webhook payload without extra API calls."""
        handler.hook_data["action"] = "synchronize"
        handler.hook_data["pull_request"]["labels"] = [{"name": n} for n in label_names]

        with (
            patch.object(handler, "_is_clean_rebase", new=AsyncMock(return_value=True)),
            patch.object(handler, "process_opened_or_synchronize_pull_request", new_callable=AsyncMock),
            patch(ORACLE_PATH, new_callable=AsyncMock),
        ):
            await handler.process_pull_request_webhook_data(mock_pr)

        handler.labels_handler.pull_request_labels_names.assert_not_awaited()
        body = mock_pr.create_issue_comment.call_args.kwargs["body"]
        assert "Clean rebase detected" in body and handler.hook_data["before"][:7] in body
        for text in expected_in:
            assert text in body
        for text in forbidden_in:
            assert text not in body

    @pytest.mark.asyncio
    async def test_synchronize_clean_rebase_preserves_verified_label(
        self, handler: PullRequestHandler, mock_pr: Mock
    ) -> None:
        """Clean rebase skips _process_verified_for_update_or_new_pull_request so verified is not removed."""
        handler.hook_data["action"] = "synchronize"
        handler.github_webhook.parent_committer = "external-contributor"
        handler.github_webhook.auto_verified_and_merged_users = ["auto-user"]
        handler.hook_data["pull_request"]["labels"] = [{"name": VERIFIED_LABEL_STR}]

        with (
            patch.object(handler, "_is_clean_rebase", new=AsyncMock(return_value=True)),
            patch(ORACLE_PATH, new_callable=AsyncMock),
        ):
            await handler.process_pull_request_webhook_data(mock_pr)

        removed = [c.kwargs.get("label") for c in handler.labels_handler._remove_label.await_args_list]
        assert VERIFIED_LABEL_STR not in removed

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failing_task", ["process", "comment"])
    async def test_synchronize_clean_rebase_task_failure_isolation(
        self, handler: PullRequestHandler, mock_pr: Mock, failing_task: str
    ) -> None:
        """Failure in clean-rebase comment or process task does not crash its sibling."""
        handler.hook_data["action"] = "synchronize"
        handler.hook_data["pull_request"]["labels"] = []
        if failing_task == "comment":
            mock_pr.create_issue_comment = Mock(side_effect=RuntimeError("API error"))

        with (
            patch.object(handler, "_is_clean_rebase", new=AsyncMock(return_value=True)),
            patch.object(
                handler,
                "process_opened_or_synchronize_pull_request",
                new=AsyncMock(side_effect=RuntimeError("test error") if failing_task == "process" else None),
            ) as mock_proc,
            patch(ORACLE_PATH, new_callable=AsyncMock),
        ):
            await handler.process_pull_request_webhook_data(mock_pr)

        if failing_task == "process":
            handler.logger.error.assert_called()
            assert "test error" in str(handler.logger.error.call_args)
        else:
            mock_proc.assert_awaited_once_with(pull_request=mock_pr, is_clean_rebase=True, label_names=[])
            handler.logger.exception.assert_called_once()
            assert "Failed to post clean-rebase comment" in str(handler.logger.exception.call_args)

    @pytest.mark.asyncio
    async def test_post_clean_rebase_comment_reraises_cancelled_error(
        self, handler: PullRequestHandler, mock_pr: Mock
    ) -> None:
        """Test _post_clean_rebase_comment re-raises asyncio.CancelledError."""
        mock_pr.create_issue_comment = Mock(side_effect=asyncio.CancelledError())
        with pytest.raises(asyncio.CancelledError):
            await handler._post_clean_rebase_comment(
                pull_request=mock_pr,
                before_sha="abc1234567890",  # pragma: allowlist secret
                label_names=[],
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("verified_job", "label_names", "expected_check"),
        [
            pytest.param(True, [VERIFIED_LABEL_STR, "other"], "success", id="verified-present"),
            pytest.param(True, ["other"], "queued", id="verified-missing"),
            pytest.param(False, [], None, id="verified-job-disabled"),
        ],
    )
    async def test_sync_verified_check_for_clean_rebase(
        self,
        handler: PullRequestHandler,
        mock_pr: Mock,
        verified_job: bool,
        label_names: list[str],
        expected_check: str | None,
    ) -> None:
        """Test _sync_verified_check_for_clean_rebase updates check run from passed labels without API fetch."""
        handler.github_webhook.verified_job = verified_job
        await handler._sync_verified_check_for_clean_rebase(_pull_request=mock_pr, label_names=label_names)

        handler.labels_handler.pull_request_labels_names.assert_not_awaited()
        if expected_check == "success":
            handler.check_run_handler.set_check_success.assert_awaited_once_with(name=VERIFIED_LABEL_STR)
            handler.check_run_handler.set_check_queued.assert_not_awaited()
        elif expected_check == "queued":
            handler.check_run_handler.set_check_queued.assert_awaited_once_with(name=VERIFIED_LABEL_STR)
            handler.check_run_handler.set_check_success.assert_not_awaited()
        else:
            handler.check_run_handler.set_check_success.assert_not_awaited()
            handler.check_run_handler.set_check_queued.assert_not_awaited()
