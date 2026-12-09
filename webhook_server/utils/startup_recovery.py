import asyncio
import threading
from typing import Any

from starlette.datastructures import Headers

from webhook_server.libs.github_api import GithubWebhook
from webhook_server.libs.handlers.owners_files_handler import OwnersFileHandler
from webhook_server.libs.handlers.pull_request_handler import PullRequestHandler
from webhook_server.libs.handlers.runner_handler import RunnerHandler
from webhook_server.utils.constants import CAN_BE_MERGED_STR, FAILURE_STR
from webhook_server.utils.github_repository_settings import (
    InterruptedCheckRun,
    InterruptedPullRequest,
    get_github_app_slug,
)
from webhook_server.utils.github_retry import github_api_call
from webhook_server.utils.helpers import get_logger_with_params

__all__ = [
    "InterruptedCheckRun",
    "InterruptedPullRequest",
    "recover_interrupted_pull_requests",
    "start_startup_recovery",
]


async def _conclude_single_check_run(
    github_webhook: GithubWebhook,
    head_sha: str,
    check_name: str,
    conclusion: str,
    title: str,
    summary: str,
) -> None:
    run_key = (head_sha, check_name)
    check_run_obj = github_webhook.active_check_runs.pop(run_key, None)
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
) -> None:
    for check in checks:
        try:
            check_run_obj = await github_api_call(
                github_webhook.repository_by_github_app.get_check_run,
                check.check_run_id,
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
        github_webhook.active_check_runs[(head_sha, check.check_name)] = check_run_obj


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
            return

        try:
            if not getattr(github_webhook, "repository", None) or not getattr(
                github_webhook, "repository_by_github_app", None
            ):
                logger.error(
                    f"Startup recovery missing repository API clients for {item.repository} PR #{item.pr_number}"
                )
                return

            # Pre-seed active_check_runs before PR verification/cloning so the orphan safety net
            # concludes every queued check run even if a later bootstrap step fails.
            await _seed_active_check_runs(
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
            owners_file_handler = await OwnersFileHandler(github_webhook=github_webhook).initialize()

            if runnable:
                runner_handler = RunnerHandler(
                    github_webhook=github_webhook,
                    owners_file_handler=owners_file_handler,
                )
                await runner_handler.run_retests(supported_retests=runnable, pull_request=pull_request)

            if run_can_be_merged:
                pull_request_handler = PullRequestHandler(
                    github_webhook=github_webhook,
                    owners_file_handler=owners_file_handler,
                )
                await pull_request_handler.check_if_can_be_merged(pull_request=pull_request)

        except asyncio.CancelledError:
            raise
        except Exception:
            github_webhook.logger.exception(
                f"{github_webhook.log_prefix} Startup recovery failed for {item.repository} PR #{item.pr_number}"
            )
        finally:
            try:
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
) -> None:
    """Re-execute check runs interrupted by a server restart with bounded concurrency."""
    if not interrupted_prs:
        return

    logger = get_logger_with_params()
    logger.info(f"Starting recovery for {len(interrupted_prs)} pull request(s) with max_concurrency={max_concurrency}")
    semaphore = asyncio.Semaphore(max_concurrency)
    results = await asyncio.gather(
        *(_recover_pull_request(item=item, semaphore=semaphore) for item in interrupted_prs),
        return_exceptions=True,
    )
    for item, result in zip(interrupted_prs, results, strict=True):
        if isinstance(result, asyncio.CancelledError):
            raise result
        if isinstance(result, BaseException):
            logger.error(f"Unhandled exception recovering {item.repository} PR #{item.pr_number}: {result}")
    logger.info(f"Completed startup recovery for {len(interrupted_prs)} pull request(s)")


def start_startup_recovery(interrupted_prs: list[InterruptedPullRequest]) -> threading.Thread | None:
    """Start a single daemon thread to recover interrupted check runs without blocking server startup."""
    if not interrupted_prs:
        return None

    logger = get_logger_with_params()
    logger.info(f"Launching startup recovery background thread for {len(interrupted_prs)} pull request(s)")

    def _run_recovery() -> None:
        try:
            asyncio.run(recover_interrupted_pull_requests(interrupted_prs))
        except Exception:
            logger.exception("Startup recovery background thread failed")

    thread = threading.Thread(target=_run_recovery, name="startup-recovery", daemon=True)
    thread.start()
    return thread
