"""The driver with everything real behind it (P3-05c). `mpilot run` (P3-16) and the API build
theirs here, so both check the same things."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import docker

from mpilot.config import Config, config_hash
from mpilot.core.clock import Clock, SystemClock
from mpilot.core.errors import ConfigError
from mpilot.knowledge.base import RegistryClient
from mpilot.knowledge.fetch import Fetcher
from mpilot.knowledge.registry import HttpRegistryClient
from mpilot.orchestrator.base import RunStore
from mpilot.orchestrator.bench import Host, RunBench
from mpilot.orchestrator.budget import RunBudget
from mpilot.orchestrator.handlers import HANDLERS
from mpilot.orchestrator.machine import RunDriver
from mpilot.sandbox.disk import RunsFilesystem, check_runs_filesystem
from mpilot.sandbox.driver import DockerDriver
from mpilot.sandbox.images import image_specs, resolve_image_ref
from mpilot.sandbox.network import EgressProxyManager, EgressSetup, Resolve, system_resolve


def require_runs_filesystem(
    runs_dir: Path,
    disk_gb: int,
    check: Callable[..., RunsFilesystem] = check_runs_filesystem,
) -> None:
    """§9.3: a run writes only where it cannot fill the host's disk."""
    found = check(runs_dir, disk_gb=disk_gb)
    if not found.ok:
        raise ConfigError("runs cannot be stored safely: " + "; ".join(found.problems))


def build_driver(
    config: Config,
    store: RunStore,
    client: docker.DockerClient,
    *,
    registry: RegistryClient | None = None,
    fetcher: Fetcher | None = None,
    clock: Clock | None = None,
    check_runs: Callable[..., RunsFilesystem] = check_runs_filesystem,
    resolve: Resolve = system_resolve,
    wait_for_approval: bool = True,
) -> RunDriver[RunBench]:
    """Raises `ImageError` when the proxy image is not built. `check_runs` and `resolve` are for
    tests, whose folders are not on a loopback image and whose installs need no registry."""
    clock = clock or SystemClock()
    runs_dir = config.paths.runs_dir.absolute()
    proxy = next(spec for spec in image_specs() if spec.key == "proxy:1")
    host = Host(
        config=config,
        runs_dir=runs_dir,
        sandboxes=DockerDriver(
            client,
            cache_root=runs_dir / "cache",
            egress=EgressSetup(
                manager=EgressProxyManager(client, resolve=resolve),
                settings=config.sandbox,
                proxy_image=resolve_image_ref(client, proxy.tag),
            ),
        ),
        image_ref=lambda tag: resolve_image_ref(client, tag),
        registry=registry or HttpRegistryClient(),
        preflight=lambda: require_runs_filesystem(runs_dir, config.sandbox.disk_gb, check_runs),
        fetcher=fetcher,
    )
    return RunDriver(
        store,
        HANDLERS,
        open_bench=lambda run: RunBench(host, run),
        budget_for=lambda run, state: RunBudget(run.budgets, state, clock),
        config_hash=config_hash(config),
        preflight=host.preflight,
        clock=clock,
        lease_ttl_s=config.driver.lease_ttl_s,
        wait_for_approval=wait_for_approval,
    )
