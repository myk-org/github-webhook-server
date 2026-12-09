"""Tests for webhook_server.web.tool_server standalone server."""

from __future__ import annotations

import threading
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from webhook_server.libs.handlers.runner_handler import _build_custom_tools
from webhook_server.web.tool_server import handle_tool_request, start_tool_server

MOCK_TARGET = "webhook_server.web.tool_server.asyncio.create_subprocess_exec"


def _create_app() -> web.Application:
    app = web.Application()
    app.router.add_post("/tools/run", handle_tool_request)
    return app


@pytest.fixture
async def client() -> AsyncIterator[TestClient]:
    app = _create_app()
    server = TestServer(app)
    _client = TestClient(server)
    await _client.start_server()
    yield _client
    await _client.close()


class TestToolServerEndpoint:
    """Test suite for /tools/run endpoint."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("payload", "stdout", "returncode", "expected_argv"),
        [
            pytest.param(
                {"tool": "git_diff", "cwd": "/tmp/test-repo", "args": "origin/main --stat"},
                b"file.py | 2 +-\n",
                0,
                ("git", "-C", "/tmp/test-repo", "diff", "origin/main", "--stat"),
                id="git-diff",
            ),
            pytest.param(
                {"tool": "git_diff", "cwd": "/tmp/test-repo", "args": "HEAD"},
                b"file.py | 2 +-\n",
                1,
                ("git", "-C", "/tmp/test-repo", "diff", "HEAD"),
                id="git-diff-exit-1-is-success",
            ),
            pytest.param(
                {"tool": "git_log", "cwd": "/tmp/test-repo", "args": "origin/main..HEAD --oneline"},
                b"abc1234 feat: add feature\n",
                0,
                ("git", "-C", "/tmp/test-repo", "log", "origin/main..HEAD", "--oneline"),
                id="git-log",
            ),
            pytest.param(
                {"tool": "git_log", "cwd": "/tmp/test-repo", "args": "--raw -5"},
                b"output\n",
                0,
                ("git", "-C", "/tmp/test-repo", "log", "--raw", "-5"),
                id="git-log-unblocked-flag",
            ),
            pytest.param(
                {"tool": "git_show", "cwd": "/tmp/test-repo", "args": "HEAD"},
                b"commit abc1234\nAuthor: test\n",
                0,
                ("git", "-C", "/tmp/test-repo", "show", "HEAD"),
                id="git-show",
            ),
            pytest.param(
                {"tool": "git_status", "cwd": "/tmp/path with spaces/repo", "args": ""},
                b"On branch main\n",
                0,
                ("git", "-C", "/tmp/path with spaces/repo", "status"),
                id="git-status-cwd-with-spaces",
            ),
            pytest.param(
                {"tool": "git_rm", "cwd": "/tmp/test-repo", "args": "path/to/file.py"},
                b"rm 'path/to/file.py'\n",
                0,
                ("git", "-C", "/tmp/test-repo", "rm", "path/to/file.py"),
                id="git-rm",
            ),
        ],
    )
    async def test_allowed_tools_succeed(
        self,
        client: TestClient,
        payload: dict[str, Any],
        stdout: bytes,
        returncode: int,
        expected_argv: tuple[str, ...],
    ) -> None:
        with patch(MOCK_TARGET) as mock_proc:
            process = AsyncMock()
            process.communicate.return_value = (stdout, b"")
            process.returncode = returncode
            mock_proc.return_value = process

            resp = await client.post("/tools/run", json=payload)

        assert resp.status == 200
        data = await resp.json()
        assert data["success"] is True
        assert stdout.decode() in data["output"]
        assert mock_proc.call_args[0] == expected_argv

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("tool", "args"),
        [
            pytest.param("git_rm", "--cached file.py", id="rm-cached"),
            pytest.param("git_rm", "-r .", id="rm-r"),
            pytest.param("git_rm", "-f file.py", id="rm-f"),
            pytest.param("git_rm", "--force file.py", id="rm-force"),
            pytest.param("git_rm", "--pathspec-from-file=/tmp/files.txt", id="rm-pathspec-from-file"),
            pytest.param("git_rm", "-rf .", id="rm-rf"),
            pytest.param("git_rm", "-fr file.py", id="rm-fr"),
            pytest.param("git_diff", "--no-index /a /b", id="diff-no-index"),
            pytest.param("git_diff", "--output=/tmp/x HEAD", id="diff-output-equals"),
        ],
    )
    async def test_blocked_flags_return_403(self, client: TestClient, tool: str, args: str) -> None:
        resp = await client.post("/tools/run", json={"tool": tool, "cwd": "/tmp/test-repo", "args": args})
        assert resp.status == 403
        data = await resp.json()
        assert "not allowed" in data["detail"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("payload", "expected_status", "expected_detail"),
        [
            pytest.param(
                {"tool": "git_push", "cwd": "/tmp/test-repo", "args": "origin main"},
                404,
                "Unknown tool",
                id="unknown-tool",
            ),
            pytest.param({"cwd": "/tmp/test-repo", "args": "status"}, 400, "Missing 'tool'", id="missing-tool"),
            pytest.param({"tool": "git_status", "args": ""}, 400, "Missing 'cwd'", id="missing-cwd"),
        ],
    )
    async def test_invalid_requests(
        self,
        client: TestClient,
        payload: dict[str, Any],
        expected_status: int,
        expected_detail: str,
    ) -> None:
        resp = await client.post("/tools/run", json=payload)
        assert resp.status == expected_status
        data = await resp.json()
        assert expected_detail in data["detail"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("tool", "returncode", "stderr"),
        [
            pytest.param("git_diff", 128, b"fatal: not a git repository\n", id="diff-128"),
            pytest.param("git_log", 1, b"fatal: bad default revision\n", id="log-1"),
        ],
    )
    async def test_command_failure_returns_stderr(
        self,
        client: TestClient,
        tool: str,
        returncode: int,
        stderr: bytes,
    ) -> None:
        with patch(MOCK_TARGET) as mock_proc:
            process = AsyncMock()
            process.communicate.return_value = (b"", stderr)
            process.returncode = returncode
            mock_proc.return_value = process

            resp = await client.post("/tools/run", json={"tool": tool, "cwd": "/tmp/test-repo", "args": "HEAD"})

        assert resp.status == 200
        data = await resp.json()
        assert data["success"] is False
        assert stderr.decode().strip() in data["output"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("extra_payload", "expected_text"),
        [
            pytest.param({}, "timed out", id="default-timeout"),
            pytest.param({"timeout": 5}, "timed out after 5s", id="custom-timeout"),
        ],
    )
    async def test_timeout_kills_process(
        self,
        client: TestClient,
        extra_payload: dict[str, Any],
        expected_text: str,
    ) -> None:
        with patch(MOCK_TARGET) as mock_proc:
            process = AsyncMock()
            process.communicate.side_effect = TimeoutError()
            process.kill = Mock()
            process.wait = AsyncMock()
            mock_proc.return_value = process

            resp = await client.post(
                "/tools/run",
                json={"tool": "git_diff", "cwd": "/tmp/test-repo", "args": "HEAD", **extra_payload},
            )

        assert resp.status == 200
        data = await resp.json()
        assert data["success"] is False
        assert expected_text in data["output"]
        process.kill.assert_called_once()

    @pytest.mark.asyncio
    async def test_output_capped_at_50k(self, client: TestClient) -> None:
        with patch(MOCK_TARGET) as mock_proc:
            process = AsyncMock()
            process.communicate.return_value = (b"x" * 100_000, b"")
            process.returncode = 0
            mock_proc.return_value = process

            resp = await client.post("/tools/run", json={"tool": "git_diff", "cwd": "/tmp/test-repo", "args": "HEAD"})

        assert resp.status == 200
        data = await resp.json()
        assert data["success"] is True
        assert len(data["output"]) == 50_000

    @pytest.mark.asyncio
    async def test_oserror_exception(self, client: TestClient) -> None:
        with patch(MOCK_TARGET, side_effect=OSError("No such file or directory")):
            resp = await client.post("/tools/run", json={"tool": "git_diff", "cwd": "/tmp/test-repo", "args": "HEAD"})

        assert resp.status == 200
        data = await resp.json()
        assert data["success"] is False
        assert "No such file" in data["output"]


class TestBuildCustomTools:
    """Test suite for _build_custom_tools helper."""

    @pytest.mark.parametrize(
        "selected",
        [
            pytest.param(["git_diff", "git_log"], id="subset"),
            pytest.param(["git_diff", "git_log", "git_show", "git_status", "git_rm"], id="all-five"),
        ],
    )
    def test_builds_selected_tools(self, selected: list[str]) -> None:
        tools = _build_custom_tools("/data/worktrees/abc123", selected)
        assert [t["name"] for t in tools] == selected
        assert all(t["http"]["body_template"]["cwd"] == "/data/worktrees/abc123" for t in tools)

    def test_tool_structure_and_custom_port(self) -> None:
        tool = _build_custom_tools("/tmp/my-worktree", ["git_diff"])[0]
        assert tool["name"] == "git_diff"
        assert "description" in tool
        assert tool["parameters"]["type"] == "object"
        assert "args" in tool["parameters"]["properties"]
        assert tool["parameters"]["required"] == ["args"]
        assert tool["http"]["method"] == "POST"
        assert tool["http"]["url"] == "http://127.0.0.1:5001/tools/run"
        assert tool["http"]["body_template"] == {"tool": "git_diff", "cwd": "/tmp/my-worktree", "args": "{args}"}

        custom = _build_custom_tools("/tmp/wt", ["git_diff"], server_port=8080)[0]
        assert custom["http"]["url"] == "http://127.0.0.1:8080/tools/run"

    def test_unknown_tool_raises_keyerror(self) -> None:
        with pytest.raises(KeyError):
            _build_custom_tools("/tmp/wt", ["nonexistent_tool"])


class TestStartToolServer:
    """start_tool_server waits for the ready event and propagates bind errors."""

    def test_returns_thread_after_ready_event(self) -> None:
        """A ready server returns its daemon thread; the call blocks until the socket is bound."""

        def _ready_only(_port: int, ready_event: threading.Event, bind_error: list[BaseException]) -> None:
            ready_event.set()

        with patch("webhook_server.web.tool_server._run_server", side_effect=_ready_only):
            thread = start_tool_server(port=5002)

        assert thread.name == "tool-server"
        assert thread.daemon is True
        thread.join(timeout=5)
        assert not thread.is_alive()

    def test_raises_on_bind_error(self) -> None:
        """A bind failure recorded by the server thread is re-raised by start_tool_server."""

        def _bind_failure(_port: int, ready_event: threading.Event, bind_error: list[BaseException]) -> None:
            bind_error.append(OSError("Address already in use"))
            ready_event.set()

        with patch("webhook_server.web.tool_server._run_server", side_effect=_bind_failure):
            with pytest.raises(OSError, match="Address already in use"):
                start_tool_server(port=5002)
