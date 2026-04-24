"""Post-process parsing and CSV pipeline utilities for GPR EXT."""

from __future__ import annotations

import csv
import re
import time
from pathlib import Path
from typing import Callable, Iterable

import google.genai as genai

from gpr_shared_core import RunCancelled

POSTPROCESS_STRUCTURED_FIELDS = [
    # File metadata
    "file_name",
    "md_path",
    "pdf_source",
    "pdf_folder",
    "is_ocr_pdf",
    # Basic info (from Skill: Basic Info section)
    "paper_title",
    "doi_url",
    "authors",
    "institution",
    "year",
    "publication",
    # Structured evaluation (from Skill: Structured Evaluation section)
    "score",
    "score_value",
    "topic_match",
    "quality_of_paper",
    "method_relevance",
    "novelty_for_project",
    "topic_tags",
    "triage_label",
    # Core content (from Skill: Core Content section)
    "napkin_formula",  # NEW: Formulaic expression of core contribution
    "logic_chain",
    "qalmri_analysis",  # NEW: Full QALMRI table/content
    "summary",
    "key_points",
    "important_numbers",
    "action_items",
    "delta_vs_sota",
    "limitations_and_critical",
    # Detailed analysis (from Skill: Detailed Analysis section)
    "innovation_matrix",
    "experimental_design",
    "reproducibility_checklist",
    "potential_citation_spot",
    "critical_questions",
    "charts",
    "charts_insight",
    "figure_insight",
    "quantitative_benchmark",
    # Domain-specific fields (for chemistry/materials)
    "synthesis_complexity",
    "chemical_route",
    "kinetics_profile",
    "biocompatibility",
    "lab_warning",
    "application_and_future_direction",
    # SWOT analysis (from Skill: SWOT Analysis section)
    "swot_strengths",
    "swot_weaknesses",
    "swot_opportunities",
    "swot_threats",
    # Additional metadata
    "mind_map",
    "abstract",
    "conclusion",
    "research_question",
    "main_findings",
    "research_outputs",
    "scholarly_mapping",
    "citation_sentiment",
    "adversarial_reviewer",
    "explanation",
    # Parse quality diagnostics
    "required_fields_missing",
    "format_variant_detected",
    "parse_quality",
]

POSTPROCESS_DEFAULT_FIELDS = [
    # File metadata (minimal)
    "pdf_source",
    "paper_title",
    "doi_url",
    "year",
    "publication",
    # Evaluation scores (critical for filtering)
    "score_value",
    "topic_match",
    "quality_of_paper",
    "method_relevance",
    "novelty_for_project",
    "topic_tags",
    "triage_label",
    # Key content
    "summary",
    "key_points",
    "important_numbers",
    # Chemistry-specific
    "chemical_route",
    "kinetics_profile",
    "application_and_future_direction",
    # SWOT for quick decision making
    "swot_strengths",
    "swot_opportunities",
    # Additional useful fields
    "abstract",
    "conclusion",
    "main_findings",
    "action_items",
    "limitations_and_critical",
    "experimental_design",
    "scholarly_mapping",
]

POSTPROCESS_REQUIRED_PARSE_FIELDS = [
    "paper_title",
    "score",
    "topic_match",
    "method_relevance",
    "quality_of_paper",
    "novelty_for_project",
    "summary",
]

POSTPROCESS_BLANK_PARSE_FIELDS = [
    "summary",
    "key_points",
    "important_numbers",
    "action_items",
    "limitations_and_critical",
    "innovation_matrix",
    "experimental_design",
    "critical_questions",
    "charts_insight",
    "scholarly_mapping",
    "citation_sentiment",
    "adversarial_reviewer",
]

# Context compression limits for second-pass chat analysis.
POST_PROCESS_CHUNK_COMPRESSION_TARGET = 6000
POST_PROCESS_CONTEXT_MAX_CHARS = 120000
# Backward-compatible aliases used in legacy call sites.
POSTPROCESS_CHUNK_COMPRESSION_TARGET = POST_PROCESS_CHUNK_COMPRESSION_TARGET
POSTPROCESS_CONTEXT_MAX_CHARS = POST_PROCESS_CONTEXT_MAX_CHARS

POST_PROCESS_STRUCTURED_CHUNK_TEMPLATE = (
    "Output one line per paper using this exact pipe-separated schema:\n"
    "title | score_vector(topic_match,method_relevance,quality_of_paper,novelty_for_project,total_score) | "
    "why_selected_evidence | key_risks | actionable_hints\n\n"
    "Hard constraints:\n"
    "1) Do not write generic summary sentences (forbidden examples: 'overall this paper is good', 'provides valuable insights').\n"
    "2) Every field must contain concrete facts from the chunk. If missing, write NA.\n"
    "3) why_selected_evidence must cite concrete evidence (numbers, methods, datasets, mechanism clues, or explicit findings).\n"
    "4) key_risks must be specific limitations/uncertainties, not vague cautions.\n"
    "5) actionable_hints must be directly testable or executable next actions.\n"
    "6) Keep each paper line concise and information-dense."
)


def _clean_postprocess_text(text: str) -> str:
    if not text:
        return ""
    return text.replace("**", "")


def parse_score_value(score_text: str) -> float | None:
    try:
        text = (score_text or "").strip()
        if not text:
            return None
        if "/" in text:
            numerator = text.split("/")[0].strip()
            return float(numerator)
        return float(text)
    except Exception:  # noqa: BLE001
        return None


