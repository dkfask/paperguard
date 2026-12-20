"""Regression tests for cover slot deduplication and mixed heading w:numPr handling."""
from __future__ import annotations

import copy
import io
import zipfile
from pathlib import Path

import pytest
from docx import Document
from docx.oxml import OxmlElement
from docx.shared import Pt
from lxml import etree

from app.core.extract.specification import extract_writing_specification
from app.core.extract.xml_utils import qn
from app.core.feature_flags import manuscript_import_enabled
from app.models.project import ParagraphBlock, ProjectSection, TableBlock, WritingProject
from app.models.template import MetaField, PaperTemplate
from app.services.digit_font_rules import numbering_font_error
from app.services.docx_output_check import inspect_docx_output
from app.services.import_template import extract_section_tree, import_template_styles
from app.services.master_docx_renderer import (
    _apply_semantic_cover_slots,
    _clone_archetype_title_paragraph,
    render_master_docx,
)
from app.services.office_layout import _read_toc
from app.services.semantic_ir_binding import _locations_overlap, resolve_semantic_cover_slots
from app.services.source_template_profile import (
    ConfirmWritingProfile,
    ProfileError,
    compile_profile,
    flatten,
    has_literal_heading_prefix,
    resolve_effective_headings,
)
from app.services.template_fact_bundle import build_template_fact_bundle
from app.services.template_llm_compiler import (
    CoverSlotIR,
    TemplateSemanticIR,
    _slugify_field_key,
    build_deterministic_fallback_ir,
)

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
NS = {"w": W_NS}


def _add_decimal_numbering(doc: Document, num_id: str = "95", abstract_id: str = "99") -> None:
    part = doc.part.numbering_part
    root = part.numbering_definitions._numbering
    abstract = etree.Element(qn("w:abstractNum"), {qn("w:abstractNumId"): abstract_id})
    for ilvl, fmt, text in (("0", "decimal", "%1"), ("1", "decimal", "%1.%2"), ("2", "decimal", "%1.%2.%3")):
        lvl = etree.SubElement(abstract, qn("w:lvl"), {qn("w:ilvl"): ilvl})
        etree.SubElement(lvl, qn("w:start"), {qn("w:val"): "1"})
        etree.SubElement(lvl, qn("w:numFmt"), {qn("w:val"): fmt})
        etree.SubElement(lvl, qn("w:lvlText"), {qn("w:val"): text})
        etree.SubElement(lvl, qn("w:lvlJc"), {qn("w:val"): "left"})
    root.insert(0, abstract)
    num = etree.SubElement(root, qn("w:num"), {qn("w:numId"): num_id})
    etree.SubElement(num, qn("w:abstractNumId"), {qn("w:val"): abstract_id})


def _set_num_pr(paragraph, num_id: str, ilvl: str = "1") -> None:
    ppr = paragraph._p.get_or_add_pPr()
    for old in ppr.findall(qn("w:numPr")):
        ppr.remove(old)
    num_pr = OxmlElement("w:numPr")
    il = OxmlElement("w:ilvl")
    il.set(qn("w:val"), ilvl)
    ni = OxmlElement("w:numId")
    ni.set(qn("w:val"), num_id)
    num_pr.append(il)
    num_pr.append(ni)
    ppr.append(num_pr)


def _active_num_pr(p) -> tuple[str | None, str | None] | None:
    np_el = p.find(f"{qn('w:pPr')}/{qn('w:numPr')}")
    if np_el is None:
        return None
    ni = np_el.find(qn("w:numId"))
    il = np_el.find(qn("w:ilvl"))
    val = ni.get(qn("w:val")) if ni is not None else None
    if val in (None, "0"):
        return None
    return (val, il.get(qn("w:val")) if il is not None else None)


def _meta_fields() -> list[MetaField]:
    return [
        MetaField(key="title", label="题目", required=False),
        MetaField(key="college", label="学院", required=False),
        MetaField(key="department", label="系别", required=False),
        MetaField(key="major", label="专业", required=False),
        MetaField(key="class_name", label="班级", required=False),
        MetaField(key="author", label="姓名", required=False),
        MetaField(key="student_id", label="学号", required=False),
        MetaField(key="advisor", label="指导教师", required=False),
        MetaField(key="date", label="日期", required=False),
    ]


