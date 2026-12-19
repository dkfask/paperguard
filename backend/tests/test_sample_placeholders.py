"""Phase P0-2a: version-bound word-master/7 signing and sample placeholder
stripping — backward compatibility, detection, confirmation, output checks.
"""
import uuid
import zipfile
from io import BytesIO

import pytest
from docx import Document
from docx.enum.section import WD_SECTION_START
from docx.oxml import OxmlElement
from docx.shared import Pt
from lxml import etree

from app.core.extract.specification import extract_writing_specification
from app.core.extract.xml_utils import qn
from app.core.export.docx_exporter import export_project_to_docx
from app.models.project import ParagraphBlock, ProjectSection, WritingProject
from app.models.template import MetaField, PaperTemplate
from app.services.docx_output_check import inspect_docx_output
from app.services.import_template import extract_section_tree, import_template_styles
from app.services.sample_placeholders import (
    CODE_CHART_NOT_MAPPED, CODE_EQUATION_OMML, detect_sample_placeholder_candidates,
    validate_sample_placeholder_removals,
)
from app.services.source_template_profile import (
    ConfirmWritingProfile, LEGACY_PROFILE_VERSION, PROFILE_VERSION, ProfileError,
    compile_profile, flatten, sign_profile, verify_profile,
)
from app.services.template_admission import assess_paper_template

M_NS = "http://schemas.openxmlformats.org/officeDocument/2006/math"
A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
_CHECK_NS = {"m": M_NS, "a": A_NS}


def _rewrite(data, part_name, mutate):
    with zipfile.ZipFile(BytesIO(data)) as archive:
        parts = {name: archive.read(name) for name in archive.namelist()}
    root = etree.fromstring(parts[part_name])
    mutate(root)
    parts[part_name] = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
    out = BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target:
        for name, value in parts.items():
            target.writestr(name, value)
    return out.getvalue()


def _insert_after_first_paragraph(body, node):
    first_p = body.find(qn("w:p"))
    index = list(body).index(first_p) if first_p is not None else 0
    body.insert(index + 1, node)


def _add_equation(root):
    paragraph = etree.Element(qn("w:p"))
    math = etree.SubElement(paragraph, f"{{{M_NS}}}oMath")
    run = etree.SubElement(math, f"{{{M_NS}}}r")
    text = etree.SubElement(run, f"{{{M_NS}}}t")
    text.text = "x=1"
    _insert_after_first_paragraph(root.find(qn("w:body")), paragraph)


def _add_chart(root):
    paragraph = etree.Element(qn("w:p"))
    run = etree.SubElement(paragraph, qn("w:r"))
    drawing = etree.SubElement(run, qn("w:drawing"))
    graphic = etree.SubElement(drawing, f"{{{A_NS}}}graphic")
    graphic_data = etree.SubElement(graphic, f"{{{A_NS}}}graphicData")
    graphic_data.set("uri", "http://schemas.openxmlformats.org/drawingml/2006/chart")
    _insert_after_first_paragraph(root.find(qn("w:body")), paragraph)


def _build_master(tmp_path, *, with_sample_objects=False):
    doc = Document()
    normal = doc.styles["Normal"]
    normal.font.size = Pt(12)
    normal.font.name = "Times New Roman"
    normal.element.get_or_add_rPr().rFonts.set(qn("w:eastAsia"), "宋体")
    normal.paragraph_format.line_spacing = 1.5
    doc.add_paragraph("毕业设计报告")
    doc.add_paragraph("题目：原示例题目")
    table = doc.add_table(rows=2, cols=2)
    for row, label in zip(table.rows, ["学生姓名：", "学生学号："]):
        row.cells[0].text = label
        row.cells[1].text = ""
    doc.sections[0].header.paragraphs[0].text = "固定校名与页眉"
    footer = doc.sections[0].footer.paragraphs[0]
    field = OxmlElement("w:fldSimple"); field.set(qn("w:instr"), "PAGE"); footer._p.append(field)
    doc.add_section(WD_SECTION_START.NEW_PAGE)
    doc.add_heading("摘要", 1); doc.add_paragraph("摘要正文示例内容。")
    doc.add_heading("第1章 概述", 1); doc.add_paragraph("这是源模板的示例正文。")
    path = tmp_path / "master.docx"
    doc.save(path)
    if with_sample_objects:
        data = _rewrite(path.read_bytes(), "word/document.xml", _add_equation)
        data = _rewrite(data, "word/document.xml", _add_chart)
        path.write_bytes(data)
    template = PaperTemplate(
        id="tpl-" + uuid.uuid4().hex, name="示例母版", source_docx="local.docx",
        sections=extract_section_tree(path), styles=import_template_styles(path)["styles"],
        meta_fields=[MetaField(key="title", label="题目"), MetaField(key="author", label="姓名"),
                     MetaField(key="student_id", label="学号")],
    )
    return path, template


