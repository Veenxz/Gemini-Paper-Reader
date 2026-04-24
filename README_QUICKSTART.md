# Quick Start

## 1. Install

```bash
pip install -r requirements.txt
```

## 2. Launch

```bash
python GPR_PDF_EXT.py
# or
python GPR_PDF_API.py
```

## 3. Minimal Workflow

1. Set API key.
2. Set one or more PDF directories (comma/newline separated).
3. Set output/todo directories.
4. Click `Test API`.
5. Click `Run`.

## 4. Dry Run (No Gemini Call)

Enable `Dry Run (scan only)` then click `Run`.

What you get:
- Deduped scan results
- Size/input estimate logs
- `dry_run_plan_*.csv` in output directory

## 5. Outputs

Per-PDF markdown:
- `<pdf_stem>_*_analysis.md`

Unified run report CSV (both apps):
- `gpr_report_*.csv`

Run report fields:
- `file_name`, `pdf_path`, `status`, `reason`, `score`, `topic_tags`, `summary`, `key_points`, `important_numbers`, `action_items`, `output_path`, `error`

## 6. Build EXE

```bash
.\.venv-pack\Scripts\python.exe -m PyInstaller --noconfirm GPR_PDF_EXT.spec
.\.venv-pack\Scripts\python.exe -m PyInstaller --noconfirm GPR_PDF_API.spec
```

Artifacts:
- `dist/GPR_PDF_EXT_V2.0.exe`
- `dist/GPR_PDF_API_V2.0.exe`
