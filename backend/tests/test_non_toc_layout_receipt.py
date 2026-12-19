"""P0-1b: non-TOC (toc_active=False) signed body-only layout receipts.

These cover the 409 OUTPUT_CHECK_AUTOMATION_REQUIRED deadlock for master
templates with no mapped table of contents: under PAPERGUARD_SERVER_LAYOUT or
PAPERGUARD_NATIVE_WORD_TOC the render path must embed a signed body-only
receipt (SERVER_BODY_ONLY_VERSION / NATIVE_BODY_ONLY_VERSION) that clears
office_review_required, while staying fail-closed against tampering and
against reuse on a toc_active=True template. The default (env-unset) non-TOC
path is intentionally left unchanged and is covered by
test_source_template_profile.py::test_normal_and_long_content_keep_master_and_have_bound_reports.
"""
from __future__ import annotations

import copy
import hashlib
import json
import platform
import shutil
import zipfile

import pytest
from docx import Document
from lxml import etree

from app.core.extract.xml_utils import NS, qn
from app.models.project import WritingProject
from app.services import office_layout
from app.services.source_template_profile import ProfileError


def _archive_parts(parts: dict[str, bytes]) -> bytes:
    import io
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in parts.items():
            archive.writestr(name, data)
    return buffer.getvalue()


@pytest.fixture
def non_toc_package(tmp_path):
    """A master with a heading and body text but no table of contents."""
    doc = Document()
    heading = doc.add_heading("第1章 绪论", 1)
    bookmark = etree.Element(qn("w:bookmarkStart"))
    bookmark.set(qn("w:id"), "1")
    bookmark.set(qn("w:name"), "PGHchapter1")
    heading._p.insert(1, bookmark)
    end = etree.SubElement(heading._p, qn("w:bookmarkEnd"))
    end.set(qn("w:id"), "1")
    doc.add_paragraph("学生正文，母版未启用目录。")
    path = tmp_path / "body.docx"
    doc.save(path)
    with zipfile.ZipFile(path) as archive:
        parts = {name: archive.read(name) for name in archive.namelist()}
    profile = {
        "toc_active": False, "toc_entries": [], "toc_style_ids": [],
        "headings": [{"key": "ch1", "title": "第1章 绪论", "kind": "heading1", "bookmark_name": "PGHchapter1"}],
        "fields": [], "profile_sha256": "b" * 64,
    }
    project = WritingProject(id="non-toc", template_id="test-master")
    return path, parts, profile, project


@pytest.fixture(autouse=True)
def simulated_word_pagination(monkeypatch):
    """Offline tests simulate Word; real Word is checked separately."""
    from app.services.word_native_layout import _WORD_SCRIPT, _directory_references, _page_value, WordNativeLayoutError

    def measure(path, deadline, extra_bookmarks=None):
        rows = []
        try:
            references = _directory_references(path.read_bytes())
        except WordNativeLayoutError:
            references = []
        for name, cached in references:
            logical = _page_value(cached)
            rows.append({"bookmark": name, "cached_page": cached, "physical_page": logical,
                         "logical_page": logical, "matches": True})
        positions = {row["bookmark"]: row for row in rows}
        extra = [{"bookmark": name,
                  "physical_page": positions.get(name, {}).get("physical_page", 1),
                  "logical_page": positions.get(name, {}).get("logical_page", 1)}
                 for name in (extra_bookmarks or [])]
        return {"source_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "word_version": "16.113.3", "macos_version": platform.mac_ver()[0],
                "machine": platform.machine(), "probe_sha256": hashlib.sha256(_WORD_SCRIPT.encode()).hexdigest(),
                "page_count": max([1] + [row["physical_page"] for row in rows]),
                "pagination_stable": True, "toc_matches": True, "toc": rows,
                "extra_bookmarks": extra}

    monkeypatch.setattr(office_layout, "_measure_native_layout", measure)


@pytest.fixture
def native_body_only_fixture(non_toc_package, monkeypatch):
    from app.services import word_optional_pdf

    path, parts, profile, project = non_toc_package
    monkeypatch.setenv("PAPERGUARD_NATIVE_WORD_TOC", "true")
    monkeypatch.setattr(office_layout, "_office_roundtrip",
                        lambda *_a, **_kw: pytest.fail("non-TOC native path must not invoke LibreOffice"))

    def inventory(data, _directory, _deadline):
        return {
            "source_sha256": hashlib.sha256(data).hexdigest(),
            "script_sha256": hashlib.sha256(word_optional_pdf._SCRIPT.encode()).hexdigest(),
            "observations": [
                {"pdf_sha256": str(index) * 64, "page_count": 1,
                 "word_version": "16.113.3", "fonts": ["/ABCDEF+SimSun"]}
                for index in (1, 2)
            ],
        }

    monkeypatch.setattr(office_layout, "_native_word_font_inventory", inventory)
    return path, profile, project


