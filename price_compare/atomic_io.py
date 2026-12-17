"""File identity checks and crash-safe helpers for replacing small files."""

from __future__ import annotations

from contextlib import contextmanager
import errno
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Iterable, Iterator

if os.name == "nt":  # pragma: no cover - exercised on Windows
    import msvcrt
else:  # pragma: no cover - import branch is platform-specific
    import fcntl


_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.RLock] = {}


def stat_fingerprint(
    components: Iterable[tuple[str, Path]],
) -> tuple[tuple[object, ...], ...]:
    """Return ordered file identities without reading their contents."""

    rows = []
    for label, path in components:
        stat = path.stat()
        rows.append((
            label,
            str(path),
            stat.st_dev,
            stat.st_ino,
            stat.st_size,
            stat.st_mtime_ns,
            stat.st_ctime_ns,
        ))
    return tuple(rows)


def _thread_lock(path: Path) -> threading.RLock:
    key = str(path.resolve())
    with _LOCKS_GUARD:
        return _THREAD_LOCKS.setdefault(key, threading.RLock())


@contextmanager
def exclusive_file_lock(path: str | Path) -> Iterator[None]:
    """Serialize a target across threads and processes using a sidecar lock."""

    target = Path(path)
    lock_path = target.with_name(f".{target.name}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with _thread_lock(lock_path):
        with lock_path.open("a+b") as handle:
            if os.name == "nt":  # pragma: no cover - exercised on Windows
                handle.seek(0, os.SEEK_END)
                if handle.tell() == 0:
                    handle.write(b"\0")
                    handle.flush()
                handle.seek(0)
                while True:
                    try:
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError as exc:
                        if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                            raise
                        time.sleep(0.05)
            else:  # pragma: no branch - one OS branch per run
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                if os.name == "nt":  # pragma: no cover - exercised on Windows
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:  # pragma: no branch - one OS branch per run
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _fsync_parent_directory(path: Path) -> None:
    """Best-effort durability for a completed rename."""

    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        directory_fd = os.open(path.parent, flags)
    except OSError:
        return
    try:
        try:
            os.fsync(directory_fd)
        except OSError:
            pass
    finally:
        try:
            os.close(directory_fd)
        except OSError:
            pass


def atomic_write_bytes(path: str | Path, data: bytes) -> None:
    """Write exact bytes, atomically replace the destination, and sync metadata."""

    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=destination.parent,
            prefix=f".{destination.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
        temporary = None
        _fsync_parent_directory(destination)
    finally:
        if temporary is not None:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass


def atomic_write_text(
    path: str | Path,
    text: str,
    *,
    encoding: str = "utf-8",
) -> None:
    """Write ``text`` completely, then atomically replace ``path``.

    The temporary file lives beside the destination so :func:`os.replace`
    stays on the same filesystem. It is removed after any failed write or
    replacement, while the previous destination remains untouched.
    """

    atomic_write_bytes(path, text.encode(encoding))


__all__ = ["atomic_write_bytes", "atomic_write_text", "exclusive_file_lock"]
