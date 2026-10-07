# Platform Core (Sub-project 1) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A Telegram bot on AWS Lambda that serves `/start /help /show /register /unreg` from a cached Błonia Sport schedule, lets users connect TwojTenis through their own browser, and can replace the n8n bot by re-pointing the webhook.

**Architecture:** Telegram → webhook Lambda (Function URL, secret check) → SQS FIFO (per-chat order) → worker Lambda (routes commands, replies via aiogram). An EventBridge schedule runs a refresh Lambda that pulls the public TwojTenis schedule into Neon Postgres. DynamoDB holds short-lived state: update dedup, pending button choices, pending logins and ≤24 h TwojTenis tokens.

**Tech Stack:** Python 3.13 (Lambda) / 3.14 (local), uv, aiogram 3 (client only), psycopg 3 (async), boto3, httpx, `twojtenis_mcp` (git dependency), AWS CDK (Python), pytest + pytest-asyncio + moto, ruff.

**Spec:** `docs/superpowers/specs/2026-10-06-platform-core-design.md`. TwojTenis auth evidence: `docs/superpowers/research/2026-10-07-twojtenis-auth0.md`.

## Global Constraints

- Code must run on Python 3.13 (Lambda runtime `python3.13`); ruff `target-version = "py313"`. Local dev uses 3.14.
- AWS region `eu-central-1`, single stage `prod`, one bot. Everything must stay in AWS always-free + free third-party tiers.
- All dates and times in Europe/Warsaw (`zoneinfo.ZoneInfo("Europe/Warsaw")`); `tzdata` is a runtime dependency (Windows has no system tz database).
- All SQL is parametrised (`%(name)s` / `%s`). Never interpolate user input into SQL.
- Telegram messages use `parse_mode=HTML`; every user-supplied value inserted into a message goes through `html.escape`.
- User-facing text only via `i18n.t(key, lang, **fmt)`; languages `en`, `pl`, `ru`, fallback `en`; real newlines in TOML.
- No TwojTenis password or long-lived credential is stored anywhere. Tokens live only in DynamoDB with TTL = token expiry.
- TwojTenis constants: club `958662f0-0bd2-4fdc-8bef-bb2d69761adb` (Błonia Sport); catalog API `https://app-twojtenis-api-p-weu.azurewebsites.net`; Auth0 domain `twojtenis.eu.auth0.com`, client_id `86BsGMVf8imqTkuKVkxeW2FalNALsO4y`, audience `https://api.twojetenis.pl` (the extra `e` is real), redirect_uri `https://app.twojtenis.pl`, scope `openid profile email offline_access`.
- SSM parameters (SecureString) under `/badminton-bot/`: `bot_token`, `webhook_secret`, `database_url`.
- Every commit message ends with the line `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>` (shown once here, omitted from the commit commands below for brevity).

## Review Focus

1. **Pasted login URL in real-world shapes:** with or without `/` before `?`, with surrounding text, or just the bare code. Expected: all connect the account. A wrong `state` must not.
2. **Group chats:** many users share one `chat.id`. Expected: each user gets their own `users` row (no UNIQUE violation), and the bot stays silent on non-command chatter.
3. **Stale or foreign buttons:** a second tap on a date-choice button, or a tap by another group member. Expected: "expired" reply, no crash; the owner's button still works after a foreign tap.
4. **`/show` for a date outside the cache** (past, or more than a week ahead). Expected: the "no data" message, not an error.
5. **Redelivery and partial failure:** the same update delivered twice → exactly one reply. A DB outage before the dedup mark → the update is retried, not lost.

---

## File Structure

```
pyproject.toml                    deps, ruff, pytest config
cdk.json                          CDK app entry
migrations/001_init.sql           Postgres schema
scripts/db_init.py                apply the migration
scripts/build_lambda.py           build build/lambda (Linux wheels, no boto3)
scripts/set_webhook.py            point Telegram at the Function URL
scripts/migrate_from_n8n.py       LAN n8n Postgres → Neon
infra/__init__.py, app.py, stack.py   CDK stack
src/badminton_bot/
  __init__.py
  i18n.py, locales/{en,pl,ru}.toml
  dates.py                        parse /show dates, Warsaw "today"
  config.py                       env + SSM, cached per container
  state.py                        DynamoDB: dedup, pending, login, token
  db.py                           Neon access (users, schedule)
  twojtenis.py                    schedule fetcher, Auth0 PKCE link + code exchange
  schedule.py                     API response → rows, refresh loop
  context.py                      Ctx, Reply
  commands/__init__.py            COMMANDS registry
  commands/basic.py               /start /help
  commands/show.py                /show + date-choice callback
  commands/register.py            /register, login completion, /unreg
  router.py                       update → command / callback / text
  telegram.py                     send, split, keyboard, typing loop
  handlers.py                     Lambda entry points
tests/
  conftest.py, fakes.py, fixtures/schedule_blonia_2026-10-08.json (exists)
  test_i18n.py test_dates.py test_config.py test_state.py test_db.py
  test_schedule.py test_twojtenis.py test_basic.py test_router.py test_show.py
  test_register.py test_telegram.py test_handlers.py test_infra.py test_migrate.py
.github/workflows/ci.yml, deploy.yml
docs/deploy.md                    one-time setup + cutover runbook
```

---

### Task 1: Tooling, dependencies, i18n

**Files:**
- Modify: `pyproject.toml`, `src/badminton_bot/__init__.py`, `CLAUDE.md` (Commands section)
- Create: `src/badminton_bot/i18n.py`, `src/badminton_bot/locales/en.toml`, `pl.toml`, `ru.toml`
- Test: `tests/test_i18n.py`

**Interfaces:**
- Produces: `i18n.t(key: str, lang: str, **fmt) -> str`; `i18n.LANGS = ("en", "pl", "ru")`; `i18n.LOCALES: dict[str, dict[str, str]]`; `i18n.placeholders(text: str) -> set[str]`.
- Locale keys (all three files): `start{name}`, `help`, `unknown_command`, `free_text_hint`, `generic_error`, `expired`, `show_title{date}`, `show_legend`, `show_bot_bookings`, `show_updated{time}`, `show_empty{date}`, `show_ambiguous`, `show_bad_date{arg}`, `register_link{url}`, `register_ok{expires}`, `register_failed`, `unreg_ok`.

- [ ] **Step 1: Add dependencies**

```bash
uv add aiogram boto3 httpx "psycopg[binary]" tzdata "twojtenis-mcp @ git+https://github.com/brainboost/mcp_twojtenis_pl@1bbea0a3e32621ccbc981824d2276ce9aa3d9f59"
uv add --dev pytest pytest-asyncio ruff "moto[dynamodb,sqs,ssm]" aws-cdk-lib constructs
```

- [ ] **Step 2: Configure the project**

In `pyproject.toml`, set `description = "Telegram bot for the Błonia Sport badminton group"`, delete the `[project.scripts]` table, and append:

```toml
[tool.ruff]
line-length = 100
target-version = "py313"

[tool.ruff.lint]
select = ["E", "F", "W", "I", "B", "UP"]

[tool.pytest.ini_options]
asyncio_mode = "auto"
asyncio_default_fixture_loop_scope = "function"
pythonpath = ["."]
markers = [
    "integration: needs TEST_DATABASE_URL (a disposable Postgres, e.g. a Neon branch)",
    "live: calls the real TwojTenis API",
]
addopts = "-m 'not integration and not live'"
```

Replace `src/badminton_bot/__init__.py` with:

```python
"""Telegram bot for the Błonia Sport badminton group."""
```

In `CLAUDE.md`, replace the line `uv run badminton-bot         # entry point -> badminton_bot:main` with nothing (delete it), and replace the paragraph starting `No lint/test tooling configured yet.` with:

```markdown
uv run pytest                          # unit tests
uv run pytest tests/test_dates.py::test_parse -v
uv run pytest -m integration           # needs TEST_DATABASE_URL (disposable Postgres)
uv run pytest -m live                  # hits the real TwojTenis API
uv run ruff check && uv run ruff format --check
uv run scripts/build_lambda.py         # build/lambda for CDK
npx aws-cdk@2 deploy -c alarm_email=<email>   # see docs/deploy.md
```

- [ ] **Step 3: Write the failing test**

`tests/test_i18n.py`:

```python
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
```

- [ ] **Step 4: Run test to verify it fails**

Run: `uv run pytest tests/test_i18n.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'badminton_bot.i18n'`

- [ ] **Step 5: Implement i18n and locales**

`src/badminton_bot/i18n.py`:

```python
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


def placeholders(text: str) -> set[str]:
    return {field for _, field, _, _ in string.Formatter().parse(text) if field}
```

`src/badminton_bot/locales/en.toml`:

```toml
start = """🏸 Hi, {name}!
I help our badminton group at Błonia Sport (Kraków): court availability now, bookings soon.
Send /help to see what I can do."""
help = """<b>Commands</b>
/show [date] — court availability (today, tomorrow, Friday, 25.10, 2026-10-25)
/register — connect your TwojTenis account (needed for bookings)
/unreg — disconnect TwojTenis and delete the stored token
/help — this message"""
unknown_command = "🤷 Unknown command. Send /help for the list."
free_text_hint = "I only understand commands for now. Send /help for the list."
generic_error = "⚠️ Something went wrong. Please try again in a minute."
expired = "⌛ This button has expired. Please run the command again."
show_title = "<b>🏸 Courts · {date}</b>"
show_legend = "✅ free  🏸 bot booking  ❌ taken"
show_bot_bookings = "<b>📋 Bot bookings:</b>"
show_updated = "<i>Updated {time}</i>"
show_empty = "📭 No schedule data for {date}. I keep a week ahead."
show_ambiguous = "📅 Which date do you mean?"
show_bad_date = "🤔 I can't read the date \"{arg}\". Try: today, tomorrow, Friday, 25.10 or 2026-10-25."
register_link = """🔐 <b>Connect TwojTenis</b>
1. Open <a href="{url}">this login link</a> and log in to TwojTenis (if you are already logged in, it opens TwojTenis right away).
2. You land on the TwojTenis home page. Copy its address (in Telegram's browser: ⋮ → Copy link).
3. Paste it here within 15 minutes.

<i>Privacy: I store only a TwojTenis access token, for at most 24 hours, and use it only to manage your court bookings. No password is stored. /unreg deletes it.</i>"""
register_ok = "✅ TwojTenis connected until {expires}. After that, run /register again."
register_failed = "❌ Couldn't connect TwojTenis. The link may have expired or been used already. Run /register for a new one."
unreg_ok = "🗑 Your TwojTenis token was deleted."
```

`src/badminton_bot/locales/pl.toml`:

```toml
start = """🏸 Cześć, {name}!
Pomagam naszej grupie badmintonowej na Błonia Sport (Kraków): dostępność kortów już teraz, rezerwacje wkrótce.
Wyślij /help, aby zobaczyć, co potrafię."""
help = """<b>Komendy</b>
/show [data] — dostępność kortów (dziś, jutro, piątek, 25.10, 2026-10-25)
/register — połącz konto TwojTenis (potrzebne do rezerwacji)
/unreg — odłącz TwojTenis i usuń zapisany token
/help — ta wiadomość"""
unknown_command = "🤷 Nieznana komenda. Wyślij /help, aby zobaczyć listę."
free_text_hint = "Na razie rozumiem tylko komendy. Wyślij /help, aby zobaczyć listę."
generic_error = "⚠️ Coś poszło nie tak. Spróbuj ponownie za minutę."
expired = "⌛ Ten przycisk wygasł. Uruchom komendę ponownie."
show_title = "<b>🏸 Korty · {date}</b>"
show_legend = "✅ wolny  🏸 rezerwacja bota  ❌ zajęty"
show_bot_bookings = "<b>📋 Rezerwacje bota:</b>"
show_updated = "<i>Aktualizacja {time}</i>"
show_empty = "📭 Brak danych grafiku na {date}. Trzymam tydzień do przodu."
show_ambiguous = "📅 Którą datę masz na myśli?"
show_bad_date = "🤔 Nie rozumiem daty \"{arg}\". Spróbuj: dziś, jutro, piątek, 25.10 lub 2026-10-25."
register_link = """🔐 <b>Połącz TwojTenis</b>
1. Otwórz <a href="{url}">ten link logowania</a> i zaloguj się do TwojTenis (jeśli już jesteś zalogowany, od razu otworzy się TwojTenis).
2. Trafisz na stronę główną TwojTenis. Skopiuj jej adres (w przeglądarce Telegrama: ⋮ → Kopiuj link).
3. Wklej go tutaj w ciągu 15 minut.

<i>Prywatność: przechowuję tylko token dostępu TwojTenis, maksymalnie 24 godziny, i używam go wyłącznie do zarządzania Twoimi rezerwacjami kortów. Hasło nie jest przechowywane. /unreg go usuwa.</i>"""
register_ok = "✅ TwojTenis połączony do {expires}. Potem uruchom ponownie /register."
register_failed = "❌ Nie udało się połączyć TwojTenis. Link mógł wygasnąć lub zostać już użyty. Uruchom /register, aby dostać nowy."
unreg_ok = "🗑 Twój token TwojTenis został usunięty."
```

`src/badminton_bot/locales/ru.toml`:

