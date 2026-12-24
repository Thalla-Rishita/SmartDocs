"""Document intake for SmartDocs: validation, text extraction, field rules,
automatic checks, and the confidence gate that decides whether a person must
review a document.

Everything here runs locally with open-source libraries (PyMuPDF, Tesseract,
python-docx, openpyxl). It has no Flask or AWS dependency so it can be tested
and benchmarked on its own (see evaluate.py).
"""
from __future__ import annotations

import hashlib
import io
import os
import re
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path

import pymupdf as fitz
import pytesseract
from docx import Document
from openpyxl import load_workbook
from PIL import Image, ImageFilter, ImageOps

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
AUTO_DETECT = "Auto-detect"

# Fields that must be present and confident before a document can skip human review.
REQUIRED = {
    "Invoice": ["Invoice number", "Invoice date", "Vendor", "Total"],
    "Receipt": ["Merchant", "Date", "Total"],
    "Purchase order": ["PO number", "Order date", "Supplier", "Total"],
    "Contract": ["Parties", "Effective date"],
    "Resume / CV": ["Name", "Email"],
    "Application form": ["Applicant name", "Application date", "Role or program"],
    "Letter": ["Sender", "Recipient", "Date"],
    "Report": ["Title", "Date"],
    "Employee spreadsheet / database": ["Columns", "Row count"],
}
# The field that identifies a document, used to spot the same document uploaded twice.
KEY_FIELD = {"Invoice": "Invoice number", "Receipt": "Receipt number", "Purchase order": "PO number"}
# Who the document is from, used to remember vendors across documents.
VENDOR_FIELD = {"Invoice": "Vendor", "Receipt": "Merchant", "Purchase order": "Supplier"}
LINE_ITEM_TYPES = {"Invoice", "Receipt", "Purchase order"}
TRUSTED_STATUSES = {"Approved", "Auto-accepted"}
TEMPLATE_KINDS = ["Text", "Date", "Amount", "Number or ID"]
DATE_FIELDS = {"Invoice date", "Date", "Order date", "Delivery date", "Effective date", "End date", "Application date"}
FUTURE_OK = {"Delivery date", "End date"}
AMOUNT_FIELDS = {"Subtotal", "Tax", "Total", "Contract value"}

REVIEW_THRESHOLD = int(os.environ.get("SMARTDOCS_REVIEW_THRESHOLD", "70"))
MAX_AMOUNT = 1_000_000  # totals above this are flagged as unusual
MAX_TEXT_BYTES = 300_000  # DynamoDB items are limited to 400 KB
MAX_OCR_PAGES = 10  # scanned pages read per PDF; OCR takes a few seconds a page
MAX_IMAGE_PIXELS = 40_000_000  # larger images would exhaust a small server's memory
MAX_UNZIPPED_BYTES = 100 * 1024 * 1024
OCR_RETRY_BELOW = 80   # below this confidence, retry on a cleaned-up copy of the image
OCR_ROTATE_BELOW = 60  # below this, also try the image rotated

ALLOWED = {"pdf", "png", "jpg", "jpeg", "tif", "tiff", "bmp", "docx", "xlsx", "csv", "txt"}
IMAGE_SUFFIXES = {"png", "jpg", "jpeg", "tif", "tiff", "bmp"}

# Tesseract is found on PATH by default. TESSERACT_CMD overrides it; on Windows
# the standard installer location is used when present.
if os.environ.get("TESSERACT_CMD"):
    pytesseract.pytesseract.tesseract_cmd = os.environ["TESSERACT_CMD"]
elif os.name == "nt":
    _tess = Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe")
    if _tess.exists():
        pytesseract.pytesseract.tesseract_cmd = str(_tess)


# ---------------------------------------------------------------- validation

class UploadError(ValueError):
    """The uploaded file was rejected; the message is safe to show the user."""


_SIGNATURES = {
    "pdf": (b"%PDF-",),
    "png": (b"\x89PNG\r\n\x1a\n",),
    "jpg": (b"\xff\xd8\xff",),
    "jpeg": (b"\xff\xd8\xff",),
    "tif": (b"II*\x00", b"MM\x00*"),
    "tiff": (b"II*\x00", b"MM\x00*"),
    "bmp": (b"BM",),
    "docx": (b"PK\x03\x04",),
    "xlsx": (b"PK\x03\x04",),
}


def validate_upload(data: bytes, filename: str) -> dict:
    """Check type and integrity of an upload; return its tracking metadata."""
    suffix = filename.rsplit(".", 1)[1].lower() if "." in filename else ""
    if suffix not in ALLOWED:
        raise UploadError("Unsupported file type. Upload a PDF, image, Word, Excel, CSV, or text file.")
    if not data:
        raise UploadError("The file is empty.")
    signatures = _SIGNATURES.get(suffix)
    if signatures and not data.startswith(signatures):
        raise UploadError(f"This file does not look like a real .{suffix} file. It may be renamed or damaged.")
    try:
        if suffix == "pdf":
            with fitz.open(stream=data, filetype="pdf") as pdf:
                if pdf.needs_pass:
                    raise UploadError("The PDF is password-protected. Remove the password and upload it again.")
                if pdf.page_count == 0:
                    raise UploadError("The PDF has no pages.")
        elif suffix in IMAGE_SUFFIXES:
            with Image.open(io.BytesIO(data)) as image:
                if image.width * image.height > MAX_IMAGE_PIXELS:
                    raise UploadError("The image is too large. Upload one under 40 megapixels.")
                image.verify()
        elif suffix in {"docx", "xlsx"}:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                if sum(info.file_size for info in archive.infolist()) > MAX_UNZIPPED_BYTES:
                    raise UploadError("The file expands to more than 100 MB and cannot be processed.")
                marker = "word/document.xml" if suffix == "docx" else "xl/workbook.xml"
                if marker not in archive.namelist():
                    raise UploadError(f"This file is not a valid .{suffix} document.")
        elif b"\x00" in data[:4096]:
            raise UploadError(f"This .{suffix} file contains binary data, not text.")
    except UploadError:
        raise
    except Exception as exc:
        raise UploadError(f"The file could not be opened and may be damaged ({type(exc).__name__}).") from exc
    return {"file_type": suffix, "file_size": len(data), "checksum_sha256": hashlib.sha256(data).hexdigest()}


