"""The version bump with npm, pnpm and yarn (SPEC FR-8): edit the manifests, install, check what
was resolved.

The ranges in `package.json`, the workspaces' too, are changed in place, so the rest of each
file stays as it was. Packages that release together with a named one move with it, if the
repository already has them; nothing is added. A range that stands in a catalog of pnpm or yarn
is changed there (`catalogs.py`). `npm ls` then says what was installed, or for pnpm and yarn
`installed.js`: their own commands differ with each version, and say less.

A peer conflict ends an npm install, and one with pnpm if the repository is strict about it.
Otherwise pnpm and yarn carry on, and so does the bump, with a warning for each.

A range keeps its `^` or `~`. If that lets the package manager pick a version the target does not
allow (a newer 18.3 for a target of `18.2`), the range becomes the target itself and the install
runs once more. `--force` and `--legacy-peer-deps` are never added (H8).

Manifests are repository content and so untrusted (H6). Only package names go into a command,
quoted, after `--`.
"""

from __future__ import annotations

import json
import re
import shlex
from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Final, NamedTuple

from mpilot.core.errors import InputError
from mpilot.core.types import FailureCategory
from mpilot.detect.env import EnvDetection
from mpilot.detect.node import NodeDetection
from mpilot.detect.semver import RangeSyntaxError, satisfies
from mpilot.models.domain import MigrationKind, MigrationSpec
from mpilot.policy.gate import TreeReader
from mpilot.sandbox.base import ExecResult, Sandbox, Workspace
from mpilot.verify import catalogs
from mpilot.verify.install import install
from mpilot.verify.sandbox_io import UnreadableError, free_name, put, sh, take

_SECTIONS: Final = ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies")
_PEER: Final = "peerDependencies"
_INSTALLED: Final = Path(__file__).with_name("installed.js").read_text(encoding="utf-8")
_MAX_LS_BYTES: Final = 20 * 1024 * 1024
_REASON_CHARS: Final = 2000
_NOTE_CHARS: Final = 300
#: How each of them says that versions do not go together.
_CONFLICTS: Final = ("ERESOLVE", "EOVERRIDE", "ERR_PNPM_PEER_DEP_ISSUES")


@dataclass(frozen=True)
class _Family:
    lockstep: tuple[str, ...]  # released together, under one version number
    majors: tuple[str, ...] = ()  # follow the major version only


_FAMILIES: Final = (
    _Family(
        ("react", "react-dom", "react-test-renderer", "react-is"),
        ("@types/react", "@types/react-dom", "@types/react-is", "@types/react-test-renderer"),
    ),
    _Family(("next", "eslint-config-next")),
    _Family(("vitest", "@vitest/coverage-v8", "@vitest/coverage-istanbul", "@vitest/ui")),
    _Family(
        ("jest",),
        ("jest-environment-jsdom", "jest-environment-node", "babel-jest", "@types/jest"),
    ),
)


class BumpError(Exception):
    """The bump cannot be done; the run escalates with `category`."""

    def __init__(self, category: FailureCategory, reason: str) -> None:
        super().__init__(reason)
        self.category = category


@dataclass(frozen=True)
class BumpResult:
    changes: tuple[str, ...]  # one line for each range that was changed
    warnings: tuple[str, ...]


class _Place(NamedTuple):
    """A manifest that lists a package."""

    manifest: str  # "package.json", "packages/a/package.json"
    owner: str | None  # the workspace's name in `npm ls`; None for the root
    peer: bool


@dataclass(frozen=True)
class _Edit:
    file: str  # a manifest, or the file with the catalogs
    section: str  # "dependencies", or for a catalog "catalog:<name>"
    name: str
    old: str
    new: str
    target: str
    places: tuple[_Place, ...]  # more than one only for a catalog
    #: A widened peer range: another range of the same manifest says what is installed.
    widened: bool = False


