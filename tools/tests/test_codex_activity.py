"""codex_activity.py: best-effort parsing of a real `codex exec --json`
transcript into measured (event-derived) and heuristic (shell-text-
parsed) activity figures.

tests/fixtures/real_codex_output_sample.log is a real, unmodified
`codex_output.log` produced by an actual `agent-flow run` against a
throwaway dummy repo (v0.11 diagnosis run, 2026-09-14) -- not
synthesized. It shows Codex searching for docs/AI_HANDOFF.md and a
report template that did not exist in that repo, reading several files
(one of them, its own just-written report, twice), and one final
turn.completed usage event. Values asserted below were independently
counted by hand from this same file before being encoded as tests.
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from agent_flow import codex_activity  # noqa: E402

_FIXTURE_PATH = os.path.join(os.path.dirname(__file__), "fixtures", "real_codex_output_sample.log")


def _load_real_log() -> str:
    with open(_FIXTURE_PATH, "r", encoding="utf-8") as f:
        return f.read()


class AnalyzeCodexLogTests(unittest.TestCase):
    def setUp(self):
        self.log_text = _load_real_log()

    def test_measured_event_counts_match_the_real_transcript(self):
        activity = codex_activity.analyze_codex_log(self.log_text)
        self.assertTrue(activity.parse_ok)
        self.assertEqual(activity.command_execution_count, 6)
        self.assertEqual(activity.file_change_count, 2)
        self.assertEqual(activity.turn_count, 1)

    def test_usage_is_reported_verbatim_from_the_turn_completed_event(self):
        activity = codex_activity.analyze_codex_log(self.log_text)
        self.assertEqual(activity.usage, {
            "input_tokens": 165540, "cached_input_tokens": 133504,
            "cache_write_input_tokens": 0, "output_tokens": 1878, "reasoning_output_tokens": 271,
        })

    def test_heuristic_search_count_finds_rg_and_find_commands(self):
        activity = codex_activity.analyze_codex_log(self.log_text)
        # rg --files (1), find docs/+find AGENTS.md (1 command, 2
        # occurrences), find __pycache__ -type f -delete during cleanup
        # (1) -- three distinct command_execution items match.
        self.assertEqual(activity.extra_search_count, 3)

    def test_heuristic_read_targets_include_files_that_do_not_exist_in_the_repo(self):
        activity = codex_activity.analyze_codex_log(self.log_text)
        # These two were referenced by agent-flow's own (pre-fix) prompt
        # but never existed in the dummy repo -- exactly the wasted-read
        # problem this diagnosis pass exists to surface.
        self.assertIn("docs/AI_HANDOFF.md", activity.read_files)
        self.assertIn("docs/agent_reports/templates/codex_report_template.md", activity.read_files)
        self.assertIn("app.py", activity.read_files)
        self.assertIn("test_app.py", activity.read_files)

    def test_repeated_read_is_detected_for_the_self_written_report(self):
        activity = codex_activity.analyze_codex_log(self.log_text)
        # docs/agent_reports/codex/latest.md is read twice (mid-way and
        # at the end) -- the one genuine repeat in this real transcript.
        self.assertEqual(activity.repeated_file_read_count, 1)
        self.assertGreater(activity.repeated_read_bytes, 0)

    def test_total_command_output_bytes_is_measured_not_estimated(self):
        activity = codex_activity.analyze_codex_log(self.log_text)
        # Exact sum of every command_execution item's aggregated_output
        # length in the fixture, counted independently by hand.
        self.assertEqual(activity.total_command_output_bytes, 2854)

    def test_log_with_no_json_stdout_reports_parse_ok_false_not_zero_confidently(self):
        activity = codex_activity.analyze_codex_log(
            "$ codex exec\ncwd: /x\nexit_code: 1\n\n--- stdout ---\n\n--- stderr ---\nboom\n"
        )
        self.assertFalse(activity.parse_ok)
        self.assertEqual(activity.command_execution_count, 0)
        self.assertTrue(activity.notes)

    def test_log_missing_stdout_section_entirely_is_handled(self):
        activity = codex_activity.analyze_codex_log("not a run_logged() transcript at all")
        self.assertFalse(activity.parse_ok)

    def test_to_dict_is_json_serializable(self):
        import json
        activity = codex_activity.analyze_codex_log(self.log_text)
        json.dumps(activity.to_dict())  # must not raise


if __name__ == "__main__":
    unittest.main()
