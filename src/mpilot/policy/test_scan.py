"""Building the D2 classifier from host-owned data (SPEC §11.2, §9.5, D2).

`build_classifier(tree, results, named=...)` reads the base tree (a `TreeReader` over the host
mirror at base_sha: never the workspace, never anything the sandbox reports later) and adds to
the fixed D2 patterns:

- **Setup files**: what jest and vitest configs name in the options that load test code:
  `setupFiles`, `setupFilesAfterEnv` (D2 first said `setupFilesAfterEach`, which is not a jest
  option), `globalSetup`, `globalTeardown`, and jest's `testEnvironment`, `snapshotResolver` and
  `testSequencer`. Configs are code and the host never runs repo code, so they are read
  statically: JSON configs (`package.json` `jest`, `jest.config.json`, `vitest.workspace.json`)
  as data, JS/TS configs with tree-sitter, which follows string literals, arrays, `<rootDir>`,
  `path.resolve`/`path.join(__dirname, ...)`, `new URL(..., import.meta.url)` (with
  `fileURLToPath` or `.pathname`), `require.resolve`, `.push(...)` onto a setup option, and
  constants declared in the same file.
- **Config modules**: what a jest/vitest config loads as more config, a `preset` and every
  relative `require`/`import`, scanned the same way and classified as test configs (a base
  config can exclude tests as well as the config that loads it). Embedding files
  (`package.json`, a vite config) are not reclassified: (e) gates their test sections.
- **Files named in the baseline results** (`ParsedTests` from P2-14): a case's `file` when the
  report has one, else the module a pytest or unittest ID names (the longest dotted prefix that
  is a `.py` file in the tree), else the file part of a jest/vitest ID. A name that is not at
  the root is looked up as a suffix at a path boundary (a pytest rootdir or a jest project root
  below the repo root), and every match counts.

Nothing is skipped silently. Every problem is a `ScanWarning`; the ones that mean a file that
loads test code may have been missed are `blocking` (a config that cannot be read, a value or a
setup option that cannot be read without running the config, too many configs, nesting or
values past the caps), and the baseline must stop on those (SPEC §11.2). A config that is itself
a test file (a fixture under `tests/`) never blocks: everything in it is gated already.
A target that should be a repo file but is missing from the tree blocks (`missing`: the scan
may be reading the path wrong); a target outside the tree is reported but does not block, and a
target inside installed packages (`node_modules/`, `.yarn/`) or named as a package is silent:
neither is a repo file.

- **Configs named by other configs and by scripts** (P2-15c): `-c`/`--config` (jest, vitest),
  `--projects` (jest), `--workspace` (vitest) and `--config` (mocha; its `-c` is color) in
  package.json scripts, per command (`a && b` are two), including flags a package manager
  passes to the script it calls (`npm test -- -c x`); jest `projects`, vitest `test.projects`
  / `test.workspace`, a vitest workspace file's array and a project's `extends`. A config
  reached this way is read in full and follows its own imports; a vite config's `test` section
  built elsewhere (a variable, a call, a spread) blocks.
- **How scripts are read** (P2-15g, `_Scripts`): past variables and wrappers (`cross-env`,
  `nyc`, `npx`, `node`), inside quoted commands (`sh -c '...'`, `concurrently "..."`), through
  chains of scripts; command-line setup options (`--setupFiles`) name setup files. A runner
  option whose destination cannot be told (`cd`, another package, turbo, several runners,
  `--rootDir`) blocks. A vite config whose export is built elsewhere blocks.
- **mocha, environment docblocks, coverage reporters** (P2-15e, `_scan_mocha`,
  `_docblock_environments`): mocha's configs (`.mocharc.*`, a package's `mocha` key, files a
  script names, JSON `extends`) and its command line (also through a package manager's
  arguments) name setup files (`require`, `file`, `ui`/`reporter` paths, `node-option` and
  node's own loaders) and test files (`spec`), resolved from every directory mocha may run in;
  jest's `@jest-environment` docblock (parsed as jest-docblock parses it) names a setup file
  from the project root; vitest's environment name, in a test file or a config's
  `test.environment`, names `<root>/<name>` when there is one; jest's `coverageReporters` name
  setup files, never missing (istanbul-reports loads a package, an absolute path or a path
  climbing out of its `lib` directory, and fails quietly otherwise).
- **packages of this repository** (P2-15f, `_Packages`, `_repo_package`): a bare name a config
  imports, a `preset` by name, or a setup, mocha or docblock value naming a repo package
  loads that package's entry (every `exports` condition, `main`, `module`, `browser`, index,
  subpaths), read as a config module or classified; one with no entry in the tree blocks.
- **names resolved elsewhere** (P2-15i, `_Packages.read`, `_Packages.elsewhere`,
  `_resolution_settings`, `_tsconfig_maps`): a dependency aliased to repo code (`file:`,
  `link:`, `portal:`, a plain `./` path, pnpm `workspace:<name>@<range>`, also in `resolutions`
  / `overrides`) is a repo package under its key (a tarball target blocks); a bare name is also
  looked up under every `NODE_PATH` the repository sets (package.json scripts and where they
  `cd`, shell scripts, Makefiles, justfiles, `.env*` files, the judged test command; a value
  the scan cannot read blocks, as does a test script's `NODE_PATH` naming a build
  output) and through the `baseUrl` and `paths` of every tsconfig/jsconfig and every tsconfig
  `TS_NODE_PROJECT` or a `--project` flag names (an unreadable tsconfig that may set them
  blocks); there a match counts and a miss is silent. jest's `moduleDirectories` never resolves
  an option value (checked), so it is compared in the final run's resolved config only
  (`runner_config.DISCOVERY_KEYS`).

When jest's own resolved config is available (`policy/runner_config.py`, `jest --showConfig`
run at baseline), `build_classifier(resolved=...)` adds the files it names, and a blocking
warning about a jest config is waived (kept, not blocking): jest has said what the test command
loads, which is what the static reading of that config was for. Only findings about a setup
option's value or use are waived, and only for the command jest resolved; findings about config
modules (a `preset` or import that cannot be read, modules too far), roots, unreadable configs,
vitest/vite configs and too many configs still block, and nothing is waived while any config
imports a package of this repository by name (a config module the scan does not read yet).

Repo content cannot make the scan run away: configs read, nesting depth, values per config and
constant lookups are all capped, and constants are memoized and cycle-checked.
"""

from __future__ import annotations

import json
import posixpath
import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from fnmatch import translate
from typing import TYPE_CHECKING, Any, Final, Literal

import tree_sitter_language_pack as tslp
from tree_sitter import Node

from mpilot.core.yaml_text import load_yaml
from mpilot.models.artifacts import check_rel_path
from mpilot.policy.gate import TreeReader
from mpilot.policy.test_files import D2Classifier
from mpilot.verify.results import ParsedTests, Runner
from mpilot.verify.test_ids import JEST_SEPARATOR, PYTEST_SEPARATOR, VITEST_SEPARATOR

if TYPE_CHECKING:
    from mpilot.policy.runner_config import ResolvedConfig

#: The config options whose values are files of test code.
SETUP_KEYS: Final = frozenset(
    {
        "setupFiles",
        "setupFilesAfterEnv",
        "globalSetup",
        "globalTeardown",
        "testEnvironment",
        "snapshotResolver",
        "testSequencer",
    }
)
#: Options that move the directory `<rootDir>` and relative names resolve from.
ROOT_KEYS: Final = frozenset({"rootDir", "root"})
#: The option that loads another config (jest).
PRESET_KEY: Final = "preset"
#: Options that name more config files: jest/vitest `projects` (paths, globs, inline objects)
#: and a vitest project's `extends`.
PROJECT_KEYS: Final = frozenset({"projects", "extends", "workspace"})
#: Project keys whose every use must be read (`extends` is too common a word to count).
_UNREAD_PROJECT_KEYS: Final = frozenset({"projects", "workspace"})
#: Keys whose string value is a vitest workspace file (its exported array names projects).
WORKSPACE_KEYS: Final = frozenset({"workspace", "--workspace"})
#: How a script names config files, per runner: `-c x`, `--config x`, `--config=x`; jest's
#: `--projects a b`; vitest's `--workspace x`. mocha's `-c` is `--color`.
CONFIG_FLAG_KEY: Final = "--config"


def _with_kebab_case(table: Mapping[str, Mapping[str, str]]) -> dict[str, dict[str, str]]:
    """`table` with each camelCase option also under its kebab-case name, which jest (yargs)
    and vitest (cac) both accept: `--setup-files-after-env` is `--setupFilesAfterEnv`."""
    return {
        runner: {
            **flags,
            **{
                re.sub(r"(?<=[a-z])([A-Z])", r"-\1", f).lower(): c
                for f, c in flags.items()
                if re.search(r"[a-z][A-Z]", f)  # camelCase only: `-R` is not `-r`
            },
        }
        for runner, flags in table.items()
    }


_RUNNER_FLAGS: Final[Mapping[str, Mapping[str, str]]] = {
    "jest": {
        "-c": "--config",
        "--config": "--config",
        "--projects": "--projects",
        "--preset": "--preset",
    },
    "vitest": {"-c": "--config", "--config": "--config", "--workspace": "--workspace"},
    "mocha": {"--config": "--config", "--package": "--package"},
}
#: Command-line options that name setup files, per runner, by their config option's name.
_SETUP_FLAGS: Final[Mapping[str, Mapping[str, str]]] = _with_kebab_case(
    {
        "jest": {
            **{
                f"--{key}": f"--{key}"
                for key in (
                    "setupFiles",
                    "setupFilesAfterEnv",
                    "globalSetup",
                    "globalTeardown",
                    "testEnvironment",
                    "testSequencer",
                    "snapshotResolver",
                    "testRunner",
                    "runner",
                    "resolver",
                    "testResultsProcessor",
                    "reporters",
                    "filter",
                    "snapshotSerializers",
                )
            },
            "--env": "--testEnvironment",
        },
        "vitest": {
            "--setupFiles": "--setupFiles",
            "--globalSetup": "--globalSetup",
            "--environment": "--environment",
        },
        # mocha's `-u` (`--ui`) is left out: far more scripts pass jest's `-u` (update snapshots)
        "mocha": {
            "--require": "--require",
            "-r": "--require",
            "--file": "--file",
            "--spec": "--spec",
            "--ui": "--ui",
            "--reporter": "--reporter",
            "-R": "--reporter",
            "--node-option": "--node-option",
            "-n": "--node-option",
            # node's own loaders, which mocha passes on to node (`mocha --import=./x`)
            "--import": "--import",
            "--loader": "--loader",
            "--experimental-loader": "--experimental-loader",
        },
    }
)
#: Command-line options the scan cannot apply, so they block: a root that moves where names
#: resolve from, and code-loading options given as inline JSON.
_ROOT_FLAGS: Final[Mapping[str, Mapping[str, str]]] = _with_kebab_case(
    {
        "jest": {
            "--rootDir": "--rootDir",
            "--transform": "--transform",
            "--moduleNameMapper": "--moduleNameMapper",
            "--haste": "--haste",
        },
        "vitest": {"--root": "--root", "-r": "--root"},
    }
)
#: jest's array options, which take every word after them (yargs).
_MULTI_FLAGS: Final[Mapping[str, frozenset[str]]] = {
    "jest": frozenset(
        {"--projects", "--setupFiles", "--setupFilesAfterEnv", "--reporters"}
        | {"--snapshotSerializers"}
    )
}

_SETUP_FLAG_KEYS: Final = frozenset(v for m in _SETUP_FLAGS.values() for v in m.values())
_ROOT_FLAG_KEYS: Final = frozenset(v for m in _ROOT_FLAGS.values() for v in m.values())
_FLAG_TABLES: Final = (_RUNNER_FLAGS, _SETUP_FLAGS, _ROOT_FLAGS)
_ANY_FLAG: Final = frozenset(f for table in _FLAG_TABLES for m in table.values() for f in m)
#: Each option's canonical name, for messages and keys (`-c` is `--config`).
_CANONICAL: Final[Mapping[str, str]] = {
    flag: canonical
    for table in reversed(_FLAG_TABLES)
    for m in table.values()
    for flag, canonical in m.items()
}
_ALL_FLAGS: Final = re.compile(
    r"(?:^|\s|['\"])(?:" + "|".join(sorted(map(re.escape, _ANY_FLAG))) + r")(?:=|\s|$|['\"])"
)
#: mocha (or its `_mocha` binary), which reads spec arguments without options.
_MOCHA_WORD: Final = re.compile(r"\b_?mocha\b")
_PM_WORD: Final = re.compile(r"\b(?:npm|pnpm|yarn|bun)\b")
_TEST_SCRIPT: Final = re.compile(r"test|spec|e2e", re.IGNORECASE)
_PACKAGE_MANAGERS: Final = frozenset({"npm", "pnpm", "yarn", "bun"})
#: Programs that run jest with the options given after `test` (`react-scripts test -c x`).
_JEST_WRAPPERS: Final = frozenset(
    {"react-scripts", "craco", "react-app-rewired", "kcd-scripts", "tsdx"}
)
#: Test tools other than jest, vitest and mocha: options passed to them are their own.
_OTHER_RUNNERS: Final = frozenset(
    {"playwright", "cypress", "ng", "detox", "karma", "wdio", "testcafe", "ava", "tap"}
    | {"nightwatch", "cucumber-js", "web-test-runner", "wtr"}
)
#: Markers `runners_of` adds besides runner names.
_MOVES: Final = "<moves>"  # a command of the script runs in another directory or package
_OTHER: Final = "<other>"  # a command of the script runs another test tool
#: concurrently's `npm:script args`, which runs `npm run script args`.
_SCRIPT_SHORTHAND: Final = re.compile(r"(npm|yarn|pnpm|bun):(\S.*)", re.DOTALL)
#: Package-manager options and commands that run a script of another package or directory
#: (`npm -w a test`, `pnpm --filter a test`, `yarn workspace a test`).
_PM_ELSEWHERE: Final = frozenset(
    {"-w", "--workspace", "-ws", "--workspaces", "-F", "--filter", "-C", "--dir", "--prefix"}
    | {"--cwd", "-r", "--recursive", "workspace", "workspaces"}
)
#: Package-manager commands that run a package's binary (`pnpm exec jest`).
_PM_BINARIES: Final = frozenset({"exec", "dlx", "x"})
#: Package-manager options that take no value and change nothing about what runs.
_PM_QUIET: Final = frozenset({"-s", "--silent", "--if-present"})
#: The package manager's own commands that run a script under another name, or in every package:
#: not followed. (`yarn it` and `npm run it` are scripts named `it`.)
_PM_OTHER_FORMS: Final[Mapping[str, frozenset[str]]] = {
    "npm": frozenset({"it", "install-test", "cit", "sit", "install-ci-test", "clean-install-test"}),
    "pnpm": frozenset({"it", "install-test", "recursive", "multi", "m"}),
}
#: `NAME=value` before a command, or as a wrapper's argument.
_ASSIGNMENT: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
#: Commands that run the command given after their own options and variables.
_WRAPPER_COMMANDS: Final = frozenset(
    {"cross-env", "env", "dotenv", "dotenvx", "env-cmd", "nyc", "c8", "npx", "pnpx", "bunx"}
    | {"node", "tsx", "ts-node", "babel-node", "time", "nice", "nohup", "xvfb-run", "with-env"}
)
#: Wrapper options that run the command in another directory or package.
_WRAPPER_MOVES: Final[Mapping[str, frozenset[str]]] = {
    "npx": frozenset({"-w", "--workspace", "-ws", "--workspaces", "--prefix", "-C"}),
    "env": frozenset({"-C", "--chdir"}),
}
_SHELLS: Final = frozenset({"sh", "bash", "zsh", "dash"})
#: Long shell options that take a value.
_SHELL_FILE_OPTIONS: Final = frozenset({"--rcfile", "--init-file"})
#: Tools that run a script in every package and pass it what follows `--`.
_MONOREPO_TOOLS: Final = frozenset({"turbo", "lerna", "nx"})
_DIRECTORY_CHANGES: Final = frozenset({"cd", "pushd"})
#: How deep a quoted command or a chain of scripts is read before the scan blocks.
MAX_SCRIPT_DEPTH: Final = 4
_GLOB_CHARS: Final = re.compile(r"[*?\[{]")
#: Glob forms `_glob_regex` does not expand: extglobs, ranges, and braces holding a path, a
#: glob or another brace. They block rather than under-match.
_UNSUPPORTED_GLOB: Final = re.compile(r"[@!+*?]\(|\{[^}]*(?:[/*?\[{]|\.\.)[^}]*\}")
#: mocha's configs, which it finds by walking up from the directory it runs in.
MOCHA_NAMES: Final = (
    ".mocharc.cjs",
    ".mocharc.js",
    ".mocharc.yaml",
    ".mocharc.yml",
    ".mocharc.jsonc",
    ".mocharc.json",
)
#: mocha config options that load code, by name and alias, to their canonical names
#: (`_` and `spec` both name spec files; `extends` is yargs').
_MOCHA_KEYS: Final[Mapping[str, str]] = {
    "require": "require",
    "r": "require",
    "file": "file",
    "spec": "spec",
    "_": "spec",
    "ui": "ui",
    "u": "ui",
    "reporter": "reporter",
    "R": "reporter",
    "node-option": "node-option",
    "n": "node-option",
    "extends": "extends",
    # node's own options, which mocha passes on to node from a config as from the command line
    "import": "import",
    "loader": "loader",
    "experimental-loader": "experimental-loader",
}
#: mocha options whose values are always files, never packages (`file: hooks.js` is a path).
_MOCHA_FILE_KEYS: Final = frozenset({"file", "--file"})
#: mocha's list options, which it splits on commas (`--require a,b`); never `spec`.
_MOCHA_LISTS: Final = frozenset({"require", "file", "node-option"})
#: Node options (`node-option: [require=./x]`) that load a module.
_NODE_LOADERS: Final = frozenset({"require", "r", "import", "loader", "experimental-loader"})
#: yargs follows `extends` as a JSON file only when it looks like one; else it requires a
#: package, and ignores a name that does not load.
_EXTENDS_PATH: Final = re.compile(r"\.json|\..*rc$")
#: mocha's command-line options that take a value: what follows them is not a spec.
_MOCHA_VALUE_FLAGS: Final = frozenset(
    {"--config", "--fgrep", "-f", "--grep", "-g", "--package", "--reporter", "-R", "--ui"}
    | {"-u", "--slow", "-s", "--timeout", "-t", "--timeouts", "--extension", "--file"}
    | {"--global", "--globals", "--ignore", "--exclude", "--node-option", "-n", "--require"}
    | {"-r", "--reporter-option", "--reporter-options", "-O", "--spec", "--watch-files"}
    | {"--watch-ignore", "--retries", "--jobs", "-j", "--import", "--loader"}
    | {"--experimental-loader"}
)
#: jest options naming coverage reporters. istanbul-reports first requires `<its lib
#: directory>/<name>`, then the name itself: a package, an absolute path, or a relative path
#: that climbs out of `node_modules/istanbul-reports/lib`. Any other name fails to load without
#: failing the run, so it never blocks.
REPORTER_KEYS: Final = frozenset({"coverageReporters"})
_REPORTERS_LIB: Final = "node_modules/istanbul-reports/lib"
#: jest-docblock's parser: the block comment that opens a file (after whitespace, which in
#: JavaScript includes a byte-order mark), its line starts, a pragma whose value is on the next
#: line, each `@name value`, and a `//` comment after a value.
_JS_SPACE: Final = "\t\n\v\f\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
_DOCBLOCK: Final = re.compile(
    rf"\A[{_JS_SPACE}]*(/\*\*?(?:[^\n\r\u2028\u2029]|\r?\n)*?\*/)"  # JavaScript's `\s`, `.`
)
_DOCBLOCK_START: Final = re.compile(r"\A/\*\*?")
_DOCBLOCK_END: Final = re.compile(r"\*/\Z")
_DOCBLOCK_LINE: Final = re.compile(r"(\r?\n|\A) *\* ?")
_DOCBLOCK_MULTILINE: Final = re.compile(
    r"(?:\A|\r?\n) *(@[^\r\n]*?) *\r?\n *(?![^@\r\n]*//[\s\S]*)"
    rf"([^@\r\n{_JS_SPACE}][^@\r\n]+?) *\r?\n"
)
_DOCBLOCK_PRAGMA: Final = re.compile(rf"(?:\A|\r?\n) *@([^{_JS_SPACE}]+) *([^\r\n]*)")
_DOCBLOCK_COMMENT: Final = re.compile(rf"(\A|[{_JS_SPACE}]+)//[^\r\n]*")
#: vitest reads an environment name anywhere in a test file (its first match only).
_VITEST_ENVIRONMENT: Final = re.compile(r"@(?:vitest|jest)-environment\s+([\w-]+)\b", re.ASCII)
#: vitest's own environments; another name is the package `vitest-environment-<name>`, or
#: failing that `<root>/<name>`.
VITEST_ENVIRONMENTS: Final = frozenset({"node", "jsdom", "happy-dom", "edge-runtime"})
#: The vitest config option (inside `test`) naming the environment.
VITEST_ENVIRONMENT_KEY: Final = "environment"
#: Test files whose docblock is read at most; past it the scan blocks.
MAX_TEST_FILES: Final = 50_000
#: Config files read, by name at any depth (outside node_modules), ignoring case.
SCANNED_NAMES: Final = (
    "package.json",
    "jest.config.*",
    "jest.*.config.*",
    "jest.preset.*",
    "jest-preset.*",
    "vitest.config.*",
    "vitest.*.config.*",
    "vitest.workspace.*",
    "vite.config.*",
    "vite.*.config.*",
)
#: Of those, the ones whose relative imports are followed as more config (not package.json
#: or vite configs, which import app code).
_FOLLOWED_FROM = re.compile(
    "|".join(
        translate(p)
        for p in (
            "jest.config.*",
            "jest.*.config.*",
            "jest.preset.*",
            "jest-preset.*",
            "vitest.config.*",
            "vitest.*.config.*",
            "vitest.workspace.*",
        )
    ),
    re.IGNORECASE,
)
#: How many hops of `preset` / relative imports are followed from a config found by name: a
#: base config and the base it extends, not the app code a config may import.
MAX_HOPS: Final = 2
#: Followed modules that stay embedding files: (e) gates their test sections only.
_NOT_A_CONFIG = re.compile(
    "|".join(translate(p) for p in ("package.json", "vite.config.*", "vite.*.config.*")),
    re.IGNORECASE,
)
#: Imported files that are never test config: ts-jest's `require('./tsconfig.json')` is the
#: TypeScript compiler's config (and may hold comments, which JSON does not allow).
_NEVER_FOLLOWED = re.compile(translate("tsconfig*.json"), re.IGNORECASE)
_SCANNED = re.compile("|".join(translate(p) for p in SCANNED_NAMES), re.IGNORECASE)
#: Configs found by name that only vitest reads; every other scanned name is jest's (in
#: package.json only the `jest` key is read).
_VITEST_NAMES = re.compile(
    "|".join(translate(p) for p in ("vitest.*", "vite.config.*", "vite.*.config.*")),
    re.IGNORECASE,
)
_VITE_NAMES = re.compile(
    "|".join(translate(p) for p in ("vite.config.*", "vite.*.config.*")), re.IGNORECASE
)
_WORKSPACE_NAMES = re.compile(translate("vitest.workspace.*"), re.IGNORECASE)
_PRESET_NAMES = re.compile(
    "|".join(translate(p) for p in ("jest.preset.*", "jest-preset.*")), re.IGNORECASE
)
#: Config files read at most (scanned by name plus followed); past it the scan blocks. Nx
#: monorepos have hundreds of jest configs.
MAX_CONFIG_FILES: Final = 2000
#: Values one config may produce, and how deep a value may nest, before the scan blocks.
MAX_VALUES: Final = 1000
MAX_DEPTH: Final = 32
#: How node resolves a name without an extension, in order.
EXTENSIONS: Final = (".js", ".ts", ".mjs", ".cjs", ".jsx", ".tsx", ".mts", ".cts", ".json")
_BOM: Final = "\ufeff"  # npm and TypeScript read a JSON file that starts with one
_SKIP_DIRS: Final = frozenset({"node_modules"})
#: The TypeScript sources an ESM import of an emitted file may name (`./shared.js` for
#: `shared.ts`), which vite and ts-node resolve.
_TS_SOURCES: Final[Mapping[str, tuple[str, ...]]] = {
    ".js": (".ts", ".tsx"),
    ".jsx": (".tsx",),
    ".mjs": (".mts",),
    ".cjs": (".cts",),
}
_FAILED_IMPORT: Final = re.compile(r"^unittest\.loader\.(?:_FailedTest|ModuleImportFailure)\.")
_SUBTEST: Final = re.compile(r" \(.*\)$")
#: Configs inside these directories are test fixtures (data a test feeds to the tool under
#: test), not configs any runner uses: their problems never block.
FIXTURE_DIRS: Final = frozenset({"fixtures", "__fixtures__", "testdata"})

