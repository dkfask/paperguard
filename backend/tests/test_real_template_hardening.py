"""Regression tests for real-template hardening fixes (synthetic OOXML fixtures only)."""
from __future__ import annotations

import copy
import io
import uuid
import zipfile

import pytest
from docx import Document
from docx.oxml import OxmlElement
from docx.shared import Pt, RGBColor
from lxml import etree

from app.core.extract.specification import extract_writing_specification, is_declaration_heading
from app.core.extract.xml_utils import qn
from app.core.feature_flags import manuscript_import_enabled
from app.models.project import ParagraphBlock, ProjectSection, WritingProject
from app.models.template import PaperTemplate, SectionType
from app.services.docx_output_check import inspect_docx_output
from app.services.import_template import extract_section_tree, import_template_styles
from app.services.master_docx_renderer import _place_dynamic_body_headings, render_master_docx
from app.services.page_number_policy import apply_page_number_sections
from app.services.source_template_profile import (
    ConfirmWritingProfile,
    ProfileError,
    analyze_body_span_sections,
    compile_profile,
    flatten,
    verify_profile,
)
from app.services.template_dual_source import detect_spec_vs_master_conflicts
from app.services.template_fact_bundle import build_template_fact_bundle
from app.services.template_llm_compiler import (
    InstructionRemovalIR,
    TeacherConflictIR,
    TemplateSemanticIR,
    build_deterministic_fallback_ir,
)
from app.services.template_package_inventory import inventory_template_package

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
HDR_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/header"
FTR_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/footer"
HDR_CT = "application/vnd.openxmlformats-officedocument.wordprocessingml.header+xml"
FTR_CT = "application/vnd.openxmlformats-officedocument.wordprocessingml.footer+xml"


def _header_xml(text: str) -> bytes:
    return (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:hdr xmlns:w="{W_NS}"><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:hdr>'
    ).encode("utf-8")


def _footer_page_xml(cached: str, instr: str = " PAGE ") -> bytes:
    return (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:ftr xmlns:w="{W_NS}"><w:p>'
        f'<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
        f'<w:r><w:instrText xml:space="preserve">{instr}</w:instrText></w:r>'
        f'<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
        f'<w:r><w:t>{cached}</w:t></w:r>'
        f'<w:r><w:fldChar w:fldCharType="end"/></w:r>'
        f'</w:p></w:ftr>'
    ).encode("utf-8")


def _footer_blank_xml() -> bytes:
    return (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:ftr xmlns:w="{W_NS}"><w:p/></w:ftr>'
    ).encode("utf-8")


def _add_sect_break(
    doc: Document,
    *,
    pg_size=(11906, 16838),
    orient: str | None = None,
    margins=(1418, 1418, 1418, 1418, 851, 992, 0),
    sec_type: str | None = None,
    pg_num: dict[str, str] | None = None,
    title_pg: bool = False,
    cols: dict[str, str] | None = None,
    header_rid: str | None = None,
    footer_rid: str | None = None,
):
    p = doc.add_paragraph("")
    ppr = p._p.get_or_add_pPr()
    sp = OxmlElement("w:sectPr")
    if header_rid:
        hr = OxmlElement("w:headerReference")
        hr.set(qn("w:type"), "default")
        hr.set(qn("r:id"), header_rid)
        sp.append(hr)
    if footer_rid:
        fr = OxmlElement("w:footerReference")
        fr.set(qn("w:type"), "default")
        fr.set(qn("r:id"), footer_rid)
        sp.append(fr)
    if sec_type:
        st = OxmlElement("w:type")
        st.set(qn("w:val"), sec_type)
        sp.append(st)
    sz = OxmlElement("w:pgSz")
    sz.set(qn("w:w"), str(pg_size[0]))
    sz.set(qn("w:h"), str(pg_size[1]))
    if orient:
        sz.set(qn("w:orient"), orient)
    sp.append(sz)
    mar = OxmlElement("w:pgMar")
    for k, v in zip(("top", "right", "bottom", "left", "header", "footer", "gutter"), margins):
        mar.set(qn(f"w:{k}"), str(v))
    sp.append(mar)
    if pg_num is not None:
        pn = OxmlElement("w:pgNumType")
        for k, v in pg_num.items():
            pn.set(qn(f"w:{k}"), str(v))
        sp.append(pn)
    cl = OxmlElement("w:cols")
    for k, v in (cols or {"space": "720"}).items():
        cl.set(qn(f"w:{k}"), str(v))
    sp.append(cl)
    if title_pg:
        sp.append(OxmlElement("w:titlePg"))
    ppr.append(sp)
    return p


