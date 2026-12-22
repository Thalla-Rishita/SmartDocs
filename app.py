from __future__ import annotations

import csv
import io
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

import fitz
import pytesseract
from flask import Flask, Response, flash, redirect, render_template, request, url_for, session
from PIL import Image
from docx import Document
from openpyxl import load_workbook
from werkzeug.utils import secure_filename
from werkzeug.security import generate_password_hash, check_password_hash
from functools import wraps
import app_aws

ROOT = Path(__file__).resolve().parent
SCHEMAS = {
    "Invoice": ["Invoice number", "Invoice date", "Vendor", "Subtotal", "Tax", "Total", "Currency"],
    "Receipt": ["Merchant", "Receipt number", "Date", "Subtotal", "Tax", "Total", "Currency", "Payment method"],
    "Purchase order": ["PO number", "Order date", "Buyer", "Supplier", "Delivery date", "Total", "Currency"],
    "Contract": ["Parties", "Effective date", "End date", "Contract value", "Currency", "Key terms"],
    "Resume / CV": ["Name", "Email", "Phone", "Location", "Education", "Skills", "Experience"],
    "Application form": ["Applicant name", "Email", "Phone", "Application date", "Role or program", "Qualifications"],
    "Essay": ["Title", "Author", "Date", "Topic", "Main points", "Summary"],
    "Letter": ["Sender", "Recipient", "Date", "Subject", "Letter type", "Key details"],
    "Report": ["Title", "Organization", "Reporting period", "Date", "Key figures", "Summary"],
    "Employee spreadsheet / database": ["Table or sheet names", "Columns", "Row count", "Sample records", "Notes"],
    "General document": ["Title", "Organization or people", "Dates", "Amounts", "Reference numbers", "Key information"],
}
DOC_TYPES = list(SCHEMAS)
FIELDS = SCHEMAS["Invoice"]
LABELS = {name: name for names in SCHEMAS.values() for name in names}
ALLOWED = {"pdf", "png", "jpg", "jpeg", "tif", "tiff", "bmp", "docx", "xlsx", "csv", "txt"}
app = Flask(__name__)
app.secret_key = os.environ.get("SMARTDOCS_SECRET_KEY", "development-only-change-this-secret-before-hosting")
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["MAX_CONTENT_LENGTH"] = 25 * 1024 * 1024

@app.template_filter("from_json")
def from_json(value):
    return json.loads(value)

# Tesseract is found on PATH by default. TESSERACT_CMD overrides it; on Windows
# the standard installer location is used when present.
if os.environ.get("TESSERACT_CMD"):
    pytesseract.pytesseract.tesseract_cmd = os.environ["TESSERACT_CMD"]
elif os.name == "nt":
    _tess = Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe")
    if _tess.exists():
        pytesseract.pytesseract.tesseract_cmd = str(_tess)


def ocr_image(image_bytes: bytes) -> str:
    """Recognize text in one image or rendered page using local Tesseract OCR."""
    try:
        with Image.open(io.BytesIO(image_bytes)) as image:
            return pytesseract.image_to_string(image.convert("RGB")).strip()
    except pytesseract.TesseractNotFoundError as exc:
        raise RuntimeError(
            "Tesseract OCR is not installed on the server. Install it "
            "(Ubuntu: sudo apt install tesseract-ocr) or set TESSERACT_CMD to its path."
        ) from exc


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if "user_id" not in session:
            flash("Please log in to continue.", "error")
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapped


