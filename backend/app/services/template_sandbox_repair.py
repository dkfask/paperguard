"""Phase P2-1: Multi-scenario template sandbox, bounded IRPatch auto-repair,
optional bounded page-visual assist hook, and PII-free capability gap extractor.

All LLM operations stay strictly at template import/design time, never during
student export or ``output_check`` gating. Every deterministic sandbox, repair,
and gap-extraction path runs cleanly with AI disabled, zero API keys, and zero
outbound network calls (AGENTS.md §7).
"""
from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import re
import struct
import tempfile
import threading
import uuid
import zipfile
import zlib
from collections import Counter
from pathlib import Path
from typing import Annotated, Any, Callable, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.project import ImageBlock, ParagraphBlock, ProjectSection, TableBlock, WritingProject
from app.models.template import PaperTemplate, SectionType
from app.services import caption_numbering, sample_placeholders
from app.services.docx_output_check import inspect_docx_output
from app.services.master_docx_renderer import render_master_docx
from app.services.office_layout import RECEIPT_PART
from app.services.source_template_profile import (
    ConfirmWritingProfile,
    ProfileError,
    compile_profile,
    flatten,
    verify_profile,
)
from app.services.template_fact_bundle import FactNode, TemplateFactBundle, build_template_fact_bundle
from app.services.template_llm_compiler import (
    CoverSlotIR,
    InstructionRemovalIR,
    SamplePlaceholderRemovalIR,
    TemplateSemanticIR,
    UnsupportedGapIR,
    validate_ir_grounding,
)

MAX_REPAIR_ROUNDS = 2
MAX_PATCH_OPS = 12
MAX_VISUAL_PAGES = 3

_FIELD_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,47}$")
_GAP_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
_FORBIDDEN_TEXT_RE = re.compile(
    r"(?:<\s*/?\s*[a-zA-Z!?]|\bxpath\b|\bjavascript:|ancestor::|descendant::|local-name\s*\(|"
    r"following-sibling::|preceding-sibling::|//w:|//m:|//a:)",
    re.IGNORECASE,
)

# Exact rules in master_docx_check.py that require a signed Word/LibreOffice
# layout receipt to pass. Separated into layout_notices ONLY when no
# layout_refresh_fn was supplied; genuine OOXML/semantic checks stay strict.
_LAYOUT_RECEIPT_RULES = frozenset({
    "master.layout_receipt",
    "master.cover_pagination",
    "master.toc_preserve_measured_cache",
    "master.toc_rows_complete",
    "master.toc_row",
    "master.toc_page_reference",
    "master.heading_pagination",
    "master.figure_pagination",
    "master.table_caption_pagination",
    "master.table_row_pagination",
})

_UPLOAD_ENV_LOCK = threading.RLock()

_CATEGORY_BY_RULE_PREFIX: tuple[tuple[str, str], ...] = (
    ("master.semantic_instructions", "structure"),
    ("master.sample_placeholders", "object"),
    ("master.cover_", "cover"),
    ("master.field_", "cover"),
    ("master.semantic_cover", "cover"),
    ("master.toc_", "toc"),
    ("master.table_", "table"),
    ("master.figure_caption", "caption"),
    ("master.figure_pagination", "pagination"),
    ("master.image_", "object"),
    ("master.reference_", "reference"),
    ("master.heading_pagination", "pagination"),
    ("master.layout_receipt", "layout"),
    ("master.body_page_", "layout"),
    ("master.declaration_", "structure"),
    ("master.project_sections", "structure"),
)

# PII-free static remediation hints keyed by normalized gap_code.
_STATIC_GAP_CATALOG: dict[str, tuple[str, str, str]] = {
    # gap_code: (category, default_severity, generic_remediation_hint)
    "source_equation_omml": (
        "object", "blocker",
        "Master contains OMML equation objects; confirm sample placeholders for removal or keep manual Word review.",
    ),
    "source_chart_not_mapped": (
        "object", "blocker",
        "Master contains native chart objects; confirm sample placeholders for removal or replace with static images.",
    ),
    "source_smartart_unsupported": (
        "object", "warning",
        "Master contains SmartArt diagrams; verify rendering and conversion limits in Word/WPS.",
    ),
    "source_table_not_mapped": (
        "table", "warning",
        "Master contains raw tables; verify cell border and column-width preservation after export.",
    ),
    "cover_table": (
        "cover", "warning",
        "Cover uses a table layout; verify all cover fields map to distinct target cells without label collisions.",
    ),
    "compound_cover_field": (
        "cover", "warning",
        "Cover paragraph contains multiple inline fields; split into distinct cells or paragraphs for reliable filling.",
    ),
    "unmapped_header": (
        "layout", "warning",
        "Master contains header content/objects that are preserved verbatim and require Word/WPS visual verification.",
    ),
    "unmapped_footer": (
        "layout", "warning",
        "Master contains complex footer content beyond a simple PAGE field; verify pagination in Word/WPS.",
    ),
    "source_section_layouts": (
        "pagination", "warning",
        "Master contains multiple section breaks; verify section-level headers, footers, and page numbering.",
    ),
    "heterogeneous_body_sections": (
        "pagination", "warning",
        "Body spans heterogeneous Word sections; use fixed chapter mode or unify body section properties.",
    ),
    "broken_toc_bookmarks": (
        "toc", "blocker",
        "TOC bookmarks or field anchors are incomplete; rebuild the Word TOC field before re-importing.",
    ),
    "toc_field_missing": (
        "toc", "info",
        "No Word TOC field detected; add a native TOC field if automatic table-of-contents refresh is required.",
    ),
    "unsupported_table_borders": (
        "table", "warning",
        "Body table borders use mixed or unsupported styles; normalize to uniform or three-line borders.",
    ),
    "complex_footer_fields": (
        "layout", "warning",
        "Footer contains non-PAGE fields; verify rendered values inside Word/LibreOffice.",
    ),
    "source_inventory_incomplete": (
        "object", "blocker",
        "Package inventory detected unmapped fields or structures; clean unsupported OOXML parts and re-import.",
    ),
    "source_inventory_unreadable": (
        "object", "blocker",
        "Package structure could not be fully inventoried; re-save the master DOCX in Word/WPS.",
    ),
    "source_profile_invalid": (
        "structure", "blocker",
        "Compiled master profile does not match current source checksum; re-compile and re-verify the template.",
    ),
    "instruction_leak_residual": (
        "structure", "blocker",
        "Residual template instruction text detected after rendering; mark the instruction nodes for removal.",
    ),
    "cover_slot_collision": (
        "cover", "blocker",
        "A semantic cover slot overlaps a rule-owned field or hides its label; remove the conflicting slot.",
    ),
    "dynamic_chapter_incompatible": (
        "structure", "blocker",
        "Dynamic chapter archetype editing failed verification; downgrade chapter_policy mode to fixed.",
    ),
    "caption_policy_mismatch": (
        "caption", "warning",
        "Rendered caption numbering does not match the master policy; select a whitelisted caption pattern.",
    ),
    "reference_layout_failure": (
        "reference", "blocker",
        "Reference entry formatting or boundary checks failed; verify hanging indent and paragraph separation.",
    ),
    "sandbox_compile_failure": (
        "structure", "blocker",
        "Template profile compilation failed during sandbox verification; inspect structural anchor mappings.",
    ),
    "sandbox_render_failure": (
        "structure", "blocker",
        "Synthetic project rendering failed; inspect heading anchors, cover fields, or chapter archetype bindings.",
    ),
    "sandbox_check_failure": (
        "other", "blocker",
        "One or more deterministic output checks failed in sandbox verification; review failing rule codes.",
    ),
    "unconfirmed_sample_placeholder": (
        "object", "blocker",
        "Sample placeholder objects require explicit teacher confirmation before stripping.",
    ),
    "dual_source_conflict": (
        "other", "warning",
        "Specification document conflicts with the master DOCX; resolve the conflict during teacher confirmation.",
    ),
    "layout_runner_unavailable": (
        "layout", "info",
        "Visual pagination and TOC refresh were skipped because no server layout runner was attached.",
    ),
}

_RULE_TO_GAP_CODE: tuple[tuple[str, str], ...] = (
    ("master.semantic_instructions_stripped", "instruction_leak_residual"),
    ("master.sample_placeholders_stripped", "unconfirmed_sample_placeholder"),
    ("master.field_label_visibility", "cover_slot_collision"),
    ("master.semantic_cover_slot_filled", "cover_slot_collision"),
    ("master.figure_caption", "caption_policy_mismatch"),
    ("master.table_caption", "caption_policy_mismatch"),
    ("master.reference_", "reference_layout_failure"),
    ("master.table_", "unsupported_table_borders"),
    ("master.toc_", "broken_toc_bookmarks"),
    ("master.layout_receipt", "layout_runner_unavailable"),
)

_ALLOWED_CATEGORIES = frozenset({
    "structure", "toc", "table", "pagination", "object", "cover", "caption", "reference", "layout", "other",
})


def _check_safe_text(value: str, *, field_name: str = "value") -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    if _FORBIDDEN_TEXT_RE.search(value):
        raise ValueError(f"{field_name} contains forbidden raw XML, XPath, or script pattern")
    return value


def _check_category(rule_code: str) -> str:
    for prefix, category in _CATEGORY_BY_RULE_PREFIX:
        if rule_code.startswith(prefix):
            return category
    return "other"


def _make_synthetic_png(width: int = 64, height: int = 48, rgb: tuple[int, int, int] = (46, 114, 196)) -> bytes:
    """Create a valid RGB PNG purely in memory using stdlib struct + zlib."""
    r, g, b = (int(c) & 0xFF for c in rgb)
    raw_row = b"\x00" + bytes((r, g, b)) * width
    raw = raw_row * height

    def chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


# ---------------------------------------------------------------------------
# 2.1 Models: Sandbox Trials, Strict IRPatch, Visual Assist, Gap Radar
# ---------------------------------------------------------------------------

