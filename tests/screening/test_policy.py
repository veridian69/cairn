import ast
import json
import re
import sys
import unicodedata
from collections.abc import Iterator
from dataclasses import FrozenInstanceError, fields
from pathlib import Path
from uuid import UUID

import pytest

from cairn.authority.credentials import mint_token
from cairn.screening import (
    ALL_RULES,
    POLICY_VERSION,
    SecretFinding,
    SecretScreen,
    audit_reason_code,
    first_finding,
    policy,
)
from cairn.screening.policy import CAIRN_RULES, UPSTREAM_RULES

_CORPUS_PATH = Path(__file__).parent / "secret-corpus.json"
# The bracketed form is the seam's convention (Task 3) and now also the
# wire layer's (`errors._field_path`); trued up here per the Task 3 ledger
# note deferring exactly this to Task 4.
_FIELD_PATH = "facts[0].body"
_DOCUMENT = json.loads(_CORPUS_PATH.read_text(encoding="utf-8"))


def _corpus_entries() -> tuple[dict[str, str], ...]:
    return tuple(
        {
            "rule": str(entry["rule"]),
            "verdict": str(entry["verdict"]),
            "content": str(entry["content"]),
        }
        for entry in _DOCUMENT["entries"]
    )


_ENTRIES = _corpus_entries()


def _rule_identities(findings: tuple[SecretFinding, ...]) -> set[str]:
    return {finding.rule for finding in findings}


@pytest.mark.parametrize(
    ("rule", "verdict", "content"),
    [
        pytest.param(
            entry["rule"],
            entry["verdict"],
            entry["content"],
            id=f"{entry['rule'].rsplit('/', 1)[-1]}-{entry['verdict']}-{index}",
        )
        for index, entry in enumerate(_ENTRIES)
    ],
)
def test_every_corpus_entry_matches_its_recorded_verdict(
    rule: str, verdict: str, content: str
) -> None:
    found = _rule_identities(SecretScreen().screen(_FIELD_PATH, content))
    if verdict == "positive":
        assert rule in found
    else:
        assert rule not in found


def test_the_corpus_exercises_every_rule_identity() -> None:
    # I-75: CI fails if any rule identity is unexercised. This covers the eight
    # Cairn-owned rules and all twenty-six pinned upstream identities, and
    # fails in both directions - an unexercised rule and a corpus entry naming
    # a rule the policy does not have.
    assert {entry["rule"] for entry in _ENTRIES} == ALL_RULES


def test_every_rule_has_both_a_positive_and_a_negative_entry() -> None:
    for rule in ALL_RULES:
        verdicts = {e["verdict"] for e in _ENTRIES if e["rule"] == rule}
        assert verdicts == {"positive", "negative"}, rule


def test_the_policy_version_is_the_frozen_identity() -> None:
    assert POLICY_VERSION == "cairn.secret/v1"


def test_the_corpus_declares_the_policy_it_specifies() -> None:
    assert _DOCUMENT["policy"] == POLICY_VERSION


def test_screening_empty_text_finds_nothing() -> None:
    assert SecretScreen().screen(_FIELD_PATH, "") == ()


def test_screening_ordinary_prose_finds_nothing() -> None:
    prose = "The reconciliation loop retried twice and then settled on Friday."
    assert SecretScreen().screen(_FIELD_PATH, prose) == ()


def test_a_finding_carries_a_rule_identity_and_a_field_path_and_nothing_else() -> None:
    # I-31: a finding may not disclose the matched text, its offsets or its
    # surrounding context, so it cannot leak what it found even if mishandled.
    assert tuple(field.name for field in fields(SecretFinding)) == (
        "rule",
        "field_path",
    )


def test_a_finding_is_frozen() -> None:
    finding = SecretFinding(rule=f"{POLICY_VERSION}/pem-block", field_path=_FIELD_PATH)
    with pytest.raises(FrozenInstanceError):
        finding.rule = "other"  # type: ignore[misc]


def test_a_finding_echoes_the_field_path_it_was_given() -> None:
    content = "-----BEGIN PRIVATE KEY-----"
    findings = SecretScreen().screen("metadata.canonical", content)
    assert findings != ()
    assert {finding.field_path for finding in findings} == {"metadata.canonical"}


def test_no_finding_repr_discloses_the_content_that_produced_it() -> None:
    for entry in _ENTRIES:
        if entry["verdict"] != "positive":
            continue
        findings = SecretScreen().screen(_FIELD_PATH, entry["content"])
        rendered = repr(findings)
        for token in entry["content"].split():
            if len(token) >= 16:
                assert token not in rendered


def test_screen_returns_only_identities_from_the_closed_vocabulary() -> None:
    for entry in _ENTRIES:
        findings = SecretScreen().screen(_FIELD_PATH, entry["content"])
        assert _rule_identities(findings) <= ALL_RULES


def test_findings_are_sorted_by_field_path_then_rule() -> None:
    content = (
        "-----BEGIN RSA PRIVATE KEY-----\n"
        "Authorization: Bearer c3ludGhldGljLWJlYXJlci12YWx1ZS0wMDAwMDA\n"
        "postgres://cairn_app:synthetic-passphrase@db.example.invalid/cairn\n"
    )
    findings = SecretScreen().screen(_FIELD_PATH, content)
    assert len(findings) >= 3
    keys = [(finding.field_path, finding.rule) for finding in findings]
    assert keys == sorted(keys)


