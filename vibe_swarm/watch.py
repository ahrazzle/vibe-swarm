"""Block on WAL changes, using data_version polling as a portable fallback."""

import ctypes
import os
import select
import time


def watch(board, name, since, mentions_only, timeout):
    deadline = time.monotonic() + timeout
    libc = ctypes.CDLL(None)
    fd = -1
    if hasattr(libc, "inotify_init1"):
        fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if fd >= 0 and libc.inotify_add_watch(fd, os.fsencode(str(board.path) + "-wal"), 2) < 0:
            os.close(fd)
            fd = -1
    version = None
    try:
        while True:
            changed = board.db.execute("PRAGMA data_version").fetchone()[0]
            if changed != version:
                version = changed
                rows = board.matches(name, since, mentions_only)
                if rows:
                    return rows
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return []
            if fd < 0:
                time.sleep(min(0.5, remaining))
            elif select.select([fd], [], [], min(2, remaining))[0]:
                os.read(fd, 65536)
                # A WAL write can precede commit. Recheck after the short write lock.
                time.sleep(0.01)
    finally:
        if fd >= 0:
            os.close(fd)
