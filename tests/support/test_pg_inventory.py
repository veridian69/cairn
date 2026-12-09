"""The execution inventory's arguments (``pg_inventory.command_for``): a
listed package is run, anything else is refused, not interpreted. And its
proof that a declared PostgreSQL-only statement ran (``missing_pairs``)."""

import json
import subprocess
from pathlib import Path

import pytest

from cairn.catalogue.sql_scan import normalise
from support import pg_inventory, pg_statements
from support.pg_statements import Sites


def test_no_argument_is_the_catalogue_run_of_slice_3() -> None:
    assert pg_inventory.command_for([]) == pg_inventory.COMMAND
    assert pg_inventory.COMMAND[-1] == "tests/catalogue"


def test_listed_packages_replace_the_catalogue_in_the_order_given() -> None:
    assert pg_inventory.command_for(["tests/authority", "tests/support"]) == (
        *pg_inventory.COMMAND[:-1],
        "tests/authority",
        "tests/support",
    )


@pytest.mark.parametrize(
    "arguments",
    [
        ["tests/authority", "tests/authority"],
        ["tests/authority/"],
        ["./tests/authority"],
        ["authority"],
        ["tests/client"],
        ["tests/authority/test_sessions.py"],
        ["tests/authority::test_x"],
        ["-k", "tests/authority"],
        ["--no-cov"],
        [""],
    ],
)
def test_anything_else_is_refused(arguments: list[str]) -> None:
    assert pg_inventory.command_for(arguments) is None


def test_a_refused_argument_exits_2_before_any_run(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert pg_inventory.main(["tests/nowhere"]) == 2
    assert "usage: pg_inventory.py" in capsys.readouterr().err


_MODULE = """\
def first(tx):
    tx.query("SELECT 1 FROM realms")


def second(tx):
    tx.query("SELECT 2 FROM realms")
"""


def _record(text: str, line: int, qualname: str) -> dict[str, object]:
    shape = normalise(text)[0]
    return {
        "shape": list(shape.segments),
        "frames": [["src/cairn/m.py", line, qualname]],
    }


def test_only_the_declared_shape_at_the_declared_site_proves_a_run(
    tmp_path: Path,
) -> None:
    (tmp_path / "src" / "cairn").mkdir(parents=True)
    (tmp_path / "src" / "cairn" / "m.py").write_text(_MODULE, encoding="utf-8")
    sites = Sites(tmp_path)
    declared = {normalise("SELECT 1 FROM realms")[0]: {"src/cairn/m.py::first#1"}}
    missing = [
        "src/cairn/m.py::first#1 " + pg_inventory.shape_id(["SELECT 1 FROM realms"])
    ]
    right = _record("SELECT 1 FROM realms", 2, "first")
    wrong_site = _record("SELECT 1 FROM realms", 6, "second")
    wrong_shape = _record("SELECT 2 FROM realms", 2, "first")
    assert pg_inventory.missing_pairs([right], declared, sites) == []
    assert pg_inventory.missing_pairs([wrong_site], declared, sites) == missing
    assert pg_inventory.missing_pairs([wrong_shape], declared, sites) == missing


def _stubbed_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """The inventory with its test run and Git stubbed out: an empty
    statement log and a passing result line."""
    monkeypatch.setattr(pg_inventory, "_git", lambda *arguments: "")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda command, **_: subprocess.CompletedProcess(command, 0, "1 passed\n", ""),
    )
    monkeypatch.setattr(
        pg_statements, "POSTGRES_ONLY_SITES", {"src/cairn/evidence/gone.py::f#1": ""}
    )


def test_a_partial_run_reads_no_declaration(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The stale declaration is not read: the inventory is printed, and its
    exit status is the run's other rules' (an empty log leaves catalogue
    sites with no slice, so 1)."""
    _stubbed_run(monkeypatch)
    assert pg_inventory.main([]) == 1
    out, err = capsys.readouterr()
    assert "- Full-run rules: not applied." in out and "## Totals" in out
    assert "PostgreSQL-only" not in err


def test_a_full_run_refuses_a_stale_declaration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stubbed_run(monkeypatch)
    with pytest.raises(pg_statements.ListedSiteRefused, match="no such module"):
        pg_inventory.main(list(pg_inventory.PACKAGES))


def test_a_site_listed_as_sqlites_alone_may_not_run_on_postgres_nor_leave() -> None:
    listed = sorted(pg_inventory.SQLITE_ONLY_SITES)
    registered = set(listed)
    assert pg_inventory.sqlite_only_problems(set(), registered) == []
    assert pg_inventory.sqlite_only_problems({listed[0]}, registered) == [
        f"{listed[0]}: ran on PostgreSQL"
    ]
    assert pg_inventory.sqlite_only_problems(set(), registered - {listed[1]}) == [
        f"{listed[1]}: not in the registry"
    ]


def test_the_sqlite_sites_are_reported_apart_from_pending_postgres_work(
    tmp_path: Path,
) -> None:
    """An empty run: every registered site is unrun, and the listed ones
    are in their own section, not among the sites a slice still owes."""
    body = pg_inventory.inventory(tmp_path)
    pending, alone = body.split("## Producer sites SQLite's alone", 1)
    pending = pending.split("## Producer sites not run on PostgreSQL", 1)[1]
    for site, why in pg_inventory.SQLITE_ONLY_SITES.items():
        assert f"`{site}`" not in pending
        assert f"`{site}` | {why} |" in alone
    # Their shapes, which no other site issues, move with them.
    entries = json.loads(pg_statements.REGISTRY_PATH.read_text("utf-8"))["statements"]
    only = [
        pg_inventory.shape_id(e["text"])
        for e in entries
        if set(e["sites"]) <= set(pg_inventory.SQLITE_ONLY_SITES)
    ]
    not_run = body.split("## Shapes not run on PostgreSQL", 1)[1].split("## ", 1)[0]
    # Delivery's three, the verifier's SQLite outbox scan (slice 5),
    # retrieve's I-83 check (slice 6) and rebuild's projecting pass: its two
    # reads of the facts and the discharge its two sites share (slice 6).
    assert len(only) == 8
    for shape in only:
        assert f"`{shape}`" not in not_run and f"`{shape}`" in alone
    # Each is in the packaged registry, as the full run requires.
    registered = {
        site
        for entry in json.loads(pg_statements.REGISTRY_PATH.read_text("utf-8"))[
            "statements"
        ]
        for site in entry["sites"]
    }
    assert set(pg_inventory.SQLITE_ONLY_SITES) <= registered