# ---------------------------------------------------------------- extraction

def _enhance(image: Image.Image) -> Image.Image:
    """Clean up a poor scan: greyscale, stretch the contrast, enlarge and sharpen."""
    grey = ImageOps.autocontrast(ImageOps.grayscale(image), cutoff=1)
    if max(grey.size) < 3000:
        grey = grey.resize((grey.width * 2, grey.height * 2), Image.LANCZOS)
    return grey.filter(ImageFilter.UnsharpMask(radius=2, percent=160, threshold=3))


def ocr_image(image_bytes: bytes) -> tuple[str, int]:
    """Read one image with Tesseract; return its text and mean word confidence (0-100).

    A confident first read is used as it is. A doubtful one is retried on a
    cleaned-up copy, and a very poor one is also tried rotated by 90, 180 and
    270 degrees, so sideways and upside-down scans are still read. The attempt
    with the most confidently recognised words wins.
    """
    with Image.open(io.BytesIO(image_bytes)) as opened:
        image = ImageOps.exif_transpose(opened).convert("RGB")
    best = _ocr_once(image)
    if best[1] < OCR_RETRY_BELOW or best[2] < 3:
        attempts = [_enhance(image)]
        if best[1] < OCR_ROTATE_BELOW or best[2] < 3:
            attempts += [image.rotate(angle, expand=True, fillcolor="white") for angle in (90, 180, 270)]
        for attempt in attempts:
            result = _ocr_once(attempt)
            if result[1] * result[2] > best[1] * best[2]:
                best = result
    return best[0], best[1]


def _ocr_once(image: Image.Image) -> tuple[str, int, int]:
    """One Tesseract pass: (text, mean word confidence, number of words)."""
    try:
        data = pytesseract.image_to_data(image, output_type=pytesseract.Output.DICT)
    except pytesseract.TesseractNotFoundError as exc:
        raise RuntimeError(
            "Tesseract OCR is not installed on the server. Install it "
            "(Ubuntu: sudo apt install tesseract-ocr) or set TESSERACT_CMD to its path."
        ) from exc
    lines: dict[tuple, list[str]] = {}
    scores = []
    for i, word in enumerate(data["text"]):
        if not word.strip():
            continue
        key = (data["block_num"][i], data["par_num"][i], data["line_num"][i])
        lines.setdefault(key, []).append(word)
        conf = float(data["conf"][i])
        if conf >= 0:
            scores.append(conf)
    out, previous = [], None
    for key in sorted(lines):
        if previous is not None and key[:2] != previous[:2]:
            out.append("")  # blank line between blocks/paragraphs
        out.append(" ".join(lines[key]))
        previous = key
    return "\n".join(out).strip(), round(sum(scores) / len(scores)) if scores else 0, len(scores)


def _render_page(page, zoom: float, max_pixels: int = 12_000_000):
    """Rasterise a PDF page, shrinking oversized pages so one file cannot exhaust the server's memory."""
    area = max(1.0, page.rect.width * page.rect.height)
    zoom = min(zoom, (max_pixels / area) ** 0.5)
    return page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)


def extract(data: bytes, filename: str) -> tuple[str, str, int | None]:
    """Return (text, method, ocr_confidence). ocr_confidence is None when no OCR was needed."""
    suffix = Path(filename).suffix.lower().lstrip(".")
    if suffix == "pdf":
        pages, ocr_scores = [], []
        with fitz.open(stream=data, filetype="pdf") as pdf:
            for page in pdf:
                text = page.get_text().strip()
                if not text:
                    if len(ocr_scores) >= MAX_OCR_PAGES:
                        raise UploadError(f"This PDF has more than {MAX_OCR_PAGES} scanned pages. Split it and upload the parts.")
                    pix = _render_page(page, zoom=2)
                    text, score = ocr_image(pix.tobytes("png"))
                    if text:
                        ocr_scores.append(score)
                pages.append(text)
        if ocr_scores:
            return "\n\n".join(pages), "PDF with Tesseract OCR", round(sum(ocr_scores) / len(ocr_scores))
        return "\n\n".join(pages), "PDF embedded text", None
    if suffix == "docx":
        doc = Document(io.BytesIO(data))
        return "\n".join(p.text for p in doc.paragraphs if p.text.strip()), "Word document text", None
    if suffix == "xlsx":
        sheets = []
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        for sheet in wb:
            rows = (" | ".join(str(c) if c is not None else "" for c in row) for row in sheet.iter_rows(values_only=True))
            sheets.append(f"SHEET: {sheet.title}\n" + "\n".join(rows))
        return "\n\n".join(sheets), "Excel workbook tables", None
    if suffix == "csv":
        return data.decode("utf-8-sig", errors="replace"), "CSV table", None
    if suffix == "txt":
        return data.decode("utf-8-sig", errors="replace"), "Text file", None
    text, score = ocr_image(data)
    return text, "Tesseract OCR", score


