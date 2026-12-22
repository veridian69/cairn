"""Offline lifecycle checks and recoverable, one-time credential capture."""

from __future__ import annotations

import json
from pathlib import Path
from secrets import token_hex
from typing import Any, Protocol
from uuid import uuid4

from cairn_install.core import (
    TOKEN,
    Context,
    InstallError,
    defer_spawn_signals,
    installation_realm,
)
from cairn_install.verification import request

# How long an interrupted minting one-off may take to finish. Its token is
# printed once, so cutting it off after it commits loses the credential.
MINT_FINISH_SECONDS = 30


class Lifecycle(Protocol):
    def lifecycle_argv(self, operation: str) -> list[str]: ...
    def settle_mint(self, wait: float) -> None: ...


def document(raw: str, operation: str, instance_id: str) -> dict[str, Any]:
    try:
        value = json.loads(raw)
    except ValueError as error:
        raise InstallError(
            f"{operation} returned invalid JSON; inspect the retained log"
        ) from error
    if not isinstance(value, dict) or value.get("status") != "ok":
        raise InstallError(f"{operation} did not report status ok")
    if value.get("instance_id") != instance_id:
        raise InstallError(f"{operation} identity differs from the recorded instance")
    if operation != "check-config" and value.get("operation") != operation:
        raise InstallError(f"Unexpected {operation} response")
    return value


def bootstrap(ctx: Context, backend: Lifecycle) -> None:
    """Caller has stopped its own service before taking the catalogue lease."""
    # The runtime refuses `migrate` on PostgreSQL; the store stage ran
    # `store bootstrap` and `store migrate` before this one.
    if ctx.state["steps"].get("store") != "complete":
        raise InstallError(
            "The PostgreSQL store is not provisioned; resume the installation"
        )
    if ctx.state.get("bootstrap_intent") or ctx.state.get("recover_intent"):
        # A killed installer may have left its one-off running. The offline
        # count below proves nothing until that one-off is gone.
        backend.settle_mint(MINT_FINISH_SECONDS)
    document(
        ctx.command(backend.lifecycle_argv("check-config")),
        "check-config",
        ctx.instance_id,
    )
    report = document(
        ctx.command(backend.lifecycle_argv("verify")), "verify", ctx.instance_id
    )
    if "restored_from" in ctx.state:
        restored_credential(ctx, backend, report)
        return
    recorded_capture = ctx.state.get("bootstrap_intent")
    capture = _capture(ctx, "bootstrap")
    credential = ctx.root / "credentials" / "admin.token"
    if credential.exists() or credential.is_symlink():
        ctx.check_file(credential)
        token = ctx.read_secret(credential)
        if not TOKEN.fullmatch(token) or report.get("realm_count") != 1:
            raise InstallError(
                "Recorded credential/catalogue is inconsistent; inspect before resuming"
            )
        capture_key = str(capture.absolute())
        capture_owned = capture_key in ctx.state["owned_files"] or capture_key in (
            ctx.state.get("file_intents", {})
        )
        if not recorded_capture and not capture_owned:
            raise InstallError(
                "Unowned bootstrap capture; refusing to trust credential"
            )
        if not capture.exists() and not capture.is_symlink():
            raise InstallError(
                "Recorded bootstrap capture is missing; files are preserved for recovery",
                "needs_credential_recovery",
            )
        if capture_owned:
            ctx.check_file(capture)
        try:
            captured = document(ctx.read_secret(capture), "bootstrap", ctx.instance_id)
        except InstallError:
            raise InstallError(
                "Recorded bootstrap capture is inconsistent; files are preserved for recovery",
                "needs_credential_recovery",
            ) from None
        if captured.get("realm_id") != "local" or captured.get("token") != token:
            raise InstallError(
                "Recorded bootstrap capture and credential disagree; files are preserved for recovery",
                "needs_credential_recovery",
            )
        return
    payload: dict[str, Any] | None = None
    if capture.exists() or capture.is_symlink():
        if (
            not ctx.state.get("bootstrap_intent")
            and str(capture) not in ctx.state["owned_files"]
        ):
            raise InstallError(
                "Unowned bootstrap capture; refusing to adopt credentials"
            )
        try:
            payload = document(ctx.read_secret(capture), "bootstrap", ctx.instance_id)
        except InstallError:
            if report.get("realm_count") != 0:
                raise InstallError(
                    "Bootstrap may have committed but no complete credential capture survives. "
                    "Data is preserved; follow the documented offline credential recovery procedure.",
                    "needs_credential_recovery",
                ) from None
            # A distinct attempt is safe only after an offline,
            # matching-instance proof of an empty catalogue.
            capture = _next_attempt(ctx, "bootstrap", capture)
    if payload is None:
        if type(report.get("realm_count")) is not int or report["realm_count"] != 0:
            raise InstallError(
                "The catalogue already has a realm but no retained administrator credential. "
                "No bootstrap was attempted. Use the documented credential recovery procedure.",
                "needs_credential_recovery",
            )
        payload = _mint(ctx, backend, "bootstrap", capture, "local-administrator")
    captured_token = payload.get("token")
    if (
        payload.get("realm_id") != "local"
        or not isinstance(captured_token, str)
        or not TOKEN.fullmatch(captured_token)
    ):
        raise InstallError(
            "Bootstrap capture has no valid local administrator credential",
            "needs_credential_recovery",
        )
    ctx.add_secret(captured_token)
    ctx.write_file(credential, captured_token + "\n", secret=True)
    ctx.state["bootstrap_complete"] = True
    ctx.save()
    # Credential value remains exclusively in protected files, never state or logs.


