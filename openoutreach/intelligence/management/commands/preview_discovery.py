# openoutreach/intelligence/management/commands/preview_discovery.py
"""Management command to preview generated discovery queries and multi-country plans safely."""
from __future__ import annotations

import json
from dataclasses import asdict

from django.core.management.base import BaseCommand

from openoutreach.intelligence.discovery_planner import (
    DEFAULT_TARGET_COUNTRIES,
    TargetCountry,
    build_master_discovery_plan,
)
from openoutreach.intelligence.discovery_preview import (
    REPRESENTATIVE_SCENARIOS,
    generate_discovery_preview,
    run_representative_previews,
)
from openoutreach.intelligence.services import TEC_THA_SERVICES


class Command(BaseCommand):
    help = "Dry-run preview of discovery queries, search arms, and multi-country plans without making API calls or spending credits."

    def add_arguments(self, parser):
        parser.add_argument(
            "--mode",
            type=str,
            choices=["plan", "scenarios"],
            default="plan",
            help="Operation mode: 'plan' for Phase 2 multi-country discovery plan (default), 'scenarios' for individual scenario previews.",
        )
        parser.add_argument(
            "--scenario",
            type=int,
            choices=[1, 2, 3, 4, 5],
            help="Run a specific scenario (1-5) in scenario mode.",
        )
        parser.add_argument(
            "--countries",
            type=str,
            default="",
            help="Comma-separated country codes for planning (e.g., 'in,us,gb,ca,au,sg,ae'). Omit to use all default 7 target countries.",
        )
        parser.add_argument(
            "--max-arms",
            type=int,
            default=12,
            help="Maximum search arms to generate per country (default: 12).",
        )
        parser.add_argument(
            "--json",
            action="store_true",
            help="Output raw JSON results for scripting/automation.",
        )

    def handle(self, *args, **options):
        mode = options.get("mode")
        scenario_idx = options.get("scenario")
        as_json = options.get("json")

        if scenario_idx is not None or mode == "scenarios":
            self._handle_scenarios(scenario_idx, as_json)
        else:
            self._handle_plan(options, as_json)

    def _handle_scenarios(self, scenario_idx: int | None, as_json: bool):
        if scenario_idx is not None:
            name, search, country = REPRESENTATIVE_SCENARIOS[scenario_idx - 1]
            results = [generate_discovery_preview(name, search, country, headcount=(15, 1000))]
        else:
            results = run_representative_previews()

        if as_json:
            out = [asdict(r) for r in results]
            self.stdout.write(json.dumps(out, indent=2))
            return

        self.stdout.write(self.style.MIGRATE_HEADING("\n=== OPENOUTFIND / BETTERCONTACT DISCOVERY PREVIEW (DRY-RUN) ==="))
        self.stdout.write(self.style.WARNING("Zero external API calls made. Zero credits spent. Database untouched.\n"))

        for r in results:
            self.stdout.write(self.style.SUCCESS(f"▶ {r.scenario_name}"))
            self.stdout.write(f"  Target Country : {r.target_country}")
            self.stdout.write(f"  Effective Place: {r.effective_place or '(none)'}")
            self.stdout.write(f"  Headcount Range: {r.headcount_range[0]} - {r.headcount_range[1]} employees")
            self.stdout.write(f"  Analyzed Words : {r.analyzed_title_words}")
            if r.dropped_title_stopwords:
                self.stdout.write(self.style.NOTICE(f"  Dropped Words  : {r.dropped_title_stopwords} (filtered as stopwords)"))
            self.stdout.write(f"  Company Tag    : {r.analyzed_tag_words or '(none)'}")
            self.stdout.write(f"  Provider Filter: {r.provider_readable_summary}")
            self.stdout.write(f"  Tec Tha Services: {', '.join(r.potential_tec_tha_services) or 'None'}")
            self.stdout.write(f"  Role Category  : {r.role_relevance_category} - {r.role_relevance_notes}")

            if r.provider_limitations_noted:
                self.stdout.write(self.style.WARNING("  Provider Limits / Cautions:"))
                for lim in r.provider_limitations_noted:
                    self.stdout.write(self.style.WARNING(f"    - {lim}"))

            self.stdout.write("\n  Exact HTTP Payload Sent to BetterContact:")
            payload_str = json.dumps(r.provider_request_payload, indent=4)
            for line in payload_str.splitlines():
                self.stdout.write(f"    {line}")
            self.stdout.write("-" * 80 + "\n")

    def _handle_plan(self, options: dict, as_json: bool):
        country_filter_str = options.get("countries", "").strip().lower()
        max_arms = options.get("max_arms", 12)

        if country_filter_str:
            codes = [c.strip() for c in country_filter_str.split(",") if c.strip()]
            countries = [c for c in DEFAULT_TARGET_COUNTRIES if c.code in codes]
            if not countries:
                self.stderr.write(self.style.ERROR(f"No matching target countries found for codes: {codes}"))
                return
        else:
            countries = list(DEFAULT_TARGET_COUNTRIES)

        master_plan = build_master_discovery_plan(
            countries=countries,
            max_arms_per_country=max_arms,
            headcount=(15, 1000),
        )

        if as_json:
            self.stdout.write(json.dumps(master_plan.to_dict(), indent=2))
            return

        self.stdout.write(self.style.MIGRATE_HEADING("\n=== TEC THA PHASE 2: MULTI-COUNTRY DISCOVERY PLAN (DRY-RUN) ==="))
        self.stdout.write(self.style.WARNING("Zero external API calls made. Zero credits spent. Database untouched.\n"))

        self.stdout.write(f"Target Countries Planned : {len(master_plan.countries)}")
        self.stdout.write(f"Total Search Arms        : {master_plan.total_search_arms}")
        self.stdout.write(f"Headcount Band           : {master_plan.headcount_range[0]}–{master_plan.headcount_range[1]} employees")
        self.stdout.write(f"Duplicates Prevented     : {master_plan.total_duplicates_prevented}")
        self.stdout.write(f"All 9 Services Covered   : {'YES (100%)' if master_plan.all_nine_services_covered else 'NO'}\n")

        self.stdout.write(self.style.HTTP_INFO("─── TEC THA 9-SERVICE COVERAGE MATRIX ───"))
        for s_key, count in sorted(master_plan.global_service_coverage.items()):
            s_name = TEC_THA_SERVICES.get(s_key).display_name if s_key in TEC_THA_SERVICES else s_key
            status = self.style.SUCCESS(f"{count} arm(s)") if count > 0 else self.style.ERROR("0 (MISSING)")
            self.stdout.write(f"  • {s_name:<32}: {status}")

        self.stdout.write("\n" + self.style.HTTP_INFO("─── COUNTRY SEARCH-ARM ALLOCATIONS ───"))
        for c in master_plan.countries:
            self.stdout.write(self.style.SUCCESS(f"\n▶ {c.country.name} (Code: {c.country.code}) — {c.arm_count} Search Arms (Duplicates Filtered: {c.duplicates_prevented})"))
            for idx, arm in enumerate(c.search_arms, 1):
                self.stdout.write(f"   [{idx:02d}] {arm.service_display_name:<30} | {arm.provider_summary}")
                self.stdout.write(f"        Title: '{arm.natural_title}' (Analyzed: {list(arm.analyzed_title_words)}) | Seniority: {arm.seniority} | Focus: {arm.target_notes}")
                self.stdout.write(f"        Tag Confidence: {arm.filter_confidence} | Supported Services: {', '.join(arm.supported_services)}")
        self.stdout.write("\n" + "=" * 80 + "\n")
