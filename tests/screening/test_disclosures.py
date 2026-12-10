"""The four disclosures the v2.0.1 adversarial pass stored, and the prose that
must still be storable beside them.

Operator ruled (9 December 2026) that these are refused: a secret with a separator
between every character, a password stated as such, a door code or PIN stated
as such, and a payment card number. The benign corpus below is the other half
of that ruling: Cairn is an office and personal memory, and the sentences in
it are the ordinary notes the new rules must not cost. Every value here is
synthetic; the card numbers are the networks' published test numbers.
"""

import time

import pytest

from cairn.screening import POLICY_VERSION, SecretScreen
from cairn.screening.policy import ALL_RULES, CAIRN_RULES, EVIDENCE_PAYLOAD_FIELD

_FIELD_PATH = "facts[0].body"
_AWS = f"{POLICY_VERSION}/upstream/AWSKeyDetector"
_GITHUB = f"{POLICY_VERSION}/upstream/GitHubTokenDetector"
_STATEMENT = f"{POLICY_VERSION}/credential-statement"
_CARD = f"{POLICY_VERSION}/payment-card"


def _rules(text: str, field_path: str = _FIELD_PATH) -> set[str]:
    return {finding.rule for finding in SecretScreen().screen(field_path, text)}


def _spaced(secret: str, separator: str = " ") -> str:
    return separator.join(secret)


# === Gap 1: a separator between every character ===============================

_AWS_KEY = "AKIA0123456789ABCDEF"
_GITHUB_TOKEN = "ghp_aB3xY9kQ7mZ2pL5vN8wR4tG6sD1fH0jCeI7u"


@pytest.mark.parametrize(
    ("text", "rule"),
    [
        pytest.param(_spaced(_AWS_KEY), _AWS, id="aws-spaces"),
        pytest.param(_spaced(_AWS_KEY, "."), _AWS, id="aws-dots"),
        pytest.param(_spaced(_AWS_KEY, "-"), _AWS, id="aws-dashes"),
        pytest.param(
            f"the deploy key is {_spaced(_AWS_KEY)} until Friday", _AWS, id="aws-prose"
        ),
        pytest.param(
            _spaced(_AWS_KEY, " \u200b"), _AWS, id="aws-spaces-and-zero-width"
        ),
        pytest.param(_spaced(_GITHUB_TOKEN), _GITHUB, id="github-spaces"),
        pytest.param(_spaced(_GITHUB_TOKEN, "."), _GITHUB, id="github-dots"),
        pytest.param(
            f"token:\n{_spaced(_GITHUB_TOKEN)}\nrotated", _GITHUB, id="github-own-line"
        ),
    ],
)
def test_a_secret_with_a_separator_between_every_character_is_refused(
    text: str, rule: str
) -> None:
    assert rule in _rules(text)


def test_a_spaced_secret_is_refused_under_the_rule_that_catches_it_unspaced() -> None:
    # The de-spaced view adds no rule of its own: a finding names the detector
    # that recognised the secret, exactly as for the unbroken form.
    assert _rules(_spaced(_AWS_KEY)) == _rules(_AWS_KEY)


# === Gaps 2 and 3: a password, door code or PIN stated as such ================


@pytest.mark.parametrize(
    "text",
    [
        "the root password is hunter2",
        "The Wi-Fi password for the office is Sunflower-2026!",
        "The root password is hunter2.",
        "Password: hunter2",
        "**Password:** hunter2",
        "db password = s3cret!",
        "The VPN passphrase was set to 'blue canary river'",
        "the admin passcode is now 8812ab",
        "The guest Wi-Fi password has been changed to Tulip#77",
        "the root password is h u n t e r 2",
        "the root password is \uff48\uff55\uff4e\uff54\uff45\uff52\uff12",
        "the root pass\u200bword is hunter2",
        "notes: password for operator@example.invalid is Winter2026",
    ],
)
def test_a_password_stated_as_such_is_refused(text: str) -> None:
    assert _STATEMENT in _rules(text)


