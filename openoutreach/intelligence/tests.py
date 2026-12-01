# openoutreach/intelligence/tests.py
"""Comprehensive Test Suite for Tec Tha Lead Intelligence System.

Covers all 13 required test cases:
1. Evidence creation and duplicate prevention (content_hash deduplication).
2. Evidence genuine immutability (cannot modify existing records).
3. Assessment history preservation (multiple assessments per lead).
4. Multiple service matches (e.g. Custom Software, SaaS, Cloud Apps).
5. UNKNOWN versus NO_INTENT_DETECTED distinction.
6. FIT without confirmed buying intent (ICP + Service Match is sufficient).
7. REVIEW when evidence or firmographic context is insufficient.
8. NO_FIT with clear, explainable rejection reason (e.g. HR / Legal role).
9. REVIEW leads blocked from enrichment and outreach.
10. Rejected leads blocked from outreach.
11. Human approval and rejection lifecycle.
12. Existing CRM records preserved completely.
13. Existing CLI functionality / export compatibility preserved.
"""
from __future__ import annotations

import json
from datetime import date
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.test import TestCase

from openoutfind.core.export import lead_records
from openoutfind.crm.models import Company, Deal, DealState, Lead, Outcome
from openoutreach.intelligence.evidence import record_evidence
from openoutreach.intelligence.evaluator import (
    evaluate_lead_locally_or_ai,
    record_intelligence_assessment,
)
from openoutreach.intelligence.models import (
    ApprovalStatus,
    BuyingIntentStatus,
    EvidenceCategory,
    EvidenceQuality,
    ICPFitStatus,
    IntelligenceAssessment,
    LeadEvidence,
    OverallVerdict,
    SourceType,
    TecThaService,
)
from openoutreach.intelligence.quarantine import QuarantineGate, QUARANTINE_TAG_PREFIX


class LeadIntelligenceComprehensiveTests(TestCase):
    def setUp(self):
        """Set up isolated test fixtures."""
        self.company = Company.objects.create(
            name="CloudScale Systems",
            key="cloudscalesystems.com",
            employees_min=50,
            employees_max=150,
        )
        self.lead = Lead.objects.create(
            profile_url="https://linkedin.com/in/test-cto-prospect",
            full_name="Sarah Jenkins",
            job_title="Chief Technology Officer",
            company=self.company,
            profile_text="CTO at CloudScale Systems, a 120-employee B2B SaaS platform.",
        )

    # 1. Evidence creation and duplicate prevention
    def test_01_evidence_creation_and_deduplication(self):
        ev1, created1 = record_evidence(
            lead=self.lead,
            company=self.company,
            source_url="https://cloudscalesystems.com/about",
            source_type=SourceType.ABOUT_PAGE,
            title="About CloudScale",
            excerpt="CloudScale Systems provides high-availability cloud database infrastructure for B2B enterprises.",
            evidence_quality=EvidenceQuality.HIGH,
        )
        self.assertTrue(created1)
        self.assertIsNotNone(ev1.content_hash)

        # Attempt to insert identical evidence again
        ev2, created2 = record_evidence(
            lead=self.lead,
            company=self.company,
            source_url="https://cloudscalesystems.com/about",
            source_type=SourceType.ABOUT_PAGE,
            title="Duplicate Excerpt",
            excerpt="CloudScale Systems provides high-availability cloud database infrastructure for B2B enterprises.",
        )
        self.assertFalse(created2)
        self.assertEqual(ev1.pk, ev2.pk)
        self.assertEqual(LeadEvidence.objects.count(), 1)

    # 2. Evidence genuine immutability & bulk_create validation
    def test_02_evidence_immutability(self):
        evidence, _ = record_evidence(
            lead=self.lead,
            company=self.company,
            source_url="https://cloudscalesystems.com/press/series-a",
            source_type=SourceType.PRESS_RELEASE,
            title="Series A Announcement",
            excerpt="CloudScale Systems announces $12M Series A funding to expand platform features.",
        )
        # Attempt to modify the stored evidence instance via .save()
        evidence.excerpt = "Silently altered excerpt text"
        with self.assertRaises(ValidationError) as ctx:
            evidence.save()
        self.assertIn("immutable and cannot be updated", str(ctx.exception))

        # Attempt to modify via QuerySet.update()
        with self.assertRaises(ValidationError) as ctx_qs:
            LeadEvidence.objects.filter(pk=evidence.pk).update(excerpt="Attempted bulk update")
        self.assertIn("QuerySet.update()", str(ctx_qs.exception))

        # Re-fetch from DB to verify it was NOT modified
        fresh = LeadEvidence.objects.get(pk=evidence.pk)
        self.assertIn("Series A funding to expand", fresh.excerpt)

        # Test bulk_create: ensure automatic hash generation on unhashed objects
        raw_evidence = LeadEvidence(
            lead=self.lead,
            company=self.company,
            source_url="https://cloudscalesystems.com/press/series-b",
            source_type=SourceType.PRESS_RELEASE,
            title="Series B",
            excerpt="CloudScale Systems raises Series B.",
        )
        self.assertEqual(raw_evidence.content_hash, "")
        created_list = LeadEvidence.objects.bulk_create([raw_evidence])
        self.assertEqual(len(created_list), 1)
        self.assertTrue(len(created_list[0].content_hash) == 64)

    # 3. Assessment history preservation
    def test_03_assessment_history_preservation(self):
        res1 = {
            "icp_fit_status": ICPFitStatus.STRONG_FIT.value,
            "icp_fit_rationale": "Matches mid-market B2B software ICP.",
            "buying_intent_status": BuyingIntentStatus.NO_INTENT_DETECTED.value,
            "buying_intent_rationale": "No public signals found.",
            "matched_services": [TecThaService.CUSTOM_SOFTWARE.value],
            "overall_verdict": OverallVerdict.FIT.value,
        }
        record_intelligence_assessment(self.lead, res1)

        res2 = {
            "icp_fit_status": ICPFitStatus.STRONG_FIT.value,
            "icp_fit_rationale": "Matches mid-market B2B software ICP.",
            "buying_intent_status": BuyingIntentStatus.STRONG_SIGNAL.value,
            "buying_intent_rationale": "Confirmed migration notice found.",
            "matched_services": [TecThaService.CUSTOM_SOFTWARE.value, TecThaService.CLOUD_APPS.value],
            "overall_verdict": OverallVerdict.FIT.value,
        }
        record_intelligence_assessment(self.lead, res2)

        assessments = self.lead.assessments.all()
        self.assertEqual(assessments.count(), 2)
        latest = self.lead.assessments.first()
        self.assertEqual(latest.buying_intent_status, BuyingIntentStatus.STRONG_SIGNAL.value)

    # 4. Multiple service matches & distinction of evidence-backed needs
    def test_04_multiple_service_matches(self):
        # Case A: CTO with verified evidence of multi-tenant SaaS and Cloud infrastructure
        res_with_evidence = evaluate_lead_locally_or_ai(
            lead_data={
                "job_title": "CTO & VP Engineering",
                "company_name": "CloudScale Systems",
                "company_size": "120",
                "profile_text": "Oversees backend SaaS infrastructure and cloud architecture.",
            },
            evidence_records=[
                {"source_url": "https://cloudscale.com", "excerpt": "Scaling our multi-tenant SaaS architecture on AWS cloud."}
            ],
        )
        matched = res_with_evidence["matched_services"]
        self.assertIn(TecThaService.SAAS_DEVELOPMENT.value, matched)
        self.assertIn(TecThaService.CLOUD_APPS.value, matched)
        self.assertNotIn(TecThaService.SEO.value, matched)

        # Case B: CTO with ZERO public evidence of needs
        # Must NOT claim verified service requirements merely based on the title
        res_no_evidence = evaluate_lead_locally_or_ai(
            lead_data={
                "job_title": "CTO",
                "company_name": "CloudScale Systems",
                "company_size": "120",
            },
            evidence_records=[],
        )
        # matched_services must be empty because no company requirement is verified
        self.assertEqual(res_no_evidence["matched_services"], [])
        self.assertEqual(res_no_evidence["overall_verdict"], OverallVerdict.FIT.value)
        self.assertIn("no specific company service requirement is verified", res_no_evidence["icp_fit_rationale"])

    # 5. UNKNOWN versus NO_INTENT_DETECTED
    def test_05_unknown_vs_no_intent_detected(self):
        res_checked = evaluate_lead_locally_or_ai(
            lead_data={"job_title": "CTO", "company_name": "CloudScale", "company_size": "100"},
            evidence_records=[{"source_url": "https://example.com", "excerpt": "We are a SaaS company established in 2020."}],
        )
        self.assertEqual(res_checked["buying_intent_status"], BuyingIntentStatus.NO_INTENT_DETECTED.value)

        res_unknown = evaluate_lead_locally_or_ai(
            lead_data={"job_title": "CTO", "company_name": "CloudScale", "company_size": ""},
            evidence_records=[],
        )
        self.assertEqual(res_unknown["buying_intent_status"], BuyingIntentStatus.UNKNOWN.value)

    # 6. FIT without confirmed buying intent
    def test_06_fit_without_confirmed_intent(self):
        res = evaluate_lead_locally_or_ai(
            lead_data={"job_title": "Chief Technology Officer", "company_name": "CloudScale", "company_size": "120"},
            evidence_records=[{"source_url": "https://cloudscale.com", "excerpt": "Providing cloud telemetry."}],
        )
        self.assertEqual(res["overall_verdict"], OverallVerdict.FIT.value)
        self.assertFalse(res["confirmed_requirement"])
        self.assertEqual(res["buying_intent_status"], BuyingIntentStatus.NO_INTENT_DETECTED.value)

    # 7. REVIEW when evidence is insufficient
    def test_07_review_when_evidence_is_insufficient(self):
        res = evaluate_lead_locally_or_ai(
            lead_data={"job_title": "Chief Information Officer", "company_name": "Mystery Corp", "company_size": ""},
            evidence_records=[],
        )
        self.assertEqual(res["overall_verdict"], OverallVerdict.REVIEW.value)
        self.assertEqual(res["icp_fit_status"], ICPFitStatus.UNKNOWN.value)

    # 8. Non-technical role handling (distinguishing role relevance from automatic rejection)
    def test_08_no_fit_with_clear_reason(self):
        # Case A: HR role without business consulting evidence -> NO_FIT with clear rationale
        res_hr = evaluate_lead_locally_or_ai(
            lead_data={"job_title": "HR Director & People Operations", "company_name": "Logistics Pro", "company_size": "200"},
            evidence_records=[],
        )
        self.assertEqual(res_hr["overall_verdict"], OverallVerdict.NO_FIT.value)
        self.assertIn("non-technical role", res_hr["icp_fit_rationale"])

        # Case B: HR role WITH company evidence of operational/business consulting -> REVIEW (not automatically rejected)
        res_hr_biz = evaluate_lead_locally_or_ai(
            lead_data={"job_title": "HR Director", "company_name": "Logistics Pro", "company_size": "200"},
            evidence_records=[{"source_url": "https://example.com/news", "excerpt": "Engaging external consulting for organizational transformation."}],
        )
        self.assertEqual(res_hr_biz["overall_verdict"], OverallVerdict.REVIEW.value)
        self.assertIn(TecThaService.BUSINESS_CONSULTING.value, res_hr_biz["matched_services"])

    # 9. REVIEW leads blocked from enrichment and outreach (REVERSIBLE QUARANTINE with original state preservation)
    def test_09_review_leads_blocked_from_enrichment_and_outreach(self):
        # Create an existing Deal in READY_TO_FIND_EMAIL state (e.g. earlier rank-gated deal)
        pre_deal = Deal.objects.create(
            lead=self.lead,
            state=DealState.READY_TO_FIND_EMAIL,
            outcome="",
            reason="High GP ranking deal waiting for lookup",
        )
        self.assertTrue(Deal.objects.filter(lead=self.lead, state=DealState.READY_TO_FIND_EMAIL).exists())

        # Receive a new assessment with REVIEW
        eval_res = {
            "icp_fit_status": ICPFitStatus.UNKNOWN.value,
            "icp_fit_rationale": "Missing headcount verification.",
            "buying_intent_status": BuyingIntentStatus.UNKNOWN.value,
            "overall_verdict": OverallVerdict.REVIEW.value,
        }
        assessment = record_intelligence_assessment(self.lead, eval_res)
        
        # Verify Quarantine Gate recognizes it as quarantined
        self.assertTrue(QuarantineGate.is_lead_quarantined(self.lead))

        # Check existing Deal: parked at FAILED with preserved snapshot
        pre_deal.refresh_from_db()
        self.assertEqual(pre_deal.state, DealState.FAILED)
        self.assertIn("[INTELLIGENCE_QUARANTINE:state=Ready to Find Email", pre_deal.reason)

        # Check export: lead_records() must NOT contain this lead
        exported_deals = list(lead_records())
        exported_lead_ids = [d["lead_id"] for d in exported_deals]
        self.assertNotIn(self.lead.pk, exported_lead_ids)

        # Check ready pool: no QUALIFIED deals for this lead
        self.assertFalse(Deal.objects.filter(lead=self.lead, state=DealState.QUALIFIED).exists())

        # Repeated quarantine: ensure idempotency without destroying original state
        QuarantineGate.quarantine_lead_and_deals(assessment, reason="Second quarantine pass")
        pre_deal.refresh_from_db()
        self.assertEqual(pre_deal.reason.count(QUARANTINE_TAG_PREFIX), 1)

        # APPROVE: Verify that original state (READY_TO_FIND_EMAIL) is accurately restored!
        restored_deal = QuarantineGate.approve_lead_for_pipeline(
            assessment=assessment,
            reviewer_name="senior_auditor",
            reviewer_notes="Verified headcount via corporate report",
        )
        self.assertEqual(restored_deal.state, DealState.READY_TO_FIND_EMAIL)
        self.assertEqual(restored_deal.outcome, "")
        self.assertIn("High GP ranking deal waiting for lookup", restored_deal.reason)

    # 10. Rejected leads blocked from outreach
    def test_10_rejected_leads_blocked_from_outreach(self):
        eval_res = {
            "icp_fit_status": ICPFitStatus.NON_FIT.value,
            "icp_fit_rationale": "Out of ICP scope.",
            "overall_verdict": OverallVerdict.NO_FIT.value,
        }
        assessment = record_intelligence_assessment(self.lead, eval_res)
        QuarantineGate.reject_lead_from_pipeline(assessment, reviewer_name="reviewer_bob", reviewer_notes="Not target size")

        # Must have a FAILED deal with WRONG_FIT
        deal = Deal.objects.get(lead=self.lead)
        self.assertEqual(deal.state, DealState.FAILED)
        self.assertEqual(deal.outcome, Outcome.WRONG_FIT)

        # Exporter must NEVER export FAILED deals
        exported_deals = list(lead_records())
        exported_lead_ids = [d["lead_id"] for d in exported_deals]
        self.assertNotIn(self.lead.pk, exported_lead_ids)

    # 11. Human approval and rejection lifecycle (including OpenOutsend deal stop & reactivate)
    def test_11_human_approval_lifecycle(self):
        from openoutsend.leads.models import Deal as SendDeal, Lead as SendLead
        
        # Enrol an OpenOutsend deal
        s_lead = SendLead.objects.create(lead_id=str(self.lead.pk))
        s_deal = SendDeal.objects.create(lead=s_lead, sequence="cold", stop=False)
        self.assertFalse(s_deal.stop)

        eval_res = {
            "icp_fit_status": ICPFitStatus.STRONG_FIT.value,
            "icp_fit_rationale": "Verified CTO.",
            "matched_services": [TecThaService.SAAS_DEVELOPMENT.value],
            "overall_verdict": OverallVerdict.REVIEW.value,
        }
        assessment = record_intelligence_assessment(self.lead, eval_res)
        self.assertEqual(assessment.human_approval_status, ApprovalStatus.PENDING_REVIEW.value)

        # Verify OpenOutsend deal was reversibly stopped
        s_deal.refresh_from_db()
        self.assertTrue(s_deal.stop)
        self.assertIn("quarantine_snapshot", s_deal.fields)

        # Human operator reviews and approves
        deal = QuarantineGate.approve_lead_for_pipeline(
            assessment=assessment,
            reviewer_name="senior_operator",
            reviewer_notes="Confirmed B2B SaaS model and engineering budget.",
        )
        assessment.refresh_from_db()
        self.assertEqual(assessment.human_approval_status, ApprovalStatus.APPROVED.value)
        self.assertEqual(assessment.reviewer, "senior_operator")
        self.assertEqual(deal.state, DealState.QUALIFIED)
        self.assertIn("Intelligence Approved", deal.reason)

        # Verify OpenOutsend deal was reactivated (stop restored to False)
        s_deal.refresh_from_db()
        self.assertFalse(s_deal.stop)
        self.assertNotIn("quarantine_snapshot", s_deal.fields)

        # Clean up OpenOutsend test records
        s_deal.delete()
        s_lead.delete()

    # 12. Existing CRM records preserved completely
    def test_12_existing_crm_records_preserved(self):
        orig_full_name = self.lead.full_name
        orig_job_title = self.lead.job_title
        orig_company_name = self.lead.company.name

        # Run evaluation and assessment
        eval_res = {
            "icp_fit_status": ICPFitStatus.STRONG_FIT.value,
            "icp_fit_rationale": "CTO match",
            "matched_services": [TecThaService.CUSTOM_SOFTWARE.value],
            "overall_verdict": OverallVerdict.FIT.value,
        }
        record_intelligence_assessment(self.lead, eval_res)

        self.lead.refresh_from_db()
        self.assertEqual(self.lead.full_name, orig_full_name)
        self.assertEqual(self.lead.job_title, orig_job_title)
        self.assertEqual(self.lead.company.name, orig_company_name)

    # 13. Existing CLI functionality / export compatibility
    def test_13_cli_export_compatibility(self):
        # A properly approved lead with a QUALIFIED deal must be exported seamlessly
        eval_res = {
            "icp_fit_status": ICPFitStatus.STRONG_FIT.value,
            "icp_fit_rationale": "Target CTO",
            "matched_services": [TecThaService.CUSTOM_SOFTWARE.value],
            "overall_verdict": OverallVerdict.FIT.value,
        }
        assessment = record_intelligence_assessment(self.lead, eval_res)
        QuarantineGate.approve_lead_for_pipeline(assessment, reviewer_name="operator")

        records = list(lead_records())
        exported_ids = [r["lead_id"] for r in records]
        self.assertIn(self.lead.pk, exported_ids)