```toml
start = """🏸 Привет, {name}!
Я помогаю нашей бадминтонной группе в Błonia Sport (Краков): свободные корты уже сейчас, бронирование скоро.
Отправь /help, чтобы узнать, что я умею."""
help = """<b>Команды</b>
/show [дата] — свободные корты (сегодня, завтра, пятница, 25.10, 2026-10-25)
/register — подключить аккаунт TwojTenis (нужно для бронирования)
/unreg — отключить TwojTenis и удалить сохранённый токен
/help — это сообщение"""
unknown_command = "🤷 Неизвестная команда. Отправь /help, чтобы увидеть список."
free_text_hint = "Пока я понимаю только команды. Отправь /help, чтобы увидеть список."
generic_error = "⚠️ Что-то пошло не так. Попробуй ещё раз через минуту."
expired = "⌛ Срок действия кнопки истёк. Запусти команду ещё раз."
show_title = "<b>🏸 Корты · {date}</b>"
show_legend = "✅ свободно  🏸 бронь бота  ❌ занято"
show_bot_bookings = "<b>📋 Брони бота:</b>"
show_updated = "<i>Обновлено {time}</i>"
show_empty = "📭 Нет данных расписания на {date}. Я храню неделю вперёд."
show_ambiguous = "📅 Какую дату ты имеешь в виду?"
show_bad_date = "🤔 Не могу разобрать дату «{arg}». Попробуй: сегодня, завтра, пятница, 25.10 или 2026-10-25."
register_link = """🔐 <b>Подключение TwojTenis</b>
1. Открой <a href="{url}">эту ссылку для входа</a> и войди в TwojTenis (если ты уже вошёл, TwojTenis откроется сразу).
2. Ты попадёшь на главную страницу TwojTenis. Скопируй её адрес (в браузере Telegram: ⋮ → Копировать ссылку).
3. Вставь его сюда в течение 15 минут.

<i>Конфиденциальность: я храню только токен доступа TwojTenis, не дольше 24 часов, и использую его только для управления твоими бронированиями кортов. Пароль не хранится. /unreg удаляет токен.</i>"""
register_ok = "✅ TwojTenis подключён до {expires}. После этого снова запусти /register."
register_failed = "❌ Не удалось подключить TwojTenis. Ссылка могла истечь или уже была использована. Запусти /register, чтобы получить новую."
unreg_ok = "🗑 Твой токен TwojTenis удалён."
```

- [ ] **Step 6: Run tests and lint**

Run: `uv run pytest tests/test_i18n.py -v && uv run ruff check && uv run ruff format --check`
Expected: 4 passed; ruff clean (run `uv run ruff format` first if needed).

- [ ] **Step 7: Commit**

```bash
git add pyproject.toml uv.lock src/badminton_bot CLAUDE.md tests/test_i18n.py
git commit -m "Add tooling, dependencies and EN/PL/RU locales"
```

---

### Task 2: Date parsing

**Files:**
- Create: `src/badminton_bot/dates.py`
- Test: `tests/test_dates.py`

**Interfaces:**
- Produces: `dates.WARSAW: ZoneInfo`; `dates.today(now: datetime | None = None) -> date` (Warsaw date of `now`, default current time); `dates.parse(arg: str, today: date) -> list[date]` — `[]` unreadable, `[d]` resolved, `[d1, d2]` ambiguous DD.MM vs MM.DD (n8n behaviour, DD.MM first).

- [ ] **Step 1: Write the failing test**

`tests/test_dates.py`:

```python
from datetime import UTC, date, datetime

import pytest

from badminton_bot.dates import parse, today

WED = date(2026, 10, 7)  # a Wednesday


@pytest.mark.parametrize(
    ("arg", "expected"),
    [
        ("", [WED]),
        ("today", [WED]),
        ("Dziś", [WED]),
        ("сегодня", [WED]),
        ("jutro", [date(2026, 10, 8)]),
        ("tomorrow", [date(2026, 10, 8)]),
        ("послезавтра", [date(2026, 10, 9)]),
        ("friday", [date(2026, 10, 9)]),
        ("Piątek", [date(2026, 10, 9)]),
        ("środa", [WED]),
        ("пн", [date(2026, 10, 12)]),
        ("2026-10-25", [date(2026, 10, 25)]),
        ("25.10", [date(2026, 10, 25)]),
        ("10/25", [date(2026, 10, 25)]),
        ("5.5", [date(2026, 5, 5)]),
        ("05.10", [date(2026, 10, 5), date(2026, 5, 10)]),
        ("25.10.27", [date(2027, 10, 25)]),
        ("25-10-2027", [date(2027, 10, 25)]),
        ("31.02", []),
        ("2026-02-30", []),
        ("xyz", []),
        ("1.2.3.4", []),
    ],
)
def test_parse(arg, expected):
    assert parse(arg, WED) == expected


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (datetime(2026, 10, 7, 22, 30, tzinfo=UTC), date(2026, 10, 8)),  # 00:30 CEST
        (datetime(2026, 1, 10, 23, 30, tzinfo=UTC), date(2026, 1, 11)),  # 00:30 CET
        (datetime(2026, 1, 10, 22, 30, tzinfo=UTC), date(2026, 1, 10)),  # 23:30 CET
    ],
)
def test_today_is_warsaw_date(now, expected):
    assert today(now) == expected
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_dates.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'badminton_bot.dates'`

- [ ] **Step 3: Implement**

`src/badminton_bot/dates.py`:

```python
import re
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

WARSAW = ZoneInfo("Europe/Warsaw")

_OFFSETS = {
    **dict.fromkeys(("today", "dziś", "dzis", "dzisiaj", "сегодня"), 0),
    **dict.fromkeys(("tomorrow", "jutro", "завтра"), 1),
    **dict.fromkeys(("pojutrze", "послезавтра"), 2),
}
_WEEKDAYS = [  # Monday first
    {"monday", "mon", "poniedziałek", "poniedzialek", "pon", "понедельник", "пн"},
    {"tuesday", "tue", "wtorek", "wt", "вторник", "вт"},
    {"wednesday", "wed", "środa", "sroda", "śr", "sr", "среда", "ср"},
    {"thursday", "thu", "czwartek", "czw", "четверг", "чт"},
    {"friday", "fri", "piątek", "piatek", "pt", "пятница", "пт"},
    {"saturday", "sat", "sobota", "sob", "суббота", "сб"},
    {"sunday", "sun", "niedziela", "nd", "ndz", "воскресенье", "вс"},
]
_ISO = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})")
_NUM = re.compile(r"(\d{1,2})[./-](\d{1,2})(?:[./-](\d{4}|\d{2}))?")


def today(now: datetime | None = None) -> date:
    return (now or datetime.now(UTC)).astimezone(WARSAW).date()


def _date(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None


def parse(arg: str, today: date) -> list[date]:
    s = arg.strip().lower()
    if not s:
        return [today]
    if s in _OFFSETS:
        return [today + timedelta(days=_OFFSETS[s])]
    for weekday, names in enumerate(_WEEKDAYS):
        if s in names:
            return [today + timedelta(days=(weekday - today.weekday()) % 7)]
    if m := _ISO.fullmatch(s):
        d = _date(*map(int, m.groups()))
        return [d] if d else []
    if not (m := _NUM.fullmatch(s)):
        return []
    a, b, c = m.groups()
    year = today.year if c is None else int(c) + (2000 if len(c) == 2 else 0)
    candidates = [_date(year, int(b), int(a)), _date(year, int(a), int(b))]  # DD.MM, MM.DD
    return [d for d in dict.fromkeys(candidates) if d]
```

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/test_dates.py -v`
Expected: all passed

- [ ] **Step 5: Commit**

```bash
git add src/badminton_bot/dates.py tests/test_dates.py
git commit -m "Add Warsaw date parsing for /show"
```

---

### Task 3: Config and DynamoDB state

**Files:**
- Create: `src/badminton_bot/config.py`, `src/badminton_bot/state.py`, `tests/conftest.py`
- Test: `tests/test_config.py`, `tests/test_state.py`

**Interfaces:**
- Produces: `config.Config(bot_token, webhook_secret, database_url, table_name, queue_url)` (frozen dataclass, all `str`); `config.load() -> Config` (cached; reads `SSM_PREFIX`, `TABLE_NAME`, `QUEUE_URL` env).
- Produces: `state.State(table)` with:
  - `first_seen(update_id: int) -> bool`
  - `add_pending(*, user_id: int, chat_id: int, command: str, payload: dict) -> str` (returns pending id, 32 hex chars)
  - `take_pending(pending_id: str, user_id: int) -> dict | None` (single use; `None` if missing, expired or other user; returned dict has `payload` decoded)
  - `put_login(user_id: int, *, verifier: str, state: str) -> None`, `get_login(user_id: int) -> dict | None`, `delete_login(user_id: int) -> None`
  - `put_token(user_id: int, access_token: str, expires_at: int) -> None`, `get_token(user_id: int) -> str | None`, `delete_token(user_id: int) -> None`
- Produces test fixtures in `tests/conftest.py`: `aws_env` (autouse), `table`, `state`.

- [ ] **Step 1: Create shared fixtures**

`tests/conftest.py`:

```python
import boto3
import pytest
from moto import mock_aws

from badminton_bot.state import State


@pytest.fixture(autouse=True)
def aws_env(monkeypatch):
    for key, value in {
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
        "AWS_SESSION_TOKEN": "testing",
        "AWS_DEFAULT_REGION": "eu-central-1",
    }.items():
        monkeypatch.setenv(key, value)