def _inject_parts(docx_bytes: bytes, parts: dict[str, tuple[str, str, str, bytes]]) -> bytes:
    """Inject header/footer parts and register rels + content types.

    parts: {rid: (part_name, rel_type, content_type, xml_bytes)}
    """
    buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(docx_bytes), "r") as zin:
        items = {name: zin.read(name) for name in zin.namelist()}
    rels_root = etree.fromstring(items["word/_rels/document.xml.rels"])
    ct_root = etree.fromstring(items["[Content_Types].xml"])
    for rid, (part_name, rel_type, content_type, payload) in parts.items():
        items[part_name] = payload
        rel = etree.SubElement(rels_root, f"{{{REL_NS}}}Relationship")
        rel.set("Id", rid)
        rel.set("Type", rel_type)
        rel.set("Target", part_name.removeprefix("word/"))
        ov = etree.SubElement(ct_root, f"{{{CT_NS}}}Override")
        ov.set("PartName", "/" + part_name)
        ov.set("ContentType", content_type)
    items["word/_rels/document.xml.rels"] = etree.tostring(rels_root, xml_declaration=True, encoding="UTF-8", standalone=True)
    items["[Content_Types].xml"] = etree.tostring(ct_root, xml_declaration=True, encoding="UTF-8", standalone=True)
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zout:
        for name, data in items.items():
            zout.writestr(name, data)
    return buf.getvalue()


def _configure_final_sect_pr(doc: Document, *, pg_size=(11906, 16838), margins=(1418, 1418, 1418, 1418, 851, 992, 0),
                             cols=None, header_rid=None, footer_rid=None):
    sp = doc.element.body.find(qn("w:sectPr"))
    for child in list(sp):
        sp.remove(child)
    if header_rid:
        hr = OxmlElement("w:headerReference")
        hr.set(qn("w:type"), "default")
        hr.set(qn("r:id"), header_rid)
        sp.append(hr)
    if footer_rid:
        fr = OxmlElement("w:footerReference")
        fr.set(qn("w:type"), "default")
        fr.set(qn("r:id"), footer_rid)
        sp.append(fr)
    sz = OxmlElement("w:pgSz")
    sz.set(qn("w:w"), str(pg_size[0]))
    sz.set(qn("w:h"), str(pg_size[1]))
    sp.append(sz)
    mar = OxmlElement("w:pgMar")
    for k, v in zip(("top", "right", "bottom", "left", "header", "footer", "gutter"), margins):
        mar.set(qn(f"w:{k}"), str(v))
    sp.append(mar)
    cl = OxmlElement("w:cols")
    for k, v in (cols or {"space": "720"}).items():
        cl.set(qn(f"w:{k}"), str(v))
    sp.append(cl)


def _compile_template(path, *, semantic_ir=None, resolved_conflicts=None, body_page_number=None,
                      remove_template_instructions=True):
    spec = extract_writing_specification(path)
    template = PaperTemplate(
        id="tpl-" + uuid.uuid4().hex[:8], name="测试母版", source_docx="local.docx",
        sections=extract_section_tree(path), styles=import_template_styles(path)["styles"],
        meta_fields=[],
    )
    req = ConfirmWritingProfile(
        expected_specification_sha256=spec.specification_sha256,
        accept_recommended=True,
        remove_template_instructions=remove_template_instructions,
        accept_new_object_defaults=True,
        semantic_ir=semantic_ir.model_dump(mode="json") if semantic_ir is not None else None,
        resolved_conflicts=resolved_conflicts or {},
        body_page_number=body_page_number,
    )
    return compile_profile(template, path, req, actor="teacher-hardening-test")


def _project_section(key: str, kind: str, title: str, text: str = "学生正文内容。"):
    return ProjectSection(
        key=key, type=kind, title=title,
        paragraphs=[ParagraphBlock(id=f"{key}-p", text=text)],
    )


# ---------------------------------------------------------------------------
# Fix 1: Declaration / pledge fixed back-matter role
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("title", [
    "原创承诺书",
    "原 创 承 诺 书",
    "原创性声明",
    "诚信声明",
    "独创性声明",
    "学位论文原创性声明",
    "学位论文版权使用授权书",
    "版权使用授权书",
    "版权授权书",
    "毕业设计（论文）原创承诺书",
    "毕业论文（设计）原创承诺书",
    "学位论文原创性声明及版权使用授权书",
])
def test_declaration_heading_matcher_positive(title):
    assert is_declaration_heading(title) is True


@pytest.mark.parametrize("text", [
    "第8章 原创承诺书说明",
    "说明：本页为原创承诺书占位页，请学生手写签名。",
    "参考文献",
    "致谢",
    "附录",
])
def test_declaration_heading_matcher_negative(text):
    assert is_declaration_heading(text) is False


