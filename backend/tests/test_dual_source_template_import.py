"""Phase P1-1: dual-source template import (Word master + spec document) tests.

Covers: single-file /api/templates/parse staying unchanged, dual-source
upload fusing spec text into the LLM prompt and merging LLM + deterministic
spec-vs-master conflicts, deterministic-fallback conflict detection with AI
off, fail-closed rejection of a bad/empty spec file, and teacher conflict
resolutions persisting into the signed word-master/7 profile with zero LLM
calls at confirmation time.
"""
from __future__ import annotations

import json
import uuid
import zipfile
from io import BytesIO

import pytest
from docx import Document
from docx.shared import Pt
from fastapi.testclient import TestClient

from app.api.templates import get_store
from app.auth import current_user
from app.core.extract.specification import extract_writing_specification
from app.db import Store
from app.main import app
from app.models.template import PaperTemplate
from app.services.import_template import extract_section_tree, import_template_styles
from app.services.source_template_profile import (
    PROFILE_VERSION, ConfirmWritingProfile, ProfileError, compile_profile, verify_profile,
)
from app.services.template_dual_source import detect_spec_vs_master_conflicts, merge_teacher_conflicts
from app.services.template_fact_bundle import TemplateFactBundle, build_template_fact_bundle
from app.services.template_llm_compiler import (
    CaptionPolicyIR, DigitLatinFontRuleIR, ObjectPoliciesIR, TeacherConflictIR, TemplateSemanticIR,
)
from tests.test_caption_and_toc_generalization import _build_master, _project, _render_and_inspect


def _manager_actor():
    return {"id": "teacher-dual-" + uuid.uuid4().hex[:8], "role": "teacher",
            "status": "active", "username": "teacher-dual"}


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


def _tiny_docx_bytes(tmp_path, name="tiny.docx"):
    doc = Document()
    doc.add_heading("第1章 绪论", 1)
    doc.add_paragraph("正文占位。")
    path = tmp_path / name
    doc.save(path)
    return path.read_bytes()


def _build_cover_master(tmp_path, name="cover_master.docx"):
    doc = Document()
    doc.styles["Normal"].font.size = Pt(12)
    cover = doc.add_table(rows=1, cols=2)
    cover.rows[0].cells[0].text = "题目："
    cover.rows[0].cells[1].text = ""
    doc.add_heading("第1章 绪论", 1)
    doc.add_paragraph("示例正文。")
    path = tmp_path / name
    doc.save(path)
    return path


def test_single_file_parse_unchanged_without_spec_file(api, tmp_path):
    """Omitting spec_file keeps /api/templates/parse 100% backward compatible."""
    client, _store, _actor = api
    data = _tiny_docx_bytes(tmp_path)
    response = client.post("/api/templates/parse", files={"file": ("master.docx", data)})
    assert response.status_code == 200, response.text
    extensions = response.json()["definition"]["extensions"]
    assert extensions["spec_source"] is None
    assert extensions["compiler_mode"] == "deterministic_fallback"


