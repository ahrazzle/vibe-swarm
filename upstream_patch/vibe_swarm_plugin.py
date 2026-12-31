"""Optional launcher adapter for a fork of mistralai/mistral-vibe."""

import os
import shutil
from collections.abc import Sequence


def dispatch_swarm(argv: Sequence[str]) -> bool:
    """Take only the explicit leading 'swarm' subcommand. Otherwise pass through."""
    if not argv or argv[0] != "swarm":
        return False
    command = shutil.which("vibe-swarm")
    if not command:
        raise SystemExit("vibe swarm requires the vibe-swarm executable on PATH")
    os.execv(command, [command, *argv[1:]])