def test_post_appendix_declaration_is_fixed_role_and_preserves_blank_footer(tmp_path):
    doc = Document()
    doc.styles["Normal"].font.size = Pt(12)
    doc.add_heading("摘要", 1)
    doc.add_paragraph("摘要内容示例。")
    _add_sect_break(doc, pg_num={"fmt": "upperRoman", "start": "1"}, header_rid="rIdH1", footer_rid="rIdF1")
    doc.add_heading("第1章 绪论", 1)
    doc.add_paragraph("第一章示例正文。")
    doc.add_heading("1.1 背景", 2)
    doc.add_paragraph("背景示例正文。")
    _add_sect_break(doc, pg_num={"start": "1"}, header_rid="rIdH2", footer_rid="rIdF2")
    doc.add_heading("第2章 系统设计", 1)
    doc.add_paragraph("第二章示例正文。")
    _add_sect_break(doc, header_rid="rIdH3", footer_rid="rIdF3")
    doc.add_heading("参考文献", 1)
    doc.add_paragraph("[1] 示例文献。")
    _add_sect_break(doc, header_rid="rIdH3", footer_rid="rIdF3")
    doc.add_heading("致  谢", 1)
    doc.add_paragraph("致谢示例。")
    doc.add_heading("附  录", 1)
    doc.add_paragraph("附录示例。")
    _add_sect_break(doc, header_rid="rIdH3", footer_rid="rIdF3")
    doc.add_heading("原创承诺书", 1)
    doc.add_paragraph("承诺书占位说明。")
    _configure_final_sect_pr(doc, header_rid="rIdH3", footer_rid="rIdFBlank")

    raw_path = tmp_path / "decl_raw.docx"
    doc.save(raw_path)
    patched = _inject_parts(raw_path.read_bytes(), {
        "rIdH1": ("word/headerP1.xml", HDR_REL, HDR_CT, _header_xml("学校毕业设计报告")),
        "rIdH2": ("word/headerP2.xml", HDR_REL, HDR_CT, _header_xml("学校毕业设计报告")),
        "rIdH3": ("word/headerP3.xml", HDR_REL, HDR_CT, _header_xml("学校毕业设计报告")),
        "rIdF1": ("word/footerP1.xml", FTR_REL, FTR_CT, _footer_page_xml("I")),
        "rIdF2": ("word/footerP2.xml", FTR_REL, FTR_CT, _footer_page_xml("3")),
        "rIdF3": ("word/footerP3.xml", FTR_REL, FTR_CT, _footer_page_xml("15")),
        "rIdFBlank": ("word/footerBlank.xml", FTR_REL, FTR_CT, _footer_blank_xml()),
    })
    path = tmp_path / "decl_master.docx"
    path.write_bytes(patched)

    tree = extract_section_tree(path)
    decl_nodes = [n for n in tree if n["title"] == "原创承诺书"]
    assert len(decl_nodes) == 1
    assert decl_nodes[0]["type"] == SectionType.DECLARATION.value
    assert decl_nodes[0]["key"] == "declaration"

    published = _compile_template(path)
    policy = published.source_execution["chapter_policy"]
    assert policy["mode"] == "dynamic_archetype"
    assert policy["body_section_break_mode"] == "collapsed_homogeneous"
    assert policy["collapsed_section_count"] == 1
    assert "declaration" in policy["fixed_roles"]
    assert "declaration" not in policy["body_heading_keys"]

    # Dynamic edit: rename ch1, add ch3, drop ch2, keep all fixed front/back anchors intact.
    flat = list(flatten(published.sections))
    by_type = {}
    for s in flat:
        by_type.setdefault(s.type.value, []).append(s)
    new_ch_key = "ch3-" + uuid.uuid4().hex[:6]
    project = WritingProject(
        id="proj-decl", template_id=published.id, meta={},
        sections=[
            _project_section(by_type["abstract"][0].key, "abstract", by_type["abstract"][0].title),
            _project_section(by_type["heading1"][0].key, "heading1", "第1章 研究概论"),
            _project_section(new_ch_key, "heading1", "第2章 实现与验证"),
            _project_section(by_type["references"][0].key, "references", by_type["references"][0].title),
            _project_section(by_type["acknowledgement"][0].key, "acknowledgement", by_type["acknowledgement"][0].title),
            _project_section(by_type["appendix"][0].key, "appendix", by_type["appendix"][0].title),
            _project_section(by_type["declaration"][0].key, "declaration", by_type["declaration"][0].title),
        ],
    )
    out = tmp_path / "decl_out.docx"
    render_master_docx(project, published, str(out), source_path=str(path))
    report = inspect_docx_output(out.read_bytes(), project, published, source_template_bytes=path.read_bytes())
    assert report["status"] == "pass", [(c["rule"], c["object"], c.get("actual")) for c in report["checks"] if c["status"] != "pass"]

    with zipfile.ZipFile(io.BytesIO(out.read_bytes())) as zf:
        root = etree.fromstring(zf.read("word/document.xml"))
        final_sp = root.find(qn("w:body")).find(qn("w:sectPr"))
        final_fref = final_sp.find(qn("w:footerReference"))
        assert final_fref is not None and final_fref.get(qn("r:id")) == "rIdFBlank"
        # First body trailing sectPr carries pgNumType start=1
        all_sps = [
            n if n.tag == qn("w:sectPr") else n.find(f"{qn('w:pPr')}/{qn('w:sectPr')}")
            for n in root.find(qn("w:body"))
        ]
        all_sps = [s for s in all_sps if s is not None]
        body_pgnum = all_sps[1].find(qn("w:pgNumType"))
        assert body_pgnum is not None and body_pgnum.get(qn("w:start")) == "1"
        assert manuscript_import_enabled() is False


