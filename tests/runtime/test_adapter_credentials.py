"""I-92/P-67: adapter credentials are files under ``paths.credentials``.

The PostgreSQL semantic index's production embedder reads its provider key
from ``openai-api-key`` there (``composition.postgres_index``), through the
reader these tests hold: the files are the only source, an absent or empty
required one is refused by name, and no failure — typed or chained — ever
carries a value out of the directory.
"""

import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock
from uuid import UUID

import httpx2
import pytest

import cairn.projection.embedding as embedding
import cairn.runtime.composition as composition
from cairn.catalogue.pg_migration import Secret
from cairn.projection.pg_index import DeterministicEmbedder
from cairn.runtime.composition import AdapterCredentialError
from cairn.runtime.config import OPENAI_API_KEY_FILE, CairnConfig

API_KEY_SENTINEL = "openai-api-key-sentinel"


def _directory(tmp_path: Path, written: bytes | None = None) -> Path:
    """Write one adapter credential per file."""
    directory = tmp_path / "credentials"
    directory.mkdir()
    if written is not None:
        (directory / OPENAI_API_KEY_FILE).write_bytes(written)
    return directory


def _require(directory: Path) -> str:
    return composition._require_credential(directory, OPENAI_API_KEY_FILE)


@pytest.mark.parametrize(
    ("written", "expected"),
    [
        (b"secret-without-newline", "secret-without-newline"),
        (b"secret-with-one\n", "secret-with-one"),
        # Exactly one newline is stripped: the second belongs to the value,
        # because a secret that genuinely ends in a newline is a secret and
        # not a formatting accident.
        (b"secret-with-two\n\n", "secret-with-two\n"),
        (b"  spaced secret  \n", "  spaced secret  "),
        (b"multi\nline\nsecret\n", "multi\nline\nsecret"),
    ],
)
def test_a_value_is_byte_exact_but_for_one_trailing_newline(
    tmp_path: Path, written: bytes, expected: str
) -> None:
    assert _require(_directory(tmp_path, written)) == expected


@pytest.mark.parametrize("written", [b"", b"\n"])
def test_an_empty_file_is_absence(tmp_path: Path, written: bytes) -> None:
    """A Secret key projected with no value is the same fact as a key
    that is not there, and P-67 says so for both."""
    directory = _directory(tmp_path, written)
    assert composition._read_credential(directory, OPENAI_API_KEY_FILE) is None


# --- the refusals -------------------------------------------------------------


def test_a_missing_required_file_is_refused_by_name(tmp_path: Path) -> None:
    with pytest.raises(AdapterCredentialError) as caught:
        _require(_directory(tmp_path))

    assert caught.value.code == "credential_missing"
    assert caught.value.credential == OPENAI_API_KEY_FILE


def test_a_missing_credentials_directory_is_refused(tmp_path: Path) -> None:
    """The Secret that failed to mount at all, which is the likelier
    production accident than a half-populated directory."""
    with pytest.raises(AdapterCredentialError) as caught:
        _require(tmp_path / "credentials")

    assert caught.value.code == "credential_missing"
    assert caught.value.credential == OPENAI_API_KEY_FILE


@pytest.mark.parametrize("written", [b"", b"\n"])
def test_an_empty_required_file_is_refused_as_missing(
    tmp_path: Path, written: bytes
) -> None:
    """An empty key would otherwise become a blank credential."""
    with pytest.raises(AdapterCredentialError) as caught:
        _require(_directory(tmp_path, written))

    assert caught.value.code == "credential_missing"
    assert caught.value.credential == OPENAI_API_KEY_FILE


