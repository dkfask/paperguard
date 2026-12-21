"""Regression tests for empty default declaration/section bookmarks."""
from __future__ import annotations

import io
import shutil
import zipfile
from pathlib import Path

import pytest
from docx import Document
from docx.oxml import OxmlElement
from docx.shared import Pt
from fastapi.testclient import TestClient
from lxml import etree

from app.api import projects as projects_api
from app.api import templates as templates_api
from app.auth import current_user
from app.core.extract.specification import extract_writing_specification
from app.core.extract.xml_utils import NS, qn
from app.core.feature_flags import manuscript_import_enabled
from app.db import Store
from app.main import app
from app.models.project import ParagraphBlock, ProjectSection, WritingProject
from app.models.template import PaperTemplate, SectionType
from app.services import office_layout, server_layout
from app.services.docx_output_check import inspect_docx_output
from app.services.import_template import extract_section_tree, import_template_styles
from app.services.master_docx_renderer import render_master_docx
from app.services.master_layout_anchors import (
    block_bookmark_name,
    block_requires_layout_bookmark,
    required_layout_bookmarks,
)
from app.services.source_template_profile import (
    ConfirmWritingProfile,
    ProfileError,
    compile_profile,
    flatten,
    verify_profile,
)
from tests.test_real_template_hardening import (
    FTR_CT,
    FTR_REL,
    HDR_CT,
    HDR_REL,
    _add_sect_break,
    _configure_final_sect_pr,
    _footer_blank_xml,
    _footer_page_xml,
    _header_xml,
    _inject_parts,
)


def _build_declaration_template(
    tmp_path: Path,
    *,
    filename: str,
    declaration_paragraphs: list[str],
    include_appendix: bool = False,
) -> tuple[Path, PaperTemplate]:
    doc = Document()
    doc.styles["Normal"].font.size = Pt(12)
    doc.add_heading("摘要", 1)
    doc.add_paragraph("摘要内容示例。")
    _add_sect_break(doc, pg_num={"fmt": "upperRoman", "start": "1"}, header_rid="rIdH1", footer_rid="rIdF1")
    doc.add_heading("第1章 绪论", 1)
    doc.add_paragraph("第一章示例正文。")
    _add_sect_break(doc, pg_num={"start": "1"}, header_rid="rIdH2", footer_rid="rIdF2")
    doc.add_heading("参考文献", 1)
    doc.add_paragraph("[1] 示例文献。")
    if include_appendix:
        doc.add_heading("致  谢", 1)
        doc.add_paragraph("致谢示例。")
        doc.add_heading("附  录", 1)
        doc.add_paragraph("附录示例。")
    _add_sect_break(doc, header_rid="rIdH2", footer_rid="rIdF2")
    doc.add_heading("原创承诺书", 1)
    for text in declaration_paragraphs:
        doc.add_paragraph(text)
    _configure_final_sect_pr(doc, header_rid="rIdH2", footer_rid="rIdFBlank")

    raw_path = tmp_path / ("raw_" + filename)
    doc.save(raw_path)
    patched = _inject_parts(raw_path.read_bytes(), {
        "rIdH1": ("word/headerP1.xml", HDR_REL, HDR_CT, _header_xml("学校毕业设计报告")),
        "rIdH2": ("word/headerP2.xml", HDR_REL, HDR_CT, _header_xml("学校毕业设计报告")),
        "rIdF1": ("word/footerP1.xml", FTR_REL, FTR_CT, _footer_page_xml("I")),
        "rIdF2": ("word/footerP2.xml", FTR_REL, FTR_CT, _footer_page_xml("1")),
        "rIdFBlank": ("word/footerBlank.xml", FTR_REL, FTR_CT, _footer_blank_xml()),
    })
    source_path = tmp_path / filename
    source_path.write_bytes(patched)

    spec = extract_writing_specification(source_path)
    tree = extract_section_tree(source_path)
    styles = import_template_styles(source_path).get("styles", {})
    candidate = PaperTemplate(
        id=f"tpl-{filename}",
        name="声明测试模板",
        version="1",
        sections=tree,
        styles=styles,
        meta_fields=[],
        source_docx=str(source_path),
    )
    req = ConfirmWritingProfile(
        expected_specification_sha256=spec.specification_sha256,
        accept_recommended=True,
        remove_template_instructions=True,
        accept_new_object_defaults=True,
    )
    published = compile_profile(candidate, source_path, req, actor="tester")
    return source_path, published