@pytest.fixture
def table():
    with mock_aws():
        yield boto3.resource("dynamodb").create_table(
            TableName="bot-state",
            KeySchema=[
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )


@pytest.fixture
def state(table):
    return State(table)
```

- [ ] **Step 2: Write the failing tests**

`tests/test_state.py`:

```python
import time


def test_first_seen_once(state):
    assert state.first_seen(1) is True
    assert state.first_seen(1) is False
    assert state.first_seen(2) is True


def test_pending_is_single_use(state):
    pid = state.add_pending(user_id=7, chat_id=-100, command="show", payload={"dates": ["2026-10-05"]})
    item = state.take_pending(pid, 7)
    assert item["command"] == "show"
    assert item["payload"] == {"dates": ["2026-10-05"]}
    assert state.take_pending(pid, 7) is None


def test_pending_rejects_other_user_and_keeps_item(state):
    pid = state.add_pending(user_id=7, chat_id=-100, command="show", payload={})
    assert state.take_pending(pid, 8) is None
    assert state.take_pending(pid, 7) is not None


def test_pending_missing_or_expired(state, table):
    assert state.take_pending("nope", 7) is None
    table.put_item(Item={"pk": "conf#old", "sk": "-", "user_id": 7, "payload": "{}",
                         "command": "show", "expires_at": int(time.time()) - 1})
    assert state.take_pending("old", 7) is None


def test_token_roundtrip_and_expiry(state, table):
    assert state.get_token(7) is None
    state.put_token(7, "jwt", int(time.time()) + 60)
    assert state.get_token(7) == "jwt"
    state.delete_token(7)
    assert state.get_token(7) is None
    table.put_item(Item={"pk": "tt#8", "sk": "-", "access_token": "old",
                         "expires_at": int(time.time()) - 1})
    assert state.get_token(8) is None


def test_login_roundtrip(state):
    state.put_login(7, verifier="v", state="s")
    login = state.get_login(7)
    assert (login["verifier"], login["state"]) == ("v", "s")
    state.delete_login(7)
    assert state.get_login(7) is None
```

`tests/test_config.py`:

```python
import boto3
from moto import mock_aws

from badminton_bot import config


def test_load_reads_ssm_and_env(monkeypatch):
    monkeypatch.setenv("SSM_PREFIX", "/badminton-bot")
    monkeypatch.setenv("TABLE_NAME", "tbl")
    monkeypatch.setenv("QUEUE_URL", "https://sqs/q.fifo")
    with mock_aws():
        ssm = boto3.client("ssm")
        for name, value in [("bot_token", "123:abc"), ("webhook_secret", "s3cret"),
                            ("database_url", "postgresql://x")]:
            ssm.put_parameter(Name=f"/badminton-bot/{name}", Value=value, Type="SecureString")
        config.load.cache_clear()
        cfg = config.load()
    config.load.cache_clear()
    assert cfg == config.Config("123:abc", "s3cret", "postgresql://x", "tbl", "https://sqs/q.fifo")
```

- [ ] **Step 3: Run tests to verify they fail**

Run: `uv run pytest tests/test_state.py tests/test_config.py -v`
Expected: FAIL with `ModuleNotFoundError` for `badminton_bot.state` / `badminton_bot.config`

- [ ] **Step 4: Implement**

`src/badminton_bot/config.py`:

```python
import os
from dataclasses import dataclass
from functools import cache

import boto3

_SECRETS = ("bot_token", "webhook_secret", "database_url")


@dataclass(frozen=True)
class Config:
    bot_token: str
    webhook_secret: str
    database_url: str
    table_name: str
    queue_url: str


@cache
def load() -> Config:
    prefix = os.environ["SSM_PREFIX"]
    resp = boto3.client("ssm").get_parameters(
        Names=[f"{prefix}/{name}" for name in _SECRETS], WithDecryption=True
    )
    values = {p["Name"].rsplit("/", 1)[1]: p["Value"] for p in resp["Parameters"]}
    if missing := set(_SECRETS) - values.keys():
        raise KeyError(f"missing SSM parameters: {sorted(missing)}")
    return Config(
        **{name: values[name] for name in _SECRETS},
        table_name=os.environ.get("TABLE_NAME", ""),
        queue_url=os.environ.get("QUEUE_URL", ""),
    )
```

`src/badminton_bot/state.py`:

```python
import json
import time
import uuid

from boto3.dynamodb.conditions import Attr

DEDUP_TTL = 24 * 3600
PENDING_TTL = 15 * 60


class State:
    """Short-lived bot state in one DynamoDB table (pk/sk, TTL attribute expires_at)."""

    def __init__(self, table):
        self.table = table
        self._conflict = table.meta.client.exceptions.ConditionalCheckFailedException

    def _key(self, pk: str) -> dict:
        return {"pk": pk, "sk": "-"}

    def _put(self, pk: str, expires_at: int, **attrs) -> None:
        self.table.put_item(Item={**self._key(pk), "expires_at": expires_at, **attrs})

    def _get(self, pk: str) -> dict | None:
        # TTL deletion is lazy (up to ~48 h), so check expiry on read.
        item = self.table.get_item(Key=self._key(pk)).get("Item")
        return item if item and item["expires_at"] > time.time() else None

    def _delete(self, pk: str) -> None:
        self.table.delete_item(Key=self._key(pk))

    def first_seen(self, update_id: int) -> bool:
        try:
            self.table.put_item(
                Item={**self._key(f"upd#{update_id}"), "expires_at": int(time.time()) + DEDUP_TTL},
                ConditionExpression="attribute_not_exists(pk)",
            )
        except self._conflict:
            return False
        return True

    def add_pending(self, *, user_id: int, chat_id: int, command: str, payload: dict) -> str:
        pending_id = uuid.uuid4().hex
        self._put(f"conf#{pending_id}", int(time.time()) + PENDING_TTL, user_id=user_id,
                  chat_id=chat_id, command=command, payload=json.dumps(payload))
        return pending_id

    def take_pending(self, pending_id: str, user_id: int) -> dict | None:
        try:
            old = self.table.delete_item(
                Key=self._key(f"conf#{pending_id}"),
                ConditionExpression=Attr("user_id").eq(user_id),
                ReturnValues="ALL_OLD",
            ).get("Attributes")
        except self._conflict:  # missing item or another user's button
            return None
        if not old or old["expires_at"] <= time.time():
            return None
        return {**old, "payload": json.loads(old["payload"])}

    def put_login(self, user_id: int, *, verifier: str, state: str) -> None:
        self._put(f"login#{user_id}", int(time.time()) + PENDING_TTL, verifier=verifier, state=state)

    def get_login(self, user_id: int) -> dict | None:
        return self._get(f"login#{user_id}")

    def delete_login(self, user_id: int) -> None:
        self._delete(f"login#{user_id}")

    def put_token(self, user_id: int, access_token: str, expires_at: int) -> None:
        self._put(f"tt#{user_id}", expires_at, access_token=access_token)

    def get_token(self, user_id: int) -> str | None:
        item = self._get(f"tt#{user_id}")
        return item["access_token"] if item else None

    def delete_token(self, user_id: int) -> None:
        self._delete(f"tt#{user_id}")
```

- [ ] **Step 5: Run tests to verify they pass**

Run: `uv run pytest tests/test_state.py tests/test_config.py -v`
Expected: all passed

- [ ] **Step 6: Commit**

```bash
git add src/badminton_bot/config.py src/badminton_bot/state.py tests/conftest.py tests/test_state.py tests/test_config.py
git commit -m "Add SSM config and DynamoDB state (dedup, pending, login, token)"
```

---

### Task 4: Postgres schema, Db access, schedule transform

The schedule transform lives here because the DB tests need real rows. `to_rows` is pure and gets its own unit test.

**Files:**
- Create: `migrations/001_init.sql`, `scripts/db_init.py`, `src/badminton_bot/db.py`, `src/badminton_bot/schedule.py` (only `to_rows` in this task)
- Modify: `tests/conftest.py` (add `schedule_response` fixture)
- Test: `tests/test_schedule.py` (`to_rows` part), `tests/test_db.py` (integration)

**Interfaces:**
- Produces: `db.Db(conn)` with `classmethod async connect(url: str) -> Db`, `async close()`, `async upsert_user(*, id: int, chat_id: int | None, user_name: str | None, full_name: str, lang: str) -> dict` (returns the row; `lang` only applies on insert; `chat_id=None` keeps the existing value), `async schedule_for(club_id: str, day: date, sport: str = "badminton") -> list[dict]` (keys `court, time_slot, is_available, updated, bot_user_id, bot_user_name, bot_username`), `async upsert_schedule(rows: list[dict]) -> None`, `async delete_past_schedule(today: date) -> None`.
- Produces: `schedule.to_rows(resp: dict) -> list[dict]` (keys `club_id, sport, date, court, location_id, time_slot, is_available`; `date` is `date`, `time_slot` is `time`).

- [ ] **Step 1: Add the fixture loader to conftest**

Append to `tests/conftest.py`:

```python
import json
from pathlib import Path

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def schedule_response():
    return json.loads((FIXTURES / "schedule_blonia_2026-10-08.json").read_text("utf-8"))
```

(Move the two new imports to the top of the file with the others.)

- [ ] **Step 2: Write the failing unit test**

`tests/test_schedule.py`:

```python
from datetime import date, time

from badminton_bot.schedule import to_rows

CLUB = "958662f0-0bd2-4fdc-8bef-bb2d69761adb"


def test_to_rows_flattens_every_court_and_slot(schedule_response):
    rows = to_rows(schedule_response)
    assert len(rows) == 14 * 32
    first = rows[0]
    assert first == {
        "club_id": CLUB, "sport": "badminton", "date": date(2026, 10, 8), "court": "Badminton 1",
        "location_id": "8b23bc3b-14c4-4855-ac8d-a5db4f0d6c4b", "time_slot": time(7, 0),
        "is_available": False,
    }
    badminton = [r for r in rows if r["sport"] == "badminton"]
    assert {r["court"] for r in badminton} == {f"Badminton {n}" for n in range(1, 5)}
    assert sum(r["is_available"] for r in badminton) == 16 + 18 + 12 + 16
```

- [ ] **Step 3: Run it to verify it fails**

Run: `uv run pytest tests/test_schedule.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'badminton_bot.schedule'`

- [ ] **Step 4: Implement to_rows**

`src/badminton_bot/schedule.py`:

```python
from datetime import date, time


def to_rows(resp: dict) -> list[dict]:
    """twojtenis_mcp get_club_schedule response → club_schedules rows."""
    data = resp["data"]
    day = date.fromisoformat(data["date"])
    return [
        {
            "club_id": data["club_id"],
            "sport": court["sport"],
            "date": day,
            "court": court["location_name"],
            "location_id": court["location_id"],
            "time_slot": time.fromisoformat(slot["start"]),
            "is_available": slot["available"],
        }
        for court in data["availability"]
        for slot in court["slots"]
    ]
```

Run: `uv run pytest tests/test_schedule.py -v` → PASS

- [ ] **Step 5: Write the schema**

`migrations/001_init.sql`:

```sql
CREATE TABLE IF NOT EXISTS users (
    id         BIGINT PRIMARY KEY,           -- Telegram user id
    chat_id    BIGINT UNIQUE,                -- private chat id; NULL until the user writes privately
    user_name  TEXT,
    full_name  TEXT,
    phone      TEXT,                         -- future BLIK settlements
    lang       TEXT NOT NULL DEFAULT 'en',
    created    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS club_schedules (
    club_id      TEXT NOT NULL,
    sport        TEXT,
    date         DATE NOT NULL,
    court        TEXT NOT NULL,                -- location_name, e.g. 'Badminton 1'
    location_id  TEXT NOT NULL,
    time_slot    TIME NOT NULL,
    is_available BOOLEAN NOT NULL,
    updated      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (club_id, date, location_id, time_slot)
);

CREATE TABLE IF NOT EXISTS reservations (
    id             BIGSERIAL PRIMARY KEY,
    reservation_id TEXT NOT NULL UNIQUE,       -- TwojTenis booking id
    user_id        BIGINT NOT NULL REFERENCES users(id),
    club_id        TEXT NOT NULL,
    sport          TEXT NOT NULL DEFAULT 'badminton',
    location_id    TEXT,
    date           DATE NOT NULL,
    time_start     TIME NOT NULL,
    time_end       TIME NOT NULL,
    court          TEXT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'active',
    created        TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated        TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS reservations_date_idx ON reservations (date);

CREATE TABLE IF NOT EXISTS match_registrations (
    id             BIGSERIAL PRIMARY KEY,
    reservation_id BIGINT NOT NULL REFERENCES reservations(id) ON DELETE CASCADE,
    player_id      BIGINT NOT NULL REFERENCES users(id),
    status         TEXT NOT NULL DEFAULT 'confirmed' CHECK (status IN ('confirmed', 'cancelled')),
    registered_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (reservation_id, player_id)
);
```

`scripts/db_init.py`:

```python
"""Apply migrations/001_init.sql.

Usage: uv run scripts/db_init.py DATABASE_URL   (use Neon's direct, non-pooled URL for DDL)
"""

import sys
from pathlib import Path

import psycopg

SQL = Path(__file__).resolve().parent.parent / "migrations" / "001_init.sql"

with psycopg.connect(sys.argv[1], autocommit=True) as conn:
    conn.execute(SQL.read_text("utf-8"))
print("schema applied")
```

- [ ] **Step 6: Write the failing integration tests**

`tests/test_db.py`:

```python
import os
import uuid
from datetime import date, time
from pathlib import Path

import psycopg
import pytest
from psycopg.rows import dict_row

from badminton_bot.db import Db
from badminton_bot.schedule import to_rows

pytestmark = pytest.mark.integration
CLUB = "958662f0-0bd2-4fdc-8bef-bb2d69761adb"
DAY = date(2026, 10, 8)


@pytest.fixture
async def db():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL not set")
    schema = f"test_{uuid.uuid4().hex[:8]}"
    conn = await psycopg.AsyncConnection.connect(
        url, autocommit=True, row_factory=dict_row, prepare_threshold=None
    )
    await conn.execute(f"CREATE SCHEMA {schema}")
    await conn.execute(f"SET search_path TO {schema}")
    await conn.execute(Path("migrations/001_init.sql").read_text("utf-8"))
    yield Db(conn)
    await conn.execute(f"DROP SCHEMA {schema} CASCADE")
    await conn.close()


async def test_upsert_user_keeps_lang_and_chat_id(db):
    row = await db.upsert_user(id=1, chat_id=1, user_name="anna", full_name="Anna", lang="pl")
    assert row["lang"] == "pl"
    row = await db.upsert_user(id=1, chat_id=None, user_name="anna2", full_name="Anna K", lang="en")
    assert (row["lang"], row["chat_id"], row["user_name"]) == ("pl", 1, "anna2")


async def test_group_members_do_not_collide(db):
    await db.upsert_user(id=1, chat_id=None, user_name="a", full_name="A", lang="en")
    await db.upsert_user(id=2, chat_id=None, user_name="b", full_name="B", lang="en")
    row = await db.upsert_user(id=2, chat_id=2, user_name="b", full_name="B", lang="en")
    assert row["chat_id"] == 2


async def test_schedule_upsert_is_idempotent_and_marks_bot_bookings(db, schedule_response):
    rows = to_rows(schedule_response)
    await db.upsert_schedule(rows)
    await db.upsert_schedule(rows)
    await db.upsert_user(id=5, chat_id=5, user_name="ola", full_name="Ola", lang="pl")
    await db.conn.execute(
        "INSERT INTO reservations (reservation_id, user_id, club_id, date, time_start, time_end, court)"
        " VALUES ('r1', 5, %s, %s, '18:00', '19:30', 'Badminton 2')",
        (CLUB, DAY),
    )
    result = await db.schedule_for(CLUB, DAY)
    assert len(result) == 4 * 32
    booked = {(r["court"], r["time_slot"]) for r in result if r["bot_user_id"]}
    assert booked == {("Badminton 2", time(18, 0)), ("Badminton 2", time(18, 30)),
                      ("Badminton 2", time(19, 0))}
    assert next(r for r in result if r["bot_user_id"])["bot_user_name"] == "Ola"


async def test_delete_past_schedule(db, schedule_response):
    await db.upsert_schedule(to_rows(schedule_response))
    await db.delete_past_schedule(date(2026, 10, 9))
    assert await db.schedule_for(CLUB, DAY) == []
```

- [ ] **Step 7: Implement Db**

`src/badminton_bot/db.py`:

```python
from datetime import date

from psycopg import AsyncConnection
from psycopg.rows import dict_row

_UPSERT_USER = """
INSERT INTO users (id, chat_id, user_name, full_name, lang)
VALUES (%(id)s, %(chat_id)s, %(user_name)s, %(full_name)s, %(lang)s)
ON CONFLICT (id) DO UPDATE SET
    chat_id = COALESCE(EXCLUDED.chat_id, users.chat_id),
    user_name = EXCLUDED.user_name,
    full_name = EXCLUDED.full_name,
    updated = now()
RETURNING *
"""

_SCHEDULE_FOR = """
SELECT cs.court, cs.time_slot, cs.is_available, cs.updated,
       r.user_id AS bot_user_id, u.full_name AS bot_user_name, u.user_name AS bot_username
FROM club_schedules cs
LEFT JOIN reservations r
       ON r.club_id = cs.club_id AND r.date = cs.date AND r.court = cs.court
      AND cs.time_slot >= r.time_start AND cs.time_slot < r.time_end
      AND r.status <> 'cancelled'
LEFT JOIN users u ON u.id = r.user_id
WHERE cs.club_id = %(club_id)s AND cs.date = %(day)s AND cs.sport = %(sport)s
ORDER BY cs.time_slot, cs.court
"""

_UPSERT_SLOT = """
INSERT INTO club_schedules (club_id, sport, date, court, location_id, time_slot, is_available)
VALUES (%(club_id)s, %(sport)s, %(date)s, %(court)s, %(location_id)s, %(time_slot)s, %(is_available)s)
ON CONFLICT (club_id, date, location_id, time_slot) DO UPDATE SET
    sport = EXCLUDED.sport, court = EXCLUDED.court,
    is_available = EXCLUDED.is_available, updated = now()
"""


class Db:
    def __init__(self, conn: AsyncConnection):
        self.conn = conn

    @classmethod
    async def connect(cls, url: str) -> "Db":
        # prepare_threshold=None: Neon's pooled endpoint is PgBouncer in transaction mode.
        conn = await AsyncConnection.connect(
            url, autocommit=True, row_factory=dict_row, prepare_threshold=None
        )
        return cls(conn)

    async def close(self) -> None:
        await self.conn.close()

    async def upsert_user(self, *, id: int, chat_id: int | None, user_name: str | None,
                          full_name: str, lang: str) -> dict:
        cur = await self.conn.execute(_UPSERT_USER, {"id": id, "chat_id": chat_id,
                                                     "user_name": user_name,
                                                     "full_name": full_name, "lang": lang})
        return await cur.fetchone()

    async def schedule_for(self, club_id: str, day: date, sport: str = "badminton") -> list[dict]:
        cur = await self.conn.execute(_SCHEDULE_FOR, {"club_id": club_id, "day": day, "sport": sport})
        return await cur.fetchall()

    async def upsert_schedule(self, rows: list[dict]) -> None:
        if rows:
            async with self.conn.cursor() as cur:
                await cur.executemany(_UPSERT_SLOT, rows)

    async def delete_past_schedule(self, today: date) -> None:
        await self.conn.execute("DELETE FROM club_schedules WHERE date < %s", (today,))
```

- [ ] **Step 8: Run unit tests; run integration tests if a database is available**

Run: `uv run pytest -v` → all unit tests pass; `tests/test_db.py` is deselected.
If `TEST_DATABASE_URL` is set (a Neon branch's **direct** URL, or any disposable Postgres 16): `uv run pytest -m integration -v` → 4 passed. If not available yet, note it in the task report; Task 13 runs it once Neon exists.

- [ ] **Step 9: Commit**

```bash
git add migrations scripts/db_init.py src/badminton_bot/db.py src/badminton_bot/schedule.py tests/conftest.py tests/test_schedule.py tests/test_db.py
git commit -m "Add Postgres schema, Db access and schedule row transform"
```

---

### Task 5: Schedule refresh and TwojTenis fetcher

**Files:**
- Create: `src/badminton_bot/twojtenis.py` (schedule part)
- Modify: `src/badminton_bot/schedule.py` (add `refresh`)
- Test: `tests/test_schedule.py` (append), `tests/test_twojtenis.py` (live test)

**Interfaces:**
- Consumes: `Db.upsert_schedule`, `Db.delete_past_schedule` (Task 4), `schedule.to_rows`.
- Produces: `twojtenis.CLUB_ID: str`; `twojtenis.schedule_fetcher() -> Callable[[date], Awaitable[dict]]`; `schedule.refresh(db, fetch, today: date, *, days: int = 8, pause: float = 3.0) -> int` (rows written).

- [ ] **Step 1: Write the failing tests**

Append to `tests/test_schedule.py` (move the new imports to the top of the file; ruff rejects mid-file imports):

```python
from datetime import timedelta

from badminton_bot.schedule import refresh


class RecordingDb:
    def __init__(self):
        self.upserts, self.deleted_before = [], None

    async def upsert_schedule(self, rows):
        self.upserts.append(rows)

    async def delete_past_schedule(self, today):
        self.deleted_before = today


async def test_refresh_fetches_today_plus_seven_days(schedule_response):
    db, asked = RecordingDb(), []

    async def fetch(day):
        asked.append(day)
        return schedule_response

    today = date(2026, 10, 8)
    written = await refresh(db, fetch, today, pause=0)
    assert asked == [today + timedelta(days=i) for i in range(8)]
    assert written == 8 * 14 * 32
    assert len(db.upserts) == 8
    assert db.deleted_before == today
```

`tests/test_twojtenis.py`:

```python
from datetime import date, timedelta

import pytest

from badminton_bot import twojtenis


@pytest.mark.live
async def test_live_schedule_has_badminton_courts():
    resp = await twojtenis.schedule_fetcher()(date.today() + timedelta(days=1))
    sports = {court["sport"] for court in resp["data"]["availability"]}
    assert "badminton" in sports
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run pytest tests/test_schedule.py -v`
Expected: FAIL with `ImportError: cannot import name 'refresh'`

- [ ] **Step 3: Implement**

Append to `src/badminton_bot/schedule.py` (merge imports at the top: `import asyncio`, `from datetime import date, time, timedelta`):

```python
async def refresh(db, fetch, today: date, *, days: int = 8, pause: float = 3.0) -> int:
    """Cache today..today+days-1 into club_schedules; drop past days."""
    written = 0
    for offset in range(days):
        if offset:
            await asyncio.sleep(pause)  # be gentle with TwojTenis, as n8n was
        rows = to_rows(await fetch(today + timedelta(days=offset)))
        await db.upsert_schedule(rows)
        written += len(rows)
    await db.delete_past_schedule(today)
    return written
```

`src/badminton_bot/twojtenis.py`:

```python
from collections.abc import Awaitable, Callable
from datetime import date

from twojtenis_mcp.client import ApiClient
from twojtenis_mcp.endpoints.schedules import SchedulesEndpoint
from twojtenis_mcp.locations import LocationsService
from twojtenis_mcp.router import ApiRouter
from twojtenis_mcp.tech_group import TechGroupResolver

CLUB_ID = "958662f0-0bd2-4fdc-8bef-bb2d69761adb"  # Błonia Sport, Kraków
CATALOG_URL = "https://app-twojtenis-api-p-weu.azurewebsites.net"


def schedule_fetcher() -> Callable[[date], Awaitable[dict]]:
    """Public schedule (no auth). Build once per refresh so club details are cached across days."""
    client = ApiClient(main_base=CATALOG_URL)
    router = ApiRouter(catalog_base=CATALOG_URL, resolver=TechGroupResolver(client))
    endpoint = SchedulesEndpoint(client, router, LocationsService(client, router))

    async def fetch(day: date) -> dict:
        return await endpoint.get_club_schedule(club_id=CLUB_ID, date=day.isoformat())

    return fetch
```

- [ ] **Step 4: Run tests**

Run: `uv run pytest tests/test_schedule.py -v` → PASS
Run: `uv run pytest -m live -v` → PASS (needs internet; confirms the library still matches the live API)

- [ ] **Step 5: Commit**

```bash
git add src/badminton_bot/schedule.py src/badminton_bot/twojtenis.py tests/test_schedule.py tests/test_twojtenis.py
git commit -m "Add schedule refresh over the public TwojTenis API"
```

---

### Task 6: TwojTenis browser login (PKCE copy-back)

**Files:**
- Modify: `src/badminton_bot/twojtenis.py`
- Test: `tests/test_twojtenis.py` (append)

**Interfaces:**
- Produces: `twojtenis.login_link() -> tuple[str, str, str]` (`url, verifier, state`); `twojtenis.parse_callback(text: str) -> tuple[str, str | None] | None` (`code, state`; `state` is `None` for a bare code); `twojtenis.AuthError(Exception)`; `async twojtenis.exchange_code(code: str, verifier: str, *, transport: httpx.AsyncBaseTransport | None = None) -> tuple[str, int]` (`access_token, expires_at` epoch seconds).

- [ ] **Step 1: Write the failing tests**

Append to `tests/test_twojtenis.py` (move the new imports to the top of the file):

```python
import base64
import hashlib
import json
import time
from urllib.parse import parse_qs, urlparse

import httpx


def test_login_link_uses_pkce_s256():
    url, verifier, state = twojtenis.login_link()
    q = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
    assert url.startswith("https://twojtenis.eu.auth0.com/authorize?")
    expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
    assert q["code_challenge"] == expected.decode()
    assert q["code_challenge_method"] == "S256"
    assert q["state"] == state
    assert q["client_id"] == "86BsGMVf8imqTkuKVkxeW2FalNALsO4y"
    assert q["redirect_uri"] == "https://app.twojtenis.pl"
    assert q["audience"] == "https://api.twojetenis.pl"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("https://app.twojtenis.pl/?code=abc123&state=S1", ("abc123", "S1")),
        ("https://app.twojtenis.pl?code=abc123&state=S1", ("abc123", "S1")),
        ("here you go https://app.twojtenis.pl/?code=abc123&state=S1 thanks", ("abc123", "S1")),
        ("  Xy12Ab34Cd56Ef78Gh90Ij  ", ("Xy12Ab34Cd56Ef78Gh90Ij", None)),
        ("https://app.twojtenis.pl/", None),
        ("hello there", None),
    ],
)
def test_parse_callback(text, expected):
    assert twojtenis.parse_callback(text) == expected


async def test_exchange_code_success():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return httpx.Response(200, json={"access_token": "jwt", "expires_in": 86400})

    token, expires_at = await twojtenis.exchange_code(
        "c0de", "verif", transport=httpx.MockTransport(handler)
    )
    assert token == "jwt"
    assert abs(expires_at - (time.time() + 86400)) < 5
    assert seen == {
        "grant_type": "authorization_code", "client_id": "86BsGMVf8imqTkuKVkxeW2FalNALsO4y",
        "code": "c0de", "code_verifier": "verif", "redirect_uri": "https://app.twojtenis.pl",
    }


async def test_exchange_code_rejected():
    transport = httpx.MockTransport(
        lambda request: httpx.Response(403, json={"error": "invalid_grant"})
    )
    with pytest.raises(twojtenis.AuthError):
        await twojtenis.exchange_code("bad", "verif", transport=transport)
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run pytest tests/test_twojtenis.py -v`
Expected: FAIL with `AttributeError: module 'badminton_bot.twojtenis' has no attribute 'login_link'`

- [ ] **Step 3: Implement**

Add to `src/badminton_bot/twojtenis.py` (imports at top: `base64, hashlib, re, secrets, time`, `from urllib.parse import parse_qs, urlencode, urlparse`, `import httpx`):

```python
AUTH0 = "https://twojtenis.eu.auth0.com"
CLIENT_ID = "86BsGMVf8imqTkuKVkxeW2FalNALsO4y"
AUDIENCE = "https://api.twojetenis.pl"  # the extra "e" is real
REDIRECT_URI = "https://app.twojtenis.pl"  # the only usable callback; the SPA ignores foreign codes
SCOPE = "openid profile email offline_access"  # Auth0 still returns no refresh token (verified)

_URL = re.compile(r"https?://\S+")
_BARE_CODE = re.compile(r"[A-Za-z0-9_-]{20,}")


class AuthError(Exception):
    pass


def login_link() -> tuple[str, str, str]:
    verifier = secrets.token_urlsafe(64)
    state = secrets.token_urlsafe(16)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
    query = urlencode({
        "response_type": "code", "client_id": CLIENT_ID, "redirect_uri": REDIRECT_URI,
        "audience": AUDIENCE, "scope": SCOPE, "state": state,
        "code_challenge": challenge.decode(), "code_challenge_method": "S256",
    })
    return f"{AUTH0}/authorize?{query}", verifier, state


def parse_callback(text: str) -> tuple[str, str | None] | None:
    """Pasted redirect URL (or just the code) → (code, state)."""
    if m := _URL.search(text):
        q = parse_qs(urlparse(m.group()).query)
        return (q["code"][0], q.get("state", [None])[0]) if "code" in q else None
    s = text.strip()
    return (s, None) if _BARE_CODE.fullmatch(s) else None


async def exchange_code(code: str, verifier: str, *,
                        transport: httpx.AsyncBaseTransport | None = None) -> tuple[str, int]:
    body = {"grant_type": "authorization_code", "client_id": CLIENT_ID, "code": code,
            "code_verifier": verifier, "redirect_uri": REDIRECT_URI}
    try:
        async with httpx.AsyncClient(timeout=15, transport=transport) as http:
            resp = await http.post(f"{AUTH0}/oauth/token", json=body)
    except httpx.HTTPError as exc:
        raise AuthError(f"network error: {exc}") from exc
    if resp.status_code != 200:
        raise AuthError(f"{resp.status_code} {resp.text[:200]}")
    data = resp.json()
    return data["access_token"], int(time.time()) + int(data["expires_in"])
```

- [ ] **Step 4: Run tests**

Run: `uv run pytest tests/test_twojtenis.py -v`
Expected: all non-live tests pass

- [ ] **Step 5: Commit**

```bash
git add src/badminton_bot/twojtenis.py tests/test_twojtenis.py
git commit -m "Add Auth0 PKCE link, callback parsing and code exchange"
```

---

### Task 7: Context, /start, /help and the router

**Files:**
- Create: `src/badminton_bot/context.py`, `src/badminton_bot/commands/__init__.py`, `src/badminton_bot/commands/basic.py`, `src/badminton_bot/router.py`, `tests/fakes.py`
- Create (stubs filled in Tasks 8 and 9): `src/badminton_bot/commands/show.py`, `src/badminton_bot/commands/register.py`
- Test: `tests/test_basic.py`, `tests/test_router.py`

**Interfaces:**
- Produces: `context.Reply(text: str, keyboard: list[list[tuple[str, str]]] | None = None, delete_user_message: bool = False)`; `context.Ctx(chat_id, user_id, message_id: int | None, chat_type: str, username: str | None, fullname: str, lang: str, db, state: State, now: datetime = <utc now>)`.
- Produces: command signature `async def cmd(ctx: Ctx, arg: str) -> Reply`; `commands.COMMANDS: dict[str, command]` with keys `start, help, show, register, unreg, unregister`.
- Produces: `router.route(update: dict, ctx: Ctx) -> Reply | None` (Telegram update as a plain dict).
- Produces in `commands/show.py`: `async run(ctx, arg)`, `async pick(ctx, pending_id: str, index: int) -> Reply`. In `commands/register.py`: `async run(ctx, arg)`, `async unreg(ctx, arg)`, `async complete(ctx, text: str) -> Reply | None`.
- Produces test helpers in `tests/fakes.py`: `FakeDb(schedule: dict[date, list[dict]] | None = None)`, `FakeBot`, `make_ctx(state, db=None, **overrides) -> Ctx`, `NOW = datetime(2026, 10, 8, 10, 0, tzinfo=UTC)`.

- [ ] **Step 1: Write the test helpers**

`tests/fakes.py`:

```python
from datetime import UTC, date, datetime

from badminton_bot.context import Ctx

NOW = datetime(2026, 10, 8, 10, 0, tzinfo=UTC)  # Thursday 12:00 in Warsaw


class FakeDb:
    def __init__(self, schedule: dict[date, list[dict]] | None = None):
        self.schedule = schedule or {}
        self.users: dict[int, dict] = {}

    async def upsert_user(self, *, id, chat_id, user_name, full_name, lang):
        row = self.users.setdefault(id, {"id": id, "lang": lang, "chat_id": None})
        row.update(chat_id=chat_id or row["chat_id"], user_name=user_name, full_name=full_name)
        return row

    async def schedule_for(self, club_id, day, sport="badminton"):
        return self.schedule.get(day, [])


class FakeBot:
    def __init__(self):
        self.sent, self.actions, self.deleted = [], [], []

    async def send_message(self, chat_id, text, reply_markup=None):
        self.sent.append((chat_id, text, reply_markup))

    async def send_chat_action(self, chat_id, action):
        self.actions.append((chat_id, action))

    async def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))


