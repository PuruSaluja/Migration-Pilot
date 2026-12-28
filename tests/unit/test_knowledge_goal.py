"""P3-02 (FR-1, C3): goal text and flags to a `MigrationSpec`, against a registry in memory.

The 20 goals of the acceptance criterion, with the exact JSON each must give, are in
`tests/fixtures/goals.json`.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from mpilot.core.errors import InputError
from mpilot.knowledge.base import RegistryInfo
from mpilot.knowledge.goal import (
    MAX_GOAL_CHARS,
    GoalError,
    GoalFlags,
    build_spec,
    parse_goal,
)
from mpilot.knowledge.registry import UnknownPackageError
from mpilot.models.domain import Ecosystem, MigrationKind

GOALS = json.loads((Path(__file__).resolve().parents[1] / "fixtures" / "goals.json").read_text())


def releases(latest: str | None, *versions: str, yanked: tuple[str, ...] = ()) -> tuple[Any, ...]:
    return latest, versions, yanked


REGISTRY: dict[tuple[Ecosystem, str], tuple[Any, ...]] = {
    **{
        (Ecosystem.NODE, name): value
        for name, value in {
            "react": releases("18.2.0", "17.0.2", "18.0.0", "18.2.0", "19.0.0-rc.1"),
            "react-dom": releases("18.2.0", "17.0.2", "18.2.0"),
            "@types/react": releases("18.3.1", "17.0.9", "18.3.1"),
            "lodash": releases("4.17.21", "4.17.15", "4.17.21"),
            "express": releases("5.1.0", "4.21.2", "5.1.0"),
            "jest": releases("29.7.0", "27.5.1", "29.7.0"),
            "moment": releases("2.30.1", "2.30.1"),
            "date-fns": releases("3.6.0", "2.30.0", "3.6.0"),
            "dayjs": releases("1.11.13", "1.11.13"),
            "JSONStream": releases("1.3.5", "1.3.5"),
        }.items()
    },
    **{
        (Ecosystem.PYTHON, name): value
        for name, value in {
            "pydantic": releases("2.10.0", "1.10.19", "2.10.0"),
            "sqlalchemy": releases("2.0.36", "1.4.54", "2.0.36", "2.1.0b1"),
            "numpy": releases("2.2.0", "1.26.4", "2.2.0"),
            "pytest": releases("8.4.2", "7.4.4", "8.4.2"),
            "django": releases("5.2", "4.2.17", "5.2"),
            "requests": releases("2.32.3", "2.32.3"),
            "httpx": releases("0.28.1", "0.27.2", "0.28.1"),
            "pandas": releases("2.2.3", "2.2.3"),
            "gone": releases(None, "1.0rc1"),
            "pulled": releases("1.0", "1.0", "2.0", yanked=("2.0",)),
        }.items()
    },
}


class Registry:
    def __init__(self) -> None:
        self.asked: list[str] = []

    async def lookup(self, package: str, ecosystem: Ecosystem) -> RegistryInfo:
        self.asked.append(package)
        name = package.lower() if ecosystem is Ecosystem.PYTHON else package
        if (ecosystem, name) not in REGISTRY:
            raise UnknownPackageError(f"package {package!r} does not exist")
        latest, versions, yanked = REGISTRY[ecosystem, name]
        return RegistryInfo(
            package=name,
            ecosystem=ecosystem,
            versions=versions,
            latest_stable=latest,
            yanked=frozenset(yanked),
        )


def build(
    goal: str, ecosystem: str = "node", registry: Registry | None = None, **flags: str
) -> Any:
    if "from_" in flags:
        flags["from_version"] = flags.pop("from_")
    return asyncio.run(
        build_spec(
            goal,
            GoalFlags(**flags),
            ecosystem=Ecosystem(ecosystem),
            registry=registry or Registry(),
        )
    )


def test_there_are_twenty_fixture_goals_at_least() -> None:
    assert len(GOALS) >= 20
    assert len({g["goal"] + json.dumps(g.get("flags")) for g in GOALS}) == len(GOALS)


@pytest.mark.parametrize("case", GOALS, ids=[g["goal"] for g in GOALS])
def test_each_fixture_goal_gives_its_json(case: dict[str, Any]) -> None:
    spec = build(case["goal"], case["ecosystem"], **case.get("flags", {}))
    assert spec.model_dump(mode="json") == case["expected"]


@pytest.mark.parametrize(
    "goal",
    [
        "upgrade react to 18",
        "update react 18",
        "bump react@18",
        "migrate react to version v18.x",
        "UPGRADE react => 18!",
        "upgrade react from 17 to 18",
        "upgrade react, lodash & express",
        "switch from moment to date-fns 3",
        "replace moment by date-fns",
        "remove deprecated APIs of react for 18",
        "drop deprecated react usage",
        "fix react deprecations",
    ],
)
def test_the_grammar_reads(goal: str) -> None:
    if "@18" in goal:
        with pytest.raises(GoalError):
            parse_goal(goal)  # `name@version` is not in the grammar
    else:
        assert parse_goal(goal).packages


@pytest.mark.parametrize(
    "goal",
    [
        "",
        "   ",
        "make it better",
        "upgrade",
        "upgrade react to",
        "upgrade react from to 18",
        "upgrade react to 18 and fix the tests",
        "upgrade react to lts",
        "upgrade to 18",
        "upgrade react 17 to vue",
        "upgrade react, lodash to vue",
        "bump moment to date-fns",  # a replacement is asked with replace/migrate/switch
        "replace moment",
        "migrate from",
        "switch from 1 to 2",
        "replace moment with",
        "migrate from moment date-fns",
        "remove deprecated APIs react",
        "remove deprecated react",
        "remove react",
        "fix react",
        "upgrade react; rm -rf /",
        "upgrade ../../etc to 1",
        "x" * (MAX_GOAL_CHARS + 1),
    ],
)
def test_what_cannot_be_read_exits_2_and_names_the_flags(goal: str) -> None:
    with pytest.raises(GoalError) as caught:
        parse_goal(goal)
    assert isinstance(caught.value, InputError)
    if goal.strip() and len(goal) <= MAX_GOAL_CHARS:
        assert "--package" in str(caught.value) or "not a version" in str(caught.value)


def test_flags_say_it_when_the_goal_does_not() -> None:
    spec = build("make it better", package="react", to="18", from_="17")
    assert (spec.kind, spec.packages[0].from_range) == (MigrationKind.BUMP, "17")
    assert "not understood" in spec.assumptions[0]
    spec = build("???", package="react")
    assert spec.packages[0].to_version == "18.2.0"


@pytest.mark.parametrize(
    "flags",
    [
        {"package": "vue"},
        {"replace": "moment=dayjs"},
        {"replace": "moment"},
        {"replace": "=dayjs"},
        {"package": "a b"},
        {"package": "vue", "replace": "moment=dayjs"},
        {"to": "latest-ish"},
    ],
)
def test_flags_that_disagree_or_make_no_sense_are_refused(flags: dict[str, str]) -> None:
    with pytest.raises(GoalError):
        parse_goal("upgrade react to 18", GoalFlags(**flags))


def test_flags_that_agree_change_nothing() -> None:
    parsed = parse_goal(
        "replace moment with dayjs", GoalFlags(replace="Moment=DayJS", package="dayjs")
    )
    assert (parsed.replaces, parsed.packages, parsed.notes) == ("moment", ("dayjs",), ())
    assert parse_goal("upgrade react to 18", GoalFlags(package="React", to="v18")).notes == ()


@pytest.mark.parametrize(
    "goal",
    ["upgrade react and react to 18", "replace moment with moment"],
)
def test_the_same_package_twice_is_refused(goal: str) -> None:
    with pytest.raises(GoalError):
        parse_goal(goal)


def test_too_many_packages_are_refused() -> None:
    with pytest.raises(GoalError, match="more than 20"):
        parse_goal("upgrade " + ", ".join(f"p{i}" for i in range(21)))


@pytest.mark.parametrize(
    ("goal", "ecosystem"),
    [
        ("upgrade nosuchthing to 2", "node"),
        ("replace nosuchthing with dayjs", "node"),
        ("replace moment with nosuchthing", "node"),
        ("upgrade React-nope", "node"),
        ("upgrade react to 18", "python"),
    ],
)
def test_an_unknown_package_exits_2(goal: str, ecosystem: str) -> None:
    with pytest.raises(UnknownPackageError) as caught:
        build(goal, ecosystem)
    assert isinstance(caught.value, InputError)


def test_npm_names_are_tried_as_typed_then_in_lower_case() -> None:
    registry = Registry()
    assert build("upgrade React to 18", registry=registry).packages[0].name == "react"
    assert registry.asked == ["React", "react"]
    assert build("upgrade JSONStream").packages[0].name == "JSONStream"


@pytest.mark.parametrize(
    ("goal", "ecosystem", "match"),
    [
        ("upgrade react to 20", "node", "no release of react matches 20"),
        ("upgrade django to 4.5", "python", "no release"),  # the major alone is not enough
        ("upgrade react to 19.0.0-rc.9", "node", "no release"),  # no such prerelease
        ("upgrade react to 19", "node", "no release"),  # only a release candidate
        ("upgrade pulled to 2", "python", "no release"),  # only a yanked one
        ("upgrade gone", "python", "no stable release"),
        ("upgrade react 18 to 17", "node", "not an upgrade"),
    ],
)
def test_a_target_nothing_satisfies_exits_2(goal: str, ecosystem: str, match: str) -> None:
    with pytest.raises(InputError, match=match):
        build(goal, ecosystem)


@pytest.mark.parametrize(
    ("goal", "ecosystem", "target"),
    [
        ("upgrade react to 19.0.0-rc.1", "node", "19.0.0-rc.1"),  # asked for by name
        ("upgrade pulled to 2.0", "python", "2.0"),  # that very version; P6-10 rejects it
        ("upgrade lodash from 4.17.15 to 4", "node", "4"),
        ("upgrade sqlalchemy to 2.1.0b1", "python", "2.1.0b1"),
    ],
)
def test_an_exact_version_may_be_asked_for(goal: str, ecosystem: str, target: str) -> None:
    assert build(goal, ecosystem).packages[0].to_version == target


def test_an_oxford_comma_is_one_break_in_a_list() -> None:
    assert parse_goal("upgrade react, lodash, and express").packages == (
        "react",
        "lodash",
        "express",
    )


def test_several_packages_cannot_be_replaced_by_one() -> None:
    with pytest.raises(GoalError):
        parse_goal("migrate react, lodash to vue")


def test_a_goal_over_the_length_cap_is_refused_even_if_it_would_parse() -> None:
    with pytest.raises(GoalError, match="longer than"):
        parse_goal("upgrade " + "the " * 200 + "react to 18")


def test_flags_that_disagree_are_refused_when_the_goal_says_nothing() -> None:
    with pytest.raises(GoalError, match="different packages"):
        parse_goal("make it better", GoalFlags(package="vue", replace="moment=dayjs"))
