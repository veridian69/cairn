"""Command-line entry point for guided installation and recovery."""

from __future__ import annotations

import argparse
import hashlib
import os
import platform
import re
import signal
import stat
import sys
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from types import FrameType
from typing import Any, Never

from .core import (
    LEGACY_STORE,
    NAME,
    REMOVED_MODES,
    REMOVED_STORES,
    Context,
    InstallError,
    installation_realm,
    open_context,
    open_read_context,
    refuse_removed_record,
    refuse_semantic_record,
)
from .output import (
    emit,
    features_label,
    paint,
    settle_output,
    take_lost_output,
)

DEFAULT_PORT = 8000
# Docker Compose is the only installation mode; --mode stays so that existing
# scripts passing --mode docker keep working.
MODES = ("docker",)
DEFAULT_MODE = "docker"
# PostgreSQL is the only store; --store stays so that existing scripts
# passing --store postgres keep working. A Docker record written before
# --store existed has no "store" field and is a SQLite installation
# (core.LEGACY_STORE): that reading is fixed, and such a record is refused.
STORES = ("postgres",)
DEFAULT_STORE = "postgres"
FINGERPRINT_FILES = (
    "pyproject.toml",
    "uv.lock",
    "Dockerfile",
    ".dockerignore",
    "README.md",
    "LICENSE.md",
    "LICENSE-Apache-2.0.txt",
    "NOTICE.md",
    "deploy/images.lock",
    "deploy/kustomize/rendered/kubernetes.yaml",
    # Both renders were removed from the tree (kubernetes-retrieval.yaml with
    # Graphiti, kubernetes.yaml with the Kubernetes path in v3.0.0) and kept
    # here: a record made by Cairn 2.x is verified by hashing its own checkout
    # with this list, so dropping an entry would refuse every such record.
    # Absent files are skipped. Never remove an entry from this tuple.
    "deploy/kustomize/rendered/kubernetes-retrieval.yaml",
    "integrations/codex/cairn-memory/SKILL.md",
    "integrations/claude/cairn-memory/SKILL.md",
    "garden/go.mod",
    "garden/go.sum",
    "garden/main.go",
    "garden/Dockerfile",
)
FINGERPRINT_TREES = (
    "src/cairn",
    "src/cairn_install",
    "scripts",
    "garden/cmd",
    "garden/internal",
    "garden/scripts",
)


class ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        raise InstallError(message, "invalid_arguments")


def _mode_argument(value: str) -> str:
    if value in REMOVED_MODES:
        raise argparse.ArgumentTypeError(
            f"mode {value} was removed in v3.0.0; docker is the only mode"
        )
    return value


def _store_argument(value: str) -> str:
    if value in REMOVED_STORES:
        raise argparse.ArgumentTypeError(
            f"store {value} was removed in v3.0.0; postgres is the only store"
        )
    return value


@contextmanager
def _termination_handlers() -> Iterator[None]:
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    installed: list[tuple[signal.Signals, Any]] = []

    def interrupt(_number: int, _frame: FrameType | None) -> None:
        raise KeyboardInterrupt

    try:
        for number in (signal.SIGTERM, signal.SIGHUP):
            previous = signal.getsignal(number)
            signal.signal(number, interrupt)
            installed.append((number, previous))
        yield
    finally:
        for number, previous in reversed(installed):
            signal.signal(number, previous)


_DEFAULT_STATE_ROOT = Path("~/.local/state/cairn-install")


def _absolute_safe_path(value: Path, *, purpose: str) -> Path:
    candidate = value.expanduser()
    if not candidate.is_absolute():
        candidate = Path.cwd() / candidate
    current = Path(candidate.anchor)
    for part in candidate.parts[1:]:
        current /= part
        try:
            info = current.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode):
            raise InstallError(f"{purpose} path contains a symlink: {current}")
    return candidate.absolute()


def validate_source(value: Path) -> Path:
    source = _absolute_safe_path(value, purpose="Source")
    if str(source) == "/mnt" or str(source).startswith("/mnt/"):
        raise InstallError("Source must be on a native Linux filesystem, not /mnt.")
    if not source.is_dir():
        raise InstallError(f"Source checkout is not a directory: {source}")
    for relative in (Path("pyproject.toml"), Path("src/cairn")):
        target = source / relative
        if not target.exists():
            raise InstallError(f"Source checkout is missing {relative}: {source}")
    return source


def _fingerprint_paths(source: Path, *, exclude_garden: bool = False) -> list[Path]:
    paths: list[Path] = []
    for relative in FINGERPRINT_FILES:
        if exclude_garden and relative.startswith("garden/"):
            continue
        candidate = source / relative
        if candidate.exists():
            paths.append(candidate)
    for relative in FINGERPRINT_TREES:
        if exclude_garden and relative.startswith("garden/"):
            continue
        root = source / relative
        if not root.exists():
            continue
        if root.is_symlink():
            raise InstallError(f"Install source contains a symlink: {root}")
        for candidate in root.rglob("*"):
            if candidate.is_symlink():
                raise InstallError(f"Install source contains a symlink: {candidate}")
            if candidate.is_file() and "__pycache__" not in candidate.parts:
                paths.append(candidate)
    return sorted(paths, key=lambda item: item.relative_to(source).as_posix())


def source_fingerprint(source: Path, *, exclude_garden: bool = False) -> str:
    """Hash stable, installation-relevant source content without invoking Git."""
    source = validate_source(source)
    digest = hashlib.sha256()
    for path in _fingerprint_paths(source, exclude_garden=exclude_garden):
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise InstallError(f"Install source is not a regular file: {path}")
        relative = path.relative_to(source).as_posix().encode()
        digest.update(len(relative).to_bytes(4, "big"))
        digest.update(relative)
        with path.open("rb") as stream:
            while block := stream.read(1024 * 1024):
                digest.update(block)
    return digest.hexdigest()


