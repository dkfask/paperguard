"""P0-2c end-to-end: dynamic chapter structure rendering, checking, and layout.

Covers resolve_effective_headings wired through master_docx_renderer.py,
master_docx_check.py, and layout bookmark/TOC expectations end to end: real
signed masters with student-renamed/added/removed body chapters render and
pass inspection, fixed front/back regions stay anchored around the dynamic
body, explicit fixed policy and legacy (no chapter_policy) profiles still
reject altered chapter structure fail-closed, tampering with a dynamically
added chapter's style fails inspection, dynamic chapters work with non-TOC
body_only server receipts, and manuscript_import_enabled() stays False.
"""
from __future__ import annotations

import copy
import hashlib
import shutil
import uuid
import zipfile

import pytest
from docx import Document
from docx.oxml import OxmlElement
from docx.shared import Pt
from lxml import etree

from app.core.extract.specification import extract_writing_specification
from app.core.extract.xml_utils import NS, qn
from app.core.feature_flags import manuscript_import_enabled
from app.models.project import ParagraphBlock, ProjectSection, WritingProject
from app.models.template import MetaField, PaperTemplate
from app.services import office_layout, server_layout
from app.services.docx_output_check import inspect_docx_output
from app.services.import_template import extract_section_tree, import_template_styles
from app.services.master_docx_renderer import render_master_docx
from app.services.source_template_profile import (
    ConfirmWritingProfile, ProfileError, compile_profile, flatten,
    resolve_effective_headings, sign_profile,
)


def _build_master(tmp_path, *, chapter_policy_mode=None):
    """A signed master with abstract/references fixed roles and H1/H2/H3 body samples."""
    doc = Document()
    doc.styles["Normal"].font.size = Pt(12)
    doc.add_heading("摘要", 1)
    doc.add_paragraph("摘要正文示例内容。")
    doc.add_heading("第1章 绪论", 1)
    doc.add_paragraph("示例正文，不应残留在学生成品中。")
    doc.add_heading("1.1 背景", 2)
    doc.add_paragraph("示例二级正文。")
    doc.add_heading("1.1.1 细节", 3)
    doc.add_paragraph("示例三级正文。")
    doc.add_heading("参考文献", 1)
    doc.add_paragraph("[1] 示例文献。")
    path = tmp_path / "master.docx"
    doc.save(path)
    spec = extract_writing_specification(path)
    template = PaperTemplate(
        id="tpl-" + uuid.uuid4().hex, name="动态章节母版", source_docx="local.docx",
        sections=extract_section_tree(path), styles=import_template_styles(path)["styles"],
        meta_fields=[],
    )
    confirmation = ConfirmWritingProfile(
        expected_specification_sha256=spec.specification_sha256, accept_recommended=True,
        remove_template_instructions=True, accept_new_object_defaults=True,
        chapter_policy_mode=chapter_policy_mode,
    )
    published = compile_profile(template, path, confirmation, actor="teacher-test")
    return path, published


def _keyed_headings(published):
    """Map each body/fixed role to its frozen key and title, in document order."""
    return [(n.key, n.type.value, n.title) for n in flatten(published.sections)
            if n.type.value != "toc"]


def _by_kind(published):
    grouped: dict[str, list[tuple[str, str]]] = {}
    for key, kind, title in _keyed_headings(published):
        grouped.setdefault(kind, []).append((key, title))
    return grouped


def _project_section(key, kind, title):
    return ProjectSection(key=key, type=kind, title=title,
                           paragraphs=[ParagraphBlock(id=key + "-p", text="学生正文内容。")])


