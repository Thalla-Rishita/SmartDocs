"""Generate the synthetic sample documents and their ground truth.

Run from the repository root:  python samples/make_samples.py

Every document here is made up. The set mixes clean text files, a Word file,
and rendered "scans" (PNG and an image-only PDF, one blurred and one sideways)
with different label styles, so the evaluation exercises the parsing rules,
the line-item reader and the OCR path.
"""
from __future__ import annotations

import io
import json
from pathlib import Path

import pymupdf as fitz
from docx import Document
from PIL import Image, ImageDraw, ImageFilter, ImageFont

HERE = Path(__file__).resolve().parent

# name -> (document type, text, ground truth, render options)
SAMPLES = {
    "invoice_01.txt": ("Invoice", """Northwind Traders Ltd
123 Market Street, Pune

INVOICE
Invoice Number: INV-1001
Invoice Date: 2026-11-03
Bill To: Rao Hardware

Item                Qty   Price
Steel brackets       40   25.00

Subtotal: $1,000.00
Tax: $180.00
Total: $1,180.00
Currency: USD
""", {"Invoice number": "INV-1001", "Invoice date": "2026-11-03", "Vendor": "Northwind Traders Ltd",
      "Subtotal": "1000.00", "Tax": "180.00", "Total": "1180.00", "Currency": "USD"},
     {"items": [("Steel brackets", "1000.00")]}),

    "invoice_02.txt": ("Invoice", """Blauwal Logistik GmbH
Hafenstrasse 9, Hamburg

Invoice # BL/2026/0457
Dated: 14.10.2026
Customer: Meyer & Sohn

Freight services October
Sub total: € 2.450,00
VAT (19%): € 465,50
Amount due: € 2.915,50
""", {"Invoice number": "BL/2026/0457", "Invoice date": "14.10.2026", "Vendor": "Blauwal Logistik GmbH",
      "Subtotal": "2450.00", "Tax": "465.50", "Total": "2915.50", "Currency": "EUR"}, {}),

    "invoice_03.png": ("Invoice", """Seller: Kavya Print Works
Tax Invoice
Invoice No: KPW-7781
Date: 21 Nov 2026
Bill To: Lotus School

Subtotal: Rs. 12,000.00
GST (18%): Rs. 2,160.00
Total: Rs. 14,160.00
""", {"Invoice number": "KPW-7781", "Invoice date": "21 Nov 2026", "Vendor": "Kavya Print Works",
      "Subtotal": "12000.00", "Tax": "2160.00", "Total": "14160.00", "Currency": "INR"}, {"size": 30}),

    "invoice_04.pdf": ("Invoice", """Harbor Office Supply
INVOICE 2026-0093
Issued 5 December 2026

Paper A4 x 20       90.00
Toner x 2          110.00

Subtotal           200.00
Sales tax           16.00
Total due          216.00 USD
""", {"Invoice number": "2026-0093", "Invoice date": "5 December 2026", "Vendor": "Harbor Office Supply",
      "Subtotal": "200.00", "Tax": "16.00", "Total": "216.00", "Currency": "USD"},
     {"size": 30, "items": [("Paper A4", "90.00"), ("Toner", "110.00")]}),

    "receipt_01.txt": ("Receipt", """Merchant: Green Leaf Grocery
Receipt No: R-55120
Date: 2026-12-02
Subtotal: $18.40
Tax: $1.47
Total: $19.87
Payment method: Visa
""", {"Merchant": "Green Leaf Grocery", "Receipt number": "R-55120", "Date": "2026-12-02", "Subtotal": "18.40",
      "Tax": "1.47", "Total": "19.87", "Currency": "USD", "Payment method": "Visa"}, {}),

    "receipt_02.txt": ("Receipt", """CITY CAFE
Shop 4, Lake Road

Receipt 884213
12/11/2026 08:41
Cashier: Ana

Cappuccino          3.50
Croissant           2.75
SUBTOTAL            6.25
TAX                 0.50
TOTAL               6.75
CASH               10.00
CHANGE DUE          3.25
Thank you!
""", {"Merchant": "CITY CAFE", "Receipt number": "884213", "Date": "12/11/2026", "Subtotal": "6.25",
      "Tax": "0.50", "Total": "6.75", "Currency": "", "Payment method": "Cash"},
     {"items": [("Cappuccino", "3.50"), ("Croissant", "2.75")]}),

    "receipt_03.png": ("Receipt", """Sunrise Pharmacy
Receipt No: SP-30077
Date: 2026-11-28

Vitamin C            8.00
Bandages             4.50
Subtotal: $12.50
Tax: $0.75
Total: $13.25
Paid by: Mastercard
""", {"Merchant": "Sunrise Pharmacy", "Receipt number": "SP-30077", "Date": "2026-11-28", "Subtotal": "12.50",
      "Tax": "0.75", "Total": "13.25", "Currency": "USD", "Payment method": "Mastercard"},
     {"size": 30, "items": [("Vitamin C", "8.00"), ("Bandages", "4.50")]}),

    "receipt_04.png": ("Receipt", """Metro Fuel Station
Receipt No: MF-90412
Date: 2026-11-30
Subtotal: $40.00
Tax: $3.20
Total: $43.20
Payment method: Debit Card
""", {"Merchant": "Metro Fuel Station", "Receipt number": "MF-90412", "Date": "2026-11-30", "Subtotal": "40.00",
      "Tax": "3.20", "Total": "43.20", "Currency": "USD", "Payment method": "Debit Card"}, {"size": 20, "degrade": True}),

    "invoice_05.png": ("Invoice", """Seller: Orbit Electricals
Invoice No: OE-5519
Date: 2026-12-09
Bill To: Sunrise Pharmacy

LED panel x 6        270.00
Cable roll x 2        80.00

Subtotal: $350.00
Tax: $28.00
Total: $378.00
""", {"Invoice number": "OE-5519", "Invoice date": "2026-12-09", "Vendor": "Orbit Electricals",
      "Subtotal": "350.00", "Tax": "28.00", "Total": "378.00", "Currency": "USD"},
     {"size": 30, "rotate": 90, "items": [("LED panel", "270.00"), ("Cable roll", "80.00")]}),

    "form_01.txt": ("Application form", """JOB APPLICATION FORM

Applicant Name: Priya Nair
Email: priya.nair@example.com
Phone: +91 98450 12345
Application Date: 2026-11-18
Position applied for: Data Analyst
Highest qualification: B.Sc. Statistics
""", {"Applicant name": "Priya Nair", "Email": "priya.nair@example.com", "Phone": "+91 98450 12345",
      "Application date": "2026-11-18", "Role or program": "Data Analyst", "Qualifications": "B.Sc. Statistics"}, {}),

    "form_02.txt": ("Application form", """Graduate Admissions - Application Form

Full name: Daniel Okafor
Contact email - d.okafor@example.org
Mobile: 020 7946 0321
Programme: M.Sc. Environmental Engineering
Submitted on: 9 October 2026

Education
B.Eng. Civil Engineering, 2024
""", {"Applicant name": "Daniel Okafor", "Email": "d.okafor@example.org", "Phone": "020 7946 0321",
      "Application date": "9 October 2026", "Role or program": "M.Sc. Environmental Engineering",
      "Qualifications": "B.Eng. Civil Engineering, 2024"}, {}),

    "form_03.png": ("Application form", """Volunteer Application Form
Applicant Name: Meera Joshi
Email: meera.joshi@example.com
Phone: 080 4123 9900
Application Date: 2026-12-05
Role: Weekend Tutor
Qualifications: B.Ed. English
""", {"Applicant name": "Meera Joshi", "Email": "meera.joshi@example.com", "Phone": "080 4123 9900",
      "Application date": "2026-12-05", "Role or program": "Weekend Tutor", "Qualifications": "B.Ed. English"}, {"size": 30}),

    "form_04.docx": ("Application form", """Membership Application Form
Name: Arjun Mehta
Email: arjun.mehta@example.net
Telephone: 011 2345 6789
Date: 01/12/2026
Applying for: Library Membership
Degree: M.A. History
""", {"Applicant name": "Arjun Mehta", "Email": "arjun.mehta@example.net", "Phone": "011 2345 6789",
      "Application date": "01/12/2026", "Role or program": "Library Membership", "Qualifications": "M.A. History"}, {}),
}


