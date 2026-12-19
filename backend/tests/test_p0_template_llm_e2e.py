"""Phase P0-3b-2: comprehensive heterogeneous multi-template E2E backend tests.

Five scenarios exercising the real upload/parse -> confirm/compile -> render
-> inspect flow across templates with distinct, overlapping structure:
A. Heterogeneous multi-column cover + extra fields + non-FF0000 hints +
   generalized digit-font rule via a mocked LLM, through /api/templates/parse.
B. Combined non-TOC + three-line table + dynamic chapters + OMML placeholder.
C. Teacher semantic_ir override & fail-closed grounding.
D. AI unconfigured / upstream 503 deterministic_fallback.
E. word-master/6 legacy backward compatibility + manuscript_import_enabled().
"""
from __future__ import annotations

import copy
import json
import shutil
import uuid
import zipfile
from io import BytesIO

import pytest
from docx import Document
from docx.oxml import OxmlElement
from docx.shared import Pt, RGBColor
from fastapi.testclient import TestClient
from lxml import etree

from app.api.templates import get_store
from app.auth import current_user
from app.core.extract.xml_utils import NS, qn
from app.core.feature_flags import manuscript_import_enabled
from app.db import Store
from app.main import app
from app.models.project import BlockType, ParagraphBlock, ProjectSection, TableBlock, WritingProject
from app.services import office_layout, server_layout
from app.services.sample_placeholders import detect_sample_placeholder_candidates
from app.services.table_borders import three_line_table_borders_match
from app.services.docx_output_check import inspect_docx_output
from app.services.master_docx_renderer import render_master_docx
from app.core.extract.specification import extract_writing_specification
from app.models.template import MetaField, PaperTemplate
from app.services.import_template import extract_section_tree, import_template_styles
from app.services.source_template_profile import (
    LEGACY_PROFILE_VERSION, PROFILE_VERSION, ConfirmWritingProfile, ProfileError,
    compile_profile, flatten, sign_profile, verify_profile,
)

M_NS ="http://schemas.openxmlformats.org/officeDocument/2006/math"
OUTER = {"style": "single", "color": "000000", "size": 12, "space": 0}
INNER = {"style": "single", "color": "000000", "size": 4, "space": 0}


def _manager_actor():
    return {"id": "teacher-e2e-" + uuid.uuid4().hex[:8], "role": "teacher",
            "status": "active", "username": "teacher-e2e"}


def _rewrite_part(data, part_name, mutate):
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


def _set_cell_border(cell, edge, rule):
    tc_pr = cell._tc.get_or_add_tcPr()
    borders_el = tc_pr.find(qn("w:tcBorders"))
    if borders_el is None:
        borders_el = OxmlElement("w:tcBorders")
        tc_pr.append(borders_el)
    node = OxmlElement("w:" + edge)
    node.set(qn("w:val"), rule["style"])
    node.set(qn("w:color"), rule["color"])
    node.set(qn("w:sz"), str(rule["size"]))
    node.set(qn("w:space"), str(rule["space"]))
    borders_el.append(node)


NIL = {"style": "nil", "color": "auto", "size": 12, "space": 0}


def _build_three_line_table_with_logical_edges(document, rows=3, cols=2):
    table = document.add_table(rows=rows, cols=cols)
    for r in range(rows):
        for c in range(cols):
            cell = table.cell(r, c)
            cell.text = f"R{r}C{c}"
            _set_cell_border(cell, "start", NIL)
            _set_cell_border(cell, "end", NIL)
            if r == 0:
                _set_cell_border(cell, "top", OUTER)
                _set_cell_border(cell, "bottom", INNER if rows > 1 else OUTER)
            if r == rows - 1 and r != 0:
                _set_cell_border(cell, "bottom", OUTER)
    return table


# --- Scenario B: non-TOC + three-line table + dynamic chapters + OMML placeholder ---

def _build_scenario_b_master(tmp_path):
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
    doc.add_paragraph("表1.1 正文三线表示例")
    _build_three_line_table_with_logical_edges(doc)
    doc.add_heading("参考文献", 1)
    doc.add_paragraph("[1] 示例文献。")
    path = tmp_path / "scenario_b_master.docx"
    doc.save(path)
    data = _rewrite_part(path.read_bytes(), "word/document.xml", _add_equation)
    path.write_bytes(data)
    return path