@pytest.mark.parametrize(
    "text",
    [
        "the door code is 4471",
        "The door code for building 3 is 4471.",
        "The alarm code for the shop is 90210",
        "access code: 7713#",
        "The gate code is 4 4 7 1",
        "PIN: 4471",
        "The PIN for my debit card is 4471.",
        "The pin code is 004471",
        "door_code=4471",
    ],
)
def test_a_door_code_or_pin_stated_as_such_is_refused(text: str) -> None:
    assert _STATEMENT in _rules(text)


# === Gap 4: a payment card number =============================================


@pytest.mark.parametrize(
    "text",
    [
        "Card 4111 1111 1111 1111 exp 12/27 CVV 123",
        "4111111111111111",
        "the company card is 5555-5555-5555-4444",
        "Amex 3782 822463 10005, expires 09/28",
        "card number 4111.1111.1111.1111",
        _spaced("4111111111111111"),
        "paid with 4532015112830366 yesterday",
    ],
)
def test_a_payment_card_number_is_refused_with_or_without_expiry(text: str) -> None:
    assert _CARD in _rules(text)


@pytest.mark.parametrize(
    "separator",
    ["\u2010", "\u2011", "\u2012", "\u2013", "\u2014", "\u2015", "\u2212", "\u00b7"],
)
def test_a_card_grouped_with_a_unicode_dash_or_middle_dot_is_refused(
    separator: str,
) -> None:
    # A word processor or a phone turns the hyphen into one of these.
    card = separator.join(["4111", "1111", "1111", "1111"])
    assert _CARD in _rules(f"The card is {card} for the hotel.")
    assert _CARD in _rules(f"Amex {separator.join(['3782', '822463', '10005'])}")
    assert _CARD not in _rules(f"Opening hours 2024{separator}2025, rooms 1200")
    spaced = f" {separator} ".join(["4111", "1111", "1111", "1111"])
    assert _CARD in _rules(f"The card is {spaced} for the hotel.")
    # A lone digit across the separator must not hide the card beside it
    # (the de-spaced view once joined the two into a 17-digit number).
    assert _CARD in _rules(f"4111 1111 1111 1111{separator}5")
    assert _CARD in _rules(f"5{separator}4111 1111 1111 1111")
    assert _CARD in _rules(f"4 1 1 1 1 1 1 1 1 1 1 1 1 1 1 1{separator}5")


@pytest.mark.parametrize(
    "text",
    [
        # Luhn fails.
        "4111 1111 1111 1112",
        # Card-shaped groups but too short.
        "4111 1111 1111",
        # A leading 1 is no card network; this is a millisecond timestamp.
        "1733750400000",
        # Grouped like a date and a time, not a card.
        "2026-12-09 2026-12-10",
        # A plus sign makes it a telephone number.
        "+4111111111111111",
        # Run into letters: part of an identifier, not a card.
        "ref4111111111111111x",
    ],
)
def test_numbers_that_are_not_cards_are_not_refused_as_cards(text: str) -> None:
    assert _CARD not in _rules(text)


@pytest.mark.parametrize(
    "text",
    [
        "4111 1111 1111 1111 12/27",
        "Card 4111 1111 1111 1111 123",
        "4111-1111-1111-1111 123",
        "Visa 4111-1111-1111-1111 09-28",
        "Amex 3782 822463 10005 1234",
        "paid 2026 4111 1111 1111 1111",
        "4111 1111 1111 1111 123",
        # Round 2: a letter beside another group of the run, not the card's.
        "Q3 4111 1111 1111 1111",
        "room B2 4111 1111 1111 1111",
        "card v2 4111-1111-1111-1111 exp 12/27",
        "4111 1111 1111 1111 2nd card",
        "5555 5555 5555 4444 1st",
        "3782 822463 10005 2x",
        # Tab and multi-space alignment.
        "4111\t1111\t1111\t1111",
        "4111  1111  1111  1111",
        "4111   1111   1111   1111",
        # An IBAN masks only itself.
        "CH93 0076 2011 6238 5295 7 4111 1111 1111 1111",
    ],
)
def test_a_grouped_card_beside_another_number_is_refused(text: str) -> None:
    # The security review's P2: the whole run was judged as one number, so an
    # expiry, a CVV or a year joined by a single separator hid the card.
    assert _CARD in _rules(text)


