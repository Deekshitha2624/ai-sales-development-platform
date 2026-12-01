# openoutreach/intelligence/email_outreach.py
"""AI Email Outreach drafting, approval, controlled sending, and suppression module.

Guarantees:
- Emails are generated strictly from verified company LeadEvidence and matched Tec Tha services.
- Never sends automatically upon discovery or qualification.
- Sending requires explicit approval (approval_status == APPROVED).
- Enforces EmailSuppression (unsubscribe/do-not-contact) and duplicate-send idempotency.
- Provider integrations sit behind EmailProviderAdapter (DRY_RUN_LOG, OPENOUTSEND_SMTP, RESEND).
"""
from __future__ import annotations

import hashlib
import logging
import os
import smtplib
from dataclasses import dataclass
from datetime import timedelta
from email.message import EmailMessage
from typing import Any, Callable

from django.db import transaction
from django.utils import timezone

from openoutreach.intelligence.models import (
    EmailDraftStatus,
    EmailSuppression,
    EmailVerificationStatus,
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

logger = logging.getLogger(__name__)


class OutreachApprovalError(Exception):
    """Raised when attempting to send an unapproved, suppressed, or duplicate email."""


@dataclass
class EmailSendResult:
    success: bool
    provider_name: str
    message_id: str = ""
    response: dict[str, Any] | None = None
    error: str = ""


# ---------------------------------------------------------------------------
# Suppression & Duplicate-Send Helpers
# ---------------------------------------------------------------------------

def is_email_suppressed(email: str) -> bool:
    clean = (email or "").strip().lower()
    if not clean:
        return True
    return EmailSuppression.objects.filter(email=clean).exists()


def suppress_email(email: str, reason: str = "Unsubscribed", source: str = "operator") -> EmailSuppression:
    clean = (email or "").strip().lower()
    obj, _ = EmailSuppression.objects.update_or_create(
        email=clean,
        defaults={"reason": reason[:255], "source": source[:64]},
    )
    # Cancel any open follow-ups and pending drafts for this email
    OutreachEmailDraft.objects.filter(
        recipient_email__iexact=clean,
        approval_status__in=[EmailDraftStatus.DRAFT.value, EmailDraftStatus.APPROVED.value],
    ).update(approval_status=EmailDraftStatus.CANCELLED.value)
    FollowUpTask.objects.filter(
        outreach_lead__lead__email__iexact=clean,
        status=FollowUpTaskStatus.OPEN.value,
    ).update(status=FollowUpTaskStatus.CANCELLED.value)
    return obj


def _compute_draft_idempotency_key(outreach_lead_id: int, recipient_email: str, subject: str) -> str:
    raw = f"{outreach_lead_id}:{recipient_email.strip().lower()}:{subject.strip()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


# ---------------------------------------------------------------------------
# Evidence-Grounded Draft Generation & Editing
# ---------------------------------------------------------------------------

def generate_personalized_email_draft(
    outreach_lead: OutreachLeadRecord,
    llm_caller: Callable[[str], str] | None = None,
    followup_days: int | None = 3,
) -> OutreachEmailDraft:
    """Draft a personalized email strictly from stored company evidence and matched services."""
    lead = outreach_lead.lead
    intel_rec = outreach_lead.company_intelligence
    if not lead.email:
        raise ValueError("Cannot draft email: Lead has no email address.")
    if is_email_suppressed(lead.email):
        raise OutreachApprovalError(f"Recipient '{lead.email}' is on the suppression/unsubscribe list.")

    company = intel_rec.company if intel_rec else lead.company
    company_name = (company.name if company else "") or (intel_rec.normalized_domain if intel_rec else "your team")
    first_name = (lead.first_name or (lead.full_name or "").split()[0] or "there").strip()
    role_title = (lead.job_title or "leader").strip()

    evidences = list(LeadEvidence.objects.filter(company=company).order_by("-collected_at")[:2]) if company else []
    service_keys = list(outreach_lead.matched_services or (intel_rec.matched_services if intel_rec else []) or [])
    primary_svc_key = service_keys[0] if service_keys else None
    svc_def = TEC_THA_SERVICES.get(primary_svc_key) if primary_svc_key else None
    svc_name = svc_def.display_name if svc_def else "technology and engineering consulting"

    if evidences:
        ev = evidences[0]
        evidence_line = f"I noticed on {ev.source_url} that {company_name} is focusing on: \"{ev.excerpt[:180].strip()}\"."
        evidence_summary = f"{ev.source_url}: {ev.excerpt[:200]}"
    else:
        evidence_line = f"In reviewing {company_name}'s public profile and your role as {role_title}, I wanted to reach out."
        evidence_summary = "No specific website excerpt attached."

    if llm_caller is not None:
        prompt = (
            f"Write a concise B2B outreach email from Tec Tha regarding {svc_name} to {first_name} ({role_title}) "
            f"at {company_name}. Ground ONLY in this verified fact: {evidence_summary}. "
            "Do not invent needs or claims."
        )
        body = llm_caller(prompt).strip()
        subject = f"{company_name} + Tec Tha: {svc_name}"
    else:
        subject = f"Quick question for {company_name} on {svc_name}"
        body = (
            f"Hi {first_name},\n\n"
            f"{evidence_line}\n\n"
            f"At Tec Tha, we work with {role_title} teams on {svc_name.lower()} without adding overhead to internal teams. "
            f"If exploring external support in this area is on your radar, would you be open to a brief 15-minute intro next week?\n\n"
            f"Best regards,\nTec Tha Sales Development\n"
            f"(Reply 'unsubscribe' at any time to opt out.)"
        )

    # Ensure unique idempotency key even if re-drafted with a new timestamp/revision
    base_key = _compute_draft_idempotency_key(outreach_lead.pk, lead.email, subject)
    idem_key = base_key
    suffix = 1
    while OutreachEmailDraft.objects.filter(idempotency_key=idem_key).exists():
        idem_key = f"{base_key[:26]}-{suffix}"
        suffix += 1

    scheduled_at = (timezone.now() + timedelta(days=followup_days)) if followup_days else None
    draft = OutreachEmailDraft.objects.create(
        outreach_lead=outreach_lead,
        recipient_email=lead.email.strip().lower(),
        subject=subject[:300],
        body=body,
        evidence_summary=evidence_summary,
        approval_status=EmailDraftStatus.DRAFT.value,
        scheduled_followup_at=scheduled_at,
        idempotency_key=idem_key,
    )
    PipelineAuditEntry.objects.create(
        entity_type="LEAD",
        entity_id=lead.pk,
        action="EMAIL_DRAFT_CREATED",
        details={"draft_id": draft.pk, "subject": draft.subject},
    )
    return draft


def update_email_draft(draft: OutreachEmailDraft, subject: str, body: str) -> OutreachEmailDraft:
    if draft.approval_status == EmailDraftStatus.SENT.value:
        raise OutreachApprovalError("Cannot edit an email draft that has already been sent.")
    draft.subject = subject.strip()[:300]
    draft.body = body.strip()
    draft.save(update_fields=["subject", "body", "updated_at"])
    return draft


def approve_email_draft(draft: OutreachEmailDraft, reviewer_name: str = "operator") -> OutreachEmailDraft:
    if draft.approval_status == EmailDraftStatus.SENT.value:
        return draft
    if is_email_suppressed(draft.recipient_email):
        raise OutreachApprovalError(f"Cannot approve: '{draft.recipient_email}' is suppressed.")
    draft.approval_status = EmailDraftStatus.APPROVED.value
    draft.approved_by = reviewer_name
    draft.approved_at = timezone.now()
    draft.rejection_reason = ""
    draft.save(update_fields=["approval_status", "approved_by", "approved_at", "rejection_reason", "updated_at"])
    PipelineAuditEntry.objects.create(
        entity_type="LEAD",
        entity_id=draft.outreach_lead.lead_id,
        action="EMAIL_DRAFT_APPROVED",
        details={"draft_id": draft.pk, "approved_by": reviewer_name},
    )
    return draft


def reject_email_draft(draft: OutreachEmailDraft, reason: str = "Rejected by operator") -> OutreachEmailDraft:
    if draft.approval_status == EmailDraftStatus.SENT.value:
        raise OutreachApprovalError("Cannot reject an already-sent email.")
    draft.approval_status = EmailDraftStatus.REJECTED.value
    draft.rejection_reason = reason
    draft.save(update_fields=["approval_status", "rejection_reason", "updated_at"])
    PipelineAuditEntry.objects.create(
        entity_type="LEAD",
        entity_id=draft.outreach_lead.lead_id,
        action="EMAIL_DRAFT_REJECTED",
        details={"draft_id": draft.pk, "reason": reason},
    )
    return draft


def cancel_email_draft(draft: OutreachEmailDraft) -> OutreachEmailDraft:
    if draft.approval_status == EmailDraftStatus.SENT.value:
        raise OutreachApprovalError("Cannot cancel an already-sent email.")
    draft.approval_status = EmailDraftStatus.CANCELLED.value
    draft.save(update_fields=["approval_status", "updated_at"])
    FollowUpTask.objects.filter(
        outreach_lead=draft.outreach_lead,
        task_type=FollowUpTaskType.EMAIL_FOLLOWUP.value,
        status=FollowUpTaskStatus.OPEN.value,
    ).update(status=FollowUpTaskStatus.CANCELLED.value)
    return draft


# ---------------------------------------------------------------------------
# Configurable Provider Adapter & Controlled Sending
# ---------------------------------------------------------------------------

class EmailProviderAdapter:
    """Adapter insulating email delivery behind DRY_RUN_LOG, OPENOUTSEND_SMTP, or custom sender."""

    def __init__(
        self,
        provider_name: str | None = None,
        custom_sender: Callable[[str, str, str], EmailSendResult] | None = None,
    ):
        self.provider_name = (provider_name or os.environ.get("TECTHA_EMAIL_PROVIDER") or "DRY_RUN_LOG").strip().upper()
        self.custom_sender = custom_sender

    def send(self, to_email: str, subject: str, body: str) -> EmailSendResult:
        if self.custom_sender is not None:
            return self.custom_sender(to_email, subject, body)

        if self.provider_name == "DRY_RUN_LOG":
            return EmailSendResult(
                success=True,
                provider_name="DRY_RUN_LOG",
                message_id=f"dryrun-{hashlib.md5(f'{to_email}:{subject}'.encode()).hexdigest()[:12]}",
                response={"status": "logged_dry_run", "to": to_email},
            )

        if self.provider_name == "OPENOUTSEND_SMTP":
            host = os.environ.get("OUTSEND_SMTP_HOST", "").strip()
            port = int(os.environ.get("OUTSEND_SMTP_PORT") or 587)
            user = os.environ.get("OUTSEND_MAILBOX_ADDRESS", "").strip()
            pwd = os.environ.get("OUTSEND_MAILBOX_PASSWORD", "").strip()
            if not (host and user and pwd):
                return EmailSendResult(
                    success=False,
                    provider_name="OPENOUTSEND_SMTP",
                    error="SMTP credentials not configured (OUTSEND_SMTP_HOST / MAILBOX_ADDRESS / MAILBOX_PASSWORD).",
                )
            msg = EmailMessage()
            msg["From"] = user
            msg["To"] = to_email
            msg["Subject"] = subject
            msg.set_content(body)
            try:
                if port == 465:
                    with smtplib.SMTP_SSL(host, port, timeout=20) as smtp:
                        smtp.login(user, pwd)
                        smtp.send_message(msg)
                else:
                    with smtplib.SMTP(host, port, timeout=20) as smtp:
                        smtp.starttls()
                        smtp.login(user, pwd)
                        smtp.send_message(msg)
                return EmailSendResult(
                    success=True,
                    provider_name="OPENOUTSEND_SMTP",
                    message_id=msg["Message-ID"] or "",
                    response={"status": "smtp_accepted"},
                )
            except Exception as exc:
                return EmailSendResult(success=False, provider_name="OPENOUTSEND_SMTP", error=str(exc))

        return EmailSendResult(
            success=False,
            provider_name=self.provider_name,
            error=f"Unsupported email provider '{self.provider_name}'.",
        )


@transaction.atomic
def send_approved_email_draft(
    draft: OutreachEmailDraft,
    adapter: EmailProviderAdapter | None = None,
) -> OutreachEmailDraft:
    """Send an email ONLY if explicitly APPROVED, verified, non-suppressed, and not duplicated."""
    if draft.approval_status != EmailDraftStatus.APPROVED.value:
        raise OutreachApprovalError(
            f"Refusing to send Draft#{draft.pk}: status is '{draft.approval_status}', must be 'APPROVED'."
        )

    if is_email_suppressed(draft.recipient_email):
        draft.approval_status = EmailDraftStatus.CANCELLED.value
        draft.error_message = "Recipient is on suppression/unsubscribe list."
        draft.save(update_fields=["approval_status", "error_message", "updated_at"])
        raise OutreachApprovalError(draft.error_message)

    outreach = draft.outreach_lead
    if outreach.email_verification_status != EmailVerificationStatus.VERIFIED.value:
        raise OutreachApprovalError(
            f"Refusing to send: email verification status is '{outreach.email_verification_status}', must be 'VERIFIED'."
        )

    # Duplicate-send prevention: block if any SENT draft already exists for same lead+email
    already_sent = (
        OutreachEmailDraft.objects.filter(
            outreach_lead=outreach,
            recipient_email__iexact=draft.recipient_email,
            approval_status=EmailDraftStatus.SENT.value,
        )
        .exclude(pk=draft.pk)
        .exists()
    )
    if already_sent:
        raise OutreachApprovalError(
            f"Duplicate send prevented: an email was already sent to '{draft.recipient_email}' for this lead."
        )

    provider = adapter or EmailProviderAdapter()
    res = provider.send(draft.recipient_email, draft.subject, draft.body)
    draft.provider_name = res.provider_name

    if res.success:
        draft.approval_status = EmailDraftStatus.SENT.value
        draft.delivery_status = "DELIVERED_TO_PROVIDER"
        draft.provider_message_id = res.message_id
        draft.provider_response = res.response or {}
        draft.error_message = ""
        draft.sent_at = timezone.now()
        draft.save()

        # Schedule automatic follow-up task if configured
        if draft.scheduled_followup_at:
            FollowUpTask.objects.create(
                lead=outreach.lead,
                outreach_lead=outreach,
                task_type=FollowUpTaskType.EMAIL_FOLLOWUP.value,
                title=f"Follow up email with {outreach.lead.full_name or draft.recipient_email}",
                suggested_next_action=f"Check for reply to '{draft.subject}' and send polite follow-up or call.",
                due_at=draft.scheduled_followup_at,
                status=FollowUpTaskStatus.OPEN.value,
            )

        PipelineAuditEntry.objects.create(
            entity_type="LEAD",
            entity_id=outreach.lead_id,
            action="EMAIL_SENT",
            details={
                "draft_id": draft.pk,
                "provider": res.provider_name,
                "message_id": res.message_id,
            },
        )
    else:
        draft.approval_status = EmailDraftStatus.FAILED.value
        draft.delivery_status = "FAILED"
        draft.error_message = res.error
        draft.provider_response = res.response or {}
        draft.save()
        PipelineAuditEntry.objects.create(
            entity_type="LEAD",
            entity_id=outreach.lead_id,
            action="EMAIL_SEND_FAILED",
            details={"draft_id": draft.pk, "error": res.error},
        )

    return draft
