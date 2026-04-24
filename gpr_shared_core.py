"""Shared core utilities for GPR desktop applications.

This module centralizes:
- exception hierarchy
- API key loading and normalization
- retry strategy with cancellation support
- API key pool rotation utilities
"""

from __future__ import annotations

import getpass
import hashlib
import json
import os
import random
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable
from google.genai import errors as genai_errors


class PDFAnalyzerException(Exception):
    """Base exception for PDF analyzers."""


class FileError(PDFAnalyzerException):
    """File operation exception."""


class APIError(PDFAnalyzerException):
    """API call exception."""


class ValidationError(PDFAnalyzerException):
    """Input validation exception."""


class RunCancelled(PDFAnalyzerException):
    """Raised when user cancellation is requested."""


class RetryStrategy:
    """Retry strategy with error-aware wait windows."""

    RETRYABLE_ERRORS = {500, 502, 503, 429}

    @staticmethod
    def is_retryable(exception: Exception) -> tuple[bool, int | None]:
        """Return whether the exception should be retried plus error code if known."""
        if genai_errors is not None:
            try:
                if isinstance(exception, genai_errors.ServerError):
                    code = getattr(exception, "status_code", None)
                    return code in RetryStrategy.RETRYABLE_ERRORS, code
                if isinstance(exception, genai_errors.APIError):
                    code = getattr(exception, "status_code", None)
                    if code in RetryStrategy.RETRYABLE_ERRORS:
                        return True, code
            except Exception:  # noqa: BLE001
                pass

        if isinstance(exception, (TimeoutError, ConnectionError)):
            return True, None

        return False, None

    @staticmethod
    def get_wait_time(attempt: int, error_code: int | None = None) -> float:
        """Compute retry wait in seconds with jitter and service-specific penalties."""
        wait_seconds = 2 ** max(1, attempt)
        if error_code == 503:
            wait_seconds = max(wait_seconds, 10)
            if attempt > 2:
                wait_seconds += attempt * 5
        elif error_code == 429:
            wait_seconds = max(wait_seconds, 30)
        return wait_seconds + random.uniform(0, 1)


def wait_with_cancel(seconds: float, should_stop: Callable[[], bool]) -> None:
    """Sleep in short intervals to stay responsive to cancellation."""
    end = time.time() + max(0.0, float(seconds))
    while time.time() < end:
        if should_stop():
            raise RunCancelled("Run cancelled by user.")
        time.sleep(0.1)


def run_with_retry(
        call_api: Callable[[], str],
        max_retries: int,
        should_stop: Callable[[], bool],
        on_retry: Callable[[int, int, float, Exception,
                            int | None], None] | None = None,
        should_retry: Callable[[int, Exception,
                                int | None], bool] | None = None,
    wait_time_fn: Callable[[int, int | None], float] | None = None,
) -> str:
    """Execute API call with RetryStrategy and cancellation support."""
    for attempt in range(1, max_retries + 1):
        if should_stop():
            raise RunCancelled("Run cancelled by user.")
        try:
            return call_api()
        except Exception as exc:  # noqa: BLE001
            retryable, error_code = RetryStrategy.is_retryable(exc)
            if not retryable or attempt >= max_retries:
                raise
            if should_retry is not None and not should_retry(attempt, exc, error_code):
                raise
            if wait_time_fn is not None:
                wait_seconds = wait_time_fn(attempt, error_code)
            else:
                wait_seconds = RetryStrategy.get_wait_time(attempt, error_code)
            if on_retry is not None:
                on_retry(attempt, max_retries, wait_seconds, exc, error_code)
            wait_with_cancel(wait_seconds, should_stop)
    raise RuntimeError("Retry loop exited unexpectedly")


def _split_api_key_candidates(raw_value: str) -> list[str]:
    parts = re.split(r"[\n,;]+", raw_value)
    return [part.strip().strip('"').strip("'") for part in parts if part.strip()]


