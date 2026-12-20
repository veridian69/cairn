# Every closed code of a start-up refusal of the store, as it arrives in
# ``LeaseError.detail``: the lease session's own checks at ``acquire()``
# and the preflight's (``pg_startup.CODES``; a test holds the two to this).
# ``store_open_failed``, a store that could not be built, is not one: that
# is the database's availability, not its fitness.
STORE_REFUSALS: frozenset[str] = frozenset(
    {
        # PostgresLease.acquire()
        "store_role_mismatch",
        "server_encoding_not_utf8",
        "client_encoding_not_utf8",
        # pg_startup.preflight()
        "store_role_invalid",
        "catalogue_definition_mismatch",
        "catalogue_not_migrated",
        "catalogue_schema_behind",
        "catalogue_schema_ahead",
        "store_public_create",
        "store_default_privileges",
        "store_role_defaults",
        "store_extension_invalid",
        "store_durability_invalid",
        "store_not_activated",
    }
)


def shown_detail(detail: object) -> str | None:
    """``detail`` when it is one of ``STORE_REFUSALS``, else None: the only
    form in which a refusal's detail reaches a log line or a command's
    output."""
    return detail if isinstance(detail, str) and detail in STORE_REFUSALS else None


class LeaseError(Exception):
    """A refusal of PostgreSQL ownership. ``code`` is ``already_locked``,
    ``data_unavailable``, or ``instance_mismatch`` when the catalogue belongs
    to another instance. ``detail``, when set, is the closed code of the
    start-up refusal behind ``data_unavailable``."""

    def __init__(self, code: str, *, detail: str | None = None) -> None:
        self.code = code
        self.detail = detail
        super().__init__(
            f"ownership lease error: {code}"
            if detail is None
            else f"ownership lease error: {code} ({detail})"
        )