def cairn_fingerprint(state: Mapping[str, Any]) -> str:
    """Return the retained Cairn digest for this record's fingerprint scope.

    Garden upgrade records set source_fingerprint_scope to excluding_garden
    and save cairn_fingerprint before changing Garden. The original full
    source_fingerprint stays unchanged because Docker image tags depend on it.
    """
    scoped = state.get("source_fingerprint_scope") == "excluding_garden"
    key = "cairn_fingerprint" if scoped else "source_fingerprint"
    value = state.get(key)
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise InstallError(f"Recorded {key} is missing or invalid")
    return value


def _assert_cairn_source(ctx: Context, source: Path) -> None:
    """Check the immutable source path and the record's retained Cairn scope."""
    _assert_immutable(ctx.state, {"source": str(source)})
    scoped = ctx.state.get("source_fingerprint_scope") == "excluding_garden"
    key = "cairn_fingerprint" if scoped else "source_fingerprint"
    _assert_immutable(
        {key: cairn_fingerprint(ctx.state)},
        {key: source_fingerprint(source, exclude_garden=scoped)},
    )


def _parser() -> ArgumentParser:
    parser = ArgumentParser(
        prog="cairn-install",
        description="Guided Cairn installer with resumable, preserving recovery.",
    )
    parser.add_argument(
        "operation",
        nargs="?",
        choices=(
            "install",
            "status",
            "resume",
            "rollback",
            "blitz",
            "ls",
            "garden-add",
            "garden-remove",
            "garden-upgrade",
            "garden-backup",
            "rehearse-restore",
        ),
        default="install",
    )
    parser.add_argument(
        "--mode",
        type=_mode_argument,
        choices=MODES,
        help="installation mode; docker, the default, is the only mode",
    )
    parser.add_argument(
        "--store",
        type=_store_argument,
        choices=STORES,
        help="catalogue store; postgres, the default, is the only store",
    )
    parser.add_argument("--name")
    parser.add_argument("--port", type=int)
    parser.add_argument(
        "--garden-config",
        type=Path,
        help="Enable managed Garden using an explicit HTTPS/TLS configuration JSON file",
    )
    parser.add_argument(
        "--garden-backup",
        type=Path,
        metavar="ARCHIVE",
        help="with garden-add, bring back the Garden a garden-backup archive holds",
    )
    parser.add_argument("--state-root", type=Path, default=_DEFAULT_STATE_ROOT)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--non-interactive", action="store_true")
    parser.add_argument(
        "--yes",
        action="store_true",
        help="confirm blitz, install --restore-from, garden-add, garden-remove, "
        "garden-upgrade or garden-backup without a prompt",
    )
    parser.add_argument(
        "--delete-data",
        action="store_true",
        help="with garden-remove, also permanently delete Garden's retained data",
    )
    parser.add_argument("--rollback", action="store_true")
    parser.add_argument("--restore-data", action="store_true")
    parser.add_argument("--keep-data", action="store_true")
    parser.add_argument("--output", type=Path)
    parser.add_argument(
        "--restore-from",
        type=Path,
        metavar="BUNDLE",
        help="with install, create the installation from a PostgreSQL backup bundle",
    )
    parser.add_argument(
        "--restore-realm",
        metavar="NAME",
        help="recover the administrator in this bundle realm; required for multiple realms",
    )
    parser.add_argument(
        "--attest-trusted-source",
        action="store_true",
        help="with --restore-from or rehearse-restore, state that the bundle is this instance's own backup "
        "and stayed in your custody",
    )
    parser.add_argument(
        "--accept-unreadable-texts",
        action="store_true",
        help="with --restore-from or rehearse-restore, restore a bundle in which some "
        "stored texts (fact bodies and reasons) cannot be read, and report how many",
    )
    parser.add_argument(
        "--bundle",
        type=Path,
        help="with rehearse-restore, the absolute path of the backup bundle to try with "
        "this release, in a spare database that is removed again",
    )
    parser.add_argument(
        "--remove-leftovers",
        action="store_true",
        help="with rehearse-restore, only remove what a killed rehearsal left",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="show detailed commands, command output and the full result",
    )
    return parser


def _required(
    value: str | None, flag: str, prompt: str, *, non_interactive: bool
) -> str:
    if value:
        return value
    if non_interactive:
        raise InstallError(
            f"{flag} is required in non-interactive mode", "invalid_arguments"
        )
    answer = input(prompt).strip()
    if not answer:
        raise InstallError(f"{flag} is required", "invalid_arguments")
    return answer


def _prompt_port(non_interactive: bool) -> int:
    if non_interactive:
        return DEFAULT_PORT
    answer = input(f"Port [{DEFAULT_PORT}]: ").strip()
    if not answer:
        return DEFAULT_PORT
    try:
        return int(answer)
    except ValueError as error:
        raise InstallError("Port must be an integer", "invalid_arguments") from error


def _confirm_blitz(
    name: str, *, non_interactive: bool, yes: bool, identity: str = ""
) -> None:
    print(
        f"IRREVERSIBLE: blitz permanently deletes everything the installer owns "
        f"for {name!r}{identity}, including its data, credentials, configuration, "
        "evidence and private state. Rollback and resume will no longer be "
        "possible. This is not secure erasure."
    )
    if yes:
        return
    if non_interactive:
        raise InstallError(
            "--yes is required for blitz in non-interactive mode",
            "confirmation_required",
        )
    confirmation = input(f"Type {name} to confirm blitz: ").strip()
    if confirmation != name:
        raise InstallError(
            "Confirmation did not match the installation name; nothing was deleted.",
            "confirmation_required",
        )