# ---- names resolved elsewhere (P2-15i)

#: Manifest fields whose entries a package manager installs under their key.
_DEPENDENCY_FIELDS: Final = (
    "dependencies",
    "devDependencies",
    "optionalDependencies",
    "peerDependencies",
)
#: Protocols that install a repo directory (or a tarball) under the dependency's key.
_LOCAL_PROTOCOLS: Final = ("file:", "link:", "portal:")
_PACKED: Final = re.compile(r"\.(?:tgz|tar|tar\.gz)\Z", re.IGNORECASE)
#: pnpm's aliasing form `workspace:<name>@<range>`: the package `<name>`, under the key.
_WORKSPACE_ALIAS: Final = re.compile(r"\A(@[^/@\s]+/[^/@\s]+|[^@/\s][^@\s]*)@")
#: Variables that change how a bare name resolves: node's and jest's `NODE_PATH` (directories),
#: and tsconfig-paths' and ts-node's `TS_NODE_PROJECT` (a tsconfig, or a directory holding one)
#: and `TS_NODE_BASEURL` (a `baseUrl` replacing the tsconfig's).
_SETTINGS: Final = "NODE_PATH|TS_NODE_PROJECT|TS_NODE_BASEURL"
#: Where a script, a shell file or a command line sets one (`_setting_words` reads the value).
_SETTING_NAME: Final = re.compile(rf"(?<![\w.$-])({_SETTINGS})=")
#: `NAME=value` on a line of a `.env` file (dotenv, env-cmd, react-scripts load them).
_SETTING_LINE: Final = re.compile(
    rf"^[ \t]*(?:export[ \t]+)?({_SETTINGS})[ \t]*=(.*)$", re.MULTILINE
)
#: A make assignment in a shell file or Makefile (`NAME := value`, `?=`, `+=`, `NAME = value`):
#: never a bare `NAME=value cmd`, whose value `_setting_words` reads and whose rest is a command.
_MAKE_ASSIGNMENT: Final = re.compile(
    rf"^[ \t]*(?:export[ \t]+)?({_SETTINGS})(?:[ \t]*(?::{{1,3}}|[?+])=|[ \t]+=)(.*)$",
    re.MULTILINE,
)
#: A script name that runs tests, as a whole word (`test`, `test:unit`, `e2e`), not `inspect`.
_TEST_SCRIPT_NAME: Final = re.compile(
    r"(?:^|[:_\-.])(?:tests?|specs?|e2e)(?:$|[:_\-.])", re.IGNORECASE
)
#: One command-line argument: a quoted part and what is joined to it (`"a"/b`), or bare text up to
#: a space or a quote (which may close the command around it).
_ARGUMENT: Final = (
    r"""(?:(?:"[^"\n]*"|'[^'\n]*')(?:"[^"\n]*"|'[^'\n]*'|[^\s;&|()<>'"`]+)*|[^\s;&|()<>'"`]+)"""
)
#: A tsconfig named on a command line (ts-node `--project`/`-P`, tsx `--tsconfig`, `tsc -p`).
_PROJECT_FLAG: Final = re.compile(
    rf"(?<![\w-])(?:--project|--tsconfig|-[pP])(?:=|[ \t]+)({_ARGUMENT})"
)
#: A literal directory a script moves to before what follows runs.
_CD_TARGET: Final = re.compile(rf"(?:^|[\s;&|(])(?:cd|pushd)[ \t]+({_ARGUMENT})")
_ENV_FILE: Final = re.compile(r"\.env(?:\..+)?\Z")
#: Files a test command may run that can set the variables above.
_JUST_FILE: Final = re.compile(r"\.?[Jj]ustfile\Z")
_SHELL_FILE: Final = re.compile(r"(?:.+\.(?:sh|bash|mk)|(?:GNU)?[Mm]akefile|\.?[Jj]ustfile)\Z")
#: An entry starting from the directory the command runs in (also make's `$(CURDIR)` and just's
#: `{{justfile_directory()}}`).
_CWD_VARIABLE: Final = re.compile(
    r"\A(?:\$\$?(?:PWD|INIT_CWD|\{PWD\}|\{INIT_CWD\})|\$\((?:pwd|PWD|CURDIR|shell pwd)\)|`pwd`"
    r"|\{\{\s*(?:justfile|invocation)_directory\(\)\s*\}\})(?=/|\Z)"
)
#: More directories than this from one script's `cd`s block when the script sets a module path.
MAX_MOVES: Final = 32
#: tsconfig/jsconfig files whose `paths` and `baseUrl` may map a bare name to repo files.
_TSCONFIG_NAMES: Final = re.compile(
    f"{translate('tsconfig*.json')}|{translate('jsconfig*.json')}", re.IGNORECASE
)
_TS_MENTIONS: Final = re.compile(r'"(?:paths|baseUrl)"')
#: What tells a tsconfig named by a flag from another JSON file.
_TSCONFIG_KEYS: Final = re.compile(r'"(?:compilerOptions|extends)"')
#: More tsconfig `paths` patterns than this, over the whole tree, block (too deep to read).
MAX_PATH_ALIASES: Final = 10_000
#: More settings than this, over the whole tree, block: each `:` entry counts once for every
#: directory it is resolved from, and so does a flag naming a tsconfig.
MAX_SETTINGS: Final = 10_000
#: More `NODE_PATH` / `baseUrl` / `paths` lookups than this in one scan block.
MAX_LOOKUPS: Final = 5_000_000
#: Type declarations, which a `paths` entry may name: no tool runs them.
_DECLARATIONS: Final = (".d.ts", ".d.mts", ".d.cts")
_OUTSIDE: Final = "\0outside"  # a `baseUrl` leaving the tree: its names load nothing in it


class ScanIssue(StrEnum):
    UNREADABLE = "unreadable"  # a config that could not be read or parsed
    UNREAD_VALUE = "unread_value"  # an option's value that needs the config to run
    UNREAD_MENTION = "unread_mention"  # a setup option used where it is not read
    TOO_MANY = "too_many"  # more configs than MAX_CONFIG_FILES
    TOO_DEEP = "too_deep"  # nesting or values past MAX_DEPTH / MAX_VALUES
    TOO_FAR = "too_far"  # config modules loaded past MAX_HOPS
    OUTSIDE = "outside"  # a target outside the tree
    MISSING = "missing"  # a target that is not in the tree (the runner would fail on it)
    NAMED_MISSING = "named_missing"  # a `named` path that is not in the tree
    UNTRACKED = "untracked"  # the runner loads a workspace file that is not in the base tree
    WORKSPACE_IMPORT = "workspace_import"  # a config imports a package of this repo by name


#: Issues that mean a file that loads test code may have been missed.
BLOCKING_ISSUES: Final = frozenset(
    {
        ScanIssue.UNREADABLE,
        ScanIssue.UNREAD_VALUE,
        ScanIssue.UNREAD_MENTION,
        ScanIssue.TOO_MANY,
        ScanIssue.TOO_DEEP,
        ScanIssue.TOO_FAR,
        ScanIssue.UNTRACKED,
        ScanIssue.MISSING,
        ScanIssue.WORKSPACE_IMPORT,
    }
)
#: Blocking issues jest's resolved config can stand in for: a setup option's value or use that
#: could not be read, in a jest config. Never one about the config modules a config loads
#: (`preset`, imports, too far: jest does not print those), its root, or the config as a whole.
_WAIVABLE: Final = frozenset({ScanIssue.UNREAD_VALUE, ScanIssue.UNREAD_MENTION, ScanIssue.MISSING})


@dataclass(frozen=True)
class ScanWarning:
    kind: ScanIssue
    path: str  # the config (or `named` path) it is about; "" for the whole tree
    message: str
    key: str | None = None
    blocking: bool = False
    #: The runner the config is read for ("jest" / "vitest"), None when unknown or both.
    runner: str | None = None
    #: Set when a blocking finding was waived, saying by what.
    waived_by: str | None = None

    def __str__(self) -> str:
        return self.message


@dataclass(frozen=True)
class SetupScan:
    files: frozenset[str]
    warnings: tuple[ScanWarning, ...] = ()
    configs: frozenset[str] = frozenset()  # config modules loaded by a jest/vitest config
    #: Configs naming a package of this repo whose code could not be read (P2-15f).
    workspace_imports: frozenset[str] = frozenset()


@dataclass(frozen=True)
class ClassifierBuild:
    classifier: D2Classifier
    warnings: tuple[ScanWarning, ...] = ()

    @property
    def blocking(self) -> tuple[ScanWarning, ...]:
        """The warnings the baseline must stop on (SPEC §11.2)."""
        return tuple(w for w in self.warnings if w.blocking)


def _is_fixture(path: str) -> bool:
    """A path under a fixture-data directory. A config elsewhere under `test/` or `tests/` may
    well be the one the test command uses (`jest -c test/jest.config.js`), so it is not
    exempt."""
    return any(part.lower() in FIXTURE_DIRS for part in path.split("/")[:-1])


def _warning(kind: ScanIssue, path: str, message: str, key: str | None = None) -> ScanWarning:
    return ScanWarning(
        kind=kind,
        path=path,
        message=message,
        key=key,
        blocking=kind in BLOCKING_ISSUES and not _is_fixture(path),
    )


# ---------------------------------------------------------------- values found in a config


@dataclass(frozen=True)
class _Name:
    """A name as a config writes it: resolved from the root dir and the config's directory."""

    text: str


@dataclass(frozen=True)
class _Here:
    """A path relative to the config file's own directory (`__dirname`, `import.meta.url`)."""

    text: str


@dataclass(frozen=True)
class _Unread:
    """A value that cannot be read without running the config."""

    snippet: str


_Value = _Name | _Here | _Unread


class _TooMuchError(Exception):
    """A config produced more values or nested deeper than the caps."""


@dataclass
class _Found:
    """What one config file sets."""

    values: list[tuple[str, _Value]] = field(default_factory=list)  # setup options
    #: (value, whether it is the exported config's own rather than a project's)
    roots: list[tuple[_Value, bool]] = field(default_factory=list)
    follows: list[tuple[str, _Value]] = field(default_factory=list)  # preset / imports
    mentions: list[str] = field(default_factory=list)  # setup options used but not read
    bare: list[str] = field(default_factory=list)  # modules imported by package name
    computed: list[str] = field(default_factory=list)  # computed names without a leading dot
    projects: list[tuple[str, _Value]] = field(default_factory=list)  # config files named
    #: (runner, flag, value) from package.json scripts; value None when it cannot be read
    config_args: list[tuple[str, str, str | None]] = field(default_factory=list)
    #: (runner, flag, value) of command-line setup options; value None when not there
    script_values: list[tuple[str, str, str | None]] = field(default_factory=list)
    #: (flag, why) for script options the scan cannot place: they block
    script_blocks: list[tuple[str, str]] = field(default_factory=list)
    #: whether it sets `projects`: an inline project's plain `rootDir` is not the config's
    has_projects: bool = False
    #: other vite configs whose default export this one is built from, by specifier
    vite_bases: list[str] = field(default_factory=list)
    #: a package.json's `mocha` key, read after the walk (`_scan_mocha`)
    mocha_section: Any = None

    def _check(self) -> None:
        if len(self.values) + len(self.roots) + len(self.follows) + len(self.projects) > MAX_VALUES:
            raise _TooMuchError(f"more than {MAX_VALUES} values")

    def add(self, key: str, values: list[_Value]) -> None:
        self.values.extend((key, v) for v in values)
        self._check()

    def add_root(self, values: list[_Value], *, own: bool = True) -> None:
        self.roots.extend((value, own) for value in values)
        self._check()

    def add_follow(self, key: str, values: list[_Value]) -> None:
        self.follows.extend((key, v) for v in values)
        self._check()

    def add_project(self, key: str, values: list[_Value]) -> None:
        self.projects.extend((key, v) for v in values)
        self._check()


# ---------------------------------------------------------------- JSON configs


def _from_json(data: Any, found: _Found, depth: int = 0) -> None:
    if depth > MAX_DEPTH:
        raise _TooMuchError(f"nested deeper than {MAX_DEPTH}")
    if isinstance(data, dict):
        for key, value in data.items():
            if key in SETUP_KEYS or key == PRESET_KEY:
                items = value if isinstance(value, list) else [value]
                values: list[_Value] = [
                    _Name(i) if isinstance(i, str) else _Unread(json.dumps(i)[:60]) for i in items
                ]
                if key == PRESET_KEY:
                    found.add_follow(key, values)
                else:
                    found.add(key, values)
            elif key in REPORTER_KEYS:
                found.add(key, _reporter_names(value))
            elif key in ROOT_KEYS:
                found.add_root(
                    [_Name(value) if isinstance(value, str) else _Unread(json.dumps(value)[:60])],
                    own=depth == 0,
                )
            elif key in PROJECT_KEYS:
                _json_projects(key, value, found, depth + 1)
            else:
                _from_json(value, found, depth + 1)
    elif isinstance(data, list):
        for item in data:
            _from_json(item, found, depth + 1)


def _reporter_names(value: Any) -> list[_Value]:
    """jest's coverage reporters: each a name, or `[name, options]`."""
    out: list[_Value] = []
    for item in value if isinstance(value, list) else [value]:
        name = item[0] if isinstance(item, list) and item else item
        out.append(_Name(name) if isinstance(name, str) else _Unread(json.dumps(item)[:60]))
    return out


def _json_projects(key: str, value: Any, found: _Found, depth: int) -> None:
    """`projects` / `extends` entries: a path or glob names config files, an inline object is
    a config of its own (read in place), `true`/`false` names nothing."""
    found.has_projects = found.has_projects or key == "projects"
    for item in value if isinstance(value, list) else [value]:
        if isinstance(item, str):
            found.add_project(key, [_Name(item)])
        elif isinstance(item, dict):
            _from_json(item, found, depth + 1)
        elif not isinstance(item, bool):
            found.add_project(key, [_Unread(json.dumps(item)[:60])])


def _runner_name(token: str) -> str | None:
    """The runner a command word runs: `jest`, `jest@29`, `node_modules/.bin/jest`,
    `node_modules/jest/bin/jest.js`, mocha's `_mocha` (which runs in the same process)."""
    name = posixpath.basename(token).partition("@")[0]
    for suffix in (".js", ".mjs", ".cjs"):
        name = name.removesuffix(suffix)
    name = "mocha" if name == "_mocha" else name
    return name if name in _RUNNER_FLAGS else None


def _is_option(word: str) -> bool:
    return word.startswith("-") and word != "--"


def _known_command(word: str) -> bool:
    return (
        _runner_name(word) is not None
        or word in _JEST_WRAPPERS
        or word in _OTHER_RUNNERS
        or word in _PACKAGE_MANAGERS
        or word in _WRAPPER_COMMANDS
        or word in _SHELLS
        or word in _MONOREPO_TOOLS
    )


def _effective(words: list[str]) -> list[str]:
    """The command that runs (`_unwrap`)."""
    return _unwrap(words)[0]


def _unwrap(words: list[str]) -> tuple[list[str], bool]:
    """The command that runs, and whether a wrapper runs it in another directory
    (`_WRAPPER_MOVES`: `npx -w a`, `env -C a`): past `NAME=value` words and the options of
    wrappers such as `cross-env`, `nyc -r text`, `dotenv -e .env --`, `npx --yes`,
    `node --inspect`. A wrapper with no command after it is itself the command
    (`npx -c 'jest -c x'`: its quoted argument is read as a script)."""
    moves = False
    while True:  # each pass drops at least the wrapper's own name
        i = 0
        while i < len(words) and _ASSIGNMENT.match(words[i]):
            i += 1
        words = words[i:]
        if not words or words[0] not in _WRAPPER_COMMANDS:
            return words, moves
        elsewhere = _WRAPPER_MOVES.get(words[0], frozenset())
        start, after_option = 0, False
        for j in range(1, len(words)):
            word = words[j]
            if word == "--":
                start = j + 1
                break
            if _ASSIGNMENT.match(word) or _is_option(word):
                after_option = _is_option(word) and "=" not in word
                moves = moves or word.partition("=")[0] in elsewhere
                continue
            if after_option and not _known_command(word):
                after_option = False  # the value of the option before it
                continue
            start = j
            break
        if start == 0:
            return words, moves
        words = words[start:]


def _other_form(words: list[str]) -> bool:
    """Whether a package-manager command is one of `_PM_OTHER_FORMS`."""
    command = next((w for w in words[1:] if w not in _PM_QUIET), None)
    return command in _PM_OTHER_FORMS.get(words[0], frozenset())


def _called_script(words: list[str]) -> tuple[str, int] | None:
    """The script a package-manager command (`words[0]`) runs and the position after its
    name: `npm test`, `npm run -s x`, `pnpm x`, `yarn run x`. None when another option comes
    first."""
    i = 1
    while i < len(words) and words[i] in _PM_QUIET:
        i += 1
    if _other_form(words):
        return None
    if i < len(words) and words[i] in ("run", "run-script"):
        i += 1
    while i < len(words) and words[i] in _PM_QUIET:
        i += 1
    if i >= len(words) or words[i].startswith("-"):
        return None
    return {"t": "test", "tst": "test"}.get(words[i], words[i]), i + 1


def _flag_values(runner: str, tokens: list[str], start: int) -> Iterator[tuple[str, str | None]]:
    """(canonical flag, value) for each option of `runner` in `tokens[start:]` that names a
    config, a setup file or a root; value None when it is not there to read."""
    flags = {**_RUNNER_FLAGS[runner], **_SETUP_FLAGS.get(runner, {}), **_ROOT_FLAGS.get(runner, {})}
    multi = _MULTI_FLAGS.get(runner, frozenset())
    i = start
    while i < len(tokens):
        name, eq, inline = tokens[i].partition("=")
        canonical = flags.get(name)
        i += 1
        if canonical is None:
            continue
        if eq:
            yield canonical, inline
            continue
        taken = 0
        while i < len(tokens) and not tokens[i].startswith("-"):
            yield canonical, tokens[i]
            i += 1
            taken += 1
            if canonical not in multi:  # a yargs array option takes every word after it
                break
        if taken == 0:
            yield canonical, None


def _mocha_specs(words: list[str], start: int) -> Iterator[str]:
    """mocha's positional spec arguments: the words that are neither options nor their
    values (`mocha --timeout 5000 'test/**/*.js'`)."""
    i = start
    while i < len(words):
        word = words[i]
        i += 1
        if word == "--":
            yield from words[i:]
            return
        if word.startswith("-"):
            if "=" not in word and word in _MOCHA_VALUE_FLAGS:
                i += 1
            continue
        yield word


def _passes_flag(words: list[str]) -> bool:
    """Whether a package-manager or monorepo command passes a runner option on: npm, turbo,
    lerna and nx pass what follows `--`; yarn, pnpm and bun pass every later word too."""
    if "--" in words:
        passed = words[words.index("--") + 1 :]
    else:
        passed = words[1:] if words[0] in ("yarn", "pnpm", "bun") else []
    return any(
        (name := word.partition("=")[0]) in _ANY_FLAG and name not in _PM_ELSEWHERE
        for word in passed
    )  # `pnpm -r --filter a build`: `-r` is pnpm's (recursive), not vitest's root


def _first_flag(words: list[str]) -> str:
    """The canonical name of the first runner option in `words`, for a block's key."""
    return next(
        (
            _CANONICAL[n]
            for w in words
            if (n := w.partition("=")[0]) in _CANONICAL and n not in _PM_ELSEWHERE
        ),
        CONFIG_FLAG_KEY,
    )  # `pnpm --filter a ...`: pnpm's `--filter`, not jest's


def _has_space(word: str) -> bool:
    return any(c.isspace() for c in word)


def _runner_of_word(words: list[str], i: int) -> str | None:
    """The runner `words[i]` starts: a runner (`jest`, `node_modules/.bin/jest`) or a jest
    wrapper's `test` (`react-scripts test`)."""
    if (runner := _runner_name(words[i])) is not None:
        return runner
    if words[i] in _JEST_WRAPPERS and words[i + 1 : i + 2] == ["test"]:
        return "jest"
    return None


def _unplaced_option(words: list[str]) -> bool:
    """Whether a runner (or jest wrapper) in `words` is followed by one of its options."""
    for i in range(len(words)):
        if (runner := _runner_of_word(words, i)) is not None:
            flags = {**_RUNNER_FLAGS[runner], **_SETUP_FLAGS.get(runner, {})}
            flags.update(_ROOT_FLAGS.get(runner, {}))
            if any(w.partition("=")[0] in flags for w in words[i + 1 :]):
                return True
    return False


def _shell_command(words: list[str]) -> str | None:
    """The command string a shell runs with `-c`: the first word past every option, wherever
    `-c` stands in them (`bash -lc '...'`, `bash -c -e '...'`), each `o`/`O` in a cluster
    taking the next word as its value (`bash -eo pipefail -c '...'`, `bash -oc pipefail
    '...'`), and `--rcfile`/`--init-file` theirs. None without `-c`: it runs a file."""
    i, runs_string = 1, False
    while i < len(words):
        word = words[i]
        if word == "--":
            i += 1
            break
        if word in _SHELL_FILE_OPTIONS:
            i += 2
        elif word.startswith("--"):  # `--login`, `--rcfile=f`
            i += 1
        elif word.startswith(("-", "+")) and len(word) > 1:
            runs_string = runs_string or "c" in word[1:]
            i += 1 + sum(char in "oO" for char in word[1:])
        else:
            break
    return words[i] if runs_string and i < len(words) else None


