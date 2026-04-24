"""GPR-API-ANA: PDF Analysis & Report Generation Tool with Gemini (GUI Version).

Lightweight GUI application for batch PDF analysis and report generation
using Google Gemini API, inspired by GPR_PDF_EXT.py architecture.

Features:
- Modern GUI with progress tracking
- Direct integration with Gemini API
- Batch PDF processing with configurable parameters
- Real-time progress and logging
- Structured report export (Markdown)
"""


import ctypes
import csv
import hashlib
import json
import os
import queue
import sys
import threading
import time
import tkinter as tk
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk
import google.genai as genai
from google.genai import errors as genai_errors
import re
from typing import Callable
from gpr_shared_core import (
    APIError,
    CoreCfg,
    FileError,
    PDFAnalyzerException,
    RunCancelled,
    RetryStrategy,
    ApiKeyPool,
    api_keys,
    build_plan,
    build_cfg_defaults,
    dedupe_pdfs_keep_order,
    dry_preview_lines,
    find_pdfs,
    norm_legacy_cfg,
    norm_img_res,
    norm_lang,
    read_skill_md,
    restore_cfg,
    resolve_subdir,
    ser_cfg,
    run_with_retry,
    should_rotate_api_key,
    validate_dirs,
    write_dry_csv,
)


class AppConfig:
    """Application configuration model."""

    # Directory defaults
    INPUT_DIR: str = "PDFs"
    OUTPUT_DIR: str = "outputs"
    IMAGE_OUTPUT_DIR: str = "images"
    TODO_DIR: str = "todo"

    # API defaults
    DEFAULT_MODEL: str = "gemini-3.1-flash-lite-preview"
    DEFAULT_LANGUAGE: str = "zh"

    # Processing limits
    MAX_READ_PAGES: int = 150
    MAX_PDF_SIZE_MB: int = 100  # Maximum PDF file size in megabytes
    MAX_RETRIES_DEFAULT: int = 3
    FILE_DELAY_SECONDS_DEFAULT: int = 1
    PARALLEL_WORKERS_DEFAULT: int = 1
    RECURSIVE_DEFAULT: bool = True
    OVERWRITE_DEFAULT: bool = False
    ENABLE_RESUME_DEFAULT: bool = True
    EXPORT_PDF_IMAGES_DEFAULT: bool = False
    DRY_RUN_DEFAULT: bool = False
    DEFAULT_IMAGE_INPUT_RESOLUTION: str = "MEDIUM"
    IMAGE_INPUT_RESOLUTION_CHOICES: tuple = ("LOW", "MEDIUM", "HIGH")

    # Models list
    MODELS: tuple = (
        "gemini-3-flash-preview",
        "gemini-3.1-flash-lite-preview",
        "gemma-4-31b-it",
        "gemma-4-26b-a4b-it",
        "gemini-2.5-flash",
        "gemini-2.5-flash-lite",
    )
    LANGUAGE_CHOICES: tuple = ("en", "zh")
    USE_SKILL_CONTEXT_DEFAULT: bool = True
    PROMPT_SECTION_VISIBLE_DEFAULT: bool = False

    # UI scaling
    STANDARD_SCREEN_DPI: float = 96.0
    UI_SCALING_MAX: float = 2.0


CONFIG = AppConfig()


# ============================================================================
# UI Constants Unified (Centralized Configuration)
# ============================================================================

class UIConstants:
    """Unified UI constants and styling configuration."""

    # Window settings
    WINDOW_TITLE = "Gemini PDF Analyzer"
    WINDOW_GEOMETRY = "980x1000"
    WINDOW_MIN_WIDTH = 600
    WINDOW_MIN_HEIGHT = 700
    QUEUE_POLL_MS = 150

    # Fonts (font_family, size) tuples
    FONTS = {
        'ui': ("Segoe UI", 12),
        'title': ("Segoe UI Semibold", 12),
        'mono': ("Consolas", 12),
        'input': ("Segoe UI", 14),
    }

    # Color scheme
    COLORS = {
        'app_bg': "#eef3f9",
        'card_bg': "#ffffff",
        'text': "#1f2937",
        'title': "#0f172a",
        'hint': "#475569",
        'accent': "#0ea5e9",
        'accent_active': "#0284c7",
        'accent_disabled': "#94a3b8",
        'log_bg': "#0b1220",
        'log_text': "#e2e8f0",
        'progress_blue': "#2563eb",
        'prompt_bg': "#f8fafc",
        'prompt_text': "#0f172a",
        'success': "#bafdbc",
    }

    # Padding and spacing
    PADDING = {
        'main': 14,
        'card': 12,
        'row': 6,
        'button_x': 8,
        'button_y': 4,
        'entry': 6,
        'combobox': 5,
    }

    # Component sizes
    BUTTON_PADDING = (14, 8)
    PROMPT_HEIGHT = 8
    LOG_HEIGHT = 18
    BORDER_WIDTH = 1

    # Prompt section
    PROMPT_HEADER_TITLE = "Prompt"
    PROMPT_RESET_BUTTON_TEXT = "Reset Prompt"
    PROMPT_HIDE_BUTTON_TEXT = "Hide"
    PROMPT_SHOW_BUTTON_TEXT = "Show"
    PROMPT_SECTION_HINT = "Prompt will be used as the guide and requirements for PDF analysis. Leave empty to use default."
    USE_SKILL_CONTEXT_TEXT = "Use Skill Context"
    EXPORT_PDF_IMAGES_TEXT = "Export PDF Images"
    TEST_API_PROMPT = "Reply with exactly: API_OK"
    STANDARD_SCREEN_DPI = 96.0
    UI_SCALING_MAX = 2.0


# ============================================================================
# Prompt Cache - Avoid Rebuilding Same Prompts Repeatedly
# ============================================================================

class PromptCache:
    """Cache for built prompts to reduce CPU overhead."""

    def __init__(self):
        self._cache: dict[tuple[str, bool], str] = {}

    def get(self, language: str, use_skill: bool) -> str | None:
        """Get cached prompt or None if not in cache."""
        key = (language, use_skill)
        return self._cache.get(key)

    def set(self, language: str, use_skill: bool, prompt: str) -> None:
        """Cache a prompt."""
        key = (language, use_skill)
        self._cache[key] = prompt

    def invalidate(self) -> None:
        """Clear entire cache."""
        self._cache.clear()

    def invalidate_language(self, language: str) -> None:
        """Clear cache for specific language."""
        keys_to_remove = [k for k in self._cache.keys() if k[0] == language]
        for key in keys_to_remove:
            del self._cache[key]


# ============================================================================
# Media Resolution Mapping for Gemini API
# ============================================================================

MEDIA_RESOLUTION_MAP = {
    "LOW": genai.types.MediaResolution.MEDIA_RESOLUTION_LOW,
    "MEDIUM": genai.types.MediaResolution.MEDIA_RESOLUTION_MEDIUM,
    "HIGH": genai.types.MediaResolution.MEDIA_RESOLUTION_HIGH,
}

MODEL_CHOICES = CONFIG.MODELS

# Global instances for optimization
_prompt_cache = PromptCache()

# ============================================================================
# Configuration Access (Use CONFIG directly instead of duplicates)
# ============================================================================

# Direct access to AppConfig - eliminates redundant aliases
DEFAULT_INPUT_DIR_NAME = CONFIG.INPUT_DIR
DEFAULT_OUTPUT_DIR_NAME = CONFIG.OUTPUT_DIR
DEFAULT_MODEL = CONFIG.DEFAULT_MODEL
DEFAULT_OUTPUT_LANGUAGE_LABEL = CONFIG.DEFAULT_LANGUAGE
DEFAULT_MAX_RETRIES_GUI = CONFIG.MAX_RETRIES_DEFAULT
DEFAULT_PARALLEL_WORKERS_GUI = CONFIG.PARALLEL_WORKERS_DEFAULT

# Prompt templates and skill context
PAPER_ANALYSIS_SKILL_FILE = "paper-analysis-skill.md"


DEFAULT_PROMPT_PREFIX = (
    "--- CLEAR CONTEXT START ---\n"
    "# Role: \n"
    "You are an experienced academic researcher skilled at academic writing and reading.\n"
    "You are doing research related to hyaluronic acid based dynamic hydrogels,\n"
    "especially hydrazide functional HA, additionally chemical modifications of HA,\n"
    "your research goals are facile control the dynamic properties of these hydrogels.\n\n"

    "Tasks: \n"
    "Analyze the provided PDF document comprehensively with Analysis Skill.\n\n"
)

LANGUAGE_PROMPT_SUFFIX_BY_LABEL = {
    "en": "Output language requirement: respond in English.",
    "zh": "Translate outputs in Chinese, keep structured output labels in English.",
}

ANTI_HALLUCINATION_INSTRUCTIONS = (
    "Requirements:\n"
    "- Provide structured, evidence-based analysis\n"
    "- Extract key information, insights, and data\n"
    "- Format output in clear Markdown\n"
    "- Be concise but comprehensive\n"
    "- For every claim, explicitly cite the source (section, paragraph, figure/table number, page number if available).\n"
    "- If the paper does not mention a required piece of information, state 'Not mentioned in the document' — do not infer or guess.\n"
    "- Distinguish between author statements (Tier 1-3) and your own interpretations (Tier 4, marked with [?] or [inferred]).\n\n"
)

MODEL_OUTPUT_SCHEMA = (
    "# Note\n"
    "- Only based information present in the provided document. \n"
    "- If information is missing, write exactly: `Not mentioned in the document`.\n"
    "- Never fabricate citations, numbers, data, or author names.\n"
    "- Quote or paraphrase only from the given content. For each key claim, you must be able to point to a specific sentence, paragraph, or figure.\n"
    "- Distinguish between results (Tier 2), author interpretations (Tier 3), and your own inferences (Tier 4). Use the evidence hierarchy markers below.\n"
    "- For any numeric claim, state the unit, range, and statistical measure if provided (mean ± SD, p-value, n, etc.). If not provided, say 'no measure of variability given'.\n"
)

# Loaded lazily from paper-analysis-skill.md when needed, with caching for efficiency
SKILL_PROMPT = ""

# ============================================================================
# Skill Context Manager
# ============================================================================


class SkillContextManager:
    """Manages skill context state and content with source tracking."""

    def __init__(self):
        self.current_skill = ""  # Current skill content
        self.source = None  # 'file', 'preset', or None
        self.source_name = ""  # File path or preset name

    def set_from_preset(self, preset_name: str, preset_text: str) -> None:
        """Set skill from preset."""
        self.current_skill = preset_text
        self.source = 'preset'
        self.source_name = preset_name

    def set_from_file(self, file_path: str, file_content: str) -> None:
        """Set skill from loaded file."""
        self.current_skill = file_content
        self.source = 'file'
        self.source_name = file_path

    def get_skill(self, force_reload: bool = False) -> str:
        """Get current skill, fallback to default if not set."""
        if self.current_skill:
            if force_reload and self.source == 'file' and self.source_name:
                refreshed = read_skill_md(self.source_name)
                if refreshed:
                    self.current_skill = refreshed
                    return refreshed
            return self.current_skill
        return load_paper_analysis_prompt(force_reload=force_reload)

    def get_source_type(self) -> str:
        """Get source type string for UI display."""
        if not self.source:
            return "default"
        return self.source

    def get_source_name(self) -> str:
        """Get source name/path."""
        return self.source_name

    def reset(self) -> None:
        """Reset to default skill."""
        self.current_skill = ""
        self.source = None
        self.source_name = ""


# Global skill context manager instance
_skill_manager = SkillContextManager()


# ============================================================================
# Preset Prompts for Different Document Types
# ============================================================================

