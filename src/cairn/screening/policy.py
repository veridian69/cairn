"""The ``cairn.secret/v1`` policy and its eight Cairn-owned rules.

The screen is pure (P-24): text and a field path in, findings out, with no
clock, no randomness, no storage, no logging and no state carried between
calls. It imports neither transport nor catalogue code, so the policy cannot
come to depend on where the text arrived from.

A finding names a rule identity and the field path it was handed, and nothing
else. I-31 forbids disclosing the matched text, its offsets or its
surrounding context, so a finding cannot leak what it found even when it is
mishandled downstream. That also collapses repeated matches of one rule into
a single finding: without an offset, two would be the same value twice.

These eight are Cairn's own: the six I-75 froze, and ``credential-statement``
and ``payment-card``, added in v2.0.2 on Operator's ruling of 9 December 2026 after
an adversarial pass stored a stated password, a door code and a card number.
The pinned ``detect-secrets`` detectors of I-75
arrive separately and surface as ``cairn.secret/v1/upstream/<PluginClassName>``.
The two sets are complementary by intent rather than overlapping, which is why
``provider-token`` carries the vendors that distribution omits instead of
repeating the ones it already has.

Stated residuals, accepted rather than undiscovered:

- **Prose false positives.** ``contextual-entropy`` fires when a keyword and an
  unrelated high-entropy string fall within the window, so "the password
  rotation script uses commit <sha>" is rejected. Accepted on I-31's posture:
  there is no baseline, no per-request exemption and no privileged bypass, and
  a caller must redact or reformulate a false positive. A false negative writes
  a credential into permanent custody; a false positive costs a rewording.
  I-98 narrows one class: lowercase words joined by ``-``, ``_`` or ``/`` fire
  only when the keyword labels them, so ``cairn-credential-probe-vps`` or a
  branch name in a note no longer does.
- **Unlabelled word passphrases.** The price of I-98: a lowercase word
  passphrase near a keyword but not labelled by it — "the vault password, for
  the record, winter-meadow-copper-lantern" — passes. Labelled, it is caught.
  Candidates outside the case-consistent word grammar keep the plain window test.
- **File names beside a keyword.** A candidate that a dot extension directly
  follows, and that is case-consistent words, digits and ``-``, ``_`` or ``/``
  joins, is exempt whether labelled or not, so ``.token-saver/backlog-STATE.md``
  passes. Accepted by Operator (14 October 2026): ``credential:
  winter-meadow-copper-lantern.txt`` passes, because the extension is what
  exempts it. So does any random run of lowercase, uppercase or title-case
  tokens given an extension of one to eight characters, ``credential:
  qzxvbnmlkjhgfdsaoiuytrewpc.txt``; internally mixed-case runs fail the token
  grammar and stay refused. Hex digits and joiners alone are neither words nor
  a file name, so hex digests stay refused, joined or not.
- **Unicode homoglyphs.** Text is NFKC-folded and stripped of format
  characters before screening, which closes an invisible inserted into a
  literal, a soft hyphen inside a token and a fullwidth transliteration. Two
  cases remain. A homoglyph — Cyrillic ``А`` for Latin ``A`` — survives,
  because NFKC does not touch it and folding confusables needs a table this
  slice may not add a dependency for. And a format character *substituted for*
  a required space leaves the neighbouring words joined, so ``PRIVATE`` and
  ``KEY`` still fail to match.

  Declined deliberately rather than deferred: no content-inspection screen
  stops a determined encoder, who would base64 the secret, reverse it, or
  split it across two facts long before reaching for Cyrillic. The threat this
  fold actually buys down is the accidental one — a key pasted from a web page
  or a PDF, carrying invisible characters with it — and that case is now
  covered. Deliberate exfiltration is answered by scope isolation, candidate-
  only worker writes and independent verifier lineage, not by this module.
- **One inserted character.** Every literal-matching rule here breaks on a
  single character inserted into the secret: ``AKIA-IOSFODNN7EXAMPLE``,
  ``AKIA IOSFODNN7EXAMPLE`` and ``AKIA\\u0049OSFODNN7EXAMPLE`` all pass where
  the unbroken key does not, and a ``\\u0020`` standing in for the space in a
  PEM header defeats ``pem-block`` the same way. A separator after *every*
  character (``A K I A 0 1 …``) is closed (v2.0.2): the screen also judges a
  de-spaced view, below. A separator after some characters but not all, or
  two spaces instead of one, still evades. ``contextual-entropy`` is the
  backstop and a real one — it still fires on the escaped form when a keyword
  is within the window — but it is only a backstop, because without a nearby
  keyword nothing fires at all.

  Named here because the entry below on determined encoders reads as though
  evasion costs effort, and this costs one keystroke. The backslash-escape
  case is the tidiest of the family, being losslessly recoverable by an
  ordinary JSON decode, but it is not a distinct weakness and no
  escape-decoding pass is planned: decoding ``\\uXXXX`` would leave
  ``%49``, ``&#73;`` and every other encoding untouched, and the line has to
  fall somewhere. It falls where I-31 puts it — at scope isolation and
  candidate-only writes, not at the screen.

  Free-text fields only. ``metadata`` is immune because
  ``_validate_metadata`` refuses anything that is not already its own
  canonical re-serialisation, so an escaped literal is rejected as
  ``invalid_metadata`` before the screen runs and only the decoded form ever
  reaches it. ``label`` and ``reason_code`` are immune because their
  grammars admit no backslash.
- **Patternless secrets in exact evidence.** I-97 (ruled 23 August 2026): the
  three statistical rules — ``contextual-entropy`` and the upstream
  ``Base64HighEntropyString`` / ``HexHighEntropyString`` — do not run over
  the ``evidence_payload`` field, so a high-entropy secret with no
  recognisable pattern (a bare random API key carrying no marker prefix)
  passes inside an evidence payload where every other field refuses it. A
  genuine weakening of one field's screen, priced rather than hidden, and
  traded for the ability to hold verbatim evidence at all: an exact-evidence
  record is by definition verbatim history, and the statistical detectors
  are guaranteed false positives over its identifiers, digests and path
  slugs. Every pattern rule still runs there, and the alternatives were
  worse — redacting evidence breaks the meaning of "exact", and a
  migration-principal exemption is exactly the privileged bypass I-31
  forbids.
- **Short credentials.** ``authorization-header`` ignores values under sixteen
  characters so that placeholders survive, so a genuinely short token slips it.
- **Line-wrapped URI passwords.** ``credential-uri`` stops at whitespace, so a
  password broken across a terminal line wrap is not matched.
- **Credentials stated other ways.** ``credential-statement`` needs the
  credential noun first, heading its subject, then a copula or separator, then
  a value with a digit or symbol, or a quoted one. "hunter2 is the root
  password", "the password Anna uses is hunter2", "use hunter2 to log in", an
  unquoted digit-free value ("the password is Sunflower") and a value of
  under four characters all pass, as does any language but English. Accepted:
  without the noun-copula-value shape the screen cannot tell a password from a
  word, and widening it refuses ordinary notes about passwords.
- **Card cost and card residual.** ``payment-card`` refuses any number whose
  leading digits and length fit a card issuer's range and that passes Luhn,
  whatever it is: about 2.6% of uniformly random 16-digit numbers, 1.5% at 19
  digits, 0.2-0.4% at 14, 15, 17 and 18, and none at 13 (so no EAN-13
  barcode). Grouped runs cost the same per window: a run of random 4-digit
  groups is refused about 2.3% of the time at four groups, 4.6% at five and
  11% at eight, because every 4-4-4-4 window is judged; a run of years
  (19xx, 20xx) never is, since neither prefix is an issuer's.
  A card written right after an IBAN-shaped reference that happens to pass
  mod-97 is masked with it: measured at about 2.5% for a random two-letter,
  two-digit prefix, since every group boundary is a chance, and certain for
  a writer who picks the check digits. A Unicode dash (U+2010 to U+2015,
  U+2212) or a middle dot joins groups as a hyphen does, with up to three
  spaces either side. Not one run, so passing: groups joined by ``_``,
  ``/``, a comma, colon, pipe or newline, four or more spaces, a doubled
  separator (``--``), a bullet or a dash outside those ranges (U+2022,
  U+2043 and the like), a Unicode dash or middle dot after every single
  digit (the
  de-spaced view closes up ASCII separators only: widening it joined a
  spaced card to a neighbouring digit and hid the card), and digits that
  are not ASCII after folding (Arabic-Indic, Devanagari). Maestro outside the Discover and
  UnionPay ranges, 13-digit Visa,
  and a card grouped other than 4-4-4-4, 4-4-4-4-3, 4-6-5 or 4-6-4, or
  touching a letter, pass.
- **``sk-proj-`` keys.** The generic ``sk-`` shape requires an unbroken
  alphanumeric run, which ``sk-proj-`` breaks after four characters. Closed
  rather than residual: the upstream ``OpenAIDetector`` keys off the
  ``T3BlbkFJ`` marker instead of the prefix, so the shape is covered, and a
  test in ``tests/screening/test_upstream.py`` pins that it stays covered.
"""

