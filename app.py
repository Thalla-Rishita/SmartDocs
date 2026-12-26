from __future__ import annotations

import csv
import gzip
import hashlib
import hmac
import io
import json
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path

from flask import Flask, Response, abort, flash, g, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

import app_aws
import extraction
from extraction import AUTO_DETECT, DOC_TYPES, SCHEMAS

# "Needs review" and "Auto-accepted" are set by the confidence gate; a reviewer
# then moves a document to "Approved" or "Rejected".
STATUSES = ["Needs review", "Auto-accepted", "Approved", "Rejected"]
REVIEWER_STATUSES = ["Needs review", "Approved", "Rejected"]
PREVIEWABLE = {"pdf", *extraction.IMAGE_SUFFIXES}
PAGE_SIZE = 20
MAX_DOCUMENTS = 500  # per account, so one account cannot fill the bucket
MAX_BATCH = 10      # files per upload
MAX_TEMPLATES = 10  # custom templates per account
TEMPLATE_ROWS = 8   # field rows on the new-template form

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


_asset_versions: dict[str, str] = {}


def asset(filename: str) -> str:
    """URL of a static file with a content hash, so browsers can cache it for a year and still see changes."""
    path = Path(app.static_folder) / filename
    stamp = f"{path.stat().st_mtime_ns}" if path.exists() else "0"
    cached = _asset_versions.get(filename, "")
    if not cached.startswith(stamp + ":"):
        digest = hashlib.sha256(path.read_bytes()).hexdigest()[:12] if path.exists() else "0"
        cached = _asset_versions[filename] = f"{stamp}:{digest}"
    return url_for("static", filename=filename, v=cached.split(":", 1)[1])


app.jinja_env.globals["asset"] = asset
COMPRESSIBLE = {"text/html", "text/css", "text/javascript", "application/javascript", "application/json", "text/csv", "image/svg+xml"}


@app.after_request
def finish_response(response):
    # Security headers on everything.
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()")
    response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
    response.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; script-src 'self'; style-src 'self' https://fonts.googleapis.com; "
        "font-src https://fonts.gstatic.com; img-src 'self' data:; connect-src 'self'; object-src 'none'; "
        "base-uri 'self'; form-action 'self'; frame-ancestors 'none'")
    # Caching: versioned static files for a year; private pages never stored.
    if request.endpoint == "static":
        if request.args.get("v"):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    elif "user_id" in session:
        response.headers.setdefault("Cache-Control", "no-store")
    # Compression for text responses when the browser accepts it.
    if (response.status_code == 200 and response.mimetype in COMPRESSIBLE and "Content-Encoding" not in response.headers
            and "gzip" in request.headers.get("Accept-Encoding", "").lower() and request.method != "HEAD"):
        response.direct_passthrough = False
        body = response.get_data()
        if len(body) >= 600:
            response.set_data(gzip.compress(body, compresslevel=6))
            response.headers["Content-Encoding"] = "gzip"
            response.headers.pop("ETag", None)  # the stored ETag described the uncompressed bytes
        response.headers.add("Vary", "Accept-Encoding")
    return response


def start_session(user_id: str, name: str, email: str, threshold=None) -> None:
    session.clear()  # a fresh session (and CSRF token) on every login
    session.permanent = True
    session["user_id"] = user_id
    session["user_name"] = name
    session["email"] = email
    session["threshold"] = clamp_threshold(threshold)


def clamp_threshold(value) -> int:
    try:
        return min(95, max(50, int(value)))
    except (TypeError, ValueError):
        return extraction.REVIEW_THRESHOLD


def user_threshold() -> int:
    return clamp_threshold(session.get("threshold"))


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


def user_templates() -> list[dict]:
    """The logged-in user's custom document templates (read once per request)."""
    if "templates" not in g:
        user = app_aws.get_user_by_email(session["email"]) if session.get("email") else None
        g.templates = [
            {"name": str(t["name"]), "keywords": [str(k) for k in t.get("keywords", [])],
             "fields": [{"name": str(f["name"]), "labels": [str(label) for label in f.get("labels", [])],
                         "kind": str(f.get("kind", "Text")), "required": bool(f.get("required"))} for f in t.get("fields", [])]}
            for t in (user or {}).get("templates", [])]
    return g.templates


