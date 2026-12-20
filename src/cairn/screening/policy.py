"""The ``cairn.secret/v2`` screen: refuse only what is obviously a secret.

Four rules, each a shape nobody writes by accident: Cairn's own token, a
private key block, a token with a prefix its provider publishes, and a URI
with a password in it. The screen exists so that an agent does not paste a
live credential into memory without noticing; it is not a detector of every
secret. A password after a label, a door code, a card number, a random
string with no prefix, and anything spaced, split, encoded or otherwise
disguised all pass, on purpose: the owner changes a password that got
through, and a screen that refuses hyphenated names, hashes, paths,
identifiers and lines of code costs more than it saves. There is no rule
that guesses whether a value "looks random" (I-107): three reviews of one
found only more ordinary text it refused and more passwords it missed.

Every pattern is linear in the text, with a small constant: each
quantifier is bounded, a match can start only where a run of its own
characters starts, and no two adjacent parts can share a character.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass

POLICY_VERSION = "cairn.secret/v2"
CAIRN_TOKEN = f"{POLICY_VERSION}/cairn-token"
PRIVATE_KEY = f"{POLICY_VERSION}/private-key"
PROVIDER_TOKEN = f"{POLICY_VERSION}/provider-token"
CREDENTIAL_URI = f"{POLICY_VERSION}/credential-uri"

# The token format of ``cairn.authority.credentials.TOKEN_PATTERN``, found
# anywhere in the text. A test mints a real token and requires a finding.
_CAIRN_TOKEN = re.compile(
    r"cairn1\.[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
    r"\.[A-Za-z0-9_-]{43}",
    re.IGNORECASE,
)
# A header followed by key material, with up to four "Name: value" lines
# between. A line break is a newline or, as JSON and .env files write it, a
# backslash and "n"; a pasted block may also be indented or quoted ("> ").
# Each header line ends at its line break, so a line cannot be split in more
# than one way. Material is 40 base64 characters, as every real first line
# has, with a digit, "+" or "/" among them: a header named in prose, or a
# word or a mask after it, passes, and so does a path (``_private_key``).
_BREAK = r"(?:\r?\n|\\r\\n|\\n)"
_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----(?:\s|\\[rn]|>){0,64}"
    r"(?:[A-Za-z-]{1,40}:(?:[^\n\\]|\\[^rn]){0,200}"
    rf"{_BREAK}(?:\s|\\[rn]|>){{0,16}}){{0,4}}"
    r"(?=[A-Za-z]{0,39}[0-9+/])([A-Za-z0-9+/]{40})"
)
# Prefixes that providers publish so that their tokens can be recognised.
# The left boundary excludes "_" and "-" as well as alphanumerics: a match
# then starts only at the head of a run, which keeps the JWT shape linear.
_PROVIDER_TOKEN = re.compile(
    r"(?<![A-Za-z0-9_-])(?:"
    r"A[KS]IA[A-Z0-9]{16}(?![A-Z0-9])"  # AWS access key id
    r"|gh[pousr]_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{22,255}"  # GitHub
    r"|glpat-[A-Za-z0-9_-]{20,255}"  # GitLab
    r"|sk-(?:ant|proj|svcacct|admin)-[A-Za-z0-9_-]{20,255}"  # Anthropic, OpenAI
    r"|sk-[A-Za-z0-9]{20,255}"  # OpenAI, older form
    r"|npm_[A-Za-z0-9]{36}"  # npm
    r"|xox[abposr]-[0-9]{8,16}-[A-Za-z0-9-]{10,255}"  # Slack
    r"|AIza[A-Za-z0-9_-]{35}"  # Google
    r"|hf_[A-Za-z0-9]{30,255}"  # Hugging Face
    r"|pypi-AgEIcHlwaS5vcmc[A-Za-z0-9_-]{20,255}"  # PyPI
    r"|[sr]k_live_[A-Za-z0-9]{16,255}"  # Stripe live keys
    r"|SG\.[A-Za-z0-9_-]{22}\.[A-Za-z0-9_-]{43}"  # SendGrid
    r"|[0-9]{8,10}:AA[A-Za-z0-9_-]{33}"  # Telegram bot
    r"|eyJ[A-Za-z0-9_-]{10,4096}\.eyJ[A-Za-z0-9_-]{4,4096}\.[A-Za-z0-9_-]{10,4096}"
    r")"
)
# scheme://user:password@ with the password captured; the user may be empty
# and holds at most 64 characters, the password at most 128. Neither holds a
# quote, an angle bracket or a comma: without that a JSON or CSV line with a
# URL, a port and a later "@" reads as a login ("https://host:8443,ops@x").
# A password with a raw comma in it is the price, and passes. "image:tag@sha256:" is a
# pinned container image, not a login.
_CREDENTIAL_URI = re.compile(
    r"(?<![A-Za-z0-9+.-])[A-Za-z][A-Za-z0-9+.-]{1,20}://"
    r"([^\s:/?#@\"'`<>,]{0,64}):([^\s/?#@\"'`<>,]{1,128})@(?!sha(?:256|512):)"
)
# What stands for a secret without being one. Anywhere in a value: a word
# that says so, or six of one of "X x * # . _ -" in a row (a mask). A provider token
# may also be a slug: lower-case words and short numbers joined by hyphens or
# underscores ("sk-proj-production-service-account-v2"). A whole URI
# password may also be a variable reference in one case, a template or a note in
# brackets, a format placeholder, the bare word, or a name in capitals
# ("INSERT_PASSWORD_HERE").
_SAYS_SO = re.compile(
    r"(?i:example|placeholder|redacted|masked|changeme|(?:change|replace)[_-]?me"
    r"|your[_-]|dummy)|([Xx*#._-])\1{5}"
)
_SLUG = re.compile(
    r"(?:[a-z]+|[a-z]?[0-9]{1,4})(?:[-_](?:[a-z]+|[a-z]?[0-9]{1,4})){2,}"
)
_STAND_IN = re.compile(
    r"\$(?:[A-Z_][A-Z0-9_]*|[a-z_][a-z0-9_.]*)|\$\{.*\}|\$\(.*\)"
    r"|<.*>|\{.*\}|\[.*\]|\(.*\)"
    r"|%(?![0-9A-Fa-f]{2}).*|[xX*.#_-]+|[A-Z][A-Z_]*"
    r"|(?i:pass(?:word|wd)?|pwd|secret|token|none|null)",
    re.DOTALL,
)


def _private_key(text: str) -> bool:
    # A path after the header is not material: it starts with "/", holds
    # three or more of them in forty characters and no "+".
    for found in _PRIVATE_KEY.finditer(text):
        material = found.group(1)
        path = material[0] == "/" and material.count("/") >= 3 and "+" not in material
        if not path:
            return True
    return False


def _provider_token(text: str) -> bool:
    """A provider token whose last 20 characters read as generated: at
    least 8 distinct ones, of at least two kinds among lower case, upper
    case and digits, in a token that is not a slug and does not say it
    stands in. ``sk-ant-XXXXXXXX``, GitLab's prefix with a lower-case word
    repeated and Slack's bot prefix with counting digits pass."""
    for found in _PROVIDER_TOKEN.finditer(text):
        token = found.group()
        tail = token[-20:]
        kinds = (
            any(c.islower() for c in tail),
            any(c.isupper() for c in tail),
            any(c.isdigit() for c in tail),
        )
        generated = len(set(tail)) >= 8 and sum(kinds) >= 2
        stands_in = _SAYS_SO.search(token) or _SLUG.fullmatch(token)
        if generated and not stands_in:
            return True
    return False


