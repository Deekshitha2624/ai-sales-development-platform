# openoutreach/intelligence/management/commands/demo_company_intelligence.py
"""Management command demonstrating the Company Research and Service-Fit Intelligence MVP."""
from __future__ import annotations

import json
from django.core.management.base import BaseCommand

from openoutfind.crm.models import Company
from openoutreach.intelligence.company_intelligence import (
    CompanyIntelligenceEngine,
    CompanyIntelligenceResult,
    CompanyProfileInput,
    get_offline_sample_companies,
)
from openoutreach.intelligence.discovery_preview import forbid_external_network
from openoutreach.intelligence.models import LeadEvidence


class Command(BaseCommand):
    help = (
        "Demonstrate Company Research & Service-Fit Intelligence MVP offline using clearly "
        "labelled sample companies (or read-only inspection of an existing CRM Company ID)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--company-id",
            type=int,
            default=None,
            help="Optional existing CRM Company ID to evaluate read-only from stored CRM & LeadEvidence records.",
        )
        parser.add_argument(
            "--json",
            action="store_true",
            help="Emit full structured JSON output instead of human-readable report.",
        )

    def handle(self, *args, **options):
        company_id = options["company_id"]
        as_json = options["json"]
        engine = CompanyIntelligenceEngine()

        with forbid_external_network():
            if company_id is not None:
                company = Company.objects.filter(pk=company_id).first()
                if not company:
                    self.stderr.write(self.style.ERROR(f"Company ID #{company_id} not found in CRM."))
                    return

                stored_ev = LeadEvidence.objects.filter(company=company).order_by("-collected_at")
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
                    for ev in stored_ev
                ]
                profile = CompanyProfileInput(
                    name=company.name or company.domain or company.key,
                    domain=company.domain or "",
                    employees_min=company.employees_min,
                    employees_max=company.employees_max,
                    is_offline_sample=False,
                    pages=pages,
                )
                results = [engine.evaluate_company(profile)]
                mode_label = f"CRM READ-ONLY INSPECTION (Company ID #{company_id}, Stored Evidence Only)"
            else:
                profiles = get_offline_sample_companies()
                results = [engine.evaluate_company(p) for p in profiles]
                mode_label = "OFFLINE DEMONSTRATION MODE (CLEARLY LABELLED SAMPLE DATA — ZERO API CREDITS OR CRM WRITES)"

        if as_json:
            payload = {
                "mode": mode_label,
                "companies_evaluated": len(results),
                "results": [r.to_dict() for r in results],
            }
            self.stdout.write(json.dumps(payload, indent=2))
            return

        self._render_report(results, mode_label)

    def _render_report(self, results: list[CompanyIntelligenceResult], mode_label: str) -> None:
        self.stdout.write(self.style.NOTICE("=" * 80))
        self.stdout.write(self.style.NOTICE("  TEC THA — COMPANY RESEARCH & SERVICE-FIT INTELLIGENCE MVP"))
        self.stdout.write(self.style.WARNING(f"  {mode_label}"))
        self.stdout.write(self.style.NOTICE("=" * 80 + "\n"))

        counts = {"QUALIFIED": 0, "REVIEW": 0, "REJECTED": 0}

        for idx, res in enumerate(results, start=1):
            counts[res.status] = counts.get(res.status, 0) + 1
            sample_tag = " [OFFLINE SAMPLE DATA]" if res.is_offline_sample else ""

            self.stdout.write(self.style.MIGRATE_HEADING(f"[{idx}] {res.company_name}{sample_tag}"))
            self.stdout.write(f"    Domain:         {res.domain or 'N/A'}")
            self.stdout.write(f"    Headcount:      {res.headcount_display}")
            self.stdout.write(f"    Industry:       {res.industry}")
            self.stdout.write(f"    Business Model: {res.business_model}")

            # Evidence Collected
            self.stdout.write(self.style.MIGRATE_LABEL(f"\n    Evidence Collected ({len(res.evidence_items)} item(s)):"))
            if res.evidence_items:
                for ev_i, ev in enumerate(res.evidence_items, start=1):
                    svc_tag = ev.relevant_service or "None"
                    self.stdout.write(
                        f"      ({ev_i}) [{ev.evidence_type}] | Service: {svc_tag} | "
                        f"Confidence: {ev.confidence} | Status: {ev.assessment_status}"
                    )
                    self.stdout.write(f"          Source: {ev.source_url} (Collected: {ev.collection_date})")
                    self.stdout.write(f"          Detail: \"{ev.description}\"")
            else:
                self.stdout.write("      (No public evidence items available)")

            # Signals & Assessments
            self.stdout.write(self.style.MIGRATE_LABEL("\n    Extracted Business Signals:"))
            if res.extracted_signals:
                for sig in res.extracted_signals:
                    self.stdout.write(f"      - {sig}")
            else:
                self.stdout.write("      - No actionable signals extracted.")

            self.stdout.write(self.style.MIGRATE_LABEL("\n    Service-Fit Reasoning (9 Authorized Services):"))
            matched_assessments = [sa for sa in res.service_assessments if sa.fit_level != "NO_EVIDENCE"]
            if matched_assessments:
                for sa in matched_assessments:
                    self.stdout.write(f"      * {sa.service_name} [{sa.fit_level}]: {sa.reasoning}")
            else:
                self.stdout.write("      * None of the 9 services have supporting evidence.")

            self.stdout.write(self.style.MIGRATE_LABEL("\n    ICP & Buying Intent Assessments:"))
            self.stdout.write(f"      ICP Fit:       {res.icp_fit_status} — {res.icp_fit_rationale}")
            self.stdout.write(f"      Buying Intent: {res.buying_intent_status} — {res.buying_intent_rationale}")

            # Qualification Decision
            if res.status == "QUALIFIED":
                status_styled = self.style.SUCCESS(res.status)
            elif res.status == "REVIEW":
                status_styled = self.style.WARNING(res.status)
            else:
                status_styled = self.style.ERROR(res.status)

            self.stdout.write(f"\n    QUALIFICATION DECISION: {status_styled}")
            self.stdout.write(f"    Rationale: {res.decision_rationale}")
            self.stdout.write("-" * 80 + "\n")

        # Final Company Intelligence Report Summary
        self.stdout.write(self.style.NOTICE("=== FINAL COMPANY INTELLIGENCE SUMMARY REPORT ==="))
        self.stdout.write(f"  Companies Researched: {len(results)}")
        self.stdout.write(f"  QUALIFIED:            {counts.get('QUALIFIED', 0)}")
        self.stdout.write(f"  REVIEW:               {counts.get('REVIEW', 0)}")
        self.stdout.write(f"  REJECTED:             {counts.get('REJECTED', 0)}")
        self.stdout.write("  Network/Credit Guard: External network blocked; 0 API credits spent; 0 CRM records modified.")
        self.stdout.write("=" * 80 + "\n")
