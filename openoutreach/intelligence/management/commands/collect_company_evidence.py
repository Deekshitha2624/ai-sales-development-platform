# openoutreach/intelligence/management/commands/collect_company_evidence.py
"""Management command to safely collect public evidence from a company's website for a single Lead."""
from __future__ import annotations

from django.core.management.base import BaseCommand
from openoutfind.crm.models import Lead
from openoutreach.intelligence.collector import CompanyEvidenceCollector


class Command(BaseCommand):
    help = "Safely collect public company evidence for a specified Lead ID without external APIs or credit usage."

    def add_arguments(self, parser):
        parser.add_argument(
            "--lead-id",
            type=int,
            required=True,
            help="Primary key of the CRM Lead to collect public company evidence for.",
        )
        parser.add_argument(
            "--timeout",
            type=float,
            default=8.0,
            help="HTTP connection timeout in seconds per page (default: 8.0s).",
        )

    def handle(self, *args, **options):
        lead_id = options["lead_id"]
        timeout = options["timeout"]

        self.stdout.write(self.style.NOTICE(f"\n=== Public Company Evidence Collection (Lead ID #{lead_id}) ==="))

        lead = Lead.objects.filter(pk=lead_id).select_related("company").first()
        if not lead:
            self.stderr.write(self.style.ERROR(f"Error: Lead with ID #{lead_id} does not exist in CRM."))
            return

        collector = CompanyEvidenceCollector(timeout=timeout)
        report = collector.collect_for_lead(lead_id=lead_id)

        # 1. Header Information
        self.stdout.write(f"Lead Name:        {report.lead_name} (ID: #{report.lead_id})")
        self.stdout.write(f"Company:          {report.company_name}")
        self.stdout.write(f"Official Domain:  {report.official_domain or 'None recorded'}\n")

        # 2. General Errors
        if report.errors:
            for err in report.errors:
                self.stderr.write(self.style.ERROR(f"Blocking Issue: {err}"))
            self.stdout.write(self.style.WARNING("\nCollection aborted due to blocking issues.\n"))
            return

        # 3. Pages Summary
        self.stdout.write(self.style.MIGRATE_HEADING("Crawling & Network Summary:"))
        self.stdout.write(f"  Pages Attempted:          {len(report.pages_attempted)}")
        self.stdout.write(f"  Pages Successfully Read:  {len(report.pages_accessed)}")
        self.stdout.write(f"  Evidence Records Saved:   {len(report.evidence_saved)}")
        self.stdout.write(f"  Duplicate Excerpts Skip:  {len(report.duplicate_skipped)}\n")

        # 4. Pages Accessed
        if report.pages_accessed:
            self.stdout.write(self.style.SUCCESS("Pages Accessed:"))
            for p in report.pages_accessed:
                self.stdout.write(f"  ✓ {p}")
            self.stdout.write("")

        # 5. Failed Pages / Excluded URLs
        if report.failed_urls:
            self.stdout.write(self.style.WARNING("Pages Failed / Excluded:"))
            for f in report.failed_urls:
                self.stdout.write(f"  ✗ {f['url']} — Reason: {f['reason']}")
            self.stdout.write("")

        # 6. Saved Evidence Records
        if report.evidence_saved:
            self.stdout.write(self.style.MIGRATE_LABEL(f"Newly Saved Public Evidence ({len(report.evidence_saved)} records):"))
            for idx, ev in enumerate(report.evidence_saved, start=1):
                self.stdout.write(f"  [{idx}] ID #{ev['id']} ({ev['category']})")
                self.stdout.write(f"      Source: {ev['source_url']}")
                self.stdout.write(f"      Title:  {ev['title']}")
                self.stdout.write(f"      Excerpt: \"{ev['excerpt']}\"\n")
        else:
            self.stdout.write(self.style.NOTICE("No usable factual evidence was saved (all pages either failed or excerpts were already stored).\n"))

        self.stdout.write(self.style.SUCCESS(f"=== Public Company Evidence Collection Complete (Lead #{lead_id}) ===\n"))
