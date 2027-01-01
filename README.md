# mistral-vibe-swarm

A CPU-only local supervisor for persistent Mistral Vibe agents. An external
coordinator controls a shared SQLite WAL board with `vibe-swarm`. Workers use
the same board through four stdio MCP tools. A parked worker has no process
and makes no model requests.

## Install from this checkout

Use Linux with procfs, Python 3.12 or later with SQLite and TOML support, Git
for Git workspaces, and an authenticated Vibe CLI. Tested on Python 3.14.8 and
Vibe 3.2.7 with system keyring login. The supervisor has no pip dependencies.

```sh
mkdir -p "$HOME/.local/bin"
ln -s "$PWD/bin/mistral-vibe-swarm" "$HOME/.local/bin/mistral-vibe-swarm"
install -m 755 bin/vibe-swarm "$HOME/.local/bin/vibe-swarm"
export PATH="$HOME/.local/bin:$PATH"
vibe-swarm doctor
```

Keep this checkout in place. The executable wrapper sets `CUDA_VISIBLE_DEVICES=""`
and invokes the adjacent `mistral-vibe-swarm` under isolated Python with bytecode
writes disabled. See [optional upstream hook](upstream_patch/README.md) for a
fork proposal.

## Operate a board

* `init --swarm ID --title TITLE --workdir DIR` creates one board. All swarm
  commands take `--swarm ID`. To relocate the state root, set `VIBE_SWARM_HOME`
  or pass `--state-dir DIR`.

  The default is `~/.cache/vibe-swarms/ID/board.sqlite`.

* `add --name analyst --brief 'Review the tests'` assigns a worker immediately.
  Use `--brief-file PATH` for longer briefs. Use `--n 3` for three copies or
  `--tasks 'task one' 'task two'` for numbered assignments with a common brief.
  Add `--backend codex` or `--backend grok` to run the worker on an optional
  external backend described below.

  Worker names are lowercase ASCII, up to 24 characters, starting with a letter
  or digit. Hyphens and underscores are allowed. The names `all`, `coordinator`
  and the `coordinator-` prefix are reserved. Killed names stay reserved.

* `start` runs in the background by default. Use `--foreground` for a service
  manager. A lock prevents duplicate supervisors.

  Admission requires at least 8 GiB available RAM, load average over one minute
  at most 12, and a free slot under `init --max-concurrent` (default 4). Adjust
  the first two with `start --min-mem-gib` and `--max-load1`. Busy hosts queue
  launches.

* `post --as coordinator --text '@analyst check the latest diff'` wakes a
  matching worker. `--file PATH` reads a post from disk. `--external` lets a
  peer outside the roster post under its own validated name; reserved and
  killed names stay rejected, mentions still wake members, and the
  `msg_posted` event gains `external=true`.

  `read` shows the latest 20 messages oldest first. Use `read --since 0 --limit 100`
  to page from the start, `read --seqs 1,4` for exact messages or
  `read --status --json` for the roster.

* `watch --for coordinator --since 4 --timeout 3600 --json` returns matching
  messages from other senders. Track the last returned message sequence for
  the next watch.

  The default matches direct mentions, `@all` and, for the coordinator, leading
  `[milestone]`, `[done]` or `[blocked]` markers. `--all` includes unrelated
  messages. Exit 0 indicates delivery, 124 timeout. Linux inotify observes the
  WAL with a SQLite data-version fallback.

* `model --name analyst --model nano --thinking low` changes the next wake.
  Select `--name all` to apply a change across live members. Flash is the
  default.

  Both Mistral 5 models accept `low`, `high`, `max`. The allowlist also includes
  `mistral-large-4-0`. Use `VIBE_SWARM_BANNED_MODELS` with comma-separated IDs
  or aliases to deny specific models. Set it consistently on the supervisor and
  coordinator commands.

* `export --out PATH` writes the transcript, member state and token totals
  from per-turn exports.

  Review and save artifacts before `kill --name NAME` or `kill --name all`.
  Killing permanently retires the target and removes owned workspaces, including
  the temporary Git branch. `stop` shuts down the supervisor and active worker
  groups while retaining state for a later start.

## Optional codex backend

