import time


def test_first_seen_once(state):
    assert state.first_seen(1) is True
    assert state.first_seen(1) is False
    assert state.first_seen(2) is True


def test_pending_is_single_use(state):
    pid = state.add_pending(
        user_id=7, chat_id=-100, command="show", payload={"dates": ["2026-10-05"]}
    )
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
    table.put_item(
        Item={
            "pk": "conf#old",
            "sk": "-",
            "user_id": 7,
            "payload": "{}",
            "command": "show",
            "expires_at": int(time.time()) - 1,
        }
    )
    assert state.take_pending("old", 7) is None


def test_token_roundtrip_and_expiry(state, table):
    assert state.get_token(7) is None
    state.put_token(7, "jwt", int(time.time()) + 60)
    assert state.get_token(7) == "jwt"
    state.delete_token(7)
    assert state.get_token(7) is None
    table.put_item(
        Item={"pk": "tt#8", "sk": "-", "access_token": "old", "expires_at": int(time.time()) - 1}
    )
    assert state.get_token(8) is None


def test_login_roundtrip(state):
    state.put_login(7, verifier="v", state="s")
    login = state.get_login(7)
    assert (login["verifier"], login["state"]) == ("v", "s")
    state.delete_login(7)
    assert state.get_login(7) is None


def test_newest_login_and_its_command_win(state):
    state.put_login(7, verifier="v1", state="s1", command="list")
    state.put_login(7, verifier="v2", state="s2", command="book fri 18-20 1")
    login = state.get_login(7)
    assert (login["state"], login["command"]) == ("s2", "book fri 18-20 1")
