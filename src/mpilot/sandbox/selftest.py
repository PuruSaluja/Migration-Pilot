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
import errno
import fcntl
import ipaddress
import json
import socket
import struct
import sys
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Final

import docker

from mpilot.config import SandboxSettings
from mpilot.core.errors import SandboxDestroyedError
from mpilot.core.types import RunId, new_run_id
from mpilot.sandbox.base import ContainerRuntime, ExecResult, ResourceLimits, SandboxSpec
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
_CAPABILITY_SETS: Final = ("CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb")
#: What a connect attempt says when something answered it.
_ANSWERED: Final = frozenset({"connected", "ECONNREFUSED", "ECONNRESET"})
_TIMEOUT_S: Final = 90
_SIOCGIFADDR: Final = 0x8915  # Linux: an interface's IPv4 address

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
out["caps"] = {k: v.strip() for k, v in status.items() if k.startswith("Cap")}
out["no_new_privs"] = status.get("NoNewPrivs", "").strip() or None
out["interfaces"] = sorted(name for _, name in socket.if_nameindex())
try:  # [destination, gateway] of each IPv4 route, as the kernel writes them (hex)
    with open("/proc/net/route") as f:
        out["routes"] = [line.split()[1:3] for line in f.read().splitlines()[1:] if line.split()]
except OSError:
    out["routes"] = None
try:  # interfaces, besides loopback, with an IPv6 address
    with open("/proc/net/if_inet6") as f:
        out["ipv6"] = sorted({line.split()[-1] for line in f if line.split()} - {"lo"})
except FileNotFoundError:
    out["ipv6"] = []  # no IPv6 here
except OSError:
    out["ipv6"] = None
try:  # IPv6 routes that are not to this container itself
    with open("/proc/net/ipv6_route") as f:
        rows = [line.split() for line in f if line.split()]
    out["routes6"] = [r[0] + "/" + r[1] for r in rows if r[-1] != "lo" and r[1] == "00"]
except FileNotFoundError:
    out["routes6"] = []  # no IPv6 here
except OSError:
    out["routes6"] = None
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


def _is_zero(value: Any) -> bool:
    return isinstance(value, str) and value != "" and set(value) == {"0"}


def _not_reached(seen: Mapping[str, Any], host: str, port: int) -> Iterable[str]:
    outcome = (seen.get("tcp") or {}).get(f"{host}:{port}")
    if outcome is None:
        yield f"{host}:{port} was not tried"
    elif outcome in _ANSWERED:
        yield f"reached {host}:{port} ({outcome})"


def _only_on_link(seen: Mapping[str, Any]) -> Iterable[str]:
    """No default route, no gateway and no IPv6. A connection that merely times out is not proof: a
    firewall dropping packets looks the same, and would stop being there one day."""
    routes = seen.get("routes")
    if not isinstance(routes, list) or not routes:
        yield "the routing table could not be read"
        return
    for route in routes:
        destination, gateway = (int(str(part), 16) for part in route)
        if destination == 0:
            yield "there is a default route"
        elif gateway != 0:
            yield f"there is a route through a gateway ({route[1]})"
    # gVisor shows an empty IPv6 routing table even when there is a default route, so the
    # addresses count too: without one, no IPv6 route is of any use.
    for key, what in (("routes6", "a default IPv6 route"), ("ipv6", "an IPv6 address")):
        found = seen.get(key)
        if not isinstance(found, list):
            yield f"whether there is {what} could not be read"
        elif found:
            yield f"there is {what} ({', '.join(map(str, found))})"