class _Scripts:
    """Reads the options package.json scripts give jest, vitest and mocha (SPEC §11.2): what
    names a config (`-c`), a setup file (`--setupFiles`) or a root (`--rootDir`). A command is
    read past variables and wrappers, a quoted command inside another (`sh -c '...'`,
    `concurrently "..."`) is read as a script, and a package-manager call passes its options
    to the runner the called script reaches (`reach`). An option whose runner or directory
    cannot be told blocks, and so does a runner's option no rule placed."""

    def __init__(self, texts: Mapping[str, str], found: _Found) -> None:
        self.texts = texts
        self.found = found
        self.placed = 0  # options placed or blocked so far: the safety net compares it
        #: whether a script may run mocha, so arguments passed to a script may be its specs
        self.mocha_here = any(_MOCHA_WORD.search(text) for text in texts.values())

    def block(self, key: str, why: str) -> None:
        self.placed += 1
        self.found.script_blocks.append((key, why))

    def read(self, script: str, depth: int = 0) -> None:
        if not (
            _ALL_FLAGS.search(script)
            or _MOCHA_WORD.search(script)
            or (self.mocha_here and _PM_WORD.search(script))
        ):
            return
        if depth > MAX_SCRIPT_DEPTH:
            self.block(_first_flag(script.split()), f"commands nested past {MAX_SCRIPT_DEPTH}")
            return
        commands = _commands(script)
        if commands is None:
            self.block(_first_flag(script.split()), "a script whose shell syntax does not close")
            return
        moved = False
        for tokens in commands:
            words = _effective(tokens) or tokens
            if words[0] in _DIRECTORY_CHANGES:
                moved = True
                continue
            joined = " ".join(words)
            options = bool(_ALL_FLAGS.search(joined)) or self.passes_specs(words)
            if not options and not (
                self.mocha_here
                and _PM_WORD.search(joined)
                and any(_has_space(w) or _SCRIPT_SHORTHAND.fullmatch(w) for w in words[1:])
            ):  # nothing a runner reads, nor a quoted command that may pass mocha specs
                continue
            if moved and options and self.runs_a_runner(words, depth):
                self.block(_first_flag(words), "a runner started after `cd`, elsewhere")
                continue
            before = self.placed
            self.command(tokens, depth)
            if self.placed == before and _unplaced_option(words):
                # a runner's option that no rule above placed: where it lands is unknown
                self.block(_first_flag(words), "a runner option the scan could not place")

    def passes_specs(self, words: list[str]) -> bool:
        """Whether a command gives mocha spec arguments: mocha's own (`mocha test/a.js`), or
        a package manager's to a script, which may run mocha (`npm test -- test/a.js`)."""
        at = next((i for i, w in enumerate(words) if _runner_name(w) == "mocha"), None)
        if at is not None:
            return any(_mocha_specs(words, at + 1))
        called = _called_script(words) if words[0] in _PACKAGE_MANAGERS else None
        return self.mocha_here and called is not None and any(_passed_specs(words, called[1]))

    def runs_a_runner(self, words: list[str], depth: int) -> bool:
        reached = self.reach(words, depth + 1, set())
        return (
            reached is None
            or bool(reached & _RUNNER_FLAGS.keys())
            or _MOVES in reached
            or words[0] in _PACKAGE_MANAGERS
        )

    def arguments(self, words: list[str], depth: int) -> None:
        """Quoted commands among `words` (`concurrently "jest -c x"`), and concurrently's
        `npm:x args`, read as scripts."""
        for word in words:
            if (script := _SCRIPT_SHORTHAND.fullmatch(word)) is not None:
                self.read(f"{script[1]} run {script[2]}", depth + 1)
            elif _has_space(word):
                self.read(word, depth + 1)

    def command(self, tokens: list[str], depth: int) -> None:
        words, moves = _unwrap(tokens)
        words = words or tokens  # only `NAME=value` words: nothing runs
        head = words[0]
        if moves:  # `npx -w a jest -c x`: the runner resolves its options in `a`
            if _ALL_FLAGS.search(" ".join(words)) and self.runs_a_runner(words, depth):
                self.block(_first_flag(words), "a runner started in another directory")
        elif _has_space(head):  # `npx -y concurrently "a" "b"`: the commands are the words
            self.arguments(words, depth)
        elif (runner := _runner_of_word(words, 0)) is not None:
            self.direct(runner, words, 2 if head in _JEST_WRAPPERS else 1)
        elif head in _SHELLS:
            if (string := _shell_command(words)) is not None:
                self.read(string, depth + 1)
        elif head in _PACKAGE_MANAGERS:
            self.package_manager(words, depth)
        elif head in _MONOREPO_TOOLS:
            if "--" in words and _passes_flag(words):
                after = words[words.index("--") + 1 :]
                self.block(_first_flag(after), f"options {head} passes to every package")
        else:
            self.program(words, depth)

    def program(self, words: list[str], depth: int) -> None:
        """Another program: its quoted arguments may be commands, what follows `--` the
        command it runs (`doppler run -- jest`), and a runner among its arguments
        (`my-wrapper jest -c x`) gets options whose owner cannot be told."""
        before = words[: words.index("--")] if "--" in words else words
        self.arguments(before[1:], depth)
        at = next((i for i in range(1, len(before)) if _runner_of_word(before, i)), None)
        if at is not None and any(w.partition("=")[0] in _ANY_FLAG for w in before[at + 1 :]):
            self.block(_first_flag(before[at + 1 :]), f"a runner as an argument of {words[0]}")
        if "--" in words:
            after = words[words.index("--") + 1 :]
            if after and (_known_command(after[0]) or _has_space(after[0])):
                self.command(after, depth + 1)
            else:
                self.arguments(after, depth)

    def direct(self, runner: str, words: list[str], start: int) -> None:
        for flag, value in _flag_values(runner, words, start):
            self.placed += 1
            if flag in _ROOT_FLAG_KEYS:
                if value is not None and posixpath.normpath(value) == ".":
                    continue  # the package itself: nothing moves
                self.block(flag, f"{flag} needs the runner to apply it")
            elif flag in _SETUP_FLAG_KEYS:
                self.found.script_values.append((runner, flag, value))
            elif flag == "--preset" and value is not None and not value.startswith((".", "/")):
                continue  # a package (`ts-jest`)
            else:
                self.found.config_args.append((runner, flag, value))
        if runner == "mocha":
            self.found.script_values.extend(
                ("mocha", "--spec", w) for w in _mocha_specs(words, start)
            )

    def package_manager(self, words: list[str], depth: int) -> None:
        if words[0] == "bun":
            words = [w for w in words if w != "--bun"]
        own = words[: words.index("--")] if "--" in words else words
        if any(word.partition("=")[0] in _PM_ELSEWHERE for word in own[1:]):
            # another package: options can be placed only when nothing there is a runner
            binary = next((i for i, w in enumerate(own) if w in _PM_BINARIES), None)
            ran = words[binary + 1 :] if binary is not None else None
            if _passes_flag(words) and (ran is None or self.runs_a_runner(ran, depth)):
                self.block(_first_flag(words[1:]), "options passed to another package")
            return
        called = _called_script(words)
        if called is None:
            if _passes_flag(words):
                self.block(_first_flag(words[1:]), "options passed to a script it cannot tell")
            return
        name, after = called
        if words[0] == "bun" and words[1] == "test":
            return  # bun's own test runner
        if name in _PM_BINARIES:  # `pnpm exec jest`, `yarn dlx jest`, `npm exec -- jest`
            rest = _binary_command(words[after:])
            if rest:
                self.command(rest, depth + 1)
            return
        if name not in self.texts:
            if ":" in name and _passes_flag(words):  # yarn runs `a:b` in any workspace
                self.block(_first_flag(words[after:]), f"options passed to {name!r} elsewhere")
            else:  # `yarn jest`, `yarn cross-env ...`: a package's binary
                self.command(words[after - 1 :], depth + 1)
            return
        reached = self.runners_of(name, depth + 1, set())
        key = _first_flag(words[after:])
        passed = _passed(words, after)
        flags = any(w.partition("=")[0] in _ANY_FLAG for w in passed)
        if reached is None:
            if flags or self.passes_specs(words):
                self.block(key, f"options passed to {name!r}, which cannot be followed")
            return
        runners = reached & _RUNNER_FLAGS.keys()
        if not flags:  # spec arguments, if any: only mocha loads them
            if "mocha" not in runners:
                return
            if _MOVES in reached or len(runners) > 1:
                self.block(key, f"arguments passed to {name!r}, which may run mocha elsewhere")
            else:
                self.direct("mocha", passed, 0)
        elif _MOVES in reached:
            self.block(key, f"options passed to {name!r}, which runs a runner elsewhere")
        elif len(runners) == 1:
            self.direct(next(iter(runners)), passed, 0)
        elif runners or (_OTHER not in reached and _TEST_SCRIPT.search(name)):
            # several runners, or a test script run by a wrapper; the command passes an
            # option (`read` reaches here only then)
            self.block(key, f"options passed to {name!r}, whose runner is unknown")

    def runners_of(self, name: str, depth: int, visiting: set[str]) -> set[str] | None:
        """What script `name` reaches (`reach_script`), each script once."""
        if depth > MAX_SCRIPT_DEPTH:
            return None
        if name in visiting:
            return set()
        visiting.add(name)
        return self.reach_script(self.texts.get(name, ""), depth, visiting)

    def reach_script(self, script: str, depth: int, visiting: set[str]) -> set[str] | None:
        """What a script's commands reach: runner names, `_OTHER` for another test tool,
        `_MOVES` for a runner or a package manager started in another directory or package;
        None past the depth cap or when its shell syntax does not close."""
        commands = _commands(script)
        if commands is None or depth > MAX_SCRIPT_DEPTH:
            return None
        out: set[str] = set()
        moved = False
        for tokens in commands:
            words = _effective(tokens) or tokens
            if words[0] in _DIRECTORY_CHANGES:
                moved = True
                continue
            reached = self.reach(tokens, depth, visiting)
            if reached is None:
                return None
            if moved and (reached & _RUNNER_FLAGS.keys() or words[0] in _PACKAGE_MANAGERS):
                out.add(_MOVES)
            out |= reached
        return out

    def reach(self, tokens: list[str], depth: int, visiting: set[str]) -> set[str] | None:
        """What one command reaches, read the way `command` reads it."""
        words, moves = _unwrap(tokens)
        words = words or tokens
        head = words[0]
        found: set[str] = set()
        parts: list[set[str] | None] = []
        if _has_space(head):
            parts = [self.reach_script(w, depth + 1, visiting) for w in words if _has_space(w)]
        elif (runner := _runner_of_word(words, 0)) is not None:
            found.add(runner)
        elif head in _OTHER_RUNNERS:
            found.add(_OTHER)
        elif head in _SHELLS:
            string = _shell_command(words)
            parts = [self.reach_script(string, depth + 1, visiting)] if string else []
        elif head in _MONOREPO_TOOLS:
            found.add(_MOVES)
        elif head in _PACKAGE_MANAGERS:
            parts = [self.reach_package_manager(words, depth, visiting)]
        else:
            for i in range(1, len(words)):
                if (runner := _runner_of_word(words, i)) is not None:
                    found.add(runner)
                elif (script := _SCRIPT_SHORTHAND.fullmatch(words[i])) is not None:
                    shorthand = f"{script[1]} run {script[2]}"
                    parts.append(self.reach_script(shorthand, depth + 1, visiting))
                elif _has_space(words[i]):
                    parts.append(self.reach_script(words[i], depth + 1, visiting))
            if "--" in words and (after := words[words.index("--") + 1 :]):
                parts.append(self.reach(after, depth, visiting))  # shorter each time
        for part in parts:
            if part is None:
                return None
            found |= part
        if moves and (found & _RUNNER_FLAGS.keys() or head in _PACKAGE_MANAGERS):
            found.add(_MOVES)  # `npx -w a jest`, `env -C a npm test`
        return found

    def reach_package_manager(
        self, words: list[str], depth: int, visiting: set[str]
    ) -> set[str] | None:
        if words[0] == "bun":
            if words[1:2] == ["test"]:
                return {_OTHER}
            words = [w for w in words if w != "--bun"]
        own = words[: words.index("--")] if "--" in words else words
        if any(w.partition("=")[0] in _PM_ELSEWHERE for w in own[1:]):
            return {_MOVES}
        called = _called_script(words)
        if called is None:
            return {_MOVES} if _other_form(words) else set()
        name, after = called
        if name in _PM_BINARIES:
            rest = _binary_command(words[after:])
            return self.reach(rest, depth, visiting) if rest else set()  # shorter
        if name in self.texts:
            return self.runners_of(name, depth + 1, visiting)
        return self.reach(words[after - 1 :], depth, visiting)  # shorter each time


def _passed(words: list[str], after: int) -> list[str]:
    """What a package-manager call passes to the script it runs: the words after the script's
    name, less the first `--` (npm's end of its own options)."""
    rest = words[after:]
    if "--" in rest:
        rest.remove("--")
    return rest


def _passed_specs(words: list[str], after: int) -> Iterator[str]:
    return _mocha_specs(_passed(words, after), 0)


def _binary_command(words: list[str]) -> list[str]:
    """The command `pnpm exec`, `yarn dlx` or `npm exec --` runs: past its options and
    `--`."""
    rest = [w for w in words if w != "--"]
    while rest and _is_option(rest[0]):
        rest = rest[1:]
    return rest


def _closing_quote(line: str, start: int) -> int | None:
    """Where the quote at `start` closes (a backslash escapes in double quotes only)."""
    quote, i = line[start], start + 1
    while i < len(line):
        if quote == '"' and line[i] == "\\":
            i += 2
            continue
        if line[i] == quote:
            return i
        i += 1
    return None


def _closing_paren(line: str, start: int) -> int | None:
    """Where the `(` at `start` closes, across nested parentheses and quotes."""
    depth, i = 0, start
    while i < len(line):
        char = line[i]
        if char in "'\"":
            close = _closing_quote(line, i)
            if close is None:
                return None
            i = close
        elif char == "\\":
            i += 1
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return None


def _shell_commands(line: str) -> list[list[str]] | None:
    """A script's commands as shell words, the way the shell splits them: quotes and a
    backslash keep separators in a word, and a backslash before a new line (outside single
    quotes and comments) joins the lines; `$(...)` and backticks are one word (`$SUBST`, a
    value that needs the shell); new lines, `&&`, `||`, `;`, `|`, `&` and parentheses outside
    them end a command; a redirection is dropped with its target (and a file-descriptor
    number before it); a `#` that starts a word starts a comment, to the end of its line.
    None when a quote or a substitution does not close."""
    commands: list[list[str]] = []
    current: list[str] = []
    word: list[str] | None = None  # None between words
    target = False  # the next word is a redirection's target

    def finish() -> None:
        nonlocal word, target
        if word is not None:
            if target:
                target = False
            else:
                current.append("".join(word))
        word = None

    i = 0
    while i < len(line):
        char = line[i]
        if char in "'\"":
            close = _closing_quote(line, i)
            if close is None:
                return None
            text = line[i + 1 : close]
            if char == '"':
                text = re.sub(r"\\(.)", r"\1", text)
            word = [*(word or []), text]
            i = close + 1
        elif char == "\\":
            if line.startswith(("\n", "\r\n"), i + 1):  # a continued line
                i = line.index("\n", i) + 1
                continue
            word = [*(word or []), line[i + 1 : i + 2]]
            i += 2
        elif line.startswith("$(", i) or char == "`":
            end = _closing_paren(line, i + 1) if char == "$" else line.find("`", i + 1)
            if end is None or end < 0:
                return None
            word = [*(word or []), "$SUBST"]
            i = end + 1
        elif char == "\n":
            finish()
            commands.append(current)
            current = []
            i += 1
        elif char.isspace():
            finish()
            i += 1
        elif char == "#" and word is None:
            end = line.find("\n", i)
            if end < 0:
                break
            i = end
        elif char in "<>" or line.startswith("&>", i):
            if word is not None and "".join(word).isdigit():
                word = None  # `2>&1`: the descriptor, not an argument
            finish()
            while i < len(line) and line[i] in "<>&-":
                i += 1
            target = True
        elif char in "&|;()":
            finish()
            commands.append(current)
            current = []
            i += 1
        else:
            word = [*(word or []), char]
            i += 1
    finish()
    commands.append(current)
    return commands


def _commands(script: str) -> list[list[str]] | None:
    """A script's non-empty commands as shell words (`_shell_commands`); None when its shell
    syntax does not close."""
    parsed = _shell_commands(script)
    return None if parsed is None else [c for c in parsed if c]


def _script_config_args(scripts: Any, found: _Found) -> None:
    """What every package.json script gives a runner (`_Scripts`)."""
    if not isinstance(scripts, dict):
        return
    texts = {k: v for k, v in scripts.items() if isinstance(k, str) and isinstance(v, str)}
    reader = _Scripts(texts, found)
    for script in texts.values():
        reader.read(script)


# ---------------------------------------------------------------- JS/TS configs (tree-sitter)


def _language(path: str) -> str:
    return "typescript" if path.lower().endswith((".ts", ".mts", ".cts")) else "javascript"


def _text(node: Node) -> str:
    return (node.text or b"").decode("utf-8", "replace")


def _walk(root: Node) -> Iterator[Node]:
    stack = [root]
    while stack:
        node = stack.pop()
        yield node
        stack.extend(reversed(node.children))


def _key_name(node: Node | None) -> str | None:
    if node is None:  # pragma: no cover - tree-sitter gives every pair and member a name
        return None
    if node.type in ("property_identifier", "identifier"):
        return _text(node)
    if node.type == "string":
        return _string(node)
    return None


def _string(node: Node) -> str | None:
    """The value of a string literal or a template without substitutions."""
    if node.type == "string":
        return _text(node)[1:-1]
    if node.type == "template_string":
        if any(c.type == "template_substitution" for c in node.children):
            return None
        return _text(node)[1:-1]
    return None


def _span(node: Node) -> tuple[int, int]:
    return (node.start_byte, node.end_byte)


#: Array methods that change the array they are called on.
_MUTATORS: Final = frozenset(
    {"push", "unshift", "splice", "pop", "shift", "sort", "reverse", "fill", "copyWithin"}
)
#: Calls that change their first argument in place.
_OBJECT_MUTATORS: Final = frozenset(
    {"Object.assign", "Object.defineProperty", "Object.defineProperties", "Object.setPrototypeOf"}
)


def _root_name(node: Node | None) -> str | None:
    """The variable an assignment target or a method call's object starts from:
    `a`, `a.b`, `a['b'].c` all give `a`."""
    while node is not None and node.type in (
        "member_expression",
        "subscript_expression",
        "parenthesized_expression",
    ):
        node = node.child_by_field_name("object") or (
            node.named_children[0] if node.named_children else None
        )
    return _text(node) if node is not None and node.type == "identifier" else None


#: `path.join`, `join`, `path.posix.join`, `require('node:path').join`, and the same for others.
_PATH_CALL: Final = re.compile(
    r"""(?:(?:path|require\(\s*['"](?:node:)?path['"]\s*\))\.(?:posix\.)?)?(join|resolve|dirname)"""
)
_PATH_MODULES: Final = frozenset(
    {"path", "node:path", "path/posix", "node:path/posix", "pathe", "upath"}
)
#: No real path is longer (Linux's PATH_MAX).
MAX_PATH_LENGTH: Final = 4096
#: How a config names its own file, spaces removed.
_THIS_FILE: Final = frozenset(
    {
        "__filename",
        "import.meta.filename",
        "fileURLToPath(import.meta.url)",
        "url.fileURLToPath(import.meta.url)",
    }
)


class _Evaluator:
    """Reads the few value shapes a config can hold without being run. Constants are
    memoized and cycle-checked; depth and the number of values are capped."""

    def __init__(self, root: Node) -> None:
        self.memo: dict[str, list[_Value]] = {}
        self.resolving: set[str] = set()
        self.origin: dict[str, str] = {}  # imported or required names -> the module
        self.uses: dict[str, list[Node]] = {}  # every mention of a name, for `escapes`
        self.kept: dict[str, bool] = {}  # names, by `escapes`
        self.returned: dict[tuple[int, int], list[Node] | None] = {}
        self.unseen: dict[tuple[int, int], bool] = {}
        self.reading: dict[tuple[int, int], bool] = {}
        self.strict = False  # a vite config: what it imports is not followed
        self.steps = 0  # values read for `projects`, so a fan-out cannot run away
        self.elsewhere: dict[str, bool] = {}  # names, by `_built_elsewhere`
        self.vite_bases: dict[str, str] = {}  # names holding another vite config's default export
        self.used_bases: set[str] = set()  # those the exported config is built from
        declared: dict[str, list[Node | None]] = {}  # name -> value of each declaration
        changed: set[str] = set()
        for node in _walk(root):
            if node.type in ("identifier", "shorthand_property_identifier"):
                self.uses.setdefault(_text(node), []).append(node)
            if node.type == "variable_declarator":
                name, value = node.child_by_field_name("name"), node.child_by_field_name("value")
                module = _imported(value) if value and value.type == "call_expression" else None
                if name is not None and name.type == "identifier":
                    parent = node.parent
                    is_const = (
                        parent is not None
                        and parent.type == "lexical_declaration"
                        and _text(parent.children[0]) == "const"
                    )
                    declared.setdefault(_text(name), []).append(value if is_const else None)
                    if module is not None:
                        self.origin[_text(name)] = module
                else:
                    for bound in _bound(name):
                        declared.setdefault(bound, []).append(None)
                        if module is not None:
                            self.origin[bound] = module
            elif node.type == "import_statement":
                for bound in _import_names(node):
                    declared.setdefault(bound, []).append(None)
                    self.origin[bound] = _imported(node) or "."  # unknown: not a package
            elif node.type == "function_declaration":
                declared.setdefault(_text(node.child_by_field_name("name") or node), []).append(
                    node
                )
            elif node.type in ("assignment_expression", "augmented_assignment_expression"):
                if (target := _root_name(node.child_by_field_name("left"))) is not None:
                    changed.add(target)
            elif node.type == "update_expression":
                if (target := _root_name(node.child_by_field_name("argument"))) is not None:
                    changed.add(target)
            elif node.type == "call_expression":
                fn = node.child_by_field_name("function")
                prop = fn.child_by_field_name("property") if fn is not None else None
                target = _root_name(fn.child_by_field_name("object")) if fn is not None else None
                if prop is not None and _text(prop) in _MUTATORS and target is not None:
                    changed.add(target)
                elif fn is not None and _text(fn) in _OBJECT_MUTATORS:
                    args = node.child_by_field_name("arguments")
                    first = next(
                        (a for a in (args.named_children if args else []) if a.type != "comment"),
                        None,
                    )
                    if (target := _root_name(first)) is not None:
                        changed.add(target)
            for part in ("parameters", "parameter"):  # they hide a constant of the name
                for bound in _bound(node.child_by_field_name(part)):
                    declared.setdefault(bound, []).append(None)
            if node.type == "for_in_statement":
                for bound in _bound(node.child_by_field_name("left")):
                    declared.setdefault(bound, []).append(None)
            elif node.type == "class_declaration":
                declared.setdefault(_text(node.child_by_field_name("name") or node), []).append(
                    None
                )
        self.declared = declared
        self.changed = changed
        #: Only a name declared once, with `const`, and never assigned to or changed in place
        #: (a shadowed name, a `let`, a `push`) is read: anything else needs the config to run.
        self.constants: dict[str, Node] = {
            name: values[0]
            for name, values in declared.items()
            if len(values) == 1 and values[0] is not None and name not in changed
        }

    def values(self, node: Node, depth: int = 0) -> list[_Value]:
        if depth > MAX_DEPTH:
            raise _TooMuchError(f"nested deeper than {MAX_DEPTH}")
        kind = node.type
        if (literal := _string(node)) is not None:
            return [_Name(literal)]
        if kind == "array":
            out: list[_Value] = []
            for child in node.named_children:
                if child.type != "comment":
                    out.extend(self.values(child, depth + 1))
                    if len(out) > MAX_VALUES:  # stop before a fan-out builds a huge list
                        raise _TooMuchError(f"more than {MAX_VALUES} values in one option")
            return out
        if kind in (
            "parenthesized_expression",
            "as_expression",
            "satisfies_expression",
            "non_null_expression",
        ):
            inner = node.named_children[0] if node.named_children else None
            return self.values(inner, depth + 1) if inner is not None else [self._unread(node)]
        if kind == "identifier" and _text(node) == "__dirname":
            return [_Here(".")]
        if kind in ("identifier", "shorthand_property_identifier"):
            return self._constant(node, depth)
        if kind == "call_expression":
            return self._call(node, depth)
        if kind == "ternary_expression":  # either branch may be taken: both count
            out = []
            for name in ("consequence", "alternative"):
                branch = node.child_by_field_name(name)
                out.extend(self.values(branch, depth + 1) if branch else [self._unread(node)])
            return out
        if kind == "new_expression":
            return self._new_url(node)
        if kind == "member_expression":
            prop, obj = node.child_by_field_name("property"), node.child_by_field_name("object")
            if prop is not None and obj is not None and _text(prop) == "pathname":
                return self.values(obj, depth + 1)
            if _text(node) == "import.meta.dirname":
                return [_Here(".")]
        return [self._unread(node)]

    def is_from(self, name: str, modules: frozenset[str]) -> bool:
        """Whether `name` is what `modules` export, not something of the file's or of another
        module's. A name the file does not declare at all is taken for what it looks like."""
        declarations = self.declared.get(name, [])
        return not declarations or (len(declarations) == 1 and self.origin.get(name) in modules)

    def is_helper(self, function: str) -> bool:
        """Whether `defineConfig` and the like is a package's (it returns its argument), and
        `mergeConfig` vite's own, not a function of this repository."""
        name = function.split(".", 1)[0]
        if function.rsplit(".", 1)[-1] == "mergeConfig":
            return self.is_from(name, _VITE_MODULES | {"vitest/node"})
        declarations = self.declared.get(name, [])
        module = self.origin.get(name, ".")
        return not declarations or (len(declarations) == 1 and not module.startswith("."))

    def count(self) -> None:
        """One more step reading `projects`; past the cap it is too much to read."""
        self.steps += 1
        if self.steps > MAX_VALUES:
            raise _TooMuchError(f"more than {MAX_VALUES} steps in `projects`")

    def _constant(self, node: Node, depth: int) -> list[_Value]:
        name = _text(node)
        if name in self.memo:
            return self.memo[name]
        target = self.constants.get(name)
        if target is None or name in self.resolving:
            return [self._unread(node)]
        self.resolving.add(name)
        try:
            result = self.values(target, depth + 1)
        finally:
            self.resolving.discard(name)
        self.memo[name] = result
        return result

    @staticmethod
    def _unread(node: Node) -> _Unread:
        return _Unread(" ".join(_text(node).split())[:60])

    def _call(self, node: Node, depth: int) -> list[_Value]:
        fn, args = node.child_by_field_name("function"), node.child_by_field_name("arguments")
        if fn is None or args is None:  # pragma: no cover - a call always has both
            return [self._unread(node)]
        name = _text(fn)
        params = [a for a in args.named_children if a.type != "comment"]
        if name in ("require.resolve", "fileURLToPath", "url.fileURLToPath") and len(params) == 1:
            return self.values(params[0], depth + 1)
        if name == "import.meta.resolve" and len(params) == 1:
            literal = _string(params[0])
            if literal is not None:  # relative to the file, else a package
                return [_Here(literal) if literal.startswith(".") else _Name(literal)]
        call = _PATH_CALL.fullmatch(name)
        if call is not None and not name.startswith("require"):
            call = call if self.is_from(name.split(".", 1)[0], _PATH_MODULES) else None
        if call is not None and call[1] == "dirname" and len(params) == 1:
            if "".join(_text(params[0]).split()) in _THIS_FILE:
                return [_Here(".")]
        elif call is not None and call[1] in ("join", "resolve") and params:
            return self._joined(node, params, depth, absolute=call[1] == "resolve")
        return [self._unread(node)]

    def _joined(
        self, node: Node, params: list[Node], depth: int, *, absolute: bool
    ) -> list[_Value]:
        """`path.join(...)` / `path.resolve(...)` of parts that each read as one name; the first
        may be relative to the file (`__dirname`, a constant built from it)."""
        parts = [self.values(param, depth + 1) for param in params]
        first = parts[0][0] if parts[0] else None
        if any(len(part) != 1 for part in parts) or isinstance(first, _Unread) or first is None:
            return [self._unread(node)]
        names = [part[0].text for part in parts[1:] if isinstance(part[0], _Name)]
        if len(names) != len(parts) - 1:
            return [self._unread(node)]
        if not absolute:  # only `resolve` starts again at an absolute part
            names = [name.lstrip("/") for name in names]
        if len(first.text) + sum(map(len, names)) > MAX_PATH_LENGTH:  # `a = join(b, b)` doubles
            raise _TooMuchError(f"a path longer than {MAX_PATH_LENGTH}")
        joined = posixpath.join(first.text, *names)
        return [
            _Here(joined.removeprefix("./") or ".") if isinstance(first, _Here) else _Name(joined)
        ]

    def _new_url(self, node: Node) -> list[_Value]:
        ctor, args = node.child_by_field_name("constructor"), node.child_by_field_name("arguments")
        params = [a for a in args.named_children if a.type != "comment"] if args is not None else []
        if (
            ctor is not None
            and _text(ctor) == "URL"
            and len(params) == 2
            and _text(params[1]) == "import.meta.url"
            and (literal := _string(params[0])) is not None
        ):
            return [_Here(literal)]
        return [self._unread(node)]


