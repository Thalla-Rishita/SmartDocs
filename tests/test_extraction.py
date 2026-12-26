"""Unit tests for validation, field rules, checks and the confidence gate."""
from __future__ import annotations

import io
from datetime import date

import pytest
from PIL import Image, ImageDraw, ImageFont

import extraction
from extraction import UploadError, classify, decide, parse_amount, parse_date, parse_fields, process, run_checks, validate_upload

from conftest import needs_tesseract

INVOICE = """Northwind Traders Ltd
Invoice Number: INV-1001
Invoice Date: 2026-11-03
Subtotal: $1,000.00
Tax: $180.00
Total: $1,180.00
"""
TODAY = date(2026, 12, 22)


def png(text_lines, size=30):
    font = ImageFont.load_default(size=size)
    image = Image.new("RGB", (900, 60 + int(len(text_lines) * size * 1.5)), "white")
    draw = ImageDraw.Draw(image)
    for i, line in enumerate(text_lines):
        draw.text((30, 30 + i * size * 1.5), line, fill="black", font=font)
    out = io.BytesIO(); image.save(out, "PNG")
    return out.getvalue()


# ---------------------------------------------------------------- validation

def test_validate_returns_tracking_metadata():
    meta = validate_upload(b"hello", "note.txt")
    assert meta["file_size"] == 5 and meta["file_type"] == "txt" and len(meta["checksum_sha256"]) == 64


@pytest.mark.parametrize("data,name,message", [
    (b"x", "virus.exe", "Unsupported file type"),
    (b"x", "noextension", "Unsupported file type"),
    (b"", "empty.txt", "empty"),
    (b"this is not a pdf", "fake.pdf", "does not look like a real .pdf"),
    (b"this is not an image", "fake.png", "does not look like a real .png"),
    (b"\x89PNG\r\n\x1a\n truncated", "broken.png", "could not be opened"),
    (b"PK\x03\x04 not really a zip", "broken.docx", "could not be opened"),
    (b"abc\x00\x01\x02", "binary.csv", "binary data"),
])
def test_validate_rejects_bad_uploads(data, name, message):
    with pytest.raises(UploadError, match=message):
        validate_upload(data, name)


def test_renamed_image_is_rejected_as_pdf():
    with pytest.raises(UploadError):
        validate_upload(png(["hello"]), "really-a-png.pdf")


# --------------------------------------------------------------- field rules

def test_invoice_fields_and_confidence():
    values, confidence = parse_fields(INVOICE, "Invoice")
    assert values == {"Invoice number": "INV-1001", "Invoice date": "2026-11-03", "Vendor": "Northwind Traders Ltd",
                      "Subtotal": "$1,000.00", "Tax": "$180.00", "Total": "$1,180.00", "Currency": "USD"}
    assert confidence["Invoice number"] == 90 and confidence["Vendor"] == 75


def test_missing_field_has_zero_confidence():
    values, confidence = parse_fields("Some Shop\nTotal: 5.00", "Invoice")
    assert values["Invoice number"] == "" and confidence["Invoice number"] == 0


def test_tax_line_with_percentage_takes_the_amount_not_the_rate():
    values, _ = parse_fields("Shop\nGST (18%): Rs. 2,160.00\nTotal: Rs. 14,160.00", "Invoice")
    assert values["Tax"] == "Rs. 2,160.00" and values["Currency"] == "INR"


def test_tax_id_line_is_not_read_as_tax():
    values, _ = parse_fields("Shop\nTax ID: 12-3456789\nTotal: 10.00", "Invoice")
    assert values["Tax"] == ""


def test_subtotal_is_not_mistaken_for_total():
    values, _ = parse_fields("Shop\nSubtotal 6.25\nTAX 0.50\nTOTAL 6.75", "Receipt")
    assert (values["Subtotal"], values["Tax"], values["Total"]) == ("6.25", "0.50", "6.75")


