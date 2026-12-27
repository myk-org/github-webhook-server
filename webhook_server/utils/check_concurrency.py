import asyncio
import contextlib
import errno
import fcntl
import hashlib
import logging
import os
import tempfile
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from weakref import WeakKeyDictionary

DEFAULT_SLOT_POLL_INTERVAL: float = 0.25


@dataclass(frozen=True, slots=True)
class SlotAcquisition:
    """Outcome of waiting for a cross-process check execution slot."""

    acquired: bool
    waited: bool
    slot_index: int | None = None


_WAKEUP_EVENTS: WeakKeyDictionary[asyncio.AbstractEventLoop, dict[Path, asyncio.Event]] = WeakKeyDictionary()


def check_slots_dir(data_dir: str | None = None) -> Path:
    """Return the cross-worker directory holding check-slot lock files.

    Scoped by a hash of the resolved data directory so all Uvicorn workers of one
    server share the same slots while independent servers (or test runs) stay isolated.
    """
    resolved = os.path.realpath(data_dir or os.environ.get("WEBHOOK_SERVER_DATA_DIR", "/home/podman/data"))
    digest = hashlib.sha1(resolved.encode(), usedforsecurity=False).hexdigest()[:16]
    return Path(tempfile.gettempdir()) / f"webhook-check-slots-{digest}"


def _get_wakeup_event(slot_dir: Path) -> asyncio.Event:
    loop = asyncio.get_running_loop()
    per_dir = _WAKEUP_EVENTS.setdefault(loop, {})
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


def _try_acquire_slot(slot_dir: Path, max_slots: int) -> tuple[int, int] | None:
    """Try to acquire any free flock slot in ``[0, max_slots)`` without blocking.

    Returns ``(slot_index, fd)`` on success or ``None`` if all slots are held.
    Opens with ``O_CLOEXEC`` so child subprocesses (tox, pre-commit, podman)
    never inherit the lock descriptor.
    """
    slot_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    for slot_index in range(max_slots):
        slot_path = slot_dir / f"slot-{slot_index}.lock"
        fd = os.open(str(slot_path), os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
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
    *,
    max_slots: int,
    slot_dir: Path,
    poll_interval: float = DEFAULT_SLOT_POLL_INTERVAL,
    logger: logging.Logger | None = None,
    log_prefix: str = "",
    check_name: str = "",
    on_wait: Callable[[], Awaitable[None]] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> AsyncGenerator[SlotAcquisition]:
    """Acquire one cross-process check execution slot via ``fcntl.flock``.

    Waits asynchronously without holding a worker thread, waking immediately when a
    slot is released in the same process and polling every ``poll_interval`` seconds
    for releases from other Uvicorn worker processes (or killed workers, whose locks
    the kernel frees automatically).
    """
    if max_slots < 1:
        raise ValueError(f"max_slots must be >= 1, got {max_slots}")

    acquired: tuple[int, int] | None = None
    waited = False
    wait_started = 0.0
    on_wait_called = False

    while True:
        if should_cancel is not None and should_cancel():
            yield SlotAcquisition(acquired=False, waited=waited)
            return

        event = _get_wakeup_event(slot_dir)
        acquired = _try_acquire_slot(slot_dir=slot_dir, max_slots=max_slots)
        if acquired is not None:
            break

        if not waited:
            waited = True
            wait_started = time.monotonic()
            if logger is not None:
                logger.info(f"{log_prefix} Waiting for a check slot for {check_name or 'check'} (limit: {max_slots})")

        if on_wait is not None and not on_wait_called:
            on_wait_called = True
            await on_wait()
            # Re-check immediately after on_wait (an await point where a slot may have freed).
            continue

        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(event.wait(), timeout=poll_interval)

    slot_index, fd = acquired
    if waited and logger is not None:
        elapsed = time.monotonic() - wait_started
        logger.info(f"{log_prefix} Acquired check slot {slot_index} for {check_name or 'check'} after {elapsed:.1f}s")

    try:
        yield SlotAcquisition(acquired=True, waited=waited, slot_index=slot_index)
    finally:
        _release_slot(fd=fd, slot_dir=slot_dir)