def _compile(path: Path, *, semantic_ir=None, meta_fields=None, chapter_policy_mode="dynamic_archetype") -> PaperTemplate:
    tpl = PaperTemplate(
        id="tpl-test",
        name="测试母版",
        source_docx="local.docx",
        sections=extract_section_tree(path),
        styles=import_template_styles(path)["styles"],
        meta_fields=meta_fields if meta_fields is not None else _meta_fields(),
    )
    spec = extract_writing_specification(path)
    req = ConfirmWritingProfile(
        expected_specification_sha256=spec.specification_sha256,
        accept_recommended=True,
        remove_template_instructions=True,
        accept_new_object_defaults=True,
        semantic_ir=semantic_ir.model_dump(mode="json") if hasattr(semantic_ir, "model_dump") else semantic_ir,
        chapter_policy_mode=chapter_policy_mode,
    )
    return compile_profile(tpl, path, req, actor="test-actor")


def _build_mixed_heading_docx(tmp_path: Path, *, auto_majority: bool = False) -> Path:
    doc = Document()
    doc.styles["Normal"].font.size = Pt(12)
    _add_decimal_numbering(doc, num_id="95", abstract_id="99")

    cover = doc.add_table(rows=4, cols=2)
    for r, label in enumerate(("班    级：", "学生姓名：", "学生学号：", "密    级：")):
        cover.rows[r].cells[0].text = label
        cover.rows[r].cells[1].text = ""

    doc.add_heading("第1章 绪论", 1)
    doc.add_paragraph("绪论导语。")
    h1_1 = doc.add_heading("国内外现状", 2)
    _set_num_pr(h1_1, "95", "1")
    doc.add_paragraph("国内外现状示例正文。")
    h1_2 = doc.add_heading("本文主要内容", 2)
    _set_num_pr(h1_2, "95", "1")
    doc.add_paragraph("本文主要内容示例正文。")

    if auto_majority:
        h1_3 = doc.add_heading("研究意义", 2)
        _set_num_pr(h1_3, "95", "1")
        doc.add_paragraph("研究意义示例正文。")
        doc.add_heading("第2章 总结", 1)
        doc.add_heading("2.1 总结与展望", 2)
        doc.add_paragraph("总结示例正文。")
    else:
        doc.add_heading("第2章 关键技术", 1)
        doc.add_heading("2.1 感知技术", 2)
        doc.add_paragraph("感知技术示例正文。")
        doc.add_heading("2.2 网络技术", 2)
        doc.add_paragraph("网络技术示例正文。")
        doc.add_heading("第3章 系统分析", 1)
        doc.add_heading("3.1 系统功能分析", 2)
        doc.add_paragraph("功能分析示例正文。")
        doc.add_heading("3.1.1 数据采集功能", 3)
        doc.add_paragraph("数据采集示例正文。")

    doc.add_heading("参考文献", 1)
    doc.add_paragraph("[1] 示例文献。")

    path = tmp_path / ("mixed_auto_maj.docx" if auto_majority else "mixed_lit_maj.docx")
    doc.save(path)
    return path


# ---------------------------------------------------------------------------
# Hard invariant & small helpers
# ---------------------------------------------------------------------------


def test_manuscript_import_flag_remains_disabled():
    assert manuscript_import_enabled() is False


@pytest.mark.parametrize("label,expected", [
    ("班    级：", "class_name"),
    ("系    别：", "department"),
    ("系部：", "department"),
    ("学    院：", "college"),
    ("专    业：", "major"),
    ("学生姓名：", "author"),
    ("姓  名", "author"),
    ("学生学号：", "student_id"),
    ("学  号", "student_id"),
    ("指导教师：", "advisor"),
    ("指导老师：", "advisor"),
    ("提交日期：", "date"),
    ("学校名称：", "school"),
    ("论文题目：", "title"),
])
def test_slugify_field_key_normalizes_whitespace_and_colons(label: str, expected: str):
    assert _slugify_field_key(label) == expected


def test_slugify_field_key_unknown_label_hashes_consistently():
    k1 = _slugify_field_key("密    级：")
    k2 = _slugify_field_key("密级：")
    assert k1.startswith("field_")
    assert k1 == k2


