"""Tests for Phase P2-1: multi-scenario template sandbox, bounded IRPatch
auto-repair loop, optional multimodal page-visual assist hook, and PII-free
capability gap extractor.
"""
from __future__ import annotations

import base64
import io
import json
import uuid
import zipfile
from pathlib import Path
from typing import Any

import pytest
from docx import Document
from docx.enum.section import WD_SECTION_START
from docx.oxml import OxmlElement
from docx.shared import Pt
from lxml import etree
from pydantic import ValidationError

from app.core.extract.specification import extract_writing_specification
from app.core.extract.xml_utils import NS, qn
from app.models.template import MetaField, PaperTemplate
from app.services import template_sandbox_repair as tsr
from app.services.import_template import extract_section_tree, import_template_styles
from app.services.source_template_profile import ConfirmWritingProfile, compile_profile
from app.services.template_fact_bundle import build_template_fact_bundle
from app.services.template_llm_compiler import (
    CoverSlotIR,
    InstructionRemovalIR,
    TeacherConflictIR,
    TemplateSemanticIR,
    UnsupportedGapIR,
    build_deterministic_fallback_ir,
)


def _build_synthetic_master(
    tmp_path: Path,
    *,
    filename: str = "master.docx",
    include_refs: bool = True,
    include_declaration: bool = True,
    include_english_abstract: bool = True,
    include_acknowledgements: bool = True,
    include_omml_placeholder: bool = False,
    include_instruction_red: bool = False,
    include_heading2: bool = True,
    include_pii_markers: bool = False,
) -> tuple[Path, PaperTemplate, ConfirmWritingProfile]:
    doc = Document()
    normal = doc.styles["Normal"]
    normal.font.size = Pt(12)
    normal.font.name = "Times New Roman"
    normal.element.get_or_add_rPr().rFonts.set(qn("w:eastAsia"), "宋体")
    normal.paragraph_format.line_spacing = 1.5

    doc.add_paragraph("毕业设计报告")
    doc.add_paragraph("题目：秘密论文题目XYZ" if include_pii_markers else "题目：原示例题目")
    table = doc.add_table(rows=2, cols=2)
    table.rows[0].cells[0].text = "学生姓名："
    table.rows[0].cells[1].text = "张三测试" if include_pii_markers else ""
    table.rows[1].cells[0].text = "学生学号："
    table.rows[1].cells[1].text = "13800138000" if include_pii_markers else ""
    if include_pii_markers:
        doc.add_paragraph("联系邮箱：student2027@example.edu")

    doc.sections[0].header.paragraphs[0].text = "固定校名与页眉"
    footer = doc.sections[0].footer.paragraphs[0]
    field = OxmlElement("w:fldSimple")
    field.set(qn("w:instr"), "PAGE")
    footer._p.append(field)

    doc.add_section(WD_SECTION_START.NEW_PAGE)
    if include_declaration:
        doc.add_heading("诚信声明", 1)
        doc.add_paragraph("本人郑重声明所呈交的论文是独立完成的研究成果。")
    doc.add_heading("摘要", 1)
    doc.add_paragraph("摘要正文示例内容，长度足够用于识别正文基础样式特征。" * 3)
    if include_english_abstract:
        doc.add_heading("Abstract", 1)
        doc.add_paragraph("Abstract sample content for deterministic template verification.")
    doc.add_heading("第1章 绪论", 1)
    doc.add_paragraph("这是源模板的示例正文，用于测试正文抽取与替换逻辑。" * 4)
    if include_instruction_red:
        p = doc.add_paragraph()
        r = p.add_run("填写说明：此处请替换为研究背景内容。")
        from docx.shared import RGBColor
        r.font.color.rgb = RGBColor(0xFF, 0x00, 0x00)
    if include_heading2:
        doc.add_heading("1.1 研究背景", 2)
        doc.add_paragraph("二级标题正文示例内容，保持段落行距与字体设置。")
        doc.add_heading("1.2 研究内容", 2)
        doc.add_paragraph("这是第二小节的示例正文。")
    if include_omml_placeholder:
        math_p = doc.add_paragraph()
        omath = etree.SubElement(math_p._p, qn("m:oMath"))
        mr = etree.SubElement(omath, qn("m:r"))
        mt = etree.SubElement(mr, qn("m:t"))
        mt.text = "x=1"
    if include_refs:
        doc.add_heading("参考文献", 1)
        doc.add_paragraph("[1] 示例文献作者. 论文格式研究[J]. 计算机科学, 2024, 51(1): 1-10.")
    if include_acknowledgements:
        doc.add_heading("致谢", 1)
        doc.add_paragraph("感谢指导教师的悉心指导。")

    path = tmp_path / filename
    doc.save(path)
    spec = extract_writing_specification(path)
    template = PaperTemplate(
        id="tpl-" + uuid.uuid4().hex,
        name="沙盒测试母版",
        source_docx=filename,
        sections=extract_section_tree(path),
        styles=import_template_styles(path)["styles"],
        meta_fields=[
            MetaField(key="title", label="题目"),
            MetaField(key="author", label="姓名"),
            MetaField(key="student_id", label="学号"),
        ],
    )
    confirmation = ConfirmWritingProfile(
        expected_specification_sha256=spec.specification_sha256,
        accept_recommended=True,
        remove_template_instructions=True,
        accept_new_object_defaults=True,
    )
    return path, template, confirmation