def render_preview(data: bytes, file_type: str) -> bytes | None:
    """A PNG picture of the document for the review screen (first page of a PDF, or the image itself)."""
    if file_type == "pdf":
        with fitz.open(stream=data, filetype="pdf") as pdf:
            if pdf.needs_pass or pdf.page_count == 0:
                return None
            return _render_page(pdf[0], zoom=1.5, max_pixels=4_000_000).tobytes("png")
    if file_type in IMAGE_SUFFIXES:
        with Image.open(io.BytesIO(data)) as image:
            image = image.convert("RGB")
            image.thumbnail((1400, 1800))
            out = io.BytesIO()
            image.save(out, "PNG")
            return out.getvalue()
    return None


# ------------------------------------------------------------ classification

_KEYWORDS = {
    "Invoice": {"invoice": 3, "invoice no": 3, "invoice number": 3, "bill to": 2, "amount due": 2, "due date": 1, "subtotal": 1},
    "Receipt": {"receipt": 4, "cashier": 2, "change due": 2, "thank you": 1, "paid": 1, "cash": 1, "card": 1, "subtotal": 1},
    "Purchase order": {"purchase order": 5, "po number": 3, "po no": 3, "ship to": 2, "delivery date": 2, "supplier": 1},
    "Contract": {"agreement": 3, "contract": 2, "parties": 2, "hereinafter": 3, "whereas": 2, "effective date": 2, "governing law": 2},
    "Resume / CV": {"resume": 3, "curriculum vitae": 4, "work experience": 2, "education": 1, "skills": 2, "linkedin": 2},
    "Application form": {"application form": 5, "applicant": 3, "applying for": 2, "position applied": 3, "date of birth": 2, "application date": 3},
    "Essay": {"essay": 3, "in conclusion": 3, "thesis": 2, "introduction": 1, "conclusion": 1},
    "Letter": {"dear": 3, "sincerely": 3, "regards": 2, "yours faithfully": 3, "to whom it may concern": 3},
    "Report": {"report": 3, "executive summary": 3, "reporting period": 3, "findings": 2, "recommendations": 2, "quarter": 1},
}


def classify(text: str, filename: str = "", templates: list[dict] | None = None) -> tuple[str, int]:
    """Guess the document type from keywords; return (type, score). Low scores fall back to General document.

    A user's custom templates take part too, through the keywords saved with them.
    """
    lowered = text.lower()
    count = lambda word: min(3, len(re.findall(r"\b" + re.escape(word.lower()) + r"\b", lowered)))
    custom = {t["name"]: sum(4 * count(word) for word in t.get("keywords", [])) for t in templates or []}
    if custom and max(custom.values()) >= 4:
        best = max(custom, key=custom.get)
        return best, custom[best]
    suffix = Path(filename).suffix.lower()
    if suffix in {".xlsx", ".csv"}:
        return "Employee spreadsheet / database", 10
    scores = {}
    for doc_type, words in _KEYWORDS.items():
        scores[doc_type] = sum(weight * count(word) for word, weight in words.items())
    best = max(scores, key=scores.get)
    return (best, scores[best]) if scores[best] >= 3 else ("General document", scores[best])


# --------------------------------------------------------------- field rules

_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
DATE_RE = re.compile(
    r"\b(?:\d{4}[-/.]\d{1,2}[-/.]\d{1,2}"
    r"|\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}"
    rf"|\d{{1,2}}(?:st|nd|rd|th)?\s+{_MONTH},?\s+\d{{4}}"
    rf"|{_MONTH}\s+\d{{1,2}}(?:st|nd|rd|th)?,?\s+\d{{4}})\b",
    re.I,
)
AMOUNT_RE = re.compile(r"(?:[$€£₹]|Rs\.?|INR|USD|EUR|GBP)?\s*-?\d(?:[\d.,]*\d)?")
MONEY_RE = re.compile(r"(?:[$€£₹]\s*-?\d[\d,]*(?:\.\d{1,2})?|-?\d[\d,]*\.\d{2})")
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
PHONE_RE = re.compile(r"\+?\d[\d ()-]{7,}\d")
_CURRENCY_SYMBOLS = {"$": "USD", "€": "EUR", "£": "GBP", "₹": "INR"}
_CURRENCY_CODES = r"USD|EUR|GBP|INR|CAD|AUD|JPY|SGD|AED"

LABELLED, PATTERN, POSITION, GUESS = 90, 60, 75, 30


def _label_pattern(label: str) -> str:
    """The label as a regex. A word boundary is only required after labels that end in a letter or digit,
    so labels such as "Ref #" or "Policy No." still match."""
    return re.escape(label) + (r"\b" if label[-1:].isalnum() else "")


def _lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


def _label_rest(line: str, labels: list[str]) -> str | None:
    """If the line starts with one of the labels, return what follows it."""
    for label in sorted(labels, key=len, reverse=True):
        match = re.match(rf"\s*{_label_pattern(label)}\s*(.*)$", line, re.I)
        if match:
            rest = match.group(1)
            separated = re.match(r"(?:no\.?|number|#)?\s*[:#=\-–|]+\s*(.*)$", rest, re.I)
            if separated:
                return separated.group(1).strip()
            # Without a separator, accept only longer labels ("Invoice number INV-1"),
            # so a sentence starting with "To" or "Date" is not mistaken for a field.
            return rest.strip() if len(label) >= 6 and rest.strip() else None
    return None


def _label_text(lines: list[str], labels: list[str]) -> str:
    for line in lines:
        rest = _label_rest(line, labels)
        if rest:
            return rest[:200]
    return ""


def _label_date(lines: list[str], labels: list[str]) -> str:
    for line in lines:
        for label in sorted(labels, key=len, reverse=True):
            if re.match(rf"\s*{_label_pattern(label)}", line, re.I):
                match = DATE_RE.search(line)
                if match:
                    return match.group(0)
    return ""


