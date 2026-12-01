# openoutreach/intelligence/models.py
"""Data models for Lead Evidence and Intelligence Assessments."""
from __future__ import annotations

import hashlib
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone


class SourceType(models.TextChoices):
    COMPANY_HOMEPAGE = "COMPANY_HOMEPAGE", "Company Homepage"
    ABOUT_PAGE = "ABOUT_PAGE", "About / Mission Page"
    CAREERS_PAGE = "CAREERS_PAGE", "Careers Page"
    JOB_POSTING = "JOB_POSTING", "Public Job Posting"
    PRESS_RELEASE = "PRESS_RELEASE", "Press Release / News Announcement"
    PUBLIC_ANNOUNCEMENT = "PUBLIC_ANNOUNCEMENT", "Public Announcement"
    PUBLIC_POST = "PUBLIC_POST", "Public Post / Article"
    OTHER = "OTHER", "Other Public Source"


class EvidenceCategory(models.TextChoices):
    CORE_OFFERING = "CORE_OFFERING", "Core Products & Business Model"
    TECH_STACK = "TECH_STACK", "Technology Stack & Infrastructure"
    GROWTH_EXPANSION = "GROWTH_EXPANSION", "Business Growth & Market Expansion"
    HIRING_ACTIVITY = "HIRING_ACTIVITY", "Hiring & Headcount Activity"
    SECURITY_COMPLIANCE = "SECURITY_COMPLIANCE", "Security, Privacy & Compliance"
    PUBLIC_STATEMENT = "PUBLIC_STATEMENT", "Executive Public Statement"
    GENERAL_INFO = "GENERAL_INFO", "General Company Information"


class EvidenceQuality(models.TextChoices):
    HIGH = "HIGH", "High (Direct first-party corporate announcement / official site)"
    MEDIUM = "MEDIUM", "Medium (Secondary reputable public directory / public job board)"
    LOW = "LOW", "Low (Unverified public snippet / stale reference)"


class ICPFitStatus(models.TextChoices):
    STRONG_FIT = "STRONG_FIT", "Strong Fit (Ideal size, industry & decision-maker authority)"
    MODERATE_FIT = "MODERATE_FIT", "Moderate Fit (Acceptable size/industry or secondary buyer)"
    NON_FIT = "NON_FIT", "Non-Fit (Out of ICP bounds)"
    UNKNOWN = "UNKNOWN", "Unknown (Insufficient firmographic data)"


class BuyingIntentStatus(models.TextChoices):
    CONFIRMED_NEED = "CONFIRMED_NEED", "Confirmed Need (Explicit verified requirement / RFP)"
    STRONG_SIGNAL = "STRONG_SIGNAL", "Strong Signal (Active project initiative / direct tech requirement)"
    MODERATE_SIGNAL = "MODERATE_SIGNAL", "Moderate Signal (Relevant indirect evidence e.g. replatforming)"
    WEAK_SIGNAL = "WEAK_SIGNAL", "Weak Signal (General growth, hiring or tech activity)"
    NO_INTENT_DETECTED = "NO_INTENT_DETECTED", "No Intent Detected (Sources checked; no signal found)"
    UNKNOWN = "UNKNOWN", "Unknown (Insufficient public evidence to evaluate)"


class TecThaService(models.TextChoices):
    BUSINESS_CONSULTING = "BUSINESS_CONSULTING", "Business Consulting"
    CUSTOM_SOFTWARE = "CUSTOM_SOFTWARE", "Custom Software Development"
    SAAS_DEVELOPMENT = "SAAS_DEVELOPMENT", "SaaS Development"
    BUSINESS_ANALYTICS = "BUSINESS_ANALYTICS", "Business Analytics"
    CLOUD_APPS = "CLOUD_APPS", "Cloud Application Development"
    MOBILE_APPS = "MOBILE_APPS", "Mobile Application Development"
    SEO = "SEO", "Search Engine Optimization (SEO)"
    IT_CONSULTING = "IT_CONSULTING", "IT Consulting"
    CYBERSECURITY = "CYBERSECURITY", "Cybersecurity"


