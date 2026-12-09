"""The statement registry (plan slice 3, "PR C addendum: the statement
registry", review rounds 1 to 3): the run-time side in
``cairn.catalogue.pg_statements``, the tool and its policy in
``support.pg_statements``, and the completeness plugin in
``support.sql_shapes``.

The run-time and static tests need no server. The policy, freshness and
unused-entry tests resolve on a clone of the template as the bootstrap
superuser, in a transaction the tool rolls back.
``test_every_entry_was_issued`` is the check's entry point and skips
unless its option is given (see ``support.pg_statements``).
"""

from __future__ import annotations

import ast
import dataclasses
import hashlib
import json
import math
import os
import re
import struct
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from support import pg_statements as tool
from support import sql_shapes
from support.postgres import REQUIRE_ENV

from cairn.catalogue.pg_statements import (
    MAX_VALUES,
    StatementRefused,
    StatementRegistry,
    check_value,
    load_document,
    packaged_registry,
    postgres_octet_length,
    postgres_octets,
)
from cairn.catalogue.sql_scan import Shape, normalise, to_numbered
from cairn.catalogue.store import StoreError, Utf8Text

ROOT = Path(__file__).resolve().parents[2]
DOCUMENT = load_document()
REGISTRY = packaged_registry()


def _entries(predicate: Any) -> list[dict[str, Any]]:
    return [e for e in DOCUMENT["statements"] if predicate(e)]


def _text(entry: dict[str, Any], lengths: tuple[int, ...] | None = None) -> str:
    shape = Shape(tuple(entry["text"]))
    return shape.render(lengths or (1,) * shape.lists)


def _with(kind: str) -> dict[str, Any]:
    """A registered entry with a fixed parameter of ``kind`` and no list."""
    return _entries(
        lambda e: (
            {"type": kind} in e["parameters"]
            and not any("list" in p for p in e["parameters"])
        )
    )[0]


# --- Run time ------------------------------------------------------------------

_AUTHORISER_WORDS = (
    "BEGIN",
    "COMMIT",
    "END",
    "ROLLBACK",
    "SAVEPOINT s",
    "RELEASE s",
    "ROLLBACK TO s",
)
_OTHER_WORDS = (
    "SET synchronous_commit = off",
    "RESET ALL",
    "DO $$ BEGIN END $$",
    "CALL p()",
    "LOCK cairn.realms",
    "COPY cairn.realms TO STDOUT",
    "LISTEN x",
    "PREPARE p AS SELECT 1",
    "EXECUTE p",
    "UPDATE pg_settings SET setting = 'off' WHERE name = 'synchronous_commit'",
    "SELECT set_config('synchronous_commit', 'off', false)",
    "SELECT pg_terminate_backend(pg_backend_pid())",
)


@pytest.mark.parametrize(
    "sql",
    [
        *_AUTHORISER_WORDS,
        *(f"/* hidden */ {word}" for word in _AUTHORISER_WORDS),
        *_OTHER_WORDS,
    ],
)
def test_an_unregistered_statement_is_refused(sql: str) -> None:
    with pytest.raises(StatementRefused) as refused:
        REGISTRY.bind(sql)
    assert refused.value.code == "statement_not_registered"
    assert isinstance(refused.value, StoreError)


def test_one_character_changed_and_two_statements_are_unregistered() -> None:
    text = _text(DOCUMENT["statements"][0])
    assert REGISTRY.lookup(text) is not None
    for changed in (text[:-1] + ("x" if text[-1] != "x" else "y"), text + "; " + text):
        with pytest.raises(StatementRefused):
            REGISTRY.bind(changed)


def test_registry_cannot_be_constructed_directly() -> None:
    with pytest.raises(TypeError):
        StatementRegistry()


_VALUES = {
    "text": "x",
    "bytea": b"x",
    "bigint": 1,
}


@pytest.mark.parametrize("kind", ["text", "bytea", "bigint"])
def test_each_type_takes_exactly_its_python_type(kind: str) -> None:
    choices: dict[str, list[object]] = {
        "text": ["x"],
        "bytea": [b"x", Utf8Text("x")],
        "bigint": [1, -(2**63), 2**63 - 1],
    }
    accepted = choices[kind]
    for value in [*accepted, None]:
        check_value(value, kind)  # type: ignore[arg-type]
    refused: list[object] = [True, False, 1.0, bytearray(b"x"), memoryview(b"x"), [1]]
    refused += [v for k, vs in _VALUES.items() if k != kind for v in [vs]]
    if kind == "text":
        refused.append(Utf8Text("x"))
    for value in refused:
        with pytest.raises(StatementRefused):
            check_value(value, kind)  # type: ignore[arg-type]
    if kind == "bigint":
        for value in (2**63, -(2**63) - 1):
            with pytest.raises(StatementRefused) as out:
                check_value(value, "bigint")
            assert out.value.code == "statement_value_range"


def test_a_bind_checks_each_value_and_the_count() -> None:
    for kind in ("text", "bytea", "bigint"):
        entry = _with(kind)
        values = [_VALUES[p["type"]] for p in entry["parameters"]]
        bound = REGISTRY.bind(_text(entry), values)
        assert bound.types == tuple(p["type"] for p in entry["parameters"])
        assert len(bound.type_oids) == len(values)
        wrong = list(values)
        position = [p["type"] for p in entry["parameters"]].index(kind)
        wrong[position] = "x" if kind != "text" else b"x"
        with pytest.raises(StatementRefused) as refused:
            REGISTRY.bind(_text(entry), wrong)
        assert refused.value.code == "statement_value_type"
        with pytest.raises(StatementRefused) as refused:
            REGISTRY.bind(_text(entry), values[:-1])
        assert refused.value.code == "statement_value_count"


def test_a_batch_whose_last_row_is_wrong_is_refused_whole() -> None:
    entry = _with("text")
    good = [_VALUES[p["type"]] for p in entry["parameters"]]
    bad = list(good)
    bad[[p["type"] for p in entry["parameters"]].index("text")] = b"x"
    assert len(REGISTRY.bind_many(_text(entry), [good, good]).rows) == 2
    with pytest.raises(StatementRefused):
        REGISTRY.bind_many(_text(entry), [good, good, bad])


def test_the_type_vector_follows_each_lists_length() -> None:
    entry = _entries(lambda e: sum("list" in p for p in e["parameters"]) >= 2)[0]
    lists = sum("list" in p for p in entry["parameters"])
    lengths = tuple(range(1, lists + 1))
    expected: list[str] = []
    remaining = iter(lengths)
    for parameter in entry["parameters"]:
        if "list" in parameter:
            expected += [parameter["list"]] * next(remaining)
        else:
            expected.append(parameter["type"])
    found = REGISTRY.lookup(_text(entry, lengths))
    assert found is not None
    statement, seen = found
    assert seen == lengths
    assert statement.types(lengths) == tuple(expected)


def test_more_values_than_sqlite_takes_are_refused() -> None:
    entry = _entries(
        lambda e: (
            sum("list" in p for p in e["parameters"]) == 1 and len(e["parameters"]) == 1
        )
    )[0]
    with pytest.raises(StatementRefused) as refused:
        REGISTRY.bind(_text(entry, (MAX_VALUES + 1,)), ["x"] * (MAX_VALUES + 1))
    assert refused.value.code == "statement_too_many_values"


def test_the_octets_sites_register_both_texts() -> None:
    dialect = _entries(lambda e: "sqlite_text" in e)
    assert dialect
    sqlite = packaged_registry("sqlite")
    for entry in dialect:
        pg = _text(entry)
        lite = Shape(tuple(entry["sqlite_text"])).render(
            (1,) * Shape(tuple(entry["text"])).lists
        )
        assert "AS BLOB" not in pg and "AS BLOB" in lite
        assert REGISTRY.lookup(pg) is not None and REGISTRY.lookup(lite) is None
        assert sqlite.lookup(lite) is not None
    assert postgres_octets("p.body") == "cairn.octets(p.body)"
    assert postgres_octet_length("body") == "octet_length(body)"


@pytest.mark.parametrize(
    "document",
    [
        {"format": 2, "statements": []},
        {
            "format": 1,
            "statements": [{"text": ["SELECT ?"], "verb": "select", "parameters": []}],
        },
        {
            "format": 1,
            "statements": [{"text": ["SELECT 1"], "verb": "merge", "parameters": []}],
        },
        {
            "format": 1,
            "statements": [
                {"text": ["SELECT 1"], "verb": "select", "parameters": []},
                {"text": ["SELECT 1"], "verb": "select", "parameters": []},
            ],
        },
    ],
)
def test_an_inconsistent_document_is_refused(document: dict[str, Any]) -> None:
    with pytest.raises(StatementRefused) as refused:
        StatementRegistry.from_document(document)
    assert refused.value.code == "statement_registry_invalid"


def _one(**entry: Any) -> dict[str, Any]:
    return {"format": 1, "statements": [entry]}


_TWO = ["SELECT a FROM t WHERE b = ? AND c IN ", ""]


@pytest.mark.parametrize(
    "document",
    [
        pytest.param(
            _one(
                text=_TWO,
                verb="select",
                parameters=[{"list": "text"}, {"type": "bigint"}],
            ),
            id="declarations-swapped",
        ),
        pytest.param(
            _one(
                text=["SELECT ?", ""],
                verb="select",
                parameters=[{"list": "text"}, {"type": "text"}],
            ),
            id="list-before-its-placeholder",
        ),
        pytest.param(
            _one(text=["SELECT ?"], verb="select", parameters=[{"type": ["text"]}]),
            id="list-valued-type",
        ),
        pytest.param(
            _one(text=["SELECT ?"], verb="select", parameters=[{"list": {"a": 1}}]),
            id="mapping-valued-list",
        ),
        pytest.param(
            _one(text=["SELECT 1"], verb=["select"], parameters=[]),
            id="list-valued-verb",
        ),
        pytest.param(
            _one(text=["SELECT 1"], verb={"select": 1}, parameters=[]),
            id="mapping-valued-verb",
        ),
        pytest.param({"format": True, "statements": []}, id="boolean-format"),
        pytest.param({"format": 1.0, "statements": []}, id="float-format"),
        pytest.param(
            _one(text=["SELECT 1"], verb="select", parameters=[], sites=[1]),
            id="integer-site",
        ),
        pytest.param(
            _one(text=["SELECT 1;"], verb="select", parameters=[]),
            id="unscannable-text",
        ),
        pytest.param(
            _one(text=["SELECT 1"], verb="select", parameters=[[]]), id="list-parameter"
        ),
        # Design note 3, decision 19: the loader binds no vector and no
        # configuration, as the policy's PREPARE check admits neither.
        *(
            pytest.param(
                _one(
                    text=["SELECT length(?)"], verb="select", parameters=[{"type": t}]
                ),
                id=f"{t}-parameter",
            )
            for t in ("tsvector", "regconfig")
        ),
    ],
)
def test_a_malformed_document_raises_only_the_closed_code(
    document: dict[str, Any],
) -> None:
    with pytest.raises(StatementRefused) as refused:
        StatementRegistry.from_document(document)
    assert refused.value.code == "statement_registry_invalid"


def test_the_declarations_in_text_order_are_admitted() -> None:
    registry = StatementRegistry.from_document(
        _one(
            text=_TWO, verb="select", parameters=[{"type": "bigint"}, {"list": "text"}]
        )
    )
    bound = registry.bind("SELECT a FROM t WHERE b = ? AND c IN (?, ?)", (1, "x", "y"))
    assert bound.types == ("bigint", "text", "text")


@pytest.mark.parametrize(
    "values",
    [
        pytest.param("x", id="str"),
        pytest.param({"a": 1}, id="dict"),
        pytest.param({1}, id="set"),
        pytest.param(iter([1]), id="iterator"),
        pytest.param((v for v in [1]), id="generator"),
        pytest.param(b"x", id="bytes"),
    ],
)
def test_a_row_is_a_list_or_a_tuple(values: Any) -> None:
    registry = StatementRegistry.from_document(
        _one(text=["SELECT ?"], verb="select", parameters=[{"type": "text"}])
    )
    registry.bind("SELECT ?", ["x"])
    registry.bind("SELECT ?", ("x",))
    with pytest.raises(StatementRefused) as refused:
        registry.bind("SELECT ?", values)
    assert refused.value.code == "statement_value_count"
    with pytest.raises(StatementRefused) as refused:
        registry.bind_many("SELECT ?", [("x",), values])
    assert refused.value.code == "statement_value_count"


def test_the_file_is_deterministic() -> None:
    raw = tool.REGISTRY_PATH.read_text(encoding="utf-8")
    assert tool.dump(json.loads(raw)) == raw


# --- Static ------------------------------------------------------------------


def test_no_module_above_the_seam_imports_a_driver() -> None:
    found = tool.driver_imports()
    assert set(found) <= tool.ADAPTER_MODULES, sorted(set(found) - tool.ADAPTER_MODULES)
    assert set(found) == tool.ADAPTER_MODULES


def test_the_forwarders_are_exactly_the_listed_ones() -> None:
    assert tool.forwarders_found() == tool.FORWARDERS


def test_nothing_under_src_builds_a_registry_but_the_loader() -> None:
    assert tool.registry_builders(tool.SRC) == [
        ("src/cairn/catalogue/pg_statements.py", "packaged_registry")
    ]
    in_tests = {path for path, _ in tool.registry_builders(ROOT / "tests")}
    assert in_tests <= {
        "tests/support/sql_shapes.py",
        "tests/support/pg_statements.py",
        "tests/catalogue/test_pg_statement_registry.py",
    }


# --- The completeness plugin ---------------------------------------------------

_INSTANCE = UUID("11111111-1111-4111-8111-111111111111")
_NOW = datetime(2026, 8, 5, 12, 0, 0, tzinfo=UTC)


@pytest.fixture
def store(tmp_path: Path) -> Any:
    from support.store import catalogue_store

    from cairn.catalogue.migration import migrate_catalogue
    from cairn.runtime.config import CairnConfig, HttpConfig, PathConfig

    migrate_catalogue(
        CairnConfig(
            schema_version="cairn.config/v1",
            instance_id=_INSTANCE,
            mode="test",
            http=HttpConfig(host="127.0.0.1", port=8000),
            paths=PathConfig(data=tmp_path, credentials=tmp_path / "credentials"),
        ),
        lambda: _NOW,
    )
    return catalogue_store(tmp_path)


def _producer(name: str, body: str) -> Any:
    """A function whose frame is under src/cairn, as a producer's is."""
    namespace: dict[str, Any] = {}
    filename = str(ROOT / "src" / "cairn" / f"{name}.py")
    exec(compile(body, filename, "exec"), namespace)  # noqa: S102
    return namespace


# A registered read with one text parameter, as SQLite sends it.
_READ = _text(
    _entries(
        lambda e: (
            e["verb"] == "select"
            and e["parameters"] == [{"type": "text"}]
            and "sqlite_text" not in e
        )
    )[0]
)


@pytest.fixture
def plugin() -> Iterator[list[Any]]:
    restores: list[Any] = []
    yield restores
    for restore in reversed(restores):
        restore()
    with sql_shapes._lock:
        sql_shapes._misses.clear()


def test_an_unregistered_shape_from_cairn_fails_at_the_call(
    store: Any, plugin: list[Any]
) -> None:
    assert packaged_registry("sqlite").lookup(_READ) is not None
    empty = StatementRegistry.from_document(
        {"format": 1, "statements": []}, dialect="sqlite"
    )
    plugin.append(
        sql_shapes.install(empty, sql_shapes.default_classifier(), fail=True, log=False)
    )
    code = _producer(
        "fake_producer", "def run(c):\n    return c.execute(SQL, ('x',))\n"
    )
    code["SQL"] = _READ
    with store.read() as connection:
        # The test's own SQL is outside the check.
        connection.execute(_READ, ("x",))
        with pytest.raises(pytest.fail.Exception, match="fake_producer.py:2"):
            code["run"](connection)
    # The plugin also fails the test after the call; this one expected it.
    with sql_shapes._lock:
        assert len(sql_shapes._misses) == 1
        sql_shapes._misses.clear()


def test_two_producers_through_one_forwarder_are_two_sites(
    store: Any, plugin: list[Any]
) -> None:
    plugin.append(
        sql_shapes.install(
            packaged_registry("sqlite"),
            sql_shapes.default_classifier(),
            fail=True,
            log=True,
        )
    )
    code = _producer(
        "fake_producers",
        "from cairn.authority.gate import fetch_from\n"
        "def one(c):\n    return fetch_from(c)(SQL, ('x',))\n"
        "def two(c):\n    return fetch_from(c)(SQL, ('y',))\n",
    )
    code["SQL"] = _READ
    with sql_shapes._lock:
        before = set(sql_shapes._seen)
    with store.read() as connection:
        code["one"](connection)
        code["two"](connection)
    with sql_shapes._lock:
        added = set(sql_shapes._seen) - before
        sql_shapes._seen.difference_update(added)
    sites = {producer for _, sql, producer in added if sql == _READ}
    assert sites == {
        "src/cairn/fake_producers.py:3",
        "src/cairn/fake_producers.py:5",
    }


def test_the_frame_is_read_only_on_a_miss(store: Any, plugin: list[Any]) -> None:
    calls: list[object] = []

    class Counting(sql_shapes.Classifier):
        def producer(self, frame: Any) -> str | None:
            calls.append(frame)
            return super().producer(frame)

    classifier = Counting(tool.FORWARDERS, tool.ADAPTER_MODULES)
    plugin.append(
        sql_shapes.install(
            packaged_registry("sqlite"), classifier, fail=True, log=False
        )
    )
    with store.read() as connection:
        connection.execute(_READ, ("x",))
        assert calls == []
        connection.execute("SELECT 1 FROM realms WHERE 0")
        assert len(calls) == 1


_ESCAPES = """\
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterator
from uuid import UUID

import pytest
from support.pg_statements import ROOT

UNREGISTERED = "SELECT 1 FROM realms WHERE 0 = 0 AND 1 = 1"
REGISTERED = {registered!r}


def _producer(name: str, body: str) -> Any:
    namespace: dict[str, Any] = {{"SQL": UNREGISTERED}}
    filename = str(ROOT / "src" / "cairn" / f"{{name}}.py")
    exec(compile(body, filename, "exec"), namespace)
    return namespace


@pytest.fixture
def store(tmp_path: Path) -> Any:
    from support.store import catalogue_store

    from cairn.catalogue.migration import migrate_catalogue
    from cairn.runtime.config import CairnConfig, HttpConfig, PathConfig

    migrate_catalogue(
        CairnConfig(
            schema_version="cairn.config/v1",
            instance_id=UUID("00000000-0000-4000-8000-000000000001"),
            mode="test",
            http=HttpConfig(host="127.0.0.1", port=8000),
            paths=PathConfig(data=tmp_path, credentials=tmp_path / "credentials"),
        ),
        lambda: datetime(2026, 8, 5, tzinfo=UTC),
    )
    return catalogue_store(tmp_path)


SWALLOW = _producer(
    "escape_swallow",
    "def run(c):\\n    try:\\n        c.execute(SQL)\\n    except BaseException:\\n        pass\\n",
)
CALLBACK = _producer(
    "escape_callback",
    "import contextlib\\ndef run(c):\\n    with contextlib.ExitStack() as stack:\\n"
    "        stack.callback(c.execute, SQL)\\n",
)
THREAD = _producer(
    "escape_thread",
    "import threading\\ndef run(c):\\n    t = threading.Thread(target=c.execute, args=(SQL,))\\n"
    "    t.start()\\n    t.join()\\n",
)


def test_control_registered(store: Any) -> None:
    with store.read() as c:
        c.execute(REGISTERED, ("x",))


@pytest.fixture
def swallowed_in_setup(store: Any) -> Iterator[None]:
    with store.read() as c:
        SWALLOW["run"](c)
    yield


def test_swallowed_in_setup(swallowed_in_setup: None) -> None:
    pass


@pytest.fixture
def swallowed_in_teardown(store: Any) -> Iterator[None]:
    yield
    with store.read() as c:
        SWALLOW["run"](c)


def test_swallowed_in_teardown(swallowed_in_teardown: None) -> None:
    pass


def test_called_back_from_contextlib(store: Any) -> None:
    with store.read() as c:
        CALLBACK["run"](c)


def test_thread_target(store: Any) -> None:
    with store.read() as c:
        THREAD["run"](c)
"""


def _inner_env() -> dict[str, str]:
    """The environment of an inner pytest session. It must not write into an
    outer capture, and must not inherit the PostgreSQL gate: under
    ``CAIRN_REQUIRE_POSTGRES=1`` the gate refuses a probe that holds no
    postgres-marked test before the plugin under test has anything to read."""
    return {
        k: v
        for k, v in os.environ.items()
        if k not in (sql_shapes.LOG_ENV, "PYTEST_XDIST_WORKER", REQUIRE_ENV)
    }


def test_the_plugin_fails_each_demonstrated_escape(tmp_path: Path) -> None:
    """The security review's escapes, run as an inner session with the
    plugin as the suite loads it: each now fails its test."""
    import subprocess
    import xml.etree.ElementTree as ElementTree

    probe = tmp_path / "test_escapes.py"
    probe.write_text(_ESCAPES.format(registered=_READ), encoding="utf-8")
    report = tmp_path / "report.xml"
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--no-cov",
            "-q",
            "-p",
            "no:cacheprovider",
            "-c",
            str(ROOT / "pyproject.toml"),
            "--rootdir",
            str(ROOT),
            f"--junitxml={report}",
            str(probe),
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        env=_inner_env(),
    )
    outcomes: dict[str, set[str]] = {}
    for case in ElementTree.parse(report).getroot().iter("testcase"):
        outcomes.setdefault(case.get("name", ""), set()).update(
            child.tag for child in case if child.tag in ("failure", "error")
        )
    assert outcomes == {
        "test_control_registered": set(),
        "test_swallowed_in_setup": {"error"},
        "test_swallowed_in_teardown": {"error"},
        "test_called_back_from_contextlib": {"failure"},
        "test_thread_target": {"failure"},
    }


def test_an_installed_cairn_outside_the_checkout_is_refused(plugin: list[Any]) -> None:
    sql_shapes.verify_provenance()
    fake = "/usr/lib/python3/site-packages/cairn/__init__.py"
    with pytest.raises(sql_shapes.ProvenanceError):
        sql_shapes.verify_provenance(fake)
    with pytest.raises(sql_shapes.ProvenanceError):
        sql_shapes.install(
            packaged_registry("sqlite"),
            sql_shapes.default_classifier(),
            fail=True,
            log=False,
            package_file=fake,
        )


# --- Policy, on the pinned server ------------------------------------------------


@pytest.fixture
def resolver(postgres_database: Any) -> Iterator[tool.Resolver]:
    import psycopg

    with psycopg.connect(postgres_database.conninfo().reveal()) as connection:
        try:
            yield tool.Resolver(connection)
        finally:
            connection.rollback()


def _rule(resolver: tool.Resolver, sql: str, **options: Any) -> str:
    with pytest.raises(tool.PolicyRefusal) as refused:
        resolver.resolve(normalise(sql)[0], **options)
    return refused.value.rule


_CALLS = (
    "set_config('a.b', 'c', false)",
    "pg_terminate_backend(0)",
    "pg_cancel_backend(0)",
    "pg_advisory_lock(1)",
    "pg_sleep(0)",
    "nextval('cairn.projection_outbox_sequence_seq')",
    "setval('cairn.projection_outbox_sequence_seq', 1)",
    "lo_import('/nonexistent')",
    "current_setting('search_path')",
)


def _spellings(call: str) -> list[str]:
    name, rest = call.split("(", 1)
    return [
        f"pg_catalog.{name}({rest}",
        f"{name.upper()}({rest}",
        f'"{name}"({rest}',
        f"{name} /* c */ ({rest}",
    ]


