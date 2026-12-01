# openoutreach/intelligence/views.py
"""Dashboard views and local, manually-triggered pipeline controls."""
from __future__ import annotations

import os
import threading
import uuid
from datetime import datetime

from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from openoutfind.crm.models import Company, Lead
from openoutreach.intelligence.calling_copilot import (
    get_lead_activity_timeline,
    get_prioritized_calling_queue,
    record_call_outcome,
)
from openoutreach.intelligence.discovery_planner import (
    DEFAULT_TARGET_COUNTRIES,
    WORLDWIDE_TARGET_COUNTRIES,
    build_master_discovery_plan,
)
from openoutreach.intelligence.email_outreach import (
    EmailProviderAdapter, OutreachApprovalError, approve_email_draft,
    cancel_email_draft, generate_personalized_email_draft, reject_email_draft,
    send_approved_email_draft, suppress_email, update_email_draft,
)
from openoutreach.intelligence.models import (
    CallBriefAndLog, CallOutcome, CompanyIntelligenceRecord,
    CompanyQualificationStatus, EmailDraftStatus, EmailSuppression,
    EmailVerificationStatus, FollowUpTask, FollowUpTaskStatus,
    LeadAcceptanceStatus, LeadEvidence, OutreachEmailDraft,
    OutreachLeadRecord, PipelineAuditEntry, PipelineJob,
    PipelineJobMode, PipelineJobStatus,
)
from openoutreach.intelligence.production_pipeline import (
    PipelineRunConfig, ProductionLeadPipeline, get_daily_accepted_count,
    resolve_bettercontact_api_key,
)
from openoutreach.intelligence.services import TEC_THA_SERVICES


_PIPELINE_THREAD_LOCK = threading.Lock()


def _nav_context(active: str) -> dict:
    return {
        "active_nav": active,
        "daily_accepted": get_daily_accepted_count(),
        "open_tasks_count": FollowUpTask.objects.filter(status=FollowUpTaskStatus.OPEN.value).count(),
        "pending_drafts_count": OutreachEmailDraft.objects.filter(approval_status=EmailDraftStatus.DRAFT.value).count(),
    }


def _run_pipeline_worker(job_id: str, config: PipelineRunConfig) -> None:
    """Run a bounded job off the request thread; the database is the progress channel."""
    from django.db import close_old_connections

    close_old_connections()
    try:
        ProductionLeadPipeline(config=config).run()
    except Exception as exc:
        job = PipelineJob.objects.filter(job_id=job_id).first()
        if job and job.status in (PipelineJobStatus.PENDING.value, PipelineJobStatus.RUNNING.value):
            job.status = PipelineJobStatus.FAILED.value
            job.completed_at = timezone.now()
            job.error_log = list(job.error_log or []) + [{
                "timestamp": timezone.now().isoformat(),
                "stage": job.current_stage,
                "message": str(exc)[:500],
            }]
            job.save(update_fields=["status", "completed_at", "error_log", "updated_at"])
    finally:
        close_old_connections()
        _PIPELINE_THREAD_LOCK.release()


@require_POST
def start_pipeline_view(request):
    """Start one explicitly confirmed live run; email delivery remains a separate approved action."""
    if not request.POST.get("confirm_live"):
        return redirect("overview")
    target_raw = request.POST.get("target", "100")
    budget_raw = request.POST.get("max_credits", "250")
    try:
        target, budget = int(target_raw), int(budget_raw)
    except (TypeError, ValueError):
        return redirect("overview")
    if not 1 <= target <= 1000 or not 1 <= budget <= 10000:
        return redirect("overview")

    worldwide = request.POST.get("worldwide") == "on"
    country_codes = [] if worldwide else [c.lower() for c in request.POST.getlist("countries")]
    valid_codes = {country.code for country in WORLDWIDE_TARGET_COUNTRIES}
    if not worldwide and (not country_codes or not set(country_codes).issubset(valid_codes)):
        return redirect("overview")

    if not _PIPELINE_THREAD_LOCK.acquire(blocking=False):
        return redirect("overview")
    try:
        if PipelineJob.objects.filter(status__in=[PipelineJobStatus.PENDING.value, PipelineJobStatus.RUNNING.value]).exists():
            _PIPELINE_THREAD_LOCK.release()
            return redirect("overview")

        job_id = f"dashboard-{timezone.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        job = PipelineJob.objects.create(
            job_id=job_id,
            mode=PipelineJobMode.LIVE.value,
            status=PipelineJobStatus.PENDING.value,
            target_accepted_leads=target,
            max_credits_budget=budget,
            countries_filter=country_codes,
            checkpoint_state={"remaining_credits": budget, "dashboard_started": True},
        )
        config = PipelineRunConfig(
            target_accepted_leads=target,
            max_credits_budget=budget,
            countries=country_codes,
            worldwide=worldwide,
            mode=PipelineJobMode.LIVE.value,
            live=True,
            confirm_credits=True,
            resume_today=True,
            resume_job_id=job_id,
        )
        thread = threading.Thread(target=_run_pipeline_worker, args=(job_id, config), daemon=True, name=f"pipeline-{job_id}")
        thread.start()
    except Exception:
        _PIPELINE_THREAD_LOCK.release()
        raise
    return redirect("overview")


