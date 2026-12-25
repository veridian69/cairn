"""Shared, visible installation stages and preserving lifecycle recovery."""

from __future__ import annotations

import shlex
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol, cast

from cairn_install.bootstrap import bootstrap, grant_restored_admin
from cairn_install.core import (
    REMOVED_MODES,
    REMOVED_STORES,
    Context,
    InstallError,
    installation_realm,
    recorded_store,
    refuse_removed_record,
    removed_mode_message,
    removed_store_message,
)
from cairn_install.output import features_label
from cairn_install.record import damaged_field
from cairn_install.verification import ingest, ready, validate_ingest, verify_reads

STAGES = (
    ("preflight", "Check prerequisites and ownership"),
    ("garden_files", "Prepare Garden files and participant credentials"),
    ("garden_reconfigure", "Attach Garden to the running Cairn installation"),
    ("prepare", "Prepare runtime and configuration"),
    ("store", "Provision the PostgreSQL store"),
    ("bootstrap", "Verify catalogue and retain administrator credential"),
    ("start", "Start Cairn"),
    ("verify", "Verify identity and exact saved data"),
    ("garden_prepare", "Prepare Garden runtime and configuration"),
    ("garden_import", "Load Garden's data from the backup archive"),
    ("garden_start", "Start Garden"),
    ("garden_verify", "Verify Garden endpoint and participant bindings"),
    ("garden_restart", "Restart Garden and verify the same bindings"),
    ("restart", "Restart and verify the same saved data"),
    ("rollback", "Stop Cairn and preserve its data"),
    ("garden_rollback", "Stop Garden and preserve its data"),
    ("garden_revoke", "Revoke Garden participant credentials and grants"),
    ("garden_detach", "Detach Garden runtime and preserve requested data"),
    ("garden_stage", "Build and check the new Garden release"),
    ("garden_copy", "Stop Garden and take a cold copy of its data"),
    ("garden_swap", "Switch Garden to the selected release, keeping the other"),
    ("garden_restore_data", "Restore Garden data from the cold copy"),
    ("garden_snapshot", "Stop Garden and take a validated snapshot"),
    ("garden_archive", "Write and verify the Garden backup archive"),
)


class Adapter(Protocol):
    @property
    def runtime_python(self) -> str | Path: ...
    def preflight(self) -> None: ...
    def prepare(self) -> None: ...
    def restore_images(self) -> None: ...
    def validate_ownership(self) -> None: ...
    def is_running(self) -> bool: ...
    def start(self) -> None: ...
    def stop(self) -> None: ...
    def restart(self) -> None: ...
    def close(self) -> None: ...
    def rollback(self) -> None: ...
    def check_blitz(self) -> None: ...
    def prove_blitz(self) -> None: ...
    def blitz(self) -> None: ...
    def lifecycle_argv(self, operation: str) -> list[str]: ...
    def settle_mint(self, wait: float) -> None: ...


class StoreAdapter(Protocol):
    def provision_store(self) -> None: ...


