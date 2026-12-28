"""Goal text and flags to a `MigrationSpec` (SPEC FR-1, docs/decisions.md C3).

Deterministic on purpose: a small grammar, no model. What it cannot read exits 2 and names the
flags that say the same thing. The grammar (arrows `→`, `->`, `=>` mean "to"):

- `upgrade|update|bump|migrate <pkg>[, <pkg> and <pkg>] [from <v>] [to] [<v>|latest]`
- `replace <X> with <Y> [<v>]`, `migrate|switch|move from <X> to <Y>`, `migrate <X> to <Y>`
- `remove deprecated <pkg> APIs`, `remove deprecated APIs of <pkg>`, `fix <pkg> deprecations`,
  each optionally `for <v>`

`parse_goal` is pure. `build_spec` then asks the registry: every package must exist (exit 2);
a target must match a stable release of it; a missing target is the latest stable release,
recorded as an assumption, as is every other choice made for the user. The ecosystem is the
repository's (detection), not the goal's: `react` exists on PyPI too.

Targets are kept as asked (`18` stays `18`): the gate checks that the resolved version meets
them (§11.2 g). The §11.4 supply-chain rules are applied at planning (P6-10), not here.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Final

from mpilot.core.errors import InputError
from mpilot.knowledge.base import RegistryClient, RegistryInfo
from mpilot.knowledge.registry import UnknownPackageError
from mpilot.models.domain import Ecosystem, MigrationKind, MigrationSpec, PackageChange

MAX_GOAL_CHARS: Final = 500
MAX_PACKAGES: Final = 20
_HINT: Final = (
    'say it like "upgrade react to 18", "replace moment with date-fns" or "remove deprecated '
    'pandas APIs", or give --package <name> [--to <version>] or --replace OLD=NEW'
)

_ARROWS = re.compile(r"→|⟶|->|=>")
_NAME = re.compile(r"(?:@[A-Za-z0-9~-][A-Za-z0-9._~-]*/)?[A-Za-z0-9~-][A-Za-z0-9._~-]*")
_VERSION = re.compile(
    r"[vV]?(\d{1,9}(?:\.\d{1,9}){0,3})(?:\.[xX*])?"
    r"((?:-[0-9A-Za-z.]+)|(?:(?:a|b|rc)\d{1,9})|(?:\.(?:post|dev)\d{1,9}))?"
)
_BUMP_VERBS: Final = frozenset({"upgrade", "update", "bump", "migrate"})
_MOVE_VERBS: Final = frozenset({"migrate", "switch", "move"})
_SEPARATORS: Final = frozenset({",", "and", "&", "+"})
_FILLER: Final = frozenset({"the", "package", "library", "dependency"})
_KEYWORDS: Final = frozenset({"to", "from", "with", "for", "version", "latest"})


class GoalError(InputError):
    """The goal and flags do not say what to do (exit 2)."""


@dataclass(frozen=True)
class GoalFlags:
    package: str | None = None
    from_version: str | None = None
    to: str | None = None
    replace: str | None = None  # OLD=NEW


@dataclass(frozen=True)
class ParsedGoal:
    packages: tuple[str, ...]  # what gets the new version; for a replacement, the new library
    replaces: str | None = None
    from_version: str | None = None
    to_version: str | None = None  # None: the latest stable release
    deprecation: bool = False
    notes: tuple[str, ...] = field(default=())


def _version(text: str, what: str) -> str:
    """`v1` -> `1`, `18.x` -> `18`; prerelease suffixes are kept."""
    m = _VERSION.fullmatch(text)
    if m is None:
        raise GoalError(f"{what} {text!r} is not a version")
    return m[1] + (m[2] or "")


def _is_version(token: str) -> bool:
    return _VERSION.fullmatch(token) is not None


def _is_name(token: str) -> bool:
    return (
        _NAME.fullmatch(token) is not None
        and not _is_version(token)
        and token.lower() not in _KEYWORDS | _SEPARATORS
    )


class _Reader:
    def __init__(self, tokens: list[str]) -> None:
        self.tokens = tokens
        self.at = 0

    def peek(self, offset: int = 0) -> str:
        i = self.at + offset
        return self.tokens[i].lower() if i < len(self.tokens) else ""

    def take(self) -> str:
        token = self.tokens[self.at]
        self.at += 1
        return token

    def word(self, *words: str) -> bool:
        if self.peek() in words:
            self.at += 1
            return True
        return False

    def skip_filler(self) -> None:
        while self.peek() in _FILLER:
            self.at += 1

    def name(self) -> str:
        self.skip_filler()
        if not self.peek() or not _is_name(self.tokens[self.at]):
            raise GoalError(f"expected a package name: {_HINT}")
        name = self.take()
        self.skip_filler()
        return name

    def names(self) -> list[str]:
        found = [self.name()]
        while self.peek() in _SEPARATORS:
            while self.peek() in _SEPARATORS:
                self.at += 1
            found.append(self.name())
        return found

    def version(self) -> str | None:
        """An optional `[version] <v>`; `latest` is no version."""
        self.word("version")
        if self.word("latest"):
            return None
        if self.peek() and _is_version(self.tokens[self.at]):
            return _version(self.take(), "the version")
        return None

    def end(self) -> None:
        if self.at != len(self.tokens):
            left = " ".join(self.tokens[self.at :])
            raise GoalError(f"do not understand {left!r}: {_HINT}")


def _tokens(goal: str) -> list[str]:
    text = _ARROWS.sub(" to ", goal).strip().rstrip(".!")
    return text.replace(",", " , ").split()


def _replacement(reader: _Reader, old: str) -> ParsedGoal:
    new = reader.name()
    version = reader.version()
    reader.end()
    return ParsedGoal((new,), replaces=old, to_version=version)


def _bump(reader: _Reader, verb: str) -> ParsedGoal:
    reader.skip_filler()
    moving = verb in _MOVE_VERBS and reader.peek() == "from" and reader.peek(1)
    if moving and _is_name(reader.tokens[reader.at + 1]):
        reader.at += 1
        old = reader.name()
        if not reader.word("to", "with"):
            raise GoalError(f"expected 'to <new package>': {_HINT}")
        return _replacement(reader, old)
    packages = reader.names()
    from_version = to_version = None
    if reader.word("from"):
        from_version = reader.version()
        if from_version is None:
            raise GoalError(f"expected a version after 'from': {_HINT}")
    first = reader.version() if from_version is None else None
    if reader.word("to"):
        reader.word("the")  # "to the latest"
        from_version = from_version or first
        next_token = reader.tokens[reader.at] if reader.peek() else ""
        if _is_name(next_token):
            if verb not in _MOVE_VERBS or len(packages) != 1 or from_version is not None:
                raise GoalError(f"expected a version after 'to': {_HINT}")
            return _replacement(reader, packages[0])
        start = reader.at
        to_version = reader.version()
        if reader.at == start:
            raise GoalError(f"expected a version after 'to': {_HINT}")
    else:
        to_version = first
    reader.end()
    return ParsedGoal(tuple(packages), from_version=from_version, to_version=to_version)


def _deprecation(reader: _Reader, verb: str) -> ParsedGoal:
    package: str
    if reader.word("deprecated"):
        if reader.word("apis", "api", "usage", "usages", "calls"):
            if not reader.word("of", "from", "in"):
                raise GoalError(f"expected 'of <package>': {_HINT}")
            package = reader.name()
        else:
            package = reader.name()
            if not reader.word("apis", "api", "usage", "usages", "calls"):
                raise GoalError(f"expected 'APIs' after the package: {_HINT}")
    elif verb == "fix":
        package = reader.name()
        if not reader.word("deprecations", "deprecation"):
            raise GoalError(f"expected '<package> deprecations': {_HINT}")
        reader.word("warnings")
    else:
        raise GoalError(f"do not understand {verb!r}: {_HINT}")
    version = None
    if reader.word("for", "to"):
        version = reader.version()
    reader.end()
    return ParsedGoal((package,), to_version=version, deprecation=True)


def _from_text(goal: str) -> ParsedGoal:
    if len(goal) > MAX_GOAL_CHARS:
        raise GoalError(f"the goal is longer than {MAX_GOAL_CHARS} characters")
    reader = _Reader(_tokens(goal))
    reader.word("please")
    if not reader.peek():
        raise GoalError(f"the goal is empty: {_HINT}")
    verb = reader.take().lower()
    if verb == "replace":
        old = reader.name()
        if not reader.word("with", "by"):
            raise GoalError(f"expected 'with <new package>': {_HINT}")
        return _replacement(reader, old)
    if verb in {"remove", "fix", "drop"}:
        return _deprecation(reader, verb)
    if verb in _BUMP_VERBS | _MOVE_VERBS:
        return _bump(reader, verb)
    raise GoalError(f"do not understand {verb!r}: {_HINT}")


def _flag_name(text: str, flag: str) -> str:
    if not _is_name(text):
        raise GoalError(f"{flag} {text!r} is not a package name")
    return text


def _replace_flag(text: str) -> tuple[str, str]:
    old, sep, new = text.partition("=")
    if not sep:
        raise GoalError("--replace takes OLD=NEW")
    return _flag_name(old, "--replace"), _flag_name(new, "--replace")


def parse_goal(goal: str, flags: GoalFlags = GoalFlags()) -> ParsedGoal:
    """What the goal and the flags ask for. Flags win over the goal's versions (noted); a
    different package in the two is refused. A goal the grammar cannot read is fine when
    `--package` or `--replace` names the package."""
    notes: list[str] = []
    pair = _replace_flag(flags.replace) if flags.replace is not None else None
    package = _flag_name(flags.package, "--package") if flags.package is not None else None
    if pair and package and package.casefold() != pair[1].casefold():
        raise GoalError("--package and --replace name different packages")
    try:
        parsed: ParsedGoal | None = _from_text(goal)
    except GoalError:
        if not (pair or package):
            raise
        parsed = None
        notes.append("the goal text was not understood; the flags say what to do")
    if parsed is None:
        parsed = ParsedGoal((pair[1],), replaces=pair[0]) if pair else ParsedGoal((str(package),))
    else:
        named = tuple(p.casefold() for p in parsed.packages)
        if package is not None and named != (package.casefold(),):
            raise GoalError(
                f"--package {package} differs from the goal's {', '.join(parsed.packages)}"
            )
        if pair is not None:
            old = (parsed.replaces or "").casefold()
            if (old, named) != (pair[0].casefold(), (pair[1].casefold(),)):
                raise GoalError("--replace differs from the goal")
    to_version, from_version = parsed.to_version, parsed.from_version
    for flag, value, current in (
        ("--to", flags.to, parsed.to_version),
        ("--from", flags.from_version, parsed.from_version),
    ):
        if value is None:
            continue
        given = _version(value, flag)
        if current is not None and current != given:
            notes.append(f"{flag} {given} overrides {current} in the goal")
        if flag == "--to":
            to_version = given
        else:
            from_version = given
    if len(parsed.packages) > MAX_PACKAGES:
        raise GoalError(f"more than {MAX_PACKAGES} packages in one goal")
    if len({p.casefold() for p in parsed.packages}) != len(parsed.packages):
        raise GoalError("a package is named twice")
    if parsed.replaces and parsed.replaces.casefold() == parsed.packages[0].casefold():
        raise GoalError("a package cannot replace itself")
    return ParsedGoal(
        parsed.packages,
        replaces=parsed.replaces,
        from_version=from_version,
        to_version=to_version,
        deprecation=parsed.deprecation,
        notes=tuple(notes),
    )


_RELEASE = re.compile(r"[vV]?(\d{1,20}(?:\.\d{1,20})*)")


def _release(version: str) -> tuple[int, ...]:
    m = _RELEASE.match(version)
    return tuple(int(p) for p in m[1].split(".")) if m else ()


def _final(version: str) -> bool:
    return re.fullmatch(r"\d+(?:\.\d+)*(?:\.post\d+)?(?:\+.*)?", version) is not None


def _matches(target: str, info: RegistryInfo) -> bool:
    """Whether a release of the package satisfies `target`: that very version, or (for a plain
    release like `18` or `4.2`) a final, unyanked release starting with those numbers."""
    if target in info.versions:
        return True
    wanted = _release(target)
    if not _final(target):
        return False
    return any(
        _final(v) and v not in info.yanked and _release(v)[: len(wanted)] == wanted
        for v in info.versions
    )


async def _lookup(registry: RegistryClient, name: str, ecosystem: Ecosystem) -> RegistryInfo:
    try:
        return await registry.lookup(name, ecosystem)
    except UnknownPackageError:
        # npm names are lowercase but for old ones: "React" means react
        if ecosystem is Ecosystem.NODE and name != name.lower():
            return await registry.lookup(name.lower(), ecosystem)
        raise


async def build_spec(
    goal: str,
    flags: GoalFlags = GoalFlags(),
    *,
    ecosystem: Ecosystem,
    registry: RegistryClient,
) -> MigrationSpec:
    """The run's `MigrationSpec`. Raises `InputError` (exit 2) for a goal that cannot be read,
    an unknown package (`UnknownPackageError`), or a target no release satisfies."""
    parsed = parse_goal(goal, flags)
    assumptions = list(parsed.notes)
    if parsed.replaces is not None:
        await _lookup(registry, parsed.replaces, ecosystem)
    changes: list[PackageChange] = []
    for name in parsed.packages:
        info = await _lookup(registry, name, ecosystem)
        target = parsed.to_version
        if target is None:
            if info.latest_stable is None:
                raise InputError(f"{info.package} has no stable release; give --to <version>")
            target = info.latest_stable
            assumptions.append(f"no target given for {info.package}: latest stable is {target}")
        elif not _matches(target, info):
            raise InputError(f"no release of {info.package} matches {target}")
        source = parsed.from_version
        if source is not None and parsed.replaces is None:
            wanted, had = _release(target), _release(source)
            if wanted[: len(had)] < had[: len(wanted)]:
                raise InputError(f"{source} to {target} is not an upgrade of {info.package}")
        changes.append(
            PackageChange(
                name=info.package,
                from_range=source,
                to_version=target,
                replaces=parsed.replaces,
            )
        )
    if parsed.replaces is not None:
        kind = MigrationKind.REPLACE
    elif parsed.deprecation:
        kind = MigrationKind.DEPRECATION
    elif len(changes) > 1:
        kind = MigrationKind.FAMILY_BUMP
    else:
        kind = MigrationKind.BUMP
    return MigrationSpec(
        kind=kind,
        ecosystem=ecosystem,
        packages=changes,
        goal_text=goal,
        assumptions=assumptions,
    )
