# SmartDocs

**Semi-structured document entity extraction with a human-review pipeline.** SmartDocs reads invoices, receipts, forms and other documents, extracts key fields locally with open-source OCR and rules, scores how confident it is, and sends only the doubtful documents to a person.

It runs on four AWS services: **EC2** (the app), **S3** (original files), **DynamoDB** (records and accounts) and **IAM** (the instance role). OCR and parsing are local; no paid AI or OCR service is used.

## How it works

1. **Upload.** One file or a batch of up to ten. Each file's real content is checked against its extension, corrupt or oversized files are rejected, and a SHA-256 checksum and size are recorded.
2. **Extract.** Text comes from the file itself where possible (PyMuPDF, python-docx, openpyxl). Scanned pages and images go through Tesseract OCR on the server. A doubtful read is retried on a cleaned-up copy of the image, and a very poor one is also tried rotated, so blurred, sideways and upside-down scans are still read.
3. **Classify.** With "Auto-detect", a keyword classifier picks the document type, including your own custom templates.
4. **Parse.** Rules for each document type find the fields. Every field gets a confidence score: 90 for a labelled value (`Total: $19.87`), lower for pattern or position guesses, scaled down when Tesseract was unsure of the scan. Invoices, receipts and purchase orders also have their **line items** read (description, quantity, unit price, amount).
5. **Check.** Required fields present, valid dates, no future dates, valid amounts, subtotal + tax = total, line items add up to the subtotal or total, unusually large or zero totals, valid email, and a duplicate check against documents you already saved.
6. **Remember.** Vendors on documents you have accepted are trusted more. Once an account has some history, an invoice from a vendor never seen before is held for review, and so is a total more than three times anything that vendor has billed before.
7. **Gate.** If every check passes and every required field is at or above your threshold (70% by default), the document is **Auto-accepted**. Otherwise it is marked **Needs review** with the reasons listed.
8. **Review.** A person corrects the fields and marks the document **Approved** or **Rejected**, one at a time or several at once. Every decision, automatic or human, is kept in the record's history.
9. **Export.** Search the documents and download everything as CSV or JSON (JSON includes the line items).

## The site

| Screen | What it is for |
| --- | --- |
| Landing | Explains the product to visitors who are not logged in |
| Overview | Totals; how the automatic review decided and why documents needed review; which fields reviewers correct most; spend by vendor and by month from accepted documents; extraction accuracy on the labelled samples; recent documents |
| Documents | Drag-and-drop upload (single or batch), status tabs with counts, search, pagination, bulk approve and reject, CSV and JSON export |
| Review workspace | The document beside its fields, confidence colours, click a field to find it in the text, line items, keyboard shortcuts (`A` approve, `R` reject, `S` save, `N` next), re-extract as another type, download or delete the original, full history |
| Settings | Name, password, personal review threshold (50 to 95%), light or dark theme, data export, and custom templates |

The look is paper and ink with one green accent: a serif for headings, monospaced figures, light (paper) and dark (ink) themes. Motion follows the same idea: a 3D stack of paper on the landing page that leans toward the pointer and fans apart on scroll, a pipeline section driven by scroll position, highlighter marks and a scan line, an ink stamp when a document is decided, charts and counters that animate in. All of it is optional: pages work without JavaScript, and every animation switches off when the visitor's system asks for reduced motion.

## Custom templates

In Settings you can define your own document type: give it a name, optional keywords for auto-detection, and up to eight fields. For each field you list the labels that appear before its value in the document (for example `Policy No, Policy number`), choose whether it is text, a date, an amount or a number, and say whether it is required. SmartDocs then extracts, checks and gates documents of that type like the built-in ones. Templates are private to the account that created them.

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
- Auto-accepted: 12 of 13, none of them with a wrong field. The 13th is a receipt whose date has no label, so the gate asks a person to confirm it.
- The line-item misses are rows where OCR dropped the spaces in the description (`LEDpanel`, `A4x20`); the amounts were read correctly.

**Read these numbers with care.** The samples are synthetic and the rules were developed against them, so a perfect field score here shows the pipeline works end to end, not how it will do on documents it has never seen. Real documents with unfamiliar layouts will score lower, which is what the confidence gate and the review queue are for. Regenerate the samples with `python samples/make_samples.py`.

## Run locally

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

## Deploy on EC2 (Ubuntu)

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
