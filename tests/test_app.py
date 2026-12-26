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


def status_pill(page):
    return re.search(r'<div class="verdict">\s*<span class="pill [^"]*">([^<]+)<', page).group(1)


def stat(page, name):
    return re.search(rf'data-stat="{name}".*?<div class="value">\s*([^<\s]+)', page, re.S).group(1)


def form_action(page):
    return html.unescape(re.search(r'<form method="post" action="(/record/[^"]+)"', page).group(1))


# ------------------------------------------------------------------ accounts

def test_signup_logout_login(client, aws):
    response = client.post("/signup", data={"name": "T", "email": "T@Example.com", "password": "password1"})
    assert response.status_code == 302 and response.headers["Location"].endswith("/login")  # no email in the URL
    assert "t@example.com" in aws.users.items
    assert client.get("/queue").status_code == 302  # signing up does not log you in
    page = client.get("/login").get_data(as_text=True)
    assert "Account created. Log in to continue." in page and 'value="t@example.com"' in page
    assert 'value="t@example.com"' not in client.get("/login").get_data(as_text=True)  # pre-filled once only
    client.post("/login", data={"email": "t@example.com", "password": "password1"})
    client.post("/logout")
    assert client.get("/queue").status_code == 302
    assert b"Create a free account" in client.get("/").data  # visitors see the landing page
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
    for path in ("/queue", "/upload", "/insights", "/settings", "/export/csv", "/record/anything", "/record/anything/preview",
                 "/record/anything/download", "/record/anything/delete"):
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
    assert status_pill(after) == "Approved" and "Needs a person to check" not in after  # the warning box is gone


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
    client.post("/login", data={"email": "other@example.com", "password": "password1"})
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
    assert stat(home, "Auto-accepted") == "2" and stat(home, "Needs review") == "1" and stat(home, "Total") == "3"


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


# ------------------------------------------------------------- site pages

def test_landing_page_is_public_and_dashboard_needs_login(client):
    page = client.get("/").get_data(as_text=True)
    assert "Review only the doubtful ones" in page and "Log in" in page and "Dashboard" not in page


def test_main_pages_render_empty_and_with_data(client, user):
    for path in ("/", "/queue", "/settings"):
        assert client.get(path).status_code == 200, path
    upload(client, INVOICE, "inv.txt"); upload(client, BAD_INVOICE, "bad.txt"); upload(client, RECEIPT, "rec.txt")
    for path in ("/", "/queue", "/settings"):
        assert client.get(path).status_code == 200, path
    home = client.get("/").get_data(as_text=True)
    assert "Recent documents" in home and "Documents by type" in home and "67%" in home  # 2 of 3 auto-accepted
    # The old separate pages now live inside Overview and Documents.
    assert client.get("/insights").headers["Location"].endswith("/")
    assert client.get("/upload").headers["Location"].endswith("/queue")
    nav = re.search(r'<nav class="nav".*?</nav>', home, re.S).group(0)
    assert re.findall(r">([^<]+)</a>", nav) == ["Overview", "Documents", "Settings"]
    assert stat(home, "Average confidence").endswith("%")


def test_no_inline_styles_or_scripts_that_the_csp_would_block(client, user):
    upload(client, BAD_INVOICE, "bad.txt")
    record = client.get("/queue").get_data(as_text=True)
    link = html.unescape(re.search(r'href="(/record/[^"]+)"', record).group(1))
    for path in ("/", "/queue", "/settings", link):
        page = client.get(path).get_data(as_text=True)
        assert ' style="' not in page and "onclick=" not in page, path
        assert not re.search(r"<script(?![^>]*\bsrc=)", page), path


def test_queue_pagination(client, user, aws, monkeypatch):
    import app as app_module
    monkeypatch.setattr(app_module, "PAGE_SIZE", 2)
    for i in range(5):
        upload(client, INVOICE.replace(b"INV-1001", f"INV-20{i}".encode()), f"inv{i}.txt")
    first = client.get("/queue").get_data(as_text=True)
    assert first.count("Open →") == 2 and "page 1 of 3" in first and "Next →" in first and "← Previous" not in first
    last = client.get("/queue?page=3").get_data(as_text=True)
    assert last.count("Open →") == 1 and "← Previous" in last and "Next →" not in last
    assert "page 3 of 3" in client.get("/queue?page=99").get_data(as_text=True)
    assert client.get("/queue?page=abc").status_code == 200


