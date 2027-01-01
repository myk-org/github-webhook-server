import os
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock, call, patch

import pytest
import yaml
from github.GithubException import GithubException, UnknownObjectException

from webhook_server.libs.handlers.owners_files_handler import OwnersFileHandler


def _named_user(login: str, *, admin: bool = False, maintain: bool = False) -> Mock:
    """A `NamedUser` stand-in carrying the permissions the collaborator listing reports."""
    user = Mock()
    user.login = login
    user.permissions.admin = admin
    user.permissions.maintain = maintain
    return user


def _vouch_comment(login: str, body: str = "/add-allowed-user @newuser") -> Mock:
    comment = Mock()
    comment.user.login = login
    comment.body = body
    return comment


def _prepare_clone(clone: Path, owners: dict[str, dict[str, object]]) -> None:
    """Create OWNERS files (path -> content) in a temp clone, creating parent dirs."""
    for rel_path, content in owners.items():
        path = clone / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.dump(content))


def _pr_file(filename: str) -> Mock:
    file = Mock()
    file.filename = filename
    return file


def _to_thread_inline(func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run github_api_call target inline without spawning a worker thread."""
    return func(*args, **kwargs)


def _mock_live_pr(head_sha: str, base_ref: str, changed_files: int, number: int = 42) -> Mock:
    pr = Mock()
    pr.number = number
    pr.head.sha = head_sha
    pr.base.ref = base_ref
    pr.changed_files = changed_files
    return pr


def _configure_pr_fallback(
    handler: OwnersFileHandler,
    tmp_path: Path,
    *,
    base_ref: str = "main",
    base_sha: str = "base123abc",
    head_sha: str = "head456def",
    pr_files: list[str] | None = None,
    live_pr: Mock | None = None,
    set_pull_request: bool = True,
) -> Mock | None:
    webhook = handler.github_webhook
    webhook.pr_base_ref = base_ref
    webhook.pr_base_sha = base_sha
    webhook.pr_head_sha = head_sha
    webhook.clone_repo_dir = str(tmp_path)
    webhook.mask_sensitive = True
    if not set_pull_request:
        webhook.pull_request = None
        return None
    pull_request = Mock()
    pull_request.number = 42
    pull_request.head.sha = head_sha or "head456def"
    pull_request.base.ref = base_ref or "main"
    files = pr_files if pr_files is not None else ["file1.py"]
    pull_request.get_files.return_value = [_pr_file(f) for f in files]
    webhook.pull_request = pull_request
    handler.repository.get_pull.return_value = live_pr or _mock_live_pr(
        pull_request.head.sha, pull_request.base.ref, len(files)
    )
    return pull_request


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    assert result.returncode == 0, f"git {' '.join(args)} failed: {result.stderr}"
    return result.stdout.strip()


def _init_git_repo(repo: Path) -> str:
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "pytest")
    _git(repo, "config", "user.email", "pytest@example.com")
    _git(repo, "commit", "--allow-empty", "-m", "M0")
    return _git(repo, "rev-parse", "HEAD")


def _commit_file(repo: Path, filename: str, message: str, *, branch: str | None = None) -> str:
    if branch is not None:
        _git(repo, "checkout", branch)
    (repo / filename).write_text(f"content of {filename}\n")
    _git(repo, "add", filename)
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _set_pr_refs(handler: OwnersFileHandler, repo: Path, base_sha: str, head_sha: str) -> None:
    webhook = handler.github_webhook
    webhook.pr_base_ref = "main"
    webhook.pr_base_sha = base_sha
    webhook.pr_head_sha = head_sha
    webhook.clone_repo_dir = str(repo)
    webhook.mask_sensitive = True


async def _run_vouch(
    handler: OwnersFileHandler,
    pull_request: Mock,
    *,
    comments: list[Mock],
    collaborators: list[Mock] | None = None,
    root_approvers: list[str] | None = None,
    owners: dict[str, dict[str, list[str]]] | None = None,
    reviewed_user: str = "newuser",
) -> tuple[bool, Mock]:
    """Run the vouch path against a fake collaborator listing; returns (result, comment mock)."""
    handler.changed_files = ["file1.py"]
    handler.all_repository_approvers_and_reviewers = (
        owners if owners is not None else {".": {"approvers": root_approvers or []}}
    )
    handler.all_repository_approvers = []
    handler.all_pull_request_reviewers = []
    handler.repository.get_collaborators = Mock(return_value=collaborators or [])
    with (
        patch.object(handler, "get_all_repository_maintainers", return_value=[]),
        patch.object(handler, "get_all_repository_collaborators", return_value=[]),
        patch.object(handler, "get_all_repository_contributors", return_value=[]),
        patch.object(pull_request, "get_issue_comments", return_value=comments),
        patch.object(pull_request, "create_issue_comment") as create_comment,
    ):
        result = await handler.is_user_valid_to_run_commands(pull_request, reviewed_user)
    return result, create_comment


class TestOwnersFileHandler:
    """Test suite for OwnersFileHandler class."""

    @pytest.fixture
    def mock_github_webhook(self) -> Mock:
        mock_webhook = Mock()
        mock_webhook.logger = Mock()
        mock_webhook.log_prefix = "[TEST]"
        mock_webhook.repository = Mock()
        mock_webhook.ctx = None
        return mock_webhook

    @pytest.fixture
    def mock_pull_request(self) -> Mock:
        mock_pr = Mock()
        mock_pr.base.ref = "main"
        mock_pr.user.login = "test-user"
        return mock_pr

    @pytest.fixture
    def owners_file_handler(self, mock_github_webhook: Mock) -> OwnersFileHandler:
        return OwnersFileHandler(mock_github_webhook)

    @pytest.mark.asyncio
    async def test_initialize_and_ensure_initialized(self, owners_file_handler: OwnersFileHandler) -> None:
        with pytest.raises(
            RuntimeError, match="OwnersFileHandler.initialize\\(\\) must be called before using this method"
        ):
            owners_file_handler._ensure_initialized()

        with (
            patch.object(
                owners_file_handler, "list_changed_files", new=AsyncMock(return_value=["file1.py", "file2.py"])
            ),
            patch.object(
                owners_file_handler,
                "get_all_repository_approvers_and_reviewers",
                new=AsyncMock(return_value={".": {"approvers": ["user1"], "reviewers": ["user2"]}}),
            ),
            patch.object(owners_file_handler, "get_all_repository_approvers", new=AsyncMock(return_value=["user1"])),
            patch.object(owners_file_handler, "get_all_repository_reviewers", new=AsyncMock(return_value=["user2"])),
            patch.object(owners_file_handler, "get_all_pull_request_approvers", new=AsyncMock(return_value=["user1"])),
            patch.object(owners_file_handler, "get_all_pull_request_reviewers", new=AsyncMock(return_value=["user2"])),
        ):
            result = await owners_file_handler.initialize()

        assert result == owners_file_handler
        owners_file_handler._ensure_initialized()
        assert owners_file_handler.changed_files == ["file1.py", "file2.py"]
        assert owners_file_handler.all_repository_approvers_and_reviewers == {
            ".": {"approvers": ["user1"], "reviewers": ["user2"]}
        }
        assert owners_file_handler.all_repository_approvers == ["user1"]
        assert owners_file_handler.all_repository_reviewers == ["user2"]
        assert owners_file_handler.all_pull_request_approvers == ["user1"]
        assert owners_file_handler.all_pull_request_reviewers == ["user2"]

    @pytest.mark.asyncio
    async def test_list_changed_files_diffs_against_live_base_ref(
        self, owners_file_handler: OwnersFileHandler, tmp_path: Path
    ) -> None:
        _configure_pr_fallback(owners_file_handler, tmp_path, set_pull_request=False)

        with patch(
            "webhook_server.libs.handlers.owners_files_handler.run_command", new=AsyncMock()
        ) as mock_run_command:
            mock_run_command.side_effect = [
                (False, "", ""),
                (True, "file1.py\nfile2.py\n", ""),
            ]
            result = await owners_file_handler.list_changed_files()

        assert result == ["file1.py", "file2.py"]
        assert mock_run_command.await_args_list == [
            call(
                command=f"git -C {tmp_path} merge-base --is-ancestor head456def refs/webhook-base/main",
                log_prefix="[TEST]",
                verify_stderr=False,
                mask_sensitive=True,
                log_error=False,
            ),
            call(
                command=f"git -C {tmp_path} diff --name-only refs/webhook-base/main...head456def",
                log_prefix="[TEST]",
                verify_stderr=False,
                mask_sensitive=True,
            ),
        ]

    @pytest.mark.asyncio
    async def test_list_changed_files_stale_base_sha_after_rebase(
        self, owners_file_handler: OwnersFileHandler, tmp_path: Path
    ) -> None:
        """Stale pr_base_sha (M0) must not pollute the diff after rebase onto advanced base (M1)."""
        m0 = _init_git_repo(tmp_path)
        _commit_file(tmp_path, "unrelated.py", "base advances to M1", branch="main")
        _git(tmp_path, "checkout", "-b", "pr-branch")
        head_sha = _commit_file(tmp_path, "pr_file.py", "PR rebased onto M1")
        _git(tmp_path, "checkout", "main")
        _git(tmp_path, "update-ref", "refs/webhook-base/main", "HEAD")

        _set_pr_refs(owners_file_handler, tmp_path, base_sha=m0, head_sha=head_sha)
        assert await owners_file_handler.list_changed_files() == ["pr_file.py"]

    @pytest.mark.asyncio
    async def test_list_changed_files_new_base_commits_do_not_pollute(
        self, owners_file_handler: OwnersFileHandler, tmp_path: Path
    ) -> None:
        m0 = _init_git_repo(tmp_path)
        _git(tmp_path, "checkout", "-b", "pr-branch")
        head_sha = _commit_file(tmp_path, "pr_file.py", "PR change")
        _git(tmp_path, "checkout", "main")
        _commit_file(tmp_path, "new_base_file.py", "base advances to M1")
        _git(tmp_path, "update-ref", "refs/webhook-base/main", "HEAD")

        _set_pr_refs(owners_file_handler, tmp_path, base_sha=m0, head_sha=head_sha)
        assert await owners_file_handler.list_changed_files() == ["pr_file.py"]

    @pytest.mark.parametrize("merge_mode", ["merge-commit", "squash"])
    @pytest.mark.asyncio
    async def test_list_changed_files_already_merged(
        self, owners_file_handler: OwnersFileHandler, tmp_path: Path, merge_mode: str
    ) -> None:
        m0 = _init_git_repo(tmp_path)
        _git(tmp_path, "checkout", "-b", "pr-branch")
        head_sha = _commit_file(tmp_path, "pr_file.py", "PR change")
        _git(tmp_path, "checkout", "main")
        if merge_mode == "merge-commit":
            _git(tmp_path, "merge", "--no-ff", "pr-branch", "-m", "merge PR")
        else:
            _git(tmp_path, "merge", "--squash", "pr-branch")
            _git(tmp_path, "commit", "-m", "squash PR")
        _git(tmp_path, "update-ref", "refs/webhook-base/main", "HEAD")

        _set_pr_refs(owners_file_handler, tmp_path, base_sha=m0, head_sha=head_sha)
        assert await owners_file_handler.list_changed_files() == ["pr_file.py"]

    @pytest.mark.asyncio
    async def test_list_changed_files_pr_base_ref_collision_with_pr_ref(
        self, owners_file_handler: OwnersFileHandler, tmp_path: Path
    ) -> None:
        """A base ref named pr/123 must diff against refs/webhook-base/pr/123 even when origin/pr/123 is clobbered."""
        m0 = _init_git_repo(tmp_path)
        _commit_file(tmp_path, "new_base_file.py", "base advances to M1", branch="main")
        m1 = _git(tmp_path, "rev-parse", "HEAD")
        _git(tmp_path, "checkout", "-b", "pr-branch")
        head_sha = _commit_file(tmp_path, "pr_file.py", "PR change")
        _git(tmp_path, "checkout", "main")
        _git(tmp_path, "update-ref", "refs/webhook-base/pr/123", m1)
        _git(tmp_path, "update-ref", "refs/remotes/origin/pr/123", head_sha)

        _set_pr_refs(owners_file_handler, tmp_path, base_sha=m0, head_sha=head_sha)
        owners_file_handler.github_webhook.pr_base_ref = "pr/123"
        assert await owners_file_handler.list_changed_files() == ["pr_file.py"]

    @pytest.mark.asyncio
    async def test_list_changed_files_all_touched_paths(
        self, owners_file_handler: OwnersFileHandler, tmp_path: Path
    ) -> None:
        """Both names of a rename, deletions and non-ASCII names are reported; the default list is unchanged."""
        _init_git_repo(tmp_path)
        (tmp_path / "data.py").write_text("\n".join(str(line) for line in range(30)))
        _git(tmp_path, "add", "data.py")
        m1 = _commit_file(tmp_path, "gone.md", "base files")
        _git(tmp_path, "update-ref", "refs/webhook-base/main", "HEAD")
        _git(tmp_path, "checkout", "-b", "pr-branch")
        _git(tmp_path, "mv", "data.py", "data.md")
        _git(tmp_path, "rm", "gone.md")
        head_sha = _commit_file(tmp_path, "é.md", "PR change")

        _set_pr_refs(owners_file_handler, tmp_path, base_sha=m1, head_sha=head_sha)
        touched = await owners_file_handler.list_changed_files(all_touched_paths=True)
        assert sorted(touched) == ["data.md", "data.py", "gone.md", "é.md"]
        assert "data.py" not in await owners_file_handler.list_changed_files()

    @pytest.mark.asyncio
    async def test_list_changed_files_all_touched_paths_reports_ignored_submodule(
        self, owners_file_handler: OwnersFileHandler, tmp_path: Path
    ) -> None:
        """`ignore = all` in the PR's own .gitmodules must not hide a submodule update."""
        m0 = _init_git_repo(tmp_path)
        (tmp_path / ".gitmodules").write_text('[submodule "lib"]\n\tpath = lib\n\turl = ./lib\n\tignore = all\n')
        _git(tmp_path, "add", ".gitmodules")
        _git(tmp_path, "update-index", "--add", "--cacheinfo", f"160000,{m0},lib")
        m1 = _commit_file(tmp_path, "a.md", "base with submodule")
        _git(tmp_path, "update-ref", "refs/webhook-base/main", "HEAD")
        _git(tmp_path, "checkout", "-b", "pr-branch")
        _git(tmp_path, "update-index", "--cacheinfo", f"160000,{m1},lib")
        head_sha = _commit_file(tmp_path, "b.md", "PR change")

        _set_pr_refs(owners_file_handler, tmp_path, base_sha=m1, head_sha=head_sha)
        assert sorted(await owners_file_handler.list_changed_files(all_touched_paths=True)) == ["b.md", "lib"]

    @pytest.mark.asyncio
    async def test_list_changed_files_all_touched_paths_rejects_undecodable_name(
        self, owners_file_handler: OwnersFileHandler, tmp_path: Path
    ) -> None:
        m0 = _init_git_repo(tmp_path)
        (tmp_path / os.fsdecode(b"READ\xffME.md")).write_text("x")
        _git(tmp_path, "add", ".")
        _git(tmp_path, "commit", "-m", "PR change")
        _git(tmp_path, "update-ref", "refs/webhook-base/main", m0)

        _set_pr_refs(owners_file_handler, tmp_path, base_sha=m0, head_sha=_git(tmp_path, "rev-parse", "HEAD"))
        with pytest.raises(RuntimeError):
            await owners_file_handler.list_changed_files(all_touched_paths=True)

    @pytest.mark.parametrize(
        ("all_touched_paths", "expected"),
        [(False, ["docs/new.md", "b.md"]), (True, ["docs/new.md", "src/old.py", "b.md"])],
    )
    @pytest.mark.asyncio
    async def test_list_changed_files_api_fallback_renames(
        self, owners_file_handler: OwnersFileHandler, tmp_path: Path, all_touched_paths: bool, expected: list[str]
    ) -> None:
        pull_request = _configure_pr_fallback(
            owners_file_handler, tmp_path, head_sha="", pr_files=["docs/new.md", "b.md"]
        )
        assert pull_request is not None
        renamed, edited = pull_request.get_files.return_value
        renamed.previous_filename = "src/old.py"
        edited.previous_filename = None

        with patch("asyncio.to_thread", side_effect=_to_thread_inline):
            result = await owners_file_handler.list_changed_files(all_touched_paths=all_touched_paths)
        assert result == expected

    @pytest.mark.asyncio
    async def test_list_changed_files_empty_base_ref_uses_base_sha(
        self, owners_file_handler: OwnersFileHandler, tmp_path: Path
    ) -> None:
        _configure_pr_fallback(owners_file_handler, tmp_path, base_ref="", set_pull_request=False)

        with patch(
            "webhook_server.libs.handlers.owners_files_handler.run_command",
            new=AsyncMock(return_value=(True, "file1.py\n", "")),
        ) as mock_run_command:
            result = await owners_file_handler.list_changed_files()

        assert result == ["file1.py"]
        assert [c.kwargs["command"] for c in mock_run_command.await_args_list] == [
            f"git -C {tmp_path} diff --name-only base123abc...head456def"
        ]

    @pytest.mark.parametrize(
        ("base_ref", "base_sha", "head_sha", "run_side_effect", "expected_cmd_count"),
        [
            pytest.param(
                "main",
                "base123abc",
                "head456def",
                [(False, "", ""), (False, "", "fatal: refs/webhook-base/main...head456def: no merge base")],
                2,
                id="no-merge-base",
            ),
            pytest.param("main", "base123abc", "", None, 0, id="missing-head-sha"),
            pytest.param("main", "", "head456def", [(True, "", "")], 1, id="merged-pr-empty-base-sha"),
            pytest.param("", "", "head456def", None, 0, id="empty-base-ref-and-base-sha"),
        ],
    )
    @pytest.mark.asyncio
    async def test_list_changed_files_falls_back_to_github_api(
        self,
        owners_file_handler: OwnersFileHandler,
        tmp_path: Path,
        base_ref: str,
        base_sha: str,
        head_sha: str,
        run_side_effect: list[tuple[bool, str, str]] | None,
        expected_cmd_count: int,
    ) -> None:
        pull_request = _configure_pr_fallback(
            owners_file_handler, tmp_path, base_ref=base_ref, base_sha=base_sha, head_sha=head_sha
        )
        assert pull_request is not None

        with (
            patch("asyncio.to_thread", side_effect=_to_thread_inline),
            patch(
                "webhook_server.libs.handlers.owners_files_handler.run_command",
                new=AsyncMock(side_effect=run_side_effect),
            ) as mock_run_command,
        ):
            result = await owners_file_handler.list_changed_files()

        assert result == ["file1.py"]
        pull_request.get_files.assert_called_once()
        assert len(mock_run_command.await_args_list) == expected_cmd_count

    @pytest.mark.parametrize(
        ("set_pr", "diff_stderr", "live_pr", "expected_match"),
        [
            pytest.param(
                False,
                "fatal: refs/webhook-base/main...head456def: no merge base",
                None,
                "pull_request is not set",
                id="no-pr-object",
            ),
            pytest.param(True, "fatal: bad object head456def", None, "git diff command failed", id="git-diff-error"),
            pytest.param(
                True,
                "fatal: refs/webhook-base/main...head456def: no merge base",
                _mock_live_pr("head456def", "main", 3500),
                "truncated file list",
                id="api-fallback-truncated",
            ),
            pytest.param(
                True,
                "fatal: refs/webhook-base/main...head456def: no merge base",
                _mock_live_pr("newer_sha", "main", 1),
                "changed during GitHub API get_files",
                id="api-fallback-head-changed",
            ),
            pytest.param(
                True,
                "fatal: refs/webhook-base/main...head456def: no merge base",
                _mock_live_pr("head456def", "release-2.0", 1),
                "changed during GitHub API get_files",
                id="api-fallback-base-changed",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_list_changed_files_errors_raise(
        self,
        owners_file_handler: OwnersFileHandler,
        tmp_path: Path,
        set_pr: bool,
        diff_stderr: str,
        live_pr: Mock | None,
        expected_match: str,
    ) -> None:
        pull_request = _configure_pr_fallback(owners_file_handler, tmp_path, set_pull_request=set_pr, live_pr=live_pr)

        with (
            patch("asyncio.to_thread", side_effect=_to_thread_inline),
            patch(
                "webhook_server.libs.handlers.owners_files_handler.run_command",
                new=AsyncMock(side_effect=[(False, "", ""), (False, "", diff_stderr)]),
            ),
            pytest.raises(RuntimeError, match=expected_match),
        ):
            await owners_file_handler.list_changed_files()

        if "git diff command failed" in expected_match and pull_request is not None:
            pull_request.get_files.assert_not_called()

    @pytest.mark.parametrize(
        ("content", "expected"),
        [
            pytest.param({"approvers": ["user1", "user2"], "reviewers": ["user3", "user4"]}, True, id="valid"),
            pytest.param({"approvers": ["user1"], "allowed-users": ["bob", "@alice"]}, True, id="valid-allowed-users"),
            pytest.param(["user1", "user2"], False, id="not-dict"),
            pytest.param({"approvers": "user1", "reviewers": ["user3"]}, False, id="approvers-not-list"),
            pytest.param({"approvers": ["user1"], "reviewers": "user3"}, False, id="reviewers-not-list"),
            pytest.param({"approvers": ["user1", 123], "reviewers": ["user3"]}, False, id="approvers-not-strings"),
            pytest.param({"approvers": ["user1"], "reviewers": ["user3", {"a": 1}]}, False, id="reviewers-not-strings"),
            pytest.param({"allowed-users": "bob"}, False, id="allowed-users-not-list"),
            pytest.param({"allowed-users": ["bob", 123]}, False, id="allowed-users-not-strings"),
        ],
    )
    def test_validate_owners_content(
        self, owners_file_handler: OwnersFileHandler, content: Any, expected: bool
    ) -> None:
        assert owners_file_handler._validate_owners_content(content, "test/path") is expected

    def test_allowed_users_strips_at_prefix(self, owners_file_handler: OwnersFileHandler) -> None:
        owners_file_handler.changed_files = ["file1.py"]
        owners_file_handler.all_repository_approvers_and_reviewers = {".": {"allowed-users": ["@bob", "alice"]}}
        assert owners_file_handler.allowed_users == ["bob", "alice"]

    @pytest.mark.parametrize("exists", [True, False], ids=["present", "missing"])
    @pytest.mark.asyncio
    async def test_get_file_content_from_local(
        self, owners_file_handler: OwnersFileHandler, tmp_path: Path, exists: bool
    ) -> None:
        owners_file = tmp_path / "test" / "OWNERS"
        if exists:
            owners_file.parent.mkdir(parents=True, exist_ok=True)
            owners_file.write_text("test content")
        owners_file_handler.github_webhook.clone_repo_dir = str(tmp_path)
        owners_file_handler.logger.warning = Mock()

        result = await owners_file_handler._get_file_content_from_local(owners_file)

        if exists:
            assert result == ("test content", "test/OWNERS")
            owners_file_handler.logger.warning.assert_not_called()
        else:
            assert result is None
            warning_call = owners_file_handler.logger.warning.call_args[0][0]
            assert "Failed to read OWNERS file" in warning_call
            assert "test/OWNERS" in warning_call

    @pytest.mark.asyncio
    async def test_get_all_repository_approvers_and_reviewers(
        self,
        owners_file_handler: OwnersFileHandler,
        owners_files_test_data: dict[str, str],
        tmp_path: Path,
    ) -> None:
        for file_path, content in owners_files_test_data.items():
            full_path = tmp_path / file_path
            full_path.parent.mkdir(parents=True, exist_ok=True)
            full_path.write_text(content)
        owners_file_handler.github_webhook.clone_repo_dir = str(tmp_path)

        result = await owners_file_handler.get_all_repository_approvers_and_reviewers()

        assert result == {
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
                "root-approvers": False,
                "approvers": ["folder5_approver1", "folder5_approver2"],
                "reviewers": ["folder5_reviewer1", "folder5_reviewer2"],
            },
        }

    @pytest.mark.asyncio
    async def test_get_all_repository_approvers_and_reviewers_too_many_files(
        self, owners_file_handler: OwnersFileHandler, tmp_path: Path
    ) -> None:
        for i in range(1001):
            owners_file = tmp_path / f"file{i}" / "OWNERS"
            owners_file.parent.mkdir(parents=True, exist_ok=True)
            owners_file.write_text(yaml.dump({"approvers": [], "reviewers": []}))
        owners_file_handler.github_webhook.clone_repo_dir = str(tmp_path)
        owners_file_handler.logger.error = Mock()

        result = await owners_file_handler.get_all_repository_approvers_and_reviewers()

        assert len(result) == 1000
        owners_file_handler.logger.error.assert_called_once()

    @pytest.mark.parametrize(
        ("raw_content", "log_method"),
        [
            pytest.param("invalid: yaml: content: [", "exception", id="invalid-yaml"),
            pytest.param(yaml.dump({"approvers": "not_a_list"}), "error", id="invalid-structure"),
        ],
    )
    @pytest.mark.asyncio
    async def test_get_all_repository_approvers_and_reviewers_invalid_file(
        self, owners_file_handler: OwnersFileHandler, tmp_path: Path, raw_content: str, log_method: str
    ) -> None:
        (tmp_path / "OWNERS").write_text(raw_content)
        owners_file_handler.github_webhook.clone_repo_dir = str(tmp_path)
        setattr(owners_file_handler.logger, log_method, Mock())

        result = await owners_file_handler.get_all_repository_approvers_and_reviewers()

        assert result == {}
        getattr(owners_file_handler.logger, log_method).assert_called_once()

    @pytest.mark.asyncio
    async def test_approvers_and_reviewers_aggregation(self, owners_file_handler: OwnersFileHandler) -> None:
        owners_file_handler.changed_files = ["file1.py", "folder1/file2.py"]
        owners_file_handler.all_repository_approvers_and_reviewers = {
            ".": {"approvers": ["user1", "user2"], "reviewers": ["user3"]},
            "folder1": {"approvers": ["user4"], "reviewers": ["user5"]},
            "folder2": {"reviewers": ["user6"]},
        }

        assert await owners_file_handler.get_all_repository_approvers() == ["user1", "user2", "user4"]
        assert await owners_file_handler.get_all_repository_reviewers() == ["user3", "user5", "user6"]
        assert await owners_file_handler.get_all_pull_request_approvers() == ["user1", "user2", "user4"]
        assert await owners_file_handler.get_all_pull_request_reviewers() == ["user3", "user5"]

    @pytest.mark.asyncio
    async def test_owners_data_for_changed_files_and_caching(self, mock_github_webhook: Mock) -> None:
        handler1 = OwnersFileHandler(mock_github_webhook)
        handler1.changed_files = [
            "folder1/file1.py",
            "folder2/file2.py",
            "folder/folder4/file3.py",
            "folder5/file4.py",
            "folder_with_no_owners/file5.py",
            "root_file.py",
        ]
        handler1.all_repository_approvers_and_reviewers = {
            ".": {"approvers": ["root_approver1"], "reviewers": ["root_reviewer1"]},
            "folder1": {"approvers": ["folder1_approver1"], "reviewers": ["folder1_reviewer1"]},
            "folder2": {},
            "folder/folder4": {"approvers": ["folder4_approver1"], "reviewers": ["folder4_reviewer1"]},
            "folder5": {
                "root-approvers": False,
                "approvers": ["folder5_approver1"],
                "reviewers": ["folder5_reviewer1"],
            },
        }

        result1 = await handler1.owners_data_for_changed_files
        assert result1 == handler1.all_repository_approvers_and_reviewers
        assert await handler1.owners_data_for_changed_files is result1

        handler2 = OwnersFileHandler(mock_github_webhook)
        handler2.changed_files = ["folder2/file2.py"]
        handler2.all_repository_approvers_and_reviewers = {
            ".": {"approvers": ["approver2"], "reviewers": ["reviewer2"]},
            "folder2": {"approvers": ["folder2_approver"], "reviewers": ["folder2_reviewer"]},
        }
        result2 = await handler2.owners_data_for_changed_files
        assert result2 is not result1
        assert "folder1" not in result2

    @pytest.mark.parametrize(
        ("changed_files", "owners", "expected"),
        [
            pytest.param(
                ["folder5/file1.py", "folder5/file2.py"],
                {
                    ".": {"approvers": ["root_approver1"]},
                    "folder5": {"root-approvers": False, "approvers": ["folder5_approver1"]},
                },
                False,
                id="all-dirs-opt-out",
            ),
            pytest.param(
                ["folder1/file1.py"],
                {".": {"approvers": ["root_approver1"]}, "folder1": {"approvers": ["folder1_approver1"]}},
                True,
                id="default-required",
            ),
            pytest.param(
                ["README.md"],
                {
                    ".": {"root-approvers": False, "approvers": ["root_approver1"]},
                    "folder1": {"root-approvers": False, "approvers": ["folder1_approver1"]},
                },
                True,
                id="root-level-file",
            ),
            pytest.param(
                ["folder1/file1.py", "folder5/file1.py"],
                {
                    ".": {"approvers": ["root_approver1"]},
                    "folder1": {"approvers": ["folder1_approver1"]},
                    "folder5": {"root-approvers": False, "approvers": ["folder5_approver1"]},
                },
                True,
                id="mixed-dirs",
            ),
            pytest.param(
                ["folder5/file1.py", "folder_with_no_owners/file2.py"],
                {
                    ".": {"approvers": ["root_approver1"]},
                    "folder5": {"root-approvers": False, "approvers": ["folder5_approver1"]},
                },
                True,
                id="uncovered-folder",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_root_approvers_required_for_pr(
        self,
        owners_file_handler: OwnersFileHandler,
        changed_files: list[str],
        owners: dict[str, dict[str, Any]],
        expected: bool,
    ) -> None:
        owners_file_handler.changed_files = changed_files
        owners_file_handler.all_repository_approvers_and_reviewers = owners
        assert await owners_file_handler.root_approvers_required_for_pr is expected

    @pytest.mark.asyncio
    async def test_local_approvers_by_dir_keeps_ancestors_separate(
        self, owners_file_handler: OwnersFileHandler
    ) -> None:
        """Approvers per matched sub-OWNERS dir exclude root and keep ancestor dirs separate."""
        owners_file_handler.changed_files = ["xx/yy/file1.py", "xx/file2.py", "folder5/file1.py"]
        owners_file_handler.all_repository_approvers_and_reviewers = {
            ".": {"approvers": ["root_approver1"], "reviewers": ["root_reviewer1"]},
            "xx": {"approvers": ["xx_approver1"], "reviewers": ["xx_reviewer1"]},
            "xx/yy": {"approvers": ["yy_approver1"], "reviewers": ["yy_reviewer1"]},
            "folder5": {"root-approvers": False, "approvers": ["folder5_approver1"]},
        }

        assert await owners_file_handler.local_approvers_by_dir == {
            "xx": ["xx_approver1"],
            "xx/yy": ["yy_approver1"],
            "folder5": ["folder5_approver1"],
        }

    @pytest.mark.asyncio
    async def test_assign_reviewers_and_empty_noop(
        self, owners_file_handler: OwnersFileHandler, mock_pull_request: Mock
    ) -> None:
        owners_file_handler.changed_files = ["file1.py"]
        owners_file_handler.all_pull_request_reviewers = ["reviewer1", "reviewer2", "test-user"]
        mock_pull_request.user.login = "test-user"

        with patch.object(mock_pull_request, "create_review_request") as mock_create_request:
            await owners_file_handler.assign_reviewers(mock_pull_request)
            assert sorted(mock_create_request.call_args_list, key=str) == sorted(
                [call(["reviewer1"]), call(["reviewer2"])], key=str
            )

            owners_file_handler.all_pull_request_reviewers = []
            await owners_file_handler.assign_reviewers(mock_pull_request)
            assert mock_create_request.call_count == 2

    @pytest.mark.asyncio
    async def test_assign_reviewers_github_exception_posts_comment(
        self, owners_file_handler: OwnersFileHandler, mock_pull_request: Mock
    ) -> None:
        owners_file_handler.changed_files = ["file1.py"]
        owners_file_handler.all_pull_request_reviewers = ["reviewer1"]
        mock_pull_request.user.login = "test-user"

        with (
            patch.object(mock_pull_request, "create_review_request", side_effect=GithubException(404, "Not found")),
            patch.object(mock_pull_request, "create_issue_comment") as mock_comment,
        ):
            await owners_file_handler.assign_reviewers(mock_pull_request)

        mock_comment.assert_called_once()
        assert "reviewer1 can not be added as reviewer" in mock_comment.call_args[0][0]

    @pytest.mark.parametrize(
        ("body", "grants"),
        [
            pytest.param("/add-allowed-user @newuser", True, id="own-line"),
            pytest.param("/ADD-Allowed-User @NewUser", True, id="different-casing"),
            pytest.param("  /add-allowed-user @newuser  ", True, id="surrounding-whitespace"),
            pytest.param("/add-allowed-user @newuser\nthanks", True, id="own-line-with-other-lines"),
            pytest.param("/add-allowed-user  @newuser", True, id="double-space"),
            pytest.param("/add-allowed-user\t@newuser", True, id="tab-separated"),
            pytest.param("/add-allowed-user @newuser   ", True, id="trailing-whitespace"),
            pytest.param("/add-allowed-user @newuser please", False, id="extra-tokens"),
            pytest.param("/add-allowed-user @newuser and @other-user", False, id="extra-mention"),
            pytest.param("please run /add-allowed-user @newuser later", False, id="inline-mention"),
            pytest.param("> /add-allowed-user @newuser", False, id="blockquote"),
            pytest.param("```\n/add-allowed-user @newuser\n```", False, id="backtick-fence"),
            pytest.param("~~~\n/add-allowed-user @newuser\n~~~", False, id="tilde-fence"),
            pytest.param("```\ncode\n```\n/add-allowed-user @newuser", True, id="after-closed-fence"),
        ],
    )
    def test_has_vouch_command(self, body: str, grants: bool) -> None:
        assert OwnersFileHandler._has_vouch_command(body, "/add-allowed-user @newuser") is grants

    @pytest.mark.parametrize(
        ("owners", "approvers", "user"),
        [
            pytest.param({".": {}}, ["approver1"], "approver1", id="owners-approver-not-maintainer"),
            pytest.param(
                {".": {"allowed-users": ["owners-allowed-user"]}},
                ["approver1"],
                "owners-allowed-user",
                id="owners-allowed-users",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_is_user_valid_to_run_commands_direct_allow(
        self,
        owners_file_handler: OwnersFileHandler,
        mock_pull_request: Mock,
        owners: dict[str, dict[str, list[str]]],
        approvers: list[str],
        user: str,
    ) -> None:
        """OWNERS approvers and allowed-users pass without any comment or permission lookup."""
        owners_file_handler.changed_files = ["file1.py"]
        owners_file_handler.all_repository_approvers_and_reviewers = owners
        owners_file_handler.all_repository_approvers = approvers
        owners_file_handler.all_pull_request_reviewers = []

        with (
            patch.object(owners_file_handler, "get_all_repository_maintainers", return_value=[]),
            patch.object(owners_file_handler, "get_all_repository_collaborators", return_value=[]),
            patch.object(owners_file_handler, "get_all_repository_contributors", return_value=[]),
            patch.object(
                owners_file_handler, "is_user_repository_maintainer", new=AsyncMock(return_value=False)
            ) as mock_is_maintainer,
            patch.object(mock_pull_request, "get_issue_comments") as mock_get_comments,
        ):
            assert await owners_file_handler.is_user_valid_to_run_commands(mock_pull_request, user) is True
            mock_get_comments.assert_not_called()
            mock_is_maintainer.assert_not_awaited()

    @pytest.mark.parametrize(
        ("comments", "collaborators", "root_approvers"),
        [
            pytest.param([_vouch_comment("Voucher")], [_named_user("voucher", admin=True)], [], id="admin-vouch"),
            pytest.param([_vouch_comment("Voucher")], [_named_user("voucher", maintain=True)], [], id="maintain-vouch"),
            pytest.param([_vouch_comment("rootapprover")], [], ["RootApprover"], id="root-approver-vouch"),
            pytest.param(
                [_vouch_comment("rootapprover", "  /ADD-ALLOWED-USER\t @NewUser  ")],
                [],
                ["RootApprover"],
                id="own-line-whitespace-and-case",
            ),
            pytest.param(
                [_vouch_comment("org-admin"), *[_vouch_comment(f"commenter{i}") for i in range(30)]],
                [_named_user("org-admin", admin=True)],
                [],
                id="authorized-vouch-survives-many-later-vouches",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_is_user_valid_to_run_commands_vouch_accepted(
        self,
        owners_file_handler: OwnersFileHandler,
        mock_pull_request: Mock,
        comments: list[Mock],
        collaborators: list[Mock],
        root_approvers: list[str],
    ) -> None:
        result, mock_create_comment = await _run_vouch(
            owners_file_handler,
            mock_pull_request,
            comments=comments,
            collaborators=collaborators,
            root_approvers=root_approvers,
        )
        assert result is True
        mock_create_comment.assert_not_called()

    @pytest.mark.parametrize(
        ("comments", "collaborators", "root_approvers", "owners", "forbidden_in_msg"),
        [
            pytest.param([_vouch_comment("voucher")], [], [], None, None, id="not-a-collaborator"),
            pytest.param([_vouch_comment("voucher")], [_named_user("voucher")], [], None, None, id="write-only"),
            pytest.param(
                [
                    _vouch_comment("rootapprover", "I will run /add-allowed-user @newuser later"),
                    _vouch_comment("org-admin", "/add-allowed-user @newuser please"),
                ],
                [_named_user("org-admin", admin=True)],
                ["rootapprover"],
                None,
                None,
                id="inline-mention-not-a-vouch",
            ),
            pytest.param(
                [_vouch_comment("subapprover")],
                [],
                [],
                {".": {}, "pkg": {"approvers": ["subapprover"]}},
                "subapprover",
                id="subdir-approver-rejected",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_is_user_valid_to_run_commands_vouch_rejected(
        self,
        owners_file_handler: OwnersFileHandler,
        mock_pull_request: Mock,
        comments: list[Mock],
        collaborators: list[Mock],
        root_approvers: list[str],
        owners: dict[str, dict[str, list[str]]] | None,
        forbidden_in_msg: str | None,
    ) -> None:
        result, mock_create_comment = await _run_vouch(
            owners_file_handler,
            mock_pull_request,
            comments=comments,
            collaborators=collaborators,
            root_approvers=root_approvers,
            owners=owners,
        )
        assert result is False
        mock_create_comment.assert_called_once()
        message = mock_create_comment.call_args[0][0]
        assert "newuser is not allowed to run commands" in message
        if forbidden_in_msg:
            assert forbidden_in_msg not in message

    @pytest.mark.asyncio
    async def test_is_user_valid_to_run_commands_vouch_uses_single_collaborator_listing(
        self, owners_file_handler: OwnersFileHandler, mock_pull_request: Mock
    ) -> None:
        """Many vouching commenters cost one collaborator listing, not one permission call each."""
        comments = [_vouch_comment(f"commenter{index}") for index in range(30)]
        result, mock_create_comment = await _run_vouch(
            owners_file_handler, mock_pull_request, comments=comments, collaborators=[]
        )
        assert result is False
        owners_file_handler.repository.get_collaborators.assert_called_once()
        mock_create_comment.assert_called_once()

    @pytest.mark.asyncio
    async def test_is_user_valid_to_run_commands_invalid_user_lists_approvers_in_comment(
        self, owners_file_handler: OwnersFileHandler, mock_pull_request: Mock
    ) -> None:
        owners_file_handler.changed_files = ["file1.py"]
        owners_file_handler.all_repository_approvers_and_reviewers = {".": {"approvers": ["rootapprover"]}}
        owners_file_handler.all_repository_approvers = ["approver1"]
        owners_file_handler.all_pull_request_reviewers = ["reviewer1"]

        with (
            patch.object(owners_file_handler, "get_all_repository_maintainers", return_value=["maintainer1"]),
            patch.object(owners_file_handler, "get_all_repository_collaborators", return_value=[]),
            patch.object(owners_file_handler, "get_all_repository_contributors", return_value=[]),
            patch.object(owners_file_handler.repository, "get_collaborators", return_value=[]),
            patch.object(
                mock_pull_request,
                "get_issue_comments",
                return_value=[_vouch_comment("maintainer1", "Some other comment")],
            ),
            patch.object(mock_pull_request, "create_issue_comment") as mock_create_comment,
        ):
            result = await owners_file_handler.is_user_valid_to_run_commands(mock_pull_request, "invalid_user")

        assert result is False
        message = mock_create_comment.call_args[0][0]
        assert "invalid_user is not allowed to run commands" in message
        assert "maintainer1" in message
        assert "rootapprover" in message

    @pytest.mark.asyncio
    async def test_effective_maintainer_logins(self, owners_file_handler: OwnersFileHandler) -> None:
        """Only admin/maintain entries of the full listing count, normalized and cached."""
        owners_file_handler.repository.get_collaborators = Mock(
            return_value=[
                _named_user("Org-Admin", admin=True),
                _named_user("Maintainer", maintain=True),
                _named_user("Writer"),
            ]
        )
        api_call = AsyncMock(side_effect=lambda fn, *a, **k: fn(*a))

        with patch("webhook_server.libs.handlers.owners_files_handler.github_api_call", new=api_call):
            logins = await owners_file_handler.effective_maintainer_logins
            assert logins == {"org-admin", "maintainer"}
            owners_file_handler.repository.get_collaborators.assert_called_once_with()
            assert await owners_file_handler.effective_maintainer_logins == logins
            owners_file_handler.repository.get_collaborators.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_valid_users_to_run_commands(self, owners_file_handler: OwnersFileHandler) -> None:
        owners_file_handler.changed_files = ["file1.py"]
        owners_file_handler.all_repository_approvers_and_reviewers = {
            ".": {"allowed-users": ["allowed-user1", "allowed-user2"]},
        }
        owners_file_handler.all_repository_approvers = ["approver1", "approver2"]
        owners_file_handler.all_pull_request_reviewers = ["reviewer1", "reviewer2"]

        with (
            patch.object(
                owners_file_handler, "get_all_repository_collaborators", return_value=["collaborator1", "collaborator2"]
            ),
            patch.object(
                owners_file_handler, "get_all_repository_contributors", return_value=["contributor1", "contributor2"]
            ),
        ):
            result = await owners_file_handler.valid_users_to_run_commands

        assert result == {
            "approver1",
            "approver2",
            "reviewer1",
            "reviewer2",
            "collaborator1",
            "collaborator2",
            "contributor1",
            "contributor2",
            "allowed-user1",
            "allowed-user2",
        }

    @pytest.mark.asyncio
    async def test_repository_people_getters_and_properties(self, owners_file_handler: OwnersFileHandler) -> None:
        c1, c2 = _named_user("contributor1"), _named_user("contributor2")
        admin, maint, writer = (
            _named_user("admin_user", admin=True),
            _named_user("maintainer_user", maintain=True),
            _named_user("regular_user"),
        )
        owners_file_handler.repository.get_contributors.return_value = [c1, c2]
        owners_file_handler.repository.get_collaborators.return_value = [admin, maint, writer]

        assert await owners_file_handler.repository_contributors == [c1, c2]
        assert await owners_file_handler.repository_collaborators == [admin, maint, writer]
        assert await owners_file_handler.repository_direct_collaborators == [admin, maint, writer]
        owners_file_handler.repository.get_collaborators.assert_any_call(affiliation="direct")

        assert await owners_file_handler.get_all_repository_contributors() == ["contributor1", "contributor2"]
        assert await owners_file_handler.get_all_repository_collaborators() == [
            "admin_user",
            "maintainer_user",
            "regular_user",
        ]
        assert await owners_file_handler.get_all_repository_maintainers() == ["admin_user", "maintainer_user"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("role_name", "expected"),
        [("admin", True), ("maintain", True), ("write", False), ("triage", False), ("none", False)],
    )
    async def test_is_user_repository_maintainer(
        self, owners_file_handler: OwnersFileHandler, role_name: str, expected: bool
    ) -> None:
        owners_file_handler.repository.get_collaborator_role_name = Mock(return_value=role_name)
        api_call = AsyncMock(side_effect=lambda fn, *a, **k: fn(*a))

        with patch("webhook_server.libs.handlers.owners_files_handler.github_api_call", new=api_call):
            result = await owners_file_handler.is_user_repository_maintainer("some-user")

        assert result is expected
        api_call.assert_awaited_once()
        assert api_call.await_args.args[0] == owners_file_handler.repository.get_collaborator_role_name
        owners_file_handler.repository.get_collaborator_role_name.assert_called_once_with("some-user")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("exc", "should_raise"),
        [
            pytest.param(
                UnknownObjectException(status=404, data={"message": "Not Found"}, headers={}),
                False,
                id="unknown-object-404",
            ),
            pytest.param(
                GithubException(status=404, data={"message": "test-approver is not a user"}, headers={}),
                False,
                id="plain-github-exception-404",
            ),
            pytest.param(GithubException(status=500, data={"message": "boom"}, headers={}), True, id="server-500"),
            pytest.param(
                GithubException(status=403, data={"message": "API rate limit exceeded"}, headers={}),
                True,
                id="rate-limit-403",
            ),
        ],
    )
    async def test_is_user_repository_maintainer_github_errors(
        self, owners_file_handler: OwnersFileHandler, exc: GithubException, should_raise: bool
    ) -> None:
        owners_file_handler.repository.get_collaborator_role_name = Mock(side_effect=exc)
        api_call = AsyncMock(side_effect=lambda fn, *a, **k: fn(*a, **k))

        with patch("webhook_server.libs.handlers.owners_files_handler.github_api_call", new=api_call):
            if should_raise:
                with pytest.raises(GithubException) as exc_info:
                    await owners_file_handler.is_user_repository_maintainer("some-user")
                assert exc_info.value is exc
            else:
                assert await owners_file_handler.is_user_repository_maintainer("ghost-user") is False

    @pytest.mark.parametrize(
        ("owners_entry", "sender", "expected"),
        [
            ("MyAkove", "MyAkove", True),
            ("MyAkove", "myakove", True),
            ("@MyAkove", "myakove", True),
            ("  myakove  ", "myakove", True),
            ("MyAkove", "someone-else", False),
        ],
    )
    @pytest.mark.asyncio
    async def test_is_root_approver(
        self, owners_file_handler: OwnersFileHandler, owners_entry: str, sender: str, expected: bool
    ) -> None:
        owners_file_handler.changed_files = ["file1.py"]
        owners_file_handler.all_repository_approvers_and_reviewers = {
            ".": {"approvers": [owners_entry], "reviewers": []}
        }
        assert await owners_file_handler.is_root_approver(sender) is expected

    def test_root_approvers_and_reviewers_properties(self, owners_file_handler: OwnersFileHandler) -> None:
        owners_file_handler.changed_files = ["file1.py"]
        owners_file_handler.all_repository_approvers_and_reviewers = {
            ".": {"approvers": ["approver1", "approver2"], "reviewers": ["reviewer1", "reviewer2"]}
        }
        assert owners_file_handler.root_approvers == ["approver1", "approver2"]
        assert owners_file_handler.root_reviewers == ["reviewer1", "reviewer2"]

        owners_file_handler.all_repository_approvers_and_reviewers = {".": {}}
        assert owners_file_handler.root_approvers == []
        assert owners_file_handler.root_reviewers == []

    @pytest.mark.parametrize(
        ("root_content", "expected"),
        [
            pytest.param({"approvers": ["user1"]}, set(), id="absent-key"),
            pytest.param({"dot-folders": []}, set(), id="empty-list"),
            pytest.param(None, set(), id="none"),
            pytest.param([".github"], set(), id="list"),
            pytest.param(".github", set(), id="scalar"),
            pytest.param({"dot-folders": [".github"]}, {".github"}, id="valid"),
            pytest.param({"dot-folders": [".github/"]}, {".github"}, id="trailing-slash"),
        ],
    )
    def test_dot_folder_allowlist_parsing(
        self, owners_file_handler: OwnersFileHandler, root_content: Any, expected: set[str]
    ) -> None:
        assert owners_file_handler._dot_folder_allowlist(root_content) == expected

    @pytest.mark.parametrize(
        ("dot_folders_val", "expected_set", "expected_errors"),
        [
            pytest.param(".github", set(), 1, id="non-list"),
            pytest.param([1, None, [".github"], {"a": 1}], set(), 4, id="non-string-entries"),
            pytest.param([".git", ".git/", ".git/sub"], set(), 3, id="git-refused"),
            pytest.param(["/abs", "../x", ".github/*"], set(), 3, id="invalid-paths"),
            pytest.param([".github", ".git", "plain", ".pi/", 5], {".github", ".pi"}, 3, id="mixed-keeps-valid"),
        ],
    )
    def test_dot_folder_allowlist_invalid_entries_logged(
        self,
        owners_file_handler: OwnersFileHandler,
        dot_folders_val: Any,
        expected_set: set[str],
        expected_errors: int,
    ) -> None:
        owners_file_handler.logger.error = Mock()
        assert owners_file_handler._dot_folder_allowlist({"dot-folders": dot_folders_val}) == expected_set
        assert owners_file_handler.logger.error.call_count == expected_errors

    @pytest.mark.parametrize(
        ("files", "expected"),
        [
            pytest.param(
                {
                    "OWNERS": {"dot-folders": [".github"], "approvers": ["root_approver"]},
                    ".github/OWNERS": {"approvers": ["github_approver"]},
                    ".github/workflows/OWNERS": {"approvers": ["workflows_approver"]},
                },
                {
                    ".": {"dot-folders": [".github"], "approvers": ["root_approver"]},
                    ".github": {"approvers": ["github_approver"]},
                    ".github/workflows": {"approvers": ["workflows_approver"]},
                },
                id="allowlisted-dir-and-subtree",
            ),
            pytest.param(
                {
                    "OWNERS": {"approvers": ["root_approver"]},
                    ".github/OWNERS": {"approvers": ["github_approver"]},
                    ".github/workflows/OWNERS": {"approvers": ["workflows_approver"]},
                },
                {".": {"approvers": ["root_approver"]}},
                id="absent-key-skips-all",
            ),
            pytest.param(
                {
                    "OWNERS": {"dot-folders": [], "approvers": ["root_approver"]},
                    ".github/OWNERS": {"approvers": ["github_approver"]},
                },
                {".": {"dot-folders": [], "approvers": ["root_approver"]}},
                id="empty-list-skips-all",
            ),
            pytest.param(
                {
                    "OWNERS": {"dot-folders": [".github"], "approvers": ["root_approver"]},
                    ".github/OWNERS": {"approvers": ["github_approver"]},
                    ".pi/OWNERS": {"approvers": ["pi_approver"]},
                },
                {
                    ".": {"dot-folders": [".github"], "approvers": ["root_approver"]},
                    ".github": {"approvers": ["github_approver"]},
                },
                id="unlisted-dot-dir-skipped",
            ),
            pytest.param(
                {
                    "OWNERS": {"dot-folders": [".github/workflows"], "approvers": ["root_approver"]},
                    ".github/workflows/OWNERS": {"approvers": ["workflows_approver"]},
                },
                {".": {"dot-folders": [".github/workflows"], "approvers": ["root_approver"]}},
                id="deeper-entry-loads-nothing",
            ),
            pytest.param(
                {
                    "OWNERS": {"dot-folders": [".github"], "approvers": ["root_approver"]},
                    ".github/OWNERS": {"approvers": ["github_approver"]},
                    "services/api/.github/OWNERS": {"approvers": ["nested_approver"]},
                },
                {
                    ".": {"dot-folders": [".github"], "approvers": ["root_approver"]},
                    ".github": {"approvers": ["github_approver"]},
                },
                id="root-anchored",
            ),
            pytest.param(
                {
                    "OWNERS": {"dot-folders": [".github"], "approvers": ["root_approver"]},
                    ".github/workflows/.release/OWNERS": {"approvers": ["release_approver"]},
                },
                {
                    ".": {"dot-folders": [".github"], "approvers": ["root_approver"]},
                    ".github/workflows/.release": {"approvers": ["release_approver"]},
                },
                id="allowed-root-covers-deeper-dot-dirs",
            ),
            pytest.param(
                {
                    "OWNERS": {"approvers": "not-a-list", "dot-folders": [".github"]},
                    ".github/OWNERS": {"approvers": ["github_approver"]},
                },
                {},
                id="invalid-root-owners-ignored",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_dot_folders_discovery(
        self,
        owners_file_handler: OwnersFileHandler,
        tmp_path: Path,
        files: dict[str, dict[str, object]],
        expected: dict[str, dict[str, Any]],
    ) -> None:
        _prepare_clone(tmp_path, files)
        owners_file_handler.github_webhook.clone_repo_dir = str(tmp_path)
        assert await owners_file_handler.get_all_repository_approvers_and_reviewers() == expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("dot_folders", "expected_root_approvers_required"),
        [([], True), ([".github"], False)],
        ids=["allowlist-absent", "allowlist-present"],
    )
    async def test_dot_folders_owners_honoured_by_merge_gate(
        self,
        owners_file_handler: OwnersFileHandler,
        tmp_path: Path,
        dot_folders: list[str],
        expected_root_approvers_required: bool,
    ) -> None:
        root_owners: dict[str, object] = {"approvers": ["root_approver"]}
        if dot_folders:
            root_owners["dot-folders"] = dot_folders
        _prepare_clone(
            tmp_path,
            {
                "OWNERS": root_owners,
                ".github/workflows/OWNERS": {"root-approvers": False, "approvers": ["workflows_approver"]},
            },
        )
        owners_file_handler.github_webhook.clone_repo_dir = str(tmp_path)
        owners_file_handler.changed_files = [".github/workflows/ci.yaml"]
        owners_file_handler.all_repository_approvers_and_reviewers = (
            await owners_file_handler.get_all_repository_approvers_and_reviewers()
        )
        assert await owners_file_handler.root_approvers_required_for_pr is expected_root_approvers_required
