import string
import tomllib
from importlib.resources import files

LANGS = ("en", "pl", "ru")
LOCALES: dict[str, dict[str, str]] = {
    lang: tomllib.loads(files("badminton_bot").joinpath(f"locales/{lang}.toml").read_text("utf-8"))
    for lang in LANGS
}


def t(key: str, lang: str, **fmt) -> str:
    text = LOCALES.get(lang, {}).get(key) or LOCALES["en"][key]
    return text.format(**fmt) if fmt else text


def lang_of(user) -> str:
    """The Telegram user's language if we have it, else English."""
    code = ((user and user.language_code) or "en")[:2]
    return code if code in LANGS else "en"


def placeholders(text: str) -> set[str]:
    return {field for _, field, _, _ in string.Formatter().parse(text) if field}
