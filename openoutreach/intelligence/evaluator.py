# openoutreach/intelligence/evaluator.py
"""Intelligence Assessment Engine with Gemini Integration.

Combines firmographic facts, collected evidence, role mapping and Tec Tha service criteria.
Produces explainable assessments separating ICP Fit, Buying Intent, Service Match, and Verdict.
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any, Callable

from django.utils import timezone

from openoutreach.intelligence.models import (
    ApprovalStatus,
    BuyingIntentStatus,
    EvidenceQuality,
    ICPFitStatus,
    IntelligenceAssessment,
    LeadEvidence,
    OverallVerdict,
    TecThaService,
)
from openoutreach.intelligence.services import (
    TEC_THA_SERVICES,
    assess_role_relevance,
    map_role_to_potential_services,
)

logger = logging.getLogger(__name__)


def build_evaluation_prompt(
    lead_data: dict[str, Any],
    evidence_records: list[dict[str, Any]],
    product_docs_content: str,
    campaign_target_content: str,
) -> str:
    """Build structured evaluation prompt instructing Gemini to evaluate strictly against verified facts."""
    return f"""You are the Lead Intelligence Qualification Agent for Tec Tha, an AI and technology consulting firm.

Evaluate the prospective lead strictly using verified facts. Do NOT hallucinate buying requirements, client budgets, or technical needs.

### TEC THA VERIFIED SERVICES (All 9 Verified Services Eligible):
1. Business Consulting
2. Custom Software Development
3. SaaS Development
4. Business Analytics
5. Cloud Application Development
6. Mobile Application Development
7. Search Engine Optimization (SEO)
8. IT Consulting
9. Cybersecurity

### TARGET CUSTOMER PROFILE (CAMPAIGN GUIDELINES):
{campaign_target_content}

### TEC THA CAPABILITIES (KNOWLEDGE BASE):
{product_docs_content}

### PROSPECT CANDIDATE INFORMATION:
- Name: {lead_data.get('full_name') or 'Unknown'}
- Title: {lead_data.get('job_title') or 'Unknown'}
- Company: {lead_data.get('company_name') or 'Unknown'}
- Company Headcount: {lead_data.get('company_size') or 'Unknown'}
- Location: {lead_data.get('location') or 'Unknown'}
- Profile Text: {lead_data.get('profile_text') or 'None'}

### COLLECTED PUBLIC EVIDENCE:
{json.dumps(evidence_records, indent=2) if evidence_records else "No public web evidence collected yet."}

### EVALUATION RULES:
1. SEPARATE ICP FIT FROM BUYING INTENT:
   - A prospect CAN be a FIT even if there is NO explicit buying intent detected.
   - Do NOT reject a lead merely because no public buying intent was found.
2. BUYING INTENT STATUSES:
   - CONFIRMED_NEED: Explicit proof of a project/procurement requirement.
   - STRONG_SIGNAL: Strong evidence pointing directly to active tech initiatives.
   - MODERATE_SIGNAL: Relevant but indirect evidence (e.g. replatforming, tech shift).
   - WEAK_SIGNAL: General growth, hiring, or standard updates (NOTE: hiring does NOT prove outsourcing demand).
   - NO_INTENT_DETECTED: Sources were reviewed, no buying signal found.
   - UNKNOWN: Insufficient information to make an assessment.
3. DECISION RULES:
   - FIT: The prospect matches Tec Tha's ICP (size 15-1,000, target industry, relevant decision-maker authority) AND matches one or more of the 9 Tec Tha services.
   - REVIEW: Essential data is missing (e.g. unknown company size, ambiguous role), contradictory evidence exists, or human evaluation is required.
   - NO_FIT: Prospect is definitively outside ICP (e.g. company size < 15 or > 1,000 employees, competitor software agency / dev shop, or completely outside ICP criteria).
4. SERVICE-SPECIFIC ROLE MATCHING:
   - Match the decision maker to the service they can buy (e.g. Marketing Director -> SEO / Analytics; CTO -> Custom Software / SaaS / Cloud Apps; CISO -> Cybersecurity).