def _read_keys_from_file(file_path: Path) -> list[str]:
    candidates: list[str] = []
    if not file_path.is_file():
        return candidates

    try:
        if os.name == "posix":
            stat = file_path.stat()
            if stat.st_mode & 0o077:
                return candidates
    except OSError:
        return candidates

    try:
        content = file_path.read_text(encoding="utf-8")
    except (IOError, OSError):
        return candidates

    for line in content.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" in line:
            name, value = line.split("=", 1)
            if name.strip() in {
                    "GEMINI_API_KEY",
                    "GOOGLE_API_KEY",
                    "API_KEY",
                    "GEMINI_API_KEYS",
                    "GOOGLE_API_KEYS",
            }:
                candidates.extend(_split_api_key_candidates(
                    value.strip().strip('"').strip("'")))
        else:
            candidates.extend(_split_api_key_candidates(line))
    return candidates


def get_api_keys(
        cli_key: str = "",
        allow_prompt: bool = False,
        validate_key: Callable[[str], bool] | None = None,
) -> list[str]:
    """Resolve Gemini API keys from CLI/env/files with deduplication."""
    candidates: list[str] = []

    if cli_key.strip():
        candidates.extend(_split_api_key_candidates(cli_key))

    for env_name in ("GEMINI_API_KEYS", "GOOGLE_API_KEYS"):
        multi_key_value = os.getenv(env_name, "").strip()
        if multi_key_value:
            candidates.extend(_split_api_key_candidates(multi_key_value))

    for env_name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        single_key_value = os.getenv(env_name, "").strip()
        if single_key_value:
            candidates.append(single_key_value)

    for key_file in (Path.cwd() / "GPR-API", Path(__file__).resolve().parent / "GPR-API"):
        candidates.extend(_read_keys_from_file(key_file))

    for env_file in (Path.cwd() / ".env", Path(__file__).resolve().parent / ".env"):
        candidates.extend(_read_keys_from_file(env_file))

    if allow_prompt and os.isatty(0):
        try:
            entered = getpass.getpass("Enter Gemini API key: ").strip()
            if entered:
                candidates.extend(_split_api_key_candidates(entered))
        except OSError:
            pass

    valid_keys: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        if not candidate or candidate in seen:
            continue
        if validate_key is not None and not validate_key(candidate):
            continue
        seen.add(candidate)
        valid_keys.append(candidate)

    if valid_keys:
        return valid_keys

    raise ValueError(
        "API key not found. Configure one of the following:\n"
        "1. Set environment variable: GEMINI_API_KEY or GOOGLE_API_KEY\n"
        "2. Create GPR-API file with one or more API keys\n"
        "3. Create .env file with GEMINI_API_KEY=your_key\n"
    )


def should_rotate_api_key(error_text: str) -> bool:
    """Return True for key-scoped failures where trying the next key is useful."""
    text = (error_text or "").lower()
    if any(marker in text for marker in ("resource_exhausted", "quota", "429", "quota_limit")):
        return True
    return any(
        marker in text
        for marker in (
            "unauthorized",
            "permission denied",
            "forbidden",
            "invalid api key",
            "api key not valid",
            "invalid authentication",
            "authentication failed",
            "401",
            "403",
        )
    )


def normalize_output_language_label(label: str, default: str = "en") -> str:
    """Normalize language labels to canonical en/zh values."""
    lookup = {
        "en": "en",
        "english": "en",
        "zh": "zh",
        "chinese": "zh",
    }
    return lookup.get((label or "").strip().lower(), default)


def normalize_image_input_resolution_label(
        label: str,
        allowed_choices: Iterable[str] = ("LOW", "MEDIUM", "HIGH"),
        default: str = "MEDIUM",
) -> str:
    """Normalize image resolution labels to allowed uppercase values."""
    normalized = (label or "").strip().upper()
    allowed = {choice.upper() for choice in allowed_choices}
    if normalized in allowed:
        return normalized
    return default


def resolve_default_subdir(input_dir_name: str, child_dir_name: str) -> Path:
    """Resolve child directory under default input directory from current cwd."""
    return (Path.cwd() / input_dir_name / child_dir_name).resolve()


def normalize_config_keys(config_dict: dict, alias_map: dict[str, str]) -> dict:
    """Return a copy of config with legacy keys mapped to new schema keys."""
    normalized = dict(config_dict)
    for old_key, new_key in alias_map.items():
        if new_key not in normalized and old_key in normalized:
            normalized[new_key] = normalized[old_key]
    return normalized


