"""Vibe 3.2.7 worker integration. Never register an MCP server globally."""

import json
import os
import shutil
import sys
from pathlib import Path

MCP = Path(__file__).with_name("mcp_server.py").resolve()
USAGE_KEYS = ("input_tokens", "output_tokens", "cached_input_tokens", "total_tokens")


def stock_home():
    return Path(os.getenv("VIBE_HOME") or "~/.vibe").expanduser().resolve()


def worker_env(board, m, turn):
    home = board.directory / "homes" / m["name"]
    home.mkdir(parents=True, mode=0o700, exist_ok=True)
    for name in ("auth_mechanism.json", "model_catalog_cache.json"):
        source = stock_home() / name
        if source.is_file() and not (home / name).exists():
            shutil.copyfile(source, home / name)
    env = dict(
        VIBE_SWARM_DB=str(board.path),
        VIBE_SWARM_AGENT=m["name"],
        VIBE_SWARM_CAN_MANAGE=str(m["can_manage"]),
        VIBE_SWARM_TURN_DIR=str(turn),
        CUDA_VISIBLE_DEVICES="",
    )
    if "VIBE_SWARM_BANNED_MODELS" in os.environ:
        env["VIBE_SWARM_BANNED_MODELS"] = os.environ["VIBE_SWARM_BANNED_MODELS"]
    command = [sys.executable, "-I", "-B", str(MCP)]
    config = (
        '[[mcp_servers]]\nname = "board"\ntransport = "stdio"\ncommand = '
        + json.dumps(command, ensure_ascii=False)
        + "\n[mcp_servers.env]\n"
    )
    config += "".join(f"{k} = {json.dumps(v, ensure_ascii=False)}\n" for k, v in env.items())
    tmp = home / "config.tmp"
    tmp.write_text(config)
    tmp.replace(home / "config.toml")
    return dict(os.environ, **env, VIBE_HOME=str(home))


def system_prompt(m):
    permission = (
        "You may add and manage your own helpers. Use model mistral-5-0-nano for small tasks."
        if m["can_manage"]
        else "You may only request status from swarm_manage."
    )
    return f"""You are "{m["name"]}", a persistent worker on a public swarm board.
Your assigned role: {m["role"]}
Use the board MCP tools below (Vibe may require search_tool_functions to discover swarm tools).
mcp_board.swarm_read_board(since, limit=20) reads after seq, or status=true for roster.
mcp_board.swarm_manage(action, name, model, thinking, brief, workspace, n, tasks) supports status/add/model/kill.
{permission}
mcp_board.swarm_post_message(text) posts publicly. Tag @name to wake a peer. Tag @coordinator for milestones/blockers.
Keep posts <= 12 lines. Put long artifacts in files and cite paths and SHA-256.
End EVERY turn by posting a useful update, then mcp_board.swarm_wait(since=last_seq, mentions_only=true).
Use the last processed sequence, including your own post if caught up. Check gaps for new messages.
After swarm_wait immediately end the turn with PARKED. Never poll or wait in a shell.
"""


def command(binary, m, turn, messages):
    system, prompt = turn / "system.txt", turn / "wake.txt"
    system.write_text(system_prompt(m))
    intro = "Board messages in sequence order. Act on your assignments."
    if m.get("reset_session"):
        intro = (
            f"Session changed. Board history through seq {m['parked_since_seq']} is context. "
            "Handle newer assignments and check for completed work before taking action."
        )
    prompt.write_text(intro + "\n" + "".join(json.dumps(msg, ensure_ascii=False) + "\n" for msg in messages))
    args = [binary]
    if m["has_started"]:
        args.extend(["--resume", m["session_id"]])
    else:
        args.extend(["--session-id", m["session_id"], "--model", m["model"], "--thinking", m["thinking"]])
    return args + [
        "--workdir",
        m["workspace_path"],
        "--system-prompt-file",
        str(system),
        "--prompt-file",
        str(prompt),
        "--auto-approve",
        "--trust",
        "--output",
        "json",
        "--output-dir",
        str(turn),
        "--max-turns",
        str(m["max_turns"]),
        "--time-limit",
        str(m["time_limit"]),
    ]


def usage(turn):
    try:
        data = json.loads((turn / "export.json").read_text())
        counts = {key: int(data["usage"].get(key, 0)) for key in USAGE_KEYS}
        return dict(**counts, cost_usd=float(data.get("cost_usd") or 0))
    except (OSError, ValueError, AttributeError, TypeError, KeyError):
        return None


def export(board):
    result = board.read(status=True)
    result["messages"] = board.messages(0, None)
    for m in result["members"]:
        turns = board.directory / "turns" / m["name"]
        summaries = [s for path in sorted(turns.glob("*/export.json")) if (s := usage(path.parent))]
        m["exports"] = len(summaries)
        m["usage"] = {k: sum(s[k] for s in summaries) for k in (*USAGE_KEYS, "cost_usd")}
    return result
