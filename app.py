from __future__ import annotations

import csv
import hmac
import io
import json
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from functools import wraps

from flask import Flask, Response, abort, flash, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

import app_aws
import extraction
from extraction import AUTO_DETECT, DOC_TYPES, SCHEMAS

# "Needs review" and "Auto-accepted" are set by the confidence gate; a reviewer
# then moves a document to "Approved" or "Rejected".
STATUSES = ["Needs review", "Auto-accepted", "Approved", "Rejected"]
REVIEWER_STATUSES = ["Needs review", "Approved", "Rejected"]

MAX_FAILED_LOGINS = 5
LOCKOUT_MINUTES = 15
EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
DEV_SECRET = "development-only-change-this-secret-before-hosting"
DUMMY_HASH = generate_password_hash(secrets.token_hex(16))

app = Flask(__name__)
app.secret_key = os.environ.get("SMARTDOCS_SECRET_KEY", DEV_SECRET)
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
# Set SMARTDOCS_COOKIE_SECURE=1 once the site is served over HTTPS.
app.config["SESSION_COOKIE_SECURE"] = os.environ.get("SMARTDOCS_COOKIE_SECURE") == "1"
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(hours=12)
app.config["MAX_CONTENT_LENGTH"] = 25 * 1024 * 1024
if app.secret_key == DEV_SECRET:
    app.logger.warning("SMARTDOCS_SECRET_KEY is not set; using the development key. Do not host the app like this.")


def csrf_token() -> str:
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    return session["csrf_token"]


app.jinja_env.globals["csrf_token"] = csrf_token


@app.before_request
def check_csrf():
    """Every state-changing request must carry the token issued to this session."""
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        sent = request.form.get("csrf_token", "")
        expected = session.get("csrf_token", "")
        if not expected or not hmac.compare_digest(sent, expected):
            abort(400, description="This form has expired or was not sent from SmartDocs. Go back, reload the page, and try again.")


@app.after_request
def security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; style-src 'self' https://fonts.googleapis.com; font-src https://fonts.gstatic.com; "
        "img-src 'self' data:; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'")
    if "user_id" in session:
        response.headers.setdefault("Cache-Control", "no-store")  # private pages stay out of shared caches
    return response


def start_session(user_id: str, name: str) -> None:
    session.clear()  # a fresh session (and CSRF token) on every login
    session.permanent = True
    session["user_id"] = user_id
    session["user_name"] = name


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if "user_id" not in session:
            flash("Please log in to continue.", "error")
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapped


def tenant() -> str:
    return str(session["user_id"])


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def view_record(r: dict) -> dict:
    """Add the template-facing names (id, status, notes, summary) to a stored record."""
    # DynamoDB does not preserve map key order, so restore the schema's field order.
    stored = r.get("extracted_fields", {})
    schema = SCHEMAS.get(r.get("document_type", ""), [])
    fields = {key: stored[key] for key in schema if key in stored}
    fields.update((key, value) for key, value in stored.items() if key not in fields)
    status = r.get("review_status", "Needs review")
    summary = next((f"{key}: {value}" for key, value in fields.items() if str(value).strip()), "")
    return {
        **r,
        "extracted_fields": fields,
        "id": r["document_key"],
        "status": status if status in STATUSES else "Needs review",  # older records used "Pending"
        "notes": r.get("reviewer_notes", ""),
        "summary": summary[:80],
        # DynamoDB returns numbers as Decimal; templates and JSON want plain ints.
        "confidence": {key: int(value) for key, value in r.get("confidence", {}).items()},
        "overall_confidence": int(r["overall_confidence"]) if r.get("overall_confidence") is not None else None,
        "review_reasons": list(r.get("review_reasons", [])),
        "history": [dict(entry) for entry in r.get("history", [])],
    }


def rows(status="All", query=""):
    records = [view_record(r) for r in app_aws.list_tenant_documents(tenant())]
    if status != "All":
        records = [r for r in records if r["status"] == status]
    if query:
        q = query.lower()
        records = [r for r in records if q in r.get("filename", "").lower() or q in r.get("source_text", "").lower()
                   or q in json.dumps(r["extracted_fields"]).lower()]
    return records


