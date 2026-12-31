"""Opt-in billable test using the installed CLI and the user's existing Vibe login."""

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLI = shutil.which("vibe-swarm")
FLASH, NANO = "mistral-5-0-flash", "mistral-5-0-nano"


def check(ok, label):
    if not ok:
        raise RuntimeError(label)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def owned_processes(directory, tracked=()):
    """Match recorded groups and exact worker paths, not observers reading logs."""
    marker = os.fsencode(directory)
    db = b"VIBE_SWARM_DB=" + marker + b"/board.sqlite"
    home = b"VIBE_HOME=" + marker + b"/homes/"
    found = []
    for entry in Path("/proc").glob("[0-9]*"):
        try:
            if entry.stat().st_uid != os.getuid():
                continue
            pid = int(entry.name)
            if pid in tracked or os.getpgid(pid) in tracked:
                found.append(pid)
                continue
            args = (entry / "cmdline").read_bytes().split(b"\0")
            env = (entry / "environ").read_bytes().split(b"\0")
            if (
                db in env
                or any(v.startswith(home) for v in env)
                or any(
                    flag in (b"--output-dir", b"--prompt-file", b"--system-prompt-file")
                    and value.startswith(marker + b"/turns/")
                    for flag, value in zip(args, args[1:])
                )
            ):
                found.append(pid)
        except OSError:
            pass
    return sorted(found)


def collect(directory, result):
    events = [json.loads(line) for line in (directory / "events.jsonl").read_text().splitlines()]
    turns = []
    seen = set()
    for e in events:
        if e["event"] != "turn_start":
            continue
        folder = directory / "turns" / e["name"] / f"{e['turn']:06d}"
        export = json.loads((folder / "export.json").read_text())
        model = export["config"]["active_model"]
        check(export["exit_code"] == 0 and e["session_id"] == export["session_id"], "session mismatch")
        check(model == (FLASH if e["name"] == "lead" else NANO), "wrong model")
        check(export["config"]["models"][model]["thinking"] == "low", "wrong thinking")
        check((folder / "PARKED.json").exists(), "missing explicit park")
        entries = json.loads((folder / "stdout.json").read_text())
        tools = []
        for entry in entries:
            if entry["type"] == "effect" and entry["id"] not in seen:
                seen.add(entry["id"])
                tools.append(entry["detail"]["toolName"])
        wake = (folder / "wake.txt").read_text().splitlines()[1:]
        seqs = [json.loads(row)["seq"] for row in wake]
        check(seqs == list(range(e["since"] + 1, e["head_seq"] + 1)), "bad wake window")
        turns.append(
            dict(
                **e,
                flag="--resume" if e["resume"] else "--session-id",
                exported_session_id=export["session_id"],
                effective_model=model,
                wake_seqs=seqs,
                tools=tools,
                park=json.loads((folder / "PARKED.json").read_text()),
                usage=export["usage"],
                cost_usd=export["cost_usd"],
                rc=export["exit_code"],
                started_at=export["started_at"],
                ended_at=export["ended_at"],
                export_sha256=digest(folder / "export.json"),
            )
        )
    lead = [t for t in turns if t["name"] == "lead"]
    check(
        len(lead) >= 2 and lead[1]["resume"] and len({t["session_id"] for t in lead}) == 1,
        "lead did not resume",
    )
    check(any("swarm_manage" in t for t in lead[0]["tools"]), "missing delegation")
    check(all(any("swarm_wait" in tool for tool in t["tools"]) for t in turns), "missing wait")
    for name, start, end in [("worker-a", 1, 25), ("worker-b", 26, 50)]:
        number = sum(i * i for i in range(start, end + 1))
        check(
            any(
                m["sender"] == name and "lead" in m["mentions"] and str(number) in m["text"]
                for m in result["messages"]
            ),
            f"missing answer from {name}",
        )
    return turns