COMMON_CONFIG_KEY_ALIASES: dict[str, str] = {
    "pdf_dirs": "dir",
    "workers": "parallel_workers",
    "language": "output_language",
    "use_skill": "use_skill_context",
    "export_images": "export_pdf_images",
    "image_resolution": "image_input_resolution",
}


def normalize_legacy_config_keys(config_dict: dict, extra_alias_map: dict[str, str] | None = None) -> dict:
    """Normalize legacy config keys using shared aliases plus optional app-specific aliases."""
    alias_map = dict(COMMON_CONFIG_KEY_ALIASES)
    if extra_alias_map:
        alias_map.update(extra_alias_map)
    return normalize_config_keys(config_dict, alias_map)


def validate_multiple_directories(paths_text: str) -> tuple[bool, str, list[Path]]:
    """Validate comma/newline-separated directory paths and return resolved Path list."""
    if not paths_text or not paths_text.strip():
        return False, "At least one directory path must be provided", []

    try:
        parts = [part.strip() for part in re.split(
            r"[\n,]+", paths_text) if part.strip()]
        dirs: list[Path] = []
        for part in parts:
            d = Path(part).expanduser().resolve()
            if not d.exists() or not d.is_dir():
                return False, f"Directory not found: {d}", []
            if not os.access(d, os.R_OK):
                return False, f"Directory is not readable: {d}", []
            dirs.append(d)

        if not dirs:
            return False, "No valid directory paths found", []

        return True, "", dirs
    except Exception as exc:  # noqa: BLE001
        return False, f"Error parsing directories: {exc}", []


def build_common_config_defaults(
        *,
        dir_path: str,
        model: str,
        max_retries: str,
        file_delay: str,
        parallel_workers: str,
        output_path: str,
        image_output_path: str,
        todo_path: str,
        output_language: str,
        recursive: bool,
        overwrite: bool,
        enable_resume: bool,
        dry_run: bool,
        use_skill_context: bool,
        export_pdf_images: bool,
        image_input_resolution: str,
) -> dict:
    """Build shared default config fields used by both GUI apps."""
    return {
        "api_key": "",
        "dir": dir_path,
        "model": model,
        "max_retries": max_retries,
        "file_delay": file_delay,
        "parallel_workers": parallel_workers,
        "output_path": output_path,
        "image_output_path": image_output_path,
        "todo_path": todo_path,
        "output_language": output_language,
        "recursive": recursive,
        "overwrite": overwrite,
        "enable_resume": enable_resume,
        "dry_run": dry_run,
        "use_skill_context": use_skill_context,
        "export_pdf_images": export_pdf_images,
        "image_input_resolution": image_input_resolution,
    }


def serialize_config_from_schema(schema: list[tuple[str, object]]) -> dict:
    """Serialize config dict from a schema list of (key, tk.Variable-like object)."""
    return {key: var.get() for key, var in schema}


def restore_config_from_schema(
        schema: list[tuple[str, object]],
        config_dict: dict,
        defaults: dict,
        *,
        extra_alias_map: dict[str, str] | None = None,
) -> dict:
    """Apply normalized config values to schema variables and return normalized dict."""
    normalized = normalize_legacy_config_keys(
        config_dict, extra_alias_map=extra_alias_map)
    for key, var in schema:
        var.set(normalized.get(key, defaults[key]))
    return normalized


def write_dry_run_report_csv(plan: dict, output_dir: Path, file_prefix: str) -> Path:
    """Write dry-run plan rows to CSV and return report path."""
    output_dir.mkdir(parents=True, exist_ok=True)
    report_rows = ["index,file_name,file_mb,estimated_input_bytes,pdf_path"]
    for row in plan.get("rows", []):
        report_rows.append(
            f"{row['index']},{row['file_name']},{row['file_mb']},{row['estimated_input_bytes']},\"{row['pdf_path']}\""
        )
    report_path = output_dir / \
        f"{file_prefix}_{time.strftime('%Y%m%d_%H%M%S')}.csv"
    report_path.write_text("\n".join(report_rows) + "\n", encoding="utf-8")
    return report_path


