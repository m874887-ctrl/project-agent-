"""routing.py: deterministic (no-LLM) Codex-first executor selection.

Pins the exact policy examples given for v0.11: HIGH always claude
regardless of budget_hint; LOW always codex (the "Claude calls = 0"
acceptance criterion); MEDIUM defaults to codex, flipping to claude only
when codex is explicitly constrained (budget_hint="low") and claude has
real headroom -- never merely because a hint is "unknown".
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from agent_flow import preflight, routing  # noqa: E402


def _config(claude_hint="unknown", codex_hint="unknown"):
    return {
        "providers": {
            "claude": {"budget_hint": claude_hint},
            "codex": {"budget_hint": codex_hint},
        }
    }


class HighRiskAlwaysClaudeTests(unittest.TestCase):
    def test_high_risk_uses_claude_with_default_unknown_hints(self):
        decision = routing.select_executor(preflight.RISK_HIGH, _config())
        self.assertEqual(decision.provider, "claude")

    def test_high_risk_uses_claude_even_when_codex_has_high_budget_and_claude_is_low(self):
        # The explicit "never demote HIGH for cost reasons" requirement.
        decision = routing.select_executor(preflight.RISK_HIGH, _config(claude_hint="low", codex_hint="high"))
        self.assertEqual(decision.provider, "claude")


class LowRiskAlwaysCodexTests(unittest.TestCase):
    def test_low_risk_uses_codex_with_default_unknown_hints(self):
        decision = routing.select_executor(preflight.RISK_LOW, _config())
        self.assertEqual(decision.provider, "codex")

    def test_low_risk_uses_codex_even_when_codex_budget_is_low(self):
        # LOW's whole point is a Claude-call-free path -- must not fall
        # back to Claude just because codex_hint says "low".
        decision = routing.select_executor(preflight.RISK_LOW, _config(claude_hint="high", codex_hint="low"))
        self.assertEqual(decision.provider, "codex")

    def test_low_risk_uses_codex_even_when_claude_budget_is_high(self):
        decision = routing.select_executor(preflight.RISK_LOW, _config(claude_hint="high", codex_hint="unknown"))
        self.assertEqual(decision.provider, "codex")


class MediumRiskBudgetHintTests(unittest.TestCase):
    def test_medium_defaults_to_codex_with_unknown_hints(self):
        decision = routing.select_executor(preflight.RISK_MEDIUM, _config())
        self.assertEqual(decision.provider, "codex")

    def test_medium_prefers_codex_when_claude_is_constrained_and_codex_has_headroom(self):
        # "claude=LOW, codex=HIGH -> MEDIUMもCodexを優先"
        decision = routing.select_executor(preflight.RISK_MEDIUM, _config(claude_hint="low", codex_hint="high"))
        self.assertEqual(decision.provider, "codex")

    def test_medium_switches_to_claude_when_codex_is_constrained_and_claude_has_headroom(self):
        # "codex=LOW, claude=HIGH -> riskに応じClaude利用を許可"
        decision = routing.select_executor(preflight.RISK_MEDIUM, _config(claude_hint="high", codex_hint="low"))
        self.assertEqual(decision.provider, "claude")

    def test_medium_switches_to_claude_when_codex_low_and_claude_medium(self):
        decision = routing.select_executor(preflight.RISK_MEDIUM, _config(claude_hint="medium", codex_hint="low"))
        self.assertEqual(decision.provider, "claude")

    def test_unknown_codex_budget_is_never_treated_as_low(self):
        # codex_hint="unknown" (unset) must not behave like "low".
        decision = routing.select_executor(preflight.RISK_MEDIUM, _config(claude_hint="high", codex_hint="unknown"))
        self.assertEqual(decision.provider, "codex")

    def test_both_low_stays_on_codex_default_since_claude_has_no_headroom_either(self):
        decision = routing.select_executor(preflight.RISK_MEDIUM, _config(claude_hint="low", codex_hint="low"))
        self.assertEqual(decision.provider, "codex")

    def test_decision_carries_risk_and_both_hints_for_metadata_recording(self):
        decision = routing.select_executor(preflight.RISK_MEDIUM, _config(claude_hint="medium", codex_hint="high"))
        self.assertEqual(decision.risk, preflight.RISK_MEDIUM)
        self.assertEqual(decision.claude_budget_hint, "medium")
        self.assertEqual(decision.codex_budget_hint, "high")
        self.assertTrue(decision.reason)
        d = decision.to_dict()
        self.assertEqual(d["provider"], "codex")


class RoutingDecisionMetadataTests(unittest.TestCase):
    def test_low_risk_with_high_codex_hint_preserves_decision_metadata(self):
        decision = routing.select_executor(preflight.RISK_LOW, _config(codex_hint="high"))
        self.assertEqual(decision.provider, routing.PROVIDER_CODEX)
        self.assertEqual(decision.risk, preflight.RISK_LOW)
        self.assertEqual(decision.codex_budget_hint, "high")

    def test_high_risk_with_low_claude_hint_preserves_decision_metadata(self):
        decision = routing.select_executor(preflight.RISK_HIGH, _config(claude_hint="low"))
        self.assertEqual(decision.provider, routing.PROVIDER_CLAUDE)
        self.assertEqual(decision.risk, preflight.RISK_HIGH)
        self.assertEqual(decision.claude_budget_hint, "low")


class SelectExecutorEdgeCaseRegressionTests(unittest.TestCase):
    def test_low_risk_with_both_hints_unknown_uses_codex(self):
        decision = routing.select_executor(
            preflight.RISK_LOW,
            _config(claude_hint="unknown", codex_hint="unknown"),
        )
        self.assertEqual(decision.provider, routing.PROVIDER_CODEX)

    def test_high_risk_with_both_hints_high_uses_claude(self):
        decision = routing.select_executor(
            preflight.RISK_HIGH,
            _config(claude_hint="high", codex_hint="high"),
        )
        self.assertEqual(decision.provider, routing.PROVIDER_CLAUDE)

    def test_medium_risk_with_both_hints_high_uses_codex(self):
        decision = routing.select_executor(
            preflight.RISK_MEDIUM,
            _config(claude_hint="high", codex_hint="high"),
        )
        self.assertEqual(decision.provider, routing.PROVIDER_CODEX)

    def test_medium_risk_with_unknown_claude_and_low_codex_uses_codex(self):
        decision = routing.select_executor(
            preflight.RISK_MEDIUM,
            _config(claude_hint="unknown", codex_hint="low"),
        )
        self.assertEqual(decision.provider, routing.PROVIDER_CODEX)

    def test_decision_has_provider_risk_and_reason_attributes(self):
        decision = routing.select_executor(preflight.RISK_MEDIUM, _config())
        for attribute in ("provider", "risk", "reason"):
            with self.subTest(attribute=attribute):
                self.assertTrue(hasattr(decision, attribute))

    def test_reason_is_nonempty_for_every_risk_level(self):
        for risk in (
            preflight.RISK_LOW,
            preflight.RISK_MEDIUM,
            preflight.RISK_HIGH,
        ):
            with self.subTest(risk=risk):
                decision = routing.select_executor(risk, _config())
                self.assertTrue(decision.reason)


if __name__ == "__main__":
    unittest.main()
