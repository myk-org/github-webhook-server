import copy
import os
import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import github
import yaml
from github import Auth, Github, GithubIntegration
from github.Auth import AppAuth
from github.Branch import Branch
from github.GithubException import GithubException, UnknownObjectException
from github.Label import Label
from github.PullRequest import PullRequest
from github.Repository import Repository
from requests.exceptions import RequestException

from webhook_server.libs.config import Config
from webhook_server.utils.constants import (
    BUILD_CONTAINER_STR,
    CAN_BE_MERGED_STR,
    CONTAINER_COMMAND_TIMEOUT_SECONDS,
    CONVENTIONAL_TITLE_STR,
    DEFAULT_SUSPICIOUS_PATHS,
    FAILURE_STR,
    IN_PROGRESS_STR,
    NON_BLOCKING_CHECK_CONCLUSIONS,
    PRE_COMMIT_STR,
    PYTHON_MODULE_INSTALL_STR,
    QUEUED_STR,
    SECURITY_COMMITTER_IDENTITY_STR,
    SECURITY_SUSPICIOUS_PATHS_STR,
    STARTUP_RECOVERED_EXTERNAL_ID,
    STATIC_LABELS_DICT,
    VERIFIED_LABEL_STR,
)
from webhook_server.utils.github_retry import TRANSIENT_API_ERRORS, github_api_call_sync
from webhook_server.utils.helpers import (
    get_future_results,
    get_logger_with_params,
    run_command,
)
from webhook_server.utils.podman import is_podman_bug, repair_podman_state

DEFAULT_BRANCH_PROTECTION = {
    "strict": True,
    "require_code_owner_reviews": False,
    "dismiss_stale_reviews": True,
    "required_approving_review_count": 0,
    "required_linear_history": True,
    "required_conversation_resolution": True,
}

LOGGER = get_logger_with_params()
_OPTIONAL_SECURITY_ERRORS: tuple[type[Exception], ...] = (GithubException, RequestException, *TRANSIENT_API_ERRORS)
_github_app_slug_cache: dict[int, str] = {}
_github_app_slug_lock = threading.Lock()


def _get_github_repo_api(github_api: github.Github, repository: int | str) -> Repository | None:
    try:
        return github_api.get_repo(repository)
    except UnknownObjectException:
        LOGGER.error(f"Failed to get GitHub API for repository {repository}")
        return None


def get_branch_sampler(repo: Repository, branch_name: str) -> Branch:
    return repo.get_branch(branch=branch_name)


def set_branch_protection(
    branch: Branch,
    repository: Repository,
    required_status_checks: list[str],
    strict: bool,
    require_code_owner_reviews: bool,
    dismiss_stale_reviews: bool,
    required_approving_review_count: int,
    required_linear_history: bool,
    required_conversation_resolution: bool,
    api_user: str,
) -> bool:
    LOGGER.info(
        f"[API user {api_user}] - Set branch {branch} setting for {repository.name}. "
        f"enabled checks: {required_status_checks}"
    )
    branch.edit_protection(
        strict=strict,
        required_conversation_resolution=required_conversation_resolution,
        contexts=required_status_checks,
        require_code_owner_reviews=require_code_owner_reviews,
        dismiss_stale_reviews=dismiss_stale_reviews,
        required_approving_review_count=required_approving_review_count,
        required_linear_history=required_linear_history,
        users_bypass_pull_request_allowances=[api_user],
        teams_bypass_pull_request_allowances=[api_user],
        apps_bypass_pull_request_allowances=[api_user],
    )

    return True


def _format_api_error(ex: Exception) -> str:
    if not isinstance(ex, GithubException):
        formatted = f"{type(ex).__name__}: {ex}"
    else:
        status = getattr(ex, "status", "")
        data = ex.data
        if isinstance(data, dict):
            body: Any = data.get("message") or data.get("data") or (data if data else "")
        else:
            body = data
        if isinstance(body, bytes):
            body = body.decode("utf-8", errors="replace")
        if (body is None or body == "") and ex.message:
            body = ex.message
        if body is not None and body != "":
            formatted = f"HTTP {status}: {body}" if status else str(body)
        else:
            formatted = f"HTTP {status} (empty body)" if status else str(ex)
    return formatted.replace("\r", "\\r").replace("\n", "\\n")


