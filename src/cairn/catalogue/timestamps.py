"""The catalogue's canonical timestamp text, shared by every backend."""

from datetime import UTC, datetime

from cairn.catalogue.errors import CatalogueStorageError

_TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"


def canonical_timestamp(value: datetime) -> str:
    return value.astimezone(UTC).strftime(_TIMESTAMP_FORMAT)


def parse_timestamp(text: str) -> datetime:
    try:
        return datetime.strptime(text, _TIMESTAMP_FORMAT).replace(tzinfo=UTC)
    except ValueError as error:
        raise CatalogueStorageError("timestamp_malformed") from error