class GardenAdapter(Protocol):
    def garden_attach(self) -> None: ...
    def garden_detach(self, *, delete_data: bool) -> None: ...
    def garden_prepare(self) -> None: ...
    def garden_start(self) -> None: ...
    def garden_stop(self) -> None: ...
    def garden_crash(self) -> str | None: ...
    def garden_kept_retention(
        self, *, restore_image: bool = False
    ) -> dict[str, Any] | None: ...
    def garden_open_endpoint(self) -> None: ...
    def garden_close_endpoint(self) -> None: ...

    def garden_stage(self, source: Path) -> dict[str, str]:
        """Build and check source for the recorded upgrade id; return its artefact.

        Docker returns {image, id}. The backend owns the staged image; the
        engine owns upgrade phases and receipts.
        """
        ...

    def garden_copy(self, dest: Path) -> None:
        """Write stopped Garden data to an owned tar at dest; engine records its hash."""
        ...

    def garden_swap(self, artefact: dict[str, str]) -> None:
        """Select artefact, retaining the other release, using the upgrade journal.

        Docker selects the recorded image. Cairn stays unchanged.
        """
        ...

    def garden_restore_data(self, copy: Path) -> None:
        """Restore the validated cold-copy tar while Garden is stopped.

        Move current data aside using the recorded upgrade id and retain that
        path in the journal so retries reuse it. The engine owns phase changes.
        """
        ...

    def garden_forget_detach(self) -> None:
        """Drop an earlier Garden's finished detachment, unsaved."""
        ...

    def garden_held(self) -> list[list[str]]:
        """Request key, kind, principal and ID of what Garden's principals hold."""
        ...

    def garden_has_data(self) -> bool:
        """Whether the Garden volume holds a data directory; read-only."""
        ...

    def garden_principals(self, names: Sequence[str]) -> list[list[str]]:
        """ID, label and kind of the principals Cairn holds for these participants."""
        ...

    def garden_import(self, archive: Path, snapshot_id: str) -> None:
        """Load a checked garden-backup archive before Garden first starts.

        Repeatable: a retry finishes or confirms what an earlier one left.
        """
        ...

    def garden_snapshot(self, name: str) -> str:
        """Take a validated snapshot of stopped Garden; return its snapshot id.

        garden_snapshot(name) returns the existing snapshot whose id ends with
        -<name> if one exists, otherwise creates it; idempotent by name.
        """
        ...

    def garden_export(self, snapshot_id: str, dest: Path) -> None:
        """Export snapshot contents into owned dest directory for engine archiving."""
        ...

    def garden_prune(self, keep: Sequence[dict[str, str]]) -> None:
        """Delete owned Garden release artefacts not in keep; idempotent.

        Called after a completed upgrade with the current and previous
        artefacts. Only artefacts recorded as owned are removed; a missing
        one is not an error. The engine prunes cold copies itself.
        """
        ...

    def garden_snapshot_delete(self, snapshot_id: str) -> None:
        """Delete a staged snapshot after its archive verified; idempotent."""
        ...


def _garden_adapter(adapter: Adapter) -> GardenAdapter:
    return cast(GardenAdapter, adapter)


def kept_retention(
    ctx: Context, *, restore_image: bool = False
) -> dict[str, Any] | None:
    """Settings of the Garden stream this installation holds, or None without one.

    restore_image may build, so pass it only once the source and options passed.
    """
    adapter = backend(ctx)
    try:
        return _garden_adapter(adapter).garden_kept_retention(
            restore_image=restore_image
        )
    finally:
        _close_adapter(adapter)


def holds_garden_data(ctx: Context) -> bool:
    """Whether this installation's Garden volume holds data, with a stream or not."""
    adapter = backend(ctx)
    try:
        return _garden_adapter(adapter).garden_has_data()
    finally:
        _close_adapter(adapter)


def _held_principals(ctx: Context, names: Sequence[str]) -> list[list[str]]:
    """GardenAdapter.garden_principals, for a command that has changed nothing yet."""
    adapter = backend(ctx)
    try:
        return _garden_adapter(adapter).garden_principals(names)
    except InstallError as error:
        error.args = (
            f"Cannot read Cairn's principals: {error}. Nothing was changed. Run "
            f"resume --name {ctx.name}, which starts the installation, then repeat "
            "this command",
        )
        raise
    finally:
        _close_adapter(adapter)


def check_new_participants(ctx: Context, options: dict[str, Any]) -> None:
    """Refuse participants whose principal Cairn holds and this record does not know.

    Cairn never takes a label twice. A Garden removed here left its principals in
    garden_history, to be used again; one from before a restored backup did not.
    """
    new = sorted(set(options["participants"]) - set(_retained_principals(ctx, options)))
    held = {label for _, label, _ in _held_principals(ctx, new)} if new else set()
    if taken := [name for name in new if f"garden-{name}" in held]:
        raise InstallError(
            f"Cairn already holds principals for the participants {', '.join(taken)}, "
            "which this installation did not create. To bring their Garden back, add "
            "--garden-backup with its garden-backup archive; for an empty Garden, use "
            "other participant names. Nothing was changed.",
            "invalid_arguments",
        )


def check_restore_principals(ctx: Context, restore: dict[str, Any]) -> None:
    """Refuse a Garden backup whose principals this Cairn does not hold."""
    held = _held_principals(ctx, sorted(restore["principals"]))
    missing = [
        name
        for name, identifier in sorted(restore["principals"].items())
        if [identifier, f"garden-{name}", "workload"] not in held
    ]
    if missing:
        raise InstallError(
            "This Cairn does not hold the principals of the Garden backup's "
            f"participants {', '.join(missing)}. Install from a Cairn backup taken "
            "after that Garden was added. Nothing was changed.",
            "garden_backup_refused",
        )


