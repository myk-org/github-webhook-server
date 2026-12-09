"""Tests for webhook_server.utils.github_repository_settings and github_repository_and_webhook_settings."""

from concurrent.futures import Future
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest
import yaml
from github.GithubException import GithubException, UnknownObjectException
from requests.exceptions import ReadTimeout

from webhook_server.libs.config import Config
from webhook_server.utils.constants import (
    BUILD_CONTAINER_STR,
    CONVENTIONAL_TITLE_STR,
    FAILURE_STR,
    IN_PROGRESS_STR,
    PRE_COMMIT_STR,
    PYTHON_MODULE_INSTALL_STR,
    QUEUED_STR,
    SECURITY_COMMITTER_IDENTITY_STR,
    SECURITY_SUSPICIOUS_PATHS_STR,
    STARTUP_RECOVERED_EXTERNAL_ID,
    TOX_STR,
    VERIFIED_LABEL_STR,
)
from webhook_server.utils.github_repository_and_webhook_settings import (
    get_repository_api,
    repository_and_webhook_settings,
)
from webhook_server.utils.github_repository_settings import (
    InterruptedCheckRun,
    InterruptedPullRequest,
    _completed_run_sort_key,
    _get_github_repo_api,
    collect_interrupted_check_runs,
    collect_repository_interrupted_check_runs,
    get_branch_sampler,
    get_repo_branch_protection_rules,
    get_repository_github_app_api,
    get_repository_github_app_token,
    get_required_status_checks,
    get_security_status_checks,
    get_user_configures_status_checks,
    set_branch_protection,
    set_repositories_settings,
    set_repository,
    set_repository_labels,
    set_repository_settings,
)
from webhook_server.utils.helpers import TokenProbe

_SCAN_DEFAULT: Any = object()
_EARLIER_COMPLETED: datetime = datetime(2024, 5, 1, 12, 0, tzinfo=UTC)
_LATER_COMPLETED_AWARE: datetime = datetime(2024, 5, 2, 12, 0, tzinfo=UTC)
_LATER_COMPLETED_NAIVE: datetime = datetime(2024, 5, 2, 12, 0)


def _make_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    """Build a real Config rooted in tmp_path."""
    monkeypatch.setenv("WEBHOOK_SERVER_DATA_DIR", str(tmp_path))
    (tmp_path / "config.yaml").write_text(yaml.dump({"repositories": {"test-repo": {"name": "org/test-repo"}}}))
    return Config(repository="test-repo")


def _config(security_checks: dict[str, Any] | None = None) -> Mock:
    """Return a Config mock whose security-checks value is `security_checks`."""
    config = Mock()
    config.get_value.side_effect = lambda value, return_on_none, extra_dict=None: (
        security_checks if value == "security-checks" else return_on_none
    )
    config.repository_local_data.return_value = {}
    return config


def _public_repo_mock() -> Mock:
    repo = Mock()
    repo.name = "test-repo"
    repo.private = False
    repo.url = "https://api.github.com/repos/test/repo"
    return repo


def _repo_config_mock(values: dict[str, Any] | None = None) -> Mock:
    cfg = values if values is not None else {"protected-branches": {"main": {}}, "default-status-checks": []}
    mock_config = Mock()
    mock_config.get_value.side_effect = lambda value, return_on_none, extra_dict=None: cfg.get(value, return_on_none)
    mock_config.repository_local_data.return_value = {}
    return mock_config


class _FakeConfig:
    """Minimal Config stand-in resolving values like the real Config.get_value."""

    def __init__(self, repository_data: dict[str, Any], local_data: dict[str, Any]) -> None:
        self.repository_data: dict[str, Any] = repository_data
        self.root_data: dict[str, Any] = {}
        self._local_data: dict[str, Any] = local_data
        self.local_data_calls: list[str] = []

    def repository_local_data(
        self, github_api: Any, repository_full_name: str, *, raise_on_error: bool = False
    ) -> dict[str, Any]:
        self.local_data_calls.append(repository_full_name)
        return self._local_data

    def get_value(self, value: str, return_on_none: Any = None, extra_dict: dict[str, Any] | None = None) -> Any:
        for scope in (extra_dict, self.repository_data, self.root_data):
            if scope and value in scope:
                return scope[value]
        return return_on_none


class TestRepositoryLocalData:
    """A missing repo-local file is not an error; a failed read depends on raise_on_error."""

    def test_missing_file_returns_empty_dict(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mock_logger: Mock
    ) -> None:
        config = _make_config(tmp_path, monkeypatch)
        repo = Mock()
        repo.get_contents.side_effect = UnknownObjectException(404, "Not Found", None)
        github_api = Mock()
        github_api.get_repo.return_value = repo

        assert config.repository_local_data(github_api, "org/test-repo") == {}
        assert config.repository_local_data(github_api, "org/test-repo", raise_on_error=True) == {}

    @pytest.mark.parametrize("raise_on_error", [False, True], ids=["lenient-default", "strict-startup"])
    def test_transient_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mock_logger: Mock, raise_on_error: bool
    ) -> None:
        config = _make_config(tmp_path, monkeypatch)
        github_api = Mock()
        github_api.get_repo.side_effect = GithubException(502, "Bad Gateway", None)

        if raise_on_error:
            with pytest.raises(GithubException):
                config.repository_local_data(github_api, "org/test-repo", raise_on_error=True)
        else:
            assert config.repository_local_data(github_api, "org/test-repo") == {}


class TestRepositoryHelpers:
    """Tests for _get_github_repo_api, get_branch_sampler, and set_branch_protection."""

    @pytest.mark.parametrize("found", [True, False], ids=["found", "not-found"])
    @patch("webhook_server.utils.github_repository_settings.LOGGER")
    def test_get_github_repo_api(self, mock_logger: Mock, found: bool) -> None:
        mock_github_api = Mock()
        mock_repo = Mock()
        if found:
            mock_github_api.get_repo.return_value = mock_repo
        else:
            mock_github_api.get_repo.side_effect = UnknownObjectException(404, "Not found")

        result = _get_github_repo_api(mock_github_api, "test/repo")

        if found:
            assert result == mock_repo
            mock_logger.error.assert_not_called()
        else:
            assert result is None
            mock_logger.error.assert_called_once_with("Failed to get GitHub API for repository test/repo")

    def test_get_branch_sampler(self) -> None:
        mock_repo = Mock()
        mock_branch = Mock()
        mock_repo.get_branch.return_value = mock_branch

        assert get_branch_sampler(mock_repo, "main") == mock_branch
        mock_repo.get_branch.assert_called_once_with(branch="main")

    @patch("webhook_server.utils.github_repository_settings.LOGGER")
    def test_set_branch_protection_success(self, mock_logger: Mock) -> None:
        mock_branch = Mock()
        mock_repository = Mock()
        mock_repository.name = "test-repo"

        result = set_branch_protection(
            branch=mock_branch,
            repository=mock_repository,
            required_status_checks=["tox", "verified"],
            strict=True,
            require_code_owner_reviews=False,
            dismiss_stale_reviews=True,
            required_approving_review_count=1,
            required_linear_history=True,
            required_conversation_resolution=True,
            api_user="test-user",
        )

        assert result is True
        mock_branch.edit_protection.assert_called_once()
        mock_logger.info.assert_called_once()