import math
import re
import unicodedata
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from cairn.screening.upstream import DETECTOR_RULES

POLICY_VERSION = "cairn.secret/v1"

PEM_BLOCK = f"{POLICY_VERSION}/pem-block"
AUTHORIZATION_HEADER = f"{POLICY_VERSION}/authorization-header"
CREDENTIAL_URI = f"{POLICY_VERSION}/credential-uri"
PROVIDER_TOKEN = f"{POLICY_VERSION}/provider-token"
CONTEXTUAL_ENTROPY = f"{POLICY_VERSION}/contextual-entropy"
CAIRN_TOKEN = f"{POLICY_VERSION}/cairn-token"
CREDENTIAL_STATEMENT = f"{POLICY_VERSION}/credential-statement"
PAYMENT_CARD = f"{POLICY_VERSION}/payment-card"

CAIRN_RULES = frozenset(
    {
        AUTHORIZATION_HEADER,
        CAIRN_TOKEN,
        CONTEXTUAL_ENTROPY,
        CREDENTIAL_STATEMENT,
        CREDENTIAL_URI,
        PAYMENT_CARD,
        PEM_BLOCK,
        PROVIDER_TOKEN,
    }
)

# I-75 surfaces every pinned detect-secrets detector under its own identity, so
# a finding names which detector fired rather than hiding behind one collective
# "upstream" rule.
UPSTREAM_RULES = frozenset(f"{POLICY_VERSION}/{suffix}" for suffix, _ in DETECTOR_RULES)
ALL_RULES = CAIRN_RULES | UPSTREAM_RULES

# I-97: the decoded exact-evidence payload is screened by the pattern rules
# only. An exact-evidence payload is by definition a verbatim historical
# record, and statistical detectors calibrated for source-code-like lines are
# guaranteed false positives over arbitrary verbatim records carrying
# identifiers, digests and path slugs — the take2 migration corpus measured
# the guarantee. The exemption is the exact field path the custody seam
# yields for the payload and no other; rule identities, rule semantics and
# the policy version are unchanged, which is why this is a field matrix here
# rather than a second policy.
EVIDENCE_PAYLOAD_FIELD = "evidence_payload"
STATISTICAL_RULES = frozenset(
    {
        CONTEXTUAL_ENTROPY,
        f"{POLICY_VERSION}/upstream/Base64HighEntropyString",
        f"{POLICY_VERSION}/upstream/HexHighEntropyString",
    }
)

# Private-key-bearing labels only. A CERTIFICATE or PUBLIC KEY block is public
# by construction, and rejecting facts that quote one would cost Cairn the
# operational memory it exists to hold — the reasoning that removed
# IPPublicDetector from the pinned upstream set. The closing marker is not
# required, because a truncated paste has still leaked the key, and case is
# ignored, because one retyped in lower or mixed case has leaked just as
# thoroughly while matching uppercase alone would be a no-skill evasion.
_PEM_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY[A-Z0-9 ]*-----", re.IGNORECASE
)

# The scheme word is optional and unconstrained, so a header carrying a bare
# credential is caught alongside Bearer, Basic and Token. Sixteen characters of
# credential charset is the floor: below it, placeholders such as <token> and
# REDACTED pass, which is deliberate. The value must also contain a digit,
# because the charset admits ``-``, ``_`` and ``.`` — hyphenated placeholders
# (``your-token-goes-here``) and this codebase's own reason codes are sixteen
# characters of it with no digit anywhere, while a real credential without one
# is vanishingly rare. The stated residuals are a real token shorter than
# sixteen characters and a digit-free one; the upstream detectors and
# contextual entropy (``bearer`` is a keyword) remain in front of both.
# Whitespace is ``\s`` rather than space-and-tab so a value folded onto a
# continuation line, or separated by a non-breaking space from a copied
# terminal capture, is still caught. ``%`` is in the value charset because a
# percent-encoded credential would otherwise fragment into two-character runs
# and evade this rule and contextual entropy at the same time - a blind spot
# across the whole policy rather than one degraded rule. The header word
# forbids a preceding letter for the same reason the provider tokens forbid a
# preceding alphanumeric: without it the rule fires inside ``preauthorization``
# and ``reauthorization``, making an ordinary reference number after either
# word unwritable. The hyphenated spellings need their own lookbehinds —
# ``pre-authorization:`` is the same operational prose with a hyphen the
# letter bar cannot see — and they are spelled out rather than barring ``-``
# wholesale because ``X-Authorization`` is a real custom header carrying a
# real credential and must keep firing. ``proxy-`` stays admitted explicitly.
# ``(?<!re-)`` bars ``pre-`` as well — the three characters preceding the
# match are ``re-`` in both spellings.
_AUTHORIZATION_HEADER_VALUE = re.compile(
    r"(?<![A-Za-z])(?<!re-)(?<!de-)(?:proxy-)?authorization\s*:\s*"
    r"(?:[A-Za-z][A-Za-z0-9-]*\s+)?"
    r"(?=[A-Za-z+/=._~%-]*[0-9])[A-Za-z0-9+/=._~%-]{16,}",
    re.IGNORECASE,
)

