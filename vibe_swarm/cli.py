"""Coordinator interface. The CLI uses the same transactional API as MCP."""

import argparse
import json
import math
import os
import select
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

from . import supervisor, vibe
from .board import DEFAULT_MODEL, MODELS, Board, db_path, integer, validate_name
from .watch import watch


def parser():
    p = argparse.ArgumentParser(prog="vibe-swarm")
    p.add_argument("--state-dir", help="parent directory for swarm state")
    sub = p.add_subparsers(dest="action", required=True)

    def cmd(name, worker=False):
        c = sub.add_parser(name)
        c.add_argument("--state-dir", default=argparse.SUPPRESS)
        c.add_argument("--swarm", required=True)
        if worker:
            c.add_argument("--name", required=True)
        return c

    def source(c, text, path):
        group = c.add_mutually_exclusive_group(required=True)
        group.add_argument("--" + text)
        group.add_argument("--" + path, type=Path)

    c = cmd("init")
    c.add_argument("--workdir", required=True)
    c.add_argument("--title", required=True)
    c.add_argument("--max-concurrent", type=int, default=4)
    c = cmd("start")
    c.add_argument("--foreground", action="store_true")
    c.add_argument("--min-mem-gib", type=float, default=8.0)
    c.add_argument("--max-load1", type=float, default=12.0)
    c.add_argument("--max-restarts", type=int, default=3)
    cmd("stop")
    c = cmd("add", True)
    source(c, "brief", "brief-file")
    c.add_argument("--model", default=DEFAULT_MODEL)
    c.add_argument("--thinking")
    c.add_argument("--workspace", default="inherit", choices=("inherit", "share", "branch"))
    c.add_argument("--can-manage", action="store_true")
    c.add_argument("--max-turns", type=int, default=40)
    c.add_argument("--time-limit", type=int, default=600)
    c.add_argument("--backend", default="vibe", choices=("vibe", "codex", "grok"))
    group = c.add_mutually_exclusive_group()
    group.add_argument("--n", type=int)
    group.add_argument("--tasks", nargs="+")
    c = cmd("post")
    c.add_argument("--as", dest="sender", default="coordinator")
    c.add_argument("--external", action="store_true")
    source(c, "text", "file")
    c = cmd("read")
    c.add_argument("--since", type=int)
    c.add_argument("--limit", type=int, default=20)
    c.add_argument("--seqs", type=lambda s: [int(v) for v in s.split(",")])
    c.add_argument("--status", action="store_true")
    c.add_argument("--json", action="store_true")
    c = cmd("model", True)
    c.add_argument("--model", required=True)
    c.add_argument("--thinking")
    cmd("kill", True)
    c = cmd("watch")
    c.add_argument("--for", dest="recipient", required=True)
    c.add_argument("--since", type=int, required=True)
    c.add_argument("--timeout", type=float, default=3600)
    group = c.add_mutually_exclusive_group()
    group.add_argument("--all", action="store_true")
    group.add_argument("--mentions-only", dest="all", action="store_false")
    c.set_defaults(all=False)
    c.add_argument("--json", action="store_true")
    c = cmd("export")
    c.add_argument("--out", type=Path)
    sub.add_parser("doctor")
    return p


def doctor(binary):
    version = subprocess.check_output([binary, "--version"], text=True, timeout=15).strip()
    home = vibe.stock_home()
    config = home / "config.toml"
    user = tomllib.loads(config.read_text()) if config.exists() else {}
    isolated = not any(str(vibe.MCP) in str(s) or "vibe-swarm" in str(s) for s in user.get("mcp_servers", []))
    catalog = json.loads((home / "model_catalog_cache.json").read_text())
    levels = {
        m["id"]: m["parameters"]["reasoning"]
        for group in catalog.values()
        for m in group["payload"]["models"]
        if m["id"] in MODELS
    }
    mem, load = supervisor.host()
    with tempfile.TemporaryDirectory() as d:
        path = db_path("doctor", d)
        Board.init(path, "doctor", "doctor", d)
        with Board(path) as board:
            board.add_member("probe", "doctor")
            env = vibe.worker_env(board, board.member("probe"), board.directory)
            server = tomllib.loads((Path(env["VIBE_HOME"]) / "config.toml").read_text())["mcp_servers"][0]
            request = '{"jsonrpc":"2.0","method":"tools/list","id":1}\n'
            reply = subprocess.check_output(
                server["command"], env={**os.environ, **server["env"]}, input=request, text=True, timeout=10
            )
            tools = [t["name"] for t in json.loads(reply)["result"]["tools"]]
    ok = (
        isolated
        and len(tools) == 4
        and MODELS.keys() <= levels.keys()
        and all(levels[m] == ["low", "high", "max"] for m in (DEFAULT_MODEL, "mistral-5-0-nano"))
    )
    return dict(
        ok=ok,
        binary=binary,
        version=version,
        stock_config_isolated=isolated,
        models=levels,
        mcp_tools=tools,
        mem_available_gib=round(mem, 2),
        load1=load,
        host_admits_now=supervisor.admitted(mem, load, 0, 4),
    )