def test_a_rule_matching_repeatedly_yields_exactly_one_finding() -> None:
    # SecretFinding carries no offset, so two matches of one rule would be two
    # identical values. Collapsing them is forced by the value's shape. The
    # upstream PrivateKeyDetector fires on this content too, which is why the
    # assertion counts one rule rather than the whole result.
    once = "-----BEGIN RSA PRIVATE KEY-----"
    findings = SecretScreen().screen(_FIELD_PATH, f"{once}\n{once}\n{once}")
    rules = [finding.rule for finding in findings]
    assert rules.count(f"{POLICY_VERSION}/pem-block") == 1
    assert len(rules) == len(set(rules))


def test_the_cairn_owned_and_upstream_vocabularies_partition_the_policy() -> None:
    assert CAIRN_RULES | UPSTREAM_RULES == ALL_RULES
    assert CAIRN_RULES & UPSTREAM_RULES == frozenset()
    assert len(CAIRN_RULES) == 8
    assert len(UPSTREAM_RULES) == 26


def test_the_corpus_keeps_a_positive_that_only_the_hex_floor_catches() -> None:
    # The base64 floor is 3.5 and the hex floor 2.5. Every other hex value in
    # the corpus sits near 3.95 entropy and trips the base64 floor first, so
    # without a case between the two floors the hex floor is unreachable and
    # the ruling that set it is dead policy. The parametrised corpus test
    # cannot notice this entry being deleted - it would simply run one case
    # fewer - so the corpus is pinned here rather than the behaviour, which
    # that test already covers.
    positives = {
        entry["content"] for entry in _ENTRIES if entry["verdict"] == "positive"
    }
    assert "api_key: 0011223344556677" in positives


def test_a_candidate_beyond_the_keyword_window_does_not_fire() -> None:
    rule = f"{POLICY_VERSION}/contextual-entropy"
    secret = "Zm9vYmFyc3ludGhldGljcGFzc3dvcmR2YWx1ZQ"
    near = f"password {'x' * 8} {secret}"
    far = f"password {'x' * 200} {secret}"
    assert rule in _rule_identities(SecretScreen().screen(_FIELD_PATH, near))
    assert rule not in _rule_identities(SecretScreen().screen(_FIELD_PATH, far))


# === I-98: word-shaped candidates need a labelling keyword ===================
#
# Every literal below was run through the real ``SecretScreen`` before being
# written here, against both the old and the new rule.

_ENTROPY_RULE = f"{POLICY_VERSION}/contextual-entropy"


@pytest.mark.parametrize(
    "text",
    [
        "The credential path is cairn-credential-probe-vps",
        "The secret screen refused the fact under contextual-entropy today.",
        "token rotation runs from the relay-credential-alpha-host unit",
        "password resets go through the self-service-portal-helper flow",
        "the secret work is on branch spike/secret-screen-labelled-words",
        "the token helper lives in docs/operations/client_cutover_instructions",
    ],
)
def test_word_shaped_identifiers_in_prose_do_not_fire(text: str) -> None:
    assert _ENTROPY_RULE not in _rule_identities(
        SecretScreen().screen(_FIELD_PATH, text)
    )


@pytest.mark.parametrize(
    "text",
    [
        "credential: winter-meadow-copper-lantern",
        "password=winter-meadow-copper-lantern",
        "the password is winter-meadow-copper-lantern",
        "The Passphrase was 'winter-meadow-copper-lantern'",
        "password-winter-meadow-copper-lantern",
        "secret_winter_meadow_copper_lantern",
        "token: qzxvbnml-kjhgfdsa-poiuytre",
        "passphrase: winter/meadow/copper/lantern",
        "password/winter/meadow/copper/lantern",
        "token, unrelated; password: winter-meadow-copper-lantern",
        "password:\nwinter-meadow-copper-lantern",
        "password： winter-meadow-copper-lantern",
        "password:​ winter-meadow-copper-lantern",
        "api-key: winter-meadow-copper-lantern",
        "access_key=winter-meadow-copper-lantern",
        "token: abcdefghijkl-mnopqrstuvwx-yzabcdefghij",
    ],
)
def test_a_labelled_word_passphrase_still_fires(text: str) -> None:
    assert _ENTROPY_RULE in _rule_identities(SecretScreen().screen(_FIELD_PATH, text))