def build_dry_run_preview_lines(plan: dict, preview_limit: int = 20) -> list[str]:
    """Build compact dry-run preview lines for logs."""
    rows = plan.get("rows", [])
    limit = max(0, int(preview_limit))
    lines: list[str] = []
    for row in rows[:limit]:
        lines.append(
            f"  [{row['index']}] {row['file_name']} ({row['file_mb']} MB)")
    if len(rows) > limit:
        lines.append(f"  ... {len(rows) - limit} more file(s)")
    return lines


def read_skill_markdown_file(file_path: str | Path) -> str:
    """Read skill markdown and strip YAML frontmatter when present."""
    try:
        path = Path(file_path).expanduser().resolve()
        if not path.exists() or not path.is_file():
            return ""
        content = path.read_text(encoding="utf-8").strip()
        if not content:
            return ""
        if content.startswith("---"):
            parts = content.split("---", 2)
            if len(parts) == 3 and parts[2].strip():
                content = parts[2].strip()
            else:
                return ""
        return content
    except (IOError, OSError):
        return ""


class CoreConfigManager:
    """Shared config/log manager for all desktop apps."""

    CONFIG_FILE = Path.cwd() / ".gpr_config.json"
    LOG_DIR = Path.cwd() / ".gpr_logs"

    @staticmethod
    def _resolve_config_path(file_path: str | Path | None) -> Path:
        if file_path is None:
            return CoreConfigManager.CONFIG_FILE
        return Path(file_path).expanduser().resolve()

    @staticmethod
    def save_config(config_dict: dict, file_path: str | Path | None = None) -> bool:
        """Save configuration JSON to disk."""
        try:
            target_path = CoreConfigManager._resolve_config_path(file_path)
            target_path.parent.mkdir(parents=True, exist_ok=True)
            target_path.write_text(
                json.dumps(config_dict, indent=2, default=str),
                encoding="utf-8",
            )
            return True
        except Exception:
            return False

    @staticmethod
    def load_config(file_path: str | Path | None = None) -> dict:
        """Load configuration JSON from disk."""
        try:
            target_path = CoreConfigManager._resolve_config_path(file_path)
            if target_path.exists():
                return json.loads(target_path.read_text(encoding="utf-8"))
        except Exception:
            pass
        return {}

    @staticmethod
    def get_log_file(prefix: str = "gpr") -> Path:
        """Return timestamped log file path in shared log directory."""
        CoreConfigManager.LOG_DIR.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        return CoreConfigManager.LOG_DIR / f"{prefix}_{timestamp}.log"


def build_dry_run_plan(
        pdf_paths: Iterable[Path],
        mode: str = "text",
        max_chars_per_pdf: int = 250000,
        request_overhead_bytes: int = 2000,
) -> dict:
    """Build scan-only plan and rough input-byte estimate without Gemini calls."""
    rows: list[dict] = []
    total_file_bytes = 0
    total_estimated_input_bytes = 0

    for idx, pdf_path in enumerate(pdf_paths, start=1):
        try:
            resolved = pdf_path.resolve()
            stat = resolved.stat()
        except OSError:
            continue

        file_bytes = max(0, int(stat.st_size))
        total_file_bytes += file_bytes

        if mode == "file":
            estimated_input_bytes = file_bytes
        else:
            estimated_text_chars = min(
                max_chars_per_pdf, int(file_bytes * 0.20))
            estimated_input_bytes = max(
                0, estimated_text_chars + request_overhead_bytes)

        total_estimated_input_bytes += estimated_input_bytes
        rows.append(
            {
                "index": idx,
                "file_name": resolved.name,
                "pdf_path": str(resolved),
                "file_bytes": file_bytes,
                "file_mb": round(file_bytes / (1024 * 1024), 3),
                "estimated_input_bytes": estimated_input_bytes,
            }
        )

    return {
        "rows": rows,
        "total_files": len(rows),
        "total_file_bytes": total_file_bytes,
        "total_file_mb": round(total_file_bytes / (1024 * 1024), 3),
        "total_estimated_input_bytes": total_estimated_input_bytes,
        "total_estimated_input_mb": round(total_estimated_input_bytes / (1024 * 1024), 3),
        "mode": mode,
    }