def test_locations_overlap_normalizes_cell_and_trivial_indices():
    assert _locations_overlap(
        "/w:document/w:body/w:tbl[1]/w:tr[3]/w:tc[2]",
        "/w:document/w:body/w:tbl[1]/w:tr[3]/w:tc[2]/w:p",
    )
    assert _locations_overlap(
        "/w:document/w:body/w:tbl[1]/w:tr[3]/w:tc[2]/w:p[1]",
        "/w:document/w:body/w:tbl[1]/w:tr[3]/w:tc[2]/w:p",
    )
    assert not _locations_overlap(
        "/w:document/w:body/w:tbl[1]/w:tr[3]/w:tc[2]/w:p[1]",
        "/w:document/w:body/w:tbl[1]/w:tr[3]/w:tc[2]/w:p[2]",
    )
    assert not _locations_overlap(
        "/w:document/w:body/w:tbl[1]/w:tr[3]/w:tc[2]",
        "/w:document/w:body/w:tbl[1]/w:tr[4]/w:tc[2]/w:p",
    )


@pytest.mark.parametrize("title,expected", [
    ("2.1 感知技术", True),
    ("2.1感知技术", True),
    ("6.1系统测试的方法与工具", True),
    ("1.3 报告结构安排", True),
    ("3.1.1 数据采集功能", True),
    ("第1章 绪论与研究背景", True),
    ("第1章\u3000绪论", True),
    ("第六章 系统测试", True),
    ("A.1 附录节", True),
    ("1、背景", True),
    ("国内外现状", False),
    ("本文主要内容", False),
    ("报告结构安排", False),
    ("5G通信技术", False),
    ("2027年发展规划", False),
    ("参考文献", False),
])
def test_has_literal_heading_prefix(title: str, expected: bool):
    assert has_literal_heading_prefix(title) is expected


# ---------------------------------------------------------------------------
# Fix A: cover slot normalization, deduplication, and defensive guard
# ---------------------------------------------------------------------------


def test_cover_slot_dedup_keeps_rule_fields_and_extra_custom_slot(tmp_path):
    path = _build_mixed_heading_docx(tmp_path)
    raw = path.read_bytes()
    bundle = build_template_fact_bundle(raw)
    fallback_ir = build_deterministic_fallback_ir(bundle)

    keys = [s.field_key for s in fallback_ir.cover_slots]
    assert keys[:3] == ["class_name", "author", "student_id"]
    assert keys[3].startswith("field_")
    security_key = keys[3]

    # Even if an LLM/caller supplies a synthetic key on the same cell as rule-based
    # class_name, compile_profile must deduplicate it by XML location while keeping
    # the extra non-overlapping custom cover slot (密级).
    slot_class = fallback_ir.cover_slots[0].model_copy(update={"field_key": "field_8c2e1aa7c4"})
    ir = fallback_ir.model_copy(update={
        "cover_slots": [slot_class, *fallback_ir.cover_slots[1:]],
    })
    published = _compile(path, semantic_ir=ir)
    prof = published.source_execution

    rule_keys = {f["key"] for f in prof["fields"]}
    assert {"class_name", "author", "student_id"}.issubset(rule_keys)
    sem_slots = prof["semantic_cover_slots"]
    assert [s["field_key"] for s in sem_slots] == [security_key]

    meta = {
        "class_name": "物联2301",
        "author": "张三",
        "student_id": "20230001",
        security_key: "公开",
    }
    sections = [
        ProjectSection(
            key=s.key, type=s.type, title=s.title,
            paragraphs=[ParagraphBlock(id=f"p-{s.key}", text=f"{s.title} 正文。")],
        )
        for s in flatten(published.sections)
        if s.type.value != "toc"
    ]
    project = WritingProject(id="proj-cover", template_id=published.id, meta=meta, sections=sections)
    out = tmp_path / "cover_out.docx"
    render_master_docx(project, published, str(out), source_path=str(path))
    report = inspect_docx_output(out.read_bytes(), project, published, source_template_bytes=raw)
    assert report["status"] == "pass", [
        (c["rule"], c["object"], c.get("actual")) for c in report["checks"] if c["status"] != "pass"
    ]
    by_rule = {(c["rule"], c["object"]): c["status"] for c in report["checks"]}
    assert by_rule[("master.field_value", "class_name")] == "pass"
    assert by_rule[("master.field_value", "author")] == "pass"
    assert by_rule[("master.field_value", "student_id")] == "pass"
    assert by_rule[("master.semantic_cover_slot_filled", security_key)] == "pass"

    # Fail-closed: tampering the extra semantic cover slot must still fail verification.
    tampered_meta = {**meta, security_key: "机密"}
    tampered_proj = WritingProject(id="proj-cover", template_id=published.id, meta=tampered_meta, sections=sections)
    tampered_report = inspect_docx_output(out.read_bytes(), tampered_proj, published, source_template_bytes=raw)
    assert tampered_report["status"] == "fail"
    assert any(
        c["rule"] == "master.semantic_cover_slot_filled" and c["object"] == security_key and c["status"] == "fail"
        for c in tampered_report["checks"]
    )