PRESET_PROMPTS = {
    "Academic Paper": (
        "# 📘 Academic Paper Analysis\n\n"
        "Analyze this academic paper comprehensively and provide a structured report.\n\n"
        "## 1. Paper Overview\n"
        "- **Title & Authors** - Official title and author information\n"
        "- **Publication Details** - Journal/Conference, publication year, DOI\n"
        "- **Research Field** - Academic discipline and research area\n\n"
        "## 2. Research Framework\n"
        "- **Research Question/Hypothesis** - The core problem being investigated\n"
        "- **Significance** - Why this research matters in the field\n"
        "- **Background & Related Work** - Prior research and knowledge gap addressed\n\n"
        "## 3. Methodology\n"
        "- **Research Design** - Overall approach (experimental, theoretical, review, etc.)\n"
        "- **Methods & Materials** - Specific techniques, tools, and data sources\n"
        "- **Key Limitations** - Acknowledged constraints and assumptions\n\n"
        "## 4. Key Findings & Results\n"
        "- **Main Discoveries** - Primary results and insights\n"
        "- **Supporting Evidence** - Data, statistics, and supporting details\n"
        "- **Unexpected Results** - Any surprising or notable findings\n\n"
        "## 5. Contribution & Impact\n"
        "- **Novelty** - What is new/groundbreaking about this work\n"
        "- **Implications** - Theoretical and practical implications\n"
        "- **Applications** - Real-world applications and future directions\n"
        "- **Recommendations** - Suggested next steps for the research community\n\n"
        "## Quality Assessment\n"
        "Use a table format: | Criteria | Assessment | Evidence |\n"
        "- Strengths of research design and methodology\n"
        "- Weaknesses or areas for improvement\n"
        "- Relevance to current research landscape\n"
        "\n**Output:** Provide structured Markdown with clear sections and evidence-based conclusions."
    ),
    "Technical Doc": (
        "# 🛠️ Technical Documentation Analysis\n\n"
        "Extract and organize technical information from this documentation.\n\n"
        "## 1. Document Overview\n"
        "- **Purpose & Scope** - What this documentation covers\n"
        "- **Target Audience** - Intended users and technical level\n"
        "- **Version & Maintenance** - Document version and last update date\n\n"
        "## 2. System Architecture\n"
        "- **High-Level Design** - Overall system structure and components\n"
        "- **Component Relationships** - How modules/services interact\n"
        "- **Technology Stack** - Languages, frameworks, and technologies used\n\n"
        "## 3. API/Interfaces\n"
        "- **Available Functions/Endpoints** - Method signatures with parameters\n"
        "- **Input/Output Specifications** - Data types and formats\n"
        "- **Error Handling** - Error codes and exception handling\n\n"
        "## 4. Installation & Setup\n"
        "- **Prerequisites** - System requirements and dependencies\n"
        "- **Installation Steps** - Step-by-step setup instructions\n"
        "- **Configuration** - Key settings and environment variables\n\n"
        "## 5. Technical Considerations\n"
        "- **Performance** - Optimization tips and resource requirements\n"
        "- **Security** - Authentication, authorization, and best practices\n"
        "- **Troubleshooting** - Common issues and solutions\n"
        "- **Examples & Code Samples** - Practical usage examples\n\n"
        "**Output:** Structure as a developer-focused reference guide with code examples and clear instructions."
    ),
    "Business Report": (
        "# 📊 Business Report Analysis\n\n"
        "Analyze this business document and extract strategic insights.\n\n"
        "## 1. Executive Summary\n"
        "- **Report Title & Purpose** - What is this analysis about\n"
        "- **Key Stakeholders** - Who commissioned/benefits from this report\n"
        "- **Timeframe & Scope** - Time period covered and coverage area\n\n"
        "## 2. Current Situation\n"
        "- **Market Context** - Industry trends and competitive landscape\n"
        "- **Key Metrics & Data** - Important numbers, statistics, and KPIs\n"
        "- **Performance Analysis** - Current state versus targets/benchmarks\n\n"
        "## 3. Findings & Insights\n"
        "- **Major Conclusions** - What the data reveals and what it means\n"
        "- **Opportunities** - Potential advantages and growth areas\n"
        "- **Risks & Challenges** - Identified problems and potential obstacles\n"
        "- **Root Causes** - Understanding why current situation exists\n\n"
        "## 4. Strategic Recommendations\n"
        "| Priority | Recommendation | Expected Impact | Timeline | Resources |\n"
        "| --- | --- | --- | --- | --- |\n"
        "- Short-term actions (0-3 months)\n"
        "- Medium-term initiatives (3-12 months)\n"
        "- Long-term strategy (12+ months)\n\n"
        "## 5. Financial & Business Impact\n"
        "- **ROI & Cost-Benefit Analysis** - Expected financial outcomes\n"
        "- **Success Metrics** - How to measure effectiveness\n"
        "- **Implementation Risks** - Potential barriers and mitigation strategies\n\n"
        "**Output:** Present as a boardroom-ready summary with clear business value and actionable recommendations."
    ),
    "Patent": (
        "# 📚 Patent Analysis\n\n"
        "Provide a comprehensive technical and commercial analysis of this patent.\n\n"
        "## 1. Patent Identification\n"
        "- **Patent Number & Title** - Full official title and patent ID\n"
        "- **Applicant/Assignee** - Company or individual who filed the patent\n"
        "- **Inventors** - Who created the invention\n"
        "- **Filing & Grant Dates** - Important timeline information\n"
        "- **Status** - Active/expired/pending status\n\n"
        "## 2. Technical Classification\n"
        "- **IPC/CPC Classification** - International Patent Classification codes\n"
        "- **Technical Field** - Area of technology (e.g., biotechnology, software, mechanical)\n"
        "- **Narrow vs. Broad Applications** - Scope of the technology\n\n"
        "## 3. Technical Content\n"
        "- **Problem Statement** - Challenge that this invention solves\n"
        "- **Core Innovation** - The key novel idea or approach\n"
        "- **Technical Solution** - How the invention works (simplified explanation)\n"
        "- **Key Advantages** - Benefits over existing solutions\n"
        "- **Working Principle** - Mechanism of operation\n\n"
        "## 4. Claims & Scope\n"
        "- **Independent Claims** - Broadest protection scope\n"
        "- **Dependent Claims** - Specific embodiments and variations\n"
        "- **Scope of Protection** - What is and isn't covered\n"
        "- **Vulnerabilities** - Potential design-around opportunities\n\n"
        "## 5. Practical Embodiments\n"
        "- **Specific Examples** - Concrete implementations described\n"
        "- **Drawings & Figures** - Key diagrams and what they illustrate\n"
        "- **Reference Numerals** - Important components and their functions\n"
        "- **Use Cases** - Real-world applications\n\n"
        "## 6. Patent Strength & Market Potential\n"
        "- **Novelty Assessment** - What makes this truly novel\n"
        "- **Non-Obviousness** - Why it's not an obvious combination\n"
        "- **Enforceability** - Likelihood of defending against challenges\n"
        "- **Market Potential** - Commercial viability and industry relevance\n"
        "- **Related Art** - Referenced prior patents and patents by same assignee\n\n"
        "**Output:** Technical patent landscape analysis with commercial implications and competitive significance."
    ),
}

# Global state for loaded skill file path
# Track which skill file is currently loaded
_CURRENT_LOADED_SKILL_FILE: str = ""

# Thread-safe skill prompt cache (lazy-loaded at first use)
_SKILL_PROMPT_CACHE: dict[str, str] = {}  # Cache for skill prompt

# Use unified UIConstants for all UI styling
UI = UIConstants()

# UI styling constants (backward compatibility aliases)
DEFAULT_PROMPT_SECTION_VISIBLE = CONFIG.PROMPT_SECTION_VISIBLE_DEFAULT

# Resolve icon path
_base_path = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
APP_ICON_PATH = _base_path / "G.ico"


# ============================================================================
# Input Validation Layer for GUI Handlers (migrated from GPR_PDF_EXT.py)
# ============================================================================

class InputValidator:
    """Centralized input validation for GUI to prevent silent failures."""

    @staticmethod
    def validate_directory(path_str: str, label: str = "Directory", allow_empty: bool = False) -> tuple[bool, str]:
        """Validate that a directory path exists and is readable."""
        if not path_str:
            if allow_empty:
                return True, ""
            return False, f"{label} path cannot be empty"

        try:
            path = Path(path_str).expanduser().resolve()
            if not path.exists():
                return False, f"{label} not found: {path}"
            if not path.is_dir():
                return False, f"{label} is not a directory: {path}"
            if not os.access(path, os.R_OK):
                return False, f"{label} is not readable: {path}"
            return True, ""
        except Exception as e:
            return False, f"Error validating {label}: {e}"

    @staticmethod
    def validate_integer(value_str: str, field_name: str, min_value: int | None = None, max_value: int | None = None) -> tuple[bool, str, int | None]:
        """Validate and parse integer input."""
        stripped = (value_str or "").strip()
        if not stripped:
            return False, f"{field_name} cannot be empty", None

        try:
            value = int(stripped)
        except ValueError:
            return False, f"{field_name} must be an integer (got: {value_str})", None

        if min_value is not None and value < min_value:
            return False, f"{field_name} must be >= {min_value} (got: {value})", None

        if max_value is not None and value > max_value:
            return False, f"{field_name} must be <= {max_value} (got: {value})", None

        return True, "", value

    @staticmethod
    def validate_multiple_directories(paths_text: str) -> tuple[bool, str, list[Path]]:
        """Validate comma/newline-separated directory paths OR single PDF file.
        
        Returns (is_valid, error_message, list_of_paths)
        """
        paths_text = (paths_text or "").strip()
        if not paths_text:
            return False, "PDF path cannot be empty", []
        
        # Check if it's a single PDF file
        single_path = Path(paths_text.strip())
        try:
            single_path = single_path.expanduser().resolve()
            if single_path.is_file() and single_path.suffix.lower() == ".pdf":
                if not os.access(single_path, os.R_OK):
                    return False, f"PDF file is not readable: {single_path}", []
                return True, "", [single_path]
        except (OSError, ValueError):
            pass
        
        # Try as directory paths (original behavior)
        return validate_dirs(paths_text)

    @staticmethod
    def validate_json_file(path_str: str, label: str = "JSON File") -> tuple[bool, str]:
        """Validate that a JSON file exists and is readable."""
        if not path_str:
            return False, f"{label} path cannot be empty"

        try:
            path = Path(path_str).expanduser().resolve()
            if not path.exists():
                return False, f"{label} not found: {path}"
            if not path.is_file():
                return False, f"{label} is not a file: {path}"
            if path.suffix.lower() != ".json":
                return False, f"{label} must be a .json file (got: {path.suffix})"
            if not os.access(path, os.R_OK):
                return False, f"{label} is not readable: {path}"
            return True, ""
        except Exception as e:
            return False, f"Error validating {label}: {e}"


# ============================================================================
# API Key Resolution (GPR_PDF_EXT.py style with multiple sources)
# ============================================================================

def get_api_keys(cli_key: str = "", allow_prompt: bool = False) -> list[str]:
    return api_keys(cli_key=cli_key, allow_prompt=allow_prompt)


# ============================================================================
# Prompt Skills Handling
# ============================================================================

def normalize_output_language_label(label: str) -> str:
    """Normalize output language labels to canonical en/zh values."""
    return norm_lang(label, default="en")


def normalize_image_input_resolution_label(label: str) -> str:
    """Normalize image input resolution labels to LOW/MEDIUM/HIGH."""
    return norm_img_res(
        label,
        allowed_choices=CONFIG.IMAGE_INPUT_RESOLUTION_CHOICES,
        default=CONFIG.DEFAULT_IMAGE_INPUT_RESOLUTION,
    )


FALLBACK_CHUNK_CHARS = 80_000
FAILURE_TOKEN_LIMIT = "token_limit"
FAILURE_UPLOAD_FAILED = "upload_failed"
FAILURE_FALLBACK_FAILED = "fallback_failed"
FAILURE_KEY_ROTATED = "key_rotated"
FAILURE_UPLOAD_FILE_INVALID = "upload_file_invalid"
FAILURE_UPLOAD_AUTH = "upload_auth"
FAILURE_UPLOAD_NETWORK = "upload_network"
FAILURE_UPLOAD_UNKNOWN = "upload_unknown"


def classify_upload_error(error_text: str) -> str:
    """Classify upload failures to decide retry, rotation, or fallback behavior."""
    text = (error_text or "").lower()

    if any(marker in text for marker in (
        "not found",
        "no such file",
        "is not readable",
        "cannot read",
        "invalid pdf",
        "bad pdf",
        "pdf header",
        "corrupt",
    )):
        return FAILURE_UPLOAD_FILE_INVALID

    if any(marker in text for marker in (
        "unauthorized",
        "permission denied",
        "forbidden",
        "invalid api key",
        "api key not valid",
        "invalid authentication",
        "authentication failed",
        "401",
        "403",
        "quota",
        "resource_exhausted",
        "429",
        "quota_limit",
    )):
        return FAILURE_UPLOAD_AUTH

    if any(marker in text for marker in (
        "timeout",
        "timed out",
        "connection",
        "network",
        "temporarily unavailable",
        "unavailable",
        "503",
        "502",
        "500",
        "server error",
    )):
        return FAILURE_UPLOAD_NETWORK

    return FAILURE_UPLOAD_UNKNOWN


def is_upload_fallback_candidate(error_reason: str) -> bool:
    """Return True when text-extraction fallback can reasonably replace upload."""
    return error_reason in {FAILURE_UPLOAD_NETWORK, FAILURE_UPLOAD_UNKNOWN}


def retry_wait_scale_for_pdf(pdf_path: Path) -> float:
    """Scale retry waits for larger PDFs that are more likely to hit service timeouts."""
    try:
        size_mb = pdf_path.stat().st_size / (1024 * 1024)
    except OSError:
        return 1.0

    if size_mb >= 80:
        return 2.5
    if size_mb >= 50:
        return 2.0
    if size_mb >= 20:
        return 1.5
    return 1.0


def is_token_limit_error(error_text: str) -> bool:
    """Return True when an API error indicates input token limit overflow."""
    lowered = (error_text or "").lower()
    keywords = (
        "input token count exceeds",
        "maximum number of tokens",
        "too_many_tokens",
        "token limit",
    )
    return any(keyword in lowered for keyword in keywords)


def validate_pdf_for_analysis(pdf_path: Path) -> None:
    """Raise FileError early when the PDF cannot be safely processed."""
    if not pdf_path.exists():
        raise FileError(f"PDF not found: {pdf_path}")
    if not pdf_path.is_file():
        raise FileError(f"PDF path is not a file: {pdf_path}")
    if not os.access(pdf_path, os.R_OK):
        raise FileError(f"PDF is not readable: {pdf_path}")

    try:
        with pdf_path.open("rb") as handle:
            header = handle.read(4)
        if header != b"%PDF":
            raise FileError(f"Invalid PDF header: {pdf_path}")
    except FileError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise FileError(f"Failed to validate PDF file: {exc}") from exc


def cleanup_uploaded_files_for_keys(api_key_list: list[str], log: Callable[[str], None]) -> None:
    """Delete all Gemini uploaded files for each provided API key (manual ops action)."""
    unique_keys = []
    for api_key in api_key_list:
        api_key = (api_key or "").strip()
        if api_key and api_key not in unique_keys:
            unique_keys.append(api_key)

    deleted_total = 0
    for key_index, api_key in enumerate(unique_keys, start=1):
        try:
            client = genai.Client(api_key=api_key)
            files = list(client.files.list())
        except Exception as exc:  # noqa: BLE001
            log(f"  Cleanup warning: failed to list uploaded files for key {key_index}/{len(unique_keys)}: {exc}")
            continue

        if not files:
            continue

        for file_obj in files:
            file_name = getattr(file_obj, "name", "")
            if not file_name:
                continue
            try:
                client.files.delete(name=file_name)
                deleted_total += 1
            except Exception as exc:  # noqa: BLE001
                log(f"  Cleanup warning: failed to delete uploaded file {file_name}: {exc}")

    log(f"Gemini Files cleanup complete. Deleted {deleted_total} uploaded file(s).")


def cleanup_uploaded_files_for_created_map(
        created_file_names_by_key: dict[str, set[str]],
        log: Callable[[str], None],
) -> None:
    """Delete only files created during the current run."""
    deleted_total = 0
    for api_key, file_names in created_file_names_by_key.items():
        if not api_key or not file_names:
            continue
        try:
            client = genai.Client(api_key=api_key)
        except Exception as exc:  # noqa: BLE001
            log(f"  Cleanup warning: failed to initialize client for run-scoped cleanup: {exc}")
            continue

        for file_name in list(file_names):
            try:
                client.files.delete(name=file_name)
                deleted_total += 1
            except Exception as exc:  # noqa: BLE001
                log(f"  Cleanup warning: failed to delete run-scoped file {file_name}: {exc}")

    log(f"Run-scoped Gemini Files cleanup complete. Deleted {deleted_total} uploaded file(s).")