# Both components must be non-empty: https://user@host carries no credential,
# and postgres://user:@host carries an empty one. The delimiter admits its
# percent-encoded form, because encoding only the colon leaves a URI every real
# client still resolves while defeating a literal-colon match. The password
# charset admits ``:`` where the username's does not: real clients split
# userinfo on the first colon only, so ``p4:ssw0rd`` is a legal raw DSN
# password, and excluding the colon from both components let exactly that
# password through unscreened.
#
# Written so that matching is linear in the text; the plain form
# ``[A-Za-z][A-Za-z0-9+.\-]*://[^\s:/?#@]+(?::|%3A)[^\s/?#@]+@`` matches the
# same texts but was quadratic. It began a scheme at every letter of a long
# run and rescanned the run each time, so one request could stall the server.
# A scheme now starts only at the start of a run of scheme characters, then
# skips the non-letters before the run's first letter: ``1https://`` is still
# found through its ``h``, which a bare lookbehind on the letter would miss.
# The username stops at the first delimiter after its first character, so each
# ``%3A`` in a long userinfo no longer reruns the password scan. The earliest
# delimiter loses no match, because the rest of the username and any later
# delimiter fit the password's wider charset. The username loop is possessive
# (``*+``): giving a character back can never expose a delimiter, and without
# it the engine keeps a stack frame for every character of a long username.
#
# To change it safely, under IGNORECASE: the lookbehind and the scheme's tail
# must name the same set; the leading non-letters and the first letter must
# split that set in two with nothing left over (drop ``+`` from the leading
# class and ``+x://`` is missed); the two username alternatives must stay
# disjoint; and ``/`` must stay outside the userinfo classes, since it bounds
# how far two attempts can scan the same text. The tests hold the plain form
# as the oracle.
_CREDENTIAL_URI_PATTERN = re.compile(
    r"(?<![A-Za-z0-9+.\-])[0-9+.\-]*[A-Za-z][A-Za-z0-9+.\-]*://"
    r"[^\s:/?#@](?:[^\s:/?#@%]|%(?!3A))*+(?::|%3A)[^\s/?#@]+@",
    re.IGNORECASE,
)

# The vendors detect-secrets 1.5.0 does not cover. Deliberately shapes rather
# than a catalogue: I-31 requires a versioned release and a rescan to change
# policy, so a rule that tracked a vendor list would age badly between them.
# Every shape forbids a preceding alphanumeric: with IGNORECASE and no left
# boundary they match inside ordinary hyphenated identifiers —
# ``RISK-ASSESSMENT2026REPORTX`` carries ``SK-`` and twenty-one alphanumerics,
# ``RISK-ANT-ASSESSMENT-2026-REPORT-XYZAB`` carries ``SK-ANT-`` — and a caller
# cannot redact an identifier that carries no secret. A real token is never
# immediately preceded by a letter or digit. The lookbehind is on all four
# rather than the generic shape alone: applying it to one sibling and not the
# rest left the same defect standing in three patterns.
_PROVIDER_TOKENS = (
    re.compile(r"(?<![A-Za-z0-9])sk-ant-[A-Za-z0-9_-]{20,}", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z0-9])AIza[A-Za-z0-9_-]{35}", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z0-9])hf_[A-Za-z0-9]{30,}", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9]{20,}", re.IGNORECASE),
)

# I-62's token text format, matched anywhere in the text rather than anchored:
# a leaked credential is usually quoted inside a sentence. Cairn must not be a
# route around its own token hygiene. This mirrors
# ``cairn.authority.credentials.TOKEN_PATTERN`` character for character and is
# deliberately not imported from it: that module reaches into the catalogue,
# and the purity constraint above forbids the dependency. The copies are kept
# honest by a test that mints a token through the real credential path and
# requires this screen to catch it, so neither can drift alone. Case is ignored
# where I-62 does not ignore it: a token whose UUID has been upper-cased - by a
# Windows GUID convention, a logging framework, or ``str(u).upper()`` - will not
# authenticate, but its secret component has leaked all the same.
_CAIRN_TOKEN_PATTERN = re.compile(
    r"cairn1\.[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
    r"\.[A-Za-z0-9_-]{43}",
    re.IGNORECASE,
)

# Deliberately tight. Bare "key" and bare "auth" are excluded: they appear in
# ordinary operational prose beside ordinary high-entropy strings — "the cache
# key is <digest>" — and including them would reject exactly the facts an
# engineer most wants to keep. The lookarounds stop "secret" matching inside
# "secretary" while still matching inside "client_secret".
#
# Every entry earns its place. A compound whose tail is itself a keyword is
# *not* listed: the window runs forward from the match end, and "client_secret"
# ends where the "secret" inside it ends, so listing it changes no window —
# "auth_token", "client_secret" and "secret_key" were all removed on that
# reasoning, the last of them additionally unreachable because the alternation
# selects "secret" first and the lookahead passes on the underscore. The
# "<word>_key" entries are the opposite case and stay: bare "key" is excluded
# deliberately, so nothing else would match them.
_ENTROPY_KEYWORDS = (
    "access_key",
    "api-key",
    "api_key",
    "apikey",
    "bearer",
    "credential",
    "credentials",
    "passphrase",
    "passwd",
    "password",
    "private_key",
    "secret",
    "token",
)
_ENTROPY_KEYWORD = re.compile(
    r"(?<![A-Za-z])(?:" + "|".join(_ENTROPY_KEYWORDS) + r")(?![A-Za-z])",
    re.IGNORECASE,
)
_ENTROPY_CANDIDATE = re.compile(r"[A-Za-z0-9+/=_%-]{16,}")
_HEX_CANDIDATE = re.compile(r"[0-9a-fA-F]+")

# A UUID is not a secret. I-74 already declines to screen UUID-typed fields for
# that reason, and a UUID written into free text is the same value wearing no
# disguise - but its hyphens fall inside the candidate charset, so the whole
# thing reads as one high-entropy run and would otherwise fire beside any
# keyword. "credential ID: 3fa85f64-..." is a note, not a leak.
_UUID_SHAPED = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)