def parse_md_summary_record(
    md_path: Path,
    metadata_extractor: Callable[[str], dict[str, str]] | None = None,
    selected_fields: Iterable[str] | None = None,
) -> dict:
    """Parse one summary markdown file to a structured record."""
    if metadata_extractor is None:
        metadata_extractor = extract_extended_summary_metadata
    raw_content = md_path.read_text(encoding="utf-8", errors="ignore")
    # First post-process step: remove markdown bold markers globally.
    content = raw_content.replace("**", "")
    parse_target_fields = set(_normalize_postprocess_selected_fields(selected_fields))
    parse_target_fields.update({"paper_title", "score"})
    parse_target_fields.update(POSTPROCESS_REQUIRED_PARSE_FIELDS)
    if metadata_extractor is extract_extended_summary_metadata:
        metadata = extract_extended_summary_metadata(
            content,
            selected_fields=parse_target_fields,
        )
    else:
        metadata = metadata_extractor(content)
    score_text = metadata.get("score", "")
    score_value = parse_score_value(score_text)

    pdf_source = ""
    pdf_folder = ""
    match = re.search(r"(?im)^PDF Source:\s*(.+)$", content)
    if match:
        raw_pdf_source = _clean_postprocess_text(match.group(1).strip())
        markdown_link_match = re.match(r"^\[([^\]]+)\]\([^)]+\)$", raw_pdf_source)
        if markdown_link_match:
            pdf_source = markdown_link_match.group(1).strip()
        else:
            pdf_source = raw_pdf_source

    folder_match = re.search(r"(?im)^PDF Folder:\s*(.+)$", content)
    if folder_match:
        raw_folder = _clean_postprocess_text(folder_match.group(1).strip())
        markdown_link_match = re.match(r"^\[([^\]]+)\]\([^)]+\)$", raw_folder)
        if markdown_link_match:
            pdf_folder = markdown_link_match.group(1).strip()
        else:
            pdf_folder = raw_folder

    is_ocr_pdf = "yes" if re.search(r"(?im)^PDF is OCR file\.\s*$", content) else "no"

    record = {
        "file_name": md_path.name,
        "md_path": str(md_path.resolve()),
        "pdf_source": pdf_source,
        "pdf_folder": pdf_folder,
        "is_ocr_pdf": is_ocr_pdf,
        "score": score_text,
        "score_value": score_value,
    }
    for field in POSTPROCESS_STRUCTURED_FIELDS:
        if field in record:
            continue
        if selected_fields is not None and field not in parse_target_fields:
            continue
        record[field] = metadata.get(field, "")

    # Parse quality statistics: required fields coverage + detected input format variants.
    missing_required = [
        field_name
        for field_name in POSTPROCESS_REQUIRED_PARSE_FIELDS
        if not str((record.get(field_name) or metadata.get(field_name, ""))).strip()
    ]

    detected_variants: list[str] = []
    if re.search(r"(?im)^\s*[-*]\s+\*\*[^:\n]+:\*\*", raw_content):
        detected_variants.append("bullet_bold_fields")
    if re.search(r"(?im)^\s*(?:[-*]\s*)?(?:\*\*)?[^:\n]{2,60}(?:\*\*)?\s*[:：]\s*.+$", raw_content):
        detected_variants.append("inline_key_value")
    if re.search(r"(?im)^##+\s+", raw_content):
        detected_variants.append("heading_sections")
    if re.search(r"(?is)\{\s*\"[^\"]+\"\s*:\s*", raw_content):
        detected_variants.append("json_like")
    if re.search(r"(?im)^\|.+\|$", raw_content):
        detected_variants.append("markdown_table")
    if not detected_variants:
        detected_variants.append("plain_text")

    # De-duplicate while preserving order.
    seen_variants: set[str] = set()
    unique_variants: list[str] = []
    for variant in detected_variants:
        if variant in seen_variants:
            continue
        seen_variants.add(variant)
        unique_variants.append(variant)

    required_fields_missing = "|".join(missing_required)
    format_variant_detected = "|".join(unique_variants)
    record["required_fields_missing"] = required_fields_missing
    record["format_variant_detected"] = format_variant_detected

    blank_fields = [
        field_name
        for field_name in POSTPROCESS_BLANK_PARSE_FIELDS
        if not str(record.get(field_name, "")).strip()
    ]
    record["blank_fields_detected"] = "|".join(blank_fields)
    record["blank_fields_count"] = str(len(blank_fields))

    parse_quality_parts = [
        f"required_fields_missing={required_fields_missing or 'none'}",
        f"format_variant_detected={format_variant_detected}",
        f"blank_fields_detected={record['blank_fields_detected'] or 'none'}",
        f"blank_fields_count={record['blank_fields_count']}",
    ]
    record["parse_quality"] = ";".join(parse_quality_parts)
    return record


def collect_md_summary_records(
    md_root: Path,
    metadata_extractor: Callable[[str], dict[str, str]] | None = None,
    progress_callback: Callable[[int, int], None] | None = None,
    selected_fields: Iterable[str] | None = None,
    failure_collector: list[dict[str, str]] | None = None,
) -> list[dict]:
    """Collect records from all markdown files in directory."""
    if metadata_extractor is None:
        metadata_extractor = extract_extended_summary_metadata
    records: list[dict] = []
    md_paths = sorted(md_root.rglob("*.md"))
    total = len(md_paths)
    for idx, md_path in enumerate(md_paths, start=1):
        try:
            records.append(
                parse_md_summary_record(
                    md_path,
                    metadata_extractor=metadata_extractor,
                    selected_fields=selected_fields,
                )
            )
        except Exception as exc:  # noqa: BLE001
            if failure_collector is not None:
                failure_collector.append(
                    {
                        "md_path": str(md_path.resolve()),
                        "file_name": md_path.name,
                        "error_type": type(exc).__name__,
                        "error": str(exc),
                    }
                )
        finally:
            if progress_callback is not None:
                progress_callback(idx, total)
    return records


def write_postprocess_parse_failures_csv(output_dir: Path, failures: list[dict[str, str]]) -> Path | None:
    """Persist markdown parse failures for observability/debugging."""
    if not failures:
        return None
    path = output_dir / f"parse_failures_{time.strftime('%Y%m%d_%H%M%S')}.csv"
    fieldnames = ["file_name", "md_path", "error_type", "error"]
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for row in failures:
            writer.writerow({key: row.get(key, "") for key in fieldnames})
    return path


def _normalize_postprocess_selected_fields(selected_fields: Iterable[str] | None) -> list[str]:
    """Normalize selected field names and preserve canonical field order."""
    base_default = [
        field_name for field_name in POSTPROCESS_STRUCTURED_FIELDS
        if field_name in set(POSTPROCESS_DEFAULT_FIELDS)
    ]
    if selected_fields is None:
        return base_default or list(POSTPROCESS_STRUCTURED_FIELDS)

    selected_set = {str(field).strip() for field in selected_fields if str(field).strip()}
    normalized = [
        field_name for field_name in POSTPROCESS_STRUCTURED_FIELDS
        if field_name in selected_set
    ]
    return normalized or (base_default or list(POSTPROCESS_STRUCTURED_FIELDS))


def _normalize_paper_title_for_dedupe(title: str) -> str:
    """Normalize paper titles so equivalent titles collapse to the same key."""
    cleaned = _clean_postprocess_text(title or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip().lower()
    return cleaned


def deduplicate_records_by_paper_title(records: list[dict]) -> list[dict]:
    """Remove duplicate records by paper_title while keeping the best record per title.

    Deduplication policy:
    - Keep only one record per normalized paper_title.
    - Prefer the record with the higher score_value.
    - If score_value ties or is missing, prefer the more complete record.
    - If still tied, keep the earlier record to preserve stable ordering.
    """
    best_by_title: dict[str, tuple[tuple[float, int, int], int]] = {}

    for index, record in enumerate(records):
        title_key = _normalize_paper_title_for_dedupe(str(record.get("paper_title", "")))
        if not title_key:
            continue

        score_value = record.get("score_value")
        try:
            score_rank = float(score_value) if score_value is not None and str(score_value).strip() else float("-inf")
        except Exception:  # noqa: BLE001
            score_rank = float("-inf")

        completeness_rank = sum(1 for value in record.values() if str(value).strip())
        candidate_rank = (score_rank, completeness_rank, -index)
        existing = best_by_title.get(title_key)
        if existing is None or candidate_rank > existing[0]:
            best_by_title[title_key] = (candidate_rank, index)

    deduplicated: list[dict] = []
    for index, record in enumerate(records):
        title_key = _normalize_paper_title_for_dedupe(str(record.get("paper_title", "")))
        if not title_key:
            deduplicated.append(record)
            continue
        best_entry = best_by_title.get(title_key)
        if best_entry is not None and best_entry[1] == index:
            deduplicated.append(record)

    return deduplicated


def write_structured_postprocess_csv(
    output_dir: Path,
    file_stem: str,
    rows: list[dict],
    selected_fields: Iterable[str] | None = None,
) -> Path:
    path = output_dir / f"{file_stem}_{time.strftime('%Y%m%d_%H%M%S')}.csv"
    fieldnames = _normalize_postprocess_selected_fields(selected_fields)
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row.get(key, "") for key in fieldnames})
    return path