def _by_kind_nodes(published):
    grouped: dict[str, list] = {}
    for n in flatten(published.sections):
        if n.type.value != "toc":
            grouped.setdefault(n.type.value, []).append(n)
    return grouped


def test_scenario_b_non_toc_three_line_dynamic_chapters_and_placeholder(tmp_path, monkeypatch):
    path = _build_scenario_b_master(tmp_path)
    original_bytes = path.read_bytes()
    omml_candidates = detect_sample_placeholder_candidates(original_bytes)
    omml_node_id = omml_candidates[0]["node_id"]

    template = PaperTemplate(
        id="tpl-" + uuid.uuid4().hex, name="综合异构母版", source_docx="local.docx",
        sections=extract_section_tree(path), styles=import_template_styles(path)["styles"],
        meta_fields=[],
    )
    spec = extract_writing_specification(path)
    confirmation = ConfirmWritingProfile(
        expected_specification_sha256=spec.specification_sha256, accept_recommended=True,
        remove_template_instructions=True, accept_new_object_defaults=True,
        chapter_policy_mode="dynamic_archetype",
        confirmed_sample_placeholder_ids=[omml_node_id],
    )
    signed = compile_profile(template, path, confirmation, actor="teacher-scenario-b")
    assert signed.source_execution["chapter_policy"]["mode"] == "dynamic_archetype"
    assert signed.source_execution.get("table_borders", {}).get("policy") == "three_line"
    assert len(signed.source_execution.get("sample_placeholder_removals") or []) == 1

    grouped = _by_kind_nodes(signed)
    abstract_n = grouped["abstract"][0]
    ch1_n = grouped["heading1"][0]
    sec1_n = grouped["heading2"][0]
    references_n = grouped["references"][0]
    new_ch_key = "ch2-" + uuid.uuid4().hex[:8]
    new_sec_key = "ch2-sec1-" + uuid.uuid4().hex[:8]

    table_block = ParagraphBlock(id=new_sec_key + "-table", type=BlockType.TABLE,
                                  table=TableBlock(rows=2, cols=2, cells=[["A", "B"], ["C", "D"]],
                                                    caption="学生新增表格"))
    sections = [
        ProjectSection(key=abstract_n.key, type="abstract", title=abstract_n.title,
                       paragraphs=[ParagraphBlock(id="abs-p", text="学生摘要内容。")]),
        ProjectSection(key=ch1_n.key, type="heading1", title="第1章 分布式系统绪论",
                       paragraphs=[ParagraphBlock(id="ch1-p", text="学生正文内容。")]),
        ProjectSection(key=sec1_n.key, type="heading2", title=sec1_n.title,
                       paragraphs=[ParagraphBlock(id="sec1-p", text="学生二级正文。")]),
        ProjectSection(key=new_ch_key, type="heading1", title="第2章 系统实现",
                       paragraphs=[ParagraphBlock(id=new_ch_key + "-p", text="新增章节正文。")]),
        ProjectSection(key=new_sec_key, type="heading2", title="2.1 核心模块",
                       paragraphs=[ParagraphBlock(id=new_sec_key + "-p", text="新增小节正文。"), table_block]),
        ProjectSection(key=references_n.key, type="references", title=references_n.title,
                       paragraphs=[ParagraphBlock(id="ref-p", text="[1] 学生文献。")]),
    ]
    project = WritingProject(id="proj-" + uuid.uuid4().hex, template_id=signed.id,
                              meta={"title": "学生最终题目"}, sections=sections)

    output = tmp_path / "scenario_b_output.docx"
    render_master_docx(project, signed, str(output), source_path=str(path))
    output_bytes = output.read_bytes()
    profile = verify_profile(signed, original_bytes)

    monkeypatch.setenv("PAPERGUARD_SERVER_LAYOUT", "1")

    def roundtrip(source, directory, *, named_destinations=False):
        directory.mkdir()
        shutil.copyfile(source, directory / "updated.docx")
        (directory / "before.pdf").write_bytes(b"fixture")
        (directory / "after.pdf").write_bytes(b"fixture")

    monkeypatch.setattr(office_layout, "_office_roundtrip", roundtrip)
    monkeypatch.setattr(office_layout, "_pdf_state", lambda _: {"page_count": 1, "destinations": [], "fonts": []})
    bookmark_names = office_layout.required_layout_bookmarks(project, profile)
    with zipfile.ZipFile(BytesIO(output_bytes)) as archive:
        output_parts = {name: archive.read(name) for name in archive.namelist()}
    required_fonts = list(office_layout._required_fonts(project, profile, output_parts))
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

    office_layout.refresh_master_layout(output, project, profile)
    output_bytes = output.read_bytes()
    report = inspect_docx_output(output_bytes, project, signed, source_template_bytes=original_bytes)
    assert report["status"] == "pass", [(c["rule"], c["object"], c.get("actual"))
                                         for c in report["checks"] if c["status"] != "pass"]
    assert report.get("office_review_required") is False
    assert any(c["rule"] == "master.sample_placeholders_stripped" and c["status"] == "pass"
               for c in report["checks"])

    with zipfile.ZipFile(BytesIO(output_bytes)) as archive:
        exported = etree.fromstring(archive.read("word/document.xml"))
    assert not exported.xpath(".//m:oMath | .//m:oMathPara", namespaces={"m": M_NS, "w": NS["w"]})
    texts = [t for t in exported.xpath(".//w:body/w:p//w:t/text()", namespaces=NS) if t.strip()]
    joined = "".join(texts)
    assert "第2章 系统实现" in joined and "2.1 核心模块" in joined
    assert "1.1.1 细节" not in joined and "示例三级正文" not in joined

    tables = exported.findall(".//" + qn("w:tbl"))
    assert len(tables) == 1
    assert three_line_table_borders_match(tables[0], {"policy": "three_line", "outer": OUTER, "inner": INNER})


