"""Tests for PR security checks, config sanitization, required checks, and /security-override."""

from collections.abc import Generator
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest

from webhook_server.libs.github_api import GithubWebhook
from webhook_server.libs.handlers.check_run_handler import CheckRunHandler
from webhook_server.libs.handlers.issue_comment_handler import IssueCommentHandler
from webhook_server.libs.handlers.owners_files_handler import OwnersFileHandler
from webhook_server.libs.handlers.pull_request_handler import PullRequestHandler
from webhook_server.libs.handlers.runner_handler import RunnerHandler
from webhook_server.utils.constants import (
    BUILTIN_CHECK_NAMES,
    COMMAND_SECURITY_OVERRIDE_STR,
    DEFAULT_SUSPICIOUS_PATHS,
    GITHUB_WEB_FLOW_LOGIN,
    GITHUB_WEB_FLOW_USER_ID,
    SECURITY_COMMITTER_IDENTITY_STR,
    SECURITY_SUSPICIOUS_PATHS_STR,
)

TEST_GITHUB_TOKEN = "ghp_testtoken123"  # pragma: allowlist secret


@pytest.fixture
def mock_github_webhook() -> Mock:
    """Shared mock GithubWebhook configured for security check tests."""
    mock_webhook = Mock()
    mock_webhook.hook_data = {"action": "opened"}
    mock_webhook.logger = Mock()
    mock_webhook.log_prefix = "[TEST]"
    mock_webhook.repository = Mock()
    mock_webhook.repository_full_name = "test-org/test-repo"
    mock_webhook.token = TEST_GITHUB_TOKEN
    mock_webhook.clone_repo_dir = "/tmp/test-repo"
    mock_webhook.tox = {}
    mock_webhook.tox_python_version = ""
    mock_webhook.tox_args = ""
    mock_webhook.pre_commit = False
    mock_webhook.build_and_push_container = {}
    mock_webhook.pypi = {}
    mock_webhook.conventional_title = ""
    mock_webhook.ctx = None
    mock_webhook.custom_check_runs = []
    mock_webhook.ai_features = None
    mock_webhook.config = Mock()
    mock_webhook.config.get_value = Mock(return_value=None)
    mock_webhook.security_suspicious_paths = DEFAULT_SUSPICIOUS_PATHS
    mock_webhook.security_committer_identity_check = True
    mock_webhook.security_trusted_committers = []
    mock_webhook.security_mandatory = True
    mock_webhook.parent_committer = "test-user"
    mock_webhook.last_committer = "test-user"
    mock_webhook.last_committer_id = None
    mock_webhook.last_commit = Mock(sha="abc123")
    mock_webhook.verified_job = True
    mock_webhook.auto_verified_and_merged_users = ["auto-merge-user"]
    mock_webhook.set_auto_merge_prs = []
    mock_webhook.enabled_labels = None
    mock_webhook.create_issue_for_new_pr = True
    mock_webhook.can_be_merged_required_labels = []
    mock_webhook.minimum_lgtm = 1
    mock_webhook.auto_verify_cherry_picked_prs = True
    mock_webhook.cherry_pick_assign_to_pr_author = True
    mock_webhook.required_conversation_resolution = False
    mock_webhook.issue_url_for_welcome_msg = ""
    return mock_webhook


@pytest.fixture
def mock_owners_file_handler() -> Mock:
    mock_handler = Mock()
    mock_handler.is_user_valid_to_run_commands = AsyncMock(return_value=True)
    mock_handler.changed_files = []
    mock_handler.all_pull_request_approvers = ["approver1"]
    mock_handler.all_pull_request_reviewers = ["reviewer1"]
    mock_handler.all_repository_approvers_and_reviewers = {}
    return mock_handler


@pytest.fixture
def mock_pull_request() -> Mock:
    mock_pr = Mock()
    mock_pr.number = 123
    mock_pr.title = "Test PR"
    mock_pr.base.ref = "main"
    mock_pr.head.ref = "feature-branch"
    mock_pr.head.sha = "abc123"
    mock_pr.user.login = "auto-merge-user"
    mock_pr.labels = []
    mock_pr.raw_data = {}
    mock_pr.create_issue_comment = Mock()
    mock_pr.enable_automerge = Mock()
    mock_pr.disable_automerge = Mock()
    return mock_pr


@pytest.fixture
def patch_check_run_text() -> Generator[None]:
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