@app.route("/signup", methods=["GET", "POST"])
def signup():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        if not name or len(name) > 80 or not EMAIL_RE.fullmatch(email) or len(email) > 254:
            flash("Enter your name and a valid email address.", "error")
            return render_template("signup.html")
        if not 8 <= len(password) <= 128:
            flash("Password must be at least 8 characters.", "error")
            return render_template("signup.html")
        try:
            user_id = app_aws.create_user(email, name, generate_password_hash(password))
            start_session(user_id, name)
            return redirect(url_for("index"))
        except (ValueError, RuntimeError) as exc:
            flash(str(exc), "error")
    return render_template("signup.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        try:
            user = app_aws.get_user_by_email(email) if email else None
        except RuntimeError as exc:
            flash(str(exc), "error")
            return render_template("login.html")
        now = datetime.now(timezone.utc)
        locked_until = user.get("locked_until", "") if user else ""
        if locked_until and locked_until > now.isoformat(timespec="seconds"):
            minutes = max(1, round((datetime.fromisoformat(locked_until) - now).total_seconds() / 60))
            flash(f"Too many failed attempts. Try again in about {minutes} minute(s).", "error")
            return render_template("login.html"), 429
        if user and len(password) <= 128 and check_password_hash(user["password_hash"], password):
            if user.get("failed_logins") or locked_until:
                app_aws.set_login_failures(email, 0, "")
            start_session(user["user_id"], user["name"])
            return redirect(url_for("index"))
        if not user:
            check_password_hash(DUMMY_HASH, password[:128])  # same work as a real check, so timing reveals nothing
        if user:
            # Count failures on the account; lock it for a while after too many.
            failures = int(user.get("failed_logins", 0)) + 1
            lock = (now + timedelta(minutes=LOCKOUT_MINUTES)).isoformat(timespec="seconds") if failures >= MAX_FAILED_LOGINS else ""
            app_aws.set_login_failures(email, 0 if lock else failures, lock)
        flash("Email or password is incorrect.", "error")
    return render_template("login.html")


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.get("/")
@login_required
def index():
    current = rows()
    counts = {state: sum(1 for row in current if row["status"] == state) for state in STATUSES}
    return render_template("index.html", counts=counts, doc_types=[AUTO_DETECT, *DOC_TYPES], user_name=session.get("user_name"))


@app.post("/upload")
@login_required
def upload():
    file = request.files.get("document")
    if not file or not file.filename:
        flash("Choose a file first.", "error"); return redirect(url_for("index"))
    filename = secure_filename(file.filename)[-120:]
    if "." not in filename.strip("."):
        # Names in non-Latin scripts lose everything but the extension; keep the file usable.
        extension = file.filename.rsplit(".", 1)[-1].lower() if "." in file.filename else ""
        filename = f"document.{secure_filename(extension)}" if extension else "document"
    data = file.read()
    existing = app_aws.list_tenant_documents(tenant())
    try:
        result = extraction.process(data, filename, request.form.get("document_type", AUTO_DETECT), existing)
    except extraction.UploadError as exc:
        flash(str(exc), "error"); return redirect(url_for("index"))
    except RuntimeError:
        raise
    except Exception as exc:
        app.logger.exception("Extraction failed for %s", filename)
        flash(f"Could not process document: {exc}", "error"); return redirect(url_for("index"))

    # The original file goes to S3 and the tracking record to DynamoDB before anyone
    # reviews it, so every upload is accounted for even if the reviewer never returns.
    s3_key = app_aws.upload_document(data, filename, tenant(), file.mimetype or "application/octet-stream")
    try:
        document_key = _save_upload(filename, result, s3_key)
    except Exception:
        app_aws.delete_document_object(s3_key)  # do not leave a stored file with no record
        raise
    if result["status"] == "Auto-accepted":
        flash(f"Auto-accepted: every check passed with {result['overall_confidence']}% confidence. You can still edit it below.", "success")
    else:
        flash(f"Sent to review: {len(result['reasons'])} thing(s) need a person to check.", "error")
    return redirect(url_for("record", record_id=document_key))


def _save_upload(filename: str, result: dict, s3_key: str) -> str:
    return app_aws.save_document_record(
        tenant(), filename, result["document_type"], s3_key, result["values"],
        source_text=result["source_text"], status=result["status"],
        extra={
            "confidence": result["confidence"],
            "overall_confidence": result["overall_confidence"],
            "review_reasons": result["reasons"],
            "auto_decision": result["status"],
            "type_detected": result["type_detected"],
            "extraction_method": result["extraction_method"],
            "ocr_confidence": result["ocr_confidence"],
            "file_type": result["file_type"],
            "file_size": result["file_size"],
            "checksum_sha256": result["checksum_sha256"],
            "history": [{"at": now_iso(), "by": session.get("user_name", "User"), "action": "Uploaded", "changes": []}, {
                "at": now_iso(), "by": "SmartDocs (automatic)",
                "action": "Auto-accepted" if result["status"] == "Auto-accepted" else "Sent to review",
                "changes": result["reasons"] or [f"All checks passed at {result['overall_confidence']}% confidence"],
            }],
        },
    )


@app.get("/queue")
@login_required
def queue():
    status = request.args.get("status", "All")
    if status not in {"All", *STATUSES}:
        status = "All"
    query = request.args.get("q", "")
    return render_template("queue.html", records=rows(status, query), status=status, query=query, statuses=["All", *STATUSES])


@app.get("/record/<path:record_id>")
@login_required
def record(record_id):
    item = app_aws.get_document_record(tenant(), record_id)
    if not item:
        flash("Record not found.", "error"); return redirect(url_for("queue"))
    item = view_record(item)
    return render_template("review.html", item=item, fields=list(item["extracted_fields"]), values=item["extracted_fields"],
                           reviewer_statuses=REVIEWER_STATUSES, threshold=extraction.REVIEW_THRESHOLD)


@app.post("/record/<path:record_id>/update")
@login_required
def update(record_id):
    item = app_aws.get_document_record(tenant(), record_id)
    if not item:
        flash("Record not found.", "error"); return redirect(url_for("queue"))
    # Field names come from the stored record, never from the submitted form.
    before = view_record(item)
    fields = list(before["extracted_fields"])
    values = {key: request.form.get(f"field_{i}", "").strip()[:2000] for i, key in enumerate(fields)}
    status = request.form.get("status", "Needs review")
    if status not in REVIEWER_STATUSES:
        status = "Needs review"
    # Re-run the checks on the corrected values so fixed problems disappear from the record.
    issues = extraction.run_checks(item["document_type"], values, app_aws.list_tenant_documents(tenant()), skip_key=record_id)
    notes = request.form.get("notes", "").strip()[:2000]
    # Review history: who changed which field, and what they decided.
    changes = [f"{key}: “{before['extracted_fields'][key]}” → “{values[key]}”" for key in fields
               if str(before["extracted_fields"][key]).strip() != values[key]]
    if notes != before["notes"]:
        changes.append("Notes updated")
    entry = {"at": now_iso(), "by": session.get("user_name", "User"), "action": f"Marked {status}", "changes": changes}
    history = (before["history"] + [entry])[-50:]
    app_aws.update_document_record(tenant(), record_id, values, status, notes, reasons=issues, history=history)
    flash("Record updated.", "success"); return redirect(url_for("record", record_id=record_id))


@app.get("/export/<kind>")
@login_required
def export(kind):
    data = [{"id": row["id"], "filename": row["filename"], "document_type": row["document_type"], "created_at": row["created_at"],
             "status": row["status"], "overall_confidence": row["overall_confidence"], "notes": row["notes"],
             **row["extracted_fields"]} for row in rows()]
    if kind == "json":
        return Response(json.dumps(data, indent=2), mimetype="application/json", headers={"Content-Disposition": "attachment; filename=smartdocs_records.json"})
    if kind == "csv":
        # Records of different document types have different fields; use every column seen.
        fieldnames = ["id", "filename", "document_type", "created_at", "status", "overall_confidence", "notes"]
        for row in data:
            fieldnames.extend(key for key in row if key not in fieldnames)
        output = io.StringIO(); writer = csv.DictWriter(output, fieldnames=fieldnames, restval=""); writer.writeheader(); writer.writerows(data)
        return Response(output.getvalue(), mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=smartdocs_records.csv"})
    flash("Unknown export format.", "error"); return redirect(url_for("queue"))


@app.errorhandler(400)
def bad_request(error):
    return render_template("error.html", message=error.description), 400


@app.errorhandler(404)
def not_found(_error):
    return render_template("error.html", message="That page does not exist."), 404


@app.errorhandler(413)
def too_large(_error):
    flash("File is too large. Maximum upload size is 25 MB.", "error"); return redirect(url_for("index"))


@app.errorhandler(RuntimeError)
def service_error(error):
    # Storage/OCR failures (wrong region, missing table or bucket, no credentials) land here.
    app.logger.error("Service error: %s", error)
    return render_template("error.html", message=str(error)), 503


if __name__ == "__main__":
    # Local development only. On a server, run under gunicorn (see deploy/).
    app.run(host=os.environ.get("SMARTDOCS_HOST", "127.0.0.1"), port=int(os.environ.get("PORT", "5000")), debug=False)