def build_text_fallback_chunks(pdf_path: Path, chunk_chars: int = FALLBACK_CHUNK_CHARS) -> list[tuple[str, str]]:
    """Extract PDF text and return front/middle/back chunks for fallback analysis."""
    try:
        from pypdf import PdfReader  # Imported lazily to keep startup lightweight.
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"pypdf is required for token-limit fallback: {exc}") from exc

    reader = PdfReader(str(pdf_path))
    text_parts: list[str] = []
    for page in reader.pages:
        try:
            text_parts.append(page.extract_text() or "")
        except Exception:  # noqa: BLE001
            continue

    full_text = "\n".join(text_parts).strip()
    if not full_text:
        raise RuntimeError("No extractable text found in PDF for token-limit fallback.")

    length = len(full_text)
    front = full_text[:chunk_chars]
    middle_start = max(0, (length // 2) - (chunk_chars // 2))
    middle = full_text[middle_start: middle_start + chunk_chars]
    back = full_text[-chunk_chars:]

    ordered = [
        ("front", front),
        ("middle", middle),
        ("back", back),
    ]
    unique_chunks: list[tuple[str, str]] = []
    seen_payloads: set[str] = set()
    for label, chunk in ordered:
        normalized = (chunk or "").strip()
        if not normalized or normalized in seen_payloads:
            continue
        seen_payloads.add(normalized)
        unique_chunks.append((label, normalized))

    return unique_chunks


def default_pdf_dir() -> Path:
    return (Path.cwd() / DEFAULT_INPUT_DIR_NAME).resolve()


def default_output_dir() -> Path:
    return resolve_subdir(DEFAULT_INPUT_DIR_NAME, DEFAULT_OUTPUT_DIR_NAME)


def default_image_output_dir() -> Path:
    """Cache path computation for image output directory."""
    return resolve_subdir(DEFAULT_INPUT_DIR_NAME, CONFIG.IMAGE_OUTPUT_DIR)


def default_todo_dir() -> Path:
    return resolve_subdir(DEFAULT_INPUT_DIR_NAME, CONFIG.TODO_DIR)


def build_analysis_output_name(pdf_path: Path) -> str:
    """Build a stable output filename that stays unique across source folders."""
    resolved = pdf_path.resolve()
    path_key = str(resolved).replace("\\", "/").lower()
    suffix = hashlib.md5(path_key.encode("utf-8")).hexdigest()[:8]
    return f"{resolved.stem}_{suffix}_analysis.md"


def report_csv_fieldnames() -> list[str]:
    """Canonical CSV schema shared with EXT app run report."""
    return [
        "file_name",
        "pdf_path",
        "status",
        "reason",
        "score",
        "topic_tags",
        "summary",
        "key_points",
        "important_numbers",
        "action_items",
        "output_path",
        "error",
    ]


def _extract_markdown_field(markdown_text: str, field_name: str) -> str:
    pattern = rf"(?im)^\*\*{re.escape(field_name)}:\*\*\s*(.+)$"
    match = re.search(pattern, markdown_text)
    return (match.group(1).strip() if match else "")


def extract_summary_metadata(markdown_text: str) -> tuple[str, str, str, str, str, str]:
    """Extract core summary fields from markdown output for CSV report rows."""
    score = _extract_markdown_field(markdown_text, "Score")
    topic_tags = _extract_markdown_field(markdown_text, "Topic Tags")
    summary = _extract_markdown_field(markdown_text, "Summary")
    key_points = _extract_markdown_field(markdown_text, "Key Points")
    important_numbers = _extract_markdown_field(
        markdown_text, "Important Numbers")
    action_items = _extract_markdown_field(markdown_text, "Action Items")
    return score, topic_tags, summary, key_points, important_numbers, action_items


def build_report_row(result: "AnalysisResult") -> dict:
    """Build one canonical report row from an analysis result."""
    score = ""
    topic_tags = ""
    summary = ""
    key_points = ""
    important_numbers = ""
    action_items = ""
    reason = ""
    parse_error = ""

    if result.status == "ok" and result.output_path:
        try:
            content = Path(result.output_path).read_text(
                encoding="utf-8", errors="ignore")
            score, topic_tags, summary, key_points, important_numbers, action_items = extract_summary_metadata(
                content)
        except Exception as exc:
            reason = "report_parse_error"
            parse_error = f"metadata parse failed: {exc}"
    elif result.status == "skipped":
        reason = "skipped"
    elif result.status == "stopped":
        reason = "stopped"
    elif result.status == "failed":
        reason = result.failure_reason or "failed"

    return {
        "file_name": result.file_name,
        "pdf_path": result.file_path,
        "status": result.status,
        "reason": reason,
        "score": score,
        "topic_tags": topic_tags,
        "summary": summary,
        "key_points": key_points,
        "important_numbers": important_numbers,
        "action_items": action_items,
        "output_path": result.output_path,
        "error": result.error or parse_error,
    }


def write_csv_report(output_dir: Path, rows: list[dict]) -> Path:
    """Write unified run CSV report aligned with EXT schema."""
    report_path = output_dir / \
        f"gpr_report_{time.strftime('%Y%m%d_%H%M%S')}.csv"
    with report_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=report_csv_fieldnames())
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row.get(key, "")
                            for key in report_csv_fieldnames()})
    return report_path


def find_pdf_files(root: Path, recursive: bool = True) -> list[Path]:
    """Find all readable PDF files in a directory with md5-based deduplication."""
    return find_pdfs(root=root, recursive=recursive, dedupe_by_md5=True)


def load_paper_analysis_prompt(force_reload: bool = False) -> str:
    """Load skill prompt from paper-analysis-skill.md when available.

    Returns empty text when the skill file is missing or unreadable.
    Uses lazy-loaded cache to avoid repeated file I/O.
    """
    # Check cache first unless a refresh was requested.
    if not force_reload and "skill_prompt" in _SKILL_PROMPT_CACHE:
        return _SKILL_PROMPT_CACHE["skill_prompt"]

    candidate_paths = (
        Path.cwd() / PAPER_ANALYSIS_SKILL_FILE,
        Path(__file__).resolve().parent / PAPER_ANALYSIS_SKILL_FILE,
    )
    for skill_path in candidate_paths:
        if not skill_path.is_file():
            continue
        content = read_skill_md(skill_path)
        if not content:
            continue
        _SKILL_PROMPT_CACHE["skill_prompt"] = content
        return content

    # Cache empty result to avoid repeated file checks
    _SKILL_PROMPT_CACHE["skill_prompt"] = ""
    return ""


def build_default_prompt(
        output_language_label: str,
        use_skill_context: bool,
        force_reload: bool = False,
) -> str:
    """Build default prompt shown in UI and used as skill baseline.

    Uses caching to avoid rebuilding the same prompt combinations repeatedly,
    reducing CPU overhead. Caches only after building to keep fresh skill content.
    """
    language_key = normalize_output_language_label(output_language_label)

    # Check cache first (unless user has custom skill content or a refresh was requested)
    if not force_reload and _skill_manager.source is None:  # Only cache if using default/no skill
        cached = _prompt_cache.get(language_key, use_skill_context)
        if cached is not None:
            return cached

    # Build the prompt stack
    parts: list[str] = []
    if DEFAULT_PROMPT_PREFIX:
        parts.append(DEFAULT_PROMPT_PREFIX)

    parts.append(ANTI_HALLUCINATION_INSTRUCTIONS)
    parts.append(MODEL_OUTPUT_SCHEMA)

    # Add optional skill context (clean, no language suffix)
    if use_skill_context:
        skill_prompt = _skill_manager.get_skill(force_reload=force_reload)
        if skill_prompt:
            parts.append("# Skill Context\n" + skill_prompt)

    # Add language-specific suffix
    lang_suffix = LANGUAGE_PROMPT_SUFFIX_BY_LABEL.get(
        language_key,
        LANGUAGE_PROMPT_SUFFIX_BY_LABEL["en"],
    )
    if lang_suffix:
        parts.append(lang_suffix)

    result = "\n\n".join(parts).strip()

    # Cache result if no custom skill
    if not force_reload and _skill_manager.source is None:
        _prompt_cache.set(language_key, use_skill_context, result)

    return result


def compose_prompt_with_skill(
        user_prompt: str,
        use_skill_context: bool = True,
        output_language_label: str = "en",
) -> str:
    """Compose final prompt as: skill baseline + user input prompt.

    If user prompt already contains the skill content, keep user prompt unchanged
    to avoid duplicated instructions.
    """
    user_prompt = (user_prompt or "").strip()
    skill_prompt = build_default_prompt(
        output_language_label, use_skill_context=use_skill_context)

    if not use_skill_context:
        return user_prompt or skill_prompt

    if not user_prompt:
        return skill_prompt
    if not skill_prompt:
        return user_prompt

    # Deduplicate when user prompt already includes the full skill content
    if skill_prompt in user_prompt:
        return user_prompt

    return (
        "# Skill Context\n"
        f"{skill_prompt}\n\n"
        "# User Additional Prompt\n"
        f"{user_prompt}"
    )


# ============================================================================
# Data Models
# ============================================================================

@dataclass
class AnalysisResult:
    """Result of PDF analysis."""

    file_name: str
    file_path: str
    status: str  # "ok", "failed", "skipped"
    output_path: str = ""
    error: str = ""
    failure_reason: str = ""
    analysis_time_seconds: float = 0.0
    input_bytes: int = 0


@dataclass
class ProcessingStats:
    """Batch processing statistics."""

    total_files: int = 0
    successful: int = 0
    failed: int = 0
    total_chars: int = 0
    total_time_seconds: float = 0.0


@dataclass
class ProgressUpdate:
    """Progress update for thread-safe GUI updates."""

    percent: float  # 0.0 to 100.0
    text: str       # "45%" format for label display
    count: str      # "45/100" format for counter display


# ============================================================================
# Utility Functions
# ============================================================================

# PDF text extraction is handled via Gemini API file upload.
# Deprecated: extract_pdf_text() - Use Gemini Files API instead for better compatibility


# ============================================================================
# Configuration Manager
# ============================================================================

ConfigManager = CoreCfg


# ============================================================================
# GUI Application
# ============================================================================