def test_an_unreadable_file_is_its_own_refusal(tmp_path: Path) -> None:
    """A directory where a file belongs: the shape a mis-projected Secret
    key takes, and an ``OSError`` that must not be read as absence."""
    directory = _directory(tmp_path)
    (directory / OPENAI_API_KEY_FILE).mkdir()

    with pytest.raises(AdapterCredentialError) as caught:
        _require(directory)

    assert caught.value.code == "credential_unreadable"
    assert caught.value.credential == OPENAI_API_KEY_FILE


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads regardless of the mode bits")
def test_a_file_the_runtime_uid_cannot_read_is_refused(tmp_path: Path) -> None:
    """The permission accident P-67's posture is chosen to avoid: the
    Secret is mounted, but not readable by the arbitrary runtime UID."""
    directory = _directory(tmp_path, f"{API_KEY_SENTINEL}\n".encode())
    (directory / OPENAI_API_KEY_FILE).chmod(0o000)

    with pytest.raises(AdapterCredentialError) as caught:
        _require(directory)

    assert caught.value.code == "credential_unreadable"
    assert caught.value.credential == OPENAI_API_KEY_FILE


# --- no value escapes ---------------------------------------------------------


@pytest.mark.parametrize(
    "written",
    [
        pytest.param(b"\xff\xfe-malformed-secret\n", id="undecodable"),
        # A NUL decodes cleanly and is corruption in a file that holds a
        # single credential; untyped, it would escape every handler that
        # knows what a credential failure is.
        pytest.param(b"has\x00nul-malformed-secret\n", id="embedded-nul"),
    ],
)
def test_a_malformed_value_is_refused_without_quoting_the_value(
    tmp_path: Path, written: bytes
) -> None:
    """Both ways a non-empty value can be unusable.

    ``UnicodeDecodeError`` quotes the byte it choked on and its position,
    and holds the bytes it was given, the file less its one trailing
    newline, in its ``object`` attribute. The refusal is
    therefore raised with no cause and no context, from frames that no
    longer hold the bytes.
    """
    with pytest.raises(AdapterCredentialError) as caught:
        _require(_directory(tmp_path, written))

    assert caught.value.code == "credential_unreadable"
    assert caught.value.credential == OPENAI_API_KEY_FILE
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert "malformed-secret" not in f"{caught.value!r} {caught.value!s}"
    traceback = caught.value.__traceback__
    frames = 0
    while traceback is not None:
        frame = traceback.tb_frame
        if frame.f_code.co_filename == composition.__file__:
            frames += 1
            assert "malformed-secret" not in repr(frame.f_locals)
        traceback = traceback.tb_next
    assert frames


def test_a_refusal_raised_while_another_failure_is_handled_takes_no_context(
    tmp_path: Path,
) -> None:
    """A caller that reads the file itself, fails to decode it and then asks
    the reader: the refusal must not inherit that ``UnicodeDecodeError``,
    whose ``object`` is the file's bytes."""
    directory = _directory(tmp_path, b"\xff\xfe-malformed-secret\n")

    with pytest.raises(AdapterCredentialError) as caught:
        try:
            (directory / OPENAI_API_KEY_FILE).read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            composition._read_credential(directory, OPENAI_API_KEY_FILE)

    assert caught.value.code == "credential_unreadable"
    assert caught.value.__cause__ is None and caught.value.__context__ is None


# --- a compatible provider's own key ------------------------------------------