def _contexts(expression: str) -> list[str]:
    return [
        f"SELECT {expression}",
        f"SELECT realm_id FROM realms WHERE {expression} IS NULL",
        f"WITH w AS (SELECT {expression} AS v) SELECT v FROM w",
        f"DELETE FROM realms WHERE realm_id = ? RETURNING {expression}",
        f"INSERT INTO realms (realm_id, created_at) VALUES (?, {expression})",
        f"UPDATE realms SET created_at = ? WHERE realm_id = ? AND {expression} IS NULL",
        f"INSERT INTO realms (realm_id, created_at) VALUES (?, ?) RETURNING {expression}",
    ]


# The rule each context refuses a changing function by: the function rule
# wherever the walk reaches the call; the CTE and assignment rules first
# where the statement's form is refused before it.
_CONTEXT_RULES = (
    "function",
    "function",
    "cte",
    "function",
    "assignment",
    "function",
    "function",
)


@pytest.mark.postgres
def test_the_four_statements_of_the_brief(resolver: tool.Resolver) -> None:
    identity = _entries(
        lambda e: e["text"][0].startswith("INSERT INTO projection_outbox ")
    )
    assert (
        identity
        and "sequence" not in identity[0]["writes"]["cairn.projection_outbox"]["insert"]
    )
    effect = DOCUMENT["effects"]["cairn.projection_outbox"]["insert"]
    assert effect["identity"] == [
        {
            "column": "sequence",
            "kind": "a",
            "sequence": "cairn.projection_outbox_sequence_seq",
        }
    ]
    assert _rule(resolver, _OTHER_WORDS[-3]) == "relation"
    assert _rule(resolver, _OTHER_WORDS[-2]) == "function"
    assert _rule(resolver, _OTHER_WORDS[-1]) == "function"


@pytest.mark.postgres
def test_changing_functions_are_refused_everywhere(resolver: tool.Resolver) -> None:
    statements = [
        (f"{context}:{spelling}", sql)
        for call in _CALLS
        for spelling in _spellings(call)
        for context, sql in enumerate(_contexts(spelling))
    ]
    found = _partition(resolver, statements)
    expected: dict[str, list[str]] = {}
    for label, _ in statements:
        expected.setdefault(_CONTEXT_RULES[int(label.split(":")[0])], []).append(label)
    assert found == expected
    per = len(_CALLS) * 4
    assert {k: len(v) for k, v in found.items()} == {
        "function": 5 * per,
        "cte": per,
        "assignment": per,
    }


def _refusal(resolver: tool.Resolver, sql: str) -> tool.PolicyRefusal:
    with pytest.raises(tool.PolicyRefusal) as refused:
        resolver.resolve(normalise(sql)[0])
    return refused.value


def _prepare_refuses(resolver: tool.Resolver, sql: str) -> str:
    """The SQLSTATE with which PREPARE itself refuses ``sql``."""
    import psycopg

    connection = resolver.connection
    connection.execute("SAVEPOINT probe")
    try:
        connection.execute(f"PREPARE probe AS {to_numbered(sql)[0]}")
    except psycopg.Error as error:
        connection.execute("ROLLBACK TO SAVEPOINT probe")
        return str(error.sqlstate)
    connection.execute("DEALLOCATE probe")
    connection.execute("RELEASE SAVEPOINT probe")
    return "prepared"


def _partition(
    resolver: tool.Resolver, statements: list[tuple[str, str]]
) -> dict[str, list[str]]:
    """Each statement by what refuses it: a policy rule by name, or
    ``server SQLSTATE`` when PREPARE itself refuses it first, which the
    test confirms by preparing the statement on its own."""
    found: dict[str, list[str]] = {}
    for label, sql in statements:
        refusal = _refusal(resolver, sql)
        key = refusal.rule
        if refusal.rule == "server":
            sqlstate = refusal.detail.split(":")[0]
            assert _prepare_refuses(resolver, sql) == sqlstate, label
            key = f"server {sqlstate}"
        found.setdefault(key, []).append(label)
    return found


@pytest.mark.postgres
def test_every_volatile_catalogue_function_is_refused(resolver: tool.Resolver) -> None:
    """Every volatile pg_catalog function, offered in a select list. The
    function rule refuses those the server can prepare and that return a
    single value. A set-returning function is refused one step earlier, by
    the query's own field ``hasTargetSRFs`` (``field_value``), before the
    walk reaches the call. PREPARE refuses the rest: a NULL cannot be
    supplied as ``internal`` (42846), and the four logical-slot functions
    take a variadic ``text[]`` that a plain NULL does not match (42883)."""
    rows = resolver.connection.execute(
        "SELECT p.proname::text, array(SELECT pg_catalog.format_type(t, NULL) "
        "FROM unnest(p.proargtypes::oid[]) t), p.proretset "
        "FROM pg_catalog.pg_proc p "
        "WHERE p.pronamespace = 'pg_catalog'::regnamespace AND p.provolatile = 'v' "
        "AND p.prokind = 'f' ORDER BY 1, 2"
    ).fetchall()
    statements, returns_set = [], set()
    for name, types, retset in rows:
        label = f"{name}({', '.join(types)})"
        arguments = ", ".join(f"NULL::{t}" for t in types)
        statements.append((label, f'SELECT pg_catalog."{name}"({arguments})'))
        if retset:
            returns_set.add(label)
    found = _partition(resolver, statements)
    assert {k: len(v) for k, v in found.items()} == {
        "function": 224,
        "field_value": 29,
        "server 42846": 12,
        "server 42883": 4,
    }
    assert set(found["field_value"]) == returns_set - {
        label for key in ("server 42846", "server 42883") for label in found[key]
    }
    for label in found["server 42846"]:
        assert "internal" in label, label
    assert all(label.startswith("pg_logical_slot_") for label in found["server 42883"])


@pytest.mark.postgres
def test_every_relation_public_can_reach_is_refused(resolver: tool.Resolver) -> None:
    """Every relation outside the manifest that PUBLIC can read is refused
    by the relation rule when read; each one PUBLIC can write, when
    updated. A DELETE of a view without a delete rule is refused by
    PREPARE itself (55000), whose rewriter finds nothing to run."""
    rows = resolver.connection.execute(
        "SELECT n.nspname::text, c.relname::text, "
        "bool_or(a.privilege_type <> 'SELECT'), "
        "(SELECT attname::text FROM pg_catalog.pg_attribute "
        " WHERE attrelid = c.oid AND attnum = 1) "
        "FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "CROSS JOIN LATERAL aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) a "
        "WHERE a.grantee = 0 AND c.relkind IN ('r', 'v', 'm', 'f', 'p') "
        "AND n.nspname NOT IN ('cairn', 'cairn_index') GROUP BY 1, 2, 4 ORDER BY 1, 2"
    ).fetchall()
    reads = [(f"{s}.{n}", f'SELECT 1 FROM "{s}"."{n}"') for s, n, _, _ in rows]
    writable = [(s, n, c) for s, n, w, c in rows if w]
    writes = [
        (f"update {s}.{n}", f'UPDATE "{s}"."{n}" SET "{c}" = NULL')
        for s, n, c in writable
    ] + [(f"delete {s}.{n}", f'DELETE FROM "{s}"."{n}"') for s, n, _ in writable]
    assert {k: len(v) for k, v in _partition(resolver, reads).items()} == {
        "relation": 190
    }
    assert _partition(resolver, writes) == {
        "relation": ["update pg_catalog.pg_settings"],
        "server 55000": ["delete pg_catalog.pg_settings"],
    }


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("sql", "rule"),
    [
        ("SELECT realm_id FROM realms WHERE realm_id = ? FOR UPDATE", "row_lock"),
        ("SELECT realm_id FROM realms FOR SHARE", "row_lock"),
        (
            "WITH d AS (DELETE FROM realms RETURNING realm_id) SELECT realm_id FROM d",
            "data_modifying_cte",
        ),
        ("WITH w AS (SELECT 1 AS v) SELECT v FROM w", "cte"),
        (
            "SELECT realm_id FROM realms INTERSECT SELECT realm_id FROM realms",
            "set_operation",
        ),
        (
            "SELECT realm_id FROM realms EXCEPT SELECT realm_id FROM realms",
            "set_operation",
        ),
        (
            "SELECT realm_id FROM realms UNION SELECT realm_id FROM realms "
            "UNION SELECT realm_id FROM realms",
            "set_operation",
        ),
        (
            "SELECT realm_id FROM realms WHERE set_config('a.b', 'c', false) = realm_id "
            "UNION SELECT realm_id FROM realms",
            "function",
        ),
        (
            "SELECT realm_id FROM realms UNION SELECT realm_id FROM realms "
            "WHERE realm_id = (SELECT pg_catalog.current_setting('search_path'))",
            "function",
        ),
        ("SELECT x FROM (SELECT realm_id AS x FROM realms) s", "range_table_entry"),
        ("SELECT generate_series(1, 2)", "field_value"),
        ("SELECT * FROM generate_series(1, 2)", "function_in_from"),
        ("SELECT CURRENT_USER", "node_kind"),
        ("SELECT nextval('cairn.projection_outbox_sequence_seq')", "function"),
        ("SELECT json_object('a': 1)", "node_kind"),
        ("SELECT ARRAY[1]::bigint[]", "array"),
        ("SELECT (SELECT set_config('a.b', 'c', false))", "function"),
        ("SELECT count(DISTINCT realm_id) FROM realms", "field_value"),
        ("SELECT 1 FROM realms WHERE ? = ?", "collation"),
        ("SELECT cairn.json_valid(realm_id) FROM realms", "function"),
        ("SELECT cairn.refuse()", "function"),
        (
            "INSERT INTO realms (realm_id, created_at) VALUES (?, COALESCE(?, 'fallback'))",
            "assignment",
        ),
        (
            "INSERT INTO realms (realm_id, created_at) VALUES (?, COALESCE(?, 'fallback')), "
            "(?, COALESCE(?, 'fallback'))",
            "assignment",
        ),
        (
            "INSERT INTO realms (realm_id, created_at) SELECT realm_id, created_at FROM realms",
            "assignment",
        ),
        (
            "INSERT INTO realms (realm_id, created_at) VALUES (?, concat(?::bytea))",
            "assignment",
        ),
        # The seven conversion routes (3c Q4): bytes into text, text into bytes.
        (
            "INSERT INTO realms (realm_id, created_at) VALUES (?, encode(?, 'hex'))",
            "assignment",
        ),
        (
            "INSERT INTO realms (realm_id, created_at) VALUES (?, convert_from(?, 'UTF8'))",
            "assignment",
        ),
        (
            "INSERT INTO realms (realm_id, created_at) VALUES (?, ?::bytea::text)",
            "assignment",
        ),
        (
            "INSERT INTO realms (realm_id, created_at) VALUES (?, ?::bytea)",
            "assignment",
        ),
        (
            "UPDATE evidence_outbox SET payload = convert_to(?, 'UTF8') WHERE work_id = ?",
            "assignment",
        ),
        (
            "UPDATE evidence_outbox SET payload = decode(?, 'hex') WHERE work_id = ?",
            "assignment",
        ),
        (
            "UPDATE evidence_outbox SET payload = ?::text::bytea WHERE work_id = ?",
            "assignment",
        ),
        (
            "WITH supplied(v) AS (VALUES (?)) UPDATE evidence_outbox SET payload = "
            "supplied.v FROM supplied WHERE work_id = ?",
            "server",
        ),
        (
            "SELECT ? " + ", ?" * 98 + " FROM realms WHERE realm_id IN (?)",
            "argument_bound",
        ),
    ],
)
def test_the_policy_refuses_by_the_rule_named(
    resolver: tool.Resolver, sql: str, rule: str
) -> None:
    assert _rule(resolver, sql) == rule


@pytest.mark.postgres
def test_a_kind_the_list_lacks_is_refused(resolver: tool.Resolver) -> None:
    def rename(tree: Any) -> Any:
        query = tree[0][0]
        fields = tuple(
            (k, dataclasses.replace(v, kind="FROMEXPRX") if k == "jointree" else v)
            for k, v in query.fields
        )
        return [[tool.Node(query.kind, fields)]]

    entry = DOCUMENT["statements"][0]
    assert _rule(resolver, _text(entry), mutate=rename) == "node_kind"


@pytest.mark.postgres
def test_an_unaccounted_field_is_refused(resolver: tool.Resolver) -> None:
    def extend(tree: Any) -> Any:
        query = tree[0][0]
        return [[tool.Node(query.kind, (*query.fields, ("newField", None)))]]

    assert _rule(resolver, _text(DOCUMENT["statements"][0]), mutate=extend) == (
        "unaccounted_field"
    )


def _narrowed(resolver: tool.Resolver, *, support: dict[str, str]) -> tool.Resolver:
    resolver.policy = dataclasses.replace(resolver.policy, support=support)
    return resolver


@pytest.mark.postgres
def test_an_aggregate_with_an_unlisted_transition_function_is_refused(
    resolver: tool.Resolver,
) -> None:
    entry = _entries(lambda e: "pg_catalog.count()" in e["functions"])[0]
    support = {
        k: v
        for k, v in tool.SUPPORT_ROUTINES.items()
        if k != "pg_catalog.int8inc(bigint)"
    }
    assert (
        _rule(_narrowed(resolver, support=support), _text(entry)) == "support_routine"
    )


@pytest.mark.postgres
def test_a_row_comparison_with_unlisted_support_is_refused(
    resolver: tool.Resolver,
) -> None:
    """A bigint row comparison on a table with no bigint index and no other
    bigint operator: btint8cmp is needed by the row comparison alone."""
    sql = "SELECT 1 FROM evidence_outbox WHERE (attempts, attempts) > (?, ?)"
    entry = resolver.resolve(normalise(sql)[0])
    assert "pg_catalog.btint8cmp(bigint,bigint)" in entry["support"]
    assert "ROWCOMPAREEXPR" in entry["node_kinds"]
    support = {
        k: v
        for k, v in tool.SUPPORT_ROUTINES.items()
        if k != "pg_catalog.btint8cmp(bigint,bigint)"
    }
    with pytest.raises(tool.PolicyRefusal) as refused:
        _narrowed(resolver, support=support).resolve(normalise(sql)[0])
    assert refused.value.rule == "support_routine"
    assert "of row comparison" in refused.value.detail


@pytest.mark.postgres
def test_a_real_sort_needs_its_sort_support(resolver: tool.Resolver) -> None:
    entry = _entries(
        lambda e: re.search(
            r"ORDER BY \w*\.?recorded_at, \w*\.?fact_id", "".join(e["text"])
        )
    )[0]
    numbered, _ = to_numbered(_text(entry))
    connection = resolver.connection
    for setting in ("enable_indexscan", "enable_indexonlyscan", "enable_bitmapscan"):
        connection.execute(f"SET LOCAL {setting} = off")
    plan = json.dumps(
        connection.execute(
            f"EXPLAIN (GENERIC_PLAN, FORMAT JSON) {numbered}"
        ).fetchone()[0]
    )
    assert '"Node Type": "Sort"' in plan
    resolver.resolve(Shape(tuple(entry["text"])))
    support = {
        k: v
        for k, v in tool.SUPPORT_ROUTINES.items()
        if k != "pg_catalog.bttextsortsupport(internal)"
    }
    assert (
        _rule(_narrowed(resolver, support=support), _text(entry)) == "support_routine"
    )


@pytest.mark.postgres
def test_a_long_in_list_is_hashed_with_listed_support(resolver: tool.Resolver) -> None:
    """Round 3: nine values bound to a text IN list, planned as a custom
    plan with index scans off. The executed plan, printed by the server
    (``debug_print_plan``), is a sequential scan whose filter is the
    scalar-array comparison; its array is a constant holding the bound
    values, so the plan is custom, and its ``hashfuncid`` is set. That
    function is the hash procedure of a hash family of the comparison's
    operator, looked up in the catalogue, and a listed support routine.
    What this does not prove: that a plan of another shape (an index scan,
    a generic plan) hashes, which it need not, or anything of a bigint or
    bytea list; their operators' hash families are support entries by the
    same lookup."""
    connection = resolver.connection
    for setting in ("enable_indexscan", "enable_indexonlyscan", "enable_bitmapscan"):
        connection.execute(f"SET LOCAL {setting} = off")
    connection.execute("SET LOCAL plan_cache_mode = force_custom_plan")
    connection.execute("SET LOCAL debug_print_plan = on")
    connection.execute("SET LOCAL client_min_messages = log")
    notices: list[str] = []
    connection.add_notice_handler(lambda d: notices.append(d.message_detail or ""))
    sql = (
        "SELECT realm_id FROM realms WHERE created_at IN ("
        + ", ".join(["%s"] * 9)
        + ")"
    )
    connection.execute(sql, [f"t{i}" for i in range(9)], prepare=True)
    plans = [
        tool.parse_node_tree(n)
        for n in notices
        if n.lstrip().startswith("{PLANNEDSTMT")
    ]
    assert len(plans) == 1
    scan = plans[0].get("planTree")
    assert scan.kind == "SEQSCAN"
    (comparison,) = scan.get("scan.plan.qual")
    assert comparison.kind == "SCALARARRAYOPEXPR"
    column, array = comparison.get("args")
    assert column.kind == "VAR" and array.kind == "CONST"
    assert array.get("consttype") == 1009 and not array.get("constisnull")
    hashfuncid = comparison.get("hashfuncid")
    assert hashfuncid
    catalogue = resolver.catalogue
    opno = comparison.get("opno")
    hash_procedures = {
        proc
        for family, method, left, right in catalogue.operator_families(opno)
        if method == "hash"
        for proc in catalogue.family_procedures(family, left, right)
    }
    assert hashfuncid in hash_procedures
    signature = catalogue.routine(hashfuncid).signature
    assert signature == "pg_catalog.hashtext(text)"
    assert signature in tool.SUPPORT_ROUTINES


def _all_nodes(value: Any) -> Iterator[tool.Node]:
    if isinstance(value, tool.Node):
        yield value
        for _, child in value.fields:
            yield from _all_nodes(child)
    elif isinstance(value, list):
        for item in value:
            yield from _all_nodes(item)


@pytest.mark.postgres
def test_both_octets_overloads_register(resolver: tool.Resolver) -> None:
    used = {f for e in DOCUMENT["statements"] for f in e["functions"]}
    assert {"cairn.octets(text)", "cairn.octets(bytea)"} <= used
    for column in ("realm_id", "body"):
        table = "realms" if column == "realm_id" else "facts"
        resolver.resolve(normalise(f"SELECT {postgres_octets(column)} FROM {table}")[0])


@pytest.mark.postgres
def test_the_upsert_records_its_update_path() -> None:
    entry = _entries(lambda e: "DO UPDATE" in "".join(e["text"]))
    upsert = [e for e in entry if "cairn.projection_embedding_cache" in e["writes"]][0]
    assert set(upsert["writes"]["cairn.projection_embedding_cache"]) == {
        "insert",
        "update",
    }
    assert set(DOCUMENT["effects"]["cairn.projection_embedding_cache"]) >= {
        "insert",
        "update",
    }


@pytest.mark.postgres
def test_the_registry_is_fresh(postgres_database: Any) -> None:
    import psycopg

    with psycopg.connect(postgres_database.conninfo().reveal()) as connection:
        document, refused = tool.build_document(
            connection, tool.registered_shapes(DOCUMENT)
        )
    assert refused == {}
    assert document == DOCUMENT


def test_every_list_entry_is_used() -> None:
    called = {f for e in DOCUMENT["statements"] for f in e["functions"]}
    support = {f for e in DOCUMENT["statements"] for f in e["support"]}
    kinds = {k for e in DOCUMENT["statements"] for k in e["node_kinds"]}
    assert called == (
        set(tool.CALLED_FUNCTIONS)
        | set(tool.APPLICATION_HELPERS)
        | {"vector:" + name for name in tool.EXTENSION_FUNCTIONS}
    )
    assert support == set(tool.SUPPORT_ROUTINES) | {
        "vector:" + name for name in tool.EXTENSION_SUPPORT
    }
    assert kinds == set(tool.CONTEXT_KINDS["statement"])
    keys = {tool.shape_key(Shape(tuple(e["text"]))) for e in DOCUMENT["statements"]}
    assert set(tool.ASSIGNMENT_EXCEPTIONS) <= keys
    assert set(tool.COLLATION_EXCEPTIONS) <= keys


_BASELINE_EXPRESSIONS = {
    "check": (
        "SELECT k.conname::text, k.conbin::text FROM pg_catalog.pg_constraint k "
        "WHERE k.contype = 'c' AND k.conrelid <> 0"
    ),
    "index": (
        "SELECT i.indexrelid::regclass::text, i.indexprs::text "
        "FROM pg_catalog.pg_index i WHERE i.indexprs IS NOT NULL"
    ),
    "predicate": (
        "SELECT i.indexrelid::regclass::text, i.indpred::text "
        "FROM pg_catalog.pg_index i WHERE i.indpred IS NOT NULL"
    ),
    "generated": (
        "SELECT d.adrelid::regclass::text, d.adbin::text FROM pg_catalog.pg_attrdef d"
    ),
    "when": (
        "SELECT t.tgname::text, t.tgqual::text FROM pg_catalog.pg_trigger t "
        "WHERE t.tgqual IS NOT NULL"
    ),
}
_SCHEMAS = (
    " AND {relation} IN (SELECT c.oid FROM pg_catalog.pg_class c "
    "WHERE c.relnamespace::regnamespace::text IN ('cairn', 'cairn_index'))"
)
_RELATION = {
    "check": "k.conrelid",
    "index": "i.indrelid",
    "predicate": "i.indrelid",
    "generated": "d.adrelid",
    "when": "t.tgrelid",
}


@pytest.mark.postgres
def test_every_expression_kind_is_used_by_the_baseline(
    resolver: tool.Resolver,
) -> None:
    """Each catalogue expression context admits exactly the kinds the
    pinned baseline's expressions of that context use, as the statement
    policy's lists are held to the statements' use."""
    walked: dict[str, int] = {}
    arrays: set[int] = set()
    for context in tool.EXPRESSION_CONTEXTS:
        query = _BASELINE_EXPRESSIONS[context]
        query += (" WHERE true" if " WHERE " not in query else "") + _SCHEMAS.format(
            relation=_RELATION[context]
        )
        rows = resolver.connection.execute(query).fetchall()
        kinds: set[str] = set()
        for _, text in rows:
            walker = tool.Walker(resolver.catalogue, tool.default_policy(), "", context)
            walker.value(tool.parse_node_tree(text))
            kinds |= walker.facts.kinds
            arrays |= walker.expression_arrays
        assert kinds == tool.CONTEXT_KINDS[context], context
        walked[context] = len(rows)
    assert walked == {
        "check": 174,
        "index": 1,
        "predicate": 0,
        "generated": 0,
        "when": 4,
    }
    # The arrays met are exactly those admitted: text[] alone.
    assert arrays == set(tool.EXPRESSION_ARRAY_TYPES) == {1009}
    assert tool.EXPRESSION_ONLY_KINDS.isdisjoint(tool.CONTEXT_KINDS["statement"])


@pytest.mark.postgres
def test_the_server_version_is_pinned(resolver: tool.Resolver) -> None:
    """The resolver's own guard, with the server's answer faked."""
    version = resolver.connection.execute("SHOW server_version_num").fetchone()[0]
    assert int(version) == tool.PINNED_SERVER_VERSION_NUM

    class Faked(_Recording):
        def execute(self, query: Any, *args: Any, **kwargs: Any) -> Any:
            if str(query) == "SHOW server_version_num":
                return type("C", (), {"fetchone": lambda _: ("170013",)})()
            return super().execute(query, *args, **kwargs)

    with pytest.raises(tool.PolicyRefusal) as refused:
        tool.Resolver(Faked(resolver.connection))
    assert (refused.value.rule, refused.value.detail) == ("server_version", "170013")


