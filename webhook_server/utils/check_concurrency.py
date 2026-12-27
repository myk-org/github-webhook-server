"""Cross-process concurrency limiter for heavy PR checks.

Uses kernel-managed ``fcntl.flock`` lock files so the cap applies across all
Uvicorn worker processes without a shared coordinator daemon. If a worker dies
or is killed while holding a slot or waiting in the FIFO queue, the kernel
closes its file descriptors and releases the locks automatically.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import fcntl
import hashlib
import itertools
import logging
import os
import stat
import tempfile
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from weakref import WeakKeyDictionary

# Poll interval for cross-worker slot release notifications (in-process releases wake immediately).
DEFAULT_SLOT_POLL_INTERVAL_SECONDS: float = 0.25

_TICKET_PREFIX = "ticket-"
_TICKET_SUFFIX = ".wait"
_TICKET_COUNTER = itertools.count()

# Per-event-loop wakeup events keyed by slot directory so releasing a slot
# immediately wakes waiters inside the same worker process.
_WAKEUP_EVENTS: WeakKeyDictionary[asyncio.AbstractEventLoop, dict[Path, asyncio.Event]] = WeakKeyDictionary()


@dataclass(frozen=True)
class SlotAcquisition:
    """Outcome of attempting to acquire a check execution slot."""

    acquired: bool
    waited: bool
    slot_index: int | None = None


def _is_private_runtime_dir(path: Path, uid: int) -> bool:
    """Return True when ``path`` is a real directory owned by ``uid`` with no group/other access."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and st.st_uid == uid and (st.st_mode & 0o077) == 0


def check_slots_dir(data_dir: str | None = None) -> Path:
    """Return the cross-worker directory holding check-slot lock files.

    Prefers the user-private ``XDG_RUNTIME_DIR`` when available so other local
    users cannot pre-create or interfere with slot paths. Falls back to a
    UID-scoped directory under ``tempfile.gettempdir()`` whose ownership and
    permissions are verified on every open.
    """
    resolved = os.path.realpath(data_dir or os.environ.get("WEBHOOK_SERVER_DATA_DIR", "/home/podman/data"))
    digest = hashlib.sha1(resolved.encode(), usedforsecurity=False).hexdigest()[:16]
    uid = os.geteuid()

    xdg_runtime = os.environ.get("XDG_RUNTIME_DIR")
    if xdg_runtime:
        runtime_path = Path(xdg_runtime)
        if _is_private_runtime_dir(runtime_path, uid):
            return runtime_path / f"webhook-check-slots-{digest}"

    return Path(tempfile.gettempdir()) / f"webhook-check-slots-{uid}-{digest}"


def _ensure_safe_slot_dir(slot_dir: Path) -> None:
    """Ensure ``slot_dir`` exists as a real, private directory owned by this UID."""
    uid = os.geteuid()
    try:
        slot_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    except FileExistsError:
        pass

    st = os.lstat(slot_dir)
    if not stat.S_ISDIR(st.st_mode):
        raise PermissionError(f"Check slot directory {slot_dir} is not a real directory")
    if st.st_uid != uid:
        raise PermissionError(f"Check slot directory {slot_dir} is owned by uid {st.st_uid}, expected {uid}")
    if st.st_mode & 0o077:
        os.chmod(slot_dir, 0o700)


def _open_lock_file(path: Path) -> int:
    """Open a lock file without following symlinks and verify regular-file ownership."""
    flags = os.O_CREAT | os.O_RDWR | os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(path), flags, 0o600)
    try:
        st = os.fstat(fd)
        uid = os.geteuid()
        if not stat.S_ISREG(st.st_mode):
            raise PermissionError(f"Check slot lock {path} is not a regular file")
        if st.st_uid != uid:
            raise PermissionError(f"Check slot lock {path} is owned by uid {st.st_uid}, expected {uid}")
        if st.st_mode & 0o077:
            os.fchmod(fd, 0o600)
    except Exception:
        os.close(fd)
        raise
    return fd


def _get_wakeup_event(slot_dir: Path) -> asyncio.Event:
    loop = asyncio.get_running_loop()
    per_dir = _WAKEUP_EVENTS.get(loop)
    if per_dir is None:
        per_dir = {}
        _WAKEUP_EVENTS[loop] = per_dir
    event = per_dir.get(slot_dir)
    if event is None:
        event = asyncio.Event()
        per_dir[slot_dir] = event
    return event


def _notify_wakeup(slot_dir: Path) -> None:
    loop = asyncio.get_running_loop()
    per_dir = _WAKEUP_EVENTS.get(loop)
    if not per_dir:
        return
    event = per_dir.get(slot_dir)
    if event is not None:
        event.set()
        per_dir[slot_dir] = asyncio.Event()


def _create_wait_ticket(slot_dir: Path) -> tuple[Path, int]:
    """Create and lock a timestamp-ordered FIFO wait ticket in ``slot_dir``."""
    _ensure_safe_slot_dir(slot_dir)
    name = f"{_TICKET_PREFIX}{time.time_ns():020d}-{os.getpid():07d}-{next(_TICKET_COUNTER):06d}{_TICKET_SUFFIX}"
    ticket_path = slot_dir / name
    fd = _open_lock_file(ticket_path)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        os.close(fd)
        with contextlib.suppress(OSError):
            ticket_path.unlink()
        raise
    return ticket_path, fd


