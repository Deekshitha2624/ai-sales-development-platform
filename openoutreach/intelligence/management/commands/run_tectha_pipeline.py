# openoutreach/intelligence/management/commands/run_tectha_pipeline.py
"""Production CLI controller for Tec Tha's autonomous B2B lead generation pipeline."""
from __future__ import annotations

import json
from django.core.management.base import BaseCommand, CommandError

from openoutreach.intelligence.models import PipelineJobMode
from openoutreach.intelligence.production_pipeline import (
    DEFAULT_DAILY_CREDIT_BUDGET,
    PipelineRunConfig,
    ProductionLeadPipeline,
    get_daily_accepted_count,
)


class Command(BaseCommand):
    help = (
        "Run Tec Tha's integrated production B2B lead generation pipeline "
        "(defaults to DRY_RUN with zero API credits; live execution requires --live --confirm-credits)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--mode",
            choices=["dry_run", "pilot", "live"],
            default="dry_run",
            help="Execution mode (default: dry_run).",
        )
        parser.add_argument(
            "--live",
            action="store_true",
            help="Enable live external API & website requests.",
        )
        parser.add_argument(
            "--confirm-credits",
            action="store_true",
            help="Explicitly authorize spending BetterContact API credits during live/pilot runs.",
        )
        parser.add_argument(
            "--discovery-only",
            action="store_true",
            help="Run discovery & domain deduplication only (no enrichment, verification, or outreach).",
        )
        parser.add_argument(
            "--target-companies",
            type=int,
            default=100,
            help="Target unique companies when --discovery-only is set (default: 100).",
        )
        parser.add_argument(
            "--target",
            type=int,
            default=100,
            help="Target number of ACCEPTED outreach-ready leads per working day (default: 100).",
        )
        parser.add_argument(
            "--max-credits",
            type=int,
            default=DEFAULT_DAILY_CREDIT_BUDGET,
            help=f"Maximum BetterContact credits budget for this run (default: {DEFAULT_DAILY_CREDIT_BUDGET}).",
        )
        parser.add_argument(
            "--max-companies",
            type=int,
            default=None,
            help="Optional cap on companies processed (useful for controlled pilot batches).",
        )
        parser.add_argument(
            "--page-size",
            type=int,
            default=100,
            help="Discovery page size per search arm (1-200, default: 100).",
        )
        parser.add_argument(
            "--max-pages",
            type=int,
            default=5,
            help="Maximum pagination pages per search arm (default: 5).",
        )
        parser.add_argument(
            "--max-per-company",
            type=int,
            default=3,
            help="Maximum accepted decision-makers per company (default: 3).",
        )
        parser.add_argument(
            "--research-concurrency",
            type=int,
            default=4,
            help="Bounded concurrent workers for website research (default: 4).",
        )
        parser.add_argument(
            "--enrichment-concurrency",
            type=int,
            default=4,
            help="Bounded concurrent workers for email enrichment (default: 4).",
        )
        parser.add_argument(
            "--countries",
            nargs="*",
            default=[],
            help="Optional list of ISO-2 country codes (e.g. in us gb).",
        )
        parser.add_argument(
            "--services",
            nargs="*",
            default=[],
            help="Optional list of TecThaService keys (e.g. CUSTOM_SOFTWARE CLOUD_APPS).",
        )
        parser.add_argument(
            "--resume-job",
            type=str,
            default=None,
            help="Resume an interrupted PipelineJob by its job_id.",
        )
        parser.add_argument(
            "--resume-today",
            action="store_true",
            help="Carry forward today's checkpoints and count accepted leads across same-day runs.",
        )
        parser.add_argument(
            "--json",
            action="store_true",
            help="Emit structured JSON report.",
        )

    def handle(self, *args, **options):
        mode_map = {
            "dry_run": PipelineJobMode.DRY_RUN.value,
            "pilot": PipelineJobMode.PILOT.value,
            "live": PipelineJobMode.LIVE.value,
        }
        mode = mode_map[options["mode"]]
        live = options["live"]
        confirm_credits = options["confirm_credits"]

        if mode in (PipelineJobMode.PILOT.value, PipelineJobMode.LIVE.value) and live and not confirm_credits:
            raise CommandError(
                "Refusing to run live credit-consuming pipeline without explicit --confirm-credits flag."
            )

        cfg = PipelineRunConfig(
            target_accepted_leads=options["target"],
            target_unique_companies=options["target_companies"],
            discovery_only=options["discovery_only"],
            max_credits_budget=options["max_credits"],
            max_companies=options["max_companies"],
            discovery_limit_per_arm=options["page_size"],
            max_pages_per_arm=options["max_pages"],
            max_accepted_per_company=options["max_per_company"],
            research_concurrency=options["research_concurrency"],
            enrichment_concurrency=options["enrichment_concurrency"],
            countries=options["countries"],
            services=options["services"],
            mode=mode,
            live=live,
            confirm_credits=confirm_credits,
            resume_job_id=options["resume_job"],
            resume_today=options["resume_today"],
        )

        pipeline = ProductionLeadPipeline(config=cfg)
        job = pipeline.run()

        cp = job.checkpoint_state or {}
        daily_accepted = cp.get("daily_accepted_total", get_daily_accepted_count())
        shortfall = cp.get("shortfall", max(0, job.target_accepted_leads - daily_accepted))
        remaining_credits = cp.get("remaining_credits", max(0, job.max_credits_budget - job.credits_consumed))
        duplicates_skipped = int(cp.get("duplicates_skipped", 0))
        pages_fetched = int(cp.get("pages_fetched", 0))

        report = {
            "job_id": job.job_id,
            "mode": job.mode,
            "discovery_only": options["discovery_only"],
            "status": job.status,
            "current_stage": job.current_stage,
            "target_accepted_leads": job.target_accepted_leads,
            "target_unique_companies": options["target_companies"],
            "daily_accepted_total": daily_accepted,
            "shortfall": shortfall,
            "companies_discovered": job.companies_discovered,
            "unique_companies": job.unique_companies,
            "duplicates_skipped": duplicates_skipped,
            "pages_fetched": pages_fetched,
            "companies_researched": job.companies_researched,
            "companies_qualified": job.companies_qualified,
            "companies_rejected": job.companies_rejected,
            "companies_review": job.companies_review,
            "rejection_reasons": job.rejection_reasons,
            "decision_makers_found": job.decision_makers_found,
            "emails_verified": job.emails_verified,
            "leads_accepted_this_run": job.leads_accepted,
            "credits_consumed": job.credits_consumed,
            "remaining_credits": remaining_credits,
            "cost_per_accepted_lead": job.cost_per_accepted_lead,
            "country_yield": job.country_yield,
            "service_yield": job.service_yield,
            "errors_count": len(job.error_log or []),
        }

        if options["json"]:
            self.stdout.write(json.dumps(report, indent=2))
            return

        self.stdout.write(self.style.NOTICE("=" * 75))
        self.stdout.write(self.style.NOTICE(f"  TEC THA PRODUCTION PIPELINE REPORT — {job.job_id}"))
        self.stdout.write(self.style.NOTICE("=" * 75))
        self.stdout.write(f"  Mode / Status:          {job.mode} / {job.status}")
        if options["discovery_only"]:
            self.stdout.write(f"  Target Unique Companies:{job.unique_companies} / {options['target_companies']} (Shortfall: {shortfall})")
        else:
            self.stdout.write(f"  Daily Accepted Total:   {daily_accepted} / {job.target_accepted_leads} (Shortfall: {shortfall})")
            self.stdout.write(f"  Accepted This Run:      {job.leads_accepted}")
        self.stdout.write(f"  Companies Discovered:   {job.companies_discovered} (Unique: {job.unique_companies}, Duplicates: {duplicates_skipped})")
        self.stdout.write(f"  Pages Fetched:          {pages_fetched}")
        self.stdout.write(f"  API Errors:             {len(job.error_log or [])}")
        self.stdout.write(f"  Companies Researched:   {job.companies_researched}")
        self.stdout.write(f"  Qualified / Review / Rej: {job.companies_qualified} / {job.companies_review} / {job.companies_rejected}")
        self.stdout.write(f"  Decision-Makers Found:  {job.decision_makers_found}")
        self.stdout.write(f"  Emails Verified:        {job.emails_verified}")
        self.stdout.write(f"  Credits Consumed:       {job.credits_consumed} / {job.max_credits_budget} (Remaining: {remaining_credits})")
        self.stdout.write(f"  Cost / Accepted Lead:   {job.cost_per_accepted_lead} credits")
        self.stdout.write(f"  Country Yield:          {job.country_yield}")
        self.stdout.write(f"  Service Yield:          {job.service_yield}")
        self.stdout.write("=" * 75)
