"""Run named checks against compiled, single-change copies of the production source."""

import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Module, detecting check, original fragment, replacement. Each fragment must be unique.
MUTATIONS = [
    ("board", "atomic", "journal_mode=WAL", "journal_mode=DELETE"),
    ("board", "atomic", "busy_timeout=15000", "busy_timeout=20"),
    ("board", "atomic", "foreign_keys=ON", "foreign_keys=OFF"),
    ("board", "atomic", "self.db.rollback()", "self.db.commit()"),
    ("board", "atomic", "posts.append(self._post", "self.db.commit(); posts.append(self._post"),
    ("board", "atomic", 'f"@{worker} {role}"', 'f"{worker} {role}"'),
    ("board", "atomic", 'brief + "\\n" + nonempty(t)', 'brief + " " + nonempty(t)'),
    ("board", "atomic", 'where, args = "seq > ?', 'where, args = "seq >= ?'),
    ("board", "atomic", '"DESC" if reverse else "ASC"', '"DESC" if reverse else "DESC"'),
    ("board", "atomic", "reverse = since is None and", "reverse = False and"),
    ("board", "names", 'or name in ("all", "coordinator")', 'or name == "coordinator"'),
    ("board", "names", 'or name in ("all", "coordinator")', 'or name == "all"'),
    ("board", "names", 'or name.startswith("coordinator-")', "or False"),
    ("board", "names", "NAME.fullmatch(name)", "NAME.match(name)"),
    ("board", "names", r"(?<![\w.+%@-])", ""),
    ("board", "names", r"(?![\w-])", ""),
    ("board", "names", "re.I | re.ASCII", "re.ASCII"),
    ("board", "names", "x.lower() for x", "x for x"),
    ("board", "names", 'NAME = re.compile(r"[a-z0-9]', 'NAME = re.compile(r"[-a-z0-9]'),
    ("board", "models", 'else ("low", "high", "max")', 'else ("low", "high", "max", "medium")'),
    ("board", "models", "if model in {ALIASES.get", "if False and model in {ALIASES.get"),
    ("board", "models", "thinking=thinking, reset_session=1", "thinking=thinking, reset_session=0"),
    ("board", "delivery", 'm["sender"] != name', "True"),
    ("board", "delivery", "not mentions_only", "True"),
    ("board", "delivery", "not mentions_only", "False"),
    ("board", "delivery", 'or "all" in m["mentions"]', "or False"),
    ("board", "delivery", 'or name in m["mentions"]', "or False"),
    ("board", "delivery", "integer(since) > self.head()", "False"),
    ("board", "delivery", "type(mentions_only) is not bool", "False"),
    (
        "board",
        "delivery",
        "parked_since_seq=since, mentions_only=mentions_only",
        "parked_since_seq=0, mentions_only=mentions_only",
    ),
    ("board", "permissions", 'if not owner["can_manage"] or', "if False or"),
    ("board", "permissions", 'or owner["state"] == "killed"', "or False"),
    ("board", "permissions", 'if member and member["parent_name"] != actor:', "if False:"),
    ("board", "permissions", 'if actor != "coordinator" and can_manage:', "if False:"),
    ("board", "permissions", 'or m["parent_name"] == actor', "or True"),
    ("workspaces", "paths", 'if str(path) != member["workspace_path"]:', "if False:"),
    (
        "workspaces",
        "paths",
        'if member["workspace_mode"] == "inherit":',
        'if member["workspace_mode"] != "inherit":',
    ),
    ("workspaces", "paths", "elif path.exists():", "elif False:"),
    ("workspaces", "worktree", 'git(root, "worktree", "remove", "--force", path)', "return"),
    ("workspaces", "worktree", 'git(root, "branch", "-D", branch)', "pass"),
    ("mcp_server", "rpc_scope", "if not manage:", "if False:"),
    (
        "mcp_server",
        "rpc_scope",
        'os.getenv("VIBE_SWARM_CAN_MANAGE") == "1"',
        'bool(os.getenv("VIBE_SWARM_CAN_MANAGE"))',
    ),
    (
        "mcp_server",
        "protocol",
        'if "id" not in request:',
        'if request.get("id") is None or request.get("id") == 0:',
    ),
    ("mcp_server", "protocol", "return None\n    rid, method", "return {}\n    rid, method"),
    (
        "mcp_server",
        "protocol",
        "print(json.dumps(reply), flush=True)",
        'print(json.dumps(reply), end="", flush=True)',
    ),
    (
        "mcp_server",
        "protocol",
        "print(json.dumps(reply), flush=True)",
        'print("Content-Length: 1", json.dumps(reply), flush=True)',
    ),
    ("mcp_server", "protocol", "version if version in VERSIONS else", "version if False else"),
    ("mcp_server", "protocol", "result = dict(tools=TOOLS)", "result = dict(tools=TOOLS[:-1])"),
    ("mcp_server", "protocol", 'turn_dir=os.environ["VIBE_SWARM_TURN_DIR"]', "turn_dir=None"),
    ("mcp_server", "protocol", "return board.read(**args)", "return board.read()"),
    ("supervisor", "admission", "mem >= min_mem_gib", "True"),
    ("supervisor", "admission", "load <= max_load1", "True"),
    ("supervisor", "admission", "active < limit", "active <= limit"),
    ("supervisor", "admission", "mem >= min_mem_gib", "mem > min_mem_gib"),
    ("supervisor", "admission", "load <= max_load1", "load < max_load1"),
    ("supervisor", "admission", "1024**2", "1024"),
    ("supervisor", "delivery", '("waiting", "stopped")', '("waiting",)'),
    ("supervisor", "exits", "if after and all(", "if after and any("),
    ("supervisor", "exits", "exhausted = failures > max_restarts", "exhausted = failures >= max_restarts"),
    ("supervisor", "exits", "2 ** min(failures - 1, 6)", "1"),
    ("supervisor", "exits", 'f"@coordinator {name} stopped', 'f"{name} stopped'),
    ("vibe", "wiring", '["--resume", m["session_id"]]', '["--session-id", m["session_id"]]'),
    ("vibe", "wiring", 'VIBE_SWARM_CAN_MANAGE=str(m["can_manage"])', 'VIBE_SWARM_CAN_MANAGE="0"'),
    (
        "board",
        "external_peer_post",
        'elif sender != "coordinator" and self.member(sender)["state"] == "killed":',
        "elif False:",
    ),
    ("board", "external_peer_post", "validate_name(sender)", "sender"),
    ("board", "external_peer_post", 'if row["state"] == "killed":', "if False:"),
    (
        "board",
        "external_peer_post",
        "dict(result, external=True) if external else result",
        "result",
    ),
    ("board", "external_peer_post", "self._post(sender, text)", 'self._post("coordinator", text)'),
    ("board", "external_peer_post", "tags = mentions(nonempty(text))", "tags = []"),
    ("board", "codex_backend_migration_and_cmd", 'if columns and "backend" not in columns:', "if False:"),
    (
        "board",
        "codex_backend_migration_and_cmd",
        "ALTER TABLE members ADD COLUMN backend TEXT NOT NULL DEFAULT 'vibe'",
        "ALTER TABLE members ADD COLUMN backend TEXT NOT NULL DEFAULT 'codex'",
    ),
    ("board", "codex_backend_migration_and_cmd", "model not in CODEX_MODELS", "False"),
    ("board", "codex_backend_migration_and_cmd", "if thinking not in CODEX_LEVELS:", "if False:"),
    (
        "board",
        "codex_backend_migration_and_cmd",
        'if backend == "codex":',
        'if backend in ("codex", "vibe"):',
    ),
    (
        "board",
        "codex_backend_migration_and_cmd",
        "model, thinking = model_settings(model, thinking, backend)",
        "model, thinking = model_settings(model, thinking)",
    ),
    (
        "board",
        "codex_backend_migration_and_cmd",
        'thinking = "medium" if thinking is None else thinking',
        'thinking = "low" if thinking is None else thinking',
    ),
    ("board", "codex_backend_migration_and_cmd", "if model in banned:", "if False:"),
    ("vibe", "codex_backend_migration_and_cmd", "if read_only:", "if not read_only:"),
    (
        "vibe",
        "codex_backend_migration_and_cmd",
        'return args + ["-C", str(workspace), "-"]',
        'return args + ["-C", str(workspace)]',
    ),
    (
        "vibe",
        "codex_backend_migration_and_cmd",
        "f'model_reasoning_effort=\"{thinking}\"'",
        "f'model_reasoning_effort={thinking}'",
    ),
    ("board", "grok_backend_and_cmd", "model not in GROK_MODELS", "False"),
    ("board", "grok_backend_and_cmd", "if thinking not in GROK_LEVELS:", "if False:"),
    (
        "board",
        "grok_backend_and_cmd",
        'if backend == "grok":',
        'if backend in ("grok", "vibe"):',
    ),
    (
        "board",
        "grok_backend_and_cmd",
        'thinking = "high" if thinking is None else thinking',
        'thinking = "low" if thinking is None else thinking',
    ),
    (
        "board",
        "grok_backend_and_cmd",
        'if model in {s.strip() for s in os.getenv("VIBE_SWARM_BANNED_MODELS", "").split(",")}:',
        "if False:",
    ),
    (
        "vibe",
        "grok_backend_and_cmd",
        '"plan" if read_only else "bypassPermissions"',
        '"bypassPermissions" if read_only else "plan"',
    ),
    (
        "vibe",
        "grok_backend_and_cmd",
        'return standalone_prompt(swarm, m, messages, "grok")',
        'return standalone_prompt(swarm, m, messages, "codex")',
    ),
    (
        "vibe",
        "grok_backend_and_cmd",
        '"--prompt-file",\n        str(prompt_path),',
        '"--prompt-file",\n        str(workspace),',
    ),
]