class SandboxCheckFailure(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str
    object: str = ""
    message: str
    severity: Literal["blocker", "warning", "info"] = "blocker"
    category: Literal[
        "structure", "toc", "table", "pagination", "object",
        "cover", "caption", "reference", "layout", "other",
    ] = "other"
    expected: Any = None
    actual: Any = None


class ScenarioTrialResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scenario: Literal["normal", "stress", "dynamic_edit"]
    status: Literal["pass", "fail", "error"]
    check_count: int = 0
    passed_count: int = 0
    failed_count: int = 0
    blocking_failures: list[SandboxCheckFailure] = Field(default_factory=list)
    layout_notices: list[SandboxCheckFailure] = Field(default_factory=list)
    layout_verification: Literal["verified", "failed", "skipped_no_runner"] = "skipped_no_runner"
    output_sha256: str = ""
    layout_receipt_summary: dict[str, Any] | None = None
    error: str | None = None


class _BaseSafeOp(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AddInstructionRemovalOp(_BaseSafeOp):
    op: Literal["add_instruction_removal"]
    node_id: str = Field(min_length=1, max_length=128)
    kind: Literal["example_body", "filling_hint", "callout_box", "comment"] = "filling_hint"
    reason: str = Field(min_length=1, max_length=300)

    @field_validator("node_id", "reason")
    @classmethod
    def _safe(cls, v: str, info) -> str:
        return _check_safe_text(v, field_name=info.field_name)


class RemoveInstructionRemovalOp(_BaseSafeOp):
    op: Literal["remove_instruction_removal"]
    node_id: str = Field(min_length=1, max_length=128)
    reason: str = Field(min_length=1, max_length=300)

    @field_validator("node_id", "reason")
    @classmethod
    def _safe(cls, v: str, info) -> str:
        return _check_safe_text(v, field_name=info.field_name)


class AddCoverSlotOp(_BaseSafeOp):
    op: Literal["add_cover_slot"]
    node_id: str = Field(min_length=1, max_length=128)
    field_key: str = Field(pattern=_FIELD_KEY_RE.pattern)
    label: str = Field(default="", max_length=64)
    fill_mode: Literal["cell_replace", "after_colon", "underline_replace", "inline_split"] = "cell_replace"
    required: bool = True
    reason: str = Field(min_length=1, max_length=300)

    @field_validator("node_id", "label", "reason")
    @classmethod
    def _safe(cls, v: str, info) -> str:
        return _check_safe_text(v, field_name=info.field_name)


class RemoveCoverSlotOp(_BaseSafeOp):
    op: Literal["remove_cover_slot"]
    field_key: str = Field(pattern=_FIELD_KEY_RE.pattern)
    node_id: str | None = Field(default=None, max_length=128)
    reason: str = Field(min_length=1, max_length=300)

    @field_validator("reason")
    @classmethod
    def _safe_reason(cls, v: str) -> str:
        return _check_safe_text(v, field_name="reason")

    @field_validator("node_id")
    @classmethod
    def _safe_node(cls, v: str | None) -> str | None:
        return _check_safe_text(v, field_name="node_id") if v is not None else None


class ConfirmSamplePlaceholderOp(_BaseSafeOp):
    op: Literal["confirm_sample_placeholder"]
    node_id: str = Field(min_length=1, max_length=128)
    reason: str = Field(min_length=1, max_length=300)

    @field_validator("node_id", "reason")
    @classmethod
    def _safe(cls, v: str, info) -> str:
        return _check_safe_text(v, field_name=info.field_name)


class UnconfirmSamplePlaceholderOp(_BaseSafeOp):
    op: Literal["unconfirm_sample_placeholder"]
    node_id: str = Field(min_length=1, max_length=128)
    reason: str = Field(min_length=1, max_length=300)

    @field_validator("node_id", "reason")
    @classmethod
    def _safe(cls, v: str, info) -> str:
        return _check_safe_text(v, field_name=info.field_name)


class SetChapterPolicyModeOp(_BaseSafeOp):
    op: Literal["set_chapter_policy_mode"]
    mode: Literal["fixed", "dynamic_archetype"]
    reason: str = Field(min_length=1, max_length=300)

    @field_validator("reason")
    @classmethod
    def _safe(cls, v: str) -> str:
        return _check_safe_text(v, field_name="reason")


class SetCaptionPolicyOp(_BaseSafeOp):
    op: Literal["set_caption_policy"]
    figure_pattern: str | None = Field(default=None, max_length=64)
    table_pattern: str | None = Field(default=None, max_length=64)
    separator: str | None = Field(default=None, max_length=32)
    reason: str = Field(min_length=1, max_length=300)

    @field_validator("reason")
    @classmethod
    def _safe_reason(cls, v: str) -> str:
        return _check_safe_text(v, field_name="reason")

    @field_validator("figure_pattern", "table_pattern", "separator")
    @classmethod
    def _safe_opt(cls, v: str | None, info) -> str | None:
        return _check_safe_text(v, field_name=info.field_name) if v is not None else None


class RecordUnsupportedGapOp(_BaseSafeOp):
    op: Literal["record_unsupported_gap"]
    gap_code: str = Field(pattern=_GAP_CODE_RE.pattern)
    severity: Literal["blocker", "warning", "info"]
    node_ids: list[str] = Field(default_factory=list, max_length=20)
    summary: str = Field(min_length=1, max_length=300)
    remediation: str = Field(min_length=1, max_length=300)

    @field_validator("summary", "remediation")
    @classmethod
    def _safe(cls, v: str, info) -> str:
        return _check_safe_text(v, field_name=info.field_name)

    @field_validator("node_ids")
    @classmethod
    def _safe_ids(cls, values: list[str]) -> list[str]:
        return [_check_safe_text(v, field_name="node_ids") for v in values]


IRPatchOp = Annotated[
    Union[
        AddInstructionRemovalOp,
        RemoveInstructionRemovalOp,
        AddCoverSlotOp,
        RemoveCoverSlotOp,
        ConfirmSamplePlaceholderOp,
        UnconfirmSamplePlaceholderOp,
        SetChapterPolicyModeOp,
        SetCaptionPolicyOp,
        RecordUnsupportedGapOp,
    ],
    Field(discriminator="op"),
]


class IRPatchProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ops: list[IRPatchOp] = Field(default_factory=list, max_length=MAX_PATCH_OPS)
    source: Literal["deterministic", "llm"]
    rationale: str = Field(default="", max_length=600)

    @field_validator("rationale")
    @classmethod
    def _safe_rationale(cls, v: str) -> str:
        return _check_safe_text(v, field_name="rationale")


class RejectedPatchOp(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op_index: int
    op: str
    reason: str
    payload: dict[str, Any] = Field(default_factory=dict)


class PatchValidationResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    accepted_ops: list[IRPatchOp] = Field(default_factory=list)
    rejected_ops: list[RejectedPatchOp] = Field(default_factory=list)
    recommended_sample_placeholder_ids: list[str] = Field(default_factory=list)
    requires_teacher_confirmation: bool = False


class RepairRoundAudit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    round_index: int
    source: Literal["deterministic", "llm", "combined"]
    proposed_count: int
    accepted_ops: list[dict[str, Any]] = Field(default_factory=list)
    rejected_ops: list[RejectedPatchOp] = Field(default_factory=list)
    before_blocking_count: int
    after_blocking_count: int
    before_codes: list[str] = Field(default_factory=list)
    after_codes: list[str] = Field(default_factory=list)
    resolved_codes: list[str] = Field(default_factory=list)
    new_codes: list[str] = Field(default_factory=list)
    status: Literal["applied", "reverted", "no_ops"]
    revert_reason: str = ""


class PageVisualHint(BaseModel):
    model_config = ConfigDict(extra="forbid")

    page_index: int = Field(ge=1)
    category: Literal[
        "cover_overflow", "header_footer_overlap", "table_clipping",
        "caption_alignment", "page_break_anomaly", "other",
    ]
    severity: Literal["blocker", "warning", "info"]
    summary: str = Field(min_length=1, max_length=300)


class PageVisualAssistResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool
    status: Literal["disabled", "unavailable_no_renderer", "unavailable_no_vision", "ok", "error"]
    pages_inspected: int = 0
    hints: list[PageVisualHint] = Field(default_factory=list)
    note: str = ""


class GapRadarEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    gap_code: str = Field(pattern=_GAP_CODE_RE.pattern)
    category: Literal[
        "structure", "toc", "table", "pagination", "object",
        "cover", "caption", "reference", "layout", "other",
    ]
    severity: Literal["blocker", "warning", "info"]
    occurrences: int = Field(ge=1)
    remediation_hint: str
    source: Literal["fact_bundle", "admission", "dual_source", "sandbox", "repair"]


class SandboxRepairReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repair_status: Literal["clean_initial", "repaired", "partial_repair", "unrepaired"]
    rounds_executed: int
    max_rounds: int
    initial_scenarios: list[ScenarioTrialResult] = Field(default_factory=list)
    final_scenarios: list[ScenarioTrialResult] = Field(default_factory=list)
    initial_blocking_count: int = 0
    final_blocking_count: int = 0
    rounds: list[RepairRoundAudit] = Field(default_factory=list)
    recommended_sample_placeholder_ids: list[str] = Field(default_factory=list)
    requires_teacher_confirmation: bool = False
    visual_assist: PageVisualAssistResult
    gaps: list[GapRadarEntry] = Field(default_factory=list)
    final_ir: TemplateSemanticIR
    final_template: PaperTemplate | None = None
    final_compile_error: str | None = None
    layout_verification: Literal["verified", "failed", "skipped_no_runner"] = "skipped_no_runner"


# ---------------------------------------------------------------------------
# 2.2 Scenario Synthesis & Runner
# ---------------------------------------------------------------------------

def _reference_entries(count: int) -> list[str]:
    samples = [
        "张三, 李四. 基于深度学习的文档版式分析研究[J]. 计算机学报, 2024, 47(2): 312-328.",
        "Smith J, Doe A. Automated document layout verification in higher education[J]. IEEE Access, 2023, 11: 10240-10255.",
        "王五. 毕业设计论文格式规范与质量控制[D]. 北京: 清华大学, 2022.",
        "Brown T, Green L. Structured template compilation for scholarly manuscripts[C]//Proc. ACM DocEng, 2023: 45-54.",
        "赵六, 钱七. 面向语义结构的多模态文档校验方法[J]. 软件学报, 2024, 35(4): 1502-1519.",
        "Chen Y, Liu H. Preserving typographic fidelity during OOXML synthesis[J]. Software: Practice and Experience, 2022, 52(8): 1891-1910.",
        "孙八. 学术论文参考文献自动编号与对齐算法研究[M]. 上海: 上海交通大学出版社, 2021: 88-115.",
        "Johnson M, Patel R. Deterministic validation gates for document pipelines[J]. Journal of Systems and Software, 2024, 208: 111890.",
        "周九, 吴十. 高校毕业设计过程化管理系统设计与实现[J]. 现代教育技术, 2023, 33(6): 96-104.",
        "Lee K, Park S. Reproducible formatting checks for thesis submissions[J]. Digital Scholarship in the Humanities, 2024, 39(1): 122-137.",
    ]
    if count <= len(samples):
        return samples[:count]
    return [f"{samples[i % len(samples)]}" for i in range(count)]


def _build_synthetic_meta(template: PaperTemplate, profile: dict[str, Any]) -> dict[str, str]:
    meta: dict[str, str] = {}
    for field in template.meta_fields:
        meta[field.key] = f"试填{field.label or field.key}"
    for field in profile.get("fields", []):
        key = field.get("key")
        if key and key not in meta:
            meta[key] = f"试填{key}"
    for slot in profile.get("semantic_cover_slots", []):
        key = slot.get("field_key")
        if key and key not in meta:
            meta[key] = f"试填{slot.get('label') or key}"
    return meta


def _build_sandbox_table(block_id: str, caption: str) -> ParagraphBlock:
    return ParagraphBlock(
        id=block_id,
        type="table",
        table=TableBlock(
            rows=3,
            cols=3,
            cells=[
                ["指标", "基线方案", "验证方案"],
                ["准确率", "92.5%", "98.1%"],
                ["耗时", "4.2 s", "1.6 s"],
            ],
            caption=caption,
        ),
    )


def _new_h2_title(headings: list[dict[str, Any]]) -> str:
    h2_titles = [h.get("title", "") for h in headings if h.get("kind") == "heading2"]
    for title in h2_titles:
        if re.match(r"^\s*\d+\.\d+", title):
            return "1.3 沙盒新增测试小节"
    return "沙盒新增测试小节"


def build_sandbox_project(
    scenario: Literal["normal", "stress", "dynamic_edit"],
    template: PaperTemplate,
    profile: dict[str, Any],
    *,
    project_id: str | None = None,
    image_url: str | None = None,
) -> WritingProject:
    """Build a deterministic synthetic ``WritingProject`` for a trial scenario."""
    pid = project_id or f"pg-sandbox-{scenario}-{uuid.uuid4().hex[:10]}"
    meta = _build_synthetic_meta(template, profile)
    nodes = [n for n in flatten(template.sections) if n.type.value not in {"cover", "toc"}]
    headings = profile.get("headings") or []

    sections: list[ProjectSection] = []
    first_h1_key = next((n.key for n in nodes if n.type == SectionType.HEADING1), None)
    first_body_key = first_h1_key or next(
        (n.key for n in nodes if n.type not in {SectionType.DECLARATION, SectionType.REFERENCES, SectionType.KEYWORDS, SectionType.ENGLISH_KEYWORDS}),
        None,
    )

    for node in nodes:
        kind = node.type
        if kind == SectionType.DECLARATION:
            # Always match fresh POST /api/projects: leave declaration empty.
            sections.append(ProjectSection(key=node.key, type=kind, title=node.title, paragraphs=[]))
            continue
        if kind == SectionType.KEYWORDS:
            sections.append(ProjectSection(
                key=node.key, type=kind, title=node.title,
                paragraphs=[ParagraphBlock(id=f"{node.key}-kw", text="论文排版；模板沙盒；自动校验")],
            ))
            continue
        if kind == SectionType.ENGLISH_KEYWORDS:
            sections.append(ProjectSection(
                key=node.key, type=kind, title=node.title,
                paragraphs=[ParagraphBlock(id=f"{node.key}-ekw", text="Thesis Formatting; Template Sandbox; Validation")],
            ))
            continue
        if kind == SectionType.REFERENCES:
            ref_count = 10 if scenario == "stress" else 3
            ref_blocks = [
                ParagraphBlock(id=f"{node.key}-ref-{idx}", text=text, reference_number=idx)
                for idx, text in enumerate(_reference_entries(ref_count), start=1)
            ]
            sections.append(ProjectSection(key=node.key, type=kind, title=node.title, paragraphs=ref_blocks))
            continue
        if kind == SectionType.ABSTRACT:
            sections.append(ProjectSection(
                key=node.key, type=kind, title=node.title,
                paragraphs=[ParagraphBlock(
                    id=f"{node.key}-abs",
                    text="本文设计并验证了一套多场景模板沙盒校验流程，用于评估论文母版在不同正文规模与结构变更下的排版保真度。",
                )],
            ))
            continue
        if kind == SectionType.ENGLISH_ABSTRACT:
            sections.append(ProjectSection(
                key=node.key, type=kind, title=node.title,
                paragraphs=[ParagraphBlock(
                    id=f"{node.key}-eabs",
                    text="This paper presents a deterministic multi-scenario template sandbox that validates Word master fidelity under normal, stress, and dynamic editing workloads.",
                )],
            ))
            continue
        if kind == SectionType.ACKNOWLEDGEMENT:
            sections.append(ProjectSection(
                key=node.key, type=kind, title=node.title,
                paragraphs=[ParagraphBlock(id=f"{node.key}-ack", text="感谢指导教师和评审专家对本文模板验证工作的支持与建议。")],
            ))
            continue

        if scenario == "stress" and node.key == first_body_key:
            long_prose = "长段落压力测试内容 123 用于验证正文扩展、分页保持及母版保护。" * 24
            paragraphs = [
                ParagraphBlock(id=f"{node.key}-s1", text=long_prose),
                ParagraphBlock(id=f"{node.key}-s2", text="第二段压力测试内容用于检验多段连续正文和中西文混排 English text 456。"),
                _build_sandbox_table(f"{node.key}-tbl-1", "沙盒压力测试结果对比"),
            ]
            if image_url:
                paragraphs.append(ParagraphBlock(
                    id=f"{node.key}-img-1",
                    type="image",
                    image=ImageBlock(url=image_url, caption="沙盒测试系统架构图", width_cm=6.0, height_cm=4.5),
                ))
        elif scenario == "stress":
            paragraphs = [
                ParagraphBlock(id=f"{node.key}-p1", text="压力测试章节正文 2026，验证段落样式与母版边界一致性。"),
                ParagraphBlock(id=f"{node.key}-p2", text="补充说明段落用于检查行距、首行缩进和字体回退表现。"),
            ]
        else:
            paragraphs = [
                ParagraphBlock(id=f"{node.key}-p1", text="正文试填 123。Template sandbox validation 456。"),
            ]
        sections.append(ProjectSection(key=node.key, type=kind, title=node.title, paragraphs=paragraphs))

    if scenario == "dynamic_edit":
        chapter_policy = profile.get("chapter_policy") or {}
        archetypes = chapter_policy.get("archetypes") or {}
        if first_h1_key:
            h1_index = next((i for i, s in enumerate(sections) if s.key == first_h1_key), None)
            if h1_index is not None:
                original_title = sections[h1_index].title
                if re.match(r"^\s*第\s*\d+\s*章\s*", original_title):
                    prefix = re.match(r"^\s*第\s*\d+\s*章\s*", original_title).group(0)
                    sections[h1_index].title = f"{prefix}沙盒重命名绪论"
                elif re.match(r"^\s*\d+\s+", original_title):
                    prefix = re.match(r"^\s*\d+\s+", original_title).group(0)
                    sections[h1_index].title = f"{prefix}沙盒重命名绪论"
                else:
                    sections[h1_index].title = f"{original_title}（沙盒修订）"
                if "heading2" in archetypes:
                    insert_at = h1_index + 1
                    while insert_at < len(sections) and sections[insert_at].type in {SectionType.HEADING2, SectionType.HEADING3}:
                        insert_at += 1
                    new_key = f"sandbox-dyn-h2-{uuid.uuid4().hex[:6]}"
                    sections.insert(insert_at, ProjectSection(
                        key=new_key,
                        type=SectionType.HEADING2,
                        title=_new_h2_title(headings),
                        paragraphs=[
                            ParagraphBlock(id=f"{new_key}-p1", text="动态新增二级小节正文，用于验证标题原型克隆与编号一致性。"),
                            _build_sandbox_table(f"{new_key}-tbl-1", "动态小节验证数据表"),
                        ],
                    ))

    return WritingProject(id=pid, template_id=template.id, meta=meta, sections=sections)


def _new_parts_only_missing_receipt(output_bytes: bytes, source_bytes: bytes, profile: dict[str, Any]) -> bool:
    """Return True only when ``master.new_parts`` failed solely because no layout receipt exists."""
    if not profile.get("toc_active"):
        return False
    try:
        from app.services.page_number_policy import PART
        page_policy = profile.get("body_page_number_policy")
        with zipfile.ZipFile(io.BytesIO(source_bytes)) as src, zipfile.ZipFile(io.BytesIO(output_bytes)) as out:
            source_names = set(src.namelist())
            output_names = set(out.namelist())
        if RECEIPT_PART in output_names:
            return False
        added_parts = output_names - source_names
        def _is_media_ok(name: str) -> bool:
            stem = Path(name).stem
            return name.startswith("word/media/") and (stem.startswith("pg-") or stem.startswith("image"))
        for part in added_parts:
            if part == RECEIPT_PART or (page_policy and part == PART):
                continue
            if _is_media_ok(part):
                continue
            if part.startswith("word/diagrams/"):
                continue
            return False
        return (PART in added_parts) if page_policy else (PART not in added_parts)
    except Exception:
        return False


def _fixed_body_only_pending_toc_refresh(
    output_bytes: bytes,
    source_bytes: bytes,
    profile: dict[str, Any],
    project: WritingProject | None = None,
) -> bool:
    """Return True ONLY when ``master.fixed_body_and_sections`` differs from
    the expected protected hash strictly because offline rendering kept
    ``pg-toc:placeholder`` and raw TOC field controls without LibreOffice."""
    if not profile.get("toc_active"):
        return False
    try:
        from app.core.extract.xml_utils import NS, load_part, qn
        from app.services.office_layout import _remove_toc_field_controls
        from app.services.source_template_profile import (
            commentless_source,
            digest,
            freeze_protected_structure,
            resolve_effective_headings,
        )

        expected_sha = profile.get("protected_document_sha256")
        if project is not None:
            effective_headings, structure_edited = resolve_effective_headings(profile, project)
            if structure_edited:
                clean_src = commentless_source(source_bytes)
                with zipfile.ZipFile(io.BytesIO(clean_src)) as orig_zf:
                    source_root = load_part(orig_zf, "word/document.xml")
                    expected_sha = freeze_protected_structure(
                        source_root,
                        copy.deepcopy(profile),
                        effective_headings=effective_headings,
                        structure_edited=True,
                        source_archive=orig_zf,
                    )
        if not expected_sha:
            return False

        with zipfile.ZipFile(io.BytesIO(output_bytes)) as out_zf:
            root = load_part(out_zf, "word/document.xml")
        if root is None:
            return False
        from app.services.master_layout_anchors import block_bookmark_name, block_requires_layout_bookmark
        expected_block_names = {
            block_bookmark_name(block.id, role).casefold()
            for section in (project.sections if project is not None else [])
            for block in section.paragraphs
            if block_requires_layout_bookmark(block)
            for role in ("start", "end", "caption")
        }
        generated_bm_ids = {
            marker.get(qn("w:id"))
            for marker in root.xpath(".//w:bookmarkStart", namespaces=NS)
            if marker.get(qn("w:name"), "").casefold() in expected_block_names
            and (marker.get(qn("w:id")) or "").isdigit()
        }
        for marker in root.xpath(".//w:bookmarkStart | .//w:bookmarkEnd", namespaces=NS):
            if marker.get(qn("w:id")) in generated_bm_ids:
                parent = marker.getparent()
                if parent is not None:
                    parent.remove(marker)
        for content in root.xpath(
            ".//w:sdt[starts-with(w:sdtPr/w:tag/@w:val,'pg-region:') "
            "or starts-with(w:sdtPr/w:tag/@w:val,'pg-field:') "
            "or starts-with(w:sdtPr/w:tag/@w:val,'pg-semantic-field:')]/w:sdtContent",
            namespaces=NS,
        ):
            for child_el in list(content):
                content.remove(child_el)
        _remove_toc_field_controls(root.find(qn("w:body")), profile.get("toc_style_ids", []))
        placeholders = root.xpath(".//w:sdt[w:sdtPr/w:tag/@w:val='pg-toc:placeholder']", namespaces=NS)
        if not placeholders:
            return False
        for ph in placeholders:
            parent = ph.getparent()
            if parent is not None:
                parent.remove(ph)

        def structural(node):
            return [node.tag, sorted(node.attrib.items()), node.text or "", [structural(c) for c in node]]

        return digest(structural(root)) == expected_sha
    except Exception:
        return False


def _classify_report(
    report: dict[str, Any],
    *,
    output_bytes: bytes,
    source_bytes: bytes,
    profile: dict[str, Any],
    project: WritingProject | None = None,
    has_layout_runner: bool,
    layout_verification: Literal["verified", "failed", "skipped_no_runner"],
) -> tuple[list[SandboxCheckFailure], list[SandboxCheckFailure]]:
    blocking: list[SandboxCheckFailure] = []
    layout_notices: list[SandboxCheckFailure] = []
    toc_active = bool(profile.get("toc_active"))
    has_cover_pagination = profile.get("cover_pagination") is not None

    for item in report.get("checks") or []:
        if item.get("status") == "pass":
            continue
        rule = str(item.get("rule") or "unknown")
        obj = str(item.get("object") or "")
        failure = SandboxCheckFailure(
            code=rule,
            object=obj,
            message=f"{rule} failed on {obj or 'document'}",
            severity="blocker",
            category=_check_category(rule),
            expected=item.get("expected"),
            actual=item.get("actual"),
        )
        is_offline_layout_notice = (
            not has_layout_runner
            and layout_verification == "skipped_no_runner"
            and (
                (rule in _LAYOUT_RECEIPT_RULES and (toc_active or has_cover_pagination))
                or (rule == "master.new_parts" and _new_parts_only_missing_receipt(output_bytes, source_bytes, profile))
                or (rule == "master.fixed_body_and_sections" and _fixed_body_only_pending_toc_refresh(output_bytes, source_bytes, profile, project))
            )
        )
        if is_offline_layout_notice:
            failure.severity = "info"
            layout_notices.append(failure)
        else:
            blocking.append(failure)

    for unsupported in report.get("unsupported") or []:
        blocking.append(SandboxCheckFailure(
            code=f"unsupported:{unsupported}",
            message=f"Unsupported construct reported by inspector: {unsupported}",
            severity="blocker",
            category="object",
        ))
    return blocking, layout_notices


def run_scenario_trials(
    template: PaperTemplate,
    source_path: Path,
    *,
    layout_refresh_fn: Callable[[bytes, dict[str, Any], WritingProject], tuple[bytes, dict[str, Any] | None]] | None = None,
) -> list[ScenarioTrialResult]:
    """Run ``normal``, ``stress``, and (when dynamic) ``dynamic_edit`` trials."""
    source_bytes = source_path.read_bytes()
    profile = verify_profile(template, source_bytes)
    scenarios: list[Literal["normal", "stress", "dynamic_edit"]] = ["normal", "stress"]
    if (profile.get("chapter_policy") or {}).get("mode") == "dynamic_archetype":
        scenarios.append("dynamic_edit")

    results: list[ScenarioTrialResult] = []
    with tempfile.TemporaryDirectory(prefix="paperguard-sandbox-") as tmp_dir:
        tmp_root = Path(tmp_dir)
        data_dir = tmp_root / "data"
        uploads_dir = data_dir / "uploads"
        uploads_dir.mkdir(parents=True, exist_ok=True)
        png_bytes = _make_synthetic_png()

        with _UPLOAD_ENV_LOCK:
            had_env = "PAPERGUARD_DATA_DIR" in os.environ
            old_env = os.environ.get("PAPERGUARD_DATA_DIR")
            os.environ["PAPERGUARD_DATA_DIR"] = str(data_dir)
            try:
                for scenario in scenarios:
                    pid = f"pg-sandbox-{scenario}-{uuid.uuid4().hex[:10]}"
                    image_url: str | None = None
                    if scenario == "stress":
                        img_name = f"{pid}-fig.png"
                        (uploads_dir / img_name).write_bytes(png_bytes)
                        image_url = f"/media/uploads/{img_name}"

                    project = build_sandbox_project(
                        scenario, template, profile, project_id=pid, image_url=image_url,
                    )
                    out_path = tmp_root / f"{pid}.docx"
                    try:
                        render_master_docx(
                            project, template, str(out_path), source_path=str(source_path),
                            skip_layout_refresh=True,
                        )
                        rendered_bytes = out_path.read_bytes()
                    except Exception as exc:
                        results.append(ScenarioTrialResult(
                            scenario=scenario,
                            status="error",
                            layout_verification="skipped_no_runner" if layout_refresh_fn is None else "failed",
                            blocking_failures=[SandboxCheckFailure(
                                code="sandbox.render_error",
                                object=scenario,
                                message=str(exc) or type(exc).__name__,
                                severity="blocker",
                                category="structure",
                            )],
                            error=f"{type(exc).__name__}: {exc}",
                        ))
                        continue

                    layout_verification: Literal["verified", "failed", "skipped_no_runner"] = "skipped_no_runner"
                    receipt_summary: dict[str, Any] | None = None
                    if layout_refresh_fn is not None:
                        try:
                            refreshed_bytes, receipt = layout_refresh_fn(rendered_bytes, profile, project)
                            rendered_bytes = refreshed_bytes
                            if receipt is not None:
                                layout_verification = "verified"
                                receipt_summary = {
                                    "version": receipt.get("version"),
                                    "toc_count": len(receipt.get("toc") or []),
                                }
                                if receipt.get("runner_mode"):
                                    receipt_summary["runner_mode"] = receipt["runner_mode"]
                                if receipt.get("pagination_measurement"):
                                    receipt_summary["pagination_measurement"] = receipt["pagination_measurement"]
                            else:
                                layout_verification = "failed"
                        except Exception as exc:
                            layout_verification = "failed"
                            results.append(ScenarioTrialResult(
                                scenario=scenario,
                                status="error",
                                layout_verification="failed",
                                output_sha256=hashlib.sha256(rendered_bytes).hexdigest(),
                                blocking_failures=[SandboxCheckFailure(
                                    code="sandbox.layout_runner_error",
                                    object=scenario,
                                    message=str(exc) or type(exc).__name__,
                                    severity="blocker",
                                    category="layout",
                                )],
                                error=f"{type(exc).__name__}: {exc}",
                            ))
                            continue

                    report = inspect_docx_output(
                        rendered_bytes, project, template, source_template_bytes=source_bytes,
                    )
                    blocking, layout_notices = _classify_report(
                        report,
                        output_bytes=rendered_bytes,
                        source_bytes=source_bytes,
                        profile=profile,
                        project=project,
                        has_layout_runner=layout_refresh_fn is not None,
                        layout_verification=layout_verification,
                    )
                    checks = report.get("checks") or []
                    passed_count = sum(1 for c in checks if c.get("status") == "pass")
                    failed_count = len(checks) - passed_count
                    results.append(ScenarioTrialResult(
                        scenario=scenario,
                        status="pass" if not blocking else "fail",
                        check_count=len(checks),
                        passed_count=passed_count,
                        failed_count=failed_count,
                        blocking_failures=blocking,
                        layout_notices=layout_notices,
                        layout_verification=layout_verification,
                        output_sha256=hashlib.sha256(rendered_bytes).hexdigest(),
                        layout_receipt_summary=receipt_summary,
                    ))
            finally:
                if had_env:
                    os.environ["PAPERGUARD_DATA_DIR"] = old_env or ""
                else:
                    os.environ.pop("PAPERGUARD_DATA_DIR", None)
    return results


# ---------------------------------------------------------------------------
# 2.3 Strict Whitelisted IRPatch Validation, Application & Proposers
# ---------------------------------------------------------------------------

def _protected_ir_node_ids(current_ir: TemplateSemanticIR) -> set[str]:
    protected: set[str] = set()
    for slot in current_ir.front_and_back_slots:
        for nid in (slot.heading_node_id, slot.start_node_id, slot.end_node_id):
            if nid:
                protected.add(nid)
    for nid in (
        current_ir.chapter_policy.heading1_node_id,
        current_ir.chapter_policy.heading2_node_id,
        current_ir.chapter_policy.heading3_node_id,
    ):
        if nid:
            protected.add(nid)
    for cover in current_ir.cover_slots:
        protected.add(cover.target_node_id)
        if cover.label_node_id:
            protected.add(cover.label_node_id)
    return protected


def validate_ir_patch(
    patch: IRPatchProposal,
    fact_bundle: TemplateFactBundle,
    current_ir: TemplateSemanticIR,
    *,
    allow_auto_confirm_sample_placeholders: bool = False,
    rule_field_keys: set[str] | None = None,
    protected_node_ids: set[str] | None = None,
) -> PatchValidationResult:
    """Strictly validate every patch op against ``fact_bundle`` and whitelists.

    Fail-closed: unknown node_ids, raw XML/XPath, structural collisions,
    unwhitelisted caption patterns, and unapproved sample placeholder
    confirmations are rejected and recorded in ``rejected_ops``.
    """
    node_index = fact_bundle.node_index
    ir_protected = _protected_ir_node_ids(current_ir) | (protected_node_ids or set())
    blocked_cover_keys = rule_field_keys or set()

    accepted: list[IRPatchOp] = []
    rejected: list[RejectedPatchOp] = []
    recommended_placeholders: list[str] = []
    requires_teacher = False

    def reject(index: int, op: IRPatchOp, reason: str) -> None:
        rejected.append(RejectedPatchOp(
            op_index=index,
            op=op.op,
            reason=reason,
            payload=op.model_dump(mode="json"),
        ))

    for idx, op in enumerate(patch.ops):
        if isinstance(op, AddInstructionRemovalOp):
            node = node_index.get(op.node_id)
            if node is None:
                reject(idx, op, f"unknown_node_id:{op.node_id}")
                continue
            if node.kind == "placeholder":
                reject(idx, op, "placeholder_requires_confirm_sample_placeholder")
                continue
            if node.is_heading_candidate or node.has_toc_field or node.has_field:
                reject(idx, op, "collides_with_structural_heading_or_field")
                continue
            if op.node_id in ir_protected:
                reject(idx, op, "collides_with_protected_slot_anchor")
                continue
            accepted.append(op)

        elif isinstance(op, RemoveInstructionRemovalOp):
            if op.node_id not in node_index:
                reject(idx, op, f"unknown_node_id:{op.node_id}")
                continue
            accepted.append(op)

        elif isinstance(op, AddCoverSlotOp):
            node = node_index.get(op.node_id)
            if node is None:
                reject(idx, op, f"unknown_node_id:{op.node_id}")
                continue
            if op.field_key in blocked_cover_keys:
                reject(idx, op, f"collides_with_rule_field_key:{op.field_key}")
                continue
            if node.is_heading_candidate or node.has_toc_field:
                reject(idx, op, "collides_with_structural_heading_or_toc")
                continue
            if op.fill_mode == "cell_replace" and node.kind != "table_cell":
                reject(idx, op, f"cell_replace_requires_table_cell_got_{node.kind}")
                continue
            accepted.append(op)

        elif isinstance(op, RemoveCoverSlotOp):
            if op.node_id is not None and op.node_id not in node_index:
                reject(idx, op, f"unknown_node_id:{op.node_id}")
                continue
            accepted.append(op)

        elif isinstance(op, ConfirmSamplePlaceholderOp):
            node = node_index.get(op.node_id)
            if node is None:
                reject(idx, op, f"unknown_node_id:{op.node_id}")
                continue
            if node.kind != "placeholder":
                reject(idx, op, f"not_a_sample_placeholder:{op.node_id}")
                continue
            if not allow_auto_confirm_sample_placeholders:
                if op.node_id not in recommended_placeholders:
                    recommended_placeholders.append(op.node_id)
                requires_teacher = True
                reject(idx, op, "requires_teacher_confirmation")
                continue
            accepted.append(op)

        elif isinstance(op, UnconfirmSamplePlaceholderOp):
            node = node_index.get(op.node_id)
            if node is None:
                reject(idx, op, f"unknown_node_id:{op.node_id}")
                continue
            if node.kind != "placeholder":
                reject(idx, op, f"not_a_sample_placeholder:{op.node_id}")
                continue
            accepted.append(op)

        elif isinstance(op, SetChapterPolicyModeOp):
            accepted.append(op)

        elif isinstance(op, SetCaptionPolicyOp):
            if op.figure_pattern is None and op.table_pattern is None and op.separator is None:
                reject(idx, op, "empty_caption_policy_patch")
                continue
            candidate_policy = {
                "figure_pattern": op.figure_pattern if op.figure_pattern is not None else caption_numbering.DEFAULT_FIGURE_PATTERN,
                "table_pattern": op.table_pattern if op.table_pattern is not None else caption_numbering.DEFAULT_TABLE_PATTERN,
                "separator": op.separator if op.separator is not None else caption_numbering.DEFAULT_SEPARATOR,
            }
            try:
                caption_numbering.validate_caption_policy(candidate_policy, source="IRPatch.set_caption_policy")
            except Exception as exc:
                reject(idx, op, f"invalid_caption_policy:{exc}")
                continue
            accepted.append(op)

        elif isinstance(op, RecordUnsupportedGapOp):
            unknown_nodes = [nid for nid in op.node_ids if nid not in node_index]
            if unknown_nodes:
                reject(idx, op, f"unknown_node_ids:{','.join(unknown_nodes)}")
                continue
            accepted.append(op)

    return PatchValidationResult(
        accepted_ops=accepted,
        rejected_ops=rejected,
        recommended_sample_placeholder_ids=recommended_placeholders,
        requires_teacher_confirmation=requires_teacher,
    )


def apply_ir_patch(current_ir: TemplateSemanticIR, ops: list[IRPatchOp]) -> TemplateSemanticIR:
    """Apply validated patch ops to a deep copy of ``current_ir``."""
    updated = current_ir.model_copy(deep=True)
    for op in ops:
        if isinstance(op, AddInstructionRemovalOp):
            if not any(r.node_id == op.node_id for r in updated.instruction_removals):
                updated.instruction_removals.append(
                    InstructionRemovalIR(node_id=op.node_id, kind=op.kind, reason=op.reason)
                )
        elif isinstance(op, RemoveInstructionRemovalOp):
            updated.instruction_removals = [r for r in updated.instruction_removals if r.node_id != op.node_id]
        elif isinstance(op, AddCoverSlotOp):
            if not any(s.field_key == op.field_key and s.target_node_id == op.node_id for s in updated.cover_slots):
                updated.cover_slots.append(CoverSlotIR(
                    field_key=op.field_key,
                    label=op.label or op.field_key,
                    required=op.required,
                    target_node_id=op.node_id,
                    fill_mode=op.fill_mode,
                    evidence=op.reason,
                ))
        elif isinstance(op, RemoveCoverSlotOp):
            updated.cover_slots = [
                s for s in updated.cover_slots
                if not (s.field_key == op.field_key and (op.node_id is None or s.target_node_id == op.node_id))
            ]
        elif isinstance(op, ConfirmSamplePlaceholderOp):
            if not any(r.node_id == op.node_id for r in updated.sample_placeholder_removals):
                updated.sample_placeholder_removals.append(
                    SamplePlaceholderRemovalIR(node_id=op.node_id, reason=op.reason)
                )
        elif isinstance(op, UnconfirmSamplePlaceholderOp):
            updated.sample_placeholder_removals = [
                r for r in updated.sample_placeholder_removals if r.node_id != op.node_id
            ]
        elif isinstance(op, SetChapterPolicyModeOp):
            updated.chapter_policy.mode = op.mode
            updated.chapter_policy.rationale = op.reason
        elif isinstance(op, SetCaptionPolicyOp):
            if op.figure_pattern is not None:
                updated.object_policies.caption_policy.figure_pattern = op.figure_pattern
            if op.table_pattern is not None:
                updated.object_policies.caption_policy.table_pattern = op.table_pattern
            if op.separator is not None:
                updated.object_policies.caption_policy.separator = op.separator
        elif isinstance(op, RecordUnsupportedGapOp):
            if not any(g.code == op.gap_code for g in updated.unsupported_gaps):
                updated.unsupported_gaps.append(UnsupportedGapIR(
                    code=op.gap_code,
                    title=op.gap_code,
                    description=op.summary,
                    node_ids=list(op.node_ids),
                    blocking=op.severity == "blocker",
                ))
    return updated


def _collect_blocking_failures(scenarios: list[ScenarioTrialResult]) -> list[SandboxCheckFailure]:
    failures: list[SandboxCheckFailure] = []
    for scenario in scenarios:
        failures.extend(scenario.blocking_failures)
    return failures


def _failure_codes(scenarios: list[ScenarioTrialResult]) -> set[str]:
    return {f.code for f in _collect_blocking_failures(scenarios)}


def _has_unconfirmed_placeholders(fact_bundle: TemplateFactBundle, current_ir: TemplateSemanticIR) -> list[str]:
    confirmed = {r.node_id for r in current_ir.sample_placeholder_removals}
    return [
        node.node_id for node in fact_bundle.nodes
        if node.kind == "placeholder" and node.node_id not in confirmed
    ]


def propose_deterministic_patch(
    scenarios: list[ScenarioTrialResult],
    fact_bundle: TemplateFactBundle,
    current_ir: TemplateSemanticIR,
    *,
    compiled_profile: dict[str, Any] | None = None,
    allow_auto_confirm_sample_placeholders: bool = False,
) -> tuple[IRPatchProposal, list[str], bool]:
    """Deterministic zero-network proposer grounded strictly in ``fact_bundle``.

    Returns ``(proposal, recommended_sample_placeholder_ids, requires_teacher_confirmation)``.
    """
    ops: list[IRPatchOp] = []
    recommended_placeholders: list[str] = []
    requires_teacher = False
    failures = _collect_blocking_failures(scenarios)
    failure_codes = {f.code for f in failures}
    removed_ids = {r.node_id for r in current_ir.instruction_removals}
    rule_field_keys = {f.get("key", "") for f in (compiled_profile or {}).get("fields", []) if f.get("key")}

    # 1. Residual leaked template instruction text.
    if "master.semantic_instructions_stripped" in failure_codes or any(
        "instruction" in f.code.lower() for f in failures
    ):
        for node in fact_bundle.nodes:
            if len(ops) >= MAX_PATCH_OPS:
                break
            if node.kind not in {"paragraph", "callout", "comment"}:
                continue
            if node.node_id in removed_ids or node.is_heading_candidate or node.has_toc_field or node.has_field:
                continue
            is_hint = bool(node.details.get("is_instruction_hint")) or node.has_color_run or node.kind in {"callout", "comment"}
            if not is_hint:
                continue
            if node.node_id in _protected_ir_node_ids(current_ir):
                continue
            ops.append(AddInstructionRemovalOp(
                op="add_instruction_removal",
                node_id=node.node_id,
                kind="callout_box" if node.kind == "callout" else ("comment" if node.kind == "comment" else "filling_hint"),
                reason="Deterministic sandbox repair: residual template instruction detected.",
            ))

    # 2. Over-stripped structural/heading paragraph caused by instruction_removals.
    if any(code in failure_codes for code in ("master.project_sections", "master.layout_anchor", "master.layout_anchor_inventory")):
        for removal in list(current_ir.instruction_removals):
            if len(ops) >= MAX_PATCH_OPS:
                break
            node = fact_bundle.node_index.get(removal.node_id)
            if node is not None and (node.is_heading_candidate or node.has_field or node.has_toc_field):
                ops.append(RemoveInstructionRemovalOp(
                    op="remove_instruction_removal",
                    node_id=removal.node_id,
                    reason="Deterministic sandbox repair: restore over-stripped structural node.",
                ))

    # 3. Cover label/slot collision -> remove offending semantic cover slot.
    cover_collision_codes = {
        "master.field_label_visibility", "master.semantic_cover_slot_filled",
        "master.cover_label_visible", "master.field_value",
    }
    if failure_codes & cover_collision_codes:
        colliding_keys = {
            f.object for f in failures if f.code in cover_collision_codes and f.object
        }
        for slot in current_ir.cover_slots:
            if len(ops) >= MAX_PATCH_OPS:
                break
            if slot.field_key in rule_field_keys or slot.field_key in colliding_keys:
                ops.append(RemoveCoverSlotOp(
                    op="remove_cover_slot",
                    field_key=slot.field_key,
                    node_id=slot.target_node_id,
                    reason="Deterministic sandbox repair: remove colliding semantic cover slot.",
                ))

    # 4. Dynamic chapter archetype failure -> safe downgrade to fixed mode.
    # Only downgrade when dynamic_edit exhibits a failure code not already
    # shared by normal (dropping dynamic_edit must never mask shared failures).
    normal_codes = {
        f.code for s in scenarios if s.scenario == "normal" for f in s.blocking_failures
    }
    dynamic_codes = {
        f.code for s in scenarios if s.scenario == "dynamic_edit" for f in s.blocking_failures
    }
    dynamic_only_failure = bool(dynamic_codes) and not (dynamic_codes <= normal_codes)
    if dynamic_only_failure and current_ir.chapter_policy.mode == "dynamic_archetype" and len(ops) < MAX_PATCH_OPS:
        ops.append(SetChapterPolicyModeOp(
            op="set_chapter_policy_mode",
            mode="fixed",
            reason="Deterministic sandbox repair: dynamic_edit failed; downgrade chapter_policy to fixed.",
        ))

    # 5. Caption numbering mismatch -> apply master-inferred whitelisted pattern.
    if ("master.figure_caption" in failure_codes or "master.table_caption" in failure_codes) and len(ops) < MAX_PATCH_OPS:
        specimen_texts = [
            node.text for node in fact_bundle.nodes
            if node.kind == "paragraph" and not node.before_first_heading and node.text.strip()
        ]
        inferred = caption_numbering.infer_caption_policy_from_texts(specimen_texts)
        cur_cp = current_ir.object_policies.caption_policy
        if (
            inferred["figure_pattern"] != cur_cp.figure_pattern
            or inferred["table_pattern"] != cur_cp.table_pattern
            or inferred["separator"] != cur_cp.separator
        ):
            ops.append(SetCaptionPolicyOp(
                op="set_caption_policy",
                figure_pattern=inferred["figure_pattern"],
                table_pattern=inferred["table_pattern"],
                separator=inferred["separator"],
                reason="Deterministic sandbox repair: align caption policy with master specimen pattern.",
            ))

    # 6. Unconfirmed sample placeholders (respect teacher-confirmation boundary!).
    unconfirmed = _has_unconfirmed_placeholders(fact_bundle, current_ir)
    if unconfirmed:
        if allow_auto_confirm_sample_placeholders:
            for nid in unconfirmed:
                if len(ops) >= MAX_PATCH_OPS:
                    break
                ops.append(ConfirmSamplePlaceholderOp(
                    op="confirm_sample_placeholder",
                    node_id=nid,
                    reason="Caller explicitly authorized sample placeholder confirmation.",
                ))
        else:
            recommended_placeholders.extend(unconfirmed)
            requires_teacher = True

    return (
        IRPatchProposal(ops=ops[:MAX_PATCH_OPS], source="deterministic", rationale="deterministic_sandbox_repair"),
        recommended_placeholders,
        requires_teacher,
    )


def _sanitized_bundle_summary(fact_bundle: TemplateFactBundle, *, max_nodes: int = 80) -> dict[str, Any]:
    """Compact, XML-free summary of FactBundle nodes safe for LLM prompts."""
    nodes = []
    for node in fact_bundle.nodes[:max_nodes]:
        nodes.append({
            "node_id": node.node_id,
            "kind": node.kind,
            "is_heading_candidate": node.is_heading_candidate,
            "has_color_run": node.has_color_run,
            "has_field": node.has_field,
            "has_toc_field": node.has_toc_field,
            "before_first_heading": node.before_first_heading,
            "text_preview": node.text[:80],
        })
    return {
        "source_sha256": fact_bundle.source_sha256,
        "topology": fact_bundle.topology.model_dump(mode="json"),
        "nodes": nodes,
        "node_count": len(fact_bundle.nodes),
    }


def _metered_chat_adapter(
    llm_context: dict[str, Any] | None,
    *,
    round_index: int = 0,
) -> Callable[[list[dict[str, str]]], str] | None:
    """Build a bounded callback over ``app.api.ai._metered_chat`` when configured.

    Never imports or calls any provider if ``llm_context`` is absent or incomplete
    (AI-off safe, zero outbound network calls).
    """
    if not isinstance(llm_context, dict):
        return None
    store = llm_context.get("store")
    user = llm_context.get("user")
    cfg = llm_context.get("cfg")
    if store is None or not isinstance(user, dict) or not isinstance(cfg, dict):
        return None
    if not cfg.get("base_url") or not cfg.get("model"):
        return None
    idempotency_prefix = str(llm_context.get("idempotency_key_prefix") or "").strip()

    def _call(messages: list[dict[str, str]]) -> str:
        from app.api import ai as ai_api

        key = f"{idempotency_prefix}:r{round_index}" if idempotency_prefix else None
        return ai_api._metered_chat(
            store,
            user,
            cfg,
            messages,
            float(llm_context.get("temperature", 0.0)),
            action=str(llm_context.get("action") or "template_sandbox_repair"),
            source=str(llm_context.get("source") or "template_sandbox_repair"),
            idempotency_key=key,
        )

    return _call


def _parse_llm_patch(raw_text: str) -> IRPatchProposal:
    text = str(raw_text or "").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I)
    text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    if start < 0:
        raise ValueError("LLM patch response did not contain a JSON object")
    parsed, _ = json.JSONDecoder().raw_decode(text[start:])
    if not isinstance(parsed, dict):
        raise ValueError("LLM patch response must be a JSON object")
    parsed["source"] = "llm"
    return IRPatchProposal.model_validate(parsed)


def propose_llm_patch(
    scenarios: list[ScenarioTrialResult],
    fact_bundle: TemplateFactBundle,
    current_ir: TemplateSemanticIR,
    *,
    llm_chat_fn: Callable[[list[dict[str, str]]], str] | None = None,
    page_visual_hints: list[PageVisualHint] | None = None,
) -> tuple[IRPatchProposal | None, str | None]:
    """Optional bounded LLM IRPatch proposer. Fails closed and never crashes."""
    if llm_chat_fn is None:
        return None, "llm_not_configured"
    sanitized_failures = [
        {
            "scenario": s.scenario,
            "code": f.code,
            "object": f.object,
            "category": f.category,
            "severity": f.severity,
        }
        for s in scenarios for f in s.blocking_failures
    ]
    payload: dict[str, Any] = {
        "fact_summary": _sanitized_bundle_summary(fact_bundle),
        "blocking_failures": sanitized_failures[:40],
        "current_chapter_mode": current_ir.chapter_policy.mode,
        "current_instruction_removals": [r.node_id for r in current_ir.instruction_removals],
        "current_cover_slots": [{"field_key": c.field_key, "target_node_id": c.target_node_id} for c in current_ir.cover_slots],
        "allowed_caption_figures": list(caption_numbering.FIGURE_PATTERNS),
        "allowed_caption_tables": list(caption_numbering.TABLE_PATTERNS),
        "allowed_caption_separators": list(caption_numbering.SEPARATOR_CHARACTERS.keys()),
    }
    if page_visual_hints:
        payload["page_visual_hints"] = [h.model_dump(mode="json") for h in page_visual_hints[:12]]

    messages = [
        {
            "role": "system",
            "content": (
                "You are a bounded PaperGuard template IR patch proposer. "
                "Output ONLY one JSON object matching IRPatchProposal with keys ops, source='llm', rationale. "
                "Allowed ops: add_instruction_removal, remove_instruction_removal, add_cover_slot, "
                "remove_cover_slot, confirm_sample_placeholder, unconfirm_sample_placeholder, "
                "set_chapter_policy_mode, set_caption_policy, record_unsupported_gap. "
                "NEVER output raw XML, XPath, regexes, scripts, or invented node_ids."
            ),
        },
        {
            "role": "user",
            "content": json.dumps(payload, ensure_ascii=False),
        },
    ]
    try:
        raw = llm_chat_fn(messages)
        return _parse_llm_patch(raw), None
    except Exception as exc:  # noqa: BLE001 - fail closed cleanly
        return None, f"{type(exc).__name__}: {exc}"


# ---------------------------------------------------------------------------
# 2.4 Optional Bounded Multimodal Page-Preview Assist Hook
# ---------------------------------------------------------------------------

def extract_page_visual_hints(
    docx_bytes: bytes,
    *,
    enabled: bool = False,
    max_pages: int = MAX_VISUAL_PAGES,
    render_pages_fn: Callable[[bytes, int], list[bytes]] | None = None,
    vision_analyze_fn: Callable[[list[bytes]], list[dict[str, Any]]] | None = None,
) -> PageVisualAssistResult:
    """Optionally inspect up to ``<= 3`` rendered page images for visual defects.

    Never persists raw PNG bytes or base64 strings into the returned model.
    """
    clamped_pages = max(1, min(int(max_pages), MAX_VISUAL_PAGES))
    if not enabled:
        return PageVisualAssistResult(enabled=False, status="disabled", note="multimodal_assist_disabled")
    if render_pages_fn is None:
        return PageVisualAssistResult(enabled=True, status="unavailable_no_renderer", note="no_page_renderer")
    if vision_analyze_fn is None:
        return PageVisualAssistResult(enabled=True, status="unavailable_no_vision", note="no_vision_provider")
    try:
        rendered_pages = list(render_pages_fn(docx_bytes, clamped_pages) or [])[:clamped_pages]
        raw_hints = list(vision_analyze_fn(rendered_pages) or [])
        hints = [PageVisualHint.model_validate(item) for item in raw_hints[:12]]
        return PageVisualAssistResult(
            enabled=True,
            status="ok",
            pages_inspected=len(rendered_pages),
            hints=hints,
        )
    except Exception as exc:  # noqa: BLE001 - visual assist is purely advisory
        return PageVisualAssistResult(
            enabled=True,
            status="error",
            note=f"visual_assist_error:{type(exc).__name__}",
        )


# ---------------------------------------------------------------------------
# 2.5 PII-Free Capability Gap Extractor (GapRadar)
# ---------------------------------------------------------------------------

def _map_rule_to_gap_code(rule_code: str) -> str:
    for prefix, gap_code in _RULE_TO_GAP_CODE:
        if rule_code.startswith(prefix):
            return gap_code
    return "sandbox_check_failure"


def _normalize_gap_code(raw_code: str, fallback: str = "sandbox_check_failure") -> str:
    cleaned = re.sub(r"[^a-z0-9_]+", "_", str(raw_code or "").lower()).strip("_")
    cleaned = re.sub(r"_+", "_", cleaned)
    if _GAP_CODE_RE.fullmatch(cleaned):
        return cleaned
    return fallback


def extract_capability_gaps(
    *,
    fact_bundle: TemplateFactBundle | None = None,
    semantic_ir: TemplateSemanticIR | None = None,
    admission_report: dict[str, Any] | None = None,
    sandbox_report: SandboxRepairReport | None = None,
    dual_source_conflicts: list[Any] | None = None,
) -> list[GapRadarEntry]:
    """Extract deduplicated, strictly PII-free ``GapRadarEntry`` items.

    NEVER copies filenames, paragraph text, student/teacher names, emails,
    phone numbers, or custom titles into any output field.
    """
    counts: Counter[tuple[str, str]] = Counter()
    severity_by_key: dict[tuple[str, str], Literal["blocker", "warning", "info"]] = {}
    severity_rank = {"info": 0, "warning": 1, "blocker": 2}

    def record(gap_code: str, source: str, severity: Literal["blocker", "warning", "info"] | None = None, n: int = 1) -> None:
        code = _normalize_gap_code(gap_code)
        _, default_sev, _ = _STATIC_GAP_CATALOG.get(code, ("other", "warning", ""))
        sev = severity or default_sev
        key = (code, source)
        counts[key] += max(1, int(n))
        prev = severity_by_key.get(key)
        if prev is None or severity_rank[sev] > severity_rank[prev]:
            severity_by_key[key] = sev

    if fact_bundle is not None:
        placeholder_codes = Counter(
            str(n.details.get("code") or "") for n in fact_bundle.nodes if n.kind == "placeholder"
        )
        for pcode, cnt in placeholder_codes.items():
            if pcode in {"source_equation_omml", "source_chart_not_mapped"}:
                record(pcode, "fact_bundle", "blocker", cnt)
        if not fact_bundle.topology.has_toc_field:
            record("toc_field_missing", "fact_bundle", "info", 1)
        if fact_bundle.topology.section_count > 1:
            record("source_section_layouts", "fact_bundle", "warning", fact_bundle.topology.section_count)
        mixed_tables = sum(
            1 for n in fact_bundle.nodes
            if n.kind == "table_cell" and n.details.get("table_border_policy") == "mixed_preserve_cover"
            and n.row_index == 0 and n.col_index == 0
        )
        if mixed_tables:
            record("unsupported_table_borders", "fact_bundle", "warning", mixed_tables)

    if semantic_ir is not None:
        for gap in semantic_ir.unsupported_gaps:
            mapped = gap.code if gap.code in _STATIC_GAP_CATALOG else "sandbox_check_failure"
            record(mapped, "repair", "blocker" if gap.blocking else "warning", 1)

    if admission_report is not None:
        for item in admission_report.get("blockers") or []:
            raw = str((item or {}).get("code") or "")
            mapped = raw if raw in _STATIC_GAP_CATALOG else "source_inventory_incomplete"
            record(mapped, "admission", "blocker", 1)
        for item in admission_report.get("unverified_findings") or []:
            raw = str((item or {}).get("code") or "")
            mapped = raw if raw in _STATIC_GAP_CATALOG else "source_table_not_mapped"
            record(mapped, "admission", "warning", 1)

    if dual_source_conflicts:
        for _conflict in dual_source_conflicts:
            record("dual_source_conflict", "dual_source", "warning", 1)

    if sandbox_report is not None:
        if sandbox_report.requires_teacher_confirmation and sandbox_report.recommended_sample_placeholder_ids:
            record(
                "unconfirmed_sample_placeholder",
                "repair",
                "blocker",
                len(sandbox_report.recommended_sample_placeholder_ids),
            )
        if sandbox_report.final_compile_error:
            record("sandbox_compile_failure", "sandbox", "blocker", 1)
        for scenario in sandbox_report.final_scenarios:
            if scenario.error and not scenario.blocking_failures:
                record("sandbox_render_failure", "sandbox", "blocker", 1)
            for failure in scenario.blocking_failures:
                if failure.code == "sandbox.compile_error":
                    record("sandbox_compile_failure", "sandbox", "blocker", 1)
                elif failure.code == "sandbox.render_error":
                    record("sandbox_render_failure", "sandbox", "blocker", 1)
                else:
                    record(_map_rule_to_gap_code(failure.code), "sandbox", "blocker", 1)
            if scenario.layout_verification == "skipped_no_runner":
                record("layout_runner_unavailable", "sandbox", "info", 1)

    entries: list[GapRadarEntry] = []
    for (code, source), occurrences in sorted(counts.items()):
        cat, _default_sev, hint = _STATIC_GAP_CATALOG.get(
            code,
            ("other", "warning", "Review template structure against supported PaperGuard rules."),
        )
        if cat not in _ALLOWED_CATEGORIES:
            cat = "other"
        entries.append(GapRadarEntry(
            gap_code=code,
            category=cat,
            severity=severity_by_key[(code, source)],
            occurrences=occurrences,
            remediation_hint=hint,
            source=source,
        ))
    return entries


# ---------------------------------------------------------------------------
# 2.6 Bounded <=2-Round Sandbox & Auto-Repair Orchestrator
# ---------------------------------------------------------------------------

def _compile_with_ir(
    template: PaperTemplate,
    source_path: Path,
    base_request: ConfirmWritingProfile,
    semantic_ir: TemplateSemanticIR,
    *,
    actor: str,
    allow_auto_confirm_sample_placeholders: bool,
    fact_bundle: TemplateFactBundle,
) -> tuple[PaperTemplate | None, dict[str, Any] | None, str | None]:
    req_data = base_request.model_dump(mode="python")
    req_data["semantic_ir"] = semantic_ir.model_dump(mode="json")
    req_data["chapter_policy_mode"] = semantic_ir.chapter_policy.mode
    if semantic_ir.object_policies.caption_policy.figure_pattern or semantic_ir.object_policies.caption_policy.table_pattern:
        try:
            cp = caption_numbering.validate_caption_policy({
                "figure_pattern": semantic_ir.object_policies.caption_policy.figure_pattern or caption_numbering.DEFAULT_FIGURE_PATTERN,
                "table_pattern": semantic_ir.object_policies.caption_policy.table_pattern or caption_numbering.DEFAULT_TABLE_PATTERN,
                "separator": semantic_ir.object_policies.caption_policy.separator or caption_numbering.DEFAULT_SEPARATOR,
            })
            req_data["caption_policy"] = cp
        except Exception:
            pass
    if allow_auto_confirm_sample_placeholders and semantic_ir.sample_placeholder_removals:
        existing = list(req_data.get("confirmed_sample_placeholder_ids") or [])
        for rem in semantic_ir.sample_placeholder_removals:
            if rem.node_id not in existing:
                existing.append(rem.node_id)
        req_data["confirmed_sample_placeholder_ids"] = existing
    try:
        request = ConfirmWritingProfile.model_validate(req_data)
        compiled = compile_profile(template, source_path, request, actor=actor)
        profile = verify_profile(compiled, source_path.read_bytes())
        return compiled, profile, None
    except Exception as exc:
        return None, None, f"{type(exc).__name__}: {exc}"


def _aggregate_layout_status(scenarios: list[ScenarioTrialResult]) -> Literal["verified", "failed", "skipped_no_runner"]:
    statuses = {s.layout_verification for s in scenarios}
    if "failed" in statuses:
        return "failed"
    if statuses and statuses == {"verified"}:
        return "verified"
    return "skipped_no_runner"


def run_template_sandbox_repair(
    template: PaperTemplate,
    source_path: Path,
    base_request: ConfirmWritingProfile,
    *,
    semantic_ir: TemplateSemanticIR | None = None,
    fact_bundle: TemplateFactBundle | None = None,
    actor: str = "sandbox-repair",
    max_rounds: int = MAX_REPAIR_ROUNDS,
    enable_llm_repair: bool = False,
    llm_chat_fn: Callable[[list[dict[str, str]]], str] | None = None,
    llm_context: dict[str, Any] | None = None,
    allow_auto_confirm_sample_placeholders: bool = False,
    layout_refresh_fn: Callable[[bytes, dict[str, Any], WritingProject], tuple[bytes, dict[str, Any] | None]] | None = None,
    enable_visual_assist: bool = False,
    render_pages_fn: Callable[[bytes, int], list[bytes]] | None = None,
    vision_analyze_fn: Callable[[list[bytes]], list[dict[str, Any]]] | None = None,
    visual_max_pages: int = MAX_VISUAL_PAGES,
    admission_report: dict[str, Any] | None = None,
    dual_source_conflicts: list[Any] | None = None,
    on_stage: Callable[[str, int, str], None] | None = None,
) -> SandboxRepairReport:
    """Compile a candidate template, run multi-scenario trials, and perform
    at most 2 strictly monotonic, grounded IRPatch repair rounds."""
    clamped_rounds = max(0, min(int(max_rounds), MAX_REPAIR_ROUNDS))
    source_bytes = source_path.read_bytes()
    bundle = fact_bundle if fact_bundle is not None else build_template_fact_bundle(source_bytes)
    if semantic_ir is not None:
        current_ir = semantic_ir.model_copy(deep=True)
    elif base_request.semantic_ir is not None:
        current_ir = TemplateSemanticIR.model_validate(base_request.semantic_ir)
    else:
        from app.services.template_llm_compiler import build_deterministic_fallback_ir
        current_ir = build_deterministic_fallback_ir(bundle)
        if base_request.chapter_policy_mode is not None:
            current_ir.chapter_policy.mode = base_request.chapter_policy_mode

    recommended_placeholders: list[str] = []
    requires_teacher = False

    # Respect teacher confirmation boundary on sample placeholders from the start.
    if not allow_auto_confirm_sample_placeholders:
        unconfirmed = [
            n.node_id for n in bundle.nodes
            if n.kind == "placeholder" and n.node_id not in set(base_request.confirmed_sample_placeholder_ids)
        ]
        if unconfirmed:
            recommended_placeholders.extend(unconfirmed)
            requires_teacher = True
            current_ir.sample_placeholder_removals = [
                r for r in current_ir.sample_placeholder_removals
                if r.node_id in set(base_request.confirmed_sample_placeholder_ids)
            ]

    compiled, profile, compile_err = _compile_with_ir(
        template, source_path, base_request, current_ir,
        actor=actor,
        allow_auto_confirm_sample_placeholders=allow_auto_confirm_sample_placeholders,
        fact_bundle=bundle,
    )
    if on_stage is not None:
        on_stage("sandbox_trial", 65, "正在执行多场景沙盒试填")
    if compiled is not None:
        initial_scenarios = run_scenario_trials(compiled, source_path, layout_refresh_fn=layout_refresh_fn)
    else:
        initial_scenarios = [ScenarioTrialResult(
            scenario="normal",
            status="error",
            blocking_failures=[SandboxCheckFailure(
                code="sandbox.compile_error",
                object="compile_profile",
                message=compile_err or "compile_profile failed",
                severity="blocker",
                category="structure",
            )],
            error=compile_err,
        )]

    initial_blocking = len(_collect_blocking_failures(initial_scenarios))
    current_scenarios = initial_scenarios
    current_blocking = initial_blocking
    current_compiled = compiled
    current_profile = profile
    current_compile_err = compile_err

    visual_assist = extract_page_visual_hints(
        source_bytes,
        enabled=enable_visual_assist,
        max_pages=visual_max_pages,
        render_pages_fn=render_pages_fn,
        vision_analyze_fn=vision_analyze_fn,
    )

    rounds: list[RepairRoundAudit] = []
    if initial_blocking == 0:
        repair_status: Literal["clean_initial", "repaired", "partial_repair", "unrepaired"] = "clean_initial"
    else:
        repair_status = "unrepaired"
        for round_index in range(1, clamped_rounds + 1):
            if on_stage is not None:
                stage_name = f"repair_round_{round_index}"
                pct = 80 if round_index == 1 else 90
                on_stage(stage_name, pct, f"正在执行第 {round_index} 轮受限自动修复")
            before_failures = _collect_blocking_failures(current_scenarios)
            before_count = len(before_failures)
            before_codes = sorted({f.code for f in before_failures})
            rule_field_keys = {f.get("key", "") for f in (current_profile or {}).get("fields", []) if f.get("key")}

            det_proposal, det_rec, det_req_teacher = propose_deterministic_patch(
                current_scenarios, bundle, current_ir,
                compiled_profile=current_profile,
                allow_auto_confirm_sample_placeholders=allow_auto_confirm_sample_placeholders,
            )
            for nid in det_rec:
                if nid not in recommended_placeholders:
                    recommended_placeholders.append(nid)
            requires_teacher = requires_teacher or det_req_teacher

            det_val = validate_ir_patch(
                det_proposal, bundle, current_ir,
                allow_auto_confirm_sample_placeholders=allow_auto_confirm_sample_placeholders,
                rule_field_keys=rule_field_keys,
            )
            for nid in det_val.recommended_sample_placeholder_ids:
                if nid not in recommended_placeholders:
                    recommended_placeholders.append(nid)
            requires_teacher = requires_teacher or det_val.requires_teacher_confirmation

            accepted_ops: list[IRPatchOp] = list(det_val.accepted_ops)
            rejected_ops: list[RejectedPatchOp] = list(det_val.rejected_ops)
            proposed_count = len(det_proposal.ops)
            source_used: Literal["deterministic", "llm", "combined"] = "deterministic"

            if enable_llm_repair and (not accepted_ops or before_count > 0):
                effective_chat_fn = llm_chat_fn or _metered_chat_adapter(llm_context, round_index=round_index)
                llm_proposal, _llm_err = propose_llm_patch(
                    current_scenarios, bundle, current_ir,
                    llm_chat_fn=effective_chat_fn,
                    page_visual_hints=visual_assist.hints if visual_assist.status == "ok" else None,
                )
                if llm_proposal is not None and llm_proposal.ops:
                    proposed_count += len(llm_proposal.ops)
                    llm_val = validate_ir_patch(
                        llm_proposal, bundle, current_ir,
                        allow_auto_confirm_sample_placeholders=allow_auto_confirm_sample_placeholders,
                        rule_field_keys=rule_field_keys,
                    )
                    for nid in llm_val.recommended_sample_placeholder_ids:
                        if nid not in recommended_placeholders:
                            recommended_placeholders.append(nid)
                    requires_teacher = requires_teacher or llm_val.requires_teacher_confirmation
                    rejected_ops.extend(llm_val.rejected_ops)
                    existing_payloads = {
                        json.dumps(op.model_dump(mode="json"), sort_keys=True, ensure_ascii=False)
                        for op in accepted_ops
                    }
                    unique_llm_ops = [
                        op for op in llm_val.accepted_ops
                        if json.dumps(op.model_dump(mode="json"), sort_keys=True, ensure_ascii=False) not in existing_payloads
                    ]
                    if unique_llm_ops:
                        source_used = "combined" if accepted_ops else "llm"
                        accepted_ops.extend(unique_llm_ops)

            if not accepted_ops:
                rounds.append(RepairRoundAudit(
                    round_index=round_index,
                    source=source_used,
                    proposed_count=proposed_count,
                    accepted_ops=[],
                    rejected_ops=rejected_ops,
                    before_blocking_count=before_count,
                    after_blocking_count=before_count,
                    before_codes=before_codes,
                    after_codes=before_codes,
                    resolved_codes=[],
                    new_codes=[],
                    status="no_ops",
                    revert_reason="no_applicable_validated_ops",
                ))
                break

            candidate_ir = apply_ir_patch(current_ir, accepted_ops)
            grounding_errors = validate_ir_grounding(candidate_ir, bundle)
            if grounding_errors:
                rounds.append(RepairRoundAudit(
                    round_index=round_index,
                    source=source_used,
                    proposed_count=proposed_count,
                    accepted_ops=[op.model_dump(mode="json") for op in accepted_ops],
                    rejected_ops=rejected_ops,
                    before_blocking_count=before_count,
                    after_blocking_count=before_count,
                    before_codes=before_codes,
                    after_codes=before_codes,
                    resolved_codes=[],
                    new_codes=[],
                    status="reverted",
                    revert_reason="grounding_failed: " + "; ".join(grounding_errors[:3]),
                ))
                break

            cand_compiled, cand_profile, cand_err = _compile_with_ir(
                template, source_path, base_request, candidate_ir,
                actor=actor,
                allow_auto_confirm_sample_placeholders=allow_auto_confirm_sample_placeholders,
                fact_bundle=bundle,
            )
            if cand_compiled is None:
                rounds.append(RepairRoundAudit(
                    round_index=round_index,
                    source=source_used,
                    proposed_count=proposed_count,
                    accepted_ops=[op.model_dump(mode="json") for op in accepted_ops],
                    rejected_ops=rejected_ops,
                    before_blocking_count=before_count,
                    after_blocking_count=before_count,
                    before_codes=before_codes,
                    after_codes=before_codes,
                    resolved_codes=[],
                    new_codes=["sandbox.compile_error"],
                    status="reverted",
                    revert_reason=f"recompile_failed: {cand_err}",
                ))
                break

            cand_scenarios = run_scenario_trials(cand_compiled, source_path, layout_refresh_fn=layout_refresh_fn)
            after_failures = _collect_blocking_failures(cand_scenarios)
            after_count = len(after_failures)
            after_codes = sorted({f.code for f in after_failures})
            resolved_codes = sorted(set(before_codes) - set(after_codes))
            new_codes = sorted(set(after_codes) - set(before_codes))

            if after_count < before_count and not new_codes:
                current_ir = candidate_ir
                current_compiled = cand_compiled
                current_profile = cand_profile
                current_compile_err = None
                current_scenarios = cand_scenarios
                current_blocking = after_count
                rounds.append(RepairRoundAudit(
                    round_index=round_index,
                    source=source_used,
                    proposed_count=proposed_count,
                    accepted_ops=[op.model_dump(mode="json") for op in accepted_ops],
                    rejected_ops=rejected_ops,
                    before_blocking_count=before_count,
                    after_blocking_count=after_count,
                    before_codes=before_codes,
                    after_codes=after_codes,
                    resolved_codes=resolved_codes,
                    new_codes=[],
                    status="applied",
                ))
                if after_count == 0:
                    break
            else:
                reason = (
                    f"introduced_new_codes:{','.join(new_codes)}"
                    if new_codes else
                    f"no_strict_reduction:{before_count}->{after_count}"
                )
                rounds.append(RepairRoundAudit(
                    round_index=round_index,
                    source=source_used,
                    proposed_count=proposed_count,
                    accepted_ops=[op.model_dump(mode="json") for op in accepted_ops],
                    rejected_ops=rejected_ops,
                    before_blocking_count=before_count,
                    after_blocking_count=after_count,
                    before_codes=before_codes,
                    after_codes=after_codes,
                    resolved_codes=resolved_codes,
                    new_codes=new_codes,
                    status="reverted",
                    revert_reason=reason,
                ))
                break

        if current_blocking == 0:
            repair_status = "repaired"
        elif current_blocking < initial_blocking:
            repair_status = "partial_repair"
        else:
            repair_status = "unrepaired"

    report = SandboxRepairReport(
        repair_status=repair_status,
        rounds_executed=sum(1 for r in rounds if r.status in {"applied", "reverted"}),
        max_rounds=clamped_rounds,
        initial_scenarios=initial_scenarios,
        final_scenarios=current_scenarios,
        initial_blocking_count=initial_blocking,
        final_blocking_count=current_blocking,
        rounds=rounds,
        recommended_sample_placeholder_ids=recommended_placeholders,
        requires_teacher_confirmation=requires_teacher,
        visual_assist=visual_assist,
        gaps=[],
        final_ir=current_ir,
        final_template=current_compiled,
        final_compile_error=current_compile_err,
        layout_verification=_aggregate_layout_status(current_scenarios),
    )
    report.gaps = extract_capability_gaps(
        fact_bundle=bundle,
        semantic_ir=current_ir,
        admission_report=admission_report,
        sandbox_report=report,
        dual_source_conflicts=dual_source_conflicts,
    )
    return report


__all__ = [
    "AddCoverSlotOp",
    "AddInstructionRemovalOp",
    "ConfirmSamplePlaceholderOp",
    "GapRadarEntry",
    "IRPatchOp",
    "IRPatchProposal",
    "MAX_PATCH_OPS",
    "MAX_REPAIR_ROUNDS",
    "MAX_VISUAL_PAGES",
    "PageVisualAssistResult",
    "PageVisualHint",
    "PatchValidationResult",
    "RecordUnsupportedGapOp",
    "RejectedPatchOp",
    "RemoveCoverSlotOp",
    "RemoveInstructionRemovalOp",
    "RepairRoundAudit",
    "SandboxCheckFailure",
    "SandboxRepairReport",
    "ScenarioTrialResult",
    "SetCaptionPolicyOp",
    "SetChapterPolicyModeOp",
    "UnconfirmSamplePlaceholderOp",
    "apply_ir_patch",
    "build_sandbox_project",
    "extract_capability_gaps",
    "extract_page_visual_hints",
    "propose_deterministic_patch",
    "propose_llm_patch",
    "run_scenario_trials",
    "run_template_sandbox_repair",
    "validate_ir_patch",
]