def _build_scenario_result(
    scenario: str,
    codes: list[str],
    *,
    obj: str = "doc",
) -> tsr.ScenarioTrialResult:
    failures = [
        tsr.SandboxCheckFailure(
            code=code,
            object=obj,
            message=f"{code} failed",
            severity="blocker",
            category="structure",
        )
        for code in codes
    ]
    return tsr.ScenarioTrialResult(
        scenario=scenario,
        status="fail" if failures else "pass",
        check_count=max(1, len(failures)),
        passed_count=0 if failures else 1,
        failed_count=len(failures),
        blocking_failures=failures,
        layout_verification="skipped_no_runner",
    )


def test_clean_template_runs_all_scenarios_and_passes_round_zero(tmp_path: Path):
    source_path, template, confirmation = _build_synthetic_master(tmp_path)
    report = tsr.run_template_sandbox_repair(template, source_path, confirmation)

    assert report.repair_status == "clean_initial"
    assert report.rounds_executed == 0
    assert report.initial_blocking_count == 0
    assert report.final_blocking_count == 0
    assert report.layout_verification == "skipped_no_runner"

    names = [s.scenario for s in report.initial_scenarios]
    assert names == ["normal", "stress", "dynamic_edit"]
    for scenario in report.initial_scenarios:
        assert scenario.status == "pass", scenario.blocking_failures
        assert scenario.layout_verification == "skipped_no_runner"
        assert scenario.output_sha256


def test_fixed_mode_omits_dynamic_edit_scenario(tmp_path: Path):
    source_path, template, confirmation = _build_synthetic_master(tmp_path)
    fixed_req = confirmation.model_copy(update={"chapter_policy_mode": "fixed"})
    report = tsr.run_template_sandbox_repair(template, source_path, fixed_req)

    assert report.repair_status == "clean_initial"
    names = [s.scenario for s in report.initial_scenarios]
    assert names == ["normal", "stress"]