def test_multiple_declaration_headings_get_unique_keys(tmp_path):
    doc = Document()
    doc.add_heading("第1章 绪论", 1)
    doc.add_paragraph("正文。")
    doc.add_heading("原创性声明", 1)
    doc.add_paragraph("声明正文。")
    doc.add_heading("版权使用授权书", 1)
    doc.add_paragraph("授权正文。")
    path = tmp_path / "two_decls.docx"
    doc.save(path)
    tree = extract_section_tree(path)
    decls = [n for n in tree if n["type"] == "declaration"]
    assert [n["key"] for n in decls] == ["declaration", "declaration_2"]


# ---------------------------------------------------------------------------
# Fix 2: Homogeneous section collapse vs heterogeneous fail-closed downgrade
# ---------------------------------------------------------------------------

def _build_multi_section_body_master(tmp_path, name: str, *, mode: str = "homogeneous"):
    doc = Document()
    doc.styles["Normal"].font.size = Pt(12)
    doc.add_heading("摘要", 1)
    doc.add_paragraph("摘要示例。")
    _add_sect_break(doc, pg_num={"fmt": "upperRoman", "start": "1"}, header_rid="rIdHToc", footer_rid="rIdFToc")

    doc.add_heading("第1章 绪论", 1)
    doc.add_paragraph("第一章示例。")
    _add_sect_break(doc, pg_num={"start": "1"}, header_rid="rIdHB1", footer_rid="rIdFB1")

    doc.add_heading("第2章 方案", 1)
    doc.add_paragraph("第二章示例。")
    ch2_kwargs = {"header_rid": "rIdHB2", "footer_rid": "rIdFB2"}
    if mode == "landscape":
        ch2_kwargs.update(pg_size=(16838, 11906), orient="landscape")
    elif mode == "different_header":
        ch2_kwargs["header_rid"] = "rIdHB2Diff"
    elif mode == "mid_restart":
        ch2_kwargs["pg_num"] = {"start": "1"}
    elif mode == "continuous":
        ch2_kwargs["sec_type"] = "continuous"
    elif mode == "title_pg":
        ch2_kwargs["title_pg"] = True
    _add_sect_break(doc, **ch2_kwargs)

    doc.add_heading("第3章 总结", 1)
    doc.add_paragraph("第三章示例。")
    # Trailing body sectPr relies on inheritance for footer (just like read6_thesis / 1101!)
    _add_sect_break(doc, header_rid="rIdHB3", footer_rid=None)

    doc.add_heading("参考文献", 1)
    doc.add_paragraph("[1] 示例。")
    _configure_final_sect_pr(doc, header_rid="rIdHB3", footer_rid="rIdFBlank")

    raw = tmp_path / (name + ".raw.docx")
    doc.save(raw)
    parts = {
        "rIdHToc": ("word/headerToc.xml", HDR_REL, HDR_CT, _header_xml("学校毕业设计报告")),
        "rIdHB1": ("word/headerB1.xml", HDR_REL, HDR_CT, _header_xml("学校毕业设计报告")),
        "rIdHB2": ("word/headerB2.xml", HDR_REL, HDR_CT, _header_xml("学校毕业设计报告")),
        "rIdHB2Diff": ("word/headerB2Diff.xml", HDR_REL, HDR_CT, _header_xml("第二章专用页眉")),
        "rIdHB3": ("word/headerB3.xml", HDR_REL, HDR_CT, _header_xml("学校毕业设计报告")),
        "rIdFToc": ("word/footerToc.xml", FTR_REL, FTR_CT, _footer_page_xml("I")),
        "rIdFB1": ("word/footerB1.xml", FTR_REL, FTR_CT, _footer_page_xml("3")),
        "rIdFB2": ("word/footerB2.xml", FTR_REL, FTR_CT, _footer_page_xml("12", " PAGE \\* MERGEFORMAT ")),
        "rIdFBlank": ("word/footerBlank.xml", FTR_REL, FTR_CT, _footer_blank_xml()),
    }
    path = tmp_path / f"{name}.docx"
    path.write_bytes(_inject_parts(raw.read_bytes(), parts))
    return path


