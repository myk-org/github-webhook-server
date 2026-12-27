"""Tests for cross-process check concurrency slot limiting."""

from __future__ import annotations

import asyncio
import fcntl
import os
import signal
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from webhook_server.utils.check_concurrency import (
    SlotAcquisition,
    acquire_check_slot,
    check_slots_dir,
)


class TestCheckConcurrency:
    """Unit and real cross-process tests for flock-based check slot limiting."""

    async def test_limits_concurrent_runs_and_drains_queue(self, tmp_path: Path) -> None:
        """With limit=2 and 10 concurrent tasks, at most 2 hold slots and all 10 finish."""
        slot_dir = tmp_path / "slots"
        active = 0
        peak = 0
        waited_flags: list[bool] = []
        two_active = asyncio.Event()
        release_first_wave = asyncio.Event()

        async def worker(idx: int) -> None:
            nonlocal active, peak
            async with acquire_check_slot(
                max_slots=2,
                slot_dir=slot_dir,
                poll_interval=0.01,
                check_name=f"check-{idx}",
            ) as slot:
                assert slot.acquired is True
                assert slot.slot_index in (0, 1)
                waited_flags.append(slot.waited)
                active += 1
                peak = max(peak, active)
                if active == 2 and not two_active.is_set():
                    two_active.set()
                if not release_first_wave.is_set():
                    await release_first_wave.wait()
                await asyncio.sleep(0)
                active -= 1

        tasks = [asyncio.create_task(worker(i)) for i in range(10)]
        await asyncio.wait_for(two_active.wait(), timeout=5.0)
        # Let remaining tasks attempt acquisition and enter the wait loop
        await asyncio.sleep(0)
        assert active == 2
        release_first_wave.set()
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=5.0)

        assert peak == 2
        assert active == 0
        assert len(waited_flags) == 10
        assert waited_flags.count(False) == 2
        assert waited_flags.count(True) == 8

    async def test_enforces_limit_across_multiple_processes(self, tmp_path: Path) -> None:
        """Multiple worker processes sharing one slot directory never exceed max_slots."""
        slot_dir = tmp_path / "mp-slots"
        state_file = tmp_path / "state.txt"
        state_lock = tmp_path / "state.lock"
        state_file.write_text("0 0 0\n", encoding="utf-8")

        # Worker script acquires 2 jobs sequentially from the shared pool and records
        # current active count, peak active count, and total completions atomically.
        worker_code = """
import asyncio, fcntl, sys, time
from pathlib import Path
from webhook_server.utils.check_concurrency import acquire_check_slot

slot_dir = Path(sys.argv[1])
state_file = Path(sys.argv[2])
state_lock = Path(sys.argv[3])
jobs = int(sys.argv[4])

def update_state(delta: int, completed: int = 0) -> None:
    with state_lock.open("a+", encoding="utf-8") as lk:
        fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
        active, peak, done = map(int, state_file.read_text(encoding="utf-8").split())
        active += delta
        if active > peak:
            peak = active
        done += completed
        state_file.write_text(f"{active} {peak} {done}\\n", encoding="utf-8")
        fcntl.flock(lk.fileno(), fcntl.LOCK_UN)

async def main() -> None:
    for i in range(jobs):
        async with acquire_check_slot(max_slots=2, slot_dir=slot_dir, poll_interval=0.01, check_name=f"job-{i}"):
            update_state(delta=1)
            await asyncio.sleep(0.05)
            update_state(delta=-1, completed=1)

asyncio.run(main())
"""
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", worker_code, str(slot_dir), str(state_file), str(state_lock), "2"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for _ in range(5)
        ]
        try:
            for proc in procs:
                _, stderr = await asyncio.to_thread(proc.communicate, 20)
                assert proc.returncode == 0, f"worker failed: {stderr}"
        finally:
            for proc in procs:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()

        active, peak, completed = map(int, state_file.read_text(encoding="utf-8").split())
        assert active == 0
        assert peak <= 2
        assert peak == 2
        assert completed == 10

    async def test_slot_freed_after_exception_and_cancellation(self, tmp_path: Path) -> None:
        """A held slot is released on both unexpected exceptions and task cancellation."""
        slot_dir = tmp_path / "slots"

        with pytest.raises(RuntimeError, match="boom"):
            async with acquire_check_slot(max_slots=1, slot_dir=slot_dir, poll_interval=0.01):
                raise RuntimeError("boom")

        # Slot must be immediately available after exception
        async with acquire_check_slot(max_slots=1, slot_dir=slot_dir, poll_interval=0.01) as slot:
            assert slot == SlotAcquisition(acquired=True, waited=False, slot_index=0)

        # Cancel a task while holding the only slot
        acquired_evt = asyncio.Event()
        hold_evt = asyncio.Event()

        async def holder() -> None:
            async with acquire_check_slot(max_slots=1, slot_dir=slot_dir, poll_interval=0.01):
                acquired_evt.set()
                await hold_evt.wait()

        holder_task = asyncio.create_task(holder())
        await asyncio.wait_for(acquired_evt.wait(), timeout=5.0)
        holder_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await holder_task

        # Slot must be immediately available after cancellation
        async with acquire_check_slot(max_slots=1, slot_dir=slot_dir, poll_interval=0.01) as slot:
            assert slot == SlotAcquisition(acquired=True, waited=False, slot_index=0)

    async def test_slot_freed_when_worker_process_killed(self, tmp_path: Path) -> None:
        """When a worker holding a slot dies via SIGKILL, the kernel frees the flock."""
        slot_dir = tmp_path / "kill-slots"
        holder_code = """
import fcntl, os, sys, time
from pathlib import Path
slot_dir = Path(sys.argv[1])
slot_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
fd = os.open(str(slot_dir / "slot-0.lock"), os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
print("LOCKED", flush=True)
time.sleep(60)
"""
        proc = subprocess.Popen(
            [sys.executable, "-c", holder_code, str(slot_dir)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert proc.stdout is not None
            line = await asyncio.to_thread(proc.stdout.readline)
            assert line.strip() == "LOCKED"

            # Confirm the slot is locked right now
            probe_fd = os.open(str(slot_dir / "slot-0.lock"), os.O_RDWR)
            try:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(probe_fd)

            os.kill(proc.pid, signal.SIGKILL)
            await asyncio.to_thread(proc.wait, 5)

            # Parent can now immediately acquire slot 0
            async with acquire_check_slot(max_slots=1, slot_dir=slot_dir, poll_interval=0.01) as slot:
                assert slot == SlotAcquisition(acquired=True, waited=False, slot_index=0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    async def test_on_wait_and_should_cancel_behavior(self, tmp_path: Path) -> None:
        """on_wait runs only when blocked (once), and should_cancel aborts without holding a slot."""
        slot_dir = tmp_path / "slots"
        on_wait_calls = 0
        waited_evt = asyncio.Event()
        cancelled = False

        async def on_wait() -> None:
            nonlocal on_wait_calls
            on_wait_calls += 1
            waited_evt.set()

        # Not called when slot is immediately free
        async with acquire_check_slot(max_slots=1, slot_dir=slot_dir, poll_interval=0.01, on_wait=on_wait) as first:
            assert first.waited is False
            assert on_wait_calls == 0

            # Second waiter blocks, triggers on_wait once, then exits cleanly when should_cancel turns True
            async def waiter() -> SlotAcquisition:
                async with acquire_check_slot(
                    max_slots=1,
                    slot_dir=slot_dir,
                    poll_interval=0.01,
                    on_wait=on_wait,
                    should_cancel=lambda: cancelled,
                    logger=Mock(),
                    log_prefix="[TEST]",
                    check_name="tox",
                ) as slot:
                    return slot

            waiter_task = asyncio.create_task(waiter())
            await asyncio.wait_for(waited_evt.wait(), timeout=5.0)
            assert on_wait_calls == 1
            cancelled = True
            result = await asyncio.wait_for(waiter_task, timeout=5.0)
            assert result == SlotAcquisition(acquired=False, waited=True, slot_index=None)
            assert on_wait_calls == 1

    async def test_invalid_max_slots_raises_value_error(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="max_slots must be >= 1"):
            async with acquire_check_slot(max_slots=0, slot_dir=tmp_path):
                pass  # pragma: no cover

    def test_check_slots_dir_is_deterministic_and_scoped(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        dir_a = tmp_path / "server-a"
        dir_b = tmp_path / "server-b"
        runtime_dir = tmp_path / "xdg-runtime"
        dir_a.mkdir()
        dir_b.mkdir()
        runtime_dir.mkdir(mode=0o700)
        monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
        assert check_slots_dir(str(dir_a)) == check_slots_dir(str(dir_a))
        assert check_slots_dir(str(dir_a)) != check_slots_dir(str(dir_b))

        monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime_dir))
        assert check_slots_dir(str(dir_a)).parent == runtime_dir

    async def test_rejects_symlink_slot_dir_and_lock_file(self, tmp_path: Path) -> None:
        """Symlinked slot directories and lock files are rejected to prevent local-user interference."""
        real_target = tmp_path / "real-target"
        real_target.mkdir(mode=0o700)
        symlink_dir = tmp_path / "symlink-slots"
        symlink_dir.symlink_to(real_target)

        with pytest.raises(PermissionError, match="not a real directory"):
            async with acquire_check_slot(max_slots=1, slot_dir=symlink_dir):
                pass  # pragma: no cover

        slot_dir = tmp_path / "valid-slots"
        slot_dir.mkdir(mode=0o700)
        decoy = tmp_path / "decoy.lock"
        decoy.write_text("", encoding="utf-8")
        (slot_dir / "slot-0.lock").symlink_to(decoy)

        with pytest.raises(OSError):
            async with acquire_check_slot(max_slots=1, slot_dir=slot_dir):
                pass  # pragma: no cover

    async def test_fifo_ordering_and_reaps_dead_worker_ticket(self, tmp_path: Path) -> None:
        """Earlier waiters are admitted before later ones, and dead SIGKILL'd waiter tickets are reaped."""
        slot_dir = tmp_path / "fifo-slots"
        order: list[str] = []
        second_queued = asyncio.Event()
        third_queued = asyncio.Event()

        async with acquire_check_slot(max_slots=1, slot_dir=slot_dir, poll_interval=0.01):
            # Spawn a dead waiter in a child process holding an older FIFO ticket, then SIGKILL it
            dead_waiter_code = """
import fcntl, os, sys, time
from pathlib import Path
slot_dir = Path(sys.argv[1])
ticket = slot_dir / "ticket-00000000000000000001-0000001-000000.wait"
fd = os.open(str(ticket), os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
print("QUEUED", flush=True)
time.sleep(60)
"""
            dead_proc = subprocess.Popen(
                [sys.executable, "-c", dead_waiter_code, str(slot_dir)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                assert dead_proc.stdout is not None
                assert (await asyncio.to_thread(dead_proc.stdout.readline)).strip() == "QUEUED"

                async def waiter(label: str, queued_evt: asyncio.Event) -> None:
                    async def _on_wait() -> None:
                        queued_evt.set()

                    async with acquire_check_slot(
                        max_slots=1,
                        slot_dir=slot_dir,
                        poll_interval=0.01,
                        on_wait=_on_wait,
                    ):
                        order.append(label)

                t1 = asyncio.create_task(waiter("first", second_queued))
                await asyncio.wait_for(second_queued.wait(), timeout=5.0)
                t2 = asyncio.create_task(waiter("second", third_queued))
                await asyncio.wait_for(third_queued.wait(), timeout=5.0)

                os.kill(dead_proc.pid, signal.SIGKILL)
                await asyncio.to_thread(dead_proc.wait, 5)
            finally:
                if dead_proc.poll() is None:
                    dead_proc.kill()
                    dead_proc.wait()

        await asyncio.wait_for(asyncio.gather(t1, t2), timeout=5.0)
        assert order == ["first", "second"]
        assert not list(slot_dir.glob("ticket-*.wait"))