@pytest.fixture
def api(tmp_path, monkeypatch):
    """A TestClient backed by an isolated store and an active-teacher actor."""
    monkeypatch.setenv("PAPERGUARD_TEMPLATE_DIR", str(tmp_path / "template_sources"))
    store = Store(tmp_path / "test.db")
    actor = _manager_actor()
    overrides = dict(app.dependency_overrides)
    app.dependency_overrides[get_store] = lambda: store
    app.dependency_overrides[current_user] = lambda: actor
    try:
        yield TestClient(app), store, actor
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(overrides)


def _mock_ai(responses):
    state = {"n": 0}

    def _completion(messages):
        index = min(state["n"], len(responses) - 1)
        state["n"] += 1
        value = responses[index]
        if isinstance(value, Exception):
            raise value
        return value

    _completion.state = state
    return _completion


# --- Scenario E: word-master/6 legacy compatibility + manuscript import gate ---

def _build_simple_master(tmp_path, *, chapter_policy_mode="dynamic_archetype"):
    """A small signed master: abstract, one body chapter, references."""
    doc = Document()
    doc.styles["Normal"].font.size = Pt(12)
    doc.add_heading("摘要", 1)
    doc.add_paragraph("摘要正文示例内容。")
    doc.add_heading("第1章 绪论", 1)
    doc.add_paragraph("示例正文，不应残留在学生成品中。")
    doc.add_heading("参考文献", 1)
    doc.add_paragraph("[1] 示例文献。")
    path = tmp_path / "master.docx"
    doc.save(path)
    spec = extract_writing_specification(path)
    template = PaperTemplate(
        id="tpl-" + uuid.uuid4().hex, name="兼容性母版", source_docx="local.docx",
        sections=extract_section_tree(path), styles=import_template_styles(path)["styles"],
        meta_fields=[],
    )
    confirmation = ConfirmWritingProfile(
        expected_specification_sha256=spec.specification_sha256, accept_recommended=True,
        remove_template_instructions=True, accept_new_object_defaults=True,
        chapter_policy_mode=chapter_policy_mode,
    )
    signed = compile_profile(template, path, confirmation, actor="teacher-test")
    return path, signed


