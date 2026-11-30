from badminton_bot.rag.retrieve import Hit, rank, recall_summary


def hit(name, section):
    return Hit(1, 1, name, name, section, None, "t", 0.5)


def test_rank_matches_document_and_section_prefix():
    hits = [
        hit("a.md", "X"),
        hit("rules.md", "Laws > 8"),
        hit("rules.md", "Laws > 9. Service > 9.1"),
    ]
    assert rank(hits, "rules.md", "Laws > 9. Service") == 3


def test_rank_document_is_a_name_stem():
    hits = [hit("Laws - V2.pdf", "Laws > 9. Service")]
    assert rank(hits, "Laws", "Laws > 9") == 1
    assert rank(hits, "Vocabulary", "Laws > 9") is None


def test_rank_none_when_absent():
    assert rank([hit("a.md", None), hit("rules.md", None)], "rules.md", "Laws") is None


def test_recall_summary():
    assert recall_summary([1, 2, None, None]) == (0.5, 0.375)
