"""End-to-end tests of the web app against in-memory AWS stand-ins."""
from __future__ import annotations

import html
import io
import json
import re

import app_aws

INVOICE = b"""Northwind Traders Ltd
Invoice Number: INV-1001
Invoice Date: 2026-11-03
Subtotal: $1,000.00
Tax: $180.00
Total: $1,180.00
"""
BAD_INVOICE = b"""Northwind Traders Ltd
Invoice Number: INV-2002
Invoice Date: 2026-11-03
Subtotal: $1,000.00
Tax: $180.00
Total: $9,999.00
"""
RECEIPT = b"Merchant: Green Leaf Grocery\nReceipt No: R-55120\nDate: 2026-12-02\nSubtotal: $18.40\nTax: $1.47\nTotal: $19.87\nPayment method: Visa\n"


def upload(client, data, name, doc_type="Auto-detect", follow=True):
    return client.post("/upload", data={"document_type": doc_type, "document": (io.BytesIO(data), name)},
                       content_type="multipart/form-data", follow_redirects=follow)


def only_record(aws):
    assert len(aws.documents.items) == 1
    return next(iter(aws.documents.items.values()))


def form_action(page):
    return html.unescape(re.search(r'<form method="post" action="(/record/[^"]+)"', page).group(1))


# ------------------------------------------------------------------ accounts

def test_signup_logout_login(client, aws):
    assert client.post("/signup", data={"name": "T", "email": "T@Example.com", "password": "password1"}).status_code == 302
    assert "t@example.com" in aws.users.items
    client.post("/logout")
    assert client.get("/").status_code == 302
    response = client.post("/login", data={"email": "t@example.com", "password": "password1"})
    assert response.status_code == 302 and response.headers["Location"].endswith("/")
    assert client.get("/").status_code == 200


def test_login_rejects_wrong_password_and_unknown_user(client, user):
    client.post("/logout")
    assert b"incorrect" in client.post("/login", data={"email": user["email"], "password": "nope-nope"}).data
    assert b"incorrect" in client.post("/login", data={"email": "nobody@example.com", "password": "password1"}).data


def test_signup_validation(client, user):
    client.post("/logout")
    assert b"already exists" in client.post("/signup", data={"name": "T", "email": user["email"], "password": "password1"}).data
    assert b"at least 8" in client.post("/signup", data={"name": "T", "email": "new@example.com", "password": "short"}).data


def test_pages_require_login(client):
    for path in ("/", "/queue", "/export/csv", "/record/anything"):
        response = client.get(path)
        assert response.status_code == 302 and "/login" in response.headers["Location"]


# -------------------------------------------------------------------- intake

def test_clean_invoice_is_auto_accepted_and_tracked(client, user, aws):
    page = upload(client, INVOICE, "inv.txt").get_data(as_text=True)
    assert "Auto-accepted" in page and "INV-1001" in page
    record = only_record(aws)
    assert record["review_status"] == "Auto-accepted" and record["document_type"] == "Invoice"
    assert record["file_size"] == len(INVOICE) and len(record["checksum_sha256"]) == 64
    assert record["s3_key"] in aws.s3.objects and aws.s3.objects[record["s3_key"]] == INVOICE
    assert record["s3_key"].startswith("tenants/")


def test_failed_check_goes_to_review_with_reasons(client, user, aws):
    page = upload(client, BAD_INVOICE, "bad.txt").get_data(as_text=True)
    assert "Needs review" in page and "Subtotal plus tax does not match total" in page
    assert only_record(aws)["review_status"] == "Needs review"


def test_second_upload_of_same_invoice_is_flagged_as_duplicate(client, user, aws):
    upload(client, INVOICE, "first.txt")
    page = upload(client, INVOICE, "second.txt").get_data(as_text=True)
    assert "Possible duplicate of first.txt" in page
    statuses = sorted(r["review_status"] for r in aws.documents.items.values())
    assert statuses == ["Auto-accepted", "Needs review"]


def test_review_page_holds_no_storage_details(client, user, aws):
    page = upload(client, INVOICE, "inv.txt").get_data(as_text=True)
    assert 'name="s3_key"' not in page and 'name="source_text"' not in page and 'name="field_names"' not in page
    assert only_record(aws)["s3_key"] not in page