def test_stress_scenario_builds_10_refs_table_png_and_empty_declaration(tmp_path: Path):
    source_path, template, confirmation = _build_synthetic_master(tmp_path)
    compiled = compile_profile(template, source_path, confirmation, actor="test")
    profile = compiled.source_execution

    normal = tsr.build_sandbox_project("normal", compiled, profile)
    stress = tsr.build_sandbox_project("stress", compiled, profile, image_url="/media/uploads/demo-fig.png")

    decl_normal = next(s for s in normal.sections if str(s.type) == "declaration")
    decl_stress = next(s for s in stress.sections if str(s.type) == "declaration")
    assert decl_normal.paragraphs == []
    assert decl_stress.paragraphs == []

    ref_normal = next(s for s in normal.sections if str(s.type) == "references")
    ref_stress = next(s for s in stress.sections if str(s.type) == "references")
    assert len(ref_normal.paragraphs) == 3
    assert len(ref_stress.paragraphs) == 10

    assert any(b.type == "table" and b.table and b.table.rows == 3 and b.table.cols == 3 for s in stress.sections for b in s.paragraphs)
    assert any(b.type == "image" and b.image and b.image.url.endswith(".png") for s in stress.sections for b in s.paragraphs)

    png_bytes = tsr._make_synthetic_png()
    assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    assert b"IHDR" in png_bytes and b"IDAT" in png_bytes and b"IEND" in png_bytes


def test_deterministic_round1_repair_fixes_dynamic_incompatibility(tmp_path: Path, monkeypatch):
    source_path, template, confirmation = _build_synthetic_master(tmp_path)
    bundle = build_template_fact_bundle(source_path.read_bytes())
    ir = build_deterministic_fallback_ir(bundle)
    assert ir.chapter_policy.mode == "dynamic_archetype"

    calls = {"count": 0}
    real_run = tsr.run_scenario_trials

    def fake_trials(compiled_tpl, src_path, *, layout_refresh_fn=None):
        calls["count"] += 1
        profile = compiled_tpl.source_execution
        if (profile.get("chapter_policy") or {}).get("mode") == "dynamic_archetype":
            return [
                _build_scenario_result("normal", []),
                _build_scenario_result("stress", []),
                _build_scenario_result("dynamic_edit", ["master.project_sections"], obj="dyn"),
            ]
        return real_run(compiled_tpl, src_path, layout_refresh_fn=layout_refresh_fn)

    monkeypatch.setattr(tsr, "run_scenario_trials", fake_trials)

    report = tsr.run_template_sandbox_repair(template, source_path, confirmation, semantic_ir=ir)
    assert report.repair_status == "repaired"
    assert report.rounds_executed == 1
    assert report.initial_blocking_count == 1
    assert report.final_blocking_count == 0
    assert report.final_ir.chapter_policy.mode == "fixed"
    assert report.rounds[0].status == "applied"
    assert report.rounds[0].resolved_codes == ["master.project_sections"]


def test_deterministic_proposer_instruction_and_cover_collision(tmp_path: Path):
    source_path, template, confirmation = _build_synthetic_master(tmp_path, include_instruction_red=True)
    bundle = build_template_fact_bundle(source_path.read_bytes())
    red_node = next(n for n in bundle.nodes if n.kind == "paragraph" and n.has_color_run and not n.is_heading_candidate)

    # Build an IR missing the red instruction removal and carrying a colliding cover slot.
    ir = TemplateSemanticIR(
        cover_slots=[
            CoverSlotIR(
                field_key="author",
                label="姓名",
                target_node_id="tbl:0:r0:c1",
                fill_mode="cell_replace",
            )
        ],
        instruction_removals=[],
    )
    scenarios = [
        _build_scenario_result("normal", ["master.semantic_instructions_stripped", "master.field_label_visibility"], obj="author"),
    ]
    proposal, rec, req_teacher = tsr.propose_deterministic_patch(
        scenarios, bundle, ir, compiled_profile={"fields": [{"key": "author"}]},
    )
    op_types = [op.op for op in proposal.ops]
    assert "add_instruction_removal" in op_types
    assert "remove_cover_slot" in op_types
    assert any(getattr(op, "node_id", None) == red_node.node_id for op in proposal.ops)
    assert rec == []
    assert req_teacher is False


