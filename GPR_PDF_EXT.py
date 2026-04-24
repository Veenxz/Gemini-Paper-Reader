"""Gemini Paper Reader (GPR).

Desktop application for batch PDF summarization with Google Gemini.
The application includes three layers:
- configuration and defaults
- processing pipeline and API integration
- GUI controls with background worker threads

Typical flow:
1. Provide API key (input box, env var, file, or .env fallback)
2. Select input/output folders and processing settings
3. Run batch summarization and optional post-processing analysis
"""

import ctypes
import csv
from datetime import datetime
import hashlib
import io
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from dataclasses import dataclass, field
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk
from typing import Callable, Iterable
from gpr_shared_core import (
    CoreCfg,
    ApiKeyPool as SharedApiKeyPool,
    RunCancelled as SharedRunCancelled,
    api_keys as core_api_keys,
    build_plan,
    build_cfg_defaults,
    dedupe_pdfs as core_dedupe_pdfs,
    dedupe_pdfs_keep_order as core_dedupe_keep_order,
    dry_preview_lines,
    find_pdfs as core_find_pdfs,
    norm_legacy_cfg,
    norm_img_res,
    norm_lang,
    read_skill_md,
    restore_cfg,
    resolve_subdir,
    ser_cfg,
    rotate_key as core_rotate_key,
    run_retry as core_run_retry,
    validate_dirs,
    write_dry_csv,
)

from pypdf import PdfReader
import google.genai as genai
import pypdfium2 as pdfium
import pytesseract
from PIL import Image
from gpr_postprocess import (
    PostProcessChatSession,
    POSTPROCESS_DEFAULT_FIELDS,
    POSTPROCESS_STRUCTURED_FIELDS,
    _run_with_quota_retry,
    _normalize_postprocess_selected_fields,
    build_postprocess_analysis_context,
    collect_md_summary_records,
    extract_extended_summary_metadata,
    filter_postprocess_records,
    read_csv_rows,
    split_postprocess_analysis_context_chunks,
    run_post_process_pipeline,
    wait_with_cancel,
)

# Application configuration model
@dataclass(frozen=True)
class AppConfig:
    """Centralized application configuration for improved maintainability."""

    # Directory defaults
    INPUT_DIR: str = "PDFs"
    OUTPUT_DIR: str = "outputs"
    TODO_DIR: str = "todo"
    IMAGE_OUTPUT_DIR: str = "Img"

    # API defaults
    DEFAULT_MODEL: str = "gemini-3.1-flash-lite-preview"
    DEFAULT_LANGUAGE: str = "zh"

    # Processing limits
    MAX_CHARS_DEFAULT: int = 250000
    MAX_READ_PAGES: int = 150
    MAX_RETRIES_DEFAULT: int = 3
    FILE_DELAY_SECONDS_DEFAULT: int = 1
    PARALLEL_WORKERS_DEFAULT: int = 1
    RECURSIVE_DEFAULT: bool = True
    OVERWRITE_DEFAULT: bool = False
    ENABLE_RESUME_DEFAULT: bool = False
    USE_SKILL_CONTEXT_DEFAULT: bool = True
    EXPORT_PDF_IMAGES_DEFAULT: bool = False
    ANALYZE_WITH_IMAGES_DEFAULT: bool = False
    DRY_RUN_DEFAULT: bool = False
    PROMPT_SECTION_VISIBLE_DEFAULT: bool = True
    RETRY_MAX_SECONDS: int = 180  # Cap excessive waits
    FILENAME_MAX_LEN: int = 180  # Windows filename limit buffer
    TEXT_TRUNCATE_RATIO: float = 0.7  # Keep 70% for sentence detection
    MIN_EMBEDDED_IMAGE_BYTES: int = 10 * 1024  # Ignore tiny decorative assets
    
    # Text processing and payload optimization
    TEXT_HEAD_PROPORTION: float = 0.65  # Head portion when preserving head+tail context
    TEXT_EMERGENCY_TRIM_RATIO: float = 0.85  # Emergency trim when payload still exceeds limit
    OCR_RENDER_SCALE: float = 2.0  # OCR page rendering scale for text extraction
    CHECKPOINT_FLUSH_EVERY: int = 10  # Persist checkpoint every N processed files
    
    # UI and display scaling
    STANDARD_SCREEN_DPI: float = 96.0  # Standard screen DPI baseline
    UI_SCALING_MAX: float = 2.0  # Maximum UI scaling cap for HiDPI displays

    # Post-process defaults
    POST_PROCESS_DEFAULT_SUBDIR: str = "post"
    POST_PROCESS_DEFAULT_MIN_SCORE: str = "6"
    POST_PROCESS_DEFAULT_TOP_N: str = "100"
    POST_PROCESS_MAX_CHARS_DEFAULT: int = 200000
    POST_PROCESS_CONTEXT_MAX_CHARS: int = 200000
    POST_PROCESS_CHUNK_COMPRESSION_TARGET: int = 800
    POST_PROCESS_ASK_OUTPUT_MD_DEFAULT: bool = True  # Default for Ask->MD toggle

    # Image processing and payload optimization
    GEMINI_IMAGE_REDUCTION_LIMIT: int = 10  # Maximum embedded images to include in request
    GEMINI_IMAGE_TARGET_DPI: int = 150  # Target DPI for image compression
    GEMINI_IMAGE_TOTAL_BYTES_LIMIT: int = 8 * 1024 * 1024  # Max total bytes for all images
    GEMINI_TEXT_NO_TRUNCATE_SHARE: float = 0.2  # Min text proportion threshold for image optimization
    PDF_IMAGE_EXPORT_WRITE_LIMIT: int = 100  # Max images to write to disk per PDF
    IMAGE_INPUT_RESOLUTION_CHOICES: tuple = ("LOW", "MEDIUM", "HIGH")
    DEFAULT_IMAGE_INPUT_RESOLUTION: str = "MEDIUM"

    # Available models
    MODELS: tuple = (
        "gemini-3-flash-preview",
        "gemini-3.1-flash-lite-preview",
        "gemma-4-31b-it",
        "gemma-4-26b-a4b-it",
        "gemini-2.5-flash",
        "gemini-2.5-flash-lite",
    )
    LANGUAGE_CHOICES: tuple = ("en", "zh")
    LANGUAGE_CODES: dict = None  # Initialized in singleton factory

    def __post_init__(self):
        # Derived mappings are initialized at module scope.
        pass


# Backward-compatible aliases and global constants

CONFIG = AppConfig()
object.__setattr__(
    CONFIG,
    "LANGUAGE_CODES",
    {"en": "en", "zh": "zh", "English": "en", "Chinese": "zh"},
)

# Backward-compatible aliases for configuration values
DEFAULT_INPUT_DIR_NAME = CONFIG.INPUT_DIR
DEFAULT_OUTPUT_DIR_NAME = CONFIG.OUTPUT_DIR
DEFAULT_TODO_DIR_NAME = CONFIG.TODO_DIR
DEFAULT_MODEL = CONFIG.DEFAULT_MODEL
DEFAULT_OUTPUT_LANGUAGE_LABEL = CONFIG.DEFAULT_LANGUAGE
DEFAULT_MAX_CHARS_GUI = CONFIG.MAX_CHARS_DEFAULT
DEFAULT_MAX_RETRIES_GUI = CONFIG.MAX_RETRIES_DEFAULT
DEFAULT_FILE_DELAY_SECONDS = CONFIG.FILE_DELAY_SECONDS_DEFAULT
DEFAULT_PARALLEL_WORKERS_GUI = CONFIG.PARALLEL_WORKERS_DEFAULT
DEFAULT_RECURSIVE = CONFIG.RECURSIVE_DEFAULT
DEFAULT_OVERWRITE = CONFIG.OVERWRITE_DEFAULT
DEFAULT_ENABLE_RESUME = CONFIG.ENABLE_RESUME_DEFAULT
MODEL_CHOICES = CONFIG.MODELS
OUTPUT_LANGUAGE_CODE_BY_LABEL = CONFIG.LANGUAGE_CODES

POST_PROCESS_DEFAULT_SUBDIR = CONFIG.POST_PROCESS_DEFAULT_SUBDIR
POST_PROCESS_DEFAULT_MIN_SCORE = CONFIG.POST_PROCESS_DEFAULT_MIN_SCORE
POST_PROCESS_DEFAULT_TOP_N = CONFIG.POST_PROCESS_DEFAULT_TOP_N
POST_PROCESS_MAX_CHARS_DEFAULT = CONFIG.POST_PROCESS_MAX_CHARS_DEFAULT
POST_PROCESS_CONTEXT_MAX_CHARS = CONFIG.POST_PROCESS_CONTEXT_MAX_CHARS
POST_PROCESS_CHUNK_COMPRESSION_TARGET = CONFIG.POST_PROCESS_CHUNK_COMPRESSION_TARGET
POST_PROCESS_ASK_OUTPUT_MD_DEFAULT = CONFIG.POST_PROCESS_ASK_OUTPUT_MD_DEFAULT

# Backward-compatible aliases for image processing parameters
GEMINI_IMAGE_REDUCTION_LIMIT = CONFIG.GEMINI_IMAGE_REDUCTION_LIMIT
GEMINI_IMAGE_TARGET_DPI = CONFIG.GEMINI_IMAGE_TARGET_DPI
GEMINI_IMAGE_TOTAL_BYTES_LIMIT = CONFIG.GEMINI_IMAGE_TOTAL_BYTES_LIMIT
GEMINI_TEXT_NO_TRUNCATE_SHARE = CONFIG.GEMINI_TEXT_NO_TRUNCATE_SHARE
PDF_IMAGE_EXPORT_WRITE_LIMIT = CONFIG.PDF_IMAGE_EXPORT_WRITE_LIMIT
IMAGE_INPUT_RESOLUTION_CHOICES = CONFIG.IMAGE_INPUT_RESOLUTION_CHOICES
DEFAULT_IMAGE_INPUT_RESOLUTION = CONFIG.DEFAULT_IMAGE_INPUT_RESOLUTION


# Prompt templates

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


SKILL_PROMPT = ""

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

POST_PROCESS_SECOND_PASS_PROMPT = (
    "--- CLEAR CONTEXT START ---\n"
    "Role: You are an experienced academic researcher focused on "
    "research related to facile synthesis of hyaluronic acid based dynamic hydrogels for heterogeneous tissue substitutes.\n"
    "Goal: \n"
    "Output language: Chinese.\n"
    "\n"
    "Hard constraints:\n"
    "1) Use only information present in the CSV context; do not fabricate facts.\n"
    "2) [pdf_source] must be the original PDF path ending with .pdf.\n"
    "3) Never use [md_path] as [pdf_source].\n"
    "4) Reasons must be concise and specific (method, mechanism, transferability, or novelty).\n"
    "5) Each paper can only be selected once among groups.\n"
    "\n"
    "Workflow:\n"
    "Preparing, read, study, and analysis all informations.\n"
    "Step A. Rank papers by topic_match(40%), method_relevance(20%), quality_of_paper(20%), and novelty_for_project(20%).\n"
    "Step B. Build three groups: Top 20 must-read, Top 10 medium-score high-novelty, Top 5 low-score inspiring methods.\n"
    "Step C. Aggregate cross-paper insights into themes, differences, gaps, mechanistic hypotheses, and experiments.\n"
    "\n"
    "Output format (Markdown, keep section titles exactly):\n"
    "## 1) Top 20 Must-Read\n"
    "- Table columns: Rank | Title | Score | Why Selected | Additional Notes |\n"
    "\n"
    "## 2) Top 10 Medium Score + High Novelty\n"
    "- Use same table format.\n"
    "\n"
    "## 3) Top 5 Low Score but Inspiring Methods\n"
    "- Use same table format.\n"
    "\n"
    "## 4) Cross-Paper Synthesis\n"
    "- Common themes (3-8 bullets)\n"
    "- Key differences (3-8 bullets)\n"
    "- Research gaps (3-8 bullets)\n"
    "- Promising directions (3-8 bullets)\n"
    "\n"
    "## 5) Mechanistic_Hypothesis\n"
    "- 2-5 hypotheses; each includes: hypothesis | supporting evidence | falsification test.\n"
    "\n"
    "## 6) Experiment_Suggestions\n"
    "- 8-12 actionable experiments; each includes: objective | key variables | expected readout | risk.\n"
    "\n"
    "## 7) Topic_Tags\n"
    "- 8-20 short normalized tags.\n"
    "\n"
    "## 8) Inspiring Thinking\n"
    "- 5-10 ideas or approaches that could be applied to the project.\n"
    "\n"
)

POST_PROCESS_PROMPT_PRESETS: dict[str, str] = {
    "Preset 1 - Current Default": POST_PROCESS_SECOND_PASS_PROMPT,
    "Preset 2 - Copy Script": (
        "Give me a bash script to copy selected papers:"
        "Top 20 related must-read papers + Top 10 medium score but high novelty papers + Top 5 low score but inspiring methods papers"
        "to current dir based on the [pdf_source] links."
        "and also give me a bash script to copy the [md_path] links."
    ),
    "Preset 3 - Deep Analysis": (
        "Based on the input informations, give me a detailed analysis of the current research landscape."
        "Give me promising research directions, and how the project can fill the research gaps."
        "Give me the protetial applications of the research, and the future research trends in this field."
    ),
    "Preset 4 - Mechanism Focus": (
        "Focus on mechanism-level insights for dynamic/covalent-reversible hydrogel behavior. "
        "Prioritize HA chemistry compatibility, kinetics profile, and transferability to practical lab conditions. "
        "Provide mechanistic hypothesis, key evidence, and 10 experiment suggestions. Output language Chinese."
    ),
    "Preset 5 - Lab Action Plan": (
        "Generate a 4-week lab action plan based on Top 20 / Top 10 / Top 5 papers: "
        "week-by-week goals, required materials, risks, validation checklist, and expected outputs. "
        "List [pdf_source] and [md_path] for each planned task. Output language Chinese."
    ),
}

POST_PROCESS_PROMPT_PRESET_DEFAULT_LABEL = "Preset 1 - Current Default"


MAIN_PROMPT_PRESETS: dict[str, str] = {
    "Academic Paper": (
        "Analyze this academic paper and output: summary, key points, important numbers, method and evidence quality, limitations, and future directions."
    ),
    "Technical Doc": (
        "Analyze this technical document and output: architecture overview, interfaces/APIs, setup requirements, troubleshooting notes, and operational risks."
    ),
    "Business Report": (
        "Analyze this business report and output: executive summary, core metrics, risks, opportunities, recommendations, and expected impact."
    ),
    "Patent": (
        "Analyze this patent and output: invention overview, claim scope, novelty points, implementation examples, and commercial implications."
    ),
}


# Post-process panel layout constants (UI layout should remain outside AppConfig)
POST_PANEL_TITLE = "Post Process"
POST_PANEL_GEOMETRY = "980x720"
POST_PANEL_MIN_WIDTH = 760
POST_PANEL_MIN_HEIGHT = 560
POST_PANEL_PADDING = 12
POST_PANEL_ROW_PADY = 6
POST_PANEL_SECOND_FRAME_PADDING = 8
POST_PANEL_SECOND_PROMPT_HEIGHT = 5
POST_PANEL_LOG_HEIGHT = 20
POST_PANEL_BUTTON_PADX = 8


# UI styling and layout constants
UI_WINDOW_TITLE = "Gemini PDF Reader"
UI_WINDOW_GEOMETRY = "980x880"
UI_WINDOW_MIN_WIDTH = 600
UI_WINDOW_MIN_HEIGHT = 700
UI_QUEUE_POLL_MS = 150

UI_FONT_FAMILY = "Segoe UI"
UI_FONT_TITLE_FAMILY = "Segoe UI Semibold"
UI_FONT_MONO_FAMILY = "Consolas"
UI_FONT_SIZE = 12
UI_FONT_INPUT_SIZE = 14

UI_COLOR_APP_BG = "#eef3f9"
UI_COLOR_CARD_BG = "#ffffff"
UI_COLOR_TEXT = "#1f2937"
UI_COLOR_TITLE = "#0f172a"
UI_COLOR_HINT = "#475569"
UI_COLOR_ACCENT = "#0ea5e9"
UI_COLOR_ACCENT_ACTIVE = "#0284c7"
UI_COLOR_ACCENT_DISABLED = "#94a3b8"
UI_COLOR_PROMPT_BG = "#f8fafc"
UI_COLOR_PROMPT_TEXT = "#0f172a"
UI_COLOR_LOG_BG = "#0b1220"
UI_COLOR_LOG_TEXT = "#e2e8f0"
UI_COLOR_PROGRESS_BLUE = "#2563eb"

UI_PADDING_MAIN = 14
UI_PADDING_CARD = 12
UI_PADDING_ROW = 6
UI_PADDING_BUTTON_X = 8
UI_PADDING_BUTTON_Y = 4
UI_ENTRY_PADDING = 6
UI_COMBOBOX_PADDING = 5
UI_BUTTON_PADDING = (14, 8)
UI_PROMPT_HEIGHT = 8
UI_LOG_HEIGHT = 18
UI_BORDER_WIDTH = 1
DEFAULT_PROMPT_SECTION_VISIBLE = CONFIG.PROMPT_SECTION_VISIBLE_DEFAULT
UI_PROMPT_HEADER_TITLE = "Prompt"
UI_PROMPT_RESET_BUTTON_TEXT = "Reset Prompt"
UI_PROMPT_HIDE_BUTTON_TEXT = "Hide"
UI_PROMPT_SHOW_BUTTON_TEXT = "Show"
DEFAULT_USE_SKILL_CONTEXT = CONFIG.USE_SKILL_CONTEXT_DEFAULT
DEFAULT_EXPORT_PDF_IMAGES = CONFIG.EXPORT_PDF_IMAGES_DEFAULT
DEFAULT_ANALYZE_WITH_IMAGES = CONFIG.ANALYZE_WITH_IMAGES_DEFAULT
DEFAULT_IMAGE_OUTPUT_DIR_NAME = CONFIG.IMAGE_OUTPUT_DIR
MIN_EMBEDDED_IMAGE_BYTES = CONFIG.MIN_EMBEDDED_IMAGE_BYTES
UI_USE_SKILL_CONTEXT_TEXT = "Use Skill Context"
UI_EXPORT_PDF_IMAGES_TEXT = "Export PDF Images"
UI_ANALYZE_WITH_IMAGES_TEXT = "Analyze With Images"
UI_TEST_API_PROMPT = "Reply with exactly: API_OK"
UI_PROMPT_SECTION_HINT = "Prompt will be used as the scoring rubric and summary requirement."

GEMINI_SUPPORTED_IMAGE_MIME_TYPES = {
    "image/bmp", "image/jpeg", "image/png", "image/webp"}


# Pre-compiled regex patterns for performance (used in hot path functions)
_RETRY_SECONDS_PATTERN = re.compile(
    r"retry\s+in\s+([0-9]+(?:\.[0-9]+)?)\s*s", re.IGNORECASE)
_RETRY_AFTER_PATTERN = re.compile(
    r"Retry-After['\"]?\s*:\s*['\"]?([0-9]+)", re.IGNORECASE)
_RETRY_DELAY_JSON_PATTERN = re.compile(
    r"retryDelay['\"]?\s*:\s*['\"]?([0-9]+)", re.IGNORECASE)
_SCORE_PATTERN = re.compile(
    r"(?im)^\s*(?:[-*]\s*)?\**score\**\s*[:：]\s*([0-9]+(?:\.[0-9]+)?)\s*(?:/[0-9]+)?")
_JSON_SCORE_PATTERN = re.compile(
    r'"score"\s*:\s*([0-9]+(?:\.[0-9]+)?)', re.IGNORECASE)
_TAGS_PATTERN = re.compile(
    r"(?im)^\s*(?:[-*]\s*)?\**topic[_\s-]*tags\**\s*[:：]\s*(.+)$")
_JSON_TAGS_PATTERN = re.compile(
    r'"topic[_\s-]*tags"\s*:\s*\[(.*?)\]', re.IGNORECASE | re.DOTALL)
_SUMMARY_PATTERN = re.compile(
    r"(?im)^\s*(?:[-*]\s*)?\**summary\**\s*[:：]\s*(.*)$")
_FIELD_PATTERN = re.compile(
    r"(?im)^\s*(?:[-*]\s*)?\**([A-Za-z_\s-]+)\**\s*[:：]")
_JSON_FIELD_PATTERN_TEMPLATE = r'"{field}"\s*:\s*\[(.*?)\]'
_FIELD_LINE_PATTERN = re.compile(
    r"(?im)^\s*(?:[-*]\s*)?\**([A-Za-z_\s-]+)\**\s*[:：]\s*(.*)$")
_JSON_SUMMARY_PATTERN = re.compile(
    r'"summary"\s*:\s*"(.*?)"', re.IGNORECASE | re.DOTALL)
_REFERENCE_HEADING_PATTERN = re.compile(
    r"^\s*(?:#{1,6}\s*)?(?:\d+[.)]\s*)?"
    r"(?:references?|bibliography|works\s+cited|literature\s+cited|参考文献|引用文献)"
    r"\s*[:：]?\s*$",
    re.IGNORECASE,
)

SUMMARY_METADATA_KEY_STARTERS = {
    "score",
    "topic match",
    "quality of paper",
    "method relevance",
    "novelty for project",
    "authors",
    "institution",
    "year",
    "publication",
    "topic_tags",
    "topic tags",
    "summary",
    "key_points",
    "key points",
    "important_numbers",
    "important numbers",
    "action_items",
    "action items",
    "limitations and critical",
    "innovation matrix",
    "experimental design",
    "potential citation spot",
    "critical questions",
    "charts",
    "charts insight",
    "figure insight",
    "synthesis complexity",
    "chemical route",
    "kinetics profile",
    "biocompatibility",
    "lab warning",
    "application and future direction",
    "mind map of whole paper",
    "mind map",
    "abstract",
    "conclusion",
    "research question",
    "main findings",
    "research outputs",
    "explanation",
}

def normalize_image_input_resolution_label(label: str) -> str:
    """Normalize image resolution labels to canonical LOW/MEDIUM/HIGH values."""
    return norm_img_res(
        label,
        allowed_choices=CONFIG.IMAGE_INPUT_RESOLUTION_CHOICES,
        default=CONFIG.DEFAULT_IMAGE_INPUT_RESOLUTION,
    )


# Failure reason codes
REASON_OCR_MISSING = "ocr_missing"
REASON_PDF_DAMAGED = "pdf_damaged"
REASON_QUOTA_LIMIT = "quota_limit"
REASON_NETWORK_ERROR = "network_error"
REASON_MODEL_EMPTY = "model_empty"
REASON_PDF_NO_TEXT = "pdf_no_text"
REASON_OUTPUT_EXISTS = "output_exists"
REASON_CHECKPOINT_DONE = "checkpoint_done"
REASON_REPORT_PARSE_ERROR = "report_parse_error"
REASON_TASK_TIMEOUT = "task_timeout"
REASON_OTHER = "other"

# Resolve icon path for both source run and PyInstaller bundle.
_base_path = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
APP_ICON_PATH = _base_path / "G.ico"


def default_pdf_dir() -> Path:
    return (Path.cwd() / DEFAULT_INPUT_DIR_NAME).resolve()


def default_output_dir() -> Path:
    return resolve_subdir(DEFAULT_INPUT_DIR_NAME, DEFAULT_OUTPUT_DIR_NAME)


def default_todo_dir() -> Path:
    return resolve_subdir(DEFAULT_INPUT_DIR_NAME, DEFAULT_TODO_DIR_NAME)


def default_image_output_dir() -> Path:
    return resolve_subdir(DEFAULT_INPUT_DIR_NAME, DEFAULT_IMAGE_OUTPUT_DIR_NAME)


def parse_input_roots(raw_text: str) -> list[Path]:
    """Parse comma-separated input directories from the GUI field."""
    parts = [part.strip() for part in re.split(
        r"[\n,]+", raw_text) if part.strip()]
    roots: list[Path] = []
    seen: set[str] = set()
    for part in parts:
        root = Path(part).expanduser().resolve()
        normalized = str(root).lower()
        if normalized in seen:
            continue
        seen.add(normalized)
        roots.append(root)
    return roots


def build_root_output_dir(
        base_output_dir: Path,
        root: Path,
        multiple_roots: bool,
        assigned_names: set[str] | None = None,
) -> Path:
    """Keep outputs separated per input root when multiple roots are processed."""
    if not multiple_roots:
        return base_output_dir
    root_name = sanitize_filename_part(root.name or root.drive or "root")
    if assigned_names is None:
        assigned_names = set()
    candidate = base_output_dir / root_name
    if root_name not in assigned_names:
        assigned_names.add(root_name)
        return candidate
    index = 2
    while True:
        indexed_candidate = base_output_dir / f"{root_name}_{index}"
        if f"{root_name}_{index}" not in assigned_names:
            assigned_names.add(f"{root_name}_{index}")
            return indexed_candidate
        index += 1


# Data structures and exceptions

@dataclass
class PdfResult:
    path: Path
    output_path: Path
    status: str
    error: str | None = None
    reason: str | None = None
    input_bytes_to_model: int = 0


@dataclass
class PdfEmbeddedImage:
    page_number: int
    image_index: int
    name: str
    data: bytes
    mime_type: str
    path: Path | None = None


