from __future__ import annotations

import csv
import io
import json
import os
import re
import sqlite3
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

ROOT = Path(__file__).resolve().parent
DB_PATH = ROOT / "smartdocs.db"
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

if os.name == "nt":
    tess = Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe")
    if tess.exists():
        pytesseract.pytesseract.tesseract_cmd = str(tess)


def db() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    con.execute("CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, email TEXT NOT NULL UNIQUE COLLATE NOCASE, password_hash TEXT NOT NULL, created_at TEXT NOT NULL)")
    con.execute("""CREATE TABLE IF NOT EXISTS invoices (
        id INTEGER PRIMARY KEY AUTOINCREMENT, filename TEXT NOT NULL, created_at TEXT NOT NULL,
        source_text TEXT NOT NULL, fields_json TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'Pending',
        notes TEXT NOT NULL DEFAULT '', reviewed_at TEXT
    )""")
    columns = {r[1] for r in con.execute("PRAGMA table_info(invoices)")}
    if "document_type" not in columns:
        con.execute("ALTER TABLE invoices ADD COLUMN document_type TEXT NOT NULL DEFAULT 'Invoice'")
    if "user_id" not in columns:
        con.execute("ALTER TABLE invoices ADD COLUMN user_id INTEGER")
    return con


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
                    text = pytesseract.image_to_string(Image.open(io.BytesIO(pix.tobytes("png")))).strip()
                pages.append(text)
        return "\n\n".join(pages), "PDF text with OCR fallback"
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
    return pytesseract.image_to_string(Image.open(io.BytesIO(data))).strip(), "Tesseract OCR"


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
            nums[key] = float(fields.get(key, "").replace(",", ""))
        except ValueError:
            pass
    if all(key in nums for key in ("Subtotal", "Tax", "Total")) and abs(nums["Subtotal"] + nums["Tax"] - nums["Total"]) > 0.02:
        issues.append("Subtotal plus tax does not match total")
    return issues


def rows(status="All", query="", user_id=None):
    with db() as con:
        sql, args = "SELECT * FROM invoices WHERE user_id=?", [user_id]
        if status != "All":
            sql += " AND status=?"; args.append(status)
        records = con.execute(sql + " ORDER BY id DESC", args).fetchall()
    if query:
        q = query.lower()
        records = [row for row in records if q in row["filename"].lower() or q in row["source_text"].lower() or q in row["fields_json"].lower()]
    return records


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
            with db() as con:
                cur = con.execute("INSERT INTO users(name,email,password_hash,created_at) VALUES(?,?,?,?)", (name,email,generate_password_hash(password),datetime.now(timezone.utc).isoformat(timespec="seconds")))
                session.clear(); session["user_id"] = cur.lastrowid; session["user_name"] = name
            return redirect(url_for("index"))
        except sqlite3.IntegrityError:
            flash("An account with this email already exists. Please log in.", "error")
    return render_template("signup.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        with db() as con:
            user = con.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
        if user and check_password_hash(user["password_hash"], password):
            session.clear(); session["user_id"] = user["id"]; session["user_name"] = user["name"]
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
    with db() as con:
        counts = {state: con.execute("SELECT COUNT(*) FROM invoices WHERE status=? AND user_id=?", (state,session["user_id"])).fetchone()[0] for state in ("Pending", "Approved", "Rejected")}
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
        text, method = extract(file.read(), filename)
        if not text:
            flash("No text was detected. Try a clearer scan.", "error"); return redirect(url_for("index"))
        suggested, confidence = parse_fields(text, document_type)
        return render_template("review.html", filename=filename, source_text=text, fields=SCHEMAS[document_type], values=suggested, confidence=confidence, issues=checks(suggested) if document_type == "Invoice" else [], method=method, new_record=True, document_type=document_type)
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
    with db() as con:
        con.execute("INSERT INTO invoices(filename,created_at,source_text,fields_json,status,notes,reviewed_at,document_type,user_id) VALUES(?,?,?,?,?,?,?,?,?)",
                    (request.form.get("filename", "document"), now, request.form.get("source_text", ""), json.dumps(values), status, request.form.get("notes", "").strip(), now if status != "Pending" else None, document_type,session["user_id"]))
    flash(f"Invoice saved as {status.lower()}.", "success"); return redirect(url_for("queue"))


@app.get("/queue")
@login_required
def queue():
    status = request.args.get("status", "All")
    if status not in {"All", "Pending", "Approved", "Rejected"}:
        status = "All"
    return render_template("queue.html", records=rows(status, request.args.get("q", ""),session["user_id"]), status=status, query=request.args.get("q", ""), fields=FIELDS, labels=LABELS)


@app.get("/record/<int:record_id>")
@login_required
def record(record_id):
    with db() as con:
        item = con.execute("SELECT * FROM invoices WHERE id=? AND user_id=?", (record_id,session["user_id"])).fetchone()
    if not item:
        flash("Record not found.", "error"); return redirect(url_for("queue"))
    return render_template("review.html", filename=item["filename"], source_text=item["source_text"], fields=list(json.loads(item["fields_json"])),
                           values=json.loads(item["fields_json"]), confidence={}, issues=[], method="Saved source text", new_record=False, item=item, document_type=item["document_type"])


@app.post("/record/<int:record_id>/update")
@login_required
def update(record_id):
    values = {key: request.form.get("field_" + str(i), "").strip() for i, key in enumerate(json.loads(request.form.get("field_names", "[]")))}
    status = request.form.get("status", "Pending")
    if status not in {"Pending", "Approved", "Rejected"}:
        status = "Pending"
    reviewed = datetime.now(timezone.utc).isoformat(timespec="seconds") if status != "Pending" else None
    with db() as con:
        con.execute("UPDATE invoices SET fields_json=?,status=?,notes=?,reviewed_at=? WHERE id=? AND user_id=?", (json.dumps(values), status, request.form.get("notes", "").strip(), reviewed, record_id,session["user_id"]))
    flash("Record updated.", "success"); return redirect(url_for("record", record_id=record_id))


@app.get("/export/<kind>")
@login_required
def export(kind):
    records = rows(user_id=session["user_id"])
    data = [{"id": row["id"], "filename": row["filename"], "document_type": row["document_type"], "created_at": row["created_at"], "status": row["status"], "notes": row["notes"], **json.loads(row["fields_json"])} for row in records]
    if kind == "json":
        return Response(json.dumps(data, indent=2), mimetype="application/json", headers={"Content-Disposition": "attachment; filename=invoice_records.json"})
    if kind == "csv":
        output = io.StringIO(); writer = csv.DictWriter(output, fieldnames=list(data[0]) if data else ["id", "filename", "created_at", "status", "notes", *FIELDS]); writer.writeheader(); writer.writerows(data)
        return Response(output.getvalue(), mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=invoice_records.csv"})
    flash("Unknown export format.", "error"); return redirect(url_for("queue"))


@app.errorhandler(413)
def too_large(_error):
    flash("File is too large. Maximum upload size is 25 MB.", "error"); return redirect(url_for("index"))


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", "5000")), debug=False)

