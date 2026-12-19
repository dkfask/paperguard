"""P1-3b: server (LibreOffice/PDF) cover-pagination measurement and
fail-closed cover_evidence verification, independent of the Word-native
cover contract in office_layout.py.

``office_layout._cover_policy`` already requires a toc_active template for
any cover_pagination policy (same constraint as the Word-native contract);
every fixture here is toc_active=True, and a body-only (toc_active=False)
template with a cover policy stays rejected -- see
test_non_toc_layout_receipt.py::test_server_body_only_rejects_cover_policy_on_non_toc_template.

No soffice/Word is invoked. The measurement unit tests build small, real
synthetic PDFs directly with pypdf and call server_layout's new measurement
helpers against them (real text extraction, real image XObjects). The
signed-receipt tests replace server_layout._probe wholesale -- the same
style already used by server_layout_fixture in test_office_layout.py -- so
they focus on the sign/verify/tamper contract, not on re-proving
LibreOffice's own PDF rendering.
"""
from __future__ import annotations

import copy
import hashlib
import io
import json
import zipfile

import pytest
from docx import Document
from docx.enum.style import WD_STYLE_TYPE
from lxml import etree
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject, NumberObject

from app.core.extract.xml_utils import qn
from app.models.project import WritingProject
from app.services import office_layout, server_layout
from app.services.source_template_profile import ProfileError


# --- Synthetic PDF construction (no LibreOffice/soffice required) ---

def _add_page(writer, *, text=None, with_image=False):
    page = writer.add_blank_page(width=612, height=792)
    resources = DictionaryObject()
    content = b""
    if text:
        font = DictionaryObject({
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        })
        resources[NameObject("/Font")] = DictionaryObject({NameObject("/F1"): writer._add_object(font)})
        content += ("BT /F1 12 Tf 72 700 Td (%s) Tj ET" % text).encode("latin-1")
    if with_image:
        image = DecodedStreamObject()
        image.set_data(b"\x00")
        image.update({
            NameObject("/Type"): NameObject("/XObject"),
            NameObject("/Subtype"): NameObject("/Image"),
            NameObject("/Width"): NumberObject(1),
            NameObject("/Height"): NumberObject(1),
            NameObject("/ColorSpace"): NameObject("/DeviceGray"),
            NameObject("/BitsPerComponent"): NumberObject(1),
        })
        resources[NameObject("/XObject")] = DictionaryObject({NameObject("/Im1"): writer._add_object(image)})
        content += b" q 1 0 0 1 0 0 cm /Im1 Do Q"
    stream = DecodedStreamObject()
    stream.set_data(content)
    page[NameObject("/Contents")] = writer._add_object(stream)
    page[NameObject("/Resources")] = resources
    return page


