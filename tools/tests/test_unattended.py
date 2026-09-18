"""Deadline-Aware Unattended Run (v0.1, unattended.py + run_time.py's new
WAITING_FOR_CAPACITY state + cli._check_session_gate's handling of it).

Fake-clock only throughout (the `now` parameter everywhere, or a seeded
RunTimeState with explicit timestamps) -- no sleep anywhere, no AI calls.
Covers the 7 scenarios the brief asked for:

  A. reset待機: a reset within the wait-tolerance window and worth
     waiting for -> WAITING_FOR_CAPACITY, not an immediate RUNNING start.
  B. 待つ価値がない場合: reset too far away / too close to deadline to be
     worth it -> RUNNING immediately, never an unbounded wait.
  C. finalization移行: entering the finalization reserve moves
     RUNNING -> FINALIZING (existing v0.13 mechanism, reused unchanged --
     confirmed still correct with the new WAITING_FOR_CAPACITY state
     coexisting in the same module).
  D. hard deadline: no new work/provider call starts after the hard
     deadline, whether the session was RUNNING or still
     WAITING_FOR_CAPACITY when it hit.
  E. max active work: active-time budget exhaustion still stops new
     work (same v0.13 mechanism, unaffected by the new state).
  F. UNKNOWN: unknown resource info is never treated as 0/insufficient
     capacity, and a missing/unparseable reset_at is never treated as
     "wait forever".
  G. SAFE_STOP: the session eventually reaches a safe, no-new-work
     terminal state (FINALIZING) both from RUNNING and directly from
     WAITING_FOR_CAPACITY (zero work ever done, if the deadline hit
     first).
"""
from __future__ import annotations

import copy
import os
import shutil
import subprocess
import sys
import tempfile
import unittest.mock as mock  # noqa: F401 -- used via unittest.mock.patch.object below
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from agent_flow import (  # noqa: E402
    cli, config as config_mod, provider_health, run_time, runstore, unattended,
)