def make_ctx(state, db=None, **overrides) -> Ctx:
    base = dict(chat_id=100, user_id=100, message_id=1, chat_type="private", username="anna",
                fullname="Anna K", lang="en", db=db or FakeDb(), state=state, now=NOW)
    return Ctx(**{**base, **overrides})
```

- [ ] **Step 2: Write the failing tests**

`tests/test_basic.py`:

```python
from badminton_bot.commands import basic
from badminton_bot.i18n import t
from tests.fakes import make_ctx


async def test_start_greets_with_escaped_name(state):
    reply = await basic.start(make_ctx(state, fullname="<Ann>"), "")
    assert "&lt;Ann&gt;" in reply.text


async def test_help_in_user_language(state):
    assert (await basic.help_(make_ctx(state, lang="ru"), "")).text == t("help", "ru")
```

`tests/test_router.py`:

```python
import pytest

from badminton_bot.i18n import t
from badminton_bot.router import route
from tests.fakes import make_ctx


def message(text, chat_type="private"):
    return {"update_id": 1, "message": {"message_id": 1, "text": text,
                                        "chat": {"id": 100, "type": chat_type},
                                        "from": {"id": 100, "first_name": "Anna"}}}


@pytest.mark.parametrize("text", ["/help", "/HELP@BadmintonBot", "/help extra words"])
async def test_slash_command(state, text):
    assert (await route(message(text), make_ctx(state))).text == t("help", "en")


