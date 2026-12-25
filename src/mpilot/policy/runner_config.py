"""The runner's own resolved config as a source of setup files (SPEC §11.2, D2, P2-15b).

At baseline, before any agent edit, the sandbox runs the test command with `--showConfig`
(`show_config_invocation` in `detect/node.py`): jest evaluates the repo's config, presets and
`projects` and prints what it will load, then exits without running a test. This module reads
that output on the host. It is the same trust level D2 already gives the baseline JUnit results:
output of the unmodified repo. The static scan (`test_scan.py`) stays as a cross-check: a file
either one names is a setup file.

Read from every project config: the setup options (`SETUP_KEYS`) and the other options that load
repo code into a test run (`testRunner`, `runner`, `runtime`, `resolver`, `transform`,
`snapshotSerializers`, `dependencyExtractor`, `haste` module paths, and `moduleNameMapper`
targets that are files, not `$1` patterns); from the global config: `globalSetup`,
`globalTeardown`, `testSequencer`, `testResultsProcessor`, `filter`, `reporters`. Each of them
can skip, rewrite or misreport tests.

Untracked paths outside the workspace and in packages (a `node_modules` part, yarn's `.yarn/`)
are not repo files and are ignored; a tracked file is a repo file wherever it is. Any other
workspace path not in the base tree (a generated or ignored file) is a blocking `UNTRACKED`
warning: nothing tracks what it does (except a `moduleNameMapper` target, which jest checks only
when a test imports it).

The output is refused (`ShowConfigError`, then the static scan alone decides) when the command
failed, or the output is not exactly one document shaped like jest's (a config can print to
stdout before jest does, so a second document that looks the same makes it ambiguous), or it
has no project, or a project rooted outside the workspace. A resolved config vouches only for
the command it was taken with (`ResolvedConfig.command`). `ResolvedConfig.comparable` is what
the final run's must equal: the repo files each option loads and each project's discovery
options (not the version, defaults or package paths a jest upgrade changes).
"""

from __future__ import annotations

import json
import posixpath
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any, Final

from mpilot.models.artifacts import check_rel_path
from mpilot.policy.test_scan import SETUP_KEYS, ScanIssue, ScanWarning

#: Where the work container mounts the workspace.
WORKDIR: Final = "/workspace"
#: Project-config options whose values are repo modules loaded into a test run.
JEST_PROJECT_KEYS: Final = SETUP_KEYS | frozenset(
    {
        "testRunner",
        "runner",
        "runtime",
        "resolver",
        "transform",
        "snapshotSerializers",
        "dependencyExtractor",
        "haste",
        "moduleNameMapper",
    }
)
#: Global-config options whose values are repo modules.
JEST_GLOBAL_KEYS: Final = frozenset(
    {
        "globalSetup",
        "globalTeardown",
        "testSequencer",
        "testResultsProcessor",
        "filter",
        "reporters",
    }
)
#: The output read at most; jest prints a few KB per project.
MAX_OUTPUT_BYTES: Final = 16 * 1024 * 1024
#: Project configs read at most (the static scan's own cap on config files).
MAX_PROJECTS: Final = 2000
_DOCUMENT_KEYS: Final = frozenset({"configs", "globalConfig", "version"})


class ShowConfigError(ValueError):
    """The output cannot be read as jest's resolved config; the static scan alone decides."""


@dataclass(frozen=True)
class ResolvedConfig:
    runner: str  # "jest"
    command: str  # the test command it was resolved for; it vouches for that command only
    version: str  # the runner's version as it printed it
    files: frozenset[str]  # tree files the runner loads as test code
    #: What the final run's resolved config must equal (SPEC §11.2 (e)), as canonical JSON: the
    #: repo files each option loads, and each project's `DISCOVERY_KEYS`. Not the version, the
    #: defaults or package paths, which a migration of jest itself legitimately changes.
    comparable: str
    warnings: tuple[ScanWarning, ...] = ()

    @property
    def blocking(self) -> tuple[ScanWarning, ...]:
        return tuple(w for w in self.warnings if w.blocking)