# The window runs forward from the keyword only: secrets follow their label far
# more often than they precede it, and a symmetric window doubles the false
# positives for no gain. Both floors sit below the upstream raw limits (hex
# 3.0, base64 4.5) so this rule catches what raw entropy alone misses. The real
# discriminator is keyword proximity rather than the floor — a genuine token
# and a commit digest both sit near 3.8 — which is why the keyword list above
# is the load-bearing part of this rule.
_WINDOW = 64
_BASE64_ENTROPY_FLOOR = 3.5
_HEX_ENTROPY_FLOOR = 2.5

# I-98 (ruled 14 October 2026). Lowercase words joined by hyphens,
# underscores or slashes clear the base64 floor on letter variety alone —
# ``contextual-entropy`` scores 3.57 — so every hyphenated identifier, branch
# name or path in a note about credentials or tokens was refused. Shape alone cannot settle it: a
# word passphrase has exactly this shape. What separates them is the keyword's
# relation to the string, so a word-shaped candidate fires only when the
# keyword labels it — ``password: X``, ``token=X``, ``secret is X``, or the
# keyword as the run's own prefix, directly followed by ``-``, ``_`` or ``/``
# (a digit breaks it: ``token2-build-runner-service`` is not labelled) — and a passphrase in
# looser prose is the accepted residual. Every other candidate keeps the plain window test.
# Amendment, 14 October 2026: file names. The word grammar takes case-consistent
# tokens (``docs/P4-Window``), still with the twelve-letter cap on each run.
_WORD_TOKEN = r"(?:(?:[a-z]{1,12}|[A-Z]{1,12}|[A-Z][a-z]{1,11})[0-9]*|[0-9]+)"
_WORD_SHAPED = re.compile(rf"{_WORD_TOKEN}(?:[-_/]{_WORD_TOKEN})+")
# A candidate followed by a dot extension and built of case-consistent tokens
# is a file name, exempt whether labelled or not. Hex overlaps the lowercase
# and digit tokens, so a candidate of hex digits and joiners alone is neither
# words nor a file name: ``4c1d90eb27f5a3608b9e2d47f0a6c853.json`` and
# ``abcdef0123456789-ABCDEF0123456789`` stay refused.
_FILE_TOKEN = r"(?:[a-z]+[0-9]*|[A-Z]+[0-9]*|[A-Z][a-z]+[0-9]*|[0-9]+)"
_FILE_SHAPED = re.compile(rf"{_FILE_TOKEN}(?:[-_/]{_FILE_TOKEN})*")
_HEX_JOINED = re.compile(r"[0-9a-fA-F]+(?:[-_/][0-9a-fA-F]+)*")
_FILE_EXTENSION = re.compile(r"\.[A-Za-z0-9]{1,8}(?![A-Za-z0-9+/=_%-])")
# Amendment, 14 October 2026 (v0.7.16): labels are default-deny. Recognising
# label syntaxes one by one did not converge (YAML scalars, heredocs, SQL, HTML
# attributes...), so a word-shaped candidate after its keyword is unlabelled only
# when the gap is plain single-line prose that contains a word: word
# characters, spaces and ``, . ; ( ) ! ? > / -`` (paths and snake_case names
# stay prose). A gap of only spaces or punctuation is a label
# (``PASSWORD X``, ``Bearer X``, ``.netrc`` lines), except an arrow
# (``token -> X``, ``token > X``); a ``>`` straight after the keyword closes a
# tag (``<db-password>X``) and labels. Any colon, quote, bracket, ``=`` or newline in the gap
# labels it, as does ``is``/``was``, or plain
# spaces after a whole ``--`` flag word that contains the keyword
# (``--secret-key X``).
_PROSE_GAP = re.compile(r"[\w \t,.;()!?>/—–-]*")
_ARROW_GAP = re.compile(r"[ \t]*-+>[ \t]*|[ \t]+>[ \t]*")
_VERB_GAP = re.compile(r"[ \t]+(?:is|was)[ \t]+", re.IGNORECASE)
_SPACE_GAP = re.compile(r"[ \t]+")
_WORD = re.compile(r"\S+")
# A flag word may open with punctuation or symbols (``(`--password-raw X`)``,
# ``**--password-raw X**``, ``>--password-raw X``), at the word start or after
# any ``=`` in it (``X="--password-raw X"``, ``A[0]=``, ``A+=``). The
# run excludes ``=``, so each attempt stops at the next one: linear per word.
_FLAG_START = re.compile(r"(?:(?<!\S)|(?<==))(?:[^\w\s=]|_)*--")


def _shannon_entropy(text: str) -> float:
    counts = Counter(text)
    length = len(text)
    return -sum(
        (count / length) * math.log2(count / length) for count in counts.values()
    )


def _contains_pem_block(text: str) -> bool:
    return _PEM_PRIVATE_KEY.search(text) is not None


def _contains_authorization_header(text: str) -> bool:
    return _AUTHORIZATION_HEADER_VALUE.search(text) is not None


def _contains_credential_uri(text: str) -> bool:
    return _CREDENTIAL_URI_PATTERN.search(text) is not None


def _contains_provider_token(text: str) -> bool:
    return any(pattern.search(text) is not None for pattern in _PROVIDER_TOKENS)


def _contains_cairn_token(text: str) -> bool:
    return _CAIRN_TOKEN_PATTERN.search(text) is not None


def _candidate_trips(value: str) -> bool:
    # UUIDs are excised wherever they sit, not only when they are the whole
    # candidate: ``credential=<uuid>`` reads as one run because ``=`` and
    # ``_`` are in the candidate charset, and a fullmatch test would judge
    # the joined value's entropy with the exemption never applying — the
    # I-74 reasoning (a UUID is not a secret) does not stop holding because
    # a separator touched it. What remains after excision is judged on its
    # own: below the sixteen-character floor it could never have been a
    # candidate, and above it a genuine secret sharing a run with a UUID is
    # still caught on its non-UUID content.
    stripped = _UUID_SHAPED.sub("", value)
    if len(stripped) < 16:
        return False
    entropy = _shannon_entropy(stripped)
    if entropy >= _BASE64_ENTROPY_FLOOR:
        return True
    return (
        _HEX_CANDIDATE.fullmatch(stripped) is not None and entropy >= _HEX_ENTROPY_FLOOR
    )


def _candidate_verdict(text: str, candidate: re.Match[str]) -> tuple[bool, bool, bool]:
    # (trips, word-shaped, file-shaped). The word shape is judged after UUID
    # excision, as the entropy is, so a UUID cannot make a passphrase look less
    # word-like. The file shape reads the raw candidate and the text after it;
    # ``=`` is in the candidate charset, so ``credential=x.json`` is one run and
    # each ``=``-separated piece is judged on its own. Neither shape admits hex
    # digits and joiners alone.
    value = candidate.group()
    stripped = _UUID_SHAPED.sub("", value)
    return (
        _candidate_trips(value),
        _WORD_SHAPED.fullmatch(stripped) is not None
        and _HEX_JOINED.fullmatch(stripped) is None,
        _FILE_EXTENSION.match(text, candidate.end()) is not None
        and all(
            _FILE_SHAPED.fullmatch(piece) is not None
            and _HEX_JOINED.fullmatch(piece) is None
            for piece in value.split("=")
        ),
    )


