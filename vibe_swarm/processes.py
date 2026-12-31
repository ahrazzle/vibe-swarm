"""Linux process identity checks and group cleanup."""

import os
import signal
import time
from pathlib import Path


def identity(pid):
    if not pid or pid <= 1:
        return None
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return fields[19] if fields[0] != "Z" else None
    except (OSError, IndexError):
        return None


def terminate(pid, birth, grace=2):
    terminate_groups([(pid, birth)], grace)


def terminate_groups(groups, grace=2):
    """Give all leaders the same grace period, even at high concurrency."""
    live = {}
    for pid, birth in groups:
        if not birth or identity(pid) != birth or pid == os.getpgrp():
            continue
        try:
            if os.getpgid(pid) == pid:
                os.killpg(pid, signal.SIGTERM)
                live[pid] = birth
        except ProcessLookupError:
            continue
    until = time.monotonic() + grace
    while time.monotonic() < until and any(identity(p) == t for p, t in live.items()):
        time.sleep(0.05)
    for pid, birth in live.items():
        if identity(pid) in (None, birth):
            try:
                os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def children(pid):
    result = set()
    for task in Path(f"/proc/{pid}/task").glob("*/children"):
        try:
            result.update(map(int, task.read_text().split()))
        except OSError:
            pass
    return result


def adopt_orphans():
    # Vibe's app server and MCP client may create separate sessions.
    import ctypes

    if ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0):  # PR_SET_CHILD_SUBREAPER
        raise OSError(ctypes.get_errno(), "cannot enable subreaper")


def reap_orphans(active):
    for pid in children(os.getpid()) - set(active):
        try:
            if os.waitpid(pid, os.WNOHANG)[0]:
                continue
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        except (ProcessLookupError, ChildProcessError):
            pass
