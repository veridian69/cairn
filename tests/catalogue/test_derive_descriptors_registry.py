"""The application role may insert into ``cairn.fact_derived_descriptors``
(recall v3, stage 5) for one reason: ``cairn derive-descriptors``, an
offline pass that holds the store's lease, so never beside a serving
instance. These tests hold the grant to that one statement at that one
call site, so that no path of the online server writes a derived
descriptor."""

from __future__ import annotations

import ast
import json
from pathlib import Path

from cairn.catalogue import descriptors as descriptor_rules
from cairn.operations import derive_descriptors

ROOT = Path(__file__).resolve().parents[2]
REGISTRY = ROOT / "src" / "cairn" / "catalogue" / "pg" / "statements.json"
MANIFEST = ROOT / "src" / "cairn" / "catalogue" / "pg" / "manifest.json"
TABLE = "cairn.fact_derived_descriptors"
SITE = "src/cairn/operations/derive_descriptors.py::_write.<locals>.work#4"


def test_one_registered_statement_writes_the_table_from_one_site() -> None:
    statements = json.loads(REGISTRY.read_text(encoding="utf-8"))["statements"]
    writers = [entry for entry in statements if TABLE in entry["writes"]]
    assert len(writers) == 1
    (writer,) = writers
    assert writer["verb"] == "insert"
    assert writer["writes"] == {
        TABLE: {
            "insert": ["descriptor", "fact_id", "principal_id", "recipe", "recorded_at"]
        }
    }
    assert writer["sites"] == [SITE]


def test_the_application_role_may_insert_and_select_only() -> None:
    privileges = json.loads(MANIFEST.read_text(encoding="utf-8"))["privileges"]
    roles = privileges["roles"]
    assert roles["cairn_app"]["tables"][TABLE] == {"privileges": ["INSERT", "SELECT"]}
    assert roles["cairn_backup"]["tables"][TABLE] == {"privileges": ["SELECT"]}


def test_no_other_source_names_the_insert() -> None:
    """The registry admits a shape wherever its text is sent from, so the
    text itself appears once in ``src/cairn``: in the pass's write."""
    found = []
    for path in sorted((ROOT / "src" / "cairn").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                text = " ".join(node.value.split()).lower()
                if "insert into fact_derived_descriptors" in text:
                    found.append(path.relative_to(ROOT).as_posix())
    assert found == ["src/cairn/operations/derive_descriptors.py"]


def test_the_pass_reads_and_writes_only_known_recipes() -> None:
    assert set(derive_descriptors.RECIPES) <= descriptor_rules.DERIVED_RECIPES
    for name, recipe in derive_descriptors.RECIPES.items():
        assert recipe.name == name
        assert name != "author"  # the author's question source