def set_repository_settings(repository: Repository, api_user: str) -> None:
    log_prefix = f"[API user {api_user}] - {repository.name}:"
    LOGGER.info(f"[API user {api_user}] - Set repository {repository.name} settings")
    github_api_call_sync(
        repository.edit,
        delete_branch_on_merge=True,
        allow_auto_merge=True,
        allow_update_branch=True,
        logger=LOGGER,
        log_prefix=log_prefix,
    )

    if repository.private:
        LOGGER.warning(f"{repository.name}: Repository is private, skipping setting security settings")
        return

    LOGGER.info(f"[API user {api_user}] - Set repository {repository.name} security settings")
    code_scanning_url = f"{repository.url}/code-scanning/default-setup"
    try:
        _, default_setup = github_api_call_sync(
            repository._requester.requestJsonAndCheck,
            "GET",
            code_scanning_url,
            logger=LOGGER,
            log_prefix=log_prefix,
        )
    except _OPTIONAL_SECURITY_ERRORS as ex:
        LOGGER.warning(
            f"{log_prefix} Failed to read code-scanning default setup, skipping update ({_format_api_error(ex)})"
        )
    else:
        current_state = default_setup.get("state") if isinstance(default_setup, dict) else None
        if current_state == "not-configured":
            LOGGER.debug(f"{log_prefix} code-scanning default setup is already not-configured, skipping PATCH")
        else:
            try:
                github_api_call_sync(
                    repository._requester.requestJsonAndCheck,
                    "PATCH",
                    code_scanning_url,
                    input={"state": "not-configured"},
                    logger=LOGGER,
                    log_prefix=log_prefix,
                )
            except _OPTIONAL_SECURITY_ERRORS as ex:
                LOGGER.warning(f"{log_prefix} Failed to disable code-scanning default setup ({_format_api_error(ex)})")

    try:
        github_api_call_sync(
            repository._requester.requestJsonAndCheck,
            "PATCH",
            repository.url,
            input={
                "security_and_analysis": {
                    "secret_scanning": {"status": "enabled"},
                    "secret_scanning_push_protection": {"status": "enabled"},
                }
            },
            logger=LOGGER,
            log_prefix=log_prefix,
        )
    except _OPTIONAL_SECURITY_ERRORS as ex:
        LOGGER.warning(f"{log_prefix} Failed to update security_and_analysis settings ({_format_api_error(ex)})")


def get_security_status_checks(
    repository_full_name: str,
    config: Config,
    repository_config: dict[str, Any] | None = None,
) -> list[str]:
    """Security check names to require, gated on the security-checks config.

    security-checks is read with Config.get_value, so the repository-local
    .github-webhook-server.yaml content passed as `repository_config` wins over the
    repository/root config.yaml entries.
    """
    _security_checks: Any = config.get_value(value="security-checks", return_on_none={}, extra_dict=repository_config)
    if not isinstance(_security_checks, dict):
        LOGGER.warning(
            f"{repository_full_name}: security-checks must be a mapping, "
            f"got {type(_security_checks).__name__}. Using security checks defaults."
        )
        _security_checks = {}

    _mandatory: Any = _security_checks.get("mandatory", True)
    if not isinstance(_mandatory, bool):
        LOGGER.warning(
            f"{repository_full_name}: security-checks.mandatory must be boolean, "
            f"got {type(_mandatory).__name__}. Defaulting to true."
        )
        _mandatory = True

    if not _mandatory:
        return []

    security_status_checks: list[str] = []

    _suspicious_paths: Any = _security_checks.get("suspicious-paths", DEFAULT_SUSPICIOUS_PATHS)
    if not isinstance(_suspicious_paths, list):
        LOGGER.warning(
            f"{repository_full_name}: security-checks.suspicious-paths must be a list, "
            f"got {type(_suspicious_paths).__name__}. Using default suspicious paths."
        )
        _suspicious_paths = DEFAULT_SUSPICIOUS_PATHS
    else:
        # Keep in sync with `security_suspicious_paths` in webhook_server/libs/github_api.py:
        # a blank entry would make branch protection require a check the runner never reports.
        _suspicious_paths = [
            str(path).strip() for path in _suspicious_paths if isinstance(path, (str, int, float)) and str(path).strip()
        ]

    if _suspicious_paths:
        security_status_checks.append(SECURITY_SUSPICIOUS_PATHS_STR)

    _committer_identity_check: Any = _security_checks.get("committer-identity-check", True)
    if not isinstance(_committer_identity_check, bool):
        LOGGER.warning(
            f"{repository_full_name}: security-checks.committer-identity-check must be boolean, "
            f"got {type(_committer_identity_check).__name__}. Defaulting to true."
        )
        _committer_identity_check = True

    if _committer_identity_check:
        security_status_checks.append(SECURITY_COMMITTER_IDENTITY_STR)

    return security_status_checks