def start(path, a, binary):
    if not shutil.which(binary):
        raise ValueError(f"executable not found: {binary}")
    if not path.is_file():
        raise ValueError("swarm not initialized")
    binary = str(Path(shutil.which(binary)).absolute())
    limits = (a.min_mem_gib, a.max_load1, a.max_restarts)
    if a.foreground:
        with Board(path) as board:
            supervisor.serve(board, binary, *limits)
        return
    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if not pid:
        os.close(read_fd)
        os.setsid()
        with open(os.devnull, "rb") as null, (path.parent / "supervisor.log").open("ab") as log:
            os.dup2(null.fileno(), 0)
            os.dup2(log.fileno(), 1)
            os.dup2(log.fileno(), 2)
        try:
            with Board(path) as daemon:
                supervisor.serve(daemon, binary, *limits, ready=write_fd)
        except BaseException:
            import traceback

            traceback.print_exc()
            os._exit(1)
        os._exit(0)
    os.close(write_fd)
    try:
        if not select.select([read_fd], [], [], 30)[0] or not os.read(read_fd, 1):
            raise ValueError(
                f"supervisor failed to start or already running, see {path.parent}/supervisor.log"
            )
    finally:
        os.close(read_fd)
    return dict(pid=pid)


def show(result, as_json):
    if as_json:
        print(json.dumps(result, ensure_ascii=False))
    elif "members" in result:
        print(f"head_seq={result['head_seq']}  {result['swarm']['title']}")
        for m in result["members"]:
            print(
                f"{m['name']:<24} {m['state']:<8} {m['model']} {m['thinking']} "
                f"turns={m['turns_run']} cursor={m['parked_since_seq']} pid={m['pid']}"
            )
    else:
        for m in result["messages"]:
            print(f"#{m['seq']} {m['sender']}> {m['text']}")


def execute(a):
    binary = os.getenv("VIBE_SWARM_VIBE") or shutil.which("vibe") or "vibe"
    if a.action == "doctor":
        result = doctor(binary)
        print(json.dumps(result, indent=2))
        return 0 if result["ok"] else 1
    path = db_path(a.swarm, a.state_dir)
    if a.action == "init":
        print(json.dumps(Board.init(path, a.swarm, a.title, a.workdir, a.max_concurrent)))
        return 0
    if a.action == "start":
        result = start(path, a, binary)
        if result is not None:
            print(json.dumps(result))
        return 0
    with Board(path) as b:
        match a.action:
            case "stop":
                result = supervisor.stop(b.directory)
            case "add":
                brief = a.brief_file.read_text() if a.brief_file else a.brief
                result = b.add_member(
                    a.name,
                    brief,
                    a.model,
                    a.thinking,
                    a.workspace,
                    a.n,
                    a.tasks,
                    a.can_manage,
                    a.max_turns,
                    a.time_limit,
                    backend=a.backend,
                )
            case "post":
                result = b.post(
                    a.sender, a.file.read_text() if a.file else a.text, allow_external=a.external
                )
            case "read":
                show(b.read(a.since, a.limit, a.seqs, a.status), a.json)
                return 0
            case "model":
                result = b.model(a.name, a.model, a.thinking)
            case "kill":
                result = b.kill(a.name)
            case "watch":
                if a.recipient != "coordinator":
                    validate_name(a.recipient)
                if not math.isfinite(a.timeout) or a.timeout < 0:
                    raise ValueError("invalid timeout")
                rows = watch(b, a.recipient, integer(a.since), not a.all, a.timeout)
                show(dict(messages=rows, head_seq=b.head()), a.json)
                return 0 if rows else 124
            case "export":
                content = json.dumps(vibe.export(b), indent=2, ensure_ascii=False) + "\n"
                if a.out:
                    a.out.write_text(content)
                else:
                    sys.stdout.write(content)
                return 0
        if result is not None:
            print(json.dumps(result, ensure_ascii=False))
    return 0


def main():
    os.umask(0o077)
    try:
        return execute(parser().parse_args())
    except (OSError, ValueError, KeyError, sqlite3.Error, subprocess.SubprocessError) as exc:
        print(f"vibe-swarm: {exc}", file=sys.stderr)
        return 1