def _capture(ctx: Context, operation: str) -> Path:
    """The recorded private capture of a minting operation, or its first name."""
    capture = ctx.root / "credentials" / f"{operation}.json"
    recorded = ctx.state.get(f"{operation}_intent")
    if recorded:
        candidate = Path(recorded)
        if (
            candidate.parent != capture.parent
            or not candidate.name.startswith(operation)
            or candidate.suffix != ".json"
        ):
            raise InstallError(f"Invalid recorded {operation} capture path")
        capture = candidate
    return capture


def _next_attempt(ctx: Context, operation: str, capture: Path) -> Path:
    """Keep a failed capture for diagnosis; mint again under a distinct name."""
    attempt = int(ctx.state.get(f"{operation}_attempt", 0)) + 1
    ctx.state[f"{operation}_attempt"] = attempt
    return capture.with_name(f"{operation}-{attempt}.json")


def _mint(
    ctx: Context,
    backend: Lifecycle,
    operation: str,
    capture: Path,
    label: str,
    *,
    realm: str = "local",
) -> dict[str, Any]:
    """Record the intent, then mint into a private capture and read it.

    The capture stays for the life of the installation, beside admin.token,
    which holds the same token. Resume adopts a complete one, and after a
    rollback bootstrap compares it with admin.token again. It also keeps the
    identifiers needed to revoke a lost credential.
    """
    ctx.state[f"{operation}_intent"] = str(capture)
    ctx.save()
    try:
        ctx.command(
            backend.lifecycle_argv(operation) + ["--realm", realm, "--label", label],
            private=True,
            stdout_path=capture,
            finish_seconds=MINT_FINISH_SECONDS,
        )
    except BaseException as error:
        # Ending the Compose client does not end its container, which could
        # still commit a principal whose token nobody captures.
        with defer_spawn_signals():
            try:
                backend.settle_mint(0)
            except InstallError as left:
                code = getattr(error, "code", "interrupted")
                raise InstallError(f"{error} {left}".strip(), code) from error
        raise
    return document(ctx.read_secret(capture), operation, ctx.instance_id)