def read_csv_rows(csv_path: Path) -> list[dict]:
    rows: list[dict] = []
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            rows.append(row)
    return rows


def build_postprocess_analysis_context(rows: Iterable[dict], max_chars: int = 200000) -> str:
    record_lines: list[str] = []
    for i, rec in enumerate(rows, start=1):
        record_lines.append(
            f"[{i}] file={rec.get('file_name','')} | pdf_source={rec.get('pdf_source','')} | pdf_folder={rec.get('pdf_folder','')} | md_path={rec.get('md_path','')} | is_ocr_pdf={rec.get('is_ocr_pdf','')}")
        record_lines.append(
            f"  basic_info: authors={rec.get('authors','')} | institution={rec.get('institution','')} | year={rec.get('year','')} | publication={rec.get('publication','')}"
        )
        record_lines.append(
            f"  structured_evaluation: score={rec.get('score','')} | topic_match={rec.get('topic_match','')} | quality_of_paper={rec.get('quality_of_paper','')} | method_relevance={rec.get('method_relevance','')} | novelty_for_project={rec.get('novelty_for_project','')} | topic_tags={rec.get('topic_tags','')}"
        )
        record_lines.append(
            f"  core_content: summary={rec.get('summary','')} | key_points={rec.get('key_points','')} | important_numbers={rec.get('important_numbers','')} | action_items={rec.get('action_items','')} | limitations_and_critical={rec.get('limitations_and_critical','')}"
        )
        record_lines.append(
            f"  research_related: innovation_matrix={rec.get('innovation_matrix','')} | experimental_design={rec.get('experimental_design','')} | potential_citation_spot={rec.get('potential_citation_spot','')} | critical_questions={rec.get('critical_questions','')} | charts={rec.get('charts','')} | charts_insight={rec.get('charts_insight','')} | figure_insight={rec.get('figure_insight','')}"
        )
        record_lines.append(
            f"  lab_synthesis: synthesis_complexity={rec.get('synthesis_complexity','')} | chemical_route={rec.get('chemical_route','')} | kinetics_profile={rec.get('kinetics_profile','')} | biocompatibility={rec.get('biocompatibility','')} | lab_warning={rec.get('lab_warning','')} | application_and_future_direction={rec.get('application_and_future_direction','')}"
        )
        record_lines.append(
            f"  swot_analysis: strengths={rec.get('swot_strengths','')} | weaknesses={rec.get('swot_weaknesses','')} | opportunities={rec.get('swot_opportunities','')} | threats={rec.get('swot_threats','')}"
        )
        record_lines.append(
            f"  metadata: abstract={rec.get('abstract','')} | conclusion={rec.get('conclusion','')} | research_question={rec.get('research_question','')} | main_findings={rec.get('main_findings','')} | research_outputs={rec.get('research_outputs','')} | scholarly_mapping={rec.get('scholarly_mapping','')} | citation_sentiment={rec.get('citation_sentiment','')} | adversarial_reviewer={rec.get('adversarial_reviewer','')} | explanation={rec.get('explanation','')}"
        )
        record_lines.append(
            f"  parse_quality: {rec.get('parse_quality','required_fields_missing= | format_variant_detected= | blank_fields_detected=none | blank_fields_count=0')}"
        )
        record_lines.append(f"  mind_map={rec.get('mind_map','')}")

    context_text = "\n".join(record_lines)
    if len(context_text) > max_chars:
        return context_text[:max_chars]
    return context_text


def split_postprocess_analysis_context_chunks(rows: Iterable[dict], max_chars: int) -> list[str]:
    chunk_limit = max(1, max_chars)
    chunks: list[str] = []
    current_lines: list[str] = []

    def flush_chunk() -> None:
        if current_lines:
            chunks.append("\n".join(current_lines).strip())
            current_lines.clear()

    for i, rec in enumerate(rows, start=1):
        record_lines = [
            f"[{i}] file={rec.get('file_name','')} | pdf_source={rec.get('pdf_source','')} | md_path={rec.get('md_path','')}",
            f"  basic_info: authors={rec.get('authors','')} | institution={rec.get('institution','')} | year={rec.get('year','')} | publication={rec.get('publication','')}",
            f"  structured_evaluation: score={rec.get('score','')} | topic_match={rec.get('topic_match','')} | quality_of_paper={rec.get('quality_of_paper','')} | method_relevance={rec.get('method_relevance','')} | novelty_for_project={rec.get('novelty_for_project','')} | topic_tags={rec.get('topic_tags','')}",
            f"  core_content: summary={rec.get('summary','')} | key_points={rec.get('key_points','')} | important_numbers={rec.get('important_numbers','')} | action_items={rec.get('action_items','')} | limitations_and_critical={rec.get('limitations_and_critical','')}",
            f"  research_related: innovation_matrix={rec.get('innovation_matrix','')} | experimental_design={rec.get('experimental_design','')} | potential_citation_spot={rec.get('potential_citation_spot','')} | critical_questions={rec.get('critical_questions','')} | charts={rec.get('charts','')} | charts_insight={rec.get('charts_insight','')} | figure_insight={rec.get('figure_insight','')}",
            f"  lab_synthesis: synthesis_complexity={rec.get('synthesis_complexity','')} | chemical_route={rec.get('chemical_route','')} | kinetics_profile={rec.get('kinetics_profile','')} | biocompatibility={rec.get('biocompatibility','')} | lab_warning={rec.get('lab_warning','')} | application_and_future_direction={rec.get('application_and_future_direction','')}",
            f"  metadata: abstract={rec.get('abstract','')} | conclusion={rec.get('conclusion','')} | research_question={rec.get('research_question','')} | main_findings={rec.get('main_findings','')} | research_outputs={rec.get('research_outputs','')} | scholarly_mapping={rec.get('scholarly_mapping','')} | citation_sentiment={rec.get('citation_sentiment','')} | adversarial_reviewer={rec.get('adversarial_reviewer','')} | explanation={rec.get('explanation','')}",
            f"  parse_quality: {rec.get('parse_quality','required_fields_missing= | format_variant_detected= | blank_fields_detected=none | blank_fields_count=0')}",
            f"  mind_map={rec.get('mind_map','')}",
        ]

        candidate_lines = current_lines + record_lines
        candidate_text = "\n".join(candidate_lines).strip()
        if current_lines and len(candidate_text) > chunk_limit:
            flush_chunk()

        for line in record_lines:
            current_candidate = "\n".join(current_lines + [line]).strip()
            if current_lines and len(current_candidate) > chunk_limit:
                flush_chunk()
            current_lines.append(line)

    flush_chunk()
    return chunks


def filter_postprocess_records(records: list[dict], min_score: float, top_n: int) -> tuple[list[dict], list[dict]]:
    scored = [
        record for record in records
        if record.get("score_value") is not None and float(record["score_value"]) >= min_score
    ]
    scored.sort(key=lambda item: float(item.get("score_value") or 0.0), reverse=True)
    top_records = scored if top_n == 0 else scored[:top_n]
    return scored, top_records