def test_dynamic_renamed_added_removed_chapters_render_and_pass_inspection(tmp_path):
    path, published = _build_master(tmp_path, chapter_policy_mode="dynamic_archetype")
    grouped = _by_kind(published)
    abstract_key, abstract_title = grouped["abstract"][0]
    ch1_key, _ = grouped["heading1"][0]
    sec1_key, _ = grouped["heading2"][0]
    references_key, references_title = grouped["references"][0]
    new_ch_key = "ch2-" + uuid.uuid4().hex[:8]
    new_sec_key = "ch2-sec1-" + uuid.uuid4().hex[:8]

    sections = [
        _project_section(abstract_key, "abstract", abstract_title),
        _project_section(ch1_key, "heading1", "第1章 分布式架构设计与实现"),
        _project_section(sec1_key, "heading2", "1.1 研究背景与意义"),
        _project_section(new_ch_key, "heading1", "第2章 系统实现"),
        _project_section(new_sec_key, "heading2", "2.1 核心模块"),
        _project_section(references_key, "references", references_title),
    ]
    project = WritingProject(id="proj-" + uuid.uuid4().hex, template_id=published.id,
                              meta={"title": "学生新题目"}, sections=sections)
    output = tmp_path / "output.docx"
    render_master_docx(project, published, str(output), source_path=str(path))
    report = inspect_docx_output(output.read_bytes(), project, published,
                                  source_template_bytes=path.read_bytes())
    assert report["status"] == "pass", [(c["rule"], c["object"], c.get("actual"))
                                          for c in report["checks"] if c["status"] != "pass"]
    assert manuscript_import_enabled() is False


def test_fixed_front_back_regions_remain_intact_around_dynamic_body(tmp_path):
    path, published = _build_master(tmp_path, chapter_policy_mode="dynamic_archetype")
    grouped = _by_kind(published)
    abstract_key, abstract_title = grouped["abstract"][0]
    ch1_key, _ = grouped["heading1"][0]
    references_key, references_title = grouped["references"][0]
    new_ch_key = "ch2-" + uuid.uuid4().hex[:8]

    sections = [
        _project_section(abstract_key, "abstract", abstract_title),
        _project_section(ch1_key, "heading1", "第1章 全新标题"),
        _project_section(new_ch_key, "heading1", "第2章 新增章节"),
        _project_section(references_key, "references", references_title),
    ]
    project = WritingProject(id="proj-" + uuid.uuid4().hex, template_id=published.id,
                              meta={"title": "学生新题目"}, sections=sections)
    output = tmp_path / "output.docx"
    render_master_docx(project, published, str(output), source_path=str(path))
    report = inspect_docx_output(output.read_bytes(), project, published,
                                  source_template_bytes=path.read_bytes())
    assert report["status"] == "pass", [(c["rule"], c["object"]) for c in report["checks"] if c["status"] != "pass"]
    with zipfile.ZipFile(output) as archive:
        root = etree.fromstring(archive.read("word/document.xml"))
    texts = [t for t in root.xpath(".//w:body/w:p//w:t/text()", namespaces=NS) if t.strip()]
    assert (texts.index(abstract_title) < texts.index("第1章 全新标题")
            < texts.index("第2章 新增章节") < texts.index(references_title))


def test_explicit_fixed_policy_rejects_altered_chapter_structure(tmp_path):
    path, published = _build_master(tmp_path, chapter_policy_mode="fixed")
    assert published.source_execution["chapter_policy"]["mode"] == "fixed"
    grouped = _by_kind(published)
    abstract_key, abstract_title = grouped["abstract"][0]
    ch1_key, _ = grouped["heading1"][0]
    sec1_key, sec1_title = grouped["heading2"][0]
    sec1_sub_key, sec1_sub_title = grouped["heading3"][0]
    references_key, references_title = grouped["references"][0]

    sections = [
        _project_section(abstract_key, "abstract", abstract_title),
        _project_section(ch1_key, "heading1", "改名了的第1章"),
        _project_section(sec1_key, "heading2", sec1_title),
        _project_section(sec1_sub_key, "heading3", sec1_sub_title),
        _project_section(references_key, "references", references_title),
    ]
    project = WritingProject(id="proj-" + uuid.uuid4().hex, template_id=published.id,
                              meta={"title": "学生新题目"}, sections=sections)
    output = tmp_path / "output.docx"
    with pytest.raises(ProfileError):
        render_master_docx(project, published, str(output), source_path=str(path))