def test_resolve_semantic_cover_slots_dedups_by_key_and_location(tmp_path):
    path = _build_mixed_heading_docx(tmp_path)
    bundle = build_template_fact_bundle(path.read_bytes())
    fallback_ir = build_deterministic_fallback_ir(bundle)
    # Force an overlapping key on a different cell and an overlapping cell with a synthetic key.
    s0 = fallback_ir.cover_slots[0].model_copy(update={"field_key": "field_deadbeef00"})
    s1 = fallback_ir.cover_slots[1]  # field_key="author"
    s3 = fallback_ir.cover_slots[3]  # extra 密级
    ir = fallback_ir.model_copy(update={"cover_slots": [s0, s1, s3]})

    class_node = bundle.node_index[s0.target_node_id]
    slots = resolve_semantic_cover_slots(
        ir, bundle,
        excluded_field_keys={"author"},
        excluded_locations={class_node.location + "/w:p"},
    )
    assert [s["target_node_id"] for s in slots] == [s3.target_node_id]


def test_apply_semantic_cover_slots_does_not_overwrite_existing_pg_field():
    root = etree.fromstring(f"""
        <w:document xmlns:w="{W_NS}">
          <w:body>
            <w:tbl>
              <w:tr>
                <w:tc>
                  <w:p>
                    <w:sdt>
                      <w:sdtPr><w:tag w:val="pg-field:class_name"/></w:sdtPr>
                      <w:sdtContent><w:r><w:t>物联2301</w:t></w:r></w:sdtContent>
                    </w:sdt>
                  </w:p>
                </w:tc>
              </w:tr>
            </w:tbl>
            <w:p>
              <w:sdt>
                <w:sdtPr><w:tag w:val="pg-field:author"/></w:sdtPr>
                <w:sdtContent><w:r><w:t>张三</w:t></w:r></w:sdtContent>
              </w:sdt>
            </w:p>
          </w:body>
        </w:document>
    """)
    profile = {
        "semantic_cover_slots": [
            {
                "field_key": "field_8c2e1aa7c4",
                "fill_mode": "cell_replace",
                "location": "/w:document/w:body/w:tbl[1]/w:tr[1]/w:tc[1]",
                "required": True,
            },
            {
                "field_key": "field_author_dup",
                "fill_mode": "after_colon",
                "location": "/w:document/w:body/w:p[1]",
                "required": True,
            },
        ],
    }
    _apply_semantic_cover_slots(root, NS, profile, {"field_8c2e1aa7c4": "覆盖值", "field_author_dup": "覆盖作者"})
    tags = [el.get(qn("w:val")) for el in root.xpath(".//w:sdtPr/w:tag", namespaces=NS)]
    assert tags == ["pg-field:class_name", "pg-field:author"]
    texts = [el.text for el in root.xpath(".//w:sdtContent//w:t", namespaces=NS)]
    assert texts == ["物联2301", "张三"]


# ---------------------------------------------------------------------------
# Fix B: mixed auto-numbered + literal-numbered headings in dynamic mode
# ---------------------------------------------------------------------------


