# openoutreach/intelligence/company_intelligence.py
"""Company Research and Service-Fit Intelligence MVP.

Reuses Tec Tha's authoritative 9-service catalog, collector HTML extraction,
and intelligence models to evaluate companies on:
1. Business model and industry classification.
2. Public evidence collection with strict provenance (URL, type, date, service, confidence).
3. Signal extraction and service-fit reasoning across the 9 verified services.
4. ICP fit (15-1,000 headcount, competitor exclusion) decoupled from Buying Intent.
5. Qualification decision: QUALIFIED, REVIEW, or REJECTED.

Strict rules:
- Never fabricate evidence or claim a service need without supporting evidence.
- Hiring and general growth alone never establish buying intent.
- Unknown headcount routes to UNKNOWN / REVIEW rather than assuming fit.
- Offline demonstration mode operates with zero external API calls or CRM writes.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date, timezone as dt_timezone
from datetime import datetime
import re
from typing import Any, Sequence

from openoutreach.intelligence.collector import (
    TextExtractor,
    extract_informative_excerpts,
)
from openoutreach.intelligence.models import (
    BuyingIntentStatus,
    EvidenceCategory,
    EvidenceQuality,
    ICPFitStatus,
    SourceType,
    TecThaService,
)
from openoutreach.intelligence.services import TEC_THA_SERVICES


# ---------------------------------------------------------------------------
# Data Models for Company Intelligence Workflow
# ---------------------------------------------------------------------------

@dataclass
class CompanyProfileInput:
    """Input representation of a discovered company and its collected pages."""
    name: str
    domain: str
    employees_min: int | None = None
    employees_max: int | None = None
    country: str = ""
    industry_hint: str = ""
    is_offline_sample: bool = False
    # Optional raw HTML or text pages: list of dicts with keys:
    # url, source_type, evidence_category, html (or text), title, collection_date, quality
    pages: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class CompanyEvidenceItem:
    """Structured evidence item retaining all required provenance & assessment metadata."""
    source_url: str
    description: str
    evidence_type: str
    collection_date: str
    relevant_service: str | None
    confidence: str
    assessment_status: str
    title: str = ""
    is_sample_data: bool = False


@dataclass
class ServiceFitAssessment:
    """Service-specific fit evaluation against one of Tec Tha's 9 verified services."""
    service_key: str
    service_name: str
    fit_level: str  # CONFIRMED_NEED | POTENTIAL_FIT | NO_EVIDENCE
    reasoning: str
    supporting_evidence_urls: list[str] = field(default_factory=list)


@dataclass
class CompanyIntelligenceResult:
    """Complete company research, service-fit, ICP, intent, and qualification report."""
    company_name: str
    domain: str
    headcount_display: str
    employees_min: int | None
    employees_max: int | None
    business_model: str
    industry: str
    extracted_signals: list[str]
    evidence_items: list[CompanyEvidenceItem]
    service_assessments: list[ServiceFitAssessment]
    matched_services: list[str]
    icp_fit_status: str
    icp_fit_rationale: str
    buying_intent_status: str
    buying_intent_rationale: str
    status: str  # QUALIFIED | REVIEW | REJECTED
    decision_rationale: str
    is_offline_sample: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------
# Deterministic Classification & Signal Rules
# ---------------------------------------------------------------------------

HEADCOUNT_MIN = 15
HEADCOUNT_MAX = 1000

COMPETITOR_PATTERNS: tuple[str, ...] = (
    "software development agency",
    "custom software agency",
    "offshore dev shop",
    "offshore development",
    "it staff augmentation",
    "staff augmentation",
    "dedicated development teams for clients",
    "we build software for clients",
    "software outsourcing partner",
    "digital agency building apps for clients",
)