class TestSetRepositorySettings:
    """Test suite for set_repository_settings function."""

    @pytest.mark.parametrize(
        ("code_scanning_state", "expected_calls"),
        [
            pytest.param("configured", 3, id="configured-disables-it"),
            pytest.param("not-configured", 2, id="already-not-configured-skips-patch"),
        ],
    )
    @patch("webhook_server.utils.github_repository_settings.LOGGER")
    def test_set_repository_settings_public_repo(
        self, mock_logger: Mock, code_scanning_state: str, expected_calls: int
    ) -> None:
        mock_repository = _public_repo_mock()
        responses: list[tuple[dict[str, Any], dict[str, Any]]] = [({}, {"state": code_scanning_state})]
        if code_scanning_state == "configured":
            responses.append(({}, {}))  # PATCH code-scanning default setup
        responses.append(({}, {}))  # PATCH security_and_analysis
        mock_repository._requester.requestJsonAndCheck.side_effect = responses

        set_repository_settings(mock_repository, "test-user")

        mock_repository.edit.assert_called_once_with(
            delete_branch_on_merge=True, allow_auto_merge=True, allow_update_branch=True
        )
        calls = mock_repository._requester.requestJsonAndCheck.call_args_list
        assert len(calls) == expected_calls
        assert calls[0].args == ("GET", f"{mock_repository.url}/code-scanning/default-setup")
        if code_scanning_state == "configured":
            assert calls[1].args == ("PATCH", f"{mock_repository.url}/code-scanning/default-setup")
            assert calls[1].kwargs == {"input": {"state": "not-configured"}}
        assert calls[-1].args == ("PATCH", mock_repository.url)
        assert "security_and_analysis" in calls[-1].kwargs["input"]
        mock_logger.warning.assert_not_called()

    @patch("webhook_server.utils.github_repository_settings.LOGGER")
    def test_set_repository_settings_private_repo(self, mock_logger: Mock) -> None:
        mock_repository = Mock()
        mock_repository.name = "test-repo"
        mock_repository.private = True

        set_repository_settings(mock_repository, "test-user")

        mock_repository.edit.assert_called_once()
        mock_repository._requester.requestJsonAndCheck.assert_not_called()
        mock_logger.warning.assert_called_once()

    @pytest.mark.parametrize("target", ["edit", "code-scanning-get"])
    @patch("webhook_server.utils.github_retry.time.sleep")
    @patch("webhook_server.utils.github_repository_settings.LOGGER")
    def test_set_repository_settings_retries_transient_500(
        self, mock_logger: Mock, mock_sleep: Mock, target: str
    ) -> None:
        mock_repository = _public_repo_mock()
        err_500 = GithubException(500, "Internal Server Error", None)
        if target == "edit":
            mock_repository.private = True
            mock_repository.edit.side_effect = [err_500, None]
        else:
            mock_repository._requester.requestJsonAndCheck.side_effect = [
                err_500,
                ({}, {"state": "not-configured"}),
                ({}, {}),
            ]

        set_repository_settings(mock_repository, "test-user")

        mock_sleep.assert_called_once_with(2)
        if target == "edit":
            assert mock_repository.edit.call_count == 2
        else:
            calls = mock_repository._requester.requestJsonAndCheck.call_args_list
            assert [c.args[0] for c in calls] == ["GET", "GET", "PATCH"]
            assert calls[2].args == ("PATCH", mock_repository.url)

    @pytest.mark.parametrize("status", [403, 404, 500])
    @patch("webhook_server.utils.github_retry.time.sleep")
    @patch("webhook_server.utils.github_repository_settings.LOGGER")
    def test_set_repository_settings_code_scanning_get_failure_skips_patch(
        self, mock_logger: Mock, mock_sleep: Mock, status: int
    ) -> None:
        mock_repository = _public_repo_mock()
        exc = GithubException(status, {"message": "code-scanning unavailable"}, None)

        def _request_json(method: str, url: str, **kwargs: Any) -> tuple[dict[str, Any], dict[str, Any]]:
            if method == "GET":
                raise exc
            return {}, {}

        mock_repository._requester.requestJsonAndCheck.side_effect = _request_json

        set_repository_settings(mock_repository, "test-user")

        calls = mock_repository._requester.requestJsonAndCheck.call_args_list
        assert [c.args for c in calls if c.args[0] == "PATCH"] == [("PATCH", mock_repository.url)]
        warnings = " ".join(str(c) for c in mock_logger.warning.call_args_list)
        assert "Failed to read code-scanning default setup" in warnings
        assert f"HTTP {status}" in warnings
        assert "code-scanning unavailable" in warnings
        assert "Failed to update security_and_analysis" not in warnings

    @patch("webhook_server.utils.github_retry.time.sleep")
    @patch("webhook_server.utils.github_repository_settings.LOGGER")
    def test_set_repository_settings_multiline_error_body_stays_single_line(
        self, mock_logger: Mock, mock_sleep: Mock
    ) -> None:
        mock_repository = _public_repo_mock()

        def _request_json(method: str, url: str, **kwargs: Any) -> tuple[dict[str, Any], dict[str, Any]]:
            if method == "GET":
                return {}, {"state": "configured"}
            raise ReadTimeout("line1\nline2")

        mock_repository._requester.requestJsonAndCheck.side_effect = _request_json

        set_repository_settings(mock_repository, "test-user")

        warnings = [
            str(call.args[0]) for call in mock_logger.warning.call_args_list if "Failed to" in str(call.args[0])
        ]
        assert warnings
        for warning in warnings:
            assert "\n" not in warning
            assert "\r" not in warning
        joined = " ".join(warnings)
        assert "ReadTimeout" in joined
        assert "line1\\nline2" in joined


class TestGetRequiredStatusChecks:
    """Test suite for get_required_status_checks and get_security_status_checks."""

    @pytest.mark.parametrize(
        ("data", "defaults", "has_pre_commit_file", "expected_present", "expected_absent"),
        [
            pytest.param({}, ["basic-check"], False, ["basic-check", "verified"], ["pre-commit.ci - pr"], id="basic"),
            pytest.param({"tox": True}, [], False, ["tox", "verified"], [], id="tox"),
            pytest.param({"container": True}, [], False, [BUILD_CONTAINER_STR], [], id="container"),
            pytest.param({"pypi": True}, [], False, [PYTHON_MODULE_INSTALL_STR], [], id="pypi"),
            pytest.param({"pre-commit": True}, [], False, [PRE_COMMIT_STR], [], id="pre-commit"),
            pytest.param({CONVENTIONAL_TITLE_STR: True}, [], False, [CONVENTIONAL_TITLE_STR], [], id="conv-title"),
            pytest.param({}, [], True, ["pre-commit.ci - pr"], [], id="pre-commit-config-file"),
            pytest.param({"verified-job": False}, [], False, [], ["verified"], id="verified-disabled"),
        ],
    )
    def test_required_status_checks_by_feature(
        self,
        data: dict[str, Any],
        defaults: list[str],
        has_pre_commit_file: bool,
        expected_present: list[str],
        expected_absent: list[str],
    ) -> None:
        mock_repo = Mock()
        if has_pre_commit_file:
            mock_repo.get_contents.return_value = Mock()
        else:
            mock_repo.get_contents.side_effect = UnknownObjectException(status=404, data={}, headers={})

        result = get_required_status_checks(mock_repo, data, defaults, [], config=_config())

        for check in expected_present:
            assert result.count(check) == 1
        for check in expected_absent:
            assert check not in result

    def test_required_status_checks_exclusions_keep_security_checks(self) -> None:
        """exclude-runs drops ordinary checks but never security checks."""
        mock_repo = Mock()
        mock_repo.get_contents.side_effect = UnknownObjectException(status=404, data={}, headers={})

        result = get_required_status_checks(
            mock_repo,
            {"tox": True},
            [TOX_STR, "verified"],
            [SECURITY_SUSPICIOUS_PATHS_STR, SECURITY_COMMITTER_IDENTITY_STR, TOX_STR],
            config=_config(),
        )

        assert TOX_STR not in result
        assert "verified" in result
        assert SECURITY_SUSPICIOUS_PATHS_STR in result
        assert SECURITY_COMMITTER_IDENTITY_STR in result

    @pytest.mark.parametrize(
        ("security_checks", "expect_suspicious", "expect_committer"),
        [
            pytest.param(None, True, True, id="default"),
            pytest.param({"mandatory": True}, True, True, id="mandatory-true"),
            pytest.param({"mandatory": False}, False, False, id="mandatory-false"),
            pytest.param({"suspicious-paths": []}, False, True, id="empty-suspicious-paths"),
            pytest.param({"suspicious-paths": [""]}, False, True, id="single-blank-path"),
            pytest.param({"suspicious-paths": ["  ", ""]}, False, True, id="blank-only-paths"),
            pytest.param({"suspicious-paths": ["  ", "x/"]}, True, True, id="blank-mixed-with-path"),
            pytest.param({"committer-identity-check": False}, True, False, id="committer-disabled"),
        ],
    )
    def test_required_status_checks_security_config(
        self, security_checks: dict[str, Any] | None, expect_suspicious: bool, expect_committer: bool
    ) -> None:
        mock_repo = Mock()
        mock_repo.get_contents.side_effect = UnknownObjectException(status=404, data={}, headers={})

        result = get_required_status_checks(mock_repo, {"name": "owner/repo"}, [], [], config=_config(security_checks))

        assert (SECURITY_SUSPICIOUS_PATHS_STR in result) is expect_suspicious
        assert (SECURITY_COMMITTER_IDENTITY_STR in result) is expect_committer

    @patch("webhook_server.utils.github_repository_settings.LOGGER")
    def test_required_status_checks_security_malformed_warns_and_falls_back(self, mock_logger: Mock) -> None:
        mock_repo = Mock()
        mock_repo.get_contents.side_effect = UnknownObjectException(status=404, data={}, headers={})

        result = get_required_status_checks(
            mock_repo, {}, [], [], config=_config({"mandatory": "yes", "committer-identity-check": "no"})
        )

        assert SECURITY_SUSPICIOUS_PATHS_STR in result
        assert SECURITY_COMMITTER_IDENTITY_STR in result
        assert mock_logger.warning.call_count == 2

    @patch("webhook_server.utils.github_repository_settings.LOGGER")
    def test_get_security_status_checks_takes_repository_name_string(self, mock_logger: Mock) -> None:
        """The helper takes a plain repository name, so warnings never touch a PyGithub Repository."""
        result = get_security_status_checks(repository_full_name="owner/repo", config=_config({"mandatory": "yes"}))

        assert result == [SECURITY_SUSPICIOUS_PATHS_STR, SECURITY_COMMITTER_IDENTITY_STR]
        warnings = " ".join(str(call) for call in mock_logger.warning.call_args_list)
        assert "owner/repo: security-checks.mandatory must be boolean" in warnings