def main():
    os.environ["CUDA_VISIBLE_DEVICES"] = ""
    swarm = "smoke-" + uuid.uuid4().hex[:10]
    state = Path(tempfile.mkdtemp(prefix="vibe-smoke-"))
    directory = state / swarm
    scratch = state / "scratch"
    scratch.mkdir()
    config = Path(os.getenv("VIBE_HOME") or "~/.vibe").expanduser() / "config.toml"
    original = digest(config)
    print(directory, flush=True)

    def cmd(action, *args):
        return [CLI, action, "--swarm", swarm, "--state-dir", str(state), *args]

    def run(action, *args):
        return json.loads(subprocess.check_output(cmd(action, *args), cwd=scratch, text=True, timeout=60))

    version = subprocess.check_output(["vibe", "--version"], text=True).strip()
    check(version == "vibe 3.2.7", version)
    run(
        "init",
        "--title",
        "Two independent sums of squares",
        "--workdir",
        str(scratch),
        "--max-concurrent",
        "3",
    )
    run(
        "add",
        "--name",
        "lead",
        "--model",
        FLASH,
        "--thinking",
        "low",
        "--can-manage",
        "--brief",
        "Lead the coordinator's arithmetic task. Delegate only once. On every wake read "
        "the latest board before deciding. Do not mention the coordinator until both results arrive.",
    )
    task = run(
        "post",
        "--as",
        "coordinator",
        "--text",
        "@lead Use mcp_board.swarm_manage action add twice, once per specialist. "
        "Use model mistral-5-0-nano thinking low. Assign worker-a the sum of squares 1 through "
        "25 inclusive, worker-b the sum of squares 26 through 50 inclusive. In each brief require "
        "one post with exact decimal result (no thousands separators) addressed to @lead and "
        "then swarm_wait. After both adds post just 'Delegated.' then swarm_wait immediately. "
        "On subsequent wake, read latest board. If a result is missing, post 'Awaiting other half.' "
        "and park. Once both specialists have posted, verify each via n(n+1)(2n+1)/6. "
        "Post exactly '[done] @coordinator A=<number> B=<number> total=<number> verified' with "
        "the three decimal values, no commas. Then call swarm_wait. Only use board tools.",
    )
    watcher = subprocess.Popen(
        cmd("watch", "--for", "coordinator", "--since", str(task["seq"]), "--timeout", "480", "--json"),
        cwd=scratch,
        text=True,
        stdout=subprocess.PIPE,
    )
    started = time.monotonic()
    try:
        daemon = run("start")
        output, _ = watcher.communicate(timeout=500)
        watched = json.loads(output)
        elapsed = time.monotonic() - started
        print("watch", watched, flush=True)
        check(
            watcher.returncode == 0
            and any(
                m["sender"] == "lead"
                and m["text"].strip() == "[done] @coordinator A=5525 B=37400 total=42925 verified"
                for m in watched["messages"]
            ),
            "watch did not receive exact verified answer",
        )
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            status = run("read", "--status", "--json")["members"]
            if len(status) == 3 and all(m["state"] == "waiting" and not m["pid"] for m in status):
                break
            time.sleep(0.5)
        else:
            raise RuntimeError("not all workers parked")
        result = run("export")
        turns = collect(directory, result)
    finally:
        if watcher.poll() is None:
            watcher.terminate()
            watcher.wait(timeout=10)
        stopped = run("stop")
        killed = run("kill", "--name", "all")
    tracked = {daemon["pid"], *(turn["pid"] for turn in turns)}
    deadline = time.monotonic() + 5
    while (processes := owned_processes(directory, tracked)) and time.monotonic() < deadline:
        time.sleep(0.1)
    check(
        not processes and stopped["stopped"] and len(killed["killed"]) == 3,
        f"teardown failed: pids={processes}, stop={stopped}, kill={killed}",
    )
    stock = [
        "vibe",
        "-p",
        "reply OK",
        "--model",
        NANO,
        "--thinking",
        "low",
        "--enabled-tools",
        "read_file",
        "--max-turns",
        "3",
        "--time-limit",
        "60",
    ]
    reply = subprocess.run(stock, text=True, capture_output=True, cwd=scratch, timeout=90)
    check(reply.returncode == 0 and reply.stdout.strip() == "OK", f"stock probe failed: {reply.stdout}")
    check(digest(config) == original and not (scratch / ".vibe").exists(), "stock config changed")
    receipt = dict(
        version=version,
        swarm=swarm,
        cuda_visible_devices="",
        test_guard=dict(min_mem_gib=8, max_load1=12, max_concurrent=3),
        supervisor=daemon,
        transcript=result["messages"],
        turns=turns,
        summary=[
            {
                k: m[k]
                for k in (
                    "name",
                    "parent_name",
                    "session_id",
                    "turns_run",
                    "state",
                    "model",
                    "thinking",
                    "can_manage",
                    "usage",
                )
            }
            for m in result["members"]
        ],
        watch=dict(since=task["seq"], rc=watcher.returncode, elapsed_s=round(elapsed, 3), **watched),
        stop=stopped,
        kill=killed,
        remaining_swarm_pids=processes,
        orphan_count=len(processes),
        stock=dict(
            command=stock,
            rc=reply.returncode,
            stdout=reply.stdout.strip(),
            config_sha256_before=original,
            config_sha256_after=digest(config),
        ),
    )
    (ROOT / "LIVE_SMOKE_RECEIPT.json").write_text(json.dumps(receipt, indent=2) + "\n")
    print("LIVE PASS")


if __name__ == "__main__":
    main()
