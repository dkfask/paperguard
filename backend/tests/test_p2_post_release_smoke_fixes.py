"""Regression tests for the 4 P2 post-release smoke fixes:

1. ``school_admin`` completes async import -> GET candidate -> confirm/publish
   within authorized scope; students and inactive roles remain rejected (403).
2. Strict org / operating-unit / tenant isolation in ``document_candidates``
   so org-scoped ``admin`` / ``school_admin`` / ``teacher`` cannot read or
   mutate another org/tenant's candidate.
3. Native headless ``libreoffice`` / ``soffice`` fallback in
   ``office_layout._office_roundtrip`` when ``libreoffice-26.2.2.jar`` is
   absent, with strict fail-closed on tampered JAR or missing runner.
4. ``GET /api/templates/import-jobs`` list route registered before
   ``/{tpl_id}`` with status filtering, bounded limit, newest-first order,
   auth/role checks, and strict tenant/OU/owner isolation.
"""
from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import shutil
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from docx import Document
from docx.enum.section import WD_SECTION_START
from docx.oxml import OxmlElement
from docx.shared import Pt
from fastapi.testclient import TestClient

from app import auth
from app.api import specs as specs_api
from app.api import templates as templates_api
from app.core.extract.xml_utils import qn
from app.db import Store
from app.main import app
from app.models.organization import OrganizationUnit
from app.models.project import WritingProject
from app.services import document_candidates, office_layout, server_layout
from app.services import template_import_jobs as tij
from app.services.source_template_profile import ProfileError


DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


@contextmanager
def _override_deps(overrides: dict[Any, Any]):
    saved = dict(app.dependency_overrides)
    try:
        app.dependency_overrides.update(overrides)
        yield
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(saved)


def _client_for(store: Store, user: dict[str, Any]):
    return _override_deps({
        templates_api.get_store: lambda: store,
        specs_api.get_store: lambda: store,
        auth.get_store: lambda: store,
        auth.current_user: lambda: dict(user),
    })


def _make_docx_bytes() -> bytes:
    doc = Document()
    normal = doc.styles["Normal"]
    normal.font.size = Pt(12)
    normal.font.name = "Times New Roman"
    normal.element.get_or_add_rPr().rFonts.set(qn("w:eastAsia"), "宋体")
    normal.paragraph_format.line_spacing = 1.5

    doc.add_paragraph("毕业设计报告")
    table = doc.add_table(rows=2, cols=2)
    table.rows[0].cells[0].text = "学生姓名："
    table.rows[0].cells[1].text = ""
    table.rows[1].cells[0].text = "学生学号："
    table.rows[1].cells[1].text = ""
    doc.sections[0].header.paragraphs[0].text = "固定校名与页眉"
    footer = doc.sections[0].footer.paragraphs[0]
    field = OxmlElement("w:fldSimple")
    field.set(qn("w:instr"), "PAGE")
    footer._p.append(field)

    doc.add_section(WD_SECTION_START.NEW_PAGE)
    doc.add_heading("摘要", 1)
    doc.add_paragraph("摘要正文示例内容，长度足够用于识别正文基础样式特征。" * 3)
    doc.add_heading("第1章 绪论", 1)
    doc.add_paragraph("这是源模板的示例正文，用于测试正文抽取与替换逻辑。" * 4)
    doc.add_heading("参考文献", 1)
    doc.add_paragraph("[1] 示例文献作者. 论文格式研究[J]. 计算机科学, 2024, 51(1): 1-10.")

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _make_user(
    user_id: str,
    role: str,
    *,
    org_id: str = "",
    college_id: str = "",
    tenant_id: str = "",
    status: str = "active",
) -> dict[str, Any]:
    ctx: dict[str, str] = {}
    if org_id:
        ctx["school_id"] = org_id
    if college_id:
        ctx["college_id"] = college_id
    if tenant_id:
        ctx["tenant_id"] = tenant_id
    user: dict[str, Any] = {
        "id": user_id,
        "username": user_id,
        "role": role,
        "status": status,
        "display_name": user_id,
        "organization_context": ctx,
    }
    if tenant_id:
        user["tenant_id"] = tenant_id
    return user


