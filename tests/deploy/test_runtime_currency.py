"""The currency check sees runtime pins fall behind: PostgreSQL and pgvector."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import json
import ssl
import subprocess
import sys
import tarfile
import urllib.error
from pathlib import Path
from types import ModuleType

import pytest
from support.tls_server import assert_as_strict, tls_server

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
CHECKER = REPOSITORY_ROOT / "scripts/check-runtime-currency"
# GitHub API responses, trimmed to the fields read.
FIXTURES = REPOSITORY_ROOT / "tests/fixtures/runtime_currency"


def _checker() -> ModuleType:
    loader = importlib.machinery.SourceFileLoader("runtime_currency", str(CHECKER))
    spec = importlib.util.spec_from_loader("runtime_currency", loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def test_unexpected_failure_exits_2_not_behind_patch(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    checker = _checker()

    def stalled(path: str, fixtures: Path | None) -> None:
        raise subprocess.TimeoutExpired(["gh", "api", path], 60)

    monkeypatch.setattr(
        checker,
        "postgres_pins",
        lambda name: {"postgres_version": "17.12", "pgvector_version": "0.8.7"},
    )
    monkeypatch.setattr(checker, "fetch", stalled)
    assert checker.main(["--postgres-container", "cairn-pg-postgres-1"]) == 2
    assert "TimeoutExpired" in capsys.readouterr().err


def test_unauthenticated_gh_falls_back_to_public_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checker = _checker()
    requested = []

    def unauthenticated(
        args: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 4, "", "gh auth login required")

    def public(request: object, timeout: int, context: object) -> io.BytesIO:
        requested.append(getattr(request, "full_url", ""))
        return io.BytesIO(b'{"ok": true}')

    monkeypatch.setattr(checker.shutil, "which", lambda name: "/usr/bin/gh")
    monkeypatch.setattr(checker.subprocess, "run", unauthenticated)
    monkeypatch.setattr(checker.urllib.request, "urlopen", public)
    path = "repos/pgvector/pgvector/git/matching-refs/tags/v"
    assert checker.fetch(path, None) == {"ok": True}
    assert requested == [f"https://api.github.com/{path}"]


def _fake_postgres_docker(
    tmp_path: Path, entries: list[str], control: str | None
) -> tuple[dict[str, str], Path]:
    """A docker that answers `inspect` with `entries` and `cp` with a tar of `control`."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    entries_file = tmp_path / "entries.json"
    entries_file.write_text(json.dumps(entries))
    archive = tmp_path / "control.tar"
    with tarfile.open(archive, "w") as tar:
        if control is not None:
            data = control.encode()
            member = tarfile.TarInfo("vector.control")
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
    calls = tmp_path / "calls"
    docker = bin_dir / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$*\" >> '{calls}'\n"
        'case "$1" in\n'
        f"  inspect) cat '{entries_file}' ;;\n"
        f"  cp) cat '{archive}' ;;\n"
        "  *) exit 1 ;;\n"
        "esac\n"
    )
    docker.chmod(0o755)
    return {"PATH": f"{bin_dir}:/usr/bin:/bin"}, calls


def _check_postgres(
    tmp_path: Path, entries: list[str], control: str | None, *extra: str
) -> tuple[subprocess.CompletedProcess[str], Path]:
    path, calls = _fake_postgres_docker(tmp_path, entries, control)
    result = subprocess.run(
        [
            sys.executable,
            str(CHECKER),
            "--postgres-container",
            "cairn-pg-postgres-1",
            "--fixtures",
            str(FIXTURES),
            *extra,
        ],
        check=False,
        capture_output=True,
        text=True,
        env=path,
    )
    return result, calls


def _pg(version: str) -> list[str]:
    return ["PG_MAJOR=" + version.split(".")[0], f"PG_VERSION={version}-1.pgdg12+1"]


CONTROL = "comment = 'vector data type'\ndefault_version = '{}'\nrelocatable = true\n"


