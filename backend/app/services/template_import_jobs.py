"""Phase P2-2: Durable async ``template.import`` job lifecycle and tenant-scoped,
strictly PII-free capability gap radar.

Reuses the existing ``jobs`` table and ``workflow_records`` store with zero
SQLite schema migrations and zero new dependencies.
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Literal

from fastapi import HTTPException

from app.core.context import RequestContext
from app.core.feature_flags import general_document_platform_enabled
from app.core.extract.specification import extract_writing_specification, render_specification_markdown
from app.core.structured_logging import log_event
from app.db import Store, new_id
from app.domain.documents.schemas import TemplateAsset
from app.models.template import CoverBlock, MetaField, PaperTemplate
from app.models.writing_specification import WritingSpecification
from app.repositories.workflow_repository import WorkflowRepository
from app.services.access_service import visible_organization_ids
from app.services.document_assets import document_upload_dir
from app.services.document_candidates import TEMPLATE_CANDIDATE_KIND, save_parsed_candidate
from app.services.import_template import extract_section_tree, import_template_styles
from app.services.legacy_word import prepare_docx
from app.services.source_template_profile import ConfirmWritingProfile, paper_from_definition
from app.services.template_admission import assess_template_definition
from app.services.template_engine import TemplateParseCandidate, parse_docx_template as parse_template_candidate
from app.services.template_fact_bundle import build_template_fact_bundle
from app.services.template_sandbox_repair import (
    GapRadarEntry,
    SandboxRepairReport,
    extract_capability_gaps,
    run_template_sandbox_repair,
)
from app.services.template_source import (
    delete_template_source,
    resolve_template_source,
    save_template_source,
)
from app.services.upload_security import validate_docx_bytes

LOGGER = logging.getLogger("paperguard.template_import_jobs")

TEMPLATE_IMPORT_JOB_TYPE = "template.import"
TEMPLATE_IMPORT_JOB_RECORD_KIND = "template_import_job"
TEMPLATE_CAPABILITY_GAP_KIND = "template_capability_gap"

JOB_ID_RE = re.compile(r"^tpljob[-_][A-Za-z0-9_-]{6,64}$")
MAX_JOB_ATTEMPTS = 3
MAX_MANUAL_RETRIES = 3
STALE_STAGING_TTL_SECONDS = 24 * 3600

STAGE_META: dict[str, tuple[int, str]] = {
    "queued": (0, "已入队，等待后台处理"),
    "probing": (20, "正在探测母版包结构与事实节点"),
    "compiling_ir": (40, "正在编译语义结构并执行双源冲突分析"),
    "sandbox_trial": (65, "正在执行多场景沙盒试填"),
    "repair_round_1": (80, "正在执行第 1 轮受限自动修复"),
    "repair_round_2": (90, "正在执行第 2 轮受限自动修复"),
    "succeeded": (100, "已完成，等待教师确认"),
    "failed": (100, "处理失败"),
}

_ALLOWED_GAP_CATEGORIES = frozenset({
    "structure", "toc", "table", "pagination", "object",
    "cover", "caption", "reference", "layout", "other",
})
_ALLOWED_GAP_SEVERITIES = frozenset({"blocker", "warning", "info"})
_ALLOWED_GAP_SOURCES = frozenset({"fact_bundle", "admission", "dual_source", "sandbox", "repair"})
_SEVERITY_RANK = {"info": 0, "warning": 1, "blocker": 2}
_TEMPLATE_JOB_ROLES = frozenset({"admin", "platform_admin", "school_admin", "college_admin", "teacher"})
_SAFE_CODE_RE = re.compile(r"^[a-zA-Z0-9_.:-]{1,64}$")
_STATIC_ERROR_MESSAGES: dict[str, str] = {
    "INVALID_SOURCE_DOCX": "模板源文件缺失或已损坏，无法继续处理。",
    "STAGING_MISSING": "暂存的模板输入文件不存在或已过期，请重新上传。",
    "SPEC_EXTRACTION_FAILED": "可选规范文档读取失败，请确认文件格式后重试。",
    "PARSE_FAILED": "模板结构解析失败，请检查 Word 文件完整性后重试。",
    "WORKER_EXECUTION_ERROR": "后台处理遇到异常，请稍后重试或联系管理员。",
    "ADMISSION_FAILED": "模板准入评估失败，请检查文件结构后重试。",
    "PLATFORM_FEATURE_DISABLED": "通用文档平台尚未开放，后台导入任务已终止。",
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _staging_root() -> Path:
    root = document_upload_dir().parent / "template_import_jobs"
    root.mkdir(parents=True, exist_ok=True)
    return root.resolve()


def _job_stage_dir(job_id: str) -> Path:
    if not JOB_ID_RE.fullmatch(str(job_id or "")):
        raise ValueError("invalid job_id")
    root = _staging_root()
    target = (root / job_id).resolve()
    if root not in target.parents:
        raise ValueError("job staging path escapes root")
    return target


def _write_staged_inputs(
    job_id: str,
    docx_bytes: bytes,
    *,
    filename: str,
    spec_bytes: bytes | None = None,
    spec_filename: str = "",
) -> dict[str, Any]:
    """Persist validated upload bytes inside an isolated per-job staging dir."""
    stage_dir = _job_stage_dir(job_id)
    stage_dir.mkdir(parents=True, exist_ok=True)
    safe_name = Path(filename or "template.docx").name
    (stage_dir / "source.docx").write_bytes(docx_bytes)
    meta: dict[str, Any] = {
        "source_filename": safe_name,
        "source_sha256": hashlib.sha256(docx_bytes).hexdigest(),
        "source_size": len(docx_bytes),
        "has_spec": False,
        "spec_filename": "",
        "spec_sha256": "",
    }
    if spec_bytes is not None and spec_filename:
        safe_spec = Path(spec_filename).name
        (stage_dir / "spec.bin").write_bytes(spec_bytes)
        meta.update({
            "has_spec": True,
            "spec_filename": safe_spec,
            "spec_sha256": hashlib.sha256(spec_bytes).hexdigest(),
        })
    (stage_dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return meta


def _staged_inputs_valid(job_id: str, expected_sha256: str = "") -> bool:
    try:
        stage_dir = _job_stage_dir(job_id)
        source_path = stage_dir / "source.docx"
        if not source_path.is_file():
            return False
        if expected_sha256:
            actual = hashlib.sha256(source_path.read_bytes()).hexdigest()
            if actual != expected_sha256:
                return False
        return True
    except Exception:
        return False


def _cleanup_staged_inputs(job_id: str) -> None:
    try:
        stage_dir = _job_stage_dir(job_id)
        if stage_dir.exists() and not stage_dir.is_symlink():
            try:
                shutil.rmtree(stage_dir)
            except OSError:
                LOGGER.warning("retrying staged template import cleanup for job %s", job_id, exc_info=True)
                shutil.rmtree(stage_dir)
    except Exception:
        LOGGER.warning("failed to remove staged template import inputs for job %s", job_id, exc_info=True)


def cleanup_stale_staging_dirs(*, max_age_seconds: int = STALE_STAGING_TTL_SECONDS) -> int:
    """Remove abandoned staged upload directories older than ``max_age_seconds``."""
    removed = 0
    cutoff = time.time() - max(0, int(max_age_seconds))
    try:
        root = _staging_root()
        for entry in root.iterdir():
            if entry.is_symlink() or not entry.is_dir():
                continue
            if not JOB_ID_RE.fullmatch(entry.name):
                continue
            resolved = entry.resolve()
            if root not in resolved.parents:
                continue
            try:
                mtime = entry.stat().st_mtime
            except OSError:
                continue
            if mtime <= cutoff:
                shutil.rmtree(resolved, ignore_errors=True)
                removed += 1
    except Exception:
        LOGGER.warning("stale template_import_jobs staging sweep failed", exc_info=True)
    return removed


# ---------------------------------------------------------------------------
# Role & Tenant / Operating-Unit Scope Helpers (Fail-Closed)
# ---------------------------------------------------------------------------

def user_can_access_template_jobs(user: dict[str, Any]) -> bool:
    role = str(user.get("role") or "")
    if role not in _TEMPLATE_JOB_ROLES:
        return False
    if role == "teacher" and user.get("status") != "active":
        return False
    if role in {"admin", "platform_admin", "college_admin", "school_admin"} and user.get("status") not in {None, "", "active"}:
        return False
    return True


def extract_actor_scope(user: dict[str, Any]) -> dict[str, Any]:
    """Extract canonical org_id, operating_unit_id, and optional tenant_id."""
    raw_ctx = user.get("organization_context")
    ctx = copy.deepcopy(raw_ctx) if isinstance(raw_ctx, dict) else {}
    org_id = str(ctx.get("school_id") or ctx.get("org_id") or "").strip()
    operating_unit_id = str(
        ctx.get("operating_unit_id") or ctx.get("college_id") or ctx.get("major_id") or ""
    ).strip()
    tenant_id = str(user.get("tenant_id") or ctx.get("tenant_id") or "").strip()
    return {
        "org_id": org_id,
        "operating_unit_id": operating_unit_id,
        "tenant_id": tenant_id,
        "organization_context": ctx,
    }


def _captured_job_scope(record: dict[str, Any]) -> dict[str, Any]:
    """Return a deep-copied canonical tenant/org scope captured on a job record."""
    raw_ctx = record.get("organization_context")
    ctx = copy.deepcopy(raw_ctx) if isinstance(raw_ctx, dict) else {}
    org_id = str(record.get("org_id") or ctx.get("school_id") or ctx.get("org_id") or "").strip()
    operating_unit_id = str(
        record.get("operating_unit_id")
        or ctx.get("operating_unit_id")
        or ctx.get("college_id")
        or ctx.get("major_id")
        or ""
    ).strip()
    tenant_id = str(record.get("tenant_id") or ctx.get("tenant_id") or "").strip()
    if org_id and not str(ctx.get("school_id") or ctx.get("org_id") or "").strip():
        ctx["school_id"] = org_id
    if operating_unit_id and not str(
        ctx.get("operating_unit_id") or ctx.get("college_id") or ctx.get("major_id") or ""
    ).strip():
        ctx["operating_unit_id"] = operating_unit_id
    if tenant_id:
        ctx["tenant_id"] = tenant_id
    else:
        ctx.pop("tenant_id", None)
    return {
        "org_id": org_id,
        "operating_unit_id": operating_unit_id,
        "tenant_id": tenant_id,
        "organization_context": ctx,
    }


def is_platform_admin(user: dict[str, Any]) -> bool:
    role = str(user.get("role") or "")
    if role not in {"admin", "platform_admin"}:
        return False
    scope = extract_actor_scope(user)
    return not scope["org_id"] and not scope["operating_unit_id"] and not scope["tenant_id"]


def _operating_unit_visible(store: Store, user: dict[str, Any], target_ou: str) -> bool:
    actor_scope = extract_actor_scope(user)
    actor_ou = actor_scope["operating_unit_id"]
    if not actor_ou:
        return True
    if not target_ou:
        return False
    if target_ou == actor_ou:
        return True
    if user.get("role") == "college_admin":
        return target_ou in visible_organization_ids(store, user)
    return False


def record_in_actor_scope(store: Store, user: dict[str, Any], record: dict[str, Any]) -> bool:
    """Strict fail-closed org / operating-unit / tenant visibility check."""
    if not user_can_access_template_jobs(user):
        return False
    if is_platform_admin(user):
        return True
    actor = extract_actor_scope(user)
    captured = _captured_job_scope(record)
    rec_org = captured["org_id"]
    rec_ou = captured["operating_unit_id"]
    rec_tenant = captured["tenant_id"]
    actor_id = str(user.get("id") or "")
    owner_id = str(record.get("owner_id") or "")
    is_owner = bool(owner_id) and owner_id == actor_id

    if actor["tenant_id"] or rec_tenant:
        if actor["tenant_id"] != rec_tenant:
            return False

    if not rec_org and not rec_ou and not rec_tenant:
        # Unscoped legacy records are visible only to platform admin or exact creator.
        return is_owner

    if actor["org_id"]:
        if not rec_org or rec_org != actor["org_id"]:
            return False
    elif rec_org:
        # Unscoped non-platform user cannot read org-bound records unless owner.
        return is_owner

    if user.get("role") == "teacher" and not is_owner:
        return False

    if actor["operating_unit_id"]:
        return _operating_unit_visible(store, user, rec_ou)

    # School-level / same-org administrators retain their existing scope.
    return True


def _sanitize_error(code: str, fallback: str = "") -> dict[str, str]:
    safe_code = code if _SAFE_CODE_RE.fullmatch(str(code or "")) else "WORKER_EXECUTION_ERROR"
    message = _STATIC_ERROR_MESSAGES.get(safe_code) or (fallback[:200] if fallback else _STATIC_ERROR_MESSAGES["WORKER_EXECUTION_ERROR"])
    return {"code": safe_code, "message": message}


# ---------------------------------------------------------------------------
# Server Layout Helper (Offline-Safe, Never Fakes Verification)
# ---------------------------------------------------------------------------

def server_layout_enabled() -> bool:
    return os.environ.get("PAPERGUARD_SERVER_LAYOUT", "").strip().lower() in {"1", "true", "yes", "on"}


def make_server_layout_refresh_fn() -> Callable[[bytes, dict[str, Any], Any], tuple[bytes, dict[str, Any] | None]] | None:
    """Return a real LibreOffice layout callback when ``PAPERGUARD_SERVER_LAYOUT=1``."""
    if not server_layout_enabled():
        return None

    def _refresh(docx_bytes: bytes, profile: dict[str, Any], project: Any) -> tuple[bytes, dict[str, Any] | None]:
        from app.services.office_layout import verify_layout_receipt
        from app.services.server_layout import refresh_server_layout

        with tempfile.TemporaryDirectory(prefix="paperguard-sandbox-layout-") as tmp_dir:
            out_path = Path(tmp_dir) / "trial.docx"
            out_path.write_bytes(docx_bytes)
            refresh_server_layout(out_path, project, profile)
            refreshed = out_path.read_bytes()
            receipt = verify_layout_receipt(refreshed, project, profile)
            return refreshed, receipt

    return _refresh


# ---------------------------------------------------------------------------
# Compact PII-Free Sandbox Summary & Gap Radar Storage
# ---------------------------------------------------------------------------

def compact_sandbox_summary(sandbox_report: dict[str, Any] | None) -> dict[str, Any] | None:
    """Project a compact, strictly PII-free summary suitable for extensions.

    Idempotent: accepts either a full sandbox report (``final_scenarios``) or
    an already-compacted summary (``scenarios``) without mutating the input.
    Compacts any dict carrying ``final_scenarios`` even when ``repair_status``
    is absent.
    """
    if not isinstance(sandbox_report, dict):
        return None
    has_final_scenarios = "final_scenarios" in sandbox_report
    if not sandbox_report.get("repair_status") and not has_final_scenarios:
        return None
    if isinstance(sandbox_report.get("final_scenarios"), list):
        raw_scenarios = sandbox_report["final_scenarios"]
    elif isinstance(sandbox_report.get("scenarios"), list):
        raw_scenarios = sandbox_report["scenarios"]
    else:
        raw_scenarios = []
    scenarios = []
    for item in raw_scenarios:
        if not isinstance(item, dict):
            continue
        scenarios.append({
            "scenario": str(item.get("scenario") or ""),
            "status": str(item.get("status") or ""),
            "passed_count": int(item.get("passed_count") or 0),
            "failed_count": int(item.get("failed_count") or 0),
            "layout_verification": str(item.get("layout_verification") or "skipped_no_runner"),
        })
    return {
        "repair_status": str(sandbox_report.get("repair_status") or "unrepaired"),
        "rounds_executed": int(sandbox_report.get("rounds_executed") or 0),
        "initial_blocking_count": int(sandbox_report.get("initial_blocking_count") or 0),
        "final_blocking_count": int(sandbox_report.get("final_blocking_count") or 0),
        "layout_verification": str(sandbox_report.get("layout_verification") or "skipped_no_runner"),
        "requires_teacher_confirmation": bool(sandbox_report.get("requires_teacher_confirmation")),
        "scenarios": scenarios,
    }


def _sanitize_gap_entry(entry: GapRadarEntry | dict[str, Any]) -> dict[str, Any] | None:
    raw = entry.model_dump(mode="json") if isinstance(entry, GapRadarEntry) else (entry if isinstance(entry, dict) else {})
    code = str(raw.get("gap_code") or "").strip().lower()
    if not re.fullmatch(r"[a-z][a-z0-9_]{1,63}", code):
        return None
    category = str(raw.get("category") or "other")
    if category not in _ALLOWED_GAP_CATEGORIES:
        category = "other"
    severity = str(raw.get("severity") or "warning")
    if severity not in _ALLOWED_GAP_SEVERITIES:
        severity = "warning"
    source = str(raw.get("source") or "sandbox")
    if source not in _ALLOWED_GAP_SOURCES:
        source = "sandbox"
    try:
        occurrences = max(1, int(raw.get("occurrences") or 1))
    except (TypeError, ValueError):
        occurrences = 1
    hint = str(raw.get("remediation_hint") or "").strip()[:300]
    # Hard PII-free whitelist: never store filenames, titles, headings, names, emails, or text.
    return {
        "gap_code": code,
        "category": category,
        "severity": severity,
        "occurrences": occurrences,
        "remediation_hint": hint,
        "source": source,
    }


def record_capability_gaps(
    store: Store,
    *,
    scope: dict[str, Any],
    source_ref_id: str,
    gap_entries: list[GapRadarEntry | dict[str, Any]],
    template_mode: str = "unknown",
    owner_id: str = "",
) -> dict[str, Any] | None:
    """Persist strictly PII-free capability gaps into ``workflow_records``."""
    sanitized = [item for entry in gap_entries if (item := _sanitize_gap_entry(entry)) is not None]
    record_id = f"gap-{source_ref_id}"
    safe_mode = template_mode if template_mode in {"fixed", "dynamic_archetype", "sync_parse", "failed", "unknown"} else "unknown"
    record = {
        "id": record_id,
        "source_ref_id": str(source_ref_id),
        "owner_id": str(owner_id or ""),
        "org_id": str(scope.get("org_id") or ""),
        "operating_unit_id": str(scope.get("operating_unit_id") or ""),
        "tenant_id": str(scope.get("tenant_id") or ""),
        "organization_context": dict(scope.get("organization_context") or {}),
        "template_mode": safe_mode,
        "has_blockers": any(item["severity"] == "blocker" for item in sanitized),
        "entries": sanitized,
        "recorded_at": _now(),
    }
    return store.save_workflow_record(TEMPLATE_CAPABILITY_GAP_KIND, record)


def query_capability_gaps(
    store: Store,
    *,
    user: dict[str, Any],
    org_id: str | None = None,
    operating_unit_id: str | None = None,
    category: str | None = None,
    severity: Literal["blocker", "warning", "info"] | None = None,
    days: int = 30,
    limit: int = 50,
) -> dict[str, Any]:
    """Return aggregated, tenant-scoped, PII-free capability gap metrics."""
    if not user_can_access_template_jobs(user):
        raise HTTPException(status_code=403, detail="无权查看能力缺口雷达")

    platform = is_platform_admin(user)
    actor = extract_actor_scope(user)
    req_org = (org_id or "").strip()
    req_ou = (operating_unit_id or "").strip()

    if not platform:
        if req_org and req_org != actor["org_id"]:
            raise HTTPException(status_code=403, detail="无权查询其他学校/租户的能力缺口")
        if req_ou and not _operating_unit_visible(store, user, req_ou):
            raise HTTPException(status_code=403, detail="无权查询其他学院/组织单元的能力缺口")
        effective_org = actor["org_id"]
        effective_ou = req_ou or actor["operating_unit_id"] or None
    else:
        effective_org = req_org or None
        effective_ou = req_ou or None

    clamped_days = max(1, min(int(days), 365))
    clamped_limit = max(1, min(int(limit), 200))
    cutoff = datetime.now(timezone.utc) - timedelta(days=clamped_days)

    records = store.list_workflow_records(TEMPLATE_CAPABILITY_GAP_KIND, limit=5000)
    visible_records: list[dict[str, Any]] = []
    for rec in records:
        if not record_in_actor_scope(store, user, rec):
            continue
        if effective_org and str(rec.get("org_id") or "") != effective_org:
            continue
        if effective_ou:
            rec_ou = str(rec.get("operating_unit_id") or "")
            if platform:
                if rec_ou != effective_ou:
                    continue
            elif not _operating_unit_visible(store, user, rec_ou):
                continue
            elif req_ou and rec_ou != req_ou:
                continue
        recorded_dt = _parse_iso(rec.get("recorded_at") or rec.get("created_at"))
        if recorded_dt is not None and recorded_dt < cutoff:
            continue
        visible_records.append(rec)

    agg: dict[str, dict[str, Any]] = {}
    imports_with_blockers = 0
    total_gap_occurrences = 0
    for rec in visible_records:
        rec_ref = str(rec.get("source_ref_id") or rec.get("id") or "")
        rec_at = str(rec.get("recorded_at") or rec.get("created_at") or "")
        rec_has_blocker = False
        for item in rec.get("entries") or []:
            if not isinstance(item, dict):
                continue
            clean = _sanitize_gap_entry(item)
            if clean is None:
                continue
            if category and clean["category"] != category:
                continue
            if severity and clean["severity"] != severity:
                continue
            code = clean["gap_code"]
            if clean["severity"] == "blocker":
                rec_has_blocker = True
            total_gap_occurrences += clean["occurrences"]
            bucket = agg.setdefault(code, {
                "gap_code": code,
                "category": clean["category"],
                "severity": clean["severity"],
                "affected_refs": set(),
                "total_occurrences": 0,
                "last_seen_at": rec_at,
                "remediation_hint": clean["remediation_hint"],
                "sources": set(),
            })
            if _SEVERITY_RANK[clean["severity"]] > _SEVERITY_RANK[bucket["severity"]]:
                bucket["severity"] = clean["severity"]
            bucket["affected_refs"].add(rec_ref)
            bucket["total_occurrences"] += clean["occurrences"]
            bucket["sources"].add(clean["source"])
            if rec_at and rec_at > bucket["last_seen_at"]:
                bucket["last_seen_at"] = rec_at
        if rec_has_blocker:
            imports_with_blockers += 1

    items = [
        {
            "gap_code": b["gap_code"],
            "category": b["category"],
            "severity": b["severity"],
            "affected_templates": len(b["affected_refs"]),
            "total_occurrences": b["total_occurrences"],
            "last_seen_at": b["last_seen_at"],
            "remediation_hint": b["remediation_hint"],
            "sources": sorted(b["sources"]),
        }
        for b in agg.values()
    ]
    items.sort(key=lambda x: (
        -_SEVERITY_RANK[x["severity"]],
        -x["affected_templates"],
        -x["total_occurrences"],
        x["gap_code"],
    ))
    blocker_gap_codes = sum(1 for x in items if x["severity"] == "blocker")
    return {
        "scope": {
            "org_id": effective_org or "",
            "operating_unit_id": effective_ou,
            "days": clamped_days,
        },
        "summary": {
            "total_imports_analyzed": len(visible_records),
            "imports_with_blockers": imports_with_blockers,
            "total_gap_occurrences": total_gap_occurrences,
            "unique_gap_codes": len(items),
            "blocker_gap_codes": blocker_gap_codes,
        },
        "items": items[:clamped_limit],
    }


# ---------------------------------------------------------------------------
# Async Import Job Creation, Projection, Execution & Retry
# ---------------------------------------------------------------------------

def _set_job_stage(
    store: Store,
    job_id: str,
    stage: str,
    *,
    status: str | None = None,
    extra: dict[str, Any] | None = None,
    progress_override: int | None = None,
) -> dict[str, Any] | None:
    record = store.get_workflow_record(TEMPLATE_IMPORT_JOB_RECORD_KIND, job_id)
    if record is None:
        return None
    default_pct, label = STAGE_META.get(stage, (0, stage))
    record["stage"] = stage
    record["stage_label"] = label
    if stage != "failed":
        record["progress_pct"] = progress_override if progress_override is not None else default_pct
    elif progress_override is not None:
        record["progress_pct"] = progress_override
    if status is not None:
        record["status"] = status
    if extra:
        record.update(extra)
    return store.save_workflow_record(TEMPLATE_IMPORT_JOB_RECORD_KIND, record)


def project_import_job(record: dict[str, Any]) -> dict[str, Any]:
    """Return the exact public API contract without exposing filesystem paths."""
    return {
        "job_id": str(record.get("job_id") or record.get("id") or ""),
        "status": str(record.get("status") or "queued"),
        "stage": str(record.get("stage") or "queued"),
        "stage_label": str(record.get("stage_label") or STAGE_META["queued"][1]),
        "progress_pct": int(record.get("progress_pct") or 0),
        "created_at": str(record.get("created_at") or ""),
        "updated_at": str(record.get("updated_at") or ""),
        "candidate_id": record.get("candidate_id"),
        "parse_result": record.get("parse_result"),
        "sandbox_report": record.get("sandbox_report"),
        "gap_entries": list(record.get("gap_entries") or []),
        "page_visual_assist": record.get("page_visual_assist"),
        "recommended_sample_placeholder_ids": list(record.get("recommended_sample_placeholder_ids") or []),
        "requires_teacher_confirmation": bool(record.get("requires_teacher_confirmation")),
        "error": record.get("error"),
        "retryable": bool(record.get("retryable")),
    }


def project_import_job_summary(record: dict[str, Any]) -> dict[str, Any]:
    """Return a compact, strictly PII-free summary for list responses."""
    job_id = str(record.get("job_id") or record.get("id") or "")
    return {
        "job_id": job_id,
        "status": str(record.get("status") or "queued"),
        "stage": str(record.get("stage") or "queued"),
        "stage_label": str(record.get("stage_label") or STAGE_META["queued"][1]),
        "progress_pct": int(record.get("progress_pct") or 0),
        "candidate_id": record.get("candidate_id"),
        "requires_teacher_confirmation": bool(record.get("requires_teacher_confirmation")),
        "sandbox_summary": compact_sandbox_summary(record.get("sandbox_report")),
        "gap_count": len(record.get("gap_entries") or []),
        "error": record.get("error"),
        "retryable": bool(record.get("retryable")),
        "poll_url": f"/api/templates/import-jobs/{job_id}",
        "created_at": str(record.get("created_at") or ""),
        "updated_at": str(record.get("updated_at") or ""),
    }


def list_template_import_jobs(
    store: Store,
    *,
    actor: dict[str, Any],
    status: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """List scoped async ``template.import`` jobs ordered newest-first."""
    if not user_can_access_template_jobs(actor):
        return []
    clamped_limit = max(1, min(int(limit), 200))
    matched: list[dict[str, Any]] = []
    for record in store.list_workflow_records(TEMPLATE_IMPORT_JOB_RECORD_KIND, limit=5000):
        if not record_in_actor_scope(store, actor, record):
            continue
        if status is not None and str(record.get("status") or "") != status:
            continue
        matched.append(record)
    matched.sort(
        key=lambda rec: (
            str(rec.get("created_at") or ""),
            str(rec.get("updated_at") or ""),
            str(rec.get("job_id") or rec.get("id") or ""),
        ),
        reverse=True,
    )
    return [project_import_job_summary(rec) for rec in matched[:clamped_limit]]


def enqueue_template_import_job(
    store: Store,
    *,
    manager: dict[str, Any],
    docx_bytes: bytes,
    filename: str,
    spec_bytes: bytes | None = None,
    spec_filename: str = "",
    run_sandbox: bool = True,
    enable_llm_repair: bool = False,
    enable_visual_assist: bool = False,
    template_name: str = "",
) -> dict[str, Any]:
    """Stage validated upload bytes and enqueue a durable ``template.import`` job."""
    cleanup_stale_staging_dirs()
    job_id = new_id("tpljob")
    scope = extract_actor_scope(manager)
    captured_ctx = copy.deepcopy(scope["organization_context"])
    if scope["tenant_id"]:
        captured_ctx["tenant_id"] = scope["tenant_id"]
    meta = _write_staged_inputs(
        job_id,
        docx_bytes,
        filename=filename,
        spec_bytes=spec_bytes,
        spec_filename=spec_filename,
    )
    now = _now()
    record = {
        "id": job_id,
        "job_id": job_id,
        "status": "queued",
        "stage": "queued",
        "stage_label": STAGE_META["queued"][1],
        "progress_pct": 0,
        "owner_id": str(manager.get("id") or ""),
        "owner_role": str(manager.get("role") or ""),
        "owner_username": str(manager.get("username") or ""),
        "org_id": scope["org_id"],
        "operating_unit_id": scope["operating_unit_id"],
        "tenant_id": scope["tenant_id"],
        "membership_id": str(manager.get("membership_id") or "").strip(),
        "organization_context": captured_ctx,
        "options": {
            "run_sandbox": bool(run_sandbox),
            "enable_llm_repair": bool(enable_llm_repair),
            "enable_visual_assist": bool(enable_visual_assist),
            "template_name": str(template_name or "").strip()[:120],
        },
        "source_meta": meta,
        "manual_retry_count": 0,
        "candidate_id": None,
        "parse_result": None,
        "sandbox_report": None,
        "gap_entries": [],
        "page_visual_assist": None,
        "recommended_sample_placeholder_ids": [],
        "requires_teacher_confirmation": False,
        "error": None,
        "retryable": False,
        "created_at": now,
        "updated_at": now,
    }
    try:
        repository = WorkflowRepository(store)
        with store.workflow_transaction() as conn:
            store.save_workflow_record_conn(conn, TEMPLATE_IMPORT_JOB_RECORD_KIND, record)
            repository.create_job_in_transaction(
                conn,
                job_id=job_id,
                job_type=TEMPLATE_IMPORT_JOB_TYPE,
                resource_type="template_import",
                resource_id=job_id,
                max_attempts=MAX_JOB_ATTEMPTS,
            )
    except Exception:
        _cleanup_staged_inputs(job_id)
        raise
    return {
        "job_id": job_id,
        "status": "queued",
        "stage": "queued",
        "progress_pct": 0,
        "poll_url": f"/api/templates/import-jobs/{job_id}",
        "created_at": now,
    }


def _reconstruct_owner_user(
    store: Store,
    record: dict[str, Any],
    *,
    scope: dict[str, Any] | None = None,
) -> dict[str, Any]:
    captured = scope if scope is not None else _captured_job_scope(record)
    owner_id = str(record.get("owner_id") or "")
    stored_user = store.get_user(owner_id) if owner_id else None
    if stored_user:
        user = dict(stored_user)
    else:
        user = {
            "id": owner_id,
            "role": str(record.get("owner_role") or "teacher"),
            "status": "active",
            "username": str(record.get("owner_username") or ""),
        }
    # Always merge/override with the tenant and org scope captured at enqueue time
    # so a missing or drifted persisted user record can never switch worker scope.
    user["organization_context"] = copy.deepcopy(captured["organization_context"])
    user["tenant_id"] = str(captured.get("tenant_id") or "")
    user.pop("membership_id", None)
    captured_membership_id = str(record.get("membership_id") or "").strip()
    if user["tenant_id"] and captured_membership_id:
        user["membership_id"] = captured_membership_id
    return user


def _extract_staged_spec_text(stage_dir: Path, meta: dict[str, Any]) -> tuple[str | None, dict[str, Any] | None]:
    if not meta.get("has_spec"):
        return None, None
    spec_path = stage_dir / "spec.bin"
    if not spec_path.is_file():
        raise ValueError("staged spec file missing")
    from app.services.policy_import import extract_policy_text

    data = spec_path.read_bytes()
    spec_name = str(meta.get("spec_filename") or "spec.pdf")
    text, truncated = extract_policy_text(data, spec_name, full_text=False)
    spec_meta = {
        "filename": spec_name,
        "sha256": hashlib.sha256(data).hexdigest(),
        "ext": Path(spec_name).suffix.lower(),
        "char_count": len(text),
        "truncated": bool(truncated),
    }
    return text, spec_meta


def _build_paper_for_sandbox(candidate: TemplateParseCandidate, stored_path: Path, org_context: dict[str, Any]) -> tuple[PaperTemplate, ConfirmWritingProfile]:
    paper = paper_from_definition(candidate.template_id, candidate.version, candidate.definition)
    paper.name = candidate.name
    paper.cover_blocks = [CoverBlock.model_validate(b) for b in candidate.definition.cover_blocks]
    paper.organization_context = dict(org_context or {})
    if not paper.styles:
        paper.styles = import_template_styles(stored_path)["styles"]
    spec = extract_writing_specification(stored_path)
    paper.writing_specification = spec
    confirmation = ConfirmWritingProfile(
        expected_specification_sha256=spec.specification_sha256,
        accept_recommended=True,
        remove_template_instructions=True,
        accept_new_object_defaults=True,
    )
    return paper, confirmation


def _sanitize_sandbox_report_dict(report: SandboxRepairReport) -> dict[str, Any]:
    """Serialize SandboxRepairReport without exposing local paths or template text."""
    return {
        "repair_status": report.repair_status,
        "rounds_executed": report.rounds_executed,
        "max_rounds": report.max_rounds,
        "initial_blocking_count": report.initial_blocking_count,
        "final_blocking_count": report.final_blocking_count,
        "layout_verification": report.layout_verification,
        "requires_teacher_confirmation": report.requires_teacher_confirmation,
        "recommended_sample_placeholder_ids": list(report.recommended_sample_placeholder_ids),
        "final_compile_error": (
            report.final_compile_error[:200] if report.final_compile_error else None
        ),
        "initial_scenarios": [s.model_dump(mode="json") for s in report.initial_scenarios],
        "final_scenarios": [s.model_dump(mode="json") for s in report.final_scenarios],
        "rounds": [r.model_dump(mode="json") for r in report.rounds],
    }


def run_template_import_job(
    store: Store,
    job_id: str,
    *,
    lease_token: str = "",
    layout_refresh_fn: Callable[[bytes, dict[str, Any], Any], tuple[bytes, dict[str, Any] | None]] | None = None,
    llm_chat_fn: Callable[[list[dict[str, str]]], str] | None = None,
) -> dict[str, Any]:
    """Execute one ``template.import`` job through all bounded stages."""
    repository = WorkflowRepository(store)
    record = store.get_workflow_record(TEMPLATE_IMPORT_JOB_RECORD_KIND, job_id)
    if record is None:
        if lease_token:
            repository.fail_job(job_id, error="STAGING_MISSING", lease_token=lease_token, retry_delay_seconds=30)
        return {"status": "failed", "error_code": "STAGING_MISSING"}

    options = dict(record.get("options") or {})
    meta = dict(record.get("source_meta") or {})
    scope = _captured_job_scope(record)
    owner_user = _reconstruct_owner_user(store, record, scope=scope)
    discovered_gaps: list[GapRadarEntry] = []
    fact_bundle = None
    admission_report: dict[str, Any] | None = None
    spec_vs_master_conflicts: list[Any] = []

    def _fail(error_code: str, *, retryable: bool, message: str = "") -> dict[str, Any]:
        err = _sanitize_error(error_code, message)
        manual_retry_count = int(record.get("manual_retry_count") or 0)
        effective_retryable = bool(retryable) and manual_retry_count < MAX_MANUAL_RETRIES
        if not discovered_gaps and (fact_bundle is not None or admission_report is not None):
            discovered_gaps.extend(extract_capability_gaps(
                fact_bundle=fact_bundle,
                admission_report=admission_report,
                dual_source_conflicts=spec_vs_master_conflicts,
            ))
        gap_dicts = [g for e in discovered_gaps if (g := _sanitize_gap_entry(e)) is not None]
        if gap_dicts:
            record_capability_gaps(
                store,
                scope=scope,
                source_ref_id=job_id,
                gap_entries=gap_dicts,
                template_mode="failed",
                owner_id=owner_user.get("id", ""),
            )
        _set_job_stage(
            store,
            job_id,
            "failed",
            status="failed",
            extra={
                "error": err,
                "retryable": effective_retryable,
                "gap_entries": gap_dicts,
            },
        )
        if not effective_retryable:
            # Terminal failure: clean staged uploads immediately and park job row.
            _cleanup_staged_inputs(job_id)
            if lease_token:
                now_text = _now()
                with store.workflow_transaction() as conn:
                    conn.execute(
                        "UPDATE jobs SET state = 'failed', attempt_count = max_attempts, "
                        "lease_until = NULL, lease_token = NULL, "
                        "leased_by = NULL, last_error = ?, updated_at = ? "
                        "WHERE id = ? AND state = 'running' AND lease_token = ?",
                        (err["code"][:2000], now_text, job_id, lease_token),
                    )
        elif lease_token:
            repository.fail_job(job_id, error=err["code"], lease_token=lease_token, retry_delay_seconds=10)
        return {"status": "failed", "error_code": err["code"], "retryable": effective_retryable}

    # Fail-closed platform rollout gate: never process queued jobs while disabled.
    if not general_document_platform_enabled():
        return _fail("PLATFORM_FEATURE_DISABLED", retryable=False)

    try:
        stage_dir = _job_stage_dir(job_id)
        source_path = stage_dir / "source.docx"
        if not source_path.is_file():
            return _fail("STAGING_MISSING", retryable=False)

        # Stage 1: probing (20%)
        _set_job_stage(store, job_id, "probing", status="running", extra={"error": None, "retryable": False})
        raw_bytes = source_path.read_bytes()
        filename = str(meta.get("source_filename") or "template.docx")
        tmp_dir = Path(tempfile.mkdtemp(prefix="paperguard-tpljob-"))
        saved_source_name = ""
        candidate_persisted = False
        try:
            prepared_path = prepare_docx(raw_bytes, filename, tmp_dir).path
            docx_bytes = prepared_path.read_bytes()
            validate_docx_bytes(docx_bytes)
            fact_bundle = build_template_fact_bundle(docx_bytes)
            spec_text, spec_source_meta = _extract_staged_spec_text(stage_dir, meta)

            # Stage 2: compiling_ir (40%)
            _set_job_stage(store, job_id, "compiling_ir", status="running")
            candidate_id = new_id("tplcand")
            template_id = new_id("tpl")
            display_name = options.get("template_name") or Path(filename).stem
            candidate = parse_template_candidate(
                prepared_path,
                candidate_id=candidate_id,
                template_id=template_id,
                filename=filename,
                name=display_name,
            )
            source_checksum = hashlib.sha256(docx_bytes).hexdigest()
            source_asset = TemplateAsset(
                id=f"{candidate_id}:source",
                storage_key="pending",
                content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                size_bytes=len(docx_bytes),
                checksum=source_checksum,
                purpose="template-source",
                scan_status="validated",
            )
            definition = candidate.definition
            parsed_cover_labels = [f.label for f in definition.fields if f.location == "metadata"]

            from app.api.templates import _run_semantic_compile
            semantic_result = _run_semantic_compile(
                docx_bytes,
                store,
                owner_user,
                spec_text=spec_text,
                parsed_cover_labels=parsed_cover_labels,
            )
            spec_vs_master_conflicts = list(semantic_result.get("spec_vs_master_conflicts") or [])
            definition = definition.model_copy(update={"extensions": {
                **definition.extensions,
                **semantic_result,
                "spec_source": spec_source_meta,
            }})
            admission_report = assess_template_definition(
                template_id=candidate.template_id,
                version=candidate.version,
                definition=definition,
                source_data=docx_bytes,
                expected_source_sha256=source_checksum,
            )
            candidate = candidate.model_copy(update={
                "definition": definition,
                "source_asset": source_asset,
                "admission_assessment": admission_report,
            })

            # Stages 3-5: sandbox_trial (65%) + repair_round_1 (80%) + repair_round_2 (90%)
            sandbox_report_dict: dict[str, Any] | None = None
            visual_assist_dict: dict[str, Any] | None = None
            recommended_placeholders: list[str] = []
            requires_teacher = False
            template_mode = "unknown"
            gap_entries: list[GapRadarEntry] = []

            if options.get("run_sandbox", True):
                paper, confirmation = _build_paper_for_sandbox(
                    candidate, prepared_path, scope["organization_context"],
                )
                effective_layout_fn = layout_refresh_fn or make_server_layout_refresh_fn()
                enable_llm = bool(options.get("enable_llm_repair", False))
                llm_context = None
                if enable_llm and llm_chat_fn is None:
                    try:
                        from app.api import ai as ai_api
                        resolved = ai_api._resolve_cfg(store, owner_user)
                    except Exception:
                        resolved = None
                    if resolved:
                        cfg, cfg_source = resolved
                        llm_context = {
                            "store": store,
                            "user": owner_user,
                            "cfg": cfg,
                            "action": "template_sandbox_repair",
                            "source": cfg_source,
                            "idempotency_key_prefix": job_id,
                        }
                from app.services.template_llm_compiler import TemplateSemanticIR
                initial_ir = None
                if semantic_result.get("semantic_ir"):
                    initial_ir = TemplateSemanticIR.model_validate(semantic_result["semantic_ir"])

                def _on_stage(stage_name: str, pct: int, _label: str) -> None:
                    _set_job_stage(store, job_id, stage_name, status="running", progress_override=pct)

                sandbox_report = run_template_sandbox_repair(
                    paper,
                    prepared_path,
                    confirmation,
                    semantic_ir=initial_ir,
                    fact_bundle=fact_bundle,
                    actor=str(owner_user.get("id") or "worker"),
                    enable_llm_repair=enable_llm,
                    llm_chat_fn=llm_chat_fn,
                    llm_context=llm_context,
                    allow_auto_confirm_sample_placeholders=False,
                    layout_refresh_fn=effective_layout_fn,
                    enable_visual_assist=bool(options.get("enable_visual_assist", False)),
                    admission_report=admission_report,
                    dual_source_conflicts=spec_vs_master_conflicts,
                    on_stage=_on_stage,
                )
                sandbox_report_dict = _sanitize_sandbox_report_dict(sandbox_report)
                visual_assist_dict = sandbox_report.visual_assist.model_dump(mode="json")
                recommended_placeholders = list(sandbox_report.recommended_sample_placeholder_ids)
                requires_teacher = bool(sandbox_report.requires_teacher_confirmation)
                template_mode = sandbox_report.final_ir.chapter_policy.mode
                gap_entries = list(sandbox_report.gaps)
                # Keep semantic_ir in extensions aligned with bounded repair outcome.
                ext_updates: dict[str, Any] = {
                    "semantic_ir": sandbox_report.final_ir.model_dump(mode="json"),
                    "sandbox_summary": compact_sandbox_summary(sandbox_report_dict),
                    "recommended_sample_placeholder_ids": recommended_placeholders,
                    "requires_teacher_confirmation": requires_teacher,
                }
                definition = candidate.definition.model_copy(
                    update={"extensions": {**candidate.definition.extensions, **ext_updates}}
                )
                candidate = candidate.model_copy(update={"definition": definition})
            else:
                gap_entries = extract_capability_gaps(
                    fact_bundle=fact_bundle,
                    admission_report=admission_report,
                    dual_source_conflicts=spec_vs_master_conflicts,
                )

            # Persist the permanent source DOCX only after all processing stages succeed.
            saved_source_name = save_template_source(docx_bytes, preserve_original=True)
            stored_path = resolve_template_source(saved_source_name)
            if stored_path is None:
                return _fail("INVALID_SOURCE_DOCX", retryable=False)
            stored_data = stored_path.read_bytes()
            source_asset = source_asset.model_copy(update={
                "storage_key": saved_source_name,
                "size_bytes": len(stored_data),
                "checksum": hashlib.sha256(stored_data).hexdigest(),
            })
            definition = candidate.definition.model_copy(update={"source_docx": saved_source_name})
            candidate = candidate.model_copy(update={
                "definition": definition,
                "source_asset": source_asset,
            })

            gap_dicts = [g for e in gap_entries if (g := _sanitize_gap_entry(e)) is not None]
            save_parsed_candidate(store, TEMPLATE_CANDIDATE_KIND, candidate, owner_user)
            candidate_persisted = True
            record_capability_gaps(
                store,
                scope=scope,
                source_ref_id=candidate.candidate_id,
                gap_entries=gap_dicts,
                template_mode=template_mode,
                owner_id=owner_user.get("id", ""),
            )
            store.save_audit_event({
                "id": f"audit-{candidate.candidate_id}-parsed",
                "actor_id": str(owner_user.get("id") or ""),
                "action": "template.candidate.parsed",
                "resource_type": "template_candidate",
                "resource_id": candidate.candidate_id,
                "organization_id": scope["org_id"],
                "result": "success",
                "created_at": _now(),
            })

            _set_job_stage(
                store,
                job_id,
                "succeeded",
                status="succeeded",
                extra={
                    "candidate_id": candidate.candidate_id,
                    "parse_result": candidate.model_dump(mode="json"),
                    "sandbox_report": sandbox_report_dict,
                    "gap_entries": gap_dicts,
                    "page_visual_assist": visual_assist_dict,
                    "recommended_sample_placeholder_ids": recommended_placeholders,
                    "requires_teacher_confirmation": requires_teacher,
                    "error": None,
                    "retryable": False,
                },
            )
            if lease_token:
                repository.complete_job(job_id, lease_token=lease_token)
            # Terminal success: delete staged source/spec uploads immediately (AGENTS.md L77).
            _cleanup_staged_inputs(job_id)
            return {"status": "succeeded", "candidate_id": candidate.candidate_id}
        finally:
            if saved_source_name and not candidate_persisted:
                try:
                    delete_template_source(saved_source_name)
                except Exception:
                    LOGGER.warning("failed to remove orphan template source %s", saved_source_name, exc_info=True)
            shutil.rmtree(tmp_dir, ignore_errors=True)
    except Exception:
        LOGGER.exception("template.import job %s failed", job_id)
        return _fail("WORKER_EXECUTION_ERROR", retryable=True)


def consume_template_import_jobs(
    store: Store,
    *,
    consumer_id: str,
    limit: int = 10,
) -> dict[str, Any]:
    """Claim and execute queued ``template.import`` jobs in the standalone worker."""
    cleanup_stale_staging_dirs()
    repository = WorkflowRepository(store)
    succeeded: list[str] = []
    failed: list[dict[str, str]] = []
    claimed: list[dict[str, Any]] = []
    for _ in range(max(1, min(limit, 20))):
        batch = repository.claim_jobs(
            job_type=TEMPLATE_IMPORT_JOB_TYPE,
            consumer_id=consumer_id,
            limit=1,
            lease_seconds=300,
            respect_attempt_limit=True,
        )
        if not batch:
            break
        job = batch[0]
        claimed.append(job)
        ctx = RequestContext(request_id=f"job-{job['id']}")
        log_event(
            LOGGER, "job.started", context=ctx, actor_id="system", role="system",
            job_id=job["id"], job_type=job["job_type"],
            resource_type=job["resource_type"], resource_id=job["resource_id"],
            attempt_count=job["attempt_count"], consumer_id=consumer_id,
        )
        result = run_template_import_job(store, job["id"], lease_token=job.get("lease_token", ""))
        if result.get("status") == "succeeded":
            succeeded.append(job["id"])
            log_event(
                LOGGER, "job.completed", context=ctx, actor_id="system", role="system",
                job_id=job["id"], job_type=job["job_type"], state="succeeded",
            )
        else:
            failed.append({"job_id": job["id"], "error": str(result.get("error_code") or "")})
            log_event(
                LOGGER, "job.failed", context=ctx, actor_id="system", role="system",
                job_id=job["id"], job_type=job["job_type"], error=str(result.get("error_code") or ""),
            )
    return {"claimed": len(claimed), "succeeded": succeeded, "failed": failed, "at": _now()}


def retry_template_import_job(
    store: Store,
    job_id: str,
    user: dict[str, Any],
    *,
    reason: str = "",
) -> dict[str, Any]:
    """Retry a failed ``template.import`` job if authorized and staged input is intact."""
    if not JOB_ID_RE.fullmatch(str(job_id or "")):
        raise HTTPException(status_code=404, detail="导入任务不存在")
    record = store.get_workflow_record(TEMPLATE_IMPORT_JOB_RECORD_KIND, job_id)
    if record is None or not record_in_actor_scope(store, user, record):
        raise HTTPException(status_code=404, detail="导入任务不存在")
    if record.get("status") != "failed":
        raise HTTPException(status_code=409, detail="仅失败状态且可重试的导入任务允许重试")
    if not record.get("retryable"):
        raise HTTPException(status_code=409, detail="该导入任务不可重试")
    if int(record.get("manual_retry_count") or 0) >= MAX_MANUAL_RETRIES:
        raise HTTPException(status_code=409, detail="已超出最大手动重试次数")
    expected_sha = str((record.get("source_meta") or {}).get("source_sha256") or "")
    if not _staged_inputs_valid(job_id, expected_sha):
        raise HTTPException(status_code=409, detail="暂存的模板源文件缺失或已失效，请重新上传")

    repository = WorkflowRepository(store)
    with store.workflow_transaction() as conn:
        retried = repository.retry_job_in_transaction(conn, job_id, reason or "管理员手动重试")
        if retried is None:
            raise HTTPException(status_code=409, detail="当前任务状态不允许重试")
        updated = dict(record)
        updated.update({
            "status": "queued",
            "stage": "queued",
            "stage_label": STAGE_META["queued"][1],
            "progress_pct": 0,
            "error": None,
            "retryable": False,
            "manual_retry_count": int(record.get("manual_retry_count") or 0) + 1,
        })
        store.save_workflow_record_conn(conn, TEMPLATE_IMPORT_JOB_RECORD_KIND, updated)
    return {
        "job_id": job_id,
        "status": "queued",
        "stage": "queued",
        "progress_pct": 0,
        "poll_url": f"/api/templates/import-jobs/{job_id}",
        "created_at": str(updated.get("created_at") or ""),
    }


__all__ = [
    "JOB_ID_RE",
    "MAX_JOB_ATTEMPTS",
    "MAX_MANUAL_RETRIES",
    "STALE_STAGING_TTL_SECONDS",
    "STAGE_META",
    "TEMPLATE_CAPABILITY_GAP_KIND",
    "TEMPLATE_IMPORT_JOB_RECORD_KIND",
    "TEMPLATE_IMPORT_JOB_TYPE",
    "cleanup_stale_staging_dirs",
    "compact_sandbox_summary",
    "consume_template_import_jobs",
    "enqueue_template_import_job",
    "extract_actor_scope",
    "is_platform_admin",
    "list_template_import_jobs",
    "make_server_layout_refresh_fn",
    "project_import_job",
    "project_import_job_summary",
    "query_capability_gaps",
    "record_capability_gaps",
    "record_in_actor_scope",
    "retry_template_import_job",
    "run_template_import_job",
    "server_layout_enabled",
    "user_can_access_template_jobs",
]