def test_receipt_fields_differ_from_each_other():
    values, _ = parse_fields("City Cafe\nReceipt 884213\n12/11/2026\nSubtotal 6.25\nTax 0.50\nTotal 6.75\nCASH 10.00", "Receipt")
    assert values["Receipt number"] == "884213" and values["Payment method"] == "Cash"
    assert len({values["Subtotal"], values["Tax"], values["Total"]}) == 3


def test_application_form_fields():
    text = "Applicant Name: Priya Nair\nEmail: priya@example.com\nPhone: +91 98450 12345\nApplication Date: 2026-11-18\nPosition applied for: Data Analyst"
    values, confidence = parse_fields(text, "Application form")
    assert values["Applicant name"] == "Priya Nair" and values["Role or program"] == "Data Analyst"
    assert values["Email"] == "priya@example.com" and confidence["Application date"] == 90


def test_sentence_starting_with_a_label_word_is_not_a_field():
    values, _ = parse_fields("To whom it may concern\nFrom the desk of nobody\nDate with destiny", "Letter")
    assert values["Recipient"] == "" and values["Sender"] == ""


def test_ocr_confidence_scales_field_confidence():
    _, clean = parse_fields(INVOICE, "Invoice")
    _, scanned = parse_fields(INVOICE, "Invoice", ocr_confidence=40)
    assert scanned["Invoice number"] < clean["Invoice number"]
    assert scanned["Invoice number"] == round(90 * 0.7)


def test_unknown_type_falls_back_to_general():
    values, _ = parse_fields("Hello\nRef AB-1234 on 2026-01-05 for $20.00", "Not a type")
    assert "Reference numbers" in values and "AB-1234" in values["Reference numbers"]


@pytest.mark.parametrize("raw,expected", [
    ("$1,180.00", 1180.0), ("€ 2.450,00", 2450.0), ("Rs. 14,160.00", 14160.0), ("6.75", 6.75), ("USD 216.00", 216.0), ("abc", None),
])
def test_parse_amount(raw, expected):
    assert parse_amount(raw) == expected


@pytest.mark.parametrize("raw,expected", [
    ("2026-11-03", date(2026, 11, 3)), ("14.10.2026", date(2026, 10, 14)), ("21 Nov 2026", date(2026, 11, 21)),
    ("5 December 2026", date(2026, 12, 5)), ("Dec 1, 2026", date(2026, 12, 1)), ("1st March 2026", date(2026, 3, 1)),
    ("31/02/2026", None), ("not a date", None),
])
def test_parse_date(raw, expected):
    assert parse_date(raw) == expected


# ------------------------------------------------------------ classification

@pytest.mark.parametrize("text,expected", [
    (INVOICE, "Invoice"),
    ("CITY CAFE\nReceipt 884213\nCashier: Ana\nTOTAL 6.75\nCHANGE DUE 3.25\nThank you!", "Receipt"),
    ("JOB APPLICATION FORM\nApplicant Name: Priya\nPosition applied for: Analyst", "Application form"),
    ("Dear Ms Rao,\nI am writing to resign.\nYours sincerely,\nAnil", "Letter"),
    ("PURCHASE ORDER\nPO Number: PO-77\nShip to: Warehouse 3", "Purchase order"),
    ("just some words with nothing special", "General document"),
])
def test_classify(text, expected):
    assert classify(text)[0] == expected


def test_spreadsheets_are_classified_by_extension():
    assert classify("name,email\nA,a@example.com", "staff.csv")[0] == "Employee spreadsheet / database"


# -------------------------------------------------------------------- checks

def test_clean_invoice_passes_every_check():
    values, _ = parse_fields(INVOICE, "Invoice")
    assert run_checks("Invoice", values, today=TODAY) == []


def test_checks_catch_problems():
    values = {"Invoice number": "", "Invoice date": "2027-05-01", "Vendor": "ACME", "Subtotal": "100.00", "Tax": "10.00", "Total": "500.00"}
    issues = run_checks("Invoice", values, today=TODAY)
    assert "Missing invoice number" in issues
    assert "Invoice date is in the future" in issues
    assert "Subtotal plus tax does not match total" in issues