def run(index_item):
    index, (module, check, original, mutant) = index_item
    with tempfile.TemporaryDirectory() as d:
        dest = Path(d)
        shutil.copytree(
            ROOT / "vibe_swarm", dest / "vibe_swarm", ignore=shutil.ignore_patterns("__pycache__")
        )
        file = dest / "vibe_swarm" / (module + ".py")
        source = file.read_text()
        if source.count(original) != 1 or original == mutant:
            raise RuntimeError(f"mutation {index} is stale: {original!r}")
        updated = source.replace(original, mutant)
        compile(updated, str(file), "exec")
        file.write_text(updated)
        tests = dest / "tests"
        tests.mkdir()
        script = tests / "verify_vibe_swarm.py"
        shutil.copy(ROOT / "tests" / script.name, script)
        flags = ["-I", "-B"]
        if sys.flags.optimize:
            flags.append("-O")
        if "error" in sys.warnoptions:
            flags += ["-W", "error"]
        result = subprocess.run(
            [sys.executable, *flags, script, check], cwd=dest, capture_output=True, text=True, timeout=45
        )
        if result.returncode and "Failure:" not in result.stderr:
            raise RuntimeError(f"mutation {index} failed outside a check:\n{result.stderr}")
        return index if not result.returncode else None


def main():
    if len(set(MUTATIONS)) != len(MUTATIONS) or len(MUTATIONS) < 40:
        raise RuntimeError("insufficient distinct mutations")
    with ThreadPoolExecutor(max_workers=4) as pool:
        survivors = [n for n in pool.map(run, enumerate(MUTATIONS, 1)) if n]
    total = len(MUTATIONS)
    if survivors:
        raise RuntimeError(f"survivors: {survivors}")
    print(f"PASS {total}/{total} mutations killed (100%), 0 survivors")


if __name__ == "__main__":
    main()