def test_legacy_word_master_6_profile_still_verifies_renders_and_checks(tmp_path):
    path, template = _build_master(tmp_path)
    spec = extract_writing_specification(path)
    confirmation = ConfirmWritingProfile(
        expected_specification_sha256=spec.specification_sha256,
        accept_recommended=True, remove_template_instructions=True,
        accept_new_object_defaults=True,
    )
    signed = compile_profile(template, path, confirmation, actor="teacher-test")
    assert signed.source_execution["compiler_version"] == PROFILE_VERSION

    legacy_profile = dict(signed.source_execution)
    legacy_profile["compiler_version"] = LEGACY_PROFILE_VERSION
    legacy_profile.pop("sample_placeholder_removals", None)
    legacy = signed.model_copy(update={"source_execution": sign_profile(legacy_profile)})

    verified = verify_profile(legacy, path.read_bytes())
    assert verified["compiler_version"] == LEGACY_PROFILE_VERSION

    project = WritingProject(
        id="proj-" + uuid.uuid4().hex, template_id=legacy.id,
        meta={"title": "学生题目", "author": "测试学生", "student_id": "LOCAL-001"},
        sections=[ProjectSection(key=n.key, type=n.type, title=n.title,
                                  paragraphs=[ParagraphBlock(id=n.key + "-p", text="学生正文内容。")])
                  for n in flatten(legacy.sections) if n.type.value not in {"cover", "toc"}],
    )
    out = tmp_path / "legacy-output.docx"
    export_project_to_docx(project, legacy, str(out), template_path=str(path))
    report = inspect_docx_output(out.read_bytes(), project, legacy, source_template_bytes=path.read_bytes())
    assert report["status"] == "pass"


def test_admission_hard_blocks_sample_objects_and_exposes_candidates(tmp_path):
    path, template = _build_master(tmp_path, with_sample_objects=True)
    report = assess_paper_template(template, path.read_bytes())
    assert report["status"] == "blocked"
    codes = {item["code"] for item in report["blockers"]}
    assert CODE_EQUATION_OMML in codes and CODE_CHART_NOT_MAPPED in codes
    candidates = report["sample_placeholder_candidates"]
    assert {item["code"] for item in candidates} == {CODE_EQUATION_OMML, CODE_CHART_NOT_MAPPED}
    assert len({item["node_id"] for item in candidates}) == 2
    assert all(item["part"] == "word/document.xml" for item in candidates)


def test_unknown_confirmed_sample_placeholder_id_is_rejected(tmp_path):
    path, template = _build_master(tmp_path, with_sample_objects=True)
    candidates = detect_sample_placeholder_candidates(path.read_bytes())
    with pytest.raises(ProfileError):
        validate_sample_placeholder_removals(candidates, ["forged-node-id"])

    spec = extract_writing_specification(path)
    confirmation = ConfirmWritingProfile(
        expected_specification_sha256=spec.specification_sha256,
        accept_recommended=True, remove_template_instructions=True,
        accept_new_object_defaults=True, confirmed_sample_placeholder_ids=["forged-node-id"],
    )
    with pytest.raises(ProfileError):
        compile_profile(template, path, confirmation, actor="teacher-test")


def test_partial_confirmation_still_hard_blocks(tmp_path):
    path, template = _build_master(tmp_path, with_sample_objects=True)
    candidates = detect_sample_placeholder_candidates(path.read_bytes())
    equation_id = next(c["node_id"] for c in candidates if c["code"] == CODE_EQUATION_OMML)
    spec = extract_writing_specification(path)
    confirmation = ConfirmWritingProfile(
        expected_specification_sha256=spec.specification_sha256,
        accept_recommended=True, remove_template_instructions=True,
        accept_new_object_defaults=True, confirmed_sample_placeholder_ids=[equation_id],
    )
    signed = compile_profile(template, path, confirmation, actor="teacher-test")
    report = assess_paper_template(signed, path.read_bytes())
    assert report["status"] == "blocked"
    codes = {item["code"] for item in report["blockers"]}
    assert CODE_CHART_NOT_MAPPED in codes
    assert CODE_EQUATION_OMML not in codes
    assert any(item["code"] == CODE_EQUATION_OMML for item in report.get("resolved_findings", []))


