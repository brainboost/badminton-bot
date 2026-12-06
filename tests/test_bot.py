import asyncio
from types import SimpleNamespace as NS

import pytest
from aiogram.exceptions import TelegramBadRequest
from pydantic_ai.exceptions import FallbackExceptionGroup

from badminton_bot import bot, llm
from badminton_bot.rag import evals
from badminton_bot.rag.retrieve import Hit

ME = NS(id=42, username="blonia_bot")


async def _me():
    return ME


def message(text, chat="group", reply_from=None):
    reply = NS(from_user=NS(id=reply_from)) if reply_from else None
    return NS(text=text, chat=NS(type=chat), bot=NS(me=_me), reply_to_message=reply)


@pytest.mark.parametrize(
    ("msg", "expected"),
    [
        (message("hi", chat="private"), "hi"),
        (message("chatting among ourselves"), None),
        (message("@blonia_bot best grip?"), "best grip?"),
        (message("and smash?", reply_from=42), "and smash?"),
        (message("and smash?", reply_from=7), None),
    ],
)
async def test_question_only_when_addressed(msg, expected):
    assert await bot.question(msg) == expected


class FakeChatMessage:
    def __init__(self, text, reject_html=False):
        self.text, self.reject_html, self.replies = text, reject_html, []
        self.chat = NS(type="private", id=1)
        self.from_user = NS(language_code="en")
        self.bot = None

    async def reply(self, text, **kwargs):
        if self.reject_html and "parse_mode" not in kwargs:
            raise TelegramBadRequest(method=None, message="can't parse entities")
        self.replies.append((text, kwargs))

    async def answer(self, text, **kwargs):
        self.replies.append((text, kwargs))


class FakeDb:
    def __init__(self):
        self.added, self.upserted, self.closed, self.evals = [], [], False, []

    async def upsert_user(self, **row):
        self.upserted.append(row)
        return {**row, "memory_consent": True}

    async def activity(self, user_id, chat_id, kind, *, since=None, limit=5):
        return []

    async def booking_summary(self, user_id):
        return None

    async def add_activity(self, user_id, chat_id, kind, content, reply=None):
        self.added.append((user_id, chat_id, kind, content, reply))

    async def add_rag_eval(self, row):
        self.evals.append(row)

    async def close(self):
        self.closed = True


USER = {"id": 5, "memory_consent": True, "preferred_name": None, "level": None}


@pytest.fixture
def llm_says(monkeypatch):
    class NoTyping:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            pass

        async def __aexit__(self, *exc):
            pass

    monkeypatch.setattr(bot, "ChatActionSender", NS(typing=NoTyping))

    def install(reply):
        async def answer(text, model, deps, now, **kwargs):
            install.deps = deps
            if isinstance(reply, BaseException):
                raise reply
            return reply if isinstance(reply, llm.Answer) else llm.Answer(text=reply)

        monkeypatch.setattr(bot.llm, "answer", answer)

    return install


async def test_chat_reply_markdown_becomes_html(llm_says):
    llm_says("**Groq** is fast & free")
    msg = FakeChatMessage("free LLMs?")
    await bot.chat(msg, llm_model=None, db=FakeDb(), user=USER)
    assert msg.replies == [("<b>Groq</b> is fast &amp; free", {})]


HIT = Hit(11, 1, "d", "Laws", "9", 1, "Serve below the waist.", 0.9)


async def test_chat_appends_low_confidence_footer(llm_says):
    llm_says(llm.Answer(text="Maybe 1.15 m.", low_confidence=True))
    db, msg = FakeDb(), FakeChatMessage("service height?")
    await bot.chat(msg, llm_model=None, db=db, user=USER)
    footer = "⚠️ Low confidence: the club's documents only partly support this answer."
    assert msg.replies[0][0] == "Maybe 1.15 m.\n\n" + footer
    assert db.added[0][4] == "Maybe 1.15 m."  # history keeps the answer without the footer


async def test_chat_records_eval_after_reply_in_log_mode(llm_says, monkeypatch):
    llm_says(llm.Answer(text="ans", hits=[HIT], topic="rules", model_name="m1"))
    db, msg = FakeDb(), FakeChatMessage("service height?")

    async def judge(workers, question, hits, topic, answer):
        assert msg.replies  # the user already has the reply
        assert (question, [h.chunk_id for h in hits], topic, answer) == (
            "service height?",
            [11],
            "rules",
            "ans",
        )
        return evals.Scores(0.7, 0.8, 0.9, "ok", top_relevance=0.9)

    monkeypatch.setattr(bot.evals, "judge", judge)
    workers = object()
    await bot.chat(msg, llm_model=None, db=db, user=USER, workers=workers, rag_eval="log")
    assert llm_says.deps.workers is workers  # the search tool is offered only with workers
    (row,) = db.evals
    assert row["chunk_ids"] == [11] and row["answer_model"] == "m1" and row["status"] == "ok"
    assert row["retried"] is False and row["latency_ms"] >= 0


