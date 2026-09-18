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
                "--json",
                "-C", self.tmp,
                "-s", "workspace-write",
                "-o", os.path.join(self.tmp, "last.md"),
                "-m", "gpt-5.6-sol",
            ],
        )

    def test_argv_contains_reasoning_effort_flag_when_specified(self):
        with mock.patch("agents.codex_adapter.shutil.which", return_value="/usr/bin/codex"), \
             mock.patch("agents.codex_adapter.run_logged", return_value=self._fake_result()) as run_logged_mock:
            codex_adapter.invoke(
                prompt="dummy", repo_root=self.tmp,
                log_path=os.path.join(self.tmp, "log.txt"),
                last_message_path=os.path.join(self.tmp, "last.md"),
                reasoning_effort="low",
            )
        argv = run_logged_mock.call_args.args[0]
        self.assertIn("-c", argv)
        self.assertIn('model_reasoning_effort="low"', argv)

    def test_argv_contains_model_and_reasoning_effort_in_correct_order(self):
        with mock.patch("agents.codex_adapter.shutil.which", return_value="/usr/bin/codex"), \
             mock.patch("agents.codex_adapter.run_logged", return_value=self._fake_result()) as run_logged_mock:
            codex_adapter.invoke(
                prompt="dummy", repo_root=self.tmp,
                log_path=os.path.join(self.tmp, "log.txt"),
                last_message_path=os.path.join(self.tmp, "last.md"),
                model="gpt-5.6-sol",
                reasoning_effort="low",
            )
        argv = run_logged_mock.call_args.args[0]
        self.assertEqual(
            argv,
            [
                "codex", "exec",
                "--json",
                "-C", self.tmp,
                "-s", "workspace-write",
                "-o", os.path.join(self.tmp, "last.md"),
                "-m", "gpt-5.6-sol",
                "-c", 'model_reasoning_effort="low"',
            ],
        )

    def test_argv_omits_reasoning_effort_flag_when_none(self):
        with mock.patch("agents.codex_adapter.shutil.which", return_value="/usr/bin/codex"), \
             mock.patch("agents.codex_adapter.run_logged", return_value=self._fake_result()) as run_logged_mock:
            codex_adapter.invoke(
                prompt="dummy", repo_root=self.tmp,
                log_path=os.path.join(self.tmp, "log.txt"),
                last_message_path=os.path.join(self.tmp, "last.md"),
            )
        argv = run_logged_mock.call_args.args[0]
        self.assertNotIn("-c", argv)
        self.assertFalse(any("model_reasoning_effort" in a for a in argv))


class CodexUsageJsonlParsingTests(unittest.TestCase):
    """parse_usage_jsonl() against the real `codex exec --json` JSONL shape
    (codex-cli 0.147.0), captured empirically 2026-09-13 via a live
    `codex exec --json -s read-only "reply with exactly the word: pong"`
    call -- not guessed from documentation."""

    REAL_JSONL = (
        'Reading additional input from stdin...\n'
        '2026-09-13T09:22:20.877900Z ERROR codex_models_manager::manager: '
        'failed to load models cache: missing field `supports_parallel_tool_calls` at line 132 column 5\n'
        '{"type":"thread.started","thread_id":"01a09a13-259a-79a0-8b78-4ac666bd86f8"}\n'
        '{"type":"turn.started"}\n'
        '{"type":"item.completed","item":{"id":"item_0","type":"agent_message","text":"pong"}}\n'
        '{"type":"turn.completed","usage":{"input_tokens":16288,"cached_input_tokens":7680,'
        '"cache_write_input_tokens":0,"output_tokens":5,"reasoning_output_tokens":0}}\n'
    )

    def test_extracts_and_normalizes_real_turn_completed_usage(self):
        usage = codex_adapter.parse_usage_jsonl(self.REAL_JSONL)
        self.assertEqual(usage, {
            "input_tokens": 16288,
            "output_tokens": 5,
            "cache_read_input_tokens": 7680,
            "cache_creation_input_tokens": 0,
        })

    def test_sums_usage_across_multiple_turns(self):
        two_turns = self.REAL_JSONL + self.REAL_JSONL
        usage = codex_adapter.parse_usage_jsonl(two_turns)
        self.assertEqual(usage["input_tokens"], 16288 * 2)
        self.assertEqual(usage["output_tokens"], 5 * 2)

    def test_returns_none_when_no_turn_completed_event_exists(self):
        no_usage = '{"type":"thread.started","thread_id":"x"}\n{"type":"turn.started"}\n'
        self.assertIsNone(codex_adapter.parse_usage_jsonl(no_usage))

    def test_returns_none_on_empty_or_non_json_stdout(self):
        self.assertIsNone(codex_adapter.parse_usage_jsonl(""))
        self.assertIsNone(codex_adapter.parse_usage_jsonl("not json at all\nplain text\n"))

    def test_ignores_non_json_lines_interleaved_with_real_events(self):
        usage = codex_adapter.parse_usage_jsonl(
            "some warning line that is not json\n" + self.REAL_JSONL + "trailing noise\n"
        )
        self.assertEqual(usage["input_tokens"], 16288)


class CodexInvocationRecordsParsedUsageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_invoke_exposes_parsed_usage_from_stdout(self):
        fake = CommandResult(
            command=[], cwd=self.tmp, started_at="", finished_at="", duration_s=0.0,
            exit_code=0, stdout=CodexUsageJsonlParsingTests.REAL_JSONL, stderr="",
            timed_out=False, error=None,
        )
        with mock.patch("agents.codex_adapter.shutil.which", return_value="/usr/bin/codex"), \
             mock.patch("agents.codex_adapter.run_logged", return_value=fake):
            invocation = codex_adapter.invoke(
                prompt="dummy", repo_root=self.tmp,
                log_path=os.path.join(self.tmp, "log.txt"),
                last_message_path=os.path.join(self.tmp, "last.md"),
            )
        self.assertEqual(invocation.parsed_usage["input_tokens"], 16288)
        self.assertNotIn("cost_usd", invocation.parsed_usage)  # codex-cli reports no cost figure

    def test_invoke_parsed_usage_is_none_when_stdout_has_no_usage(self):
        fake = CommandResult(
            command=[], cwd=self.tmp, started_at="", finished_at="", duration_s=0.0,
            exit_code=1, stdout="", stderr="boom", timed_out=False, error=None,
        )
        with mock.patch("agents.codex_adapter.shutil.which", return_value="/usr/bin/codex"), \
             mock.patch("agents.codex_adapter.run_logged", return_value=fake):
            invocation = codex_adapter.invoke(
                prompt="dummy", repo_root=self.tmp,
                log_path=os.path.join(self.tmp, "log.txt"),
                last_message_path=os.path.join(self.tmp, "last.md"),
            )
        self.assertIsNone(invocation.parsed_usage)


if __name__ == "__main__":
    unittest.main()
