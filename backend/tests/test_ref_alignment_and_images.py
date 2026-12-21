"""Regression tests for reference paragraph boundaries, hanging indent fidelity,
CT_PPrBase element ordering, WebP upload rejection, and image aspect-ratio locking.
"""
from __future__ import annotations

import io
import struct
import zipfile
from unittest.mock import patch

import pytest
from docx import Document
from docx.shared import Pt
from fastapi import HTTPException
from fastapi.testclient import TestClient
from lxml import etree
from PIL import Image

from app.core.extract.specification import extract_writing_specification
from app.core.extract.xml_utils import NS, qn
from app.main import app
from app.models.project import ImageBlock, ParagraphBlock, ProjectSection, WritingProject
from app.models.template import MetaField, PaperTemplate
from app.services.document_assets import document_upload_dir
from app.services.import_template import extract_section_tree, import_template_styles
from app.services.master_docx_check import inspect_master_output
from app.services.master_docx_renderer import (
    _PPR_RANK,
    apply_properties,
    fit_image_dimensions_cm,
    render_master_docx,
    text_paragraph,
)
from app.services.references import has_multi_entry_reference_break, split_multi_entry_reference_text
from app.services.source_template_profile import ConfirmWritingProfile, ProfileError, compile_profile, flatten
from tests.test_source_template_profile import inspect, master, rendered, rewrite


def _make_webp_vp8x(width: int = 320, height: int = 200) -> bytes:
    w = (width - 1).to_bytes(3, "little")
    h = (height - 1).to_bytes(3, "little")
    vp8x = b"VP8X" + struct.pack("<I", 10) + b"\x00\x00\x00\x00" + w + h
    return b"RIFF" + struct.pack("<I", 4 + len(vp8x)) + b"WEBP" + vp8x


def _build_ref_template(master, *, hanging_twips: str = "480", hanging_chars: str | None = None, font_pt: float = 12.0):
    source, _, _, _ = master
    doc = Document(source)
    doc.add_heading("参考文献", 1)
    p = doc.add_paragraph("[1] 示例文献标题，足够长以触发 Word 悬挂缩进折行对齐检查。" * 3)
    p.runs[0].font.size = Pt(font_pt)
    ppr = p._p.get_or_add_pPr()
    ppr.get_or_add_jc().set(qn("w:val"), "left")
    ind = ppr.get_or_add_ind()
    ind.set(qn("w:left"), hanging_twips)
    if hanging_chars is not None:
        ind.set(qn("w:hangingChars"), hanging_chars)
    else:
        ind.set(qn("w:hanging"), hanging_twips)
    doc.save(source)
    spec = extract_writing_specification(source)
    draft = PaperTemplate(
        id="ref-align-master",
        name="参考文献对齐测试",
        source_docx=source.name,
        sections=extract_section_tree(source),
        styles=import_template_styles(source)["styles"],
        meta_fields=[
            MetaField(key="title", label="题目"),
            MetaField(key="author", label="姓名"),
            MetaField(key="student_id", label="学号"),
        ],
    )
    compiled = compile_profile(
        draft,
        source,
        ConfirmWritingProfile(
            expected_specification_sha256=spec.specification_sha256,
            accept_recommended=True,
            remove_template_instructions=True,
            accept_new_object_defaults=True,
        ),
        actor="teacher-test",
    )
    return source, compiled


def _build_project(template, ref_paragraphs: list[ParagraphBlock], *, project_id: str = "ref-align-proj") -> WritingProject:
    sections = []
    for node in flatten(template.sections):
        if node.type.value in {"cover", "toc"}:
            continue
        paras = (
            ref_paragraphs
            if node.type.value == "references"
            else [ParagraphBlock(id=f"{node.key}-p1", text=f"{node.title} 测试正文。")]
        )
        sections.append(ProjectSection(key=node.key, type=node.type, title=node.title, paragraphs=paras))
    return WritingProject(
        id=project_id,
        template_id=template.id,
        meta={"title": "题目", "author": "学生", "student_id": "20270001"},
        sections=sections,
    )