def test_rejected_uploads_store_nothing(client, user, aws):
    assert b"Unsupported file type" in upload(client, b"x", "a.exe").data
    assert b"does not look like a real .pdf" in upload(client, b"plain text", "fake.pdf").data
    assert b"No text was detected" in upload(client, b"   ", "blank.txt").data
    assert b"Choose a file first" in client.post("/upload", data={}, follow_redirects=True).data
    assert aws.documents.items == {} and aws.s3.objects == {}


def test_chosen_type_overrides_detection(client, user, aws):
    upload(client, INVOICE, "inv.txt", doc_type="General document")
    assert only_record(aws)["document_type"] == "General document"


# -------------------------------------------------------------------- review

def test_reviewer_can_correct_and_approve(client, user, aws):
    page = upload(client, BAD_INVOICE, "bad.txt").get_data(as_text=True)
    action = form_action(page)
    fields = re.findall(r'name="(field_\d+)" value="(.*?)"', page)
    data = {name: html.unescape(value) for name, value in fields}
    total_field = next(name for name, value in fields if "9,999.00" in value)
    data.update({total_field: "$1,180.00", "status": "Approved", "notes": "fixed total"})
    after = client.post(action, data=data, follow_redirects=True).get_data(as_text=True)
    record = only_record(aws)
    assert record["review_status"] == "Approved" and record["reviewer_notes"] == "fixed total"
    assert record["extracted_fields"]["Total"] == "$1,180.00"
    assert record["review_reasons"] == []  # the mismatch is gone once corrected
    assert "<option selected>Approved" in after and "Needs a person to check" not in after  # the warning box is gone


def test_fields_show_in_schema_order_despite_scrambled_storage(client, user):
    page = upload(client, INVOICE, "inv.txt").get_data(as_text=True)
    assert page.index(">Invoice number") < page.index(">Vendor") < page.index(">Currency")


def test_update_ignores_unknown_status_and_extra_fields(client, user, aws):
    action = form_action(upload(client, INVOICE, "inv.txt").get_data(as_text=True))
    client.post(action, data={"status": "Hacked", "field_0": "INV-1", "field_99": "extra", "field_names": '["Evil"]'})
    record = only_record(aws)
    assert record["review_status"] == "Needs review"
    assert "Evil" not in record["extracted_fields"] and len(record["extracted_fields"]) == 7


def test_users_cannot_see_each_others_records(client, user, aws):
    action = form_action(upload(client, INVOICE, "inv.txt").get_data(as_text=True))
    record_url = action.rsplit("/update", 1)[0]
    client.post("/logout")
    client.post("/signup", data={"name": "Other", "email": "other@example.com", "password": "password1"})
    assert b"Record not found" in client.get(record_url, follow_redirects=True).data
    assert b"Record not found" in client.post(action, data={"status": "Rejected"}, follow_redirects=True).data
    assert only_record(aws)["review_status"] == "Auto-accepted"
    assert b"inv.txt" not in client.get("/queue").data


# ----------------------------------------------------------- queue and export

def test_queue_lists_filters_and_searches(client, user, aws):
    upload(client, INVOICE, "inv.txt"); upload(client, BAD_INVOICE, "bad.txt"); upload(client, RECEIPT, "rec.txt")
    everything = client.get("/queue").get_data(as_text=True)
    assert all(name in everything for name in ("inv.txt", "bad.txt", "rec.txt"))
    assert aws.documents.pages_served >= 3  # the fake serves one record per page
    review = client.get("/queue?status=Needs+review").get_data(as_text=True)
    assert "bad.txt" in review and "inv.txt" not in review
    assert "rec.txt" in client.get("/queue?q=green+leaf").get_data(as_text=True)
    assert "No documents found" in client.get("/queue?q=zzzz").get_data(as_text=True)
    home = client.get("/").get_data(as_text=True)
    assert ">2</strong><span>Auto-accepted" in home and ">1</strong><span>Needs review" in home


