"""Recall's response shape: ``max_hit_bytes`` excerpts, the advisory
``intent`` hint and the ``omitted`` report, on both catalogue backends."""

import itertools
import json
import random
import re
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import cast
from uuid import UUID, uuid4

import pytest
from support.catalogue_fixture import Catalogue
from test_memory import _memory, _seed
from test_retrieval import (
    _CORRELATION_ID,
    _JOB,
    _NOW,
    _OUTSIDER_ID,
    _REALM,
    _SCOPE,
    _SIBLING_JOB,
    _TASK,
    _agent_actor,
    _ingest_facts,
    _insert_grant,
    _outsider_actor,
    _rows,
    _seed_outsider,
)

from cairn.authority import lexical, memory
from cairn.authority.credentials import GrantOperation
from cairn.authority.gate import Actor
from cairn.authority.memory_codec import memory_value
from cairn.authority.memory_page_types import RecallPage, RecallPageResult
from cairn.authority.memory_pages import CairnMemoryPages
from cairn.authority.memory_types import (
    BODY_MAX_BYTES,
    MAX_EXCERPT_SEARCH_BYTES,
    MAX_FACT_SUPERSEDES,
    RecallOmitted,
)
from cairn.authority.recall_pipeline import HISTORY_PREDECESSOR_HITS
from cairn.authority.recall_snapshots import SnapshotStore
from cairn.catalogue.audit import Classification, Scope
from cairn.catalogue.transactions import FailureCode, Rejected
from cairn.client.validation import validate_recall

_QUERY = "harbour crane ledger"
# Ranked first: shares all three query tokens, and is long.
_LONG = "The harbour crane ledger lists every lift. " + "Filler words pad it. " * 120
# Ranked below it: one shared token each, equal length, so they tie on size.
_SHORT = ("Harbour note alpha.", "Harbour note bravo.", "Harbour note gamma.")
# Shares no token: never eligible with relevant_only.
_UNRELATED = "Pebble inventory for the garden path."


def _recall(
    path: Path,
    *,
    budget: int = 16384,
    max_hit_bytes: int | None = None,
    intent: str | None = None,
    actor: Actor | None = None,
    query: str = _QUERY,
) -> memory.RecallResult | Rejected:
    return _memory(path).recall(
        _agent_actor() if actor is None else actor,
        memory.Recall(
            _SCOPE,
            query,
            budget,
            relevant_only=True,
            max_hit_bytes=max_hit_bytes,
            intent=intent,
        ),
        correlation_id=_CORRELATION_ID,
    )


def _ok(result: memory.RecallResult | Rejected) -> memory.RecallResult:
    assert isinstance(result, memory.RecallResult)
    return result


def _bytes(value: object) -> bytes:
    return memory._json(memory_value(value))


def _store(path: Path) -> None:
    _seed(path)
    _ingest_facts(path, bodies=(_LONG, *_SHORT, _UNRELATED))


def _sizes(path: Path) -> dict[str, int]:
    """Each eligible hit's disclosed size, by body, from an unbounded recall."""
    result = _ok(_recall(path))
    return {hit.fact.body: len(_bytes(hit)) for hit in result.hits}