def test_mixed_literal_majority_dynamic_case_b_preserves_ch1_and_prevents_double_numpr(tmp_path):
    path = _build_mixed_heading_docx(tmp_path, auto_majority=False)
    raw = path.read_bytes()
    published = _compile(path)
    prof = published.source_execution
    h2_arch = prof["chapter_policy"]["archetypes"]["heading2"]

    assert h2_arch["numbering"]["automatic"] is False
    assert h2_arch["numbering"]["mixed"] is True
    assert h2_arch["numbering"]["auto_num_id"] == "95"
    assert len(h2_arch["numbering"]["automatic_keys"]) == 2
    assert len(h2_arch["numbering"]["literal_keys"]) == 3
    # Literal-safe sample picked instead of ch1_1.
    assert h2_arch["sample_key"] not in h2_arch["numbering"]["automatic_keys"]

    sections = []
    for s in flatten(published.sections):
        if s.type.value == "toc":
            continue
        title = "第1章 绪论与研究背景" if s.key == "ch1" else s.title
        paras = [ParagraphBlock(id=f"p-{s.key}", text=f"{title} 正文内容。")]
        sections.append(ProjectSection(key=s.key, type=s.type, title=title, paragraphs=paras))
        if s.title == "本文主要内容":
            sections.append(ProjectSection(
                key="ch1_3_uat", type="heading2", title="1.3 报告结构安排",
                paragraphs=[
                    ParagraphBlock(id="p-ch1_3-1", text="结构如下表所示。"),
                    ParagraphBlock(
                        id="tbl-ch1_3-1", type="table",
                        table=TableBlock(
                            rows=3, cols=3, caption="报告结构一览表",
                            cells=[
                                ["章节", "主题", "页数"],
                                ["第1章", "绪论", "3"],
                                ["第2章", "关键技术", "5"],
                            ],
                        ),
                    ),
                ],
            ))
    meta = {"class_name": "物联2301", "author": "张三", "student_id": "20230001"}
    project = WritingProject(id="proj-caseb", template_id=published.id, meta=meta, sections=sections)
    out = tmp_path / "caseb_out.docx"
    render_master_docx(project, published, str(out), source_path=str(path))
    out_bytes = out.read_bytes()

    report = inspect_docx_output(out_bytes, project, published, source_template_bytes=raw)
    assert report["status"] == "pass", [
        (c["rule"], c["object"], c.get("actual")) for c in report["checks"] if c["status"] != "pass"
    ]

    with zipfile.ZipFile(out) as z:
        root = etree.fromstring(z.read("word/document.xml"))
    seen: dict[str, tuple[str | None, str | None] | None] = {}
    for p in root.findall(f".//{qn('w:body')}/{qn('w:p')}"):
        if any((bm.get(qn("w:name")) or "").startswith("PGH") for bm in p.findall(qn("w:bookmarkStart"))):
            text = "".join(t.text or "" for t in p.findall(f".//{qn('w:t')}"))
            seen[text] = _active_num_pr(p)

    assert seen["国内外现状"] == ("95", "1")
    assert seen["本文主要内容"] == ("95", "1")
    assert seen["第1章 绪论与研究背景"] is None
    assert seen["1.3 报告结构安排"] is None
    assert seen["2.1 感知技术"] is None
    assert seen["2.2 网络技术"] is None
    assert seen["3.1 系统功能分析"] is None
    assert seen["3.1.1 数据采集功能"] is None


def test_mixed_auto_majority_preserves_existing_literal_and_suppresses_renamed_literal(tmp_path):
    path = _build_mixed_heading_docx(tmp_path, auto_majority=True)
    raw = path.read_bytes()
    published = _compile(path)
    prof = published.source_execution
    h2_arch = prof["chapter_policy"]["archetypes"]["heading2"]

    assert h2_arch["numbering"]["automatic"] is True
    assert h2_arch["numbering"]["mixed"] is True
    assert len(h2_arch["numbering"]["automatic_keys"]) == 3
    assert len(h2_arch["numbering"]["literal_keys"]) == 1

    sections = []
    for s in flatten(published.sections):
        if s.type.value == "toc":
            continue
        # Rename an existing auto H2 to carry a literal prefix -> numPr must be suppressed!
        title = "1.1 国内外现状新标题" if s.title == "国内外现状" else s.title
        sections.append(ProjectSection(
            key=s.key, type=s.type, title=title,
            paragraphs=[ParagraphBlock(id=f"p-{s.key}", text=f"{title} 正文。")],
        ))
        if s.title == "2.1 总结与展望":
            sections.append(ProjectSection(key="new_lit", type="heading2", title="2.2 后续工作",
                                           paragraphs=[ParagraphBlock(id="p-nl", text="正文。")]))
            sections.append(ProjectSection(key="new_plain", type="heading2", title="补充讨论",
                                           paragraphs=[ParagraphBlock(id="p-np", text="正文。")]))
    project = WritingProject(id="proj-am", template_id=published.id, meta={}, sections=sections)
    out = tmp_path / "auto_maj_out.docx"
    render_master_docx(project, published, str(out), source_path=str(path))
    report = inspect_docx_output(out.read_bytes(), project, published, source_template_bytes=raw)
    assert report["status"] == "pass", [
        (c["rule"], c["object"], c.get("actual")) for c in report["checks"] if c["status"] != "pass"
    ]

    with zipfile.ZipFile(out) as z:
        root = etree.fromstring(z.read("word/document.xml"))
    seen = {}
    for p in root.findall(f".//{qn('w:body')}/{qn('w:p')}"):
        if any((bm.get(qn("w:name")) or "").startswith("PGH") for bm in p.findall(qn("w:bookmarkStart"))):
            text = "".join(t.text or "" for t in p.findall(f".//{qn('w:t')}"))
            seen[text] = _active_num_pr(p)

    assert seen["1.1 国内外现状新标题"] is None
    assert seen["本文主要内容"] == ("95", "1")
    assert seen["研究意义"] == ("95", "1")
    assert seen["2.1 总结与展望"] is None
    assert seen["2.2 后续工作"] is None
    assert seen["补充讨论"] == ("95", "1")