def get_required_status_checks(
    repo: Repository,
    data: dict[str, Any],
    default_status_checks: list[str],
    exclude_status_checks: list[str],
    *,
    config: Config,
    repository_config: dict[str, Any] | None = None,
) -> list[str]:
    if data.get("tox"):
        default_status_checks.append("tox")

    if data.get("verified-job", True):
        default_status_checks.append("verified")

    if data.get("container"):
        default_status_checks.append(BUILD_CONTAINER_STR)

    if data.get("pypi"):
        default_status_checks.append(PYTHON_MODULE_INSTALL_STR)

    if data.get("pre-commit"):
        default_status_checks.append(PRE_COMMIT_STR)

    if data.get(CONVENTIONAL_TITLE_STR):
        default_status_checks.append(CONVENTIONAL_TITLE_STR)

    try:
        repo.get_contents(".pre-commit-config.yaml")
        default_status_checks.append("pre-commit.ci - pr")
    except UnknownObjectException:
        # 404 is expected if file doesn't exist
        pass
    except GithubException as ex:
        # Handle other GitHub API errors (rate limits, permissions, etc.)
        LOGGER.warning(f"Failed to check .pre-commit-config.yaml for {repo.name}: {ex}")

    security_status_checks: list[str] = get_security_status_checks(
        repository_full_name=data.get("name", ""),
        config=config,
        repository_config=repository_config,
    )

    # Deduplicate status checks while preserving order
    deduplicated: list[str] = list(dict.fromkeys(default_status_checks))

    # Remove excluded status checks
    for status_check in exclude_status_checks:
        while status_check in deduplicated:
            deduplicated.remove(status_check)

    # exclude-runs never removes security checks: the runtime (github_api) does not apply exclude-runs
    # to security contexts, so dropping them here would make branch protection stop requiring a check
    # that is still queued. Use security-checks.mandatory: false to turn them off.
    return list(dict.fromkeys([*deduplicated, *security_status_checks]))


def get_user_configures_status_checks(status_checks: dict[str, Any]) -> tuple[list[str], list[str]]:
    include_status_checks: list[str] = []
    exclude_status_checks: list[str] = []
    if status_checks:
        include_status_checks = status_checks.get("include-runs", [])
        exclude_status_checks = status_checks.get("exclude-runs", [])

    return include_status_checks, exclude_status_checks


def set_repository_labels(repository: Repository, api_user: str) -> str:
    LOGGER.info(f"[API user {api_user}] - Set repository {repository.name} labels")
    repository_labels: dict[str, dict[str, Any]] = {}
    for label in repository.get_labels():
        repository_labels[label.name.lower()] = {
            "object": label,
            "color": label.color,
        }

    for label_name, label_color in STATIC_LABELS_DICT.items():
        label_lower: str = label_name.lower()
        if label_lower in repository_labels:
            repo_label: Label = repository_labels[label_lower]["object"]
            if repository_labels[label_lower]["color"] == label_color:
                continue
            else:
                LOGGER.debug(f"{repository.name}: Edit repository label {label_name} with color {label_color}")
                repo_label.edit(name=repo_label.name, color=label_color)
        else:
            LOGGER.debug(f"{repository.name}: Add repository label {label_name} with color {label_color}")
            repository.create_label(name=label_name, color=label_color)

    return f"[API user {api_user}] - {repository}: Setting repository labels is done"


def get_repo_branch_protection_rules(config: Config) -> dict[str, Any]:
    branch_protection = copy.deepcopy(DEFAULT_BRANCH_PROTECTION)
    repo_branch_protection = config.get_value(value="branch-protection", return_on_none={})
    branch_protection.update(repo_branch_protection)
    return branch_protection


