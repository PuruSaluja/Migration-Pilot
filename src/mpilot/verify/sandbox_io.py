"""Running a command and taking back the file it wrote (SPEC §9.5), shared by the baseline and
the coverage run.

Files are read while the sandbox is frozen, size-capped and link-refused, and removed inside
the sandbox. The only thing the host writes to the workspace is a lockfile (`put`). Repository
code decides what is at those paths (a directory, a file without permissions), so whatever
cannot be read is one error, `UnreadableError`, that callers record.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Final

from mpilot.core.errors import PathEscapeError
from mpilot.core.types import NetworkMode
from mpilot.models.artifacts import ArtifactRules, TreeSnapshot
from mpilot.sandbox.base import ExecResult, Sandbox, Workspace

#: NFR-2: the longest one command may take.
STAGE_TIMEOUT_S: Final = 20 * 60


class UnreadableError(Exception):
    """A path in the workspace cannot be read as asked; the message says why."""


async def _while_frozen[T](sb: Sandbox, read: Callable[[], T]) -> T:
    """`read` in a thread, so the event loop (timeouts, cancels, lease renewals) keeps
    running. The sandbox stays frozen until the thread ends, even if the caller is cancelled.
    `FileNotFoundError` passes; every other refusal is an `UnreadableError`."""
    async with sb.frozen():
        work = asyncio.ensure_future(asyncio.to_thread(read))
        try:
            return await asyncio.shield(work)
        except FileNotFoundError:
            raise
        except (PathEscapeError, OSError) as exc:
            raise UnreadableError(str(exc)) from exc
        finally:
            while not work.done():
                try:
                    await asyncio.wait({work})
                except asyncio.CancelledError:
                    continue  # already being raised: the thread must end first
            if not work.cancelled():
                work.exception()  # retrieved: the caller has it, or is being cancelled


async def walk(sb: Sandbox, ws: Workspace, rules: ArtifactRules) -> TreeSnapshot:
    """`Workspace.walk_tree`, frozen and off the event loop. Raises `UnreadableError`."""
    try:
        return await _while_frozen(sb, lambda: ws.walk_tree(rules))
    except FileNotFoundError as exc:
        raise UnreadableError(str(exc)) from exc


async def put(sb: Sandbox, ws: Workspace, name: str, data: bytes) -> None:
    """`Workspace.put_file`, frozen and off the event loop. Raises `UnreadableError`."""
    try:
        await _while_frozen(sb, lambda: ws.put_file(name, data))
    except FileNotFoundError as exc:
        raise UnreadableError(str(exc)) from exc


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
    """Remove what is at `name` (one of our own), inside the sandbox; a directory too, if the
    repository made one there."""
    await sh(sb, f"rm -rf {name}")


async def take(sb: Sandbox, ws: Workspace, name: str, max_bytes: int) -> str | None:
    """The text of `name` (None if it is absent), which is then removed. Raises
    `UnreadableError` for anything but a regular file of at most `max_bytes` we may read."""
    try:
        blob = await _while_frozen(sb, lambda: ws.read_blob(name, max_bytes=max_bytes))
    except FileNotFoundError:
        return None
    finally:
        await remove(sb, name)
    if blob.mode == "120000":
        raise UnreadableError(f"{name} is a symlink")
    return blob.data.decode("utf-8", "replace")