async def bump(
    sb: Sandbox,
    ws: Workspace,
    detection: EnvDetection,
    tree: TreeReader,
    spec: MigrationSpec,
    *,
    record: Callable[[], Awaitable[TreeReader]],
    allow_downloads: frozenset[str] = frozenset(),
) -> BumpResult:
    """Bump `ws`, whose manifests are those of `tree`, to what `spec` asks for.

    `record` gives a mirror commit of the workspace as it is now, for the install. The caller
    records the result, with the new lockfile, once this returns.

    `InputError` for a request that makes no sense for the repository, `BumpError` for versions
    that do not install together."""
    node = detection.node
    if node is None:
        raise ValueError(f"not a Node project: {detection.profile.package_manager}")
    if spec.kind is MigrationKind.DEPRECATION:
        return BumpResult((), ("no version is changed for a deprecation goal",))
    if spec.kind is MigrationKind.REPLACE:
        raise InputError("replacing one library with another is not supported yet")
    warnings: list[str] = []
    edits = _plan(node, tree, spec, warnings)
    for final in (False, True):
        await _write(sb, ws, tree, edits)
        result = await install(
            sb,
            ws,
            detection,
            await record(),
            update_lock=True,
            allow_downloads=allow_downloads,
        )
        if result.exit_code != 0:
            raise _not_installed(result)
        warnings += result.notes
        found = await _found(sb, ws, node, tree, edits)
        wrong = [
            (e, place, version)
            for e in edits
            if not e.widened
            for place in e.places
            if not meets(version := found.versions.get((place.manifest, e.name), ""), e.target)
            # Not every package manager installs what only a peer range asks for.
            and not (place.peer and not version and found.has(e.name))
        ]
        retry = {(e.file, e.section, e.name) for e, *_ in wrong if e.new != e.target}
        if not wrong or final or not retry:
            break
        edits = [
            replace(e, new=e.target) if (e.file, e.section, e.name) in retry else e for e in edits
        ]
    if wrong:
        said = "; ".join(
            f"{e.name} in {place.manifest} is {version or 'not installed'}, not {e.target}"
            for e, place, version in wrong
        )
        held = _held(tree, {e.name for e, *_ in wrong})
        raise BumpError(FailureCategory.TRANSITIVE_INCOMPAT, f"the bump did not take: {said}{held}")
    warnings += found.problems
    changes = tuple(f"{e.name} {e.old} -> {e.new} ({e.file})" for e in edits if e.new != e.old)
    return BumpResult(changes, tuple(dict.fromkeys(warnings)))


# --- versions ------------------------------------------------------------------------------------

_NUMBERS: Final = re.compile(r"\d+(?:\.\d+)*")
_FULL: Final = re.compile(r"v?(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)(?:\+[0-9A-Za-z.-]+)?")
_SIMPLE: Final = re.compile(r"(\^|~|=|)\s*v?(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)")


def meets(version: str, target: str) -> bool:
    """Whether `version` is what `target` asks for: that very version if the target names all of
    it, else a final release that starts with its numbers (`18.2.0` meets `18`)."""
    full = _FULL.fullmatch(version)
    if full is None:
        return False
    if _FULL.fullmatch(target):
        return full[1] == _FULL.sub(r"\1", target)
    wanted = target.split(".")
    return "-" not in full[1] and full[1].split(".")[: len(wanted)] == wanted


def _major(target: str) -> str:
    return target.split(".")[0]


def _range_for(old: str, target: str) -> str:
    """The range that replaces `old`."""
    text = old.strip()
    simple = _SIMPLE.fullmatch(text)
    if simple and meets(simple[2], target):
        return old  # already there, and a lower floor would be a loss
    if simple and simple[1] in ("", "="):
        return target  # a pin stays a pin (or, for a partial target, its releases)
    if text.startswith("~") and not re.search(r"\s|\|", text):
        return f"~{target}"
    return f"^{target}"


def _peer_range_for(old: str, target: str) -> str:
    """A peer range says what others may bring, so it gets wider, not different."""
    numbers = target.split("-")[0].split(".")
    probe = ".".join([*numbers, "0", "0"][:3])
    try:
        if satisfies(probe, old):
            return old
    except (RangeSyntaxError, ValueError):
        pass
    leading = (_NUMBERS.search(part) for part in old.split("||"))
    if any(m and m[0].split(".")[0] == _major(target) for m in leading):
        return old
    return f"{old} || ^{target}"


def _is_range(value: str) -> bool:
    """Not an alias, a file, a git repository or an address."""
    return ":" not in value and "/" not in value


# --- what to change ------------------------------------------------------------------------------


def _manifests(node: NodeDetection, tree: TreeReader) -> Iterator[tuple[str, str | None, Any]]:
    for directory in (None, *(w.dir for w in node.workspaces)):
        path = "package.json" if directory is None else f"{directory}/package.json"
        text = tree.read_text(path)
        try:
            data = json.loads(text) if text is not None else None
        except (ValueError, RecursionError):
            data = None
        if not isinstance(data, dict):
            continue
        owner = None
        if directory is not None:
            name = data.get("name")
            owner = name if isinstance(name, str) else directory.rsplit("/", 1)[-1]
        yield path, owner, data


def _declared(data: Mapping[str, Any]) -> Iterator[tuple[str, str, str]]:
    """(section, name, range) of everything a manifest lists."""
    for section in _SECTIONS:
        listed = data.get(section)
        if isinstance(listed, dict):
            for name, value in listed.items():
                if isinstance(value, str):
                    yield section, name, value


def _targets(spec: MigrationSpec) -> tuple[dict[str, str], dict[str, str]]:
    """What each named package goes to, and what those of its family go to."""
    named = {p.name: p.to_version for p in spec.packages}
    family: dict[str, str] = {}
    for group in _FAMILIES:
        target = next((named[n] for n in group.lockstep if n in named), None)
        if target is None:
            continue
        family.update({n: target for n in group.lockstep if n not in named})
        family.update({n: _major(target) for n in group.majors if n not in named})
    return named, family