def _confirm_garden_change(
    *, operation: str, announcements: list[str], non_interactive: bool, yes: bool
) -> None:
    for line in announcements:
        print(line)
    sys.stdout.flush()
    if yes:
        return
    if non_interactive:
        raise InstallError(
            f"--yes is required for {operation} in non-interactive mode",
            "confirmation_required",
        )
    answer = input("Continue? [y/N]: ").strip().lower()
    if answer not in {"y", "yes"}:
        raise InstallError(
            "Garden change was not confirmed; nothing was changed.",
            "confirmation_required",
        )


def _restore_configuration(
    args: argparse.Namespace, state_root: Path, name: str
) -> dict[str, Any]:
    """Check and confirm an install from a backup; nothing exists until it returns."""
    from .restore import (
        read_bundle,
        refuse_bundle_in_state_root,
        refuse_held_instance,
        select_realm,
    )

    if not args.attest_trusted_source:
        raise InstallError(
            "--restore-from needs --attest-trusted-source: restore runs the "
            "bundle's SQL as the database owner, so restore only this instance's "
            "own backup, kept in your custody",
            "invalid_arguments",
        )
    bundle = _absolute_safe_path(args.restore_from, purpose="Bundle")
    refuse_bundle_in_state_root(bundle, [state_root, _DEFAULT_STATE_ROOT.expanduser()])
    restored, realms = read_bundle(bundle)
    restored["realm"] = select_realm(realms, args.restore_realm)
    if args.accept_unreadable_texts:
        restored["accept_unreadable_texts"] = True
    instance_id = restored.pop("instance_id")
    refuse_held_instance(state_root, name, instance_id)
    print(f"  Restore from: {restored['bundle']} (taken {restored['created_at']})")
    print(f"  Instance ID: {instance_id}, from the bundle")
    print(f"  Recovery realm: {restored['realm']}")
    print(
        "  Administrator token: a new one, minted with cairn recover for a new "
        "principal restored-admin-SUFFIX"
    )
    print(
        f"This creates a new installation of instance {instance_id} from the "
        "backup. The original installation of this instance must never serve "
        "again, on this host or any other. Writes made after the backup are "
        "lost, and credentials revoked after it work again."
    )
    sys.stdout.flush()
    if not args.yes:
        if args.non_interactive:
            raise InstallError(
                "--yes is required for install --restore-from in non-interactive mode",
                "confirmation_required",
            )
        if input("Continue? [y/N]: ").strip().lower() not in {"y", "yes"}:
            raise InstallError(
                "Restore was not confirmed; nothing was created.",
                "confirmation_required",
            )
    return {"instance_id": instance_id, "restored_from": restored}


def _validate_port(port: int) -> int:
    if not 1 <= port <= 65535:
        raise InstallError("Port must be between 1 and 65535", "invalid_arguments")
    return port


def _show_configuration(
    *,
    operation: str,
    name: str,
    mode: str,
    port: int | None,
    semantic: bool,
    garden: bool,
    source: Path | None,
    state_root: Path,
) -> None:
    print(paint("Configuration", "stage"))
    print(f"  Operation: {operation}")
    print(f"  Name: {name}")
    print(f"  Mode: {mode}")
    print(f"  Port: {'unreadable' if port is None else port}")
    # Only status still reads a garden-server record; name it as ls does.
    features = (
        "Garden server" if mode == "garden-server" else features_label(semantic, garden)
    )
    print(f"  Features: {features}")
    if source is not None:
        print(f"  Source: {source}")
    print(f"  Private state: {state_root / name}")
    print(
        "The installer will explain each stage and retain state for resume or rollback."
    )
    sys.stdout.flush()


def _new_configuration(
    args: argparse.Namespace, default_source: Path | None
) -> tuple[str, str, int, Path, str]:
    mode = args.mode or DEFAULT_MODE
    name = _required(
        args.name,
        "--name",
        "Installation name: ",
        non_interactive=args.non_interactive,
    )
    port = _validate_port(
        args.port if args.port is not None else _prompt_port(args.non_interactive)
    )
    source_value = args.source or default_source
    if source_value is None:
        raise InstallError(
            "--source is required when using the installed cairn-install command",
            "invalid_arguments",
        )
    source = validate_source(source_value)
    return name, mode, port, source, source_fingerprint(source)


def _assert_immutable(state: dict[str, Any], requested: dict[str, Any]) -> None:
    changed = [key for key, value in requested.items() if state.get(key) != value]
    if changed:
        names = ", ".join(changed)
        raise InstallError(
            f"Recorded installation options differ ({names}); use its original options."
        )


def _assert_resume_core_options(
    state: dict[str, Any], args: argparse.Namespace
) -> None:
    requested: dict[str, object] = {}
    if args.mode is not None:
        requested["mode"] = args.mode
    if args.port is not None:
        requested["port"] = _validate_port(args.port)
    _assert_immutable(state, requested)
    if args.store is not None:
        _assert_immutable(_effective_store(state), {"store": args.store})


def _effective_store(state: Mapping[str, Any]) -> dict[str, Any]:
    """The recorded options with a Docker record's store made explicit.

    Docker records written before --store existed are SQLite installations.
    """
    effective = dict(state)
    if effective.get("mode") == "docker":
        effective.setdefault("store", LEGACY_STORE)
    return effective


