# openoutreach/intelligence/discovery_planner.py
"""Multi-country, multi-industry discovery planning for Tec Tha.

Generates focused, deduplicated, country-isolated search arms covering all
nine verified Tec Tha services within the 15-1,000 headcount range.
Supports country-specific industrial opportunity modeling, explicit Education & EdTech
representation, natural job-title phrasing without alphabetical reordering,
maximum 3 meaningful words per title, and multi-service metadata tracking.
Operates strictly in dry-run/preview mode without making network calls or spending credits.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
import json
import logging
from typing import Any, Mapping, Sequence

from openoutfind.core.pipeline.analyzers import STOPWORDS, query_title_words
from openoutfind.core.pipeline.icp import WrittenSearch, as_terms
from openoutfind.core.pipeline.terms import Terms
from openoutfind.discovery import (
    LEAD_FINDER_URL,
    LEAD_SENIORITIES,
    describe_filters,
)
from openoutreach.intelligence.discovery_preview import forbid_external_network
from openoutreach.intelligence.models import TecThaService
from openoutreach.intelligence.services import (
    TEC_THA_SERVICES,
    assess_role_relevance,
    map_role_to_potential_services,
)

logger = logging.getLogger(__name__)

INVALID_REGIONAL_LABELS = frozenset({
    "global", "international", "worldwide", "europe", "eu", "apac", "asia",
    "north america", "latam", "emea", "mena", "central america", "south america",
})


@dataclass(frozen=True)
class TargetCountry:
    """Independent market country configuration for discovery planning."""
    name: str
    code: str
    priority: int = 1

    def __post_init__(self):
        cleaned_name = self.name.strip().lower()
        if cleaned_name in INVALID_REGIONAL_LABELS:
            raise ValueError(
                f"Regional label '{self.name}' cannot be used as a target country. "
                "BetterContact requires a specific, sovereign country (e.g., 'United States', 'India')."
            )
        if len(self.code.strip()) != 2:
            raise ValueError(f"Country code must be a 2-letter ISO alpha-2 string, got '{self.code}'.")


DEFAULT_TARGET_COUNTRIES: tuple[TargetCountry, ...] = (
    TargetCountry(name="India", code="in", priority=1),
    TargetCountry(name="United States", code="us", priority=2),
    TargetCountry(name="United Kingdom", code="gb", priority=3),
    TargetCountry(name="Canada", code="ca", priority=4),
    TargetCountry(name="Australia", code="au", priority=5),
    TargetCountry(name="Singapore", code="sg", priority=6),
    TargetCountry(name="United Arab Emirates", code="ae", priority=7),
)


@dataclass(frozen=True)
class SearchArmBlueprint:
    """Blueprint defining a focused search pattern for a specific service."""
    service_key: str
    primary_role_title: str
    industry_tag: str
    seniority: str
    target_description: str
    supported_services: tuple[str, ...] = ()
    filter_confidence: str = "CONFIRMED_CODE_AND_PROVIDER"

    def __post_init__(self):
        # Validate that title has at most 3 meaningful words (excluding stopwords)
        tokens = self.primary_role_title.lower().split()
        meaningful = [t for t in tokens if t not in STOPWORDS]
        if len(meaningful) > 3:
            raise ValueError(
                f"Job title '{self.primary_role_title}' contains {len(meaningful)} meaningful words. "
                "Maximum 3 meaningful words allowed per search arm."
            )
        if "it" in tokens and "it" in STOPWORDS:
            raise ValueError(
                f"Job title '{self.primary_role_title}' contains standalone stopword 'it'. "
                "Use 'Technology Director' or 'Information Technology Director' to avoid provider stopword drop."
            )


# Default universal catalog of blueprints ensuring 100% coverage across all 9 Tec Tha services
TEC_THA_SERVICE_BLUEPRINTS: tuple[SearchArmBlueprint, ...] = (
    SearchArmBlueprint(
        service_key=TecThaService.CUSTOM_SOFTWARE.value,
        primary_role_title="VP Engineering",
        industry_tag="software",
        seniority="vp",
        target_description="Bespoke engineering & custom software backlogs",
        supported_services=(TecThaService.CUSTOM_SOFTWARE.value, TecThaService.SAAS_DEVELOPMENT.value, TecThaService.CLOUD_APPS.value),
        filter_confidence="CONFIRMED_CODE_AND_PROVIDER",
    ),
    SearchArmBlueprint(
        service_key=TecThaService.CUSTOM_SOFTWARE.value,
        primary_role_title="Chief Technology Officer",
        industry_tag="manufacturing",
        seniority="c_suite",
        target_description="Operational software automation & integrations",
        supported_services=(TecThaService.CUSTOM_SOFTWARE.value, TecThaService.IT_CONSULTING.value),
        filter_confidence="CONFIRMED_CODE_AND_PROVIDER",
    ),
    SearchArmBlueprint(
        service_key=TecThaService.SAAS_DEVELOPMENT.value,
        primary_role_title="Chief Product Officer",
        industry_tag="b2b saas",
        seniority="c_suite",
        target_description="SaaS product architecture & scaling",
        supported_services=(TecThaService.SAAS_DEVELOPMENT.value, TecThaService.CUSTOM_SOFTWARE.value),
        filter_confidence="CONFIRMED_CODE_AND_PROVIDER",
    ),
    SearchArmBlueprint(
        service_key=TecThaService.SAAS_DEVELOPMENT.value,
        primary_role_title="Head of Product",
        industry_tag="fintech",
        seniority="head",
        target_description="Multi-tenant fintech platform engineering",
        supported_services=(TecThaService.SAAS_DEVELOPMENT.value, TecThaService.MOBILE_APPS.value),
        filter_confidence="CONFIRMED_CODE_AND_PROVIDER",
    ),
    SearchArmBlueprint(
        service_key=TecThaService.CLOUD_APPS.value,
        primary_role_title="Cloud Architect",
        industry_tag="financial services",
        seniority="director",
        target_description="Cloud-native microservices & infrastructure migration",
        supported_services=(TecThaService.CLOUD_APPS.value, TecThaService.CUSTOM_SOFTWARE.value),
        filter_confidence="CONFIRMED_CODE_AND_PROVIDER",
    ),
    SearchArmBlueprint(
        service_key=TecThaService.CLOUD_APPS.value,
        primary_role_title="Head of Technology",
        industry_tag="healthcare",
        seniority="head",
        target_description="Healthcare scalable cloud applications & data systems",
        supported_services=(TecThaService.CLOUD_APPS.value, TecThaService.CUSTOM_SOFTWARE.value),
        filter_confidence="CONFIRMED_CODE_AND_PROVIDER",
    ),
    SearchArmBlueprint(
        service_key=TecThaService.BUSINESS_CONSULTING.value,
        primary_role_title="Chief Operating Officer",
        industry_tag="manufacturing",
        seniority="c_suite",
        target_description="Operational bottleneck reduction & business process engineering",
        supported_services=(TecThaService.BUSINESS_CONSULTING.value, TecThaService.BUSINESS_ANALYTICS.value),
        filter_confidence="CONFIRMED_CODE_AND_PROVIDER",
    ),
    SearchArmBlueprint(
        service_key=TecThaService.BUSINESS_ANALYTICS.value,
        primary_role_title="Chief Data Officer",
        industry_tag="retail",
        seniority="c_suite",
        target_description="BI telemetry, centralized analytics & predictive reporting",
        supported_services=(TecThaService.BUSINESS_ANALYTICS.value, TecThaService.CUSTOM_SOFTWARE.value),
        filter_confidence="CONFIRMED_CODE_AND_PROVIDER",
    ),
    SearchArmBlueprint(
        service_key=TecThaService.MOBILE_APPS.value,
        primary_role_title="Head of Mobile",
        industry_tag="logistics",
        seniority="head",
        target_description="Mobile workforce field tools & client-facing mobile apps",
        supported_services=(TecThaService.MOBILE_APPS.value, TecThaService.CUSTOM_SOFTWARE.value),
        filter_confidence="CONFIRMED_CODE_AND_PROVIDER",
    ),
    SearchArmBlueprint(
        service_key=TecThaService.SEO.value,
        primary_role_title="Chief Marketing Officer",
        industry_tag="professional services",
        seniority="c_suite",
        target_description="B2B technical SEO & inbound demand generation",
        supported_services=(TecThaService.SEO.value, TecThaService.BUSINESS_ANALYTICS.value),
        filter_confidence="CONFIRMED_CODE_AND_PROVIDER",
    ),
    SearchArmBlueprint(
        service_key=TecThaService.IT_CONSULTING.value,
        primary_role_title="Technology Director",
        industry_tag="financial services",
        seniority="director",
        target_description="Infrastructure assessment, vendor selection & tech modernization",
        supported_services=(TecThaService.IT_CONSULTING.value, TecThaService.CLOUD_APPS.value),
        filter_confidence="CONFIRMED_CODE_AND_PROVIDER",
    ),
    SearchArmBlueprint(
        service_key=TecThaService.CYBERSECURITY.value,
        primary_role_title="Security Director",
        industry_tag="fintech",
        seniority="director",
        target_description="Application security, penetration audits & compliance readiness",
        supported_services=(TecThaService.CYBERSECURITY.value, TecThaService.IT_CONSULTING.value),
        filter_confidence="CONFIRMED_CODE_AND_PROVIDER",
    ),
    # Dedicated Education & EdTech blueprint
    SearchArmBlueprint(
        service_key=TecThaService.SAAS_DEVELOPMENT.value,
        primary_role_title="Head of Technology",
        industry_tag="e-learning",
        seniority="head",
        target_description="EdTech & digital learning platform scalability, student portals",
        supported_services=(TecThaService.SAAS_DEVELOPMENT.value, TecThaService.CUSTOM_SOFTWARE.value, TecThaService.CLOUD_APPS.value),
        filter_confidence="CONFIRMED_LINKEDIN_STANDARD_TAG",
    ),
)


# Country-tailored blueprint mappings capturing real-world market specializations
COUNTRY_CUSTOM_BLUEPRINTS: dict[str, tuple[SearchArmBlueprint, ...]] = {
    # 1. India: SaaS hub, Manufacturing/Make in India, FinTech, EdTech (major global hub)
    "in": (
        SearchArmBlueprint(
            service_key=TecThaService.CUSTOM_SOFTWARE.value,
            primary_role_title="VP Engineering",
            industry_tag="software",
            seniority="vp",
            target_description="Engineering capacity & bespoke software development",
            supported_services=(TecThaService.CUSTOM_SOFTWARE.value, TecThaService.CLOUD_APPS.value),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.CUSTOM_SOFTWARE.value,
            primary_role_title="Chief Technology Officer",
            industry_tag="manufacturing",
            seniority="c_suite",
            target_description="Manufacturing ERP, inventory automation & custom tooling",
            supported_services=(TecThaService.CUSTOM_SOFTWARE.value, TecThaService.IT_CONSULTING.value),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.SAAS_DEVELOPMENT.value,
            primary_role_title="Chief Product Officer",
            industry_tag="b2b saas",
            seniority="c_suite",
            target_description="Multi-tenant B2B SaaS architecture & scaling",
            supported_services=(TecThaService.SAAS_DEVELOPMENT.value, TecThaService.CUSTOM_SOFTWARE.value),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.SAAS_DEVELOPMENT.value,
            primary_role_title="Head of Technology",
            industry_tag="e-learning",  # EdTech vertical
            seniority="head",
            target_description="Indian EdTech platforms, course delivery & student portals",
            supported_services=(TecThaService.SAAS_DEVELOPMENT.value, TecThaService.CUSTOM_SOFTWARE.value, TecThaService.CLOUD_APPS.value),
            filter_confidence="CONFIRMED_LINKEDIN_STANDARD_TAG",
        ),
        SearchArmBlueprint(
            service_key=TecThaService.CLOUD_APPS.value,
            primary_role_title="Cloud Architect",
            industry_tag="fintech",
            seniority="director",
            target_description="High-concurrency UPI/digital banking cloud services",
            supported_services=(TecThaService.CLOUD_APPS.value, TecThaService.CUSTOM_SOFTWARE.value),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.BUSINESS_CONSULTING.value,
            primary_role_title="Chief Operating Officer",
            industry_tag="manufacturing",
            seniority="c_suite",
            target_description="Operational efficiency, supply re-engineering & automation",
            supported_services=(TecThaService.BUSINESS_CONSULTING.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.BUSINESS_ANALYTICS.value,
            primary_role_title="Chief Data Officer",
            industry_tag="retail",
            seniority="c_suite",
            target_description="E-commerce & retail telemetry, omnichannel analytics",
            supported_services=(TecThaService.BUSINESS_ANALYTICS.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.MOBILE_APPS.value,
            primary_role_title="Head of Mobile",
            industry_tag="logistics",
            seniority="head",
            target_description="Fleet telematics & driver/field workforce mobile applications",
            supported_services=(TecThaService.MOBILE_APPS.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.SEO.value,
            primary_role_title="Chief Marketing Officer",
            industry_tag="professional services",
            seniority="c_suite",
            target_description="B2B consulting & corporate search discovery",
            supported_services=(TecThaService.SEO.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.IT_CONSULTING.value,
            primary_role_title="Technology Director",
            industry_tag="financial services",
            seniority="director",
            target_description="Core banking integration & legacy tech modernization",
            supported_services=(TecThaService.IT_CONSULTING.value, TecThaService.CLOUD_APPS.value),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.CYBERSECURITY.value,
            primary_role_title="Security Director",
            industry_tag="fintech",
            seniority="director",
            target_description="Payment security audits, data protection & compliance",
            supported_services=(TecThaService.CYBERSECURITY.value,),
        ),
    ),
    # 2. United States: B2B SaaS, HealthTech, Enterprise Cloud, FinTech, Cybersecurity
    "us": (
        SearchArmBlueprint(
            service_key=TecThaService.CUSTOM_SOFTWARE.value,
            primary_role_title="VP Engineering",
            industry_tag="software",
            seniority="vp",
            target_description="Engineering sprint backlogs, bespoke software integrations",
            supported_services=(TecThaService.CUSTOM_SOFTWARE.value, TecThaService.SAAS_DEVELOPMENT.value),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.SAAS_DEVELOPMENT.value,
            primary_role_title="Chief Product Officer",
            industry_tag="b2b saas",
            seniority="c_suite",
            target_description="Venture-backed B2B SaaS feature expansion & multi-tenancy",
            supported_services=(TecThaService.SAAS_DEVELOPMENT.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.SAAS_DEVELOPMENT.value,
            primary_role_title="Head of Product",
            industry_tag="fintech",
            seniority="head",
            target_description="Commercial banking & embedded finance product engineering",
            supported_services=(TecThaService.SAAS_DEVELOPMENT.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.CLOUD_APPS.value,
            primary_role_title="Cloud Architect",
            industry_tag="financial services",
            seniority="director",
            target_description="AWS/GCP cloud modernization & serverless architectures",
            supported_services=(TecThaService.CLOUD_APPS.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.CLOUD_APPS.value,
            primary_role_title="Head of Technology",
            industry_tag="healthcare",
            seniority="head",
            target_description="HealthTech patient portals & clinical workflow cloud systems",
            supported_services=(TecThaService.CLOUD_APPS.value, TecThaService.CUSTOM_SOFTWARE.value),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.BUSINESS_ANALYTICS.value,
            primary_role_title="Chief Data Officer",
            industry_tag="b2b saas",
            seniority="c_suite",
            target_description="SaaS ARR, retention telemetry & executive dashboards",
            supported_services=(TecThaService.BUSINESS_ANALYTICS.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.CYBERSECURITY.value,
            primary_role_title="Security Director",
            industry_tag="financial services",
            seniority="director",
            target_description="SOC2 readiness, vulnerability testing & network hardening",
            supported_services=(TecThaService.CYBERSECURITY.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.SEO.value,
            primary_role_title="Chief Marketing Officer",
            industry_tag="software",
            seniority="c_suite",
            target_description="SaaS organic customer acquisition & technical SEO",
            supported_services=(TecThaService.SEO.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.IT_CONSULTING.value,
            primary_role_title="Technology Director",
            industry_tag="healthcare",
            seniority="director",
            target_description="Healthcare systems integration & technology stack review",
            supported_services=(TecThaService.IT_CONSULTING.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.BUSINESS_CONSULTING.value,
            primary_role_title="Chief Operating Officer",
            industry_tag="professional services",
            seniority="c_suite",
            target_description="Advisory practice scaling & operational process improvement",
            supported_services=(TecThaService.BUSINESS_CONSULTING.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.MOBILE_APPS.value,
            primary_role_title="Head of Mobile",
            industry_tag="healthcare",
            seniority="head",
            target_description="Mobile patient monitoring & telehealth client applications",
            supported_services=(TecThaService.MOBILE_APPS.value,),
        ),
    ),
    # 3. United Kingdom: FinTech Capital, Professional Services, Healthcare, B2B SaaS
    "gb": (
        SearchArmBlueprint(
            service_key=TecThaService.CUSTOM_SOFTWARE.value,
            primary_role_title="Chief Technology Officer",
            industry_tag="financial services",
            seniority="c_suite",
            target_description="Bespoke financial tooling, trading portals & API gateways",
            supported_services=(TecThaService.CUSTOM_SOFTWARE.value, TecThaService.CLOUD_APPS.value),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.SAAS_DEVELOPMENT.value,
            primary_role_title="Head of Product",
            industry_tag="fintech",
            seniority="head",
            target_description="London FinTech platform scaling & open banking features",
            supported_services=(TecThaService.SAAS_DEVELOPMENT.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.CLOUD_APPS.value,
            primary_role_title="Cloud Architect",
            industry_tag="fintech",
            seniority="director",
            target_description="Cloud resilience, containerization & banking API scaling",
            supported_services=(TecThaService.CLOUD_APPS.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.CLOUD_APPS.value,
            primary_role_title="Head of Technology",
            industry_tag="healthcare",
            seniority="head",
            target_description="Digital health platforms & private clinical cloud systems",
            supported_services=(TecThaService.CLOUD_APPS.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.CYBERSECURITY.value,
            primary_role_title="Security Director",
            industry_tag="fintech",
            seniority="director",
            target_description="Financial compliance audits, penetration testing & ISO 27001",
            supported_services=(TecThaService.CYBERSECURITY.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.BUSINESS_ANALYTICS.value,
            primary_role_title="Chief Data Officer",
            industry_tag="financial services",
            seniority="c_suite",
            target_description="Wealth management dashboards & risk analytics pipelines",
            supported_services=(TecThaService.BUSINESS_ANALYTICS.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.IT_CONSULTING.value,
            primary_role_title="Technology Director",
            industry_tag="professional services",
            seniority="director",
            target_description="Legal/accounting tech modernization & vendor evaluation",
            supported_services=(TecThaService.IT_CONSULTING.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.SEO.value,
            primary_role_title="Chief Marketing Officer",
            industry_tag="professional services",
            seniority="c_suite",
            target_description="Professional services search presence & organic lead generation",
            supported_services=(TecThaService.SEO.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.BUSINESS_CONSULTING.value,
            primary_role_title="Chief Operating Officer",
            industry_tag="financial services",
            seniority="c_suite",
            target_description="Operational efficiency & regulatory process automation",
            supported_services=(TecThaService.BUSINESS_CONSULTING.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.MOBILE_APPS.value,
            primary_role_title="Head of Mobile",
            industry_tag="e-learning",  # EdTech vertical
            seniority="head",
            target_description="Cross-platform educational apps & remote learning interfaces",
            supported_services=(TecThaService.MOBILE_APPS.value, TecThaService.SAAS_DEVELOPMENT.value),
            filter_confidence="CONFIRMED_LINKEDIN_STANDARD_TAG",
        ),
    ),
    # 4. Canada: AI/Software, Life Sciences, EdTech, B2B SaaS, Manufacturing
    "ca": (
        SearchArmBlueprint(
            service_key=TecThaService.CUSTOM_SOFTWARE.value,
            primary_role_title="VP Engineering",
            industry_tag="software",
            seniority="vp",
            target_description="Bespoke engineering & custom software development",
            supported_services=(TecThaService.CUSTOM_SOFTWARE.value, TecThaService.CLOUD_APPS.value),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.SAAS_DEVELOPMENT.value,
            primary_role_title="Chief Product Officer",
            industry_tag="b2b saas",
            seniority="c_suite",
            target_description="Multi-tenant B2B SaaS architecture & scaling",
            supported_services=(TecThaService.SAAS_DEVELOPMENT.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.CLOUD_APPS.value,
            primary_role_title="Cloud Architect",
            industry_tag="financial services",
            seniority="director",
            target_description="Secure cloud migration & serverless infrastructure",
            supported_services=(TecThaService.CLOUD_APPS.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.CLOUD_APPS.value,
            primary_role_title="Head of Technology",
            industry_tag="healthcare",
            seniority="head",
            target_description="Digital health portals & clinical management software",
            supported_services=(TecThaService.CLOUD_APPS.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.BUSINESS_ANALYTICS.value,
            primary_role_title="Chief Data Officer",
            industry_tag="software",
            seniority="c_suite",
            target_description="BI dashboards & operational product telemetry",
            supported_services=(TecThaService.BUSINESS_ANALYTICS.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.CYBERSECURITY.value,
            primary_role_title="Security Director",
            industry_tag="fintech",
            seniority="director",
            target_description="Data protection audits & application vulnerability testing",
            supported_services=(TecThaService.CYBERSECURITY.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.IT_CONSULTING.value,
            primary_role_title="Technology Director",
            industry_tag="higher education",  # EdTech vertical
            seniority="director",
            target_description="Higher education IT infrastructure & campus systems modernization",
            supported_services=(TecThaService.IT_CONSULTING.value, TecThaService.CUSTOM_SOFTWARE.value),
            filter_confidence="CONFIRMED_LINKEDIN_STANDARD_TAG",
        ),
        SearchArmBlueprint(
            service_key=TecThaService.BUSINESS_CONSULTING.value,
            primary_role_title="Chief Operating Officer",
            industry_tag="manufacturing",
            seniority="c_suite",
            target_description="Manufacturing supply chain & workflow streamlining",
            supported_services=(TecThaService.BUSINESS_CONSULTING.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.MOBILE_APPS.value,
            primary_role_title="Head of Mobile",
            industry_tag="logistics",
            seniority="head",
            target_description="Fleet tracking & logistics mobile field software",
            supported_services=(TecThaService.MOBILE_APPS.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.SEO.value,
            primary_role_title="Chief Marketing Officer",
            industry_tag="professional services",
            seniority="c_suite",
            target_description="Professional services organic visibility & SEO",
            supported_services=(TecThaService.SEO.value,),
        ),
    ),
    # 5. Australia: FinTech, Industrial automation, Healthcare, Professional Services, Logistics
    "au": (
        SearchArmBlueprint(
            service_key=TecThaService.CUSTOM_SOFTWARE.value,
            primary_role_title="Chief Technology Officer",
            industry_tag="manufacturing",
            seniority="c_suite",
            target_description="Custom automation tooling & enterprise resource integrations",
            supported_services=(TecThaService.CUSTOM_SOFTWARE.value, TecThaService.IT_CONSULTING.value),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.SAAS_DEVELOPMENT.value,
            primary_role_title="Head of Product",
            industry_tag="b2b saas",
            seniority="head",
            target_description="Australian B2B SaaS platform growth & product engineering",
            supported_services=(TecThaService.SAAS_DEVELOPMENT.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.CLOUD_APPS.value,
            primary_role_title="Cloud Architect",
            industry_tag="financial services",
            seniority="director",
            target_description="Banking cloud migration & high-availability architectures",
            supported_services=(TecThaService.CLOUD_APPS.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.CLOUD_APPS.value,
            primary_role_title="Head of Technology",
            industry_tag="healthcare",
            seniority="head",
            target_description="Clinical software scalability & telehealth cloud portals",
            supported_services=(TecThaService.CLOUD_APPS.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.BUSINESS_CONSULTING.value,
            primary_role_title="Chief Operating Officer",
            industry_tag="logistics",
            seniority="c_suite",
            target_description="Freight & supply chain bottleneck resolution",
            supported_services=(TecThaService.BUSINESS_CONSULTING.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.BUSINESS_ANALYTICS.value,
            primary_role_title="Chief Data Officer",
            industry_tag="retail",
            seniority="c_suite",
            target_description="Retail transaction analytics & customer demand forecasting",
            supported_services=(TecThaService.BUSINESS_ANALYTICS.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.IT_CONSULTING.value,
            primary_role_title="Technology Director",
            industry_tag="financial services",
            seniority="director",
            target_description="Tech stack evaluation & IT vendor contract modernization",
            supported_services=(TecThaService.IT_CONSULTING.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.CYBERSECURITY.value,
            primary_role_title="Security Director",
            industry_tag="financial services",
            seniority="director",
            target_description="Essential Eight compliance, penetration audits & application security",
            supported_services=(TecThaService.CYBERSECURITY.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.SEO.value,
            primary_role_title="Chief Marketing Officer",
            industry_tag="professional services",
            seniority="c_suite",
            target_description="Corporate & professional advisory search discovery",
            supported_services=(TecThaService.SEO.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.MOBILE_APPS.value,
            primary_role_title="Head of Mobile",
            industry_tag="logistics",
            seniority="head",
            target_description="Field service workforce mobile apps & customer tracking",
            supported_services=(TecThaService.MOBILE_APPS.value,),
        ),
    ),
    # 6. Singapore: APAC Financial Hub, FinTech/WealthTech, Regional SaaS HQs, Global Logistics
    "sg": (
        SearchArmBlueprint(
            service_key=TecThaService.CUSTOM_SOFTWARE.value,
            primary_role_title="VP Engineering",
            industry_tag="software",
            seniority="vp",
            target_description="Regional APAC software product development & systems integration",
            supported_services=(TecThaService.CUSTOM_SOFTWARE.value, TecThaService.SAAS_DEVELOPMENT.value),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.SAAS_DEVELOPMENT.value,
            primary_role_title="Chief Product Officer",
            industry_tag="b2b saas",
            seniority="c_suite",
            target_description="Regional SaaS platform architecture & cross-border multi-tenancy",
            supported_services=(TecThaService.SAAS_DEVELOPMENT.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.SAAS_DEVELOPMENT.value,
            primary_role_title="Head of Product",
            industry_tag="fintech",
            seniority="head",
            target_description="WealthTech & payment gateway software engineering",
            supported_services=(TecThaService.SAAS_DEVELOPMENT.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.CLOUD_APPS.value,
            primary_role_title="Cloud Architect",
            industry_tag="financial services",
            seniority="director",
            target_description="MAS-compliant cloud infrastructure & scalable microservices",
            supported_services=(TecThaService.CLOUD_APPS.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.MOBILE_APPS.value,
            primary_role_title="Head of Mobile",
            industry_tag="logistics",
            seniority="head",
            target_description="Maritime & air cargo mobile tracking solutions",
            supported_services=(TecThaService.MOBILE_APPS.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.BUSINESS_CONSULTING.value,
            primary_role_title="Chief Operating Officer",
            industry_tag="logistics",
            seniority="c_suite",
            target_description="Supply chain hub optimization & business process engineering",
            supported_services=(TecThaService.BUSINESS_CONSULTING.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.BUSINESS_ANALYTICS.value,
            primary_role_title="Chief Data Officer",
            industry_tag="fintech",
            seniority="c_suite",
            target_description="Financial analytics telemetry & fraud detection reporting",
            supported_services=(TecThaService.BUSINESS_ANALYTICS.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.CYBERSECURITY.value,
            primary_role_title="Security Director",
            industry_tag="fintech",
            seniority="director",
            target_description="Penetration testing & financial data protection audits",
            supported_services=(TecThaService.CYBERSECURITY.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.IT_CONSULTING.value,
            primary_role_title="Technology Director",
            industry_tag="financial services",
            seniority="director",
            target_description="Enterprise architecture review & technology stack modernization",
            supported_services=(TecThaService.IT_CONSULTING.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.SEO.value,
            primary_role_title="Chief Marketing Officer",
            industry_tag="b2b saas",
            seniority="c_suite",
            target_description="Inbound organic discovery & international technical SEO",
            supported_services=(TecThaService.SEO.value,),
        ),
    ),
    # 7. United Arab Emirates: Global Trade/Logistics, Real Estate, FinTech (DIFC/ADGM), IT Modernization
    "ae": (
        SearchArmBlueprint(
            service_key=TecThaService.CUSTOM_SOFTWARE.value,
            primary_role_title="Chief Technology Officer",
            industry_tag="logistics",
            seniority="c_suite",
            target_description="Port, customs & free-zone logistics custom software",
            supported_services=(TecThaService.CUSTOM_SOFTWARE.value, TecThaService.CLOUD_APPS.value),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.CUSTOM_SOFTWARE.value,
            primary_role_title="VP Engineering",
            industry_tag="software",
            seniority="vp",
            target_description="Enterprise software integrations & custom business logic",
            supported_services=(TecThaService.CUSTOM_SOFTWARE.value, TecThaService.SAAS_DEVELOPMENT.value),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.CLOUD_APPS.value,
            primary_role_title="Cloud Architect",
            industry_tag="financial services",
            seniority="director",
            target_description="DIFC/ADGM financial cloud services & API infrastructure",
            supported_services=(TecThaService.CLOUD_APPS.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.BUSINESS_CONSULTING.value,
            primary_role_title="Chief Operating Officer",
            industry_tag="logistics",
            seniority="c_suite",
            target_description="Operational scaling & trade process digitization",
            supported_services=(TecThaService.BUSINESS_CONSULTING.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.BUSINESS_ANALYTICS.value,
            primary_role_title="Chief Data Officer",
            industry_tag="retail",
            seniority="c_suite",
            target_description="Luxury retail, hospitality & mall customer analytics",
            supported_services=(TecThaService.BUSINESS_ANALYTICS.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.MOBILE_APPS.value,
            primary_role_title="Head of Mobile",
            industry_tag="logistics",
            seniority="head",
            target_description="Driver mobile dispatch & last-mile delivery tracking apps",
            supported_services=(TecThaService.MOBILE_APPS.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.IT_CONSULTING.value,
            primary_role_title="Technology Director",
            industry_tag="financial services",
            seniority="director",
            target_description="Infrastructure assessment, vendor selection & ERP modernization",
            supported_services=(TecThaService.IT_CONSULTING.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.CYBERSECURITY.value,
            primary_role_title="Security Director",
            industry_tag="fintech",
            seniority="director",
            target_description="Cloud security audits, penetration testing & compliance",
            supported_services=(TecThaService.CYBERSECURITY.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.SAAS_DEVELOPMENT.value,
            primary_role_title="Head of Product",
            industry_tag="fintech",
            seniority="head",
            target_description="Regional Middle East FinTech product engineering",
            supported_services=(TecThaService.SAAS_DEVELOPMENT.value,),
        ),
        SearchArmBlueprint(
            service_key=TecThaService.SEO.value,
            primary_role_title="Chief Marketing Officer",
            industry_tag="professional services",
            seniority="c_suite",
            target_description="Corporate services search visibility & technical SEO",
            supported_services=(TecThaService.SEO.value,),
        ),
    ),
}


@dataclass(frozen=True)
class PlannedSearchArm:
    """One concrete planned search arm bounded to a country and service."""
    arm_id: str
    country_name: str
    country_code: str
    service_key: str
    service_display_name: str
    natural_title: str
    analyzed_title_words: tuple[str, ...]
    dropped_stopwords: tuple[str, ...]
    industry_tag: str
    seniority: str
    headcount_range: tuple[int, int]
    canonical_terms_key: str
    provider_filters: dict[str, Any]
    provider_summary: str
    target_notes: str
    supported_services: tuple[str, ...] = ()
    filter_confidence: str = "CONFIRMED_CODE_AND_PROVIDER"


@dataclass
class CountryDiscoveryPlan:
    """Planned search arms and metrics for one target country."""
    country: TargetCountry
    search_arms: list[PlannedSearchArm] = field(default_factory=list)
    services_covered: set[str] = field(default_factory=set)
    duplicates_prevented: int = 0

    @property
    def arm_count(self) -> int:
        return len(self.search_arms)


@dataclass
class MasterDiscoveryPlan:
    """Master discovery plan consolidating all countries and services."""
    countries: list[CountryDiscoveryPlan] = field(default_factory=list)
    headcount_range: tuple[int, int] = (15, 1000)
    total_search_arms: int = 0
    total_duplicates_prevented: int = 0
    global_service_coverage: dict[str, int] = field(default_factory=dict)
    all_nine_services_covered: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "headcount_range": self.headcount_range,
            "total_search_arms": self.total_search_arms,
            "total_duplicates_prevented": self.total_duplicates_prevented,
            "all_nine_services_covered": self.all_nine_services_covered,
            "global_service_coverage": self.global_service_coverage,
            "countries": [
                {
                    "country_name": c.country.name,
                    "country_code": c.country.code,
                    "arm_count": c.arm_count,
                    "services_covered": sorted(list(c.services_covered)),
                    "duplicates_prevented": c.duplicates_prevented,
                    "search_arms": [asdict(arm) for arm in c.search_arms],
                }
                for c in self.countries
            ],
        }


def generate_search_arm_for_country(
    blueprint: SearchArmBlueprint,
    country: TargetCountry,
    headcount: tuple[int, int] = (15, 1000),
) -> PlannedSearchArm:
    """Generate a single concrete planned search arm with strict safety checks."""
    with forbid_external_network():
        written = WrittenSearch(
            title=blueprint.primary_role_title,
            tag=blueprint.industry_tag,
            state="",
            seniority=blueprint.seniority,
        )
        terms: Terms = as_terms(written, country.name)
        filters = terms.to_filters(headcount)

        # Preserve natural job-title phrase in provider-facing query:
        # Never alphabetically sort or scramble tokens (e.g. 'VP Engineering', NOT 'engineering vp').
        filters["lead_job_title"] = {
            "include": [blueprint.primary_role_title],
            "exact_match": False,
        }

        raw_title_tokens = blueprint.primary_role_title.lower().split()
        analyzed_title = tuple(sorted(list(terms.title)))
        dropped = tuple(w for w in raw_title_tokens if w in STOPWORDS)

        # Generate unique deterministic arm_id
        raw_key_material = f"{country.code}:{terms.key}:{blueprint.service_key}"
        arm_id = f"arm-{country.code}-{hashlib.md5(raw_key_material.encode()).hexdigest()[:8]}"

        service_def = TEC_THA_SERVICES.get(blueprint.service_key)
        service_display = service_def.display_name if service_def else blueprint.service_key

        return PlannedSearchArm(
            arm_id=arm_id,
            country_name=country.name,
            country_code=country.code,
            service_key=blueprint.service_key,
            service_display_name=service_display,
            natural_title=blueprint.primary_role_title,
            analyzed_title_words=analyzed_title,
            dropped_stopwords=dropped,
            industry_tag=blueprint.industry_tag,
            seniority=blueprint.seniority,
            headcount_range=headcount,
            canonical_terms_key=terms.key,
            provider_filters=filters,
            provider_summary=describe_filters(filters),
            target_notes=blueprint.target_description,
            supported_services=blueprint.supported_services or (blueprint.service_key,),
            filter_confidence=blueprint.filter_confidence,
        )


def build_master_discovery_plan(
    countries: Sequence[TargetCountry] = DEFAULT_TARGET_COUNTRIES,
    blueprints: Sequence[SearchArmBlueprint] | None = None,
    country_blueprints: Mapping[str, Sequence[SearchArmBlueprint]] | None = None,
    max_arms_per_country: int = 12,
    headcount: tuple[int, int] = (15, 1000),
) -> MasterDiscoveryPlan:
    """Build a comprehensive, deduplicated, multi-country discovery plan.
    
    Guarantees:
    - Dedicated country isolation per walk (no regional queries).
    - Meaningful country-specific industrial alignment (India EdTech/SaaS, UK FinTech, UAE Logistics, etc.).
    - Natural human-readable job titles preserved in provider queries.
    - Canonical token deduplication (identicals, permutations, and near-duplicates rejected).
    - Max arms per country allocation is strictly respected.
    - Zero external network requests or credit expenditures.
    """
    with forbid_external_network():
        master_plan = MasterDiscoveryPlan(headcount_range=headcount)
        global_services: dict[str, int] = {s.value: 0 for s in TecThaService}
        total_arms = 0
        total_dupes = 0

        for country in countries:
            c_plan = CountryDiscoveryPlan(country=country)
            seen_canonical_keys: set[str] = set()

            # Select blueprint list for this country:
            # 1. If country_blueprints mapping is provided, read country code.
            # 2. Else if blueprints sequence is explicitly passed, use blueprints (for custom test suites).
            # 3. Otherwise, use country-tailored blueprints from COUNTRY_CUSTOM_BLUEPRINTS.
            if country_blueprints is not None and country.code in country_blueprints:
                country_bps = country_blueprints[country.code]
            elif blueprints is not None:
                country_bps = blueprints
            elif country.code in COUNTRY_CUSTOM_BLUEPRINTS:
                country_bps = COUNTRY_CUSTOM_BLUEPRINTS[country.code]
            else:
                country_bps = TEC_THA_SERVICE_BLUEPRINTS

            for bp in country_bps:
                if len(c_plan.search_arms) >= max_arms_per_country:
                    break

                arm = generate_search_arm_for_country(bp, country, headcount)

                # Deduplication check: canonical_terms_key matches identicals, permutations,
                # case differences, and stopword variants.
                if arm.canonical_terms_key in seen_canonical_keys:
                    c_plan.duplicates_prevented += 1
                    total_dupes += 1
                    continue

                seen_canonical_keys.add(arm.canonical_terms_key)
                c_plan.search_arms.append(arm)
                c_plan.services_covered.add(arm.service_key)
                # Count primary service and supported services
                global_services[arm.service_key] = global_services.get(arm.service_key, 0) + 1
                total_arms += 1

            master_plan.countries.append(c_plan)

        master_plan.total_search_arms = total_arms
        master_plan.total_duplicates_prevented = total_dupes
        master_plan.global_service_coverage = global_services
        master_plan.all_nine_services_covered = all(
            count > 0 for count in global_services.values()
        )

        return master_plan