def test_ppr_child_order_and_hanging_chars_physical_fallback():
    paragraph = text_paragraph(
        "[1] Author. Title[J]. Journal, 2025.",
        {
            "paragraph.align": "left",
            "paragraph.widow_control": False,
            "paragraph.spacing.before": {"value": 0, "unit": "pt"},
            "paragraph.spacing.after": {"value": 0, "unit": "pt"},
            "paragraph.spacing.line": {"value": 1.5, "unit": "multiple", "kind": "auto"},
            "paragraph.indent.hanging": {"value": 2, "unit": "character"},
            "paragraph.indent.left": {"value": 24, "unit": "pt"},
            "paragraph.indent.right": {"value": 0, "unit": "pt"},
            "font.size": {"value": 12, "unit": "pt"},
        },
    )
    ppr = paragraph.find(qn("w:pPr"))
    tags = [el.tag for el in ppr]
    ranks = [_PPR_RANK[tag] for tag in tags]
    assert ranks == sorted(ranks), f"CT_PPrBase order violated: {[etree.QName(t).localname for t in tags]}"
    ind = ppr.find(qn("w:ind"))
    assert ind.get(qn("w:hangingChars")) == "200"
    assert ind.get(qn("w:hanging")) == "480"
    assert ind.get(qn("w:firstLine")) is None
    assert ind.get(qn("w:firstLineChars")) is None


def test_multi_entry_reference_helpers_allow_wrapped_single_entry_and_split_multiple():
    wrapped_single = "[10] 乐鑫. ESP32 规格书[EB/OL].\nhttps://documentation.espressif.com/esp32.pdf, 2026."
    assert not has_multi_entry_reference_break(wrapped_single)
    assert split_multi_entry_reference_text(wrapped_single) == [wrapped_single]

    multi = "[1] 张三. 第一篇[J]. 期刊, 2025.\n[2] Smith J. Second[J]. IEEE, 2024.\n［３］ 王五. 第三篇[M]. 北京, 2023."
    assert has_multi_entry_reference_break(multi)
    assert split_multi_entry_reference_text(multi) == [
        "[1] 张三. 第一篇[J]. 期刊, 2025.",
        "[2] Smith J. Second[J]. IEEE, 2024.",
        "［３］ 王五. 第三篇[M]. 北京, 2023.",
    ]


def test_renderer_rejects_multi_entry_reference_block_fail_closed(master, tmp_path):
    source, template = _build_ref_template(master, hanging_twips="480")
    proj = _build_project(template, [
        ParagraphBlock(id="ref-packed", text="[1] 第一条[J]. A, 2025.\n[2] 第二条[J]. B, 2024."),
    ])
    out = tmp_path / "packed.docx"
    with pytest.raises(ProfileError, match="每条参考文献必须作为独立段落保存"):
        render_master_docx(proj, template, str(out), source_path=str(source))


def test_ten_separate_references_render_cleanly_and_checker_catches_tampered_br_merge(master, tmp_path):
    source, template = _build_ref_template(master, hanging_twips="480")
    refs = [
        ParagraphBlock(id=f"ref-{i}", text=f"[{i}] Author {i}. Long title for hanging indent wrap verification[J]. Journal, 2025, 12({i}): 1-10.")
        for i in range(1, 11)
    ]
    proj = _build_project(template, refs)
    out = tmp_path / "ten_refs.docx"
    render_master_docx(proj, template, str(out), source_path=str(source))
    data = out.read_bytes()

    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        root = etree.fromstring(zf.read("word/document.xml"))
    for i in range(1, 11):
        ps = root.xpath(".//w:sdt[w:sdtPr/w:tag/@w:val=$tag]/w:sdtContent/w:p", namespaces=NS, tag=f"pg-block:ref-{i}")
        assert len(ps) == 1
        assert not list(ps[0].iter(qn("w:br")))
        ppr = ps[0].find(qn("w:pPr"))
        ind = ppr.find(qn("w:ind"))
        assert ind.get(qn("w:hanging")) == "480"
        assert ind.get(qn("w:left")) == "480"
        ranks = [_PPR_RANK[el.tag] for el in ppr if el.tag in _PPR_RANK]
        assert ranks == sorted(ranks)

    report = inspect((source, template, proj, None), data)
    assert report["status"] == "pass", [c for c in report["checks"] if c["status"] != "pass"]
    boundary_checks = [c for c in report["checks"] if c["rule"] == "master.reference_paragraph_boundary"]
    assert len(boundary_checks) == 10
    assert all(c["status"] == "pass" for c in boundary_checks)

    # Inject a <w:br/> followed by [2] into ref-1 to simulate the legacy misalignment bug.
    def inject_br_merge(xml_root):
        run = xml_root.xpath(".//w:sdt[w:sdtPr/w:tag/@w:val='pg-block:ref-1']/w:sdtContent/w:p/w:r[1]", namespaces=NS)[0]
        etree.SubElement(run, qn("w:br"))
        extra = etree.SubElement(run, qn("w:t"))
        extra.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
        extra.text = "[2] Injected second reference"

    tampered = rewrite(data, "word/document.xml", inject_br_merge)
    tampered_report = inspect((source, template, proj, None), tampered)
    assert tampered_report["status"] == "fail"
    assert any(
        c["rule"] == "master.reference_paragraph_boundary" and c["object"] == "ref-1" and c["status"] == "fail"
        for c in tampered_report["checks"]
    )