class CompanyEvidenceCollectorTests(TestCase):
    """Test suite for Phase 1 Public Company Evidence Collection."""

    def setUp(self):
        self.company = Company.objects.create(
            name="Accela",
            key="accela.com",
            domain="accela.com",
            employees_min=201,
            employees_max=500,
        )
        self.lead = Lead.objects.create(
            profile_url="https://linkedin.com/in/dave-rusconi-accela",
            full_name="Dave Rusconi",
            job_title="Senior vice president, cloud engineering & operations",
            company=self.company,
            profile_text="Cloud engineering leader at Accela.",
        )
        self.deal = Deal.objects.create(
            lead=self.lead,
            state=DealState.QUALIFIED,
            reason="Pre-existing CRM deal",
        )

    def test_collector_successful_extraction(self):
        """Test successful page fetching, text extraction, and LeadEvidence record creation."""
        import httpx
        from openoutreach.intelligence.collector import CompanyEvidenceCollector

        def handler(request: httpx.Request):
            url_str = str(request.url)
            if url_str.endswith("/robots.txt"):
                return httpx.Response(200, text="User-agent: *\nAllow: /")
            elif "about" in url_str:
                html = """
                <html>
                    <head><title>About Accela | Cloud Government Solutions</title></head>
                    <body>
                        <header><nav><a href="/">Home</a></nav></header>
                        <h1>About Accela</h1>
                        <p>Accela provides market-leading cloud solutions for government agencies, accelerating digital transformation and civic engagement across municipalities worldwide.</p>
                        <p>Our SaaS platform powers cloud-native workflows for permitting, licensing, and code enforcement with enterprise security and microservices architecture.</p>
                        <footer><p>Copyright 2026 Accela, Inc. All rights reserved.</p></footer>
                    </body>
                </html>
                """
                return httpx.Response(200, text=html, headers={"Content-Type": "text/html"})
            else:
                html = """
                <html>
                    <head><title>Accela - Government Software Platform</title></head>
                    <body>
                        <h1>Powering Smart Cities</h1>
                        <p>Accela develops mission-critical cloud applications and automated workflows for state and local government agencies.</p>
                    </body>
                </html>
                """
                return httpx.Response(200, text=html, headers={"Content-Type": "text/html"})

        mock_client = httpx.Client(transport=httpx.MockTransport(handler))
        collector = CompanyEvidenceCollector(client=mock_client)
        report = collector.collect_for_lead(self.lead.pk)

        self.assertEqual(report.lead_id, self.lead.pk)
        self.assertEqual(report.official_domain, "accela.com")
        self.assertTrue(len(report.pages_accessed) > 0)
        self.assertTrue(len(report.evidence_saved) > 0)

        # Verify evidence records in DB
        evidences = LeadEvidence.objects.filter(lead=self.lead)
        self.assertTrue(evidences.exists())
        for ev in evidences:
            self.assertEqual(ev.company, self.company)
            self.assertTrue(len(ev.content_hash) == 64)

        # Verify CRM Deal remains unchanged!
        self.deal.refresh_from_db()
        self.assertEqual(self.deal.state, DealState.QUALIFIED)
        self.assertEqual(self.deal.reason, "Pre-existing CRM deal")

    def test_collector_inaccessible_website(self):
        """Test handling when company website returns connection errors or 500s."""
        import httpx
        from openoutreach.intelligence.collector import CompanyEvidenceCollector

        def handler(request: httpx.Request):
            return httpx.Response(503, text="Service Unavailable")

        mock_client = httpx.Client(transport=httpx.MockTransport(handler))
        collector = CompanyEvidenceCollector(client=mock_client)
        report = collector.collect_for_lead(self.lead.pk)

        self.assertEqual(len(report.pages_accessed), 0)
        self.assertEqual(len(report.evidence_saved), 0)
        self.assertTrue(len(report.failed_urls) > 0)
        self.assertIn("HTTP 503", report.failed_urls[0]["reason"])

    def test_collector_duplicate_evidence_handling(self):
        """Test that running collection repeatedly skips already saved evidence."""
        import httpx
        from openoutreach.intelligence.collector import CompanyEvidenceCollector

        def handler(request: httpx.Request):
            if str(request.url).endswith("/robots.txt"):
                return httpx.Response(200, text="User-agent: *\nAllow: /")
            html = "<html><body><p>Accela builds public sector cloud software and civic services.</p></body></html>"
            return httpx.Response(200, text=html, headers={"Content-Type": "text/html"})

        mock_client = httpx.Client(transport=httpx.MockTransport(handler))
        collector = CompanyEvidenceCollector(client=mock_client)

        # Pass 1: saves evidence
        report1 = collector.collect_for_lead(self.lead.pk)
        saved_count = len(report1.evidence_saved)
        self.assertTrue(saved_count > 0)

        # Pass 2: identical content is recognized as duplicate
        report2 = collector.collect_for_lead(self.lead.pk)
        self.assertEqual(len(report2.evidence_saved), 0)
        self.assertTrue(len(report2.duplicate_skipped) > 0)

    def test_collector_missing_company_domain(self):
        """Test that a company without a domain reports a clean blocking error without crashing."""
        company_no_domain = Company.objects.create(name="Ghost Corp", key="")
        lead_no_domain = Lead.objects.create(
            full_name="No Domain Lead",
            company=company_no_domain,
        )

        from openoutreach.intelligence.collector import CompanyEvidenceCollector
        collector = CompanyEvidenceCollector()
        report = collector.collect_for_lead(lead_no_domain.pk)

        self.assertEqual(report.official_domain, "")
        self.assertTrue(len(report.errors) > 0)
        self.assertIn("no official domain", report.errors[0])

    def test_collector_ssrf_and_unsafe_redirects(self):
        """Test that SSRF attempts (localhost, internal IP) and off-domain redirects are blocked."""
        import httpx
        from openoutreach.intelligence.collector import CompanyEvidenceCollector, is_safe_ip

        # 1. Direct SSRF IP checks
        safe_local, reason_local = is_safe_ip("127.0.0.1")
        self.assertFalse(safe_local)
        self.assertIn("private/restricted", reason_local)

        safe_meta, reason_meta = is_safe_ip("169.254.169.254")
        self.assertFalse(safe_meta)
        self.assertIn("private/restricted", reason_meta)

        # 2. Test off-domain redirect blocking
        def redirect_handler(request: httpx.Request):
            if str(request.url).endswith("/robots.txt"):
                return httpx.Response(200, text="User-agent: *\nAllow: /")
            if str(request.url).startswith("https://accela.com"):
                # Single redirect off to an untrusted domain
                return httpx.Response(302, headers={"Location": "https://malicious-external-site.com/steal"})
            return httpx.Response(200, text="<html><body>malicious content</body></html>", headers={"Content-Type": "text/html"})

        mock_client = httpx.Client(transport=httpx.MockTransport(redirect_handler), follow_redirects=True)
        collector = CompanyEvidenceCollector(client=mock_client)
        report = collector.collect_for_lead(self.lead.pk)

        # The redirect must be intercepted and rejected, saving zero evidence
        self.assertEqual(len(report.evidence_saved), 0)
        self.assertTrue(any("Redirected off-domain" in f["reason"] or "Domain mismatch" in f["reason"] for f in report.failed_urls))