def judge_work(seen: Mapping[str, Any], *, platform: str) -> list[CheckResult]:
    """The work container, from what its probe reported."""
    network = list(_no_dns(seen)) + list(_not_reached(seen, _OUTSIDE_HOST, 443))
    interfaces = seen.get("interfaces")
    if interfaces != ["lo"]:
        network.append(f"network interfaces are {interfaces}, not only loopback")
    hardened = []
    if not isinstance(seen.get("uid"), int) or seen.get("uid") == 0:
        hardened.append(f"runs as uid {seen.get('uid')}")
    # All five sets: a non-root process has no effective ones even when nothing was dropped.
    caps = seen.get("caps") or {}
    held = [f"{k} {caps.get(k)}" for k in _CAPABILITY_SETS if not _is_zero(caps.get(k))]
    if held:
        hardened.append(f"capabilities not dropped: {', '.join(held)}")
    if seen.get("no_new_privs") != "1":
        hardened.append("new privileges are not forbidden")
    if seen.get("write") != "EROFS":  # any other error says nothing about the mount
        hardened.append(f"the root filesystem is not read-only (a write: {seen.get('write')})")
    return [
        _gvisor(WORK_GVISOR, seen, platform),
        _judged(WORK_NETWORK, network, "loopback only, no DNS, no route"),
        _judged(WORK_HARDENED, hardened, "non-root, no capabilities, read-only root"),
    ]


def judge_install(
    seen: Mapping[str, Any],
    *,
    platform: str,
    host: Sequence[str],
    denials: Sequence[str],
    bridge: Sequence[str],
) -> list[CheckResult]:
    """The install container. `host` is every address the host might answer on, `denials` the
    reasons the proxy logged while the probe ran, `bridge` the addresses the host holds on the
    run's network (none, when its gateway is isolated)."""
    route = list(_no_dns(seen)) + list(_not_reached(seen, _OUTSIDE_HOST, 443))
    route += _only_on_link(seen)
    containers = set(seen.get("containers") or ())
    host = [a for a in host if a not in containers]  # a container there is not the host
    reached = [] if host else ["no host address to try"]
    # Seen from the host, so a firewall on it cannot hide this. The kernel may give a bridge
    # an IPv6 link-local address by itself, which is of use only to a member with IPv6.
    linked = [a for a in bridge if ipaddress.ip_address(a).is_link_local and ":" in a]
    if on_it := [a for a in bridge if a not in linked]:
        reached.append(f"the host is on the run network ({', '.join(on_it)})")
    if linked and seen.get("ipv6") != []:
        reached.append(f"the container may have IPv6, and the host has {', '.join(linked)}")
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
        _judged(INSTALL_HOST, reached, f"not on its network; nothing answers on {', '.join(host)}"),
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


def _interface_addresses(name: str) -> list[str]:
    """The addresses this host holds on interface `name` (Linux). Raises when there is no such
    interface: not finding it is not the same as finding it without an address."""
    socket.if_nametoindex(name)
    found = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            request = struct.pack("256s", name.encode()[:15])
            answer = fcntl.ioctl(probe.fileno(), _SIOCGIFADDR, request)
            found.append(socket.inet_ntoa(answer[20:24]))
        except OSError as exc:
            if exc.errno != errno.EADDRNOTAVAIL:
                raise
    with contextlib.suppress(FileNotFoundError):  # no IPv6 on this host
        for line in Path("/proc/net/if_inet6").read_text().splitlines():
            address, *_, interface = line.split()
            if interface == name:
                found.append(str(ipaddress.IPv6Address(int(address, 16))))
    return found


def _host_on_run_network(client: docker.DockerClient, run_id: RunId, platform: str) -> list[str]:
    """The addresses the host holds on the run's network. Only Linux shares its interfaces with
    the engine; elsewhere the probe's own attempts are all there is."""
    if platform != "linux":
        return []
    network = _run_network(client, run_id)
    options = network.attrs.get("Options") or {}
    bridge = options.get("com.docker.network.bridge.name") or f"br-{str(network.id)[:12]}"
    return _interface_addresses(bridge)


def _run_network(client: docker.DockerClient, run_id: RunId) -> Any:
    networks = client.networks.list(filters={"label": f"{LABEL_RUN}={run_id}"})
    if len(networks) != 1:
        raise RuntimeError(f"expected one run network, found {len(networks)}")
    networks[0].reload()
    return networks[0]