#: Project options compared between baseline and final run, besides the modules loaded. Not
#: `testMatch` / `testRegex`: their defaults change between jest majors (30 adds mjs/cjs/mts/
#: cts), and a narrowed selection already fails (a) and (b) (a P0 test missing from the final
#: run counts as failing). `modulePaths` and `moduleDirectories` decide which file a test's own
#: import loads (checked with jest 29.7: `moduleDirectories: ['node_modules', 'src']` made a
#: test's `require('helpers')` load `src/helpers`), so changing them can swap the code under
#: test for a stub unseen (P2-15i).
DISCOVERY_KEYS: Final = (
    "rootDir",
    "roots",
    "testPathIgnorePatterns",
    "modulePaths",
    "moduleDirectories",
    "moduleNameMapper",
)
#: How many lines starting with `{` are tried as JSON before the output is refused: junk lines
#: each cost a decode attempt.
MAX_ATTEMPTS: Final = 64


def _documents(text: str) -> Iterator[Any]:
    """Every JSON value that starts at the beginning of a line with `{`."""
    decoder = json.JSONDecoder()
    position = attempts = 0
    while position < len(text):
        line_end = text.find("\n", position)
        line_end = len(text) if line_end == -1 else line_end
        if text.startswith("{", position):
            attempts += 1
            if attempts > MAX_ATTEMPTS:
                raise ShowConfigError(f"more than {MAX_ATTEMPTS} lines that start like JSON")
            try:
                value, end = decoder.raw_decode(text, position)
            except (ValueError, RecursionError):
                pass
            else:
                yield value
                next_line = text.find("\n", end)  # the next value must start a line too
                position = len(text) if next_line == -1 else next_line + 1
                continue
        position = line_end + 1


def _is_jest_document(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and value.keys() >= _DOCUMENT_KEYS
        and isinstance(value["configs"], list)
        and isinstance(value["globalConfig"], dict)
        and isinstance(value["version"], str)
    )


#: Options jest always prints as lists: of paths, or of entries holding a path.
_PATH_LIST_KEYS: Final = frozenset({"setupFiles", "setupFilesAfterEnv", "snapshotSerializers"})
_LIST_KEYS: Final = _PATH_LIST_KEYS | {"transform", "reporters", "moduleNameMapper"}


def _unexpected(key: str, value: Any) -> ShowConfigError:
    return ShowConfigError(f"{key}: unexpected value {json.dumps(value)[:60]}")


def _module_values(key: str, value: Any) -> list[str]:
    """The module paths one option holds, in the shapes jest normalizes it to."""
    if value is None:
        return []
    if key == "haste":  # {hasteImplModulePath, hasteMapModulePath, ...}
        if not isinstance(value, dict):
            raise _unexpected(key, value)
        return [
            *_module_values("hasteImplModulePath", value.get("hasteImplModulePath")),
            *_module_values("hasteMapModulePath", value.get("hasteMapModulePath")),
        ]
    if isinstance(value, str) and key not in _LIST_KEYS:
        return [value]
    if not isinstance(value, list) or key not in _LIST_KEYS:
        raise _unexpected(key, value)
    out: list[str] = []
    for item in value:
        if isinstance(item, str) and key in _PATH_LIST_KEYS:
            out.append(item)
        elif key == "transform" and isinstance(item, list) and len(item) >= 2:
            if not isinstance(item[1], str):  # [pattern, path, options]
                raise _unexpected(key, item)
            out.append(item[1])
        elif key == "reporters" and isinstance(item, list) and item and isinstance(item[0], str):
            out.append(item[0])  # [name or path, options]
        elif key == "moduleNameMapper" and isinstance(item, list) and len(item) == 2:
            targets = item[1] if isinstance(item[1], list) else [item[1]]
            if not all(isinstance(t, str) for t in targets):
                raise _unexpected(key, item)
            out.extend(t for t in targets if "$" not in t)  # `$1` targets are patterns
        else:
            raise _unexpected(key, item)
    return out