_EXPECTED_DEFAULT_BRANCH_PROTECTION: dict[str, Any] = {
    "strict": True,
    "require_code_owner_reviews": False,
    "dismiss_stale_reviews": True,
    "required_approving_review_count": 0,
    "required_linear_history": True,
    "required_conversation_resolution": True,
}


class TestUserChecksLabelsAndBranchProtectionRules:
    """Tests for get_user_configures_status_checks, set_repository_labels, and get_repo_branch_protection_rules."""

    @pytest.mark.parametrize(
        ("status_checks", "expected_include", "expected_exclude"),
        [
            pytest.param(
                {"include-runs": ["custom-check1", "custom-check2"], "exclude-runs": ["exclude-check1"]},
                ["custom-check1", "custom-check2"],
                ["exclude-check1"],
                id="with-data",
            ),
            pytest.param({}, [], [], id="empty"),
        ],
    )
    def test_get_user_configures_status_checks(
        self, status_checks: dict[str, Any], expected_include: list[str], expected_exclude: list[str]
    ) -> None:
        include_checks, exclude_checks = get_user_configures_status_checks(status_checks)
        assert include_checks == expected_include
        assert exclude_checks == expected_exclude

    @pytest.mark.parametrize(
        ("existing_color", "expect_create", "expect_edit"),
        [
            pytest.param(None, 2, False, id="new-labels"),
            pytest.param("#d73a4a", 0, False, id="existing-same-color"),
            pytest.param("#old-color", 0, True, id="existing-different-color"),
        ],
    )
    @patch("webhook_server.utils.github_repository_settings.STATIC_LABELS_DICT")
    @patch("webhook_server.utils.github_repository_settings.LOGGER")
    def test_set_repository_labels(
        self,
        mock_logger: Mock,
        mock_static_labels: Mock,
        existing_color: str | None,
        expect_create: int,
        expect_edit: bool,
    ) -> None:
        mock_repository = Mock()
        mock_repository.name = "test-repo"
        mock_repository.create_label = Mock()
        if existing_color is None:
            mock_static_labels.items.return_value = [("bug", "#d73a4a"), ("enhancement", "#a2eeef")]
            mock_repository.get_labels.return_value = []
            mock_label = None
        else:
            mock_static_labels.items.return_value = [("bug", "#d73a4a")]
            mock_label = Mock(color=existing_color, edit=Mock())
            mock_label.name = "bug"
            mock_repository.get_labels.return_value = [mock_label]

        result = set_repository_labels(mock_repository, "test-user")

        assert "Setting repository labels is done" in result
        assert mock_repository.create_label.call_count == expect_create
        if mock_label is not None:
            if expect_edit:
                mock_label.edit.assert_called_once_with(name="bug", color="#d73a4a")
            else:
                mock_label.edit.assert_not_called()

    @pytest.mark.parametrize(
        ("global_bp", "repo_bp", "expected"),
        [
            pytest.param(None, None, _EXPECTED_DEFAULT_BRANCH_PROTECTION, id="defaults"),
            pytest.param(
                {"strict": False},
                None,
                {**_EXPECTED_DEFAULT_BRANCH_PROTECTION, "strict": False},
                id="global-only",
            ),
            pytest.param(
                {"strict": False, "required_approving_review_count": 2},
                {"strict": True, "required_approving_review_count": 1},
                {**_EXPECTED_DEFAULT_BRANCH_PROTECTION, "strict": True, "required_approving_review_count": 1},
                id="repo-overrides-global",
            ),
        ],
    )
    def test_get_repo_branch_protection_rules(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        global_bp: dict[str, Any] | None,
        repo_bp: dict[str, Any] | None,
        expected: dict[str, Any],
    ) -> None:
        monkeypatch.setenv("WEBHOOK_SERVER_DATA_DIR", str(tmp_path))
        repo_cfg: dict[str, Any] = {"name": "org/test-repo"}
        if repo_bp is not None:
            repo_cfg["branch-protection"] = repo_bp
        root_cfg: dict[str, Any] = {"repositories": {"test-repo": repo_cfg}}
        if global_bp is not None:
            root_cfg["branch-protection"] = global_bp
        (tmp_path / "config.yaml").write_text(yaml.dump(root_cfg))

        config = Config(repository="test-repo")
        assert get_repo_branch_protection_rules(config) == expected


class TestSetRepositoriesSettings:
    """Test suite for set_repositories_settings function."""

    @pytest.mark.parametrize("with_docker", [True, False], ids=["with-docker", "without-docker"])
    @patch("webhook_server.utils.github_repository_settings.run_command")
    @patch("webhook_server.utils.github_repository_settings.get_future_results")
    @patch("webhook_server.utils.github_repository_settings.ThreadPoolExecutor")
    @patch("webhook_server.utils.github_repository_settings.LOGGER")
    @pytest.mark.asyncio
    async def test_set_repositories_settings(
        self,
        mock_logger: Mock,
        mock_thread_pool: Mock,
        mock_get_futures: Mock,
        mock_run_command: AsyncMock,
        with_docker: bool,
    ) -> None:
        root_data: dict[str, Any] = {"repositories": {"repo1": {"name": "owner/repo1"}}}
        if with_docker:
            root_data["docker"] = {"username": "test-user", "password": "test-pass"}  # pragma: allowlist secret
        mock_config = Mock(root_data=root_data)

        mock_executor = Mock()
        mock_thread_pool.return_value.__enter__.return_value = mock_executor
        mock_executor.submit.return_value = Mock(spec=Future)

        await set_repositories_settings(mock_config, {"repo1": {"api": Mock(), "user": "test-user"}})

        if with_docker:
            mock_run_command.assert_called_once()
        else:
            mock_run_command.assert_not_called()
        mock_executor.submit.assert_called_once()
        mock_get_futures.assert_called_once()


