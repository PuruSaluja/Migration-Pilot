"""P2-16 (FR-4): the offline fixtures without Docker: what detection and the classifier see,
that nothing they install comes from a registry, and the dependency fetch script."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import re
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from fixture_repos import FIXTURES, REPOS, Fixture, materialize, vendored

from mpilot.detect.env import EnvDetection, detect_env
from mpilot.detect.local import open_local_tree
from mpilot.models.domain import Ecosystem
from mpilot.policy.test_scan import build_classifier

NAMES = sorted(FIXTURES)
NODE = [n for n in NAMES if FIXTURES[n].ecosystem is Ecosystem.NODE]
PYTHON = [n for n in NAMES if FIXTURES[n].ecosystem is Ecosystem.PYTHON]
SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "fetch-fixture-deps.py"


def detected(name: str) -> EnvDetection:
    return detect_env(open_local_tree(REPOS / name), image_ref=lambda tag: f"{tag}@test")


def test_there_is_one_directory_per_labelled_fixture() -> None:
    assert sorted(p.name for p in REPOS.iterdir() if p.is_dir() and p.name != ".deps") == NAMES


@pytest.mark.parametrize("name", PYTHON)
def test_python_fixtures_are_detected_as_pip_and_pytest(name: str) -> None:
    env = detected(name)
    assert env.profile.package_manager == "pip"
    assert env.profile.runtime_version == "3.12"
    assert env.profile.install_cmd == (
        "python -m venv .venv && .venv/bin/pip install -r requirements.txt"
    )
    assert env.profile.test_cmd == ".venv/bin/python -m pytest -q"
    assert env.junit("junit.xml") is not None
    assert env.profile.build_cmd is None
    wants_typecheck = name == "py-green"
    assert (env.profile.typecheck_cmd is not None) is wants_typecheck
    assert env.warnings == ()


@pytest.mark.parametrize("name", NODE)
def test_node_fixtures_are_detected_as_npm_and_jest(name: str) -> None:
    env = detected(name)
    assert env.profile.package_manager == "npm"
    assert env.profile.runtime_version == "22"
    assert env.profile.install_cmd == "npm ci"
    assert env.profile.test_cmd == "npm test"
    assert env.profile.build_cmd == "npm run build"
    junit = env.junit("junit.xml")
    assert junit is not None
    assert "jest-junit" in junit.cmd
    assert env.warnings == ()


@pytest.mark.parametrize("name", NAMES)
def test_the_classifier_finds_the_tests_and_has_nothing_to_stop_on(name: str) -> None:
    tree = open_local_tree(REPOS / name)
    build = build_classifier(tree, test_cmd=detected(name).profile.test_cmd)
    assert build.blocking == ()
    test_dir = "tests/" if name in PYTHON else "test/"
    found = {p for p in tree.paths() if build.classifier.is_test_file(p)}
    assert found
    assert all(p.startswith(test_dir) for p in found)


@pytest.mark.parametrize("name", NODE)
def test_every_npm_dependency_is_vendored_with_an_integrity_hash(name: str) -> None:
    lock = REPOS / name / "package-lock.json"
    entries = [e for key, e in json.loads(lock.read_text())["packages"].items() if key]
    assert len(vendored(lock)) > 100
    assert all(e["integrity"].startswith("sha512-") for e in entries)


@pytest.mark.parametrize("name", PYTHON)
def test_python_requirements_are_hash_pinned_and_use_no_index(name: str) -> None:
    lines = (REPOS / name / "requirements.txt").read_text().splitlines()
    assert lines[:2] == ["--no-index", "--find-links vendor"]
    assert all(re.fullmatch(r"\S+==\S+ --hash=sha256:[0-9a-f]{64}", line) for line in lines[2:])


@pytest.mark.parametrize("name", NAMES)
def test_materialize_fills_vendor_and_leaves_the_sources_alone(name: str, tmp_path: Path) -> None:
    fixture: Fixture = FIXTURES[name]
    repo = materialize(name, tmp_path / name)
    assert list((repo / "vendor").iterdir())
    assert not (REPOS / name / "vendor").exists()
    if fixture.ecosystem is Ecosystem.NODE:
        wanted = vendored(repo / "package-lock.json")
        assert sorted(p.name for p in (repo / "vendor").iterdir()) == wanted


def test_a_missing_dependency_says_how_to_fetch_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("fixture_repos.DEPS", tmp_path / "nowhere")
    for name in ("py-green", "node-green"):
        with pytest.raises(RuntimeError, match="fetch-fixture-deps"):
            materialize(name, tmp_path / name)


# ---------------------------------------------------------------- the fetch script


def script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("fetch_fixture_deps", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sri(data: bytes) -> str:
    return "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode()


def serve(files: dict[str, bytes], seen: list[str]) -> Callable[[str], bytes]:
    def get(url: str) -> bytes:
        seen.append(url)
        return files[url]

    return get


def lock(tmp_path: Path, entries: dict[str, Any]) -> Path:
    path = tmp_path / "package-lock.json"
    path.write_text(json.dumps({"packages": {"": {}, **entries}}))
    return path


def test_the_tarball_url_comes_from_the_name_and_version(tmp_path: Path) -> None:
    mod, seen = script(), []
    data = b"tarball"
    path = lock(
        tmp_path,
        {
            "node_modules/a/node_modules/@s/b": {
                "version": "1.2.3",
                "resolved": "file:vendor/s__b-1.2.3.tgz",
                "integrity": sri(data),
            }
        },
    )
    url = "https://registry.npmjs.org/@s/b/-/b-1.2.3.tgz"
    mod.fetch_npm(path, tmp_path / "out", serve({url: data}, seen))
    assert (tmp_path / "out" / "s__b-1.2.3.tgz").read_bytes() == data
    mod.fetch_npm(path, tmp_path / "out", serve({}, seen))  # already there: nothing fetched
    assert seen == [url]


def test_a_tarball_that_does_not_match_its_integrity_is_not_kept(tmp_path: Path) -> None:
    mod = script()
    entry = {"version": "1.0.0", "resolved": "file:vendor/x-1.0.0.tgz", "integrity": sri(b"real")}
    path = lock(tmp_path, {"node_modules/x": entry})
    url = "https://registry.npmjs.org/x/-/x-1.0.0.tgz"
    with pytest.raises(SystemExit, match="integrity"):
        mod.fetch_npm(path, tmp_path / "out", serve({url: b"tampered"}, []))
    assert not (tmp_path / "out" / "x-1.0.0.tgz").exists()


def test_a_wheel_is_picked_and_checked_by_its_hash(tmp_path: Path) -> None:
    mod, seen = script(), []
    wheel = b"wheel"
    digest = hashlib.sha256(wheel).hexdigest()
    reqs = tmp_path / "requirements.txt"
    reqs.write_text(f"--no-index\n--find-links vendor\nsix==1.0 --hash=sha256:{digest}\n")
    index = {
        "urls": [
            {"filename": "six-1.0.tar.gz", "url": "https://f/sdist", "digests": {"sha256": "0"}},
            {
                "filename": "six-1.0-py3-none-any.whl",
                "url": "https://f/whl",
                "digests": {"sha256": digest},
            },
        ]
    }
    files = {
        "https://pypi.org/pypi/six/1.0/json": json.dumps(index).encode(),
        "https://f/whl": wheel,
    }
    mod.fetch_wheels(reqs, tmp_path / "out", serve(files, seen))
    assert (tmp_path / "out" / "six-1.0-py3-none-any.whl").read_bytes() == wheel
    files["https://f/whl"] = b"tampered"
    with pytest.raises(SystemExit, match="sha256"):
        mod.fetch_wheels(reqs, tmp_path / "other", serve(files, seen))
    assert not list((tmp_path / "other").glob("*"))


def test_vendoring_a_lockfile_points_every_entry_at_a_local_tarball(tmp_path: Path) -> None:
    mod = script()
    entry = {
        "version": "2.0.0",
        "resolved": "https://registry.npmjs.org/@s/y/-/y-2.0.0.tgz",
        "integrity": sri(b"y"),
    }
    path = lock(tmp_path, {"node_modules/@s/y": entry})
    mod.vendor_lock(path)
    assert vendored(path) == ["s__y-2.0.0.tgz"]