class _Recording:
    """A connection that records the text of every query run on it."""

    def __init__(self, connection: Any) -> None:
        self._connection = connection
        self.queries: list[str] = []

    def execute(self, query: Any, *args: Any, **kwargs: Any) -> Any:
        self.queries.append(str(query))
        return self._connection.execute(query, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)


def _catalogues_named(queries: list[str], relations: set[str]) -> set[str]:
    """The pg_catalog relations the queries name, found with the
    migration grammar's lexer: a word or quoted identifier that is a
    pg_catalog relation, unqualified or qualified by pg_catalog, and not
    called. A name inside a literal, such as ``'pg_catalog.pg_class'::regclass``,
    is a string token and names an OID, not a relation read."""
    from cairn.catalogue.pg_migration import split_statements

    found: set[str] = set()
    for query in queries:
        (statement,) = split_statements(query + ";")
        tokens = statement.tokens
        for index, token in enumerate(tokens):
            if token.kind not in ("word", "quoted") or token.value not in relations:
                continue
            after = tokens[index + 1] if index + 1 < len(tokens) else None
            if after is not None and after.text == "(":
                continue
            if index >= 1 and tokens[index - 1].text == ".":
                if index < 2 or tokens[index - 2].value != "pg_catalog":
                    continue
            found.add(token.value)
    return found


@pytest.mark.postgres
def test_effects_read_only_catalogues_the_digest_reads(
    resolver: tool.Resolver,
) -> None:
    """Round 1 answer 3. Every query the digest and the effects section run,
    recorded as they run, names exactly the catalogues each module lists;
    the effects' are among the digest's, but for ``pg_operator``, through
    which the effects name the function an operator in a CHECK or index
    expression calls, and ``pg_opclass``, through which they read each
    index's operator classes: the digest covers both through the
    constraint's and the index's definition text."""
    from cairn.catalogue import pg_definition

    relations = {
        name
        for (name,) in resolver.connection.execute(
            "SELECT relname::text FROM pg_catalog.pg_class "
            "WHERE relnamespace = 'pg_catalog'::regnamespace"
        ).fetchall()
    }
    digest = _Recording(resolver.connection)
    pg_definition.definition_digest(digest)  # type: ignore[arg-type]
    writes: dict[str, set[str]] = {}
    for entry in DOCUMENT["statements"]:
        for table, actions in entry["writes"].items():
            writes.setdefault(table, set()).update(actions)
    reads = {table for entry in DOCUMENT["statements"] for table in entry["reads"]}
    effects = _Recording(resolver.connection)
    assert tool.effects(effects, writes, reads) == DOCUMENT["effects"]
    assert _catalogues_named(digest.queries, relations) == set(pg_definition.CATALOGUES)
    assert _catalogues_named(effects.queries, relations) == set(tool.EFFECT_CATALOGUES)
    assert set(tool.EFFECT_CATALOGUES) - {"pg_operator", "pg_opclass"} <= set(
        pg_definition.CATALOGUES
    )


@pytest.mark.postgres
def test_no_cairn_function_runs_dynamic_sql(resolver: tool.Resolver) -> None:
    rows = resolver.connection.execute(
        "SELECT p.proname::text, p.prosrc FROM pg_catalog.pg_proc p "
        "JOIN pg_catalog.pg_language l ON l.oid = p.prolang "
        "WHERE p.pronamespace = 'cairn'::regnamespace AND l.lanname = 'plpgsql'"
    ).fetchall()
    assert rows
    for name, source in rows:
        assert not re.search(r"\bEXECUTE\b", source, re.IGNORECASE), name


@pytest.mark.postgres
def test_no_manifest_name_exists_in_pg_catalog(resolver: tool.Resolver) -> None:
    clashes = resolver.connection.execute(
        "SELECT c.relname FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_class k ON k.relname = c.relname "
        "WHERE c.relnamespace = 'cairn'::regnamespace "
        "AND k.relnamespace = 'pg_catalog'::regnamespace "
        "UNION ALL SELECT p.proname FROM pg_catalog.pg_proc p "
        "JOIN pg_catalog.pg_proc q ON q.proname = p.proname "
        "WHERE p.pronamespace = 'cairn'::regnamespace "
        "AND q.pronamespace = 'pg_catalog'::regnamespace "
        "UNION ALL SELECT t.typname FROM pg_catalog.pg_type t "
        "JOIN pg_catalog.pg_type u ON u.typname = t.typname "
        "WHERE t.typnamespace = 'cairn'::regnamespace "
        "AND u.typnamespace = 'pg_catalog'::regnamespace"
    ).fetchall()
    assert clashes == []


# --- The set operation ----------------------------------------------------------

_MEMORY = ROOT / "src" / "cairn" / "authority" / "memory.py"


def _union_entry() -> dict[str, Any]:
    (entry,) = _entries(lambda e: "SETOPERATIONSTMT" in e["node_kinds"])
    return entry


def test_the_memory_union_is_registered_at_its_site() -> None:
    """The one set operation Cairn issues (Operator, 27 November 2026) is
    registered, and its site is the call in authority/memory.py whose SQL
    holds the UNION."""
    import ast

    tree = ast.parse(_MEMORY.read_text(encoding="utf-8"))
    source = _MEMORY.read_text(encoding="utf-8")
    calls = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and node.args
        and '"UNION "' in (ast.get_source_segment(source, node.args[0]) or "")
    ]
    assert len(calls) == 1
    entry = _union_entry()
    assert entry["sites"] == [
        tool.site_at("src/cairn/authority/memory.py", tree, calls[0])
    ]
    assert entry["verb"] == "select" and entry["writes"] == {}
    assert entry["reads"] == [
        "cairn.fact_invalidations",
        "cairn.facts",
        "cairn.memory_disagreements",
    ]
    # De-duplication and the sort over the result reach text equality and
    # ordering, through their families.
    assert {
        "pg_catalog.bttextcmp(text,text)",
        "pg_catalog.hashtext(text)",
    } <= set(entry["support"])


@pytest.mark.postgres
def test_the_memory_union_resolves_and_union_all_of_its_arms_too(
    resolver: tool.Resolver,
) -> None:
    """UNION ALL of the same arms registers too: the only differences in
    the stored body are ``all`` and the absence of group clauses, so it
    reaches a subset of what UNION reaches, and nothing it holds is
    unaccounted for. Cairn issues none, so the registry holds none."""
    shape = Shape(tuple(_union_entry()["text"]))
    union = resolver.resolve(shape)
    assert union["node_kinds"] == _union_entry()["node_kinds"]
    segments = list(shape.segments)
    (index,) = [i for i, s in enumerate(segments) if ") UNION SELECT " in s]
    segments[index] = segments[index].replace(") UNION SELECT ", ") UNION ALL SELECT ")
    union_all = resolver.resolve(Shape(tuple(segments)))
    assert union_all["reads"] == union["reads"]
    assert set(union_all["support"]) <= set(union["support"])
    assert "SORTGROUPCLAUSE" in union_all["node_kinds"]  # the outer ORDER BY


@pytest.mark.postgres
def test_a_union_whose_arms_the_server_coerces_is_refused(
    resolver: tool.Resolver,
) -> None:
    """A bigint column against an integer expression. The set operation's
    column is bigint, the right arm's integer, and the stored body holds
    no coercion: the planner adds int8(integer) over the arm's output when
    it builds the plan (``generate_setop_tlist``), out of the policy's
    sight. The set-operation column rule, which requires each arm's column
    to be a bare column of exactly the result type, refuses it, and with
    it every coercion the planner could add to reconcile two arms."""
    sql = (
        "SELECT attempts FROM evidence_outbox "
        "UNION SELECT length(payload) FROM evidence_outbox"
    )
    _, tree = resolver.body(to_numbered(sql)[0])
    query = tree[0][0]
    assert query.get("setOperations").get("colTypes").values == (20,)
    arm = query.get("rtable")[1].get("subquery")
    (target,) = arm.get("targetList")
    assert target.get("expr").kind == "FUNCEXPR"
    assert target.get("expr").get("funcresulttype") == 23
    # No implicit cast (COERCE_IMPLICIT_CAST, 2) anywhere in the body.
    assert all(
        node.get("funcformat") != 2
        for node in _all_nodes(tree)
        if node.kind == "FUNCEXPR"
    )
    refusal = _refusal(resolver, sql)
    assert refusal.rule == "set_operation_column"
    assert "arm 2 column 1 is FUNCEXPR" in refusal.detail


# --- The induction and the site inventory -----------------------------------------


def _renamed(value: Any) -> Any:
    """``value`` with every target entry's output name changed: a field the
    policy ignores, so that only the length comparison can see it."""
    if isinstance(value, tool.Node):
        return tool.Node(
            value.kind,
            tuple(
                (
                    k,
                    "renamed"
                    if value.kind == "TARGETENTRY" and k == "resname"
                    else _renamed(v),
                )
                for k, v in value.fields
            ),
        )
    if isinstance(value, list):
        return [_renamed(item) for item in value]
    return value


@pytest.mark.postgres
def test_a_mixed_length_body_that_changes_is_refused(resolver: tool.Resolver) -> None:
    """A shape with several lists is resolved, and the whole policy applied,
    with each list at 1 while the others are at 2: a change confined to one
    such variant is refused."""
    entry = min(
        _entries(
            lambda e: e["verb"] == "select" and Shape(tuple(e["text"])).lists >= 2
        ),
        key=lambda e: len(e["text"]),
    )
    shape = Shape(tuple(entry["text"]))
    n = shape.lists
    variants = tool.Resolver.variants(n)
    assert len(variants) == 2 * n + 2
    for index in range(n):
        lengths = (2,) * index + (1,) + (2,) * (n - index - 1)
        assert lengths in variants

        def broken(tree: Any) -> Any:
            return [[tool.Node("NOT_A_QUERY", ())]]

        with pytest.raises(tool.PolicyRefusal) as refused:
            resolver.resolve(shape, mutate=broken, mutate_at=lengths)
        assert refused.value.rule == "one_statement", lengths


@pytest.mark.postgres
@pytest.mark.parametrize(
    "sql",
    [
        pytest.param(
            "SELECT 1; COMMIT; CREATE TABLE public.c1_leak (x integer)", id="plain"
        ),
        pytest.param(
            "SELECT 1 -- c\r; COMMIT; CREATE TABLE public.c1_leak (x integer)",
            id="cr-hidden",
        ),
    ],
)
def test_a_candidate_of_several_commands_is_refused_before_anything_is_sent(
    resolver: tool.Resolver, postgres_database: Any, sql: str
) -> None:
    import psycopg

    recorded = _Recording(resolver.connection)
    resolver.connection = recorded
    with pytest.raises(tool.PolicyRefusal) as refused:
        resolver.resolve(Shape((sql,)))
    assert refused.value.rule == "scan"
    assert recorded.queries == []
    with psycopg.connect(postgres_database.conninfo().reveal()) as other:
        assert other.execute("SELECT to_regclass('public.c1_leak')").fetchone() == (
            None,
        )


@pytest.mark.postgres
def test_the_server_refuses_two_commands_from_the_resolver(
    resolver: tool.Resolver, postgres_database: Any
) -> None:
    """Every statement holding candidate text goes through the extended
    query protocol: even past the scanner, the server refuses a second
    command, and the first never runs."""
    import psycopg

    with pytest.raises(tool.PolicyRefusal) as refused:
        resolver._attempt("SELECT 1; COMMIT; CREATE TABLE public.c1_leak (x integer)")
    assert refused.value.rule == "server"
    assert refused.value.detail.startswith("42601:")
    # The resolver's transaction is still open: COMMIT did not run.
    assert (
        resolver.connection.info.transaction_status
        == psycopg.pq.TransactionStatus.INTRANS
    )
    with psycopg.connect(postgres_database.conninfo().reveal()) as other:
        assert other.execute("SELECT to_regclass('public.c1_leak')").fetchone() == (
            None,
        )


@pytest.mark.postgres
def test_a_candidate_the_policy_refuses_is_never_planned(
    resolver: tool.Resolver,
) -> None:
    recorded = _Recording(resolver.connection)
    resolver.connection = recorded
    resolver.catalogue = tool.Catalogue(recorded)
    assert (
        _rule(resolver, "SELECT pg_catalog.set_config('c1.x', 'y', false)")
        == "function"
    )
    assert any(q.startswith("PREPARE ") for q in recorded.queries)
    assert not any(q.startswith("EXPLAIN") for q in recorded.queries)


@pytest.mark.postgres
def test_an_operator_free_read_needs_its_index_support(
    resolver: tool.Resolver,
) -> None:
    """The realms key is a B-tree text index: reading the table, with no
    operator at all, records the index class's support procedures."""
    sql = "SELECT realm_id FROM realms"
    entry = resolver.resolve(normalise(sql)[0])
    assert "pg_catalog.bttextcmp(text,text)" in entry["support"]
    support = {
        k: v
        for k, v in tool.SUPPORT_ROUTINES.items()
        if k != "pg_catalog.bttextcmp(text,text)"
    }
    with pytest.raises(tool.PolicyRefusal) as refused:
        _narrowed(resolver, support=support).resolve(normalise(sql)[0])
    assert refused.value.rule == "support_routine"
    assert "btree index of cairn.realms" in refused.value.detail


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("index", "detail"),
    [
        pytest.param("USING brin (created_at)", "is brin", id="brin"),
        pytest.param("(realm_id text_pattern_ops)", "operator class", id="opclass"),
    ],
)
def test_an_index_outside_the_baseline_kinds_is_refused(
    resolver: tool.Resolver, index: str, detail: str
) -> None:
    connection = resolver.connection
    assert {
        method
        for (method,) in connection.execute(
            "SELECT DISTINCT a.amname::text FROM pg_catalog.pg_index i "
            "JOIN pg_catalog.pg_class c ON c.oid = i.indexrelid "
            "JOIN pg_catalog.pg_am a ON a.oid = c.relam "
            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname IN ('cairn', 'cairn_index')"
        ).fetchall()
    } == {"btree", "gin"}
    tool.effects(connection, {"cairn.realms": {"insert"}})
    connection.execute(f"CREATE INDEX c1_extra ON cairn.realms {index}")
    for writes, reads in (({"cairn.realms": {"insert"}}, ()), ({}, ("cairn.realms",))):
        with pytest.raises(tool.PolicyRefusal) as refused:
            tool.effects(connection, writes, reads)
        assert refused.value.rule == "effects"
        assert detail in refused.value.detail


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("change", "detail"),
    [
        pytest.param(
            "ALTER TABLE cairn.realms ENABLE ROW LEVEL SECURITY; "
            "CREATE POLICY c1 ON cairn.realms USING "
            "(pg_catalog.set_config('c1.x', realm_id, true) IS NOT NULL)",
            "row security",
            id="row-security",
        ),
        pytest.param(
            "CREATE POLICY c1 ON cairn.realms USING "
            "(pg_catalog.set_config('c1.x', realm_id, true) IS NOT NULL)",
            "a policy",
            id="policy",
        ),
    ],
)
def test_row_security_on_a_table_only_read_is_refused(
    resolver: tool.Resolver, change: str, detail: str
) -> None:
    connection = resolver.connection
    tool.effects(connection, {}, ("cairn.realms",))
    for statement in change.split("; "):
        connection.execute(statement)
    with pytest.raises(tool.PolicyRefusal) as refused:
        tool.effects(connection, {}, ("cairn.realms",))
    assert refused.value.rule == "effects"
    assert detail in refused.value.detail


@pytest.mark.postgres
def test_generation_checks_the_tables_only_read(
    postgres_database: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import psycopg

    seen: list[set[str]] = []
    effects = tool.effects

    def recording(connection: Any, writes: Any, reads: Any = ()) -> Any:
        seen.append(set(reads))
        return effects(connection, writes, reads)

    monkeypatch.setattr(tool, "effects", recording)
    with psycopg.connect(postgres_database.conninfo().reveal()) as connection:
        tool.build_document(
            connection, {normalise("SELECT realm_id FROM realms")[0]: {"s"}}
        )
    assert seen == [{"cairn.realms"}]


@pytest.mark.postgres
def test_a_length_three_body_that_differs_is_refused_by_the_induction(
    resolver: tool.Resolver,
) -> None:
    entry = _entries(
        lambda e: e["verb"] == "select" and Shape(tuple(e["text"])).lists == 1
    )[0]
    shape = Shape(tuple(entry["text"]))
    resolver.resolve(shape, mutate=_renamed)  # every length alike: accepted
    with pytest.raises(tool.PolicyRefusal) as refused:
        resolver.resolve(shape, mutate=_renamed, mutate_at=(3,))
    assert refused.value.rule == "length_induction"


def test_every_seam_call_is_a_producer_site_or_a_forwarder() -> None:
    """Task C5 Step 1, round 1 answer 5 and addendum point 11. Every
    ``execute`` and ``executemany`` call above the seam is a producer site
    or a listed forwarder's own call, never neither; and every producer
    site is the site of a registry entry, the entry's file and line
    resolved to the innermost seam call whose lines hold it."""
    found = tool.seam_calls()
    other = [c for c in found if (c.path, c.function) in tool.NOT_SEAM_CALLS]
    assert {(c.path, c.function) for c in other} == set(tool.NOT_SEAM_CALLS)
    assert len(other) == len(tool.NOT_SEAM_CALLS) == 1
    calls = [c for c in found if c not in other]
    forwarders = [
        c for c in calls if c.forwards and (c.path, c.function) in tool.FORWARDERS
    ]
    producers = [
        c
        for c in calls
        if not c.forwards and (c.path, c.function) not in tool.FORWARDERS
    ]
    neither = [c for c in calls if c not in forwarders and c not in producers]
    assert neither == []
    assert len(forwarders) == len(tool.FORWARDERS) == 4
    assert len(producers) == PRODUCER_SITES
    starts = [(c.path, c.line) for c in calls]
    assert len(starts) == len(set(starts)), "two seam calls start on one line"
    assert len({c.site for c in calls}) == len(calls)
    registered = {site for entry in DOCUMENT["statements"] for site in entry["sites"]}
    unmapped = sorted(c.site for c in producers if c.site not in registered)
    assert unmapped == []


def _moved(source: str, line: int, inserted: str) -> str:
    """``source`` with ``inserted`` placed above ``line``, indented as it."""
    lines = source.splitlines(keepends=True)
    target = lines[line - 1]
    indent = target[: len(target) - len(target.lstrip())]
    added = "".join(
        (indent + text if text else "") + "\n" for text in inserted.split("\n")
    )
    return "".join(lines[: line - 1]) + added + "".join(lines[line - 1 :])


def _proposal_site(source: str) -> str:
    """The site of the memory_proposals insert in a copy of the module."""
    tree = ast.parse(source)
    (line,) = (
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and str(node.args[0].value).startswith("INSERT INTO memory_proposals ")
    )
    return tool.site_at("src/cairn/authority/proposals.py", tree, line)


_PROPOSALS = ROOT / "src" / "cairn" / "authority" / "proposals.py"


def test_a_site_survives_a_line_shift() -> None:
    """A blank line, and a comment, above the call move it and not its
    site, in a copy of the module."""
    source = _PROPOSALS.read_text(encoding="utf-8")
    site = _proposal_site(source)
    assert site == (
        "src/cairn/authority/proposals.py::CairnProposals._mutate.<locals>.mutation#1"
    )
    line = int(next(iter(_line_of(source))))
    assert _proposal_site(_moved(source, line, "")) == site
    assert _proposal_site(_moved(source, line, "# a comment\n")) == site
    assert _proposal_site(_moved(source, 1, '"""shifted"""\n')) == site


def test_a_site_call_added_before_another_changes_its_site() -> None:
    """By design: the ordinal counts the function's site calls, so a new
    one ahead of it renames the site, and the registry is regenerated."""
    source = _PROPOSALS.read_text(encoding="utf-8")
    site = _proposal_site(source)
    line = int(next(iter(_line_of(source))))
    changed = _proposal_site(
        _moved(source, line, 'tx.execute("SELECT 1 FROM realms", ())')
    )
    assert changed != site
    assert changed.endswith("mutation#2") and site.endswith("mutation#1")
    # One added after it, above the function's return, leaves it alone.
    (function,) = (
        node
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.FunctionDef)
        and node.name == "mutation"
        and any(
            isinstance(n, ast.Constant)
            and str(n.value).startswith("INSERT INTO memory_proposals ")
            for n in ast.walk(node)
        )
    )
    last = function.body[-1].lineno
    later = _moved(source, last, 'tx.execute("SELECT 1 FROM realms", ())')
    assert _proposal_site(later) == site


def _line_of(source: str) -> Iterator[int]:
    """The line of the memory_proposals insert's call (the ``with``-held
    ``tx.execute``), by its first line."""
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and str(node.args[0].value).startswith("INSERT INTO memory_proposals ")
        ):
            yield node.lineno


# The producer sites above the seam: execute and executemany calls whose
# SQL is their own.
PRODUCER_SITES = 162

# The family members registered by enumeration that no test issues (SQLite
# shape: producer sites). A new one is a visible change here.
# The assertion batch of ``memory._load_assertion_rows`` is not listed: recall's
# lazy writer lookup for folding (``memory._writers``) issues it on every
# backend.
ENUMERATED_NOT_ISSUED = {
    # The disagreement check with no link to omit and a resolution to omit.
    json.dumps(
        [
            "SELECT 1 FROM memory_disagreements d JOIN facts a ON a.fact_id = d.left_fact_id JOIN facts b ON b.fact_id = d.right_fact_id WHERE (d.left_fact_id = ? OR d.right_fact_id = ?) AND d.realm_id = ? AND d.scope_segments IN ",
            " AND d.classification IN ",
            " AND d.recorded_at <= ? AND a.realm_id = ? AND a.scope_segments IN ",
            " AND a.classification IN ",
            " AND a.recorded_at <= ? AND b.realm_id = ? AND b.scope_segments IN ",
            " AND b.classification IN ",
            " AND b.recorded_at <= ? AND (1 = 1 OR EXISTS (SELECT 1 FROM memory_resolutions r JOIN evidence_records e ON e.evidence_id = r.evidence_id WHERE r.disagreement_id = d.relationship_id AND r.relationship_id NOT IN ",
            " AND r.classification IN ",
            " AND r.recorded_at <= ? AND e.realm_id = ? AND e.scope_segments IN ",
            " AND e.classification IN ",
            " AND e.recorded_at <= ? LIMIT 1)) LIMIT 1",
        ]
    ): ["src/cairn/authority/memory.py::_flag_context#2"],
}

_INDEX = "src/cairn/projection/pg_index.py::PostgresIndex."
# Each vector statement at its one producer site.
_PRODUCERS = {
    "R1": "_whole#1",
    "R2": "_whole#2",
    "R3": "_whole#3",
    "R4": "_whole#4",
    **{f"W{n}": f"_replace.<locals>.work#{n}" for n in range(1, 5)},
    "W5": "_replace_questions.<locals>.work#1",
    "W6": "_replace_questions.<locals>.work#2",
    "C0": "clear.<locals>.work#1",
    "C1": "clear.<locals>.work#2",
    "C2": "clear.<locals>.work#3",
    "A1": "coverage_audit#1",
    "A2": "coverage_audit#2",
    "A3": "coverage_audit#3",
    "A4": "coverage_audit#4",
    "M1": "check_space#1",
    "M2": "check_space#2",
    "S1": "_graded#1",
    "S2": "search#1",
    "S3": "_graded#2",
}