def run_post_process_pipeline(
    md_root: Path,
    post_output_dir: Path,
    min_score: float,
    top_n: int,
    metadata_extractor: Callable[[str], dict[str, str]] | None = None,
    selected_fields: Iterable[str] | None = None,
    progress_callback: Callable[[int, int], None] | None = None,
) -> dict:
    """Run the post-process pipeline with optional custom metadata extractor.

    structured_md is the canonical base CSV. top and merged CSVs are always
    derived from the deduplicated base records produced here.
    """
    if metadata_extractor is None:
        metadata_extractor = extract_extended_summary_metadata
    parse_failures: list[dict[str, str]] = []
    records = collect_md_summary_records(
        md_root,
        metadata_extractor=metadata_extractor,
        progress_callback=progress_callback,
        selected_fields=selected_fields,
        failure_collector=parse_failures,
    )
    parse_failures_path = write_postprocess_parse_failures_csv(
        post_output_dir, parse_failures)
    total_md = len(records) + len(parse_failures)
    parsed_ok = len(records)
    parsed_failed = len(parse_failures)
    if not records:
        return {
            "records": [],
            "scored": [],
            "top_records": [],
            "structured_path": None,
            "top_path": None,
            "merged_path": None,
            "total_md": total_md,
            "parsed_ok": parsed_ok,
            "parsed_failed": parsed_failed,
            "dedup_removed": 0,
            "parse_failures": parse_failures,
            "parse_failures_path": parse_failures_path,
        }

    base_records = deduplicate_records_by_paper_title(records)
    duplicate_removed_count = len(records) - len(base_records)

    structured_path = write_structured_postprocess_csv(
        post_output_dir,
        "structured_md",
        base_records,
        selected_fields=selected_fields,
    )
    scored, top_records = filter_postprocess_records(base_records, min_score=min_score, top_n=top_n)
    top_stem = "all_filtered" if top_n == 0 else f"top_{top_n}"
    top_path = write_structured_postprocess_csv(
        post_output_dir,
        top_stem,
        top_records,
        selected_fields=selected_fields,
    )
    merged_path = write_structured_postprocess_csv(
        post_output_dir,
        "merged_filtered",
        scored,
        selected_fields=selected_fields,
    )
    return {
        "records": base_records,
        "base_records": base_records,
        "raw_records": records,
        "duplicate_removed_count": duplicate_removed_count,
        "total_md": total_md,
        "parsed_ok": parsed_ok,
        "parsed_failed": parsed_failed,
        "dedup_removed": duplicate_removed_count,
        "parse_failures": parse_failures,
        "parse_failures_path": parse_failures_path,
        "scored": scored,
        "top_records": top_records,
        "structured_path": structured_path,
        "top_path": top_path,
        "merged_path": merged_path,
    }


def _extract_genai_text(response: object) -> str:
    text = getattr(response, "text", "")
    if isinstance(text, str):
        return text.strip()
    return ""


def wait_with_cancel(seconds: int, should_stop: Callable[[], bool]) -> None:
    """Sleep in 1-second slices so stop requests can interrupt waiting."""
    for _ in range(max(0, seconds)):
        if should_stop():
            raise RunCancelled("Run cancelled by user.")
        time.sleep(1)


def _run_with_quota_retry(
        call_api: Callable[[], str],
        max_retries: int,
        should_stop: Callable[[], bool],
        on_retry: Callable[[int, int, int], None] | None = None,
) -> str:
    """Run API call with shared retry strategy and backward-compatible retry callback."""
    from gpr_shared_core import run_retry as core_run_retry

    def _on_retry(
        attempt: int,
        total: int,
        wait_seconds: float,
        exc: Exception,
        error_code: int | None,
    ) -> None:
        if on_retry is not None:
            on_retry(attempt, total, int(wait_seconds))

    return core_run_retry(
        call_api=call_api,
        max_retries=max_retries,
        should_stop=should_stop,
        on_retry=_on_retry,
    )