async def set_repositories_settings(config: Config, apis_dict: dict[str, dict[str, Any]]) -> None:
    LOGGER.info("Processing repositories")
    config_data = config.root_data

    docker: dict[str, str] | None = config_data.get("docker")
    if docker:
        LOGGER.info("Login in to docker.io")
        docker_username: str = docker["username"]
        docker_password: str = docker["password"]
        login_command = f"podman login -u {docker_username} --password-stdin docker.io"
        login_result = await run_command(
            log_prefix="docker-login",
            command=login_command,
            stdin_input=docker_password,
            redact_secrets=[docker_username, docker_password],
            timeout=CONTAINER_COMMAND_TIMEOUT_SECONDS,
        )
        if not login_result[0] and is_podman_bug(err=login_result[2]):
            LOGGER.warning("podman login failed with a known podman bug, repairing podman state and retrying once")
            repair_podman_state(err=login_result[2])
            await run_command(
                log_prefix="docker-login-retry",
                command=login_command,
                stdin_input=docker_password,
                redact_secrets=[docker_username, docker_password],
            )

    futures = []
    with ThreadPoolExecutor() as executor:
        for repo, data in config_data["repositories"].items():
            config = Config(repository=repo, logger=LOGGER)
            branch_protection = get_repo_branch_protection_rules(config=config)
            futures.append(
                executor.submit(
                    set_repository,
                    **{
                        "data": data,
                        "apis_dict": apis_dict,
                        "repository_name": repo,
                        "branch_protection": branch_protection,
                        "config": config,
                    },
                )
            )

    get_future_results(futures=futures)


def set_repository(
    repository_name: str,
    data: dict[str, Any],
    apis_dict: dict[str, dict[str, Any]],
    branch_protection: dict[str, Any],
    config: Config,
) -> tuple[bool, str, Callable[..., Any]]:
    full_repository_name: str = data["name"]
    LOGGER.info(f"Processing repository {full_repository_name}")
    protected_branches: dict[str, Any] = config.get_value(value="protected-branches", return_on_none={})
    github_api = apis_dict[repository_name].get("api")
    api_user = apis_dict[repository_name].get("user", "")

    if not github_api:
        return False, f"{full_repository_name}: Failed to get github api", LOGGER.error

    apply_branch_protection = True
    try:
        # `repository_local_data()` is used instead of `github_api_call()` because this function is
        # synchronous and runs on a ThreadPoolExecutor worker during startup; `github_api_call()` is
        # async and the fetch would have to be hoisted to the async boundary, restructuring startup.
        # Trade-off: this read is not retried and a transient failure is not swallowed - it skips
        # branch protection for this repository instead of writing protection from partial config.
        repository_config: dict[str, Any] = config.repository_local_data(
            github_api=github_api, repository_full_name=full_repository_name, raise_on_error=True
        )
    except yaml.YAMLError:
        # Never abort startup on a broken repo-local file, but do not fall back to the defaults either:
        # the runtime path (config.repository_local_data, raise_on_error=True) propagates this same error, so
        # no security status check is ever reported for this repository. Requiring checks that can never run
        # makes every PR permanently unmergeable with no visible cause, and a default we cannot trust is not
        # "no config" - it is UNKNOWN. Startup and runtime must agree here: leave branch protection untouched.
        LOGGER.exception(
            f"[API user {api_user}] - {full_repository_name}: Invalid YAML in .github-webhook-server.yaml, "
            "skipping branch protection"
        )
        repository_config = {}
        apply_branch_protection = False
    except Exception:
        # We cannot tell if the repo-local config exists, so we cannot know which security-checks the
        # repository disabled. Skip only branch protection rather than writing it from incomplete config.
        LOGGER.error(
            f"[API user {api_user}] - {full_repository_name}: Failed to read .github-webhook-server.yaml, "
            "skipping branch protection"
        )
        apply_branch_protection = False

    repo = _get_github_repo_api(github_api=github_api, repository=full_repository_name)
    if not repo:
        return False, f"[API user {api_user}] - {full_repository_name}: Failed to get repository", LOGGER.error

    try:
        set_repository_labels(repository=repo, api_user=api_user)
        set_repository_settings(repository=repo, api_user=api_user)

        if repo.private:
            return (
                False,
                f"{full_repository_name}: Repository is private, skipping setting branch settings",
                LOGGER.warning,
            )

        if not apply_branch_protection:
            return True, f"{full_repository_name}: Setting repository settings is done", LOGGER.info

        futures: list[Future[Any]] = []

        with ThreadPoolExecutor() as executor:
            for branch_name, status_checks in protected_branches.items():
                LOGGER.debug(f"[API user {api_user}] - {full_repository_name}: Getting branch {branch_name}")
                branch = get_branch_sampler(repo=repo, branch_name=branch_name)

                if not branch:
                    LOGGER.error(f"[API user {api_user}] - {full_repository_name}: Failed to get branch {branch_name}")
                    continue

                default_status_checks: list[str] = config.get_value(
                    value="default-status-checks", return_on_none=[]
                ) + [
                    CAN_BE_MERGED_STR,
                ]
                _default_status_checks = deepcopy(default_status_checks)
                (
                    include_status_checks,
                    exclude_status_checks,
                ) = get_user_configures_status_checks(status_checks=status_checks)

                if include_status_checks:
                    # security-checks.mandatory governs this path too, dedup keeping include-runs order
                    security_status_checks: list[str] = get_security_status_checks(
                        repository_full_name=full_repository_name,
                        config=config,
                        repository_config=repository_config,
                    )
                    required_status_checks: list[str] = list(
                        dict.fromkeys([*include_status_checks, *security_status_checks])
                    )
                    # exclude-runs wins over include-runs, but never over security checks: the runtime
                    # (github_api) does not apply exclude-runs to security contexts, so dropping them here
                    # would make branch protection stop requiring a check that is still queued and still
                    # required by can-be-merged. Use security-checks.mandatory: false to turn them off.
                    required_status_checks = [
                        check
                        for check in required_status_checks
                        if check not in exclude_status_checks or check in security_status_checks
                    ]
                else:
                    required_status_checks = get_required_status_checks(
                        repo=repo,
                        data=data,
                        default_status_checks=_default_status_checks,
                        exclude_status_checks=exclude_status_checks,
                        config=config,
                        repository_config=repository_config,
                    )
                futures.append(
                    executor.submit(
                        set_branch_protection,
                        **{
                            "branch": branch,
                            "repository": repo,
                            "required_status_checks": required_status_checks,
                            "api_user": api_user,
                        },
                        **branch_protection,
                    )
                )

        for result in as_completed(futures):
            if result.exception():
                LOGGER.error(result.exception())

    except UnknownObjectException as ex:
        return (
            False,
            f"[API user {api_user}] - {full_repository_name}: Failed to get repository settings, ex: {ex}",
            LOGGER.error,
        )
    except GithubException as ex:
        # An archived or read-only repository cannot be configured at all. Name the repository and
        # the reason here, where both are known: the worker future carries no repository identity,
        # so anything raised past this point is logged without it. The wording stays neutral because
        # this try also covers label and branch setup, not only the settings write.
        reason = _format_api_error(ex)
        message = f"[API user {api_user}] - {full_repository_name}: Failed to configure repository ({reason})"
        # Logged here so the traceback survives: a returned tuple reaches get_future_results() as an
        # ordinary result and would be logged without any exception context.
        LOGGER.exception(message)
        return False, message, LOGGER.debug
    except Exception as ex:
        message = (
            f"[API user {api_user}] - {full_repository_name}: Failed to configure repository "
            f"({type(ex).__name__}: {ex})"
        )
        LOGGER.exception(message)
        return False, message, LOGGER.debug

    return True, f"[API user {api_user}] - {full_repository_name}: Setting repository settings is done", LOGGER.info