def _label_amount(lines: list[str], labels: list[str]) -> str:
    """The last amount on the first line that starts with a label (so 'Tax (18%): 180.00' gives 180.00)."""
    for line in lines:
        for label in sorted(labels, key=len, reverse=True):
            if re.match(rf"\s*{_label_pattern(label)}", line, re.I):
                if re.match(r"\s*(?:id|no\b|number|reg|#|invoice|payer|code)", line[len(label):], re.I):
                    continue  # "Tax ID: 12-345", "Tax Invoice" are not amounts
                found = [m.group(0).strip() for m in AMOUNT_RE.finditer(line[len(label):]) if re.search(r"\d", m.group(0))]
                found = [f for f in found if not line[line.find(f) + len(f):].lstrip().startswith("%")]
                if found:
                    return found[-1]
    return ""


def _label_id(lines: list[str], labels: list[str]) -> str:
    for line in lines:
        for label in sorted(labels, key=len, reverse=True):
            match = re.match(rf"\s*{_label_pattern(label)}\.?\s*(?:no\.?|number|num|#)?\s*[:#=\-–]*\s*([A-Za-z0-9][A-Za-z0-9/_-]*)", line, re.I)
            if match and re.search(r"\d", match.group(1)):
                return match.group(1).upper()
    return ""


def _looks_like_name(line: str) -> bool:
    words = line.split()
    return 1 <= len(words) <= 6 and not re.search(r"\d|@|:", line) and not re.match(
        r"(invoice|receipt|purchase order|tax invoice|application|resume|curriculum|report|bill|statement)\b", line, re.I)


def _first_name_line(lines: list[str]) -> tuple[str, int]:
    """The heading line of a document is usually who issued it."""
    for line in lines[:3]:
        if _looks_like_name(line):
            return line[:120], POSITION
    return (lines[0][:120], GUESS) if lines else ("", 0)


def _section(lines: list[str], headings: list[str], max_lines: int = 3) -> str:
    """Lines under a heading such as 'Education', up to the next heading-like line."""
    for i, line in enumerate(lines):
        if re.fullmatch(rf"(?:{'|'.join(map(re.escape, headings))})\s*:?", line, re.I):
            body = []
            for nxt in lines[i + 1:]:
                if len(body) >= max_lines or re.fullmatch(r"[A-Z][A-Za-z /&]{2,30}:?", nxt) and len(nxt.split()) <= 3 and body:
                    break
                body.append(nxt)
            return "; ".join(body)[:400]
    return ""


def _currency(text: str, lines: list[str]) -> tuple[str, int]:
    labelled = _label_text(lines, ["currency"])
    if labelled and re.fullmatch(r"[A-Za-z]{3}", labelled.split()[0]):
        return labelled.split()[0].upper(), LABELLED
    code = re.search(rf"\b({_CURRENCY_CODES})\b", text)
    if code:
        return code.group(1), 85
    if re.search(r"\bRs\.?\s*\d", text):
        return "INR", 80
    symbol = re.search(r"[$€£₹]", text)
    return (_CURRENCY_SYMBOLS[symbol.group(0)], 75) if symbol else ("", 0)


_SUBTOTAL = ["subtotal", "sub total", "sub-total"]
_TAX = ["tax", "vat", "gst", "sales tax", "cgst", "igst"]
_TOTAL = ["total", "grand total", "invoice total", "total due", "amount due", "balance due", "total amount", "net total", "order total"]


