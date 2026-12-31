# Optional upstream integration

## Installed path

The standalone wrapper works with the unmodified 3.2.7 wheel. The console
script enters `vibe/cli/launcher.py:main`, which invokes `exec_rust_cli`.
Each swarm worker receives its own persistent `VIBE_HOME` with a single
`[[mcp_servers]]` entry, a stdio command array and explicit `[mcp_servers.env]`.
The global and project TOML files stay untouched.

The home selection lives in `vibe/utils/vibe_home.py`, the user config layer
in `vibe/core/config/layers/user.py`, and the stdio schema in
`vibe/core/config/models.py`.

`vibe/core/tools/mcp/tools.py:enter_stdio_session` uses the installed SDK's
`mcp/client/stdio.py`. That transport reads and writes one JSON-RPC object per
newline.

The alias `board` appeared as `mcp_board.swarm_manage` and the other three
`mcp_board.swarm_*` tools in the live session effects. No Rust build or
global `vibe mcp add` step is needed.

## Fork proposal

Copy `vibe_swarm_plugin.py` into `vibe/cli/` and patch the Python console
entrypoint as follows.

```diff
 def main() -> None:
+    if sys.argv[1:2] == ["swarm"]:
+        from vibe.cli.vibe_swarm_plugin import dispatch_swarm
+
+        dispatch_swarm(sys.argv[1:])
     exec_rust_cli(sys.argv[1:])
```

Install the two swarm executables on PATH, then exercise `vibe swarm doctor`
and `vibe swarm read --swarm demo --status`.

The adapter forwards argument boundaries, signals and exit codes through exec.
Ordinary `vibe -p ...`, including worker launches, still takes the existing
Rust path. Only a leading literal `swarm` is reserved. Use `vibe -p swarm` to
send that word as a prompt.

For a native Rust CLI PR, register a `Swarm` variant alongside `mcp` in the
checkout's argument parser, accept trailing arguments including hyphenated
flags, and delegate to the same executable using an argument vector.

Include help and completion entries and test pass-through of `--help`,
`--state-dir`, spaces in paths, timeout code 124 and SIGINT. Direct `vibe-rs`
invocations bypass the Python adapter. This repository does not modify the
installed launcher or propose a global MCP registration.