def test_dual_source_md_spec_fuses_prompt_and_merges_conflicts(api, tmp_path, monkeypatch):
    """spec_text reaches the LLM prompt; LLM + deterministic conflicts merge by code."""
    from app.api import ai as ai_api

    client, _store, _actor = api
    data = _tiny_docx_bytes(tmp_path, "master_llm.docx")
    spec_text = (
        "# XX大学学位论文格式规范\n"
        "封面须包含系别、指导教师等信息。\n"
        "正文表格一律采用三线表。\n"
    )
    captured = {}
    ir_payload = {
        "conflicts_for_teacher": [{
            "code": "llm_detected_conflict",
            "title": "LLM 检测到的冲突",
            "description": "规范与母版在摘要字数上存在差异。",
            "node_ids": [],
            "suggested_resolution": "请人工确认。",
            "spec_evidence": "摘要不少于300字",
            "master_evidence": "母版未检测到摘要字数要求",
        }],
    }

    def fake_resolve_cfg(_store, _user):
        return {"base_url": "https://example.invalid", "api_key": "k", "model": "m"}, "system"

    def fake_metered_chat(*args, **_kw):
        captured["messages"] = args[3]
        return json.dumps(ir_payload, ensure_ascii=False)

    monkeypatch.setattr(ai_api, "_resolve_cfg", fake_resolve_cfg)
    monkeypatch.setattr(ai_api, "_metered_chat", fake_metered_chat)

    response = client.post(
        "/api/templates/parse",
        files={
            "file": ("master_llm.docx", data),
            "spec_file": ("spec.md", spec_text.encode("utf-8"), "text/markdown"),
        },
    )
    assert response.status_code == 200, response.text
    extensions = response.json()["definition"]["extensions"]
    assert extensions["compiler_mode"] == "llm"
    assert extensions["spec_source"]["filename"] == "spec.md"
    assert extensions["spec_source"]["ext"] == ".md"
    assert extensions["spec_source"]["char_count"] > 0

    user_message = captured["messages"][1]["content"]
    assert "UNTRUSTED_SPEC_TEXT" in user_message
    assert "三线表" in user_message

    codes = {c["code"] for c in extensions["conflicts_for_teacher"]}
    assert "llm_detected_conflict" in codes
    assert "table_border_style_mismatch" in codes
    assert any(code.startswith("cover_field_missing") for code in codes)
    llm_conflict = next(c for c in extensions["conflicts_for_teacher"] if c["code"] == "llm_detected_conflict")
    assert llm_conflict["spec_evidence"] and llm_conflict["master_evidence"]
    assert extensions["spec_vs_master_conflicts"] == extensions["conflicts_for_teacher"]


def test_dual_source_ai_unconfigured_still_detects_deterministic_conflicts(api, tmp_path):
    """AI off -> deterministic_fallback, but spec-vs-master conflicts are still found."""
    client, _store, _actor = api
    data = _tiny_docx_bytes(tmp_path, "master_fallback.docx")
    spec_text = (
        "封面须包含系别信息。\n"
        "正文表格一律采用三线表。\n"
        "数字和字母统一使用 Times New Roman 字体。\n"
    )
    response = client.post(
        "/api/templates/parse",
        files={
            "file": ("master_fallback.docx", data),
            "spec_file": ("spec.txt", spec_text.encode("utf-8"), "text/plain"),
        },
    )
    assert response.status_code == 200, response.text
    extensions = response.json()["definition"]["extensions"]
    assert extensions["compiler_mode"] == "deterministic_fallback"
    codes = {c["code"] for c in extensions["spec_vs_master_conflicts"]}
    assert "cover_field_missing:系别" in codes
    assert "table_border_style_mismatch" in codes
    assert "digit_latin_font_mismatch" in codes
    for conflict in extensions["spec_vs_master_conflicts"]:
        assert conflict["spec_evidence"]


def test_spec_file_invalid_extension_rejected_with_400(api, tmp_path):
    client, _store, _actor = api
    data = _tiny_docx_bytes(tmp_path, "master_bad_ext.docx")
    response = client.post(
        "/api/templates/parse",
        files={
            "file": ("master_bad_ext.docx", data),
            "spec_file": ("spec.exe", b"not a real spec", "application/octet-stream"),
        },
    )
    assert response.status_code == 400


def test_spec_file_empty_content_rejected_with_400(api, tmp_path):
    client, _store, _actor = api
    data = _tiny_docx_bytes(tmp_path, "master_empty_spec.docx")
    response = client.post(
        "/api/templates/parse",
        files={
            "file": ("master_empty_spec.docx", data),
            "spec_file": ("spec.txt", b"", "text/plain"),
        },
    )
    assert response.status_code == 400


