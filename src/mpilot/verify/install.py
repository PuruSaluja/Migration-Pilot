"""Installing the repository's packages (SPEC §9.3): fetch with the network, install without.

*Fetch*: only the package manager runs, in a container that has a clean copy of the manifests
and the lockfile instead of the workspace, and reaches only the package registry. It fills the
package cache and writes the lockfile. *Install*: the repository's own install command runs in
the work container, which has no network; scripts run there, from what was fetched.

npm, pnpm and yarn classic (`fetch_node.py`), yarn berry (`fetch_yarn.py`), pip
(`fetch_python.py`), uv (`fetch_uv.py`), Poetry (`fetch_poetry.py`) and PDM (`fetch_pdm.py`), so
all we detect, work like this. A package whose install script downloads something is named, and
if the owner allows it, the install runs again with what it asked for (`downloads.py`).
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence

from mpilot.detect.env import EnvDetection
from mpilot.policy.gate import TreeReader
from mpilot.sandbox.base import ExecResult, Sandbox, Workspace
from mpilot.verify import downloads
from mpilot.verify.fetch import FetchPlan
from mpilot.verify.fetch_node import plan_node_fetch
from mpilot.verify.fetch_pdm import plan_pdm_fetch
from mpilot.verify.fetch_poetry import plan_poetry_fetch
from mpilot.verify.fetch_python import plan_python_fetch
from mpilot.verify.fetch_uv import plan_uv_fetch
from mpilot.verify.fetch_yarn import plan_yarn_fetch
from mpilot.verify.sandbox_io import STAGE_TIMEOUT_S, UnreadableError, put, sh

_MARK = "[mpilot] "


class InstallResult(ExecResult):
    #: What mpilot has to say whether the install failed or not: downloads that are missing, a
    #: package manager that is not the version asked for. Never taken from the output, where
    #: every script can write what looks like ours.
    notes: tuple[str, ...] = ()


async def install(
    sb: Sandbox,
    ws: Workspace,
    detection: EnvDetection,
    tree: TreeReader,
    *,
    update_lock: bool = False,
    allow_downloads: frozenset[str] = frozenset(),
) -> InstallResult:
    """Install what the manifests in `tree` ask for. `tree` is a commit of the mirror with the
    same manifests as the workspace.

    `update_lock`: after a bump, when the lockfile no longer fits the manifests; the new one is
    put into the workspace. So is the first one of a repository that has none.
    `allow_downloads`: packages that get what their install scripts download. A failing
    result is the fetch's or the install's; what mpilot adds to it is marked `[mpilot]`."""
    cmd = detection.install_unfrozen_cmd.value if update_lock else detection.profile.install_cmd
    plan = await asyncio.to_thread(_plan, detection, tree, cmd, update_lock)
    if plan is None:
        # Never the command with the network open: it runs code of the repository.
        raise ValueError(f"no fetch for {detection.profile.package_manager}")
    got = await sb.fetch(
        plan.argv, files=plan.files, hosts=plan.hosts, take=plan.take, timeout_s=STAGE_TIMEOUT_S
    )
    if got.result.exit_code != 0:
        why = await asyncio.to_thread(_why_not_fetched, plan, got.denied)
        return _with_notes(got.result, [*why, *plan.always, *plan.notes])
    try:
        for name, data in got.files.items():
            await put(sb, ws, name, data)
    except UnreadableError as exc:
        failed = got.result.model_copy(update={"exit_code": 1})
        return _with_notes(failed, [f"the new lockfile cannot be written: {exc}"])
    result, asked = await _run(sb, plan.before, cmd, detection, tree, allow_downloads)
    result = result.model_copy(update={"duration_s": got.result.duration_s + result.duration_s})
    asked = [*plan.always, *asked]
    result = _with_notes(result, asked).model_copy(update={"notes": tuple(asked)})
    if result.exit_code == 0:
        return result
    said = [x[len(_MARK) :] for x in got.result.stderr_tail.splitlines() if x.startswith(_MARK)]
    return _with_notes(result, [*plan.notes, *said[-10:]])


async def _run(
    sb: Sandbox,
    before: str,
    cmd: str,
    detection: EnvDetection,
    tree: TreeReader,
    allowed: frozenset[str],
) -> tuple[ExecResult, list[str]]:
    """The install without a network, again for as long as a package the owner allows asks for
    something new; and what to say about the downloads that are missing."""
    if not downloads.applies(detection):
        return await sh(sb, before + cmd), []
    given, spent, again = downloads.NOTHING, 0.0, ""
    clean = await asyncio.to_thread(lambda: downloads.clean(tree.paths()))
    for left in reversed(range(downloads.MAX_ROUNDS)):
        result = await sh(sb, f"{again}{before}{downloads.before(given)}{cmd}")
        spent += result.duration_s
        asked = await downloads.asked(sb)
        urls = downloads.wanted(asked, allowed, given)
        stopped = "it asked for too many files"
        if result.timed_out or result.killed_disk_limit:
            stopped = "the install was stopped"
        elif clean is None:
            stopped = "the install cannot start over: the repository has its own installed packages"
        if not urls or not left or result.timed_out or result.killed_disk_limit or clean is None:
            break
        known = given
        given = await downloads.download(sb, urls, given)
        if given.files == known.files:
            break  # none of them could be downloaded
        again = clean
    notes = downloads.notes_on(asked, allowed, given, stopped)
    return result.model_copy(update={"duration_s": spent + given.seconds}), notes


def _plan(
    detection: EnvDetection, tree: TreeReader, cmd: str, update_lock: bool
) -> FetchPlan | None:
    return (
        plan_node_fetch(detection, tree, cmd, update_lock)
        or plan_yarn_fetch(detection, tree, cmd, update_lock)
        or plan_python_fetch(detection, tree, cmd)
        or plan_uv_fetch(detection, tree, cmd, update_lock)
        or plan_poetry_fetch(detection, tree, cmd, update_lock)
        or plan_pdm_fetch(detection, tree, cmd, update_lock)
    )


def _with_notes(result: ExecResult, notes: Sequence[str]) -> InstallResult:
    text = "".join(f"\n{_MARK}{note}" for note in notes)
    return InstallResult(**{**result.model_dump(), "stderr_tail": result.stderr_tail + text})


def _why_not_fetched(plan: FetchPlan, denied: tuple[str, ...]) -> list[str]:
    notes = []
    from_git = sorted(set(plan.from_git()))
    if from_git:
        notes.append(
            "packages that come straight from a git repository cannot be installed yet: "
            + ", ".join(from_git[:10])
        )
    if denied:
        notes.append(f"only the package registry can be reached; refused: {', '.join(denied[:10])}")
    return notes
