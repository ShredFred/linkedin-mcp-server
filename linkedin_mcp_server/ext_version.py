"""Fork extension: the commit this server process actually runs.

The stdio shim answers ``server_version`` itself. A client that starts the
server directly (no shim) gets this tool from the worker instead, so it can
check the code that is really running rather than a pointer file that names a
version: when the pointer's interpreter is missing a launcher may fall back to
another command, and only the running process can tell.

The commit is read from the installed distribution's ``direct_url.json``
(``vcs_info.commit_id``), which the installer writes for a git install. A
source-tree or editable run has no commit there and answers ``null`` -- a
caller that gates on the commit then refuses, which is the intended outcome.
"""

from __future__ import annotations

import json
import os
from importlib import metadata
from typing import Any

DIST = "mcp-server-linkedin"


def own_commit(dist: str = DIST) -> str | None:
    """``vcs_info.commit_id`` of the running distribution, or None."""
    try:
        raw = metadata.distribution(dist).read_text("direct_url.json")
    except Exception:
        return None
    if not raw:
        return None
    try:
        info = json.loads(raw)
    except ValueError:
        return None
    commit = (
        (info.get("vcs_info") or {}).get("commit_id")
        if isinstance(info, dict)
        else None
    )
    return commit if isinstance(commit, str) and commit else None


def version_info() -> dict[str, Any]:
    return {
        "loaded_commit": own_commit(),
        "source": "worker",
        "worker_pid": os.getpid(),
    }
