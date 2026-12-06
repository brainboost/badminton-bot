import boto3
from moto import mock_aws

from badminton_bot import config


def test_load_reads_ssm_and_env(monkeypatch):
    monkeypatch.setenv("SSM_PREFIX", "/badminton-bot")
    monkeypatch.setenv("TABLE_NAME", "tbl")
    with mock_aws():
        ssm = boto3.client("ssm")
        for name, value in [
            ("bot_token", "123:abc"),
            ("webhook_secret", "s3cret"),
            ("database_url", "postgresql://x"),
        ]:
            ssm.put_parameter(Name=f"/badminton-bot/{name}", Value=value, Type="SecureString")
        config.load.cache_clear()
        cfg = config.load()
    config.load.cache_clear()
    assert cfg == config.Config("123:abc", "s3cret", "postgresql://x", "tbl")


def test_load_reads_optional_openrouter_key(monkeypatch):
    monkeypatch.setenv("SSM_PREFIX", "/badminton-bot")
    with mock_aws():
        ssm = boto3.client("ssm")
        for name in ("bot_token", "webhook_secret", "database_url", "openrouter_api_key"):
            ssm.put_parameter(Name=f"/badminton-bot/{name}", Value=name, Type="SecureString")
        config.load.cache_clear()
        cfg = config.load()
    config.load.cache_clear()
    assert cfg.openrouter_api_key == "openrouter_api_key"


def _load_with(monkeypatch, extra: dict[str, str]) -> config.Config:
    monkeypatch.setenv("SSM_PREFIX", "/badminton-bot")
    with mock_aws():
        ssm = boto3.client("ssm")
        for name, value in {
            "bot_token": "t",
            "webhook_secret": "w",
            "database_url": "d",
            **extra,
        }.items():
            ssm.put_parameter(Name=f"/badminton-bot/{name}", Value=value, Type="SecureString")
        config.load.cache_clear()
        cfg = config.load()
    config.load.cache_clear()
    return cfg


def test_load_reads_cloudflare_and_rag_eval(monkeypatch):
    cfg = _load_with(
        monkeypatch,
        {"cloudflare_account_id": "acc", "cloudflare_api_token": "tok", "rag_eval": "feedback"},
    )
    assert (cfg.cloudflare_account_id, cfg.cloudflare_api_token, cfg.rag_eval) == (
        "acc",
        "tok",
        "feedback",
    )


def test_rag_eval_defaults_to_log(monkeypatch):
    assert _load_with(monkeypatch, {}).rag_eval == "log"
    assert _load_with(monkeypatch, {"rag_eval": "bogus"}).rag_eval == "log"


def test_poll_chat_id(monkeypatch):
    assert _load_with(monkeypatch, {}).poll_chat_id == 0
    assert _load_with(monkeypatch, {"poll_chat_id": "-100123"}).poll_chat_id == -100123
    # A typo in this optional parameter must not take the whole bot down.
    for bad in ("@mygroup", "--5", "-", "1.5"):
        assert _load_with(monkeypatch, {"poll_chat_id": bad}).poll_chat_id == 0


def test_admin_ids_parsed(monkeypatch):
    assert _load_with(monkeypatch, {}).admin_ids == frozenset()
    assert _load_with(monkeypatch, {"admin_ids": "123, 456,x"}).admin_ids == {123, 456}


def test_cloudflare_fallbacks_in_order_skipping_incomplete_pairs(monkeypatch):
    extra = {
        "cloudflare_account_id_1": "a1",
        "cloudflare_api_token_1": "t1",
        "cloudflare_account_id_2": "a2",  # no token: skipped
        "cloudflare_account_id_3": "a3",
        "cloudflare_api_token_3": "t3",
    }
    assert _load_with(monkeypatch, extra).cloudflare_fallbacks == (("a1", "t1"), ("a3", "t3"))
    assert _load_with(monkeypatch, {}).cloudflare_fallbacks == ()


def test_liquid_api_key_optional(monkeypatch):
    assert _load_with(monkeypatch, {}).liquid_api_key == ""
    assert _load_with(monkeypatch, {"liquid_api_key": "lq"}).liquid_api_key == "lq"


def test_club_and_sport_default_to_blonia_badminton(monkeypatch):
    cfg = _load_with(monkeypatch, {})
    assert (cfg.default_club_id, cfg.default_sport) == (
        "958662f0-0bd2-4fdc-8bef-bb2d69761adb",
        "badminton",
    )


def test_club_and_sport_can_be_overridden(monkeypatch):
    cfg = _load_with(monkeypatch, {"default_club_id": "club-2", "default_sport": "padel"})
    assert (cfg.default_club_id, cfg.default_sport) == ("club-2", "padel")