def test_exports_handle_mixed_document_types(client, user):
    upload(client, INVOICE, "inv.txt"); upload(client, RECEIPT, "rec.txt")
    csv_text = client.get("/export/csv").get_data(as_text=True)
    header = csv_text.splitlines()[0]
    assert "Invoice number" in header and "Merchant" in header and "overall_confidence" in header
    rows = json.loads(client.get("/export/json").data)
    assert {row["filename"] for row in rows} == {"inv.txt", "rec.txt"} and all(isinstance(row["overall_confidence"], int) for row in rows)
    assert client.get("/export/xml", follow_redirects=True).status_code == 200


def test_empty_account_pages_and_exports(client, user):
    assert "No documents found" in client.get("/queue").get_data(as_text=True)
    assert client.get("/export/csv").get_data(as_text=True).startswith("id,filename")
    assert json.loads(client.get("/export/json").data) == []


def test_older_pending_records_still_open(client, user, aws):
    tenant = next(iter(aws.users.items.values()))["user_id"]
    aws.documents.items[(tenant, "2026-01-01T00:00:00+00:00#old")] = {
        "tenant_id": tenant, "document_key": "2026-01-01T00:00:00+00:00#old", "filename": "legacy.pdf", "document_type": "Invoice",
        "s3_key": "k", "extracted_fields": {"Vendor": "Old Co", "Invoice number": "A-1"}, "source_text": "old", "review_status": "Pending",
        "reviewer_notes": "", "created_at": "2026-01-01T00:00:00+00:00"}
    queue = client.get("/queue").get_data(as_text=True)
    assert "legacy.pdf" in queue and "Needs review" in queue
    link = html.unescape(re.search(r'href="(/record/[^"]+)"', queue).group(1))
    assert client.get(link).status_code == 200


# -------------------------------------------------------------------- errors