class TestSetRepository:
    """Test suite for set_repository function."""

    @patch("webhook_server.utils.github_repository_settings.set_repository_labels")
    @patch("webhook_server.utils.github_repository_settings.set_repository_settings")
    @patch("webhook_server.utils.github_repository_settings.get_branch_sampler")
    @patch("webhook_server.utils.github_repository_settings.set_branch_protection")
    @patch("webhook_server.utils.github_repository_settings.get_required_status_checks")
    @patch("webhook_server.utils.github_repository_settings.get_user_configures_status_checks")
    @patch("webhook_server.utils.github_repository_settings._get_github_repo_api")
    @patch("webhook_server.utils.github_repository_settings.LOGGER")
    def test_set_repository_success_public(
        self,
        mock_logger: Mock,
        mock_get_repo: Mock,
        mock_get_user_checks: Mock,
        mock_get_required_checks: Mock,
        mock_set_branch_protection: Mock,
        mock_get_branch: Mock,
        mock_set_repo_settings: Mock,
        mock_set_repo_labels: Mock,
    ) -> None:
        mock_repo = _public_repo_mock()
        mock_get_repo.return_value = mock_repo
        mock_get_branch.return_value = Mock()
        mock_get_user_checks.return_value = ([], [])
        mock_get_required_checks.return_value = ["tox", "verified"]

        result = set_repository(
            repository_name="test-repo",
            data={"name": "owner/test-repo"},
            apis_dict={"test-repo": {"api": Mock(), "user": "test-user"}},
            branch_protection={"strict": True},
            config=_repo_config_mock(),
        )

        assert result[0] is True
        assert "Setting repository settings is done" in result[1]
        assert result[2] == mock_logger.info
        mock_set_repo_labels.assert_called_once()
        mock_set_repo_settings.assert_called_once()
        mock_get_branch.assert_called_once_with(repo=mock_repo, branch_name="main")
        mock_set_branch_protection.assert_called_once()

    @pytest.mark.parametrize(
        ("security_checks", "include_runs", "expected"),
        [
            ({}, ["custom-check"], [SECURITY_SUSPICIOUS_PATHS_STR, SECURITY_COMMITTER_IDENTITY_STR]),
            ({}, [SECURITY_COMMITTER_IDENTITY_STR, "custom-check"], [SECURITY_COMMITTER_IDENTITY_STR]),
            ({"mandatory": False}, ["custom-check"], []),
        ],
        ids=["security-checks-added", "no-duplicates", "not-mandatory"],
    )
    @patch("webhook_server.utils.github_repository_settings.set_repository_labels")
    @patch("webhook_server.utils.github_repository_settings.set_repository_settings")
    @patch("webhook_server.utils.github_repository_settings.get_branch_sampler")
    @patch("webhook_server.utils.github_repository_settings.set_branch_protection")
    @patch("webhook_server.utils.github_repository_settings.get_required_status_checks")
    @patch("webhook_server.utils.github_repository_settings._get_github_repo_api")
    @patch("webhook_server.utils.github_repository_settings.LOGGER")
    def test_set_repository_include_runs_with_security_checks(
        self,
        mock_logger: Mock,
        mock_get_repo: Mock,
        mock_get_required_checks: Mock,
        mock_set_branch_protection: Mock,
        mock_get_branch: Mock,
        mock_set_repo_settings: Mock,
        mock_set_repo_labels: Mock,
        security_checks: dict[str, Any],
        include_runs: list[str],
        expected: list[str],
    ) -> None:
        mock_get_repo.return_value = _public_repo_mock()
        mock_get_branch.return_value = Mock()
        mock_config = _repo_config_mock({
            "protected-branches": {"main": {"include-runs": include_runs}},
            "default-status-checks": [],
            "security-checks": security_checks,
        })

        result = set_repository(
            repository_name="test-repo",
            data={"name": "owner/test-repo"},
            apis_dict={"test-repo": {"api": Mock(), "user": "test-user"}},
            branch_protection={"strict": True},
            config=mock_config,
        )

        assert result[0] is True
        mock_get_required_checks.assert_not_called()
        contexts = mock_set_branch_protection.call_args.kwargs["required_status_checks"]
        assert contexts[: len(include_runs)] == include_runs
        assert [check for check in contexts if check in expected] == expected
        assert len(contexts) == len(set(contexts))

    @pytest.mark.parametrize(
        ("include_runs", "exclude_runs", "expected"),
        [
            (["a", "b"], ["b"], ["a", SECURITY_SUSPICIOUS_PATHS_STR, SECURITY_COMMITTER_IDENTITY_STR]),
            (
                [SECURITY_COMMITTER_IDENTITY_STR, "custom-check"],
                [SECURITY_COMMITTER_IDENTITY_STR],
                [SECURITY_COMMITTER_IDENTITY_STR, "custom-check", SECURITY_SUSPICIOUS_PATHS_STR],
            ),
        ],
        ids=["exclude-removes-include-entry", "exclude-does-not-remove-security-check"],
    )
    @patch("webhook_server.utils.github_repository_settings.set_repository_labels")
    @patch("webhook_server.utils.github_repository_settings.set_repository_settings")
    @patch("webhook_server.utils.github_repository_settings.get_branch_sampler")
    @patch("webhook_server.utils.github_repository_settings.set_branch_protection")
    @patch("webhook_server.utils.github_repository_settings.get_required_status_checks")
    @patch("webhook_server.utils.github_repository_settings._get_github_repo_api")
    @patch("webhook_server.utils.github_repository_settings.LOGGER")
    def test_set_repository_include_runs_applies_exclude_runs(
        self,
        mock_logger: Mock,
        mock_get_repo: Mock,
        mock_get_required_checks: Mock,
        mock_set_branch_protection: Mock,
        mock_get_branch: Mock,
        mock_set_repo_settings: Mock,
        mock_set_repo_labels: Mock,
        include_runs: list[str],
        exclude_runs: list[str],
        expected: list[str],
    ) -> None:
        mock_get_repo.return_value = _public_repo_mock()
        mock_get_branch.return_value = Mock()
        mock_config = _repo_config_mock({
            "protected-branches": {"main": {"include-runs": include_runs, "exclude-runs": exclude_runs}},
            "default-status-checks": [],
            "security-checks": {},
        })

        result = set_repository(
            repository_name="test-repo",
            data={"name": "owner/test-repo"},
            apis_dict={"test-repo": {"api": Mock(), "user": "test-user"}},
            branch_protection={"strict": True},
            config=mock_config,
        )

        assert result[0] is True
        mock_get_required_checks.assert_not_called()
        assert mock_set_branch_protection.call_args.kwargs["required_status_checks"] == expected

    @pytest.mark.parametrize(
        ("api", "repo_return", "expected_msg", "log_level"),
        [
            pytest.param(None, None, "Failed to get github api", "error", id="no-github-api"),
            pytest.param(Mock(), None, "Failed to get repository", "error", id="repo-not-found"),
            pytest.param(Mock(), Mock(private=True), "Repository is private", "warning", id="private-repo"),
        ],
    )
    @patch("webhook_server.utils.github_repository_settings.set_repository_labels")
    @patch("webhook_server.utils.github_repository_settings.set_repository_settings")
    @patch("webhook_server.utils.github_repository_settings._get_github_repo_api")
    @patch("webhook_server.utils.github_repository_settings.LOGGER")
    def test_set_repository_early_exits(
        self,
        mock_logger: Mock,
        mock_get_repo: Mock,
        mock_set_repo_settings: Mock,
        mock_set_repo_labels: Mock,
        api: Mock | None,
        repo_return: Mock | None,
        expected_msg: str,
        log_level: str,
    ) -> None:
        mock_get_repo.return_value = repo_return
        mock_config = Mock()
        mock_config.get_value.return_value = {}

        result = set_repository(
            repository_name="test-repo",
            data={"name": "owner/test-repo"},
            apis_dict={"test-repo": {"api": api, "user": "test-user"}},
            branch_protection={},
            config=mock_config,
        )

        assert result[0] is False
        assert expected_msg in result[1]
        assert result[2] == getattr(mock_logger, log_level)
        if repo_return is not None and repo_return.private:
            mock_set_repo_labels.assert_called_once()
            mock_set_repo_settings.assert_called_once()

    @pytest.mark.parametrize(
        ("exc", "expected_substrings"),
        [
            pytest.param(
                GithubException(403, {"message": "Repository was archived so is read-only."}, None),
                ["HTTP 403", "Repository was archived so is read-only."],
                id="archived-403",
            ),
            pytest.param(RuntimeError("boom"), ["RuntimeError", "boom"], id="unexpected-runtime-error"),
            pytest.param(
                GithubException(500, {"data": "<html>500 Internal Server Error</html>"}, None),
                ["HTTP 500", "<html>500 Internal Server Error</html>"],
                id="dict-data-html",
            ),
            pytest.param(
                GithubException(500, "<html>Bad Gateway</html>", None),
                ["HTTP 500", "<html>Bad Gateway</html>"],
                id="plain-string-body",
            ),
            pytest.param(GithubException(500, b"<html>502</html>", None), ["HTTP 500", "<html>502</html>"], id="bytes"),
            pytest.param(GithubException(500, None, None), ["HTTP 500", "(empty body)"], id="empty-body"),
            pytest.param(
                GithubException(500, {"data": "<html>\r\n<body>\n500 Internal Server Error\n</body>\n</html>"}, None),
                ["<html>\\r\\n<body>\\n500 Internal Server Error\\n</body>\\n</html>"],
                id="multiline-escaped",
            ),
        ],
    )
    @patch("webhook_server.utils.github_repository_settings.LOGGER")
    @patch("webhook_server.utils.github_repository_settings._get_github_repo_api")
    @patch("webhook_server.utils.github_repository_settings.set_repository_labels")
    @patch("webhook_server.utils.github_retry.time.sleep")
    def test_set_repository_edit_errors_report_repo_and_reason(
        self,
        mock_sleep: Mock,
        mock_set_repo_labels: Mock,
        mock_get_repo: Mock,
        mock_logger: Mock,
        exc: Exception,
        expected_substrings: list[str],
    ) -> None:
        mock_repo = _public_repo_mock()
        mock_repo.edit.side_effect = exc
        mock_get_repo.return_value = mock_repo

        result = set_repository(
            repository_name="test-repo",
            data={"name": "myk-org/test-repo"},
            apis_dict={"test-repo": {"api": Mock(), "user": "test-user"}},
            branch_protection={},
            config=_config(),
        )

        assert result[0] is False
        assert "myk-org/test-repo" in result[1]
        assert "Failed to configure repository" in result[1]
        assert "Failed to set repository settings" not in result[1]
        assert "\n" not in result[1]
        assert "\r" not in result[1]
        for substring in expected_substrings:
            assert substring in result[1]
        mock_logger.exception.assert_called_once_with(result[1])
        mock_logger.error.assert_not_called()
        assert result[2] == mock_logger.debug

    @pytest.mark.parametrize("status", [403, 404, 500])
    @patch("webhook_server.utils.github_repository_settings.LOGGER")
    @patch("webhook_server.utils.github_repository_settings._get_github_repo_api")
    @patch("webhook_server.utils.github_repository_settings.set_branch_protection")
    @patch("webhook_server.utils.github_repository_settings.get_branch_sampler")
    @patch("webhook_server.utils.github_repository_settings.set_repository_labels")
    @patch("webhook_server.utils.github_retry.time.sleep")
    def test_set_repository_security_patch_failures_do_not_block_branch_protection(
        self,
        mock_sleep: Mock,
        mock_set_repo_labels: Mock,
        mock_get_branch: Mock,
        mock_set_branch_protection: Mock,
        mock_get_repo: Mock,
        mock_logger: Mock,
        status: int,
    ) -> None:
        mock_repo = _public_repo_mock()
        mock_get_repo.return_value = mock_repo
        mock_get_branch.return_value = Mock()
        exc = GithubException(status, {"message": "security settings rejected"}, None)

        def _request_json(method: str, url: str, **kwargs: Any) -> tuple[dict[str, Any], dict[str, Any]]:
            if method == "GET":
                return {}, {"state": "configured"}
            raise exc

        mock_repo._requester.requestJsonAndCheck.side_effect = _request_json

        result = set_repository(
            repository_name="test-repo",
            data={"name": "owner/test-repo"},
            apis_dict={"test-repo": {"api": Mock(), "user": "test-user"}},
            branch_protection={"strict": True},
            config=_repo_config_mock(),
        )

        assert result[0] is True
        mock_set_branch_protection.assert_called_once()
        warnings = " ".join(str(c) for c in mock_logger.warning.call_args_list)
        assert "Failed to disable code-scanning default setup" in warnings
        assert "Failed to update security_and_analysis settings" in warnings
        assert f"HTTP {status}" in warnings

    @pytest.mark.parametrize("fail_code_scanning_get", [True, False], ids=["get-read-timeout", "patch-read-timeouts"])
    @patch("webhook_server.utils.github_repository_settings.LOGGER")
    @patch("webhook_server.utils.github_repository_settings._get_github_repo_api")
    @patch("webhook_server.utils.github_repository_settings.set_branch_protection")
    @patch("webhook_server.utils.github_repository_settings.get_branch_sampler")
    @patch("webhook_server.utils.github_repository_settings.set_repository_labels")
    @patch("webhook_server.utils.github_retry.time.sleep")
    def test_set_repository_read_timeout_on_security_calls_does_not_block_branch_protection(
        self,
        mock_sleep: Mock,
        mock_set_repo_labels: Mock,
        mock_get_branch: Mock,
        mock_set_branch_protection: Mock,
        mock_get_repo: Mock,
        mock_logger: Mock,
        fail_code_scanning_get: bool,
    ) -> None:
        mock_repo = _public_repo_mock()
        mock_get_repo.return_value = mock_repo
        mock_get_branch.return_value = Mock()

        def _request_json(method: str, url: str, **kwargs: Any) -> tuple[dict[str, Any], dict[str, Any]]:
            if method == "GET":
                if fail_code_scanning_get:
                    raise ReadTimeout("timed out")
                return {}, {"state": "configured"}
            raise ReadTimeout("timed out")

        mock_repo._requester.requestJsonAndCheck.side_effect = _request_json

        result = set_repository(
            repository_name="test-repo",
            data={"name": "owner/test-repo"},
            apis_dict={"test-repo": {"api": Mock(), "user": "test-user"}},
            branch_protection={"strict": True},
            config=_repo_config_mock(),
        )

        assert result[0] is True
        mock_set_branch_protection.assert_called_once()
        mock_logger.exception.assert_not_called()
        warnings = " ".join(str(c) for c in mock_logger.warning.call_args_list)
        assert "ReadTimeout" in warnings
        expected_cs_msg = (
            "Failed to read code-scanning default setup"
            if fail_code_scanning_get
            else "Failed to disable code-scanning default setup"
        )
        assert expected_cs_msg in warnings
        assert "Failed to update security_and_analysis settings" in warnings

    @pytest.mark.parametrize(
        ("local_security_checks", "expected"),
        [
            ({"mandatory": False}, []),
            ({"mandatory": True}, [SECURITY_SUSPICIOUS_PATHS_STR, SECURITY_COMMITTER_IDENTITY_STR]),
        ],
        ids=["repo-local-not-mandatory", "repo-local-mandatory"],
    )
    @patch("webhook_server.utils.github_repository_settings.set_repository_labels")
    @patch("webhook_server.utils.github_repository_settings.set_repository_settings")
    @patch("webhook_server.utils.github_repository_settings.get_branch_sampler")
    @patch("webhook_server.utils.github_repository_settings.set_branch_protection")
    @patch("webhook_server.utils.github_repository_settings._get_github_repo_api")
    @patch("webhook_server.utils.github_repository_settings.LOGGER")
    def test_set_repository_reads_repo_local_security_checks(
        self,
        mock_logger: Mock,
        mock_get_repo: Mock,
        mock_set_branch_protection: Mock,
        mock_get_branch: Mock,
        mock_set_repo_settings: Mock,
        mock_set_repo_labels: Mock,
        local_security_checks: dict[str, Any],
        expected: list[str],
    ) -> None:
        mock_get_repo.return_value = _public_repo_mock()
        mock_get_branch.return_value = Mock()
        config = _FakeConfig(
            repository_data={
                "protected-branches": {"main": {}},
                "default-status-checks": [],
                "security-checks": {"mandatory": True},
            },
            local_data={"security-checks": local_security_checks},
        )

        result = set_repository(
            repository_name="test-repo",
            data={"name": "owner/test-repo"},
            apis_dict={"test-repo": {"api": Mock(), "user": "test-user"}},
            branch_protection={"strict": True},
            config=config,  # type: ignore[arg-type]
        )

        assert result[0] is True
        assert config.local_data_calls == ["owner/test-repo"]
        contexts = mock_set_branch_protection.call_args.kwargs["required_status_checks"]
        assert [check for check in contexts if check in expected] == expected
        assert (SECURITY_SUSPICIOUS_PATHS_STR in contexts) is bool(expected)

    @pytest.mark.parametrize(
        ("local_exc", "log_method"),
        [
            pytest.param(GithubException(502, "Bad Gateway", None), "error", id="transient-github-error"),
            pytest.param(yaml.YAMLError("bad yaml"), "exception", id="invalid-yaml"),
        ],
    )
    @patch("webhook_server.utils.github_repository_settings.set_repository_labels")
    @patch("webhook_server.utils.github_repository_settings.set_repository_settings")
    @patch("webhook_server.utils.github_repository_settings.get_branch_sampler")
    @patch("webhook_server.utils.github_repository_settings.set_branch_protection")
    @patch("webhook_server.utils.github_repository_settings._get_github_repo_api")
    @patch("webhook_server.utils.github_repository_settings.LOGGER")
    def test_set_repository_repo_local_errors_skip_branch_protection(
        self,
        mock_logger: Mock,
        mock_get_repo: Mock,
        mock_set_branch_protection: Mock,
        mock_get_branch: Mock,
        mock_set_repo_settings: Mock,
        mock_set_repo_labels: Mock,
        local_exc: Exception,
        log_method: str,
    ) -> None:
        """Unreadable or invalid repo-local config skips branch protection without aborting startup."""
        mock_repo = _public_repo_mock()
        mock_get_repo.return_value = mock_repo
        mock_get_branch.return_value = Mock()

        config = _FakeConfig(
            repository_data={
                "protected-branches": {"main": {}},
                "default-status-checks": [],
                "security-checks": {"mandatory": False},
            },
            local_data={},
        )
        config.repository_local_data = Mock(side_effect=local_exc, __name__="repository_local_data")  # type: ignore[method-assign]

        result = set_repository(
            repository_name="test-repo",
            data={"name": "owner/test-repo"},
            apis_dict={"test-repo": {"api": Mock(), "user": "test-user"}},
            branch_protection={"strict": True},
            config=config,  # type: ignore[arg-type]
        )

        assert result[0] is True
        assert result[2] == mock_logger.info
        mock_set_branch_protection.assert_not_called()
        mock_get_branch.assert_not_called()
        mock_set_repo_labels.assert_called_once_with(repository=mock_repo, api_user="test-user")
        mock_set_repo_settings.assert_called_once_with(repository=mock_repo, api_user="test-user")
        assert config.repository_local_data.call_args.kwargs["raise_on_error"] is True
        log_mock = getattr(mock_logger, log_method)
        log_mock.assert_called_once()
        if log_method == "exception":
            assert "owner/test-repo" in log_mock.call_args.args[0]
            assert "skipping branch protection" in log_mock.call_args.args[0]


