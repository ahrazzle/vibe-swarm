"""Transactional swarm state, assignments, message delivery and membership."""

import json
import os
import re
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import workspaces
from .processes import terminate_groups

DEFAULT_MODEL = "mistral-5-0-flash"
NANO = "mistral-5-0-nano"
LARGE = "mistral-large-4-0"
MODELS = {
    DEFAULT_MODEL: ("flash", "mistral-5-flash", "mistral-flash-5-0"),
    NANO: ("nano", "mistral-5-nano", "mistral-nano-5-0"),
    LARGE: ("large", "mistral-large-4", "mistral-large-4-0-3"),
}
ALIASES = {a: model for model, aliases in MODELS.items() for a in (model, *aliases)}
CODEX_MODELS = ("gpt-6.3-astra", "gpt-6.2-sol", "gpt-6.1-terra")
CODEX_LEVELS = ("low", "medium", "high", "xhigh", "ultra")
GROK_MODELS = ("grok-4.7", "grok-4.7-build-fast", "grok-4.6", "grok-4.5")
GROK_LEVELS = ("low", "medium", "high", "xhigh")
NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,23}")
MENTION = re.compile(r"(?<![\w.+%@-])@([a-z0-9][a-z0-9_-]{0,23})(?![\w-])", re.I | re.ASCII)
SCHEMA = """
CREATE TABLE swarm_meta(
 id TEXT PRIMARY KEY, title TEXT, root_workdir TEXT, max_concurrent INTEGER,
 created_utc TEXT, updated_utc TEXT);
CREATE TABLE members(
 name TEXT PRIMARY KEY, parent_name TEXT, model TEXT, thinking TEXT,
 backend TEXT NOT NULL DEFAULT 'vibe', role TEXT,
 state TEXT CHECK(state IN ('pending','working','waiting','stopped','killed')),
 workspace_mode TEXT, workspace_path TEXT, worktree_branch TEXT, session_id TEXT,
 has_started INTEGER DEFAULT 0, can_manage INTEGER, parked_since_seq INTEGER,
 mentions_only INTEGER DEFAULT 1, pid INTEGER, turns_run INTEGER DEFAULT 0,
 restart_count INTEGER DEFAULT 0, max_turns INTEGER, time_limit INTEGER, last_error TEXT,
 created_utc TEXT, updated_utc TEXT, pid_birth TEXT, retry_at REAL DEFAULT 0,
 failures INTEGER DEFAULT 0, reset_session INTEGER DEFAULT 0, cleaned INTEGER DEFAULT 0);
CREATE TABLE messages(
 seq INTEGER PRIMARY KEY AUTOINCREMENT, ts_utc TEXT, sender TEXT, text TEXT, mentions_json TEXT);
"""


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def validate_name(name):
    if (
        not isinstance(name, str)
        or not NAME.fullmatch(name)
        or name in ("all", "coordinator")
        or name.startswith("coordinator-")
    ):
        raise ValueError(f"invalid or reserved worker name: {name!r}")
    return name


def model_settings(model, thinking=None, backend="vibe"):
    if backend == "codex":
        if not isinstance(model, str) or model not in CODEX_MODELS:
            raise ValueError(f"unsupported codex model: {model!r}")
        banned = {s.strip() for s in os.getenv("VIBE_SWARM_BANNED_MODELS", "").split(",")}
        if model in banned:
            raise ValueError(f"banned model: {model}")
        thinking = "medium" if thinking is None else thinking
        if thinking not in CODEX_LEVELS:
            raise ValueError(f"{model} requires thinking in {CODEX_LEVELS}")
        return model, thinking
    if backend == "grok":
        if not isinstance(model, str) or model not in GROK_MODELS:
            raise ValueError(f"unsupported grok model: {model!r}")
        if model in {s.strip() for s in os.getenv("VIBE_SWARM_BANNED_MODELS", "").split(",")}:
            raise ValueError(f"banned model: {model}")
        thinking = "high" if thinking is None else thinking
        if thinking not in GROK_LEVELS:
            raise ValueError(f"{model} requires thinking in {GROK_LEVELS}")
        return model, thinking
    if backend != "vibe":
        raise ValueError(f"unsupported backend: {backend!r}")
    if not isinstance(model, str) or model not in ALIASES:
        raise ValueError(f"unsupported model: {model!r}")
    model = ALIASES[model]
    banned = os.getenv("VIBE_SWARM_BANNED_MODELS", "").split(",")
    if model in {ALIASES.get(s.strip()) for s in banned}:
        raise ValueError(f"banned model: {model}")
    levels = ("low", "medium", "high") if model == LARGE else ("low", "high", "max")
    thinking = "low" if thinking is None else thinking
    if thinking not in levels:
        raise ValueError(f"{model} requires thinking in {levels}")
    return model, thinking


