"""One foreground scheduler per swarm, with a flock held for its lifetime."""

import fcntl
import math
import os
import signal
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from . import processes, vibe
from .board import event, model_settings


def host():
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) / 1024**2, os.getloadavg()[0]
    raise OSError("MemAvailable missing from /proc/meminfo")


def admitted(mem, load, active, limit, min_mem_gib=8.0, max_load1=12.0):
    return mem >= min_mem_gib and load <= max_load1 and active < limit


def eligible(board, member):
    state = member["state"]
    if state == "pending":
        return member["retry_at"] <= time.time()
    if state in ("waiting", "stopped"):
        return bool(board.matches(member["name"], member["parked_since_seq"], member["mentions_only"]))
    return False


@dataclass
class Turn:
    worker: dict
    directory: Path
    start_seq: int
    process: subprocess.Popen | None = None
    deadline: float = 0
    error: str = ""


def launch(board, name, binary):
    # Recheck the queue under the same write lock as PID registration.
    with board.write():
        m = board.member(name)
        if not eligible(board, m):
            return None
        replay = bool(m["reset_session"])
        if replay:
            m.update(session_id=str(uuid.uuid4()), has_started=0)
        seq = 0 if replay else m["parked_since_seq"]
        messages = board.messages(seq, None)
        number = m["turns_run"] + 1
        directory = board.directory / "turns" / name / f"{number:06d}"
        directory.mkdir(parents=True, exist_ok=True)
        turn = Turn(m, directory, board.head())
        pid = None
        try:
            model_settings(m["model"], m["thinking"], m["backend"])
            if m["backend"] == "codex":
                args = vibe.build_codex_command(
                    m["model"],
                    m["thinking"],
                    m["workspace_path"],
                    read_only=os.getenv("VIBE_SWARM_CODEX_READ_ONLY") == "1",
                )
                env = vibe.codex_env(board)
                prompt = directory / "codex_prompt.txt"
                prompt.write_text(vibe.codex_prompt(board.meta()["id"], m, messages))
                source = prompt.open("rb")
            elif m["backend"] == "grok":
                prompt = directory / "grok_prompt.txt"
                prompt.write_text(vibe.grok_prompt(board.meta()["id"], m, messages))
                args = vibe.build_grok_command(
                    m["model"],
                    m["thinking"],
                    m["workspace_path"],
                    prompt,
                    read_only=os.getenv("VIBE_SWARM_GROK_READ_ONLY") == "1",
                )
                env = vibe.codex_env(board)
                source = subprocess.DEVNULL
            else:
                args = vibe.command(binary, m, directory, messages)
                env = vibe.worker_env(board, m, directory)
                source = subprocess.DEVNULL
            with (directory / "stdout.json").open("wb") as out, (directory / "stderr.log").open("wb") as err:
                turn.process = subprocess.Popen(
                    args,
                    env=env,
                    cwd=m["workspace_path"],
                    stdin=source,
                    stdout=out,
                    stderr=err,
                    start_new_session=True,
                )
            if source is not subprocess.DEVNULL:
                source.close()
            pid = turn.process.pid
            turn.deadline = time.monotonic() + m["time_limit"] + 15
        except (OSError, ValueError) as exc:
            turn.error = str(exc)
        board.update(
            name,
            state="working",
            pid=pid,
            pid_birth=processes.identity(pid),
            session_id=m["session_id"],
            has_started=int(bool(pid or m["has_started"])),
            turns_run=number,
            retry_at=0,
            reset_session=0,
        )
    event(
        board.directory,
        "turn_start",
        name=name,
        turn=number,
        pid=pid,
        session_id=m["session_id"],
        resume=bool(m["has_started"]),
        replay=replay,
        since=seq,
        head_seq=turn.start_seq,
        model=m["model"],
        thinking=m["thinking"],
    )
    return turn


def auto_cursor(board, turn):
    # Never skip a peer's message arriving between the launch snapshot and an own post.
    after = board.messages(turn.start_seq, None)
    if after and all(msg["sender"] == turn.worker["name"] for msg in after):
        return after[-1]["seq"]
    return turn.start_seq


def failure(board, member, turn, rc, max_restarts):
    name = member["name"]
    err = turn.directory / "stderr.log"
    tail = err.read_text(errors="replace")[-600:] if err.exists() else ""
    reason = f"rc={rc} {turn.error or tail.strip()}"
    failures = member["failures"] + 1
    saved = (board.directory / "homes" / name / "logs/session/unified" / member["session_id"]).exists()
    rejected = turn.worker["has_started"] and any(
        p in tail.lower()
        for p in (
            "session not found",
            "no session",
            "cannot resume",
            "failed to resume",
            "unknown session",
            "could not find session",
        )
    )
    exhausted = failures > max_restarts
    board.update(
        name,
        last_error=reason,
        restart_count=member["restart_count"] + 1,
        state="stopped" if exhausted else "pending",
        failures=0 if exhausted else failures,
        retry_at=0 if exhausted else time.time() + min(60, 2 ** min(failures - 1, 6)),
        reset_session=int(bool(member["reset_session"] or rejected or not saved)),
        mentions_only=1 if exhausted else member["mentions_only"],
        parked_since_seq=turn.start_seq if exhausted else member["parked_since_seq"],
    )
    event(board.directory, "worker_error", name=name, rc=rc, failures=failures, error=reason)
    if exhausted:
        return board._post(name, f"@coordinator {name} stopped after {failures} failed attempts (rc={rc}).")