class OverallVerdict(models.TextChoices):
    FIT = "FIT", "Fit (Meets ICP and Service Match; eligible for approval)"
    REVIEW = "REVIEW", "Review (Uncertain, incomplete data or conflicting signals)"
    NO_FIT = "NO_FIT", "No-Fit (Disqualified on ICP or role mismatch)"


class ApprovalStatus(models.TextChoices):
    PENDING_REVIEW = "PENDING_REVIEW", "Pending Human Review"
    APPROVED = "APPROVED", "Approved for Pipeline Entry"
    REJECTED = "REJECTED", "Rejected from Pipeline Entry"
    AUTO_APPROVED = "AUTO_APPROVED", "Auto-Approved by System Policy"


def compute_evidence_hash(lead_id: int | None, company_id: int | None, source_url: str, excerpt: str) -> str:
    """Deterministic SHA-256 hash across subject, source URL and excerpt."""
    clean_url = (source_url or "").strip().lower()
    clean_excerpt = (excerpt or "").strip()
    raw = f"{lead_id or 0}:{company_id or 0}:{clean_url}:{clean_excerpt}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class ImmutableEvidenceQuerySet(models.QuerySet):
    """QuerySet that strictly prevents bulk modification of LeadEvidence records and ensures hash integrity on bulk_create."""

    def update(self, **kwargs):
        raise ValidationError("LeadEvidence records are immutable and cannot be updated via QuerySet.update().")

    def bulk_update(self, objs, fields, batch_size=None):
        raise ValidationError("LeadEvidence records are immutable and cannot be updated via bulk_update().")

    def bulk_create(self, objs, *args, **kwargs):
        """Ensure all instances have valid, correctly computed content_hash prior to insertion."""
        for obj in objs:
            obj.clean()
            if not obj.content_hash:
                obj.content_hash = compute_evidence_hash(
                    lead_id=obj.lead_id,
                    company_id=obj.company_id,
                    source_url=obj.source_url,
                    excerpt=obj.excerpt,
                )
        return super().bulk_create(objs, *args, **kwargs)


class ImmutableEvidenceManager(models.Manager.from_queryset(ImmutableEvidenceQuerySet)):
    """Manager ensuring all queries enforce evidence immutability."""
    pass


class LeadEvidence(models.Model):
    """Immutable record of publicly gathered evidence for a lead/company.
    
    Once written to the database, an instance cannot be modified (genuine immutability).
    Protected at both model instance (.save()) and QuerySet (.update(), .bulk_update()) levels.
    """

    objects = ImmutableEvidenceManager()

    lead = models.ForeignKey(
        "outfind_crm.Lead",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="evidences",
        db_index=True,
    )
    company = models.ForeignKey(
        "outfind_crm.Company",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="evidences",
        db_index=True,
    )
    source_type = models.CharField(
        max_length=32,
        choices=SourceType.choices,
        default=SourceType.COMPANY_HOMEPAGE,
    )
    source_url = models.URLField(
        max_length=1000,
        help_text="Traceable canonical URL where evidence was gathered.",
    )
    title = models.CharField(
        max_length=300,
        blank=True,
        default="",
        help_text="Title or headline of the evidence source.",
    )
    excerpt = models.TextField(
        help_text="Relevant factual excerpt as published on the public source."
    )
    publication_date = models.DateField(
        null=True,
        blank=True,
        help_text="Explicit publication or posting date if stated, otherwise null.",
    )
    collected_at = models.DateTimeField(
        default=timezone.now,
        editable=False,
    )
    evidence_category = models.CharField(
        max_length=32,
        choices=EvidenceCategory.choices,
        default=EvidenceCategory.GENERAL_INFO,
    )
    content_hash = models.CharField(
        max_length=64,
        unique=True,
        db_index=True,
        editable=False,
        help_text="SHA-256 hash of subject + source_url + excerpt for deduplication.",
    )
    evidence_quality = models.CharField(
        max_length=16,
        choices=EvidenceQuality.choices,
        default=EvidenceQuality.MEDIUM,
    )

    class Meta:
        ordering = ["-collected_at"]
        verbose_name = "Lead Evidence"
        verbose_name_plural = "Lead Evidence Records"

    def clean(self):
        super().clean()
        if not self.lead and not self.company:
            raise ValidationError("LeadEvidence must be linked to either a Lead or a Company.")
        if not self.source_url or not self.source_url.strip():
            raise ValidationError("source_url cannot be empty.")
        if not self.excerpt or not self.excerpt.strip():
            raise ValidationError("excerpt cannot be empty.")

    def save(self, *args, **kwargs):
        # Enforce genuine immutability: once saved (has pk), updates are strictly forbidden.
        if self.pk is not None:
            raise ValidationError(
                f"LeadEvidence (ID {self.pk}) is immutable and cannot be updated. "
                "Store a new evidence record instead."
            )
        self.clean()
        if not self.content_hash:
            self.content_hash = compute_evidence_hash(
                lead_id=self.lead_id,
                company_id=self.company_id,
                source_url=self.source_url,
                excerpt=self.excerpt,
            )
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        # Cascade deletion when Lead/Company is deleted is standard, but manual deletion can be tracked
        super().delete(*args, **kwargs)

    def __str__(self):
        subject = f"Lead#{self.lead_id}" if self.lead_id else f"Company#{self.company_id}"
        return f"[{self.source_type}] {subject} - {self.title[:40] or self.source_url[:40]}"


