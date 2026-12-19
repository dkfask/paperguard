"""Phase P1-3a: flexible page-number footer policies + generic template
acceptance contract."""
import hashlib
import zipfile

import pytest
from docx import Document
from docx.enum.section import WD_SECTION_START
from docx.oxml import OxmlElement

from app.core.extract.specification import extract_writing_specification
from app.core.extract.xml_utils import qn
from app.models.template import PaperTemplate
from app.services.import_template import extract_section_tree, import_template_styles
from app.services.output_acceptance import (
    TEMPLATE_ACCEPTANCE_VERSION,
    apply_1101_acceptance_contract,
    apply_acceptance_contract,
    apply_template_acceptance_contract,
)
from app.services.source_template_profile import ConfirmWritingProfile, ProfileError, compile_profile


def _field(kind):
    return ("field", kind)


def _write_footer_text(footer, parts):
    paragraph = footer.paragraphs[0]
    for run in list(paragraph.runs):
        run._r.getparent().remove(run._r)
    for part in parts:
        if isinstance(part, tuple):
            field = OxmlElement("w:fldSimple")
            field.set(qn("w:instr"), " " + part[1] + " ")
            run = OxmlElement("w:r")
            text = OxmlElement("w:t")
            text.text = "1"
            run.append(text)
            field.append(run)
            paragraph._p.append(field)
        else:
            paragraph.add_run(part)


def _write_table_footer(footer):
    footer._element.remove(footer.paragraphs[0]._p)
    tbl = OxmlElement("w:tbl")
    tbl.append(OxmlElement("w:tblPr"))
    tbl.append(OxmlElement("w:tblGrid"))
    tr = OxmlElement("w:tr")
    tc = OxmlElement("w:tc")
    tc.append(OxmlElement("w:tcPr"))
    p = OxmlElement("w:p")
    field = OxmlElement("w:fldSimple")
    field.set(qn("w:instr"), " PAGE ")
    run = OxmlElement("w:r")
    text = OxmlElement("w:t")
    text.text = "1"
    run.append(text)
    field.append(run)
    p.append(field)
    tc.append(p)
    tr.append(tc)
    tbl.append(tr)
    footer._element.append(tbl)


def _minimal_page_master(tmp_path, name, *, title_pg=False, odd_even=False,
                          default_footer=None, even_footer=None, post_process=None):
    doc = Document()
    doc.add_paragraph("论文封面")
    doc.add_section(WD_SECTION_START.NEW_PAGE)
    body_section = doc.sections[1]
    if title_pg:
        body_section.different_first_page_header_footer = True
    body_section.footer.is_linked_to_previous = False
    if default_footer is not None:
        _write_footer_text(body_section.footer, default_footer)
    if odd_even:
        doc.settings.odd_and_even_pages_header_footer = True
        if even_footer is not None:
            body_section.even_page_footer.is_linked_to_previous = False
            _write_footer_text(body_section.even_page_footer, even_footer)
    doc.add_heading("第1章 绪论", 1)
    doc.add_paragraph("具有足够长度的正文示例，用于建立此模板正文格式。" * 4)
    if post_process is not None:
        post_process(doc)
    source = tmp_path / (name + ".docx")
    doc.save(source)
    spec = extract_writing_specification(source)
    template = PaperTemplate(id=name, name="页码模板", source_docx=source.name,
        sections=extract_section_tree(source), styles=import_template_styles(source)["styles"])
    request = ConfirmWritingProfile(expected_specification_sha256=spec.specification_sha256,
        accept_recommended=True, remove_template_instructions=True, accept_new_object_defaults=True,
        body_page_number={"font": "Times New Roman", "size_pt": 9})
    return source, template, request


@pytest.mark.parametrize("parts,expected_format", [
    ([_field("PAGE")], "page_only"),
    (["第 ", _field("PAGE"), " 页 共 ", _field("NUMPAGES"), " 页"], "page_of_total"),
    (["第 ", _field("PAGE"), " 页 / 共 ", _field("NUMPAGES"), " 页"], "page_of_total"),
    (["- ", _field("PAGE"), " -"], "decorated_page"),
    ([_field("PAGE"), " / ", _field("NUMPAGES")], "page_of_total"),
    (["Page ", _field("PAGE")], "decorated_page"),
    (["Page ", _field("PAGE"), " of ", _field("NUMPAGES")], "page_of_total"),
])
def test_common_decorated_footer_formats_compile_cleanly(tmp_path, parts, expected_format):
    source, template, request = _minimal_page_master(
        tmp_path, "decorated-" + expected_format + str(len(parts)), default_footer=parts)
    published = compile_profile(template, source, request, actor="teacher-test")
    policy = published.source_execution["body_page_number_policy"]
    assert policy["footer_format"] == expected_format


