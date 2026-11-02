from pathlib import Path

import pytest

from badminton_bot.rag import chunk, extract
from badminton_bot.rag.chunk import MAX_CHARS, MIN_CHARS
from badminton_bot.rag.extract import Line

FIXTURES = Path(__file__).parent / "fixtures"


def _rules():
    return extract.lines("rules_sample.md", (FIXTURES / "rules_sample.md").read_bytes())


def L(*texts):
    return [Line(None, t) for t in texts]


def test_signals_counts_headings_numbered_tables():
    s = chunk.signals(_rules())
    assert s["headings"] >= 3
    assert s["numbered"] >= 5
    assert s["tables"] == 3
    assert (
        chunk.signals(L("9. Service", "9.1 Correct", "9.1.3 Deep", "1 Setup", "2. Play"))[
            "numbered"
        ]
        == 4  # "1 Setup": no dotted clause number
    )


def test_wrapped_line_starting_with_a_number_is_not_a_clause():
    lines = L("9.1 The server stands within", "2 m from the net and serves.", "10. Faults")
    assert chunk.heading_boundaries(lines) == [
        (0, "9.1 The server stands within", 2),
        (2, "10. Faults", 1),
    ]


def test_pack_keeps_chapters_apart_and_labels_with_the_shared_ancestor():
    big = "x" * 1500
    secs = [
        chunk.Section("Laws", L("# Laws")),
        chunk.Section("Laws > 9. Service", L("9. Service")),
        chunk.Section("Laws > 9. Service > 9.1 Correct", L("9.1 Correct", big)),
        chunk.Section("Laws > 10. Faults", L("10. Faults", big)),
        chunk.Section("Laws > 10. Faults > 10.1 Tail", L("10.1 Tail")),
    ]
    out = chunk.pack(secs)
    assert [(s.path, [x.text for x in s.lines]) for s in out] == [
        ("Laws", ["# Laws", "9. Service", "9.1 Correct", big]),
        ("Laws > 10. Faults", ["10. Faults", big, "10.1 Tail"]),  # too big to join 9: own label
    ]


def test_pack_groups_one_line_items_under_their_chapter():
    # Vocabulary: "5.30. You used your communication device." used to sit alone in a ~200-char
    # chunk labelled "6. End of Game/Match".
    items = [f"5.{i}. “Phrase number {i}.”" for i in range(1, 31)]
    secs = [chunk.Section("5. Explanations", L("5. Explanations"))]
    secs += [chunk.Section(f"5. Explanations > {t}", L(t)) for t in items]
    secs += [
        chunk.Section("6. End", L("6. End")),
        chunk.Section("6. End > 6.1. Game won", L("6.1. Game won")),
    ]
    out = chunk.pack(secs)
    assert [s.path for s in out] == ["5. Explanations", "6. End"]
    assert out[0].lines[-1].text == items[-1]


def test_pack_leaves_big_siblings_with_their_own_paths():
    big = "x" * 1500
    secs = [chunk.Section("9. S > 9.1 A", L(big)), chunk.Section("9. S > 9.2 B", L(big))]
    assert [s.path for s in chunk.pack(secs)] == ["9. S > 9.1 A", "9. S > 9.2 B"]


def test_pack_tiny_preamble_joins_the_first_section_big_one_stays():
    body = "x" * MIN_CHARS
    tiny = [chunk.Section("", L("intro")), chunk.Section("1. X", L("1. X", body))]
    assert [s.path for s in chunk.pack(tiny)] == ["1. X"]
    big = [chunk.Section("", L(body)), chunk.Section("1. X", L("1. X", body))]
    assert [s.path for s in chunk.pack(big)] == ["", "1. X"]


def test_oversize_paragraph_sentences_rejoin_with_spaces():
    para = " ".join(f"Sentence {i} " + "word " * 40 + "end." for i in range(20))
    pieces = chunk.split(para)
    assert len(pieces) > 1 and all("\n" not in p for p in pieces)