class ApiKeyPool:
    """Thread-safe API key pool with invalidation and current-key lookup."""

    def __init__(self, api_keys: list[str]) -> None:
        self._lock = threading.Lock()
        self._api_keys = list(dict.fromkeys(key.strip()
                              for key in api_keys if key and key.strip()))
        self._current_index = 0

    def current_key(self) -> str | None:
        with self._lock:
            if not self._api_keys:
                return None
            if self._current_index >= len(self._api_keys):
                self._current_index = 0
            return self._api_keys[self._current_index]

    def key_count(self) -> int:
        with self._lock:
            return len(self._api_keys)

    def invalidate_key(self, api_key: str) -> bool:
        with self._lock:
            if not self._api_keys:
                return False
            try:
                idx = self._api_keys.index(api_key)
            except ValueError:
                return False

            self._api_keys.pop(idx)
            if not self._api_keys:
                self._current_index = 0
                return True

            if idx < self._current_index:
                self._current_index -= 1
            elif idx == self._current_index and self._current_index >= len(self._api_keys):
                self._current_index = 0
            return True


def _path_sort_key(path: Path) -> str:
    """Stable case-insensitive path key for deterministic ordering."""
    try:
        return str(path.resolve()).replace("\\", "/").lower()
    except Exception:  # noqa: BLE001
        return str(path).replace("\\", "/").lower()


