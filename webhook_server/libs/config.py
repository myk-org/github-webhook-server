import os
from logging import Logger
from typing import Any

import github
import yaml
from github.GithubException import UnknownObjectException
from github.Repository import Repository
from simple_logger.logger import get_logger

from webhook_server.utils.constants import CONFIGURABLE_LABEL_CATEGORIES
from webhook_server.utils.masking import attach_masking, config_secret_values


class Config:
    def __init__(
        self,
        logger: Logger | None = None,
        repository: str | None = None,
    ) -> None:
        # Mask on from the first line; the token values are unknown until the file loads,
        # so reapply once they are (see _apply_masking).
        self.logger = attach_masking(logger or get_logger(name="config", mask_sensitive=True), mask_sensitive=True)
        self.data_dir: str = os.environ.get("WEBHOOK_SERVER_DATA_DIR", "/home/podman/data")
        self.config_path: str = os.path.join(self.data_dir, "config.yaml")
        self.repository = repository
        self.exists()
        self.repositories_exists()
        self.validate_labels_config()
        self.validate_max_concurrent_checks()
        self._apply_masking()

    def _apply_masking(self) -> None:
        """Honour mask-sensitive-data and mask the secret values now that config is loaded.

        The config logger is created before the file is read, so it starts masked but with
        no known token values; this runs once ``github-tokens`` and friends are available.
        """
        self.logger = attach_masking(
            self.logger,
            mask_sensitive=bool(self.get_value("mask-sensitive-data", return_on_none=True)),
            secrets=config_secret_values(self),
        )

    def exists(self) -> None:
        if not os.path.isfile(self.config_path):
            raise FileNotFoundError(f"Config file {self.config_path} not found")

    def repositories_exists(self) -> None:
        if not self.root_data.get("repositories"):
            raise ValueError(f"Config {self.config_path} does not have `repositories`")

    def validate_labels_config(self) -> None:
        """Validate enabled-labels configuration against allowed categories.

        Raises:
            ValueError: If any label category in enabled-labels is not valid.
        """
        data = self.root_data

        # Check global labels config
        if "labels" in data and "enabled-labels" in data["labels"]:
            enabled_labels = set(data["labels"]["enabled-labels"])
            invalid = enabled_labels - CONFIGURABLE_LABEL_CATEGORIES
            if invalid:
                raise ValueError(
                    f"Invalid label categories in enabled-labels: {sorted(invalid)}. "
                    f"Valid categories: {sorted(CONFIGURABLE_LABEL_CATEGORIES)}"
                )

        # Check repository-level labels config
        for repo_name, repo_config in data.get("repositories", {}).items():
            if isinstance(repo_config, dict) and "labels" in repo_config:
                if "enabled-labels" in repo_config["labels"]:
                    enabled_labels = set(repo_config["labels"]["enabled-labels"])
                    invalid = enabled_labels - CONFIGURABLE_LABEL_CATEGORIES
                    if invalid:
                        raise ValueError(
                            f"Invalid label categories in enabled-labels for repository '{repo_name}': "
                            f"{sorted(invalid)}. Valid categories: {sorted(CONFIGURABLE_LABEL_CATEGORIES)}"
                        )

    def validate_max_concurrent_checks(self) -> None:
        """Validate max-concurrent-checks if present in global config.

        Raises:
            ValueError: If max-concurrent-checks is not an integer >= 1.
        """
        raw = self.root_data.get("max-concurrent-checks")
        if raw is None:
            return
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
            raise ValueError(f"Invalid max-concurrent-checks value {raw!r}: must be an integer >= 1")

    @property
    def root_data(self) -> dict[str, Any]:
        try:
            with open(self.config_path) as fd:
                return yaml.safe_load(fd) or {}
        except FileNotFoundError:
            # Since existence is validated in __init__, this indicates a race condition.
            # Re-raise to propagate the error rather than returning empty dict.
            self.logger.exception(f"Config file not found: {self.config_path}")
            raise
        except yaml.YAMLError:
            self.logger.exception(f"Config file has invalid YAML syntax: {self.config_path}")
            raise
        except PermissionError:
            self.logger.exception(f"Permission denied reading config file: {self.config_path}")
            raise
        except Exception:
            self.logger.exception(f"Failed to load config file {self.config_path}")
            raise

    @property
    def repository_data(self) -> dict[str, Any]:
        return self.root_data["repositories"].get(self.repository, {})

    def repository_local_data(
        self,
        github_api: github.Github,
        repository_full_name: str,
        *,
        raise_on_error: bool = False,
        repository: Repository | None = None,
    ) -> dict[str, Any]:
        """
        Get repository-specific configuration from .github-webhook-server.yaml file.

        Reads configuration from the repository's .github-webhook-server.yaml file,
        which takes precedence over global config.yaml settings.

        Args:
            github_api: PyGithub API instance for repository access
            repository_full_name: Full repository name (owner/repo-name)
            raise_on_error: Re-raise transient fetch failures (rate limit, network, 5xx) instead of
                swallowing them into an empty dict. A missing file (UnknownObjectException) is not
                an error and returns `{}` either way. Startup callers use this so an incomplete read
                is never mistaken for "no repo-local config".
            repository: already-fetched repository for the same client and full name. GithubWebhook
                resolves it once per webhook and then needs it only for get_contents(); passing it
                in avoids a second identical get_repo() call - one core request saved per webhook,
                per repository. Callers that have not fetched it can omit it.

        Returns:
            Dictionary containing repository configuration, or empty dict if file not found

        Raises:
            yaml.YAMLError: If repository config file has invalid YAML syntax
        """
        if self.repository and repository_full_name:
            try:
                # Directly use github_api.get_repo instead of importing get_github_repo_api
                # to avoid circular dependency with helpers.py. Reuses the caller's repository
                # when one is supplied, which saves a core request per webhook.
                self.logger.debug(f"Get GitHub API for repository {repository_full_name}")
                repo = repository if repository is not None else github_api.get_repo(repository_full_name)
                try:
                    _path = repo.get_contents(".github-webhook-server.yaml")
                except UnknownObjectException:
                    return {}

                config_file = _path[0] if isinstance(_path, list) else _path
                repo_config = yaml.safe_load(config_file.decoded_content)
                return repo_config

            except UnknownObjectException:
                # File genuinely absent, not a failure
                return {}

            except yaml.YAMLError:
                self.logger.exception(f"Repository {repository_full_name} config has invalid YAML syntax")
                raise

            except Exception:
                if raise_on_error:
                    self.logger.exception(
                        f"Repository {repository_full_name} config file could not be read, it is NOT absent"
                    )
                    raise
                self.logger.exception(f"Repository {repository_full_name} config file not found or error")
                return {}

        self.logger.error("self.repository or self.repository_full_name is not defined")
        return {}

    def get_value(self, value: str, return_on_none: Any = None, extra_dict: dict[str, Any] | None = None) -> Any:
        """
        Get value from config

        Supports dot notation for nested values (e.g., "docker.username", "pypi.token")

        Order of getting value:
            1. Local repository file (.github-webhook-server.yaml)
            2. Repository level global config file (config.yaml)
            3. Root level global config file (config.yaml)
        """
        if extra_dict:
            result = self._get_nested_value(value, extra_dict)
            if result is not None:
                return result

        for scope in (self.repository_data, self.root_data):
            result = self._get_nested_value(value, scope)
            if result is not None:
                return result

        return return_on_none

    def _get_nested_value(self, key: str, data: dict[str, Any]) -> Any:
        """
        Get value from nested dict using dot notation.

        Args:
            key: Key with optional dot notation (e.g., "docker.username", "pypi.token")
            data: Dictionary to search

        Returns:
            Value if found, None otherwise
        """
        keys = key.split(".")
        current = data

        for k in keys:
            if isinstance(current, dict) and k in current:
                current = current[k]
            else:
                return None

        return current
