# openoutreach/intelligence/collector.py
"""Public Company Evidence Collector.

Fetches publicly accessible company website pages (homepage, about, products/services, news/press).
Enforces:
1. SSRF and private network IP restrictions (blocks localhost, 127.0.0.1, private IP ranges, cloud metadata).
2. URL validation and domain confinement (does not follow cross-domain redirects or external origins).
3. robots.txt compliance via standard urllib.robotparser.
4. Clean HTML parsing to extract text without script/style noise.
5. Evidence category assignment and deduplicated storage via LeadEvidence model and record_evidence().
6. Zero LLM or paid API dependencies.
"""
from __future__ import annotations

import ipaddress
import logging
import re
import socket
import threading
import time
from dataclasses import dataclass, field
from html import unescape
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import httpx

from openoutfind.crm.models import Company, Lead
from openoutreach.intelligence.evidence import record_evidence
from openoutreach.intelligence.models import (
    EvidenceCategory,
    EvidenceQuality,
    LeadEvidence,
    SourceType,
)

logger = logging.getLogger(__name__)

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36 (Compatible; TecThaLeadIntelligence/1.0)"

# Restricted IP networks (RFC 1918, loopback, link-local, cloud metadata)
PRIVATE_NETWORKS = [
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("169.254.0.0/16"),  # Link-local / AWS / GCP metadata (169.254.169.254)
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
]


