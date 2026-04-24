# Gemini Paper Reader (GPR)

Gemini Paper Reader is a desktop toolkit for batch PDF analysis.

This repo ships two GUI apps:

- `GPR_PDF_EXT.py`: local extraction + Gemini analysis + post-process pipeline.
- `GPR_PDF_API.py`: Gemini Files API focused workflow.

## What Is Included

- Multi-directory PDF scanning (comma/newline separated paths).
- Fast deduplication by staged fingerprinting (size + sampled hash + full hash fallback on collisions).
- Dry-run mode (scan + dedupe + estimate only, no Gemini call).
- Unified run CSV report (`gpr_report_*.csv`) for both apps.
- Unified dry-run CSV schema for both apps.
- Post-process pipeline for markdown -> structured CSV -> Gemini second-pass analysis.
- Save/load JSON config and run logs in `.gpr_logs/`.

## Installation

```bash
pip install -r requirements.txt
```

Optional OCR stack (for EXT app fallback extraction path):

```bash
pip install pytesseract pypdfium2 pillow
```

## Run

```bash
python GPR_PDF_EXT.py
python GPR_PDF_API.py
```

## Build (Windows)

Preferred interpreter:

```bash
.\.venv-pack\Scripts\python.exe -m PyInstaller --noconfirm GPR_PDF_EXT.spec
.\.venv-pack\Scripts\python.exe -m PyInstaller --noconfirm GPR_PDF_API.spec
```

Output binaries:

- `dist/GPR_PDF_EXT_V2.0.exe`
- `dist/GPR_PDF_API_V2.0.exe`

## Core Output Conventions

### 1) Markdown per PDF

Both apps output one markdown file per PDF:

- Naming pattern: `<pdf_stem>_*_analysis.md` (API adds path-derived suffix for collision safety).
- Header contains `PDF Source` and `PDF Folder`.

### 2) Run CSV report (both apps)

Both apps write `gpr_report_YYYYmmdd_HHMMSS*.csv` with identical fields:

- `file_name`
- `pdf_path`
- `status`
- `reason`
- `score`
- `topic_tags`
- `summary`
- `key_points`
- `important_numbers`
- `action_items`
- `output_path`
- `error`

### 3) Dry-run CSV report (both apps)

Both apps write `dry_run_plan_YYYYmmdd_HHMMSS.csv` with identical fields:

- `index`
- `file_name`
- `file_mb`
- `estimated_input_bytes`
- `pdf_path`

## Post-Process Overview (EXT)

From markdown outputs, EXT can generate:

- `structured_md_*.csv`
- `merged_filtered_*.csv`
- `top_N_*.csv`

Key exported fields include:

- File and source fields: `file_name`, `md_path`, `pdf_source`, `pdf_folder`, `is_ocr_pdf`
- Score fields: `score`, `score_value`
- Structured summary fields: `topic_match`, `quality_of_paper`, `method_relevance`, `novelty_for_project`, `topic_tags`, `summary`, `logic_chain`, `key_points`, `important_numbers`, `action_items`, `limitations_and_critical`, etc.

See `POST_PROCESS_GUIDE.md` for full details.

## Config and Logs

- Default config: `.gpr_config.json`
- Run logs: `.gpr_logs/`

## Notes

- If you use multiple API keys, keys are rotated on retriable key-related failures.
- If dry-run is enabled, Gemini calls are fully skipped.
- Deduplication does not rely on full-file MD5 for every file anymore, improving scan speed on large corpora.