# Amendment, 14 October 2026 (v0.7.16): labels are default-deny. Each of these
# is labelled in ``contextual-entropy`` itself; under v0.7.15 that rule missed
# them all, though other rules caught a few (``"password": X``, ``db_password=X``).
@pytest.mark.parametrize(
    "text",
    [
        '"password": "winter-meadow-copper-lantern"',
        "{'secret': 'winter-meadow-copper-lantern'}",
        "`token`: `winter-meadow-copper-lantern`",
        '"password" is winter-meadow-copper-lantern',
        "password:\n  - winter-meadow-copper-lantern",
        'password := "winter-meadow-copper-lantern"',
        "<password>winter-meadow-copper-lantern</password>",
        "--password winter-meadow-copper-lantern",
        "secret_key: winter-meadow-copper-lantern",
        "secret-key: winter-meadow-copper-lantern",
        "password: |-\n  winter-meadow-copper-lantern",
        "password: &pw winter-meadow-copper-lantern",
        "password: !!str winter-meadow-copper-lantern",
        '{"credentials": ["winter-meadow-copper-lantern"]}',
        'password = """winter-meadow-copper-lantern"""',
        "password = <<EOF\nwinter-meadow-copper-lantern\nEOF",
        '<input name="password" value="winter-meadow-copper-lantern">',
        "<password><![CDATA[winter-meadow-copper-lantern]]></password>",
        "ALTER ROLE alice PASSWORD\n'winter-meadow-copper-lantern';",
        "connect(password=r'winter-meadow-copper-lantern')",
        "wget --http-password winter-meadow-copper-lantern",
        "--secret-key winter-meadow-copper-lantern",
        "--password-raw winter-meadow-copper-lantern",
        # A long flag is judged on its whole word, not a window-sized slice.
        "--" + "a-" * 32 + "password winter-meadow-copper-lantern",
        # A wrapped flag is still a flag.
        "Use `--password-raw winter-meadow-copper-lantern`",
        '"--password-raw winter-meadow-copper-lantern"',
        "'--password-raw winter-meadow-copper-lantern'",
        "“--password-raw winter-meadow-copper-lantern”",
        "‘--password-raw winter-meadow-copper-lantern’",
        "(--password-raw winter-meadow-copper-lantern)",
        "[--password-raw winter-meadow-copper-lantern]",
        "{--password-raw winter-meadow-copper-lantern}",
        "(`--password-raw winter-meadow-copper-lantern`)",
        "**--password-raw winter-meadow-copper-lantern**",
        ">--password-raw winter-meadow-copper-lantern",
        'X="--password-raw winter-meadow-copper-lantern"',
        "_--password-raw_ winter-meadow-copper-lantern",
        "~~--password-raw winter-meadow-copper-lantern~~",
        "<--password-raw winter-meadow-copper-lantern>",
        "X=--password-raw winter-meadow-copper-lantern",
        'A[0]="--password-raw winter-meadow-copper-lantern"',
        'A+="--password-raw winter-meadow-copper-lantern"',
        "a=b=--password-raw winter-meadow-copper-lantern",
        "${A}==--password-raw winter-meadow-copper-lantern",
        "$(--password-raw winter-meadow-copper-lantern)",
        "env:\n- name: PASSWORD\n  value: winter-meadow-copper-lantern",
        "Authorization: Bearer winter-meadow-copper-lantern",
        "**password**: winter-meadow-copper-lantern",
        # The price, ruled by Operator: a colon or quotes in the gap label status
        # notes too, as v0.7.14 did.
        "password: harmless winter-meadow-copper-lantern",
        "token rotation: relay-credential-alpha-host restarted",
        'Credential "relay-credential-alpha-host" rotated today',
        "secret_screen: labelled-words-amendment",
        # Ruled the same day: a gap of only spaces or punctuation is a label,
        # so .netrc lines and directives are caught, and so are terse notes.
        "machine x login y password winter-meadow-copper-lantern",
        "set $password winter-meadow-copper-lantern;",
        "SetEnv PASSWORD winter-meadow-copper-lantern",
        "password (winter-meadow-copper-lantern)",
        "password - winter-meadow-copper-lantern",
        "password, winter-meadow-copper-lantern",
        "password ’winter-meadow-copper-lantern’",
        "-password winter-meadow-copper-lantern",
        "<db-password>winter-meadow-copper-lantern</db-password>",
        "<http-password>winter-meadow-copper-lantern</http-password>",
        "<é-password>winter-meadow-copper-lantern</é-password>",
        "<" + "a" * 70 + "-password>winter-meadow-copper-lantern",
        "PASSWORD_1 winter-meadow-copper-lantern",
        "password(1) winter-meadow-copper-lantern",
        "password ፩ winter-meadow-copper-lantern",
        "the token relay-credential-alpha-host was rotated",
        "Compared branches fix--token contextual-entropy-handler.",
    ],
)
def test_anything_but_prose_in_the_gap_labels(text: str) -> None:
    assert _ENTROPY_RULE in _rule_identities(SecretScreen().screen(_FIELD_PATH, text))


@pytest.mark.parametrize(
    "text",
    [
        "token rotation (see relay-credential-alpha-host) is done",
        "the credential path is now cairn-credential-probe-vps",
        # Arrows are prose; ``>`` labels only as a tag.
        "token -> relay-credential-alpha-host",
        "token > relay-credential-alpha-host",
        "rotated the token for relay-credential-alpha-host today",
        # A tag labels only when its name ends with the keyword.
        "The <db-token/> element is documented in winter-meadow-copper-lantern",
        "The <db-token-name> element is documented in winter-meadow-copper-lantern",
        # A flag labels only the value directly after it, and must start a word.
        "--password resets go through the self-service-portal-helper flow",
        "(--password-raw resets go through the self-service-portal-helper flow)",
        "**--password-raw resets go through the self-service-portal-helper flow**",
        "the secret_screen work lives in docs/operations/client_cutover_instructions",
    ],
)
def test_a_prose_gap_does_not_label(text: str) -> None:
    assert _ENTROPY_RULE not in _rule_identities(
        SecretScreen().screen(_FIELD_PATH, text)
    )


@pytest.mark.parametrize(
    "text",
    [
        "credential: aB3xY9kQ-7mZ2pL5v-N8wR4tG6",
        "credential: AKIA-IOSFODNN7EXAMPLE",
        "credential: W10-FREEZE-7c41ab",
        "the credential store holds aB3xY9kQ7mZ2pL5vN8wR4tG6 for now",
        # A thirteen-letter segment is past the word bound.
        "the token sits near abcdefghijklm-nopqrstuvwxy-zabcdefghijk",
    ],
)
def test_candidates_that_are_not_word_shaped_keep_the_window_test(text: str) -> None:
    assert _ENTROPY_RULE in _rule_identities(SecretScreen().screen(_FIELD_PATH, text))


@pytest.mark.parametrize(
    "text",
    [
        "the vault password, for the record, winter-meadow-copper-lantern",
        "prefix-password-winter-meadow-copper-lantern",
        "the token sits near abcdefghijkl-mnopqrstuvwx-yzabcdefghij",
    ],
)
def test_an_unlabelled_word_passphrase_is_the_accepted_residual(text: str) -> None:
    # Pinned so the residual I-98 accepts cannot widen or vanish unnoticed.
    assert _ENTROPY_RULE not in _rule_identities(
        SecretScreen().screen(_FIELD_PATH, text)
    )


