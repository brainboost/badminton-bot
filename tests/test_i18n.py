from badminton_bot.i18n import LANGS, LOCALES, placeholders, t


def test_all_languages_have_same_keys():
    for lang in LANGS:
        assert LOCALES[lang].keys() == LOCALES["en"].keys(), lang


def test_all_languages_have_same_placeholders():
    for key, en_text in LOCALES["en"].items():
        for lang in LANGS:
            assert placeholders(LOCALES[lang][key]) == placeholders(en_text), (lang, key)


def test_format_and_fallback():
    assert "Anna" in t("start", "pl", name="Anna")
    assert t("help", "de") == t("help", "en")


def test_texts_use_real_newlines():
    for lang in LANGS:
        for key, text in LOCALES[lang].items():
            assert "\\n" not in text, (lang, key)