class DiscoveryPreviewTests(TestCase):
    """Test suite validating the safe local discovery-preview capability."""

    def test_dry_run_network_block(self):
        """Verify that any external HTTP attempt during preview is blocked hard."""
        import requests
        from openoutreach.intelligence.discovery_preview import NetworkCallBlockedError, forbid_external_network

        with forbid_external_network():
            with self.assertRaises(NetworkCallBlockedError):
                requests.get("https://app.bettercontact.rocks/api/v2/lead_finder/async")

    def test_all_five_representative_scenarios(self):
        """Verify that all 5 representative scenarios generate valid, bounded payloads."""
        from openoutreach.intelligence.discovery_preview import run_representative_previews

        results = run_representative_previews()
        self.assertEqual(len(results), 5)

        for res in results:
            self.assertEqual(res.headcount_range, (15, 1000))
            self.assertIn("company_headcount_min", res.provider_filters)
            self.assertEqual(res.provider_filters["company_headcount_min"], 15)
            self.assertEqual(res.provider_filters["company_headcount_max"], 1000)
            self.assertTrue(res.target_country in ["India", "United States", "United Kingdom", "Singapore"])
            self.assertTrue(len(res.analyzed_title_words) > 0)
            self.assertTrue(len(res.potential_tec_tha_services) > 0)
            self.assertEqual(res.provider_request_payload["method"], "POST")
            self.assertEqual(res.provider_request_payload["body"]["limit"], 200)
            self.assertEqual(res.provider_filters["lead_job_title"]["include"][0], res.natural_title)

    def test_all_nine_services_represented(self):
        """Verify that all nine Tec Tha services have buyer roles that map correctly."""
        from openoutreach.intelligence.models import TecThaService
        from openoutreach.intelligence.services import TEC_THA_SERVICES, map_role_to_potential_services

        service_sample_roles = {
            TecThaService.CUSTOM_SOFTWARE.value: "Director of Software Engineering",
            TecThaService.SAAS_DEVELOPMENT.value: "Chief Product Officer",
            TecThaService.CLOUD_APPS.value: "Cloud Architect",
            TecThaService.MOBILE_APPS.value: "Head of Mobile",
            TecThaService.CYBERSECURITY.value: "Chief Information Security Officer",
            TecThaService.IT_CONSULTING.value: "Director of Information Systems",
            TecThaService.BUSINESS_ANALYTICS.value: "Chief Data Officer",
            TecThaService.BUSINESS_CONSULTING.value: "Chief Operating Officer",
            TecThaService.SEO.value: "Digital Marketing Director",
        }

        for service_key, sample_title in service_sample_roles.items():
            matched = map_role_to_potential_services(sample_title)
            self.assertIn(
                service_key,
                matched,
                f"Sample title '{sample_title}' failed to match service '{service_key}'"
            )

    def test_stopword_detection_in_preview(self):
        """Verify that discovery preview detects dropped stopwords like 'it' in 'it director'."""
        from openoutfind.core.pipeline.icp import WrittenSearch
        from openoutreach.intelligence.discovery_preview import generate_discovery_preview

        res = generate_discovery_preview(
            "IT Director Test",
            WrittenSearch(title="it director", tag="", state="", seniority="director"),
            "India"
        )
        self.assertIn("it", res.dropped_title_stopwords)
        self.assertTrue(any("Stopword 'it' dropped" in lim for lim in res.provider_limitations_noted))


class DiscoveryPlannerTests(TestCase):
    """Test suite validating Phase 2 multi-country, multi-industry discovery planning."""

    def test_target_country_validation(self):
        """Verify that regional terms and malformed ISO codes are rejected."""
        from openoutreach.intelligence.discovery_planner import TargetCountry

        # Regional labels rejected
        for bad_name in ["Europe", "Global", "APAC", "International", "North America", "EMEA"]:
            with self.assertRaises(ValueError):
                TargetCountry(name=bad_name, code="eu")

        # Invalid country code length rejected
        with self.assertRaises(ValueError):
            TargetCountry(name="India", code="ind")

        # Valid country succeeds
        country = TargetCountry(name="India", code="in", priority=1)
        self.assertEqual(country.name, "India")
        self.assertEqual(country.code, "in")

    def test_default_countries_coverage(self):
        """Verify all 7 requested initial target countries are present and valid."""
        from openoutreach.intelligence.discovery_planner import DEFAULT_TARGET_COUNTRIES

        expected_countries = {
            "India": "in",
            "United States": "us",
            "United Kingdom": "gb",
            "Canada": "ca",
            "Australia": "au",
            "Singapore": "sg",
            "United Arab Emirates": "ae",
        }

        self.assertEqual(len(DEFAULT_TARGET_COUNTRIES), 7)
        actual = {c.name: c.code for c in DEFAULT_TARGET_COUNTRIES}
        self.assertEqual(actual, expected_countries)

    def test_master_discovery_plan_coverage(self):
        """Verify master discovery plan achieves 100% service coverage across all 9 Tec Tha services."""
        from openoutreach.intelligence.discovery_planner import build_master_discovery_plan
        from openoutreach.intelligence.models import TecThaService

        plan = build_master_discovery_plan(max_arms_per_country=12)

        self.assertEqual(len(plan.countries), 7)
        self.assertEqual(plan.total_search_arms, 72)
        self.assertEqual(plan.headcount_range, (15, 1000))
        self.assertTrue(plan.all_nine_services_covered)

        for service in TecThaService:
            self.assertIn(service.value, plan.global_service_coverage)
            self.assertGreater(
                plan.global_service_coverage[service.value], 0,
                f"Service {service.value} was not covered in the master plan."
            )

    def test_edtech_representation_and_role_mapping(self):
        """Verify Education & EdTech vertical representation with relevant roles and services."""
        from openoutreach.intelligence.discovery_planner import build_master_discovery_plan

        plan = build_master_discovery_plan(max_arms_per_country=12)

        edtech_tags = {"e-learning", "higher education"}
        edtech_arms = []
        for c in plan.countries:
            for arm in c.search_arms:
                if arm.industry_tag in edtech_tags:
                    edtech_arms.append(arm)

        # Confirm EdTech is represented across countries (India, UK, Canada)
        self.assertGreaterEqual(len(edtech_arms), 3)
        edtech_countries = {arm.country_name for arm in edtech_arms}
        self.assertIn("India", edtech_countries)
        self.assertIn("United Kingdom", edtech_countries)
        self.assertIn("Canada", edtech_countries)

        # Confirm credible roles and services for EdTech
        for arm in edtech_arms:
            self.assertIn(arm.natural_title, ["Head of Technology", "Head of Mobile", "Technology Director"])
            self.assertIn(arm.service_key, ["SAAS_DEVELOPMENT", "MOBILE_APPS", "IT_CONSULTING"])
            self.assertEqual(arm.filter_confidence, "CONFIRMED_LINKEDIN_STANDARD_TAG")

    def test_country_specific_diversification(self):
        """Verify that countries receive differentiated industry arms tailored to their market profile."""
        from openoutreach.intelligence.discovery_planner import build_master_discovery_plan

        plan = build_master_discovery_plan(max_arms_per_country=12)

        # Compare industry tag sets between countries (e.g. India vs UAE)
        country_tags = {
            c.country.code: {arm.industry_tag for arm in c.search_arms}
            for c in plan.countries
        }

        # India includes manufacturing and e-learning; Singapore focuses on fintech, b2b saas, logistics
        self.assertIn("e-learning", country_tags["in"])
        self.assertIn("manufacturing", country_tags["in"])
        self.assertNotIn("e-learning", country_tags["ae"])
        self.assertIn("retail", country_tags["ae"])

        # Country tag sets must not be 100% identical across all 7 countries
        tag_sets = list(country_tags.values())
        self.assertFalse(all(s == tag_sets[0] for s in tag_sets))

    def test_multi_service_metadata_retention(self):
        """Verify that search arms retain multi-service metadata when a query serves multiple services."""
        from openoutreach.intelligence.discovery_planner import build_master_discovery_plan

        plan = build_master_discovery_plan(max_arms_per_country=12)

        for c in plan.countries:
            for arm in c.search_arms:
                # Must hold primary service and at least 1 supported service
                self.assertTrue(len(arm.supported_services) >= 1)
                self.assertIn(arm.service_key, arm.supported_services)
                self.assertIn(arm.filter_confidence, [
                    "CONFIRMED_CODE_AND_PROVIDER",
                    "CONFIRMED_LINKEDIN_STANDARD_TAG",
                ])

    def test_search_arm_headcount_and_titles(self):
        """Verify that all planned search arms enforce 15-1,000 headcount and 2-4 analyzed tokens."""
        from openoutreach.intelligence.discovery_planner import build_master_discovery_plan

        plan = build_master_discovery_plan(max_arms_per_country=12)

        for c_plan in plan.countries:
            for arm in c_plan.search_arms:
                # Country isolation
                self.assertEqual(arm.country_name, c_plan.country.name)
                self.assertEqual(arm.country_code, c_plan.country.code)
                self.assertEqual(arm.provider_filters["lead_location"]["include"], [c_plan.country.name])

                # Headcount range 15-1,000
                self.assertEqual(arm.headcount_range, (15, 1000))
                self.assertEqual(arm.provider_filters["company_headcount_min"], 15)
                self.assertEqual(arm.provider_filters["company_headcount_max"], 1000)

                # Title tokens
                self.assertTrue(len(arm.analyzed_title_words) >= 2)
                self.assertTrue(len(arm.analyzed_title_words) <= 4)

                # Never drops "it" as a standalone stopword
                self.assertNotIn("it", arm.dropped_stopwords)

    def test_duplicate_search_arm_prevention(self):
        """Verify that duplicate search blueprints for the same country are detected and filtered."""
        from openoutreach.intelligence.discovery_planner import (
            DEFAULT_TARGET_COUNTRIES,
            SearchArmBlueprint,
            build_master_discovery_plan,
        )
        from openoutreach.intelligence.models import TecThaService

        # Blueprint list containing duplicate blueprints (exact and near-duplicates)
        duplicate_blueprints = (
            SearchArmBlueprint(
                service_key=TecThaService.CUSTOM_SOFTWARE.value,
                primary_role_title="VP Engineering",
                industry_tag="software",
                seniority="vp",
                target_description="Test blueprint 1",
            ),
            SearchArmBlueprint(
                service_key=TecThaService.CUSTOM_SOFTWARE.value,
                primary_role_title="VP Engineering",
                industry_tag="software",
                seniority="vp",
                target_description="Exact duplicate blueprint",
            ),
            # Near-duplicate permutation: "Engineering VP" has identical canonical terms as "VP Engineering"
            SearchArmBlueprint(
                service_key=TecThaService.CUSTOM_SOFTWARE.value,
                primary_role_title="Engineering VP",
                industry_tag="software",
                seniority="vp",
                target_description="Near duplicate word-order permutation",
            ),
            # Near-duplicate case variation: "vp engineering"
            SearchArmBlueprint(
                service_key=TecThaService.CUSTOM_SOFTWARE.value,
                primary_role_title="vp engineering",
                industry_tag="software",
                seniority="vp",
                target_description="Near duplicate lower-case variation",
            ),
            # Third blueprint: unique role, should NOT be blocked by duplicates
            SearchArmBlueprint(
                service_key=TecThaService.CUSTOM_SOFTWARE.value,
                primary_role_title="Chief Technology Officer",
                industry_tag="software",
                seniority="c_suite",
                target_description="Unique secondary blueprint",
            ),
        )

        plan = build_master_discovery_plan(
            countries=[DEFAULT_TARGET_COUNTRIES[0]],  # India only
            blueprints=duplicate_blueprints,
            max_arms_per_country=10,
        )

        # Out of 5 blueprints: 1 primary + 3 duplicates/permutations + 1 unique secondary = 2 valid arms accepted
        self.assertEqual(len(plan.countries[0].search_arms), 2)
        self.assertEqual(plan.countries[0].duplicates_prevented, 3)
        self.assertEqual(plan.total_duplicates_prevented, 3)

        # Check titles of accepted arms
        accepted_titles = [arm.natural_title for arm in plan.countries[0].search_arms]
        self.assertEqual(accepted_titles, ["VP Engineering", "Chief Technology Officer"])

    def test_natural_job_title_ordering_and_quality(self):
        """Verify natural job-title ordering without alphabetical scrambling and <=3 meaningful words."""
        from openoutfind.core.pipeline.analyzers import STOPWORDS
        from openoutreach.intelligence.discovery_planner import (
            TEC_THA_SERVICE_BLUEPRINTS,
            build_master_discovery_plan,
        )

        # 1. Blueprint-level verification: all <= 3 meaningful words and no HIPAA assumptions
        for bp in TEC_THA_SERVICE_BLUEPRINTS:
            meaningful = [w for w in bp.primary_role_title.lower().split() if w not in STOPWORDS]
            self.assertTrue(
                len(meaningful) <= 3,
                f"Blueprint '{bp.primary_role_title}' has {len(meaningful)} meaningful words (max 3 allowed)."
            )
            self.assertNotIn(
                "hipaa",
                bp.target_description.lower(),
                f"Blueprint '{bp.primary_role_title}' contains US-specific 'HIPAA' assumption."
            )

        # 2. Plan-level verification
        plan = build_master_discovery_plan(max_arms_per_country=12)

        for c_plan in plan.countries:
            for arm in c_plan.search_arms:
                # Provider filter must preserve natural human title
                provider_title = arm.provider_filters["lead_job_title"]["include"][0]
                self.assertEqual(provider_title, arm.natural_title)

                # Specifically verify no alphabetical scrambling for key phrases
                if "vp" in arm.analyzed_title_words and "engineering" in arm.analyzed_title_words:
                    self.assertEqual(provider_title, "VP Engineering")
                    self.assertNotEqual(provider_title, "engineering vp")
                if "cloud" in arm.analyzed_title_words and "architect" in arm.analyzed_title_words:
                    self.assertEqual(provider_title, "Cloud Architect")
                    self.assertNotEqual(provider_title, "architect cloud")
                if "chief" in arm.analyzed_title_words and "operating" in arm.analyzed_title_words and "officer" in arm.analyzed_title_words:
                    self.assertEqual(provider_title, "Chief Operating Officer")
                    self.assertNotEqual(provider_title, "chief officer operating")
                if "chief" in arm.analyzed_title_words and "product" in arm.analyzed_title_words and "officer" in arm.analyzed_title_words:
                    self.assertEqual(provider_title, "Chief Product Officer")
                    self.assertNotEqual(provider_title, "chief officer product")

                # Verify Cybersecurity uses "Security Director" (2 words) instead of 4-word CISO
                if arm.service_key == "CYBERSECURITY":
                    self.assertEqual(provider_title, "Security Director")

                # Verify target notes contain no HIPAA or US-specific compliance assumptions
                self.assertNotIn("hipaa", arm.target_notes.lower())

    def test_role_matching_and_buyer_acronym_word_boundaries(self):
        """Verify role matching strictly enforces word boundaries and proper service mappings.

        Ensures:
        - CTO matches CTO.
        - CTO does not match inside Director / Technology Director.
        - COO does not match inside Coordinator / Project Coordinator.
        - Security Director does not match unrelated services (Custom Software, SaaS, Cloud, Mobile).
        - Head of Technology maps to its authorized services (Custom Software, SaaS, Cloud, IT Consulting).
        - Technology Director maps to IT Consulting (and Cloud Apps).
        """
        from openoutreach.intelligence.models import TecThaService
        from openoutreach.intelligence.services import assess_role_relevance, map_role_to_potential_services

        # 1. CTO matches CTO
        cto_services = map_role_to_potential_services("CTO")
        self.assertIn(TecThaService.CUSTOM_SOFTWARE.value, cto_services)
        self.assertIn(TecThaService.SAAS_DEVELOPMENT.value, cto_services)
        self.assertIn(TecThaService.CLOUD_APPS.value, cto_services)
        self.assertIn(TecThaService.MOBILE_APPS.value, cto_services)
        rel_cat, _, _ = assess_role_relevance("CTO")
        self.assertEqual(rel_cat, "DIRECT_BUYER")

        # 2. CTO does not match Technology Director (no 'cto' inside 'director')
        tech_dir_services = map_role_to_potential_services("Technology Director")
        self.assertNotIn(TecThaService.CUSTOM_SOFTWARE.value, tech_dir_services)
        self.assertNotIn(TecThaService.SAAS_DEVELOPMENT.value, tech_dir_services)
        self.assertNotIn(TecThaService.MOBILE_APPS.value, tech_dir_services)

        # 3. COO does not match Coordinator (no 'coo' inside 'coordinator')
        coord_services = map_role_to_potential_services("Project Coordinator")
        self.assertEqual(coord_services, [])
        coord_cat, coord_mapped, _ = assess_role_relevance("Project Coordinator")
        self.assertEqual(coord_cat, "SECONDARY_INFLUENCER")
        self.assertEqual(coord_mapped, [])

        # 4. Security Director does not match unrelated services
        sec_dir_services = map_role_to_potential_services("Security Director")
        self.assertEqual(sec_dir_services, [TecThaService.CYBERSECURITY.value])
        self.assertNotIn(TecThaService.CUSTOM_SOFTWARE.value, sec_dir_services)
        self.assertNotIn(TecThaService.SAAS_DEVELOPMENT.value, sec_dir_services)
        self.assertNotIn(TecThaService.CLOUD_APPS.value, sec_dir_services)
        self.assertNotIn(TecThaService.MOBILE_APPS.value, sec_dir_services)

        # 5. Head of Technology maps to its authorized services
        head_tech_services = map_role_to_potential_services("Head of Technology")
        self.assertIn(TecThaService.CUSTOM_SOFTWARE.value, head_tech_services)
        self.assertIn(TecThaService.SAAS_DEVELOPMENT.value, head_tech_services)
        self.assertIn(TecThaService.CLOUD_APPS.value, head_tech_services)
        self.assertIn(TecThaService.IT_CONSULTING.value, head_tech_services)
        self.assertNotIn(TecThaService.MOBILE_APPS.value, head_tech_services)
        self.assertNotIn(TecThaService.CYBERSECURITY.value, head_tech_services)

        # 6. Technology Director maps to IT Consulting
        self.assertIn(TecThaService.IT_CONSULTING.value, tech_dir_services)
        self.assertIn(TecThaService.CLOUD_APPS.value, tech_dir_services)