def _keyword_labels(
    text: str,
    keyword: re.Match[str],
    candidate: re.Match[str],
    words: tuple[list[int], list[int]],
) -> bool:
    # Gap checks are bounded by the window; the word lookup is a bisection.
    # A run-start keyword labels only when a joiner follows it: ``password-…``
    # does, ``token2-build-runner-service`` (a digit) does not.
    if candidate.start() == keyword.start():
        return text[keyword.end() : keyword.end() + 1] in ("-", "_", "/")
    if candidate.start() < keyword.end():
        return False
    gap = (keyword.end(), candidate.start())
    if _PROSE_GAP.fullmatch(text, *gap) is None:
        return True
    if _VERB_GAP.fullmatch(text, *gap) is not None:
        return True
    # Flags are judged on the whole whitespace-delimited word around the
    # keyword, found by bisection in spans computed once per text. The word's
    # opening is read last: only keywords whose word ends before the candidate
    # reach it, so a long opening is not rescanned for every keyword inside it.
    word_starts, word_ends = words
    index = bisect_right(word_starts, keyword.start()) - 1
    word_end = word_ends[index]
    if (
        word_end <= candidate.start()
        and _SPACE_GAP.fullmatch(text, word_end, candidate.start()) is not None
        and _FLAG_START.search(text, word_starts[index], keyword.start()) is not None
    ):
        return True
    # A real word needs a letter: ``PASSWORD_1 X`` and ``password(1) X`` label.
    if any(character.isalpha() for character in text[gap[0] : gap[1]]):
        return False
    return _ARROW_GAP.fullmatch(text, *gap) is None


# v2.0.2 (Operator's ruling, 9 December 2026): a payment card number is refused on
# its own, expiry and CVV or not. In a maximal run of digits joined by single
# spaces, dots, hyphens or dashes, every window of consecutive groups whose
# lengths are
# a card's grouping (4-4-4-4, 4-4-4-4-3, Amex 4-6-5, Diners 4-6-4) is judged,
# and so is every single group of 14-19 digits. Windows rather than the whole
# run, because a card is usually written beside another number - "4111 1111
# 1111 1111 123", "paid 2026 4111 …", an expiry "… 1111 12/27" - and a
# whole-run test let all of those through (the security review's P2 on
# v2.0.2). The groupings are a constant set, so this is one pass over the
# group starts. Groups are joined by a single dot or hyphen, a tab, or one to
# three spaces, so a card aligned in a table is still one run. Either way a
# card must fit an issuer range below - leading digits and length together -
# and then pass Luhn. The grouping keeps dates and telephone numbers out; the
# issuer table keeps out every 13-digit number (so EAN-13 barcodes),
# millisecond timestamps, 00-prefixed numbers and most long invoice numbers.
#
# The edge guards belong to each candidate, not to the run (round 2 of the
# same review): a candidate whose first digit follows a letter, ``_`` or ``+``,
# or whose last digit precedes a letter or ``_``, is part of an identifier or
# an E.164 number and is skipped, but "Q3 4111 1111 1111 1111" and "4111 1111
# 1111 1111 2nd card" are judged on the card's own window.
#
# IBANs are skipped by checksum rather than by luck. A window inside an IBAN
# touches no letter at its own edges, so without a guard only the issuer table
# and Luhn would keep "FR76 3000 …"-style account numbers out, which is
# chance. Every span of two capital letters, two digits and 11-30 more capitals
# or digits, spaces between them allowed, that passes the ISO 13616 mod-97
# check is masked; the shortest valid prefix ending at a token boundary is
# taken, so a card written after an IBAN is not swallowed by it. A random span
# passes mod-97 one time in 97, and each group boundary is a chance, so a
# card beside an IBAN-shaped reference was missed about 2.5% of the time on
# random prefixes (v2.0.2 security review, round 3).
#
# Visa 13-digit numbers are obsolete and dropped. Maestro (50, 56-58 and most
# of 6) is left out: its 6 range would cover nearly every 16-digit number
# starting 6, which is the looseness the table exists to remove. A Maestro
# card outside the Discover and UnionPay ranges therefore passes.
#
# (first prefix, last prefix, shortest, longest), prefixes compared on their
# own width: Visa, Mastercard (two ranges), American Express (two), Discover
# (three), JCB, Diners Club (four), UnionPay.
_CARD_ISSUERS: tuple[tuple[str, str, int, int], ...] = (
    ("4", "4", 16, 16),
    ("4", "4", 19, 19),
    ("51", "55", 16, 16),
    ("2221", "2720", 16, 16),
    ("34", "34", 15, 15),
    ("37", "37", 15, 15),
    ("6011", "6011", 16, 19),
    ("644", "649", 16, 19),
    ("65", "65", 16, 19),
    ("3528", "3589", 16, 19),
    ("300", "305", 14, 14),
    ("36", "36", 14, 14),
    ("38", "39", 14, 14),
    ("62", "62", 16, 19),
)
# Besides the ASCII hyphen: the Unicode dashes U+2010 to U+2015, the minus
# sign U+2212 and the middle dot U+00B7, which word processors and phones put
# in for it, and up to three spaces or tabs either side of one, "4111 - 1111"
# (v2.0.2). Every alternative ends at a digit, so the scan stays linear.
_DASH_OR_DOT = r".\-\u2010-\u2015\u2212\u00b7"
_DIGIT_RUN = re.compile(
    rf"[0-9]+(?:(?:[ \t]{{0,3}}[{_DASH_OR_DOT}][ \t]{{0,3}}|\t| {{1,3}})[0-9]+)*"
)
_DIGIT_GROUP = re.compile(r"[0-9]+")
_CARD_GROUPINGS = frozenset({(4, 4, 4, 4), (4, 4, 4, 4, 3), (4, 6, 5), (4, 6, 4)})
_IBAN_SHAPED = re.compile(r"(?<![A-Za-z0-9])[A-Z]{2} ?[0-9]{2}(?: ?[A-Z0-9]){11,30}")


def _passes_luhn(digits: str) -> bool:
    total = 0
    for index, character in enumerate(reversed(digits)):
        value = ord(character) - 48
        if index % 2:
            value = value * 2 - 9 if value > 4 else value * 2
        total += value
    return total % 10 == 0


def _issued_by_a_network(digits: str) -> bool:
    length = len(digits)
    return any(
        shortest <= length <= longest and first <= digits[: len(first)] <= last
        for first, last, shortest, longest in _CARD_ISSUERS
    )


def _card_number(digits: str) -> bool:
    return _issued_by_a_network(digits) and _passes_luhn(digits)


