import asyncio
import json
import selectors
import sys
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

from badminton_bot.state import State

if sys.platform == "win32":
    # psycopg async can't use Windows' default Proactor loop; Linux (CI, Lambda) is unaffected.
    # Defined only here: pytest-asyncio rejects a hook that returns None.
    def pytest_asyncio_loop_factories(config, item):
        return {"selector": lambda: asyncio.SelectorEventLoop(selectors.SelectSelector())}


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


FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def schedule_response():
    return json.loads((FIXTURES / "schedule_blonia_2026-10-08.json").read_text("utf-8"))
