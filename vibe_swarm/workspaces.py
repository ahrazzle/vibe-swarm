"""Workspace provisioning. Only remove directories owned by this swarm."""

import shutil
import subprocess
from pathlib import Path


def git(root, *args):
    result = subprocess.run(
        ["git", "-C", str(root), *map(str, args)], capture_output=True, text=True, timeout=120
    )
    if result.returncode:
        raise ValueError(result.stderr.strip() or "Git operation failed")
    return result.stdout.strip()


def target(directory, name, root):
    base = directory / "workspaces"
    path = base / name
    if (
        base.is_symlink()
        or path.is_symlink()
        or path.resolve() != path
        or path.parent != base
        or root.is_relative_to(path)
    ):
        raise ValueError("unsafe workspace path")
    return path


def create(directory, meta, name, mode, parent=None):
    root = Path(meta["root_workdir"])
    if mode == "inherit":
        return Path(parent["workspace_path"]) if parent else root, None
    if mode not in ("share", "branch"):
        raise ValueError("workspace must be inherit, share or branch")
    path = target(directory, name, root)
    path.parent.mkdir(exist_ok=True)
    if path.exists():
        raise ValueError(f"workspace already exists: {path}")
    try:
        top = Path(git(root, "rev-parse", "--show-toplevel"))
    except (FileNotFoundError, ValueError):
        top = None
    if top and top != root:
        raise ValueError("use the repository root as workdir for Git workspaces")
    branch = None
    if top and mode == "share":
        branch = f"vibe-swarm/{meta['id']}/{name}"
        git(root, "worktree", "add", "-b", branch, path, "HEAD")
    else:
        try:
            if top:
                git(root, "clone", "--local", "--", root, path)
            else:
                # State may be nested under the source. Never copy the destination
                # back into itself, or include a running swarm's private history.
                def ignore(source, entries):
                    return [item for item in entries if Path(source) / item == directory]

                if root.is_relative_to(directory):
                    raise ValueError("workdir cannot be inside this swarm's state")
                shutil.copytree(root, path, symlinks=True, ignore=ignore)
        except Exception:
            shutil.rmtree(path, ignore_errors=True)
            raise
    return path, branch


def remove(directory, meta, member):
    if member["workspace_mode"] == "inherit":
        return
    root = Path(meta["root_workdir"])
    path = target(directory, member["name"], root)
    if str(path) != member["workspace_path"]:
        raise ValueError("stored path differs from owned workspace")
    branch = member["worktree_branch"]
    if branch:
        expected = f"vibe-swarm/{meta['id']}/{member['name']}"
        if branch != expected:
            raise ValueError("unexpected worktree branch")
        if path.exists():
            git(root, "worktree", "remove", "--force", path)
        if git(root, "branch", "--list", branch):
            git(root, "branch", "-D", branch)
    elif path.exists():
        shutil.rmtree(path)