def _render_result(result: object, *, operation: str, verbose: bool) -> None:
    if result is None:
        return
    if isinstance(result, str):
        print(result)
        return
    import json

    from .garden import require_revoked

    if isinstance(result, Mapping) and operation in {
        *("install", "resume", "garden-add", "garden-remove"),
    }:
        require_revoked(result)
    if operation == "status" or verbose or not isinstance(result, Mapping):
        print(json.dumps(result, indent=2, sort_keys=True))
        return

    heading = {
        "install": "Installation complete",
        "resume": "Resume complete",
        "rollback": "Rollback complete",
        "blitz": "Blitz complete",
        "garden-add": "Garden add complete",
        "garden-remove": "Garden removal complete",
        "garden-upgrade": "Garden upgrade complete",
        "garden-backup": "Garden backup complete",
        "rehearse-restore": "Restore rehearsal complete",
    }[operation]
    if "removed" in result:
        # Nothing was rehearsed.
        heading = "Rehearsal leftovers"
    print(paint(heading, "success"))
    if operation == "blitz":
        for label, key in (("Name", "name"), ("Status", "status")):
            if value := result.get(key):
                print(f"  {label}: {value}")
        return
    fields = (
        ("Status", "status"),
        ("Endpoint", "endpoint"),
        ("State", "state"),
        ("Credential", "credential_file"),
        ("Garden", "garden_endpoint"),
        ("Garden adapters", "garden_profiles"),
        ("Bundle manifest SHA-256", "manifest_sha256"),
        ("Rehearsal image", "rehearsal_image"),
        ("Rehearsal image ID", "rehearsal_image_id"),
        ("Removed", "removed"),
        ("Left alone", "left_alone"),
    )
    for label, key in fields:
        if value := result.get(key):
            print(f"  {label}: {value}")
    restored = result.get("restored_from")
    if isinstance(restored, dict) and restored.get("realm"):
        print(f"  Recovery realm: {restored['realm']}")
    if isinstance(restored, dict) and restored.get("unreadable_texts"):
        from .docker import other_unreadable

        texts = restored["unreadable_texts"]
        others = other_unreadable(texts)
        shown = [others] if others else []
        if texts["bodies"] or texts["reasons"] or not others:
            shown.insert(
                0,
                f"{texts['bodies']} fact bodies, "
                f"{texts['reasons']} invalidation reasons",
            )
        print(f"  Texts that cannot be read: {', '.join(shown)}")


def _render_listing(rows: list[dict[str, object]], *, verbose: bool) -> None:
    if verbose:
        import json

        print(json.dumps(rows, indent=2, sort_keys=True))
        return
    if not rows:
        print("No recorded installations.")
        return
    columns: tuple[tuple[str, str], ...] = (
        ("NAME", "name"),
        ("MODE", "mode"),
        ("RECORDED STATUS", "status"),
        ("PORT", "port"),
        ("FEATURES", "features"),
    )
    if any("restore_realm" in row for row in rows):
        columns += (("RECOVERY REALM", "restore_realm"),)
    table = [[title for title, _ in columns]]
    for record in rows:
        table.append(
            [
                str(record.get(key) if record.get(key) is not None else "-")
                for _, key in columns
            ]
        )
    widths = [max(len(row[index]) for row in table) for index in range(len(columns))]
    for index, row in enumerate(table):
        line = "  ".join(
            value.ljust(width) for value, width in zip(row, widths, strict=True)
        ).rstrip()
        print(paint(line, "stage") if index == 0 else line)


def _transcript_footer(args: argparse.Namespace | None, *, failed: bool) -> None:
    if args is None or args.operation in {"ls", "status"}:
        return
    path = getattr(args, "transcript_path", None)
    if not isinstance(path, Path):
        return
    try:
        info = path.lstat()
    except OSError:
        return
    if (
        stat.S_ISREG(info.st_mode)
        and info.st_uid == os.getuid()
        and stat.S_IMODE(info.st_mode) == 0o600
    ):
        emit(f"Transcript: {path}", sys.stderr if failed else sys.stdout)


def _assert_garden_add_allowed(ctx: Any) -> None:
    from .workflow import _garden_pending

    if pending := _garden_pending(ctx):
        raise InstallError(pending)
    if ctx.mode != "docker":
        raise InstallError(
            "Garden add needs a docker installation", "invalid_arguments"
        )
    if installation_realm(ctx.state) != "local":
        raise InstallError(
            "Garden add requires an installation recovered in the local realm",
            "invalid_arguments",
        )
    garden = ctx.state.get("garden")
    if isinstance(garden, dict):
        if "remove" in garden:
            raise InstallError(
                f"Garden removal is in progress; run garden-remove --name {ctx.name} again"
            )
        if (
            garden.get("origin") == "added"
            and garden.get("add", {}).get("phase") != "complete"
        ):
            raise InstallError(
                f"Garden add is incomplete; run resume --name {ctx.name}"
            )
        raise InstallError("Garden is already managed by this installation")
    if ctx.state["status"] != "verified":
        raise InstallError(
            f"Garden add needs a verified installation (status {ctx.state['status']}); "
            f"run resume --name {ctx.name} first"
        )


