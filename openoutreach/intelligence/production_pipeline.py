# openoutreach/intelligence/production_pipeline.py
"""Production-Grade Autonomous B2B Lead Generation Pipeline for Tec Tha.

Integrates:
- 7-country, 72-arm discovery planner (discovery_planner.py)
- BetterContact Lead Finder (offset pagination, max 200/page) & Email Enrichment
- Public Company Evidence Collector with TTL caching & per-domain locking (collector.py)
- Company Intelligence & 9-Service Fit Engine (company_intelligence.py, services.py)
- Second-stage targeted decision-maker discovery for QUALIFIED companies (multi-contact capable)
- Thread-safe CreditBudgetManager with pre-flight reservation & cross-run daily tracking
- Persistent Job, Company, Lead Acceptance & Audit models (models.py)

Safety guarantees:
- Defaults to DRY_RUN (zero API credits, external network blocked via forbid_external_network).
- Live execution requires explicit live=True AND confirm_credits=True.
- Never sends outreach automatically.
- Never labels unverified/risky/catch-all emails as VERIFIED.
- Preserves existing CRM Lead/Company/Deal records and CSV files.
"""
from __future__ import annotations

import concurrent.futures
import hashlib
import json
import logging
import os
import random
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Callable, Sequence

from django.db import close_old_connections, transaction
from django.db.models import Sum
from django.utils import timezone

from openoutfind.crm.models import Company, Lead
from openoutreach.intelligence.collector import (
    CompanyEvidenceCollector,
    clean_domain,
    extract_informative_excerpts,
)
from openoutreach.intelligence.company_intelligence import (
    CompanyIntelligenceEngine,
    CompanyProfileInput,
    format_headcount,
)
from openoutreach.intelligence.discovery_planner import (
    DEFAULT_TARGET_COUNTRIES,
    MasterDiscoveryPlan,
    PlannedSearchArm,
    TargetCountry,
    build_master_discovery_plan,
)
from openoutreach.intelligence.discovery_preview import forbid_external_network
from openoutreach.intelligence.evidence import record_evidence
from openoutreach.intelligence.models import (
    CompanyIntelligenceRecord,
    CompanyQualificationStatus,
    EmailVerificationStatus,
    EvidenceCategory,
    EvidenceQuality,
    LeadAcceptanceStatus,
    LeadEvidence,
    OutreachLeadRecord,
    PipelineAuditEntry,
    PipelineJob,
    PipelineJobMode,
    PipelineJobStatus,
    PipelineStage,
    SourceType,
    TecThaService,
)
from openoutreach.intelligence.services import assess_role_relevance

logger = logging.getLogger(__name__)

# BetterContact Lead Finder hard cap: 200 rows/page (250 refused with HTTP 422)
BETTERCONTACT_MAX_PAGE_SIZE = 200

# Default daily budget configurable via TECTHA_DAILY_CREDIT_BUDGET env var
DEFAULT_DAILY_CREDIT_BUDGET = int(os.environ.get("TECTHA_DAILY_CREDIT_BUDGET") or 250)

# Service -> primary <=3-word buyer titles for second-stage decision-maker search
SERVICE_TARGET_BUYER_TITLES: dict[str, tuple[str, ...]] = {
    TecThaService.CUSTOM_SOFTWARE.value: ("VP Engineering", "Chief Technology Officer", "Head of Technology"),
    TecThaService.SAAS_DEVELOPMENT.value: ("Chief Product Officer", "Head of Product", "VP Engineering"),
    TecThaService.CLOUD_APPS.value: ("Cloud Architect", "Head of Technology", "VP Engineering"),
    TecThaService.BUSINESS_CONSULTING.value: ("Chief Operating Officer", "VP Operations", "Managing Director"),
    TecThaService.BUSINESS_ANALYTICS.value: ("Chief Data Officer", "Head of Analytics", "VP Operations"),
    TecThaService.MOBILE_APPS.value: ("Head of Mobile", "Chief Product Officer", "Head of Product"),
    TecThaService.SEO.value: ("Chief Marketing Officer", "Marketing Director", "Head of Growth"),
    TecThaService.IT_CONSULTING.value: ("Technology Director", "Chief Information Officer", "Head of Technology"),
    TecThaService.CYBERSECURITY.value: ("Security Director", "Head of Security", "Chief Information Officer"),
}


# ---------------------------------------------------------------------------
# Daily Progress Helpers (Cross-Run Tracking)
# ---------------------------------------------------------------------------

def get_daily_accepted_count(target_date: date | None = None) -> int:
    """Count real (non-sample) ACCEPTED outreach leads for the given working day."""
    day = target_date or timezone.localdate()
    return OutreachLeadRecord.objects.filter(
        acceptance_status=LeadAcceptanceStatus.ACCEPTED.value,
        is_sample_data=False,
        accepted_at__date=day,
    ).count()


def get_daily_credits_consumed(target_date: date | None = None) -> int:
    """Sum credits consumed across all PipelineJobs started on the given working day."""
    day = target_date or timezone.localdate()
    agg = PipelineJob.objects.filter(started_at__date=day).aggregate(total=Sum("credits_consumed"))
    return int(agg.get("total") or 0)


# ---------------------------------------------------------------------------
# Production Engineering Utilities: Retry, CreditBudgetManager, Key Resolution
# ---------------------------------------------------------------------------

class BudgetExhaustedError(Exception):
    """Raised when configured credit budget or provider balance is exhausted."""


class NonRetryableAPIError(Exception):
    """Raised for 401/402/403 or invalid-configuration errors that must not be retried."""


class CreditBudgetManager:
    """Thread-safe credit reservation and accounting manager for concurrent workers."""

    def __init__(self, max_budget: int, initial_consumed: int = 0, job: PipelineJob | None = None):
        self._max_budget = max(0, int(max_budget))
        self._consumed = max(0, int(initial_consumed))
        self._reserved = 0
        self._job = job
        self._lock = threading.Lock()

    @property
    def max_budget(self) -> int:
        return self._max_budget

    @property
    def consumed(self) -> int:
        with self._lock:
            return self._consumed

    @property
    def reserved(self) -> int:
        with self._lock:
            return self._reserved

    @property
    def remaining(self) -> int:
        with self._lock:
            return max(0, self._max_budget - self._consumed - self._reserved)

    def cap_to_provider_balance(self, provider_balance: int) -> None:
        """Lower max_budget if live BetterContact account balance is smaller."""
        with self._lock:
            if provider_balance >= 0:
                self._max_budget = min(self._max_budget, self._consumed + int(provider_balance))

    @staticmethod
    def estimate_credits(num_enrichments: int, credits_per_lookup: int = 1) -> int:
        return max(0, num_enrichments) * max(1, credits_per_lookup)

    def reserve(self, credits: int = 1) -> int:
        """Atomically reserve credits before submitting a paid request."""
        if credits <= 0:
            return 0
        with self._lock:
            if self._consumed + self._reserved + credits > self._max_budget:
                raise BudgetExhaustedError(
                    f"Credit budget reached (consumed={self._consumed}, reserved={self._reserved}, max={self._max_budget})."
                )
            self._reserved += credits
            return credits

    def commit(self, reserved: int = 1, actual: int = 1, persist: bool = False) -> int:
        """Convert reserved credits into consumed credits (optionally persisting to PipelineJob)."""
        with self._lock:
            self._reserved = max(0, self._reserved - max(0, reserved))
            self._consumed += max(0, actual)
            new_consumed = self._consumed
        if persist:
            self.sync_to_job()
        return new_consumed

    def release(self, reserved: int = 1) -> None:
        """Release reserved credits if a request failed before incurring provider charges."""
        with self._lock:
            self._reserved = max(0, self._reserved - max(0, reserved))

    def sync_to_job(self) -> None:
        """Persist current credit consumption and remaining budget to PipelineJob (main thread)."""
        if self._job is None:
            return
        with self._lock:
            new_consumed = self._consumed
            remaining = max(0, self._max_budget - self._consumed - self._reserved)
        self._job.credits_consumed = new_consumed
        cp = dict(self._job.checkpoint_state or {})
        cp["remaining_credits"] = remaining
        self._job.checkpoint_state = cp
        self._job.save(update_fields=["credits_consumed", "checkpoint_state", "updated_at"])


