"""Attic storage errors, search limits and stored identity validation."""

from uuid import UUID

_QUERY_MAX_BYTES = 8192


class AtticStorageError(Exception):
    """Closed vocabulary of Attic infrastructure and argument-validation
    codes.

    Codes: ``attic_store_failed``,
    ``attic_fetch_failed``, ``attic_search_failed``, ``attic_corrupt``,
    ``query_too_large``, ``invalid_query``, ``invalid_limit``, and
    ``attic_not_transactional`` (the adapter cannot store in the
    catalogue transaction).
    """

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(f"attic storage error: {code}")


def _stored_identity(value: object) -> UUID:
    """The single reader of ``payloads.evidence_id``.

    Reject malformed text and values of the wrong type with the same
    closed code, without passing their contents to callers.
    """
    if type(value) is not str:
        raise AtticStorageError("attic_corrupt")
    try:
        return UUID(value)
    except ValueError as error:
        raise AtticStorageError("attic_corrupt") from error
