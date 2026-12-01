# openoutreach/intelligence/admin.py
"""Django admin definitions for LeadEvidence and IntelligenceAssessment."""
from django.contrib import admin
from openoutreach.intelligence.models import IntelligenceAssessment, LeadEvidence


@admin.register(LeadEvidence)
class LeadEvidenceAdmin(admin.ModelAdmin):
    list_display = ("id", "source_type", "lead", "company", "title", "evidence_quality", "collected_at")
    list_filter = ("source_type", "evidence_quality", "evidence_category", "collected_at")
    search_fields = ("title", "source_url", "excerpt")
    readonly_fields = ("collected_at", "content_hash")

    def has_change_permission(self, request, obj=None):
        # LeadEvidence is genuinely immutable
        return False


@admin.register(IntelligenceAssessment)
class IntelligenceAssessmentAdmin(admin.ModelAdmin):
    list_display = (
        "id", "lead", "overall_verdict", "icp_fit_status",
        "buying_intent_status", "human_approval_status", "reviewer", "assessment_timestamp"
    )
    list_filter = ("overall_verdict", "icp_fit_status", "buying_intent_status", "human_approval_status")
    search_fields = ("lead__full_name", "lead__job_title", "icp_fit_rationale", "gemini_reasoning")
    filter_horizontal = ("evidence_items",)
    readonly_fields = ("assessment_timestamp", "reviewed_at")
    actions = ["approve_selected_leads", "reject_selected_leads"]

    @admin.action(description="Approve selected assessments for pipeline (Create QUALIFIED deal)")
    def approve_selected_leads(self, request, queryset):
        from openoutreach.intelligence.quarantine import QuarantineGate
        approved_count = 0
        reviewer_name = request.user.username if request.user.is_authenticated else "admin_operator"
        for assessment in queryset:
            QuarantineGate.approve_lead_for_pipeline(
                assessment=assessment,
                reviewer_name=reviewer_name,
                reviewer_notes="Approved via Django Admin batch action",
            )
            approved_count += 1
        self.message_user(request, f"Successfully approved {approved_count} lead(s) for the pipeline.")

    @admin.action(description="Reject selected assessments from pipeline (Mark FAILED/WRONG_FIT)")
    def reject_selected_leads(self, request, queryset):
        from openoutreach.intelligence.quarantine import QuarantineGate
        rejected_count = 0
        reviewer_name = request.user.username if request.user.is_authenticated else "admin_operator"
        for assessment in queryset:
            QuarantineGate.reject_lead_from_pipeline(
                assessment=assessment,
                reviewer_name=reviewer_name,
                reviewer_notes="Rejected via Django Admin batch action",
            )
            rejected_count += 1
        self.message_user(request, f"Successfully rejected {rejected_count} lead(s) from the pipeline.")
