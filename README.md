# SmartDocs

SmartDocs is a local human-review pipeline for semi-structured documents used by companies and individuals.

## Supported inputs
PDF, scanned PDF, PNG/JPG/TIFF/BMP, DOCX, XLSX, CSV, and TXT.

## Document types
Invoice, receipt, purchase order, contract, resume/CV, application form, essay, letter, report, employee spreadsheet/database, and general document. Each type starts with a suggested field schema; reviewers can edit extracted values before saving.

## Run in VS Code on Windows
1. Extract the SmartDocs folder and open it in VS Code.
2. In Terminal > New Terminal run:

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe app.py
```

3. Keep the terminal open and visit http://127.0.0.1:5000/.

Install Tesseract OCR separately to process image files and scanned PDF pages. Digital PDFs, DOCX, XLSX, CSV, and TXT do not require OCR.

## Data
Reviewed records are saved to `smartdocs.db` locally. Uploaded files are processed in memory and are not stored by the app. Exports are available in the review queue.

## Limits
Field suggestions are lightweight heuristics, not a trained extraction model. Review all results. Excel/CSV import extracts table text; it does not connect to or modify an external company database. Add or customize schemas in `SCHEMAS` in `app.py` for your organization.