# The declared PostgreSQL-only statements (PostgreSQL shape: declared
# sites), as ``check`` reports them. A new one is a visible change here.
POSTGRES_ONLY_DECLARED: dict[str, list[str]] = {
    json.dumps(
        [
            "INSERT INTO fact_descriptors (fact_id, descriptor, recorded_at) VALUES (?, ?, ?)"
        ]
    ): ["src/cairn/authority/mutations.py::_insert_descriptor#1"],
    json.dumps(
        [
            "SELECT d.descriptor, d.recorded_at, a.principal_id FROM fact_descriptors d JOIN facts f ON f.fact_id = d.fact_id JOIN assertions a ON a.assertion_id = f.assertion_id WHERE d.fact_id = ?"
        ]
    ): ["src/cairn/authority/memory.py::_fact_descriptors#1"],
    json.dumps(
        [
            "SELECT d.fact_id, octet_length(d.descriptor), d.recorded_at = f.recorded_at, f.assertion_id IS NOT NULL FROM fact_descriptors d JOIN facts f ON f.fact_id = d.fact_id ORDER BY d.fact_id LIMIT ?"
        ]
    ): ["src/cairn/catalogue/verification.py::_descriptor_page#1"],
    json.dumps(
        [
            "SELECT d.fact_id, octet_length(d.descriptor), d.recorded_at = f.recorded_at, f.assertion_id IS NOT NULL FROM fact_descriptors d JOIN facts f ON f.fact_id = d.fact_id WHERE d.fact_id > ? ORDER BY d.fact_id LIMIT ?"
        ]
    ): ["src/cairn/catalogue/verification.py::_descriptor_page#2"],
    json.dumps(
        [
            "SELECT fact_id, descriptor FROM fact_descriptors WHERE fact_id <= ? ORDER BY fact_id"
        ]
    ): ["src/cairn/catalogue/verification.py::_descriptor_range#1"],
    json.dumps(
        [
            "SELECT fact_id, descriptor FROM fact_descriptors WHERE fact_id > ? AND fact_id <= ? ORDER BY fact_id"
        ]
    ): ["src/cairn/catalogue/verification.py::_descriptor_range#2"],
    json.dumps(["SELECT fact_id FROM fact_derived_descriptors LIMIT ?"]): [
        "src/cairn/catalogue/verification.py::_verify_derived_descriptors#1"
    ],
    json.dumps(
        ["INSERT INTO attic_payloads (evidence_id, payload, digest) VALUES (?, ?, ?)"]
    ): ["src/cairn/evidence/pg_attic.py::PostgresAttic.store_in#2"],
    json.dumps(["SELECT payload FROM evidence_outbox WHERE evidence_id = ?"]): [
        "src/cairn/evidence/pg_attic.py::PostgresAttic.store.<locals>.work#1"
    ],
    json.dumps(["SELECT payload, digest FROM attic_payloads WHERE evidence_id = ?"]): [
        "src/cairn/evidence/pg_attic.py::PostgresAttic.fetch#1",
        "src/cairn/evidence/pg_attic.py::PostgresAttic.store_in#1",
    ],
    json.dumps(
        [
            "SELECT payload_length, payload_digest FROM evidence_records WHERE evidence_id = ?"
        ]
    ): ["src/cairn/evidence/pg_attic.py::record_digest#1"],
    json.dumps(
        [
            "DELETE FROM evidence_outbox WHERE work_id = ? AND evidence_id = ? "
            "AND attempts = ? AND EXISTS (SELECT 1 FROM attic_payloads p "
            "WHERE p.evidence_id = evidence_outbox.evidence_id "
            "AND p.payload = evidence_outbox.payload AND p.digest = ?) "
            "RETURNING work_id"
        ]
    ): ["src/cairn/evidence/delivery.py::_deliver_row.<locals>.work#5"],
    json.dumps(["SELECT count(*) FROM evidence_outbox WHERE evidence_id = ?"]): [
        "src/cairn/evidence/delivery.py::_deliver_row.<locals>.work#2"
    ],
    json.dumps(
        ["SELECT evidence_id, attempts, payload FROM evidence_outbox WHERE work_id = ?"]
    ): ["src/cairn/evidence/delivery.py::_deliver_row.<locals>.work#1"],
    json.dumps(
        [
            "SELECT work_id, evidence_id, attempts FROM evidence_outbox "
            "ORDER BY created_at ASC LIMIT ?"
        ]
    ): ["src/cairn/evidence/delivery.py::_fetch_identities#1"],
    json.dumps(
        [
            "UPDATE evidence_outbox SET attempts = attempts + 1, last_attempt_at = ?, "
            "last_failure_code = ? WHERE work_id = ? AND evidence_id = ? "
            "AND attempts = ? RETURNING work_id"
        ]
    ): [
        "src/cairn/evidence/delivery.py::_deliver_row.<locals>.work#3",
        "src/cairn/evidence/delivery.py::_record_retry.<locals>.work#1",
    ],
    # The custody verifier's paged reads and checks 3 to 5 (design note 2).
    **{
        json.dumps([text]): [f"src/cairn/catalogue/verification.py::{site}"]
        for site, text in {
            "_outbox_page#1": (
                "SELECT work_id, kind, evidence_id, mutation_id, "
                "octet_length(payload), created_at, attempts, last_attempt_at "
                "FROM evidence_outbox ORDER BY work_id LIMIT ?"
            ),
            "_outbox_page#2": (
                "SELECT work_id, kind, evidence_id, mutation_id, "
                "octet_length(payload), created_at, attempts, last_attempt_at "
                "FROM evidence_outbox WHERE work_id > ? ORDER BY work_id LIMIT ?"
            ),
            "_outbox_range#1": (
                "SELECT work_id, payload FROM evidence_outbox WHERE work_id <= ? "
                "ORDER BY work_id"
            ),
            "_outbox_range#2": (
                "SELECT work_id, payload FROM evidence_outbox "
                "WHERE work_id > ? AND work_id <= ? ORDER BY work_id"
            ),
            "_attic_page#1": (
                "SELECT id, evidence_id, octet_length(payload), "
                "octet_length(digest) FROM attic_payloads ORDER BY id LIMIT ?"
            ),
            "_attic_page#2": (
                "SELECT id, evidence_id, octet_length(payload), "
                "octet_length(digest) FROM attic_payloads WHERE id > ? "
                "ORDER BY id LIMIT ?"
            ),
            "_attic_range#1": (
                "SELECT id, payload, digest FROM attic_payloads WHERE id <= ? "
                "ORDER BY id"
            ),
            "_attic_range#2": (
                "SELECT id, payload, digest FROM attic_payloads "
                "WHERE id > ? AND id <= ? ORDER BY id"
            ),
            "_verify_outbox_unique#1": (
                "SELECT evidence_id FROM evidence_outbox GROUP BY evidence_id "
                "HAVING count(*) >= 2 LIMIT 1"
            ),
            "_verify_copies_agree#1": (
                "SELECT o.work_id FROM evidence_outbox o JOIN attic_payloads p "
                "ON p.evidence_id = o.evidence_id WHERE NOT (o.payload = p.payload) "
                "LIMIT 1"
            ),
            "_verify_custody_held#1": (
                "SELECT r.evidence_id FROM evidence_records r "
                "WHERE r.payload_length IS NOT NULL AND NOT EXISTS "
                "(SELECT 1 FROM evidence_outbox o WHERE o.evidence_id = r.evidence_id) "
                "AND NOT EXISTS "
                "(SELECT 1 FROM attic_payloads p WHERE p.evidence_id = r.evidence_id) "
                "LIMIT 1"
            ),
            # The search check, cairn verify only (PR 5.5c).
            "_search_rows#1": (
                "SELECT payload_id, vector IS NULL FROM attic_search "
                "WHERE payload_id <= ?"
            ),
            "_search_rows#2": tool.SEARCH_CANDIDATES["S"],
        }.items()
    },
    # The search repair after custody (design note 5): R1a, R1b, C, K, N, P;
    # C also judges a row with no vector for the verifier, and E compares a
    # stored vector (PR 5.5c).
    **{
        json.dumps([text]): [f"src/cairn/evidence/pg_attic.py::{site}"]
        for site, text in {
            "PostgresAttic._candidates#1": (
                "SELECT p.id, p.evidence_id, p.payload FROM attic_payloads p "
                "WHERE NOT EXISTS (SELECT 1 FROM attic_search s "
                "WHERE s.payload_id = p.id) ORDER BY p.id LIMIT ?"
            ),
            "PostgresAttic._candidates#2": (
                "SELECT p.id, p.evidence_id, p.payload FROM attic_payloads p "
                "WHERE p.id > ? AND NOT EXISTS (SELECT 1 FROM attic_search s "
                "WHERE s.payload_id = p.id) ORDER BY p.id LIMIT ?"
            ),
            "_vector_limited#1": tool.SEARCH_CANDIDATES["C"],
            "_vector_agrees#1": tool.SEARCH_CANDIDATES["E"],
            "PostgresAttic._index.<locals>.work#1": (
                "SELECT payload_id FROM attic_search WHERE payload_id = ?"
            ),
            "PostgresAttic._index.<locals>.work#2": tool.SEARCH_CANDIDATES["N"],
            "PostgresAttic._index.<locals>.work#3": tool.SEARCH_CANDIDATES["P"],
            # The Attic's search (design note 4).
            "PostgresAttic.search#1": tool.SEARCH_CANDIDATES["Q"],
            # Its pages and their bound (PR 5.4b).
            "PostgresAttic.search_after#1": tool.SEARCH_CANDIDATES["QP"],
            "PostgresAttic.search_bound#1": tool.SEARCH_CANDIDATES["QB"],
        }.items()
    },
    # The semantic index (PRs 6.3 and 7.2).
    **{
        json.dumps(list(normalise(tool.VECTOR_CANDIDATES[key])[0].segments)): [
            _INDEX + site
        ]
        for key, site in _PRODUCERS.items()
    },
    # The embedding drift check's references and record.
    **{
        json.dumps([text]): [_INDEX + site for site in sites]
        for text, sites in (
            (
                "SELECT side, canary, canary_sha256, vector FROM "
                "embedding_reference WHERE space = ?",
                ["_read_drift_store#1"],
            ),
            (
                "SELECT state, detected_at, similarity, canary FROM "
                "embedding_drift WHERE space = ?",
                ["_read_drift_rows#1", "_read_drift_store#2"],
            ),
            (
                "SELECT 1 FROM fact_state WHERE space = ? LIMIT 1",
                ["_read_drift_store#3"],
            ),
            (
                "DELETE FROM embedding_reference WHERE space = ?",
                ["_store_references.<locals>.work#1"],
            ),
            (
                "INSERT INTO embedding_reference (space, side, canary, "
                "canary_sha256, vector, taken_at) VALUES (?, ?, ?, ?, ?, ?)",
                ["_store_references.<locals>.work#2"],
            ),
            (
                "DELETE FROM embedding_drift WHERE space = ? AND state = ?",
                ["_write_drift.<locals>.work#1"],
            ),
            (
                "SELECT 1 FROM embedding_drift WHERE space = ? AND state = ?",
                ["_write_drift.<locals>.work#2"],
            ),
            (
                "INSERT INTO embedding_drift (space, state, detected_at, "
                "similarity, canary) VALUES (?, ?, ?, ?, ?)",
                ["_write_drift.<locals>.work#3"],
            ),
            ("DELETE FROM embedding_reference", ["clear.<locals>.work#4"]),
            ("DELETE FROM embedding_drift", ["clear.<locals>.work#5"]),
        )
    },
}


# --- The generator -------------------------------------------------------------


def test_every_entry_was_issued(pytestconfig: pytest.Config) -> None:
    directory = pytestconfig.getoption(tool.CHECK_OPTION)
    if directory is None:
        pytest.skip(f"the check runs with {tool.CHECK_OPTION}=DIR")
    report = tool.check_report(tool.capture_entries(Path(directory)), DOCUMENT)
    print(
        "registered by enumeration, not issued by any producer:\n"
        + json.dumps(report["by_enumeration"], indent=1),
        file=sys.stderr,
    )
    print("\n".join(report["unissued"] + report["stale"]), file=sys.stderr)
    assert report["unissued"] == []
    assert report["by_enumeration"] == ENUMERATED_NOT_ISSUED
    assert report["postgres_only"] == POSTGRES_ONLY_DECLARED
    # Every recorded line resolves to a site, and the map of shapes to
    # producer sites is the file's, both ways.
    assert report["stale"] == []


def _document(*texts: str) -> dict[str, Any]:
    return {
        "statements": [
            {"text": list(normalise(t)[0].segments), "sites": [f"s{i}"]}
            for i, t in enumerate(texts)
        ]
    }


def test_an_entry_only_a_test_issued_is_reported_by_check() -> None:
    entries = [{"method": "execute", "sql": "SELECT 1 FROM realms", "producer": None}]
    # The packaged declarations are left out: this document holds none of them.
    report = tool.check_report(
        entries, _document("SELECT 1 FROM realms"), {}, listed={}
    )
    assert report["unissued"] == ['["SELECT 1 FROM realms"]']
    assert report["stale"] == ['["SELECT 1 FROM realms"]']
    # A family member stays reported as such, and is not stale.
    members = {normalise("SELECT 1 FROM realms")[0]: {"s0"}}
    report = tool.check_report(
        entries, _document("SELECT 1 FROM realms"), members, listed={}
    )
    assert report["by_enumeration"] == {'["SELECT 1 FROM realms"]': ["s0"]}
    assert report["unissued"] == report["stale"] == []


_CROWDED = """\
def f(connection, tx):
    connection.execute("SELECT 1"); connection.execute("SELECT 2")
    tx.query("SELECT 3", tx.execute("SELECT 4"))
    connection.execute("SELECT 5")
"""


def test_two_site_calls_on_one_line_are_refused(tmp_path: Path) -> None:
    tree = ast.parse(_CROWDED)
    assert tool.same_line_site_calls("src/m.py", tree) == ["src/m.py:2", "src/m.py:3"]
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "m.py").write_text(_CROWDED, encoding="utf-8")
    with pytest.raises(tool.SiteUnresolved, match="src/m.py:2, src/m.py:3"):
        tool.Sites(tmp_path).resolve("src/m.py:4")


_CLOCKED = """\
def f(clock, reader):
    clock(); reader("SELECT 1")
    clock()
"""


def test_a_site_is_the_one_recognised_site_call_on_its_line() -> None:
    """Ordinals count every callback call, but only a recognised site call
    is a candidate: the clock's call keeps ordinal 1 and the reader's line
    resolves to ordinal 2; a line holding no recognised call is refused."""
    tree = ast.parse(_CLOCKED)
    assert tool.site_at("src/m.py", tree, 2) == "src/m.py::f#2"
    with pytest.raises(tool.SiteUnresolved, match="src/m.py:3: 0 recognised"):
        tool.site_at("src/m.py", tree, 3)
    with pytest.raises(tool.SiteUnresolved, match="src/m.py:2: 2 recognised"):
        tool.site_at("src/m.py", ast.parse(_CROWDED), 2)


_ADJOINING = """\
def f(reader, tx):
    if not reader(
        "SELECT 1",
    ) or reader(
        "SELECT 2",
    ):
        pass
    (
        tx
    ).execute("SELECT 3")
    tx.execute(
        "SELECT 4",
    )
"""

_SPREAD_RECEIVERS = """\
def f(tx):
    (
        tx
    ).execute("SELECT 1") or tx.execute("SELECT 2")
"""


class _Recorder:
    """Records the caller's line. As a reader it returns true and as a
    transaction false, so that neither ``not reader() or reader()`` nor
    ``tx.execute() or tx.execute()`` stops after its first call."""

    def __init__(self) -> None:
        self.lines: list[int] = []

    def __call__(self, _sql: str) -> bool:
        self.lines.append(sys._getframe(1).f_lineno)
        return True

    def execute(self, _sql: str) -> bool:
        self.lines.append(sys._getframe(1).f_lineno)
        return False


def _run_recorded(source: str, *arguments: Any) -> None:
    namespace: dict[str, Any] = {}
    exec(compile(source, "src/m.py", "exec"), namespace)
    namespace["f"](*arguments)


def test_a_site_is_the_call_reported_at_the_logged_line() -> None:
    """The interpreter reports a call in progress at its first line, and a
    method call at the line of the method's name, which this test observes
    for each form; ``reported_line`` agrees, and the resolver credits each
    logged line to the call reported there. The formatter's ``) or
    reader(`` leaves two calls holding one line."""
    recorder = _Recorder()
    _run_recorded(_ADJOINING, recorder, recorder)
    assert recorder.lines == [2, 4, 10, 11]
    tree = ast.parse(_ADJOINING)
    (function,) = tool.function_sites(tree)
    assert [tool.reported_line(c) for c in function.calls] == [2, 4, 10, 11]
    assert [tool.site_at("src/m.py", tree, n) for n in (2, 4, 10, 11)] == [
        "src/m.py::f#1",
        "src/m.py::f#2",
        "src/m.py::f#3",
        "src/m.py::f#4",
    ]
    assert tool.same_line_site_calls("src/m.py", tree) == []


def test_two_calls_reported_at_one_line_are_refused_however_they_start() -> None:
    """The first call starts two lines up, but both are
    reported at the last, so a logged line could not tell them apart."""
    recorder = _Recorder()
    _run_recorded(_SPREAD_RECEIVERS, recorder)
    assert recorder.lines == [4, 4]
    tree = ast.parse(_SPREAD_RECEIVERS)
    assert tool.same_line_site_calls("src/m.py", tree) == ["src/m.py:4"]
    with pytest.raises(tool.SiteUnresolved, match="src/m.py:4: 2 recognised"):
        tool.site_at("src/m.py", tree, 4)


_UNPACKED = """\
def f(tx, values):
    return (tx.execute("SELECT 1")
    ).execute("SELECT 2", *values)
"""


class _Chained:
    def __init__(self) -> None:
        self.lines: list[int] = []

    def execute(self, _sql: str, *_rest: Any) -> _Chained:
        self.lines.append(sys._getframe(1).f_lineno)
        return self


def test_a_call_that_unpacks_arguments_is_reported_at_its_first_line() -> None:
    """``CALL_FUNCTION_EX`` carries the whole call's position, so a method
    call with ``*args`` is reported where it starts, not at its method's
    name: both calls here are reported at line 2."""
    recorder = _Chained()
    namespace: dict[str, Any] = {}
    exec(compile(_UNPACKED, "src/m.py", "exec"), namespace)
    namespace["f"](recorder, ())
    assert recorder.lines == [2, 2]
    tree = ast.parse(_UNPACKED)
    (function,) = tool.function_sites(tree)
    assert [tool.reported_line(c) for c in function.calls] == [2, 2]
    assert tool.same_line_site_calls("src/m.py", tree) == ["src/m.py:2"]
    with pytest.raises(tool.SiteUnresolved, match="src/m.py:2: 2 recognised"):
        tool.site_at("src/m.py", tree, 2)


_OPAQUE = """\
def f(clock, reader, sql):
    reader(sql); reader("SELECT 1")
    clock(); reader("SELECT 2")
    reader("SELECT 3")
"""


def test_an_opaque_callback_call_beside_a_site_call_is_refused(
    tmp_path: Path,
) -> None:
    """A callback call with arguments that is not a recognised site call may
    issue SQL of its own, which the capture would credit to the site call
    on its line: the line is refused. A zero-argument call stays exempt."""
    tree = ast.parse(_OPAQUE)
    with pytest.raises(tool.SiteUnresolved, match="src/m.py:2: an opaque callback"):
        tool.site_at("src/m.py", tree, 2)
    assert tool.site_at("src/m.py", tree, 3) == "src/m.py::f#4"
    assert tool.same_line_site_calls("src/m.py", tree) == ["src/m.py:2"]
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "m.py").write_text(_OPAQUE, encoding="utf-8")
    with pytest.raises(tool.SiteUnresolved, match="one line: src/m.py:2$"):
        tool.Sites(tmp_path).resolve("src/m.py:4")


def test_no_two_site_calls_start_on_one_line() -> None:
    crowded = [
        line
        for relative, tree in tool._modules()
        for line in tool.same_line_site_calls(f"src/{relative}", tree)
    ]
    assert crowded == []


# --- The command line ------------------------------------------------------------


@pytest.mark.parametrize(
    "layout",
    ["missing", "empty", "only-test-sql"],
)
def test_a_capture_that_cannot_ground_a_run_is_refused(
    tmp_path: Path, layout: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "capture"
    if layout != "missing":
        directory.mkdir()
    if layout == "only-test-sql":
        (directory / "shapes-main-1.json").write_text(
            json.dumps([{"method": "execute", "sql": "SELECT 1", "producer": None}]),
            encoding="utf-8",
        )
    with pytest.raises(tool.CaptureError):
        tool.capture_entries(directory)

    def never(*_: Any, **__: Any) -> int:
        raise AssertionError("pytest ran")

    monkeypatch.setattr(pytest, "main", never)
    before = tool.REGISTRY_PATH.read_bytes()
    assert tool.main(["generate", str(directory)]) == 2
    assert tool.main(["check", str(directory)]) == 2
    assert tool.REGISTRY_PATH.read_bytes() == before


def _capture(tmp_path: Path) -> Path:
    directory = tmp_path / "capture"
    directory.mkdir()
    (directory / "shapes-main-1.json").write_text(
        json.dumps(
            [{"method": "execute", "sql": "SELECT 1", "producer": "src/cairn/x.py:1"}]
        ),
        encoding="utf-8",
    )
    return directory


@pytest.mark.parametrize("reported", ["skipped", "nothing"])
def test_a_generator_that_did_not_run_is_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reported: str
) -> None:
    from types import SimpleNamespace

    def skipping(arguments: list[str], plugins: list[Any]) -> int:
        if reported == "skipped":
            plugins[0].pytest_runtest_logreport(
                SimpleNamespace(
                    when="setup",
                    passed=False,
                    skipped=True,
                    nodeid=tool._GENERATOR_TEST,
                )
            )
        return 0

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(pytest, "main", skipping)
    assert tool.main(["generate", str(_capture(tmp_path))]) == 1


def test_a_generator_that_passed_is_success_and_bootstraps_without_a_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    seen: list[list[str]] = []

    def passing(arguments: list[str], plugins: list[Any]) -> int:
        seen.append(arguments)
        plugins[0].pytest_runtest_logreport(
            SimpleNamespace(when="call", passed=True, nodeid=tool._GENERATOR_TEST)
        )
        return 0

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(pytest, "main", passing)
    directory = _capture(tmp_path)
    assert tool.main(["generate", str(directory)]) == 0
    assert sql_shapes.BOOTSTRAP_OPTION not in seen[-1]
    monkeypatch.setattr(tool, "REGISTRY_PATH", tmp_path / "absent.json")
    assert tool.main(["generate", str(directory)]) == 0
    assert seen[-1][0] == sql_shapes.BOOTSTRAP_OPTION


def test_the_generator_module_reads_no_artefact_at_import() -> None:
    """Bootstrapping runs the generator before statements.json exists, so
    its module must not load it at import."""
    source = (ROOT / "tests" / "catalogue" / "test_pg_statement_generate.py").read_text(
        encoding="utf-8"
    )
    module = ast.parse(source)
    loaders = {"load_document", "packaged_registry", "registered_shapes"}
    at_import = [
        node.func.attr if isinstance(node.func, ast.Attribute) else node.func.id
        for statement in module.body
        if not isinstance(statement, ast.FunctionDef | ast.AsyncFunctionDef)
        for node in ast.walk(statement)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute | ast.Name)
        and (node.func.attr if isinstance(node.func, ast.Attribute) else node.func.id)
        in loaders
    ]
    assert at_import == []
    assert "statements.json" not in source


# --- Negative controls of the plan cross-check and the effects ----------------