def _rules(document_type: str, text: str, lines: list[str]) -> dict[str, tuple[str, int]]:
    """Field -> (value, rule score) for one document type."""
    f: dict[str, tuple[str, int]] = {}

    def put(field, value, score):
        if value and not f.get(field, ("", 0))[0]:
            f[field] = (value.strip(), score)

    first_date = DATE_RE.search(text)
    emails, phones = EMAIL_RE.findall(text), PHONE_RE.findall(text)

    def money():
        put("Subtotal", _label_amount(lines, _SUBTOTAL), LABELLED)
        put("Tax", _label_amount(lines, _TAX), LABELLED)
        put("Total", _label_amount(lines, _TOTAL), LABELLED)
        put("Currency", *_currency(text, lines))

    if document_type == "Invoice":
        put("Invoice number", _label_id(lines, ["invoice number", "invoice no", "invoice #", "invoice id", "invoice", "inv no", "inv #", "inv"]), LABELLED)
        put("Invoice date", _label_date(lines, ["invoice date", "date of issue", "issue date", "issued", "dated", "date"]), LABELLED)
        put("Invoice date", first_date.group(0) if first_date else "", PATTERN)
        put("Vendor", _label_text(lines, ["vendor", "seller", "supplier", "billed by", "from", "sold by"]), LABELLED)
        put("Vendor", *_first_name_line(lines))
        money()
    elif document_type == "Receipt":
        put("Merchant", _label_text(lines, ["merchant", "store", "shop", "sold by"]), LABELLED)
        put("Merchant", *_first_name_line(lines))
        put("Receipt number", _label_id(lines, ["receipt number", "receipt no", "receipt #", "receipt", "transaction id", "transaction no", "txn id", "txn", "bill no", "order no"]), LABELLED)
        put("Date", _label_date(lines, ["date", "dated", "transaction date"]), LABELLED)
        put("Date", first_date.group(0) if first_date else "", PATTERN)
        money()
        put("Payment method", _label_text(lines, ["payment method", "payment mode", "paid by", "paid with", "payment", "tender"]), LABELLED)
        method = re.search(r"\b(cash|visa|mastercard|amex|american express|credit card|debit card|upi|net banking|paypal)\b", text, re.I)
        put("Payment method", method.group(1).title() if method else "", PATTERN + 10)
    elif document_type == "Purchase order":
        put("PO number", _label_id(lines, ["purchase order number", "purchase order no", "purchase order #", "purchase order", "po number", "po no", "po #", "po"]), LABELLED)
        put("Order date", _label_date(lines, ["order date", "po date", "date of order", "date"]), LABELLED)
        put("Order date", first_date.group(0) if first_date else "", PATTERN)
        put("Buyer", _label_text(lines, ["buyer", "bill to", "ordered by", "purchaser", "customer"]), LABELLED)
        put("Supplier", _label_text(lines, ["supplier", "vendor", "seller", "ship from"]), LABELLED)
        put("Delivery date", _label_date(lines, ["delivery date", "deliver by", "expected delivery", "ship date", "due date", "required by"]), LABELLED)
        money()
    elif document_type == "Application form":
        put("Applicant name", _label_text(lines, ["applicant name", "full name", "name of applicant", "applicant", "name"]), LABELLED)
        put("Email", emails[0] if emails else "", LABELLED)
        put("Phone", _label_text(lines, ["phone number", "phone", "mobile number", "mobile", "telephone", "contact number", "tel"]), LABELLED)
        put("Phone", phones[0] if phones else "", PATTERN)
        put("Application date", _label_date(lines, ["application date", "date of application", "submitted on", "date submitted", "date"]), LABELLED)
        put("Application date", first_date.group(0) if first_date else "", PATTERN - 10)
        put("Role or program", _label_text(lines, ["position applied for", "position applied", "applying for", "role applied for", "job title", "position", "program", "programme", "course", "role"]), LABELLED)
        put("Qualifications", _label_text(lines, ["highest qualification", "qualifications", "qualification", "education", "degree"]), LABELLED)
        put("Qualifications", _section(lines, ["qualifications", "education"]), PATTERN)
    elif document_type == "Contract":
        put("Parties", _label_text(lines, ["parties"]), LABELLED)
        between = re.search(r"\bbetween\s+(.{3,80}?)\s+and\s+(.{3,80}?)(?:[.,;(\n]|$)", text, re.I)
        put("Parties", f"{between.group(1).strip()} and {between.group(2).strip()}" if between else "", 75)
        put("Effective date", _label_date(lines, ["effective date", "commencement date", "start date", "dated", "date"]), LABELLED)
        put("Effective date", first_date.group(0) if first_date else "", PATTERN - 10)
        put("End date", _label_date(lines, ["end date", "expiry date", "expiration date", "termination date", "valid until"]), LABELLED)
        put("Contract value", _label_amount(lines, ["contract value", "total value", "contract amount", "consideration", "total fee", "value"]), LABELLED)
        put("Currency", *_currency(text, lines))
        put("Key terms", _section(lines, ["key terms", "terms", "terms and conditions"]), PATTERN)
        put("Key terms", " ".join(lines[:5])[:500], GUESS)
    elif document_type == "Resume / CV":
        put("Name", _label_text(lines, ["full name", "name"]), LABELLED)
        put("Name", *_first_name_line(lines))
        put("Email", emails[0] if emails else "", LABELLED)
        put("Phone", _label_text(lines, ["phone number", "phone", "mobile", "telephone", "tel"]), LABELLED)
        put("Phone", phones[0].strip() if phones else "", 70)
        put("Location", _label_text(lines, ["location", "address", "city"]), LABELLED)
        put("Education", _label_text(lines, ["education"]), 85)
        put("Education", _section(lines, ["education", "academic background"]), PATTERN)
        put("Skills", _label_text(lines, ["technical skills", "key skills", "skills"]), 85)
        put("Skills", _section(lines, ["skills", "technical skills", "key skills"]), PATTERN)
        put("Experience", _section(lines, ["experience", "work experience", "professional experience", "employment history"]), PATTERN)
    elif document_type == "Essay":
        put("Title", _label_text(lines, ["title"]), LABELLED)
        put("Title", lines[0][:120] if lines else "", PATTERN)
        put("Author", _label_text(lines, ["author", "written by", "by"]), LABELLED)
        put("Date", first_date.group(0) if first_date else "", PATTERN)
        put("Topic", _label_text(lines, ["topic", "subject"]), LABELLED)
        put("Main points", " ".join(lines[1:4])[:500], GUESS)
        put("Summary", " ".join(lines[-2:])[:500], GUESS)
    elif document_type == "Letter":
        put("Sender", _label_text(lines, ["from", "sender"]), LABELLED)
        closing = next((i for i, line in enumerate(lines) if re.match(r"(yours sincerely|yours faithfully|sincerely|best regards|kind regards|regards|thank you)\b", line, re.I)), None)
        put("Sender", lines[closing + 1][:120] if closing is not None and closing + 1 < len(lines) else "", 75)
        put("Recipient", _label_text(lines, ["to", "recipient"]), LABELLED)
        dear = re.search(r"^\s*dear\s+([^,:\n]{2,80})", text, re.I | re.M)
        put("Recipient", dear.group(1).strip() if dear else "", 80)
        put("Date", _label_date(lines, ["date", "dated"]), LABELLED)
        put("Date", first_date.group(0) if first_date else "", 75)
        put("Subject", _label_text(lines, ["subject", "re", "regarding", "sub"]), LABELLED)
        for word, kind in (("resign", "Resignation"), ("offer of employment", "Offer"), ("complain", "Complaint"), ("recommend", "Recommendation"), ("apply", "Application"), ("invit", "Invitation")):
            if re.search(word, text, re.I):
                put("Letter type", kind, 55)
        put("Key details", " ".join(lines[2:6])[:500], GUESS)
    elif document_type == "Report":
        put("Title", _label_text(lines, ["title", "report title"]), LABELLED)
        put("Title", lines[0][:120] if lines else "", POSITION)
        put("Organization", _label_text(lines, ["organization", "organisation", "company", "prepared by", "prepared for", "department"]), LABELLED)
        put("Reporting period", _label_text(lines, ["reporting period", "for the period", "period"]), LABELLED)
        period = re.search(r"\b(Q[1-4]\s*(?:FY)?\s*\d{2,4}|FY\s*\d{2,4}(?:-\d{2,4})?)\b", text, re.I)
        put("Reporting period", period.group(1) if period else "", PATTERN)
        put("Date", _label_date(lines, ["date", "report date", "published", "dated"]), LABELLED)
        put("Date", first_date.group(0) if first_date else "", 75)
        figures = list(dict.fromkeys(m.group(0).strip() for m in re.finditer(r"(?:[$€£₹]\s*)?\d[\d,]*(?:\.\d+)?\s*%|" + MONEY_RE.pattern, text)))
        put("Key figures", ", ".join(figures[:6]), 50)
        put("Summary", _section(lines, ["executive summary", "summary", "overview"], 4), PATTERN)
        put("Summary", " ".join(lines[1:4])[:500], GUESS)
    elif document_type == "Employee spreadsheet / database":
        sheets = [line[7:] for line in lines if line.startswith("SHEET: ")]
        rows = [line for line in lines if not line.startswith("SHEET: ")]
        put("Table or sheet names", ", ".join(sheets), LABELLED)
        put("Columns", rows[0] if rows else "", 85)
        if rows:
            f["Row count"] = (str(max(0, len(rows) - 1)), 85)
        put("Sample records", "\n".join(rows[1:4]), 70)
    else:  # General document
        put("Title", lines[0][:120] if lines else "", PATTERN)
        dates = list(dict.fromkeys(m.group(0) for m in DATE_RE.finditer(text)))
        amounts = list(dict.fromkeys(m.group(0).strip() for m in MONEY_RE.finditer(text)))
        refs = list(dict.fromkeys(re.findall(r"\b[A-Z]{2,}[-/]?\d{2,}[A-Z0-9/-]*\b", text)))
        put("Organization or people", ", ".join(dict.fromkeys(emails))[:200], PATTERN)
        put("Dates", ", ".join(dates[:6]), PATTERN)
        put("Amounts", ", ".join(amounts[:6]), PATTERN)
        put("Reference numbers", ", ".join(refs[:6]), PATTERN)
        put("Key information", " ".join(lines[:5])[:500], GUESS)
    return f


