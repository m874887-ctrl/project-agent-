"""Reset Schedule Automation + Resource State Lifecycle (v1.2).

Lets a human register a provider's recurring weekly reset schedule once
(weekday + time + timezone, see reset_schedule.py) instead of re-typing
reset_at every week. Fake-clock only throughout (the `now` parameter of
compute_reset_times()/effective_resource_state()/reset_pressure(), or a
seeded RunTimeState for the session-gate test) -- no sleep anywhere, no
AI calls. Covers the 16 scenarios the brief asked for:

  1.  Claude weekly schedule -- basic next/latest reset computation
  2.  Codex on a different weekday -- independent from Claude's
  3.  next reset計算 (mid-week, more general case)
  4.  reset直前 (1 minute before the scheduled instant)
  5.  reset通過 (1 minute after the scheduled instant)
  6.  manual state newer than latest_reset -> manual wins
  7.  manual state older than latest_reset -> superseded (stale)
  8.  after_reset_capacity_hint configured -> scheduled state applies
  9.  after_reset_capacity_hint absent -> safe UNKNOWN fallback
  10. schedule clear -> reverts to pre-v1.2 manual-only behavior
  11. invalid timezone/time rejected by validate_schedule
  12. two providers' schedules are fully independent (different
      weekday AND different timezone)
  13. resource_rebalance.reset_pressure() consumes the schedule-derived
      next reset with no manual reset_at ever set
  14. LOW risk routing invariant preserved with a schedule configured
  15. HIGH risk routing invariant preserved with a schedule configured
  16. session gate (FINALIZING) keeps priority over a favorable
      schedule-derived reset-aware signal
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from agent_flow import (  # noqa: E402
    cli, config as config_mod, preflight, reset_schedule, resource_rebalance, routing, run_time, runstore,
)


def make_fixture_repo() -> str:
    path = tempfile.mkdtemp(prefix="agent-flow-reset-schedule-")
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    with open(os.path.join(path, "README.md"), "w", encoding="utf-8") as f:
        f.write("fixture\n")
    subprocess.run(["git", "add", "README.md"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=path, check=True)
    return path


# 2026-09-13 is a Sunday, 2026-09-14 a Monday, 2026-09-15 a Tuesday.
CLAUDE_SCHEDULE = {
    "type": "weekly", "weekday": "sunday", "time": "18:00", "timezone": "Asia/Tokyo",
    "after_reset_capacity_hint": "high",
}
# Deliberately a different weekday AND a different timezone from Claude's,
# to prove schedules are stored/computed fully independently per provider.
CODEX_SCHEDULE = {
    "type": "weekly", "weekday": "tuesday", "time": "04:00", "timezone": "America/New_York",
    "after_reset_capacity_hint": "medium",
}

NOW_MIDWEEK = "2026-09-14T10:00:00+0900"          # Monday 10:00 JST
NOW_JUST_BEFORE = "2026-09-13T17:59:00+0900"       # 1 minute before Claude's Sunday 18:00 JST reset
NOW_JUST_AFTER = "2026-09-13T18:01:00+0900"        # 1 minute after it


class ClaudeScheduleTests(unittest.TestCase):
    """Test 1: basic weekly computation for a single provider."""

    def test_1_claude_weekly_schedule(self):
        latest, next_ = reset_schedule.compute_reset_times(CLAUDE_SCHEDULE, now=NOW_MIDWEEK)
        self.assertEqual(latest.strftime(reset_schedule.ISO_FMT), "2026-09-13T18:00:00+0900")
        self.assertEqual(next_.strftime(reset_schedule.ISO_FMT), "2026-09-20T18:00:00+0900")


class CodexScheduleTests(unittest.TestCase):
    """Test 2: a different provider, different weekday, different timezone."""

    def test_2_codex_different_weekday_schedule(self):
        latest, next_ = reset_schedule.compute_reset_times(CODEX_SCHEDULE, now=NOW_MIDWEEK)
        self.assertEqual(latest.strftime(reset_schedule.ISO_FMT), "2026-09-08T04:00:00-0400")
        self.assertEqual(next_.strftime(reset_schedule.ISO_FMT), "2026-09-15T04:00:00-0400")


class NextResetComputationTests(unittest.TestCase):
    """Test 3: general mid-week next-reset computation, cross-checked with
    a schedule whose target weekday is earlier in the week than `now`."""

    def test_3_next_reset_when_target_weekday_already_passed_this_week(self):
        # Schedule day is Wednesday; now is Friday -- target weekday is
        # behind us this week, so next reset must roll to *next* week.
        schedule = {"type": "weekly", "weekday": "wednesday", "time": "09:00", "timezone": "UTC"}
        now = "2026-09-11T12:00:00+0000"  # Friday
        latest, next_ = reset_schedule.compute_reset_times(schedule, now=now)
        self.assertEqual(latest.strftime(reset_schedule.ISO_FMT), "2026-09-09T09:00:00+0000")
        self.assertEqual(next_.strftime(reset_schedule.ISO_FMT), "2026-09-16T09:00:00+0000")

    def test_reset_in_hours_matches_the_gap_to_next_reset(self):
        # Monday 2026-09-14 10:00 JST -> Sunday 2026-09-20 18:00 JST
        # = 6 days 8 hours = 152 hours.
        latest, next_ = reset_schedule.compute_reset_times(CLAUDE_SCHEDULE, now=NOW_MIDWEEK)
        hours = (next_ - reset_schedule.parse_now(NOW_MIDWEEK)).total_seconds() / 3600.0
        self.assertAlmostEqual(hours, 152, delta=0.01)


class ResetBoundaryTests(unittest.TestCase):
    """Tests 4, 5: the instant right around a scheduled reset."""

    def test_4_one_minute_before_reset(self):
        latest, next_ = reset_schedule.compute_reset_times(CLAUDE_SCHEDULE, now=NOW_JUST_BEFORE)
        self.assertEqual(next_.strftime(reset_schedule.ISO_FMT), "2026-09-13T18:00:00+0900")
        self.assertEqual(latest.strftime(reset_schedule.ISO_FMT), "2026-09-06T18:00:00+0900")

    def test_5_one_minute_after_reset(self):
        latest, next_ = reset_schedule.compute_reset_times(CLAUDE_SCHEDULE, now=NOW_JUST_AFTER)
        self.assertEqual(latest.strftime(reset_schedule.ISO_FMT), "2026-09-13T18:00:00+0900")
        self.assertEqual(next_.strftime(reset_schedule.ISO_FMT), "2026-09-20T18:00:00+0900")


class ManualVsScheduledPriorityTests(unittest.TestCase):
    """Tests 6, 7, 8, 9: the core lifecycle rule -- manual state wins only
    while it postdates the schedule's own latest reset; once a reset has
    come and gone since the last manual update, the schedule (or a safe
    UNKNOWN) takes over."""

    def setUp(self):
        self.repo = make_fixture_repo()
        config_mod.update_reset_schedule(self.repo, "claude", CLAUDE_SCHEDULE)

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def test_6_manual_newer_than_latest_reset_wins(self):
        # latest_reset at NOW_MIDWEEK is 2026-09-13T18:00 JST; this manual
        # update is one hour *after* that.
        config_mod.update_resource_state(
            self.repo, "claude", capacity="low", now="2026-09-13T19:00:00+0900",
        )
        config = config_mod.load_config(self.repo)
        state = reset_schedule.effective_resource_state(config, "claude", now=NOW_MIDWEEK)
        self.assertEqual(state["source"], "manual")
        self.assertEqual(state["capacity"], "low")
        # reset_at is always the schedule's computed next reset, even
        # when manual capacity wins -- that is the whole point of v1.2.
        self.assertEqual(state["reset_at"], "2026-09-20T18:00:00+0900")

    def test_7_manual_older_than_latest_reset_is_superseded(self):
        # This manual update predates the 2026-09-13T18:00 latest reset.
        config_mod.update_resource_state(
            self.repo, "claude", capacity="low", now="2026-09-10T10:00:00+0900",
        )
        config = config_mod.load_config(self.repo)
        state = reset_schedule.effective_resource_state(config, "claude", now=NOW_MIDWEEK)
        self.assertNotEqual(state["source"], "manual")
        self.assertNotEqual(state["capacity"], "low")

    def test_8_after_reset_capacity_hint_applies_once_manual_is_superseded(self):
        # No manual override at all -- CLAUDE_SCHEDULE's after_reset_capacity_hint
        # is "high".
        config = config_mod.load_config(self.repo)
        state = reset_schedule.effective_resource_state(config, "claude", now=NOW_MIDWEEK)
        self.assertEqual(state["source"], "scheduled_reset")
        self.assertEqual(state["capacity"], "high")
        self.assertEqual(state["updated_at"], state["latest_reset"])

    def test_9_no_after_reset_hint_falls_back_to_unknown(self):
        no_hint_schedule = {"type": "weekly", "weekday": "sunday", "time": "18:00", "timezone": "Asia/Tokyo"}
        config_mod.update_reset_schedule(self.repo, "codex", no_hint_schedule)
        config = config_mod.load_config(self.repo)
        state = reset_schedule.effective_resource_state(config, "codex", now=NOW_MIDWEEK)
        self.assertIsNone(state["source"])
        self.assertEqual(state["capacity"], "unknown")


class ScheduleClearTests(unittest.TestCase):
    """Test 10: clearing a schedule reverts to pre-v1.2 manual-only
    behavior exactly."""

    def setUp(self):
        self.repo = make_fixture_repo()

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def test_10_schedule_clear_reverts_to_manual_only(self):
        config_mod.update_reset_schedule(self.repo, "claude", CLAUDE_SCHEDULE)
        config = config_mod.load_config(self.repo)
        self.assertIsNotNone(config_mod.reset_schedule_config(config, "claude"))

        config_mod.clear_reset_schedule(self.repo, "claude")
        config = config_mod.load_config(self.repo)
        self.assertIsNone(config_mod.reset_schedule_config(config, "claude"))

        state = reset_schedule.effective_resource_state(config, "claude", now=NOW_MIDWEEK)
        self.assertEqual(state["capacity"], "unknown")
        self.assertIsNone(state["reset_at"])
        self.assertIsNone(state["latest_reset"])
        self.assertIsNone(state["next_reset"])


class ValidationTests(unittest.TestCase):
    """Test 11: bad timezone/time/weekday/type/after_reset_capacity_hint
    all rejected with a clear ValueError, nothing persisted."""

    def test_11_invalid_timezone_rejected(self):
        bad = dict(CLAUDE_SCHEDULE, timezone="Not/AZone")
        with self.assertRaises(ValueError) as ctx:
            reset_schedule.validate_schedule(bad)
        self.assertIn("timezone", str(ctx.exception))

    def test_11_invalid_time_rejected(self):
        bad = dict(CLAUDE_SCHEDULE, time="25:99")
        with self.assertRaises(ValueError) as ctx:
            reset_schedule.validate_schedule(bad)
        self.assertIn("時刻", str(ctx.exception))

    def test_invalid_weekday_rejected(self):
        bad = dict(CLAUDE_SCHEDULE, weekday="someday")
        with self.assertRaises(ValueError):
            reset_schedule.validate_schedule(bad)

    def test_invalid_type_rejected(self):
        bad = dict(CLAUDE_SCHEDULE, type="daily")
        with self.assertRaises(ValueError):
            reset_schedule.validate_schedule(bad)

    def test_invalid_after_reset_capacity_hint_rejected(self):
        bad = dict(CLAUDE_SCHEDULE, after_reset_capacity_hint="mega")
        with self.assertRaises(ValueError):
            reset_schedule.validate_schedule(bad)

    def test_valid_schedule_passes(self):
        reset_schedule.validate_schedule(CLAUDE_SCHEDULE)  # must not raise


class ProviderIndependenceTests(unittest.TestCase):
    """Test 12: setting one provider's schedule never touches the other's,
    even with different weekday/time/timezone/after_reset_capacity_hint."""

    def setUp(self):
        self.repo = make_fixture_repo()

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def test_12_schedules_are_independent_per_provider(self):
        config_mod.update_reset_schedule(self.repo, "claude", CLAUDE_SCHEDULE)
        config_mod.update_reset_schedule(self.repo, "codex", CODEX_SCHEDULE)

        config = config_mod.load_config(self.repo)
        claude_sched = config_mod.reset_schedule_config(config, "claude")
        codex_sched = config_mod.reset_schedule_config(config, "codex")

        self.assertEqual(claude_sched["weekday"], "sunday")
        self.assertEqual(codex_sched["weekday"], "tuesday")
        self.assertEqual(claude_sched["timezone"], "Asia/Tokyo")
        self.assertEqual(codex_sched["timezone"], "America/New_York")
        self.assertEqual(claude_sched["after_reset_capacity_hint"], "high")
        self.assertEqual(codex_sched["after_reset_capacity_hint"], "medium")

        # Clearing one leaves the other completely untouched.
        config_mod.clear_reset_schedule(self.repo, "claude")
        config = config_mod.load_config(self.repo)
        self.assertIsNone(config_mod.reset_schedule_config(config, "claude"))
        self.assertIsNotNone(config_mod.reset_schedule_config(config, "codex"))


class ResetAwareIntegrationTests(unittest.TestCase):
    """Tests 13, 14, 15: resource_rebalance consumes the schedule-derived
    next reset directly -- no manual reset_at ever set -- while LOW/HIGH
    routing invariants stay untouched."""

    def setUp(self):
        self.repo = make_fixture_repo()

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def test_13_reset_pressure_uses_schedule_derived_next_reset(self):
        # 1 minute before Claude's Sunday 18:00 JST reset: capacity "high"
        # (from after_reset_capacity_hint, since no manual override was
        # ever set) + reset imminent -> HIGH pressure, entirely from the
        # schedule, no reset_at ever typed by a human for this provider.
        config_mod.update_reset_schedule(self.repo, "claude", CLAUDE_SCHEDULE)
        config = config_mod.load_config(self.repo)
        self.assertIsNone(config_mod.provider_reset_at(config, "claude"))
        pressure = resource_rebalance.reset_pressure(config, "claude", now=NOW_JUST_BEFORE)
        self.assertEqual(pressure.pressure, resource_rebalance.PRESSURE_HIGH)
        self.assertEqual(pressure.source, "scheduled_reset")

    def test_13b_rebalance_reroutes_medium_using_schedule_alone(self):
        config_mod.update_reset_schedule(self.repo, "codex", CLAUDE_SCHEDULE)  # reuse the "high, reset soon" shape
        config = config_mod.load_config(self.repo)
        decision = routing.RoutingDecision(
            provider=routing.PROVIDER_CLAUDE, reason="normal",
            risk=preflight.RISK_MEDIUM, claude_budget_hint="unknown", codex_budget_hint="unknown",
        )
        result = resource_rebalance.rebalance(decision, config, now=NOW_JUST_BEFORE)
        self.assertTrue(result.applied)
        self.assertEqual(result.selected_provider, "codex")

    def test_14_low_risk_routing_invariant_preserved_with_schedule(self):
        config_mod.update_reset_schedule(self.repo, "claude", CLAUDE_SCHEDULE)
        config = config_mod.load_config(self.repo)
        decision = routing.RoutingDecision(
            provider=routing.PROVIDER_CODEX, reason="LOW always codex",
            risk=preflight.RISK_LOW, claude_budget_hint="unknown", codex_budget_hint="unknown",
        )
        result = resource_rebalance.rebalance(decision, config, now=NOW_JUST_BEFORE)
        self.assertFalse(result.applied)
        self.assertEqual(result.selected_provider, "codex")

    def test_15_high_risk_routing_invariant_preserved_with_schedule(self):
        config_mod.update_reset_schedule(self.repo, "codex", CLAUDE_SCHEDULE)
        config = config_mod.load_config(self.repo)
        decision = routing.RoutingDecision(
            provider=routing.PROVIDER_CLAUDE, reason="HIGH always claude",
            risk=preflight.RISK_HIGH, claude_budget_hint="unknown", codex_budget_hint="unknown",
        )
        result = resource_rebalance.rebalance(decision, config, now=NOW_JUST_BEFORE)
        self.assertFalse(result.applied)
        self.assertEqual(result.selected_provider, "claude")


class SessionGatePriorityWithScheduleTests(unittest.TestCase):
    """Test 16: FINALIZING (v0.13's session gate) must keep priority over
    the reset-aware signal even when that signal now comes from a
    registered schedule instead of a manually-typed reset_at -- same
    guarantee as v1's SessionGatePriorityOverRebalanceTests, re-verified
    for the new schedule-based signal source."""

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
                    # A schedule that reports HIGH pressure "right now" --
                    # deliberately favorable to rebalance, must not matter.
                    "codex": {"reset_schedule": CLAUDE_SCHEDULE},
                },
                "resource_rebalance": {"reset_soon_hours": 6.0, "reset_elevated_hours": 24.0},
            }, f)

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def test_16_finalizing_blocks_new_task_despite_schedule_based_signal(self):
        config = config_mod.load_config(self.repo)
        rt = run_time.RunTimeState.start(
            now="2026-09-13T17:00:00+0900", active_budget_minutes=300, finalization_reserve_minutes=30,
        )
        runstore.save_session_time_control(self.repo, rt.to_dict())
        gate = cli._check_session_gate(self.repo, config, now="2026-09-13T21:30:00+0900")
        self.assertEqual(gate, cli.SESSION_FINALIZING_EXIT_CODE)


if __name__ == "__main__":
    unittest.main()
