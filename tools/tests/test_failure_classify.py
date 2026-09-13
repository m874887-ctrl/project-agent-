"""failure_classify: heuristic categorization of a failed AI CLI call.

Added after the 2026-09-13 unattended run, where a Claude usage-limit
exhaustion was recorded identically to any other failure. These tests pin
the four required categories and the "never claim certainty" fallback.
"""
from __future__ import annotations

import os
import sys
import unittest
from dataclasses import dataclass
from typing import Optional

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from agent_flow import failure_classify as fc  # noqa: E402


@dataclass
class FakeResult:
    stdout: str = ""
    stderr: str = ""
    error: Optional[str] = None
    exit_code: Optional[int] = 1
    timed_out: bool = False


class ClassifyTextTests(unittest.TestCase):
    def test_quota_exhaustion_english(self):
        self.assertEqual(fc.classify_text("Error: you have exceeded your usage limit for this period"), fc.PROVIDER_QUOTA_EXHAUSTED)

    def test_quota_exhaustion_japanese_matches_the_actual_phrase_seen_in_this_project(self):
        # Verbatim phrase from this project's own mid-session interruption:
        # "作業中に利用制限に達しましたが、現在はリセットされています。"
        self.assertEqual(fc.classify_text("利用制限に達しました"), fc.PROVIDER_QUOTA_EXHAUSTED)

    def test_rate_limit(self):
        self.assertEqual(fc.classify_text("HTTP 429 Too Many Requests"), fc.RATE_LIMIT)

    def test_context_limit(self):
        self.assertEqual(fc.classify_text("This model's maximum context length is 200000 tokens"), fc.CONTEXT_LIMIT)

    def test_quota_checked_before_generic_rate_limit_bucket(self):
        # "usage limit" contains the word "limit" but must not fall into
        # RATE_LIMIT -- quota patterns are checked first.
        self.assertEqual(fc.classify_text("daily usage limit reached"), fc.PROVIDER_QUOTA_EXHAUSTED)

    def test_no_match_returns_none(self):
        self.assertIsNone(fc.classify_text("some ordinary crash with a stack trace"))


class ClassifyFailureTests(unittest.TestCase):
    def test_unmatched_failure_is_invocation_failed_with_unclassified_confidence(self):
        result = fc.classify_failure(FakeResult(stderr="segmentation fault"))
        self.assertEqual(result["category"], fc.INVOCATION_FAILED)
        self.assertEqual(result["confidence"], "unclassified")

    def test_matched_failure_reports_heuristic_confidence_and_source(self):
        result = fc.classify_failure(FakeResult(stderr="rate_limit_error: please retry later"))
        self.assertEqual(result["category"], fc.RATE_LIMIT)
        self.assertEqual(result["confidence"], "heuristic")
        self.assertEqual(result["matched_in"], "stderr")

    def test_checks_stdout_when_stderr_has_nothing(self):
        result = fc.classify_failure(FakeResult(stdout="quota exceeded for this account", stderr=""))
        self.assertEqual(result["category"], fc.PROVIDER_QUOTA_EXHAUSTED)
        self.assertEqual(result["matched_in"], "stdout")

    def test_checks_launcher_error_field_for_missing_executable_style_failures(self):
        result = fc.classify_failure(FakeResult(error="executable not found: [Errno 2] No such file or directory: 'claude'"))
        self.assertEqual(result["category"], fc.INVOCATION_FAILED)
        self.assertEqual(result["confidence"], "unclassified")

    def test_every_public_category_is_one_of_the_four_required_by_spec(self):
        for category in fc.CATEGORIES:
            self.assertIn(category, {
                "PROVIDER_QUOTA_EXHAUSTED", "RATE_LIMIT", "CONTEXT_LIMIT", "INVOCATION_FAILED",
            })
        self.assertEqual(len(fc.CATEGORIES), 4)


if __name__ == "__main__":
    unittest.main()