INDUSTRY_KEYWORDS: dict[str, tuple[str, ...]] = {
    "B2B Software & SaaS": ("b2b saas", "saas platform", "multi-tenant", "subscription software", "developer tools", "cloud software"),
    "Manufacturing & Industrial": ("manufacturing", "factory", "industrial", "supply chain", "erp", "warehouse", "cnc", "plant operations"),
    "Healthcare & Life Sciences": ("healthcare", "healthtech", "patient", "clinical", "hipaa", "telehealth", "medical", "hospital"),
    "Financial Services & FinTech": ("fintech", "banking", "payment", "lending", "wealthtech", "insurtech", "financial services", "upi"),
    "Logistics & Transportation": ("logistics", "fleet", "freight", "3pl", "dispatch", "cargo", "shipping", "last-mile"),
    "Education & EdTech": ("edtech", "e-learning", "learning management", "student portal", "higher education", "online courses"),
    "Professional & Business Services": ("professional services", "advisory", "legal", "accounting", "consulting firm"),
    "Retail & E-Commerce": ("retail", "e-commerce", "ecommerce", "omnichannel", "storefront", "merchandising"),
}

CONFIRMED_NEED_PHRASES: tuple[str, ...] = (
    "rfp",
    "request for proposal",
    "seeking vendor",
    "seeking an external partner",
    "seeking external partner",
    "looking for agency",
    "looking for a partner",
    "evaluating vendors",
    "vendor selection",
    "outsourcing partner",
)

STRONG_INTENT_PHRASES: tuple[str, ...] = (
    "cloud migration",
    "migrating to aws",
    "migrating to gcp",
    "migrating to azure",
    "legacy modernization",
    "legacy system replacement",
    "re-architecting",
    "replatforming",
    "re-platforming",
    "soc 2",
    "soc2",
    "iso 27001",
    "penetration testing",
    "vulnerability assessment",
    "launching mobile app",
    "building a new saas",
    "site migration",
    "technical seo audit",
    "erp integration",
)

MODERATE_INTENT_PHRASES: tuple[str, ...] = (
    "outgrowing",
    "manual workflow",
    "manual processes",
    "operational bottleneck",
    "siloed data",
    "siloed reporting",
    "organic traffic decline",
    "visibility",
    "modernizing",
    "modernization",
    "digital transformation",
    "automation",
    "scalability",
)

HIRING_GROWTH_ONLY_PHRASES: tuple[str, ...] = (
    "hiring",
    "we're hiring",
    "open roles",
    "careers",
    "join our team",
    "raised seed",
    "raised series",
    "funding round",
    "headcount growth",
    "growing fast",
    "opened a new office",
)

# Supplemental evidence keywords mapped strictly to the 9 verified TecThaService keys
SERVICE_EVIDENCE_KEYWORDS: dict[str, tuple[str, ...]] = {
    TecThaService.BUSINESS_CONSULTING.value: (
        "operational bottleneck", "process re-engineering", "workflow digitization",
        "operational efficiency", "scaling operations", "business consulting", "manual processes",
    ),
    TecThaService.CUSTOM_SOFTWARE.value: (
        "custom software", "bespoke software", "internal tooling", "legacy system",
        "erp integration", "api integration", "custom portal", "backend engineering", "manual workflow",
    ),
    TecThaService.SAAS_DEVELOPMENT.value: (
        "saas", "multi-tenant", "subscription platform", "productizing", "re-architecting product",
    ),
    TecThaService.BUSINESS_ANALYTICS.value: (
        "business analytics", "bi dashboard", "power bi", "looker", "tableau",
        "kpi reporting", "siloed data", "siloed reporting", "data warehouse", "telemetry",
    ),
    TecThaService.CLOUD_APPS.value: (
        "cloud migration", "aws", "gcp", "azure", "kubernetes", "microservices",
        "serverless", "cloud-native", "on-premise to cloud",
    ),
    TecThaService.MOBILE_APPS.value: (
        "mobile app", "ios", "android", "react native", "flutter", "field workforce app", "driver app",
    ),
    TecThaService.SEO.value: (
        "seo", "technical seo", "organic search", "organic traffic", "search visibility", "site migration",
    ),
    TecThaService.IT_CONSULTING.value: (
        "it consulting", "it modernization", "infrastructure audit", "tech stack consolidation",
        "vendor evaluation", "it roadmap", "erp migration",
    ),
    TecThaService.CYBERSECURITY.value: (
        "cybersecurity", "soc 2", "soc2", "iso 27001", "hipaa", "penetration testing",
        "vulnerability assessment", "security audit", "application security",
    ),
}