class IntelligenceAssessment(models.Model):
    """Assessment record for a lead preserving evaluation history.
    
    A Lead may have multiple assessments over time (e.g. re-evaluations under revised rules).
    The latest assessment can be queried via `.order_by('-assessment_timestamp').first()`
    or via `lead.assessments.first()`.
    """

    lead = models.ForeignKey(
        "outfind_crm.Lead",
        on_delete=models.CASCADE,
        related_name="assessments",
        db_index=True,
    )

    # Dimension 1: ICP Fit
    icp_fit_status = models.CharField(
        max_length=32,
        choices=ICPFitStatus.choices,
        default=ICPFitStatus.UNKNOWN,
    )
    icp_fit_rationale = models.TextField(
        help_text="Evaluation based strictly on firmographics, size, and role authority."
    )

    # Dimension 2: Buying Intent
    buying_intent_status = models.CharField(
        max_length=32,
        choices=BuyingIntentStatus.choices,
        default=BuyingIntentStatus.UNKNOWN,
    )
    buying_intent_rationale = models.TextField(
        help_text="Evaluation based strictly on public evidence without assuming outsourcing demand."
    )

    # Dimension 3: Confirmed Need Status
    confirmed_requirement = models.BooleanField(
        default=False,
        help_text="True ONLY if verified evidence explicitly names this requirement.",
    )

    # Dimension 4: Multiple Matched Services
    matched_services = models.JSONField(
        default=list,
        blank=True,
        help_text="List of matched Tec Tha service keys from TecThaService.",
    )

    # Dimension 5: Linked Evidence References
    evidence_items = models.ManyToManyField(
        LeadEvidence,
        blank=True,
        related_name="assessments",
        help_text="Specific evidence records evaluated in this assessment.",
    )

    # Dimension 6: Evidence Quality Assessment
    overall_evidence_quality = models.CharField(
        max_length=16,
        choices=EvidenceQuality.choices,
        default=EvidenceQuality.MEDIUM,
    )

    # Overall Verdict
    overall_verdict = models.CharField(
        max_length=16,
        choices=OverallVerdict.choices,
        default=OverallVerdict.REVIEW,
        db_index=True,
    )

    # AI Reasoning
    gemini_reasoning = models.TextField(
        blank=True,
        default="",
        help_text="Complete structured reasoning output from Gemini qualification.",
    )

    assessment_timestamp = models.DateTimeField(
        default=timezone.now,
        db_index=True,
    )

    # Human Review & Auditing
    human_approval_status = models.CharField(
        max_length=32,
        choices=ApprovalStatus.choices,
        default=ApprovalStatus.PENDING_REVIEW,
        db_index=True,
    )
    reviewer = models.CharField(
        max_length=100,
        blank=True,
        default="",
        help_text="Identifier or email of the reviewer (e.g. operator, auto_policy).",
    )
    reviewer_decision = models.CharField(
        max_length=32,
        blank=True,
        default="",
        help_text="Record of human decision (e.g. APPROVED_FIT, REJECTED_NO_FIT).",
    )
    reviewer_notes = models.TextField(
        blank=True,
        default="",
        help_text="Optional operator notes explaining the review decision.",
    )
    reviewed_at = models.DateTimeField(
        null=True,
        blank=True,
    )

    class Meta:
        ordering = ["-assessment_timestamp"]
        verbose_name = "Intelligence Assessment"
        verbose_name_plural = "Intelligence Assessments"

    def __str__(self):
        return f"Lead#{self.lead_id} Assessment [{self.overall_verdict}] @ {self.assessment_timestamp.strftime('%Y-%m-%d %H:%M')}"