def type_choices() -> list[str]:
    return [*DOC_TYPES, *(t["name"] for t in user_templates())]


def view_record(r: dict) -> dict:
    """Add the template-facing names (id, status, notes, summary) to a stored record."""
    # DynamoDB does not preserve map key order, so restore the order the fields were extracted in.
    stored = r.get("extracted_fields", {})
    order = list(r.get("field_order") or SCHEMAS.get(r.get("document_type", ""), []))
    fields = {key: stored[key] for key in order if key in stored}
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
        "line_items": [{key: str(value) for key, value in dict(row).items()} for row in r.get("line_items", [])],
    }


def rows(status="All", query=""):
    records = [view_record(r) for r in app_aws.list_tenant_documents(tenant())]
    if status != "All":
        records = [r for r in records if r["status"] == status]
    if query:
        q = query.lower()
        records = [r for r in records if q in r.get("filename", "").lower() or q in r.get("source_text", "").lower()
                   or q in json.dumps(r["extracted_fields"]).lower() or q in json.dumps(r["line_items"]).lower()]
    return records


# ------------------------------------------------------------------ accounts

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
            app_aws.create_user(email, name, generate_password_hash(password))
            flash("Account created. Log in to continue.", "success")
            session["signup_email"] = email  # pre-fills the login form; kept out of the URL
            return redirect(url_for("login"))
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
            start_session(user["user_id"], user["name"], email, user.get("review_threshold"))
            return redirect(url_for("index"))
        if not user:
            check_password_hash(DUMMY_HASH, password[:128])  # same work as a real check, so timing reveals nothing
        if user:
            # Count failures on the account; lock it for a while after too many.
            failures = int(user.get("failed_logins", 0)) + 1
            lock = (now + timedelta(minutes=LOCKOUT_MINUTES)).isoformat(timespec="seconds") if failures >= MAX_FAILED_LOGINS else ""
            app_aws.set_login_failures(email, 0 if lock else failures, lock)
        flash("Email or password is incorrect.", "error")
    return render_template("login.html", prefill_email=session.pop("signup_email", ""))


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ------------------------------------------------------------------ overview

def spend_summary(records: list[dict]) -> dict | None:
    """Totals by vendor and by month from accepted invoices, receipts and purchase orders."""
    by_currency: dict[str, list[dict]] = {}
    for row in records:
        vendor_field = extraction.VENDOR_FIELD.get(row["document_type"])
        total = extraction.parse_amount(str(row["extracted_fields"].get("Total", ""))) if vendor_field else None
        if not total or row["status"] not in extraction.TRUSTED_STATUSES:
            continue
        fields = row["extracted_fields"]
        dated = next((extraction.parse_date(str(fields[name])) for name in ("Invoice date", "Date", "Order date")
                      if str(fields.get(name, "")).strip()), None)
        by_currency.setdefault(str(fields.get("Currency", "")).strip().upper() or "no currency", []).append({
            "vendor": str(fields.get(vendor_field, "")).strip() or "Unknown", "total": total,
            "tax": extraction.parse_amount(str(fields.get("Tax", ""))) or 0.0,
            "month": dated.strftime("%Y-%m") if dated else row.get("created_at", "")[:7]})
    if not by_currency:
        return None
    currency = max(by_currency, key=lambda code: len(by_currency[code]))
    entries = by_currency[currency]
    vendors: dict[str, float] = {}
    months: dict[str, float] = {}
    for entry in entries:
        vendors[entry["vendor"]] = vendors.get(entry["vendor"], 0) + entry["total"]
        months[entry["month"]] = months.get(entry["month"], 0) + entry["total"]
    return {
        "currency": currency, "documents": len(entries),
        "total": sum(entry["total"] for entry in entries), "tax": sum(entry["tax"] for entry in entries),
        "vendors": sorted(vendors.items(), key=lambda item: -item[1])[:6],
        "months": sorted(months.items())[-6:],
        "other_currencies": sorted(code for code in by_currency if code != currency),
    }