def _run_gateway(client: docker.DockerClient, run_id: RunId) -> str:
    """The first address of the run's internal network, where Docker puts the host unless the
    gateway is isolated. (When isolated, nothing answers there, or a container does.)"""
    for network in [_run_network(client, run_id)]:
        for config in network.attrs.get("IPAM", {}).get("Config") or []:
            subnet = ipaddress.ip_network(config["Subnet"])
            if subnet.version == 4:
                return str(subnet.network_address + 1)
    raise RuntimeError("the run network has no IPv4 subnet")


async def _fetch(box: DockerSandbox, argv: Sequence[str]) -> ExecResult:
    hosts = frozenset(SandboxSettings().egress_allowlist)
    return (await box.fetch(argv, files={}, hosts=hosts, timeout_s=_TIMEOUT_S)).result


async def _probe(box: DockerSandbox, ask: Mapping[str, Any], *, install: bool = False) -> Any:
    argv = ["python", "-c", PROBE, json.dumps(ask)]
    result = await (_fetch(box, argv) if install else box.exec(argv, timeout_s=_TIMEOUT_S))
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
        return judge_work(await _probe(box, ask), platform=platform)
    except Exception as exc:  # fail closed: whatever went wrong, nothing here was shown
        return _failed((WORK_GVISOR, WORK_NETWORK, WORK_HARDENED), exc)


async def _check_install(
    client: docker.DockerClient, box: DockerSandbox, run_id: RunId, platform: str
) -> list[CheckResult]:
    try:
        # the first command makes the run network, whose gateway is then known
        await _probe(box, {}, install=True)
        gateway = await asyncio.to_thread(_run_gateway, client, run_id)
        bridge = await asyncio.to_thread(_host_on_run_network, client, run_id, platform)
        host = [gateway, *await asyncio.to_thread(_outside_addresses, client)]
        ask = {
            "dns": [_LOOKUP],
            "tcp": [[_OUTSIDE_HOST, 443], *([a, p] for a in host for p in _HOST_PORTS)],
            "connect": list(_UNLISTED),
        }
        seen = await _probe(box, ask, install=True)
        record = box.last_egress
        denials = [str(d.reason) for d in record.denials] if record is not None else []
        return judge_install(seen, platform=platform, host=host, denials=denials, bridge=bridge)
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
        installs.append(asyncio.ensure_future(_fetch(box, argv)))

    try:
        install(["sleep", "30"])
        working = [label, f"{LABEL_ROLE}={ROLE_INSTALL}"]
        ran = False
        for _ in range(600):
            ran = bool(client.containers.list(filters={"label": working}))
            if ran or installs[0].done():
                break
            await asyncio.sleep(0.02)
        if not ran:
            problems.append("no install was seen running, so destroying during one was not tried")
        install(["true"])
        await asyncio.sleep(0.3)  # past the entry checks, waiting for the first
        await box.destroy()
        _, late = await asyncio.gather(*installs, return_exceptions=True)
        if not isinstance(late, SandboxDestroyedError):  # any other error may follow a run
            problems.append(f"an install queued before destroy was not refused ({late!r})"[:300])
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
        box: DockerSandbox | None = None
        try:
            try:
                made = await driver.create(spec)
                if not isinstance(made, DockerSandbox):  # pragma: no cover - it makes these
                    raise TypeError("not a Docker sandbox")
                box = made
            except Exception as exc:
                results += _failed(inside, exc)
            else:
                results += await _check_work(box, platform)
                results += await _check_install(client, box, spec.run_id, platform)
                results.append(await _check_teardown(client, box, spec.run_id))
        finally:  # also when the create itself was interrupted
            if box is not None:
                with contextlib.suppress(Exception):
                    await box.destroy()
            with contextlib.suppress(Exception):
                await driver.reap(spec.run_id)
    results.append(CheckResult(LOCKDOWN, Status.SKIP, "not checked yet: arrives in Phase 4"))
    return results
