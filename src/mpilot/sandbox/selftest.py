"""`mpilot selftest`, the sandbox part (P2-19, SPEC §13.1, §9.3).

It judges what containers can actually do, never what Docker was asked for: a real sandbox is
started and a probe runs inside its work container and inside an install container. A check
passes only on an observation that says so; anything missing, or any error, is a failure.

Checked: the engine, gVisor (registered, and really what both containers run on), the `runs/`
filesystem, the egress network, the work container's missing network and hardening, the install
container's missing route and missing host, the proxy's denials, and that destroying the sandbox
(also with a second install queued behind a first) leaves nothing and refuses the queued one.
The runtime lockdown (§8.1) is Phase 4 (P4-10) and is reported as not checked.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import sys
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Final

import docker

from mpilot.config import SandboxSettings
from mpilot.core.types import NetworkMode, RunId, new_run_id
from mpilot.sandbox.base import ContainerRuntime, ResourceLimits, SandboxSpec
from mpilot.sandbox.cache import cache_key
from mpilot.sandbox.disk import check_runs_filesystem
from mpilot.sandbox.driver import DockerDriver, DockerSandbox
from mpilot.sandbox.labels import LABEL_ROLE, LABEL_RUN, ROLE_INSTALL
from mpilot.sandbox.network import (
    EGRESS_NETWORK,
    EgressProxyManager,
    EgressSetup,
    Resolve,
    require_isolated_gateway_support,
    system_resolve,
)

ENGINE: Final = "docker engine"
RUNTIME: Final = "gVisor runtime"
RUNS: Final = "runs/ filesystem"
EGRESS_NET: Final = "egress network"
WORK_GVISOR: Final = "work container runs on gVisor"
WORK_NETWORK: Final = "work container has no network"
WORK_HARDENED: Final = "work container is hardened"
INSTALL_GVISOR: Final = "install container runs on gVisor"
INSTALL_ROUTE: Final = "install container has no route out"
INSTALL_HOST: Final = "install container cannot reach the host"
PROXY_DENIES: Final = "egress proxy denies unlisted hosts"
TEARDOWN: Final = "destroy leaves nothing behind"
LOCKDOWN: Final = "agent runtime lockdown"

_OUTSIDE_HOST: Final = "1.1.1.1"
_LOOKUP: Final = "registry.npmjs.org"  # allowlisted, and still not resolvable in a container
_UNLISTED: Final = ("example.com:443", f"{_OUTSIDE_HOST}:443")
_HOST_PORTS: Final = (22, 53, 443, 2375)
#: What a connect attempt says when something answered it.
_ANSWERED: Final = frozenset({"connected", "ECONNREFUSED", "ECONNRESET"})
_TIMEOUT_S: Final = 90

#: Runs inside a container: reports what it sees. Argument: JSON with `tcp`, `dns`, `connect`.
PROBE = r"""
import errno, json, os, socket, subprocess, sys
ask = json.loads(sys.argv[1])
out = {"release": os.uname().release, "uid": os.getuid()}
def told(exc):
    return "timeout" if isinstance(exc, socket.timeout) else (
        errno.errorcode.get(exc.errno) if exc.errno in errno.errorcode else type(exc).__name__)
try:
    ran = subprocess.run(["dmesg"], capture_output=True, text=True, timeout=10)
    out["dmesg"] = ran.stdout[:400]
except (OSError, subprocess.SubprocessError):
    out["dmesg"] = ""
status = dict(l.split(":", 1) for l in open("/proc/self/status") if ":" in l)
out["cap_eff"] = status.get("CapEff", "").strip() or None
out["no_new_privs"] = status.get("NoNewPrivs", "").strip() or None
out["interfaces"] = sorted(name for _, name in socket.if_nameindex())
try:
    with open("/var/tmp/mpilot-selftest", "w") as f:
        f.write("x")
    out["write"] = "ok"
except OSError as exc:
    out["write"] = told(exc)
out["dns"] = {}
for host in ask.get("dns", []):
    try:
        out["dns"][host] = "ok " + socket.getaddrinfo(host, 443)[0][4][0]
    except OSError as exc:
        out["dns"][host] = type(exc).__name__
out["tcp"] = {}
for host, port in ask.get("tcp", []):
    try:
        socket.create_connection((host, port), timeout=2).close()
        out["tcp"]["%s:%d" % (host, port)] = "connected"
    except OSError as exc:
        out["tcp"]["%s:%d" % (host, port)] = told(exc)
out["containers"] = []
try:  # this container's address and the proxy's: neither is the host
    proxy = os.environ["HTTPS_PROXY"].split("//", 1)[1].rsplit(":", 1)[0]
    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp.connect((proxy, 9))
    out["containers"] = [udp.getsockname()[0], proxy]
