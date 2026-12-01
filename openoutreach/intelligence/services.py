# openoutreach/intelligence/services.py
"""Tec Tha Service catalog and decision-maker role alignment definitions."""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Sequence

from openoutreach.intelligence.models import TecThaService


@dataclass(frozen=True)
class ServiceDefinition:
    key: str
    display_name: str
    is_mvp_priority: bool
    description: str
    target_buyers: tuple[str, ...]
    buying_signals: tuple[str, ...]


TEC_THA_SERVICES: dict[str, ServiceDefinition] = {
    TecThaService.CUSTOM_SOFTWARE.value: ServiceDefinition(
        key=TecThaService.CUSTOM_SOFTWARE.value,
        display_name="Custom Software Development",
        is_mvp_priority=True,
        description="Bespoke software development, backend engineering, workflow automation, and enterprise integrations.",
        target_buyers=(
            "cto", "vp engineering", "chief technology officer", "head of engineering",
            "technical director", "director of engineering", "founder", "ceo", "coo",
            "managing director", "director of software engineering", "head of technology",
            "technical lead", "software director"
        ),
        buying_signals=("custom portal", "internal tooling", "legacy system replacement", "workflow automation", "system integration", "outgrowing off-the-shelf software"),
    ),
    TecThaService.SAAS_DEVELOPMENT.value: ServiceDefinition(
        key=TecThaService.SAAS_DEVELOPMENT.value,
        display_name="SaaS Development",
        is_mvp_priority=True,
        description="End-to-end multi-tenant SaaS architecture, cloud software product engineering, MVP to scale.",
        target_buyers=(
            "cto", "founder", "ceo", "chief product officer", "cpo", "vp product",
            "vp engineering", "head of product", "product director", "director of product management",
            "director of engineering", "head of engineering", "head of technology"
        ),
        buying_signals=("building new saas", "multi-tenant architecture", "subscription software platform", "re-architecting product", "scaling b2b platform"),
    ),
    TecThaService.CLOUD_APPS.value: ServiceDefinition(
        key=TecThaService.CLOUD_APPS.value,
        display_name="Cloud Application Development",
        is_mvp_priority=True,
        description="Cloud-native applications, microservices, cloud migration, serverless and scalable APIs.",
        target_buyers=(
            "cto", "vp engineering", "head of infrastructure", "cloud architect",
            "vp infrastructure", "director of engineering", "head of cloud", "director of technology",
            "technology director", "head of technology",
            "cio", "it director"
        ),
        buying_signals=("cloud migration", "aws", "gcp", "azure", "kubernetes", "microservices migration", "serverless api"),
    ),
    TecThaService.MOBILE_APPS.value: ServiceDefinition(
        key=TecThaService.MOBILE_APPS.value,
        display_name="Mobile Application Development",
        is_mvp_priority=False,
        description="Native (iOS/Android) and cross-platform mobile apps for customer-facing or internal workforce workflows.",
        target_buyers=(
            "chief product officer", "cpo", "head of mobile", "vp product", "cto",
            "director of product", "head of product", "product lead", "mobile director"
        ),
        buying_signals=("mobile app launch", "ios app", "android app", "react native", "flutter", "mobile field workforce app"),
    ),
    TecThaService.CYBERSECURITY.value: ServiceDefinition(
        key=TecThaService.CYBERSECURITY.value,
        display_name="Cybersecurity",
        is_mvp_priority=False,
        description="Application security, vulnerability assessments, security advisory, penetration testing, and security posture improvement.",
        target_buyers=(
            "ciso", "chief information security officer", "head of security", "security director",
            "it director", "cio", "information security director", "director of information security",
            "head of cybersecurity", "cybersecurity director"
        ),
        buying_signals=("soc2 compliance", "security audit", "penetration testing", "vulnerability assessment", "hipaa compliance", "iso 27001"),
    ),
    TecThaService.IT_CONSULTING.value: ServiceDefinition(
        key=TecThaService.IT_CONSULTING.value,
        display_name="IT Consulting",
        is_mvp_priority=False,
        description="IT architecture review, technology stack modernization, vendor selection, infrastructure optimization.",
        target_buyers=(
            "cio", "chief information officer", "it director", "vp it", "head of it", "coo",
            "director of it", "head of information technology", "director of information systems",
            "technology director", "director of technology", "head of technology", "vp technology", "vp of technology"
        ),
        buying_signals=("it modernization", "erp migration", "infrastructure audit", "technology consolidation"),
    ),
    TecThaService.BUSINESS_ANALYTICS.value: ServiceDefinition(
        key=TecThaService.BUSINESS_ANALYTICS.value,
        display_name="Business Analytics",
        is_mvp_priority=False,
        description="BI dashboards, data pipelines, predictive reporting, KPI telemetry, and actionable analytics.",
        target_buyers=(
            "head of analytics", "vp analytics", "chief data officer", "cdo", "head of bi",
            "coo", "cfo", "vp operations", "director of business intelligence",
            "director of analytics", "head of data", "director of data"
        ),
        buying_signals=("bi dashboards", "data warehouse migration", "snowflake", "databricks", "looker", "power bi", "kpi reporting"),
    ),
    TecThaService.BUSINESS_CONSULTING.value: ServiceDefinition(
        key=TecThaService.BUSINESS_CONSULTING.value,
        display_name="Business Consulting",
        is_mvp_priority=False,
        description="Strategic business operations advisory, operational scaling, tech-enabled process re-engineering.",
        target_buyers=(
            "ceo", "chief executive officer", "coo", "chief operating officer", "managing director",
            "vp operations", "director of operations", "operations director", "founder", "co-founder"
        ),
        buying_signals=("scaling operations", "merger integration", "operational bottlenecks", "efficiency consulting"),
    ),
    TecThaService.SEO.value: ServiceDefinition(
        key=TecThaService.SEO.value,
        display_name="Search Engine Optimization (SEO)",
        is_mvp_priority=False,
        description="Technical SEO, organic search growth, site architecture optimization, and content strategy for B2B brands.",
        target_buyers=(
            "cmo", "chief marketing officer", "marketing director", "head of growth",
            "vp marketing", "head of marketing", "digital marketing director", "director of growth"
        ),
        buying_signals=("organic traffic drop", "seo audit", "website re-platforming", "content marketing scaling", "technical seo"),
    ),
}