def restored_credential(
    ctx: Context, backend: Lifecycle, report: dict[str, Any]
) -> None:
    """Mint an administrator credential for a restored catalogue.

    The bundle brought its realm, so `cairn bootstrap` never runs: `cairn
    recover` mints a token for a new principal, restored-admin-SUFFIX, recorded
    and captured as bootstrap's is. Recover only ever adds a principal, so,
    as for bootstrap, a capture that cannot be read is minted again only
    once the offline check shows the earlier attempt added none.
    """
    restored = ctx.state["restored_from"]
    realm = installation_realm(ctx.state)
    credential = ctx.root / "credentials" / "admin.token"
    if credential.exists() or credential.is_symlink():
        ctx.check_file(credential)
        if (
            not TOKEN.fullmatch(ctx.read_secret(credential))
            or "admin_principal_id" not in restored
        ):
            raise InstallError(
                "Recorded credential is inconsistent; inspect before resuming"
            )
        return
    capture = _capture(ctx, "recover")
    payload: dict[str, Any] | None = None
    if ctx.state.get("recover_intent"):
        if capture.exists() or capture.is_symlink():
            try:
                payload = document(ctx.read_secret(capture), "recover", ctx.instance_id)
            except InstallError:
                pass
        if payload is None:
            if report.get("principal_count") != restored.get("principals_before"):
                raise InstallError(
                    "cairn recover may have committed but no complete capture "
                    "survives. Data is preserved; mint an administrator by hand "
                    "as the credential recovery procedure describes.",
                    "needs_credential_recovery",
                )
            if capture.exists() or capture.is_symlink():
                capture = _next_attempt(ctx, "recover", capture)
    if payload is None:
        if type(report.get("principal_count")) is not int:
            raise InstallError("verify reported no principal count; resume")
        restored["principals_before"] = report["principal_count"]
        # Principal labels are unique and permanent, and every later backup
        # holds this one, so each restore chooses its own, saved with the
        # intent and reused on every retry.
        restored.setdefault("admin_label", f"restored-admin-{token_hex(4)}")
        payload = _mint(
            ctx, backend, "recover", capture, restored["admin_label"], realm=realm
        )
    token = payload.get("token")
    principal = payload.get("principal_id")
    if (
        payload.get("realm_id") != realm
        or not isinstance(token, str)
        or not TOKEN.fullmatch(token)
        or not isinstance(principal, str)
    ):
        raise InstallError(
            f"Recovery capture has no valid administrator credential for realm {realm}",
            "needs_credential_recovery",
        )
    # Recorded with the file's intent, before admin.token is published.
    restored["admin_principal_id"] = principal
    ctx.write_file(credential, token + "\n", secret=True)


def grant_restored_admin(ctx: Context, token: str) -> None:
    """Give a minted restored-admin the authority first bootstrap gives.

    `cairn recover` grants only grant management, so restored-admin grants
    itself the data operations and audit reading at the realm root, once,
    with a retained key, before the verify stage writes with it.
    """
    restored = ctx.state["restored_from"]
    realm = installation_realm(ctx.state)
    principal = restored.get("admin_principal_id")
    if "admin_grant_id" in restored:
        return
    if "admin_grant_key" not in restored:
        restored["admin_grant_key"] = str(uuid4())
        ctx.save()
    body = {
        "realm_id": realm,
        "grant": {
            "principal_id": principal,
            "realm_id": realm,
            "segments": [],
            "operations": sorted(
                ["retrieve", "ingest", "promote", "invalidate", "audit-read"]
            ),
            "read_clearance": "restricted",
            "write_classifications": ["internal", "public", "restricted"],
            "expires_at": None,
        },
    }
    response = request(
        ctx,
        "/v1/create-grant",
        token,
        data=json.dumps(body, sort_keys=True).encode(),
        key=restored["admin_grant_key"],
    )
    result = response.get("result")
    if (
        response.get("outcome") not in {"committed", "replayed"}
        or not isinstance(result, dict)
        or not isinstance(result.get("grant_id"), str)
    ):
        raise InstallError(
            "Restored administrator grant was not proven committed; resume"
        )
    restored["admin_grant_id"] = result["grant_id"]
    ctx.save()