def _make_check_run(
    name: str,
    run_id: int,
    *,
    app_id: int = 12345,
    conclusion: str | None = None,
    completed_at: datetime | None = None,
    external_id: str | None = None,
    status: str = IN_PROGRESS_STR,
) -> Mock:
    """Return a mock check run owned by github app 12345, in_progress by default."""
    run = Mock()
    run.name = name
    run.id = run_id
    run.status = status
    run.conclusion = conclusion
    run.app = Mock(id=app_id)
    run.external_id = external_id
    run.completed_at = completed_at
    return run


class TestCollectInterruptedCheckRuns:
    """Startup scan marks interrupted in_progress check runs in place and returns PRs to recover."""

    @staticmethod
    def _scan(
        check_runs: list[Mock],
        *,
        config_app_id: Any = 12345,
        github_api: Any = _SCAN_DEFAULT,
        repository_app_api: Any = _SCAN_DEFAULT,
        head_sha: str = "abc123",
        pulls: list[Mock] | None = None,
        check_runs_error: Exception | None = None,
        app_repo_error: Exception | None = None,
        github_repo_error: Exception | None = None,
        scan_mocks: dict[str, Mock] | None = None,
    ) -> tuple[bool, str, Any, list[InterruptedPullRequest]]:
        """Wire one repository scan with mocked PRs whose head commit carries `check_runs`.

        ``None`` for `github_api` / `repository_app_api` emulates the failing/missing client;
        leaving them at :data:`_SCAN_DEFAULT` wires a working Mock. The single query returns
        `check_runs`. `scan_mocks` receives the app-repo mock for call-count assertions.
        """
        app_api = repository_app_api if repository_app_api is not _SCAN_DEFAULT else Mock()
        github_client = github_api if github_api is not _SCAN_DEFAULT else Mock()
        app_repo = Mock()
        commit = Mock()
        commit.get_check_runs = Mock(return_value=check_runs, side_effect=check_runs_error)

        if app_api is not None:
            app_api.get_repo = Mock(side_effect=app_repo_error, return_value=app_repo)
        app_repo.get_commit.return_value = commit
        github_repo = Mock()
        if github_client is not None:
            github_client.get_repo = Mock(side_effect=github_repo_error)
            github_client.get_repo.return_value = github_repo
        github_repo.get_pulls.return_value = pulls if pulls is not None else [Mock(number=123, head=Mock(sha=head_sha))]
        if scan_mocks is not None:
            scan_mocks["app_repo"] = app_repo

        with patch(
            "webhook_server.utils.github_repository_settings.get_repository_github_app_api",
            return_value=app_api,
        ):
            config_ = Mock()
            config_.get_value = Mock(return_value=config_app_id)
            result = collect_repository_interrupted_check_runs(
                config_=config_,
                data={"name": "owner/test-repo"},
                github_api=github_client,
                api_user="test-user",
            )
        assert github_repo.create_check_run.call_count == 0
        return result

    def test_collect_repository_interrupted_check_runs_recovers_in_place(self) -> None:
        """A server-owned in_progress run is queued for in-place recovery: no create and no edit during the scan."""
        check_run = _make_check_run("tox", 5)

        with patch("webhook_server.utils.github_repository_settings.LOGGER") as mock_logger:
            result = self._scan([check_run])

        assert result[0] is True
        assert result[3] == [
            InterruptedPullRequest(
                repository="owner/test-repo",
                pr_number=123,
                head_sha="abc123",
                checks=[InterruptedCheckRun(check_name="tox", check_run_id=5)],
            )
        ]
        # The scan never edits first-time runs: stamping with STARTUP_RECOVERED_EXTERNAL_ID happens later
        # in _recover_pull_request, after PR verification, so a pre-execution crash keeps the retry budget.
        check_run.edit.assert_not_called()
        assert mock_logger.warning.called

    @pytest.mark.parametrize(
        ("check_runs", "expected_checks"),
        [
            pytest.param(
                [_make_check_run("tox", 5), _make_check_run("build-container", 6)],
                [
                    InterruptedCheckRun(check_name="tox", check_run_id=5),
                    InterruptedCheckRun(check_name="build-container", check_run_id=6),
                ],
                id="all-server-owned",
            ),
            pytest.param([_make_check_run("tox", 5, app_id=999)], [], id="foreign-app"),
            pytest.param([_make_check_run(VERIFIED_LABEL_STR, 5)], [], id="verified-label"),
            pytest.param(
                [_make_check_run("tox", 1), _make_check_run("tox", 2)],
                [InterruptedCheckRun(check_name="tox", check_run_id=2)],
                id="duplicate-keeps-newest",
            ),
        ],
    )
    def test_collect_repository_interrupted_check_runs_selection(
        self,
        check_runs: list[Mock],
        expected_checks: list[InterruptedCheckRun],
    ) -> None:
        """Only the newest server-owned non-verified runs are recovered; older duplicates are cancelled."""
        result = self._scan(check_runs)

        assert result[0] is True
        recovered = [check for pr in result[3] for check in pr.checks]
        assert recovered == expected_checks
        recovered_names = {check.check_name for check in recovered}
        for run in check_runs:
            if run.name in recovered_names and all(check.check_run_id != run.id for check in recovered):
                cancelled_kwargs = run.edit.call_args.kwargs
                assert cancelled_kwargs["status"] == "completed"
                assert cancelled_kwargs["conclusion"] == "cancelled"
                assert cancelled_kwargs["output"]["title"] == f"{run.name} superseded"
            else:
                # Recovered, foreign-app and verified runs are never edited during the scan (Qodo #1):
                # the one-retry stamp is applied only later, in _recover_pull_request.
                run.edit.assert_not_called()

    def test_collect_repository_interrupted_check_runs_dedups_prs_sharing_head_sha(self) -> None:
        """Two open PRs sharing one head SHA are scanned once; the lowest PR number is kept, no double-queueing."""
        check_run = _make_check_run("tox", 5)
        pulls = [Mock(number=101, head=Mock(sha="abc123")), Mock(number=99, head=Mock(sha="abc123"))]
        scan_mocks: dict[str, Mock] = {}

        result = self._scan([check_run], pulls=pulls, scan_mocks=scan_mocks)

        assert result[0] is True
        assert result[3] == [
            InterruptedPullRequest(
                repository="owner/test-repo",
                pr_number=99,
                head_sha="abc123",
                checks=[InterruptedCheckRun(check_name="tox", check_run_id=5)],
            )
        ]
        # The shared head SHA is fetched and queried exactly once via the single filter="all" call:
        # no duplicate scan of the same commit
        get_check_runs = scan_mocks["app_repo"].get_commit.return_value.get_check_runs
        assert get_check_runs.call_count == 1
        assert get_check_runs.call_args.kwargs["filter"] == "all"
        check_run.edit.assert_not_called()

    def test_collect_repository_interrupted_check_runs_queries_in_progress_and_queued(self) -> None:
        """One filter="all" query yields both queued and in_progress runs; duplicate ids are deduped."""
        kept_in_progress = _make_check_run("tox", 10)
        kept_queued = _make_check_run("build-container", 7, status=QUEUED_STR)
        older_queued_dup = _make_check_run("tox", 2, status=QUEUED_STR)
        verified_queued = _make_check_run(VERIFIED_LABEL_STR, 9, status=QUEUED_STR)
        duplicate_id = _make_check_run("build-container", 7, status=QUEUED_STR)
        scan_mocks: dict[str, Mock] = {}

        result = self._scan(
            [kept_in_progress, kept_queued, older_queued_dup, verified_queued, duplicate_id],
            scan_mocks=scan_mocks,
        )

        get_check_runs = scan_mocks["app_repo"].get_commit.return_value.get_check_runs
        assert get_check_runs.call_count == 1
        assert get_check_runs.call_args.kwargs["filter"] == "all"

        assert result[0] is True
        assert result[3][0].checks == [
            InterruptedCheckRun(check_name="tox", check_run_id=10),
            InterruptedCheckRun(check_name="build-container", check_run_id=7),
        ]
        # The run with an id already seen is deduped; the older pending duplicate of a pending
        # newest run is cancelled in place
        duplicate_id.edit.assert_not_called()
        cancelled_kwargs = older_queued_dup.edit.call_args.kwargs
        assert cancelled_kwargs["status"] == "completed"
        assert cancelled_kwargs["conclusion"] == "cancelled"
        assert cancelled_kwargs["output"]["title"] == "tox superseded"
        assert cancelled_kwargs["output"]["summary"] == "Superseded by a newer check run during startup recovery."
        verified_queued.edit.assert_not_called()
        kept_in_progress.edit.assert_not_called()
        kept_queued.edit.assert_not_called()

    @pytest.mark.parametrize(
        ("newest_conclusion", "expected_older_conclusion"),
        [
            pytest.param("success", "skipped", id="newest-success-skips-older"),
            pytest.param("neutral", "skipped", id="newest-neutral-skips-older"),
            pytest.param("skipped", "skipped", id="newest-skipped-skips-older"),
            pytest.param("failure", "cancelled", id="newest-failure-cancels-older"),
        ],
    )
    def test_collect_repository_interrupted_check_runs_completed_newest_concludes_older_pending(
        self, newest_conclusion: str, expected_older_conclusion: str
    ) -> None:
        """A newest completed run concludes older in_progress/queued duplicates without queueing recovery:
        passing conclusions (NON_BLOCKING_CHECK_CONCLUSIONS) skip them; failing conclusions cancel them."""
        older_in_progress = _make_check_run("tox", 1, status=IN_PROGRESS_STR)
        older_queued = _make_check_run("tox", 2, status=QUEUED_STR)
        newest_completed = _make_check_run("tox", 3, status="completed", conclusion=newest_conclusion)

        result = self._scan([older_in_progress, older_queued, newest_completed])

        assert result[0] is True
        # Newest run already completed: the check is NOT enqueued for startup recovery
        assert result[3] == []
        newest_completed.edit.assert_not_called()
        for older in (older_in_progress, older_queued):
            concluded_kwargs = older.edit.call_args.kwargs
            assert concluded_kwargs["status"] == "completed"
            assert concluded_kwargs["conclusion"] == expected_older_conclusion
            assert concluded_kwargs["output"]["title"] == "tox superseded"
            assert concluded_kwargs["output"]["summary"] == (
                "Superseded by a newer completed check run during startup recovery."
            )

    @pytest.mark.parametrize(
        ("later_run_conclusion", "later_run_completed_at", "expected_older_conclusion"),
        [
            pytest.param(FAILURE_STR, _LATER_COMPLETED_AWARE, "cancelled", id="later-completed-failure-cancels"),
            pytest.param("success", _LATER_COMPLETED_AWARE, "skipped", id="later-completed-success-skips"),
            pytest.param(FAILURE_STR, _LATER_COMPLETED_NAIVE, "cancelled", id="naive-completed-at-cancels"),
        ],
    )
    def test_collect_repository_interrupted_check_runs_latest_completed_run_not_masked(
        self,
        later_run_conclusion: str,
        later_run_completed_at: datetime,
        expected_older_conclusion: str,
    ) -> None:
        """A higher-ID run completed as success with an earlier completed_at while a lower-ID run
        completed with a later completed_at: the older pending duplicate is concluded as
        `cancelled` (never `skipped`) unless both runs are non-blocking, so the later-completed
        failure is never masked by the newer success."""
        older_pending = _make_check_run("tox", 1, status=IN_PROGRESS_STR)
        later_completed = _make_check_run(
            "tox",
            2,
            status="completed",
            conclusion=later_run_conclusion,
            completed_at=later_run_completed_at,
        )
        newest_success = _make_check_run(
            "tox", 3, status="completed", conclusion="success", completed_at=_EARLIER_COMPLETED
        )

        result = self._scan([older_pending, later_completed, newest_success])

        assert result[0] is True
        assert result[3] == []  # the highest-ID run is completed: nothing queued for recovery
        newest_success.edit.assert_not_called()
        later_completed.edit.assert_not_called()
        concluded_kwargs = older_pending.edit.call_args.kwargs
        assert concluded_kwargs["status"] == "completed"
        assert concluded_kwargs["conclusion"] == expected_older_conclusion
        assert concluded_kwargs["output"]["title"] == "tox superseded"

    def test_completed_run_sort_key_compares_naive_aware_and_missing_timestamps(self) -> None:
        """_completed_run_sort_key orders naive, tz-aware and missing completed_at values without TypeError."""
        naive_run = _make_check_run(
            "tox", 1, status="completed", conclusion=FAILURE_STR, completed_at=_LATER_COMPLETED_NAIVE
        )
        aware_run = _make_check_run("tox", 2, status="completed", conclusion="success", completed_at=_EARLIER_COMPLETED)
        missing_run = _make_check_run("tox", 3, status="completed", conclusion="success", completed_at=None)

        # Naive timestamps sort as UTC, missing ones sort oldest; no naive/aware mix ever raises
        assert max([aware_run, naive_run, missing_run], key=_completed_run_sort_key) is naive_run
        assert max([aware_run, missing_run], key=_completed_run_sort_key) is aware_run

    def test_collect_repository_interrupted_check_runs_circuit_breaker(self) -> None:
        """An already-recovered run is failed in place instead of being queued for re-execution."""
        check_run = _make_check_run("tox", 5, external_id=STARTUP_RECOVERED_EXTERNAL_ID)

        with patch("webhook_server.utils.github_repository_settings.LOGGER") as mock_logger:
            result = self._scan([check_run])

        assert result[0] is True
        assert result[3] == []
        edit_kwargs = check_run.edit.call_args.kwargs
        assert edit_kwargs["status"] == "completed"
        assert edit_kwargs["conclusion"] == FAILURE_STR
        assert edit_kwargs["output"]["title"] == "tox interrupted by server restart"
        assert mock_logger.warning.called

    @pytest.mark.parametrize(
        ("config_app_id", "github_api", "repository_app_api", "expected_msg"),
        [
            pytest.param(None, "default", "default", "github-app-id not configured or invalid", id="app-id-missing"),
            pytest.param(True, "default", "default", "github-app-id not configured or invalid", id="app-id-bool"),
            pytest.param("bogus", "default", "default", "Invalid github-app-id 'bogus'", id="app-id-not-int"),
            pytest.param(12345, None, "default", "Failed to get GitHub API for repository", id="github-api-missing"),
            pytest.param(12345, "default", None, "Failed to get repositories GitHub app API", id="app-api-missing"),
        ],
    )
    def test_collect_repository_interrupted_check_runs_bad_config_or_apis(
        self,
        config_app_id: Any,
        github_api: Any,
        repository_app_api: Any,
        expected_msg: str,
    ) -> None:
        with patch("webhook_server.utils.github_repository_settings.LOGGER") as mock_logger:
            kwargs: dict[str, Any] = {"config_app_id": config_app_id}
            if github_api != "default":
                kwargs["github_api"] = github_api
            if repository_app_api != "default":
                kwargs["repository_app_api"] = repository_app_api
            result = self._scan([], **kwargs)

        assert result[0] is False
        assert expected_msg in result[1]
        assert result[2] == mock_logger.error
        assert result[3] == []

    @pytest.mark.parametrize(
        ("app_repo_error", "github_repo_error", "expected_msg"),
        [
            pytest.param(
                UnknownObjectException(404, "missing", None),
                None,
                "Failed to get GitHub app API for repository",
                id="app-repo-missing",
            ),
            pytest.param(
                None,
                UnknownObjectException(404, "missing", None),
                "Failed to get GitHub API for repository",
                id="repo-missing",
            ),
        ],
    )
    def test_collect_repository_interrupted_check_runs_unknown_repo(
        self, app_repo_error: Exception | None, github_repo_error: Exception | None, expected_msg: str
    ) -> None:
        with patch("webhook_server.utils.github_repository_settings.LOGGER") as mock_logger:
            result = self._scan([], app_repo_error=app_repo_error, github_repo_error=github_repo_error)

        assert (result[0], result[3]) == (False, [])
        assert expected_msg in result[1]
        assert result[2] == mock_logger.error

    def test_collect_repository_interrupted_check_runs_missing_head_sha(self) -> None:
        """An open PR without a head SHA is skipped without crashing the scan."""
        with patch("webhook_server.utils.github_repository_settings.LOGGER") as mock_logger:
            result = self._scan([_make_check_run("tox", 5)], head_sha="")

        assert result[0] is True
        assert result[3] == []
        assert result[2] == mock_logger.debug
        assert mock_logger.warning.called

    def test_collect_repository_interrupted_check_runs_cancel_error_skips(self) -> None:
        """A failed cancel of an older duplicate is logged; the newest run is still queued for recovery."""
        older = _make_check_run("tox", 1)
        older.edit = Mock(side_effect=RuntimeError("cancel failed"))
        newest = _make_check_run("tox", 2)

        with patch("webhook_server.utils.github_repository_settings.LOGGER") as mock_logger:
            result = self._scan([older, newest])

        assert result[0] is True
        assert result[3] == [
            InterruptedPullRequest(
                repository="owner/test-repo",
                pr_number=123,
                head_sha="abc123",
                checks=[InterruptedCheckRun(check_name="tox", check_run_id=2)],
            )
        ]
        assert newest.edit.call_count == 0
        assert mock_logger.exception.called

    def test_collect_repository_interrupted_check_runs_cancel_and_breaker_errors_logged(self) -> None:
        """Failing to cancel an older duplicate or to fail a circuit-broken run never aborts the scan."""
        older = _make_check_run("tox", 1)
        older.edit = Mock(side_effect=RuntimeError("cancel failed"))
        newest = _make_check_run("tox", 2)
        with patch("webhook_server.utils.github_repository_settings.LOGGER") as mock_logger:
            result = self._scan([older, newest])

        assert [check for pr in result[3] for check in pr.checks] == [
            InterruptedCheckRun(check_name="tox", check_run_id=2)
        ]
        assert newest.edit.call_count == 0
        assert mock_logger.exception.called

        broken = _make_check_run("tox", 1, external_id=STARTUP_RECOVERED_EXTERNAL_ID)
        broken.edit = Mock(side_effect=RuntimeError("break failed"))
        with patch("webhook_server.utils.github_repository_settings.LOGGER") as mock_logger:
            broken_result = self._scan([broken])

        assert broken_result[3] == []
        assert mock_logger.exception.called

    def test_collect_repository_interrupted_check_runs_crashed_pr_scan_keeps_going(self) -> None:
        """A per-PR scan crash is logged and reported as a completed scan with no queued PRs."""
        with patch("webhook_server.utils.github_repository_settings.LOGGER") as mock_logger:
            result = self._scan([], check_runs_error=RuntimeError("scan crashed"))

        assert (result[0], result[3]) == (True, [])
        assert mock_logger.exception.called

    @patch("webhook_server.utils.github_repository_settings.as_completed")
    @patch("webhook_server.utils.github_repository_settings.ThreadPoolExecutor")
    @patch("webhook_server.utils.github_repository_settings.LOGGER")
    def test_collect_interrupted_check_runs(
        self, mock_logger: Mock, mock_thread_pool: Mock, mock_as_completed: Mock
    ) -> None:
        """Per-repo futures are burned down: results collected, crashers logged, nothing raised."""
        item = InterruptedPullRequest(
            repository="owner/test-repo", pr_number=1, head_sha="abc123", checks=[InterruptedCheckRun("tox", 5)]
        )
        ok_future = Mock(spec=Future)
        ok_future.result.return_value = (True, "scan done", mock_logger.info, [item])
        crash_future = Mock(spec=Future)
        crash_future.result.side_effect = RuntimeError("scan crashed")
        executor = mock_thread_pool.return_value.__enter__.return_value
        executor.submit.return_value = ok_future
        mock_as_completed.return_value = [ok_future, crash_future]
        mock_config = Mock(root_data={"repositories": {"repo1": {"name": "o/r1"}, "repo2": {"name": "o/r2"}}})
        apis_dict = {"repo1": {"api": Mock(), "user": "u"}, "repo2": {"api": Mock(), "user": "u"}}

        result = collect_interrupted_check_runs(mock_config, apis_dict)

        assert result == [item]
        assert executor.submit.call_count == 2
        assert mock_logger.info.call_count == 1
        assert mock_logger.exception.called


