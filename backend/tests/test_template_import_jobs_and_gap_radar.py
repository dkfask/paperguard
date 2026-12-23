"""Tests for Phase P2-2: async template.import jobs, worker execution,
strict tenant/operating-unit isolation, retry semantics, and PII-free
capability gap radar.
"""
from __future__ import annotations

import copy
import io
import json
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from docx import Document
from docx.enum.section import WD_SECTION_START
from docx.oxml import OxmlElement
from docx.shared import Pt
from fastapi.testclient import TestClient
from lxml import etree

from app import auth
from app.api import templates as templates_api
from app.core.extract.xml_utils import qn
from app.db import Store
from app.main import app
from app.models.organization import OrganizationUnit
from app.services import template_import_jobs as tij
from app.services.template_sandbox_repair import GapRadarEntry
from app.worker import run_once


@contextmanager
def _override_deps(overrides: dict[Any, Any]):
    """Strict snapshot-restore guard for FastAPI app.dependency_overrides."""
    saved = dict(app.dependency_overrides)
    try:
        app.dependency_overrides.update(overrides)
        yield
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(saved)


def _make_docx_bytes(
    *,
    include_omml: bool = False,
    include_pii: bool = False,
    student_name: str = "张三测试",
    phone: str = "13800138000",
    email: str = "student2027@example.edu",
) -> bytes:
    doc = Document()
    normal = doc.styles["Normal"]
    normal.font.size = Pt(12)
    normal.font.name = "Times New Roman"
    normal.element.get_or_add_rPr().rFonts.set(qn("w:eastAsia"), "宋体")
    normal.paragraph_format.line_spacing = 1.5

    doc.add_paragraph("毕业设计报告")
    doc.add_paragraph("题目：秘密论文题目XYZ" if include_pii else "题目：示例题目")
    table = doc.add_table(rows=2, cols=2)
    table.rows[0].cells[0].text = "学生姓名："
    table.rows[0].cells[1].text = student_name if include_pii else ""
    table.rows[1].cells[0].text = "学生学号："
    table.rows[1].cells[1].text = phone if include_pii else ""
    if include_pii:
        doc.add_paragraph(f"联系邮箱：{email}")

    doc.sections[0].header.paragraphs[0].text = "固定校名与页眉"
    footer = doc.sections[0].footer.paragraphs[0]
    field = OxmlElement("w:fldSimple")
    field.set(qn("w:instr"), "PAGE")
    footer._p.append(field)

    doc.add_section(WD_SECTION_START.NEW_PAGE)
    doc.add_heading("诚信声明", 1)
    doc.add_paragraph("本人郑重声明所呈交的论文是独立完成的研究成果。")
    doc.add_heading("摘要", 1)
    doc.add_paragraph("摘要正文示例内容，长度足够用于识别正文基础样式特征。" * 3)
    doc.add_heading("Abstract", 1)
    doc.add_paragraph("Abstract sample content for deterministic async template verification.")
    doc.add_heading("第1章 绪论", 1)
    doc.add_paragraph("这是源模板的示例正文，用于测试正文抽取与替换逻辑。" * 4)
    doc.add_heading("1.1 研究背景", 2)
    doc.add_paragraph("二级标题正文示例内容，保持段落行距与字体设置。")
    if include_omml:
        math_p = doc.add_paragraph()
        omath = etree.SubElement(math_p._p, qn("m:oMath"))
        mr = etree.SubElement(omath, qn("m:r"))
        mt = etree.SubElement(mr, qn("m:t"))
        mt.text = "x=1"
    doc.add_heading("参考文献", 1)
    doc.add_paragraph("[1] 示例文献作者. 论文格式研究[J]. 计算机科学, 2024, 51(1): 1-10.")
    doc.add_heading("致谢", 1)
    doc.add_paragraph("感谢指导教师的悉心指导。")

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _make_user(
    user_id: str,
    role: str = "admin",
    *,
    org_id: str = "",
    college_id: str = "",
    status: str = "active",
) -> dict[str, Any]:
    ctx: dict[str, str] = {}
    if org_id:
        ctx["school_id"] = org_id
    if college_id:
        ctx["college_id"] = college_id
    return {
        "id": user_id,
        "username": user_id,
        "role": role,
        "status": status,
        "display_name": user_id,
        "organization_context": ctx,
    }


