"""Phase P1-2: configurable caption numbering patterns and static/multi-TOC tolerance."""
from __future__ import annotations

import copy
import shutil
import uuid
import zipfile
from io import BytesIO

import pytest
from docx import Document
from docx.enum.style import WD_STYLE_TYPE
from docx.oxml import OxmlElement
from docx.shared import Pt
from lxml import etree
from PIL import Image as PILImage

from app.core.extract.specification import extract_writing_specification
from app.core.extract.xml_utils import qn
from app.models.project import BlockType, ImageBlock, ParagraphBlock, ProjectSection, TableBlock, WritingProject
from app.models.template import MetaField, PaperTemplate
from app.services import office_layout, server_layout
from app.services.caption_numbering import validate_caption_policy
from app.services.docx_output_check import inspect_docx_output
from app.services.import_template import extract_section_tree, import_template_styles
from app.services import master_docx_check, master_docx_renderer
from app.services.master_docx_renderer import render_master_docx
from app.services.source_template_profile import (
    LEGACY_PROFILE_VERSION, ConfirmWritingProfile, ProfileError, compile_profile, flatten, sign_profile,
)
from app.services.template_llm_compiler import CaptionPolicyIR, ObjectPoliciesIR, TemplateSemanticIR


def _run(parent, *children):
    run = OxmlElement("w:r")
    for child in children:
        run.append(child)
    parent.append(run)
    return run


def _fld(kind):
    node = OxmlElement("w:fldChar")
    node.set(qn("w:fldCharType"), kind)
    return node


def _instruction(text):
    node = OxmlElement("w:instrText")
    node.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
    node.text = text
    return node


def _text_node(value):
    node = OxmlElement("w:t")
    node.text = value
    return node


def _toc_row(document, style, label, page, *, field=False):
    paragraph = document.add_paragraph(style=style)
    node = paragraph._p
    if field:
        _run(node, _fld("begin"))
        _run(node, _instruction(' TOC \\o "1-3" \\u \\h '))
        _run(node, _fld("separate"))
    _run(node, _text_node(label))
    _run(node, OxmlElement("w:tab"))
    _run(node, _text_node(page))
    if field:
        _run(node, _fld("end"))
    return node


def _field_only_paragraph(document):
    paragraph = document.add_paragraph()
    node = paragraph._p
    _run(node, _fld("begin"))
    _run(node, _instruction(' TOC \\o "1-3" \\u \\h '))
    _run(node, _fld("separate"))
    _run(node, _fld("end"))
    return node


def _build_master(tmp_path, name="caption_master.docx"):
    doc = Document()
    doc.styles["Normal"].font.size = Pt(12)
    doc.add_heading("摘要", 1)
    doc.add_paragraph("摘要正文示例内容。")
    doc.add_heading("第1章 绪论", 1)
    doc.add_paragraph("示例正文，不应残留在学生成品中。")
    doc.add_paragraph("图 1.1 示例图标题")
    doc.add_paragraph("表 1.1 示例表标题")
    doc.add_heading("参考文献", 1)
    doc.add_paragraph("[1] 示例文献。")
    path = tmp_path / name
    doc.save(path)
    return path


def _compile(tmp_path, path, **confirm_kwargs):
    template = PaperTemplate(
        id="tpl-" + uuid.uuid4().hex, name="图表编号母版", source_docx="local.docx",
        sections=extract_section_tree(path), styles=import_template_styles(path)["styles"],
        meta_fields=[],
    )
    spec = extract_writing_specification(path)
    defaults = dict(expected_specification_sha256=spec.specification_sha256, accept_recommended=True,
                     remove_template_instructions=True, accept_new_object_defaults=True)
    defaults.update(confirm_kwargs)
    confirmation = ConfirmWritingProfile(**defaults)
    return compile_profile(template, path, confirmation, actor="teacher-caption-test")


def _grouped(signed):
    grouped: dict[str, list] = {}
    for n in flatten(signed.sections):
        if n.type.value != "toc":
            grouped.setdefault(n.type.value, []).append(n)
    return grouped