def test_1101_hanging_chars_preserves_physical_hanging_fallback(master, tmp_path):
    source, template = _build_ref_template(master, hanging_twips="480", hanging_chars="200", font_pt=12.0)
    proj = _build_project(template, [
        ParagraphBlock(id="ref-1101", text="[1] 张炯. Unix网络编程实用技术与实例分析[M]. 清华大学出版社, 2002."),
    ])
    out = tmp_path / "ref_1101.docx"
    render_master_docx(proj, template, str(out), source_path=str(source))
    data = out.read_bytes()
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        root = etree.fromstring(zf.read("word/document.xml"))
    ind = root.xpath(".//w:sdt[w:sdtPr/w:tag/@w:val='pg-block:ref-1101']//w:pPr/w:ind", namespaces=NS)[0]
    assert ind.get(qn("w:hangingChars")) == "200"
    assert ind.get(qn("w:hanging")) == "480"
    assert ind.get(qn("w:left")) == "480"
    report = inspect((source, template, proj, None), data)
    assert report["status"] == "pass", [c for c in report["checks"] if c["status"] != "pass"]


def test_fit_image_dimensions_locks_aspect_ratio_inside_dual_bounds():
    # 800x500 (ratio 1.6) requested into 12x3 box -> must shrink width to 4.8x3.0, never stretch to 12x3.
    w, h = fit_image_dimensions_cm(800 * 9525, 500 * 9525, 12.0, 3.0, 16.0, 22.0)
    assert abs(w - 4.8) < 1e-6
    assert abs(h - 3.0) < 1e-6
    assert abs((w / h) - 1.6) < 1e-6

    # Tall image 400x900 capped to page height.
    w2, h2 = fit_image_dimensions_cm(400 * 9525, 900 * 9525, 12.0, 30.0, 16.0, 22.0)
    assert abs(h2 - 22.0) < 1e-6
    assert abs((w2 / h2) - (400 / 900)) < 1e-6