def test_full_confirmation_clears_admission_strips_output_and_keeps_master_untouched(tmp_path):
    path, template = _build_master(tmp_path, with_sample_objects=True)
    original_bytes = path.read_bytes()
    all_ids = [c["node_id"] for c in detect_sample_placeholder_candidates(original_bytes)]
    spec = extract_writing_specification(path)
    confirmation = ConfirmWritingProfile(
        expected_specification_sha256=spec.specification_sha256,
        accept_recommended=True, remove_template_instructions=True,
        accept_new_object_defaults=True, confirmed_sample_placeholder_ids=all_ids,
    )
    signed = compile_profile(template, path, confirmation, actor="teacher-test")
    assert signed.source_execution["compiler_version"] == PROFILE_VERSION
    assert {item["node_id"] for item in signed.source_execution["sample_placeholder_removals"]} == set(all_ids)

    report = assess_paper_template(signed, original_bytes)
    codes = {item["code"] for item in report["blockers"]}
    assert CODE_EQUATION_OMML not in codes and CODE_CHART_NOT_MAPPED not in codes

    project = WritingProject(
        id="proj-" + uuid.uuid4().hex, template_id=signed.id,
        meta={"title": "学生题目", "author": "测试学生", "student_id": "LOCAL-001"},
        sections=[ProjectSection(key=n.key, type=n.type, title=n.title,
                                  paragraphs=[ParagraphBlock(id=n.key + "-p", text="学生正文内容。")])
                  for n in flatten(signed.sections) if n.type.value not in {"cover", "toc"}],
    )
    out = tmp_path / "stripped-output.docx"
    export_project_to_docx(project, signed, str(out), template_path=str(path))
    output_data = out.read_bytes()
    report2 = inspect_docx_output(output_data, project, signed, source_template_bytes=original_bytes)
    assert report2["status"] == "pass"
    assert any(item["rule"] == "master.sample_placeholders_stripped" and item["status"] == "pass"
               for item in report2["checks"])

    with zipfile.ZipFile(BytesIO(output_data)) as archive:
        exported = etree.fromstring(archive.read("word/document.xml"))
    assert not exported.xpath(".//m:oMath | .//m:oMathPara", namespaces=_CHECK_NS)
    assert not exported.xpath(".//a:graphicData[contains(@uri,'/chart')]", namespaces=_CHECK_NS)
    assert path.read_bytes() == original_bytes


def test_leaked_placeholder_in_output_is_detected(tmp_path):
    path, template = _build_master(tmp_path, with_sample_objects=True)
    original_bytes = path.read_bytes()
    all_ids = [c["node_id"] for c in detect_sample_placeholder_candidates(original_bytes)]
    spec = extract_writing_specification(path)
    confirmation = ConfirmWritingProfile(
        expected_specification_sha256=spec.specification_sha256,
        accept_recommended=True, remove_template_instructions=True,
        accept_new_object_defaults=True, confirmed_sample_placeholder_ids=all_ids,
    )
    signed = compile_profile(template, path, confirmation, actor="teacher-test")
    project = WritingProject(
        id="proj-" + uuid.uuid4().hex, template_id=signed.id,
        meta={"title": "学生题目", "author": "测试学生", "student_id": "LOCAL-001"},
        sections=[ProjectSection(key=n.key, type=n.type, title=n.title,
                                  paragraphs=[ParagraphBlock(id=n.key + "-p", text="学生正文内容。")])
                  for n in flatten(signed.sections) if n.type.value not in {"cover", "toc"}],
    )
    out = tmp_path / "tampered-output.docx"
    export_project_to_docx(project, signed, str(out), template_path=str(path))
    tampered = _rewrite(out.read_bytes(), "word/document.xml", _add_equation)
    report = inspect_docx_output(tampered, project, signed, source_template_bytes=original_bytes)
    assert report["status"] == "fail"
    assert any(item["rule"] == "master.sample_placeholders_stripped" and item["status"] == "fail"
               for item in report["checks"])