def _project(signed, *, with_image=False, image_url="", extra_heading2=False):
    grouped = _grouped(signed)
    abstract_n, ch1_n, references_n = grouped["abstract"][0], grouped["heading1"][0], grouped["references"][0]
    ch1_paragraphs = [ParagraphBlock(id="ch1-p", text="学生正文内容。")]
    if with_image:
        ch1_paragraphs.append(ParagraphBlock(id="ch1-fig", type=BlockType.IMAGE,
                                              image=ImageBlock(url=image_url, caption="图1.1 学生图标题")))
    ch1_paragraphs.append(ParagraphBlock(id="ch1-table", type=BlockType.TABLE,
                                          table=TableBlock(rows=2, cols=2, cells=[["A", "B"], ["C", "D"]],
                                                            caption="表1.1 学生表标题")))
    sections = [
        ProjectSection(key=abstract_n.key, type="abstract", title=abstract_n.title,
                       paragraphs=[ParagraphBlock(id="abs-p", text="学生摘要内容。")]),
        ProjectSection(key=ch1_n.key, type="heading1", title=ch1_n.title, paragraphs=ch1_paragraphs),
    ]
    if extra_heading2:
        sec1_n = grouped["heading2"][0]
        sections.append(ProjectSection(key=sec1_n.key, type="heading2", title=sec1_n.title,
                                        paragraphs=[ParagraphBlock(id="sec1-p", text="学生二级正文。")]))
    sections.append(ProjectSection(key=references_n.key, type="references", title=references_n.title,
                                    paragraphs=[ParagraphBlock(id="ref-p", text="[1] 学生文献。")]))
    return WritingProject(id="proj-" + uuid.uuid4().hex, template_id=signed.id,
                           meta={"title": "学生题目"}, sections=sections)


def _render_and_inspect(tmp_path, project, signed, path, monkeypatch, *, suffix=""):
    output = tmp_path / f"output{suffix}.docx"
    original_bytes = path.read_bytes()
    profile = signed.source_execution
    monkeypatch.setenv("PAPERGUARD_SERVER_LAYOUT", "1")

    def roundtrip(source, directory, *, named_destinations=False):
        directory.mkdir()
        shutil.copyfile(source, directory / "updated.docx")
        (directory / "before.pdf").write_bytes(b"fixture")
        (directory / "after.pdf").write_bytes(b"fixture")

    monkeypatch.setattr(office_layout, "_office_roundtrip", roundtrip)
    monkeypatch.setattr(office_layout, "_pdf_state", lambda _: {"page_count": 1, "destinations": [], "fonts": []})
    bookmark_names = office_layout.required_layout_bookmarks(project, profile)
    required_fonts = list(office_layout._required_fonts(project, profile, {}))
    table_targets = office_layout.required_table_row_targets(project, profile)
    table_rows_payload = {"tables": [
        {"bookmark": target["bookmark"], "rows": [{"row": r, "start_page": 1, "end_page": 1}
                                                   for r in range(1, target["row_count"] + 1)]}
        for target in table_targets
    ]}
    probe_result = {"page_count": 1,
                    "extra_bookmarks": [{"bookmark": name, "physical_page": 1} for name in bookmark_names],
                    "table_rows": table_rows_payload, "fonts": required_fonts, "pdf_sha256": "a" * 64}
    monkeypatch.setattr(server_layout, "_probe", lambda *_a, **_kw: copy.deepcopy(probe_result))
    render_master_docx(project, signed, str(output), source_path=str(path))
    output_bytes = output.read_bytes()
    report = inspect_docx_output(output_bytes, project, signed, source_template_bytes=original_bytes)
    return report, output_bytes


@pytest.fixture
def tiny_png(tmp_path):
    path = tmp_path / "tiny.png"
    PILImage.new("RGB", (40, 30), color=(200, 50, 50)).save(path)
    return path


def _patch_image_resolution(monkeypatch, image_path):
    monkeypatch.setattr(master_docx_renderer, "resolve_document_image_path", lambda *_a, **_kw: image_path)
    monkeypatch.setattr(master_docx_check, "resolve_document_image_path", lambda *_a, **_kw: image_path)


# --- Table/figure caption numbering policies (Phase P1-2) ---

def test_caption_policy_dash_pattern_via_confirm_writing_profile(tmp_path, monkeypatch):
    path = _build_master(tmp_path)
    policy = {"figure_pattern": "图 {chapter}-{index}", "table_pattern": "表 {chapter}-{index}", "separator": "space"}
    signed = _compile(tmp_path, path, caption_policy=policy)
    assert signed.source_execution["caption_policy"] == policy
    project = _project(signed)
    report, output_bytes = _render_and_inspect(tmp_path, project, signed, path, monkeypatch, suffix="-dash")
    assert report["status"] == "pass", [(c["rule"], c["object"], c.get("actual"))
                                         for c in report["checks"] if c["status"] != "pass"]
    with zipfile.ZipFile(BytesIO(output_bytes)) as archive:
        text = archive.read("word/document.xml").decode("utf-8", "ignore")
    assert "表 1-1 学生表标题" in text