def test_llm_repair_via_metered_chat_receives_visual_hints_across_rounds(tmp_path: Path, monkeypatch):
    source_path, template, confirmation = _build_synthetic_master(tmp_path, include_instruction_red=True)
    bundle = build_template_fact_bundle(source_path.read_bytes())
    ir = build_deterministic_fallback_ir(bundle)
    # Remove instruction_removals so Round 1 can add it back via LLM proposer.
    red_node = next(n for n in bundle.nodes if n.kind == "paragraph" and n.has_color_run and not n.is_heading_candidate)
    ir.instruction_removals = []

    seen_messages: list[list[dict[str, str]]] = []
    chat_calls = {"n": 0}

    def fake_metered_chat(store, user, cfg, messages, temperature, *, action, source, idempotency_key=None):
        chat_calls["n"] += 1
        seen_messages.append(messages)
        if chat_calls["n"] == 1:
            return json.dumps({
                "ops": [{
                    "op": "add_instruction_removal",
                    "node_id": red_node.node_id,
                    "kind": "filling_hint",
                    "reason": "Remove leaked instruction text.",
                }],
                "source": "llm",
                "rationale": "round 1 fix",
            })
        return json.dumps({
            "ops": [{
                "op": "set_chapter_policy_mode",
                "mode": "fixed",
                "reason": "Downgrade dynamic mode after round 1.",
            }],
            "source": "llm",
            "rationale": "round 2 fix",
        })

    monkeypatch.setattr("app.api.ai._metered_chat", fake_metered_chat)

    def fake_trials(compiled_tpl, src_path, *, layout_refresh_fn=None):
        profile = compiled_tpl.source_execution
        rem_ids = {r.get("node_id") for r in profile.get("semantic_instruction_removals") or []}
        mode = (profile.get("chapter_policy") or {}).get("mode")
        codes: list[str] = []
        if red_node.node_id not in rem_ids:
            codes.append("master.semantic_instructions_stripped")
        if mode == "dynamic_archetype":
            codes.append("master.heading_style_custom")
        return [_build_scenario_result("normal", codes)]

    monkeypatch.setattr(tsr, "run_scenario_trials", fake_trials)

    # Use deterministic proposer yielding no ops so LLM handles both rounds cleanly.
    monkeypatch.setattr(
        tsr,
        "propose_deterministic_patch",
        lambda *args, **kwargs: (tsr.IRPatchProposal(ops=[], source="deterministic"), [], False),
    )

    report = tsr.run_template_sandbox_repair(
        template,
        source_path,
        confirmation,
        semantic_ir=ir,
        enable_llm_repair=True,
        llm_context={
            "store": object(),
            "user": {"id": "u-teacher"},
            "cfg": {"base_url": "https://example.invalid/v1", "model": "mock-model"},
            "idempotency_key_prefix": "tpl-repair-test",
        },
        enable_visual_assist=True,
        render_pages_fn=lambda data, limit: [b"fake-png-bytes"][:limit],
        vision_analyze_fn=lambda pages: [{
            "page_index": 1,
            "category": "cover_overflow",
            "severity": "warning",
            "summary": "Cover title wraps tightly near bottom margin.",
        }],
    )

    assert report.repair_status == "repaired"
    assert report.rounds_executed == 2
    assert chat_calls["n"] == 2
    assert "page_visual_hints" in seen_messages[0][1]["content"]
    assert "cover_overflow" in seen_messages[0][1]["content"]