@pytest.fixture
def server_body_only_fixture(non_toc_package, monkeypatch):
    from app.services import server_layout

    path, parts, profile, project = non_toc_package
    monkeypatch.setenv("PAPERGUARD_SERVER_LAYOUT", "1")

    def roundtrip(source, directory, *, named_destinations=False):
        assert named_destinations is True
        directory.mkdir()
        shutil.copyfile(source, directory / "updated.docx")
        (directory / "before.pdf").write_bytes(b"fixture")
        (directory / "after.pdf").write_bytes(b"fixture")

    monkeypatch.setattr(office_layout, "_office_roundtrip", roundtrip)
    monkeypatch.setattr(office_layout, "_pdf_state",
                        lambda _: {"page_count": 1, "destinations": [], "fonts": []})
    result = {"page_count": 1, "extra_bookmarks": [{"bookmark": "PGHchapter1", "physical_page": 1}],
              "table_rows": {"tables": []}, "fonts": [], "pdf_sha256": "a" * 64}
    monkeypatch.setattr(server_layout, "_probe", lambda *_args, **_kw: copy.deepcopy(result))
    return path, profile, project, result


def _complete_body_only_review_case(version, pagination_source):
    from app.services.output_acceptance import apply_1101_acceptance_contract

    receipt = {"version": version, "pagination_source": pagination_source,
               "state_stable": True, "toc_active": False}
    checks = [{"rule": "master.layout_receipt", "status": "pass"},
              {"rule": "master.heading_pagination", "status": "pass"}]
    report = {"checks": checks, "check_count": 2, "passed_count": 2,
              "status": "pass", "unsupported": [],
              "source_profile_sha256": "a" * 64, "output_sha256": "b" * 64}
    apply_1101_acceptance_contract(report)
    return report, receipt


# --- Positive: receipts are embedded, verify, and resolve the 409 deadlock ---

def test_native_body_only_layout_embeds_and_verifies_receipt_without_libreoffice(native_body_only_fixture):
    path, profile, project = native_body_only_fixture
    office_layout.refresh_master_layout(path, project, profile)
    data = path.read_bytes()
    receipt = office_layout.verify_layout_receipt(data, project, profile)
    assert receipt["version"] == office_layout.NATIVE_BODY_ONLY_VERSION
    assert receipt["toc_active"] is False
    assert receipt["toc"] == []
    assert receipt["pagination_source"] == "word_native"
    assert "toc_preparation_source" not in receipt


def test_server_body_only_layout_embeds_and_verifies_receipt(server_body_only_fixture):
    path, profile, project, _ = server_body_only_fixture
    office_layout.refresh_master_layout(path, project, profile)
    data = path.read_bytes()
    receipt = office_layout.verify_layout_receipt(data, project, profile)
    assert receipt["version"] == office_layout.SERVER_BODY_ONLY_VERSION
    assert receipt["toc_active"] is False
    assert receipt["toc"] == []
    assert receipt["pagination_source"] == "libreoffice_server"


@pytest.mark.parametrize(("version", "pagination_source"), [
    ("native", "word_native"),
    ("server", "libreoffice_server"),
])
def test_body_only_receipt_clears_office_review_required(version, pagination_source):
    from app.services.master_docx_check import _apply_master_layout_review_policy

    actual_version = (office_layout.NATIVE_BODY_ONLY_VERSION if version == "native"
                      else office_layout.SERVER_BODY_ONLY_VERSION)
    report, receipt = _complete_body_only_review_case(actual_version, pagination_source)
    _apply_master_layout_review_policy(report, receipt)
    assert report["office_review_required"] is False
    assert report["manual_checks"] == []


# --- Fail-closed negatives ---

def test_missing_receipt_on_non_toc_export_keeps_review_required():
    from app.services.master_docx_check import _apply_master_layout_review_policy
    from app.services.output_acceptance import apply_1101_acceptance_contract

    checks = [{"rule": "master.layout_receipt", "status": "pass"}]
    report = {"checks": checks, "check_count": 1, "passed_count": 1,
              "status": "pass", "unsupported": [],
              "source_profile_sha256": "a" * 64, "output_sha256": "b" * 64}
    apply_1101_acceptance_contract(report)
    _apply_master_layout_review_policy(report, None)
    assert report["office_review_required"] is True


def test_native_body_only_receipt_tampered_signature_is_rejected(native_body_only_fixture):
    path, profile, project = native_body_only_fixture
    office_layout.refresh_master_layout(path, project, profile)
    with zipfile.ZipFile(path) as archive:
        parts = {name: archive.read(name) for name in archive.namelist()}
    receipt = json.loads(parts[office_layout.RECEIPT_PART])
    receipt["signature"] = "0" * 64
    parts[office_layout.RECEIPT_PART] = json.dumps(receipt).encode()
    with pytest.raises(ProfileError):
        office_layout.verify_layout_receipt(_archive_parts(parts), project, profile)


