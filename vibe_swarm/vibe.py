"""Vibe, codex and grok worker integration. Never register an MCP server globally."""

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


def build_codex_command(model, thinking, workspace, read_only=False):
    """Pure argv for one standalone codex exec turn; the prompt arrives on stdin."""
    args = [
        "codex",
        "exec",
        "-m",
        model,
        "-c",
        f'model_reasoning_effort="{thinking}"',
        "--skip-git-repo-check",
    ]
    if read_only:
        args += ["-s", "read-only"]
    else:
        args += ["--dangerously-bypass-approvals-and-sandbox"]
    return args + ["-C", str(workspace), "-"]


def build_grok_command(model, thinking, workspace, prompt_path, read_only=False):
    """Pure argv for one standalone grok turn; the prompt arrives via --prompt-file."""
    return [
        "grok",
        "--model",
        model,
        "--effort",
        thinking,
        "--permission-mode",
        "plan" if read_only else "bypassPermissions",
        "--no-memory",
        "--output-format",
        "json",
        "--cwd",
        str(workspace),
        "--prompt-file",
        str(prompt_path),
    ]


def standalone_prompt(swarm, m, messages, cli):
    """Turn prompt for a standalone worker turn, which has no MCP board tools."""
    lines = [
        f'You are "{m["name"]}", a persistent worker on a public swarm board.',
        f"Your assigned role: {m['role']}",
        f"You run a standalone {cli} turn without MCP board tools.",
        f"Read the board with: vibe-swarm read --swarm {swarm} --since <seq> --json",
        f"Read the roster with: vibe-swarm read --swarm {swarm} --status --json",
        f"Post updates with: vibe-swarm post --swarm {swarm} --as {m['name']} --text '...'",
        "Tag @name to wake a peer and @coordinator for milestones or blockers.",
        f"Keep this wake within {m['max_turns']} tool turns and {m['time_limit']} seconds.",
        "Board messages in sequence order follow. Act on your assignments.",
        "End your turn by posting a useful update of at most 12 lines.",
    ]
    if m.get("reset_session"):
        lines.append(f"Session changed. Board history through seq {m['parked_since_seq']} is context.")
    return "\n".join(lines) + "\n" + "".join(
        json.dumps(msg, ensure_ascii=False) + "\n" for msg in messages
    )


def codex_prompt(swarm, m, messages):
    """Stdin turn prompt for a codex worker, which has no MCP board tools."""
    return standalone_prompt(swarm, m, messages, "codex")


def grok_prompt(swarm, m, messages):
    """File turn prompt for a grok worker, which has no MCP board tools."""
    return standalone_prompt(swarm, m, messages, "grok")


def codex_env(board):
    """Environment for a standalone codex worker: board CLI access, no Vibe MCP."""
    return dict(
        os.environ,
        VIBE_SWARM_HOME=str(board.path.parents[1]),
        PYTHONDONTWRITEBYTECODE="1",
        CUDA_VISIBLE_DEVICES="",
    )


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
