<h1 align="center">SmartDocs</h1>

<p align="center">
  <strong>Semi-structured document entity extraction with a human-review pipeline.</strong><br>
  Reads invoices, receipts and forms, scores how sure it is, and sends only the doubtful ones to a person.
</p>

<p align="center">
  <a href="https://github.com/Thalla-Rishita/SmartDocs/actions/workflows/tests.yml"><img src="https://github.com/Thalla-Rishita/SmartDocs/actions/workflows/tests.yml/badge.svg" alt="Tests"></a>
  <img src="https://img.shields.io/badge/python-3.10%2B-1d5c40" alt="Python 3.10 or later">
  <img src="https://img.shields.io/badge/Flask-3-1d5c40" alt="Flask 3">
  <img src="https://img.shields.io/badge/OCR-Tesseract-1d5c40" alt="Tesseract OCR">
  <img src="https://img.shields.io/badge/AWS-EC2%20%C2%B7%20S3%20%C2%B7%20DynamoDB%20%C2%B7%20IAM-1d5c40" alt="AWS: EC2, S3, DynamoDB, IAM">
</p>

![SmartDocs landing page](docs/screenshots/landing.png)

## Contents

- [Overview](#overview)
- [Demo video](#demo-video)
- [Screenshots](#screenshots)
- [How it works](#how-it-works)
- [Architecture](#architecture)
- [Project objectives](#project-objectives)
- [Supported documents](#supported-documents)
- [Custom templates](#custom-templates)
- [Extraction accuracy](#extraction-accuracy)
- [Getting started](#getting-started)
- [Tests](#tests)
- [Deploy on EC2](#deploy-on-ec2)
- [Security](#security)
- [Project structure](#project-structure)
- [Limitations](#limitations)

## Overview

SmartDocs is a Flask web app. You upload documents; it extracts the key fields and line items on the server with open-source OCR and rules, gives every field a confidence score, and runs a set of checks. Documents that pass are accepted automatically. The rest go to a review queue with the reasons listed, where a person corrects and approves them.

It uses four AWS services: **EC2** runs the app, **S3** keeps the original files, **DynamoDB** keeps the records and accounts, and **IAM** provides the instance role. OCR and parsing are local, so no paid AI or OCR service is involved.

**Highlights**

- Batch upload of PDFs, scans, Word, Excel, CSV and text files, validated by content
- Local Tesseract OCR that retries blurred, sideways and upside-down scans
- Per-field confidence, line items, and checks such as subtotal + tax = total
- A confidence gate with a threshold each reviewer can set; scanned (OCR-read) documents always go to a person
- Vendor memory and duplicate detection
- Custom templates for your own document types
- A review workspace with keyboard shortcuts, bulk actions and full history
- CSV and JSON export
- Field-level precision and recall measured against labelled samples

## Demo video

A 3-minute walkthrough of the live site: creating an account, uploading an invoice, checking the extracted fields, approving it, and the Overview page.

https://github.com/user-attachments/assets/8b204ee6-b834-40c3-9e42-cc86019cc38e

The same file is in the repository at [`docs/demo/smartdocs-demo.mp4`](docs/demo/smartdocs-demo.mp4) (GitHub does not preview videos on the file page; use *View raw* there to download it).

## Screenshots

### Overview page

Totals, how the automatic review decided, why documents needed review, which fields reviewers correct most, and spend by vendor and month.

![Overview page](docs/screenshots/overview.png)

### Documents page

Drag-and-drop upload, status tabs with counts, search, bulk approve and reject, and export.

![Documents page](docs/screenshots/documents.png)

### Review workspace

The document beside its extracted fields, each with a confidence score. Click a field to find it in the text. Shortcuts: `A` approve, `R` reject, `S` save, `N` next.

![Review workspace](docs/screenshots/review.png)

### Dark theme

A document held for review, with the reason shown and the low-confidence field marked.

![Review workspace in the dark theme](docs/screenshots/review-dark.png)

### Settings

Profile, personal review threshold (50 to 95%), password, theme, data export and custom templates.

![Settings page](docs/screenshots/settings.png)

The look is paper and ink with one green accent: a serif for headings, monospaced figures, and light and dark themes. Pages work without JavaScript, and every animation switches off when the visitor's system asks for reduced motion.

## How it works

1. **Upload.** One file or a batch of up to ten. Each file's real content is checked against its extension, corrupt or oversized files are rejected, and a SHA-256 checksum and size are recorded.
2. **Extract.** Text comes from the file itself where possible (PyMuPDF, python-docx, openpyxl). Scanned pages and images go through Tesseract OCR on the server. A doubtful read is retried on a cleaned-up copy of the image, and a very poor one is also tried rotated, so blurred, sideways and upside-down scans are still read.
3. **Classify.** With "Auto-detect", a keyword classifier picks the document type, including your own custom templates.
4. **Parse.** Rules for each document type find the fields. Every field gets a confidence score: 90 for a labelled value (`Total: $19.87`), lower for pattern or position guesses, scaled down when Tesseract was unsure of the scan. Invoices, receipts and purchase orders also have their **line items** read (description, quantity, unit price, amount).
5. **Check.** Required fields present, valid dates, no future dates, valid amounts, subtotal + tax = total, line items add up to the subtotal or total, unusually large or zero totals, valid email, and a duplicate check against documents you already saved.
6. **Remember.** Vendors on documents you have accepted are trusted more. Once an account has some history, an invoice from a vendor never seen before is held for review, and so is a total more than three times anything that vendor has billed before.
7. **Gate.** If every check passes and every required field is at or above your threshold (70% by default), a text-based document can be **Auto-accepted**. OCR-based documents always go to **Needs review** so a person compares the recognized text with the original. Other documents that fail a check are also held for review.
8. **Review.** A person corrects the fields and marks the document **Approved** or **Rejected**, one at a time or several at once. Every decision, automatic or human, is kept in the record's history.
9. **Export.** Search the documents and download everything as CSV or JSON (JSON includes the line items).

## Architecture

```mermaid
flowchart LR
    U([Browser]) -->|HTTP :5000| G[gunicorn + Flask<br>app.py]
    subgraph EC2[EC2 instance · Ubuntu]
        G --> X[extraction.py<br>validate · OCR · classify · parse · check · gate]
        X --> T[Tesseract OCR<br>PyMuPDF · python-docx · openpyxl]
        G --> A[app_aws.py]
    end
    A -->|original files| S3[(S3 bucket)]
    A -->|records · accounts| D[(DynamoDB)]
    IAM{IAM instance role} -.->|least-privilege credentials| A
```

- `extraction.py` holds all intake logic and has no Flask or AWS code, so it is tested on its own.
- `app_aws.py` is the only module that talks to AWS.
- The instance role is limited to object read, write and delete under `tenants/*` in the bucket, and item operations on the two tables.

## Project objectives

| Objective | Where it is met |
| --- | --- |
| Define document templates and field schemas | Built-in schemas for each document type in `extraction.py`, plus custom templates in Settings |
| Validate uploads and store tracking metadata in S3 and DynamoDB | Content-based validation, SHA-256 checksum and size; file in S3, record in DynamoDB |
| Extract text with local open-source OCR and PDF parsing | Tesseract, PyMuPDF, python-docx, openpyxl |
| Extract entities with regular expressions and local rules | Labelled, positional and pattern rules with a confidence score per field |
| Route low-confidence or incomplete extractions to human review | The confidence gate, the checks and the review workspace |
| Evaluate field-level precision and recall against ground truth | `evaluate.py` and `samples/ground_truth.json`, run on every push |

## Supported documents

Invoice, receipt, purchase order, contract, resume / CV, application form, essay, letter, report, employee spreadsheet, general document, and any custom template. Invoices, receipts, purchase orders and application forms have the most complete rules. Free-form types (essay, general document) are always sent to a person.

| Format | How it is read |
| --- | --- |
| PDF | Embedded text; Tesseract OCR for scanned pages (up to 10 per file) |
| PNG, JPG/JPEG, TIFF, BMP | Tesseract OCR |
| DOCX | Paragraph text |
| XLSX | Sheet names and cell values |
| CSV, TXT | Plain text |

An upload is limited to 10 files and 25 MB in total, each document to about 300 KB of extracted text, and each account to 500 documents.

## Custom templates

In Settings you can define your own document type: give it a name, optional keywords for auto-detection, and up to eight fields. For each field you list the labels that appear before its value in the document (for example `Policy No, Policy number`), choose whether it is text, a date, an amount or a number, and say whether it is required. SmartDocs then extracts, checks and gates documents of that type like the built-in ones. Templates are private to the account that created them.

## Extraction accuracy

`samples/` holds 13 synthetic documents (5 invoices, 4 receipts, 4 application forms) as text files, a Word file, rendered scans (one blurred, one sideways) and an image-only PDF, with the correct answers in `samples/ground_truth.json`. `python evaluate.py` compares every extracted field and line item with the ground truth; `--save` refreshes `samples/evaluation.json`, which the Overview page displays.

| Measure | Precision | Recall |
| --- | --- | --- |
| Invoice fields | 100.0% | 100.0% |
| Receipt fields | 100.0% | 100.0% |
| Application form fields | 100.0% | 100.0% |
| **All fields** | **100.0%** | **100.0%** |
| Line items (description and amount both correct) | 77.8% | 77.8% |

- Document type detected correctly: 13 of 13.
- Auto-accepted: 6 of 13, none of them with a wrong field. The six scanned samples go to a person by rule, because OCR-read documents are always verified by hand; the seventh is a receipt whose date has no label, so the gate asks a person to confirm it.
- The line-item misses are rows where OCR dropped the spaces in the description (`LEDpanel`, `A4x20`); the amounts were read correctly.

**Read these numbers with care.** The samples are synthetic and the rules were developed against them, so a perfect field score here shows the pipeline works end to end, not how it will do on documents it has never seen. Real documents with unfamiliar layouts will score lower, which is what the confidence gate and the review queue are for. Regenerate the samples with `python samples/make_samples.py`.

## Getting started

Requirements: Python 3.10 or later, [Tesseract OCR](https://github.com/tesseract-ocr/tesseract) (Ubuntu: `sudo apt install tesseract-ocr`; Windows: the UB Mannheim installer; set `TESSERACT_CMD` if it is not on `PATH`), and AWS credentials for the bucket and tables.

```bash
git clone https://github.com/Thalla-Rishita/SmartDocs.git
cd SmartDocs
python -m venv .venv
source .venv/bin/activate          # Windows: .\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python app.py                      # http://127.0.0.1:5000/
```

### Configuration

| Variable | Purpose | Default |
| --- | --- | --- |
| `AWS_REGION` | Region of the bucket and tables | `us-east-1` |
| `SMARTDOCS_S3_BUCKET` | Private bucket for original uploads | none (required) |
| `SMARTDOCS_DDB_TABLE` | Documents table | `SmartDocsDocuments` |
| `SMARTDOCS_USERS_TABLE` | Users table | `SmartDocsUsers` |
| `SMARTDOCS_SECRET_KEY` | Signs session cookies; set a long random value | development key |
| `SMARTDOCS_REVIEW_THRESHOLD` | Default confidence below which a field needs review (each user can change theirs in Settings) | `70` |
| `SMARTDOCS_COOKIE_SECURE` | Set to `1` when served over HTTPS | off |
| `TESSERACT_CMD` | Path to the Tesseract binary | found on `PATH` |

DynamoDB tables: `SmartDocsUsers` with String partition key `email`; `SmartDocsDocuments` with String partition key `tenant_id` and String sort key `document_key`. Credentials come from boto3's default chain; on EC2 that is the instance role. Never put access keys in the code.

## Tests

```bash
python -m pip install -r requirements-dev.txt
pytest
```

The tests use in-memory stand-ins for S3 and DynamoDB, so they never touch AWS. OCR tests are skipped when Tesseract is not installed. GitHub Actions runs the tests and the evaluation on every push (`.github/workflows/tests.yml`).

## Deploy on EC2

Assumes an Ubuntu instance with the SmartDocs instance role attached and port 5000 open in its security group.

```bash
sudo apt update && sudo apt install -y python3-venv git tesseract-ocr
git clone https://github.com/Thalla-Rishita/SmartDocs.git ~/SmartDocs && cd ~/SmartDocs
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt

sudo cp deploy/smartdocs.env.example /etc/smartdocs.env
sudo nano /etc/smartdocs.env          # set the bucket name and a random secret key
sudo chmod 600 /etc/smartdocs.env

sudo cp deploy/smartdocs.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now smartdocs
```

The app runs under gunicorn at `http://<public-ip>:5000/`, survives logout and reboot, and logs to `journalctl -u smartdocs`. Pages, styles and scripts are gzip-compressed, and static files carry a content hash in their URL so browsers cache them for a year. To update: `git pull`, `.venv/bin/pip install -r requirements.txt`, `sudo systemctl restart smartdocs`.

## Security

- Accounts with salted password hashes; each account sees only its own documents.
- CSRF token on every form; session cookies are HTTP-only and `SameSite=Lax`.
- An account is locked for 15 minutes after 5 failed logins. Passwords can be changed in Settings.
- Original files are downloaded through links that expire after 5 minutes; deleting a document removes its record and its file.
- Storage details (S3 key, extracted text, field names) stay on the server and are never trusted from the browser.
- Security headers: a content security policy with no inline scripts or styles, no framing, no content-type sniffing, and a permissions policy that switches off camera, microphone and location.
- CSV exports neutralise values that a spreadsheet would run as formulas.
- Error pages never show internal details; they are logged on the server instead.
- Oversized PDF pages and images are scaled down before rendering, so one file cannot exhaust the server's memory. An account can hold up to 500 documents.
- Uploads are validated by content, not just by extension.

Not yet in place: HTTPS (needs a domain name), password reset, and team roles. Do not use real sensitive documents on a deployment served over plain HTTP.

## Project structure

```text
SmartDocs/
├── app.py              # Flask routes, sessions, CSRF, review workflow
├── extraction.py       # validation, OCR, classifier, field rules, line items, templates, checks, vendor memory, gate
├── app_aws.py          # S3 and DynamoDB access
├── evaluate.py         # field-level precision and recall on the samples
├── samples/            # synthetic labelled documents, their generator and the saved evaluation summary
├── tests/              # pytest suite with in-memory AWS stand-ins
├── deploy/             # systemd unit and environment file example
├── docs/               # README screenshots and the demo video
├── templates/          # one template per page
├── static/             # style.css (layout), fx.css (paper-and-ink look and motion), app.js, fx.js, theme.js
└── requirements.txt, requirements-dev.txt
```

## Limitations

- Field extraction is rule-based, not a trained model. Unusual layouts will produce missing or wrong fields, which is why the confidence gate exists.
- OCR quality depends on scan clarity and orientation.
- Line items are read from simple one-row-per-item layouts. Tables with wrapped descriptions or several numeric columns will be missed or misread.
- The duplicate check compares only the document's own number (invoice, receipt or PO number) within one account.
- Vendor memory matches vendor names exactly (ignoring case), so `ACME Ltd` and `ACME Limited` count as different vendors.
- A batch is processed inside one web request; ten scanned files can take a minute or two.
- Login lockout is per account, so someone who knows an email address can lock that account for 15 minutes by guessing.