def _bound(pattern: Node | None) -> list[str]:
    """The names a declaration's pattern binds (`{ a, b: [c], ...d }`), not the default values
    in it."""
    out: list[str] = []
    stack = [pattern] if pattern is not None else []
    while stack:
        node = stack.pop()
        if node.type in ("identifier", "shorthand_property_identifier_pattern"):
            out.append(_text(node))
        elif (part := _BINDING_PARTS.get(node.type)) is not None:
            child = node.child_by_field_name(part)
            stack.extend([child] if child is not None else [])
        elif node.type in _BINDING_GROUPS:
            stack.extend(node.named_children)
    return out


#: Pattern nodes that bind one of their parts, and those that bind all of them.
_BINDING_PARTS: Final[Mapping[str, str]] = {
    "assignment_pattern": "left",
    "object_assignment_pattern": "left",
    "pair_pattern": "value",
    "required_parameter": "pattern",
    "optional_parameter": "pattern",
}
_BINDING_GROUPS: Final = frozenset(
    {"object_pattern", "array_pattern", "formal_parameters", "rest_pattern"}
)


def _import_names(node: Node) -> list[str]:
    """The names an `import` statement declares."""
    out: list[str] = []
    for child in _walk(node):
        if child.type == "import_require_clause":  # TypeScript's `import x = require('y')`
            out.extend(_text(c) for c in child.children if c.type == "identifier")
        elif child.type == "import_specifier":
            name = child.child_by_field_name("alias") or child.child_by_field_name("name")
            out.append(_text(name or child))
        elif child.type in ("import_clause", "namespace_import"):
            out.extend(_text(c) for c in child.children if c.type == "identifier")
    return out


def _import_argument(node: Node) -> Node | None:
    """The one argument of `require(x)` / `import(x)`."""
    fn, args = node.child_by_field_name("function"), node.child_by_field_name("arguments")
    if fn is None or args is None or _text(fn) not in ("require", "import"):
        return None
    params = [a for a in args.named_children if a.type != "comment"]
    return params[0] if len(params) == 1 else None


def _imported(node: Node) -> str | None:
    """The specifier of `import ... from 'x'`, `export ... from 'x'`, `import('x')`,
    `require('x')`, if a literal."""
    if node.type in ("import_statement", "export_statement"):
        source = node.child_by_field_name("source")
        return _string(source) if source is not None else None
    fn, args = node.child_by_field_name("function"), node.child_by_field_name("arguments")
    if fn is not None and args is not None and _text(fn) in ("require", "import"):
        params = [a for a in args.named_children if a.type != "comment"]
        if len(params) == 1:
            return _string(params[0])
    return None


def _changes_exports(node: Node) -> bool:
    """Whether `node` is a use of a CommonJS config's `module.exports` (or `exports.default`)
    that may change what it exports: anything but the assignment that exports it, and setting
    or reading an option the scan does not read (`module.exports.base = '/'`)."""
    if node.type != "member_expression":
        return False
    owner, prop = node.child_by_field_name("object"), node.child_by_field_name("property")
    if owner is None or prop is None or owner.type != "identifier":
        return False
    if (_text(owner), _text(prop)) not in (("module", "exports"), ("exports", "default")):
        return False
    outer, user = _outer(node)
    if user is not None and user.type == "member_expression":
        name = _text(user.child_by_field_name("property") or user)
        holder = _outer(user)[1]
        called = holder is not None and holder.child_by_field_name("function") is not None
        if name != "default":
            return name in _HELD_KEYS or called
        outer, user = _outer(user)
    exports = user is not None and _default_export(user) is not None
    return not (exports and user is not None and user.child_by_field_name("left") == outer)


def _type_only(node: Node) -> bool:
    """`import type ... from 'x'` / `export type ... from 'x'`: nothing is loaded."""
    return any(child.type == "type" for child in node.children)


def _member_name(node: Node | None) -> Node | None:
    """The name node of `x.name` or `x['name']`."""
    if node is None or node.type not in ("member_expression", "subscript_expression"):
        return None
    return node.child_by_field_name("property" if node.type == "member_expression" else "index")


def _member_key(node: Node | None, allowed: frozenset[str]) -> str | None:
    """The option `x.name` / `x['name']` names, if it is one of `allowed`."""
    key = _key_name(_member_name(node)) if _member_name(node) is not None else None
    return key if key in allowed else None


_ASSIGNED_KEYS: Final = SETUP_KEYS | ROOT_KEYS | PROJECT_KEYS | {PRESET_KEY}


def _follow_import(found: _Found, values: list[_Value], *, computed: bool = False) -> None:
    """Relative names are followed as config modules, package names recorded (`bare`), and
    what cannot be read is followed as unread (it blocks). A computed name without a leading
    dot (`path.resolve('config/x.js')`) may be a repo path rather than a package: it is kept
    in `computed` for `setup_files` to decide against the tree."""
    follow: list[_Value] = []
    for value in values:
        if isinstance(value, _Name) and not value.text.startswith("."):
            (found.computed if computed else found.bare).append(value.text)
        else:
            follow.append(_Here(value.text) if isinstance(value, _Name) else value)
    if follow:
        found.add_follow("import", follow)


def _may_be_repo_path(name: str, here: str, paths: frozenset[str]) -> bool:
    """A computed module name that could name a repo file rather than a package: an absolute
    path, a file extension, or a first part that is a file or directory next to the config or
    at the root."""
    if name.startswith("/") or name.lower().endswith(EXTENSIONS):
        return True
    first = name.split("/", 1)[0]
    candidates = {posixpath.join(here, first) if here else first, first}
    return any(p in candidates or p.startswith(tuple(c + "/" for c in candidates)) for p in paths)


def _package_of(spec: str) -> str:
    """The package a bare import names: `@org/a/x` -> `@org/a`, `a/x` -> `a`."""
    parts = spec.split("/")
    return "/".join(parts[:2]) if spec.startswith("@") else parts[0]


# ---------------------------------------------------------------- packages of this repository


#: node's own modules: a bare name among them never loads a repo package of the same name.
_NODE_BUILTINS: Final = frozenset(
    {"assert", "async_hooks", "buffer", "child_process", "cluster", "console", "constants"}
    | {"crypto", "dgram", "diagnostics_channel", "dns", "domain", "events", "fs", "http"}
    | {"http2", "https", "inspector", "module", "net", "os", "path", "perf_hooks", "process"}
    | {"punycode", "querystring", "readline", "repl", "stream", "string_decoder", "sys"}
    | {"timers", "tls", "trace_events", "tty", "url", "util", "v8", "vm", "wasi"}
    | {"worker_threads", "zlib", "test", "sqlite"}
)
#: The names node resolves to itself, whole: `util`, but not `util/setup`, which `NODE_PATH` or a
#: tsconfig may map (checked with node). `test` and `sqlite` are builtins only as `node:test`.
_BUILTIN_SPECIFIERS: Final = (_NODE_BUILTINS - {"test", "sqlite"}) | {
    *("assert/strict", "dns/promises", "fs/promises", "inspector/promises", "path/posix"),
    *("path/win32", "readline/promises", "stream/consumers", "stream/promises", "stream/web"),
    *("timers/promises", "util/types"),
}


@dataclass(frozen=True)
class _Entries:
    """What a name loads from the repository's packages: every file it may load (`files`),
    and the entries a tool takes that are not in the tree (`missing`), which block."""

    files: frozenset[str] = frozenset()
    missing: tuple[str, ...] = ()
    #: Why the missing entries cannot be read, when it is not that they are not in the tree.
    reason: str = ""

    def __or__(self, other: _Entries) -> _Entries:
        return _Entries(
            self.files | other.files, self.missing + other.missing, self.reason or other.reason
        )


@dataclass(frozen=True)
class _PathMap:
    """One tsconfig `paths` entry (P2-15i): a name matching `pattern` (at most one `*`) may
    load each of `targets`, the `*` replaced by what it matched, from each of `bases`."""

    bases: tuple[str, ...]
    pattern: str
    targets: tuple[str, ...]

    def candidates(self, spec: str) -> list[str]:
        head, star, tail = self.pattern.partition("*")
        if not star:
            return list(self.targets) if spec == self.pattern else []
        if len(spec) < len(head) + len(tail) or not (spec.startswith(head) and spec.endswith(tail)):
            return []
        middle = spec[len(head) : len(spec) - len(tail)]
        return [target.replace("*", middle) for target in self.targets]


@dataclass(frozen=True)
class _Packages:
    """The repository's own packages (P2-15f): a workspace install links each into
    `node_modules`, so a bare name loads its code. Every `package.json` with a `name` outside
    installed packages and fixture directories counts; two with one name both do. `by_dir`
    holds every manifest, for `#name` imports, which resolve through the nearest one.

    P2-15i adds the other ways a bare name reaches repo code: a dependency aliased to a repo
    directory or package (`"x": "file:./tools/x"`, `link:`, `portal:`, pnpm
    `workspace:<name>@<range>`, and the same in overrides) is indexed under its key, since
    the package manager installs it as `node_modules/<key>`; a tarball alias (`packed`) cannot
    be read, so naming it blocks. `roots` (every `NODE_PATH` the repository sets, every
    tsconfig `baseUrl`) and `maps` (tsconfig `paths`) are looked up too (`elsewhere`)."""

    by_name: Mapping[str, tuple[tuple[str, Mapping[str, Any]], ...]]  # (directory, manifest)
    by_dir: Mapping[str, Mapping[str, Any]]
    packed: Mapping[str, str] = field(default_factory=dict)  # alias -> tarball path
    roots: tuple[str, ...] = ()  # NODE_PATH and tsconfig `baseUrl` directories
    maps: tuple[_PathMap, ...] = ()  # tsconfig `paths`
    directories: frozenset[str] = frozenset()  # every directory holding a tree file
    #: `elsewhere`'s answers, and how many lookups they took (capped by MAX_LOOKUPS)
    found: dict[str, frozenset[str]] = field(default_factory=dict, compare=False)
    lookups: list[int] = field(default_factory=lambda: [0], compare=False)

    @staticmethod
    def read(
        tree: TreeReader, paths: frozenset[str], *, test_cmd: str | None = None
    ) -> tuple[_Packages, list[ScanWarning]]:
        """The index, and the findings reading it raised (a NODE_PATH or a tsconfig the scan
        cannot read blocks). `test_cmd`, the command the run judges, may set NODE_PATH too."""
        by_name: dict[str, list[tuple[str, Mapping[str, Any]]]] = {}
        by_dir: dict[str, Mapping[str, Any]] = {}
        manifests = [
            p
            for p in sorted(paths)
            if posixpath.basename(p) == "package.json" and not _skipped(p) and not _is_fixture(p)
        ]
        for path in manifests[:MAX_CONFIG_FILES]:  # past it the walk blocks (too many)
            source = tree.read_text(path)
            try:
                data = json.loads(source.removeprefix(_BOM)) if source is not None else None
            except (ValueError, RecursionError):
                continue  # the walk reports it unreadable
            if isinstance(data, dict):
                by_dir[posixpath.dirname(path)] = data
                if isinstance(data.get("name"), str):
                    by_name.setdefault(data["name"], []).append((posixpath.dirname(path), data))
        real = {name: list(entries) for name, entries in by_name.items()}  # aliases never chain
        packed: dict[str, str] = {}
        for directory, data in sorted(by_dir.items()):
            for key, spec in _dependency_specs(data):
                target = _alias_target(directory, spec)
                if target is None:
                    continue
                kind, value = target
                if kind == "packed":
                    packed.setdefault(key, value)
                    continue
                aliased = [(value, by_dir.get(value, {}))] if kind == "dir" else real.get(value, [])
                for entry in aliased:
                    if all(entry[0] != known for known, _ in by_name.get(key, [])):
                        by_name.setdefault(key, []).append(entry)
        directories = _directories(paths)
        settings = _resolution_settings(tree, paths, by_dir, test_cmd, directories)
        maps, bases, tsconfig_warnings = _tsconfig_maps(
            tree, paths, settings.projects, settings.base_urls
        )
        packages = _Packages(
            {n: tuple(e) for n, e in by_name.items()},
            by_dir,
            packed,
            tuple(r for r in dict.fromkeys([*settings.roots, *bases]) if r in directories),
            tuple(maps),
            directories,
        )
        return packages, [*settings.warnings, *tsconfig_warnings]

    def named(self, spec: str, paths: frozenset[str], *, as_path: bool = False) -> _Entries | None:
        """What a bare name (or with `as_path`, a path through `node_modules/<name>`) loads
        from each repo package of that name; None when there is none."""
        name = _package_of(spec)
        if name in self.packed:
            tarball = self.packed[name]
            reason = f"its code packed in {tarball!r}, which the scan cannot read"
            out = _Entries(missing=(tarball,), reason=reason)
        else:
            out = _Entries()
        found = self.by_name.get(name, ())
        if not found and not out.missing:
            return None
        subpath = "." + spec[len(name) :]
        for directory, data in found:
            out |= _package_entries(directory, data, subpath, paths, as_path=as_path)
        return out

    def internal(self, importer: str, spec: str, paths: frozenset[str]) -> _Entries:
        """What `#name` loads: the `imports` entry of the package holding `importer` (the
        nearest manifest above it); a target is a path in that package or a package name."""
        scope = next((d for d in _ancestors(posixpath.dirname(importer)) if d in self.by_dir), None)
        data = self.by_dir.get(scope) if scope is not None else None
        targets, matched = _map_targets(data.get("imports") if data else None, spec)
        if scope is None or not matched:
            return _Entries(missing=(spec,))  # node and jest fail on it
        out = _Entries()
        for target in targets:
            if target.startswith("."):
                out |= _entries_at(scope, [target], [], paths)
            elif not target.startswith("#") and (repo := self.named(target, paths)) is not None:
                out |= repo
        return out

    def elsewhere(self, spec: str, paths: frozenset[str]) -> frozenset[str]:
        """The tree files a bare name may load through `NODE_PATH` or a tsconfig `baseUrl`
        (`roots`) and tsconfig `paths` (`maps`) (P2-15i). Every match counts and none is
        required: each tool that honors them falls back to installed packages, and some
        (jest's option values, vitest) never use tsconfig names unless a loader such as
        `tsconfig-paths/register` is in play, which the scan does not track."""
        if spec in self.found:
            return self.found[spec]
        candidates = [posixpath.join(root, spec) for root in self.roots]
        self.lookups[0] += len(self.roots) + len(self.maps)
        for mapped in self.maps:
            names = mapped.candidates(spec)
            self.lookups[0] += len(names) * len(mapped.bases)
            if self.lookups[0] > MAX_LOOKUPS:
                break
            candidates += [posixpath.join(base, n) for base in mapped.bases for n in names]
        if self.lookups[0] > MAX_LOOKUPS:
            raise _TooMuchError(f"more than {MAX_LOOKUPS} module lookups")
        out: set[str] = set()
        for candidate in candidates:
            target = _inside(candidate)
            if not target or posixpath.dirname(target) not in self.directories:
                continue
            if _is_package_path(target):
                continue
            out.update(_existing(target, paths))
            if (data := self.by_dir.get(target)) is not None:  # a directory with a manifest
                out.update(_package_entries(target, data, ".", paths, as_path=False).files)
        self.found[spec] = frozenset(f for f in out if not f.endswith(_DECLARATIONS))
        return self.found[spec]


def _package_entries(
    directory: str, data: Mapping[str, Any], subpath: str, paths: frozenset[str], *, as_path: bool
) -> _Entries:
    """One package's files for `subpath`. The entries a tool takes decide a block: `exports`'
    targets for the subpath under every condition when it has one (jest, vitest and mocha
    take different conditions), else `main` (or the index file without one), else the
    subpath's file; a path through `node_modules` reads the file or the directory's `main`,
    never `exports`. `main`, `module` and `browser` are read too (vite may take `module`) but
    never stand in for a missing entry."""
    main = data.get("main")
    legacy = [main if isinstance(main, str) else "index"] if subpath == "." else [subpath]
    targets, matched = ([], False) if as_path else _map_targets(data.get("exports"), subpath)
    taken = targets if matched else legacy
    extra = [v for k in ("main", "module", "browser") if isinstance(v := data.get(k), str)]
    extra = extra if subpath == "." else []
    return _entries_at(directory, taken, extra, paths)


def _entries_at(
    directory: str, taken: list[str], extra: list[str], paths: frozenset[str]
) -> _Entries:
    files: set[str] = set()
    missing: list[str] = []
    for name in taken:
        target = _inside(posixpath.join(directory, name) if directory else name)
        exact = (
            _existing(target, paths, ts_sources=False)
            if target and not _is_package_path(target)
            else []
        )
        files.update(exact)
        if not exact:
            missing.append(name)
    for name in extra:
        target = _inside(posixpath.join(directory, name) if directory else name)
        if target and not _is_package_path(target):
            files.update(_existing(target, paths))
    return _Entries(frozenset(files), tuple(missing))


def _map_targets(field_value: Any, subpath: str) -> tuple[list[str], bool]:
    """Every target an `exports` (or `imports`) field gives `subpath`, whatever the
    conditions, and whether it has an entry for it: a string or list for the package itself, a
    map of subpaths (exact, or a `*` pattern), or a map of conditions (nested). `null` exports
    nothing; `types` names no code."""
    value = field_value
    if isinstance(value, dict) and any(isinstance(k, str) and k[:1] in ".#" for k in value):
        if subpath in value:
            return _conditions(value[subpath]), True
        out: list[str] = []
        matched = False
        for key, item in value.items():
            head, star, tail = str(key).partition("*")
            hit = star and subpath.startswith(head) and subpath.endswith(tail)
            if hit and len(subpath) >= len(head) + len(tail):
                middle = subpath[len(head) : len(subpath) - len(tail)]
                out.extend(t.replace("*", middle) for t in _conditions(item))
                matched = True
        return out, matched
    if value is None or subpath != ".":
        return [], False
    return _conditions(value), True


def _conditions(value: Any, depth: int = 0) -> list[str]:
    if depth > MAX_DEPTH:
        raise _TooMuchError(f"an `exports` map nested past {MAX_DEPTH}")
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [t for item in value for t in _conditions(item, depth + 1)]
    if isinstance(value, dict):
        return [
            t for key, item in value.items() if key != "types" for t in _conditions(item, depth + 1)
        ]
    return []  # null: not exported


def _package_specs(key: str, text: str) -> list[str]:
    """The package names a bare option value may load: a jest preset is `<name>/jest-preset`;
    jest tries `jest-environment-<name>`, `jest-runner-<name>` and `jest-sequencer-<name>`
    before the name (jest-resolve's `resolveWithPrefix`); vitest loads
    `vitest-environment-<name>` (or else a root file)."""
    kind = key.lstrip("-@")
    if kind == PRESET_KEY:
        return [f"{text}/jest-preset"]
    if kind in ("testEnvironment", "jest-environment"):
        if text == "node":  # jest depends on this one, so the name alone is never reached
            return ["jest-environment-node"]
        return [f"jest-environment-{text}", text]
    if kind == "runner":
        return [f"jest-runner-{text}", text]
    if kind == "testSequencer":
        return [f"jest-sequencer-{text}", text]
    if kind in ("environment", "vitest-environment"):
        return [f"vitest-environment-{text}"]
    return [text]


def _repo_package(
    config: str,
    key: str,
    text: str,
    packages: _Packages,
    paths: frozenset[str],
    *,
    as_path: bool = False,
) -> _Resolved | None:
    """The repo-package files a bare name loads (`_package_specs`; `#name` through the
    importer's `imports`), or None when it names no package of this repository (node's own
    modules never do). An entry a tool takes that is not in the tree blocks: it is built, so
    what it loads cannot be read. The files the name reaches through `NODE_PATH` or a
    tsconfig's `baseUrl` / `paths` count too, and never block (`_Packages.elsewhere`)."""
    if text.startswith("node:") or text in _BUILTIN_SPECIFIERS:
        return None
    internal = text.startswith("#") and not as_path
    specs = [text] if as_path or internal else _package_specs(key, text)
    try:
        if internal:
            found: list[_Entries] = [packages.internal(config, text, paths)]
        else:
            found = [
                e for s in specs if (e := packages.named(s, paths, as_path=as_path)) is not None
            ]
    except _TooMuchError:
        found, why = [_Entries(missing=(text,))], "an `exports` map nested too deep to read"
    else:
        why = ""
    if not (as_path or internal):
        try:
            found += [_Entries(extra) for s in specs if (extra := packages.elsewhere(s, paths))]
        except _TooMuchError as error:
            found.append(_Entries(missing=(text,), reason=f"too many places to look ({error})"))
    if not found:
        return None
    entries = _Entries()
    for item in found:
        entries |= item
    files = tuple(sorted(entries.files))
    if not entries.missing:
        return _Resolved(files)
    why = why or entries.reason or f"{entries.missing[0]!r} not in the tree (a build output?)"
    message = (
        f"{config}: {key} names {text!r}, code of this repository with {why}; what it "
        "loads is not classified"
    )
    return _Resolved(files, _warning(ScanIssue.WORKSPACE_IMPORT, config, message, key))


