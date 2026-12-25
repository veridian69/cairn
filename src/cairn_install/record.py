"""Refuse a damaged installer record before any command reads its fields.

A record is data on disk that an editor, a full disk or a bad copy can damage.
Each command would otherwise stop part-way with a traceback.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Callable
from datetime import datetime
from typing import Any, Literal

from .core import InstallError, refuse_removed_record, refuse_semantic_record
from .listing import _row, _Unavailable

# "status" reads any mode, "change" operates the installation, "rollback" stops
# it and "blitz" deletes it. The last two check only what stopping or deletion
# reads, so damage elsewhere never leaves services that cannot be stopped.
Purpose = Literal["status", "change", "rollback", "blitz"]

_Check = Callable[[object], bool]


class _Damaged(Exception):
    pass


def _text(value: object) -> bool:
    return isinstance(value, str) and value != "" and "\x00" not in value


def _table(value: object) -> bool:
    return isinstance(value, dict)


def _tables(value: object) -> bool:
    return isinstance(value, dict) and all(map(_table, value.values()))


def _texts(value: object) -> bool:
    return isinstance(value, list) and all(map(_text, value))


def _flag(value: object) -> bool:
    return type(value) is bool


def _count(value: object) -> bool:
    return type(value) is int


def _any(value: object) -> bool:
    return True


def _expiry(value: object) -> bool:
    try:
        return (
            isinstance(value, str)
            and value.endswith("Z")
            and datetime.fromisoformat(value).tzinfo is not None
        )
    except ValueError:
        return False


def _address(value: object) -> bool:
    try:
        return isinstance(value, str) and bool(ipaddress.ip_address(value))
    except ValueError:
        return False


def _shape(**fields: _Check) -> _Check:
    """An object with every named field; other fields are not judged."""
    return lambda value: (
        isinstance(value, dict)
        and all(key in value and check(value[key]) for key, check in fields.items())
    )


def _one_of(*names: str) -> _Check:
    return lambda value: value in names


def _or_none(check: _Check) -> _Check:
    return lambda value: value is None or check(value)


def _list(check: _Check) -> _Check:
    return lambda value: isinstance(value, list) and all(map(check, value))


def _need(parent: dict[str, Any], path: str, **fields: _Check) -> None:
    for key, check in fields.items():
        if key not in parent or not check(parent[key]):
            raise _Damaged(f"{path}{key}")


def _allow(parent: dict[str, Any], path: str, **fields: _Check) -> None:
    _need(parent, path, **{k: check for k, check in fields.items() if k in parent})


# An unknown phase would skip every step and be reported as finished.
_BACKUP_PHASES = (
    "recorded",
    "stopped",
    "snapshotted",
    "started",
    "archived",
    "complete",
)
_REMOVE_PHASES = ("stopping", "revoked", "detaching", "detached")

_phase = _shape(phase=_text)
_artefact = _shape(image=_text, id=_text)
_cold_copy = _shape(path=_text, sha256=_text, bytes=_count)


def _receipt(value: object) -> bool:
    return _shape(reference=_text)(value) and (
        isinstance(value, dict) and ("id" not in value or _text(value["id"]))
    )


def _receipts(value: object) -> bool:
    return isinstance(value, dict) and all(map(_receipt, value.values()))


def _names(value: object) -> bool:
    return isinstance(value, dict) and all(map(_text, value.values()))


def _release(value: object) -> bool:
    return _shape(path=_text, garden_fingerprint=_text, version=_text)(value) and (
        isinstance(value, dict)
        and ("artefact" not in value or _artefact(value["artefact"]))
    )


def _upgrade(value: object) -> bool:
    if not isinstance(value, dict) or not _shape(
        **{"from": _or_none(_release)},
        id=_text,
        direction=lambda item: item in ("upgrade", "rollback"),
        to=_release,
        phase=_text,
        generation_before=_table,
        cold_copy=_or_none(_cold_copy),
        new_started=_flag,
        data_choice=_or_none(_text),
    )(value):
        return False
    if value["direction"] == "rollback":
        return "artefact" in value["to"]
    # Rollback returns to "from"; "to" is built once the phase passes staged.
    return (value["from"] is None or "artefact" in value["from"]) and (
        value["phase"] in ("recorded", "staged") or "artefact" in value["to"]
    )


def _check_status(state: dict[str, Any], name: str) -> None:
    try:
        _row(state, name)
    except _Unavailable:
        raise _Damaged("identity or options") from None
    _need(state, "", steps=_table)
    _allow(
        state,
        "",
        file_replacements=_tables,
        restored_from=_table,
        garden_unrevoked=_list(
            _shape(
                participant=_text,
                principal_id=_text,
                kind=_one_of("credential", "grant"),
                valid_until=_expiry,
                key=_text,
                id=_text,
            )
        ),
    )
    garden = state.get("garden")
    if garden is None:
        return
    _allow(garden["options"], "garden.options.", expires_at=_expiry)
    _allow(
        garden,
        "garden.",
        source=_or_none(_table),
        previous=_or_none(_shape(version=_text)),
        upgrade=_or_none(_phase),
        backup=_or_none(_phase),
        add=_phase,
        remove=_phase,
        upgrades=_list(
            _shape(
                from_version=_text,
                to_version=_text,
                at=_text,
                data_choice=_any,
                cold_copy=_or_none(_shape(path=_text)),
            )
        ),
        backups=_list(_shape(archive=_text, sha256=_text, at=_text, snapshot_id=_text)),
    )


def _check_resources(state: dict[str, Any]) -> None:
    """What stopping and deletion read: the receipts and the Garden in use.

    Backend.check_blitz then compares the receipts with this installation.
    """
    _need(state, "", resources=_table)
    _allow(state["resources"], "resources.", docker=_table)
    _allow(
        state["resources"].get("docker", {}),
        "resources.docker.",
        image=_receipt,
        garden_image=_receipt,
        garden_images=_receipts,
        volumes=_names,
        bridge_preflight=_table,
        retained_garden_data=_shape(volume=_text),
    )
    _allow(state, "", garden=_table)
    garden = state.get("garden", {})
    _allow(garden, "garden.", source=_table)
    _allow(garden.get("source", {}), "garden.source.", artefact=_artefact)


def _check_builds(state: dict[str, Any]) -> None:
    """What only removing images reads, so stopping does not depend on it."""
    _allow(
        state["resources"].get("docker", {}),
        "resources.docker.",
        garden_builds=_receipts,
    )


def _check_rollback(state: dict[str, Any]) -> None:
    _check_resources(state)
    _need(state, "", status=_text, steps=_table, owned_files=_table)
    _allow(
        state,
        "",
        file_intents=_table,
        file_replacements=lambda value: (
            isinstance(value, dict)
            and all(map(_shape(old=_text, new=_text), value.values()))
        ),
    )
    _allow(
        state["resources"].get("docker", {}),
        "resources.docker.",
        file_deletions=_texts,
        garden_image_removal=_table,
        volume_removal=_shape(volume=_text),
        garden_detach=_shape(phase=_text, delete_data=_flag, cairn_running=_flag),
    )
    garden = state.get("garden", {})
    _allow(garden, "garden.", add=_phase, upgrade=_phase, backup=_phase)
    _allow(garden.get("upgrade", {}), "garden.upgrade.", to=_table)


def _check_change(state: dict[str, Any]) -> None:
    _need(state, "", receipts=_table)
    _allow(
        state,
        "",
        bootstrap_attempt=_count,
        recover_attempt=_count,
        restored_from=_shape(bundle=_text, manifest_sha256=_text),
        garden_history=_list(_table),
    )
    _allow(state["receipts"], "receipts.", instance=_table)
    for retired in state.get("garden_history", []):
        _allow(retired, "garden_history.", agents=_agents)
    _allow(
        state["resources"].get("docker", {}),
        "resources.docker.",
        containers=_table,
        network=_table,
        store=_table,
        garden_captures=_tables,
        garden_exports=_table,
    )
    garden = state.get("garden")
    if garden is None:
        return
    if garden.get("origin") == "added":
        _need(garden, "garden.", add=_phase)
        # garden-add records its default too; install records only a given one.
        _need(garden["options"], "garden.options.", stream=_table)
    _need(
        garden["options"],
        "garden.options.",
        participants=lambda value: (
            isinstance(value, dict) and value != {} and all(map(_text, value.values()))
        ),
        scope=_shape(realm=_text, segments=_list(_table)),
        classification=_text,
        expires_at=_expiry,
    )
    _allow(
        garden["options"],
        "garden.options.",
        listen_address=_address,
        stream=_table,
        tls_hashes=_table,
    )
    _allow(
        garden,
        "garden.",
        tls=_table,
        verification=_tables,
        agents=_agents,
        source=_release,
        previous=_release,
        upgrade=_upgrade,
        backup=_shape(
            id=_text,
            phase=_one_of(*_BACKUP_PHASES),
            snapshot_id=_or_none(_text),
            archive=_text,
            sha256=_or_none(_text),
            generations=_or_none(_table),
        ),
        remove=_shape(phase=_one_of(*_REMOVE_PHASES), delete_data=_flag),
        attach=_shape(
            phase=_text, copy=_text, pre_add_compose=_text, cairn_running=_flag
        ),
        restore=_shape(phase=_text, archive=_text, sha256=_text, snapshot_id=_text),
        upgrades=_list(_shape(id=_text, cold_copy=_or_none(_cold_copy))),
        backups=_list(_shape(id=_text)),
    )


def _agents(value: object) -> bool:
    return isinstance(value, dict) and all(
        isinstance(agent, dict) and _tables(agent.get("operations", {}))
        for agent in value.values()
    )


def check_identity(state: dict[str, Any], name: str) -> None:
    """The fields every command reads, including the removed-mode refusals."""
    try:
        _need(state, "", source=_text, mode=_text, run_id=_text, instance_id=_text)
    except _Damaged as damaged:
        raise _refusal(name, str(damaged)) from None


def check_record(state: dict[str, Any], name: str, purpose: Purpose) -> None:
    """Refuse a record whose fields the command could not read."""
    if purpose != "status":
        try:
            refuse_semantic_record(state)
            refuse_removed_record(state)
        except InstallError:
            # The caller refuses it with the remedy, damaged or not.
            return
    if damaged := damaged_field(state, name, purpose):
        raise _refusal(name, damaged)


def damaged_field(state: dict[str, Any], name: str, purpose: Purpose) -> str | None:
    """The first field purpose cannot read. It names the field only: a damaged
    value may be anything."""
    try:
        if purpose == "blitz":
            _check_resources(state)
            _check_builds(state)
        elif purpose == "rollback":
            _check_rollback(state)
        else:
            _check_status(state, name)
            if purpose == "change":
                _check_rollback(state)
                _check_builds(state)
                _check_change(state)
    except _Damaged as damaged:
        return str(damaged)
    return None


def _refusal(name: str, field: str) -> InstallError:
    return InstallError(
        f"The installer record of {name} is damaged ({field}); nothing was "
        "changed. Inspect its state.json"
    )