def _env_store(tmp_path: Path, monkeypatch) -> Store:
    monkeypatch.setenv("PAPERGUARD_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("PAPERGUARD_DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.delenv("PAPERGUARD_SERVER_LAYOUT", raising=False)
    store = Store(tmp_path / "test.db")
    # Seed school & sibling colleges for operating-unit tests.
    for unit in (
        OrganizationUnit(id="org-a", name="学校A", type="school"),
        OrganizationUnit(id="ou-a1", name="学院A1", type="college", parent_id="org-a"),
        OrganizationUnit(id="ou-a2", name="学院A2", type="college", parent_id="org-a"),
        OrganizationUnit(id="org-b", name="学校B", type="school"),
    ):
        store.save_organization_unit(unit)
    return store


def _client_for(store: Store, user: dict[str, Any]):
    return _override_deps({
        templates_api.get_store: lambda: store,
        auth.get_store: lambda: store,
        auth.current_user: lambda: dict(user),
    })


def test_enqueue_rejects_invalid_files_and_student(tmp_path: Path, monkeypatch):
    store = _env_store(tmp_path, monkeypatch)
    admin_a = _make_user("admin-a", "admin", org_id="org-a")
    student = _make_user("stu-1", "student", org_id="org-a")
    client = TestClient(app)

    # Student gets 403 on all import-job & gap-radar routes.
    with _client_for(store, student):
        r1 = client.post(
            "/api/templates/import-jobs",
            files={"file": ("t.docx", _make_docx_bytes(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
        )
        assert r1.status_code == 403
        r2 = client.get("/api/templates/import-jobs/tpljob_abcdef123456")
        assert r2.status_code == 403
        r3 = client.post("/api/templates/import-jobs/tpljob_abcdef123456/retry")
        assert r3.status_code == 403
        r4 = client.get("/api/templates/capability-gaps")
        assert r4.status_code == 403

    # Non-docx and corrupt zip rejected fail-closed.
    with _client_for(store, admin_a):
        bad_ext = client.post(
            "/api/templates/import-jobs",
            files={"file": ("evil.txt", b"hello", "text/plain")},
        )
        assert bad_ext.status_code == 400

        bad_zip = client.post(
            "/api/templates/import-jobs",
            files={"file": ("corrupt.docx", b"not-a-real-zip", "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
        )
        assert bad_zip.status_code == 422

        ok = client.post(
            "/api/templates/import-jobs",
            files={"file": ("valid.docx", _make_docx_bytes(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
        )
        assert ok.status_code == 202
        body = ok.json()
        assert body["job_id"].startswith("tpljob-")
        assert body["status"] == "queued"
        assert body["stage"] == "queued"
        assert body["progress_pct"] == 0
        assert body["poll_url"] == f"/api/templates/import-jobs/{body['job_id']}"
        assert body["created_at"]
        jobs = store.list_jobs(job_type=tij.TEMPLATE_IMPORT_JOB_TYPE)
        assert len(jobs) == 1
        assert jobs[0]["id"] == body["job_id"]


def test_worker_end_to_end_and_confirm_preserves_sandbox_summary(tmp_path: Path, monkeypatch):
    store = _env_store(tmp_path, monkeypatch)
    # Platform admin (no restricting org) can confirm candidates seamlessly.
    admin = _make_user("admin-plat", "admin")
    store.save_user({
        **admin,
        "password_hash": "x", "salt": "y", "created_at": "2026-12-21T00:00:00+00:00",
    })
    client = TestClient(app)

    with _client_for(store, admin):
        enq = client.post(
            "/api/templates/import-jobs",
            files={"file": ("clean_master.docx", _make_docx_bytes(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
            data={"run_sandbox": "true", "enable_visual_assist": "true"},
        )
        assert enq.status_code == 202
        job_id = enq.json()["job_id"]

        worker_result = run_once(store)
        assert job_id in worker_result["template_imports"]["succeeded"]

        polled = client.get(f"/api/templates/import-jobs/{job_id}")
        assert polled.status_code == 200
        data = polled.json()
        assert data["status"] == "succeeded"
        assert data["stage"] == "succeeded"
        assert data["progress_pct"] == 100
        assert data["candidate_id"]
        assert data["parse_result"]["candidate_id"] == data["candidate_id"]
        assert data["sandbox_report"]["repair_status"] == "clean_initial"
        assert data["sandbox_report"]["layout_verification"] == "skipped_no_runner"
        assert data["page_visual_assist"]["status"] == "unavailable_no_renderer"
        assert isinstance(data["gap_entries"], list)
        assert data["error"] is None
        assert data["retryable"] is False

        # Candidate returned in parse_result confirms cleanly via POST /api/templates/parse/confirm!
        # Wait: ensure admission_assessment has no unexpected blockers before confirming.
        parse_result = data["parse_result"]
        assert parse_result["definition"]["extensions"]["sandbox_summary"]["repair_status"] == "clean_initial"
        if not parse_result["admission_assessment"].get("blockers"):
            confirm = client.post("/api/templates/parse/confirm", json=parse_result)
            assert confirm.status_code == 200, confirm.text
            confirmed_body = confirm.json()
            assert confirmed_body["status"] == "confirmed"
            assert confirmed_body["definition"]["extensions"]["sandbox_summary"]["repair_status"] == "clean_initial"


def test_async_import_with_spec_file_runs_dual_source_conflicts(tmp_path: Path, monkeypatch):
    store = _env_store(tmp_path, monkeypatch)
    admin = _make_user("admin-a", "admin", org_id="org-a")
    client = TestClient(app)

    spec_text = "封面要求包含：学院、专业、密级、指导教师。正文不少于 10000 字。".encode("utf-8")
    with _client_for(store, admin):
        enq = client.post(
            "/api/templates/import-jobs",
            files={
                "file": ("master.docx", _make_docx_bytes(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
                "spec_file": ("spec.txt", spec_text, "text/plain"),
            },
            data={"run_sandbox": "false"},
        )
        assert enq.status_code == 202
        job_id = enq.json()["job_id"]
        res = tij.consume_template_import_jobs(store, consumer_id="test-worker")
        assert job_id in res["succeeded"]

        data = client.get(f"/api/templates/import-jobs/{job_id}").json()
        assert data["status"] == "succeeded"
        ext = data["parse_result"]["definition"]["extensions"]
        assert ext["spec_source"]["ext"] == ".txt"
        conflict_codes = [c["code"] for c in ext["spec_vs_master_conflicts"]]
        assert any("密级" in code or "word_count" in code for code in conflict_codes)
        assert any(g["gap_code"] == "dual_source_conflict" for g in data["gap_entries"])


def test_failed_job_retry_and_conflict_on_succeeded(tmp_path: Path, monkeypatch):
    store = _env_store(tmp_path, monkeypatch)
    admin = _make_user("admin-a", "admin", org_id="org-a")
    client = TestClient(app)

    with _client_for(store, admin):
        enq = client.post(
            "/api/templates/import-jobs",
            files={"file": ("master.docx", _make_docx_bytes(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
        )
        assert enq.status_code == 202
        job_id = enq.json()["job_id"]

        # Inject a transient failure inside run_template_import_job.
        def boom(*args, **kwargs):
            raise RuntimeError("transient disk error /secret/path/foo")

        monkeypatch.setattr(tij, "parse_template_candidate", boom)
        first = tij.consume_template_import_jobs(store, consumer_id="test-worker")
        assert len(first["failed"]) == 1

        # Manually park job state to 'failed' so manual retry endpoint is exercised directly.
        with store.workflow_transaction() as conn:
            conn.execute("UPDATE jobs SET state = 'failed', attempt_count = 3 WHERE id = ?", (job_id,))

        failed_data = client.get(f"/api/templates/import-jobs/{job_id}").json()
        assert failed_data["status"] == "failed"
        assert failed_data["retryable"] is True
        assert failed_data["error"]["code"] == "WORKER_EXECUTION_ERROR"
        assert "/secret/path" not in json.dumps(failed_data["error"])

        retry = client.post(f"/api/templates/import-jobs/{job_id}/retry")
        assert retry.status_code == 200
        assert retry.json()["status"] == "queued"

        # Restore parser and complete retry cleanly.
        from app.services.template_engine import parse_docx_template as real_parse
        monkeypatch.setattr(tij, "parse_template_candidate", real_parse)
        second = tij.consume_template_import_jobs(store, consumer_id="test-worker")
        assert job_id in second["succeeded"]

        # Retrying a succeeded job MUST fail closed with 409.
        bad_retry = client.post(f"/api/templates/import-jobs/{job_id}/retry")
        assert bad_retry.status_code == 409


def test_cross_tenant_and_operating_unit_isolation(tmp_path: Path, monkeypatch):
    store = _env_store(tmp_path, monkeypatch)
    admin_a = _make_user("admin-a", "admin", org_id="org-a")
    admin_b = _make_user("admin-b", "admin", org_id="org-b")
    ou_a1 = _make_user("college-a1", "college_admin", org_id="org-a", college_id="ou-a1")
    ou_a2 = _make_user("college-a2", "college_admin", org_id="org-a", college_id="ou-a2")
    client = TestClient(app)

    # Create job under Org A / College A1.
    with _client_for(store, ou_a1):
        enq = client.post(
            "/api/templates/import-jobs",
            files={"file": ("a1.docx", _make_docx_bytes(include_omml=True), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
            data={"run_sandbox": "false"},
        )
        assert enq.status_code == 202
        job_a1 = enq.json()["job_id"]
    tij.consume_template_import_jobs(store, consumer_id="test-worker")

    # Org B admin cannot read or retry Org A's job (404), and cannot query Org A's gaps (403).
    with _client_for(store, admin_b):
        assert client.get(f"/api/templates/import-jobs/{job_a1}").status_code == 404
        assert client.post(f"/api/templates/import-jobs/{job_a1}/retry").status_code == 404
        gaps_b = client.get("/api/templates/capability-gaps")
        assert gaps_b.status_code == 200
        assert gaps_b.json()["summary"]["total_imports_analyzed"] == 0
        assert client.get("/api/templates/capability-gaps?org_id=org-a").status_code == 403

    # Sibling College A2 cannot see College A1's job or gaps!
    with _client_for(store, ou_a2):
        assert client.get(f"/api/templates/import-jobs/{job_a1}").status_code == 404
        gaps_a2 = client.get("/api/templates/capability-gaps")
        assert gaps_a2.status_code == 200
        assert gaps_a2.json()["summary"]["total_imports_analyzed"] == 0
        assert client.get("/api/templates/capability-gaps?operating_unit_id=ou-a1").status_code == 403

    # College A1 and School A admin DO see College A1's gaps.
    with _client_for(store, ou_a1):
        gaps_a1 = client.get("/api/templates/capability-gaps").json()
        assert gaps_a1["summary"]["total_imports_analyzed"] == 1
    with _client_for(store, admin_a):
        gaps_a = client.get("/api/templates/capability-gaps").json()
        assert gaps_a["summary"]["total_imports_analyzed"] == 1


def test_teacher_can_only_read_and_retry_owned_job_within_operating_unit(tmp_path: Path, monkeypatch):
    store = _env_store(tmp_path, monkeypatch)
    owner = _make_user("teacher-owner", "teacher", org_id="org-a", college_id="ou-a1")
    peer = _make_user("teacher-peer", "teacher", org_id="org-a", college_id="ou-a1")
    college_admin = _make_user("college-admin-a1", "college_admin", org_id="org-a", college_id="ou-a1")
    client = TestClient(app)

    with _client_for(store, owner):
        enq = client.post(
            "/api/templates/import-jobs",
            files={"file": ("teacher.docx", _make_docx_bytes(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
            data={"run_sandbox": "false"},
        )
        assert enq.status_code == 202
        job_id = enq.json()["job_id"]

    record = store.get_workflow_record(tij.TEMPLATE_IMPORT_JOB_RECORD_KIND, job_id)
    record.update({"status": "failed", "stage": "failed", "retryable": True})
    store.save_workflow_record(tij.TEMPLATE_IMPORT_JOB_RECORD_KIND, record)
    with store.workflow_transaction() as conn:
        conn.execute("UPDATE jobs SET state = 'failed', attempt_count = max_attempts WHERE id = ?", (job_id,))

    with _client_for(store, peer):
        assert client.get(f"/api/templates/import-jobs/{job_id}").status_code == 404
        assert client.post(f"/api/templates/import-jobs/{job_id}/retry").status_code == 404

    with _client_for(store, college_admin):
        assert client.get(f"/api/templates/import-jobs/{job_id}").status_code == 200

    with _client_for(store, owner):
        assert client.get(f"/api/templates/import-jobs/{job_id}").status_code == 200
        assert client.post(f"/api/templates/import-jobs/{job_id}/retry").status_code == 200


@pytest.mark.parametrize("terminal_failure", [False, True])
@pytest.mark.parametrize("cleanup_errors", [1, 2])
def test_terminal_job_status_survives_staged_upload_cleanup_error(tmp_path: Path, monkeypatch, terminal_failure: bool, cleanup_errors: int):
    store = _env_store(tmp_path, monkeypatch)
    admin = _make_user("admin-a", "admin", org_id="org-a")
    client = TestClient(app)
    real_rmtree = tij.shutil.rmtree
    with _client_for(store, admin):
        enq = client.post(
            "/api/templates/import-jobs",
            files={"file": ("cleanup.docx", _make_docx_bytes(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
            data={"run_sandbox": "false"},
        )
        assert enq.status_code == 202
        job_id = enq.json()["job_id"]
        stage_dir = tij._job_stage_dir(job_id)

        if terminal_failure:
            record = store.get_workflow_record(tij.TEMPLATE_IMPORT_JOB_RECORD_KIND, job_id)
            record["manual_retry_count"] = tij.MAX_MANUAL_RETRIES
            store.save_workflow_record(tij.TEMPLATE_IMPORT_JOB_RECORD_KIND, record)

            def fail_import(*args, **kwargs):
                raise RuntimeError("terminal import failure")

            monkeypatch.setattr(tij, "parse_template_candidate", fail_import)

        remaining_errors = cleanup_errors

        def fail_staged_cleanup(path, *args, **kwargs):
            nonlocal remaining_errors
            if Path(path) == stage_dir and remaining_errors:
                remaining_errors -= 1
                raise OSError("temporary cleanup failure")
            return real_rmtree(path, *args, **kwargs)

        monkeypatch.setattr(tij.shutil, "rmtree", fail_staged_cleanup)
        result = tij.consume_template_import_jobs(store, consumer_id="test-worker")
        if terminal_failure:
            assert len(result["failed"]) == 1
            assert store.get_job(job_id)["state"] == "failed"
        else:
            assert job_id in result["succeeded"]
            assert store.get_job(job_id)["state"] == "succeeded"
        assert stage_dir.exists() is (cleanup_errors == 2)

        if cleanup_errors == 2:
            monkeypatch.setattr(tij.shutil, "rmtree", real_rmtree)
            tij._cleanup_staged_inputs(job_id)
            assert not stage_dir.exists()


def test_capability_gap_radar_ranking_filters_and_pii_free(tmp_path: Path, monkeypatch):
    store = _env_store(tmp_path, monkeypatch)
    admin = _make_user("admin-a", "admin", org_id="org-a")
    scope = tij.extract_actor_scope(admin)
    client = TestClient(app)

    pii_markers = ["张三测试", "13800138000", "student2027@example.edu", "秘密论文题目XYZ"]

    # Record synthetic gaps directly for deterministic ranking verification.
    tij.record_capability_gaps(
        store,
        scope=scope,
        source_ref_id="cand-1",
        gap_entries=[
            GapRadarEntry(gap_code="source_equation_omml", category="object", severity="blocker", occurrences=2, remediation_hint="Clean OMML.", source="fact_bundle"),
            GapRadarEntry(gap_code="toc_field_missing", category="toc", severity="info", occurrences=1, remediation_hint="Add TOC.", source="fact_bundle"),
        ],
    )
    tij.record_capability_gaps(
        store,
        scope=scope,
        source_ref_id="cand-2",
        gap_entries=[
            GapRadarEntry(gap_code="source_equation_omml", category="object", severity="blocker", occurrences=3, remediation_hint="Clean OMML.", source="fact_bundle"),
            GapRadarEntry(gap_code="cover_table", category="cover", severity="warning", occurrences=1, remediation_hint="Check cover.", source="admission"),
        ],
    )

    # Also upload a PII-laden template through the real import-job pipeline.
    with _client_for(store, admin):
        enq = client.post(
            "/api/templates/import-jobs",
            files={"file": ("张三测试_秘密论文题目XYZ.docx", _make_docx_bytes(include_omml=True, include_pii=True), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
            data={"run_sandbox": "false"},
        )
        assert enq.status_code == 202
        tij.consume_template_import_jobs(store, consumer_id="test-worker")

        resp = client.get("/api/templates/capability-gaps?days=30&limit=50")
        assert resp.status_code == 200
        payload = resp.json()
        assert payload["scope"] == {"org_id": "org-a", "operating_unit_id": None, "days": 30}
        assert payload["summary"]["total_imports_analyzed"] == 3
        assert payload["summary"]["imports_with_blockers"] >= 2
        assert payload["items"][0]["gap_code"] == "source_equation_omml"
        assert payload["items"][0]["severity"] == "blocker"
        assert payload["items"][0]["affected_templates"] == 3

        # Category & severity filters
        only_toc = client.get("/api/templates/capability-gaps?category=toc").json()
        assert all(i["category"] == "toc" for i in only_toc["items"])
        only_blockers = client.get("/api/templates/capability-gaps?severity=blocker").json()
        assert all(i["severity"] == "blocker" for i in only_blockers["items"])

        # Strict PII-free verification across full JSON payload.
        serialized = json.dumps(payload, ensure_ascii=False)
        for marker in pii_markers:
            assert marker not in serialized


def test_sync_parse_backward_compatible_and_records_gaps(tmp_path: Path, monkeypatch):
    store = _env_store(tmp_path, monkeypatch)
    admin = _make_user("admin-a", "admin", org_id="org-a")
    client = TestClient(app)

    with _client_for(store, admin):
        resp = client.post(
            "/api/templates/parse",
            files={"file": ("legacy_sync.docx", _make_docx_bytes(include_omml=True), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
        )
        assert resp.status_code == 200, resp.text
        cand = resp.json()
        assert cand["candidate_id"].startswith("tplcand-")
        assert cand["definition"]["extensions"]["spec_source"] is None

        gaps = client.get("/api/templates/capability-gaps").json()
        assert gaps["summary"]["total_imports_analyzed"] == 1
        assert any(i["gap_code"] == "source_equation_omml" for i in gaps["items"])


def test_staging_dir_cleaned_on_success_and_preserved_only_while_retryable(tmp_path: Path, monkeypatch):
    store = _env_store(tmp_path, monkeypatch)
    admin = _make_user("admin-a", "admin", org_id="org-a")
    client = TestClient(app)

    # 1. Success cleans up per-job staging dir immediately.
    with _client_for(store, admin):
        enq = client.post(
            "/api/templates/import-jobs",
            files={"file": ("ok.docx", _make_docx_bytes(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
            data={"run_sandbox": "false"},
        )
        assert enq.status_code == 202
        ok_job_id = enq.json()["job_id"]
        ok_stage = tij._job_stage_dir(ok_job_id)
        assert ok_stage.is_dir() and (ok_stage / "source.docx").is_file()

        res = tij.consume_template_import_jobs(store, consumer_id="test-worker")
        assert ok_job_id in res["succeeded"]
        assert not ok_stage.exists()

    # 2. Retryable failure preserves staging dir, retry succeeds and then cleans it.
    with _client_for(store, admin):
        enq = client.post(
            "/api/templates/import-jobs",
            files={"file": ("retry.docx", _make_docx_bytes(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
            data={"run_sandbox": "false"},
        )
        assert enq.status_code == 202
        r_job_id = enq.json()["job_id"]
        r_stage = tij._job_stage_dir(r_job_id)

        def boom(*args, **kwargs):
            raise RuntimeError("transient error")

        monkeypatch.setattr(tij, "parse_template_candidate", boom)
        tij.consume_template_import_jobs(store, consumer_id="test-worker")
        assert r_stage.is_dir() and (r_stage / "source.docx").is_file()

        with store.workflow_transaction() as conn:
            conn.execute("UPDATE jobs SET state = 'failed', attempt_count = 3 WHERE id = ?", (r_job_id,))

        retry = client.post(f"/api/templates/import-jobs/{r_job_id}/retry")
        assert retry.status_code == 200

        from app.services.template_engine import parse_docx_template as real_parse
        monkeypatch.setattr(tij, "parse_template_candidate", real_parse)
        second = tij.consume_template_import_jobs(store, consumer_id="test-worker")
        assert r_job_id in second["succeeded"]
        assert not r_stage.exists()

    # 3. Exhausted manual retry budget is terminal: cleans staging dir & /retry returns 409.
    with _client_for(store, admin):
        enq = client.post(
            "/api/templates/import-jobs",
            files={"file": ("exhausted.docx", _make_docx_bytes(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
            data={"run_sandbox": "false"},
        )
        assert enq.status_code == 202
        e_job_id = enq.json()["job_id"]
        e_stage = tij._job_stage_dir(e_job_id)
        rec = store.get_workflow_record(tij.TEMPLATE_IMPORT_JOB_RECORD_KIND, e_job_id)
        rec["manual_retry_count"] = tij.MAX_MANUAL_RETRIES
        store.save_workflow_record(tij.TEMPLATE_IMPORT_JOB_RECORD_KIND, rec)

        monkeypatch.setattr(tij, "parse_template_candidate", boom)
        tij.consume_template_import_jobs(store, consumer_id="test-worker")
        assert not e_stage.exists()
        assert store.get_job(e_job_id)["state"] == "failed"
        failed_data = client.get(f"/api/templates/import-jobs/{e_job_id}").json()
        assert failed_data["retryable"] is False
        assert client.post(f"/api/templates/import-jobs/{e_job_id}/retry").status_code == 409


def test_stale_staging_dir_cleanup_preserves_recent_dirs(tmp_path: Path, monkeypatch):
    import os
    import time

    _env_store(tmp_path, monkeypatch)
    old_job = "tpljob-stale000001"
    fresh_job = "tpljob-fresh000002"
    old_dir = tij._job_stage_dir(old_job)
    fresh_dir = tij._job_stage_dir(fresh_job)
    old_dir.mkdir(parents=True)
    fresh_dir.mkdir(parents=True)
    (old_dir / "source.docx").write_bytes(b"old")
    (fresh_dir / "source.docx").write_bytes(b"fresh")

    expired_ts = time.time() - (tij.STALE_STAGING_TTL_SECONDS + 3600)
    os.utime(old_dir, (expired_ts, expired_ts))

    removed = tij.cleanup_stale_staging_dirs()
    assert removed == 1
    assert not old_dir.exists()
    assert fresh_dir.exists()


def test_general_document_platform_flag_gates_all_four_routes_and_worker(tmp_path: Path, monkeypatch):
    store = _env_store(tmp_path, monkeypatch)
    admin = _make_user("admin-a", "admin", org_id="org-a")
    client = TestClient(app)

    # Enqueue one job while flag is enabled, then disable flag before worker runs.
    with _client_for(store, admin):
        enq = client.post(
            "/api/templates/import-jobs",
            files={"file": ("gated.docx", _make_docx_bytes(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
            data={"run_sandbox": "false"},
        )
        assert enq.status_code == 202
        job_id = enq.json()["job_id"]
        stage_dir = tij._job_stage_dir(job_id)
        assert stage_dir.is_dir()

    monkeypatch.setenv("PAPERGUARD_FEATURE_GENERAL_DOCUMENT_PLATFORM", "0")

    # All 4 routes must fail closed (404 from require_general_document_platform).
    with _client_for(store, admin):
        assert client.post(
            "/api/templates/import-jobs",
            files={"file": ("blocked.docx", _make_docx_bytes(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
        ).status_code == 404
        assert client.get(f"/api/templates/import-jobs/{job_id}").status_code == 404
        assert client.post(f"/api/templates/import-jobs/{job_id}/retry").status_code == 404
        assert client.get("/api/templates/capability-gaps").status_code == 404

    # Worker must fail closed terminally and immediately wipe staged uploads.
    res = tij.consume_template_import_jobs(store, consumer_id="test-worker")
    assert len(res["failed"]) == 1
    assert res["failed"][0]["error"] == "PLATFORM_FEATURE_DISABLED"
    assert not stage_dir.exists()
    job_row = store.get_job(job_id)
    assert job_row["state"] == "failed"
    rec = store.get_workflow_record(tij.TEMPLATE_IMPORT_JOB_RECORD_KIND, job_id)
    assert rec["status"] == "failed"
    assert rec["retryable"] is False
    assert rec["error"]["code"] == "PLATFORM_FEATURE_DISABLED"


def test_failed_import_after_save_template_source_removes_orphan_source_and_retry_leaves_one(tmp_path: Path, monkeypatch):
    from app.services.template_source import template_source_dir

    tpl_dir = tmp_path / "templates"
    monkeypatch.setenv("PAPERGUARD_TEMPLATE_DIR", str(tpl_dir))
    store = _env_store(tmp_path, monkeypatch)
    admin = _make_user("admin-a", "admin", org_id="org-a")
    client = TestClient(app)

    with _client_for(store, admin):
        enq = client.post(
            "/api/templates/import-jobs",
            files={"file": ("orphan_check.docx", _make_docx_bytes(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
            data={"run_sandbox": "false"},
        )
        assert enq.status_code == 202
        job_id = enq.json()["job_id"]
        stage_dir = tij._job_stage_dir(job_id)

        real_save_candidate = tij.save_parsed_candidate
        def fail_persist(*args, **kwargs):
            raise RuntimeError("candidate write failed after save_template_source")

        monkeypatch.setattr(tij, "save_parsed_candidate", fail_persist)
        first = tij.consume_template_import_jobs(store, consumer_id="test-worker")
        assert len(first["failed"]) == 1
        # Zero orphan persisted source DOCX copies allowed on failed import, while staging stays for retry.
        assert list(template_source_dir().glob("*.docx")) == []
        assert stage_dir.is_dir() and (stage_dir / "source.docx").is_file()

        with store.workflow_transaction() as conn:
            conn.execute("UPDATE jobs SET state = 'failed', attempt_count = 3 WHERE id = ?", (job_id,))

        assert client.post(f"/api/templates/import-jobs/{job_id}/retry").status_code == 200
        monkeypatch.setattr(tij, "save_parsed_candidate", real_save_candidate)
        second = tij.consume_template_import_jobs(store, consumer_id="test-worker")
        assert job_id in second["succeeded"]
        # Exactly 1 persisted source DOCX remains and 0 staging files remain.
        assert len(list(template_source_dir().glob("*.docx"))) == 1
        assert not stage_dir.exists()


@pytest.mark.parametrize("mode", ["empty_persisted", "drifted_persisted"])
def test_worker_preserves_captured_tenant_and_org_context(tmp_path: Path, monkeypatch, mode: str):
    store = _env_store(tmp_path, monkeypatch)
    enqueue_actor = {
        "id": "teacher-tenant-a",
        "username": "teacher-tenant-a",
        "role": "teacher",
        "status": "active",
        "display_name": "Teacher A",
        "tenant_id": "tenant-A",
        "membership_id": "mem-a",
        "organization_context": {"school_id": "org-a", "college_id": "ou-a1"},
    }
    enq = tij.enqueue_template_import_job(
        store,
        manager=enqueue_actor,
        docx_bytes=_make_docx_bytes(include_omml=True),
        filename="tenant_a_template.docx",
        run_sandbox=False,
    )
    job_id = enq["job_id"]

    # Persist the user record with either empty scope or drifted tenant-B/org-b scope.
    store.save_user({
        "id": "teacher-tenant-a",
        "username": "teacher-tenant-a",
        "password_hash": "hash",
        "salt": "salt",
        "role": "teacher",
        "display_name": "Teacher A",
        "status": "active",
        "organization_context": (
            {}
            if mode == "empty_persisted"
            else {"school_id": "org-b", "college_id": "ou-b1", "tenant_id": "tenant-B"}
        ),
        "created_at": "2026-12-21T00:00:00+00:00",
    })

    if mode == "drifted_persisted":
        persisted_snapshot = {
            "id": "teacher-tenant-a",
            "username": "teacher-tenant-a",
            "role": "teacher",
            "status": "active",
            "tenant_id": "tenant-B",
            "membership_id": "mem-b",
            "organization_context": {"school_id": "org-b", "college_id": "ou-b1", "tenant_id": "tenant-B"},
        }
        original_snapshot = {
            **persisted_snapshot,
            "organization_context": dict(persisted_snapshot["organization_context"]),
        }
        monkeypatch.setattr(store, "get_user", lambda uid: persisted_snapshot if uid == "teacher-tenant-a" else None)
    else:
        persisted_snapshot = None
        original_snapshot = None

    observed_compile_users: list[dict[str, Any]] = []
    real_compile = templates_api._run_semantic_compile

    def spy_compile(docx_bytes, s, manager, **kwargs):
        observed_compile_users.append(dict(manager))
        return real_compile(docx_bytes, s, manager, **kwargs)

    observed_persist_users: list[dict[str, Any]] = []
    real_save_candidate = tij.save_parsed_candidate

    def spy_save_candidate(s, kind, candidate, manager):
        observed_persist_users.append(dict(manager))
        return real_save_candidate(s, kind, candidate, manager)

    monkeypatch.setattr(templates_api, "_run_semantic_compile", spy_compile)
    monkeypatch.setattr(tij, "save_parsed_candidate", spy_save_candidate)

    result = tij.run_template_import_job(store, job_id)
    assert result["status"] == "succeeded"
    candidate_id = result["candidate_id"]

    # Both semantic compilation and candidate persistence must see tenant-A & org-a/ou-a1.
    assert len(observed_compile_users) == 1
    assert len(observed_persist_users) == 1
    for seen in (observed_compile_users[0], observed_persist_users[0]):
        assert seen["tenant_id"] == "tenant-A"
        assert seen["membership_id"] == "mem-a"
        assert seen["organization_context"] == {
            "school_id": "org-a",
            "college_id": "ou-a1",
            "tenant_id": "tenant-A",
        }

    # Cached/returned persisted user dict must never be mutated in place.
    if persisted_snapshot is not None:
        assert persisted_snapshot == original_snapshot

    # Persisted candidate and recorded capability gap must stay strictly scoped to tenant-A/org-a/ou-a1.
    cand_rec = store.get_workflow_record(tij.TEMPLATE_CANDIDATE_KIND, candidate_id)
    assert cand_rec is not None
    assert cand_rec["organization_context"] == {
        "school_id": "org-a",
        "college_id": "ou-a1",
        "tenant_id": "tenant-A",
    }
    gap_rec = store.get_workflow_record(tij.TEMPLATE_CAPABILITY_GAP_KIND, f"gap-{candidate_id}")
    assert gap_rec is not None
    assert gap_rec["tenant_id"] == "tenant-A"
    assert gap_rec["org_id"] == "org-a"
    assert gap_rec["operating_unit_id"] == "ou-a1"
    assert gap_rec["organization_context"] == {
        "school_id": "org-a",
        "college_id": "ou-a1",
        "tenant_id": "tenant-A",
    }


def test_worker_overrides_drifted_tenant_even_for_org_only_job(tmp_path: Path, monkeypatch):
    store = _env_store(tmp_path, monkeypatch)
    enqueue_actor = {
        "id": "teacher-org-a",
        "username": "teacher-org-a",
        "role": "teacher",
        "status": "active",
        "display_name": "Teacher Org A",
        "organization_context": {"school_id": "org-a", "college_id": "ou-a1"},
    }
    enq = tij.enqueue_template_import_job(
        store,
        manager=enqueue_actor,
        docx_bytes=_make_docx_bytes(include_omml=True),
        filename="org_a_only.docx",
        run_sandbox=False,
    )
    job_id = enq["job_id"]

    # Simulate persisted user later joining tenant-B/org-b.
    monkeypatch.setattr(
        store,
        "get_user",
        lambda uid: {
            "id": "teacher-org-a",
            "username": "teacher-org-a",
            "role": "teacher",
            "status": "active",
            "tenant_id": "tenant-B",
            "membership_id": "mem-b",
            "organization_context": {"school_id": "org-b", "college_id": "ou-b1", "tenant_id": "tenant-B"},
        } if uid == "teacher-org-a" else None,
    )

    seen_users: list[dict[str, Any]] = []
    real_compile = templates_api._run_semantic_compile

    def spy_compile(docx_bytes, s, manager, **kwargs):
        seen_users.append(dict(manager))
        return real_compile(docx_bytes, s, manager, **kwargs)

    monkeypatch.setattr(templates_api, "_run_semantic_compile", spy_compile)

    result = tij.run_template_import_job(store, job_id)
    assert result["status"] == "succeeded"
    assert len(seen_users) == 1
    assert seen_users[0]["tenant_id"] == ""
    assert "membership_id" not in seen_users[0]
    assert seen_users[0]["organization_context"] == {"school_id": "org-a", "college_id": "ou-a1"}

    cand_rec = store.get_workflow_record(tij.TEMPLATE_CANDIDATE_KIND, result["candidate_id"])
    assert cand_rec is not None
    assert cand_rec["organization_context"] == {"school_id": "org-a", "college_id": "ou-a1"}


def test_compact_sandbox_summary_is_idempotent_without_mutating_input():
    raw_report = {
        "repair_status": "clean_initial",
        "rounds_executed": 0,
        "initial_blocking_count": 0,
        "final_blocking_count": 0,
        "layout_verification": "verified",
        "requires_teacher_confirmation": False,
        "final_scenarios": [
            {
                "scenario": "normal",
                "status": "pass",
                "passed_count": 2105,
                "failed_count": 0,
                "layout_verification": "verified",
                "extra_private": "ignored",
            },
            {
                "scenario": "stress",
                "status": "pass",
                "passed_count": 3820,
                "failed_count": 0,
                "layout_verification": "verified",
            },
            {
                "scenario": "dynamic_edit",
                "status": "pass",
                "passed_count": 2328,
                "failed_count": 0,
                "layout_verification": "verified",
            },
        ],
    }
    first = tij.compact_sandbox_summary(raw_report)
    assert first is not None
    assert len(first["scenarios"]) == 3
    snapshot = copy.deepcopy(first)
    second = tij.compact_sandbox_summary(first)
    assert second == first
    assert second is not first
    assert second["scenarios"] is not first["scenarios"]
    assert first == snapshot


def test_import_job_writing_profile_confirm_publish_roundtrip_preserves_sandbox_summary(
    tmp_path: Path, monkeypatch
):
    from app.services.source_template_profile import digest

    store = _env_store(tmp_path, monkeypatch)
    admin = _make_user("admin-roundtrip", "admin")
    store.save_user({
        **admin,
        "password_hash": "x", "salt": "y", "created_at": "2026-12-23T00:00:00+00:00",
    })
    client = TestClient(app)

    with _client_for(store, admin):
        fixture_bytes = (
            Path(__file__).resolve().parent / "fixtures" / "templates" / "admissible.docx"
        ).read_bytes()
        enq = client.post(
            "/api/templates/import-jobs",
            files={
                "file": (
                    "admissible.docx",
                    fixture_bytes,
                    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                )
            },
            data={"run_sandbox": "true", "enable_visual_assist": "false"},
        )
        assert enq.status_code == 202, enq.text
        job_id = enq.json()["job_id"]

        worker_result = run_once(store)
        assert job_id in worker_result["template_imports"]["succeeded"]

        polled = client.get(f"/api/templates/import-jobs/{job_id}")
        assert polled.status_code == 200, polled.text
        data = polled.json()
        parse_result = data["parse_result"]
        original_summary = parse_result["definition"]["extensions"]["sandbox_summary"]
        assert original_summary["scenarios"], "expected populated sandbox_summary.scenarios"
        assert not parse_result["admission_assessment"].get("blockers")

        # 1. Preview then non-preview writing-profile preparation
        spec_sha = (
            (parse_result["definition"]["extensions"].get("writing_specification") or {}).get(
                "specification_sha256"
            )
            or ""
        )
        preview = client.post(
            "/api/templates/parse/writing-profile",
            json={
                "candidate": parse_result,
                "confirmation": {"expected_specification_sha256": spec_sha},
                "preview_only": True,
            },
        )
        assert preview.status_code == 200, preview.text
        preview_cand = preview.json()["candidate"]

        # Simulate JS integral float -> int round-trip before non-preview call
        js_cand = json.loads(json.dumps(preview_cand))
        prepared = client.post(
            "/api/templates/parse/writing-profile",
            json={
                "candidate": js_cand,
                "confirmation": {
                    "expected_specification_sha256": spec_sha,
                    "accept_recommended": True,
                    "accept_new_object_defaults": True,
                    "remove_template_instructions": True,
                },
                "preview_only": False,
            },
        )
        assert prepared.status_code == 200, prepared.text
        prepared_cand = prepared.json()["candidate"]
        assert prepared_cand["definition"]["extensions"]["sandbox_summary"] == original_summary

        # 2. Confirm with client omitting/tampering sandbox_summary
        tampered_cand = copy.deepcopy(prepared_cand)
        tampered_cand["definition"]["extensions"]["sandbox_summary"] = {
            "repair_status": "tampered",
            "scenarios": [],
        }
        confirm = client.post("/api/templates/parse/confirm", json=tampered_cand)
        assert confirm.status_code == 200, confirm.text
        confirmed = confirm.json()
        assert confirmed["status"] == "confirmed"
        assert confirmed["definition"]["extensions"]["sandbox_summary"] == original_summary

        rec = store.get_workflow_record(tij.TEMPLATE_CANDIDATE_KIND, confirmed["candidate_id"])
        assert rec is not None
        evidence = rec["prepared_trial_evidence"]
        assert evidence["candidate_definition_sha256"] == digest(confirmed["definition"])

        # 3. Publish succeeds (HTTP 200) instead of 409
        publish = client.post(
            "/api/templates/parse/publish",
            json={"candidate_id": confirmed["candidate_id"]},
        )
        assert publish.status_code == 200, publish.text
        published = publish.json()
        assert published["template"]["id"] == confirmed["template_id"]

        # 4. Confirmed candidate cannot be re-prepared even if client sends stale status
        stale_cand = copy.deepcopy(prepared_cand)
        stale_cand["status"] = "needs_confirmation"
        rejected = client.post(
            "/api/templates/parse/writing-profile",
            json={
                "candidate": stale_cand,
                "confirmation": {"expected_specification_sha256": spec_sha},
                "preview_only": True,
            },
        )
        assert rejected.status_code == 409, rejected.text


def test_compact_sandbox_summary_handles_final_scenarios_without_repair_status():
    raw = {
        "final_scenarios": [
            {
                "scenario": "normal",
                "status": "pass",
                "passed_count": 10,
                "failed_count": 0,
                "extra_secret": "drop-me",
            }
        ]
    }
    compacted = tij.compact_sandbox_summary(raw)
    assert compacted is not None
    assert compacted["repair_status"] == "unrepaired"
    assert compacted["scenarios"] == [
        {
            "scenario": "normal",
            "status": "pass",
            "passed_count": 10,
            "failed_count": 0,
            "layout_verification": "skipped_no_runner",
        }
    ]
    assert "extra_secret" not in json.dumps(compacted)


@pytest.mark.parametrize("persisted_mode", ["dict", "explicit_none", "absent"])
def test_writing_profile_and_confirm_enforce_server_owned_sandbox_summary(
    tmp_path: Path, monkeypatch, persisted_mode: str
):
    from app.services.source_template_profile import digest

    store = _env_store(tmp_path, monkeypatch)
    admin = _make_user(f"admin-so-{persisted_mode}", "admin")
    store.save_user({
        **admin,
        "password_hash": "x", "salt": "y", "created_at": "2026-12-23T00:00:00+00:00",
    })
    client = TestClient(app)

    with _client_for(store, admin):
        fixture_bytes = (
            Path(__file__).resolve().parent / "fixtures" / "templates" / "admissible.docx"
        ).read_bytes()
        enq = client.post(
            "/api/templates/import-jobs",
            files={
                "file": (
                    "admissible.docx",
                    fixture_bytes,
                    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                )
            },
            data={"run_sandbox": "true", "enable_visual_assist": "false"},
        )
        assert enq.status_code == 202, enq.text
        job_id = enq.json()["job_id"]
        worker_result = run_once(store)
        assert job_id in worker_result["template_imports"]["succeeded"]

        parse_result = client.get(f"/api/templates/import-jobs/{job_id}").json()["parse_result"]
        cid = parse_result["candidate_id"]
        rec = store.get_workflow_record(tij.TEMPLATE_CANDIDATE_KIND, cid)
        assert rec is not None
        persisted_ext = rec["candidate"]["definition"]["extensions"]
        if persisted_mode == "dict":
            expected_present = True
            expected_summary = copy.deepcopy(persisted_ext["sandbox_summary"])
        elif persisted_mode == "explicit_none":
            expected_present = True
            expected_summary = None
            persisted_ext["sandbox_summary"] = None
            store.save_workflow_record(
                tij.TEMPLATE_CANDIDATE_KIND,
                rec,
                expected_revision=int(rec.get("revision", 0)),
            )
        else:
            expected_present = False
            expected_summary = None
            persisted_ext.pop("sandbox_summary", None)
            store.save_workflow_record(
                tij.TEMPLATE_CANDIDATE_KIND,
                rec,
                expected_revision=int(rec.get("revision", 0)),
            )

        spec_sha = (persisted_ext.get("writing_specification") or {}).get("specification_sha256") or ""

        # Client sends forged sandbox_summary into /parse/writing-profile (preview_only=False).
        forged = copy.deepcopy(parse_result)
        forged["definition"]["extensions"]["sandbox_summary"] = {
            "repair_status": "forged_by_client",
            "scenarios": [{"scenario": "fake", "status": "pass", "passed_count": 999}],
        }
        prepared = client.post(
            "/api/templates/parse/writing-profile",
            json={
                "candidate": forged,
                "confirmation": {
                    "expected_specification_sha256": spec_sha,
                    "accept_recommended": True,
                    "accept_new_object_defaults": True,
                    "remove_template_instructions": True,
                },
                "preview_only": False,
            },
        )
        assert prepared.status_code == 200, prepared.text
        prep_ext = prepared.json()["candidate"]["definition"]["extensions"]
        assert ("sandbox_summary" in prep_ext) is expected_present
        if expected_present:
            assert prep_ext["sandbox_summary"] == expected_summary

        # Client omits sandbox_summary completely when confirming.
        confirm_payload = copy.deepcopy(prepared.json()["candidate"])
        confirm_payload["definition"]["extensions"].pop("sandbox_summary", None)
        confirm = client.post("/api/templates/parse/confirm", json=confirm_payload)
        assert confirm.status_code == 200, confirm.text
        conf_ext = confirm.json()["definition"]["extensions"]
        assert ("sandbox_summary" in conf_ext) is expected_present
        if expected_present:
            assert conf_ext["sandbox_summary"] == expected_summary

        updated_rec = store.get_workflow_record(tij.TEMPLATE_CANDIDATE_KIND, cid)
        assert updated_rec is not None
        assert (
            updated_rec["prepared_trial_evidence"]["candidate_definition_sha256"]
            == digest(confirm.json()["definition"])
        )

        publish = client.post("/api/templates/parse/publish", json={"candidate_id": cid})
        assert publish.status_code == 200, publish.text
