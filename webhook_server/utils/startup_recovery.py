import asyncio
import contextlib
import json
import logging
import os
import shlex
import tempfile
from typing import Any

from starlette.datastructures import Headers

from webhook_server.libs.config import Config
from webhook_server.libs.github_api import GithubWebhook
from webhook_server.libs.handlers.owners_files_handler import OwnersFileHandler
from webhook_server.libs.handlers.pull_request_handler import PullRequestHandler
from webhook_server.libs.handlers.runner_handler import RunnerHandler
from webhook_server.utils.constants import (
    CAN_BE_MERGED_STR,
    FAILURE_STR,
    IN_PROGRESS_STR,
    QUEUED_STR,
    STARTUP_RECOVERED_EXTERNAL_ID,
    STARTUP_RECOVERY_FILE_ENV,
)
from webhook_server.utils.github_repository_settings import (
    InterruptedCheckRun,
    InterruptedPullRequest,
    get_github_app_slug,
    get_repository_github_app_api,
)
from webhook_server.utils.github_retry import github_api_call
from webhook_server.utils.helpers import get_logger_with_params, run_command

__all__ = [
    "STARTUP_RECOVERY_FILE_ENV",
    "InterruptedCheckRun",
    "InterruptedPullRequest",
    "claim_startup_recovery_manifest",
    "recover_interrupted_pull_requests",
    "write_startup_recovery_manifest",
]


def write_startup_recovery_manifest(interrupted_prs: list[InterruptedPullRequest]) -> str | None:
    """Persist interrupted PRs to a secure temp JSON manifest and expose its path via env var."""
    if not interrupted_prs:
        os.environ.pop(STARTUP_RECOVERY_FILE_ENV, None)
        return None

    payload = [
        {
            "repository": pr.repository,
            "pr_number": pr.pr_number,
            "head_sha": pr.head_sha,
            "checks": [
                {
                    "check_name": check.check_name,
                    "check_run_id": check.check_run_id,
                }
                for check in pr.checks
            ],
        }
        for pr in interrupted_prs
    ]
    with tempfile.NamedTemporaryFile(
        mode="w",
        prefix="webhook-startup-recovery-",
        suffix=".json",
        delete=False,
        encoding="utf-8",
    ) as fh:
        json.dump(payload, fh)
        fh.flush()
        path = fh.name

    os.environ[STARTUP_RECOVERY_FILE_ENV] = path
    return path


