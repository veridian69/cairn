"""The fold of the Attic's search text (slice 5, design note 5, decision 6;
design note 3, decision 8): exactly four steps, and nothing else."""

import unicodedata

import pytest

from cairn.evidence.fts_fold import _CHUNK, fold


def _four_steps(text: str) -> str:
    """The rule as written, with no shortcut."""
    decomposed = unicodedata.normalize("NFD", text.replace("\x00", " "))
    kept = "".join(c for c in decomposed if unicodedata.combining(c) == 0)
    return unicodedata.normalize("NFC", kept)


@pytest.mark.parametrize(
    ("text", "folded"),
    [
        pytest.param("before\x00after", "before after", id="nul-is-a-space"),
        pytest.param("cafe\N{COMBINING ACUTE ACCENT}", "cafe", id="combining-acute"),
        pytest.param(
            "caf\N{LATIN SMALL LETTER E WITH ACUTE}", "cafe", id="precomposed"
        ),
        pytest.param("\N{ANGSTROM SIGN}", "A", id="angstrom-sign"),
        pytest.param(
            "\N{HEBREW LETTER SHIN}\N{HEBREW POINT SHIN DOT}\N{HEBREW POINT QAMATS}",
            "\N{HEBREW LETTER SHIN}",
            id="hebrew-points",
        ),
        pytest.param(
            "\N{GREEK SMALL LETTER ALPHA}\N{COMBINING GREEK YPOGEGRAMMENI}",
            "\N{GREEK SMALL LETTER ALPHA}",
            id="ypogegrammeni",
        ),
        pytest.param(
            "\N{HANGUL SYLLABLE HAN}\N{HANGUL SYLLABLE GUG}",
            "\N{HANGUL SYLLABLE HAN}\N{HANGUL SYLLABLE GUG}",
            id="hangul-recomposed",
        ),
        pytest.param(
            "\N{LATIN SMALL LIGATURE FI} \N{VULGAR FRACTION ONE HALF}",
            "\N{LATIN SMALL LIGATURE FI} \N{VULGAR FRACTION ONE HALF}",
            id="compatibility-kept",
        ),
        pytest.param("a-b_c,d", "a-b_c,d", id="no-word-splitting"),
        pytest.param(
            "\N{REPLACEMENT CHARACTER}", "\N{REPLACEMENT CHARACTER}", id="replacement"
        ),
        pytest.param("", "", id="empty"),
    ],
)
def test_the_fold(text: str, folded: str) -> None:
    assert fold(text) == folded == _four_steps(text)


def test_the_ascii_path_is_the_rule() -> None:
    text = "".join(chr(code) for code in range(128)) * 3
    assert fold(text) == _four_steps(text)
    assert "\x00" not in fold(text)


def test_the_search_text_of_a_payload() -> None:
    """The decode boundary, then the fold: invalid bytes become U+FFFD."""
    payload = b"before\x00after cafe\xcc\x81 \xff"
    assert fold(payload.decode("utf-8", errors="replace")) == (
        "before after cafe \N{REPLACEMENT CHARACTER}"
    )


def _across(boundary: int, piece: str) -> str:
    """``piece`` placed so that it straddles the slice boundary at
    ``boundary`` code points."""
    return "x" * (boundary - len(piece) // 2) + piece


@pytest.mark.parametrize(
    "piece",
    [
        pytest.param("e" + "\N{COMBINING ACUTE ACCENT}" * 9, id="combining-run"),
        pytest.param(
            "\N{COMBINING DOT BELOW}\N{COMBINING ACUTE ACCENT}" * 5, id="marks-alone"
        ),
        pytest.param(
            "\N{TIBETAN LETTER KA}\N{TIBETAN VOWEL SIGN II}" * 4,
            id="class-zero-decomposing-to-marks",
        ),
        pytest.param(
            "\N{HANGUL CHOSEONG KIYEOK}\N{HANGUL JUNGSEONG A}" * 3,
            id="hangul-jamo-split",
        ),
        pytest.param(
            "caf\N{LATIN SMALL LETTER E WITH ACUTE} \N{HANGUL SYLLABLE HAN}"
            "\N{HEBREW LETTER SHIN}\N{HEBREW POINT SHIN DOT} "
            "\N{GREEK SMALL LETTER ALPHA WITH PSILI AND OXIA}"
            "\N{DEVANAGARI LETTER KA}\N{DEVANAGARI SIGN VIRAMA}"
            "\N{ARABIC LETTER BEH}\N{ARABIC FATHA}",
            id="several-scripts",
        ),
    ],
)
@pytest.mark.parametrize("shift", [-1, 0, 1])
def test_slice_boundaries_do_not_change_the_fold(piece: str, shift: int) -> None:
    for boundary in (_CHUNK, 2 * _CHUNK):
        text = _across(boundary + shift, piece) + piece
        assert fold(text) == _four_steps(text)


def test_nfd_sees_one_slice_at_a_time_and_nfc_runs_once_last(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Some supported CPython releases (3.14.5) reorder a long run of
    combining marks of mixed classes in quadratic time: NFD is only ever
    given one slice, and NFC is called once, last, on what is left."""
    calls: list[tuple[str, int]] = []
    normalize = unicodedata.normalize

    def recorded(form: str, text: str) -> str:
        calls.append((form, len(text)))
        return normalize(form, text)  # type: ignore[arg-type]

    monkeypatch.setattr(unicodedata, "normalize", recorded)
    marks = "\N{COMBINING ACUTE ACCENT}\N{COMBINING GRAVE ACCENT BELOW}"
    text = "e" + marks * (5 * _CHUNK)  # 10 slices and one code point
    assert fold(text) == "e"
    assert [form for form, _ in calls] == ["NFD"] * 11 + ["NFC"]
    assert max(length for form, length in calls if form == "NFD") == _CHUNK