def test_legacy_profile_without_chapter_policy_rejects_altered_chapter_structure(tmp_path):
    path, published = _build_master(tmp_path, chapter_policy_mode="dynamic_archetype")
    legacy_profile = copy.deepcopy(published.source_execution)
    del legacy_profile["chapter_policy"]
    legacy_profile.update(sign_profile(legacy_profile))
    legacy_template = published.model_copy(deep=True)
    legacy_template.source_execution = legacy_profile

    grouped = _by_kind(published)
    abstract_key, abstract_title = grouped["abstract"][0]
    ch1_key, _ = grouped["heading1"][0]
    references_key, references_title = grouped["references"][0]
    new_ch_key = "ch2-" + uuid.uuid4().hex[:8]

    sections = [
        _project_section(abstract_key, "abstract", abstract_title),
        _project_section(ch1_key, "heading1", "第1章 绪论"),
        _project_section(new_ch_key, "heading1", "新增的第2章"),
        _project_section(references_key, "references", references_title),
    ]
    project = WritingProject(id="proj-" + uuid.uuid4().hex, template_id=legacy_template.id,
                              meta={"title": "学生新题目"}, sections=sections)
    output = tmp_path / "output.docx"
    with pytest.raises(ProfileError):
        render_master_docx(project, legacy_template, str(output), source_path=str(path))