def review_insights(records: list[dict]) -> dict:
    """Why documents needed review, which fields people corrected, and how the gate's decisions held up."""
    reasons: dict[str, int] = {}
    corrections: dict[str, int] = {}
    buckets = {"Below 50%": 0, "50–69%": 0, "70–84%": 0, "85–100%": 0}
    gate = {"accepted": 0, "accepted_then_changed": 0, "reviewed": 0, "approved": 0, "rejected": 0, "waiting": 0}
    for row in records:
        score = row["overall_confidence"]
        if score is not None:
            buckets["Below 50%" if score < 50 else "50–69%" if score < 70 else "70–84%" if score < 85 else "85–100%"] += 1
        changed = set()
        for entry in row["history"]:
            if entry.get("by") == "SmartDocs (automatic)" and entry.get("action") == "Sent to review":
                for reason in entry.get("changes", []):
                    label = re.sub(r"\s*\(.*\)$", "", str(reason))
                    for prefix in ("Possible duplicate", "First document from this vendor", "Total is much higher than usual", "Line items add up"):
                        label = prefix if label.startswith(prefix) else label
                    label = "Line items do not add up" if label == "Line items add up" else label
                    reasons[label] = reasons.get(label, 0) + 1
            changed.update(entry.get("fields_changed", []))
        for field in changed:
            corrections[field] = corrections.get(field, 0) + 1
        decision = row.get("auto_decision")
        if decision == "Auto-accepted":
            gate["accepted"] += 1
            gate["accepted_then_changed"] += bool(changed)
        elif decision == "Needs review":
            gate["reviewed"] += 1
            gate["approved" if row["status"] == "Approved" else "rejected" if row["status"] == "Rejected" else "waiting"] += 1
    top = lambda counts: sorted(counts.items(), key=lambda item: -item[1])[:8]
    return {"reasons": top(reasons), "corrections": top(corrections), "buckets": list(buckets.items()), "gate": gate}