def test_clone_archetype_suppresses_style_inherited_numpr_with_numid_zero():
    styles_root = etree.fromstring(f"""
        <w:styles xmlns:w="{W_NS}">
          <w:style w:type="paragraph" w:styleId="BaseH">
            <w:pPr>
              <w:numPr><w:ilvl w:val="1"/><w:numId w:val="9"/></w:numPr>
            </w:pPr>
          </w:style>
          <w:style w:type="paragraph" w:styleId="Heading2">
            <w:basedOn w:val="BaseH"/>
          </w:style>
        </w:styles>
    """)
    sample = etree.fromstring(f"""
        <w:p xmlns:w="{W_NS}">
          <w:pPr>
            <w:pStyle w:val="Heading2"/>
            <w:rPr><w:b/></w:rPr>
          </w:pPr>
          <w:r><w:t>2.1 感知技术</w:t></w:r>
        </w:p>
    """)
    rendered = _clone_archetype_title_paragraph(
        sample, "2.1 感知技术", {}, False, styles_root=styles_root,
    )
    ppr = rendered.find(qn("w:pPr"))
    tags = [c.tag for c in ppr]
    assert tags.index(qn("w:numPr")) < tags.index(qn("w:rPr"))
    num_id = ppr.find(f"{qn('w:numPr')}/{qn('w:numId')}")
    assert num_id is not None and num_id.get(qn("w:val")) == "0"
    assert numbering_font_error(rendered, None, styles_root, "Times New Roman") == ""