@pytest.mark.postgres
def test_a_plan_relation_the_body_does_not_name_is_refused(
    resolver: tool.Resolver,
) -> None:
    """The body, through the seam, names another table of the same first
    column type; the plan still scans realms, and the cross-check refuses."""
    oids = dict(
        resolver.connection.execute(
            "SELECT c.relname::text, c.oid::bigint FROM pg_catalog.pg_class c "
            "WHERE c.relnamespace = 'cairn'::regnamespace "
            "AND c.relname IN ('realms', 'grants')"
        ).fetchall()
    )

    def moved(value: Any) -> Any:
        if isinstance(value, tool.Node):
            return tool.Node(
                value.kind,
                tuple(
                    (
                        k,
                        oids["grants"]
                        if k == "relid" and v == oids["realms"]
                        else moved(v),
                    )
                    for k, v in value.fields
                ),
            )
        if isinstance(value, list):
            return [moved(item) for item in value]
        return value

    sql = "SELECT realm_id FROM realms"
    with pytest.raises(tool.PolicyRefusal) as refused:
        resolver.resolve(normalise(sql)[0], mutate=moved)
    assert (refused.value.rule, refused.value.detail) == ("explain", "cairn.realms")


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("change", "action", "detail"),
    [
        pytest.param(
            [
                "CREATE FUNCTION cairn.c1_t() RETURNS trigger LANGUAGE plpgsql "
                "AS $$BEGIN RETURN NEW; END$$",
                "CREATE TRIGGER c1_t BEFORE INSERT ON cairn.realms "
                "FOR EACH ROW EXECUTE FUNCTION cairn.c1_t()",
            ],
            "insert",
            "trigger c1_t not in the manifest",
            id="trigger",
        ),
        pytest.param(
            [
                "ALTER TABLE cairn.realms ALTER COLUMN created_at SET DEFAULT "
                "pg_catalog.now()::text"
            ],
            "insert",
            "cairn.realms.created_at has a default",
            id="default",
        ),
        pytest.param(
            [
                'CREATE TABLE cairn.c1_child (r text COLLATE "C" CONSTRAINT c1_key '
                "REFERENCES cairn.realms (realm_id) ON DELETE CASCADE)"
            ],
            "delete",
            "c1_key acts on delete",
            id="cascade",
        ),
        pytest.param(
            [
                "CREATE DOMAIN public.c1_d AS text CHECK (VALUE <> '')",
                "ALTER TABLE cairn.realms ADD CONSTRAINT c1_check "
                "CHECK ((realm_id::public.c1_d) IS NOT NULL)",
            ],
            "insert",
            "c1_check: node_kind: COERCETODOMAIN",
            id="check-domain-cast",
        ),
        pytest.param(
            [
                "ALTER TABLE cairn.realms ADD CONSTRAINT c1_array "
                "CHECK (pg_catalog.char_length(realm_id) = ANY (ARRAY[1, 2]))"
            ],
            "insert",
            "c1_array: type: array type integer[] in check",
            id="check-integer-array",
        ),
    ],
)
def test_a_prohibited_effect_is_refused_by_its_rule(
    resolver: tool.Resolver, change: list[str], action: str, detail: str
) -> None:
    connection = resolver.connection
    tool.effects(connection, {"cairn.realms": {action}})
    for statement in change:
        connection.execute(statement)
    with pytest.raises(tool.PolicyRefusal) as refused:
        tool.effects(connection, {"cairn.realms": {action}})
    assert (refused.value.rule, refused.value.detail) == ("effects", detail)


@pytest.mark.postgres
@pytest.mark.parametrize(
    "where",
    ["EXISTS (SELECT excluded)", "EXISTS (SELECT excluded FROM realms)"],
)
def test_whole_row_excluded_outside_its_own_target_list_is_refused(
    resolver: tool.Resolver, where: str
) -> None:
    sql = (
        "INSERT INTO projection_embedding_cache (cache_key, payload, created_at) "
        "VALUES (?, ?, ?) ON CONFLICT(cache_key) DO UPDATE SET payload = ? "
        f"WHERE {where}"
    )
    with pytest.raises(tool.PolicyRefusal) as refused:
        resolver.resolve(normalise(sql)[0])
    assert (refused.value.rule, refused.value.detail) == (
        "type",
        "a whole-row reference",
    )


# --- Round 2 closures ---------------------------------------------------------


@pytest.mark.postgres
def test_the_resolver_pins_standard_conforming_strings(postgres_database: Any) -> None:
    """The scanner assumes the setting on; the resolver sets it for its
    transaction whatever the session holds, and reads it back."""
    import psycopg

    with psycopg.connect(postgres_database.conninfo().reveal()) as connection:
        connection.execute("SET standard_conforming_strings = off")
        connection.commit()
        try:
            resolver = tool.Resolver(connection)
            show = connection.execute("SHOW standard_conforming_strings").fetchone()
            assert show == ("on",)
            entry = resolver.resolve(
                normalise("SELECT realm_id FROM realms WHERE realm_id = 'x'")[0]
            )
            assert entry["reads"] == ["cairn.realms"]
        finally:
            connection.rollback()


@pytest.mark.postgres
def test_a_pinned_setting_read_back_differently_is_refused(
    resolver: tool.Resolver,
) -> None:
    class Faked(_Recording):
        def execute(self, query: Any, *args: Any, **kwargs: Any) -> Any:
            if str(query) == "SHOW standard_conforming_strings":
                return type("C", (), {"fetchone": lambda _: ("off",)})()
            return super().execute(query, *args, **kwargs)

    with pytest.raises(tool.PolicyRefusal) as refused:
        tool.Resolver(Faked(resolver.connection))
    assert (refused.value.rule, refused.value.detail) == (
        "standard_conforming_strings",
        "off",
    )


def _prepared_by_name(connection: Any) -> int:
    return int(
        connection.execute(
            "SELECT count(*) FROM pg_catalog.pg_prepared_statements WHERE from_sql"
        ).fetchone()[0]
    )


@pytest.mark.postgres
def test_a_refusal_after_prepare_leaves_no_prepared_statement(
    postgres_database: Any,
) -> None:
    """A prepared statement outlives the rollback: a refused candidate's
    must not collide with the next resolver's ``p1`` on the connection."""
    import psycopg

    with psycopg.connect(postgres_database.conninfo().reveal()) as connection:
        resolver = tool.Resolver(connection)
        assert (
            _rule(resolver, "SELECT pg_catalog.set_config('c1.x', 'y', false)")
            == "function"
        )
        assert _prepared_by_name(connection) == 0
        connection.rollback()
        document, refused = tool.build_document(
            connection, {normalise("SELECT realm_id FROM realms")[0]: {"s"}}
        )
        assert refused == {}
        assert len(document["statements"]) == 1
        assert _prepared_by_name(connection) == 0


@pytest.mark.postgres
def test_a_server_error_after_prepare_propagates_and_leaves_nothing_prepared(
    postgres_database: Any,
) -> None:
    """A catalogue lookup after PREPARE fails on the server and aborts the
    transaction: the variant's savepoint is rolled back before the
    DEALLOCATE, so that error propagates as itself, nothing stays
    prepared, and the connection builds again."""
    import psycopg

    raised: list[Exception] = []

    class Failing(_Recording):
        def execute(self, query: Any, *args: Any, **kwargs: Any) -> Any:
            text = str(query)
            if (
                not raised
                and any(q.startswith("PREPARE ") for q in self.queries)
                and "FROM pg_catalog.pg_class" in text
            ):
                self.queries.append(text)
                try:
                    return self._connection.execute("SELECT 1 / 0")
                except psycopg.Error as error:
                    raised.append(error)
                    raise
            return super().execute(query, *args, **kwargs)

    with psycopg.connect(postgres_database.conninfo().reveal()) as connection:
        resolver = tool.Resolver(Failing(connection))
        with pytest.raises(psycopg.errors.DivisionByZero) as failed:
            resolver.resolve(normalise("SELECT realm_id FROM realms")[0])
        assert raised and failed.value is raised[0]
        assert _prepared_by_name(connection) == 0
        connection.rollback()
        document, refused = tool.build_document(
            connection, {normalise("SELECT realm_id FROM realms")[0]: {"s"}}
        )
        assert refused == {}
        assert len(document["statements"]) == 1
        assert _prepared_by_name(connection) == 0


_ICU = (
    "CREATE COLLATION public.c1_ci "
    "(provider = icu, locale = 'und-u-ks-level2', deterministic = false)"
)
_UNLISTED = (
    "CREATE FUNCTION public.c1_f(text) RETURNS text LANGUAGE sql IMMUTABLE RETURN $1"
)


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("change", "detail"),
    [
        pytest.param(
            ["ALTER TABLE cairn.realms ENABLE ROW LEVEL SECURITY"],
            "row security",
            id="row-security",
        ),
        pytest.param(
            ["CREATE INDEX c1_extra ON cairn.realms USING brin (created_at)"],
            "is brin",
            id="brin",
        ),
        pytest.param(
            [
                _ICU,
                "CREATE INDEX c1_extra ON cairn.realms (realm_id COLLATE public.c1_ci)",
            ],
            "index c1_extra collation",
            id="icu-collation",
        ),
        pytest.param(
            [
                _UNLISTED,
                "CREATE INDEX c1_extra ON cairn.realms (public.c1_f(realm_id))",
            ],
            "index c1_extra: public.c1_f(text)",
            id="expression",
        ),
        pytest.param(
            [
                "CREATE FUNCTION public.c1_chk(text) RETURNS boolean "
                "LANGUAGE plpgsql IMMUTABLE AS $$BEGIN "
                "PERFORM pg_catalog.set_config('c1.d', 'ran', true); "
                "RETURN true; END$$",
                "CREATE DOMAIN public.c1_d AS text CHECK (public.c1_chk(VALUE))",
                "CREATE INDEX c1_extra ON cairn.realms ((realm_id::public.c1_d))",
            ],
            "index c1_extra: node_kind: COERCETODOMAIN",
            id="domain-cast",
        ),
        pytest.param(
            [
                'CREATE INDEX c1_extra ON cairn.realms ((realm_id::bytea::text) COLLATE "C")'
            ],
            "index c1_extra: node_kind: COERCEVIAIO",
            id="io-coercion",
        ),
    ],
)
def test_relation_and_index_guards_run_before_any_plan(
    resolver: tool.Resolver, change: list[str], detail: str
) -> None:
    for statement in change:
        resolver.connection.execute(statement)
    recorded = _Recording(resolver.connection)
    resolver.connection = recorded
    resolver.catalogue = tool.Catalogue(recorded)
    refusal = _refusal(resolver, "SELECT realm_id FROM realms")
    assert refusal.rule == "effects"
    assert detail in refusal.detail
    assert any(q.startswith("PREPARE ") for q in recorded.queries)
    assert not any(q.startswith("EXPLAIN") for q in recorded.queries)