def extract(data: bytes, filename: str) -> tuple[str, str]:
    pages = []
    suffix = Path(filename).suffix.lower()
    if suffix == ".pdf":
        with fitz.open(stream=data, filetype="pdf") as pdf:
            for page in pdf:
                text = page.get_text().strip()
                if not text:
                    pix = page.get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False)
                    text = ocr_image(pix.tobytes("png"))
                pages.append(text)
        return "\n\n".join(pages), "PDF text with Tesseract OCR fallback"
    if suffix == ".docx":
        doc = Document(io.BytesIO(data))
        return "\n".join(p.text for p in doc.paragraphs if p.text.strip()), "Word document text"
    if suffix == ".xlsx":
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        for sheet in wb:
            pages.append(f"SHEET: {sheet.title}\n" + "\n".join(" | ".join(str(c) if c is not None else "" for c in row) for row in sheet.iter_rows(values_only=True)))
        return "\n\n".join(pages), "Excel workbook tables"
    if suffix == ".csv":
        return data.decode("utf-8-sig", errors="replace"), "CSV table"
    if suffix == ".txt":
        return data.decode("utf-8-sig", errors="replace"), "Text file"
    return ocr_image(data), "Tesseract OCR"


def parse_fields(text: str, document_type: str = "Invoice") -> tuple[dict[str, str], dict[str, int]]:
    fields = SCHEMAS.get(document_type, SCHEMAS["General document"])
    out = {f: "" for f in fields}
    confidence = {f: 0 for f in fields}
    # General fallback candidates are useful for every document type.
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    for f in fields:
        if f in {"Title", "Merchant", "Vendor", "Supplier", "Organization", "Buyer", "Parties", "Organization or people"} and lines:
            out[f] = lines[0][:120]; confidence[f] = 35
        elif f in {"Key information", "Key terms", "Summary"}:
            out[f] = " ".join(lines[:5])[:500]; confidence[f] = 20
        elif f in {"Dates", "Date", "Order date", "Invoice date", "Effective date", "Delivery date", "End date", "Reporting period"}:
            m = re.search(r"\b(?:\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4})\b", text)
            if m: out[f] = m.group(0); confidence[f] = 55
        elif f in {"Amounts", "Contract value", "Total", "Subtotal", "Tax", "Key figures"}:
            m = re.search(r"(?:\$|€|£)?\s*\d[\d,]*(?:\.\d{2})", text)
            if m: out[f] = m.group(0).strip(); confidence[f] = 45
        elif f == "Currency":
            m = re.search(r"\b(?:USD|EUR|GBP|CAD|AUD|JPY)\b|\$|€|£", text, re.I)
            if m: out[f] = {"$":"USD","€":"EUR","£":"GBP"}.get(m.group(0),m.group(0).upper()); confidence[f] = 65
    if document_type != "Invoice":
        emails = re.findall(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", text)
        phones = re.findall(r"(?:\+?\d[\d ()-]{7,}\d)", text)
        if "Email" in out and emails: out["Email"] = emails[0]; confidence["Email"] = 90
        if "Phone" in out and phones: out["Phone"] = phones[0].strip(); confidence["Phone"] = 70
        if document_type == "Employee spreadsheet / database":
            lines = [line for line in text.splitlines() if line.strip()]
            if lines: out["Columns"] = lines[1] if len(lines)>1 else lines[0]; confidence["Columns"] = 75
            out["Row count"] = str(max(0,len(lines)-2)); confidence["Row count"] = 85
            out["Sample records"] = "\n".join(lines[2:5]); confidence["Sample records"] = 65
        return out, confidence
    patterns = {
        "Invoice number": (r"^\s*(?:invoice\s*(?:no\.?|number|#)|inv\s*#)\s*[:#-]?\s*([A-Z0-9][A-Z0-9/-]*)", 90),
        "Invoice date": (r"^\s*(?:invoice\s*)?date\s*[:#-]?\s*([0-9]{1,4}[./-][0-9]{1,2}[./-][0-9]{1,4})", 85),
        "Subtotal": (r"^\s*subtotal\s*:\s*([$€£]?\s*[0-9,]+(?:\.\d{2})?)", 90),
        "Tax": (r"^\s*(?:tax|vat)\s*:\s*([$€£]?\s*[0-9,]+(?:\.\d{2})?)", 85),
        "Total": (r"^\s*(?:invoice\s+)?total\s*:\s*([$€£]?\s*[0-9,]+(?:\.\d{2})?)", 90),
        "Currency": (r"^\s*currency\s*:\s*([A-Z]{3})|\b(USD|EUR|GBP|CAD|AUD|JPY)\b|\$|€|£", 75),
    }
    for key, (pattern, score) in patterns.items():
        match = re.search(pattern, text, re.I | re.M)
        if match:
            value = next((group for group in match.groups() if group), match.group(0)).strip()
            out[key] = {"$": "USD", "€": "EUR", "£": "GBP"}.get(value, value).upper()
            confidence[key] = score
    if lines:
        out["Vendor"] = lines[0][:120]
        confidence["Vendor"] = 45
    return out, confidence


def checks(fields: dict[str, str]) -> list[str]:
    issues = [f"Missing {key.lower()}" for key in ("Invoice number", "Invoice date", "Vendor", "Total") if not fields.get(key, "").strip()]
    nums = {}
    for key in ("Subtotal", "Tax", "Total"):
        try:
            nums[key] = float(re.sub(r"[^\d.\-]", "", fields.get(key, "")))
        except ValueError:
            pass
    if all(key in nums for key in ("Subtotal", "Tax", "Total")) and abs(nums["Subtotal"] + nums["Tax"] - nums["Total"]) > 0.02:
        issues.append("Subtotal plus tax does not match total")
    return issues


def rows(status="All", query="", user_id=None):
    records = app_aws.list_tenant_documents(str(user_id))
    if status != "All":
        records = [r for r in records if r.get("review_status") == status]
    if query:
        q = query.lower()
        records = [r for r in records if q in r.get("filename", "").lower() or q in r.get("source_text", "").lower() or q in json.dumps(r.get("extracted_fields", {})).lower()]
    return [view_record(r) for r in records]


def view_record(r: dict) -> dict:
    """Add the template-facing names (id, status, notes, summary) to a stored record."""
    # DynamoDB does not preserve map key order, so restore the schema's field order.
    stored = r.get("extracted_fields", {})
    schema = SCHEMAS.get(r.get("document_type", ""), [])
    fields = {key: stored[key] for key in schema if key in stored}
    fields.update((key, value) for key, value in stored.items() if key not in fields)
    r = {**r, "extracted_fields": fields}
    summary = next((f"{key}: {value}" for key, value in fields.items() if str(value).strip()), "")
    return {**r, "status": r.get("review_status", "Pending"), "notes": r.get("reviewer_notes", ""),
            "fields_json": json.dumps(fields), "id": r["document_key"], "summary": summary[:80]}


@app.route("/signup", methods=["GET", "POST"])
def signup():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        if not name or not email or len(password) < 8:
            flash("Enter your name and email. Password must be at least 8 characters.", "error")
            return render_template("signup.html")
        try:
            user_id = app_aws.create_user(email, name, generate_password_hash(password))
            session.clear(); session["user_id"] = user_id; session["user_name"] = name
            return redirect(url_for("index"))
        except ValueError as exc:
            flash(str(exc), "error")
        except RuntimeError as exc:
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
        if user and check_password_hash(user["password_hash"], password):
            session.clear(); session["user_id"] = user["user_id"]; session["user_name"] = user["name"]
            return redirect(url_for("index"))
        flash("Email or password is incorrect.", "error")
    return render_template("login.html")


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.get("/")
@login_required
def index():
    current = rows(user_id=session["user_id"])
    counts = {state: sum(1 for row in current if row["status"] == state) for state in ("Pending", "Approved", "Rejected")}
    return render_template("index.html", counts=counts, doc_types=DOC_TYPES, user_name=session.get("user_name"))


@app.post("/upload")
@login_required
def upload():
    file = request.files.get("document")
    if not file or not file.filename:
        flash("Choose a PDF or image first.", "error"); return redirect(url_for("index"))
    filename = secure_filename(file.filename)
    if "." not in filename or filename.rsplit(".", 1)[1].lower() not in ALLOWED:
        flash("Unsupported file type. Upload a PDF or a supported image.", "error"); return redirect(url_for("index"))
    try:
        document_type = request.form.get("document_type", "General document")
        if document_type not in SCHEMAS: document_type = "General document"
        file_bytes = file.read()
        text, method = extract(file_bytes, filename)
        if not text:
            flash("No text was detected. Try a clearer scan.", "error"); return redirect(url_for("index"))
        suggested, confidence = parse_fields(text, document_type)
        s3_key = app_aws.upload_document(file_bytes, filename, str(session["user_id"]), file.mimetype or "application/octet-stream")
        return render_template("review.html", filename=filename, source_text=text, fields=SCHEMAS[document_type], values=suggested, confidence=confidence, issues=checks(suggested) if document_type == "Invoice" else [], method=method, new_record=True, document_type=document_type, s3_key=s3_key)
    except Exception as exc:
        flash(f"Could not process document: {exc}", "error"); return redirect(url_for("index"))


@app.post("/save")
@login_required
def save():
    values = {key: request.form.get("field_" + str(i), "").strip() for i, key in enumerate(json.loads(request.form.get("field_names", "[]")))}
    document_type = request.form.get("document_type", "General document")
    status = request.form.get("status", "Pending")
    if status not in {"Pending", "Approved", "Rejected"}:
        status = "Pending"
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    app_aws.save_document_record(str(session["user_id"]), request.form.get("filename", "document"), document_type,
        request.form.get("s3_key", ""), values, source_text=request.form.get("source_text", ""),
        status=status, notes=request.form.get("notes", "").strip())
    flash(f"Review saved as {status.lower()}.", "success"); return redirect(url_for("queue"))


@app.get("/queue")
@login_required
def queue():
    status = request.args.get("status", "All")
    if status not in {"All", "Pending", "Approved", "Rejected"}:
        status = "All"
    return render_template("queue.html", records=rows(status, request.args.get("q", ""),session["user_id"]), status=status, query=request.args.get("q", ""), fields=FIELDS, labels=LABELS)


@app.get("/record/<path:record_id>")
@login_required
def record(record_id):
    item = app_aws.get_document_record(str(session["user_id"]), record_id)
    if not item:
        flash("Record not found.", "error"); return redirect(url_for("queue"))
    item = view_record(item)
    values = item["extracted_fields"]
    return render_template("review.html", filename=item["filename"], source_text=item.get("source_text", ""), fields=list(values),
                           values=values, confidence={}, issues=[], method="Saved source text", new_record=False, item=item, document_type=item["document_type"])


@app.post("/record/<path:record_id>/update")
@login_required
def update(record_id):
    values = {key: request.form.get("field_" + str(i), "").strip() for i, key in enumerate(json.loads(request.form.get("field_names", "[]")))}
    status = request.form.get("status", "Pending")
    if status not in {"Pending", "Approved", "Rejected"}:
        status = "Pending"
    app_aws.update_document_record(str(session["user_id"]), record_id, values, status, request.form.get("notes", "").strip())
    flash("Record updated.", "success"); return redirect(url_for("record", record_id=record_id))


@app.get("/export/<kind>")
@login_required
def export(kind):
    records = rows(user_id=session["user_id"])
    data = [{"id": row["id"], "filename": row["filename"], "document_type": row["document_type"], "created_at": row["created_at"], "status": row["status"], "notes": row["notes"], **json.loads(row["fields_json"])} for row in records]
    if kind == "json":
        return Response(json.dumps(data, indent=2), mimetype="application/json", headers={"Content-Disposition": "attachment; filename=smartdocs_records.json"})
    if kind == "csv":
        # Records of different document types have different fields; use every column seen.
        fieldnames = ["id", "filename", "document_type", "created_at", "status", "notes"]
        for row in data:
            fieldnames.extend(key for key in row if key not in fieldnames)
        output = io.StringIO(); writer = csv.DictWriter(output, fieldnames=fieldnames, restval=""); writer.writeheader(); writer.writerows(data)
        return Response(output.getvalue(), mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=smartdocs_records.csv"})
    flash("Unknown export format.", "error"); return redirect(url_for("queue"))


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