def _linked(target: str) -> str | None:
    """The package name and path a tree path through `node_modules` names, when it does:
    `node_modules/@org/a/lib/x.js` -> `@org/a/lib/x.js`."""
    parts = target.split("/")
    if "node_modules" not in parts:
        return None
    rest = parts[len(parts) - parts[::-1].index("node_modules") :]
    return "/".join(rest) if rest else None


# ---- dependency aliases (P2-15i)


def _dependency_specs(data: Mapping[str, Any]) -> Iterator[tuple[str, str]]:
    """(name, spec) for a manifest's dependencies, and for the names its overrides redirect:
    yarn `resolutions`, npm `overrides` (nested) and pnpm `pnpm.overrides`."""
    for field_name in _DEPENDENCY_FIELDS:
        deps = data.get(field_name)
        if isinstance(deps, dict):
            yield from (
                (k, v) for k, v in deps.items() if isinstance(k, str) and isinstance(v, str)
            )
    pnpm = data.get("pnpm")
    for overrides in (
        data.get("resolutions"),
        pnpm.get("overrides") if isinstance(pnpm, dict) else None,
    ):
        if isinstance(overrides, dict):
            yield from (
                (name, v)
                for k, v in overrides.items()
                if isinstance(k, str) and isinstance(v, str) and (name := _override_name(k))
            )
    yield from _npm_overrides(data.get("overrides"), "", 0)


def _npm_overrides(value: Any, parent: str, depth: int) -> Iterator[tuple[str, str]]:
    """npm's `overrides`: a key names a package, `"."` the one it is nested under."""
    if not isinstance(value, dict) or depth > MAX_DEPTH:
        return
    for key, item in value.items():
        name = parent if key == "." else _override_name(key) if isinstance(key, str) else ""
        if not name:
            continue
        if isinstance(item, str):
            yield name, item
        else:
            yield from _npm_overrides(item, name, depth + 1)


def _override_name(key: str) -> str:
    """The package an override key redirects: the last of a yarn path (`**/a`, `a/**/b`,
    `@s/a/@s/b`) or of a pnpm chain (`a>b`), without its version (`b@^1`)."""
    parts = [p for p in key.split(">")[-1].strip().split("/") if p and p != "**"]
    if not parts:
        return ""
    if len(parts) >= 2 and parts[-2].startswith("@"):
        return f"{parts[-2]}/{parts[-1].split('@', 1)[0]}"
    return parts[-1] if parts[-1].startswith("@") else parts[-1].split("@", 1)[0]


def _alias_target(directory: str, spec: str) -> tuple[Literal["dir", "packed", "name"], str] | None:
    """What a dependency spec installs from this repository, declared in `directory`: a
    directory or a tarball in the tree (`file:`, `link:`, `portal:`, a path after
    `workspace:`, or a plain relative path, which npm, yarn and pnpm read as a file spec:
    npm installed `"x": "./tools/x"` as `node_modules/x`), or a package of it by another name
    (pnpm `workspace:<name>@<range>`). None for a registry, git or URL spec (an `npm:` alias
    installs from the registry) and for `workspace:*`, which names the package of the key's own
    name (indexed already)."""
    spec = spec.strip()
    if spec.startswith("workspace:"):
        rest = spec[len("workspace:") :]
        if not rest.startswith((".", "/")):
            match = _WORKSPACE_ALIAS.match(rest)
            return ("name", match.group(1)) if match else None
        path = rest
    elif spec.startswith(_LOCAL_PROTOCOLS):
        path = spec.partition(":")[2]
    elif spec in (".", "..") or spec.startswith(("./", "../")):
        path = spec
    else:
        return None  # also `/x` and `~/x`: outside the tree
    if path.startswith("/"):
        return None  # outside the tree (`file:/opt/x`, `file://...`)
    target = _inside(posixpath.join(directory, path) if directory else path)
    if target is None or _is_package_path(target):
        return None
    return ("packed" if _PACKED.search(target) else "dir"), target


# ---- NODE_PATH (P2-15i)


def _dequote(value: str) -> str:
    """A shell word's text with its quotes removed (`"src":'lib'` -> `src:lib`)."""
    return re.sub(r"""(["'])(.*?)\1""", r"\2", value)


def _assigned(raw: str, *, just: bool = False) -> str:
    """The value of a `.env` line or a make assignment: the quoted text, or the bare text up to a
    `#` (dotenv ends an unquoted value there, and make starts a comment). A quoted text with more
    after it is an expression, returned with its quotes (it is not readable). In a justfile
    (`just`) bare text is an expression, returned as just writes one in a recipe: `{{...}}`."""
    raw = raw.strip()
    if raw[:1] in ("'", '"') and (end := raw.find(raw[0], 1)) > 0:
        rest = raw[end + 1 :].strip()
        return raw[1:end] if not rest or rest.startswith("#") else raw
    value = raw.split("#", 1)[0].strip()
    return f"{{{{{value}}}}}" if just and value else value


def _setting_words(text: str) -> Iterator[tuple[str, str]]:
    """(name, value) for each setting a shell text makes, value unquoted. Read line by line in one
    pass, keeping track of quotes: a setting inside a quoted command (`sh -c 'NODE_PATH=src x'`)
    or argument (`export "NODE_PATH=src"`) ends at that quote. A quote may have opened on an
    earlier line, so the state can be wrong: a value whose end is not certain is returned with a
    character that cannot be read, never cut short, and a `#` starts a comment only when nothing
    before it on the line opens a quote or a substitution."""
    for line in text.split("\n"):
        if _SETTING_NAME.search(line) is None:
            continue
        quote, i, plain = "", 0, True
        while i < len(line):
            char = line[i]
            if (match := _SETTING_NAME.match(line, i)) is not None:
                before = line[match.start() - 1] if match.start() else ""
                around = before if before in ("'", '"') else quote  # `"env 'NODE_PATH=src' x"`
                value, i = _word_value(line, match.end(), around)
                command = before in (" ", "\t", ";", "&", "|", "(")
                if not value and command and around and line[i : i + 1] == around:
                    value = around  # `x" && NODE_PATH="`: an opening quote as likely as a closing
                yield match.group(1), value
                continue
            if char == "\\" and quote != "'":
                i += 2
                continue
            if char in "'\"":
                quote = char if not quote else "" if quote == char else quote
            elif char == "#" and plain and (i == 0 or line[i - 1] in " \t;"):
                break
            plain = plain and char not in "'\"`" and not line.startswith("$(", i)
            i += 1


def _ends_word(line: str, i: int) -> bool:
    """Whether a quote just before `i` can close a word there: past any quotes that follow (they
    may close outer commands), nothing more is joined (`'NODE_PATH='"$DIR"` goes on)."""
    while i < len(line) and line[i] in "'\"\\":
        i += 1
    return i >= len(line) or line[i].isspace() or line[i] in ";&|()<>"


def _word_value(line: str, start: int, quote: str) -> tuple[str, int]:
    """The rest of the shell word at `start`, unquoted, and where it ends; `quote` is the one
    already open. `$(...)`, `${...}`, backticks and just's `{{...}}` are kept whole (one that does
    not close takes the rest of the line). Where the word's end is not certain (a quote that does
    not close, a closing quote with more joined to it, a line continued with `\\`), the character
    is kept, which makes the value unreadable."""
    out: list[str] = []
    i = start
    outer = -1  # where the open quote is next seen, looked up again only once passed
    while i < len(line):
        char = line[i]
        if char.isspace() or char in ";&|()<>":
            break
        if char == quote:
            if not _ends_word(line, i + 1):
                out.append(char)
            break
        if char == "\\":
            if quote and line[i + 1 : i + 2] == quote:  # a command nested in this one
                if i > start:  # `\"NODE_PATH=src\"`: it closes there
                    if not _ends_word(line, i + 2):
                        out.append(quote)
                    break
                end = line.find(char + quote, i + 2)  # `NODE_PATH=\"src\"`: it opens there
                if end < 0:
                    out.append(quote)
                    break
                out.append(line[i + 2 : end])
                i = end + 2
                continue
            out.append(line[i + 1 : i + 2] or char)
            i += 2
            continue
        if char in "'\"":
            end = line.find(char, i + 1)
            if quote and outer <= i:
                outer = line.find(quote, i + 1)
                outer = len(line) if outer < 0 else outer
            if end < 0 or (quote and outer < end):
                out.append(char)
                break
            out.append(line[i + 1 : end])
            i = end + 1
            continue
        if line.startswith("$(", i):
            end = _balanced(line, i + 1)
        elif line.startswith("${", i):
            end = line.find("}", i)
        elif line.startswith("{{", i):
            end = line.find("}}", i) + 1
        elif char == "`":
            end = line.find("`", i + 1)
        else:
            end = i
        end = end if end >= i else len(line)
        out.append(line[i : end + 1])
        i = end + 1
    return "".join(out), i


def _balanced(line: str, start: int) -> int:
    """Where the parenthesis at `start` closes, or -1."""
    depth = 0
    for i in range(start, len(line)):
        depth += {"(": 1, ")": -1}.get(line[i], 0)
        if depth == 0:
            return i
    return -1


def _directories(paths: frozenset[str]) -> frozenset[str]:
    """Every directory holding a tree file, at any depth (`""` is the root)."""
    out: set[str] = {""}
    for path in paths:
        directory = posixpath.dirname(path)
        while directory not in out:
            out.add(directory)
            directory = posixpath.dirname(directory)
    return frozenset(out)


def _setting_entries(name: str, value: str, base: str) -> tuple[list[tuple[int, str]], bool]:
    """The tree paths a setting's value names, resolved from `base` (where the command runs),
    each with the index of its `:`-separated entry, and whether every entry could be read. The
    inherited value (`$NODE_PATH:src`) adds nothing: the sandbox does not set it. `$PWD`,
    `$INIT_CWD`, `$(pwd)`, `` `pwd` `` and make's `$(CURDIR)` start from `base`; an absolute
    entry, or one leaving the tree or going into installed packages, names nothing in it."""
    inherited = re.compile(rf"\A(?:\$\$?(?:{name}|\{{{name}\}})|\$\({name}\))\Z")
    targets: list[tuple[int, str]] = []
    readable = True
    for index, raw in enumerate(value.split(":")):
        entry = raw.strip()
        if not entry or inherited.match(entry):
            continue
        if (cwd := _CWD_VARIABLE.match(entry)) is not None:
            entry = "./" + entry[cwd.end() :].lstrip("/")
        if "{{" in entry or any(char in entry for char in "$`%'\"\\"):
            readable = False
            continue
        if entry.startswith("/"):
            continue
        target = _inside(posixpath.join(base, entry) if base else entry)
        if target is not None and not _is_package_path(target):
            targets.append((index, target))
    return targets, readable


def _moves(text: str, base: str) -> tuple[list[str], bool]:
    """`base`, and every directory a literal `cd`/`pushd` in `text` moves to, from `base` and
    from the directory the previous one reached (`cd a && cd b`): what follows may run there.
    A dynamic or absolute target, or `~`, is not followed. Also whether all were followed (at
    most MAX_MOVES)."""
    out, current = {base: None}, base  # in order, each once
    for match in _CD_TARGET.finditer(text):
        target = _dequote(match.group(1))
        if target.startswith(("-", "/", "~")) or any(char in target for char in "$`%"):
            continue
        for start in dict.fromkeys([base, current]):
            moved = _inside(posixpath.join(start, target) if start else target)
            if moved is not None:
                out[moved] = None
                current = moved
        if len(out) > MAX_MOVES:
            return list(out)[:MAX_MOVES], False
    return list(out), True


@dataclass
class _Settings:
    """What the repository sets, outside its configs, that changes how a bare name resolves."""

    roots: list[str] = field(default_factory=list)  # NODE_PATH and TS_NODE_BASEURL dirs
    base_urls: list[str] = field(default_factory=list)  # TS_NODE_BASEURL dirs (for `paths`)
    projects: list[str] = field(default_factory=list)  # tsconfigs named by setting or flag
    warnings: list[ScanWarning] = field(default_factory=list)


def _resolution_settings(
    tree: TreeReader,
    paths: frozenset[str],
    manifests: Mapping[str, Mapping[str, Any]],
    test_cmd: str | None,
    directories: frozenset[str],
) -> _Settings:
    """Every `NODE_PATH`, `TS_NODE_BASEURL` and `TS_NODE_PROJECT` the repository sets, and
    every tsconfig a `--project`/`--tsconfig`/`-p` flag names (jest's resolver and node's
    `require` search `NODE_PATH`: checked with jest 29.7 and mocha 11.8; tsconfig-paths and
    ts-node read the other two). Read from every package.json script (also inside quoted
    commands, after `cross-env`, `env` or `export`), resolved from its package and from every
    literal directory the script `cd`s to; from shell scripts, Makefiles and justfiles, from
    the root, their directory and where they `cd`; from `.env*` files, from their directory;
    and from the test command the run judges, from the root. A value the scan cannot read
    blocks; a file the host cannot read (a symlink, an encrypted `.env`, one over the size cap)
    is only reported.
    A `NODE_PATH` that a test-named script or the test command sets to a directory holding no
    tree file blocks too: it is a build output, so what tests load from it cannot be read
    (`tsc && NODE_PATH=dist mocha`). More than MAX_SETTINGS settings and flags block."""
    settings = _Settings()
    reported: set[tuple[str, str]] = set()
    count = 0

    def too_many(cost: int) -> bool:
        nonlocal count
        count += cost
        if count > MAX_SETTINGS:
            message = f"more than {MAX_SETTINGS} module settings; the rest were not read"
            report(ScanIssue.TOO_DEEP, "", "NODE_PATH", message)
        return count > MAX_SETTINGS

    def report(kind: ScanIssue, where: str, key: str, message: str) -> None:
        if (where, message) not in reported:
            reported.add((where, message))
            settings.warnings.append(_warning(kind, where, message, key))

    def take(
        name: str, value: str, bases: list[str], where: str, what: str, *, tests: bool
    ) -> None:
        readable = True
        by_entry: dict[int, list[str]] = {}  # each entry, from every place it may resolve from
        for base in bases:
            resolved, ok = _setting_entries(name, value, base)
            readable = readable and ok
            for index, target in resolved:
                by_entry.setdefault(index, []).append(target)
        targets = [t for places in by_entry.values() for t in places]
        if name == "TS_NODE_PROJECT":
            settings.projects += [
                p for t in targets for p in (t, f"{t}/tsconfig.json") if p in paths
            ]
        else:
            settings.roots += targets
        if name == "TS_NODE_BASEURL":
            settings.base_urls += targets
        for places in by_entry.values() if tests and name == "NODE_PATH" else []:
            # an entry blocks only when no place it may resolve from holds a file
            if not any(t in directories for t in places):
                message = (
                    f"{what} sets NODE_PATH to {places[0]!r}, which holds no file in the tree "
                    "(a build output?); what tests load from it is not classified"
                )
                report(ScanIssue.MISSING, where, name, message)
        if not readable:
            message = (
                f"{what} sets {name} to {value!r}, which cannot be read without running it; "
                "the names it resolves are not classified"
            )
            report(ScanIssue.UNREAD_VALUE, where, name, message)

    def bases_of(text: str, starts: list[str], where: str, what: str) -> list[str]:
        found = [_moves(text, start) for start in starts]
        if not all(followed for _, followed in found) and _SETTING_NAME.search(text):
            message = (
                f"{what} moves through more than {MAX_MOVES} directories; not all were followed"
            )
            report(ScanIssue.TOO_DEEP, where, "NODE_PATH", message)
        return list(dict.fromkeys(base for bases, _ in found for base in bases))

    def read_words(text: str, bases: list[str], where: str, what: str, *, tests: bool) -> None:
        for name, value in _setting_words(text):
            if too_many((value.count(":") + 1) * len(bases)):
                return
            take(name, value, bases, where, what, tests=tests)
        for value in dict.fromkeys(_dequote(m.group(1)) for m in _PROJECT_FLAG.finditer(text)):
            if any(char in value for char in "$`%") or value.startswith("/"):
                continue  # a flag's value is read when literal; `-p` is too common to block on
            for base in bases:
                target = _inside(posixpath.join(base, value) if base else value)
                named = [f"{target}/tsconfig.json", target or ""]
                project = next((p for p in named if p.endswith(".json") and p in paths), None)
                if project is None:
                    continue
                if too_many(1):
                    return
                source = tree.read_text(project)  # None: `_tsconfig_maps` reports it
                if source is None or _TSCONFIG_KEYS.search(source):  # not `cp -p data.json x`
                    settings.projects.append(project)

    def read_lines(text: str, bases: list[str], where: str, pattern: re.Pattern[str]) -> None:
        just = _JUST_FILE.match(posixpath.basename(where)) is not None
        for match in pattern.finditer(text):
            value = _assigned(match.group(2), just=just)
            if too_many((value.count(":") + 1) * len(bases)):
                return
            take(match.group(1), value, bases, where, where, tests=False)

    def text_of(path: str) -> str:
        text = tree.read_text(path)
        if text is None:  # a symlink, or an encrypted or binary file: reported, not blocking
            message = f"{path}: could not be read; a NODE_PATH or tsconfig it sets is not read"
            warning = _warning(ScanIssue.UNREADABLE, path, message, "NODE_PATH")
            settings.warnings.append(replace(warning, blocking=False))  # each file: read once
        return text or ""

    for directory, data in sorted(manifests.items()):
        scripts = data.get("scripts")
        if not isinstance(scripts, dict):
            continue
        where = posixpath.join(directory, "package.json") if directory else "package.json"
        for name, script in sorted((k, v) for k, v in scripts.items() if isinstance(v, str)):
            tests = _TEST_SCRIPT_NAME.search(name) is not None
            what = f"{where}: script {name!r}"
            bases = bases_of(script, [directory], where, what)
            read_words(script, bases, where, what, tests=tests)
    for path in sorted(paths):
        basename = posixpath.basename(path)
        if _skipped(path) or _is_fixture(path):
            continue
        here = posixpath.dirname(path)
        if _ENV_FILE.match(basename):
            read_lines(text_of(path), [here], path, _SETTING_LINE)
        elif _SHELL_FILE.match(basename):
            text = text_of(path)
            bases = bases_of(text, ["", here], path, path)
            read_words(text, bases, path, path, tests=False)
            read_lines(text, bases, path, _MAKE_ASSIGNMENT)
    if test_cmd:
        what = "the test command"
        read_words(test_cmd, bases_of(test_cmd, [""], "", what), "", what, tests=True)
    settings.roots = list(dict.fromkeys(settings.roots))
    settings.base_urls = list(dict.fromkeys(settings.base_urls))
    settings.projects = list(dict.fromkeys(settings.projects))
    return settings


# ---- tsconfig `paths` and `baseUrl` (P2-15i)


def _strip_trailing_commas(text: str) -> str:
    """JSON with a comma before a closing `]` or `}` removed outside strings, as TypeScript
    reads tsconfig files."""
    out: list[str] = []
    i = 0
    while i < len(text):
        char = text[i]
        if char == '"':
            end = i + 1
            while end < len(text) and text[end] != '"':
                end += 2 if text[end] == "\\" else 1
            out.append(text[i : end + 1])
            i = end + 1
            continue
        if char == ",":
            j = i + 1
            while j < len(text) and text[j] in " \t\r\n":
                j += 1
            if j < len(text) and text[j] in "]}":
                i += 1
                continue
        out.append(char)
        i += 1
    return "".join(out)


def _read_tsconfig(tree: TreeReader, path: str) -> tuple[Mapping[str, Any], bool]:
    """A tsconfig's data (empty when it cannot be read), and whether it could not be read
    while it may set `paths` or `baseUrl` (then a name it maps may be missed): a file the host
    cannot read as text may, a file that does not parse only when it mentions them."""
    source = tree.read_text(path)
    if source is None:
        return {}, True
    try:
        text = _strip_json_comments(source.removeprefix(_BOM))
        data = json.loads(_strip_trailing_commas(text))
    except (ValueError, RecursionError):
        return {}, _TS_MENTIONS.search(source) is not None
    return (data if isinstance(data, dict) else {}), False


def _extended(here: str, entry: str, paths: frozenset[str]) -> str | None:
    """The tree file a relative `extends` entry names (`./base`, `../tsconfig.base.json`; a
    `.json` is added as TypeScript adds it). A package name is not followed (recorded gap)."""
    if not entry.startswith(("./", "../")):
        return None
    target = _inside(posixpath.join(here, entry) if here else entry)
    if target is None:
        return None
    options = [target] if target.endswith(".json") else [target, f"{target}.json"]
    return next((option for option in options if option in paths), None)


_Effective = tuple[Mapping[str, Any] | None, str, str | None]  # (paths, their directory, base)


def _tsconfig_maps(
    tree: TreeReader,
    paths: frozenset[str],
    projects: Iterable[str] = (),
    base_urls: Iterable[str] = (),
) -> tuple[list[_PathMap], list[str], list[ScanWarning]]:
    """Every tsconfig/jsconfig `paths` entry and `baseUrl` directory in the tree (and in the
    tsconfigs `projects` names, whatever their file name), each file read as TypeScript reads
    it: its own `paths` and `baseUrl`, else those of what it extends (a relative `extends`; in
    a list, a later entry replaces an earlier one). `paths` resolve from the `baseUrl` in
    effect; with none, from the directory of the file that sets them (TypeScript) and from the
    file's own directory (tsconfig-paths 4.2 loaded a root file this way); a `baseUrl` resolves
    from the file that sets it (checked with tsconfig-paths 4). `base_urls` (`TS_NODE_BASEURL`)
    replace a file's `baseUrl` in tsconfig-paths, so `paths` resolve from each of them too.
    Every file counts on its own as well, so a base config's names count from its own
    directory."""
    warnings: list[ScanWarning] = []
    effective: dict[str, _Effective] = {}  # each file is read once: `resolve` memoizes

    def resolve(path: str, stack: frozenset[str]) -> _Effective:
        if path in effective:
            return effective[path]
        data, unreadable = _read_tsconfig(tree, path)
        if unreadable:
            message = (
                f"{path}: a tsconfig that may set `paths` or `baseUrl` could not be read; the "
                "names it maps are not classified"
            )
            warnings.append(_warning(ScanIssue.UNREADABLE, path, message))
        here = posixpath.dirname(path)
        options = data.get("compilerOptions")
        options = options if isinstance(options, dict) else {}
        extends = data.get("extends")
        entries = [extends] if isinstance(extends, str) else extends
        mapping: Mapping[str, Any] | None = None
        from_dir, base = here, None
        for entry in entries if isinstance(entries, list) else []:
            target = _extended(here, entry, paths) if isinstance(entry, str) else None
            if target is None or target in stack or len(stack) > MAX_DEPTH:
                continue
            inherited, inherited_dir, inherited_base = resolve(target, stack | {target})
            if inherited is not None:
                mapping, from_dir = inherited, inherited_dir
            if inherited_base is not None:
                base = inherited_base
        if isinstance(options.get("paths"), dict):
            mapping, from_dir = options["paths"], here
        if isinstance(own := options.get("baseUrl"), str):
            base = _inside(posixpath.join(here, own) if here else own)
            base = _OUTSIDE if base is None else base
        effective[path] = (mapping, from_dir, base)
        return effective[path]

    named = sorted(
        p
        for p in paths
        if _TSCONFIG_NAMES.match(posixpath.basename(p)) and not _skipped(p) and not _is_fixture(p)
    )
    names = list(dict.fromkeys([*named, *projects]))
    if len(names) > MAX_CONFIG_FILES:
        message = f"more than {MAX_CONFIG_FILES} tsconfig files; the rest were not read"
        warnings.append(_warning(ScanIssue.TOO_MANY, "", message))
    mappings: dict[int, tuple[Mapping[str, Any], dict[str, None]]] = {}  # one per file setting it
    bases: list[str] = []
    env_bases = list(base_urls)
    for path in names[:MAX_CONFIG_FILES]:
        mapping, from_dir, base = resolve(path, frozenset({path}))
        if base is None:
            starts = [from_dir, posixpath.dirname(path)]
        elif base == _OUTSIDE:
            starts = []
        else:
            starts = [base]
            bases.append(base)
        if mapping is not None:
            known = mappings.setdefault(id(mapping), (mapping, {}))
            known[1].update(dict.fromkeys([*starts, *env_bases]))
    out: list[_PathMap] = []
    total = 0  # declared targets, so one pattern with a huge list counts for what it is
    for mapping, places in mappings.values():
        shared = tuple(places)  # by the mapping's patterns
        for pattern, targets in mapping.items():
            if not isinstance(targets, list) or pattern.count("*") > 1:
                continue
            found = tuple(target for target in targets if isinstance(target, str))
            total += max(1, len(found))
            if total <= MAX_PATH_ALIASES:
                out.append(_PathMap(shared, pattern, found))
    if total > MAX_PATH_ALIASES:
        message = f"more than {MAX_PATH_ALIASES} tsconfig `paths` targets; the rest were not read"
        warnings.append(_warning(ScanIssue.TOO_DEEP, "", message))
    return out, list(dict.fromkeys(bases)), warnings


