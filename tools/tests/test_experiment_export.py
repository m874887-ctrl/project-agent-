"""Privacy-safe experiment export tests.

Covers measured and legacy UNKNOWN metrics, strict non-disclosure, failure
classification, multi-run export, JSON round trips, and CLI wiring.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from agent_flow import cli, experiment_export, metrics as metrics_mod, runstore  # noqa: E402


def make_fixture_repo() -> str:
    path = tempfile.mkdtemp(prefix="agent-flow-export-")
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    with open(os.path.join(path, "README.md"), "w", encoding="utf-8") as f:
        f.write("fixture\n")
    subprocess.run(["git", "add", "README.md"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=path, check=True)
    return path


class ExperimentExportTests(unittest.TestCase):
    def setUp(self):
        self.repo = make_fixture_repo()

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def make_run(self, name="export", *, measured=False):
        run_id = runstore.create_run(self.repo, name)
        meta = runstore.load_metadata(self.repo, run_id)
        meta.update(selected_provider="codex", executor="CODEX", preflight_risk="LOW")
        if measured:
            meta["metrics"] = {"token_usage_by_call": [{
                "role": "codex", "provider": "codex", "input_tokens": 123,
                "output_tokens": 45, "cache_read_input_tokens": 67,
                "cache_creation_input_tokens": 0, "requested_model": "asked-model",
                "actual_models": ["real-model"],
            }]}
        runstore.save_metadata(self.repo, run_id, meta)
        return run_id

    def test_measured_codex_tokens_and_confirmation(self):
        record = experiment_export.export_run(self.repo, self.make_run(measured=True))
        self.assertEqual(record["tokens"]["input"], 123)
        self.assertEqual(record["tokens"]["output"], 45)
        self.assertEqual(record["tokens"]["cached_input"], 67)
        self.assertTrue(record["actual_model_confirmed"])
        self.assertFalse(record["actual_effort_confirmed"])

    def test_legacy_missing_tokens_stay_unknown(self):
        record = experiment_export.export_run(self.repo, self.make_run())
        self.assertEqual(record["tokens"]["input"], metrics_mod.UNKNOWN)
        self.assertEqual(record["tokens"]["output"], metrics_mod.UNKNOWN)
        self.assertNotIn(record["tokens"]["input"], (0, None))

    def test_privacy_marker_and_repo_path_never_leak(self):
        run_id = self.make_run(measured=True)
        marker = "SECRET_MARKER_DO_NOT_LEAK"
        meta = runstore.load_metadata(self.repo, run_id)
        meta.update(request_normalized_text=marker, codex_prompt=marker, diff=f"+++ {marker}")
        runstore.save_metadata(self.repo, run_id, meta)
        runstore.write_run_file(self.repo, run_id, "claude_plan_prompt.md", marker)
        serialized = json.dumps(experiment_export.export_run(self.repo, run_id))
        self.assertNotIn(marker, serialized)
        self.assertNotIn(self.repo, serialized)
        self.assertIsNone(json.loads(serialized)["human_feedback"])

    def test_failure_class_uses_last_entry_or_none(self):
        run_id = self.make_run()
        self.assertIsNone(experiment_export.export_run(self.repo, run_id)["failure_class"])
        meta = runstore.load_metadata(self.repo, run_id)
        meta["invocation_failures"] = [
            {"provider": "codex", "category": "RATE_LIMIT"},
            {"provider": "codex", "category": "CONTEXT_LIMIT"},
        ]
        runstore.save_metadata(self.repo, run_id, meta)
        self.assertEqual(experiment_export.export_run(self.repo, run_id)["failure_class"], "CONTEXT_LIMIT")

    def test_export_runs_defaults_to_every_run(self):
        ids = [self.make_run("one"), self.make_run("two")]
        self.assertEqual([r["run_id"] for r in experiment_export.export_runs(self.repo)], sorted(ids))

    def test_cli_run_out_and_unknown_round_trip(self):
        run_id = self.make_run()
        out = os.path.join(self.repo, "share.json")
        args = argparse.Namespace(run=[run_id], all=False, out=out)
        with mock.patch.object(cli, "find_repo_root", return_value=self.repo):
            self.assertEqual(cli.cmd_experiment_export(args), 0)
        with open(out, encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(data[0]["run_id"], run_id)
        self.assertEqual(data[0]["tokens"]["input"], metrics_mod.UNKNOWN)

    def test_cli_all_stdout_and_missing_selector(self):
        ids = {self.make_run("one"), self.make_run("two")}
        with mock.patch.object(cli, "find_repo_root", return_value=self.repo), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as stdout:
            self.assertEqual(cli.cmd_experiment_export(argparse.Namespace(run=None, all=True, out=None)), 0)
            self.assertEqual({r["run_id"] for r in json.loads(stdout.getvalue())}, ids)
        missing = os.path.join(self.repo, "must-not-exist.json")
        with mock.patch.object(cli, "find_repo_root", return_value=self.repo), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as stdout:
            self.assertEqual(cli.cmd_experiment_export(argparse.Namespace(run=None, all=False, out=missing)), 1)
            self.assertIn("指定してください", stdout.getvalue())
        self.assertFalse(os.path.exists(missing))

    def test_argparse_wiring(self):
        args = cli.build_parser().parse_args(["experiment", "export", "--run", "a", "--run", "b"])
        self.assertEqual(args.run, ["a", "b"])
        self.assertIs(args.func, cli.cmd_experiment)


if __name__ == "__main__":
    unittest.main()