@pytest.mark.parametrize(
    "text",
    [
        "the years 2021 2022 2023 2024 2025",
        "Call +41 31 123 45 67 tomorrow.",
        "IBAN CH93 0076 2011 6238 5295 7",
        "4111 1111 1111 1112 123",
        "CH93 0076 2011 6238 5295 7",
        "DE89 3704 0044 0532 0130 00",
        "DE 89 3704 0044 0532 0130 00",
        "DE89370400440532013000",
        "FR14 2004 1010 0505 0001 3M02 606",
        "IT60 X054 2811 1010 0000 0123 456",
    ],
)
def test_digit_runs_with_no_card_window_are_not_refused(text: str) -> None:
    assert SecretScreen().screen(_FIELD_PATH, text) == ()


def test_the_iban_mask_is_what_keeps_a_card_shaped_account_number_out() -> None:
    # A synthetic DE IBAN (mod-97 valid) whose account digits carry a Visa test
    # number as a 4-4-4-4 window. Without the checksum mask only chance would
    # store it; with a wrong check digit it is no IBAN and the card is seen.
    assert _CARD not in _rules("DE95 4111 1111 1111 1111 00")
    assert _CARD in _rules("DE96 4111 1111 1111 1111 00")


# The networks' public test numbers, one per issuer range in the table:
# Visa, Mastercard 51-55 and 2-series, Amex, Discover, JCB, Diners, UnionPay.
_NETWORK_TEST_NUMBERS = (
    ("4111111111111111", "4111 1111 1111 1111"),
    ("5555555555554444", "5555-5555-5555-4444"),
    ("2223003122003222", "2223 0031 2200 3222"),
    ("378282246310005", "3782 822463 10005"),
    ("6011111111111117", "6011 1111 1111 1117"),
    ("3530111333300000", "3530.1113.3330.0000"),
    ("30569309025904", "3056 930902 5904"),
    ("6200000000000005", "6200 0000 0000 0005"),
)


@pytest.mark.parametrize(
    "text",
    [form for pair in _NETWORK_TEST_NUMBERS for form in pair],
)
def test_every_network_test_number_is_refused_grouped_and_ungrouped(
    text: str,
) -> None:
    assert _CARD in _rules(f"paid with {text} today")


def _luhn_complete(prefix: str, length: int) -> str:
    # The one check digit that makes ``prefix`` padded to ``length`` pass Luhn.
    body = prefix.ljust(length - 1, "0")
    for check in "0123456789":
        candidate = body + check
        total = 0
        for index, character in enumerate(reversed(candidate)):
            value = int(character)
            if index % 2:
                value = value * 2 - 9 if value > 4 else value * 2
            total += value
        if total % 10 == 0:
            return candidate
    raise AssertionError(prefix)


def test_no_thirteen_digit_number_is_a_card() -> None:
    # Visa's 13-digit form is obsolete and dropped, so the whole class -
    # EAN-13 barcodes with it - stores. Swept over every leading pair, each
    # completed to pass Luhn, which is the case the old rule refused.
    for lead in range(10, 100):
        number = _luhn_complete(str(lead), 13)
        assert _CARD not in _rules(f"item {number} in stock"), number


@pytest.mark.parametrize(
    "barcode",
    [
        "4006381333931",
        "4012345678901",
        "5901234123457",
        "7612345678900",
        "4007817327320",
        "3014260115531",
    ],
)
def test_ean_13_barcodes_are_not_cards(barcode: str) -> None:
    assert _CARD not in _rules(f"EAN {barcode} is on the shelf label")


@pytest.mark.parametrize(
    "prefix",
    # 56 and 60 are Maestro, which the table deliberately leaves out.
    ["20", "21", "2721", "33", "35", "3590", "56", "59", "60", "61"],
)
def test_a_luhn_valid_number_outside_every_issuer_range_is_not_a_card(
    prefix: str,
) -> None:
    number = _luhn_complete(prefix, 16)
    grouped = " ".join(number[index : index + 4] for index in range(0, 16, 4))
    assert _CARD not in _rules(f"order {number} shipped")
    assert _CARD not in _rules(f"order {grouped} shipped")