# ---------------------------------------------------------------------------
# Production Autonomous Pipeline Models (Job Tracking, Company Intel, Lead Acceptance, Audit)
# ---------------------------------------------------------------------------

class PipelineJobMode(models.TextChoices):
    DRY_RUN = "DRY_RUN", "Dry Run (Zero API Credits)"
    PILOT = "PILOT", "Controlled Pilot Run"
    LIVE = "LIVE", "Live Production Run"


class PipelineJobStatus(models.TextChoices):
    PENDING = "PENDING", "Pending"
    RUNNING = "RUNNING", "Running"
    COMPLETED = "COMPLETED", "Completed"
    FAILED = "FAILED", "Failed"
    STOPPED_BUDGET = "STOPPED_BUDGET", "Stopped (Budget/Quota Reached)"
    STOPPED_TARGET_REACHED = "STOPPED_TARGET_REACHED", "Stopped (Daily Target Reached)"


class PipelineStage(models.TextChoices):
    DISCOVERY = "DISCOVERY", "Discovery"
    COMPANY_RESEARCH = "COMPANY_RESEARCH", "Company Research"
    QUALIFICATION = "QUALIFICATION", "Qualification"
    DECISION_MAKER_DISCOVERY = "DECISION_MAKER_DISCOVERY", "Decision-Maker Discovery"
    ENRICHMENT = "ENRICHMENT", "Contact Enrichment & Verification"
    ACCEPTANCE = "ACCEPTANCE", "Final Lead Acceptance"
    DONE = "DONE", "Done"


class CompanyQualificationStatus(models.TextChoices):
    QUALIFIED = "QUALIFIED", "Qualified"
    REVIEW = "REVIEW", "Review"
    REJECTED = "REJECTED", "Rejected"


class EmailVerificationStatus(models.TextChoices):
    VERIFIED = "VERIFIED", "Verified (Valid / Deliverable)"
    RISKY = "RISKY", "Risky (Catch-All / Unconfirmed)"
    INVALID = "INVALID", "Invalid / Undeliverable"
    UNKNOWN = "UNKNOWN", "Unknown / Unverified"
    UNAVAILABLE = "UNAVAILABLE", "Unavailable (Not Found)"


class LeadAcceptanceStatus(models.TextChoices):
    PENDING_ENRICHMENT = "PENDING_ENRICHMENT", "Pending Enrichment"
    ACCEPTED = "ACCEPTED", "Accepted (Outreach-Ready)"
    REJECTED = "REJECTED", "Rejected"
    QUARANTINED = "QUARANTINED", "Quarantined (Review Required)"