def _fill_non_declaration_sections(project: WritingProject) -> None:
    for sec in project.sections:
        if sec.type == SectionType.DECLARATION.value:
            continue
        sec.paragraphs = [ParagraphBlock(id=f"{sec.key}-body", text=f"{sec.title} 正文内容。")]


def _run_mocked_server_probe(
    docx_bytes: bytes,
    project: WritingProject,
    profile: dict,
    tmp_path: Path,
    monkeypatch,
    *,
    drop_bookmarks: set[str] | None = None,
) -> dict:
    with zipfile.ZipFile(io.BytesIO(docx_bytes)) as archive:
        parts = {name: archive.read(name) for name in archive.namelist()}

    expected_names = required_layout_bookmarks(project, profile)
    doc_root = etree.fromstring(parts["word/document.xml"])

    def _roundtrip(source, directory, *, named_destinations=False):
        assert named_destinations is True
        directory.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, directory / "updated.docx")
        (directory / "before.pdf").write_bytes(b"%PDF-1.4 fixture")
        (directory / "after.pdf").write_bytes(b"%PDF-1.4 fixture")

    def _destinations(_pdf_path):
        # Simulate Linux LibreOffice 7.3.7.2: only emit PDF named destinations
        # for bookmarks that actually live inside a non-empty paragraph.
        positions = {}
        dropped = drop_bookmarks or set()
        for start in doc_root.xpath(".//w:bookmarkStart", namespaces=NS):
            name = start.get(qn("w:name"), "")
            if not name.startswith("PG") or name in dropped:
                continue
            parent_p = start.xpath("ancestor::w:p[1]", namespaces=NS)
            if not parent_p:
                continue
            text = "".join(t.text or "" for t in parent_p[0].findall(".//" + qn("w:t"))).strip()
            has_media = bool(parent_p[0].xpath(".//w:drawing | .//w:pict", namespaces=NS))
            if text or has_media:
                positions[name] = 1
        return 1, positions

    monkeypatch.setattr(office_layout, "_office_roundtrip", _roundtrip)
    monkeypatch.setattr(office_layout, "_pdf_state", lambda _p: {"page_count": 1, "destinations": [], "fonts": []})
    monkeypatch.setattr(server_layout, "_pdf_destinations", _destinations)
    monkeypatch.setattr(office_layout, "_required_fonts", lambda *_args: set())
    probe_dir = tmp_path / "probe"
    probe_dir.mkdir(exist_ok=True)
    result = server_layout._probe(parts, project, profile, [], probe_dir, toc_active=False)
    assert [row["bookmark"] for row in result["extra_bookmarks"]] == expected_names
    return result