@dataclass
class ProcessingStats:
    """Statistics for a processing run."""
    start_time: float
    end_time: float = 0.0
    total_files: int = 0
    total_input_bytes: int = 0
    model_input_files: int = 0
    success_count: int = 0
    skipped_count: int = 0
    failed_count: int = 0
    total_chars: int = 0

    @property
    def elapsed_seconds(self) -> float:
        return self.end_time - self.start_time if self.end_time > 0 else 0.0

    @property
    def formatted_elapsed(self) -> str:
        secs = self.elapsed_seconds
        mins, secs = divmod(int(secs), 60)
        return f"{mins}m {secs}s" if mins > 0 else f"{secs}s"

    @property
    def formatted_input_size(self) -> str:
        if self.model_input_files <= 0:
            return "0 B"
        return format_bytes(self.total_input_bytes // self.model_input_files)

    @property
    def avg_chars_per_file(self) -> int:
        if self.success_count > 0:
            return self.total_chars // self.success_count
        return 0


# Post-Process panel state management
@dataclass
class PostProcessLibSessionState:
    """Grouped state for the library-upload based analysis workflow."""

    client: object | None = None  # genai.Client instance
    model: str = ""  # Model name for lib analysis
    chat: object | None = None  # Chat session for multi-turn conversation
    uploaded_file: object | None = None  # Uploaded file object

    def reset(self) -> None:
        """Clear lib analysis session state."""
        self.client = None
        self.model = ""
        self.chat = None
        self.uploaded_file = None


@dataclass
class PostProcessPanelState:
    """Encapsulates the minimal runtime state for a single Post Process panel."""

    running: bool = False
    session: "PostProcessChatSession | None" = None
    ask_output_md: bool = CONFIG.POST_PROCESS_ASK_OUTPUT_MD_DEFAULT
    lib: PostProcessLibSessionState = field(default_factory=PostProcessLibSessionState)

    def reset_session(self) -> None:
        """Clear session state (used on Reset button)."""
        self.session = None
        self.running = False
        self.ask_output_md = CONFIG.POST_PROCESS_ASK_OUTPUT_MD_DEFAULT

    def reset_lib_session(self) -> None:
        """Clear lib analysis session state."""
        self.lib.reset()

    @property
    def lib_client(self) -> object | None:
        return self.lib.client

    @lib_client.setter
    def lib_client(self, value: object | None) -> None:
        self.lib.client = value

    @property
    def lib_model(self) -> str:
        return self.lib.model

    @lib_model.setter
    def lib_model(self, value: str) -> None:
        self.lib.model = value

    @property
    def lib_chat(self) -> object | None:
        return self.lib.chat

    @lib_chat.setter
    def lib_chat(self, value: object | None) -> None:
        self.lib.chat = value

    @property
    def lib_uploaded_file(self) -> object | None:
        return self.lib.uploaded_file

    @lib_uploaded_file.setter
    def lib_uploaded_file(self, value: object | None) -> None:
        self.lib.uploaded_file = value


@dataclass
class PostProcessPanelContext:
    """UI and runtime references for one Post Process panel instance."""
    panel: tk.Toplevel
    log_box: scrolledtext.ScrolledText
    progress_bar: ttk.Progressbar
    progress_var: tk.DoubleVar
    progress_percent_var: tk.StringVar
    progress_count_var: tk.StringVar
    second_prompt_text: scrolledtext.ScrolledText
    prompt_preset_var: tk.StringVar
    md_dir_var: tk.StringVar
    post_output_dir_var: tk.StringVar
    min_score_var: tk.StringVar
    top_n_var: tk.StringVar
    max_chars_var: tk.StringVar
    merged_csv_var: tk.StringVar
    second_pass_model_var: tk.StringVar
    post_stop_event: threading.Event
    analysis_state: PostProcessPanelState
    selected_post_fields: list[str]
    run_btn: ttk.Button | None = None
    field_select_btn: ttk.Button | None = None
    analyze_btn: ttk.Button | None = None
    ask_btn: ttk.Button | None = None
    reset_session_btn: ttk.Button | None = None
    clear_prompt_btn: ttk.Button | None = None
    ask_output_toggle_btn: ttk.Button | None = None
    stop_btn: ttk.Button | None = None


@dataclass(frozen=True)
class PostProcessInputs:
    """Validated inputs for the base post-process pipeline."""

    md_root: Path
    post_output_dir: Path
    min_score: float
    top_n: int


@dataclass(frozen=True)
class GeminiAnalysisInputs:
    """Validated inputs for the Gemini analysis entry point."""

    api_key: str
    csv_path: Path
    second_pass_model: str
    second_pass_prompt: str
    post_output_dir: Path
    max_retries: int
    max_chars: int


@dataclass(frozen=True)
class AskInputs:
    """Validated inputs for follow-up Ask turns."""

    second_pass_prompt: str
    post_output_dir: Path
    max_retries: int


ConfigManager = CoreCfg


# Input validation layer for GUI handlers

class InputValidator:
    """Centralized input validation for GUI to prevent silent failures."""

    @staticmethod
    def validate_api_key(api_key: str) -> tuple[bool, str]:
        """Validate Gemini API key format and length.

        Returns:
                (is_valid, error_message)
        """
        if not api_key or not api_key.strip():
            return False, "API key cannot be empty"
        key = api_key.strip()
        if len(key) < 10:
            return False, "API key appears too short (minimum ~39 characters)"
        if not key.replace("-", "").replace("_", "").isalnum():
            return False, "API key contains invalid characters (should be alphanumeric or dashes)"
        return True, ""

    @staticmethod
    def validate_directory(path_str: str, label: str = "Directory", allow_empty: bool = False) -> tuple[bool, str]:
        """Validate that a directory path exists and is readable.

        Returns:
                (is_valid, error_message)
        """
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
            # Check if readable
            if not os.access(path, os.R_OK):
                return False, f"{label} is not readable: {path}"
            return True, ""
        except Exception as e:  # noqa: BLE001
            return False, f"Error validating {label}: {e}"

    @staticmethod
    def validate_integer(value_str: str, field_name: str, min_value: int | None = None, max_value: int | None = None) -> tuple[bool, str, int | None]:
        """Validate and parse integer input.

        Returns:
                (is_valid, error_message, parsed_value)
        """
        if not value_str or not value_str.strip():
            return False, f"{field_name} cannot be empty", None

        try:
            value = int(value_str.strip())
        except ValueError:
            return False, f"{field_name} must be an integer (got: {value_str})", None

        if min_value is not None and value < min_value:
            return False, f"{field_name} must be >= {min_value} (got: {value})", None

        if max_value is not None and value > max_value:
            return False, f"{field_name} must be <= {max_value} (got: {value})", None

        return True, "", value

    @staticmethod
    def validate_float(value_str: str, field_name: str, min_value: float | None = None, max_value: float | None = None) -> tuple[bool, str, float | None]:
        """Validate and parse float input.

        Returns:
                (is_valid, error_message, parsed_value)
        """
        if not value_str or not value_str.strip():
            return False, f"{field_name} cannot be empty", None

        try:
            value = float(value_str.strip())
        except ValueError:
            return False, f"{field_name} must be a number (got: {value_str})", None

        if min_value is not None and value < min_value:
            return False, f"{field_name} must be >= {min_value} (got: {value})", None

        if max_value is not None and value > max_value:
            return False, f"{field_name} must be <= {max_value} (got: {value})", None

        return True, "", value

    @staticmethod
    def validate_csv_file(path_str: str, label: str = "CSV File") -> tuple[bool, str]:
        """Validate that a CSV file exists and is readable.

        Returns:
                (is_valid, error_message)
        """
        if not path_str:
            return False, f"{label} path cannot be empty"

        try:
            path = Path(path_str).expanduser().resolve()
            if not path.exists():
                return False, f"{label} not found: {path}"
            if not path.is_file():
                return False, f"{label} is not a file: {path}"
            if path.suffix.lower() != ".csv":
                return False, f"{label} must be a .csv file (got: {path.suffix})"
            if not os.access(path, os.R_OK):
                return False, f"{label} is not readable: {path}"
            return True, ""
        except Exception as e:  # noqa: BLE001
            return False, f"Error validating {label}: {e}"

    @staticmethod
    def validate_json_file(path_str: str, label: str = "JSON File") -> tuple[bool, str]:
        """Validate that a JSON file exists and is readable.

        Returns:
                (is_valid, error_message)
        """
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
        except Exception as e:  # noqa: BLE001
            return False, f"Error validating {label}: {e}"

    @staticmethod
    def validate_text_not_empty(text: str, field_name: str, min_length: int = 1) -> tuple[bool, str]:
        """Validate that text is not empty and meets minimum length.

        Returns:
                (is_valid, error_message)
        """
        if not text or not text.strip():
            return False, f"{field_name} cannot be empty"
        if len(text.strip()) < min_length:
            return False, f"{field_name} must be at least {min_length} characters"
        return True, ""

    @staticmethod
    def validate_multiple_directories(paths_text: str) -> tuple[bool, str, list[Path]]:
        """Validate comma/newline-separated directory paths OR single PDF file.

        Returns:
                (is_valid, error_message, parsed_paths)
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
    def validate_model(model: str) -> tuple[bool, str]:
        """Validate that model is in allowed list.

        Returns:
                (is_valid, error_message)
        """
        if not model or not model.strip():
            return False, "Model cannot be empty"
        model = model.strip()
        if model not in CONFIG.MODELS:
            return False, f"Unknown model: {model}. Must be one of: {', '.join(CONFIG.MODELS)}"
        return True, ""


def parse_post_process_inputs(
    md_dir_text: str,
    post_output_dir_text: str,
    min_score_text: str,
    top_n_text: str,
) -> tuple[bool, str, PostProcessInputs | None]:
    """Parse post-process inputs without UI side effects."""
    is_valid, error_msg = InputValidator.validate_directory(md_dir_text.strip(), "MD Directory")
    if not is_valid:
        return False, error_msg, None

    md_root = Path(md_dir_text.strip()).expanduser().resolve()
    post_output_dir = Path(post_output_dir_text.strip()).expanduser().resolve()

    is_valid, error_msg, min_score = InputValidator.validate_float(
        min_score_text.strip(), "Min Score", min_value=0.0, max_value=10.0
    )
    if not is_valid or min_score is None:
        return False, error_msg, None

    is_valid, error_msg, top_n = InputValidator.validate_integer(
        top_n_text.strip(), "Top N", min_value=0, max_value=1000
    )
    if not is_valid or top_n is None:
        return False, error_msg, None

    return True, "", PostProcessInputs(
        md_root=md_root,
        post_output_dir=post_output_dir,
        min_score=min_score,
        top_n=top_n,
    )


def parse_gemini_analysis_inputs(
    api_key_text: str,
    csv_path_text: str,
    model_text: str,
    prompt_text: str,
    post_output_dir_text: str,
    max_retries_text: str,
    max_chars_text: str,
) -> tuple[bool, str, GeminiAnalysisInputs | None]:
    """Parse Gemini analysis inputs without UI side effects."""
    try:
        api_keys = get_api_keys(api_key_text.strip(), allow_prompt=False)
    except ValueError as exc:
        return False, str(exc), None
    api_key = api_keys[0]

    is_valid, error_msg = InputValidator.validate_csv_file(csv_path_text.strip(), "Merged CSV")
    if not is_valid:
        return False, error_msg, None
    csv_path = Path(csv_path_text.strip()).expanduser().resolve()

    second_pass_model = model_text.strip()
    is_valid, error_msg = InputValidator.validate_model(second_pass_model)
    if not is_valid:
        return False, error_msg, None

    second_pass_prompt = prompt_text.strip()
    is_valid, error_msg = InputValidator.validate_text_not_empty(
        second_pass_prompt, "Gemini Analysis Prompt", min_length=5
    )
    if not is_valid:
        return False, error_msg, None

    post_output_dir = Path(post_output_dir_text.strip()).expanduser().resolve()

    is_valid, error_msg, max_retries = InputValidator.validate_integer(
        max_retries_text.strip(), "Max Retries", min_value=1, max_value=10
    )
    if not is_valid or max_retries is None:
        return False, error_msg, None

    is_valid, error_msg, max_chars = InputValidator.validate_integer(
        max_chars_text.strip(), "Max Chars", min_value=100, max_value=5_000_000
    )
    if not is_valid or max_chars is None:
        return False, error_msg, None

    return True, "", GeminiAnalysisInputs(
        api_key=api_key,
        csv_path=csv_path,
        second_pass_model=second_pass_model,
        second_pass_prompt=second_pass_prompt,
        post_output_dir=post_output_dir,
        max_retries=max_retries,
        max_chars=max_chars,
    )


def parse_ask_inputs(
    prompt_text: str,
    post_output_dir_text: str,
    max_retries_text: str,
) -> tuple[bool, str, AskInputs | None]:
    """Parse Ask follow-up inputs without UI side effects."""
    second_pass_prompt = prompt_text.strip()
    is_valid, error_msg = InputValidator.validate_text_not_empty(
        second_pass_prompt, "Ask Prompt", min_length=5
    )
    if not is_valid:
        return False, error_msg, None

    post_output_dir = Path(post_output_dir_text.strip()).expanduser().resolve()

    is_valid, error_msg, max_retries = InputValidator.validate_integer(
        max_retries_text.strip(), "Max Retries", min_value=1, max_value=10
    )
    if not is_valid or max_retries is None:
        return False, error_msg, None

    return True, "", AskInputs(
        second_pass_prompt=second_pass_prompt,
        post_output_dir=post_output_dir,
        max_retries=max_retries,
    )


RunCancelled = SharedRunCancelled


def classify_failure_reason(error_text: str) -> str:
    text = (error_text or "").lower()
    if not text:
        return REASON_OTHER
    if "tesseract executable not found" in text or "ocr dependencies are missing" in text:
        return REASON_OCR_MISSING
    if "gemini returned an empty response" in text or "empty response" in text:
        return REASON_MODEL_EMPTY
    if is_quota_error(text):
        return REASON_QUOTA_LIMIT
    if any(word in text for word in ("timeout", "timed out", "connection", "dns", "ssl", "network", "unreachable", "refused")):
        return REASON_NETWORK_ERROR
    if "no extractable text found" in text:
        return REASON_PDF_NO_TEXT
    pdf_damage_markers = (
        "malformed",
        "corrupt",
        "invalid pdf",
        "eof",
        "cannot read",
        "could not read",
        "xref",
        "trailer",
    )
    pdf_context_markers = ("pdf", ".pdf", "pdfreader", "reader.pages")
    if any(marker in text for marker in pdf_damage_markers) and any(marker in text for marker in pdf_context_markers):
        return REASON_PDF_DAMAGED
    return REASON_OTHER


def format_reason_label(reason: str | None) -> str:
    labels = {
        REASON_OCR_MISSING: "OCR Missing",
        REASON_PDF_DAMAGED: "PDF Damaged",
        REASON_QUOTA_LIMIT: "Quota Limit",
        REASON_NETWORK_ERROR: "Network Error",
        REASON_MODEL_EMPTY: "Model Empty Response",
        REASON_PDF_NO_TEXT: "PDF No Text",
        REASON_OUTPUT_EXISTS: "Output Exists",
        REASON_CHECKPOINT_DONE: "Checkpoint Done",
        REASON_REPORT_PARSE_ERROR: "Report Parse Error",
        REASON_TASK_TIMEOUT: "Task Timeout",
        REASON_OTHER: "Other",
    }
    return labels.get(reason or REASON_OTHER, "Other")


def build_pdf_key(pdf_path: Path) -> str:
    """Build a normalized cache key for a PDF file path (case-insensitive)."""
    return str(pdf_path.resolve()).lower()


def format_bytes(size_bytes: int) -> str:
    """Format byte counts using binary units."""
    size = max(0, int(size_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            if unit == "B":
                return f"{size} {unit}"
            return f"{size:.1f} {unit}"
        size /= 1024.0


def validate_directory_exists(path: Path, error_label: str = "Directory") -> bool:
    """Validate that a directory exists and is readable. Show error dialog if not.

    Args:
            path: Directory path to validate.
            error_label: Friendly name for error messages.

    Returns:
            True if directory exists and is valid, False otherwise.
    """
    if not path:
        messagebox.showerror("Invalid Path", f"{error_label} path is empty.")
        return False
    try:
        resolved = path.expanduser().resolve() if isinstance(
            path, Path) else Path(path).expanduser().resolve()
        if not resolved.exists():
            messagebox.showerror(
                "Invalid Path", f"{error_label} not found: {resolved}")
            return False
        if not resolved.is_dir():
            messagebox.showerror(
                "Invalid Path", f"{error_label} is not a directory: {resolved}")
            return False
        return True
    except Exception as exc:  # noqa: BLE001
        messagebox.showerror(
            "Invalid Path", f"Error validating {error_label}: {exc}")
        return False


def validate_csv_file_exists(csv_path: Path | str, error_label: str = "CSV File") -> bool:
    """Validate that a CSV file exists and is readable.

    Args:
            csv_path: File path to validate.
            error_label: Friendly name for error messages.

    Returns:
            True if file exists, False otherwise.
    """
    try:
        resolved = csv_path.expanduser().resolve() if isinstance(
            csv_path, Path) else Path(csv_path).expanduser().resolve()
        if not resolved.exists():
            messagebox.showerror(
                f"Invalid {error_label}", f"File not found: {resolved}")
            return False
        if not resolved.is_file():
            messagebox.showerror(
                f"Invalid {error_label}", f"Path is not a file: {resolved}")
            return False
        return True
    except Exception as exc:  # noqa: BLE001
        messagebox.showerror(f"Invalid {error_label}", str(exc))
        return False


def build_pdf_signature(pdf_path: Path) -> dict:
    stat = pdf_path.stat()
    return {"size": stat.st_size, "mtime": stat.st_mtime}


def build_run_signature(
        prompt: str,
        analyze_with_images: bool,
) -> dict:
    """Build the minimal fingerprint used by resume skip decisions."""
    return {
        "prompt_hash": hashlib.sha256(
            (prompt or "").encode("utf-8", errors="ignore")
        ).hexdigest(),
        "analyze_with_images": bool(analyze_with_images),
    }


def _infer_pdf_image_suffix(image_name: str) -> str:
    suffix = Path(image_name or "").suffix.lower()
    if suffix in {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff", ".webp", ".jp2"}:
        return suffix
    return ".png"


def _infer_pdf_image_mime_type(image_suffix: str) -> str:
    return {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".gif": "image/gif",
        ".bmp": "image/bmp",
        ".tif": "image/tiff",
        ".tiff": "image/tiff",
        ".webp": "image/webp",
        ".jp2": "image/jp2",
    }.get(image_suffix, "image/png")


def build_pdf_image_dir(base_image_output_dir: Path, pdf_path: Path) -> Path:
    stem = sanitize_filename_part(pdf_path.stem)
    parent_key = str(pdf_path.resolve().parent).lower().encode(
        "utf-8", errors="ignore")
    parent_hash = hashlib.sha1(parent_key).hexdigest()[:10]
    return base_image_output_dir / f"{stem}__{parent_hash}"


def resolve_image_output_dir(root: Path, image_output_path: str) -> Path:
    """Resolve and create the image export directory from GUI input."""
    image_text = image_output_path.strip()
    if not image_text:
        image_dir = (root / DEFAULT_IMAGE_OUTPUT_DIR_NAME).resolve()
    else:
        candidate = Path(image_text).expanduser()
        image_dir = (
            root / candidate).resolve() if not candidate.is_absolute() else candidate.resolve()
    image_dir.mkdir(parents=True, exist_ok=True)
    return image_dir


def extract_pdf_embedded_images(
        pdf_path: Path,
        max_pages: int | None = None,
        max_images: int | None = None,
) -> list[PdfEmbeddedImage]:
    """Extract embedded images from a PDF using pypdf page.images."""
    reader = PdfReader(str(pdf_path))
    page_limit = len(reader.pages) if max_pages is None else min(
        len(reader.pages), max_pages)
    images: list[PdfEmbeddedImage] = []
    for page_number, page in enumerate(reader.pages[:page_limit], start=1):
        try:
            page_images = getattr(page, "images", None)
        except Exception:  # noqa: BLE001
            continue
        if not page_images:
            continue
        for image_index, image_file in enumerate(page_images, start=1):
            try:
                image_name = str(
                    getattr(image_file, "name", f"page_{page_number:03d}_img_{image_index:03d}"))
                image_suffix = _infer_pdf_image_suffix(image_name)
                image_data = bytes(getattr(image_file, "data"))
                if len(image_data) < MIN_EMBEDDED_IMAGE_BYTES:
                    continue
                images.append(
                    PdfEmbeddedImage(
                        page_number=page_number,
                        image_index=image_index,
                        name=image_name,
                        data=image_data,
                        mime_type=_infer_pdf_image_mime_type(image_suffix),
                    )
                )
                if max_images is not None and len(images) >= max_images:
                    return images
            except Exception:  # noqa: BLE001
                continue
    return images


def export_pdf_embedded_images(
        pdf_path: Path,
        image_dir: Path,
        overwrite: bool = False,
        extracted_images: list[PdfEmbeddedImage] | None = None,
) -> list[PdfEmbeddedImage]:
    """Extract and save embedded PDF images to image_dir."""
    if overwrite and image_dir.exists():
        shutil.rmtree(image_dir)
    image_dir.mkdir(parents=True, exist_ok=True)
    if extracted_images is None:
        extracted_images = extract_pdf_embedded_images(pdf_path)
    for image_record in extracted_images[:CONFIG.PDF_IMAGE_EXPORT_WRITE_LIMIT]:
        file_name = f"page_{image_record.page_number:03d}_img_{image_record.image_index:03d}"
        suffix = _infer_pdf_image_suffix(image_record.name)
        image_path = build_unique_file_path(image_dir, f"{file_name}{suffix}")
        image_path.write_bytes(image_record.data)
        image_record.path = image_path
    return extracted_images


def get_checkpoint_path(output_dir: Path) -> Path:
    return output_dir / ".gpr_checkpoint.json"


def load_checkpoint(checkpoint_path: Path) -> dict:
    if not checkpoint_path.exists():
        return {}
    try:
        payload = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            return payload
    except Exception:  # noqa: BLE001
        pass
    return {}


def save_checkpoint(checkpoint_path: Path, checkpoint_data: dict) -> None:
    atomic_write_text(checkpoint_path, json.dumps(
        checkpoint_data, indent=2), encoding="utf-8")


def should_skip_by_checkpoint(
        entry: dict | None,
        pdf_path: Path,
        overwrite: bool,
        run_signature: dict | None = None,
) -> bool:
    if overwrite or not entry:
        return False
    if run_signature is not None and entry.get("run_signature") != run_signature:
        return False
    try:
        sig = build_pdf_signature(pdf_path)
    except Exception:  # noqa: BLE001
        return False
    if entry.get("signature") != sig:
        return False
    status = entry.get("status")
    if status == "ok":
        output_path = entry.get("output_path", "")
        return bool(output_path) and Path(output_path).exists()
    if status == "skipped":
        return True
    return False


def update_checkpoint_entry(
        checkpoint_data: dict,
        pdf_path: Path,
        result: PdfResult,
    run_signature: dict | None = None,
) -> None:
    try:
        signature = build_pdf_signature(pdf_path)
    except Exception:  # noqa: BLE001
        signature = {}
    checkpoint_data[build_pdf_key(pdf_path)] = {
        "status": result.status,
        "output_path": str(result.output_path),
        "reason": result.reason or "",
        "error": result.error or "",
        "signature": signature,
        "run_signature": run_signature or {},
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def extract_summary_metadata(summary_markdown: str) -> tuple[str, str, str, str, str, str]:
    """Extract score, topic tags, summary, key points, numbers, and action items."""
    metadata = extract_extended_summary_metadata(summary_markdown)
    return (
        metadata.get("score", ""),
        metadata.get("topic_tags", ""),
        metadata.get("summary", ""),
        metadata.get("key_points", ""),
        metadata.get("important_numbers", ""),
        metadata.get("action_items", ""),
    )


def write_csv_report(output_dir: Path, rows: list[dict]) -> Path:
    """Write CSV report for current run."""
    report_path = output_dir / \
        f"gpr_report_{time.strftime('%Y%m%d_%H%M%S')}.csv"
    session = CsvReportSession(
        report_path=report_path,
        fieldnames=report_csv_fieldnames(),
        publish_realtime=False,
    )
    try:
        for row in rows:
            session.append_row(row)
        return session.close()
    except Exception:
        session.abort()
        raise


# ============================================================================
# Post-Process Helper Functions for Markdown Extraction & Transformation
# ============================================================================

def extract_markdown_field(markdown_text: str, field_name: str) -> str:
    """Extract field value from markdown in two formats:
    - **Field:** value
    - ### Field\ncontent...next_section
    """
    # Try pattern: **Field:** value
    pattern1 = rf"(?im)^\*\*{re.escape(field_name)}:\*\*\s*(.+)$"
    match1 = re.search(pattern1, markdown_text)
    if match1:
        return match1.group(1).strip()
    
    # Try pattern: ### Field\ncontent...
    pattern2 = rf"(?im)^###\s*{re.escape(field_name)}\s*$"
    match2 = re.search(pattern2, markdown_text)
    if match2:
        # Extract content until next heading
        start = match2.end()
        next_heading = re.search(r"(?im)^#+\s", markdown_text[start:])
        if next_heading:
            end = start + next_heading.start()
        else:
            end = len(markdown_text)
        content = markdown_text[start:end].strip()
        return content
    
    return ""


def deduplicate_titles_keep_best(title_list: list[str]) -> list[str]:
    """Deduplicate titles, keeping the longest/most informative version.
    
    Normalizes titles by removing common prefixes/suffixes and comparing.
    """
    if not title_list:
        return []
    
    def normalize_title(t: str) -> str:
        """Normalize for comparison."""
        return re.sub(r"\s+", " ", t.lower().strip())
    
    seen: dict[str, str] = {}  # normalized -> original
    result: list[str] = []
    
    for title in title_list:
        if not title or not title.strip():
            continue
        norm = normalize_title(title)
        if norm not in seen:
            seen[norm] = title
            result.append(title)
        else:
            # Keep longer version
            if len(title) > len(seen[norm]):
                result.remove(seen[norm])
                seen[norm] = title
                result.append(title)
    
    return result


def extract_figures_analysis(markdown_text: str) -> dict[str, str]:
    """Extract figures/charts analysis with unified field names.
    
    Handles multiple label variations and normalizes output.
    """
    result: dict[str, str] = {}
    
    # Label variations for figures/charts
    variations = [
        ("charts", ["charts", "chart", "charts analysis", "图表"]),
        ("charts_insight", ["charts insight", "chart insight", "charts_insight", "图表洞察"]),
        ("figures", ["figures", "figure", "figures analysis", "figures & charts", "图表分析"]),
        ("figures_insight", ["figure insight", "figure_insight", "figures_insight", "图表洞察"]),
    ]
    
    for canonical_name, labels in variations:
        for label in labels:
            value = extract_markdown_field(markdown_text, label)
            if value:
                result[canonical_name] = value
                break
    
    return result


def extract_swot_analysis(markdown_text: str) -> dict[str, str]:
    """Extract SWOT analysis (Strengths, Weaknesses, Opportunities, Threats).
    
    Returns dict with keys: strengths, weaknesses, opportunities, threats
    """
    result: dict[str, str] = {}
    
    swot_fields = {
        "strengths": ["strengths", "strength", "优势", "强项"],
        "weaknesses": ["weaknesses", "weakness", "弱点", "劣势"],
        "opportunities": ["opportunities", "opportunity", "机会", "机遇"],
        "threats": ["threats", "threat", "威胁", "风险"],
    }
    
    for key, labels in swot_fields.items():
        for label in labels:
            # Try ### Field format (multi-line)
            value = extract_markdown_field(markdown_text, label)
            if value:
                result[key] = value
                break
    
    return result


def report_csv_fieldnames() -> list[str]:
    """Canonical CSV schema for gpr_report output."""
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


class CsvReportSession:
    """Unified CSV report writer used by both realtime and one-shot paths."""

    def __init__(self, report_path: Path, fieldnames: list[str], publish_realtime: bool = True) -> None:
        self.report_path = report_path
        self._publish_realtime = publish_realtime
        self._temp_path = report_path.with_name(f".{report_path.name}.tmp")
        active_path = self.report_path if self._publish_realtime else self._temp_path
        self._handle = active_path.open("w", encoding="utf-8-sig", newline="")
        self._writer = csv.DictWriter(self._handle, fieldnames=fieldnames)
        self._writer.writeheader()
        self._handle.flush()
        self._closed = False

    def append_row(self, row: dict) -> None:
        if self._closed:
            raise ValueError("CSV report session is already closed")
        self._writer.writerow(row)
        self._handle.flush()

    def close(self) -> Path:
        if self._closed:
            return self.report_path
        self._handle.close()
        if not self._publish_realtime:
            self._temp_path.replace(self.report_path)
        self._closed = True
        return self.report_path

    def abort(self) -> None:
        """Close and discard temporary output without publishing partial CSV."""
        if self._closed:
            return
        try:
            self._handle.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            if not self._publish_realtime and self._temp_path.exists():
                self._temp_path.unlink()
        except Exception:  # noqa: BLE001
            pass
        self._closed = True


def open_realtime_report_csv(output_dir: Path) -> CsvReportSession:
    """Create a realtime CSV report session that writes directly to the final path."""
    report_path = output_dir / \
        f"gpr_report_{time.strftime('%Y%m%d_%H%M%S')}_{int(time.time() * 1000) % 1000:03d}.csv"
    return CsvReportSession(
        report_path=report_path,
        fieldnames=report_csv_fieldnames(),
        publish_realtime=True,
    )


def get_app_config() -> AppConfig:
    """Return module-level configuration singleton."""
    return CONFIG


def normalize_output_language_label(label: str) -> str:
    """Normalize output language labels to canonical en/zh values."""
    return norm_lang(label, default="en")


def load_paper_analysis_prompt(force_reload: bool = False) -> str:
    """Load skill prompt from paper-analysis-skill.md when available.

    Returns empty text when the skill file is missing or unreadable.
    """
    candidate_paths = (
        Path.cwd() / PAPER_ANALYSIS_SKILL_FILE,
        Path(__file__).resolve().parent / PAPER_ANALYSIS_SKILL_FILE,
    )
    for skill_path in candidate_paths:
        if not skill_path.is_file():
            continue
        content = read_skill_md(skill_path)
        if content:
            return content
    return ""


def build_default_prompt(
    output_language_label: str,
    use_skill_context: bool,
    force_reload: bool = False,
) -> str:
    """Build default prompt shown in UI and used as skill baseline."""
    global SKILL_PROMPT
    parts: list[str] = []
    language_key = normalize_output_language_label(output_language_label)
    prefix = (DEFAULT_PROMPT_PREFIX or "").strip()
    if prefix:
        parts.append(prefix)

    if use_skill_context:
        if force_reload and not SKILL_PROMPT:
            SKILL_PROMPT = load_paper_analysis_prompt(force_reload=True)
        elif not SKILL_PROMPT:
            SKILL_PROMPT = load_paper_analysis_prompt()
        skill_prompt = (SKILL_PROMPT or "").strip()
        if skill_prompt:
            parts.append(skill_prompt)

    lang_suffix = LANGUAGE_PROMPT_SUFFIX_BY_LABEL.get(
        language_key,
        LANGUAGE_PROMPT_SUFFIX_BY_LABEL["en"],
    )
    if lang_suffix:
        parts.append(lang_suffix)

    return "\n\n".join(parts).strip()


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

    # Deduplicate when user prompt already includes the full skill content.
    if skill_prompt in user_prompt:
        return user_prompt

    return (
        "# Skill Context\n"
        f"{skill_prompt}\n\n"
        "# User Additional Prompt\n"
        f"{user_prompt}"
    )
# API key resolution


def get_api_keys(cli_key: str = "", allow_prompt: bool = True) -> list[str]:
    return core_api_keys(
        cli_key=cli_key,
        allow_prompt=allow_prompt,
        validate_key=lambda key: InputValidator.validate_api_key(key)[0],
    )


def get_api_key(cli_key: str = "", allow_prompt: bool = True) -> str:
    return get_api_keys(cli_key=cli_key, allow_prompt=allow_prompt)[0]


class ApiKeyPool(SharedApiKeyPool):
    """Backward-compatible alias around shared API key pool."""


# PDF extraction and preparation utilities

def get_output_language_code(label: str) -> str:
    normalized = normalize_output_language_label(label)
    return OUTPUT_LANGUAGE_CODE_BY_LABEL.get(normalized, "en")


def find_pdfs(root: Path, recursive: bool) -> Iterable[Path]:
    yield from core_find_pdfs(root=root, recursive=recursive, dedupe_by_md5=True)


def _pdf_processing_sort_key(root: Path, pdf_path: Path) -> str:
    """Stable ordering key for reproducible processing, retries, and logs."""
    try:
        rel = pdf_path.resolve().relative_to(root.resolve())
        return str(rel).replace("\\", "/").lower()
    except Exception:  # noqa: BLE001
        try:
            return str(pdf_path.resolve()).replace("\\", "/").lower()
        except Exception:  # noqa: BLE001
            return str(pdf_path).replace("\\", "/").lower()


def count_pdfs(root: Path, recursive: bool) -> int:
    """Count readable PDFs under a root directory."""
    return len(core_find_pdfs(root=root, recursive=recursive, dedupe_by_md5=True))


def sanitize_filename_part(text: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("._-")
    return cleaned or "file"


def build_summary_output_path(root: Path, pdf_path: Path, output_dir: Path) -> Path:
    try:
        rel = pdf_path.resolve().relative_to(root.resolve())
    except Exception:  # noqa: BLE001
        rel = Path(pdf_path.name)
    resolved = pdf_path.resolve()
    path_key = str(resolved).replace("\\", "/").lower()
    suffix = hashlib.md5(path_key.encode("utf-8")).hexdigest()[:8]
    return output_dir / f"{resolved.stem}_{suffix}_analysis.md"


def build_pdf_display_name(root: Path, pdf_path: Path) -> str:
    try:
        return str(pdf_path.resolve().relative_to(root.resolve()))
    except Exception:  # noqa: BLE001
        return pdf_path.name


def resolve_output_dir(root: Path, output_path: str) -> Path:
    """Resolve and create output directory from GUI input."""
    output_text = output_path.strip()
    if not output_text:
        output_dir = (root / CONFIG.OUTPUT_DIR).resolve()
    else:
        candidate = Path(output_text).expanduser()
        output_dir = (
            root / candidate).resolve() if not candidate.is_absolute() else candidate.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    return output_dir


def resolve_todo_dir(root: Path, todo_path: str) -> Path:
    """Resolve and create todo directory from GUI input."""
    todo_text = todo_path.strip()
    if not todo_text:
        todo_dir = (root / DEFAULT_TODO_DIR_NAME).resolve()
    else:
        candidate = Path(todo_text).expanduser()
        todo_dir = (
            root / candidate).resolve() if not candidate.is_absolute() else candidate.resolve()
    todo_dir.mkdir(parents=True, exist_ok=True)
    return todo_dir


def build_unique_file_path(directory: Path, preferred_name: str) -> Path:
    """Return a non-conflicting file path under directory."""
    filename = Path(preferred_name).name
    stem = Path(filename).stem
    suffix = Path(filename).suffix
    candidate = directory / filename
    if not candidate.exists():
        return candidate
    index = 2
    while True:
        candidate = directory / f"{stem}_{index}{suffix}"
        if not candidate.exists():
            return candidate
        index += 1


def atomic_write_text(target_path: Path, content: str, encoding: str = "utf-8") -> None:
    """Write text via a temp file and atomically replace the target."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = target_path.with_name(f".{target_path.name}.tmp")
    temp_path.write_text(content, encoding=encoding)
    temp_path.replace(target_path)


def prepare_pdf_files(root: Path, recursive: bool, pdf_files: list[Path] | None) -> list[Path]:
    """Return validated readable PDF list from explicit list or directory scan."""
    if pdf_files is None:
        discovered = core_find_pdfs(root=root, recursive=recursive, dedupe_by_md5=True)
        # Keep processing order stable across filesystems/machines.
        return sorted(discovered, key=lambda p: _pdf_processing_sort_key(root, p))

    validated = core_dedupe_pdfs(pdf_files)
    # Explicit lists are also normalized to deterministic order.
    return sorted(validated, key=lambda p: _pdf_processing_sort_key(root, p))


def _build_preview_page_indices(max_pages: int) -> list[int]:
    """Build stratified preview page indices (1,2,3,10,20 in 1-based pages)."""
    if max_pages <= 0:
        return []
    sampled_zero_based = [0, 1, 2, 9, 19]
    indices: list[int] = []
    seen: set[int] = set()
    for idx in sampled_zero_based:
        if idx >= max_pages or idx in seen:
            continue
        seen.add(idx)
        indices.append(idx)
    return indices


def log_prompt_once(log: Callable[[str], None], prompt: str) -> None:
    """Log the prompt skeleton once per run without dumping full PDF text."""
    log("Final prompt:")
    log(build_gemini_prompt_for_log(
        source_name="<source.pdf>", user_prompt=prompt, pdf_text=""))
    log("")


def _append_text_with_limit(chunks: list[str], page_text: str, remaining: int) -> int:
    """Append text with sentence-aware truncation and return updated remaining chars."""
    if not page_text or remaining <= 0:
        return remaining
    if len(page_text) > remaining:
        truncated = page_text[:remaining].rstrip()
        last_period = truncated.rfind(".")
        if last_period > remaining * CONFIG.TEXT_TRUNCATE_RATIO:
            truncated = truncated[:last_period + 1]
        chunks.append(truncated)
        return 0
    chunks.append(page_text)
    return remaining - len(page_text)


def _extract_pdf_text_standard(pdf_path: Path, max_chars: int) -> str:
    reader = PdfReader(str(pdf_path))
    chunks: list[str] = []
    remaining = max_chars
    max_pages = min(len(reader.pages), CONFIG.MAX_READ_PAGES)
    pages_skipped = 0

    for page_idx, page in enumerate(reader.pages[:max_pages]):
        try:
            page_text = page.extract_text() or ""
            remaining = _append_text_with_limit(chunks, page_text, remaining)
            if remaining <= 0:
                break
        except Exception as page_exc:  # noqa: BLE001
            # Skip problematic pages (e.g., with decompression issues)
            error_str = str(page_exc).lower()
            if "limit" in error_str and "decompress" in error_str:
                pages_skipped += 1
                continue
            # For other errors, try to continue with next page
            pages_skipped += 1
            continue

    text = "\n\n".join(chunks).strip()
    if not text:
        raise ValueError("No extractable text found in this PDF.")
    return text


def _resolve_tesseract_executable() -> str | None:
    """Resolve tesseract executable from env, PATH, or common Windows locations."""
    env_candidates = [
        os.getenv("GPR_TESSERACT_CMD", "").strip(),
        os.getenv("TESSERACT_CMD", "").strip(),
    ]
    for candidate in env_candidates:
        if candidate and Path(candidate).exists():
            return candidate

    path_hit = shutil.which("tesseract")
    if path_hit:
        return path_hit

    windows_candidates = [
        Path("C:/Program Files/Tesseract-OCR/tesseract.exe"),
        Path("C:/Program Files (x86)/Tesseract-OCR/tesseract.exe"),
        Path.home() / "AppData/Local/Programs/Tesseract-OCR/tesseract.exe",
    ]
    for candidate in windows_candidates:
        if candidate.exists():
            return str(candidate)

    return None


def _extract_pdf_text_with_ocr(pdf_path: Path, max_chars: int) -> str:
    """OCR fallback for scanned PDFs with no embedded text."""
    if pdfium is None or pytesseract is None:
        raise ValueError(
            "No embedded text found and OCR dependencies are missing. "
            "Install: pip install pypdfium2 pytesseract"
        )

    tesseract_cmd = _resolve_tesseract_executable()
    if tesseract_cmd:
        pytesseract.pytesseract.tesseract_cmd = tesseract_cmd

    try:
        _ = pytesseract.get_tesseract_version()
    except Exception as exc:  # noqa: BLE001
        raise ValueError(
            "OCR extraction failed: tesseract executable not found. "
            "Install Tesseract OCR and ensure tesseract.exe is in PATH, "
            "or set GPR_TESSERACT_CMD to full tesseract.exe path."
        ) from exc

    chunks: list[str] = []
    remaining = max_chars

    doc = None
    try:
        doc = pdfium.PdfDocument(str(pdf_path))
        max_pages = min(len(doc), CONFIG.MAX_READ_PAGES)
        pages_skipped = 0
        for page_idx in range(max_pages):
            if remaining <= 0:
                break
            try:
                page = doc[page_idx]
                image = page.render(scale=CONFIG.OCR_RENDER_SCALE).to_pil()
                page_text = (pytesseract.image_to_string(image) or "").strip()
                if not page_text:
                    continue
                if len(page_text) > remaining:
                    truncated = page_text[:remaining].rstrip()
                    last_period = truncated.rfind(".")
                    if last_period > remaining * CONFIG.TEXT_TRUNCATE_RATIO:
                        truncated = truncated[: last_period + 1]
                    chunks.append(truncated)
                    break
                chunks.append(page_text)
                remaining -= len(page_text)
            except Exception as page_exc:  # noqa: BLE001
                # Keep OCR behavior consistent with text extraction: skip page, continue.
                error_str = str(page_exc).lower()
                if "limit" in error_str and "decompress" in error_str:
                    pages_skipped += 1
                    continue
                pages_skipped += 1
                continue
        if pages_skipped > 0:
            # Successfully extracted text despite some pages failing
            pass
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"OCR extraction failed: {exc}") from exc
    finally:
        try:
            if doc is not None:
                doc.close()
        except Exception:  # noqa: BLE001
            pass

    text = "\n\n".join(chunks).strip()
    if not text:
        raise ValueError(
            "No extractable text found in this PDF (including OCR).")
    return text


