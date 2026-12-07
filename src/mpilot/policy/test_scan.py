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
Targets outside the tree or missing from it are reported but do not block: they are not repo
files.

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
from typing import TYPE_CHECKING, Any, Final

import tree_sitter_language_pack as tslp
from tree_sitter import Node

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
#: Config files read at most (scanned by name plus followed); past it the scan blocks. Nx
#: monorepos have hundreds of jest configs.
MAX_CONFIG_FILES: Final = 2000
#: Values one config may produce, and how deep a value may nest, before the scan blocks.
MAX_VALUES: Final = 1000
MAX_DEPTH: Final = 32
#: How node resolves a name without an extension, in order.
EXTENSIONS: Final = (".js", ".ts", ".mjs", ".cjs", ".jsx", ".tsx", ".mts", ".cts", ".json")
_SKIP_DIRS: Final = frozenset({"node_modules"})
_FAILED_IMPORT: Final = re.compile(r"^unittest\.loader\.(?:_FailedTest|ModuleImportFailure)\.")
_SUBTEST: Final = re.compile(r" \(.*\)$")
#: Configs inside these directories are test fixtures (data a test feeds to the tool under
#: test), not configs any runner uses: their problems never block.
FIXTURE_DIRS: Final = frozenset({"fixtures", "__fixtures__", "testdata"})


class ScanIssue(StrEnum):
    UNREADABLE = "unreadable"  # a config that could not be read or parsed
    UNREAD_VALUE = "unread_value"  # an option's value that needs the config to run
    UNREAD_MENTION = "unread_mention"  # a setup option used where it is not read
    TOO_MANY = "too_many"  # more configs than MAX_CONFIG_FILES
    TOO_DEEP = "too_deep"  # nesting or values past MAX_DEPTH / MAX_VALUES
    TOO_FAR = "too_far"  # config modules loaded past MAX_HOPS
    OUTSIDE = "outside"  # a target outside the tree
    MISSING = "missing"  # a target that is not in the tree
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
    }
)
#: Blocking issues jest's resolved config can stand in for: a setup option's value or use that
#: could not be read, in a jest config. Never one about the config modules a config loads
#: (`preset`, imports, too far: jest does not print those), its root, or the config as a whole.
_WAIVABLE: Final = frozenset({ScanIssue.UNREAD_VALUE, ScanIssue.UNREAD_MENTION})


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
    #: Configs that import a package of this repo by name (not read; P2-15c).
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
    roots: list[_Value] = field(default_factory=list)
    follows: list[tuple[str, _Value]] = field(default_factory=list)  # preset / imports
    mentions: list[str] = field(default_factory=list)  # setup options used but not read
    bare: list[str] = field(default_factory=list)  # modules imported by package name
    computed: list[str] = field(default_factory=list)  # computed names without a leading dot
    package_name: str | None = None  # a package.json's `name`

    def _check(self) -> None:
        if len(self.values) + len(self.roots) + len(self.follows) > MAX_VALUES:
            raise _TooMuchError(f"more than {MAX_VALUES} values")

    def add(self, key: str, values: list[_Value]) -> None:
        self.values.extend((key, v) for v in values)
        self._check()

    def add_root(self, values: list[_Value]) -> None:
        self.roots.extend(values)
        self._check()

    def add_follow(self, key: str, values: list[_Value]) -> None:
        self.follows.extend((key, v) for v in values)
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
            elif key in ROOT_KEYS:
                found.add_root(
                    [_Name(value) if isinstance(value, str) else _Unread(json.dumps(value)[:60])]
                )
            else:
                _from_json(value, found, depth + 1)
    elif isinstance(data, list):
        for item in data:
            _from_json(item, found, depth + 1)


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


class _Evaluator:
    """Reads the few value shapes a config can hold without being run. Constants are
    memoized and cycle-checked; depth and the number of values are capped."""

    def __init__(self, root: Node) -> None:
        self.memo: dict[str, list[_Value]] = {}
        self.resolving: set[str] = set()
        declared: dict[str, list[Node | None]] = {}  # name -> value of each declaration
        changed: set[str] = set()
        for node in _walk(root):
            if node.type == "variable_declarator":
                name, value = node.child_by_field_name("name"), node.child_by_field_name("value")
                if name is not None and name.type == "identifier":
                    parent = node.parent
                    is_const = (
                        parent is not None
                        and parent.type == "lexical_declaration"
                        and _text(parent.children[0]) == "const"
                    )
                    declared.setdefault(_text(name), []).append(value if is_const else None)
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
        if name in (
            "path.resolve",
            "path.join",
            "resolve",
            "join",
            "path.posix.join",
            "path.posix.resolve",
        ):
            here = (
                bool(params) and params[0].type == "identifier" and _text(params[0]) == "__dirname"
            )
            parts = [_string(p) for p in (params[1:] if here else params)]
            if here and not parts:
                return [_Here(".")]
            if parts and all(p is not None for p in parts):
                joined = posixpath.join(*[p for p in parts if p is not None])
                return [_Here(joined) if here else _Name(joined)]
        return [self._unread(node)]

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


