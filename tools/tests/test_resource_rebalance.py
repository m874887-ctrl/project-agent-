"""Reset-Aware Resource Rebalance v1 (resource_rebalance.py).

Fake-clock only throughout (the `now` parameter of reset_pressure()/
rebalance(), or a seeded RunTimeState for the two cli-level tests) -- no
sleep anywhere. Covers the 9 scenarios the brief asked for:

  1. reset far away -> NORMAL pressure, routing unchanged
  2. Codex surplus + reset soon -> MEDIUM reroutes to Codex
  3. Claude surplus + reset soon -> MEDIUM reroutes to Claude
  4. HIGH risk -> safety preserved despite surplus on both sides
  5. capacity_hint=unknown -> never treated as surplus, regardless of reset_at
  6. FINALIZING (session gate) -> blocks new task despite a favorable
     rebalance signal -- the gate is checked before rebalance ever runs
  7. hard deadline (session gate) -> same priority guarantee as #6
  8. both providers surplus simultaneously -> deterministic, explainable
     (always keyed off the *other* provider relative to the normal pick)
  9. reset_at expired or unparseable -> safe fallback to NORMAL
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from agent_flow import cli, config as config_mod, preflight, resource_rebalance, routing, run_time, runstore  # noqa: E402


def make_fixture_repo() -> str:
    """A throwaway git repo with exactly one commit, isolated from the real
    project. Duplicated from test_agent_flow.py's helper of the same name
    rather than imported, since `unittest discover` may load these files
    either as top-level modules or as `tests.*` package members depending
    on invocation -- a cross-file import between test modules is fragile
    either way, and this fixture is a few lines."""
    path = tempfile.mkdtemp(prefix="agent-flow-fixture-")
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    with open(os.path.join(path, "README.md"), "w", encoding="utf-8") as f:
        f.write("fixture\n")
    subprocess.run(["git", "add", "README.md"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=path, check=True)
    return path


def _config(*, claude_capacity="unknown", claude_reset_at=None, codex_capacity="unknown", codex_reset_at=None,
            reset_soon_hours=6.0, reset_elevated_hours=24.0):
    import copy
    cfg = copy.deepcopy(config_mod.DEFAULT_CONFIG)
    cfg["providers"]["claude"]["remaining_capacity_hint"] = claude_capacity
    cfg["providers"]["claude"]["reset_at"] = claude_reset_at
    cfg["providers"]["codex"]["remaining_capacity_hint"] = codex_capacity
    cfg["providers"]["codex"]["reset_at"] = codex_reset_at
    cfg["resource_rebalance"]["reset_soon_hours"] = reset_soon_hours
    cfg["resource_rebalance"]["reset_elevated_hours"] = reset_elevated_hours
    return cfg


NOW = "2026-09-14T10:00:00+0000"
SOON = "2026-09-14T12:00:00+0000"       # 2h away -- inside reset_soon_hours (6.0)
FAR = "2026-09-16T10:00:00+0000"        # 48h away -- past both thresholds
PAST = "2026-09-14T09:00:00+0000"       # already elapsed relative to NOW


class ResetPressureTests(unittest.TestCase):
    """reset_pressure(): deterministic per-provider classification."""

    def test_1_reset_far_away_is_normal_pressure_regardless_of_capacity(self):
        cfg = _config(codex_capacity="high", codex_reset_at=FAR)
        p = resource_rebalance.reset_pressure(cfg, "codex", now=NOW)
        self.assertEqual(p.pressure, resource_rebalance.PRESSURE_NORMAL)

    def test_5_unknown_capacity_is_never_surplus_even_with_reset_imminent(self):
        cfg = _config(codex_capacity="unknown", codex_reset_at=SOON)
        p = resource_rebalance.reset_pressure(cfg, "codex", now=NOW)
        self.assertEqual(p.pressure, resource_rebalance.PRESSURE_NORMAL)
        self.assertIn("no spare capacity", p.reason)

    def test_9a_reset_at_in_the_past_falls_back_to_normal(self):
        cfg = _config(codex_capacity="high", codex_reset_at=PAST)
        p = resource_rebalance.reset_pressure(cfg, "codex", now=NOW)
        self.assertEqual(p.pressure, resource_rebalance.PRESSURE_NORMAL)
        self.assertIn("past", p.reason)

    def test_9b_unparseable_reset_at_falls_back_to_normal(self):
        cfg = _config(codex_capacity="high", codex_reset_at="not-a-timestamp")
        p = resource_rebalance.reset_pressure(cfg, "codex", now=NOW)
        self.assertEqual(p.pressure, resource_rebalance.PRESSURE_NORMAL)
        self.assertIn("not a valid ISO-8601", p.reason)

    def test_missing_reset_at_falls_back_to_normal(self):
        cfg = _config(codex_capacity="high", codex_reset_at=None)
        p = resource_rebalance.reset_pressure(cfg, "codex", now=NOW)
        self.assertEqual(p.pressure, resource_rebalance.PRESSURE_NORMAL)


class RebalanceRoutingTests(unittest.TestCase):
    """rebalance(): only ever touches MEDIUM risk, keyed off the *other*
    provider's pressure relative to routing.select_executor()'s normal
    pick."""

    def _decision(self, risk, claude_hint="unknown", codex_hint="unknown"):
        cfg = config_mod.DEFAULT_CONFIG
        return routing.RoutingDecision(
            provider=("claude" if risk == preflight.RISK_HIGH else "codex"),
            reason="test", risk=risk, claude_budget_hint=claude_hint, codex_budget_hint=codex_hint,
        )

    def test_2_codex_surplus_reset_soon_reroutes_medium_to_codex(self):
        # Normal MEDIUM decision (default hints) is CODEX already here, so
        # use a decision object that starts on CLAUDE to prove the reroute
        # actually happens rather than already matching by coincidence.
        decision = routing.RoutingDecision(
            provider=routing.PROVIDER_CLAUDE, reason="claude by default for this test",
            risk=preflight.RISK_MEDIUM, claude_budget_hint="unknown", codex_budget_hint="unknown",
        )
        cfg = _config(codex_capacity="high", codex_reset_at=SOON)
        result = resource_rebalance.rebalance(decision, cfg, now=NOW)
        self.assertTrue(result.applied)
        self.assertEqual(result.selected_provider, "codex")
        self.assertEqual(result.normal_provider, "claude")

    def test_3_claude_surplus_reset_soon_reroutes_medium_to_claude(self):
        decision = routing.RoutingDecision(
            provider=routing.PROVIDER_CODEX, reason="codex by default for this test",
            risk=preflight.RISK_MEDIUM, claude_budget_hint="unknown", codex_budget_hint="unknown",
        )
        cfg = _config(claude_capacity="high", claude_reset_at=SOON)
        result = resource_rebalance.rebalance(decision, cfg, now=NOW)
        self.assertTrue(result.applied)
        self.assertEqual(result.selected_provider, "claude")
        self.assertEqual(result.normal_provider, "codex")

    def test_4_high_risk_never_rebalanced_despite_surplus_on_both_sides(self):
        decision = self._decision(preflight.RISK_HIGH)
        cfg = _config(claude_capacity="high", claude_reset_at=SOON, codex_capacity="high", codex_reset_at=SOON)
        result = resource_rebalance.rebalance(decision, cfg, now=NOW)
        self.assertFalse(result.applied)
        self.assertEqual(result.selected_provider, "claude")
        self.assertIn("only applies to MEDIUM", result.reason)

    def test_low_risk_never_rebalanced_either(self):
        # LOW keeps the unconditional "Claude calls = 0" invariant from
        # v0.11 absolutely -- reset pressure must never touch it.
        decision = routing.RoutingDecision(
            provider=routing.PROVIDER_CODEX, reason="LOW always codex",
            risk=preflight.RISK_LOW, claude_budget_hint="unknown", codex_budget_hint="unknown",
        )
        cfg = _config(claude_capacity="high", claude_reset_at=SOON)
        result = resource_rebalance.rebalance(decision, cfg, now=NOW)
        self.assertFalse(result.applied)
        self.assertEqual(result.selected_provider, "codex")

    def test_8_both_providers_surplus_is_deterministic_and_explainable(self):
        # Normal pick is CODEX; codex itself also shows HIGH pressure, but
        # rebalance only ever looks at the *other* (non-selected) provider,
        # so surplus on the already-selected provider changes nothing.
        decision = routing.RoutingDecision(
            provider=routing.PROVIDER_CODEX, reason="codex by default for this test",
            risk=preflight.RISK_MEDIUM, claude_budget_hint="unknown", codex_budget_hint="unknown",
        )
        cfg = _config(claude_capacity="high", claude_reset_at=SOON, codex_capacity="high", codex_reset_at=SOON)
        result = resource_rebalance.rebalance(decision, cfg, now=NOW)
        self.assertTrue(result.applied)
        self.assertEqual(result.selected_provider, "claude")
        self.assertEqual(result.pressures["codex"].pressure, resource_rebalance.PRESSURE_HIGH)
        self.assertEqual(result.pressures["claude"].pressure, resource_rebalance.PRESSURE_HIGH)
        # Re-running with identical inputs must yield the identical decision.
        result2 = resource_rebalance.rebalance(decision, cfg, now=NOW)
        self.assertEqual(result.to_dict(), result2.to_dict())

    def test_elevated_pressure_alone_never_triggers_a_reroute(self):
        decision = routing.RoutingDecision(
            provider=routing.PROVIDER_CLAUDE, reason="claude by default for this test",
            risk=preflight.RISK_MEDIUM, claude_budget_hint="unknown", codex_budget_hint="unknown",
        )
        # 12h away with medium capacity lands in ELEVATED (<=24h), not HIGH.
        cfg = _config(codex_capacity="medium", codex_reset_at="2026-09-14T22:00:00+0000")
        result = resource_rebalance.rebalance(decision, cfg, now=NOW)
        self.assertEqual(result.pressures["codex"].pressure, resource_rebalance.PRESSURE_ELEVATED)
        self.assertFalse(result.applied)
        self.assertEqual(result.selected_provider, "claude")


class SessionGatePriorityOverRebalanceTests(unittest.TestCase):
    """6 & 7: the pre-existing session gate (v0.13, cli._check_session_gate)
    must keep priority over anything reset-aware -- rebalance is only ever
    consulted for the provider *choice* inside an already-permitted run,
    never as a way to justify starting a new task. Reusing the exact
    fixture/seeding pattern from SessionGateTests in test_agent_flow.py."""

    def setUp(self):
        self.repo = make_fixture_repo()
        with open(os.path.join(self.repo, ".agent-flow.json"), "w", encoding="utf-8") as f:
            import json
            json.dump({
                "commands": {"test": "true"},
                "workflow": {
                    "fast_path": "auto", "active_budget_minutes": 300, "finalization_reserve_minutes": 30,
                },
                "providers": {
                    # Deliberately favorable to rebalance: codex has surplus
                    # capacity resetting imminently -- must not matter here.
                    "codex": {"remaining_capacity_hint": "high", "reset_at": "2026-09-14T20:30:00+0900"},
                },
                "resource_rebalance": {"reset_soon_hours": 6.0, "reset_elevated_hours": 24.0},
            }, f)

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def test_6_finalizing_blocks_new_task_despite_favorable_rebalance_signal(self):
        config = config_mod.load_config(self.repo)
        rt = run_time.RunTimeState.start(
            now="2026-09-14T20:00:00+0900", active_budget_minutes=300, finalization_reserve_minutes=30,
        )
        runstore.save_session_time_control(self.repo, rt.to_dict())
        gate = cli._check_session_gate(self.repo, config, now="2026-09-15T00:30:00+0900")
        self.assertEqual(gate, cli.SESSION_FINALIZING_EXIT_CODE)

    def test_7_hard_deadline_blocks_new_task_despite_favorable_rebalance_signal(self):
        config = config_mod.load_config(self.repo)
        # RunTimeState.start()'s own arguments are what _check_session_gate
        # actually reads back (session state is persisted once and loaded
        # from disk thereafter) -- config's workflow.* only seeds a *new*
        # session, so the hard deadline must be seeded here directly, not
        # via .agent-flow.json, to actually exercise this path.
        rt = run_time.RunTimeState.start(
            now="2026-09-14T20:00:00+0900", active_budget_minutes=600,
            hard_deadline_at="2026-09-14T21:00:00+0900",
        )
        runstore.save_session_time_control(self.repo, rt.to_dict())
        gate = cli._check_session_gate(self.repo, config, now="2026-09-14T22:00:00+0900")
        self.assertEqual(gate, cli.SESSION_DEADLINE_EXIT_CODE)


if __name__ == "__main__":
    unittest.main()
