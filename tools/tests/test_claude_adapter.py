"""Regression tests for Claude tool-scope resolution."""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from agents import claude_adapter  # noqa: E402


class ClaudeAdapterResolveToolsTests(unittest.TestCase):
    def test_planner_is_read_only_except_for_report_write(self):
        scope = claude_adapter.resolve_tools("planner", "auto")

        self.assertEqual(scope["allowed"], ["Read", "Grep", "Glob", "Write"])
        self.assertEqual(scope["disallowed"], [])
        self.assertEqual(scope["permission_mode"], "acceptEdits")

    def test_implement_safe_only_allows_read_tools(self):
        scope = claude_adapter.resolve_tools("implement", "safe")

        self.assertEqual(scope["allowed"], ["Read", "Grep", "Glob"])
        self.assertEqual(scope["disallowed"], [])

    def test_implement_auto_allows_mutation_tests_and_read_only_git(self):
        config = {
            "commands": {
                "test": "python3 -m unittest discover -s tools/tests",
                "build": "npm run build",
                "lint": "npm run lint",
            }
        }

        scope = claude_adapter.resolve_tools("implement", "auto", config)

        self.assertEqual(
            scope["allowed"],
            [
                "Read", "Grep", "Glob", "Edit", "Write",
                "Bash(python3 -m unittest discover -s tools/tests*)",
                "Bash(git status*)", "Bash(git diff*)",
                "Bash(git log*)", "Bash(git show*)",
                "Bash(git rev-parse*)", "Bash(git branch*)",
                "Bash(npm run build*)", "Bash(npm run lint*)",
            ],
        )
        self.assertEqual(scope["disallowed"], claude_adapter.DESTRUCTIVE_DISALLOW)

    def test_unknown_role_raises_value_error(self):
        with self.assertRaisesRegex(ValueError, "unknown role: invalid"):
            claude_adapter.resolve_tools("invalid", "safe")

    def test_unknown_profile_raises_value_error(self):
        with self.assertRaisesRegex(ValueError, "unknown profile: invalid"):
            claude_adapter.resolve_tools("implement", "invalid")


if __name__ == "__main__":
    unittest.main()