def test_native_body_only_receipt_tampered_document_is_rejected(native_body_only_fixture):
    path, profile, project = native_body_only_fixture
    office_layout.refresh_master_layout(path, project, profile)
    with zipfile.ZipFile(path) as archive:
        parts = {name: archive.read(name) for name in archive.namelist()}
    root = etree.fromstring(parts["word/document.xml"])
    for paragraph in root.iter(qn("w:t")):
        paragraph.text = (paragraph.text or "") + "（篡改）"
        break
    parts["word/document.xml"] = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
    with pytest.raises(ProfileError):
        office_layout.verify_layout_receipt(_archive_parts(parts), project, profile)


def test_native_body_only_receipt_rejected_for_toc_active_template(native_body_only_fixture):
    path, profile, project = native_body_only_fixture
    office_layout.refresh_master_layout(path, project, profile)
    data = path.read_bytes()
    toc_active_profile = {**profile, "toc_active": True, "toc_entries": [],
                          "toc_style_ids": ["TOC1"], "toc_style_by_level": {"1": "TOC1"}}
    with pytest.raises(ProfileError):
        office_layout.verify_layout_receipt(data, project, toc_active_profile)


def test_server_body_only_receipt_rejected_for_toc_active_template(server_body_only_fixture):
    path, profile, project, _ = server_body_only_fixture
    office_layout.refresh_master_layout(path, project, profile)
    data = path.read_bytes()
    toc_active_profile = {**profile, "toc_active": True, "toc_entries": [],
                          "toc_style_ids": ["TOC1"], "toc_style_by_level": {"1": "TOC1"}}
    with pytest.raises(ProfileError):
        office_layout.verify_layout_receipt(data, project, toc_active_profile)


def test_server_body_only_rejects_cover_policy_on_non_toc_template(non_toc_package, monkeypatch):
    """P1-3b: server-side cover_pagination measurement/verification (see
    test_server_cover_pagination.py for the full compliant/non-compliant/
    tampered matrix) requires a toc_active template, same as the existing
    Word-native cover contract in office_layout._cover_policy -- a body-only
    (toc_active=False) template configuring cover_pagination is still
    rejected fail-closed, just from the shared policy validation rather
    than from an unconditional server-side refusal."""
    import io

    from pypdf import PdfWriter

    from app.services import office_layout, server_layout

    path, parts, profile, project = non_toc_package
    monkeypatch.setenv("PAPERGUARD_SERVER_LAYOUT", "1")

    # A real (if minimal) one-page PDF naming the heading bookmark, so the
    # probe's own pagination-stability checks converge before cover_policy's
    # toc_active requirement is reached.
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    writer.add_named_destination("PGHchapter1", 0)
    buffer = io.BytesIO()
    writer.write(buffer)
    pdf_bytes = buffer.getvalue()

    def roundtrip(source, directory, *, named_destinations=False):
        assert named_destinations is True
        directory.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, directory / "updated.docx")
        (directory / "before.pdf").write_bytes(pdf_bytes)
        (directory / "after.pdf").write_bytes(pdf_bytes)

    monkeypatch.setattr(office_layout, "_office_roundtrip", roundtrip)
    profile = {**profile, "cover_pagination": {"allowed_blank_offsets": [], "require_boundary_new_page": True,
                                               "boundary_key": "ch1", "boundary_bookmark": "PGHchapter1",
                                               "source": {"kind": "explicit_template_confirmation",
                                                          "source_sha256": profile.get("source_sha256"),
                                                          "specification_sha256": profile.get("specification_sha256")}}}
    with pytest.raises(ProfileError, match="封面分页规则与已确认模板不一致"):
        server_layout.refresh_server_layout(path, project, profile)


def test_native_body_only_rejects_unexpected_toc_rows(non_toc_package, monkeypatch):
    path, parts, profile, project = non_toc_package
    monkeypatch.setenv("PAPERGUARD_NATIVE_WORD_TOC", "true")
    monkeypatch.setattr(office_layout, "_office_roundtrip",
                        lambda *_a, **_kw: pytest.fail("non-TOC native path must not invoke LibreOffice"))

    def measure_with_stray_toc(candidate_path, deadline, extra_bookmarks=None):
        return {"source_sha256": hashlib.sha256(candidate_path.read_bytes()).hexdigest(),
                "word_version": "16.113.3", "macos_version": platform.mac_ver()[0],
                "machine": platform.machine(), "probe_sha256": "x" * 64,
                "page_count": 1, "pagination_stable": True, "toc_matches": True,
                "toc": [{"bookmark": "stray", "cached_page": "1"}],
                "extra_bookmarks": [{"bookmark": name, "physical_page": 1, "logical_page": 1}
                                    for name in (extra_bookmarks or [])]}

    monkeypatch.setattr(office_layout, "_measure_native_layout", measure_with_stray_toc)
    with pytest.raises(ProfileError):
        office_layout.refresh_master_layout(path, project, profile)