def _passes_mod_97(compact: str) -> bool:
    remainder = 0
    for character in compact[4:] + compact[:4]:
        value = int(character, 36)
        remainder = (remainder * (100 if value > 9 else 10) + value) % 97
    return remainder == 1


def _iban_spans(text: str) -> tuple[list[int], list[int]]:
    # Each shaped match costs at most 34 characters times 20 prefix lengths,
    # and matches do not overlap, so this is linear in the text.
    starts: list[int] = []
    ends: list[int] = []
    for match in _IBAN_SHAPED.finditer(text):
        compact = ""
        for position in range(match.start(), match.end()):
            character = text[position]
            if character == " ":
                continue
            compact += character
            boundary = position + 1 == len(text) or not text[position + 1].isalnum()
            if len(compact) >= 15 and boundary and _passes_mod_97(compact):
                starts.append(match.start())
                ends.append(position + 1)
                break
    return starts, ends


def _contains_payment_card(text: str) -> bool:
    iban_starts: list[int] | None = None
    iban_ends: list[int] = []
    for run in _DIGIT_RUN.finditer(text):
        spans = [
            group.span()
            for group in _DIGIT_GROUP.finditer(text, run.start(), run.end())
        ]
        lengths = tuple(end - start for start, end in spans)
        for index in range(len(spans)):
            stops = [index + 1] if lengths[index] >= 14 else []
            stops.extend(
                index + len(grouping)
                for grouping in _CARD_GROUPINGS
                if lengths[index : index + len(grouping)] == grouping
            )
            for stop in stops:
                first, last = spans[index][0], spans[stop - 1][1]
                before = text[first - 1] if first else " "
                after = text[last] if last < len(text) else " "
                if (
                    before.isalnum()
                    or before in "_+"
                    or after.isalnum()
                    or after == "_"
                ):
                    continue
                digits = "".join(text[start:end] for start, end in spans[index:stop])
                if not _card_number(digits):
                    continue
                if iban_starts is None:
                    iban_starts, iban_ends = _iban_spans(text)
                inside = bisect_left(iban_starts, last) - 1
                if inside >= 0 and iban_ends[inside] > first:
                    continue
                return True
    return False


# v2.0.2 (Operator's ruling, 9 December 2026): a password, PIN or door code stated
# as such is refused even when it is an ordinary low-entropy value, which every
# other rule here lets through. The statement is declarative: a credential
# noun, an optional ``for``/``of``/... qualifier of up to five words, then a
# copula (``is``, ``was``, ``is now``, ``is set to``, ``has been changed to``)
# or a ``:``/``=``/``:=`` separator, then the value. The qualifier admits only a
# preposition phrase, so the noun must head the subject: "the password for the
# office is X" states a password, "the password manager is X" and "the password
# expiry is X" do not. Every repetition is bounded, so each noun costs a
# constant and the rule is linear in the text whatever the noun density.
#
# Bare ``pin`` is a verb and an electronics term, so a PIN or PUK value must be
# four to twelve digits; ``pin 13``, ``pin = 13`` and ``PIN the tab`` pass.
# ``building code`` and ``zip code`` are deliberately not credential nouns.
_STATEMENT_NOUN = re.compile(
    r"(?<![A-Za-z])(?:"
    r"(?P<pin>pin(?:[ _-]?code)?|puk)"
    r"|pass(?:word|wd|phrase|code)"
    r"|(?:door|access|alarm|gate|entry|entrance|keypad|lock|unlock|safe|garage)"
    r"[ _-]?code"
    r")(?![A-Za-z])",
    re.IGNORECASE,
)
_QUALIFIER_WORD = r"[\w@'&/+.-]{0,39}[\w@'&/+-]"
_STATEMENT_TAIL = re.compile(
    r"(?:[ \t]{1,4}(?:for|of|to|on|at|in|from)"
    rf"(?:[ \t]{{1,4}}{_QUALIFIER_WORD}){{1,5}}?)?"
    r"(?:"
    r"[*_`\"']{0,3}[ \t]{0,4}(?::=|[:=])[*_`]{0,3}\s{0,4}"
    r"|[ \t]{1,4}(?:"
    r"(?:is|was)(?:[ \t]{1,4}(?:now|still|currently|also))?"
    r"(?:[ \t]{1,4}(?:set|changed|reset|updated)[ \t]{1,4}to)?"
    r"|(?:has|have)[ \t]{1,4}been[ \t]{1,4}(?:set|changed|reset|updated)[ \t]{1,4}to"
    r"|(?:set|changed|reset|updated)[ \t]{1,4}to"
    r")[ \t]{0,4}:?[ \t]{1,4}"
    r")"
    r"(?:[\"'`“‘«](?P<quoted>[^\"'`”’»\n]{1,128})[\"'`”’»]|(?P<bare>\S{1,128}))"
    r"(?:[ \t]{1,4}(?P<next>[A-Za-z]{1,16}))?",
    re.IGNORECASE,
)
# What a value is not. A placeholder or reference (``<redacted>``,
# ``********``, ``${DB_PASSWORD}``, ``%PASSWORD%``, ``{{ vault }}``), a code
# expression (``os.environ['X']``, ``getpass()``), a URL or a path names where a
# credential lives rather than what it is; a date, a time, a percentage or a
# measure (``12-character``, ``16 characters``) describes one. ``1Password`` is
# the one product name that collides with the digit test, and is named.
_PLACEHOLDER_VALUE = re.compile(
    r"[*•·xX.#?_-]+|<[^<>]*>|\[[^\[\]]*\]|\{\{.*\}\}"
    r"|\$\{?[A-Z_][A-Z0-9_]*\}?|%[A-Za-z_][A-Za-z0-9_]*%"
)
_DESCRIPTIVE_VALUE = re.compile(
    r"[A-Za-z_][\w.]*[\[(].*"
    r"|[A-Za-z][A-Za-z0-9+.-]*://.*"
    r"|(?:~|\.{1,2})?/.*"
    r"|1password.*"
    r"|\d{4}-\d{2}-\d{2}(?:[T ].*)?"
    r"|\d{1,2}[./]\d{1,2}[./]\d{2,4}"
    r"|\d{1,2}:\d{2}(?::\d{2})?"
    r"|\d+(?:[.,]\d+)?%"
    r"|\d+-[A-Za-z]+",
    re.IGNORECASE,
)
_NUMERIC_VALUE = re.compile(r"[0-9][0-9.,'-]*\+?")
_MEASURE_WORDS = frozenset(
    {
        "char",
        "chars",
        "character",
        "characters",
        "digit",
        "digits",
        "letter",
        "letters",
        "symbol",
        "symbols",
        "word",
        "words",
        "byte",
        "bytes",
        "bit",
        "bits",
        "second",
        "seconds",
        "minute",
        "minutes",
        "hour",
        "hours",
        "day",
        "days",
        "week",
        "weeks",
        "month",
        "months",
        "year",
        "years",
        "time",
        "times",
        "attempt",
        "attempts",
        "try",
        "tries",
        "long",
        "old",
    }
)
_PIN_VALUE = re.compile(r"[0-9]{4,12}")
_LEADING_WRAP = "([{"
_TRAILING_WRAP = ".,;:!?)]}\"'"