def test_postgres_runtime_on_newest_patches_is_current(tmp_path: Path) -> None:
    # Tags recorded on 14 December 2026: REL_17_12 and pgvector v0.8.7 are the
    # newest patches on their lines; PostgreSQL 18 and 19 and pgvector 1.0 are
    # newer lines.
    result, calls = _check_postgres(tmp_path, _pg("17.12"), CONTROL.format("0.8.7"))
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "postgresql 17.12: newer-line-available; "
        "newer lines (information only): 18.7, 19.0",
        "pgvector 0.8.7: newer-line-available; newer lines (information only): 1.0.0",
    ]
    # Read-only: the container is inspected and one file copied out; nothing runs in it.
    assert calls.read_text().splitlines() == [
        "inspect --format {{json .Config.Env}} cairn-pg-postgres-1",
        "cp cairn-pg-postgres-1:/usr/share/postgresql/17/extension/vector.control -",
    ]


def test_postgres_runtime_behind_patch_is_exit_1(tmp_path: Path) -> None:
    status = tmp_path / "status.json"
    result, _ = _check_postgres(
        tmp_path, _pg("17.10"), CONTROL.format("0.8.5"), "--status", str(status)
    )
    assert result.returncode == 1, result.stderr
    postgres, vector = result.stdout.splitlines()
    assert postgres.startswith("postgresql 17.10: behind-patch; 17.12 available;")
    assert vector.startswith("pgvector 0.8.5: behind-patch; 0.8.7 available;")
    written = json.loads(status.read_text())
    assert written["result"] == "behind-patch"
    assert written["lines"] == [postgres, vector]


def test_postgres_version_without_a_release_tag_fails(tmp_path: Path) -> None:
    # REL_17_BETA1 and REL_17_RC1 are in the recorded tags and are not releases.
    result, _ = _check_postgres(tmp_path, _pg("17.99"), CONTROL.format("0.8.7"))
    assert result.returncode == 2
    assert "postgresql 17.99: not an upstream release" in result.stderr


@pytest.mark.parametrize(
    ("entries", "control", "message"),
    [
        (["PG_MAJOR=17"], CONTROL.format("0.8.7"), "name no PostgreSQL release"),
        (
            ["PG_MAJOR=16", "PG_VERSION=17.12-1.pgdg12+1"],
            CONTROL.format("0.8.7"),
            "name no PostgreSQL release",
        ),
        (_pg("17.12"), "comment = 'vector'\n", "names no default_version"),
        (_pg("17.12"), None, "is not a file"),
        # Non-ASCII digits never reach the copied path.
        (
            ["PG_MAJOR=١٧", "PG_VERSION=١٧.١٢-1"],
            CONTROL.format("0.8.7"),
            "name no PostgreSQL release",
        ),
        (_pg("17.12"), "x" * (70 * 1024), "is larger than 65536 bytes"),
    ],
)
def test_unreadable_postgres_runtime_fails_and_says_so(
    tmp_path: Path, entries: list[str], control: str | None, message: str
) -> None:
    status = tmp_path / "status.json"
    result, _ = _check_postgres(tmp_path, entries, control, "--status", str(status))
    assert result.returncode == 2
    written = json.loads(status.read_text())
    assert written["result"] == "failed"
    assert written["lines"] == []
    assert message in written["error"]


def test_the_public_api_connection_writes_no_key_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checker = _checker()
    request = checker.urllib.request.Request
    keylog = tmp_path / "keys.log"
    monkeypatch.setenv("SSLKEYLOGFILE", str(keylog))
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setattr(checker.shutil, "which", lambda name: None)
    # urlopen keeps its first opener for the whole process: start afresh.
    monkeypatch.setattr(checker.urllib.request, "_opener", None)
    with tls_server(tmp_path) as server:
        monkeypatch.setenv("SSL_CERT_FILE", str(server.cafile))
        monkeypatch.setattr(
            checker.urllib.request,
            "Request",
            lambda url, headers: request(
                url.replace("https://api.github.com", server.url), headers=headers
            ),
        )
        with pytest.raises(urllib.error.HTTPError) as refused:
            checker.fetch("rate_limit", None)
        refused.value.close()
        assert server.handshakes == ["http/1.1"]
    assert not keylog.exists()


def test_the_public_api_context_is_at_least_as_strict_as_urllib_makes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SSLKEYLOGFILE", raising=False)
    assert_as_strict(_checker().tls_context(), ssl.create_default_context())