def test_decision_buttons_and_next_document(client, user, aws):
    upload(client, BAD_INVOICE, "bad1.txt")
    page = upload(client, BAD_INVOICE.replace(b"INV-2002", b"INV-3003"), "bad2.txt").get_data(as_text=True)
    assert "Next to review (1)" in page
    for wanted in ("Approved", "Rejected", "Needs review"):
        after = client.post(form_action(page), data={"status": wanted}, follow_redirects=True).get_data(as_text=True)
        assert status_pill(after) == wanted


# ------------------------------------------------- preview, download, delete

def test_preview_is_served_for_images_and_pdfs_only(client, user, aws):
    from PIL import Image
    out = io.BytesIO(); Image.new("RGB", (300, 120), "white").save(out, "PNG")
    key = app_aws.upload_document(out.getvalue(), "scan.png", next(iter(aws.users.items.values()))["user_id"])
    tenant = next(iter(aws.users.items.values()))["user_id"]
    record_key = app_aws.save_document_record(tenant, "scan.png", "Receipt", key, {"Merchant": "X"}, extra={"file_type": "png"})
    response = client.get(f"/record/{record_key.replace('#', '%23')}/preview")
    assert response.status_code == 200 and response.mimetype == "image/png" and response.data.startswith(b"\x89PNG")
    assert "Document</button>" in client.get(f"/record/{record_key.replace('#', '%23')}").get_data(as_text=True)
    text_page = upload(client, INVOICE, "inv.txt").get_data(as_text=True)
    assert "Document</button>" not in text_page
    text_link = form_action(text_page).rsplit("/update", 1)[0]
    assert client.get(text_link + "/preview").status_code == 404


def test_download_redirects_to_a_short_lived_link(client, user, aws):
    link = form_action(upload(client, INVOICE, "inv.txt").get_data(as_text=True)).rsplit("/update", 1)[0]
    response = client.get(link + "/download")
    assert response.status_code == 302 and "expires=300" in response.headers["Location"]
    assert only_record(aws)["s3_key"] in response.headers["Location"]


def test_delete_asks_first_then_removes_record_and_file(client, user, aws):
    link = form_action(upload(client, INVOICE, "inv.txt").get_data(as_text=True)).rsplit("/update", 1)[0]
    confirm = client.get(link + "/delete").get_data(as_text=True)
    assert "cannot be undone" in confirm and len(aws.documents.items) == 1  # looking does not delete
    assert client.post(link + "/delete", csrf=False).status_code == 400 and len(aws.documents.items) == 1
    after = client.post(link + "/delete", follow_redirects=True).get_data(as_text=True)
    assert "Deleted inv.txt" in after and aws.documents.items == {} and aws.s3.objects == {}


def test_cannot_preview_download_or_delete_another_users_document(client, user, aws):
    link = form_action(upload(client, INVOICE, "inv.txt").get_data(as_text=True)).rsplit("/update", 1)[0]
    client.post("/logout")
    client.post("/signup", data={"name": "Other", "email": "other@example.com", "password": "password1"})
    client.post("/login", data={"email": "other@example.com", "password": "password1"})
    assert client.get(link + "/preview").status_code == 404
    assert b"not available" in client.get(link + "/download", follow_redirects=True).data
    assert b"Record not found" in client.post(link + "/delete", follow_redirects=True).data
    assert b"cannot be re-extracted" in client.post(link + "/reprocess", data={"document_type": "Receipt"}, follow_redirects=True).data
    assert len(aws.documents.items) == 1 and len(aws.s3.objects) == 1


# ------------------------------------------------------------- re-extraction