`add --backend codex --model gpt-6.2-sol --thinking high` runs a worker as a
standalone `codex exec` turn instead of a Vibe session. The supervisor feeds
the turn prompt on stdin, and the worker reads and posts through the
`vibe-swarm` CLI (which must be on `PATH`), since codex turns have no MCP
wiring.

Allowed codex models are `gpt-6.3-astra`, `gpt-6.2-sol` and `gpt-6.1-terra`
with thinking `low`, `medium`, `high`, `xhigh` or `ultra`. Each backend
rejects the other's models; the Vibe allowlist is unchanged.

Boards created before this field existed open cleanly and migrate in place
with `backend='vibe'`. Set `VIBE_SWARM_CODEX_READ_ONLY=1` on the supervisor to
launch codex turns with `-s read-only` instead of the default bypass flags.
Wall-clock limits and kill/stop cancellation apply exactly as for Vibe
workers.

## Optional grok backend

`add --backend grok --model grok-4.7 --thinking high` runs a worker as a
standalone `grok` turn instead of a Vibe session. The supervisor writes the
turn prompt to a file and passes it with `--prompt-file`, and the worker reads
and posts through the `vibe-swarm` CLI (which must be on `PATH`), since grok
turns have no MCP wiring.

Allowed grok models are `grok-4.7`, `grok-4.7-build-fast`, `grok-4.6` and
`grok-4.5` with effort `low`, `medium`, `high` or `xhigh` (default `high`).
Each backend rejects the other backends' models; the Vibe allowlist is
unchanged.

Set `VIBE_SWARM_GROK_READ_ONLY=1` on the supervisor to launch grok turns with
`--permission-mode plan` instead of the default `bypassPermissions`. Wall-clock
limits and kill/stop cancellation apply exactly as for Vibe workers.

## Isolation and continuity

Only run trusted tasks and trusted repositories. Vibe runs with `--trust` and
`--auto-approve` as your OS user.

MCP checks permissions in both its environment and the roster. A manager can
create helpers and change or kill only its own. Those checks govern MCP
operations.

Workers with shell access share the user's filesystem privileges. Use a
dedicated OS account or container for stronger isolation. Keep private state,
session journals and exports out of Git.

| Workspace | Starting contents | Cleanup |
| --- | --- | --- |
| `inherit` (default) | Parent workspace or root, including local edits | Retained |
| `share` | Git worktree at HEAD on `vibe-swarm/ID/NAME` | Remove worktree and temporary branch |
| `branch` | Local Git clone | Remove clone |

For either isolated mode, a non-Git directory is copied with symlinks preserved.
Use the top-level repository directory for Git isolation. Finish inherited
helpers before retiring the owner of their shared directory.

Worker homes under `homes/NAME` have their own TOML, MCP environment and
session history. Only the model catalog and auth mechanism metadata are seeded
from the stock home.

Use the existing system keyring or an exported provider environment variable.
A login stored only in the stock home's `.env` is not copied. The supervisor
leaves the global and project configuration alone.

The first launch uses a UUID. Ordinary subsequent launches resume that UUID
with the unread board window. Vibe 3.2.7 applies model and thinking flags only
to new sessions.

An explicit change or rejected resume triggers a new UUID and board replay.
Model-private history is unavailable across that transition.

The default limits are 40 assistant turns and 600 seconds per launch,
configurable on `add`. Failures back off for 1, 2 and 4 seconds by default,
then stop and alert the coordinator. Set `start --max-restarts` to adjust the
retry count.

Inspect `supervisor.log`, `events.jsonl` and `turns/NAME/NNNNNN/` for
diagnostics. Each turn has prompt files, stdout and stderr, and Vibe's own
`export.json` when available.

An explicit wait records `PARKED.json`. SQLite is authoritative. A worker that
exits successfully without waiting is automatically parked. A wait tool call
and final reply are part of the active turn. The idle interval begins when
that process exits.

## Verify

```sh
python3 -I -B tests/run_r4.py
sha256sum -c SHA256SUMS.txt
```

The deterministic suites use temporary boards and a fake CLI. To run a live,
potentially billable three-worker collaboration and a final stock invocation,
use `python3 -I -B tests/live_smoke.py`.

This writes a new receipt and changes its checksum. The raw journals stay in
the private scratch directory printed at startup.