@require_GET
def pipeline_job_status_view(request, job_id: int):
    job = get_object_or_404(PipelineJob, pk=job_id)
    return JsonResponse({
        "job_id": job.job_id, "status": job.status, "stage": job.current_stage,
        "target": job.target_accepted_leads, "accepted": job.leads_accepted,
        "discovered": job.companies_discovered, "unique_companies": job.unique_companies,
        "researched": job.companies_researched, "qualified": job.companies_qualified,
        "verified_emails": job.emails_verified, "credits_used": job.credits_consumed,
        "credits_budget": job.max_credits_budget, "errors": job.error_log or [],
    })


def overview_dashboard(request):
    jobs = PipelineJob.objects.order_by("-started_at")
    ctx = _nav_context("overview")
    ctx.update({
        "total_companies": Company.objects.count(),
        "researched_companies": CompanyIntelligenceRecord.objects.filter(research_status="COMPLETED").count(),
        "qualified_companies": CompanyIntelligenceRecord.objects.filter(qualification_status=CompanyQualificationStatus.QUALIFIED.value).count(),
        "review_companies": CompanyIntelligenceRecord.objects.filter(qualification_status=CompanyQualificationStatus.REVIEW.value).count(),
        "rejected_companies": CompanyIntelligenceRecord.objects.filter(qualification_status=CompanyQualificationStatus.REJECTED.value).count(),
        "total_leads": Lead.objects.filter(synthetic=False).count(),
        "verified_emails": OutreachLeadRecord.objects.filter(email_verification_status=EmailVerificationStatus.VERIFIED.value).count(),
        "accepted_leads": OutreachLeadRecord.objects.filter(acceptance_status=LeadAcceptanceStatus.ACCEPTED.value).count(),
        "emails_sent": OutreachEmailDraft.objects.filter(approval_status=EmailDraftStatus.SENT.value).count(),
        "calls_logged": CallBriefAndLog.objects.exclude(outcome=CallOutcome.PENDING.value).count(),
        "recent_jobs": jobs[:10],
        "recent_audits": PipelineAuditEntry.objects.order_by("-created_at")[:10],
        "countries": WORLDWIDE_TARGET_COUNTRIES,
        "provider_configured": bool(resolve_bettercontact_api_key()),
        "active_jobs": PipelineJob.objects.filter(status__in=[PipelineJobStatus.PENDING.value, PipelineJobStatus.RUNNING.value]).exists(),
    })
    return render(request, "intelligence/overview.html", ctx)


def discovery_view(request):
    plan = build_master_discovery_plan()
    ctx = _nav_context("discovery")
    ctx.update({"countries": DEFAULT_TARGET_COUNTRIES, "total_arms": plan.total_search_arms,
                "services_count": len(TEC_THA_SERVICES), "plan": plan,
                "jobs": PipelineJob.objects.order_by("-started_at")[:20]})
    return render(request, "intelligence/discovery.html", ctx)


def research_view(request):
    status_filter = request.GET.get("status", "")
    qs = CompanyIntelligenceRecord.objects.select_related("company").order_by("-updated_at")
    if status_filter:
        qs = qs.filter(qualification_status=status_filter)
    records = list(qs[:50])
    for record in records:
        record.evidence_list = list(LeadEvidence.objects.filter(company=record.company).order_by("-collected_at")[:5])
    ctx = _nav_context("research")
    ctx.update({"records": records, "status_filter": status_filter, "total_evidence": LeadEvidence.objects.count()})
    return render(request, "intelligence/research.html", ctx)


def qualified_leads_view(request):
    qs = OutreachLeadRecord.objects.select_related("lead", "company_intelligence", "company_intelligence__company").order_by("-updated_at")
    ctx = _nav_context("leads")
    ctx.update({"outreach_leads": qs[:100], "qualified_companies": CompanyIntelligenceRecord.objects.filter(
        qualification_status=CompanyQualificationStatus.QUALIFIED.value).select_related("company")[:50]})
    return render(request, "intelligence/leads.html", ctx)