def _code_projects(
    evaluator: _Evaluator, node: Node, depth: int = 0, *, whole: bool = False
) -> list[_Value]:
    """The config files a `projects` / `extends` value or a workspace array names: inline
    objects are configs of their own (their options are read in place) and booleans name
    nothing; a constant is followed, and so is what a function of the file returns, called
    (`getProjects()`) or mapped over a list; anything else must be readable as a path. With
    `whole` (in a vite config, whose imports are not followed, and for what a function returns)
    an object must be written out: what it spreads, and its `test`, may not come from elsewhere."""
    whole = whole or evaluator.strict
    if depth > MAX_DEPTH:
        raise _TooMuchError(f"nested deeper than {MAX_DEPTH}")
    evaluator.count()
    node = _unwrapped(node) or node
    if node.type == "object":
        return [evaluator._unread(node)] if whole and _holds_unseen(node, evaluator) else []
    if node.type in ("true", "false", "comment"):
        return []
    if node.type == "array":
        out: list[_Value] = []
        for child in node.named_children:
            out.extend(_code_projects(evaluator, child, depth + 1, whole=whole))
        return out
    if node.type == "call_expression":  # defineProject({...}), defineConfig({...})
        fn, args = node.child_by_field_name("function"), node.child_by_field_name("arguments")
        params = [a for a in args.named_children if a.type != "comment"] if args else []
        name = _text(fn) if fn is not None else ""
        if name in _DEFINE_CALLS and len(params) == 1 and evaluator.is_helper(name):
            return _code_projects(evaluator, params[0], depth + 1, whole=whole)
        prop = fn.child_by_field_name("property") if fn is not None else None
        if prop is not None and _text(prop) == "map" and params:
            fn = params[0]  # what it takes from the list is a parameter: not readable
        if (returned := _returned(evaluator, fn)) is not None:
            return [
                v for r in returned for v in _code_projects(evaluator, r, depth + 1, whole=True)
            ]
    if node.type in ("identifier", "shorthand_property_identifier") and (
        target := evaluator.constants.get(_text(node))
    ):
        if whole and _escapes(evaluator, _text(node)):
            return [evaluator._unread(node)]
        return _code_projects(evaluator, target, depth + 1, whole=whole)
    return evaluator.values(node, depth)


def _holds_unseen(project: Node, evaluator: _Evaluator) -> bool:
    """Whether a project object written in the file takes options from what the scan does not
    see: a spread of anything but the file's own objects, a key it computes, or a `test` or a
    `browser` (whose instances have setup files too) built elsewhere."""
    key = _span(project)
    if key not in evaluator.unseen:
        evaluator.unseen[key] = any(_is_unseen(node, evaluator) for node in _walk(project))
    return evaluator.unseen[key]


def _is_unseen(node: Node, evaluator: _Evaluator) -> bool:
    if node.type == "object":
        spread = any(c.type == "spread_element" for c in node.children)
        return spread and _built_elsewhere(node, evaluator)
    if node.type == "computed_property_name":
        return True
    if node.type == "pair" and _key_name(node.child_by_field_name("key")) in _BROWSER_KEYS:
        value = _unwrapped(node.child_by_field_name("value"))
        parts = value.named_children if value is not None and value.type == "array" else [value]
        return any(
            part is None
            or part.type == "spread_element"
            or (part.type in _BUILT_ELSEWHERE and _built_elsewhere(part, evaluator))
            for part in map(_unwrapped, parts)
        )
    if node.type == "pair" and _key_name(node.child_by_field_name("key")) in SETUP_KEYS:
        value = _unwrapped(node.child_by_field_name("value"))  # a list something may add to
        return (
            value is not None and value.type == "identifier" and _escapes(evaluator, _text(value))
        )
    return _test_built_elsewhere(node, evaluator)


_BROWSER_KEYS: Final = frozenset({"browser", "instances"})


def _exported_objects(evaluator: _Evaluator, exports: list[Node | None]) -> list[Node]:
    """The object literals a config's default exports are made of, spreads of the file's own
    constants included: their `rootDir` is the config's, any other object's a project's."""
    out: list[Node] = []
    seen: set[tuple[int, int]] = set()
    stack = list(exports)
    while stack:
        node = _unwrapped(stack.pop())
        if node is None or _span(node) in seen:
            continue
        seen.add(_span(node))
        if node.type == "object":
            out.append(node)
            parts = [c.named_children[0] for c in node.named_children if c.type == "spread_element"]
            stack.extend(parts)
        elif node.type == "identifier":
            stack.append(evaluator.constants.get(_text(node)))
        elif node.type == "call_expression":
            args = node.child_by_field_name("arguments")
            stack.extend(args.named_children if args is not None else [])
        else:
            stack.extend(_returned(evaluator, node) or [])
    return out


def _returned(evaluator: _Evaluator, node: Node | None) -> list[Node] | None:
    """What a function written in the file, in place or by name, may return; None when it is not
    one, or not one that returns a value directly (`async`)."""
    node = _unwrapped(node)
    if node is not None and node.type == "identifier":
        node = _unwrapped(evaluator.constants.get(_text(node)))
    if node is None or node.type not in _FUNCTIONS or node.children[0].type == "async":
        return None
    key = _span(node)
    if key not in evaluator.returned:
        body = node.child_by_field_name("body")
        block = body is not None and body.type == "statement_block"
        found = _returns(body) if body is not None and block else [body]
        evaluator.returned[key] = [r for r in found if r is not None] or None
    return evaluator.returned[key]


#: TypeScript and grouping around a value that do not change it.
_WRAPPERS: Final = frozenset(
    {"parenthesized_expression", "as_expression", "satisfies_expression", "non_null_expression"}
)


def _unwrapped(node: Node | None) -> Node | None:
    """`node` without the parentheses and type assertions around it."""
    while node is not None and node.type in _WRAPPERS and node.named_children:
        node = node.named_children[0]
    return node


#: Value shapes that are built from something else (vite `test` sections).
_BUILT_ELSEWHERE: Final = frozenset(
    {
        "identifier",
        "call_expression",
        "member_expression",
        "subscript_expression",
        "await_expression",
        "ternary_expression",
        "binary_expression",
        "new_expression",
    }
)

#: Helpers that return their one argument unchanged (vitest, vite).
_DEFINE_CALLS: Final = frozenset(
    {"defineWorkspace", "defineProject", "defineConfig", "mergeConfig"}
)


def _workspace_array(node: Node) -> Node | None:
    """The array a vitest workspace file exports: `export default [...]`,
    `export default defineWorkspace([...])`, `module.exports = [...]`."""
    if node.type == "export_statement":
        if not any(c.type == "default" for c in node.children):
            return None
        value = node.child_by_field_name("value") or next(
            (c for c in node.named_children if c.type not in ("comment", "decorator")), None
        )
    elif node.type == "assignment_expression" and _text(
        node.child_by_field_name("left") or node
    ) in ("module.exports", "exports.default"):
        value = node.child_by_field_name("right")
    else:
        return None
    while value is not None and value.type == "call_expression":
        fn, args = value.child_by_field_name("function"), value.child_by_field_name("arguments")
        params = [a for a in args.named_children if a.type != "comment"] if args else []
        if fn is None or _text(fn) not in _DEFINE_CALLS or len(params) != 1:
            return value  # built by a call the scan cannot read: it blocks
        value = params[0]
    return value


#: Imports that make a config vite's or vitest's, whatever its file name.
_VITE_MODULES: Final = frozenset({"vite", "vitest", "vitest/config"})
_FUNCTIONS: Final = frozenset(
    {"arrow_function", "function_expression", "function", "function_declaration"}
)
_NESTED_SCOPES: Final = _FUNCTIONS | {"method_definition", "class_body"}


def _default_export(node: Node) -> Node | None:
    """The value of `export default x`, `export { x as default }` or `module.exports = x` at
    `node`, else None. A re-export (`export { default } from './base'`) gives the export
    statement itself: a value built elsewhere. (`export * from` never carries a default.)"""
    if node.type == "export_statement":
        if any(c.type == "default" for c in node.children):
            return node.child_by_field_name("value") or next(
                (c for c in node.named_children if c.type not in ("comment", "decorator")), None
            )
        return None
    if node.type == "export_specifier":
        name, alias = node.child_by_field_name("name"), node.child_by_field_name("alias")
        if _text(alias or name or node) != "default":
            return None
        statement = node.parent.parent if node.parent is not None else None
        if statement is not None and statement.child_by_field_name("source") is not None:
            return statement
        return name
    if node.type == "assignment_expression" and _text(node.child_by_field_name("left") or node) in (
        "module.exports",
        "exports.default",
        "module.exports.default",
    ):
        return node.child_by_field_name("right")
    return None


def _returns(body: Node) -> list[Node | None]:
    """What a function body returns, not counting functions declared inside it."""
    out: list[Node | None] = []
    stack = list(body.named_children)
    while stack:
        node = stack.pop()
        if node.type == "return_statement":
            out.append(next((c for c in node.named_children if c.type != "comment"), None))
        elif node.type not in _NESTED_SCOPES:
            stack.extend(node.named_children)
    return out


def _built_elsewhere(node: Node | None, evaluator: _Evaluator, depth: int = 0) -> bool:
    """Whether a vite config's exported value may hold a `test` section the scan does not
    see: anything but object literals, through `defineConfig`, `mergeConfig`, a same-file
    constant, or a function returning such objects. What an object spreads is judged the same
    way. The default export of another vite config, found by name, is read there
    (`evaluator.vite_bases`): it is recorded as used, for its paths to count from here."""
    node = _unwrapped(node)
    if node is None or depth > MAX_DEPTH:
        return True
    kind = node.type
    if kind == "object":
        spread = [c.named_children[0] for c in node.named_children if c.type == "spread_element"]
        return any(_built_elsewhere(s, evaluator, depth + 1) for s in spread)
    if kind == "binary_expression":  # `...(on && {...})`: a falsy left side spreads nothing
        operator = node.child_by_field_name("operator")
        right = node.child_by_field_name("right")
        return (
            operator is None
            or _text(operator) != "&&"
            or _built_elsewhere(right, evaluator, depth + 1)
        )
    if kind == "member_expression":  # `...base.test`, the section the base writes out
        base, prop = node.child_by_field_name("object"), node.child_by_field_name("property")
        return (
            base is None
            or prop is None
            or _text(prop) != "test"
            or _text(base) not in evaluator.vite_bases
            or _built_elsewhere(base, evaluator, depth + 1)
        )
    if kind == "ternary_expression":  # either branch may be taken
        branches = [node.child_by_field_name(n) for n in ("consequence", "alternative")]
        return any(_built_elsewhere(b, evaluator, depth + 1) for b in branches)
    if kind in ("identifier", "shorthand_property_identifier"):
        name = _text(node)
        if _escapes(evaluator, name):  # `merge(c, x)`, `const b = c`
            return True
        if name in evaluator.vite_bases and name not in evaluator.changed:
            evaluator.used_bases.add(evaluator.vite_bases[name])
            return False
        if name not in evaluator.elsewhere:
            evaluator.elsewhere[name] = True  # while it is read: a cycle is not readable
            constant = evaluator.constants.get(name)
            evaluator.elsewhere[name] = constant is None or _built_elsewhere(
                constant, evaluator, depth + 1
            )
        return evaluator.elsewhere[name]
    if kind == "call_expression":
        fn, args = node.child_by_field_name("function"), node.child_by_field_name("arguments")
        params = [a for a in args.named_children if a.type != "comment"] if args else []
        name = _text(fn).rsplit(".", 1)[-1] if fn is not None else ""
        if fn is None or not evaluator.is_helper(_text(fn)):
            return True  # a function of this repository by that name
        if name == "mergeConfig" and params:
            return any(_built_elsewhere(p, evaluator, depth + 1) for p in params)
        if name != "defineConfig" or len(params) != 1:  # `defineConfig`, `vite.defineConfig`
            return True  # `require('./shared')`, `merge(base, ...)`
        return _built_elsewhere(params[0], evaluator, depth + 1)
    if kind in _FUNCTIONS:
        body = node.child_by_field_name("body")
        if body is None or body.type != "statement_block":  # `() => ({ ... })`
            return _built_elsewhere(body, evaluator, depth + 1)
        returned = _returns(body)
        return not returned or any(_built_elsewhere(r, evaluator, depth + 1) for r in returned)
    return True


def _test_built_elsewhere(node: Node, evaluator: _Evaluator) -> bool:
    """Whether `node` is a vite config's `test` key (`test: x` or `{ test }`) whose value is
    not written out in this file. A vite config is app code and its imports are not followed,
    so its test section must be; a regex or a string under `test` is a plugin's option, not
    vitest's section."""
    if node.type == "pair" and _key_name(node.child_by_field_name("key")) == "test":
        value = _unwrapped(node.child_by_field_name("value"))
    elif node.type == "shorthand_property_identifier" and _text(node) == "test":
        value = node
    else:
        return False
    return value is None or (
        value.type in _BUILT_ELSEWHERE | {"object", "shorthand_property_identifier"}
        and _built_elsewhere(value, evaluator)
    )


def _vite_bases(root: Node, evaluator: _Evaluator) -> dict[str, str]:
    """The names a vite config gives other vite configs' default exports (`import base from
    './vite.config.js'`, `const base = require(...)`), with their specifiers. Only files the
    scan finds and reads by name count, and only a name nothing else in the file declares (a
    parameter, say)."""
    out: dict[str, str] = {}
    for node in _walk(root):
        name: Node | None = None
        source: Node | None = node
        if node.type == "import_statement" and not _type_only(node):
            clause = next((c for c in node.children if c.type == "import_clause"), None)
            children = clause.named_children if clause is not None else []
            name = next((c for c in children if c.type == "identifier"), None)
        elif node.type == "variable_declarator":
            name, source = node.child_by_field_name("name"), node.child_by_field_name("value")
            if source is not None and source.type != "call_expression":
                continue
        spec = _imported(source) if name is not None and source is not None else None
        if name is None or spec is None or not spec.startswith("."):
            continue
        file = posixpath.basename(spec)
        file = file if file.endswith(EXTENSIONS) else f"{file}.js"
        if _VITE_NAMES.match(file) and len(evaluator.declared.get(_text(name), [])) == 1:
            out[_text(name)] = spec
    return out


def _outer(node: Node) -> tuple[Node, Node | None]:
    """`node` with the parentheses and type assertions around it, and what holds that."""
    while node.parent is not None and node.parent.type in _WRAPPERS:
        node = node.parent
    return node, node.parent


def _escapes(evaluator: _Evaluator, name: str) -> bool:
    """Whether something in the file may change the object `name` holds. It may not when every
    mention of the name is one of the uses `_is_kept` knows; any other counts as a change."""
    if name not in evaluator.kept:
        evaluator.kept[name] = False  # while it is judged: a cycle is not known to be harmless
        evaluator.kept[name] = all(_is_kept(evaluator, use) for use in evaluator.uses.get(name, []))
    return not evaluator.kept[name]


def _is_kept(evaluator: _Evaluator, node: Node, depth: int = 0) -> bool:
    """Whether the object `node` gives is only declared or exported here, or goes into something
    that is itself kept: an object spreading it or holding it as `test` or a project, a
    `defineConfig` / `mergeConfig` call, a name, a function's result. A copy holds the same
    `test`, so a value is followed to its end. Also when only another option than those the
    scan reads is taken from it."""
    node, holder = _outer(node)
    if holder is None or depth > MAX_DEPTH:
        return False
    kind = holder.type
    if kind == "variable_declarator":
        name = holder.child_by_field_name("name")
        if name is None or name == node:
            return name is not None
        copied = _unwrapped(node)  # a plain alias (`const b = base`) is not followed
        made = copied is not None and copied.type in ("object", "call_expression")
        return made and name.type == "identifier" and not _escapes(evaluator, _text(name))
    if kind in _DECLARING:
        return True
    if kind == "function_declaration":
        return holder.child_by_field_name("name") == node
    if kind == "spread_element":
        return _is_spread_kept(evaluator, holder, depth)
    if kind == "export_statement":
        return True
    if kind == "assignment_expression":
        return holder.child_by_field_name("right") == node and _default_export(holder) is not None
    if kind == "member_expression":
        prop = holder.child_by_field_name("property")
        outer, user = _outer(holder)
        if user is None or prop is None or user.child_by_field_name("function") == outer:
            return False  # `base.extend(x)` may change `base`
        sensitive = _text(prop) in _HELD_KEYS
        if sensitive:  # `...base.test`
            return user.type == "spread_element" and _is_spread_kept(evaluator, user, depth)
        return True
    if kind == "object":  # `{ projects }`
        return _text(node) in _HELD_KEYS and _is_kept(evaluator, holder, depth + 1)
    if kind == "pair":
        key = _key_name(holder.child_by_field_name("key"))
        into = holder.parent
        return key in _HELD_KEYS and into is not None and _is_kept(evaluator, into, depth + 1)
    if kind == "ternary_expression":
        branch = holder.child_by_field_name("condition") != node
        return branch and _is_kept(evaluator, holder, depth + 1)
    if kind == "binary_expression":
        right = holder.child_by_field_name("right") == node
        return right and _is_kept(evaluator, holder, depth + 1)
    if kind == "array":
        return _is_kept(evaluator, holder, depth + 1)
    if kind == "arguments":
        call = holder.parent
        fn = call.child_by_field_name("function") if call is not None else None
        called = _text(fn) if fn is not None else ""
        helper = called.rsplit(".", 1)[-1] in _DEFINE_CALLS and evaluator.is_helper(called)
        return helper and call is not None and _is_kept(evaluator, call, depth + 1)
    if kind == "return_statement" or kind in _FUNCTIONS:
        function: Node | None = holder
        while function is not None and function.type not in _NESTED_SCOPES:
            function = function.parent
        return function is not None and _is_read(evaluator, function, depth + 1)
    return False


def _is_spread_kept(evaluator: _Evaluator, spread: Node, depth: int) -> bool:
    into = spread.parent
    return into is not None and into.type == "object" and _is_kept(evaluator, into, depth + 1)


def _is_read(evaluator: _Evaluator, function: Node, depth: int) -> bool:
    """Whether what `function` returns is only used as `_is_kept` allows: it is the config, or
    every mention of its name calls it, or maps it over a list, in such a place."""
    if function.type == "function_declaration":
        names = [function.child_by_field_name("name")]
    else:
        outer, holder = _outer(function)
        if holder is None or holder.type != "variable_declarator":
            return _is_applied(evaluator, outer, depth)
        names = [holder.child_by_field_name("name")]
    uses = [u for n in names if n is not None for u in evaluator.uses.get(_text(n), []) if u != n]
    key = _span(function)
    if key in evaluator.reading:
        return evaluator.reading[key]
    evaluator.reading[key] = False
    evaluator.reading[key] = all(_is_applied(evaluator, use, depth) for use in uses)
    return evaluator.reading[key]


def _is_applied(evaluator: _Evaluator, node: Node, depth: int) -> bool:
    node, holder = _outer(node)
    if holder is None or depth > MAX_DEPTH:
        return False
    if holder.type == "call_expression":  # `f()`
        return _is_kept(evaluator, holder, depth + 1)
    if holder.type == "arguments" and holder.parent is not None:
        fn = holder.parent.child_by_field_name("function")
        prop = fn.child_by_field_name("property") if fn is not None else None
        if prop is not None and _text(prop) == "map":  # `list.map(f)`
            return _is_kept(evaluator, holder.parent, depth + 1)
    return _is_kept(evaluator, node, depth + 1)  # the exported function


#: Options holding what the scan reads: code to load, or objects and lists that name it.
_HELD_KEYS: Final = _ASSIGNED_KEYS | {"test", "browser", "instances"}
#: Where a name is declared rather than used.
_DECLARING: Final = frozenset(
    {"import_clause", "import_specifier", "namespace_import", "import_require_clause"}
    | {"export_specifier", "class_declaration"}
)


def _in_plugins(node: Node) -> bool:
    """Whether `node` is inside a vite config's `plugins` list (`tsconfigPaths({ projects })`),
    whose options are the plugins' own."""
    current = node.parent
    while current is not None:
        if current.type == "pair" and _key_name(current.child_by_field_name("key")) == "plugins":
            return True
        current = current.parent
    return False


def _in_test(node: Node) -> bool:
    """Whether `node` is inside a vitest `test` section: under a `test:` key, or in a
    `x.test.projects` member chain."""
    current: Node | None = node
    while current is not None:
        if current.type == "pair" and _key_name(current.child_by_field_name("key")) == "test":
            return True
        if current.type == "member_expression" and "test" in _text(current).split("."):
            return True
        current = current.parent
    return False


