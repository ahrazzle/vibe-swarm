"""Fail-closed stdlib checks. Each case uses private disposable state."""

import json
import os
import runpy
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from vibe_swarm import processes, vibe, workspaces
from vibe_swarm import supervisor as sup
from vibe_swarm.board import (
    DEFAULT_MODEL,
    NANO,
    Board,
    db_path,
    mentions,
    model_settings,
    validate_name,
)
from vibe_swarm.watch import watch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
CHECKS = {}
CLI = ROOT / "bin/vibe-swarm"


class Failure(Exception):
    pass


def check(condition, message):
    if not condition:
        raise Failure(message)


def case(fn):
    if fn.__name__ in CHECKS:
        raise Failure("duplicate check")
    CHECKS[fn.__name__] = fn
    return fn


def rejects(fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except (ValueError, PermissionError, sqlite3.IntegrityError, FileExistsError):
        return
    raise Failure(f"accepted invalid input for {fn.__name__}")


def accepts(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except Exception as exc:
        raise Failure(f"unexpected rejection in {fn.__name__}: {exc}") from exc


@contextmanager
def fixture():
    with tempfile.TemporaryDirectory() as folder:
        base = Path(folder)
        repo = base / "root"
        repo.mkdir()
        (repo / "tracked").write_text("original")
        path = db_path("qa", base / "state")
        with patch.dict(
            os.environ,
            VIBE_SWARM_HOME=str(path.parents[1]),
            VIBE_HOME=str(base / "home"),
            VIBE_SWARM_BANNED_MODELS="",
            VIBE_SWARM_VIBE=str(HERE / "fake_vibe.py"),
        ):
            Board.init(path, "qa", "tests", repo, 1)
            with Board(path) as board:
                yield board, repo


@case
def names():
    check(
        mentions("Hi @Ab_1 @ALL, @coordinator! @ab_1") == ["ab_1", "all", "coordinator"],
        "normalization/dedup",
    )
    check(mentions("a@b.com foo@bar.com @@lead @-bad @_bad @" + "a" * 25) == [], "false mention")
    check(mentions("@1 @a-b @" + "z" * 24) == ["1", "a-b", "z" * 24], "valid mention")
    for bad in (
        "all",
        "coordinator",
        "coordinator-dev",
        "",
        "A",
        "a.b",
        "z" * 25,
        "_a",
        "-a",
        "a\n",
        "two words",
        "../root",
    ):
        rejects(validate_name, bad)
    for good in ("z" * 24, "a-1_b", "1"):
        check(validate_name(good) == good, "valid name")
    for bad in ("../x", "/tmp", "x/../y", ""):
        rejects(db_path, bad)


@case
def models():
    check(model_settings("flash") == (DEFAULT_MODEL, "low"), "default")
    for level in ("low", "high", "max"):
        check(model_settings("mistral-5-nano", level) == (NANO, level), "alias or level")
    for bad in ("medium", "xhigh", "", "auto"):
        rejects(model_settings, DEFAULT_MODEL, bad)
    for bad in ("mistral-medium-latest", "unknown", "--trust"):
        rejects(model_settings, bad)
    with patch.dict(os.environ, VIBE_SWARM_BANNED_MODELS="nano"):
        rejects(model_settings, NANO)
    with fixture() as (b, _):
        b.add_member("a", "go")
        b.model("all", "nano", "max")
        m = b.member("a")
        check((m["model"], m["thinking"], m["reset_session"]) == (NANO, "max", 1), "model switch")


@case
def codex_backend_migration_and_cmd():
    # Fresh boards default to the vibe backend and validate per backend.
    with fixture() as (b, _):
        accepts(b.add_member, "vb", "vibe task")
        check(b.member("vb").get("backend") == "vibe", "default backend")
        rejects(b.add_member, "cx2", "task", model="gpt-6.3-astra", thinking="max", backend="codex")
        rejects(b.add_member, "cx3", "task", model=DEFAULT_MODEL, backend="codex")
        rejects(b.add_member, "cx4", "task", model="gpt-6.3-astra", backend="vibe")
        rejects(b.add_member, "cx5", "task", backend="bogus")
        accepts(b.add_member, "cx6", "task", model="gpt-6.1-terra", thinking="ultra", backend="codex")
        check(b.member("cx6").get("backend") == "codex", "codex add")
    # A pre-backend board migrates in place when reopened.
    with fixture() as (b, _):
        accepts(b.add_member, "old-1", "legacy task")
        b.db.execute("ALTER TABLE members DROP COLUMN backend")
        with Board(b.path) as legacy:
            m = legacy.member("old-1")
            check(m.get("backend") == "vibe", "legacy row migrates to vibe")
            cols = {r["name"] for r in legacy.db.execute("PRAGMA table_info(members)")}
            check("backend" in cols, "migration adds the column")
            accepts(
                legacy.add_member,
                "cx",
                "codex task",
                model="gpt-6.3-astra",
                thinking="xhigh",
                backend="codex",
            )
            m = legacy.member("cx")
            check(
                (m.get("backend"), m["model"], m["thinking"])
                == ("codex", "gpt-6.3-astra", "xhigh"),
                "codex member row",
            )
    # Model validation per backend.
    with patch.dict(os.environ, VIBE_SWARM_BANNED_MODELS=""):
        check(
            accepts(model_settings, "gpt-6.2-sol", "high", "codex") == ("gpt-6.2-sol", "high"),
            "codex model",
        )
        check(
            accepts(model_settings, "gpt-6.2-sol", None, "codex") == ("gpt-6.2-sol", "medium"),
            "codex default thinking",
        )
        for level in ("low", "medium", "high", "xhigh", "ultra"):
            check(
                accepts(model_settings, "gpt-6.1-terra", level, "codex") == ("gpt-6.1-terra", level),
                "codex level",
            )
        for bad in ("gpt-5", "mistral-5-0-flash", "unknown", ""):
            rejects(model_settings, bad, "high", "codex")
        for bad in ("max", "auto", "", "ultralow"):
            rejects(model_settings, "gpt-6.3-astra", bad, "codex")
        with patch.dict(os.environ, VIBE_SWARM_BANNED_MODELS="gpt-6.2-sol"):
            rejects(model_settings, "gpt-6.2-sol", "high", "codex")
    # Cross-backend rejection both ways; unknown backends fail closed.
    rejects(model_settings, "gpt-6.2-sol", "high", "vibe")
    rejects(model_settings, "gpt-6.2-sol", "high")
    rejects(model_settings, DEFAULT_MODEL, "low", "codex")
    rejects(model_settings, DEFAULT_MODEL, "low", "bogus")
    rejects(model_settings, "gpt-6.2-sol", "high", "bogus")
    # The vibe path is unchanged.
    check(accepts(model_settings, "flash") == (DEFAULT_MODEL, "low"), "vibe default")
    for bad in ("medium", "xhigh", "ultra"):
        rejects(model_settings, DEFAULT_MODEL, bad)
    # Pure argv construction for codex turns.
    check(
        vibe.build_codex_command("gpt-6.2-sol", "high", "/tmp/ws")
        == [
            "codex",
            "exec",
            "-m",
            "gpt-6.2-sol",
            "-c",
            'model_reasoning_effort="high"',
            "--skip-git-repo-check",
            "--dangerously-bypass-approvals-and-sandbox",
            "-C",
            "/tmp/ws",
            "-",
        ],
        "codex argv",
    )
    check(
        vibe.build_codex_command("gpt-6.2-sol", "high", "/tmp/ws", read_only=True)
        == [
            "codex",
            "exec",
            "-m",
            "gpt-6.2-sol",
            "-c",
            'model_reasoning_effort="high"',
            "--skip-git-repo-check",
            "-s",
            "read-only",
            "-C",
            "/tmp/ws",
            "-",
        ],
        "codex read-only argv",
    )


@case
def grok_backend_and_cmd():
    # The grok backend validates its own models and effort levels, fail-closed.
    with fixture() as (b, _):
        rejects(b.add_member, "gr2", "task", model="grok-4.7", thinking="max", backend="grok")
        rejects(b.add_member, "gr3", "task", model=DEFAULT_MODEL, backend="grok")
        rejects(b.add_member, "gr4", "task", model="grok-4.7", backend="vibe")
        rejects(b.add_member, "gr5", "task", model="gpt-6.2-sol", backend="grok")
        accepts(b.add_member, "gr6", "task", model="grok-4.7", thinking="xhigh", backend="grok")
        check(b.member("gr6").get("backend") == "grok", "grok add")
    with patch.dict(os.environ, VIBE_SWARM_BANNED_MODELS=""):
        check(
            accepts(model_settings, "grok-4.7", "medium", "grok") == ("grok-4.7", "medium"),
            "grok model",
        )
        check(
            accepts(model_settings, "grok-4.7", None, "grok") == ("grok-4.7", "high"),
            "grok default thinking",
        )
        for level in ("low", "medium", "high", "xhigh"):
            check(
                accepts(model_settings, "grok-4.6", level, "grok") == ("grok-4.6", level),
                "grok level",
            )
        for bad in ("grok-3", "gpt-6.2-sol", "mistral-5-0-flash", "unknown", ""):
            rejects(model_settings, bad, "high", "grok")
        for bad in ("max", "ultra", "auto", "", "ultralow"):
            rejects(model_settings, "grok-4.7", bad, "grok")
        with patch.dict(os.environ, VIBE_SWARM_BANNED_MODELS="grok-4.6"):
            rejects(model_settings, "grok-4.6", "high", "grok")
    # Cross-backend rejection both ways; unknown backends fail closed.
    rejects(model_settings, "grok-4.7", "high", "vibe")
    rejects(model_settings, "grok-4.7", "high", "codex")
    rejects(model_settings, "grok-4.7", "high", "bogus")
    rejects(model_settings, "gpt-6.2-sol", "high", "grok")
    # Pure argv construction for grok turns.
    check(
        vibe.build_grok_command("grok-4.7", "high", "/tmp/ws", "/tmp/p.md")
        == [
            "grok",
            "--model",
            "grok-4.7",
            "--effort",
            "high",
            "--permission-mode",
            "bypassPermissions",
            "--no-memory",
            "--output-format",
            "json",
            "--cwd",
            "/tmp/ws",
            "--prompt-file",
            "/tmp/p.md",
        ],
        "grok argv",
    )
    check(
        vibe.build_grok_command("grok-4.7", "low", "/tmp/ws", "/tmp/p.md", read_only=True)
        == [
            "grok",
            "--model",
            "grok-4.7",
            "--effort",
            "low",
            "--permission-mode",
            "plan",
            "--no-memory",
            "--output-format",
            "json",
            "--cwd",
            "/tmp/ws",
            "--prompt-file",
            "/tmp/p.md",
        ],
        "grok read-only argv",
    )
    # Standalone prompts name the right CLI; the codex prompt is unchanged.
    with fixture() as (b, _):
        accepts(b.add_member, "gr7", "physics task", model="grok-4.7", backend="grok")
        m = b.member("gr7")
        check("standalone grok turn" in vibe.grok_prompt("qa", m, []), "grok prompt names cli")
        check("standalone codex turn" in vibe.codex_prompt("qa", m, []), "codex prompt unchanged")


@case
def atomic():
    with fixture() as (b, root):
        for key, value in (("journal_mode", "wal"), ("foreign_keys", 1), ("busy_timeout", 15000)):
            check(b.db.execute("PRAGMA " + key).fetchone()[0] == value, key)
        rejects(Board.init, b.path, "qa", "new", root)
        b.add_member("dev-2", "occupied")
        rejects(b.add_member, "dev", "job", n=3, workspace="branch")
        check(len(b.roster()) == b.head() == 1, "partial commit on duplicate")
        check(not (b.directory / "workspaces/dev-1").exists(), "partial workspace")
        b.db.execute("""CREATE TRIGGER block BEFORE INSERT ON messages
                        BEGIN SELECT RAISE(ABORT, 'blocked'); END""")
        rejects(b.add_member, "fail", "atomic")
        check(len(b.roster()) == 1 and b.head() == 1, "assignment transaction")
        b.db.execute("DROP TRIGGER block")
        b.add_member("copy", "pair", n=2)
        b.add_member("part", "split", tasks=["one", "two"])
        check([m["name"] for m in b.roster()] == ["dev-2", "copy-1", "copy-2", "part-1", "part-2"], "fanout")
        check(
            [m["text"] for m in b.messages(0)]
            == [
                "@dev-2 occupied",
                "@copy-1 pair",
                "@copy-2 pair",
                "@part-1 split\none",
                "@part-2 split\ntwo",
            ],
            "assignment briefs",
        )
        check([m["seq"] for m in b.messages(1, 2)] == [2, 3], "unread order")
        check([m["seq"] for m in b.messages(None, 2)] == [4, 5], "tail")
        check([m["seq"] for m in b.messages(seqs=[5, 2])] == [2, 5], "seq lookup")
        rejects(b.add_member, "t", "x", n=2, tasks=["one"])
        rejects(b.add_member, "t", "x", n=0)


@case
def concurrency():
    with fixture() as (b, _):
        jobs = [
            subprocess.Popen(
                [sys.executable, *flags(), str(Path(__file__).resolve()), "--write", str(b.path), str(i)]
            )
            for i in range(6)
        ]
        codes = [job.wait(timeout=30) for job in jobs]
        check(codes == [0] * 6, "writer failed")
        rows = b.messages(0, None)
        check([r["seq"] for r in rows] == list(range(1, 241)), "non-monotonic seq")
        check(len({r["text"] for r in rows}) == 240, "lost data")
        events = (b.directory / "events.jsonl").read_text().splitlines()
        check(sorted(json.loads(e)["seq"] for e in events) == list(range(1, 241)), "audit race")


@case
def delivery():
    with fixture() as (b, _):
        b.add_member("a", "task")
        b.park("a", 1, True, b.directory)
        m = b.member("a")
        check(m["state"] == "waiting" and m["parked_since_seq"] == 1 and m["mentions_only"], "park")
        check(not sup.eligible(b, m), "since boundary")
        b.post("a", "@a @all")
        check(not b.matches("a", 1, False), "self")
        b.post("coordinator", "news @b")
        check(not sup.eligible(b, m), "unrelated")
        b.park("a", 1, False)
        check(sup.eligible(b, b.member("a")), "any")
        b.post("coordinator", "@ALL hi")
        b.post("coordinator", "@a hi")
        check([r["seq"] for r in b.matches("a", 1)] == [4, 5], "target")
        check(sup.eligible(b, dict(m, state="stopped")), "stopped")
        check(not sup.eligible(b, dict(m, state="killed")), "killed")
        rejects(b.park, "a", 6)
        rejects(b.park, "a", -1)
        rejects(b.park, "a", 0, "false")
        check(watch(b, "a", 5, True, 0) == [], "timeout")
        b.kill("a")
        rejects(b.post, "a", "@all")
        rejects(b.park, "a", 5)
        b.add_member("peer", "helper")
        b.post("peer", "[milestone] data ready")
        check(len(b.matches("coordinator", 6)) == 1, "untagged milestone")
        check(not b.matches("a", 6), "milestone woke a worker")


@case
def external_peer_post():
    with fixture() as (b, _):
        b.add_member("worker", "task")
        # The strict default is unchanged: unknown and reserved senders stay rejected.
        rejects(b.post, "stranger", "hi")
        rejects(b.post, "all", "hi")
        # The external path still validates names.
        for bad in ("all", "coordinator-dev", "", "Bad Name", "a" * 25, "../root"):
            rejects(b.post, bad, "hi", allow_external=True)
        # A valid external peer posts under its own identity and wakes mentions.
        b.park("worker", b.head(), True)
        result = b.post("frontier-peer", "@worker hello from outside", allow_external=True)
        check(result["sender"] == "frontier-peer", "external sender")
        check(result["mentions"] == ["worker"], "external mentions")
        check(sup.eligible(b, b.member("worker")), "mention wake")
        events = [json.loads(s) for s in (b.directory / "events.jsonl").read_text().splitlines()]
        posted = [e for e in events if e["event"] == "msg_posted"]
        check(posted[-1].get("external") is True, "external event flag")
        check(all("external" not in e for e in posted[:-1]), "strict posts unmarked")
        # A live member may use the external path; the post is not marked external.
        b.post("worker", "member note", allow_external=True)
        events = [json.loads(s) for s in (b.directory / "events.jsonl").read_text().splitlines()]
        posted = [e for e in events if e["event"] == "msg_posted"]
        check("external" not in posted[-1], "member post unmarked")
        # Killed workers cannot spoof through either path.
        b.kill("worker")
        rejects(b.post, "worker", "spoof", allow_external=True)
        rejects(b.post, "worker", "spoof")
        # The coordinator posts in both modes.
        b.post("coordinator", "owner note", allow_external=True)
        b.post("coordinator", "owner strict")


@case
def permissions():
    with fixture() as (b, _):
        b.add_member("lead", "manage", can_manage=True)
        b.add_member("peer", "peer")
        b.add_member("kid", "help", actor="lead")
        rejects(b.add_member, "evil", "x", actor="peer")
        rejects(b.add_member, "evil", "x", actor="lead", can_manage=True)
        rejects(b.kill, "peer", actor="lead")
        rejects(b.model, "peer", "nano", actor="lead")
        rejects(b.kill, "lead", actor="lead")
        b.model("all", "nano", actor="lead")
        check(b.member("kid")["model"] == NANO and b.member("peer")["model"] == DEFAULT_MODEL, "scope")
        check(b.kill("all", actor="lead")["killed"] == ["kid"], "bulk scope")
        b.kill("lead")
        rejects(b.add_member, "evil", "x", actor="lead")


@case
def worktree():
    with fixture() as (b, root):

        def git(*args):
            return workspaces.git(root, *args)

        git("init", "-b", "main")
        git("add", "tracked")
        git(
            "-c",
            "user.name=QA",
            "-c",
            "user.email=qa@example.org",
            "-c",
            "commit.gpgSign=false",
            "commit",
            "-m",
            "seed",
        )
        b.add_member("shared", "task", workspace="share")
        b.add_member("cloned", "task", workspace="branch")
        b.add_member("local", "task", workspace="inherit")
        shared, cloned, local = [Path(m["workspace_path"]) for m in b.roster()]
        check(local == root and (cloned / ".git").is_dir(), "inherit or clone")
        check((shared / ".git").is_file() and str(shared) in git("worktree", "list"), "worktree")
        check(workspaces.git(shared, "branch", "--show-current") == "vibe-swarm/qa/shared", "branch name")
        for folder in (shared, cloned):
            (folder / "tracked").write_text("new")
        b.kill("all")
        check(root.is_dir() and (root / "tracked").read_text() == "original", "root damage")
        check(not shared.exists() and not cloned.exists(), "workspace leak")
        check(
            str(shared) not in git("worktree", "list") and not git("branch", "--list", "vibe-swarm/*"),
            "worktree metadata leak",
        )
        check(all(m["state"] == "killed" for m in b.roster()), "not permanent")


@case
def paths():
    with fixture() as (b, root):
        b.add_member("lead", "task", workspace="share", can_manage=True)
        b.add_member("helper", "task", workspace="inherit", actor="lead")
        lead, helper = b.roster()
        check(lead["workspace_path"] == helper["workspace_path"] != str(root), "parent workspace")
        copy = Path(lead["workspace_path"])
        with patch.object(workspaces, "target", wraps=workspaces.target) as target:
            try:
                b.kill("helper")
            except ValueError as exc:
                raise Failure("inherit must skip removal") from exc
            check(not target.called, "inherit requested removal")
        check((copy / "tracked").read_text() == "original", "inherit removed parent")
        rejects(workspaces.remove, b.directory, b.meta(), dict(lead, workspace_path=str(root)))
        check(root.exists(), "removed wrong root")
        link = copy.parent / "link"
        link.symlink_to(root)
        rejects(workspaces.target, b.directory, "link", root)
        b.kill("lead")
        check(not copy.exists() and root.exists(), "copy deletion")
        copy.mkdir()
        b.kill("lead")
        check(copy.exists(), "second kill removed a new directory")
        path = db_path("nested", root / "state")
        Board.init(path, "nested", "test", root)
        with Board(path) as nested:
            nested.add_member("copy", "task", workspace="branch")
            workspace = Path(nested.member("copy")["workspace_path"])
            check(
                (workspace / "tracked").is_file() and not (workspace / "state/nested").exists(),
                "copied swarm state recursively",
            )
            nested.kill("all")


def rpc(b, name, manage, actions):
    env = dict(
        os.environ,
        VIBE_SWARM_AGENT=name,
        VIBE_SWARM_CAN_MANAGE=manage,
        VIBE_SWARM_DB=str(b.path),
        VIBE_SWARM_TURN_DIR=str(b.directory),
    )
    frames = [
        {"jsonrpc": "2.0", "method": "initialize", "id": 0, "params": {"protocolVersion": "2025-06-18"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "method": "tools/list", "id": 1},
    ]
    frames.extend(
        dict(jsonrpc="2.0", id=i, method="tools/call", params=dict(name="swarm_" + tool, arguments=args))
        for i, (tool, args) in enumerate(actions, 2)
    )
    payload = "".join(json.dumps(f) + "\n" for f in frames)
    result = subprocess.run(
        [sys.executable, *flags(), str(vibe.MCP)],
        input=payload,
        text=True,
        capture_output=True,
        env=env,
        timeout=10,
    )
    check(result.returncode == 0 and not result.stderr, "MCP exit or stderr")
    lines = result.stdout.splitlines()
    check(result.stdout.endswith("\n") and len(lines) == len(frames) - 1, "framing / notification")
    check(all(line.startswith("{") for line in lines), "non JSON frame")
    replies = [json.loads(s) for s in lines]
    check(all(r["jsonrpc"] == "2.0" and r["id"] == i for i, r in enumerate(replies)), "RPC envelope")
    check(replies[0]["result"]["protocolVersion"] == "2025-06-18", "negotiation")
    tools = replies[1]["result"]["tools"]
    check(
        {t["name"] for t in tools}
        == {"swarm_post_message", "swarm_wait", "swarm_manage", "swarm_read_board"},
        "tool names",
    )
    check(all(t["inputSchema"]["type"] == "object" for t in tools), "tool schema")
    return [(r["result"]["isError"], json.loads(r["result"]["content"][0]["text"])) for r in replies[2:]]


@case
def protocol():
    with fixture() as (b, _):
        b.add_member("a", "task")
        reply = rpc(
            b,
            "a",
            "0",
            [
                ("post_message", {"text": "@ALL hello\nnext"}),
                ("read_board", {"since": 1}),
                ("manage", {"action": "status"}),
                ("wait", {"since": 2, "mentions_only": False}),
            ],
        )
        check(not any(r[0] for r in reply), "unexpected RPC error")
        check(reply[0][1] == dict(seq=2, head_seq=2, sender="a", mentions=["all"]), "post")
        check([m["seq"] for m in reply[1][1]["messages"]] == [2], "read")
        check(reply[2][1]["members"][0]["name"] == "a", "status")
        check("No further tools" in reply[3][1]["directive"], "directive")
        file = b.directory / "PARKED.json"
        check(
            file.is_file()
            and json.loads(file.read_text())
            == dict(state="waiting", parked_since_seq=2, mentions_only=False),
            "sentinel",
        )
        check(b.member("a")["state"] == "waiting" and not b.member("a")["mentions_only"], "wait")


@case
def rpc_scope():
    with fixture() as (b, _):
        b.add_member("lead", "assign", can_manage=True)
        b.add_member("peer", "work")
        actions = [
            ("manage", dict(action="add", name="x", brief="go")),
            ("manage", dict(action="kill", name="peer")),
            ("manage", dict(action="model", name="peer", model=NANO)),
        ]
        for agent, flag in (("lead", "0"), ("lead", "yes"), ("peer", "1")):
            replies = rpc(b, agent, flag, actions)
            check(all(r[0] for r in replies) and len(b.roster()) == 2, "unauthorized management")
        replies = rpc(
            b,
            "lead",
            "1",
            actions
            + [
                ("manage", dict(action="model", name="x", model=NANO)),
                ("manage", dict(action="kill", name="x")),
                ("manage", dict(action="add", name="q", brief="a", can_manage=True)),
            ],
        )
        check([r[0] for r in replies] == [False, True, True, False, False, True], "manager permission")
        check(b.member("x")["state"] == "killed" and b.member("peer")["state"] == "pending", "wrong target")


@case
def admission():
    check(sup.admitted(8, 12, 3, 4), "boundary")
    check(not sup.admitted(7.999, 0, 0, 4), "memory")
    check(not sup.admitted(40, 12.001, 0, 4), "load")
    check(not sup.admitted(30, 3, 4, 4), "capacity")
    check(sup.admitted(0.5, 25, 0, 1, 0.5, 25), "overrides")
    with (
        patch("pathlib.Path.read_text", return_value="MemFree: 1 kB\nMemAvailable: 8388608 kB\n"),
        patch("os.getloadavg", return_value=(2, 3, 4)),
    ):
        check(sup.host() == (8, 2), "wrong units")


@case
def exits():
    with fixture() as (b, _):
        b.add_member("a", "task")

        def fake_turn():
            b.update("a", state="working", has_started=1)
            return sup.Turn(b.member("a"), b.directory, b.head())

        turn = fake_turn()
        b.post("a", "own")
        sup.finish(b, turn, 0, 3)
        check(b.member("a")["parked_since_seq"] == 2, "posted auto-park")
        turn = fake_turn()
        b.post("coordinator", "@a midturn")
        b.post("a", "own")
        sup.finish(b, turn, 0, 3)
        m = b.member("a")
        check(m["parked_since_seq"] == 2 and sup.eligible(b, m), "lost midturn message")
        turn = fake_turn()
        b.park("a", 3, False)
        sup.finish(b, turn, 0, 3)
        check(b.member("a")["parked_since_seq"] == 3 and not b.member("a")["mentions_only"], "overrode park")
        b.park("a", b.head())
        for count in range(1, 5):
            turn = fake_turn()
            before = time.time()
            sup.finish(b, turn, 3, 3)
            m = b.member("a")
            check(m["restart_count"] == count and "rc=3" in m["last_error"], "error count")
            if count <= 3:
                check(
                    m["state"] == "pending"
                    and m["retry_at"] >= before + 2 ** (count - 1)
                    and not sup.eligible(b, m),
                    "backoff",
                )
        check(m["state"] == "stopped" and not sup.eligible(b, m), "retry exhaustion")
        check(len(b.matches("coordinator", 4)) == 1, "missing coordinator alert")
        b.post("coordinator", "@a again")
        check(sup.eligible(b, m), "restart on mention")


@case
def replay():
    with fixture() as (b, _):
        b.add_member("quiet", "initial task")
        original = b.member("quiet")["session_id"]
        saved = b.directory / "homes/quiet/logs/session/unified" / original
        saved.mkdir(parents=True)
        b.update("quiet", has_started=1, state="working", turns_run=1)
        b.post("coordinator", "@quiet follow up")
        turn = sup.Turn(b.member("quiet"), b.directory, b.head())
        (b.directory / "stderr.log").write_text("Error: Session not found: " + original)
        sup.finish(b, turn, 1, 3)
        check(b.member("quiet")["reset_session"] == 1, "resume rejection")
        b.update("quiet", retry_at=0)
        for expected in (DEFAULT_MODEL, NANO):
            turn = sup.launch(b, "quiet", os.environ["VIBE_SWARM_VIBE"])
            rc = turn.process.wait(timeout=10)
            sup.finish(b, turn, rc, 3)
            m = b.member("quiet")
            args = turn.process.args
            check(
                rc == 0
                and "--session-id" in args
                and "--resume" not in args
                and m["session_id"] != original
                and m["model"] == expected,
                "fresh replay session",
            )
            lines = (turn.directory / "wake.txt").read_text().splitlines()[1:]
            check(
                [json.loads(line)["seq"] for line in lines] == list(range(1, b.head() + 1)),
                "incomplete board replay",
            )
            check(not sup.eligible(b, m) and m["state"] == "waiting", "auto-park loop")
            if expected == DEFAULT_MODEL:
                original = m["session_id"]
                b.model("quiet", NANO)
                check(not sup.eligible(b, b.member("quiet")), "switch relaunched without mention")
                b.post("coordinator", "@quiet refresh")


@case
def wiring():
    with fixture() as (b, root):
        import tomllib

        b.add_member("lead", "task", can_manage=True)
        m = b.member("lead")
        turn = b.directory
        cfg = vibe.worker_env(b, m, turn)
        home = Path(cfg["VIBE_HOME"])
        check(home.is_relative_to(b.directory) and not (root / ".vibe").exists(), "stock interference")
        server = tomllib.loads((home / "config.toml").read_text())["mcp_servers"][0]
        check(
            server["transport"] == "stdio"
            and server["env"]["VIBE_SWARM_CAN_MANAGE"] == "1"
            and server["env"]["VIBE_SWARM_DB"] == str(b.path)
            and cfg["CUDA_VISIBLE_DEVICES"] == "",
            "config",
        )
        args = vibe.command("vibe", m, turn, b.messages(0))
        check(
            args[1:7] == ["--session-id", m["session_id"], "--model", DEFAULT_MODEL, "--thinking", "low"],
            "session start",
        )
        check("--auto-approve" in args and "--trust" in args and "--time-limit" in args, "headless")
        resumed = vibe.command("vibe", dict(m, has_started=1), turn, b.messages(1))
        check(resumed[1:3] == ["--resume", m["session_id"]] and "--model" not in resumed, "resume flags")
        check(len((turn / "wake.txt").read_text().splitlines()) == 1, "old messages replayed")


def cli(*args, code=0):
    result = subprocess.run(
        [CLI, args[0], "--swarm", "qa", *args[1:]], text=True, capture_output=True, timeout=35
    )
    check(result.returncode == code, f"{args[0]} rc={result.returncode} {result.stderr}")
    return json.loads(result.stdout) if result.stdout else None


def until(condition, label):
    deadline = time.monotonic() + 15
    while not condition():
        if time.monotonic() > deadline:
            raise Failure("timeout " + label)
        time.sleep(0.05)


@case
def integration():
    with fixture() as (b, _):
        cli("add", "--name", "lead", "--brief", "delegate", "--can-manage")
        cli("post", "--text", "@lead solve")
        cli("start", "--min-mem-gib", "999999", "--max-load1", "99999")
        try:
            time.sleep(0.65)
            check(b.member("lead")["turns_run"] == 0, "host admission bypass")
            cli("start", code=1)
        finally:
            cli("stop")
        cli("start", "--min-mem-gib", "0", "--max-load1", "99999")
        try:
            response = cli("watch", "--for", "coordinator", "--since", "2", "--timeout", "15", "--json")
            check(response["messages"][0]["text"] == "[done] @coordinator 42", "watch delivery")
            until(lambda: b.member("lead")["pid"] is None, "turn finish")
            m = b.member("lead")
            check(
                m["turns_run"] == 2 and m["state"] == "waiting" and b.member("helper")["turns_run"] == 1,
                "turns or loop",
            )
            dirs = b.directory / "turns/lead"
            first, second = (dirs / "000001", dirs / "000002")
            for folder in (first, second):
                check(
                    json.loads((folder / "export.json").read_text())["session_id"] == m["session_id"],
                    "session continuity",
                )
            messages = (second / "wake.txt").read_text().splitlines()[1:]
            check([json.loads(line)["seq"] for line in messages] == [5], "wake replayed read messages")
            check(cli("export")["members"][0]["usage"]["total_tokens"] == 16, "usage aggregation")
            cli("watch", "--for", "lead", "--since", "6", "--timeout", "0.02", "--json", code=124)
            cli("add", "--name", "busy", "--brief", "active")
            child = b.directory / "turns/busy/000001/child"
            until(child.exists, "busy child")
            pids = [b.member("busy")["pid"], int(child.read_text())]
        finally:
            cli("stop")
        check(all(not Path(f"/proc/{pid}").exists() for pid in pids), "worker or orphan after stop")
        check(b.member("busy")["state"] == "stopped", "interrupted worker")
        check(not (b.directory / "supervisor.pid").exists(), "stale pid")
        events = [json.loads(s) for s in (b.directory / "events.jsonl").read_text().splitlines()]
        check({e["event"] for e in events} >= {"msg_posted", "turn_start", "turn_end", "tokens"}, "events")
        cli("kill", "--name", "all")


@case
def lifecycle():
    with fixture() as (b, _):
        b.add_member("stubborn", "ignore TERM", workspace="branch")
        b.add_member("bad", "fail with rc=3")
        proc = subprocess.Popen(
            [
                CLI,
                "start",
                "--swarm",
                "qa",
                "--foreground",
                "--min-mem-gib",
                "0",
                "--max-load1",
                "99999",
                "--max-restarts",
                "0",
            ]
        )
        try:
            child = b.directory / "turns/stubborn/000001/child"
            until(child.exists, "TERM-resistant child")
            member = b.member("stubborn")
            check(b.member("bad")["turns_run"] == 0, "concurrency limit")
            pids = [member["pid"], int(child.read_text())]
            processes.terminate(pids[0], "invalid birth")
            check(processes.identity(pids[0]) == member["pid_birth"], "stale PID check")
            cli("kill", "--name", "stubborn")
            until(lambda: all(not Path(f"/proc/{pid}").exists() for pid in pids), "kill orphans")
            check(not Path(member["workspace_path"]).exists(), "active workspace cleanup")
            until(lambda: b.member("bad")["state"] == "stopped", "rc=3 stop")
            check(
                b.member("bad")["restart_count"] == 1 and b.matches("coordinator", 2), "missing failure alert"
            )
            b.post("coordinator", "@stubborn stay dead")
        finally:
            proc.send_signal(signal.SIGINT)
            check(proc.wait(timeout=15) == 0, "foreground SIGINT")
        check(b.member("stubborn")["state"] == "killed", "worker resurrected")
        check(not (b.directory / "supervisor.pid").exists(), "foreground stale pid")


@case
def ownership():
    scan = runpy.run_path(str(HERE / "live_smoke.py"))["owned_processes"]
    with fixture() as (b, _):
        children = []

        def spawn(*args, **env):
            child = subprocess.Popen(
                [sys.executable, "-I", "-B", "-c", "import time; time.sleep(60)", *args],
                env={**os.environ, **env},
                start_new_session=True,
            )
            children.append(child)
            return child.pid

        try:
            observer = spawn(f"tail {b.directory}/events.jsonl")
            worker = spawn("--output-dir", str(b.directory / "turns/a/000001"))
            bridge = spawn(VIBE_SWARM_DB=str(b.path))
            server = spawn(VIBE_HOME=str(b.directory / "homes/a"))
            detached = spawn()
            check(set(scan(b.directory)) == {worker, bridge, server}, "worker markers or observer")
            check(
                set(scan(b.directory, {detached})) == {worker, bridge, server, detached},
                f"PID attribution included observer {observer} or missed a worker",
            )
        finally:
            for child in children:
                child.terminate()
                child.wait(timeout=5)
        check(not scan(b.directory), "stale marker")


def flags():
    return (
        ["-I", "-B"]
        + (["-O"] if sys.flags.optimize else [])
        + (["-W", "error"] if "error" in sys.warnoptions else [])
    )


def main():
    if sys.argv[1:2] == ["--write"]:
        with Board(sys.argv[2]) as board:
            for i in range(40):
                board.post("coordinator", f"{sys.argv[3]}-{i}")
        return
    selected = sys.argv[1:] or list(CHECKS)
    check(len(CHECKS) >= 19, "incomplete check registry")
    for name in selected:
        CHECKS[name]()
        print("PASS", name)
    print(f"PASS {len(selected)} named checks")


if __name__ == "__main__":
    main()
