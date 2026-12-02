"""
SecureShip against an emulated DynamoDB (moto).

The other tests run on the in-memory sample data, which cannot tell whether the
boto3 calls themselves are right: condition expressions, reserved attribute
names, what happens when another writer acts between two of our calls. These
tests use moto, which implements DynamoDB's API semantics in process, so they
exercise the real code path without an AWS account.

Run: pytest apps/secureship/tests -q   (skipped automatically if moto is absent)
"""
import os
import sys

import pytest

moto = pytest.importorskip("moto")
import boto3  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import main  # noqa: E402

client = TestClient(main.app)
SHIP = {"ship_id": "ship-a", "name": "SS A", "status": "active", "cargo": "grain"}


@pytest.fixture
def table(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-south-1")
    with moto.mock_aws():
        created = boto3.resource("dynamodb", region_name="ap-south-1").create_table(
            TableName="ships-test",
            KeySchema=[{"AttributeName": "ship_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "ship_id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        monkeypatch.setattr(main, "get_dynamodb_table", lambda: created)
        yield created


class _AnotherWriter:
    """Wraps the table so a second client acts at the worst possible moment.

    If our request reads the item first, the other writer acts right after that
    read. If our request goes straight to a write, the other writer acts just
    before it. Either way the other change lands between our read (if any) and our
    write, which is the interleaving that loses updates.
    """

    def __init__(self, table, act):
        self._table, self._act, self._done = table, act, False

    def _other_writer_acts(self):
        if not self._done:
            self._done = True
            self._act(self._table)

    def get_item(self, **kwargs):
        result = self._table.get_item(**kwargs)
        self._other_writer_acts()
        return result

    def put_item(self, **kwargs):
        self._other_writer_acts()
        return self._table.put_item(**kwargs)

    def update_item(self, **kwargs):
        self._other_writer_acts()
        return self._table.update_item(**kwargs)

    def __getattr__(self, name):
        return getattr(self._table, name)


def _stored(table, ship_id="ship-a"):
    return table.get_item(Key={"ship_id": ship_id}).get("Item")


def test_create_then_read_back(table):
    assert client.post("/api/v1/ships", json=SHIP).status_code == 200
    assert client.get("/api/v1/ships/ship-a").json()["cargo"] == "grain"


def test_create_refuses_to_overwrite_an_existing_ship(table):
    """Audit F11: POST was an unconditional PutItem, a silent upsert."""
    assert client.post("/api/v1/ships", json=SHIP).status_code == 200
    assert client.post("/api/v1/ships", json=dict(SHIP, cargo="coal")).status_code == 409
    assert _stored(table)["cargo"] == "grain"


def test_an_update_does_not_revert_a_concurrent_change(table, monkeypatch):
    """Audit F11: read, merge, then a full PutItem wrote the stale cargo back."""
    table.put_item(Item=SHIP)

    def change_cargo(t):
        t.update_item(Key={"ship_id": "ship-a"}, UpdateExpression="SET cargo = :c",
                      ExpressionAttributeValues={":c": "changed-by-another-client"})

    monkeypatch.setattr(main, "get_dynamodb_table", lambda: _AnotherWriter(table, change_cargo))
    response = client.put("/api/v1/ships/ship-a", json={"status": "docked"})
    assert response.status_code == 200
    item = _stored(table)
    assert item["status"] == "docked"
    assert item["cargo"] == "changed-by-another-client"


def test_an_update_does_not_resurrect_a_deleted_ship(table, monkeypatch):
    """Audit F11: a delete between our read and our PutItem used to be undone."""
    table.put_item(Item=SHIP)
    monkeypatch.setattr(main, "get_dynamodb_table",
                        lambda: _AnotherWriter(table, lambda t: t.delete_item(Key={"ship_id": "ship-a"})))
    assert client.put("/api/v1/ships/ship-a", json={"status": "docked"}).status_code == 404
    assert _stored(table) is None


def test_updating_or_deleting_a_missing_ship_is_404(table):
    assert client.put("/api/v1/ships/ghost", json={"status": "docked"}).status_code == 404
    assert client.delete("/api/v1/ships/ghost").status_code == 404


def test_delete_removes_the_ship(table):
    table.put_item(Item=SHIP)
    assert client.delete("/api/v1/ships/ship-a").status_code == 200
    assert _stored(table) is None