def format_headcount(employees_min: int | None, employees_max: int | None) -> str:
    """Format company headcount band cleanly, marking missing data as UNKNOWN."""
    if employees_min is None and employees_max is None:
        return "UNKNOWN"
    if employees_min is not None and employees_max is not None:
        if employees_min == employees_max:
            return f"{employees_min:,} employees"
        return f"{employees_min:,}-{employees_max:,} employees"
    if employees_min is not None:
        return f"{employees_min:,}+ employees"
    return f"Up to {employees_max:,} employees"


def classify_industry_and_model(
    combined_text: str,
    industry_hint: str = "",
) -> tuple[str, str]:
    """Identify company industry and business model from collected text & hints."""
    lower = combined_text.lower()

    if any(p in lower for p in COMPETITOR_PATTERNS):
        return "Software Agency / IT Outsourcing (Competitor)", "B2B Client Services / Agency"

    matched_industry = industry_hint.strip() or "Unclassified / General Enterprise"
    best_hits = 0
    for ind_name, keywords in INDUSTRY_KEYWORDS.items():
        hits = sum(1 for kw in keywords if kw in lower)
        if hits > best_hits:
            best_hits = hits
            matched_industry = ind_name

    if "b2b" in lower or "enterprise" in lower or "saas" in lower or "manufacturing" in lower or "logistics" in lower:
        business_model = "B2B"
        if "saas" in lower or "subscription" in lower:
            business_model = "B2B SaaS"
        elif "manufacturing" in lower or "factory" in lower:
            business_model = "B2B Manufacturing & Operations"
        elif "logistics" in lower or "3pl" in lower or "freight" in lower:
            business_model = "B2B Logistics & Supply Chain"
        elif "healthcare" in lower or "clinical" in lower:
            business_model = "B2B / Clinical Healthcare"
    elif "e-commerce" in lower or "retail" in lower or "consumer" in lower:
        business_model = "B2C / Omnichannel Commerce"
    else:
        business_model = "Unknown (Insufficient Evidence)" if not combined_text.strip() else "Commercial Enterprise"

    return matched_industry, business_model


def _match_services_in_excerpt(excerpt: str) -> list[str]:
    """Match an evidence excerpt to Tec Tha's 9 verified services using catalog + signal keywords."""
    lower = excerpt.lower()
    matched: list[str] = []

    for service_key in TecThaService.values:
        catalog_signals = TEC_THA_SERVICES[service_key].buying_signals
        extra_signals = SERVICE_EVIDENCE_KEYWORDS.get(service_key, ())
        all_signals = tuple(catalog_signals) + tuple(extra_signals)
        if any(re.search(rf"\b{re.escape(sig.lower())}\b", lower) for sig in all_signals):
            matched.append(service_key)

    return matched


def _is_hiring_or_growth_only(excerpt: str) -> bool:
    """Return True if excerpt only describes hiring/funding/growth without technical/service signals."""
    lower = excerpt.lower()
    has_hiring_growth = any(p in lower for p in HIRING_GROWTH_ONLY_PHRASES)
    if not has_hiring_growth:
        return False
    has_confirmed = any(p in lower for p in CONFIRMED_NEED_PHRASES)
    has_strong = any(p in lower for p in STRONG_INTENT_PHRASES)
    has_moderate = any(p in lower for p in MODERATE_INTENT_PHRASES)
    return not (has_confirmed or has_strong or has_moderate)


# ---------------------------------------------------------------------------
# Company Intelligence Engine
# ---------------------------------------------------------------------------