def compute_file_md5(file_path: Path, chunk_size: int = 1024 * 1024) -> str:
    """Compute full MD5 hash for file content deduplication."""
    hasher = hashlib.md5()
    with file_path.open("rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def compute_file_fast_fingerprint(file_path: Path, sample_size: int = 64 * 1024) -> str:
    """Compute a fast content fingerprint using sparse samples.

    This avoids full-file hashing for most files by reading only head/middle/tail
    samples plus file size metadata.
    """
    stat = file_path.stat()
    size = int(stat.st_size)
    hasher = hashlib.blake2b(digest_size=16)
    hasher.update(size.to_bytes(8, byteorder="little", signed=False))

    with file_path.open("rb") as handle:
        if size <= sample_size * 3:
            hasher.update(handle.read())
            return hasher.hexdigest()

        head = handle.read(sample_size)
        middle_offset = max(0, (size // 2) - (sample_size // 2))
        handle.seek(middle_offset)
        middle = handle.read(sample_size)
        tail_offset = max(0, size - sample_size)
        handle.seek(tail_offset)
        tail = handle.read(sample_size)

    hasher.update(head)
    hasher.update(middle)
    hasher.update(tail)
    return hasher.hexdigest()


def _collect_readable_pdf_paths(pdf_paths: Iterable[Path]) -> list[Path]:
    """Normalize path list and keep only readable PDF files."""
    resolved_paths: list[Path] = []
    seen_paths: set[str] = set()
    for pdf in pdf_paths:
        try:
            resolved = pdf.resolve()
        except Exception:  # noqa: BLE001
            continue
        path_key = _path_sort_key(resolved)
        if path_key in seen_paths:
            continue
        if not resolved.is_file() or resolved.suffix.lower() != ".pdf":
            continue
        if not os.access(resolved, os.R_OK):
            continue
        seen_paths.add(path_key)
        resolved_paths.append(resolved)
    return resolved_paths


def _dedupe_group_by_content_fast(paths: list[Path], keep_order: bool) -> list[Path]:
    """Dedupe same-size files using fast fingerprint, then full MD5 for collisions."""
    if len(paths) <= 1:
        return list(paths)

    ordered = list(paths) if keep_order else sorted(paths, key=_path_sort_key)

    by_fast_fingerprint: dict[str, list[Path]] = {}
    for path in ordered:
        try:
            quick = compute_file_fast_fingerprint(path)
        except (IOError, OSError):
            continue
        by_fast_fingerprint.setdefault(quick, []).append(path)

    unique: list[Path] = []
    for group in by_fast_fingerprint.values():
        if len(group) == 1:
            unique.append(group[0])
            continue

        # Rare collision path: verify with full MD5 to keep exact semantics.
        seen_hashes: set[str] = set()
        for path in group:
            try:
                digest = compute_file_md5(path)
            except (IOError, OSError):
                continue
            if digest in seen_hashes:
                continue
            seen_hashes.add(digest)
            unique.append(path)

    return unique


def dedupe_pdf_paths_by_md5(pdf_paths: Iterable[Path]) -> list[Path]:
    """Dedupe PDFs by content with a fast staged fingerprint pipeline."""
    resolved_paths = _collect_readable_pdf_paths(pdf_paths)

    if len(resolved_paths) <= 1:
        return sorted(resolved_paths, key=_path_sort_key)

    by_size: dict[int, list[Path]] = {}
    for path in resolved_paths:
        try:
            size = path.stat().st_size
        except OSError:
            continue
        by_size.setdefault(size, []).append(path)

    unique: list[Path] = []
    for _, group in by_size.items():
        if len(group) == 1:
            unique.append(group[0])
            continue
        unique.extend(_dedupe_group_by_content_fast(group, keep_order=False))

    return sorted(unique, key=_path_sort_key)


def dedupe_pdf_paths_by_md5_preserve_order(pdf_paths: Iterable[Path]) -> list[Path]:
    """Dedupe PDFs by content while preserving first-seen input order."""
    ordered_paths = _collect_readable_pdf_paths(pdf_paths)

    if len(ordered_paths) <= 1:
        return ordered_paths

    by_size: dict[int, list[Path]] = {}
    for path in ordered_paths:
        try:
            size = path.stat().st_size
        except OSError:
            continue
        by_size.setdefault(size, []).append(path)

    unique_by_size: dict[int, list[Path]] = {}
    for size, group in by_size.items():
        if len(group) == 1:
            unique_by_size[size] = [group[0]]
        else:
            unique_by_size[size] = _dedupe_group_by_content_fast(
                group, keep_order=True)

    result: list[Path] = []
    seen_result: set[str] = set()
    for path in ordered_paths:
        path_key = _path_sort_key(path)
        if path_key in seen_result:
            continue
        group = unique_by_size.get(path.stat().st_size, [])
        if any(_path_sort_key(candidate) == path_key for candidate in group):
            result.append(path)
            seen_result.add(path_key)

    return result


def find_pdf_files(root: Path, recursive: bool = True, dedupe_by_md5: bool = True) -> list[Path]:
    """Find readable PDFs under root with optional content-based deduplication."""
    if not root.exists() or not root.is_dir():
        return []

    if recursive:
        candidates = [p for p in root.rglob("*") if p.suffix.lower() == ".pdf"]
    else:
        candidates = [p for p in root.glob("*") if p.suffix.lower() == ".pdf"]

    if not dedupe_by_md5:
        return sorted(
            [
                p.resolve()
                for p in candidates
                if p.is_file() and os.access(p, os.R_OK)
            ],
            key=_path_sort_key,
        )

    return dedupe_pdf_paths_by_md5(candidates)


# Short aliases for readability at call sites.
norm_lang = normalize_output_language_label
norm_img_res = normalize_image_input_resolution_label
norm_cfg_keys = normalize_config_keys
norm_legacy_cfg = normalize_legacy_config_keys
read_skill_md = read_skill_markdown_file
resolve_subdir = resolve_default_subdir
CoreCfg = CoreConfigManager
build_plan = build_dry_run_plan
build_cfg_defaults = build_common_config_defaults
ser_cfg = serialize_config_from_schema
restore_cfg = restore_config_from_schema
write_dry_csv = write_dry_run_report_csv
dry_preview_lines = build_dry_run_preview_lines
validate_dirs = validate_multiple_directories
dedupe_pdfs = dedupe_pdf_paths_by_md5
dedupe_pdfs_keep_order = dedupe_pdf_paths_by_md5_preserve_order
find_pdfs = find_pdf_files
api_keys = get_api_keys
run_retry = run_with_retry
rotate_key = should_rotate_api_key
