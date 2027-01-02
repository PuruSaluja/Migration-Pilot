"""P3-08 (FR-8): the bump of `test_bump_docker.py` with the real pnpm and yarn, classic and berry.
The packages come from the same stand-in registry."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from functools import partial
from pathlib import Path
from typing import Any

import docker
import pytest
from docker_helpers import Runner, client, make_spec, run, run_id  # noqa: F401
from test_bump_docker import REPO, answers, package
from test_fetch_docker import REGISTRY, URL, blobs, box, in_cache, workspace  # noqa: F401
from test_fetch_yarn_docker import said, with_stub
from test_install_docker import driver_for, refs  # noqa: F401

from mpilot.core.types import FailureCategory, RunId
from mpilot.detect.env import detect_env
from mpilot.models.artifacts import ArtifactRules
from mpilot.models.domain import Ecosystem, MigrationKind, MigrationSpec, PackageChange
from mpilot.sandbox.cache import cache_key
from mpilot.sandbox.driver import DockerSandbox
from mpilot.sandbox.network import system_resolve
from mpilot.sandbox.workspace import HostWorkspace
from mpilot.testing.infra_doubles import BlobTree
from mpilot.vcs.mirror import _yarn_patterns, artifact_dirs
from mpilot.verify import fetch_node, fetch_yarn
from mpilot.verify.bump import BumpError, BumpResult, bump
from mpilot.verify.fetch_node import _PNPM, _YARN
from mpilot.verify.install import install

pytestmark = pytest.mark.docker

Bump = Callable[..., BumpResult]
NPMRC = {".npmrc": f"registry={URL}/\n".encode()}
PNPM = {
    **REPO,
    **NPMRC,
    "pnpm-workspace.yaml": b"packages: ['packages/*']\n",
}
CLASSIC = {**REPO, ".yarnrc": f'registry "{URL}"\n'.encode(), "yarn.lock": b"# yarn lockfile v1\n"}
#: `widget` accepts only react 17.
CONFLICT = package(scripts={"test": "true"}, dependencies={"react": "^17.0.0", "widget": "^1.0.0"})
SAID = "peer conflict: widget 1.0.0 wants react ^17.0.0 and gets 18.3.0"


@pytest.fixture(autouse=True)
def stand_in(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    if request.node.get_closest_marker("network"):
        return
    registry = ("/usr/local/bin/node", "-e", REGISTRY, "--", answers())
    monkeypatch.setattr(fetch_node, "_PNPM", (*registry, *_PNPM))
    monkeypatch.setattr(fetch_node, "_YARN", (*registry, *_YARN))
    berry = ("/usr/local/bin/node", "-e", REGISTRY, "--", answers("https://registry.yarnpkg.com"))
    monkeypatch.setattr(fetch_yarn, "_FETCH", (*berry, "/usr/bin/env"))
    monkeypatch.setattr(fetch_yarn, "_YARN", with_stub())


def berry(
    client: docker.DockerClient,  # noqa: F811
    image: str,
    version: str,
    linker: str,
    files: Mapping[str, bytes] = REPO,
    **settings: Any,
) -> dict[str, bytes]:
    """`files` with a yarn of its own, which is that of the image."""
    program = f"/opt/yarn-berry/{version[0]}.js"
    yarn = client.containers.run(image, ["cat", program], remove=True, network_disabled=True)
    path = f".yarn/releases/yarn-{version}.cjs"
    about = {"yarnPath": path, "nodeLinker": linker, **settings}
    return {**files, path: yarn, ".yarnrc.yml": json.dumps(about).encode(), "yarn.lock": b""}


def install_and_bump(
    sandbox: DockerSandbox,
    root: Path,
    runner: Runner,
    files: Mapping[str, bytes],
    lock: str,
    to: str = "18",
) -> BumpResult:
    """Install `files`, which writes the lockfile, then bump react."""

    def detected(tree: BlobTree) -> Any:
        return detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}")

    tree = BlobTree("0" * 40, blobs(files))
    HostWorkspace(root).replace_tree(tree.files)
    host = HostWorkspace(root, sandbox=sandbox)
    first = runner(install(sandbox, host, detected(tree), tree, update_lock=True))
    assert first.exit_code == 0, first.stdout_tail + first.stderr_tail
    repo = {**files, lock: (root / lock).read_bytes()}
    assert b"17.0." in repo[lock]
    tree = BlobTree("0" * 40, blobs(repo))
    spec = MigrationSpec(
        kind=MigrationKind.BUMP,
        ecosystem=Ecosystem.NODE,
        packages=[PackageChange(name="react", to_version=to)],
        goal_text="upgrade react",
        assumptions=[],
    )

    async def record() -> BlobTree:
        return BlobTree("1" * 40, blobs({p: (root / p).read_bytes() for p in repo}))

    done = runner(bump(sandbox, host, detected(tree), tree, spec, record=record))
    assert in_cache(sandbox) == ""
    assert not list(root.glob(".mpilot-ls*"))
    return done  # type: ignore[no-any-return]


@pytest.fixture
def bumped(
    box: DockerSandbox,  # noqa: F811
    workspace: Path,  # noqa: F811
    run: Runner,  # noqa: F811
) -> Bump:
    return partial(install_and_bump, box, workspace, run)


def walked(root: Path, tracked: frozenset[str]) -> frozenset[str]:
    """What a snapshot takes from the workspace of a repository with the files `tracked`."""
    ignored = tuple(("", pattern) for pattern in _yarn_patterns(tracked))
    rules = ArtifactRules(gitignore=ignored, fixed_dirs=artifact_dirs(tracked), tracked=tracked)
    return frozenset(HostWorkspace(root).walk_tree(rules).entries)


VERSION = "console.log(require('%s/package.json').version)"


def gets(
    sandbox: DockerSandbox, runner: Runner, name: str, folder: str = ".", node: str = "node"
) -> str:
    """What code in `folder` loads, asked independently of the bump."""
    command = f'cd {folder} && {node} -e "{VERSION % name}"'
    return said(sandbox, runner, "sh", "-c", command).strip()


@pytest.mark.parametrize(
    ("files", "lock"), [(PNPM, "pnpm-lock.yaml"), (CLASSIC, "yarn.lock")], ids=["pnpm", "yarn"]
)
@pytest.mark.parametrize(("to", "version"), [("18", "18.3.0"), ("18.2", "18.2.0")])
def test_the_family_moves_and_the_lockfile_with_it(
    box: DockerSandbox,  # noqa: F811
    workspace: Path,  # noqa: F811
    run: Runner,  # noqa: F811
    bumped: Bump,
    files: Mapping[str, bytes],
    lock: str,
    to: str,
    version: str,
) -> None:
    done = bumped(files, lock, to)
    for name in ("react", "react-dom"):
        assert gets(box, run, name) == version
    assert gets(box, run, "react", "packages/a") == version
    assert len(done.changes) == 4
    assert done.warnings == ()
    text = (workspace / lock).read_text()
    assert version in text
    assert "17.0.0" not in text


@pytest.mark.parametrize(
    ("box", "version", "linker"),
    [
        ("node:18", "2.4.2", "node-modules"),
        ("node:22", "3.8.7", "pnp"),
        ("node:22", "4.19.0", "node-modules"),
        ("node:22", "4.19.0", "pnpm"),
        ("node:22", "4.19.0", "pnp"),
    ],
    indirect=["box"],
)
def test_yarn_berry(
    box: DockerSandbox,  # noqa: F811
    client: docker.DockerClient,  # noqa: F811
    refs: dict[str, str],  # noqa: F811
    workspace: Path,  # noqa: F811
    run: Runner,  # noqa: F811
    bumped: Bump,
    version: str,
    linker: str,
) -> None:
    files = berry(client, refs["node:22"], version, linker)
    done = bumped(files, "yarn.lock", "18.2")
    for folder in (".", "packages/a"):
        assert gets(box, run, "react", folder, "yarn node") == "18.2.0"
    assert gets(box, run, "react-dom", ".", "yarn node") == "18.2.0"
    assert len(done.changes) == 4
    assert done.warnings == ()
    text = (workspace / "yarn.lock").read_text()
    assert '"react@npm:18.2.0"' in text
    assert "17.0.0" not in text

    # What yarn made besides is not for the commit, unless the repository commits its cache.
    ours = frozenset(blobs({**files, "yarn.lock": b""}))
    assert walked(workspace, ours) == ours
    zips = {p.name for p in (workspace / ".yarn" / "cache").glob("react-npm-*.zip")}
    if version[0] != "4":  # which has its cache outside the project
        [name] = zips
        assert name.startswith("react-npm-18.2.0-")  # yarn took the old one away
        old = ".yarn/cache/react-npm-17.0.0-x.zip"
        assert f".yarn/cache/{name}" in walked(workspace, ours | {old})


def test_catalogs(
    box: DockerSandbox,  # noqa: F811
    client: docker.DockerClient,  # noqa: F811
    refs: dict[str, str],  # noqa: F811
    workspace: Path,  # noqa: F811
    run: Runner,  # noqa: F811
    bumped: Bump,
) -> None:
    shared = {
        "package.json": package(
            scripts={"test": "true"},
            workspaces=["packages/*"],
            dependencies={"react": "catalog:", "react-dom": "catalog:ui"},
        ),
        "packages/a/package.json": json.dumps(
            {"name": "a", "version": "1.0.0", "dependencies": {"react": "catalog:"}}
        ).encode(),
    }
    table = {"catalog": {"react": "^17.0.0"}, "catalogs": {"ui": {"react-dom": "^17.0.0"}}}
    pnpm = (
        b"packages: ['packages/*']\ncatalog:\n  react: ^17.0.0  # ours\n"
        b"catalogs:\n  ui: {react-dom: ^17.0.0}\n"
    )
    done = bumped({**shared, **NPMRC, "pnpm-workspace.yaml": pnpm}, "pnpm-lock.yaml")
    assert gets(box, run, "react", "packages/a") == gets(box, run, "react-dom") == "18.3.0"
    now = (workspace / "pnpm-workspace.yaml").read_bytes()
    assert now == pnpm.replace(b"^17.0.0", b"^18")
    assert (workspace / "package.json").read_bytes() == shared["package.json"]
    assert done.changes == (
        "react ^17.0.0 -> ^18 (pnpm-workspace.yaml)",
        "react-dom ^17.0.0 -> ^18 (pnpm-workspace.yaml)",
    )

    bumped(berry(client, refs["node:22"], "4.19.0", "pnp", shared, **table), "yarn.lock")
    assert gets(box, run, "react", "packages/a", "yarn node") == "18.3.0"


@pytest.mark.parametrize("manager", ["pnpm", "yarn", "berry", "berry pnp"])
def test_a_peer_conflict_is_a_warning_where_the_install_goes_on(
    client: docker.DockerClient,  # noqa: F811
    refs: dict[str, str],  # noqa: F811
    bumped: Bump,
    manager: str,
) -> None:
    files = {"package.json": CONFLICT}
    if manager == "pnpm":
        done = bumped(
            {**files, **NPMRC, "pnpm-workspace.yaml": b"packages: []\n"}, "pnpm-lock.yaml"
        )
    elif manager == "yarn":
        done = bumped({**CLASSIC, **files, "packages/a/package.json": b"{}"}, "yarn.lock")
    else:
        linker = "pnp" if "pnp" in manager else "node-modules"
        done = bumped(berry(client, refs["node:22"], "4.19.0", linker, files), "yarn.lock")
    assert done.warnings == (SAID,)


def test_a_peer_conflict_ends_a_strict_pnpm(bumped: Bump) -> None:
    files = {
        "package.json": CONFLICT,
        ".npmrc": NPMRC[".npmrc"] + b"strict-peer-dependencies=true\n",
        "pnpm-workspace.yaml": b"packages: []\n",
    }
    with pytest.raises(BumpError, match="ERR_PNPM_PEER_DEP_ISSUES") as raised:
        bumped(files, "pnpm-lock.yaml")
    assert raised.value.category is FailureCategory.TRANSITIVE_INCOMPAT
    assert "widget" in str(raised.value)


@pytest.mark.network
@pytest.mark.parametrize("manager", ["pnpm", "yarn 1", "yarn 3.8.7", "yarn 4.12.0"])
def test_real_packages(
    client: docker.DockerClient,  # noqa: F811
    refs: dict[str, str],  # noqa: F811
    tmp_path: Path,
    run_id: RunId,  # noqa: F811
    workspace: Path,  # noqa: F811
    run: Runner,  # noqa: F811
    manager: str,
) -> None:
    """react 17 to 18 from npm, beside a react-redux that knows neither."""
    name, _, version = manager.partition(" ")
    fields = {"packageManager": f"yarn@{version}"} if "." in version else {}
    files = {
        "package.json": package(
            scripts={"test": "true"},
            dependencies={"react": "^17.0.2", "react-dom": "^17.0.2", "react-redux": "7.2.0"},
            devDependencies={"@types/react": "^17.0.0", "@testing-library/react": "^12.1.5"},
            **fields,
        )
    }
    files |= {
        "pnpm": {"pnpm-workspace.yaml": b"packages: []\n"},
        "yarn 1": {"yarn.lock": b"# yarn lockfile v1\n"},
    }.get(manager, {"yarn.lock": b"", ".yarnrc.yml": b"nodeLinker: pnp\n"})
    driver = driver_for(client, refs, tmp_path, resolve=system_resolve)
    key = cache_key("node", {"package.json": b"real bump"})
    sandbox = run(driver.create(make_spec(run_id, refs["node:22"], workspace, cache_key=key)))
    assert isinstance(sandbox, DockerSandbox)
    try:
        lock = "pnpm-lock.yaml" if name == "pnpm" else "yarn.lock"
        done = install_and_bump(sandbox, workspace, run, files, lock)
        program = "yarn node" if fields else "node"
        for package_name in ("react", "react-dom"):
            assert gets(sandbox, run, package_name, ".", program).startswith("18.")
        assert len(done.changes) == 3
        conflicts = [w for w in done.warnings if w.startswith("peer conflict")]
        for who in ("react-redux 7.2.0 wants react ", "@testing-library/react 12.1.5 wants react "):
            assert any(f"peer conflict: {who}" in c and "gets 18." in c for c in conflicts)
        assert all(" and gets 18." in c for c in conflicts)
    finally:
        run(sandbox.destroy())