# === The benign corpus ========================================================
#
# Each of these must be storable: no rule at all may fire on it. Every literal
# was run through the real screen before being written here.

_BENIGN = (
    "The password is stored in Vault under the ops folder.",
    "Reset your password before Friday.",
    "PIN the tab so it stays open.",
    "The door code changes monthly.",
    "The door code is on the whiteboard in room 4.",
    "The door code is 4 digits long and changes monthly.",
    "Order 4471-2209 shipped on 2026-12-03.",
    "Order 7731002214 will arrive on Tuesday.",
    "Call the front desk on +41 31 555 12 34.",
    "Operator's mobile is 079 555 12 34.",
    "The Berlin office is on +4930123456789.",
    "Pay to IBAN CH93 0076 2011 6238 5295 7 by the end of the month.",
    "The UK test IBAN is GB29 NWBK 6016 1331 9268 19.",
    "The release went out at 2026-12-09T14:30:00Z.",
    "Invoice 2026-000417 is due on 31.12.2026.",
    "Invoice INV-20261209-00042 was paid.",
    "Invoice 100045671239845 was paid in full.",
    "Supplier invoice 48120093317746 is still open.",
    "Invoice 4000123456789010 was settled last week.",
    "The AHV number format is 756.1234.5678.97.",
    "Timestamp 1733750400000 is midnight UTC.",
    "The password policy requires 12 characters.",
    "The password must be at least 12 characters long.",
    "The password is 16 characters long.",
    "The PIN is 4 digits.",
    "The PIN is a 6-digit number.",
    "The password is 100% managed by IT.",
    "The password is case-sensitive.",
    "The password is the one on the router sticker.",
    "The password manager for the team is Bitwarden.",
    "The password is in 1Password under the Office folder.",
    "Password: see Vault.",
    "password: <redacted>",
    "password: ********",
    "Set DB_PASSWORD=${DB_PASSWORD} in the unit file.",
    "The door code for the garage is written on the key fob.",
    "The alarm code was changed on 2026-11-30.",
    "Access code requests go through the facilities desk.",
    "What is the office Wi-Fi password?",
    "The office Wi-Fi password is a set value.",
    "The PIN for the card is printed on the letter.",
    "Use pin 13 on the Raspberry Pi for the LED.",
    "The meeting is at 14:30 in room 2.04.",
    "Version 2.0.1 shipped with 1234 tests passing.",
    "Ticket 48213 tracks the password reset flow.",
    "The password reset link expires after 24 hours.",
    "Her passcode is the same as last year's.",
    "The password was reset by IT this morning.",
    "Password changes are logged in the audit table.",
    "The access code for the API is in Vault.",
    "Entry code: ask reception.",
    "The Swiss date 09.12.2026 and the time 10:30 are both fine.",
    "The sequence A B C D E F G H labels the grid columns.",
    "The host is 10.0.0.1 and the mask is 255.255.255.0.",
    "Card ending 4471 was charged CHF 120.50.",
    "The password expiry for staff accounts is 90 days.",
    "Rotate the Wi-Fi password every quarter.",
    "Use password = os.environ['DB_PASSWORD'] in settings.",
    "The password file is ~/.pgpass on the build host.",
    "Password: https://vault.example.invalid/42",
    "The door code is valid until 31.12.2026.",
)


def test_the_benign_corpus_is_large_enough_to_mean_something() -> None:
    assert len(_BENIGN) >= 40
    assert len(set(_BENIGN)) == len(_BENIGN)


@pytest.mark.parametrize("text", _BENIGN)
def test_ordinary_office_prose_is_storable(text: str) -> None:
    assert SecretScreen().screen(_FIELD_PATH, text) == ()


# === Field routing =============================================================
#
# The new rules sit in the same rule table as the old ones, so they reach every
# field the screen is handed. evidence_payload keeps them: neither is one of
# the I-97 statistical rules.

