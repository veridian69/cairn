from datetime import UTC, datetime

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from cairn.catalogue.errors import CatalogueStorageError
from cairn.catalogue.timestamps import canonical_timestamp, parse_timestamp


def test_catalogue_timestamps_use_the_fixed_utc_form() -> None:
    value = datetime(2026, 8, 5, 10, 11, 12, 123456, tzinfo=UTC)
    text = "2026-08-05T10:11:12.123456Z"

    assert canonical_timestamp(value) == text
    assert len(text) == 27
    parsed = parse_timestamp(text)
    assert parsed == value
    assert parsed.tzinfo is UTC


@pytest.mark.parametrize(
    "text",
    [
        "",
        "2026-08-05T10:11:12.123456",
        "2026-08-05 10:11:12.123456Z",
        "not-a-timestamp",
        "2026-08-05T10:11:12Z",
    ],
)
def test_parse_timestamp_rejects_malformed_text_with_typed_error(text: str) -> None:
    with pytest.raises(CatalogueStorageError) as caught:
        parse_timestamp(text)

    assert caught.value.code == "timestamp_malformed"


@settings(max_examples=200, deadline=None)
@given(
    value=st.datetimes(
        min_value=datetime(1000, 1, 1),
        max_value=datetime(9999, 12, 31, 23, 59, 59, 999999),
        timezones=st.just(UTC),
    )
)
def test_canonical_timestamp_and_parse_timestamp_round_trip(value: datetime) -> None:
    assert parse_timestamp(canonical_timestamp(value)) == value