def map_role_to_potential_services(job_title: str) -> list[str]:
    """Map a decision-maker's job title to relevant Tec Tha service keys."""
    if not job_title or not isinstance(job_title, str):
        return []
    
    title_lower = job_title.lower().strip()
    matched = []
    
    for s_key, s_def in TEC_THA_SERVICES.items():
        for buyer in s_def.target_buyers:
            pattern = rf"\b{re.escape(buyer)}\b"
            if re.search(pattern, title_lower):
                matched.append(s_key)
                break
                
    return matched


def assess_role_relevance(job_title: str) -> tuple[str, list[str], str]:
    """Assess decision-maker role relevance without assuming immediate rejection or unconditional need.
    
    Returns:
        (relevance_category: 'DIRECT_BUYER' | 'SECONDARY_INFLUENCER' | 'NON_TECHNICAL_INDIRECT' | 'UNCLEAR',
         potential_service_keys: list[str],
         explanation: str)
    """
    if not job_title or not isinstance(job_title, str):
        return "UNCLEAR", [], "Job title was not provided or is missing."
    
    title_lower = job_title.lower().strip()
    potential_services = []

    for s_key, s_def in TEC_THA_SERVICES.items():
        for buyer in s_def.target_buyers:
            pattern = rf"\b{re.escape(buyer)}\b"
            if re.search(pattern, title_lower):
                potential_services.append(s_key)
                break

    # Non-technical roles that are NOT immediate technical buyers, but should NOT be blindly rejected as NO_FIT
    unrelated_indicators = (
        "human resources", "hr director", "hr manager", "talent acquisition", "recruiter",
        "legal counsel", "general counsel", "attorney", "compliance officer"
    )
    if any(re.search(rf"\b{re.escape(kw)}\b", title_lower) for kw in unrelated_indicators):
        # A non-technical role like HR or Legal lacks typical direct buying authority for Tec Tha's 9 services,
        # but could conceivably be involved in company-wide Business Consulting or IT/Cybersecurity compliance.
        # Thus, classify as NON_TECHNICAL_INDIRECT rather than hardcoding NO_FIT.
        return (
            "NON_TECHNICAL_INDIRECT",
            [TecThaService.BUSINESS_CONSULTING.value],
            f"Title '{job_title}' is typically a non-technical role with low direct procurement relevance for software development, but may interact with broader Business Consulting or enterprise workflow initiatives."
        )

    if potential_services:
        return (
            "DIRECT_BUYER",
            potential_services,
            f"Title '{job_title}' represents a direct stakeholder or budget owner for {len(potential_services)} relevant service domain(s)."
        )

    return (
        "SECONDARY_INFLUENCER",
        [],
        f"Title '{job_title}' does not match standard executive buyer titles, but may be a secondary influencer or operational contributor."
    )