class TestGetRepositoryGithubAppApi:
    """Tests for get_repository_github_app_api and get_repository_github_app_token."""

    @staticmethod
    def _mock_app_config() -> Mock:
        mock_config = Mock()
        mock_config.data_dir = "/test/dir"
        mock_config.root_data = {"github-app-id": 12345}
        mock_config.get_value.return_value = 12345
        return mock_config

    @pytest.mark.parametrize("succeeds", [True, False], ids=["success", "exception"])
    @patch("builtins.open", create=True)
    @patch("webhook_server.utils.github_repository_settings.LOGGER")
    def test_get_repository_github_app_api(self, mock_logger: Mock, mock_open: Mock, succeeds: bool) -> None:
        mock_config = self._mock_app_config()
        mock_open.return_value.__enter__.return_value.read.return_value = "test-private-key"

        with (
            patch("webhook_server.utils.github_repository_settings.Auth") as mock_auth,
            patch("webhook_server.utils.github_repository_settings.GithubIntegration") as mock_integration,
        ):
            mock_app = mock_integration.return_value
            mock_github = Mock()
            if succeeds:
                mock_app.get_repo_installation.return_value.get_github_for_installation.return_value = mock_github
            else:
                mock_app.get_repo_installation.side_effect = Exception("App not installed")

            result = get_repository_github_app_api(mock_config, "owner/repo")

        mock_config.get_value.assert_called_with("github-app-id")
        mock_auth.AppAuth.assert_called_once_with(app_id=12345, private_key="test-private-key")
        if succeeds:
            assert result == mock_github
            mock_app.get_repo_installation.assert_called_once_with(owner="owner", repo="repo")
        else:
            assert result is None
            assert "Repository owner/repo not found by manage-repositories-app" in mock_logger.error.call_args[0][0]

    @pytest.mark.parametrize("succeeds", [True, False], ids=["success", "failure"])
    @patch("builtins.open", create=True)
    @patch("webhook_server.utils.github_repository_settings.LOGGER")
    def test_get_repository_github_app_token(self, mock_logger: Mock, mock_open: Mock, succeeds: bool) -> None:
        mock_config = self._mock_app_config()
        mock_open.return_value.__enter__.return_value.read.return_value = "test-private-key"

        with (
            patch("webhook_server.utils.github_repository_settings.Auth") as mock_auth,
            patch("webhook_server.utils.github_repository_settings.GithubIntegration") as mock_integration,
        ):
            mock_app = mock_integration.return_value
            if succeeds:
                mock_app.get_repo_installation.return_value = Mock(id=67890)
                mock_app.get_access_token.return_value = Mock(
                    token="fake-installation-token"
                )  # pragma: allowlist secret
            else:
                mock_app.get_repo_installation.side_effect = GithubException(404, "App not installed", None)

            result = get_repository_github_app_token(mock_config, "owner/repo")

        mock_config.get_value.assert_called_with("github-app-id")
        mock_auth.AppAuth.assert_called_once_with(app_id=12345, private_key="test-private-key")
        if succeeds:
            assert result == "fake-installation-token"  # pragma: allowlist secret
            mock_app.get_access_token.assert_called_once_with(67890)
        else:
            assert result is None
            assert "Failed to get GitHub App installation token for owner/repo" in mock_logger.exception.call_args[0][0]