async def test_chat_records_nothing_when_off_or_no_hits(llm_says):
    llm_says(llm.Answer(text="ans", hits=[HIT], topic="rules"))
    db = FakeDb()
    await bot.chat(FakeChatMessage("q"), llm_model=None, db=db, user=USER, rag_eval="off")
    llm_says("plain")
    await bot.chat(FakeChatMessage("q"), llm_model=None, db=db, user=USER, rag_eval="log")
    assert db.evals == []


async def test_chat_eval_failure_does_not_break_reply(llm_says, monkeypatch):
    llm_says(llm.Answer(text="ans", hits=[HIT], topic="rules"))

    async def judge(*args):
        raise RuntimeError("boom")

    monkeypatch.setattr(bot.evals, "judge", judge)
    db, msg = FakeDb(), FakeChatMessage("q")
    await bot.chat(msg, llm_model=None, db=db, user=USER, workers=object(), rag_eval="log")
    assert msg.replies == [("ans", {})] and db.evals == []


async def test_chat_debug_tagline_judges_once_before_replying(llm_says, monkeypatch):
    llm_says(llm.Answer(text="ans", hits=[HIT], topic="rules", model_name="m1"))
    db, msg = FakeDb(), FakeChatMessage("q")
    judged = []

    async def judge(*args):
        assert not msg.replies  # debug: scores are needed for the reply itself
        judged.append(args)
        return evals.Scores(None, 0.33, 0.59, "low", top_relevance=0.9)

    monkeypatch.setattr(bot.evals, "judge", judge)
    await bot.chat(
        msg, llm_model=None, db=db, user=USER, workers=object(), rag_eval="log", rag_debug=True
    )
    shown = msg.replies[0][0]
    assert shown.startswith("ans\n\n🔎 RAG low · grounded 0.33") and "📄 #11 0.90 Laws › 9" in shown
    assert db.added[0][4] == "ans"  # history keeps the answer without the tagline
    assert len(judged) == 1 and db.evals[0]["status"] == "low"  # recorded with the same scores


async def test_chat_debug_tagline_without_search(llm_says):
    llm_says(llm.Answer(text="hi", model_name="m1"))
    msg = FakeChatMessage("hello")
    await bot.chat(msg, llm_model=None, db=FakeDb(), user=USER, rag_debug=True)
    assert "🔎 RAG: no search · m1" in msg.replies[0][0]


async def test_chat_reply_falls_back_to_raw_text(llm_says):
    llm_says("**Groq**")
    msg = FakeChatMessage("free LLMs?", reject_html=True)
    await bot.chat(msg, llm_model=None, db=FakeDb(), user=USER)
    assert msg.replies == [("**Groq**", {"parse_mode": None})]


async def test_chat_saves_the_turn_after_the_reply(llm_says):
    llm_says("**Groq**")
    db, msg = FakeDb(), FakeChatMessage("free LLMs?")
    await bot.chat(msg, llm_model=None, db=db, user=USER)
    assert msg.replies and db.added == [(5, 1, "chat", "free LLMs?", "**Groq**")]


async def test_chat_answers_when_history_fails_to_load(llm_says, monkeypatch):
    llm_says("ok")

    async def broken(*args):
        raise OSError("Neon down")

    monkeypatch.setattr(bot.history, "load", broken)
    msg = FakeChatMessage("hi")
    await bot.chat(msg, llm_model=None, db=FakeDb(), user=USER)
    assert msg.replies == [("ok", {})]


async def test_llm_failure_saves_nothing(llm_says):
    llm_says(FallbackExceptionGroup("all failed", [ValueError("429")]))
    db, msg = FakeDb(), FakeChatMessage("hi")
    await bot.chat(msg, llm_model=None, db=db, user=USER)
    assert db.added == [] and "AI providers" in msg.replies[0][0]