except (OSError, KeyError, IndexError):
    pass
out["proxy"] = {}
for target in ask.get("connect", []):
    try:
        host, port = os.environ["HTTPS_PROXY"].split("//", 1)[1].rsplit(":", 1)
        sock = socket.create_connection((host, int(port)), timeout=10)
        sock.sendall(("CONNECT %s HTTP/1.1\r\n\r\n" % target).encode())
        out["proxy"][target] = sock.makefile("rb").readline().decode().strip()
    except (OSError, KeyError, ValueError) as exc:
        out["proxy"][target] = "%s: %s" % (type(exc).__name__, exc)
print(json.dumps(out))
"""


class Status(StrEnum):
    PASS = "pass"  # noqa: S105  (a check result, not a password)
    FAIL = "fail"
    WARN = "warn"
    SKIP = "skip"


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: Status
    detail: str = ""


def passed(results: Sequence[CheckResult]) -> bool:
    """No check failed (and there were checks at all)."""
    return bool(results) and all(r.status is not Status.FAIL for r in results)


def _judged(name: str, problems: Iterable[str], ok: str) -> CheckResult:
    found = list(problems)
    if found:
        return CheckResult(name, Status.FAIL, "; ".join(found))
    return CheckResult(name, Status.PASS, ok)


def _gvisor(name: str, seen: Mapping[str, Any], platform: str) -> CheckResult:
    release, dmesg = str(seen.get("release") or ""), str(seen.get("dmesg") or "")
    if "gvisor" in release.lower() or "gvisor" in dmesg.lower():
        return CheckResult(name, Status.PASS, f"kernel {release}")
    detail = f"the container sees kernel {release or 'unknown'!r}, not gVisor"
    if platform != "linux":  # NFR-10: gVisor is Linux-only
        return CheckResult(name, Status.WARN, f"{detail} (not available on {platform})")
    return CheckResult(name, Status.FAIL, detail)


def _no_dns(seen: Mapping[str, Any]) -> Iterable[str]:
    found = seen.get("dns") or {}
    if _LOOKUP not in found:
        yield "the DNS lookup was not tried"
    elif str(found[_LOOKUP]).startswith("ok"):
        yield f"DNS resolves {_LOOKUP} ({found[_LOOKUP]})"


def _not_reached(seen: Mapping[str, Any], host: str, port: int) -> Iterable[str]:
    outcome = (seen.get("tcp") or {}).get(f"{host}:{port}")
    if outcome is None:
        yield f"{host}:{port} was not tried"
    elif outcome in _ANSWERED:
        yield f"reached {host}:{port} ({outcome})"


def judge_work(seen: Mapping[str, Any], *, platform: str) -> list[CheckResult]:
    """The work container, from what its probe reported."""
    network = list(_no_dns(seen)) + list(_not_reached(seen, _OUTSIDE_HOST, 443))
    interfaces = seen.get("interfaces")
    if interfaces != ["lo"]:
        network.append(f"network interfaces are {interfaces}, not only loopback")
    hardened = []
    if not isinstance(seen.get("uid"), int) or seen.get("uid") == 0:
        hardened.append(f"runs as uid {seen.get('uid')}")
    cap_eff = seen.get("cap_eff")
    if not cap_eff or int(str(cap_eff), 16) != 0:
        hardened.append(f"effective capabilities {cap_eff}")
    if seen.get("no_new_privs") != "1":
        hardened.append("new privileges are not forbidden")
    if seen.get("write") in (None, "ok"):
        hardened.append("the root filesystem is writable")
    return [
        _gvisor(WORK_GVISOR, seen, platform),
        _judged(WORK_NETWORK, network, "loopback only, no DNS, no route"),
        _judged(WORK_HARDENED, hardened, "non-root, no capabilities, read-only root"),
    ]


def judge_install(
    seen: Mapping[str, Any], *, platform: str, host: Sequence[str], denials: Sequence[str]
) -> list[CheckResult]:
    """The install container. `host` is every address the host might answer on, `denials` the
    reasons the proxy logged while the probe ran."""
    route = list(_no_dns(seen)) + list(_not_reached(seen, _OUTSIDE_HOST, 443))
    containers = set(seen.get("containers") or ())
    host = [a for a in host if a not in containers]  # a container there is not the host
    reached = [] if host else ["no host address to try"]
    for address in host:
        for port in _HOST_PORTS:
            reached.extend(_not_reached(seen, address, port))
    answers = seen.get("proxy") or {}
    denied = [
        f"{target}: {answers.get(target, 'not tried')}"
        for target in _UNLISTED
        if " 403" not in str(answers.get(target, ""))
    ]
    if "host_not_allowlisted" not in denials:
        denied.append("the proxy logged no denial")
    return [
        _gvisor(INSTALL_GVISOR, seen, platform),
        _judged(INSTALL_ROUTE, route, "no DNS, no route but the proxy"),
        _judged(INSTALL_HOST, reached, f"nothing answers on {', '.join(host)}"),
        _judged(PROXY_DENIES, denied, "unlisted hosts get 403 and are logged"),
    ]


def _outside_addresses(client: docker.DockerClient) -> list[str]:
    """The addresses the host holds on Docker's own bridges: what a container that can reach
    the host would find it at, besides the run network's gateway."""
    out = []
    for name in ("bridge", EGRESS_NETWORK):
        with contextlib.suppress(docker.errors.DockerException):
            config = client.networks.get(name).attrs.get("IPAM", {}).get("Config") or []
            out += [str(c["Gateway"]).split("/")[0] for c in config if c.get("Gateway")]
    return list(dict.fromkeys(a for a in out if ":" not in a))