def decision_makers_view(request):
    leads = Lead.objects.filter(synthetic=False).select_related("company").order_by("-update_date")[:100]
    outreach_map = {rec.lead_id: rec for rec in OutreachLeadRecord.objects.filter(lead__in=leads)}
    rows = []
    for lead in leads:
        ol = outreach_map.get(lead.pk)
        tier = "VERIFIED" if ol and ol.email_verification_status == EmailVerificationStatus.VERIFIED.value else ("ENRICHED_UNVERIFIED" if lead.email else "DISCOVERED_ONLY")
        rows.append({"lead": lead, "outreach": ol, "contact_tier": tier})
    ctx = _nav_context("decision_makers")
    ctx.update({"rows": rows})
    return render(request, "intelligence/decision_makers.html", ctx)


@require_POST
def email_outreach_view(request):
    flash_msg, flash_err = "", ""
    action = request.POST.get("action", "")
    try:
        if action == "generate_draft":
            ol = get_object_or_404(OutreachLeadRecord, pk=int(request.POST["outreach_lead_id"]))
            draft = generate_personalized_email_draft(ol)
            flash_msg = f"Draft #{draft.pk} generated for {draft.recipient_email}."
        elif action == "update_draft":
            draft = get_object_or_404(OutreachEmailDraft, pk=int(request.POST["draft_id"]))
            update_email_draft(draft, request.POST.get("subject", ""), request.POST.get("body", ""))
            flash_msg = f"Draft #{draft.pk} updated."
        elif action == "approve_draft":
            draft = get_object_or_404(OutreachEmailDraft, pk=int(request.POST["draft_id"]))
            approve_email_draft(draft, reviewer_name="operator")
            flash_msg = f"Draft #{draft.pk} approved."
        elif action == "reject_draft":
            draft = get_object_or_404(OutreachEmailDraft, pk=int(request.POST["draft_id"]))
            reject_email_draft(draft, reason=request.POST.get("reason", "Rejected by operator"))
            flash_msg = f"Draft #{draft.pk} rejected."
        elif action == "cancel_draft":
            draft = get_object_or_404(OutreachEmailDraft, pk=int(request.POST["draft_id"]))
            cancel_email_draft(draft)
            flash_msg = f"Draft #{draft.pk} cancelled."
        elif action == "send_draft":
            draft = get_object_or_404(OutreachEmailDraft, pk=int(request.POST["draft_id"]))
            send_approved_email_draft(draft, adapter=EmailProviderAdapter())
            flash_msg = f"Draft #{draft.pk} processed ({draft.approval_status} via {draft.provider_name})."
        elif action == "suppress_email":
            email = request.POST.get("email", "")
            suppress_email(email, reason=request.POST.get("reason", "Manual suppression"), source="ui")
            flash_msg = f"Suppressed {email}."
    except (OutreachApprovalError, ValueError, KeyError) as exc:
        flash_err = str(exc)
    drafts = OutreachEmailDraft.objects.select_related("outreach_lead", "outreach_lead__lead").order_by("-created_at")[:50]
    eligible = OutreachLeadRecord.objects.filter(email_verification_status=EmailVerificationStatus.VERIFIED.value).select_related("lead", "company_intelligence")[:30]
    ctx = _nav_context("outreach")
    ctx.update({"drafts": drafts, "eligible_leads": eligible, "suppressions": EmailSuppression.objects.order_by("-created_at")[:30],
                "flash_msg": flash_msg, "flash_err": flash_err, "provider_name": os.environ.get("TECTHA_EMAIL_PROVIDER", "DRY_RUN_LOG")})
    return render(request, "intelligence/outreach.html", ctx)


def email_outreach_page(request):
    ctx = _nav_context("outreach")
    ctx.update({"drafts": OutreachEmailDraft.objects.select_related("outreach_lead", "outreach_lead__lead").order_by("-created_at")[:50],
                "eligible_leads": OutreachLeadRecord.objects.filter(email_verification_status=EmailVerificationStatus.VERIFIED.value).select_related("lead", "company_intelligence")[:30],
                "suppressions": EmailSuppression.objects.order_by("-created_at")[:30], "flash_msg": "", "flash_err": "",
                "provider_name": os.environ.get("TECTHA_EMAIL_PROVIDER", "DRY_RUN_LOG")})
    return render(request, "intelligence/outreach.html", ctx)


