# openoutreach/intelligence/evidence.py
"""Public Evidence Collection and Validation.

Collects public company data from allowed web endpoints (homepage, about, careers, news).
Respects access restrictions, rate limits, robots conventions, and privacy requirements.
Enforces deduplication and genuine immutability via LeadEvidence model.
"""
from __future__ import annotations

import logging
import re
from datetime import date
from typing import Any
from urllib.parse import urlparse

from openoutreach.intelligence.models import (
    EvidenceCategory,
    EvidenceQuality,
    LeadEvidence,
    SourceType,
    compute_evidence_hash,
)

logger = logging.getLogger(__name__)

# Restricted domains or patterns that must NEVER be accessed or scraped
DISALLOWED_PATTERNS = [
    re.compile(r"linkedin\.com/.*", re.IGNORECASE),
    re.compile(r".*/login.*", re.IGNORECASE),
    re.compile(r".*/signin.*", re.IGNORECASE),
    re.compile(r".*/auth/.*", re.IGNORECASE),
    re.compile(r".*/admin.*", re.IGNORECASE),
    re.compile(r".*/wp-admin/.*", re.IGNORECASE),
    re.compile(r".*/checkout.*", re.IGNORECASE),
]


def is_url_allowed(url: str) -> bool:
    """Validate that the URL is public, well-formed, and not restricted/auth-gated."""
    if not url or not isinstance(url, str):
        return False
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https"):
        return False
    if not parsed.netloc:
        return False
    
    # Check against restricted paths/domains
    full_url = url.strip()
    for pattern in DISALLOWED_PATTERNS:
        if pattern.search(full_url):
            return False
            
    return True


def record_evidence(
    lead=None,
    company=None,
    source_url: str = "",
    source_type: str = SourceType.COMPANY_HOMEPAGE,
    title: str = "",
    excerpt: str = "",
    publication_date: date | None = None,
    evidence_category: str = EvidenceCategory.GENERAL_INFO,
    evidence_quality: str = EvidenceQuality.MEDIUM,
) -> tuple[LeadEvidence | None, bool]:
    """Create and persist an evidence record safely with deduplication.
    
    Returns (LeadEvidence, created: bool).
    If an identical record already exists, returns the existing record and created=False.
    """
    if not lead and not company:
        raise ValueError("Must provide either a lead or a company.")
    if not is_url_allowed(source_url):
        logger.warning("URL %s is not permitted for evidence collection.", source_url)
        return None, False
    if not excerpt or not excerpt.strip():
        logger.warning("Empty excerpt provided for evidence record.")
        return None, False

    lead_id = lead.pk if lead else None
    company_id = company.pk if company else None
    content_hash = compute_evidence_hash(lead_id, company_id, source_url, excerpt)

    existing = LeadEvidence.objects.filter(content_hash=content_hash).first()
    if existing:
        logger.debug("Evidence with hash %s already exists (ID: %s)", content_hash, existing.pk)
        return existing, False

    evidence = LeadEvidence(
        lead=lead,
        company=company,
        source_type=source_type,
        source_url=source_url.strip(),
        title=title.strip()[:300],
        excerpt=excerpt.strip(),
        publication_date=publication_date,
        evidence_category=evidence_category,
        evidence_quality=evidence_quality,
        content_hash=content_hash,
    )
    evidence.save()
    logger.info("Recorded new public evidence [%s] for Lead#%s / Company#%s", evidence.pk, lead_id, company_id)
    return evidence, True


def extract_factual_snippets(text: str, max_snippets: int = 5) -> list[str]:
    """Break raw public text into distinct, informative factual excerpts without hallucination."""
    if not text:
        return []
    lines = [line.strip() for line in text.splitlines() if len(line.strip()) > 30]
    # Filter out navigation / boilerplate lines
    boilerplate_words = {"cookie", "privacy policy", "terms of service", "all rights reserved", "subscribe to our"}
    filtered = []
    for line in lines:
        lower = line.lower()
        if not any(bw in lower for bw in boilerplate_words):
            filtered.append(line)
        if len(filtered) >= max_snippets:
            break
    return filtered