@dataclass(frozen=True, slots=True)
class InterruptedCheckRun:
    """A single check run left in_progress or queued when the server restarted."""

    check_name: str
    check_run_id: int


@dataclass(frozen=True, slots=True)
class InterruptedPullRequest:
    """Pull request whose interrupted check runs must be re-executed after startup."""

    repository: str
    pr_number: int
    head_sha: str
    checks: list[InterruptedCheckRun]


def collect_interrupted_check_runs(
    repo_config: Config,
    apis_dict: dict[str, dict[str, Any]],
) -> list[InterruptedPullRequest]:
    """Scan all configured repositories for in_progress/queued check runs from this app and queue them for recovery."""
    futures: list[Future[tuple[bool, str, Callable[..., Any], list[InterruptedPullRequest]]]] = []

    with ThreadPoolExecutor() as executor:
        for repo, data in repo_config.root_data["repositories"].items():
            per_repo_config = Config(repository=repo, logger=LOGGER)
            futures.append(
                executor.submit(
                    collect_repository_interrupted_check_runs,
                    config_=per_repo_config,
                    data=data,
                    github_api=apis_dict[repo]["api"],
                    api_user=apis_dict[repo]["user"],
                )
            )

    interrupted_prs: list[InterruptedPullRequest] = []
    for future in as_completed(futures):
        try:
            _, message, logger_func, repo_interrupted = future.result()
            logger_func(message)
            interrupted_prs.extend(repo_interrupted)
        except Exception as ex:
            LOGGER.exception(f"Startup check-run recovery scan crashed ({type(ex).__name__}: {ex})")

    return interrupted_prs