_FIELDS = (
    "facts[0].body",
    "facts[0].subject",
    "facts[0].questions[0]",
    "metadata",
    "reason",
    "query",
    "label",
    EVIDENCE_PAYLOAD_FIELD,
)


@pytest.mark.parametrize("field_path", _FIELDS)
@pytest.mark.parametrize(
    ("text", "rule"),
    [
        ("the root password is hunter2", _STATEMENT),
        ("the door code is 4471", _STATEMENT),
        ("Card 4111 1111 1111 1111 exp 12/27", _CARD),
        (_spaced(_AWS_KEY), _AWS),
    ],
)
def test_the_new_coverage_applies_in_every_screened_field(
    field_path: str, text: str, rule: str
) -> None:
    assert rule in _rules(text, field_path)


@pytest.mark.parametrize(
    "query",
    [
        "the wifi password",
        "the office Wi-Fi password",
        "What is the door code for the office?",
        "The office door code is a stored value.",
        "PIN for the company card",
    ],
)
def test_a_recall_query_naming_a_credential_without_a_value_is_not_refused(
    query: str,
) -> None:
    assert SecretScreen().screen("query", query) == ()


def test_the_new_rules_join_the_cairn_owned_vocabulary() -> None:
    assert {_STATEMENT, _CARD} <= CAIRN_RULES <= ALL_RULES


def test_a_luhn_valid_long_invoice_number_is_the_accepted_cost() -> None:
    # Pinned so the price cannot change unnoticed: an unseparated number whose
    # leading digits and length fit a card issuer's range and that passes Luhn
    # is indistinguishable from a card and is refused. Measured over uniform
    # random numbers that is about 2.6% of 16-digit ones, 1.5% at 19 digits,
    # 0.2-0.4% at 14, 15, 17 and 18, and none at 13.
    assert _CARD in _rules("Invoice 4000123456789017 was settled last week.")


@pytest.mark.parametrize(
    "text",
    [
        "hunter2 is the root password",
        "the password Anna uses is hunter2",
        "the password is Sunflower",
        "the password is ab1",
        "das WLAN-Passwort ist Sunflower-2026!",
        "  ".join(_AWS_KEY),
        "AKIA IOSFODNN7EXAMPLE",
        "card 4111 11111111 1111",
        # Maestro is outside the issuer table, and so is 13-digit Visa.
        "Maestro 6000 0000 0000 0007",
        # Only ``.``, ``-``, a tab or one to three spaces join card groups.
        "4111_1111_1111_1111",
        "4111/1111/1111/1111",
        "4111    1111    1111    1111",
        "old Visa 4222222222222",
    ],
)
def test_the_stated_residuals_still_pass(text: str) -> None:
    # Pinned beside the module docstring's residuals, so a change in what the
    # screen catches here is noticed and the docstring corrected with it.
    assert SecretScreen().screen(_FIELD_PATH, text) == ()


# === Linear time ==============================================================

_N = 65536
_LONG_INPUTS = {
    "spaced-letters": "a " * (_N // 2),
    "dotted-letters": "a." * (_N // 2),
    "spaced-digits": "4 " * (_N // 2),
    "card-groups": "4111 " * (_N // 5),
    "digit-dashes": "1-" * (_N // 2),
    "password-is": "password is " * (_N // 12),
    "password-colons": "password:" * (_N // 9),
    "pin-qualifiers": "PIN for a a a a a a " * (_N // 20),
    "door-code-quotes": "door code is '" * (_N // 14),
    "statement-values": "password is hunter " * (_N // 19),
}


@pytest.mark.parametrize("field_path", [_FIELD_PATH, EVIDENCE_PAYLOAD_FIELD])
@pytest.mark.parametrize("name", sorted(_LONG_INPUTS))
def test_screening_a_largest_body_of_new_shapes_takes_well_under_a_second(
    name: str, field_path: str
) -> None:
    text = _LONG_INPUTS[name]
    start = time.perf_counter()
    SecretScreen().screen(field_path, text)
    assert time.perf_counter() - start < 1.0