def _from_code(
    source: str,
    path: str,
    found: _Found,
    *,
    follow_imports: bool,
    vite: bool = False,
    workspace: bool = False,
    mocha: bool = False,
) -> None:
    """Reads a jest/vitest config, or with `mocha` a `.mocharc.js`, whose own option names
    (`_MOCHA_KEYS`) are read instead and stored under their canonical names."""
    keys: frozenset[str] = frozenset(_MOCHA_KEYS) if mocha else SETUP_KEYS | REPORTER_KEYS
    assigned = keys if mocha else _ASSIGNED_KEYS | REPORTER_KEYS
    parser = tslp.get_parser(_language(path))
    root = parser.parse(source.encode("utf-8")).root_node
    evaluator = _Evaluator(root)
    read: set[tuple[int, int]] = set()  # the setup-option names that were read
    workspace = workspace or _WORKSPACE_NAMES.match(posixpath.basename(path)) is not None
    #: In a vite/vitest config, `projects` / `workspace` / `extends` are a plugin's options
    #: inside the `plugins` list (vite-tsconfig-paths' `projects` names tsconfig files), unless
    #: inside `test` or a workspace file; anywhere else they are vitest's.
    vitest_family = (
        vite
        or _VITEST_NAMES.match(posixpath.basename(path)) is not None
        or any(
            _imported(n) in _VITE_MODULES
            for n in _walk(root)
            if n.type in ("import_statement", "call_expression")
        )
    )

    def is_project_key(key: str | None, node: Node) -> bool:
        return key in PROJECT_KEYS and (
            not vitest_family or workspace or _in_test(node) or not _in_plugins(node)
        )

    evaluator.strict = vite
    if vite:
        evaluator.vite_bases = _vite_bases(root, evaluator)
    exports = 0
    for node in _walk(root):
        if workspace and (array := _workspace_array(node)) is not None:
            found.add_project("projects", _code_projects(evaluator, array))
        exported = _default_export(node) if vite else None
        if exported is not None:
            exports += 1
            if _built_elsewhere(exported, evaluator):
                found.mentions.append("test")  # its test section may be in what it is built from
        if vite and (_test_built_elsewhere(node, evaluator) or _changes_exports(node)):
            found.mentions.append("test")
    if vite and not exports:  # vite loads the default export: one the scan cannot find
        found.mentions.append("test")
    own_roots = {
        _span(pair)
        for exported in _exported_objects(evaluator, [_default_export(n) for n in _walk(root)])
        for pair in exported.named_children
    }
    for node in _walk(root):
        key: str | None = None
        key_node: Node | None = None
        values: list[Node] = []
        if node.type == "pair":
            key_node = node.child_by_field_name("key")
            key = _key_name(key_node)
            value = node.child_by_field_name("value")
            values = [value] if value is not None else []
        elif node.type == "shorthand_property_identifier":
            key, key_node, values = _text(node), node, [node]
        elif node.type == "assignment_expression":
            left = node.child_by_field_name("left")
            key = _member_key(left, assigned)
            if key is not None:
                key_node = left
                right = node.child_by_field_name("right")
                values = [right] if right is not None else []
        elif node.type in ("import_statement", "export_statement"):  # `export ... from 'x'` too
            spec = _imported(node)
            if follow_imports and spec is not None and not _type_only(node):
                _follow_import(found, [_Name(spec)])
        elif node.type == "call_expression":
            spec = _imported(node)
            if spec is not None:
                if follow_imports:
                    _follow_import(found, [_Name(spec)])
            elif (argument := _import_argument(node)) is not None:
                if follow_imports:  # a computed name: follow what can be read, block on the rest
                    _follow_import(found, evaluator.values(argument), computed=True)
            else:
                fn = node.child_by_field_name("function")
                prop = fn.child_by_field_name("property") if fn is not None else None
                if fn is not None and prop is not None and _text(prop) in ("push", "unshift"):
                    target = fn.child_by_field_name("object")
                    key = _member_key(target, keys if mocha else keys | PROJECT_KEYS)
                    key_node = target
                    args = node.child_by_field_name("arguments")
                    values = [a for a in args.named_children if a.type != "comment"] if args else []
        if key is None or key_node is None:
            continue
        if key in keys:
            read.add(_span(key_node))
            if (inner := _member_name(key_node)) is not None:
                read.add(_span(inner))
            for value_node in values:
                if key in REPORTER_KEYS:
                    found.add(key, _reporter_values(evaluator, value_node))
                else:
                    found.add(_MOCHA_KEYS[key] if mocha else key, evaluator.values(value_node))
        elif mocha:
            continue  # jest's and vitest's keys mean nothing to mocha
        elif key == VITEST_ENVIRONMENT_KEY and vitest_family and _in_test(key_node):
            for value_node in values:  # vitest's `test.environment`
                found.add(key, evaluator.values(value_node))
        elif key in ROOT_KEYS:
            for value_node in values:
                own = node.type == "assignment_expression" or _span(node) in own_roots
                found.add_root(evaluator.values(value_node), own=own)
        elif key == PRESET_KEY:
            for value_node in values:
                found.add_follow(key, evaluator.values(value_node))
        elif is_project_key(key, key_node):
            read.add(_span(key_node))
            found.has_projects = found.has_projects or key == "projects"
            if (inner := _member_name(key_node)) is not None:
                read.add(_span(inner))
            for value_node in values:
                found.add_project(key, _code_projects(evaluator, value_node))
    if evaluator.used_bases:  # read by name; here so that its paths count from here too
        found.vite_bases = sorted(evaluator.used_bases)
        found.add_follow("import", [_Here(spec) for spec in found.vite_bases])
    for node in _walk(root):
        if node.type in ("property_identifier", "shorthand_property_identifier", "string"):
            name = _string(node) if node.type == "string" else _text(node)
            if name is None or _span(node) in read:
                continue
            if mocha and node.type == "string" and not _is_key(node):
                continue  # a value (`reporter: 'spec'`), not a computed option name
            if name in keys or (
                not mocha and name in _UNREAD_PROJECT_KEYS and is_project_key(name, node)
            ):
                found.mentions.append(name)


def _is_key(node: Node) -> bool:
    """Whether a string is used as a key: a pair's key, a computed key or a subscript."""
    parent = node.parent
    key = parent.child_by_field_name("key") if parent is not None else None
    in_brackets = parent is not None and parent.type in (
        "computed_property_name",
        "subscript_expression",
    )
    return in_brackets or (key is not None and _span(key) == _span(node))


def _reporter_values(evaluator: _Evaluator, node: Node) -> list[_Value]:
    """jest's coverage reporters in code: each element a name or `[name, options]`."""
    if node.type != "array":
        return evaluator.values(node)
    out: list[_Value] = []
    for item in node.named_children:
        if item.type == "comment":
            continue
        if item.type == "array":
            first = next((c for c in item.named_children if c.type != "comment"), None)
            out.extend(evaluator.values(first) if first is not None else [_Unread(_text(item))])
        else:
            out.extend(evaluator.values(item))
    return out


# ---------------------------------------------------------------- resolving names to tree files


def _inside(path: str) -> str | None:
    """`path` normalized, or None when it leaves the tree."""
    if not path or path.startswith("/"):
        return None
    normal = posixpath.normpath(path)
    if normal == ".." or normal.startswith("../"):
        return None
    return "" if normal == "." else normal


def _existing(
    candidate: str, paths: frozenset[str], *, preset: bool = False, ts_sources: bool = True
) -> list[str]:
    """What node, jest or vitest may load for `candidate`: the file, the file plus an
    extension, or the directory's index file (for a jest preset, also the directory's
    `jest-preset` file), and with `ts_sources` the TypeScript source of an emitted name. Every
    match counts: the tools try extensions in different orders (jest a preset's `.json`
    first, a module's `.mjs` before `.ts`)."""
    stems = [candidate, f"{candidate}/index"]
    if preset:
        stems.append(f"{candidate}/jest-preset")
    options = [candidate, *(stem + e for stem in stems for e in EXTENSIONS)]
    stem, ext = posixpath.splitext(candidate)
    options.extend(stem + e for e in _TS_SOURCES.get(ext, ()) if ts_sources)
    return [option for option in dict.fromkeys(options) if option in paths]


@dataclass(frozen=True)
class _Resolved:
    files: tuple[str, ...]
    warning: ScanWarning | None = None


def _anywhere(rest: str, paths: frozenset[str]) -> list[str]:
    """Every tree file `<rootDir>/rest` could be, whatever the root: used for presets and the
    modules they load, whose `<rootDir>` is the root of whichever project uses them."""
    rest = posixpath.normpath(rest)
    if rest.startswith(("../", "/")) or rest in ("", ".", ".."):
        return []
    stems = [rest, f"{rest}/index"]
    options = {rest, *(stem + e for stem in stems for e in EXTENSIONS)}
    return sorted(p for p in paths if p in options or any(p.endswith("/" + o) for o in options))


def _resolve(
    config: str,
    key: str,
    value: _Value,
    roots: list[str],
    paths: frozenset[str],
    *,
    anywhere: bool = False,
    packages: _Packages | None = None,
) -> _Resolved:
    """The tree files one value of one option names. With `anywhere` (a preset, or a module a
    config loads), a `<rootDir>` or `./` option value is also looked up under every directory:
    jest resolves both from the root of whichever project uses the preset. A `require`/`import`
    is not: node resolves it next to the file. A bare name is also looked up among `packages`,
    the repository's own (`_repo_package`); every match counts."""
    here = posixpath.dirname(config)
    if isinstance(value, _Unread):
        return _Resolved(
            (),
            _warning(
                ScanIssue.UNREAD_VALUE,
                config,
                f"{config}: {key} is not a plain path ({value.snippet}); "
                "what it loads is not classified",
                key,
            ),
        )
    text = value.text.strip()
    if isinstance(value, _Here):
        bases, rest, is_path = [here], text, True
    elif text.startswith("<rootDir>"):
        bases, rest, is_path = [*roots, here], text[len("<rootDir>") :].lstrip("/"), True
    else:
        bases, rest = [here, *roots], text
        is_path = text.startswith(("./", "../", "/"))
    outside = rest.startswith("/")
    found: list[str] = []
    linked: list[str] = []  # paths through `node_modules` that may be a linked repo package
    for base in [] if outside else dict.fromkeys(bases):
        target = _inside(posixpath.join(base, rest) if base else rest)
        if target is None:
            outside = True
        elif target:
            found.extend(_existing(target, paths, preset=key == PRESET_KEY))
            if (spec := _linked(target)) is not None:
                linked.append(spec)
    if anywhere and key != "import" and not outside and text.startswith(("<rootDir>", "./")):
        found.extend(_anywhere(rest, paths))  # every project using it, not only the nearest
    repos: list[_Resolved | None] = []
    if packages is not None:
        if not is_path:
            repos.append(_repo_package(config, key, text, packages, paths))
        repos += [_repo_package(config, key, s, packages, paths, as_path=True) for s in linked]
    for repo in repos:
        if repo is not None:
            found.extend(repo.files)
            if repo.warning is not None:
                return _Resolved(tuple(sorted(set(found))), repo.warning)
    if found:
        return _Resolved(tuple(sorted(set(found))))
    if outside:
        message = f"{config}: {key} names {text!r}, outside the tree; ignored"
        return _Resolved((), _warning(ScanIssue.OUTSIDE, config, message, key))
    if _is_package_path(rest):
        return _Resolved(())  # installed package code (`<rootDir>/node_modules/...`)
    if is_path:
        message = f"{config}: {key} names {text!r}, which is not in the tree"
        return _Resolved((), _warning(ScanIssue.MISSING, config, message, key))
    return _Resolved(())  # a package name (`@testing-library/jest-dom`, `ts-jest`)


def _ancestors(directory: str) -> list[str]:
    """`directory` and every directory above it, up to the tree's root (`""`)."""
    out = [directory]
    while out[-1]:
        out.append(posixpath.dirname(out[-1]))
    return out


def _reporter_files(config: str, name: str, paths: frozenset[str]) -> list[str]:
    """The tree files a coverage reporter's name reaches from istanbul-reports' own `lib`
    directory (`../../../tools/cov.js`), in any `node_modules` above the config."""
    out: list[str] = []
    for base in _ancestors(posixpath.dirname(config)):
        target = _inside(posixpath.join(base, _REPORTERS_LIB, name))
        if target and not _is_package_path(target):
            out.extend(_existing(target, paths))
    return out


def _is_package_path(path: str) -> bool:
    """A path into installed packages, which are not repo files (as for `--showConfig`)."""
    parts = posixpath.normpath(path).split("/")
    return "node_modules" in parts or parts[0] == ".yarn"


def _glob_regex(pattern: str) -> re.Pattern[str]:
    """A path glob as jest and vitest write them: `**` crosses directories, `*` and `?` do
    not, `{a,b}` alternates, `[...]` is a class (`[!...]` negated)."""
    out: list[str] = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:[^/]+/)*")
            i += 3
            continue
        if pattern.startswith("**", i):
            out.append(".*")
            i += 2
            continue
        c = pattern[i]
        if c == "*":
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif c == "{" and (end := pattern.find("}", i)) != -1:
            options = pattern[i + 1 : end].split(",")
            out.append("(?:" + "|".join(re.escape(o) for o in options) + ")")
            i = end + 1
            continue
        elif c == "[" and (end := pattern.find("]", i)) > i + 1:
            body = pattern[i + 1 : end]
            negated = body[0] in "!^"
            members = re.escape(body[1:] if negated else body).replace("\\-", "-")
            out.append(f"[{'^/' if negated else ''}{members}]")
            i = end + 1
            continue
        else:
            out.append(re.escape(c))
        i += 1
    return re.compile("".join(out))


def _resolve_project(
    config: str, key: str, value: _Value, roots: list[str], paths: frozenset[str]
) -> _Resolved:
    """The config files a `projects` / `extends` / workspace entry names. A directory names
    nothing more: the configs in it are found by name. A glob is matched against the tree."""
    if isinstance(value, _Unread):
        return _Resolved(
            (),
            _warning(
                ScanIssue.UNREAD_VALUE,
                config,
                f"{config}: {key} is not a plain path ({value.snippet}); "
                "the configs it names are not read",
                key,
            ),
        )
    text = value.text.strip()
    if text.startswith("!"):  # a negated glob excludes; it names nothing
        return _Resolved(())
    if key == "extends" and not text.startswith((".", "/", "<rootDir>")):
        # vitest resolves a string `extends` as a path from the config's directory
        # (`configs/base.ts`); when there is no such file it is a plugin option's name
        # (`plugin:react/recommended`), which names nothing.
        target = _inside(posixpath.join(posixpath.dirname(config), text))
        return _Resolved(tuple(_existing(target, paths)) if target else ())
    if _UNSUPPORTED_GLOB.search(text):
        message = f"{config}: {key} names {text!r}, a glob form the scan does not expand"
        return _Resolved((), _warning(ScanIssue.UNREAD_VALUE, config, message, key))
    here = posixpath.dirname(config)
    if isinstance(value, _Here):
        bases, rest = [here], text
    elif text.startswith("<rootDir>"):
        bases, rest = [*roots, here], text[len("<rootDir>") :].lstrip("/")
    else:
        bases, rest = [here, *roots], text
    found: set[str] = set()
    named_any = False
    for base in dict.fromkeys(bases):
        target = _inside(posixpath.join(base, rest) if base else rest)
        if target is None:
            message = f"{config}: {key} names {text!r}, outside the tree; ignored"
            return _Resolved((), _warning(ScanIssue.OUTSIDE, config, message, key))
        if _GLOB_CHARS.search(rest):
            matcher = _glob_regex(target)
            found.update(p for p in paths if matcher.fullmatch(p))
            named_any = True  # a glob that matches nothing names nothing
        elif target == "" or any(p.startswith(target + "/") for p in paths):
            named_any = True  # a directory: its configs are found by name
        else:
            hits = _existing(target, paths)
            found.update(hits)
            named_any = named_any or bool(hits)
    if found or named_any or _is_package_path(rest):
        return _Resolved(tuple(sorted(found)))
    message = f"{config}: {key} names {text!r}, which is not in the tree"
    return _Resolved((), _warning(ScanIssue.MISSING, config, message, key))


# ---------------------------------------------------------------- mocha


def _spec_files(
    config: str, key: str, pattern: str, cwds: list[str], paths: frozenset[str]
) -> _Resolved:
    """The test files a mocha spec names, from each directory mocha may run in: a file, every
    file under a directory, or a glob's matches. One that matches nothing names nothing:
    mocha warns and runs the rest."""
    if _UNSUPPORTED_GLOB.search(pattern):
        message = f"{config}: {key} names {pattern!r}, a glob form the scan does not expand"
        return _Resolved((), _warning(ScanIssue.UNREAD_VALUE, config, message, key))
    found: set[str] = set()
    for base in cwds:
        target = _inside(posixpath.join(base, pattern) if base else pattern)
        if target is None:
            continue  # outside the tree: not a repo file
        if _GLOB_CHARS.search(target):
            matcher = _glob_regex(target)
            found.update(p for p in paths if matcher.fullmatch(p))
        elif target in paths:
            found.add(target)
        elif hits := {target + e for e in EXTENSIONS} & paths:
            found.update(hits)  # mocha tries the path with its extensions (`test/setup`)
        else:
            prefix = f"{target}/" if target else ""
            found.update(p for p in paths if p.startswith(prefix))
    return _Resolved(tuple(sorted(p for p in found if not _is_package_path(p))))


def _mocha_resolve(
    config: str,
    key: str,
    value: _Value,
    cwds: list[str],
    paths: frozenset[str],
    packages: _Packages,
) -> _Resolved:
    """The files one mocha option value names, from each directory mocha may run in (`cwds`):
    a spec's test files, a `node-option` loader's module, a `file`, a module `require`d, a
    `ui` or `reporter` path. A package name names nothing unless it is this repository's
    (`_repo_package`)."""
    kind = key.lstrip("-")
    if isinstance(value, _Here) and kind == "spec":  # `path.join(__dirname, 'test/*.js')`
        return _spec_files(config, key, value.text.strip(), [posixpath.dirname(config)], paths)
    if isinstance(value, _Name):
        text = value.text.strip()
        if kind == "spec":
            return _spec_files(config, key, text, cwds, paths)
        if kind == "node-option":  # `require=./x`, `--import=./y`; other node options load nothing
            name, eq, module = text.lstrip("-").partition("=")
            if not eq or name not in _NODE_LOADERS:
                return _Resolved(())
            value = _Name(module)
        elif kind in _MOCHA_FILE_KEYS and not text.startswith((".", "/")):
            value = _Name(f"./{text}")  # always a path, from the run directory
    return _resolve(config, key, value, cwds, paths, packages=packages)


def _mocha_items(key: str, value: _Value) -> list[_Value]:
    """One mocha option value as mocha reads it: a list option's text split on commas
    (`--require a,b`, `require: 'a, b'`)."""
    if isinstance(value, _Name) and key.lstrip("-") in _MOCHA_LISTS:
        return [_Name(part) for part in re.split(r" *, *", value.text) if part.strip()]
    return [value]


def _strip_json_comments(text: str) -> str:
    """JSON with `//` and `/* */` comments removed outside strings, as mocha reads
    `.mocharc.json` and `.mocharc.jsonc` (strip-json-comments)."""
    out: list[str] = []
    i = 0
    while i < len(text):
        char = text[i]
        if char == '"':
            end = i + 1
            while end < len(text) and text[end] != '"':
                end += 2 if text[end] == "\\" else 1
            out.append(text[i : end + 1])
            i = end + 1
        elif text.startswith("//", i):
            end = text.find("\n", i)
            i = len(text) if end < 0 else end
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            out.append(" ")
            i = len(text) if end < 0 else end + 2
        else:
            out.append(char)
            i += 1
    return "".join(out)


def _mocha_values(data: Any) -> list[tuple[str, _Value]]:
    """The options that load code in a mocha config read as data (`_MOCHA_KEYS`), under their
    canonical names. A value that is not text is one unread value: a YAML alias may make it
    huge or circular, so it is never expanded."""
    out: list[tuple[str, _Value]] = []
    for key, value in data.items():
        canonical = _MOCHA_KEYS.get(key) if isinstance(key, str) else None
        if canonical is None:
            continue
        if canonical == "extends":
            if isinstance(value, str):  # yargs ignores any other `extends`
                out.append((canonical, _Name(value)))
            continue
        items = value if isinstance(value, list) else [value]
        if all(isinstance(item, str) for item in items):
            out.extend((canonical, _Name(item)) for item in items)
        else:
            out.append((canonical, _Unread(f"a {type(value).__name__} holding non-text")))
    return out


#: How a mocha config is read: found or named as an rc file (by its extension, as mocha
#: does), a package file's `mocha` key, plain JSON (yargs' `extends`), or a section already
#: read from a package.json.
_MochaHow = Literal["rc", "package", "json", "section"]


@dataclass
class _MochaRead:
    """What one mocha config holds: option values, the modules it imports (a `.mocharc.js`),
    and problems."""

    values: list[tuple[str, _Value]] = field(default_factory=list)
    imports: list[_Value] = field(default_factory=list)
    warnings: list[ScanWarning] = field(default_factory=list)
    packages: list[str] = field(default_factory=list)  # modules imported by package name


def _read_mocha(
    tree: TreeReader, paths: frozenset[str], path: str, how: _MochaHow, section: Any
) -> _MochaRead:
    def unreadable(why: str) -> _MochaRead:
        message = f"{path}: {why}; what it loads is not classified"
        return _MochaRead(warnings=[_warning(ScanIssue.UNREADABLE, path, message)])

    if how == "section":
        data = section
    else:
        source = tree.read_text(path)
        if source is None:
            return unreadable("could not be read (binary, a link or too large)")
        lower = path.lower()
        try:
            if how in ("package", "json"):
                data = json.loads(source)
                if how == "package":
                    data = data.get("mocha") if isinstance(data, dict) else None
            elif lower.endswith((".yml", ".yaml")):
                data = load_yaml(source)
            elif lower.endswith(tuple(_CODE_EXTENSIONS)):  # a module a config loads
                return _mocha_code(source, path, paths)
            else:
                data = json.loads(_strip_trailing_commas(_strip_json_comments(source)))
        except (ValueError, RecursionError):  # also `UnusableYamlError`
            return unreadable("not valid JSON or YAML")
    if data is None:
        return _MochaRead()
    if not isinstance(data, dict):
        return unreadable("not a mapping of options")
    return _MochaRead(values=_mocha_values(data))


def _mocha_code(source: str, path: str, paths: frozenset[str]) -> _MochaRead:
    """A `.mocharc.js` (or a module it imports): its options, read like a jest config's, and
    its relative imports, which may hold the options it spreads in (`...require('./base')`).
    A computed import name that may be a repo path blocks; a package name is kept for
    `_scan_mocha` to look up among the repository's packages."""
    found = _Found()
    try:
        _from_code(source, path, found, follow_imports=True, mocha=True)
    except (_TooMuchError, RecursionError):
        message = f"{path}: too large or nested too deep to read; not classified"
        return _MochaRead(warnings=[_warning(ScanIssue.TOO_DEEP, path, message)])
    warnings = [
        _warning(
            ScanIssue.UNREAD_MENTION,
            path,
            f"{path}: {name} is used in a way that cannot be read without running the config "
            "(a spread, a call, a computed key); what it loads is not classified",
            name,
        )
        for name in sorted(set(found.mentions))
    ]
    here = posixpath.dirname(path)
    warnings.extend(
        _warning(
            ScanIssue.UNREAD_VALUE,
            path,
            f"{path}: loads a computed module name {module!r} that may be a repo path; it is "
            "not followed",
            "import",
        )
        for module in found.computed
        if _may_be_repo_path(module, here, paths)
    )
    named = [*found.bare, *(m for m in found.computed if not _may_be_repo_path(m, here, paths))]
    return _MochaRead(found.values, [v for _, v in found.follows], warnings, named)