def test_word_shape_is_judged_after_uuid_excision() -> None:
    uuid = "3fa85f64-5717-4562-b3fc-2c963f66afa6"
    screen = SecretScreen()
    assert screen.screen(_FIELD_PATH, f"credential: {uuid}") == ()
    # Excision leaves a leading hyphen, so this one is not word-shaped.
    trailing = f"credential: {uuid}-winter-meadow-copper-lantern"
    assert _ENTROPY_RULE in _rule_identities(screen.screen(_FIELD_PATH, trailing))
    # Excision leaves winter-meadow-copper-lantern: word-shaped, so the label
    # decides.
    interior = f"winter-meadow{uuid}-copper-lantern"
    assert _ENTROPY_RULE in _rule_identities(
        screen.screen(_FIELD_PATH, f"credential: {interior}")
    )
    assert _ENTROPY_RULE not in _rule_identities(
        screen.screen(_FIELD_PATH, f"credential for {interior}")
    )


# === Amendment, 14 October 2026: digit after a prefix keyword ================


@pytest.mark.parametrize(
    "text",
    [
        "token2-build-runner-service",
        "password9-reset-service-helper",
        "TOKEN2-build-runner-service",
        "secret3_build_runner_service",
        "token2/build/runner/service",
        # Keyword inside a longer run is not the run's own prefix.
        "build-token2-runner-service-helper",
        # Accepted residual: a digit unlabels a real word passphrase too.
        "password1-winter-meadow-copper-lantern",
        "api-key1-winter-meadow-copper-lantern",
        "access_key1-winter-meadow-copper-lantern",
    ],
)
def test_a_digit_after_a_prefix_keyword_is_not_a_label(text: str) -> None:
    assert _ENTROPY_RULE not in _rule_identities(
        SecretScreen().screen(_FIELD_PATH, text)
    )


@pytest.mark.parametrize(
    "text",
    [
        "password-winter-meadow-copper-lantern",
        "PASSWORD-winter-meadow-copper-lantern",
        "secret_winter-meadow-copper",
        "token-saver/backlog-STATE",
        "token/winter/meadow/copper/lantern",
        # The no-digit pairs of the residual cases above.
        "api-key-winter-meadow-copper-lantern",
        "access_key-winter-meadow-copper-lantern",
    ],
)
def test_a_joiner_after_a_prefix_keyword_still_labels(text: str) -> None:
    assert _ENTROPY_RULE in _rule_identities(SecretScreen().screen(_FIELD_PATH, text))


# === Amendment, 14 October 2026: file names ==================================


@pytest.mark.parametrize(
    "text",
    [
        "The state file is .token-saver/backlog-STATE.md",
        "token runner at .token-saver/p4-run/cf-adapter.sh",
        "secret rules live in src/cairn/screening/Policy_V1.py",
        "credential stored in ~/.config/cairn/credential-probe-vps.json",
        "the token helper lives in docs/operations/P4-Window-Cutover",
        # Accepted residual (Operator, 14 October 2026): the extension is the exemption.
        "credential: winter-meadow-copper-lantern.txt",
        "credential: qzxvbnmlkjhgfdsaoiuytrewpc.txt",
        "credential: Qzxvbnmlkjhgfdsaoiuytrewpc.txt",
        # ``=`` joins the label into the run; each piece is judged on its own.
        "credential=relay-credential-alpha-host.json",
        "password: winter-meadow-copper-lantern.abcdefgh",
    ],
)
def test_file_names_beside_a_keyword_do_not_fire(text: str) -> None:
    assert _ENTROPY_RULE not in _rule_identities(
        SecretScreen().screen(_FIELD_PATH, text)
    )


@pytest.mark.parametrize(
    "text",
    [
        # Hex digits and joiners alone are never a file name.
        "token cache 4c1d90eb27f5a3608b9e2d47f0a6c853.json",
        "credential: abcdef0123456789.txt",
        "credential: abcdefabcdefabcdefabcdefabcdefab.json",
        "credential: 01234567890123456789012345678901.json",
        "credential: 4c1d90eb-27f5a360-8b9e2d47.json",
        "credential=abcdef0123456789.json",
        "credential=aB3xY9kQ7mZ2pL5vN8wR4tG6.json",
        "aB3xY9kQ7mZ2pL5vN8wR4tG6=relay-credential-alpha-host.json",
        # Unlabelled, joined hex is not word-shaped either.
        "credential cache abcdef0123456789-ABCDEF0123456789",
        "credential cache abcdef0123456789_ABCDEF0123456789.json",
        "credential cache abcdef0123456789/ABCDEF0123456789",
        # Nine characters is not an extension.
        "password: winter-meadow-copper-lantern.abcdefghi",
        # The extension exempts one occurrence, not every copy of the run.
        "password: winter-meadow-copper-lantern.txt, password: "
        "winter-meadow-copper-lantern",
        "credential: aB3xY9kQ7mZ2pL5vN8wR4tG6.txt",
        # The full stop ends the sentence: no extension follows the run.
        "password=Zm9vYmFyc3ludGhldGljcGFzc3dvcmR2YWx1ZQ.",
        "token: eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abc",
        "credential: AKIA-IOSFODNN7EXAMPLE.csv",
        "credential: W10-FREEZE-7c41ab",
        "password: Winter-Meadow-Copper-Lantern",
        "password: token-saver/backlog-STATE",
    ],
)
def test_candidates_that_are_not_file_names_still_fire(text: str) -> None:
    assert _ENTROPY_RULE in _rule_identities(SecretScreen().screen(_FIELD_PATH, text))