class PipelineJob(models.Model):
    """Persistent job and stage tracking for autonomous daily lead generation runs."""

    job_id = models.CharField(max_length=64, unique=True, db_index=True)
    mode = models.CharField(max_length=16, choices=PipelineJobMode.choices, default=PipelineJobMode.DRY_RUN)
    status = models.CharField(max_length=32, choices=PipelineJobStatus.choices, default=PipelineJobStatus.PENDING, db_index=True)
    current_stage = models.CharField(max_length=32, choices=PipelineStage.choices, default=PipelineStage.DISCOVERY)

    # Configured targets & safety budgets
    target_accepted_leads = models.PositiveIntegerField(default=100)
    max_credits_budget = models.PositiveIntegerField(default=150)
    max_companies = models.PositiveIntegerField(null=True, blank=True)
    countries_filter = models.JSONField(default=list, blank=True)
    services_filter = models.JSONField(default=list, blank=True)

    # Yield & cost metrics
    companies_discovered = models.PositiveIntegerField(default=0)
    unique_companies = models.PositiveIntegerField(default=0)
    companies_researched = models.PositiveIntegerField(default=0)
    companies_qualified = models.PositiveIntegerField(default=0)
    companies_rejected = models.PositiveIntegerField(default=0)
    companies_review = models.PositiveIntegerField(default=0)
    decision_makers_found = models.PositiveIntegerField(default=0)
    emails_verified = models.PositiveIntegerField(default=0)
    leads_accepted = models.PositiveIntegerField(default=0)
    credits_consumed = models.PositiveIntegerField(default=0)

    country_yield = models.JSONField(default=dict, blank=True)
    service_yield = models.JSONField(default=dict, blank=True)
    rejection_reasons = models.JSONField(default=dict, blank=True)
    error_log = models.JSONField(default=list, blank=True)

    # Recovery checkpoint state
    checkpoint_state = models.JSONField(default=dict, blank=True)

    started_at = models.DateTimeField(default=timezone.now, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-started_at"]
        verbose_name = "Pipeline Job"
        verbose_name_plural = "Pipeline Jobs"

    @property
    def cost_per_accepted_lead(self) -> float:
        if self.leads_accepted == 0:
            return 0.0
        return round(self.credits_consumed / self.leads_accepted, 4)

    def __str__(self):
        return f"Job {self.job_id} [{self.mode} | {self.status}] ({self.leads_accepted}/{self.target_accepted_leads} accepted)"


class CompanyIntelligenceRecord(models.Model):
    """Persistent company-level research, ICP, service-fit, and qualification record."""

    company = models.OneToOneField(
        "outfind_crm.Company",
        on_delete=models.CASCADE,
        related_name="intelligence_record",
    )
    last_job = models.ForeignKey(
        PipelineJob,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="company_records",
    )
    normalized_domain = models.CharField(max_length=255, blank=True, default="", db_index=True)
    normalized_name = models.CharField(max_length=255, blank=True, default="", db_index=True)
    discovery_source = models.CharField(max_length=255, blank=True, default="")

    industry = models.CharField(max_length=150, blank=True, default="")
    business_model = models.CharField(max_length=150, blank=True, default="")
    headcount_display = models.CharField(max_length=64, blank=True, default="UNKNOWN")

    icp_fit_status = models.CharField(max_length=32, choices=ICPFitStatus.choices, default=ICPFitStatus.UNKNOWN)
    icp_fit_rationale = models.TextField(blank=True, default="")

    buying_intent_status = models.CharField(max_length=32, choices=BuyingIntentStatus.choices, default=BuyingIntentStatus.UNKNOWN)
    buying_intent_rationale = models.TextField(blank=True, default="")

    matched_services = models.JSONField(default=list, blank=True)
    service_assessments_json = models.JSONField(default=list, blank=True)
    extracted_signals = models.JSONField(default=list, blank=True)

    qualification_status = models.CharField(
        max_length=16,
        choices=CompanyQualificationStatus.choices,
        default=CompanyQualificationStatus.REVIEW,
        db_index=True,
    )
    decision_rationale = models.TextField(blank=True, default="")

    research_status = models.CharField(max_length=32, default="PENDING")
    research_error = models.TextField(blank=True, default="")
    is_sample_data = models.BooleanField(default=False, db_index=True)

    researched_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at"]
        verbose_name = "Company Intelligence Record"
        verbose_name_plural = "Company Intelligence Records"

    def __str__(self):
        return f"Company#{self.company_id} ({self.normalized_domain or self.normalized_name}) [{self.qualification_status}]"


class OutreachLeadRecord(models.Model):
    """Persistent final acceptance, email verification, and provenance record for a Lead."""

    lead = models.OneToOneField(
        "outfind_crm.Lead",
        on_delete=models.CASCADE,
        related_name="outreach_record",
    )
    company_intelligence = models.ForeignKey(
        CompanyIntelligenceRecord,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="outreach_leads",
    )
    job = models.ForeignKey(
        PipelineJob,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="outreach_leads",
    )

    role_relevance = models.CharField(max_length=32, blank=True, default="")
    matched_services = models.JSONField(default=list, blank=True)
    source_url = models.URLField(max_length=500, blank=True, default="")

    email_verification_status = models.CharField(
        max_length=16,
        choices=EmailVerificationStatus.choices,
        default=EmailVerificationStatus.UNKNOWN,
    )
    provider_email_status = models.CharField(max_length=64, blank=True, default="")

    acceptance_status = models.CharField(
        max_length=32,
        choices=LeadAcceptanceStatus.choices,
        default=LeadAcceptanceStatus.PENDING_ENRICHMENT,
        db_index=True,
    )
    outreach_rationale = models.TextField(blank=True, default="")
    rejection_reason = models.TextField(blank=True, default="")

    credits_spent = models.PositiveIntegerField(default=0)
    is_sample_data = models.BooleanField(default=False, db_index=True)

    accepted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at"]
        verbose_name = "Outreach Lead Record"
        verbose_name_plural = "Outreach Lead Records"

    def __str__(self):
        return f"Lead#{self.lead_id} [{self.acceptance_status} | Email: {self.email_verification_status}]"


class PipelineAuditEntry(models.Model):
    """Immutable audit trail for company qualification, enrichment, and lead acceptance changes."""

    job = models.ForeignKey(
        PipelineJob,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="audit_entries",
    )
    entity_type = models.CharField(max_length=32, db_index=True)  # JOB | COMPANY | LEAD
    entity_id = models.PositiveIntegerField(db_index=True)
    action = models.CharField(max_length=64, db_index=True)
    details = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Pipeline Audit Entry"
        verbose_name_plural = "Pipeline Audit Entries"

    def __str__(self):
        return f"[{self.entity_type}#{self.entity_id}] {self.action} @ {self.created_at.strftime('%Y-%m-%d %H:%M')}"


# ---------------------------------------------------------------------------
# AI Sales Development Platform Models (Outreach, Calling Copilot, Follow-Ups)
# ---------------------------------------------------------------------------

class EmailDraftStatus(models.TextChoices):
    DRAFT = "DRAFT", "Draft (Pending Approval)"
    APPROVED = "APPROVED", "Approved (Ready to Send)"
    REJECTED = "REJECTED", "Rejected"
    SENT = "SENT", "Sent"
    FAILED = "FAILED", "Send Failed"
    CANCELLED = "CANCELLED", "Cancelled"


class CallOutcome(models.TextChoices):
    PENDING = "PENDING", "Pending Call"
    INTERESTED = "INTERESTED", "Interested"
    FOLLOW_UP = "FOLLOW_UP", "Follow-up Scheduled"
    NO_ANSWER = "NO_ANSWER", "No Answer"
    NOT_INTERESTED = "NOT_INTERESTED", "Not Interested"
    WRONG_CONTACT = "WRONG_CONTACT", "Wrong Contact"


class FollowUpTaskType(models.TextChoices):
    EMAIL_FOLLOWUP = "EMAIL_FOLLOWUP", "Email Follow-up"
    CALL_FOLLOWUP = "CALL_FOLLOWUP", "Call Follow-up"
    RESEARCH_REVIEW = "RESEARCH_REVIEW", "Research / ICP Review"


class FollowUpTaskStatus(models.TextChoices):
    OPEN = "OPEN", "Open"
    COMPLETED = "COMPLETED", "Completed"
    CANCELLED = "CANCELLED", "Cancelled"


class EmailSuppression(models.Model):
    """Unsubscribe / suppression list preventing duplicate or unwanted outreach."""

    email = models.EmailField(unique=True, db_index=True)
    reason = models.CharField(max_length=255, blank=True, default="Unsubscribed")
    source = models.CharField(max_length=64, blank=True, default="manual")
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Email Suppression"
        verbose_name_plural = "Email Suppressions"

    def save(self, *args, **kwargs):
        self.email = (self.email or "").strip().lower()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"Suppressed: {self.email} ({self.reason})"


class OutreachEmailDraft(models.Model):
    """Controlled AI-drafted outreach email requiring explicit approval before sending."""

    outreach_lead = models.ForeignKey(
        OutreachLeadRecord,
        on_delete=models.CASCADE,
        related_name="email_drafts",
    )
    recipient_email = models.EmailField(db_index=True)
    subject = models.CharField(max_length=300)
    body = models.TextField()
    evidence_summary = models.TextField(blank=True, default="")

    approval_status = models.CharField(
        max_length=16,
        choices=EmailDraftStatus.choices,
        default=EmailDraftStatus.DRAFT,
        db_index=True,
    )
    approved_by = models.CharField(max_length=100, blank=True, default="")
    approved_at = models.DateTimeField(null=True, blank=True)
    rejection_reason = models.TextField(blank=True, default="")

    provider_name = models.CharField(max_length=64, blank=True, default="DRY_RUN_LOG")
    delivery_status = models.CharField(max_length=64, blank=True, default="PENDING")
    provider_message_id = models.CharField(max_length=200, blank=True, default="")
    provider_response = models.JSONField(default=dict, blank=True)
    error_message = models.TextField(blank=True, default="")

    idempotency_key = models.CharField(max_length=64, unique=True, db_index=True)
    scheduled_followup_at = models.DateTimeField(null=True, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Outreach Email Draft"
        verbose_name_plural = "Outreach Email Drafts"

    def __str__(self):
        return f"Draft#{self.pk} -> {self.recipient_email} [{self.approval_status}]"


class CallBriefAndLog(models.Model):
    """Cold Calling Copilot briefing and recorded call outcome."""

    outreach_lead = models.ForeignKey(
        OutreachLeadRecord,
        on_delete=models.CASCADE,
        related_name="call_logs",
    )
    priority_score = models.IntegerField(default=0, db_index=True)
    opening_statement = models.TextField()
    reason_for_calling = models.TextField()
    discovery_questions = models.JSONField(default=list, blank=True)
    objection_handlers = models.JSONField(default=list, blank=True)

    call_notes = models.TextField(blank=True, default="")
    outcome = models.CharField(
        max_length=24,
        choices=CallOutcome.choices,
        default=CallOutcome.PENDING,
        db_index=True,
    )
    caller_name = models.CharField(max_length=100, blank=True, default="")
    next_followup_at = models.DateTimeField(null=True, blank=True)
    called_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-priority_score", "-created_at"]
        verbose_name = "Call Brief & Log"
        verbose_name_plural = "Call Briefs & Logs"

    def __str__(self):
        return f"Call#{self.pk} Lead#{self.outreach_lead.lead_id} [{self.outcome}]"


class FollowUpTask(models.Model):
    """Central follow-up task and reminder linked to a Lead / OutreachLeadRecord."""

    lead = models.ForeignKey(
        "outfind_crm.Lead",
        on_delete=models.CASCADE,
        related_name="followup_tasks",
    )
    outreach_lead = models.ForeignKey(
        OutreachLeadRecord,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="followup_tasks",
    )
    task_type = models.CharField(
        max_length=24,
        choices=FollowUpTaskType.choices,
        default=FollowUpTaskType.EMAIL_FOLLOWUP,
    )
    title = models.CharField(max_length=255)
    suggested_next_action = models.TextField(blank=True, default="")
    due_at = models.DateTimeField(db_index=True)
    status = models.CharField(
        max_length=16,
        choices=FollowUpTaskStatus.choices,
        default=FollowUpTaskStatus.OPEN,
        db_index=True,
    )
    completed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["status", "due_at"]
        verbose_name = "Follow-Up Task"
        verbose_name_plural = "Follow-Up Tasks"

    def __str__(self):
        return f"Task#{self.pk} [{self.status}] {self.title}"