def _project_for(published, title="学生新题目"):
    grouped: dict[str, list] = {}
    for n in flatten(published.sections):
        if n.type.value != "toc":
            grouped.setdefault(n.type.value, []).append((n.key, n.title))
    sections = [
        ProjectSection(key=grouped["abstract"][0][0], type="abstract", title=grouped["abstract"][0][1],
                       paragraphs=[ParagraphBlock(id="abs-p", text="学生摘要内容。")]),
        ProjectSection(key=grouped["heading1"][0][0], type="heading1", title=grouped["heading1"][0][1],
                       paragraphs=[ParagraphBlock(id="ch1-p", text="学生正文内容。")]),
        ProjectSection(key=grouped["references"][0][0], type="references", title=grouped["references"][0][1],
                       paragraphs=[ParagraphBlock(id="ref-p", text="[1] 学生文献。")]),
    ]
    return WritingProject(id="proj-" + uuid.uuid4().hex, template_id=published.id, meta={"title": title}, sections=sections)


def test_scenario_e_legacy_word_master_6_coexists_with_word_master_7(tmp_path):
    """A frozen word-master/6 profile still verifies/renders/checks cleanly
    alongside a fresh word-master/7 profile, and manuscript import stays closed."""
    assert manuscript_import_enabled() is False

    path, signed7 = _build_simple_master(tmp_path)
    assert signed7.source_execution["compiler_version"] == PROFILE_VERSION

    legacy_profile = dict(signed7.source_execution)
    legacy_profile["compiler_version"] = LEGACY_PROFILE_VERSION
    legacy_profile.pop("sample_placeholder_removals", None)
    legacy_profile.pop("semantic_cover_slots", None)
    legacy_profile.pop("semantic_instruction_removals", None)
    legacy6 = signed7.model_copy(update={"source_execution": sign_profile(legacy_profile)})
    verified = verify_profile(legacy6, path.read_bytes())
    assert verified["compiler_version"] == LEGACY_PROFILE_VERSION

    for published in (signed7, legacy6):
        project = _project_for(published)
        tag = published.source_execution["compiler_version"].replace("/", "-")
        output = tmp_path / f"out-{tag}.docx"
        render_master_docx(project, published, str(output), source_path=str(path))
        report = inspect_docx_output(output.read_bytes(), project, published,
                                     source_template_bytes=path.read_bytes())
        assert report["status"] == "pass", [(c["rule"], c["object"], c.get("actual"))
                                             for c in report["checks"] if c["status"] != "pass"]


# --- Scenario D: AI unconfigured / upstream 503 circuit-breaker fallback ---

def _tiny_docx_bytes(tmp_path, name="tiny.docx"):
    doc = Document()
    doc.add_heading("第1章 绪论", 1)
    doc.add_paragraph("正文占位。")
    path = tmp_path / name
    doc.save(path)
    return path.read_bytes()


def test_scenario_d_ai_unconfigured_falls_back_gracefully(api, tmp_path):
    client, _store, _actor = api
    data = _tiny_docx_bytes(tmp_path)
    response = client.post("/api/templates/parse", files={"file": ("master.docx", data)})
    assert response.status_code == 200, response.text
    extensions = response.json()["definition"]["extensions"]
    assert extensions["compiler_mode"] == "deterministic_fallback"
    assert extensions.get("fallback_reason")


def test_scenario_d_upstream_503_falls_back_gracefully(api, tmp_path, monkeypatch):
    from app.api import ai as ai_api

    client, _store, _actor = api
    data = _tiny_docx_bytes(tmp_path, "tiny2.docx")
    calls = {"n": 0}

    def fake_resolve_cfg(_store, _user):
        return {"base_url": "https://example.invalid", "api_key": "k", "model": "m"}, "system"

    def fake_metered_chat(*_args, **_kwargs):
        calls["n"] += 1
        raise RuntimeError("upstream 503 Service Unavailable")

    monkeypatch.setattr(ai_api, "_resolve_cfg", fake_resolve_cfg)
    monkeypatch.setattr(ai_api, "_metered_chat", fake_metered_chat)

    response = client.post("/api/templates/parse", files={"file": ("master.docx", data)})
    assert response.status_code == 200, response.text
    assert calls["n"] == 2
    extensions = response.json()["definition"]["extensions"]
    assert extensions["compiler_mode"] == "deterministic_fallback"
    assert extensions.get("fallback_reason")
    assert "503" in extensions["fallback_reason"]


