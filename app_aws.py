"""AWS storage helpers for SmartDocs (S3 and DynamoDB only; OCR runs locally).

Credentials are provided by the standard boto3 credential chain. On EC2, attach
an instance profile with least-privilege access to the configured S3 bucket and
DynamoDB table. Never place AWS access keys in this file.

Expected DynamoDB table key schema:
  Partition key: tenant_id (String)
  Sort key: document_key (String)
"""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

AWS_REGION = os.environ.get("AWS_REGION", "us-east-1")
S3_BUCKET = os.environ.get("SMARTDOCS_S3_BUCKET", "")
DDB_TABLE = os.environ.get("SMARTDOCS_DDB_TABLE", "SmartDocsDocuments")
DDB_USERS_TABLE = os.environ.get("SMARTDOCS_USERS_TABLE", "SmartDocsUsers")

STATUSES = {"Needs review", "Auto-accepted", "Approved", "Rejected"}

session = boto3.Session(region_name=AWS_REGION)
# SigV4 is required for download links in newer Regions such as ap-south-1.
s3 = session.client("s3", config=Config(signature_version="s3v4"))
dynamodb = session.resource("dynamodb")
documents_table = dynamodb.Table(DDB_TABLE)
users_table = dynamodb.Table(DDB_USERS_TABLE)


def create_user(email: str, name: str, password_hash: str) -> str:
    """Create one account; email is the SmartDocsUsers partition key."""
    if not email or not name or not password_hash:
        raise ValueError("email, name, and password_hash are required.")
    user_id = uuid.uuid4().hex
    try:
        users_table.put_item(
            Item={"email": email.strip().lower(), "user_id": user_id, "name": name.strip(),
                  "password_hash": password_hash,
                  "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds")},
            ConditionExpression="attribute_not_exists(email)",
        )
        return user_id
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            raise ValueError("An account with this email already exists.") from exc
        raise RuntimeError(f"Could not create account in DynamoDB: {exc}") from exc
    except BotoCoreError as exc:
        raise RuntimeError(f"Could not create account in DynamoDB: {exc}") from exc


def get_user_by_email(email: str) -> dict[str, Any] | None:
    """Fetch a user by the SmartDocsUsers email partition key."""
    try:
        result = users_table.get_item(Key={"email": email.strip().lower()}, ConsistentRead=True)
        return result.get("Item")
    except (ClientError, BotoCoreError) as exc:
        raise RuntimeError(f"Could not read account from DynamoDB: {exc}") from exc


def set_login_failures(email: str, failures: int, locked_until: str) -> None:
    """Record failed-login state on an account (0 and "" clear it)."""
    try:
        users_table.update_item(
            Key={"email": email.strip().lower()},
            UpdateExpression="SET failed_logins=:failures, locked_until=:until",
            ExpressionAttributeValues={":failures": failures, ":until": locked_until},
            ConditionExpression="attribute_exists(email)",
        )
    except (ClientError, BotoCoreError) as exc:
        raise RuntimeError(f"Could not update account in DynamoDB: {exc}") from exc


def update_user(email: str, attributes: dict[str, Any]) -> None:
    """Set attributes (name, password_hash, review_threshold) on an existing account."""
    names = {f"#a{i}": key for i, key in enumerate(attributes)}
    values = {f":v{i}": value for i, value in enumerate(attributes.values())}
    try:
        users_table.update_item(
            Key={"email": email.strip().lower()},
            UpdateExpression="SET " + ", ".join(f"#a{i}=:v{i}" for i in range(len(attributes))),
            ExpressionAttributeNames=names, ExpressionAttributeValues=values,
            ConditionExpression="attribute_exists(email)",
        )
    except (ClientError, BotoCoreError) as exc:
        raise RuntimeError(f"Could not update account in DynamoDB: {exc}") from exc


