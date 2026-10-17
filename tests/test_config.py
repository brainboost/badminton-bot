import boto3
from moto import mock_aws

from badminton_bot import config


def test_load_reads_ssm_and_env(monkeypatch):
    monkeypatch.setenv("SSM_PREFIX", "/badminton-bot")
    monkeypatch.setenv("TABLE_NAME", "tbl")
    monkeypatch.setenv("QUEUE_URL", "https://sqs/q.fifo")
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
    assert cfg == config.Config("123:abc", "s3cret", "postgresql://x", "tbl", "https://sqs/q.fifo")