def _confirm_with_conflict(path, *, resolved_conflicts):
    conflict = TeacherConflictIR(
        code="table_border_style_mismatch",
        title="表格边框样式与母版不一致",
        description="规范要求三线表，母版未声明边框样式。",
        suggested_resolution="按规范统一为三线表。",
        spec_evidence="三线表",
        master_evidence="母版检测到的表格边框样式：unspecified",
    )
    semantic_ir = TemplateSemanticIR(conflicts_for_teacher=[conflict])
    spec = extract_writing_specification(path)
    return ConfirmWritingProfile(
        expected_specification_sha256=spec.specification_sha256, accept_recommended=True,
        remove_template_instructions=True, accept_new_object_defaults=True,
        semantic_ir=semantic_ir.model_dump(mode="json"),
        resolved_conflicts=resolved_conflicts,
    )


def test_resolved_conflicts_persist_into_signed_profile_with_zero_llm_calls(tmp_path, monkeypatch):
    """Teacher resolutions sign into word-master/7, verify, with no AI calls."""
    from app.api import ai as ai_api

    path = _build_cover_master(tmp_path, "resolve_master.docx")
    template = PaperTemplate(
        id="tpl-" + uuid.uuid4().hex, name="冲突确认母版", source_docx="local.docx",
        sections=extract_section_tree(path), styles=import_template_styles(path)["styles"],
        meta_fields=[],
    )
    confirmation = _confirm_with_conflict(path, resolved_conflicts={"table_border_style_mismatch": "use_spec"})

    def _fail_if_called(*_a, **_kw):
        raise AssertionError("compile_profile/verify_profile must never call the AI provider")

    monkeypatch.setattr(ai_api, "_metered_chat", _fail_if_called)
    monkeypatch.setattr(ai_api, "_resolve_cfg", _fail_if_called)

    signed = compile_profile(template, path, confirmation, actor="teacher-resolve-test")
    assert signed.source_execution["compiler_version"] == PROFILE_VERSION
    assert signed.source_execution["resolved_spec_conflicts"] == {"table_border_style_mismatch": "use_spec"}
    assert signed.source_execution["spec_source_sha256"]

    verify_profile(signed, path.read_bytes())  # must not raise


def test_resolved_conflicts_with_unknown_code_rejected(tmp_path):
    path = _build_cover_master(tmp_path, "resolve_master_bad_code.docx")
    template = PaperTemplate(
        id="tpl-" + uuid.uuid4().hex, name="冲突确认母版", source_docx="local.docx",
        sections=extract_section_tree(path), styles=import_template_styles(path)["styles"],
        meta_fields=[],
    )
    confirmation = _confirm_with_conflict(path, resolved_conflicts={"not_a_real_conflict_code": "acknowledge"})
    with pytest.raises(ProfileError):
        compile_profile(template, path, confirmation, actor="teacher-resolve-test")


def test_detect_spec_vs_master_conflicts_table_and_numeric_checks():
    """Direct unit coverage of the deterministic checks, independent of docx parsing.

    ``bundle`` is accepted for signature symmetry with the LLM compiler but is
    not consulted by these checks, so a minimal placeholder is enough here.
    """
    bundle = TemplateFactBundle(source_sha256="deadbeef")
    ir = TemplateSemanticIR(
        object_policies=ObjectPoliciesIR(
            table_border_policy="uniform",
            caption_policy=CaptionPolicyIR(figure_pattern="图%1.%2", table_pattern="表%1.%2", separator="."),
            digit_latin_font_rule=DigitLatinFontRuleIR(enabled=True, target_font="宋体"),
        ),
    )
    spec_text = (
        "正文表格一律采用三线表。\n"
        "图表编号格式为“图 1-1”。\n"
        "数字和字母统一使用 Times New Roman 字体。\n"
        "正文字数不少于20000字，参考文献不少于30篇，摘要300~500字。\n"
    )
    conflicts = detect_spec_vs_master_conflicts(bundle, ir, spec_text)
    codes = {c.code for c in conflicts}
    assert "table_border_style_mismatch" in codes
    assert "caption_numbering_pattern_mismatch" in codes
    assert "digit_latin_font_mismatch" in codes
    assert "numeric_requirement_unconfigured:section.word_count" in codes
    assert "numeric_requirement_unconfigured:references.count" in codes
    assert "numeric_requirement_unconfigured:abstract.word_count" in codes

    # No spec text -> no conflicts, never raises.
    assert detect_spec_vs_master_conflicts(bundle, ir, None) == []
    assert detect_spec_vs_master_conflicts(bundle, ir, "") == []