def _import_garden(ctx: Context, adapter: GardenAdapter) -> None:
    from cairn_install.garden_backup import restore_copy

    restore = ctx.state["garden"]["restore"]
    adapter.garden_import(restore_copy(ctx), restore["snapshot_id"])
    # stage() saves this with its own status, before Garden first starts: from
    # then on the data is Garden's.
    restore["phase"] = "complete"


def _garden_add_incomplete(garden: dict[str, Any]) -> bool:
    return (
        garden.get("origin") == "added"
        and garden.get("add", {}).get("phase") != "complete"
    )


def _first_install_incomplete(state: dict[str, Any]) -> bool:
    """Whether the installation, with the Garden it was made with, never finished.

    Rollback also takes a finished one out of "verified"; its restart stage,
    the last one, stays complete.
    """
    return (
        state["garden"].get("origin") != "added"
        and state["status"] not in {"verified", "blitzing"}
        and state.get("verified_recheck") is not True
        and state["steps"].get("restart") != "complete"
    )


def _garden_pending(ctx: Context) -> str | None:
    """Return recovery advice for an in-flight upgrade or backup, without writes."""
    garden = ctx.state.get("garden", {})
    for operation in ("upgrade", "backup"):
        recorded = garden.get(operation)
        if isinstance(recorded, dict) and recorded.get("phase") != "complete":
            return (
                f"Garden {operation} is in progress; "
                f"run garden-{operation} --name {ctx.name} again"
            )
    return None


def _check_garden_endpoint(ctx: Context, adapter: GardenAdapter) -> None:
    from cairn_install import garden

    try:
        adapter.garden_open_endpoint()
        garden.verify(ctx)
    except InstallError as error:
        garden.explain_crash(error, adapter.garden_crash)
        raise
    finally:
        adapter.garden_close_endpoint()


def _verify_garden(ctx: Context, adapter: GardenAdapter) -> None:
    from cairn_install import garden

    _check_garden_endpoint(ctx, adapter)
    garden.profiles(ctx)


def _restart_garden(ctx: Context, adapter: GardenAdapter) -> None:
    """Restart Garden alone; Cairn keeps its generation and the same bindings."""
    adapter.garden_stop()
    adapter.garden_start()
    _verify_garden(ctx, adapter)


def backend(ctx: Context) -> Adapter:
    # open_context already refused a removed mode; never let one, or any
    # other mode, fall through to the Docker backend below.
    refuse_removed_record(ctx.state)
    if ctx.mode != "docker":
        raise InstallError(f"Unknown installation mode {ctx.mode!r}")
    from cairn_install.docker import Backend

    return Backend(ctx)


def _close_adapter(adapter: Adapter) -> None:
    close = getattr(adapter, "close", None)
    if close is not None:
        close()


def stage(ctx: Context, key: str, action: Callable[[], object]) -> None:
    # Every persisted stage is part of the operator-facing protocol. Refuse a
    # programmer typo instead of leaking an internal identifier into output.
    title = dict(STAGES)[key]
    ctx.note(f"\n=== {title} ===")
    ctx.state["steps"][key] = "running"
    ctx.state["current_stage"] = key
    ctx.save()
    action()
    ctx.state["steps"][key] = "complete"
    ctx.save()
    ctx.note(f"[OK] {title}")


def _garden_server_status(ctx: Context) -> dict[str, Any]:
    """A garden-server record made by Cairn 2.x, read from the record alone.

    It names the admin token file but never reads it.
    """
    server = ctx.state.get("server")
    cairn = server.get("cairn") if isinstance(server, dict) else None
    garden = ctx.state.get("garden")
    options = garden.get("options") if isinstance(garden, dict) else None
    if (
        not isinstance(server, dict)
        or not isinstance(cairn, dict)
        or not isinstance(garden, dict)
        or not isinstance(options, dict)
    ):
        raise InstallError("Garden server record is invalid")
    installed = server.get("installed")
    remove = garden.get("remove")
    return {
        "name": ctx.name,
        "mode": ctx.mode,
        "status": ctx.state["status"],
        "instance_id": cairn.get("instance_id"),
        "features": "Garden server",
        "endpoint": cairn.get("url"),
        "steps": ctx.state["steps"],
        "state": str(ctx.directory / "state.json"),
        "log": str(ctx.directory / "commands.log"),
        "credential_file": cairn.get("admin_token_file"),
        "garden_endpoint": options.get("endpoint"),
        "garden": {
            "origin": "server",
            "remove_phase": remove.get("phase") if isinstance(remove, dict) else None,
            **upgrade_status(garden),
        },
        "server": {
            "cairn": cairn,
            "account": server.get("account"),
            "installed": dict(installed) if isinstance(installed, dict) else {},
            "backup_hook": server.get("backup_hook"),
        },
        "mode_removed": removed_mode_message(ctx.state),
        "note": "Recorded result; status does not probe the host or installed files.",
    }