def test_homogeneous_body_sections_collapse_and_preserve_page_breaks(tmp_path):
    path = _build_multi_section_body_master(tmp_path, "homo", mode="homogeneous")
    published = _compile_template(path, body_page_number={"font": "宋体", "size_pt": 9.0})
    policy = published.source_execution["chapter_policy"]
    assert policy["mode"] == "dynamic_archetype"
    assert policy["body_section_break_mode"] == "collapsed_homogeneous"
    assert policy["collapsed_section_count"] == 2
    assert published.source_execution["body_page_number_policy"]["section_count"] == 5

    by_type = {}
    for s in flatten(published.sections):
        by_type.setdefault(s.type.value, []).append(s)
    project = WritingProject(
        id="proj-homo", template_id=published.id, meta={},
        sections=[
            _project_section(by_type["abstract"][0].key, "abstract", by_type["abstract"][0].title),
            _project_section(by_type["heading1"][0].key, "heading1", "第1章 新绪论"),
            _project_section("ch-added", "heading1", "第2章 新增章"),
            _project_section(by_type["references"][0].key, "references", by_type["references"][0].title),
        ],
    )
    out = tmp_path / "homo_out.docx"
    render_master_docx(project, published, str(out), source_path=str(path))
    report = inspect_docx_output(out.read_bytes(), project, published, source_template_bytes=path.read_bytes())
    assert report["status"] == "pass", [(c["rule"], c["object"], c.get("actual")) for c in report["checks"] if c["status"] != "pass"]

    with zipfile.ZipFile(io.BytesIO(out.read_bytes())) as zf:
        root = etree.fromstring(zf.read("word/document.xml"))
        body = root.find(qn("w:body"))
        sps = [n if n.tag == qn("w:sectPr") else n.find(f"{qn('w:pPr')}/{qn('w:sectPr')}") for n in body]
        sps = [s for s in sps if s is not None]
        assert len(sps) == 3  # abstract, collapsed body, references
        assert sps[1].find(qn("w:pgNumType")).get(qn("w:start")) == "1"
        h1_nodes = [
            p for p in body.findall(qn("w:p"))
            if "".join(t.text or "" for t in p.findall(".//" + qn("w:t"))).strip() in {"第1章 新绪论", "第2章 新增章"}
        ]
        assert len(h1_nodes) == 2
        assert h1_nodes[0].find(f"{qn('w:pPr')}/{qn('w:pageBreakBefore')}") is None
        assert h1_nodes[1].find(f"{qn('w:pPr')}/{qn('w:pageBreakBefore')}") is not None

        # Tampering section_count in apply_page_number_sections still fails closed.
        with pytest.raises(ProfileError):
            apply_page_number_sections(copy.deepcopy(root), published.source_execution["body_page_number_policy"], collapsed_section_count=0)


@pytest.mark.parametrize("mode", ["landscape", "different_header", "mid_restart", "continuous", "title_pg"])
def test_heterogeneous_body_sections_downgrade_to_fixed_and_guard_renderer(tmp_path, mode):
    path = _build_multi_section_body_master(tmp_path, f"hetero_{mode}", mode=mode)
    published = _compile_template(path)
    policy = published.source_execution["chapter_policy"]
    assert policy["mode"] == "fixed"
    assert policy["body_section_break_mode"] == "heterogeneous_downgraded"
    assert policy["chapter_policy_downgrade_reason"]
    assert published.allow_structure_edit is False

    # Defense-in-depth: renderer also fails closed if forced.
    with zipfile.ZipFile(io.BytesIO(path.read_bytes())) as zf:
        root = etree.fromstring(zf.read("word/document.xml"))
        with pytest.raises(ProfileError):
            _place_dynamic_body_headings(root.find(qn("w:body")), published.source_execution, list(published.source_execution["headings"]), source_archive=zf)


# ---------------------------------------------------------------------------
# Fix 3: Safe 0-byte ZIP directory entries
# ---------------------------------------------------------------------------