def resolve_bettercontact_api_key() -> str:
    """Resolve BetterContact API key securely from environment or saved SiteConfig.

    Checks in priority order without logging or exposing the secret:
    1. BETTERCONTACT_API_KEY env var
    2. OPENOUTFIND_BETTERCONTACT_API_KEY env var
    3. openoutfind.core.config.SiteConfig.load().bettercontact_api_key
    4. openoutreach.config.models.SiteConfig.load().bettercontact_api_key (DB-persisted)
    """
    for var in ("BETTERCONTACT_API_KEY", "OPENOUTFIND_BETTERCONTACT_API_KEY"):
        env_key = (os.environ.get(var) or "").strip()
        if env_key:
            return env_key
    try:
        from openoutfind.core.config import SiteConfig as FindSiteConfig
        cfg_key = (FindSiteConfig.load().bettercontact_api_key or "").strip()
        if cfg_key:
            return cfg_key
    except Exception:
        pass
    try:
        from openoutreach.config.models import SiteConfig as OutreachSiteConfig
        db_key = (OutreachSiteConfig.load().bettercontact_api_key or "").strip()
        if db_key:
            return db_key
    except Exception:
        pass
    return ""


def require_bettercontact_api_key() -> str:
    """Return resolved BetterContact API key or fail loudly with an actionable error."""
    key = resolve_bettercontact_api_key()
    if not key:
        raise NonRetryableAPIError(
            "No BetterContact API key configured. Set BETTERCONTACT_API_KEY, "
            "OPENOUTFIND_BETTERCONTACT_API_KEY, or save a key in SiteConfig."
        )
    return key


def fetch_bettercontact_credit_balance(api_key: str) -> int:
    """Fetch BetterContact account credit balance using an explicitly resolved API key."""
    from openoutfind.enrichment.bettercontact import (
        _ACCOUNT_URL,
        _as_credit_count,
        _request,
        _session,
    )
    from openoutfind.enrichment.provider import ProviderUnavailable
    import requests

    if not api_key:
        raise NonRetryableAPIError("No BetterContact API key provided for credit balance check.")
    with _session(api_key) as session:
        try:
            body = _request(session, "GET", _ACCOUNT_URL).json()
        except (requests.RequestException, TimeoutError, ProviderUnavailable) as exc:
            raise NonRetryableAPIError(f"BetterContact credit balance check failed: {exc}") from exc
    return _as_credit_count(body)