def test_storage_failure_shows_error_page(client, user, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("Could not list tenant documents from DynamoDB: table missing")
    monkeypatch.setattr(app_aws, "list_tenant_documents", boom)
    response = client.get("/")
    assert response.status_code == 503 and b"could not complete" in response.data


def test_missing_bucket_setting_is_reported(client, user, monkeypatch):
    monkeypatch.setattr(app_aws, "S3_BUCKET", "")
    response = upload(client, INVOICE, "inv.txt")
    assert response.status_code == 503 and b"SMARTDOCS_S3_BUCKET is not configured" in response.data


# ------------------------------------------------------------------ security

def test_posts_without_csrf_token_are_refused(client, user, aws):
    for path, data in (("/logout", {}), ("/login", {"email": "a@example.com", "password": "password1"}),
                       ("/signup", {"name": "X", "email": "x@example.com", "password": "password1"})):
        assert client.post(path, data=data, csrf=False).status_code == 400
    response = client.post("/upload", data={"document": (io.BytesIO(INVOICE), "inv.txt")}, content_type="multipart/form-data", csrf=False)
    assert response.status_code == 400 and aws.documents.items == {}
    assert client.post("/logout", data={"csrf_token": "wrong"}, csrf=False).status_code == 400
    assert client.get("/").status_code == 200  # still logged in: the forged logout did nothing


def test_every_form_carries_the_csrf_token(client, user):
    pages = [client.get("/").get_data(as_text=True), upload(client, INVOICE, "inv.txt").get_data(as_text=True)]
    client.post("/logout")
    pages += [client.get("/login").get_data(as_text=True), client.get("/signup").get_data(as_text=True)]
    for page in pages:
        forms = re.findall(r'<form\b[^>]*method="post"[^>]*>(.*?)</form>', page, re.S)
        assert forms and all('name="csrf_token"' in form for form in forms)


def test_account_locks_after_repeated_failures_and_unlocks_on_expiry(client, user, aws):
    client.post("/logout")
    for _ in range(5):
        assert client.post("/login", data={"email": user["email"], "password": "wrong-password"}).status_code == 200
    locked = client.post("/login", data={"email": user["email"], "password": user["password"]})
    assert locked.status_code == 429 and b"Too many failed attempts" in locked.data
    aws.users.items[user["email"]]["locked_until"] = "2000-01-01T00:00:00+00:00"  # the lock has run out
    assert client.post("/login", data={"email": user["email"], "password": user["password"]}).status_code == 302
    assert int(aws.users.items[user["email"]]["failed_logins"]) == 0


def test_successful_login_clears_failure_count(client, user, aws):
    client.post("/logout")
    client.post("/login", data={"email": user["email"], "password": "wrong-password"})
    assert int(aws.users.items[user["email"]]["failed_logins"]) == 1
    client.post("/login", data={"email": user["email"], "password": user["password"]})
    assert int(aws.users.items[user["email"]]["failed_logins"]) == 0


def test_security_headers_and_cookie_flags(client, user):
    response = client.get("/")
    assert response.headers["X-Frame-Options"] == "DENY" and response.headers["X-Content-Type-Options"] == "nosniff"
    assert "default-src 'self'" in response.headers["Content-Security-Policy"]
    assert response.headers["Cache-Control"] == "no-store"
    cookie = client.post("/login", data={"email": user["email"], "password": user["password"]}).headers["Set-Cookie"]
    assert "HttpOnly" in cookie and "SameSite=Lax" in cookie


def test_signup_rejects_bad_email_and_overlong_input(client):
    assert b"valid email" in client.post("/signup", data={"name": "T", "email": "not-an-email", "password": "password1"}).data
    assert b"valid email" in client.post("/signup", data={"name": "N" * 81, "email": "n@example.com", "password": "password1"}).data
    assert b"at least 8" in client.post("/signup", data={"name": "T", "email": "n@example.com", "password": "p" * 129}).data


def test_unknown_page_and_markup_in_fields_are_safe(client, user, aws):
    assert client.get("/no-such-page").status_code == 404
    page = upload(client, b"<script>alert(1)</script> Ltd\nInvoice Number: INV-9\nInvoice Date: 2026-11-03\nTotal: 5.00\n", "x.txt").get_data(as_text=True)
    assert "<script>alert(1)</script>" not in page and "&lt;script&gt;" in page


# ------------------------------------------------------------------- history

def test_history_records_the_automatic_decision_and_each_review(client, user, aws):
    page = upload(client, BAD_INVOICE, "bad.txt").get_data(as_text=True)
    first = only_record(aws)["history"]
    assert [entry["action"] for entry in first] == ["Uploaded", "Sent to review"]
    assert "Subtotal plus tax does not match total" in first[1]["changes"]
    fields = re.findall(r'name="(field_\d+)" value="(.*?)"', page)
    data = {name: html.unescape(value) for name, value in fields}
    data[next(name for name, value in fields if "9,999.00" in value)] = "$1,180.00"
    after = client.post(form_action(page), data={**data, "status": "Approved", "notes": "fixed"}, follow_redirects=True).get_data(as_text=True)
    last = only_record(aws)["history"][-1]
    assert last["action"] == "Marked Approved" and last["by"] == "Tess"
    assert any(change.startswith("Total:") and "$1,180.00" in change for change in last["changes"]) and "Notes updated" in last["changes"]
    body = after.split("</head>", 1)[1]
    assert "Review history" in body and "Marked Approved" in body
    assert "<" not in re.search(r"<title>(.*?)</title>", after, re.S).group(1)  # no markup leaked into the title


def test_auto_accepted_history_states_the_confidence(client, user, aws):
    upload(client, INVOICE, "inv.txt")
    entry = only_record(aws)["history"][1]
    assert entry["action"] == "Auto-accepted" and "All checks passed" in entry["changes"][0]


# ---------------------------------------------------------------- edge cases

def test_failed_record_save_removes_the_stored_file(client, user, aws, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("Could not save document record to DynamoDB: throttled")
    monkeypatch.setattr(app_aws, "save_document_record", boom)
    assert upload(client, INVOICE, "inv.txt").status_code == 503
    assert aws.s3.objects == {}


def test_non_latin_filename_keeps_its_extension(client, user, aws):
    upload(client, INVOICE, "请求书.txt")
    assert only_record(aws)["filename"] == "document.txt"


def test_long_field_values_are_capped(client, user, aws):
    action = form_action(upload(client, INVOICE, "inv.txt").get_data(as_text=True))
    client.post(action, data={"field_0": "x" * 5000, "notes": "n" * 5000, "status": "Approved"})
    record = only_record(aws)
    assert len(record["extracted_fields"]["Invoice number"]) == 2000 and len(record["reviewer_notes"]) == 2000
