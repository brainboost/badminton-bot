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