def _states_a_value(statement: re.Match[str], pin: bool) -> bool:
    quoted = statement.group("quoted")
    if quoted is not None:
        value = quoted.strip()
        if _PLACEHOLDER_VALUE.fullmatch(value) is not None:
            return False
        if pin:
            return _PIN_VALUE.fullmatch(value) is not None
        return len(value) >= 4
    raw = statement.group("bare")
    if _PLACEHOLDER_VALUE.fullmatch(raw) is not None:
        return False
    value = raw.lstrip(_LEADING_WRAP).rstrip(_TRAILING_WRAP)
    if len(value) < 4:
        return False
    if pin:
        return _PIN_VALUE.fullmatch(value) is not None
    if _DESCRIPTIVE_VALUE.fullmatch(value) is not None:
        return False
    following = statement.group("next")
    if (
        following is not None
        and following.lower() in _MEASURE_WORDS
        and _NUMERIC_VALUE.fullmatch(value) is not None
    ):
        return False
    return any(
        character.isdigit() or not (character.isalnum() or character in ".'_-")
        for character in value
    )


def _contains_credential_statement(text: str) -> bool:
    for noun in _STATEMENT_NOUN.finditer(text):
        statement = _STATEMENT_TAIL.match(text, noun.end())
        if statement is not None and _states_a_value(
            statement, noun.group("pin") is not None
        ):
            return True
    return False


def _contains_contextual_entropy(text: str) -> bool:
    # Candidates are found across the whole text and then filtered by position,
    # rather than by slicing the window out first. Slicing truncates any
    # candidate straddling the boundary, which distorts its entropy and leaves a
    # partial UUID that no longer matches the shape excluded below.
    #
    # The test is overlap rather than containment. A keyword's own letters share
    # the candidate charset, so "password=SECRET" is a single run beginning
    # before the keyword ends; requiring the run to start after it would miss
    # the commonest shape this rule exists to catch.
    #
    # The candidate scan is deferred until the first keyword: keyword-free text
    # — the common clean case — pays nothing beyond the keyword search. Each
    # keyword then bisects into the candidates overlapping its own window
    # instead of scanning all of them, and each candidate's verdict is computed
    # at most once however many windows it falls in. Both bounds matter:
    # keyword-dense text was otherwise quadratic in caller-controlled input,
    # which an authorised caller could turn into minutes of CPU per request.
    candidates: tuple[re.Match[str], ...] = ()
    ends: list[int] = []
    starts: list[int] = []
    verdicts: list[tuple[bool, bool, bool] | None] = []
    words: tuple[list[int], list[int]] = ([], [])
    for keyword in _ENTROPY_KEYWORD.finditer(text):
        if not candidates:
            candidates = tuple(_ENTROPY_CANDIDATE.finditer(text))
            if not candidates:
                return False
            ends = [candidate.end() for candidate in candidates]
            starts = [candidate.start() for candidate in candidates]
            verdicts = [None] * len(candidates)
            spans = [word.span() for word in _WORD.finditer(text)]
            words = ([start for start, _ in spans], [end for _, end in spans])
        # Overlap means end > keyword.end() and start < keyword.end() + window;
        # matches are disjoint and ordered, so both lists are sorted.
        first = bisect_right(ends, keyword.end())
        last = bisect_left(starts, keyword.end() + _WINDOW)
        for index in range(first, last):
            verdict = verdicts[index]
            if verdict is None:
                verdict = _candidate_verdict(text, candidates[index])
                verdicts[index] = verdict
            trips, word_shaped, file_shaped = verdict
            if (
                trips
                and not file_shaped
                and (
                    not word_shaped
                    or _keyword_labels(text, keyword, candidates[index], words)
                )
            ):
                return True
    return False


# Two groups with one iteration order between them. The Cairn-owned rules
# match over the folded text; the upstream detectors are line-oriented and
# take the lines ``screen`` splits exactly once, rather than each of the
# twenty-six re-splitting the same field. Both groups are sorted by rule
# identity at build — and every ``cairn.secret/v1/<name>`` sorts before every
# ``cairn.secret/v1/upstream/<Name>`` — so ``screen`` emits findings already
# in the documented order without sorting per call. The cross-group ordering
# is pinned by ``test_findings_are_sorted_by_field_path_then_rule``, which
# fires rules from both groups; an assert here was dropped because ``-O``
# strips it, which is a guard that only pretends to guard.
_TEXT_RULES: tuple[tuple[str, Callable[[str], bool]], ...] = (
    (AUTHORIZATION_HEADER, _contains_authorization_header),
    (CAIRN_TOKEN, _contains_cairn_token),
    (CONTEXTUAL_ENTROPY, _contains_contextual_entropy),
    (CREDENTIAL_STATEMENT, _contains_credential_statement),
    (CREDENTIAL_URI, _contains_credential_uri),
    (PAYMENT_CARD, _contains_payment_card),
    (PEM_BLOCK, _contains_pem_block),
    (PROVIDER_TOKEN, _contains_provider_token),
)
_LINE_RULES: tuple[tuple[str, Callable[[tuple[str, ...]], bool]], ...] = tuple(
    sorted(
        ((f"{POLICY_VERSION}/{suffix}", matches) for suffix, matches in DETECTOR_RULES),
        key=lambda pair: pair[0],
    )
)


# Every Unicode format character (general category Cf), pinned as ranges rather
# than swept at import: scanning the whole codepoint space costs about 43ms,
# which is not a price to pay on every process start. A test compares this
# constant against a live scan, the same shape as the P-25 detector parity
# check, so a Python upgrade that adds a format character fails CI instead of
# quietly leaving a hole.
_FORMAT_CHARACTER_RANGES: tuple[tuple[int, int], ...] = (
    (0x00AD, 0x00AD),
    (0x0600, 0x0605),
    (0x061C, 0x061C),
    (0x06DD, 0x06DD),
    (0x070F, 0x070F),
    (0x0890, 0x0891),
    (0x08E2, 0x08E2),
    (0x180E, 0x180E),
    (0x200B, 0x200F),
    (0x202A, 0x202E),
    (0x2060, 0x2064),
    (0x2066, 0x206F),
    (0xFEFF, 0xFEFF),
    (0xFFF9, 0xFFFB),
    (0x110BD, 0x110BD),
    (0x110CD, 0x110CD),
    (0x13430, 0x1343F),
    (0x1BCA0, 0x1BCA3),
    (0x1D173, 0x1D17A),
    (0xE0001, 0xE0001),
    (0xE0020, 0xE007F),
)