def find_template(document_type: str, templates: list[dict] | None) -> dict | None:
    """The user's custom template with this name, if there is one."""
    return next((t for t in templates or [] if t.get("name") == document_type), None)


def fields_for(document_type: str, templates: list[dict] | None = None) -> list[str]:
    template = find_template(document_type, templates)
    if template:
        return [field["name"] for field in template["fields"]]
    return SCHEMAS.get(document_type, SCHEMAS["General document"])


def _template_rules(template: dict, lines: list[str]) -> dict[str, tuple[str, int]]:
    """Custom templates find each field by the labels the user listed for it."""
    finders = {"Date": _label_date, "Amount": _label_amount, "Number or ID": _label_id}
    found = {}
    for field in template["fields"]:
        labels = field.get("labels") or [field["name"]]
        value = finders.get(field.get("kind"), _label_text)(lines, labels)
        if value:
            found[field["name"]] = (value, LABELLED)
    return found


def parse_fields(text: str, document_type: str = "Invoice", ocr_confidence: int | None = None,
                 template: dict | None = None) -> tuple[dict[str, str], dict[str, int]]:
    """Suggest a value and a 0-100 confidence for every field of the document type.

    Confidence is the strength of the rule that found the value (labelled field,
    pattern, or position guess), scaled down when the text came from OCR that
    Tesseract itself was unsure about.
    """
    lines = _lines(text)
    if template:
        fields, found = [field["name"] for field in template["fields"]], _template_rules(template, lines)
    else:
        document_type = document_type if document_type in SCHEMAS else "General document"
        fields, found = SCHEMAS[document_type], _rules(document_type, text, lines)
    ocr_factor = 1.0 if ocr_confidence is None else 0.5 + 0.5 * max(0, min(100, ocr_confidence)) / 100
    values, confidence = {}, {}
    for field in fields:
        value, score = found.get(field, ("", 0))
        values[field] = value
        confidence[field] = round(score * ocr_factor) if value else 0
    return values, confidence


# ---------------------------------------------------------------- line items

_ITEM_MONEY = r"[$€£₹]?\s?\d[\d,]*\.\d{2}"
_ITEM_LINE = re.compile(
    rf"^(?P<desc>.*?[A-Za-z].*?)\s+(?:(?P<times>x\s*)?(?P<qty>\d+(?:\.\d+)?)\s*(?:x|@|pcs|units?)?\s+)?"
    rf"(?:(?P<unit>{_ITEM_MONEY})\s+)?(?P<amount>{_ITEM_MONEY})\s*$", re.I)
_NOT_AN_ITEM = re.compile(
    r"\s*(sub\s*-?\s*total|total|grand total|net total|tax|vat|gst|cgst|sgst|igst|sales tax|amount|balance|cash|change|"
    r"card|visa|mastercard|paid|payment|tender|discount|rounding|invoice|receipt|date|bill to|ship to|phone|tel)\b", re.I)
_TOTALS_LINE = re.compile(r"\s*(sub\s*-?\s*total|total|grand total|amount due|balance due)\b", re.I)


