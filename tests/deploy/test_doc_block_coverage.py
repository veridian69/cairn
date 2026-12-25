"""Every shell block in the guides a blind tester walks is executed or excused.

Blind acceptance executes the public documentation literally, so a fenced
block nobody runs before release is a finding waiting to happen. Each block
in the guides below must be executed verbatim by the pre-blind rehearsal
(``scripts/pre-blind`` extracts it through ``scripts/doc_blocks.py``) or by
``scripts/rehearse-compose-guide``, be
executed by another repository test, or carry an explicit reason here. A new
block therefore fails this test until someone decides how it is proved.
"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
_spec = importlib.util.spec_from_file_location(
    "doc_blocks", ROOT / "scripts" / "doc_blocks.py"
)
assert _spec is not None and _spec.loader is not None
_doc_blocks = importlib.util.module_from_spec(_spec)
sys.modules["doc_blocks"] = _doc_blocks
_spec.loader.exec_module(_doc_blocks)
shell_blocks = _doc_blocks.shell_blocks
REHEARSALS = (
    ROOT / "scripts" / "pre-blind",
    ROOT / "scripts" / "rehearse-compose-guide",
)
GUIDES = (
    "docs/install.md",
    "docs/clients.md",
    "docs/operations/guided-installation.md",
    "docs/operations/managed-garden.md",
    "docs/operations/deployment.md",
    "docs/operations/compose-deployment.md",
)

EXAMPLE = "example command with a placeholder name; the rehearsal runs the same subcommand for every configuration"
HOST_PROVISIONING = "distribution-specific host provisioning; the reference host is provisioned separately"
NO_SEMANTIC_PROVIDER = (
    "requires semantic retrieval. The default rehearsal checks exact evidence reads "
    "without a semantic provider"
)

# Blocks other tests execute: (guide, heading, index) -> test module.
EXECUTED_ELSEWHERE: dict[tuple[str, str, int], str] = {
    (
        "docs/operations/guided-installation.md",
        "Tell agents which realm to use",
        1,
    ): "tests/installer/test_instructions_realm.py",
    (
        "docs/operations/compose-deployment.md",
        "Tell agents which realm to use",
        1,
    ): "tests/installer/test_instructions_realm.py",
}

# Blocks deliberately not executed, each with the reason.
EXCUSED = {
    (
        "docs/operations/compose-deployment.md",
        "Variant B: OpenAI",
        2,
    ): "asks for a real OpenAI key; the rehearsal checks the start without one",
    **{
        ("docs/clients.md", section, 1): NO_SEMANTIC_PROVIDER
        for section in (
            "Bounded ingest and retrieval verification",
            "Ingest",
            "Retrieve and trust filters",
        )
    },
    **{
        ("docs/operations/managed-garden.md", section, index): EXAMPLE
        for section, index in (
            ("Add Garden to an existing installation", 1),
            ("Upgrade Garden", 1),
            ("Upgrade Garden", 2),
            ("Back up Garden", 1),
            ("Remove Garden only", 1),
            ("Remove Garden only", 2),
            ("Remove Garden only", 3),
        )
    },
    ("docs/install.md", "Quick install with the guided installer", 1): EXAMPLE,
    ("docs/install.md", "Quick install with the guided installer", 2): EXAMPLE,
    (
        "docs/install.md",
        "Keep the PostgreSQL database",
        1,
    ): "in-place upgrade with site-specific Compose options and an owner password file",
    (
        "docs/install.md",
        "Obtain a trusted checkout",
        1,
    ): "clones the public repository; the rehearsal runs inside the checkout",
    ("docs/install.md", "Get missing prerequisites", 1): HOST_PROVISIONING,
    ("docs/install.md", "Get missing prerequisites", 2): HOST_PROVISIONING,
    ("docs/install.md", "Get missing prerequisites", 3): HOST_PROVISIONING,
    ("docs/install.md", "Full developer validation", 1): HOST_PROVISIONING,
    (
        "docs/install.md",
        "Full developer validation",
        2,
    ): "runs make check itself; the repository gate executes it",
    (
        "docs/operations/guided-installation.md",
        "Start the interactive wizard",
        1,
    ): "interactive wizard; non-interactive forms are exercised",
    ("docs/operations/guided-installation.md", "Run without prompts", 1): EXAMPLE,
    (
        "docs/operations/guided-installation.md",
        "Run without prompts",
        2,
    ): "packaged cairn-install form; the rehearsal uses the source launcher",
    ("docs/operations/guided-installation.md", "Output and diagnostics", 1): EXAMPLE,
    ("docs/operations/guided-installation.md", "Inspect and resume", 1): EXAMPLE,
    ("docs/operations/guided-installation.md", "Inspect and resume", 2): EXAMPLE,
    ("docs/operations/guided-installation.md", "Inspect and resume", 3): EXAMPLE,
    ("docs/operations/guided-installation.md", "Preserving rollback", 1): EXAMPLE,
    ("docs/operations/guided-installation.md", "Restore from a backup", 1): EXAMPLE,
    (
        "docs/operations/guided-installation.md",
        "Check a bundle",
        1,
    ): "recovery check on a real bundle; rehearsed by hand",
    (
        "docs/operations/guided-installation.md",
        "The owner checks for a guided installation",
        1,
    ): "needs a restore stopped part-way; rehearsed by hand",
    (
        "docs/operations/guided-installation.md",
        "Permanently remove a named installation",
        1,
    ): "interactive confirmation; the non-interactive form is exercised",
    (
        "docs/operations/guided-installation.md",
        "Permanently remove a named installation",
        2,
    ): EXAMPLE,
    (
        "docs/operations/managed-garden.md",
        "Add Garden to an existing installation",
        2,
    ): "needs an add an older installer left unfinished; rehearsed by hand",
    (
        "docs/operations/managed-garden.md",
        "Configure HTTPS and participants",
        1,
    ): "example invocation; the rehearsal runs the helper for each Garden shape",
    (
        "docs/operations/managed-garden.md",
        "Configure HTTPS and participants",
        2,
    ): EXAMPLE,
    ("docs/operations/managed-garden.md", "Docker installation", 1): EXAMPLE,
    ("docs/operations/managed-garden.md", "Recovery and removal", 1): EXAMPLE,
    ("docs/operations/managed-garden.md", "Recovery", 1): EXAMPLE,
    ("docs/operations/managed-garden.md", "Recovery", 2): EXAMPLE,
    ("docs/operations/managed-garden.md", "Recovery", 3): EXAMPLE,
}


def _rehearsal_blocks() -> set[tuple[str, str, int]]:
    """Blocks a rehearsal extracts: `block "$GUIDE_VAR" "Heading" N ...`."""
    return {found for rehearsal in REHEARSALS for found in _extracted(rehearsal)}


def _extracted(rehearsal: Path) -> set[tuple[str, str, int]]:
    text = rehearsal.read_text()
    guides = dict(re.findall(r"^([A-Z_]+_GUIDE|GUIDED)=(\S+\.md)$", text, re.MULTILINE))
    calls = re.findall(r'block "\$([A-Z_]+)" "([^"]+)" (\d+)', text)
    assert calls, f"{rehearsal.name} extracts no documented blocks"
    return {
        (guides[variable], heading, int(index)) for variable, heading, index in calls
    }


def _guide_blocks() -> set[tuple[str, str, int]]:
    found: set[tuple[str, str, int]] = set()
    for guide in GUIDES:
        for block in shell_blocks((ROOT / guide).read_text()):
            found.add((guide, block.heading, block.index))
    return found


def test_every_guide_shell_block_is_executed_or_excused() -> None:
    documented = _guide_blocks()
    executed = _rehearsal_blocks() | set(EXECUTED_ELSEWHERE)
    excused = set(EXCUSED)

    unaccounted = sorted(documented - executed - excused)
    assert not unaccounted, "guide blocks nobody executes:\n" + "\n".join(
        map(str, unaccounted)
    )

    stale = sorted((executed | excused) - documented)
    assert not stale, "entries for blocks that no longer exist:\n" + "\n".join(
        map(str, stale)
    )

    both = sorted(executed & excused)
    assert not both, "excused blocks the rehearsal executes anyway:\n" + "\n".join(
        map(str, both)
    )


def test_rehearsal_references_resolve_to_existing_blocks() -> None:
    for guide, heading, index in sorted(_rehearsal_blocks()):
        blocks = [
            b for b in shell_blocks((ROOT / guide).read_text()) if b.heading == heading
        ]
        assert blocks, f"{guide}: no shell block under {heading!r}"
        assert index <= len(blocks), (
            f"{guide}: {heading!r} has {len(blocks)} blocks, not {index}"
        )


@pytest.mark.parametrize("ending", ["", "\n", "\nCAIRN_IMAGE=other"])
def test_the_restore_takes_only_plain_values_from_a_bundle(
    tmp_path: Path, ending: str
) -> None:
    """The guide writes both values into ``instance.env``, where a line break
    in one would be a setting of its own. A refused value is left empty, and
    step 3 stops at that."""
    guide = (ROOT / "docs/operations/compose-deployment.md").read_text()
    lines = re.findall(
        r"^(?:instance_id|vector_schema)=.*manifest\.json.*$", guide, re.M
    )
    assert len(lines) == 2
    good = ["12345678-1234-4234-8234-123456789abc", "cairn_vector"]
    (tmp_path / "manifest.json").write_text(
        json.dumps(
            {"instance_id": good[0] + ending, "pgvector_schema": good[1] + ending}
        )
    )
    script = "\n".join(
        ["bundle=$1", *lines, 'printf "%s|%s" "$instance_id" "$vector_schema"']
    )
    done = subprocess.run(
        ["bash", "-c", script, "bash", str(tmp_path)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert done.stdout == ("|" if ending else "|".join(good))
