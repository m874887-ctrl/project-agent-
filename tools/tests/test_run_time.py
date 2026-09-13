"""run_time.py: active-time budget vs. hard wall-clock deadline.

Every test drives RunTimeState with explicit injected timestamps --
no sleep, no real clock dependency. This is the exact scenario set the
v0.12 brief asked to pin: normal active run, quota pause, a multi-hour
pause, resume, pause-time excluded from active elapsed, hard deadline
still advancing during a pause, and the finalization reserve.
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from agent_flow import run_time  # noqa: E402


class NormalActiveRunTests(unittest.TestCase):
    def test_active_elapsed_grows_with_wall_clock_while_running(self):
        rt = run_time.RunTimeState.start("2026-09-14T20:00:00+0900", active_budget_minutes=300)
        self.assertEqual(rt.state, run_time.RUNNING)
        self.assertAlmostEqual(rt.active_elapsed_seconds("2026-09-14T22:00:00+0900"), 2 * 3600)

    def test_remaining_active_budget_shrinks_as_time_passes(self):
        rt = run_time.RunTimeState.start("2026-09-14T20:00:00+0900", active_budget_minutes=300)
        remaining = rt.remaining_active_budget_seconds("2026-09-14T22:00:00+0900")
        self.assertAlmostEqual(remaining, 3 * 3600)  # 5h budget - 2h elapsed

    def test_should_start_new_task_true_well_within_budget(self):
        rt = run_time.RunTimeState.start("2026-09-14T20:00:00+0900", active_budget_minutes=300, finalization_reserve_minutes=30)
        self.assertTrue(rt.should_start_new_task("2026-09-14T21:00:00+0900"))


class QuotaPauseTests(unittest.TestCase):
    def test_pause_closes_the_open_segment_and_records_reason(self):
        rt = run_time.RunTimeState.start("2026-09-14T20:00:00+0900", active_budget_minutes=300)
        rt.pause("2026-09-14T22:00:00+0900", reason="PROVIDER_QUOTA_EXHAUSTED:claude",
                 provider_state={"claude": "PROVIDER_QUOTA_EXHAUSTED"})
        self.assertEqual(rt.state, run_time.PAUSED)
        self.assertEqual(rt.pause_reason, "PROVIDER_QUOTA_EXHAUSTED:claude")
        self.assertEqual(rt.paused_at, "2026-09-14T22:00:00+0900")
        self.assertEqual(rt.segments[-1].ended_at, "2026-09-14T22:00:00+0900")

    def test_cannot_pause_an_already_paused_run(self):
        rt = run_time.RunTimeState.start("2026-09-14T20:00:00+0900")
        rt.pause("2026-09-14T21:00:00+0900", reason="x")
        with self.assertRaises(ValueError):
            rt.pause("2026-09-14T21:30:00+0900", reason="y")

    def test_should_start_new_task_false_while_paused(self):
        rt = run_time.RunTimeState.start("2026-09-14T20:00:00+0900", active_budget_minutes=300)
        rt.pause("2026-09-14T21:00:00+0900", reason="x")
        self.assertFalse(rt.should_start_new_task("2026-09-14T21:05:00+0900"))


class MultiHourPauseAndResumeTests(unittest.TestCase):
    def test_active_elapsed_excludes_a_six_hour_pause_gap(self):
        rt = run_time.RunTimeState.start("2026-09-14T20:00:00+0900", active_budget_minutes=300)
        rt.pause("2026-09-14T22:00:00+0900", reason="PROVIDER_QUOTA_EXHAUSTED:claude")  # 2h active so far
        # 6-hour real-world gap while paused.
        rt.resume("2026-09-15T04:00:00+0900")
        # 1 more hour of real work after resuming.
        elapsed = rt.active_elapsed_seconds("2026-09-15T05:00:00+0900")
        self.assertAlmostEqual(elapsed, 3 * 3600)  # 2h + 1h, NOT 2h + 6h + 1h

    def test_this_is_the_exact_worked_example_from_the_brief(self):
        # "active budget = 5h; 2h work; 6h quota pause; resume ->
        # active remaining should be ~3h."
        rt = run_time.RunTimeState.start("2026-09-14T20:00:00+0900", active_budget_minutes=300)
        rt.pause("2026-09-14T22:00:00+0900", reason="PROVIDER_QUOTA_EXHAUSTED:claude")
        rt.resume("2026-09-15T04:00:00+0900")
        remaining = rt.remaining_active_budget_seconds("2026-09-15T04:00:01+0900")
        self.assertAlmostEqual(remaining, 3 * 3600, delta=5)

    def test_resume_opens_a_new_segment_and_clears_pause_fields(self):
        rt = run_time.RunTimeState.start("2026-09-14T20:00:00+0900")
        rt.pause("2026-09-14T21:00:00+0900", reason="x", provider_state={"claude": "RATE_LIMIT"})
        rt.resume("2026-09-15T03:00:00+0900")
        self.assertEqual(rt.state, run_time.RUNNING)
        self.assertIsNone(rt.pause_reason)
        self.assertIsNone(rt.pause_provider_state)
        self.assertIsNone(rt.paused_at)
        self.assertEqual(len(rt.segments), 2)
        self.assertIsNone(rt.segments[-1].ended_at)

    def test_cannot_resume_a_run_that_is_not_paused(self):
        rt = run_time.RunTimeState.start("2026-09-14T20:00:00+0900")
        with self.assertRaises(ValueError):
            rt.resume("2026-09-14T21:00:00+0900")


class HardDeadlineTests(unittest.TestCase):
    def test_hard_deadline_advances_during_a_pause_unlike_active_time(self):
        rt = run_time.RunTimeState.start(
            "2026-09-14T20:00:00+0900", active_budget_minutes=300,
            hard_deadline_at="2026-09-15T02:00:00+0900",  # Tuesday-equivalent hard cutoff
        )
        rt.pause("2026-09-14T22:00:00+0900", reason="PROVIDER_QUOTA_EXHAUSTED:claude")
        # Still well before the hard deadline while paused.
        self.assertFalse(rt.past_hard_deadline("2026-09-15T00:00:00+0900"))
        # Now past it -- still paused, never resumed, but hard deadline
        # doesn't care about pause state.
        self.assertTrue(rt.past_hard_deadline("2026-09-15T03:00:00+0900"))

    def test_should_start_new_task_false_once_past_hard_deadline_even_with_active_budget_left(self):
        rt = run_time.RunTimeState.start(
            "2026-09-14T20:00:00+0900", active_budget_minutes=600,  # 10h active budget, plenty left
            hard_deadline_at="2026-09-14T21:00:00+0900",  # but only 1h of wall clock allowed
        )
        self.assertFalse(rt.should_start_new_task("2026-09-14T22:00:00+0900"))

    def test_no_hard_deadline_configured_never_blocks(self):
        rt = run_time.RunTimeState.start("2026-09-14T20:00:00+0900")
        self.assertFalse(rt.past_hard_deadline("2027-01-01T00:00:00+0900"))


class FinalizationReserveTests(unittest.TestCase):
    def test_should_start_new_task_false_once_only_the_reserve_remains(self):
        rt = run_time.RunTimeState.start(
            "2026-09-14T20:00:00+0900", active_budget_minutes=300, finalization_reserve_minutes=30,
        )
        # 4h30m elapsed of a 5h budget -- exactly the reserve boundary.
        self.assertFalse(rt.should_start_new_task("2026-09-15T00:30:00+0900"))

    def test_should_start_new_task_true_just_before_the_reserve_boundary(self):
        rt = run_time.RunTimeState.start(
            "2026-09-14T20:00:00+0900", active_budget_minutes=300, finalization_reserve_minutes=30,
        )
        self.assertTrue(rt.should_start_new_task("2026-09-15T00:29:00+0900"))

    def test_remaining_after_reserve_is_smaller_than_raw_remaining(self):
        rt = run_time.RunTimeState.start(
            "2026-09-14T20:00:00+0900", active_budget_minutes=300, finalization_reserve_minutes=30,
        )
        now = "2026-09-14T21:00:00+0900"
        raw = rt.remaining_active_budget_seconds(now)
        after_reserve = rt.remaining_active_budget_seconds_after_reserve(now)
        self.assertAlmostEqual(raw - after_reserve, 30 * 60)


class PauseCategoryTests(unittest.TestCase):
    """v0.13: pause_category distinguishes a provider-capacity pause
    (expected to resolve with real wall-clock time) from an
    active-budget-exhaustion pause (must NOT resolve on its own --
    cli.cmd_continue refuses unless the budget was actually raised)."""

    def test_provider_quota_pause_records_its_category_and_no_budget_snapshot(self):
        rt = run_time.RunTimeState.start("2026-09-14T20:00:00+0900", active_budget_minutes=300)
        rt.pause("2026-09-14T21:00:00+0900", reason="claude quota exhausted", category=run_time.PAUSE_PROVIDER_QUOTA)
        self.assertEqual(rt.pause_category, run_time.PAUSE_PROVIDER_QUOTA)
        self.assertIsNone(rt.budget_minutes_at_pause)

    def test_active_budget_pause_snapshots_the_budget_in_effect_at_pause_time(self):
        rt = run_time.RunTimeState.start("2026-09-14T20:00:00+0900", active_budget_minutes=300)
        rt.pause("2026-09-15T01:00:00+0900", reason="budget exhausted", category=run_time.PAUSE_ACTIVE_BUDGET_EXHAUSTED)
        self.assertEqual(rt.pause_category, run_time.PAUSE_ACTIVE_BUDGET_EXHAUSTED)
        self.assertEqual(rt.budget_minutes_at_pause, 300)

    def test_resume_clears_category_and_budget_snapshot(self):
        rt = run_time.RunTimeState.start("2026-09-14T20:00:00+0900", active_budget_minutes=300)
        rt.pause("2026-09-15T01:00:00+0900", reason="x", category=run_time.PAUSE_ACTIVE_BUDGET_EXHAUSTED)
        rt.resume("2026-09-15T02:00:00+0900")
        self.assertIsNone(rt.pause_category)
        self.assertIsNone(rt.budget_minutes_at_pause)

    def test_default_category_is_manual_for_backward_compatible_calls(self):
        rt = run_time.RunTimeState.start("2026-09-14T20:00:00+0900")
        rt.pause("2026-09-14T21:00:00+0900", reason="no category given")
        self.assertEqual(rt.pause_category, run_time.PAUSE_MANUAL)

    def test_pause_category_and_budget_snapshot_roundtrip(self):
        rt = run_time.RunTimeState.start("2026-09-14T20:00:00+0900", active_budget_minutes=300)
        rt.pause("2026-09-15T01:00:00+0900", reason="x", category=run_time.PAUSE_ACTIVE_BUDGET_EXHAUSTED)
        restored = run_time.RunTimeState.from_dict(rt.to_dict())
        self.assertEqual(restored.pause_category, run_time.PAUSE_ACTIVE_BUDGET_EXHAUSTED)
        self.assertEqual(restored.budget_minutes_at_pause, 300)


class ReopenWithNewBudgetTests(unittest.TestCase):
    """v0.13: the only path back from FINALIZING (reached because the
    active budget was spent) to RUNNING -- and it must never silently
    grant more time on the same, already-exhausted budget."""

    def test_reopen_with_a_larger_budget_returns_to_running(self):
        rt = run_time.RunTimeState.start("2026-09-14T20:00:00+0900", active_budget_minutes=300, finalization_reserve_minutes=30)
        rt.finalize("2026-09-15T00:30:00+0900")
        rt.reopen_with_new_budget(600)
        self.assertEqual(rt.state, run_time.RUNNING)
        self.assertEqual(rt.active_budget_minutes, 600)

    def test_reopen_refuses_the_same_budget(self):
        rt = run_time.RunTimeState.start("2026-09-14T20:00:00+0900", active_budget_minutes=300)
        rt.finalize("2026-09-15T00:30:00+0900")
        with self.assertRaises(ValueError):
            rt.reopen_with_new_budget(300)

    def test_reopen_refuses_a_smaller_budget(self):
        rt = run_time.RunTimeState.start("2026-09-14T20:00:00+0900", active_budget_minutes=300)
        rt.finalize("2026-09-15T00:30:00+0900")
        with self.assertRaises(ValueError):
            rt.reopen_with_new_budget(100)

    def test_reopen_only_valid_from_finalizing(self):
        rt = run_time.RunTimeState.start("2026-09-14T20:00:00+0900", active_budget_minutes=300)
        with self.assertRaises(ValueError):
            rt.reopen_with_new_budget(600)  # still RUNNING, never finalized


class StateTransitionAndSerializationTests(unittest.TestCase):
    def test_finalize_then_finish_reaches_done(self):
        rt = run_time.RunTimeState.start("2026-09-14T20:00:00+0900")
        rt.finalize("2026-09-14T23:00:00+0900")
        self.assertEqual(rt.state, run_time.FINALIZING)
        rt.finish("2026-09-14T23:30:00+0900")
        self.assertEqual(rt.state, run_time.DONE)

    def test_finish_with_failed_flag_reaches_failed(self):
        rt = run_time.RunTimeState.start("2026-09-14T20:00:00+0900")
        rt.finish("2026-09-14T21:00:00+0900", failed=True)
        self.assertEqual(rt.state, run_time.FAILED)

    def test_roundtrips_through_to_dict_from_dict(self):
        rt = run_time.RunTimeState.start(
            "2026-09-14T20:00:00+0900", active_budget_minutes=300,
            hard_deadline_at="2026-09-15T02:00:00+0900", finalization_reserve_minutes=30,
        )
        rt.pause("2026-09-14T22:00:00+0900", reason="PROVIDER_QUOTA_EXHAUSTED:claude", provider_state={"claude": "PROVIDER_QUOTA_EXHAUSTED"})
        restored = run_time.RunTimeState.from_dict(rt.to_dict())
        self.assertEqual(restored.state, run_time.PAUSED)
        self.assertEqual(restored.pause_reason, "PROVIDER_QUOTA_EXHAUSTED:claude")
        self.assertEqual(len(restored.segments), 1)
        self.assertAlmostEqual(
            restored.active_elapsed_seconds("2026-09-14T23:00:00+0900"),
            rt.active_elapsed_seconds("2026-09-14T23:00:00+0900"),
        )


if __name__ == "__main__":
    unittest.main()
