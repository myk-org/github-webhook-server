"""Tests for webhook_server.utils.podman (rootless podman state repair)."""

import os
import shutil
from collections.abc import Generator
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from webhook_server.utils.podman import (
    _STORAGE_DIRS,
    BOOT_ID_MISMATCH_ERROR,
    NAMESPACE_REEXEC_ERROR,
    PODMAN_BUGS,
    is_live_pause_process,
    is_podman_bug,
    pause_pid_path,
    repair_podman_state,
)


@pytest.fixture
def mock_rmtree(monkeypatch: pytest.MonkeyPatch) -> Generator[Mock]:
    """Patch shutil.rmtree so no real /tmp/storage-run-* directory is ever removed."""
    mock = Mock()
    monkeypatch.setattr(shutil, "rmtree", mock)
    yield mock


@pytest.fixture
def pid_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point pause_pid_path() at a temp XDG_RUNTIME_DIR and return the pid file path."""
    runtime_dir = tmp_path / "runtime"
    path = runtime_dir / "libpod/tmp/pause.pid"
    path.parent.mkdir(parents=True)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime_dir))
    return path


def _fake_proc(monkeypatch: pytest.MonkeyPatch, pid: str, *, cmdline: str, comm: str) -> None:
    """Make /proc/<pid> look alive to is_live_pause_process without touching real /proc."""
    proc_dir = f"/proc/{pid}"
    real_exists = Path.exists
    real_read_text = Path.read_text

    def fake_exists(self: Path) -> bool:
        return True if str(self) == proc_dir else real_exists(self)

    def fake_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if str(self) == f"{proc_dir}/cmdline":
            return cmdline
        if str(self) == f"{proc_dir}/comm":
            return comm
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "exists", fake_exists)
    monkeypatch.setattr(Path, "read_text", fake_read_text)


@pytest.mark.parametrize(
    ("err", "expected"),
    [
        *[pytest.param(f"some output\n{bug}\n", True, id=f"bug-{idx}") for idx, bug in enumerate(PODMAN_BUGS)],
        pytest.param("", False, id="empty"),
        pytest.param("Some other error message", False, id="other-error"),
        pytest.param("Error: current boot ID", False, id="partial-boot-id"),
        pytest.param("cannot re-exec process", False, id="partial-reexec"),
    ],
)
def test_is_podman_bug(err: str, expected: bool) -> None:
    assert is_podman_bug(err=err) is expected


@pytest.mark.parametrize(
    "xdg_runtime_dir",
    [
        pytest.param("/tmp/fake-xdg-runtime", id="xdg-runtime-dir-set"),
        pytest.param(None, id="fallback-to-run-user-uid"),
    ],
)
def test_pause_pid_path(monkeypatch: pytest.MonkeyPatch, xdg_runtime_dir: str | None) -> None:
    if xdg_runtime_dir is None:
        monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
        expected = f"/run/user/{os.getuid()}"
    else:
        monkeypatch.setenv("XDG_RUNTIME_DIR", xdg_runtime_dir)
        expected = xdg_runtime_dir
    assert pause_pid_path() == Path(expected, "libpod/tmp/pause.pid")


@pytest.mark.parametrize(
    ("pid", "proc_info", "expected"),
    [
        pytest.param("4242", ("catatonit\x00-P\x00", "catatonit\n"), True, id="live-catatonit"),
        pytest.param("4242", ("podman\x00pause\x00", "podman\n"), True, id="live-pause-cmdline"),
        pytest.param("4242", ("sleep\x00100\x00", "sleep\n"), False, id="live-non-pause"),
        pytest.param("0", None, False, id="dead-process"),
    ],
)
def test_is_live_pause_process(
    monkeypatch: pytest.MonkeyPatch, pid: str, proc_info: tuple[str, str] | None, expected: bool
) -> None:
    if proc_info is not None:
        _fake_proc(monkeypatch, pid, cmdline=proc_info[0], comm=proc_info[1])
    assert is_live_pause_process(pid=pid) is expected


class TestRepairPodmanState:
    """Test repair_podman_state() removals."""

    @pytest.mark.parametrize(
        ("content", "proc_info"),
        [
            pytest.param("0", None, id="dead-pid"),
            pytest.param("", None, id="empty"),
            pytest.param("  \n", None, id="whitespace"),
            pytest.param("\n", None, id="newline"),
            pytest.param("4242", ("sleep\x00100\x00", "sleep\n"), id="live-non-pause"),
        ],
    )
    def test_namespace_error_removes_stale_pid_file(
        self,
        mock_rmtree: Mock,
        pid_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        content: str,
        proc_info: tuple[str, str] | None,
    ) -> None:
        pid_path.write_text(content)
        if proc_info is not None:
            _fake_proc(monkeypatch, content, cmdline=proc_info[0], comm=proc_info[1])

        assert repair_podman_state(err=NAMESPACE_REEXEC_ERROR) == [str(pid_path)]
        assert not pid_path.exists()
        mock_rmtree.assert_not_called()

    def test_boot_id_error_removes_storage_dirs_and_pid_file(self, mock_rmtree: Mock, pid_path: Path) -> None:
        pid_path.write_text("0")

        removed = repair_podman_state(err=BOOT_ID_MISMATCH_ERROR)

        assert removed == [*_STORAGE_DIRS, str(pid_path)]
        assert [call.args[0] for call in mock_rmtree.call_args_list] == list(_STORAGE_DIRS)
        mock_rmtree.assert_any_call(_STORAGE_DIRS[0], ignore_errors=True)
        assert not pid_path.exists()

    @pytest.mark.parametrize(
        ("cmdline", "comm"),
        [
            pytest.param("catatonit\x00-P\x00", "catatonit\n", id="catatonit-comm"),
            pytest.param("podman\x00pause\x00", "podman\n", id="pause-cmdline"),
        ],
    )
    def test_keeps_pid_file_for_live_pause_process(
        self, mock_rmtree: Mock, pid_path: Path, monkeypatch: pytest.MonkeyPatch, cmdline: str, comm: str
    ) -> None:
        pid_path.write_text("4242")
        _fake_proc(monkeypatch, "4242", cmdline=cmdline, comm=comm)

        assert repair_podman_state(err=NAMESPACE_REEXEC_ERROR) == []
        assert pid_path.read_text() == "4242"
        mock_rmtree.assert_not_called()

    def test_missing_pid_file_is_a_noop(self, mock_rmtree: Mock, pid_path: Path) -> None:
        assert repair_podman_state(err=NAMESPACE_REEXEC_ERROR) == []
        mock_rmtree.assert_not_called()

    def test_oserror_does_not_escape(self, pid_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """An OSError from unlink/rmtree is swallowed: repair returns what it did remove."""
        pid_path.write_text("0")

        def failing_rmtree(path: str, ignore_errors: bool = False) -> None:
            if not ignore_errors:
                raise OSError(f"cannot remove {path}")

        def failing_unlink(self: Path, **kwargs: Any) -> None:
            raise OSError(f"cannot unlink {self}")

        monkeypatch.setattr(shutil, "rmtree", failing_rmtree)
        monkeypatch.setattr(Path, "unlink", failing_unlink)

        assert repair_podman_state(err=BOOT_ID_MISMATCH_ERROR) == list(_STORAGE_DIRS)
        assert pid_path.read_text() == "0"
