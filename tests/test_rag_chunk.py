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


def test_tiny_sections_merge_into_the_next_keeping_its_path():
    body = "x" * MIN_CHARS
    secs = [
        chunk.Section("Laws", L("# Laws")),
        chunk.Section("Laws > 9. Service", L("9. Service")),
        chunk.Section("Laws > 9. Service > 9.1 Correct", L("9.1 Correct", body)),
        chunk.Section("Laws > 10. Faults", L("10. Faults", body)),
        chunk.Section("Laws > 10. Faults > 10.1 Tail", L("10.1 Tail")),
    ]
    out = chunk.merge_small(secs)
    assert [(s.path, [x.text for x in s.lines]) for s in out] == [
        ("Laws > 9. Service > 9.1 Correct", ["# Laws", "9. Service", "9.1 Correct", body]),
        ("Laws > 10. Faults", ["10. Faults", body, "10.1 Tail"]),  # a tiny tail joins the previous
    ]


def test_tiny_trailing_subsection_does_not_relabel_the_next_section():
    body = "x" * MIN_CHARS
    secs = [
        chunk.Section("Laws > Service", L("## Service", body)),
        chunk.Section("Laws > Service > Let", L("### Let")),
        chunk.Section("Laws > Faults", L("## Faults", body)),
    ]
    assert [s.path for s in chunk.merge_small(secs)] == ["Laws > Service", "Laws > Faults"]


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