def extract_line_items(text: str, values: dict[str, str]) -> tuple[list[dict[str, str]], str | None]:
    """Find the item rows of an invoice or receipt and check they add up.

    Returns (items, problem). Each item has description, quantity, unit_price and
    amount as text. `problem` is a sentence when the items do not add up to the
    subtotal or total, otherwise None.
    """
    rows = []
    for line in _lines(text):
        if _TOTALS_LINE.match(line):
            break  # everything after the totals is payment detail, not items
        match = _ITEM_LINE.match(line)
        if not match or _NOT_AN_ITEM.match(line) or ":" in match.group("desc"):
            continue
        amount = parse_amount(match.group("amount"))
        unit = parse_amount(match.group("unit")) if match.group("unit") else None
        quantity = float(match.group("qty")) if match.group("qty") else None
        if amount is None:
            continue
        description = match.group("desc").strip(" .-")
        glued = re.fullmatch(r"(.*[A-Za-z])\s?x\s?(\d+)", description)  # OCR often drops the spaces in "Cable roll x 2"
        if glued and quantity is None:
            description, quantity = glued.group(1).strip(), float(glued.group(2))
        # "Steel brackets  40  25.00" does not say whether 25.00 is the unit price or the line total.
        ambiguous = quantity is not None and unit is None and not match.group("times") and not glued
        rows.append({"description": description[:120], "quantity": quantity, "unit": unit, "amount": amount, "ambiguous": ambiguous})
    if not rows:
        return [], None

    targets = [t for t in (parse_amount(values.get(f, "")) for f in ("Subtotal", "Total") if values.get(f, "").strip()) if t]
    matches = lambda total: any(abs(total - target) <= 0.02 for target in targets)
    as_printed = sum(row["amount"] for row in rows)
    # Where the last number could be a unit price, see whether reading it that way makes the sums work.
    as_unit_price = sum(row["amount"] * row["quantity"] if row["ambiguous"] else row["amount"] for row in rows)
    if targets and not matches(as_printed) and matches(as_unit_price):
        for row in rows:
            if row["ambiguous"]:
                row["unit"], row["amount"] = row["amount"], row["amount"] * row["quantity"]
        as_printed = as_unit_price
    problem = None
    if targets and not matches(as_printed):
        problem = f"Line items add up to {as_printed:,.2f}, which matches neither the subtotal nor the total"
    number = lambda value: "" if value is None else (f"{value:g}" if float(value).is_integer() else f"{value:.2f}")
    items = [{"description": row["description"], "quantity": number(row["quantity"]),
              "unit_price": "" if row["unit"] is None else f"{row['unit']:.2f}", "amount": f"{row['amount']:.2f}"} for row in rows]
    return items[:60], problem


# -------------------------------------------------------------------- checks

