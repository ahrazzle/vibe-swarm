#!/usr/bin/env -S python3 -I -B
"""Small deterministic Vibe stand-in for supervisor and cleanup tests."""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from vibe_swarm.board import Board
from vibe_swarm.mcp_server import call


def arg(flag):
    return sys.argv[sys.argv.index(flag) + 1]


def main():
    folder = Path(arg("--output-dir"))
    name = os.environ["VIBE_SWARM_AGENT"]
    session = arg("--resume" if "--resume" in sys.argv else "--session-id")
    with Board(os.environ["VIBE_SWARM_DB"]) as board:

        def tool(key, **args):
            return call(board, name, os.environ["VIBE_SWARM_CAN_MANAGE"] == "1", "swarm_" + key, args)

        if name in ("busy", "stubborn"):
            if name == "stubborn":
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
            child = subprocess.Popen(
                [sys.executable, "-I", "-B", "-c", "import time; time.sleep(120)"], start_new_session=True
            )
            tmp = folder / "child.tmp"
            tmp.write_text(str(child.pid))
            tmp.replace(folder / "child")
            time.sleep(120)
        if name == "bad":
            return 3
        if name == "lead" and "--resume" not in sys.argv:
            tool("manage", action="add", name="helper", brief="reply 42", model="nano")
            post = tool("post_message", text="delegated")
        elif name == "helper":
            post = tool("post_message", text="@lead 42")
        elif name == "lead":
            post = tool("post_message", text="[done] @coordinator 42")
        else:
            return 0
        tool("wait", since=post["seq"])
        (folder / "export.json").write_text(
            json.dumps(dict(session_id=session, usage=dict(input_tokens=6, output_tokens=2, total_tokens=8)))
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
