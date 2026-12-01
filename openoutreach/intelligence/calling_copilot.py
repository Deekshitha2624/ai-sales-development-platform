# openoutreach/intelligence/calling_copilot.py
"""Cold Calling Copilot and Follow-Up Management for Tec Tha SDRs.

Generates evidence-grounded call briefs, prioritized calling queues,
records human call outcomes, manages follow-up tasks, and consolidates
the central lead activity timeline.
Does NOT perform autonomous voice calling or automated dialing.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from django.db import transaction
from django.utils import timezone

from openoutfind.crm.models import Lead
from openoutreach.intelligence.models import (
    BuyingIntentStatus,
    CallBriefAndLog,
    CallOutcome,
    CompanyQualificationStatus,
    EmailDraftStatus,
    FollowUpTask,
    FollowUpTaskStatus,
    FollowUpTaskType,
    LeadAcceptanceStatus,
    LeadEvidence,
    OutreachEmailDraft,
    OutreachLeadRecord,
    PipelineAuditEntry,
)
from openoutreach.intelligence.services import TEC_THA_SERVICES


SERVICE_DISCOVERY_QUESTIONS: dict[str, list[str]] = {
    "CUSTOM_SOFTWARE": [
        "Where are internal manual workflows or legacy integrations slowing down your engineering or operations team?",
        "Are there backlog items your internal team hasn't had capacity to build?",
    ],
    "SAAS_DEVELOPMENT": [
        "What architectural or multi-tenant scaling bottlenecks are top of mind on your product roadmap?",
        "Are you looking to accelerate specific customer-facing features this quarter?",
    ],
    "CLOUD_APPS": [
        "How is your team currently managing cloud migration, uptime, and infrastructure costs across AWS/GCP/Azure?",
        "Are there legacy on-premise workloads you are planning to modernize?",
    ],
    "BUSINESS_CONSULTING": [
        "Which operational processes are creating the biggest friction as the company scales?",
        "How are you aligning technology investments with your operational KPIs?",
    ],
    "BUSINESS_ANALYTICS": [
        "Where are your teams still relying on manual spreadsheets or siloed reporting?",
        "What executive KPIs are hardest to track in real time today?",
    ],
    "MOBILE_APPS": [
        "Are your field teams or customers asking for mobile capabilities that your web portal doesn't cover well?",
        "Are you evaluating native or cross-platform mobile development?",
    ],
    "SEO": [
        "How has organic search traffic performed since your recent site updates or migrations?",
        "Are technical SEO bottlenecks limiting inbound B2B lead discovery?",
    ],
    "IT_CONSULTING": [
        "Are you evaluating vendor consolidation or an infrastructure roadmap audit this year?",
        "Where do you need independent technical advisory before committing to new systems?",
    ],
    "CYBERSECURITY": [
        "What compliance milestones (SOC 2, ISO 27001, HIPAA) or security questionnaires are coming up?",
        "When did your team last run an external application security or penetration assessment?",
    ],
}

DEFAULT_OBJECTION_HANDLERS: list[dict[str, str]] = [
    {
        "objection": "We have an in-house team handling this.",
        "response": "That makes complete sense — most of our clients do. We typically plug in as specialized capacity for high-priority backlogs or audits without adding permanent headcount.",
    },
    {
        "objection": "Not a priority right now / call back later.",
        "response": "Understood. Would it be helpful if I send a brief 2-line summary of what we noticed on your site and check back in next month?",
    },
    {
        "objection": "Send me an email.",
        "response": "Happy to — I'll send over a concise note referencing the specific initiative we saw. What's the best focus area to highlight?",
    },
]


def _compute_call_priority(outreach_lead: OutreachLeadRecord) -> int:
    score = 0
    if outreach_lead.acceptance_status == LeadAcceptanceStatus.ACCEPTED.value:
        score += 50
    intel = outreach_lead.company_intelligence
    if intel:
        if intel.qualification_status == CompanyQualificationStatus.QUALIFIED.value:
            score += 30
        if intel.buying_intent_status == BuyingIntentStatus.CONFIRMED_NEED.value:
            score += 40
        elif intel.buying_intent_status == BuyingIntentStatus.STRONG_SIGNAL.value:
            score += 25
        elif intel.buying_intent_status == BuyingIntentStatus.MODERATE_SIGNAL.value:
            score += 10
    if outreach_lead.role_relevance == "DIRECT_BUYER":
        score += 20
    return score


def generate_call_brief(outreach_lead: OutreachLeadRecord) -> CallBriefAndLog:
    """Create or return an evidence-grounded Cold Calling Copilot brief for a lead."""
    existing = CallBriefAndLog.objects.filter(
        outreach_lead=outreach_lead,
        outcome=CallOutcome.PENDING.value,
    ).first()
    if existing:
        return existing

    lead = outreach_lead.lead
    intel = outreach_lead.company_intelligence
    company = intel.company if intel else lead.company
    company_name = (company.name if company else "") or (intel.normalized_domain if intel else "your company")
    first_name = (lead.first_name or (lead.full_name or "").split()[0] or "there").strip()
    role_title = (lead.job_title or "leader").strip()

    evidences = list(LeadEvidence.objects.filter(company=company).order_by("-collected_at")[:2]) if company else []
    service_keys = list(outreach_lead.matched_services or (intel.matched_services if intel else []) or [])
    primary_svc = service_keys[0] if service_keys else None
    svc_name = TEC_THA_SERVICES[primary_svc].display_name if primary_svc in TEC_THA_SERVICES else "technology consulting"

    if evidences:
        ev = evidences[0]
        reason = f"Public evidence from {ev.source_url}: \"{ev.excerpt[:200]}\" (aligned with {svc_name})."
        opening = (
            f"Hi {first_name}, this is Tec Tha calling. I noticed on {company_name}'s site ({ev.source_url}) "
            f"your focus around {svc_name.lower()} — do you have 30 seconds for why I reached out?"
        )
    else:
        reason = f"Role match ({role_title}) at {company_name}; no specific public project evidence recorded yet."
        opening = (
            f"Hi {first_name}, this is Tec Tha calling. I'm reaching out to {role_title}s at companies like {company_name} "
            f"to share how we support {svc_name.lower()} initiatives — do you have a quick moment?"
        )

    questions: list[str] = []
    for sk in service_keys[:2]:
        questions.extend(SERVICE_DISCOVERY_QUESTIONS.get(sk, []))
    if not questions:
        questions = SERVICE_DISCOVERY_QUESTIONS["CUSTOM_SOFTWARE"]

    brief = CallBriefAndLog.objects.create(
        outreach_lead=outreach_lead,
        priority_score=_compute_call_priority(outreach_lead),
        opening_statement=opening,
        reason_for_calling=reason,
        discovery_questions=questions[:4],
        objection_handlers=DEFAULT_OBJECTION_HANDLERS,
        outcome=CallOutcome.PENDING.value,
    )
    return brief


def get_prioritized_calling_queue(limit: int = 25) -> list[CallBriefAndLog]:
    """Ensure briefs exist for qualified/accepted leads and return prioritized pending queue."""
    eligible = (
        OutreachLeadRecord.objects.filter(
            is_sample_data=False,
            acceptance_status__in=[LeadAcceptanceStatus.ACCEPTED.value, LeadAcceptanceStatus.PENDING_ENRICHMENT.value],
        )
        .select_related("lead", "company_intelligence", "company_intelligence__company")
        .order_by("-accepted_at", "-created_at")[:limit]
    )
    for ol in eligible:
        has_any = CallBriefAndLog.objects.filter(outreach_lead=ol).exists()
        if not has_any:
            generate_call_brief(ol)

    return list(
        CallBriefAndLog.objects.filter(outcome=CallOutcome.PENDING.value)
        .select_related("outreach_lead", "outreach_lead__lead", "outreach_lead__company_intelligence")
        .order_by("-priority_score", "-created_at")[:limit]
    )


@transaction.atomic
def record_call_outcome(
    call_log: CallBriefAndLog,
    outcome: str,
    call_notes: str = "",
    caller_name: str = "operator",
    next_followup_at: datetime | None = None,
) -> CallBriefAndLog:
    """Record a human call outcome and automatically schedule FollowUpTask if applicable."""
    if outcome not in CallOutcome.values:
        raise ValueError(f"Invalid call outcome '{outcome}'.")

    call_log.outcome = outcome
    call_log.call_notes = call_notes.strip()
    call_log.caller_name = caller_name.strip()
    call_log.called_at = timezone.now()

    if next_followup_at is None and outcome in (CallOutcome.FOLLOW_UP.value, CallOutcome.NO_ANSWER.value, CallOutcome.INTERESTED.value):
        days = 1 if outcome == CallOutcome.INTERESTED.value else 2
        next_followup_at = timezone.now() + timedelta(days=days)

    call_log.next_followup_at = next_followup_at
    call_log.save()

    lead = call_log.outreach_lead.lead
    if next_followup_at and outcome not in (CallOutcome.NOT_INTERESTED.value, CallOutcome.WRONG_CONTACT.value):
        FollowUpTask.objects.create(
            lead=lead,
            outreach_lead=call_log.outreach_lead,
            task_type=FollowUpTaskType.CALL_FOLLOWUP.value,
            title=f"Call follow-up ({outcome}) with {lead.full_name or f'Lead#{lead.pk}'}",
            suggested_next_action=call_notes or f"Follow up on {outcome} call outcome.",
            due_at=next_followup_at,
            status=FollowUpTaskStatus.OPEN.value,
        )

    PipelineAuditEntry.objects.create(
        entity_type="LEAD",
        entity_id=lead.pk,
        action=f"CALL_LOGGED_{outcome}",
        details={"call_id": call_log.pk, "caller": caller_name, "notes": call_notes[:200]},
    )
    return call_log


def get_lead_activity_timeline(lead: Lead) -> list[dict[str, Any]]:
    """Build unified chronological activity timeline for a Lead."""
    events: list[dict[str, Any]] = []

    if lead.company:
        for ev in LeadEvidence.objects.filter(company=lead.company):
            events.append({
                "timestamp": ev.collected_at,
                "kind": "EVIDENCE",
                "summary": f"[{ev.source_type}] {ev.source_url}",
                "detail": ev.excerpt[:200],
            })

    for draft in OutreachEmailDraft.objects.filter(outreach_lead__lead=lead):
        events.append({
            "timestamp": draft.sent_at or draft.created_at,
            "kind": "EMAIL",
            "summary": f"Email [{draft.approval_status}] -> {draft.recipient_email}",
            "detail": draft.subject,
        })

    for call in CallBriefAndLog.objects.filter(outreach_lead__lead=lead):
        events.append({
            "timestamp": call.called_at or call.created_at,
            "kind": "CALL",
            "summary": f"Call [{call.outcome}]",
            "detail": call.call_notes or call.reason_for_calling[:180],
        })

    for task in FollowUpTask.objects.filter(lead=lead):
        events.append({
            "timestamp": task.completed_at or task.due_at,
            "kind": "FOLLOWUP_TASK",
            "summary": f"Task [{task.status}] {task.title}",
            "detail": task.suggested_next_action[:180],
        })

    for audit in PipelineAuditEntry.objects.filter(entity_type="LEAD", entity_id=lead.pk):
        events.append({
            "timestamp": audit.created_at,
            "kind": "AUDIT",
            "summary": audit.action,
            "detail": str(audit.details)[:180],
        })

    events.sort(key=lambda e: e["timestamp"], reverse=True)
    return events