def status_install(ctx: Context) -> dict[str, Any]:
    if ctx.mode == "garden-server":
        return _garden_server_status(ctx)
    endpoint = f"http://127.0.0.1:{ctx.port}"
    # A Kubernetes record made by Cairn 2.x stays readable: its endpoint is
    # the recorded port-forward command, built from the record alone.
    if ctx.mode == "kubernetes":
        kubernetes = ctx.state.get("kubernetes")
        if not isinstance(kubernetes, dict):
            raise InstallError("Kubernetes transport record is missing")
        context = kubernetes.get("context")
        namespace = kubernetes.get("namespace")
        if (
            not isinstance(context, str)
            or not context
            or any(char.isspace() for char in context)
            or not isinstance(namespace, str)
            or not namespace
            or any(char.isspace() for char in namespace)
        ):
            raise InstallError("Kubernetes transport record is invalid")
        endpoint = shlex.join(
            [
                "kubectl",
                "--context",
                context,
                "--namespace",
                namespace,
                "port-forward",
                "service/cairn",
                f"{ctx.port}:8000",
            ]
        )
    result = {
        "name": ctx.name,
        "mode": ctx.mode,
        "status": ctx.state["status"],
        "instance_id": ctx.instance_id,
        "features": features_label(ctx.semantic, "garden" in ctx.state),
        "endpoint": endpoint,
        "steps": ctx.state["steps"],
        "state": str(ctx.directory / "state.json"),
        "log": str(ctx.directory / "commands.log"),
        "credential_file": str(ctx.root / "credentials" / "admin.token"),
        "note": "Recorded result; status does not probe the live service.",
    }
    if "garden_unrevoked" in ctx.state:
        result["garden_unrevoked"] = ctx.state["garden_unrevoked"]
    if ctx.mode in REMOVED_MODES:
        result["mode_removed"] = removed_mode_message(ctx.state)
    if ctx.mode == "docker":
        # A Docker record written before --store existed is a SQLite installation.
        store = recorded_store(ctx.state)
        if store not in ("sqlite", "postgres"):
            raise InstallError("Recorded catalogue store is invalid")
        result["store"] = store
        if store in REMOVED_STORES:
            result["store_removed"] = removed_store_message(ctx.state)
    if "garden" in ctx.state:
        garden = ctx.state["garden"]
        options = garden["options"]
        result["garden_endpoint"] = options["endpoint"]
        result["garden_profiles"] = str(ctx.root / "garden" / "profiles")
        result["garden"] = {
            "enabled": True,
            "origin": "added" if garden.get("origin") == "added" else "installed",
            "verification": ctx.state["steps"].get("garden_verify", "not_checked"),
            "data_policy": "Restart and rollback preserve Garden data; blitz deletes it.",
        }
        from .garden import recorded_cidrs_warning

        if warning := recorded_cidrs_warning(ctx.state):
            result["garden"]["warning"] = warning
        result["garden"].update(upgrade_status(garden))
        if isinstance(garden.get("backup"), dict):
            result["garden"]["backup_phase"] = garden["backup"]["phase"]
        if garden.get("backups"):
            last_backup = garden["backups"][-1]
            result["garden"]["last_backup"] = {
                key: last_backup[key]
                for key in ("archive", "sha256", "at", "snapshot_id")
            }
        if isinstance(options.get("expires_at"), str):
            result["garden"]["expires_at"] = options["expires_at"]
            result["garden"]["days_left"] = _days_left(options["expires_at"])
        if "add" in garden:
            result["garden"]["add_phase"] = garden["add"]["phase"]
        if "remove" in garden:
            result["garden"]["remove_phase"] = garden["remove"]["phase"]
    restored = ctx.state.get("restored_from")
    if isinstance(restored, dict):
        result["restored_from"] = {
            key: restored.get(key)
            for key in (
                "bundle",
                "manifest_sha256",
                "created_at",
                "restore_run_id",
                "admin_label",
            )
        }
        if "realm" in restored:
            result["restored_from"]["realm"] = installation_realm(ctx.state)
        if "unreadable_texts" in restored:
            result["restored_from"]["unreadable_texts"] = restored["unreadable_texts"]
    pending = ctx.pending_replacements()
    if pending:
        result["pending_replacements"] = pending
    return result