def test_single_row_table_footer_compiles_cleanly(tmp_path):
    # A table footer needs structural surgery, not the literal-text/field
    # helper used for ordinary paragraph footers, so it is applied before
    # the fixture is saved (and its specification hash computed) rather
    # than by reopening and resaving afterwards.
    def post_process(doc):
        _write_table_footer(doc.sections[1].footer)

    source, template, request = _minimal_page_master(
        tmp_path, "table-footer", post_process=post_process)
    published = compile_profile(template, source, request, actor="teacher-test")
    policy = published.source_execution["body_page_number_policy"]
    assert policy["footer_format"] == "table_page"


def test_title_pg_and_even_odd_headers_compile_cleanly(tmp_path):
    source, template, request = _minimal_page_master(
        tmp_path, "titlepg-evenodd", title_pg=True, odd_even=True,
        default_footer=[_field("PAGE")], even_footer=[_field("PAGE")])
    published = compile_profile(template, source, request, actor="teacher-test")
    policy = published.source_execution["body_page_number_policy"]
    assert policy["footer_format"] == "page_only"
    assert policy["even_footer_format"] == "page_only"


def test_arbitrary_prose_footer_without_page_field_fails_closed(tmp_path):
    source, template, request = _minimal_page_master(
        tmp_path, "prose-footer", default_footer=["任意页脚说明文字"])
    with pytest.raises(ProfileError, match="页脚含其他内容"):
        compile_profile(template, source, request, actor="teacher-test")


def test_even_odd_headers_missing_even_page_number_fails_closed(tmp_path):
    source, template, request = _minimal_page_master(
        tmp_path, "evenodd-missing-even", odd_even=True, default_footer=[_field("PAGE")])
    with pytest.raises(ProfileError, match="偶数页页码"):
        compile_profile(template, source, request, actor="teacher-test")


def _generic_report(statuses, rules=None):
    rules = rules or ["master.table_borders"] * len(statuses)
    checks = [
        {"rule": rule, "object": f"obj:{i}", "status": status}
        for i, (rule, status) in enumerate(zip(rules, statuses))
    ]
    return {
        "checks": checks,
        "check_count": len(checks),
        "passed_count": statuses.count("pass"),
        "unsupported": [],
    }


def test_template_acceptance_contract_passes_when_all_checks_pass():
    report = _generic_report(["pass"] * 6, rules=[
        "master.table_borders", "master.sample_placeholders_stripped",
        "master.semantic_cover_slot_filled", "master.semantic_instructions_stripped",
        "master.layout_receipt", "master.caption_numbering",
    ])
    result = apply_template_acceptance_contract(report, profile={
        "template_kind": "generic", "toc_mode": "body_only", "chapter_policy_mode": "dynamic_archetype",
    })
    assert result["acceptance_contract"] == TEMPLATE_ACCEPTANCE_VERSION
    assert result["status"] == "pass" == result["acceptance_status"]
    assert result["passed_count"] == 6
    assert result["failed_count"] == 0
    assert result["unverifiable_count"] == 0
    assert result["template_kind"] == "generic"
    assert result["toc_mode"] == "body_only"
    assert result["chapter_policy_mode"] == "dynamic_archetype"
    assert result["hard_blockers"] == []


@pytest.mark.parametrize("rule", [
    "master.table_borders", "master.semantic_instructions_stripped", "master.layout_receipt",
])
def test_template_acceptance_contract_fails_closed_on_any_failed_check(rule):
    statuses = ["pass"] * 5 + ["fail"]
    rules = ["master.table_borders"] * 5 + [rule]
    report = _generic_report(statuses, rules=rules)
    report["passed_count"] = 5
    result = apply_template_acceptance_contract(report)
    assert result["status"] == "fail"
    assert result["failed_count"] == 1
    assert any(item.endswith(":fail") for item in result["hard_blockers"])


def test_template_acceptance_contract_marks_unverifiable_without_any_failure():
    report = _generic_report(["pass"] * 5 + ["unverifiable"])
    report["passed_count"] = 5
    result = apply_template_acceptance_contract(report)
    assert result["status"] == "unverifiable"
    assert result["unverifiable_count"] == 1
    assert result["failed_count"] == 0


def test_apply_acceptance_contract_dispatches_by_template_kind():
    report_1101 = _generic_report(["pass"] * 100)
    report_1101["source_profile_sha256"] = "a" * 64
    report_1101["output_sha256"] = "b" * 64
    dispatched = apply_acceptance_contract(report_1101)
    assert dispatched["acceptance_contract"] == "1101-output-acceptance/6"

    generic_report = _generic_report(["pass"] * 3)
    dispatched_generic = apply_acceptance_contract(generic_report, profile={"template_kind": "generic"})
    assert dispatched_generic["acceptance_contract"] == TEMPLATE_ACCEPTANCE_VERSION


def test_1101_contract_unchanged_by_template_contract_addition():
    report = _generic_report(["pass"] * 100)
    report["source_profile_sha256"] = "a" * 64
    report["output_sha256"] = "b" * 64
    result = apply_1101_acceptance_contract(report)
    assert result["acceptance_status"] == "pass"
    assert result["acceptance_contract"] == "1101-output-acceptance/6"