class TestRepositoryAndWebhookSettings:
    """Folded tests for webhook_server.utils.github_repository_and_webhook_settings."""

    @pytest.mark.parametrize("github_api", [Mock(), None], ids=["api-present", "api-none"])
    @patch("webhook_server.utils.github_repository_and_webhook_settings.get_api_with_highest_rate_limit")
    @patch("webhook_server.utils.github_repository_and_webhook_settings.Config")
    def test_get_repository_api(self, mock_config_class: Mock, mock_get_api: Mock, github_api: Mock | None) -> None:
        mock_config = mock_config_class.return_value
        mock_get_api.return_value = (github_api, None, TokenProbe(login="test-user", remaining=5000, limit=5000))

        repository, resolved_api, api_user = get_repository_api("test-repo")

        assert (repository, resolved_api, api_user) == ("test-repo", github_api, "test-user")
        mock_config_class.assert_called_once_with(
            repository="test-repo", logger=mock_config_class.call_args.kwargs["logger"]
        )
        mock_get_api.assert_called_once_with(config=mock_config, repository_name="test-repo")

    @pytest.mark.parametrize(
        "webhook_secret",
        [None, "test-secret"],  # pragma: allowlist secret
        ids=["no-secret", "with-secret"],
    )
    @patch("webhook_server.utils.github_repository_and_webhook_settings.collect_interrupted_check_runs")
    @patch("webhook_server.utils.github_repository_and_webhook_settings.create_webhook")
    @patch("webhook_server.utils.github_repository_and_webhook_settings.set_repositories_settings")
    @patch("webhook_server.utils.github_repository_and_webhook_settings.ThreadPoolExecutor")
    @patch("webhook_server.utils.github_repository_and_webhook_settings.Config")
    async def test_repository_and_webhook_settings(
        self,
        mock_config_class: Mock,
        mock_thread_pool: Mock,
        mock_set_repos: AsyncMock,
        mock_create_webhook: Mock,
        mock_collect_interrupted: Mock,
        webhook_secret: str | None,
    ) -> None:
        mock_config_class.return_value = Mock(
            root_data={"repositories": {"repo1": {"name": "owner/repo1"}, "repo2": {"name": "owner/repo2"}}}
        )
        mock_executor = mock_thread_pool.return_value.__enter__.return_value
        future1 = Mock(spec=Future)
        future1.result.return_value = ("repo1", Mock(), "user1")
        future2 = Mock(spec=Future)
        future2.result.return_value = ("repo2", Mock(), "user2")
        mock_executor.submit.side_effect = [future1, future2]

        interrupted = [
            InterruptedPullRequest(
                repository="owner/repo1", pr_number=1, head_sha="sha1", checks=[InterruptedCheckRun("tox", 5)]
            )
        ]
        mock_collect_interrupted.return_value = interrupted
        with patch(
            "webhook_server.utils.github_repository_and_webhook_settings.as_completed",
            return_value=[future1, future2],
        ):
            if webhook_secret is None:
                result = await repository_and_webhook_settings()
            else:
                result = await repository_and_webhook_settings(webhook_secret=webhook_secret)

        assert result == interrupted
        assert mock_executor.submit.call_count == 2
        mock_set_repos.assert_called_once()
        mock_collect_interrupted.assert_called_once()
        mock_create_webhook.assert_called_once()
        if webhook_secret is not None:
            assert mock_create_webhook.call_args.kwargs["secret"] == webhook_secret