class PostProcessChatSession:
    """Stateful Gemini chat session for post-process multi-turn analysis."""

    def __init__(
            self,
            api_key: str,
            model: str,
            context_text: str = "",
            context_chunks: list[str] | None = None,
    ) -> None:
        self.model = model
        self.context_text = context_text
        self.context_chunks = [chunk for chunk in (context_chunks or []) if chunk.strip()]
        self.client = genai.Client(api_key=api_key)
        self.turn_count = 0
        self.chat = None
        self.uploaded_file = None
        self.uploaded_file_name = ""

    @staticmethod
    def _count_records_in_context(text: str) -> int:
        return len(re.findall(r"(?m)^\[\d+\]\s+file=", text or ""))

    def register_uploaded_file(self, uploaded_file: object | None) -> None:
        """Register uploaded file so lifecycle cleanup can be centralized."""
        self.uploaded_file = uploaded_file
        file_name = getattr(uploaded_file, "name", "") if uploaded_file is not None else ""
        self.uploaded_file_name = str(file_name or "")

    def cleanup_uploaded_file(self) -> tuple[bool, str]:
        """Delete uploaded file from Gemini Files API if present."""
        if not self.uploaded_file_name:
            return True, "No uploaded file to cleanup."
        try:
            self.client.files.delete(name=self.uploaded_file_name)
            deleted_name = self.uploaded_file_name
            self.uploaded_file = None
            self.uploaded_file_name = ""
            return True, f"Deleted uploaded file: {deleted_name}"
        except Exception as exc:  # noqa: BLE001
            return False, f"Failed to delete uploaded file: {exc}"

    def _ensure_chat(self) -> None:
        if self.chat is not None:
            return
        try:
            self.chat = self.client.chats.create(model=self.model)
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"Failed to create Gemini chat session: {exc}") from exc

    def _generate_text(
            self,
            prompt: str,
            max_retries: int,
            should_stop: Callable[[], bool],
            on_retry: Callable[[int, int, int], None] | None = None,
    ) -> str:
        def _call_api() -> str:
            response = self.client.models.generate_content(
                model=self.model,
                contents=prompt,
            )
            analysis_text = _extract_genai_text(response)
            if not analysis_text:
                raise ValueError("Gemini analysis returned empty response.")
            return analysis_text

        return _run_with_quota_retry(
            call_api=_call_api,
            max_retries=max_retries,
            should_stop=should_stop,
            on_retry=on_retry,
        )

    def _compress_context_chunks(
            self,
            max_retries: int,
            should_stop: Callable[[], bool],
            on_retry: Callable[[int, int, int], None] | None = None,
    ) -> str:
        total_chunks = len(self.context_chunks)
        if total_chunks == 0:
            return self.context_text

        compressed_sections: list[str] = []
        for index, chunk in enumerate(self.context_chunks, start=1):
            if should_stop():
                raise RunCancelled("Gemini analysis cancelled by user.")
            chunk_prompt = (
                "You are compressing CSV metadata for second-pass analysis.\n\n"
                + POST_PROCESS_STRUCTURED_CHUNK_TEMPLATE
                + "\n\n"
                "Additional rules:\n"
                "- Preserve file identity using title text only (no markdown decoration).\n"
                "- Prefer evidence from summary/key_points/important_numbers/experimental_design/limitations.\n"
                "- Avoid repeating the same phrase across papers.\n"
                "- Target <= {target} characters for this chunk.\n\n"
                "CSV chunk {index}/{total_chunks}:\n{chunk}"
            ).format(target=POST_PROCESS_CHUNK_COMPRESSION_TARGET, index=index, total_chunks=total_chunks, chunk=chunk)
            chunk_summary = self._generate_text(
                prompt=chunk_prompt,
                max_retries=max_retries,
                should_stop=should_stop,
                on_retry=on_retry,
            )
            compressed_sections.append(
                f"[Chunk {index}/{total_chunks}] {chunk_summary.strip()}"
            )

        compressed_text = "\n\n".join(compressed_sections).strip()
        if len(compressed_text) <= POST_PROCESS_CONTEXT_MAX_CHARS:
            return compressed_text

        batch_sections = compressed_sections
        while len("\n\n".join(batch_sections)) > POST_PROCESS_CONTEXT_MAX_CHARS and len(batch_sections) > 1:
            next_sections: list[str] = []
            batch_size = 8
            batch_count = (len(batch_sections) + batch_size - 1) // batch_size
            for batch_index in range(batch_count):
                if should_stop():
                    raise RunCancelled("Gemini analysis cancelled by user.")
                batch = batch_sections[batch_index * batch_size:(batch_index + 1) * batch_size]
                batch_prompt = (
                    "You are merging already-structured per-paper summaries. Preserve one line per paper whenever possible.\n"
                    "Keep the same schema: title | score_vector(...) | why_selected_evidence | key_risks | actionable_hints\n"
                    "Do not output generic statements. Keep concrete evidence and risks only.\n"
                    "Keep the merged result under {limit} characters.\n\n"
                    + "\n\n".join(batch)
                ).format(limit=POST_PROCESS_CHUNK_COMPRESSION_TARGET * 1.5)
                batch_summary = self._generate_text(
                    prompt=batch_prompt,
                    max_retries=max_retries,
                    should_stop=should_stop,
                    on_retry=on_retry,
                )
                next_sections.append(
                    f"[Batch {batch_index + 1}/{batch_count}] {batch_summary.strip()}"
                )
            batch_sections = next_sections

        return "\n\n".join(batch_sections).strip()

    def ask(
            self,
            prompt: str,
            max_retries: int,
            should_stop: Callable[[], bool],
            on_retry: Callable[[int, int, int], None] | None = None,
    ) -> str:
        """Send a single new user prompt and keep session history for next turns."""
        if should_stop():
            raise RunCancelled("Gemini analysis cancelled by user.")

        context_text = self.context_text
        if self.turn_count == 0:
            if self.uploaded_file is not None:
                message = [prompt, self.uploaded_file]
            elif self.context_chunks:
                context_text = self._compress_context_chunks(
                    max_retries=max_retries,
                    should_stop=should_stop,
                    on_retry=on_retry,
                )
                message = (
                    "Session context (persistent for all following turns):\n"
                    f"{context_text}\n\n"
                    "Now answer the user's first question below.\n\n"
                    f"{prompt}"
                )
            else:
                if context_text:
                    message = (
                        "Session context (persistent for all following turns):\n"
                        f"{context_text}\n\n"
                        "Now answer the user's first question below.\n\n"
                        f"{prompt}"
                    )
                else:
                    message = prompt
        else:
            message = prompt

        self._ensure_chat()

        def _call_api() -> str:
            response = self.chat.send_message(message)  # type: ignore[union-attr]
            analysis_text = _extract_genai_text(response)
            if not analysis_text:
                raise ValueError("Gemini analysis returned empty response.")
            return analysis_text

        analysis_text = _run_with_quota_retry(
            call_api=_call_api,
            max_retries=max_retries,
            should_stop=should_stop,
            on_retry=on_retry,
        )
        if should_stop():
            raise RunCancelled("Gemini analysis cancelled by user.")

        self.turn_count += 1
        return analysis_text

    def run_second_pass_analysis(
            self,
            analysis_mode: str = "cross-paper-synthesis",
            max_retries: int = 3,
            should_stop: Callable[[], bool] | None = None,
            on_retry: Callable[[int, int, int], None] | None = None,
    ) -> str:
        """Run second-pass analysis across multiple papers with cross-paper synthesis."""
        if should_stop is None:
            should_stop = lambda: False
        if should_stop():
            raise RunCancelled("Second-pass analysis cancelled by user.")

        if analysis_mode == "cross-paper-synthesis":
            prompt = (
                "You are analyzing a corpus of academic papers. Based on the CSV metadata provided below, "
                "perform a comprehensive cross-paper synthesis analysis with the following structure:\n\n"
                "## CROSS-PAPER SYNTHESIS\n\n"
                "### 1. Common Themes (3-8 bullets)\n"
                "Extract recurring concepts, methods, or research directions shared across multiple papers:\n\n"
                "### 2. Key Differences (3-8 bullets)\n"
                "Identify fundamental differences in approach, scope, or conclusions between papers:\n\n"
                "### 3. Research Gaps (3-8 bullets)\n"
                "Identify underexplored areas, limitations that span multiple papers, or missing comparisons:\n\n"
                "### 4. Promising Directions (3-8 bullets)\n"
                "Suggest promising future research directions based on the combination of papers:\n\n"
                "### 5. Mechanistic Hypotheses (2-5 with evidence)\n"
                "Propose mechanistic explanations integrating findings across papers with evidence support:\n\n"
                "### 6. Experiment Suggestions (8-12 actionable)\n"
                "Suggest specific experiments that would address gaps or test hypotheses:\n\n"
                "### 7. Competitiveness Assessment\n"
                "Based on these papers, assess the competitive landscape and strategic positioning:\n\n"
                "---\n\n"
                "CSV METADATA CONTEXT:\n"
                f"{self.context_text}\n\n"
                "Now provide your comprehensive cross-paper synthesis analysis above."
            )
        elif analysis_mode == "ranking-with-synthesis":
            prompt = (
                "You are performing a second-pass analysis ranking and synthesizing academic papers. "
                "First, rank the papers by overall utility for a research project using their scores and field-specific merit. "
                "Then extract synthesis insights.\n\n"
                "## RANKING & SYNTHESIS\n\n"
                "### 1. Paper Ranking (with reasoning)\n\n"
                "### 2. Synthesis of Top Papers (3-5 key integrative insights)\n\n"
                "### 3. Critical Comparison of Methods\n\n"
                "### 4. Research Landscape Overview\n\n"
                "### 5. Recommendations for Further Analysis\n\n"
                "---\n\n"
                "CSV METADATA CONTEXT:\n"
                f"{self.context_text}\n\n"
                "Now provide your ranking and synthesis analysis above."
            )
        elif analysis_mode == "mechanism-focus":
            prompt = (
                "You are performing deep mechanistic analysis across research papers. "
                "Focus on understanding mechanisms, rate-limiting steps, and system interactions.\n\n"
                "## MECHANISTIC DEEP DIVE\n\n"
                "### 1. Core Mechanism Synthesis (integrating across papers)\n\n"
                "### 2. Rate-Limiting Steps Identified\n\n"
                "### 3. Experimental Support for Mechanisms\n\n"
                "### 4. Competing Mechanistic Hypotheses\n\n"
                "### 5. Experiments to Distinguish Mechanisms (8-12 specific)\n\n"
                "---\n\n"
                "CSV METADATA CONTEXT:\n"
                f"{self.context_text}\n\n"
                "Now provide your mechanistic analysis above."
            )
        else:
            prompt = (
                "Perform a comprehensive analysis of the papers provided in the following CSV metadata:\n\n"
                f"{self.context_text}\n\n"
                "Provide synthesis insights, key findings, and recommendations."
            )

        return self._generate_text(
            prompt=prompt,
            max_retries=max_retries,
            should_stop=should_stop,
            on_retry=on_retry,
        )


