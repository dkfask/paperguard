"""Regression tests for PR hotfix: semantic XPath namespaces, server_layout dynamic chapters, and declaration policy styles."""
from __future__ import annotations

import copy
import hashlib
import io
import shutil
import uuid
import zipfile
from pathlib import Path

import pytest
from docx import Document
from docx.enum.style import WD_STYLE_TYPE
from docx.shared import Pt
from lxml import etree

from app.core.extract.specification import extract_writing_specification
from app.core.extract.xml_utils import NS, qn
from app.core.feature_flags import manuscript_import_enabled
from app.services.template_llm_compiler import TemplateSemanticIR
from app.models.project import ParagraphBlock, ProjectSection, WritingProject
from app.models.template import PaperTemplate
from app.services import office_layout, server_layout
from app.services.import_template import extract_section_tree, import_template_styles
from app.services.master_docx_check import inspect_master_output
from app.services.master_docx_renderer import render_master_docx
from app.services.policy_resolver import apply_requirement_format_overrides
from app.services.source_template_profile import (
    ConfirmWritingProfile, ProfileError, compile_profile, flatten,
    resolve_effective_headings, sign_profile, verify_profile,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _compile_template(path: Path, *, semantic_ir: TemplateSemanticIR | None = None,
                      remove_template_instructions: bool = True,
                      chapter_policy_mode: str | None = None) -> PaperTemplate:
    spec = extract_writing_specification(path)
    template = PaperTemplate(
        id="tpl-" + uuid.uuid4().hex[:12],
        name="回归测试母版",
        source_docx=str(path),
        sections=extract_section_tree(path),
        styles=import_template_styles(path)["styles"],
        meta_fields=[],
    )
    confirmation = ConfirmWritingProfile(
        expected_specification_sha256=spec.specification_sha256,
        accept_recommended=True,
        remove_template_instructions=remove_template_instructions,
        accept_new_object_defaults=True,
        semantic_ir=semantic_ir,
        chapter_policy_mode=chapter_policy_mode,
    )
    return compile_profile(template, path, confirmation, actor="teacher-test")


def _project_section(key: str, kind: str, title: str, text: str = "学生正文内容。") -> ProjectSection:
    return ProjectSection(
        key=key,
        type=kind,
        title=title,
        paragraphs=[ParagraphBlock(id=f"{key}-p", text=text)],
    )


def _strip_unused_ns_prefixes(docx_bytes: bytes, prefixes_to_drop: set[str]) -> bytes:
    """Re-serialize word/document.xml dropping unused declarations for prefixes_to_drop."""
    with zipfile.ZipFile(io.BytesIO(docx_bytes)) as src:
        parts = {name: src.read(name) for name in src.namelist()}
    root = etree.fromstring(parts["word/document.xml"])
    # Drop mc:Ignorable when stripping mc so lxml does not re-declare xmlns:mc.
    if "mc" in prefixes_to_drop:
        for elem in root.iter():
            for key in list(elem.attrib):
                if key.startswith("{http://schemas.openxmlformats.org/markup-compatibility/2006}"):
                    del elem.attrib[key]
    etree.cleanup_namespaces(root)
    parts["word/document.xml"] = etree.tostring(
        root, xml_declaration=True, encoding="UTF-8", standalone=True,
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as dst:
        for name, data in parts.items():
            dst.writestr(name, data)
    return buf.getvalue()


def _inject_vml_drawing_callout(docx_bytes: bytes, text: str) -> bytes:
    """Add an mc:AlternateContent containing both DrawingML (wp/a/wps) and VML (v) callout textboxes."""
    import io

    callout_xml = f"""
    <w:p xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"
         xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"
         xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
         xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"
         xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape"
         xmlns:v="urn:schemas-microsoft-com:vml">
      <w:r>
        <mc:AlternateContent>
          <mc:Choice Requires="wps">
            <w:drawing>
              <wp:anchor>
                <a:graphic>
                  <a:graphicData>
                    <wps:wsp>
                      <wps:txbx>
                        <w:txbxContent>
                          <w:p><w:r><w:t>{text}</w:t></w:r></w:p>
                        </w:txbxContent>
                      </wps:txbx>
                    </wps:wsp>
                  </a:graphicData>
                </a:graphic>
              </wp:anchor>
            </w:drawing>
          </mc:Choice>
          <mc:Fallback>
            <w:pict>
              <v:shape>
                <v:textbox>
                  <w:txbxContent>
                    <w:p><w:r><w:t>{text}</w:t></w:r></w:p>
                  </w:txbxContent>
                </v:textbox>
              </v:shape>
            </w:pict>
          </mc:Fallback>
        </mc:AlternateContent>
      </w:r>
    </w:p>
    """
    with zipfile.ZipFile(io.BytesIO(docx_bytes)) as src:
        parts = {name: src.read(name) for name in src.namelist()}
    root = etree.fromstring(parts["word/document.xml"])
    body = root.find(qn("w:body"))
    sect_pr = body.find(qn("w:sectPr"))
    callout_el = etree.fromstring(callout_xml)
    if sect_pr is not None:
        body.insert(body.index(sect_pr), callout_el)
    else:
        body.append(callout_el)
    parts["word/document.xml"] = etree.tostring(
        root, xml_declaration=True, encoding="UTF-8", standalone=True,
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as dst:
        for name, data in parts.items():
            dst.writestr(name, data)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Fix 1: Merged source + standard OOXML namespaces for semantic XPath checks
# ---------------------------------------------------------------------------

def test_semantic_removal_xpath_survives_stripped_ooxml_prefixes(tmp_path):
    doc = Document()
    doc.styles["Normal"].font.size = Pt(12)
    doc.add_heading("第1章 绪论", 1)
    doc.add_paragraph("正常正文段落。")
    raw_path = tmp_path / "base.docx"
    doc.save(raw_path)

    source_bytes = _inject_vml_drawing_callout(raw_path.read_bytes(), "填写说明：请删除此批注框")
    source_path = tmp_path / "callout_master.docx"
    source_path.write_bytes(source_bytes)

    published = _compile_template(source_path)
    # Build a signed profile whose semantic_instruction_removals use prefixes
    # (mc/wp/a/wps/v) that vanish once the callout paragraph is stripped.
    profile = copy.deepcopy(published.source_execution)
    profile["semantic_instruction_removals"] = [
        {
            "node_id": "callout-choice",
            "part": "word/document.xml",
            "location": ".//mc:AlternateContent/mc:Choice//wp:anchor//a:graphicData/wps:wsp",
            "kind": "instruction",
        },
        {
            "node_id": "callout-fallback",
            "part": "word/document.xml",
            "location": ".//mc:AlternateContent/mc:Fallback//v:shape/v:textbox",
            "kind": "instruction",
        },
    ]
    published.source_execution = sign_profile(profile)

    sections = [
        _project_section(s.key, s.type.value, s.title)
        for s in flatten(published.sections)
        if s.type.value != "toc"
    ]
    project = WritingProject(id="proj-ns", template_id=published.id, meta={}, sections=sections)
    out_path = tmp_path / "callout_out.docx"
    render_master_docx(project, published, str(out_path), source_path=str(source_path))

    # Simulate rendered document having none of the stripped callouts or their ns prefixes.
    import io

    with zipfile.ZipFile(io.BytesIO(out_path.read_bytes())) as zf:
        out_parts = {name: zf.read(name) for name in zf.namelist()}
    out_root = etree.fromstring(out_parts["word/document.xml"])
    for elem in list(out_root.xpath(".//*[local-name()='AlternateContent']")):
        parent = elem.getparent()
        if parent is not None:
            parent.remove(elem)
    out_parts["word/document.xml"] = etree.tostring(
        out_root, xml_declaration=True, encoding="UTF-8", standalone=True,
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as dst:
        for name, data in out_parts.items():
            dst.writestr(name, data)
    cleaned_out = _strip_unused_ns_prefixes(buf.getvalue(), {"mc", "wp", "a", "wps", "v"})

    # Confirm the rendered XML really dropped those prefixes.
    with zipfile.ZipFile(io.BytesIO(cleaned_out)) as zf:
        rendered_root = etree.fromstring(zf.read("word/document.xml"))
    declared = {
        k for el in rendered_root.iter() for k in el.nsmap if k
    }
    assert not (declared & {"mc", "wp", "a", "wps", "v"})

    report = {"checks": []}
    inspect_master_output(cleaned_out, project, published, source_bytes, report)
    semantic_checks = [c for c in report["checks"] if c["rule"] == "master.semantic_instructions_stripped"]
    assert len(semantic_checks) == 1
    assert semantic_checks[0]["status"] == "pass"
    assert not any(c["rule"] == "master.inspectable" for c in report["checks"])


def test_semantic_removal_xpath_still_fails_when_callout_not_stripped(tmp_path):
    doc = Document()
    doc.styles["Normal"].font.size = Pt(12)
    doc.add_heading("第1章 绪论", 1)
    doc.add_paragraph("正常正文段落。")
    raw_path = tmp_path / "base_leak.docx"
    doc.save(raw_path)

    source_bytes = _inject_vml_drawing_callout(raw_path.read_bytes(), "填写说明：未删除的说明框")
    source_path = tmp_path / "callout_leak_master.docx"
    source_path.write_bytes(source_bytes)

    published = _compile_template(source_path)
    profile = copy.deepcopy(published.source_execution)
    profile["semantic_instruction_removals"] = [
        {
            "node_id": "callout-choice",
            "part": "word/document.xml",
            "location": ".//mc:AlternateContent/mc:Choice//wp:anchor//a:graphicData/wps:wsp",
            "kind": "instruction",
        },
        {
            "node_id": "callout-fallback",
            "part": "word/document.xml",
            "location": ".//mc:AlternateContent/mc:Fallback//v:shape/v:textbox",
            "kind": "instruction",
        },
    ]
    published.source_execution = sign_profile(profile)

    sections = [
        _project_section(s.key, s.type.value, s.title)
        for s in flatten(published.sections)
        if s.type.value != "toc"
    ]
    project = WritingProject(id="proj-ns-leak", template_id=published.id, meta={}, sections=sections)
    out_path = tmp_path / "callout_leak_out.docx"
    render_master_docx(project, published, str(out_path), source_path=str(source_path))

    # Re-inject the unstripped callout into the output DOCX to assert fail-closed leak detection.
    leaked_out = _inject_vml_drawing_callout(out_path.read_bytes(), "填写说明：未删除的说明框")
    report = {"checks": []}
    inspect_master_output(leaked_out, project, published, source_bytes, report)
    semantic_checks = [c for c in report["checks"] if c["rule"] == "master.semantic_instructions_stripped"]
    assert len(semantic_checks) == 1
    assert semantic_checks[0]["status"] == "fail"
    assert {item["node_id"] for item in semantic_checks[0]["actual"]} == {"callout-choice", "callout-fallback"}


def test_semantic_removal_xpath_still_fails_closed_on_malformed_xpath(tmp_path):
    doc = Document()
    doc.styles["Normal"].font.size = Pt(12)
    doc.add_heading("第1章 绪论", 1)
    doc.add_paragraph("正常正文段落。")
    source_path = tmp_path / "bad_xpath.docx"
    doc.save(source_path)

    published = _compile_template(source_path)
    sections = [
        _project_section(s.key, s.type.value, s.title)
        for s in flatten(published.sections)
        if s.type.value != "toc"
    ]
    project = WritingProject(id="proj-bad-xpath", template_id=published.id, meta={}, sections=sections)
    out_path = tmp_path / "bad_xpath_out.docx"
    render_master_docx(project, published, str(out_path), source_path=str(source_path))

    # Sign an invalid XPath prefix after rendering so we assert inspect_master_output itself fails closed.
    profile = copy.deepcopy(published.source_execution)
    profile["semantic_instruction_removals"] = [
        {
            "node_id": "bogus-node",
            "part": "word/document.xml",
            "location": ".//bogusns:nonexistent",
            "kind": "instruction",
        },
    ]
    published.source_execution = sign_profile(profile)

    report = {"checks": []}
    inspect_master_output(out_path.read_bytes(), project, published, source_path.read_bytes(), report)
    inspectable = [c for c in report["checks"] if c["rule"] == "master.inspectable"]
    assert len(inspectable) == 1
    assert inspectable[0]["status"] == "fail"
    assert inspectable[0]["actual"] == "XPathEvalError"


def test_semantic_removal_shifted_index_does_not_false_positive_on_moved_heading(tmp_path):
    doc = Document()
    doc.styles["Normal"].font.size = Pt(12)
    doc.add_heading("摘要", 1)
    instr = doc.add_paragraph("（示例，请按实际课题改写）这是一段必须删除的摘要说明文字。")
    instr_text = instr.text
    doc.add_heading("Abstract", 1)
    doc.add_paragraph("English abstract body.")
    doc.add_heading("第1章 绪论", 1)
    doc.add_paragraph("第一章正文。")
    source_path = tmp_path / "shifted_pos.docx"
    doc.save(source_path)

    published = _compile_template(source_path)
    profile = copy.deepcopy(published.source_execution)
    profile["semantic_instruction_removals"] = [
        {
            "node_id": "p:1",
            "part": "word/document.xml",
            "location": "/w:document/w:body/w:p[2]",
            "kind": "example_body",
        },
    ]
    published.source_execution = sign_profile(profile)

    sections = [
        _project_section(s.key, s.type.value, s.title)
        for s in flatten(published.sections)
        if s.type.value != "toc"
    ]
    project = WritingProject(id="proj-shifted-pos", template_id=published.id, meta={}, sections=sections)
    out_path = tmp_path / "shifted_pos_out.docx"
    render_master_docx(project, published, str(out_path), source_path=str(source_path))

    # Shift rendered paragraphs so /w:document/w:body/w:p[2] now holds a legitimate heading/text
    # while the original instruction text is completely absent.
    with zipfile.ZipFile(io.BytesIO(out_path.read_bytes())) as zf:
        parts = {name: zf.read(name) for name in zf.namelist()}
    out_root = etree.fromstring(parts["word/document.xml"])
    body = out_root.find(qn("w:body"))
    paragraphs = body.findall(qn("w:p"))
    assert all("".join(t.text or "" for t in p.findall(".//" + qn("w:t"))).strip() != instr_text for p in paragraphs)
    # Remove any blank skeleton before Abstract so p[2] explicitly holds shifted content.
    while len(body.findall(qn("w:p"))) >= 2:
        second = body.findall(qn("w:p"))[1]
        if "".join(t.text or "" for t in second.findall(".//" + qn("w:t"))).strip():
            break
        body.remove(second)
    second_text = "".join(t.text or "" for t in body.findall(qn("w:p"))[1].findall(".//" + qn("w:t"))).strip()
    assert second_text and second_text != instr_text
    parts["word/document.xml"] = etree.tostring(out_root, xml_declaration=True, encoding="UTF-8", standalone=True)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as dst:
        for name, data in parts.items():
            dst.writestr(name, data)

    report = {"checks": []}
    inspect_master_output(buf.getvalue(), project, published, source_path.read_bytes(), report)
    sem_checks = [c for c in report["checks"] if c["rule"] == "master.semantic_instructions_stripped"]
    assert len(sem_checks) == 1
    assert sem_checks[0]["status"] == "pass", sem_checks[0]


def test_semantic_removal_still_fails_when_unstripped_instruction_shifts_index(tmp_path):
    doc = Document()
    doc.styles["Normal"].font.size = Pt(12)
    doc.add_heading("摘要", 1)
    instr_text = "（示例，请按实际课题改写）这段未删除的模板说明被移位到了更后面的段落。"
    doc.add_paragraph(instr_text)
    doc.add_heading("第1章 绪论", 1)
    doc.add_paragraph("第一章正文。")
    source_path = tmp_path / "shifted_leak.docx"
    doc.save(source_path)

    published = _compile_template(source_path)
    profile = copy.deepcopy(published.source_execution)
    profile["semantic_instruction_removals"] = [
        {
            "node_id": "p:1",
            "part": "word/document.xml",
            "location": "/w:document/w:body/w:p[2]",
            "kind": "example_body",
        },
    ]
    published.source_execution = sign_profile(profile)

    sections = [
        _project_section(s.key, s.type.value, s.title)
        for s in flatten(published.sections)
        if s.type.value != "toc"
    ]
    project = WritingProject(id="proj-shifted-leak", template_id=published.id, meta={}, sections=sections)
    out_path = tmp_path / "shifted_leak_out.docx"
    render_master_docx(project, published, str(out_path), source_path=str(source_path))

    # Re-insert the instruction paragraph at the END (far from /w:document/w:body/w:p[2]).
    with zipfile.ZipFile(io.BytesIO(out_path.read_bytes())) as zf:
        parts = {name: zf.read(name) for name in zf.namelist()}
    out_root = etree.fromstring(parts["word/document.xml"])
    body = out_root.find(qn("w:body"))
    leaked_p = etree.Element(qn("w:p"))
    r = etree.SubElement(leaked_p, qn("w:r"))
    t = etree.SubElement(r, qn("w:t"))
    t.text = instr_text
    sect_pr = body.find(qn("w:sectPr"))
    body.insert(body.index(sect_pr), leaked_p) if sect_pr is not None else body.append(leaked_p)
    parts["word/document.xml"] = etree.tostring(out_root, xml_declaration=True, encoding="UTF-8", standalone=True)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as dst:
        for name, data in parts.items():
            dst.writestr(name, data)

    report = {"checks": []}
    inspect_master_output(buf.getvalue(), project, published, source_path.read_bytes(), report)
    sem_checks = [c for c in report["checks"] if c["rule"] == "master.semantic_instructions_stripped"]
    assert len(sem_checks) == 1
    assert sem_checks[0]["status"] == "fail"
    assert sem_checks[0]["actual"] == [{"node_id": "p:1", "location": "/w:document/w:body/w:p[2]"}]


def test_semantic_removal_fails_closed_when_location_missing_in_source(tmp_path):
    doc = Document()
    doc.styles["Normal"].font.size = Pt(12)
    doc.add_heading("第1章 绪论", 1)
    doc.add_paragraph("正常正文段落。")
    source_path = tmp_path / "missing_src.docx"
    doc.save(source_path)

    published = _compile_template(source_path)
    sections = [
        _project_section(s.key, s.type.value, s.title)
        for s in flatten(published.sections)
        if s.type.value != "toc"
    ]
    project = WritingProject(id="proj-missing-src", template_id=published.id, meta={}, sections=sections)
    out_path = tmp_path / "missing_src_out.docx"
    render_master_docx(project, published, str(out_path), source_path=str(source_path))

    profile = copy.deepcopy(published.source_execution)
    profile["semantic_instruction_removals"] = [
        {
            "node_id": "ghost-node",
            "part": "word/document.xml",
            "location": "/w:document/w:body/w:p[999]",
            "kind": "example_body",
        },
    ]
    published.source_execution = sign_profile(profile)

    report = {"checks": []}
    inspect_master_output(out_path.read_bytes(), project, published, source_path.read_bytes(), report)
    sem_checks = [c for c in report["checks"] if c["rule"] == "master.semantic_instructions_stripped"]
    assert len(sem_checks) == 1
    assert sem_checks[0]["status"] == "fail"
    assert sem_checks[0]["actual"][0]["reason"] == "missing_in_source"


def test_semantic_removal_detects_partial_strip_leak(tmp_path):
    doc = Document()
    doc.styles["Normal"].font.size = Pt(12)
    doc.add_heading("第1章 绪论", 1)
    doc.add_paragraph("填写说明：A；填写说明：B")
    source_path = tmp_path / "partial_strip.docx"
    doc.save(source_path)

    published = _compile_template(source_path)
    profile = copy.deepcopy(published.source_execution)
    profile["semantic_instruction_removals"] = [
        {
            "node_id": "p:1",
            "part": "word/document.xml",
            "location": "/w:document/w:body/w:p[2]",
            "kind": "example_body",
        },
    ]
    published.source_execution = sign_profile(profile)

    sections = [
        _project_section(s.key, s.type.value, s.title, text="填写说明：A")
        for s in flatten(published.sections)
        if s.type.value != "toc"
    ]
    project = WritingProject(id="proj-partial-strip", template_id=published.id, meta={}, sections=sections)
    out_path = tmp_path / "partial_strip_out.docx"
    render_master_docx(project, published, str(out_path), source_path=str(source_path))

    report = {"checks": []}
    inspect_master_output(out_path.read_bytes(), project, published, source_path.read_bytes(), report)
    sem_checks = [c for c in report["checks"] if c["rule"] == "master.semantic_instructions_stripped"]
    assert len(sem_checks) == 1
    assert sem_checks[0]["status"] == "fail"
    assert sem_checks[0]["actual"] == [{"node_id": "p:1", "location": "/w:document/w:body/w:p[2]"}]


def test_semantic_removal_detects_partial_modified_or_embedded_leak(tmp_path):
    doc = Document()
    doc.styles["Normal"].font.size = Pt(12)
    doc.add_heading("第1章 绪论", 1)
    doc.add_paragraph("填写说明：A；填写说明：B")
    source_path = tmp_path / "partial_embed.docx"
    doc.save(source_path)

    published = _compile_template(source_path)
    profile = copy.deepcopy(published.source_execution)
    profile["semantic_instruction_removals"] = [
        {
            "node_id": "p:1",
            "part": "word/document.xml",
            "location": "/w:document/w:body/w:p[2]",
            "kind": "example_body",
        },
    ]
    published.source_execution = sign_profile(profile)

    sections = [
        _project_section(s.key, s.type.value, s.title, text="已修改前缀 填写说明：A 后缀")
        for s in flatten(published.sections)
        if s.type.value != "toc"
    ]
    project = WritingProject(id="proj-partial-embed", template_id=published.id, meta={}, sections=sections)
    out_path = tmp_path / "partial_embed_out.docx"
    render_master_docx(project, published, str(out_path), source_path=str(source_path))

    report = {"checks": []}
    inspect_master_output(out_path.read_bytes(), project, published, source_path.read_bytes(), report)
    sem_checks = [c for c in report["checks"] if c["rule"] == "master.semantic_instructions_stripped"]
    assert len(sem_checks) == 1
    assert sem_checks[0]["status"] == "fail"
    assert sem_checks[0]["actual"] == [{"node_id": "p:1", "location": "/w:document/w:body/w:p[2]"}]


def test_semantic_removal_allows_legitimate_surviving_duplicate_segment(tmp_path):
    doc = Document()
    doc.styles["Normal"].font.size = Pt(12)
    doc.add_heading("第1章 绪论", 1)
    doc.add_paragraph("填写说明：A；填写说明：B")
    # Unremoved duplicate paragraph sharing "填写说明：A" (source=2, removed=1 -> allowed=1).
    doc.add_paragraph("填写说明：A")
    source_path = tmp_path / "dup_segment.docx"
    doc.save(source_path)

    published = _compile_template(source_path)
    profile = copy.deepcopy(published.source_execution)
    profile["semantic_instruction_removals"] = [
        {
            "node_id": "p:1",
            "part": "word/document.xml",
            "location": "/w:document/w:body/w:p[2]",
            "kind": "example_body",
        },
    ]
    published.source_execution = sign_profile(profile)

    sections = [
        _project_section(s.key, s.type.value, s.title, text="填写说明：A")
        for s in flatten(published.sections)
        if s.type.value != "toc"
    ]
    project = WritingProject(id="proj-dup-seg", template_id=published.id, meta={}, sections=sections)
    out_path = tmp_path / "dup_segment_out.docx"
    render_master_docx(project, published, str(out_path), source_path=str(source_path))

    report = {"checks": []}
    inspect_master_output(out_path.read_bytes(), project, published, source_path.read_bytes(), report)
    sem_checks = [c for c in report["checks"] if c["rule"] == "master.semantic_instructions_stripped"]
    assert len(sem_checks) == 1
    assert sem_checks[0]["status"] == "pass", sem_checks[0]


# ---------------------------------------------------------------------------
# Fix 2: server_layout passes `project` through _read_toc and _source_toc_state
# ---------------------------------------------------------------------------

def _dynamic_toc_fixture(tmp_path, *, toc_rows_spec: list[tuple[str, str, int, str]]):
    """Build a dynamic_archetype TOC docx and matching profile + renamed/added project."""
    doc = Document()
    doc.styles.add_style("TOC 1", WD_STYLE_TYPE.PARAGRAPH)
    doc.styles.add_style("TOC 2", WD_STYLE_TYPE.PARAGRAPH)

    for label, style_name, _level, page in toc_rows_spec:
        row = doc.add_paragraph(style=style_name)
        row.add_run(label)
        num_run = row.add_run()
        num_run.add_tab()
        num_run.add_text(page)

    new_h2_key = "sec-added-13"
    new_h2_bm = "PGH" + hashlib.sha256(new_h2_key.encode()).hexdigest()[:16]

    h1 = doc.add_heading("第1章 绪论与研究背景", 1)
    bs1 = etree.Element(qn("w:bookmarkStart"))
    bs1.set(qn("w:id"), "1")
    bs1.set(qn("w:name"), "PGHchapter1")
    h1._p.insert(1, bs1)
    be1 = etree.SubElement(h1._p, qn("w:bookmarkEnd"))
    be1.set(qn("w:id"), "1")
    doc.add_paragraph("第一章正文。")

    h2 = doc.add_heading("1.3 报告结构安排", 2)
    bs2 = etree.Element(qn("w:bookmarkStart"))
    bs2.set(qn("w:id"), "2")
    bs2.set(qn("w:name"), new_h2_bm)
    h2._p.insert(1, bs2)
    be2 = etree.SubElement(h2._p, qn("w:bookmarkEnd"))
    be2.set(qn("w:id"), "2")
    doc.add_paragraph("新增小节正文。")

    path = tmp_path / "dynamic_toc.docx"
    doc.save(path)

    # Static profile has the original H1 title ("第1章 绪论") and NO 1.3 subsection.
    profile = {
        "toc_active": True,
        "toc_style_ids": ["TOC1", "TOC2"],
        "toc_style_by_level": {"1": "TOC1", "2": "TOC2"},
        "toc_appearance_by_level": {
            "1": {
                "label": {"color": "auto", "underline": "none"},
                "leader": {"color": "auto", "underline": "none"},
                "page": {"color": "auto", "underline": "none"},
            },
            "2": {
                "label": {"color": "auto", "underline": "none"},
                "leader": {"color": "auto", "underline": "none"},
                "page": {"color": "auto", "underline": "none"},
            },
        },
        "toc_entries": [{"target_key": "ch1", "target_title": "第1章 绪论", "level": 1}],
        "headings": [
            {
                "key": "ch1",
                "title": "第1章 绪论",
                "kind": "heading1",
                "index": 0,
                "bookmark_name": "PGHchapter1",
                "properties": {},
                "title_properties": {},
                "separator_properties": {},
                "title_style_id": "Heading1",
            }
        ],
        "chapter_policy": {
            "mode": "dynamic_archetype",
            "archetypes": {
                "heading1": {
                    "sample_key": "ch1",
                    "properties": {},
                    "title_properties": {},
                    "separator_properties": {},
                    "title_style_id": "Heading1",
                    "numbering": {},
                },
                "heading2": {
                    "sample_key": "ch1",
                    "properties": {},
                    "title_properties": {},
                    "separator_properties": {},
                    "title_style_id": "Heading2",
                    "numbering": {},
                },
            },
        },
        "fields": [],
        "profile_sha256": "d" * 64,
    }
    project = WritingProject(
        id="proj-dyn-toc",
        template_id="tpl-dyn",
        sections=[
            ProjectSection(key="ch1", type="heading1", title="第1章 绪论与研究背景", paragraphs=[]),
            ProjectSection(key=new_h2_key, type="heading2", title="1.3 报告结构安排", paragraphs=[]),
        ],
    )
    # Use the exact deterministic bookmark generated by resolve_effective_headings.
    effective, edited = resolve_effective_headings(profile, project)
    assert edited is True
    eff_ch1 = next(h for h in effective if h["key"] == "ch1")
    with zipfile.ZipFile(path) as archive:
        parts = {name: archive.read(name) for name in archive.namelist()}
    root = etree.fromstring(parts["word/document.xml"])
    for bs in root.xpath(".//w:bookmarkStart[@w:name='PGHchapter1']", namespaces=NS):
        bs.set(qn("w:name"), eff_ch1["bookmark_name"])
    parts["word/document.xml"] = etree.tostring(
        root, xml_declaration=True, encoding="UTF-8", standalone=True,
    )
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in parts.items():
            archive.writestr(name, data)
    return path, project, profile, eff_ch1["bookmark_name"], new_h2_bm


def test_server_layout_accepts_dynamic_renamed_and_added_toc_headings(tmp_path, monkeypatch):
    path, project, profile, ch1_bm, h2_bm = _dynamic_toc_fixture(
        tmp_path,
        toc_rows_spec=[
            ("第1章 绪论与研究背景", "TOC 1", 1, "1"),
            ("1.3 报告结构安排", "TOC 2", 2, "2"),
        ],
    )
    monkeypatch.setenv("PAPERGUARD_SERVER_LAYOUT", "1")

    def fake_roundtrip(source, directory, *, named_destinations=False):
        assert named_destinations is True
        directory.mkdir(exist_ok=True)
        shutil.copyfile(source, directory / "updated.docx")
        (directory / "before.pdf").write_bytes(b"pdf-fixture")
        (directory / "after.pdf").write_bytes(b"pdf-fixture")

    monkeypatch.setattr(office_layout, "_office_roundtrip", fake_roundtrip)
    monkeypatch.setattr(
        office_layout,
        "_pdf_state",
        lambda _: {
            "page_count": 2,
            "destinations": [["第1章 绪论与研究背景", 1], ["1.3 报告结构安排", 2]],
            "fonts": [],
        },
    )
    monkeypatch.setattr(
        server_layout,
        "_pdf_destinations",
        lambda _: (2, {ch1_bm: 1, h2_bm: 2}),
    )

    # Exercises refresh_server_layout (_read_toc line 256, _source_toc_state line 262)
    # AND real server_layout._probe (_read_toc line 222) AND verify_server_receipt.
    server_layout.refresh_server_layout(path, project, profile)
    receipt = office_layout.verify_layout_receipt(path.read_bytes(), project, profile)
    assert receipt["version"] == office_layout.SERVER_TOC_VERSION
    assert receipt["pagination_source"] == "libreoffice_server"
    assert [row["target_title"] for row in receipt["toc"]] == [
        "第1章 绪论与研究背景",
        "1.3 报告结构安排",
    ]


def test_server_layout_still_rejects_unconfirmed_heading_in_refreshed_toc(tmp_path, monkeypatch):
    path, project, profile, ch1_bm, h2_bm = _dynamic_toc_fixture(
        tmp_path,
        toc_rows_spec=[
            ("第1章 绪论与研究背景", "TOC 1", 1, "1"),
            ("9.9 未确认的篡改章节", "TOC 2", 2, "2"),
        ],
    )
    monkeypatch.setenv("PAPERGUARD_SERVER_LAYOUT", "1")

    def fake_roundtrip(source, directory, *, named_destinations=False):
        directory.mkdir(exist_ok=True)
        shutil.copyfile(source, directory / "updated.docx")
        (directory / "before.pdf").write_bytes(b"pdf-fixture")
        (directory / "after.pdf").write_bytes(b"pdf-fixture")

    monkeypatch.setattr(office_layout, "_office_roundtrip", fake_roundtrip)
    monkeypatch.setattr(
        office_layout,
        "_pdf_state",
        lambda _: {"page_count": 2, "destinations": [], "fonts": []},
    )
    monkeypatch.setattr(
        server_layout,
        "_pdf_destinations",
        lambda _: (2, {ch1_bm: 1, h2_bm: 2}),
    )

    with pytest.raises(ProfileError, match="未确认的章节"):
        server_layout.refresh_server_layout(path, project, profile)


def test_server_layout_probe_directly_rejects_unconfirmed_heading(tmp_path, monkeypatch):
    path, project, profile, ch1_bm, h2_bm = _dynamic_toc_fixture(
        tmp_path,
        toc_rows_spec=[
            ("第1章 绪论与研究背景", "TOC 1", 1, "1"),
            ("9.9 篡改标题", "TOC 2", 2, "2"),
        ],
    )
    with zipfile.ZipFile(path) as archive:
        parts = {name: archive.read(name) for name in archive.namelist()}

    def fake_roundtrip(source, directory, *, named_destinations=False):
        directory.mkdir(exist_ok=True)
        shutil.copyfile(source, directory / "updated.docx")
        (directory / "before.pdf").write_bytes(b"pdf-fixture")
        (directory / "after.pdf").write_bytes(b"pdf-fixture")

    monkeypatch.setattr(office_layout, "_office_roundtrip", fake_roundtrip)
    monkeypatch.setattr(office_layout, "_pdf_state", lambda _: {"page_count": 2, "destinations": [], "fonts": []})
    monkeypatch.setattr(server_layout, "_pdf_destinations", lambda _: (2, {ch1_bm: 1, h2_bm: 2}))

    probe_dir = tmp_path / "probe"
    probe_dir.mkdir()
    with pytest.raises(ProfileError, match="未确认的章节"):
        server_layout._probe(parts, project, profile, [], probe_dir, toc_active=True)


# ---------------------------------------------------------------------------
# Fix 3: declaration registered in policy_resolver content_styles
# ---------------------------------------------------------------------------

def test_policy_resolver_applies_declaration_style_override(tmp_path, monkeypatch):
    doc = Document()
    doc.styles["Normal"].font.size = Pt(12)
    doc.add_heading("第1章 绪论", 1)
    doc.add_paragraph("正文示例。")
    doc.add_heading("原创承诺书", 1)
    doc.add_paragraph("承诺书正文示例。")
    source_path = tmp_path / "decl_policy.docx"
    doc.save(source_path)

    # Resolve local test source cleanly without touching stored templates.
    monkeypatch.setattr(
        "app.services.template_source.resolve_template_source",
        lambda ref: source_path if ref == str(source_path) else None,
    )

    published = _compile_template(source_path)
    snapshot = {
        "format_overrides": {
            "body": {"font_zh": "黑体", "size_pt": 14.0, "line_spacing": 2.0},
            "declaration": {"font_zh": "楷体", "size_pt": 11.0, "line_spacing": 1.25},
        },
        "layout_overrides": {},
    }
    effective = apply_requirement_format_overrides(published, snapshot)
    verified = verify_profile(effective, source_path.read_bytes())

    decl_headings = [h for h in verified["headings"] if h["kind"] == "declaration"]
    assert len(decl_headings) == 1
    decl_props = decl_headings[0]["properties"]
    decl_title_props = decl_headings[0]["title_properties"]
    assert decl_props["font.eastAsia"] == "楷体"
    assert decl_props["font.size"] == {"value": 11.0, "unit": "pt"}
    assert decl_props["paragraph.spacing.line"]["value"] == 1.25
    assert decl_title_props["font.eastAsia"] == "楷体"
    assert decl_title_props["font.size"] == {"value": 11.0, "unit": "pt"}

    # Body chapter still receives body override independently.
    body_h1 = next(h for h in verified["headings"] if h["kind"] == "heading1")
    assert body_h1["properties"]["font.eastAsia"] == "黑体"
    assert body_h1["properties"]["font.size"] == {"value": 14.0, "unit": "pt"}


def test_manuscript_import_flag_remains_false():
    assert manuscript_import_enabled() is False
