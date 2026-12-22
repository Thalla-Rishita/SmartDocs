# SmartDocs

**A human-in-the-loop document extraction and review app for individuals and organizations.** SmartDocs reads common business and personal documents, suggests structured fields, lets a reviewer correct them, and stores reviewed records for search and export.

## What it does

1. Upload a document.
2. Select the document type.
3. Extract text from the file and suggest fields.
4. Review, correct, and approve or reject the suggestions.
5. Search saved reviews and export records as CSV or JSON.

## Supported document types

- Invoice
- Receipt
- Purchase order
- Contract
- Resume / CV
- Application form
- Essay
- Letter
- Report
- Employee spreadsheet / database
- General document

## Supported file formats

| Format | How SmartDocs reads it |
| --- | --- |
| PDF | Reads embedded text; runs local Tesseract OCR on scanned pages |
| PNG, JPG/JPEG, TIFF, BMP | Uses local Tesseract OCR |
| DOCX | Reads Word paragraph text |
| XLSX | Reads worksheet names and table cell values |
| CSV | Reads comma-separated text |
| TXT | Reads plain text |

Maximum upload size is 25 MB. OCR runs on the machine hosting the app with the open-source Tesseract engine; scanned PDF pages are rendered individually and read locally. No paid OCR service is used.

## Requirements

- Python 3.10 or later
- Windows, macOS, or Linux
- AWS credentials with access to the configured S3 bucket and DynamoDB tables
- Tesseract OCR installed on the machine running the app (Ubuntu: `sudo apt install tesseract-ocr`; Windows: the UB Mannheim installer). Set `TESSERACT_CMD` if it is not on `PATH`.

## Clone and run

### 1. Clone the repository

```bash
git clone https://github.com/Thalla-Rishita/SmartDocs.git
cd SmartDocs
```

### 2. Create a virtual environment

**Windows PowerShell:**

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
```

**Windows Command Prompt:**

```cmd
py -m venv .venv
.venv\Scripts\activate.bat
```

**macOS or Linux:**

```bash
python3 -m venv .venv
source .venv/bin/activate
```

### 3. Install Python dependencies

```bash
python -m pip install -r requirements.txt
```

### 4. Start the app

```bash
python app.py
```

Open **http://127.0.0.1:5000/** in a browser on the same computer. Keep the terminal open while using the app. Press `Ctrl+C` in the terminal to stop it.

### Open in VS Code

Use **File → Open Folder** to open the cloned `SmartDocs` directory. Select the project virtual environment as the Python interpreter, then use **Terminal → New Terminal** and follow the commands above.

## Data storage and exports

Reviewed records are stored in DynamoDB, and original uploads are stored in a private S3 bucket. Use the review queue to search records, update review status, and download CSV or JSON exports.

## Project structure

```text
SmartDocs/
├── app.py                 # Flask routes, extraction, and field suggestions
├── app_aws.py             # S3 and DynamoDB access
├── deploy/                # systemd unit and environment file example for EC2
├── requirements.txt       # Python dependencies
├── templates/             # HTML pages
│   ├── base.html
│   ├── index.html
│   ├── queue.html
│   ├── review.html
│   ├── login.html, signup.html, error.html
├── static/
│   └── style.css          # Page styling
└── README.md
```

## Current scope and limitations

- Field extraction uses lightweight, document-type-specific heuristics. It is not a trained machine-learning model, so reviewers should verify every suggestion.
- User accounts and document review records use DynamoDB; uploaded source files use S3.
- Spreadsheet uploads are read for review; SmartDocs does not connect to or modify an external employee database.
- Signup and login are available, with document records scoped to the logged-in account. This prototype does not yet include organization/team roles or administrator controls.
- OCR quality depends on scan clarity and orientation.

## Security notes

Do not commit `.env` files, credentials, uploaded documents, or local databases. The repository `.gitignore` excludes these local files. Before exposing the app beyond a demo, add CSRF protection, HTTPS, rate limiting, and a strong `SMARTDOCS_SECRET_KEY`.

## AWS configuration

`app_aws.py` contains helpers for private S3 document uploads and DynamoDB record storage. It uses boto3's default credential chain. On EC2, attach an instance profile IAM role; do not add access keys to source code.

Configure `AWS_REGION`, `SMARTDOCS_S3_BUCKET`, `SMARTDOCS_DDB_TABLE`, and `SMARTDOCS_USERS_TABLE` as environment variables. Set `AWS_REGION` to the Region containing your S3 bucket and DynamoDB tables. Create `SmartDocsUsers` with String partition key `email`, and `SmartDocsDocuments` with String partition key `tenant_id` plus String sort key `document_key`. Flask signup/login and document routes use DynamoDB; original uploaded files are stored in S3.

## Account login and signup

SmartDocs provides signup and login with salted password hashes. Document records are scoped to the authenticated user. For local use, a development secret fallback is provided. Before hosting publicly, set a strong `SMARTDOCS_SECRET_KEY` environment variable, enable HTTPS, and add CSRF protection, rate limiting, account recovery, and production-grade database/storage configuration.


The EC2 instance role needs S3 access for the configured bucket and DynamoDB access for the configured tables. Scope both to the SmartDocs bucket and tables.

## Deploy on EC2 (Ubuntu)

These steps assume an Ubuntu instance with the SmartDocs instance role attached and port 5000 open in its security group.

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

The app then runs under gunicorn at `http://<public-ip>:5000/`, survives logout and reboot, and logs to `journalctl -u smartdocs`. To update: `git pull`, `.venv/bin/pip install -r requirements.txt`, `sudo systemctl restart smartdocs`.