_FORMAT_CHARACTERS: dict[int, None] = dict.fromkeys(
    codepoint
    for low, high in _FORMAT_CHARACTER_RANGES
    for codepoint in range(low, high + 1)
)


def normalise_for_screening(text: str) -> str:
    """Fold a screening copy of the text; the caller's own bytes are untouched.

    Public because the custody seam's I-96 boundary decision must be made
    over the same rendering the screen judges (the re-review finding over
    `db8b510`: a format separator or a fullwidth prefix made a constructed
    credential look standalone to a raw-text boundary). Format characters
    are stripped *before* NFKC runs: a format character has combining class
    0 and blocks canonical composition, so normalising first can leave a
    composition boundary the strip then exposes, and a second fold would
    compose it (the closure-review finding over ``c9ccda2``: A + U+200B +
    U+030A). Stripping first makes the fold idempotent — NFKC emits no
    format character (pinned by test against the running Unicode database)
    and is idempotent itself — so a seam that pre-folds hands ``screen``
    text the screen's own fold leaves unchanged.

    ASCII short-circuits, and not merely as an optimisation: ASCII is already
    NFKC-normal and the lowest format character is U+00AD, so the transform is
    provably the identity there. It is also the common case, which is why a
    2 MiB request costs nothing to pass through.

    I-30 forbids normalising *stored* content, and this does not: the fold
    exists only to be pattern-matched and is then discarded, so exact evidence
    still keeps the decoded bytes it arrived with.
    """
    if text.isascii():
        return text
    return unicodedata.normalize("NFKC", text.translate(_FORMAT_CHARACTERS))


# v2.0.2 (Operator's ruling, 9 December 2026): ``A K I A 0 1 2 …`` is the unbroken
# key with a separator after every character, and every literal rule missed it.
# Rather than a pattern per rule, the screen also judges a de-spaced view: each
# run of at least four single characters, each standing alone between single
# spaces, dots or hyphens, is closed up, and every rule runs over that view as
# well as the folded text. A finding therefore names the rule that recognises
# the secret, exactly as for the unbroken form. Only single characters are
# joined, so ordinary words are never run together; ``AKIA IOSFODNN7EXAMPLE``
# (one separator inside the key) is untouched and stays the residual stated
# above. The view is built from the fold, so it inherits the zero-width and
# fullwidth handling. The run is one left-to-right pass with no nested
# repetition, so building it is linear.
_SPACED_CHARACTER = r"[A-Za-z0-9_+/=]"
_SPACED_RUN = re.compile(
    rf"(?<!{_SPACED_CHARACTER}){_SPACED_CHARACTER}"
    rf"(?:[ .\-]{_SPACED_CHARACTER}(?!{_SPACED_CHARACTER})){{3,}}"
)
_SPACED_SEPARATOR = re.compile(r"[ .\-]")


def _close_up_spaced_runs(text: str) -> str:
    return _SPACED_RUN.sub(lambda run: _SPACED_SEPARATOR.sub("", run.group()), text)


@dataclass(frozen=True, slots=True)
class SecretFinding:
    rule: str
    field_path: str


class SecretScreen:
    """The ``cairn.secret/v1`` screen over one caller-authored text field.

    Every rule runs on every call. Short-circuiting on the first match would
    make the result depend on rule order, which a later rule could silently
    disturb; running them all costs a second pass over text already bounded by
    I-30 and keeps a redacting caller told about everything it must fix.

    One field is the exception, by ruling rather than by drift: the
    ``evidence_payload`` path skips the ``STATISTICAL_RULES`` per I-97. The
    field path is already this method's argument, so the matrix lives here —
    where the policy is — rather than at each seam.
    """

    def screen(self, field_path: str, text: str) -> tuple[SecretFinding, ...]:
        exempt = (
            STATISTICAL_RULES
            if field_path == EVIDENCE_PAYLOAD_FIELD
            else frozenset[str]()
        )
        candidate = normalise_for_screening(text)
        # The de-spaced view is judged only when it differs: most text has no
        # spaced run, and then the screen does exactly what it did before.
        views = [candidate]
        closed_up = _close_up_spaced_runs(candidate)
        if closed_up != candidate:
            views.append(closed_up)
        # split("\n"), never splitlines(). splitlines() also breaks on \v, \f,
        # \x1c-\x1e, \x85, U+2028 and U+2029, every one of which regex ``\s``
        # matches - so a detector whose pattern tolerates whitespace between a
        # keyword and its value would bridge the character while the scan had
        # already cut the line in two. One invisible byte would have smuggled a
        # password past KeywordDetector. Splitting on real newlines only keeps
        # more text in front of each pattern, never less.
        line_views = [tuple(view.split("\n")) for view in views]
        # Already in the documented (field_path, rule) order: the field path is
        # this call's single argument, and the rule groups are sorted at build.
        findings = [
            SecretFinding(rule=rule, field_path=field_path)
            for rule, matches in _TEXT_RULES
            if rule not in exempt and any(matches(view) for view in views)
        ]
        findings.extend(
            SecretFinding(rule=rule, field_path=field_path)
            for rule, matches in _LINE_RULES
            if rule not in exempt and any(matches(lines) for lines in line_views)
        )
        return tuple(findings)


def first_finding(
    screen: SecretScreen, fields: Iterable[tuple[str, str]]
) -> SecretFinding | None:
    """The first finding over ``fields`` in the order given, or ``None``.

    Deliberately short-circuiting, and deliberately *not* the same rule as
    ``screen`` itself: within one field every rule always runs, because rule
    order must not decide the answer, but across fields the seam stops at the
    first dirty one. Only the first finding reaches the response, and a
    maximum ingest carries 6.25 MiB of fact bodies, so scanning the rest after
    the answer is settled buys the caller nothing.

    The order of ``fields`` is therefore part of each caller's behaviour, not
    an incidental iteration order.
    """
    for field_path, text in fields:
        findings = screen.screen(field_path, text)
        if findings:
            return findings[0]
    return None


def audit_reason_code(rule: str) -> str:
    """Map a rule identity onto the closed ``secret_<stem>`` audit reason code.

    The frozen ``cairn.audit/v1`` value has no field for a rule identity, and
    reopening I-54 is out of scope, so P-26 carries the rule in the denial
    event's ``reason_code`` instead. Derived rather than tabulated: a
    hand-written mapping would be a second copy of the rule vocabulary and
    could drift from it silently. The full 34-entry enumeration is asserted
    literally in ``tests/screening/test_policy.py``, which is where drift has
    to fail — the same shape as the P-25 detector parity check.

    Every result satisfies ``cairn.catalogue.audit``'s reason-code grammar:
    lowercase, underscore-separated, and at 40 characters for the longest —
    ``secret_upstream_telegrambottokendetector`` — well inside its
    63-character ceiling.
    """
    stem = rule.removeprefix(f"{POLICY_VERSION}/")
    return f"secret_{stem.replace('/', '_').replace('-', '_').lower()}"