def mentions(text):
    return list(dict.fromkeys(x.lower() for x in MENTION.findall(text)))


def integer(x, minimum=0):
    if type(x) is not int or x < minimum or x > 2**63 - 1:
        raise ValueError(f"expected integer >= {minimum}")
    return x


def nonempty(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("nonempty text required")
    return value


def db_path(swarm, state_dir=None):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", swarm):
        raise ValueError("invalid swarm id")
    base = state_dir or os.getenv("VIBE_SWARM_HOME") or "~/.cache/vibe-swarms"
    return Path(base).expanduser().resolve() / swarm / "board.sqlite"


def event(directory, kind, **data):
    line = json.dumps(dict(ts_utc=now(), event=kind, **data), ensure_ascii=False)
    with (directory / "events.jsonl").open("ab", buffering=0) as f:
        f.write((line + "\n").encode())


class Board:
    def __init__(self, path):
        self.path = Path(path).resolve()
        self.directory = self.path.parent
        self.db = sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=15, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA busy_timeout=15000")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self._migrate()

    def _migrate(self):
        # Boards created before the backend column existed still open cleanly.
        columns = {row["name"] for row in self.db.execute("PRAGMA table_info(members)")}
        if columns and "backend" not in columns:
            try:
                self.db.execute(
                    "ALTER TABLE members ADD COLUMN backend TEXT NOT NULL DEFAULT 'vibe'"
                )
            except sqlite3.OperationalError:
                # A concurrent opener may have migrated first; fail only if still absent.
                if "backend" not in {
                    row["name"] for row in self.db.execute("PRAGMA table_info(members)")
                }:
                    raise

    @classmethod
    def init(cls, path, swarm, title, workdir, max_concurrent=4):
        root = Path(workdir).expanduser().resolve()
        if not root.is_dir():
            raise ValueError("workdir must be an existing directory")
        integer(max_concurrent, 1)
        nonempty(title)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.touch(mode=0o600, exist_ok=False)
        with cls(path) as board:
            board.db.executescript(SCHEMA)
            board.db.execute(
                "INSERT INTO swarm_meta VALUES (?,?,?,?,?,?)",
                (swarm, title, str(root), max_concurrent, now(), now()),
            )
            return board.meta()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.db.close()

    @contextmanager
    def write(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute("UPDATE swarm_meta SET updated_utc=?", (now(),))
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def meta(self):
        return dict(self.db.execute("SELECT * FROM swarm_meta").fetchone())

    def roster(self):
        return [dict(r) for r in self.db.execute("SELECT * FROM members ORDER BY rowid")]

    def member(self, name):
        row = self.db.execute("SELECT * FROM members WHERE name=?", (name,)).fetchone()
        if row is None:
            raise ValueError(f"unknown worker: {name}")
        return dict(row)

    def update(self, name, **fields):
        fields["updated_utc"] = now()
        sets = ",".join(f"{key}=?" for key in fields)
        self.db.execute(f"UPDATE members SET {sets} WHERE name=?", (*fields.values(), name))

    def head(self):
        return self.db.execute("SELECT coalesce(max(seq),0) FROM messages").fetchone()[0]

    def _post(self, sender, text):
        tags = mentions(nonempty(text))
        seq = self.db.execute(
            "INSERT INTO messages(ts_utc,sender,text,mentions_json) VALUES(?,?,?,?)",
            (now(), sender, text, json.dumps(tags)),
        ).lastrowid
        return dict(seq=seq, sender=sender, mentions=tags, head_seq=seq)

    def post(self, sender, text, allow_external=False):
        with self.write():
            external = False
            if allow_external:
                if sender != "coordinator":
                    validate_name(sender)
                    row = self.db.execute(
                        "SELECT state FROM members WHERE name=?", (sender,)
                    ).fetchone()
                    if row is not None:
                        if row["state"] == "killed":
                            raise ValueError("killed worker")
                    else:
                        external = True
            elif sender != "coordinator" and self.member(sender)["state"] == "killed":
                raise ValueError("killed worker")
            result = self._post(sender, text)
        data = dict(result, external=True) if external else result
        event(self.directory, "msg_posted", **data)
        return result

    def messages(self, since=None, limit=20, seqs=None):
        if seqs is not None:
            if not isinstance(seqs, list) or not seqs:
                raise ValueError("expected nonempty sequence list")
            where = "seq IN (" + ",".join("?" for _ in seqs) + ")"
            args = [integer(s, 1) for s in seqs]
            limit = len(seqs)
        else:
            where, args = "seq > ?", [integer(0 if since is None else since)]
        # No cursor means the newest page, displayed chronologically.
        reverse = since is None and seqs is None
        order = "DESC" if reverse else "ASC"
        count = -1 if limit is None else integer(limit, 1)
        sql = f"SELECT * FROM messages WHERE {where} ORDER BY seq {order} LIMIT ?"
        rows = [dict(r) for r in self.db.execute(sql, (*args, count))]
        for row in rows:
            row["mentions"] = json.loads(row.pop("mentions_json"))
        return rows[::-1] if reverse else rows

    def read(self, since=None, limit=20, seqs=None, status=False):
        with self.db:
            self.db.execute("BEGIN")
            head = self.head()
            if status:
                return dict(head_seq=head, swarm=self.meta(), members=self.roster())
            return dict(head_seq=head, messages=self.messages(since, limit, seqs))

    def matches(self, name, since, mentions_only=True):
        return [
            m
            for m in self.messages(since, None)
            if m["sender"] != name
            and (
                not mentions_only
                or name in m["mentions"]
                or "all" in m["mentions"]
                or (
                    name == "coordinator"
                    and m["text"].lstrip().lower().startswith(("[milestone]", "[done]", "[blocked]"))
                )
            )
        ]

    def park(self, name, since, mentions_only=True, turn_dir=None):
        with self.write():
            if self.member(name)["state"] == "killed":
                raise ValueError("killed worker")
            if integer(since) > self.head() or type(mentions_only) is not bool:
                raise ValueError("invalid wait cursor or filter")
            parked = dict(state="waiting", parked_since_seq=since, mentions_only=mentions_only)
            self.update(name, **parked)
            if turn_dir is not None:
                tmp = Path(turn_dir) / f".park-{os.getpid()}"
                tmp.write_text(json.dumps(parked) + "\n")
                tmp.replace(Path(turn_dir) / "PARKED.json")
        return parked

    def _authorize(self, actor, member=None):
        if actor == "coordinator":
            return
        owner = self.member(actor)
        if not owner["can_manage"] or owner["state"] == "killed":
            raise PermissionError("manager role required")
        if member and member["parent_name"] != actor:
            raise PermissionError("may manage only own helpers")

    def add_member(
        self,
        name,
        brief,
        model=DEFAULT_MODEL,
        thinking=None,
        workspace="inherit",
        n=None,
        tasks=None,
        can_manage=False,
        max_turns=40,
        time_limit=600,
        backend="vibe",
        actor="coordinator",
    ):
        validate_name(name)
        nonempty(brief)
        model, thinking = model_settings(model, thinking, backend)
        integer(max_turns, 1)
        integer(time_limit, 1)
        if actor != "coordinator" and can_manage:
            raise PermissionError("cannot delegate management")
        if tasks is not None:
            if n is not None or not isinstance(tasks, list) or not tasks:
                raise ValueError("provide a nonempty tasks list or n, not both")
            briefs = [brief + "\n" + nonempty(t) for t in tasks]
        else:
            count = 1 if n is None else integer(n, 1)
            if count > 1000:
                raise ValueError("at most 1000 copies per batch")
            briefs = [brief] * count
        if actor != "coordinator" and len(briefs) > 8:
            raise ValueError("delegated managers may spawn at most 8 workers per add call")
        names = [
            validate_name(f"{name}-{i}") if n is not None or tasks else name
            for i in range(1, len(briefs) + 1)
        ]
        meta, created, posts = self.meta(), [], []
        try:
            with self.write():
                self._authorize(actor)
                parent = self.member(actor) if actor != "coordinator" else None
                for worker, role in zip(names, briefs):
                    if self.db.execute("SELECT 1 FROM members WHERE name=?", (worker,)).fetchone():
                        raise ValueError(f"worker already exists: {worker}")
                    path, branch = workspaces.create(self.directory, meta, worker, workspace, parent)
                    created.append(
                        dict(
                            name=worker,
                            workspace_mode=workspace,
                            workspace_path=str(path),
                            worktree_branch=branch,
                        )
                    )
                    self.db.execute(
                        """INSERT INTO members
                        (name,parent_name,model,thinking,backend,role,state,workspace_mode,workspace_path,
                         worktree_branch,session_id,can_manage,parked_since_seq,max_turns,time_limit,
                         created_utc,updated_utc) VALUES(?,?,?,?,?,?,'pending',?,?,?,?,?,?,?,?,?,?)""",
                        (
                            worker,
                            actor,
                            model,
                            thinking,
                            backend,
                            role,
                            workspace,
                            str(path),
                            branch,
                            str(uuid.uuid4()),
                            bool(can_manage),
                            self.head(),
                            max_turns,
                            time_limit,
                            now(),
                            now(),
                        ),
                    )
                    posts.append(self._post(actor, f"@{worker} {role}"))
        except BaseException:
            for m in reversed(created):
                workspaces.remove(self.directory, meta, m)
            raise
        for post in posts:
            event(self.directory, "msg_posted", **post)
        return dict(added=names, head_seq=posts[-1]["seq"])

    def _targets(self, actor, name, cleanup=False):
        self._authorize(actor)
        if name == "all":
            return [
                m
                for m in self.roster()
                if (not m["cleaned"] if cleanup else m["state"] != "killed")
                and (actor == "coordinator" or m["parent_name"] == actor)
            ]
        m = self.member(name)
        self._authorize(actor, m)
        return [] if cleanup and m["cleaned"] else [m]

    def model(self, name, model, thinking=None, actor="coordinator"):
        with self.write():
            targets = self._targets(actor, name)
            if not targets:
                model, thinking = model_settings(model, thinking)
            for m in targets:
                if m["state"] == "killed":
                    raise ValueError("killed worker")
                model, thinking = model_settings(model, thinking, m["backend"])
                if (model, thinking) != (m["model"], m["thinking"]):
                    self.update(m["name"], model=model, thinking=thinking, reset_session=1)
        return dict(updated=[m["name"] for m in targets], model=model, thinking=thinking)

    def kill(self, name, actor="coordinator"):
        with self.write():
            targets = self._targets(actor, name, cleanup=True)
            for m in targets:
                self.update(m["name"], state="killed")
        terminate_groups((m["pid"], m["pid_birth"]) for m in targets)
        for m in targets:
            with self.write():
                if not self.member(m["name"])["cleaned"]:
                    workspaces.remove(self.directory, self.meta(), m)
                    self.update(m["name"], pid=None, pid_birth=None, cleaned=1)
        return dict(killed=[m["name"] for m in targets])