def test_the_authorization_header_floor_is_exact_on_both_sides() -> None:
    rule = f"{POLICY_VERSION}/authorization-header"
    fifteen = SecretScreen().screen(_FIELD_PATH, f"Authorization: Bearer {'a1' * 7}b")
    sixteen = SecretScreen().screen(_FIELD_PATH, f"Authorization: Bearer {'a1' * 8}")
    assert rule not in _rule_identities(fifteen)
    assert rule in _rule_identities(sixteen)


def test_a_digit_free_authorization_value_is_not_credential_shaped() -> None:
    # The value charset admits ``-``, ``_`` and ``.``, so without the digit
    # requirement any sixteen-character hyphenated placeholder or reason code
    # after "authorization:" was permanently rejected — facts *about*
    # authorisation behaviour became unwritable. A real credential without a
    # digit is vanishingly rare, and contextual entropy (``bearer`` is a
    # keyword) remains in front of the residual.
    rule = f"{POLICY_VERSION}/authorization-header"
    screen = SecretScreen()
    placeholder = "set Authorization: Bearer your-token-goes-here"
    reason_code = "authorization: revocation_not_authorised"
    assert rule not in _rule_identities(screen.screen(_FIELD_PATH, placeholder))
    assert rule not in _rule_identities(screen.screen(_FIELD_PATH, reason_code))


@pytest.mark.parametrize(
    ("content", "rule"),
    [
        pytest.param(
            "-----BE​GIN RSA PRIVATE KEY-----",
            f"{POLICY_VERSION}/pem-block",
            id="zero-width-space-inside-a-literal",
        ),
        pytest.param(
            "AK­IA0123456789ABCDEF",
            f"{POLICY_VERSION}/upstream/AWSKeyDetector",
            id="soft-hyphen-inside-a-token",
        ),
        pytest.param(
            "ＡＫＩＡ" + "0123456789ABCDEF",
            f"{POLICY_VERSION}/upstream/AWSKeyDetector",
            id="fullwidth-transliteration",
        ),
    ],
)
def test_an_obfuscated_secret_is_folded_before_screening(
    content: str, rule: str
) -> None:
    # Each of these evaded the whole policy before the fold: every rule is an
    # ASCII-literal pattern, so one invisible character or one fullwidth letter
    # was enough. The accidental case - a key pasted out of a web page or a PDF
    # with formatting characters still in it - is the one this buys down.
    assert rule in _rule_identities(SecretScreen().screen(_FIELD_PATH, content))


def test_the_declined_obfuscations_are_recorded_as_still_evading() -> None:
    # Stated in the module docstring rather than fixed, so the claim is pinned
    # here too: if either ever starts being caught, the docstring is wrong and
    # this test says so. A homoglyph survives NFKC, and a format character
    # substituted for a required space leaves its neighbours joined.
    screen = SecretScreen()
    homoglyph = "АKIA0123456789ABCDEF"
    substituted = "-----BEGIN RSA PRIVATE​KEY-----"
    assert _rule_identities(screen.screen(_FIELD_PATH, homoglyph)) == set()
    assert f"{POLICY_VERSION}/pem-block" not in _rule_identities(
        screen.screen(_FIELD_PATH, substituted)
    )


def test_ascii_text_passes_through_the_fold_unchanged() -> None:
    # The fast path is provably the identity, not merely an optimisation: ASCII
    # is NFKC-normal and the lowest format character is U+00AD.
    for entry in _ENTRIES:
        if entry["content"].isascii():
            assert policy.normalise_for_screening(entry["content"]) is entry["content"]


def test_the_pinned_format_characters_match_the_running_unicode_database() -> None:
    # The same shape as P-25's detector parity check: the constant is pinned so
    # nothing is swept at import, and this fails if a Python upgrade adds a
    # format character that would otherwise leave a hole.
    live = {
        codepoint
        for codepoint in range(sys.maxunicode + 1)
        if unicodedata.category(chr(codepoint)) == "Cf"
    }
    assert set(policy._FORMAT_CHARACTERS) == live


def test_the_fold_is_idempotent_across_an_exposed_composition_boundary() -> None:
    # The closure-review finding over c9ccda2: U+200B has combining class 0,
    # so it blocks canonical composition — a fold that normalises before
    # stripping leaves A + U+030A exposed, and a second application composes
    # them to Å. The fold must be its own fixed point or the custody seam's
    # pre-folded copy is screened over a rendering the policy never judged.
    text = "client_secretA\u200b\u030a: 0011223344556677"
    once = policy.normalise_for_screening(text)
    assert policy.normalise_for_screening(once) == once


def test_screening_a_pre_folded_copy_changes_no_verdict() -> None:
    # The invariant the custody seam's masked() relies on (I-96): it hands
    # ``screen`` a pre-folded copy, so folding must move no finding.
    screen = SecretScreen()
    text = "client_secretA\u200b\u030a: 0011223344556677"
    folded = policy.normalise_for_screening(text)
    assert screen.screen(_FIELD_PATH, folded) == screen.screen(_FIELD_PATH, text)


def test_nfkc_reintroduces_no_format_character() -> None:
    # The idempotence proof's premise: stripping first is stable only because
    # NFKC never emits a format character. Pinned like the Cf parity check
    # above so a Unicode database upgrade cannot silently break it.
    for codepoint in range(sys.maxunicode + 1):
        character = chr(codepoint)
        if unicodedata.category(character) in {"Cf", "Cs"}:
            continue
        normalised = unicodedata.normalize("NFKC", character)
        assert not any(unicodedata.category(folded) == "Cf" for folded in normalised), (
            hex(codepoint)
        )