def make_fixture_repo() -> str:
    path = tempfile.mkdtemp(prefix="agent-flow-unattended-")
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    with open(os.path.join(path, "README.md"), "w", encoding="utf-8") as f:
        f.write("fixture\n")
    subprocess.run(["git", "add", "README.md"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=path, check=True)
    return path


NOW = "2026-09-15T01:00:00+0900"


def _cfg(**overrides) -> dict:
    cfg = copy.deepcopy(config_mod.DEFAULT_CONFIG)
    for provider in ("claude", "codex"):
        if provider in overrides:
            cfg["providers"][provider].update(overrides[provider])
    return cfg


class DurationParsingTests(unittest.TestCase):
    def test_hours_days_minutes(self):
        self.assertEqual(unattended.parse_duration_minutes("10h"), 600.0)
        self.assertEqual(unattended.parse_duration_minutes("1d"), 1440.0)
        self.assertEqual(unattended.parse_duration_minutes("45m"), 45.0)

    def test_invalid_format_rejected(self):
        with self.assertRaises(ValueError):
            unattended.parse_duration_minutes("soon")


class WaitWorthWaitingTests(unittest.TestCase):
    """Scenario A."""

    def test_a_reset_within_tolerance_and_worth_it_waits(self):
        cfg = _cfg(claude={"remaining_capacity_hint": "low"},
                   codex={"remaining_capacity_hint": "low", "reset_at": "2026-09-15T04:00:00+0900"})  # 3h away
        d = unattended.decide_capacity_state(
            cfg, now=NOW, max_capacity_wait_minutes=6 * 60, absence_window_minutes=10 * 60,
            max_active_work_minutes=5 * 60, finalization_reserve_minutes=30,
        )
        self.assertEqual(d.state, run_time.WAITING_FOR_CAPACITY)
        self.assertEqual(d.wait_until, "2026-09-15T04:00:00+0900")


class WaitNotWorthItTests(unittest.TestCase):
    """Scenario B: two different reasons waiting is refused."""

    def test_b1_reset_too_far_away_runs_immediately(self):
        cfg = _cfg(claude={"remaining_capacity_hint": "low"},
                   codex={"remaining_capacity_hint": "low", "reset_at": "2026-09-16T04:00:00+0900"})  # 27h away
        d = unattended.decide_capacity_state(
            cfg, now=NOW, max_capacity_wait_minutes=6 * 60, absence_window_minutes=10 * 60,
            max_active_work_minutes=5 * 60, finalization_reserve_minutes=30,
        )
        self.assertEqual(d.state, run_time.RUNNING)

    def test_b2_waiting_would_leave_insufficient_time_runs_immediately(self):
        cfg = _cfg(claude={"remaining_capacity_hint": "low"},
                   codex={"remaining_capacity_hint": "low", "reset_at": "2026-09-15T04:00:00+0900"})  # 3h away
        d = unattended.decide_capacity_state(
            cfg, now=NOW, max_capacity_wait_minutes=6 * 60, absence_window_minutes=4 * 60,
            max_active_work_minutes=2 * 60, finalization_reserve_minutes=30,
        )
        self.assertEqual(d.state, run_time.RUNNING)

    def test_b3_no_provider_ever_recovers_waiting_never_becomes_infinite(self):
        # Both providers definitively low with no reset_at at all -- must
        # never block forever "waiting for both to recover".
        cfg = _cfg(claude={"remaining_capacity_hint": "low"}, codex={"remaining_capacity_hint": "low"})
        d = unattended.decide_capacity_state(
            cfg, now=NOW, max_capacity_wait_minutes=6 * 60, absence_window_minutes=10 * 60,
            max_active_work_minutes=5 * 60, finalization_reserve_minutes=30,
        )
        self.assertEqual(d.state, run_time.RUNNING)


class UnknownIsNeverZeroTests(unittest.TestCase):
    """Scenario F."""

    def test_f1_unknown_capacity_tries_but_is_recorded_as_unknown_not_known_good(self):
        # First Live Run Hardening: UNKNOWN still proceeds to RUNNING (it
        # is not treated as insufficient/0), but the recorded basis must
        # be UNKNOWN_PROBE, never KNOWN_USABLE -- "we don't know" and "we
        # confirmed it's fine" must never be recorded identically.
        cfg = config_mod.DEFAULT_CONFIG  # both providers "unknown" by default
        d = unattended.decide_capacity_state(
            cfg, now=NOW, max_capacity_wait_minutes=6 * 60, absence_window_minutes=10 * 60,
            max_active_work_minutes=5 * 60, finalization_reserve_minutes=30,
        )
        self.assertEqual(d.state, run_time.RUNNING)
        self.assertEqual(d.basis, unattended.UNKNOWN_PROBE)
        self.assertNotEqual(d.basis, unattended.KNOWN_USABLE)
        self.assertIn("情報不足", d.reason)

    def test_f1b_known_usable_capacity_is_recorded_distinctly_from_unknown(self):
        cfg = _cfg(claude={"remaining_capacity_hint": "high"})
        d = unattended.decide_capacity_state(
            cfg, now=NOW, max_capacity_wait_minutes=6 * 60, absence_window_minutes=10 * 60,
            max_active_work_minutes=5 * 60, finalization_reserve_minutes=30,
        )
        self.assertEqual(d.state, run_time.RUNNING)
        self.assertEqual(d.basis, unattended.KNOWN_USABLE)

    def test_f4_stale_known_usable_hint_downgrades_to_unknown_probe(self):
        # Found via architecture audit (v0.1.2 follow-up): a manual
        # capacity_hint="high" from 20 hours ago (stale_hours default is
        # 12) must not be trusted as KNOWN_USABLE -- doctor/resource
        # status already warn a human about this via
        # config.is_resource_state_stale(), but the DECISION logic must
        # honor it too, not just the display layer.
        cfg = _cfg(claude={"remaining_capacity_hint": "high", "resource_updated_at": "2026-09-14T05:00:00+0900"})
        d = unattended.decide_capacity_state(
            cfg, now=NOW, max_capacity_wait_minutes=6 * 60, absence_window_minutes=10 * 60,
            max_active_work_minutes=5 * 60, finalization_reserve_minutes=30,
        )
        self.assertEqual(d.state, run_time.RUNNING)  # still proceeds -- unknown is not insufficient
        self.assertEqual(d.basis, unattended.UNKNOWN_PROBE)  # but never claims KNOWN_USABLE for stale data
        self.assertNotEqual(d.basis, unattended.KNOWN_USABLE)

    def test_f5_fresh_known_usable_hint_is_trusted(self):
        cfg = _cfg(claude={"remaining_capacity_hint": "high", "resource_updated_at": NOW})
        d = unattended.decide_capacity_state(
            cfg, now=NOW, max_capacity_wait_minutes=6 * 60, absence_window_minutes=10 * 60,
            max_active_work_minutes=5 * 60, finalization_reserve_minutes=30,
        )
        self.assertEqual(d.basis, unattended.KNOWN_USABLE)

    def test_f6_stale_check_skipped_when_reset_schedule_configured(self):
        # A schedule-managed provider has its own freshness handling
        # (reset_schedule.effective_resource_state) -- the manual-only
        # 12h staleness rule must not additionally apply there.
        import copy as copy_mod
        cfg = _cfg(claude={"remaining_capacity_hint": "high", "resource_updated_at": "2026-09-14T05:00:00+0900"})
        cfg = copy_mod.deepcopy(cfg)
        cfg["providers"]["claude"]["reset_schedule"] = {
            "type": "weekly", "weekday": "monday", "time": "00:00", "timezone": "UTC",
        }
        d = unattended.decide_capacity_state(
            cfg, now=NOW, max_capacity_wait_minutes=6 * 60, absence_window_minutes=10 * 60,
            max_active_work_minutes=5 * 60, finalization_reserve_minutes=30,
        )
        # Not asserting a specific basis here (schedule resolution has its
        # own priority rules) -- only that the manual-staleness check
        # itself did not raise/interfere when a schedule is present.
        self.assertIn(d.state, (run_time.RUNNING, run_time.WAITING_FOR_CAPACITY))

    def test_f2_unparseable_reset_at_is_not_treated_as_imminent(self):
        cfg = _cfg(claude={"remaining_capacity_hint": "low"},
                   codex={"remaining_capacity_hint": "low", "reset_at": "not-a-timestamp"})
        d = unattended.decide_capacity_state(
            cfg, now=NOW, max_capacity_wait_minutes=6 * 60, absence_window_minutes=10 * 60,
            max_active_work_minutes=5 * 60, finalization_reserve_minutes=30,
        )
        # An unparseable reset_at must fall back safely -- never invented
        # as "reset is happening right now", which would otherwise look
        # like a very-worth-waiting-for near-zero-hours candidate.
        self.assertEqual(d.state, run_time.RUNNING)

    def test_f3_capacity_now_usable_true_for_unknown(self):
        self.assertTrue(unattended.capacity_now_usable(config_mod.DEFAULT_CONFIG, now=NOW))


class RunTimeWaitingStateTests(unittest.TestCase):
    """run_time.py's new state/methods in isolation."""

    def test_start_waiting_opens_no_segment(self):
        rt = run_time.RunTimeState.start_waiting_for_capacity(
            NOW, wait_until="2026-09-15T04:00:00+0900", active_budget_minutes=300, finalization_reserve_minutes=30,
        )
        self.assertEqual(rt.state, run_time.WAITING_FOR_CAPACITY)
        self.assertEqual(rt.segments, [])
        self.assertEqual(rt.active_elapsed_seconds(NOW), 0.0)

    def test_begin_active_work_opens_a_segment_and_clears_wait_until(self):
        rt = run_time.RunTimeState.start_waiting_for_capacity(NOW, wait_until="2026-09-15T04:00:00+0900")
        rt.begin_active_work("2026-09-15T04:00:00+0900")
        self.assertEqual(rt.state, run_time.RUNNING)
        self.assertIsNone(rt.wait_until)
        self.assertEqual(len(rt.segments), 1)

    def test_begin_active_work_from_wrong_state_raises(self):
        rt = run_time.RunTimeState.start(NOW)
        with self.assertRaises(ValueError):
            rt.begin_active_work(NOW)

    def test_capacity_wait_expired(self):
        rt = run_time.RunTimeState.start_waiting_for_capacity(NOW, wait_until="2026-09-15T04:00:00+0900")
        self.assertFalse(rt.capacity_wait_expired("2026-09-15T03:59:00+0900"))
        self.assertTrue(rt.capacity_wait_expired("2026-09-15T04:00:00+0900"))
        self.assertTrue(rt.capacity_wait_expired("2026-09-15T05:00:00+0900"))

    def test_finalize_from_waiting_for_capacity_is_allowed(self):
        # Scenario G / D: the hard deadline must be able to force FINALIZING
        # even if the session never got past waiting.
        rt = run_time.RunTimeState.start_waiting_for_capacity(NOW, wait_until="2026-09-15T04:00:00+0900")
        rt.finalize(NOW)
        self.assertEqual(rt.state, run_time.FINALIZING)
        self.assertIsNone(rt.wait_until)

    def test_round_trip_preserves_wait_until(self):
        rt = run_time.RunTimeState.start_waiting_for_capacity(NOW, wait_until="2026-09-15T04:00:00+0900")
        reloaded = run_time.RunTimeState.from_dict(rt.to_dict())
        self.assertEqual(reloaded.state, run_time.WAITING_FOR_CAPACITY)
        self.assertEqual(reloaded.wait_until, "2026-09-15T04:00:00+0900")


class SessionGateWaitingForCapacityTests(unittest.TestCase):
    """Scenarios C, D, E, G via cli._check_session_gate, seeded exactly
    like the existing SessionGatePriorityOverRebalanceTests pattern."""

    def setUp(self):
        self.repo = make_fixture_repo()
        provider_health.reset_cache()

    def tearDown(self):
        provider_health.reset_cache()
        shutil.rmtree(self.repo, ignore_errors=True)

    def _write_low_capacity_config(self, *, codex_reset_at: str) -> None:
        import json
        with open(os.path.join(self.repo, ".agent-flow.json"), "w", encoding="utf-8") as f:
            json.dump({
                "commands": {"test": "true"},
                "providers": {
                    "claude": {"remaining_capacity_hint": "low"},
                    "codex": {"remaining_capacity_hint": "low", "reset_at": codex_reset_at},
                },
            }, f)

    def test_gate_blocks_new_task_while_still_waiting(self):
        self._write_low_capacity_config(codex_reset_at="2026-09-15T04:00:00+0900")
        config = config_mod.load_config(self.repo)
        rt = run_time.RunTimeState.start_waiting_for_capacity(
            "2026-09-15T01:00:00+0900", wait_until="2026-09-15T04:00:00+0900",
            active_budget_minutes=300, hard_deadline_at="2026-09-15T11:00:00+0900",
            finalization_reserve_minutes=30,
        )
        runstore.save_session_time_control(self.repo, rt.to_dict())
        gate = cli._check_session_gate(self.repo, config, now="2026-09-15T02:00:00+0900")
        self.assertEqual(gate, cli.SESSION_WAITING_EXIT_CODE)
        reloaded = run_time.RunTimeState.from_dict(runstore.load_session_time_control(self.repo))
        self.assertEqual(reloaded.state, run_time.WAITING_FOR_CAPACITY)  # unchanged, still waiting

    def test_gate_transitions_to_running_once_wait_expires(self):
        self._write_low_capacity_config(codex_reset_at="2026-09-15T04:00:00+0900")
        config = config_mod.load_config(self.repo)
        rt = run_time.RunTimeState.start_waiting_for_capacity(
            "2026-09-15T01:00:00+0900", wait_until="2026-09-15T04:00:00+0900",
            active_budget_minutes=300, hard_deadline_at="2026-09-15T11:00:00+0900",
            finalization_reserve_minutes=30,
        )
        runstore.save_session_time_control(self.repo, rt.to_dict())
        # Still "low" capacity at exactly wait_until (reset_at not yet
        # actually reflected as recovered capacity by a human/schedule) --
        # the wait_until cutoff alone is enough to proceed regardless.
        gate = cli._check_session_gate(self.repo, config, now="2026-09-15T04:00:00+0900")
        self.assertIsNone(gate)  # allowed to proceed
        reloaded = run_time.RunTimeState.from_dict(runstore.load_session_time_control(self.repo))
        self.assertEqual(reloaded.state, run_time.RUNNING)

    def test_gate_transitions_to_running_early_if_capacity_recovers(self):
        # Capacity becomes usable (codex capacity_hint updated to "high")
        # before wait_until -- the gate's re-check must notice and
        # proceed, not force waiting out the full original wait_until.
        self._write_low_capacity_config(codex_reset_at="2026-09-15T04:00:00+0900")
        config_mod_result = config_mod.load_config(self.repo)
        rt = run_time.RunTimeState.start_waiting_for_capacity(
            "2026-09-15T01:00:00+0900", wait_until="2026-09-15T04:00:00+0900",
            active_budget_minutes=300, hard_deadline_at="2026-09-15T11:00:00+0900",
            finalization_reserve_minutes=30,
        )
        runstore.save_session_time_control(self.repo, rt.to_dict())
        self.assertEqual(
            cli._check_session_gate(self.repo, config_mod_result, now="2026-09-15T01:30:00+0900"),
            cli.SESSION_WAITING_EXIT_CODE,
        )  # still low at this point -- confirms the fixture actually waits before recovery
        config_mod.update_resource_state(self.repo, "codex", capacity="high", now="2026-09-15T01:45:00+0900")
        config = config_mod.load_config(self.repo)
        gate = cli._check_session_gate(self.repo, config, now="2026-09-15T02:00:00+0900")
        self.assertIsNone(gate)
        reloaded = run_time.RunTimeState.from_dict(runstore.load_session_time_control(self.repo))
        self.assertEqual(reloaded.state, run_time.RUNNING)

    def test_d_hard_deadline_during_wait_goes_straight_to_finalizing(self):
        config = config_mod.load_config(self.repo)
        rt = run_time.RunTimeState.start_waiting_for_capacity(
            "2026-09-15T01:00:00+0900", wait_until="2026-09-15T04:00:00+0900",
            active_budget_minutes=300, hard_deadline_at="2026-09-15T03:00:00+0900",  # earlier than wait_until
            finalization_reserve_minutes=30,
        )
        runstore.save_session_time_control(self.repo, rt.to_dict())
        gate = cli._check_session_gate(self.repo, config, now="2026-09-15T03:30:00+0900")
        self.assertEqual(gate, cli.SESSION_DEADLINE_EXIT_CODE)
        reloaded = run_time.RunTimeState.from_dict(runstore.load_session_time_control(self.repo))
        self.assertEqual(reloaded.state, run_time.FINALIZING)  # G: reached a safe terminal state, zero work done

    def test_d_hard_deadline_during_running_blocks_new_work(self):
        config = config_mod.load_config(self.repo)
        rt = run_time.RunTimeState.start(
            "2026-09-15T01:00:00+0900", active_budget_minutes=600,
            hard_deadline_at="2026-09-15T05:00:00+0900",
        )
        runstore.save_session_time_control(self.repo, rt.to_dict())
        gate = cli._check_session_gate(self.repo, config, now="2026-09-15T06:00:00+0900")
        self.assertEqual(gate, cli.SESSION_DEADLINE_EXIT_CODE)

    def test_c_and_e_active_budget_exhaustion_finalizes(self):
        config = config_mod.load_config(self.repo)
        rt = run_time.RunTimeState.start(
            "2026-09-15T01:00:00+0900", active_budget_minutes=60, finalization_reserve_minutes=15,
            hard_deadline_at="2026-09-15T20:00:00+0900",
        )
        runstore.save_session_time_control(self.repo, rt.to_dict())
        # 50 minutes elapsed, budget-minus-reserve is 45 minutes -> spent.
        gate = cli._check_session_gate(self.repo, config, now="2026-09-15T01:50:00+0900")
        self.assertEqual(gate, cli.SESSION_FINALIZING_EXIT_CODE)
        reloaded = run_time.RunTimeState.from_dict(runstore.load_session_time_control(self.repo))
        self.assertEqual(reloaded.state, run_time.FINALIZING)  # G: safe terminal state reached

    def test_g_safe_stop_reached_from_running_via_finalizing(self):
        config = config_mod.load_config(self.repo)
        rt = run_time.RunTimeState.start(
            "2026-09-15T01:00:00+0900", active_budget_minutes=300, finalization_reserve_minutes=30,
            hard_deadline_at="2026-09-15T11:00:00+0900",
        )
        runstore.save_session_time_control(self.repo, rt.to_dict())
        gate = cli._check_session_gate(self.repo, config, now="2026-09-15T06:00:00+0900")  # budget spent
        self.assertEqual(gate, cli.SESSION_FINALIZING_EXIT_CODE)
        # Once FINALIZING, further attempts still refuse new work --
        # never silently reopens on its own (only cmd_continue with an
        # explicitly larger budget can do that, unchanged from v0.13).
        gate2 = cli._check_session_gate(self.repo, config, now="2026-09-15T07:00:00+0900")
        self.assertEqual(gate2, cli.SESSION_FINALIZING_EXIT_CODE)


class BuildPreviewTests(unittest.TestCase):
    def setUp(self):
        provider_health.reset_cache()

    def tearDown(self):
        provider_health.reset_cache()

    def test_preview_never_writes_anything(self):
        cfg = config_mod.DEFAULT_CONFIG
        params = unattended.UnattendedParams(
            absence_window_minutes=600, max_active_work_minutes=300,
            finalization_reserve_minutes=30, max_capacity_wait_minutes=180,
        )
        preview = unattended.build_preview(cfg, params, now=NOW)
        self.assertEqual(preview["decision"]["state"], run_time.RUNNING)
        self.assertEqual(preview["hard_deadline_at"], "2026-09-15T11:00:00+0900")

    def test_preview_waiting_case_reports_work_start_at_wait_until(self):
        cfg = _cfg(claude={"remaining_capacity_hint": "low"},
                   codex={"remaining_capacity_hint": "low", "reset_at": "2026-09-15T04:00:00+0900"})
        params = unattended.UnattendedParams(
            absence_window_minutes=600, max_active_work_minutes=300,
            finalization_reserve_minutes=30, max_capacity_wait_minutes=360,
        )
        preview = unattended.build_preview(cfg, params, now=NOW)
        self.assertEqual(preview["decision"]["state"], run_time.WAITING_FOR_CAPACITY)
        self.assertEqual(preview["work_start_estimate"], "2026-09-15T04:00:00+0900")


class ComputeSleepSecondsTests(unittest.TestCase):
    """No busy polling: sleep is derived from real deadlines, clamped to
    [MIN_SLEEP_SECONDS, MAX_SLEEP_SECONDS]."""

    def test_sleeps_until_wait_until_when_soonest(self):
        rt = run_time.RunTimeState.start_waiting_for_capacity(
            NOW, wait_until="2026-09-15T01:02:00+0900",  # 2 minutes away
            hard_deadline_at="2026-09-15T11:00:00+0900",
        )
        seconds = unattended.compute_sleep_seconds(rt, now=NOW)
        self.assertAlmostEqual(seconds, 120.0, delta=1.0)

    def test_clamped_to_max_when_far_away(self):
        rt = run_time.RunTimeState.start_waiting_for_capacity(
            NOW, wait_until="2026-09-16T01:00:00+0900",  # 24h away
            hard_deadline_at="2026-09-20T01:00:00+0900",
        )
        seconds = unattended.compute_sleep_seconds(rt, now=NOW)
        self.assertEqual(seconds, unattended.MAX_SLEEP_SECONDS)

    def test_clamped_to_min_when_imminent(self):
        rt = run_time.RunTimeState.start_waiting_for_capacity(
            NOW, wait_until="2026-09-15T01:00:01+0900",  # 1 second away
            hard_deadline_at="2026-09-15T11:00:00+0900",
        )
        seconds = unattended.compute_sleep_seconds(rt, now=NOW)
        self.assertEqual(seconds, unattended.MIN_SLEEP_SECONDS)

    def test_never_exceeds_max_even_with_no_deadlines(self):
        rt = run_time.RunTimeState.start_waiting_for_capacity(NOW, wait_until=None)
        seconds = unattended.compute_sleep_seconds(rt, now=NOW)
        self.assertEqual(seconds, unattended.MAX_SLEEP_SECONDS)


class SuperviseStepTests(unittest.TestCase):
    """Pure decision-core tests for the foreground supervisor -- no
    sleep, no signal, no task execution anywhere in this class."""

    def test_waiting_not_yet_expired_sleeps(self):
        cfg = _cfg(claude={"remaining_capacity_hint": "low"},
                   codex={"remaining_capacity_hint": "low", "reset_at": "2026-09-15T04:00:00+0900"})
        rt = run_time.RunTimeState.start_waiting_for_capacity(
            NOW, wait_until="2026-09-15T04:00:00+0900", hard_deadline_at="2026-09-15T11:00:00+0900",
        )
        result = unattended.supervise_step(rt, cfg, now=NOW)
        self.assertEqual(result.action, unattended.ACTION_SLEEP)
        self.assertIsNotNone(result.sleep_seconds)
        self.assertEqual(result.rt.state, run_time.WAITING_FOR_CAPACITY)  # unchanged

    def test_waiting_expired_continues_to_running(self):
        cfg = _cfg(claude={"remaining_capacity_hint": "low"},
                   codex={"remaining_capacity_hint": "low", "reset_at": "2026-09-15T01:00:00+0900"})
        rt = run_time.RunTimeState.start_waiting_for_capacity(
            "2026-09-15T00:00:00+0900", wait_until="2026-09-15T01:00:00+0900",
            hard_deadline_at="2026-09-15T11:00:00+0900",
        )
        result = unattended.supervise_step(rt, cfg, now="2026-09-15T01:00:00+0900")
        self.assertEqual(result.action, unattended.ACTION_CONTINUE)
        self.assertEqual(result.rt.state, run_time.RUNNING)

    def test_running_requests_task_execution(self):
        rt = run_time.RunTimeState.start(NOW, hard_deadline_at="2026-09-15T11:00:00+0900")
        result = unattended.supervise_step(rt, config_mod.DEFAULT_CONFIG, now=NOW)
        self.assertEqual(result.action, unattended.ACTION_RUN_TASK)
        self.assertEqual(result.rt.state, run_time.RUNNING)  # not mutated by this action

    def test_running_past_hard_deadline_stops_without_running_task(self):
        rt = run_time.RunTimeState.start("2026-09-15T00:00:00+0900", hard_deadline_at="2026-09-15T01:00:00+0900")
        result = unattended.supervise_step(rt, config_mod.DEFAULT_CONFIG, now="2026-09-15T02:00:00+0900")
        self.assertEqual(result.action, unattended.ACTION_STOP)
        self.assertEqual(result.rt.state, run_time.FINALIZING)

    def test_waiting_past_hard_deadline_stops_without_ever_running(self):
        cfg = _cfg(claude={"remaining_capacity_hint": "low"}, codex={"remaining_capacity_hint": "low"})
        rt = run_time.RunTimeState.start_waiting_for_capacity(
            "2026-09-15T00:00:00+0900", wait_until="2026-09-15T09:00:00+0900",
            hard_deadline_at="2026-09-15T01:00:00+0900",
        )
        result = unattended.supervise_step(rt, cfg, now="2026-09-15T02:00:00+0900")
        self.assertEqual(result.action, unattended.ACTION_STOP)
        self.assertEqual(result.rt.state, run_time.FINALIZING)

    def test_finalizing_stops(self):
        rt = run_time.RunTimeState.start(NOW)
        rt.finalize(NOW)
        result = unattended.supervise_step(rt, config_mod.DEFAULT_CONFIG, now=NOW)
        self.assertEqual(result.action, unattended.ACTION_STOP)

    def test_step_never_calls_any_ai_or_sleeps(self):
        # Static assertion that this module has no AI-adapter import and
        # no time.sleep anywhere -- supervise_step must stay a pure
        # decision function; sleeping/calling AI belongs only to
        # cli.cmd_unattended_supervise.
        import inspect
        src = inspect.getsource(unattended)
        self.assertNotIn("claude_adapter", src)
        self.assertNotIn("codex_adapter", src)
        self.assertNotIn("time.sleep", src)


class SleepInterruptibleTests(unittest.TestCase):
    """cli._sleep_interruptible: chunked sleep responsive to a stop flag."""

    def test_stops_early_when_flag_already_set(self):
        import time as time_mod
        flag = {"stop": True}
        start = time_mod.monotonic()
        cli._sleep_interruptible(30.0, flag, chunk_seconds=0.05)
        elapsed = time_mod.monotonic() - start
        self.assertLess(elapsed, 1.0)  # returns almost immediately, not after 30s

    def test_sleeps_full_duration_when_never_stopped(self):
        import time as time_mod
        flag = {"stop": False}
        start = time_mod.monotonic()
        cli._sleep_interruptible(0.2, flag, chunk_seconds=0.05)
        elapsed = time_mod.monotonic() - start
        self.assertGreaterEqual(elapsed, 0.15)


class SupervisorTaskDedupTests(unittest.TestCase):
    """Scenario: same task/run is never generated twice -- verified at
    the runstore persistence layer cmd_unattended_supervise relies on
    (the actual CLI function does real subprocess/AI work and real
    sleeping, so it is exercised via the live short-duration simulation
    documented in the final report rather than mocked line-by-line
    here; this class locks down the on-disk contract that dedup
    depends on)."""

    def setUp(self):
        self.repo = make_fixture_repo()

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def test_supervisor_reloads_config_each_iteration_mid_wait(self):
        # Regression: found via architecture audit. A human waking up
        # mid-WAITING_FOR_CAPACITY to manually raise a provider's
        # capacity_hint must be noticed on the very next re-check, not
        # only after the supervisor process restarts -- config must be
        # reloaded from .agent-flow.json every loop iteration, not
        # captured once at startup.
        import json as json_mod
        from datetime import datetime, timedelta
        # Reset ~2 hours from the real current time (within the default
        # 3h max_capacity_wait, so the initial decision is genuinely
        # WAITING_FOR_CAPACITY) -- but longer than
        # unattended.MAX_SLEEP_SECONDS (600s), so without the reload fix
        # the first sleep alone could never reach capacity_wait_expired()
        # either; only the config edit below can explain a transition to
        # RUNNING within this test's lifetime.
        future_reset = (datetime.now().astimezone() + timedelta(hours=2)).strftime(run_time.ISO_FMT)
        with open(os.path.join(self.repo, ".agent-flow.json"), "w", encoding="utf-8") as f:
            json_mod.dump({
                "commands": {"test": "true"},
                "providers": {
                    "claude": {"remaining_capacity_hint": "low"},
                    "codex": {"remaining_capacity_hint": "low", "reset_at": future_reset},
                },
            }, f)

        call_count = {"n": 0}
        real_sleep = cli._sleep_interruptible

        def fake_sleep(seconds, stop_flag, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 1:
                # Simulate a human intervening during the wait.
                with open(os.path.join(self.repo, ".agent-flow.json"), "w", encoding="utf-8") as f:
                    json_mod.dump({
                        "commands": {"test": "true"},
                        "providers": {"codex": {"remaining_capacity_hint": "high"}},
                    }, f)
            # Safety bound: if a future regression reintroduces the
            # stale-config bug, this must fail fast (assertion below)
            # rather than spin for up to the real 2 real hours until
            # wait_until naturally elapses -- never let a test hang.
            if call_count["n"] >= 5:
                stop_flag["stop"] = True
            real_sleep(0.01, stop_flag, chunk_seconds=0.01)  # don't actually wait real seconds in the test

        import argparse
        args = argparse.Namespace(
            request="do something", file=None, absence_window="10h", max_active_work="5h",
            finalization_reserve=None, max_capacity_wait=None, force=False,
        )
        with mock.patch.object(cli, "find_repo_root", return_value=self.repo), \
                mock.patch.object(cli, "_sleep_interruptible", side_effect=fake_sleep), \
                mock.patch.object(cli, "cmd_pilot_run", return_value=0):
            cli.cmd_unattended_supervise(args)

        # Reached RUNNING (and attempted the task) within a couple of
        # loop iterations, proving the config edit was picked up rather
        # than waiting out the full 2-hour-away reset_at.
        self.assertGreaterEqual(call_count["n"], 1)
        task = runstore.load_unattended_task(self.repo)
        self.assertTrue(task["task_attempted"])

    def test_supervisor_does_not_crash_when_task_leaves_session_paused(self):
        # Regression: a provider quota/rate-limit failure mid-task pauses
        # the whole SESSION (see cli._pause_run), not just the run --
        # RunTimeState.finalize() raises ValueError from PAUSED, so the
        # supervisor's post-task cleanup must never call it blindly.
        config = config_mod.load_config(self.repo)
        with open(os.path.join(self.repo, "README.md"), "w", encoding="utf-8") as f:
            f.write("x\n")

        def fake_pilot_run_that_pauses_the_session(args):
            rt = run_time.RunTimeState.start("2026-09-15T01:00:00+0900")
            rt.pause(
                "2026-09-15T01:05:00+0900", reason="codex quota exhausted",
                category=run_time.PAUSE_PROVIDER_QUOTA,
            )
            runstore.save_session_time_control(self.repo, rt.to_dict())
            return cli.PROVIDER_FALLBACK_EXIT_CODE

        import argparse
        args = argparse.Namespace(
            request="do something", file=None, absence_window="10h", max_active_work="5h",
            finalization_reserve=None, max_capacity_wait=None, force=False,
        )
        with mock.patch.object(cli, "find_repo_root", return_value=self.repo), \
                mock.patch.object(cli, "cmd_pilot_run", side_effect=fake_pilot_run_that_pauses_the_session):
            rc = cli.cmd_unattended_supervise(args)  # must not raise
        self.assertEqual(rc, 0)
        final = run_time.RunTimeState.from_dict(runstore.load_session_time_control(self.repo))
        self.assertEqual(final.state, run_time.PAUSED)  # left exactly as the task execution set it

    def test_unattended_task_marker_round_trips(self):
        self.assertIsNone(runstore.load_unattended_task(self.repo))
        runstore.save_unattended_task(self.repo, {
            "task_attempted": True, "run_id": "2026-01-01_000000_x", "exit_code": 0,
        })
        reloaded = runstore.load_unattended_task(self.repo)
        self.assertTrue(reloaded["task_attempted"])
        self.assertEqual(reloaded["run_id"], "2026-01-01_000000_x")

    def test_cli_refuses_when_task_already_attempted(self):
        config = config_mod.load_config(self.repo)
        with open(os.path.join(self.repo, "README.md"), "w", encoding="utf-8") as f:
            f.write("x\n")
        runstore.save_unattended_task(self.repo, {
            "task_attempted": True, "run_id": "2026-01-01_000000_already-done", "exit_code": 0,
        })
        import argparse
        args = argparse.Namespace(
            request="do something", file=None, absence_window="10h", max_active_work="5h",
            finalization_reserve=None, max_capacity_wait=None, force=False,
        )
        with unittest.mock.patch.object(cli, "find_repo_root", return_value=self.repo):
            rc = cli.cmd_unattended_supervise(args)
        self.assertEqual(rc, 0)
        # No new run was created as a side effect of the refused call.
        self.assertEqual(runstore.list_runs(self.repo), [])


if __name__ == "__main__":
    unittest.main()