def _catalog_file(node: NodeDetection) -> str | None:
    if node.package_manager.value == "pnpm":
        return "pnpm-workspace.yaml"
    return ".yarnrc.yml" if node.yarn_flavor == "berry" else None


def _held(tree: TreeReader, names: set[str]) -> str:
    """Which of `names` the root manifest holds at a version, whatever the ranges say."""
    try:
        data = json.loads(tree.read_text("package.json") or "")
    except (ValueError, RecursionError):
        return ""
    pnpm = data.get("pnpm")
    tables = {
        "resolutions": data.get("resolutions"),
        "overrides": data.get("overrides"),
        "pnpm.overrides": pnpm.get("overrides") if isinstance(pnpm, dict) else None,
    }
    held = [
        f"{field} in package.json names {key}"
        for field, table in tables.items()
        for key in (table if isinstance(table, dict) else ())
        if any(key in (n, f"**/{n}") or key.startswith(f"{n}@") for n in names)
    ]
    return f" ({'; '.join(held)})" if held else ""


def _plan(
    node: NodeDetection, tree: TreeReader, spec: MigrationSpec, warnings: list[str]
) -> list[_Edit]:
    named, family = _targets(spec)
    edits: list[_Edit] = []
    seen: set[str] = set()
    file = _catalog_file(node)
    shared = catalogs.read(tree.read_text(file) or "") if file else {}
    users: dict[tuple[str, str], list[_Place]] = {}

    def check(name: str, old: str, where: str, *, editable: bool) -> str | None:
        """What `name` goes to; None if it stays as it is."""
        target = named.get(name, family.get(name))
        if target is None:
            return None
        seen.add(name)
        if not editable:
            why = f"{name} in {where} is {old!r}, not a version range"
            if name in named:
                raise InputError(f"{why}: it cannot be bumped")
            warnings.append(f"{why}: left as it is")
            return None
        first = _NUMBERS.search(old)
        ahead = first and int(first[0].split(".")[0]) > int(_major(target))
        if name in family and ahead:
            warnings.append(f"{name} in {where} is already past {target}: left as it is")
            return None
        return target

    for path, owner, data in _manifests(node, tree):
        declared = list(_declared(data))
        installed = {name for section, name, _ in declared if section != _PEER}
        for section, name, old in declared:
            place = _Place(path, owner, section == _PEER)
            catalog = catalogs.name_of(old)
            if catalog is not None and (catalog, name) in shared:
                users.setdefault((catalog, name), []).append(place)
                continue
            target = check(name, old, path, editable=_is_range(old))
            if target is None:
                continue
            beside = section == _PEER and name in installed
            new = _peer_range_for(old, target) if beside else _range_for(old, target)
            edits.append(_Edit(path, section, name, old, new, target, (place,), beside))
    for (catalog, name), places in users.items():
        entry = shared[catalog, name]
        editable = entry.plain and _is_range(entry.value)
        target = check(name, entry.value, str(file), editable=editable)
        if target is None:
            continue
        new, section = _range_for(entry.value, target), catalogs.PREFIX + catalog
        edits.append(_Edit(str(file), section, name, entry.value, new, target, tuple(places)))
        if new != entry.value and any(place.peer for place in places):
            warnings.append(f"{name} in {file} is a peer range too: it was replaced, not widened")
    missing = [n for n in named if n not in seen]
    if missing:
        raise InputError(f"not a dependency of this repository: {', '.join(missing)}")
    return edits


# --- the manifests -------------------------------------------------------------------------------


def _skip(text: str, at: int) -> int:
    while at < len(text) and text[at] in " \t\r\n":
        at += 1
    return at


def _members(text: str, start: int) -> Iterator[tuple[str, int, int]]:
    """(key, start, end) of each value of the JSON object that begins at `text[start]`."""
    decode = json.JSONDecoder().raw_decode
    at = _skip(text, start + 1)
    while text[at] != "}":
        key, at = decode(text, at)
        at = _skip(text, _skip(text, at) + 1)  # past the ':'
        _, end = decode(text, at)
        yield key, at, end
        at = _skip(text, end)
        if text[at] == ",":
            at = _skip(text, at + 1)


def set_ranges(text: str, ranges: Mapping[tuple[str, str], str]) -> str:
    """`text`, a manifest, with the values at (section, name) replaced; nothing else changes."""
    top = {key: start for key, start, _ in _members(text, _skip(text, 0))}
    spans = []
    for (section, name), value in ranges.items():
        start, end = {k: (s, e) for k, s, e in _members(text, top[section])}[name]
        spans.append((start, end, json.dumps(value)))
    for start, end, new in sorted(spans, reverse=True):
        text = text[:start] + new + text[end:]
    return text