def _credential_uri(text: str) -> bool:
    for found in _CREDENTIAL_URI.finditer(text):
        user, password = found.groups()
        stands_in = (
            password == user
            or len(set(password)) < 4
            or _STAND_IN.fullmatch(password) is not None
            or _SAYS_SO.search(password) is not None
        )
        if not stands_in:
            return True
    return False


# In the order findings are reported.
_RULES: tuple[tuple[str, Callable[[str], bool]], ...] = (
    (CAIRN_TOKEN, lambda text: _CAIRN_TOKEN.search(text) is not None),
    (PRIVATE_KEY, _private_key),
    (PROVIDER_TOKEN, _provider_token),
    (CREDENTIAL_URI, _credential_uri),
)
RULES = tuple(rule for rule, _ in _RULES)


@dataclass(frozen=True, slots=True)
class SecretFinding:
    rule: str
    field_path: str


class SecretScreen:
    """The ``cairn.secret/v2`` screen over one caller-authored text field."""

    def screen(self, field_path: str, text: str) -> tuple[SecretFinding, ...]:
        """Every rule that finds a secret in ``text``, in ``RULES`` order."""
        return tuple(
            SecretFinding(rule=rule, field_path=field_path)
            for rule, matches in _RULES
            if matches(text)
        )


def first_finding(
    screen: SecretScreen, fields: Iterable[tuple[str, str]]
) -> SecretFinding | None:
    """The first finding over ``fields`` in the order given, or ``None``.

    It stops at the first field with a finding, so the order of ``fields``
    is part of each caller's behaviour.
    """
    for field_path, text in fields:
        findings = screen.screen(field_path, text)
        if findings:
            return findings[0]
    return None


def audit_reason_code(rule: str) -> str:
    """The ``secret_<rule>`` audit reason code for a rule identity."""
    stem = rule.removeprefix(f"{POLICY_VERSION}/")
    return f"secret_{stem.replace('/', '_').replace('-', '_').lower()}"