def render(text: str, size: int = 30, degrade: bool = False, rotate: int = 0) -> Image.Image:
    font = ImageFont.load_default(size=size)
    lines = text.splitlines()
    width = int(max(font.getlength(line) for line in lines)) + 80
    image = Image.new("RGB", (width, int(len(lines) * size * 1.5) + 80), "white")
    draw = ImageDraw.Draw(image)
    for i, line in enumerate(lines):
        draw.text((40, 40 + i * size * 1.5), line, fill="black", font=font)
    if degrade:  # a poor photocopy: shrunk, blurred, slightly rotated
        small = image.resize((int(image.width * 0.6), int(image.height * 0.6)))
        image = small.filter(ImageFilter.GaussianBlur(0.9)).rotate(1.2, expand=True, fillcolor="white")
    if rotate:  # a page scanned sideways
        image = image.rotate(rotate, expand=True, fillcolor="white")
    return image


def main() -> None:
    truth = {}
    for name, (doc_type, text, fields, options) in SAMPLES.items():
        options = dict(options)
        items = [{"description": description, "amount": amount} for description, amount in options.pop("items", [])]
        path = HERE / name
        if name.endswith(".txt"):
            path.write_text(text, encoding="utf-8", newline="\n")
        elif name.endswith(".docx"):
            doc = Document()
            for line in text.splitlines():
                doc.add_paragraph(line)
            doc.save(path)
        else:
            image = render(text, **options)
            if name.endswith(".png"):
                image.save(path)
            else:  # image-only PDF, so the text can only be recovered by OCR
                png = io.BytesIO(); image.save(png, "PNG")
                pdf = fitz.open()
                page = pdf.new_page(width=image.width / 2, height=image.height / 2)
                page.insert_image(page.rect, stream=png.getvalue())
                pdf.save(path)
        truth[name] = {"document_type": doc_type, "fields": fields, "line_items": items}
    (HERE / "ground_truth.json").write_text(json.dumps(truth, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    print(f"Wrote {len(SAMPLES)} samples and ground_truth.json to {HERE}")


if __name__ == "__main__":
    main()