class CompanyIntelligenceMVPTests(TestCase):
    """Tests for Company Research and Service-Fit Intelligence MVP."""

    def test_html_extraction_and_evidence_metadata(self):
        """Verify HTML parsing, informative excerpt extraction, and all required evidence fields."""
        from openoutreach.intelligence.company_intelligence import (
            CompanyIntelligenceEngine,
            CompanyProfileInput,
        )
        from openoutreach.intelligence.models import EvidenceCategory, SourceType, TecThaService

        engine = CompanyIntelligenceEngine()
        profile = CompanyProfileInput(
            name="CloudFlow Logistics",
            domain="cloudflow.example",
            employees_min=80,
            employees_max=150,
            pages=[
                {
                    "url": "https://cloudflow.example/solutions",
                    "source_type": SourceType.COMPANY_HOMEPAGE.value,
                    "evidence_category": EvidenceCategory.TECH_STACK.value,
                    "collection_date": "2026-11-30",
                    "html": (
                        "<html><head><title>CloudFlow Solutions</title><script>var x=1;</script></head>"
                        "<body><p>CloudFlow Logistics is migrating on-premise fleet dispatch software "
                        "to AWS cloud microservices alongside a new mobile field workforce app.</p></body></html>"
                    ),
                }
            ],
        )

        result = engine.evaluate_company(profile)
        self.assertEqual(result.status, "QUALIFIED")
        self.assertEqual(len(result.evidence_items), 1)
        ev = result.evidence_items[0]
        self.assertEqual(ev.source_url, "https://cloudflow.example/solutions")
        self.assertEqual(ev.collection_date, "2026-11-30")
        self.assertIn(SourceType.COMPANY_HOMEPAGE.value, ev.evidence_type)
        self.assertEqual(ev.confidence, "HIGH")
        self.assertEqual(ev.assessment_status, "SUPPORTS_SERVICE_NEED")
        self.assertIsNotNone(ev.relevant_service)
        self.assertIn(TecThaService.CLOUD_APPS.value, result.matched_services)

    def test_hiring_and_growth_alone_does_not_establish_buying_intent(self):
        """Verify hiring/funding announcements alone yield WEAK_SIGNAL and REVIEW without fabricated needs."""
        from openoutreach.intelligence.company_intelligence import (
            CompanyIntelligenceEngine,
            CompanyProfileInput,
        )
        from openoutreach.intelligence.models import BuyingIntentStatus, SourceType

        engine = CompanyIntelligenceEngine()
        profile = CompanyProfileInput(
            name="ScaleFast Corp",
            domain="scalefast.example",
            employees_min=50,
            employees_max=120,
            pages=[
                {
                    "url": "https://scalefast.example/news",
                    "source_type": SourceType.PRESS_RELEASE.value,
                    "text": (
                        "ScaleFast Corp raised Series A funding and is growing fast! "
                        "We are hiring software engineers and product managers across all teams."
                    ),
                }
            ],
        )

        result = engine.evaluate_company(profile)
        self.assertEqual(result.buying_intent_status, BuyingIntentStatus.WEAK_SIGNAL.value)
        self.assertEqual(result.matched_services, [])
        self.assertEqual(result.status, "REVIEW")
        self.assertIn("Hiring and general growth alone", result.buying_intent_rationale)

    def test_unknown_headcount_routes_to_review(self):
        """Verify unknown headcount is marked UNKNOWN and never assumed to fit."""
        from openoutreach.intelligence.company_intelligence import (
            CompanyIntelligenceEngine,
            CompanyProfileInput,
        )
        from openoutreach.intelligence.models import ICPFitStatus

        engine = CompanyIntelligenceEngine()
        profile = CompanyProfileInput(
            name="MysteryTech Ltd",
            domain="mysterytech.example",
            employees_min=None,
            employees_max=None,
            pages=[
                {
                    "url": "https://mysterytech.example/",
                    "text": "MysteryTech builds enterprise software and is planning a SOC 2 security audit.",
                }
            ],
        )

        result = engine.evaluate_company(profile)
        self.assertEqual(result.headcount_display, "UNKNOWN")
        self.assertEqual(result.icp_fit_status, ICPFitStatus.UNKNOWN.value)
        self.assertEqual(result.status, "REVIEW")

    def test_competitor_and_out_of_scope_headcount_rejected(self):
        """Verify agencies/competitors and <15 or >1,000 employee companies are REJECTED."""
        from openoutreach.intelligence.company_intelligence import (
            CompanyIntelligenceEngine,
            CompanyProfileInput,
        )
        from openoutreach.intelligence.models import ICPFitStatus

        engine = CompanyIntelligenceEngine()

        # Competitor
        comp = engine.evaluate_company(
            CompanyProfileInput(
                name="DevShop Agency",
                domain="devshop.example",
                employees_min=30,
                employees_max=60,
                pages=[
                    {
                        "url": "https://devshop.example/about",
                        "text": "We are a custom software development agency and IT staff augmentation firm.",
                    }
                ],
            )
        )
        self.assertEqual(comp.icp_fit_status, ICPFitStatus.NON_FIT.value)
        self.assertEqual(comp.status, "REJECTED")
        self.assertEqual(comp.matched_services, [])

        # Micro-business < 15
        micro = engine.evaluate_company(
            CompanyProfileInput(
                name="TinyShop",
                domain="tiny.example",
                employees_min=2,
                employees_max=10,
                pages=[{"url": "https://tiny.example/", "text": "Local retail store."}],
            )
        )
        self.assertEqual(micro.icp_fit_status, ICPFitStatus.NON_FIT.value)
        self.assertEqual(micro.status, "REJECTED")

        # Enterprise > 1,000
        mega = engine.evaluate_company(
            CompanyProfileInput(
                name="MegaCorp Global",
                domain="megacorp.example",
                employees_min=2000,
                employees_max=5000,
                pages=[{"url": "https://megacorp.example/", "text": "Global conglomerate."}],
            )
        )
        self.assertEqual(mega.icp_fit_status, ICPFitStatus.NON_FIT.value)
        self.assertEqual(mega.status, "REJECTED")

    def test_demo_company_intelligence_command_offline_and_json(self):
        """Verify demo_company_intelligence runs offline without DB writes or network calls."""
        import json
        from io import StringIO
        from django.core.management import call_command

        out_text = StringIO()
        call_command("demo_company_intelligence", stdout=out_text)
        rendered = out_text.getvalue()
        self.assertIn("OFFLINE DEMONSTRATION MODE", rendered)
        self.assertIn("FINAL COMPANY INTELLIGENCE SUMMARY REPORT", rendered)
        self.assertIn("QUALIFIED", rendered)
        self.assertIn("REVIEW", rendered)
        self.assertIn("REJECTED", rendered)

        out_json = StringIO()
        call_command("demo_company_intelligence", "--json", stdout=out_json)
        parsed = json.loads(out_json.getvalue())
        self.assertEqual(parsed["companies_evaluated"], 5)
        statuses = [r["status"] for r in parsed["results"]]
        self.assertEqual(statuses.count("QUALIFIED"), 2)
        self.assertEqual(statuses.count("REVIEW"), 1)
        self.assertEqual(statuses.count("REJECTED"), 2)