def extract_pdf_text_with_mode(pdf_path: Path, max_chars: int) -> tuple[str, bool]:
    """
    Extraction strategy:
    1) Probe stratified pages for native text.
    2) If any native text is found, use native extraction.
    3) Otherwise use OCR fallback.

    Returns:
            (extracted_text, used_ocr_fallback)
    """
    try:
        reader = PdfReader(str(pdf_path))
        has_text_in_preview = False
        max_pages = min(len(reader.pages), CONFIG.MAX_READ_PAGES)
        preview_indices = _build_preview_page_indices(max_pages)

        # Probe stratified pages; if text exists, use native extraction path.
        for page_idx in preview_indices:
            try:
                page_text = (reader.pages[page_idx].extract_text() or "").strip()
                if page_text:
                    has_text_in_preview = True
                    break
            except Exception as page_exc:  # noqa: BLE001
                # Skip problematic pages in preview
                error_str = str(page_exc).lower()
                if "limit" in error_str and "decompress" in error_str:
                    continue
                continue
    except Exception:  # noqa: BLE001
        # If probe fails, fallback to baseline extractor.
        return _extract_pdf_text_standard(pdf_path, max_chars=max_chars), False

    if has_text_in_preview:
        # Native text exists somewhere in sampled pages; prefer native extraction.
        return _extract_pdf_text_standard(pdf_path, max_chars=max_chars), False

    return _extract_pdf_text_with_ocr(pdf_path, max_chars=max_chars), True


def extract_pdf_text(pdf_path: Path, max_chars: int) -> str:
    """Backward-compatible wrapper returning extracted text only."""
    text, _ = extract_pdf_text_with_mode(pdf_path, max_chars=max_chars)
    return text


def summarize_with_gemini(
        client: genai.Client,
        model: str,
        user_prompt: str,
        pdf_text: str,
        source_name: str,
        output_language_code: str,
        embedded_images: list[PdfEmbeddedImage] | None = None,
        analyze_with_images: bool = False,
        image_input_resolution_label: str = CONFIG.DEFAULT_IMAGE_INPUT_RESOLUTION,
) -> str:
    prompt = build_gemini_prompt(
        source_name=source_name, user_prompt=user_prompt, pdf_text=pdf_text)
    if output_language_code == "zh":
        prompt = f"{prompt}\n\ntranslate all output into Chinese"
    contents: object
    config: object | None = None
    if analyze_with_images and embedded_images:
        parts: list[object] = [genai.types.Part.from_text(text=prompt)]
        for image_record in embedded_images:
            parts.append(genai.types.Part.from_bytes(
                data=image_record.data, mime_type=image_record.mime_type))
        contents = parts
        media_resolution = _resolve_media_resolution(
            image_input_resolution_label)
        if media_resolution is not None:
            config = genai.types.GenerateContentConfig(
                media_resolution=media_resolution)
    else:
        contents = prompt

    if config is None:
        response = client.models.generate_content(
            model=model, contents=contents)
    else:
        response = client.models.generate_content(
            model=model, contents=contents, config=config)
    text = (response.text or "").strip()
    if not text:
        raise ValueError("Gemini returned an empty response.")
    return text


def build_gemini_prompt(source_name: str, user_prompt: str, pdf_text: str) -> str:
    return f"{_build_gemini_prompt_prefix(source_name, user_prompt)}\nPDF text:\n{pdf_text}"


def build_gemini_prompt_for_log(source_name: str, user_prompt: str, pdf_text: str) -> str:
    return f"{_build_gemini_prompt_prefix(source_name, user_prompt)}\nPDF text: [omitted in log, {len(pdf_text)} chars]"


def _build_gemini_prompt_prefix(source_name: str, user_prompt: str) -> str:
    return (
        f"{ANTI_HALLUCINATION_INSTRUCTIONS}\n\n"
        f"You are reading a piece of academic literature: '{source_name}'.\n\n"
        f"User request and scoring rubric:\n{user_prompt}\n\n"
        f"{MODEL_OUTPUT_SCHEMA}"
    )


def estimate_gemini_input_bytes(
        user_prompt: str,
        pdf_text: str,
        source_name: str,
        output_language_code: str,
        embedded_images: list[PdfEmbeddedImage] | None = None,
        analyze_with_images: bool = False,
) -> int:
    """Estimate payload size sent to Gemini for one request."""
    prompt = build_gemini_prompt(
        source_name=source_name, user_prompt=user_prompt, pdf_text=pdf_text)
    if output_language_code == "zh":
        prompt = f"{prompt}\n\ntranslate all output into Chinese"
    total_bytes = len(prompt.encode("utf-8", errors="ignore"))
    if analyze_with_images and embedded_images:
        total_bytes += sum(len(image_record.data)
                           for image_record in embedded_images)
    return total_bytes


def _normalize_gemini_image_format(image_record: PdfEmbeddedImage) -> PdfEmbeddedImage:
    """Keep Gemini-supported formats as-is and losslessly convert others to BMP."""
    if image_record.mime_type in GEMINI_SUPPORTED_IMAGE_MIME_TYPES:
        return image_record

    if Image is None:
        return image_record

    try:
        image = Image.open(io.BytesIO(image_record.data))
        image.load()
        if image.mode not in {"RGB", "L"}:
            image = image.convert("RGB")

        output = io.BytesIO()
        image.save(output, format="BMP")
        converted_data = output.getvalue()

        return PdfEmbeddedImage(
            page_number=image_record.page_number,
            image_index=image_record.image_index,
            name=image_record.name,
            data=converted_data,
            mime_type="image/bmp",
            path=image_record.path,
        )
    except Exception:  # noqa: BLE001
        return image_record


def _compress_image_to_target_dpi(image_record: PdfEmbeddedImage, target_dpi: int = None) -> PdfEmbeddedImage:
    if target_dpi is None:
        target_dpi = CONFIG.GEMINI_IMAGE_TARGET_DPI
    """Compress image by normalizing to target DPI and efficient Gemini-friendly format."""
    if Image is None:
        return image_record
    original_is_supported = image_record.mime_type in GEMINI_SUPPORTED_IMAGE_MIME_TYPES

    try:
        image = Image.open(io.BytesIO(image_record.data))
        image.load()
        if image.mode not in {"RGB", "L"}:
            image = image.convert("RGB")

        source_dpi_raw = image.info.get("dpi", (300, 300))
        if isinstance(source_dpi_raw, tuple) and source_dpi_raw:
            source_dpi = float(max(source_dpi_raw[0], source_dpi_raw[-1]))
        else:
            source_dpi = float(source_dpi_raw or 300)

        if source_dpi > target_dpi > 0:
            scale = target_dpi / source_dpi
            new_width = max(1, int(image.width * scale))
            new_height = max(1, int(image.height * scale))
            try:
                resampling = Image.Resampling.LANCZOS
            except AttributeError:
                resampling = getattr(Image, "LANCZOS", 1)
            image = image.resize((new_width, new_height), resampling)

        output = io.BytesIO()
        if image.mode == "L":
            image.save(output, format="PNG", optimize=True,
                       dpi=(target_dpi, target_dpi))
            mime_type = "image/png"
        else:
            image.save(output, format="JPEG", quality=82,
                       optimize=True, dpi=(target_dpi, target_dpi))
            mime_type = "image/jpeg"

        optimized_data = output.getvalue()
        if len(optimized_data) >= len(image_record.data) and original_is_supported:
            return image_record

        return PdfEmbeddedImage(
            page_number=image_record.page_number,
            image_index=image_record.image_index,
            name=image_record.name,
            data=optimized_data,
            mime_type=mime_type,
            path=image_record.path,
        )
    except Exception:  # noqa: BLE001
        return image_record


