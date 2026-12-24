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
        # TTL deletion is lazy (a few days), so check expiry on read.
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
        self._put(
            f"conf#{pending_id}",
            int(time.time()) + PENDING_TTL,
            user_id=user_id,
            chat_id=chat_id,
            command=command,
            payload=json.dumps(payload),
        )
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

    def put_login(self, user_id: int, *, verifier: str, state: str, command: str = "") -> None:
        """`command` waits for this login and runs after it; the newest login replaces older ones."""
        self._put(
            f"login#{user_id}",
            int(time.time()) + PENDING_TTL,
            verifier=verifier,
            state=state,
            command=command,
        )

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
