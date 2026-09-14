"""Codex-only External Pilot tests.

Covers opt-in defaults, init validation/persistence, read-only preflight,
zero-Claude execution and refusal paths, dirty-worktree safety, and portable
writable-path checks. No test invokes an AI CLI.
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
from agent_flow import cli, config as config_mod, pilot, runstore  # noqa: E402
from agents import claude_adapter, codex_adapter  # noqa: E402


def make_fixture_repo() -> str:
    path = tempfile.mkdtemp(prefix="agent-flow-pilot-")
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    with open(os.path.join(path, "README.md"), "w", encoding="utf-8") as f:
        f.write("fixture\n")
    subprocess.run(["git", "add", "README.md"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=path, check=True)
    return path


LOW_PACKET = """--- AGENT-FLOW REQUEST ---
title: add-note
priority: low

goal:
READMEへ短い説明を追加する。

requirements:
- READMEを更新
- testsを維持

do_not_change:
- 既存行

design_status:
confirmed
--- END AGENT-FLOW REQUEST ---
"""

HIGH_PACKET = LOW_PACKET.replace("READMEを更新", ".agent-flow.jsonを更新")


class PilotTests(unittest.TestCase):
    def setUp(self):
        self.repo = make_fixture_repo()
        pilot.provider_health.reset_cache()

    def tearDown(self):
        pilot.provider_health.reset_cache()
        shutil.rmtree(self.repo, ignore_errors=True)

    def init(self, *, allow_claude=False, model="gpt-5.6-sol", effort="low"):
        args = argparse.Namespace(codex_model=model, codex_effort=effort, allow_claude=allow_claude)
        with mock.patch.object(cli, "find_repo_root", return_value=self.repo):
            return cli.cmd_pilot_init(args)

    def test_defaults_are_off_and_patch_forces_fast_path(self):
        self.assertFalse(pilot.is_pilot_enabled(config_mod.DEFAULT_CONFIG))
        self.assertFalse(pilot.is_claude_disabled(config_mod.DEFAULT_CONFIG))
        patch = pilot.build_pilot_config_patch()
        self.assertTrue(patch["pilot"]["claude_disabled"])
        self.assertEqual(patch["workflow"]["fast_path"], "force")

    def test_init_persists_profile(self):
        self.assertEqual(self.init(), 0)
        config = config_mod.load_config(self.repo)
        self.assertTrue(pilot.is_claude_disabled(config))
        self.assertEqual(pilot.codex_profile(config), {"model": "gpt-5.6-sol", "reasoning_effort": "low"})

    def test_init_allow_claude(self):
        self.assertEqual(self.init(allow_claude=True), 0)
        self.assertFalse(pilot.is_claude_disabled(config_mod.load_config(self.repo)))

    def test_invalid_effort_has_no_side_effect(self):
        path = os.path.join(self.repo, ".agent-flow.json")
        with mock.patch.object(cli, "find_repo_root", return_value=self.repo):
            rc = cli.cmd_pilot_init(argparse.Namespace(
                codex_model=None, codex_effort="ultra", allow_claude=False,
            ))
        self.assertEqual(rc, 1)
        self.assertFalse(os.path.exists(path))

    def test_missing_codex_cli_preflight_and_writable_path(self):
        with mock.patch("shutil.which", return_value=None):
            pilot.provider_health.reset_cache()
            report = pilot.check_pilot_preflight(self.repo, config_mod.load_config(self.repo))
        cli_item = next(i for i in report.items if i.label == "Codex CLI")
        write_item = next(i for i in report.items if i.label == "プロジェクト書き込み権限")
        self.assertFalse(report.all_ok)
        self.assertFalse(cli_item.ok)
        self.assertTrue(cli_item.fix_hint)
        self.assertTrue(any(ord(ch) > 127 for ch in cli_item.fix_hint))
        self.assertTrue(write_item.ok)

    def test_low_risk_run_never_calls_claude(self):
        with open(os.path.join(self.repo, ".agent-flow.json"), "w", encoding="utf-8") as f:
            json.dump({"commands": {"test": "true"}}, f)
        self.assertEqual(self.init(), 0)
        calls = []

        def fake_codex(*, prompt, repo_root, log_path, last_message_path,
                       sandbox="workspace-write", approval="never", model=None,
                       reasoning_effort=None, timeout=None):
            calls.append((model, reasoning_effort))
            with open(os.path.join(repo_root, "README.md"), "a", encoding="utf-8") as f:
                f.write("pilot change\n")
            result = type("R", (), {"ok": True, "exit_code": 0, "stdout": "", "stderr": "", "error": None})()
            return type("I", (), {"result": result, "last_message": "完了", "parsed_usage": None})()

        with mock.patch.object(cli, "find_repo_root", return_value=self.repo), \
                mock.patch.object(claude_adapter, "invoke", side_effect=AssertionError("Claude must never be called under Pilot")), \
                mock.patch.object(codex_adapter, "invoke", side_effect=fake_codex), \
                mock.patch.object(codex_adapter, "is_available", return_value=True):
            rc = cli.cmd_pilot_run(argparse.Namespace(request=LOW_PACKET, file=None, dry_run=False))
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [("gpt-5.6-sol", "low")])

    def test_without_init_refuses_before_creating_run(self):
        with mock.patch.object(cli, "find_repo_root", return_value=self.repo), \
                mock.patch.object(claude_adapter, "invoke", side_effect=AssertionError("Claude called")), \
                mock.patch.object(cli, "cmd_new") as cmd_new, \
                mock.patch("sys.stdout", new_callable=io.StringIO) as stdout:
            rc = cli.cmd_pilot_run(argparse.Namespace(request=LOW_PACKET, file=None, dry_run=False))
        self.assertEqual(rc, 1)
        cmd_new.assert_not_called()
        self.assertIn("pilot init", stdout.getvalue())
        self.assertEqual(runstore.list_runs(self.repo), [])

    def test_high_risk_is_blocked_with_metadata_and_zero_claude(self):
        self.assertEqual(self.init(), 0)
        with mock.patch.object(cli, "find_repo_root", return_value=self.repo), \
                mock.patch.object(claude_adapter, "invoke", side_effect=AssertionError("Claude called")), \
                mock.patch.object(codex_adapter, "invoke", side_effect=AssertionError("Codex called")):
            rc = cli.cmd_pilot_run(argparse.Namespace(request=HIGH_PACKET, file=None, dry_run=False))
        self.assertEqual(rc, cli.PILOT_BLOCKED_EXIT_CODE)
        meta = runstore.load_metadata(self.repo, runstore.get_current(self.repo))
        self.assertTrue(meta["pilot_blocked"])

    def test_fast_fallback_guard_never_calls_claude(self):
        self.assertEqual(self.init(), 0)
        run_id = runstore.create_run(self.repo, "fallback guard")
        args = argparse.Namespace(dry_run=False, model=None, no_codex=False)
        with mock.patch.object(claude_adapter, "invoke", side_effect=AssertionError("Claude called")):
            rc = cli._fast_fallback_to_baseline(
                self.repo, run_id, args, config_mod.load_config(self.repo), None,
                reason="test_guard",
            )
        self.assertEqual(rc, cli.PILOT_BLOCKED_EXIT_CODE)
        meta = runstore.load_metadata(self.repo, run_id)
        self.assertTrue(meta["pilot_blocked"])
        self.assertEqual(meta["pilot_blocked_reason"], "test_guard")

    def test_dirty_worktree_is_untouched(self):
        readme = os.path.join(self.repo, "README.md")
        with open(readme, "a", encoding="utf-8") as f:
            f.write("original dirty content\n")
        with open(readme, encoding="utf-8") as f:
            before_content = f.read()
        before_line = next(line for line in subprocess.check_output(
            ["git", "status", "--short"], cwd=self.repo, text=True).splitlines() if line.endswith("README.md"))
        self.assertEqual(self.init(), 0)
        after = subprocess.check_output(["git", "status", "--short"], cwd=self.repo, text=True).splitlines()
        with open(readme, encoding="utf-8") as f:
            self.assertEqual(f.read(), before_content)
        self.assertIn(before_line, after)
        self.assertTrue(any(line.endswith(".agent-flow.json") for line in after))


if __name__ == "__main__":
    unittest.main()