def _run_garden_add(args: argparse.Namespace, state_root: Path) -> None:
    from . import workflow
    from .garden import (
        load_options,
        require_unexpired,
        warn_recorded_cidrs,
        with_add_defaults,
    )
    from .garden_backup import read_restore, unrecorded_copy

    if args.garden_config is None:
        raise InstallError(
            "--garden-config is required for garden-add", "invalid_arguments"
        )
    name = _required(
        args.name,
        "--name",
        "Installation name: ",
        non_interactive=args.non_interactive,
    )
    # Refuse new input before the writable context can publish anything.
    with open_read_context(state_root, name, purpose="change") as recorded:
        warn_recorded_cidrs(recorded.state)
        refuse_semantic_record(recorded.state)
        refuse_removed_record(recorded.state)
        _assert_garden_add_allowed(recorded)
        _assert_cairn_source(recorded, validate_source(args.source or recorded.source))
        options = load_options(args.garden_config, recorded.mode)
        archive = None
        if args.garden_backup is not None:
            archive = _absolute_safe_path(args.garden_backup, purpose="Garden backup")
        identity = {key: recorded.state[key] for key in ("run_id", "instance_id")}
    with (
        # Saves the record it read again, which leaves its content as it was.
        open_context(
            state_root, name, check_record=_assert_garden_add_allowed, purpose="change"
        ) as ctx,
        unrecorded_copy(ctx),
    ):
        ctx.verbose = args.verbose
        args.transcript_path = ctx.directory / "commands.log"
        _assert_immutable(ctx.state, identity)
        source = validate_source(args.source or ctx.source)
        _assert_cairn_source(ctx, source)
        if options["port"] == ctx.port:
            raise InstallError("Garden and Cairn need different listening ports")
        require_unexpired(options)
        restore = None
        if archive is None:
            kept = workflow.kept_retention(ctx)
        else:
            if workflow.holds_garden_data(ctx):
                raise InstallError(
                    "This installation still has the data of a removed Garden, which "
                    "a Garden backup does not replace. Leave out --garden-backup to "
                    "use that data. Nothing was changed.",
                    "invalid_arguments",
                )
            restore = read_restore(ctx, archive, options)
            workflow.check_restore_principals(ctx, restore)
            kept = restore["stream"]
        options = with_add_defaults(options, kept)
        _show_configuration(
            operation="garden-add",
            name=ctx.name,
            mode=ctx.mode,
            port=ctx.port,
            semantic=ctx.semantic,
            garden=True,
            source=ctx.source,
            state_root=state_root,
        )
        print(f"  Garden HTTPS endpoint: {options['endpoint']}")
        announcements = [
            "Cairn will be recreated to join Garden's network and is "
            "briefly unavailable while Garden is attached."
        ]
        if restore is not None:
            announcements.append(
                "Garden's messages, participants and read positions come from "
                f"{restore['archive']}, of which the installer has made its own copy. "
                "Credentials the participants already hold in Cairn keep working "
                "until they expire or are revoked."
            )
        _confirm_garden_change(
            operation="garden-add",
            announcements=announcements,
            non_interactive=args.non_interactive,
            yes=args.yes,
        )
        if restore is None:
            # Last, as a name can be taken while the operator reads the prompt.
            workflow.check_new_participants(ctx, options)
        _render_result(
            workflow.add_garden(ctx, options, restore),
            operation="garden-add",
            verbose=args.verbose,
        )


def _install_garden_options(
    path: Path, mode: str, state_root: Path, name: str
) -> tuple[dict[str, Any], bool]:
    """Resolve an install's options and whether they require a retained record."""
    from .garden import NETWORK_OPTION_REMOVED, load_options, warn_recorded_cidrs

    try:
        return load_options(path, mode), False
    except InstallError as error:
        if error.code != NETWORK_OPTION_REMOVED or not NAME.fullmatch(name):
            raise
        if not (
            (state_root / name / "state.json").exists()
            or (state_root / f".{name}.blitz.json").exists()
        ):
            raise
    with open_read_context(state_root, name, purpose="change") as ctx:
        warn_recorded_cidrs(ctx.state)
        refuse_semantic_record(ctx.state)
        refuse_removed_record(ctx.state)
        retained = ctx.state.get("garden", {}).get("options")
        return load_options(path, mode, retained=retained), True


def _run_garden_remove(args: argparse.Namespace, state_root: Path) -> None:
    from . import workflow
    from .garden import warn_recorded_cidrs

    name = _required(
        args.name,
        "--name",
        "Installation name: ",
        non_interactive=args.non_interactive,
    )
    with open_context(
        state_root, name, inspect_record=warn_recorded_cidrs, purpose="change"
    ) as ctx:
        ctx.verbose = args.verbose
        args.transcript_path = ctx.directory / "commands.log"
        workflow.check_garden_remove(ctx, delete_data=args.delete_data)
        present = "garden" in ctx.state
        _show_configuration(
            operation="garden-remove",
            name=ctx.name,
            mode=ctx.mode,
            port=ctx.port,
            semantic=ctx.semantic,
            garden=present,
            source=None,
            state_root=state_root,
        )
        announcements = [
            "Garden participant credentials are revoked, then their grants.",
            (
                "--delete-data: Garden's retained data is permanently deleted."
                if args.delete_data
                else "Garden's retained data is kept; add --delete-data to delete it."
            ),
            "Cairn will be recreated to detach Garden and is briefly unavailable.",
        ]
        if not present:
            announcements = [
                "Garden is removed already. Cairn is started if it is stopped, and the "
                "credentials and grants that the removal left live are revoked.",
            ]
        _confirm_garden_change(
            operation="garden-remove",
            announcements=announcements,
            non_interactive=args.non_interactive,
            yes=args.yes,
        )
        _render_result(
            workflow.remove_garden(ctx, delete_data=args.delete_data)
            if present
            else workflow.finish_revocation(ctx),
            operation="garden-remove",
            verbose=args.verbose,
        )


