"""Running a command and taking back the file it wrote (SPEC §9.5), shared by the baseline and
the coverage run.

Files are read while the sandbox is frozen, size-capped and link-refused, and removed inside
the sandbox, so the host writes nothing to the workspace.
"""

from __future__ import annotations

from typing import Final

from mpilot.core.errors import PathEscapeError
from mpilot.core.types import NetworkMode
from mpilot.sandbox.base import ExecResult, Sandbox, Workspace

#: NFR-2: the longest one command may take.
STAGE_TIMEOUT_S: Final = 20 * 60


def free_name(name: str, paths: frozenset[str]) -> str:
    """`name`, or `name` with a number, so that nothing of the repository is touched."""
    stem, dot, suffix = name.rpartition(".")
    if not dot:
        stem, suffix = name, ""
    candidate, n = name, 0
    while candidate in paths or any(p.startswith(candidate + "/") for p in paths):
        n += 1
        candidate = f"{stem}-{n}{dot}{suffix}"
    return candidate


async def sh(
    sb: Sandbox,
    command: str,
    *,
    network: NetworkMode = NetworkMode.NONE,
    env: dict[str, str] | None = None,
) -> ExecResult:
    """Run a shell command from the workspace root."""
    return await sb.exec(["sh", "-c", command], network=network, timeout_s=STAGE_TIMEOUT_S, env=env)


async def remove(sb: Sandbox, name: str) -> None:
    """Remove a file we asked for, inside the sandbox (`name` is one of our own)."""
    await sh(sb, f"rm -f {name}")


async def take(sb: Sandbox, ws: Workspace, name: str, max_bytes: int) -> str | None:
    """The text of `name` (None if it is absent), which is then removed. Raises
    `PathEscapeError` for a link or a file over `max_bytes`."""
    try:
        async with sb.frozen():
            try:
                blob = ws.read_blob(name, max_bytes=max_bytes)
            except FileNotFoundError:
                return None
        if blob.mode == "120000":
            raise PathEscapeError(f"{name} is a symlink")
        return blob.data.decode("utf-8", "replace")
    finally:
        await remove(sb, name)
