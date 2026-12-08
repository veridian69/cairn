"""Verify exact-evidence custody on the stopped SQLite source of a move."""

import sqlite3
from hashlib import sha256
from uuid import UUID

from cairn.catalogue.verification import VerificationReport
from cairn.legacy_sqlite._retained_sqlite import ATTIC_PAYLOADS_DDL
from cairn.legacy_sqlite.schema13 import Schema13, SourceError, _attic_sqlite_error_code


def verify_source_custody(
    source: Schema13, instance_id: UUID, *, attic_enabled: bool
) -> VerificationReport:
    """Verify a source from open_schema13 under the caller's source lease.

    Pass the move configuration's Attic setting. The catalogue verifier
    checks the outbox rows against their records. The remaining checks join
    the catalogue to the Attic on the same read-only scratch connection.
    """
    code: str | None = None
    try:
        report = source.verify(instance_id)
        _verify_exact_custody(source._connection, source._has_attic, attic_enabled)
        return report
    except SourceError as error:
        code = error.code
    except UnicodeError:
        code = "source_text_invalid"
    except Exception:
        code = "source_read_failed"
    except KeyboardInterrupt:
        pass
    finally:
        del source
    # The underlying error and its frames can contain catalogue or Attic bytes.
    if code is None:
        raise KeyboardInterrupt
    raise SourceError(code)


def _verify_exact_custody(
    connection: sqlite3.Connection, has_attic: bool, attic_enabled: bool
) -> None:
    if has_attic:
        _verify_attic_integrity(connection)
        if (
            connection.execute(
                "SELECT 1 FROM move_attic.sqlite_schema "
                "WHERE type = 'table' AND name = 'payloads' AND sql = ?",
                (ATTIC_PAYLOADS_DDL.replace(" IF NOT EXISTS", "", 1),),
            ).fetchone()
            is None
        ):
            raise SourceError("attic_schema_invalid")
        _verify_attic_payloads(connection)
    if (
        connection.execute(
            "SELECT 1 FROM main.evidence_outbox GROUP BY evidence_id "
            "HAVING count(*) > 1 LIMIT 1"
        ).fetchone()
        is not None
    ):
        raise SourceError("custody_outbox_duplicate")
    if (
        has_attic
        and connection.execute(
            "SELECT 1 FROM main.evidence_outbox AS o JOIN move_attic.payloads AS p "
            "ON p.evidence_id = o.evidence_id WHERE o.payload <> p.payload LIMIT 1"
        ).fetchone()
        is not None
    ):
        raise SourceError("custody_copies_disagree")
    missing = (
        "SELECT 1 FROM main.evidence_records AS r WHERE r.payload_length IS NOT NULL "
        "AND r.evidence_id NOT IN (SELECT evidence_id FROM main.evidence_outbox) "
    )
    if has_attic:
        missing += (
            "AND NOT EXISTS (SELECT 1 FROM move_attic.payloads AS p "
            "WHERE p.evidence_id = r.evidence_id) "
        )
    if connection.execute(missing + "LIMIT 1").fetchone() is not None:
        raise SourceError("custody_payload_missing")
    if not attic_enabled and (
        connection.execute("SELECT 1 FROM main.evidence_outbox LIMIT 1").fetchone()
        is not None
        or (
            has_attic
            and connection.execute(
                "SELECT 1 FROM move_attic.payloads LIMIT 1"
            ).fetchone()
            is not None
        )
    ):
        raise SourceError("custody_attic_disabled")


def _verify_attic_integrity(connection: sqlite3.Connection) -> None:
    try:
        if connection.execute("PRAGMA move_attic.integrity_check").fetchall() == [
            ("ok",)
        ]:
            return
    except sqlite3.Error as error:
        code = _attic_sqlite_error_code(error)
    else:
        code = "attic_integrity_failed"
    raise SourceError(code)


def _verify_attic_payloads(connection: sqlite3.Connection) -> None:
    if (
        connection.execute(
            "SELECT 1 FROM move_attic.payloads AS p JOIN main.evidence_records AS r "
            "ON r.evidence_id = p.evidence_id WHERE r.payload_length IS NULL LIMIT 1"
        ).fetchone()
        is not None
    ):
        raise SourceError("custody_payload_unexpected")
    if (
        connection.execute(
            "SELECT 1 FROM move_attic.payloads GROUP BY evidence_id "
            "HAVING count(*) > 1 LIMIT 1"
        ).fetchone()
        is not None
    ):
        raise SourceError("custody_payload_invalid")
    # Fetch only bounded BLOBs. A NULL payload here marks an orphan or a row
    # that disagrees with the length or digest in its verified record.
    for row in connection.execute(
        "SELECT CASE WHEN typeof(p.payload) = 'blob' "
        "AND length(p.payload) = r.payload_length "
        "AND length(p.digest) = 32 AND p.digest = r.payload_digest "
        "THEN p.payload END, r.payload_digest "
        "FROM move_attic.payloads AS p LEFT JOIN main.evidence_records AS r "
        "ON r.evidence_id = p.evidence_id"
    ):
        try:
            if row[0] is None or sha256(row[0]).digest() != row[1]:
                raise SourceError("custody_payload_invalid")
        finally:
            del row