def sample_accuracy() -> dict | None:
    """Precision and recall on the labelled samples, as last written by `python evaluate.py --save`."""
    try:
        return json.loads((Path(__file__).resolve().parent / "samples" / "evaluation.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


@app.get("/")
def index():
    if "user_id" not in session:
        return render_template("landing.html", accuracy=sample_accuracy())
    current = rows()
    counts = {state: sum(1 for row in current if row["status"] == state) for state in STATUSES}
    scored = [row["overall_confidence"] for row in current if row["overall_confidence"] is not None]
    gated = [row for row in current if row.get("auto_decision")]
    by_type: dict[str, int] = {}
    for row in current:
        by_type[row["document_type"]] = by_type.get(row["document_type"], 0) + 1
    stats = {
        "total": len(current),
        "counts": counts,
        "average_confidence": round(sum(scored) / len(scored)) if scored else None,
        # Share of documents the gate accepted without a person, over those it has judged.
        "auto_rate": round(100 * sum(1 for row in gated if row["auto_decision"] == "Auto-accepted") / len(gated)) if gated else None,
        "by_type": sorted(by_type.items(), key=lambda item: -item[1]),
    }
    return render_template("index.html", stats=stats, recent=current[:5], user_name=session.get("user_name"),
                           spend=spend_summary(current), insights=review_insights(current), accuracy=sample_accuracy(),
                           threshold=user_threshold())


@app.get("/insights")
@login_required
def insights():
    return redirect(url_for("index"))  # insights now live on the overview page


# ----------------------------------------------------------------- documents

@app.get("/upload")
@login_required
def upload_page():
    return redirect(url_for("queue"))  # the upload box now sits on the documents page


def clean_filename(original: str) -> str:
    filename = secure_filename(original)[-120:]
    if "." not in filename.strip("."):
        # Names in non-Latin scripts lose everything but the extension; keep the file usable.
        extension = original.rsplit(".", 1)[-1].lower() if "." in original else ""
        filename = f"document.{secure_filename(extension)}" if extension else "document"
    return filename


@app.post("/upload")
@login_required
def upload():
    files = [file for file in request.files.getlist("document") if file and file.filename]
    if not files:
        flash("Choose a file first.", "error"); return redirect(url_for("queue"))
    if len(files) > MAX_BATCH:
        flash(f"Upload up to {MAX_BATCH} files at a time.", "error"); return redirect(url_for("queue"))
    wanted_type = request.form.get("document_type", AUTO_DETECT)
    existing = app_aws.list_tenant_documents(tenant())
    if len(existing) + len(files) > MAX_DOCUMENTS:
        flash(f"An account can hold up to {MAX_DOCUMENTS} documents. Delete some you no longer need, then upload again.", "error")
        return redirect(url_for("queue"))
    saved, failed = [], []
    for file in files:
        filename = clean_filename(file.filename)
        data = file.read()
        try:
            result = extraction.process(data, filename, wanted_type, existing, threshold=user_threshold(), templates=user_templates())
        except extraction.UploadError as exc:
            failed.append(f"{filename}: {exc}"); continue
        except RuntimeError:
            raise
        except Exception:
            app.logger.exception("Extraction failed for %s", filename)
            failed.append(f"{filename}: could not be read. The file may be damaged or in an unusual format."); continue
        # The original file goes to S3 and the tracking record to DynamoDB before anyone
        # reviews it, so every upload is accounted for even if the reviewer never returns.
        s3_key = app_aws.upload_document(data, filename, tenant(), file.mimetype or "application/octet-stream")
        try:
            document_key = _save_upload(filename, result, s3_key)
        except Exception:
            app_aws.delete_document_object(s3_key)  # do not leave a stored file with no record
            raise
        saved.append((document_key, result))
        # Later files in the same batch are checked against this one too (duplicates, vendor history).
        existing.append({"document_key": document_key, "document_type": result["document_type"], "filename": filename,
                         "extracted_fields": result["values"], "review_status": result["status"]})
    for message in failed:
        flash(message, "error")
    if len(files) == 1 and saved:
        document_key, result = saved[0]
        if result["status"] == "Auto-accepted":
            flash(f"Auto-accepted: every check passed with {result['overall_confidence']}% confidence. You can still edit it below.", "success")
        else:
            flash(f"Sent to review: {len(result['reasons'])} thing(s) need a person to check.", "error")
        return redirect(url_for("record", record_id=document_key))
    if saved:
        accepted = sum(1 for _, result in saved if result["status"] == "Auto-accepted")
        flash(f"{len(saved)} document(s) added: {accepted} auto-accepted, {len(saved) - accepted} need review.", "success")
    return redirect(url_for("queue", status="Needs review" if any(r["status"] == "Needs review" for _, r in saved) else None))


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
            "review_threshold": result["threshold"],
            "field_order": result["field_order"],
            "line_items": result["line_items"],
            "vendor_known": result["vendor_known"],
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
    query = request.args.get("q", "").strip()[:200]
    everything = rows("All", query)
    counts = {"All": len(everything), **{state: sum(1 for row in everything if row["status"] == state) for state in STATUSES}}
    records = everything if status == "All" else [row for row in everything if row["status"] == status]
    pages = max(1, -(-len(records) // PAGE_SIZE))
    try:
        page = min(max(1, int(request.args.get("page", "1"))), pages)
    except ValueError:
        page = 1
    return render_template("queue.html", records=records[(page - 1) * PAGE_SIZE: page * PAGE_SIZE], total=len(records),
                           status=status, query=query, statuses=["All", *STATUSES], counts=counts, page=page, pages=pages,
                           doc_types=[AUTO_DETECT, *type_choices()], threshold=user_threshold(), max_batch=MAX_BATCH,
                           max_ocr_pages=extraction.MAX_OCR_PAGES)


def decide_record(item: dict, values: dict, status: str, notes: str, action: str, existing: list[dict]) -> None:
    """Store a reviewer's decision: re-run the checks on the final values and add a history entry."""
    before = view_record(item)
    fields = list(before["extracted_fields"])
    template = extraction.find_template(item["document_type"], user_templates())
    # Re-run the checks on the corrected values so fixed problems disappear from the record.
    issues = extraction.run_checks(item["document_type"], values, existing, skip_key=item["document_key"], template=template)
    changed = [key for key in fields if str(before["extracted_fields"][key]).strip() != values[key]]
    changes = [f"{key}: “{before['extracted_fields'][key]}” → “{values[key]}”" for key in changed]
    if notes != before["notes"]:
        changes.append("Notes updated")
    entry = {"at": now_iso(), "by": session.get("user_name", "User"), "action": action, "changes": changes, "fields_changed": changed}
    app_aws.update_document_record(tenant(), item["document_key"], values, status, notes, reasons=issues,
                                   history=(before["history"] + [entry])[-50:])


@app.post("/bulk")
@login_required
def bulk():
    """Approve or reject several documents at once."""
    status = {"approve": "Approved", "reject": "Rejected"}.get(request.form.get("action", ""))
    keys = request.form.getlist("ids")[:PAGE_SIZE * 5]
    if not status or not keys:
        flash("Tick at least one document first.", "error"); return redirect(url_for("queue"))
    existing = app_aws.list_tenant_documents(tenant())
    owned = {record["document_key"]: record for record in existing}  # only this account's documents
    done = 0
    for key in keys:
        item = owned.get(key)
        if item:
            values = {name: str(value) for name, value in view_record(item)["extracted_fields"].items()}
            decide_record(item, values, status, item.get("reviewer_notes", ""), f"Marked {status} (bulk)", existing)
            done += 1
    flash(f"{done} document(s) marked {status.lower()}.", "success")
    return redirect(url_for("queue", status=request.form.get("return_status") if request.form.get("return_status") in STATUSES else None))


# ----------------------------------------------------------- review workspace

@app.get("/record/<path:record_id>")
@login_required
def record(record_id):
    item = app_aws.get_document_record(tenant(), record_id)
    if not item:
        flash("Record not found.", "error"); return redirect(url_for("queue"))
    item = view_record(item)
    waiting = [row["id"] for row in rows("Needs review") if row["id"] != record_id]
    return render_template("review.html", item=item, fields=list(item["extracted_fields"]), values=item["extracted_fields"],
                           threshold=clamp_threshold(item.get("review_threshold") or user_threshold()),
                           has_preview=file_type(item) in PREVIEWABLE, doc_types=type_choices(),
                           next_id=waiting[0] if waiting else None, waiting=len(waiting))


def file_type(item: dict) -> str:
    return item.get("file_type") or (item.get("filename", "").rsplit(".", 1)[-1].lower() if "." in item.get("filename", "") else "")


@app.get("/record/<path:record_id>/preview")
@login_required
def preview(record_id):
    item = app_aws.get_document_record(tenant(), record_id)
    if not item or not item.get("s3_key") or file_type(item) not in PREVIEWABLE:
        abort(404)
    picture = extraction.render_preview(app_aws.get_document_bytes(item["s3_key"]), file_type(item))
    if picture is None:
        abort(404)
    return Response(picture, mimetype="image/png", headers={"Cache-Control": "private, max-age=3600"})


@app.get("/record/<path:record_id>/download")
@login_required
def download(record_id):
    item = app_aws.get_document_record(tenant(), record_id)
    if not item or not item.get("s3_key"):
        flash("The original file is not available.", "error"); return redirect(url_for("queue"))
    return redirect(app_aws.presigned_download_url(item["s3_key"], item.get("filename", "document")))


@app.route("/record/<path:record_id>/delete", methods=["GET", "POST"])
@login_required
def delete(record_id):
    item = app_aws.get_document_record(tenant(), record_id)
    if not item:
        flash("Record not found.", "error"); return redirect(url_for("queue"))
    if request.method == "GET":
        return render_template("confirm_delete.html", item=view_record(item))
    app_aws.delete_document_record(tenant(), record_id)
    app_aws.delete_document_object(item.get("s3_key", ""))
    flash(f"Deleted {item.get('filename', 'document')} and its original file.", "success")
    return redirect(url_for("queue"))


@app.post("/record/<path:record_id>/update")
@login_required
def update(record_id):
    item = app_aws.get_document_record(tenant(), record_id)
    if not item:
        flash("Record not found.", "error"); return redirect(url_for("queue"))
    # Field names come from the stored record, never from the submitted form.
    fields = list(view_record(item)["extracted_fields"])
    values = {key: request.form.get(f"field_{i}", "").strip()[:2000] for i, key in enumerate(fields)}
    status = request.form.get("status", "Needs review")
    if status not in REVIEWER_STATUSES:
        status = "Needs review"
    decide_record(item, values, status, request.form.get("notes", "").strip()[:2000], f"Marked {status}",
                  app_aws.list_tenant_documents(tenant()))
    flash({"Approved": "Approved.", "Rejected": "Rejected.", "Needs review": "Saved. Still waiting for a decision."}[status], "success")
    return redirect(url_for("record", record_id=record_id))


@app.post("/record/<path:record_id>/reprocess")
@login_required
def reprocess(record_id):
    """Re-read a document from its stored original as a different document type."""
    item = app_aws.get_document_record(tenant(), record_id)
    document_type = request.form.get("document_type", "")
    if not item or not item.get("s3_key"):
        flash("The original file is not available, so this document cannot be re-extracted.", "error")
        return redirect(url_for("queue"))
    if document_type not in type_choices():
        flash("Choose a document type.", "error"); return redirect(url_for("record", record_id=record_id))
    try:
        result = extraction.process(app_aws.get_document_bytes(item["s3_key"]), item["filename"], document_type,
                                    app_aws.list_tenant_documents(tenant()), threshold=user_threshold(), skip_key=record_id,
                                    templates=user_templates())
    except extraction.UploadError as exc:
        flash(str(exc), "error"); return redirect(url_for("record", record_id=record_id))
    history = [dict(entry) for entry in item.get("history", [])] + [{
        "at": now_iso(), "by": session.get("user_name", "User"), "action": f"Re-extracted as {document_type}",
        "changes": result["reasons"] or [f"All checks passed at {result['overall_confidence']}% confidence"]}]
    app_aws.replace_document_extraction(tenant(), record_id, {
        "document_type": document_type, "type_detected": False, "extracted_fields": result["values"],
        "confidence": result["confidence"], "overall_confidence": result["overall_confidence"],
        "review_reasons": result["reasons"], "review_status": result["status"], "auto_decision": result["status"],
        "review_threshold": result["threshold"], "field_order": result["field_order"], "line_items": result["line_items"],
        "vendor_known": result["vendor_known"], "history": history[-50:]})
    flash(f"Re-extracted as {document_type}: {result['status'].lower()}.", "success")
    return redirect(url_for("record", record_id=record_id))


# ------------------------------------------------------------------ settings

def template_from_form(form, existing_names: set[str]) -> tuple[dict | None, str]:
    """Validate the 'new template' form. Returns (template, error message)."""
    name = " ".join(form.get("template_name", "").split())[:40]
    if len(name) < 2:
        return None, "Give the template a name of at least 2 characters."
    if name.lower() in {choice.lower() for choice in (AUTO_DETECT, *DOC_TYPES)} or name.lower() in existing_names:
        return None, f"A document type called “{name}” already exists. Choose another name."
    fields, seen = [], set()
    for i in range(TEMPLATE_ROWS):
        field_name = " ".join(form.get(f"field_name_{i}", "").split())[:40]
        if not field_name:
            continue
        if field_name.lower() in seen:
            return None, f"The field “{field_name}” is listed twice."
        seen.add(field_name.lower())
        labels = [" ".join(label.split()).rstrip(": ")[:40] for label in form.get(f"field_labels_{i}", "").split(",")]
        kind = form.get(f"field_kind_{i}", "Text")
        fields.append({"name": field_name, "labels": [label for label in labels if label][:6] or [field_name],
                       "kind": kind if kind in extraction.TEMPLATE_KINDS else "Text",
                       "required": form.get(f"field_required_{i}") == "on"})
    if not fields:
        return None, "Add at least one field to the template."
    keywords = [" ".join(word.split())[:40] for word in form.get("template_keywords", "").split(",")]
    return {"name": name, "keywords": [word for word in keywords if word][:8], "fields": fields}, ""


@app.route("/settings", methods=["GET", "POST"])
@login_required
def settings():
    email = session.get("email")
    if not email:  # sessions from before this page existed do not know the email
        session.clear(); flash("Please log in again to open settings.", "error"); return redirect(url_for("login"))
    if request.method == "POST":
        form = request.form.get("form")
        templates = user_templates()
        if form == "profile":
            name = request.form.get("name", "").strip()
            threshold = clamp_threshold(request.form.get("threshold"))
            if not name or len(name) > 80:
                flash("Enter a name of up to 80 characters.", "error")
            else:
                app_aws.update_user(email, {"name": name, "review_threshold": threshold})
                session["user_name"], session["threshold"] = name, threshold
                flash("Settings saved. The new threshold applies to documents you upload from now on.", "success")
        elif form == "password":
            current, new = request.form.get("current_password", ""), request.form.get("new_password", "")
            user = app_aws.get_user_by_email(email)
            if not user or len(current) > 128 or not check_password_hash(user["password_hash"], current):
                flash("Your current password is not correct.", "error")
            elif not 8 <= len(new) <= 128:
                flash("The new password must be at least 8 characters.", "error")
            elif new != request.form.get("confirm_password", ""):
                flash("The new passwords do not match.", "error")
            else:
                app_aws.update_user(email, {"password_hash": generate_password_hash(new)})
                flash("Password changed.", "success")
        elif form == "template_add":
            if len(templates) >= MAX_TEMPLATES:
                flash(f"You can keep up to {MAX_TEMPLATES} templates. Delete one first.", "error")
            else:
                template, error = template_from_form(request.form, {t["name"].lower() for t in templates})
                if error:
                    flash(error, "error")
                else:
                    app_aws.update_user(email, {"templates": [*templates, template]})
                    flash(f"Template “{template['name']}” saved. Choose it when you upload, or let auto-detect find it by its keywords.", "success")
        elif form == "template_delete":
            name = request.form.get("template_name", "")
            app_aws.update_user(email, {"templates": [t for t in templates if t["name"] != name]})
            flash(f"Template “{name}” deleted. Documents already extracted with it are kept.", "success")
        return redirect(url_for("settings"))
    return render_template("settings.html", email=email, threshold=user_threshold(), templates=user_templates(),
                           template_rows=TEMPLATE_ROWS, kinds=extraction.TEMPLATE_KINDS, max_templates=MAX_TEMPLATES)


# -------------------------------------------------------------------- export

@app.get("/export/<kind>")
@login_required
def export(kind):
    records = rows()
    base = lambda row: {"id": row["id"], "filename": row["filename"], "document_type": row["document_type"],
                        "created_at": row["created_at"], "status": row["status"],
                        "overall_confidence": row["overall_confidence"], "notes": row["notes"]}
    if kind == "json":
        data = [{**base(row), **row["extracted_fields"], "line_items": row["line_items"]} for row in records]
        return Response(json.dumps(data, indent=2), mimetype="application/json", headers={"Content-Disposition": "attachment; filename=smartdocs_records.json"})
    if kind == "csv":
        # A cell that starts with = + - or @ would run as a formula when the file is opened in a spreadsheet.
        safe = lambda value: "'" + value if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r") else value
        data = [{key: safe(value) for key, value in {**base(row), "line_item_count": len(row["line_items"]), **row["extracted_fields"]}.items()}
                for row in records]
        # Records of different document types have different fields; use every column seen.
        fieldnames = ["id", "filename", "document_type", "created_at", "status", "overall_confidence", "notes", "line_item_count"]
        for row in data:
            fieldnames.extend(key for key in row if key not in fieldnames)
        output = io.StringIO(); writer = csv.DictWriter(output, fieldnames=fieldnames, restval=""); writer.writeheader(); writer.writerows(data)
        return Response(output.getvalue(), mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=smartdocs_records.csv"})
    flash("Unknown export format.", "error"); return redirect(url_for("queue"))


# -------------------------------------------------------------------- errors

@app.errorhandler(400)
def bad_request(error):
    return render_template("error.html", message=error.description), 400


@app.errorhandler(404)
def not_found(_error):
    return render_template("error.html", message="That page does not exist."), 404


@app.errorhandler(413)
def too_large(_error):
    flash("The upload is too large. The limit is 25 MB in total.", "error"); return redirect(url_for("queue"))


@app.errorhandler(500)
def server_error(_error):
    return render_template("error.html", message="Something went wrong on our side. Please try again."), 500


@app.errorhandler(RuntimeError)
def service_error(error):
    # Storage/OCR failures (wrong region, missing table or bucket, no credentials) land here.
    app.logger.error("Service error: %s", error)
    return render_template("error.html", message=str(error)), 503


if __name__ == "__main__":
    # Local development only. On a server, run under gunicorn (see deploy/).
    app.run(host=os.environ.get("SMARTDOCS_HOST", "127.0.0.1"), port=int(os.environ.get("PORT", "5000")), debug=False)