def upgrade_status(garden: dict[str, Any]) -> dict[str, Any]:
    """Recorded release-change fields, shared by every Garden mode's status."""
    result: dict[str, Any] = {}
    source = garden.get("source")
    if isinstance(source, dict) and "version" in source:
        result["version"] = source["version"]
    previous = garden.get("previous")
    if isinstance(previous, dict):
        result["previous_version"] = previous["version"]
    if isinstance(garden.get("upgrade"), dict):
        result["upgrade_phase"] = garden["upgrade"]["phase"]
    upgrades = garden.get("upgrades", [])
    if upgrades:
        last = upgrades[-1]
        result["last_upgrade"] = {
            "from": last["from_version"],
            "to": last["to_version"],
            "at": last["at"],
            "data_choice": last["data_choice"],
            "cold_copy": last["cold_copy"],
        }
    copies = {
        entry["cold_copy"]["path"]: entry["cold_copy"]
        for entry in upgrades
        if entry.get("cold_copy")
    }
    result["cold_copies"] = list(copies.values())[-2:]
    return result


def _days_left(expires_at: str) -> int:
    """Whole days until expiry; negative once the authority has closed."""
    expiry = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
    return (expiry - datetime.now(UTC)).days


def run_install(ctx: Context) -> dict[str, Any]:
    if pending := _garden_pending(ctx):
        raise InstallError(pending)
    if ctx.state["status"] == "blitzing":
        raise InstallError("This instance is being deleted; run blitz again to finish")
    adapter = backend(ctx)
    try:
        return _run_install(ctx, adapter)
    finally:
        try:
            _close_adapter(adapter)
        except InstallError as error:
            if ctx.state["status"] == "verified":
                ctx.state["verified_recheck"] = True
            ctx.state["status"] = "failed"
            ctx.state["last_error"] = ctx.redact(str(error))
            ctx.save()
            raise


def _run_install(ctx: Context, adapter: Adapter) -> dict[str, Any]:
    from cairn_install import garden

    garden_adapter = _garden_adapter(adapter) if "garden" in ctx.state else None
    previously_verified = (
        ctx.state["status"] == "verified" or ctx.state.get("verified_recheck") is True
    )
    adding = garden_adapter is not None and _garden_add_incomplete(ctx.state["garden"])
    if adding and not previously_verified:
        raise InstallError("Garden add needs a verified installation; it cannot resume")
    if previously_verified:
        ctx.state["verified_recheck"] = True
    ctx.state["status"] = "installing"
    ctx.save()
    try:

        def preflight() -> None:
            adapter.validate_ownership()
            adapter.preflight()

        def settle_garden(token: str) -> None:
            if "garden_unrevoked" in ctx.state:
                garden.revoke(ctx, token, _garden_adapter(adapter).garden_held)
            if garden_adapter is not None:
                garden.enrol(ctx, token)

        stage(ctx, "preflight", preflight)
        if garden_adapter is not None:
            stage(ctx, "garden_files", lambda: garden.prepare(ctx))
        if previously_verified:
            receipt = ctx.state["receipts"].get("ingest")
            if not isinstance(receipt, dict):
                raise InstallError(
                    "Verified installation has no retained ingest receipt"
                )
            validate_ingest(receipt)
            if adding and garden_adapter is not None:
                stage(ctx, "garden_reconfigure", garden_adapter.garden_attach)

            def start() -> None:
                if not adding:
                    adapter.restore_images()
                adapter.start()

            # Starting is idempotent and reconciles stopped persistent services.
            # Reuse the saved proof: never bootstrap or submit another write here.
            stage(ctx, "start", start)

            def verify_saved() -> None:
                token = ready(ctx)
                verify_reads(ctx, str(adapter.runtime_python), receipt)
                settle_garden(token)

            stage(ctx, "verify", verify_saved)
        else:
            stage(ctx, "prepare", adapter.prepare)
            stage(ctx, "store", cast(StoreAdapter, adapter).provision_store)

            def establish() -> None:
                adapter.validate_ownership()
                if garden_adapter is not None:
                    garden_adapter.garden_stop()
                if adapter.is_running():
                    adapter.stop()
                bootstrap(ctx, adapter)

            stage(ctx, "bootstrap", establish)
            stage(ctx, "start", adapter.start)

            def verify() -> None:
                token = ready(ctx)
                if "restored_from" in ctx.state:
                    grant_restored_admin(ctx, token)
                receipt = ingest(ctx, token)
                verify_reads(ctx, str(adapter.runtime_python), receipt)
                settle_garden(token)

            stage(ctx, "verify", verify)

        if garden_adapter is not None:
            stage(ctx, "garden_prepare", garden_adapter.garden_prepare)
            restore = ctx.state["garden"].get("restore")
            if restore is not None:
                from cairn_install.garden_backup import discard_restore

                if restore["phase"] != "complete":
                    stage(
                        ctx,
                        "garden_import",
                        lambda: _import_garden(ctx, garden_adapter),
                    )
                discard_restore(ctx)
            stage(ctx, "garden_start", garden_adapter.garden_start)
            stage(ctx, "garden_verify", lambda: _verify_garden(ctx, garden_adapter))
            if adding:
                stage(
                    ctx, "garden_restart", lambda: _restart_garden(ctx, garden_adapter)
                )

        if not previously_verified:

            def restart() -> None:
                if garden_adapter is not None:
                    garden_adapter.garden_stop()
                adapter.restart()
                ready(ctx)
                verify_reads(
                    ctx,
                    str(adapter.runtime_python),
                    ctx.state["receipts"]["ingest"],
                )
                if garden_adapter is not None:
                    garden_adapter.garden_start()
                    _verify_garden(ctx, garden_adapter)

            stage(ctx, "restart", restart)
        if adding:
            ctx.state["garden"]["add"]["phase"] = "complete"
        ctx.state["status"] = "verified"
        ctx.state.pop("verified_recheck", None)
        ctx.state.pop("last_error", None)
        ctx.save()
        ctx.note(
            '"status": "verified" — authenticated identity, exact Attic bytes'
            " and restart retention passed."
        )
        return status_install(ctx)
    except (InstallError, KeyboardInterrupt) as error:
        if ctx.state["status"] == "verified":
            ctx.state["verified_recheck"] = True
        ctx.state["status"] = (
            "interrupted" if isinstance(error, KeyboardInterrupt) else "failed"
        )
        ctx.state["last_error"] = ctx.redact(str(error))
        ctx.save()
        recovery = error.recovery if isinstance(error, InstallError) else None
        ctx.note(
            "Installation stopped; "
            + (
                recovery
                or "state, data and credentials are retained. Use resume with the same name, or rollback to stop owned services."
            )
        )
        raise