def test_reextract_as_another_type_replaces_fields_and_logs_history(client, user, aws):
    page = upload(client, RECEIPT, "rec.txt", doc_type="Invoice").get_data(as_text=True)
    assert only_record(aws)["document_type"] == "Invoice"
    link = form_action(page).rsplit("/update", 1)[0]
    after = client.post(link + "/reprocess", data={"document_type": "Receipt"}, follow_redirects=True).get_data(as_text=True)
    record = only_record(aws)
    assert record["document_type"] == "Receipt" and record["extracted_fields"]["Merchant"] == "Green Leaf Grocery"
    assert record["review_status"] == "Auto-accepted" and record["history"][-1]["action"] == "Re-extracted as Receipt"
    assert "Re-extracted as Receipt" in after and ">Merchant</label>" in after
    assert b"Choose a document type" in client.post(link + "/reprocess", data={"document_type": "Nonsense"}, follow_redirects=True).data


def test_reextract_does_not_flag_the_document_as_its_own_duplicate(client, user, aws):
    link = form_action(upload(client, INVOICE, "inv.txt").get_data(as_text=True)).rsplit("/update", 1)[0]
    client.post(link + "/reprocess", data={"document_type": "Invoice"})
    assert only_record(aws)["review_reasons"] == [] and only_record(aws)["review_status"] == "Auto-accepted"


# ----------------------------------------------------------------- settings

def test_settings_change_name_and_threshold(client, user, aws):
    response = client.post("/settings", data={"form": "profile", "name": "Tess Two", "threshold": "95"}, follow_redirects=True)
    assert b"Settings saved" in response.data and b"Tess Two" in response.data
    stored = aws.users.items[user["email"]]
    assert stored["name"] == "Tess Two" and int(stored["review_threshold"]) == 95
    # With a 95% threshold, labelled fields (90%) are no longer confident enough.
    upload(client, INVOICE, "inv.txt")
    record = only_record(aws)
    assert record["review_status"] == "Needs review" and int(record["review_threshold"]) == 95
    client.post("/logout"); client.post("/login", data={"email": user["email"], "password": user["password"]})
    assert b'value="95"' in client.get("/settings").data  # the threshold is remembered across logins


def test_threshold_is_clamped_and_name_validated(client, user, aws):
    client.post("/settings", data={"form": "profile", "name": "Tess", "threshold": "5"})
    assert int(aws.users.items[user["email"]]["review_threshold"]) == 50
    client.post("/settings", data={"form": "profile", "name": "Tess", "threshold": "abc"})
    assert int(aws.users.items[user["email"]]["review_threshold"]) == 70
    assert b"up to 80 characters" in client.post("/settings", data={"form": "profile", "name": "", "threshold": "70"}, follow_redirects=True).data


def test_change_password(client, user, aws):
    bad = {"form": "password", "current_password": "wrong", "new_password": "newpassword1", "confirm_password": "newpassword1"}
    assert b"current password is not correct" in client.post("/settings", data=bad, follow_redirects=True).data
    assert b"do not match" in client.post("/settings", data={**bad, "current_password": user["password"], "confirm_password": "other"}, follow_redirects=True).data
    assert b"at least 8" in client.post("/settings", data={**bad, "current_password": user["password"], "new_password": "short", "confirm_password": "short"}, follow_redirects=True).data
    assert b"Password changed" in client.post("/settings", data={**bad, "current_password": user["password"]}, follow_redirects=True).data
    client.post("/logout")
    assert b"incorrect" in client.post("/login", data={"email": user["email"], "password": user["password"]}).data
    assert client.post("/login", data={"email": user["email"], "password": "newpassword1"}).status_code == 302


# ----------------------------------------------------------------- insights

def test_insights_summarise_reasons_corrections_and_gate_outcomes(client, user, aws):
    upload(client, INVOICE, "ok.txt")
    page = upload(client, BAD_INVOICE, "bad.txt").get_data(as_text=True)
    fields = re.findall(r'name="(field_\d+)" value="(.*?)"', page)
    data = {name: html.unescape(value) for name, value in fields}
    data[next(name for name, value in fields if "9,999.00" in value)] = "$1,180.00"
    client.post(form_action(page), data={**data, "status": "Approved"})
    insights = client.get("/").get_data(as_text=True)
    assert "Subtotal plus tax does not match total" in insights  # why it needed review
    assert re.search(r'title="Total">Total</span>', insights)      # which field was corrected
    assert 'data-insight="changed" data-count="0"' in insights and "No auto-accepted document has needed a correction" in insights
    assert "Of 1 sent to a person: 1 approved · 0 rejected · 0 waiting" in insights