def test_fail_closed_patch_validation_rejects_bad_ops(tmp_path: Path):
    source_path, _, _ = _build_synthetic_master(tmp_path, include_instruction_red=True)
    bundle = build_template_fact_bundle(source_path.read_bytes())
    ir = build_deterministic_fallback_ir(bundle)
    heading_node = next(n for n in bundle.nodes if n.kind == "paragraph" and n.is_heading_candidate)

    # Raw XML / XPath / extra keys must be rejected by Pydantic itself.
    with pytest.raises(ValidationError):
        tsr.IRPatchProposal.model_validate({
            "source": "llm",
            "ops": [{"op": "add_instruction_removal", "node_id": "//w:p[1]", "reason": "bad"}],
        })
    with pytest.raises(ValidationError):
        tsr.IRPatchProposal.model_validate({
            "source": "llm",
            "ops": [{"op": "add_instruction_removal", "node_id": "p:0", "reason": "<w:p/>"}],
        })
    with pytest.raises(ValidationError):
        tsr.IRPatchProposal.model_validate({
            "source": "llm",
            "extra_field": "nope",
            "ops": [],
        })

    # Server validator rejects forged node_id, heading collision, rule key collision, unwhitelisted caption pattern.
    patch = tsr.IRPatchProposal(
        source="llm",
        ops=[
            tsr.AddInstructionRemovalOp(op="add_instruction_removal", node_id="p:9999", reason="forged id"),
            tsr.AddInstructionRemovalOp(op="add_instruction_removal", node_id=heading_node.node_id, reason="drop heading"),
            tsr.AddCoverSlotOp(op="add_cover_slot", node_id="tbl:0:r0:c1", field_key="author", reason="clobber rule field"),
            tsr.SetCaptionPolicyOp(op="set_caption_policy", figure_pattern="FIG-{chapter}::{index}", reason="arbitrary"),
        ],
    )
    validated = tsr.validate_ir_patch(patch, bundle, ir, rule_field_keys={"author"})
    assert validated.accepted_ops == []
    assert len(validated.rejected_ops) == 4
    reasons = [r.reason for r in validated.rejected_ops]
    assert any("unknown_node_id" in r for r in reasons)
    assert any("collides_with_structural_heading" in r for r in reasons)
    assert any("collides_with_rule_field_key" in r for r in reasons)
    assert any("invalid_caption_policy" in r for r in reasons)


def test_monotonicity_guard_reverts_patch_introducing_new_code(tmp_path: Path, monkeypatch):
    source_path, template, confirmation = _build_synthetic_master(tmp_path)
    bundle = build_template_fact_bundle(source_path.read_bytes())
    original_ir = build_deterministic_fallback_ir(bundle)

    def fake_trials(compiled_tpl, src_path, *, layout_refresh_fn=None):
        mode = (compiled_tpl.source_execution.get("chapter_policy") or {}).get("mode")
        if mode == "dynamic_archetype":
            return [_build_scenario_result("dynamic_edit", ["master.code_a", "master.code_b"])]
        # Reduces count 2 -> 1, BUT introduces brand-new regression code_c!
        return [_build_scenario_result("normal", ["master.code_c"])]

    monkeypatch.setattr(tsr, "run_scenario_trials", fake_trials)

    report = tsr.run_template_sandbox_repair(template, source_path, confirmation, semantic_ir=original_ir)
    assert report.repair_status == "unrepaired"
    assert report.rounds_executed == 1
    assert report.rounds[0].status == "reverted"
    assert "introduced_new_codes:master.code_c" in report.rounds[0].revert_reason
    assert report.final_ir.chapter_policy.mode == "dynamic_archetype"


def test_max_rounds_hard_capped_at_two(tmp_path: Path, monkeypatch):
    source_path, template, confirmation = _build_synthetic_master(tmp_path, include_instruction_red=True)
    bundle = build_template_fact_bundle(source_path.read_bytes())
    ir = build_deterministic_fallback_ir(bundle)

    def always_failing(compiled_tpl, src_path, *, layout_refresh_fn=None):
        return [_build_scenario_result("normal", ["master.persisting_1", "master.persisting_2", "master.persisting_3"])]

    monkeypatch.setattr(tsr, "run_scenario_trials", always_failing)
    call_count = {"n": 0}

    def llm_always_valid(messages):
        call_count["n"] += 1
        return json.dumps({
            "ops": [{"op": "record_unsupported_gap", "gap_code": f"custom_gap_{call_count['n']}", "severity": "warning", "summary": "still broken", "remediation": "review manually"}],
            "source": "llm",
            "rationale": "try",
        })

    # Even when caller passes max_rounds=5, report.max_rounds MUST clamp to 2.
    report = tsr.run_template_sandbox_repair(
        template, source_path, confirmation, semantic_ir=ir, max_rounds=5,
        enable_llm_repair=True, llm_chat_fn=llm_always_valid,
    )
    assert report.max_rounds == 2
    assert report.rounds_executed <= 2