def retry_with_backoff(
    fn: Callable[[], Any],
    max_attempts: int = 3,
    base_delay: float = 1.0,
    max_delay: float = 30.0,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Any:
    """Execute fn() with exponential backoff + jitter for transient failures."""
    last_exc: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            return fn()
        except NonRetryableAPIError:
            raise
        except Exception as exc:
            last_exc = exc
            msg = str(exc).lower()
            if any(code in msg for code in ("401", "402", "403", "unauthorized", "payment required")):
                raise NonRetryableAPIError(str(exc)) from exc
            if attempt >= max_attempts:
                break
            delay = min(max_delay, base_delay * (2 ** (attempt - 1)))
            jitter = random.uniform(0.0, delay * 0.25)
            logger.warning("Transient error on attempt %d/%d (%s); retrying in %.2fs", attempt, max_attempts, exc, delay + jitter)
            sleep_fn(delay + jitter)
    assert last_exc is not None
    raise last_exc


def log_audit(
    job: PipelineJob | None,
    entity_type: str,
    entity_id: int,
    action: str,
    details: dict[str, Any] | None = None,
) -> PipelineAuditEntry:
    """Record an immutable audit entry for qualification, enrichment, or acceptance."""
    return PipelineAuditEntry.objects.create(
        job=job,
        entity_type=entity_type,
        entity_id=entity_id,
        action=action,
        details=details or {},
    )


def map_provider_email_status(raw_status: str | None, email: str | None) -> str:
    """Strictly classify BetterContact email status without ever over-claiming verification."""
    if not email or not str(email).strip():
        return EmailVerificationStatus.UNAVAILABLE.value
    norm = (raw_status or "").strip().lower()
    if norm in ("valid", "deliverable"):
        return EmailVerificationStatus.VERIFIED.value
    if norm in ("catch_all_safe", "catch_all", "accept_all", "risky"):
        return EmailVerificationStatus.RISKY.value
    if norm in ("invalid", "undeliverable", "bounce", "bounced"):
        return EmailVerificationStatus.INVALID.value
    return EmailVerificationStatus.UNKNOWN.value


def _fingerprint_page_rows(rows: Sequence[dict[str, Any]]) -> str:
    """Compute a deterministic fingerprint for a discovery page to detect repeated pages."""
    keys = sorted(
        f"{(r.get('contact_profile_url') or r.get('linkedin_url') or r.get('contact_full_name') or '').strip().lower()}"
        f":{(r.get('company_domain') or r.get('company_name') or '').strip().lower()}"
        for r in rows
    )
    return hashlib.sha256(json.dumps(keys).encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Stage Configuration & Pipeline Orchestrator
# ---------------------------------------------------------------------------

@dataclass
class PipelineRunConfig:
    """Configuration for a production or pilot pipeline run."""
    target_accepted_leads: int = 100
    target_unique_companies: int = 100
    discovery_only: bool = False
    max_credits_budget: int = DEFAULT_DAILY_CREDIT_BUDGET
    max_companies: int | None = None
    countries: list[str] = field(default_factory=list)  # ISO alpha-2 codes, empty = all 7
    services: list[str] = field(default_factory=list)   # TecThaService keys, empty = all 9
    mode: str = PipelineJobMode.DRY_RUN.value
    live: bool = False
    confirm_credits: bool = False
    discovery_limit_per_arm: int = 100
    max_pages_per_arm: int = 5
    max_second_stage_contacts_per_company: int = 5
    max_accepted_per_company: int = 3
    research_concurrency: int = 4
    enrichment_concurrency: int = 4
    http_timeout: float = 8.0
    resume_job_id: str | None = None
    resume_today: bool = False


@dataclass
class DiscoveryPageResult:
    """Normalized return shape from a discovery page fetch."""
    rows: list[dict[str, Any]]
    leads_found: int | None = None


class ProductionLeadPipeline:
    """Orchestrates Discovery -> Research -> Qualification -> Decision-Makers -> Enrichment -> Acceptance."""

    def __init__(
        self,
        config: PipelineRunConfig | None = None,
        collector: CompanyEvidenceCollector | None = None,
        engine: CompanyIntelligenceEngine | None = None,
        discovery_fetcher: Callable[..., Any] | None = None,
        second_stage_fetcher: Callable[[CompanyIntelligenceRecord, list[str], int], list[dict[str, Any]]] | None = None,
        enrichment_caller: Callable[[Lead, Company], dict[str, Any]] | None = None,
    ):
        self.config = config or PipelineRunConfig()
        self.collector = collector or CompanyEvidenceCollector(timeout=self.config.http_timeout)
        self.engine = engine or CompanyIntelligenceEngine()
        self._discovery_fetcher = discovery_fetcher
        self._second_stage_fetcher = second_stage_fetcher
        self._enrichment_caller = enrichment_caller
        self._budget_manager: CreditBudgetManager | None = None

    # ------------------------------------------------------------------
    # Job Lifecycle, Cross-Run Daily Progress & Recovery
    # ------------------------------------------------------------------

    def get_or_create_job(self) -> PipelineJob:
        """Create a new PipelineJob or resume an interrupted/same-day job from checkpoint_state."""
        if self.config.resume_job_id:
            job = PipelineJob.objects.filter(job_id=self.config.resume_job_id).first()
            if not job:
                raise ValueError(f"Cannot resume: PipelineJob '{self.config.resume_job_id}' not found.")
            job.status = PipelineJobStatus.RUNNING.value
            job.save(update_fields=["status", "updated_at"])
            log_audit(job, "JOB", job.pk, "JOB_RESUMED", {"checkpoint": job.checkpoint_state})
            return job

        today = timezone.localdate()
        base_checkpoint: dict[str, Any] = {
            "completed_arms": [],
            "arm_offsets": {},
            "arm_page_hashes": {},
            "researched_company_ids": [],
            "second_stage_searched_companies": [],
            "enriched_lead_ids": [],
            "remaining_credits": self.config.max_credits_budget,
        }

        if self.config.resume_today:
            # Carry forward checkpoint progress from today's latest job so we never restart completed work
            prev_today = (
                PipelineJob.objects.filter(started_at__date=today, mode=self.config.mode)
                .order_by("-started_at")
                .first()
            )
            if prev_today:
                if prev_today.status in (PipelineJobStatus.RUNNING.value, PipelineJobStatus.FAILED.value):
                    prev_today.status = PipelineJobStatus.RUNNING.value
                    prev_today.save(update_fields=["status", "updated_at"])
                    log_audit(prev_today, "JOB", prev_today.pk, "JOB_RESUMED_TODAY", {"checkpoint": prev_today.checkpoint_state})
                    return prev_today
                prev_cp = dict(prev_today.checkpoint_state or {})
                for key in ("completed_arms", "arm_offsets", "arm_page_hashes", "researched_company_ids", "second_stage_searched_companies", "enriched_lead_ids"):
                    if key in prev_cp:
                        base_checkpoint[key] = prev_cp[key]

        job_id = f"job-{timezone.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        job = PipelineJob.objects.create(
            job_id=job_id,
            mode=self.config.mode,
            status=PipelineJobStatus.RUNNING.value,
            current_stage=PipelineStage.DISCOVERY.value,
            target_accepted_leads=self.config.target_accepted_leads,
            max_credits_budget=self.config.max_credits_budget,
            max_companies=self.config.max_companies,
            countries_filter=self.config.countries,
            services_filter=self.config.services,
            checkpoint_state=base_checkpoint,
        )
        log_audit(job, "JOB", job.pk, "JOB_STARTED", {"mode": self.config.mode, "target": self.config.target_accepted_leads})
        return job

    def _init_budget_manager(self, job: PipelineJob) -> CreditBudgetManager:
        mgr = CreditBudgetManager(
            max_budget=job.max_credits_budget,
            initial_consumed=job.credits_consumed,
            job=job,
        )
        if self.config.live and self.config.confirm_credits and self._enrichment_caller is None and not self.config.discovery_only:
            api_key = require_bettercontact_api_key()
            try:
                live_bal = fetch_bettercontact_credit_balance(api_key)
                mgr.cap_to_provider_balance(live_bal)
            except NonRetryableAPIError:
                raise
            except Exception as exc:
                logger.warning("Could not pre-flight BetterContact credit balance: %s", exc)
        self._budget_manager = mgr
        return mgr

    def _assert_live_authorized(self) -> None:
        if self.config.mode in (PipelineJobMode.LIVE.value, PipelineJobMode.PILOT.value) and self.config.live:
            if not self.config.confirm_credits:
                raise PermissionError(
                    "Live execution consumes paid API credits. Pass confirm_credits=True (--confirm-credits) to proceed."
                )
            if self._discovery_fetcher is None or self._enrichment_caller is None:
                require_bettercontact_api_key()

    def _record_error(self, job: PipelineJob, stage: str, message: str) -> None:
        errors = list(job.error_log or [])
        errors.append({
            "timestamp": timezone.now().isoformat(),
            "stage": stage,
            "message": message[:500],
        })
        job.error_log = errors[-200:]
        job.save(update_fields=["error_log", "updated_at"])

    def _daily_progress_count(self, job: PipelineJob) -> int:
        """Total accepted leads toward today's daily target (cross-run when resume_today=True, else job-level)."""
        if self.config.resume_today:
            return max(job.leads_accepted, get_daily_accepted_count())
        return job.leads_accepted

    def _target_reached(self, job: PipelineJob) -> bool:
        """Check whether the configured target (unique companies in discovery-only, else accepted leads) is reached."""
        if self.config.discovery_only:
            return job.unique_companies >= self.config.target_unique_companies
        return self._daily_progress_count(job) >= job.target_accepted_leads

    # ------------------------------------------------------------------
    # Stage A: Multi-Page Discovery & Deduplication
    # ------------------------------------------------------------------

    def build_filtered_discovery_plan(self) -> MasterDiscoveryPlan:
        """Build multi-country discovery plan filtered by configured countries & services."""
        countries: Sequence[TargetCountry] = DEFAULT_TARGET_COUNTRIES
        if self.config.countries:
            wanted = {c.strip().lower() for c in self.config.countries}
            countries = tuple(c for c in DEFAULT_TARGET_COUNTRIES if c.code.lower() in wanted or c.name.lower() in wanted)
            if not countries:
                raise ValueError(f"No matching countries found for filter: {self.config.countries}")

        plan = build_master_discovery_plan(countries=countries)
        if self.config.services:
            wanted_svcs = {s.strip().upper() for s in self.config.services}
            for c_plan in plan.countries:
                c_plan.search_arms = [
                    arm for arm in c_plan.search_arms if arm.service_key in wanted_svcs
                ]
                c_plan.services_covered = {arm.service_key for arm in c_plan.search_arms}
        return plan

    def _effective_page_size(self) -> int:
        return min(max(1, int(self.config.discovery_limit_per_arm)), BETTERCONTACT_MAX_PAGE_SIZE)

    def _fetch_discovery_page(self, arm: PlannedSearchArm, limit: int, offset: int) -> DiscoveryPageResult:
        """Fetch a single discovery page via injected fetcher or live BetterContact Lead Finder."""
        if self._discovery_fetcher is not None:
            try:
                raw = self._discovery_fetcher(arm, limit, offset)
            except TypeError:
                raw = self._discovery_fetcher(arm, limit)
            if isinstance(raw, DiscoveryPageResult):
                return raw
            if isinstance(raw, tuple) and len(raw) == 2:
                return DiscoveryPageResult(rows=list(raw[0] or []), leads_found=raw[1])
            return DiscoveryPageResult(rows=list(raw or []), leads_found=None)

        if self.config.live and self.config.confirm_credits:
            from openoutfind.discovery import search as bc_search
            api_key = require_bettercontact_api_key()
            fetched = retry_with_backoff(
                lambda: bc_search(
                    api_key=api_key,
                    filters=arm.provider_filters,
                    limit=limit,
                    offset=offset,
                    first_poll_s=2.0,
                )
            )
            return DiscoveryPageResult(
                rows=list(fetched.page.leads or []),
                leads_found=fetched.page.leads_found,
            )

        return DiscoveryPageResult(rows=[], leads_found=0)

    @transaction.atomic
    def ingest_discovery_rows(
        self,
        job: PipelineJob,
        rows: list[dict[str, Any]],
        arm_label: str,
        country_code: str,
        service_key: str = "",
        industry_tag: str = "",
        is_sample_data: bool = False,
    ) -> list[CompanyIntelligenceRecord]:
        """Normalize, deduplicate by domain & name, and persist discovered companies/leads."""
        from openoutfind.discovery import company_for, person_for, profile_text_for, source_fields_for

        records: list[CompanyIntelligenceRecord] = []
        seen_company_ids: set[int] = set()
        dupes_in_batch = 0

        for raw_row in rows:
            job.companies_discovered += 1
            row = dict(raw_row)
            norm_dom = clean_domain(row.get("company_domain") or "")
            if norm_dom:
                row["company_domain"] = norm_dom

            # Domain-first deduplication: reuse existing Company if normalized domain already seen
            existing_intel = (
                CompanyIntelligenceRecord.objects.filter(normalized_domain=norm_dom).select_related("company").first()
                if norm_dom
                else None
            )
            if existing_intel is not None:
                company = existing_intel.company
            else:
                company = company_for(row)
            if company is None:
                continue

            raw_name = (company.name or "").strip()
            raw_domain = clean_domain(company.domain or norm_dom or "")
            row_industry = (row.get("company_industry") or industry_tag or "").strip()

            intel_rec, rec_created = CompanyIntelligenceRecord.objects.get_or_create(
                company=company,
                defaults={
                    "last_job": job,
                    "normalized_domain": raw_domain,
                    "normalized_name": raw_name.lower(),
                    "industry": row_industry[:150],
                    "discovery_source": arm_label,
                    "headcount_display": format_headcount(company.employees_min, company.employees_max),
                    "is_sample_data": is_sample_data,
                },
            )
            if not rec_created:
                dupes_in_batch += 1
                if intel_rec.last_job_id != job.pk:
                    intel_rec.last_job = job
                    intel_rec.save(update_fields=["last_job", "updated_at"])

            if company.pk not in seen_company_ids:
                seen_company_ids.add(company.pk)
                if rec_created:
                    job.unique_companies += 1
                    c_yield = dict(job.country_yield or {})
                    c_yield[country_code] = c_yield.get(country_code, 0) + 1
                    job.country_yield = c_yield
                    if self.config.discovery_only and service_key:
                        s_yield = dict(job.service_yield or {})
                        s_yield[service_key] = s_yield.get(service_key, 0) + 1
                        job.service_yield = s_yield
                records.append(intel_rec)

            p_data = person_for(row)
            profile_url = (
                p_data.get("profile_url")
                or row.get("contact_profile_url")
                or row.get("linkedin_url")
                or ""
            ).strip() or None
            full_name = (p_data.get("full_name") or "").strip() or None
            job_title = (p_data.get("job_title") or "").strip() or None

            if profile_url or (full_name and job_title):
                lead = None
                if profile_url:
                    lead = Lead.objects.filter(profile_url=profile_url).first()
                if lead is None and full_name and job_title:
                    lead = Lead.objects.filter(
                        company=company,
                        full_name__iexact=full_name,
                        job_title__iexact=job_title,
                    ).first()

                if lead is None:
                    Lead.objects.create(
                        profile_url=profile_url,
                        country_code=country_code,
                        full_name=full_name[:200] if full_name else None,
                        job_title=job_title[:200] if job_title else None,
                        company=company,
                        profile_text=profile_text_for(row),
                        source_fields=source_fields_for(row),
                    )
                    job.decision_makers_found += 1

        cp = dict(job.checkpoint_state or {})
        cp["duplicates_skipped"] = int(cp.get("duplicates_skipped", 0)) + dupes_in_batch
        job.checkpoint_state = cp
        job.save(update_fields=[
            "companies_discovered", "unique_companies", "decision_makers_found",
            "country_yield", "service_yield", "checkpoint_state", "updated_at",
        ])
        return records

    # ------------------------------------------------------------------
    # Stage B: Pure-HTTP Concurrent Fetch + Main-Thread Evidence Persistence
    # ------------------------------------------------------------------

    def _fetch_company_pages_http(
        self,
        domain: str,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """Pure HTTP fetch & static extraction (zero DB access; safe for worker threads)."""
        close_old_connections()
        base_url = f"https://{domain}"
        targets = [
            (base_url, SourceType.COMPANY_HOMEPAGE.value, EvidenceCategory.CORE_OFFERING.value),
            (f"{base_url}/about", SourceType.ABOUT_PAGE.value, EvidenceCategory.CORE_OFFERING.value),
            (f"{base_url}/solutions", SourceType.COMPANY_HOMEPAGE.value, EvidenceCategory.CORE_OFFERING.value),
            (f"{base_url}/products", SourceType.COMPANY_HOMEPAGE.value, EvidenceCategory.TECH_STACK.value),
            (f"{base_url}/news", SourceType.PRESS_RELEASE.value, EvidenceCategory.GROWTH_EXPANSION.value),
        ]

        extracted_items: list[dict[str, Any]] = []
        errors: list[str] = []
        client_provided = self.collector._client is not None
        client = self.collector.get_client()

        try:
            for target_url, s_type, cat in targets:
                res = self.collector.fetch_page(target_url, domain, s_type, cat, client)
                if res.error:
                    errors.append(f"{target_url}: {res.error}")
                    continue
                excerpts = extract_informative_excerpts(res.text, max_excerpts=3)
                for exc in excerpts:
                    extracted_items.append({
                        "source_url": target_url,
                        "source_type": s_type,
                        "title": res.title,
                        "excerpt": exc,
                        "category": cat,
                        "quality": (
                            EvidenceQuality.HIGH.value
                            if s_type == SourceType.COMPANY_HOMEPAGE.value
                            else EvidenceQuality.MEDIUM.value
                        ),
                    })
        finally:
            if not client_provided:
                client.close()
        return extracted_items, errors

    def _persist_company_evidence(
        self,
        job: PipelineJob,
        intel_rec: CompanyIntelligenceRecord,
        extracted_items: list[dict[str, Any]],
        errors: list[str],
    ) -> list[LeadEvidence]:
        """Persist extracted evidence items on the main thread (SQLite-safe)."""
        company = intel_rec.company
        domain = clean_domain(intel_rec.normalized_domain or company.domain or "")
        saved: list[LeadEvidence] = []
        for item in extracted_items:
            ev, _created = record_evidence(
                lead=None,
                company=company,
                source_url=item["source_url"],
                source_type=item["source_type"],
                title=item["title"] or f"{company.name or domain} - {item['source_type']}",
                excerpt=item["excerpt"],
                evidence_category=item["category"],
                evidence_quality=item["quality"],
            )
            if ev:
                saved.append(ev)

        intel_rec.research_status = "COMPLETED" if saved else "FAILED_INACCESSIBLE"
        if saved:
            intel_rec.research_error = ""
        elif errors:
            intel_rec.research_error = "; ".join(errors[:3])
        else:
            intel_rec.research_error = "No informative text excerpts extracted (likely JS-rendered or minimal static HTML)."
        intel_rec.researched_at = timezone.now()
        intel_rec.save(update_fields=["research_status", "research_error", "researched_at", "updated_at"])
        return saved

    def research_company(self, job: PipelineJob, intel_rec: CompanyIntelligenceRecord) -> list[LeadEvidence]:
        """Research a single company (reusing cached/stored evidence when present)."""
        company = intel_rec.company
        domain = clean_domain(intel_rec.normalized_domain or company.domain or "")

        existing_evidence = list(LeadEvidence.objects.filter(company=company).order_by("-collected_at"))
        if existing_evidence:
            intel_rec.research_status = "COMPLETED"
            intel_rec.save(update_fields=["research_status", "updated_at"])
            return existing_evidence

        if not domain:
            intel_rec.research_status = "FAILED_INACCESSIBLE"
            intel_rec.research_error = "No valid company domain recorded."
            intel_rec.save(update_fields=["research_status", "research_error", "updated_at"])
            return []

        if self.config.mode == PipelineJobMode.DRY_RUN.value and not self.config.live:
            intel_rec.research_status = "COMPLETED"
            intel_rec.save(update_fields=["research_status", "updated_at"])
            return existing_evidence

        extracted_items, errors = self._fetch_company_pages_http(domain)
        return self._persist_company_evidence(job, intel_rec, extracted_items, errors)

    def research_companies_batch(
        self,
        job: PipelineJob,
        intel_recs: list[CompanyIntelligenceRecord],
    ) -> None:
        """Research multiple companies with concurrent HTTP workers and main-thread DB writes."""
        if not intel_recs:
            return

        need_http: list[tuple[CompanyIntelligenceRecord, str]] = []
        for rec in intel_recs:
            existing_ev = list(LeadEvidence.objects.filter(company=rec.company).order_by("-collected_at"))
            if existing_ev:
                rec.research_status = "COMPLETED"
                rec.save(update_fields=["research_status", "updated_at"])
                job.companies_researched += 1
                continue
            domain = clean_domain(rec.normalized_domain or rec.company.domain or "")
            if not domain:
                rec.research_status = "FAILED_INACCESSIBLE"
                rec.research_error = "No valid company domain recorded."
                rec.save(update_fields=["research_status", "research_error", "updated_at"])
                job.companies_researched += 1
                continue
            if self.config.mode == PipelineJobMode.DRY_RUN.value and not self.config.live:
                rec.research_status = "COMPLETED"
                rec.save(update_fields=["research_status", "updated_at"])
                job.companies_researched += 1
                continue
            need_http.append((rec, domain))

        if need_http:
            max_workers = max(1, min(int(self.config.research_concurrency), len(need_http)))
            if max_workers == 1:
                for rec, domain in need_http:
                    items, errs = self._fetch_company_pages_http(domain)
                    saved = self._persist_company_evidence(job, rec, items, errs)
                    job.companies_researched += 1
                    log_audit(job, "COMPANY", rec.company_id, "COMPANY_RESEARCHED", {
                        "evidence_count": len(saved), "status": rec.research_status,
                    })
            else:
                with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
                    fut_map = {pool.submit(self._fetch_company_pages_http, dom): rec for rec, dom in need_http}
                    for fut in concurrent.futures.as_completed(fut_map):
                        rec = fut_map[fut]
                        try:
                            items, errs = fut.result()
                            saved = self._persist_company_evidence(job, rec, items, errs)
                            job.companies_researched += 1
                            log_audit(job, "COMPANY", rec.company_id, "COMPANY_RESEARCHED", {
                                "evidence_count": len(saved), "status": rec.research_status,
                            })
                        except Exception as exc:
                            self._record_error(job, PipelineStage.COMPANY_RESEARCH.value, f"Company#{rec.company_id}: {exc}")

        job.save(update_fields=["companies_researched", "updated_at"])

    # ------------------------------------------------------------------
    # Stage C: Company Qualification
    # ------------------------------------------------------------------

    @transaction.atomic
    def qualify_company(self, job: PipelineJob, intel_rec: CompanyIntelligenceRecord) -> CompanyIntelligenceRecord:
        """Evaluate company ICP fit, 9-service fit, buying intent, and QUALIFIED/REVIEW/REJECTED status."""
        company = intel_rec.company
        ev_rows = list(LeadEvidence.objects.filter(company=company).order_by("-collected_at"))
        pages = [
            {
                "url": ev.source_url,
                "source_type": ev.source_type,
                "evidence_category": ev.evidence_category,
                "title": ev.title,
                "text": ev.excerpt,
                "collection_date": ev.collected_at.date().isoformat(),
                "quality": ev.evidence_quality,
            }
            for ev in ev_rows
        ]
        profile = CompanyProfileInput(
            name=company.name or company.domain or company.key,
            domain=company.domain or intel_rec.normalized_domain,
            employees_min=company.employees_min,
            employees_max=company.employees_max,
            is_offline_sample=intel_rec.is_sample_data,
            pages=pages,
        )
        result = self.engine.evaluate_company(profile)

        intel_rec.industry = result.industry[:150]
        intel_rec.business_model = result.business_model[:150]
        intel_rec.headcount_display = result.headcount_display[:64]
        intel_rec.icp_fit_status = result.icp_fit_status
        intel_rec.icp_fit_rationale = result.icp_fit_rationale
        intel_rec.buying_intent_status = result.buying_intent_status
        intel_rec.buying_intent_rationale = result.buying_intent_rationale
        intel_rec.matched_services = result.matched_services
        intel_rec.service_assessments_json = [
            {
                "service_key": sa.service_key,
                "fit_level": sa.fit_level,
                "reasoning": sa.reasoning,
                "supporting_evidence_urls": sa.supporting_evidence_urls,
            }
            for sa in result.service_assessments
            if sa.fit_level != "NO_EVIDENCE"
        ]
        intel_rec.extracted_signals = result.extracted_signals
        intel_rec.qualification_status = result.status
        intel_rec.decision_rationale = result.decision_rationale
        intel_rec.save()

        if result.status == CompanyQualificationStatus.QUALIFIED.value:
            job.companies_qualified += 1
            s_yield = dict(job.service_yield or {})
            for svc in result.matched_services:
                s_yield[svc] = s_yield.get(svc, 0) + 1
            job.service_yield = s_yield
        elif result.status == CompanyQualificationStatus.REJECTED.value:
            job.companies_rejected += 1
            reasons = dict(job.rejection_reasons or {})
            reason_key = result.icp_fit_status
            reasons[reason_key] = reasons.get(reason_key, 0) + 1
            job.rejection_reasons = reasons
        else:
            job.companies_review += 1

        job.save(update_fields=[
            "companies_qualified", "companies_rejected", "companies_review",
            "service_yield", "rejection_reasons", "updated_at",
        ])
        log_audit(job, "COMPANY", company.pk, f"COMPANY_{result.status}", {
            "matched_services": result.matched_services,
            "icp_fit": result.icp_fit_status,
            "buying_intent": result.buying_intent_status,
        })
        return intel_rec

    # ------------------------------------------------------------------
    # Stage D: Decision-Maker Discovery & Second-Stage Lookup
    # ------------------------------------------------------------------

    def prioritize_decision_makers(
        self,
        intel_rec: CompanyIntelligenceRecord,
    ) -> list[tuple[Lead, str, list[str]]]:
        """Return prioritized DIRECT_BUYER decision-makers at a QUALIFIED company."""
        if intel_rec.qualification_status != CompanyQualificationStatus.QUALIFIED.value:
            return []

        leads = list(
            Lead.objects.filter(company=intel_rec.company, disqualified=False, synthetic=False)
            .order_by("pk")
        )
        qualified_svcs = set(intel_rec.matched_services or [])
        prioritized: list[tuple[int, Lead, str, list[str]]] = []

        for lead in leads:
            if not lead.full_name or not lead.job_title:
                continue
            rel_cat, role_svcs, _ = assess_role_relevance(lead.job_title)
            overlap = [s for s in role_svcs if s in qualified_svcs]
            if rel_cat == "DIRECT_BUYER" and overlap:
                score = 2
            elif rel_cat == "DIRECT_BUYER":
                score = 1
            else:
                score = 0
            if score > 0:
                prioritized.append((score, lead, rel_cat, overlap or role_svcs))

        prioritized.sort(key=lambda item: (-item[0], item[1].pk))
        return [(lead, rel_cat, svcs) for _, lead, rel_cat, svcs in prioritized]

    def _select_buyer_titles_for_services(self, matched_services: list[str]) -> list[str]:
        """Select deduplicated <=3-word buyer titles matching the company's qualified services."""
        titles: list[str] = []
        for svc in matched_services:
            for t in SERVICE_TARGET_BUYER_TITLES.get(svc, ()):
                if t not in titles:
                    titles.append(t)
        return titles[:4] or ["Chief Technology Officer", "VP Engineering"]

    def _default_live_second_stage_fetch(
        self,
        intel_rec: CompanyIntelligenceRecord,
        buyer_titles: list[str],
        limit: int,
        country_name: str = "",
    ) -> list[dict[str, Any]]:
        """Execute targeted BetterContact Lead Finder search for decision-makers at a specific company."""
        from openoutfind.discovery import search as bc_search
        api_key = require_bettercontact_api_key()

        domain = clean_domain(intel_rec.normalized_domain or intel_rec.company.domain or "")
        filters: dict[str, Any] = {
            "lead_job_title": {"include": buyer_titles, "exact_match": False},
            "company_headcount_min": 15,
            "company_headcount_max": 1000,
        }
        if country_name:
            filters["lead_location"] = {"include": [country_name]}
        if domain:
            filters["company_domain"] = {"include": [domain]}
        elif intel_rec.company.name:
            filters["company_name"] = {"include": [intel_rec.company.name]}

        fetched = retry_with_backoff(
            lambda: bc_search(api_key=api_key, filters=filters, limit=limit, offset=0, first_poll_s=2.0)
        )
        return list(fetched.page.leads or [])

    def second_stage_decision_maker_lookup(
        self,
        job: PipelineJob,
        intel_rec: CompanyIntelligenceRecord,
        country_code: str,
        country_name: str = "",
    ) -> list[tuple[Lead, str, list[str]]]:
        """Search for DIRECT_BUYER contacts at a QUALIFIED company when none exist yet."""
        existing = self.prioritize_decision_makers(intel_rec)
        if existing:
            return existing

        cp = dict(job.checkpoint_state or {})
        searched_ids = set(cp.get("second_stage_searched_companies") or [])
        if intel_rec.company_id in searched_ids:
            return []
        if PipelineAuditEntry.objects.filter(
            entity_type="COMPANY",
            entity_id=intel_rec.company_id,
            action="SECOND_STAGE_DM_SEARCH",
        ).exists():
            return []

        buyer_titles = self._select_buyer_titles_for_services(intel_rec.matched_services or [])
        limit = max(1, int(self.config.max_second_stage_contacts_per_company))

        rows: list[dict[str, Any]] = []
        if self._second_stage_fetcher is not None:
            rows = self._second_stage_fetcher(intel_rec, buyer_titles, limit)[:limit]
        elif self.config.live and self.config.confirm_credits:
            rows = self._default_live_second_stage_fetch(intel_rec, buyer_titles, limit, country_name=country_name)[:limit]
        else:
            return []

        self.ingest_discovery_rows(
            job,
            rows,
            arm_label=f"second_stage:{intel_rec.normalized_domain or intel_rec.company_id}",
            country_code=country_code,
            is_sample_data=intel_rec.is_sample_data,
        )

        searched_ids.add(intel_rec.company_id)
        cp["second_stage_searched_companies"] = sorted(searched_ids)
        job.checkpoint_state = cp
        job.save(update_fields=["checkpoint_state", "updated_at"])

        log_audit(job, "COMPANY", intel_rec.company_id, "SECOND_STAGE_DM_SEARCH", {
            "buyer_titles": buyer_titles,
            "rows_returned": len(rows),
        })
        return self.prioritize_decision_makers(intel_rec)

    # ------------------------------------------------------------------
    # Stage E: Concurrent, Rate-Limited BetterContact Enrichment
    # ------------------------------------------------------------------

    def _default_live_enrich(self, lead: Lead, company: Company) -> dict[str, Any]:
        """Enrich and verify a lead email via BetterContact (retries poll ONLY, never double-submits)."""
        from openoutfind.enrichment.bettercontact import (
            BetterContactQuery,
            _POLL_INTERVAL_S,
            _POLL_TIMEOUT_S,
            _session,
            _ENRICH_URL,
            _enrich_body,
            _request,
            _submit,
        )

        name_parts = (lead.full_name or "").strip().split(None, 1)
        first = lead.first_name or (name_parts[0] if name_parts else "")
        last = lead.last_name or (name_parts[1] if len(name_parts) > 1 else "")

        query = BetterContactQuery(
            first_name=first,
            last_name=last,
            company=company.name or "",
            company_domain=company.domain or "",
            linkedin_url=lead.profile_url or "",
        )
        api_key = require_bettercontact_api_key()
        with _session(api_key) as session:
            # Submit ONCE (no retry loop on submit to prevent double credit charges on ambiguous errors)
            request_id = _submit(session, _ENRICH_URL, _enrich_body(query))
            deadline = time.monotonic() + _POLL_TIMEOUT_S
            while True:
                body = retry_with_backoff(lambda: _request(session, "GET", f"{_ENRICH_URL}/{request_id}").json())
                if body.get("status") == "terminated":
                    rows = body.get("data") or []
                    if not rows:
                        return {"email": None, "status": "unavailable", "credits_spent": 1}
                    row = rows[0]
                    return {
                        "email": row.get("contact_email_address"),
                        "status": row.get("contact_email_address_status"),
                        "first_name": row.get("contact_first_name"),
                        "last_name": row.get("contact_last_name"),
                        "credits_spent": 1,
                    }
                if time.monotonic() >= deadline:
                    return {"email": None, "status": "unknown", "credits_spent": 1}
                time.sleep(_POLL_INTERVAL_S)

    def _run_enrichment_call_worker(
        self,
        lead: Lead,
        company: Company,
    ) -> dict[str, Any]:
        """Execute enrichment API call in worker thread with credit reservation (zero DB writes)."""
        close_old_connections()
        assert self._budget_manager is not None
        reserved = self._budget_manager.reserve(1)
        try:
            if self._enrichment_caller is not None:
                res = self._enrichment_caller(lead, company)
            else:
                res = self._default_live_enrich(lead, company)
            credits_spent = int(res.get("credits_spent", 1))
            self._budget_manager.commit(reserved=reserved, actual=credits_spent, persist=False)
            return {
                "email": (res.get("email") or "").strip() or None,
                "status": (res.get("status") or "").strip(),
                "first_name": res.get("first_name"),
                "last_name": res.get("last_name"),
                "credits_spent": credits_spent,
                "error": None,
            }
        except NonRetryableAPIError:
            self._budget_manager.release(reserved)
            raise
        except Exception as exc:
            self._budget_manager.commit(reserved=reserved, actual=reserved, persist=False)
            return {"email": None, "status": "unknown", "credits_spent": reserved, "error": str(exc)}

    @transaction.atomic
    def _persist_enrichment_result(
        self,
        job: PipelineJob,
        lead: Lead,
        intel_rec: CompanyIntelligenceRecord,
        role_relevance: str,
        matched_services: list[str],
        res: dict[str, Any],
    ) -> OutreachLeadRecord:
        """Persist enrichment result on the main thread."""
        email = res.get("email")
        raw_status = res.get("status") or ""
        credits_spent = int(res.get("credits_spent", 0))

        if email:
            lead.email = email
            if res.get("first_name") and not lead.first_name:
                lead.first_name = res["first_name"][:100]
            if res.get("last_name") and not lead.last_name:
                lead.last_name = res["last_name"][:100]
            lead.save(update_fields=["email", "first_name", "last_name", "update_date"])

        ver_status = map_provider_email_status(raw_status, lead.email)
        if ver_status == EmailVerificationStatus.VERIFIED.value and credits_spent > 0:
            job.emails_verified += 1
            job.save(update_fields=["emails_verified", "updated_at"])

        rec, _ = OutreachLeadRecord.objects.update_or_create(
            lead=lead,
            defaults={
                "company_intelligence": intel_rec,
                "job": job,
                "role_relevance": role_relevance,
                "matched_services": matched_services,
                "source_url": lead.profile_url or "",
                "email_verification_status": ver_status,
                "provider_email_status": raw_status,
                "credits_spent": credits_spent,
                "is_sample_data": intel_rec.is_sample_data,
            },
        )
        log_audit(job, "LEAD", lead.pk, "EMAIL_ENRICHED", {
            "verification_status": ver_status,
            "provider_status": raw_status,
            "credits_spent": credits_spent,
        })
        return rec

    @transaction.atomic
    def enrich_and_verify_lead(
        self,
        job: PipelineJob,
        lead: Lead,
        intel_rec: CompanyIntelligenceRecord,
        role_relevance: str,
        matched_services: list[str],
    ) -> OutreachLeadRecord:
        """Single-lead enrichment helper (reuses verified records, reserves credits, persists)."""
        existing_outreach = OutreachLeadRecord.objects.filter(lead=lead).first()
        if existing_outreach and (
            existing_outreach.acceptance_status == LeadAcceptanceStatus.ACCEPTED.value
            or existing_outreach.email_verification_status == EmailVerificationStatus.VERIFIED.value
        ):
            return existing_outreach

        if self._budget_manager is None:
            self._budget_manager = CreditBudgetManager(
                max_budget=job.max_credits_budget,
                initial_consumed=job.credits_consumed,
                job=job,
            )

        if lead.email:
            raw_status = existing_outreach.provider_email_status if existing_outreach else "unknown"
            res = {"email": lead.email, "status": raw_status, "credits_spent": 0}
        elif self._enrichment_caller is not None or (self.config.live and self.config.confirm_credits):
            res = self._run_enrichment_call_worker(lead, intel_rec.company)
            self._budget_manager.sync_to_job()
            if res.get("error"):
                raise RuntimeError(res["error"])
        else:
            res = {"email": None, "status": "dry_run_not_enriched", "credits_spent": 0}

        return self._persist_enrichment_result(job, lead, intel_rec, role_relevance, matched_services, res)

    def enrich_candidates_batch(
        self,
        job: PipelineJob,
        batch: list[tuple[Lead, CompanyIntelligenceRecord, str, list[str]]],
    ) -> list[OutreachLeadRecord]:
        """Concurrently enrich a batch of candidate leads while respecting budget & rate limits."""
        if not batch:
            return []
        if self._budget_manager is None:
            self._init_budget_manager(job)

        results: list[OutreachLeadRecord] = []
        to_enrich_live: list[tuple[Lead, CompanyIntelligenceRecord, str, list[str]]] = []

        for lead, intel_rec, rel_cat, svcs in batch:
            existing = OutreachLeadRecord.objects.filter(lead=lead).first()
            if existing and (
                existing.acceptance_status == LeadAcceptanceStatus.ACCEPTED.value
                or existing.email_verification_status == EmailVerificationStatus.VERIFIED.value
            ):
                results.append(existing)
                continue
            if lead.email:
                raw_status = existing.provider_email_status if existing else "unknown"
                rec = self._persist_enrichment_result(
                    job, lead, intel_rec, rel_cat, svcs,
                    {"email": lead.email, "status": raw_status, "credits_spent": 0},
                )
                results.append(rec)
                continue
            if self._enrichment_caller is not None or (self.config.live and self.config.confirm_credits):
                to_enrich_live.append((lead, intel_rec, rel_cat, svcs))
            else:
                rec = self._persist_enrichment_result(
                    job, lead, intel_rec, rel_cat, svcs,
                    {"email": None, "status": "dry_run_not_enriched", "credits_spent": 0},
                )
                results.append(rec)

        if to_enrich_live:
            max_workers = max(1, min(int(self.config.enrichment_concurrency), len(to_enrich_live)))
            if max_workers == 1:
                for lead, intel_rec, rel_cat, svcs in to_enrich_live:
                    res = self._run_enrichment_call_worker(lead, intel_rec.company)
                    self._budget_manager.sync_to_job()
                    results.append(self._persist_enrichment_result(job, lead, intel_rec, rel_cat, svcs, res))
            else:
                # Cap batch submission to remaining budget so we don't over-submit
                capped_batch = to_enrich_live[:max(1, self._budget_manager.remaining)]
                with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
                    fut_map = {
                        pool.submit(self._run_enrichment_call_worker, lead, intel_rec.company): (lead, intel_rec, rel_cat, svcs)
                        for lead, intel_rec, rel_cat, svcs in capped_batch
                    }
                    for fut in concurrent.futures.as_completed(fut_map):
                        lead, intel_rec, rel_cat, svcs = fut_map[fut]
                        res = fut.result()
                        self._budget_manager.sync_to_job()
                        results.append(self._persist_enrichment_result(job, lead, intel_rec, rel_cat, svcs, res))

        return results

    # ------------------------------------------------------------------
    # Stage F: Final Lead Acceptance Gate (8 Strict Criteria)
    # ------------------------------------------------------------------

    @transaction.atomic
    def evaluate_and_accept_lead(
        self,
        job: PipelineJob,
        outreach_rec: OutreachLeadRecord,
    ) -> OutreachLeadRecord:
        """Accept a lead as outreach-ready ONLY if all 8 non-negotiable criteria pass."""
        lead = outreach_rec.lead
        intel_rec = outreach_rec.company_intelligence

        if outreach_rec.acceptance_status == LeadAcceptanceStatus.ACCEPTED.value:
            return outreach_rec

        failures: list[str] = []

        if not intel_rec or intel_rec.qualification_status != CompanyQualificationStatus.QUALIFIED.value:
            failures.append("Company did not pass ICP qualification.")

        has_evidence = intel_rec and LeadEvidence.objects.filter(company=intel_rec.company).exists()
        if not intel_rec or not intel_rec.matched_services or not has_evidence:
            failures.append("Service fit lacks supporting company evidence.")

        if not lead.full_name or not lead.job_title or outreach_rec.role_relevance != "DIRECT_BUYER":
            failures.append("Decision-maker identity or direct buyer authority not established.")

        if not lead.email:
            failures.append("Contact email is unavailable.")

        if outreach_rec.email_verification_status != EmailVerificationStatus.VERIFIED.value:
            failures.append(f"Email verification failed/unverified ({outreach_rec.email_verification_status}).")

        first_ev = LeadEvidence.objects.filter(company=intel_rec.company).first() if intel_rec else None
        provenance_url = outreach_rec.source_url or (first_ev.source_url if first_ev else "")
        if not provenance_url:
            failures.append("Source provenance URL missing.")

        if lead.email:
            dup_exists = (
                OutreachLeadRecord.objects.filter(
                    lead__email__iexact=lead.email,
                    acceptance_status=LeadAcceptanceStatus.ACCEPTED.value,
                )
                .exclude(lead=lead)
                .exists()
            )
            if dup_exists:
                failures.append(f"Duplicate accepted contact email: {lead.email}")

        if failures:
            outreach_rec.acceptance_status = LeadAcceptanceStatus.REJECTED.value
            outreach_rec.rejection_reason = " | ".join(failures)
            outreach_rec.save(update_fields=["acceptance_status", "rejection_reason", "updated_at"])
            log_audit(job, "LEAD", lead.pk, "LEAD_REJECTED", {"reasons": failures})
            return outreach_rec

        rationale = (
            f"{lead.full_name} ({lead.job_title}) at {intel_rec.company.name or intel_rec.normalized_domain} "
            f"[{intel_rec.headcount_display}] aligned with {', '.join(outreach_rec.matched_services)} "
            f"backed by public evidence ({first_ev.source_url})."
        )
        outreach_rec.acceptance_status = LeadAcceptanceStatus.ACCEPTED.value
        outreach_rec.outreach_rationale = rationale
        outreach_rec.rejection_reason = ""
        outreach_rec.accepted_at = timezone.now()
        outreach_rec.save(update_fields=[
            "acceptance_status", "outreach_rationale", "rejection_reason", "accepted_at", "updated_at"
        ])

        job.leads_accepted += 1
        job.save(update_fields=["leads_accepted", "updated_at"])
        log_audit(job, "LEAD", lead.pk, "LEAD_ACCEPTED", {"rationale": rationale})
        return outreach_rec

    # ------------------------------------------------------------------
    # Full End-to-End Orchestrator / Daily Target Controller
    # ------------------------------------------------------------------

    def run(self) -> PipelineJob:
        """Execute the full orchestrated pipeline until daily target or budget/exhaustion."""
        self._assert_live_authorized()
        job = self.get_or_create_job()
        self._init_budget_manager(job)

        if self._target_reached(job):
            job.current_stage = PipelineStage.DONE.value
            job.status = PipelineJobStatus.STOPPED_TARGET_REACHED.value
            job.completed_at = timezone.now()
            job.save(update_fields=["current_stage", "status", "completed_at", "updated_at"])
            return job

        try:
            if self.config.mode == PipelineJobMode.DRY_RUN.value and not self.config.live and self._discovery_fetcher is None:
                with forbid_external_network():
                    return self._execute_loop(job)
            return self._execute_loop(job)
        except BudgetExhaustedError as exc:
            self._record_error(job, job.current_stage, str(exc))
            shortfall = max(0, job.target_accepted_leads - self._daily_progress_count(job))
            cp = dict(job.checkpoint_state or {})
            cp["shortfall"] = shortfall
            cp["daily_accepted_total"] = self._daily_progress_count(job)
            job.checkpoint_state = cp
            job.status = PipelineJobStatus.STOPPED_BUDGET.value
            job.completed_at = timezone.now()
            job.save(update_fields=["checkpoint_state", "status", "completed_at", "updated_at"])
            log_audit(job, "JOB", job.pk, "JOB_STOPPED_BUDGET", {"reason": str(exc), "shortfall": shortfall})
            return job
        except Exception as exc:
            self._record_error(job, job.current_stage, str(exc))
            job.status = PipelineJobStatus.FAILED.value
            job.save(update_fields=["status", "updated_at"])
            log_audit(job, "JOB", job.pk, "JOB_FAILED", {"error": str(exc)})
            raise

    @staticmethod
    def _interleave_arms_country_and_service(plan: MasterDiscoveryPlan) -> list[PlannedSearchArm]:
        """Order arms round-robin across countries while prioritizing uncovered services first."""
        country_queues = [list(c_plan.search_arms) for c_plan in plan.countries if c_plan.search_arms]
        ordered: list[PlannedSearchArm] = []
        service_counts: dict[str, int] = {}

        while any(country_queues):
            for q in country_queues:
                if not q:
                    continue
                # Pick the arm in this country whose service_key currently has the lowest coverage
                best_idx = min(range(len(q)), key=lambda i: (service_counts.get(q[i].service_key, 0), i))
                arm = q.pop(best_idx)
                ordered.append(arm)
                service_counts[arm.service_key] = service_counts.get(arm.service_key, 0) + 1
        return ordered

    def _execute_loop(self, job: PipelineJob) -> PipelineJob:
        plan = self.build_filtered_discovery_plan()
        all_arms = self._interleave_arms_country_and_service(plan)
        page_size = self._effective_page_size()
        max_pages = max(1, int(self.config.max_pages_per_arm))

        checkpoint = dict(job.checkpoint_state or {})
        completed_arms: set[str] = set(checkpoint.get("completed_arms") or [])
        arm_offsets: dict[str, int] = dict(checkpoint.get("arm_offsets") or {})
        arm_page_hashes: dict[str, list[str]] = dict(checkpoint.get("arm_page_hashes") or {})
        researched_ids: set[int] = set(checkpoint.get("researched_company_ids") or [])
        enriched_ids: set[int] = set(checkpoint.get("enriched_lead_ids") or [])
        pages_fetched = int(checkpoint.get("pages_fetched") or 0)

        companies_processed = 0

        while not self._target_reached(job):
            if job.max_companies is not None and companies_processed >= job.max_companies:
                break

            active_arms = [a for a in all_arms if a.arm_id not in completed_arms]
            if not active_arms:
                break

            made_progress = False
            for arm in active_arms:
                if self._target_reached(job):
                    break
                if job.max_companies is not None and companies_processed >= job.max_companies:
                    break

                offset = int(arm_offsets.get(arm.arm_id, 0))
                page_index = offset // page_size
                if page_index >= max_pages:
                    completed_arms.add(arm.arm_id)
                    continue

                made_progress = True
                job.current_stage = PipelineStage.DISCOVERY.value
                job.save(update_fields=["current_stage", "updated_at"])

                try:
                    page_res = self._fetch_discovery_page(arm, page_size, offset)
                    pages_fetched += 1
                except NonRetryableAPIError:
                    raise
                except Exception as exc:
                    self._record_error(job, PipelineStage.DISCOVERY.value, f"Arm {arm.arm_id} offset={offset}: {exc}")
                    completed_arms.add(arm.arm_id)
                    continue

                rows = page_res.rows
                if not rows:
                    completed_arms.add(arm.arm_id)
                    continue

                page_fp = _fingerprint_page_rows(rows)
                prev_fps = arm_page_hashes.get(arm.arm_id, [])
                if page_fp in prev_fps:
                    logger.warning("Repeated page detected for arm %s at offset %d; marking exhausted.", arm.arm_id, offset)
                    completed_arms.add(arm.arm_id)
                    continue

                prev_fps.append(page_fp)
                arm_page_hashes[arm.arm_id] = prev_fps

                intel_recs = self.ingest_discovery_rows(
                    job,
                    rows,
                    arm_label=f"{arm.arm_id} ({arm.country_code}:{arm.industry_tag})",
                    country_code=arm.country_code,
                    service_key=arm.service_key,
                    industry_tag=arm.industry_tag,
                )

                next_offset = offset + page_size
                arm_offsets[arm.arm_id] = next_offset
                if (
                    len(rows) < page_size
                    or (page_index + 1) >= max_pages
                    or (page_res.leads_found is not None and (page_res.leads_found == 0 or offset + len(rows) >= page_res.leads_found))
                ):
                    completed_arms.add(arm.arm_id)

                if self.config.discovery_only:
                    companies_processed += len(intel_recs)
                    cp_latest = dict(job.checkpoint_state or {})
                    cp_latest.update({
                        "completed_arms": sorted(completed_arms),
                        "arm_offsets": arm_offsets,
                        "arm_page_hashes": arm_page_hashes,
                        "pages_fetched": pages_fetched,
                    })
                    job.checkpoint_state = cp_latest
                    job.save(update_fields=["checkpoint_state", "updated_at"])
                    continue

                to_process = intel_recs
                if job.max_companies is not None:
                    remaining_cap = max(0, job.max_companies - companies_processed)
                    to_process = intel_recs[:remaining_cap]

                # Stage B & C: Research & Qualification
                unresearched = [r for r in to_process if r.company_id not in researched_ids]
                if unresearched:
                    job.current_stage = PipelineStage.COMPANY_RESEARCH.value
                    job.save(update_fields=["current_stage", "updated_at"])
                    self.research_companies_batch(job, unresearched)
                    for r in unresearched:
                        researched_ids.add(r.company_id)

                    job.current_stage = PipelineStage.QUALIFICATION.value
                    job.save(update_fields=["current_stage", "updated_at"])
                    for r in unresearched:
                        self.qualify_company(job, r)

                companies_processed += len(to_process)

                # Stage D: Collect prioritized decision-makers across qualified companies
                enrichment_batch: list[tuple[Lead, CompanyIntelligenceRecord, str, list[str]]] = []
                for intel_rec in to_process:
                    if intel_rec.qualification_status != CompanyQualificationStatus.QUALIFIED.value:
                        continue

                    already_accepted_for_company = OutreachLeadRecord.objects.filter(
                        company_intelligence=intel_rec,
                        acceptance_status=LeadAcceptanceStatus.ACCEPTED.value,
                    ).count()
                    if already_accepted_for_company >= self.config.max_accepted_per_company:
                        continue

                    job.current_stage = PipelineStage.DECISION_MAKER_DISCOVERY.value
                    job.save(update_fields=["current_stage", "updated_at"])
                    candidates = self.prioritize_decision_makers(intel_rec)
                    if not candidates:
                        candidates = self.second_stage_decision_maker_lookup(
                            job, intel_rec, arm.country_code, country_name=arm.country_name
                        )

                    slots = max(0, self.config.max_accepted_per_company - already_accepted_for_company)
                    for lead, rel_cat, svcs in candidates[:slots]:
                        if lead.pk not in enriched_ids:
                            enrichment_batch.append((lead, intel_rec, rel_cat, svcs))
                            enriched_ids.add(lead.pk)

                # Stage E & F: Concurrent Enrichment & Final Acceptance
                if enrichment_batch:
                    remaining_needed = max(0, job.target_accepted_leads - self._daily_progress_count(job))
                    if remaining_needed > 0:
                        job.current_stage = PipelineStage.ENRICHMENT.value
                        job.save(update_fields=["current_stage", "updated_at"])
                        outreach_recs = self.enrich_candidates_batch(job, enrichment_batch)

                        job.current_stage = PipelineStage.ACCEPTANCE.value
                        job.save(update_fields=["current_stage", "updated_at"])
                        for rec in outreach_recs:
                            if self._daily_progress_count(job) >= job.target_accepted_leads:
                                break
                            self.evaluate_and_accept_lead(job, rec)

                cp_latest = dict(job.checkpoint_state or {})
                cp_latest.update({
                    "completed_arms": sorted(completed_arms),
                    "arm_offsets": arm_offsets,
                    "arm_page_hashes": arm_page_hashes,
                    "researched_company_ids": sorted(researched_ids),
                    "enriched_lead_ids": sorted(enriched_ids),
                    "remaining_credits": self._budget_manager.remaining if self._budget_manager else 0,
                })
                job.checkpoint_state = cp_latest
                job.save(update_fields=["checkpoint_state", "updated_at"])

            if not made_progress:
                break

        daily_total = self._daily_progress_count(job)
        shortfall = (
            max(0, self.config.target_unique_companies - job.unique_companies)
            if self.config.discovery_only
            else max(0, job.target_accepted_leads - daily_total)
        )
        cp_final = dict(job.checkpoint_state or {})
        cp_final.update({
            "completed_arms": sorted(completed_arms),
            "arm_offsets": arm_offsets,
            "arm_page_hashes": arm_page_hashes,
            "researched_company_ids": sorted(researched_ids),
            "enriched_lead_ids": sorted(enriched_ids),
            "pages_fetched": pages_fetched,
            "remaining_credits": self._budget_manager.remaining if self._budget_manager else 0,
            "daily_accepted_total": daily_total,
            "shortfall": shortfall,
        })
        job.checkpoint_state = cp_final
        job.current_stage = PipelineStage.DONE.value
        job.completed_at = timezone.now()
        job.status = (
            PipelineJobStatus.STOPPED_TARGET_REACHED.value
            if self._target_reached(job)
            else PipelineJobStatus.COMPLETED.value
        )
        job.save(update_fields=["checkpoint_state", "current_stage", "status", "completed_at", "updated_at"])
        log_audit(job, "JOB", job.pk, "JOB_FINISHED", {
            "status": job.status,
            "leads_accepted": job.leads_accepted,
            "daily_accepted_total": daily_total,
            "shortfall": shortfall,
            "credits_consumed": job.credits_consumed,
            "remaining_credits": self._budget_manager.remaining if self._budget_manager else 0,
            "cost_per_accepted_lead": job.cost_per_accepted_lead,
        })
        return job