async def test_db_middleware_upserts_user_and_closes(monkeypatch):
    db = FakeDb()

    async def connect(url):
        assert url == "postgresql://x"
        return db

    monkeypatch.setattr(bot.Db, "connect", staticmethod(connect))
    seen = {}

    async def handler(event, data):
        seen.update(data)

    tg_user = NS(id=5, username="ola", full_name="Ola K", language_code="pl")
    data = {
        "database_url": "postgresql://x",
        "event_from_user": tg_user,
        "event_chat": NS(id=99, type="group"),
    }
    await bot.DbMiddleware()(handler, None, data)
    assert db.upserted == [
        {"id": 5, "chat_id": None, "user_name": "ola", "full_name": "Ola K", "lang": "pl"}
    ]
    assert seen["db"] is db and seen["user"]["id"] == 5 and db.closed


async def test_command_log_saves_the_command_line():
    db = FakeDb()

    async def handler(event, data):
        return "handled"

    message = NS(text="/show jutro", chat=NS(id=3))
    out = await bot.CommandLog()(handler, message, {"db": db, "user": USER})
    assert out == "handled"
    assert db.added == [(5, 3, "command", "/show jutro", None)]


# --- consent onboarding, /start, /memory, /forgetme ---------------------------------------


class Msg:
    def __init__(self, text="", chat="private", first_name="Kasia"):
        self.text, self.answers = text, []
        self.chat = NS(type=chat, id=10)
        self.from_user = NS(id=5, first_name=first_name, language_code="en")
        self.reply_to_message = None
        self.bot = NS(me=_me)

    async def answer(self, text, **kwargs):
        self.answers.append((text, kwargs))

    async def reply(self, text, **kwargs):
        self.answers.append((text, kwargs))


class Callback:
    def __init__(self, data, first_name="Kasia"):
        self.data, self.answered = data, False
        self.from_user = NS(id=5, first_name=first_name, language_code="en")
        self.message = Msg(first_name=first_name)

    async def answer(self, *args, **kwargs):
        self.answered = True


class ProfileDb(FakeDb):
    def __init__(self, **user):
        super().__init__()
        self.user = {
            "id": 5,
            "memory_consent": None,
            "preferred_name": None,
            "level": None,
            "onboarding": None,
            **user,
        }
        self.updates, self.forgotten = [], []

    async def update_user(self, user_id, **fields):
        self.updates.append(fields)
        self.user.update(fields)
        return dict(self.user)

    async def activity_count(self, user_id):
        return 12

    async def delete_reservations(self, user_id):
        self.reservations_deleted = [user_id]

    async def delete_player_data(self, user_id):
        self.player_data_deleted = [user_id]

    async def forget_user(self, user_id):
        self.forgotten.append(user_id)


def buttons(answer):
    markup = answer[1].get("reply_markup")
    return [b.callback_data for row in markup.inline_keyboard for b in row] if markup else []


def labels(answer):
    return [b.text for row in answer[1]["reply_markup"].inline_keyboard for b in row]


async def test_start_asks_consent_only_while_unanswered():
    db = ProfileDb()
    msg = Msg("/start")
    await bot.start(msg, db=db, user=db.user)
    assert "Kasia" in msg.answers[0][0]
    assert buttons(msg.answers[-1]) == ["consent:yes", "consent:no"]
    answered = Msg("/start")
    await bot.start(answered, db=db, user={**db.user, "memory_consent": False})
    assert all(not buttons(a) for a in answered.answers)


async def test_consent_yes_asks_for_name_with_telegram_name_button():
    db, cb = ProfileDb(), Callback("consent:yes")
    await bot.consent(cb, db=db, user=db.user)
    assert cb.answered
    assert db.updates == [{"memory_consent": True, "onboarding": "name"}]
    (question,) = cb.message.answers
    assert buttons(question) == ["name:keep"] and "Kasia" in labels(question)[0]


async def test_consent_yes_twice_asks_for_the_name_once():
    db = ProfileDb()
    prompts = []
    for _ in range(2):
        cb = Callback("consent:yes")
        await bot.consent(cb, db=db, user=db.user)
        assert cb.answered
        prompts += cb.message.answers
    assert len(prompts) == 1


async def test_consent_no_stores_nothing_else():
    db, cb = ProfileDb(), Callback("consent:no")
    await bot.consent(cb, db=db, user=db.user)
    assert db.forgotten == [5] and db.updates == []
    assert "won't remember" in cb.message.answers[0][0]