@require_POST
def calling_workspace_view(request):
    flash_msg = ""
    if request.POST.get("action") == "log_call":
        call_obj = get_object_or_404(CallBriefAndLog, pk=int(request.POST["call_id"]))
        next_dt_str = (request.POST.get("next_followup_at") or "").strip()
        next_dt = timezone.make_aware(datetime.fromisoformat(next_dt_str)) if next_dt_str and len(next_dt_str) == 10 else (datetime.fromisoformat(next_dt_str) if next_dt_str else None)
        record_call_outcome(call_obj, outcome=request.POST.get("outcome", CallOutcome.FOLLOW_UP.value),
                            call_notes=request.POST.get("call_notes", ""), caller_name="operator", next_followup_at=next_dt)
        flash_msg = f"Logged outcome '{call_obj.outcome}' for Call #{call_obj.pk}."
    ctx = _nav_context("calling")
    ctx.update({"queue": get_prioritized_calling_queue(limit=25),
                "history": CallBriefAndLog.objects.exclude(outcome=CallOutcome.PENDING.value).select_related("outreach_lead", "outreach_lead__lead").order_by("-called_at")[:25],
                "outcomes": [c for c in CallOutcome.choices if c[0] != CallOutcome.PENDING.value], "flash_msg": flash_msg})
    return render(request, "intelligence/calling.html", ctx)


def calling_workspace_page(request):
    ctx = _nav_context("calling")
    ctx.update({"queue": get_prioritized_calling_queue(limit=25),
                "history": CallBriefAndLog.objects.exclude(outcome=CallOutcome.PENDING.value).select_related("outreach_lead", "outreach_lead__lead").order_by("-called_at")[:25],
                "outcomes": [c for c in CallOutcome.choices if c[0] != CallOutcome.PENDING.value], "flash_msg": ""})
    return render(request, "intelligence/calling.html", ctx)


@require_POST
def followups_view(request):
    task = get_object_or_404(FollowUpTask, pk=int(request.POST["task_id"]))
    if request.POST.get("action") == "complete_task":
        task.status, task.completed_at = FollowUpTaskStatus.COMPLETED.value, timezone.now()
        task.save(update_fields=["status", "completed_at", "updated_at"])
    elif request.POST.get("action") == "cancel_task":
        task.status = FollowUpTaskStatus.CANCELLED.value
        task.save(update_fields=["status", "updated_at"])
    return redirect("followups")


def followups_page(request):
    ctx = _nav_context("followups")
    ctx.update({"tasks": FollowUpTask.objects.select_related("lead", "outreach_lead").order_by("status", "due_at")[:60]})
    return render(request, "intelligence/followups.html", ctx)


def lead_timeline_view(request, lead_id: int):
    lead = get_object_or_404(Lead.objects.select_related("company"), pk=lead_id)
    ctx = _nav_context("followups")
    ctx.update({"lead": lead, "timeline": get_lead_activity_timeline(lead)})
    return render(request, "intelligence/lead_timeline.html", ctx)


def audit_logs_view(request):
    ctx = _nav_context("audit")
    ctx.update({"entries": PipelineAuditEntry.objects.order_by("-created_at")[:100]})
    return render(request, "intelligence/audit.html", ctx)


def settings_integrations_view(request):
    bc_key = resolve_bettercontact_api_key()
    gemini_key = (os.environ.get("GEMINI_API_KEY") or os.environ.get("OPENOUTFIND_LLM_API_KEY") or "").strip()
    smtp_host = (os.environ.get("OUTSEND_SMTP_HOST") or "").strip()
    email_provider = (os.environ.get("TECTHA_EMAIL_PROVIDER") or "DRY_RUN_LOG").strip().upper()
    integrations = [
        {"name": "BetterContact (Discovery & Enrichment)", "status": "Configured (••••)" if bc_key else "Not Configured", "ok": bool(bc_key)},
        {"name": "Email Delivery Adapter", "status": f"Active: {email_provider}" + (f" ({smtp_host})" if smtp_host else ""), "ok": True},
        {"name": "Gemini / LLM Reasoning", "status": "Configured (••••)" if gemini_key else "Offline / Deterministic Mode", "ok": bool(gemini_key)},
    ]
    ctx = _nav_context("settings")
    ctx.update({"integrations": integrations, "services": TEC_THA_SERVICES.values(), "countries": DEFAULT_TARGET_COUNTRIES})
    return render(request, "intelligence/settings.html", ctx)