def _repo_path(module: str, workdir: str, paths: frozenset[str]) -> str | None:
    """The tree-relative path of a repo module, or None for anything that is not one: a
    package name (`default`), a path outside the workspace, or an untracked package file."""
    prefix = workdir.rstrip("/") + "/"
    if not module.startswith(prefix):
        return None
    rel = posixpath.normpath(module[len(prefix) :])
    if rel in paths:  # tracked, even under a vendored node_modules
        return rel
    parts = rel.split("/")
    if rel == "." or parts[0] == ".." or "node_modules" in parts or parts[0] == ".yarn":
        return None
    return rel


def _inside(path: Any, workdir: str) -> bool:
    root = workdir.rstrip("/")
    return isinstance(path, str) and (
        posixpath.normpath(path) == root or posixpath.normpath(path).startswith(root + "/")
    )


def parse_jest_show_config(
    output: str,
    paths: frozenset[str],
    *,
    command: str,
    exit_code: int,
    workdir: str = WORKDIR,
) -> ResolvedConfig:
    """The tree files a test run loads, from the output and exit code of `command` run with
    `--showConfig`. `command` is the plain test command the run judges (`npm test`, not
    `show_config_invocation`'s string): `build_classifier` waives only when it equals the
    judged `test_cmd`. `paths` is the base tree's file list (the host's walk, §9.5). Raises
    `ShowConfigError` when the command failed, or its output is not exactly one jest document
    with at least one project, every project rooted in the workspace, in the shapes jest
    prints."""
    if exit_code != 0:
        raise ShowConfigError(f"the command exited with {exit_code}")
    if len(output.encode("utf-8", "replace")) > MAX_OUTPUT_BYTES:
        raise ShowConfigError(f"output larger than {MAX_OUTPUT_BYTES} bytes")
    found = [d for d in _documents(output) if _is_jest_document(d)]
    if len(found) != 1:
        raise ShowConfigError(
            f"expected one jest config document, found {len(found)}"
            + (" (the config printed one of its own?)" if len(found) > 1 else "")
        )
    document = found[0]
    projects = document["configs"]
    if not projects:
        raise ShowConfigError("no project configs")
    if len(projects) > MAX_PROJECTS:
        raise ShowConfigError(f"more than {MAX_PROJECTS} project configs")
    if not all(isinstance(p, dict) for p in projects):
        raise ShowConfigError("a project config is not an object")
    if not all(_inside(p.get("rootDir"), workdir) for p in projects):
        raise ShowConfigError("a project's rootDir is missing or outside the workspace")
    options: list[tuple[str, Any]] = [
        (key, project.get(key)) for project in projects for key in sorted(JEST_PROJECT_KEYS)
    ]
    options += [(key, document["globalConfig"].get(key)) for key in sorted(JEST_GLOBAL_KEYS)]
    files: set[str] = set()
    loaded: set[tuple[str, str]] = set()  # (option, repo path), for the comparison
    warnings: dict[str, ScanWarning] = {}
    for key, value in options:
        for module in _module_values(key, value):
            rel = _repo_path(module, workdir, paths)
            if rel is None:
                continue
            if rel in paths:
                files.add(rel)
                loaded.add((key, rel))
                continue
            if key == "moduleNameMapper":
                continue  # a mapping may name a file no test imports; jest checks it only on use
            loaded.add((key, rel))
            try:
                check_rel_path(rel)
                shown = rel
            except ValueError:
                shown = repr(rel)[:80]
            warnings.setdefault(
                shown,
                ScanWarning(  # always blocking: no fixture exemption for what a run loads
                    kind=ScanIssue.UNTRACKED,
                    path=shown,
                    message=f"jest loads {shown} ({key}), which is not in the base tree "
                    "(generated or ignored?); what it does is not tracked",
                    key=key,
                    blocking=True,
                    runner="jest",
                ),
            )
    discovery = sorted(
        json.dumps({k: p.get(k) for k in DISCOVERY_KEYS}, sort_keys=True) for p in projects
    )
    comparable = {"modules": sorted(loaded), "projects": discovery}
    return ResolvedConfig(
        runner="jest",
        command=command,
        version=document["version"],
        files=frozenset(files),
        comparable=json.dumps(comparable, sort_keys=True, separators=(",", ":")),
        warnings=tuple(warnings[k] for k in sorted(warnings)),
    )