def test_checks_flag_bad_values():
    issues = run_checks("Invoice", {"Invoice number": "1", "Invoice date": "31/02/2026", "Vendor": "A", "Total": "2,500,000.00"}, today=TODAY)
    assert "Invoice date is not a recognisable date" in issues and "Total is unusually large" in issues
    assert "Total is zero" in run_checks("Receipt", {"Merchant": "A", "Date": "2026-01-01", "Total": "0.00"}, today=TODAY)
    assert "Email is not a valid address" in run_checks("Application form", {"Email": "not-an-email"}, today=TODAY)


def test_delivery_before_order_is_flagged_but_future_delivery_is_fine():
    base = {"PO number": "PO-1", "Supplier": "S", "Total": "10.00"}
    assert "Delivery date is before order date" in run_checks("Purchase order", {**base, "Order date": "2026-12-10", "Delivery date": "2026-12-01"}, today=TODAY)
    assert run_checks("Purchase order", {**base, "Order date": "2026-12-10", "Delivery date": "2027-01-15"}, today=TODAY) == []


def test_duplicate_detection():
    values, _ = parse_fields(INVOICE, "Invoice")
    existing = [{"document_key": "k1", "document_type": "Invoice", "filename": "old.pdf", "extracted_fields": {"Invoice number": "inv-1001"}}]
    assert run_checks("Invoice", values, existing, today=TODAY) == ["Possible duplicate of old.pdf (same invoice number)"]
    assert run_checks("Invoice", values, existing, today=TODAY, skip_key="k1") == []  # a record is not its own duplicate
    other_type = [{**existing[0], "document_type": "Receipt"}]
    assert run_checks("Invoice", values, other_type, today=TODAY) == []


# ---------------------------------------------------------------------- gate

def test_gate_auto_accepts_confident_clean_document():
    values, confidence = parse_fields(INVOICE, "Invoice")
    status, overall, reasons = decide("Invoice", values, confidence, [])
    assert status == "Auto-accepted" and reasons == [] and overall >= 70


def test_gate_sends_low_confidence_to_review():
    values, confidence = parse_fields(INVOICE, "Invoice", ocr_confidence=20)
    status, _, reasons = decide("Invoice", values, confidence, [])
    assert status == "Needs review" and any(r.startswith("Low confidence on") for r in reasons)


def test_gate_sends_failed_checks_to_review():
    values, confidence = parse_fields(INVOICE, "Invoice")
    status, _, reasons = decide("Invoice", values, confidence, ["Subtotal plus tax does not match total"])
    assert status == "Needs review" and reasons == ["Subtotal plus tax does not match total"]


def test_gate_threshold_is_configurable():
    values, confidence = parse_fields(INVOICE, "Invoice")
    assert decide("Invoice", values, confidence, [], threshold=95)[0] == "Needs review"


def test_free_form_types_always_go_to_a_person():
    values, confidence = parse_fields("My Essay\nBy Someone\nWords words words.", "Essay")
    assert decide("Essay", values, confidence, [])[0] == "Needs review"


# ------------------------------------------------------------------- process

def test_process_text_invoice_end_to_end():
    result = process(INVOICE.encode(), "inv.txt")
    assert result["document_type"] == "Invoice" and result["type_detected"] is True
    assert result["status"] == "Auto-accepted" and result["ocr_confidence"] is None
    assert result["values"]["Total"] == "$1,180.00" and len(result["checksum_sha256"]) == 64


def test_process_respects_a_chosen_type():
    result = process(INVOICE.encode(), "inv.txt", "Receipt")
    assert result["document_type"] == "Receipt" and result["type_detected"] is False


def test_process_rejects_empty_and_oversized_text():
    with pytest.raises(UploadError, match="No text was detected"):
        process(b"   \n  ", "blank.txt")
    with pytest.raises(UploadError, match="too much text"):
        process(b"word " * 70_000, "huge.txt")