@pytest.mark.parametrize("held", ["file", "loaded"])
def test_a_compatible_provider_never_gets_the_store_password(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held: str
) -> None:
    """The index's client is told of the password file and of the password
    the store login loaded, which the file may no longer hold."""
    credentials = _directory(tmp_path)
    password = tmp_path / "cairn_app"
    password.write_text("synthetic-password-in-the-file\n")
    config = CairnConfig.model_validate(
        {
            "schema_version": "cairn.config/v1",
            "instance_id": UUID("11111111-1111-4111-8111-111111111111"),
            "mode": "production",
            "http": {"host": "127.0.0.1", "port": 8000},
            "paths": {"data": tmp_path, "credentials": credentials},
            "store": {
                "host": "127.0.0.1",
                "port": 5432,
                "database": "test_catalogue",
                "user": "test_app",
                "password_file": password,
                "sslmode": "disable",
            },
            "semantic": {
                "enabled": True,
                "base_url": "https://127.0.0.1:1/v1",
                "model": "site-model",
                "model_revision": "fixed-revision",
                "native_dimension": 8,
                "dimension": 8,
                "retrieve_similarity_floor": 0.60,
                "credential_file": "embedding-key",
            },
        }
    )
    sent: list[httpx2.Request] = []

    def reply(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        return httpx2.Response(503)

    monkeypatch.setattr(
        embedding, "_http_transport", lambda **_: httpx2.MockTransport(reply)
    )
    built: list[embedding.CompatibleEmbedding] = []

    def recorded(*args: Any, **kwargs: Any) -> embedding.CompatibleEmbedding:
        built.append(embedding.CompatibleEmbedding(*args, **kwargs))
        return built[-1]

    monkeypatch.setattr(composition, "CompatibleEmbedding", recorded)
    composition.postgres_index(config, Mock(), Secret("synthetic-loaded-password"))
    key = credentials / "embedding-key"
    for value, code in (
        (f"synthetic-{'password-in-the-file' if held == 'file' else 'loaded-password'}",
         "embedding_key_refused"),
        ("synthetic-key-of-its-own", "embedding_unavailable"),
    ):  # fmt: skip
        key.write_text(value + "\n")
        with pytest.raises(embedding.EmbeddingError, match=f"^{code}$"):
            embedding.run_embedding(built[0].query.create_batch(["query"]))
    assert len(sent) == 1


@pytest.mark.parametrize("setting", ["question_vectors", "statement_vectors"])
@pytest.mark.parametrize("route", ["test", "openai", "compatible", "refused"])
def test_every_index_composition_builds_is_given_the_vector_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str, setting: str
) -> None:
    """Each setting alone, on every branch that builds an index, the one
    held by a refused embedder included. The provider's clients are stubbed:
    the real ones also read the environment the tests run in."""
    credentials = _directory(tmp_path)
    (credentials / "openai-api-key").write_text("synthetic-openai-key\n")
    semantic: dict[str, object] = {"enabled": True, setting: True}
    if route in ("compatible", "refused"):
        semantic |= {
            "base_url": "https://127.0.0.1:1/v1",
            "model": "site-model",
            "model_revision": "fixed-revision",
            "native_dimension": 8,
            "dimension": 8,
            "retrieve_similarity_floor": 0.60,
        }
    config = CairnConfig.model_validate(
        {
            "schema_version": "cairn.config/v1",
            "instance_id": UUID("11111111-1111-4111-8111-111111111111"),
            "mode": "test" if route == "test" else "production",
            "http": {"host": "127.0.0.1", "port": 8000},
            "paths": {"data": tmp_path, "credentials": credentials},
            "store": {
                "host": "127.0.0.1",
                "port": 5432,
                "database": "test_catalogue",
                "user": "test_app",
                "password_file": tmp_path / "cairn_app",
                "sslmode": "disable",
            },
            "semantic": semantic,
        }
    )
    side = SimpleNamespace(config=DeterministicEmbedder.config)
    monkeypatch.setattr(
        composition,
        "open_openai_embedding",
        lambda _: SimpleNamespace(query=side, projection=side),
    )
    monkeypatch.setattr(
        embedding,
        "_http_transport",
        lambda **_: httpx2.MockTransport(lambda _: httpx2.Response(503)),
    )
    if route == "refused":

        def refused(*_: Any, **__: Any) -> None:
            raise embedding.EmbeddingError("embedding_key_refused")

        monkeypatch.setattr(composition, "CompatibleEmbedding", refused)
    index = composition.postgres_index(config, Mock(), Secret("synthetic-password"))
    assert index is not None
    assert (index.refusal is not None) == (route == "refused")
    assert index.question_vectors is (setting == "question_vectors")
    assert index.statement_vectors is (setting == "statement_vectors")