def test_ai_off_fallback_runs_with_zero_network(tmp_path: Path, monkeypatch):
    import socket

    def forbid_network(*args, **kwargs):
        raise AssertionError("Outbound network call attempted during AI-off sandbox run")

    monkeypatch.setattr(socket, "create_connection", forbid_network)
    source_path, template, confirmation = _build_synthetic_master(tmp_path)
    report = tsr.run_template_sandbox_repair(template, source_path, confirmation, enable_llm_repair=False)
    assert report.repair_status == "clean_initial"


def test_teacher_confirmation_boundary_for_sample_placeholders(tmp_path: Path):
    source_path, template, confirmation = _build_synthetic_master(tmp_path, include_omml_placeholder=True)
    bundle = build_template_fact_bundle(source_path.read_bytes())
    placeholder_nodes = [n for n in bundle.nodes if n.kind == "placeholder"]
    assert placeholder_nodes

    # Default allow_auto_confirm_sample_placeholders=False MUST NOT auto-confirm.
    default_report = tsr.run_template_sandbox_repair(template, source_path, confirmation)
    assert default_report.requires_teacher_confirmation is True
    assert set(default_report.recommended_sample_placeholder_ids) == {n.node_id for n in placeholder_nodes}
    assert default_report.final_ir.sample_placeholder_removals == []

    # Direct validator also refuses confirm_sample_placeholder when flag is False.
    patch = tsr.IRPatchProposal(
        source="deterministic",
        ops=[tsr.ConfirmSamplePlaceholderOp(op="confirm_sample_placeholder", node_id=placeholder_nodes[0].node_id, reason="auto")],
    )
    val_denied = tsr.validate_ir_patch(patch, bundle, default_report.final_ir, allow_auto_confirm_sample_placeholders=False)
    assert val_denied.accepted_ops == []
    assert val_denied.requires_teacher_confirmation is True
    assert placeholder_nodes[0].node_id in val_denied.recommended_sample_placeholder_ids

    # Explicit allow_auto_confirm_sample_placeholders=True applies confirmation cleanly.
    val_allowed = tsr.validate_ir_patch(patch, bundle, default_report.final_ir, allow_auto_confirm_sample_placeholders=True)
    assert len(val_allowed.accepted_ops) == 1
    assert val_allowed.requires_teacher_confirmation is False


def test_multimodal_visual_assist_hook_bounds_and_no_binary_leaks():
    dummy_docx = b"PK\x03\x04dummy"
    disabled = tsr.extract_page_visual_hints(dummy_docx, enabled=False)
    assert disabled.status == "disabled" and disabled.pages_inspected == 0

    no_renderer = tsr.extract_page_visual_hints(dummy_docx, enabled=True, render_pages_fn=None)
    assert no_renderer.status == "unavailable_no_renderer"

    no_vision = tsr.extract_page_visual_hints(
        dummy_docx, enabled=True, render_pages_fn=lambda b, n: [b"png"], vision_analyze_fn=None,
    )
    assert no_vision.status == "unavailable_no_vision"

    observed_limits: list[int] = []
    raw_png = tsr._make_synthetic_png()
    b64_marker = base64.b64encode(raw_png).decode("ascii")[:32]

    ok = tsr.extract_page_visual_hints(
        dummy_docx,
        enabled=True,
        max_pages=9,  # Must clamp to 3
        render_pages_fn=lambda b, n: (observed_limits.append(n) or [raw_png] * 5)[:n],
        vision_analyze_fn=lambda pages: [{
            "page_index": 1,
            "category": "table_clipping",
            "severity": "warning",
            "summary": "Table right edge approaches page margin.",
        }],
    )
    assert observed_limits == [3]
    assert ok.status == "ok"
    assert ok.pages_inspected == 3
    assert len(ok.hints) == 1
    dumped = json.dumps(ok.model_dump(mode="json"), ensure_ascii=False)
    assert b64_marker not in dumped
    assert "iVBORw0KGgo" not in dumped


