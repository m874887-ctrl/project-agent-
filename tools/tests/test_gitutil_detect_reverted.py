"""Regression tests for gitutil.detect_reverted_paths."""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from agent_flow import gitutil  # noqa: E402


class DetectRevertedPathsTests(unittest.TestCase):
    def test_unchanged_paths_are_not_reported(self):
        before = {"a.py", "b.py"}
        after = {"a.py", "b.py"}

        self.assertEqual(gitutil.detect_reverted_paths(before, after), set())

    def test_path_missing_after_is_reported(self):
        before = {"a.py", "b.py"}
        after = {"a.py"}

        self.assertEqual(gitutil.detect_reverted_paths(before, after), {"b.py"})

    def test_new_path_is_not_reported(self):
        before: set[str] = set()
        after = {"c.py"}

        self.assertEqual(gitutil.detect_reverted_paths(before, after), set())

    def test_empty_snapshots_return_empty_set(self):
        self.assertEqual(gitutil.detect_reverted_paths(set(), set()), set())


if __name__ == "__main__":
    unittest.main()