def test_the_cli_resolves_a_relative_capture_path_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    seen: list[list[str]] = []

    def passing(arguments: list[str], plugins: list[Any]) -> int:
        seen.append(arguments)
        plugins[0].pytest_runtest_logreport(
            SimpleNamespace(when="call", passed=True, nodeid=tool._GENERATOR_TEST)
        )
        return 0

    _capture(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(pytest, "main", passing)
    assert tool.main(["generate", "capture"]) == 0
    absolute = tmp_path.resolve() / "capture"
    assert f"{tool.GENERATE_OPTION}={absolute}" in seen[0]


_SAMPLES: dict[str, object] = {"text": "x", "bytea": b"x", "bigint": 1}


def test_a_bound_carries_the_registered_rendering_not_the_callers_text() -> None:
    from cairn.catalogue.sql_scan import to_pyformat

    statement = next(s for s in REGISTRY.statements if s.shape.lists)
    lengths = (2,) * statement.shape.lists
    segments = statement.shape.segments

    def written(item: str) -> str:
        out = [segments[0]]
        for segment in segments[1:]:
            out += [item, segment]
        return "".join(out)

    tight, loose = written("(?,?)"), written("(\n ? ,  ?\t)")
    assert normalise(tight) == normalise(loose) == (statement.shape, lengths)
    values = [
        _SAMPLES[p.type]
        for p in statement.parameters
        for _ in range(2 if p.is_list else 1)
    ]
    first, second = REGISTRY.bind(tight, values), REGISTRY.bind(loose, values)
    assert first.text == second.text == to_pyformat(statement.shape.render(lengths))
    assert first.text != to_pyformat(tight)
    with pytest.raises(StatementRefused) as refused:
        REGISTRY.bind(tight + " -- c\r", values)
    assert refused.value.code == "statement_not_registered"


_LATE_CONFTEST = """\
import pytest


@pytest.hookimpl(tryfirst=True)
def pytest_sessionfinish(session):
    if not session.items:  # the xdist controller runs no test
        return
    module = session.items[0].module
    with module.STORES[0].read() as c:
        module.SWALLOW["run"](c)
"""

_LATE = (
    _ESCAPES.split("def test_control_registered")[0]
    + """
STORES = []


def test_keeps_a_store(store):
    STORES.append(store)
"""
)


@pytest.mark.parametrize("workers", [[], ["-n", "1"]], ids=["main", "xdist"])
def test_a_miss_after_the_last_teardown_fails_the_session(
    tmp_path: Path, workers: list[str]
) -> None:
    """Observation ends at the session's finish, not at the last teardown:
    a miss from a session hook that swallows its failure still fails the
    run, with no shape log."""
    import subprocess

    (tmp_path / "conftest.py").write_text(_LATE_CONFTEST, encoding="utf-8")
    probe = tmp_path / "test_late.py"
    probe.write_text(_LATE.format(registered=_READ), encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--no-cov",
            "-q",
            "-p",
            "no:cacheprovider",
            "-c",
            str(ROOT / "pyproject.toml"),
            "--rootdir",
            str(ROOT),
            *workers,
            str(probe),
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
        env=_inner_env(),
    )
    assert "1 passed" in result.stdout
    assert result.returncode != 0
    assert "statement misses after the last test" in result.stdout
    assert "escape_swallow.py:3" in result.stdout


_BOUNDARY_CONFTEST = {
    "before": """\
import pytest


@pytest.hookimpl
def pytest_sessionfinish(session):
    if not session.items:  # the xdist controller runs no test
        return
    module = session.items[0].module
    with module.STORES[0].read() as c:
        module.SWALLOW["run"](c)
""",
    "after": """\
import pytest


@pytest.hookimpl(wrapper=True)
def pytest_sessionfinish(session):
    result = yield
    if session.items:  # the xdist controller runs no test
        module = session.items[0].module
        with module.STORES[0].read() as c:
            module.CALLBACK["run"](c)  # nothing swallows a failure here
    return result
""",
}


@pytest.mark.parametrize("workers", [[], ["-n", "1"]], ids=["main", "xdist"])
@pytest.mark.parametrize("when", ["before", "after"])
def test_observation_closes_at_one_stated_point(
    tmp_path: Path, workers: list[str], when: str
) -> None:
    """The boundary control of the plugin's close: an unregistered
    src-framed statement from a session hook that runs just before the
    close fails the session; one from a hook wrapper's code after its
    ``yield``, just after the close, is not observed, as the module's
    docstring states, and leaves the exit status alone: neither recorded
    nor failed at the call, where nothing swallows the failure."""
    import subprocess

    stated = " ".join((sql_shapes.__doc__ or "").split())
    assert (
        "a statement issued after that point, by a hook wrapper's code after "
        "its ``yield``, at interpreter exit or from a finaliser, is not observed."
    ) in stated
    (tmp_path / "conftest.py").write_text(_BOUNDARY_CONFTEST[when], encoding="utf-8")
    probe = tmp_path / "test_boundary.py"
    probe.write_text(_LATE.format(registered=_READ), encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--no-cov",
            "-q",
            "-p",
            "no:cacheprovider",
            "-c",
            str(ROOT / "pyproject.toml"),
            "--rootdir",
            str(ROOT),
            *workers,
            str(probe),
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
        env=_inner_env(),
    )
    assert "1 passed" in result.stdout
    if when == "before":
        assert result.returncode == pytest.ExitCode.TESTS_FAILED
        assert "escape_swallow.py:3" in result.stdout
    else:
        assert result.returncode == pytest.ExitCode.OK, result.stdout
        assert "statement misses" not in result.stdout


def test_no_support_module_forwards_directly_and_positionally_to_a_store() -> None:
    """A forwarding proxy compiled under tests/support would make Cairn's
    SQL read as a test's own. The scan catches direct positional
    forwarding only: every function there that passes its own parameter,
    by name, as the first positional argument of an ``execute`` or
    ``executemany`` call is listed, each forwarding to a psycopg, sqlite3
    or tamper connection, never a store's. An alias of the parameter, a keyword
    argument, or forwarding through another call is outside the scan."""
    found = set()
    for path in sorted((ROOT / "tests" / "support").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for name, function in tool._functions(tree):
            parameters = tool._parameter_names(function)
            for call in tool._own_calls(function):
                target = call.func
                if (
                    isinstance(target, ast.Attribute)
                    and target.attr in tool.SEAM_METHODS
                    and call.args
                    and isinstance(call.args[0], ast.Name)
                    and call.args[0].id in parameters
                ):
                    found.add((path.relative_to(ROOT).as_posix(), name))
    assert found == {
        ("tests/support/pg_statements.py", "Catalogue._one"),
        ("tests/support/pg_statements.py", "Resolver._attempt"),
        # The tamper fixture's SQLite side, to a raw sqlite3 connection, and
        # two of its tests, to a tamper connection.
        ("tests/support/tamper.py", "_Sqlite._run"),
        ("tests/support/tamper.py", "_Sqlite._trial"),
        ("tests/support/test_tamper.py", "_count"),
        ("tests/support/test_tamper.py", "test_ordinary_has_every_control_in_force"),
        # A test's own rows (slice 4, PR C), to a tamper connection of the
        # ordinary mode or, on SQLite, a raw sqlite3 connection.
        ("tests/support/catalogue_rows.py", "_Decoding.execute"),
        ("tests/support/catalogue_rows.py", "rows"),
        # The Attic's world (slice 5), to a tamper connection of the
        # ordinary mode, moved from tests/evidence/test_pg_attic.py.
        ("tests/support/pg_custody.py", "World.rows"),
        (
            "tests/support/test_postgres_fixture.py",
            "test_each_role_is_created_once_from_a_scram_verifier"
            ".<locals>.Recording.execute",
        ),
    }


# --- PostgreSQL-only sites (design note 1b) --------------------------------------


def test_every_literal_site_call_is_registered() -> None:
    """Every site call whose SQL the classifier reads as literal, ``query``
    included, is a site of a registry entry: a statement no SQLite test
    issues is caught here, not only by the seam-call test above."""
    from support.pg_families import classified_sites

    registered = {site for entry in DOCUMENT["statements"] for site in entry["sites"]}
    literal = {site for site, kind in classified_sites().items() if kind == "literal"}
    # A classifier that found nothing would pass the assertion below.
    assert "src/cairn/authority/sessions.py::CairnSessions._write#5" in literal
    assert sorted(literal - registered) == []


def test_every_declared_postgres_only_statement_is_registered_at_its_site() -> None:
    assert tool.unregistered_listed(REGISTRY, tool.postgres_only()) == []
    assert set(POSTGRES_ONLY_DECLARED) == {
        json.dumps(list(shape.segments)) for shape in tool.postgres_only()
    }


_LISTED = """\
CONSTANT = "SELECT 1 FROM realms"


def good(tx, rows):
    tx.query(
        "SELECT realm_id FROM realms "
        "WHERE realm_id = ?",
        ("local",),
    )
    tx.executemany("INSERT INTO realms (realm_id, created_at) VALUES (?, ?)", rows)
    tx.query("SELECT cairn.octets(realm_id) FROM realms")


def refused(tx, reader, args, kwargs, make_reader):
    tx.query(CONSTANT)
    tx.query(f"SELECT 1 FROM realms")
    tx.query("SELECT 1 " + "FROM realms")
    tx.query(sql="SELECT 1 FROM realms")
    tx.query(*args)
    reader("SELECT 1 FROM realms")
    tx.fetch("SELECT 1 FROM realms")
    tx.query("SELECT CAST(realm_id AS BLOB) FROM realms")
    tx.query("SELECT 1 FROM realms", *args)
    tx.query("SELECT 1 FROM realms", **kwargs)
    make_reader()("SELECT 1 FROM realms")


def captured(tx):
    tx.query("SELECT realm_id FROM realms WHERE realm_id = ?", ("local",))


if CONSTANT:
    def twice(tx):
        tx.query("SELECT 1 FROM realms")
else:
    def twice(tx):
        tx.query("SELECT 2 FROM realms")


def twodefs(tx):
    tx.query("SELECT 1 FROM realms")
    tx.query("SELECT 2 FROM realms")


def twodefs(tx):
    tx.query("SELECT 3 FROM realms")
"""
_M = "src/cairn/m.py"
# Apart, since a shared line makes every line of its module unresolvable:
# two site calls on one line, and an opaque callback beside a site call.
_SHARED_LINES = {
    "src/cairn/n.py": """\
def a(tx):
    tx.query("SELECT 1 FROM realms")


def b(tx):
    tx.query("SELECT 1 FROM realms"); tx.query("SELECT 2 FROM realms")
""",
    "src/cairn/o.py": """\
def opaque(tx, reader):
    tx.query("SELECT 1 FROM realms", reader(1))
""",
}


@pytest.fixture
def listed_root(tmp_path: Path) -> Path:
    (tmp_path / "src" / "cairn").mkdir(parents=True)
    (tmp_path / _M).write_text(_LISTED, encoding="utf-8")
    for path, text in _SHARED_LINES.items():
        (tmp_path / path).write_text(text, encoding="utf-8")
    return tmp_path


def _line(text: str) -> int:
    (line,) = [n for n, held in enumerate(_LISTED.splitlines(), 1) if text in held]
    return line


def test_a_literal_at_a_declared_site_is_its_statement(listed_root: Path) -> None:
    found = tool.postgres_only([f"{_M}::good#1", f"{_M}::good#2"], listed_root)
    assert found == {
        normalise("SELECT realm_id FROM realms WHERE realm_id = ?")[0]: {
            f"{_M}::good#1"
        },
        normalise("INSERT INTO realms (realm_id, created_at) VALUES (?, ?)")[0]: {
            f"{_M}::good#2"
        },
    }


@pytest.mark.parametrize(
    ("site", "rule"),
    [
        ("refused#1", "not one string literal"),
        ("refused#2", "not one string literal"),
        ("refused#3", "not one string literal"),
        ("refused#4", "not one string literal"),
        ("refused#5", "arguments unpacked"),
        ("refused#6", "not an execute, executemany or query method call"),
        ("refused#7", "not an execute, executemany or query method call"),
        ("refused#8", "the dialect translation changes it"),
        ("refused#9", "arguments unpacked"),
        ("refused#10", "arguments unpacked"),
        ("refused#11", "not an execute, executemany or query method call"),
        ("refused#12", "not an execute, executemany or query method call"),
        ("refused#13", "no call has this site name"),
        ("twice#1", "2 definitions of twice"),
        ("twodefs#2", "2 definitions of twodefs"),
    ],
)
def test_a_declared_site_that_breaks_the_contract_is_refused(
    listed_root: Path, site: str, rule: str
) -> None:
    with pytest.raises(tool.ListedSiteRefused, match=re.escape(rule)):
        tool.postgres_only([f"{_M}::{site}"], listed_root)


@pytest.mark.parametrize("site", ["src/cairn/n.py::a#1", "src/cairn/o.py::opaque#1"])
def test_a_declared_site_in_a_module_with_a_shared_line_is_refused(
    listed_root: Path, site: str
) -> None:
    """As a recorded line of that module is (``Sites.resolve``): what the
    inventory cannot attribute is not declared either."""
    path = site.partition("::")[0]
    with pytest.raises(tool.SiteUnresolved) as unresolved:
        tool.Sites(listed_root).resolve(f"{path}:2")
    # The declaration's refusal names the shared line too, which is not in
    # the declared function.
    with pytest.raises(tool.ListedSiteRefused, match="two site calls share") as refused:
        tool.postgres_only([site], listed_root)
    assert str(unresolved.value) in str(refused.value)


@pytest.mark.parametrize(
    "site",
    [
        "src/cairn/./m.py::good#1",
        "src/cairn/./catalogue/sqlite_store.py::SqliteStore.describe#4",
        "src/cairn/catalogue/../catalogue/sqlite_store.py::_begin_immediate#1",
        "src/cairn/../../tests/support/store.py::f#1",
        "src/cairn//m.py::good#1",
    ],
)
def test_a_declared_path_not_spelled_canonically_is_refused(
    listed_root: Path, site: str
) -> None:
    """Refused before the file is opened, so that no alias reaches an
    excluded module, leaves the tree, or escapes the capture comparison."""
    with pytest.raises(tool.ListedSiteRefused, match="not a canonical path"):
        tool.postgres_only([site], listed_root)


def test_an_alias_beside_a_canonical_capture_is_refused(listed_root: Path) -> None:
    entries = _captured("SELECT 1 FROM realms", _line('"WHERE realm_id = ?",') - 2)
    with pytest.raises(tool.ListedSiteRefused, match="not a canonical path"):
        tool.generation_shapes(
            entries,
            {},
            tool.Sites(listed_root),
            tool.postgres_only(["src/cairn/./m.py::good#1"], listed_root),
        )


@pytest.mark.parametrize(
    ("site", "rule"),
    [
        ("src/cairn/catalogue/postgres_store.py::f#1", "not a module above the seam"),
        ("tests/support/store.py::f#1", "not a canonical path under src/cairn"),
        (
            "src/cairn/catalogue/transactions.py::_GuardedTransaction.query#1",
            "a forwarder's or a known non-seam call",
        ),
        (
            "src/cairn/client/claude_lifecycle.py::_memory#1",
            "a forwarder's or a known non-seam call",
        ),
        ("src/cairn/gone.py::f#1", "no such module"),
    ],
)
def test_a_declared_site_outside_the_producers_is_refused(site: str, rule: str) -> None:
    with pytest.raises(tool.ListedSiteRefused, match=re.escape(rule)):
        tool.postgres_only([site])


def _captured(text: str, line: int) -> list[dict[str, Any]]:
    return [{"method": "execute", "sql": text, "producer": f"{_M}:{line}"}]


def test_a_shape_captured_at_one_site_and_declared_at_another_is_one_entry(
    listed_root: Path,
) -> None:
    text = "SELECT realm_id FROM realms WHERE realm_id = ?"
    shape = normalise(text)[0]
    entries = _captured(text, _line("def captured") + 1)
    listed = tool.postgres_only([f"{_M}::good#1"], listed_root)
    sites = tool.Sites(listed_root)
    both = {f"{_M}::captured#1", f"{_M}::good#1"}
    assert tool.generation_shapes(entries, {}, sites, listed) == {shape: both}
    document = {"statements": [{"text": list(shape.segments), "sites": sorted(both)}]}
    report = tool.check_report(entries, document, {}, sites, listed)
    assert report["postgres_only"] == {json.dumps([text]): [f"{_M}::good#1"]}
    assert report["unissued"] == report["stale"] == []


def test_the_static_check_uses_the_production_lookup() -> None:
    """A pair is registered only as the PostgreSQL store would find it: its
    text looked up gives that shape, and the entry names the site."""
    text = "SELECT 1 FROM evidence_outbox WHERE evidence_id = ? LIMIT 1"
    site = "src/cairn/authority/evidence_read.py::_read_verified#1"
    shape = normalise(text)[0]
    assert tool.unregistered_listed(REGISTRY, {shape: {site}}) == []
    assert tool.unregistered_listed(REGISTRY, {shape: {f"{_M}::good#1"}}) == [
        f"{_M}::good#1: {json.dumps([text])}"
    ]
    other = normalise("SELECT 1 FROM realms WHERE realm_id = ? LIMIT 2")[0]
    assert tool.unregistered_listed(REGISTRY, {other: {site}}) == [
        f"{site}: {json.dumps(list(other.segments))}"
    ]


def test_a_declared_shape_no_producer_issues_is_not_unissued(
    listed_root: Path,
) -> None:
    text = "SELECT realm_id FROM realms WHERE realm_id = ?"
    listed = tool.postgres_only([f"{_M}::good#1"], listed_root)
    document = {"statements": [{"text": [text], "sites": [f"{_M}::good#1"]}]}
    report = tool.check_report([], document, {}, tool.Sites(listed_root), listed)
    assert report["postgres_only"] == {json.dumps([text]): [f"{_M}::good#1"]}
    assert report["unissued"] == report["stale"] == []


def test_a_declared_site_the_capture_attributes_is_refused(listed_root: Path) -> None:
    """By the site alone: the capture recorded another statement there."""
    text = "SELECT 1 FROM realms"
    entries = _captured(text, _line('"WHERE realm_id = ?",') - 2)
    listed = tool.postgres_only([f"{_M}::good#1"], listed_root)
    with pytest.raises(tool.ListedSiteRefused, match=re.escape(json.dumps([text]))):
        tool.generation_shapes(entries, {}, tool.Sites(listed_root), listed)


def test_a_declared_shape_another_input_translates_to_is_refused(
    listed_root: Path,
) -> None:
    """The loader refuses two entries with one PostgreSQL key."""
    text = "SELECT CAST(realm_id AS BLOB) FROM realms"
    entries = _captured(text, _line(text))
    listed = tool.postgres_only([f"{_M}::good#3"], listed_root)
    with pytest.raises(tool.ListedSiteRefused, match="translates to the same shape"):
        tool.generation_shapes(entries, {}, tool.Sites(listed_root), listed)


# --- Text search (slice 5, design note 3, decision 19) --------------------------
#
# The rules that will admit the repair batch's statements, proved on the
# candidates (``tool.SEARCH_CANDIDATES``) and on what each rule must refuse.
# Every refusal is pinned by rule and detail, so that each reaches its own
# guard and not an earlier one.

P, C, N, Q = (tool.SEARCH_CANDIDATES[name] for name in "PCNQ")
_VECTOR = tool.TSVECTOR_TYPE
_CONFIG = tool.REGCONFIG_TYPE
_ONLY_THE_CALL = f"column vector: only {tool.TO_TSVECTOR}"
_ONLY_VALUES = "column vector: only an INSERT's VALUES"
_OUTSIDE = (
    f"{tool.TO_TSVECTOR} outside the vector's INSERT value, length() "
    "and the verifier's comparison"
)
_LENGTH_OF_OTHER = f"{tool.VECTOR_LENGTH} of no {tool.TO_TSVECTOR}"
_NOT_C_ALONE = f"{tool.VECTOR_LENGTH} outside a table-free SELECT of it alone"
_GIN = sorted(name for name in tool.SUPPORT_ROUTINES if ".gin_" in name)


def _refused(resolver: tool.Resolver, sql: str) -> tuple[str, str]:
    refusal = _refusal(resolver, sql)
    return refusal.rule, refusal.detail


@pytest.mark.postgres
def test_the_search_candidates_resolve_as_their_admitted_shapes(
    resolver: tool.Resolver,
) -> None:
    """P and N write the search table and read none; C reads no relation at
    all, a SELECT with no FROM, and calls exactly the two functions."""
    p, c, n = (resolver.resolve(normalise(text)[0]) for text in (P, C, N))
    assert (p["verb"], p["parameters"], p["reads"], p["writes"]) == (
        "insert",
        [{"type": "bigint"}, {"type": "text"}],
        [],
        {"cairn_index.attic_search": {"insert": ["payload_id", "vector"]}},
    )
    assert (c["verb"], c["parameters"], c["reads"], c["writes"]) == (
        "select",
        [{"type": "text"}],
        [],
        {},
    )
    assert (n["parameters"], n["writes"]) == (
        [{"type": "bigint"}],
        {"cairn_index.attic_search": {"insert": ["payload_id"]}},
    )
    assert p["functions"] == [tool.TO_TSVECTOR]
    assert c["functions"] == sorted([tool.VECTOR_LENGTH, tool.TO_TSVECTOR])
    assert n["functions"] == []
    assert c["support"] == ["pg_catalog.regconfigin(cstring)"]
    # Every write reaches the GIN index's six support procedures.
    assert set(_GIN) <= set(p["support"]) and set(_GIN) <= set(n["support"])
    assert len(_GIN) == 6
    assert "FUNCEXPR" not in n["node_kinds"]
    section = tool.effects(
        resolver.connection, {"cairn_index.attic_search": {"insert"}}
    )
    assert section == {
        "cairn_index.attic_search": {
            "insert": {
                "triggers": [],
                "key_triggers": ["pg_catalog.RI_FKey_check_ins()"],
                "keys_checked": ["fk_attic_search_payload"],
                "check_functions": [],
                "index_functions": [],
                "generated_columns": {},
                "identity": [],
            }
        }
    }


_INSERT = "INSERT INTO attic_search (payload_id, vector) VALUES "
_FROM = "SELECT payload_id FROM attic_search "
_COUNT = "SELECT length(to_tsvector('simple', ?)) "
# What refuses each shape, by rule and detail, and the shapes by name.
_REFUSALS: dict[tuple[str, str], dict[str, str]] = {
    # The one-argument form, at each admitted position and bare.
    ("function", "function call: pg_catalog.to_tsvector(text)"): {
        "one-argument": "SELECT to_tsvector(?)",
    },
    ("search", _LENGTH_OF_OTHER): {
        "one-argument-in-length": "SELECT length(to_tsvector(?))",
        "length-of-a-sub-select": "SELECT length((SELECT to_tsvector('simple', ?)))",
    },
    # The column's value: the one-argument form, a bare constant, NULL, a
    # cast; and excluded's column, an UPDATE.
    ("assignment", _ONLY_THE_CALL): {
        "one-argument-assigned": _INSERT + "(?, to_tsvector(?))",
        "bare-vector-constant": _INSERT + "(?, ''::tsvector)",
        "null-vector-constant": _INSERT + "(?, NULL)",
        "text-cast-to-a-vector": _INSERT + "(?, ?::text::tsvector)",
    },
    ("assignment", _ONLY_VALUES): {
        "excluded-vector": P
        + " ON CONFLICT (payload_id) DO UPDATE SET vector = excluded.vector",
        "updated-vector": "UPDATE attic_search SET vector = "
        "to_tsvector('simple', ?) WHERE payload_id = ?",
    },
    # The configuration: NULL, outside to_tsvector. Two compared are
    # compared as OIDs, through a relabelling: oideq is refused, as any
    # unlisted operator is.
    ("search", "the configuration is not a non-NULL regconfig constant"): {
        "null-configuration": "SELECT length(to_tsvector(NULL::regconfig, ?))",
    },
    ("type", f"constant: type {_CONFIG}"): {
        "stray-configuration": _COUNT + "WHERE 'simple'::regconfig IS NOT NULL",
        "configuration-as-a-result": "SELECT 'simple'::regconfig",
    },
    ("function", "operator: pg_catalog.oideq(oid,oid)"): {
        "configuration-compared": _COUNT
        + "WHERE 'simple'::regconfig = 'simple'::regconfig",
    },
    # The text: nested, alternative, concatenated, a constant.
    **{
        ("search", f"the text is {kind}, not a text parameter"): {
            name: f"SELECT length(to_tsvector('simple', {text}))"
        }
        for name, kind, text in (
            ("nested-text", "FUNCEXPR", "lower(?)"),
            ("alternative-text", "COALESCEEXPR", "COALESCE(?, '')"),
            ("concatenated-text", "OPEXPR", "? || ?"),
            ("constant-text", "CONST", "'words'"),
        )
    },
    # A vector or a configuration as a parameter: PREPARE's types.
    ("parameter_type", str(_VECTOR)): {
        "vector-parameter": _INSERT + "(?, ?)",
        "vector-parameter-cast": "SELECT length(?::tsvector)",
        "vector-cast-parameter": _INSERT + "(?, ?::tsvector)",
    },
    ("parameter_type", str(_CONFIG)): {
        "configuration-parameter": "SELECT length(to_tsvector(?, ?))",
    },
    # The vector column read: a result, RETURNING, a sort, a group, a
    # sub-select; then compared, matched, row-compared.
    ("type", f"column: type {_VECTOR}"): {
        "vector-as-a-result": "SELECT vector FROM attic_search",
        "vector-returned": P + " RETURNING vector",
        "vector-sorted": _FROM + "ORDER BY vector",
        "vector-grouped": "SELECT count(*) FROM attic_search GROUP BY vector",
        "vector-in-a-sub-select": _FROM
        + "WHERE EXISTS (SELECT vector FROM attic_search)",
    },
    ("type", f"OPEXPR operand: type {_VECTOR}"): {
        "vector-not-equal": "SELECT vector <> to_tsvector('simple', ?) "
        "FROM attic_search",
    },
    # Equality of two vectors only as E (PR 5.5c), below.
    ("search", f"{tool.VECTOR_EQUAL} outside a SELECT of it alone"): {
        "vector-compared": _FROM + "WHERE vector = vector",
        "constructed-and-compared": _COUNT
        + "WHERE to_tsvector('simple', ?) = to_tsvector('simple', ?)",
    },
    ("type", f"ROWCOMPAREEXPR operand: type {_VECTOR}"): {
        "vector-row-compared": _FROM + "WHERE (vector, payload_id) < (vector, ?)",
    },
    # C's count anywhere but as the sole target of a table-free, one-row
    # SELECT: zero or many counts, or none, where the caller expects one.
    ("search", _NOT_C_ALONE): {
        "count-from-a-table": C + " FROM attic_search",
        "count-under-where": C + " WHERE 1 = 1",
        "count-beside-another-target": C + ", 1",
        "count-under-having": C + " HAVING false",
        "count-limited": C + " LIMIT 0",
        "count-in-a-sub-select": f"SELECT ({C})",
    },
    # A constructed vector outside the two positions.
    ("search", _OUTSIDE): {
        "constructed-as-a-result": "SELECT to_tsvector('simple', ?)",
        "constructed-and-returned": P + " RETURNING to_tsvector('simple', ?)",
        "constructed-as-a-sort-key": _FROM + "ORDER BY to_tsvector('simple', ?)",
        "constructed-in-a-sub-select": _COUNT
        + "WHERE EXISTS (SELECT to_tsvector('simple', ?))",
    },
}


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        pytest.param(sql, expected, id=name)
        for expected, cases in _REFUSALS.items()
        for name, sql in cases.items()
    ],
)
def test_text_search_is_refused_outside_its_admitted_shapes(
    resolver: tool.Resolver, sql: str, expected: tuple[str, str]
) -> None:
    assert _refused(resolver, sql) == expected


@pytest.mark.postgres
@pytest.mark.parametrize("text", [P, C, Q], ids=["P", "C", "Q"])
def test_another_configuration_is_refused(resolver: tool.Resolver, text: str) -> None:
    (english,) = resolver.connection.execute(
        "SELECT oid::bigint FROM pg_catalog.pg_ts_config "
        "WHERE cfgname = 'english' AND cfgnamespace = 'pg_catalog'::regnamespace"
    ).fetchone()
    assert _refused(resolver, text.replace("'simple'", "'english'")) == (
        "search",
        f"configuration {english}, not pg_catalog.simple",
    )
    # The same configuration however it is spelled.
    resolver.resolve(normalise(text.replace("'simple'", "'pg_catalog.simple'"))[0])


@pytest.mark.postgres
@pytest.mark.parametrize(
    "table",
    [
        "cairn.probe_search (payload_id bigint PRIMARY KEY, vector tsvector)",
        "cairn.attic_search (payload_id bigint PRIMARY KEY, vector tsvector)",
    ],
    ids=["another-table", "the-same-name-in-cairn"],
)
def test_the_vector_rule_is_the_search_tables_alone(
    resolver: tool.Resolver, table: str
) -> None:
    """By relation OID and column number: a column of the same name and
    type elsewhere takes nothing but what any column takes."""
    resolver.connection.execute(f"CREATE TABLE {table}")
    name = table.split(" ", 1)[0]
    assert _refused(resolver, P.replace("attic_search", name, 1)) == (
        "assignment",
        "column vector",
    )


def _with_collation(collation: int) -> Any:
    def change(value: Any) -> Any:
        if isinstance(value, list):
            return [change(item) for item in value]
        if not isinstance(value, tool.Node):
            return value
        fields = tuple((k, change(v)) for k, v in value.fields)
        if value.kind == "FUNCEXPR" and dict(fields).get("funcresulttype") == _VECTOR:
            fields = tuple(
                (k, collation if k == "inputcollid" else v) for k, v in fields
            )
        return tool.Node(value.kind, fields)

    return change


@pytest.mark.postgres
def test_to_tsvector_alone_takes_the_default_collation(
    resolver: tool.Resolver,
) -> None:
    """Decision 19(d): the text parameter carries the database's default
    collation, which the general input-collation rule refuses; to_tsvector
    takes exactly that one, and C or any other is refused."""
    numbered, _ = to_numbered(C)
    _, tree = resolver.body(numbered)
    resolver.deallocate()
    (call,) = [
        node
        for node in _all_nodes(tree)
        if node.kind == "FUNCEXPR" and node.get("funcresulttype") == _VECTOR
    ]
    default = resolver.catalogue.default_collation()
    assert call.get("inputcollid") == default
    walker = tool.Walker(resolver.catalogue, resolver.policy, "")
    with pytest.raises(tool.PolicyRefusal) as general:
        walker._input_collation(call)
    assert (general.value.rule, general.value.detail) == (
        "collation",
        f"FUNCEXPR: collation {default}",
    )
    for other in (resolver.catalogue.c_collation, 0):
        with pytest.raises(tool.PolicyRefusal) as refused:
            resolver.resolve(normalise(C)[0], mutate=_with_collation(other))
        assert (refused.value.rule, refused.value.detail) == (
            "collation",
            f"{tool.TO_TSVECTOR}: collation {other}",
        )


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("text", "routine", "how"),
    [
        *((N, name, "gin index of cairn_index.attic_search") for name in _GIN),
        (C, "pg_catalog.regconfigin(cstring)", "a constant's type input"),
    ],
    ids=[*(name.split(".")[1].split("(")[0] for name in _GIN), "regconfigin"],
)
def test_each_search_support_routine_is_needed(
    resolver: tool.Resolver, text: str, routine: str, how: str
) -> None:
    support = {k: v for k, v in tool.SUPPORT_ROUTINES.items() if k != routine}
    assert _refused(_narrowed(resolver, support=support), text) == (
        "support_routine",
        f"{how}: {routine}",
    )


_PROBE_CLASS = (
    "CREATE OPERATOR CLASS cairn_index.probe_tsvector_ops FOR TYPE tsvector "
    "USING gin AS OPERATOR 1 @@ (tsvector, tsquery), "
    "FUNCTION 1 gin_cmp_tslexeme(text, text), "
    "FUNCTION 2 gin_extract_tsvector(tsvector, internal, internal), "
    "FUNCTION 3 gin_extract_tsquery(tsvector, internal, int2, internal, internal, "
    "internal, internal), "
    "FUNCTION 4 gin_tsquery_consistent(internal, int2, tsvector, int4, internal, "
    "internal, internal, internal), STORAGE text"
)
_OTHER_COLUMN = "ALTER TABLE cairn_index.attic_search ADD COLUMN other tsvector"


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("changes", "relation", "detail"),
    [
        pytest.param(
            [
                "CREATE TABLE cairn.attic_search (payload_id bigint, vector tsvector)",
                "CREATE INDEX probe ON cairn.attic_search USING gin (vector)",
            ],
            "cairn.attic_search",
            "index probe is gin outside the search table",
            id="in-cairn",
        ),
        pytest.param(
            [
                _OTHER_COLUMN,
                "CREATE INDEX probe ON cairn_index.attic_search "
                "USING gin (vector, other)",
            ],
            "cairn_index.attic_search",
            "index probe: gin of 2 columns",
            id="two-keys",
        ),
        pytest.param(
            [
                _OTHER_COLUMN,
                "CREATE INDEX probe ON cairn_index.attic_search USING gin (other)",
            ],
            "cairn_index.attic_search",
            "index probe: gin of column 3, not vector",
            id="another-column",
        ),
        pytest.param(
            [
                _PROBE_CLASS,
                "CREATE INDEX probe ON cairn_index.attic_search "
                "USING gin (vector cairn_index.probe_tsvector_ops)",
            ],
            "cairn_index.attic_search",
            "index probe operator class cairn_index.probe_tsvector_ops",
            id="another-class",
        ),
        pytest.param(
            [
                "CREATE INDEX probe ON cairn_index.attic_search "
                "USING gin (to_tsvector('simple', payload_id::text))"
            ],
            "cairn_index.attic_search",
            "index probe: gin with an expression or a predicate",
            id="an-expression",
        ),
        pytest.param(
            [
                "CREATE INDEX probe ON cairn_index.attic_search "
                "USING gin (vector) WHERE payload_id > 0"
            ],
            "cairn_index.attic_search",
            "index probe: gin with an expression or a predicate",
            id="a-predicate",
        ),
    ],
)
def test_a_gin_index_is_admitted_only_as_the_search_tables(
    resolver: tool.Resolver, changes: list[str], relation: str, detail: str
) -> None:
    """Decision 19(e), read by relation_guards before anything is planned,
    for a relation read or written alike."""
    connection = resolver.connection
    tool.effects(connection, {"cairn_index.attic_search": {"insert"}})
    for change in changes:
        connection.execute(change)
    for writes, reads in (({relation: {"insert"}}, ()), ({}, (relation,))):
        with pytest.raises(tool.PolicyRefusal) as refused:
            tool.effects(connection, writes, reads)
        assert (refused.value.rule, refused.value.detail) == ("effects", detail)


# --- The Attic's search query (slice 5, design note 4, decision 4) -------------

_MATCH = f"{tool.VECTOR_MATCH} outside a top-level conjunct of WHERE"
_LEFT = f"{tool.VECTOR_MATCH}: the left operand is not vector"
_RIGHT = f"{tool.VECTOR_MATCH}: the right operand is not {tool.WEBSEARCH_TO_TSQUERY}"
_QUERY_OUTSIDE = f"{tool.WEBSEARCH_TO_TSQUERY} outside the match's right operand"
_SEARCH = "SELECT p.evidence_id FROM attic_search s, attic_payloads p "
_QUERY = "websearch_to_tsquery('simple', ?)"
_QUERY_REFUSALS: dict[tuple[str, str], dict[str, str]] = {
    ("search", _RIGHT): {
        "one-argument": _SEARCH + "WHERE s.vector @@ websearch_to_tsquery(?)",
        "to_tsquery": _SEARCH + "WHERE s.vector @@ to_tsquery('simple', ?)",
        "plainto_tsquery": _SEARCH + "WHERE s.vector @@ plainto_tsquery('simple', ?)",
        "phraseto_tsquery": _SEARCH + "WHERE s.vector @@ phraseto_tsquery('simple', ?)",
        "and-of-queries": _SEARCH + f"WHERE s.vector @@ ({_QUERY} && {_QUERY})",
        "or-of-queries": _SEARCH + f"WHERE s.vector @@ ({_QUERY} || {_QUERY})",
        "negated-query": _SEARCH + f"WHERE s.vector @@ !!{_QUERY}",
    },
    ("parameter_type", str(tool.TSQUERY_TYPE)): {
        "query-parameter": _SEARCH + "WHERE s.vector @@ ?::tsquery",
    },
    ("search", _QUERY_OUTSIDE): {
        "query-as-a-result": f"SELECT {_QUERY}",
        "query-returned": P + f" RETURNING {_QUERY}",
    },
    ("search", _LEFT): {
        "constructed-vector": _SEARCH + f"WHERE to_tsvector('simple', ?) @@ {_QUERY}",
    },
    ("type", f"OPEXPR operand: type {tool.TSQUERY_TYPE}"): {
        "reversed": _SEARCH + f"WHERE {_QUERY} @@ s.vector",
    },
    ("search", _MATCH): {
        "match-as-a-result": f"SELECT s.vector @@ {_QUERY} FROM attic_search s",
        "match-under-not": _SEARCH + f"WHERE NOT (s.vector @@ {_QUERY})",
        "match-under-or": _SEARCH + f"WHERE p.id = ? OR s.vector @@ {_QUERY}",
        "match-in-a-sub-select": "SELECT 1 FROM attic_payloads p WHERE EXISTS "
        f"(SELECT 1 FROM attic_search s WHERE s.vector @@ {_QUERY})",
    },
    # An explicit JOIN, as design note 4 wrote the statement, lists the
    # vector among the join's alias columns, which the column rule refuses
    # before the match is reached: hence the statement's comma join.
    ("type", f"column: type {_VECTOR}"): {
        "joined-search": "SELECT p.evidence_id FROM attic_search s "
        f"JOIN attic_payloads p ON p.id = s.payload_id WHERE s.vector @@ {_QUERY}",
    },
    ("search", "the text is CONST, not a text parameter"): {
        "literal-text": _SEARCH
        + "WHERE s.vector @@ websearch_to_tsquery('simple', 'a')",
    },
}