# --- Scenario A: heterogeneous cover + non-FF0000 hints + semantic digit rule ---

_COVER_FIELDS_A = [
    ("学校：", "school"), ("姓名：", "author"),
    ("学号：", "student_id"), ("二级学院：", "secondary_college"),
    ("专业方向：", "major_direction"), ("密级：", "security_level"),
    ("中文题目：", "title_zh"), ("English Title：", "title_en"),
]


def _build_scenario_a_master(tmp_path):
    doc = Document()
    doc.styles["Normal"].font.size = Pt(12)
    cover = doc.add_table(rows=len(_COVER_FIELDS_A), cols=2)
    for row, (label, _key) in zip(cover.rows, _COVER_FIELDS_A):
        row.cells[0].text = label
        row.cells[1].text = ""

    dark_red = doc.add_paragraph()
    run = dark_red.add_run("示例：请在此处填写题目，提交前删除本说明")
    run.font.color.rgb = RGBColor(0xC0, 0x00, 0x00)

    blue = doc.add_paragraph()
    run = blue.add_run("蓝色说明：仅供参考格式，正式提交前删除")
    run.font.color.rgb = RGBColor(0x1F, 0x4E, 0x79)

    doc.add_paragraph("正文与各级标题中的数字和字母统一使用 Times New Roman")

    doc.add_heading("摘要", 1)
    doc.add_paragraph("摘要正文示例内容。")
    doc.add_heading("第1章 绪论", 1)
    doc.add_paragraph("示例正文，不应残留在学生成品中。")
    doc.add_heading("参考文献", 1)
    doc.add_paragraph("[1] 示例文献。")

    path = tmp_path / "scenario_a_master.docx"
    doc.save(path)
    return path


