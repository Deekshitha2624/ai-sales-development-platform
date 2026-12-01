# openoutreach/intelligence/views.py
"""SaaS Web Interface Views for the Tec Tha AI Sales Development Platform."""
from __future__ import annotations

import os
from datetime import datetime
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from openoutfind.crm.models import Company, Lead
from openoutreach.intelligence.calling_copilot import (
    generate_call_brief,
    get_lead_activity_timeline,
    get_prioritized_calling_queue,
    record_call_outcome,
)
from openoutreach.intelligence.discovery_planner import (
    DEFAULT_TARGET_COUNTRIES,
    build_master_discovery_plan,
)
from openoutreach.intelligence.email_outreach import (
    EmailProviderAdapter,
    OutreachApprovalError,
    approve_email_draft,
    cancel_email_draft,
    generate_personalized_email_draft,
    reject_email_draft,
    send_approved_email_draft,
    suppress_email,
    update_email_draft,
)
from openoutreach.intelligence.models import (
    CallBriefAndLog,
    CallOutcome,
    CompanyIntelligenceRecord,
    CompanyQualificationStatus,
    EmailDraftStatus,
    EmailSuppression,
    EmailVerificationStatus,
    FollowUpTask,
    FollowUpTaskStatus,
    LeadAcceptanceStatus,
    LeadEvidence,
    OutreachEmailDraft,
    OutreachLeadRecord,
    PipelineAuditEntry,
    PipelineJob,
)
from openoutreach.intelligence.production_pipeline import (
    get_daily_accepted_count,
    resolve_bettercontact_api_key,
)
from openoutreach.intelligence.services import TEC_THA_SERVICES


def _nav_context(active: str) -> dict:
    return {
        "active_nav": active,
        "daily_accepted": get_daily_accepted_count(),
        "open_tasks_count": FollowUpTask.objects.filter(status=FollowUpTaskStatus.OPEN.value).count(),
        "pending_drafts_count": OutreachEmailDraft.objects.filter(approval_status=EmailDraftStatus.DRAFT.value).count(),
    }


def overview_dashboard(request):
    """1. Overview Dashboard: metrics strictly derived from actual database records."""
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
        "recent_jobs": PipelineJob.objects.order_by("-started_at")[:5],
        "recent_audits": PipelineAuditEntry.objects.order_by("-created_at")[:10],
    })
    return render(request, "intelligence/overview.html", ctx)


def discovery_view(request):
    """2. Company Discovery: multi-country planner arms and persisted discovery jobs."""
    plan = build_master_discovery_plan()
    ctx = _nav_context("discovery")
    ctx.update({
        "countries": DEFAULT_TARGET_COUNTRIES,
        "total_arms": plan.total_search_arms,
        "services_count": len(TEC_THA_SERVICES),
        "plan": plan,
        "jobs": PipelineJob.objects.order_by("-started_at")[:20],
    })
    return render(request, "intelligence/discovery.html", ctx)


def research_view(request):
    """3. Company Research & Evidence: company profiles, evidence URLs, excerpts, confidence."""
    status_filter = request.GET.get("status", "")
    qs = CompanyIntelligenceRecord.objects.select_related("company").order_by("-updated_at")
    if status_filter:
        qs = qs.filter(qualification_status=status_filter)
    records = list(qs[:50])
    for r in records:
        r.evidence_list = list(LeadEvidence.objects.filter(company=r.company).order_by("-collected_at")[:5])
    ctx = _nav_context("research")
    ctx.update({
        "records": records,
        "status_filter": status_filter,
        "total_evidence": LeadEvidence.objects.count(),
    })
    return render(request, "intelligence/research.html", ctx)


def qualified_leads_view(request):
    """4. Qualified Leads: ICP, service fit, buying intent, verification status, outreach rationale."""
    qs = (
        OutreachLeadRecord.objects.select_related("lead", "company_intelligence", "company_intelligence__company")
        .order_by("-updated_at")
    )
    ctx = _nav_context("leads")
    ctx.update({
        "outreach_leads": qs[:100],
        "qualified_companies": CompanyIntelligenceRecord.objects.filter(
            qualification_status=CompanyQualificationStatus.QUALIFIED.value
        ).select_related("company")[:50],
    })
    return render(request, "intelligence/leads.html", ctx)


def decision_makers_view(request):
    """5. Decision-Makers: discovered, enriched, and verified contacts without fabricated details."""
    leads = Lead.objects.filter(synthetic=False).select_related("company").order_by("-update_date")[:100]
    outreach_map = {
        rec.lead_id: rec
        for rec in OutreachLeadRecord.objects.filter(lead__in=leads)
    }
    rows = []
    for lead in leads:
        ol = outreach_map.get(lead.pk)
        if ol and ol.email_verification_status == EmailVerificationStatus.VERIFIED.value:
            contact_tier = "VERIFIED"
        elif lead.email:
            contact_tier = "ENRICHED_UNVERIFIED"
        else:
            contact_tier = "DISCOVERED_ONLY"
        rows.append({"lead": lead, "outreach": ol, "contact_tier": contact_tier})

    ctx = _nav_context("decision_makers")
    ctx.update({"rows": rows})
    return render(request, "intelligence/decision_makers.html", ctx)