def test_caption_policy_document_sequential_pattern(tmp_path, monkeypatch):
    path = _build_master(tmp_path)
    policy = {"figure_pattern": "图 {index}", "table_pattern": "表 {index}", "separator": "space"}
    signed = _compile(tmp_path, path, caption_policy=policy)
    project = _project(signed)
    report, output_bytes = _render_and_inspect(tmp_path, project, signed, path, monkeypatch, suffix="-seq")
    assert report["status"] == "pass", [(c["rule"], c["object"], c.get("actual"))
                                         for c in report["checks"] if c["status"] != "pass"]
    with zipfile.ZipFile(BytesIO(output_bytes)) as archive:
        text = archive.read("word/document.xml").decode("utf-8", "ignore")
    assert "表 1 学生表标题" in text


def test_caption_policy_english_pattern_via_confirm_writing_profile_renders_figure_and_table(
    tmp_path, monkeypatch, tiny_png):
    _patch_image_resolution(monkeypatch, tiny_png)
    path = _build_master(tmp_path)
    policy = {"figure_pattern": "Figure {chapter}.{index}", "table_pattern": "Table {chapter}.{index}",
              "separator": "space"}
    signed = _compile(tmp_path, path, caption_policy=policy)
    project = _project(signed, with_image=True, image_url="/media/uploads/fixture.png")
    report, output_bytes = _render_and_inspect(tmp_path, project, signed, path, monkeypatch, suffix="-en")
    assert report["status"] == "pass", [(c["rule"], c["object"], c.get("actual"))
                                         for c in report["checks"] if c["status"] != "pass"]
    with zipfile.ZipFile(BytesIO(output_bytes)) as archive:
        text = archive.read("word/document.xml").decode("utf-8", "ignore")
    assert "Figure 1.1 学生图标题" in text
    assert "Table 1.1 学生表标题" in text


def test_caption_policy_via_semantic_ir_object_policies(tmp_path, monkeypatch):
    path = _build_master(tmp_path)
    semantic_ir = TemplateSemanticIR(
        object_policies=ObjectPoliciesIR(
            caption_policy=CaptionPolicyIR(figure_pattern="Figure {chapter}-{index}",
                                            table_pattern="Table {chapter}-{index}"),
        ),
    )
    signed = _compile(tmp_path, path, semantic_ir=semantic_ir.model_dump(mode="json"))
    assert signed.source_execution["caption_policy"] == {
        "figure_pattern": "Figure {chapter}-{index}", "table_pattern": "Table {chapter}-{index}",
        "separator": "space",
    }
    project = _project(signed)
    report, output_bytes = _render_and_inspect(tmp_path, project, signed, path, monkeypatch, suffix="-semir")
    assert report["status"] == "pass", [(c["rule"], c["object"], c.get("actual"))
                                         for c in report["checks"] if c["status"] != "pass"]
    with zipfile.ZipFile(BytesIO(output_bytes)) as archive:
        text = archive.read("word/document.xml").decode("utf-8", "ignore")
    assert "Table 1-1 学生表标题" in text


def test_caption_policy_invalid_pattern_rejected(tmp_path):
    path = _build_master(tmp_path)
    with pytest.raises(ProfileError):
        _compile(tmp_path, path, caption_policy={"figure_pattern": "图%1.%2", "table_pattern": "表%1.%2"})
    with pytest.raises(ProfileError):
        _compile(tmp_path, path, caption_policy={"figure_pattern": "图 {chapter}.{index}", "separator": "double"})


def test_caption_policy_validate_helper_normalizes_and_fails_closed():
    assert validate_caption_policy({}) == {
        "figure_pattern": "图 {chapter}.{index}", "table_pattern": "表 {chapter}.{index}", "separator": "space",
    }
    with pytest.raises(ProfileError):
        validate_caption_policy({"figure_pattern": "图{chapter}{index}"})
    with pytest.raises(ProfileError):
        validate_caption_policy({"unknown_field": "x"})


