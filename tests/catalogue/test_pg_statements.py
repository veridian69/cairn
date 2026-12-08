"""Every registered shape, prepared and permission-checked as ``cairn_app``
(plan slice 3, PR C, Task C5 Step 2, with the addendum's round 1 answer 2).

``PREPARE`` checks syntax, names and operator types, with the registry's
parameter types declared as the store sends them. It does not check table
privileges; PostgreSQL checks those when the executor starts, and
``EXPLAIN (GENERIC_PLAN)`` starts it without running the statement. The
first test is the control: with one grant revoked on the test's own clone,
the ``EXPLAIN`` of a shape that needs it fails with ``42501``, while its
``PREPARE`` still succeeds. Each IN shape is taken at list lengths 1, 2, 9
and 1,000. One connection, under the store's search path, every shape in
a loop.
"""

from __future__ import annotations

from typing import Any

import psycopg
import pytest
from support.postgres import PostgresDatabase

from cairn.catalogue.pg_statements import (
    load_document,
    packaged_registry,
)
from cairn.catalogue.postgres_store import SEARCH_PATH
from cairn.catalogue.sql_scan import Shape, to_numbered

pytestmark = pytest.mark.postgres

LIST_LENGTHS = (1, 2, 9, 1000)
DOCUMENT = load_document()
REGISTRY = packaged_registry("postgres")


def _texts(shape: Shape) -> list[str]:
    """The shape's text, at each list length when it has lists; every list
    of a shape at the same length."""
    if not shape.lists:
        return [shape.render(())]
    return [shape.render((n,) * shape.lists) for n in LIST_LENGTHS]


def _prepare(cursor: Any, sql: str) -> None:
    found = REGISTRY.lookup(sql)
    assert found is not None, sql
    statement, lengths = found
    types = ", ".join(statement.types(lengths))
    numbered = to_numbered(sql)[0]
    declared = f"({types})" if types else ""
    cursor.execute(f"PREPARE cairn_shape {declared} AS {numbered}")
    cursor.execute("DEALLOCATE cairn_shape")


def _explain(cursor: Any, sql: str) -> None:
    cursor.execute(f"EXPLAIN (GENERIC_PLAN) {to_numbered(sql)[0]}")
    cursor.fetchall()


def _app(database: PostgresDatabase) -> psycopg.Connection[Any]:
    connection = psycopg.connect(database.app.conninfo().reveal())
    connection.execute(f"SET search_path = {SEARCH_PATH.format('public')}")
    connection.commit()
    return connection


def _realms_read() -> str:
    """A registered read of cairn.realms alone, with no list."""
    for entry in DOCUMENT["statements"]:
        if (
            entry["verb"] == "select"
            and entry["reads"] == ["cairn.realms"]
            and len(entry["text"]) == 1
        ):
            return str(entry["text"][0])
    raise AssertionError("no registered read of realms alone")


def test_a_revoked_grant_fails_the_explain_with_42501(
    postgres_database: PostgresDatabase,
) -> None:
    sql = _realms_read()
    with _app(postgres_database) as app:
        with app.cursor() as cursor:
            _prepare(cursor, sql)
            _explain(cursor, sql)
        app.rollback()
        with psycopg.connect(
            postgres_database.conninfo().reveal(), autocommit=True
        ) as admin:
            admin.execute("REVOKE SELECT ON cairn.realms FROM cairn_app")
            held = admin.execute(
                "SELECT pg_catalog.has_any_column_privilege("
                "'cairn_app', 'cairn.realms', 'SELECT')"
            ).fetchone()
            assert held == (False,)
        with app.cursor() as cursor:
            # PREPARE checks no table privilege.
            _prepare(cursor, sql)
            with pytest.raises(psycopg.errors.InsufficientPrivilege) as caught:
                _explain(cursor, sql)
        assert caught.value.sqlstate == "42501"
        app.rollback()


def test_every_shape_prepares_and_explains_as_cairn_app(
    postgres_database: PostgresDatabase,
) -> None:
    failures: list[str] = []
    checked = 0
    with _app(postgres_database) as app, app.cursor() as cursor:
        for entry in DOCUMENT["statements"]:
            shape = Shape(tuple(entry["text"]))
            for sql in _texts(shape):
                try:
                    with app.transaction():
                        _prepare(cursor, sql)
                        _explain(cursor, sql)
                except psycopg.Error as error:
                    failures.append(f"{error.sqlstate} {sql[:160]!r}: {error}")
                checked += 1
        app.rollback()
    assert failures == []
    lists = sum(1 for e in DOCUMENT["statements"] if len(e["text"]) > 1)
    assert checked == len(DOCUMENT["statements"]) + lists * (len(LIST_LENGTHS) - 1)
