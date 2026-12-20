"""Verify the PostgreSQL test inventory against actual pytest collection."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from collections import Counter, defaultdict
from collections.abc import Sequence
from functools import cache
from pathlib import Path
from typing import TypedDict, cast

import pytest
from support.catalogue_fixture import (
    CHECKED_PACKAGES,
    COLLECTED_ENV,
    SENDS_NOTHING,
    STORE_FREE,
    identity,
    in_checked,
    load_inventory,
)

ROOT = Path(__file__).resolve().parents[2]
STATES = frozenset({"postgres", SENDS_NOTHING, STORE_FREE})
CATALOGUE_MODULES = tuple(
    f"tests/catalogue/{name}"
    for name in (
        "test_audit.py",
        "test_transactions.py",
        "test_verification.py",
        "test_proposal_verification.py",
        "test_session_verification.py",
        "test_utf8_text_columns.py",
        "test_proposal_conflicts.py",
    )
)


class Case(TypedDict):
    node: str
    postgres_mark: bool
    catalogue: bool
    skips: list[str]


class Collection(TypedDict):
    collected: list[Case]
    deselected: list[Case]


def _records(paths: Sequence[str], target: Path) -> Collection:
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "--no-cov",
            "-p",
            "no:cacheprovider",
            *paths,
        ],
        cwd=ROOT,
        env={
            **os.environ,
            "CAIRN_REQUIRE_POSTGRES": "0",
            "PYTEST_ADDOPTS": "",
            COLLECTED_ENV: str(target),
        },
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout[-2000:] + completed.stderr
    return cast(Collection, json.loads(target.read_text(encoding="utf-8")))


@cache
def _test_functions(module: str) -> frozenset[str]:
    tree = ast.parse((ROOT / module).read_text(encoding="utf-8"))
    return frozenset(
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name.startswith("test_")
    )


def _case_problems(case: Case, state: str) -> list[str]:
    node = case["node"]
    problems = []
    if state == STORE_FREE:
        if case["catalogue"] or case["postgres_mark"]:
            problems.append(f"{node}: store-free case requires PostgreSQL")
    else:
        if not case["catalogue"]:
            problems.append(f"{node}: {state} case asks for no catalogue fixture")
        if not case["postgres_mark"]:
            problems.append(f"{node}: {state} case has no postgres mark")
        if case["skips"]:
            problems.append(f"{node}: {state} case may skip via {case['skips']}")
    return problems


def _inventory_problems(
    records: Collection, inventory: dict[str, tuple[str, str]]
) -> list[str]:
    cases: dict[str, list[Case]] = defaultdict(list)
    for case in records["collected"]:
        cases[identity(case["node"])].append(case)
    counts = Counter(case["node"] for case in records["collected"])
    problems = [
        f"{node}: collected {count} times"
        for node, count in counts.items()
        if count > 1
    ]
    problems.extend(f"{case['node']}: deselected" for case in records["deselected"])
    problems.extend(
        f"{name}: missing from the inventory" for name in cases.keys() - inventory
    )
    for name, (state, reason) in inventory.items():
        if name not in cases:
            problems.append(f"{name}: in the inventory, not collected")
            continue
        if state not in STATES:
            problems.append(f"{name}: unknown state {state!r}")
            continue
        if state == SENDS_NOTHING and not reason:
            problems.append(f"{name}: {state} requires a reason")
        module, _, function = name.partition("::")
        if function not in _test_functions(module):
            problems.append(f"{name}: no top-level test function")
        for case in cases[name]:
            problems.extend(_case_problems(case, state))
    return sorted(set(problems))


def _case(**changes: object) -> Case:
    case: Case = {
        "node": "tests/catalogue/test_backend_split.py::test_a_case_is_judged_by_its_mark",
        "postgres_mark": True,
        "catalogue": True,
        "skips": [],
    }
    return cast(Case, {**case, **changes})


def test_every_planned_module_is_collected(tmp_path: Path) -> None:
    records = _records(CATALOGUE_MODULES, tmp_path / "collected.json")
    assert not records["deselected"]
    expected = {
        f"{module}::{name}"
        for module in CATALOGUE_MODULES
        for name in _test_functions(module)
    }
    assert {identity(case["node"]) for case in records["collected"]} == expected
    assert len({case["node"] for case in records["collected"]}) == len(
        records["collected"]
    )
    assert all(
        not case["catalogue"] or case["postgres_mark"] for case in records["collected"]
    )


def test_the_inventory_names_every_test_and_holds(tmp_path: Path) -> None:
    assert (
        _inventory_problems(
            _records(CHECKED_PACKAGES, tmp_path / "collected.json"), load_inventory()
        )
        == []
    )


def test_the_inventory_is_sorted_and_reads_whole() -> None:
    inventory = load_inventory()
    assert list(inventory) == sorted(inventory)
    assert all(in_checked(name.partition("::")[0]) for name in inventory)


@pytest.mark.parametrize("state", ["postgres", SENDS_NOTHING])
def test_a_converted_test_without_its_fixture_fails_the_inventory(state: str) -> None:
    case = _case(catalogue=False)
    name = case["node"]
    reason = "exercises the path before it sends SQL" if state == SENDS_NOTHING else ""
    assert _inventory_problems(
        {"collected": [case], "deselected": []}, {name: (state, reason)}
    ) == [f"{name}: {state} case asks for no catalogue fixture"]


def test_a_store_free_test_requiring_postgres_fails_the_inventory() -> None:
    case = _case()
    name = case["node"]
    assert _inventory_problems(
        {"collected": [case], "deselected": []}, {name: (STORE_FREE, "")}
    ) == [f"{name}: store-free case requires PostgreSQL"]


def test_a_case_is_judged_by_its_mark() -> None:
    assert (
        _case_problems(_case(node="misleading[test without database]"), "postgres")
        == []
    )
    assert _case_problems(
        _case(node="misleading[requires database]", postgres_mark=False), "postgres"
    ) == ["misleading[requires database]: postgres case has no postgres mark"]


@pytest.mark.parametrize("mark", ["skip", "skipif", "xfail"])
@pytest.mark.parametrize("state", ["postgres", SENDS_NOTHING])
def test_a_case_that_may_not_run_fails_the_inventory(mark: str, state: str) -> None:
    case = _case(skips=[mark])
    assert _case_problems(case, state) == [
        f"{case['node']}: {state} case may skip via {[mark]}"
    ]


def test_cases_are_counted_per_variant_and_a_deselected_one_is_missed() -> None:
    case = _case()
    name = case["node"]
    retained = _case(node=f"{name}[one]")
    hidden = _case(node=f"{name}[two]")
    assert _inventory_problems(
        {"collected": [retained], "deselected": [hidden]}, {name: ("postgres", "")}
    ) == [f"{hidden['node']}: deselected"]


def test_duplicate_cases_fail_the_inventory() -> None:
    case = _case()
    name = case["node"]
    assert _inventory_problems(
        {"collected": [case, case], "deselected": []}, {name: ("postgres", "")}
    ) == [f"{name}: collected 2 times"]


def test_an_unlisted_test_fails_even_if_deselected() -> None:
    case = _case()
    assert _inventory_problems({"collected": [], "deselected": [case]}, {}) == [
        f"{case['node']}: deselected"
    ]


def test_an_entry_with_an_unknown_state_fails_the_inventory() -> None:
    case = _case()
    name = case["node"]
    assert _inventory_problems(
        {"collected": [case], "deselected": []}, {name: ("pending", "")}
    ) == [f"{name}: unknown state 'pending'"]


def test_a_sends_nothing_entry_requires_a_reason() -> None:
    case = _case()
    name = case["node"]
    assert _inventory_problems(
        {"collected": [case], "deselected": []}, {name: (SENDS_NOTHING, "")}
    ) == [f"{name}: {SENDS_NOTHING} requires a reason"]


def test_a_test_not_at_module_level_fails_the_inventory() -> None:
    module, _, function = identity(_case()["node"]).partition("::")
    name = f"{module}::TestMoved::{function}"
    assert _inventory_problems(
        {"collected": [_case(node=name)], "deselected": []}, {name: ("postgres", "")}
    ) == [f"{name}: no top-level test function"]