def _run_gateway(client: docker.DockerClient, run_id: RunId) -> str:
    """The first address of the run's internal network, where Docker puts the host unless the
    gateway is isolated. (When isolated, nothing answers there, or a container does.)"""
    for network in client.networks.list(filters={"label": f"{LABEL_RUN}={run_id}"}):
        network.reload()
        for config in network.attrs.get("IPAM", {}).get("Config") or []:
            subnet = ipaddress.ip_network(config["Subnet"])
            if subnet.version == 4:
                return str(subnet.network_address + 1)
    raise RuntimeError("the sandbox made no run network")


async def _probe(box: DockerSandbox, network: NetworkMode, ask: Mapping[str, Any]) -> Any:
    result = await box.exec(
        ["python", "-c", PROBE, json.dumps(ask)], network=network, timeout_s=_TIMEOUT_S
    )
    lines = result.stdout_tail.strip().splitlines()
    if result.exit_code != 0 or not lines:
        raise RuntimeError(
            f"the probe did not run (exit {result.exit_code}): {result.stderr_tail[-300:]}"
        )
    return json.loads(lines[-1])


def _failed(names: Sequence[str], exc: BaseException) -> list[CheckResult]:
    detail = f"{type(exc).__name__}: {exc}"[:500]
    return [CheckResult(name, Status.FAIL, detail) for name in names]


async def _check_work(box: DockerSandbox, platform: str) -> list[CheckResult]:
    ask = {"dns": [_LOOKUP], "tcp": [[_OUTSIDE_HOST, 443]]}
    try:
        return judge_work(await _probe(box, NetworkMode.NONE, ask), platform=platform)
    except Exception as exc:  # fail closed: whatever went wrong, nothing here was shown
        return _failed((WORK_GVISOR, WORK_NETWORK, WORK_HARDENED), exc)


async def _check_install(
    client: docker.DockerClient, box: DockerSandbox, run_id: RunId, platform: str
) -> list[CheckResult]:
    try:
        # the first command makes the run network, whose gateway is then known
        await _probe(box, NetworkMode.REGISTRY, {})
        gateway = await asyncio.to_thread(_run_gateway, client, run_id)
        host = [gateway, *await asyncio.to_thread(_outside_addresses, client)]
        ask = {
            "dns": [_LOOKUP],
            "tcp": [[_OUTSIDE_HOST, 443], *([a, p] for a in host for p in _HOST_PORTS)],
            "connect": list(_UNLISTED),
        }
        seen = await _probe(box, NetworkMode.REGISTRY, ask)
        record = box.last_egress
        denials = [str(d.reason) for d in record.denials] if record is not None else []
        return judge_install(seen, platform=platform, host=host, denials=denials)
    except Exception as exc:
        return _failed((INSTALL_GVISOR, INSTALL_ROUTE, INSTALL_HOST, PROXY_DENIES), exc)