def test_caption_policy_tampered_rendered_caption_fails_closed(tmp_path, monkeypatch):
    path = _build_master(tmp_path)
    policy = {"figure_pattern": "图 {chapter}.{index}", "table_pattern": "表 {chapter}-{index}", "separator": "space"}
    signed = _compile(tmp_path, path, caption_policy=policy)
    project = _project(signed)
    report, output_bytes = _render_and_inspect(tmp_path, project, signed, path, monkeypatch, suffix="-tamper")
    assert report["status"] == "pass"

    def mutate(root):
        for t in root.iter(qn("w:t")):
            if t.text and "学生表标题" in t.text:
                t.text = t.text.replace("表 1-1", "表 9-9")

    with zipfile.ZipFile(BytesIO(output_bytes)) as archive:
        parts = {name: archive.read(name) for name in archive.namelist()}
    root = etree.fromstring(parts["word/document.xml"])
    mutate(root)
    parts["word/document.xml"] = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
    tampered = BytesIO()
    with zipfile.ZipFile(tampered, "w", zipfile.ZIP_DEFLATED) as out:
        for name, data in parts.items():
            out.writestr(name, data)
    tampered_report = inspect_docx_output(tampered.getvalue(), project, signed, source_template_bytes=path.read_bytes())
    assert tampered_report["status"] != "pass"
    assert any(c["status"] != "pass" for c in tampered_report["checks"])


def test_default_caption_policy_matches_1101_and_legacy_word_master_6_profile(tmp_path, monkeypatch):
    path = _build_master(tmp_path)
    signed = _compile(tmp_path, path)
    assert signed.source_execution["caption_policy"] == {
        "figure_pattern": "图 {chapter}.{index}", "table_pattern": "表 {chapter}.{index}", "separator": "space",
    }
    project = _project(signed)
    report, output_bytes = _render_and_inspect(tmp_path, project, signed, path, monkeypatch, suffix="-default")
    assert report["status"] == "pass", [(c["rule"], c["object"], c.get("actual"))
                                         for c in report["checks"] if c["status"] != "pass"]
    with zipfile.ZipFile(BytesIO(output_bytes)) as archive:
        text = archive.read("word/document.xml").decode("utf-8", "ignore")
    assert "表 1.1 学生表标题" in text

    # A frozen word-master/6 profile predates caption_policy entirely (the key
    # is simply absent, never present-and-empty). Every helper must degrade
    # to the exact pre-P1-2 1101 formatting for that case, and the legacy
    # per-style caption_number_title_gap override must still take precedence.
    from app.services.caption_numbering import format_figure_caption, format_table_caption, resolve_caption_gap
    assert LEGACY_PROFILE_VERSION == "word-master/6"
    assert format_table_caption(None, 1, 1) == "表 1.1"
    assert format_figure_caption(None, 1, 1) == "图 1.1"
    assert resolve_caption_gap(None, None) == "space"
    assert resolve_caption_gap(None, "one_character") == "one_character"
    assert sign_profile({"compiler_version": LEGACY_PROFILE_VERSION})["signature"]


# --- Static TOC & secondary figure/table list tolerance (Phase P1-2) ---

def _build_static_toc_master(tmp_path):
    doc = Document()
    doc.styles["Normal"].font.size = Pt(12)
    doc.add_heading("摘要", 1)
    doc.add_paragraph("摘要正文示例内容。")
    doc.add_paragraph("目  录")
    doc.styles.add_style("TOC 1", WD_STYLE_TYPE.PARAGRAPH)
    _toc_row(doc, "TOC 1", "第1章 绪论", "3", field=False)
    doc.add_heading("第1章 绪论", 1)
    doc.add_paragraph("示例正文，不应残留在学生成品中。")
    doc.add_paragraph("表 1.1 示例表标题")
    doc.add_heading("参考文献", 1)
    doc.add_paragraph("[1] 示例文献。")
    path = tmp_path / "static_toc_master.docx"
    doc.save(path)
    return path


def test_static_toc_without_word_field_upgrades_to_managed_toc_field(tmp_path, monkeypatch):
    """Phase P1-4b: a clean static (non-field) typed TOC is upgraded into a
    managed Word TOC field -- it must never be carried into a student export
    unchanged (stale entries / stale page numbers)."""
    path = _build_static_toc_master(tmp_path)
    signed = _compile(tmp_path, path, remove_unmatched_toc_entries=True)
    profile = signed.source_execution
    assert profile["toc_active"] is True
    assert profile["toc_mode"] == "static_upgrade"
    assert profile["toc_range_paths"]
    assert profile["toc_entries"] and profile["toc_entries"][0]["target_title"] == "第1章 绪论"