@needs_tesseract
def test_process_scanned_image_uses_ocr_confidence():
    data = png(["Seller: Kavya Print Works", "Invoice No: KPW-7781", "Date: 2026-11-21", "Subtotal: $100.00", "Tax: $18.00", "Total: $118.00"])
    result = process(data, "scan.png")
    assert result["extraction_method"] == "Tesseract OCR" and 0 < result["ocr_confidence"] <= 100
    assert result["values"]["Invoice number"] == "KPW-7781" and result["values"]["Total"] == "$118.00"
    assert result["confidence"]["Invoice number"] <= 90


@needs_tesseract
def test_blank_image_reports_no_text():
    out = io.BytesIO(); Image.new("RGB", (200, 100), "white").save(out, "PNG")
    with pytest.raises(UploadError, match="No text was detected"):
        process(out.getvalue(), "blank.png")


# ---------------------------------------------------------------- edge cases

def test_password_protected_pdf_is_rejected():
    import pymupdf
    pdf = pymupdf.open(); pdf.new_page().insert_text((50, 80), "secret")
    data = pdf.tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="pw", owner_pw="pw")
    with pytest.raises(UploadError, match="password-protected"):
        validate_upload(data, "locked.pdf")


def test_oversized_image_and_zip_bomb_are_rejected(monkeypatch):
    monkeypatch.setattr(extraction, "MAX_IMAGE_PIXELS", 100)
    with pytest.raises(UploadError, match="too large"):
        validate_upload(png(["hello"]), "big.png")
    import zipfile
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", b"0" * 2_000_000)
    monkeypatch.setattr(extraction, "MAX_UNZIPPED_BYTES", 1_000_000)
    with pytest.raises(UploadError, match="expands"):
        validate_upload(out.getvalue(), "bomb.docx")


@needs_tesseract
def test_pdf_with_too_many_scanned_pages_is_rejected(monkeypatch):
    import pymupdf
    monkeypatch.setattr(extraction, "MAX_OCR_PAGES", 1)
    image = png(["Page of text"])
    pdf = pymupdf.open()
    for _ in range(3):
        page = pdf.new_page(width=450, height=60); page.insert_image(page.rect, stream=image)
    with pytest.raises(UploadError, match="scanned pages"):
        extraction.extract(pdf.tobytes(), "long.pdf")


def test_text_pdf_and_office_files_extract_without_ocr():
    import docx, openpyxl, pymupdf
    pdf = pymupdf.open(); pdf.new_page().insert_text((50, 80), "Invoice Number: INV-7")
    text, method, ocr = extraction.extract(pdf.tobytes(), "t.pdf")
    assert "INV-7" in text and ocr is None and method == "PDF embedded text"
    document = docx.Document(); document.add_paragraph("Name: Arjun Mehta"); out = io.BytesIO(); document.save(out)
    assert extraction.extract(out.getvalue(), "a.docx")[0] == "Name: Arjun Mehta"
    book = openpyxl.Workbook(); book.active.append(["name", "email"]); book.active.append(["A", "a@example.com"]); out = io.BytesIO(); book.save(out)
    result = process(out.getvalue(), "staff.xlsx")
    assert result["document_type"] == "Employee spreadsheet / database" and result["values"]["Row count"] == "1"
    assert result["values"]["Columns"] == "name | email"


# ----------------------------------------------------------- smart extraction

def test_line_items_with_quantity_and_unit_price_are_reconciled():
    text = "Shop\nSteel brackets       40   25.00\nBolts M8 x 10        15.00\nSubtotal: 1,015.00\nTotal: 1,015.00"
    items, problem = extraction.extract_line_items(text, {"Subtotal": "1,015.00", "Total": "1,015.00"})
    # "40  25.00" only adds up if 25.00 is a unit price, so the amount becomes 1000.00
    assert items == [{"description": "Steel brackets", "quantity": "40", "unit_price": "25.00", "amount": "1000.00"},
                     {"description": "Bolts M8", "quantity": "10", "unit_price": "", "amount": "15.00"}] and problem is None


