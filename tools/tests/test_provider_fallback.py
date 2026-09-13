"""provider_fallback.py: what happens after a Claude/Codex call fails
with a capacity-related classification (see failure_classify.py).

No AI is called anywhere in this module or these tests -- decide() is a
pure function over already-known facts (failure category, risk,
run metadata, preflight signals).
"""
from __future__ import annotations

import os
import sys
import unittest
from dataclasses import dataclass
from typing import Optional

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from agent_flow import failure_classify, preflight, provider_fallback  # noqa: E402


@dataclass
class FakeReq:
    design_status: Optional[str] = "confirmed"


class SafeFallbackTests(unittest.TestCase):
    def test_claude_quota_exhausted_falls_back_to_codex_for_low_risk(self):
        decision = provider_fallback.decide(
            category=failure_classify.PROVIDER_QUOTA_EXHAUSTED, failed_provider="claude",
            risk=preflight.RISK_LOW, meta={}, req=FakeReq(),
        )
        self.assertEqual(decision.action, provider_fallback.FALLBACK)
        self.assertEqual(decision.target_provider, "codex")

    def test_codex_quota_exhausted_falls_back_to_claude_for_medium_risk(self):
        decision = provider_fallback.decide(
            category=failure_classify.PROVIDER_QUOTA_EXHAUSTED, failed_provider="codex",
            risk=preflight.RISK_MEDIUM, meta={}, req=FakeReq(),
        )
        self.assertEqual(decision.action, provider_fallback.FALLBACK)
        self.assertEqual(decision.target_provider, "claude")

    def test_rate_limit_also_eligible_for_fallback(self):
        decision = provider_fallback.decide(
            category=failure_classify.RATE_LIMIT, failed_provider="claude",
            risk=preflight.RISK_LOW, meta={}, req=FakeReq(),
        )
        self.assertEqual(decision.action, provider_fallback.FALLBACK)


class UnsafeFallbackRejectionTests(unittest.TestCase):
    def test_high_risk_never_falls_back_pauses_instead(self):
        decision = provider_fallback.decide(
            category=failure_classify.PROVIDER_QUOTA_EXHAUSTED, failed_provider="claude",
            risk=preflight.RISK_HIGH, meta={}, req=FakeReq(),
        )
        self.assertEqual(decision.action, provider_fallback.PAUSE)

    def test_human_required_run_never_falls_back(self):
        decision = provider_fallback.decide(
            category=failure_classify.PROVIDER_QUOTA_EXHAUSTED, failed_provider="claude",
            risk=preflight.RISK_LOW, meta={"executor": "HUMAN_REQUIRED"}, req=FakeReq(),
        )
        self.assertEqual(decision.action, provider_fallback.PAUSE)
        self.assertIn("HUMAN_REQUIRED", decision.reason)

    def test_external_change_detected_never_falls_back(self):
        decision = provider_fallback.decide(
            category=failure_classify.PROVIDER_QUOTA_EXHAUSTED, failed_provider="claude",
            risk=preflight.RISK_LOW, meta={"external_change_detected": True}, req=FakeReq(),
        )
        self.assertEqual(decision.action, provider_fallback.PAUSE)

    def test_unconfirmed_design_status_never_falls_back(self):
        decision = provider_fallback.decide(
            category=failure_classify.PROVIDER_QUOTA_EXHAUSTED, failed_provider="claude",
            risk=preflight.RISK_LOW, meta={}, req=FakeReq(design_status="unclear"),
        )
        self.assertEqual(decision.action, provider_fallback.PAUSE)

    def test_canonical_spec_conflict_signal_never_falls_back(self):
        decision = provider_fallback.decide(
            category=failure_classify.PROVIDER_QUOTA_EXHAUSTED, failed_provider="claude",
            risk=preflight.RISK_LOW, meta={}, req=FakeReq(),
            preflight_signals=["R09b_spec_edit"],
        )
        self.assertEqual(decision.action, provider_fallback.PAUSE)

    def test_both_providers_already_exhausted_pauses_not_ping_pongs(self):
        decision = provider_fallback.decide(
            category=failure_classify.PROVIDER_QUOTA_EXHAUSTED, failed_provider="claude",
            risk=preflight.RISK_LOW, meta={}, req=FakeReq(),
            other_provider_known_exhausted=True,
        )
        self.assertEqual(decision.action, provider_fallback.PAUSE)

    def test_fallback_already_used_once_this_run_pauses_instead_of_a_second_switch(self):
        decision = provider_fallback.decide(
            category=failure_classify.PROVIDER_QUOTA_EXHAUSTED, failed_provider="codex",
            risk=preflight.RISK_LOW, meta={}, req=FakeReq(),
            fallback_count_so_far=1,
        )
        self.assertEqual(decision.action, provider_fallback.PAUSE)


class NonCapacityCategoriesAlwaysStopTests(unittest.TestCase):
    def test_context_limit_stops_never_falls_back_or_pauses(self):
        decision = provider_fallback.decide(
            category=failure_classify.CONTEXT_LIMIT, failed_provider="codex",
            risk=preflight.RISK_LOW, meta={}, req=FakeReq(),
        )
        self.assertEqual(decision.action, provider_fallback.STOP)

    def test_invocation_failed_stops_never_falls_back_or_pauses(self):
        decision = provider_fallback.decide(
            category=failure_classify.INVOCATION_FAILED, failed_provider="codex",
            risk=preflight.RISK_LOW, meta={}, req=FakeReq(),
        )
        self.assertEqual(decision.action, provider_fallback.STOP)

    def test_non_capacity_categories_ignore_risk_and_meta_entirely(self):
        # Even a HIGH-risk / HUMAN_REQUIRED run should still just STOP for
        # a non-capacity failure -- there is nothing for provider_fallback
        # to decide here.
        decision = provider_fallback.decide(
            category=failure_classify.INVOCATION_FAILED, failed_provider="claude",
            risk=preflight.RISK_HIGH, meta={"executor": "HUMAN_REQUIRED"}, req=FakeReq(),
        )
        self.assertEqual(decision.action, provider_fallback.STOP)


if __name__ == "__main__":
    unittest.main()
