"""Regression test: codex_adapter must build an argv that the actually
installed `codex exec` accepts.

Found 2026-09-13 during an agent-flow live-execution trial: `codex exec`
in codex-cli 0.147.0 no longer has a `-a`/`--ask-for-approval` flag (it
was removed upstream since this adapter's flags were last verified), so
every real CODEX-executor call failed immediately with exit code 2
("error: unexpected argument '-a' found") before any model call was made.
This test pins the fixed argv shape so a future accidental re-add of a
removed/renamed flag fails fast in CI instead of only at real-call time.
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from agent_flow.logging_util import CommandResult  # noqa: E402
from agents import codex_adapter  # noqa: E402


class CodexAdapterArgvTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def _fake_result(self, **overrides):
        base = dict(
            command=[], cwd=self.tmp, started_at="", finished_at="", duration_s=0.0,
            exit_code=0, stdout="", stderr="", timed_out=False, error=None,
        )
        base.update(overrides)
        return CommandResult(**base)

    def test_argv_never_contains_removed_approval_flag(self):
        with mock.patch("agents.codex_adapter.shutil.which", return_value="/usr/bin/codex"), \
             mock.patch("agents.codex_adapter.run_logged", return_value=self._fake_result()) as run_logged_mock:
            codex_adapter.invoke(
                prompt="dummy", repo_root=self.tmp,
                log_path=os.path.join(self.tmp, "log.txt"),
                last_message_path=os.path.join(self.tmp, "last.md"),
            )
        argv = run_logged_mock.call_args.args[0]
        self.assertNotIn("-a", argv)
        self.assertNotIn("--ask-for-approval", argv)

    def test_argv_contains_only_currently_valid_flags(self):
        with mock.patch("agents.codex_adapter.shutil.which", return_value="/usr/bin/codex"), \
             mock.patch("agents.codex_adapter.run_logged", return_value=self._fake_result()) as run_logged_mock:
            codex_adapter.invoke(
                prompt="dummy", repo_root=self.tmp,
                log_path=os.path.join(self.tmp, "log.txt"),
                last_message_path=os.path.join(self.tmp, "last.md"),
                model="gpt-5.6-sol",
            )
        argv = run_logged_mock.call_args.args[0]
        self.assertEqual(
            argv,
            [
                "codex", "exec",
                "-C", self.tmp,
                "-s", "workspace-write",
                "-o", os.path.join(self.tmp, "last.md"),
                "-m", "gpt-5.6-sol",
            ],
        )


if __name__ == "__main__":
    unittest.main()