# ============================================================================
# Post-Process Helper Functions & Default Metadata Extractor
# ============================================================================

def _normalize_metadata_key(raw: str) -> str:
    """Normalize field names for comparison (handle markdown, underscores, etc)."""
    key = re.sub(r"[*`\[\]{}]", "", raw or "")
    # Strip parenthetical qualifiers like "(35%)" from labels.
    key = re.sub(r"\([^)]*\)", " ", key)
    key = key.replace("_", " ").replace("-", " ")
    key = re.sub(r"\b\d+(?:\.\d+)?\s*%\b", " ", key)
    key = re.sub(r"\s+", " ", key).strip().lower()
    return key


def _normalize_summary_heading(raw: str) -> str:
    """Extract field name from markdown heading format."""
    text = (raw or "").strip()
    text = re.sub(r"^\s*(?:#{1,6}\s*)?(?:[-*]\s*)?(?:\d+[.)]\s*)?", "", text)
    text = text.strip().strip("*`")
    text = re.sub(r"\s*[:：]\s*$", "", text)
    text = re.sub(r"\s*[–—-]\s*$", "", text)
    return _normalize_metadata_key(text)


def _field_joiner(canonical: str) -> str:
    """Determine how to join multi-line field values."""
    if canonical in {"summary", "abstract", "conclusion", "explanation", "paper_title", "doi_url"}:
        return " "
    if canonical == "key_points":
        return "\n"
    return " | "


def _field_sort_key(field_name: str) -> int:
    """Get sort index for field."""
    try:
        return POSTPROCESS_STRUCTURED_FIELDS.index(field_name)
    except ValueError:
        return len(POSTPROCESS_STRUCTURED_FIELDS)


def _extract_named_field_block(
        lines: list[str],
        start_idx: int,
        joiner: str,
        known_keys: set[str],
        known_starters: set[str] | None = None,
        seed_text: str = "",
) -> str:
    """Extract multi-line content for a field starting at given line."""
    if known_starters is None:
        known_starters = set()
    
    result_lines = [seed_text] if seed_text else []
    idx = start_idx + 1
    
    while idx < len(lines):
        line = lines[idx]
        line_stripped = line.strip()
        
        # Check if this is a new field header
        if _FIELD_LINE_PATTERN.match(line):
            break
        
        # Check if this is a section heading
        heading_key = _normalize_summary_heading(line)
        if heading_key and heading_key in known_keys:
            break
        if heading_key and heading_key in known_starters:
            break
        
        # Empty line might signal end of section
        if not line_stripped:
            if result_lines:
                idx += 1
                continue
            break
        
        result_lines.append(line_stripped)
        idx += 1
    
    text = joiner.join(result_lines).strip()
    return _clean_postprocess_text(text)


def _extract_core_finding_column(markdown_text: str) -> str:
    """Extract only the Core Finding column from a markdown table or list block."""
    if not markdown_text.strip():
        return ""

    lines = [line.rstrip() for line in markdown_text.splitlines()]
    table_lines = [line for line in lines if line.strip().startswith("|") and line.strip().endswith("|")]
    if not table_lines:
        # Fallback for flattened tables where rows were collapsed into a single pipe-delimited line.
        tokens = [token.strip() for token in re.split(r"\|", markdown_text) if token.strip()]
        tokens = [token for token in tokens if not re.fullmatch(r":?-{3,}:?", token)]
        if len(tokens) >= 3:
            header_tokens = tokens[:3]
            findings: list[str] = []
            idx = 3
            while idx + 2 < len(tokens):
                row = tokens[idx:idx + 3]
                if row == header_tokens:
                    idx += 3
                    continue
                value = row[0].strip()
                if value and value not in {"Core Finding", "---"}:
                    findings.append(value)
                idx += 3
            if findings:
                return _clean_postprocess_text(" | ".join(findings))
        # Final fallback: return compact non-table text as-is.
        return _clean_postprocess_text(" ".join(line.strip() for line in lines if line.strip()))

    header_cells = [cell.strip() for cell in table_lines[0].strip().strip("|").split("|")]
    core_index = None
    for idx, cell in enumerate(header_cells):
        if _normalize_metadata_key(cell) == "core finding":
            core_index = idx
            break

    if core_index is None:
        return _clean_postprocess_text(" ".join(line.strip() for line in lines if line.strip()))

    findings: list[str] = []
    for line in table_lines[1:]:
        stripped = line.strip()
        if re.fullmatch(r"\|[:\-\s|]+\|", stripped):
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        if core_index >= len(cells):
            continue
        value = cells[core_index].strip()
        if value and value not in {"Core Finding", "---"}:
            findings.append(value)

    if findings:
        return _clean_postprocess_text(" | ".join(findings))

    return _clean_postprocess_text(" ".join(line.strip() for line in lines if line.strip()))


def _extract_same_level_heading_block(
        markdown_text: str,
        aliases: set[str],
        joiner: str = " | ",
) -> str:
    """Extract block by heading level: from matched heading to next same-level heading."""
    if not markdown_text.strip() or not aliases:
        return ""

    lines = markdown_text.splitlines()
    heading_pattern = re.compile(r"^\s*(#{1,6})\s+(.+?)\s*$")
    normalized_aliases = {_normalize_metadata_key(alias) for alias in aliases}

    for idx, line in enumerate(lines):
        match = heading_pattern.match(line)
        if not match:
            continue

        level = len(match.group(1))
        heading_text = _normalize_summary_heading(match.group(2))
        if heading_text not in normalized_aliases:
            continue

        end_idx = len(lines)
        for j in range(idx + 1, len(lines)):
            next_match = heading_pattern.match(lines[j])
            if next_match and len(next_match.group(1)) == level:
                end_idx = j
                break

        chunk_lines = [ln.strip() for ln in lines[idx + 1:end_idx] if ln.strip()]
        if not chunk_lines:
            return ""
        return _clean_postprocess_text(joiner.join(chunk_lines).strip())

    return ""


# Compiled regex patterns from EXT
_FIELD_LINE_PATTERN = re.compile(
    r"(?im)^\s*(?:[-*]\s*)?(?:\*\*)?([^:\n]+?)(?:\*\*)?\s*[:：]\s*(?:\*\*)?\s*(.*?)\s*$")
_SCORE_PATTERN = re.compile(
    r"(?im)^\s*(?:[-*]\s*)?\**score\**\s*[:：]\s*([0-9]+(?:\.[0-9]+)?)\s*(?:/[0-9]+)?")
_JSON_SCORE_PATTERN = re.compile(
    r'"score"\s*:\s*([0-9]+(?:\.[0-9]+)?)', re.IGNORECASE)
_TAGS_PATTERN = re.compile(
    r"(?im)^\s*(?:[-*]\s*)?\**topic[_\s-]*tags\**\s*[:：]\s*(.+)$")
_JSON_TAGS_PATTERN = re.compile(
    r'"topic[_\s-]*tags"\s*:\s*\[(.*?)\]', re.IGNORECASE | re.DOTALL)
_JSON_SUMMARY_PATTERN = re.compile(
    r'"summary"\s*:\s*"(.*?)"', re.IGNORECASE | re.DOTALL)
_JSON_FIELD_PATTERN_TEMPLATE = r'"{field}"\s*:\s*\[(.*?)\]'

