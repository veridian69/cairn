"""The execution inventory (plan slice 3, Task D3 Step 6): what a
PostgreSQL run of ``tests/catalogue`` executed, against the registry.

``uv run --locked python tests/support/pg_inventory.py [package ...]``
makes a fresh statement-log directory, runs::

    CAIRN_TEST_PG_STATEMENT_LOG=<that directory> CAIRN_REQUIRE_POSTGRES=1 \
        uv run --locked pytest --no-cov -q -n 4 -m postgres tests/catalogue

itself, and prints the inventory as Markdown, headed by the commit it ran
on, whether the working tree was clean, and the run's result line. The
script runs the tests rather than reading a directory it is handed, so
that one inventory is one run: the log of an earlier run cannot be merged
into it. It exits 1 if the run failed, and if any site that did not run
has no slice assigned.

The content is allowlisted: shapes are named by the first 12 hex digits of
the SHA-256 of their registry text (the JSON list of segments,
``shape_key``), with the verb and the tables they touch; sites by their
registry names; no row data and no SQL text. Two facts are kept apart:
shapes run and not run, and producer sites run and not run.

With no argument the run is ``tests/catalogue``'s, as slice 3 made it. Each
argument names a test package instead, as ``tests/<name>`` exactly, one of
``PACKAGES``, each at most once (plan slice 4, PR C Step 5: the rerun over
the packages PR C converts); anything else is refused, not interpreted.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cairn.catalogue.sql_scan import Shape  # noqa: E402
from support.pg_statements import (  # noqa: E402
    REGISTRY_PATH,
    Sites,
    logged_site,
    postgres_only,
    read_statement_log,
    shape_key,
)

# The slice whose tests will run a site, by the package under src/cairn.
SLICES = {
    "authority": "slice 4",
    "administration": "slice 4",
    "bootstrap": "slice 4",
    "runtime": "slice 4",
    "operations": "slice 4",
    "transports": "slice 4",
    "evidence": "slice 5",
    # Slice 6 (PR 6.4b2): served on PostgreSQL by PostgresIndex.
    "projection": "slice 6",
    "retrieval": "slices 6 and 7",
}


# The slices whose every site a run of every package must reach.
BUILT = ("slice 4", "slice 5", "slice 6")


# Sites of the catalogue package itself that tests/catalogue does not
# reach, each named with the slice whose tests will, and why. A catalogue
# site that did not run and is not listed here has no slice, and the
# script fails.
CATALOGUE_SITES = {
    # The verifier's checks of disagreements and resolutions read only a
    # catalogue that holds some. tests/catalogue seeds none; tests/authority
    # and the memory transports record them through the service and verify
    # afterwards, and move to PostgreSQL in slice 4.
    ("verification.py", "_verify_memory"): "slice 4",
    ("verification.py", "_verify_memory_receipt"): "slice 4",
}

# Registered sites that only SQLite runs: the registry holds them because
# the SQLite capture issues them, and the registry is shared by both
# dialects, so it cannot drop a site for one dialect alone. Each is reported apart, never as PostgreSQL work pending, and
# a run of every package fails if one ran on PostgreSQL or left the registry.
_SQLITE_DELIVERY = (
    "evidence delivery's SQLite path; PostgreSQL delivers in one transaction "
    "per row (design note 1) and never sends it"
)
SQLITE_ONLY_SITES = {
    "src/cairn/evidence/delivery.py::_fetch_batch#1": _SQLITE_DELIVERY,
    "src/cairn/evidence/delivery.py::_confirm_delivered.<locals>.work#1": (
        _SQLITE_DELIVERY
    ),
    # Closed as replaced (plan slice 5, PR 5.1 step 4): PostgreSQL's retry
    # record is _record_retry.<locals>.work#1 and _deliver_row.<locals>.work#3,
    # which run there.
    "src/cairn/evidence/delivery.py::_confirm_failure.<locals>.work#1": (
        "replaced on PostgreSQL by the retry recorder of the one-transaction "
        "delivery (design note 1), whose sites run there; evidence delivery's "
        "SQLite path alone sends it"
    ),
    "src/cairn/catalogue/verification.py::_verify_evidence_outbox#1": (
        "the custody verifier's SQLite scan of the evidence outbox, one "
        "statement; PostgreSQL reads the queue in pages (design note 2) and "
        "never sends it"
    ),
    **{
        f"src/cairn/projection/rebuild.py::{site}": (
            "rebuild-index's projecting pass, SQLite with Graphiti's; on "
            "PostgreSQL the command only stages rows and the serving "
            "delivery worker projects (slice 6, decision 11)"
        )
        for site in (
            "_stored_facts#1",
            "_stored_facts#2",
            "_discharge.<locals>.work#1",
            "_discharge_bulk.<locals>.work#1",
        )
    },
    "src/cairn/authority/retrieval.py::_index_pending#1": (
        "retrieve's I-83 check, made on SQLite with Graphiti alone; on "
        "PostgreSQL pending projection work means not yet indexed and the "
        "check is skipped by dialect (slice 6, ruling 4; note 3a, decision 5)"
    ),
}


def sqlite_only_problems(ran: set[str], registered: set[str]) -> list[str]:
    """What a run of every package may not show of ``SQLITE_ONLY_SITES``:
    a listed site that ran on PostgreSQL, or one the registry no longer
    names."""
    return sorted(
        [f"{site}: ran on PostgreSQL" for site in SQLITE_ONLY_SITES if site in ran]
        + [
            f"{site}: not in the registry"
            for site in SQLITE_ONLY_SITES
            if site not in registered
        ]
    )


def shape_id(segments: list[str]) -> str:
    return hashlib.sha256(shape_key(Shape(tuple(segments))).encode()).hexdigest()[:12]


def package(site: str) -> str:
    parts = site.split("::")[0].removeprefix("src/cairn/").split("/")
    return parts[0].removesuffix(".py") if parts else "unknown"


def slice_of(site: str) -> str:
    stem = site.split("::")[0].rsplit("/", 1)[-1]
    if "commit_ambiguity" in site:
        return "slice 4"
    if "retrieval" in stem:
        return "slices 6 and 7"
    function = site.split("::")[-1].split("#")[0]
    if (stem, function) in CATALOGUE_SITES:
        return CATALOGUE_SITES[stem, function]
    return SLICES.get(package(site), "unassigned")


def tables(entry: dict[str, Any]) -> str:
    touched = sorted(
        {t.removeprefix("cairn.") for t in entry["writes"]}
        | {t.removeprefix("cairn.") for t in entry["reads"]}
    )
    return ", ".join(touched) or "none"


def records(directory: Path) -> list[dict[str, Any]]:
    found = read_statement_log(directory)
    for child in sorted(p for p in directory.iterdir() if p.is_dir()):
        found.extend(records(child))
    return found


def inventory(directory: Path) -> str:
    document = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    entries = document["statements"]
    by_shape = {tuple(e["text"]): e for e in entries}
    registered_sites = {site for e in entries for site in e["sites"]}
    logged = records(directory)
    sites = Sites()
    shapes_run: Counter[tuple[str, ...]] = Counter()
    test_shapes: Counter[tuple[str, ...]] = Counter()
    sites_run: Counter[str] = Counter()
    own = 0
    for record in logged:
        shape = tuple(record["shape"])
        if shape in by_shape:
            shapes_run[shape] += 1
        else:
            test_shapes[shape] += 1
        site = logged_site(record["frames"], sites)
        if site is None:
            own += 1
        else:
            sites_run[site] += 1
    unregistered = sorted(set(sites_run) - registered_sites)
    lines: list[str] = []
    add = lines.append
    add("## Totals")
    add("")
    add(f"- Statements logged: {len(logged)}.")
    add(
        f"- Registered shapes: {len(entries)}; run on PostgreSQL: "
        f"{len(shapes_run)}; not run: {len(entries) - len(shapes_run)}."
    )
    add(
        f"- Shapes the tests registered for their own statements and ran: "
        f"{len(test_shapes)} ({sum(test_shapes.values())} executions)."
    )
    add(
        f"- Producer sites in the registry: {len(registered_sites)}; run: "
        f"{len(set(sites_run) & registered_sites)}; not run: "
        f"{len(registered_sites - set(sites_run))}."
    )
    add(f"- Executions with no producer site (a test's own statement): {own}.")
    add(f"- Sites run that the registry does not name: {len(unregistered)}.")
    for site in unregistered:
        add(f"  - `{site}`")
    add("")
    add("## Shapes run on PostgreSQL")
    add("")
    add("| Shape | Verb | Tables | Executions |")
    add("|---|---|---|---|")
    for shape, count in sorted(shapes_run.items(), key=lambda i: shape_id(list(i[0]))):
        e = by_shape[shape]
        add(f"| `{shape_id(e['text'])}` | {e['verb']} | {tables(e)} | {count} |")
    add("")
    add("## Shapes not run on PostgreSQL")
    add("")
    add("| Shape | Verb | Tables | Producer packages | Slice |")
    add("|---|---|---|---|---|")
    # A shape whose every site is SQLite's alone is reported with them.
    alone = [e for e in entries if set(e["sites"]) <= set(SQLITE_ONLY_SITES)]
    for e in sorted(entries, key=lambda e: shape_id(e["text"])):
        if tuple(e["text"]) in shapes_run or e in alone:
            continue
        packages = sorted({package(s) for s in e["sites"]})
        slices = sorted({slice_of(s) for s in e["sites"]})
        add(
            f"| `{shape_id(e['text'])}` | {e['verb']} | {tables(e)} | "
            f"{', '.join(packages)} | {', '.join(slices)} |"
        )
    add("")
    add("## Producer sites run on PostgreSQL")
    add("")
    add("| Site | Executions |")
    add("|---|---|")
    for site, count in sorted(sites_run.items()):
        add(f"| `{site}` | {count} |")
    add("")
    add("## Producer sites not run on PostgreSQL")
    add("")
    add("| Site | Package | Slice |")
    add("|---|---|---|")
    for site in sorted(registered_sites - set(sites_run) - set(SQLITE_ONLY_SITES)):
        add(f"| `{site}` | {package(site)} | {slice_of(site)} |")
    add("")
    add("## Producer sites SQLite's alone")
    add("")
    add("| Site | Why |")
    add("|---|---|")
    for site, why in sorted(SQLITE_ONLY_SITES.items()):
        ran = " (RAN ON POSTGRESQL)" if site in sites_run else ""
        add(f"| `{site}`{ran} | {why} |")
    add("")
    add("| Shape of those sites alone | Verb | Tables |")
    add("|---|---|---|")
    for e in sorted(alone, key=lambda e: shape_id(e["text"])):
        ran = " (RAN ON POSTGRESQL)" if tuple(e["text"]) in shapes_run else ""
        add(f"| `{shape_id(e['text'])}`{ran} | {e['verb']} | {tables(e)} |")
    return "\n".join(lines) + "\n"


def missing_pairs(
    logged: list[dict[str, Any]],
    declared: dict[Shape, set[str]],
    sites: Sites | None = None,
) -> list[str]:
    """Each declared PostgreSQL-only shape and site that no logged statement
    ran as a pair: the declared shape at another site, or another shape at
    the declared site, proves nothing. Named by site and shape identifier."""
    sites = Sites() if sites is None else sites
    run = {
        (tuple(record["shape"]), logged_site(record["frames"], sites))
        for record in logged
    }
    return sorted(
        f"{site} {shape_id(list(shape.segments))}"
        for shape, found in declared.items()
        for site in found
        if (shape.segments, site) not in run
    )


ROOT = Path(__file__).resolve().parents[2]
# Set to ``off``, the conformance harness neither writes its report nor
# prunes the reports of an earlier run (``tests/conformance/conftest.py``):
# for a run that is not a conformance run, this one and the inner runs of
# single scenarios, which would otherwise delete a report they cannot
# replace.
REPORT_ENV = "CAIRN_CONFORMANCE_REPORT"
COMMAND = (
    "uv",
    "run",
    "--locked",
    "pytest",
    "--no-cov",
    "-q",
    "-n",
    "4",
    "-m",
    "postgres",
    "tests/catalogue",
)
# The packages a run may name, as its arguments spell them.
PACKAGES = (
    "tests/authority",
    "tests/administration",
    "tests/catalogue",
    "tests/conformance",
    "tests/evidence",
    "tests/runtime",
    "tests/support",
)


def command_for(packages: list[str]) -> tuple[str, ...] | None:
    """The run's command: ``COMMAND`` with no package named, else with the
    packages named in its place, in the order given; None for any argument
    that is not one of ``PACKAGES`` or names one twice."""
    if not packages:
        return COMMAND
    if any(name not in PACKAGES for name in packages) or len(set(packages)) != len(
        packages
    ):
        return None
    return (*COMMAND[:-1], *packages)


def _git(*arguments: str) -> str:
    return subprocess.run(
        ["git", *arguments], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.strip()


def main(argv: list[str]) -> int:
    command = command_for(argv)
    if command is None:
        print(
            "usage: pg_inventory.py [package ...], each one of "
            f"{', '.join(PACKAGES)} at most once (it runs the tests itself)",
            file=sys.stderr,
        )
        return 2
    commit = _git("rev-parse", "HEAD")
    clean = not _git("status", "--porcelain")
    with tempfile.TemporaryDirectory(prefix="cairn-pg-inventory-") as fresh:
        completed = subprocess.run(
            command,
            cwd=ROOT,
            env={
                **os.environ,
                "CAIRN_TEST_PG_STATEMENT_LOG": fresh,
                "CAIRN_REQUIRE_POSTGRES": "1",
                REPORT_ENV: "off",
            },
            capture_output=True,
            text=True,
            check=False,
        )
        result = (completed.stdout.strip().splitlines() or ["no output"])[-1]
        body = inventory(Path(fresh))
        # The full-run rules hold only a run of every package: a run of
        # fewer proves nothing about the others' sites, and does not read
        # the declarations at all.
        full = set(argv) == set(PACKAGES)
        logged = records(Path(fresh)) if full else []
        unpaired = missing_pairs(logged, postgres_only()) if full else []
        resolver = Sites()
        misplaced = (
            sqlite_only_problems(
                {logged_site(record["frames"], resolver) or "" for record in logged},
                {
                    site
                    for entry in json.loads(REGISTRY_PATH.read_text("utf-8"))[
                        "statements"
                    ]
                    for site in entry["sites"]
                },
            )
            if full
            else []
        )
    sys.stdout.write(
        "## Run\n\n"
        f"- Commit: `{commit}`; working tree {'clean' if clean else 'NOT clean'}.\n"
        f"- Command: `{' '.join(command)}`, with `CAIRN_REQUIRE_POSTGRES=1` and "
        "the statement log in a directory made for this run.\n"
        f"- Result line: `{result}`.\n"
        f"- Full-run rules: {'applied' if full else 'not applied'}.\n\n"
    )
    sys.stdout.write(body)
    unassigned = "| unassigned |" in body
    if unassigned:
        print("a site that did not run has no slice assigned", file=sys.stderr)
    # Slices 4 to 6 are built: a run of every package must reach every
    # site assigned to them (plan slice 4, PR D, Step 7; plan slice 5, PR
    # 5.5c; plan slice 6, PR 6.4b2, for the projection package). A run of
    # fewer packages proves nothing about the others' sites and is not held
    # to it. Sites, not shapes: a site that ran may send
    # more than one shape.
    not_run = body.split("## Producer sites not run on PostgreSQL", 1)[1]
    overdue = full and any(f"| {built} |" in not_run for built in BUILT)
    if overdue:
        print("a site assigned to a built slice did not run", file=sys.stderr)
    # A declared PostgreSQL-only statement is registered from the source, not
    # from a run: a run of every package must have executed each one at its
    # site (design note 1b).
    unproven = bool(unpaired)
    if unproven:
        print("a declared PostgreSQL-only statement did not run:", file=sys.stderr)
        for pair in unpaired:
            print(f"  {pair}", file=sys.stderr)
    if misplaced:
        print("a site listed as SQLite's alone is misplaced:", file=sys.stderr)
        for problem in misplaced:
            print(f"  {problem}", file=sys.stderr)
    failed = completed.returncode or unassigned or overdue or unproven or misplaced
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