def _zip_with_entries(entries: list[tuple[str, bytes]]) -> bytes:
    ct = f'<Types xmlns="{CT_NS}"><Default Extension="xml" ContentType="application/xml"/></Types>'.encode("utf-8")
    doc = f'<w:document xmlns:w="{W_NS}"><w:body><w:p><w:r><w:t>ok</w:t></w:r></w:p></w:body></w:document>'.encode("utf-8")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", ct)
        zf.writestr("word/document.xml", doc)
        for name, data in entries:
            zi = zipfile.ZipInfo(name)
            zf.writestr(zi, data)
    return buf.getvalue()


def test_inventory_skips_valid_zero_byte_directories():
    data = _zip_with_entries([("_rels/", b""), ("word/", b""), ("word/media/", b""), ("customXml/", b"")])
    report = inventory_template_package(data)
    assert report["status"] == "inventory_only"
    assert {p["name"] for p in report["parts"]} == {"[Content_Types].xml", "word/document.xml"}


@pytest.mark.parametrize("bad_entry", [
    ("word/nonempty/", b"payload"),
    ("../escape/", b""),
    ("word/../escape/", b""),
    ("/word/", b""),
    ("word\\media/", b""),
    ("word/\x07bad/", b""),
    ("word/\nbad/", b""),
    ("word//media/", b""),
])
def test_inventory_rejects_malformed_or_nonempty_directories(bad_entry):
    data = _zip_with_entries([bad_entry])
    with pytest.raises(ValueError):
        inventory_template_package(data)


# ---------------------------------------------------------------------------
# Fix 4: semantic_ir.instruction_removals heading-instruction non-collision
# ---------------------------------------------------------------------------

def test_semantic_ir_instruction_removals_do_not_collide_with_heading_stripping(tmp_path):
    doc = Document()
    doc.styles["Normal"].font.size = Pt(12)
    doc.add_heading("第1章 绪论", 1)
    p = doc.add_heading("", 2)
    r1 = p.add_run("1.1 数据采集分析")
    r2 = p.add_run("（按实际实物实现功能进行描述）")
    r2.font.color.rgb = RGBColor(0xFF, 0x00, 0x00)
    note = doc.add_paragraph()
    note_run = note.add_run("请替换为学生正文示例。")
    note_run.font.color.rgb = RGBColor(0xFF, 0x00, 0x00)
    doc.add_paragraph("正常正文段落内容。")
    path = tmp_path / "heading_instr.docx"
    doc.save(path)

    bundle = build_template_fact_bundle(path.read_bytes())
    fallback_ir = build_deterministic_fallback_ir(bundle)
    heading_node = next(n for n in bundle.nodes if n.kind == "paragraph" and "1.1 数据采集分析" in n.text)
    note_node = next(n for n in bundle.nodes if n.kind == "paragraph" and "请替换为学生正文示例" in n.text)
    removal_ids = {r.node_id for r in fallback_ir.instruction_removals}
    assert heading_node.node_id not in removal_ids
    assert note_node.node_id in removal_ids

    # Even if an LLM/teacher explicitly submits the managed heading in instruction_removals,
    # compile_profile guards against double-removal collision while keeping note removal intact.
    forced_ir = TemplateSemanticIR(instruction_removals=[
        InstructionRemovalIR(node_id=heading_node.node_id, kind="example_body", reason="simulated LLM collision"),
        InstructionRemovalIR(node_id=note_node.node_id, kind="example_body", reason="non-heading red instruction"),
    ])
    published = _compile_template(path, semantic_ir=forced_ir, remove_template_instructions=True)
    rem_ids = {r["node_id"] for r in published.source_execution["semantic_instruction_removals"]}
    assert heading_node.node_id not in rem_ids
    assert note_node.node_id in rem_ids

    sections = [
        _project_section(s.key, s.type.value, s.title)
        for s in flatten(published.sections)
        if s.type.value != "toc"
    ]
    project = WritingProject(id="proj-h-instr", template_id=published.id, meta={}, sections=sections)
    out = tmp_path / "heading_instr_out.docx"
    render_master_docx(project, published, str(out), source_path=str(path))
    report = inspect_docx_output(out.read_bytes(), project, published, source_template_bytes=path.read_bytes())
    assert report["status"] == "pass", [(c["rule"], c["object"], c.get("actual")) for c in report["checks"] if c["status"] != "pass"]


# ---------------------------------------------------------------------------
# Fix 5: Dual-source denoising, non-default digit font parsing, broken TOC
# ---------------------------------------------------------------------------