def test_line_items_ignore_totals_payments_and_labelled_lines():
    text = "CITY CAFE\nCappuccino 3.50\nCroissant 2.75\nSUBTOTAL 6.25\nTAX 0.50\nTOTAL 6.75\nCASH 10.00\nCHANGE DUE 3.25\nDeposit: 5.00"
    items, problem = extraction.extract_line_items(text, {"Subtotal": "6.25", "Total": "6.75"})
    assert [item["description"] for item in items] == ["Cappuccino", "Croissant"] and problem is None


def test_line_items_report_a_mismatch_and_handle_no_items():
    items, problem = extraction.extract_line_items("Shop\nWidget 5.00\nGadget 6.00\nTotal: 20.00", {"Total": "20.00"})
    assert len(items) == 2 and "Line items add up to 11.00" in problem
    assert extraction.extract_line_items("Shop\nTotal: 20.00", {"Total": "20.00"}) == ([], None)
    assert extraction.extract_line_items("Shop\nWidget 5.00", {})[1] is None  # nothing to compare against


def test_ocr_spacing_glitches_in_item_rows_are_repaired():
    items, _ = extraction.extract_line_items("Shop\nCable rollx2 80.00\nTotal: 80.00", {"Total": "80.00"})
    assert items[0]["description"] == "Cable roll" and items[0]["quantity"] == "2"


TEMPLATE = {"name": "Insurance policy", "keywords": ["policy schedule"], "fields": [
    {"name": "Policy number", "labels": ["Policy No"], "kind": "Number or ID", "required": True},
    {"name": "Start date", "labels": ["Effective from"], "kind": "Date", "required": False},
    {"name": "Premium", "labels": ["Annual premium"], "kind": "Amount", "required": False}]}
POLICY = "POLICY SCHEDULE\nPolicy No: PL-88421\nEffective from: 2026-04-01\nAnnual premium: Rs. 12,500.00\n"


def test_custom_template_extraction_checks_and_gate():
    result = process(POLICY.encode(), "p.txt", templates=[TEMPLATE])
    assert result["document_type"] == "Insurance policy" and result["type_detected"] is True
    assert result["values"] == {"Policy number": "PL-88421", "Start date": "2026-04-01", "Premium": "Rs. 12,500.00"}
    assert result["status"] == "Auto-accepted" and result["field_order"] == ["Policy number", "Start date", "Premium"]
    missing = process(POLICY.replace("Policy No: PL-88421\n", "").encode(), "p.txt", "Insurance policy", templates=[TEMPLATE])
    assert missing["status"] == "Needs review" and "Missing policy number" in missing["reasons"]
    bad = run_checks("Insurance policy", {"Policy number": "1", "Start date": "31/02/2026", "Premium": "lots"}, template=TEMPLATE)
    assert bad == ["Start date is not a recognisable date", "Premium is not a valid amount"]


def test_templates_do_not_hijack_documents_without_their_keywords():
    assert classify(INVOICE, templates=[TEMPLATE])[0] == "Invoice"
    assert classify(POLICY, templates=[TEMPLATE])[0] == "Insurance policy"
    assert process(INVOICE.encode(), "inv.txt", templates=[TEMPLATE])["document_type"] == "Invoice"


def trusted(number, vendor="Northwind Traders Ltd", total="$1,180.00", status="Approved"):
    return {"document_key": number, "document_type": "Invoice", "review_status": status, "filename": f"{number}.pdf",
            "extracted_fields": {"Invoice number": number, "Vendor": vendor, "Total": total}}