def _remove_wait_ticket(ticket_path: Path, fd: int) -> None:
    """Release and unlink a wait ticket."""
    try:
        with contextlib.suppress(OSError):
            ticket_path.unlink()
    finally:
        try:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            with contextlib.suppress(OSError):
                os.close(fd)


def _has_older_live_ticket(slot_dir: Path, own_name: str | None) -> bool:
    """Return True if another live waiter holds an earlier FIFO ticket.

    Stale tickets left behind by crashed or SIGKILL'd workers are unlocked by
    the kernel; any unlocked ticket encountered ahead of us is reaped in place.
    """
    try:
        entries = sorted(
            name for name in os.listdir(slot_dir) if name.startswith(_TICKET_PREFIX) and name.endswith(_TICKET_SUFFIX)
        )
    except FileNotFoundError:
        return False

    for name in entries:
        if own_name is not None and name >= own_name:
            return False
        candidate = slot_dir / name
        try:
            probe_fd = _open_lock_file(candidate)
        except FileNotFoundError:
            continue
        except OSError:
            # Unreadable or symlinked entry: treat as non-blocking rather than crashing peers.
            continue
        try:
            fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                # Actively held by an earlier live waiter (possibly in another worker process).
                return True
            continue
        else:
            # Lock succeeded: owner process exited or was killed; reap the dead ticket.
            with contextlib.suppress(OSError):
                candidate.unlink()
            with contextlib.suppress(OSError):
                fcntl.flock(probe_fd, fcntl.LOCK_UN)
        finally:
            with contextlib.suppress(OSError):
                os.close(probe_fd)
    return False


def _try_acquire_slot(slot_dir: Path, max_slots: int, own_ticket: str | None = None) -> tuple[int, int] | None:
    """Try to acquire any free flock slot in ``[0, max_slots)`` without blocking.

    Respects FIFO ticket order across all worker processes so a busy worker
    cannot starve queued checks in another worker. Returns ``(slot_index, fd)``
    on success or ``None`` if all slots are held or an earlier waiter is ahead.
    """
    _ensure_safe_slot_dir(slot_dir)
    if _has_older_live_ticket(slot_dir=slot_dir, own_name=own_ticket):
        return None
    for slot_index in range(max_slots):
        slot_path = slot_dir / f"slot-{slot_index}.lock"
        fd = _open_lock_file(slot_path)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                continue
            raise
        return slot_index, fd
    return None


def _release_slot(fd: int, slot_dir: Path) -> None:
    """Release an acquired flock slot and wake local waiters."""
    try:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)
        _notify_wakeup(slot_dir)


@contextlib.asynccontextmanager
async def acquire_check_slot(
    max_slots: int,
    slot_dir: Path,
    *,
    poll_interval: float = DEFAULT_SLOT_POLL_INTERVAL_SECONDS,
    on_wait: Callable[[], Awaitable[None]] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    logger: logging.Logger | None = None,
    log_prefix: str = "",
    check_name: str = "",
) -> AsyncGenerator[SlotAcquisition]:
    """Acquire one cross-process check execution slot, waiting until one is free.

    Slots are numbered ``0 .. max_slots - 1`` inside ``slot_dir`` and ordered
    FIFO across worker processes via kernel-locked wait tickets. ``on_wait`` is
    invoked at most once when all slots are busy (or earlier waiters are queued).
    If ``should_cancel`` returns ``True`` while waiting, yields
    ``SlotAcquisition(acquired=False, waited=...)`` without holding a slot.
    """
    if max_slots < 1:
        raise ValueError(f"max_slots must be >= 1, got {max_slots}")

    waited = False
    on_wait_called = False
    wait_started: float | None = None
    acquired: tuple[int, int] | None = None
    ticket: tuple[Path, int] | None = None

    try:
        while True:
            if should_cancel is not None and should_cancel():
                yield SlotAcquisition(acquired=False, waited=waited)
                return

            event = _get_wakeup_event(slot_dir)
            own_ticket_name = ticket[0].name if ticket is not None else None
            acquired = _try_acquire_slot(slot_dir=slot_dir, max_slots=max_slots, own_ticket=own_ticket_name)
            if acquired is not None:
                break

            if ticket is None:
                ticket = _create_wait_ticket(slot_dir)

            if not waited:
                waited = True
                wait_started = time.monotonic()
                if logger is not None:
                    logger.info(
                        f"{log_prefix} Waiting for a check slot for {check_name or 'check'} (limit: {max_slots})"
                    )

            if on_wait is not None and not on_wait_called:
                on_wait_called = True
                await on_wait()
                # Re-check immediately after on_wait (an await point where a slot may have freed).
                continue

            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(event.wait(), timeout=poll_interval)
    finally:
        if ticket is not None:
            _remove_wait_ticket(ticket[0], ticket[1])
            ticket = None
            _notify_wakeup(slot_dir)

    slot_index, fd = acquired
    if waited and logger is not None and wait_started is not None:
        wait_seconds = time.monotonic() - wait_started
        logger.info(
            f"{log_prefix} Acquired check slot {slot_index + 1}/{max_slots} for {check_name or 'check'} "
            f"after waiting {wait_seconds:.1f}s"
        )

    try:
        yield SlotAcquisition(acquired=True, waited=waited, slot_index=slot_index)
    finally:
        _release_slot(fd, slot_dir)