def test_heading_boundaries_levels_from_dots():
    lines = L("9. Service", "9.1 Correct service", "9.1.3 Deep", "plain", "# Top", "### Third")
    assert chunk.heading_boundaries(lines) == [
        (0, "9. Service", 1),
        (1, "9.1 Correct service", 2),
        (2, "9.1.3 Deep", 3),
        (4, "Top", 1),
        (5, "Third", 3),
    ]


def test_sections_build_paths():
    lines = L("a", "b", "c", "d", "e")
    bounds = [(0, "Laws", 1), (1, "9. Service", 2), (2, "9.1 Correct service", 3), (4, "10. X", 2)]
    paths = [s.path for s in chunk.sections(lines, bounds)]
    assert paths == [
        "Laws",
        "Laws > 9. Service",
        "Laws > 9. Service > 9.1 Correct service",
        "Laws > 10. X",
    ]


def test_text_before_first_heading_is_own_section():
    secs = chunk.sections(L("intro", "# H", "body"), [(1, "H", 1)])
    assert [(s.path, [x.text for x in s.lines]) for s in secs] == [
        ("", ["intro"]),
        ("H", ["# H", "body"]),
    ]


def test_split_respects_min_and_max():
    text = "\n\n".join(f"Sentence number {i} is here. " * 30 for i in range(12))
    text += "\n\n" + "x" * 2500 + " tail."  # one oversized unbreakable-ish paragraph
    pieces = chunk.split(text)
    assert len(pieces) > 2
    for p in pieces[:-1]:
        assert MIN_CHARS <= len(p) <= MAX_CHARS
    assert len(pieces[-1]) <= MAX_CHARS


def test_semantic_cuts_at_topic_change():
    a = [f"Topic A sentence {i} " + "alpha " * 15 + "." for i in range(3)]
    b = [f"Topic B sentence {i} " + "beta " * 15 + "." for i in range(3)]
    emb = [[1.0, 0.0]] * 3 + [[0.0, 1.0]] * 3
    out = chunk.semantic(a + b, emb)
    assert len(out) == 2
    assert "Topic A sentence 2" in out[0]
    assert out[1].startswith("Topic B sentence 0")


def test_semantic_never_exceeds_max_chars():
    sents = ["word " * 60 + "." for _ in range(40)]
    out = chunk.semantic(sents, [[1.0, 0.0]] * 40)
    assert len(out) > 1
    assert all(len(p) <= MAX_CHARS for p in out)
    assert "".join(out).count("word") == 40 * 60


def test_lines_rejects_unknown_suffix():
    with pytest.raises(ValueError, match="unsupported file type"):
        extract.lines("a.xlsx", b"")


def test_lines_md_keeps_text():
    assert [x.text for x in extract.lines("a.md", "one\ntwo ąę".encode())] == ["one", "two ąę"]


def test_lines_docx_headings_and_tables():
    import io

    from docx import Document

    d = Document()
    d.add_heading("Laws", level=1)
    d.add_paragraph("Body text.")
    t = d.add_table(rows=1, cols=2)
    t.rows[0].cells[0].text, t.rows[0].cells[1].text = "a", "b"
    buf = io.BytesIO()
    d.save(buf)
    assert [x.text for x in extract.lines("a.docx", buf.getvalue())] == [
        "# Laws",
        "Body text.",
        "| a | b |",
    ]


def test_lead_in_line_starts_the_section_it_introduces():
    lines = L(
        "Either:",
        "1. one game; or",
        "2. best of five.",
        "In case of 2 above, apply:",
        "",
        "7. SCORING",
        "7.1 five games",
    )
    secs = chunk.sections(lines, [(1, "1. one game", 1), (2, "2. best", 1), (5, "7. SCORING", 1)])
    assert [(s.path, [x.text for x in s.lines]) for s in secs] == [
        ("1. one game", ["Either:", "1. one game; or"]),
        ("2. best", ["2. best of five."]),
        ("7. SCORING", ["In case of 2 above, apply:", "", "7. SCORING", "7.1 five games"]),
    ]