async def test_unknown_command(state):
    assert (await route(message("/nope"), make_ctx(state))).text == t("unknown_command", "en")


async def test_free_text_hint_only_in_private_chats(state):
    assert (await route(message("hi"), make_ctx(state))).text == t("free_text_hint", "en")
    group = make_ctx(state, chat_type="group", chat_id=-100)
    assert await route(message("hi", "group"), group) is None


@pytest.mark.parametrize("data", ["show:missing:0", "show:x:y", "garbage", ""])
async def test_bad_callbacks_reply_expired(state, data):
    update = {"update_id": 2, "callback_query": {"id": "cb", "data": data}}
    assert (await route(update, make_ctx(state, message_id=None))).text == t("expired", "en")
```

- [ ] **Step 3: Run to verify failure**

Run: `uv run pytest tests/test_basic.py tests/test_router.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'badminton_bot.context'`

- [ ] **Step 4: Implement**

`src/badminton_bot/context.py`:

```python
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from .state import State


@dataclass
class Reply:
    text: str  # Telegram HTML
    keyboard: list[list[tuple[str, str]]] | None = None  # rows of (label, callback_data)
    delete_user_message: bool = False


@dataclass
class Ctx:
    chat_id: int
    user_id: int
    message_id: int | None
    chat_type: str
    username: str | None
    fullname: str
    lang: str
    db: Any  # badminton_bot.db.Db, or a fake in tests
    state: State
    now: datetime = field(default_factory=lambda: datetime.now(UTC))
```

`src/badminton_bot/commands/basic.py`:

```python
import html

from ..context import Ctx, Reply
from ..i18n import t


async def start(ctx: Ctx, arg: str) -> Reply:
    return Reply(t("start", ctx.lang, name=html.escape(ctx.fullname)))


async def help_(ctx: Ctx, arg: str) -> Reply:
    return Reply(t("help", ctx.lang))
```

`src/badminton_bot/commands/show.py` (stub, replaced in Task 8):

```python
from ..context import Ctx, Reply
from ..i18n import t


async def run(ctx: Ctx, arg: str) -> Reply:
    raise NotImplementedError


async def pick(ctx: Ctx, pending_id: str, index: int) -> Reply:
    return Reply(t("expired", ctx.lang))
```

`src/badminton_bot/commands/register.py` (stub, replaced in Task 9):

```python
from ..context import Ctx, Reply


async def run(ctx: Ctx, arg: str) -> Reply:
    raise NotImplementedError


async def unreg(ctx: Ctx, arg: str) -> Reply:
    raise NotImplementedError


async def complete(ctx: Ctx, text: str) -> Reply | None:
    return None
```

`src/badminton_bot/commands/__init__.py`:

```python
from . import basic, register, show

COMMANDS = {
    "start": basic.start,
    "help": basic.help_,
    "show": show.run,
    "register": register.run,
    "unreg": register.unreg,
    "unregister": register.unreg,
}
```

`src/badminton_bot/router.py`:

```python
from .commands import COMMANDS, register, show
from .context import Ctx, Reply
from .i18n import t


async def route(update: dict, ctx: Ctx) -> Reply | None:
    if callback := update.get("callback_query"):
        return await _callback(callback.get("data") or "", ctx)
    text = (update.get("message") or {}).get("text") or ""
    if text.startswith("/"):
        head, _, arg = text.partition(" ")
        command = COMMANDS.get(head[1:].split("@", 1)[0].lower())
        return await command(ctx, arg.strip()) if command else Reply(t("unknown_command", ctx.lang))
    if text and (reply := await register.complete(ctx, text)):
        return reply
    # Until NLU (sp3): hint in private chats, stay quiet in groups.
    return Reply(t("free_text_hint", ctx.lang)) if ctx.chat_type == "private" else None


async def _callback(data: str, ctx: Ctx) -> Reply:
    kind, _, rest = data.partition(":")
    pending_id, _, index = rest.partition(":")
    if kind == "show" and index.isdigit():
        return await show.pick(ctx, pending_id, int(index))
    return Reply(t("expired", ctx.lang))
```

- [ ] **Step 5: Run tests**

Run: `uv run pytest tests/test_basic.py tests/test_router.py -v`
Expected: all passed

- [ ] **Step 6: Commit**

```bash
git add src/badminton_bot/context.py src/badminton_bot/commands src/badminton_bot/router.py tests/fakes.py tests/test_basic.py tests/test_router.py
git commit -m "Add command context, /start, /help and update router"
```

---

### Task 8: /show

**Files:**
- Modify: `src/badminton_bot/commands/show.py` (replace stub)
- Modify: `tests/conftest.py` (add `show_rows`)
- Test: `tests/test_show.py`

**Interfaces:**
- Consumes: `dates.parse`, `dates.today`, `dates.WARSAW`; `ctx.db.schedule_for(club_id, day)`; `State.add_pending` / `take_pending`; `twojtenis.CLUB_ID`.
- Produces: `show.run(ctx, arg) -> Reply`, `show.pick(ctx, pending_id, index) -> Reply`, `show.render(rows: list[dict], day: date, lang: str) -> str`. Callback data format `show:<pending_id>:<index>`.

- [ ] **Step 1: Add the fixture**

Append to `tests/conftest.py` (imports at top: `from datetime import UTC, datetime`, `from badminton_bot.schedule import to_rows`):

```python
@pytest.fixture
def show_rows(schedule_response):
    """Badminton rows for 2026-10-08 as Db.schedule_for returns them."""
    return [
        {"court": r["court"], "time_slot": r["time_slot"], "is_available": r["is_available"],
         "updated": datetime(2026, 10, 8, 8, 40, tzinfo=UTC),
         "bot_user_id": None, "bot_user_name": None, "bot_username": None}
        for r in to_rows(schedule_response) if r["sport"] == "badminton"
    ]
```

- [ ] **Step 2: Write the failing tests**

`tests/test_show.py`:

```python
from datetime import date

from badminton_bot.commands import show
from badminton_bot.i18n import t
from tests.fakes import FakeDb, make_ctx

DAY = date(2026, 10, 8)


def table_part(text):
    return text.split("<pre>")[1].split("</pre>")[0]


def test_render_grid(show_rows):
    text = show.render(show_rows, DAY, "en")
    grid = table_part(text)
    assert grid.splitlines()[0].endswith("#1 #2 #3 #4")
    assert "07:00" in grid
    assert grid.count("✅") == 16 + 18 + 12 + 16
    assert t("show_legend", "en") in text
    assert "08.10 10:40" in text  # updated time in Warsaw


def test_render_bot_bookings_escaped(show_rows):
    row = next(r for r in show_rows if r["court"] == "Badminton 2" and str(r["time_slot"]) == "18:00:00")
    row.update(bot_user_id=5, bot_user_name="<Ola>", bot_username="ola")
    text = show.render(show_rows, DAY, "en")
    assert "🏸" in table_part(text)
    assert "&lt;Ola&gt; (@ola)" in text
    assert "#2 18:00" in text


async def test_show_today_by_default(state, show_rows):
    reply = await show.run(make_ctx(state, db=FakeDb({DAY: show_rows})), "")
    assert reply.text.startswith(t("show_title", "en", date="08.10.2026"))


async def test_show_date_outside_cache(state):
    reply = await show.run(make_ctx(state), "2026-12-24")
    assert reply.text == t("show_empty", "en", date="24.12.2026")


async def test_show_bad_date_is_escaped(state):
    reply = await show.run(make_ctx(state), "<b>")
    assert reply.text == t("show_bad_date", "en", arg="&lt;b&gt;")


async def test_ambiguous_date_buttons_are_single_use_and_owner_only(state):
    ctx = make_ctx(state)
    reply = await show.run(ctx, "05.10")
    assert reply.text == t("show_ambiguous", "en")
    (label0, data0), = reply.keyboard[0]
    (label1, data1), = reply.keyboard[1]
    assert (label0, label1) == ("05.10.2026", "10.05.2026")
    _, pending_id, index = data1.split(":")

    other = make_ctx(state, user_id=200)
    assert (await show.pick(other, pending_id, int(index))).text == t("expired", "en")

    picked = await show.pick(ctx, pending_id, int(index))
    assert picked.text == t("show_empty", "en", date="10.05.2026")
    assert (await show.pick(ctx, pending_id, int(index))).text == t("expired", "en")
```

- [ ] **Step 3: Run to verify failure**

Run: `uv run pytest tests/test_show.py -v`
Expected: FAIL (`AttributeError: ... has no attribute 'render'` / `NotImplementedError`)

- [ ] **Step 4: Implement**

`src/badminton_bot/commands/show.py`:

```python
import html
import re
from datetime import date

from .. import dates
from ..context import Ctx, Reply
from ..i18n import t
from ..twojtenis import CLUB_ID


async def run(ctx: Ctx, arg: str) -> Reply:
    days = dates.parse(arg, dates.today(ctx.now))
    if not days:
        return Reply(t("show_bad_date", ctx.lang, arg=html.escape(arg)))
    if len(days) == 1:
        return await for_day(ctx, days[0])
    pending_id = ctx.state.add_pending(user_id=ctx.user_id, chat_id=ctx.chat_id, command="show",
                                       payload={"dates": [d.isoformat() for d in days]})
    keyboard = [[(d.strftime("%d.%m.%Y"), f"show:{pending_id}:{i}")] for i, d in enumerate(days)]
    return Reply(t("show_ambiguous", ctx.lang), keyboard=keyboard)


async def pick(ctx: Ctx, pending_id: str, index: int) -> Reply:
    item = ctx.state.take_pending(pending_id, ctx.user_id)
    choices = item["payload"]["dates"] if item else []
    if index >= len(choices):
        return Reply(t("expired", ctx.lang))
    return await for_day(ctx, date.fromisoformat(choices[index]))


async def for_day(ctx: Ctx, day: date) -> Reply:
    return Reply(render(await ctx.db.schedule_for(CLUB_ID, day), day, ctx.lang))


def _court_key(court: str) -> tuple[int, str]:
    m = re.search(r"\d+$", court)
    return (int(m.group()) if m else 0, court)


def _short(court: str) -> str:
    return court.replace("Badminton ", "#")