Respond with valid JSON matching this schema:
{{
  "icp_fit_status": "STRONG_FIT" | "MODERATE_FIT" | "NON_FIT" | "UNKNOWN",
  "icp_fit_rationale": "Factual rationale for ICP status...",
  "buying_intent_status": "CONFIRMED_NEED" | "STRONG_SIGNAL" | "MODERATE_SIGNAL" | "WEAK_SIGNAL" | "NO_INTENT_DETECTED" | "UNKNOWN",
  "buying_intent_rationale": "Factual rationale for intent without assuming outsourcing...",
  "confirmed_requirement": true | false,
  "matched_services": ["CUSTOM_SOFTWARE", "SAAS_DEVELOPMENT", ...],
  "overall_evidence_quality": "HIGH" | "MEDIUM" | "LOW",
  "overall_verdict": "FIT" | "REVIEW" | "NO_FIT",
  "gemini_reasoning": "Comprehensive explanation of decision..."
}}
"""


def evaluate_lead_locally_or_ai(
    lead_data: dict[str, Any],
    evidence_records: list[dict[str, Any]],
    ai_caller: Callable[[str], str] | None = None,
    product_docs: str = "",
    campaign_target: str = "",
) -> dict[str, Any]:
    """Execute intelligence evaluation with deterministic guardrails and optional LLM caller."""
    job_title = (lead_data.get("job_title") or "").strip()
    company_size_str = str(lead_data.get("company_size") or "").lower()

    # Assess role relevance in context
    relevance_cat, potential_services, role_explanation = assess_role_relevance(job_title)

    # Rule Guardrail 1: Non-technical roles (HR, Legal, Recruiting)
    # They are NOT blindly marked NO_FIT; if there is no company evidence of business consulting
    # or specific workflow need, they are classified as REVIEW or MODERATE_FIT depending on company fit.
    if relevance_cat == "NON_TECHNICAL_INDIRECT":
        has_biz_evidence = any("consulting" in e.get("excerpt", "").lower() or "transformation" in e.get("excerpt", "").lower() for e in evidence_records)
        return {
            "icp_fit_status": ICPFitStatus.MODERATE_FIT.value if has_biz_evidence else ICPFitStatus.NON_FIT.value,
            "icp_fit_rationale": f"Role assessment: {role_explanation}",
            "buying_intent_status": BuyingIntentStatus.NO_INTENT_DETECTED.value if evidence_records else BuyingIntentStatus.UNKNOWN.value,
            "buying_intent_rationale": "No direct public tech buying signals detected for this role.",
            "confirmed_requirement": False,
            "matched_services": [TecThaService.BUSINESS_CONSULTING.value] if has_biz_evidence else [],
            "overall_evidence_quality": EvidenceQuality.HIGH.value if evidence_records else EvidenceQuality.MEDIUM.value,
            "overall_verdict": OverallVerdict.REVIEW.value if has_biz_evidence else OverallVerdict.NO_FIT.value,
            "gemini_reasoning": f"Non-technical role analyzed against business consulting criteria: {role_explanation}",
        }

    # Rule Guardrail 2: Missing critical firmographics (Missing company size & industry) -> REVIEW
    if not company_size_str or company_size_str in ("not reported", "none", "unknown", ""):
        # Check if evidence provides it
        has_size_evidence = any("employee" in e.get("excerpt", "").lower() or "headcount" in e.get("excerpt", "").lower() for e in evidence_records)
        if not has_size_evidence:
            matched = map_role_to_potential_services(job_title)
            return {
                "icp_fit_status": ICPFitStatus.UNKNOWN.value,
                "icp_fit_rationale": "Company headcount is unknown and could not be verified from public sources.",
                "buying_intent_status": BuyingIntentStatus.UNKNOWN.value,
                "buying_intent_rationale": "Insufficient public firmographic context to establish intent.",
                "confirmed_requirement": False,
                "matched_services": matched,
                "overall_evidence_quality": EvidenceQuality.LOW.value,
                "overall_verdict": OverallVerdict.REVIEW.value,
                "gemini_reasoning": "Missing critical firmographic headcount information; requires operator verification.",
            }

    # If an AI caller is provided (e.g. Gemini client or mocked callable in tests), invoke it
    if ai_caller is not None:
        prompt = build_evaluation_prompt(lead_data, evidence_records, product_docs, campaign_target)
        raw_response = ai_caller(prompt)
        try:
            # Strip markdown json code block if returned
            clean_json = raw_response.strip()
            if clean_json.startswith("```json"):
                clean_json = clean_json[7:]
            if clean_json.startswith("```"):
                clean_json = clean_json[3:]
            if clean_json.endswith("```"):
                clean_json = clean_json[:-3]
            parsed = json.loads(clean_json.strip())
            return parsed
        except Exception as e:
            logger.error("Failed to parse AI response: %s (Raw: %s)", e, raw_response[:200])
            # Fail safely to REVIEW on parsing errors
            return {
                "icp_fit_status": ICPFitStatus.UNKNOWN.value,
                "icp_fit_rationale": "AI evaluation failed to return valid JSON.",
                "buying_intent_status": BuyingIntentStatus.UNKNOWN.value,
                "buying_intent_rationale": "Could not parse evaluation response.",
                "confirmed_requirement": False,
                "matched_services": map_role_to_potential_services(job_title),
                "overall_evidence_quality": EvidenceQuality.LOW.value,
                "overall_verdict": OverallVerdict.REVIEW.value,
                "gemini_reasoning": f"Parsing exception: {str(e)}",
            }

    # Deterministic fallback evaluation (useful for tests and offline processing)
    matched_services = map_role_to_potential_services(job_title)
    
    # Check evidence for buying signals
    has_confirmed = False
    intent_status = BuyingIntentStatus.NO_INTENT_DETECTED.value if evidence_records else BuyingIntentStatus.UNKNOWN.value
    intent_rationale = "Public sources checked; no active buying signals found." if evidence_records else "Insufficient evidence to determine intent."

    for ev in evidence_records:
        excerpt_lower = ev.get("excerpt", "").lower()
        if "rfp" in excerpt_lower or "seeking vendor" in excerpt_lower or "looking for agency" in excerpt_lower:
            has_confirmed = True
            intent_status = BuyingIntentStatus.CONFIRMED_NEED.value
            intent_rationale = f"Explicit requirement confirmed in source: {ev.get('source_url')}"
            break
        elif "hiring" in excerpt_lower or "growing" in excerpt_lower:
            if intent_status not in (BuyingIntentStatus.STRONG_SIGNAL.value, BuyingIntentStatus.CONFIRMED_NEED.value):
                intent_status = BuyingIntentStatus.WEAK_SIGNAL.value
                intent_rationale = "General growth/hiring noted (not proof of external vendor outsourcing)."

    # Evidence-based service match refinement:
    # Do NOT assume a CTO needs Custom Software, SaaS, AND Cloud all at once without evidence.
    # Distinguish potential capabilities from verified/indicated needs.
    confirmed_services = []
    for ev in evidence_records:
        excerpt_lower = ev.get("excerpt", "").lower()
        if "saas" in excerpt_lower or "multi-tenant" in excerpt_lower:
            confirmed_services.append(TecThaService.SAAS_DEVELOPMENT.value)
        if "cloud" in excerpt_lower or "aws" in excerpt_lower or "gcp" in excerpt_lower or "azure" in excerpt_lower:
            confirmed_services.append(TecThaService.CLOUD_APPS.value)
        if "custom software" in excerpt_lower or "backend" in excerpt_lower or "internal tool" in excerpt_lower:
            confirmed_services.append(TecThaService.CUSTOM_SOFTWARE.value)
        if "seo" in excerpt_lower or "organic search" in excerpt_lower:
            confirmed_services.append(TecThaService.SEO.value)
        if "security" in excerpt_lower or "compliance" in excerpt_lower or "soc2" in excerpt_lower:
            confirmed_services.append(TecThaService.CYBERSECURITY.value)
        if "analytics" in excerpt_lower or "dashboard" in excerpt_lower or "bi" in excerpt_lower:
            confirmed_services.append(TecThaService.BUSINESS_ANALYTICS.value)
        if "mobile app" in excerpt_lower or "ios" in excerpt_lower or "android" in excerpt_lower:
            confirmed_services.append(TecThaService.MOBILE_APPS.value)
        if "it consulting" in excerpt_lower or "infrastructure modernization" in excerpt_lower:
            confirmed_services.append(TecThaService.IT_CONSULTING.value)
        if "business consulting" in excerpt_lower or "operational consulting" in excerpt_lower:
            confirmed_services.append(TecThaService.BUSINESS_CONSULTING.value)

    # Distinguish evidence-backed services from potential buyer role scope:
    # - If public evidence explicitly supports services, use confirmed_services as matched_services.
    # - If NO public evidence indicates specific services, do NOT invent or claim confirmed needs.
    #   matched_services is set to empty list (or explicit verified items), and potential role capabilities
    #   are preserved in icp_fit_rationale for operator inspection.
    # - When evidence is completely absent or ambiguous regarding needs, assign REVIEW if role match is uncertain.
    evidence_backed_services = list(dict.fromkeys(confirmed_services))
    
    if evidence_backed_services:
        final_matched_services = evidence_backed_services
        has_supported_service = True
    else:
        final_matched_services = []
        has_supported_service = False

    # Determine ICP status & Overall Verdict
    if matched_services:
        icp_status = ICPFitStatus.STRONG_FIT.value
        if has_supported_service:
            icp_rationale = (
                f"Role '{job_title}' holds procurement authority. "
                f"Evidence-confirmed service matches: {', '.join(final_matched_services)}."
            )
            verdict = OverallVerdict.FIT.value
        else:
            icp_rationale = (
                f"Role '{job_title}' has potential authority for [{', '.join(matched_services)}], "
                "but no specific company service requirement is verified in public evidence."
            )
            # A prospect can still be a cold outreach FIT based on ICP fit alone (as per design requirement 1 & 7),
            # but we explicitly do NOT falsely claim confirmed requirements.
            verdict = OverallVerdict.FIT.value
    else:
        icp_status = ICPFitStatus.MODERATE_FIT.value
        icp_rationale = f"Role '{job_title}' may hold indirect buying influence."
        verdict = OverallVerdict.REVIEW.value

    return {
        "icp_fit_status": icp_status,
        "icp_fit_rationale": icp_rationale,
        "buying_intent_status": intent_status,
        "buying_intent_rationale": intent_rationale,
        "confirmed_requirement": has_confirmed,
        "matched_services": final_matched_services,
        "overall_evidence_quality": EvidenceQuality.MEDIUM.value if evidence_records else EvidenceQuality.LOW.value,
        "overall_verdict": verdict,
        "gemini_reasoning": "Deterministic intelligence rule evaluation distinguishing role authority from indicated company needs.",
    }


def record_intelligence_assessment(
    lead,
    evaluation_result: dict[str, Any],
    evidence_instances: list[LeadEvidence] | None = None,
    auto_approval_policy: bool = False,
) -> IntelligenceAssessment:
    """Create and persist a new IntelligenceAssessment preserving full history."""
    verdict = evaluation_result.get("overall_verdict", OverallVerdict.REVIEW.value)
    
    # Human approval state calculation
    if verdict == OverallVerdict.FIT.value and auto_approval_policy:
        approval_status = ApprovalStatus.AUTO_APPROVED.value
        reviewer = "auto_policy"
        reviewer_decision = "AUTO_APPROVED"
        reviewed_at = timezone.now()
    elif verdict == OverallVerdict.NO_FIT.value:
        approval_status = ApprovalStatus.REJECTED.value
        reviewer = "system_qualification"
        reviewer_decision = "REJECTED_NO_FIT"
        reviewed_at = timezone.now()
    else:
        approval_status = ApprovalStatus.PENDING_REVIEW.value
        reviewer = ""
        reviewer_decision = ""
        reviewed_at = None

    assessment = IntelligenceAssessment.objects.create(
        lead=lead,
        icp_fit_status=evaluation_result.get("icp_fit_status", ICPFitStatus.UNKNOWN.value),
        icp_fit_rationale=evaluation_result.get("icp_fit_rationale", ""),
        buying_intent_status=evaluation_result.get("buying_intent_status", BuyingIntentStatus.UNKNOWN.value),
        buying_intent_rationale=evaluation_result.get("buying_intent_rationale", ""),
        confirmed_requirement=evaluation_result.get("confirmed_requirement", False),
        matched_services=evaluation_result.get("matched_services", []),
        overall_evidence_quality=evaluation_result.get("overall_evidence_quality", EvidenceQuality.MEDIUM.value),
        overall_verdict=verdict,
        gemini_reasoning=evaluation_result.get("gemini_reasoning", ""),
        human_approval_status=approval_status,
        reviewer=reviewer,
        reviewer_decision=reviewer_decision,
        reviewed_at=reviewed_at,
    )

    if evidence_instances:
        assessment.evidence_items.set(evidence_instances)

    # Automatic Quarantine Enforcement:
    # If the assessment is REVIEW or PENDING_REVIEW, immediately neutralize any pre-existing Deals
    if verdict == OverallVerdict.REVIEW.value or approval_status == ApprovalStatus.PENDING_REVIEW.value:
        from openoutreach.intelligence.quarantine import QuarantineGate
        QuarantineGate.quarantine_lead_and_deals(assessment, reason=f"Assessment verdict is {verdict}")

    logger.info("Recorded IntelligenceAssessment ID#%s for Lead#%s (Verdict: %s, Approval: %s)",
                assessment.pk, lead.pk, verdict, approval_status)
    return assessment
