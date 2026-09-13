"""Resource State Input + Reset-Aware Daily Usability (v1.1).

Tests for the `agent-flow resource` CLI and the config-level resource
state management: capacity set/clear, relative time parsing, freshness
tracking, stale detection, and integration with the existing
resource_rebalance module. Fake-clock only, no sleep, no AI calls.

13 scenarios:
  1. capacity set via CLI
  2. reset-at set via CLI (absolute ISO timestamp)
  3. reset-in set via CLI (relative -> absolute conversion)
  4. resource clear
  5. unknown capacity is the safe default
  6. invalid capacity rejected
  7. invalid reset time rejected
  8. past reset safe handling (no crash, no fabricated pressure)
  9. stale state detection (updated_at older than threshold)
  10. set immediately reflected in rebalance
  11. LOW routing invariant preserved
  12. HIGH routing invariant preserved
  13. reset far away -> normal routing unchanged
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from agent_flow import config as config_mod, preflight, resource_rebalance, routing  # noqa: E402


def make_fixture_repo() -> str:
    path = tempfile.mkdtemp(prefix="agent-flow-resource-state-")
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    with open(os.path.join(path, "README.md"), "w", encoding="utf-8") as f:
        f.write("fixture\n")
    subprocess.run(["git", "add", "README.md"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=path, check=True)
    return path


NOW = "2026-09-14T10:00:00+0000"
SOON = "2026-09-14T12:00:00+0000"       # 2h away
FAR = "2026-09-16T10:00:00+0000"        # 48h away
PAST = "2026-09-14T09:00:00+0000"


class CapacitySetTests(unittest.TestCase):
    """Tests 1, 5, 6."""

    def setUp(self):
        self.repo = make_fixture_repo()

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def test_1_capacity_set(self):
        result = config_mod.update_resource_state(
            self.repo, "claude", capacity="high", now=NOW,
        )
        self.assertEqual(result["remaining_capacity_hint"], "high")
        self.assertEqual(result["resource_updated_at"], NOW)
        self.assertEqual(result["resource_source"], "manual")
        config = config_mod.load_config(self.repo)
        self.assertEqual(config_mod.remaining_capacity_hint(config, "claude"), "high")

    def test_5_unknown_is_default(self):
        config = config_mod.load_config(self.repo)
        self.assertEqual(config_mod.remaining_capacity_hint(config, "claude"), "unknown")
        self.assertEqual(config_mod.remaining_capacity_hint(config, "codex"), "unknown")

    def test_6_invalid_capacity_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            config_mod.update_resource_state(self.repo, "claude", capacity="mega")
        self.assertIn("不正なcapacity", str(ctx.exception))

    def test_invalid_provider_rejected(self):
        with self.assertRaises(ValueError):
            config_mod.update_resource_state(self.repo, "openai", capacity="high")


class ResetTimeTests(unittest.TestCase):
    """Tests 2, 3, 7, 8."""

    def setUp(self):
        self.repo = make_fixture_repo()

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def test_2_reset_at_absolute(self):
        result = config_mod.update_resource_state(
            self.repo, "codex", reset_at=SOON, now=NOW,
        )
        self.assertEqual(result["reset_at"], SOON)
        config = config_mod.load_config(self.repo)
        self.assertEqual(config_mod.provider_reset_at(config, "codex"), SOON)

    def test_3_reset_in_relative(self):
        reset_at = config_mod.parse_relative_time("6h", now=NOW)
        self.assertEqual(reset_at, "2026-09-14T16:00:00+0000")
        reset_at_2d = config_mod.parse_relative_time("2d", now=NOW)
        self.assertEqual(reset_at_2d, "2026-09-16T10:00:00+0000")
        reset_at_30m = config_mod.parse_relative_time("30m", now=NOW)
        self.assertEqual(reset_at_30m, "2026-09-14T10:30:00+0000")

    def test_7_invalid_reset_time_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            config_mod.parse_reset_time("not-a-time")
        self.assertIn("不正", str(ctx.exception))
        with self.assertRaises(ValueError):
            config_mod.parse_relative_time("6x")

    def test_8_past_reset_safe(self):
        config_mod.update_resource_state(
            self.repo, "codex", capacity="high", reset_at=PAST, now=NOW,
        )
        config = config_mod.load_config(self.repo)
        pressure = resource_rebalance.reset_pressure(config, "codex", now=NOW)
        self.assertEqual(pressure.pressure, resource_rebalance.PRESSURE_NORMAL)
        self.assertIn("past", pressure.reason)


class ClearTests(unittest.TestCase):
    """Test 4."""

    def setUp(self):
        self.repo = make_fixture_repo()

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def test_4_resource_clear(self):
        config_mod.update_resource_state(
            self.repo, "claude", capacity="high", reset_at=SOON, now=NOW,
        )
        config = config_mod.load_config(self.repo)
        self.assertEqual(config_mod.remaining_capacity_hint(config, "claude"), "high")

        config_mod.clear_resource_state(self.repo, "claude")
        config = config_mod.load_config(self.repo)
        self.assertEqual(config_mod.remaining_capacity_hint(config, "claude"), "unknown")
        self.assertIsNone(config_mod.provider_reset_at(config, "claude"))
        self.assertIsNone(config_mod.provider_resource_updated_at(config, "claude"))


class StaleTests(unittest.TestCase):
    """Test 9."""

    def setUp(self):
        self.repo = make_fixture_repo()

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def test_9_stale_detection(self):
        old_time = "2026-09-13T10:00:00+0000"
        config_mod.update_resource_state(
            self.repo, "claude", capacity="high", now=old_time,
        )
        config = config_mod.load_config(self.repo)
        stale = config_mod.is_resource_state_stale(config, "claude", now=NOW)
        self.assertTrue(stale)

    def test_fresh_state_not_stale(self):
        config_mod.update_resource_state(
            self.repo, "claude", capacity="high", now=NOW,
        )
        config = config_mod.load_config(self.repo)
        check_time = "2026-09-14T11:00:00+0000"
        stale = config_mod.is_resource_state_stale(config, "claude", now=check_time)
        self.assertFalse(stale)

    def test_no_updated_at_returns_none(self):
        config = config_mod.load_config(self.repo)
        stale = config_mod.is_resource_state_stale(config, "claude", now=NOW)
        self.assertIsNone(stale)


class RebalanceIntegrationTests(unittest.TestCase):
    """Tests 10, 11, 12, 13."""

    def setUp(self):
        self.repo = make_fixture_repo()

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def test_10_set_immediately_reflected_in_rebalance(self):
        config_mod.update_resource_state(
            self.repo, "codex", capacity="high", reset_at=SOON, now=NOW,
        )
        config = config_mod.load_config(self.repo)
        decision = routing.RoutingDecision(
            provider=routing.PROVIDER_CLAUDE, reason="normal",
            risk=preflight.RISK_MEDIUM, claude_budget_hint="unknown",
            codex_budget_hint="unknown",
        )
        result = resource_rebalance.rebalance(decision, config, now=NOW)
        self.assertTrue(result.applied)
        self.assertEqual(result.selected_provider, "codex")

    def test_11_low_routing_invariant(self):
        config_mod.update_resource_state(
            self.repo, "claude", capacity="high", reset_at=SOON, now=NOW,
        )
        config = config_mod.load_config(self.repo)
        decision = routing.RoutingDecision(
            provider=routing.PROVIDER_CODEX, reason="LOW always codex",
            risk=preflight.RISK_LOW, claude_budget_hint="unknown",
            codex_budget_hint="unknown",
        )
        result = resource_rebalance.rebalance(decision, config, now=NOW)
        self.assertFalse(result.applied)
        self.assertEqual(result.selected_provider, "codex")

    def test_12_high_routing_invariant(self):
        config_mod.update_resource_state(
            self.repo, "codex", capacity="high", reset_at=SOON, now=NOW,
        )
        config = config_mod.load_config(self.repo)
        decision = routing.RoutingDecision(
            provider=routing.PROVIDER_CLAUDE, reason="HIGH always claude",
            risk=preflight.RISK_HIGH, claude_budget_hint="unknown",
            codex_budget_hint="unknown",
        )
        result = resource_rebalance.rebalance(decision, config, now=NOW)
        self.assertFalse(result.applied)
        self.assertEqual(result.selected_provider, "claude")

    def test_13_far_reset_normal_routing(self):
        config_mod.update_resource_state(
            self.repo, "codex", capacity="high", reset_at=FAR, now=NOW,
        )
        config = config_mod.load_config(self.repo)
        decision = routing.RoutingDecision(
            provider=routing.PROVIDER_CLAUDE, reason="normal",
            risk=preflight.RISK_MEDIUM, claude_budget_hint="unknown",
            codex_budget_hint="unknown",
        )
        result = resource_rebalance.rebalance(decision, config, now=NOW)
        self.assertFalse(result.applied)
        self.assertEqual(result.selected_provider, "claude")


class ParseResetTimeTests(unittest.TestCase):
    """Edge cases for parse_reset_time (accepts both absolute and relative)."""

    def test_absolute_accepted(self):
        result = config_mod.parse_reset_time(SOON)
        self.assertEqual(result, SOON)

    def test_relative_accepted(self):
        result = config_mod.parse_reset_time("6h", now=NOW)
        self.assertEqual(result, "2026-09-14T16:00:00+0000")

    def test_garbage_rejected(self):
        with self.assertRaises(ValueError):
            config_mod.parse_reset_time("tomorrow maybe")


if __name__ == "__main__":
    unittest.main()