def _completed_run_sort_key(check_run: Any) -> tuple[datetime, int]:
    """Return a UTC (completed_at, id) key matching GitHub's filter='latest' ordering."""
    completed_at = getattr(check_run, "completed_at", None)
    if isinstance(completed_at, datetime):
        completed_utc = (
            completed_at.replace(tzinfo=UTC) if completed_at.tzinfo is None else completed_at.astimezone(UTC)
        )
    else:
        completed_utc = datetime.min.replace(tzinfo=UTC)
    run_id = check_run.id if isinstance(check_run.id, int) else 0
    return (completed_utc, run_id)


def collect_repository_interrupted_check_runs(
    config_: Config,
    data: dict[str, Any],
    github_api: Github | None,
    api_user: str,
) -> tuple[bool, str, Callable[..., Any], list[InterruptedPullRequest]]:
    """Inspect open PRs in one repository, update interrupted check runs in place, and return PRs to recover."""
    repository: str = data["name"]
    log_prefix = f"[API user {api_user}] - {repository}:"

    raw_app_id = config_.get_value("github-app-id")
    if raw_app_id is None or isinstance(raw_app_id, bool):
        return (
            False,
            f"{log_prefix} github-app-id not configured or invalid, skipping startup check-run recovery",
            LOGGER.error,
            [],
        )
    try:
        github_app_id = int(raw_app_id)
    except (TypeError, ValueError):
        return (
            False,
            f"{log_prefix} Invalid github-app-id {raw_app_id!r}, skipping startup check-run recovery",
            LOGGER.error,
            [],
        )

    if not github_api:
        return False, f"{log_prefix} Failed to get GitHub API for repository {repository}", LOGGER.error, []

    repository_app_api = github_api_call_sync(
        get_repository_github_app_api,
        config_=config_,
        repository_name=repository,
        logger=LOGGER,
        log_prefix=log_prefix,
    )
    if not repository_app_api:
        return False, f"{log_prefix} Failed to get repositories GitHub app API", LOGGER.error, []

    try:
        app_api = github_api_call_sync(
            repository_app_api.get_repo,
            repository,
            logger=LOGGER,
            log_prefix=log_prefix,
        )
    except UnknownObjectException:
        return False, f"{log_prefix} Failed to get GitHub app API for repository {repository}", LOGGER.error, []

    try:
        repo = github_api_call_sync(
            github_api.get_repo,
            repository,
            logger=LOGGER,
            log_prefix=log_prefix,
        )
    except UnknownObjectException:
        return False, f"{log_prefix} Failed to get GitHub API for repository {repository}", LOGGER.error, []

    def _get_pr_head_sha(_pull_request: PullRequest) -> str:
        return _pull_request.head.sha

    def _collect_pr_interrupted(_pull_request: PullRequest, head_sha: str) -> InterruptedPullRequest | None:
        pr_number = _pull_request.number
        pr_log_prefix = f"{log_prefix} [PR:{pr_number}]"

        # Fetch commit via GitHub App installation API so check_run.edit() authenticates as the creating app.
        commit = github_api_call_sync(
            app_api.get_commit,
            head_sha,
            logger=LOGGER,
            log_prefix=pr_log_prefix,
        )
        all_runs = github_api_call_sync(
            lambda: list(commit.get_check_runs(filter="all")),
            logger=LOGGER,
            log_prefix=pr_log_prefix,
        )
        check_runs_by_id: dict[Any, Any] = {}
        for cr in all_runs:
            if (
                cr.app is not None
                and cr.app.id == github_app_id
                and cr.name != VERIFIED_LABEL_STR
                and cr.id not in check_runs_by_id
            ):
                check_runs_by_id[cr.id] = cr

        runs_by_name: dict[str, list[Any]] = {}
        for cr in check_runs_by_id.values():
            runs_by_name.setdefault(cr.name, []).append(cr)

        interrupted_checks: list[InterruptedCheckRun] = []
        for check_name, runs in runs_by_name.items():
            # Process newest check run first so a newer completed run suppresses recovery of older
            # pending runs and any older pending duplicate is cancelled cleanly.
            runs.sort(key=lambda cr: cr.id if isinstance(cr.id, int) else 0, reverse=True)
            newest = runs[0]
            newest_is_pending = newest.status in (IN_PROGRESS_STR, QUEUED_STR)
            if not newest_is_pending:
                completed_runs = [r for r in runs if r.status not in (IN_PROGRESS_STR, QUEUED_STR)]
                latest_completed = max(completed_runs, key=_completed_run_sort_key)
                # GitHub's filter="latest" picks the latest completed_at, so only skip older pending
                # duplicates when both the highest-ID run and latest-completed run are non-blocking.
                older_conclusion = (
                    "skipped"
                    if (
                        newest.conclusion in NON_BLOCKING_CHECK_CONCLUSIONS
                        and latest_completed.conclusion in NON_BLOCKING_CHECK_CONCLUSIONS
                    )
                    else "cancelled"
                )
            else:
                older_conclusion = "cancelled"
            older_summary = (
                "Superseded by a newer check run during startup recovery."
                if newest_is_pending
                else "Superseded by a newer completed check run during startup recovery."
            )

            for older_run in runs[1:]:
                if older_run.status not in (IN_PROGRESS_STR, QUEUED_STR):
                    continue
                try:
                    github_api_call_sync(
                        older_run.edit,
                        status="completed",
                        conclusion=older_conclusion,
                        output={
                            "title": f"{older_run.name} superseded",
                            "summary": older_summary,
                        },
                        logger=LOGGER,
                        log_prefix=pr_log_prefix,
                    )
                except Exception:
                    LOGGER.exception(
                        f"{pr_log_prefix} Failed to conclude duplicate check run "
                        f"'{older_run.name}' (id={older_run.id}) as {older_conclusion}"
                    )

            if not newest_is_pending:
                continue

            if newest.external_id == STARTUP_RECOVERED_EXTERNAL_ID:
                LOGGER.warning(
                    f"{pr_log_prefix} Check run '{check_name}' (id={newest.id}) was already recovered once; "
                    f"marking as {FAILURE_STR} to prevent restart loop"
                )
                try:
                    github_api_call_sync(
                        newest.edit,
                        status="completed",
                        conclusion=FAILURE_STR,
                        output={
                            "title": f"{newest.name} interrupted by server restart",
                            "summary": "Automatic startup recovery already ran once for this check run.",
                            "text": (
                                f"The webhook server restarted again while `{newest.name}` was in progress. "
                                "Automatic recovery is limited to one retry to prevent crash loops. "
                                f"Run `/retest {newest.name}` (or `/check-can-merge` for `can-be-merged`) "
                                "to trigger it manually."
                            ),
                        },
                        logger=LOGGER,
                        log_prefix=pr_log_prefix,
                    )
                except Exception:
                    LOGGER.exception(
                        f"{pr_log_prefix} Failed to fail circuit-broken check run '{newest.name}' (id={newest.id})"
                    )
                continue

            LOGGER.warning(
                f"{pr_log_prefix} Check run '{newest.name}' (id={newest.id}) status is {newest.status}; "
                "queuing for automatic startup recovery"
            )
            interrupted_checks.append(InterruptedCheckRun(check_name=newest.name, check_run_id=newest.id))

        if not interrupted_checks:
            return None
        return InterruptedPullRequest(
            repository=repository,
            pr_number=pr_number,
            head_sha=head_sha,
            checks=interrupted_checks,
        )

    LOGGER.info(f"{repository}: Scanning open PRs for interrupted {IN_PROGRESS_STR}/{QUEUED_STR} check runs")
    open_pulls = github_api_call_sync(
        lambda: list(repo.get_pulls(state="open")),
        logger=LOGGER,
        log_prefix=log_prefix,
    )

    # Deduplicate open PRs sharing the same head commit (keeping lowest PR number deterministically)
    # so we do not scan or recover the same commit's check runs twice.
    unique_pulls_by_sha: dict[str, tuple[PullRequest, str]] = {}
    for pull_request in sorted(open_pulls, key=lambda pr: pr.number):
        pr_log_prefix = f"{log_prefix} [PR:{pull_request.number}]"
        try:
            head_sha = github_api_call_sync(
                _get_pr_head_sha,
                pull_request,
                logger=LOGGER,
                log_prefix=pr_log_prefix,
            )
        except Exception:
            LOGGER.exception(f"{pr_log_prefix} Failed to read head SHA, skipping")
            continue
        if not head_sha:
            LOGGER.warning(f"{pr_log_prefix} Missing head SHA, skipping")
            continue
        if head_sha in unique_pulls_by_sha:
            kept_pr, _ = unique_pulls_by_sha[head_sha]
            LOGGER.debug(
                f"{pr_log_prefix} Skipping duplicate open PR sharing head SHA {head_sha[:7]} with PR #{kept_pr.number}"
            )
            continue
        unique_pulls_by_sha[head_sha] = (pull_request, head_sha)

    pr_futures: list[Future[InterruptedPullRequest | None]] = []
    with ThreadPoolExecutor() as executor:
        for pull_request, head_sha in unique_pulls_by_sha.values():
            pr_futures.append(executor.submit(_collect_pr_interrupted, pull_request, head_sha))

    interrupted_prs: list[InterruptedPullRequest] = []
    for pr_future in as_completed(pr_futures):
        try:
            pr_item = pr_future.result()
            if pr_item is not None:
                interrupted_prs.append(pr_item)
        except Exception:
            LOGGER.exception(f"{log_prefix} Failed to scan open PR for interrupted check runs")

    return (
        True,
        f"{log_prefix} Startup check-run recovery scan complete ({len(interrupted_prs)} PR(s) queued)",
        LOGGER.info if interrupted_prs else LOGGER.debug,
        interrupted_prs,
    )