def parse_date(value: str) -> date | None:
    cleaned = re.sub(r"(?<=\d)(st|nd|rd|th)\b", "", value.strip(), flags=re.I).replace(",", " ")
    cleaned = re.sub(r"\.(?=\s|$)", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    formats = ["%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y", "%m/%d/%Y", "%m-%d-%Y",
               "%d-%m-%y", "%d/%m/%y", "%m/%d/%y", "%d %B %Y", "%d %b %Y", "%B %d %Y", "%b %d %Y"]
    for fmt in formats:
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    return None


def parse_amount(value: str) -> float | None:
    cleaned = re.sub(r"[^\d.,\-]", "", value.replace("Rs.", "")).strip(".,")
    if re.search(r",\d{1,2}$", cleaned):  # decimal comma: 2.450,00
        cleaned = cleaned.replace(".", "").replace(",", ".")
    else:
        cleaned = cleaned.replace(",", "")
    try:
        return float(cleaned)
    except ValueError:
        return None


def required_fields(document_type: str, template: dict | None = None) -> list[str]:
    if template:
        return [field["name"] for field in template["fields"] if field.get("required")]
    return REQUIRED.get(document_type, [])


def run_checks(document_type: str, values: dict[str, str], existing: list[dict] | None = None,
               today: date | None = None, skip_key: str | None = None, template: dict | None = None) -> list[str]:
    """Rule checks on extracted values. Returns human-readable problems (empty list = all passed)."""
    today = today or date.today()
    issues = [f"Missing {field.lower()}" for field in required_fields(document_type, template) if not values.get(field, "").strip()]
    if template:
        date_fields = {field["name"] for field in template["fields"] if field.get("kind") == "Date"}
        amount_fields = {field["name"] for field in template["fields"] if field.get("kind") == "Amount"}
    else:
        date_fields, amount_fields = DATE_FIELDS, AMOUNT_FIELDS
    dates: dict[str, date] = {}
    for field in date_fields & values.keys():
        raw = values[field].strip()
        if not raw:
            continue
        parsed = parse_date(raw)
        if parsed is None:
            issues.append(f"{field} is not a recognisable date")
        else:
            dates[field] = parsed
            if not template and field not in FUTURE_OK and parsed > today + timedelta(days=1):
                issues.append(f"{field} is in the future")
            elif parsed.year < 1990:
                issues.append(f"{field} looks too old")
    for start, end in (("Order date", "Delivery date"), ("Effective date", "End date")):
        if start in dates and end in dates and dates[end] < dates[start]:
            issues.append(f"{end} is before {start.lower()}")
    amounts: dict[str, float] = {}
    for field in amount_fields & values.keys():
        raw = values[field].strip()
        if not raw:
            continue
        parsed = parse_amount(raw)
        if parsed is None:
            issues.append(f"{field} is not a valid amount")
        else:
            amounts[field] = parsed
            if parsed < 0:
                issues.append(f"{field} is negative")
    if template:
        return issues
    if {"Subtotal", "Tax", "Total"} <= amounts.keys() and abs(amounts["Subtotal"] + amounts["Tax"] - amounts["Total"]) > 0.02:
        issues.append("Subtotal plus tax does not match total")
    for field in ("Total", "Contract value"):
        if field in amounts and amounts[field] > MAX_AMOUNT:
            issues.append(f"{field} is unusually large")
    if amounts.get("Total") == 0:
        issues.append("Total is zero")
    email = values.get("Email", "").strip()
    if email and not EMAIL_RE.fullmatch(email):
        issues.append("Email is not a valid address")
    key_field = KEY_FIELD.get(document_type)
    key_value = values.get(key_field, "").strip().lower() if key_field else ""
    if key_value:
        for record in existing or []:
            if record.get("document_key") == skip_key or record.get("document_type") != document_type:
                continue
            if str(record.get("extracted_fields", {}).get(key_field, "")).strip().lower() == key_value:
                issues.append(f"Possible duplicate of {record.get('filename', 'another document')} (same {key_field.lower()})")
                break
    return issues


def vendor_memory(document_type: str, values: dict[str, str], confidence: dict[str, int],
                  existing: list[dict] | None, skip_key: str | None = None) -> tuple[bool, list[str]]:
    """Use documents this account has already accepted to judge a new one.

    A vendor seen on accepted documents is trusted more (its confidence is
    raised). Once the account has some history, an invoice or purchase order
    from a vendor never seen before is flagged, and so is a total far above
    anything that vendor has billed before. Returns (vendor is known, problems).
    """
    field = VENDOR_FIELD.get(document_type)
    vendor = values.get(field, "").strip() if field else ""
    if not vendor:
        return False, []
    history: dict[str, list[float]] = {}
    for record in existing or []:
        if (record.get("document_key") == skip_key or record.get("document_type") != document_type
                or record.get("review_status") not in TRUSTED_STATUSES):
            continue
        name = str(record.get("extracted_fields", {}).get(field, "")).strip().lower()
        if name:
            total = parse_amount(str(record.get("extracted_fields", {}).get("Total", "")))
            history.setdefault(name, []).extend([total] if total else [])
    problems = []
    known = vendor.lower() in history
    if known:
        confidence[field] = max(confidence.get(field, 0), 88)
        totals, total = history[vendor.lower()], parse_amount(values.get("Total", ""))
        if len(totals) >= 3 and total and total > 3 * max(totals):
            problems.append(f"Total is much higher than usual for {vendor} (previous highest {max(totals):,.2f})")
    elif document_type in {"Invoice", "Purchase order"} and sum(len(v) or 1 for v in history.values()) >= 3:
        problems.append(f"First document from this vendor ({vendor})")
    return known, problems


def decide(document_type: str, values: dict[str, str], confidence: dict[str, int], issues: list[str],
           threshold: int | None = None, template: dict | None = None) -> tuple[str, int, list[str]]:
    """The confidence gate. Returns (status, overall confidence, reasons a person should look)."""
    threshold = REVIEW_THRESHOLD if threshold is None else threshold
    required = required_fields(document_type, template)
    scored = required or [field for field, value in values.items() if value.strip()]
    overall = round(sum(confidence.get(field, 0) for field in scored) / len(scored)) if scored else 0
    reasons = list(issues)
    for field in required:
        if values.get(field, "").strip() and confidence.get(field, 0) < threshold:
            reasons.append(f"Low confidence on {field.lower()} ({confidence.get(field, 0)}%)")
    if not required:
        # Without required fields there is nothing to verify, so a person always confirms.
        reasons.append("This document type is always reviewed by a person")
    return ("Needs review" if reasons else "Auto-accepted"), overall, reasons


def process(data: bytes, filename: str, document_type: str = AUTO_DETECT, existing: list[dict] | None = None,
            threshold: int | None = None, skip_key: str | None = None, templates: list[dict] | None = None) -> dict:
    """Full intake for one file: validate, extract, classify, parse, check, and gate."""
    meta = validate_upload(data, filename)
    text, method, ocr_confidence = extract(data, filename)
    if not text.strip():
        raise UploadError("No text was detected. Try a clearer scan.")
    if len(text.encode("utf-8")) > MAX_TEXT_BYTES:
        raise UploadError("This document has too much text to store (limit is about 300 KB of text). Split it and upload the parts.")
    detected = document_type not in SCHEMAS and not find_template(document_type, templates)
    if detected:
        document_type, _ = classify(text, filename, templates)
    template = find_template(document_type, templates)
    values, confidence = parse_fields(text, document_type, ocr_confidence, template)
    issues = run_checks(document_type, values, existing, skip_key=skip_key, template=template)
    if ocr_confidence is not None:
        issues.append("OCR results must be checked against the original document")
    line_items: list[dict[str, str]] = []
    if document_type in LINE_ITEM_TYPES and not template:
        line_items, problem = extract_line_items(text, values)
        if problem:
            issues.append(problem)
    vendor_known, vendor_problems = (False, []) if template else vendor_memory(document_type, values, confidence, existing, skip_key)
    status, overall, reasons = decide(document_type, values, confidence, issues + vendor_problems, threshold, template)
    return {**meta, "document_type": document_type, "type_detected": detected, "source_text": text,
            "extraction_method": method, "ocr_confidence": ocr_confidence, "values": values,
            "confidence": confidence, "overall_confidence": overall, "status": status, "reasons": reasons,
            "threshold": REVIEW_THRESHOLD if threshold is None else threshold, "line_items": line_items,
            "vendor_known": vendor_known, "field_order": list(values)}
