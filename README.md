# SmartDocs

**Semi-structured document entity extraction with a human-review pipeline.** SmartDocs reads invoices, receipts, forms and other documents, extracts key fields locally with open-source OCR and rules, scores how confident it is, and sends only the doubtful documents to a person.

It runs on four AWS services: **EC2** (the app), **S3** (original files), **DynamoDB** (records and accounts) and **IAM** (the instance role). OCR and parsing are local; no paid AI or OCR service is used.

## How it works

1. **Upload.** The file's real content is checked against its extension, corrupt or oversized files are rejected, and a SHA-256 checksum and size are recorded.
2. **Extract.** Text comes from the file itself where possible (PyMuPDF, python-docx, openpyxl). Scanned pages and images go through Tesseract OCR on the server.
3. **Classify.** If you choose "Auto-detect", a keyword classifier picks the document type.
4. **Parse.** Rules for each document type find the fields. Every field gets a confidence score: 90 for a labelled value (`Total: $19.87`), lower for pattern or position guesses, scaled down when Tesseract was unsure of the scan.
5. **Check.** Required fields present, valid dates, no future dates, valid amounts, subtotal + tax = total, unusually large or zero totals, valid email, and a duplicate check against documents you already saved.
6. **Gate.** If every check passes and every required field is at or above the threshold (70% by default), the document is **Auto-accepted**. Otherwise it is marked **Needs review** with the reasons listed.
7. **Review.** A person corrects the fields and marks the document **Approved** or **Rejected**. Every decision, automatic or human, is kept in the record's history.
8. **Export.** Search the queue and download everything as CSV or JSON.

## Supported documents

Invoice, receipt, purchase order, contract, resume / CV, application form, essay, letter, report, employee spreadsheet, and general document. Invoices, receipts, purchase orders and application forms have the most complete rules. Free-form types (essay, general document) are always sent to a person.

| Format | How it is read |
| --- | --- |
| PDF | Embedded text; Tesseract OCR for scanned pages (up to 10 per file) |
| PNG, JPG/JPEG, TIFF, BMP | Tesseract OCR |
| DOCX | Paragraph text |
| XLSX | Sheet names and cell values |
| CSV, TXT | Plain text |

Uploads are limited to 25 MB and about 300 KB of extracted text.

## Extraction accuracy

`samples/` holds 12 synthetic documents (4 invoices, 4 receipts, 4 application forms) as text files, a Word file, rendered scans and an image-only PDF, with the correct answers in `samples/ground_truth.json`. `python evaluate.py` compares every extracted field with the ground truth.

| Document type | Precision | Recall |
| --- | --- | --- |
| Invoice | 100.0% | 100.0% |
| Receipt | 96.7% | 93.5% |
| Application form | 100.0% | 100.0% |
| **All fields** | **98.8%** | **97.6%** |

- Document type detected correctly: 12 of 12.
- Auto-accepted: 10 of 12, none of them with a wrong field.
- Sent to review: 2 of 12. One is a deliberately degraded scan where OCR misread two fields; the gate caught it.

These numbers describe this sample set only. The samples are synthetic and the rules were developed against them, so real documents with unfamiliar layouts will score lower. Regenerate the samples with `python samples/make_samples.py`.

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
| `SMARTDOCS_REVIEW_THRESHOLD` | Confidence below which a field needs review | `70` |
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

The app runs under gunicorn at `http://<public-ip>:5000/`, survives logout and reboot, and logs to `journalctl -u smartdocs`. To update: `git pull`, `.venv/bin/pip install -r requirements.txt`, `sudo systemctl restart smartdocs`.

## Security

- Accounts with salted password hashes; each account sees only its own documents.
- CSRF token on every form; session cookies are HTTP-only and `SameSite=Lax`.
- An account is locked for 15 minutes after 5 failed logins.
- Storage details (S3 key, extracted text, field names) stay on the server and are never trusted from the browser.
- Security headers: content security policy, no framing, no content-type sniffing.
- Uploads are validated by content, not just by extension.

Not yet in place: HTTPS (needs a domain name), password reset, and team roles. Do not use real sensitive documents on a deployment served over plain HTTP.

## Project structure

```text
SmartDocs/
├── app.py              # Flask routes, sessions, CSRF, review workflow
├── extraction.py       # validation, text extraction, classifier, field rules, checks, confidence gate
├── app_aws.py          # S3 and DynamoDB access
├── evaluate.py         # field-level precision and recall on the samples
├── samples/            # synthetic labelled documents and their generator
├── tests/              # pytest suite with in-memory AWS stand-ins
├── deploy/             # systemd unit and environment file example
├── templates/, static/ # pages and styling
└── requirements.txt, requirements-dev.txt
```

## Limitations

- Field extraction is rule-based, not a trained model. Unusual layouts will produce missing or wrong fields, which is why the confidence gate exists.
- OCR quality depends on scan clarity and orientation.
- The duplicate check compares only the document's own number (invoice, receipt or PO number) within one account.
- Login lockout is per account, so someone who knows an email address can lock that account for 15 minutes by guessing.