def render(rows: list[dict], day: date, lang: str) -> str:
    if not rows:
        return t("show_empty", lang, date=day.strftime("%d.%m.%Y"))
    courts = sorted({r["court"] for r in rows}, key=_court_key)
    slots = sorted({r["time_slot"] for r in rows})
    cells = {(r["time_slot"], r["court"]): r for r in rows}

    header = "🕓     " + " ".join(_short(c) for c in courts)
    lines = [header, "─" * 7 + "────" * len(courts)]
    for slot in slots:
        marks = []
        for court in courts:
            r = cells.get((slot, court))
            marks.append("⬜" if r is None else "🏸" if r["bot_user_id"]
                         else "✅" if r["is_available"] else "❌")
        lines.append(f"{slot:%H:%M}  " + " ".join(marks))

    text = (t("show_title", lang, date=day.strftime("%d.%m.%Y"))
            + "\n<pre>" + "\n".join(lines) + "</pre>\n" + t("show_legend", lang))

    bookings: dict[int, tuple[str, list[str]]] = {}
    for r in rows:
        if r["bot_user_id"]:
            name = r["bot_user_name"] or f"user {r['bot_user_id']}"
            if r["bot_username"]:
                name += f" (@{r['bot_username']})"
            bookings.setdefault(r["bot_user_id"], (name, []))[1].append(
                f"{_short(r['court'])} {r['time_slot']:%H:%M}")
    if bookings:
        text += "\n\n" + t("show_bot_bookings", lang) + "".join(
            f"\n• <b>{html.escape(name)}</b>: {', '.join(slots_)}"
            for name, slots_ in bookings.values())

    updated = max(r["updated"] for r in rows).astimezone(dates.WARSAW)
    return text + "\n\n" + t("show_updated", lang, time=updated.strftime("%d.%m %H:%M"))
```

- [ ] **Step 5: Run tests**

Run: `uv run pytest tests/test_show.py tests/test_router.py -v`
Expected: all passed

- [ ] **Step 6: Commit**

```bash
git add src/badminton_bot/commands/show.py tests/conftest.py tests/test_show.py
git commit -m "Add /show with cached grid, bot bookings and date disambiguation"
```

---

### Task 9: /register, login completion, /unreg

**Files:**
- Modify: `src/badminton_bot/commands/register.py` (replace stub)
- Test: `tests/test_register.py`

**Interfaces:**
- Consumes: `twojtenis.login_link`, `twojtenis.parse_callback`, `twojtenis.exchange_code`, `twojtenis.AuthError`; `State.put_login/get_login/delete_login/put_token/get_token/delete_token`; `dates.WARSAW`.
- Produces: `register.run`, `register.complete(ctx, text) -> Reply | None` (`None` when no login is pending or the text is not a callback), `register.unreg`.

- [ ] **Step 1: Write the failing tests**

`tests/test_register.py`:

```python
import time
from urllib.parse import parse_qs, urlparse

import pytest

from badminton_bot import twojtenis
from badminton_bot.commands import register
from badminton_bot.i18n import t
from tests.fakes import make_ctx


@pytest.fixture
def exchange(monkeypatch):
    calls = []

    async def fake(code, verifier, **_):
        calls.append((code, verifier))
        return "jwt", int(time.time()) + 86400

    monkeypatch.setattr(twojtenis, "exchange_code", fake)
    return calls


async def start_login(state):
    ctx = make_ctx(state)
    reply = await register.run(ctx, "")
    url = reply.text.split('href="')[1].split('"')[0].replace("&amp;", "&")
    return ctx, parse_qs(urlparse(url).query)["state"][0]


async def test_register_sends_link_and_stores_login(state):
    ctx, link_state = await start_login(state)
    assert state.get_login(ctx.user_id)["state"] == link_state


@pytest.mark.parametrize("template", [
    "https://app.twojtenis.pl/?code=abc123&state={s}",
    "https://app.twojtenis.pl?code=abc123&state={s}",
    "done: https://app.twojtenis.pl/?code=abc123&state={s} ok",
    "Xy12Ab34Cd56Ef78Gh90Ij",
])
async def test_complete_accepts_pasted_forms(state, exchange, template):
    ctx, link_state = await start_login(state)
    reply = await register.complete(ctx, template.format(s=link_state))
    assert reply.delete_user_message is True
    assert reply.text.startswith("✅")
    assert state.get_token(ctx.user_id) == "jwt"
    assert state.get_login(ctx.user_id) is None
    assert exchange[0][1] != ""  # stored verifier was used


async def test_wrong_state_fails_and_keeps_login(state, exchange):
    ctx, _ = await start_login(state)
    reply = await register.complete(ctx, "https://app.twojtenis.pl/?code=abc&state=forged")
    assert reply.text == t("register_failed", "en")
    assert reply.delete_user_message is True
    assert exchange == []
    assert state.get_token(ctx.user_id) is None
    assert state.get_login(ctx.user_id) is not None


async def test_rejected_code_fails(state, monkeypatch):
    async def reject(code, verifier, **_):
        raise twojtenis.AuthError("403 invalid_grant")

    monkeypatch.setattr(twojtenis, "exchange_code", reject)
    ctx, link_state = await start_login(state)
    reply = await register.complete(ctx, f"https://app.twojtenis.pl/?code=x&state={link_state}")
    assert reply.text == t("register_failed", "en")
    assert state.get_login(ctx.user_id) is not None


async def test_complete_ignores_text_without_pending_login(state, exchange):
    assert await register.complete(make_ctx(state), "https://app.twojtenis.pl/?code=a&state=b") is None


async def test_unreg_deletes_token_and_login(state):
    state.put_token(100, "jwt", int(time.time()) + 60)
    state.put_login(100, verifier="v", state="s")
    reply = await register.unreg(make_ctx(state), "")
    assert reply.text == t("unreg_ok", "en")
    assert state.get_token(100) is None and state.get_login(100) is None
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run pytest tests/test_register.py -v`
Expected: FAIL with `NotImplementedError`

- [ ] **Step 3: Implement**

`src/badminton_bot/commands/register.py`:

```python
import html
import logging
from datetime import datetime

from .. import twojtenis
from ..context import Ctx, Reply
from ..dates import WARSAW
from ..i18n import t

log = logging.getLogger(__name__)


async def run(ctx: Ctx, arg: str) -> Reply:
    url, verifier, state = twojtenis.login_link()
    ctx.state.put_login(ctx.user_id, verifier=verifier, state=state)
    return Reply(t("register_link", ctx.lang, url=html.escape(url)))


async def complete(ctx: Ctx, text: str) -> Reply | None:
    """Finish a pending /register when the user pastes the TwojTenis redirect URL (or code)."""
    login = ctx.state.get_login(ctx.user_id)
    parsed = twojtenis.parse_callback(text) if login else None
    if not parsed:
        return None
    code, state = parsed
    failed = Reply(t("register_failed", ctx.lang), delete_user_message=True)
    if state is not None and state != login["state"]:
        return failed
    try:
        token, expires_at = await twojtenis.exchange_code(code, login["verifier"])
    except twojtenis.AuthError as exc:
        log.warning("twojtenis code exchange failed", extra={"user_id": ctx.user_id, "error": str(exc)})
        return failed
    ctx.state.put_token(ctx.user_id, token, expires_at)
    ctx.state.delete_login(ctx.user_id)
    expires = datetime.fromtimestamp(expires_at, WARSAW).strftime("%d.%m %H:%M")
    return Reply(t("register_ok", ctx.lang, expires=expires), delete_user_message=True)


async def unreg(ctx: Ctx, arg: str) -> Reply:
    ctx.state.delete_token(ctx.user_id)
    ctx.state.delete_login(ctx.user_id)
    return Reply(t("unreg_ok", ctx.lang))
```

- [ ] **Step 4: Run tests**

Run: `uv run pytest -v`
Expected: all unit tests pass

- [ ] **Step 5: Commit**

```bash
git add src/badminton_bot/commands/register.py tests/test_register.py
git commit -m "Add /register via browser login copy-back and /unreg"
```

---

### Task 10: Telegram helpers and Lambda handlers

**Files:**
- Create: `src/badminton_bot/telegram.py`, `src/badminton_bot/handlers.py`
- Test: `tests/test_telegram.py`, `tests/test_handlers.py`

**Interfaces:**
- Consumes: `config.load`, `Config`; `State`; `Db.connect/close/upsert_user`; `router.route`; `schedule.refresh`; `twojtenis.schedule_fetcher`; `dates.today`.
- Produces: `telegram.split(text: str, limit: int = 4096) -> list[str]`; `telegram.markup(rows) -> InlineKeyboardMarkup | None`; `async telegram.send(bot, chat_id, reply: Reply)`; `telegram.typing(bot, chat_id, every: float = 4.0)` (async context manager).
- Produces Lambda entry points: `handlers.webhook(event, context)`, `handlers.worker(event, context)`, `handlers.refresh(event, context)`; testable core `async handlers.process(update: dict, *, db, state, bot) -> None`.

- [ ] **Step 1: Write the failing tests**

`tests/test_telegram.py`:

```python
from badminton_bot.context import Reply
from badminton_bot.telegram import send, split
from tests.fakes import FakeBot


def test_split_prefers_newlines():
    text = "\n".join(["x" * 100] * 100)  # 10 099 chars
    parts = split(text)
    assert all(len(p) <= 4096 for p in parts)
    assert "\n".join(parts) == text


def test_split_hard_cuts_long_lines():
    assert [len(p) for p in split("y" * 5000)] == [4096, 904]


async def test_send_puts_keyboard_on_last_part():
    bot = FakeBot()
    await send(bot, 1, Reply("a\n" * 3000, keyboard=[[("Go", "show:x:0")]]))
    assert [m[2] is None for m in bot.sent] == [True, False]
```

`tests/test_handlers.py`:

```python
import dataclasses
import json

import boto3
import pytest
from moto import mock_aws

from badminton_bot import config, handlers
from badminton_bot.i18n import t
from tests.fakes import FakeBot, FakeDb

CFG = config.Config("123:abc", "s3cret", "postgresql://x", "bot-state", "")


def update(update_id, text, chat_type="private", chat_id=100):
    return {"update_id": update_id, "message": {
        "message_id": 10, "text": text, "chat": {"id": chat_id, "type": chat_type},
        "from": {"id": 100, "first_name": "Anna", "last_name": "K", "username": "anna",
                 "language_code": "pl-PL"}}}


async def test_process_replies_once_per_update(state):
    db, bot = FakeDb(), FakeBot()
    await handlers.process(update(1, "/help"), db=db, state=state, bot=bot)
    await handlers.process(update(1, "/help"), db=db, state=state, bot=bot)
    assert [m[1] for m in bot.sent] == [t("help", "pl")]
    assert db.users[100]["lang"] == "pl"


async def test_db_failure_before_dedup_is_retried(state):
    class DownDb(FakeDb):
        async def upsert_user(self, **kw):
            raise ConnectionError("neon down")

    bot = FakeBot()
    with pytest.raises(ConnectionError):
        await handlers.process(update(2, "/help"), db=DownDb(), state=state, bot=bot)
    await handlers.process(update(2, "/help"), db=FakeDb(), state=state, bot=bot)
    assert len(bot.sent) == 1


async def test_command_error_sends_generic_error(state, monkeypatch):
    async def boom(update, ctx):
        raise RuntimeError("bug")

    monkeypatch.setattr(handlers.router, "route", boom)
    bot = FakeBot()
    await handlers.process(update(3, "/help"), db=FakeDb(), state=state, bot=bot)
    assert bot.sent[0][1] == t("generic_error", "pl")


async def test_group_chatter_gets_no_reply_and_no_chat_id(state):
    db, bot = FakeDb(), FakeBot()
    await handlers.process(update(4, "hello all", "group", -500), db=db, state=state, bot=bot)
    assert bot.sent == []
    assert db.users[100]["chat_id"] is None


async def test_login_paste_is_deleted(state, monkeypatch):
    from badminton_bot.commands import register
    from badminton_bot.context import Reply

    async def done(ctx, text):
        return Reply("ok", delete_user_message=True)

    monkeypatch.setattr(register, "complete", done)
    bot = FakeBot()
    await handlers.process(update(5, "https://app.twojtenis.pl/?code=a&state=b"),
                           db=FakeDb(), state=state, bot=bot)
    assert bot.deleted == [(100, 10)]


@pytest.fixture
def queue(monkeypatch):
    with mock_aws():
        url = boto3.client("sqs").create_queue(
            QueueName="updates.fifo", Attributes={"FifoQueue": "true"})["QueueUrl"]
        monkeypatch.setattr(config, "load", lambda: dataclasses.replace(CFG, queue_url=url))
        yield url


def event(body, secret="s3cret"):
    return {"headers": {"x-telegram-bot-api-secret-token": secret}, "body": json.dumps(body),
            "isBase64Encoded": False}


def test_webhook_rejects_wrong_secret(queue):
    assert handlers.webhook(event(update(1, "/help"), secret="nope"), None)["statusCode"] == 401


def test_webhook_enqueues_per_chat(queue):
    assert handlers.webhook(event(update(7, "/help", chat_id=42)), None)["statusCode"] == 200
    msgs = boto3.client("sqs").receive_message(
        QueueUrl=queue, MessageSystemAttributeNames=["MessageGroupId"])["Messages"]
    assert msgs[0]["Attributes"]["MessageGroupId"] == "42"
    assert json.loads(msgs[0]["Body"])["update_id"] == 7


def test_webhook_answers_callback_inline(queue):
    body = {"update_id": 8, "callback_query": {
        "id": "cb1", "data": "show:x:0", "from": {"id": 100},
        "message": {"message_id": 3, "chat": {"id": 42, "type": "private"}}}}
    resp = handlers.webhook(event(body), None)
    assert json.loads(resp["body"]) == {"method": "answerCallbackQuery", "callback_query_id": "cb1"}
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run pytest tests/test_telegram.py tests/test_handlers.py -v`
Expected: FAIL with `ModuleNotFoundError` for `badminton_bot.telegram` / `badminton_bot.handlers`

- [ ] **Step 3: Implement telegram.py**

`src/badminton_bot/telegram.py`:

```python
import asyncio
from contextlib import asynccontextmanager, suppress