@pytest.mark.postgres
def test_the_search_query_resolves_as_its_admitted_shape(
    resolver: tool.Resolver,
) -> None:
    """Q reads the search table and the payloads, takes a text and a
    bigint, and calls the match and the query's constructor; the match
    is admitted beside another conjunct of WHERE. QP, its page (PR 5.4b),
    is the same with two more conjuncts and two bigints before the limit;
    QB, the pages' bound, reads the search table's key alone."""
    q = resolver.resolve(normalise(Q)[0])
    assert (q["verb"], q["parameters"], q["writes"]) == (
        "select",
        [{"type": "text"}, {"type": "bigint"}],
        {},
    )
    assert q["reads"] == ["cairn.attic_payloads", "cairn_index.attic_search"]
    assert set(q["functions"]) >= {tool.VECTOR_MATCH, tool.WEBSEARCH_TO_TSQUERY}
    resolver.resolve(normalise(Q.replace("WHERE ", "WHERE p.id > ? AND "))[0])
    qp = resolver.resolve(normalise(tool.SEARCH_CANDIDATES["QP"])[0])
    assert (qp["verb"], qp["parameters"], qp["writes"], qp["reads"]) == (
        "select",
        [{"type": "text"}, *[{"type": "bigint"}] * 3],
        {},
        q["reads"],
    )
    qb = resolver.resolve(normalise(tool.SEARCH_CANDIDATES["QB"])[0])
    assert (qb["verb"], qb["parameters"], qb["writes"], qb["reads"]) == (
        "select",
        [],
        {},
        ["cairn_index.attic_search"],
    )


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        pytest.param(sql, expected, id=name)
        for expected, cases in _QUERY_REFUSALS.items()
        for name, sql in cases.items()
    ],
)
def test_the_search_query_is_refused_outside_its_admitted_shape(
    resolver: tool.Resolver, sql: str, expected: tuple[str, str]
) -> None:
    assert _refused(resolver, sql) == expected


# --- The verifier's search check (slice 5, PR 5.5c) ------------------------------
#
# S reads a page's search rows with whether each holds a vector; E compares a
# stored vector with the builder's on the server. Neither returns a vector.

S, E = (tool.SEARCH_CANDIDATES[name] for name in "SE")
_E_ALONE = f"{tool.VECTOR_EQUAL} outside a SELECT of it alone"
_E_LEFT = f"{tool.VECTOR_EQUAL}: the left operand is not vector"
_E_RIGHT = f"{tool.VECTOR_EQUAL}: the right operand is not {tool.TO_TSVECTOR}"
_BUILT = "to_tsvector('simple', ?)"
_CHECK_REFUSALS: dict[tuple[str, str], dict[str, str]] = {
    ("search", _E_ALONE): {
        "equal-under-where": _FROM + f"WHERE vector = {_BUILT}",
        "equal-beside-another-target": f"SELECT payload_id, vector = {_BUILT} "
        "FROM attic_search",
        "equal-in-a-sub-select": f"SELECT (SELECT vector = {_BUILT} "
        "FROM attic_search LIMIT 1)",
    },
    ("search", _E_LEFT): {
        "equal-reversed": f"SELECT {_BUILT} = vector FROM attic_search",
    },
    ("search", _E_RIGHT): {
        "equal-to-itself": "SELECT vector = vector FROM attic_search",
    },
    ("type", f"column: type {_VECTOR}"): {
        # The outer query's column under IS NULL in a sub-select.
        "null-test-of-an-outer-vector": "SELECT s.payload_id FROM attic_search s "
        "WHERE EXISTS (SELECT 1 FROM attic_payloads p WHERE s.vector IS NULL)",
    },
    ("search", _OUTSIDE): {
        "null-test-of-a-constructed-vector": f"SELECT {_BUILT} IS NULL",
    },
    # Either rule outside the three shapes it was admitted for (security
    # review round 1): the null test under WHERE, reversed, returned, or
    # with its page's predicate dropped; E with its row's predicate dropped
    # or beside another relation.
    ("search", "vector IS NULL outside the verifier's page reads"): {
        "null-test-under-where": _FROM + "WHERE vector IS NULL AND payload_id <= ?",
        "null-test-reversed": S.replace("IS NULL", "IS NOT NULL"),
        "null-test-returned": N + " RETURNING vector IS NULL",
        "null-test-without-its-predicate": "SELECT payload_id, vector IS NULL "
        "FROM attic_search",
    },
    ("search", f"{tool.VECTOR_EQUAL} outside the verifier's comparison"): {
        "equal-without-its-predicate": f"SELECT vector = {_BUILT} FROM attic_search",
        "equal-beside-another-relation": f"SELECT vector = {_BUILT} "
        "FROM attic_search, attic_payloads WHERE payload_id = ?",
    },
}


@pytest.mark.postgres
def test_the_search_check_resolves_as_its_admitted_shapes(
    resolver: tool.Resolver,
) -> None:
    """Both forms of S the verifier sends (the first page's, one bound,
    and a later page's, two) read the search table alone, bind one bigint
    per bound, write nothing and call no comparison of vectors; E reads
    the search table alone, binds a text and a bigint, writes nothing and
    calls the comparison and the builder."""
    for text in (S, S.replace("payload_id > ? AND ", "")):
        s = resolver.resolve(normalise(text)[0])
        assert (s["verb"], s["writes"], s["reads"]) == (
            "select",
            {},
            ["cairn_index.attic_search"],
        )
        assert s["parameters"] == [{"type": "bigint"}] * text.count("?")
        assert tool.VECTOR_EQUAL not in s["functions"]
    e = resolver.resolve(normalise(E)[0])
    assert (e["verb"], e["parameters"], e["writes"], e["reads"]) == (
        "select",
        [{"type": "text"}, {"type": "bigint"}],
        {},
        ["cairn_index.attic_search"],
    )
    assert set(e["functions"]) >= {tool.VECTOR_EQUAL, tool.TO_TSVECTOR}


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        pytest.param(sql, expected, id=name)
        for expected, cases in _CHECK_REFUSALS.items()
        for name, sql in cases.items()
    ],
)
def test_the_search_check_is_refused_outside_its_admitted_shapes(
    resolver: tool.Resolver, sql: str, expected: tuple[str, str]
) -> None:
    assert _refused(resolver, sql) == expected


@pytest.mark.postgres
def test_the_null_test_admits_the_search_tables_vector_alone(
    resolver: tool.Resolver,
) -> None:
    """By relation OID and column number, as the other vector rules: a
    column of the same name and type elsewhere stays refused under IS
    NULL."""
    resolver.connection.execute(
        "CREATE TABLE cairn.probe_search (payload_id bigint PRIMARY KEY, "
        "vector tsvector)"
    )
    assert _refused(resolver, S.replace("attic_search", "probe_search")) == (
        "type",
        f"column: type {_VECTOR}",
    )


# --- Vectors (slice 6, design note 1, decisions 5 and 8 to 12) -------------------------
#
# The twelve statements of decision 10 and the pooled recall read (PR 7.2)
# are the tool's candidates, registered at their producer sites.

VECTORS = tool.VECTOR_CANDIDATES
_COSINE = "vector:" + tool.COSINE_DISTANCE
_INPUT = "vector:vector_in(cstring,oid,integer)"
_DIMENSIONS = "vector:" + tool.VECTOR_DIMS


@pytest.mark.postgres
def test_the_vector_candidates_resolve_and_are_packaged_at_their_producer_sites(
    resolver: tool.Resolver,
) -> None:
    """W3 and W4 cast one text parameter into an untyped column, the
    searches call cosine_distance, and width checks call vector_dims. Each is
    packaged as resolved here, at its one site in PostgresIndex and no
    other (decision 12)."""
    entries = {k: resolver.resolve(normalise(t)[0]) for k, t in VECTORS.items()}
    vector = {k for k, e in entries.items() for f in e["functions"] if "vector:" in f}
    assert vector == {"R1", "R2", "R4", "A1", "A2", "A4", "S1", "S2", "S3"}
    for key in ("W3", "W4", "W6"):
        assert not any("vector:" in f for f in entries[key]["functions"])
        assert _INPUT in entries[key]["support"]
        assert entries[key]["parameters"][-1] == {"type": "text"}
    for key in ("R1", "R2", "R4", "A1", "A2", "A4"):
        assert {f for f in entries[key]["functions"] if "vector:" in f} == {_DIMENSIONS}
    text, scopes = {"type": "text"}, {"list": "text"}
    # Each grade binds the identity, stored width and query vector together.
    grade = [text, {"type": "bigint"}, text]
    scope_filter = [text, scopes, text]
    for key, parameters in (
        ("S1", [*grade, *scope_filter]),
        ("S2", [*grade, *scope_filter, *grade, {"type": "double precision"}, *grade]),
        ("S3", [*grade, *scope_filter]),
    ):
        assert {f for f in entries[key]["functions"] if "vector:" in f} == {
            _COSINE,
            _DIMENSIONS,
        }
        assert entries[key]["parameters"] == parameters
    packaged = {json.dumps(e["text"]): e for e in DOCUMENT["statements"]}
    for key, entry in entries.items():
        found = packaged[json.dumps(entry["text"])]
        assert found == {**entry, "sites": [_INDEX + _PRODUCERS[key]]}, key


@pytest.mark.postgres
def test_the_score_bound_needs_float8le_alone(resolver: tool.Resolver) -> None:
    """Decision 10's ``<= 1`` adds one called built-in and no support of
    its own: without it the bound is refused, by name."""
    le = "pg_catalog.float8le(double precision,double precision)"
    narrowed = dataclasses.replace(
        resolver.policy,
        called={k: v for k, v in resolver.policy.called.items() if k != le},
    )
    resolver.policy = narrowed
    assert _refused(resolver, VECTORS["S2"]) == ("function", f"operator: {le}")


_FROM_CHUNK = " FROM fact_chunk c"
_CAST = "?::text::vector"
_OUTSIDE_COSINE = ("type", "a vector column outside cosine_distance")
_NOT_A_CAST = ("function", f"{tool.COSINE_DISTANCE}: a vector column, then a cast")
_NOT_A_PARAMETER = ("type", "a cast to vector of anything but a text parameter")
_VECTOR_VALUES_ONLY = ("assignment", "column embedding: only an INSERT's VALUES")
_READS_ENTRY = ("assignment", "INSERT reads a range-table entry")
_INSERT_CHUNK = "INSERT INTO fact_chunk (fact_id, ordinal, embedding) "
# Decision 9: each near miss and the rule, with its detail, that refuses
# it. ``{vector}`` is the type's OID, which differs between databases.
VECTOR_REFUSALS: dict[str, tuple[str, str, str]] = {
    "untyped-parameter": (
        "SELECT c.fact_id"
        + _FROM_CHUNK
        + " WHERE cosine_distance(c.embedding, ?::vector) < 1",
        "parameter_type",
        "{vector}",
    ),
    "array-parameter": (
        "SELECT c.fact_id" + _FROM_CHUNK + " WHERE c.fact_id = ANY(?::text[])",
        "parameter_type",
        "1009",
    ),
    "bare-vector-parameter": (
        _INSERT_CHUNK + "VALUES (?, ?, ?)",
        "parameter_type",
        "{vector}",
    ),
    "planted": (
        f"SELECT planted.cosine_distance(c.embedding, {_CAST})" + _FROM_CHUNK,
        "function",
        "function call: planted.cosine_distance(vector,vector)",
    ),
    **{
        name: (
            f"SELECT {name}(c.embedding{arguments})" + _FROM_CHUNK,
            "function",
            f"function call: extension {name}({signature})",
        )
        for name, arguments, signature in (
            ("l2_distance", f", {_CAST}", "vector,vector"),
            ("inner_product", f", {_CAST}", "vector,vector"),
        )
    },
    "vector-dims-outside-coverage": (
        "SELECT vector_dims(c.embedding)" + _FROM_CHUNK,
        "vector",
        f"{tool.VECTOR_DIMS} outside coverage and reuse",
    ),
    "vector-dims-in-search": (
        "SELECT vector_dims(c.embedding), cosine_distance(c.embedding, ?::text::vector)"
        + _FROM_CHUNK,
        "vector",
        f"{tool.VECTOR_DIMS} outside coverage and reuse",
    ),
    "halfvec": (
        "SELECT cosine_distance(c.embedding::halfvec, ?::text::halfvec)" + _FROM_CHUNK,
        "function",
        "function call: extension cosine_distance(halfvec,halfvec)",
    ),
    "constant": (
        "SELECT cosine_distance(c.embedding, '[1,0]'::vector)" + _FROM_CHUNK,
        *_NOT_A_CAST,
    ),
    "typmod-in-select": (
        "SELECT cosine_distance(c.embedding, ?::text::vector(1024))" + _FROM_CHUNK,
        *_NOT_A_CAST,
    ),
    "cast-first": (
        f"SELECT cosine_distance({_CAST}, c.embedding)" + _FROM_CHUNK,
        *_NOT_A_CAST,
    ),
    "two-columns": (
        "SELECT cosine_distance(c.embedding, c.embedding)" + _FROM_CHUNK,
        *_NOT_A_CAST,
    ),
    "count-of-a-vector": (
        "SELECT count(c.embedding)" + _FROM_CHUNK,
        "function",
        'aggregate: pg_catalog.count("any")',
    ),
    "operator": (
        f"SELECT c.fact_id, (2 - (c.embedding <=> {_CAST})) / 2" + _FROM_CHUNK,
        "operator",
        "operator: an operator of extension vector",
    ),
    "equality": (
        f"SELECT c.fact_id{_FROM_CHUNK} WHERE c.embedding = {_CAST}",
        "operator",
        "operator: an operator of extension vector",
    ),
    "result": (
        "SELECT c.embedding" + _FROM_CHUNK + " WHERE c.fact_id = ?",
        *_OUTSIDE_COSINE,
    ),
    "returning": (
        "DELETE FROM fact_chunk WHERE fact_id = ? RETURNING embedding",
        *_OUTSIDE_COSINE,
    ),
    "sort-key": (
        "SELECT c.fact_id" + _FROM_CHUNK + " ORDER BY c.embedding",
        *_OUTSIDE_COSINE,
    ),
    "group-key": (
        "SELECT count(*)" + _FROM_CHUNK + " GROUP BY c.embedding",
        *_OUTSIDE_COSINE,
    ),
    # A read through a named join: the join's alias is refused before its
    # column is reached (the note expected ``type``; an unnamed join's
    # column resolves to its table, ``result`` above).
    "join-alias": (
        "SELECT j.embedding FROM (fact_chunk c JOIN fact_state s USING (fact_id)) j",
        "field_value",
        "JOINEXPR.alias = Node(kind='ALIAS', fields=(('aliasname', 'j'), "
        "('colnames', None)))",
    ),
    "concatenation": (
        "SELECT cosine_distance(c.embedding, (? || '')::vector)" + _FROM_CHUNK,
        *_NOT_A_PARAMETER,
    ),
    "column-cast": (
        "SELECT cosine_distance(c.embedding, c.fact_id::text::vector)" + _FROM_CHUNK,
        *_NOT_A_PARAMETER,
    ),
    "float8-parameter": (
        "SELECT c.fact_id" + _FROM_CHUNK + " WHERE ?::text::double precision > 0",
        "type",
        "cast result 701",
    ),
    "to-text": (
        "SELECT c.embedding::text" + _FROM_CHUNK,
        "field_value",
        "COERCEVIAIO.resultcollid = 100",
    ),
    "window": (
        "SELECT c.fact_id, row_number() OVER (ORDER BY c.fact_id)" + _FROM_CHUNK,
        "field_value",
        "QUERY.hasWindowFuncs = True",
    ),
    "update": (
        f"UPDATE fact_chunk SET embedding = {_CAST} WHERE fact_id = ?",
        *_VECTOR_VALUES_ONLY,
    ),
    "multi-row-values": (
        _INSERT_CHUNK + f"VALUES (?, ?, {_CAST}), (?, ?, {_CAST})",
        *_READS_ENTRY,
    ),
    "insert-select": (
        _INSERT_CHUNK + "SELECT fact_id, ordinal, embedding FROM fact_chunk",
        *_READS_ENTRY,
    ),
    "bare-text": (
        _INSERT_CHUNK + "VALUES (?, ?, ?::text)",
        "server",
        '42804: column "embedding" is of type vector but expression is of type text',
    ),
    "cte": (
        f"WITH q AS (SELECT c.fact_id, cosine_distance(c.embedding, {_CAST}) AS d"
        + _FROM_CHUNK
        + ") SELECT fact_id FROM q",
        "cte",
        "",
    ),
}


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("sql", "rule", "detail"), VECTOR_REFUSALS.values(), ids=VECTOR_REFUSALS.keys()
)
def test_each_vector_near_miss_is_refused_by_its_rule(
    resolver: tool.Resolver, sql: str, rule: str, detail: str
) -> None:
    connection = resolver.connection
    connection.execute("CREATE SCHEMA planted")
    connection.execute(
        "CREATE FUNCTION planted.cosine_distance(vector, vector) "
        "RETURNS double precision LANGUAGE sql IMMUTABLE RETURN 0"
    )
    (vector,) = connection.execute("SELECT 'vector'::regtype::oid::bigint").fetchone()
    assert _refused(resolver, sql) == (rule, detail.format(vector=vector))


def _variant(key: str, old: str, new: str) -> str:
    text = VECTORS[key]
    assert text.count(old) == 1, (key, old)
    return text.replace(old, new)


# S1 as revision 1 wrote it, grouping chunk rows (PR 6.2b): no longer a
# shape of the class since the rig run, so refused like any other.
_S1_REVISION_1 = (
    "SELECT c.fact_id, min(md5(f.scope_segments)), min(s.fingerprint), "
    "max((2 - cosine_distance(c.embedding, ?::text::vector)) / 2) "
    "FROM fact_chunk c JOIN fact_state s ON s.fact_id = c.fact_id "
    "JOIN facts f ON f.fact_id = c.fact_id "
    "WHERE f.realm_id = ? AND f.scope_segments IN (?) AND s.identity = ? "
    "AND (2 - cosine_distance(c.embedding, ?::text::vector)) / 2 "
    "> '0.6'::double precision "
    "AND (2 - cosine_distance(c.embedding, ?::text::vector)) / 2 "
    "<= '1'::double precision GROUP BY c.fact_id"
)
_SEARCHED = ("vector", f"{tool.COSINE_DISTANCE} outside the two searches")
# Variants whose operands the vector class admits, each another shape than
# the four it is gated on (decision 10's texts), refused as such.
VECTOR_SHAPE_REFUSALS: dict[str, tuple[str, tuple[str, str]]] = {
    "s1-identity-guard-dropped": (
        _variant("S1", "CASE WHEN s.identity = ? THEN ", "").replace(
            "/ 2 END ", "/ 2 "
        ),
        ("node_kind", "NULLIFEXPR"),
    ),
    "s1-width-guard-dropped": (
        _variant(
            "S1", tool._CHUNK_DISTANCE, "cosine_distance(c.embedding, ?::text::vector)"
        ),
        ("node_kind", "CASEEXPR"),
    ),
    "s1-revision-1": (
        _S1_REVISION_1,
        ("function", "aggregate: pg_catalog.max(double precision)"),
    ),
    "s2-floor-hard-coded": (_variant("S2", "> ?::", "> '0.6'::"), _SEARCHED),
    "s2-limited": (VECTORS["S2"] + " LIMIT ?", _SEARCHED),
    "s2-width-guard-dropped": (
        VECTORS["S2"].replace(" AND vector_dims(s.pooled)::bigint = ?", "", 1),
        _SEARCHED,
    ),
    "s2-identity-guard-dropped": (
        VECTORS["S2"].replace(
            "s.identity = ? AND vector_dims(s.pooled)", "vector_dims(s.pooled)", 1
        ),
        _SEARCHED,
    ),
    "s1-max-for-min": (
        _variant("S1", "NULLIF(min(", "NULLIF(max("),
        ("node_kind", "CASEEXPR"),
    ),
    "s2-at-least": (
        _variant("S2", "> ?::", ">= ?::"),
        (
            "function",
            "operator: pg_catalog.float8ge(double precision,double precision)",
        ),
    ),
    "s2-ordered": (
        VECTORS["S2"] + " ORDER BY 4 DESC LIMIT ?",
        (
            "support_routine",
            "sort or group key: pg_catalog.float8eq(double precision,double precision)",
        ),
    ),
    "bare-score": (
        f"SELECT cosine_distance(c.embedding, {_CAST})" + _FROM_CHUNK,
        _SEARCHED,
    ),
    "w3-on-conflict": (
        VECTORS["W3"] + " ON CONFLICT DO NOTHING",
        ("vector", "column pooled: outside the vector inserts"),
    ),
    **{
        f"w4-{name}": (
            VECTORS["W4"] + suffix,
            ("vector", "column embedding: outside the vector inserts"),
        )
        for name, suffix in (
            ("on-conflict", " ON CONFLICT DO NOTHING"),
            ("returning-the-vector", " RETURNING embedding"),
            ("returning", " RETURNING ordinal"),
        )
    },
}


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("sql", "expected"),
    VECTOR_SHAPE_REFUSALS.values(),
    ids=VECTOR_SHAPE_REFUSALS.keys(),
)
def test_the_vector_class_is_the_five_shapes_alone(
    resolver: tool.Resolver, sql: str, expected: tuple[str, str]
) -> None:
    """Design note 1, decisions 8 and 10, as the Attic verifier's shapes
    (PR 5.5c): cosine_distance in S1 to S3 alone, a vector
    column's value in W3's and W4's alone, each checked after its operands.
    A changed score predicate, ON CONFLICT DO NOTHING (which could skip a
    chunk unseen) or a RETURNING is refused by rule and detail."""
    assert _refused(resolver, sql) == expected


def _vector_typmod(tree: Any, scored: bool = False) -> Any:
    """``tree`` with the scored column alone, cosine_distance's first
    argument, read at typmod 3: a join's alias list, which a refusal would
    otherwise reach first, keeps typmod -1."""
    if isinstance(tree, tool.Node):
        if scored and tree.kind == "VAR":
            return tool.Node(
                "VAR",
                tuple((k, 3 if k == "vartypmod" else v) for k, v in tree.fields),
            )
        cosine = tree.kind == "FUNCEXPR" and any(
            isinstance(arg, tool.Node) and arg.kind == "COERCEVIAIO"
            for arg in tree.get("args") or []
        )
        fields = []
        for name, value in tree.fields:
            if cosine and name == "args":
                value = [_vector_typmod(value[0], True), *value[1:]]
            else:
                value = _vector_typmod(value)
            fields.append((name, value))
        return tool.Node(tree.kind, tuple(fields))
    if isinstance(tree, list):
        return [_vector_typmod(item) for item in tree]
    return tree