def _run(args: argparse.Namespace, default_source: Path | None) -> int | None:
    state_root = _absolute_safe_path(args.state_root, purpose="State root")
    operation = args.operation
    if args.store is not None and operation not in {"install", "resume"}:
        raise InstallError(
            "--store is only valid with install or resume", "invalid_arguments"
        )
    if args.restore_from is not None and operation != "install":
        raise InstallError(
            "--restore-from is only valid with install", "invalid_arguments"
        )
    if args.restore_from is None and args.restore_realm is not None:
        raise InstallError("--restore-realm needs --restore-from", "invalid_arguments")
    if args.attest_trusted_source and (
        args.restore_from is None and args.bundle is None
    ):
        raise InstallError(
            "--attest-trusted-source needs --restore-from, or --bundle with "
            "rehearse-restore",
            "invalid_arguments",
        )
    if args.accept_unreadable_texts and (
        args.restore_from is None and args.bundle is None
    ):
        raise InstallError(
            "--accept-unreadable-texts needs --restore-from, or --bundle with "
            "rehearse-restore",
            "invalid_arguments",
        )
    if operation != "rehearse-restore" and (
        args.bundle is not None or args.remove_leftovers
    ):
        raise InstallError(
            "--bundle and --remove-leftovers are only valid with rehearse-restore",
            "invalid_arguments",
        )
    if args.restore_from is not None and args.garden_config is not None:
        raise InstallError(
            "--restore-from cannot be combined with --garden-config: a restore "
            "brings back no Garden. Add it afterwards with garden-add "
            '--garden-backup, as "Move Garden to a new installation" in '
            "docs/operations/managed-garden.md describes",
            "invalid_arguments",
        )
    # install --restore-from also asks for confirmation.
    if (
        args.yes
        and args.restore_from is None
        and operation
        not in {
            "blitz",
            "garden-add",
            "garden-remove",
            "garden-upgrade",
            "garden-backup",
        }
    ):
        raise InstallError(
            "--yes is only valid with blitz, garden-add and garden-remove, "
            "garden-upgrade and garden-backup, and install --restore-from",
            "invalid_arguments",
        )
    if args.garden_backup is not None and operation != "garden-add":
        raise InstallError(
            "--garden-backup is only valid with garden-add", "invalid_arguments"
        )
    if args.delete_data and operation != "garden-remove":
        raise InstallError(
            "--delete-data is only valid with garden-remove",
            "invalid_arguments",
        )
    if args.rollback and operation != "garden-upgrade":
        raise InstallError(
            "--rollback is only valid with garden-upgrade", "invalid_arguments"
        )
    if (args.restore_data or args.keep_data) and not (
        operation == "garden-upgrade" and args.rollback
    ):
        raise InstallError(
            "--restore-data and --keep-data require garden-upgrade --rollback",
            "invalid_arguments",
        )
    if args.restore_data and args.keep_data:
        raise InstallError(
            "--restore-data and --keep-data are mutually exclusive", "invalid_arguments"
        )
    if args.output is not None and operation != "garden-backup":
        raise InstallError(
            "--output is only valid with garden-backup", "invalid_arguments"
        )
    if operation not in {"ls", "status"} and platform.system() != "Linux":
        # ls and status only read the record, so they work anywhere.
        raise InstallError(
            "cairn-install supports Linux only; macOS support was removed in v3.0.0",
            "unsupported_platform",
        )
    if operation == "ls":
        from .listing import list_instances

        _render_listing(list_instances(state_root), verbose=args.verbose)
        return None
    if operation == "garden-add":
        _run_garden_add(args, state_root)
        return None
    if operation == "garden-remove":
        _run_garden_remove(args, state_root)
        return None
    if operation in {"garden-upgrade", "garden-backup"}:
        from . import garden_backup, garden_upgrade

        module = garden_upgrade if operation == "garden-upgrade" else garden_backup
        result = module.run(args, state_root)
        if isinstance(result, int):
            return result
        _render_result(result, operation=operation, verbose=args.verbose)
        return None
    if operation == "rehearse-restore":
        from . import rehearsal

        _render_result(
            rehearsal.run(args, state_root, default_source),
            operation=operation,
            verbose=args.verbose,
        )
        return None
    if operation == "blitz":
        from . import workflow

        name = _required(
            args.name,
            "--name",
            "Installation name: ",
            non_interactive=args.non_interactive,
        )
        with open_read_context(state_root, name, purpose="blitz") as recorded:
            # Refuse before the irreversible prompt; open_context refuses again.
            refuse_semantic_record(recorded.state)
            refuse_removed_record(recorded.state)
            workflow.check_blitz(recorded)
            instance = recorded.state.get("instance_id")
            identity = f" under {state_root}" + (
                f" (instance {instance})" if isinstance(instance, str) else ""
            )
        _confirm_blitz(
            name, non_interactive=args.non_interactive, yes=args.yes, identity=identity
        )
        with open_context(state_root, name, purpose="blitz") as ctx:
            ctx.verbose = args.verbose
            args.transcript_path = ctx.directory / "commands.log"
            try:
                result = workflow.blitz_install(ctx)
            except InstallError as error:
                raise InstallError(
                    f"{error} Recovery information retained; retry blitz with the same name.",
                    error.code,
                ) from error
            _render_result(result, operation=operation, verbose=args.verbose)
        return None
    if operation == "status":
        name = _required(
            args.name,
            "--name",
            "Installation name: ",
            non_interactive=args.non_interactive,
        )
        with open_read_context(state_root, name, purpose="status") as ctx:
            from . import workflow

            ctx.verbose = args.verbose
            args.transcript_path = ctx.directory / "commands.log"
            _show_configuration(
                operation=operation,
                name=ctx.name,
                mode=ctx.mode,
                port=ctx.port,
                semantic=ctx.semantic,
                garden="garden" in ctx.state,
                source=None,
                state_root=state_root,
            )
            result = workflow.status_install(ctx)
            if (
                isinstance(result, dict)
                and isinstance(status := result.get("garden"), dict)
                and (warning := status.get("warning"))
            ):
                from .garden import RESTRICT_ACCESS

                status["warning"] = f"{warning} {RESTRICT_ACCESS}"
            _render_result(result, operation=operation, verbose=args.verbose)
            from .garden import require_revoked

            require_revoked(ctx.state)
        return None
    if operation == "rollback":
        name = _required(
            args.name,
            "--name",
            "Installation name: ",
            non_interactive=args.non_interactive,
        )
        with open_context(state_root, name, purpose="rollback") as ctx:
            from . import workflow

            ctx.verbose = args.verbose
            args.transcript_path = ctx.directory / "commands.log"
            port = ctx.state.get("port")
            _show_configuration(
                operation=operation,
                name=ctx.name,
                mode=ctx.mode,
                # Stopping needs neither, so damage to them is only shown.
                port=port if type(port) is int else None,
                semantic=bool(ctx.state.get("semantic")),
                garden="garden" in ctx.state,
                source=None,
                state_root=state_root,
            )
            _render_result(
                workflow.rollback_install(ctx),
                operation=operation,
                verbose=args.verbose,
            )
        return None

    if operation == "resume":
        from .garden import (
            add_needs_kept_retention,
            adopt_retention,
            max_age_too_short,
            recorded_stream,
            warn_recorded_cidrs,
        )

        name = _required(
            args.name,
            "--name",
            "Installation name: ",
            non_interactive=args.non_interactive,
        )
        with open_context(
            state_root, name, inspect_record=warn_recorded_cidrs, purpose="change"
        ) as ctx:
            from . import workflow

            ctx.verbose = args.verbose
            args.transcript_path = ctx.directory / "commands.log"
            if pending := workflow._garden_pending(ctx):
                raise InstallError(pending)
            # run_install refuses this too, but the probe below may build first.
            if ctx.state["status"] == "blitzing":
                raise InstallError(
                    "This instance is being deleted; run blitz again to finish"
                )
            recorded_garden = ctx.state.get("garden")
            if isinstance(recorded_garden, dict) and "remove" in recorded_garden:
                raise InstallError(
                    f"Garden removal is in progress; run garden-remove --name {name} again"
                )
            source = validate_source(args.source or ctx.source)
            _assert_cairn_source(ctx, source)
            _assert_resume_core_options(ctx.state, args)
            requested: dict[str, Any] | None = None
            saved: Any = None
            if args.garden_config is not None:
                from .garden import (
                    load_options,
                    options_match,
                    require_unexpired,
                    with_add_defaults,
                )

                saved = ctx.state.get("garden", {}).get("options")
                # Expired retained authority needs recovery; reporting the
                # unchanged file's stale expires_at would misdirect the operator.
                if isinstance(saved, dict) and "expires_at" in saved:
                    require_unexpired(saved)
                requested = load_options(args.garden_config, ctx.mode, retained=saved)
            repair = None
            too_short = False
            adding = False
            if isinstance(recorded_garden, dict) and (
                (adding := workflow._garden_add_incomplete(recorded_garden))
                or (
                    "stream" in recorded_garden["options"]
                    and workflow._first_install_incomplete(ctx.state)
                    and max_age_too_short(recorded_stream(recorded_garden["options"]))
                )
            ):
                # Reading the kept settings may first rebuild the Cairn image, so
                # refuse here whatever can be refused without them.
                stream = recorded_stream(recorded_garden["options"])
                candidate = None if requested is None else dict(requested)
                if candidate is not None and adding:
                    candidate["stream"] = stream
                elif candidate is not None and "stream" in candidate:
                    age = {"max_age": stream["max_age"]}
                    candidate["stream"] = candidate["stream"] | age
                if candidate is not None and not options_match(
                    recorded_garden["options"], candidate
                ):
                    raise InstallError(
                        "Recorded Garden options differ; "
                        + (
                            f"change only {'stream' if adding else 'stream max_age'} "
                            "in the original configuration"
                            if max_age_too_short(stream)
                            else "resume with the original configuration"
                        )
                    )
                kept = workflow.kept_retention(ctx, restore_image=True)
                # NATS never makes a stream with a too short age, so one kept by a
                # first install already has the correction: only the record lags.
                if add_needs_kept_retention(recorded_garden["options"], kept):
                    repair = kept
                elif kept is None and max_age_too_short(
                    recorded_garden["options"]["stream"]
                ):
                    # No stream was ever made, so nothing holds the setting.
                    too_short = True
                    if args.garden_config is None:
                        raise InstallError(
                            "Garden cannot start with the recorded stream max_age "
                            f"{recorded_garden['options']['stream']['max_age']}. Set "
                            "it to 0 (no limit) or at least 5m in the Garden "
                            f"configuration, then run resume --name {name} "
                            "--garden-config with that file"
                        )
            if requested is not None:
                if repair is not None:
                    if adding or "stream" in requested:
                        requested = with_add_defaults(requested, repair, "resume")
                        repair = requested["stream"]
                    saved = {**saved, "stream": repair}
                elif too_short:
                    if adding:
                        requested = with_add_defaults(requested, None, "resume")
                        repair = requested["stream"]
                    else:
                        # The size was never at fault, so it stays as recorded.
                        repair = dict(saved["stream"])
                        if "stream" in requested:
                            repair["max_age"] = requested["stream"]["max_age"]
                    saved = {**saved, "stream": repair}
                elif ctx.state.get("garden", {}).get("origin") == "added":
                    # Omitted means as recorded: a default or the kept settings.
                    requested.setdefault("stream", saved["stream"])
                if not options_match(saved, requested):
                    raise InstallError(
                        "Recorded Garden options differ; "
                        + (
                            f"change only {'stream' if adding else 'stream max_age'} "
                            "in the original configuration"
                            if repair is not None
                            else "resume with the original configuration"
                        )
                    )
            if repair is not None:
                adopt_retention(
                    ctx,
                    repair,
                    "Garden uses the corrected settings"
                    if too_short
                    else "Garden keeps the settings of its kept data",
                )
            _show_configuration(
                operation=operation,
                name=ctx.name,
                mode=ctx.mode,
                port=ctx.port,
                semantic=ctx.semantic,
                garden="garden" in ctx.state,
                source=source,
                state_root=state_root,
            )
            _render_result(
                workflow.run_install(ctx),
                operation=operation,
                verbose=args.verbose,
            )
        return None

    name, mode, port, source, fingerprint = _new_configuration(args, default_source)
    _show_configuration(
        operation="install",
        name=name,
        mode=mode,
        port=port,
        semantic=False,
        garden=args.garden_config is not None,
        source=source,
        state_root=state_root,
    )
    create = {
        "mode": mode,
        "port": port,
        "semantic": False,
        "source": str(source),
        "source_fingerprint": fingerprint,
    }
    # Recorded even when defaulted, so a later default cannot reinterpret it.
    create["store"] = args.store or DEFAULT_STORE
    garden_options = None
    retained_only = False
    if args.garden_config is not None:
        garden_options, retained_only = _install_garden_options(
            args.garden_config, mode, state_root, name
        )
        if garden_options["port"] == port:
            raise InstallError("Garden and Cairn need different listening ports")
        if not retained_only:
            create["garden"] = {"options": garden_options}
        print(f"  Garden HTTPS endpoint: {garden_options['endpoint']}")
        print("  Garden data: preserved by restart/rollback; deleted by blitz")
    check = None
    if args.restore_from is not None:
        from .restore import refuse_held_instance

        restoring = _restore_configuration(args, state_root, name)
        create.update(restoring)
        # Repeated under the exclusive lock: one of two concurrent restores
        # of a bundle is refused.
        check = partial(
            refuse_held_instance, state_root, name, restoring["instance_id"]
        )
    from .garden import options_match, warn_recorded_cidrs

    with open_context(
        state_root,
        name,
        create=create,
        check=check,
        require_existing=retained_only,
        # Retained input already reported on the record during validation.
        inspect_record=None if retained_only else warn_recorded_cidrs,
        purpose="change",
    ) as ctx:
        from . import workflow

        ctx.verbose = args.verbose
        args.transcript_path = ctx.directory / "commands.log"
        # Garden's enrolment and lifecycle receipts accumulate under this key;
        # only its options form the immutable user configuration.
        # The default store applies to a new record only: repeating install on
        # an existing one without --store keeps whatever that record holds.
        unchecked = {"garden"} if args.store is not None else {"garden", "store"}
        _assert_immutable(
            _effective_store(ctx.state),
            {key: value for key, value in create.items() if key not in unchecked},
        )
        print(f"  Catalogue store: {_effective_store(ctx.state)['store']}")
        if not options_match(
            ctx.state.get("garden", {}).get("options"), garden_options
        ):
            raise InstallError(
                "Recorded Garden options differ; use the original configuration"
            )
        _render_result(
            workflow.run_install(ctx),
            operation=operation,
            verbose=args.verbose,
        )
    return None