from aiogram.exceptions import TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .context import Reply


def split(text: str, limit: int = 4096) -> list[str]:
    # ponytail: splits on newlines only; a <pre> block longer than 4096 chars would break HTML.
    parts = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit + 1)
        if cut <= 0:
            cut = limit
        parts.append(text[:cut])
        text = text[cut:].removeprefix("\n")
    return [*parts, text]


def markup(rows: list[list[tuple[str, str]]] | None) -> InlineKeyboardMarkup | None:
    if not rows:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=data) for label, data in row]
        for row in rows
    ])


async def send(bot, chat_id: int, reply: Reply) -> None:
    parts = split(reply.text)
    for i, part in enumerate(parts):
        keyboard = markup(reply.keyboard) if i == len(parts) - 1 else None
        try:
            await bot.send_message(chat_id, part, reply_markup=keyboard)
        except TelegramRetryAfter as exc:  # honour Telegram's 429 once
            await asyncio.sleep(exc.retry_after)
            await bot.send_message(chat_id, part, reply_markup=keyboard)


@asynccontextmanager
async def typing(bot, chat_id: int, every: float = 4.0):
    async def loop():
        while True:
            with suppress(Exception):
                await bot.send_chat_action(chat_id, "typing")
            await asyncio.sleep(every)

    task = asyncio.create_task(loop())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
```

- [ ] **Step 4: Implement handlers.py**

`src/badminton_bot/handlers.py`:

```python
"""Lambda entry points: webhook (Function URL), worker (SQS FIFO), refresh (EventBridge)."""

import asyncio
import base64
import hmac
import json
import logging
from contextlib import suppress

import boto3
from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramBadRequest

from . import config, dates, router, schedule, telegram, twojtenis
from .context import Ctx, Reply
from .db import Db
from .i18n import LANGS, t
from .state import State

log = logging.getLogger(__name__)


def _message_and_sender(update: dict) -> tuple[dict | None, dict | None]:
    if msg := update.get("message"):
        return msg, msg.get("from")
    callback = update.get("callback_query") or {}
    return callback.get("message"), callback.get("from")


def webhook(event, context):
    cfg = config.load()
    secret = (event.get("headers") or {}).get("x-telegram-bot-api-secret-token", "")
    if not hmac.compare_digest(secret, cfg.webhook_secret):
        return {"statusCode": 401}
    body = event.get("body") or ""
    if event.get("isBase64Encoded"):
        body = base64.b64decode(body).decode()
    update = json.loads(body)
    msg, _ = _message_and_sender(update)
    if msg:
        boto3.client("sqs").send_message(
            QueueUrl=cfg.queue_url, MessageBody=body,
            MessageGroupId=str(msg["chat"]["id"]),
            MessageDeduplicationId=str(update["update_id"]),
        )
    if callback := update.get("callback_query"):
        # Answer in the webhook response itself: stops the button spinner with no extra call.
        return {"statusCode": 200, "headers": {"Content-Type": "application/json"},
                "body": json.dumps({"method": "answerCallbackQuery",
                                    "callback_query_id": callback["id"]})}
    return {"statusCode": 200}


def worker(event, context):
    for record in event["Records"]:  # batch size 1
        asyncio.run(_work(json.loads(record["body"])))


async def _work(update: dict) -> None:
    cfg = config.load()
    db = await Db.connect(cfg.database_url)
    bot = Bot(cfg.bot_token, default=DefaultBotProperties(parse_mode="HTML"))
    try:
        state = State(boto3.resource("dynamodb").Table(cfg.table_name))
        await process(update, db=db, state=state, bot=bot)
    finally:
        await bot.session.close()
        await db.close()


async def process(update: dict, *, db, state: State, bot) -> None:
    msg, sender = _message_and_sender(update)
    if not msg or not sender:
        return
    chat = msg["chat"]
    fullname = " ".join(filter(None, [sender.get("first_name"), sender.get("last_name")]))
    lang = (sender.get("language_code") or "")[:2]
    # Idempotent; runs before the dedup mark so a DB outage leads to an SQS retry, not a lost update.
    user = await db.upsert_user(
        id=sender["id"], chat_id=chat["id"] if chat["type"] == "private" else None,
        user_name=sender.get("username"), full_name=fullname, lang=lang if lang in LANGS else "en",
    )
    if not state.first_seen(update["update_id"]):
        return
    ctx = Ctx(chat_id=chat["id"], user_id=sender["id"],
              message_id=msg.get("message_id") if "message" in update else None,
              chat_type=chat["type"], username=sender.get("username"), fullname=fullname,
              lang=user["lang"], db=db, state=state)
    async with telegram.typing(bot, ctx.chat_id):
        try:
            reply = await router.route(update, ctx)
        except Exception:
            # Ack, don't retry: side effects must never repeat.
            log.exception("update failed",
                          extra={"update_id": update["update_id"], "chat_id": ctx.chat_id})
            reply = Reply(t("generic_error", ctx.lang))
    if reply is None:
        return
    if reply.delete_user_message and ctx.message_id:
        with suppress(TelegramBadRequest):
            await bot.delete_message(ctx.chat_id, ctx.message_id)
    await telegram.send(bot, ctx.chat_id, reply)


def refresh(event, context):
    asyncio.run(_refresh())


async def _refresh() -> None:
    db = await Db.connect(config.load().database_url)
    try:
        rows = await schedule.refresh(db, twojtenis.schedule_fetcher(), dates.today())
        log.info("schedule refreshed", extra={"rows": rows})
    finally:
        await db.close()
```

- [ ] **Step 5: Run tests**

Run: `uv run pytest -v`
Expected: all unit tests pass. If moto's `receive_message` in your boto3 version rejects `MessageSystemAttributeNames`, use `AttributeNames=["MessageGroupId"]` instead.

- [ ] **Step 6: Commit**

```bash
git add src/badminton_bot/telegram.py src/badminton_bot/handlers.py tests/test_telegram.py tests/test_handlers.py
git commit -m "Add Telegram send helpers and Lambda handlers"
```

---

### Task 11: AWS infrastructure (CDK) and Lambda build

**Files:**
- Create: `infra/__init__.py` (empty), `infra/app.py`, `infra/stack.py`, `cdk.json`, `scripts/build_lambda.py`, `scripts/set_webhook.py`
- Modify: `.gitignore` (add `build/`, `cdk.out/`, `cdk-outputs.json`)
- Test: `tests/test_infra.py`

**Interfaces:**
- Consumes: handler names `badminton_bot.handlers.webhook|worker|refresh`; env names `SSM_PREFIX`, `TABLE_NAME`, `QUEUE_URL`.
- Produces: stack `BadmintonBot` with output `WebhookUrl`; build output `build/lambda/`.

- [ ] **Step 1: Write the failing test**

`tests/test_infra.py`:

```python
import aws_cdk as cdk
from aws_cdk.assertions import Match, Template

from infra.stack import BotStack


def test_stack(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "build" / "lambda").mkdir(parents=True)
    app = cdk.App()
    template = Template.from_stack(
        BotStack(app, "BadmintonBot", alarm_email="ops@example.com",
                 env=cdk.Environment(account="111111111111", region="eu-central-1")))

    template.resource_count_is("AWS::Lambda::Function", 3)
    template.has_resource_properties("AWS::Lambda::Function", {
        "Runtime": "python3.13", "Handler": "badminton_bot.handlers.worker", "Timeout": 300})
    template.has_resource_properties("AWS::SQS::Queue", {
        "FifoQueue": True, "VisibilityTimeout": 1800,
        "RedrivePolicy": Match.object_like({"maxReceiveCount": 3})})
    template.has_resource_properties("AWS::DynamoDB::Table", {
        "TimeToLiveSpecification": {"AttributeName": "expires_at", "Enabled": True}})
    template.has_resource_properties("AWS::Scheduler::Schedule", {
        "ScheduleExpression": "cron(0/20 7-21 * * ? *)",
        "ScheduleExpressionTimezone": "Europe/Warsaw"})
    template.has_resource_properties("AWS::Lambda::EventSourceMapping", {"BatchSize": 1})
    template.has_resource_properties("AWS::Lambda::Url", {"AuthType": "NONE"})
    template.has_output("WebhookUrl", {})
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run pytest tests/test_infra.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'infra'`

- [ ] **Step 3: Implement the stack**

`infra/stack.py`:

```python
from aws_cdk import CfnOutput, Duration, RemovalPolicy, Stack, TimeZone
from aws_cdk import aws_cloudwatch_actions as cw_actions
from aws_cdk import aws_dynamodb as ddb
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_lambda_event_sources as sources
from aws_cdk import aws_scheduler as scheduler
from aws_cdk import aws_scheduler_targets as targets
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sns_subscriptions as subs
from aws_cdk import aws_sqs as sqs
from constructs import Construct

SSM_PREFIX = "/badminton-bot"


class BotStack(Stack):
    def __init__(self, scope: Construct, id: str, *, alarm_email: str, **kwargs) -> None:
        super().__init__(scope, id, **kwargs)

        # Provisioned 5/5 stays inside DynamoDB's always-free 25 RCU/WCU.
        table = ddb.Table(
            self, "State",
            partition_key=ddb.Attribute(name="pk", type=ddb.AttributeType.STRING),
            sort_key=ddb.Attribute(name="sk", type=ddb.AttributeType.STRING),
            time_to_live_attribute="expires_at",
            billing_mode=ddb.BillingMode.PROVISIONED, read_capacity=5, write_capacity=5,
            removal_policy=RemovalPolicy.RETAIN,
        )
        dlq = sqs.Queue(self, "UpdatesDlq", fifo=True, retention_period=Duration.days(14))
        queue = sqs.Queue(
            self, "Updates", fifo=True, visibility_timeout=Duration.minutes(30),
            dead_letter_queue=sqs.DeadLetterQueue(queue=dlq, max_receive_count=3),
        )

        code = lambda_.Code.from_asset("build/lambda")
        env = {"SSM_PREFIX": SSM_PREFIX, "TABLE_NAME": table.table_name,
               "QUEUE_URL": queue.queue_url}
        ssm_read = iam.PolicyStatement(
            actions=["ssm:GetParameters"],
            resources=[self.format_arn(service="ssm", resource="parameter",
                                       resource_name=SSM_PREFIX.strip("/") + "/*")],
        )

        def function(name: str, handler: str, timeout_s: int, memory: int = 512):
            fn = lambda_.Function(
                self, name, runtime=lambda_.Runtime.PYTHON_3_13, code=code,
                handler=f"badminton_bot.handlers.{handler}", timeout=Duration.seconds(timeout_s),
                memory_size=memory, environment=env,
                logging_format=lambda_.LoggingFormat.JSON,
                application_log_level_v2=lambda_.ApplicationLogLevel.INFO,
            )
            fn.add_to_role_policy(ssm_read)
            return fn

        webhook = function("Webhook", "webhook", 10, 256)
        worker = function("Worker", "worker", 300)
        refresh = function("Refresh", "refresh", 180)

        url = webhook.add_function_url(auth_type=lambda_.FunctionUrlAuthType.NONE)
        queue.grant_send_messages(webhook)
        worker.add_event_source(sources.SqsEventSource(queue, batch_size=1))
        table.grant_read_write_data(worker)

        scheduler.Schedule(
            self, "RefreshSchedule",
            schedule=scheduler.ScheduleExpression.cron(
                minute="0/20", hour="7-21", time_zone=TimeZone.EUROPE_WARSAW),
            target=targets.LambdaInvoke(refresh),
        )

        topic = sns.Topic(self, "Alarms")
        topic.add_subscription(subs.EmailSubscription(alarm_email))
        dlq.metric_approximate_number_of_messages_visible().create_alarm(
            self, "DlqNotEmpty", threshold=1, evaluation_periods=1,
        ).add_alarm_action(cw_actions.SnsAction(topic))

        CfnOutput(self, "WebhookUrl", value=url.url)
```

`infra/app.py`:

```python
import aws_cdk as cdk

from infra.stack import BotStack

app = cdk.App()
BotStack(app, "BadmintonBot", alarm_email=app.node.get_context("alarm_email"),
         env=cdk.Environment(region="eu-central-1"))
app.synth()
```

`cdk.json`:

```json
{
  "app": "uv run python -m infra.app"
}
```

- [ ] **Step 4: Build script and webhook script**

`scripts/build_lambda.py`:

```python
"""Build build/lambda: our package + Linux x86_64 wheels for Python 3.13 (boto3 comes from Lambda)."""

import shutil
import subprocess
from pathlib import Path

OUT = Path("build/lambda")

shutil.rmtree(OUT, ignore_errors=True)
subprocess.run(
    ["uv", "pip", "install", "--target", str(OUT), "--python-version", "3.13",
     "--python-platform", "x86_64-manylinux_2_28", "."],
    check=True,
)
for name in ("boto3", "botocore", "s3transfer"):
    shutil.rmtree(OUT / name, ignore_errors=True)
assert (OUT / "badminton_bot" / "locales" / "en.toml").exists(), "locales missing from build"
size = sum(f.stat().st_size for f in OUT.rglob("*") if f.is_file())
print(f"{OUT}: {size / 1e6:.1f} MB (Lambda limit 250 MB unzipped)")
```

`scripts/set_webhook.py`:

```python
"""Point Telegram at the bot.

Usage: uv run scripts/set_webhook.py <WebhookUrl from the CDK output>
Rollback to n8n: re-activate the n8n Telegram trigger workflow (it registers its own webhook).
"""

import json
import sys
import urllib.request