def test_insights_notice_auto_accepted_documents_that_were_corrected(client, user, aws):
    page = upload(client, INVOICE, "ok.txt").get_data(as_text=True)
    client.post(form_action(page), data={"field_0": "INV-CHANGED", "status": "Approved"})
    insights = client.get("/").get_data(as_text=True)
    assert 'data-insight="changed" data-count="1"' in insights and "Consider a higher threshold" in insights


# ------------------------------------------------------- smart extraction

ITEMISED = b"""Harbor Office Supply
Invoice Number: HOS-93
Invoice Date: 2026-12-05
Paper A4 x 20        90.00
Toner x 2           110.00
Subtotal: 200.00
Tax: 16.00
Total: 216.00
"""


def test_line_items_are_stored_shown_and_exported(client, user, aws):
    page = upload(client, ITEMISED, "items.txt").get_data(as_text=True)
    record = only_record(aws)
    assert [(row["description"], row["quantity"], row["amount"]) for row in record["line_items"]] == [("Paper A4", "20", "90.00"), ("Toner", "2", "110.00")]
    assert record["review_status"] == "Auto-accepted"
    assert "Line items" in page and "<td>Paper A4</td>" in page and "2 found" in page
    exported = json.loads(client.get("/export/json").data)[0]
    assert exported["line_items"][1]["description"] == "Toner"
    assert "line_item_count" in client.get("/export/csv").get_data(as_text=True).splitlines()[0]
    assert "items.txt" in client.get("/queue?q=toner").get_data(as_text=True)  # line items are searchable


def test_line_items_that_do_not_add_up_send_the_document_to_review(client, user, aws):
    page = upload(client, ITEMISED.replace(b"110.00", b"150.00", 1), "items.txt").get_data(as_text=True)
    assert only_record(aws)["review_status"] == "Needs review"
    assert "Line items add up to 240.00" in page


def add_template(client, **overrides):
    data = {"form": "template_add", "template_name": "Insurance policy", "template_keywords": "policy schedule, insured",
            "field_name_0": "Policy number", "field_labels_0": "Policy No, Policy number", "field_kind_0": "Number or ID", "field_required_0": "on",
            "field_name_1": "Insured", "field_labels_1": "Insured, Policy holder", "field_kind_1": "Text", "field_required_1": "on",
            "field_name_2": "Start date", "field_labels_2": "Start date, Effective from", "field_kind_2": "Date",
            "field_name_3": "Premium", "field_labels_3": "Premium, Annual premium", "field_kind_3": "Amount"}
    return client.post("/settings", data={**data, **overrides}, follow_redirects=True)


POLICY = b"POLICY SCHEDULE\nPolicy No: PL-88421\nInsured: Meera Joshi\nEffective from: 2026-04-01\nAnnual premium: Rs. 12,500.00\n"


def test_custom_template_is_saved_detected_and_extracted(client, user, aws):
    response = add_template(client)
    assert "Template “Insurance policy” saved" in response.get_data(as_text=True)
    stored = aws.users.items[user["email"]]["templates"][0]
    assert stored["name"] == "Insurance policy" and [f["name"] for f in stored["fields"]] == ["Policy number", "Insured", "Start date", "Premium"]
    assert "<option>Insurance policy</option>" in client.get("/queue").get_data(as_text=True)
    page = upload(client, POLICY, "policy.txt").get_data(as_text=True)  # auto-detected through its keywords
    record = only_record(aws)
    assert record["document_type"] == "Insurance policy" and record["review_status"] == "Auto-accepted"
    assert record["extracted_fields"] == {"Policy number": "PL-88421", "Insured": "Meera Joshi", "Start date": "2026-04-01", "Premium": "Rs. 12,500.00"}
    assert page.index(">Policy number</label>") < page.index(">Insured</label>") < page.index(">Premium</label>")


