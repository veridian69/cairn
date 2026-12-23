"""The registry's capture from the PostgreSQL suite (``support.pg_statements``,
"Capture from the PostgreSQL suite"): a refused statement is captured without
changing the refusal, and ``generate-pg`` reports and refuses every removal
from the packaged registry unless it is accepted."""

from __future__ import annotations

import ast
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from support import pg_statements as tool
from support.catalogue_fixture import install_miss_capture
from support.tamper import connect as pg_connect

from cairn.catalogue.pg_statements import (
    FORMAT,
    StatementRefused,
    StatementRegistry,
)

_SECRET_LITERAL = "SELECT 1 WHERE 'a literal' = ? -- a comment"


def _refused(directory: Path) -> StatementRefused:
    registry = StatementRegistry.from_document({"format": FORMAT, "statements": []})
    patch = install_miss_capture(directory)
    try:
        with pytest.raises(StatementRefused) as caught:
            registry.bind(_SECRET_LITERAL, ("x",))
    finally:
        patch.undo()
    return caught.value


def test_a_miss_with_no_cairn_frame_is_captured_but_never_registered(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "misses" / "made"
    refusal = _refused(directory)
    assert refusal.code == "statement_not_registered"
    (log,) = directory.glob("pg-misses-*.jsonl")
    assert stat.S_IMODE(log.stat().st_mode) == 0o600
    (record,) = tool.read_misses(directory)
    # The test's own SQL: no frame under src/cairn, so no producer, and the
    # shape holds the literal and the comment verbatim.
    assert record["frames"] == [] and "text" not in record
    held = "".join(record["shape"])
    assert "'a literal'" in held and "-- a comment" in held
    assert tool.logged_producer(record["frames"]) is None
    with pytest.raises(tool.CaptureError, match="no statement a producer issued"):
        tool.pg_capture(directory, tmp_path / "capture")


def test_a_capture_that_fails_never_replaces_the_refusal(tmp_path: Path) -> None:
    blocked = tmp_path / "a-file"
    blocked.write_text("", encoding="utf-8")
    refusal = _refused(blocked)
    assert refusal.code == "statement_not_registered"
    assert any("the miss capture failed" in note for note in refusal.__notes__)


def test_a_miss_log_reached_through_a_symbolic_link_is_not_written(
    tmp_path: Path,
) -> None:

    target = tmp_path / "elsewhere"
    target.write_text("", encoding="utf-8")
    directory = tmp_path / "misses"
    directory.mkdir()
    (directory / f"pg-misses-{os.getpid()}.jsonl").symlink_to(target)
    refusal = _refused(directory)
    assert refusal.code == "statement_not_registered"
    assert any("the miss capture failed" in note for note in refusal.__notes__)
    assert target.read_text(encoding="utf-8") == ""


def _document(**sites: list[str]) -> dict[str, Any]:
    return {
        "statements": [
            {"text": [f"SELECT {name} FROM t WHERE a = ", ""], "sites": found}
            for name, found in sites.items()
        ]
    }


def test_removals_name_every_shape_and_site_a_generation_drops() -> None:
    packaged = _document(a=["s1", "s2"], b=["s3"], c=["s4"])
    generated = _document(a=["s1"], c=["s4"])
    found = tool.removals(packaged, generated)
    assert list(found["shapes"].values()) == [["s3"]]
    assert list(found["sites"].values()) == [["s2"]]
    with pytest.raises(tool.RemovalsRefused, match="--accept-removals"):
        tool.checked_removals(packaged, generated, accept=False)
    assert tool.checked_removals(packaged, generated, accept=True) == found
    assert tool.removals(packaged, packaged) == {"shapes": {}, "sites": {}}


def _site_line(site: str) -> str:
    """``path:line`` of a line that resolves to ``site``."""
    path = site.split("::", 1)[0]
    source = (tool.ROOT / path).read_text(encoding="utf-8")
    tree = ast.parse(source, path)
    for line in range(1, source.count("\n") + 2):
        try:
            if tool.site_at(path, tree, line) == site:
                return f"{path}:{line}"
        except tool.SiteUnresolved:
            continue
    raise AssertionError(f"no line resolves to {site}")


def _synthetic_log(
    tmp_path: Path, packaged: dict[str, Any]
) -> tuple[Path, dict[str, Any]]:
    """A statement log of one registered statement from its one real site."""
    entry = next(
        e
        for e in packaged["statements"]
        if e["verb"] == "select"
        and e["reads"] == ["cairn.realms"]
        and len(e["sites"]) == 1
    )
    (site,) = entry["sites"]
    path, line = _site_line(site).rsplit(":", 1)
    log = tmp_path / "log"
    log.mkdir()
    (log / "pg-statements-1.jsonl").write_text(
        json.dumps(
            {
                "method": "execute",
                "shape": entry["text"],
                "text": "".join(entry["text"]),
                "frames": [[path, int(line), site.split("::", 1)[1].split("#")[0]]],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    return log, entry


@pytest.mark.postgres
def test_generate_pg_refuses_a_registry_from_a_partial_capture(
    tmp_path: Path, postgres_database: Any
) -> None:
    """One captured statement: the generation keeps it, the families and the
    declared statements, and reports every other packaged shape removed."""

    packaged = json.loads(tool.REGISTRY_PATH.read_text(encoding="utf-8"))
    log, entry = _synthetic_log(tmp_path, packaged)
    tool.pg_capture(log, tmp_path / "capture")

    with pg_connect(postgres_database.conninfo()) as connection:
        document = tool.generate_postgres(connection, tmp_path / "capture")
    kept = {json.dumps(e["text"]) for e in document["statements"]}
    assert json.dumps(entry["text"]) in kept
    assert set(tool.registered_shapes(document)) == set(
        tool.generation_shapes(tool.capture_entries(tmp_path / "capture"))
    )
    with pytest.raises(tool.RemovalsRefused):
        tool.checked_removals(packaged, document, accept=False)
    found = tool.removals(packaged, document)
    assert (
        len(found["shapes"])
        == len(packaged["statements"]) - len(document["statements"])
        > 0
    )


@pytest.mark.postgres
def test_generate_pg_shows_its_removals_on_the_terminal(
    tmp_path: Path, postgres_server: Any
) -> None:
    """Through the real entry point: a capture that fails validation,
    refused without the flag (nothing written), accepted with it, the report
    on the terminal both times; a file already beside OUTPUT survives all
    three untouched."""
    packaged = json.loads(tool.REGISTRY_PATH.read_text(encoding="utf-8"))
    log, _ = _synthetic_log(tmp_path, packaged)
    output = tmp_path / "statements.json"
    # A file of the name an earlier version claimed beside OUTPUT: the
    # command must neither delete nor rewrite it.
    sibling = tmp_path / "statements.json.removals.json"
    sibling.write_bytes(b"not the command's\n\x00")
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("PYTEST_")
    }

    def generate_from(source: Path, *flag: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                "tests/support/pg_statements.py",
                "generate-pg",
                str(source),
                str(output),
                *flag,
            ],
            cwd=tool.ROOT,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )

    empty = tmp_path / "empty-log"
    empty.mkdir()
    invalid = generate_from(empty)
    assert invalid.returncode == 2 and "refused:" in invalid.stderr
    assert sibling.read_bytes() == b"not the command's\n\x00"

    def generate(*flag: str) -> subprocess.CompletedProcess[str]:
        return generate_from(log, *flag)

    refused = generate()
    assert refused.returncode != 0
    assert "generate-pg removes" in refused.stdout, refused.stdout[-2000:]
    assert "removals refused: rerun with --accept-removals" in refused.stdout
    assert not output.exists()
    assert sibling.read_bytes() == b"not the command's\n\x00"
    accepted = generate(tool.ACCEPT_REMOVALS_FLAG)
    assert accepted.returncode == 0, accepted.stdout[-2000:] + accepted.stderr[-2000:]
    assert "generate-pg removes" in accepted.stdout
    assert "removals accepted" in accepted.stdout
    assert output.is_file()
    # The existing file beside OUTPUT survived all three runs, byte for byte,
    # and the command left nothing else there.
    assert sibling.read_bytes() == b"not the command's\n\x00"
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(
        ["log", "empty-log", "statements.json", "statements.json.removals.json"]
    )