class TestSecurityChecks:
    """Tests for suspicious path detection, committer identity, auto-merge guard, and required checks."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("changed_files", "configured_paths", "expected_outcome", "summary_substr", "expected_in_text", "excluded"),
        [
            (
                ["src/main.py", "tests/test_main.py", "README.md"],
                DEFAULT_SUSPICIOUS_PATHS,
                "success",
                "No security-sensitive paths modified",
                [],
                [],
            ),
            (
                ["src/main.py", ".github/workflows/ci.yml"],
                DEFAULT_SUSPICIOUS_PATHS,
                "failure",
                "1 file(s)",
                [".github/workflows/ci.yml"],
                ["src/main.py"],
            ),
            (
                [".claude/settings.json", ".vscode/extensions.json", "src/app.py", ".github/workflows/deploy.yml"],
                DEFAULT_SUSPICIOUS_PATHS,
                "failure",
                "3 file(s)",
                [".claude/settings.json", ".vscode/extensions.json", ".github/workflows/deploy.yml"],
                ["src/app.py"],
            ),
            (
                ["custom/sensitive/config.yaml", "src/main.py"],
                ["custom/sensitive/", "secret/"],
                "failure",
                "1 file(s)",
                ["custom/sensitive/config.yaml"],
                ["src/main.py"],
            ),
            (
                [
                    ".claude/config.json",
                    ".vscode/settings.json",
                    ".cursor/rules",
                    ".devcontainer/devcontainer.json",
                    ".pi/config.yaml",
                    ".github/workflows/ci.yml",
                    ".github/actions/custom/action.yml",
                ],
                DEFAULT_SUSPICIOUS_PATHS,
                "failure",
                "7 file(s)",
                [".claude/config.json", ".pi/config.yaml", ".github/actions/custom/action.yml"],
                [],
            ),
            (["src/main.py"], [], "skipped", "", [], []),
        ],
    )
    async def test_suspicious_paths_check(
        self,
        mock_github_webhook: Mock,
        mock_owners_file_handler: Mock,
        patch_check_run_text: None,
        changed_files: list[str],
        configured_paths: list[str],
        expected_outcome: str,
        summary_substr: str,
        expected_in_text: list[str],
        excluded: list[str],
    ) -> None:
        mock_github_webhook.security_suspicious_paths = configured_paths
        mock_owners_file_handler.changed_files = changed_files
        runner = RunnerHandler(mock_github_webhook, mock_owners_file_handler)

        with (
            patch.object(runner.check_run_handler, "set_check_in_progress", new=AsyncMock()) as mock_progress,
            patch.object(runner.check_run_handler, "set_check_success", new=AsyncMock()) as mock_success,
            patch.object(runner.check_run_handler, "set_check_failure", new=AsyncMock()) as mock_failure,
        ):
            await runner.run_security_suspicious_paths()

            if expected_outcome == "skipped":
                mock_progress.assert_not_awaited()
                mock_success.assert_not_awaited()
                mock_failure.assert_not_awaited()
                return

            mock_progress.assert_awaited_once_with(name=SECURITY_SUSPICIOUS_PATHS_STR)
            target_mock = mock_success if expected_outcome == "success" else mock_failure
            other_mock = mock_failure if expected_outcome == "success" else mock_success
            target_mock.assert_awaited_once()
            other_mock.assert_not_awaited()
            call_kwargs = target_mock.call_args.kwargs
            assert call_kwargs["name"] == SECURITY_SUSPICIOUS_PATHS_STR
            assert summary_substr in call_kwargs["output"]["summary"]
            for path in expected_in_text:
                assert path in call_kwargs["output"]["text"]
            for path in excluded:
                assert path not in call_kwargs["output"]["text"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "enabled",
            "parent",
            "last",
            "last_id",
            "trusted",
            "expected_outcome",
            "summary_substrings",
            "text_substrings",
        ),
        [
            (False, "legit-user", "suspicious-bot", None, [], "skipped", [], []),
            (True, "test-user", "test-user", None, [], "success", ["Committer identity verified"], []),
            (
                True,
                "legit-user",
                "suspicious-bot",
                None,
                [],
                "failure",
                ["suspicious-bot", "legit-user"],
                ["suspicious-bot", "legit-user"],
            ),
            (
                True,
                "legit-user",
                "unknown",
                None,
                [],
                "failure",
                ["could not be verified"],
                ["no associated GitHub user"],
            ),
            (
                True,
                "legit-user",
                "unknown",
                None,
                ["unknown"],
                "failure",
                ["could not be verified"],
                [],
            ),
            (
                True,
                "legit-user",
                GITHUB_WEB_FLOW_LOGIN,
                GITHUB_WEB_FLOW_USER_ID,
                ["web-flow"],
                "success",
                ["trusted"],
                [],
            ),
            (
                True,
                "legit-user",
                GITHUB_WEB_FLOW_LOGIN,
                99999,
                ["web-flow"],
                "failure",
                ["web-flow"],
                [str(GITHUB_WEB_FLOW_USER_ID)],
            ),
            (
                True,
                "legit-user",
                "pre-commit-ci[bot]",
                None,
                ["pre-commit-ci[bot]", "myorg"],
                "success",
                ["trusted"],
                [],
            ),
            (
                True,
                "legit-user",
                "Pre-Commit-CI[bot]",
                None,
                ["pre-commit-ci[bot]"],
                "success",
                ["trusted"],
                [],
            ),
            (
                True,
                "legit-user",
                "suspicious-user",
                None,
                ["pre-commit-ci[bot]"],
                "failure",
                ["suspicious-user"],
                [],
            ),
        ],
    )
    async def test_committer_identity_check(
        self,
        mock_github_webhook: Mock,
        mock_owners_file_handler: Mock,
        patch_check_run_text: None,
        enabled: bool,
        parent: str,
        last: str,
        last_id: int | None,
        trusted: list[str],
        expected_outcome: str,
        summary_substrings: list[str],
        text_substrings: list[str],
    ) -> None:
        mock_github_webhook.security_committer_identity_check = enabled
        mock_github_webhook.parent_committer = parent
        mock_github_webhook.last_committer = last
        mock_github_webhook.last_committer_id = last_id
        mock_github_webhook.security_trusted_committers = trusted
        runner = RunnerHandler(mock_github_webhook, mock_owners_file_handler)

        with (
            patch.object(runner.check_run_handler, "set_check_in_progress", new=AsyncMock()) as mock_progress,
            patch.object(runner.check_run_handler, "set_check_success", new=AsyncMock()) as mock_success,
            patch.object(runner.check_run_handler, "set_check_failure", new=AsyncMock()) as mock_failure,
        ):
            await runner.run_security_committer_identity()

            if expected_outcome == "skipped":
                mock_progress.assert_not_awaited()
                mock_success.assert_not_awaited()
                mock_failure.assert_not_awaited()
                return

            mock_progress.assert_awaited_once_with(name=SECURITY_COMMITTER_IDENTITY_STR)
            target_mock = mock_success if expected_outcome == "success" else mock_failure
            other_mock = mock_failure if expected_outcome == "success" else mock_success
            target_mock.assert_awaited_once()
            other_mock.assert_not_awaited()
            output = target_mock.call_args.kwargs["output"]
            assert target_mock.call_args.kwargs["name"] == SECURITY_COMMITTER_IDENTITY_STR
            for sub in summary_substrings:
                assert sub.lower() in output["summary"].lower()
            for sub in text_substrings:
                assert sub in output["text"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("changed_files", "configured_paths", "auto_users", "raw_data", "expect_blocked", "expect_disable"),
        [
            (
                [".github/workflows/ci.yml", "src/main.py"],
                DEFAULT_SUSPICIOUS_PATHS,
                ["auto-merge-user"],
                {},
                True,
                False,
            ),
            (["src/main.py", "tests/test_main.py"], DEFAULT_SUSPICIOUS_PATHS, ["auto-merge-user"], {}, False, False),
            ([".github/workflows/ci.yml"], [], ["auto-merge-user"], {}, False, False),
            (
                [".github/workflows/ci.yml", "src/main.py"],
                DEFAULT_SUSPICIOUS_PATHS,
                [],
                {"auto_merge": {"merge_method": "squash"}},
                True,
                True,
            ),
        ],
    )
    async def test_automerge_security_guard(
        self,
        mock_github_webhook: Mock,
        mock_owners_file_handler: Mock,
        mock_pull_request: Mock,
        changed_files: list[str],
        configured_paths: list[str],
        auto_users: list[str],
        raw_data: dict[str, Any],
        expect_blocked: bool,
        expect_disable: bool,
    ) -> None:
        mock_github_webhook.parent_committer = "auto-merge-user"
        mock_github_webhook.auto_verified_and_merged_users = auto_users
        mock_github_webhook.security_suspicious_paths = configured_paths
        mock_owners_file_handler.changed_files = changed_files
        mock_pull_request.raw_data = raw_data
        handler = PullRequestHandler(mock_github_webhook, mock_owners_file_handler)

        with patch(
            "webhook_server.libs.handlers.pull_request_handler.github_api_call",
            new=AsyncMock(return_value=[]),
        ) as mock_api_call:
            await handler.set_pull_request_automerge(pull_request=mock_pull_request)

            comment_calls = [
                c
                for c in mock_api_call.call_args_list
                if len(c.args) > 1 and isinstance(c.args[1], str) and "Auto-merge blocked" in c.args[1]
            ]
            assert len(comment_calls) == (1 if expect_blocked else 0)
            if expect_blocked:
                assert ".github/workflows/ci.yml" in comment_calls[0].args[1]

            disable_calls = [
                c
                for c in mock_api_call.call_args_list
                if len(c.args) > 0 and c.args[0] == mock_pull_request.disable_automerge
            ]
            assert len(disable_calls) == (1 if expect_disable else 0)

    @pytest.mark.parametrize(
        ("suspicious_paths_cfg", "expected"),
        [
            ([".github/workflows/", 123, 4.5, "", "  ", ".vscode/"], [".github/workflows/", "123", "4.5", ".vscode/"]),
            ("not-a-list", DEFAULT_SUSPICIOUS_PATHS),
        ],
    )
    def test_security_config_sanitization(self, suspicious_paths_cfg: Any, expected: list[str]) -> None:
        mock = Mock(logger=Mock(), log_prefix="[TEST]", config=Mock())
        security_config: dict[str, Any] = {
            "suspicious-paths": suspicious_paths_cfg,
            "committer-identity-check": True,
        }
        mock.config.get_value = Mock(
            side_effect=lambda value, **kwargs: security_config if value == "security-checks" else None
        )

        GithubWebhook._repo_data_from_config(mock, repository_config={})
        assert mock.security_suspicious_paths == expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("mandatory", "paths", "identity_check", "expect_paths", "expect_identity"),
        [
            (True, DEFAULT_SUSPICIOUS_PATHS, True, True, True),
            (False, DEFAULT_SUSPICIOUS_PATHS, True, False, False),
            (True, [], True, False, True),
        ],
    )
    async def test_security_required_status_checks(
        self,
        mock_github_webhook: Mock,
        mock_owners_file_handler: Mock,
        mock_pull_request: Mock,
        patch_check_run_text: None,
        mandatory: bool,
        paths: list[str],
        identity_check: bool,
        expect_paths: bool,
        expect_identity: bool,
    ) -> None:
        mock_github_webhook.security_mandatory = mandatory
        mock_github_webhook.security_suspicious_paths = paths
        mock_github_webhook.security_committer_identity_check = identity_check
        check_run_handler = CheckRunHandler(mock_github_webhook, mock_owners_file_handler)

        with patch.object(check_run_handler, "get_branch_required_status_checks", new=AsyncMock(return_value=[])):
            checks = await check_run_handler.all_required_status_checks(pull_request=mock_pull_request)
            assert (SECURITY_SUSPICIOUS_PATHS_STR in checks) is expect_paths
            assert (SECURITY_COMMITTER_IDENTITY_STR in checks) is expect_identity

    def test_security_check_names_reserved_in_builtins(self) -> None:
        """Public security check names stay pinned and reserved in BUILTIN_CHECK_NAMES."""
        assert SECURITY_SUSPICIOUS_PATHS_STR == "security-suspicious-paths"
        assert SECURITY_COMMITTER_IDENTITY_STR == "security-committer-identity"
        assert SECURITY_SUSPICIOUS_PATHS_STR in BUILTIN_CHECK_NAMES
        assert SECURITY_COMMITTER_IDENTITY_STR in BUILTIN_CHECK_NAMES


class TestSecurityOverrideCommand:
    """Tests for /security-override authority boundaries and cancel behavior."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("user", "is_maintainer", "is_root_approver", "direct_maintainers", "expect_allowed"),
        [
            ("org-admin-user", True, False, ["org-admin-user"], True),
            ("approver1", False, True, [], True),
            ("org-owner", True, False, [], True),  # Regression #1277: org owner not in direct collaborators
            ("subdir-approver", False, False, [], False),
            ("random-user", False, False, [], False),
        ],
    )
    async def test_security_override_authority(
        self,
        mock_github_webhook: Mock,
        mock_pull_request: Mock,
        user: str,
        is_maintainer: bool,
        is_root_approver: bool,
        direct_maintainers: list[str],
        expect_allowed: bool,
    ) -> None:
        mock_github_webhook.hook_data = {"action": "created"}
        mock_owners = Mock()
        mock_owners.get_all_repository_maintainers = AsyncMock(return_value=direct_maintainers)
        mock_owners.is_user_repository_maintainer = AsyncMock(return_value=is_maintainer)
        mock_owners.is_root_approver = AsyncMock(return_value=is_root_approver)
        mock_owners.all_repository_approvers = ["subdir-approver"]
        mock_owners.is_user_valid_to_run_commands = AsyncMock(return_value=True)

        handler = IssueCommentHandler(mock_github_webhook, mock_owners)

        with (
            patch.object(handler.check_run_handler, "set_check_success", new=AsyncMock()) as mock_success,
            patch.object(handler, "create_comment_reaction", new=AsyncMock()),
            patch("webhook_server.libs.handlers.issue_comment_handler.github_api_call", new=AsyncMock()) as mock_api,
        ):
            await handler.user_commands(
                pull_request=mock_pull_request,
                command=COMMAND_SECURITY_OVERRIDE_STR,
                reviewed_user=user,
                issue_comment_id=1,
                is_draft=False,
            )

            mock_owners.is_user_repository_maintainer.assert_awaited_once_with(user)
            if expect_allowed:
                assert [c.kwargs["name"] for c in mock_success.call_args_list] == [
                    SECURITY_SUSPICIOUS_PATHS_STR,
                    SECURITY_COMMITTER_IDENTITY_STR,
                ]
                assert not any("Only maintainers can use" in str(c) for c in mock_api.call_args_list)
            else:
                mock_success.assert_not_awaited()
                bodies = [c.kwargs.get("body") for c in mock_api.call_args_list]
                assert "Only maintainers can use `/security-override`" in bodies

    @pytest.mark.asyncio
    async def test_security_override_root_approver_at_prefixed_owners_entry(
        self, mock_github_webhook: Mock, mock_pull_request: Mock
    ) -> None:
        """A hand-written `@MyAkove` OWNERS entry authorizes `myakove` via real is_root_approver."""
        mock_github_webhook.hook_data = {"action": "created"}
        owners = OwnersFileHandler(mock_github_webhook)
        owners.changed_files = ["file1.py"]
        owners.all_repository_approvers_and_reviewers = {".": {"approvers": ["@MyAkove"], "reviewers": []}}
        handler = IssueCommentHandler(mock_github_webhook, owners)

        with (
            patch.object(owners, "is_user_repository_maintainer", new=AsyncMock(return_value=False)),
            patch.object(owners, "is_user_valid_to_run_commands", new=AsyncMock(return_value=True)),
            patch.object(handler.check_run_handler, "set_check_success", new=AsyncMock()) as mock_success,
            patch.object(handler, "create_comment_reaction", new=AsyncMock()),
            patch("webhook_server.libs.handlers.issue_comment_handler.github_api_call", new=AsyncMock()) as mock_api,
        ):
            await handler.user_commands(
                pull_request=mock_pull_request,
                command=COMMAND_SECURITY_OVERRIDE_STR,
                reviewed_user="myakove",
                issue_comment_id=1,
                is_draft=False,
            )

            assert [c.kwargs["name"] for c in mock_success.call_args_list] == [
                SECURITY_SUSPICIOUS_PATHS_STR,
                SECURITY_COMMITTER_IDENTITY_STR,
            ]
            assert not any("Only maintainers can use" in str(c) for c in mock_api.call_args_list)

    @pytest.mark.asyncio
    async def test_security_override_cancel(self, mock_github_webhook: Mock, mock_pull_request: Mock) -> None:
        """/security-override cancel re-runs both security checks."""
        mock_github_webhook.hook_data = {"action": "created"}
        mock_owners = Mock()
        mock_owners.is_user_repository_maintainer = AsyncMock(return_value=True)
        mock_owners.is_root_approver = AsyncMock(return_value=False)
        mock_owners.is_user_valid_to_run_commands = AsyncMock(return_value=True)
        handler = IssueCommentHandler(mock_github_webhook, mock_owners)

        with (
            patch.object(handler.runner_handler, "run_security_suspicious_paths", new=AsyncMock()) as mock_run_paths,
            patch.object(
                handler.runner_handler, "run_security_committer_identity", new=AsyncMock()
            ) as mock_run_identity,
            patch.object(handler, "create_comment_reaction", new=AsyncMock()),
            patch("webhook_server.libs.handlers.issue_comment_handler.github_api_call", new=AsyncMock()),
        ):
            await handler.user_commands(
                pull_request=mock_pull_request,
                command=f"{COMMAND_SECURITY_OVERRIDE_STR} cancel",
                reviewed_user="org-admin-user",
                issue_comment_id=1,
                is_draft=False,
            )

            mock_run_paths.assert_awaited_once()
            mock_run_identity.assert_awaited_once()
