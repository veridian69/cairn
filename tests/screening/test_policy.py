"""The ``cairn.secret/v2`` screen, judged against its corpus.

The corpus is the policy's statement of intent: what must be refused and by
which rule, what ordinary text must pass, and what the policy passes on
purpose. A refusal of ordinary text and a missed secret of a rule's stated
shape are both faults. A disguised or merely labelled secret that passes is
not (I-107).
"""

from __future__ import annotations

import dataclasses
import json
import os
import random
import string
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

import cairn.screening.policy as policy
from cairn.screening import (
    POLICY_VERSION,
    RULES,
    SecretFinding,
    SecretScreen,
    audit_reason_code,
    first_finding,
)

_CORPUS = json.loads(
    (Path(__file__).parent / "secret-corpus.json").read_text(encoding="utf-8")
)
_ENTRIES = _CORPUS["entries"]
_POSITIVES = [entry for entry in _ENTRIES if entry["verdict"] == "positive"]
_MEBIBYTE = 1024 * 1024
_ALNUM = string.ascii_letters + string.digits


def _rules(text: str) -> list[str]:
    return [finding.rule for finding in SecretScreen().screen("field", text)]


def test_the_policy_is_four_rules_in_one_small_module() -> None:
    assert POLICY_VERSION == _CORPUS["policy"] == "cairn.secret/v2"
    assert RULES == tuple(
        f"cairn.secret/v2/{name}"
        for name in ("cairn-token", "private-key", "provider-token", "credential-uri")
    )
    # A guard on scope: a fifth rule, or a module grown past 200 lines, is a
    # policy decision (I-107), not a patch.
    assert len(Path(policy.__file__).read_text(encoding="utf-8").splitlines()) < 200


def test_the_corpus_has_every_verdict_and_every_rule() -> None:
    verdicts = [entry["verdict"] for entry in _ENTRIES]
    assert set(verdicts) == {"positive", "negative", "accepted-miss"}
    assert {entry["rule"] for entry in _POSITIVES} == set(RULES)
    for entry in _POSITIVES:
        assert len(entry["material"]) >= 8 and entry["material"] in entry["content"]


# Indexed, never the content: a failing test must not print a secret shape
# into a log that the screen itself would refuse.
@pytest.mark.parametrize("index", range(len(_ENTRIES)))
def test_corpus_entry(index: int) -> None:
    entry = _ENTRIES[index]
    found = _rules(entry["content"])
    if entry["verdict"] == "positive":
        assert entry["rule"] in found
        # Said twice it is found once: findings are per rule, not per match.
        assert _rules(entry["content"] + "\n" + entry["content"]) == found
    else:
        assert found == []


def test_a_finding_holds_the_rule_and_the_field_and_nothing_of_the_text() -> None:
    assert [f.name for f in dataclasses.fields(SecretFinding)] == ["rule", "field_path"]
    for entry in _POSITIVES:
        for finding in SecretScreen().screen("facts[0].body", entry["content"]):
            assert finding == SecretFinding(finding.rule, "facts[0].body")
            assert entry["material"] not in repr(finding) + str(finding)


def test_findings_come_in_rule_order_whatever_the_text_order() -> None:
    by_rule = {entry["rule"]: entry["content"] for entry in _POSITIVES}
    text = "\n".join(by_rule[rule] for rule in reversed(RULES))
    assert SecretScreen().screen("facts[0].body", text) == tuple(
        SecretFinding(rule=rule, field_path="facts[0].body") for rule in RULES
    )
    # One secret that two rules see: a JWT as a URI password. The first
    # finding is the earlier rule's, so a caller's one reported rule is stable.
    jwt = min(
        (e["material"] for e in _POSITIVES if e["material"].startswith("eyJ")),
        key=len,
    )
    both = f"https://svc:{jwt}@registry.example.invalid/v2/"
    assert _rules(both) == [policy.PROVIDER_TOKEN, policy.CREDENTIAL_URI]
    finding = first_finding(SecretScreen(), [("query", both)])
    assert finding == SecretFinding(policy.PROVIDER_TOKEN, "query")


def test_first_finding_stops_at_the_first_field_with_one() -> None:
    secret = _POSITIVES[0]["content"]
    seen: list[str] = []

    def fields() -> Iterator[tuple[str, str]]:
        for path, text in (("a", "plain"), ("b", secret), ("c", secret)):
            seen.append(path)
            yield path, text

    finding = first_finding(SecretScreen(), fields())
    assert finding is not None and finding.field_path == "b"
    assert seen == ["a", "b"]
    assert first_finding(SecretScreen(), [("a", "plain")]) is None


def test_audit_reason_codes() -> None:
    assert [audit_reason_code(rule) for rule in RULES] == [
        "secret_cairn_token",
        "secret_private_key",
        "secret_provider_token",
        "secret_credential_uri",
    ]


def test_a_minted_cairn_token_is_refused() -> None:
    from cairn.authority.credentials import TOKEN_PATTERN, mint_token

    token = mint_token(uuid.uuid4(), os.urandom).text
    assert TOKEN_PATTERN.fullmatch(token)
    assert _rules(f"the bearer is {token}.") == [policy.CAIRN_TOKEN]