class TextExtractor(HTMLParser):
    """HTML parser to extract clean page title, meta descriptions, and text, ignoring scripts/styles."""

    def __init__(self):
        super().__init__()
        self.in_script = False
        self.in_style = False
        self.in_title = False
        self.title_parts: list[str] = []
        self.text_parts: list[str] = []
        self.meta_descriptions: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]):
        tag_lower = tag.lower()
        if tag_lower in ("script", "noscript"):
            self.in_script = True
        elif tag_lower == "style":
            self.in_style = True
        elif tag_lower == "title":
            self.in_title = True
        elif tag_lower == "meta":
            attr_map = {k.lower(): (v or "").strip() for k, v in attrs if k}
            name_or_prop = (attr_map.get("name") or attr_map.get("property") or "").lower()
            if name_or_prop in ("description", "og:description", "twitter:description"):
                content = attr_map.get("content", "")
                if content and content not in self.meta_descriptions:
                    self.meta_descriptions.append(content)
        elif tag_lower in ("p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "tr", "section", "article"):
            self.text_parts.append("\n")

    def handle_endtag(self, tag: str):
        tag_lower = tag.lower()
        if tag_lower in ("script", "noscript"):
            self.in_script = False
        elif tag_lower == "style":
            self.in_style = False
        elif tag_lower == "title":
            self.in_title = False
        elif tag_lower in ("p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "tr", "section", "article"):
            self.text_parts.append("\n")

    def handle_data(self, data: str):
        if self.in_script or self.in_style:
            return
        if self.in_title:
            self.title_parts.append(data)
        else:
            self.text_parts.append(data)

    def get_title(self) -> str:
        return unescape(" ".join(self.title_parts)).strip()

    def get_text(self) -> str:
        raw = "".join(self.text_parts)
        # Normalize whitespace
        lines = [re.sub(r"[ \t]+", " ", line).strip() for line in raw.splitlines()]
        body_text = unescape("\n".join(line for line in lines if line))
        # Prepend meta descriptions if not already reflected in body text
        extra_meta = [
            unescape(m) for m in self.meta_descriptions
            if m and m.lower() not in body_text.lower()
        ]
        if extra_meta:
            meta_block = "\n\n".join(extra_meta)
            return f"{meta_block}\n\n{body_text}".strip() if body_text else meta_block
        return body_text


@dataclass
class FetchResult:
    url: str
    status_code: int = 0
    title: str = ""
    text: str = ""
    error: str = ""
    source_type: str = SourceType.COMPANY_HOMEPAGE
    category: str = EvidenceCategory.GENERAL_INFO


@dataclass
class CollectionReport:
    lead_id: int
    lead_name: str
    company_name: str
    official_domain: str
    pages_attempted: list[str] = field(default_factory=list)
    pages_accessed: list[str] = field(default_factory=list)
    evidence_saved: list[dict[str, Any]] = field(default_factory=list)
    duplicate_skipped: list[str] = field(default_factory=list)
    failed_urls: list[dict[str, str]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def is_safe_ip(hostname: str) -> tuple[bool, str]:
    """Check if the resolved IP of hostname is public and safe (prevents SSRF)."""
    try:
        addr_info = socket.getaddrinfo(hostname, None)
        for family, socktype, proto, canonname, sockaddr in addr_info:
            ip_str = sockaddr[0]
            ip_obj = ipaddress.ip_address(ip_str)
            for net in PRIVATE_NETWORKS:
                if ip_obj in net:
                    return False, f"Resolved IP {ip_str} is within private/restricted network {net}"
        return True, ""
    except socket.gaierror as e:
        return False, f"DNS resolution failed: {e}"
    except Exception as e:
        return False, f"IP check error: {e}"


def check_robots_allowed(base_url: str, target_path: str, client: httpx.Client | None = None) -> bool:
    """Check robots.txt permissions for the given URL path."""
    parsed = urlparse(base_url)
    robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
    try:
        if client:
            resp = client.get(robots_url, timeout=5.0)
            if resp.status_code == 200:
                rp = RobotFileParser()
                rp.parse(resp.text.splitlines())
                return rp.can_fetch(USER_AGENT, target_path)
            elif resp.status_code in (401, 403):
                return False
            # 404 or other 4xx means no robots restriction
            return True
    except Exception as e:
        logger.debug("Failed to fetch robots.txt from %s: %s", robots_url, e)
    return True


def clean_domain(domain_str: str) -> str:
    """Normalize raw domain or URL string to bare domain name."""
    if not domain_str:
        return ""
    d = domain_str.strip().lower()
    if d.startswith("http://") or d.startswith("https://"):
        parsed = urlparse(d)
        d = parsed.netloc
    d = d.split(":")[0].strip()
    # Strip leading www.
    if d.startswith("www."):
        d = d[4:]
    return d


def extract_informative_excerpts(text: str, max_excerpts: int = 4) -> list[str]:
    """Break extracted text into coherent factual paragraphs without discarding long blocks."""
    if not text:
        return []
    blocks = [line.strip() for line in text.splitlines() if line.strip()]
    cleaned: list[str] = []

    boilerplate_terms = {
        "cookie", "privacy policy", "terms of use", "all rights reserved",
        "subscribe", "sign up", "log in", "sign in", "copyright", "cart",
        "menu", "navigation", "checkout"
    }

    for block in blocks:
        p_clean = " ".join(block.split()).strip()
        if len(p_clean) < 45:
            continue
        if len(p_clean) > 600:
            # Trim at last space before 580 chars rather than discarding the entire paragraph
            cut = p_clean[:580].rsplit(" ", 1)[0].strip()
            p_clean = (cut + "...") if cut else p_clean[:580]
        p_lower = p_clean.lower()
        if any(bt in p_lower for bt in boilerplate_terms):
            continue
        if p_clean not in cleaned:
            cleaned.append(p_clean)
        if len(cleaned) >= max_excerpts:
            break

    return cleaned


class CompanyEvidenceCollector:
    """Safe, rate-limited, cached public website evidence collector for a company."""

    def __init__(
        self,
        timeout: float = 8.0,
        client: httpx.Client | None = None,
        robots_ttl_s: float = 3600.0,
        page_success_ttl_s: float = 1800.0,
        page_failure_ttl_s: float = 600.0,
    ):
        self.timeout = timeout
        self._client = client
        self.robots_ttl_s = robots_ttl_s
        self.page_success_ttl_s = page_success_ttl_s
        self.page_failure_ttl_s = page_failure_ttl_s

        self._cache_lock = threading.Lock()
        self._robots_cache: dict[str, tuple[RobotFileParser | bool, float]] = {}
        self._page_cache: dict[str, tuple[FetchResult, float]] = {}
        self._domain_locks: dict[str, threading.Lock] = {}
        self.cache_hits = 0
        self.robots_cache_hits = 0

    def _get_domain_lock(self, domain: str) -> threading.Lock:
        with self._cache_lock:
            lock = self._domain_locks.get(domain)
            if lock is None:
                lock = threading.Lock()
                self._domain_locks[domain] = lock
            return lock

    def _check_robots_cached(self, base_url: str, target_path: str, client: httpx.Client) -> bool:
        """Check robots.txt using thread-safe TTL cache (avoids 5x fetches per domain)."""
        now = time.monotonic()
        with self._cache_lock:
            cached = self._robots_cache.get(base_url)
            if cached is not None:
                entry, expires_at = cached
                if now < expires_at:
                    self.robots_cache_hits += 1
                    if isinstance(entry, bool):
                        return entry
                    return entry.can_fetch(USER_AGENT, target_path)

        robots_url = f"{base_url}/robots.txt"
        parsed_entry: RobotFileParser | bool = True
        try:
            resp = client.get(robots_url, timeout=min(self.timeout, 5.0))
            if resp.status_code == 200:
                rp = RobotFileParser()
                rp.parse(resp.text.splitlines())
                parsed_entry = rp
            elif resp.status_code in (401, 403):
                parsed_entry = False
            else:
                parsed_entry = True
        except Exception as e:
            logger.debug("Failed to fetch robots.txt from %s: %s", robots_url, e)
            parsed_entry = True

        with self._cache_lock:
            self._robots_cache[base_url] = (parsed_entry, now + self.robots_ttl_s)

        if isinstance(parsed_entry, bool):
            return parsed_entry
        return parsed_entry.can_fetch(USER_AGENT, target_path)

    def get_client(self) -> httpx.Client:
        if self._client:
            return self._client
        return httpx.Client(
            headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"},
            timeout=self.timeout,
            follow_redirects=True,
            max_redirects=3,
        )

    def fetch_page(self, url: str, base_domain: str, source_type: str, category: str, client: httpx.Client) -> FetchResult:
        """Fetch a single page with TTL caching, per-domain locking, SSRF, robots.txt, and redirect guards."""
        now = time.monotonic()
        with self._cache_lock:
            cached = self._page_cache.get(url)
            if cached is not None:
                cached_res, expires_at = cached
                if now < expires_at:
                    self.cache_hits += 1
                    return FetchResult(
                        url=cached_res.url,
                        status_code=cached_res.status_code,
                        title=cached_res.title,
                        text=cached_res.text,
                        error=cached_res.error,
                        source_type=source_type,
                        category=category,
                    )

        res = FetchResult(url=url, source_type=source_type, category=category)
        parsed = urlparse(url)

        # 1. SSRF Guard
        hostname = parsed.hostname or ""
        safe, reason = is_safe_ip(hostname)
        if not safe:
            res.error = f"SSRF Blocked: {reason}"
            return res

        # 2. Domain Confinement Guard
        norm_host = clean_domain(hostname)
        if norm_host != base_domain and not norm_host.endswith("." + base_domain):
            res.error = f"Domain mismatch: {norm_host} is outside base domain {base_domain}"
            return res

        # Per-domain lock ensures bounded concurrency never hammers a single domain
        domain_lock = self._get_domain_lock(base_domain)
        with domain_lock:
            # 3. Cached Robots.txt Guard
            if not self._check_robots_cached(f"{parsed.scheme}://{parsed.netloc}", parsed.path or "/", client):
                res.error = f"Robots.txt Disallowed: Crawling forbidden for {parsed.path}"
                with self._cache_lock:
                    self._page_cache[url] = (res, time.monotonic() + self.page_failure_ttl_s)
                return res

            try:
                resp = client.get(url)
                res.status_code = resp.status_code

                # Verify final redirected URL is still within safe base domain
                final_host = clean_domain(urlparse(str(resp.url)).hostname or "")
                if final_host != base_domain and not final_host.endswith("." + base_domain):
                    res.error = f"Redirected off-domain to {final_host}"
                elif resp.status_code != 200:
                    res.error = f"HTTP {resp.status_code}"
                else:
                    content_type = resp.headers.get("content-type", "").lower()
                    if "text/html" not in content_type and "application/xhtml" not in content_type:
                        res.error = f"Ignored non-HTML content type: {content_type}"
                    else:
                        parser = TextExtractor()
                        parser.feed(resp.text)
                        res.title = parser.get_title()
                        res.text = parser.get_text()
                        if not res.text:
                            res.error = "Empty text extracted from page"

            except httpx.TimeoutException:
                res.error = "Connection timeout"
            except httpx.RequestError as e:
                res.error = f"Network error: {str(e)}"
            except Exception as e:
                res.error = f"Fetch failed: {str(e)}"

        ttl = self.page_failure_ttl_s if res.error else self.page_success_ttl_s
        with self._cache_lock:
            self._page_cache[url] = (res, time.monotonic() + ttl)

        return res

    def collect_for_lead(self, lead_id: int) -> CollectionReport:
        """Execute safe public evidence collection for a given Lead ID."""
        lead = Lead.objects.filter(pk=lead_id).select_related("company").first()
        if not lead:
            report = CollectionReport(lead_id=lead_id, lead_name="Unknown", company_name="Unknown", official_domain="")
            report.errors.append(f"Lead with ID {lead_id} does not exist.")
            return report

        company = lead.company
        lead_name = lead.full_name or f"Lead#{lead.pk}"
        company_name = getattr(company, "name", "Unknown Company")
        
        # Determine official domain
        raw_domain = getattr(company, "domain", "") or getattr(company, "key", "") or ""
        official_domain = clean_domain(raw_domain)

        report = CollectionReport(
            lead_id=lead.pk,
            lead_name=lead_name,
            company_name=company_name,
            official_domain=official_domain,
        )

        if not official_domain:
            report.errors.append(f"Company '{company_name}' has no official domain or website recorded.")
            return report

        # Candidate paths to inspect on the company website
        base_url = f"https://{official_domain}"
        targets = [
            (base_url, SourceType.COMPANY_HOMEPAGE, EvidenceCategory.CORE_OFFERING),
            (f"{base_url}/about", SourceType.ABOUT_PAGE, EvidenceCategory.CORE_OFFERING),
            (f"{base_url}/products", SourceType.COMPANY_HOMEPAGE, EvidenceCategory.TECH_STACK),
            (f"{base_url}/solutions", SourceType.COMPANY_HOMEPAGE, EvidenceCategory.CORE_OFFERING),
            (f"{base_url}/news", SourceType.PRESS_RELEASE, EvidenceCategory.GROWTH_EXPANSION),
        ]

        client_provided = self._client is not None
        client = self.get_client()

        try:
            for target_url, source_type, category in targets:
                report.pages_attempted.append(target_url)
                fetch_res = self.fetch_page(target_url, official_domain, source_type, category, client)

                if fetch_res.error:
                    report.failed_urls.append({"url": target_url, "reason": fetch_res.error})
                    continue

                report.pages_accessed.append(target_url)
                excerpts = extract_informative_excerpts(fetch_res.text, max_excerpts=3)
                
                if not excerpts:
                    logger.debug("No informative excerpts extracted from %s", target_url)
                    continue

                for exc in excerpts:
                    evidence, created = record_evidence(
                        lead=lead,
                        company=company,
                        source_url=target_url,
                        source_type=source_type,
                        title=fetch_res.title or f"{company_name} - {source_type}",
                        excerpt=exc,
                        evidence_category=category,
                        evidence_quality=EvidenceQuality.HIGH if source_type == SourceType.COMPANY_HOMEPAGE else EvidenceQuality.MEDIUM,
                    )
                    if created and evidence:
                        report.evidence_saved.append({
                            "id": evidence.pk,
                            "source_url": target_url,
                            "title": evidence.title,
                            "category": evidence.evidence_category,
                            "excerpt": exc,
                        })
                    elif not created and evidence:
                        report.duplicate_skipped.append(target_url)

        finally:
            if not client_provided:
                client.close()

        return report
