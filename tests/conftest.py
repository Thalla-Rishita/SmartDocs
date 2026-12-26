"""Test fixtures: the Flask app wired to in-memory stand-ins for S3 and DynamoDB.

No test touches AWS. The fake DynamoDB table deliberately returns one item per
page and scrambles map key order, because the real service does both.
"""
from __future__ import annotations

import io
import shutil
import sys
from decimal import Decimal
from pathlib import Path

import pytest
from botocore.exceptions import ClientError
from flask.testing import FlaskClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app as app_module  # noqa: E402
import app_aws  # noqa: E402
import extraction  # noqa: E402


def _as_dynamodb(value):
    """Mimic DynamoDB's storage: numbers come back as Decimal, map keys unordered."""
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    if isinstance(value, dict):
        return {key: _as_dynamodb(value[key]) for key in sorted(value, reverse=True)}
    if isinstance(value, list):
        return [_as_dynamodb(item) for item in value]
    return value


class FakeUsers:
    def __init__(self):
        self.items = {}

    def put_item(self, Item, ConditionExpression=None):
        if Item["email"] in self.items:
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "PutItem")
        self.items[Item["email"]] = _as_dynamodb(Item)

    def get_item(self, Key, ConsistentRead=False):
        item = self.items.get(Key["email"])
        return {"Item": dict(item)} if item else {}

    def update_item(self, Key, UpdateExpression, ExpressionAttributeValues=None, ExpressionAttributeNames=None, **kwargs):
        item = self.items[Key["email"]]
        _apply_update(item, UpdateExpression, ExpressionAttributeValues or {}, ExpressionAttributeNames or {})


class FakeDocuments:
    def __init__(self):
        self.items = {}
        self.pages_served = 0

    def put_item(self, Item, ConditionExpression=None):
        self.items[(Item["tenant_id"], Item["document_key"])] = _as_dynamodb(Item)

    def get_item(self, Key, ConsistentRead=False):
        item = self.items.get((Key["tenant_id"], Key["document_key"]))
        return {"Item": dict(item)} if item else {}

    def query(self, **kwargs):
        tenant = kwargs["ExpressionAttributeValues"][":tenant"]
        items = sorted((v for (t, _), v in self.items.items() if t == tenant), key=lambda v: v["document_key"], reverse=True)
        start = kwargs.get("ExclusiveStartKey", {}).get("offset", 0)
        self.pages_served += 1
        page = {"Items": [dict(item) for item in items[start:start + 1]]}
        if start + 1 < len(items):
            page["LastEvaluatedKey"] = {"offset": start + 1}
        return page

    def update_item(self, Key, UpdateExpression, ExpressionAttributeValues=None, ConditionExpression=None,
                    ExpressionAttributeNames=None, **kwargs):
        key = (Key["tenant_id"], Key["document_key"])
        if key not in self.items:
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")
        _apply_update(self.items[key], UpdateExpression, ExpressionAttributeValues or {}, ExpressionAttributeNames or {})

    def delete_item(self, Key, **kwargs):
        self.items.pop((Key["tenant_id"], Key["document_key"]), None)


def _apply_update(item, expression, values, names=None):
    """Support the 'SET a=:a, #b=:b' form the app uses."""
    body = expression.split("SET", 1)[1]
    for assignment in body.split(","):
        if "=" not in assignment:
            continue
        name, placeholder = (part.strip() for part in assignment.split("=", 1))
        name = (names or {}).get(name, name)
        if placeholder in values:
            item[name] = _as_dynamodb(values[placeholder])


class FakeS3:
    def __init__(self):
        self.objects = {}

    def put_object(self, Bucket, Key, Body, **kwargs):
        self.objects[Key] = Body

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self.objects[Key]), "ContentType": "application/octet-stream"}

    def delete_object(self, Bucket, Key):
        self.objects.pop(Key, None)

    def generate_presigned_url(self, operation, Params=None, ExpiresIn=0):
        return f"https://example.invalid/{Params['Key']}?expires={ExpiresIn}"


@pytest.fixture
def aws(monkeypatch):
    users, documents, s3 = FakeUsers(), FakeDocuments(), FakeS3()
    monkeypatch.setattr(app_aws, "users_table", users)
    monkeypatch.setattr(app_aws, "documents_table", documents)
    monkeypatch.setattr(app_aws, "s3", s3)
    monkeypatch.setattr(app_aws, "S3_BUCKET", "test-bucket")
    return type("Aws", (), {"users": users, "documents": documents, "s3": s3})


class CsrfClient(FlaskClient):
    """A browser-like client: POSTs carry the session's CSRF token unless csrf=False."""

    def post(self, *args, csrf=True, **kwargs):
        if csrf:
            self.get("/login")  # like a browser, load a page first so a token exists
            with self.session_transaction() as current:
                token = current.get("csrf_token", "")
            data = dict(kwargs.get("data") or {})
            data.setdefault("csrf_token", token)
            kwargs["data"] = data
        return super().post(*args, **kwargs)


@pytest.fixture
def client(aws):
    app_module.app.config["TESTING"] = True
    app_module.app.test_client_class = CsrfClient
    return app_module.app.test_client()


@pytest.fixture
def user(client):
    """A signed-up, logged-in user."""
    client.post("/signup", data={"name": "Tess", "email": "tess@example.com", "password": "password1"})
    client.post("/login", data={"email": "tess@example.com", "password": "password1"})  # sign-up does not log in
    return {"email": "tess@example.com", "password": "password1"}


def has_tesseract() -> bool:
    cmd = extraction.pytesseract.pytesseract.tesseract_cmd
    return bool(shutil.which(cmd) or Path(cmd).exists())


needs_tesseract = pytest.mark.skipif(not has_tesseract(), reason="Tesseract OCR is not installed")
