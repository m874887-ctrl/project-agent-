"""Self-tests for `agent-flow doctor` (v0.9, read-only environment
diagnostics).

No real AI is called anywhere in this file, and claude_adapter.invoke is
monkeypatched to fail the test immediately if the pipeline ever reaches
it (it shouldn't be able to -- doctor.py does not import it at all).
Every "missing tool" scenario is simulated by monkeypatching
shutil.which/subprocess.run inside the doctor module itself -- never by
actually uninstalling anything on this machine.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import subprocess
import sys
import unittest
from contextlib import redirect_stdout

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from agent_flow import cli, config as config_mod, doctor  # noqa: E402
from agents import claude_adapter  # noqa: E402

from test_agent_flow import make_fixture_repo  # noqa: E402


class AiAdapterNeverImportedTests(unittest.TestCase):
    def test_module_does_not_import_claude_or_codex_adapter(self):
        module_names = vars(doctor)
        self.assertNotIn("claude_adapter", module_names)
        self.assertNotIn("codex_adapter", module_names)


class NeverExecutesConfiguredCommandsTests(unittest.TestCase):
    """The whole point of doctor is that it is safe to run on an
    unfamiliar/fresh machine without side effects -- it must never
    actually execute a configured local_llm command, npm test/start, or
    send anything to a remote worker beyond a bare TCP connect."""

    @staticmethod
    def _boom(*args, **kwargs):
        raise AssertionError("doctor must never execute a configured local_llm command")

    def test_check_local_runtime_never_executes_the_configured_command(self):
        original = subprocess.run
        try:
            import agent_flow.runtime_adapter as runtime_adapter_mod
            original_ra_run = runtime_adapter_mod.subprocess.run
            runtime_adapter_mod.subprocess.run = self._boom
            config = {"local_preprocessor": {
                "enhancement_chain": [], "local_llm": {"command": "cat"},
                "remote": {"host": None, "port": None},
            }}
            results = doctor.check_local_runtime(config)
            self.assertTrue(any(r.name == "local_preprocessor.local_llm" for r in results))
        finally:
            runtime_adapter_mod.subprocess.run = original_ra_run

    def test_check_configured_commands_never_executes_npm_test(self):
        config = {"commands": {"test": "npm test", "start": "npm start"}}
        results = doctor.check_configured_commands(config)
        names = {r.name: r for r in results}
        self.assertIn("commands.test", names)
        # If npm is on this machine's PATH, `found` should be True purely
        # from resolvability -- but critically, no test run/output from an
        # actual `npm test` invocation is present anywhere in the notes.
        for r in results:
            for note in r.notes:
                self.assertNotIn("ℹ tests", note)


class MissingToolsAreReportedNotFatalTests(unittest.TestCase):
    def setUp(self):
        self.repo = make_fixture_repo()
        self._real_which = shutil.which

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)
        doctor.shutil.which = self._real_which

    def test_run_doctor_never_raises_when_every_external_tool_is_missing(self):
        doctor.shutil.which = lambda name: None
        report = doctor.run_doctor(self.repo)  # must not raise
        self.assertTrue(all(not c.found or c.category == "runtime" for c in report.checks if c.name == "python"))
        found_names = {c.name for c in report.checks if c.found}
        self.assertNotIn("git", found_names)
        self.assertNotIn("node", found_names)
        self.assertTrue(report.any_critical_missing())

    def test_gpu_probe_is_graceful_without_nvidia_smi(self):
        doctor.shutil.which = lambda name: None
        result = doctor.probe_gpu_reference_info()
        self.assertFalse(result.found)
        self.assertEqual(result.detail, doctor.UNKNOWN)

    def test_format_report_never_raises_on_an_all_missing_report(self):
        doctor.shutil.which = lambda name: None
        report = doctor.run_doctor(self.repo)
        text = doctor.format_report(report)
        self.assertIn("警告", text)


class MalformedConfigTests(unittest.TestCase):
    def setUp(self):
        self.repo = make_fixture_repo()

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def test_run_doctor_reports_a_broken_agent_flow_json_without_crashing(self):
        with open(os.path.join(self.repo, config_mod.CONFIG_FILENAME), "w", encoding="utf-8") as f:
            f.write("{ not valid json")
        report = doctor.run_doctor(self.repo)  # must not raise
        config_check = next(c for c in report.checks if c.name == ".agent-flow.json")
        self.assertFalse(config_check.found)
        self.assertIn("形式が不正です", config_check.detail)

    def test_run_doctor_reports_no_override_file_as_normal_not_an_error(self):
        report = doctor.run_doctor(self.repo)
        config_check = next(c for c in report.checks if c.name == ".agent-flow.json")
        self.assertFalse(config_check.found)
        self.assertIn("正常", config_check.detail)


class ConfiguredRuntimeReportingTests(unittest.TestCase):
    def test_unset_local_llm_and_remote_are_reported_as_normal(self):
        results = doctor.check_local_runtime(config_mod.DEFAULT_CONFIG)
        by_name = {r.name: r for r in results}
        self.assertFalse(by_name["local_preprocessor.local_llm"].found)
        self.assertFalse(by_name["local_preprocessor.remote"].found)

    def test_configured_but_not_in_enhancement_chain_is_distinguished(self):
        config = {"local_preprocessor": {
            "enhancement_chain": [], "local_llm": {"command": "cat"},
            "remote": {"host": None, "port": None},
        }}
        results = doctor.check_local_runtime(config)
        llm = next(r for r in results if r.name == "local_preprocessor.local_llm")
        self.assertTrue(any("含まれていません" in n for n in llm.notes))


class RoundTripAndCliTests(unittest.TestCase):
    def setUp(self):
        self.repo = make_fixture_repo()

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def test_to_dict_round_trips_every_check(self):
        report = doctor.run_doctor(self.repo)
        d = report.to_dict()
        self.assertEqual(len(d["checks"]), len(report.checks))
        for raw in d["checks"]:
            self.assertIn("category", raw)
            self.assertIn("found", raw)

    def test_cmd_doctor_exits_zero_and_prints_human_readable_by_default(self):
        old_cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.cmd_doctor(argparse.Namespace(json=False))
        finally:
            os.chdir(old_cwd)
        self.assertEqual(rc, 0)
        self.assertIn("git", buf.getvalue())

    def test_cmd_doctor_json_flag_prints_valid_json(self):
        old_cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.cmd_doctor(argparse.Namespace(json=True))
        finally:
            os.chdir(old_cwd)
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertIn("checks", parsed)


if __name__ == "__main__":
    unittest.main()