def health_check() -> dict[str, Any]:
    """Check AWS configuration and service access without printing credentials."""
    if not S3_BUCKET:
        raise RuntimeError("Set SMARTDOCS_S3_BUCKET to your private S3 bucket name.")
    try:
        # HeadBucket confirms this identity can access the configured bucket.
        s3.head_bucket(Bucket=S3_BUCKET)
        table_status = documents_table.table_status
        return {"region": AWS_REGION, "bucket_accessible": True, "table": DDB_TABLE, "table_status": table_status}
    except (ClientError, BotoCoreError) as exc:
        raise RuntimeError(f"AWS connectivity check failed: {exc}") from exc


def upload_document(file_bytes: bytes, filename: str, tenant_id: str, content_type: str = "application/octet-stream") -> str:
    """Upload original document bytes to a private bucket; return the S3 object key."""
    if not S3_BUCKET:
        raise RuntimeError("SMARTDOCS_S3_BUCKET is not configured.")
    if not isinstance(tenant_id, str) or not tenant_id.strip():
        raise ValueError("tenant_id is required.")
    safe_name = os.path.basename(filename).replace("\\", "_").replace("/", "_").strip() or "document"
    safe_tenant = quote(tenant_id.strip(), safe="")
    key = f"tenants/{safe_tenant}/documents/{uuid.uuid4().hex}/{safe_name}"
    try:
        s3.put_object(Bucket=S3_BUCKET, Key=key, Body=file_bytes, ContentType=content_type, ServerSideEncryption="AES256")
        return key
    except (ClientError, BotoCoreError) as exc:
        raise RuntimeError(f"Could not upload document to S3: {exc}") from exc


def delete_document_object(s3_key: str) -> None:
    """Remove an uploaded file from the bucket. Missing objects are not an error."""
    if not S3_BUCKET or not s3_key:
        return
    try:
        s3.delete_object(Bucket=S3_BUCKET, Key=s3_key)
    except (ClientError, BotoCoreError) as exc:
        raise RuntimeError(f"Could not delete document from S3: {exc}") from exc


def get_document_bytes(s3_key: str) -> bytes:
    """Read an uploaded file back from the bucket (used to draw the review preview)."""
    try:
        return s3.get_object(Bucket=S3_BUCKET, Key=s3_key)["Body"].read()
    except (ClientError, BotoCoreError) as exc:
        raise RuntimeError(f"Could not read document from S3: {exc}") from exc


def presigned_download_url(s3_key: str, filename: str, expires_in: int = 300) -> str:
    """A link to the original file that stops working after a few minutes."""
    safe = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in filename) or "document"
    try:
        return s3.generate_presigned_url(
            "get_object",
            Params={"Bucket": S3_BUCKET, "Key": s3_key, "ResponseContentDisposition": f'attachment; filename="{safe}"'},
            ExpiresIn=expires_in,
        )
    except (ClientError, BotoCoreError) as exc:
        raise RuntimeError(f"Could not create a download link: {exc}") from exc


def delete_document_record(tenant_id: str, document_key: str) -> None:
    """Delete one record owned by the supplied tenant."""
    try:
        documents_table.delete_item(Key={"tenant_id": tenant_id, "document_key": document_key})
    except (ClientError, BotoCoreError) as exc:
        raise RuntimeError(f"Could not delete document record from DynamoDB: {exc}") from exc


def save_document_record(tenant_id: str, filename: str, document_type: str, s3_key: str,
                         extracted_fields: dict[str, str], source_text: str = "",
                         status: str = "Needs review", notes: str = "",
                         extra: dict[str, Any] | None = None) -> str:
    """Save a document's tracking record and extracted fields to DynamoDB; return its document key.

    `extra` carries the intake metadata (confidence scores, review reasons,
    checksum, file size, extraction method). None values are dropped.
    """
    if not isinstance(tenant_id, str) or not tenant_id.strip():
        raise ValueError("tenant_id is required.")
    if status not in STATUSES:
        raise ValueError(f"status must be one of: {', '.join(sorted(STATUSES))}.")
    created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    document_key = f"{created_at}#{uuid.uuid4().hex}"
    item = {
        "tenant_id": tenant_id,
        "document_key": document_key,
        "filename": filename,
        "document_type": document_type,
        "s3_bucket": S3_BUCKET,
        "s3_key": s3_key,
        "extracted_fields": extracted_fields,
        "source_text": source_text,
        "review_status": status,
        "reviewer_notes": notes,
        "created_at": created_at,
    }
    item.update({key: value for key, value in (extra or {}).items() if value is not None and key not in item})
    try:
        documents_table.put_item(Item=item, ConditionExpression="attribute_not_exists(tenant_id) AND attribute_not_exists(document_key)")
        return document_key
    except (ClientError, BotoCoreError) as exc:
        raise RuntimeError(f"Could not save document record to DynamoDB: {exc}") from exc