def _import_argument(node: Node) -> Node | None:
    """The one argument of `require(x)` / `import(x)`."""
    fn, args = node.child_by_field_name("function"), node.child_by_field_name("arguments")
    if fn is None or args is None or _text(fn) not in ("require", "import"):
        return None
    params = [a for a in args.named_children if a.type != "comment"]
    return params[0] if len(params) == 1 else None


def _imported(node: Node) -> str | None:
    """The specifier of `import ... from 'x'`, `import('x')`, `require('x')`, if a literal."""
    if node.type == "import_statement":
        source = node.child_by_field_name("source")
        return _string(source) if source is not None else None
    fn, args = node.child_by_field_name("function"), node.child_by_field_name("arguments")
    if fn is not None and args is not None and _text(fn) in ("require", "import"):
        params = [a for a in args.named_children if a.type != "comment"]
        if len(params) == 1:
            return _string(params[0])
    return None


def _member_name(node: Node | None) -> Node | None:
    """The name node of `x.name` or `x['name']`."""
    if node is None or node.type not in ("member_expression", "subscript_expression"):
        return None
    return node.child_by_field_name("property" if node.type == "member_expression" else "index")


def _member_key(node: Node | None, allowed: frozenset[str]) -> str | None:
    """The option `x.name` / `x['name']` names, if it is one of `allowed`."""
    key = _key_name(_member_name(node)) if _member_name(node) is not None else None
    return key if key in allowed else None


_ASSIGNED_KEYS: Final = SETUP_KEYS | ROOT_KEYS | {PRESET_KEY}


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


def _from_code(source: str, path: str, found: _Found, *, follow_imports: bool) -> None:
    parser = tslp.get_parser(_language(path))
    root = parser.parse(source.encode("utf-8")).root_node
    evaluator = _Evaluator(root)
    read: set[tuple[int, int]] = set()  # the setup-option names that were read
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
            key = _member_key(left, _ASSIGNED_KEYS)
            if key is not None:
                key_node = left
                right = node.child_by_field_name("right")
                values = [right] if right is not None else []
        elif node.type == "import_statement":
            spec = _imported(node)
            if follow_imports and spec is not None:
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
                    key = _member_key(target, SETUP_KEYS)
                    key_node = target
                    args = node.child_by_field_name("arguments")
                    values = [a for a in args.named_children if a.type != "comment"] if args else []
        if key is None or key_node is None:
            continue
        if key in SETUP_KEYS:
            read.add(_span(key_node))
            if (inner := _member_name(key_node)) is not None:
                read.add(_span(inner))
            for value_node in values:
                found.add(key, evaluator.values(value_node))
        elif key in ROOT_KEYS:
            for value_node in values:
                found.add_root(evaluator.values(value_node))
        elif key == PRESET_KEY:
            for value_node in values:
                found.add_follow(key, evaluator.values(value_node))
    for node in _walk(root):
        if node.type in ("property_identifier", "shorthand_property_identifier", "string"):
            name = _string(node) if node.type == "string" else _text(node)
            if name in SETUP_KEYS and _span(node) not in read:
                found.mentions.append(name)


# ---------------------------------------------------------------- resolving names to tree files


def _inside(path: str) -> str | None:
    """`path` normalized, or None when it leaves the tree."""
    if not path or path.startswith("/"):
        return None
    normal = posixpath.normpath(path)
    if normal == ".." or normal.startswith("../"):
        return None
    return "" if normal == "." else normal


def _existing(candidate: str, paths: frozenset[str], *, preset: bool = False) -> list[str]:
    """What node would load for `candidate`: the file, the file plus an extension, or the
    directory's index file (for a jest preset, also the directory's `jest-preset` file)."""
    stems = [candidate, f"{candidate}/index"]
    if preset:
        stems.append(f"{candidate}/jest-preset")
    options = [candidate, *(stem + e for stem in stems for e in EXTENSIONS)]
    for option in options:
        if option in paths:
            return [option]
    return []


@dataclass(frozen=True)
class _Resolved:
    files: tuple[str, ...]
    warning: ScanWarning | None = None


def _resolve(
    config: str, key: str, value: _Value, roots: list[str], paths: frozenset[str]
) -> _Resolved:
    """The tree files one value of one option names."""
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
    for base in [] if outside else dict.fromkeys(bases):
        target = _inside(posixpath.join(base, rest) if base else rest)
        if target is None:
            outside = True
        elif target:
            found.extend(_existing(target, paths, preset=key == PRESET_KEY))
    if found:
        return _Resolved(tuple(sorted(set(found))))
    if outside:
        message = f"{config}: {key} names {text!r}, outside the tree; ignored"
        return _Resolved((), _warning(ScanIssue.OUTSIDE, config, message, key))
    if is_path:
        message = f"{config}: {key} names {text!r}, which is not in the tree"
        return _Resolved((), _warning(ScanIssue.MISSING, config, message, key))
    return _Resolved(())  # a package name (`@testing-library/jest-dom`, `ts-jest`)