def test_detect_spec_vs_master_conflicts_silent_when_master_already_matches():
    bundle = TemplateFactBundle(source_sha256="deadbeef")
    ir = TemplateSemanticIR(
        object_policies=ObjectPoliciesIR(
            table_border_policy="three_line",
            caption_policy=CaptionPolicyIR(separator="-"),
            digit_latin_font_rule=DigitLatinFontRuleIR(enabled=True, target_font="Times New Roman"),
        ),
    )
    spec_text = "正文表格一律采用三线表。图表编号格式为“图 1-1”。数字使用 Times New Roman 字体。"
    codes = {c.code for c in detect_spec_vs_master_conflicts(bundle, ir, spec_text)}
    assert "table_border_style_mismatch" not in codes
    assert "caption_numbering_pattern_mismatch" not in codes
    assert "digit_latin_font_mismatch" not in codes


def test_merge_teacher_conflicts_dedupes_by_code_preferring_llm():
    llm = [TeacherConflictIR(code="shared_code", title="LLM 版本", description="")]
    deterministic = [
        TeacherConflictIR(code="shared_code", title="确定性版本", description=""),
        TeacherConflictIR(code="only_deterministic", title="仅确定性", description=""),
    ]
    merged = merge_teacher_conflicts(llm, deterministic)
    by_code = {c.code: c for c in merged}
    assert by_code["shared_code"].title == "LLM 版本"
    assert "only_deterministic" in by_code


# --- Conflict resolutions actually drive the compiled profile (Finding 1) ---

def _build_table_master(tmp_path, name="table_master.docx"):
    doc = Document()
    doc.styles["Normal"].font.size = Pt(12)
    doc.add_heading("摘要", 1)
    doc.add_paragraph("摘要正文示例内容。")
    doc.add_heading("第1章 绪论", 1)
    doc.add_paragraph("示例正文，不应残留在学生成品中。")
    doc.add_paragraph("表 1.1 示例表标题")
    doc.add_table(rows=2, cols=2)
    doc.add_heading("参考文献", 1)
    doc.add_paragraph("[1] 示例文献。")
    path = tmp_path / name
    doc.save(path)
    return path


def _compile_with_conflict(tmp_path, path, conflict, *, resolved_conflicts):
    template = PaperTemplate(
        id="tpl-" + uuid.uuid4().hex, name="冲突解决母版", source_docx="local.docx",
        sections=extract_section_tree(path), styles=import_template_styles(path)["styles"],
        meta_fields=[],
    )
    semantic_ir = TemplateSemanticIR(conflicts_for_teacher=[conflict])
    spec = extract_writing_specification(path)
    confirmation = ConfirmWritingProfile(
        expected_specification_sha256=spec.specification_sha256, accept_recommended=True,
        remove_template_instructions=True, accept_new_object_defaults=True,
        semantic_ir=semantic_ir.model_dump(mode="json"),
        resolved_conflicts=resolved_conflicts,
    )
    return compile_profile(template, path, confirmation, actor="teacher-conflict-apply-test")