def test_image_geometry_preserves_aspect_ratio_and_rejects_stretched_extent(master, tmp_path, monkeypatch):
    monkeypatch.setenv("PAPERGUARD_DATA_DIR", str(tmp_path / "data"))
    source, template = _build_ref_template(master, hanging_twips="480")
    proj_id = "img-ratio-proj"
    uploads = document_upload_dir()
    uploads.mkdir(parents=True, exist_ok=True)
    img_path = uploads / f"{proj_id}-photo.png"
    Image.new("RGB", (800, 500), "navy").save(img_path)

    img_block = ParagraphBlock(
        id="fig-dual",
        type="image",
        image=ImageBlock(url=f"/media/uploads/{img_path.name}", caption="双边尺寸测试图", width_cm=12.0, height_cm=3.0),
    )
    proj = _build_project(template, [ParagraphBlock(id="ref-1", text="[1] Author. Title[J]. Journal, 2025.")], project_id=proj_id)
    proj.sections[0].paragraphs.append(img_block)
    out = tmp_path / "img_ratio.docx"
    render_master_docx(proj, template, str(out), source_path=str(source))
    data = out.read_bytes()

    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        root = etree.fromstring(zf.read("word/document.xml"))
    extent = root.xpath(".//w:sdt[w:sdtPr/w:tag/@w:val='pg-block:fig-dual']//wp:extent", namespaces={**NS, "wp": "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"})[0]
    w_cm = int(extent.get("cx")) / 360000
    h_cm = int(extent.get("cy")) / 360000
    assert abs(w_cm - 4.8) < 0.01
    assert abs(h_cm - 3.0) < 0.01

    report = inspect((source, template, proj, None), data)
    assert report["status"] == "pass", [c for c in report["checks"] if c["status"] != "pass"]

    # Tamper wp:extent to stretch width back to 12cm while keeping height 3cm.
    def stretch_extent(xml_root):
        ext = xml_root.xpath(".//w:sdt[w:sdtPr/w:tag/@w:val='pg-block:fig-dual']//wp:extent", namespaces={**NS, "wp": "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"})[0]
        ext.set("cx", str(round(12.0 * 360000)))
        aext = xml_root.xpath(".//w:sdt[w:sdtPr/w:tag/@w:val='pg-block:fig-dual']//a:xfrm/a:ext", namespaces={**NS, "a": "http://schemas.openxmlformats.org/drawingml/2006/main"})[0]
        aext.set("cx", str(round(12.0 * 360000)))

    stretched = rewrite(data, "word/document.xml", stretch_extent)
    bad_report = inspect((source, template, proj, None), stretched)
    assert bad_report["status"] == "fail"
    assert any(c["rule"] == "master.image_geometry" and c["object"] == "fig-dual" and c["status"] == "fail" for c in bad_report["checks"])


def test_project_image_upload_rejects_webp_and_accepts_png(tmp_path, monkeypatch):
    monkeypatch.setenv("PAPERGUARD_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("PAPERGUARD_DB_PATH", str(tmp_path / "test.db"))
    from app.api import projects as projects_api
    from app.auth import current_user
    from app.db import Store

    store = Store(tmp_path / "test.db")
    user = store.save_user({
        "id": "u-student-ref-img",
        "username": "student_ref_img",
        "password_hash": "hash",
        "salt": "salt",
        "role": "student",
        "display_name": "测试学生",
        "created_at": "2026-12-21T00:00:00Z",
    })
    proj = WritingProject(
        id="upload-img-proj",
        template_id="tpl-test",
        owner_id=user["id"],
        meta={"title": "测试"},
        sections=[ProjectSection(key="references", type="references", title="参考文献", paragraphs=[])],
    )
    store.save_project(proj)

    overrides = dict(app.dependency_overrides)
    app.dependency_overrides[current_user] = lambda: user
    app.dependency_overrides[projects_api.get_store] = lambda: store
    monkeypatch.setattr(projects_api, "get_store", lambda: store)
    try:
        client = TestClient(app)
        webp_res = client.post(
            f"/api/projects/{proj.id}/images",
            files={"file": ("photo.webp", _make_webp_vp8x(), "image/webp")},
        )
        assert webp_res.status_code in (400, 422), webp_res.text

        png_buf = io.BytesIO()
        Image.new("RGB", (64, 64), "green").save(png_buf, format="PNG")
        png_res = client.post(
            f"/api/projects/{proj.id}/images",
            files={"file": ("photo.png", png_buf.getvalue(), "image/png")},
        )
        assert png_res.status_code == 201, png_res.text
        assert png_res.json()["url"].endswith(".png")

        # Also verify PUT /api/projects/{id}/section/references splits legacy multi-entry text.
        sec_res = client.put(
            f"/api/projects/{proj.id}/section/references",
            json={
                "paragraphs": [{
                    "id": "ref-packed",
                    "type": "paragraph",
                    "text": "[1] 第一条[J]. A, 2025.\n[2] 第二条[J]. B, 2024.\n[3] 第三条[M]. C, 2023.",
                }],
            },
        )
        assert sec_res.status_code == 200, sec_res.text
        ref_sec = next(s for s in sec_res.json()["sections"] if s["key"] == "references")
        assert len(ref_sec["paragraphs"]) == 3
        assert [p["text"] for p in ref_sec["paragraphs"]] == [
            "[1] 第一条[J]. A, 2025.",
            "[2] 第二条[J]. B, 2024.",
            "[3] 第三条[M]. C, 2023.",
        ]
        assert len({p["id"] for p in ref_sec["paragraphs"]}) == 3
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(overrides)
