# openoutreach/intelligence/discovery_preview.py
"""Safe local discovery preview / dry-run capability.

Validates and simulates the OpenOutfind -> BetterContact discovery pipeline
without spending API credits, calling external LLMs, or modifying database records.
Preserves natural job-title phrases without alphabetical reordering.
"""
from __future__ import annotations

import contextlib
from dataclasses import asdict, dataclass
import json
import logging
from typing import Any, Generator
from unittest.mock import patch

from openoutfind.core.pipeline.analyzers import STOPWORDS, query_title_words
from openoutfind.core.pipeline.icp import WrittenSearch, as_terms
from openoutfind.core.pipeline.terms import Terms, place_of
from openoutfind.discovery import (
    LEAD_FINDER_URL,
    LEAD_SENIORITIES,
    SEARCH_FIELDS,
    describe_filters,
)
from openoutreach.intelligence.services import (
    TEC_THA_SERVICES,
    assess_role_relevance,
    map_role_to_potential_services,
)

logger = logging.getLogger(__name__)


class NetworkCallBlockedError(RuntimeError):
    """Raised if any external network attempt occurs during dry-run."""


@contextlib.contextmanager
def forbid_external_network() -> Generator[None, None, None]:
    """Context manager guaranteeing ZERO outgoing network traffic."""
    def _blocked_request(*args, **kwargs):
        raise NetworkCallBlockedError(
            "External network request blocked! Dry-run preview strictly prohibits external calls."
        )

    with patch("requests.Session.send", side_effect=_blocked_request), \
         patch("requests.request", side_effect=_blocked_request), \
         patch("openoutfind.enrichment.bettercontact.search_and_poll", side_effect=_blocked_request):
        yield


@dataclass(frozen=True)
class DiscoveryPreviewResult:
    scenario_name: str
    target_country: str
    written_search: dict[str, Any]
    natural_title: str
    analyzed_title_words: list[str]
    dropped_title_stopwords: list[str]
    analyzed_tag_words: list[str]
    effective_place: str
    headcount_range: tuple[int, int]
    provider_filters: dict[str, Any]
    provider_request_payload: dict[str, Any]
    provider_readable_summary: str
    potential_tec_tha_services: list[str]
    role_relevance_category: str
    role_relevance_notes: str
    provider_limitations_noted: list[str]


def generate_discovery_preview(
    scenario_name: str,
    written_search: WrittenSearch,
    country: str,
    headcount: tuple[int, int] = (15, 1000),
) -> DiscoveryPreviewResult:
    """Generate exact provider payload and audit metrics for a single discovery search."""
    with forbid_external_network():
        terms: Terms = as_terms(written_search, country)
        filters = terms.to_filters(headcount)

        # Preserve natural job-title phrase in provider query
        filters["lead_job_title"] = {
            "include": [written_search.title],
            "exact_match": False,
        }

        raw_title_tokens = written_search.title.lower().split()
        analyzed_title = sorted(list(terms.title))
        dropped_stopwords = [w for w in raw_title_tokens if w in STOPWORDS]

        raw_tag_tokens = written_search.tag.lower().split()
        analyzed_tag = list(terms.tag)

        # Map role to Tec Tha services
        matched_services = map_role_to_potential_services(written_search.title)
        relevance_cat, _, role_notes = assess_role_relevance(written_search.title)

        # Detect provider-specific limitations
        limitations = []
        if "it" in raw_title_tokens and "it" in dropped_stopwords:
            limitations.append(
                "Stopword 'it' dropped from job title; BetterContact matches 'director' instead of 'IT director'. "
                "Recommendation: Use 'Technology Director' or 'Information Technology Director'."
            )
        if len(analyzed_title) > 3:
            limitations.append(
                f"Title contains {len(analyzed_title)} required terms ({', '.join(analyzed_title)}). "
                "BetterContact uses strict AND matching; queries with >3 words may return zero candidates."
            )
        if "," in country or any(reg in country.lower() for reg in ["europe", "apac", "global", "international"]):
            limitations.append(
                f"Location '{country}' is a multi-country or regional term. BetterContact requires exact country names "
                "(e.g., 'India', 'United States'). Regions match 0 rows in lead_location."
            )
        if written_search.seniority and written_search.seniority not in LEAD_SENIORITIES:
            limitations.append(
                f"Seniority '{written_search.seniority}' is not in BetterContact vocabulary ({LEAD_SENIORITIES}). "
                "Will silently return empty results."
            )

        provider_body = {
            "filters": filters,
            "limit": 200,
            "offset": 0,
        }

        full_request = {
            "method": "POST",
            "url": LEAD_FINDER_URL,
            "headers": {
                "X-API-Key": "<REDACTED_API_KEY>",
                "Content-Type": "application/json",
            },
            "body": provider_body,
        }

        return DiscoveryPreviewResult(
            scenario_name=scenario_name,
            target_country=country,
            written_search={
                "title": written_search.title,
                "tag": written_search.tag,
                "state": written_search.state,
                "seniority": written_search.seniority,
            },
            natural_title=written_search.title,
            analyzed_title_words=analyzed_title,
            dropped_title_stopwords=dropped_stopwords,
            analyzed_tag_words=analyzed_tag,
            effective_place=terms.place,
            headcount_range=headcount,
            provider_filters=filters,
            provider_request_payload=full_request,
            provider_readable_summary=describe_filters(filters),
            potential_tec_tha_services=matched_services,
            role_relevance_category=relevance_cat,
            role_relevance_notes=role_notes,
            provider_limitations_noted=limitations,
        )


REPRESENTATIVE_SCENARIOS: list[tuple[str, WrittenSearch, str]] = [
    (
        "Scenario 1: India + Manufacturing + IT Leadership",
        WrittenSearch(
            title="Information Technology Director",
            tag="manufacturing",
            state="",
            seniority="director",
        ),
        "India",
    ),
    (
        "Scenario 2: USA + B2B SaaS + Engineering Leadership",
        WrittenSearch(
            title="VP Engineering",
            tag="saas",
            state="California",
            seniority="vp",
        ),
        "United States",
    ),
    (
        "Scenario 3: UK + Healthcare + Cybersecurity Leadership",
        WrittenSearch(
            title="Security Director",
            tag="healthcare",
            state="",
            seniority="director",
        ),
        "United Kingdom",
    ),
    (
        "Scenario 4: India + Professional Services + Marketing Leadership",
        WrittenSearch(
            title="Chief Marketing Officer",
            tag="management consulting",
            state="Karnataka",
            seniority="c_suite",
        ),
        "India",
    ),
    (
        "Scenario 5: International (Singapore/Global) + FinTech + Analytics Leadership",
        WrittenSearch(
            title="Chief Data Officer",
            tag="fintech",
            state="",
            seniority="c_suite",
        ),
        "Singapore",
    ),
]


def run_representative_previews() -> list[DiscoveryPreviewResult]:
    """Execute preview generation across the 5 representative scenarios."""
    results = []
    for name, search, country in REPRESENTATIVE_SCENARIOS:
        res = generate_discovery_preview(name, search, country, headcount=(15, 1000))
        results.append(res)
    return results