def test_static_toc_upgrade_renders_rebuilt_entries_with_no_stale_master_strings(tmp_path, monkeypatch):
    """A student renaming the one chapter on a static-TOC master must never
    see the master's stale typed TOC row carried into their export."""
    path = _build_static_toc_master(tmp_path)
    signed = _compile(tmp_path, path, remove_unmatched_toc_entries=True)
    grouped = _grouped(signed)
    abstract_n, ch1_n, references_n = grouped["abstract"][0], grouped["heading1"][0], grouped["references"][0]
    renamed_title = "第1章 学生自定义标题"
    sections = [
        ProjectSection(key=abstract_n.key, type="abstract", title=abstract_n.title,
                       paragraphs=[ParagraphBlock(id="abs-p", text="学生摘要内容。")]),
        ProjectSection(key=ch1_n.key, type="heading1", title=renamed_title,
                       paragraphs=[ParagraphBlock(id="ch1-p", text="学生正文内容。")]),
        ProjectSection(key=references_n.key, type="references", title=references_n.title,
                       paragraphs=[ParagraphBlock(id="ref-p", text="[1] 学生文献。")]),
    ]
    project = WritingProject(id="proj-" + uuid.uuid4().hex, template_id=signed.id,
                              meta={"title": "学生题目"}, sections=sections)
    # The Office-dependent layout-refresh pass that resolves a live TOC
    # field's final row text needs real Word/LibreOffice and is out of scope
    # here; this test is about the renderer itself never carrying the
    # master's stale typed TOC row into the export, which happens before
    # that refresh step runs, so the refresh step is stubbed out instead of
    # exercised.
    monkeypatch.setattr(office_layout, "refresh_master_layout", lambda *a, **kw: None)
    monkeypatch.setenv("PAPERGUARD_SERVER_LAYOUT", "1")
    output = tmp_path / "output-static-upgrade.docx"
    render_master_docx(project, signed, str(output), source_path=str(path))
    with zipfile.ZipFile(output) as archive:
        text = archive.read("word/document.xml").decode("utf-8", "ignore")
    assert "目录将在发布时更新" in text
    assert "第1章 绪论" not in text
    assert renamed_title in text


def _build_secondary_toc_master(tmp_path):
    doc = Document()
    doc.styles["Normal"].font.size = Pt(12)
    doc.add_heading("摘要", 1)
    doc.add_paragraph("摘要正文示例内容。")
    doc.add_paragraph("目  录")
    doc.styles.add_style("TOC 1", WD_STYLE_TYPE.PARAGRAPH)
    _toc_row(doc, "TOC 1", "第1章 绪论", "3", field=True)
    doc.add_paragraph("图目录")
    _field_only_paragraph(doc)
    doc.add_heading("第1章 绪论", 1)
    doc.add_paragraph("示例正文，不应残留在学生成品中。")
    doc.add_paragraph("表 1.1 示例表标题")
    doc.add_heading("参考文献", 1)
    doc.add_paragraph("[1] 示例文献。")
    path = tmp_path / "secondary_toc_master.docx"
    doc.save(path)
    return path


def test_primary_toc_with_secondary_figure_list_compiles_cleanly(tmp_path, monkeypatch):
    path = _build_secondary_toc_master(tmp_path)
    signed = _compile(tmp_path, path, remove_unmatched_toc_entries=True)
    profile = signed.source_execution
    assert profile["toc_active"] is True
    assert profile["toc_mode"] == "word_field"
    assert len(profile["secondary_toc_lists"]) == 1
    assert profile["secondary_toc_lists"][0]["heading"] == "图目录"


def _build_blank_spacer_toc_master(tmp_path):
    doc = Document()
    doc.styles["Normal"].font.size = Pt(12)
    doc.add_heading("摘要", 1)
    doc.add_paragraph("摘要正文示例内容。")
    doc.add_paragraph("目  录")
    doc.styles.add_style("TOC 1", WD_STYLE_TYPE.PARAGRAPH)
    doc.styles.add_style("TOC 2", WD_STYLE_TYPE.PARAGRAPH)
    _toc_row(doc, "TOC 1", "第1章 绪论", "3", field=True)
    doc.add_paragraph("")
    _toc_row(doc, "TOC 2", "1.1 概述", "4")
    doc.add_heading("第1章 绪论", 1)
    doc.add_paragraph("示例正文，不应残留在学生成品中。")
    doc.add_heading("1.1 概述", 2)
    doc.add_paragraph("示例二级正文。")
    doc.add_paragraph("表 1.1 示例表标题")
    doc.add_heading("参考文献", 1)
    doc.add_paragraph("[1] 示例文献。")
    path = tmp_path / "blank_spacer_toc_master.docx"
    doc.save(path)
    return path


def test_toc_with_blank_spacer_paragraph_compiles_cleanly(tmp_path, monkeypatch):
    path = _build_blank_spacer_toc_master(tmp_path)
    signed = _compile(tmp_path, path, remove_unmatched_toc_entries=True)
    profile = signed.source_execution
    assert profile["toc_active"] is True
    assert profile["toc_mode"] == "word_field"