async def _write(sb: Sandbox, ws: Workspace, tree: TreeReader, edits: list[_Edit]) -> None:
    for path in dict.fromkeys(e.file for e in edits):
        ranges = {(e.section, e.name): e.new for e in edits if e.file == path}
        text = tree.read_text(path) or ""  # it was planned from, so it is there
        if any(section.startswith(catalogs.PREFIX) for section, _ in ranges):
            shared = {(s.removeprefix(catalogs.PREFIX), n): new for (s, n), new in ranges.items()}
            text = catalogs.set_ranges(text, shared)
        else:
            text = set_ranges(text, ranges)
        try:
            await put(sb, ws, path, text.encode("utf-8"))
        except UnreadableError as exc:
            raise BumpError(FailureCategory.ENV_INSTALL, f"cannot write {path}: {exc}") from exc


# --- what was installed --------------------------------------------------------------------------


class _Found(NamedTuple):
    versions: Mapping[tuple[str, str], str]  # (manifest, package) -> what it gets
    problems: list[str]

    def has(self, name: str) -> bool:
        return any(n == name for _, n in self.versions)


def _not_installed(result: ExecResult) -> BumpError:
    # pnpm and yarn berry say what is wrong on stdout.
    said = "\n".join(text for text in (result.stdout_tail, result.stderr_tail) if text)
    conflict = any(code in said for code in _CONFLICTS)
    category = FailureCategory.TRANSITIVE_INCOMPAT if conflict else FailureCategory.ENV_INSTALL
    return BumpError(category, f"the new versions do not install:\n{said[-_REASON_CHARS:]}")


async def _found(
    sb: Sandbox, ws: Workspace, node: NodeDetection, tree: TreeReader, edits: list[_Edit]
) -> _Found:
    """What was installed of the packages of `edits`, where they are listed."""
    names = list(dict.fromkeys(e.name for e in edits))
    places = list(dict.fromkeys(place for e in edits for place in e.places))
    out = free_name(".mpilot-ls.json", tree.paths())
    if node.package_manager.value == "npm":
        # It fails when anything is amiss, so only its answer counts.
        listing = " ".join(shlex.quote(n) for n in names)
        data = await _answer(sb, ws, f"npm ls --json --all -- {listing} > {out}", out, "npm ls")
        versions = {(p.manifest, n): _resolved(data, p.owner, n) for p in places for n in names}
        return _Found(_texts(versions), _problems(data, set(names)))
    folders = {place.manifest: place.manifest.rpartition("/")[0] for place in places}
    order = {"out": out, "places": list(folders.values()), "names": names}
    program = "yarn node" if node.yarn_flavor == "berry" else "node"
    command = f"{program} -e {shlex.quote(_INSTALLED)} {shlex.quote(json.dumps(order))}"
    data = await _answer(sb, ws, command, out, "the package manager")
    table = _table(data, "versions")
    versions = {(m, n): _table(table, f).get(n) for m, f in folders.items() for n in names}
    conflicts = data.get("conflicts")
    return _Found(
        _texts(versions),
        [
            f"peer conflict: {text[:_NOTE_CHARS]}"
            for text in (conflicts if isinstance(conflicts, list) else [])
            if isinstance(text, str)
        ],
    )


def _texts(versions: Mapping[tuple[str, str], object]) -> dict[tuple[str, str], str]:
    return {key: version for key, version in versions.items() if isinstance(version, str)}


async def _answer(sb: Sandbox, ws: Workspace, command: str, out: str, who: str) -> dict[str, Any]:
    """The JSON object `command` writes to `out`."""
    result = await sh(sb, command)
    try:
        text = await take(sb, ws, out, _MAX_LS_BYTES)
        data = json.loads(text) if text else None
    except (UnreadableError, ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        said = result.stderr_tail[-_REASON_CHARS:]
        why = f"{who} could not say what was installed"
        raise BumpError(FailureCategory.ENV_INSTALL, f"{why}:\n{said}" if said else why)
    return data


def _table(value: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    found = value.get(key)
    return found if isinstance(found, dict) else {}


def _child(node: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    return _table(_table(node, "dependencies"), name)


def _resolved(listed: Mapping[str, Any], owner: str | None, name: str) -> object:
    found = _child(_child(listed, owner), name) if owner else {}
    return (found or _child(listed, name)).get("version")


def _problems(listed: Mapping[str, Any], names: set[str]) -> list[str]:
    """What `npm ls` has against the bumped packages: peer conflicts, mostly."""
    problems = listed.get("problems")
    return [
        f"npm ls: {p}"
        for p in (problems if isinstance(problems, list) else [])
        if isinstance(p, str) and any(f" {n}@" in p for n in names)
    ]