def test_custom_template_required_field_missing_goes_to_review(client, user, aws):
    add_template(client)
    upload(client, POLICY.replace(b"Insured: Meera Joshi\n", b""), "policy.txt", doc_type="Insurance policy")
    record = only_record(aws)
    assert record["review_status"] == "Needs review" and "Missing insured" in record["review_reasons"]


def test_template_validation_and_delete(client, user, aws):
    assert "already exists" in add_template(client, template_name="Invoice").get_data(as_text=True)
    assert "at least 2 characters" in add_template(client, template_name="x").get_data(as_text=True)
    assert "listed twice" in add_template(client, field_name_1="Policy number").get_data(as_text=True)
    empty = {f"field_name_{i}": "" for i in range(4)}
    assert "at least one field" in add_template(client, **empty).get_data(as_text=True)
    add_template(client)
    assert "already exists" in add_template(client).get_data(as_text=True)
    assert len(aws.users.items[user["email"]]["templates"]) == 1
    upload(client, POLICY, "policy.txt")
    gone = client.post("/settings", data={"form": "template_delete", "template_name": "Insurance policy"}, follow_redirects=True)
    assert "deleted" in gone.get_data(as_text=True) and aws.users.items[user["email"]]["templates"] == []
    link = form_action(client.get(html.unescape(re.search(r'href="(/record/[^"]+)"', client.get("/queue").get_data(as_text=True)).group(1))).get_data(as_text=True))
    assert client.post(link, data={"field_0": "PL-1", "status": "Approved"}, follow_redirects=True).status_code == 200  # old documents still work


def test_templates_are_private_to_each_account(client, user):
    add_template(client)
    client.post("/logout")
    client.post("/signup", data={"name": "Other", "email": "other@example.com", "password": "password1"})
    client.post("/login", data={"email": "other@example.com", "password": "password1"})
    assert "<option>Insurance policy</option>" not in client.get("/queue").get_data(as_text=True)
    assert '<td class="file">Insurance policy</td>' not in client.get("/settings").get_data(as_text=True)


# ------------------------------------------------------------ smart review

def invoice(number, vendor="Northwind Traders Ltd", total="1,180.00", subtotal="1,000.00", tax="180.00"):
    return (f"Seller: {vendor}\nInvoice Number: {number}\nInvoice Date: 2026-11-03\n"
            f"Subtotal: ${subtotal}\nTax: ${tax}\nTotal: ${total}\n").encode()


def test_batch_upload_reports_a_summary_and_checks_files_against_each_other(client, user, aws):
    files = [(io.BytesIO(invoice("INV-1")), "a.txt"), (io.BytesIO(invoice("INV-2")), "b.txt"),
             (io.BytesIO(invoice("INV-1")), "copy-of-a.txt"), (io.BytesIO(b"x"), "bad.exe")]
    response = client.post("/upload", data={"document_type": "Auto-detect", "document": files}, content_type="multipart/form-data", follow_redirects=True)
    page = response.get_data(as_text=True)
    assert "3 document(s) added: 2 auto-accepted, 1 need review." in page and "bad.exe: Unsupported file type" in page
    assert len(aws.documents.items) == 3 and len(aws.s3.objects) == 3
    duplicate = next(r for r in aws.documents.items.values() if r["filename"] == "copy-of-a.txt")
    assert duplicate["review_reasons"] == ["Possible duplicate of a.txt (same invoice number)"]


def test_batch_size_is_limited(client, user, aws):
    files = [(io.BytesIO(invoice(f"INV-{i}")), f"f{i}.txt") for i in range(11)]
    page = client.post("/upload", data={"document": files}, content_type="multipart/form-data", follow_redirects=True).get_data(as_text=True)
    assert "Upload up to 10 files at a time" in page and aws.documents.items == {}