def _select_images_with_page_spread(
        image_records: list[PdfEmbeddedImage],
        max_images: int,
        max_total_bytes: int,
) -> list[PdfEmbeddedImage]:
    """Select images with uniform index spread, then enforce a total byte cap."""
    if not image_records or max_images <= 0:
        return []

    ordered = sorted(image_records, key=lambda record: (
        record.page_number, record.image_index))
    if len(ordered) <= max_images:
        candidates = ordered
    else:
        if max_images <= 1:
            candidates = [ordered[len(ordered) // 2]]
        else:
            step = (len(ordered) - 1) / (max_images - 1)
            indices = sorted({int(round(i * step)) for i in range(max_images)})
            candidates = [ordered[idx] for idx in indices]

    selected: list[PdfEmbeddedImage] = []
    total_bytes = 0
    for image_record in candidates:
        next_total = total_bytes + len(image_record.data)
        if selected and next_total > max_total_bytes:
            continue
        if not selected and len(image_record.data) > max_total_bytes:
            selected.append(image_record)
            break
        selected.append(image_record)
        total_bytes = next_total
    return selected


def _strip_reference_section(pdf_text: str) -> tuple[str, bool]:
    """Drop trailing reference section before any text truncation."""
    if not pdf_text:
        return "", False

    lines = pdf_text.splitlines()
    for idx, line in enumerate(lines):
        if _REFERENCE_HEADING_PATTERN.match(line or ""):
            trimmed = "\n".join(lines[:idx]).rstrip()
            if trimmed:
                return trimmed, True
            break
    return pdf_text, False


def _trim_text_preserve_head_tail(text: str, target_chars: int) -> str:
    """Reduce text while preserving both beginning and ending context."""
    if not text or target_chars <= 0:
        return ""
    if len(text) <= target_chars:
        return text
    if target_chars < 200:
        return text[:target_chars].rstrip()

    head_chars = int(target_chars * CONFIG.TEXT_HEAD_PROPORTION)
    tail_chars = max(0, target_chars - head_chars)
    head = text[:head_chars].rstrip()
    tail = text[-tail_chars:].lstrip() if tail_chars > 0 else ""
    joined = f"{head}\n\n[... omitted middle for payload limit ...]\n\n{tail}".strip(
    )
    if len(joined) <= target_chars:
        return joined
    return joined[:target_chars].rstrip()


def prepare_gemini_request_payload(
        pdf_text: str,
        image_records: list[PdfEmbeddedImage],
        analyze_with_images: bool,
) -> tuple[str, list[PdfEmbeddedImage], bool]:
    """Prepare reduced Gemini payload when the raw document input is too large."""
    cleaned_pdf_text, _ = _strip_reference_section(pdf_text or "")
    raw_payload_bytes = len(cleaned_pdf_text.encode("utf-8", errors="ignore"))
    if analyze_with_images and image_records:
        raw_payload_bytes += sum(len(image_record.data)
                                 for image_record in image_records)
    if raw_payload_bytes <= CONFIG.MAX_CHARS_DEFAULT:
        normalized_images = (
            [_compress_image_to_target_dpi(_normalize_gemini_image_format(
                image_record)) for image_record in image_records]
            if analyze_with_images
            else []
        )
        return cleaned_pdf_text, normalized_images, False

    normalized_images: list[PdfEmbeddedImage] = []
    if analyze_with_images and image_records:
        normalized_images = [_normalize_gemini_image_format(
            image_record) for image_record in image_records]
        normalized_images = [_compress_image_to_target_dpi(
            image_record) for image_record in normalized_images]

    selected_images = _select_images_with_page_spread(
        normalized_images,
        max_images=CONFIG.GEMINI_IMAGE_REDUCTION_LIMIT,
        max_total_bytes=CONFIG.GEMINI_IMAGE_TOTAL_BYTES_LIMIT,
    ) if analyze_with_images else []

    image_bytes = sum(len(image_record.data)
                      for image_record in selected_images)
    text_bytes = len(cleaned_pdf_text.encode("utf-8", errors="ignore"))
    total_bytes = max(1, text_bytes + image_bytes)
    no_text_truncation = (
        text_bytes / total_bytes) <= CONFIG.GEMINI_TEXT_NO_TRUNCATE_SHARE

    if no_text_truncation:
        trimmed_text = cleaned_pdf_text
    else:
        text_budget = max(1, CONFIG.MAX_CHARS_DEFAULT - image_bytes)
        text_budget = min(text_budget, max(
            1, int(len(cleaned_pdf_text) * CONFIG.TEXT_TRUNCATE_RATIO)))
        trimmed_text = _trim_text_preserve_head_tail(
            cleaned_pdf_text, text_budget)

    final_images = list(selected_images)
    while True:
        current_bytes = len(trimmed_text.encode(
            "utf-8", errors="ignore")) + sum(len(image.data) for image in final_images)
        if current_bytes <= CONFIG.MAX_CHARS_DEFAULT:
            break
        if not no_text_truncation and len(trimmed_text) > 1:
            trimmed_text = trimmed_text[: max(
                1, int(len(trimmed_text) * CONFIG.TEXT_EMERGENCY_TRIM_RATIO))].rstrip()
            continue
        if final_images:
            final_images.pop()
            continue
        break

    return trimmed_text, final_images, True


def _resolve_media_resolution(label: str) -> object:
    """Map a UI label to a Gemini media_resolution enum value."""
    resolution_key = normalize_image_input_resolution_label(label).lower()
    media_resolution_enum = getattr(genai.types, "MediaResolution", None)
    if media_resolution_enum is None:
        return None
    mapping = {
        "low": "MEDIA_RESOLUTION_LOW",
        "medium": "MEDIA_RESOLUTION_MEDIUM",
        "high": "MEDIA_RESOLUTION_HIGH",
    }
    attr_name = mapping.get(resolution_key, "MEDIA_RESOLUTION_HIGH")
    resolved_value = getattr(media_resolution_enum, attr_name, None)
    if resolved_value is None and resolution_key == "medium":
        # Keep compatibility with SDKs that only expose LOW/HIGH.
        resolved_value = getattr(
            media_resolution_enum, "MEDIA_RESOLUTION_LOW", None)
    if resolved_value is None:
        resolved_value = getattr(
            media_resolution_enum, "MEDIA_RESOLUTION_HIGH", None)
    return resolved_value


def build_pdf_image_markdown(image_records: list[PdfEmbeddedImage], base_dir: Path) -> str:
    """Build markdown section with embedded image references."""
    if not image_records:
        return ""
    lines = ["## Paper Images", ""]
    current_page = None
    for image_record in image_records:
        if image_record.path is None:
            continue
        if current_page != image_record.page_number:
            current_page = image_record.page_number
            lines.append(f"### Page {current_page}")
        image_title = f"Page {image_record.page_number} Image {image_record.image_index}"
        folder_uri = image_record.path.parent.resolve().as_uri()
        lines.append(f"**{image_title}** ([Open image folder]({folder_uri}))")
        relative_path = Path(os.path.relpath(
            image_record.path, base_dir)).as_posix()
        lines.append(f"![{image_title}]({relative_path})")
        lines.append("")
    return "\n".join(lines).strip()


# Error handling and retry logic

def extract_retry_seconds(error_text: str, default_seconds: int = 50) -> int:
    """Extract retry-after duration from API error message.

    Supports multiple API formats using pre-compiled regex patterns for performance.
    """
    if not error_text:
        return default_seconds

    patterns = [_RETRY_SECONDS_PATTERN,
                _RETRY_AFTER_PATTERN, _RETRY_DELAY_JSON_PATTERN]
    for pattern in patterns:
        match = pattern.search(error_text)
        if match:
            try:
                value = float(match.group(1))
                return max(1, min(int(value), CONFIG.RETRY_MAX_SECONDS))
            except (ValueError, IndexError):
                continue

    return default_seconds


def is_quota_error(error_text: str) -> bool:
    text = error_text.lower()
    return "resource_exhausted" in text or "quota exceeded" in text or "429" in text


def is_service_unavailable_error(error_text: str) -> bool:
    text = (error_text or "").lower()
    return any(
        marker in text
        for marker in (
            "unavailable",
            "503",
            "high demand",
            "temporarily unavailable",
            "backend error",
            "internal server error",
            "service overloaded",
        )
    )


def is_retryable_api_error(error_text: str) -> bool:
    return is_quota_error(error_text) or is_service_unavailable_error(error_text)


def should_rotate_api_key(error_text: str) -> bool:
    return core_rotate_key(error_text)


def cleanup_uploaded_files_for_keys(api_key_list: list[str], log: Callable[[str], None]) -> None:
    """Delete all Gemini uploaded files for each configured API key."""
    unique_keys = []
    for api_key in api_key_list:
        normalized_key = (api_key or "").strip()
        if normalized_key and normalized_key not in unique_keys:
            unique_keys.append(normalized_key)

    deleted_total = 0
    for key_index, api_key in enumerate(unique_keys, start=1):
        try:
            client = genai.Client(api_key=api_key)
            files = list(client.files.list())
        except Exception as exc:  # noqa: BLE001
            log(
                f"Cleanup warning: could not list uploaded files for key {key_index}/{len(unique_keys)}: {exc}")
            continue

        for file_obj in files:
            file_name = getattr(file_obj, "name", "")
            if not file_name:
                continue
            try:
                client.files.delete(name=file_name)
                deleted_total += 1
            except Exception as exc:  # noqa: BLE001
                log(f"Cleanup warning: failed to delete uploaded file {file_name}: {exc}")

    log(f"Gemini Files cleanup complete. Deleted {deleted_total} uploaded file(s).")


def short_error_message(error_text: str) -> str:
    if "requestsperday" in error_text.lower() or "limit: 0" in error_text.lower():
        return (
            "Quota exceeded (daily/project limit appears to be 0). "
            "Enable billing or use another API key/project, then retry."
        )
    if is_service_unavailable_error(error_text):
        return "Gemini service is temporarily unavailable (high demand). Retry shortly."
    if is_quota_error(error_text):
        return "Rate limit/quota exceeded from Gemini API."
    first_line = error_text.strip().splitlines(
    )[0] if error_text.strip() else "Unknown error"
    return first_line[:300]


def log_pdf_diagnostics(pdf_path: Path, log: Callable[[str], None]) -> None:
    """Log basic PDF diagnostics without failing the main flow."""
    try:
        pdf_stat = pdf_path.stat()
        pdf_size_mb = pdf_stat.st_size / (1024 * 1024)
        reader = PdfReader(str(pdf_path))
        page_count = len(reader.pages)
        log(f"  PDF: {pdf_size_mb:.1f}MB, {page_count} pages")
    except Exception as diag_exc:  # noqa: BLE001
        log(f"  PDF info: (could not read - {type(diag_exc).__name__})")


def extract_pdf_text_or_skip(
        pdf_path: Path,
        max_chars: int,
        summary_output_path: Path,
        log: Callable[[str], None],
) -> tuple[str | None, PdfResult | None, bool]:
    """Try PDF extraction and return a skipped result on extraction failure."""
    try:
        pdf_text, used_ocr = extract_pdf_text_with_mode(
            pdf_path, max_chars=max_chars)
        return pdf_text, None, used_ocr
    except Exception as exc:  # noqa: BLE001
        reason = classify_failure_reason(str(exc))
        log(f"  Skipped ({format_reason_label(reason)}): {short_error_message(str(exc))}")
        return None, PdfResult(path=pdf_path, output_path=summary_output_path, status="skipped", reason=reason), False


def request_summary_with_retry(
        client: genai.Client,
        model: str,
        prompt: str,
        pdf_text: str,
        source_name: str,
        output_language_code: str,
        max_retries: int,
        log: Callable[[str], None],
        should_stop: Callable[[], bool],
        embedded_images: list[PdfEmbeddedImage] | None = None,
        analyze_with_images: bool = False,
        image_input_resolution_label: str = CONFIG.DEFAULT_IMAGE_INPUT_RESOLUTION,
) -> str:
    """Call Gemini with retry-on-quota behavior."""
    def _call_api() -> str:
        return summarize_with_gemini(
            client=client,
            model=model,
            user_prompt=prompt,
            pdf_text=pdf_text,
            source_name=source_name,
            output_language_code=output_language_code,
            embedded_images=embedded_images,
            analyze_with_images=analyze_with_images,
            image_input_resolution_label=image_input_resolution_label,
        )

    return _run_with_quota_retry(
        call_api=_call_api,
        max_retries=max_retries,
        should_stop=should_stop,
        on_retry=lambda attempt, total, wait_seconds: log(
            f"  Quota/rate limit hit. Retry {attempt}/{total} in {wait_seconds}s..."
        ),
    )


def write_summary_output(
        summary_output_path: Path,
        pdf_path: Path,
        summary: str,
        image_records: list[PdfEmbeddedImage] | None = None,
    is_ocr_file: bool = False,
) -> None:
    """Write markdown summary with source header and optional embedded images."""
    pdf_resolved = pdf_path.resolve()
    pdf_uri = pdf_resolved.as_uri()
    folder_uri = pdf_resolved.parent.as_uri()
    parts = [
        f"**PDF Source:** [{pdf_resolved}]({pdf_uri})",
        f"**PDF Folder:** [Open Folder]({folder_uri})",
        "",
    ]
    if is_ocr_file:
        parts.append("**PDF is OCR file.**")
        parts.append("")
    parts.append(summary.strip())
    image_markdown = build_pdf_image_markdown(
        image_records or [], summary_output_path.parent)
    if image_markdown:
        parts.extend(["", image_markdown])
    atomic_write_text(summary_output_path, "\n".join(
        parts).strip() + "\n", encoding="utf-8")


def prepare_images(
        pdf_path: Path,
    image_output_dir: Path | None,
        log: Callable[[str], None],
        export_pdf_images: bool,
        analyze_with_images: bool,
) -> list[PdfEmbeddedImage]:
    """Extract and export embedded images when image workflow is enabled.

    Markdown image rendering depends on filesystem paths, so we persist extracted
    images whenever either image-related mode is enabled.
    """
    if not (export_pdf_images or analyze_with_images):
        return []

    if image_output_dir is None:
        log("  Image output directory not initialized; skipping embedded image export.")
        return []

    max_images = (
        CONFIG.PDF_IMAGE_EXPORT_WRITE_LIMIT
        if export_pdf_images
        else CONFIG.GEMINI_IMAGE_REDUCTION_LIMIT * 4
    )
    image_records = extract_pdf_embedded_images(
        pdf_path,
        max_pages=CONFIG.MAX_READ_PAGES,
        max_images=max_images,
    )
    if image_records:
        log(f"  Embedded images found: {len(image_records)}")
    else:
        log("  Embedded images found: 0")

    if image_records:
        image_dir = build_pdf_image_dir(image_output_dir, pdf_path)
        if len(image_records) > PDF_IMAGE_EXPORT_WRITE_LIMIT:
            log(
                f"  Embedded images exceed {PDF_IMAGE_EXPORT_WRITE_LIMIT}; only first {PDF_IMAGE_EXPORT_WRITE_LIMIT} will be written to disk."
            )
        image_records = export_pdf_embedded_images(
            pdf_path,
            image_dir=image_dir,
            overwrite=True,
            extracted_images=image_records,
        )
        if export_pdf_images:
            log(f"  Exported images to: {image_dir}")
        else:
            log(f"  Saved images for markdown references: {image_dir}")

    return image_records


def prepare_text(
        pdf_path: Path,
        max_chars: int,
        summary_output_path: Path,
        log: Callable[[str], None],
) -> tuple[str | None, PdfResult | None, bool]:
    """Extract PDF text or return a skip result when extraction fails."""
    return extract_pdf_text_or_skip(
        pdf_path=pdf_path,
        max_chars=max_chars,
        summary_output_path=summary_output_path,
        log=log,
    )


def persist_result(
        summary_output_path: Path,
        pdf_path: Path,
        summary: str,
        image_records: list[PdfEmbeddedImage],
    is_ocr_file: bool = False,
) -> None:
    """Persist final markdown summary payload for one PDF."""
    write_summary_output(
        summary_output_path=summary_output_path,
        pdf_path=pdf_path,
        summary=summary,
        image_records=image_records,
        is_ocr_file=is_ocr_file,
    )


# Per-file processing pipeline

def process_pdf(
        client: genai.Client,
        pdf_path: Path,
        summary_output_path: Path,
        model: str,
        prompt: str,
        output_language_code: str,
        max_chars: int,
        max_retries: int,
        log: Callable[[str], None],
        should_stop: Callable[[], bool],
        image_output_dir: Path | None,
        export_pdf_images: bool = False,
        analyze_with_images: bool = False,
        image_input_resolution_label: str = CONFIG.DEFAULT_IMAGE_INPUT_RESOLUTION,
) -> PdfResult:
    try:
        if should_stop():
            raise RunCancelled("Run cancelled by user.")
        request_input_bytes = 0

        log_pdf_diagnostics(pdf_path=pdf_path, log=log)

        pdf_text, skipped_result, used_ocr_fallback = prepare_text(
            pdf_path=pdf_path,
            max_chars=max_chars,
            summary_output_path=summary_output_path,
            log=log,
        )
        if skipped_result is not None:
            return skipped_result

        effective_analyze_with_images = analyze_with_images and not used_ocr_fallback
        effective_export_pdf_images = export_pdf_images and not used_ocr_fallback
        image_records: list[PdfEmbeddedImage] = []
        if used_ocr_fallback:
            log("  PDF is OCR file. Skipping IMG export and image analysis input.")
        else:
            image_records = prepare_images(
                pdf_path=pdf_path,
                image_output_dir=image_output_dir,
                log=log,
                export_pdf_images=effective_export_pdf_images,
                analyze_with_images=effective_analyze_with_images,
            )

        request_pdf_text = pdf_text or ""
        request_image_records = image_records if effective_analyze_with_images else []
        request_pdf_text, request_image_records, payload_reduced = prepare_gemini_request_payload(
            pdf_text=request_pdf_text,
            image_records=request_image_records,
            analyze_with_images=effective_analyze_with_images,
        )
        if payload_reduced:
            log(
                f"  Input payload exceeds MAX_CHARS_DEFAULT ({CONFIG.MAX_CHARS_DEFAULT:,}); "
                "using format conversion + 200dpi compression + cross-page image sampling + overflow fallback (trim text then reduce images)."
            )

        request_input_bytes = estimate_gemini_input_bytes(
            user_prompt=prompt,
            pdf_text=request_pdf_text,
            source_name=pdf_path.name,
            output_language_code=output_language_code,
            embedded_images=request_image_records if effective_analyze_with_images else None,
            analyze_with_images=effective_analyze_with_images,
        )

        summary = request_summary_with_retry(
            client=client,
            model=model,
            prompt=prompt,
            pdf_text=request_pdf_text,
            source_name=pdf_path.name,
            output_language_code=output_language_code,
            max_retries=max_retries,
            log=log,
            should_stop=should_stop,
            embedded_images=request_image_records if effective_analyze_with_images else None,
            analyze_with_images=effective_analyze_with_images,
            image_input_resolution_label=image_input_resolution_label,
        )

        persist_result(
            summary_output_path=summary_output_path,
            pdf_path=pdf_path,
            summary=summary,
            image_records=image_records,
            is_ocr_file=used_ocr_fallback,
        )
        return PdfResult(
            path=pdf_path,
            output_path=summary_output_path,
            status="ok",
            input_bytes_to_model=request_input_bytes,
        )
    except RunCancelled:
        raise
    except Exception as exc:  # noqa: BLE001
        detail = str(exc)
        reason = classify_failure_reason(detail)
        return PdfResult(
            path=pdf_path,
            output_path=summary_output_path,
            status="failed",
            error=f"{short_error_message(detail)} | detail: {detail[:500]}",
            reason=reason,
            input_bytes_to_model=request_input_bytes,
        )


# Batch orchestration pipeline

def _extract_output_metadata(output_path: Path, stats: ProcessingStats) -> tuple[str, str, str, str, str, str, str]:
    """Read output markdown and extract report metadata without failing the run."""
    try:
        content = output_path.read_text(encoding="utf-8")
        stats.total_chars += len(content)
        score, tags, summary_value, key_points_value, important_numbers_value, action_items_value = extract_summary_metadata(
            content)
        return score, tags, summary_value, key_points_value, important_numbers_value, action_items_value, ""
    except Exception as exc:  # noqa: BLE001
        parse_error = f"metadata parse failed: {exc}"
        return "", "", "", "", "", "", parse_error


def _build_report_row(
        pdf: Path,
        result: PdfResult,
        score: str = "",
        tags: str = "",
        summary_value: str = "",
        key_points_value: str = "",
        important_numbers_value: str = "",
        action_items_value: str = "",
) -> dict:
    return {
        "file_name": pdf.name,
        "pdf_path": str(pdf.resolve()),
        "status": result.status,
        "reason": format_reason_label(result.reason),
        "score": score,
        "topic_tags": tags,
        "summary": summary_value,
        "key_points": key_points_value,
        "important_numbers": important_numbers_value,
        "action_items": action_items_value,
        "output_path": str(result.output_path),
        "error": result.error or "",
    }


def task_planner(
        root: Path,
        pdf_files: list[Path],
        output_dir: Path,
        overwrite: bool,
        enable_resume: bool,
        checkpoint_data: dict,
    run_signature: dict | None,
        log: Callable[[str], None],
        handle_result: Callable[[int, Path, Path, PdfResult], None],
        progress_callback: Callable[[int, int], None] | None = None,
) -> tuple[list[tuple[int, Path, Path]], int]:
    """Plan executable tasks and apply immediate skip decisions."""
    tasks: list[tuple[int, Path, Path]] = []
    completed = 0
    for idx, pdf in enumerate(pdf_files, start=1):
        summary_output_path = build_summary_output_path(
            root=root, pdf_path=pdf, output_dir=output_dir)
        checkpoint_entry = checkpoint_data.get(
            build_pdf_key(pdf)) if enable_resume else None
        if enable_resume and should_skip_by_checkpoint(
            checkpoint_entry,
            pdf,
            overwrite=overwrite,
            run_signature=run_signature,
        ):
            log(f"[{idx}/{len(pdf_files)}] Skipped by checkpoint: {pdf.name}")
            handle_result(
                idx,
                pdf,
                summary_output_path,
                PdfResult(
                    path=pdf,
                    output_path=summary_output_path,
                    status="skipped",
                    reason=REASON_CHECKPOINT_DONE,
                ),
            )
            completed += 1
            if progress_callback is not None:
                progress_callback(completed, len(pdf_files))
            continue

        if summary_output_path.exists() and not overwrite:
            log(f"[{idx}/{len(pdf_files)}] Processing: {pdf.name}")
            log(f"  Skipped: {summary_output_path.name} already exists")
            handle_result(
                idx,
                pdf,
                summary_output_path,
                PdfResult(path=pdf, output_path=summary_output_path,
                          status="skipped", reason=REASON_OUTPUT_EXISTS),
            )
            completed += 1
            if progress_callback is not None:
                progress_callback(completed, len(pdf_files))
            continue

        tasks.append((idx, pdf, summary_output_path))

    return tasks, completed


def executor(
        tasks: list[tuple[int, Path, Path]],
        total_files: int,
        parallel_workers: int,
        file_delay_seconds: int,
        should_stop: Callable[[], bool],
        log: Callable[[str], None],
        process_task: Callable[[Path, Path], PdfResult],
        handle_result: Callable[[int, Path, Path, PdfResult], None],
        progress_callback: Callable[[int, int], None] | None = None,
) -> int:
    """Execute planned tasks in serial or parallel mode and return completed count."""
    completed_count = 0
    per_task_timeout_seconds = 600
    poll_interval_seconds = 1.0
    if parallel_workers <= 1:
        for task_idx, (idx, pdf, summary_output_path) in enumerate(tasks, start=1):
            if should_stop():
                log("Run cancelled by user.")
                break

            log(f"[{idx}/{total_files}] Processing: {pdf.name}")
            try:
                result = process_task(pdf, summary_output_path)
            except RunCancelled:
                log("Run cancelled by user.")
                break

            handle_result(idx, pdf, summary_output_path, result)
            completed_count += 1
            if progress_callback is not None:
                progress_callback(completed_count, total_files)
            if file_delay_seconds > 0 and task_idx < len(tasks):
                wait_with_cancel(file_delay_seconds, should_stop)
        return completed_count

    for idx, pdf, _ in tasks:
        log(f"[{idx}/{total_files}] Queued: {pdf.name}")

    pool = ThreadPoolExecutor(max_workers=parallel_workers)
    cancel_requested = False
    future_map = {}
    timeout_retries: dict[object, int] = {}
    try:
        future_map = {
            pool.submit(process_task, pdf, summary_output_path): (idx, pdf, summary_output_path)
            for idx, pdf, summary_output_path in tasks
        }
        future_started_at = {future: time.monotonic()
                             for future in future_map}
        pending = set(future_map.keys())

        while pending:
            if should_stop():
                log("Run cancelled by user.")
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
                    if now - started_at >= per_task_timeout_seconds:
                        timed_out.append(future)
                max_timeout_retries = 2
                
                for future in timed_out:
                    idx, pdf, summary_output_path = future_map[future]
                    retry_count = timeout_retries.get(future, 0)
                    
                    if retry_count < max_timeout_retries:
                        # Retry: reset timer
                        retry_count += 1
                        timeout_retries[future] = retry_count
                        future_started_at[future] = time.monotonic()
                        log(
                            f"[{idx}/{total_files}] ⚠️ Task timeout ({per_task_timeout_seconds}s). "
                            f"Retrying... attempt {retry_count}/{max_timeout_retries}")
                    else:
                        # Max retries exceeded: fail the file
                        pending.discard(future)
                        timeout_retries.pop(future, None)
                        future_started_at.pop(future, None)
                        timeout_message = f"Task exceeded {per_task_timeout_seconds}s after {max_timeout_retries} retries"
                        log(
                            f"[{idx}/{total_files}] ✗ Failed ({format_reason_label(REASON_TASK_TIMEOUT)}): {pdf.name} | {timeout_message}")
                        handle_result(
                            idx,
                            pdf,
                            summary_output_path,
                            PdfResult(
                                path=pdf,
                                output_path=summary_output_path,
                                status="failed",
                                error=timeout_message,
                                reason=REASON_TASK_TIMEOUT,
                            ),
                        )
                        completed_count += 1
                        if progress_callback is not None:
                            progress_callback(completed_count, total_files)
                        future.cancel()
                continue

            for future in done:
                pending.discard(future)
                timeout_retries.pop(future, None) if future in timeout_retries else None
                future_started_at.pop(future, None) if future in future_started_at else None
                idx, pdf, summary_output_path = future_map[future]
                if should_stop():
                    log("Run cancelled by user.")
                    cancel_requested = True
                    break
                try:
                    result = future.result()
                except RunCancelled:
                    log("Run cancelled by user.")
                    cancel_requested = True
                    break
                handle_result(idx, pdf, summary_output_path, result)
                completed_count += 1
                if progress_callback is not None:
                    progress_callback(completed_count, total_files)

            if cancel_requested:
                break
    finally:
        if cancel_requested:
            for future in future_map:
                future.cancel()
            pool.shutdown(wait=False, cancel_futures=True)
        else:
            pool.shutdown(wait=True, cancel_futures=False)

    return completed_count


def result_aggregator(
        stats: ProcessingStats,
        reason_counter: Counter[str],
        checkpoint_resume_count: int,
        results_by_index: dict[int, PdfResult],
        report_rows: list[dict],
        output_dir: Path,
        report_path: Path | None,
        log: Callable[[str], None],
) -> list[PdfResult]:
    """Finalize run summary logs, persist report CSV, and return ordered results."""
    stats.end_time = time.time()

    log("")
    log("════════════════════════════════════════════════════════════")
    log(
        f"Analysis Complete: ✓ Success: {stats.success_count} | ⊘ Skipped: {stats.skipped_count} | ✗ Failed: {stats.failed_count}")
    log("════════════════════════════════════════════════════════════")
    log(f"Total files:       {stats.total_files}")
    log(f"Avg Gemini input: {stats.formatted_input_size}")
    log(f"Elapsed time:      {stats.formatted_elapsed}")
    log(f"Avg output size:   {stats.avg_chars_per_file:,} chars/file" if stats.success_count >
        0 else "Avg output size:   N/A (no successful files)")
    log(f"Total output:      {stats.total_chars:,} chars")
    log(f"Resumed from checkpoint: {checkpoint_resume_count}")
    if reason_counter:
        log("Failure/Skip reasons:")
        for reason, count in sorted(reason_counter.items(), key=lambda item: (-item[1], item[0])):
            log(f"- {format_reason_label(reason)}: {count}")
    if report_path is None:
        report_path = write_csv_report(output_dir=output_dir, rows=report_rows)
    log(f"CSV report:        {report_path}")
    log("════════════════════════════════════════════════════════════")

    return [results_by_index[idx] for idx in sorted(results_by_index)]


def run_pipeline(
        root: Path,
        api_keys: list[str],
        model: str,
        prompt: str,
        output_language_label: str,
        max_chars: int,
        max_retries: int,
        file_delay_seconds: int,
        output_path: str,
        image_output_path: str,
        todo_path: str,
        recursive: bool,
        overwrite: bool,
        enable_resume: bool,
        log: Callable[[str], None],
        should_stop: Callable[[], bool] | None = None,
        progress_callback: Callable[[int, int], None] | None = None,
        pdf_files: list[Path] | None = None,
        parallel_workers: int = 1,
        export_pdf_images: bool = False,
        analyze_with_images: bool = False,
        image_input_resolution_label: str = CONFIG.DEFAULT_IMAGE_INPUT_RESOLUTION,
) -> list[PdfResult]:
    if should_stop is None:
        def should_stop(): return False
    file_delay_seconds = max(0, file_delay_seconds)
    parallel_workers = max(1, parallel_workers)

    output_language_code = get_output_language_code(output_language_label)

    root_path = root.expanduser().resolve()
    is_single_pdf_input = root_path.is_file() and root_path.suffix.lower() == ".pdf"
    processing_root = root_path.parent if is_single_pdf_input else root_path
    path_resolution_root = Path.cwd() if is_single_pdf_input else root_path

    if is_single_pdf_input:
        pdf_files = [root_path]
    elif not root_path.exists() or not root_path.is_dir():
        raise ValueError(f"Directory not found: {root}")

    output_dir = resolve_output_dir(root=path_resolution_root, output_path=output_path)
    image_output_dir: Path | None = None
    # Avoid creating Img directory unless image workflow is enabled.
    if export_pdf_images or analyze_with_images:
        image_output_dir = resolve_image_output_dir(
            root=path_resolution_root, image_output_path=image_output_path)
    todo_dir = resolve_todo_dir(root=path_resolution_root, todo_path=todo_path)
    pdf_files = prepare_pdf_files(
        root=processing_root, recursive=recursive, pdf_files=pdf_files)
    if not pdf_files:
        raise ValueError(f"No PDF files found in: {root}")
    api_pool = ApiKeyPool(api_keys)
    if api_pool.key_count() <= 0:
        raise ValueError("No valid API keys available.")

    log(f"Found {len(pdf_files)} PDF(s) in {root}")
    log(f"API keys available: {api_pool.key_count()}")
    if api_pool.key_count() > 1:
        log("Multiple API keys enabled; key-related failures will switch to the next key.")
    log("Average Gemini input size: pending (calculated after requests)")
    log(f"Writing outputs to: {output_dir}")
    log(f"Todo folder: {todo_dir}")
    if parallel_workers > 1:
        log(f"Parallel workers: {parallel_workers}")
        if file_delay_seconds > 0:
            log("File delay is ignored in parallel mode.")
            file_delay_seconds = 0

    # Initialize run-level stats and report accumulators.
    stats = ProcessingStats(start_time=time.time(), total_files=len(pdf_files))
    reason_counter: Counter[str] = Counter()
    report_rows: list[dict] = []
    checkpoint_path = get_checkpoint_path(output_dir)
    checkpoint_data = load_checkpoint(checkpoint_path) if enable_resume else {}
    checkpoint_resume_count = 0
    # Batch checkpoint writes to reduce disk I/O in large runs.
    checkpoint_updates_since_flush = 0
    checkpoint_dirty = False
    log(f"Checkpoint resume: {'enabled' if enable_resume else 'disabled'}")
    if enable_resume:
        log(f"Checkpoint file: {checkpoint_path}")
        log(
            f"Checkpoint flush interval: every {max(1, CONFIG.CHECKPOINT_FLUSH_EVERY)} file(s)")

    report_session = open_realtime_report_csv(output_dir)
    log(f"CSV realtime report: {report_session.report_path}")

    def _process_task(pdf: Path, summary_output_path: Path) -> PdfResult:
        while True:
            current_key = api_pool.current_key()
            if current_key is None:
                raise ValueError("No valid API keys available.")
            try:
                client = genai.Client(api_key=current_key)
            except Exception as exc:  # noqa: BLE001
                detail = str(exc)
                if api_pool.invalidate_key(current_key) and api_pool.current_key() is not None and should_rotate_api_key(detail):
                    log("  API client initialization failed; switching to the next key and retrying this PDF.")
                    continue
                return PdfResult(
                    path=pdf,
                    output_path=summary_output_path,
                    status="failed",
                    error=f"{short_error_message(detail)} | detail: {detail[:500]}",
                    reason=classify_failure_reason(detail),
                )
            result = process_pdf(
                client=client,
                pdf_path=pdf,
                summary_output_path=summary_output_path,
                model=model,
                prompt=prompt,
                output_language_code=output_language_code,
                max_chars=max_chars,
                max_retries=max_retries,
                log=log,
                should_stop=should_stop,
                image_output_dir=image_output_dir,
                export_pdf_images=export_pdf_images,
                analyze_with_images=analyze_with_images,
                image_input_resolution_label=image_input_resolution_label,
            )
            if result.status != "failed":
                return result
            error_text = " ".join(part for part in (
                result.error, result.reason) if part)
            if not should_rotate_api_key(error_text):
                return result
            if not api_pool.invalidate_key(current_key):
                return result
            next_key = api_pool.current_key()
            if next_key is None:
                log("  API key failed and no fallback keys remain.")
                return result
            log("  API key failed; switching to the next key and retrying this PDF.")

    results_by_index: dict[int, PdfResult] = {}

    def _append_report_row(row: dict) -> None:
        report_rows.append(row)
        report_session.append_row(row)

    def _flush_checkpoint(force: bool = False) -> None:
        nonlocal checkpoint_updates_since_flush, checkpoint_dirty
        if not enable_resume:
            return
        if not checkpoint_dirty:
            return
        # Periodic flush during run + forced flush on shutdown.
        if not force and checkpoint_updates_since_flush < max(1, CONFIG.CHECKPOINT_FLUSH_EVERY):
            return
        save_checkpoint(checkpoint_path=checkpoint_path,
                        checkpoint_data=checkpoint_data)
        checkpoint_updates_since_flush = 0
        checkpoint_dirty = False

    def _handle_result(idx: int, pdf: Path, summary_output_path: Path, result: PdfResult) -> None:
        nonlocal checkpoint_resume_count, checkpoint_updates_since_flush, checkpoint_dirty
        results_by_index[idx] = result
        if result.input_bytes_to_model > 0:
            stats.total_input_bytes += result.input_bytes_to_model
            stats.model_input_files += 1
        if result.status == "ok":
            log(f"  Saved: {result.output_path.name}")
            stats.success_count += 1
            score, tags, summary_value, key_points_value, important_numbers_value, action_items_value, parse_error = _extract_output_metadata(
                result.output_path,
                stats,
            )
            result_for_row = result
            if parse_error:
                log(
                    f"  Warning ({format_reason_label(REASON_REPORT_PARSE_ERROR)}): {parse_error}")
                result_for_row = PdfResult(
                    path=result.path,
                    output_path=result.output_path,
                    status=result.status,
                    error=parse_error,
                    reason=REASON_REPORT_PARSE_ERROR,
                    input_bytes_to_model=result.input_bytes_to_model,
                )
            _append_report_row(_build_report_row(
                pdf,
                result_for_row,
                score=score,
                tags=tags,
                summary_value=summary_value,
                key_points_value=key_points_value,
                important_numbers_value=important_numbers_value,
                action_items_value=action_items_value,
            ))
        elif result.status == "skipped":
            stats.skipped_count += 1
            reason = result.reason or REASON_OTHER
            reason_counter[reason] += 1
            if reason == REASON_CHECKPOINT_DONE:
                checkpoint_resume_count += 1
            _append_report_row(_build_report_row(pdf, result))
        elif result.status == "failed":
            reason = result.reason or REASON_OTHER
            reason_counter[reason] += 1
            log(f"  Failed ({format_reason_label(reason)}): {result.error}")
            stats.failed_count += 1
            # Only copy to todo if not cancelled and todo path is set
            if not should_stop() and todo_dir:
                todo_file_path = todo_dir / pdf.name
                try:
                    shutil.copy2(pdf, todo_file_path)
                    log(f"  Copied to todo: {todo_file_path.name}")
                except Exception as copy_exc:  # noqa: BLE001
                    log(f"  Warning: Could not copy to todo folder: {copy_exc}")
            _append_report_row(_build_report_row(pdf, result))

        if enable_resume:
            try:
                update_checkpoint_entry(
                    checkpoint_data=checkpoint_data,
                    pdf_path=pdf,
                    result=result,
                    run_signature=run_signature,
                )
                checkpoint_dirty = True
                checkpoint_updates_since_flush += 1
                _flush_checkpoint(force=False)
            except Exception as exc:  # noqa: BLE001
                log(f"  Warning: Could not update checkpoint: {exc}")

    try:
        run_signature = build_run_signature(
            prompt=prompt,
            analyze_with_images=analyze_with_images,
        )
        tasks, planned_completed = task_planner(
            root=root,
            pdf_files=pdf_files,
            output_dir=output_dir,
            overwrite=overwrite,
            enable_resume=enable_resume,
            checkpoint_data=checkpoint_data,
            run_signature=run_signature,
            log=log,
            handle_result=_handle_result,
            progress_callback=progress_callback,
        )

        executed_completed = executor(
            tasks=tasks,
            total_files=len(pdf_files),
            parallel_workers=parallel_workers,
            file_delay_seconds=file_delay_seconds,
            should_stop=should_stop,
            log=log,
            process_task=_process_task,
            handle_result=_handle_result,
            progress_callback=(
                (lambda current, total: progress_callback(
                    planned_completed + current, total))
                if progress_callback is not None
                else None
            ),
        )
        _ = planned_completed + executed_completed

        # Force final progress to 100% for normal completion.
        if progress_callback is not None and not should_stop():
            progress_callback(len(pdf_files), len(pdf_files))

        return result_aggregator(
            stats=stats,
            reason_counter=reason_counter,
            checkpoint_resume_count=checkpoint_resume_count,
            results_by_index=results_by_index,
            report_rows=report_rows,
            output_dir=output_dir,
            report_path=report_session.report_path,
            log=log,
        )
    finally:
        if enable_resume:
            try:
                _flush_checkpoint(force=True)
            except Exception as exc:  # noqa: BLE001
                log(f"  Warning: Could not flush checkpoint on shutdown: {exc}")
        try:
            report_session.close()
        except Exception:  # noqa: BLE001
            pass


def run_multi_root_pipeline(
        root_dirs: list[Path],
        api_keys: list[str],
        model: str,
        prompt: str,
        output_language_label: str,
        max_chars: int,
        max_retries: int,
        file_delay_seconds: int,
    parallel_workers: int,
        output_path: str,
        image_output_path: str,
        todo_path: str,
        recursive: bool,
        overwrite: bool,
        enable_resume: bool,
        export_pdf_images: bool,
        analyze_with_images: bool,
        image_input_resolution_label: str,
        should_stop: Callable[[], bool],
        progress_callback: Callable[[int, int], None],
        log: Callable[[str], None],
) -> None:
    """Business-layer entrypoint for handling multiple input roots in a single run."""
    multiple_roots = len(root_dirs) > 1
    shared_output_dir: Path | None = None
    if multiple_roots:
        # Keep all outputs in one shared folder instead of creating a separate output
        # directory for each input root.
        shared_output_dir = resolve_output_dir(root=Path.cwd(), output_path=output_path)
    # Handle both directory and single PDF file paths
    root_pdf_lists = []
    for root_dir in root_dirs:
        if root_dir.is_file() and root_dir.suffix.lower() == ".pdf":
            root_pdf_lists.append([root_dir])
        else:
            root_pdf_lists.append(list(find_pdfs(root_dir, recursive=recursive)))

    flat_pdf_list = [pdf for pdf_list in root_pdf_lists for pdf in pdf_list]
    deduped_flat_pdf_list = core_dedupe_keep_order(flat_pdf_list)
    deduped_key_set = {
        str(pdf.resolve()).replace("\\", "/").lower()
        for pdf in deduped_flat_pdf_list
    }
    consumed_keys: set[str] = set()
    deduped_root_pdf_lists: list[list[Path]] = []
    for pdf_list in root_pdf_lists:
        current_list: list[Path] = []
        for pdf in pdf_list:
            key = str(pdf.resolve()).replace("\\", "/").lower()
            if key not in deduped_key_set or key in consumed_keys:
                continue
            consumed_keys.add(key)
            current_list.append(pdf)
        deduped_root_pdf_lists.append(current_list)
    root_pdf_lists = deduped_root_pdf_lists

    root_pdf_counts = [len(pdf_files) for pdf_files in root_pdf_lists]
    total_files = sum(root_pdf_counts)
    if total_files <= 0:
        raise ValueError(
            f"No PDF files found in: {', '.join(str(root_dir) for root_dir in root_dirs)}")

    processed_before_root = 0
    assigned_output_names: set[str] = set()

    try:
        for root_index, root_dir in enumerate(root_dirs, start=1):
            if should_stop():
                break

            root_pdf_files = root_pdf_lists[root_index - 1]
            root_total = root_pdf_counts[root_index - 1]
            root_output_path = output_path

            if multiple_roots:
                if shared_output_dir is None:
                    shared_output_dir = resolve_output_dir(root=Path.cwd(), output_path=output_path)
                root_output_path = str(shared_output_dir)
                log(f"=== Input {root_index}/{len(root_dirs)}: {root_dir} ===")
                log(f"Shared output folder: {shared_output_dir}")

            log(
                f"Embedded images: export={export_pdf_images}, analyze_with_images={analyze_with_images}"
            )

            run_pipeline(
                root=root_dir,
                model=model,
                prompt=prompt,
                output_language_label=output_language_label,
                max_chars=max_chars,
                max_retries=max_retries,
                file_delay_seconds=file_delay_seconds,
                output_path=root_output_path,
                image_output_path=image_output_path,
                todo_path=todo_path,
                recursive=recursive,
                overwrite=overwrite,
                enable_resume=enable_resume,
                log=log,
                should_stop=should_stop,
                progress_callback=lambda current, total, offset=processed_before_root: progress_callback(
                    offset + current, total_files),
                pdf_files=root_pdf_files,
                parallel_workers=parallel_workers,
                export_pdf_images=export_pdf_images,
                analyze_with_images=analyze_with_images,
                image_input_resolution_label=image_input_resolution_label,
                api_keys=api_keys,
            )
            processed_before_root += root_total
    finally:
        try:
            log("Running final Gemini Files cleanup across API keys...")
            cleanup_uploaded_files_for_keys(api_keys, log)
        except Exception as exc:  # noqa: BLE001
            log(f"Cleanup warning: {exc}")


# GUI application layer

class GeminiPdfGui:
    def __init__(self) -> None:
        self._enable_dpi_awareness()
        self.root = tk.Tk()
        self._apply_app_icon()
        self.root.title(UI_WINDOW_TITLE)
        self.root.geometry(UI_WINDOW_GEOMETRY)
        self.root.minsize(UI_WINDOW_MIN_WIDTH, UI_WINDOW_MIN_HEIGHT)
        self._apply_window_scaling()

        self.font_ui = (UI_FONT_FAMILY, UI_FONT_SIZE)
        self.font_title = (UI_FONT_TITLE_FAMILY, UI_FONT_SIZE)
        self.font_mono = (UI_FONT_MONO_FAMILY, UI_FONT_SIZE)
        self.font_input = (UI_FONT_FAMILY, UI_FONT_INPUT_SIZE)

        self.log_queue: queue.Queue[str] = queue.Queue()
        self.log_update_event = threading.Event()  # Event for UI responsiveness optimization
        self.worker: threading.Thread | None = None
        self.test_worker: threading.Thread | None = None
        self.count_worker: threading.Thread | None = None
        self.stop_event = threading.Event()

        self.api_key_var = tk.StringVar()
        self.dir_var = tk.StringVar(value=str(default_pdf_dir()))
        self.model_var = tk.StringVar(value=DEFAULT_MODEL)
        self.max_chars_var = tk.StringVar(value=str(DEFAULT_MAX_CHARS_GUI))
        self.max_retries_var = tk.StringVar(value=str(DEFAULT_MAX_RETRIES_GUI))
        self.file_delay_var = tk.StringVar(
            value=str(DEFAULT_FILE_DELAY_SECONDS))
        self.parallel_workers_var = tk.StringVar(
            value=str(DEFAULT_PARALLEL_WORKERS_GUI))
        self.output_path_var = tk.StringVar(value=str(default_output_dir()))
        self.image_output_path_var = tk.StringVar(
            value=str(default_image_output_dir()))
        self.todo_path_var = tk.StringVar(value=str(default_todo_dir()))
        self.output_language_var = tk.StringVar(
            value=DEFAULT_OUTPUT_LANGUAGE_LABEL)
        self.output_language_toggle_text_var = tk.StringVar(
            value=f"{normalize_output_language_label(DEFAULT_OUTPUT_LANGUAGE_LABEL).title()}"
        )
        self._language_trace_suspended = False
        self.output_language_var.trace_add(
            "write", self._on_output_language_var_changed)
        self.recursive_var = tk.BooleanVar(value=DEFAULT_RECURSIVE)
        self.overwrite_var = tk.BooleanVar(value=DEFAULT_OVERWRITE)
        self.enable_resume_var = tk.BooleanVar(value=DEFAULT_ENABLE_RESUME)
        self.prompt_section_visible = tk.BooleanVar(
            value=DEFAULT_PROMPT_SECTION_VISIBLE)
        self.use_skill_context_var = tk.BooleanVar(
            value=DEFAULT_USE_SKILL_CONTEXT)
        self.skill_context_disabled_by_preset = False
        self.current_skill_file_path = ""
        self.current_loaded_preset_name = ""
        self.export_pdf_images_var = tk.BooleanVar(
            value=DEFAULT_EXPORT_PDF_IMAGES)
        self.analyze_with_images_var = tk.BooleanVar(
            value=DEFAULT_ANALYZE_WITH_IMAGES)
        self.dry_run_var = tk.BooleanVar(value=CONFIG.DRY_RUN_DEFAULT)
        self.image_input_resolution_var = tk.StringVar(
            value=CONFIG.DEFAULT_IMAGE_INPUT_RESOLUTION)
        self.progress_var = tk.DoubleVar(value=0.0)
        self.progress_percent_var = tk.StringVar(value="0%")
        self.progress_count_var = tk.StringVar(value="0/0")
        self.progress_bar: ttk.Progressbar | None = None

        self._apply_styles()
        self._build_ui()
        self.root.after(UI_QUEUE_POLL_MS, self._drain_logs)

    def _enable_dpi_awareness(self) -> None:
        if os.name != "nt":
            return
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:  # noqa: BLE001
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:  # noqa: BLE001
                pass

    def _apply_app_icon(self) -> None:
        try:
            if APP_ICON_PATH.exists():
                self.root.iconbitmap(default=str(APP_ICON_PATH))
        except Exception:  # noqa: BLE001
            pass

    def _apply_window_scaling(self) -> None:
        try:
            # Keep widget sizing usable on HiDPI displays.
            dpi = self.root.winfo_fpixels("1i")
            scale = max(1.0, min(dpi / CONFIG.STANDARD_SCREEN_DPI, CONFIG.UI_SCALING_MAX))
            self.root.tk.call("tk", "scaling", scale)
        except Exception:  # noqa: BLE001
            pass

    def _apply_styles(self) -> None:
        self.root.configure(bg=UI_COLOR_APP_BG)
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        style.configure("App.TFrame", background=UI_COLOR_APP_BG)
        style.configure("Card.TFrame", background=UI_COLOR_CARD_BG)
        style.configure("App.TLabelframe",
                        background=UI_COLOR_APP_BG, borderwidth=UI_BORDER_WIDTH)
        style.configure("App.TLabelframe.Label", background=UI_COLOR_APP_BG,
                        foreground=UI_COLOR_TITLE, font=self.font_ui)
        style.configure("App.TLabel", background=UI_COLOR_APP_BG,
                        foreground=UI_COLOR_TEXT, font=self.font_ui)
        style.configure("Title.TLabel", background=UI_COLOR_APP_BG,
                        foreground=UI_COLOR_TITLE, font=self.font_title)
        style.configure(
            "Hint.TLabel",
            background=UI_COLOR_APP_BG,
            foreground=UI_COLOR_HINT,
            font=self.font_ui,
        )
        style.configure("CardTitle.TLabel", background=UI_COLOR_CARD_BG,
                        foreground=UI_COLOR_TITLE, font=self.font_ui)
        style.configure("CardHint.TLabel", background=UI_COLOR_CARD_BG,
                        foreground=UI_COLOR_HINT, font=self.font_ui)
        style.configure("TEntry", padding=UI_ENTRY_PADDING,
                        font=self.font_input)
        style.configure("TCombobox", padding=UI_COMBOBOX_PADDING,
                        font=self.font_input)
        self.root.option_add("*TCombobox*Listbox.font", self.font_input)
        style.configure(
            "Accent.TButton",
            font=self.font_ui,
            padding=UI_BUTTON_PADDING,
            foreground="#ffffff",
            background=UI_COLOR_ACCENT,
        )
        style.map(
            "Accent.TButton",
            background=[("active", UI_COLOR_ACCENT_ACTIVE),
                        ("disabled", UI_COLOR_ACCENT_DISABLED)],
        )
        style.configure(
            "PostRun.TButton",
            font=self.font_ui,
            padding=UI_BUTTON_PADDING,
            foreground="#0f172a",
            background="#bafdbc",
        )
        style.map(
            "PostRun.TButton",
            background=[("active", "#bafdbc"), ("disabled", "#dbeafe")],
        )
        style.configure(
            "Blue.Horizontal.TProgressbar",
            troughcolor="#dbeafe",
            background=UI_COLOR_PROGRESS_BLUE,
            lightcolor=UI_COLOR_PROGRESS_BLUE,
            darkcolor=UI_COLOR_PROGRESS_BLUE,
            bordercolor="#93c5fd",
        )

    def _build_ui(self) -> None:
        main = ttk.Frame(self.root, padding=UI_PADDING_MAIN,
                         style="App.TFrame")
        main.pack(fill="both", expand=True)

        main.columnconfigure(1, weight=1)
        main.rowconfigure(6, weight=1)

        ttk.Label(main, text="Gemini PDF Reader", style="Title.TLabel").grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, UI_PADDING_BUTTON_Y)
        )
        ttk.Label(
            main,
            text="PDF via text extraction. Choose API key, PDF folder, and model. Then click Run.",
            style="Hint.TLabel",
        ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(0, 10))

        self._build_input_card(main)
        self._build_prompt_card(main)
        self._build_action_bar(main)
        self._build_progress_and_log(main)

    def _build_input_card(self, main: ttk.Frame) -> None:
        input_card = ttk.Frame(
            main, padding=UI_PADDING_CARD, style="Card.TFrame")
        input_card.grid(row=2, column=0, columnspan=2, sticky="ew")
        input_card.columnconfigure(1, weight=1)

        ttk.Label(input_card, text="Gemini API Key", style="CardTitle.TLabel").grid(
            row=0, column=0, sticky="w", pady=UI_PADDING_ROW
        )
        ttk.Entry(input_card, textvariable=self.api_key_var,
                  show="*").grid(row=0, column=1, sticky="ew", pady=UI_PADDING_ROW)

        ttk.Label(input_card, text="PDF Directories", style="CardTitle.TLabel").grid(
            row=1, column=0, sticky="w", pady=UI_PADDING_ROW
        )
        dir_frame = ttk.Frame(input_card, style="Card.TFrame")
        dir_frame.grid(row=1, column=1, sticky="ew", pady=UI_PADDING_ROW)
        dir_frame.columnconfigure(0, weight=1)
        ttk.Entry(dir_frame, textvariable=self.dir_var).grid(
            row=0, column=0, sticky="ew")
        ttk.Button(dir_frame, text="Browse", command=self._choose_directory).grid(
            row=0, column=1, padx=(UI_PADDING_BUTTON_X, 0))

        ttk.Label(input_card, text="Model", style="CardTitle.TLabel").grid(
            row=2, column=0, sticky="w", pady=UI_PADDING_ROW)
        model_combo = ttk.Combobox(
            input_card, textvariable=self.model_var, values=MODEL_CHOICES)
        model_combo.grid(row=2, column=1, sticky="ew", pady=UI_PADDING_ROW)

        ttk.Label(input_card, text="Parameters", style="CardTitle.TLabel").grid(
            row=3, column=0, sticky="w", pady=UI_PADDING_ROW
        )
        parameter_row = ttk.Frame(input_card, style="Card.TFrame")
        parameter_row.grid(row=3, column=1, sticky="ew", pady=UI_PADDING_ROW)
        ttk.Label(parameter_row, text="Chars",
                  style="CardHint.TLabel").pack(side="left")
        ttk.Entry(parameter_row, textvariable=self.max_chars_var, width=9).pack(
            side="left", padx=(UI_PADDING_BUTTON_X, 14))
        ttk.Label(parameter_row, text="Retries",
                  style="CardHint.TLabel").pack(side="left")
        ttk.Entry(parameter_row, textvariable=self.max_retries_var, width=4).pack(
            side="left", padx=(UI_PADDING_BUTTON_X, 14))
        ttk.Label(parameter_row, text="Delay",
                  style="CardHint.TLabel").pack(side="left")
        ttk.Entry(parameter_row, textvariable=self.file_delay_var, width=4).pack(
            side="left", padx=(UI_PADDING_BUTTON_X, 14))
        ttk.Label(parameter_row, text="Workers",
                  style="CardHint.TLabel").pack(side="left")
        ttk.Entry(parameter_row, textvariable=self.parallel_workers_var, width=4).pack(
            side="left", padx=(UI_PADDING_BUTTON_X, 14))
        ttk.Label(parameter_row, text="Image Quality",
                  style="CardHint.TLabel").pack(side="left")
        ttk.Combobox(
            parameter_row,
            textvariable=self.image_input_resolution_var,
            values=CONFIG.IMAGE_INPUT_RESOLUTION_CHOICES,
            state="readonly",
            width=8,
        ).pack(side="left", padx=(UI_PADDING_BUTTON_X, 0))
        ttk.Label(parameter_row, text="Language", style="CardHint.TLabel").pack(
            side="left", padx=(14, 0))
        ttk.Button(
            parameter_row,
            textvariable=self.output_language_toggle_text_var,
            command=self._toggle_output_language,
        ).pack(
            side="left", padx=(UI_PADDING_BUTTON_X, 0)
        )

        ttk.Label(input_card, text="Output Path", style="CardTitle.TLabel").grid(
            row=4, column=0, sticky="w", pady=UI_PADDING_ROW
        )
        out_frame = ttk.Frame(input_card, style="Card.TFrame")
        out_frame.grid(row=4, column=1, sticky="ew", pady=UI_PADDING_ROW)
        out_frame.columnconfigure(0, weight=1)
        ttk.Entry(out_frame, textvariable=self.output_path_var).grid(
            row=0, column=0, sticky="ew")
        ttk.Button(out_frame, text="Browse", command=self._choose_output_directory).grid(
            row=0, column=1, padx=(UI_PADDING_BUTTON_X, 0)
        )

        ttk.Label(input_card, text="Image Output Path", style="CardTitle.TLabel").grid(
            row=5, column=0, sticky="w", pady=UI_PADDING_ROW
        )
        image_out_frame = ttk.Frame(input_card, style="Card.TFrame")
        image_out_frame.grid(row=5, column=1, sticky="ew", pady=UI_PADDING_ROW)
        image_out_frame.columnconfigure(0, weight=1)
        ttk.Entry(image_out_frame, textvariable=self.image_output_path_var).grid(
            row=0, column=0, sticky="ew")
        ttk.Button(image_out_frame, text="Browse", command=self._choose_image_output_directory).grid(
            row=0, column=1, padx=(UI_PADDING_BUTTON_X, 0)
        )

        ttk.Label(input_card, text="Todo Path", style="CardTitle.TLabel").grid(
            row=6, column=0, sticky="w", pady=UI_PADDING_ROW
        )
        todo_frame = ttk.Frame(input_card, style="Card.TFrame")
        todo_frame.grid(row=6, column=1, sticky="ew", pady=UI_PADDING_ROW)
        todo_frame.columnconfigure(0, weight=1)
        ttk.Entry(todo_frame, textvariable=self.todo_path_var).grid(
            row=0, column=0, sticky="ew")
        ttk.Button(todo_frame, text="Browse", command=self._choose_todo_directory).grid(
            row=0, column=1, padx=(UI_PADDING_BUTTON_X, 0)
        )

        option_row = ttk.Frame(input_card, style="Card.TFrame")
        option_row.grid(row=7, column=0, columnspan=2,
                        sticky="w", pady=UI_PADDING_ROW)
        ttk.Checkbutton(option_row, text="Overwrite existing outputs", variable=self.overwrite_var).pack(
            side="left", padx=(0, 16)
        )
        ttk.Checkbutton(option_row, text="Traverse all subfolders for PDFs", variable=self.recursive_var).pack(
            side="left", padx=(0, 16)
        )
        ttk.Checkbutton(option_row, text="Enable Resume",
                        variable=self.enable_resume_var).pack(side="left", padx=(0, 16))
        ttk.Checkbutton(
            option_row,
            text=UI_USE_SKILL_CONTEXT_TEXT,
            variable=self.use_skill_context_var,
            command=self._on_skill_context_toggle,
        ).pack(
            side="left", padx=(0, 16)
        )
        ttk.Checkbutton(option_row, text=UI_EXPORT_PDF_IMAGES_TEXT, variable=self.export_pdf_images_var).pack(
            side="left", padx=(0, 16)
        )
        ttk.Checkbutton(option_row, text=UI_ANALYZE_WITH_IMAGES_TEXT,
                        variable=self.analyze_with_images_var).pack(side="left")
        ttk.Checkbutton(option_row, text="Dry Run (scan only)", variable=self.dry_run_var).pack(side="left", padx=(16, 0))

    def _build_prompt_card(self, main: ttk.Frame) -> None:
        self.prompt_card = ttk.LabelFrame(
            main,
            text=UI_PROMPT_SECTION_HINT,
            style="App.TLabelframe",
        )
        self.prompt_card.grid(
            row=3,
            column=0,
            columnspan=2,
            sticky="ew",
            pady=(0, UI_PADDING_ROW),
        )
        self.prompt_card.columnconfigure(1, weight=1)

        header_frame = ttk.Frame(self.prompt_card, style="App.TFrame")
        header_frame.grid(row=0, column=0, columnspan=2, sticky="ew", padx=2, pady=2)
        header_frame.columnconfigure(1, weight=1)

        control_frame = ttk.Frame(header_frame, style="App.TFrame")
        control_frame.pack(side="left", padx=0)

        self.prompt_toggle_btn = ttk.Button(
            control_frame,
            text=f"{UI_PROMPT_HIDE_BUTTON_TEXT} {UI_PROMPT_HEADER_TITLE}",
            command=self._toggle_prompt_visibility,
        )
        self.prompt_toggle_btn.pack(side="left", padx=(0, 5), pady=0)

        self.reset_prompt_btn = ttk.Button(
            control_frame,
            text=UI_PROMPT_RESET_BUTTON_TEXT,
            command=self._reset_prompt,
        )
        self.reset_prompt_btn.pack(side="left", padx=(0, 5))

        self.refresh_prompt_btn = ttk.Button(
            control_frame,
            text="Refresh",
            command=self._refresh_prompt_content,
        )
        self.refresh_prompt_btn.pack(side="left", padx=(0, 5))

        self.clear_prompt_btn = ttk.Button(
            control_frame,
            text="Clear",
            command=self._clear_prompt,
        )
        self.clear_prompt_btn.pack(side="left", padx=0)

        preset_frame = ttk.Frame(header_frame, style="App.TFrame")
        preset_frame.pack(side="right", padx=0)
        ttk.Label(preset_frame, text="Presets:", style="CardHint.TLabel").pack(side="left", padx=(0, 5))

        for preset_name in MAIN_PROMPT_PRESETS.keys():
            ttk.Button(
                preset_frame,
                text=preset_name,
                command=lambda pn=preset_name: self._load_preset_prompt(pn),
                width=15,
            ).pack(side="left", padx=(0, 3))

        self.load_skill_btn = ttk.Button(
            preset_frame,
            text="Load Skill",
            command=self._load_skill_file,
            width=12,
        )
        self.load_skill_btn.pack(side="left", padx=(0, 0))

        self.prompt_text = scrolledtext.ScrolledText(
            self.prompt_card,
            width=80,
            height=UI_PROMPT_HEIGHT,
            bg=UI_COLOR_PROMPT_BG,
            fg=UI_COLOR_PROMPT_TEXT,
            font=self.font_mono,
            wrap="word",
        )
        self.prompt_text.grid(row=1, column=0, columnspan=2, sticky="ew", padx=2, pady=2)

        self.prompt_card.columnconfigure(0, weight=1)
        self.prompt_card.rowconfigure(1, weight=0)
        self._refresh_prompt_from_controls()
        self._update_prompt_visibility()

    def _toggle_prompt_visibility(self) -> None:
        self.prompt_section_visible.set(not self.prompt_section_visible.get())
        self._update_prompt_visibility()

    def _update_prompt_visibility(self) -> None:
        if not hasattr(self, "prompt_text") or self.prompt_toggle_btn is None:
            return

        if self.prompt_section_visible.get():
            self.prompt_text.grid()
            self.prompt_toggle_btn.configure(text=f"{UI_PROMPT_HIDE_BUTTON_TEXT} {UI_PROMPT_HEADER_TITLE}")
        else:
            self.prompt_text.grid_remove()
            self.prompt_toggle_btn.configure(text=f"{UI_PROMPT_SHOW_BUTTON_TEXT} {UI_PROMPT_HEADER_TITLE}")

    def _build_action_bar(self, main: ttk.Frame) -> None:
        btn_frame = ttk.Frame(main, style="App.TFrame")
        btn_frame.grid(row=4, column=0, columnspan=2, sticky="ew",
                       pady=(UI_PADDING_BUTTON_Y, UI_PADDING_ROW))
        btn_frame.columnconfigure(0, weight=1)

        config_btn_frame = ttk.Frame(btn_frame, style="App.TFrame")
        config_btn_frame.pack(side="left")
        self.load_config_btn = ttk.Button(
            config_btn_frame, text="Load Config", command=self._load_config)
        self.load_config_btn.pack(side="left", padx=(0, UI_PADDING_BUTTON_X))
        self.save_config_btn = ttk.Button(
            config_btn_frame, text="Save Config", command=self._save_config)
        self.save_config_btn.pack(side="left", padx=(0, UI_PADDING_BUTTON_X))
        self.open_logs_btn = ttk.Button(
            config_btn_frame, text="Open Logs", command=self._open_logs_folder)
        self.open_logs_btn.pack(side="left", padx=(0, UI_PADDING_BUTTON_X))

        self.stop_btn = ttk.Button(
            btn_frame, text="⏹ Stop", command=self._request_stop, state="disabled")
        self.stop_btn.pack(side="right", padx=(0, UI_PADDING_BUTTON_X))
        self.post_process_btn = ttk.Button(
            btn_frame, text="Post Process", command=self._open_post_process_panel)
        self.post_process_btn.pack(side="right", padx=(0, UI_PADDING_BUTTON_X))
        self.count_btn = ttk.Button(
            btn_frame, text="Count Chars", command=self._count_pdf_chars)
        self.count_btn.pack(side="right", padx=(0, UI_PADDING_BUTTON_X))
        self.test_btn = ttk.Button(
            btn_frame, text="🧪 Test API", command=self._test_api)
        self.test_btn.pack(side="right", padx=(0, UI_PADDING_BUTTON_X))
        self.run_btn = ttk.Button(
            btn_frame, text="▶ Run", style="Accent.TButton", command=self._start_run)
        self.run_btn.pack(side="right")

    def _build_progress_and_log(self, main: ttk.Frame) -> None:
        progress_frame = ttk.Frame(main, style="App.TFrame")
        progress_frame.grid(row=5, column=0, columnspan=2,
                            sticky="ew", pady=(UI_PADDING_ROW, UI_PADDING_ROW))
        progress_frame.columnconfigure(1, weight=1)
        progress_frame.columnconfigure(2, weight=0)
        progress_frame.columnconfigure(3, weight=0)
        ttk.Label(progress_frame, text="Progress", style="Hint.TLabel").grid(
            row=0, column=0, sticky="w")
        self.progress_bar = ttk.Progressbar(
            progress_frame,
            variable=self.progress_var,
            style="Blue.Horizontal.TProgressbar",
            maximum=100.0,
            mode="determinate",
            length=300,
        )
        self.progress_bar.grid(
            row=0, column=1, sticky="ew", padx=(UI_PADDING_ROW, 0))
        ttk.Label(progress_frame, textvariable=self.progress_percent_var, style="Hint.TLabel").grid(
            row=0, column=2, sticky="e", padx=(10, 0)
        )
        ttk.Label(progress_frame, textvariable=self.progress_count_var, style="Hint.TLabel").grid(
            row=0, column=3, sticky="e", padx=(10, 0)
        )

        log_card = ttk.Frame(
            main, padding=UI_PADDING_CARD, style="Card.TFrame")
        log_card.grid(row=6, column=0, columnspan=2, sticky="nsew")
        log_card.columnconfigure(0, weight=1)
        log_card.rowconfigure(1, weight=1)
        ttk.Label(log_card, text="Run Log", style="CardTitle.TLabel").grid(
            row=0, column=0, sticky="w", pady=(0, UI_PADDING_ROW))

        self.log_text = scrolledtext.ScrolledText(
            log_card,
            wrap="word",
            height=UI_LOG_HEIGHT,
            state="disabled",
            font=self.font_mono,
            bg=UI_COLOR_LOG_BG,
            fg=UI_COLOR_LOG_TEXT,
            insertbackground=UI_COLOR_LOG_TEXT,
            relief="solid",
            borderwidth=UI_BORDER_WIDTH,
        )
        self.log_text.grid(row=1, column=0, sticky="nsew")
        self.log_text.tag_configure("log-info", foreground=UI_COLOR_LOG_TEXT)
        self.log_text.tag_configure("log-success", foreground="#7dd3fc")
        self.log_text.tag_configure("log-warn", foreground="#fbbf24")
        self.log_text.tag_configure("log-error", foreground="#f87171")
        self.log_text.tag_configure("log-dry", foreground="#86efac")
        self.log_text.tag_configure("log-step", foreground="#c4b5fd")

    def _reset_prompt(self) -> None:
        self.skill_context_disabled_by_preset = False
        self.current_loaded_preset_name = ""
        self.use_skill_context_var.set(True)
        self._refresh_prompt_from_controls()

    def _refresh_prompt_from_controls(self) -> None:
        """Refresh prompt text from current output language and skill toggle state."""
        global SKILL_PROMPT

        if not self.current_loaded_preset_name and self.use_skill_context_var.get():
            if self.current_skill_file_path:
                refreshed = self._read_skill_file(self.current_skill_file_path)
                if refreshed:
                    SKILL_PROMPT = refreshed
            else:
                SKILL_PROMPT = load_paper_analysis_prompt(force_reload=True)

        prompt_value = build_default_prompt(
            self.output_language_var.get(),
            self.use_skill_context_var.get(),
            force_reload=True,
        )
        if self.current_loaded_preset_name:
            preset_text = MAIN_PROMPT_PRESETS.get(self.current_loaded_preset_name, "")
            if preset_text:
                lang_key = normalize_output_language_label(self.output_language_var.get())
                lang_suffix = LANGUAGE_PROMPT_SUFFIX_BY_LABEL.get(
                    lang_key,
                    LANGUAGE_PROMPT_SUFFIX_BY_LABEL["en"],
                )
                prompt_value = preset_text + (f"\n\n{lang_suffix}" if lang_suffix else "")

        self.prompt_text.delete("1.0", "end")
        self.prompt_text.insert("1.0", prompt_value)

    def _refresh_prompt_content(self) -> None:
        self._refresh_prompt_from_controls()

    def _clear_prompt(self) -> None:
        self.prompt_text.delete("1.0", "end")

    def _read_skill_file(self, file_path: str) -> str:
        return read_skill_md(file_path)

    def _load_skill_file(self) -> None:
        file_path = filedialog.askopenfilename(
            title="Select Skill Markdown File",
            initialdir=str(Path.cwd()),
            filetypes=[("Markdown files", "*.md"), ("Text files", "*.txt"), ("All files", "*.*")],
        )
        if not file_path:
            return

        content = self._read_skill_file(file_path)
        if not content:
            messagebox.showerror("Load Skill", "Failed to read selected skill file.")
            return

        global SKILL_PROMPT
        SKILL_PROMPT = content
        self.current_skill_file_path = file_path
        self.current_loaded_preset_name = ""
        self.skill_context_disabled_by_preset = False
        self.use_skill_context_var.set(True)
        self._refresh_prompt_from_controls()

    def _load_preset_prompt(self, preset_name: str) -> None:
        preset_text = MAIN_PROMPT_PRESETS.get(preset_name)
        if not preset_text:
            return
        self.current_loaded_preset_name = preset_name
        self.skill_context_disabled_by_preset = True
        self.use_skill_context_var.set(False)
        self._refresh_prompt_from_controls()

    def _strip_skill_context_from_prompt(self, prompt_text: str) -> str:
        """Remove injected skill wrapper/content from a prompt for strong UI consistency."""
        text = (prompt_text or "").strip()
        if not text:
            return ""

        marker = "# User Additional Prompt"
        if text.lstrip().startswith("# Skill Context") and marker in text:
            return text.split(marker, 1)[1].strip()

        skill_variants = {
            build_default_prompt("en", use_skill_context=True),
            build_default_prompt("zh", use_skill_context=True),
            build_default_prompt(
                self.output_language_var.get(), use_skill_context=True),
        }
        for skill_text in skill_variants:
            if skill_text:
                text = text.replace(skill_text, "").strip()

        text = re.sub(r"(?im)^#\s*skill\s+context\s*$", "", text).strip()
        return text

    def _on_output_language_var_changed(self, *_args: object) -> None:
        """Keep language state normalized and UI text in sync on any variable update."""
        if self._language_trace_suspended:
            return
        normalized = normalize_output_language_label(
            self.output_language_var.get())
        if self.output_language_var.get() != normalized:
            self._language_trace_suspended = True
            self.output_language_var.set(normalized)
            self._language_trace_suspended = False
        self._sync_output_language_toggle_text()
        if hasattr(self, "prompt_text"):
            self._refresh_prompt_from_controls()

    def _sync_output_language_toggle_text(self) -> None:
        label = normalize_output_language_label(self.output_language_var.get())
        self.output_language_toggle_text_var.set(f"{label.title()}")

    def _toggle_output_language(self) -> None:
        current_label = normalize_output_language_label(
            self.output_language_var.get())
        new_label = "zh" if current_label == "en" else "en"
        self.output_language_var.set(new_label)

    def _on_skill_context_toggle(self) -> None:
        if self.skill_context_disabled_by_preset and self.use_skill_context_var.get():
            self.skill_context_disabled_by_preset = False
            self.current_loaded_preset_name = ""
            self._refresh_prompt_from_controls()
            return

        if self.use_skill_context_var.get():
            self.current_loaded_preset_name = ""
            return
        current_prompt = self.prompt_text.get("1.0", "end").strip()
        cleaned_prompt = self._strip_skill_context_from_prompt(current_prompt)
        if not cleaned_prompt:
            cleaned_prompt = build_default_prompt(
                self.output_language_var.get(), use_skill_context=False, force_reload=True)
        self.prompt_text.delete("1.0", "end")
        self.prompt_text.insert("1.0", cleaned_prompt)

    def _toggle_prompt_section(self) -> None:
        self._toggle_prompt_visibility()

    def _config_defaults(self) -> dict:
        """Default config values for schema-based save/load."""
        defaults = build_cfg_defaults(
            dir_path=str(default_pdf_dir()),
            model=DEFAULT_MODEL,
            max_retries=str(DEFAULT_MAX_RETRIES_GUI),
            file_delay=str(DEFAULT_FILE_DELAY_SECONDS),
            parallel_workers=str(DEFAULT_PARALLEL_WORKERS_GUI),
            output_path=str(default_output_dir()),
            image_output_path=str(default_image_output_dir()),
            todo_path=str(default_todo_dir()),
            output_language=DEFAULT_OUTPUT_LANGUAGE_LABEL,
            recursive=DEFAULT_RECURSIVE,
            overwrite=DEFAULT_OVERWRITE,
            enable_resume=DEFAULT_ENABLE_RESUME,
            dry_run=CONFIG.DRY_RUN_DEFAULT,
            use_skill_context=DEFAULT_USE_SKILL_CONTEXT,
            export_pdf_images=DEFAULT_EXPORT_PDF_IMAGES,
            image_input_resolution=CONFIG.DEFAULT_IMAGE_INPUT_RESOLUTION,
        )
        defaults.update(
            {
                "max_chars": str(DEFAULT_MAX_CHARS_GUI),
                "prompt_section_visible": DEFAULT_PROMPT_SECTION_VISIBLE,
                "analyze_with_images": DEFAULT_ANALYZE_WITH_IMAGES,
                "skill_file_path": "",
                "loaded_preset_name": "",
                "skill_disabled_by_preset": False,
            }
        )
        return defaults

    def _config_schema(self) -> list[tuple[str, tk.Variable]]:
        """Mapping between persisted config keys and Tk variables."""
        return [
            ("api_key", self.api_key_var),
            ("dir", self.dir_var),
            ("model", self.model_var),
            ("max_chars", self.max_chars_var),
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
            ("prompt_section_visible", self.prompt_section_visible),
            ("use_skill_context", self.use_skill_context_var),
            ("export_pdf_images", self.export_pdf_images_var),
            ("analyze_with_images", self.analyze_with_images_var),
            ("image_input_resolution", self.image_input_resolution_var),
        ]

    def _normalize_loaded_config_keys(self, config_dict: dict) -> dict:
        """Normalize legacy config keys to current schema for backward compatibility."""
        return norm_legacy_cfg(config_dict)

    def _serialize_config(self) -> dict:
        """Serialize UI state using schema mapping."""
        config_dict = ser_cfg(self._config_schema())
        config_dict["prompt"] = self.prompt_text.get("1.0", "end").strip()
        config_dict["skill_file_path"] = self.current_skill_file_path
        config_dict["loaded_preset_name"] = self.current_loaded_preset_name
        config_dict["skill_disabled_by_preset"] = self.skill_context_disabled_by_preset
        return config_dict

    def _restore_config(self, config_dict: dict) -> None:
        """Restore UI state using schema mapping and defaults."""
        defaults = self._config_defaults()
        normalized = restore_cfg(self._config_schema(), config_dict, defaults)
        self.output_language_var.set(
            normalize_output_language_label(self.output_language_var.get()))
        self.image_input_resolution_var.set(
            normalize_image_input_resolution_label(self.image_input_resolution_var.get()))
        self.prompt_text.delete("1.0", "end")
        prompt = normalized.get("prompt")
        self.current_skill_file_path = normalized.get("skill_file_path", defaults["skill_file_path"])
        self.current_loaded_preset_name = normalized.get("loaded_preset_name", defaults["loaded_preset_name"])
        self.skill_context_disabled_by_preset = bool(normalized.get("skill_disabled_by_preset", defaults["skill_disabled_by_preset"]))

        if self.current_skill_file_path:
            loaded_skill = self._read_skill_file(self.current_skill_file_path)
            if loaded_skill:
                global SKILL_PROMPT
                SKILL_PROMPT = loaded_skill

        if prompt is None:
            prompt = build_default_prompt(
                self.output_language_var.get(),
                self.use_skill_context_var.get(),
            )
        if not self.use_skill_context_var.get():
            prompt = self._strip_skill_context_from_prompt(prompt)
            if not prompt:
                prompt = build_default_prompt(
                    self.output_language_var.get(), use_skill_context=False)
        self.prompt_text.insert("1.0", prompt)
        self.image_input_resolution_var.set(
            normalize_image_input_resolution_label(self.image_input_resolution_var.get()))
        self._update_prompt_visibility()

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

            # Validate save path is writable
            save_dir = Path(target_path).parent
            if not save_dir.exists():
                try:
                    save_dir.mkdir(parents=True, exist_ok=True)
                except Exception as e:  # noqa: BLE001
                    messagebox.showerror(
                        "Cannot Create Directory", f"Cannot create directory: {save_dir}\n{e}")
                    return

            if not os.access(save_dir, os.W_OK):
                messagebox.showerror("Permission Denied",
                                     f"Cannot write to directory: {save_dir}")
                return

            config_dict = self._serialize_config()
            if ConfigManager.save_config(config_dict, file_path=target_path):
                messagebox.showinfo(
                    "Config Saved", f"Configuration saved to {Path(target_path).name}")
            else:
                messagebox.showerror(
                    "Save Failed", "Failed to save configuration. Check disk space or permissions.")
        except Exception as exc:  # noqa: BLE001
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

            # Validate file exists and is readable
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

            # Validate config has required keys
            normalized = self._normalize_loaded_config_keys(config_dict)
            required_keys = {"dir", "model", "output_path"}
            missing_keys = required_keys - set(normalized.keys())
            if missing_keys:
                messagebox.showwarning(
                    "Incomplete Config",
                    f"Config is missing keys: {', '.join(missing_keys)}\nLoading partial config..."
                )

            self._restore_config(config_dict)
            messagebox.showinfo(
                "Config Loaded", f"Configuration loaded from {Path(target_path).name}")
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Load Error", f"Error loading config: {exc}")

    def _open_directory_in_file_manager(self, folder: Path) -> bool:
        """Open a folder with the OS file manager. Returns True on success."""
        try:
            if not folder.exists() or not folder.is_dir():
                messagebox.showerror(
                    "Invalid Folder", f"Directory not found: {folder}")
                return False
            if sys.platform == "win32":
                os.startfile(str(folder))
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(folder)])
            else:
                subprocess.Popen(["xdg-open", str(folder)])
            return True
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Open Folder Error",
                                 f"Could not open folder: {exc}")
            return False

    def _open_logs_folder(self) -> None:
        """Open the logs folder in the file manager."""
        try:
            logs_dir = ConfigManager.LOG_DIR
            if not logs_dir.exists():
                messagebox.showinfo(
                    "No Logs", f"Logs directory does not exist yet: {logs_dir}")
                return
            self._open_directory_in_file_manager(logs_dir)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Error", f"Could not open logs folder: {exc}")

    def _request_stop(self) -> None:
        if self.worker and self.worker.is_alive():
            self.stop_event.set()
            self.log_queue.put(
                "Stop requested. Finishing current step and cancelling...")
            self.stop_btn.configure(state="disabled")

    def _is_any_worker_running(self) -> bool:
        return any(
            worker is not None and worker.is_alive()
            for worker in (self.worker, self.test_worker, self.count_worker)
        )

    def _set_action_buttons(self, running: bool) -> None:
        if running:
            self.run_btn.configure(state="disabled")
            self.stop_btn.configure(state="normal")
            self.test_btn.configure(state="disabled")
            self.count_btn.configure(state="disabled")
            if hasattr(self, "post_process_btn"):
                self.post_process_btn.configure(state="disabled")
            return
        self.run_btn.configure(state="normal")
        self.stop_btn.configure(state="disabled")
        self.test_btn.configure(state="normal")
        self.count_btn.configure(state="normal")
        if hasattr(self, "post_process_btn"):
            self.post_process_btn.configure(state="normal")

    def _parse_int_with_min(self, value: str, field_name: str, min_value: int) -> int | None:
        parsed = self._parse_int(value, field_name)
        if parsed is None:
            return None
        if parsed < min_value:
            messagebox.showerror(
                f"Invalid {field_name}", f"{field_name} must be >= {min_value}.")
            return None
        return parsed

    def _validate_post_process_inputs(self, md_dir_var: tk.StringVar, post_output_dir_var: tk.StringVar,
                                      min_score_var: tk.StringVar, top_n_var: tk.StringVar) -> tuple[Path, Path, float, int] | None:
        """Validate Post Process panel inputs and return parsed values or None on error."""
        try:
            is_valid, error_msg, parsed = parse_post_process_inputs(
                md_dir_var.get(),
                post_output_dir_var.get(),
                min_score_var.get(),
                top_n_var.get(),
            )
            if not is_valid or parsed is None:
                messagebox.showerror("Validation Error", error_msg)
                return None
            md_root = parsed.md_root
            post_output_dir = parsed.post_output_dir
            post_output_dir.mkdir(parents=True, exist_ok=True)
            min_score = parsed.min_score
            top_n = parsed.top_n
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Validation Error", f"Error validating inputs: {exc}")
            return None
        return md_root, post_output_dir, min_score, top_n

    def _validate_gemini_analysis_inputs(self, csv_path_str: str, model_var: tk.StringVar,
                                         second_prompt_text: scrolledtext.ScrolledText, post_output_dir_var: tk.StringVar,
                                         max_chars_var: tk.StringVar) -> tuple[str, Path, str, str, Path, int, int] | None:
        """Validate inputs for Gemini Analysis (first-turn initialization) and return parsed values or None on error."""
        try:
            is_valid, error_msg, parsed = parse_gemini_analysis_inputs(
                self.api_key_var.get(),
                csv_path_str,
                model_var.get(),
                second_prompt_text.get("1.0", "end"),
                post_output_dir_var.get(),
                self.max_retries_var.get(),
                max_chars_var.get(),
            )
            if not is_valid or parsed is None:
                messagebox.showerror("Validation Error", error_msg)
                return None
            api_key = parsed.api_key
            csv_path = parsed.csv_path
            second_pass_model = parsed.second_pass_model
            second_pass_prompt = parsed.second_pass_prompt
            post_output_dir = parsed.post_output_dir
            post_output_dir.mkdir(parents=True, exist_ok=True)
            max_retries = parsed.max_retries
            max_chars = parsed.max_chars
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Validation Error", f"Error validating inputs: {exc}")
            return None
        return api_key, csv_path, second_pass_model, second_pass_prompt, post_output_dir, max_retries, max_chars

    def _validate_ask_inputs(self, second_prompt_text: scrolledtext.ScrolledText,
                             post_output_dir_var: tk.StringVar) -> tuple[str, Path, int] | None:
        """Validate inputs for Ask (follow-up turn) and return parsed values or None on error."""
        try:
            is_valid, error_msg, parsed = parse_ask_inputs(
                second_prompt_text.get("1.0", "end"),
                post_output_dir_var.get(),
                self.max_retries_var.get(),
            )
            if not is_valid or parsed is None:
                messagebox.showerror("Validation Error", error_msg)
                return None
            second_pass_prompt = parsed.second_pass_prompt
            post_output_dir = parsed.post_output_dir
            post_output_dir.mkdir(parents=True, exist_ok=True)
            max_retries = parsed.max_retries
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Validation Error", f"Error validating inputs: {exc}")
            return None
        return second_pass_prompt, post_output_dir, max_retries

    def _test_api(self) -> None:
        if self._is_any_worker_running():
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

        # Validate model
        is_valid, error_msg = InputValidator.validate_model(model)
        if not is_valid:
            messagebox.showerror("Invalid Model", error_msg)
            return

        self._set_action_buttons(running=True)
        self.stop_btn.configure(state="disabled")
        self.log_queue.put(f"Testing API with model: {model}...")

        def worker() -> None:
            try:
                last_error = ""
                for index, api_key in enumerate(api_keys, start=1):
                    try:
                        client = genai.Client(api_key=api_key)
                        response = client.models.generate_content(
                            model=model, contents=UI_TEST_API_PROMPT)
                        text = (response.text or "").strip()
                        if not text:
                            raise ValueError(
                                "API test failed: Empty response from model")
                        preview = text[:160] if text else "<empty response>"
                        self.log_queue.put(
                            f"✅ API test success using key {index}/{len(api_keys)}. Response: {preview}")
                        return
                    except Exception as exc:  # noqa: BLE001
                        last_error = str(exc)
                        self.log_queue.put(
                            f"  Key {index}/{len(api_keys)} failed: {short_error_message(last_error)}")
                        if index < len(api_keys) and should_rotate_api_key(last_error):
                            continue
                        raise
                if last_error:
                    raise ValueError(last_error)
            except Exception as exc:  # noqa: BLE001
                detail = str(exc)
                self.log_queue.put(
                    f"❌ API test failed: {short_error_message(detail)}")
            finally:
                self.root.after(
                    0, lambda: self._set_action_buttons(running=False))

        self.test_worker = threading.Thread(target=worker, daemon=True)
        self.test_worker.start()

    def _count_pdf_chars(self) -> None:
        if self._is_any_worker_running():
            messagebox.showinfo(
                "Busy", "Another operation is already in progress.")
            return

        # Validate PDF directories
        is_valid, error_msg, root_dirs = InputValidator.validate_multiple_directories(
            self.dir_var.get())
        if not is_valid:
            messagebox.showerror("Invalid PDF Directories", error_msg)
            return

        # Validate max chars
        is_valid, error_msg, max_chars = InputValidator.validate_integer(
            self.max_chars_var.get(), "Max Chars", min_value=100
        )
        if not is_valid:
            messagebox.showerror("Invalid Max Chars", error_msg)
            return

        # Validate parallel workers
        is_valid, error_msg, parallel_workers = InputValidator.validate_integer(
            self.parallel_workers_var.get(), "Workers", min_value=1, max_value=32
        )
        if not is_valid:
            messagebox.showerror("Invalid Workers", error_msg)
            return

        recursive = self.recursive_var.get()
        self.stop_event.clear()
        self._set_action_buttons(running=True)
        self.log_queue.put("Counting extractable chars from PDFs...")

        def worker() -> None:
            try:
                total_chars = 0
                counted_files = 0
                failed_files = 0
                for root_dir in root_dirs:
                    if self.stop_event.is_set():
                        self.log_queue.put("Count chars cancelled by user.")
                        break

                    # Handle both directory and single PDF file paths
                    if root_dir.is_file() and root_dir.suffix.lower() == ".pdf":
                        pdf_files = [root_dir]
                    else:
                        pdf_files = list(find_pdfs(root_dir, recursive=recursive))
                    
                    if not pdf_files:
                        self.log_queue.put(
                            f"No PDF files found in: {root_dir}")
                        continue

                    self.log_queue.put(
                        f"Found {len(pdf_files)} PDF(s) in {root_dir}")

                    with ThreadPoolExecutor(max_workers=parallel_workers) as pool:
                        future_map = {
                            pool.submit(extract_pdf_text, pdf_path, max_chars=max_chars): pdf_path
                            for pdf_path in pdf_files
                        }
                        processed = 0
                        cancel_requested = False
                        for future in as_completed(future_map):
                            pdf_path = future_map[future]
                            display_name = build_pdf_display_name(
                                root_dir, pdf_path)
                            if self.stop_event.is_set():
                                cancel_requested = True
                                break
                            processed += 1
                            try:
                                file_chars = len(future.result())
                                total_chars += file_chars
                                counted_files += 1
                                self.log_queue.put(
                                    f"[{processed}/{len(pdf_files)}] {display_name}: {file_chars:,} chars"
                                )
                            except Exception as exc:  # noqa: BLE001
                                failed_files += 1
                                self.log_queue.put(
                                    f"[{processed}/{len(pdf_files)}] {display_name}: failed ({short_error_message(str(exc))})"
                                )

                        if cancel_requested:
                            for pending in future_map:
                                pending.cancel()
                            pool.shutdown(wait=False, cancel_futures=True)
                            self.log_queue.put(
                                "Count chars cancelled by user.")
                            break

                    if self.stop_event.is_set():
                        break

                avg_chars = int(
                    total_chars / counted_files) if counted_files else 0
                self.log_queue.put("")
                self.log_queue.put("PDF char stats")
                self.log_queue.put(f"Counted files: {counted_files}")
                self.log_queue.put(f"Failed files: {failed_files}")
                self.log_queue.put(f"Total chars: {total_chars:,}")
                self.log_queue.put(f"Average chars/file: {avg_chars:,}")
            except Exception as exc:  # noqa: BLE001
                self.log_queue.put(
                    f"Count chars failed: {short_error_message(str(exc))}")
            finally:
                self.stop_event.clear()
                self.root.after(
                    0, lambda: self._set_action_buttons(running=False))

        self.count_worker = threading.Thread(target=worker, daemon=True)
        self.count_worker.start()

    def _choose_dir_for_var(self, target_var: tk.StringVar) -> None:
        """Open a directory picker and write the selected path into target_var."""
        initial = target_var.get().strip() or str(Path.cwd())
        path = filedialog.askdirectory(initialdir=initial)
        if path:
            target_var.set(path)

    def _choose_file_for_var(
            self,
            target_var: tk.StringVar,
            title: str,
            filetypes: list[tuple[str, str]],
            fallback_dir: str = "",
    ) -> None:
        """Open a file picker and write the selected path into target_var."""
        initial = target_var.get().strip() or fallback_dir or str(Path.cwd())
        initial_path = Path(initial)
        if initial_path.exists():
            initial_dir = initial_path if initial_path.is_dir() else initial_path.parent
        else:
            initial_dir = Path.cwd()
        chosen = filedialog.askopenfilename(
            title=title,
            initialdir=str(initial_dir),
            filetypes=filetypes,
        )
        if chosen:
            target_var.set(chosen)

    def _choose_directory(self) -> None:
        self._choose_dir_for_var(self.dir_var)

    def _choose_output_directory(self) -> None:
        self._choose_dir_for_var(self.output_path_var)

    def _choose_image_output_directory(self) -> None:
        self._choose_dir_for_var(self.image_output_path_var)

    def _choose_todo_directory(self) -> None:
        self._choose_dir_for_var(self.todo_path_var)

    def _pp_log(self, ctx: PostProcessPanelContext, message: str) -> None:
        def _append() -> None:
            try:
                ctx.log_box.configure(state="normal")
                timestamp = time.strftime("%H:%M:%S")
                tag = self._classify_log_tag(message)
                ctx.log_box.insert("end", f"{timestamp} | {message}\n", (tag,))
                ctx.log_box.see("end")
                ctx.log_box.configure(state="disabled")
            except tk.TclError:
                pass  # Log box was destroyed, ignore
        try:
            if ctx.panel.winfo_exists():
                ctx.panel.after(0, _append)
        except tk.TclError:
            pass  # Panel was destroyed, ignore

    def _pp_set_progress(self, ctx: PostProcessPanelContext, current: int, total: int) -> None:
        total = max(0, total)
        current = max(0, min(current, total if total > 0 else current))
        pct = (current / total) * 100.0 if total > 0 else 0.0
        try:
            ctx.progress_var.set(pct)
            ctx.progress_percent_var.set(f"{pct:.0f}%")
            ctx.progress_count_var.set(f"{current}/{total}")
        except tk.TclError:
            pass

    def _pp_set_post_buttons(self, ctx: PostProcessPanelContext, enabled: bool) -> None:
        # Safely configure buttons only if they exist and panel is valid
        if not ctx.panel.winfo_exists():
            return
        state = "normal" if enabled else "disabled"
        for btn in (
                ctx.run_btn,
            ctx.field_select_btn,
                ctx.analyze_btn,
                ctx.ask_btn,
                ctx.reset_session_btn,
                ctx.clear_prompt_btn,
                ctx.ask_output_toggle_btn,
        ):
            if btn is not None:
                try:
                    btn.configure(state=state)
                except tk.TclError:
                    pass  # Button was destroyed, ignore

    def _pp_apply_selected_prompt_preset(self, ctx: PostProcessPanelContext, write_log: bool = True) -> bool:
        if ctx.analysis_state.running:
            return False
        preset_label = ctx.prompt_preset_var.get().strip()
        preset_text = POST_PROCESS_PROMPT_PRESETS.get(preset_label)
        if preset_text is None:
            messagebox.showerror(
                "Invalid Preset", f"Unknown prompt preset: {preset_label}")
            return False
        ctx.second_prompt_text.delete("1.0", "end")
        ctx.second_prompt_text.insert("1.0", preset_text)
        if write_log:
            self._pp_log(ctx, f"Applied prompt preset: {preset_label}")
        return True

    def _pp_set_stop_button(self, ctx: PostProcessPanelContext, enabled: bool) -> None:
        if ctx.stop_btn is not None:
            try:
                if ctx.panel.winfo_exists():
                    ctx.stop_btn.configure(state="normal" if enabled else "disabled")
            except tk.TclError:
                pass  # Button or panel was destroyed, ignore

    def _pp_run_panel_worker(self, ctx: PostProcessPanelContext, task: Callable[[], None]) -> None:
        def worker() -> None:
            try:
                task()
            finally:
                # Safely call UI update only if panel still exists
                try:
                    if ctx.panel.winfo_exists():
                        ctx.panel.after(
                            0, lambda: self._pp_set_post_buttons(ctx, enabled=True))
                except tk.TclError:
                    pass  # Panel was destroyed, silently ignore
        threading.Thread(target=worker, daemon=True).start()

    def _pp_request_stop_analysis(self, ctx: PostProcessPanelContext) -> None:
        if not ctx.analysis_state.running:
            return
        ctx.post_stop_event.set()
        self._pp_set_stop_button(ctx, enabled=False)
        self._pp_log(
            ctx, "Stop requested. Waiting for Gemini request to reach a safe cancellation point...")

    def _pp_open_posts_folder(self, ctx: PostProcessPanelContext) -> None:
        posts_dir = Path(ctx.post_output_dir_var.get().strip()
                         ).expanduser().resolve()
        self._open_directory_in_file_manager(posts_dir)

    def _pp_reset_analysis_session(self, ctx: PostProcessPanelContext) -> None:
        if ctx.analysis_state.running:
            return
        if ctx.analysis_state.session is not None:
            ok, message = ctx.analysis_state.session.cleanup_uploaded_file()
            if ok:
                self._pp_log(ctx, message)
            else:
                self._pp_log(ctx, f"Warning: {message}")
        ctx.analysis_state.reset_session()
        ctx.analysis_state.reset_lib_session()
        ctx.prompt_preset_var.set(POST_PROCESS_PROMPT_PRESET_DEFAULT_LABEL)
        if not self._pp_apply_selected_prompt_preset(ctx, write_log=False):
            ctx.second_prompt_text.delete("1.0", "end")
            ctx.second_prompt_text.insert(
                "1.0", POST_PROCESS_SECOND_PASS_PROMPT)
        self._pp_log(
            ctx, "Analysis session cleared and uploaded file deleted. Prompt reset to Preset 1.")

    def _pp_clear_analysis_prompt(self, ctx: PostProcessPanelContext) -> None:
        if ctx.analysis_state.running:
            return
        ctx.second_prompt_text.delete("1.0", "end")
        self._pp_log(ctx, "Prompt cleared.")

    def _pp_toggle_ask_output_md(self, ctx: PostProcessPanelContext) -> None:
        if ctx.analysis_state.running:
            return
        ctx.analysis_state.ask_output_md = not ctx.analysis_state.ask_output_md
        if ctx.ask_output_toggle_btn is None:
            return
        if ctx.analysis_state.ask_output_md:
            ctx.ask_output_toggle_btn.configure(text="Ask->MD: ON")
            self._pp_log(ctx, "Ask markdown output enabled.")
        else:
            ctx.ask_output_toggle_btn.configure(text="Ask->MD: OFF")
            self._pp_log(ctx, "Ask markdown output disabled.")

    def _pp_update_field_selector_button_text(self, ctx: PostProcessPanelContext) -> None:
        if ctx.field_select_btn is None:
            return
        selected_count = len(ctx.selected_post_fields)
        total_count = len(POSTPROCESS_STRUCTURED_FIELDS)
        ctx.field_select_btn.configure(
            text=f"CSV Fields ({selected_count}/{total_count})")

    def _pp_open_csv_field_selector(self, ctx: PostProcessPanelContext) -> None:
        if ctx.analysis_state.running:
            return

        selector = tk.Toplevel(ctx.panel)
        selector.title("Select CSV Fields")
        selector.geometry("720x620")
        selector.minsize(520, 420)
        selector.configure(bg=UI_COLOR_APP_BG)
        selector.transient(ctx.panel)

        frame = ttk.Frame(selector, padding=12, style="App.TFrame")
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(1, weight=1)

        ttk.Label(
            frame,
            text="Select fields included in generated post-process CSV files",
            style="Title.TLabel",
        ).grid(row=0, column=0, sticky="w", pady=(0, 8))

        fields_box = tk.Listbox(
            frame,
            selectmode="multiple",
            exportselection=False,
            activestyle="dotbox",
            font=self.font_input,
            bg=UI_COLOR_PROMPT_BG,
            fg=UI_COLOR_PROMPT_TEXT,
            selectbackground=UI_COLOR_ACCENT,
            selectforeground=UI_COLOR_PROMPT_TEXT,
        )
        scrollbar = ttk.Scrollbar(frame, orient="vertical", command=fields_box.yview)
        fields_box.configure(yscrollcommand=scrollbar.set)
        fields_box.grid(row=1, column=0, sticky="nsew")
        scrollbar.grid(row=1, column=1, sticky="ns")

        for field_name in POSTPROCESS_STRUCTURED_FIELDS:
            fields_box.insert("end", field_name)

        selected_set = set(ctx.selected_post_fields)
        for idx, field_name in enumerate(POSTPROCESS_STRUCTURED_FIELDS):
            if field_name in selected_set:
                fields_box.selection_set(idx)

        button_row = ttk.Frame(frame, style="App.TFrame")
        button_row.grid(row=2, column=0, columnspan=2, sticky="e", pady=(10, 0))

        def _select_all() -> None:
            fields_box.selection_set(0, "end")

        def _clear_all() -> None:
            fields_box.selection_clear(0, "end")

        def _reset_default() -> None:
            fields_box.selection_clear(0, "end")
            default_set = set(POSTPROCESS_DEFAULT_FIELDS)
            for idx, field_name in enumerate(POSTPROCESS_STRUCTURED_FIELDS):
                if field_name in default_set:
                    fields_box.selection_set(idx)

        def _apply_selection() -> None:
            indices = fields_box.curselection()
            selected_fields = [
                POSTPROCESS_STRUCTURED_FIELDS[idx] for idx in indices
            ]
            if not selected_fields:
                messagebox.showerror(
                    "No Fields Selected",
                    "Please select at least one CSV field.",
                    parent=selector,
                )
                return
            ctx.selected_post_fields = selected_fields
            self._pp_update_field_selector_button_text(ctx)
            self._pp_log(
                ctx,
                f"CSV fields updated: {len(selected_fields)} field(s) selected.",
            )
            selector.destroy()

        ttk.Button(button_row, text="Select All", command=_select_all).pack(
            side="left", padx=(0, POST_PANEL_BUTTON_PADX))
        ttk.Button(button_row, text="Clear", command=_clear_all).pack(
            side="left", padx=(0, POST_PANEL_BUTTON_PADX))
        ttk.Button(button_row, text="Default", command=_reset_default).pack(
            side="left", padx=(0, POST_PANEL_BUTTON_PADX))
        ttk.Button(button_row, text="Apply", command=_apply_selection).pack(
            side="left", padx=(0, POST_PANEL_BUTTON_PADX))
        ttk.Button(button_row, text="Close", command=selector.destroy).pack(
            side="left")

    def _pp_run_post_process(self, ctx: PostProcessPanelContext) -> None:
        parsed = self._validate_post_process_inputs(
            ctx.md_dir_var,
            ctx.post_output_dir_var,
            ctx.min_score_var,
            ctx.top_n_var,
        )
        if parsed is None:
            return
        md_root, post_output_dir, min_score, top_n = parsed
        selected_fields = _normalize_postprocess_selected_fields(
            ctx.selected_post_fields)
        if not selected_fields:
            messagebox.showerror(
                "No Fields Selected",
                "Please select at least one CSV field before running post process.",
            )
            return
        ctx.selected_post_fields = selected_fields

        self._pp_set_post_buttons(ctx, enabled=False)
        self._pp_set_progress(ctx, 0, 0)
        self._pp_log(ctx, "Starting post process...")
        self._pp_log(ctx, f"CSV selected fields: {len(selected_fields)}")

        def task() -> None:
            try:
                result = run_post_process_pipeline(
                    md_root=md_root,
                    post_output_dir=post_output_dir,
                    min_score=min_score,
                    top_n=top_n,
                    metadata_extractor=extract_extended_summary_metadata,
                    selected_fields=selected_fields,
                    progress_callback=lambda current, total: ctx.panel.after(
                        0, lambda c=current, t=total: self._pp_set_progress(ctx, c, t)
                    ),
                )
                records = result["records"]
                raw_records = result.get("raw_records", records)
                duplicate_removed_count = int(result.get("duplicate_removed_count", 0))
                total_md = int(result.get("total_md", len(raw_records)))
                parsed_ok = int(result.get("parsed_ok", len(raw_records)))
                parsed_failed = int(result.get("parsed_failed", 0))
                parse_failures_path = result.get("parse_failures_path")
                scored = result["scored"]
                top_records = result["top_records"]
                structured_path = result["structured_path"]
                top_path = result["top_path"]
                merged_path = result["merged_path"]

                self._pp_log(
                    ctx,
                    f"Parsed markdown files: total={total_md}, success={parsed_ok}, failed={parsed_failed}",
                )
                if parse_failures_path:
                    self._pp_log(ctx, f"Parse failures CSV: {parse_failures_path}")
                if not records:
                    self._pp_log(ctx, "No markdown files found.")
                    return
                self._pp_log(
                    ctx,
                    f"Base CSV deduped by paper_title: {len(records)} kept, {duplicate_removed_count} removed",
                )
                self._pp_log(ctx, f"Structured base CSV (structured_md): {structured_path}")
                ctx.merged_csv_var.set(str(merged_path))

                missing_required_count = sum(
                    1 for rec in records if str(rec.get("required_fields_missing", "")).strip()
                )
                missing_rate = (missing_required_count / len(records) * 100.0) if records else 0.0
                self._pp_log(
                    ctx,
                    (
                        "Parse quality coverage: "
                        f"required_fields_complete={len(records) - missing_required_count}/{len(records)} "
                        f"({100.0 - missing_rate:.1f}%), "
                        f"required_fields_missing={missing_required_count}/{len(records)} ({missing_rate:.1f}%)"
                    ),
                )

                missing_field_counter: Counter[str] = Counter()
                format_variant_counter: Counter[str] = Counter()
                for rec in records:
                    missing_raw = str(rec.get("required_fields_missing", "")).strip()
                    if missing_raw:
                        for field_name in [item.strip() for item in missing_raw.split("|") if item.strip()]:
                            missing_field_counter[field_name] += 1

                    variant_raw = str(rec.get("format_variant_detected", "")).strip()
                    if variant_raw:
                        for variant_name in [item.strip() for item in variant_raw.split("|") if item.strip()]:
                            format_variant_counter[variant_name] += 1

                if missing_field_counter:
                    missing_top = ", ".join(
                        f"{name}:{count}" for name, count in missing_field_counter.most_common(8)
                    )
                    self._pp_log(ctx, f"Missing required fields distribution (top): {missing_top}")
                else:
                    self._pp_log(ctx, "Missing required fields distribution: none")

                if format_variant_counter:
                    format_dist = ", ".join(
                        f"{name}:{count}" for name, count in format_variant_counter.most_common()
                    )
                    self._pp_log(ctx, f"Format variant distribution: {format_dist}")
                else:
                    self._pp_log(ctx, "Format variant distribution: none")

                blank_record_count = 0
                blank_field_counter: Counter[str] = Counter()
                for rec in records:
                    blank_count_raw = str(rec.get("blank_fields_count", "0")).strip()
                    if blank_count_raw not in {"", "0"}:
                        blank_record_count += 1

                    blank_raw = str(rec.get("blank_fields_detected", "")).strip()
                    if blank_raw:
                        for field_name in [item.strip() for item in blank_raw.split("|") if item.strip()]:
                            blank_field_counter[field_name] += 1

                blank_rate = (blank_record_count / len(records) * 100.0) if records else 0.0
                self._pp_log(
                    ctx,
                    (
                        "Blank extraction coverage: "
                        f"records_with_blank_tracked_fields={blank_record_count}/{len(records)} "
                        f"({blank_rate:.1f}%)"
                    ),
                )

                if blank_field_counter:
                    blank_top = ", ".join(
                        f"{name}:{count}" for name, count in blank_field_counter.most_common(8)
                    )
                    self._pp_log(ctx, f"Blank extraction distribution (top): {blank_top}")
                else:
                    self._pp_log(ctx, "Blank extraction distribution: none")

                self._pp_log(ctx, f"Filtered by score >= {min_score}: {len(scored)}")
                if top_n == 0:
                    self._pp_log(ctx, f"Selected all {len(top_records)} filtered records")
                else:
                    self._pp_log(ctx, f"Top {top_n} selected: {len(top_records)}")
                self._pp_log(ctx, f"Top CSV: {top_path}")
                self._pp_log(ctx, f"Merged CSV: {merged_path}")
            except Exception as exc:  # noqa: BLE001
                self._pp_log(ctx, f"Post process failed: {exc}")
            finally:
                try:
                    if ctx.panel.winfo_exists():
                        ctx.panel.after(0, lambda: self._pp_set_progress(ctx, 1, 1))
                except tk.TclError:
                    pass

        self._pp_run_panel_worker(ctx, task)

    def _pp_run_gemini_analysis(self, ctx: PostProcessPanelContext) -> None:
        """Initialize PostProcessChatSession and run first analysis turn."""
        parsed = self._validate_gemini_analysis_inputs(
            ctx.merged_csv_var.get(),
            ctx.second_pass_model_var,
            ctx.second_prompt_text,
            ctx.post_output_dir_var,
            ctx.max_chars_var,
        )
        if parsed is None:
            return
        api_key, csv_path, second_pass_model, second_pass_prompt, post_output_dir, max_retries, max_chars = parsed

        if ctx.analysis_state.session is not None:
            messagebox.showinfo(
                "Session Exists", "Analysis session already active. Use Ask for follow-up questions, or click Reset to start a new session.")
            return

        ctx.post_stop_event.clear()
        ctx.analysis_state.running = True
        self._pp_set_post_buttons(ctx, enabled=False)
        self._pp_set_stop_button(ctx, enabled=True)
        self._pp_set_progress(ctx, 0, 1)
        self._pp_log(ctx, "Initializing Gemini analysis session...")

        def worker() -> None:
            temporary_upload_path: Path | None = None
            session: PostProcessChatSession | None = None
            try:
                if ctx.post_stop_event.is_set():
                    raise RunCancelled("Analysis cancelled by user.")

                total_records = 0
                included_records = 0
                truncated_records = 0
                rows: list[dict] = []

                try:
                    rows = read_csv_rows(csv_path)
                    total_records = len(rows)
                except Exception as exc:  # noqa: BLE001
                    self._pp_log(ctx, f"Warning: failed to parse CSV rows for coverage report: {exc}")

                try:
                    csv_text = csv_path.read_text(encoding="utf-8-sig", errors="ignore")
                except Exception as exc:  # noqa: BLE001
                    csv_text = ""
                    self._pp_log(ctx, f"Warning: failed to read CSV as text for max_chars check: {exc}")

                if csv_text and len(csv_text) > max_chars and rows:
                    context_chunks = split_postprocess_analysis_context_chunks(
                        rows,
                        max_chars=max_chars,
                    )
                    included_records = total_records
                    truncated_records = max(0, total_records - included_records)
                    self._pp_log(
                        ctx,
                        (
                            "Context coverage report: "
                            f"included_records={included_records}, truncated_records={truncated_records}"
                        ),
                    )
                    self._pp_log(
                        ctx,
                        (
                            f"CSV content exceeds max_chars={max_chars}; switched to structured chunk context mode "
                            "to avoid truncating records before analysis."
                        ),
                    )
                    session = PostProcessChatSession(
                        api_key=api_key,
                        model=second_pass_model,
                        context_chunks=context_chunks,
                    )
                else:
                    session = PostProcessChatSession(api_key=api_key, model=second_pass_model)
                    self._pp_log(ctx, f"Uploading CSV file: {csv_path}")

                    upload_path = csv_path
                    lines = csv_text.splitlines()
                    if total_records == 0 and lines:
                        total_records = max(0, len(lines) - 1)

                    if csv_text and len(csv_text) > max_chars:
                        if lines:
                            kept_lines = [lines[0]]
                            current_len = len(lines[0]) + 1
                            for line in lines[1:]:
                                line_len = len(line) + 1
                                if current_len + line_len > max_chars:
                                    break
                                kept_lines.append(line)
                                current_len += line_len
                            truncated_text = "\n".join(kept_lines).strip() + "\n"
                            included_records = max(0, len(kept_lines) - 1)
                        else:
                            truncated_text = csv_text[:max_chars]
                            included_records = 0
                        truncated_records = max(0, total_records - included_records)
                        self._pp_log(
                            ctx,
                            (
                                "Context coverage report: "
                                f"included_records={included_records}, truncated_records={truncated_records}"
                            ),
                        )

                        temporary_upload_path = post_output_dir / f"{csv_path.stem}_truncated_{time.strftime('%Y%m%d_%H%M%S')}.csv"
                        temporary_upload_path.write_text(truncated_text, encoding="utf-8-sig")
                        upload_path = temporary_upload_path
                        self._pp_log(
                            ctx,
                            f"CSV content exceeds max_chars={max_chars}; uploaded truncated file with {len(truncated_text)} chars.",
                        )
                    else:
                        included_records = total_records
                        truncated_records = 0
                        self._pp_log(
                            ctx,
                            (
                                "Context coverage report: "
                                f"included_records={included_records}, truncated_records={truncated_records}"
                            ),
                        )
                        self._pp_log(ctx, f"CSV content length within max_chars={max_chars}; uploading full file.")

                    with open(upload_path, 'rb') as f:
                        uploaded_file = session.client.files.upload(
                            file=f,
                            config={'mime_type': 'text/csv'}
                        )
                    session.register_uploaded_file(uploaded_file)

                    uploaded_uri = getattr(uploaded_file, "uri", "")
                    self._pp_log(ctx, f"File uploaded successfully. File URI: {uploaded_uri}")
                
                if ctx.post_stop_event.is_set():
                    raise RunCancelled("Analysis cancelled by user.")

                self._pp_log(ctx, "Creating chat session...")
                self._pp_log(ctx, "Turn #1: Sending analysis request to Gemini...")
                analysis_text = session.ask(
                    prompt=second_pass_prompt,
                    max_retries=max_retries,
                    should_stop=ctx.post_stop_event.is_set,
                    on_retry=lambda attempt, total, wait_seconds: self._pp_log(
                        ctx,
                        f"Gemini busy/rate-limited. Retry {attempt}/{total} in {wait_seconds}s...",
                    ),
                )
                
                analysis_path = post_output_dir / f"gemini_analysis_turn1_{time.strftime('%Y%m%d_%H%M%S')}.md"
                analysis_path.write_text(analysis_text, encoding="utf-8")
                self._pp_log(ctx, f"Analysis report saved: {analysis_path}")
                self._pp_log(ctx, "Session initialized. Use Ask button to continue conversation.")
                ctx.analysis_state.session = session
                
                if ctx.panel.winfo_exists():
                    ctx.panel.after(0, lambda: self._pp_set_progress(ctx, 1, 1))
                    
            except RunCancelled:
                self._pp_log(ctx, "Gemini analysis stopped by user.")
                if session is not None:
                    ok, message = session.cleanup_uploaded_file()
                    if ok:
                        self._pp_log(ctx, message)
                    else:
                        self._pp_log(ctx, f"Warning: {message}")
                ctx.analysis_state.reset_session()
                ctx.analysis_state.reset_lib_session()
            except Exception as exc:  # noqa: BLE001
                self._pp_log(ctx, f"Gemini analysis failed: {exc}")
                if session is not None:
                    ok, message = session.cleanup_uploaded_file()
                    if ok:
                        self._pp_log(ctx, message)
                    else:
                        self._pp_log(ctx, f"Warning: {message}")
                ctx.analysis_state.reset_session()
                ctx.analysis_state.reset_lib_session()
            finally:
                if temporary_upload_path is not None:
                    try:
                        if temporary_upload_path.exists():
                            temporary_upload_path.unlink()
                    except Exception:
                        pass
                ctx.analysis_state.running = False
                try:
                    if ctx.panel.winfo_exists():
                        ctx.panel.after(0, lambda: self._pp_set_progress(ctx, 1, 1))
                except tk.TclError:
                    pass
                try:
                    if ctx.panel.winfo_exists():
                        ctx.panel.after(
                            0, lambda: self._pp_set_post_buttons(ctx, enabled=True))
                        ctx.panel.after(
                            0, lambda: self._pp_set_stop_button(ctx, enabled=False))
                except tk.TclError:
                    pass  # Panel was destroyed, ignore

        threading.Thread(target=worker, daemon=True).start()

    def _pp_ask_gemini_analysis(self, ctx: PostProcessPanelContext) -> None:
        """Continue conversation using unified PostProcessChatSession."""
        if ctx.analysis_state.session is None:
            messagebox.showinfo(
                "No Session", "Please run Gemini Analysis first to initialize session with CSV file.")
            return
        
        parsed = self._validate_ask_inputs(
            ctx.second_prompt_text, ctx.post_output_dir_var)
        if parsed is None:
            return
        second_pass_prompt, post_output_dir, max_retries = parsed

        ctx.post_stop_event.clear()
        ctx.analysis_state.running = True
        self._pp_set_post_buttons(ctx, enabled=False)
        self._pp_set_stop_button(ctx, enabled=True)
        self._pp_set_progress(ctx, 0, 1)
        ask_output_mode = "with md output" if ctx.analysis_state.ask_output_md else "no file output"
        self._pp_log(
            ctx, f"Running Ask (follow-up turn, {ask_output_mode})...")

        def worker() -> None:
            try:
                self._pp_log(ctx, "Sending ask request to Gemini...")
                analysis_text = ctx.analysis_state.session.ask(
                    prompt=second_pass_prompt,
                    max_retries=max_retries,
                    should_stop=ctx.post_stop_event.is_set,
                    on_retry=lambda attempt, total, wait_seconds: self._pp_log(
                        ctx,
                        f"Gemini busy/rate-limited. Retry {attempt}/{total} in {wait_seconds}s...",
                    ),
                )
                
                self._pp_log(ctx, "Ask response:")
                self._pp_log(ctx, analysis_text)
                if ctx.analysis_state.ask_output_md:
                    ask_path = post_output_dir / f"ask_turn_{time.strftime('%Y%m%d_%H%M%S')}.md"
                    ask_path.write_text(analysis_text, encoding="utf-8")
                    self._pp_log(ctx, f"Ask markdown report: {ask_path}")
                if ctx.panel.winfo_exists():
                    ctx.panel.after(0, lambda: self._pp_set_progress(ctx, 1, 1))
            except RunCancelled:
                self._pp_log(ctx, "Gemini ask stopped by user.")
            except Exception as exc:  # noqa: BLE001
                self._pp_log(ctx, f"Gemini ask failed: {exc}")
            finally:
                ctx.analysis_state.running = False
                try:
                    if ctx.panel.winfo_exists():
                        ctx.panel.after(0, lambda: self._pp_set_progress(ctx, 1, 1))
                except tk.TclError:
                    pass
                try:
                    if ctx.panel.winfo_exists():
                        ctx.panel.after(
                            0, lambda: self._pp_set_post_buttons(ctx, enabled=True))
                        ctx.panel.after(
                            0, lambda: self._pp_set_stop_button(ctx, enabled=False))
                except tk.TclError:
                    pass  # Panel was destroyed, ignore

        threading.Thread(target=worker, daemon=True).start()

    def _open_post_process_panel(self) -> None:
        if self._is_any_worker_running():
            messagebox.showinfo(
                "Busy", "Another operation is already in progress.")
            return

        panel = tk.Toplevel(self.root)
        panel.title(POST_PANEL_TITLE)
        panel.geometry(POST_PANEL_GEOMETRY)
        panel.minsize(POST_PANEL_MIN_WIDTH, POST_PANEL_MIN_HEIGHT)
        panel.configure(bg=UI_COLOR_APP_BG)

        md_dir_default = self.output_path_var.get().strip() or str(default_output_dir())
        md_dir_var = tk.StringVar(value=md_dir_default)
        post_output_dir_var = tk.StringVar(
            value=str(Path(DEFAULT_INPUT_DIR_NAME) / POST_PROCESS_DEFAULT_SUBDIR))
        min_score_var = tk.StringVar(value=POST_PROCESS_DEFAULT_MIN_SCORE)
        top_n_var = tk.StringVar(value=POST_PROCESS_DEFAULT_TOP_N)
        max_chars_var = tk.StringVar(value=str(POST_PROCESS_MAX_CHARS_DEFAULT))
        merged_csv_var = tk.StringVar(value="")

        selected_post_fields = list(POSTPROCESS_DEFAULT_FIELDS)
        second_pass_model_var = tk.StringVar(
            value=self.model_var.get().strip() or DEFAULT_MODEL)
        prompt_preset_var = tk.StringVar(
            value=POST_PROCESS_PROMPT_PRESET_DEFAULT_LABEL)
        post_stop_event = threading.Event()

        # Use PostProcessPanelState instead of plain dict for better encapsulation.
        analysis_state = PostProcessPanelState()

        frame = ttk.Frame(panel, padding=POST_PANEL_PADDING,
                          style="App.TFrame")
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(1, weight=1)
        frame.rowconfigure(6, weight=1)

        ttk.Label(frame, text="MD Folder", style="Title.TLabel").grid(
            row=0, column=0, sticky="w", pady=POST_PANEL_ROW_PADY)
        dir_frame = ttk.Frame(frame, style="App.TFrame")
        dir_frame.grid(row=0, column=1, sticky="ew", pady=POST_PANEL_ROW_PADY)
        dir_frame.columnconfigure(0, weight=1)
        ttk.Entry(dir_frame, textvariable=md_dir_var).grid(
            row=0, column=0, sticky="ew")
        ttk.Button(dir_frame, text="Browse", command=lambda: self._choose_dir_for_var(
            md_dir_var)).grid(row=0, column=1, padx=(POST_PANEL_BUTTON_PADX, 0))

        ttk.Label(frame, text="Output Folder", style="Title.TLabel").grid(
            row=1, column=0, sticky="w", pady=POST_PANEL_ROW_PADY)
        out_frame = ttk.Frame(frame, style="App.TFrame")
        out_frame.grid(row=1, column=1, sticky="ew", pady=POST_PANEL_ROW_PADY)
        out_frame.columnconfigure(0, weight=1)
        ttk.Entry(out_frame, textvariable=post_output_dir_var).grid(
            row=0, column=0, sticky="ew")
        ttk.Button(out_frame, text="Browse", command=lambda: self._choose_dir_for_var(
            post_output_dir_var)).grid(row=0, column=1, padx=(POST_PANEL_BUTTON_PADX, 0))

        ttk.Label(frame, text="Parameters", style="Title.TLabel").grid(
            row=2, column=0, sticky="w", pady=POST_PANEL_ROW_PADY)
        params_row = ttk.Frame(frame, style="App.TFrame")
        params_row.grid(row=2, column=1, sticky="ew", pady=POST_PANEL_ROW_PADY)
        params_row.columnconfigure(0, weight=1)
        params_row.columnconfigure(1, weight=0)
        params_row.columnconfigure(2, weight=0)
        params_row.columnconfigure(3, weight=0)

        filter_frame = ttk.Frame(params_row, style="App.TFrame")
        filter_frame.grid(row=0, column=0, sticky="w")
        ttk.Label(filter_frame, text="Min Score",
                  style="Hint.TLabel").pack(side="left")
        ttk.Entry(filter_frame, textvariable=min_score_var, width=10).pack(
            side="left", padx=(POST_PANEL_ROW_PADY, 16))
        ttk.Label(filter_frame, text="Top N",
                  style="Hint.TLabel").pack(side="left")
        ttk.Entry(filter_frame, textvariable=top_n_var, width=10).pack(
            side="left", padx=(POST_PANEL_ROW_PADY, 16))
        ttk.Label(filter_frame, text="Max Chars",
                  style="Hint.TLabel").pack(side="left")
        ttk.Entry(filter_frame, textvariable=max_chars_var, width=15).pack(
            side="left", padx=(POST_PANEL_ROW_PADY, 0))

        ttk.Label(frame, text="Merged CSV", style="Title.TLabel").grid(
            row=3, column=0, sticky="w", pady=POST_PANEL_ROW_PADY)
        merged_frame = ttk.Frame(frame, style="App.TFrame")
        merged_frame.grid(row=3, column=1, sticky="ew",
                          pady=POST_PANEL_ROW_PADY)
        merged_frame.columnconfigure(0, weight=1)
        ttk.Entry(merged_frame, textvariable=merged_csv_var).grid(
            row=0, column=0, sticky="ew")
        ttk.Button(
            merged_frame,
            text="Browse",
            command=lambda: self._choose_file_for_var(
                merged_csv_var,
                title="Select Merged CSV",
                filetypes=[("CSV Files", "*.csv"), ("All Files", "*.*")],
                fallback_dir=post_output_dir_var.get().strip(),
            ),
        ).grid(row=0, column=1, padx=(POST_PANEL_BUTTON_PADX, 0))

        progress_frame = ttk.Frame(frame, style="App.TFrame")
        progress_frame.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(
            POST_PANEL_ROW_PADY, POST_PANEL_ROW_PADY))
        progress_frame.columnconfigure(1, weight=1)
        progress_frame.columnconfigure(2, weight=0)
        progress_frame.columnconfigure(3, weight=0)
        ttk.Label(progress_frame, text="Progress", style="Hint.TLabel").grid(
            row=0, column=0, sticky="w")
        progress_var = tk.DoubleVar(value=0.0)
        progress_percent_var = tk.StringVar(value="0%")
        progress_count_var = tk.StringVar(value="0/0")
        progress_bar = ttk.Progressbar(
            progress_frame,
            variable=progress_var,
            style="Blue.Horizontal.TProgressbar",
            maximum=100.0,
            mode="determinate",
            length=300,
        )
        progress_bar.grid(row=0, column=1, sticky="ew", padx=(POST_PANEL_ROW_PADY, 0))
        ttk.Label(progress_frame, textvariable=progress_percent_var, style="Hint.TLabel").grid(
            row=0, column=2, sticky="e", padx=(10, 0)
        )
        ttk.Label(progress_frame, textvariable=progress_count_var, style="Hint.TLabel").grid(
            row=0, column=3, sticky="e", padx=(10, 0)
        )

        second_pass_frame = ttk.LabelFrame(
            frame, text="Gemini Analysis", padding=POST_PANEL_SECOND_FRAME_PADDING, style="App.TLabelframe")
        second_pass_frame.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(
            POST_PANEL_BUTTON_PADX, UI_PADDING_BUTTON_Y))
        second_pass_frame.columnconfigure(1, weight=1)

        ttk.Label(
            second_pass_frame,
            text="API Key reuses main panel Gemini API Key",
            style="Hint.TLabel",
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, POST_PANEL_ROW_PADY))

        ttk.Label(second_pass_frame, text="Model", style="Hint.TLabel").grid(
            row=1, column=0, sticky="w", pady=UI_PADDING_BUTTON_Y)
        second_model_combo = ttk.Combobox(
            second_pass_frame, textvariable=second_pass_model_var, values=MODEL_CHOICES)
        second_model_combo.grid(
            row=1, column=1, sticky="ew", pady=UI_PADDING_BUTTON_Y)

        ttk.Label(second_pass_frame, text="Prompt Preset", style="Hint.TLabel").grid(
            row=2, column=0, sticky="w", pady=UI_PADDING_BUTTON_Y)
        preset_row = ttk.Frame(second_pass_frame, style="App.TFrame")
        preset_row.grid(row=2, column=1, sticky="ew", pady=UI_PADDING_BUTTON_Y)
        preset_row.columnconfigure(0, weight=1)
        preset_combo = ttk.Combobox(
            preset_row,
            textvariable=prompt_preset_var,
            values=list(POST_PROCESS_PROMPT_PRESETS.keys()),
            state="readonly",
        )
        preset_combo.grid(row=0, column=0, sticky="ew")

        ttk.Label(second_pass_frame, text="Prompt", style="Hint.TLabel").grid(
            row=3, column=0, sticky="nw", pady=UI_PADDING_BUTTON_Y)
        second_prompt_text = scrolledtext.ScrolledText(
            second_pass_frame,
            wrap="word",
            height=POST_PANEL_SECOND_PROMPT_HEIGHT,
            font=self.font_input,
            bg=UI_COLOR_PROMPT_BG,
            fg=UI_COLOR_PROMPT_TEXT,
            insertbackground=UI_COLOR_PROMPT_TEXT,
        )
        second_prompt_text.grid(
            row=3, column=1, sticky="ew", pady=UI_PADDING_BUTTON_Y)
        second_prompt_text.insert("1.0", POST_PROCESS_SECOND_PASS_PROMPT)

        log_box = scrolledtext.ScrolledText(
            frame,
            wrap="word",
            height=POST_PANEL_LOG_HEIGHT,
            state="disabled",
            font=self.font_mono,
            bg=UI_COLOR_LOG_BG,
            fg=UI_COLOR_LOG_TEXT,
            insertbackground=UI_COLOR_LOG_TEXT,
        )
        log_box.grid(row=6, column=0, columnspan=2,
                     sticky="nsew", pady=(10, 10))
        log_box.tag_configure("log-info", foreground=UI_COLOR_LOG_TEXT)
        log_box.tag_configure("log-success", foreground="#7dd3fc")
        log_box.tag_configure("log-warn", foreground="#fbbf24")
        log_box.tag_configure("log-error", foreground="#f87171")
        log_box.tag_configure("log-dry", foreground="#86efac")
        log_box.tag_configure("log-step", foreground="#c4b5fd")

        button_row = ttk.Frame(frame, style="App.TFrame")
        button_row.grid(row=7, column=0, columnspan=2, sticky="e")

        # Bundle panel state/controls into one context object so action handlers
        # stay decoupled from local closure variables.
        ctx = PostProcessPanelContext(
            panel=panel,
            log_box=log_box,
            progress_bar=progress_bar,
            progress_var=progress_var,
            progress_percent_var=progress_percent_var,
            progress_count_var=progress_count_var,
            second_prompt_text=second_prompt_text,
            prompt_preset_var=prompt_preset_var,
            md_dir_var=md_dir_var,
            post_output_dir_var=post_output_dir_var,
            min_score_var=min_score_var,
            top_n_var=top_n_var,
            max_chars_var=max_chars_var,
            merged_csv_var=merged_csv_var,
            second_pass_model_var=second_pass_model_var,
            post_stop_event=post_stop_event,
            analysis_state=analysis_state,
            selected_post_fields=selected_post_fields,
        )

        preset_combo.bind("<<ComboboxSelected>>", lambda _event: self._pp_apply_selected_prompt_preset(
            ctx, write_log=True))

        field_select_btn = ttk.Button(
            params_row,
            text="CSV Fields",
            command=lambda: self._pp_open_csv_field_selector(ctx),
        )
        field_select_btn.grid(row=0, column=1, sticky="e",
                              padx=(POST_PANEL_BUTTON_PADX, 0))

        run_btn = ttk.Button(
            params_row,
            text="Run Post Process",
            style="PostRun.TButton",
            command=lambda: self._pp_run_post_process(ctx),
        )
        run_btn.grid(row=0, column=2, sticky="e",
                     padx=(POST_PANEL_BUTTON_PADX, 0))
        analyze_btn = ttk.Button(button_row, text="Gemini Analysis",
                                 command=lambda: self._pp_run_gemini_analysis(ctx))
        analyze_btn.pack(side="left", padx=(POST_PANEL_BUTTON_PADX, 0))
        ask_btn = ttk.Button(button_row, text="Ask",
                             command=lambda: self._pp_ask_gemini_analysis(ctx))
        ask_btn.pack(side="left", padx=(POST_PANEL_BUTTON_PADX, 0))
        clear_prompt_btn = ttk.Button(
            button_row, text="Clear Prompt", command=lambda: self._pp_clear_analysis_prompt(ctx))
        clear_prompt_btn.pack(side="left", padx=(POST_PANEL_BUTTON_PADX, 0))
        ask_output_toggle_btn = ttk.Button(
            button_row, text="Ask->MD: OFF", command=lambda: self._pp_toggle_ask_output_md(ctx))
        ask_output_toggle_btn.pack(
            side="left", padx=(POST_PANEL_BUTTON_PADX, 0))
        stop_btn = ttk.Button(
            button_row, text="Stop", command=lambda: self._pp_request_stop_analysis(ctx), state="disabled")
        stop_btn.pack(side="left", padx=(POST_PANEL_BUTTON_PADX, 0))
        reset_session_btn = ttk.Button(
            button_row, text="Session reset", command=lambda: self._pp_reset_analysis_session(ctx))
        reset_session_btn.pack(side="left", padx=(POST_PANEL_BUTTON_PADX, 0))
        ttk.Button(button_row, text="Open Posts", command=lambda: self._pp_open_posts_folder(
            ctx)).pack(side="left", padx=(POST_PANEL_BUTTON_PADX, 0))
        ttk.Button(button_row, text="Close", command=lambda: _on_post_panel_close()).pack(
            side="left", padx=(POST_PANEL_BUTTON_PADX, 0))

        # Store concrete button references after creation for unified state toggling.
        ctx.run_btn = run_btn
        ctx.field_select_btn = field_select_btn
        ctx.analyze_btn = analyze_btn
        ctx.ask_btn = ask_btn
        ctx.reset_session_btn = reset_session_btn
        ctx.clear_prompt_btn = clear_prompt_btn
        ctx.ask_output_toggle_btn = ask_output_toggle_btn
        ctx.stop_btn = stop_btn
        self._pp_update_field_selector_button_text(ctx)

        def _on_post_panel_close() -> None:
            if ctx.analysis_state.running:
                self._pp_request_stop_analysis(ctx)
                self._pp_log(
                    ctx,
                    "Panel close requested while analysis is running. Stop requested; close again after it stops.",
                )
                return
            if ctx.analysis_state.session is not None:
                ok, message = ctx.analysis_state.session.cleanup_uploaded_file()
                if ok:
                    self._pp_log(ctx, message)
                else:
                    self._pp_log(ctx, f"Warning: {message}")
            panel.destroy()

        panel.protocol("WM_DELETE_WINDOW", _on_post_panel_close)
        
        # Set initial button text based on current ask_output_md state.
        initial_text = "Ask->MD: ON" if ctx.analysis_state.ask_output_md else "Ask->MD: OFF"
        ctx.ask_output_toggle_btn.configure(text=initial_text)

    def _log(self, msg: str) -> None:
        """Add message to log queue and signal UI update."""
        self.log_queue.put(msg)
        self.log_update_event.set()  # Signal UI thread that new message arrived

    def _append_log(self, text: str) -> None:
        try:
            self.log_text.configure(state="normal")
            timestamp = time.strftime("[%H:%M:%S]")
            tag = self._classify_log_tag(text)
            self.log_text.insert("end", f"{timestamp} | {text}\n", (tag,))
            self.log_text.see("end")
            self.log_text.configure(state="disabled")
        except tk.TclError:
            pass

    def _classify_log_tag(self, msg: str) -> str:
        """Map raw log message text to a visual tag for consistent rendering."""
        stripped = (msg or "").strip()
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

    def _drain_logs(self) -> None:
        """Drain log messages from queue and update UI.
        
        Event-driven approach: waits for log_update_event with minimal polling fallback,
        reducing CPU usage and improving UI responsiveness compared to fixed 150ms polling.
        """
        try:
            while True:
                self._append_log(self.log_queue.get_nowait())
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

    def _set_progress(self, current: int, total: int) -> None:
        total = max(0, total)
        current = max(0, min(current, total if total > 0 else current))
        pct = (current / total) * 100.0 if total > 0 else 0.0
        self.progress_var.set(pct)
        self.progress_percent_var.set(f"{pct:.0f}%")
        self.progress_count_var.set(f"{current}/{total}")

    def _start_run(self) -> None:
        if self._is_any_worker_running():
            messagebox.showinfo("Busy", "Another operation is already in progress.")
            return

        is_valid, error_msg, root_dirs = InputValidator.validate_multiple_directories(
            self.dir_var.get()
        )
        if not is_valid:
            messagebox.showerror("Invalid PDF Directories", error_msg)
            return

        model = self.model_var.get().strip()
        is_valid, error_msg = InputValidator.validate_model(model)
        if not is_valid:
            messagebox.showerror("Invalid Model", error_msg)
            return

        prompt_input = self.prompt_text.get("1.0", "end").strip()
        is_valid, error_msg = InputValidator.validate_text_not_empty(
            prompt_input, "Prompt", min_length=5
        )
        if not is_valid:
            messagebox.showerror("Invalid Prompt", error_msg)
            return

        max_chars = self._parse_int_with_min(self.max_chars_var.get(), "Max Chars", 100)
        if max_chars is None:
            return
        max_retries = self._parse_int_with_min(self.max_retries_var.get(), "Max Retries", 1)
        if max_retries is None:
            return
        parallel_workers = self._parse_int_with_min(
            self.parallel_workers_var.get(), "Workers", 1
        )
        if parallel_workers is None:
            return

        is_valid, error_msg, file_delay_seconds = InputValidator.validate_float(
            self.file_delay_var.get(), "File Delay", min_value=0.0, max_value=300.0
        )
        if not is_valid:
            messagebox.showerror("Invalid File Delay", error_msg)
            return

        try:
            api_keys = get_api_keys(self.api_key_var.get().strip(), allow_prompt=False)
        except ValueError as exc:
            messagebox.showerror("Missing API Key", str(exc))
            return

        output_path = self.output_path_var.get().strip()
        if not output_path:
            messagebox.showerror("Missing Output Path", "Output directory path cannot be empty.")
            return
        image_output_path = self.image_output_path_var.get().strip()
        todo_path = self.todo_path_var.get().strip()
        # Todo path is optional - only create if not empty

        Path(output_path).mkdir(parents=True, exist_ok=True)
        if image_output_path:
            Path(image_output_path).mkdir(parents=True, exist_ok=True)
        if todo_path:
            Path(todo_path).mkdir(parents=True, exist_ok=True)

        output_language_label = normalize_output_language_label(self.output_language_var.get())
        skill_context_removed = False
        if not self.use_skill_context_var.get():
            prompt_input = self._strip_skill_context_from_prompt(prompt_input)
            skill_context_removed = True
            if not prompt_input:
                prompt_input = build_default_prompt(output_language_label, use_skill_context=False)

        prompt = compose_prompt_with_skill(
            prompt_input,
            use_skill_context=self.use_skill_context_var.get(),
            output_language_label=output_language_label,
        )

        self._set_action_buttons(running=True)
        self.stop_event.clear()
        self._set_progress(0, 0)
        self.log_queue.put("Starting run...")
        if skill_context_removed:
            self.log_queue.put("skill context removed from prompt")

        log_file = ConfigManager.get_log_file()
        self.log_queue.put(f"Log file: {log_file}")

        def worker() -> None:
            log_file_handle = None
            try:
                log_file.parent.mkdir(parents=True, exist_ok=True)
                log_file_handle = log_file.open("a", encoding="utf-8")

                def progress_callback(current: int, total: int) -> None:
                    self.root.after(0, lambda c=current, t=total: self._set_progress(c, t))

                def log_to_both(message: str) -> None:
                    self.log_queue.put(message)
                    try:
                        timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
                        if log_file_handle is not None:
                            log_file_handle.write(f"[{timestamp}] {message}\n")
                            log_file_handle.flush()
                    except Exception:  # noqa: BLE001
                        pass

                if self.dry_run_var.get():
                    log_to_both("[Dry Run] Scan started. Gemini API calls are skipped.")
                    root_pdf_lists = [list(find_pdfs(root_dir, recursive=self.recursive_var.get())) for root_dir in root_dirs]
                    flat_pdf_list = [pdf for pdf_list in root_pdf_lists for pdf in pdf_list]
                    deduped_pdf_list = core_dedupe_keep_order(flat_pdf_list)
                    deduped_count = len(flat_pdf_list) - len(deduped_pdf_list)

                    plan = build_plan(
                        deduped_pdf_list,
                        mode="text",
                        max_chars_per_pdf=max_chars,
                    )
                    log_to_both(
                        f"[Dry Run] Files={plan['total_files']}, Deduped={deduped_count}, "
                        f"Total PDF Size={plan['total_file_mb']} MB, Estimated Gemini Input={plan['total_estimated_input_mb']} MB"
                    )

                    dry_run_dir = Path(output_path).resolve()
                    dry_run_report = write_dry_csv(plan, dry_run_dir, "dry_run_plan")
                    log_to_both(f"[Dry Run] Plan report: {dry_run_report}")
                    for line in dry_preview_lines(plan, preview_limit=30):
                        log_to_both(line)

                    self.log_queue.put(f"\nLog saved to: {log_file}")
                    return

                log_to_both(f"PDF read page cap: {CONFIG.MAX_READ_PAGES}")
                log_prompt_once(log_to_both, prompt)
                run_multi_root_pipeline(
                    root_dirs=root_dirs,
                    api_keys=api_keys,
                    model=model,
                    prompt=prompt,
                    output_language_label=output_language_label,
                    max_chars=max_chars,
                    max_retries=max_retries,
                    file_delay_seconds=file_delay_seconds,
                    parallel_workers=parallel_workers,
                    output_path=output_path,
                    image_output_path=image_output_path,
                    todo_path=todo_path,
                    recursive=self.recursive_var.get(),
                    overwrite=self.overwrite_var.get(),
                    enable_resume=self.enable_resume_var.get(),
                    export_pdf_images=self.export_pdf_images_var.get(),
                    analyze_with_images=self.analyze_with_images_var.get(),
                    image_input_resolution_label=normalize_image_input_resolution_label(
                        self.image_input_resolution_var.get()
                    ),
                    should_stop=self.stop_event.is_set,
                    progress_callback=progress_callback,
                    log=log_to_both,
                )
                self.log_queue.put(f"\nLog saved to: {log_file}")
            except Exception as exc:  # noqa: BLE001
                self.log_queue.put(f"Error: {exc}")
            finally:
                if log_file_handle is not None:
                    try:
                        log_file_handle.close()
                    except Exception:  # noqa: BLE001
                        pass
                self.root.after(0, lambda: self._set_action_buttons(running=False))

        self.worker = threading.Thread(target=worker, daemon=True)
        self.worker.start()

    def _parse_int(self, value: str, field_name: str) -> int | None:
        try:
            return int(value.strip())
        except ValueError:
            messagebox.showerror(
                f"Invalid {field_name}", f"{field_name} must be an integer.")
            return None

    def run(self) -> None:
        self.root.mainloop()


# Script entry point

def main() -> None:
    GeminiPdfGui().run()


if __name__ == "__main__":
    main()

