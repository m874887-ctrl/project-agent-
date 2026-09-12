"""Self-tests for the Optional Local Preprocessor (v0.8.5).

No real AI is called anywhere in this file, and claude_adapter.invoke is
monkeypatched to fail the test immediately if the pipeline ever reaches
it. "Enhancement" runtimes used here are either harmless real binaries
(cat, for the same subprocess-plumbing reasons as test_runtime_adapter.py)
or fully in-test fake objects -- never a real local LLM or remote worker.

Run with:
    python3 -m unittest discover -s tools/tests
or:
    ./tools/agent-flow selftest
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from agent_flow import config as config_mod, local_preprocessor, runstore, runtime_adapter  # noqa: E402
from agents import claude_adapter  # noqa: E402

from test_agent_flow import make_fixture_repo  # noqa: E402


SAMPLE_LOG = """running suite...
test_add ... ok
test_subtract ... FAIL
Traceback (most recent call last):
  File "tests/test_calc.py", line 42, in test_subtract
    self.assertEqual(subtract(2, 1), 0)
AssertionError: 1 != 0
test_multiply ... ok
"""


class FakeAdapter:
    """A minimal in-test double satisfying runtime_adapter.RuntimeAdapter
    -- not a real local LLM or remote worker."""

    def __init__(self, *, tier, available, ok, output="fake enhancement output"):
        self.TIER = tier
        self._available = available
        self._ok = ok
        self._output = output
        self.called_with = None

    def is_available(self):
        return self._available

    def describe(self):
        return runtime_adapter.HardwareProfile(kind="unknown")

    def run(self, text, *, timeout=None):
        self.called_with = text
        if not self._ok:
            return runtime_adapter.RuntimeResult(tier=self.TIER, ok=False, notes=["fake failure"])
        return runtime_adapter.RuntimeResult(tier=self.TIER, ok=True, output=self._output, elapsed_seconds=0.01)


class AiAdapterNeverCalledTests(unittest.TestCase):
    def setUp(self):
        self.original_invoke = claude_adapter.invoke
        claude_adapter.invoke = self._boom

    def tearDown(self):
        claude_adapter.invoke = self.original_invoke

    @staticmethod
    def _boom(*args, **kwargs):
        raise AssertionError("local_preprocessor must never call claude_adapter.invoke")

    def test_module_does_not_import_claude_or_codex_adapter(self):
        module_names = vars(local_preprocessor)
        self.assertNotIn("claude_adapter", module_names)
        self.assertNotIn("codex_adapter", module_names)

    def test_preprocess_log_completes_without_touching_the_monkeypatched_boom(self):
        local_preprocessor.preprocess_log(SAMPLE_LOG, source_label="tests.log", config=config_mod.DEFAULT_CONFIG)


class DeterministicExtractionTests(unittest.TestCase):
    def test_detects_fail_and_assertion_and_traceback_markers(self):
        result = local_preprocessor.preprocess_log(SAMPLE_LOG, source_label="tests.log", config=config_mod.DEFAULT_CONFIG)
        kinds = {f.kind for f in result.findings}
        self.assertIn("fail_marker", kinds)
        self.assertIn("traceback", kinds)
        self.assertIn("assertion_error", kinds)

    def test_passing_lines_are_not_flagged(self):
        result = local_preprocessor.preprocess_log(SAMPLE_LOG, source_label="tests.log", config=config_mod.DEFAULT_CONFIG)
        texts = " ".join(f.text for f in result.findings)
        self.assertNotIn("test_add", texts)
        self.assertNotIn("test_multiply", texts)

    def test_no_findings_is_reported_honestly(self):
        result = local_preprocessor.preprocess_log("all good, nothing to see\nok ok ok\n", source_label="x.log", config=config_mod.DEFAULT_CONFIG)
        self.assertEqual(result.findings, [])
        self.assertEqual(result.source, "deterministic")

    def test_evidence_points_back_to_the_source_log_and_line_number(self):
        result = local_preprocessor.preprocess_log(SAMPLE_LOG, source_label="tests.log", config=config_mod.DEFAULT_CONFIG)
        fail_finding = next(f for f in result.findings if f.kind == "fail_marker")
        self.assertEqual(fail_finding.evidence[0].file, "tests.log")
        self.assertEqual(fail_finding.evidence[0].line_range, str(fail_finding.line_no))
        self.assertIsNotNone(fail_finding.evidence[0].content_hash)


class FileLineEvidenceResolutionTests(unittest.TestCase):
    def setUp(self):
        self.repo = make_fixture_repo()

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def test_resolves_a_real_tracked_file_line_reference(self):
        os.makedirs(os.path.join(self.repo, "tests"), exist_ok=True)
        with open(os.path.join(self.repo, "tests", "test_calc.py"), "w", encoding="utf-8") as f:
            f.write("def test_subtract():\n    assert False\n")
        subprocess.run(["git", "add", "-A"], cwd=self.repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-q", "-m", "add"], cwd=self.repo, check=True, capture_output=True)

        result = local_preprocessor.preprocess_log(
            SAMPLE_LOG, source_label="tests.log", config=config_mod.DEFAULT_CONFIG, repo_root=self.repo,
        )
        fail_finding = next(f for f in result.findings if f.kind == "traceback")
        resolved = [e for e in fail_finding.evidence if e.file == "tests/test_calc.py"]
        self.assertTrue(resolved)
        self.assertEqual(resolved[0].line_range, "42")

    def test_unresolvable_reference_is_not_fabricated_as_evidence(self):
        # No such file is tracked -- must not invent a path that doesn't exist.
        result = local_preprocessor.preprocess_log(
            SAMPLE_LOG, source_label="tests.log", config=config_mod.DEFAULT_CONFIG, repo_root=self.repo,
        )
        fail_finding = next(f for f in result.findings if f.kind == "traceback")
        self.assertEqual(len(fail_finding.evidence), 1)  # only the source-log evidence, no fabricated file ref

    def test_an_unrelated_flat_marker_never_inherits_a_nearby_tracebacks_file_reference(self):
        # Found via dogfooding (v0.8.5 Task B): a naive per-finding
        # +-N-line window let a flat, unrelated marker ("test 2: FAIL")
        # sitting a couple of lines away from a DIFFERENT failure's
        # traceback inherit that traceback's file:line evidence -- a
        # real misattribution, not just a missing reference. The
        # traceback's own header/message-line findings must still
        # resolve correctly; only the unrelated flat marker must not.
        os.makedirs(os.path.join(self.repo, "pkg"), exist_ok=True)
        with open(os.path.join(self.repo, "pkg", "mod.py"), "w", encoding="utf-8") as f:
            f.write("def f():\n    raise ValueError('bad state')\n")
        subprocess.run(["git", "add", "-A"], cwd=self.repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-q", "-m", "add"], cwd=self.repo, check=True, capture_output=True)

        mixed_log = (
            "running suite...\n"
            "test 1: ok\n"
            "test 2: FAIL\n"
            "Traceback (most recent call last):\n"
            "  File \"pkg/mod.py\", line 2, in f\n"
            "    raise ValueError('bad state')\n"
            "ValueError: bad state\n"
            "test 3: ok\n"
            "test 4: ERROR: timeout waiting for response\n"
        )
        result = local_preprocessor.preprocess_log(
            mixed_log, source_label="tests.log", config=config_mod.DEFAULT_CONFIG, repo_root=self.repo,
        )
        by_kind_and_line = {(f.kind, f.line_no): f for f in result.findings}

        unrelated_fail = by_kind_and_line[("fail_marker", 3)]
        self.assertEqual(len(unrelated_fail.evidence), 1)  # no fabricated/misattributed file ref

        unrelated_error = by_kind_and_line[("error_marker", 9)]
        self.assertEqual(len(unrelated_error.evidence), 1)  # different failure entirely, must not inherit it either

        traceback_finding = by_kind_and_line[("traceback", 4)]
        resolved = [e for e in traceback_finding.evidence if e.file == "pkg/mod.py"]
        self.assertEqual([e.line_range for e in resolved], ["2"])

        message_finding = by_kind_and_line[("error_marker", 7)]
        resolved2 = [e for e in message_finding.evidence if e.file == "pkg/mod.py"]
        self.assertEqual([e.line_range for e in resolved2], ["2"])  # its OWN traceback's file ref, correctly kept


class LimitsTests(unittest.TestCase):
    def test_max_findings_caps_output_and_sets_truncated_flag(self):
        many_failures = "\n".join(f"FAIL case {i}" for i in range(200))
        config = {"local_preprocessor": {"limits": {"max_findings": 5, "max_input_bytes": 5_000_000, "max_line_chars": 300}}}
        result = local_preprocessor.preprocess_log(many_failures, source_label="x.log", config=config)
        self.assertEqual(len(result.findings), 5)
        self.assertTrue(result.findings_truncated)

    def test_max_input_bytes_truncates_and_keeps_the_tail(self):
        huge = ("ok\n" * 100000) + "FAIL the important recent one\n"
        config = {"local_preprocessor": {"limits": {"max_findings": 50, "max_input_bytes": 100, "max_line_chars": 300}}}
        result = local_preprocessor.preprocess_log(huge, source_label="x.log", config=config)
        self.assertTrue(result.truncated)
        self.assertTrue(any("important recent" in f.text for f in result.findings))

    def test_long_lines_are_truncated_per_max_line_chars(self):
        long_line = "FAIL " + ("x" * 1000)
        config = {"local_preprocessor": {"limits": {"max_findings": 50, "max_input_bytes": 5_000_000, "max_line_chars": 50}}}
        result = local_preprocessor.preprocess_log(long_line, source_label="x.log", config=config)
        self.assertLessEqual(len(result.findings[0].text), 50)


class EnhancementPipelineTests(unittest.TestCase):
    def test_no_configured_enhancement_yields_deterministic_only(self):
        result = local_preprocessor.preprocess_log(SAMPLE_LOG, source_label="tests.log", config=config_mod.DEFAULT_CONFIG)
        self.assertIsNone(result.enhancement_tier_used)
        self.assertEqual(result.source, "deterministic")
        self.assertIn("deterministic-only", " ".join(result.notes))

    def test_available_fake_local_llm_is_used_and_recorded(self):
        fake = FakeAdapter(tier="local_llm", available=True, ok=True)
        result = local_preprocessor.preprocess_log(
            SAMPLE_LOG, source_label="tests.log", config=config_mod.DEFAULT_CONFIG, enhancement_chain=[fake],
        )
        self.assertEqual(result.enhancement_tier_used, "local_llm")
        self.assertEqual(result.source, "deterministic+local_llm")
        self.assertTrue(result.enhancement.ok)
        self.assertIsNotNone(fake.called_with)  # actually invoked

    def test_unavailable_adapter_falls_back_to_deterministic_only(self):
        fake = FakeAdapter(tier="local_llm", available=False, ok=True)
        result = local_preprocessor.preprocess_log(
            SAMPLE_LOG, source_label="tests.log", config=config_mod.DEFAULT_CONFIG, enhancement_chain=[fake],
        )
        self.assertIsNone(result.enhancement_tier_used)
        self.assertIsNone(fake.called_with)  # never invoked

    def test_available_but_failing_adapter_falls_back_to_deterministic_only(self):
        fake = FakeAdapter(tier="local_llm", available=True, ok=False)
        result = local_preprocessor.preprocess_log(
            SAMPLE_LOG, source_label="tests.log", config=config_mod.DEFAULT_CONFIG, enhancement_chain=[fake],
        )
        self.assertIsNone(result.enhancement_tier_used)
        self.assertTrue(any("失敗" in n for n in result.notes))

    def test_chain_order_tries_first_before_second(self):
        first_unavailable = FakeAdapter(tier="local_llm", available=False, ok=True)
        second_available = FakeAdapter(tier="remote", available=True, ok=True)
        result = local_preprocessor.preprocess_log(
            SAMPLE_LOG, source_label="tests.log", config=config_mod.DEFAULT_CONFIG,
            enhancement_chain=[first_unavailable, second_available],
        )
        self.assertEqual(result.enhancement_tier_used, "remote")

    def test_explicit_empty_chain_is_respected_over_config(self):
        # An explicitly-passed empty list must mean "definitely no
        # enhancement" and must NOT fall back to building a chain from
        # config -- only omitting the argument (None) does that.
        config = {
            "local_preprocessor": {
                "enhancement_chain": ["local_llm"],
                "local_llm": {"command": "cat", "hardware": {}},
            }
        }
        result = local_preprocessor.preprocess_log(
            SAMPLE_LOG, source_label="tests.log", config=config, enhancement_chain=[],
        )
        self.assertIsNone(result.enhancement_tier_used)

    def test_real_harmless_binary_as_local_llm_enhancement(self):
        # `cat` again -- tests the real end-to-end subprocess path without
        # any actual model.
        adapter = runtime_adapter.LocalLlmRuntimeAdapter(command="cat")
        result = local_preprocessor.preprocess_log(
            SAMPLE_LOG, source_label="tests.log", config=config_mod.DEFAULT_CONFIG, enhancement_chain=[adapter],
        )
        self.assertEqual(result.enhancement_tier_used, "local_llm")
        self.assertTrue(result.enhancement.ok)


class SerializationTests(unittest.TestCase):
    def test_preprocessor_result_round_trips_through_json(self):
        result = local_preprocessor.preprocess_log(SAMPLE_LOG, source_label="tests.log", config=config_mod.DEFAULT_CONFIG)
        restored = local_preprocessor.PreprocessorResult.from_dict(json.loads(json.dumps(result.to_dict())))
        self.assertEqual(len(restored.findings), len(result.findings))
        self.assertEqual(restored.findings[0].evidence[0].file, result.findings[0].evidence[0].file)
        self.assertEqual(restored.source, result.source)

    def test_result_with_enhancement_round_trips(self):
        fake = FakeAdapter(tier="local_llm", available=True, ok=True)
        result = local_preprocessor.preprocess_log(
            SAMPLE_LOG, source_label="tests.log", config=config_mod.DEFAULT_CONFIG, enhancement_chain=[fake],
        )
        restored = local_preprocessor.PreprocessorResult.from_dict(json.loads(json.dumps(result.to_dict())))
        self.assertEqual(restored.enhancement_tier_used, "local_llm")
        self.assertTrue(restored.enhancement.ok)


class CliWiringTests(unittest.TestCase):
    def setUp(self):
        self.original_invoke = claude_adapter.invoke
        claude_adapter.invoke = self._boom
        self.repo = make_fixture_repo()

    def tearDown(self):
        claude_adapter.invoke = self.original_invoke
        shutil.rmtree(self.repo, ignore_errors=True)

    @staticmethod
    def _boom(*args, **kwargs):
        raise AssertionError("preprocess-log must never call claude_adapter.invoke")

    def test_preprocess_log_cli_writes_output_file(self):
        import argparse
        from agent_flow import cli

        run_id = runstore.create_run(self.repo, "preprocess-log cli確認")
        runstore.write_run_file(self.repo, run_id, "tests.log", SAMPLE_LOG)

        old_cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            rc = cli.cmd_preprocess_log(argparse.Namespace(run_id=run_id, file=None))
            self.assertEqual(rc, 0)
        finally:
            os.chdir(old_cwd)

        out_path = runstore.run_path(self.repo, run_id, "preprocessed_log.json")
        self.assertTrue(os.path.exists(out_path))
        with open(out_path, encoding="utf-8") as f:
            data = json.load(f)
        self.assertGreater(len(data["findings"]), 0)
        self.assertEqual(data["enhancement_tier_used"], None)

    def test_preprocess_log_cli_rejects_missing_log_file(self):
        import argparse
        from agent_flow import cli

        run_id = runstore.create_run(self.repo, "ログ無し確認")
        old_cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            with self.assertRaises(SystemExit):
                cli.cmd_preprocess_log(argparse.Namespace(run_id=run_id, file=None))
        finally:
            os.chdir(old_cwd)

    def test_preprocess_log_cli_rejects_unknown_run_id(self):
        import argparse
        from agent_flow import cli

        old_cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            with self.assertRaises(SystemExit):
                cli.cmd_preprocess_log(argparse.Namespace(run_id="does-not-exist", file=None))
        finally:
            os.chdir(old_cwd)


if __name__ == "__main__":
    unittest.main()
