"""deadline.py: wall-clock-only long-run deadline tracking.

Pins the exact motivating scenario from docs/AGENT_FLOW.md's Night Ops
retrospective: a 5-hour budget with the last 30 minutes reserved for
finalization (tests/report), and the requirement that this is computed
from real timestamps, never from the AI's own step/time bookkeeping.
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from agent_flow import deadline  # noqa: E402


class PlanDeadlineTests(unittest.TestCase):
    def test_five_hour_run_reserves_the_last_30_minutes(self):
        plan = deadline.plan_deadline(
            started_at="2026-09-13T20:00:00+0900", total_minutes=300, finalization_reserved_minutes=30,
        )
        self.assertEqual(plan.deadline_at, "2026-09-14T01:00:00+0900")
        self.assertEqual(plan.stop_new_tasks_at, "2026-09-14T00:30:00+0900")

    def test_rejects_a_reserved_tail_that_is_not_smaller_than_the_whole_budget(self):
        with self.assertRaises(ValueError):
            deadline.plan_deadline(started_at="2026-09-13T20:00:00+0900", total_minutes=30, finalization_reserved_minutes=30)
        with self.assertRaises(ValueError):
            deadline.plan_deadline(started_at="2026-09-13T20:00:00+0900", total_minutes=30, finalization_reserved_minutes=45)


class CheckDeadlineTests(unittest.TestCase):
    def setUp(self):
        self.plan = deadline.plan_deadline(
            started_at="2026-09-13T20:00:00+0900", total_minutes=300, finalization_reserved_minutes=30,
        )

    def test_well_before_either_threshold(self):
        status = deadline.check_deadline(self.plan, now="2026-09-13T21:00:00+0900")
        self.assertFalse(status["past_stop_new_tasks_at"])
        self.assertFalse(status["past_deadline"])
        self.assertAlmostEqual(status["minutes_until_stop_new_tasks"], 210.0)

    def test_past_stop_new_tasks_but_not_past_deadline_mirrors_the_reserved_finalization_window(self):
        status = deadline.check_deadline(self.plan, now="2026-09-14T00:45:00+0900")
        self.assertTrue(status["past_stop_new_tasks_at"])
        self.assertFalse(status["past_deadline"])
        self.assertAlmostEqual(status["minutes_until_deadline"], 15.0)

    def test_past_deadline_after_the_full_budget_including_reserved_time_is_spent(self):
        status = deadline.check_deadline(self.plan, now="2026-09-14T01:30:00+0900")
        self.assertTrue(status["past_stop_new_tasks_at"])
        self.assertTrue(status["past_deadline"])

    def test_uses_real_current_time_when_now_is_not_given(self):
        # This is the actual wall clock, not a caller-supplied fake -- a
        # plan started far in the past must already read as past-deadline.
        old_plan = deadline.plan_deadline(
            started_at="2000-01-01T00:00:00+0000", total_minutes=60, finalization_reserved_minutes=10,
        )
        status = deadline.check_deadline(old_plan)
        self.assertTrue(status["past_deadline"])


if __name__ == "__main__":
    unittest.main()