def test_vendor_memory_rules():
    history = [trusted("A"), trusted("B"), trusted("C")]
    values, confidence = parse_fields(INVOICE, "Invoice")
    assert confidence["Vendor"] == 75
    assert extraction.vendor_memory("Invoice", values, confidence, history) == (True, []) and confidence["Vendor"] == 88
    assert extraction.vendor_memory("Invoice", {**values, "Vendor": "Stranger Ltd"}, {}, history) == (False, ["First document from this vendor (Stranger Ltd)"])
    assert extraction.vendor_memory("Invoice", {**values, "Vendor": "Stranger Ltd"}, {}, history[:2]) == (False, [])  # too little history to judge
    known, problems = extraction.vendor_memory("Invoice", {**values, "Total": "$9,000.00"}, {}, history)
    assert known and problems == ["Total is much higher than usual for Northwind Traders Ltd (previous highest 1,180.00)"]
    unreviewed = [trusted(n, status="Needs review") for n in "ABC"]
    assert extraction.vendor_memory("Invoice", values, {}, unreviewed) == (False, [])  # only accepted documents count
    assert extraction.vendor_memory("Receipt", {"Merchant": "New Cafe"}, {}, [{**h, "document_type": "Receipt"} for h in history]) == (False, [])


@needs_tesseract
def test_sideways_and_upside_down_scans_are_read():
    upright = Image.open(io.BytesIO(png(["Seller: Orbit Electricals", "Invoice No: OE-5519", "Date: 2026-12-09", "Total: $378.00"])))
    for angle in (90, 180, 270):
        out = io.BytesIO(); upright.rotate(angle, expand=True, fillcolor="white").save(out, "PNG")
        result = process(out.getvalue(), "scan.png")
        assert result["values"]["Invoice number"] == "OE-5519" and result["values"]["Total"] == "$378.00", angle


@needs_tesseract
def test_blurred_scan_is_cleaned_up_before_reading():
    from PIL import ImageFilter
    sharp = Image.open(io.BytesIO(png(["Metro Fuel Station", "Receipt No: MF-90412", "Date: 2026-11-30", "Total: $43.20"], size=20)))
    blurred = sharp.resize((int(sharp.width * 0.6), int(sharp.height * 0.6))).filter(ImageFilter.GaussianBlur(0.9))
    out = io.BytesIO(); blurred.save(out, "PNG")
    result = process(out.getvalue(), "blurry.png", "Receipt")
    assert result["values"]["Receipt number"] == "MF-90412" and result["values"]["Total"] == "$43.20"


# ------------------------------------------------------------ resource limits

def test_oversized_pdf_pages_are_rendered_at_a_safe_size():
    import pymupdf
    pdf = pymupdf.open(); page = pdf.new_page(width=14400, height=14400)  # a 200 inch square page
    page.insert_text((200, 400), "Invoice Number: BIG-1", fontsize=200)
    data = pdf.tobytes()
    pix = extraction._render_page(pymupdf.open(stream=data, filetype="pdf")[0], zoom=2)
    assert pix.width * pix.height <= 12_500_000
    preview = extraction.render_preview(data, "pdf")
    with Image.open(io.BytesIO(preview)) as image:
        assert image.width * image.height <= 4_200_000


def test_labels_ending_in_punctuation_match():
    assert extraction._label_text(["Ref #: AB-1"], ["Ref #"]) == "AB-1"
    assert extraction._label_id(["Policy No. PL-7"], ["Policy No."]) == "PL-7"
    assert extraction._label_text(["Totally unrelated: x"], ["Total"]) == ""  # word labels still need a boundary


# ------------------------------------------- OCR documents are always verified

@needs_tesseract
def test_ocr_documents_always_go_to_review_even_when_every_check_passes():
    from pathlib import Path
    samples = Path(__file__).resolve().parent.parent / "samples"
    scanned = extraction.process((samples / "invoice_03.png").read_bytes(), "invoice_03.png")
    assert scanned["status"] == "Needs review"
    assert "OCR results must be checked against the original document" in scanned["reasons"]
    typed = extraction.process((samples / "invoice_01.txt").read_bytes(), "invoice_01.txt")
    assert typed["status"] == "Auto-accepted" and not typed["reasons"]