def _build_pdf(pages, boundary_bookmark):
    """``pages``: ordered (text_or_None, has_image) for every page; the last
    entry is the boundary page, named after ``boundary_bookmark``."""
    writer = PdfWriter()
    for text, image in pages:
        _add_page(writer, text=text, with_image=image)
    writer.add_named_destination(boundary_bookmark, len(pages) - 1)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def _archive_parts(parts: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in parts.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def _cover_policy_dict(*, allowed_blank_offsets, require_boundary_new_page=True):
    return {
        "allowed_blank_offsets": allowed_blank_offsets, "require_boundary_new_page": require_boundary_new_page,
        "boundary_key": "ch1", "boundary_bookmark": "PGHchapter1",
        "source": {"kind": "explicit_template_confirmation", "source_sha256": None, "specification_sha256": None},
    }


def _toc_active_profile(*, allowed_blank_offsets, require_boundary_new_page=True):
    return {
        "toc_active": True, "toc_style_ids": ["TOC1"], "toc_style_by_level": {"1": "TOC1"},
        "toc_appearance_by_level": {"1": {"label": {"color": "auto", "underline": "none"},
                                           "leader": {"color": "auto", "underline": "none"},
                                           "page": {"color": "auto", "underline": "none"}}},
        "toc_entries": [{"target_key": "ch1", "target_title": "Chapter 1", "level": 1}],
        "headings": [{"key": "ch1", "title": "Chapter 1", "kind": "heading1", "bookmark_name": "PGHchapter1"}],
        "fields": [], "profile_sha256": "c" * 64,
        "cover_pagination": _cover_policy_dict(allowed_blank_offsets=allowed_blank_offsets,
                                                require_boundary_new_page=require_boundary_new_page),
    }


_COMPLIANT_PAGES = [(None, False), ("Cover Title", False), (None, True), ("Chapter 1", False)]


# === Direct unit tests of the new PDF measurement/validation (real pypdf) ===

def test_measure_server_cover_evidence_compliant(tmp_path):
    profile = _toc_active_profile(allowed_blank_offsets=[3])
    pdf_path = tmp_path / "after.pdf"
    pdf_path.write_bytes(_build_pdf(_COMPLIANT_PAGES, "PGHchapter1"))
    positions = {"PGHchapter1": 4}
    pdf_sha256 = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
    evidence = server_layout._measure_server_cover_evidence(
        pdf_path, profile, positions, 4, pdf_sha256, "s" * 64)
    assert evidence["scope"] == office_layout._SERVER_COVER_SCOPE
    assert evidence["boundary_page"] == 4
    assert evidence["pages"] == [
        {"page": 1, "text_present": False, "has_image": False},
        {"page": 2, "text_present": True, "has_image": False},
        {"page": 3, "text_present": False, "has_image": True},
        {"page": 4, "text_present": True, "has_image": False},
    ]
    result = office_layout.server_cover_pagination_result(office_layout._cover_policy(profile), evidence)
    assert result["ok"] is True
    assert result["unexpected_blank_pages"] == []


def test_measure_server_cover_evidence_rejects_unexpected_blank_page(tmp_path):
    profile = _toc_active_profile(allowed_blank_offsets=[])
    pdf_path = tmp_path / "after.pdf"
    pdf_path.write_bytes(_build_pdf(_COMPLIANT_PAGES, "PGHchapter1"))
    positions = {"PGHchapter1": 4}
    pdf_sha256 = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
    with pytest.raises(ProfileError, match="封面分页不符合已确认的模板规则"):
        server_layout._measure_server_cover_evidence(pdf_path, profile, positions, 4, pdf_sha256, "s" * 64)


def test_measure_server_cover_evidence_rejects_missing_boundary_bookmark(tmp_path):
    profile = _toc_active_profile(allowed_blank_offsets=[3])
    pdf_path = tmp_path / "after.pdf"
    pdf_path.write_bytes(_build_pdf(_COMPLIANT_PAGES, "PGHchapter1"))
    pdf_sha256 = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
    with pytest.raises(ProfileError, match="服务器封面边界书签缺失"):
        server_layout._measure_server_cover_evidence(pdf_path, profile, {}, 4, pdf_sha256, "s" * 64)


def test_validated_server_cover_evidence_rejects_tampered_pdf_hash():
    profile = _toc_active_profile(allowed_blank_offsets=[3])
    policy = office_layout._cover_policy(profile)
    evidence = {"scope": office_layout._SERVER_COVER_SCOPE, "source_sha256": "s" * 64, "pdf_sha256": "a" * 64,
                "page_count": 4, "boundary_bookmark": "PGHchapter1", "boundary_page": 4,
                "pages": [{"page": n, "text_present": False, "has_image": False} for n in range(1, 5)]}
    pdf = {"pdf_sha256": "b" * 64, "page_count": 4,
           "extra_bookmarks": [{"bookmark": "PGHchapter1", "physical_page": 4}]}
    with pytest.raises(ProfileError, match="服务器封面分页证据缺失、过期或环境不匹配"):
        office_layout._validated_server_cover_evidence(evidence, policy, pdf, "s" * 64)


def test_validated_server_cover_evidence_requires_absence_without_policy():
    with pytest.raises(ProfileError, match="服务器封面分页证据包含未请求的规则"):
        office_layout._validated_server_cover_evidence({"scope": "x"}, None, {}, "s" * 64)
    office_layout._validated_server_cover_evidence(None, None, {}, "s" * 64)


# === Signed-receipt wiring: sign, verify, tamper/strip, fail-closed ===

def _toc_docx(tmp_path, *, cached_page="4"):
    doc = Document()
    doc.styles.add_style("TOC 1", WD_STYLE_TYPE.PARAGRAPH)
    row = doc.add_paragraph(style="TOC 1")
    row.add_run("Chapter 1")
    number = row.add_run()
    number.add_tab()
    number.add_text(cached_page)
    number.bold = True
    heading = doc.add_heading("Chapter 1", 1)
    bookmark = etree.Element(qn("w:bookmarkStart"))
    bookmark.set(qn("w:id"), "1")
    bookmark.set(qn("w:name"), "PGHchapter1")
    heading._p.insert(1, bookmark)
    end = etree.SubElement(heading._p, qn("w:bookmarkEnd"))
    end.set(qn("w:id"), "1")
    doc.add_paragraph("Body text.")
    path = tmp_path / "toc_cover.docx"
    doc.save(path)
    return path


@pytest.fixture
def toc_cover_fixture(tmp_path, monkeypatch):
    import shutil

    path = _toc_docx(tmp_path)
    profile = _toc_active_profile(allowed_blank_offsets=[3])
    project = WritingProject(id="cover-toc", template_id="test-master")
    monkeypatch.setenv("PAPERGUARD_SERVER_LAYOUT", "1")

    def roundtrip(source, directory, *, named_destinations=False):
        assert named_destinations is True
        directory.mkdir()
        shutil.copyfile(source, directory / "updated.docx")
        (directory / "before.pdf").write_bytes(b"fixture")
        (directory / "after.pdf").write_bytes(b"fixture")

    monkeypatch.setattr(office_layout, "_office_roundtrip", roundtrip)
    monkeypatch.setattr(office_layout, "_pdf_state", lambda _: {"page_count": 4, "destinations": [], "fonts": []})
    cover_pages = [
        {"page": 1, "text_present": False, "has_image": False},
        {"page": 2, "text_present": True, "has_image": False},
        {"page": 3, "text_present": False, "has_image": True},
        {"page": 4, "text_present": True, "has_image": False},
    ]
    base_result = {"page_count": 4, "extra_bookmarks": [{"bookmark": "PGHchapter1", "physical_page": 4}],
                   "table_rows": {"tables": []}, "fonts": [], "pdf_sha256": "a" * 64}

    def fake_probe(parts, *_args, **_kw):
        result = copy.deepcopy(base_result)
        result["cover_evidence"] = {
            "scope": office_layout._SERVER_COVER_SCOPE,
            "source_sha256": hashlib.sha256(parts["word/document.xml"]).hexdigest(),
            "pdf_sha256": result["pdf_sha256"], "page_count": result["page_count"],
            "boundary_bookmark": "PGHchapter1", "boundary_page": 4, "pages": copy.deepcopy(cover_pages),
        }
        return result

    monkeypatch.setattr(server_layout, "_probe", fake_probe)
    return path, profile, project


def test_toc_cover_receipt_signs_and_verifies(toc_cover_fixture):
    path, profile, project = toc_cover_fixture
    office_layout.refresh_master_layout(path, project, profile)
    receipt = office_layout.verify_layout_receipt(path.read_bytes(), project, profile)
    assert receipt["version"] == office_layout.SERVER_TOC_VERSION
    evidence = receipt["cover_evidence"]
    assert evidence["scope"] == office_layout._SERVER_COVER_SCOPE
    assert evidence["boundary_page"] == 4
    result = office_layout.cover_pagination_result(profile, receipt)
    assert result["ok"] is True


@pytest.mark.parametrize("damage", ["boundary_page", "missing", "page_shape"])
def test_toc_cover_receipt_rejects_tampered_or_stripped_evidence(toc_cover_fixture, damage):
    path, profile, project = toc_cover_fixture
    office_layout.refresh_master_layout(path, project, profile)
    with zipfile.ZipFile(path) as archive:
        parts = {name: archive.read(name) for name in archive.namelist()}
    receipt = json.loads(parts[office_layout.RECEIPT_PART])
    receipt.pop("signature")
    if damage == "boundary_page":
        receipt["cover_evidence"]["boundary_page"] = 2
    elif damage == "missing":
        receipt["cover_evidence"] = None
    else:
        receipt["cover_evidence"]["pages"][0]["text_present"] = "yes"
    receipt["signature"] = office_layout._mac(receipt, office_layout.SERVER_TOC_VERSION)
    parts[office_layout.RECEIPT_PART] = json.dumps(receipt).encode()
    with pytest.raises(ProfileError):
        office_layout.verify_layout_receipt(_archive_parts(parts), project, profile)


def test_toc_cover_receipt_rejects_stale_signature_after_strip(toc_cover_fixture):
    path, profile, project = toc_cover_fixture
    office_layout.refresh_master_layout(path, project, profile)
    with zipfile.ZipFile(path) as archive:
        parts = {name: archive.read(name) for name in archive.namelist()}
    receipt = json.loads(parts[office_layout.RECEIPT_PART])
    del receipt["cover_evidence"]
    parts[office_layout.RECEIPT_PART] = json.dumps(receipt).encode()
    with pytest.raises(ProfileError):
        office_layout.verify_layout_receipt(_archive_parts(parts), project, profile)


def test_toc_cover_noncompliant_measurement_fails_closed_before_signing(toc_cover_fixture):
    # _probe is replaced wholesale by this fixture, so the write-time check
    # inside _measure_server_cover_evidence never runs here (it is covered,
    # against a real PDF, by test_measure_server_cover_evidence_rejects_
    # unexpected_blank_page above); refresh_server_layout's own internal
    # verify_server_receipt call is the defense-in-depth layer that must
    # still refuse to publish this non-compliant evidence.
    path, profile, project = toc_cover_fixture
    profile["cover_pagination"]["allowed_blank_offsets"] = []
    original = path.read_bytes()
    with pytest.raises(ProfileError, match="服务器封面分页证据表明排版不符合已确认的模板规则"):
        office_layout.refresh_master_layout(path, project, profile)
    assert path.read_bytes() == original


def test_cover_pagination_check_clears_office_review_required():
    from app.services.master_docx_check import _apply_master_layout_review_policy
    from app.services.output_acceptance import apply_1101_acceptance_contract

    receipt = {"version": office_layout.SERVER_TOC_VERSION, "pagination_source": "libreoffice_server",
               "state_stable": True, "toc_active": True}
    checks = [{"rule": "master.layout_receipt", "status": "pass"},
              {"rule": "master.cover_pagination", "status": "pass"}]
    report = {"checks": checks, "check_count": 2, "passed_count": 2, "status": "pass", "unsupported": [],
              "source_profile_sha256": "a" * 64, "output_sha256": "b" * 64}
    apply_1101_acceptance_contract(report)
    _apply_master_layout_review_policy(report, receipt)
    assert report["office_review_required"] is False