def test_tampering_with_dynamic_chapter_heading_style_fails_closed(tmp_path):
    path, published = _build_master(tmp_path, chapter_policy_mode="dynamic_archetype")
    grouped = _by_kind(published)
    abstract_key, abstract_title = grouped["abstract"][0]
    ch1_key, ch1_title = grouped["heading1"][0]
    references_key, references_title = grouped["references"][0]
    new_ch_key = "ch2-" + uuid.uuid4().hex[:8]
    new_title = "第2章 篡改目标章节"

    sections = [
        _project_section(abstract_key, "abstract", abstract_title),
        _project_section(ch1_key, "heading1", ch1_title),
        _project_section(new_ch_key, "heading1", new_title),
        _project_section(references_key, "references", references_title),
    ]
    project = WritingProject(id="proj-" + uuid.uuid4().hex, template_id=published.id,
                              meta={"title": "学生新题目"}, sections=sections)
    output = tmp_path / "output.docx"
    render_master_docx(project, published, str(output), source_path=str(path))
    clean_report = inspect_docx_output(output.read_bytes(), project, published,
                                        source_template_bytes=path.read_bytes())
    assert clean_report["status"] == "pass"

    with zipfile.ZipFile(output) as archive:
        parts = {name: archive.read(name) for name in archive.namelist()}
    root = etree.fromstring(parts["word/document.xml"])
    target = next(r for r in root.iter(qn("w:r"))
                  if any((t.text or "") == new_title for t in r.findall(qn("w:t"))))
    rpr = target.find(qn("w:rPr"))
    if rpr is None:
        rpr = OxmlElement("w:rPr")
        target.insert(0, rpr)
    rpr.append(OxmlElement("w:b"))
    size = OxmlElement("w:sz"); size.set(qn("w:val"), "40"); rpr.append(size)
    parts["word/document.xml"] = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
    tampered = tmp_path / "tampered.docx"
    with zipfile.ZipFile(tampered, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, blob in parts.items():
            archive.writestr(name, blob)
    tampered_report = inspect_docx_output(tampered.read_bytes(), project, published,
                                           source_template_bytes=path.read_bytes())
    assert tampered_report["status"] != "pass"


def test_manuscript_import_stays_disabled():
    assert manuscript_import_enabled() is False


def test_dynamic_chapter_layout_bookmarks_included_in_non_toc_server_receipt(tmp_path, monkeypatch):
    ch1_bookmark = "PGHch1fixed000000000000000000000"
    ch1_heading = {"key": "ch1", "kind": "heading1", "title": "第1章 绪论", "inline": False,
                   "display_label": "第1章 绪论", "properties": {}, "title_properties": {},
                   "separator_properties": {}, "title_overridden": False, "title_style_id": "Heading1",
                   "title_style_source_node_id": "", "separator": "：", "bookmark_name": ch1_bookmark,
                   "index": 0}
    profile = {
        "toc_active": False, "toc_entries": [], "toc_style_ids": [],
        "headings": [ch1_heading],
        "chapter_policy": {"mode": "dynamic_archetype",
                           "archetypes": {"heading1": {"sample_key": "ch1", "properties": {},
                                                        "title_properties": {}, "separator_properties": {},
                                                        "title_style_id": "Heading1",
                                                        "numbering": {"automatic": False, "num_id": None}}},
                           "fixed_roles": [], "body_heading_keys": ["ch1"]},
        "fields": [], "profile_sha256": "b" * 64,
    }
    project = WritingProject(id="dynamic-non-toc", template_id="test-master", sections=[
        ProjectSection(key="ch1", type="heading1", title="第1章 绪论", paragraphs=[]),
        ProjectSection(key="ch2", type="heading1", title="第2章 新增章节", paragraphs=[]),
    ])
    effective, structure_edited = resolve_effective_headings(profile, project)
    assert structure_edited is True
    # Any structural edit rebuilds every body heading's bookmark name
    # deterministically from its key, so ch1's own name changes too.
    ch1_bookmark = next(h["bookmark_name"] for h in effective if h["key"] == "ch1")
    ch2_bookmark = next(h["bookmark_name"] for h in effective if h["key"] == "ch2")

    names = office_layout.required_layout_bookmarks(project, profile)
    assert ch1_bookmark in names and ch2_bookmark in names

    doc = Document()
    for index, (bookmark_name, title) in enumerate(((ch1_bookmark, "第1章 绪论"), (ch2_bookmark, "第2章 新增章节")), start=1):
        heading = doc.add_heading(title, 1)
        start = etree.Element(qn("w:bookmarkStart")); start.set(qn("w:id"), str(index))
        start.set(qn("w:name"), bookmark_name)
        heading._p.insert(1, start)
        end = etree.SubElement(heading._p, qn("w:bookmarkEnd")); end.set(qn("w:id"), str(index))
        doc.add_paragraph("学生正文。")
    path = tmp_path / "body.docx"
    doc.save(path)

    monkeypatch.setenv("PAPERGUARD_SERVER_LAYOUT", "1")

    def roundtrip(source, directory, *, named_destinations=False):
        directory.mkdir()
        shutil.copyfile(source, directory / "updated.docx")
        (directory / "before.pdf").write_bytes(b"fixture")
        (directory / "after.pdf").write_bytes(b"fixture")

    monkeypatch.setattr(office_layout, "_office_roundtrip", roundtrip)
    monkeypatch.setattr(office_layout, "_pdf_state", lambda _: {"page_count": 1, "destinations": [], "fonts": []})
    probe_result = {"page_count": 1,
                    "extra_bookmarks": [{"bookmark": ch1_bookmark, "physical_page": 1},
                                         {"bookmark": ch2_bookmark, "physical_page": 1}],
                    "table_rows": {"tables": []}, "fonts": [], "pdf_sha256": "a" * 64}
    monkeypatch.setattr(server_layout, "_probe", lambda *_args, **_kw: copy.deepcopy(probe_result))

    office_layout.refresh_master_layout(path, project, profile)
    data = path.read_bytes()
    receipt = office_layout.verify_layout_receipt(data, project, profile)
    assert receipt["version"] == office_layout.SERVER_BODY_ONLY_VERSION
    assert receipt["toc_active"] is False