async def test_typed_name_is_cut_stored_and_echoed_escaped():
    db = ProfileDb(memory_consent=True, onboarding="name")
    msg = Msg("<b>Kasia & co</b>" + "x" * 100)
    await bot.typed_name(msg, db=db, user=db.user)
    stored = db.updates[-1]["preferred_name"]
    assert len(stored) == 64 and db.updates[-1]["onboarding"] is None
    text = msg.answers[0][0]
    assert "&lt;b&gt;Kasia &amp; co&lt;/b&gt;" in text and "<b>Kasia" not in text
    assert buttons(msg.answers[0]) == [f"level:{n}" for n in range(1, 6)]


def test_commands_are_not_taken_as_a_name():
    waiting = {"memory_consent": True, "onboarding": "name"}
    assert bot.waiting_for_name(Msg("Kasia"), waiting)
    assert not bot.waiting_for_name(Msg("/show tomorrow"), waiting)
    assert not bot.waiting_for_name(Msg("Kasia", chat="group"), waiting)
    assert not bot.waiting_for_name(Msg("Kasia"), {**waiting, "onboarding": None})


async def test_name_keep_uses_telegram_first_name():
    db = ProfileDb(memory_consent=True, onboarding="name")
    cb = Callback("name:keep", first_name="Ola")
    await bot.name_keep(cb, db=db, user=db.user)
    assert db.updates[-1] == {"preferred_name": "Ola", "onboarding": None}


async def test_level_saved_with_consent_and_ignored_without():
    db = ProfileDb(memory_consent=True, preferred_name="Ola")
    cb = Callback("level:3")
    await bot.level(cb, db=db, user=db.user)
    assert db.updates == [{"level": 3}] and "Ola" in cb.message.answers[0][0]
    stale = ProfileDb(memory_consent=False)
    cb = Callback("level:3")
    await bot.level(cb, db=stale, user=stale.user)
    assert stale.updates == [] and "don't keep any memory" in cb.message.answers[0][0]
    assert cb.answered


async def test_memory_lists_what_is_stored():
    db = ProfileDb(memory_consent=True, preferred_name="<Ola>", level=2)
    msg = Msg("/memory")
    await bot.memory(msg, db=db, user=db.user)
    text = msg.answers[0][0]
    assert "&lt;Ola&gt;" in text and "Level: 2" in text and "12" in text


async def test_memory_without_consent_offers_it_again():
    db = ProfileDb(memory_consent=False)
    msg = Msg("/memory")
    await bot.memory(msg, db=db, user=db.user)
    assert "don't keep any memory" in msg.answers[0][0]
    assert buttons(msg.answers[-1]) == ["consent:yes", "consent:no"]


class State:
    def __init__(self):
        self.deleted = []

    def delete_token(self, user_id):
        self.deleted.append("token")

    def delete_login(self, user_id):
        self.deleted.append("login")


async def test_forgetme_wipes_everything():
    db = ProfileDb(memory_consent=True)
    msg = Msg("/forgetme")
    store = State()
    await bot.forgetme(msg, db=db, user=db.user, store=store)
    assert db.forgotten == [5] and "erased" in msg.answers[0][0]
    assert store.deleted == ["token", "login"] and db.reservations_deleted == [5]
    assert db.player_data_deleted == [5]  # votes, sign-ups, polls they organized


async def test_first_private_message_asks_consent_once(llm_says):
    llm_says("hi")
    db = ProfileDb()
    first = Msg("hello")
    await bot.chat(first, llm_model=None, db=db, user=db.user)
    assert buttons(first.answers[-1]) == ["consent:yes", "consent:no"]
    assert db.user["onboarding"] == "consent"
    second = Msg("again")
    await bot.chat(second, llm_model=None, db=db, user=db.user)
    assert all(not buttons(a) for a in second.answers)


async def test_group_never_gets_the_consent_prompt(llm_says):
    llm_says("hi")
    db = ProfileDb()
    msg = Msg("@blonia_bot hello", chat="group")
    await bot.chat(msg, llm_model=None, db=db, user=db.user)
    assert msg.answers and all(not buttons(a) for a in msg.answers)
    assert db.updates == [] and db.added == []


async def test_forgetme_is_not_logged_after_erasing():
    db = ProfileDb(memory_consent=True)
    msg = Msg("/forgetme")
    data = {"db": db, "user": dict(db.user)}

    async def handler(event, d):
        await bot.forgetme(event, db=d["db"], user=d["user"], store=None)

    await bot.CommandLog()(handler, msg, data)
    assert db.forgotten == [5] and db.added == []


async def test_stale_yes_does_not_restart_onboarding():
    db = ProfileDb(memory_consent=True, preferred_name="Kasia", level=3)
    cb = Callback("consent:yes")
    await bot.consent(cb, db=db, user=db.user)
    assert cb.answered and cb.message.answers == [] and db.updates == []


