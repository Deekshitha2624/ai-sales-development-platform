# openoutreach/intelligence/management/commands/review_leads.py
"""Interactive CLI command for reviewing quarantined leads."""
from __future__ import annotations

import sys
from django.core.management.base import BaseCommand
from openoutreach.intelligence.models import ApprovalStatus, IntelligenceAssessment, OverallVerdict
from openoutreach.intelligence.quarantine import QuarantineGate


class Command(BaseCommand):
    help = "Interactively review and approve or reject quarantined leads."

    def add_arguments(self, parser):
        parser.add_argument("--list-only", action="store_true", help="List quarantined leads without prompting.")
        parser.add_argument("--approve-all-fit", action="store_true", help="Batch approve all assessments with overall_verdict=FIT.")
        parser.add_argument("--reviewer", type=str, default="cli_operator", help="Reviewer username or handle.")

    def handle(self, *args, **options):
        pending = QuarantineGate.get_pending_review_assessments()
        count = pending.count()
        self.stdout.write(self.style.NOTICE(f"\n=== Tec Tha Intelligence Review Queue ({count} pending) ==="))

        if count == 0:
            self.stdout.write(self.style.SUCCESS("Review queue is clean. Zero quarantined leads awaiting approval.\n"))
            return

        if options["approve_all_fit"]:
            fit_assessments = pending.filter(overall_verdict=OverallVerdict.FIT.value)
            approved = 0
            for a in fit_assessments:
                QuarantineGate.approve_lead_for_pipeline(a, reviewer_name=options["reviewer"], reviewer_notes="Batch approved FIT via CLI")
                approved += 1
            self.stdout.write(self.style.SUCCESS(f"Successfully batch approved {approved} FIT leads.\n"))
            return

        for idx, a in enumerate(pending, start=1):
            lead = a.lead
            company_name = getattr(lead.company, "name", "Unknown Company")
            self.stdout.write(f"\n[{idx}/{count}] Assessment #{a.pk} — Lead #{lead.pk}")
            self.stdout.write(f"  Name:     {lead.full_name or 'Unknown'} ({lead.job_title or 'Unknown Title'})")
            self.stdout.write(f"  Company:  {company_name}")
            self.stdout.write(f"  Verdict:  {a.overall_verdict} (Approval: {a.human_approval_status})")
            self.stdout.write(f"  ICP Fit:  {a.icp_fit_status} — {a.icp_fit_rationale}")
            self.stdout.write(f"  Intent:   {a.buying_intent_status} — {a.buying_intent_rationale}")
            self.stdout.write(f"  Services: {', '.join(a.matched_services) or 'None'}")

            evidences = a.evidence_items.all()
            if evidences:
                self.stdout.write("  Evidence Records:")
                for ev in evidences:
                    self.stdout.write(f"    - [{ev.source_type}] {ev.source_url}: {ev.excerpt[:80]}...")
            else:
                self.stdout.write("  Evidence: None gathered.")

            if options["list_only"]:
                continue

            # Interactive decision prompt
            while True:
                choice = input("\nAction [a=Approve / r=Reject / s=Skip / q=Quit]: ").strip().lower()
                if choice == "a":
                    notes = input("Approval notes (optional): ").strip()
                    QuarantineGate.approve_lead_for_pipeline(a, reviewer_name=options["reviewer"], reviewer_notes=notes)
                    self.stdout.write(self.style.SUCCESS(f"  -> Approved Lead #{lead.pk}."))
                    break
                elif choice == "r":
                    notes = input("Rejection reason: ").strip()
                    QuarantineGate.reject_lead_from_pipeline(a, reviewer_name=options["reviewer"], reviewer_notes=notes)
                    self.stdout.write(self.style.WARNING(f"  -> Rejected Lead #{lead.pk}."))
                    break
                elif choice == "s":
                    self.stdout.write("  -> Skipped.")
                    break
                elif choice == "q":
                    self.stdout.write("Exiting review queue.\n")
                    return
                else:
                    self.stdout.write("Invalid choice. Enter 'a', 'r', 's', or 'q'.")