class ProductionPipelineTests(TestCase):
    """Focused tests for the integrated production pipeline, verification, budget, retry, and recovery."""

    def test_end_to_end_pipeline_with_target_and_audit_trail(self):
        """Test Discovery -> Research -> Qualification -> Decision-Maker -> Enrichment -> Acceptance."""
        from unittest.mock import MagicMock, patch
        import httpx
        from openoutreach.intelligence.collector import CompanyEvidenceCollector
        from openoutreach.intelligence.models import (
            CompanyIntelligenceRecord,
            EmailVerificationStatus,
            LeadAcceptanceStatus,
            LeadEvidence,
            OutreachLeadRecord,
            PipelineAuditEntry,
            PipelineJobMode,
            PipelineJobStatus,
        )
        from openoutreach.intelligence.production_pipeline import (
            PipelineRunConfig,
            ProductionLeadPipeline,
        )

        # Mock HTTP client for public company website research
        mock_client = MagicMock(spec=httpx.Client)

        def fake_get(url, **kwargs):
            resp = MagicMock()
            if url.endswith("/robots.txt"):
                resp.status_code = 200
                resp.text = "User-agent: *\nAllow: /"
                return resp
            resp.status_code = 200
            resp.url = url
            resp.headers = {"content-type": "text/html"}
            resp.text = (
                "<html><head><title>Acme Cloud</title></head><body>"
                "<p>Acme Cloud builds enterprise logistics tools and is executing an AWS cloud migration "
                "alongside custom software API integrations for warehouse operations.</p>"
                "</body></html>"
            )
            return resp

        mock_client.get.side_effect = fake_get
        collector = CompanyEvidenceCollector(client=mock_client)

        def fake_discovery(arm, limit):
            return [
                {
                    "company_name": "Acme Cloud Logistics",
                    "company_domain": "acmecloud.example",
                    "company_employees_range_start": 51,
                    "company_employees_range_end": 200,
                    "contact_full_name": "Priya Sharma",
                    "contact_job_title": "VP Engineering",
                    "linkedin_url": "https://linkedin.com/in/priya-sharma-acme",
                },
                {
                    # Duplicate company with another non-buyer role
                    "company_name": "Acme Cloud Logistics",
                    "company_domain": "acmecloud.example",
                    "company_employees_range_start": 51,
                    "company_employees_range_end": 200,
                    "contact_full_name": "Rohan Verma",
                    "contact_job_title": "Project Coordinator",
                    "linkedin_url": "https://linkedin.com/in/rohan-verma-acme",
                },
            ]

        def fake_enrich(lead, company):
            return {
                "email": "priya@acmecloud.example",
                "status": "valid",
                "first_name": "Priya",
                "last_name": "Sharma",
                "credits_spent": 1,
            }

        cfg = PipelineRunConfig(
            target_accepted_leads=1,
            max_credits_budget=10,
            countries=["in"],
            services=["CUSTOM_SOFTWARE"],
            mode=PipelineJobMode.PILOT.value,
            live=True,
            confirm_credits=True,
        )
        pipeline = ProductionLeadPipeline(
            config=cfg,
            collector=collector,
            discovery_fetcher=fake_discovery,
            enrichment_caller=fake_enrich,
        )

        with patch("openoutreach.intelligence.collector.is_safe_ip", return_value=(True, "")):
            job = pipeline.run()

        self.assertEqual(job.status, PipelineJobStatus.STOPPED_TARGET_REACHED.value)
        self.assertEqual(job.companies_discovered, 2)
        self.assertEqual(job.unique_companies, 1)
        self.assertEqual(job.companies_researched, 1)
        self.assertEqual(job.companies_qualified, 1)
        self.assertEqual(job.emails_verified, 1)
        self.assertEqual(job.leads_accepted, 1)
        self.assertEqual(job.credits_consumed, 1)
        self.assertEqual(job.cost_per_accepted_lead, 1.0)

        intel = CompanyIntelligenceRecord.objects.get(normalized_domain="acmecloud.example")
        self.assertEqual(intel.qualification_status, "QUALIFIED")
        self.assertTrue(LeadEvidence.objects.filter(company=intel.company).exists())

        outreach = OutreachLeadRecord.objects.get(lead__email="priya@acmecloud.example")
        self.assertEqual(outreach.email_verification_status, EmailVerificationStatus.VERIFIED.value)
        self.assertEqual(outreach.acceptance_status, LeadAcceptanceStatus.ACCEPTED.value)
        self.assertIn("Priya Sharma", outreach.outreach_rationale)
        self.assertTrue(PipelineAuditEntry.objects.filter(job=job, action="LEAD_ACCEPTED").exists())

    def test_email_verification_strictness_and_duplicate_rejection(self):
        """Ensure catch_all/risky/invalid emails are never marked VERIFIED or ACCEPTED."""
        from openoutfind.crm.models import Company, Lead
        from openoutreach.intelligence.models import (
            CompanyIntelligenceRecord,
            EmailVerificationStatus,
            LeadAcceptanceStatus,
            LeadEvidence,
            PipelineJob,
        )
        from openoutreach.intelligence.production_pipeline import (
            ProductionLeadPipeline,
            map_provider_email_status,
        )

        self.assertEqual(map_provider_email_status("valid", "a@b.com"), EmailVerificationStatus.VERIFIED.value)
        self.assertEqual(map_provider_email_status("deliverable", "a@b.com"), EmailVerificationStatus.VERIFIED.value)
        self.assertEqual(map_provider_email_status("catch_all_safe", "a@b.com"), EmailVerificationStatus.RISKY.value)
        self.assertEqual(map_provider_email_status("invalid", "a@b.com"), EmailVerificationStatus.INVALID.value)
        self.assertEqual(map_provider_email_status("valid", None), EmailVerificationStatus.UNAVAILABLE.value)

        comp = Company.objects.create(key="risky.example", name="Risky Corp", domain="risky.example", employees_min=50, employees_max=100)
        LeadEvidence.objects.create(company=comp, source_url="https://risky.example/", excerpt="Migrating to AWS cloud.")
        intel = CompanyIntelligenceRecord.objects.create(
            company=comp,
            normalized_domain="risky.example",
            headcount_display="50-100 employees",
            matched_services=["CLOUD_APPS"],
            qualification_status="QUALIFIED",
        )
        lead = Lead.objects.create(
            profile_url="https://linkedin.com/in/risky-lead",
            full_name="Alex Doe",
            job_title="Cloud Architect",
            company=comp,
        )
        job = PipelineJob.objects.create(job_id="test-risky-job")

        pipeline = ProductionLeadPipeline(
            enrichment_caller=lambda l, c: {"email": "alex@risky.example", "status": "catch_all_safe", "credits_spent": 1}
        )
        rec = pipeline.enrich_and_verify_lead(job, lead, intel, "DIRECT_BUYER", ["CLOUD_APPS"])
        rec = pipeline.evaluate_and_accept_lead(job, rec)
        self.assertEqual(rec.email_verification_status, EmailVerificationStatus.RISKY.value)
        self.assertEqual(rec.acceptance_status, LeadAcceptanceStatus.REJECTED.value)
        self.assertEqual(job.leads_accepted, 0)

    def test_budget_cap_and_live_credit_confirmation_guard(self):
        """Ensure live execution requires confirm_credits and stops cleanly on budget exhaustion."""
        from django.core.management import call_command
        from django.core.management.base import CommandError
        from openoutfind.crm.models import Company, Lead
        from openoutreach.intelligence.models import (
            CompanyIntelligenceRecord,
            PipelineJob,
            PipelineJobMode,
            PipelineJobStatus,
        )
        from openoutreach.intelligence.production_pipeline import (
            BudgetExhaustedError,
            PipelineRunConfig,
            ProductionLeadPipeline,
        )

        with self.assertRaises(CommandError):
            call_command("run_tectha_pipeline", "--mode", "live", "--live")

        comp = Company.objects.create(key="budget.example", name="Budget Co", domain="budget.example", employees_min=50, employees_max=100)
        intel = CompanyIntelligenceRecord.objects.create(company=comp, qualification_status="QUALIFIED", matched_services=["SEO"])
        lead = Lead.objects.create(profile_url="https://linkedin.com/in/budget", full_name="Sam", job_title="CMO", company=comp)
        job = PipelineJob.objects.create(job_id="test-budget-job", max_credits_budget=0, credits_consumed=0)

        pipeline = ProductionLeadPipeline(
            config=PipelineRunConfig(mode=PipelineJobMode.PILOT.value, max_credits_budget=0),
            enrichment_caller=lambda l, c: {"email": "sam@budget.example", "status": "valid", "credits_spent": 1},
        )
        with self.assertRaises(BudgetExhaustedError):
            pipeline.enrich_and_verify_lead(job, lead, intel, "DIRECT_BUYER", ["SEO"])

    def test_retry_backoff_and_job_recovery(self):
        """Verify exponential backoff retries transient errors and checkpoint recovery skips completed arms."""
        from openoutreach.intelligence.models import PipelineJob, PipelineJobMode, PipelineJobStatus
        from openoutreach.intelligence.production_pipeline import (
            NonRetryableAPIError,
            PipelineRunConfig,
            ProductionLeadPipeline,
            retry_with_backoff,
        )

        attempts = {"count": 0}

        def flaky():
            attempts["count"] += 1
            if attempts["count"] < 3:
                raise TimeoutError("temporary timeout")
            return "ok"

        self.assertEqual(retry_with_backoff(flaky, max_attempts=3, sleep_fn=lambda _: None), "ok")
        self.assertEqual(attempts["count"], 3)

        with self.assertRaises(NonRetryableAPIError):
            retry_with_backoff(lambda: (_ for _ in ()).throw(RuntimeError("401 Unauthorized")), sleep_fn=lambda _: None)

        # Checkpoint recovery test
        calls = []
        pipeline1 = ProductionLeadPipeline(
            config=PipelineRunConfig(countries=["in"], services=["SEO"], mode=PipelineJobMode.DRY_RUN.value),
            discovery_fetcher=lambda arm, limit: calls.append(arm.arm_id) or [],
        )
        job1 = pipeline1.run()
        self.assertEqual(job1.status, PipelineJobStatus.COMPLETED.value)
        first_call_count = len(calls)
        self.assertGreaterEqual(first_call_count, 1)

        # Resuming the completed job should skip already-completed arms
        calls.clear()
        pipeline2 = ProductionLeadPipeline(
            config=PipelineRunConfig(countries=["in"], services=["SEO"], mode=PipelineJobMode.DRY_RUN.value, resume_job_id=job1.job_id),
            discovery_fetcher=lambda arm, limit: calls.append(arm.arm_id) or [],
        )
        job2 = pipeline2.run()
        self.assertEqual(job2.pk, job1.pk)
        self.assertEqual(len(calls), 0)

    def test_multi_page_discovery_deduplication_and_checkpoint_resume(self):
        """Test multi-page offset progression, duplicate company/lead across pages, and resume from saved offset."""
        from unittest.mock import MagicMock, patch
        import httpx
        from openoutreach.intelligence.collector import CompanyEvidenceCollector
        from openoutreach.intelligence.models import PipelineJob, PipelineJobMode, PipelineJobStatus
        from openoutreach.intelligence.production_pipeline import (
            DiscoveryPageResult,
            PipelineRunConfig,
            ProductionLeadPipeline,
        )

        mock_client = MagicMock(spec=httpx.Client)

        def fake_get(url, **kwargs):
            resp = MagicMock()
            if url.endswith("/robots.txt"):
                resp.status_code = 200
                resp.text = "User-agent: *\nAllow: /"
                return resp
            resp.status_code = 200
            resp.url = url
            resp.headers = {"content-type": "text/html"}
            resp.text = "<html><body><p>We need technical SEO optimization for our B2B portal.</p></body></html>"
            return resp

        mock_client.get.side_effect = fake_get
        collector = CompanyEvidenceCollector(client=mock_client)

        offsets_seen = []

        def paged_fetcher(arm, limit, offset):
            offsets_seen.append(offset)
            if offset == 0:
                return DiscoveryPageResult(
                    rows=[
                        {
                            "company_name": "PageOne Corp",
                            "company_domain": "pageone.example",
                            "company_employees_range_start": 50,
                            "company_employees_range_end": 100,
                            "contact_full_name": "Alice One",
                            "contact_job_title": "Chief Marketing Officer",
                            "linkedin_url": "https://linkedin.com/in/alice-one",
                        }
                    ],
                    leads_found=2,
                )
            elif offset == 1:
                return DiscoveryPageResult(
                    rows=[
                        # Duplicate company + new lead, plus a second unique company
                        {
                            "company_name": "PageOne Corp",
                            "company_domain": "pageone.example",
                            "company_employees_range_start": 50,
                            "company_employees_range_end": 100,
                            "contact_full_name": "Alice One",
                            "contact_job_title": "Chief Marketing Officer",
                            "linkedin_url": "https://linkedin.com/in/alice-one",
                        },
                    ],
                    leads_found=2,
                )
            return DiscoveryPageResult(rows=[], leads_found=None)

        # Run 1: stop after max_companies=1 (page 0) to simulate partial run, then resume from offset=1
        cfg1 = PipelineRunConfig(
            target_accepted_leads=5,
            max_credits_budget=10,
            max_companies=1,
            discovery_limit_per_arm=1,
            max_pages_per_arm=3,
            countries=["in"],
            services=["SEO"],
            mode=PipelineJobMode.PILOT.value,
            live=True,
            confirm_credits=True,
        )
        p1 = ProductionLeadPipeline(
            config=cfg1,
            collector=collector,
            discovery_fetcher=paged_fetcher,
            enrichment_caller=lambda l, c: {"email": f"{l.full_name.split()[0].lower()}@pageone.example", "status": "valid", "credits_spent": 1},
        )
        with patch("openoutreach.intelligence.collector.is_safe_ip", return_value=(True, "")):
            job1 = p1.run()

        self.assertEqual(offsets_seen, [0])
        self.assertEqual(job1.leads_accepted, 1)
        self.assertEqual(job1.unique_companies, 1)

        # Verify saved offset checkpoint is 1 and arm is not marked completed yet
        arm_id = list(job1.checkpoint_state["arm_offsets"].keys())[0]
        self.assertEqual(job1.checkpoint_state["arm_offsets"][arm_id], 1)
        self.assertNotIn(arm_id, job1.checkpoint_state["completed_arms"])

        # Resume job1: should pick up at offset=1 without re-fetching offset=0
        offsets_seen.clear()
        cfg2 = PipelineRunConfig(
            target_accepted_leads=5,
            max_credits_budget=10,
            discovery_limit_per_arm=1,
            max_pages_per_arm=3,
            countries=["in"],
            services=["SEO"],
            mode=PipelineJobMode.PILOT.value,
            live=True,
            confirm_credits=True,
            resume_job_id=job1.job_id,
        )
        p2 = ProductionLeadPipeline(
            config=cfg2,
            collector=collector,
            discovery_fetcher=paged_fetcher,
            enrichment_caller=lambda l, c: {"email": "dup@pageone.example", "status": "valid", "credits_spent": 1},
        )
        with patch("openoutreach.intelligence.collector.is_safe_ip", return_value=(True, "")):
            job2 = p2.run()

        self.assertEqual(offsets_seen, [1])
        self.assertEqual(job2.unique_companies, 1)  # Duplicate across pages was deduplicated
        self.assertEqual(job2.leads_accepted, 1)    # Duplicate lead was not double-accepted

    def test_empty_and_repeated_provider_pages_stop_cleanly(self):
        """Ensure empty or repeated provider pages mark the arm exhausted without infinite loops."""
        from openoutreach.intelligence.models import PipelineJobMode, PipelineJobStatus
        from openoutreach.intelligence.production_pipeline import (
            DiscoveryPageResult,
            PipelineRunConfig,
            ProductionLeadPipeline,
        )

        # Case A: Repeated identical page returned across offsets
        repeated_row = {
            "company_name": "LoopCo",
            "company_domain": "loopco.example",
            "company_employees_range_start": 30,
            "company_employees_range_end": 80,
            "contact_full_name": "Bob Loop",
            "contact_job_title": "Intern",
        }
        offsets = []

        def repeating_fetcher(arm, limit, offset):
            offsets.append(offset)
            return DiscoveryPageResult(rows=[repeated_row], leads_found=100)

        p = ProductionLeadPipeline(
            config=PipelineRunConfig(
                target_accepted_leads=10,
                discovery_limit_per_arm=1,
                max_pages_per_arm=5,
                countries=["in"],
                services=["SEO"],
                mode=PipelineJobMode.DRY_RUN.value,
            ),
            discovery_fetcher=repeating_fetcher,
        )
        job = p.run()
        self.assertEqual(job.status, PipelineJobStatus.COMPLETED.value)
        # Offset 0 fetched, Offset 1 returned identical fingerprint -> stopped at 2 calls, not 5!
        self.assertEqual(offsets, [0, 1])

    def test_second_stage_buyer_lookup_and_no_repeat_for_existing_buyers(self):
        """Verify second-stage lookup runs only when no DIRECT_BUYER exists and never repeats."""
        from openoutfind.crm.models import Company, Lead
        from openoutreach.intelligence.models import (
            CompanyIntelligenceRecord,
            PipelineAuditEntry,
            PipelineJob,
        )
        from openoutreach.intelligence.production_pipeline import (
            PipelineRunConfig,
            ProductionLeadPipeline,
        )

        # Case 1: Qualified company with ONLY a secondary influencer -> triggers second-stage lookup
        comp1 = Company.objects.create(key="needdm.example", name="NeedDM Co", domain="needdm.example", employees_min=50, employees_max=100)
        intel1 = CompanyIntelligenceRecord.objects.create(
            company=comp1,
            normalized_domain="needdm.example",
            qualification_status="QUALIFIED",
            matched_services=["CLOUD_APPS"],
        )
        Lead.objects.create(
            profile_url="https://linkedin.com/in/sec-only",
            full_name="Junior Analyst",
            job_title="Operations Analyst",
            company=comp1,
        )

        second_stage_calls = []

        def fake_second_stage(intel_rec, buyer_titles, limit):
            second_stage_calls.append((intel_rec.company_id, buyer_titles, limit))
            return [
                {
                    "company_name": "NeedDM Co",
                    "company_domain": "needdm.example",
                    "contact_full_name": "Maya Cloud",
                    "contact_job_title": "Cloud Architect",
                    "linkedin_url": "https://linkedin.com/in/maya-cloud",
                }
            ]

        job = PipelineJob.objects.create(job_id="test-2nd-stage", checkpoint_state={})
        pipeline = ProductionLeadPipeline(
            config=PipelineRunConfig(max_second_stage_contacts_per_company=3),
            second_stage_fetcher=fake_second_stage,
        )

        found = pipeline.second_stage_decision_maker_lookup(job, intel1, "in")
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0][0].full_name, "Maya Cloud")
        self.assertEqual(len(second_stage_calls), 1)
        self.assertTrue(PipelineAuditEntry.objects.filter(entity_type="COMPANY", entity_id=comp1.pk, action="SECOND_STAGE_DM_SEARCH").exists())

        # Case 2: Calling again or calling on a company that already has a DIRECT_BUYER does NOT search again
        second_stage_calls.clear()
        found_again = pipeline.second_stage_decision_maker_lookup(job, intel1, "in")
        self.assertEqual(len(found_again), 1)
        self.assertEqual(len(second_stage_calls), 0)

    def test_credit_budget_concurrency_and_retry_accounting(self):
        """Verify CreditBudgetManager enforces max budget safely under concurrent worker threads."""
        import concurrent.futures
        from openoutreach.intelligence.models import PipelineJob
        from openoutreach.intelligence.production_pipeline import (
            BudgetExhaustedError,
            CreditBudgetManager,
        )

        job = PipelineJob.objects.create(job_id="test-concurrent-budget", max_credits_budget=5)
        mgr = CreditBudgetManager(max_budget=5, initial_consumed=0, job=job)

        successes = 0
        exhausted = 0

        def worker():
            try:
                res = mgr.reserve(1)
                mgr.commit(reserved=res, actual=1)
                return "ok"
            except BudgetExhaustedError:
                return "exhausted"

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: worker(), range(12)))

        mgr.sync_to_job()
        successes = results.count("ok")
        exhausted = results.count("exhausted")
        self.assertEqual(successes, 5)
        self.assertEqual(exhausted, 7)
        self.assertEqual(mgr.consumed, 5)
        self.assertEqual(mgr.remaining, 0)
        job.refresh_from_db()
        self.assertEqual(job.credits_consumed, 5)

    def test_collector_cache_reuse_and_timeout_handling(self):
        """Verify robots.txt and page TTL caches prevent duplicate HTTP calls and cache timeouts."""
        from unittest.mock import MagicMock, patch
        import httpx
        from openoutreach.intelligence.collector import CompanyEvidenceCollector
        from openoutreach.intelligence.models import EvidenceCategory, SourceType

        mock_client = MagicMock(spec=httpx.Client)
        http_calls = []

        def fake_get(url, **kwargs):
            http_calls.append(url)
            if url.endswith("/timeout-page"):
                raise httpx.TimeoutException("read timeout")
            resp = MagicMock()
            if url.endswith("/robots.txt"):
                resp.status_code = 200
                resp.text = "User-agent: *\nAllow: /"
                return resp
            resp.status_code = 200
            resp.url = url
            resp.headers = {"content-type": "text/html"}
            resp.text = (
                "<html><head><title>MetaCo</title>"
                "<meta name='description' content='Enterprise cloud analytics software.'></head>"
                "<body><p>Main content</p></body></html>"
            )
            return resp

        mock_client.get.side_effect = fake_get
        collector = CompanyEvidenceCollector(client=mock_client)

        with patch("openoutreach.intelligence.collector.is_safe_ip", return_value=(True, "")):
            # First fetch: calls robots.txt + /about
            r1 = collector.fetch_page("https://metaco.example/about", "metaco.example", SourceType.ABOUT_PAGE.value, EvidenceCategory.CORE_OFFERING.value, mock_client)
            self.assertEqual(r1.error, "")
            self.assertIn("Enterprise cloud analytics software.", r1.text)
            self.assertEqual(len(http_calls), 2)

            # Second fetch of same URL: served from page cache (0 new HTTP calls)
            r2 = collector.fetch_page("https://metaco.example/about", "metaco.example", SourceType.ABOUT_PAGE.value, EvidenceCategory.CORE_OFFERING.value, mock_client)
            self.assertEqual(r2.text, r1.text)
            self.assertEqual(collector.cache_hits, 1)
            self.assertEqual(len(http_calls), 2)

            # Fetch another path on same domain: robots.txt is cached (only 1 new HTTP call for /timeout-page)
            r3 = collector.fetch_page("https://metaco.example/timeout-page", "metaco.example", SourceType.COMPANY_HOMEPAGE.value, EvidenceCategory.GENERAL_INFO.value, mock_client)
            self.assertEqual(r3.error, "Connection timeout")
            self.assertEqual(collector.robots_cache_hits, 1)
            self.assertEqual(len(http_calls), 3)

            # Re-fetching timed-out URL uses failure cache
            r4 = collector.fetch_page("https://metaco.example/timeout-page", "metaco.example", SourceType.COMPANY_HOMEPAGE.value, EvidenceCategory.GENERAL_INFO.value, mock_client)
            self.assertEqual(r4.error, "Connection timeout")
            self.assertEqual(collector.cache_hits, 2)
            self.assertEqual(len(http_calls), 3)

    def test_daily_target_cross_run_and_shortfall(self):
        """Verify cross-run daily accepted tracking, shortfall reporting, and auto-stop when target met."""
        from unittest.mock import MagicMock, patch
        import httpx
        from openoutreach.intelligence.collector import CompanyEvidenceCollector
        from openoutreach.intelligence.models import PipelineJobMode, PipelineJobStatus
        from openoutreach.intelligence.production_pipeline import (
            DiscoveryPageResult,
            PipelineRunConfig,
            ProductionLeadPipeline,
            get_daily_accepted_count,
        )

        mock_client = MagicMock(spec=httpx.Client)

        def fake_get(url, **kwargs):
            resp = MagicMock()
            if url.endswith("/robots.txt"):
                resp.status_code = 200
                resp.text = "User-agent: *\nAllow: /"
                return resp
            resp.status_code = 200
            resp.url = url
            resp.headers = {"content-type": "text/html"}
            resp.text = "<html><body><p>Evaluating partners for technical SEO audit and site migration.</p></body></html>"
            return resp

        mock_client.get.side_effect = fake_get
        collector = CompanyEvidenceCollector(client=mock_client)

        def fetcher_run1(arm, limit, offset):
            if offset == 0:
                return DiscoveryPageResult(
                    rows=[{
                        "company_name": "DailyOne Inc",
                        "company_domain": "dailyone.example",
                        "company_employees_range_start": 40,
                        "company_employees_range_end": 100,
                        "contact_full_name": "Claire One",
                        "contact_job_title": "Chief Marketing Officer",
                        "linkedin_url": "https://linkedin.com/in/claire-one",
                    }],
                    leads_found=1,
                )
            return DiscoveryPageResult(rows=[], leads_found=None)

        # Run 1: target=2, only 1 lead found -> COMPLETED with shortfall=1
        p1 = ProductionLeadPipeline(
            config=PipelineRunConfig(
                target_accepted_leads=2,
                max_credits_budget=10,
                countries=["in"],
                services=["SEO"],
                mode=PipelineJobMode.PILOT.value,
                live=True,
                confirm_credits=True,
                resume_today=True,
            ),
            collector=collector,
            discovery_fetcher=fetcher_run1,
            enrichment_caller=lambda l, c: {"email": f"{l.full_name.split()[0].lower()}@daily.example", "status": "valid", "credits_spent": 1},
        )
        with patch("openoutreach.intelligence.collector.is_safe_ip", return_value=(True, "")):
            job1 = p1.run()

        self.assertEqual(job1.status, PipelineJobStatus.COMPLETED.value)
        self.assertEqual(job1.leads_accepted, 1)
        self.assertEqual(job1.checkpoint_state["daily_accepted_total"], 1)
        self.assertEqual(job1.checkpoint_state["shortfall"], 1)

        # Run 2: new country arm ("us") adds 1 more lead -> daily_accepted_total=2, shortfall=0, STOPPED_TARGET_REACHED
        def fetcher_run2(arm, limit, offset):
            if offset == 0:
                return DiscoveryPageResult(
                    rows=[{
                        "company_name": "DailyTwo Inc",
                        "company_domain": "dailytwo.example",
                        "company_employees_range_start": 60,
                        "company_employees_range_end": 120,
                        "contact_full_name": "David Two",
                        "contact_job_title": "Chief Marketing Officer",
                        "linkedin_url": "https://linkedin.com/in/david-two",
                    }],
                    leads_found=1,
                )
            return DiscoveryPageResult(rows=[], leads_found=None)

        p2 = ProductionLeadPipeline(
            config=PipelineRunConfig(
                target_accepted_leads=2,
                max_credits_budget=10,
                countries=["us"],
                services=["SEO"],
                mode=PipelineJobMode.PILOT.value,
                live=True,
                confirm_credits=True,
                resume_today=True,
            ),
            collector=collector,
            discovery_fetcher=fetcher_run2,
            enrichment_caller=lambda l, c: {"email": f"{l.full_name.split()[0].lower()}@daily.example", "status": "deliverable", "credits_spent": 1},
        )
        with patch("openoutreach.intelligence.collector.is_safe_ip", return_value=(True, "")):
            job2 = p2.run()

        self.assertEqual(job2.status, PipelineJobStatus.STOPPED_TARGET_REACHED.value)
        self.assertEqual(get_daily_accepted_count(), 2)
        self.assertEqual(job2.checkpoint_state["daily_accepted_total"], 2)
        self.assertEqual(job2.checkpoint_state["shortfall"], 0)

        # Run 3: daily target already met -> stops immediately with 0 credits spent
        p3 = ProductionLeadPipeline(
            config=PipelineRunConfig(
                target_accepted_leads=2,
                max_credits_budget=10,
                countries=["gb"],
                services=["SEO"],
                mode=PipelineJobMode.PILOT.value,
                live=True,
                confirm_credits=True,
                resume_today=True,
            ),
            discovery_fetcher=lambda *args: self.fail("Should not call discovery once daily target is met"),
            enrichment_caller=lambda *args: self.fail("Should not call enrichment once daily target is met"),
        )
        job3 = p3.run()
        self.assertEqual(job3.status, PipelineJobStatus.STOPPED_TARGET_REACHED.value)
        self.assertEqual(job3.credits_consumed, 0)

    def test_multi_contact_per_company_and_concurrent_enrichment(self):
        """Verify multiple DIRECT_BUYER contacts per company are enriched concurrently and verified cache reused."""
        from unittest.mock import MagicMock, patch
        import httpx
        from openoutreach.intelligence.collector import CompanyEvidenceCollector
        from openoutreach.intelligence.models import LeadAcceptanceStatus, OutreachLeadRecord, PipelineJobMode
        from openoutreach.intelligence.production_pipeline import (
            DiscoveryPageResult,
            PipelineRunConfig,
            ProductionLeadPipeline,
        )

        mock_client = MagicMock(spec=httpx.Client)

        def fake_get(url, **kwargs):
            resp = MagicMock()
            if url.endswith("/robots.txt"):
                resp.status_code = 200
                resp.text = "User-agent: *\nAllow: /"
                return resp
            resp.status_code = 200
            resp.url = url
            resp.headers = {"content-type": "text/html"}
            resp.text = "<html><body><p>We are migrating legacy backend systems to AWS cloud microservices.</p></body></html>"
            return resp

        mock_client.get.side_effect = fake_get
        collector = CompanyEvidenceCollector(client=mock_client)

        def multi_contact_fetcher(arm, limit, offset):
            if offset == 0:
                return DiscoveryPageResult(
                    rows=[
                        {
                            "company_name": "MultiBuyer Corp",
                            "company_domain": "multibuyer.example",
                            "company_employees_range_start": 80,
                            "company_employees_range_end": 160,
                            "contact_full_name": "Nina One",
                            "contact_job_title": "VP Engineering",
                            "linkedin_url": "https://linkedin.com/in/nina-one",
                        },
                        {
                            "company_name": "MultiBuyer Corp",
                            "company_domain": "multibuyer.example",
                            "company_employees_range_start": 80,
                            "company_employees_range_end": 160,
                            "contact_full_name": "Omar Two",
                            "contact_job_title": "Chief Technology Officer",
                            "linkedin_url": "https://linkedin.com/in/omar-two",
                        },
                    ],
                    leads_found=2,
                )
            return DiscoveryPageResult(rows=[], leads_found=None)

        enrich_calls = []

        def fake_enrich(lead, company):
            enrich_calls.append(lead.full_name)
            first = lead.full_name.split()[0].lower()
            return {"email": f"{first}@multibuyer.example", "status": "valid", "credits_spent": 1}

        p = ProductionLeadPipeline(
            config=PipelineRunConfig(
                target_accepted_leads=5,
                max_credits_budget=10,
                max_accepted_per_company=3,
                enrichment_concurrency=2,
                countries=["in"],
                services=["CUSTOM_SOFTWARE"],
                mode=PipelineJobMode.PILOT.value,
                live=True,
                confirm_credits=True,
            ),
            collector=collector,
            discovery_fetcher=multi_contact_fetcher,
            enrichment_caller=fake_enrich,
        )
        with patch("openoutreach.intelligence.collector.is_safe_ip", return_value=(True, "")):
            job = p.run()

        self.assertEqual(job.unique_companies, 1)
        self.assertEqual(job.leads_accepted, 2)
        self.assertEqual(job.credits_consumed, 2)
        self.assertEqual(len(enrich_calls), 2)
        self.assertEqual(
            OutreachLeadRecord.objects.filter(
                company_intelligence__normalized_domain="multibuyer.example",
                acceptance_status=LeadAcceptanceStatus.ACCEPTED.value,
            ).count(),
            2,
        )

    def test_unified_bettercontact_credentials_and_fail_safe(self):
        """Verify BETTERCONTACT_API_KEY, SiteConfig fallback, explicit key passing, and fail-safe."""
        import os
        from unittest.mock import MagicMock, patch
        from openoutfind.crm.models import Company, Lead
        from openoutreach.config.models import SiteConfig as OutreachSiteConfig
        from openoutreach.intelligence.models import PipelineJobMode
        from openoutreach.intelligence.production_pipeline import (
            NonRetryableAPIError,
            PipelineRunConfig,
            ProductionLeadPipeline,
            fetch_bettercontact_credit_balance,
            require_bettercontact_api_key,
            resolve_bettercontact_api_key,
        )

        # 1. Missing credentials fail loudly before any paid API call
        with patch.dict(os.environ, {"BETTERCONTACT_API_KEY": "", "OPENOUTFIND_BETTERCONTACT_API_KEY": ""}, clear=False):
            OutreachSiteConfig.objects.all().delete()
            self.assertEqual(resolve_bettercontact_api_key(), "")
            with self.assertRaises(NonRetryableAPIError):
                require_bettercontact_api_key()
            p_missing = ProductionLeadPipeline(
                config=PipelineRunConfig(mode=PipelineJobMode.PILOT.value, live=True, confirm_credits=True)
            )
            with self.assertRaises(NonRetryableAPIError):
                p_missing.run()

        # 2. Saved SiteConfig credentials work when env vars are unset
        with patch.dict(os.environ, {"BETTERCONTACT_API_KEY": "", "OPENOUTFIND_BETTERCONTACT_API_KEY": ""}, clear=False):
            cfg_row = OutreachSiteConfig.load()
            cfg_row.bettercontact_api_key = "sitecfg-secret-key"
            cfg_row.save()
            self.assertEqual(resolve_bettercontact_api_key(), "sitecfg-secret-key")
            self.assertEqual(require_bettercontact_api_key(), "sitecfg-secret-key")

        # 3. Environment variable BETTERCONTACT_API_KEY works for preflight and enrichment (explicitly passed)
        with patch.dict(os.environ, {"BETTERCONTACT_API_KEY": "env-secret-key"}, clear=False):
            self.assertEqual(resolve_bettercontact_api_key(), "env-secret-key")

            captured_keys = []

            def fake_session(api_key):
                captured_keys.append(api_key)
                sess = MagicMock()
                sess.__enter__ = MagicMock(return_value=sess)
                sess.__exit__ = MagicMock(return_value=False)
                return sess

            with patch("openoutfind.enrichment.bettercontact._session", side_effect=fake_session), \
                 patch("openoutfind.enrichment.bettercontact._request") as mock_req, \
                 patch("openoutfind.enrichment.bettercontact._submit", return_value="req-123"):
                mock_resp = MagicMock()
                mock_resp.json.return_value = {"credits_left": "420.0"}
                mock_req.return_value = mock_resp

                bal = fetch_bettercontact_credit_balance(require_bettercontact_api_key())
                self.assertEqual(bal, 420)
                self.assertEqual(captured_keys[-1], "env-secret-key")

                # Enrichment also uses env-secret-key via _session(api_key) without calling _require_key()
                mock_poll_resp = MagicMock()
                mock_poll_resp.json.return_value = {
                    "status": "terminated",
                    "data": [{
                        "contact_email_address": "jane@envco.example",
                        "contact_email_address_status": "valid",
                        "contact_first_name": "Jane",
                        "contact_last_name": "Doe",
                    }],
                }
                mock_req.return_value = mock_poll_resp

                comp = Company.objects.create(key="envco.example", name="EnvCo", domain="envco.example")
                lead = Lead.objects.create(profile_url="https://linkedin.com/in/jane-env", full_name="Jane Doe", company=comp)
                pipeline = ProductionLeadPipeline()
                res = pipeline._default_live_enrich(lead, comp)
                self.assertEqual(res["email"], "jane@envco.example")
                self.assertEqual(res["status"], "valid")
                self.assertEqual(captured_keys[-1], "env-secret-key")

    def test_multiline_html_body_excerpt_extraction(self):
        """Verify TextExtractor + extract_informative_excerpts preserves multi-paragraph body text."""
        from openoutreach.intelligence.collector import TextExtractor, extract_informative_excerpts

        html = (
            "<html><head><title>TestCo</title></head><body>"
            "<div>First short nav</div>"
            "<p>TestCo is currently executing an AWS cloud migration for all core banking workloads.</p>"
            "<p>Our engineering team is also modernizing legacy ERP integrations with custom backend APIs.</p>"
            "</body></html>"
        )
        parser = TextExtractor()
        parser.feed(html)
        excerpts = extract_informative_excerpts(parser.get_text(), max_excerpts=3)
        self.assertEqual(len(excerpts), 2)
        self.assertTrue(any("AWS cloud migration" in e for e in excerpts))
        self.assertTrue(any("legacy ERP integrations" in e for e in excerpts))

    def test_discovery_only_100_unique_companies_across_7_countries_and_9_services(self):
        """Validate mocked discovery-only run reaches 100 unique companies across 7 countries & 9 services."""
        from openoutreach.intelligence.models import (
            CompanyIntelligenceRecord,
            OutreachLeadRecord,
            PipelineJobMode,
            PipelineJobStatus,
            TecThaService,
        )
        from openoutreach.intelligence.production_pipeline import (
            DiscoveryPageResult,
            PipelineRunConfig,
            ProductionLeadPipeline,
        )

        counter = {"idx": 0}

        def mocked_multi_country_discovery(arm, limit, offset):
            rows = []
            # Return 2 unique companies per arm page + 1 domain-variant duplicate of company #1
            for _ in range(2):
                counter["idx"] += 1
                i = counter["idx"]
                rows.append({
                    "company_name": f"GlobalCo {i} ({arm.country_code})",
                    "company_domain": f"https://www.globalco-{i}.example/home" if i % 2 == 0 else f"globalco-{i}.example",
                    "company_employees_range_start": 50,
                    "company_employees_range_end": 200,
                    "company_industry": arm.industry_tag,
                    "contact_full_name": f"Exec {i}",
                    "contact_job_title": arm.natural_title,
                    "linkedin_url": f"https://linkedin.com/in/exec-{i}",
                })
            # Inject a cross-variant duplicate of company #1 with different casing/www/name
            rows.append({
                "company_name": "GlobalCo 1 Inc.",
                "company_domain": "www.globalco-1.example",
                "company_employees_range_start": 50,
                "company_employees_range_end": 200,
                "contact_full_name": "Exec 1",
                "contact_job_title": arm.natural_title,
                "linkedin_url": "https://linkedin.com/in/exec-1",
            })
            return DiscoveryPageResult(rows=rows, leads_found=10)

        cfg = PipelineRunConfig(
            discovery_only=True,
            target_unique_companies=100,
            discovery_limit_per_arm=3,
            max_pages_per_arm=2,
            mode=PipelineJobMode.DRY_RUN.value,
        )
        pipeline = ProductionLeadPipeline(
            config=cfg,
            discovery_fetcher=mocked_multi_country_discovery,
            enrichment_caller=lambda *args: self.fail("Discovery-only must NEVER call enrichment"),
        )
        job = pipeline.run()

        self.assertEqual(job.status, PipelineJobStatus.STOPPED_TARGET_REACHED.value)
        self.assertGreaterEqual(job.unique_companies, 100)
        self.assertGreater(job.companies_discovered, job.unique_companies)
        self.assertEqual(job.credits_consumed, 0)
        self.assertEqual(job.emails_verified, 0)
        self.assertEqual(job.leads_accepted, 0)
        self.assertEqual(OutreachLeadRecord.objects.count(), 0)

        cp = job.checkpoint_state
        self.assertGreater(cp["duplicates_skipped"], 0)
        self.assertGreater(cp["pages_fetched"], 0)
        self.assertEqual(cp["shortfall"], 0)

        # Verify all 7 countries and all 9 services yielded companies
        self.assertEqual(set(job.country_yield.keys()), {"in", "us", "gb", "ca", "au", "sg", "ae"})
        self.assertEqual(set(job.service_yield.keys()), set(TecThaService.values))

        # Verify normalized domain deduplication preserved provenance
        rec1 = CompanyIntelligenceRecord.objects.get(normalized_domain="globalco-1.example")
        self.assertTrue(rec1.discovery_source)
        self.assertTrue(rec1.industry)