def _generated(length: int, alphabet: str = _ALNUM) -> str:
    # Seeded, and with one character of each kind first, so every value is
    # one the rule calls generated.
    chooser = random.Random(length * 7919 + len(alphabet))
    body = "".join(chooser.choice(alphabet) for _ in range(length - 3))
    return "a" + "B" + "7" + body


# Every prefix the provider rule lists, each with a generated body of the
# shortest length its pattern takes: removing one from the pattern fails here.
_PROVIDER_SHAPES = {
    "aws-akia": "AKIA" + _generated(16, string.ascii_uppercase + string.digits).upper(),
    "aws-asia": "ASIA" + _generated(16, string.ascii_uppercase + string.digits).upper(),
    **{f"github-{kind}": f"gh{kind}_" + _generated(36) for kind in "pousr"},
    "github-pat": "github_pat_" + _generated(22),
    "gitlab": "glpat-" + _generated(20),
    **{
        f"sk-{kind}": f"sk-{kind}-" + _generated(20)
        for kind in ("ant", "proj", "svcacct", "admin")
    },
    "sk-plain": "sk-" + _generated(20),
    "npm": "npm_" + _generated(36),
    **{f"slack-{kind}": f"xox{kind}-12345678-" + _generated(10) for kind in "abposr"},
    "google": "AIza" + _generated(35),
    "hugging-face": "hf_" + _generated(30),
    "pypi": "pypi-AgEIcHlwaS5vcmc" + _generated(20),
    "stripe-secret": "sk_live_" + _generated(16),
    "stripe-restricted": "rk_live_" + _generated(16),
    "sendgrid": "SG." + _generated(22) + "." + _generated(43),
    "telegram": "12345678:AA" + _generated(33),
    "jwt": "eyJ" + _generated(10) + ".eyJ" + _generated(4) + "." + _generated(10),
}


@pytest.mark.parametrize("name", sorted(_PROVIDER_SHAPES))
def test_every_listed_provider_prefix_is_refused(name: str) -> None:
    token = _PROVIDER_SHAPES[name]
    assert _rules(f"deploy with {token} today") == [policy.PROVIDER_TOKEN]
    # Inside a longer run it is not this provider's token.
    assert _rules(f"x-{token}") == [] and _rules(f"x_{token}") == []


# Each input is the worst case of one pattern: a long run that almost
# matches, or its opening repeated.
_HOSTILE = {
    "jwt-opening": "eyJ" * 700_000,
    # The trap: with a left boundary of alphanumerics only, a match may
    # start after every "-" or "_" of one long run, which is quadratic.
    "jwt-run-with-separators": "eyJ" + "a-eyJb_" * 300_000,
    "jwt-first-part": "eyJ" + "a" * (2 * _MEBIBYTE) + ".eyJ",
    "uri-schemes": "ab://" * 400_000,
    "uri-userinfo": "x://" + "a:" * _MEBIBYTE,
    "uri-image-digests": ("x://a:" + "b" * 120 + "@sha") * 15_000,
    "key-headers": "-----BEGIN RSA PRIVATE KEY-----\n" * 65_000,
    "key-header-lines": "-----BEGIN PRIVATE KEY-----\n" + "A: b\n" * 400_000,
    # One line that could be cut into header lines in many ways if a header
    # line did not have to end at its line break (27 ms a line, once).
    "key-header-line-splits": ("-----BEGIN PRIVATE KEY-----\n" + "a: " * 66 + "!\n")
    * 9_200,
    "key-escaped-breaks": "-----BEGIN PRIVATE KEY-----" + "\\n" * _MEBIBYTE,
    "key-escaped-header-lines": ("-----BEGIN PRIVATE KEY-----" + "\\na: b" * 40)
    * 9_000,
    "key-letters": "-----BEGIN PRIVATE KEY-----\n" + "a" * (2 * _MEBIBYTE),
    "provider-prefixes": "sk-ant-" * 300_000,
    "telegram-digits": "1" * (2 * _MEBIBYTE),
    "spaces": "pwd" + " " * (2 * _MEBIBYTE),
}


@pytest.mark.parametrize("name", sorted(_HOSTILE))
def test_the_screen_is_linear_with_a_small_constant(name: str) -> None:
    text = _HOSTILE[name]
    assert len(text) >= 1_900_000
    screen = SecretScreen()
    # 64 KiB is the largest single field; the review rule allows about a second on
    # the largest request, and the worst shape here takes a few milliseconds.
    started = time.perf_counter()
    screen.screen("field", text[: 64 * 1024])
    assert time.perf_counter() - started < 0.25
    # At 2 MiB a linear screen takes a fraction of a second and a quadratic
    # one minutes, so this bound does not depend on the machine.
    started = time.perf_counter()
    screen.screen("field", text)
    assert time.perf_counter() - started < 5.0


def test_the_jwt_left_boundary_excludes_separators() -> None:
    # Pins the cause, beside the timing above: the lookbehind must exclude
    # "_" and "-", the two non-alphanumerics of the token's own alphabet.
    assert "(?<![A-Za-z0-9_-])" in policy._PROVIDER_TOKEN.pattern