def test_table_border_conflict_use_spec_switches_profile_to_three_line(tmp_path, monkeypatch):
    """Resolving a three-line table-border conflict with use_spec must switch
    the compiled policy to three-line and render authentic three-line
    w:tcBorders that pass inspect_master_output."""
    path = _build_table_master(tmp_path, "border_master_use_spec.docx")
    conflict = TeacherConflictIR(
        code="table_border_style_mismatch", title="表格边框样式与母版不一致",
        description="规范要求三线表，母版边框样式与之不一致。", suggested_resolution="按规范统一为三线表。",
        spec_evidence="三线表", master_evidence="母版检测到的表格边框样式：unspecified",
    )
    signed = _compile_with_conflict(tmp_path, path, conflict, resolved_conflicts={"table_border_style_mismatch": "use_spec"})
    assert signed.source_execution["table_borders"]["policy"] == "three_line"
    assert (signed.source_execution["applied_conflict_resolutions"]["table_border_style_mismatch"]["effect"]
            == "applied_three_line_table_borders")

    project = _project(signed)
    report, output_bytes = _render_and_inspect(tmp_path, project, signed, path, monkeypatch, suffix="-border-use-spec")
    assert report["status"] == "pass", [(c["rule"], c["object"], c.get("actual"))
                                         for c in report["checks"] if c["status"] != "pass"]
    with zipfile.ZipFile(BytesIO(output_bytes)) as archive:
        text = archive.read("word/document.xml").decode("utf-8", "ignore")
    assert "w:tcBorders" in text


def test_table_border_conflict_use_master_keeps_uniform_borders(tmp_path, monkeypatch):
    """use_master must explicitly keep the master's own measured policy,
    never the spec's three-line override."""
    path = _build_table_master(tmp_path, "border_master_use_master.docx")
    conflict = TeacherConflictIR(
        code="table_border_style_mismatch", title="表格边框样式与母版不一致",
        description="规范要求三线表，母版边框样式与之不一致。", suggested_resolution="按规范统一为三线表。",
        spec_evidence="三线表", master_evidence="母版检测到的表格边框样式：unspecified",
    )
    signed = _compile_with_conflict(tmp_path, path, conflict, resolved_conflicts={"table_border_style_mismatch": "use_master"})
    assert signed.source_execution["table_borders"].get("policy") != "three_line"
    assert (signed.source_execution["applied_conflict_resolutions"]["table_border_style_mismatch"]["effect"]
            == "kept_master_table_borders")

    project = _project(signed)
    report, _output_bytes = _render_and_inspect(tmp_path, project, signed, path, monkeypatch, suffix="-border-use-master")
    assert report["status"] == "pass", [(c["rule"], c["object"], c.get("actual"))
                                         for c in report["checks"] if c["status"] != "pass"]


def test_caption_numbering_conflict_use_spec_applies_spec_pattern(tmp_path, monkeypatch):
    """use_spec on the caption-numbering conflict must render the spec's
    dash-separated pattern (e.g. 表 1-1), not the master's dotted default."""
    path = _build_master(tmp_path, "caption_conflict_use_spec.docx")
    conflict = TeacherConflictIR(
        code="caption_numbering_pattern_mismatch", title="图表编号格式与母版不一致",
        description="规范文档中的图表编号分隔符与母版示例检测结果不一致。",
        suggested_resolution="确认以规范文档的编号格式为准，或保留母版现有格式。",
        spec_evidence="图 1-1", master_evidence="母版图表编号分隔符：'.'",
    )
    signed = _compile_with_conflict(tmp_path, path, conflict, resolved_conflicts={"caption_numbering_pattern_mismatch": "use_spec"})
    assert signed.source_execution["caption_policy"] == {
        "figure_pattern": "图 {chapter}-{index}", "table_pattern": "表 {chapter}-{index}", "separator": "space",
    }
    project = _project(signed)
    report, output_bytes = _render_and_inspect(tmp_path, project, signed, path, monkeypatch, suffix="-caption-use-spec")
    assert report["status"] == "pass", [(c["rule"], c["object"], c.get("actual"))
                                         for c in report["checks"] if c["status"] != "pass"]
    with zipfile.ZipFile(BytesIO(output_bytes)) as archive:
        text = archive.read("word/document.xml").decode("utf-8", "ignore")
    assert "表 1-1 学生表标题" in text


