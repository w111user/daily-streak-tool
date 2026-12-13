"""Persistent advisory single-instance lock for Telegram Controller v2."""

from __future__ import annotations

import errno
import fcntl
import json
import logging
import os
from pathlib import Path
import time
from uuid import uuid4
import weakref


logger = logging.getLogger(__name__)

DEFAULT_LOCK_FILENAME = "telegram-controller.lock"

_ACTIVE_LOCKS: weakref.WeakSet["ControllerLock"] = weakref.WeakSet()


def _close_inherited_locks_in_forked_child() -> None:
    """Drop inherited ControllerLock descriptors across raw os.fork() without unlocking parent."""
    for lock in list(_ACTIVE_LOCKS):
        fd = lock._fd
        lock._fd = None
        lock._is_acquired = False
        lock._token = None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
    _ACTIVE_LOCKS.clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_close_inherited_locks_in_forked_child)


class ControllerLock:
    """Exclusive single-instance lock backed by a persistent kernel advisory ``flock``.

    Guarantees:
    - Mutual exclusion is enforced by the OS kernel open-file-description lock
      (``fcntl.flock(fd, LOCK_EX | LOCK_NB)``), never by fragile PID polling or
      stale-file unlinking.
    - The lock file is created with ``0o600`` permissions and kept persistent on
      disk across releases so active inodes are never unlinked or replaced.
    - Informational JSON metadata (``pid``, ``token``, ``created_at``) is written
      only after kernel lock ownership is established.
    - Non-inheritable file descriptors (``O_CLOEXEC`` + ``os.set_inheritable`` +
      ``os.register_at_fork``) prevent child processes from holding the lock open.
    - On ``SIGKILL``, crash, or power loss, the kernel closes the descriptor and
      releases the lock automatically with zero PID-reuse false positives.
    """

    def __init__(
        self,
        data_dir: str | Path,
        *,
        filename: str = DEFAULT_LOCK_FILENAME,
        pid: int | None = None,
    ) -> None:
        self.path = Path(data_dir) / filename
        self._pid = os.getpid() if pid is None else pid
        self._fd: int | None = None
        self._token: str | None = None
        self._is_acquired = False

    @property
    def is_acquired(self) -> bool:
        return self._is_acquired and self._fd is not None

    def _read_metadata(self) -> tuple[int | None, str | None]:
        """Read informational PID and token metadata from the persistent lock file."""
        if not self.path.is_file():
            return None, None
        try:
            content = self.path.read_text(encoding="utf-8").strip()
            if not content:
                return None, None
            if content.startswith("{"):
                data = json.loads(content)
                if not isinstance(data, dict):
                    return None, None
                raw_pid = data.get("pid")
                pid = int(raw_pid) if raw_pid is not None else None
                token = data.get("token")
                return pid, str(token) if token is not None else None
            return int(content), None
        except Exception:
            return None, None

    def _read_metadata_contended(self, *, retries: int = 5, delay_seconds: float = 0.005) -> tuple[int | None, str | None]:
        """Read active lock-holder metadata under contention, retrying briefly if initial write is in flight."""
        for attempt in range(max(1, retries)):
            pid, token = self._read_metadata()
            if pid is not None and token is not None:
                return pid, token
            if pid is not None and attempt > 0:
                return pid, token
            if attempt + 1 < retries:
                time.sleep(delay_seconds)
        return self._read_metadata()

    def acquire(self, *, max_stale_retries: int = 2) -> None:  # noqa: ARG002
        """Acquire the non-blocking exclusive kernel advisory lock.

        Args:
            max_stale_retries: Retained no-op keyword parameter for backwards
                compatibility with pre-``flock`` callers; kernel advisory locks
                reclaim crashed descriptors automatically without stale-file loops.

        Raises ``RuntimeError`` if this instance or any other open file description
        already holds the lock.
        """
        if self._is_acquired and self._fd is not None:
            raise RuntimeError(
                f"Another Telegram controller is already running with PID {self._pid} (lock={self.path})."
            )

        self.path.parent.mkdir(parents=True, exist_ok=True)

        open_flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(self.path), open_flags, 0o600)
        try:
            os.set_inheritable(fd, False)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (BlockingIOError, PermissionError, OSError) as exc:
                err_no = getattr(exc, "errno", None)
                if isinstance(exc, BlockingIOError) or err_no in (
                    errno.EACCES,
                    errno.EAGAIN,
                    errno.EWOULDBLOCK,
                ):
                    holder_pid, _ = self._read_metadata_contended()
                    pid_detail = f" with PID {holder_pid}" if holder_pid is not None else ""
                    raise RuntimeError(
                        f"Another Telegram controller is already running{pid_detail} (lock={self.path})."
                    ) from exc
                raise

            # Kernel lock is now exclusively owned by this open file description.
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass

            token = uuid4().hex
            payload = (
                json.dumps(
                    {
                        "pid": self._pid,
                        "token": token,
                        "created_at": time.time(),
                    },
                    separators=(",", ":"),
                )
                + "\n"
            ).encode("utf-8")

            # Overwrite from offset 0 BEFORE truncating to exact payload size so
            # concurrent readers never observe an empty 0-byte window on re-acquisition.
            os.lseek(fd, 0, os.SEEK_SET)
            written = 0
            while written < len(payload):
                written += os.write(fd, payload[written:])
            os.ftruncate(fd, len(payload))
            os.fsync(fd)

            self._fd = fd
            self._token = token
            self._is_acquired = True
            _ACTIVE_LOCKS.add(self)
            logger.debug(
                "Acquired Telegram controller advisory flock at %s (PID=%d, token=%s)",
                self.path,
                self._pid,
                token,
            )
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            raise

    def release(self) -> None:
        """Unlock and close the held descriptor while keeping the lock file persistent."""
        if not self._is_acquired or self._fd is None:
            self._is_acquired = False
            self._token = None
            return

        fd = self._fd
        token = self._token
        self._fd = None
        self._is_acquired = False
        self._token = None
        _ACTIVE_LOCKS.discard(self)

        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
            logger.debug(
                "Released Telegram controller advisory flock at %s (PID=%d, token=%s)",
                self.path,
                self._pid,
                token,
            )
        except Exception:
            logger.exception("Failed to release Telegram controller advisory flock at %s", self.path)

    def __del__(self) -> None:
        fd = getattr(self, "_fd", None)
        if fd is not None:
            self._fd = None
            self._is_acquired = False
            try:
                os.close(fd)
            except OSError:
                pass

    def __enter__(self) -> "ControllerLock":
        self.acquire()
        return self

    def __exit__(self, *_: object) -> None:
        self.release()