def replace_document_extraction(tenant_id: str, document_key: str, attributes: dict[str, Any]) -> None:
    """Overwrite the extraction results of a record owned by the supplied tenant (used when re-extracting)."""
    names = {f"#a{i}": key for i, key in enumerate(attributes)}
    values = {f":v{i}": value for i, value in enumerate(attributes.values())}
    try:
        documents_table.update_item(
            Key={"tenant_id": tenant_id, "document_key": document_key},
            UpdateExpression="SET " + ", ".join(f"#a{i}=:v{i}" for i in range(len(attributes))),
            ExpressionAttributeNames=names, ExpressionAttributeValues=values,
            ConditionExpression="attribute_exists(tenant_id) AND attribute_exists(document_key)",
        )
    except (ClientError, BotoCoreError) as exc:
        raise RuntimeError(f"Could not update document in DynamoDB: {exc}") from exc


def get_document_record(tenant_id: str, document_key: str) -> dict[str, Any] | None:
    """Fetch one record using its full DynamoDB primary key."""
    try:
        response = documents_table.get_item(Key={"tenant_id": tenant_id, "document_key": document_key}, ConsistentRead=True)
        return response.get("Item")
    except (ClientError, BotoCoreError) as exc:
        raise RuntimeError(f"Could not read document record from DynamoDB: {exc}") from exc


def list_tenant_documents(tenant_id: str) -> list[dict[str, Any]]:
    """List all of a tenant's records, newest first.

    Query uses the partition key, not a table scan, and follows pagination so
    the queue, counts, search, and exports are not silently truncated.
    """
    if not isinstance(tenant_id, str) or not tenant_id.strip():
        raise ValueError("tenant_id is required.")
    params: dict[str, Any] = {
        "KeyConditionExpression": "tenant_id = :tenant",
        "ExpressionAttributeValues": {":tenant": tenant_id},
        "ScanIndexForward": False,
    }
    items: list[dict[str, Any]] = []
    try:
        while True:
            response = documents_table.query(**params)
            items.extend(response.get("Items", []))
            if "LastEvaluatedKey" not in response:
                return items
            params["ExclusiveStartKey"] = response["LastEvaluatedKey"]
    except (ClientError, BotoCoreError) as exc:
        raise RuntimeError(f"Could not list tenant documents from DynamoDB: {exc}") from exc


def update_document_record(tenant_id: str, document_key: str, extracted_fields: dict[str, str],
                           status: str, notes: str = "", reasons: list[str] | None = None,
                           history: list[dict[str, Any]] | None = None) -> None:
    """Update review fields only on a record owned by the supplied tenant."""
    if status not in STATUSES:
        raise ValueError(f"status must be one of: {', '.join(sorted(STATUSES))}.")
    try:
        documents_table.update_item(
            Key={"tenant_id": tenant_id, "document_key": document_key},
            UpdateExpression="SET extracted_fields=:fields, review_status=:status, reviewer_notes=:notes, reviewed_at=:reviewed, review_reasons=:reasons, history=:history",
            ExpressionAttributeValues={
                ":fields": extracted_fields,
                ":status": status,
                ":notes": notes,
                ":reasons": list(reasons or []),
                ":history": list(history or []),
                ":reviewed": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            },
            ConditionExpression="attribute_exists(tenant_id) AND attribute_exists(document_key)",
        )
    except (ClientError, BotoCoreError) as exc:
        raise RuntimeError(f"Could not update document in DynamoDB: {exc}") from exc