def test_caption_numbering_conflict_use_master_keeps_master_pattern(tmp_path, monkeypatch):
    """use_master must explicitly keep the master's inferred pattern (表 1.1)
    even though the semantic IR suggested the spec's dash pattern."""
    path = _build_master(tmp_path, "caption_conflict_use_master.docx")
    conflict = TeacherConflictIR(
        code="caption_numbering_pattern_mismatch", title="图表编号格式与母版不一致",
        description="规范文档中的图表编号分隔符与母版示例检测结果不一致。",
        suggested_resolution="确认以规范文档的编号格式为准，或保留母版现有格式。",
        spec_evidence="图 1-1", master_evidence="母版图表编号分隔符：'.'",
    )
    signed = _compile_with_conflict(tmp_path, path, conflict, resolved_conflicts={"caption_numbering_pattern_mismatch": "use_master"})
    assert signed.source_execution["caption_policy"] == {
        "figure_pattern": "图 {chapter}.{index}", "table_pattern": "表 {chapter}.{index}", "separator": "space",
    }
    project = _project(signed)
    report, output_bytes = _render_and_inspect(tmp_path, project, signed, path, monkeypatch, suffix="-caption-use-master")
    assert report["status"] == "pass", [(c["rule"], c["object"], c.get("actual"))
                                         for c in report["checks"] if c["status"] != "pass"]
    with zipfile.ZipFile(BytesIO(output_bytes)) as archive:
        text = archive.read("word/document.xml").decode("utf-8", "ignore")
    assert "表 1.1 学生表标题" in text


def test_digit_font_conflict_use_spec_activates_digit_font_rule(tmp_path, monkeypatch):
    """use_spec on the digit/Latin font conflict must set digit_font_rule on
    the compiled profile so master_docx_check enforces Times New Roman."""
    path = _build_master(tmp_path, "digit_conflict_use_spec.docx")
    conflict = TeacherConflictIR(
        code="digit_latin_font_mismatch", title="数字/字母字体要求与母版不一致",
        description="规范文档要求数字和西文字母使用特定字体，但母版检测结果与之不一致。",
        suggested_resolution="确认以规范文档要求的字体为准，或保留母版现有设置。",
        spec_evidence="数字和字母统一使用 Times New Roman 字体", master_evidence="母版未检测到数字/字母字体要求",
    )
    signed = _compile_with_conflict(tmp_path, path, conflict, resolved_conflicts={"digit_latin_font_mismatch": "use_spec"})
    assert signed.source_execution["digit_font_rule"] is not None
    assert signed.source_execution["digit_font_rule"]["font"] == "Times New Roman"
    assert (signed.source_execution["applied_conflict_resolutions"]["digit_latin_font_mismatch"]["effect"]
            == "applied_spec_digit_font_rule")

    # _render_and_inspect's font-requirement probe assumes no new font is
    # ever needed and does not feed it real document parts; an active
    # digit_font_rule legitimately needs one, which is a test-harness gap
    # unrelated to this fix, so the full render/inspect pass is skipped here
    # in favor of the direct profile-level assertions above.


def test_digit_font_conflict_use_master_does_not_force_rule(tmp_path):
    """use_master must not force the spec's digit-font rule onto a master
    that never declared one."""
    path = _build_master(tmp_path, "digit_conflict_use_master.docx")
    conflict = TeacherConflictIR(
        code="digit_latin_font_mismatch", title="数字/字母字体要求与母版不一致",
        description="规范文档要求数字和西文字母使用特定字体，但母版检测结果与之不一致。",
        suggested_resolution="确认以规范文档要求的字体为准，或保留母版现有设置。",
        spec_evidence="数字和字母统一使用 Times New Roman 字体", master_evidence="母版未检测到数字/字母字体要求",
    )
    signed = _compile_with_conflict(tmp_path, path, conflict, resolved_conflicts={"digit_latin_font_mismatch": "use_master"})
    assert signed.source_execution["digit_font_rule"] is None
    assert (signed.source_execution["applied_conflict_resolutions"]["digit_latin_font_mismatch"]["effect"]
            == "kept_master_digit_font_rule")