def test_post_project_static_declaration_preserves_pledge_and_skips_empty_bookmark(tmp_path, monkeypatch):
    monkeypatch.setenv("PAPERGUARD_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("PAPERGUARD_DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setattr(
        "app.services.template_source.resolve_template_source",
        lambda ref: Path(ref) if Path(ref).exists() else None,
    )

    pledge = "本人郑重声明：所呈交的毕业设计报告是本人在指导教师指导下独立进行的研究工作。"
    sig = "签名：________________    日期：____年__月__日"
    source_path, published = _build_declaration_template(
        tmp_path,
        filename="static_decl.docx",
        declaration_paragraphs=[pledge, sig],
    )
    store = Store(tmp_path / "test.db")
    store.save_template(published)
    user = store.save_user({
        "id": "u-decl-admin",
        "username": "decl_admin",
        "password_hash": "hash",
        "salt": "salt",
        "role": "admin",
        "display_name": "测试管理员",
        "created_at": "2026-12-21T00:00:00Z",
    })

    overrides = dict(app.dependency_overrides)
    app.dependency_overrides[current_user] = lambda: user
    app.dependency_overrides[projects_api.get_store] = lambda: store
    app.dependency_overrides[templates_api.get_store] = lambda: store
    monkeypatch.setattr(projects_api, "ensure_template_admitted_for_writing", lambda _tpl: None)
    try:
        client = TestClient(app)
        res = client.post("/api/projects", json={"template_id": published.id, "title": "静态声明项目"})
        assert res.status_code == 201, res.text
        project = WritingProject.model_validate(res.json())
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(overrides)

    decl_section = next(s for s in project.sections if s.type == SectionType.DECLARATION.value)
    assert decl_section.paragraphs == []

    _fill_non_declaration_sections(project)
    out = tmp_path / "static_decl_out.docx"
    render_master_docx(project, published, str(out), source_path=str(source_path))
    data = out.read_bytes()

    report = inspect_docx_output(data, project, published, source_template_bytes=source_path.read_bytes())
    assert report["status"] == "pass", [(c["rule"], c["object"], c.get("actual")) for c in report["checks"] if c["status"] != "pass"]
    assert any(c["rule"] == "master.declaration_template_preserved" and c["status"] == "pass" for c in report["checks"])

    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        root = etree.fromstring(zf.read("word/document.xml"))
    decl_region_text = "".join(
        t.text or ""
        for t in root.xpath(".//w:sdt[w:sdtPr/w:tag/@w:val='pg-region:declaration']/w:sdtContent//w:t", namespaces=NS)
    )
    assert pledge in decl_region_text
    assert sig in decl_region_text

    # Blank footer on final declaration section remains intact.
    final_sp = root.find(qn("w:body")).find(qn("w:sectPr"))
    final_fref = final_sp.find(qn("w:footerReference"))
    assert final_fref is not None and final_fref.get(qn("r:id")) == "rIdFBlank"

    profile = verify_profile(published, source_path.read_bytes())
    names = required_layout_bookmarks(project, profile)
    assert block_bookmark_name("declaration-p1", "start") not in names
    assert block_bookmark_name("declaration-p1", "end") not in names
    _run_mocked_server_probe(data, project, profile, tmp_path, monkeypatch)

    # Tampering with preserved static pledge text must fail master.declaration_template_preserved.
    tampered_root = copy_root = etree.fromstring(
        zipfile.ZipFile(io.BytesIO(data)).read("word/document.xml")
    )
    pledge_t = copy_root.xpath(
        ".//w:sdt[w:sdtPr/w:tag/@w:val='pg-region:declaration']//w:t", namespaces=NS
    )[0]
    pledge_t.text = "已被篡改的声明。"
    buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as src, zipfile.ZipFile(buf, "w") as dst:
        for item in src.namelist():
            dst.writestr(item, etree.tostring(tampered_root, xml_declaration=True, encoding="UTF-8", standalone=True)
                         if item == "word/document.xml" else src.read(item))
    tampered_report = inspect_docx_output(buf.getvalue(), project, published, source_template_bytes=source_path.read_bytes())
    assert any(c["rule"] == "master.declaration_template_preserved" and c["status"] == "fail"
               for c in tampered_report["checks"])


@pytest.mark.parametrize("decl_text", ["", "   "])
@pytest.mark.parametrize("kind", ["static_pledge", "instruction_placeholder"])
def test_existing_project_with_empty_declaration_p1_exports_and_probes_cleanly(
    tmp_path, monkeypatch, decl_text, kind
):
    pledge = "本人郑重声明：论文系本人独立完成。"
    decl_paras = (
        [pledge]
        if kind == "static_pledge"
        else ["说明：本页为原创承诺书占位页。请待学院下发正式承诺书正文后，将原文替换本段说明；原创承诺书不加页脚。"]
    )
    source_path, published = _build_declaration_template(
        tmp_path,
        filename=f"legacy_{kind}.docx",
        declaration_paragraphs=decl_paras,
    )
    flat = list(flatten(published.sections))
    sections = []
    for node in flat:
        if node.type.value in ("cover", "toc"):
            continue
        if node.type == SectionType.DECLARATION:
            sections.append(ProjectSection(
                key=node.key, type=node.type.value, title=node.title,
                paragraphs=[ParagraphBlock(id="declaration-p1", text=decl_text)],
            ))
        else:
            sections.append(ProjectSection(
                key=node.key, type=node.type.value, title=node.title,
                paragraphs=[ParagraphBlock(id=f"{node.key}-p1", text=f"{node.title} 正文。")],
            ))
    project = WritingProject(id="legacy-proj", template_id=published.id, meta={}, sections=sections)
    out = tmp_path / f"legacy_{kind}_out.docx"
    render_master_docx(project, published, str(out), source_path=str(source_path))
    data = out.read_bytes()

    report = inspect_docx_output(data, project, published, source_template_bytes=source_path.read_bytes())
    assert report["status"] == "pass", [(c["rule"], c["object"], c.get("actual")) for c in report["checks"] if c["status"] != "pass"]

    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        root = etree.fromstring(zf.read("word/document.xml"))
    decl_text_rendered = "".join(
        t.text or ""
        for t in root.xpath(".//w:sdt[w:sdtPr/w:tag/@w:val='pg-region:declaration']/w:sdtContent//w:t", namespaces=NS)
    )
    if kind == "static_pledge":
        assert pledge in decl_text_rendered
    else:
        assert "说明：本页为原创承诺书占位页" not in decl_text_rendered

    profile = verify_profile(published, source_path.read_bytes())
    names = required_layout_bookmarks(project, profile)
    assert block_bookmark_name("declaration-p1", "start") not in names
    assert block_bookmark_name("declaration-p1", "end") not in names
    bms = set(root.xpath(".//w:bookmarkStart/@w:name", namespaces=NS))
    assert block_bookmark_name("declaration-p1", "start") not in bms
    assert block_bookmark_name("declaration-p1", "end") not in bms
    _run_mocked_server_probe(data, project, profile, tmp_path, monkeypatch)


def test_other_untouched_empty_sections_omit_unanchorable_bookmarks(tmp_path, monkeypatch):
    source_path, published = _build_declaration_template(
        tmp_path,
        filename="empty_optional_sections.docx",
        declaration_paragraphs=["说明：本页为原创承诺书占位页。"],
        include_appendix=True,
    )
    flat = list(flatten(published.sections))
    sections = []
    for node in flat:
        if node.type.value in ("cover", "toc"):
            continue
        if node.type in (SectionType.DECLARATION, SectionType.APPENDIX, SectionType.ACKNOWLEDGEMENT):
            text = "   " if node.type == SectionType.ACKNOWLEDGEMENT else ""
            sections.append(ProjectSection(
                key=node.key, type=node.type.value, title=node.title,
                paragraphs=[ParagraphBlock(id=f"{node.key}-p1", text=text)],
            ))
        else:
            sections.append(ProjectSection(
                key=node.key, type=node.type.value, title=node.title,
                paragraphs=[ParagraphBlock(id=f"{node.key}-p1", text=f"{node.title} 正文。")],
            ))
    project = WritingProject(id="empty-opt-proj", template_id=published.id, meta={}, sections=sections)
    out = tmp_path / "empty_opt.docx"
    render_master_docx(project, published, str(out), source_path=str(source_path))
    data = out.read_bytes()

    report = inspect_docx_output(data, project, published, source_template_bytes=source_path.read_bytes())
    assert report["status"] == "pass", [(c["rule"], c["object"], c.get("actual")) for c in report["checks"] if c["status"] != "pass"]

    profile = verify_profile(published, source_path.read_bytes())
    names = required_layout_bookmarks(project, profile)
    for sec_key in ("declaration", "appendix", "acknowledgement"):
        assert block_bookmark_name(f"{sec_key}-p1", "start") not in names
        assert block_bookmark_name(f"{sec_key}-p1", "end") not in names
    _run_mocked_server_probe(data, project, profile, tmp_path, monkeypatch)


@pytest.mark.parametrize("target_section", ["heading1", "declaration"])
def test_server_probe_still_fails_closed_when_nonempty_bookmark_missing(tmp_path, monkeypatch, target_section):
    source_path, published = _build_declaration_template(
        tmp_path,
        filename=f"fail_closed_{target_section}.docx",
        declaration_paragraphs=["本人郑重声明：论文系本人独立完成。"],
    )
    flat = list(flatten(published.sections))
    sections = []
    target_block_id = ""
    for node in flat:
        if node.type.value in ("cover", "toc"):
            continue
        bid = f"{node.key}-p1"
        if node.type.value == target_section:
            target_block_id = bid
        sections.append(ProjectSection(
            key=node.key, type=node.type.value, title=node.title,
            paragraphs=[ParagraphBlock(id=bid, text=f"{node.title} 非空正文。")],
        ))
    assert target_block_id
    project = WritingProject(id="fail-closed-proj", template_id=published.id, meta={}, sections=sections)
    out = tmp_path / "fail_closed.docx"
    render_master_docx(project, published, str(out), source_path=str(source_path))
    data = out.read_bytes()
    profile = verify_profile(published, source_path.read_bytes())

    missing_bm = block_bookmark_name(target_block_id, "start")
    assert missing_bm in required_layout_bookmarks(project, profile)
    with pytest.raises(ProfileError, match="服务器分页未收敛或内容位置不完整"):
        _run_mocked_server_probe(data, project, profile, tmp_path, monkeypatch, drop_bookmarks={missing_bm})


def test_stray_bookmark_injected_for_empty_declaration_fails_inventory(tmp_path):
    source_path, published = _build_declaration_template(
        tmp_path,
        filename="stray_decl_bm.docx",
        declaration_paragraphs=["说明：本页为原创承诺书占位页。"],
    )
    flat = list(flatten(published.sections))
    sections = [
        ProjectSection(
            key=node.key,
            type=node.type.value,
            title=node.title,
            paragraphs=[ParagraphBlock(
                id="declaration-p1" if node.type == SectionType.DECLARATION else f"{node.key}-p1",
                text="" if node.type == SectionType.DECLARATION else f"{node.title} 正文。",
            )],
        )
        for node in flat
        if node.type.value not in ("cover", "toc")
    ]
    project = WritingProject(id="stray-proj", template_id=published.id, meta={}, sections=sections)
    out = tmp_path / "stray.docx"
    render_master_docx(project, published, str(out), source_path=str(source_path))
    data = out.read_bytes()

    with zipfile.ZipFile(io.BytesIO(data)) as src:
        root = etree.fromstring(src.read("word/document.xml"))
        target_p = root.xpath(".//w:sdt[w:sdtPr/w:tag/@w:val='pg-block:declaration-p1']//w:p", namespaces=NS)[0]
        start = OxmlElement("w:bookmarkStart")
        start.set(qn("w:id"), "999999")
        start.set(qn("w:name"), block_bookmark_name("declaration-p1", "start"))
        end = OxmlElement("w:bookmarkEnd")
        end.set(qn("w:id"), "999999")
        target_p.append(start)
        target_p.append(end)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as dst:
            for item in src.namelist():
                dst.writestr(item, etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
                             if item == "word/document.xml" else src.read(item))
    report = inspect_docx_output(buf.getvalue(), project, published, source_template_bytes=source_path.read_bytes())
    assert any(c["rule"] == "master.layout_anchor_inventory" and c["status"] == "fail" for c in report["checks"])
    assert not block_requires_layout_bookmark(ParagraphBlock(id="empty", text=" \t\n "))
    assert manuscript_import_enabled() is False