def test_bulk_approve_and_reject(client, user, aws):
    for i in range(3):
        upload(client, invoice(f"INV-{i}"), f"f{i}.txt")
    keys = sorted(key for _, key in aws.documents.items)
    page = client.post("/bulk", data={"action": "approve", "ids": keys[:2]}, follow_redirects=True).get_data(as_text=True)
    assert "2 document(s) marked approved." in page
    statuses = {r["document_key"]: r["review_status"] for r in aws.documents.items.values()}
    assert [statuses[k] for k in keys] == ["Approved", "Approved", "Auto-accepted"]
    assert aws.documents.items[(next(iter(aws.documents.items))[0], keys[0])]["history"][-1]["action"] == "Marked Approved (bulk)"
    client.post("/bulk", data={"action": "reject", "ids": keys[2:]})
    assert sorted(r["review_status"] for r in aws.documents.items.values()) == ["Approved", "Approved", "Rejected"]
    assert "Tick at least one document" in client.post("/bulk", data={"action": "approve"}, follow_redirects=True).get_data(as_text=True)
    assert "Tick at least one document" in client.post("/bulk", data={"action": "explode", "ids": keys}, follow_redirects=True).get_data(as_text=True)


def test_bulk_cannot_touch_another_accounts_documents(client, user, aws):
    upload(client, invoice("INV-1"), "mine.txt")
    key = next(iter(aws.documents.items))[1]
    client.post("/logout")
    client.post("/signup", data={"name": "Other", "email": "other@example.com", "password": "password1"})
    client.post("/login", data={"email": "other@example.com", "password": "password1"})
    assert "0 document(s) marked rejected." in client.post("/bulk", data={"action": "reject", "ids": [key]}, follow_redirects=True).get_data(as_text=True)
    assert only_record(aws)["review_status"] == "Auto-accepted"


def test_vendor_memory_trusts_known_vendors_and_flags_new_ones_and_unusual_totals(client, user, aws):
    for i in range(3):  # three accepted invoices build the history
        upload(client, invoice(f"INV-{i}"), f"f{i}.txt")
    known = upload(client, invoice("INV-9"), "known.txt").get_data(as_text=True)
    assert "Vendor seen on earlier accepted documents" in known and status_pill(known) == "Auto-accepted"
    new = upload(client, invoice("INV-10", vendor="Unknown Supplies Co"), "new.txt").get_data(as_text=True)
    assert status_pill(new) == "Needs review" and "First document from this vendor (Unknown Supplies Co)" in new
    huge = upload(client, invoice("INV-11", total="59,000.00", subtotal="50,000.00", tax="9,000.00"), "huge.txt").get_data(as_text=True)
    assert status_pill(huge) == "Needs review" and "Total is much higher than usual for Northwind Traders Ltd" in huge


def test_first_documents_are_not_flagged_for_new_vendors(client, user, aws):
    page = upload(client, invoice("INV-1", vendor="Brand New Vendor"), "first.txt").get_data(as_text=True)
    assert status_pill(page) == "Auto-accepted" and "First document from this vendor" not in page


# ---------------------------------------------------------------- overview

def test_overview_shows_spend_by_vendor_and_month(client, user, aws):
    upload(client, invoice("INV-1"), "a.txt"); upload(client, invoice("INV-2", vendor="Kavya Print Works", total="590.00", subtotal="500.00", tax="90.00"), "b.txt")
    upload(client, BAD_INVOICE, "bad.txt")  # needs review, so it is not counted as spend
    page = client.get("/").get_data(as_text=True)
    spend = lambda name: re.search(rf'data-spend="{name}".*?<div class="value">\s*([^<\s]+)', page, re.S).group(1)
    assert spend("total") == "1,770.00" and spend("tax") == "270.00"
    assert 'title="Northwind Traders Ltd"' in page and 'title="Kavya Print Works"' in page and 'title="2026-11"' in page
    assert "across 2 accepted documents" in page


def test_overview_shows_sample_accuracy(client, user):
    upload(client, INVOICE, "inv.txt")
    page = client.get("/").get_data(as_text=True)
    assert "Extraction accuracy" in page and "labelled samples" in page and "Line items" in page and "real documents will score lower" in page


# -------------------------------------------- final hardening and performance

