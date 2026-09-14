"""Provider Health preflight (v1.3, provider_health.py).

Every check here is static/fixture-based: the PATH lookup, the
`--version` probe and the codex config location are all injected, so no
test ever touches the real host's CLI setup, and no test ever makes an
AI call (`codex exec` is never invoked anywhere in this module -- the
whole point of provider_health is classifying a provider *without*
spending a model call on it).

Covers:
  - CLI absent                      -> UNAVAILABLE
  - version probe succeeds          -> UNKNOWN (never AVAILABLE)
  - version probe fails / non-zero  -> MISCONFIGURED
  - config.toml unparseable         -> MISCONFIGURED
  - pinned model surfaced as an advisory, never validated
  - reset-aware reroute suppressed when the target provider is broken
  - LOW/HIGH routing and MEDIUM-without-health behavior unchanged
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from agent_flow import (  # noqa: E402
    config as config_mod, preflight, provider_health, resource_rebalance, routing,
)


def _which_found(name):
    return f"/usr/bin/{name}"


def _which_missing(name):
    return None


def _probe_ok(argv):
    return 0, "codex-cli 0.147.0"


def _probe_nonzero(argv):
    return 2, "error: unexpected argument"


def _probe_raises(argv):
    raise OSError("exec format error")


def _empty_codex_home():
    """A CODEX_HOME with no config.toml at all."""
    return tempfile.mkdtemp(prefix="codex-home-empty-")


def _codex_home_with(content: str) -> str:
    path = tempfile.mkdtemp(prefix="codex-home-")
    with open(os.path.join(path, "config.toml"), "w", encoding="utf-8") as f:
        f.write(content)
    return path


class CodexHealthClassificationTests(unittest.TestCase):
    def test_cli_absent_is_unavailable(self):
        health = provider_health.check_codex_health(
            which=_which_missing, version_probe=_probe_ok, codex_home=_empty_codex_home(),
        )
        self.assertEqual(health.status, provider_health.UNAVAILABLE)
        self.assertTrue(health.blocks_opportunistic_routing)
        self.assertTrue(health.advisories)

    def test_version_probe_success_is_unknown_never_available(self):
        health = provider_health.check_codex_health(
            which=_which_found, version_probe=_probe_ok, codex_home=_empty_codex_home(),
        )
        # The central honesty rule: a working CLI proves the binary runs,
        # not that a real call would succeed -- so never AVAILABLE.
        self.assertEqual(health.status, provider_health.UNKNOWN)
        self.assertNotEqual(health.status, provider_health.AVAILABLE)
        self.assertFalse(health.blocks_opportunistic_routing)
        self.assertEqual(health.cli_version, "codex-cli 0.147.0")

    def test_version_probe_nonzero_exit_is_misconfigured(self):
        health = provider_health.check_codex_health(
            which=_which_found, version_probe=_probe_nonzero, codex_home=_empty_codex_home(),
        )
        self.assertEqual(health.status, provider_health.MISCONFIGURED)
        self.assertTrue(health.blocks_opportunistic_routing)

    def test_version_probe_raising_is_misconfigured(self):
        health = provider_health.check_codex_health(
            which=_which_found, version_probe=_probe_raises, codex_home=_empty_codex_home(),
        )
        self.assertEqual(health.status, provider_health.MISCONFIGURED)
        self.assertIn("exec format error", health.reason)

    def test_unparseable_config_is_misconfigured(self):
        home = _codex_home_with('model = "unterminated\n[broken')
        health = provider_health.check_codex_health(
            which=_which_found, version_probe=_probe_ok, codex_home=home,
        )
        self.assertEqual(health.status, provider_health.MISCONFIGURED)
        self.assertTrue(health.blocks_opportunistic_routing)
        self.assertTrue(any("config.toml" in a for a in health.advisories))

    def test_pinned_model_is_reported_but_never_validated(self):
        # This is the exact shape of the original incident: a pinned model
        # the installed CLI could not use. Static checks must surface it
        # without either passing judgment on it or claiming health.
        home = _codex_home_with('model = "gpt-6-astra"\nmodel_reasoning_effort = "low"\n')
        health = provider_health.check_codex_health(
            which=_which_found, version_probe=_probe_ok, codex_home=home,
        )
        self.assertEqual(health.status, provider_health.UNKNOWN)
        self.assertEqual(health.configured_model, "gpt-6-astra")
        self.assertTrue(any("gpt-6-astra" in a for a in health.advisories))
        self.assertFalse(health.blocks_opportunistic_routing)

    def test_config_without_model_key_stays_unknown(self):
        home = _codex_home_with('[projects."/tmp/x"]\ntrust_level = "trusted"\n')
        health = provider_health.check_codex_health(
            which=_which_found, version_probe=_probe_ok, codex_home=home,
        )
        self.assertEqual(health.status, provider_health.UNKNOWN)
        self.assertIsNone(health.configured_model)

    def test_to_dict_round_trips_the_reported_fields(self):
        health = provider_health.check_codex_health(
            which=_which_found, version_probe=_probe_ok, codex_home=_empty_codex_home(),
        )
        as_dict = health.to_dict()
        self.assertEqual(as_dict["provider"], "codex")
        self.assertEqual(as_dict["status"], provider_health.UNKNOWN)


class ClaudeHealthTests(unittest.TestCase):
    def test_cli_absent_is_unavailable(self):
        health = provider_health.check_claude_health(which=_which_missing, version_probe=_probe_ok)
        self.assertEqual(health.status, provider_health.UNAVAILABLE)

    def test_working_cli_is_unknown_never_available(self):
        health = provider_health.check_claude_health(which=_which_found, version_probe=_probe_ok)
        self.assertEqual(health.status, provider_health.UNKNOWN)
        self.assertNotEqual(health.status, provider_health.AVAILABLE)


def _health(status: str, provider: str = "codex") -> provider_health.ProviderHealth:
    return provider_health.ProviderHealth(provider=provider, status=status, reason=f"fixture {status}")


def _medium_decision(provider: str) -> routing.RoutingDecision:
    return routing.RoutingDecision(
        provider=provider, reason="fixture", risk=preflight.RISK_MEDIUM,
        claude_budget_hint="unknown", codex_budget_hint="unknown",
    )


def _config_with_codex_surplus() -> dict:
    import copy
    cfg = copy.deepcopy(config_mod.DEFAULT_CONFIG)
    cfg["providers"]["codex"]["remaining_capacity_hint"] = "high"
    cfg["providers"]["codex"]["reset_at"] = "2026-09-14T12:00:00+0000"
    return cfg


NOW = "2026-09-14T10:00:00+0000"


class UnsafeRoutingPreventionTests(unittest.TestCase):
    """The one routing behavior health is allowed to change: never send
    work to a definitively broken provider just because its quota window
    is about to lapse."""

    def test_reroute_suppressed_when_target_is_misconfigured(self):
        result = resource_rebalance.rebalance(
            _medium_decision(routing.PROVIDER_CLAUDE), _config_with_codex_surplus(), now=NOW,
            health={"codex": _health(provider_health.MISCONFIGURED)},
        )
        self.assertFalse(result.applied)
        self.assertEqual(result.selected_provider, routing.PROVIDER_CLAUDE)
        self.assertIn(provider_health.MISCONFIGURED, result.reason)

    def test_reroute_suppressed_when_target_is_unavailable(self):
        result = resource_rebalance.rebalance(
            _medium_decision(routing.PROVIDER_CLAUDE), _config_with_codex_surplus(), now=NOW,
            health={"codex": _health(provider_health.UNAVAILABLE)},
        )
        self.assertFalse(result.applied)
        self.assertEqual(result.selected_provider, routing.PROVIDER_CLAUDE)

    def test_unknown_health_does_not_suppress_the_reroute(self):
        # "Unproven" must not behave like "failed" -- UNKNOWN is the normal
        # state of a healthy-looking install and must stay routable.
        result = resource_rebalance.rebalance(
            _medium_decision(routing.PROVIDER_CLAUDE), _config_with_codex_surplus(), now=NOW,
            health={"codex": _health(provider_health.UNKNOWN)},
        )
        self.assertTrue(result.applied)
        self.assertEqual(result.selected_provider, routing.PROVIDER_CODEX)

    def test_omitting_health_preserves_pre_v13_behavior(self):
        result = resource_rebalance.rebalance(
            _medium_decision(routing.PROVIDER_CLAUDE), _config_with_codex_surplus(), now=NOW,
        )
        self.assertTrue(result.applied)
        self.assertEqual(result.selected_provider, routing.PROVIDER_CODEX)

    def test_health_never_creates_a_reroute_that_pressure_did_not_justify(self):
        # Codex healthy, but no reset pressure anywhere -> still no reroute.
        import copy
        cfg = copy.deepcopy(config_mod.DEFAULT_CONFIG)
        result = resource_rebalance.rebalance(
            _medium_decision(routing.PROVIDER_CLAUDE), cfg, now=NOW,
            health={"codex": _health(provider_health.UNKNOWN)},
        )
        self.assertFalse(result.applied)
        self.assertEqual(result.selected_provider, routing.PROVIDER_CLAUDE)


class ExistingSafetyRegressionTests(unittest.TestCase):
    """Health must not weaken any pre-existing risk-based guarantee."""

    def test_high_risk_still_never_rebalanced_even_with_broken_codex(self):
        decision = routing.RoutingDecision(
            provider=routing.PROVIDER_CLAUDE, reason="HIGH always claude", risk=preflight.RISK_HIGH,
            claude_budget_hint="unknown", codex_budget_hint="unknown",
        )
        result = resource_rebalance.rebalance(
            decision, _config_with_codex_surplus(), now=NOW,
            health={"codex": _health(provider_health.MISCONFIGURED)},
        )
        self.assertFalse(result.applied)
        self.assertEqual(result.selected_provider, routing.PROVIDER_CLAUDE)

    def test_low_risk_routing_is_not_silently_diverted_to_claude(self):
        # The LOW-risk "Claude calls = 0" invariant: even with Codex
        # definitively broken, rebalance must not quietly hand the task to
        # Claude. Stopping explicitly is cli.py's job (_codex_health_block);
        # routing itself stays on codex.
        decision = routing.RoutingDecision(
            provider=routing.PROVIDER_CODEX, reason="LOW always codex", risk=preflight.RISK_LOW,
            claude_budget_hint="unknown", codex_budget_hint="unknown",
        )
        result = resource_rebalance.rebalance(
            decision, _config_with_codex_surplus(), now=NOW,
            health={"codex": _health(provider_health.MISCONFIGURED)},
        )
        self.assertFalse(result.applied)
        self.assertEqual(result.selected_provider, routing.PROVIDER_CODEX)

    def test_select_executor_itself_is_untouched_by_health(self):
        # routing.select_executor has no health parameter at all -- risk
        # based routing must remain a pure function of risk + budget hints.
        import copy
        cfg = copy.deepcopy(config_mod.DEFAULT_CONFIG)
        self.assertEqual(routing.select_executor(preflight.RISK_LOW, cfg).provider, routing.PROVIDER_CODEX)
        self.assertEqual(routing.select_executor(preflight.RISK_HIGH, cfg).provider, routing.PROVIDER_CLAUDE)


class HealthMapCacheTests(unittest.TestCase):
    def tearDown(self):
        provider_health.reset_cache()

    def test_health_map_returns_both_providers_and_memoizes(self):
        provider_health.reset_cache()
        first = provider_health.health_map()
        self.assertEqual(set(first), {"claude", "codex"})
        self.assertIs(first, provider_health.health_map())

    def test_reset_cache_forces_recompute(self):
        first = provider_health.health_map()
        provider_health.reset_cache()
        self.assertIsNot(first, provider_health.health_map())


if __name__ == "__main__":
    unittest.main()
