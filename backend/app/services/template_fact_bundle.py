"""Deterministic OOXML fact probe for template source files.

Extracts objective, source-bound facts from a master DOCX (paragraphs, table
cells, textboxes, comments, sample-placeholder candidates, and document-level
topology) without ever modifying the uploaded bytes. The resulting
``TemplateFactBundle`` is the only input the LLM Semantic Compiler
(``template_llm_compiler.py``) is allowed to reason over; every judgement
(is this a cover slot? should this be removed?) belongs to that later layer,
never to this one.
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import zipfile
from typing import Any, Literal

from docx import Document as DocxDocument
from lxml import etree
from pydantic import BaseModel, ConfigDict, Field

from app.core.extract.effective_format import EffectiveFormatResolver, location, on
from app.core.extract.specification import _heading, _instruction, _text as _paragraph_text
from app.core.extract.xml_utils import NS, load_part, qn
from app.services import sample_placeholders, table_borders, upload_security

_NS = {**NS, "a": "http://schemas.openxmlformats.org/drawingml/2006/main"}
_DEFAULT_MAX_BODY_PREVIEW_CHARS = 160
_DEFAULT_MAX_TOTAL_CHARS = 24000
_DIGIT_FONT_HINT_RE = re.compile(
    r"数字.{0,24}(?:字体|采用|使用|times\s*new\s*roman|arial|宋体|黑体|仿宋|楷体)|"
    r"(?:times\s*new\s*roman|arial|宋体|黑体|仿宋|楷体).{0,24}数字",
    re.IGNORECASE,
)
_NON_INSTRUCTION_COLORS = {"", "AUTO", "000000"}


class FactNode(BaseModel):
    """One addressable OOXML fact. Purely observational, never a judgement."""

    model_config = ConfigDict(extra="forbid")

    node_id: str
    kind: Literal[
        "paragraph", "table_cell", "callout", "comment", "placeholder", "section",
    ]
    part: str = "word/document.xml"
    location: str = ""
    paragraph_index: int | None = None
    style_id: str = ""
    style_name: str = ""
    text: str = ""
    font_summary: dict[str, Any] = Field(default_factory=dict)
    is_heading_candidate: bool = False
    has_color_run: bool = False
    run_colors: list[str] = Field(default_factory=list)
    has_field: bool = False
    has_toc_field: bool = False
    table_index: int | None = None
    row_index: int | None = None
    col_index: int | None = None
    row_span: int = 1
    col_span: int = 1
    border_summary: dict[str, Any] = Field(default_factory=dict)
    before_first_heading: bool = False
    details: dict[str, Any] = Field(default_factory=dict)


class TemplateTopology(BaseModel):
    model_config = ConfigDict(extra="forbid")

    has_toc_field: bool = False
    section_count: int = 0
    has_odd_even_headers: bool = False
    has_different_first_page: bool = False
    footer_summaries: list[str] = Field(default_factory=list)
    style_inventory: list[str] = Field(default_factory=list)
    existing_digit_font_hints: list[str] = Field(default_factory=list)


class TemplateFactBundle(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: str = "template-fact-bundle/1"
    source_sha256: str
    nodes: list[FactNode] = Field(default_factory=list)
    topology: TemplateTopology = Field(default_factory=TemplateTopology)
    truncated: bool = False
    total_chars: int = 0

    @property
    def node_index(self) -> dict[str, FactNode]:
        """Deterministic node_id -> FactNode lookup for grounding validation."""
        return {node.node_id: node for node in self.nodes}

    def to_prompt_payload(self) -> dict[str, Any]:
        """Sanitized, compact JSON-serializable dict suitable for LLM input."""
        return self.model_dump(mode="json", exclude_defaults=True)


def _run_colors(runs: list[dict]) -> list[str]:
    colors: list[str] = []
    for run in runs:
        color = str(run.get("properties", {}).get("font.color", "")).upper()
        if color and color not in colors:
            colors.append(color)
    return colors


def _has_instruction_color(colors: list[str]) -> bool:
    return any(color.upper() not in _NON_INSTRUCTION_COLORS for color in colors)


def _font_summary(props: dict[str, Any]) -> dict[str, Any]:
    keys = ("font.eastAsia", "font.ascii", "font.size", "font.bold", "font.italic",
            "font.color", "font.underline", "paragraph.align")
    return {key: props[key] for key in keys if key in props}


def _paragraph_has_field(paragraph: etree._Element, *, toc_only: bool = False) -> bool:
    for instr in paragraph.iter(qn("w:instrText")):
        text = (instr.text or "").strip().upper()
        if not text:
            continue
        if not toc_only or text.startswith("TOC"):
            return True
    return False


def _cell_text(tc: etree._Element) -> str:
    return "".join(t.text or "" for t in tc.findall(f".//{qn('w:t')}")).strip()


def _cell_span(tbl: etree._Element, row_index: int, col_index: int, tc: etree._Element) -> tuple[int, int]:
    tc_pr = tc.find(qn("w:tcPr"))
    span_el = tc_pr.find(qn("w:gridSpan")) if tc_pr is not None else None
    col_span = int(span_el.get(qn("w:val"), "1")) if span_el is not None else 1
    vmerge = tc_pr.find(qn("w:vMerge")) if tc_pr is not None else None
    row_span = 1
    if vmerge is not None and vmerge.get(qn("w:val"), "continue") == "restart":
        rows = tbl.findall(qn("w:tr"))
        for next_tr in rows[row_index + 1:]:
            next_cells = next_tr.findall(qn("w:tc"))
            if col_index >= len(next_cells):
                break
            next_pr = next_cells[col_index].find(qn("w:tcPr"))
            next_merge = next_pr.find(qn("w:vMerge")) if next_pr is not None else None
            if next_merge is None or next_merge.get(qn("w:val"), "continue") != "continue":
                break
            row_span += 1
    return row_span, col_span


def _paragraph_node(
    p: etree._Element, index: int, resolver: EffectiveFormatResolver,
    max_chars: int, *, before_first_heading: bool,
) -> FactNode:
    props, _sources, runs, style_id = resolver.paragraph(p)
    text = _paragraph_text(p)
    heading_level = _heading(p, style_id, resolver, text)
    colors = _run_colors(runs)
    return FactNode(
        node_id=f"p:{index}", kind="paragraph", location=location(p), paragraph_index=index,
        style_id=style_id, style_name=resolver.style_name(style_id), text=text[:max_chars],
        font_summary=_font_summary(props), is_heading_candidate=bool(heading_level),
        has_color_run=_has_instruction_color(colors), run_colors=colors,
        has_field=_paragraph_has_field(p), has_toc_field=_paragraph_has_field(p, toc_only=True),
        before_first_heading=before_first_heading,
        details={"heading_level": heading_level, "is_instruction_hint": _instruction(text)},
    )


def _table_nodes(
    tbl: etree._Element, table_index: int, pydocx_table: Any, max_chars: int,
    *, before_first_heading: bool,
) -> list[FactNode]:
    try:
        border_summary = table_borders.observe_table_borders(pydocx_table) or {}
        policy = ("three_line" if border_summary.get("policy") == "three_line"
                  else ("uniform" if border_summary else "unspecified"))
    except ValueError as exc:
        border_summary = {"error": str(exc)}
        policy = "mixed_preserve_cover"

    nodes: list[FactNode] = []
    rows = tbl.findall(qn("w:tr"))
    for row_index, tr in enumerate(rows):
        for col_index, tc in enumerate(tr.findall(qn("w:tc"))):
            row_span, col_span = _cell_span(tbl, row_index, col_index, tc)
            nodes.append(FactNode(
                node_id=f"tbl:{table_index}:r{row_index}:c{col_index}", kind="table_cell",
                location=location(tc), table_index=table_index, row_index=row_index,
                col_index=col_index, row_span=row_span, col_span=col_span,
                text=_cell_text(tc)[:max_chars], before_first_heading=before_first_heading,
                border_summary=border_summary, details={"table_border_policy": policy},
            ))
    return nodes


def _topology(archive: zipfile.ZipFile, document: etree._Element, resolver: EffectiveFormatResolver) -> TemplateTopology:
    has_toc = any(
        (instr.text or "").strip().upper().startswith("TOC")
        for instr in document.iter(qn("w:instrText"))
    )
    sections = document.findall(f".//{qn('w:sectPr')}")
    has_different_first_page = any(section.find(qn("w:titlePg")) is not None for section in sections)
    settings = load_part(archive, "word/settings.xml")
    has_odd_even = on(settings.find(qn("w:evenAndOddHeaders"))) if settings is not None else False

    footer_summaries: list[str] = []
    for name in sorted(n for n in archive.namelist() if re.fullmatch(r"word/footer\d*\.xml", n)):
        footer_root = load_part(archive, name)
        if footer_root is None:
            continue
        text = " ".join(
            "".join(t.text or "" for t in p.findall(f".//{qn('w:t')}")).strip()
            for p in footer_root.findall(f".//{qn('w:p')}")
        ).strip()
        if text:
            footer_summaries.append(text[:160])

    style_names: set[str] = set()
    for style in resolver.styles.values():
        name_el = style.find(qn("w:name"))
        if name_el is not None and name_el.get(qn("w:val")):
            style_names.add(name_el.get(qn("w:val")))

    digit_hints: list[str] = []
    for p in document.findall(f".//{qn('w:p')}"):
        text = _paragraph_text(p)
        if text and _DIGIT_FONT_HINT_RE.search(text):
            digit_hints.append(text.strip()[:160])

    return TemplateTopology(
        has_toc_field=has_toc, section_count=len(sections), has_odd_even_headers=has_odd_even,
        has_different_first_page=has_different_first_page, footer_summaries=footer_summaries,
        style_inventory=sorted(style_names), existing_digit_font_hints=digit_hints,
    )


def _enforce_budget(nodes: list[FactNode], max_total_chars: int) -> bool:
    """Shrink verbose, non-critical body paragraph text first to fit the budget.

    Heading candidates, table cells, callouts, comments, placeholders, and any
    paragraph carrying a colored run or a field are never shrunk here: those
    are exactly the structural/instructional nodes the compiler must see
    intact. Only ordinary example body prose is truncated further.
    """
    if sum(len(node.text) for node in nodes) <= max_total_chars:
        return False
    protected_kinds = {"table_cell", "callout", "comment", "placeholder"}
    candidates = sorted(
        (node for node in nodes if node.kind not in protected_kinds
         and not node.is_heading_candidate and not node.has_color_run and not node.has_field),
        key=lambda node: len(node.text), reverse=True,
    )
    for node in candidates:
        if sum(len(n.text) for n in nodes) <= max_total_chars:
            break
        node.text = node.text[:40] + ("…" if len(node.text) > 40 else "")
    return True


def build_template_fact_bundle(
    docx_bytes: bytes,
    *,
    max_body_preview_chars: int = _DEFAULT_MAX_BODY_PREVIEW_CHARS,
    max_total_chars: int = _DEFAULT_MAX_TOTAL_CHARS,
) -> TemplateFactBundle:
    """Build a deterministic, source-bound fact probe over ``docx_bytes``.

    Never mutates the input bytes. Raises ``ValueError`` for an unsafe or
    unreadable package, the same failure mode as the existing extractors.
    """
    upload_security.validate_docx_bytes(docx_bytes)
    source_sha256 = hashlib.sha256(docx_bytes).hexdigest()
    nodes: list[FactNode] = []
    pydocx = DocxDocument(io.BytesIO(docx_bytes))
    pydocx_tables = list(pydocx.tables)

    with zipfile.ZipFile(io.BytesIO(docx_bytes)) as archive:
        document = load_part(archive, "word/document.xml")
        if document is None:
            raise ValueError("模板缺少 word/document.xml")
        resolver = EffectiveFormatResolver(
            load_part(archive, "word/styles.xml"),
            load_part(archive, "word/theme/theme1.xml"),
            load_part(archive, "word/settings.xml"),
        )
        body = document.find(qn("w:body"))
        if body is None:
            raise ValueError("模板缺少正文 body")

        first_heading_seen = False
        paragraph_index = 0
        table_index = 0
        for child in body:
            if child.tag == qn("w:p"):
                node = _paragraph_node(child, paragraph_index, resolver, max_body_preview_chars,
                                        before_first_heading=not first_heading_seen)
                nodes.append(node)
                if node.is_heading_candidate:
                    first_heading_seen = True
                paragraph_index += 1
            elif child.tag == qn("w:tbl"):
                pydocx_table = pydocx_tables[table_index] if table_index < len(pydocx_tables) else None
                if pydocx_table is not None:
                    nodes.extend(_table_nodes(child, table_index, pydocx_table, max_body_preview_chars,
                                               before_first_heading=not first_heading_seen))
                table_index += 1

        callout_index = 0
        for txbx in document.iter(qn("w:txbxContent")):
            text = "".join(t.text or "" for t in txbx.findall(f".//{qn('w:t')}")).strip()
            if not text:
                continue
            nodes.append(FactNode(
                node_id=f"callout:{callout_index}", kind="callout", location=location(txbx),
                text=text[:max_body_preview_chars],
            ))
            callout_index += 1

        comments_root = load_part(archive, "word/comments.xml")
        if comments_root is not None:
            for comment in comments_root.findall(qn("w:comment")):
                comment_id = comment.get(qn("w:id"), "")
                text = "".join(t.text or "" for t in comment.findall(f".//{qn('w:t')}")).strip()
                nodes.append(FactNode(
                    node_id=f"comment:{comment_id}", kind="comment", part="word/comments.xml",
                    location=location(comment), text=text[:max_body_preview_chars],
                ))

        for candidate in sample_placeholders.detect_sample_placeholder_candidates(docx_bytes):
            nodes.append(FactNode(
                node_id=candidate["node_id"], kind="placeholder", part=candidate["part"],
                location=candidate["location"], paragraph_index=candidate.get("paragraph_index"),
                text=candidate.get("preview", ""), details=dict(candidate),
            ))

        topology = _topology(archive, document, resolver)

    truncated = _enforce_budget(nodes, max_total_chars)
    total_chars = sum(len(node.text) + len(json.dumps(node.details, ensure_ascii=False)) for node in nodes)
    return TemplateFactBundle(
        source_sha256=source_sha256, nodes=nodes, topology=topology,
        truncated=truncated, total_chars=total_chars,
    )