def _scan_mocha(
    tree: TreeReader,
    paths: frozenset[str],
    named: Mapping[tuple[str, _MochaHow], set[str]],
    sections: Mapping[str, Any],
    packages: _Packages,
) -> tuple[set[str], set[str], list[ScanWarning]]:
    """What mocha loads as test code: (files, config files, warnings). mocha finds a
    `.mocharc.*` by walking up from the directory it runs in, so one found by name is read
    for its own directory and every package below it; one a script names (`--config`,
    `--package`) for that script's package; a package.json's `mocha` key for its package.
    mocha resolves every name from the directory it runs in. `extends` (yargs) is followed
    when it looks like a JSON path: a base read with the same directories, plus its own for a
    nested `extends`; any other `extends` is required as a package, so a repository package's
    entry is read as a mocha config, as are repository packages a `.mocharc.js` imports."""
    package_dirs = [
        posixpath.dirname(p)
        for p in paths
        if posixpath.basename(p) == "package.json" and not _skipped(p)
    ]
    work: dict[tuple[str, _MochaHow], set[str]] = {}
    for path in sorted(paths):
        here = posixpath.dirname(path)
        if posixpath.basename(path) in MOCHA_NAMES and not _skipped(path):
            below = {d for d in package_dirs if not here or d == here or d.startswith(f"{here}/")}
            work[(path, "rc")] = {here} | below
    for path in sections:
        work[(path, "section")] = {posixpath.dirname(path)}
    for item, cwds in named.items():
        work.setdefault(item, set()).update(cwds)
    queue = [(item, cwds, 0) for item, cwds in sorted(work.items())]  # hops from a config
    #: each file is read once per set of run directories: a base two configs share is
    #: read for both
    seen = {(path, how, frozenset(cwds)) for (path, how), cwds in work.items()}
    files: set[str] = set()
    configs: set[str] = set()
    warnings: list[ScanWarning] = []
    read = 0
    while queue:
        (path, how), cwds, hops = queue.pop(0)
        if read == MAX_CONFIG_FILES:
            message = f"more than {MAX_CONFIG_FILES} mocha config files; the rest were not read"
            warnings.append(_warning(ScanIssue.TOO_MANY, "", message))
            break
        read += 1
        found = _read_mocha(tree, paths, path, how, sections.get(path))
        warnings.extend(found.warnings)
        repo_imports = [  # resolved now, used within the hop limit
            r
            for spec in found.packages
            if (r := _repo_package(path, "import", spec, packages, paths)) is not None
        ]
        if (found.imports or repo_imports) and hops >= MAX_HOPS:
            loaded = len(found.imports) + len(repo_imports)
            message = (
                f"{path}: imports more modules ({loaded}) more than {MAX_HOPS} steps "
                "from a mocha config; they were not read"
            )
            warnings.append(_warning(ScanIssue.TOO_FAR, path, message))
        modules = [  # node resolves a relative import from the file's directory
            _resolve(path, "import", module, [], paths)
            for module in (found.imports if hops < MAX_HOPS else [])
        ]
        for result in [*modules, *repo_imports] if hops < MAX_HOPS else []:
            if result.warning is not None:
                warnings.append(result.warning)
            for target in result.files:
                configs.add(target)
                if (target, "rc", frozenset(cwds)) not in seen:
                    seen.add((target, "rc", frozenset(cwds)))
                    queue.append(((target, "rc"), cwds, hops + 1))
        bases = sorted(cwds)
        for key, value in found.values:
            if key != "extends":
                for part in _mocha_items(key, value):
                    result = _mocha_resolve(path, key, part, bases, paths, packages)
                    files.update(result.files)
                    if result.warning is not None:
                        warnings.append(result.warning)
                continue
            read_as: _MochaHow = "json"
            if isinstance(value, _Name):
                text = value.text.strip()
                if not _EXTENDS_PATH.search(text):  # yargs requires it as a package
                    repo = _repo_package(path, key, text, packages, paths)
                    if repo is None:
                        continue  # another package's: not repo code
                    result, read_as = repo, "rc"  # a module: read by its extension
                else:
                    value = _Name(text if text.startswith((".", "/")) else f"./{text}")
                    result = _resolve(path, key, value, bases, paths)
            else:
                result = _resolve(path, key, value, bases, paths)
            if result.warning is not None:
                warnings.append(result.warning)
            for target in result.files:
                configs.add(target)
                if (target, read_as, frozenset(cwds)) not in seen:
                    seen.add((target, read_as, frozenset(cwds)))
                    queue.append(((target, read_as), cwds, hops))
    return files, configs, list(dict.fromkeys(warnings))


# ---------------------------------------------------------------- jest environment docblocks


def _docblock_environments(
    tree: TreeReader, paths: frozenset[str], packages: _Packages
) -> tuple[set[str], list[ScanWarning]]:
    """The environments test files name. jest reads `@jest-environment` in the block comment
    that opens the file and resolves a path from the project root, which is one of the
    directories above the test file, so each is tried and every match counts; a name is a
    package (`jsdom`). vitest takes a name (`[\\w-]+`) anywhere in the file and, unless it is
    one of its own, loads the package `vitest-environment-<name>` or else `<root>/<name>`: a
    name with no such file is taken for a package."""
    classifier = D2Classifier()
    tests = [
        p
        for p in sorted(paths)
        if posixpath.splitext(p)[1].lower() in _CODE_EXTENSIONS
        and not _skipped(p)
        and classifier.is_test_file(p)
    ]
    warnings: list[ScanWarning] = []
    if len(tests) > MAX_TEST_FILES:
        message = (
            f"more than {MAX_TEST_FILES} test files; the docblocks of the rest (from "
            f"{tests[MAX_TEST_FILES]} on, in path order) were not read"
        )
        warnings.append(_warning(ScanIssue.TOO_MANY, "", message))
        tests = tests[:MAX_TEST_FILES]
    files: set[str] = set()
    for test in tests:
        source = tree.read_text(test)
        if source is None:
            continue
        ancestors = _ancestors(posixpath.dirname(test))
        for name, value in _jest_pragmas(source):
            if name == "jest-environment" and value:  # jest ignores an empty one
                result = _resolve(
                    test, "@jest-environment", _Name(value), ancestors, paths, packages=packages
                )
                files.update(result.files)
                if result.warning is not None:
                    warnings.append(result.warning)
        vitest = _VITEST_ENVIRONMENT.search(source)
        if vitest is not None and vitest[1] not in VITEST_ENVIRONMENTS:
            environment = _Name(vitest[1])
            result = _resolve(
                test, "@vitest-environment", environment, ancestors, paths, packages=packages
            )
            files.update(result.files)  # a name nothing matches is another package
            if result.warning is not None:
                warnings.append(result.warning)
    return files, warnings


def _js_trim(text: str) -> str:
    return re.sub(rf"\A[{_JS_SPACE}]+|[{_JS_SPACE}]+\Z", "", text)


def _jest_pragmas(source: str) -> list[tuple[str, str]]:
    """jest-docblock's `parse(extract(source))`: each `@name value` in the block comment that
    opens the file, a value on the line after its name joined to it, a `//` comment dropped."""
    match = _DOCBLOCK.match(source)
    if match is None:
        return []
    block = _DOCBLOCK_LINE.sub(r"\1", _DOCBLOCK_END.sub("", _DOCBLOCK_START.sub("", match[1])))
    previous = None
    while previous != block:  # each pass joins a value to its name; it ends when none is left
        previous = block
        block = _DOCBLOCK_MULTILINE.sub(lambda m: f"\n{m[1]} {m[2]}\n", block)
    return [
        (m[1], _js_trim(_DOCBLOCK_COMMENT.sub("", m[2]))) for m in _DOCBLOCK_PRAGMA.finditer(block)
    ]


_CODE_EXTENSIONS: Final = frozenset(e for e in EXTENSIONS if e != ".json")


def _skipped(path: str) -> bool:
    """A path inside installed packages, never read as repo config or tests."""
    return any(p in _SKIP_DIRS for p in path.split("/")[:-1]) or _is_package_path(path)


def _scanned_configs(paths: frozenset[str]) -> list[str]:
    def wanted(path: str) -> bool:
        parts = path.split("/")
        if any(p in _SKIP_DIRS for p in parts[:-1]):
            return False
        name = parts[-1].lower()  # `jest.config.js.template` is no config: no runner reads it
        return _SCANNED.match(name) is not None and name.endswith(EXTENSIONS)

    return sorted(p for p in paths if wanted(p))


def _read_config(
    tree: TreeReader, config: str, *, follow_imports: bool, workspace: bool = False
) -> tuple[_Found | None, ScanWarning | None]:
    source = tree.read_text(config)
    if source is None:
        return None, _warning(
            ScanIssue.UNREADABLE,
            config,
            f"{config}: could not be read (binary, a link or too large); "
            "what it loads is not classified",
        )
    found = _Found()
    try:
        if config.lower().endswith(".json"):
            try:
                data = json.loads(source.removeprefix(_BOM))
            except (ValueError, RecursionError):
                return None, _warning(
                    ScanIssue.UNREADABLE,
                    config,
                    f"{config}: not valid JSON; what it loads is not classified",
                )
            if posixpath.basename(config).lower() == "package.json":
                if isinstance(data, dict):
                    _script_config_args(data.get("scripts"), found)
                    found.mocha_section = data.get("mocha")
                data = data.get("jest") if isinstance(data, dict) else None
                if not isinstance(data, dict):
                    return found, None
            is_workspace = workspace or _WORKSPACE_NAMES.match(posixpath.basename(config))
            if is_workspace and isinstance(data, list):
                _json_projects("projects", data, found, 0)
            else:
                _from_json(data, found)
        else:
            _from_code(
                source,
                config,
                found,
                follow_imports=follow_imports,
                vite=_VITE_NAMES.match(posixpath.basename(config)) is not None,
                workspace=workspace,
            )
    except (_TooMuchError, RecursionError) as e:  # RecursionError: defence in depth, every
        # recursion above is capped at MAX_DEPTH
        reason = str(e) if isinstance(e, _TooMuchError) else "nested too deep to read"
        return None, _warning(
            ScanIssue.TOO_DEEP,
            config,
            f"{config}: {reason}; what it loads is not classified",
        )
    return found, None


def _runner_by_name(config: str) -> str:
    return "vitest" if _VITEST_NAMES.match(posixpath.basename(config)) else "jest"


def _unread_bases(uses: list[tuple[str, str]], with_projects: set[str]) -> list[ScanWarning]:
    """Vite configs built from a base whose own reading does not vouch for them: a file not
    read as a vite config (`vite.config/index.js`), one in a fixture directory (its findings do
    not block), or one that sets projects, which count from the config using it."""
    bad = {
        base
        for _, base in uses
        if base in with_projects
        or _is_fixture(base)
        or _VITE_NAMES.match(posixpath.basename(base)) is None
    }
    changed = True
    while changed:  # a base built from such a base
        more = {config for config, base in uses if base in bad} - bad
        bad |= more
        changed = bool(more)
    return [
        _warning(
            ScanIssue.UNREAD_MENTION,
            config,
            f"{config}: test is taken from {base}, which the scan does not read for this config "
            "(a fixture, a file of another name, or one that sets projects)",
            "test",
        )
        for config, base in dict.fromkeys(uses)
        if base in bad
    ]


def setup_files(tree: TreeReader, *, test_cmd: str | None = None) -> SetupScan:
    """The files jest and vitest configs in `tree` load as test code, and the config modules
    they load, read without running anything. `test_cmd`, the command the run judges, is read
    for a NODE_PATH it sets (P2-15i)."""
    paths = tree.paths()
    queue = [(config, 0) for config in _scanned_configs(paths)]  # (config, hops from a named one)
    seen = {config for config, _ in queue}
    runners: dict[str, set[str]] = {config: {_runner_by_name(config)} for config in seen}
    files: set[str] = set()
    configs: set[str] = set()
    packages, package_warnings = _Packages.read(tree, paths, test_cmd=test_cmd)
    warnings: list[ScanWarning] = list(package_warnings)
    edges: list[tuple[str, str]] = []  # (config, module it follows)
    named_targets: set[str] = set()  # configs a script or a project names: read in full
    module_targets: set[str] = set()  # modules a config loads (preset, import): preset-like
    workspace_files: set[str] = set()  # files named as a vitest workspace
    mocha_named: dict[
        tuple[str, _MochaHow], set[str]
    ] = {}  # mocha configs scripts name: their cwds
    mocha_sections: dict[str, Any] = {}  # package.json `mocha` keys
    #: Setup values, resolved after the walk, when every preset-like module is known.
    pending: list[tuple[str, str, _Value, list[str]]] = []
    vite_uses: list[tuple[str, str]] = []  # (vite config, a base it is built from)
    with_projects: set[str] = set()  # configs setting projects, a workspace or an `extends`

    def preset_like(config: str) -> bool:
        """Whether `<rootDir>` and `./` values in `config` belong to the projects using it."""
        name = posixpath.basename(config)
        return config in module_targets or _PRESET_NAMES.match(name) is not None

    read = 0
    while queue:
        config, hops = queue.pop(0)
        if read == MAX_CONFIG_FILES:
            warnings.append(
                _warning(
                    ScanIssue.TOO_MANY,
                    "",
                    f"more than {MAX_CONFIG_FILES} jest/vitest config files; the rest "
                    f"(from {config} on, in path order) were not read",
                )
            )
            break
        read += 1
        name = posixpath.basename(config)
        follow = (
            hops > 0
            or _FOLLOWED_FROM.match(name) is not None
            or (config in named_targets and _NOT_A_CONFIG.match(name) is None)
        )
        found, problem = _read_config(
            tree, config, follow_imports=follow, workspace=config in workspace_files
        )
        if problem is not None:
            warnings.append(problem)
        if found is None:
            continue
        if found.mocha_section is not None:
            mocha_sections[config] = found.mocha_section
        computed_packages: list[str] = []
        for module in found.computed:
            if _may_be_repo_path(module, posixpath.dirname(config), paths):
                warnings.append(
                    _warning(
                        ScanIssue.UNREAD_VALUE,
                        config,
                        f"{config}: loads a computed module name {module!r} that may be a repo "
                        "path (resolved from the working directory); it is not followed",
                        "import",
                    )
                )
            else:
                computed_packages.append(module)
        #: packages imported by name that are this repository's: read like relative imports
        repo_imports = [  # resolved now, used within the hop limit
            r
            for spec in [*found.bare, *computed_packages]
            if (r := _repo_package(config, "import", spec, packages, paths)) is not None
        ]
        here = posixpath.dirname(config)
        roots: list[str] = []
        if found.has_projects or found.projects:
            with_projects.add(config)
        for spec in found.vite_bases:
            for base in _resolve(config, "import", _Here(spec), [], paths).files:
                vite_uses.append((config, base))
        own_names = [v.text for v, own in found.roots if own and not isinstance(v, _Unread)]
        own_places = [_inside(posixpath.join(here, name.strip())) for name in own_names]
        for root, own in found.roots:
            if isinstance(root, _Unread):
                warnings.append(
                    _warning(
                        ScanIssue.UNREAD_VALUE,
                        config,
                        f"{config}: its root directory is not a plain path ({root.snippet}); "
                        "names under <rootDir> are looked for next to the config only",
                        "rootDir",
                    )
                )
                continue
            text = root.text.strip()
            starts = [here]
            if text.startswith("<rootDir>"):  # an inline project's root, under its config's
                text = text[len("<rootDir>") :].lstrip("/") or "."
                starts += [place for place in own_places if place is not None]
            elif found.has_projects and not own and isinstance(root, _Name):
                # an inline project's plain root is taken from where jest runs
                starts += [d for d in _ancestors(here) if d in packages.by_dir or not d]
            for start in starts:
                resolved = _inside(posixpath.join(start, text) if start else text)
                if resolved is not None:
                    roots.append(resolved)
        roots = list(dict.fromkeys(roots))
        for mention in sorted(set(found.mentions)):
            warnings.append(
                _warning(
                    ScanIssue.UNREAD_MENTION,
                    config,
                    f"{config}: {mention} is used in a way that cannot be read without running "
                    "the config (a spread, a call, a computed key); what it loads is not "
                    "classified",
                    mention,
                )
            )
        pending.extend((config, key, value, roots) for key, value in found.values)
        if hops >= MAX_HOPS and (found.follows or repo_imports):
            loaded = len(found.follows) + len(repo_imports)
            warnings.append(
                _warning(
                    ScanIssue.TOO_FAR,
                    config,
                    f"{config}: loads more config modules ({loaded}) more than "
                    f"{MAX_HOPS} steps from a config found by name; they were not read",
                )
            )
        # Config files a config or a script names: read in full, as if found by name. A
        # project inherits its config's runners; a script's `--config` target is the runner's
        # that the script runs.
        named: list[tuple[str | None, str, _Resolved]] = [
            (None, key, _resolve_project(config, key, entry, roots, paths))
            for key, entry in found.projects
        ]
        for script_runner, flag, raw in found.config_args:
            dynamic = raw is None or not raw or raw[0] == "{" or bool(set(raw) & set("$`%"))
            flag_value: _Value = _Unread((raw or flag)[:60]) if dynamic else _Here(raw or "")
            named.append(
                (script_runner or None, flag, _resolve_project(config, flag, flag_value, [], paths))
            )
        for flag, why in found.script_blocks:
            warnings.append(
                _warning(
                    ScanIssue.UNREAD_VALUE,
                    config,
                    f"{config}: a script gives a runner {flag} where the scan cannot place it "
                    f"({why}); what it names is not classified",
                    flag,
                )
            )
        for flag_runner, flag, raw in found.script_values:  # from the package's directory
            dynamic = raw is None or not raw or bool(set(raw) & set("$`%"))
            setup_value: _Value = _Unread((raw or flag)[:60]) if dynamic else _Name(raw or "")
            if flag_runner == "mocha":
                results = [
                    _mocha_resolve(config, flag, item, [here], paths, packages)
                    for item in _mocha_items(flag, setup_value)
                ]
            else:
                results = [_resolve(config, flag, setup_value, [], paths, packages=packages)]
            for result in results:
                files.update(result.files)
                if result.warning is not None:
                    warnings.append(result.warning)
        for named_runner, key, result in named:
            if result.warning is not None:
                warnings.append(result.warning)
            for target in result.files:
                if _NEVER_FOLLOWED.match(posixpath.basename(target)) is not None:
                    continue  # a tsconfig named by a plugin's `projects`: the compiler's
                named_targets.add(target)
                if key == "--preset":  # its `<rootDir>` names are the package's
                    module_targets.add(target)
                if key in WORKSPACE_KEYS:
                    workspace_files.add(target)
                if _NOT_A_CONFIG.match(posixpath.basename(target)) is None:
                    configs.add(target)
                if named_runner == "mocha":  # read after the walk, from the script's package
                    how: _MochaHow = "package" if key == "--package" else "rc"
                    mocha_named.setdefault((target, how), set()).add(here)
                    continue
                if named_runner is None:
                    runners.setdefault(target, set()).update(runners[config])
                    edges.append((config, target))
                else:
                    runners.setdefault(target, set()).add(named_runner)
                if target not in seen:
                    seen.add(target)
                    queue.append((target, 0))
        modules = [
            _resolve(
                config, key, value, roots, paths, anywhere=preset_like(config), packages=packages
            )
            for key, value in (found.follows if hops < MAX_HOPS else [])
        ]
        for result in [*modules, *repo_imports] if hops < MAX_HOPS else []:
            if result.warning is not None:
                warnings.append(result.warning)
            for target in result.files:
                if _NEVER_FOLLOWED.match(posixpath.basename(target)) is not None:
                    continue
                module_targets.add(target)
                runners.setdefault(target, set()).update(runners[config])
                edges.append((config, target))
                if _NOT_A_CONFIG.match(posixpath.basename(target)) is None:
                    configs.add(target)
                if target not in seen:
                    seen.add(target)
                    queue.append((target, hops + 1))

    warnings.extend(_unread_bases(vite_uses, with_projects))

    # A config's setup values are resolved once every module is known: a config found by name
    # may also be loaded by another config (a shared base), and then its `<rootDir>` and `./`
    # names belong to whichever project uses it.
    for config, key, value, roots in pending:
        plain = value.text.strip() if isinstance(value, _Name) else None
        if key == VITEST_ENVIRONMENT_KEY and plain in VITEST_ENVIRONMENTS:
            continue  # vitest's own
        result = _resolve(
            config, key, value, roots, paths, anywhere=preset_like(config), packages=packages
        )
        files.update(result.files)
        climbed = (
            _reporter_files(config, plain, paths)
            if key in REPORTER_KEYS and plain is not None
            else []
        )
        files.update(climbed)
        if result.warning is not None and not (
            key in REPORTER_KEYS and (climbed or result.warning.kind == ScanIssue.MISSING)
        ):  # a coverage reporter jest cannot find fails quietly: it loads nothing
            warnings.append(result.warning)
    environments, environment_warnings = _docblock_environments(tree, paths, packages)
    files.update(environments)
    warnings.extend(environment_warnings)
    mocha_files, mocha_configs, mocha_warnings = _scan_mocha(
        tree, paths, mocha_named, mocha_sections, packages
    )
    files.update(mocha_files)
    configs.update(mocha_configs)

    # A module reached first from one runner's configs may be reached later through a module
    # another runner also loads: spread the runners along the follow edges until nothing
    # changes, so a shared module is never labelled with one runner only.
    changed = True
    while changed:
        changed = False
        for parent, child in edges:
            if not runners[parent] <= runners[child]:
                runners[child] |= runners[parent]
                changed = True
    importers = {  # a fixture's findings do not block, so they do not refuse the waiver
        w.path
        for w in [*warnings, *mocha_warnings]
        if w.kind == ScanIssue.WORKSPACE_IMPORT and w.blocking
    }

    def runner_of(path: str) -> str | None:
        found = runners.get(path, set())
        return next(iter(found)) if len(found) == 1 else None

    return SetupScan(
        files=frozenset(files),
        warnings=(
            *(replace(w, runner=runner_of(w.path)) for w in warnings),
            *(replace(w, runner="mocha") for w in mocha_warnings),
        ),
        configs=frozenset(configs),
        workspace_imports=frozenset(importers),
    )


# ---------------------------------------------------------------- files named in the results


class _Index:
    """Tree paths, found exactly or as a suffix at a path boundary."""

    def __init__(self, paths: frozenset[str]) -> None:
        self.paths = paths
        self.by_name: dict[str, list[str]] = {}
        for path in paths:
            self.by_name.setdefault(posixpath.basename(path), []).append(path)

    def find(self, rel: str) -> set[str]:
        try:
            check_rel_path(rel)
        except ValueError:
            return set()
        if rel in self.paths:
            return {rel}
        suffix = "/" + rel
        return {p for p in self.by_name.get(posixpath.basename(rel), ()) if p.endswith(suffix)}


def _python_module(dotted: str, index: _Index) -> set[str]:
    parts = [p for p in dotted.split(".") if p]
    for k in range(len(parts), 0, -1):
        found = index.find("/".join(parts[:k]) + ".py")
        if found:
            return found
    return set()


def _named(runner: Runner, test_id: str, file: str | None, index: _Index) -> set[str]:
    if file:
        return index.find(file)
    if runner is Runner.PYTEST:
        return _python_module(test_id.split(PYTEST_SEPARATOR, 1)[0], index)
    if runner is Runner.UNITTEST:
        return _python_module(_FAILED_IMPORT.sub("", _SUBTEST.sub("", test_id)), index)
    separator = {Runner.JEST: JEST_SEPARATOR, Runner.VITEST: VITEST_SEPARATOR}.get(runner)
    if separator is not None and separator in test_id:
        return index.find(test_id.split(separator, 1)[0])
    return set()  # mocha without a file: the title names no file


def files_named_in_results(results: Iterable[ParsedTests], paths: frozenset[str]) -> frozenset[str]:
    """The tree files the test results name (see the module docstring)."""
    index = _Index(paths)
    named: set[str] = set()
    for parsed in results:
        for case in parsed.cases:
            named |= _named(parsed.runner, case.test_id, case.file, index)
    return frozenset(named)


# ---------------------------------------------------------------- the build


def build_classifier(
    tree: TreeReader,
    results: Iterable[ParsedTests] = (),
    *,
    named: Iterable[str] | Mapping[str, str] = (),
    resolved: ResolvedConfig | None = None,
    test_cmd: str | None = None,
) -> ClassifierBuild:
    """The D2 classifier for a run, from the base tree, the baseline results and `named`:
    paths already known to be test files (on resume, the keys of `Baseline.test_file_hashes`,
    which hold the files the results named). A `named` path not in the tree is dropped.
    `resolved` is the runner's own resolved config, taken at baseline: its files are added and
    its warnings kept. If none of them blocks and it was resolved for `test_cmd`, the command
    the run judges, the static scan's blocking findings about a setup option's value or use in
    that runner's configs are waived (`waived_by`); nothing else is.
    `ClassifierBuild.blocking` lists what the baseline must stop on (SPEC §11.2)."""
    paths = tree.paths()
    setup = setup_files(tree, test_cmd=test_cmd)
    warnings = list(setup.warnings)
    setup_found = set(setup.files)
    if resolved is not None:
        setup_found |= resolved.files
        if (
            not resolved.blocking
            and test_cmd is not None
            and resolved.command == test_cmd
            and not setup.workspace_imports  # a config module jest does not print, unread
        ):
            note = f"{resolved.runner} --showConfig"
            warnings = [
                replace(w, blocking=False, waived_by=note)
                if w.blocking
                and w.kind in _WAIVABLE
                and w.key in SETUP_KEYS
                and w.runner == resolved.runner
                else w
                for w in warnings
            ]
        warnings.extend(resolved.warnings)
    named_files = set(files_named_in_results(results, paths))
    for path in sorted(set(named)):
        if path in paths:
            named_files.add(path)
        else:
            warnings.append(
                _warning(
                    ScanIssue.NAMED_MISSING,
                    path,
                    f"{path}: named as a test file but not in the base tree; ignored",
                )
            )
    return ClassifierBuild(
        classifier=D2Classifier(
            setup_files=frozenset(setup_found),
            named_files=frozenset(named_files),
            config_files=setup.configs,
        ),
        warnings=tuple(warnings),
    )