import boto3

ssm = boto3.client("ssm", region_name="eu-central-1")
params = ssm.get_parameters(
    Names=["/badminton-bot/bot_token", "/badminton-bot/webhook_secret"], WithDecryption=True
)["Parameters"]
values = {p["Name"].rsplit("/", 1)[1]: p["Value"] for p in params}
body = {"url": sys.argv[1], "secret_token": values["webhook_secret"],
        "allowed_updates": ["message", "callback_query"]}
request = urllib.request.Request(
    f"https://api.telegram.org/bot{values['bot_token']}/setWebhook",
    data=json.dumps(body).encode(), headers={"Content-Type": "application/json"},
)
print(json.load(urllib.request.urlopen(request)))
```

Append to `.gitignore`:

```
build/
cdk.out/
cdk-outputs.json
```

- [ ] **Step 5: Run tests and a real build**

Run: `uv run pytest tests/test_infra.py -v` → PASS
Run: `uv run scripts/build_lambda.py` → prints the size; it must be under 250 MB. If it's over, report the biggest folders (`du -sh build/lambda/* | sort -h | tail`). The likely culprit is `twojtenis_mcp`'s server-only dependencies (fastmcp, fastapi, uvicorn); the fix is upstream (move them to an extra).
Run: `npx aws-cdk@2 synth -c alarm_email=ops@example.com > /dev/null` → exit 0 (no AWS credentials needed: the stack sets no account and does no lookups).

- [ ] **Step 6: Commit**

```bash
git add infra cdk.json scripts/build_lambda.py scripts/set_webhook.py .gitignore tests/test_infra.py
git commit -m "Add CDK stack, Lambda build and setWebhook script"
```

---

### Task 12: n8n data migration script

**Files:**
- Create: `scripts/migrate_from_n8n.py`
- Test: `tests/test_migrate.py`

**Interfaces:**
- Produces: CLI `uv run scripts/migrate_from_n8n.py SRC_URL DST_URL [--dry-run]`; pure functions `user_row(r) -> dict`, `reservation_row(r) -> dict`, `registration_row(r) -> dict`; output `scripts/n8n_translations.json` (`{key: {lang: text}}`).

- [ ] **Step 1: Write the failing test**

`tests/test_migrate.py`:

```python
import importlib.util
from datetime import date, time
from pathlib import Path

spec = importlib.util.spec_from_file_location("migrate", Path("scripts/migrate_from_n8n.py"))
migrate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migrate)


def test_user_row_drops_credentials_and_group_chat_ids():
    row = migrate.user_row({"id": "42", "chat_id": "-1001", "user_name": "a", "full_name": "A",
                            "email": "a@b.c", "hash": "secret", "session": "s", "lang": None})
    assert row == {"id": 42, "chat_id": None, "user_name": "a", "full_name": "A",
                   "phone": None, "lang": "en"}
    assert migrate.user_row({"id": "7", "chat_id": "7"})["chat_id"] == 7


def test_reservation_row_maps_to_new_api_shape():
    base = {"id": 3, "reservation_id": 991, "user_id": "42", "club_id": "blonia_sport",
            "sport_id": 84, "date": date(2026, 9, 1), "time_start": time(18),
            "time_end": time(19), "status": None}
    row = migrate.reservation_row({**base, "court": "2"})
    assert row["court"] == "Badminton 2"
    assert row["club_id"] == "958662f0-0bd2-4fdc-8bef-bb2d69761adb"
    assert (row["sport"], row["status"], row["reservation_id"]) == ("badminton", "active", "991")
    assert migrate.reservation_row({**base, "court_number": "Badminton 3"})["court"] == "Badminton 3"


def test_registration_row():
    row = migrate.registration_row({"id": 1, "reservation_id": 3, "player_id": "42",
                                    "status": "confirmed"})
    assert row == {"id": 1, "reservation_id": 3, "player_id": 42, "status": "confirmed",
                   "registered_at": None}
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run pytest tests/test_migrate.py -v`
Expected: FAIL with `FileNotFoundError` for `scripts/migrate_from_n8n.py`

- [ ] **Step 3: Implement**

`scripts/migrate_from_n8n.py`:

```python
"""Copy n8n data (LAN Postgres) into Neon.

Usage: uv run scripts/migrate_from_n8n.py SRC_URL DST_URL [--dry-run]

Copies users (without TwojTenis credentials: old-API sessions are useless and passwords are never
stored again), reservations and match_registrations. Writes n8n translations to
scripts/n8n_translations.json for porting texts later. Safe to re-run: existing rows are skipped.
"""

import argparse
import json
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

CLUB_ID = "958662f0-0bd2-4fdc-8bef-bb2d69761adb"
TRANSLATIONS_OUT = Path(__file__).with_name("n8n_translations.json")


def user_row(r: dict) -> dict:
    chat_id = int(r["chat_id"]) if r.get("chat_id") else None
    return {"id": int(r["id"]), "chat_id": chat_id if chat_id and chat_id > 0 else None,
            "user_name": r.get("user_name"), "full_name": r.get("full_name"),
            "phone": r.get("phone"), "lang": r.get("lang") or "en"}


def reservation_row(r: dict) -> dict:
    court = str(r.get("court") or r.get("court_number") or "")
    return {"id": r["id"], "reservation_id": str(r["reservation_id"]), "user_id": int(r["user_id"]),
            "club_id": CLUB_ID, "sport": "badminton", "date": r["date"],
            "time_start": r["time_start"], "time_end": r["time_end"],
            "court": f"Badminton {court}" if court.isdigit() else court,
            "status": r.get("status") or "active"}


def registration_row(r: dict) -> dict:
    return {"id": r["id"], "reservation_id": r["reservation_id"], "player_id": int(r["player_id"]),
            "status": r.get("status") or "confirmed", "registered_at": r.get("registered_at")}


TABLES = {  # insertion order respects foreign keys
    "users": (user_row,
              "INSERT INTO users (id, chat_id, user_name, full_name, phone, lang) VALUES "
              "(%(id)s, %(chat_id)s, %(user_name)s, %(full_name)s, %(phone)s, %(lang)s) "
              "ON CONFLICT DO NOTHING"),
    "reservations": (reservation_row,
                     "INSERT INTO reservations (id, reservation_id, user_id, club_id, sport, date, "
                     "time_start, time_end, court, status) VALUES (%(id)s, %(reservation_id)s, "
                     "%(user_id)s, %(club_id)s, %(sport)s, %(date)s, %(time_start)s, %(time_end)s, "
                     "%(court)s, %(status)s) ON CONFLICT DO NOTHING"),
    "match_registrations": (registration_row,
                            "INSERT INTO match_registrations (id, reservation_id, player_id, status, "
                            "registered_at) VALUES (%(id)s, %(reservation_id)s, %(player_id)s, "
                            "%(status)s, COALESCE(%(registered_at)s, now())) ON CONFLICT DO NOTHING"),
}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("src")
    parser.add_argument("dst")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    with psycopg.connect(args.src, row_factory=dict_row) as src:
        rows = {table: [convert(r) for r in src.execute(f"SELECT * FROM {table} ORDER BY id")]
                for table, (convert, _) in TABLES.items()}
        translations = src.execute("SELECT key, lang, text FROM translations ORDER BY key, lang").fetchall()

    for table, table_rows in rows.items():
        print(f"{table}: {len(table_rows)}")
    texts: dict[str, dict[str, str]] = {}
    for tr in translations:
        texts.setdefault(tr["key"], {})[tr["lang"]] = tr["text"]
    TRANSLATIONS_OUT.write_text(json.dumps(texts, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"translations: {len(texts)} keys -> {TRANSLATIONS_OUT}")
    if args.dry_run:
        return

    with psycopg.connect(args.dst) as dst, dst.cursor() as cur:
        for table, (_, insert) in TABLES.items():
            cur.executemany(insert, rows[table])
        for table in ("reservations", "match_registrations"):
            cur.execute(f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), "
                        f"COALESCE((SELECT MAX(id) FROM {table}), 1))")
    print("migrated")


if __name__ == "__main__":
    main()
```

- [ ] **Step 4: Run tests**

Run: `uv run pytest tests/test_migrate.py -v`
Expected: 3 passed

- [ ] **Step 5: Commit**

```bash
git add scripts/migrate_from_n8n.py tests/test_migrate.py
git commit -m "Add n8n to Neon migration script"
```

---

### Task 13: CI, deploy runbook, first deployment and cutover

Steps marked **(user)** need the owner's accounts or decisions. The executor prepares commands and waits.

**Files:**
- Create: `.github/workflows/ci.yml`, `.github/workflows/deploy.yml`, `docs/deploy.md`

**Interfaces:**
- Consumes: everything above. `scripts/db_init.py`, `scripts/build_lambda.py`, `scripts/set_webhook.py`, `scripts/migrate_from_n8n.py`, stack output `WebhookUrl`.

- [ ] **Step 1: CI workflows**

`.github/workflows/ci.yml`:

```yaml
name: ci
on:
  pull_request:
  push:
    branches: [main]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: astral-sh/setup-uv@v6
      - uses: actions/setup-node@v4
        with: {node-version: 22}
      - run: uv sync --locked
      - run: uv run ruff check
      - run: uv run ruff format --check
      - run: uv run pytest
```

`.github/workflows/deploy.yml`:

```yaml
name: deploy
on:
  push:
    tags: ["v*"]
permissions:
  id-token: write
  contents: read
jobs:
  deploy:
    runs-on: ubuntu-latest
    environment: prod
    steps:
      - uses: actions/checkout@v4
      - uses: astral-sh/setup-uv@v6
      - uses: actions/setup-node@v4
        with: {node-version: 22}
      - uses: aws-actions/configure-aws-credentials@v4
        with:
          role-to-assume: ${{ secrets.AWS_ROLE_ARN }}
          aws-region: eu-central-1
      - run: uv sync --locked
      - run: uv run pytest
      - run: uv run scripts/build_lambda.py
      - run: npx -y aws-cdk@2 deploy --require-approval never -c alarm_email=${{ vars.ALARM_EMAIL }}
```

(The Function URL is stable across deploys, so the webhook is set once at cutover, not on every deploy.)

- [ ] **Step 2: Write `docs/deploy.md`**

```markdown
# Deploy and cutover

## One-time setup
1. **AWS:** working credentials for the account (`aws sts get-caller-identity`), then
   `npx aws-cdk@2 bootstrap aws://<account>/eu-central-1`.
2. **Neon:** create project `badminton-bot` in AWS eu-central-1. Apply the schema with the **direct**
   URL: `uv run scripts/db_init.py "<direct url>"`. Create a branch `test` for
   `TEST_DATABASE_URL` (integration tests).
3. **Secrets** (pooled URL for the bot):
   ```sh
   aws ssm put-parameter --region eu-central-1 --type SecureString --name /badminton-bot/bot_token --value "<token from BotFather>"
   aws ssm put-parameter --region eu-central-1 --type SecureString --name /badminton-bot/webhook_secret --value "$(python -c 'import secrets;print(secrets.token_urlsafe(32))')"
   aws ssm put-parameter --region eu-central-1 --type SecureString --name /badminton-bot/database_url --value "<pooled url>"
   ```
4. **GitHub:** create the repo and push. Create an IAM OIDC provider for `token.actions.githubusercontent.com`
   and a role trusted for `repo:<owner>/badminton-bot:environment:prod` with permission to assume the
   CDK bootstrap roles (`cdk-*-deploy-role-*`, `cdk-*-file-publishing-role-*`). Store its ARN as secret
   `AWS_ROLE_ARN` and the alarm address as variable `ALARM_EMAIL` in environment `prod`.

## Deploy
`uv run scripts/build_lambda.py && npx aws-cdk@2 deploy -c alarm_email=<email>` (or push a `v*` tag).
Confirm the SNS subscription email once.

## Cutover
1. `uv run scripts/migrate_from_n8n.py "<LAN url>" "<Neon direct url>" --dry-run`, check counts, then run without `--dry-run`.
2. Invoke the refresh once: `aws lambda invoke --function-name <Refresh fn> /dev/stdout`; check `club_schedules` has 8 days.
3. Deactivate the n8n workflow with the Telegram trigger (otherwise n8n re-registers its webhook).
4. `uv run scripts/set_webhook.py <WebhookUrl>`.
5. Smoke test in Telegram: `/start`, `/help`, `/show`, `/show jutro`, `/show 05.10` (buttons), `/register` (log in, paste URL, message disappears, ✅), `/unreg`.

## Rollback
Re-activate the n8n Telegram trigger workflow. It registers its own webhook again.
```

- [ ] **Step 3: Commit**

```bash
git add .github docs/deploy.md
git commit -m "Add CI, tag deploy workflow and deploy runbook"
```

- [ ] **Step 4 (user): One-time setup**

Ask the user to do steps 1–4 of "One-time setup" in `docs/deploy.md` (AWS credentials are currently invalid on this machine, and the repo has no GitHub remote). Help with the commands, but the user enters tokens and passwords themselves.

- [ ] **Step 5: Integration tests against Neon**

Run: `TEST_DATABASE_URL="<test branch direct url>" uv run pytest -m integration -v`
Expected: 4 passed

- [ ] **Step 6 (user confirms): Deploy and cut over**

Follow "Deploy" and "Cutover" in `docs/deploy.md`. Get an explicit go from the user before `set_webhook.py`: it switches the live bot.

- [ ] **Step 7: Record the outcome**

Update the `## Status` section of `CLAUDE.md`: sub-project 1 is live on AWS; the next step is sub-project 2 (reservations). Commit.

```bash
git add CLAUDE.md
git commit -m "Platform core live on AWS"
```
