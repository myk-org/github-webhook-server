from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from typing import Any

import github

from webhook_server.libs.config import Config
from webhook_server.utils.github_repository_settings import (
    InterruptedPullRequest,
    collect_interrupted_check_runs,
    set_repositories_settings,
)
from webhook_server.utils.helpers import get_api_with_highest_rate_limit, get_logger_with_params
from webhook_server.utils.webhook import create_webhook

LOGGER = get_logger_with_params()


def get_repository_api(repository: str) -> tuple[str, github.Github | None, str]:
    config = Config(repository=repository, logger=LOGGER)
    github_api, _, selected = get_api_with_highest_rate_limit(config=config, repository_name=repository)
    # Selection returns the probe; this function's contract is the login alone.
    api_user = selected.login if selected is not None else ""
    return repository, github_api, api_user


async def repository_and_webhook_settings(webhook_secret: str | None = None) -> list[InterruptedPullRequest]:
    config = Config(logger=LOGGER)
    apis_dict: dict[str, dict[str, Any]] = {}

    apis: list[Future[tuple[str, github.Github | None, str]]] = []
    with ThreadPoolExecutor() as executor:
        for repo, _ in config.root_data["repositories"].items():
            apis.append(
                executor.submit(
                    get_repository_api,
                    **{"repository": repo},
                )
            )

        for result in as_completed(apis):
            repository, github_api, api_user = result.result()
            apis_dict[repository] = {"api": github_api, "user": api_user}

    LOGGER.debug(f"Repositories APIs: {apis_dict}")

    await set_repositories_settings(config=config, apis_dict=apis_dict)
    interrupted_prs = collect_interrupted_check_runs(repo_config=config, apis_dict=apis_dict)
    create_webhook(config=config, apis_dict=apis_dict, secret=webhook_secret)
    return interrupted_prs