def test_dual_source_normalizes_whitespace_prefilled_and_body_prose(tmp_path):
    doc = Document()
    tbl = doc.add_table(rows=3, cols=2)
    tbl.rows[0].cells[0].text = "系    别："
    tbl.rows[0].cells[1].text = ""
    tbl.rows[1].cells[0].text = "指导教师："
    tbl.rows[1].cells[1].text = "雷祥  贾坤"
    tbl.rows[2].cells[0].text = "学    院："
    tbl.rows[2].cells[1].text = "计算机与软件学院"
    doc.add_heading("第1章 绪论", 1)
    doc.add_paragraph("正文。")
    path = tmp_path / "cover_denoise.docx"
    doc.save(path)

    bundle = build_template_fact_bundle(path.read_bytes())
    ir = build_deterministic_fallback_ir(bundle)
    spec_text = (
        "工作程序：\n"
        "3. 各院系按要求进行前、中、后三阶段检查。\n"
        "确定校内外指导教师并安排培训。\n"
        "封面应包括：题目、学院、系别、指导教师、\n\n专业方向、班级。\n"
    )
    conflicts = detect_spec_vs_master_conflicts(bundle, ir, spec_text)
    codes = {c.code for c in conflicts}
    assert "cover_field_missing:系别" not in codes
    assert "cover_field_missing:指导教师" not in codes
    assert "cover_field_missing:院系" not in codes
    assert "cover_field_missing:专业方向" in codes


@pytest.mark.parametrize("spec_evidence,expected_font", [
    ("数字和字母统一使用 Arial 字体", "Arial"),
    ('数字统一采用 "Calibri" 字体', "Calibri"),
    ("数字需统一西文字体", "Times New Roman"),
])
def test_digit_latin_font_mismatch_use_spec_parses_font_and_verifies(tmp_path, spec_evidence, expected_font):
    doc = Document()
    doc.styles["Normal"].font.size = Pt(12)
    doc.add_heading("第1章 绪论", 1)
    doc.add_paragraph("正文示例。")
    path = tmp_path / "digit_font.docx"
    doc.save(path)

    conflict = TeacherConflictIR(
        code="digit_latin_font_mismatch",
        title="数字/字母字体要求与母版不一致",
        description="规范文档要求数字和西文字母使用特定字体。",
        spec_evidence=spec_evidence,
        master_evidence="母版未检测到数字/字母字体要求",
    )
    ir = TemplateSemanticIR(conflicts_for_teacher=[conflict])
    signed = _compile_template(path, semantic_ir=ir, resolved_conflicts={"digit_latin_font_mismatch": "use_spec"})
    assert signed.source_execution["digit_font_rule"]["font"] == expected_font
    verify_profile(signed, path.read_bytes())


def test_digit_latin_font_mismatch_use_spec_rejects_invalid_font_name(tmp_path):
    doc = Document()
    doc.add_heading("第1章 绪论", 1)
    doc.add_paragraph("正文示例。")
    path = tmp_path / "digit_font_bad.docx"
    doc.save(path)

    conflict = TeacherConflictIR(
        code="digit_latin_font_mismatch",
        title="数字/字母字体要求与母版不一致",
        description="规范要求异常字体。",
        spec_evidence='数字使用 "Bad\x00Font" 字体',
        master_evidence="母版未检测到数字/字母字体要求",
    )
    ir = TemplateSemanticIR(conflicts_for_teacher=[conflict])
    with pytest.raises(ProfileError, match="字体名称无效"):
        _compile_template(path, semantic_ir=ir, resolved_conflicts={"digit_latin_font_mismatch": "use_spec"})


def test_broken_toc_entry_gives_actionable_word_guidance(tmp_path):
    doc = Document()
    doc.styles.add_style("TOC 1", 1)
    doc.add_heading("目录", 1)
    p = doc.add_paragraph("参考文献错误!未定义书签。")
    p.style = doc.styles["TOC 1"]
    doc.add_heading("第1章 绪论", 1)
    doc.add_paragraph("正文。")
    doc.add_heading("参考文献", 1)
    doc.add_paragraph("[1] 示例。")
    path = tmp_path / "broken_toc.docx"
    doc.save(path)

    with pytest.raises(ProfileError) as exc_info:
        _compile_template(path)
    msg = str(exc_info.value)
    assert "右键目录" in msg
    assert "更新域" in msg
    assert "更新整个目录" in msg