def test_csv_export_neutralises_spreadsheet_formulas(client, user, aws):
    upload(client, b"=cmd|' /C calc'!A0\nInvoice Number: INV-5\nInvoice Date: 2026-11-03\nTotal: 5.00\n", "evil.txt", doc_type="Invoice")
    record = only_record(aws)
    assert record["extracted_fields"]["Vendor"].startswith("=cmd")
    row = client.get("/export/csv").get_data(as_text=True).splitlines()[1]
    assert ",'=cmd|" in row or ",\"'=cmd|" in row
    assert json.loads(client.get("/export/json").data)[0]["Vendor"].startswith("=cmd")  # JSON keeps the true value


def test_account_document_cap(client, user, aws, monkeypatch):
    import app as app_module
    monkeypatch.setattr(app_module, "MAX_DOCUMENTS", 1)
    upload(client, INVOICE, "one.txt")
    page = upload(client, BAD_INVOICE, "two.txt").get_data(as_text=True)
    assert "An account can hold up to 1 documents" in page and len(aws.documents.items) == 1 and len(aws.s3.objects) == 1


def test_unexpected_extraction_error_does_not_leak_details(client, user, aws, monkeypatch):
    import extraction
    def boom(*args, **kwargs):
        raise KeyError("/srv/secret/internal/path.py line 42")
    monkeypatch.setattr(extraction, "process", boom)
    page = upload(client, INVOICE, "inv.txt").get_data(as_text=True)
    assert "could not be read" in page and "secret" not in page and aws.documents.items == {}


def test_unexpected_server_error_shows_a_plain_page(client, user, monkeypatch):
    import app as app_module
    app_module.app.config["PROPAGATE_EXCEPTIONS"] = False
    monkeypatch.setattr(app_module, "review_insights", lambda records: 1 / 0)
    try:
        response = client.get("/")
    finally:
        app_module.app.config["PROPAGATE_EXCEPTIONS"] = None
    assert response.status_code == 500 and b"Something went wrong on our side" in response.data and b"ZeroDivisionError" not in response.data


def test_static_files_are_versioned_cached_and_compressed(client, user):
    page = client.get("/").get_data(as_text=True)
    urls = re.findall(r'(?:href|src)="(/static/[^"]+)"', page)
    assert len(urls) == 5 and all(re.search(r"\?v=[0-9a-f]{12}$", url) for url in urls)
    plain = client.get(urls[1])
    assert plain.headers["Cache-Control"] == "public, max-age=31536000, immutable" and "Content-Encoding" not in plain.headers
    squeezed = client.get(urls[1], headers={"Accept-Encoding": "gzip, br"})
    import gzip
    assert squeezed.headers["Content-Encoding"] == "gzip" and gzip.decompress(squeezed.data) == plain.data
    assert len(squeezed.data) < len(plain.data) / 2
    assert client.get("/static/style.css").headers.get("Cache-Control") != "public, max-age=31536000, immutable"  # unversioned: not pinned


def test_pages_are_compressed_and_private_pages_are_not_stored(client, user):
    response = client.get("/", headers={"Accept-Encoding": "gzip"})
    import gzip
    assert response.headers["Content-Encoding"] == "gzip" and b"Welcome back" in gzip.decompress(response.data)
    assert response.headers["Cache-Control"] == "no-store" and "Accept-Encoding" in response.headers["Vary"]
    for header in ("Permissions-Policy", "Cross-Origin-Opener-Policy", "Content-Security-Policy", "X-Frame-Options"):
        assert header in response.headers
    assert "script-src 'self'" in response.headers["Content-Security-Policy"]


def test_template_labels_with_punctuation_still_match(client, user, aws):
    add_template(client, field_labels_0="Policy No.:, Ref #", field_labels_1="Insured:")
    stored = aws.users.items[user["email"]]["templates"][0]["fields"]
    assert stored[0]["labels"] == ["Policy No.", "Ref #"] and stored[1]["labels"] == ["Insured"]
    upload(client, b"POLICY SCHEDULE\nPolicy No.: PL-7\nInsured: Meera Joshi\n", "p.txt")
    assert only_record(aws)["extracted_fields"]["Policy number"] == "PL-7"
    aws.documents.items.clear()
    upload(client, b"POLICY SCHEDULE\nRef # PL-9\nInsured: Meera Joshi\n", "p2.txt")
    assert only_record(aws)["extracted_fields"]["Policy number"] == "PL-9"