class GeminiPdfAnalyzerGui:
    """Main GUI application for PDF analysis with Gemini."""

    def __init__(self) -> None:
        self._enable_dpi_awareness()
        self.root = tk.Tk()
        self._apply_app_icon()
        self.root.title(UI.WINDOW_TITLE)
        self.root.geometry(UI.WINDOW_GEOMETRY)
        self.root.minsize(UI.WINDOW_MIN_WIDTH, UI.WINDOW_MIN_HEIGHT)
        self._apply_window_scaling()

        # Use unified font constants
        self.font_ui = UI.FONTS['ui']
        self.font_title = UI.FONTS['title']
        self.font_mono = UI.FONTS['mono']
        self.font_input = UI.FONTS['input']

        # State management
        self.log_queue: queue.Queue[str] = queue.Queue()
        self.progress_queue: queue.Queue[ProgressUpdate] = queue.Queue()
        self.log_update_event = threading.Event()  # Event for UI responsiveness optimization
        self.worker: threading.Thread | None = None
        self.test_worker: threading.Thread | None = None
        self.stop_event = threading.Event()

        # Variables
        self.api_key_var = tk.StringVar()
        self.dir_var = tk.StringVar(value=str(default_pdf_dir()))
        self.output_path_var = tk.StringVar(value=str(default_output_dir()))
        self.model_var = tk.StringVar(value=CONFIG.DEFAULT_MODEL)
        self.max_retries_var = tk.StringVar(
            value=str(CONFIG.MAX_RETRIES_DEFAULT))
        self.file_delay_var = tk.StringVar(
            value=str(CONFIG.FILE_DELAY_SECONDS_DEFAULT))
        self.parallel_workers_var = tk.StringVar(
            value=str(CONFIG.PARALLEL_WORKERS_DEFAULT))
        self.output_language_var = tk.StringVar(
            value=normalize_output_language_label(CONFIG.DEFAULT_LANGUAGE))
        self.output_language_toggle_text_var = tk.StringVar(
            value=self._get_language_button_text())
        self.image_output_path_var = tk.StringVar(
            value=str(default_image_output_dir()))
        self.todo_path_var = tk.StringVar(value=str(default_todo_dir()))
        self.image_input_resolution_var = tk.StringVar(
            value=CONFIG.DEFAULT_IMAGE_INPUT_RESOLUTION)

        # Checkboxes
        self.use_skill_context_var = tk.BooleanVar(
            value=CONFIG.USE_SKILL_CONTEXT_DEFAULT)
        self.recursive_var = tk.BooleanVar(value=CONFIG.RECURSIVE_DEFAULT)
        self.overwrite_var = tk.BooleanVar(value=CONFIG.OVERWRITE_DEFAULT)
        self.enable_resume_var = tk.BooleanVar(
            value=CONFIG.ENABLE_RESUME_DEFAULT)
        self.export_pdf_images_var = tk.BooleanVar(
            value=CONFIG.EXPORT_PDF_IMAGES_DEFAULT)
        self.dry_run_var = tk.BooleanVar(value=CONFIG.DRY_RUN_DEFAULT)
        self.max_pdf_size_var = tk.StringVar(value=str(CONFIG.MAX_PDF_SIZE_MB))

        # Skill management state
        # Track if preset disabled skill checkbox
        self.skill_context_disabled_by_preset = False
        self.current_skill_file_path = ""  # Track currently loaded skill file path
        self.current_loaded_preset_name = ""  # Track currently loaded preset name
        # Reference to skill checkbox for enable/disable
        self.use_skill_context_checkbox: ttk.Checkbutton | None = None

        # Prompt section variables
        self.prompt_visible_var = tk.BooleanVar(
            value=True)  # Show prompt by default
        self.prompt_text_var = tk.StringVar(value=build_default_prompt(
            CONFIG.DEFAULT_LANGUAGE, CONFIG.USE_SKILL_CONTEXT_DEFAULT))
        self.prompt_frame: ttk.Frame | None = None
        self.prompt_text: scrolledtext.ScrolledText | None = None
        self.prompt_toggle_btn: ttk.Button | None = None

        self.progress_var = tk.DoubleVar(value=0.0)
        self.progress_percent_var = tk.StringVar(value="0%")
        self.progress_count_var = tk.StringVar(value="0/0")

        # UI components
        self.run_btn: ttk.Button | None = None
        self.stop_btn: ttk.Button | None = None
        self.test_api_btn: ttk.Button | None = None
        self.cleanup_remote_btn: ttk.Button | None = None
        self.lang_toggle_btn: ttk.Button | None = None
        self.log_text: scrolledtext.ScrolledText | None = None
        self.progress_bar: ttk.Progressbar | None = None

        # Trace flag for optimization
        self._updating_prompt = False

        self._apply_styles()
        self._build_ui()
        self._update_language_button_styles()
        self._set_buttons_state(running=False)

        # Setup variable trace callbacks for prompt auto-refresh
        self.output_language_var.trace(
            "w", lambda *args: self._on_output_language_var_changed())
        self.use_skill_context_var.trace(
            "w", lambda *args: self._on_skill_context_toggle())

        self.root.after(UI.QUEUE_POLL_MS, self._drain_logs)

    def _enable_dpi_awareness(self) -> None:
        if os.name != "nt":
            return
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass

    def _apply_app_icon(self) -> None:
        try:
            if APP_ICON_PATH.exists():
                self.root.iconbitmap(default=str(APP_ICON_PATH))
        except Exception:
            pass

    def _apply_window_scaling(self) -> None:
        try:
            dpi = self.root.winfo_fpixels("1i")
            scale = max(
                1.0, min(dpi / UI.STANDARD_SCREEN_DPI, UI.UI_SCALING_MAX))
            self.root.tk.call("tk", "scaling", scale)
        except Exception:
            pass

    def _apply_styles(self) -> None:
        """Batch-apply all UI styles for better performance."""
        # Get colors from UIConstants
        c = UI.COLORS
        p = UI.PADDING

        self.root.configure(bg=c['app_bg'])
        style = ttk.Style(self.root)

        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        # Batch configure frame styles
        frame_configs = {
            "App.TFrame": {"background": c['app_bg']},
            "Card.TFrame": {"background": c['card_bg']},
            "App.TLabelframe": {"background": c['app_bg'], "borderwidth": UI.BORDER_WIDTH},
        }
        for name, config in frame_configs.items():
            style.configure(name, **config)

        # Batch configure label styles
        label_configs = {
            "App.TLabelframe.Label": {"background": c['app_bg'], "foreground": c['title'], "font": self.font_ui},
            "App.TLabel": {"background": c['app_bg'], "foreground": c['text'], "font": self.font_ui},
            "Title.TLabel": {"background": c['app_bg'], "foreground": c['title'], "font": self.font_title},
            "Hint.TLabel": {"background": c['app_bg'], "foreground": c['hint'], "font": self.font_ui},
            "CardTitle.TLabel": {"background": c['card_bg'], "foreground": c['title'], "font": self.font_ui},
            "CardHint.TLabel": {"background": c['card_bg'], "foreground": c['hint'], "font": self.font_ui},
        }
        for name, config in label_configs.items():
            style.configure(name, **config)

        # Entry/Combobox styles
        style.configure("TEntry", padding=p['entry'], font=self.font_input)
        style.configure(
            "TCombobox", padding=p['combobox'], font=self.font_input)
        self.root.option_add("*TCombobox*Listbox.font", self.font_input)

        # Button styles
        style.configure("Accent.TButton", font=self.font_ui,
                        padding=UI.BUTTON_PADDING, foreground="#ffffff", background=c['accent'])
        style.map("Accent.TButton", background=[
                  ("active", c['accent_active']), ("disabled", c['accent_disabled'])])

        style.configure("PostRun.TButton", font=self.font_ui,
                        padding=UI.BUTTON_PADDING, foreground="#0f172a", background=c['success'])
        style.map("PostRun.TButton", background=[
                  ("active", c['success']), ("disabled", "#dbeafe")])

        # Progress bar style
        style.configure("Blue.Horizontal.TProgressbar", troughcolor="#dbeafe",
                        background=c['progress_blue'], lightcolor=c['progress_blue'], darkcolor=c['progress_blue'], bordercolor="#93c5fd")

    def _build_ui(self) -> None:
        main = ttk.Frame(
            self.root, padding=UI.PADDING['main'], style="App.TFrame")
        main.pack(fill="both", expand=True)

        main.columnconfigure(1, weight=1)
        # Log row expands to fill remaining space
        main.rowconfigure(7, weight=1)

        # Title and description
        ttk.Label(main, text="Gemini PDF Analyzer", style="Title.TLabel").grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, UI.PADDING['button_y'])
        )
        ttk.Label(main, text="PDF via Gemini file loader. Choose API key, PDF folder, model, and custom prompt if needed.", style="Hint.TLabel").grid(
            row=1, column=0, columnspan=2, sticky="w", pady=(0, 10)
        )

        # Input card
        self._build_input_card(main)

        # Prompt card (collapsible) - moved before action bar
        self._build_prompt_card(main)

        # Action bar with control buttons
        self._build_action_bar(main)

        # Progress and log
        self._build_progress_and_log(main)

    def _build_input_card(self, main: ttk.Frame) -> None:
        """Build input configuration card with all PDF analysis parameters."""
        p = UI.PADDING
        card = ttk.Frame(main, padding=p['card'], style="Card.TFrame")
        card.grid(row=2, column=0, columnspan=2,
                  sticky="ew", pady=(0, p['row']))
        card.columnconfigure(1, weight=1)

        # Row 0: API Key
        ttk.Label(card, text="Gemini API Key", style="CardTitle.TLabel").grid(
            row=0, column=0, sticky="w", pady=p['row'])
        ttk.Entry(card, textvariable=self.api_key_var,
                  show="*").grid(row=0, column=1, sticky="ew", pady=p['row'])

        # Row 1: PDF Directories
        ttk.Label(card, text="PDF Directories", style="CardTitle.TLabel").grid(
            row=1, column=0, sticky="w", pady=p['row'])
        dir_frame = ttk.Frame(card, style="Card.TFrame")
        dir_frame.grid(row=1, column=1, sticky="ew", pady=p['row'])
        dir_frame.columnconfigure(0, weight=1)
        ttk.Entry(dir_frame, textvariable=self.dir_var).grid(
            row=0, column=0, sticky="ew")
        ttk.Button(dir_frame, text="Browse", command=self._choose_directory).grid(
            row=0, column=1, padx=(p['button_x'], 0))

        # Row 2: Model
        ttk.Label(card, text="Model", style="CardTitle.TLabel").grid(
            row=2, column=0, sticky="w", pady=p['row'])
        ttk.Combobox(card, textvariable=self.model_var, values=MODEL_CHOICES).grid(
            row=2, column=1, sticky="ew", pady=p['row'])

        # Row 3: Parameters
        ttk.Label(card, text="Parameters", style="CardTitle.TLabel").grid(
            row=3, column=0, sticky="w", pady=p['row'])
        param_row = ttk.Frame(card, style="Card.TFrame")
        param_row.grid(row=3, column=1, sticky="ew", pady=p['row'])

        ttk.Label(param_row, text="Retries",
                  style="CardHint.TLabel").pack(side="left")
        ttk.Entry(param_row, textvariable=self.max_retries_var,
                  width=4).pack(side="left", padx=(p['button_x'], 14))

        ttk.Label(param_row, text="Delay",
                  style="CardHint.TLabel").pack(side="left")
        ttk.Entry(param_row, textvariable=self.file_delay_var, width=4).pack(
            side="left", padx=(p['button_x'], 14))

        ttk.Label(param_row, text="Workers",
                  style="CardHint.TLabel").pack(side="left")
        ttk.Entry(param_row, textvariable=self.parallel_workers_var,
                  width=4).pack(side="left", padx=(p['button_x'], 14))

        ttk.Label(param_row, text="Limit (MB)",
                  style="CardHint.TLabel").pack(side="left")
        ttk.Entry(param_row, textvariable=self.max_pdf_size_var,
                  width=5).pack(side="left", padx=(p['button_x'], 14))

        ttk.Label(param_row, text="Quality",
                  style="CardHint.TLabel").pack(side="left")
        ttk.Combobox(param_row, textvariable=self.image_input_resolution_var, values=CONFIG.IMAGE_INPUT_RESOLUTION_CHOICES,
                     state="readonly", width=8).pack(side="left", padx=(p['button_x'], 14))

        ttk.Label(param_row, text="Lang", style="CardHint.TLabel").pack(
            side="left", padx=(14, 0))
        self.lang_toggle_btn = ttk.Button(
            param_row, textvariable=self.output_language_toggle_text_var, command=self._toggle_output_language, width=4)
        self.lang_toggle_btn.pack(side="left", padx=(p['button_x'], 0))

        # Row 4: Output Path
        ttk.Label(card, text="Output Path", style="CardTitle.TLabel").grid(
            row=4, column=0, sticky="w", pady=p['row'])
        out_frame = ttk.Frame(card, style="Card.TFrame")
        out_frame.grid(row=4, column=1, sticky="ew", pady=p['row'])
        out_frame.columnconfigure(0, weight=1)
        ttk.Entry(out_frame, textvariable=self.output_path_var).grid(
            row=0, column=0, sticky="ew")
        ttk.Button(out_frame, text="Browse", command=lambda: self._choose_directory(
            self.output_path_var, "Output")).grid(row=0, column=1, padx=(p['button_x'], 0))

        # Row 5: Image Output Path
        ttk.Label(card, text="Image Output Path", style="CardTitle.TLabel").grid(
            row=5, column=0, sticky="w", pady=p['row'])
        img_frame = ttk.Frame(card, style="Card.TFrame")
        img_frame.grid(row=5, column=1, sticky="ew", pady=p['row'])
        img_frame.columnconfigure(0, weight=1)
        ttk.Entry(img_frame, textvariable=self.image_output_path_var).grid(
            row=0, column=0, sticky="ew")
        ttk.Button(img_frame, text="Browse", command=lambda: self._choose_directory(
            self.image_output_path_var, "Image Output")).grid(row=0, column=1, padx=(p['button_x'], 0))

        # Row 6: Todo Path
        ttk.Label(card, text="Todo Path", style="CardTitle.TLabel").grid(
            row=6, column=0, sticky="w", pady=p['row'])
        todo_frame = ttk.Frame(card, style="Card.TFrame")
        todo_frame.grid(row=6, column=1, sticky="ew", pady=p['row'])
        todo_frame.columnconfigure(0, weight=1)
        ttk.Entry(todo_frame, textvariable=self.todo_path_var).grid(
            row=0, column=0, sticky="ew")
        ttk.Button(todo_frame, text="Browse", command=lambda: self._choose_directory(
            self.todo_path_var, "Todo")).grid(row=0, column=1, padx=(p['button_x'], 0))

        # Row 7: Options checkboxes
        option_row = ttk.Frame(card, style="Card.TFrame")
        option_row.grid(row=7, column=0, columnspan=2,
                        sticky="w", pady=p['row'])
        ttk.Checkbutton(option_row, text="Overwrite existing outputs",
                        variable=self.overwrite_var).pack(side="left", padx=(0, 16))
        ttk.Checkbutton(option_row, text="Traverse all subfolders for PDFs",
                        variable=self.recursive_var).pack(side="left", padx=(0, 16))
        ttk.Checkbutton(option_row, text="Enable Resume",
                        variable=self.enable_resume_var).pack(side="left", padx=(0, 16))
        ttk.Checkbutton(option_row, text="Dry Run (scan only)",
                        variable=self.dry_run_var).pack(side="left", padx=(0, 16))
        # Store reference to skill checkbox for enable/disable control
        self.use_skill_context_checkbox = ttk.Checkbutton(
            option_row, text=UI.USE_SKILL_CONTEXT_TEXT, variable=self.use_skill_context_var)
        self.use_skill_context_checkbox.pack(side="left", padx=(0, 16))
        ttk.Checkbutton(option_row, text=UI.EXPORT_PDF_IMAGES_TEXT,
                        variable=self.export_pdf_images_var).pack(side="left", padx=0)

    def _build_prompt_card(self, main: ttk.Frame) -> None:
        """Build collapsible Prompt card for custom analysis prompts with preset buttons."""
        p = UI.PADDING
        # Prompt container frame
        self.prompt_frame = ttk.LabelFrame(
            main, text=UI.PROMPT_SECTION_HINT, style="App.TLabelframe")
        self.prompt_frame.grid(row=3, column=0, columnspan=2,
                               sticky="ew", pady=(0, p['row']))
        self.prompt_frame.columnconfigure(1, weight=1)

        # Header frame with control buttons
        header_frame = ttk.Frame(self.prompt_frame, style="App.TFrame")
        header_frame.grid(row=0, column=0, columnspan=2,
                          sticky="ew", padx=2, pady=2)
        header_frame.columnconfigure(1, weight=1)

        # Left side control buttons
        control_frame = ttk.Frame(header_frame, style="App.TFrame")
        control_frame.pack(side="left", padx=0)

        self.prompt_toggle_btn = ttk.Button(
            control_frame,
            text=f"{UI.PROMPT_HIDE_BUTTON_TEXT} {UI.PROMPT_HEADER_TITLE}",
            command=self._toggle_prompt_visibility
        )
        self.prompt_toggle_btn.pack(side="left", padx=(0, 5), pady=0)

        ttk.Button(
            control_frame,
            text=UI.PROMPT_RESET_BUTTON_TEXT,
            command=self._reset_prompt
        ).pack(side="left", padx=(0, 5))

        ttk.Button(
            control_frame,
            text="Refresh",
            command=lambda: self._refresh_prompt_content(log_update=True)
        ).pack(side="left", padx=(0, 5))

        ttk.Button(
            control_frame,
            text="Clear",
            command=self._clear_prompt
        ).pack(side="left", padx=0)

        # Preset prompts and Load Skill button row
        preset_frame = ttk.Frame(header_frame, style="App.TFrame")
        preset_frame.pack(side="right", padx=0)
        ttk.Label(preset_frame, text="Presets:", style="CardHint.TLabel").pack(
            side="left", padx=(0, 5))

        # Preset prompt buttons
        for preset_name in PRESET_PROMPTS.keys():
            ttk.Button(
                preset_frame,
                text=preset_name,
                command=lambda pn=preset_name: self._load_preset_prompt(pn),
                width=15
            ).pack(side="left", padx=(0, 3))

        # Load Skill button (replaces General Purpose preset)
        ttk.Button(
            preset_frame,
            text="Load Skill",
            command=self._load_skill_file,
            width=12
        ).pack(side="left", padx=(0, 0))

        # Prompt text editor
        c = UI.COLORS
        self.prompt_text = scrolledtext.ScrolledText(
            self.prompt_frame,
            width=80,
            height=UI.PROMPT_HEIGHT,
            bg=c['prompt_bg'],
            fg=c['prompt_text'],
            font=self.font_mono,
            wrap="word"
        )
        self.prompt_text.grid(row=1, column=0, columnspan=2,
                              sticky="ew", padx=2, pady=2)

        self.prompt_frame.columnconfigure(0, weight=1)
        self.prompt_frame.rowconfigure(1, weight=0)

        # Initialize with default prompt and set visibility state
        self.prompt_text.insert("1.0", self.prompt_text_var.get())
        self._update_prompt_visibility()

    def _toggle_prompt_visibility(self) -> None:
        """Toggle Prompt section visibility."""
        self.prompt_visible_var.set(not self.prompt_visible_var.get())
        self._update_prompt_visibility()

    def _update_prompt_visibility(self) -> None:
        """Update Prompt section display based on visibility state."""
        if self.prompt_frame is None or self.prompt_toggle_btn is None:
            return

        if self.prompt_visible_var.get():
            self.prompt_text.grid()
            self.prompt_toggle_btn.configure(
                text=f"{UI.PROMPT_HIDE_BUTTON_TEXT} {UI.PROMPT_HEADER_TITLE}")
        else:
            self.prompt_text.grid_remove()
            self.prompt_toggle_btn.configure(
                text=f"{UI.PROMPT_SHOW_BUTTON_TEXT} {UI.PROMPT_HEADER_TITLE}")

    def _reset_prompt(self) -> None:
        """Reset prompt to default value based on current language and skill context settings."""
        if self.prompt_text is None:
            return

        # Clear preset state when resetting
        if self.skill_context_disabled_by_preset:
            self.skill_context_disabled_by_preset = False
            self.current_loaded_preset_name = ""
            self.use_skill_context_var.set(True)  # Re-enable skill
            self._log("✅ Skill context restored when prompt was reset")

        # Reset to default prompt
        default_prompt = build_default_prompt(
            self.output_language_var.get(),
            self.use_skill_context_var.get(),
            force_reload=True,
        )
        self.prompt_text.configure(state="normal")
        self.prompt_text.delete("1.0", "end")
        self.prompt_text.insert("1.0", default_prompt)
        self.prompt_text.configure(state="normal")
        self._log("✅ Prompt reset to default.")

    def _clear_prompt(self) -> None:
        """Clear prompt text completely."""
        if self.prompt_text is None:
            return
        self.prompt_text.configure(state="normal")
        self.prompt_text.delete("1.0", "end")
        self.prompt_text.configure(state="normal")
        self._log("✅ Prompt cleared.")

    def _refresh_prompt_content(self, log_update: bool = False) -> None:
        """Refresh prompt content when language or skill context changes.

        Only updates if the prompt hasn't been heavily customized by the user.
        Uses cache flag approach for better efficiency.
        """
        if not self.prompt_text or not self.prompt_visible_var.get():
            return

        current_text = self.prompt_text.get("1.0", "end-1c").strip()
        default_prompt = build_default_prompt(
            self.output_language_var.get(),
            self.use_skill_context_var.get(),
            force_reload=True,
        ).strip()

        # Only refresh if current prompt is similar to a previous default
        # (contains key structural markers that indicate it hasn't been heavily customized)
        if current_text and current_text != default_prompt:
            # Check for structural markers that indicate generated vs user-customized prompt
            key_markers = ["# Role:", "Requirements:", "Output Format"]
            has_structure = sum(
                1 for m in key_markers if m in current_text) >= 2
            if not has_structure:
                # User has heavily customized, don't refresh
                return

        # Update the prompt
        self.prompt_text.configure(state="normal")
        self.prompt_text.delete("1.0", "end")
        self.prompt_text.insert("1.0", default_prompt)
        self.prompt_text.configure(state="normal")

        if log_update:
            lang_name = "English" if self.output_language_var.get() == "en" else "Chinese"
            skill_status = "on" if self.use_skill_context_var.get() else "off"
            self._log(
                f"✅ Prompt refreshed for {lang_name} (Skill context: {skill_status})")

    def _get_custom_prompt(self) -> str:
        """Get current custom prompt from text widget."""
        if self.prompt_text is None:
            return ""
        return self.prompt_text.get("1.0", "end-1c").strip()

    def _load_preset_prompt(self, preset_name: str) -> None:
        """Load a preset prompt by name with language suffix appended.

        When a preset is loaded:
        - Uncheck skill context checkbox
        - Set flag to track preset is active
        - Insert preset text with language suffix into prompt editor
        - Store clean (no-language-suffix) version in SkillContextManager

        Args:
            preset_name: Name of the preset prompt (key in PRESET_PROMPTS dict)
        """
        if preset_name not in PRESET_PROMPTS:
            self._log(f"⚠️ Preset '{preset_name}' not found")
            return

        if self.prompt_text is None:
            return

        preset_text = PRESET_PROMPTS[preset_name]

        # Append language suffix to preset prompt for display
        language_key = normalize_output_language_label(
            self.output_language_var.get())
        lang_suffix = LANGUAGE_PROMPT_SUFFIX_BY_LABEL.get(
            language_key,
            LANGUAGE_PROMPT_SUFFIX_BY_LABEL["en"],
        )

        display_text = preset_text
        if lang_suffix:
            display_text = preset_text + "\n\n" + lang_suffix

        self.prompt_text.configure(state="normal")
        self.prompt_text.delete("1.0", "end")
        self.prompt_text.insert("1.0", display_text)
        self.prompt_text.configure(state="normal")

        # Uncheck skill context checkbox when preset is loaded (don't disable)
        self.skill_context_disabled_by_preset = True
        self.current_loaded_preset_name = preset_name
        self.use_skill_context_var.set(False)  # Uncheck, not disable

        # Update skill context manager with clean preset (no language suffix)
        _skill_manager.set_from_preset(preset_name, preset_text)

        self._log(
            f"✅ Loaded preset: {preset_name} (Skill context disabled by design)")

    def _read_skill_file(self, file_path: str) -> str:
        """Read and parse skill markdown file, stripping YAML frontmatter if present.

        Args:
            file_path: Path to skill markdown file

        Returns:
            Cleaned skill content, or empty string if file cannot be read
        """
        content = read_skill_md(file_path)
        if not content:
            self._log(f"⚠️ Failed to load skill file: {file_path}")
        return content

    def _load_skill_file(self) -> None:
        """Open file dialog to select and load a skill markdown file.

        When skill file is loaded:
        - Enable and check skill context checkbox
        - Save the skill file path
        - Update SkillContextManager
        - Display the composed prompt using this skill
        """
        file_path = filedialog.askopenfilename(
            title="Select Skill Markdown File",
            initialdir=str(Path.cwd()),
            filetypes=[("Markdown files", "*.md"),
                       ("Text files", "*.txt"), ("All files", "*.*")]
        )

        if not file_path:
            self._log("Skill file selection cancelled")
            return

        # Read skill file content
        skill_content = self._read_skill_file(file_path)
        if not skill_content:
            self._log(f"❌ Failed to load skill from {Path(file_path).name}")
            return

        # Update skill context manager
        _skill_manager.set_from_file(file_path, skill_content)

        # Store the file path
        self.current_skill_file_path = file_path

        # Clear preset flag and enable skill checkbox
        self.skill_context_disabled_by_preset = False
        self.current_loaded_preset_name = ""
        self.use_skill_context_var.set(True)  # Check the skill checkbox

        # Build and display the prompt with this skill
        if self.prompt_text:
            default_prompt = build_default_prompt(
                self.output_language_var.get(),
                use_skill_context=True,
                force_reload=True,
            )
            self.prompt_text.configure(state="normal")
            self.prompt_text.delete("1.0", "end")
            self.prompt_text.insert("1.0", default_prompt)
            self.prompt_text.configure(state="normal")

        file_name = Path(file_path).name
        self._log(f"✅ Loaded skill: {file_name}")
        self._log(f"  Prompt updated with loaded skill - ready to customize")

    def _build_action_bar(self, main: ttk.Frame) -> None:
        """Build action bar: [Config buttons] [Space] [Stop][Count][Test API][Run]"""
        p = UI.PADDING
        btn_frame = ttk.Frame(main, style="App.TFrame")
        btn_frame.grid(row=4, column=0, columnspan=2,
                       sticky="ew", pady=(p['button_y'], p['row']))
        btn_frame.columnconfigure(0, weight=1)

        # Left side: Config buttons
        config_frame = ttk.Frame(btn_frame, style="App.TFrame")
        config_frame.pack(side="left")
        ttk.Button(config_frame, text="📂 Load Config", command=self._load_config).pack(
            side="left", padx=(0, p['button_x']))
        ttk.Button(config_frame, text="💾 Save Config", command=self._save_config).pack(
            side="left", padx=(0, p['button_x']))
        ttk.Button(config_frame, text="📜 Open Logs", command=self._open_logs_folder).pack(
            side="left", padx=(0, p['button_x']))

        # Right side: Action buttons
        self.stop_btn = ttk.Button(
            btn_frame, text="⏹ Stop", command=self._stop_worker, state="disabled")
        self.stop_btn.pack(side="right", padx=(0, p['button_x']))

        self.test_api_btn = ttk.Button(
            btn_frame, text="🧪 Test API", command=self._test_api)
        self.test_api_btn.pack(side="right", padx=(0, p['button_x']))

        self.cleanup_remote_btn = ttk.Button(
            btn_frame, text="🧹 Clean Remote", command=self._cleanup_all_remote_files_manual)
        self.cleanup_remote_btn.pack(side="right", padx=(0, p['button_x']))

        self.run_btn = ttk.Button(
            btn_frame, text="▶ Run", style="Accent.TButton", command=self._run_analysis)
        self.run_btn.pack(side="right")

    def _build_progress_and_log(self, main: ttk.Frame) -> None:
        # Progress frame
        p = UI.PADDING
        prog_frame = ttk.Frame(main, style="App.TFrame")
        prog_frame.grid(row=5, column=0, columnspan=2,
                        sticky="ew", pady=(0, p['row']))
        prog_frame.columnconfigure(1, weight=1)

        ttk.Label(prog_frame, text="Progress:", style="App.TLabel").grid(
            row=0, column=0, sticky="w")
        progress_info = ttk.Frame(prog_frame, style="App.TFrame")
        progress_info.grid(row=0, column=1, sticky="e")
        ttk.Label(progress_info, textvariable=self.progress_count_var,
                  style="App.TLabel").pack(side="left", padx=(0, 5))
        ttk.Label(progress_info, textvariable=self.progress_percent_var,
                  style="App.TLabel").pack(side="left")

        self.progress_bar = ttk.Progressbar(
            main, variable=self.progress_var, style="Blue.Horizontal.TProgressbar")
        self.progress_bar.grid(row=6, column=0, columnspan=2,
                               sticky="ew", pady=(0, p['row']))

        # Log frame with reduced height
        c = UI.COLORS
        log_frame = ttk.LabelFrame(main, text="Log", style="App.TLabelframe")
        log_frame.grid(row=7, column=0, columnspan=2, sticky="nsew")
        log_frame.columnconfigure(0, weight=1)
        log_frame.rowconfigure(0, weight=1)

        self.log_text = scrolledtext.ScrolledText(
            log_frame,
            width=80,
            height=10,
            bg=c['log_bg'],
            fg=c['log_text'],
            font=self.font_mono,
            state="disabled"
        )
        self.log_text.pack(fill="both", expand=True, padx=2, pady=2)
        self.log_text.tag_configure("log-info", foreground=c['log_text'])
        self.log_text.tag_configure("log-success", foreground="#7dd3fc")
        self.log_text.tag_configure("log-warn", foreground="#fbbf24")
        self.log_text.tag_configure("log-error", foreground="#f87171")
        self.log_text.tag_configure("log-dry", foreground="#86efac")
        self.log_text.tag_configure("log-step", foreground="#c4b5fd")

    def _log(self, msg: str) -> None:
        self.log_queue.put(msg)
        self.log_update_event.set()  # Signal UI thread that new message arrived

    def _classify_log_tag(self, msg: str) -> str:
        """Map log message to a visual tag for readability."""
        stripped = msg.strip()
        lowered = stripped.lower()
        if "dry run" in lowered:
            return "log-dry"
        if stripped.startswith("❌") or " failed" in lowered or lowered.startswith("error"):
            return "log-error"
        if stripped.startswith("⚠") or "retry" in lowered or "warning" in lowered:
            return "log-warn"
        if stripped.startswith("✅") or "success" in lowered or "complete" in lowered:
            return "log-success"
        if re.match(r"^\[\d+/\d+\]", stripped):
            return "log-step"
        return "log-info"

    def _append_log_line(self, msg: str) -> None:
        timestamp = time.strftime("[%H:%M:%S]")
        line = f"{timestamp} | {msg}"
        tag = self._classify_log_tag(msg)
        self.log_text.insert("end", line + "\n", (tag,))

    def _drain_logs(self) -> None:
        """Drain and display queued log messages and progress updates efficiently.
        
        Event-driven approach: waits for log_update_event with minimal polling fallback,
        reducing CPU usage and improving UI responsiveness compared to fixed 150ms polling.
        """
        if self.log_text is None:
            # Still initialize with reduced polling while waiting for log_text setup
            self.root.after(50, self._drain_logs)
            return

        # Batch update logs for better performance
        messages = []
        try:
            while not self.log_queue.empty():
                messages.append(self.log_queue.get_nowait())
        except queue.Empty:
            pass

        if messages:
            self.log_text.configure(state="normal")
            for msg in messages:
                self._append_log_line(msg)
            self.log_text.see("end")
            self.log_text.configure(state="disabled")

        # Process progress updates from worker thread (thread-safe in main thread)
        try:
            while not self.progress_queue.empty():
                update = self.progress_queue.get_nowait()
                self.progress_var.set(update.percent)
                self.progress_percent_var.set(update.text)
                self.progress_count_var.set(update.count)
        except queue.Empty:
            pass

        # Clear event flag for next round of updates
        self.log_update_event.clear()
        
        # Event-driven scheduling: wait for event with 50ms fallback for responsiveness
        # This replaces the previous fixed 150ms polling for better UI responsiveness
        def schedule_next_drain():
            # Use event.wait() to sleep until new message arrives or timeout
            # If event is set, drain immediately; otherwise wait up to 50ms
            if self.log_update_event.wait(timeout=0.05):
                # Event was set, drain immediately
                self.root.after(0, self._drain_logs)
            else:
                # Timeout - fallback to regular check
                self.root.after(50, self._drain_logs)
        
        # Schedule the event-driven drain in a non-blocking way
        self.root.after(0, schedule_next_drain)

    def _choose_directory(self, var: tk.StringVar = None, title: str = "Directory") -> None:
        """Generic directory chooser for all path selection needs."""
        if var is None:
            var = self.dir_var
        chosen = filedialog.askdirectory(
            title=f"Choose {title}", initialdir=var.get())
        if chosen:
            var.set(chosen)

    def _config_defaults(self) -> dict:
        """Default config values for schema-based save/load."""
        defaults = build_cfg_defaults(
            dir_path=str(default_pdf_dir()),
            model=DEFAULT_MODEL,
            max_retries=str(DEFAULT_MAX_RETRIES_GUI),
            file_delay=str(CONFIG.FILE_DELAY_SECONDS_DEFAULT),
            parallel_workers=str(DEFAULT_PARALLEL_WORKERS_GUI),
            output_path=str(default_output_dir()),
            image_output_path=str(default_image_output_dir()),
            todo_path=str(default_todo_dir()),
            output_language=DEFAULT_OUTPUT_LANGUAGE_LABEL,
            recursive=CONFIG.RECURSIVE_DEFAULT,
            overwrite=CONFIG.OVERWRITE_DEFAULT,
            enable_resume=CONFIG.ENABLE_RESUME_DEFAULT,
            dry_run=CONFIG.DRY_RUN_DEFAULT,
            use_skill_context=CONFIG.USE_SKILL_CONTEXT_DEFAULT,
            export_pdf_images=CONFIG.EXPORT_PDF_IMAGES_DEFAULT,
            image_input_resolution=CONFIG.DEFAULT_IMAGE_INPUT_RESOLUTION,
        )
        defaults.update(
            {
                "max_pdf_size": str(CONFIG.MAX_PDF_SIZE_MB),
                "prompt_section_visible": CONFIG.PROMPT_SECTION_VISIBLE_DEFAULT,
            }
        )
        return defaults

    def _config_schema(self) -> list[tuple[str, tk.Variable]]:
        """Mapping between persisted config keys and Tk variables."""
        return [
            ("api_key", self.api_key_var),
            ("dir", self.dir_var),
            ("model", self.model_var),
            ("max_retries", self.max_retries_var),
            ("file_delay", self.file_delay_var),
            ("parallel_workers", self.parallel_workers_var),
            ("output_path", self.output_path_var),
            ("image_output_path", self.image_output_path_var),
            ("todo_path", self.todo_path_var),
            ("output_language", self.output_language_var),
            ("recursive", self.recursive_var),
            ("overwrite", self.overwrite_var),
            ("enable_resume", self.enable_resume_var),
            ("dry_run", self.dry_run_var),
            ("use_skill_context", self.use_skill_context_var),
            ("export_pdf_images", self.export_pdf_images_var),
            ("image_input_resolution", self.image_input_resolution_var),
            ("max_pdf_size", self.max_pdf_size_var),
            ("prompt_section_visible", self.prompt_visible_var),
        ]

    def _normalize_loaded_config_keys(self, config_dict: dict) -> dict:
        """Normalize legacy config keys to current schema for backward compatibility."""
        return norm_legacy_cfg(config_dict)

    def _serialize_config(self) -> dict:
        """Serialize UI state using schema mapping."""
        config_dict = ser_cfg(self._config_schema())
        config_dict["prompt"] = self.prompt_text.get(
            "1.0", "end").strip() if self.prompt_text else ""
        config_dict["skill_file_path"] = self.current_skill_file_path
        config_dict["loaded_preset_name"] = self.current_loaded_preset_name
        config_dict["skill_disabled_by_preset"] = self.skill_context_disabled_by_preset
        return config_dict

    def _restore_config(self, config_dict: dict) -> None:
        """Restore UI state using schema mapping and defaults."""
        defaults = self._config_defaults()
        normalized = restore_cfg(self._config_schema(), config_dict, defaults)

        self.output_language_var.set(
            normalize_output_language_label(self.output_language_var.get())
        )
        self.image_input_resolution_var.set(
            normalize_image_input_resolution_label(
                self.image_input_resolution_var.get())
        )

        self.current_skill_file_path = normalized.get("skill_file_path", "")
        self.current_loaded_preset_name = normalized.get(
            "loaded_preset_name", "")
        self.skill_context_disabled_by_preset = bool(
            normalized.get("skill_disabled_by_preset", False))

        if self.current_loaded_preset_name and self.current_loaded_preset_name in PRESET_PROMPTS:
            _skill_manager.set_from_preset(
                self.current_loaded_preset_name,
                PRESET_PROMPTS[self.current_loaded_preset_name],
            )
        elif self.current_skill_file_path:
            skill_content = self._read_skill_file(self.current_skill_file_path)
            if skill_content:
                _skill_manager.set_from_file(
                    self.current_skill_file_path, skill_content)

        if self.prompt_text is not None:
            self.prompt_text.delete("1.0", "end")
            prompt = normalized.get("prompt")
            if prompt is None:
                prompt = build_default_prompt(
                    self.output_language_var.get(),
                    self.use_skill_context_var.get(),
                    force_reload=True,
                )
            if not self.use_skill_context_var.get():
                prompt = self._strip_skill_context_from_prompt(prompt)
                if not prompt:
                    prompt = build_default_prompt(
                        self.output_language_var.get(), use_skill_context=False, force_reload=True)
            self.prompt_text.insert("1.0", prompt)

        self._update_prompt_visibility()
        self._update_language_button_styles()

    def _save_config(self) -> None:
        """Save current GUI configuration to file."""
        try:
            default_name = ConfigManager.CONFIG_FILE.name
            target_path = filedialog.asksaveasfilename(
                title="Save Config As",
                defaultextension=".json",
                initialfile=default_name,
                filetypes=[("JSON Files", "*.json"), ("All Files", "*.*")],
            )
            if not target_path:
                return

            save_dir = Path(target_path).parent
            if not save_dir.exists():
                try:
                    save_dir.mkdir(parents=True, exist_ok=True)
                except Exception as exc:
                    messagebox.showerror(
                        "Cannot Create Directory", f"Cannot create directory: {save_dir}\n{exc}")
                    return

            if not os.access(save_dir, os.W_OK):
                messagebox.showerror("Permission Denied",
                                     f"Cannot write to directory: {save_dir}")
                return

            config_dict = self._serialize_config()
            if ConfigManager.save_config(config_dict, file_path=target_path):
                self._log(
                    f"✅ Configuration saved to: {Path(target_path).name}")
                messagebox.showinfo(
                    "Config Saved", f"Configuration saved to {Path(target_path).name}")
            else:
                messagebox.showerror(
                    "Save Failed", "Failed to save configuration. Check disk space or permissions.")
        except Exception as exc:
            messagebox.showerror("Save Error", f"Error saving config: {exc}")

    def _load_config(self) -> None:
        """Load GUI configuration from file."""
        try:
            target_path = filedialog.askopenfilename(
                title="Load Config",
                defaultextension=".json",
                filetypes=[("JSON Files", "*.json"), ("All Files", "*.*")],
            )
            if not target_path:
                return

            is_valid, error_msg = InputValidator.validate_json_file(
                target_path, "Config File")
            if not is_valid:
                messagebox.showerror("Invalid Config File", error_msg)
                return

            config_dict = ConfigManager.load_config(file_path=target_path)
            if not config_dict:
                messagebox.showinfo(
                    "No Config", f"No valid configuration found in {Path(target_path)}")
                return

            normalized = self._normalize_loaded_config_keys(config_dict)
            required_keys = {"dir", "model", "output_path"}
            missing_keys = required_keys - set(normalized.keys())
            if missing_keys:
                messagebox.showwarning(
                    "Incomplete Config",
                    f"Config is missing keys: {', '.join(sorted(missing_keys))}\nLoading partial config...",
                )

            self._restore_config(config_dict)
            self._log(f"✅ Configuration loaded from: {Path(target_path).name}")
            messagebox.showinfo(
                "Config Loaded", f"Configuration loaded from {Path(target_path).name}")
        except Exception as exc:
            messagebox.showerror("Load Error", f"Error loading config: {exc}")

    def _open_logs_folder(self) -> None:
        """Open logs directory in file explorer."""
        log_dir = ConfigManager.LOG_DIR
        log_dir.mkdir(parents=True, exist_ok=True)

        try:
            if os.name == "nt":
                os.startfile(str(log_dir))
            elif os.name == "posix":
                os.system(f"open '{log_dir}' > /dev/null 2>&1 &")
            self._log(f"📂 Opened logs directory: {log_dir}")
        except (OSError, RuntimeError) as e:
            self._log(f"❌ Failed to open logs: {e}")
            messagebox.showerror(
                "Error", f"Failed to open logs directory: {e}")

    def _get_language_button_text(self) -> str:
        """Get language button display text, cached for performance."""
        lang = normalize_output_language_label(self.output_language_var.get())
        return "En" if lang == "en" else "Zh"

    def _toggle_output_language(self) -> None:
        """Toggle between English and Chinese language.

        Note: Setting the variable triggers the trace callback automatically,
        so we don't need an explicit call to _on_output_language_var_changed().
        """
        current = normalize_output_language_label(
            self.output_language_var.get())
        new_lang = "zh" if current == "en" else "en"
        self.output_language_var.set(new_lang)
        # Trace callback will handle _on_output_language_var_changed() automatically

    def _on_output_language_var_changed(self) -> None:
        """Handle language variable change - optimized with flag to prevent recursion.

        When output language changes:
        1. Update language toggle button text
        2. Invalidate prompt cache for this language to force refresh
        3. If preset is active, reapply with new language suffix (display only)
        4. Otherwise, auto-refresh prompt if visible
        """
        if self._updating_prompt:  # Prevent recursive calls
            return

        self._updating_prompt = True
        try:
            lang = normalize_output_language_label(
                self.output_language_var.get())
            button_text = "En" if lang == "en" else "Zh"
            self.output_language_toggle_text_var.set(button_text)

            if self.lang_toggle_btn:
                self.lang_toggle_btn.configure(style="Accent.TButton")

            # Invalidate cache for this language to ensure fresh prompt
            _prompt_cache.invalidate_language(lang)

            # If preset is active, reapply it with new language suffix for display
            if self.current_loaded_preset_name:
                preset_text = PRESET_PROMPTS.get(
                    self.current_loaded_preset_name, "")
                if preset_text and self.prompt_text:
                    language_key = normalize_output_language_label(lang)
                    lang_suffix = LANGUAGE_PROMPT_SUFFIX_BY_LABEL.get(
                        language_key,
                        LANGUAGE_PROMPT_SUFFIX_BY_LABEL["en"],
                    )
                    display_text = preset_text + \
                        ("\n\n" + lang_suffix if lang_suffix else "")

                    self.prompt_text.configure(state="normal")
                    self.prompt_text.delete("1.0", "end")
                    self.prompt_text.insert("1.0", display_text)
                    self.prompt_text.configure(state="normal")

                    # Keep clean version in skill_manager (no language suffix)
                    _skill_manager.set_from_preset(
                        self.current_loaded_preset_name, preset_text)
            else:
                # Auto-refresh prompt when language changes
                self._refresh_prompt_content(log_update=False)

            self._log(
                f"✅ Language switched to {'English' if lang == 'en' else 'Chinese'}")
        finally:
            self._updating_prompt = False

    def _on_skill_context_toggle(self) -> None:
        """Handle skill context checkbox toggle - optimized with flag checking.

        Prevents unnecessary prompt rebuilds when the state doesn't actually change.
        """
        if self._updating_prompt:  # Prevent recursive calls during prompt updates
            return

        # If preset is active and user is trying to enable skill
        if self.skill_context_disabled_by_preset and self.use_skill_context_var.get():
            # Switch to skill context mode - clear preset
            self.skill_context_disabled_by_preset = False
            self.current_loaded_preset_name = ""
            _skill_manager.reset()
            _prompt_cache.invalidate()  # Clear all cached prompts

            # Force update prompt to skill context version
            if self.prompt_text:
                default_prompt = build_default_prompt(
                    self.output_language_var.get(),
                    use_skill_context=True,
                    force_reload=True,
                )
                self.prompt_text.configure(state="normal")
                self.prompt_text.delete("1.0", "end")
                self.prompt_text.insert("1.0", default_prompt)
                self.prompt_text.configure(state="normal")

            self._log("✅ Switched from preset to skill context")
            return

        # Prevent checking if preset is still active
        if self.skill_context_disabled_by_preset and self.use_skill_context_var.get():
            self.use_skill_context_var.set(False)
            return

        # Normal toggle behavior when no preset is active
        enabled = self.use_skill_context_var.get()
        _prompt_cache.invalidate()  # Clear cache when skill context toggles
        self._refresh_prompt_content(log_update=False)
        self._log(f"✅ Skill context {'enabled' if enabled else 'disabled'}")

    def _update_language_button_styles(self) -> None:
        """Update language button style based on current language selection."""
        if not self.lang_toggle_btn:
            return

        text = self._get_language_button_text()
        self.output_language_toggle_text_var.set(text)
        self.lang_toggle_btn.configure(style="Accent.TButton")

    def _is_worker_running(self) -> bool:
        return self.worker is not None and self.worker.is_alive()

    def _is_any_worker_running(self) -> bool:
        """Check if any background worker is running."""
        return (
            (self.worker is not None and self.worker.is_alive()) or
            (self.test_worker is not None and self.test_worker.is_alive())
        )

    def _set_buttons_state(self, running: bool) -> None:
        state = "disabled" if running else "normal"
        if self.run_btn:
            self.run_btn.configure(state=state)
        if self.test_api_btn:
            self.test_api_btn.configure(state=state)
        if self.cleanup_remote_btn:
            self.cleanup_remote_btn.configure(state=state)
        if self.stop_btn:
            self.stop_btn.configure(state="normal" if running else "disabled")

    def _test_api(self) -> None:
        """Test Gemini API connection with all available API keys.

        Validates API keys by attempting a simple content generation request.
        Supports multiple keys and shows detailed status for each attempt.
        """
        if self._is_worker_running():
            messagebox.showinfo(
                "Busy", "Another operation is already in progress.")
            return

        try:
            api_keys = get_api_keys(
                self.api_key_var.get().strip(), allow_prompt=False)
        except ValueError as exc:
            messagebox.showerror("Missing API Key", str(exc))
            return

        model = self.model_var.get().strip()
        if not model:
            messagebox.showerror("Invalid Model", "Please select a model.")
            return

        self._set_buttons_state(running=True)
        self._log(f"Testing API with model: {model}...")

        def worker() -> None:
            last_error = ""
            for index, api_key in enumerate(api_keys, start=1):
                try:
                    client = genai.Client(api_key=api_key)
                    response = client.models.generate_content(
                        model=model, contents=UI.TEST_API_PROMPT)
                    text = (response.text or "").strip()
                    if not text:
                        raise ValueError(
                            "API test failed: Empty response from model")
                    preview = text[:160]
                    self._log(
                        f"✅ API test success using key {index}/{len(api_keys)}. Response: {preview}")
                    self.root.after(
                        0, lambda: self._set_buttons_state(running=False))
                    return
                except (ValueError, IOError, RuntimeError) as exc:
                    last_error = str(exc)[:100]
                    self._log(
                        f"  Key {index}/{len(api_keys)} failed: {last_error}")
                    if index == len(api_keys):
                        break

            # All keys failed
            self._log(
                f"❌ API test failed: All keys exhausted. Last error: {last_error}")
            self.root.after(0, lambda: self._set_buttons_state(running=False))

        self.test_worker = threading.Thread(target=worker, daemon=True)
        self.test_worker.start()

    def _stop_worker(self) -> None:
        self.stop_event.set()
        self._log("Stop requested...")

    def _cleanup_all_remote_files_manual(self) -> None:
        """Manual ops action: delete all remote Gemini files for configured keys."""
        if self._is_any_worker_running():
            messagebox.showinfo(
                "Busy", "Another operation is already in progress.")
            return

        if not messagebox.askyesno(
            "Confirm",
            "Delete ALL uploaded remote Gemini files for current API key(s)?",
        ):
            return

        try:
            api_keys = get_api_keys(
                self.api_key_var.get().strip(), allow_prompt=False)
        except ValueError as exc:
            messagebox.showerror("Missing API Key", str(exc))
            return

        self._set_buttons_state(running=True)

        def worker() -> None:
            try:
                self._log("Running manual full remote cleanup...")
                cleanup_uploaded_files_for_keys(api_keys, self._log)
            except Exception as exc:  # noqa: BLE001
                self._log(f"Manual cleanup failed: {exc}")
            finally:
                self.root.after(0, lambda: self._set_buttons_state(running=False))

        self.test_worker = threading.Thread(target=worker, daemon=True)
        self.test_worker.start()

    def _record_structured_event(
        self,
        event_counter: Counter[str],
        event_lock: "threading.Lock",
        event_name: str,
    ) -> None:
        with event_lock:
            event_counter[event_name] += 1

    def _run_stage_with_retry(
        self,
        stage_name: str,
        call_api: Callable[[], object],
        max_retries: int,
        api_pool: ApiKeyPool,
        wait_scale: float = 1.0,
    ) -> object:
        return run_with_retry(
            call_api=call_api,
            max_retries=max_retries,
            should_stop=self.stop_event.is_set,
            should_retry=lambda attempt, exc, error_code: not should_rotate_api_key(str(exc)),
            on_retry=lambda attempt, total, wait_time, exc, error_code: self._log(
                f"  ⚠️ {stage_name} retry {attempt}/{total} (code={error_code or 'n/a'}) waiting {wait_time:.1f}s: {str(exc)[:120]}"
            ),
            wait_time_fn=lambda attempt, error_code: RetryStrategy.get_wait_time(
                attempt, error_code) * wait_scale,
        )

    def _stage_precheck(
        self,
        pdf_path: Path,
        output_dir: Path,
        custom_prompt: str,
        overwrite: bool,
        image_quality: str,
        max_pdf_size_mb: int,
    ) -> tuple[Path | None, str, str, str | None]:
        validate_pdf_for_analysis(pdf_path)

        try:
            file_size_mb = pdf_path.stat().st_size / (1024 * 1024)
            if file_size_mb > max_pdf_size_mb:
                return None, "", "MEDIUM", f"File size {file_size_mb:.1f}MB exceeds limit {max_pdf_size_mb}MB"
        except OSError as exc:
            raise FileError(f"Failed to check file size: {exc}") from exc

        output_path = output_dir / build_analysis_output_name(pdf_path)
        if output_path.exists() and not overwrite:
            return output_path, "", "MEDIUM", "Output file already exists"

        default_user_prompt = """Analyze the following PDF document and provide a structured report with:
                                            1. **Summary**: Brief overview of the document (2-3 sentences)
                                            2. **Key Points**: Main findings and insights (at least 3-5 bullet points)
                                            3. **Important Numbers**: Any statistics, dates, or numerical data mentioned
                                            4. **Recommendations**: Suggested actions based on content
                                            5. **Tags**: Relevant topic tags (comma-separated)

                                            Provide output in Markdown format. Be concise but comprehensive."""

        if custom_prompt.strip():
            prompt = compose_prompt_with_skill(
                custom_prompt,
                use_skill_context=self.use_skill_context_var.get(),
                output_language_label=normalize_output_language_label(
                    self.output_language_var.get())
            )
        else:
            prompt = compose_prompt_with_skill(
                default_user_prompt,
                use_skill_context=self.use_skill_context_var.get(),
                output_language_label=normalize_output_language_label(
                    self.output_language_var.get())
            )

        quality = normalize_image_input_resolution_label(image_quality)
        return output_path, prompt, quality, None

    def _stage_upload(
        self,
        client: genai.Client,
        api_pool: ApiKeyPool,
        pdf_path: Path,
        max_retries: int,
        current_quality: str,
        current_key: str,
        created_file_names_by_key: dict[str, set[str]],
        created_lock: "threading.Lock",
    ) -> object:
        self._log(
            f"📤 Uploading {pdf_path.name}... (Image Quality: {current_quality})")

        def _upload_call() -> object:
            with open(pdf_path, "rb") as f:
                return client.files.upload(
                    file=f,
                    config={"mime_type": "application/pdf"}
                )

        try:
            uploaded_file = self._run_stage_with_retry(
                stage_name="Upload",
                call_api=_upload_call,
                max_retries=max_retries,
                api_pool=api_pool,
                wait_scale=retry_wait_scale_for_pdf(pdf_path),
            )
        except (IOError, OSError) as exc:
            raise FileError(f"Failed to read/upload PDF file: {exc}") from exc
        except Exception as exc:  # noqa: BLE001
            upload_reason = classify_upload_error(str(exc))
            if upload_reason == FAILURE_UPLOAD_FILE_INVALID:
                raise FileError(f"Failed to upload PDF: {exc}") from exc
            if upload_reason in {FAILURE_UPLOAD_AUTH, FAILURE_UPLOAD_NETWORK, FAILURE_UPLOAD_UNKNOWN}:
                raise APIError(f"Failed to upload PDF ({upload_reason}): {exc}") from exc
            raise APIError(f"Failed to upload PDF: {exc}") from exc

        file_name = getattr(uploaded_file, "name", "")
        if file_name:
            with created_lock:
                created_file_names_by_key.setdefault(current_key, set()).add(file_name)
        self._log(f"✅ File uploaded: {file_name or '(unknown name)'}")
        return uploaded_file

    def _stage_generate(
        self,
        client: genai.Client,
        api_pool: ApiKeyPool,
        model: str,
        prompt: str,
        uploaded_file: object,
        current_quality: str,
        max_retries: int,
        wait_scale: float = 1.0,
    ) -> str:
        media_resolution = MEDIA_RESOLUTION_MAP.get(
            current_quality,
            genai.types.MediaResolution.MEDIA_RESOLUTION_MEDIUM,
        )

        def _generate_call() -> str:
            response = client.models.generate_content(
                model=model,
                contents=[prompt, uploaded_file],
                config=genai.types.GenerateContentConfig(
                    media_resolution=media_resolution
                ),
            )
            analysis_text = response.text or ""
            if not analysis_text:
                raise ValueError("Empty response from API")
            return analysis_text

        return self._run_stage_with_retry(
            stage_name="Generate",
            call_api=_generate_call,
            max_retries=max_retries,
            api_pool=api_pool,
            wait_scale=wait_scale,
        )

    def _stage_persist(self, output_path: Path, pdf_path: Path, analysis: str) -> None:
        pdf_resolved = pdf_path.resolve()
        pdf_uri = pdf_resolved.as_uri()
        folder_uri = pdf_resolved.parent.as_uri()
        parts = [
            f"**PDF Source:** [{pdf_resolved}]({pdf_uri})",
            f"**PDF Folder:** [Open Folder]({folder_uri})",
            "",
        ]
        pdf_source_header = "\n".join(parts) + "\n"
        full_output = pdf_source_header + analysis
        output_path.write_text(full_output, encoding="utf-8")

    def _stage_cleanup_uploaded(self, client: genai.Client | None, uploaded_file: object | None) -> None:
        if not (uploaded_file and client):
            return
        try:
            file_name = getattr(uploaded_file, "name", "")
            if file_name:
                client.files.delete(name=file_name)
                self._log(f"🗑️ Deleted uploaded file: {file_name}")
        except genai_errors.APIError as exc:
            self._log(
                f"⚠️ Warning: Failed to delete uploaded file {getattr(uploaded_file, 'name', '')}: {exc}")
        except Exception as exc:  # noqa: BLE001
            self._log(f"⚠️ Warning: Unexpected error deleting file: {exc}")

    def _analyze_with_text_chunk_fallback(
        self,
        client: genai.Client,
        api_pool: ApiKeyPool,
        model: str,
        base_prompt: str,
        pdf_path: Path,
        current_quality: str,
        max_retries: int,
        wait_scale: float = 1.0,
    ) -> str:
        """Fallback path when PDF upload requests exceed token limits."""
        chunks = build_text_fallback_chunks(pdf_path, chunk_chars=FALLBACK_CHUNK_CHARS)
        if not chunks:
            raise RuntimeError("Token fallback failed: no text chunks available.")

        media_resolution = MEDIA_RESOLUTION_MAP.get(
            current_quality,
            genai.types.MediaResolution.MEDIA_RESOLUTION_MEDIUM,
        )

        summaries: list[str] = []
        for label, chunk_text in chunks:
            if self.stop_event.is_set():
                raise RunCancelled("Run cancelled by user.")

            chunk_prompt = (
                f"{base_prompt}\n\n"
                f"### Chunk Scope: {label.upper()}\n"
                f"The following is partial text extracted from the PDF ({label} section). "
                "Analyze this chunk only and clearly indicate uncertainty due to partial context.\n\n"
                f"{chunk_text}"
            )

            def _call_chunk() -> str:
                response = client.models.generate_content(
                    model=model,
                    contents=chunk_prompt,
                    config=genai.types.GenerateContentConfig(
                        media_resolution=media_resolution
                    ),
                )
                text = (response.text or "").strip()
                if not text:
                    raise ValueError("Empty response from API during chunk fallback")
                return text

            summary = self._run_stage_with_retry(
                stage_name=f"Fallback-{label}",
                call_api=_call_chunk,
                max_retries=max_retries,
                api_pool=api_pool,
                wait_scale=wait_scale,
            )
            summaries.append(f"## Chunk {label.upper()}\n\n{summary}")

        merge_prompt = (
            f"{base_prompt}\n\n"
            "You are given multiple partial analyses of the same PDF (front/middle/back). "
            "Merge them into one final report. If findings conflict, keep both and mark uncertainty.\n\n"
            + "\n\n".join(summaries)
        )

        def _call_merge() -> str:
            response = client.models.generate_content(
                model=model,
                contents=merge_prompt,
                config=genai.types.GenerateContentConfig(
                    media_resolution=media_resolution
                ),
            )
            merged = (response.text or "").strip()
            if not merged:
                raise ValueError("Empty response from API during fallback merge")
            return merged

        return self._run_stage_with_retry(
            stage_name="Fallback-Merge",
            call_api=_call_merge,
            max_retries=max_retries,
            api_pool=api_pool,
            wait_scale=wait_scale,
        )

    def _run_analysis(self) -> None:
        """Start batch PDF analysis in background thread.

        Validates all input parameters and launches worker thread for processing.
        Shows UI feedback and manages concurrent PDF analysis operations.
        """
        if self._is_worker_running():
            messagebox.showinfo("Busy", "Analysis already in progress.")
            return

        # Validate inputs
        try:
            is_valid, error_msg, pdf_dirs = InputValidator.validate_multiple_directories(
                self.dir_var.get())
            if not is_valid:
                messagebox.showerror("Invalid PDF Directories", error_msg)
                return

            output_dir = Path(self.output_path_var.get().strip())
            output_dir.mkdir(parents=True, exist_ok=True)

            # Only create todo_dir if path is not empty
            todo_path_str = self.todo_path_var.get().strip()
            todo_dir = Path(todo_path_str) if todo_path_str else None
            if todo_dir:
                todo_dir.mkdir(parents=True, exist_ok=True)

            api_keys = get_api_keys(
                self.api_key_var.get().strip(), allow_prompt=False)

            max_retries = int(self.max_retries_var.get())
            workers = int(self.parallel_workers_var.get())
            max_pdf_size_mb = int(self.max_pdf_size_var.get())
            model = self.model_var.get().strip()
            dry_run = self.dry_run_var.get()

            if max_retries < 1:
                messagebox.showerror("Invalid Max Retries",
                                     "Max Retries must be >= 1.")
                return
            if workers < 1:
                messagebox.showerror(
                    "Invalid Workers", "Workers must be >= 1.")
                return
            if max_pdf_size_mb < 1:
                messagebox.showerror("Invalid Max PDF Size",
                                     "Max PDF Size must be >= 1 MB.")
                return

            if not model:
                messagebox.showerror("Invalid Model", "Please select a model.")
                return

        except (ValueError, OSError) as exc:
            messagebox.showerror("Validation Error", str(exc))
            return

        self.stop_event.clear()
        self._set_buttons_state(running=True)

        # Scan PDF files early to initialize progress bar with total count
        try:
            pdf_files = []
            for pdf_dir in pdf_dirs:
                # Handle both directory and single PDF file paths
                if pdf_dir.is_file() and pdf_dir.suffix.lower() == ".pdf":
                    pdf_files.append(pdf_dir)
                else:
                    pdf_files.extend(find_pdf_files(
                        pdf_dir, recursive=self.recursive_var.get()))

            scanned_total = len(pdf_files)
            pdf_files = dedupe_pdfs_keep_order(pdf_files)
            deduped_count = scanned_total - len(pdf_files)
            if deduped_count > 0:
                self._log(
                    f"Deduped {deduped_count} duplicate PDF(s) across input directories (fast fingerprint).")

            if not pdf_files:
                messagebox.showwarning(
                    "No PDFs Found", "No PDF files found in specified directories.")
                self._set_buttons_state(running=False)
                return

            total_pdfs = len(pdf_files)
        except Exception as exc:
            messagebox.showerror("File Scanning Error",
                                 f"Failed to scan directories: {exc}")
            self._set_buttons_state(running=False)
            return

        if dry_run:
            try:
                plan = build_plan(pdf_files, mode="file")
                self._log(
                    "[Dry Run] Scan complete. Gemini API calls are skipped.")
                self._log(
                    f"[Dry Run] Files={plan['total_files']}, Total PDF Size={plan['total_file_mb']} MB, "
                    f"Estimated Gemini Input={plan['total_estimated_input_mb']} MB"
                )

                dry_run_report = write_dry_csv(
                    plan, output_dir, "dry_run_plan")
                self._log(f"[Dry Run] Plan report: {dry_run_report}")
                for line in dry_preview_lines(plan, preview_limit=20):
                    self._log(line)
            except Exception as exc:
                messagebox.showerror(
                    "Dry Run Error", f"Failed to generate dry-run plan: {exc}")
            finally:
                self._set_buttons_state(running=False)
            return

        # Initialize progress bar with total PDF count
        self.progress_var.set(0.0)
        self.progress_percent_var.set("0%")
        self.progress_count_var.set(f"0/{total_pdfs}")
        self._log(f"Starting PDF analysis... ({total_pdfs} file(s) found)")

        # Get custom prompt if available
        custom_prompt = self._get_custom_prompt()
        image_quality = self.image_input_resolution_var.get()

        def worker() -> None:
            try:
                # Use pre-scanned pdf_files from outer scope
                stats = ProcessingStats(total_files=total_pdfs)
                api_pool = ApiKeyPool(api_keys)
                report_rows: list[dict] = []
                created_file_names_by_key: dict[str, set[str]] = {}
                created_lock = threading.Lock()
                structured_events: Counter[str] = Counter()
                events_lock = threading.Lock()

                pool = ThreadPoolExecutor(max_workers=workers)
                cancel_requested = False
                try:
                    futures = {}
                    future_started_at = {}
                    per_pdf_timeout_seconds = 600
                    poll_interval_seconds = 1.0

                    for idx, pdf_path in enumerate(pdf_files, start=1):
                        if self.stop_event.is_set():
                            cancel_requested = True
                            break

                        future = pool.submit(
                            self._analyze_pdf,
                            api_pool,
                            pdf_path,
                            model,
                            max_retries,
                            output_dir,
                            todo_dir,
                            custom_prompt,
                            self.overwrite_var.get(),
                            image_quality,
                            max_pdf_size_mb,
                            created_file_names_by_key,
                            created_lock,
                            structured_events,
                            events_lock,
                        )
                        futures[future] = (idx, pdf_path)
                        future_started_at[future] = time.monotonic()

                    pending = set(futures.keys())
                    timeout_retries: dict[object, int] = {}  # Track retries per future
                    max_timeout_retries = 2
                    
                    while pending:
                        if self.stop_event.is_set():
                            cancel_requested = True
                            break

                        done, not_done = wait(
                            pending,
                            timeout=poll_interval_seconds,
                            return_when=FIRST_COMPLETED,
                        )

                        if not done:
                            now = time.monotonic()
                            timed_out = []
                            for future in list(not_done):
                                started_at = future_started_at.get(future, now)
                                if now - started_at >= per_pdf_timeout_seconds:
                                    timed_out.append(future)

                            for future in timed_out:
                                idx, pdf_path = futures[future]
                                retry_count = timeout_retries.get(future, 0)
                                
                                if retry_count < max_timeout_retries:
                                    # Retry: reset timer and resubmit
                                    retry_count += 1
                                    timeout_retries[future] = retry_count
                                    future_started_at[future] = time.monotonic()  # Reset timer
                                    self._log(
                                        f"[{idx}/{total_pdfs}] ⚠️ Per-file timeout ({per_pdf_timeout_seconds}s). "
                                        f"Retrying... attempt {retry_count}/{max_timeout_retries}")
                                    # Continue processing, don't remove from pending
                                else:
                                    # Max retries exceeded: fail the file
                                    pending.discard(future)
                                    timeout_msg = (
                                        f"Per-file timeout reached ({per_pdf_timeout_seconds}s) after {max_timeout_retries} retries"
                                    )
                                    self._log(
                                        f"[{idx}/{total_pdfs}] ✗ Error: {timeout_msg} for {pdf_path.name}")
                                    stats.failed += 1
                                    report_rows.append(
                                        {
                                            "file_name": pdf_path.name,
                                            "pdf_path": str(pdf_path.resolve()),
                                            "status": "failed",
                                            "reason": "runtime_timeout",
                                            "score": "",
                                            "topic_tags": "",
                                            "summary": "",
                                            "key_points": "",
                                            "important_numbers": "",
                                            "action_items": "",
                                            "output_path": "",
                                            "error": timeout_msg,
                                        }
                                    )
                                    future.cancel()

                                    completed = stats.successful + stats.failed + stats.skipped
                                    if completed > 0:
                                        progress = (completed / total_pdfs) * 100
                                        self.progress_queue.put(
                                            ProgressUpdate(
                                                percent=progress,
                                                text=f"{progress:.0f}%",
                                                count=f"{completed}/{total_pdfs}"
                                            )
                                        )
                            continue

                        for future in done:
                            pending.discard(future)
                            idx, pdf_path = futures[future]
                            try:
                                result = future.result()
                                report_rows.append(build_report_row(result))
                                if result.status == "ok":
                                    stats.successful += 1
                                elif result.status == "stopped":
                                    pass
                                else:
                                    stats.failed += 1

                                if result.status != "stopped":
                                    self._log(
                                        f"[{idx}/{total_pdfs}] {result.file_name}: {result.status}")
                                    if result.status == "ok":
                                        self._log(f"  -> {result.output_path}")
                                    elif result.error:
                                        self._log(f"  ✅ {result.error[:100]}")

                            except (RuntimeError, ValueError, IOError, TimeoutError) as exc:
                                failure_reason = FAILURE_TOKEN_LIMIT if is_token_limit_error(
                                    str(exc)) else "runtime_failed"
                                self._log(
                                    f"[{idx}/{total_pdfs}] Error: {str(exc)[:100]}")
                                stats.failed += 1
                                report_rows.append(
                                    {
                                        "file_name": pdf_path.name,
                                        "pdf_path": str(pdf_path.resolve()),
                                        "status": "failed",
                                        "reason": failure_reason,
                                        "score": "",
                                        "topic_tags": "",
                                        "summary": "",
                                        "key_points": "",
                                        "important_numbers": "",
                                        "action_items": "",
                                        "output_path": "",
                                        "error": str(exc),
                                    }
                                )

                            completed = stats.successful + stats.failed
                            if completed > 0:
                                progress = (completed / total_pdfs) * 100
                                self.progress_queue.put(
                                    ProgressUpdate(
                                        percent=progress,
                                        text=f"{progress:.0f}%",
                                        count=f"{completed}/{total_pdfs}"
                                    )
                                )
                finally:
                    if cancel_requested:
                        for future in list(futures.keys()):
                            future.cancel()
                        pool.shutdown(wait=False, cancel_futures=True)
                    else:
                        pool.shutdown(wait=True, cancel_futures=False)

                # Summary
                self._log("\n" + "="*70)
                self._log(
                    f"Analysis Complete: ✓ Success: {stats.successful} | ⊘ Skipped: {stats.skipped} | ✗ Failed: {stats.failed}")
                self._log(
                    "Structured failure stats: "
                    f"token_limit={structured_events.get(FAILURE_TOKEN_LIMIT, 0)}, "
                    f"upload_failed={structured_events.get(FAILURE_UPLOAD_FAILED, 0)}, "
                    f"fallback_failed={structured_events.get(FAILURE_FALLBACK_FAILED, 0)}, "
                    f"key_rotated={structured_events.get(FAILURE_KEY_ROTATED, 0)}"
                )
                try:
                    report_path = write_csv_report(
                        output_dir=output_dir, rows=report_rows)
                    self._log(f"Run report: {report_path}")
                except Exception as exc:  # noqa: BLE001
                    self._log(f"⚠️ Failed to write run report CSV: {exc}")
                self._log("="*70)

            except (OSError, RuntimeError) as exc:
                self._log(f"❌ Fatal error: {str(exc)}")
            finally:
                try:
                    self._log("Running final run-scoped Gemini Files cleanup...")
                    cleanup_uploaded_files_for_created_map(
                        created_file_names_by_key, self._log)
                except Exception as exc:  # noqa: BLE001
                    self._log(f"Cleanup warning: {exc}")
                self.root.after(
                    0, lambda: self._set_buttons_state(running=False))

        self.worker = threading.Thread(target=worker, daemon=True)
        self.worker.start()

    def _analyze_pdf(
        self,
        api_pool: ApiKeyPool,
        pdf_path: Path,
        model: str,
        max_retries: int,
        output_dir: Path,
        todo_dir: Path,
        custom_prompt: str = "",
        overwrite: bool = False,
        image_quality: str = "MEDIUM",
        max_pdf_size_mb: int = 100,
        created_file_names_by_key: dict[str, set[str]] | None = None,
        created_lock: "threading.Lock | None" = None,
        event_counter: Counter[str] | None = None,
        event_lock: "threading.Lock | None" = None,
    ) -> AnalysisResult:
        """Analyze one PDF with staged pipeline: upload -> generate -> fallback -> persist -> cleanup."""

        result = AnalysisResult(
            file_name=pdf_path.name,
            file_path=str(pdf_path.resolve()),
            status="failed"
        )

        created_file_names_by_key = created_file_names_by_key or {}
        created_lock = created_lock or threading.Lock()
        event_counter = event_counter or Counter()
        event_lock = event_lock or threading.Lock()
        failure_reason = ""

        # Early exit if stop requested
        if self.stop_event.is_set():
            result.status = "stopped"
            result.error = "Processing stopped by user"
            return result

        try:
            output_path, prompt, requested_quality, skip_reason = self._stage_precheck(
                pdf_path=pdf_path,
                output_dir=output_dir,
                custom_prompt=custom_prompt,
                overwrite=overwrite,
                image_quality=image_quality,
                max_pdf_size_mb=max_pdf_size_mb,
            )
            if output_path is not None:
                result.output_path = str(output_path.resolve())
            if skip_reason:
                result.status = "skipped"
                result.error = skip_reason
                if "exceeds limit" in skip_reason:
                    self._log(f"⏭️ Skipped {pdf_path.name}: {skip_reason}")
                return result
            if output_path is None:
                raise FileError("Failed to build output path")

            current_quality = requested_quality
            retry_wait_scale = retry_wait_scale_for_pdf(pdf_path)
            rotation_count = 0
            max_rotation_count = max(1, api_pool.key_count())

            while True:
                current_key = api_pool.current_key() or ""
                if not current_key:
                    raise APIError("No valid API keys available.")

                client = None
                uploaded_file = None
                stage = "init"
                try:
                    try:
                        stage = "init_client"
                        client = genai.Client(api_key=current_key)
                    except Exception as exc:
                        raise APIError(
                            f"Failed to initialize Gemini client: {exc}") from exc

                    stage = "upload"
                    uploaded_file = self._stage_upload(
                        client=client,
                        api_pool=api_pool,
                        pdf_path=pdf_path,
                        max_retries=max_retries,
                        current_quality=current_quality,
                        current_key=current_key,
                        created_file_names_by_key=created_file_names_by_key,
                        created_lock=created_lock,
                    )

                    stage = "generate"
                    try:
                        analysis = self._stage_generate(
                            client=client,
                            api_pool=api_pool,
                            model=model,
                            prompt=prompt,
                            uploaded_file=uploaded_file,
                            current_quality=current_quality,
                            max_retries=max_retries,
                            wait_scale=retry_wait_scale,
                        )
                    except Exception as exc:
                        if not is_token_limit_error(str(exc)):
                            raise

                        self._record_structured_event(
                            event_counter, event_lock, FAILURE_TOKEN_LIMIT)
                        if current_quality != "LOW":
                            self._log(
                                "  ⚠️ Token limit error detected. Switching Image Quality to LOW and retrying.")
                            current_quality = "LOW"
                            continue

                        self._log(
                            "  ⚠️ Token limit persists at LOW quality. Falling back to front/middle/back text chunks.")
                        stage = "fallback"
                        try:
                            analysis = self._analyze_with_text_chunk_fallback(
                                client=client,
                                api_pool=api_pool,
                                model=model,
                                base_prompt=prompt,
                                pdf_path=pdf_path,
                                current_quality=current_quality,
                                max_retries=max_retries,
                                wait_scale=retry_wait_scale,
                            )
                            self._log(
                                "  ✅ Token-limit fallback applied: analyzed front/middle/back 80k chunks and merged result.")
                        except Exception:
                            self._record_structured_event(
                                event_counter, event_lock, FAILURE_FALLBACK_FAILED)
                            failure_reason = FAILURE_FALLBACK_FAILED
                            raise

                    stage = "persist"
                    self._stage_persist(output_path=output_path,
                                        pdf_path=pdf_path, analysis=analysis)

                    result.status = "ok"
                    self._log(f"✅ Analysis complete for {pdf_path.name}")
                    break

                except Exception as exc:
                    if stage == "upload":
                        self._record_structured_event(
                            event_counter, event_lock, FAILURE_UPLOAD_FAILED)
                        upload_reason = classify_upload_error(str(exc))
                        if not failure_reason:
                            failure_reason = upload_reason

                        if is_upload_fallback_candidate(upload_reason):
                            self._log(
                                "  ⚠️ Upload failed after retry; switching to text extraction fallback.")
                            try:
                                analysis = self._analyze_with_text_chunk_fallback(
                                    client=client,
                                    api_pool=api_pool,
                                    model=model,
                                    base_prompt=prompt,
                                    pdf_path=pdf_path,
                                    current_quality=current_quality,
                                    max_retries=max_retries,
                                    wait_scale=retry_wait_scale,
                                )
                                self._log(
                                    "  ✅ Upload fallback applied: analyzed front/middle/back 80k chunks and merged result.")
                                failure_reason = ""
                                stage = "persist"
                                self._stage_persist(output_path=output_path,
                                                    pdf_path=pdf_path, analysis=analysis)
                                result.status = "ok"
                                self._log(f"✅ Analysis complete for {pdf_path.name}")
                                break
                            except Exception:
                                self._record_structured_event(
                                    event_counter, event_lock, FAILURE_FALLBACK_FAILED)
                                failure_reason = FAILURE_FALLBACK_FAILED
                                raise

                    if is_token_limit_error(str(exc)) and not failure_reason:
                        failure_reason = FAILURE_TOKEN_LIMIT

                    if should_rotate_api_key(str(exc)) and api_pool.invalidate_key(current_key):
                        self._record_structured_event(
                            event_counter, event_lock, FAILURE_KEY_ROTATED)
                        rotation_count += 1
                        self._log(
                            "  Key-related failure detected; switching to next key and retrying this PDF.")
                        if rotation_count >= max_rotation_count or api_pool.key_count() == 0:
                            raise APIError("All API keys exhausted after rotation.")
                        current_quality = requested_quality
                        continue
                    raise

                finally:
                    self._stage_cleanup_uploaded(client=client,
                                                uploaded_file=uploaded_file)

        except (IOError, ValueError, RuntimeError) as exc:
            result.error = str(exc)
            result.status = "failed"
            result.failure_reason = failure_reason or (
                FAILURE_TOKEN_LIMIT if is_token_limit_error(str(exc)) else "failed"
            )
            self._log(f"❌ Analysis failed for {pdf_path.name}: {exc}")

            # Copy failed PDF to todo folder for manual review (unless cancelled)
            if not self.stop_event.is_set() and todo_dir:
                try:
                    import shutil
                    shutil.copy2(pdf_path, todo_dir / pdf_path.name)
                    self._log(f"  -> Copied to todo: {todo_dir / pdf_path.name}")
                except Exception as copy_exc:
                    self._log(f"  ⚠️ Failed to copy to todo: {copy_exc}")

        except (FileError, APIError, RunCancelled, KeyboardInterrupt) as exc:
            # Handle custom exceptions and user interruption
            result.error = str(exc)
            result.status = "failed" if not isinstance(
                exc, (KeyboardInterrupt, RunCancelled)) else "stopped"
            if result.status == "failed":
                result.failure_reason = failure_reason or (
                    FAILURE_TOKEN_LIMIT if is_token_limit_error(str(exc)) else "failed"
                )

            if isinstance(exc, (KeyboardInterrupt, RunCancelled)):
                self._log(f"⏹️ Processing stopped for {pdf_path.name}")
            else:
                self._log(f"❌ {type(exc).__name__}: {exc}")

            # Copy failed PDF to todo folder ONLY for actual errors (not cancellation)
            if not isinstance(exc, (KeyboardInterrupt, RunCancelled)) and not self.stop_event.is_set() and todo_dir:
                try:
                    import shutil
                    shutil.copy2(pdf_path, todo_dir / pdf_path.name)
                    self._log(
                        f"  -> Copied to todo: {todo_dir / pdf_path.name}")
                except Exception as copy_exc:
                    self._log(f"  ⚠️ Failed to copy to todo: {copy_exc}")

        except Exception as exc:
            # Catch all unexpected exceptions
            result.error = f"Unexpected error: {type(exc).__name__}: {exc}"
            result.status = "failed"
            result.failure_reason = failure_reason or (
                FAILURE_TOKEN_LIMIT if is_token_limit_error(str(exc)) else "failed"
            )
            self._log(f"❌ Unexpected error for {pdf_path.name}: {exc}")

            # Only copy to todo if not cancelled
            if not self.stop_event.is_set() and todo_dir:
                try:
                    import shutil
                    shutil.copy2(pdf_path, todo_dir / pdf_path.name)
                except Exception:
                    pass

        return result

    def run(self) -> None:
        """Start the GUI event loop."""
        self.root.mainloop()


# ============================================================================
# Main Entry Point
# ============================================================================

def main() -> None:
    """Main entry point."""
    app = GeminiPdfAnalyzerGui()
    app.run()


if __name__ == "__main__":
    main()