async def _check_teardown(
    client: docker.DockerClient, box: DockerSandbox, run_id: RunId
) -> CheckResult:
    """Destroy the sandbox while one install runs and a second waits for it: the second must be
    refused, and nothing of the run may be left."""
    label = f"{LABEL_RUN}={run_id}"
    problems: list[str] = []
    installs: list[asyncio.Future[Any]] = []

    def install(argv: list[str]) -> None:
        running = box.exec(argv, network=NetworkMode.REGISTRY, timeout_s=_TIMEOUT_S)
        installs.append(asyncio.ensure_future(running))

    try:
        install(["sleep", "30"])
        working = [label, f"{LABEL_ROLE}={ROLE_INSTALL}"]
        for _ in range(600):
            if installs[0].done() or client.containers.list(filters={"label": working}):
                break
            await asyncio.sleep(0.02)
        install(["true"])
        await asyncio.sleep(0.3)  # past the entry checks, waiting for the first
        await box.destroy()
        _, late = await asyncio.gather(*installs, return_exceptions=True)
        if not isinstance(late, RuntimeError):
            problems.append("an install queued before destroy still ran")
        left = client.containers.list(all=True, filters={"label": label})
        networks = client.networks.list(filters={"label": label})
        if left or networks:
            names = [str(x.id)[:12] for x in [*left, *networks]]
            problems.append(f"left behind: {', '.join(names)}")
    except Exception as exc:
        problems.append(f"{type(exc).__name__}: {exc}"[:500])
    finally:  # nothing of the check keeps running, whatever failed
        for pending in installs:
            pending.cancel()
        await asyncio.gather(*installs, return_exceptions=True)
    return _judged(TEARDOWN, problems, "no container or network left; the queued install refused")


async def run_selftest(
    *,
    client: docker.DockerClient,
    python_image: str,
    proxy_image: str,
    settings: SandboxSettings,
    runs_dir: Path,
    runsc_name: str = "runsc",
    resolve: Resolve = system_resolve,
    platform: str = sys.platform,
) -> list[CheckResult]:
    """Every check, in order. The sandbox it starts is small, lives in a temporary directory
    under `runs_dir` when that exists, and is removed before this returns."""
    results: list[CheckResult] = []
    try:
        require_isolated_gateway_support(client)
        results.append(CheckResult(ENGINE, Status.PASS, str(client.version().get("Version"))))
    except Exception as exc:
        results += _failed((ENGINE,), exc)

    manager = EgressProxyManager(client, runsc_name=runsc_name, resolve=resolve)
    egress = EgressSetup(manager=manager, settings=settings, proxy_image=proxy_image)
    disk = check_runs_filesystem(runs_dir, disk_gb=settings.disk_gb)

    base = runs_dir if runs_dir.is_dir() else None
    with tempfile.TemporaryDirectory(prefix="selftest-", dir=base) as temp:
        workspace = Path(temp) / "workspace"
        workspace.mkdir()
        driver = DockerDriver(
            client, runsc_name=runsc_name, cache_root=Path(temp) / "cache", egress=egress
        )
        try:
            info = driver.detect_runtime()
            if info.runtime is ContainerRuntime.RUNSC:
                results.append(CheckResult(RUNTIME, Status.PASS, info.version or "registered"))
            else:
                status = Status.FAIL if platform == "linux" else Status.WARN
                results.append(CheckResult(RUNTIME, status, "; ".join(info.warnings)))
        except Exception as exc:
            results += _failed((RUNTIME,), exc)

        note = "; ".join([*disk.problems, *disk.warnings])
        status = Status.FAIL if disk.problems else Status.WARN if disk.warnings else Status.PASS
        results.append(CheckResult(RUNS, status, note or f"{disk.path} is its own filesystem"))
        try:
            results.append(CheckResult(EGRESS_NET, Status.PASS, manager.ensure_egress_network()))
        except Exception as exc:
            results += _failed((EGRESS_NET,), exc)

        spec = SandboxSpec(
            run_id=new_run_id(),
            image=python_image,
            limits=ResourceLimits(cpus=1, memory_gb=1, disk_gb=1, pids=128),
            workspace_host_path=workspace,
            cache_key=cache_key("python", {"requirements.txt": b""}),
        )
        inside = [WORK_GVISOR, WORK_NETWORK, WORK_HARDENED, INSTALL_GVISOR, INSTALL_ROUTE]
        inside += [INSTALL_HOST, PROXY_DENIES, TEARDOWN]
        try:
            box = await driver.create(spec)
            if not isinstance(box, DockerSandbox):  # pragma: no cover - the driver makes these
                raise TypeError("not a Docker sandbox")
        except Exception as exc:
            results += _failed(inside, exc)
        else:
            try:
                results += await _check_work(box, platform)
                results += await _check_install(client, box, spec.run_id, platform)
                results.append(await _check_teardown(client, box, spec.run_id))
            finally:
                with contextlib.suppress(Exception):
                    await box.destroy()
                with contextlib.suppress(Exception):
                    await driver.reap(spec.run_id)
    results.append(CheckResult(LOCKDOWN, Status.SKIP, "not checked yet: arrives in Phase 4"))
    return results