def _create_github_integration(config_: Config, github_app_id: int | None = None) -> GithubIntegration:
    """Create an authenticated GithubIntegration instance using App JWT.

    Reads the private key and app ID from config to create an authenticated
    GithubIntegration. This is the shared setup for all GitHub App API operations.
    """
    with open(os.path.join(config_.data_dir, "webhook-server.private-key.pem")) as fd:
        private_key = fd.read()

    if not github_app_id:
        github_app_id = config_.get_value("github-app-id")
        if not github_app_id:
            raise ValueError("github-app-id not configured — required for GitHub App authentication")

    auth: AppAuth = Auth.AppAuth(app_id=github_app_id, private_key=private_key)
    return GithubIntegration(auth=auth)


def get_repository_github_app_api(config_: Config, repository_name: str) -> Github | None:
    LOGGER.debug("Getting repositories GitHub app API")
    app_instance = _create_github_integration(config_)
    owner: str
    repo: str
    owner, repo = repository_name.split("/")

    try:
        return app_instance.get_repo_installation(owner=owner, repo=repo).get_github_for_installation()

    except Exception:
        LOGGER.error(
            f"Repository {repository_name} not found by manage-repositories-app, "
            f"make sure the app installed (https://github.com/apps/manage-repositories-app)"
        )

        return None