def test_without_max_hit_bytes_hits_keep_their_shape_and_bytes(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _store(tmp_path)
    plain = _ok(_recall(tmp_path))
    capped = _ok(_recall(tmp_path, max_hit_bytes=65536))
    assert [hit.fact.body for hit in plain.hits][0] == _LONG
    assert all(hit.excerpt is None and hit.body_bytes is None for hit in plain.hits)
    # A cap no body exceeds changes nothing, byte for byte.
    assert _bytes(plain) == _bytes(capped)
    packet = memory_value(plain)
    assert isinstance(packet, dict)
    for hit in cast(list[dict[str, object]], packet["hits"]):
        assert "body" in hit and "excerpt" not in hit and "body_bytes" not in hit
    assert packet["omitted"] == {
        "not_returned": 0,
        "budget_skipped": 0,
        "skipped_higher_ranked": False,
        "folded": [],
        "subject_capped": 0,
        "best_skipped_score": None,
    }


@pytest.mark.parametrize(
    ("max_hit_bytes", "accepted"),
    [(255, False), (256, True), (65536, True), (65537, False), (0, False)],
)
def test_max_hit_bytes_bounds(
    catalogue: Catalogue, tmp_path: Path, max_hit_bytes: int, accepted: bool
) -> None:
    _store(tmp_path)
    result = _recall(tmp_path, max_hit_bytes=max_hit_bytes)
    if accepted:
        assert isinstance(result, memory.RecallResult)
    else:
        assert isinstance(result, Rejected)
        assert result.failure.code is FailureCode.INVALID_REQUEST


@pytest.mark.parametrize("value", [True, 256.0, "256"])
def test_max_hit_bytes_must_be_an_integer(
    catalogue: Catalogue, tmp_path: Path, value: object
) -> None:
    _store(tmp_path)
    result = _recall(tmp_path, max_hit_bytes=cast(int, value))
    assert isinstance(result, Rejected)
    assert result.failure.code is FailureCode.INVALID_REQUEST


def test_intent_is_validated_and_changes_nothing(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _store(tmp_path)
    unhinted = _ok(_recall(tmp_path, budget=1200))
    plain = _bytes(unhinted)
    for intent in ("current", "history", "lookup"):
        hinted = _ok(_recall(tmp_path, budget=1200, intent=intent))
        # The result names the reading used (v2.0.2); nothing else differs.
        assert hinted.intent == intent
        assert _bytes(replace(hinted, intent=unhinted.intent)) == plain
    for invalid in ("Current", "", "past"):
        result = _recall(tmp_path, intent=invalid)
        assert isinstance(result, Rejected)
        assert result.failure.code is FailureCode.INVALID_REQUEST


def _check_excerpt(hit: memory.MemoryFact, limit: int) -> bytes:
    excerpt = hit.excerpt
    assert excerpt is not None
    encoded = hit.fact.body.encode("utf-8")
    assert hit.body_bytes == len(encoded) > limit
    assert encoded[excerpt.start : excerpt.end] == excerpt.text.encode("utf-8")
    assert 0 < excerpt.end - excerpt.start <= limit
    packet = memory_value(hit)
    assert isinstance(packet, dict)
    assert "body" not in packet
    assert packet["excerpt"] == {
        "text": excerpt.text,
        "start": excerpt.start,
        "end": excerpt.end,
    }
    assert packet["body_bytes"] == len(encoded)
    return encoded


def test_excerpt_is_the_best_window_and_round_trips(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    # Multi-byte words throughout; the query's tokens sit near the end.
    body = "Ünïcødé façade €uro 東京 naïve " * 30 + "harbour crane ledger 終わり"
    _ingest_facts(tmp_path, bodies=(body,))
    (hit,) = _ok(_recall(tmp_path, max_hit_bytes=256)).hits
    encoded = _check_excerpt(hit, 256)
    assert hit.excerpt is not None
    assert "harbour crane ledger" in hit.excerpt.text
    assert hit.excerpt.text.endswith("harbour crane ledger")
    # Whole words: each edge is the body's edge or whitespace.
    assert (
        hit.excerpt.start == 0
        or encoded[hit.excerpt.start - 1 : hit.excerpt.start].isspace()
    )
    assert not hit.excerpt.text[0].isspace() and not hit.excerpt.text[-1].isspace()


def test_body_without_a_query_token_yields_its_opening_words(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    body = "  Ärger über Öl " * 40
    _ingest_facts(tmp_path, bodies=(body,))
    # relevant_only false admits it without a match, whatever its age.
    result = _memory(tmp_path).recall(
        _agent_actor(),
        memory.Recall(_SCOPE, "zeppelin", relevant_only=False, max_hit_bytes=256),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(result, memory.RecallResult)
    (hit,) = result.hits
    _check_excerpt(hit, 256)
    assert hit.excerpt is not None
    assert hit.excerpt.start == 2
    assert hit.excerpt.text.startswith("Ärger über Öl")


def test_a_cut_word_can_give_an_excerpt_a_query_token_its_body_lacks(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    # The body is one 257-byte word, so no whole word fits 256 bytes and
    # the fallback cuts it: the cut text is a query token the body is not.
    query = "x" * 256
    body = query + "y"
    assert lexical.tokens(body).isdisjoint(lexical.tokens(query))
    _seed(tmp_path)
    _ingest_facts(tmp_path, bodies=(body,))
    result = _memory(tmp_path).recall(
        _agent_actor(),
        memory.Recall(_SCOPE, query, relevant_only=False, max_hit_bytes=256),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(result, memory.RecallResult)
    (hit,) = result.hits
    _check_excerpt(hit, 256)
    assert hit.excerpt is not None
    assert (hit.excerpt.start, hit.excerpt.end, hit.excerpt.text) == (0, 256, query)
    assert lexical.tokens(hit.excerpt.text) == lexical.tokens(query)


def test_best_window_ties_go_to_the_earliest_and_long_words_are_cut() -> None:
    body = "alpha " + "x" * 300 + " alpha beta"
    start, end = lexical.best_window(body, "alpha", 256)
    assert (start, end) == (0, 5)
    start, end = lexical.best_window(body, "beta", 256)
    assert body.encode()[start:end] == b"alpha beta"
    assert lexical.best_window("short body", "x", 256) == (0, 10)


def test_an_oversized_word_never_displaces_a_whole_word_match() -> None:
    # The first word is 260 bytes: cutting it would make "*...crane" match.
    body = "*" * 251 + "cranehard crane"
    assert len(body.split()[0].encode()) == 260
    start, end = lexical.best_window(body, "crane", 256)
    assert body.encode()[start:end] == b"crane"
    # No content-token match: the earliest window that fits, not the opening
    # bytes, since the 300-byte first word is in no window.
    body = "x" * 300 + " crane " + "filler " * 60
    start, end = lexical.best_window(body, "ledger", 256)
    assert body.encode()[start:end].startswith(b"crane filler")
    # A query of common words only has no content token: the same choice.
    assert lexical.best_window(body, "the of and", 256) == (start, end)


def test_a_cut_inside_a_word_only_when_no_word_fits() -> None:
    # Every word is longer than the cap: the first word, cut on a character
    # boundary, even though a later word holds the query token.
    body = "é" * 200 + " " + "crane" + "x" * 300
    assert lexical.best_window(body, "crane", 256) == (0, 256)
    body = "  a" + "é" * 200
    start, end = lexical.best_window(body, "zz", 256)
    assert (start, end) == (2, 257)
    assert body.encode()[start:end].decode() == "a" + "é" * 127
    # Whitespace only: its opening bytes, cut the same way.
    assert lexical.best_window(" " * 300, "zz", 256) == (0, 256)
    assert lexical.best_window("　" * 100, "zz", 256) == (0, 255)


_SPAN = re.compile(r"\S+")


def _naive_window(body: str, query: str, limit: int) -> tuple[int, int]:
    """The contract's rule, computed the slow way: every maximal window of
    whole words, scored by tokenising its own text."""
    encoded = body.encode()
    if len(encoded) <= limit:
        return 0, len(encoded)
    cues = lexical.tokens(query)
    spans = [
        (len(body[: m.start()].encode()), len(body[: m.end()].encode()))
        for m in _SPAN.finditer(body)
    ]
    best: tuple[int, int, int] | None = None
    for i, (start, end) in enumerate(spans):
        if end - start > limit:
            continue
        j = i
        while j + 1 < len(spans) and spans[j + 1][1] - start <= limit:
            j += 1
        text = encoded[start : spans[j][1]].decode()
        score = len(lexical.tokens(text) & cues) if cues else 0
        if best is None or score > best[0]:
            best = (score, start, spans[j][1])
    if best is not None:
        return best[1], best[2]
    start = spans[0][0] if spans else 0
    end = min(len(encoded), start + limit)
    while end < len(encoded) and encoded[end] & 0xC0 == 0x80:
        end -= 1
    return start, end


def test_best_window_agrees_with_the_naive_rule() -> None:
    vocabulary = (
        "crane", "Cranes", "harbour-crane", "harbour", "ledger", "0.5.9",
        "a.b", "東京", "naïve", "the", "crane,", "lift", "é" * 40,
        "x" * 120, "y" * 300, "Ünïcødé", "nginx-exporter", "exporter",
    )  # fmt: skip
    gaps = (" ", "  ", "\n", "\t ", "　")
    generator = random.Random(334)
    for _ in range(2500):
        count = generator.randint(1, 120)
        body = "".join(
            generator.choice(vocabulary) + generator.choice(gaps) for _ in range(count)
        )
        query = " ".join(generator.sample(vocabulary, generator.randint(0, 4)))
        limit = generator.choice((256, 300, 512, 1024))
        assert lexical.best_window(body, query, limit) == _naive_window(
            body, query, limit
        ), (body, query, limit)


def test_shortest_window_never_exceeds_the_best_window() -> None:
    vocabulary = (
        "crane", "lift", "東京", "naïve", "é" * 40, "a", "x" * 120, "y" * 300,
        "nginx-exporter",
    )  # fmt: skip
    gaps = (" ", " ", "  ", "\n", "　", " " * 100, " " * 300)
    generator = random.Random(538)
    checked = decided = 0
    for _ in range(4000):
        words = generator.sample(vocabulary, generator.randint(1, 5))
        body = generator.choice(("", " ", " " * 280)) + "".join(
            generator.choice(words) + generator.choice(gaps[: generator.randint(1, 7)])
            for _ in range(generator.randint(1, 120))
        )
        limit = generator.choice((256, 257, 300, 512, 1024))
        if len(body.encode()) <= limit:
            continue
        start, end = lexical.best_window(body, "crane lift", limit)
        least = lexical.shortest_window(body, limit)
        assert 0 <= least <= end - start, (body, limit)
        checked += 1
        decided += least > 0
    assert checked > 2000 and decided > 200
    # Ordinary text falls short of the cap by about a word, no more.
    assert lexical.shortest_window(_LONG, 1024) == 1024 - len("harbour ")
    # The edges: whitespace only, one word cut inside a character, a body
    # that is short once its outer whitespace is gone.
    for body in ("　" * 100, "東" * 100, " " * 300 + "crane", "y" * 300 + " a"):
        start, end = lexical.best_window(body, "crane", 256)
        assert lexical.shortest_window(body, 256) <= end - start


# Synthetic bodies: English, German, French, Markdown and wrapped prose. "¦"
# marks a true sentence, line or item boundary and "¤" a clause boundary after
# a semicolon, set by hand and not by the rule under test, which leaves "¤" out.
_MARKED = (
    # English prose, status notes
    "The harbour crane ledger moved to the new store on 25 Oct 2026.¦ The old copy stays read-only until the audit ends.¦ Nobody has checked the backup yet, so the migration is not complete.¦ The pilot runs on v2.0.3 and must not be upgraded before the audit.¦ Status is open.¦ Marta owns the follow-up and reports on Friday.",
    "Task seven is done.¦ Task eight is not started, because the supplier has not confirmed the delivery date.¦ The invoice was paid on 3 Nov 2026 (reference 4471).¦ No copy was found on the laptop;¤ the desktop copy is stale;¤ the server copy is current.¦ Delete neither before the review.¦ The review is planned for January.",
    "Dr. Keller approved the plan on 12 Dec. 2026, but Prof. Lang did not.¦ The greenhouse pump runs at approx. 40 litres per hour.¦ Replace the filter every six weeks, e.g. with type B.¦ The spare filters are in room No. 5 next to the boiler.¦ The alarm is disabled during maintenance.¦ Enable it again afterwards!",
    "Is the archive complete?¦ No, two boxes from 2019 are missing.¦ The missing boxes were last seen in the basement on 14 Aug 2026.¦ Search there first;¤ then ask the transport company;¤ do not reorder the labels.¦ The archive index lists 418 boxes in total.¦ The index was printed, signed and stored with the caretaker.",
    "Release v1.4.0 fixed the import but broke the export on Windows hosts.¦ Version v1.4.1 fixes both and was tested with Python 3.13.2 on Linux only.¦ The Windows test is still open.¦ Do not announce the release before that test has passed.¦ The changelog mentions neither limitation.¦ Ruth writes the missing paragraph tomorrow.",
    "The bakery order is 40 rolls, not 60.¦ Pickup is at 07:30 on Saturday at the back door.¦ Payment happens on delivery;¤ cash is not accepted.¦ The contact is Mr. Olsen, who speaks Danish and English.¦ If the van is late, call the shop and not the driver.¦ Last month the order arrived two hours late.",
    "We decided against the blue paint.¦ The green paint has not arrived, and the painter leaves on 9 Jan 2027.¦ The kitchen comes first, then the hall, then the stairs.¦ The ceiling is not part of the contract.¦ Windows stay closed for a day after each coat.¦ Keep the receipts, because the landlord pays half of the material.",
    "The choir meets every Tuesday except in July.¦ The concert was moved from 5 June to 12 June 2027.¦ Tickets sold for the old date remain valid.¦ The organ is not tuned yet;¤ the tuner comes in May.¦ Two sopranos are missing.¦ The programme will not be printed before the soloist has confirmed the encore in writing.",
    # German
    "Die Heizung wurde am 25. Oktober 2026 gewartet.¦ Der Brenner ist nicht ersetzt worden, weil das Ersatzteil fehlt.¦ Laut Herrn Dr. Meier genügt z. B. ein Filter der Klasse F7.¦ Die nächste Wartung ist noch offen.¦ Bitte vorher den Hauswart anrufen, Nr. 12 im Verzeichnis.¦ Der Schlüssel liegt nicht mehr im Büro.",
    "Der Vertrag läuft bis zum 31. März 2027 und verlängert sich nicht automatisch.¦ Die Kündigung muss schriftlich erfolgen.¦ Eine E-Mail genügt nicht!¦ Der Vermieter hat den Eingang noch nicht bestätigt;¤ eine Mahnung ist vorbereitet.¦ Die Kaution beträgt ca. 2400 Franken inkl. Zinsen.¦ Übergabe ist am Montag.",
    "Das Archiv zieht im Frühjahr um.¦ Die Kisten sind gezählt, aber nicht beschriftet.¦ Frau Bühler prüft bis Freitag, ob die Regale tragen.¦ Falls nicht, bleiben die schweren Bände im Keller.¦ Der Lift ist zu klein für die Schränke.¦ Größere Möbel müssen über die Außentreppe getragen werden, was bei Eis verboten ist.",
    "Version 3.2.0 läuft seit dem 18.12.2026 auf dem Testgerät.¦ Der Fehler mit den Umlauten ist behoben;¤ der Fehler mit den Datumsangaben ist es nicht.¦ Vor dem 5. Januar wird nichts ausgeliefert.¦ Die Prüfung übernimmt Jürgen.¦ Offene Punkte stehen im Protokoll, Abschnitt 4.2.¦ Das Protokoll ist noch nicht freigegeben.",
    "Ist der Zug pünktlich?¦ Nein, er fällt am Sonntag aus.¦ Der Ersatzbus fährt um 08:15 Uhr ab Gleis 3 bzw. ab dem Vorplatz.¦ Reservierungen gelten im Bus nicht.¦ Fahrräder werden nicht mitgenommen.¦ Die Rückfahrt am Abend ist wieder normal.¦ Billette müssen vor der Abfahrt gelöst werden, sonst wird ein Zuschlag fällig.",
    "Der Garten braucht zwei Kubikmeter Erde.¦ Die Lieferung kommt nicht vor Mitte April.¦ Tomaten, Bohnen und Kürbisse stehen fest, Kartoffeln nicht.¦ Der Zaun wurde im Herbst repariert.¦ Das Wasserfass ist undicht;¤ es wird ersetzt.¦ Die Nachbarin gießt während der Ferien, aber nur die Beete auf der Südseite des Hauses.",
    # French
    "La réunion du 25 octobre 2026 n'a pas eu lieu.¦ Le nouveau rendez-vous est fixé au 3 novembre à 14 h.¦ M. Dupont ne viendra pas ;¤ sa collègue le remplace.¦ Le budget n'est pas encore approuvé.¦ Attention !¦ La salle a changé, voir le plan affiché à l'entrée.¦ Les documents doivent être envoyés avant mercredi soir.",
    "Le vélo a été réparé, mais les freins ne sont pas réglés.¦ L'atelier est fermé jusqu'au 7 janvier.¦ La facture s'élève à 85 francs, pièces comprises.¦ Faut-il changer la chaîne ?¦ Non, elle tient encore une saison.¦ Le pneu arrière est usé ;¤ il faut le remplacer avant l'été.¦ Garder l'ancien éclairage comme réserve.",
    "Le serveur de test utilise la version v2.0.3 depuis lundi.¦ La sauvegarde n'est pas chiffrée.¦ Mme Favre refuse la mise en production tant que ce point reste ouvert.¦ La clé est conservée hors ligne, cf. la procédure interne.¦ Aucune donnée réelle n'a été copiée.¦ Le prochain contrôle est prévu en février.",
    "La bibliothèque ouvre à neuf heures sauf le lundi.¦ Les prêts ne sont plus prolongés par téléphone.¦ L'amende est de deux francs par semaine et par livre.¦ Le catalogue en ligne est incomplet ;¤ les cartes imprimées font foi.¦ Le fonds ancien n'est pas accessible au public.¦ Une visite guidée est possible sur demande.",
    # Markdown and lists
    "# Moving checklist¦\n\n- Cancel the electricity contract, not the water contract¦\n- Return both keys to the caretaker by 31 Jan 2027¦\n- Photograph the scratches near the balcony door¦\n- Do not throw away the original lamps¦\n- Ask the neighbours about the cellar compartment¦\n- Forward the post for six months",
    "## Status¦\n\n* Parser: done, released as v0.9.1¦\n* Exporter: open, blocked by the missing schema¦\n* Importer: not started¦\n* Documentation: draft, needs a native speaker¦\n\n## Next¦\n\n* Write the schema before touching the exporter again¦\n* Decide whether the importer is needed at all¦\n* Ask for a second reviewer",
    "Shopping for the hut:¦\n- 3 kg of potatoes, no onions¦\n- lamp oil (two bottles)¦\n- matches; the old ones are damp¦\n- first aid kit, check the expiry date¦\n- 12 eggs¦\n\nThe stove does not work with wet wood.¦ Bring dry kindling from home.¦ The path is closed after heavy snow.¦ Call the warden the evening before.",
    "> The committee did not accept the proposal.¦\n> A revised version is due on 15 Mar 2027.¦\n\nWe answered on the same day.¦ The revised version drops the second phase.¦\n\n- Costs fall by about a third¦\n- The timetable does not change¦\n- The second phase needs a separate vote¦\n\nNobody has scheduled that vote.",
    "| Host | State |¦\n|---|---|¦\n| lab-one | upgraded, not rebooted |¦\n| lab-two | waiting for disk space |¦\n| lab-three | retired on 2 Sep 2026 |¦\n| lab-four | upgraded and rebooted |¦\n\nThe table is copied by hand.¦ Compare it with the inventory before acting.¦ Lab-three must not be switched on again.",
    "Steps for the projector:¦\n1. Connect the cable before switching on¦\n2. Wait until the green lamp stops blinking¦\n3. Choose input two, never input one¦\n4. Adjust the focus with the outer ring¦\n5. Switch off at the remote control, not at the wall¦\n6. Leave the fan running for five minutes¦\n7. Lock the cabinet",
    # Hard-wrapped prose: a line break is no boundary
    "The water meter was read on 25 Oct 2026 and the\nvalue is not plausible.¦ The caretaker suspects\nthat the digits were swapped, but nobody has\nchecked the photograph.¦ A second reading takes\nplace next week.¦ Until then the bill must not be\npaid.¦ The supplier agreed to wait and sent a\nwritten confirmation to the office.",
    "Die Probe wurde verschoben, weil der Saal am\nSamstag nicht frei ist.¦ Neuer Termin ist der\n14. Februar 2027 um zehn Uhr.¦ Die Noten sind\nbestellt, aber noch nicht eingetroffen.¦ Wer nicht\nkommen kann, meldet sich bei Sabine.¦ Die Heizung im\nSaal bleibt aus;¤ warme Kleidung ist nötig.¦ Tee gibt es.",
    # One long sentence, short sentences, dense dates and versions
    "The survey found that the northern wall is dry while the southern wall is damp up to one metre above the floor although the drain was cleaned in spring and the gutter was replaced last year which means that the cause is still unknown and that no plaster should be applied before the measurements have been repeated in dry weather.",
    "It ran.¦ It failed.¦ Nobody saw it.¦ We ran it again.¦ It failed again.¦ The log is empty.¦ The disk is not full.¦ The clock is wrong.¦ We set the clock.¦ It ran.¦ It passed.¦ We do not know why.¦ The clock may be a red herring.¦ Watch it for a week.¦ Then close the case.¦ Tell Ines.¦ Tell Omar too.¦ Keep the empty log.",
    "Upgraded from v3.1.0 to v3.1.1 on 2 Dec 2026.¦ Rolled back to v3.1.0 on 3 Dec 2026.¦ Upgraded to v3.2.0 on 21 Dec 2026.¦ The rollback was caused by a full disk, not by the release.¦ Host 10.0.0.12 still runs v3.1.0.¦ Its upgrade is not planned.¦ See section 7.4.2 of the handbook.¦ The next window opens on 11 Jan 2027.",
    'She said "we will not sign."¦ The lawyer noted it (see page 4).¦ The deadline of 30 Nov 2026 has passed.¦ "Is there an extension?"¦ The answer was no.¦ The draft remains unsigned;¤ the copies were destroyed.¦ A new draft (without clause 9) is being written.¦ Nobody outside the office has seen the new draft so far.',
    # Decimal numbers, Unicode without spaces between sentences
    "The mixture needs 2.5 g of salt and 0.75 l of water, not more.¦ Stir for ten minutes at 21.5 degrees.¦ The first batch was too thin.¦ The second batch was not measured.¦ The third batch, made on 8 Nov 2026, was accepted.¦ Store it below 5 degrees;¤ do not freeze it.¦ The label must show the batch number and the date.",
    "The visitor from 東京 arrives on 6 Feb 2027.¦ Her name is written 山田 and not 山本.¦ The interpreter has not been booked.¦ Lunch is vegetarian;¤ no fish.¦ The tour starts at the façade and ends in the naïve art collection.¦ Photographs are not allowed in the last room.¦ The gift is wrapped and waits at the reception desk.",
)


def _edge_cases() -> list[tuple[str, frozenset[int], frozenset[int], str]]:
    """Each body, the true openings and ends in it as byte offsets, and one
    query for each of its sentences: the two longest words."""
    cases = []
    for marked in (
        *_MARKED,
        *("¦\n\n".join(_MARKED[i : i + 4]) for i in range(0, len(_MARKED), 4)),
    ):
        parts = re.split("[¦¤]", marked)
        body = "".join(parts)
        opens, ends, position = {0}, {len(body.encode())}, 0
        for part, following in itertools.pairwise(parts):
            position += len(part.encode())
            ends.add(position)
            gap = following[: len(following) - len(following.lstrip())]
            opens.add(position + len(gap.encode()))
        for part in parts:
            words = sorted(
                set(re.findall(r"[^\W\d_]{4,}", part)), key=lambda w: (-len(w), w)
            )
            if words:
                query = " ".join(words[:2])
                cases.append((body, frozenset(opens), frozenset(ends), query))
    return cases


def _settled(body: str, query: str, limit: int) -> tuple[int, int]:
    window = lexical.best_window(body, query, limit)
    return lexical.settle_window(body, query, *window)


def _json_size(body: str, start: int, end: int) -> int:
    text = body.encode()[start:end].decode()
    return len(memory._json({"end": end, "start": start, "text": text}))


def _check_settled(body: str, query: str, limit: int) -> tuple[int, int]:
    """What holds for every body: whole words, the matched tokens, the size."""
    encoded = body.encode()
    raw_start, raw_end = lexical.best_window(body, query, limit)
    start, end = lexical.settle_window(body, query, raw_start, raw_end)
    context = (body, query, limit)
    assert 0 <= start < end <= len(encoded) and start >= raw_start, context
    assert end - start <= raw_end - raw_start <= limit, context
    assert _json_size(body, start, end) <= _json_size(body, raw_start, raw_end), context
    raw = encoded[raw_start:raw_end].decode()
    text = encoded[start:end].decode()
    cues = lexical.tokens(query)
    assert lexical.tokens(text) & cues >= lexical.tokens(raw) & cues, context
    spans = [
        (len(body[: m.start()].encode()), len(body[: m.end()].encode()))
        for m in _SPAN.finditer(body)
    ]
    if any(b - a <= limit for a, b in spans):
        assert start in {a for a, _ in spans} and end in {b for _, b in spans}, context
    else:
        assert (start, end) == (raw_start, raw_end), context
    return start, end


def test_excerpt_edges_fall_between_sentences_far_more_often() -> None:
    def cut(pick: Callable[[str, str, int], tuple[int, int]]) -> tuple[int, int, int]:
        total = starts = ends = 0
        for body, opens, closes, query in _edge_cases():
            for limit in (256, 512):
                if len(body.encode()) <= limit:
                    continue
                start, end = pick(body, query, limit)
                total += 1
                starts += start not in opens
                ends += end not in closes
        return total, starts, ends

    # Excerpts, and how many start and end inside a sentence.
    assert cut(lexical.best_window) == (705, 322, 520)
    assert cut(_check_settled) == (705, 40, 80)


def test_settled_edges_never_cut_a_word_or_lose_a_match() -> None:
    vocabulary = (
        "crane", "Cranes.", "harbour;", "Ledger", "0.5.9", "東京。", "naïve!",
        "the", "(crane.)", "é" * 40 + ".", "x" * 120, "y" * 300, "Ünïcødé.",
        "-", "*", "25.", '"', "\x01\x02\x03", "\\", "Dr.", "a;", ")" * 90,
    )  # fmt: skip
    gaps = (" ", " ", "  ", "\n", "\n\n", "　", " " * 100)
    generator = random.Random(687)
    moved = 0
    for _ in range(4000):
        words = generator.sample(vocabulary, generator.randint(1, len(vocabulary)))
        body = generator.choice(("", "　", " " * 280)) + "".join(
            generator.choice(words) + generator.choice(gaps[: generator.randint(1, 7)])
            for _ in range(generator.randint(1, 160))
        )
        query = " ".join(generator.sample(vocabulary, generator.randint(0, 4)))
        limit = generator.choice((256, 257, 300, 512, 1024))
        window = lexical.best_window(body, query, limit)
        moved += _check_settled(body, query, limit) != window
    assert moved > 1000


def test_an_excerpt_opens_the_body_when_the_whole_match_fits_there() -> None:
    opening = "Status is open.  "
    body = opening + "Filler words pad lines. " * 8 + "The crane is not repaired. " * 40
    start, end = _settled(body, "crane repaired", 256)
    assert start == 0
    text = body.encode()[start:end].decode()
    assert text.startswith(opening) and text.endswith("The crane is not repaired.")
    # With no match, too; and leading whitespace is no word.
    assert _settled("  " + body, "zeppelin", 256)[0] == 2
    # A match too far in moves the start, to a sentence and not into one.
    far = opening + "Filler words pad lines. " * 20 + "The crane is not repaired. " * 40
    start, end = _settled(far, "crane repaired", 256)
    assert far.encode()[start:end].startswith(b"Filler words pad lines.")


@pytest.mark.parametrize(
    ("word", "gap", "following", "boundary"),
    [
        ("done.", " ", "The", True),
        ("2026.", " ", "(See", True),
        ('done."', " ", "Then", True),
        ("(done).", " ", "Then", True),
        ("v2.0.3.", " ", "It", True),
        ("Gut!", " ", "Dann", True),
        ("?", " ", "Non,", True),
        ("staging;", " ", "not", False),
        ("Lager;", " ", "Das", False),
        ("open", "\n\n", "next", True),
        ("open", "\n", "-", True),
        ("open", "\r\n", "##", True),
        ("open", "\n", "Haus", False),
        ("25.", " ", "Oktober", False),
        ("Dr.", " ", "Meier", False),
        ("(Nr.", " ", "A4)", False),
        ("z.", " ", "B.", False),
        ("e.g.", " ", "Rome", False),
        ("approx.", " ", "40", False),
        ("Sept.", " ", "2026", False),
        ("inkl.", " ", "der", False),
        ("Status:", " ", "Open", False),
        ("yes,", " ", "But", False),
        # Known limit: a longer abbreviation before a capital.
        ("Prof.", " ", "Lang", True),
    ],
)
def test_what_counts_as_a_boundary(
    word: str, gap: str, following: str, boundary: bool
) -> None:
    assert lexical._boundary_between(word, gap, following) is boundary


def test_the_sentence_of_the_match_is_completed_when_room_can_be_made() -> None:
    # The window ends on the match; the nearest boundary frees too little to
    # reach past the negation, a later one within the quarter does.
    body = (
        "Filler words pad lines. " * 40 + "The crane is not repaired. " + "Next. " * 60
    )
    start, end = _settled(body, "crane", 256)
    text = body[start:end]
    assert text.startswith("Filler words pad lines.")
    assert "The crane is not repaired." in text and text.endswith(".")
    # Whitespace of any kind before the first word is not a sentence.
    opened = "　Short one. " + "Filler words pad lines. " * 9 + "The crane is not here."
    assert _settled(opened, "crane", 256)[0] == len("　".encode())


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        # The words next to the window count, however wide the gap to them.
        (
            "prefix" + " " * 300 + "before words. The crane is repaired. "
            + "Filler words pad lines. " * 30,
            ("The crane is repaired.", "Filler words pad lines."),
        ),
        # Text after the sentence that costs more as JSON does not shorten it.
        (
            "Filler words pad lines. " * 40 + 'The crane is "not" repaired. '
            + "\\" * 11 + " Next. " * 60,
            ("Filler words pad lines.", 'The crane is "not" repaired.'),
        ),
        # A semicolon is no place to stop.
        (
            "Crane status is provisional; ask Jo. " + "X" * 300,
            ("Crane status is provisional;", "ask Jo."),
        ),
        (
            "Filler words pad lines. " * 6 + "The crane is approved for staging; "
            "not for production until the audit passes and " + "Y" * 300,
            ("Filler words pad lines.", "until the audit passes and"),
        ),
    ],
)  # fmt: skip
def test_edges_that_a_simpler_reading_gets_wrong(
    body: str, expected: tuple[str, str]
) -> None:
    start, end = _check_settled(body, "crane", 256)
    text = body.encode()[start:end].decode()
    assert text.startswith(expected[0]) and text.endswith(expected[1]), text


def test_an_empty_body_has_nothing_to_settle() -> None:
    assert lexical.settle_window(
        "", "crane", *lexical.best_window("", "crane", 256)
    ) == (
        0,
        0,
    )


def test_settling_reads_only_near_the_window(monkeypatch: pytest.MonkeyPatch) -> None:
    body = "Filler words pad lines. " * 2900 + "The crane is not repaired. Next one."
    window = lexical.best_window(body, "crane", 256)
    read: list[str] = []
    split = lexical._boundary_between

    def counted(word: str, gap: str, following: str) -> bool:
        read.append(word + gap)
        return split(word, gap, following)

    monkeypatch.setattr(lexical, "_boundary_between", counted)
    start, end = lexical.settle_window(body, "crane", *window)
    assert body[start:end].endswith("The crane is not repaired. Next one.")
    assert 0 < len("".join(read)) <= 256 * 5 // 4 + len("lines. ") * 2


def test_moved_edges_change_no_hit_order_count_or_audit(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(tmp_path)
    bodies = tuple(
        f"Lorry {n} waits. " + f'Row {n} says "no", waiting. ' * (9 + n)
        + f"Entry {n * 7919} of the harbour crane ledger is not closed. "
        + f"Bay{n} stays shut.\n\n" * 30
        for n in range(6)
    )  # fmt: skip
    _ingest_facts(tmp_path, bodies=(*bodies, *_SHORT))
    settle = lexical.settle_window

    def events() -> list[object]:
        rows = _rows(
            tmp_path,
            "SELECT canonical_event FROM audit_events ORDER BY chain_kind, sequence",
        )
        return [
            (event["affected_fact_ids"], event["outcome"])
            for event in (json.loads(cast(bytes, row[0])) for row in rows)
            if event["action_code"] == "memory-recall"
        ]

    moved = partial = 0
    for budget in (1, *range(700, 8000, 173), 65536):
        with monkeypatch.context() as patched:
            patched.setattr(lexical, "settle_window", lambda b, q, s, e: (s, e))
            before = _ok(_recall(tmp_path, budget=budget, max_hit_bytes=256))
        assert lexical.settle_window is settle
        after = _ok(_recall(tmp_path, budget=budget, max_hit_bytes=256))
        assert [
            replace(hit, excerpt=None) for hit in after.hits
        ] == [replace(hit, excerpt=None) for hit in before.hits]  # fmt: skip
        assert after.omitted == before.omitted
        assert after.budget_exhausted == before.budget_exhausted
        assert after.budget_consumed == sum(len(_bytes(hit)) for hit in after.hits)
        assert after.budget_consumed <= before.budget_consumed <= budget
        moved += after.hits != before.hits
        partial += 0 < after.omitted.budget_skipped < len(bodies)
        *_, first, second = events()
        assert first == second
        packet = json.loads(_bytes(after))
        validate_recall(packet, budget=budget, max_hit_bytes=256)
    assert moved > 20 and partial > 20


def _window_cost(size: int) -> float:
    query = " ".join(f"w{n:05d}" for n in range(size))
    body = (query + " ") * 2
    lexical.best_window(body, query, 256)  # Warm the query token cache.
    times = []
    for _ in range(3):
        began = time.process_time()
        lexical.best_window(body, query, 256)
        times.append(time.process_time() - began)
    return min(times)


def test_best_window_work_grows_linearly() -> None:
    """Body and distinct query tokens both grow fourfold. Linear work grows
    about four times; work in words times tokens, sixteen. The bound sits
    between them, far from either, so timing noise does not decide it."""
    small, large = _window_cost(1500), _window_cost(6000)
    assert large < 8 * max(small, 1e-4)


def _long(n: int) -> str:
    return f"The harbour crane ledger {n} lists every lift. " + (
        "Filler words pad it. " * 120
    )


def test_excerpts_deliver_more_hits_in_the_same_order(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    _ingest_facts(tmp_path, bodies=(*(_long(n) for n in range(4)), *_SHORT))
    ranked = [hit.fact.fact_id for hit in _ok(_recall(tmp_path, budget=65536)).hits]
    assert len(ranked) == 7
    budget = 6000
    whole = _ok(_recall(tmp_path, budget=budget))
    cut = _ok(_recall(tmp_path, budget=budget, max_hit_bytes=256))
    whole_ids = [hit.fact.fact_id for hit in whole.hits]
    cut_ids = [hit.fact.fact_id for hit in cut.hits]
    # Ranking is untouched: both are the full order with skips taken out.
    assert whole_ids == [identity for identity in ranked if identity in whole_ids]
    assert cut_ids == [identity for identity in ranked if identity in cut_ids]
    assert len(cut_ids) > len(whole_ids)
    assert cut.omitted.not_returned < whole.omitted.not_returned
    for hit in cut.hits:
        if len(hit.fact.body.encode()) > 256:
            _check_excerpt(hit, 256)
    assert cut.budget_consumed == sum(len(_bytes(hit)) for hit in cut.hits)
    assert cut.budget_consumed <= budget


def test_no_window_is_searched_for_a_hit_that_cannot_fit(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Skipping the search changes nothing: the same hits, bytes and omitted
    counts as when every oversized eligible body is searched."""
    _seed(tmp_path)
    _ingest_facts(tmp_path, bodies=(*(_long(n) for n in range(4)), *_SHORT))
    searched: list[str] = []
    search = lexical.best_window

    def counted(body: str, query: str, limit: int) -> tuple[int, int]:
        searched.append(body)
        return search(body, query, limit)

    monkeypatch.setattr(lexical, "best_window", counted)
    budgets = (1, 300, 700, 1200, 2000, 3000, 4500, 6000, 16384)
    shortcut = {}
    for budget in budgets:
        shortcut[budget] = _bytes(
            _ok(_recall(tmp_path, budget=budget, max_hit_bytes=256))
        )
        if budget == 1:
            assert searched == []
    # Room is what remains after earlier hits: with one excerpt admitted and
    # less than any excerpt's size left, no later body is searched, although
    # the whole budget would hold another.
    searched.clear()
    first = _ok(_recall(tmp_path, budget=16384, max_hit_bytes=256)).hits[0]
    assert first.excerpt is not None
    room = len(_bytes(first)) + 100
    searched.clear()
    tight = _ok(_recall(tmp_path, budget=room, max_hit_bytes=256))
    assert [hit.fact.fact_id for hit in tight.hits][0] == first.fact.fact_id
    assert len(searched) == 1
    assert memory._min_excerpt_size(first, cast(int, first.body_bytes)) < room
    with monkeypatch.context() as patched:
        patched.setattr(memory, "_min_excerpt_size", lambda *args: 0)
        patched.setattr(lexical, "shortest_window", lambda *args: 0)
        for budget in budgets:
            searched.clear()
            assert (
                _bytes(_ok(_recall(tmp_path, budget=budget, max_hit_bytes=256)))
                == shortcut[budget]
            ), budget
            assert len(searched) == 4, budget


def test_leftover_room_that_no_window_fits_searches_nothing(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Room for a record but not for its window: every body used to be
    searched, however many there were, and none fitted."""
    _seed(tmp_path)
    _ingest_facts(tmp_path, bodies=tuple(_long(n) for n in range(12)))
    searched: list[str] = []
    search = lexical.best_window

    def counted(body: str, query: str, limit: int) -> tuple[int, int]:
        searched.append(body)
        return search(body, query, limit)

    monkeypatch.setattr(lexical, "best_window", counted)
    full = _ok(_recall(tmp_path, budget=65536, max_hit_bytes=1024))
    first = full.hits[0]
    least = memory._min_excerpt_size(first, cast(int, first.body_bytes))
    searched.clear()
    result = _ok(_recall(tmp_path, budget=least + 300, max_hit_bytes=1024))
    assert result.hits == ()
    skipped = result.omitted.budget_skipped
    assert skipped == len(full.hits) > 1
    assert searched == []
    assert result.omitted.excerpt_skipped == 0


def _page_ids(path: Path) -> set[UUID]:
    pages = CairnMemoryPages(_memory(path), SnapshotStore())
    result = pages.recall_page(
        _agent_actor(),
        RecallPage(_SCOPE, _QUERY, budget=1_048_576, limit=100),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(result, RecallPageResult)
    return {hit.memory.fact.fact_id for hit in result.hits}


def test_the_search_bound_reports_what_it_leaves_out(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(tmp_path)
    _ingest_facts(
        tmp_path, bodies=(*(_long(n) for n in range(6)), "Harbour note alpha.")
    )
    budget = 65536
    full = _ok(_recall(tmp_path, budget=budget, max_hit_bytes=256))
    long_hits = [hit for hit in full.hits if hit.excerpt is not None]
    short = full.hits[-1]
    assert len(long_hits) >= 4 and short.excerpt is None
    # Exactly enough for all of them changes nothing; one byte less leaves
    # out the last.
    total = sum(cast(int, hit.body_bytes) for hit in long_hits)
    monkeypatch.setattr(memory, "MAX_EXCERPT_SEARCH_BYTES", total)
    assert _bytes(_ok(_recall(tmp_path, budget=budget, max_hit_bytes=256))) == _bytes(
        full
    )
    monkeypatch.setattr(memory, "MAX_EXCERPT_SEARCH_BYTES", total - 1)
    folded = full.omitted.not_returned
    result = _ok(_recall(tmp_path, budget=budget, max_hit_bytes=256))
    left_out = long_hits[-1]
    # The short hit ranked below it is still returned.
    assert result.hits == (*long_hits[:-1], short)
    assert result.omitted == replace(
        full.omitted,
        not_returned=folded + 1,
        excerpt_skipped=1,
        skipped_higher_ranked=True,
        best_skipped_score=left_out.relevance_score,
    )
    # The budget left nothing out, and says so; it counts the hits alone.
    assert not result.budget_exhausted
    for packet, count in ((full, None), (result, 1)):
        assert packet.budget_consumed == sum(len(_bytes(h)) for h in packet.hits)
        # On the wire the count is there only when something was left out.
        report = cast(dict[str, object], memory_value(packet.omitted))
        assert report.get("excerpt_skipped") == count
        assert ("excerpt_skipped" in report) == (count is not None)
    assert _bytes(_ok(_recall(tmp_path, budget=budget, max_hit_bytes=256))) == _bytes(
        result
    )
    # The advice holds: recall-page reaches it.
    assert left_out.fact.fact_id in _page_ids(tmp_path)
    # A recall without the cap never counts one. It is no remedy at the real
    # bound: the whole bodies ranked above fill the largest budget first.
    assert _ok(_recall(tmp_path, budget=budget)).omitted.excerpt_skipped == 0
    # Both counts at once, and the best score of either: nothing searched
    # leaves every long hit unknown, and the budget skips the short one.
    monkeypatch.setattr(memory, "MAX_EXCERPT_SEARCH_BYTES", 0)
    none = _ok(
        _recall(tmp_path, budget=len(_bytes(long_hits[0])) + 200, max_hit_bytes=256)
    )
    assert none.omitted.excerpt_skipped == len(long_hits)
    assert none.omitted.best_skipped_score == long_hits[0].relevance_score
    # A hit that cannot fit is a budget skip, bound reached or not.
    tight = _ok(_recall(tmp_path, budget=1, max_hit_bytes=256))
    assert tight.omitted.excerpt_skipped == 0
    assert tight.omitted.budget_skipped == len(full.hits)
    assert tight.budget_exhausted


def test_the_search_bound_covers_every_predecessor_and_maximum_bodies(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A predecessor is not counted in omitted, so none may be left out here.
    leading = HISTORY_PREDECESSOR_HITS * (1 + MAX_FACT_SUPERSEDES)
    assert leading * BODY_MAX_BYTES <= MAX_EXCERPT_SEARCH_BYTES
    fitting = MAX_EXCERPT_SEARCH_BYTES // BODY_MAX_BYTES
    _seed(tmp_path)
    for start in range(0, fitting + 3, 10):
        _ingest_facts(
            tmp_path,
            bodies=tuple(
                # Words of their own, so none folds into another.
                (f"crane {n} " + " ".join(f"w{n}x{k}" for k in range(9000)))[
                    :BODY_MAX_BYTES
                ]
                for n in range(start, min(start + 10, fitting + 3))
            ),
        )
    searched: list[int] = []
    search = lexical.best_window

    def counted(body: str, query: str, limit: int) -> tuple[int, int]:
        searched.append(len(body.encode()))
        return search(body, query, limit)

    monkeypatch.setattr(lexical, "best_window", counted)
    result = _ok(_recall(tmp_path, budget=1_048_576, max_hit_bytes=256))
    assert searched == [BODY_MAX_BYTES] * fitting
    assert len(result.hits) == fitting
    assert result.omitted == RecallOmitted(
        3, 0, False, best_skipped_score=result.omitted.best_skipped_score,
        excerpt_skipped=3,
    )  # fmt: skip
    best = result.omitted.best_skipped_score
    assert best is not None and best <= result.hits[-1].relevance_score


def test_omitted_counts_a_skipped_higher_ranked_fact(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _store(tmp_path)
    sizes = _sizes(tmp_path)
    budget = sum(sizes[body] for body in _SHORT)
    full = _ok(_recall(tmp_path))
    assert full.hits[0].fact.body == _LONG
    result = _ok(_recall(tmp_path, budget=budget))
    assert {hit.fact.body for hit in result.hits} == set(_SHORT)
    assert result.budget_exhausted
    # The skipped fact shows the score it has when returned, above the hits.
    best = full.hits[0].relevance_score
    assert result.omitted == RecallOmitted(1, 1, True, best_skipped_score=best)
    assert best > min(hit.relevance_score for hit in result.hits)


def test_omitted_counts_a_skipped_lowest_ranked_fact(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _store(tmp_path)
    full = _ok(_recall(tmp_path))
    ranked = [hit.fact.body for hit in full.hits]
    assert ranked[0] == _LONG and len(ranked) == 4
    budget = sum(len(_bytes(hit)) for hit in full.hits[:3])
    result = _ok(_recall(tmp_path, budget=budget))
    assert [hit.fact.body for hit in result.hits] == ranked[:3]
    # The best omitted score is the next candidate's, and no higher than
    # the last returned hit's.
    best = full.hits[3].relevance_score
    assert result.omitted == RecallOmitted(1, 1, False, best_skipped_score=best)
    assert best <= result.hits[-1].relevance_score


def test_omitted_is_zero_when_everything_eligible_fits(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _store(tmp_path)
    result = _ok(_recall(tmp_path))
    # The unrelated fact is not eligible with relevant_only and is not counted.
    assert len(result.hits) == 4
    assert result.omitted == RecallOmitted(0, 0, False)
    tight = _ok(_recall(tmp_path, budget=1))
    assert tight.hits == ()
    # Nothing returned: the best skip is the first-ranked fact.
    assert tight.omitted == RecallOmitted(
        4, 4, False, best_skipped_score=result.hits[0].relevance_score
    )


def test_response_is_byte_identical_with_and_without_hidden_facts(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """Facts the caller may not read change nothing it receives, omitted
    counts and best_skipped_score included: above its clearance, in a
    sibling or child scope, or recorded after its now. Among them are facts
    that would rank above every readable one and not fit the budget."""
    _store(tmp_path)
    _seed_outsider(tmp_path)
    _insert_grant(
        tmp_path,
        grant_id=uuid4(),
        principal_id=_OUTSIDER_ID,
        segments=(),
        read_clearance=Classification.INTERNAL,
        operations=frozenset({GrantOperation.RETRIEVE}),
    )
    sizes = _sizes(tmp_path)
    budget = sum(sizes[body] for body in _SHORT)

    def read() -> tuple[bytes, bytes]:
        return (
            _bytes(_ok(_recall(tmp_path, budget=budget, actor=_outsider_actor()))),
            _bytes(
                _ok(
                    _recall(
                        tmp_path,
                        budget=budget,
                        max_hit_bytes=256,
                        actor=_outsider_actor(),
                    )
                )
            ),
        )

    before = read()
    first = _ok(_recall(tmp_path, budget=budget, actor=_outsider_actor()))
    # A skip below 1, so a hidden fact's higher score could not hide behind
    # the ceiling: the outsider's three best fit and its fourth is skipped.
    full = _ok(_recall(tmp_path, actor=_outsider_actor()))
    low_budget = sum(len(_bytes(hit)) for hit in full.hits[:3])
    low = _ok(_recall(tmp_path, budget=low_budget, actor=_outsider_actor()))
    assert low.omitted.best_skipped_score == full.hits[3].relevance_score < 1
    assert first.omitted.best_skipped_score is not None
    assert first.omitted == RecallOmitted(
        1, 1, True, best_skipped_score=first.omitted.best_skipped_score
    )

    hidden = ("Harbour crane ledger hidden.", _LONG + " hidden", "harbour hidden")
    _ingest_facts(tmp_path, bodies=hidden, classification=Classification.RESTRICTED)
    _ingest_facts(tmp_path, bodies=hidden, scope=Scope(_REALM, (_SIBLING_JOB,)))
    _ingest_facts(tmp_path, bodies=hidden, scope=Scope(_REALM, (_JOB, _TASK)))
    _ingest_facts(tmp_path, bodies=hidden, now=_NOW + timedelta(hours=1))
    # The agent, cleared for restricted, does see the restricted ones: each
    # is a hit or, as a near duplicate by the same writer, folded into one
    # (counted in not_returned; nothing is skipped for budget here).
    agent = _ok(_recall(tmp_path))
    assert agent.omitted.budget_skipped == 0
    # Folded facts are not budget skips and give no score.
    assert agent.omitted.best_skipped_score is None
    assert len(agent.hits) + agent.omitted.not_returned == 4 + len(hidden)

    assert read() == before
    after = _ok(_recall(tmp_path, budget=budget, actor=_outsider_actor()))
    assert after.omitted == first.omitted
    low_after = _ok(_recall(tmp_path, budget=low_budget, actor=_outsider_actor()))
    assert low_after.omitted == low.omitted


def test_audit_names_a_fact_returned_as_an_excerpt(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _store(tmp_path)
    result = _ok(_recall(tmp_path, max_hit_bytes=256))
    excerpted = {hit.fact.fact_id for hit in result.hits if hit.excerpt is not None}
    assert len(excerpted) == 1
    events = [
        json.loads(cast(bytes, row[0]))
        for row in _rows(
            tmp_path,
            "SELECT canonical_event FROM audit_events ORDER BY chain_kind, sequence",
        )
    ]
    (event,) = [
        e
        for e in events
        if e["action_code"] == "memory-recall" and e["outcome"] == "allow"
    ]
    affected = set(event["affected_fact_ids"])
    assert {str(identity) for identity in excerpted} <= affected
    assert affected == {str(hit.fact.fact_id) for hit in result.hits}
