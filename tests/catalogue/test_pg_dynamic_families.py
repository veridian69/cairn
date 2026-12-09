"""Dynamic statement families are registered whole (plan slice 3, PR C,
addendum point 1: a statement built from a table name or an optional
clause is one shape per text it can take).

The families are enumerated from the code in ``support.pg_families``, and
the tool's ``generate`` registers every member beside the captured shapes,
so a family's completeness does not depend on which tests ran. Here every
member of every family must be registered at its producer site, and the
families must be exactly the dynamic sites the syntax tree shows, less the
listed exemptions.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from support import pg_statements as tool
from support.pg_families import (
    EXEMPT,
    FAMILIES,
    NOT_SQL,
    _forwarded_positions,
    all_site_callees,
    classified_sites,
    classify_module,
    dynamic_sites,
    members,
    site_callees,
    stale_not_sql,
    unplaced,
)

from cairn.catalogue.pg_statements import load_document, packaged_registry
from cairn.catalogue.sql_scan import Shape, normalise

REGISTRY = packaged_registry("sqlite")
SITES = {
    Shape(tuple(entry.get("sqlite_text") or entry["text"])): set(entry["sites"])
    for entry in load_document()["statements"]
}


@pytest.mark.parametrize("family", sorted(FAMILIES))
def test_every_member_of_a_dynamic_family_is_registered(family: str) -> None:
    enumerate_family, size = FAMILIES[family]
    found = enumerate_family()
    shapes = {normalise(text)[0]: text for text, _ in found}
    assert len(shapes) == size
    missing = sorted(text for text in shapes.values() if REGISTRY.lookup(text) is None)
    assert missing == []
    unsited = sorted(
        (text, site)
        for text, site in found
        if site not in SITES.get(normalise(text)[0], set())
    )
    assert unsited == []


def test_the_families_are_exactly_the_dynamic_sites() -> None:
    dynamic = dynamic_sites()
    covered = {site for _, site in members()}
    assert covered & set(EXEMPT) == set()
    assert sorted(dynamic - covered - set(EXEMPT)) == []
    assert sorted(covered - dynamic) == []
    assert sorted(set(EXEMPT) - dynamic) == []


def test_every_sql_argument_is_classified() -> None:
    """The classifier is total: every site call that carries SQL is
    literal, a family's, exempt with its reason, a listed forwarder's
    parameter, or listed as carrying no SQL with its callee's text;
    anything else, and a listed entry gone stale, fails."""
    classified = classified_sites()
    covered = {site for _, site in members()}
    assert unplaced(classified, covered) == []
    assert stale_not_sql(classified, all_site_callees()) == []
    assert NOT_SQL


_COPIED = """\
HELPER_SQL = "SELECT 1"


def f(connection, flag):
    connection.execute("SELECT 1" if flag else "SELECT 2")
    connection.execute(_sql(flag))
    connection.execute(connection.text)
    connection.execute(HELPER_SQL)
    connection.execute("SELECT " + "1")
    connection.execute(flag)
"""


def test_a_conditional_or_helper_sql_argument_is_reported() -> None:
    classified = classify_module("src/m.py", ast.parse(_COPIED), _forwarded_positions())
    assert classified == {
        "src/m.py::f#1": "dynamic",
        "src/m.py::f#2": "unclassified",
        "src/m.py::f#3": "unclassified",
        "src/m.py::f#4": "literal",
        "src/m.py::f#5": "literal",
        "src/m.py::f#6": "unclassified",
    }
    assert unplaced(classified, set()) == [
        "src/m.py::f#1",
        "src/m.py::f#2",
        "src/m.py::f#3",
        "src/m.py::f#6",
    ]


_CALLBACKS = """\
def f(reader, uuid_factory, sql, flag, c):
    reader("SELECT 1"); reader("SELECT 2")
    a, b = uuid_factory(), uuid_factory()
    reader(sql); reader("not sql"); reader(flag.text); reader(len(sql))
    query_text = "SELECT " + "3"
    reader(query_text)
    twice = "SELECT 4"
    twice = "SELECT 5"
    reader(twice)
    reader(f"SELECT {sql}")
    c.execute(flag.text)
"""


def test_two_callback_calls_with_sql_on_one_line_are_refused(tmp_path: Path) -> None:
    tree = ast.parse(_CALLBACKS)
    # Line 4 holds four callback calls, none with an SQL first argument.
    assert tool.same_line_site_calls("src/m.py", tree) == ["src/m.py:2"]
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "m.py").write_text(_CALLBACKS, encoding="utf-8")
    with pytest.raises(tool.SiteUnresolved, match="src/m.py:2$"):
        tool.Sites(tmp_path).resolve("src/m.py:6")


def test_a_callback_call_with_a_non_sql_first_argument_is_not_a_site() -> None:
    classified = classify_module(
        "src/m.py", ast.parse(_CALLBACKS), _forwarded_positions()
    )
    # Numbering counts every callback call (#3 to #8 and #10 included); only those
    # with an SQL first argument are classified, and need no exemption.
    assert classified == {
        "src/m.py::f#1": "literal",
        "src/m.py::f#2": "literal",
        "src/m.py::f#9": "literal",
        "src/m.py::f#11": "dynamic",
        "src/m.py::f#12": "unclassified",
    }
    assert unplaced(classified, set()) == ["src/m.py::f#11", "src/m.py::f#12"]


def test_a_local_name_assigned_once_to_sql_makes_a_callback_call_a_site() -> None:
    tree = ast.parse(_CALLBACKS)
    function = tree.body[0]
    calls = {ast.unparse(c): c for c in ast.walk(function) if isinstance(c, ast.Call)}
    assert tool.sql_first_argument(calls["reader(query_text)"], function)
    assert not tool.sql_first_argument(calls["reader(twice)"], function)
    assert not tool.sql_first_argument(calls["reader(sql)"], function)


def test_a_not_sql_entry_whose_callee_changed_is_reported() -> None:
    tree = ast.parse(_CALLBACKS)
    classified = classify_module("src/m.py", tree, _forwarded_positions())
    callees = site_callees("src/m.py", tree)
    assert (
        stale_not_sql(classified, callees, {"src/m.py::f#12": ("c.execute", "")}) == []
    )
    assert stale_not_sql(
        classified, callees, {"src/m.py::f#12": ("attic.fetch", "")}
    ) == ["src/m.py::f#12: callee 'attic.fetch' is now 'c.execute'"]
    assert stale_not_sql(classified, callees, {"src/m.py::f#1": ("reader", "")}) == [
        "src/m.py::f#1: not an unclassified site"
    ]