class CompanyIntelligenceEngine:
    """Orchestrates company research, evidence extraction, service fit, and qualification."""

    def extract_evidence_from_pages(
        self,
        profile: CompanyProfileInput,
        collection_date_str: str | None = None,
    ) -> list[CompanyEvidenceItem]:
        """Extract clean factual evidence items from HTML or text pages using collector primitives."""
        today_str = collection_date_str or date.today().isoformat()
        items: list[CompanyEvidenceItem] = []
        seen_descriptions: set[str] = set()

        for page in profile.pages:
            url = (page.get("url") or f"https://{profile.domain}").strip()
            source_type = page.get("source_type") or SourceType.COMPANY_HOMEPAGE.value
            ev_category = page.get("evidence_category") or EvidenceCategory.GENERAL_INFO.value
            quality = page.get("quality") or (
                EvidenceQuality.HIGH.value
                if source_type in (SourceType.COMPANY_HOMEPAGE.value, SourceType.PRESS_RELEASE.value)
                else EvidenceQuality.MEDIUM.value
            )
            col_date = str(page.get("collection_date") or today_str)

            raw_html = page.get("html") or ""
            raw_text = page.get("text") or ""
            title = (page.get("title") or "").strip()

            if raw_html and not raw_text:
                parser = TextExtractor()
                parser.feed(raw_html)
                raw_text = parser.get_text()
                if not title:
                    title = parser.get_title()

            if not raw_text.strip():
                continue

            excerpts = extract_informative_excerpts(raw_text, max_excerpts=3)
            if not excerpts and len(raw_text.strip()) >= 30:
                excerpts = [" ".join(raw_text.split())[:500]]

            for exc in excerpts:
                norm = exc.strip().lower()
                if norm in seen_descriptions:
                    continue
                seen_descriptions.add(norm)

                hiring_only = _is_hiring_or_growth_only(exc)
                is_competitor = any(p in norm for p in COMPETITOR_PATTERNS)
                matched_svcs = [] if (hiring_only or is_competitor) else _match_services_in_excerpt(exc)

                if is_competitor:
                    assessment_status = "DISQUALIFYING_SIGNAL"
                elif hiring_only:
                    assessment_status = "HIRING_GROWTH_ONLY"
                elif matched_svcs:
                    assessment_status = "SUPPORTS_SERVICE_NEED"
                else:
                    assessment_status = "CONTEXT_ONLY"

                # If multiple services match in one excerpt, record primary relevant service
                # (all matched services are also evaluated in ServiceFitAssessment).
                primary_svc = matched_svcs[0] if matched_svcs else None

                items.append(
                    CompanyEvidenceItem(
                        source_url=url,
                        description=exc,
                        evidence_type=f"{source_type} / {ev_category}",
                        collection_date=col_date,
                        relevant_service=primary_svc,
                        confidence=quality,
                        assessment_status=assessment_status,
                        title=title,
                        is_sample_data=profile.is_offline_sample,
                    )
                )

        return items

    def evaluate_company(self, profile: CompanyProfileInput) -> CompanyIntelligenceResult:
        """Run end-to-end Company Research, Service-Fit, ICP, Intent, and Qualification."""
        evidence_items = self.extract_evidence_from_pages(profile)
        combined_text = "\n".join(item.description for item in evidence_items)
        combined_lower = combined_text.lower()

        industry, business_model = classify_industry_and_model(
            combined_text, industry_hint=profile.industry_hint
        )
        headcount_str = format_headcount(profile.employees_min, profile.employees_max)

        # 1. Competitor Check
        is_competitor = any(p in combined_lower for p in COMPETITOR_PATTERNS)

        # 2. ICP Fit Evaluation (15 - 1,000 headcount)
        emp_min = profile.employees_min
        emp_max = profile.employees_max

        if is_competitor:
            icp_status = ICPFitStatus.NON_FIT.value
            icp_rationale = (
                f"Company '{profile.name}' operates as a software/IT agency or staffing competitor, "
                "which is excluded under Tec Tha ICP rules."
            )
        elif emp_min is None and emp_max is None:
            icp_status = ICPFitStatus.UNKNOWN.value
            icp_rationale = (
                "Company headcount is UNKNOWN and could not be verified. "
                "Per targeting rules, unknown headcount is never assumed to fit."
            )
        elif emp_max is not None and emp_max < HEADCOUNT_MIN:
            icp_status = ICPFitStatus.NON_FIT.value
            icp_rationale = (
                f"Headcount ({headcount_str}) is below Tec Tha's minimum threshold of {HEADCOUNT_MIN} employees."
            )
        elif emp_min is not None and emp_min > HEADCOUNT_MAX:
            icp_status = ICPFitStatus.NON_FIT.value
            icp_rationale = (
                f"Headcount ({headcount_str}) exceeds Tec Tha's maximum threshold of {HEADCOUNT_MAX:,} employees."
            )
        else:
            icp_status = ICPFitStatus.STRONG_FIT.value
            icp_rationale = (
                f"Headcount ({headcount_str}) is within Tec Tha's {HEADCOUNT_MIN}-{HEADCOUNT_MAX:,} ICP range "
                f"and operates in {industry}."
            )

        # 3. Signal Extraction & Buying Intent Evaluation
        extracted_signals: list[str] = []
        confirmed_hits: list[tuple[str, str]] = []
        strong_hits: list[tuple[str, str]] = []
        moderate_hits: list[tuple[str, str]] = []
        hiring_growth_hits: list[tuple[str, str]] = []

        for item in evidence_items:
            desc_lower = item.description.lower()
            if item.assessment_status == "DISQUALIFYING_SIGNAL":
                extracted_signals.append(f"[DISQUALIFYING] Competitor indicator in {item.source_url}")
                continue
            if item.assessment_status == "HIRING_GROWTH_ONLY":
                hiring_growth_hits.append((item.source_url, item.description))
                extracted_signals.append(f"[HIRING/GROWTH ONLY] {item.source_url}")
                continue

            matched_here = False
            for phrase in CONFIRMED_NEED_PHRASES:
                if phrase in desc_lower:
                    confirmed_hits.append((item.source_url, phrase))
                    extracted_signals.append(f"[CONFIRMED NEED: '{phrase}'] {item.source_url}")
                    matched_here = True
                    break
            if matched_here:
                continue

            for phrase in STRONG_INTENT_PHRASES:
                if phrase in desc_lower:
                    strong_hits.append((item.source_url, phrase))
                    extracted_signals.append(f"[STRONG SIGNAL: '{phrase}'] {item.source_url}")
                    matched_here = True
                    break
            if matched_here:
                continue

            for phrase in MODERATE_INTENT_PHRASES:
                if phrase in desc_lower:
                    moderate_hits.append((item.source_url, phrase))
                    extracted_signals.append(f"[MODERATE SIGNAL: '{phrase}'] {item.source_url}")
                    matched_here = True
                    break

            if not matched_here and any(p in desc_lower for p in HIRING_GROWTH_ONLY_PHRASES):
                hiring_growth_hits.append((item.source_url, item.description))
                extracted_signals.append(f"[HIRING/GROWTH ONLY] {item.source_url}")

        if not evidence_items:
            intent_status = BuyingIntentStatus.UNKNOWN.value
            intent_rationale = "No public evidence pages were available to evaluate buying intent."
        elif confirmed_hits:
            urls = sorted({u for u, _ in confirmed_hits})
            intent_status = BuyingIntentStatus.CONFIRMED_NEED.value
            intent_rationale = f"Explicit vendor/outsourcing requirement confirmed in: {', '.join(urls)}."
        elif strong_hits:
            phrases = sorted({p for _, p in strong_hits})
            intent_status = BuyingIntentStatus.STRONG_SIGNAL.value
            intent_rationale = f"Active technical/compliance initiative(s) identified ({', '.join(phrases)})."
        elif moderate_hits:
            phrases = sorted({p for _, p in moderate_hits})
            intent_status = BuyingIntentStatus.MODERATE_SIGNAL.value
            intent_rationale = f"Indirect operational or technical strain noted ({', '.join(phrases)})."
        elif hiring_growth_hits:
            intent_status = BuyingIntentStatus.WEAK_SIGNAL.value
            intent_rationale = (
                "Only general hiring or growth announcements were found. "
                "Hiring and general growth alone do not establish external buying intent."
            )
        else:
            intent_status = BuyingIntentStatus.NO_INTENT_DETECTED.value
            intent_rationale = "Public company pages were reviewed, but no active buying signals were detected."

        # 4. Service-Fit Assessments across all 9 Authoritative Services
        service_assessments: list[ServiceFitAssessment] = []
        matched_services: list[str] = []

        for service_key in TecThaService.values:
            s_def = TEC_THA_SERVICES[service_key]
            supporting_urls: list[str] = []
            supporting_snippets: list[str] = []

            for item in evidence_items:
                if item.assessment_status in ("HIRING_GROWTH_ONLY", "DISQUALIFYING_SIGNAL"):
                    continue
                if service_key in _match_services_in_excerpt(item.description):
                    if item.source_url not in supporting_urls:
                        supporting_urls.append(item.source_url)
                    supporting_snippets.append(item.description[:140])

            if supporting_urls and not is_competitor:
                has_confirmed_for_svc = any(
                    u in supporting_urls for u, _ in confirmed_hits
                )
                fit_level = "CONFIRMED_NEED" if has_confirmed_for_svc else "POTENTIAL_FIT"
                matched_services.append(service_key)
                reasoning = (
                    f"Evidence from {', '.join(supporting_urls)} indicates alignment with "
                    f"{s_def.display_name} (e.g., \"{supporting_snippets[0]}...\")."
                )
            else:
                fit_level = "NO_EVIDENCE"
                reasoning = f"No supporting public evidence found for {s_def.display_name}."

            service_assessments.append(
                ServiceFitAssessment(
                    service_key=service_key,
                    service_name=s_def.display_name,
                    fit_level=fit_level,
                    reasoning=reasoning,
                    supporting_evidence_urls=supporting_urls,
                )
            )

        # 5. Final Qualification Decision: QUALIFIED | REVIEW | REJECTED
        if icp_status == ICPFitStatus.NON_FIT.value:
            status = "REJECTED"
            decision_rationale = f"Rejected: {icp_rationale}"
        elif icp_status == ICPFitStatus.UNKNOWN.value or not evidence_items:
            status = "REVIEW"
            decision_rationale = (
                "Routed to REVIEW: "
                + (icp_rationale if icp_status == ICPFitStatus.UNKNOWN.value else "Insufficient public company evidence.")
            )
        elif matched_services and intent_status in (
            BuyingIntentStatus.CONFIRMED_NEED.value,
            BuyingIntentStatus.STRONG_SIGNAL.value,
            BuyingIntentStatus.MODERATE_SIGNAL.value,
        ):
            status = "QUALIFIED"
            decision_rationale = (
                f"Qualified: ICP fits ({headcount_str}) with evidence-backed alignment for "
                f"{', '.join(matched_services)} and {intent_status}."
            )
        elif matched_services and intent_status == BuyingIntentStatus.NO_INTENT_DETECTED.value:
            status = "QUALIFIED"
            decision_rationale = (
                f"Qualified for outbound fit: ICP fits ({headcount_str}) and company context aligns with "
                f"{', '.join(matched_services)} despite no explicit public buying intent."
            )
        else:
            # e.g., STRONG_FIT on headcount, but only hiring/growth signals or zero service evidence
            status = "REVIEW"
            decision_rationale = (
                "Routed to REVIEW: Company meets headcount criteria, but available evidence shows "
                "no verified service alignment (hiring/growth alone does not qualify buying intent)."
            )

        return CompanyIntelligenceResult(
            company_name=profile.name,
            domain=profile.domain,
            headcount_display=headcount_str,
            employees_min=emp_min,
            employees_max=emp_max,
            business_model=business_model,
            industry=industry,
            extracted_signals=extracted_signals,
            evidence_items=evidence_items,
            service_assessments=service_assessments,
            matched_services=matched_services,
            icp_fit_status=icp_status,
            icp_fit_rationale=icp_rationale,
            buying_intent_status=intent_status,
            buying_intent_rationale=intent_rationale,
            status=status,
            decision_rationale=decision_rationale,
            is_offline_sample=profile.is_offline_sample,
        )