def _scanned_configs(paths: frozenset[str]) -> list[str]:
    def wanted(path: str) -> bool:
        parts = path.split("/")
        if any(p in _SKIP_DIRS for p in parts[:-1]):
            return False
        return _SCANNED.match(parts[-1]) is not None

    return sorted(p for p in paths if wanted(p))


def _read_config(
    tree: TreeReader, config: str, *, follow_imports: bool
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
                data = json.loads(source)
            except (ValueError, RecursionError):
                return None, _warning(
                    ScanIssue.UNREADABLE,
                    config,
                    f"{config}: not valid JSON; what it loads is not classified",
                )
            if posixpath.basename(config).lower() == "package.json":
                if isinstance(data, dict) and isinstance(data.get("name"), str):
                    found.package_name = data["name"]
                data = data.get("jest") if isinstance(data, dict) else None
                if not isinstance(data, dict):
                    return found, None
            _from_json(data, found)
        else:
            _from_code(source, config, found, follow_imports=follow_imports)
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


def setup_files(tree: TreeReader) -> SetupScan:
    """The files jest and vitest configs in `tree` load as test code, and the config modules
    they load, read without running anything."""
    paths = tree.paths()
    queue = [(config, 0) for config in _scanned_configs(paths)]  # (config, hops from a named one)
    seen = {config for config, _ in queue}
    runners: dict[str, set[str]] = {config: {_runner_by_name(config)} for config in seen}
    warnings: list[ScanWarning] = []
    files: set[str] = set()
    configs: set[str] = set()
    package_names: set[str] = set()
    bare: dict[str, list[str]] = {}
    edges: list[tuple[str, str]] = []  # (config, module it follows)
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
        follow = hops > 0 or _FOLLOWED_FROM.match(posixpath.basename(config)) is not None
        found, problem = _read_config(tree, config, follow_imports=follow)
        if problem is not None:
            warnings.append(problem)
        if found is None:
            continue
        if found.package_name is not None:
            package_names.add(found.package_name)
        presets = [  # a preset named like a package is loaded like one
            v.text
            for k, v in found.follows
            if k == PRESET_KEY
            and isinstance(v, _Name)
            and not v.text.strip().startswith((".", "/", "<rootDir>"))
        ]
        computed_packages: list[str] = []
        for name in found.computed:
            if _may_be_repo_path(name, posixpath.dirname(config), paths):
                warnings.append(
                    _warning(
                        ScanIssue.UNREAD_VALUE,
                        config,
                        f"{config}: loads a computed module name {name!r} that may be a repo "
                        "path (resolved from the working directory); it is not followed",
                        "import",
                    )
                )
            else:
                computed_packages.append(name)
        if found.bare or presets or computed_packages:
            bare[config] = [*found.bare, *presets, *computed_packages]
        here = posixpath.dirname(config)
        roots: list[str] = []
        for root in found.roots:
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
            resolved = _inside(posixpath.join(here, root.text) if here else root.text)
            if resolved is not None:
                roots.append(resolved)
        roots = list(dict.fromkeys(roots))
        for name in sorted(set(found.mentions)):
            warnings.append(
                _warning(
                    ScanIssue.UNREAD_MENTION,
                    config,
                    f"{config}: {name} is used in a way that cannot be read without running "
                    "the config (a spread, a call, a computed key); what it loads is not "
                    "classified",
                    name,
                )
            )
        for key, value in found.values:
            result = _resolve(config, key, value, roots, paths)
            files.update(result.files)
            if result.warning is not None:
                warnings.append(result.warning)
        if hops >= MAX_HOPS and found.follows:
            warnings.append(
                _warning(
                    ScanIssue.TOO_FAR,
                    config,
                    f"{config}: loads more config modules ({len(found.follows)}) more than "
                    f"{MAX_HOPS} steps from a config found by name; they were not read",
                )
            )
        for key, value in found.follows if hops < MAX_HOPS else ():
            result = _resolve(config, key, value, roots, paths)
            if result.warning is not None:
                warnings.append(result.warning)
            for target in result.files:
                if _NEVER_FOLLOWED.match(posixpath.basename(target)) is not None:
                    continue
                runners.setdefault(target, set()).update(runners[config])
                edges.append((config, target))
                if _NOT_A_CONFIG.match(posixpath.basename(target)) is None:
                    configs.add(target)
                if target not in seen:
                    seen.add(target)
                    queue.append((target, hops + 1))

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
    importers: set[str] = set()
    for config, specs in sorted(bare.items()):
        local = sorted({_package_of(x) for x in specs} & package_names)
        if local:
            importers.add(config)
            warnings.append(
                _warning(
                    ScanIssue.WORKSPACE_IMPORT,
                    config,
                    f"{config}: imports {', '.join(local)}, a package of this repository, by "
                    "name; it is not read, and jest's resolved config cannot stand in for it",
                )
            )

    def runner_of(path: str) -> str | None:
        found = runners.get(path, set())
        return next(iter(found)) if len(found) == 1 else None

    return SetupScan(
        files=frozenset(files),
        warnings=tuple(replace(w, runner=runner_of(w.path)) for w in warnings),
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
    setup = setup_files(tree)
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