BLOCK_EXTRACTION_FIELDS = {
    "topic_match", "quality_of_paper", "method_relevance", "novelty_for_project",
    "napkin_formula", "qalmri_analysis", "delta_vs_sota",
    "innovation_matrix", "experimental_design", "potential_citation_spot",
    "reproducibility_checklist", "quantitative_benchmark",
    "critical_questions", "charts", "charts_insight", "figure_insight",
    "synthesis_complexity", "chemical_route", "kinetics_profile", "biocompatibility",
    "lab_warning", "application_and_future_direction", "mind_map", "abstract",
    "conclusion", "research_question", "main_findings", "research_outputs",
    "scholarly_mapping", "citation_sentiment", "adversarial_reviewer",
    "explanation", "summary", "important_numbers", "action_items",
    "limitations_and_critical", "logic_chain", "swot_strengths", "swot_weaknesses",
    "swot_opportunities", "swot_threats",
}

SUMMARY_METADATA_KEY_STARTERS = {
    "score", "topic match", "quality of paper", "method relevance",
    "novelty for project", "triage label", "authors", "institution", "year", "publication",
    "napkin formula", "qalmri analysis", "delta vs sota", "reproducibility checklist",
    "quantitative benchmark",
    "topic_tags", "topic tags", "summary", "key_points", "key points",
    "important_numbers", "important numbers", "action_items", "action items",
    "limitations and critical", "innovation matrix", "experimental design",
    "potential citation spot", "critical questions", "charts", "charts insight",
    "figure insight", "synthesis complexity", "chemical route", "kinetics profile",
    "biocompatibility", "lab warning", "application and future direction",
    "mind map", "abstract", "conclusion", "research question", "main findings",
    "research outputs", "scholarly mapping", "citation sentiment", "adversarial reviewer",
    "explanation", "strengths", "weaknesses", "opportunities",
    "threats", "swot", "swot analysis",
}


HEADING_CHUNK_FALLBACK_FIELDS = {
    "summary",
    "key_points",
    "important_numbers",
    "action_items",
    "limitations_and_critical",
    "innovation_matrix",
    "experimental_design",
    "critical_questions",
    "charts_insight",
}


def _parse_json_list_text(raw: str) -> str:
    """Parse JSON list format into pipe-separated text."""
    cleaned = [token.strip().strip('"\'')
               for token in raw.split(",") if token.strip()]
    return " | ".join(cleaned)


def extract_markdown_field(markdown_text: str, field_name: str) -> str:
    """Extract field value from markdown in two formats:
    - **Field:** value
    - ### Field\ncontent...next_section
    """
    # Try inline field pattern with or without markdown bold markers.
    pattern1 = rf"(?im)^\s*(?:[-*]\s*)?(?:\*\*)?{re.escape(field_name)}(?:\*\*)?\s*[:：]\s*(.+)$"
    match1 = re.search(pattern1, markdown_text)
    if match1:
        return match1.group(1).strip()
    
    # Try pattern: ### Field\ncontent...
    pattern2 = rf"(?im)^###\s*{re.escape(field_name)}\s*$"
    match2 = re.search(pattern2, markdown_text)
    if match2:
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
    """Deduplicate titles, keeping the longest/most informative version."""
    if not title_list:
        return []
    
    def normalize_title(t: str) -> str:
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
            if len(title) > len(seen[norm]):
                result.remove(seen[norm])
                seen[norm] = title
                result.append(title)
    
    return result


def extract_figures_analysis(markdown_text: str) -> dict[str, str]:
    """Extract figures/charts analysis with unified field names."""
    result: dict[str, str] = {}
    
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
    """Extract SWOT analysis (Strengths, Weaknesses, Opportunities, Threats)."""
    result: dict[str, str] = {}
    
    swot_fields = {
        "strengths": ["strengths", "strength", "优势", "强项"],
        "weaknesses": ["weaknesses", "weakness", "弱点", "劣势"],
        "opportunities": ["opportunities", "opportunity", "机会", "机遇"],
        "threats": ["threats", "threat", "威胁", "风险"],
    }
    
    for key, labels in swot_fields.items():
        for label in labels:
            value = extract_markdown_field(markdown_text, label)
            if value:
                result[key] = value
                break
    
    return result