# ---------------------------------------------------------------------------
# Clearly Labelled Offline Sample Data for Local Demonstration
# ---------------------------------------------------------------------------

def get_offline_sample_companies() -> list[CompanyProfileInput]:
    """Return clearly labelled offline sample companies covering QUALIFIED, REVIEW, and REJECTED paths."""
    return [
        CompanyProfileInput(
            name="[SAMPLE] Meridian Precision Manufacturing Ltd",
            domain="meridian-precision.example",
            employees_min=150,
            employees_max=250,
            country="India",
            industry_hint="Manufacturing & Industrial",
            is_offline_sample=True,
            pages=[
                {
                    "url": "https://meridian-precision.example/",
                    "source_type": SourceType.COMPANY_HOMEPAGE.value,
                    "evidence_category": EvidenceCategory.CORE_OFFERING.value,
                    "title": "Meridian Precision Manufacturing",
                    "text": (
                        "Meridian Precision Manufacturing produces industrial valves and automated CNC components "
                        "for B2B supply chains across India and Europe.\n\n"
                        "Our plant operations team is currently outgrowing manual spreadsheets and legacy ERP workflows, "
                        "creating operational bottlenecks across inventory and dispatch reporting."
                    ),
                },
                {
                    "url": "https://meridian-precision.example/news",
                    "source_type": SourceType.PRESS_RELEASE.value,
                    "evidence_category": EvidenceCategory.TECH_STACK.value,
                    "title": "2026 Digital Modernization Initiative",
                    "text": (
                        "Meridian announced a 2026 cloud migration initiative moving on-premise production systems "
                        "to AWS alongside new Power BI telemetry dashboards for plant managers."
                    ),
                },
            ],
        ),
        CompanyProfileInput(
            name="[SAMPLE] VerityFlow B2B SaaS Inc",
            domain="verityflow.example",
            employees_min=51,
            employees_max=100,
            country="United States",
            industry_hint="B2B Software & SaaS",
            is_offline_sample=True,
            pages=[
                {
                    "url": "https://verityflow.example/solutions",
                    "source_type": SourceType.COMPANY_HOMEPAGE.value,
                    "evidence_category": EvidenceCategory.SECURITY_COMPLIANCE.value,
                    "title": "VerityFlow Enterprise SaaS Platform",
                    "text": (
                        "VerityFlow provides multi-tenant subscription software for B2B procurement teams.\n\n"
                        "As part of our enterprise roadmap, we are preparing for SOC 2 compliance audits and "
                        "seeking an external partner for technical SEO optimization following our recent site migration."
                    ),
                },
            ],
        ),
        CompanyProfileInput(
            name="[SAMPLE] NovaPay FinTech Labs",
            domain="novapay-labs.example",
            employees_min=None,
            employees_max=None,
            country="United Kingdom",
            industry_hint="Financial Services & FinTech",
            is_offline_sample=True,
            pages=[
                {
                    "url": "https://novapay-labs.example/news",
                    "source_type": SourceType.PRESS_RELEASE.value,
                    "evidence_category": EvidenceCategory.HIRING_ACTIVITY.value,
                    "title": "NovaPay Growth Update",
                    "text": (
                        "NovaPay FinTech Labs raised Seed funding and is growing fast across London. "
                        "We are hiring across product and engineering — join our team and view open roles."
                    ),
                },
            ],
        ),
        CompanyProfileInput(
            name="[SAMPLE] ApexDev Offshore Studio",
            domain="apexdev-studio.example",
            employees_min=25,
            employees_max=60,
            country="India",
            industry_hint="Software Agency",
            is_offline_sample=True,
            pages=[
                {
                    "url": "https://apexdev-studio.example/about",
                    "source_type": SourceType.ABOUT_PAGE.value,
                    "evidence_category": EvidenceCategory.CORE_OFFERING.value,
                    "title": "ApexDev — Software Outsourcing Partner",
                    "text": (
                        "ApexDev is a custom software development agency and IT staff augmentation firm. "
                        "We build software for clients worldwide with dedicated offshore dev shop teams."
                    ),
                },
            ],
        ),
        CompanyProfileInput(
            name="[SAMPLE] MicroCraft Local Shop",
            domain="microcraft-local.example",
            employees_min=4,
            employees_max=8,
            country="Canada",
            industry_hint="Retail",
            is_offline_sample=True,
            pages=[
                {
                    "url": "https://microcraft-local.example/",
                    "source_type": SourceType.COMPANY_HOMEPAGE.value,
                    "evidence_category": EvidenceCategory.CORE_OFFERING.value,
                    "title": "MicroCraft Boutique",
                    "text": "MicroCraft is a small family-owned boutique retail shop serving local neighborhood customers.",
                },
            ],
        ),
    ]