def rollback_install(ctx: Context) -> dict[str, Any]:
    if pending := _garden_pending(ctx):
        raise InstallError(pending)
    if ctx.state["status"] == "blitzing":
        raise InstallError("This instance is being deleted; run blitz again to finish")
    if "remove" in ctx.state.get("garden", {}):
        raise InstallError(_garden_remove_pending(ctx))
    adapter = backend(ctx)
    try:
        adapter.validate_ownership()
        stage(ctx, "rollback", adapter.rollback)
        _close_adapter(adapter)
        # An incomplete Garden add resumes from its retained verified proof.
        if "garden" in ctx.state and _garden_add_incomplete(ctx.state["garden"]):
            ctx.state["verified_recheck"] = True
        else:
            ctx.state.pop("verified_recheck", None)
        ctx.state.pop("last_error", None)
        ctx.state["status"] = "rolled_back"
        ctx.save()
        ctx.note(
            "Rollback stopped owned services. Data, volumes, credentials and configuration are retained; resume can reuse them."
        )
        if damaged := damaged_field(ctx.state, ctx.name, "status"):
            # Stopping never read it, so the rollback still stands.
            ctx.note(
                f"The installer record is damaged ({damaged}), so only the result "
                "of the rollback is shown. Repair state.json before resume."
            )
            return {
                "name": ctx.name,
                "status": ctx.state["status"],
                "state": str(ctx.directory / "state.json"),
            }
        return status_install(ctx)
    except (InstallError, KeyboardInterrupt) as error:
        ctx.state["status"] = (
            "interrupted" if isinstance(error, KeyboardInterrupt) else "failed"
        )
        ctx.state["last_error"] = ctx.redact(str(error))
        ctx.save()
        raise


def _garden_remove_pending(ctx: Context) -> str:
    return f"Garden removal is in progress; run garden-remove --name {ctx.name} again"