def _env_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Store:
    monkeypatch.setenv("PAPERGUARD_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("PAPERGUARD_DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.delenv("PAPERGUARD_SERVER_LAYOUT", raising=False)
    store = Store(tmp_path / "test.db")
    for unit in (
        OrganizationUnit(id="org-a", name="学校A", type="school"),
        OrganizationUnit(id="ou-a1", name="学院A1", type="college", parent_id="org-a"),
        OrganizationUnit(id="ou-a2", name="学院A2", type="college", parent_id="org-a"),
        OrganizationUnit(id="org-b", name="学校B", type="school"),
        OrganizationUnit(id="ou-b1", name="学院B1", type="college", parent_id="org-b"),
    ):
        store.save_organization_unit(unit)
    return store


def _create_and_run_import(
    client: TestClient,
    store: Store,
    user: dict[str, Any],
    filename: str = "master.docx",
    docx_bytes: bytes | None = None,
) -> dict[str, Any]:
    with _client_for(store, user):
        enq = client.post(
            "/api/templates/import-jobs",
            files={"file": (filename, docx_bytes if docx_bytes is not None else _make_docx_bytes(), DOCX_MIME)},
            data={"run_sandbox": "false"},
        )
        assert enq.status_code == 202, enq.text
        job_id = enq.json()["job_id"]
    result = tij.consume_template_import_jobs(store, consumer_id="test-worker")
    assert job_id in result["succeeded"]
    with _client_for(store, user):
        detail = client.get(f"/api/templates/import-jobs/{job_id}")
        assert detail.status_code == 200, detail.text
        return detail.json()


# ---------------------------------------------------------------------------
# Fix 1 & 2: school_admin candidate closure + strict cross-org isolation
# ---------------------------------------------------------------------------

def test_school_admin_completes_import_to_candidate_inspect_list_and_confirm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _env_store(tmp_path, monkeypatch)
    school_admin_a = _make_user("sadmin-a", "school_admin", org_id="org-a")
    inactive_school_admin = _make_user("sadmin-off", "school_admin", org_id="org-a", status="pending")
    student_a = _make_user("stu-a", "student", org_id="org-a")
    client = TestClient(app)

    # Build a clean admissible DOCX (no unmapped header/footer/cover table) so confirm
    # and publish execute unconditionally without any if-guard.
    clean_doc = Document()
    clean_doc.styles["Normal"].font.size = Pt(12)
    clean_doc.add_heading("摘要", 1)
    clean_doc.add_paragraph("摘要正文示例内容，用于验证准入通过与确认流程。")
    clean_doc.add_heading("第1章 绪论", 1)
    clean_doc.add_paragraph("正文示例内容，保持段落结构与默认样式一致。")
    clean_doc.add_heading("参考文献", 1)
    clean_doc.add_paragraph("[1] 示例文献作者. 论文格式研究[J]. 计算机科学, 2024, 51(1): 1-10.")
    clean_buf = io.BytesIO()
    clean_doc.save(clean_buf)
    job = _create_and_run_import(client, store, school_admin_a, "clean.docx", docx_bytes=clean_buf.getvalue())
    candidate_id = job["candidate_id"]
    assert candidate_id

    # school_admin can GET candidate, list candidates, assess, confirm, and hit publish auth gate.
    with _client_for(store, school_admin_a):
        got = client.get(f"/api/templates/parse/candidates/{candidate_id}")
        assert got.status_code == 200, got.text
        cand = got.json()
        assert cand["candidate_id"] == candidate_id

        listed = client.get("/api/templates/parse/candidates")
        assert listed.status_code == 200, listed.text
        assert candidate_id in [item["candidate_id"] for item in listed.json()]

        assessed = client.post("/api/templates/parse/assess", json=cand)
        assert assessed.status_code == 200, assessed.text

        assert cand["admission_assessment"].get("blockers") == [], cand["admission_assessment"]
        confirmed = client.post("/api/templates/parse/confirm", json=cand)
        assert confirmed.status_code == 200, confirmed.text
        assert confirmed.json()["status"] == "confirmed"

        # Publish reaches business check (missing trial evidence -> 409), NOT 403!
        publish = client.post("/api/templates/parse/publish", json={"candidate_id": candidate_id})
        assert publish.status_code == 409, publish.text

    # Student and inactive school_admin remain strictly rejected (403) on every candidate route.
    for denied in (student_a, inactive_school_admin):
        with _client_for(store, denied):
            assert client.get("/api/templates/parse/candidates").status_code == 403
            assert client.get(f"/api/templates/parse/candidates/{candidate_id}").status_code == 403
            assert client.post("/api/templates/parse/assess", json=cand).status_code == 403
            assert client.post("/api/templates/parse/confirm", json=cand).status_code == 403
            assert client.post("/api/templates/parse/publish", json={"candidate_id": candidate_id}).status_code == 403


def test_candidate_strict_cross_org_tenant_and_ou_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _env_store(tmp_path, monkeypatch)
    admin_a = _make_user("admin-a", "admin", org_id="org-a")
    admin_b = _make_user("admin-b", "admin", org_id="org-b")
    school_admin_a = _make_user("sadmin-a", "school_admin", org_id="org-a")
    school_admin_b = _make_user("sadmin-b", "school_admin", org_id="org-b")
    college_a1 = _make_user("cadmin-a1", "college_admin", org_id="org-a", college_id="ou-a1")
    college_a2 = _make_user("cadmin-a2", "college_admin", org_id="org-a", college_id="ou-a2")
    teacher_a = _make_user("teacher-a", "teacher", org_id="org-a", college_id="ou-a1")
    teacher_b = _make_user("teacher-b", "teacher", org_id="org-b", college_id="ou-b1")
    platform_admin = _make_user("plat-admin", "admin")
    tenant_b_admin = _make_user("tadmin-b", "admin", tenant_id="tenant-b")
    client = TestClient(app)

    # Create a candidate owned by Org A / College A1.
    job_a1 = _create_and_run_import(client, store, college_a1, "a1.docx")
    cand_id = job_a1["candidate_id"]
    cand_payload = job_a1["parse_result"]

    # Org B admin / school_admin / teacher, sibling College A2, Org A teacher,
    # and Tenant B admin MUST ALL be blocked from reading or mutating cand_id!
    for outsider in (admin_b, school_admin_b, college_a2, teacher_a, teacher_b, tenant_b_admin):
        with _client_for(store, outsider):
            assert client.get(f"/api/templates/parse/candidates/{cand_id}").status_code == 404
            listed = client.get("/api/templates/parse/candidates")
            assert listed.status_code == 200
            assert cand_id not in [item["candidate_id"] for item in listed.json()]
            assert client.post("/api/templates/parse/assess", json=cand_payload).status_code == 404
            assert client.post("/api/templates/parse/confirm", json=cand_payload).status_code == 404
            assert client.post("/api/templates/parse/publish", json={"candidate_id": cand_id}).status_code == 404

    # Same-org admin, school_admin, owner college_admin, and unscoped platform_admin CAN read it.
    for allowed in (admin_a, school_admin_a, college_a1, platform_admin):
        with _client_for(store, allowed):
            got = client.get(f"/api/templates/parse/candidates/{cand_id}")
            assert got.status_code == 200, f"{allowed['id']} failed: {got.text}"
            assert got.json()["candidate_id"] == cand_id

    # Tenant-bound candidate isolation: even same-id org is blocked if tenant_id differs.
    record = store.get_workflow_record(document_candidates.TEMPLATE_CANDIDATE_KIND, cand_id)
    assert record is not None
    assert not document_candidates._candidate_visible(
        store,
        {**record, "tenant_id": "tenant-a", "organization_context": {**record["organization_context"], "tenant_id": "tenant-a"}},
        _make_user("admin-a-tb", "admin", org_id="org-a", tenant_id="tenant-b"),
    )
    assert document_candidates._candidate_visible(
        store,
        {**record, "tenant_id": "tenant-a", "organization_context": {**record["organization_context"], "tenant_id": "tenant-a"}},
        _make_user("admin-a-ta", "admin", org_id="org-a", tenant_id="tenant-a"),
    )
    # Platform role WITH an org/tenant binding is NOT treated as unscoped platform admin.
    assert not tij.is_platform_admin(_make_user("plat-org", "platform_admin", org_id="org-b"))
    assert not document_candidates._candidate_visible(
        store,
        record,
        _make_user("plat-org", "platform_admin", org_id="org-b"),
    )
    # Legacy org-bound record without top-level org_id still isolates org-b admin.
    legacy_record = {
        "id": "legacy-cand",
        "owner_id": "owner-a",
        "usage": "shared",
        "organization_context": {"school_id": "org-a"},
        "candidate": cand_payload,
    }
    assert not document_candidates._candidate_visible(store, legacy_record, admin_b)
    assert document_candidates._candidate_visible(store, legacy_record, admin_a)
    assert document_candidates._candidate_visible(store, legacy_record, platform_admin)

    # Personal candidate with empty owner_id must never match an actor with empty id.
    orphan_personal = {"id": "p-orphan", "owner_id": "", "usage": "personal", "organization_context": {}}
    assert not document_candidates._candidate_visible(store, orphan_personal, {"id": "", "role": "admin"})


def test_org_b_admin_cannot_read_org_a_spec_candidate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = _env_store(tmp_path, monkeypatch)
    admin_a = _make_user("admin-a", "admin", org_id="org-a")
    admin_b = _make_user("admin-b", "admin", org_id="org-b")
    platform_admin = _make_user("plat-admin", "admin")

    store.save_workflow_record(document_candidates.SPEC_CANDIDATE_KIND, {
        "id": "speccand-org-a",
        "owner_id": "admin-a",
        "org_id": "org-a",
        "operating_unit_id": "",
        "tenant_id": "",
        "organization_context": {"school_id": "org-a"},
        "usage": "shared",
        "status": "needs_confirmation",
        "candidate": {
            "candidate_id": "speccand-org-a",
            "spec_set_id": "spec-1",
            "name": "Org A Spec",
            "status": "needs_confirmation",
            "rules": [],
        },
    })
    client = TestClient(app)
    with _client_for(store, admin_b):
        assert client.get("/api/specs/parse/candidates/speccand-org-a").status_code == 404
        assert "speccand-org-a" not in [i["candidate_id"] for i in client.get("/api/specs/parse/candidates").json()]
    with _client_for(store, admin_a):
        assert client.get("/api/specs/parse/candidates/speccand-org-a").status_code == 200
    with _client_for(store, platform_admin):
        assert client.get("/api/specs/parse/candidates/speccand-org-a").status_code == 200


# ---------------------------------------------------------------------------
# Fix 3: Native headless LibreOffice runner fallback + strict fail-closed
# ---------------------------------------------------------------------------

def _make_fake_converter(bin_dir: Path, *, mode: str = "ok") -> Path:
    script = bin_dir / "libreoffice"
    if mode == "ok":
        body = (
            "#!/usr/bin/env python3\n"
            "import sys, pathlib, shutil\n"
            "args = sys.argv[1:]\n"
            "assert '--headless' in args\n"
            "assert any(a.startswith('-env:UserInstallation=file://') for a in args)\n"
            "prof = [a.split('file://',1)[1] for a in args if a.startswith('-env:UserInstallation=file://')][0]\n"
            "xcu = pathlib.Path(prof) / 'user' / 'registrymodifications.xcu'\n"
            "assert xcu.is_file()\n"
            "text = xcu.read_text()\n"
            "assert 'DisableMacrosExecution' in text\n"
            "assert 'ExportBookmarksToPDFDestination' in text\n"
            "fmt = args[args.index('--convert-to') + 1]\n"
            "outdir = pathlib.Path(args[args.index('--outdir') + 1])\n"
            "src = pathlib.Path(args[-1])\n"
            "out = outdir / f'{src.stem}.{fmt}'\n"
            "if fmt == 'docx':\n"
            "    shutil.copyfile(src, out)\n"
            "else:\n"
            "    out.write_bytes(b'%PDF-1.4\\n%fake\\n')\n"
        )
    elif mode == "fail":
        body = "#!/usr/bin/env python3\nimport sys\nsys.exit(2)\n"
    else:
        body = "#!/usr/bin/env python3\nimport sys\nsys.exit(0)\n"
    script.write_text(body, encoding="utf-8")
    script.chmod(0o755)
    return script


def test_office_roundtrip_uses_native_headless_when_jar_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    converter = _make_fake_converter(tmp_path)
    monkeypatch.setenv("PAPERGUARD_SOFFICE_PATH", str(converter))
    monkeypatch.delenv("PAPERGUARD_OFFICE_JAR", raising=False)
    monkeypatch.setenv("PAPERGUARD_JAVA_PATH", str(tmp_path / "missing-java"))
    monkeypatch.setenv("SECRET_KEY_SHOULD_NOT_LEAK", "top-secret")

    src = tmp_path / "input.docx"
    src.write_bytes(_make_docx_bytes())
    out_dir = tmp_path / "run"

    mode = office_layout._office_roundtrip(src, out_dir, named_destinations=True)
    assert mode == "native_headless"
    assert (out_dir / "before.pdf").read_bytes().startswith(b"%PDF-1.4")
    assert (out_dir / "after.pdf").read_bytes().startswith(b"%PDF-1.4")
    assert (out_dir / "updated.docx").read_bytes() == src.read_bytes()
    # Temporary UserInstallation profile and staging subdirs are cleaned up in finally.
    for leftover in ("profile", "before-out", "docx-out", "after-out"):
        assert not (out_dir / leftover).exists(), f"leaked temp dir: {leftover}"


def test_office_roundtrip_fails_closed_on_configured_missing_jar_and_missing_java(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    converter = _make_fake_converter(tmp_path)
    src = tmp_path / "input.docx"
    src.write_bytes(_make_docx_bytes())

    # Explicitly configured PAPERGUARD_OFFICE_JAR that is missing MUST fail closed
    # even when native libreoffice/soffice IS present.
    monkeypatch.setenv("PAPERGUARD_SOFFICE_PATH", str(converter))
    monkeypatch.setenv("PAPERGUARD_OFFICE_JAR", str(tmp_path / "configured-missing.jar"))
    with pytest.raises(ProfileError, match="已配置的后台排版依赖文件不存在"):
        office_layout._office_roundtrip(src, tmp_path / "run-cfg-missing", named_destinations=True)

    # Explicitly configured valid JAR with missing Java MUST fail closed (no silent downgrade).
    valid_jar = tmp_path / "valid.jar"
    valid_jar.write_bytes(b"real-jar-placeholder")
    expected_sha = hashlib.sha256(valid_jar.read_bytes()).hexdigest()
    dep_file = tmp_path / "dependency.json"
    dep_file.write_text(json.dumps({"sha256": expected_sha}), encoding="utf-8")
    monkeypatch.setattr(office_layout, "DEPENDENCY", dep_file)
    monkeypatch.setenv("PAPERGUARD_OFFICE_JAR", str(valid_jar))
    monkeypatch.setenv("PAPERGUARD_JAVA_PATH", "")
    real_which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name: None if name == "java" else real_which(name))
    with pytest.raises(ProfileError, match="缺少 Java 17 运行时"):
        office_layout._office_roundtrip(src, tmp_path / "run-cfg-no-java", named_destinations=True)


def test_native_headless_timeout_kills_process_group_and_cleans_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import signal
    import time

    pid_file = tmp_path / "child.pid"
    slow_bin = tmp_path / "libreoffice"
    slow_bin.write_text(
        "#!/usr/bin/env python3\n"
        "import subprocess, sys, time, pathlib\n"
        f"child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid))\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    slow_bin.chmod(0o755)
    monkeypatch.setenv("PAPERGUARD_SOFFICE_PATH", str(slow_bin))
    monkeypatch.delenv("PAPERGUARD_OFFICE_JAR", raising=False)
    monkeypatch.setattr(office_layout, "remaining_export_seconds", lambda cap=120: 0.4)

    src = tmp_path / "input.docx"
    src.write_bytes(_make_docx_bytes())
    out_dir = tmp_path / "run-timeout"

    with pytest.raises(ProfileError, match="失败或超时"):
        office_layout._office_roundtrip(src, out_dir, named_destinations=True)

    # Profile and temp subdirs must be removed even on timeout.
    for leftover in ("profile", "before-out", "docx-out", "after-out"):
        assert not (out_dir / leftover).exists(), f"leaked temp dir on timeout: {leftover}"

    # Verify spawned child process in the group was terminated.
    if pid_file.is_file():
        child_pid = int(pid_file.read_text().strip())
        deadline = time.monotonic() + 2.0
        alive = True
        while time.monotonic() < deadline:
            try:
                os.kill(child_pid, 0)
                time.sleep(0.05)
            except ProcessLookupError:
                alive = False
                break
        if alive:
            try:
                os.kill(child_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        assert not alive, f"orphan child process {child_pid} survived timeout"


def test_office_roundtrip_fails_closed_on_bad_jar_and_missing_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    converter = _make_fake_converter(tmp_path)
    bad_jar = tmp_path / "tampered.jar"
    bad_jar.write_bytes(b"not-the-real-jar")

    src = tmp_path / "input.docx"
    src.write_bytes(_make_docx_bytes())

    # Tampered JAR MUST fail closed and NEVER fall back to native headless.
    monkeypatch.setenv("PAPERGUARD_SOFFICE_PATH", str(converter))
    monkeypatch.setenv("PAPERGUARD_OFFICE_JAR", str(bad_jar))
    with pytest.raises(ProfileError, match="摘要不符"):
        office_layout._office_roundtrip(src, tmp_path / "run-bad-jar", named_destinations=True)

    # Missing converter MUST fail closed (even with PAPERGUARD_OFFICE_JAR unset).
    monkeypatch.setenv("PAPERGUARD_SOFFICE_PATH", str(tmp_path / "nonexistent-soffice"))
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    monkeypatch.delenv("PAPERGUARD_OFFICE_JAR", raising=False)
    with pytest.raises(ProfileError, match="未就绪"):
        office_layout._office_roundtrip(src, tmp_path / "run-no-bin", named_destinations=True)

    # Non-zero exit or missing output file MUST fail closed.
    fail_dir = tmp_path / "fail_bin"
    fail_dir.mkdir()
    fail_conv = _make_fake_converter(fail_dir, mode="fail")
    monkeypatch.setenv("PAPERGUARD_SOFFICE_PATH", str(fail_conv))
    with pytest.raises(ProfileError, match="原生 LibreOffice"):
        office_layout._office_roundtrip(src, tmp_path / "run-fail", named_destinations=True)

    empty_dir = tmp_path / "empty_bin"
    empty_dir.mkdir()
    empty_conv = _make_fake_converter(empty_dir, mode="empty")
    monkeypatch.setenv("PAPERGUARD_SOFFICE_PATH", str(empty_conv))
    with pytest.raises(ProfileError, match="原生 LibreOffice"):
        office_layout._office_roundtrip(src, tmp_path / "run-empty", named_destinations=True)


def test_server_layout_records_and_validates_native_headless_runner_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    doc_path = tmp_path / "master.docx"
    doc = Document()
    doc.add_heading("绪论", 1)
    doc.save(doc_path)
    profile = {
        "toc_active": False,
        "profile_sha256": hashlib.sha256(b"profile").hexdigest(),
        "fields": [],
        "toc_entries": [],
        "toc_font_requirements": [],
    }
    project = WritingProject(id="srv-native", template_id="tpl-native")
    monkeypatch.setenv("PAPERGUARD_SERVER_LAYOUT", "1")
    monkeypatch.setattr(office_layout, "_require_master_key", lambda: b"k" * 32)
    monkeypatch.setattr(
        office_layout,
        "_office_roundtrip",
        lambda source, directory, named_destinations=False: (
            directory.mkdir(parents=True, exist_ok=True),
            shutil.copyfile(source, directory / "updated.docx"),
            (directory / "before.pdf").write_bytes(b"b"),
            (directory / "after.pdf").write_bytes(b"a"),
            "native_headless",
        )[-1],
    )
    monkeypatch.setattr(
        office_layout,
        "_pdf_state",
        lambda _p: {"page_count": 2, "destinations": [], "fonts": []},
    )
    fake_probe = {
        "page_count": 2,
        "extra_bookmarks": [],
        "table_rows": {"tables": []},
        "fonts": [],
        "pdf_sha256": "c" * 64,
        "cover_evidence": None,
    }
    monkeypatch.setattr(server_layout, "_probe", lambda *_args: copy.deepcopy(fake_probe))
    monkeypatch.setattr(server_layout, "required_layout_bookmarks", lambda *_args: [])
    monkeypatch.setattr(server_layout, "required_table_row_targets", lambda *_args: [])
    monkeypatch.setattr(server_layout, "_validate_extra_bookmarks", lambda *_args: None)
    monkeypatch.setattr(server_layout, "_validate_table_targets", lambda *_args: None)

    server_layout.refresh_server_layout(doc_path, project, profile)
    receipt = office_layout.verify_layout_receipt(doc_path.read_bytes(), project, profile)
    assert receipt["runner_mode"] == "native_headless"
    assert receipt["pagination_source"] == "libreoffice_server"
    assert receipt["pagination_measurement"] == "static_headless_layouts"
    assert receipt["dependency_sha256"] is None

    # master_docx_check must keep office_review_required=True for static_headless_layouts receipts.
    from app.services.master_docx_check import _apply_master_layout_review_policy
    report = {
        "checks": [{"rule": "master.layout_receipt", "status": "pass"}],
        "check_count": 1,
        "unsupported": [],
        "layout_evidence_limitations": [],
    }
    _apply_master_layout_review_policy(report, receipt)
    assert report["office_review_required"] is True

    def _resign(mutator, version=office_layout.SERVER_BODY_ONLY_VERSION):
        with zipfile.ZipFile(doc_path) as zf:
            out_parts = {name: zf.read(name) for name in zf.namelist()}
        tampered = json.loads(out_parts[office_layout.RECEIPT_PART])
        tampered.pop("signature")
        mutator(tampered)
        tampered["signature"] = office_layout._mac(tampered, version)
        out_parts[office_layout.RECEIPT_PART] = json.dumps(tampered).encode()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for k, v in out_parts.items():
                zf.writestr(k, v)
        return buf.getvalue()

    # Unknown runner_mode in signed receipt MUST be rejected.
    with pytest.raises(ProfileError, match="运行器标识无效"):
        office_layout.verify_layout_receipt(
            _resign(lambda r: r.__setitem__("runner_mode", "forged_runner")),
            project, profile,
        )

    # native_headless forging two_refreshed_layouts MUST be rejected.
    with pytest.raises(ProfileError, match="不一致"):
        office_layout.verify_layout_receipt(
            _resign(lambda r: r.__setitem__("pagination_measurement", "two_refreshed_layouts")),
            project, profile,
        )

    # native_headless forging a dependency_sha256 MUST be rejected.
    with pytest.raises(ProfileError, match="不一致"):
        office_layout.verify_layout_receipt(
            _resign(lambda r: r.__setitem__("dependency_sha256", "a" * 64)),
            project, profile,
        )

    # uno_java claiming static_headless_layouts MUST be rejected.
    with pytest.raises(ProfileError, match="不一致"):
        office_layout.verify_layout_receipt(
            _resign(lambda r: r.update({
                "runner_mode": "uno_java",
                "dependency_sha256": json.loads(office_layout.DEPENDENCY.read_text())["sha256"],
            })),
            project, profile,
        )

    # native_headless MUST fail closed for toc_active=True (never mints TOC refresh receipt).
    toc_profile = {**profile, "toc_active": True}
    monkeypatch.setattr(server_layout, "_server_layout_input_parts", lambda parts, _profile: parts)
    with pytest.raises(ProfileError, match="无法刷新目录"):
        server_layout.refresh_server_layout(doc_path, project, toc_profile)

    # Forged native_headless receipt with toc_active=True / SERVER_TOC_VERSION MUST be rejected.
    with pytest.raises(ProfileError, match="不能签发目录刷新"):
        office_layout.verify_layout_receipt(
            _resign(
                lambda r: r.update({"version": office_layout.SERVER_TOC_VERSION, "toc_active": True}),
                version=office_layout.SERVER_TOC_VERSION,
            ),
            project, toc_profile,
        )


def test_admin_status_and_unscoped_job_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _env_store(tmp_path, monkeypatch)
    disabled_admin = _make_user("admin-disabled", "admin", status="disabled")
    suspended_platform = _make_user("plat-suspended", "platform_admin", status="suspended")
    org_a_admin = _make_user("admin-a", "admin", org_id="org-a")
    org_a_school = _make_user("sadmin-a", "school_admin", org_id="org-a")
    platform_admin = _make_user("plat-active", "admin", status="active")
    creator = _make_user("creator-unscoped", "teacher", status="active")
    client = TestClient(app)

    # Disabled/suspended admin & platform_admin MUST be rejected (403).
    assert not tij.user_can_access_template_jobs(disabled_admin)
    assert not tij.user_can_access_template_jobs(suspended_platform)
    for blocked in (disabled_admin, suspended_platform):
        with _client_for(store, blocked):
            assert client.get("/api/templates/import-jobs").status_code == 403
            assert client.get("/api/templates/parse/candidates").status_code == 403

    # Unscoped legacy job record owned by creator MUST NOT leak to org-scoped actors.
    legacy_job = {
        "id": "tpljob_legacyunscoped1",
        "job_id": "tpljob_legacyunscoped1",
        "status": "succeeded",
        "stage": "succeeded",
        "progress_pct": 100,
        "owner_id": "creator-unscoped",
        "org_id": "",
        "operating_unit_id": "",
        "tenant_id": "",
        "organization_context": {},
        "created_at": "2026-12-22T01:00:00+00:00",
        "updated_at": "2026-12-22T01:00:00+00:00",
    }
    store.save_workflow_record(tij.TEMPLATE_IMPORT_JOB_RECORD_KIND, legacy_job)

    for outsider in (org_a_admin, org_a_school):
        assert not tij.record_in_actor_scope(store, outsider, legacy_job)
        with _client_for(store, outsider):
            assert client.get("/api/templates/import-jobs/tpljob_legacyunscoped1").status_code == 404
            assert "tpljob_legacyunscoped1" not in [i["job_id"] for i in client.get("/api/templates/import-jobs").json()]

    # Exact creator and active unscoped platform admin CAN access it.
    assert tij.record_in_actor_scope(store, creator, legacy_job)
    assert tij.record_in_actor_scope(store, platform_admin, legacy_job)

    # Empty owner_id must NEVER match empty user id.
    orphan = {**legacy_job, "id": "tpljob_orphanempty01", "job_id": "tpljob_orphanempty01", "owner_id": ""}
    assert not tij.record_in_actor_scope(store, {"id": "", "role": "teacher", "status": "active", "organization_context": {}}, orphan)

    # Legacy org-bound job with org only inside organization_context must still isolate org-b admin.
    legacy_org_a = {
        **legacy_job,
        "id": "tpljob_legacyorga001",
        "job_id": "tpljob_legacyorga001",
        "organization_context": {"school_id": "org-a"},
    }
    assert not tij.record_in_actor_scope(store, _make_user("admin-b", "admin", org_id="org-b"), legacy_org_a)
    assert tij.record_in_actor_scope(store, org_a_admin, legacy_org_a)


def test_sandbox_fails_closed_when_server_layout_enabled_without_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _env_store(tmp_path, monkeypatch)
    monkeypatch.setenv("PAPERGUARD_SERVER_LAYOUT", "1")
    monkeypatch.setenv("PAPERGUARD_SOFFICE_PATH", str(tmp_path / "missing-soffice"))
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    monkeypatch.setenv("PAPERGUARD_OFFICE_JAR", str(tmp_path / "missing.jar"))
    admin = _make_user("admin-a", "admin", org_id="org-a")
    client = TestClient(app)

    with _client_for(store, admin):
        enq = client.post(
            "/api/templates/import-jobs",
            files={"file": ("no_runner.docx", _make_docx_bytes(), DOCX_MIME)},
            data={"run_sandbox": "true"},
        )
        assert enq.status_code == 202
        job_id = enq.json()["job_id"]
    tij.consume_template_import_jobs(store, consumer_id="test-worker")
    with _client_for(store, admin):
        data = client.get(f"/api/templates/import-jobs/{job_id}").json()
    assert data["status"] == "succeeded"
    assert data["sandbox_report"]["layout_verification"] == "failed"


# ---------------------------------------------------------------------------
# Fix 4: GET /api/templates/import-jobs list endpoint & non-collision
# ---------------------------------------------------------------------------

def test_list_import_jobs_scoping_filtering_order_and_no_route_collision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _env_store(tmp_path, monkeypatch)
    admin_a = _make_user("admin-a", "admin", org_id="org-a")
    school_admin_a = _make_user("sadmin-a", "school_admin", org_id="org-a")
    admin_b = _make_user("admin-b", "admin", org_id="org-b")
    college_a1 = _make_user("cadmin-a1", "college_admin", org_id="org-a", college_id="ou-a1")
    college_a2 = _make_user("cadmin-a2", "college_admin", org_id="org-a", college_id="ou-a2")
    teacher_a1 = _make_user("teacher-a1", "teacher", org_id="org-a", college_id="ou-a1")
    teacher_a1_peer = _make_user("teacher-a1-peer", "teacher", org_id="org-a", college_id="ou-a1")
    student_a = _make_user("stu-a", "student", org_id="org-a")
    platform_admin = _make_user("plat-admin", "admin")
    client = TestClient(app)

    # Unauthenticated -> 401; student -> 403 (NOT 404 from /{tpl_id}!).
    saved = dict(app.dependency_overrides)
    try:
        app.dependency_overrides.clear()
        app.dependency_overrides[templates_api.get_store] = lambda: store
        app.dependency_overrides[auth.get_store] = lambda: store
        assert client.get("/api/templates/import-jobs").status_code == 401
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(saved)

    with _client_for(store, student_a):
        assert client.get("/api/templates/import-jobs").status_code == 403

    # Enqueue jobs across orgs/OUs/owners.
    with _client_for(store, teacher_a1):
        j1 = client.post(
            "/api/templates/import-jobs",
            files={"file": ("t1.docx", _make_docx_bytes(), DOCX_MIME)},
            data={"run_sandbox": "false"},
        ).json()["job_id"]
    with _client_for(store, college_a1):
        j2 = client.post(
            "/api/templates/import-jobs",
            files={"file": ("c1.docx", _make_docx_bytes(), DOCX_MIME)},
            data={"run_sandbox": "false"},
        ).json()["job_id"]
    with _client_for(store, admin_b):
        j_b = client.post(
            "/api/templates/import-jobs",
            files={"file": ("b1.docx", _make_docx_bytes(), DOCX_MIME)},
            data={"run_sandbox": "false"},
        ).json()["job_id"]

    # Set distinct created_at timestamps so newest-first sorting is deterministic.
    for jid, ts, status in (
        (j1, "2026-12-22T01:00:00+00:00", "succeeded"),
        (j2, "2026-12-22T02:00:00+00:00", "failed"),
        (j_b, "2026-12-22T03:00:00+00:00", "queued"),
    ):
        rec = store.get_workflow_record(tij.TEMPLATE_IMPORT_JOB_RECORD_KIND, jid)
        rec["created_at"] = ts
        rec["updated_at"] = ts
        rec["status"] = status
        store.save_workflow_record(tij.TEMPLATE_IMPORT_JOB_RECORD_KIND, rec)

    # school_admin_a & admin_a see org-a jobs newest-first [j2, j1], NOT j_b.
    for actor in (school_admin_a, admin_a):
        with _client_for(store, actor):
            resp = client.get("/api/templates/import-jobs")
            assert resp.status_code == 200, resp.text
            items = resp.json()
            assert [i["job_id"] for i in items] == [j2, j1]
            # Strictly PII-free compact summary (no parse_result, filename, username).
            for item in items:
                assert "parse_result" not in item
                assert "owner_username" not in item
                assert "source_meta" not in item
                assert item["poll_url"] == f"/api/templates/import-jobs/{item['job_id']}"

            # Status filter works.
            succ = client.get("/api/templates/import-jobs?status=succeeded")
            assert succ.status_code == 200
            assert [i["job_id"] for i in succ.json()] == [j1]

            # Invalid status rejected with 400.
            assert client.get("/api/templates/import-jobs?status=bogus").status_code == 400

            # Limit works and stays bounded.
            limited = client.get("/api/templates/import-jobs?limit=1")
            assert limited.status_code == 200
            assert [i["job_id"] for i in limited.json()] == [j2]
            assert client.get("/api/templates/import-jobs?limit=999").status_code == 422

    # Org B admin sees only j_b.
    with _client_for(store, admin_b):
        assert [i["job_id"] for i in client.get("/api/templates/import-jobs").json()] == [j_b]

    # Sibling College A2 sees zero jobs from A1.
    with _client_for(store, college_a2):
        assert client.get("/api/templates/import-jobs").json() == []

    # Teacher A1 sees only own job j1; peer teacher sees none.
    with _client_for(store, teacher_a1):
        assert [i["job_id"] for i in client.get("/api/templates/import-jobs").json()] == [j1]
    with _client_for(store, teacher_a1_peer):
        assert client.get("/api/templates/import-jobs").json() == []

    # Platform admin sees all 3 newest-first.
    with _client_for(store, platform_admin):
        assert [i["job_id"] for i in client.get("/api/templates/import-jobs").json()] == [j_b, j2, j1]
