"""Cross-process lock that serializes OAuth refreshes against one credential store.

Providers rotate refresh tokens on use: spending one invalidates it, and some
providers treat a second use of a spent token as replay and revoke the whole
grant. One Tau process already serializes its own refreshes with an
``asyncio.Lock``, but hosts such as tlon run many Tau processes against the
same ``credentials.json``. Without a lock they share, two processes can read
the same credential and spend its refresh token together.

The lock is an advisory lock on ``credentials.json.lock`` beside the store. It
is taken by polling a non-blocking ``flock`` so the event loop never blocks
and cancellation never strands a held lock in a worker thread. The operating
system releases the lock when its holder exits, so a crashed process cannot
wedge the others.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path

DEFAULT_LOCK_TIMEOUT_SECONDS = 120.0
DEFAULT_LOCK_POLL_SECONDS = 0.05


class CredentialLockTimeoutError(RuntimeError):
    """Raised when another process holds the refresh lock for too long."""


def credential_lock_path(credentials_path: Path) -> Path:
    """Return the lock file that guards refreshes of ``credentials_path``."""
    return credentials_path.with_name(f"{credentials_path.name}.lock")


@asynccontextmanager
async def credential_refresh_lock(
    credentials_path: Path,
    *,
    timeout_seconds: float = DEFAULT_LOCK_TIMEOUT_SECONDS,
    poll_seconds: float = DEFAULT_LOCK_POLL_SECONDS,
) -> AsyncIterator[None]:
    """Hold the cross-process refresh lock for one credential store.

    Each acquisition opens its own descriptor, and ``flock`` locks belong to
    the open file description, so two holders in one process exclude each
    other just as two processes do.
    """
    lock_path = credential_lock_path(credentials_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_seconds
        while not _try_lock(descriptor):
            if loop.time() >= deadline:
                raise CredentialLockTimeoutError(
                    "Timed out waiting for another Tau process to refresh OAuth credentials "
                    f"(lock: {lock_path})"
                )
            await asyncio.sleep(poll_seconds)
        try:
            yield
        finally:
            _unlock(descriptor)
    finally:
        os.close(descriptor)


def _select_locker() -> tuple[Callable[[int], bool], Callable[[int], None]]:
    try:
        import fcntl
    except ImportError:
        pass
    else:

        def try_flock(descriptor: int) -> bool:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            return True

        def unlock_flock(descriptor: int) -> None:
            fcntl.flock(descriptor, fcntl.LOCK_UN)

        return try_flock, unlock_flock

    try:
        import msvcrt
    except ImportError:
        pass
    else:
        # Windows has no flock; lock the first byte of the file instead.

        def try_msvcrt(descriptor: int) -> bool:
            os.lseek(descriptor, 0, os.SEEK_SET)
            try:
                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
            except OSError:
                return False
            return True

        def unlock_msvcrt(descriptor: int) -> None:
            os.lseek(descriptor, 0, os.SEEK_SET)
            msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]

        return try_msvcrt, unlock_msvcrt

    # No advisory locking available: refreshes stay serialized within this
    # process by the caller's asyncio lock, which is the best we can do.
    def always_lock(_descriptor: int) -> bool:
        return True

    def no_unlock(_descriptor: int) -> None:
        return None

    return always_lock, no_unlock


_try_lock, _unlock = _select_locker()
