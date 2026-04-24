# EXE User Guide

This guide targets packaged binaries:
- `GPR_PDF_EXT_V2.0.exe`
- `GPR_PDF_API_V2.0.exe`

## First Run

1. Double-click EXE.
2. Enter API key.
3. Set PDF input directory/directories.
4. Set output directory.
5. Click `Test API`, then `Run`.

## UI Notes

- Multi-directory input is supported (comma or newline).
- Log panel uses leveled color rendering with timestamped lines.
- `Dry Run (scan only)` does not call Gemini.

## Output Files

### Markdown
- One markdown per PDF.

### Run report CSV
- `gpr_report_*.csv` (both apps, unified schema)
- Fields:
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

### Dry-run CSV
- `dry_run_plan_*.csv` (both apps)
- Fields:
  - `index`
  - `file_name`
  - `file_mb`
  - `estimated_input_bytes`
  - `pdf_path`

## EXT Post-Process

In EXT app, click `Post Process`:
1. Run markdown parsing and CSV generation.
2. Optional: choose CSV fields via `CSV Fields`.
3. Run Gemini second-pass analysis (`Gemini Analysis` / `Ask`).

Generated CSVs:
- `structured_md_*.csv`
- `merged_filtered_*.csv`
- `top_N_*.csv`

## Logs and Config

- Config file: `.gpr_config.json`
- Logs: `.gpr_logs/`

## Security Reminder

Do not commit local config, API keys, outputs, or EXE artifacts to Git.