def test_direct_body_toc_collapse_handles_index_shift_for_dynamic_edit(tmp_path):
    """Direct-in-body TOC shrinking body child count must not misalign body sectPr collapse."""
    from app.services.master_docx_renderer import prepare_source
    from app.services.source_template_profile import freeze_protected_structure, resolve_effective_headings

    doc = Document()
    doc.styles["Normal"].font.size = Pt(12)
    doc.styles.add_style("TOC 1", 1)
    doc.add_heading("目录", 1)
    # Add a live Word TOC field + multiple static TOC rows directly inside w:body
    toc_p = doc.add_paragraph("")
    toc_p.style = doc.styles["TOC 1"]
    fld = OxmlElement("w:fldSimple")
    fld.set(qn("w:instr"), 'TOC \\o "1-3" \\h \\z \\u')
    r = OxmlElement("w:r")
    t = OxmlElement("w:t")
    t.text = "第1章 绪论\t1"
    r.append(t)
    fld.append(r)
    toc_p._p.append(fld)
    for label, page in (("第1章 绪论", "1"), ("第2章 方案", "2"), ("参考文献", "3")):
        row = doc.add_paragraph(f"{label}\t{page}")
        row.style = doc.styles["TOC 1"]
    _add_sect_break(doc, pg_num={"fmt": "upperRoman", "start": "1"}, header_rid="rIdHToc", footer_rid="rIdFToc")

    doc.add_heading("第1章 绪论", 1)
    doc.add_paragraph("本系统围绕高校实验室环境监测需求开展总体设计与功能实现。")
    _add_sect_break(doc, pg_num={"start": "1"}, header_rid="rIdHB1", footer_rid="rIdFB1")

    doc.add_heading("第2章 方案", 1)
    doc.add_paragraph("系统采用分层架构完成传感采集、无线传输与数据展示模块设计。")
    _add_sect_break(doc, header_rid="rIdHB2", footer_rid=None)

    doc.add_heading("参考文献", 1)
    doc.add_paragraph("[1] 示例。")
    _configure_final_sect_pr(doc, header_rid="rIdHB2", footer_rid="rIdFBlank")

    raw = tmp_path / "toc_shift.raw.docx"
    doc.save(raw)
    patched = _inject_parts(raw.read_bytes(), {
        "rIdHToc": ("word/headerToc.xml", HDR_REL, HDR_CT, _header_xml("学校毕业设计报告")),
        "rIdHB1": ("word/headerB1.xml", HDR_REL, HDR_CT, _header_xml("学校毕业设计报告")),
        "rIdHB2": ("word/headerB2.xml", HDR_REL, HDR_CT, _header_xml("学校毕业设计报告")),
        "rIdFToc": ("word/footerToc.xml", FTR_REL, FTR_CT, _footer_page_xml("I")),
        "rIdFB1": ("word/footerB1.xml", FTR_REL, FTR_CT, _footer_page_xml("1")),
        "rIdFBlank": ("word/footerBlank.xml", FTR_REL, FTR_CT, _footer_blank_xml()),
    })
    path = tmp_path / "toc_shift.docx"
    path.write_bytes(patched)

    published = _compile_template(path)
    cp = published.source_execution["chapter_policy"]
    assert cp["mode"] == "dynamic_archetype"
    assert cp["body_section_break_mode"] == "collapsed_homogeneous"
    assert cp["collapsed_section_count"] == 1

    by_type = {}
    for s in flatten(published.sections):
        by_type.setdefault(s.type.value, []).append(s)
    project = WritingProject(
        id="proj-toc-shift", template_id=published.id, meta={},
        sections=[
            _project_section(by_type["heading1"][0].key, "heading1", "第1章 重命名章"),
            _project_section("ch-new", "heading1", "第2章 新增章"),
            _project_section(by_type["references"][0].key, "references", by_type["references"][0].title),
        ],
    )
    eff, edited = resolve_effective_headings(published.source_execution, project)
    assert edited is True
    with zipfile.ZipFile(io.BytesIO(path.read_bytes())) as zf:
        src_root = etree.fromstring(zf.read("word/document.xml"))
        prepared = prepare_source(copy.deepcopy(src_root), copy.deepcopy(published.source_execution),
                                  project.meta, effective_headings=copy.deepcopy(eff),
                                  structure_edited=True, source_archive=zf)
        h_with = freeze_protected_structure(src_root, copy.deepcopy(published.source_execution),
                                            effective_headings=copy.deepcopy(eff),
                                            structure_edited=True, source_archive=zf)
    h_without = freeze_protected_structure(src_root, copy.deepcopy(published.source_execution),
                                           effective_headings=copy.deepcopy(eff),
                                           structure_edited=True)
    assert h_with == h_without
    sps = [
        n if n.tag == qn("w:sectPr") else n.find(f"{qn('w:pPr')}/{qn('w:sectPr')}")
        for n in prepared.find(qn("w:body"))
    ]
    sps = [s for s in sps if s is not None]
    assert len(sps) == 3  # toc, collapsed body, references
    assert sps[1].find(qn("w:pgNumType")).get(qn("w:start")) == "1"