def test_read_toc_accepts_clean_mixed_headings_and_rejects_double_numbered(tmp_path):
    def _write_toc_docx(name: str, rows: list[tuple[str, str, str]]) -> Path:
        doc = Document()
        for style_name, label, page in rows:
            p = doc.add_paragraph(style=style_name)
            r1 = p.add_run(label)
            r1.text = label
            p.add_run("\t" + page)
        out = tmp_path / name
        doc.save(out)
        return out

    profile = {
        "toc_style_ids": ["TOC1", "TOC2"],
        "toc_style_by_level": {"1": "TOC1", "2": "TOC2"},
        "toc_entries": [],
        "headings": [
            {"key": "ch1", "kind": "heading1", "title": "第1章 绪论", "index": 0, "bookmark_name": "PGH1",
             "properties": {}, "title_properties": {}, "separator_properties": {}, "title_style_id": "1"},
            {"key": "ch1_1", "kind": "heading2", "title": "国内外现状", "index": 1, "bookmark_name": "PGH2",
             "properties": {}, "title_properties": {}, "separator_properties": {}, "title_style_id": "2"},
            {"key": "ch1_2", "kind": "heading2", "title": "本文主要内容", "index": 2, "bookmark_name": "PGH3",
             "properties": {}, "title_properties": {}, "separator_properties": {}, "title_style_id": "2"},
            {"key": "ch2", "kind": "heading1", "title": "第2章 关键技术", "index": 3, "bookmark_name": "PGH4",
             "properties": {}, "title_properties": {}, "separator_properties": {}, "title_style_id": "1"},
            {"key": "ch2_1", "kind": "heading2", "title": "2.1 感知技术", "index": 4, "bookmark_name": "PGH5",
             "properties": {}, "title_properties": {}, "separator_properties": {}, "title_style_id": "2"},
        ],
        "chapter_policy": {
            "mode": "dynamic_archetype",
            "archetypes": {
                "heading1": {
                    "sample_key": "ch1", "title_style_id": "1",
                    "properties": {}, "title_properties": {}, "separator_properties": {},
                    "numbering": {"automatic": False, "num_id": None},
                },
                "heading2": {
                    "sample_key": "ch2_1", "title_style_id": "2",
                    "properties": {}, "title_properties": {}, "separator_properties": {},
                    "numbering": {
                        "automatic": False, "num_id": None, "mixed": True,
                        "auto_num_id": "5", "automatic_keys": ["ch1_1", "ch1_2"], "literal_keys": ["ch2_1"],
                    },
                },
            },
        },
    }
    project = WritingProject(
        id="proj-toc", template_id="tpl-toc", meta={},
        sections=[
            ProjectSection(key="ch1", type="heading1", title="第1章 绪论与研究背景", paragraphs=[]),
            ProjectSection(key="ch1_1", type="heading2", title="国内外现状", paragraphs=[]),
            ProjectSection(key="ch1_2", type="heading2", title="本文主要内容", paragraphs=[]),
            ProjectSection(key="ch1_3_uat", type="heading2", title="1.3 报告结构安排", paragraphs=[]),
            ProjectSection(key="ch2", type="heading1", title="第2章 关键技术", paragraphs=[]),
            ProjectSection(key="ch2_1", type="heading2", title="2.1 感知技术", paragraphs=[]),
        ],
    )
    eff_h, edited = resolve_effective_headings(profile, project)
    assert edited is True
    by_key = {h["key"]: h for h in eff_h}
    assert by_key["ch1_1"]["numbering"]["automatic"] is True
    assert by_key["ch1_2"]["numbering"]["automatic"] is True
    assert by_key["ch1_3_uat"]["numbering"]["automatic"] is False
    assert by_key["ch2_1"]["numbering"]["automatic"] is False

    # Build clean TOC docx with matching style IDs directly.
    def _toc_zip(name: str, entries: list[tuple[str, str, str]]) -> Path:
        rows_xml = "".join(
            f'<w:p><w:pPr><w:pStyle w:val="{sid}"/></w:pPr>'
            f'<w:r><w:t>{label}</w:t></w:r><w:r><w:t>{page}</w:t></w:r></w:p>'
            for sid, label, page in entries
        )
        out = tmp_path / name
        with zipfile.ZipFile(out, "w") as z:
            z.writestr("word/document.xml", f'<w:document xmlns:w="{W_NS}"><w:body>{rows_xml}</w:body></w:document>')
            z.writestr("word/styles.xml", f"""
                <w:styles xmlns:w="{W_NS}">
                  <w:style w:type="paragraph" w:styleId="TOC1"><w:name w:val="toc 1"/></w:style>
                  <w:style w:type="paragraph" w:styleId="TOC2"><w:name w:val="toc 2"/></w:style>
                </w:styles>
            """)
        return out

    clean = _toc_zip("clean_toc.docx", [
        ("TOC1", "第1章 绪论与研究背景", "1"),
        ("TOC2", "1.1 国内外现状", "1"),
        ("TOC2", "1.2 本文主要内容", "2"),
        ("TOC2", "1.3 报告结构安排", "2"),
        ("TOC1", "第2章 关键技术", "3"),
        ("TOC2", "2.1 感知技术", "3"),
    ])
    parsed_rows, _ = _read_toc(clean, profile, project)
    assert [r["key"] for r in parsed_rows] == ["ch1", "ch1_1", "ch1_2", "ch1_3_uat", "ch2", "ch2_1"]

    double_numbered = _toc_zip("bad_toc.docx", [
        ("TOC1", "第1章 绪论与研究背景", "1"),
        ("TOC2", "1.1 国内外现状", "1"),
        ("TOC2", "1.2 本文主要内容", "2"),
        ("TOC2", "1.3 报告结构安排", "2"),
        ("TOC1", "第2章 关键技术", "3"),
        ("TOC2", "1.4 2.1 感知技术", "3"),
    ])
    with pytest.raises(ProfileError, match="未确认的章节"):
        _read_toc(double_numbered, profile, project)