async def test_stale_name_keep_does_not_overwrite_custom_name():
    db = ProfileDb(memory_consent=True, preferred_name="Kasia K", onboarding=None)
    cb = Callback("name:keep", first_name="Katarzyna")
    await bot.name_keep(cb, db=db, user=db.user)
    assert cb.answered and db.updates == []


async def test_later_no_erases_what_was_stored():
    db = ProfileDb(memory_consent=True, preferred_name="Kasia", level=3)
    cb = Callback("consent:no")
    await bot.consent(cb, db=db, user=db.user)
    assert db.forgotten == [5]


async def test_consent_prompt_comes_before_log_mode_judging(llm_says, monkeypatch):
    llm_says(llm.Answer(text="ans", hits=[HIT], topic="rules"))
    db, msg = ProfileDb(), Msg("service height?")

    async def judge(*args):
        assert buttons(msg.answers[-1]) == ["consent:yes", "consent:no"]
        return evals.Scores(0.7, 0.8, 0.9, "ok")

    monkeypatch.setattr(bot.evals, "judge", judge)
    await bot.chat(msg, llm_model=None, db=db, user=db.user, workers=object(), rag_eval="log")
    assert len(db.evals) == 1


async def test_latency_covers_answer_and_judge_not_telegram(llm_says, monkeypatch):
    llm_says(llm.Answer(text="ans", hits=[HIT], topic="rules"))

    class SlowReply(FakeChatMessage):
        async def reply(self, text, **kwargs):
            await asyncio.sleep(0.3)

    async def judge(*args):
        return evals.Scores(0.7, 0.8, 0.9, "ok")

    monkeypatch.setattr(bot.evals, "judge", judge)
    db = FakeDb()
    await bot.chat(
        SlowReply("q"), llm_model=None, db=db, user=USER, workers=object(), rag_eval="log"
    )
    assert db.evals[0]["latency_ms"] < 200


# --- /rag (admins) -------------------------------------------------------------------------


class DocsDb(FakeDb):
    def __init__(self, docs):
        super().__init__()
        self.docs = docs

    async def documents(self):
        return self.docs


DOC = {
    "name": "Laws <v5>.pdf",
    "title": "Laws & co",
    "kind": "structured",
    "language": "en",
    "chunks": 26,
    "created": __import__("datetime").datetime(2026, 11, 2, 12, 0),
}


async def test_rag_list_for_admin_escapes_html():
    msg = Msg("/rag list")
    await bot.rag_command(msg, NS(args="list"), DocsDb([DOC]), admin_ids=frozenset({5}))
    ((text, _),) = msg.answers
    assert "<b>Laws &amp; co</b> · 26 chunks · structured · en · 2026-11-02" in text
    assert "<code>Laws &lt;v5&gt;.pdf</code>" in text


async def test_rag_silent_for_non_admin_usage_for_unknown_sub():
    msg = Msg("/rag list")
    await bot.rag_command(msg, NS(args="list"), DocsDb([DOC]), admin_ids=frozenset({7}))
    assert msg.answers == []
    await bot.rag_command(msg, NS(args=None), DocsDb([]), admin_ids=frozenset({5}))
    await bot.rag_command(msg, NS(args="list"), DocsDb([]), admin_ids=frozenset({5}))
    assert [a[0] for a in msg.answers] == [bot.RAG_USAGE, "No documents ingested."]


def test_documents_pages_split_under_telegram_limit():
    from datetime import datetime

    from badminton_bot.bot import PAGE_LIMIT, documents_pages

    doc = {
        "name": "n" * 100,
        "title": "t" * 100,
        "kind": "structured",
        "language": "en",
        "chunks": 3,
        "created": datetime(2026, 11, 29),
    }
    pages = documents_pages([doc] * 60)
    assert len(pages) > 1 and all(len(p) < 4096 for p in pages)
    assert max(len(p) for p in pages) < PAGE_LIMIT + 100
    assert documents_pages([]) == ["No documents ingested."]


def test_to_html_fixes_nested_bold_italic_and_tables():
    from badminton_bot.bot import to_html

    out = to_html(
        "***let*** replay\n\n| Doc | Law |\n|---|---|\n| **v5** | 14.2.4 |\n\n**Result:** ok"
    )
    assert "<b>let</b>" in out and "<i>" not in out
    assert "|" not in out and "• <b>v5</b> · 14.2.4" in out
    assert "<b>Result:</b> ok" in out