def add_garden(
    ctx: Context, options: dict[str, Any], restore: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Journal the Garden add before any side effect, then run its verified flow.

    restore is a checked Garden backup: its principals are adopted, not created.
    """
    from cairn_install import garden

    if pending := _garden_pending(ctx):
        raise InstallError(pending)
    if ctx.state["status"] != "verified":
        raise InstallError("Garden add needs a verified installation; run resume first")
    if "garden" in ctx.state:
        raise InstallError("Garden is already managed")
    if ctx.mode != "docker":
        raise InstallError("Garden add supports docker installations")
    ctx.state["garden"] = {
        "options": options,
        "origin": "added",
        "add": {"phase": "recorded"},
        "source": {
            "path": str(ctx.source),
            "garden_fingerprint": garden.garden_fingerprint(ctx.source),
            "version": garden.source_version(ctx.source),
        },
        "agents": _retained_principals(ctx, options),
    }
    # An earlier Garden's stages say nothing about this one.
    for key in [key for key in ctx.state["steps"] if key.startswith("garden_")]:
        del ctx.state["steps"][key]
    if restore is not None:
        ctx.state["garden"]["restore"] = restore
        ctx.state["garden"]["agents"] = {
            name: {"adopted": identifier}
            for name, identifier in restore["principals"].items()
        }
    ctx.save()
    return run_install(ctx)


def _retained_principals(
    ctx: Context, options: dict[str, Any]
) -> dict[str, dict[str, Any]]:
    """Reuse principals a removed Garden left dormant; Cairn refuses their labels again.

    Removal revokes credentials and grants but keeps principals, so a re-add
    carries over only the create-principal operation. A committed receipt is
    reused as is; a request whose response was lost keeps its key, so Cairn
    replays the original creation. A principal adopted from a Garden backup has
    no creation here, so its ID is carried over. Enrolment then issues a fresh
    credential and grant.
    """
    agents: dict[str, dict[str, Any]] = {}
    for record in reversed(ctx.state.get("garden_history", [])):
        for name, agent in record.get("agents", {}).items():
            if name not in options["participants"] or name in agents:
                continue
            if "adopted" in agent:
                agents[name] = {"adopted": agent["adopted"]}
                continue
            created = agent.get("operations", {}).get("create-principal")
            if isinstance(created, dict) and {"key", "body"} <= set(created):
                agents[name] = {"operations": {"create-principal": dict(created)}}
    return agents


def check_garden_remove(ctx: Context, *, delete_data: bool) -> None:
    """Refuse a garden-remove request without writing anything.

    delete_data may only move from kept to deleted, and only before detachment
    starts; from then on the backend's recorded choice is final.
    """
    if pending := _garden_pending(ctx):
        raise InstallError(pending)
    if ctx.state["status"] == "blitzing":
        raise InstallError("This instance is being deleted; run blitz again to finish")
    recorded = ctx.state.get("garden")
    if not isinstance(recorded, dict):
        if "garden_unrevoked" not in ctx.state:
            raise InstallError("Garden is not managed by this installation")
        if delete_data and not ctx.state["garden_history"][-1]["remove"]["delete_data"]:
            raise InstallError(
                "Garden was already removed keeping its data; run garden-remove "
                "without --delete-data to finish"
            )
        if ctx.state["status"] != "verified":
            raise InstallError(
                f"Cairn is not verified; run resume --name {ctx.name} first"
            )
        return  # finish_revocation has work left.
    if ctx.mode != "docker":
        raise InstallError("Garden removal supports docker installations")
    remove = recorded.get("remove")
    if remove is None:
        # An add with a Garden backup can be given up at any point: Cairn holds its
        # principals already, so nothing it created stands in the way of another.
        if _garden_add_incomplete(recorded) and "restore" not in recorded:
            raise InstallError(
                f"Garden add is incomplete; run resume --name {ctx.name} first"
            )
        return
    if remove["delete_data"] and not delete_data:
        raise InstallError(
            "Garden removal already recorded --delete-data; rerun with --delete-data"
        )
    if delete_data and not remove["delete_data"] and remove["phase"] == "detached":
        raise InstallError(
            "Garden was already detached keeping its data; it cannot be deleted now"
        )
    if delete_data != remove["delete_data"] and remove["phase"] == "detaching":
        # The backend journals its own choice when detachment starts.
        raise InstallError(
            "Garden detachment already started "
            + ("deleting" if remove["delete_data"] else "keeping")
            + " its data; rerun garden-remove with the same choice"
        )


def remove_garden(ctx: Context, *, delete_data: bool) -> dict[str, Any]:
    """Stop Garden, revoke its grants, detach it, then archive its record.

    The recorded remove phase makes a rerun continue after any interruption.
    Revocation and detachment can both be repeated.
    """
    from cairn_install import garden
    from cairn_install.garden_backup import discard_restore

    check_garden_remove(ctx, delete_data=delete_data)
    recorded: dict[str, Any] = ctx.state["garden"]
    remove = recorded.get("remove")
    adapter = backend(ctx)
    garden_adapter = _garden_adapter(adapter)
    if remove is None:
        # Left if this Garden was never attached; saved with the new removal, so
        # that a rerun of this one finds its own detachment.
        garden_adapter.garden_forget_detach()
        remove = {"phase": "stopping", "delete_data": delete_data}
        recorded["remove"] = remove
    elif delete_data:
        remove["delete_data"] = True
    ctx.save()
    try:
        garden_adapter.garden_stop()
        stage(ctx, "start", adapter.start)
        token = ready(ctx)
        if remove["phase"] == "stopping":
            stage(
                ctx,
                "garden_revoke",
                lambda: garden.revoke(ctx, token, garden_adapter.garden_held),
            )
            remove["phase"] = "revoked"
            ctx.save()
        if remove["phase"] == "revoked":
            remove["phase"] = "detaching"
            ctx.save()
        if remove["phase"] == "detaching":
            stage(
                ctx,
                "garden_detach",
                lambda: garden_adapter.garden_detach(
                    delete_data=bool(remove["delete_data"])
                ),
            )
            remove["phase"] = "detached"
            ctx.save()

        def verify_retained() -> None:
            receipt = ctx.state["receipts"].get("ingest")
            if not isinstance(receipt, dict):
                raise InstallError(
                    "Verified installation has no retained ingest receipt"
                )
            token = ready(ctx)
            verify_reads(ctx, str(adapter.runtime_python), receipt)
            # Look again, whatever phase this run began in. Cairn may still have been
            # working on a killed installer's request the first time; the process
            # that did ended when detachment recreated its container.
            garden.revoke(ctx, token, garden_adapter.garden_held)

        stage(ctx, "verify", verify_retained)
        _close_adapter(adapter)
        discard_restore(ctx)
        archived = {**recorded, "removed_at": _utc_timestamp()}
        ctx.state.setdefault("garden_history", []).append(archived)
        del ctx.state["garden"]
        ctx.note(
            "Garden data was deleted as requested."
            if remove["delete_data"]
            else "Garden data was kept; --delete-data deletes it when removing."
        )
        ctx.state["status"] = "verified"
        ctx.state.pop("verified_recheck", None)
        ctx.state.pop("last_error", None)
        ctx.save()
    except (InstallError, KeyboardInterrupt) as error:
        ctx.state["status"] = (
            "interrupted" if isinstance(error, KeyboardInterrupt) else "failed"
        )
        ctx.state["last_error"] = ctx.redact(str(error))
        ctx.save()
        raise
    return status_install(ctx)


def finish_revocation(ctx: Context) -> dict[str, Any]:
    """garden-remove once Garden is gone but something it issued may be live."""
    from cairn_install import garden

    adapter = backend(ctx)
    try:
        adapter.start()
        garden.revoke(ctx, ready(ctx), _garden_adapter(adapter).garden_held)
    finally:
        _close_adapter(adapter)
    return status_install(ctx)


def _utc_timestamp() -> str:
    # Same shape as Garden's expires_at, so archived records read consistently.
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def check_blitz(ctx: Context) -> None:
    """Refuse, from the record alone, one that blitz could not act on."""
    adapter = backend(ctx)
    try:
        adapter.check_blitz()
    finally:
        _close_adapter(adapter)


def blitz_install(ctx: Context) -> dict[str, Any]:
    from cairn_install.destruction import check_instance_tree, remove_instance_files

    check_instance_tree(ctx)
    result = {"name": ctx.name, "instance_id": ctx.instance_id, "status": "deleted"}
    adapter = backend(ctx)
    try:
        if ctx.state.get("blitz_phase") != "resources_removed":
            # From the next save on, resume and rollback refuse the installation.
            adapter.prove_blitz()
        ctx.state["status"] = "blitzing"
        ctx.save()
        if ctx.state.get("blitz_phase") != "resources_removed":
            ctx.note("\n=== Remove owned services and storage permanently ===")
            adapter.blitz()
            ctx.state["blitz_phase"] = "resources_removed"
            ctx.save()
        ctx.note(f"Remove instance files, credentials, logs and state: {ctx.directory}")
        remove_instance_files(ctx)
        return result
    finally:
        _close_adapter(adapter)