def finish(board, turn, rc, max_restarts, stopping=False):
    name = turn.worker["name"]
    posted = None
    with board.write():
        m = board.member(name)
        board.update(name, pid=None, pid_birth=None)
        if m["state"] == "killed":
            pass
        elif m["state"] == "waiting":
            board.update(name, failures=0, last_error=None)
        elif stopping:
            board.update(name, state="stopped", parked_since_seq=turn.start_seq)
        elif rc == 0:
            board.update(
                name, state="waiting", failures=0, last_error=None, parked_since_seq=auto_cursor(board, turn)
            )
        else:
            posted = failure(board, m, turn, rc, max_restarts)
        final = board.member(name)
    if posted:
        event(board.directory, "msg_posted", **posted)
    info = dict(name=name, turn=final["turns_run"], session_id=turn.worker["session_id"])
    counts = vibe.usage(turn.directory)
    if counts:
        event(board.directory, "tokens", **info, **counts)
    event(
        board.directory,
        "turn_end",
        **info,
        rc=rc,
        state=final["state"],
        explicit_park=(turn.directory / "PARKED.json").exists(),
    )


def recover(board):
    for m in board.roster():
        if m["pid"]:
            processes.terminate(m["pid"], m["pid_birth"])
        if m["state"] == "working" or m["pid"]:
            with board.write():
                current = board.member(m["name"])
                state = "pending" if current["state"] == "working" else current["state"]
                board.update(m["name"], pid=None, pid_birth=None, state=state)


def serve(board, binary, min_mem_gib=8.0, max_load1=12.0, max_restarts=3, ready=None):
    for bound in (min_mem_gib, max_load1, max_restarts):
        if not math.isfinite(bound) or bound < 0:
            raise ValueError("invalid supervisor limits")
    lock = (board.directory / "supervisor.lock").open("a")
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("supervisor already running") from exc
        stopping = False

        def shutdown(*_):
            nonlocal stopping
            stopping = True

        signal.signal(signal.SIGTERM, shutdown)
        signal.signal(signal.SIGINT, shutdown)
        processes.adopt_orphans()
        recover(board)
        limit = board.meta()["max_concurrent"]
        active = {}
        pidfile = board.directory / "supervisor.pid"
        pidfile.write_text(str(os.getpid()) + "\n")
        idle_version = None
        try:
            if ready is not None:
                os.write(ready, b"1")
                os.close(ready)
            while not stopping:
                version = board.db.execute("PRAGMA data_version").fetchone()[0]
                if version == idle_version:
                    time.sleep(0.55)
                    continue
                idle_version = None
                for name, turn in list(active.items()):
                    proc = turn.process
                    rc = proc.poll() if proc else 127
                    if rc is None and time.monotonic() > turn.deadline:
                        processes.terminate(proc.pid, board.member(name)["pid_birth"])
                        rc = proc.wait()
                    if rc is not None:
                        if proc:
                            try:
                                os.killpg(proc.pid, signal.SIGKILL)
                            except ProcessLookupError:
                                pass
                        finish(board, turn, rc, max_restarts)
                        del active[name]
                processes.reap_orphans(t.process.pid for t in active.values() if t.process)
                queued = False
                for m in board.roster():
                    if stopping or len(active) >= limit:
                        break
                    name = m["name"]
                    if m["state"] == "pending":
                        queued = True
                    if name in active or not eligible(board, m):
                        continue
                    if not admitted(*host(), len(active), limit, min_mem_gib, max_load1):
                        queued = True
                        break
                    turn = launch(board, name, binary)
                    if turn:
                        active[name] = turn
                if not active and not queued and not processes.children(os.getpid()):
                    idle_version = version
                time.sleep(0.15 if active else 0.55)
        finally:
            processes.terminate_groups(
                (turn.process.pid, board.member(name)["pid_birth"])
                for name, turn in active.items()
                if turn.process and turn.process.poll() is None
            )
            for name, turn in active.items():
                proc = turn.process
                finish(board, turn, proc.wait() if proc else 127, max_restarts, stopping=True)
            while processes.children(os.getpid()):
                processes.reap_orphans([])
            pidfile.unlink(missing_ok=True)


def stop(directory):
    path = directory / "supervisor.pid"
    with (directory / "supervisor.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return dict(stopped=False)
        except BlockingIOError:
            pass
        pid = int(path.read_text())
        # Only signal the process holding this swarm's lock.
        lock_file = directory / "supervisor.lock"
        fd = os.pidfd_open(pid)
        try:
            for p in Path(f"/proc/{pid}/fd").iterdir():
                try:
                    if p.readlink() == lock_file:
                        break
                except FileNotFoundError:
                    continue
            else:
                raise ValueError("supervisor PID does not own this lock")
            signal.pidfd_send_signal(fd, signal.SIGTERM)
        finally:
            os.close(fd)
        until = time.monotonic() + 30
        while time.monotonic() < until:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return dict(stopped=True, pid=pid)
            except BlockingIOError:
                time.sleep(0.05)
        raise TimeoutError("supervisor shutdown timed out")