def _is_pid_dead(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def _reclaim_stale_manifest(path: str, claimed_path: str) -> bool:
    parent_dir = os.path.dirname(path) or "."
    prefix = f"{os.path.basename(path)}.claimed-"
    try:
        entries = os.listdir(parent_dir)
    except OSError:
        return False

    for entry in entries:
        if not entry.startswith(prefix):
            continue
        pid_str = entry.removeprefix(prefix)
        try:
            pid = int(pid_str)
        except ValueError:
            continue
        if not _is_pid_dead(pid):
            continue
        stale_path = os.path.join(parent_dir, entry)
        try:
            os.replace(stale_path, claimed_path)
        except FileNotFoundError:
            continue
        return True

    return False


def claim_startup_recovery_manifest() -> tuple[str | None, list[InterruptedPullRequest]]:
    """Atomically claim the startup recovery manifest so one live worker owns it until recovery finishes."""
    path = os.environ.get(STARTUP_RECOVERY_FILE_ENV)
    if not path:
        return None, []

    claimed_path = f"{path}.claimed-{os.getpid()}"
    try:
        os.replace(path, claimed_path)
    except FileNotFoundError:
        if not _reclaim_stale_manifest(path=path, claimed_path=claimed_path):
            return None, []

    try:
        with open(claimed_path, encoding="utf-8") as fh:
            raw_items = json.load(fh)
        if not isinstance(raw_items, list):
            get_logger_with_params().error(
                f"Startup recovery manifest {claimed_path} has unexpected root type {type(raw_items).__name__}"
            )
            with contextlib.suppress(FileNotFoundError):
                os.unlink(claimed_path)
            return None, []
        interrupted_prs: list[InterruptedPullRequest] = []
        for entry in raw_items:
            checks = [
                InterruptedCheckRun(
                    check_name=str(check["check_name"]),
                    check_run_id=int(check["check_run_id"]),
                )
                for check in entry["checks"]
            ]
            interrupted_prs.append(
                InterruptedPullRequest(
                    repository=str(entry["repository"]),
                    pr_number=int(entry["pr_number"]),
                    head_sha=str(entry["head_sha"]),
                    checks=checks,
                )
            )
    except Exception:
        get_logger_with_params().exception(f"Failed to read startup recovery manifest {claimed_path}")
        with contextlib.suppress(FileNotFoundError):
            os.unlink(claimed_path)
        return None, []

    if not interrupted_prs:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(claimed_path)
        return None, []

    return claimed_path, interrupted_prs


async def _conclude_single_check_run(
    github_webhook: GithubWebhook,
    head_sha: str,
    check_name: str,
    conclusion: str,
    title: str,
    summary: str,
) -> None:
    run_key = (head_sha, check_name)
    check_run_obj = github_webhook.active_check_runs.get(run_key)
    if check_run_obj is None:
        return

    try:
        await github_api_call(
            check_run_obj.edit,
            status="completed",
            conclusion=conclusion,
            output={"title": title, "summary": summary},
            logger=github_webhook.logger,
            log_prefix=github_webhook.log_prefix,
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        github_webhook.logger.exception(
            f"{github_webhook.log_prefix} Failed to conclude check run '{check_name}' as {conclusion}"
        )
        return

    github_webhook.active_check_runs.pop(run_key, None)


async def _fail_unseeded_check_runs(
    item: InterruptedPullRequest,
    logger: logging.Logger,
) -> None:
    """Fallback to fail interrupted check runs directly via the GitHub App API when GithubWebhook setup fails."""
    repo_short_name = item.repository.rsplit("/", maxsplit=1)[-1]
    log_prefix = f"[startup-recovery] {item.repository} [PR:{item.pr_number}]"
    try:
        config = Config(repository=repo_short_name, logger=logger)
        app_api = await github_api_call(
            get_repository_github_app_api,
            config_=config,
            repository_name=item.repository,
            logger=logger,
            log_prefix=log_prefix,
        )
        if not app_api:
            logger.error(f"{log_prefix} Fallback failed: GitHub App API unavailable")
            return
        app_repo = await github_api_call(
            app_api.get_repo,
            item.repository,
            logger=logger,
            log_prefix=log_prefix,
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception(f"{log_prefix} Fallback failed to initialize GitHub App repository client")
        return

    for check in item.checks:
        try:
            check_run_obj = await github_api_call(
                app_repo.get_check_run,
                check.check_run_id,
                logger=logger,
                log_prefix=log_prefix,
            )
            await github_api_call(
                check_run_obj.edit,
                status="completed",
                conclusion=FAILURE_STR,
                output={
                    "title": "Startup recovery failed",
                    "summary": (
                        "Automatic startup recovery could not initialize repository clients for this check run. "
                        "Run `/retest` (or `/check-can-merge` for `can-be-merged`) to trigger it manually."
                    ),
                },
                logger=logger,
                log_prefix=log_prefix,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                f"{log_prefix} Fallback failed to conclude check run '{check.check_name}' (id={check.check_run_id})"
            )


async def _conclude_remaining_check_runs(
    github_webhook: GithubWebhook,
    head_sha: str,
    conclusion: str,
    title: str,
    summary: str,
) -> None:
    remaining_names = [check_name for (sha, check_name) in list(github_webhook.active_check_runs) if sha == head_sha]
    for check_name in remaining_names:
        await _conclude_single_check_run(
            github_webhook=github_webhook,
            head_sha=head_sha,
            check_name=check_name,
            conclusion=conclusion,
            title=title,
            summary=summary,
        )


async def _seed_active_check_runs(
    github_webhook: GithubWebhook,
    head_sha: str,
    checks: list[InterruptedCheckRun],
) -> dict[str, str]:
    seeded_statuses: dict[str, str] = {}
    for check in checks:
        try:
            check_run_obj = await github_api_call(
                github_webhook.repository_by_github_app.get_check_run,
                check.check_run_id,
                logger=github_webhook.logger,
                log_prefix=github_webhook.log_prefix,
            )
            live_status = await github_api_call(
                getattr,
                check_run_obj,
                "status",
                logger=github_webhook.logger,
                log_prefix=github_webhook.log_prefix,
            )
            live_external_id = await github_api_call(
                getattr,
                check_run_obj,
                "external_id",
                logger=github_webhook.logger,
                log_prefix=github_webhook.log_prefix,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            github_webhook.logger.exception(
                f"{github_webhook.log_prefix} Failed to fetch check run '{check.check_name}' "
                f"(id={check.check_run_id}) for startup recovery"
            )
            continue

        if live_status not in (IN_PROGRESS_STR, QUEUED_STR):
            github_webhook.logger.info(
                f"{github_webhook.log_prefix} Check run '{check.check_name}' (id={check.check_run_id}) "
                f"is already {live_status}; skipping startup recovery"
            )
            continue

        if live_external_id == STARTUP_RECOVERED_EXTERNAL_ID:
            github_webhook.logger.warning(
                f"{github_webhook.log_prefix} Check run '{check.check_name}' (id={check.check_run_id}) "
                f"was already recovered once; marking as {FAILURE_STR} to prevent restart loop"
            )
            try:
                await github_api_call(
                    check_run_obj.edit,
                    status="completed",
                    conclusion=FAILURE_STR,
                    output={
                        "title": f"{check.check_name} interrupted by server restart",
                        "summary": "Automatic startup recovery already ran once for this check run.",
                        "text": (
                            f"The webhook server restarted again while `{check.check_name}` was in progress. "
                            "Automatic recovery is limited to one retry to prevent crash loops. "
                            f"Run `/retest {check.check_name}` (or `/check-can-merge` for `can-be-merged`) "
                            "to trigger it manually."
                        ),
                    },
                    logger=github_webhook.logger,
                    log_prefix=github_webhook.log_prefix,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                github_webhook.logger.exception(
                    f"{github_webhook.log_prefix} Failed to fail circuit-broken check run "
                    f"'{check.check_name}' (id={check.check_run_id})"
                )
            continue

        github_webhook.active_check_runs[(head_sha, check.check_name)] = check_run_obj
        seeded_statuses[check.check_name] = str(live_status)

    return seeded_statuses


async def _recover_pull_request(item: InterruptedPullRequest, semaphore: asyncio.Semaphore) -> None:
    async with semaphore:
        repo_short_name = item.repository.rsplit("/", maxsplit=1)[-1]
        logger = get_logger_with_params(repository_name=repo_short_name)
        hook_data: dict[str, Any] = {
            "repository": {
                "name": repo_short_name,
                "full_name": item.repository,
            }
        }
        headers = Headers({
            "X-GitHub-Event": "startup_recovery",
            "X-GitHub-Delivery": f"startup-recovery-{item.pr_number}",
        })

        try:
            github_webhook = await asyncio.to_thread(
                GithubWebhook,
                hook_data=hook_data,
                headers=headers,
                logger=logger,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                f"Startup recovery failed to initialize GithubWebhook for {item.repository} PR #{item.pr_number}"
            )
            await _fail_unseeded_check_runs(item=item, logger=logger)
            return

        cancelled = False
        try:
            if not getattr(github_webhook, "repository", None) or not getattr(
                github_webhook, "repository_by_github_app", None
            ):
                logger.error(
                    f"Startup recovery missing repository API clients for {item.repository} PR #{item.pr_number}"
                )
                await _fail_unseeded_check_runs(item=item, logger=logger)
                return

            # Pre-seed active_check_runs before PR verification/cloning so the orphan safety net
            # concludes every queued check run even if a later bootstrap step fails.
            seeded_statuses = await _seed_active_check_runs(
                github_webhook=github_webhook,
                head_sha=item.head_sha,
                checks=item.checks,
            )
            if not any(sha == item.head_sha for sha, _ in github_webhook.active_check_runs):
                github_webhook.logger.warning(
                    f"{github_webhook.log_prefix} No recoverable check runs fetched for PR #{item.pr_number}"
                )
                return

            pull_request = await github_api_call(
                github_webhook.repository.get_pull,
                item.pr_number,
                logger=github_webhook.logger,
                log_prefix=github_webhook.log_prefix,
            )
            github_webhook.pull_request = pull_request
            github_webhook.log_prefix = github_webhook.prepare_log_prefix(pull_request=pull_request)

            pr_state, live_head_sha, live_base_ref, live_base_sha, pr_author = await asyncio.gather(
                github_api_call(
                    lambda: pull_request.state,
                    logger=github_webhook.logger,
                    log_prefix=github_webhook.log_prefix,
                ),
                github_api_call(
                    lambda: pull_request.head.sha,
                    logger=github_webhook.logger,
                    log_prefix=github_webhook.log_prefix,
                ),
                github_api_call(
                    lambda: pull_request.base.ref,
                    logger=github_webhook.logger,
                    log_prefix=github_webhook.log_prefix,
                ),
                github_api_call(
                    lambda: pull_request.base.sha,
                    logger=github_webhook.logger,
                    log_prefix=github_webhook.log_prefix,
                ),
                github_api_call(
                    lambda: pull_request.user.login,
                    logger=github_webhook.logger,
                    log_prefix=github_webhook.log_prefix,
                ),
            )

            if pr_state != "open" or live_head_sha != item.head_sha:
                reason = (
                    f"Pull request #{item.pr_number} is no longer open (state={pr_state})."
                    if pr_state != "open"
                    else f"Pull request #{item.pr_number} head moved from {item.head_sha[:7]} to {live_head_sha[:7]}."
                )
                github_webhook.logger.info(
                    f"{github_webhook.log_prefix} Cancelling startup recovery for PR #{item.pr_number}: {reason}"
                )
                await _conclude_remaining_check_runs(
                    github_webhook=github_webhook,
                    head_sha=item.head_sha,
                    conclusion="cancelled",
                    title="Startup recovery cancelled",
                    summary=reason,
                )
                return

            supported_retests = set(github_webhook.current_pull_request_supported_retest)
            runnable: list[str] = []
            run_can_be_merged = False
            unsupported: list[str] = []

            for check in item.checks:
                if (item.head_sha, check.check_name) not in github_webhook.active_check_runs:
                    continue
                if check.check_name == CAN_BE_MERGED_STR:
                    run_can_be_merged = True
                elif check.check_name in supported_retests:
                    if check.check_name not in runnable:
                        runnable.append(check.check_name)
                else:
                    unsupported.append(check.check_name)

            for check_name in unsupported:
                await _conclude_single_check_run(
                    github_webhook=github_webhook,
                    head_sha=item.head_sha,
                    check_name=check_name,
                    conclusion="cancelled",
                    title=f"{check_name} not configured",
                    summary=(
                        f"Check `{check_name}` is no longer configured or supported for this repository "
                        "and was cancelled during startup recovery."
                    ),
                )

            if not runnable and not run_can_be_merged:
                return

            api_users = await github_webhook.get_api_users()
            github_webhook.api_users = {user.lower() for user in api_users if user}
            github_webhook.auto_verified_and_merged_users.extend(user for user in api_users if user is not None)

            if not github_webhook.app_bot_login:
                try:
                    app_slug = await github_api_call(
                        get_github_app_slug,
                        github_webhook.config,
                        logger=github_webhook.logger,
                        log_prefix=github_webhook.log_prefix,
                    )
                    github_webhook.app_bot_login = f"{app_slug}[bot]"
                except asyncio.CancelledError:
                    raise
                except Exception:
                    github_webhook.logger.exception(
                        f"{github_webhook.log_prefix} Failed to get app bot login during startup recovery"
                    )

            await github_webhook._build_trusted_committers(api_users=api_users)

            last_commit = await github_api_call(
                github_webhook.repository.get_commit,
                item.head_sha,
                logger=github_webhook.logger,
                log_prefix=github_webhook.log_prefix,
            )
            github_webhook.last_commit = last_commit
            github_webhook.parent_committer = pr_author
            github_webhook.last_committer = await github_api_call(
                lambda: getattr(last_commit.committer, "login", "unknown") or "unknown",
                logger=github_webhook.logger,
                log_prefix=github_webhook.log_prefix,
            )
            github_webhook.last_committer_id = await github_api_call(
                lambda: getattr(last_commit.committer, "id", 0),
                logger=github_webhook.logger,
                log_prefix=github_webhook.log_prefix,
            )
            github_webhook.pr_base_ref = live_base_ref
            github_webhook.pr_base_sha = live_base_sha
            github_webhook.pr_head_sha = live_head_sha

            await github_webhook._clone_repository(pull_request=pull_request)
            pr_ref = f"refs/remotes/origin/pr/{item.pr_number}"
            rc, out, err = await run_command(
                command=f"git -C {shlex.quote(github_webhook.clone_repo_dir)} rev-parse {pr_ref}",
                log_prefix=github_webhook.log_prefix,
            )
            if not rc:
                raise RuntimeError(
                    f"Failed to verify fetched PR ref {pr_ref} in {github_webhook.clone_repo_dir}: {err.strip()}"
                )
            fetched_pr_sha = out.strip()
            if fetched_pr_sha != item.head_sha:
                github_webhook.logger.warning(
                    f"{github_webhook.log_prefix} Fetched PR ref {pr_ref} ({fetched_pr_sha[:7]}) does not match "
                    f"expected head SHA {item.head_sha[:7]}; cancelling stale startup recovery"
                )
                await _conclude_remaining_check_runs(
                    github_webhook=github_webhook,
                    head_sha=item.head_sha,
                    conclusion="cancelled",
                    title="Startup recovery cancelled",
                    summary="Pull request head commit changed during clone; skipping stale recovery.",
                )
                return

            owners_file_handler = await OwnersFileHandler(github_webhook=github_webhook).initialize()

            # Stamp check runs only after full setup/cloning and right before execution so a
            # setup failure or pre-execution crash never burns the 1-retry startup recovery budget.
            to_stamp = list(runnable)
            if run_can_be_merged:
                to_stamp.append(CAN_BE_MERGED_STR)

            stamped_runnable: list[str] = []
            stamped_can_be_merged = False
            for check_name in to_stamp:
                check_run_obj = github_webhook.active_check_runs.get((item.head_sha, check_name))
                if check_run_obj is None:
                    continue
                stamp_status = QUEUED_STR if seeded_statuses.get(check_name) == QUEUED_STR else IN_PROGRESS_STR
                try:
                    await github_api_call(
                        check_run_obj.edit,
                        status=stamp_status,
                        external_id=STARTUP_RECOVERED_EXTERNAL_ID,
                        output={
                            "title": f"{check_name} restarting after server restart",
                            "summary": (
                                f"Webhook server restarted while `{check_name}` was in progress; "
                                "re-executing automatically."
                            ),
                        },
                        logger=github_webhook.logger,
                        log_prefix=github_webhook.log_prefix,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    github_webhook.logger.exception(
                        f"{github_webhook.log_prefix} Failed to stamp check run '{check_name}' for startup recovery"
                    )
                    continue
                if check_name == CAN_BE_MERGED_STR:
                    stamped_can_be_merged = True
                else:
                    stamped_runnable.append(check_name)

            runnable = stamped_runnable
            run_can_be_merged = stamped_can_be_merged
            if not runnable and not run_can_be_merged:
                return

            if runnable:
                runner_handler = RunnerHandler(
                    github_webhook=github_webhook,
                    owners_file_handler=owners_file_handler,
                )
                try:
                    await runner_handler.run_retests(supported_retests=runnable, pull_request=pull_request)
                except asyncio.CancelledError:
                    current_task = asyncio.current_task()
                    if current_task is not None and current_task.cancelling() > 0:
                        raise
                    github_webhook.logger.info(
                        f"{github_webhook.log_prefix} Recovered retest task was superseded while worker is active; "
                        "concluding remaining recovered checks as cancelled"
                    )
                    for check_name in runnable:
                        await _conclude_single_check_run(
                            github_webhook=github_webhook,
                            head_sha=item.head_sha,
                            check_name=check_name,
                            conclusion="cancelled",
                            title=f"{check_name} superseded",
                            summary=f"Recovered `{check_name}` run was superseded by a newer live request.",
                        )

            if run_can_be_merged:
                pull_request_handler = PullRequestHandler(
                    github_webhook=github_webhook,
                    owners_file_handler=owners_file_handler,
                )
                await pull_request_handler.check_if_can_be_merged(pull_request=pull_request)

        except asyncio.CancelledError:
            cancelled = True
            raise
        except Exception:
            github_webhook.logger.exception(
                f"{github_webhook.log_prefix} Startup recovery failed for {item.repository} PR #{item.pr_number}"
            )
        finally:
            try:
                if not cancelled:
                    await _conclude_remaining_check_runs(
                        github_webhook=github_webhook,
                        head_sha=item.head_sha,
                        conclusion=FAILURE_STR,
                        title="Startup recovery failed",
                        summary=(
                            "Automatic startup recovery did not produce a final result for this check run. "
                            "Run `/retest` (or `/check-can-merge` for `can-be-merged`) to trigger it manually."
                        ),
                    )
            finally:
                await github_webhook.cleanup()


async def recover_interrupted_pull_requests(
    interrupted_prs: list[InterruptedPullRequest],
    max_concurrency: int = 3,
    manifest_path: str | None = None,
) -> None:
    """Re-execute check runs interrupted by a server restart with bounded concurrency."""
    completed_normally = False
    try:
        if not interrupted_prs:
            completed_normally = True
            return

        logger = get_logger_with_params()
        logger.info(
            f"Starting recovery for {len(interrupted_prs)} pull request(s) with max_concurrency={max_concurrency}"
        )
        semaphore = asyncio.Semaphore(max_concurrency)
        results = await asyncio.gather(
            *(_recover_pull_request(item=item, semaphore=semaphore) for item in interrupted_prs),
            return_exceptions=True,
        )
        for item, result in zip(interrupted_prs, results, strict=True):
            if isinstance(result, asyncio.CancelledError):
                raise result
            if isinstance(result, BaseException):
                logger.error(
                    f"Unhandled exception recovering {item.repository} PR #{item.pr_number}: {result}",
                    exc_info=(type(result), result, result.__traceback__),
                )
        logger.info(f"Completed startup recovery for {len(interrupted_prs)} pull request(s)")
        completed_normally = True
    except asyncio.CancelledError:
        if manifest_path:
            base_path, sep, _ = manifest_path.rpartition(".claimed-")
            if sep and base_path:
                with contextlib.suppress(OSError):
                    os.replace(manifest_path, base_path)
        raise
    finally:
        if manifest_path and completed_normally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(manifest_path)