def test_scenario_a_llm_semantic_cover_and_digit_rule_end_to_end(api, tmp_path, monkeypatch):
    from app.api import ai as ai_api
    from app.services.template_fact_bundle import build_template_fact_bundle

    client, _store, actor = api
    path = _build_scenario_a_master(tmp_path)
    original_bytes = path.read_bytes()

    bundle = build_template_fact_bundle(original_bytes)
    cover_cells = [n for n in bundle.nodes if n.kind == "table_cell" and n.table_index == 0]
    label_by_row = {n.row_index: n for n in cover_cells if n.col_index == 0}
    value_by_row = {n.row_index: n for n in cover_cells if n.col_index == 1}
    dark_red_node = next(n for n in bundle.nodes if n.kind == "paragraph" and n.has_color_run and "C00000" in n.run_colors)
    blue_node = next(n for n in bundle.nodes if n.kind == "paragraph" and n.has_color_run and "1F4E79" in n.run_colors)
    digit_node = next(n for n in bundle.nodes if n.kind == "paragraph" and "Times New Roman" in n.text)
    heading1_node = next(n for n in bundle.nodes if n.kind == "paragraph" and n.text.startswith("第1章"))

    cover_slots = [
        {"field_key": key, "label": label, "required": True,
         "target_node_id": value_by_row[row].node_id, "label_node_id": label_by_row[row].node_id,
         "fill_mode": "cell_replace", "evidence": label}
        for row, (label, key) in enumerate(_COVER_FIELDS_A)
    ]
    ir_payload = {
        "cover_slots": cover_slots,
        "chapter_policy": {"mode": "dynamic_archetype", "heading1_node_id": heading1_node.node_id,
                            "rationale": "按一级标题样式"},
        "instruction_removals": [
            {"node_id": dark_red_node.node_id, "kind": "example_body", "reason": "深红色填写说明"},
            {"node_id": blue_node.node_id, "kind": "example_body", "reason": "蓝色格式说明"},
        ],
        "object_policies": {
            "digit_latin_font_rule": {"enabled": True, "target_font": "Times New Roman",
                                       "scope_roles": ["heading1", "body"],
                                       "evidence_node_id": digit_node.node_id,
                                       "evidence_text": digit_node.text},
        },
    }

    calls = {"n": 0}

    def fake_resolve_cfg(_store, _user):
        return {"base_url": "https://example.invalid", "api_key": "k", "model": "m"}, "system"

    def fake_metered_chat(*_a, **_kw):
        calls["n"] += 1
        return json.dumps(ir_payload, ensure_ascii=False)

    monkeypatch.setattr(ai_api, "_resolve_cfg", fake_resolve_cfg)
    monkeypatch.setattr(ai_api, "_metered_chat", fake_metered_chat)

    response = client.post("/api/templates/parse", files={"file": ("master.docx", original_bytes)})
    assert response.status_code == 200, response.text
    candidate = response.json()
    extensions = candidate["definition"]["extensions"]
    assert extensions["compiler_mode"] == "llm"
    assert extensions["fallback_reason"] is None
    assert extensions["semantic_ir"]
    assert extensions["fact_nodes_summary"]
    assert calls["n"] == 1

    template = PaperTemplate(
        id="tpl-" + uuid.uuid4().hex, name="异构封面母版", source_docx="local.docx",
        sections=extract_section_tree(path), styles=import_template_styles(path)["styles"],
        meta_fields=[],
    )
    spec = extract_writing_specification(path)
    confirmation = ConfirmWritingProfile(
        expected_specification_sha256=spec.specification_sha256, accept_recommended=True,
        remove_template_instructions=True, accept_new_object_defaults=True,
        semantic_ir=extensions["semantic_ir"],
        confirmed_digit_font_rule_ids=["semantic:" + digit_node.node_id],
    )
    signed = compile_profile(template, path, confirmation, actor=actor["id"])
    assert signed.source_execution["compiler_version"] == PROFILE_VERSION
    assert signed.source_execution.get("digit_font_rule", {}).get("font") == "Times New Roman"
    assert len(signed.source_execution.get("semantic_cover_slots") or []) == len(_COVER_FIELDS_A)
    assert len(signed.source_execution.get("semantic_instruction_removals") or []) == 2

    grouped: dict[str, list] = {}
    for n in flatten(signed.sections):
        if n.type.value != "toc":
            grouped.setdefault(n.type.value, []).append((n.key, n.title))
    project_meta = {"title": "学生最终题目", "school": "示例大学",
                     "author": "测试学生", "student_id": "2026E2E001",
                     "secondary_college": "计算机学院", "major_direction": "人工智能",
                     "security_level": "公开", "title_zh": "基于语义编译的模板引擎研究",
                     "title_en": "Semantic Template Compilation"}
    sections = [
        ProjectSection(key=grouped["abstract"][0][0], type="abstract", title=grouped["abstract"][0][1],
                       paragraphs=[ParagraphBlock(id="abs-p", text="学生摘要内容。")]),
        ProjectSection(key=grouped["heading1"][0][0], type="heading1", title=grouped["heading1"][0][1],
                       paragraphs=[ParagraphBlock(id="ch1-p", text="学生正文内容。")]),
        ProjectSection(key=grouped["references"][0][0], type="references", title=grouped["references"][0][1],
                       paragraphs=[ParagraphBlock(id="ref-p", text="[1] 学生文献。")]),
    ]
    project = WritingProject(id="proj-" + uuid.uuid4().hex, template_id=signed.id,
                              meta=project_meta, sections=sections)

    output = tmp_path / "scenario_a_output.docx"
    render_master_docx(project, signed, str(output), source_path=str(path))
    output_bytes = output.read_bytes()
    report = inspect_docx_output(output_bytes, project, signed, source_template_bytes=original_bytes)
    assert report["status"] == "pass", [(c["rule"], c["object"], c.get("actual"))
                                         for c in report["checks"] if c["status"] != "pass"]
    assert calls["n"] == 1
    assert path.read_bytes() == original_bytes

    with zipfile.ZipFile(BytesIO(output_bytes)) as archive:
        exported_text = archive.read("word/document.xml").decode("utf-8")
    assert "计算机学院" in exported_text and "人工智能" in exported_text and "公开" in exported_text
    assert "请在此处填写题目" not in exported_text and "仅供参考格式" not in exported_text