class SalesPlatformTests(TestCase):
    """Tests for AI Email Outreach, Cold Calling Copilot, Follow-Ups, and SaaS UI."""

    def _seed_accepted_lead(self):
        from django.utils import timezone
        from openoutfind.crm.models import Company, Lead
        from openoutreach.intelligence.models import (
            CompanyIntelligenceRecord,
            EmailVerificationStatus,
            LeadAcceptanceStatus,
            LeadEvidence,
            OutreachLeadRecord,
        )

        comp = Company.objects.create(
            key="cloudbank.example",
            name="CloudBank Corp",
            domain="cloudbank.example",
            employees_min=100,
            employees_max=250,
        )
        LeadEvidence.objects.create(
            company=comp,
            source_url="https://cloudbank.example/news",
            excerpt="CloudBank is migrating core banking workloads to AWS cloud microservices.",
        )
        intel = CompanyIntelligenceRecord.objects.create(
            company=comp,
            normalized_domain="cloudbank.example",
            normalized_name="cloudbank corp",
            headcount_display="100-250 employees",
            industry="Financial Services & FinTech",
            matched_services=["CLOUD_APPS"],
            qualification_status="QUALIFIED",
            decision_rationale="Qualified on AWS cloud migration evidence.",
        )
        lead = Lead.objects.create(
            profile_url="https://linkedin.com/in/asha-cloudbank",
            full_name="Asha Nair",
            first_name="Asha",
            last_name="Nair",
            job_title="Cloud Architect",
            email="asha@cloudbank.example",
            company=comp,
        )
        outreach = OutreachLeadRecord.objects.create(
            lead=lead,
            company_intelligence=intel,
            role_relevance="DIRECT_BUYER",
            matched_services=["CLOUD_APPS"],
            source_url="https://linkedin.com/in/asha-cloudbank",
            email_verification_status=EmailVerificationStatus.VERIFIED.value,
            provider_email_status="valid",
            acceptance_status=LeadAcceptanceStatus.ACCEPTED.value,
            outreach_rationale="Asha Nair (Cloud Architect) aligned with CLOUD_APPS.",
            accepted_at=timezone.now(),
        )
        return comp, lead, outreach

    def test_email_outreach_approval_suppression_and_duplicate_prevention(self):
        """Verify drafting, editing, explicit approval gate, duplicate block, and suppression."""
        from openoutreach.intelligence.email_outreach import (
            EmailProviderAdapter,
            EmailSendResult,
            OutreachApprovalError,
            approve_email_draft,
            generate_personalized_email_draft,
            send_approved_email_draft,
            suppress_email,
            update_email_draft,
        )
        from openoutreach.intelligence.models import (
            EmailDraftStatus,
            FollowUpTask,
            FollowUpTaskStatus,
            OutreachEmailDraft,
        )

        _, _, outreach = self._seed_accepted_lead()

        draft = generate_personalized_email_draft(outreach, followup_days=3)
        self.assertEqual(draft.approval_status, EmailDraftStatus.DRAFT.value)
        self.assertIn("cloudbank.example/news", draft.evidence_summary)

        # Unapproved draft MUST NOT send
        with self.assertRaises(OutreachApprovalError):
            send_approved_email_draft(draft)

        # Edit and approve
        update_email_draft(draft, "Cloud migration at CloudBank", "Hi Asha, saw your AWS migration.")
        approve_email_draft(draft, reviewer_name="sdr_lead")
        self.assertEqual(draft.approval_status, EmailDraftStatus.APPROVED.value)

        sent_calls = []

        def fake_sender(to_email, subject, body):
            sent_calls.append((to_email, subject))
            return EmailSendResult(success=True, provider_name="MOCK_SMTP", message_id="msg-001")

        send_approved_email_draft(draft, adapter=EmailProviderAdapter(custom_sender=fake_sender))
        self.assertEqual(draft.approval_status, EmailDraftStatus.SENT.value)
        self.assertEqual(draft.provider_message_id, "msg-001")
        self.assertEqual(len(sent_calls), 1)
        self.assertEqual(FollowUpTask.objects.filter(status=FollowUpTaskStatus.OPEN.value).count(), 1)

        # Duplicate-send prevention: a second approved draft for same lead+email is blocked
        draft2 = generate_personalized_email_draft(outreach)
        approve_email_draft(draft2)
        with self.assertRaises(OutreachApprovalError):
            send_approved_email_draft(draft2, adapter=EmailProviderAdapter(custom_sender=fake_sender))
        self.assertEqual(len(sent_calls), 1)

        # Suppression cancels open drafts/tasks and blocks new drafts
        suppress_email("asha@cloudbank.example", reason="Unsubscribed")
        draft2.refresh_from_db()
        self.assertEqual(draft2.approval_status, EmailDraftStatus.CANCELLED.value)
        self.assertEqual(FollowUpTask.objects.filter(status=FollowUpTaskStatus.OPEN.value).count(), 0)
        with self.assertRaises(OutreachApprovalError):
            generate_personalized_email_draft(outreach)

    def test_calling_copilot_followup_and_timeline(self):
        """Verify call brief generation, outcome logging, task creation, and unified timeline."""
        from openoutreach.intelligence.calling_copilot import (
            generate_call_brief,
            get_lead_activity_timeline,
            record_call_outcome,
        )
        from openoutreach.intelligence.models import CallOutcome, FollowUpTask, FollowUpTaskStatus

        _, lead, outreach = self._seed_accepted_lead()

        brief = generate_call_brief(outreach)
        self.assertIn("cloudbank.example/news", brief.reason_for_calling)
        self.assertGreater(brief.priority_score, 0)
        self.assertTrue(len(brief.discovery_questions) >= 1)
        self.assertTrue(len(brief.objection_handlers) >= 1)

        record_call_outcome(brief, outcome=CallOutcome.INTERESTED.value, call_notes="Requested architecture deck.")
        self.assertEqual(brief.outcome, CallOutcome.INTERESTED.value)
        self.assertIsNotNone(brief.called_at)
        self.assertEqual(FollowUpTask.objects.filter(lead=lead, status=FollowUpTaskStatus.OPEN.value).count(), 1)

        timeline = get_lead_activity_timeline(lead)
        kinds = {ev["kind"] for ev in timeline}
        self.assertIn("EVIDENCE", kinds)
        self.assertIn("CALL", kinds)
        self.assertIn("FOLLOWUP_TASK", kinds)
        self.assertIn("AUDIT", kinds)

    def test_saas_ui_all_10_routes_and_secret_masking(self):
        """Verify all 10 SaaS UI pages render HTTP 200 with real DB data and mask secrets."""
        import os
        from unittest.mock import patch
        from django.test import Client

        _, lead, outreach = self._seed_accepted_lead()
        client = Client()

        routes = [
            "/", "/discovery/", "/research/", "/leads/", f"/leads/{lead.pk}/timeline/",
            "/decision-makers/", "/outreach/", "/calling/", "/followups/", "/audit/", "/settings/",
        ]
        with patch.dict(os.environ, {"BETTERCONTACT_API_KEY": "super-secret-live-key-999"}, clear=False):
            for r in routes:
                resp = client.get(r)
                self.assertEqual(resp.status_code, 200, f"Route {r} returned {resp.status_code}")
                self.assertNotIn(b"super-secret-live-key-999", resp.content)

        # Exercise UI POST actions: generate -> approve -> send (DRY_RUN_LOG)
        r_gen = client.post("/outreach/", {"action": "generate_draft", "outreach_lead_id": outreach.pk})
        self.assertEqual(r_gen.status_code, 200)
        from openoutreach.intelligence.models import EmailDraftStatus, OutreachEmailDraft
        draft = OutreachEmailDraft.objects.first()
        self.assertIsNotNone(draft)
        client.post("/outreach/", {"action": "approve_draft", "draft_id": draft.pk})
        client.post("/outreach/", {"action": "send_draft", "draft_id": draft.pk})
        draft.refresh_from_db()
        self.assertEqual(draft.approval_status, EmailDraftStatus.SENT.value)
        self.assertEqual(draft.provider_name, "DRY_RUN_LOG")











