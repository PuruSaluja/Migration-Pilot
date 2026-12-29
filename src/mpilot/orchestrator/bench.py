"""A run's sandbox, workspace and mirror while one process drives it (P3-05c; SPEC §9.5, §10.1).

Layout, under `runs/<run id>/`:

    mirror/      the base commit, host-owned, never mounted (`vcs/intake.py`)
    workspace/   what the sandbox sees at /workspace

The workspace is only ever filled from the mirror, never from what a sandbox left behind: a
resume empties it and writes the latest host snapshot (or the base commit) again.

Work in a thread cannot be stopped, so a cancelled caller waits until it has ended
(`in_thread`): the driver gives up the lease next, and another process may then write the same
workspace. The driver waits only for its grace period (60 s, `watch.py`): enough for the largest
checkout intake accepts on a normal disk, but not on any disk. `reap` is the exception; it is
told to stop instead (`SandboxDriver.reap`).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import shutil
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from mpilot.config import Config
from mpilot.core.errors import MpilotError
from mpilot.core.types import RunId, RunStatus
from mpilot.detect.env import EnvDetection, ImageRef, detect_env
from mpilot.knowledge.base import DetectOverrides, RegistryClient
from mpilot.knowledge.fetch import Fetcher
from mpilot.models.artifacts import ArtifactRules
from mpilot.models.domain import EnvProfile, Run, RunRequest
from mpilot.models.state import Checkpoint
from mpilot.sandbox.base import ResourceLimits, Sandbox, SandboxDriver, SandboxSpec
from mpilot.sandbox.cache import cache_key, remove_tree
from mpilot.sandbox.disk import GIB
from mpilot.sandbox.driver import FETCH_DIR_PREFIX
from mpilot.sandbox.workspace import HostWorkspace
from mpilot.vcs.base import SnapshotInfo
from mpilot.vcs.intake import IntakeResult, intake
from mpilot.vcs.mirror import GitTreeReader, HostMirror, artifact_dirs


async def in_thread[T](work: Callable[[], T]) -> T:
    """`work()` in a thread. If the caller is cancelled, this ends only when the thread has."""
    task = asyncio.ensure_future(asyncio.to_thread(work))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait({task})
        if not task.cancelled():
            task.exception()  # seen: the cancellation is what is reported
        raise


@dataclass(frozen=True)
class Host:
    """What every run of this process shares."""

    config: Config
    runs_dir: Path  # absolute
    sandboxes: SandboxDriver
    image_ref: ImageRef
    registry: RegistryClient
    #: Raises for a host that cannot run anything (no bounded `runs/`, no images). Asked before
    #: a run is created, and before anything is written for one.
    preflight: Callable[[], None]
    fetcher: Fetcher | None = None  # for GitHub; None: the default one


def run_cache_key(run_id: RunId, env: EnvProfile) -> str:
    """The lockfiles name the cache (§9.3). Without one, nothing says what belongs in it, so the
    run gets a cache of its own."""
    if env.lockfile_hashes:
        hashes = {path: digest.encode() for path, digest in env.lockfile_hashes.items()}
        return cache_key(env.language.value, hashes)
    return hashlib.sha256(f"no lockfile: {run_id}".encode()).hexdigest()


class RunBench:
    """`Workbench`, plus what the handlers work with."""

    def __init__(self, host: Host, run: Run) -> None:
        self.host = host
        self.run_id = run.id
        self.run_dir = host.runs_dir / run.id
        self.workspace = self.run_dir / "workspace"
        self._base_sha = run.base_sha
        self._mirror: HostMirror | None = None
        self._sandbox: Sandbox | None = None
        self._creating = False  # begun, and no sandbox came of it (yet)

    # -- Workbench

    async def reap(self) -> None:
        await self.host.sandboxes.reap(self.run_id)
        await in_thread(self._forget_fetches)

    def _forget_fetches(self) -> None:
        """What an interrupted fetch left: its container is gone now."""
        for path in self.run_dir.glob(f"{FETCH_DIR_PREFIX}*"):
            remove_tree(path)

    async def restore(self, cp: Checkpoint) -> None:
        if (cp.paused_at_state or cp.status) is RunStatus.INIT:
            return  # `clone` starts over
        if cp.export_dir is not None:
            raise NotImplementedError("resuming from a workspace export comes with P4-18")
        self.host.preflight()
        await in_thread(lambda: self._check_out(cp.latest_snapshot_ref or self.mirror.base_sha))

    async def export(self) -> tuple[str, str]:
        raise NotImplementedError("pausing a run comes with P4-18")

    async def close(self) -> None:
        """A creation that failed or was cancelled may have left a container nobody has a handle
        to. That is an error here, so that the driver reaps, once it has made sure that the run
        is still ours (`machine.py`): what `reap` finds goes by the run, not by the process."""
        if self._sandbox is not None:
            await self._sandbox.destroy()
        elif self._creating:
            raise MpilotError("a container may have been left by a sandbox that was not finished")

    # -- the repository

    @property
    def mirror(self) -> HostMirror:
        if self._mirror is None:
            if self._base_sha is None:
                raise MpilotError(f"run {self.run_id} has no recorded base commit")
            self._mirror = HostMirror.open(self.run_dir / "mirror", self._base_sha)
        return self._mirror

    @property
    def base_tree(self) -> GitTreeReader:
        return self.mirror.tree_reader(self.mirror.base_sha)

    async def clone(self, req: RunRequest) -> IntakeResult:
        """The mirror, and the base commit in the workspace. What an earlier, interrupted try
        left is removed first: no code of the repository has run, so all of it is ours."""
        self.host.preflight()
        await in_thread(self._forget_clone)
        result = await intake(
            req.repo,
            self.run_dir,
            ref=req.ref,
            settings=self.host.config.intake,
            fetcher=self.host.fetcher,
        )
        self._mirror, self._base_sha = result.mirror, result.base_sha
        await in_thread(lambda: self._check_out(result.base_sha))
        return result

    def _forget_clone(self) -> None:
        for path in (self.run_dir / "mirror", *self.run_dir.glob(".intake-*")):
            if path.exists():
                shutil.rmtree(path)

    def _check_out(self, ref: str) -> None:
        """Make the workspace exactly the tree of a mirror commit. Only while no container has
        it mounted: before the first sandbox, or after `reap`."""
        files = self.mirror.read_tree(ref)
        self.workspace.mkdir(mode=0o755, exist_ok=True)
        workspace = self._host_view(None)
        workspace.clear()  # a `.git` too, which `replace_tree` would leave
        workspace.replace_tree(files)

    async def snapshot(self, ref: str) -> SnapshotInfo:
        """Record the workspace as it is now under `ref` (`phase_ref`, `attempt_ref`). The
        sandbox stays frozen until the copy has ended, even if the caller is cancelled."""
        if self._sandbox is None and self._creating:
            raise MpilotError("a container that nobody can freeze may be using the workspace")
        rules = await in_thread(self._rules)
        workspace = self._host_view(self._sandbox)
        frozen = contextlib.nullcontext() if self._sandbox is None else self._sandbox.frozen()
        async with frozen:
            return await in_thread(lambda: self.mirror.snapshot(ref, workspace, rules))

    def _rules(self) -> ArtifactRules:
        return self.mirror.artifact_rules(artifact_dirs(self.base_tree.paths()))

    # -- the environment

    async def detect(self, req: RunRequest, env: EnvProfile | None = None) -> EnvDetection:
        """The environment of the base commit. With `env`, the profile the run recorded: what
        the profile leaves out is found again in the same commit, and the profile stays."""
        tree, config = self.base_tree, self.host.config.detect.to_overrides()

        def image_ref(tag: str) -> str:
            return self.host.image_ref(tag) if env is None else env.image_digest

        found = await in_thread(
            lambda: detect_env(
                tree,
                image_ref=image_ref,
                ecosystem=None if env is None else env.language,
                user=DetectOverrides(test_cmd=req.test_cmd),
                config=config,
            )
        )
        return found if env is None else replace(found, profile=env)

    # -- the sandbox

    async def sandbox(self, env: EnvProfile) -> tuple[Sandbox, HostWorkspace]:
        """The run's sandbox, started on first use, and the host's view of its workspace."""
        if self._sandbox is None:
            limits = self.host.config.sandbox
            self._creating = True
            self._sandbox = await self.host.sandboxes.create(
                SandboxSpec(
                    run_id=self.run_id,
                    image=env.image_digest,
                    limits=ResourceLimits(
                        cpus=limits.cpus,
                        memory_gb=limits.memory_gb,
                        disk_gb=limits.disk_gb,
                        pids=limits.pids,
                    ),
                    workspace_host_path=self.workspace,
                    cache_key=run_cache_key(self.run_id, env),
                )
            )
        return self._sandbox, self._host_view(self._sandbox)

    def _host_view(self, sandbox: Sandbox | None) -> HostWorkspace:
        cap = self.host.config.sandbox.disk_gb * GIB
        return HostWorkspace(self.workspace, sandbox=sandbox, max_tree_bytes=cap)