# --- Scenario C: teacher semantic_ir override & fail-closed grounding ---

def _build_scenario_c_master(tmp_path):
    doc = Document()
    doc.styles["Normal"].font.size = Pt(12)
    cover = doc.add_table(rows=1, cols=2)
    cover.rows[0].cells[0].text = "题目："
    cover.rows[0].cells[1].text = ""
    doc.add_heading("第1章 绪论", 1)
    doc.add_paragraph("示例正文。")
    path = tmp_path / "scenario_c_master.docx"
    doc.save(path)
    return path


def test_scenario_c_teacher_semantic_ir_override_succeeds(tmp_path):
    from app.services.template_fact_bundle import build_template_fact_bundle

    path = _build_scenario_c_master(tmp_path)
    bundle = build_template_fact_bundle(path.read_bytes())
    label_node = next(n for n in bundle.nodes if n.kind == "table_cell" and n.col_index == 0)
    value_node = next(n for n in bundle.nodes if n.kind == "table_cell" and n.col_index == 1)

    ir_payload = {
        "cover_slots": [{
            "field_key": "custom_title", "label": "自定义标题标签", "required": False,
            "target_node_id": value_node.node_id, "label_node_id": label_node.node_id,
            "fill_mode": "cell_replace", "evidence": "题目：",
        }],
    }
    template = PaperTemplate(
        id="tpl-" + uuid.uuid4().hex, name="教师改写母版", source_docx="local.docx",
        sections=extract_section_tree(path), styles=import_template_styles(path)["styles"],
        meta_fields=[],
    )
    spec = extract_writing_specification(path)
    confirmation = ConfirmWritingProfile(
        expected_specification_sha256=spec.specification_sha256, accept_recommended=True,
        remove_template_instructions=True, accept_new_object_defaults=True,
        semantic_ir=ir_payload,
    )
    signed = compile_profile(template, path, confirmation, actor="teacher-override-test")
    assert signed.source_execution["compiler_version"] == PROFILE_VERSION
    slots = signed.source_execution.get("semantic_cover_slots") or []
    assert len(slots) == 1
    assert slots[0]["label"] == "自定义标题标签"
    assert slots[0]["required"] is False


def test_scenario_c_forged_node_id_rejected_fail_closed(tmp_path):
    path = _build_scenario_c_master(tmp_path)
    template = PaperTemplate(
        id="tpl-" + uuid.uuid4().hex, name="教师改写母版", source_docx="local.docx",
        sections=extract_section_tree(path), styles=import_template_styles(path)["styles"],
        meta_fields=[],
    )
    spec = extract_writing_specification(path)
    forged_ir = {
        "cover_slots": [{
            "field_key": "custom_title", "label": "伪造标签", "required": False,
            "target_node_id": "forged-node-id-does-not-exist", "label_node_id": "forged-label-id",
            "fill_mode": "cell_replace", "evidence": "题目：",
        }],
    }
    confirmation = ConfirmWritingProfile(
        expected_specification_sha256=spec.specification_sha256, accept_recommended=True,
        remove_template_instructions=True, accept_new_object_defaults=True,
        semantic_ir=forged_ir,
    )
    with pytest.raises(ProfileError, match="接地校验失败"):
        compile_profile(template, path, confirmation, actor="teacher-override-test")


def test_scenario_c_unwhitelisted_checker_rejected_fail_closed(tmp_path):
    path = _build_scenario_c_master(tmp_path)
    template = PaperTemplate(
        id="tpl-" + uuid.uuid4().hex, name="教师改写母版", source_docx="local.docx",
        sections=extract_section_tree(path), styles=import_template_styles(path)["styles"],
        meta_fields=[],
    )
    spec = extract_writing_specification(path)
    bad_ir = {
        "content_rules": [{"checker": "os.system", "target_role": "body", "params": {}}],
    }
    confirmation = ConfirmWritingProfile(
        expected_specification_sha256=spec.specification_sha256, accept_recommended=True,
        remove_template_instructions=True, accept_new_object_defaults=True,
        semantic_ir=bad_ir,
    )
    with pytest.raises(ProfileError, match="接地校验失败"):
        compile_profile(template, path, confirmation, actor="teacher-override-test")