def test_screen_is_deterministic_across_repeated_calls() -> None:
    screen = SecretScreen()
    for entry in _ENTRIES:
        first = screen.screen(_FIELD_PATH, entry["content"])
        second = screen.screen(_FIELD_PATH, entry["content"])
        assert first == second


def test_screen_keeps_no_state_between_interleaved_calls() -> None:
    # P-24: no state between calls. A screen that accumulated anything would
    # give a different answer for the same input depending on what preceded it.
    screen = SecretScreen()
    clean = "The reconciliation loop retried twice."
    dirty = "-----BEGIN RSA PRIVATE KEY-----"
    baseline_clean = screen.screen(_FIELD_PATH, clean)
    baseline_dirty = screen.screen(_FIELD_PATH, dirty)
    for _ in range(3):
        assert screen.screen(_FIELD_PATH, dirty) == baseline_dirty
        assert screen.screen(_FIELD_PATH, clean) == baseline_clean


def test_the_screen_catches_a_token_minted_by_the_real_credential_path() -> None:
    # policy.py cannot import cairn.authority.credentials - that module reaches
    # into the catalogue and this screen is pure - so I-62's pattern is
    # necessarily written out twice. This is what stops the two copies drifting
    # apart: a token minted by the real path must still be caught here, whatever
    # either pattern says.
    minted = mint_token(
        UUID("11111111-1111-4111-8111-111111111111"),
        lambda size: bytes(range(size)),
    )
    findings = SecretScreen().screen(_FIELD_PATH, f"the worker used {minted.text}")
    assert f"{POLICY_VERSION}/cairn-token" in _rule_identities(findings)


