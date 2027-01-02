"""P3-07 (FR-8) with the real npm in the real sandbox: the old versions are installed and locked,
then bumped. The packages come from a stand-in registry inside the fetch container."""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from docker_helpers import Runner, client, run, run_id  # noqa: F401
from test_fetch_docker import (
    REGISTRY,
    URL,
    archive,
    blobs,
    box,  # noqa: F401
    in_cache,
    npm_install,
    workspace,  # noqa: F401
)
from test_install_docker import refs  # noqa: F401

from mpilot.core.types import FailureCategory
from mpilot.detect.env import detect_env
from mpilot.models.domain import Ecosystem, MigrationKind, MigrationSpec, PackageChange
from mpilot.sandbox.driver import DockerSandbox
from mpilot.sandbox.workspace import HostWorkspace
from mpilot.testing.infra_doubles import BlobTree
from mpilot.verify import fetch_node
from mpilot.verify.bump import BumpError, BumpResult, bump
from mpilot.verify.fetch_node import _NPM

pytestmark = pytest.mark.docker

VERSIONS = ("17.0.0", "18.0.0", "18.2.0", "18.3.0")


def manifests() -> dict[str, list[dict[str, Any]]]:
    """Every version of each package of the stand-in registry."""
    return {
        "react": [{"version": v} for v in VERSIONS],
        "react-dom": [{"version": v, "peerDependencies": {"react": f"^{v}"}} for v in VERSIONS],
        "@types/react": [{"version": v} for v in VERSIONS],
        "widget": [{"version": "1.0.0", "peerDependencies": {"react": "^17.0.0"}}],
    }


def answers(url: str = URL) -> str:
    found: dict[str, tuple[str, bytes]] = {}
    for name, versions in manifests().items():
        about: dict[str, Any] = {"name": name, "versions": {}, "time": {}}
        for fields in versions:
            version, manifest = fields["version"], {"name": name, **fields}
            data = archive({"package.json": json.dumps(manifest).encode()})
            path = f"/{name}/-/{name.rpartition('/')[2]}-{version}.tgz"
            found[path] = ("application/octet-stream", data)
            digest = base64.b64encode(hashlib.sha512(data).digest()).decode()
            shasum = hashlib.sha1(data, usedforsecurity=False).hexdigest()
            dist = {"tarball": url + path, "integrity": f"sha512-{digest}", "shasum": shasum}
            about["versions"][version] = {**manifest, "dist": dist}
            about["time"][version] = "2020-01-01T00:00:00.000Z"
        about["dist-tags"] = {"latest": versions[-1]["version"]}
        for slash in ("%2f", "%2F"):  # pnpm writes the second
            path = f"/{name.replace('/', slash)}"
            found[path] = ("application/json", json.dumps(about).encode())
    return json.dumps(
        {
            path: {"type": kind, "body": base64.b64encode(body).decode()}
            for path, (kind, body) in found.items()
        }
    )


@pytest.fixture(autouse=True)
def stand_in(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = ("/usr/local/bin/node", "-e", REGISTRY, "--", answers())
    monkeypatch.setattr(fetch_node, "_NPM", (*registry, *_NPM))


def package(**fields: Any) -> bytes:
    return json.dumps({"name": "repo", "version": "1.0.0", **fields}, indent=2).encode()


def installed(root: Path, name: str) -> str:
    version = json.loads((root / "node_modules" / name / "package.json").read_text())["version"]
    assert isinstance(version, str)
    return version


def locked_and_bumped(
    sandbox: DockerSandbox,
    root: Path,
    files: Mapping[str, bytes],
    to: str,
    runner: Runner,
) -> BumpResult:
    """Install `files`, which writes the lockfile, then bump react to `to`."""
    repo = {**files, ".npmrc": f"registry={URL}/\n".encode()}
    first = npm_install(sandbox, root, repo, runner)
    assert first.exit_code == 0, first.stderr_tail
    repo["package-lock.json"] = (root / "package-lock.json").read_bytes()
    tree = BlobTree("0" * 40, blobs(repo))
    detection = detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}")
    host = HostWorkspace(root, sandbox=sandbox)
    spec = MigrationSpec(
        kind=MigrationKind.BUMP,
        ecosystem=Ecosystem.NODE,
        packages=[PackageChange(name="react", to_version=to)],
        goal_text="upgrade react",
        assumptions=[],
    )

    async def record() -> BlobTree:
        now = {p: (root / p).read_bytes() for p in repo}
        return BlobTree("1" * 40, blobs(now))

    return runner(bump(sandbox, host, detection, tree, spec, record=record))


REPO = {
    "package.json": package(
        private=True,
        scripts={"test": "true"},
        workspaces=["packages/*"],
        dependencies={"react": "^17.0.0", "react-dom": "^17.0.0"},
        devDependencies={"@types/react": "^17.0.0"},
    ),
    "packages/a/package.json": json.dumps(
        {"name": "a", "version": "1.0.0", "dependencies": {"react": "^17.0.0"}}
    ).encode(),
}


def test_the_family_moves_and_the_lockfile_with_it(
    box: DockerSandbox,  # noqa: F811
    workspace: Path,  # noqa: F811
    run: Runner,  # noqa: F811
) -> None:
    done = locked_and_bumped(box, workspace, REPO, "18", run)
    assert installed(workspace, "react") == installed(workspace, "react-dom") == "18.3.0"
    assert installed(workspace, "@types/react") == "18.3.0"
    assert len(done.changes) == 4
    root = json.loads((workspace / "package.json").read_text())
    assert root["dependencies"] == {"react": "^18", "react-dom": "^18"}
    lock = json.loads((workspace / "package-lock.json").read_text())
    assert lock["packages"]["node_modules/react"]["version"] == "18.3.0"
    assert lock["packages"][""]["dependencies"]["react"] == "^18"
    assert not list(workspace.glob(".mpilot-ls*"))
    assert in_cache(box) == ""


def test_a_narrow_target_gets_exactly_what_it_asks_for(
    box: DockerSandbox,  # noqa: F811
    workspace: Path,  # noqa: F811
    run: Runner,  # noqa: F811
) -> None:
    done = locked_and_bumped(box, workspace, REPO, "18.2", run)
    assert installed(workspace, "react") == installed(workspace, "react-dom") == "18.2.0"
    assert any(change.startswith("react ^17.0.0 -> 18.2 ") for change in done.changes)


def test_a_peer_conflict_is_a_diagnostic(
    box: DockerSandbox,  # noqa: F811
    workspace: Path,  # noqa: F811
    run: Runner,  # noqa: F811
) -> None:
    files = {
        "package.json": package(
            scripts={"test": "true"},
            dependencies={"react": "^17.0.0", "widget": "^1.0.0"},
        )
    }
    with pytest.raises(BumpError, match="ERESOLVE") as raised:
        locked_and_bumped(box, workspace, files, "18", run)
    assert raised.value.category is FailureCategory.TRANSITIVE_INCOMPAT
    assert "widget" in str(raised.value)