@csrf_exempt
def email_outreach_view(request):
    """6. AI Email Outreach: draft generation, editing, preview, explicit approval, controlled send."""
    flash_msg = ""
    flash_err = ""

    if request.method == "POST":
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
        except (OutreachApprovalError, ValueError) as exc:
            flash_err = str(exc)

    drafts = OutreachEmailDraft.objects.select_related("outreach_lead", "outreach_lead__lead").order_by("-created_at")[:50]
    eligible_leads = OutreachLeadRecord.objects.filter(
        email_verification_status=EmailVerificationStatus.VERIFIED.value
    ).select_related("lead", "company_intelligence")[:30]
    suppressions = EmailSuppression.objects.order_by("-created_at")[:30]

    ctx = _nav_context("outreach")
    ctx.update({
        "drafts": drafts,
        "eligible_leads": eligible_leads,
        "suppressions": suppressions,
        "flash_msg": flash_msg,
        "flash_err": flash_err,
        "provider_name": os.environ.get("TECTHA_EMAIL_PROVIDER", "DRY_RUN_LOG"),
    })
    return render(request, "intelligence/outreach.html", ctx)


@csrf_exempt
def calling_workspace_view(request):
    """7. Cold Calling Copilot Workspace: prioritized queue, brief, objection handlers, outcome log."""
    flash_msg = ""
    if request.method == "POST":
        action = request.POST.get("action", "")
        if action == "log_call":
            call_obj = get_object_or_404(CallBriefAndLog, pk=int(request.POST["call_id"]))
            next_dt_str = (request.POST.get("next_followup_at") or "").strip()
            next_dt = None
            if next_dt_str:
                next_dt = timezone.make_aware(datetime.fromisoformat(next_dt_str)) if len(next_dt_str) == 10 else datetime.fromisoformat(next_dt_str)
            record_call_outcome(
                call_obj,
                outcome=request.POST.get("outcome", CallOutcome.FOLLOW_UP.value),
                call_notes=request.POST.get("call_notes", ""),
                caller_name="operator",
                next_followup_at=next_dt,
            )
            flash_msg = f"Logged outcome '{call_obj.outcome}' for Call #{call_obj.pk}."

    queue = get_prioritized_calling_queue(limit=25)
    history = (
        CallBriefAndLog.objects.exclude(outcome=CallOutcome.PENDING.value)
        .select_related("outreach_lead", "outreach_lead__lead")
        .order_by("-called_at")[:25]
    )
    ctx = _nav_context("calling")
    ctx.update({
        "queue": queue,
        "history": history,
        "outcomes": [c for c in CallOutcome.choices if c[0] != CallOutcome.PENDING.value],
        "flash_msg": flash_msg,
    })
    return render(request, "intelligence/calling.html", ctx)


@csrf_exempt
def followups_view(request):
    """8. Follow-Up Tasks & Reminders."""
    flash_msg = ""
    if request.method == "POST":
        task = get_object_or_404(FollowUpTask, pk=int(request.POST["task_id"]))
        action = request.POST.get("action", "")
        if action == "complete_task":
            task.status = FollowUpTaskStatus.COMPLETED.value
            task.completed_at = timezone.now()
            task.save(update_fields=["status", "completed_at", "updated_at"])
            flash_msg = f"Completed task #{task.pk}."
        elif action == "cancel_task":
            task.status = FollowUpTaskStatus.CANCELLED.value
            task.save(update_fields=["status", "updated_at"])
            flash_msg = f"Cancelled task #{task.pk}."

    tasks = FollowUpTask.objects.select_related("lead", "outreach_lead").order_by("status", "due_at")[:60]
    ctx = _nav_context("followups")
    ctx.update({"tasks": tasks, "flash_msg": flash_msg})
    return render(request, "intelligence/followups.html", ctx)


def lead_timeline_view(request, lead_id: int):
    """Central Lead Activity Timeline view."""
    lead = get_object_or_404(Lead.objects.select_related("company"), pk=lead_id)
    timeline = get_lead_activity_timeline(lead)
    ctx = _nav_context("followups")
    ctx.update({"lead": lead, "timeline": timeline})
    return render(request, "intelligence/lead_timeline.html", ctx)


def audit_logs_view(request):
    """9. Activity & Audit Logs."""
    entries = PipelineAuditEntry.objects.order_by("-created_at")[:100]
    ctx = _nav_context("audit")
    ctx.update({"entries": entries})
    return render(request, "intelligence/audit.html", ctx)


def settings_integrations_view(request):
    """10. Settings & Integrations (all secrets strictly masked, never exposed)."""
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
    ctx.update({
        "integrations": integrations,
        "services": TEC_THA_SERVICES.values(),
        "countries": DEFAULT_TARGET_COUNTRIES,
    })
    return render(request, "intelligence/settings.html", ctx)
