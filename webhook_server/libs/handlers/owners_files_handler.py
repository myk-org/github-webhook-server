from __future__ import annotations

import asyncio
import shlex
from collections.abc import Coroutine
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml
from asyncstdlib import functools
from github.GithubException import GithubException
from github.NamedUser import NamedUser
from github.PaginatedList import PaginatedList
from github.Permissions import Permissions
from github.PullRequest import PullRequest
from github.Repository import Repository

from webhook_server.utils.constants import COMMAND_ADD_ALLOWED_USER_STR, PR_BASE_REF_NAME, ROOT_APPROVERS_KEY
from webhook_server.utils.github_retry import github_api_call
from webhook_server.utils.helpers import run_command

if TYPE_CHECKING:
    from webhook_server.libs.github_api import GithubWebhook

GITHUB_PR_FILES_API_LIMIT: int = 3000


class OwnersFileHandler:
    def __init__(self, github_webhook: GithubWebhook) -> None:
        self.github_webhook = github_webhook
        self.logger = self.github_webhook.logger
        self.log_prefix: str = self.github_webhook.log_prefix
        self.repository: Repository = self.github_webhook.repository

    @staticmethod
    def _normalized_login(user: str) -> str:
        """Normalize a GitHub login for comparison (strip @, trim, casefold)."""
        return user.lstrip("@").strip().casefold()

    async def initialize(self) -> OwnersFileHandler:
        """Initialize handler with PR data (optimized with parallel operations).

        Phase 1: Fetch independent data in parallel (changed files + OWNERS data)
        Phase 2: Process derived data in parallel (approvers + reviewers)
        """

        # Phase 1: Parallel data fetching - independent GitHub API operations
        self.changed_files, self.all_repository_approvers_and_reviewers = await asyncio.gather(
            self.list_changed_files(),
            self.get_all_repository_approvers_and_reviewers(),
        )

        # Phase 2: Parallel data processing - all depend on phase 1 but independent of each other
        (
            self.all_repository_approvers,
            self.all_repository_reviewers,
            self.all_pull_request_approvers,
            self.all_pull_request_reviewers,
        ) = await asyncio.gather(
            self.get_all_repository_approvers(),
            self.get_all_repository_reviewers(),
            self.get_all_pull_request_approvers(),
            self.get_all_pull_request_reviewers(),
        )

        return self

    def _ensure_initialized(self) -> None:
        if not hasattr(self, "changed_files"):
            raise RuntimeError("OwnersFileHandler.initialize() must be called before using this method")

    @property
    def root_reviewers(self) -> list[str]:
        self._ensure_initialized()

        _reviewers = self.all_repository_approvers_and_reviewers.get(".", {}).get("reviewers", [])
        self.logger.debug(f"{self.log_prefix} ROOT Reviewers: {_reviewers}")
        return _reviewers

    @property
    def root_approvers(self) -> list[str]:
        self._ensure_initialized()

        _approvers = self.all_repository_approvers_and_reviewers.get(".", {}).get("approvers", [])
        self.logger.debug(f"{self.log_prefix} ROOT Approvers: {_approvers}")
        return _approvers

    async def is_root_approver(self, username: str) -> bool:
        """Case-insensitive: OWNERS logins are hand-written, GitHub logins are not case-sensitive."""
        return self._normalized_login(username) in {
            self._normalized_login(_approver) for _approver in self.root_approvers
        }

    @property
    def allowed_users(self) -> list[str]:
        self._ensure_initialized()

        _allowed_users = self.all_repository_approvers_and_reviewers.get(".", {}).get("allowed-users", [])
        # Strip leading @ so OWNERS entries match GitHub login format
        normalized = [user.lstrip("@") for user in _allowed_users]
        self.logger.debug(f"{self.log_prefix} ROOT allowed users: {normalized}")
        return normalized

    async def _read_pr_snapshot(self, pull_request: PullRequest) -> tuple[str, str, int | None]:
        """Refresh PR state from GitHub and return ``(head_sha, base_ref, changed_files_count)``."""
        await github_api_call(
            pull_request.update,
            logger=self.logger,
            log_prefix=self.log_prefix,
        )
        head_sha, base_ref, changed_files_count = await github_api_call(
            lambda: (pull_request.head.sha, pull_request.base.ref, pull_request.changed_files),
            logger=self.logger,
            log_prefix=self.log_prefix,
        )
        expected_count = (
            changed_files_count
            if isinstance(changed_files_count, int) and not isinstance(changed_files_count, bool)
            else None
        )
        return head_sha, base_ref, expected_count

    async def _list_changed_files_from_api(
        self,
        pull_request: PullRequest,
        expected_head_sha: str,
        expected_base_ref: str,
    ) -> list[str]:
        """Fetch changed file paths via the GitHub API fallback with revision and completeness checks."""
        try:
            before_head_sha, before_base_ref, before_changed_files = await self._read_pr_snapshot(pull_request)

            if expected_head_sha and before_head_sha != expected_head_sha:
                error_msg = (
                    f"PR head SHA changed before GitHub API fallback: "
                    f"expected {expected_head_sha}, got {before_head_sha}"
                )
                self.logger.error(f"{self.log_prefix} {error_msg}")
                raise RuntimeError(error_msg)
            if expected_base_ref and before_base_ref != expected_base_ref:
                error_msg = (
                    f"PR base ref changed before GitHub API fallback: "
                    f"expected {expected_base_ref!r}, got {before_base_ref!r}"
                )
                self.logger.error(f"{self.log_prefix} {error_msg}")
                raise RuntimeError(error_msg)

            pr_files = await github_api_call(
                lambda: list(pull_request.get_files()),
                logger=self.logger,
                log_prefix=self.log_prefix,
            )

            after_head_sha, after_base_ref, after_changed_files = await self._read_pr_snapshot(pull_request)

            if before_head_sha != after_head_sha:
                error_msg = f"PR head SHA changed during GitHub API fallback: {before_head_sha} -> {after_head_sha}"
                self.logger.error(f"{self.log_prefix} {error_msg}")
                raise RuntimeError(error_msg)
            if before_base_ref != after_base_ref:
                error_msg = f"PR base ref changed during GitHub API fallback: {before_base_ref!r} -> {after_base_ref!r}"
                self.logger.error(f"{self.log_prefix} {error_msg}")
                raise RuntimeError(error_msg)
            if before_changed_files != after_changed_files:
                error_msg = (
                    f"PR changed_files count changed during GitHub API fallback: "
                    f"{before_changed_files} -> {after_changed_files}"
                )
                self.logger.error(f"{self.log_prefix} {error_msg}")
                raise RuntimeError(error_msg)

            changed_files = [pr_file.filename for pr_file in pr_files]

            expected_count = after_changed_files
            if expected_count is not None and len(changed_files) != expected_count:
                error_msg = (
                    f"GitHub PR files API response is incomplete/truncated: "
                    f"returned {len(changed_files)} files, expected {expected_count}"
                )
                self.logger.error(f"{self.log_prefix} {error_msg}")
                raise RuntimeError(error_msg)
            if len(changed_files) >= GITHUB_PR_FILES_API_LIMIT:
                error_msg = (
                    f"GitHub PR files API response is incomplete/truncated: "
                    f"reached {GITHUB_PR_FILES_API_LIMIT}-file API cap ({len(changed_files)} files returned)"
                )
                self.logger.error(f"{self.log_prefix} {error_msg}")
                raise RuntimeError(error_msg)

            self.logger.debug(f"{self.log_prefix} Changed files: {changed_files}")
            return changed_files
        except asyncio.CancelledError:
            raise
        except RuntimeError:
            raise
        except Exception as ex:
            error_msg = f"Unexpected error getting changed files via GitHub API fallback: {ex}"
            self.logger.exception(f"{self.log_prefix} {error_msg}")
            raise RuntimeError(error_msg) from ex

    async def list_changed_files(self) -> list[str]:
        """List changed files in the PR using git diff on cloned repository.

        Uses local git three-dot diff against the pinned live base branch ref
        (``refs/webhook/pr-base``, falling back to ``refs/remotes/origin/<base_ref>``)
        when available and the PR head is not already an ancestor of it (e.g. merged PRs),
        falling back to ``pr_base_sha`` otherwise. When three-dot diff fails with
        "no merge base" and a PullRequest object is available, falls back to the
        GitHub API (``pull_request.get_files()``) with revision and completeness
        verification instead of a two-dot diff. If the head SHA or diff base is
        unavailable, the GitHub API fallback is used directly when a pull request
        object is available.

        Returns:
            List of changed file paths relative to repository root

        Raises:
            RuntimeError: If git diff command fails without an API fallback,
                if the head commit is missing or ancestry check errors,
                or if the GitHub API fallback fails or detects a revision/completeness mismatch
            asyncio.CancelledError: Propagates cancellation (never caught)
        """
        base_sha = self.github_webhook.pr_base_sha
        head_sha = self.github_webhook.pr_head_sha
        base_ref = self.github_webhook.pr_base_ref
        clone_dir = self.github_webhook.clone_repo_dir
        pull_request = self.github_webhook.pull_request

        if not head_sha:
            if pull_request is not None:
                self.logger.warning(f"{self.log_prefix} pr_head_sha is empty, falling back to GitHub API")
                return await self._list_changed_files_from_api(
                    pull_request=pull_request,
                    expected_head_sha=head_sha,
                    expected_base_ref=base_ref,
                )
            raise RuntimeError("Cannot determine changed files: pr_head_sha is empty and no pull_request is available")

        quoted_clone_dir = shlex.quote(clone_dir)
        diff_base = base_sha
        diff_base_source = "base_sha"

        try:
            # pr_base_ref defaults to "" when no PR base ref was populated
            if base_ref:
                live_base_ref: str | None = None
                for candidate_ref in (PR_BASE_REF_NAME, f"refs/remotes/origin/{base_ref}"):
                    ref_exists, _, _ = await run_command(
                        command=(
                            f"git -C {quoted_clone_dir} rev-parse --verify --quiet --end-of-options "
                            f"{shlex.quote(candidate_ref)}"
                        ),
                        log_prefix=self.log_prefix,
                        verify_stderr=False,
                        mask_sensitive=self.github_webhook.mask_sensitive,
                        log_error=False,
                    )
                    if ref_exists:
                        live_base_ref = candidate_ref
                        break

                if live_base_ref is not None:
                    quoted_live_base_ref = shlex.quote(live_base_ref)
                    head_exists, _, _ = await run_command(
                        command=(
                            f"git -C {quoted_clone_dir} rev-parse --verify --quiet --end-of-options "
                            f"{shlex.quote(f'{head_sha}^{{commit}}')}"
                        ),
                        log_prefix=self.log_prefix,
                        verify_stderr=False,
                        mask_sensitive=self.github_webhook.mask_sensitive,
                        log_error=False,
                    )
                    if not head_exists:
                        error_msg = f"Head commit {head_sha} not found in local clone"
                        self.logger.error(f"{self.log_prefix} {error_msg}")
                        raise RuntimeError(error_msg)

                    is_ancestor, _, ancestor_err = await run_command(
                        command=(
                            f"git -C {quoted_clone_dir} merge-base --is-ancestor --end-of-options "
                            f"{shlex.quote(head_sha)} {quoted_live_base_ref}"
                        ),
                        log_prefix=self.log_prefix,
                        verify_stderr=False,
                        mask_sensitive=self.github_webhook.mask_sensitive,
                        log_error=False,
                    )
                    if not is_ancestor:
                        if ancestor_err and ancestor_err.strip():
                            error_msg = (
                                f"git merge-base --is-ancestor failed for {head_sha} against {live_base_ref}: "
                                f"{ancestor_err.strip()}"
                            )
                            self.logger.warning(f"{self.log_prefix} {error_msg}")
                            raise RuntimeError(error_msg)
                        diff_base = live_base_ref
                        diff_base_source = "live_base_ref"

            self.logger.debug(
                f"{self.log_prefix} Selected diff_base={diff_base!r} ({diff_base_source}) "
                f"for git diff against {head_sha}"
            )

            if not diff_base:
                if pull_request is not None:
                    self.logger.warning(f"{self.log_prefix} diff_base is empty, falling back to GitHub API")
                    return await self._list_changed_files_from_api(
                        pull_request=pull_request,
                        expected_head_sha=head_sha,
                        expected_base_ref=base_ref,
                    )
                raise RuntimeError(
                    "Cannot determine changed files: diff_base is empty and no pull_request is available"
                )

            git_diff_command = (
                f"git -C {quoted_clone_dir} diff --name-only --end-of-options "
                f"{shlex.quote(f'{diff_base}...{head_sha}')} --"
            )
            success, out, err = await run_command(
                command=git_diff_command,
                log_prefix=self.log_prefix,
                verify_stderr=False,
                mask_sensitive=self.github_webhook.mask_sensitive,
            )

            # If three-dot fails with "no merge base", fall back to GitHub API when PR object is available
            if not success and "no merge base" in (err or "").lower() and pull_request is not None:
                self.logger.warning(
                    f"{self.log_prefix} No merge base found for {diff_base}...{head_sha}, falling back to GitHub API"
                )
                return await self._list_changed_files_from_api(
                    pull_request=pull_request,
                    expected_head_sha=head_sha,
                    expected_base_ref=base_ref,
                )

            # Check success flag - raise if git diff failed
            if not success:
                error_msg = (
                    f"git diff command failed for {diff_base}...{head_sha}. "
                    f"stdout: {out.strip() if out else '(empty)'}, "
                    f"stderr: {err.strip() if err else '(empty)'}"
                )
                self.logger.error(f"{self.log_prefix} {error_msg}")
                raise RuntimeError(error_msg)

            # Parse output: split by newlines and filter empty lines
            changed_files = [line.strip() for line in out.splitlines() if line.strip()]

            self.logger.debug(f"{self.log_prefix} Changed files: {changed_files}")
            return changed_files

        except asyncio.CancelledError:
            # Never catch CancelledError - let it propagate
            raise

        except RuntimeError:
            # Re-raise RuntimeError from validation, git diff failure, or API fallback failure
            raise

        except Exception as ex:
            # Wrap unexpected exceptions with context
            error_msg = f"Unexpected error getting changed files via git diff for {diff_base}...{head_sha}: {ex}"
            self.logger.exception(f"{self.log_prefix} {error_msg}")
            raise RuntimeError(error_msg) from ex

    def _validate_owners_content(self, content: Any, path: str) -> bool:
        """Validate OWNERS file content structure."""
        try:
            if not isinstance(content, dict):
                raise ValueError("OWNERS file must contain a dictionary")

            for key in ["approvers", "reviewers", "allowed-users"]:
                if key in content:
                    if not isinstance(content[key], list):
                        raise ValueError(f"{key} must be a list")

                    if not all(isinstance(_elm, str) for _elm in content[key]):
                        raise ValueError(f"All {key} must be strings")

            return True

        except ValueError as e:
            self.logger.error(f"{self.log_prefix} Invalid OWNERS file {path}: {e}")
            return False

    async def _get_file_content_from_local(
        self, content_path: Path, base_path: Path | None = None
    ) -> tuple[str, str] | None:
        """Read OWNERS file from local cloned repository.

        Args:
            content_path: Path object pointing to OWNERS file in clone_repo_dir
            base_path: Base path to compute relative path from (defaults to clone_repo_dir)

        Returns:
            Tuple of (file_content, relative_path_str) or None if file is unreadable
        """
        _base_path = base_path if base_path else Path(self.github_webhook.clone_repo_dir)
        relative_path = content_path.relative_to(_base_path)
        self.logger.debug(f"{self.log_prefix} Reading OWNERS file from local clone: {relative_path}")

        try:
            # Read file content from local filesystem (wrap in thread pool for I/O)
            file_content = await asyncio.to_thread(content_path.read_text, encoding="utf-8")
            return file_content, str(relative_path)

        except OSError as ex:
            # File may have been deleted or become unreadable between rglob and read_text
            self.logger.warning(
                f"{self.log_prefix} Failed to read OWNERS file {relative_path}: {ex}. Skipping this file."
            )
            return None

        except UnicodeDecodeError as ex:
            # File has invalid encoding - log and skip to allow processing to continue
            self.logger.warning(
                f"{self.log_prefix} OWNERS file {relative_path} has invalid encoding: {ex}. Skipping this file."
            )
            return None

    def _dot_folder_allowlist(self, content: Any) -> set[str]:
        """Parse the root OWNERS `dot-folders` list into normalized dot-directory names.

        Invalid entries are logged and skipped; `.git` is never allowed.
        """
        if not isinstance(content, dict) or "dot-folders" not in content:
            return set()

        dot_folders = content["dot-folders"]
        if not isinstance(dot_folders, list):
            self.logger.error(
                f"{self.log_prefix} Invalid dot-folders value (must be a list): {type(dot_folders).__name__}"
            )
            return set()

        allowlist: set[str] = set()
        for entry in dot_folders:
            if not isinstance(entry, str):
                self.logger.error(f"{self.log_prefix} Invalid dot-folders entry (must be a string): {entry!r}")
                continue

            # Normalize: trim, drop trailing slash (a listed folder covers its whole subtree)
            folder = entry.strip().rstrip("/")
            if (
                not folder.startswith(".")
                or folder.startswith("/")
                or ".." in folder
                or any(char in folder for char in "*?[]")
                or folder == ".git"
                or folder.startswith(".git/")
            ):
                self.logger.error(f"{self.log_prefix} Ignoring invalid dot-folders entry: {entry!r}")
                continue

            allowlist.add(folder)

        self.logger.debug(f"{self.log_prefix} dot-folders allowlist: {sorted(allowlist)}")
        return allowlist

    async def get_all_repository_approvers_and_reviewers(self) -> dict[str, dict[str, Any]]:
        """Get all repository approvers and reviewers from OWNERS files.

        Reads OWNERS files from local cloned repository.
        The clone is already checked out to the base branch by _clone_repository.

        Returns:
            Dictionary mapping OWNERS file paths to their approvers and reviewers
        """
        # Dictionary mapping OWNERS file paths to their approvers and reviewers
        _owners: dict[str, dict[str, Any]] = {}
        tasks: list[Coroutine[Any, Any, Any]] = []

        max_owners_files = 1000  # Intentionally hardcoded limit to prevent runaway processing
        owners_count = 0

        # Clone is already checked out to base branch by _clone_repository

        clone_path = Path(self.github_webhook.clone_repo_dir)

        # Root OWNERS may allow OWNERS files inside specific dot-directories.
        # Missing or unparsable root OWNERS just means an empty allowlist.
        root_owners_content: Any = None
        try:
            root_owners_content = yaml.safe_load(
                await asyncio.to_thread((clone_path / "OWNERS").read_text, encoding="utf-8")
            )
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            root_owners_content = None

        # An invalid root OWNERS must not enable dot-folder discovery, same as the scan below rejects it.
        # Only validated when it actually declares `dot-folders`; without the key nothing is extracted.
        dot_folders: set[str] = set()
        if (
            isinstance(root_owners_content, dict)
            and "dot-folders" in root_owners_content
            and self._validate_owners_content(root_owners_content, "OWNERS")
        ):
            dot_folders = self._dot_folder_allowlist(root_owners_content)

        # Find all OWNERS files via filesystem walk
        self.logger.debug(f"{self.log_prefix} Finding OWNERS files in local clone")

        # Run both git commands in parallel (RULE #0)
        git_branch_cmd = f"git -C {shlex.quote(str(clone_path))} branch --show-current"
        git_log_cmd = f"git -C {shlex.quote(str(clone_path))} log -1 --format=%H%x20%s -- OWNERS"

        branch_task = run_command(
            command=git_branch_cmd,
            log_prefix=self.log_prefix,
            verify_stderr=False,
            mask_sensitive=self.github_webhook.mask_sensitive,
        )
        log_task = run_command(
            command=git_log_cmd,
            log_prefix=self.log_prefix,
            verify_stderr=False,
            mask_sensitive=self.github_webhook.mask_sensitive,
        )

        (branch_success, current_branch, _), (log_success, log_output, _) = await asyncio.gather(branch_task, log_task)

        if branch_success and current_branch.strip():
            self.logger.debug(f"{self.log_prefix} Reading OWNERS files from branch: {current_branch.strip()}")
        if log_success and log_output.strip():
            self.logger.debug(f"{self.log_prefix} Latest OWNERS commit: {log_output.strip()}")

        # Use rglob to recursively find all OWNERS files
        def find_owners_files() -> list[Path]:
            owners_files: list[Path] = []
            for path in clone_path.rglob("OWNERS"):
                parts = path.relative_to(clone_path).parts
                # Normal paths are always read; a path under a dot dir only when the root top-level
                # component is allowlisted, so a `dot-folders` entry stays root-anchored.
                if not any(part.startswith(".") for part in parts) or parts[0] in dot_folders:
                    owners_files.append(path)
            return owners_files

        owners_files = await asyncio.to_thread(find_owners_files)

        for owners_file_path in owners_files:
            owners_count += 1
            if owners_count > max_owners_files:
                self.logger.error(f"{self.log_prefix} Too many OWNERS files (>{max_owners_files})")
                break

            relative_path = owners_file_path.relative_to(clone_path)
            self.logger.debug(f"{self.log_prefix} Found OWNERS file: {relative_path}")
            tasks.append(self._get_file_content_from_local(owners_file_path))

        results = await asyncio.gather(*tasks, return_exceptions=True)

        for idx, result in enumerate(results):
            # Handle unexpected exceptions from _get_file_content_from_local
            if isinstance(result, BaseException):
                # Get the relative path from the original owners_files list for logging
                relative_path_str = (
                    str(owners_files[idx].relative_to(clone_path)) if idx < len(owners_files) else "unknown"
                )
                self.logger.exception(
                    f"{self.log_prefix} Unexpected exception reading OWNERS file {relative_path_str}: {result}"
                )
                continue

            # Skip files that couldn't be read (deleted or unreadable)
            if result is None:
                continue

            # At this point, result must be a tuple (file_content, relative_path_str)
            file_content, relative_path_str = result

            self.logger.debug(
                f"{self.log_prefix} Raw OWNERS file for {relative_path_str}: "
                f"{len(file_content)} bytes, {len(file_content.splitlines())} lines"
            )

            try:
                content = yaml.safe_load(file_content)

                self.logger.debug(
                    f"{self.log_prefix} Parsed OWNERS structure for {relative_path_str} - "
                    f"type: {type(content)}, keys: {list(content.keys()) if isinstance(content, dict) else 'N/A'}, "
                    f"content: {content}"
                )
                if self._validate_owners_content(content, relative_path_str):
                    parent_path = str(Path(relative_path_str).parent)
                    if not parent_path or parent_path == ".":
                        parent_path = "."
                    _owners[parent_path] = content

            except yaml.YAMLError:
                self.logger.exception(f"{self.log_prefix} Invalid OWNERS file {relative_path_str}")
                continue

        return _owners

    async def get_all_repository_approvers(self) -> list[str]:
        self._ensure_initialized()

        _approvers: list[str] = []

        for value in self.all_repository_approvers_and_reviewers.values():
            for key, val in value.items():
                if key == "approvers":
                    _approvers.extend(val)

        self.logger.debug(f"{self.log_prefix} All repository approvers: {_approvers}")
        return _approvers

    async def get_all_repository_reviewers(self) -> list[str]:
        self._ensure_initialized()

        _reviewers: list[str] = []

        for value in self.all_repository_approvers_and_reviewers.values():
            for key, val in value.items():
                if key == "reviewers":
                    _reviewers.extend(val)

        self.logger.debug(f"{self.log_prefix} All repository reviewers: {_reviewers}")
        return _reviewers

    async def get_all_pull_request_approvers(self) -> list[str]:
        _approvers: list[str] = []
        changed_files = await self.owners_data_for_changed_files

        for list_of_approvers in changed_files.values():
            for _approver in list_of_approvers.get("approvers", []):
                _approvers.append(_approver)

        _approvers = list(set(_approvers))
        _approvers.sort()
        self.logger.debug(f"{self.log_prefix} All pull request approvers: {_approvers}")
        return _approvers

    async def get_all_pull_request_reviewers(self) -> list[str]:
        _reviewers: list[str] = []
        changed_files = await self.owners_data_for_changed_files

        for list_of_reviewers in changed_files.values():
            for _reviewer in list_of_reviewers.get("reviewers", []):
                _reviewers.append(_reviewer)

        _reviewers = list(set(_reviewers))
        _reviewers.sort()
        self.logger.debug(f"{self.log_prefix} Pull request reviewers are: {_reviewers}")
        return _reviewers

    @functools.cached_property
    async def owners_data_for_changed_files(self) -> dict[str, dict[str, Any]]:
        """Get OWNERS data for directories containing changed files.

        Uses @functools.cached_property to cache results and avoid redundant computation
        of folder matching logic across multiple calls during initialization.
        """
        self._ensure_initialized()

        data: dict[str, dict[str, Any]] = {}

        changed_folders = self.changed_folders
        self.logger.debug(f"{self.log_prefix} Changed folders: {changed_folders}")

        changed_folder_match: list[Path] = []

        require_root_approvers: bool | None = None

        for owners_dir, _owners_dir, owners_data in self._matched_owners_dirs():
            data[owners_dir] = owners_data
            changed_folder_match.append(_owners_dir)
            self.logger.debug(f"{self.log_prefix} Matched owners dir: {owners_dir}")
            if require_root_approvers is None:
                require_root_approvers = owners_data.get(ROOT_APPROVERS_KEY, True)

        if require_root_approvers or require_root_approvers is None:
            self.logger.debug(f"{self.log_prefix} require root_approvers")
            data["."] = self.all_repository_approvers_and_reviewers.get(".", {})

        else:
            for _folder in changed_folders:
                for _changed_path in changed_folder_match:
                    if _folder == _changed_path or _changed_path in _folder.parents:
                        continue
                    else:
                        self.logger.debug(f"{self.log_prefix} Adding root approvers for {_folder}")
                        data["."] = self.all_repository_approvers_and_reviewers.get(".", {})
                        break

        self.logger.debug(f"{self.log_prefix} Final owners data for changed files: {data}")

        return data

    @property
    def changed_folders(self) -> set[Path]:
        """Parent dirs of the PR's changed files."""
        self._ensure_initialized()
        return {Path(_changed_file).parent for _changed_file in self.changed_files}

    def _matched_owners_dirs(self) -> list[tuple[str, Path, dict[str, Any]]]:
        """Return sub-OWNERS dirs (dir key, dir path, OWNERS data) matching changed folders.

        A dir matches when it is equal to, or an ancestor of, any changed folder (see
        `changed_folders`). The root
        `.` entry is excluded. Shared by `owners_data_for_changed_files` (approver
        assignment) and `root_approvers_required_for_pr` (`/merge` authority) so the
        folder-matching semantics are defined in exactly one place.
        """
        matched: list[tuple[str, Path, dict[str, Any]]] = []
        changed_folders = self.changed_folders
        for owners_dir, owners_data in self.all_repository_approvers_and_reviewers.items():
            if owners_dir == ".":
                continue
            _owners_dir = Path(owners_dir)
            if any(_folder == _owners_dir or _owners_dir in _folder.parents for _folder in changed_folders):
                matched.append((owners_dir, _owners_dir, owners_data))
        return matched

    @functools.cached_property
    async def root_approvers_required_for_pr(self) -> bool:
        """Return whether the PR's changed files require root approvers.

        True unless every changed folder is covered by a matched OWNERS dir that explicitly
        sets `root-approvers: false`. This is deliberately stricter than the approver
        assignment in `owners_data_for_changed_files` (which follows the first matched dir):
        any matched dir without the explicit opt-out, or any changed folder without a
        matching sub-OWNERS dir, keeps root approvers required. Gates `/merge` authority.
        """
        self._ensure_initialized()

        changed_folders = self.changed_folders

        # Root-level files can never be covered by a sub-OWNERS dir (the root `.` entry is
        # excluded from matching), so root approvers are always required for them.
        if any(_folder == Path(".") for _folder in changed_folders):
            self.logger.debug(f"{self.log_prefix} Root-level changed files require root approvers")
            return True

        matched_dirs = self._matched_owners_dirs()

        def _is_covered(folder: Path) -> bool:
            return any(folder == _matched_dir or _matched_dir in folder.parents for _, _matched_dir, _ in matched_dirs)

        root_approvers_required = not (
            bool(matched_dirs)
            and all(_is_covered(_folder) for _folder in changed_folders)
            and all(_owners_data.get(ROOT_APPROVERS_KEY) is False for _, _, _owners_data in matched_dirs)
        )
        self.logger.debug(f"{self.log_prefix} Root approvers required for PR: {root_approvers_required}")
        return root_approvers_required

    async def get_root_approvers_required_for_pr(self) -> bool:
        """Async accessor for the `root_approvers_required_for_pr` cached property."""
        return await self.root_approvers_required_for_pr

    @functools.cached_property
    async def local_approvers_by_dir(self) -> dict[str, list[str]]:
        """Return the approvers of each sub-OWNERS dir matching the changed files.

        Maps the matched dir key (e.g. ``xx/yy``) to that OWNERS file's approvers. Excludes
        the root `.` OWNERS approvers, unlike `all_pull_request_approvers` (which can
        include them via the fallback in `owners_data_for_changed_files`). Gates `/merge`
        authorization: the sender must be an approver of every matched dir, not of any one
        of them (the union) — a PR touching dirs the sender cannot approve is not mergeable
        by them.
        """
        self._ensure_initialized()

        approvers_by_dir = {
            _owners_dir: _owners_data.get("approvers", [])
            for _owners_dir, _, _owners_data in self._matched_owners_dirs()
        }
        self.logger.debug(f"{self.log_prefix} Local approvers by dir: {approvers_by_dir}")
        return approvers_by_dir

    async def get_local_approvers_by_dir(self) -> dict[str, list[str]]:
        """Async accessor for the `local_approvers_by_dir` cached property."""
        return await self.local_approvers_by_dir

    async def assign_reviewers(self, pull_request: PullRequest) -> None:
        self._ensure_initialized()

        self.logger.info(f"{self.log_prefix} Assign reviewers")

        _to_add: list[str] = list(set(self.all_pull_request_reviewers))
        self.logger.debug(f"{self.log_prefix} Reviewers to add: {', '.join(_to_add)}")

        if not _to_add:
            return

        assigned_count = 0
        failed_count = 0
        for reviewer in _to_add:
            if reviewer != pull_request.user.login:
                self.logger.debug(f"{self.log_prefix} Adding reviewer {reviewer}")
                try:
                    await github_api_call(
                        pull_request.create_review_request, [reviewer], logger=self.logger, log_prefix=self.log_prefix
                    )
                    assigned_count += 1

                except GithubException as ex:
                    self.logger.debug(f"{self.log_prefix} Failed to add reviewer {reviewer}. {ex}")
                    await github_api_call(
                        pull_request.create_issue_comment,
                        f"{reviewer} can not be added as reviewer. {ex}",
                        logger=self.logger,
                        log_prefix=self.log_prefix,
                    )
                    failed_count += 1

    @staticmethod
    def _has_vouch_command(body: str, allow_user_comment: str) -> bool:
        """Only a whole line outside fenced code blocks grants, whitespace-normalized.

        A mention, quote, or a line with extra tokens must not match.
        """
        normalized_command = " ".join(allow_user_comment.split()).casefold()
        in_fence = False
        for line in body.splitlines():
            stripped = line.strip()
            if stripped.startswith(("```", "~~~")):
                in_fence = not in_fence
                continue
            if not in_fence and " ".join(stripped.split()).casefold() == normalized_command:
                return True
        return False

    async def is_user_valid_to_run_commands(self, pull_request: PullRequest, reviewed_user: str) -> bool:
        self._ensure_initialized()

        _allowed_user_to_approve = await self.get_all_repository_maintainers() + self.root_approvers
        allowed_user_to_approve = list(set(_allowed_user_to_approve))
        allow_user_comment = f"/{COMMAND_ADD_ALLOWED_USER_STR} @{reviewed_user}"

        comment_msg = f"""
{reviewed_user} is not allowed to run commands.
maintainers can allow it by comment `{allow_user_comment}`
Maintainers:
 - {"\n - ".join(allowed_user_to_approve)}
"""
        valid_users = await self.valid_users_to_run_commands
        self.logger.debug(f"{self.log_prefix} Valid users to run commands: {valid_users}")

        # GitHub logins are case-insensitive, and OWNERS entries are hand-typed: compare
        # case-insensitively so a casing mismatch cannot reject a valid approver.
        if self._normalized_login(reviewed_user) not in {self._normalized_login(_user) for _user in valid_users}:
            issue_comments = await github_api_call(
                lambda: list(pull_request.get_issue_comments()),
                logger=self.logger,
                log_prefix=self.log_prefix,
            )
            # One collaborator listing per handler instance instead of a permission call per
            # comment author: any voucher with admin/maintain (or root approver) grants.
            root_approvers = {self._normalized_login(_approver) for _approver in self.root_approvers}
            maintainers = await self.effective_maintainer_logins
            for comment in [
                _comment for _comment in issue_comments if self._has_vouch_command(_comment.body, allow_user_comment)
            ]:
                if self._normalized_login(comment.user.login) in root_approvers | maintainers:
                    self.logger.debug(
                        f"{self.log_prefix} {reviewed_user} is approved by {comment.user.login} to run commands"
                    )
                    return True

            self.logger.debug(f"{self.log_prefix} {reviewed_user} is not in {valid_users}")
            await github_api_call(
                pull_request.create_issue_comment, comment_msg, logger=self.logger, log_prefix=self.log_prefix
            )
            return False

        return True

    @functools.cached_property
    async def valid_users_to_run_commands(self) -> set[str]:
        self._ensure_initialized()

        repository_collaborators = await self.get_all_repository_collaborators()
        repository_contributors = await self.get_all_repository_contributors()

        return set((
            *repository_collaborators,
            *repository_contributors,
            *self.all_repository_approvers,
            *self.all_pull_request_reviewers,
            *self.allowed_users,
        ))

    async def get_all_repository_contributors(self) -> list[str]:
        contributors = await self.repository_contributors
        return await github_api_call(
            lambda: [val.login for val in contributors], logger=self.logger, log_prefix=self.log_prefix
        )

    async def get_all_repository_collaborators(self) -> list[str]:
        collaborators = await self.repository_collaborators
        return await github_api_call(
            lambda: [val.login for val in collaborators], logger=self.logger, log_prefix=self.log_prefix
        )

    async def get_all_repository_maintainers(self) -> list[str]:
        maintainers: list[str] = []

        # Fix #1: Convert PaginatedList to list in thread pool to avoid blocking during iteration
        # Direct collaborators only (affiliation="direct"): org owners, team-inherited members and
        # members via org base permissions are excluded, see issue #1268.
        collaborators = await self.repository_direct_collaborators
        collaborators_list = await github_api_call(
            lambda: list(collaborators), logger=self.logger, log_prefix=self.log_prefix
        )

        for user in collaborators_list:
            # Fix #2: Wrap permissions access in thread pool (property makes blocking API call)
            def get_user_permissions(u: NamedUser = user) -> Permissions:
                return u.permissions

            permissions = await github_api_call(get_user_permissions, logger=self.logger, log_prefix=self.log_prefix)
            self.logger.debug(f"{self.log_prefix} User {user.login} permissions: {permissions}")

            if permissions.admin or permissions.maintain:
                maintainers.append(user.login)

        self.logger.debug(f"{self.log_prefix} Maintainers: {maintainers}")
        return maintainers

    async def is_user_repository_maintainer(self, username: str) -> bool:
        """Return True when the user effectively has admin/maintain on this repository.

        Checks the effective role, so org owners/admins and team-inherited admins count
        too; `get_all_repository_maintainers` only lists direct collaborators (#1268).

        Uses `role_name` (admin/maintain/write/triage/read) rather than the legacy `permission`
        field, which reports the `maintain` role as "write".

        A 404 (unknown login, or GitHub's "<login> is not a user" for a non-existent
        account) means not a maintainer. Any other status (rate limit, 5xx, auth) is a
        real error and propagates.
        """
        try:
            role = await github_api_call(
                self.repository.get_collaborator_role_name, username, logger=self.logger, log_prefix=self.log_prefix
            )
        except GithubException as ex:
            if ex.status == 404:
                return False
            raise
        return role in ("admin", "maintain")

    @functools.cached_property
    async def effective_maintainer_logins(self) -> set[str]:
        """Admin/maintain logins from the full collaborator listing (affiliation="all").

        Includes org owners and team-inherited members; `get_all_repository_maintainers`
        stays narrow for display (#1268). One listing per handler instance — the vouch path
        must not issue a permission call per comment author.
        """
        collaborators = await self.repository_collaborators
        users = await github_api_call(lambda: list(collaborators), logger=self.logger, log_prefix=self.log_prefix)
        logins: set[str] = set()
        for user in users:
            permissions = await github_api_call(
                lambda u=user: u.permissions, logger=self.logger, log_prefix=self.log_prefix
            )
            if permissions.admin or permissions.maintain:
                logins.add(self._normalized_login(user.login))
        return logins

    @functools.cached_property
    async def repository_collaborators(self) -> PaginatedList[NamedUser]:
        return await github_api_call(self.repository.get_collaborators, logger=self.logger, log_prefix=self.log_prefix)

    @functools.cached_property
    async def repository_direct_collaborators(self) -> PaginatedList[NamedUser]:
        return await github_api_call(
            lambda: self.repository.get_collaborators(affiliation="direct"),
            logger=self.logger,
            log_prefix=self.log_prefix,
        )

    @functools.cached_property
    async def repository_contributors(self) -> PaginatedList[NamedUser]:
        return await github_api_call(self.repository.get_contributors, logger=self.logger, log_prefix=self.log_prefix)
