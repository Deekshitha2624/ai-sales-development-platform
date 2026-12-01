
import django

django.setup()

from openoutfind.crm.models import Lead, Deal
from openoutreach.intelligence.models import (
    IntelligenceAssessment,
    ApprovalStatus,
)
from openoutreach.intelligence.evaluator import evaluate_lead_locally_or_ai

lead = Lead.objects.get(pk=8)

existing = IntelligenceAssessment.objects.filter(
    lead=lead,
    human_approval_status=ApprovalStatus.PENDING_REVIEW,
).first()

if existing:
    print(f"Assessment already exists: #{existing.pk}")
else:
    lead_data = {
        "full_name": lead.full_name,
        "job_title": lead.job_title,
        "company_name": lead.company.name if lead.company else "Unknown",
        "company_size": (
            f"{lead.company.employees_min}-{lead.company.employees_max}"
            if lead.company else "not reported"
        ),
        "location": lead.country_code or "Unknown",
        "profile_text": lead.profile_text,
    }

    result = evaluate_lead_locally_or_ai(
        lead_data,
        evidence_records=[],
        ai_caller=None,
    )

    assessment = IntelligenceAssessment.objects.create(
        lead=lead,
        icp_fit_status=result["icp_fit_status"],
        icp_fit_rationale=result["icp_fit_rationale"],
        buying_intent_status=result["buying_intent_status"],
        buying_intent_rationale=result["buying_intent_rationale"],
        confirmed_requirement=result["confirmed_requirement"],
        matched_services=result["matched_services"],
        overall_evidence_quality=result["overall_evidence_quality"],
        overall_verdict=result["overall_verdict"],
        gemini_reasoning=result["gemini_reasoning"],
        human_approval_status=ApprovalStatus.PENDING_REVIEW,
    )

    print(f"Assessment #{assessment.pk} created.")

    print("Verdict:", assessment.overall_verdict)
    print("ICP Fit:", assessment.icp_fit_status)
    print("Buying Intent:", assessment.buying_intent_status)
    print("Evidence Quality:", assessment.overall_evidence_quality)
    print("Matched Services:", assessment.matched_services)
    print("Existing Deals:", Deal.objects.filter(lead=lead).count())