def test_the_screening_package_imports_nothing_that_could_make_it_impure() -> None:
    # Purity is expressed structurally in this codebase rather than declared,
    # as in cairn.authority.grants. Reading the import graph pins the absence a
    # reader would otherwise take on trust, and pins the plan's "no transport
    # or catalogue imports" constraint in the same assertion. P-23's module
    # split is pinned too: only upstream.py may reach for detect_secrets.
    allowed = {
        "bisect",
        "cairn",
        "collections",
        "dataclasses",
        "detect_secrets",
        "math",
        "re",
        "typing",
        "unicodedata",
    }
    package = Path(__file__).parents[2] / "src" / "cairn" / "screening"
    modules = sorted(package.glob("*.py"))
    assert [module.name for module in modules] == [
        "__init__.py",
        "keyword.py",
        "policy.py",
        "upstream.py",
    ]
    for module in modules:
        roots: set[str] = set()
        internal: set[str] = set()
        for node in ast.walk(ast.parse(module.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    roots.add(alias.name.split(".")[0])
                    if alias.name.startswith("cairn"):
                        internal.add(alias.name)
            elif isinstance(node, ast.ImportFrom):
                # "from . import transport" carries no module name, so guarding
                # on node.module would let a relative import past unseen.
                name = node.module or "."
                roots.add(name.split(".")[0])
                if name == "." or name.startswith("cairn"):
                    internal.add(name)
        assert roots <= allowed, (module.name, roots - allowed)
        for name in internal:
            assert name.startswith("cairn.screening."), (module.name, name)
        if module.name != "upstream.py":
            assert "detect_secrets" not in roots, module.name


# === The audit reason codes (P-26) ===========================================

# Written out rather than derived. ``audit_reason_code`` computes the stem so
# that it cannot fall out of step with the rule vocabulary, which leaves this
# literal as the only thing pinning what the derivation actually produces: an
# expectation built by calling the function would agree with any rewrite of
# it, including a wrong one. Changing a value here changes what an operator's
# audit query matches, so it is a policy change and should read as one.
_AUDIT_REASON_CODES = {
    "cairn.secret/v1/authorization-header": "secret_authorization_header",
    "cairn.secret/v1/cairn-token": "secret_cairn_token",
    "cairn.secret/v1/contextual-entropy": "secret_contextual_entropy",
    "cairn.secret/v1/credential-statement": "secret_credential_statement",
    "cairn.secret/v1/credential-uri": "secret_credential_uri",
    "cairn.secret/v1/payment-card": "secret_payment_card",
    "cairn.secret/v1/pem-block": "secret_pem_block",
    "cairn.secret/v1/provider-token": "secret_provider_token",
    "cairn.secret/v1/upstream/AWSKeyDetector": "secret_upstream_awskeydetector",
    "cairn.secret/v1/upstream/ArtifactoryDetector": (
        "secret_upstream_artifactorydetector"
    ),
    "cairn.secret/v1/upstream/AzureStorageKeyDetector": (
        "secret_upstream_azurestoragekeydetector"
    ),
    "cairn.secret/v1/upstream/Base64HighEntropyString": (
        "secret_upstream_base64highentropystring"
    ),
    "cairn.secret/v1/upstream/BasicAuthDetector": "secret_upstream_basicauthdetector",
    "cairn.secret/v1/upstream/CloudantDetector": "secret_upstream_cloudantdetector",
    "cairn.secret/v1/upstream/DiscordBotTokenDetector": (
        "secret_upstream_discordbottokendetector"
    ),
    "cairn.secret/v1/upstream/GitHubTokenDetector": (
        "secret_upstream_githubtokendetector"
    ),
    "cairn.secret/v1/upstream/GitLabTokenDetector": (
        "secret_upstream_gitlabtokendetector"
    ),
    "cairn.secret/v1/upstream/HexHighEntropyString": (
        "secret_upstream_hexhighentropystring"
    ),
    "cairn.secret/v1/upstream/IbmCloudIamDetector": (
        "secret_upstream_ibmcloudiamdetector"
    ),
    "cairn.secret/v1/upstream/IbmCosHmacDetector": "secret_upstream_ibmcoshmacdetector",
    "cairn.secret/v1/upstream/JwtTokenDetector": "secret_upstream_jwttokendetector",
    "cairn.secret/v1/upstream/KeywordDetector": "secret_upstream_keyworddetector",
    "cairn.secret/v1/upstream/MailchimpDetector": "secret_upstream_mailchimpdetector",
    "cairn.secret/v1/upstream/NpmDetector": "secret_upstream_npmdetector",
    "cairn.secret/v1/upstream/OpenAIDetector": "secret_upstream_openaidetector",
    "cairn.secret/v1/upstream/PrivateKeyDetector": "secret_upstream_privatekeydetector",
    "cairn.secret/v1/upstream/PypiTokenDetector": "secret_upstream_pypitokendetector",
    "cairn.secret/v1/upstream/SendGridDetector": "secret_upstream_sendgriddetector",
    "cairn.secret/v1/upstream/SlackDetector": "secret_upstream_slackdetector",
    "cairn.secret/v1/upstream/SoftlayerDetector": "secret_upstream_softlayerdetector",
    "cairn.secret/v1/upstream/SquareOAuthDetector": (
        "secret_upstream_squareoauthdetector"
    ),
    "cairn.secret/v1/upstream/StripeDetector": "secret_upstream_stripedetector",
    "cairn.secret/v1/upstream/TelegramBotTokenDetector": (
        "secret_upstream_telegrambottokendetector"
    ),
    "cairn.secret/v1/upstream/TwilioKeyDetector": "secret_upstream_twiliokeydetector",
}


def test_the_audit_reason_codes_are_the_frozen_enumeration() -> None:
    assert {rule: audit_reason_code(rule) for rule in ALL_RULES} == (
        _AUDIT_REASON_CODES
    )


def test_every_rule_has_a_distinct_audit_reason_code() -> None:
    """A collision would make a denial event ambiguous about which rule fired,
    which is the one thing P-26 asks the reason code to carry."""
    assert len(set(_AUDIT_REASON_CODES.values())) == len(ALL_RULES)


@pytest.mark.parametrize("reason_code", sorted(_AUDIT_REASON_CODES.values()))
def test_every_audit_reason_code_satisfies_the_audit_grammar(reason_code: str) -> None:
    """``cairn.audit/v1`` rejects a malformed reason code with
    ``invalid_reason_code``, and it would do so *while appending the denial* —
    turning a clean refusal into an internal error. This is a duplicate of
    ``audit._REASON_CODE`` on purpose: the two modules must agree, and the
    screening side must fail here rather than in production."""
    assert re.fullmatch(r"[a-z](?:[a-z0-9_]{0,61}[a-z0-9])?", reason_code)


# === first_finding, the seam's field walk ====================================


def test_first_finding_returns_none_when_every_field_is_clean() -> None:
    screen = SecretScreen()

    assert (
        first_finding(screen, (("a", "the build is green"), ("b", "attempt 2"))) is None
    )


def test_first_finding_stops_at_the_first_dirty_field() -> None:
    screen = SecretScreen()
    pem = "-----BEGIN RSA PRIVATE KEY-----"

    finding = first_finding(screen, (("a", "clean"), ("b", pem), ("c", pem)))

    assert finding == SecretFinding(rule=f"{POLICY_VERSION}/pem-block", field_path="b")


def test_first_finding_does_not_evaluate_fields_beyond_the_first_dirty_one() -> None:
    """Not merely an optimisation. The evidence payload is decoded lazily
    because it is a mebibyte wide, so a caller that materialised every field
    before screening would pay for a decode nobody reads."""

    def fields() -> Iterator[tuple[str, str]]:
        yield "a", "-----BEGIN RSA PRIVATE KEY-----"
        raise AssertionError("the second field was evaluated")

    assert first_finding(SecretScreen(), fields()) is not None


def test_first_finding_returns_the_lowest_sorted_rule_within_a_field() -> None:
    """A PEM block trips both the Cairn-owned rule and the upstream detector.
    ``screen`` sorts by ``(field_path, rule)``, so the caller is told about
    ``pem-block`` rather than about whichever rule happened to run first."""
    screen = SecretScreen()
    pem = (
        "-----BEGIN RSA PRIVATE KEY-----\n"
        "MIIEowIBAAKCAQEA\n"
        "-----END RSA PRIVATE KEY-----"
    )

    assert len(screen.screen("a", pem)) == 2
    finding = first_finding(screen, (("a", pem),))
    assert finding == SecretFinding(rule=f"{POLICY_VERSION}/pem-block", field_path="a")


def test_one_inserted_character_defeats_every_literal_rule() -> None:
    """The residual the Task 3 review surfaced, pinned so it cannot silently
    become false — or silently get worse. A hyphen, a space and a JSON escape
    all break a literal match equally; the escape is not a distinct weakness,
    which is the argument against adding an escape-decoding pass for it."""
    screen = SecretScreen()

    for evaded in (
        "AKIA-IOSFODNN7EXAMPLE",
        "AKIA IOSFODNN7EXAMPLE",
        "AKIA\\u0049OSFODNN7EXAMPLE",
        "-----BEGIN RSA PRIVATE\\u0020KEY-----",
    ):
        assert screen.screen("facts[0].body", evaded) == ()

    assert screen.screen("facts[0].body", "AKIAIOSFODNN7EXAMPLE") != ()


def test_contextual_entropy_still_backstops_an_escaped_secret() -> None:
    """Why the entry above calls the backstop real. The escape fractures the
    candidate run, but the tail is still sixteen characters of candidate
    charset inside the keyword window, so a labelled secret is still caught.
    Since v2.0.2 the labelled value is a stated credential as well."""
    screen = SecretScreen()

    findings = screen.screen("facts[0].body", "password=AKIA\\u0049OSFODNN7EXAMPLE")

    assert [finding.rule for finding in findings] == [
        f"{POLICY_VERSION}/contextual-entropy",
        f"{POLICY_VERSION}/credential-statement",
    ]


# === I-97: the evidence-payload field-scoped rule matrix =====================
#
# The decoded exact-evidence payload is a verbatim historical record, so the
# three statistical rules are guaranteed false positives over it; the pattern
# rules keep running. Every literal below was run through the real
# ``SecretScreen`` before being written here.

_STATISTICAL_RULES = {
    f"{POLICY_VERSION}/contextual-entropy",
    f"{POLICY_VERSION}/upstream/Base64HighEntropyString",
    f"{POLICY_VERSION}/upstream/HexHighEntropyString",
}
_ENTROPY_ONLY_TEXT = (
    "the export token digest is "
    '"876131c8f232b000703776b76f1cfb1aca7fb11a8cc055cd360f413951144b64" '
    'and the marker is "R2c9k7Qw1Zx4Vb8Ln3Jm5Tp0Ys6Ue2Ia9Do4Hf1"'
)
_PATTERN_AND_ENTROPY_TEXT = (
    _ENTROPY_ONLY_TEXT + "\ndeploy log: export AWS_KEY=AKIAIOSFODNN7EXAMPLE\n"
    "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n"
    "-----END RSA PRIVATE KEY-----"
)


def test_the_statistical_rules_do_not_run_over_the_evidence_payload() -> None:
    """The guard proves the text trips exactly the three statistical rules
    when it arrives as a fact body; the same text as the decoded payload
    finds nothing."""
    assert (
        _rule_identities(SecretScreen().screen(_FIELD_PATH, _ENTROPY_ONLY_TEXT))
        == _STATISTICAL_RULES
    )
    assert SecretScreen().screen("evidence_payload", _ENTROPY_ONLY_TEXT) == ()


def test_the_evidence_payload_keeps_every_pattern_finding_a_body_would_get() -> None:
    body_rules = _rule_identities(
        SecretScreen().screen(_FIELD_PATH, _PATTERN_AND_ENTROPY_TEXT)
    )
    payload_rules = _rule_identities(
        SecretScreen().screen("evidence_payload", _PATTERN_AND_ENTROPY_TEXT)
    )
    assert payload_rules, "the pattern rules must still run over the payload"
    assert payload_rules == body_rules - _STATISTICAL_RULES


def test_the_exemption_is_the_evidence_payload_path_alone() -> None:
    """Every other screened field keeps the full rule set; the exemption
    must not leak to a path that merely contains the payload's name."""
    for field_path in (
        "facts[0].body",
        "metadata",
        "metadata[0].value",
        "reason",
        "query",
        "label",
        "evidence.external_uri",
        "evidence_payload[0]",
    ):
        assert (
            _rule_identities(SecretScreen().screen(field_path, _ENTROPY_ONLY_TEXT))
            == _STATISTICAL_RULES
        ), field_path


@pytest.mark.parametrize(
    ("refused", "reworded"),
    [
        (
            "token rotation: relay-credential-alpha-host restarted",
            "relay-credential-alpha-host restarted after token rotation",
        ),
        (
            "password file: /opt/cairn-pg/instance/secrets/app-role",
            "/opt/cairn-pg/instance/secrets/app-role is the password file",
        ),
        (
            "secret name: BUILD_PIPELINE_SIGNING_BUNDLE_PATH",
            "BUILD_PIPELINE_SIGNING_BUNDLE_PATH is the secret name",
        ),
    ],
)
def test_the_remedy_remember_names_for_a_labelled_identifier_holds(
    refused: str, reworded: str
) -> None:
    """The ``remember`` tool description tells a caller refused by
    ``contextual-entropy`` over an identifier to put the identifier before
    the credential word. Both halves are pinned for these examples: the
    first wording is refused by that rule alone, and the reworded one passes
    every rule. It does not hold for every identifier: see the next test."""
    screen = SecretScreen()
    assert [finding.rule for finding in screen.screen(_FIELD_PATH, refused)] == [
        policy.CONTEXTUAL_ENTROPY
    ]
    assert screen.screen(_FIELD_PATH, reworded) == ()


def test_what_the_remember_remedy_warns_about_holds() -> None:
    """Two limits the ``remember`` description states (security review of
    the remedy, 17 December 2026). The failure names one rule, the first by
    identity, when several matched: a random value after ``password is``
    trips ``contextual-entropy`` and ``credential-statement``, is reported
    as the former, and passes every rule once the value is written first,
    so the rule name alone never proves a false positive. And an
    identifier that starts with a credential word is refused in any order,
    which is why a second refusal means stop."""
    screen = SecretScreen()
    value = "q7Rv2LmX9cTe4HbN0sWy"
    labelled = f"The staging database password is {value} for now"
    assert {finding.rule for finding in screen.screen(_FIELD_PATH, labelled)} == {
        policy.CONTEXTUAL_ENTROPY,
        policy.CREDENTIAL_STATEMENT,
    }
    first = first_finding(screen, ((_FIELD_PATH, labelled),))
    assert first is not None and first.rule == policy.CONTEXTUAL_ENTROPY
    assert screen.screen(_FIELD_PATH, f"{value} is the staging database password") == ()
    for wording in (
        "token-build-runner-service restarted",
        "the service token-build-runner-service restarted after rotation",
    ):
        assert [finding.rule for finding in screen.screen(_FIELD_PATH, wording)] == [
            policy.CONTEXTUAL_ENTROPY
        ]