def test_extract_capability_gaps_is_strictly_pii_free(tmp_path: Path):
    pii_markers = ["张三测试", "13800138000", "student2027@example.edu", "秘密论文题目XYZ"]
    source_path, template, confirmation = _build_synthetic_master(
        tmp_path,
        filename="张三测试_秘密论文题目XYZ.docx",
        include_omml_placeholder=True,
        include_pii_markers=True,
    )
    bundle = build_template_fact_bundle(source_path.read_bytes())
    ir = build_deterministic_fallback_ir(bundle)
    ir.unsupported_gaps.append(UnsupportedGapIR(
        code="custom_秘密论文题目XYZ",
        title="张三测试",
        description="13800138000 student2027@example.edu",
        blocking=True,
    ))
    conflicts = [
        TeacherConflictIR(
            code="cover_field_missing:张三测试",
            title="秘密论文题目XYZ",
            description="student2027@example.edu 13800138000",
            spec_evidence="张三测试",
            master_evidence="13800138000",
        )
    ]
    admission = {
        "blockers": [{"code": "source_equation_omml", "message": "张三测试 13800138000 student2027@example.edu"}],
        "unverified_findings": [{"code": "cover_table", "message": "秘密论文题目XYZ"}],
    }
    report = tsr.run_template_sandbox_repair(
        template, source_path, confirmation,
        semantic_ir=ir, fact_bundle=bundle,
        admission_report=admission, dual_source_conflicts=conflicts,
    )
    gaps = report.gaps
    assert gaps
    serialized = json.dumps([g.model_dump(mode="json") for g in gaps], ensure_ascii=False)
    for marker in pii_markers:
        assert marker not in serialized
    assert any(g.gap_code == "source_equation_omml" for g in gaps)
    assert any(g.gap_code == "unconfirmed_sample_placeholder" for g in gaps)
    assert any(g.gap_code == "dual_source_conflict" for g in gaps)


def test_shared_fixed_body_failure_does_not_spuriously_downgrade_dynamic_mode(tmp_path: Path):
    source_path, _, _ = _build_synthetic_master(tmp_path)
    bundle = build_template_fact_bundle(source_path.read_bytes())
    ir = build_deterministic_fallback_ir(bundle)
    assert ir.chapter_policy.mode == "dynamic_archetype"

    scenarios = [
        _build_scenario_result("normal", ["master.fixed_body_and_sections"]),
        _build_scenario_result("stress", ["master.fixed_body_and_sections"]),
        _build_scenario_result("dynamic_edit", ["master.fixed_body_and_sections"]),
    ]
    proposal, _, _ = tsr.propose_deterministic_patch(scenarios, bundle, ir)
    assert not any(op.op == "set_chapter_policy_mode" for op in proposal.ops)


def test_fixed_body_offline_notice_stays_strict_when_fixed_text_tampered(tmp_path: Path):
    source_path, template, confirmation = _build_synthetic_master(tmp_path)
    compiled = compile_profile(template, source_path, confirmation, actor="test")
    profile = compiled.source_execution
    tampered_bytes = b"PK\x03\x04not-matching"
    assert tsr._fixed_body_only_pending_toc_refresh(tampered_bytes, source_path.read_bytes(), profile) is False
    # Tampered fixed_body_and_sections stays a hard blocking failure!
    blocking, notices = tsr._classify_report(
        {"checks": [{"rule": "master.fixed_body_and_sections", "status": "fail", "object": "doc"}]},
        output_bytes=tampered_bytes,
        source_bytes=source_path.read_bytes(),
        profile={**profile, "toc_active": True},
        has_layout_runner=False,
        layout_verification="skipped_no_runner",
    )
    assert [f.code for f in blocking] == ["master.fixed_body_and_sections"]
    assert notices == []