def get_github_app_slug(config_: Config) -> str:
    """Get the GitHub App slug using App JWT authentication.

    Returns the app slug (e.g., 'manage-repositories-app').
    Caches the result keyed by github-app-id since the slug is immutable per app.
    Raises on failure so github_api_call() can apply retry/backoff.
    """
    github_app_id: int | None = config_.get_value("github-app-id")
    if not github_app_id:
        raise ValueError("github-app-id not configured — required for GitHub App slug lookup")

    if github_app_id in _github_app_slug_cache:
        return _github_app_slug_cache[github_app_id]

    # Perform network I/O outside the lock — concurrent calls may
    # duplicate work but won't block each other.
    LOGGER.debug("Getting GitHub App slug")
    app_instance = _create_github_integration(config_, github_app_id=github_app_id)
    slug = app_instance.get_app().slug
    if not slug:
        raise ValueError("GitHub App returned empty slug")

    with _github_app_slug_lock:
        # Another thread may have populated it while we were fetching
        if github_app_id not in _github_app_slug_cache:
            _github_app_slug_cache[github_app_id] = slug
        return _github_app_slug_cache[github_app_id]


def get_repository_github_app_token(config_: Config, repository_name: str) -> str | None:
    """Get a raw GitHub App installation token string for use with CLI tools.

    Returns the token string or None if the app is not configured/installed.
    """
    LOGGER.debug(f"Getting GitHub App installation token for {repository_name}")
    app_instance = _create_github_integration(config_)
    owner, repo = repository_name.split("/", maxsplit=1)

    try:
        installation = app_instance.get_repo_installation(owner=owner, repo=repo)
        access_token = app_instance.get_access_token(installation.id)
        return access_token.token
    except GithubException:
        LOGGER.exception(
            f"Failed to get GitHub App installation token for {repository_name}, "
            f"make sure the app is installed (https://github.com/apps/manage-repositories-app)"
        )
        return None