def extract_extended_summary_metadata(
    summary_markdown: str,
    selected_fields: Iterable[str] | None = None,
) -> dict[str, str]:
    """Extract extended structured fields used by post-process analysis.
    
    This is the default metadata extractor for parse_md_summary_record.
    """
    # First normalize markdown emphasis markers so matchers can stay plain-text.
    summary_markdown = summary_markdown.replace("**", "")

    field_aliases = {
        "paper_title": {"paper title", "title", "paper"},
        "doi_url": {"doi", "url", "doi/url", "link"},
        "authors": {"authors", "author list"},
        "institution": {"institution", "institutions", "affiliation"},
        "year": {"year", "publication year"},
        "publication": {"publication", "venue", "journal", "conference"},
        "score": {"score"},
        "triage_label": {"triage label", "triage"},
        "logic_chain": {"logic chain", "logic", "research logic"},
        "napkin_formula": {"napkin formula"},
        "qalmri_analysis": {"qalmri analysis", "qalmri", "question/alternatives/logic/method/results/inferences"},
        "delta_vs_sota": {"delta vs sota", "delta vs sota comparison"},
        "topic_match": {"topic match"},
        "quality_of_paper": {"quality of paper"},
        "method_relevance": {"method relevance"},
        "novelty_for_project": {"novelty for project"},
        "topic_tags": {"topic tags", "topic tag"},
        "summary": {"summary"},
        "key_points": {"key points", "key point"},
        "important_numbers": {"important numbers", "important number"},
        "action_items": {"action items", "action item"},
        "limitations_and_critical": {"limitations and critical", "limitations", "critical"},
        "innovation_matrix": {"innovation matrix"},
        "experimental_design": {"experimental design"},
        "reproducibility_checklist": {"reproducibility checklist", "reproducibility"},
        "potential_citation_spot": {"potential citation spot"},
        "critical_questions": {"critical questions", "critical question"},
        "charts": {"charts", "chart"},
        "charts_insight": {"charts insight", "chart insight"},
        "figure_insight": {"figure insight"},
        "quantitative_benchmark": {"quantitative benchmark", "benchmark tables", "parameter-outcome matrix"},
        "synthesis_complexity": {"synthesis complexity"},
        "chemical_route": {"chemical route"},
        "kinetics_profile": {"kinetics profile"},
        "biocompatibility": {"biocompatibility"},
        "lab_warning": {"lab warning"},
        "application_and_future_direction": {"application and future direction"},
        "mind_map": {"mind map", "mind map of whole paper"},
        "abstract": {"abstract"},
        "conclusion": {"conclusion"},
        "research_question": {"research question"},
        "main_findings": {"main findings", "main finding"},
        "research_outputs": {"research outputs", "research output"},
        "scholarly_mapping": {"scholarly mapping", "academic genealogy", "positioning", "future trajectory", "killer apps"},
        "citation_sentiment": {"citation sentiment", "supporting", "neutral", "critical/disputing"},
        "adversarial_reviewer": {"adversarial reviewer", "the adversarial reviewer", "virtual peer review"},
        "explanation": {"explanation"},
        "swot_strengths": {"strengths", "strength", "优势", "强项"},
        "swot_weaknesses": {"weaknesses", "weakness", "弱点", "劣势"},
        "swot_opportunities": {"opportunities", "opportunity", "机会", "机遇"},
        "swot_threats": {"threats", "threat", "威胁", "风险"},
    }

    requested_fields = set(field_aliases.keys())
    if selected_fields is not None:
        requested_fields = {
            str(field).strip()
            for field in selected_fields
            if str(field).strip() in field_aliases
        }
        requested_fields.update({"paper_title", "score"})
        if not requested_fields:
            requested_fields = set(field_aliases.keys())

    alias_to_field: dict[str, str] = {}
    for canonical, aliases in field_aliases.items():
        if canonical not in requested_fields:
            continue
        for alias in aliases:
            alias_to_field[_normalize_metadata_key(alias)] = canonical

    known_keys = set(alias_to_field.keys())
    known_starters = {
        _normalize_metadata_key(starter) for starter in SUMMARY_METADATA_KEY_STARTERS
    }
    result = {key: "" for key in field_aliases}
    lines = summary_markdown.splitlines()
    h1_match = None

    # Extract paper_title from H1 heading
    if not result.get("paper_title"):
        for line in lines:
            first_line = line.strip()
            h1_match = re.match(r"^#+\s+(.+)$", first_line)
            if h1_match:
                title = h1_match.group(1).strip()
                title = re.sub(r"[\*_`\[\]{}]", "", title)
                result["paper_title"] = title
                break

    for idx, line in enumerate(lines):
        match = _FIELD_LINE_PATTERN.match(line)
        if not match:
            continue
        field_name = _normalize_metadata_key(match.group(1))
        canonical = alias_to_field.get(field_name)
        if not canonical:
            continue
        current_value = result.get(canonical, "")
        if current_value and not (canonical == "paper_title" and h1_match):
            continue
        inline_value = (match.group(2) or "").strip()
        
        joiner = _field_joiner(canonical)
        seed_text = inline_value if canonical in BLOCK_EXTRACTION_FIELDS else ""
        if inline_value and canonical not in BLOCK_EXTRACTION_FIELDS:
            result[canonical] = _clean_postprocess_text(inline_value)
            continue

        result[canonical] = _extract_named_field_block(
            lines, idx, joiner, known_keys, known_starters, seed_text=seed_text)

    # Secondary scan for section headings
    for idx, line in enumerate(lines):
        if _FIELD_LINE_PATTERN.match(line):
            continue
        heading_key = _normalize_summary_heading(line)
        canonical = alias_to_field.get(heading_key)
        if not canonical or canonical not in requested_fields or result.get(canonical):
            continue
        result[canonical] = _extract_named_field_block(
            lines, idx, _field_joiner(canonical), known_keys, known_starters)

    # Extract DOI/URL from markdown link format
    if not result.get("doi_url"):
        doi_url_patterns = [
            r"(?im)[-*]?\s*\*?\*?doi[_/\s-]*url?\*?\*?\s*[:：]\s*\[([^\]]+)\]",
            r"(?im)[-*]?\s*\*?\*?doi[_/\s-]*url?\*?\*?\s*[:：]\s*<([^>]+)>",
            r"(?im)[-*]?\s*\*?\*?doi[_/\s-]*url?\*?\*?\s*[:：]\s*([^\s\n\]]+)",
        ]
        for pattern in doi_url_patterns:
            match = re.search(pattern, summary_markdown)
            if match:
                result["doi_url"] = match.group(1).strip()
                break

    # Extract scores
    score_match = _SCORE_PATTERN.search(summary_markdown)
    if score_match:
        result["score"] = score_match.group(1)
    else:
        json_score_match = _JSON_SCORE_PATTERN.search(summary_markdown)
        if json_score_match:
            result["score"] = json_score_match.group(1)

    # Extract topic tags
    tags_match = _TAGS_PATTERN.search(summary_markdown)
    if tags_match:
        result["topic_tags"] = tags_match.group(1).strip()
    else:
        json_tags_match = _JSON_TAGS_PATTERN.search(summary_markdown)
        if json_tags_match:
            result["topic_tags"] = _parse_json_list_text(
                json_tags_match.group(1)).replace(" | ", ", ")

    # Extract summary from JSON if not found
    if not result["summary"]:
        json_summary_match = _JSON_SUMMARY_PATTERN.search(summary_markdown)
        if json_summary_match:
            result["summary"] = re.sub(
                r"\s+", " ", json_summary_match.group(1)).strip()

    # JSON fallback for remaining fields
    for field_name in sorted(requested_fields, key=_field_sort_key):
        if result.get(field_name):
            continue
        json_field = r"|".join(
            re.escape(alias).replace(r"\\ ", r"[\\s_-]+")
            for alias in field_aliases[field_name]
        )
        json_match = re.search(
            rf'(?is)"(?:{json_field})"\s*:\s*(?:"(.*?)"|\[(.*?)\])',
            summary_markdown,
        )
        if not json_match:
            continue
        value = json_match.group(1) if json_match.group(1) is not None else json_match.group(2)
        if value is None:
            continue
        if field_name in {"summary", "abstract", "conclusion", "explanation"}:
            result[field_name] = _clean_postprocess_text(re.sub(r"\s+", " ", value).strip())
        else:
            result[field_name] = _clean_postprocess_text(
                _parse_json_list_text(value) if "," in value else re.sub(r"\s+", " ", value).strip()
            )

    # Final cleanup
    for field_name, field_value in list(result.items()):
        result[field_name] = _clean_postprocess_text(field_value)

    # Apply post-processing refinements
    # 1. Title deduplication (if multiple titles extracted via aliases)
    if result.get("paper_title"):
        titles = [t.strip() for t in result["paper_title"].split("|") if t.strip()]
        if titles:
            deduped = deduplicate_titles_keep_best(titles)
            result["paper_title"] = deduped[0] if deduped else ""
    
    # 2. Standardize chart/figure field names
    if any(field in requested_fields for field in {"charts", "charts_insight", "figure_insight"}):
        figures = extract_figures_analysis(summary_markdown)
        for field_name, value in figures.items():
            if field_name in requested_fields and value and not result.get(field_name):
                result[field_name] = value

    # 2.5 Heading-level chunk fallback for fields that frequently appear as sections.
    for field_name in sorted(HEADING_CHUNK_FALLBACK_FIELDS, key=_field_sort_key):
        if field_name not in requested_fields or result.get(field_name):
            continue
        aliases = field_aliases.get(field_name, set())
        if not aliases:
            continue
        heading_block = _extract_same_level_heading_block(
            summary_markdown,
            aliases=aliases,
            joiner=_field_joiner(field_name),
        )
        if heading_block:
            result[field_name] = heading_block
    
    # 3. Extract SWOT analysis if not found via field patterns
    for swot_field in ["swot_strengths", "swot_weaknesses", "swot_opportunities", "swot_threats"]:
        if swot_field not in requested_fields:
            continue
        if not result.get(swot_field):
            # Try to extract from SWOT section
            swot_dict = extract_swot_analysis(summary_markdown)
            short_name = swot_field.replace("swot_", "")
            if short_name in swot_dict:
                result[swot_field] = swot_dict[short_name]

    # Normalize key_points after all extraction/fallback passes so fallback-filled values are also cleaned.
    if result.get("key_points"):
        result["key_points"] = _extract_core_finding_column(result["key_points"])
    
    return result
