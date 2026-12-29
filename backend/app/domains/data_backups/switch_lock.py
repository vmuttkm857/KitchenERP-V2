"""Coordinate Ubuntu scheduled dumps with the web restore's pointer switch."""

from contextlib import contextmanager
import os
import stat
import time

from .archive import require


@contextmanager
def restore_switch_lock(root, *, shared=False, timeout=0):
    if os.name == "nt":
        # Windows has no scheduled dump that competes with the in-process gate.
        yield
        return

    import fcntl

    directory = root.lstat()
    require(stat.S_ISDIR(directory.st_mode) and directory.st_uid == os.geteuid()
            and not directory.st_mode & 0o077, "Invalid restore lock directory")
    path = root / "restore-switch.lock"
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(descriptor)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                and info.st_nlink == 1 and not info.st_mode & 0o077, "Invalid restore lock file")
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(descriptor, mode | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Restore switch lock is busy") from None
                time.sleep(min(0.1, remaining))
        yield
    finally:
        os.close(descriptor)