def main(
    argv: Sequence[str] | None = None, *, default_source: Path | None = None
) -> int:
    take_lost_output()
    code = _main(argv, default_source)
    if reason := take_lost_output():
        # The operation ran to its end; only what it printed is incomplete.
        done = "" if code else ". The operation itself finished; only its output is cut"
        emit(
            f"{paint('error', 'error', fd=2)} [output_failed]: could not write all "
            f"output: {reason}{done}",
            sys.stderr,
        )
        return code or 1
    return code


def _main(argv: Sequence[str] | None, default_source: Path | None) -> int:
    operation: str | None = None
    args: argparse.Namespace | None = None
    failed = True
    try:
        args = _parser().parse_args(argv)
        operation = args.operation
        with _termination_handlers():
            code = _run(args, default_source)
        failed = code not in {None, 0}
        return code if code is not None else 0
    except InstallError as error:
        failed = True
        settle_output(sys.stdout)
        emit(f"{paint('error', 'error', fd=2)} [{error.code}]: {error}", sys.stderr)
        return 2
    except KeyboardInterrupt:
        failed = True
        settle_output(sys.stdout)
        recovery = {
            "blitz": "recovery information retained. Retry blitz with the same name.",
            "garden-remove": "state retained. Run garden-remove again.",
            "garden-upgrade": "state retained. Run garden-upgrade again.",
            "garden-backup": "state retained. Run garden-backup again.",
            "rehearse-restore": "the installation is unchanged. Keep the "
            "installation. Run rehearse-restore again.",
        }.get(operation or "", "state retained. Use resume.")
        emit(
            f"{paint('error', 'error', fd=2)} [interrupted]: interrupted; {recovery}",
            sys.stderr,
        )
        return 130
    finally:
        _transcript_footer(args, failed=failed)
        settle_output(sys.stdout)


def run() -> None:
    raise SystemExit(main())


if __name__ == "__main__":
    run()
