"""Dual-source template import: specification-document text extraction and
spec-vs-master conflict detection (P1-1).

Teachers may upload an optional university format-specification document
(``.pdf``/``.docx``/``.md``/``.txt``/``.doc``) alongside the Word master. This
module extracts that document's text under the same strict, fail-closed
safety rules already used for policy imports, and deterministically compares
explicit spec requirements against the measured ``TemplateFactBundle`` /
``TemplateSemanticIR`` facts -- even when AI is off. When AI is active, its
``conflicts_for_teacher`` are merged with these deterministic findings,
deduplicated by ``code``. Every conflict stays grounded: any ``node_ids`` it
carries must already exist in ``bundle.node_index``.
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any, Iterable

from fastapi import HTTPException, UploadFile

from app.services.policy_import import extract_policy_text
from app.services.spec_engine import GENERIC_SPEC_IMPORT_EXTENSIONS
from app.services.template_fact_bundle import TemplateFactBundle, _DIGIT_FONT_HINT_RE
from app.services.template_llm_compiler import TeacherConflictIR, TemplateSemanticIR
from app.services.upload_security import IMPORT_MAX_BYTES, read_limited

_COVER_FIELD_KEYWORDS = ("院系", "系别", "专业方向", "密级", "英文题目", "指导教师")
_COVER_ANCHOR_RE = re.compile(r"封面|扉页|封皮|cover", re.I)
_LABEL_CLEAN_RE = re.compile(r"[\s：:]+")
_KNOWN_FONT_NAMES = (
    "Times New Roman", "Courier New", "Calibri", "Arial",
    "微软雅黑", "等线", "宋体", "黑体", "仿宋", "楷体",
)
_WORD_COUNT_RE = re.compile(r"(?:正文|论文|全文)[^。\n]{0,12}(?:不少于|不低于|至少)\s*([\d,，]{3,8})\s*字")
_REFERENCE_COUNT_RE = re.compile(r"参考文献[^。\n]{0,12}(?:不少于|不低于|至少)\s*(\d{1,4})\s*篇")
_ABSTRACT_LENGTH_RE = re.compile(r"摘要[^。\n]{0,20}(\d{2,4})\s*[-~到至]\s*(\d{2,4})\s*字")
_CAPTION_NUMBERING_RE = re.compile(r"[图表]\s*(\d+)\s*([-.、])\s*(\d+)")


def extract_spec_source_text(file: UploadFile) -> tuple[str, dict[str, Any]]:
    """Safely extract text from an optional specification document.

    Enforces strict extension and byte-size limits before any parsing, and
    fails closed with HTTP 400 for anything unsupported, empty or unreadable.
    Returns ``(spec_text, spec_source_meta)``.
    """
    filename = Path(file.filename or "").name
    suffix = Path(filename).suffix.lower()
    if not filename or suffix not in GENERIC_SPEC_IMPORT_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail="规范文档只支持 .doc、.docx、.pdf、.md、.markdown 或 .txt 文件",
        )
    data = read_limited(file, IMPORT_MAX_BYTES)
    if not data:
        raise HTTPException(status_code=400, detail="规范文档内容为空")
    try:
        text, truncated = extract_policy_text(data, filename, full_text=False)
    except HTTPException as exc:
        # extract_policy_text fails closed with 415/422/503; a spec file is
        # optional, so any extraction failure is reported as a clean 400.
        if exc.status_code in (415, 422):
            raise HTTPException(status_code=400, detail=exc.detail) from exc
        raise
    spec_source_meta = {
        "filename": filename,
        "sha256": hashlib.sha256(data).hexdigest(),
        "ext": suffix,
        "char_count": len(text),
        "truncated": bool(truncated),
    }
    return text, spec_source_meta


def _find_evidence(spec_text: str, keyword: str, *, window: int = 30) -> str:
    index = spec_text.find(keyword)
    if index < 0:
        return ""
    start = max(0, index - 10)
    end = min(len(spec_text), index + len(keyword) + window)
    return spec_text[start:end].strip()


def _spec_font_name(spec_text: str) -> str:
    lowered = spec_text.lower()
    for name in _KNOWN_FONT_NAMES:
        if name.lower() in lowered:
            return name
    return ""


def _compact(text: str) -> str:
    return "".join((text or "").split())


def _cover_spec_snippets(spec_text: str) -> list[str]:
    """Extract cover-scoped sentences/lines so body prose is not misread as cover requirements."""
    # Group lines split inside the same Chinese enumeration sentence (e.g. ending in '、' or '，').
    raw_lines = [line.strip() for line in spec_text.splitlines()]
    merged_blocks: list[str] = []
    buffer = ""
    for line in raw_lines:
        if not line:
            if buffer and not buffer.endswith(("。", "；", ";")):
                continue
            if buffer:
                merged_blocks.append(buffer)
                buffer = ""
            continue
        if buffer:
            buffer = f"{buffer}{line}" if buffer.endswith(("、", "，", ",", "：", ":")) else f"{buffer} {line}"
        else:
            buffer = line
        if line.endswith(("。", "；", ";")):
            merged_blocks.append(buffer)
            buffer = ""
    if buffer:
        merged_blocks.append(buffer)

    snippets: list[str] = []
    for block in merged_blocks:
        for sentence in re.split(r"(?<=[。；;])", block):
            cleaned = sentence.strip()
            if cleaned and _COVER_ANCHOR_RE.search(cleaned):
                snippets.append(cleaned)
    return snippets


def _bundle_cover_labels(bundle: TemplateFactBundle) -> list[str]:
    """Extract cover table labels from bundle nodes, including pre-filled value cells."""
    labels: list[str] = []
    index = bundle.node_index
    for node in bundle.nodes:
        if node.kind != "table_cell" or not node.before_first_heading:
            continue
        if node.table_index is None or node.row_index is None or node.col_index is None or node.col_index == 0:
            continue
        left = index.get(f"tbl:{node.table_index}:r{node.row_index}:c{node.col_index - 1}")
        if left is None:
            continue
        # Only treat left cell as a label if it contains label-like text (ends with colon or short label).
        raw_left = left.text.strip()
        if not raw_left:
            continue
        # Strip embedded short instructions like '标签黑体、内容宋体。' before taking the label.
        cleaned_left = re.sub(r"[^：:\n]{0,20}黑体[^。\n]{0,20}。", "", raw_left)
        cleaned_left = cleaned_left.replace("\n", " ").strip()
        # Look for the trailing label segment ending in colon, or the compact label text when short.
        colon_match = re.search(r"([^\s：:]{1,20}(?:\s+[^\s：:]{1,10})*)\s*[：:]\s*$", cleaned_left)
        if colon_match:
            label = _LABEL_CLEAN_RE.sub("", colon_match.group(1))
        else:
            label = _LABEL_CLEAN_RE.sub("", cleaned_left)
        if 1 <= len(label) <= 20:
            labels.append(label)
    return labels


def detect_spec_vs_master_conflicts(
    bundle: TemplateFactBundle,
    ir: TemplateSemanticIR,
    spec_text: str | None,
    *,
    parsed_cover_labels: Iterable[str] | None = None,
) -> list[TeacherConflictIR]:
    """Deterministically compare explicit spec requirements against the master.

    Runs regardless of whether AI is configured; never raises. Any node_id it
    emits is one already grounded in ``ir`` (never invented here).
    """
    conflicts: list[TeacherConflictIR] = []
    if not spec_text:
        return conflicts

    raw_labels: list[str] = [slot.label for slot in ir.cover_slots]
    if parsed_cover_labels:
        raw_labels.extend(parsed_cover_labels)
    raw_labels.extend(_bundle_cover_labels(bundle))
    seen_compact: set[str] = set()
    cover_labels: list[str] = []
    compact_labels: list[str] = []
    for raw in raw_labels:
        compact = _compact(raw).rstrip("：:")
        if not compact or compact in seen_compact:
            continue
        seen_compact.add(compact)
        cover_labels.append(compact)
        compact_labels.append(compact)

    cover_snippets = _cover_spec_snippets(spec_text)
    for field in _COVER_FIELD_KEYWORDS:
        evidence = ""
        for snippet in cover_snippets:
            found = _find_evidence(snippet, field)
            if found:
                evidence = found
                break
        compact_field = _compact(field)
        if not evidence or any(compact_field in label for label in compact_labels):
            continue
        conflicts.append(TeacherConflictIR(
            code=f"cover_field_missing:{field}",
            title=f"封面缺少「{field}」字段",
            description=f"规范文档要求封面包含「{field}」，但母版封面未检测到对应字段。",
            suggested_resolution="在母版封面补充该字段，或在确认环节手动添加对应填写项。",
            spec_evidence=evidence,
            master_evidence=("母版封面现有字段：" + "、".join(cover_labels)) if cover_labels else "母版封面未检测到任何可填写字段",
        ))

    digit_hint = _DIGIT_FONT_HINT_RE.search(spec_text)
    if digit_hint:
        spec_font = _spec_font_name(spec_text)
        rule = ir.object_policies.digit_latin_font_rule
        if not rule.enabled or (spec_font and rule.target_font and spec_font != rule.target_font):
            conflicts.append(TeacherConflictIR(
                code="digit_latin_font_mismatch",
                title="数字/字母字体要求与母版不一致",
                description="规范文档要求数字和西文字母使用特定字体，但母版检测结果与之不一致。",
                node_ids=[rule.evidence_node_id] if rule.evidence_node_id else [],
                suggested_resolution="确认以规范文档要求的字体为准，或保留母版现有设置。",
                spec_evidence=digit_hint.group(0),
                master_evidence=(f"母版检测到字体：{rule.target_font}" if rule.enabled and rule.target_font else "母版未检测到数字/字母字体要求"),
            ))

    if "三线表" in spec_text:
        policy = ir.object_policies.table_border_policy
        if policy != "three_line":
            conflicts.append(TeacherConflictIR(
                code="table_border_style_mismatch",
                title="表格边框样式与母版不一致",
                description="规范文档要求使用三线表，但母版表格边框样式检测结果不是三线表。",
                suggested_resolution="按规范要求统一表格边框为三线表，或保留母版现有样式。",
                spec_evidence=_find_evidence(spec_text, "三线表"),
                master_evidence=f"母版检测到的表格边框样式：{policy}",
            ))

    caption_match = _CAPTION_NUMBERING_RE.search(spec_text)
    if caption_match:
        spec_separator = caption_match.group(2)
        master_separator = ir.object_policies.caption_policy.separator
        if master_separator and spec_separator != master_separator:
            conflicts.append(TeacherConflictIR(
                code="caption_numbering_pattern_mismatch",
                title="图表编号格式与母版不一致",
                description="规范文档中的图表编号分隔符与母版示例检测结果不一致。",
                suggested_resolution="确认以规范文档的编号格式为准，或保留母版现有格式。",
                spec_evidence=caption_match.group(0),
                master_evidence=f"母版图表编号分隔符：{master_separator!r}",
            ))

    configured_checkers = {rule.checker for rule in ir.content_rules}
    for pattern, checker, title in (
        (_WORD_COUNT_RE, "section.word_count", "正文字数要求"),
        (_REFERENCE_COUNT_RE, "references.count", "参考文献数量要求"),
        (_ABSTRACT_LENGTH_RE, "abstract.word_count", "摘要字数要求"),
    ):
        match = pattern.search(spec_text)
        if not match or checker in configured_checkers:
            continue
        conflicts.append(TeacherConflictIR(
            code=f"numeric_requirement_unconfigured:{checker}",
            title=f"{title}未在母版中配置",
            description=f"规范文档提出了明确的数量要求，但母版编译结果未包含对应的检查规则（{checker}）。",
            suggested_resolution="在确认环节手动添加对应的内容规则，或交由人工检查确认。",
            spec_evidence=match.group(0),
            master_evidence="母版编译结果未配置对应规则",
        ))

    return conflicts


def merge_teacher_conflicts(
    llm_conflicts: list[TeacherConflictIR],
    deterministic_conflicts: list[TeacherConflictIR],
) -> list[TeacherConflictIR]:
    """Merge LLM-identified conflicts with deterministic ones, dedup by code."""
    merged: dict[str, TeacherConflictIR] = {}
    for conflict in llm_conflicts:
        merged[conflict.code] = conflict
    for conflict in deterministic_conflicts:
        merged.setdefault(conflict.code, conflict)
    return list(merged.values())
