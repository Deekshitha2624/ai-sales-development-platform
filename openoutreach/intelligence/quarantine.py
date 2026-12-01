# openoutreach/intelligence/quarantine.py
"""Human Approval, Audit and Quarantine Gate.

Guarantees that REVIEW and REJECTED leads are structurally blocked from:
1. Email enrichment (BetterContact credit spending)
2. Lead export (CSV / stdout JSON lines)
3. Email generation
4. Email sending

Preserves the existing meaning of Lead.marked and Deal state machine without side-effects.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Sequence

from django.db import transaction
from django.utils import timezone

from openoutfind.crm.models import Deal, DealState, Outcome, Lead
from openoutreach.intelligence.models import (
    ApprovalStatus,
    IntelligenceAssessment,
    OverallVerdict,
)

logger = logging.getLogger(__name__)

# Prefix markers used to store snapshots of original Deal state inside reason
QUARANTINE_TAG_PREFIX = "[INTELLIGENCE_QUARANTINE:"
QUARANTINE_TAG_PATTERN = re.compile(r"\[INTELLIGENCE_QUARANTINE:state=([^:;]+);outcome=([^:;]*);reason=([^\]]*)\]\s*")


class QuarantineError(Exception):
    """Raised when quarantine or unquarantine operation encounters an error."""
    pass


class QuarantineGate:
    """Controls reversible transitions between Intelligence Assessment and OpenOutreach Deal Pipeline."""

    @staticmethod
    def get_pending_review_assessments():
        """Return all assessments requiring human evaluation."""
        return (
            IntelligenceAssessment.objects.filter(
                human_approval_status=ApprovalStatus.PENDING_REVIEW.value,
                overall_verdict=OverallVerdict.REVIEW.value,
            )
            .select_related("lead", "lead__company")
            .prefetch_related("evidence_items")
            .order_by("-assessment_timestamp")
        )

    @classmethod
    @transaction.atomic
    def quarantine_lead_and_deals(
        cls,
        assessment: IntelligenceAssessment,
        reason: str = "Quarantined pending human review",
    ) -> dict[str, int]:
        """Immediately isolate an existing Lead and all its Deals when receiving REVIEW or pending assessment.
        
        REVERSIBLE QUARANTINE GUARANTEE:
        - The original Deal state and outcome are preserved in an encoded snapshot inside deal.reason.
        - To exclude the deal from openoutfind ranking (ready_pool), enrichment (lookup.buy_address),
          and export (export.lead_records), deal.state is parked at FAILED with an explicit quarantine indicator.
        - Neither the lead nor the deal is treated as an actual rejection: the previous state/outcome is
          fully preserved and can be cleanly restored on approval.
        - Idempotent: Repeated calls do NOT overwrite the original pre-quarantine state snapshot.
        - OpenOutsend Deals: Enrolled deals have their original stop/start_at preserved in deal.fields['quarantine_snapshot'],
          and deal.stop is set to True to prevent message sending.
        """
        lead = assessment.lead
        stats = {"find_deals_quarantined": 0, "send_deals_stopped": 0}

        try:
            # 1. Neutralize openoutfind Deals
            for deal in Deal.objects.filter(lead=lead):
                # Check if already quarantined to prevent double-wrapping and loss of original state
                match = QUARANTINE_TAG_PATTERN.search(deal.reason)
                if match:
                    logger.debug("Deal#%s for Lead#%s is already in quarantine snapshot.", deal.pk, lead.pk)
                    stats["find_deals_quarantined"] += 1
                    continue

                original_state = deal.state
                original_outcome = deal.outcome or ""
                original_clean_reason = deal.reason.strip()

                snapshot_tag = (
                    f"{QUARANTINE_TAG_PREFIX}state={original_state};"
                    f"outcome={original_outcome};"
                    f"reason={original_clean_reason}]"
                )

                deal.state = DealState.FAILED
                deal.outcome = Outcome.WRONG_FIT
                deal.reason = f"{snapshot_tag} [QUARANTINE_ACTIVE] {reason} — {original_clean_reason}"
                deal.save(update_fields=["state", "outcome", "reason", "update_date"])
                stats["find_deals_quarantined"] += 1
                logger.info("Reversibly quarantined Deal#%s for Lead#%s (preserved original state: %s, outcome: %s)",
                            deal.pk, lead.pk, original_state, original_outcome)

            # 2. Neutralize openoutsend Deals if any exist
            try:
                from openoutsend.leads.models import Deal as SendDeal
                for sdeal in SendDeal.objects.filter(lead__lead_id=str(lead.pk)):
                    fields = sdeal.fields or {}
                    if "quarantine_snapshot" in fields:
                        logger.debug("SendDeal#%s is already stopped in quarantine snapshot.", sdeal.pk)
                        stats["send_deals_stopped"] += 1
                        continue

                    # Preserve previous stop and state details
                    fields["quarantine_snapshot"] = {
                        "previous_stop": bool(sdeal.stop),
                        "previous_start_at": sdeal.start_at.isoformat() if sdeal.start_at else None,
                        "quarantined_at": timezone.now().isoformat(),
                        "quarantine_reason": reason,
                    }
                    sdeal.fields = fields
                    sdeal.stop = True
                    sdeal.save(update_fields=["fields", "stop", "updated_at"])
                    stats["send_deals_stopped"] += 1
                    logger.info("Reversibly stopped OpenOutsend Deal#%s for Lead#%s", sdeal.pk, lead.pk)
            except ImportError as ie:
                logger.info("OpenOutsend is not installed or available: %s", ie)
            except Exception as se:
                logger.error("Failed to quarantine openoutsend deal for Lead#%s: %s", lead.pk, se)
                raise QuarantineError(f"OpenOutsend deal quarantine failed for Lead#{lead.pk}: {se}") from se

        except Exception as e:
            if not isinstance(e, QuarantineError):
                logger.error("Quarantine operation failed for Lead#%s: %s", lead.pk, e)
                raise QuarantineError(f"Quarantine failed for Lead#{lead.pk}: {e}") from e
            raise

        return stats

    @staticmethod
    def is_lead_quarantined(lead: Lead) -> bool:
        """Check whether a lead is currently quarantined from outreach and enrichment."""
        latest_assessment = lead.assessments.order_by("-assessment_timestamp").first()
        if latest_assessment:
            if latest_assessment.human_approval_status in (
                ApprovalStatus.PENDING_REVIEW.value,
                ApprovalStatus.REJECTED.value,
            ):
                return True
            if latest_assessment.overall_verdict == OverallVerdict.REVIEW.value:
                return True

        has_active_deal = Deal.objects.filter(
            lead=lead,
            state__in=[DealState.QUALIFIED, DealState.READY_TO_FIND_EMAIL, DealState.RESOLVED],
        ).exclude(outcome=Outcome.WRONG_FIT).exists()
        return not has_active_deal

    @classmethod
    @transaction.atomic
    def approve_lead_for_pipeline(
        cls,
        assessment: IntelligenceAssessment,
        reviewer_name: str,
        reviewer_notes: str = "",
    ) -> Deal:
        """Approve a quarantined or reviewed lead and safely restore its pre-quarantine state or promote it.
        
        RESTORATION LOGIC:
        1. If a Deal existed and held a pre-quarantine snapshot, its original state, outcome, and
           unmutilated reason are restored cleanly.
        2. If the original state was FAILED, it is promoted to QUALIFIED because the human reviewer approved it.
        3. If no Deal existed previously, a fresh Deal is created with state=QUALIFIED.
        4. OpenOutsend Deals: If stopped by quarantine, their previous stop flag and schedule are reactivated.
        """
        lead = assessment.lead
        assessment.human_approval_status = ApprovalStatus.APPROVED.value
        assessment.reviewer = reviewer_name
        assessment.reviewer_decision = "APPROVED_FIT"
        assessment.reviewer_notes = reviewer_notes
        assessment.reviewed_at = timezone.now()
        assessment.save(update_fields=[
            "human_approval_status", "reviewer", "reviewer_decision",
            "reviewer_notes", "reviewed_at"
        ])

        deal = Deal.objects.filter(lead=lead).first()
        base_approval_reason = (
            f"[Intelligence Approved: {assessment.overall_verdict}] "
            f"Services: {', '.join(assessment.matched_services) or 'None'}. "
            f"{assessment.icp_fit_rationale}"
        )

        if deal:
            match = QUARANTINE_TAG_PATTERN.search(deal.reason)
            if match:
                original_state, original_outcome, original_reason = match.groups()
                # If original state was not FAILED, restore it; otherwise elevate to QUALIFIED
                target_state = original_state if original_state != DealState.FAILED else DealState.QUALIFIED
                target_outcome = original_outcome if original_state != DealState.FAILED else ""
                clean_reason = original_reason.strip()
                deal.state = target_state
                deal.outcome = target_outcome
                deal.reason = f"{base_approval_reason} — {clean_reason}" if clean_reason else base_approval_reason
                deal.save(update_fields=["state", "outcome", "reason", "update_date"])
                logger.info("Restored Deal#%s from quarantine snapshot: state=%s, outcome=%s",
                            deal.pk, target_state, target_outcome)
            else:
                deal.state = DealState.QUALIFIED
                deal.outcome = ""
                deal.reason = base_approval_reason
                deal.save(update_fields=["state", "outcome", "reason", "update_date"])
                logger.info("Promoted Deal#%s to QUALIFIED.", deal.pk)
        else:
            deal = Deal.objects.create(
                lead=lead,
                state=DealState.QUALIFIED,
                outcome="",
                reason=base_approval_reason,
            )
            logger.info("Created new QUALIFIED Deal#%s for Lead#%s.", deal.pk, lead.pk)

        # Reactivate openoutsend Deals if previously quarantined
        try:
            from openoutsend.leads.models import Deal as SendDeal
            for sdeal in SendDeal.objects.filter(lead__lead_id=str(lead.pk)):
                fields = sdeal.fields or {}
                if "quarantine_snapshot" in fields:
                    snapshot = fields.pop("quarantine_snapshot")
                    sdeal.stop = snapshot.get("previous_stop", False)
                    sdeal.fields = fields
                    sdeal.save(update_fields=["fields", "stop", "updated_at"])
                    logger.info("Reactivated OpenOutsend Deal#%s (restored stop=%s)", sdeal.pk, sdeal.stop)
        except ImportError as ie:
            logger.info("OpenOutsend not available: %s", ie)
        except Exception as se:
            logger.error("Failed to reactivate OpenOutsend deal for Lead#%s: %s", lead.pk, se)
            raise QuarantineError(f"OpenOutsend deal reactivation failed for Lead#{lead.pk}: {se}") from se

        logger.info("Lead#%s approved by %s. Active Deal#%s [state=%s].",
                    lead.pk, reviewer_name, deal.pk, deal.state)
        return deal

    @classmethod
    @transaction.atomic
    def reject_lead_from_pipeline(
        cls,
        assessment: IntelligenceAssessment,
        reviewer_name: str,
        reviewer_notes: str = "",
    ) -> Deal:
        """Reject a lead from pipeline, setting FAILED / WRONG_FIT permanently."""
        lead = assessment.lead
        assessment.human_approval_status = ApprovalStatus.REJECTED.value
        assessment.reviewer = reviewer_name
        assessment.reviewer_decision = "REJECTED_NO_FIT"
        assessment.reviewer_notes = reviewer_notes
        assessment.reviewed_at = timezone.now()
        assessment.save(update_fields=[
            "human_approval_status", "reviewer", "reviewer_decision",
            "reviewer_notes", "reviewed_at"
        ])

        deal = Deal.objects.filter(lead=lead).first()
        reason_text = f"[Rejected by {reviewer_name}] {reviewer_notes or assessment.icp_fit_rationale}"

        if deal:
            # Strip any remaining quarantine tag
            clean_reason = QUARANTINE_TAG_PATTERN.sub("", deal.reason).strip()
            deal.state = DealState.FAILED
            deal.outcome = Outcome.WRONG_FIT
            deal.reason = f"{reason_text} — {clean_reason}" if clean_reason else reason_text
            deal.save(update_fields=["state", "outcome", "reason", "update_date"])
        else:
            deal = Deal.objects.create(
                lead=lead,
                state=DealState.FAILED,
                outcome=Outcome.WRONG_FIT,
                reason=reason_text,
            )

        # Permanently stop OpenOutsend deals if any exist
        try:
            from openoutsend.leads.models import Deal as SendDeal
            for sdeal in SendDeal.objects.filter(lead__lead_id=str(lead.pk)):
                sdeal.stop = True
                sdeal.save(update_fields=["stop", "updated_at"])
        except ImportError:
            pass
        except Exception as se:
            logger.error("Failed to stop OpenOutsend deal on rejection: %s", se)
            raise QuarantineError(f"OpenOutsend deal stop on rejection failed: {se}") from se

        logger.info("Lead#%s rejected by %s. Marked Deal#%s [FAILED/WRONG_FIT].",
                    lead.pk, reviewer_name, deal.pk)
        return deal