@pytest.mark.postgres
def test_the_seams_refuse_a_typmod_a_dependency_and_another_version(
    resolver: tool.Resolver, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Decision 9's three that need a seam: S2's scored column at typmod 3,
    through the resolver's mutation seam (a single-table cosine query is
    another shape, refused as such); a column admitted by the key's
    functional dependency (constraintDeps); and pgvector at another
    version, on a fresh catalogue, whose members are then not the vector
    class's."""
    shape = normalise(VECTORS["S2"])[0]
    with pytest.raises(tool.PolicyRefusal) as refused:
        resolver.resolve(shape, mutate=_vector_typmod)
    assert (refused.value.rule, refused.value.detail) == (
        "field_value",
        "VAR.vartypmod = 3",
    )
    rule, detail = _refused(
        resolver,
        "SELECT f.fact_id, f.scope_segments, count(*) FROM fact_chunk c "
        "JOIN facts f ON f.fact_id = c.fact_id GROUP BY f.fact_id",
    )
    assert (rule, detail.startswith("QUERY.constraintDeps = ")) == ("field_value", True)
    monkeypatch.setattr(tool, "VECTOR_EXTENSION", ("vector", "0.8.6"))
    resolver.catalogue = tool.Catalogue(resolver.connection)
    assert _refused(
        resolver, f"SELECT cosine_distance(c.embedding, {_CAST})" + _FROM_CHUNK
    ) == (
        "function",
        "function call: public.cosine_distance(vector,vector)",
    )


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("change", "check", "detail"),
    [
        (
            "ALTER TABLE cairn_index.fact_chunk DROP CONSTRAINT fk_fact_chunk_state, "
            "ADD CONSTRAINT fk_fact_chunk_state FOREIGN KEY (fact_id) "
            "REFERENCES cairn_index.fact_state (fact_id) ON DELETE CASCADE",
            "effects",
            "fk_fact_chunk_state acts on delete",
        ),
        (
            "CREATE INDEX probe_ann ON cairn_index.fact_chunk "
            "USING hnsw ((embedding::vector(1024)) vector_cosine_ops)",
            "guards",
            "index probe_ann is hnsw",
        ),
        (
            "CREATE INDEX probe_ann ON cairn_index.fact_chunk "
            "USING ivfflat ((embedding::vector(1024)) vector_cosine_ops) WITH (lists = 1)",
            "guards",
            "index probe_ann is ivfflat",
        ),
    ],
    ids=["cascade", "hnsw", "ivfflat"],
)
def test_a_cascade_or_an_approximate_index_is_refused_by_effects(
    resolver: tool.Resolver, change: str, check: str, detail: str
) -> None:
    """Decision 2, by direct calls on a clone holding them.

    The index expressions fix the width for pgvector while the table's
    embedding column keeps its unconstrained type.
    """
    connection = resolver.connection
    tool.effects(connection, {"cairn_index.fact_state": {"delete"}})
    connection.execute(change)
    with pytest.raises(tool.PolicyRefusal) as refused:
        if check == "effects":
            tool.effects(connection, {"cairn_index.fact_state": {"delete"}})
        else:
            tool.relation_guards(connection, {"cairn_index.fact_chunk"})
    assert (refused.value.rule, refused.value.detail) == ("effects", detail)


def _vector(values: list[float]) -> str:
    """A vector as one text parameter, each component ``repr(float(x))``
    of its float32 value (design note 1, decision 11)."""
    return "[" + ",".join(repr(float(x)) for x in values) + "]"


def _float32(x: float) -> float:
    return float(struct.unpack("<f", struct.pack("<f", x))[0])


_DIM = 1024
_REALM = "probe-realm"
_SCOPE = '[{"id":"s00","kind":"probe"}]'
_A, _B = "a" * 64, "b" * 64
_E0 = [1.0] + [0.0] * (_DIM - 1)
_ZERO = [0.0] * _DIM
# cos 0.6 against e0, score 0.8; cos 0.2, score exactly 0.6, which the
# strict cut excludes (the constructed case of decision 10).
_NEAR = [3.0, 4.0] + [0.0] * (_DIM - 2)
# Orthogonal to e0, score 0.5; and cos 0.19 against e0, score 0.595: both
# below the cut.
_E1 = [0.0, 1.0] + [0.0] * (_DIM - 2)
_BELOW = [0.19, (1 - 0.19**2) ** 0.5] + [0.0] * (_DIM - 2)
_EXACT = [1.0, 2.0, 2.0, 4.0] + [0.0] * (_DIM - 4)
# Decision 11's edge values, then float32s spread over the range.
_EDGE = [
    _float32(x)
    for x in [0.0, -0.0, 1e-45, -1e-45, 3.4028234663852886e38, -3.4028234663852886e38]
    + [1.1754943508222875e-38, -1.1754943508222875e-38]
    + [(-1) ** k * 1.0001 ** (k * 7) * 10.0 ** ((k % 70) - 35) for k in range(_DIM - 8)]
]


_OTHER_REALM = "probe-other"
_OTHER_SCOPE = '[{"id":"s01","kind":"probe"}]'
# A scope the server log and the exceptions must not show (decision 11).
_MARKED_SCOPE = '[{"id":"marked-7f3e9c2a","kind":"probe"}]'
# Each fact's realm and scope: every one in _REALM and _SCOPE but the
# controls that differ in exactly that.
_FACTS = {
    "GOOD": (_REALM, _SCOPE),
    "MIXED": (_REALM, _SCOPE),
    "ZERO": (_REALM, _SCOPE),
    "EXACT": (_REALM, _SCOPE),
    "EDGE": (_REALM, _SCOPE),
    "OTHER_ID": (_REALM, _SCOPE),
    "OTHER_SCOPE": (_REALM, _OTHER_SCOPE),
    "OTHER_REALM": (_OTHER_REALM, _SCOPE),
    "SCOPE": (_REALM, _MARKED_SCOPE),
    # State of identity A in the scope, and no chunk above the cut.
    "NO_CHUNK": (_REALM, _SCOPE),
    "BELOW": (_REALM, _SCOPE),
}


def _facts(database: Any) -> dict[str, str]:
    """The facts of ``_FACTS``, written by the superuser past every
    trigger: GOOD (two qualifying chunks), MIXED (a zero chunk beside a
    good one), ZERO (a zero pooled vector), EXACT (scores exactly 0.6),
    EDGE (identity B, the edge vector), the three score-1 controls that
    differ from GOOD in identity, scope or realm alone, and SCOPE (the
    marked scope)."""
    import psycopg

    facts = {
        name: str(UUID(int=0x60000 + n, version=4)) for n, name in enumerate(_FACTS)
    }
    with psycopg.connect(database.conninfo().reveal()) as admin:
        admin.execute("SET session_replication_role = replica")
        for name, fact in facts.items():
            admin.execute(
                "INSERT INTO cairn.facts (fact_id, realm_id, scope_segments, body, "
                "trust, classification, assertion_id, recorded_at) VALUES "
                "(%s, %s, %s, 'x', 'validated', 'internal', %s, "
                "'2026-11-30T00:00:00.000000Z')",
                (fact, *_FACTS[name], fact),
            )
    return facts


def _fingerprint(fact: str) -> str:
    return fact.replace("-", "") * 2


def _tag(scope: str) -> str:
    return hashlib.md5(scope.encode()).hexdigest()


def _move_pgvector(database: Any, schema: str) -> None:
    import psycopg
    from psycopg import sql

    with psycopg.connect(database.conninfo().reveal(), autocommit=True) as admin:
        place = sql.Identifier(schema)
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(place))
        admin.execute(sql.SQL("ALTER EXTENSION vector SET SCHEMA {}").format(place))
        admin.execute(
            sql.SQL(
                "GRANT USAGE ON SCHEMA {} TO cairn_owner, cairn_app, cairn_backup"
            ).format(place)
        )


def _write(
    store: Any, fact: str, identity: str, pooled: list[float], *chunks: list[float]
) -> None:
    """W1 to W4 in one write, the chunks row by row."""
    with store.write() as w:
        w.execute(VECTORS["W1"], (fact,))
        w.execute(VECTORS["W2"], (fact,))
        w.execute(
            VECTORS["W3"],
            (
                fact,
                identity,
                identity,
                fact.replace("-", "") * 2,
                len(chunks),
                _vector(pooled),
            ),
        )
        for ordinal, chunk in enumerate(chunks):
            w.execute(VECTORS["W4"], (fact, ordinal, _vector(chunk)))
        w.commit()


@pytest.mark.postgres
def test_the_vector_statements_run_through_the_store_wherever_pgvector_is(
    postgres_database: Any, postgres_leases: Any
) -> None:
    """Decisions 5, 10 and 12: with pgvector in public, in probe_ext and in
    ``"user"``, the registry entries are the same, and each runs through
    PostgresStore as cairn_app. Each search returns exactly its rows, whole:
    S1 one row per fact of the identity in the scope: its best chunk (least
    distance of two qualifying), a good chunk's score beside a zero chunk's
    NaN, and NULL for a fact with no usable chunk. S2 drops a zero pooled
    vector. S3 returns its NaN and the catalogue body for Python to filter.
    Only S2 excludes scores
    at or below 0.6. All three exclude score-1 controls differing in identity,
    scope or realm. R1, R2, A1 and A2 return
    their rows; a vector reads back bit for bit, the edge values and
    negative zero included; C1 then C2 leave no state and no chunk."""
    import psycopg

    from cairn.catalogue.pg_migration import initialise_instance
    from cairn.catalogue.postgres_store import SEARCH_PATH, PostgresStore

    initialise_instance(postgres_database.owner.login(), _INSTANCE, _NOW)
    facts = _facts(postgres_database)
    shapes = {normalise(text)[0]: {"test"} for text in VECTORS.values()}
    first: Any = None
    login = postgres_database.app.login()
    for schema, quoted in (
        ("public", "public"),
        ("probe_ext", "probe_ext"),
        ("user", '"user"'),
    ):
        if schema != "public":
            _move_pgvector(postgres_database, schema)
        with psycopg.connect(postgres_database.conninfo().reveal()) as connection:
            document, refused = tool.build_document(connection, shapes)
        assert (refused, len(document["statements"])) == ({}, len(VECTORS))
        found = (document["statements"], document["effects"])
        first = first or found
        assert found == first, schema
        # The store runs these packaged entries at PostgresIndex's sites.
        packaged = {json.dumps(e["text"]): e for e in DOCUMENT["statements"]}
        for entry in found[0]:
            assert packaged[json.dumps(entry["text"])] == {
                **entry,
                "sites": packaged[json.dumps(entry["text"])]["sites"],
            }, schema
        store = PostgresStore(login, lease=postgres_leases.lease(login))
        try:
            _write(store, facts["GOOD"], _A, _E0, _E0, _NEAR)
            _write(store, facts["MIXED"], _A, _NEAR, _NEAR, _E0)
            _write(store, facts["ZERO"], _A, _E0, _E0)
            _write(store, facts["EXACT"], _A, _EXACT, _EXACT)
            _write(store, facts["EDGE"], _B, _EDGE, _EDGE)
            _write(store, facts["OTHER_ID"], _B, _E0, _E0)
            _write(store, facts["OTHER_SCOPE"], _A, _E0, _E0)
            _write(store, facts["OTHER_REALM"], _A, _E0, _E0)
            _write(store, facts["NO_CHUNK"], _A, _E1)
            _write(store, facts["BELOW"], _A, _E1, _E1, _BELOW)
            # The zero vectors, past any validation, by the superuser.
            with psycopg.connect(postgres_database.conninfo().reveal()) as admin:
                admin.execute(f"SET search_path = {SEARCH_PATH.format(quoted)}")
                admin.execute(
                    "UPDATE cairn_index.fact_chunk SET embedding = %s WHERE "
                    "fact_id = %s AND ordinal = 1",
                    (_vector(_ZERO), facts["MIXED"]),
                )
                admin.execute(
                    "UPDATE cairn_index.fact_state SET pooled = %s WHERE fact_id = %s",
                    (_vector(_ZERO), facts["ZERO"]),
                )
            query = _vector(_E0)
            binding = (_A, _DIM, query)
            pooled = (*binding, _REALM, _SCOPE, _A)
            searched = (*pooled, *binding, 0.60, *binding)
            graded = pooled
            with store.read() as r:
                s1 = sorted(r.execute(VECTORS["S1"], graded).fetchall())
                s2 = sorted(r.execute(VECTORS["S2"], searched).fetchall())
                s3 = sorted(r.execute(VECTORS["S3"], pooled).fetchall())
                r1 = r.execute(VECTORS["R1"], (facts["MIXED"],)).fetchall()
                r2 = r.execute(VECTORS["R2"], (facts["MIXED"],)).fetchall()
                a1 = sorted(r.execute(VECTORS["A1"], (_REALM, _SCOPE)).fetchall())
                a2 = sorted(r.execute(VECTORS["A2"], (_REALM, _SCOPE)).fetchall())
                assert r.execute(VECTORS["M1"], (_A,)).fetchall() == [(1,)]

            def returned(name: str, *rest: Any) -> tuple[Any, ...]:
                fact = facts[name]
                return (fact, _tag(_SCOPE), _fingerprint(fact), *rest)

            # MIXED's other chunk is now the zero vector. Its NaN sorts
            # above the good chunk's distance. GOOD's best chunk scores 1.
            score = (2 - (1 - 0.6)) / 2
            # No qualifying chunk: a row, with a NULL score, never absent.
            assert s1 == sorted(
                [returned("GOOD", 1.0), returned("MIXED", score), returned("ZERO", 1.0)]
                + [
                    returned("EXACT", 0.60),
                    returned("NO_CHUNK", None),
                    returned("BELOW", pytest.approx(0.595)),
                ]
            )
            assert s2 == sorted([returned("GOOD", 1.0), returned("MIXED", score)])
            (zero_pooled,) = [row for row in s3 if row[0] == facts["ZERO"]]
            assert zero_pooled[:3] == returned("ZERO") and math.isnan(zero_pooled[3])
            assert zero_pooled[4] == "x"
            s3.remove(zero_pooled)
            assert s3 == sorted(
                [(*row, "x") for row in s2]
                + [
                    returned(name, value, "x")
                    for name, value in (
                        ("EXACT", 0.60),
                        ("NO_CHUNK", 0.50),
                        ("BELOW", 0.50),
                    )
                ]
            )
            assert r1 == [(_A, _A, _fingerprint(facts["MIXED"]), 2, _DIM)]
            assert r2 == [(2, 1, _DIM, _DIM)]
            stated = {"GOOD": (_A, 2), "MIXED": (_A, 2), "ZERO": (_A, 1)}
            stated |= {"EXACT": (_A, 1), "EDGE": (_B, 1), "OTHER_ID": (_B, 1)}
            stated |= {"NO_CHUNK": (_A, 0), "BELOW": (_A, 2)}
            assert a1 == sorted(
                (
                    facts[name],
                    "x",
                    identity,
                    identity,
                    _fingerprint(facts[name]),
                    count,
                    _DIM,
                )
                for name, (identity, count) in stated.items()
            )
            assert a2 == sorted(
                (facts[name], count, count - 1, _DIM, _DIM)
                for name, (_, count) in stated.items()
                if count  # a fact with no chunk has no group
            )
            with psycopg.connect(postgres_database.app.conninfo().reveal()) as app:
                app.execute(f"SET search_path = {SEARCH_PATH.format(quoted)}")
                row = app.execute(
                    "SELECT vector_send(embedding) FROM cairn_index.fact_chunk "
                    "WHERE fact_id = %s",
                    (facts["EDGE"],),
                ).fetchone()
            assert row is not None
            sent = row[0]
            assert bytes(sent) == struct.pack(f">HH{_DIM}f", _DIM, 0, *_EDGE)
            assert struct.unpack(">f", bytes(sent)[8:12])[0] == 0.0
            assert str(struct.unpack(">f", bytes(sent)[8:12])[0]) == "-0.0"
            with store.write() as w:
                w.execute(VECTORS["C1"], ())
                w.execute(VECTORS["C2"], ())
                w.commit()
            with store.read() as r:
                assert r.execute(VECTORS["R1"], (facts["GOOD"],)).fetchall() == []
                assert r.execute(VECTORS["R2"], (facts["GOOD"],)).fetchall() == [
                    (0, None, None, None)
                ]
                assert r.execute(VECTORS["M1"], (_A,)).fetchall() == []
            # Every row of both tables, as the superuser sees them.
            with psycopg.connect(postgres_database.conninfo().reveal()) as admin:
                assert admin.execute(
                    "SELECT (SELECT count(*) FROM cairn_index.fact_state), "
                    "(SELECT count(*) FROM cairn_index.fact_chunk)"
                ).fetchone() == (0, 0)
        finally:
            store.close()


def psycopg_connection(database: Any) -> Any:
    import psycopg

    return psycopg.connect(database.conninfo().reveal())


_RECORD = re.compile(r"^\S+ \S+ \S+ \[(\d+)\] ([A-Z]+):  (.*)$")


def _server_records(config: pytest.Config, since: str) -> list[tuple[str, str, str]]:
    """The test server's log records since ``since``, every worker's: each
    as (backend PID, level, text), from the image's default prefix
    (``%m [%p] ``). A line of no record continues the one before it."""
    from support.postgres import Unavailable, find_docker, server_for

    docker = find_docker()
    assert not isinstance(docker, Unavailable)
    name = server_for(config, "postgres_database").address.name
    read = docker.run("logs", "--since", since, name)
    assert read.returncode == 0
    records: list[tuple[str, str, str]] = []
    for line in (str(read.stdout) + str(read.stderr)).splitlines():
        found = _RECORD.match(line)
        if found is not None:
            records.append((found[1], found[2], found[3]))
        elif records:
            pid, level, text = records[-1]
            records[-1] = (pid, level, text + "\n" + line)
    return records


def _pairs(values: list[float]) -> set[str]:
    """Every two neighbouring components, in the input spelling the
    store sends and in pgvector's output spelling."""
    texts = [repr(float(x)) for x in values]
    printed = [str(int(x)) for x in values]
    return {
        f"{one},{two}"
        for spelling in (texts, printed)
        for one, two in zip(spelling, spelling[1:], strict=False)
    }


@pytest.mark.postgres
def test_what_a_vector_error_carries_and_what_the_server_logs(
    pytestconfig: pytest.Config, postgres_database: Any, postgres_leases: Any
) -> None:
    """Decision 11 (b) and (c), with literals written here (the formatter
    and the Python validation are PostgresIndex's, PR 6.3). Five failing
    calls on one pooled connection: a malformed literal (22P02), a
    component out of range (22003), a NOT NULL (23502), a negative ordinal
    (23514) and a search with a marked scope and a three-component query
    (22000). Cairn's exception is exactly its SQLSTATE and a constraint or
    column name, with no chain and no neighbouring components in either
    spelling, nor the scope. The server's records of that backend, and no
    other, are exactly these: the ERROR of the malformed literal quotes that
    whole parameter, and the out-of-range one its component; the two DETAILs
    print the failing rows with the vector cut at 64 bytes; each STATEMENT
    holds placeholders; and no separate bind-parameter record appears."""
    import secrets
    import traceback
    from datetime import UTC, datetime, timedelta

    from cairn.catalogue.pg_migration import initialise_instance
    from cairn.catalogue.postgres_store import PostgresStore
    from cairn.catalogue.store import StoreConstraintViolation

    initialise_instance(postgres_database.owner.login(), _INSTANCE, _NOW)
    facts = _facts(postgres_database)
    fact, marked = facts["GOOD"], facts["SCOPE"]
    canary = [float(100 + secrets.randbelow(900)) for _ in range(_DIM)]
    malformed = _vector(canary)[:-1] + ",x]"
    overflow = f"1{secrets.randbelow(10**6):06d}e38"
    scope = _MARKED_SCOPE
    login = postgres_database.app.login()
    store = PostgresStore(login, lease=postgres_leases.lease(login), max_connections=1)
    since = (datetime.now(UTC) - timedelta(seconds=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    w3, w4, s2 = (to_numbered(VECTORS[k])[0] for k in ("W3", "W4", "S2"))
    score = (_A, _DIM, malformed)
    cases = [
        (
            "W3",
            (fact, _A, _A, _A, 1, malformed),
            StoreError,
            ("22P02 store_statement_failed",),
            {},
        ),
        (
            "W3",
            (fact, _A, _A, _A, 1, f"[{overflow}" + ",1" * (_DIM - 1) + "]"),
            StoreError,
            ("22003 store_statement_failed",),
            {},
        ),
        (
            "W3",
            (fact, None, _A, _A, 1, _vector(canary)),
            StoreConstraintViolation,
            ("23502 fact_state.identity",),
            {"name": "fact_state.identity"},
        ),
        (
            "W4",
            (fact, -1, _vector(canary)),
            StoreConstraintViolation,
            ("23514 ck_fact_chunk_ordinal",),
            {"name": "ck_fact_chunk_ordinal"},
        ),
        (
            "S2",
            (*score, _REALM, scope, _A, *score, 0.60, *score),
            StoreError,
            ("22P02 store_statement_failed",),
            {},
        ),
    ]
    hidden = _pairs(canary) | {overflow, scope}
    try:
        _write(store, fact, _A, _E0)
        _write(store, marked, _A, _E0, _E0)
        for key, values, kind, arguments, attributes in cases:
            opening = store.read if key == "S2" else store.write
            with opening() as connection, pytest.raises(StoreError) as caught:
                connection.execute(VECTORS[key], values)
            error = caught.value
            state = arguments[0].split(" ")[0]
            assert (type(error), error.args) == (kind, arguments)
            assert vars(error) == {**attributes, "sqlstate": state}
            assert (error.__cause__, error.__context__) == (None, None)
            shown = repr(error) + "".join(traceback.format_exception(error))
            assert not [text for text in hidden if text in shown], key
    finally:
        store.close()
    records = _server_records(pytestconfig, since)
    (pid,) = {
        pid for pid, level, text in records if level == "ERROR" and malformed in text
    }
    printed = "[" + ",".join(str(int(x)) for x in canary) + "]"
    w3_row = f"{fact}, null, {_A}, {_A}, 1, {printed[:64]}..."
    assert [(level, text) for p, level, text in records if p == pid] == [
        ("ERROR", f'invalid input syntax for type vector: "{malformed}"'),
        ("STATEMENT", w3),
        ("ERROR", f'"{overflow}" is out of range for type vector'),
        ("STATEMENT", w3),
        (
            "ERROR",
            'null value in column "identity" of relation "fact_state" '
            "violates not-null constraint",
        ),
        ("DETAIL", f"Failing row contains ({w3_row})."),
        ("STATEMENT", w3),
        (
            "ERROR",
            'new row for relation "fact_chunk" violates check constraint '
            '"ck_fact_chunk_ordinal"',
        ),
        ("DETAIL", f"Failing row contains ({fact}, -1, {printed[:64]}...)."),
        ("STATEMENT", w4),
        ("ERROR", f'invalid input syntax for type vector: "{malformed}"'),
        ("STATEMENT", s2),
    ]


@pytest.mark.postgres
def test_an_unsound_extension_is_store_open_failed(
    postgres_database: Any, postgres_leases: Any
) -> None:
    """Decision 5: the store reads EXTENSION_STATE at opening, under the
    runner's rules; here a function beside pgvector."""
    from cairn.catalogue.postgres_store import PostgresStore

    with psycopg_connection(postgres_database) as admin:
        admin.execute(
            "CREATE FUNCTION public.probe() RETURNS int LANGUAGE sql RETURN 1"
        )
        admin.commit()
    login = postgres_database.app.login()
    with pytest.raises(StoreError) as caught:
        PostgresStore(login, lease=postgres_leases.lease(login))
    assert str(caught.value) == "store_open_failed: the vector extension is invalid"
