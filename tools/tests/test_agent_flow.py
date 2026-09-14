"""Self-tests for the agent-flow orchestrator.

These tests never touch the real HEX FRONT repository or invoke the real
`claude`/`codex` binaries. Git-dependent tests run against a disposable
throwaway repository created under tempfile.mkdtemp().

Run with:
    python3 -m unittest discover -s tools/tests
or:
    ./tools/agent-flow selftest
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import io
import json

from agent_flow import classify, cli, clipboard, config as config_mod, escalation, gitutil, lock, logging_util, model_audit, packet, run_time, runstore, templates  # noqa: E402
from agents import claude_adapter, codex_adapter  # noqa: E402


def make_fixture_repo() -> str:
    """A throwaway git repo with exactly one commit, isolated from the real project."""
    path = tempfile.mkdtemp(prefix="agent-flow-fixture-")
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    with open(os.path.join(path, "README.md"), "w", encoding="utf-8") as f:
        f.write("fixture\n")
    subprocess.run(["git", "add", "README.md"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=path, check=True)
    return path


class RunDirectoryTests(unittest.TestCase):
    """docs/agent_runs/<run_id>/ 生成の確認"""

    def setUp(self):
        self.repo = make_fixture_repo()

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def test_run_directory_creation(self):
        run_id = runstore.create_run(self.repo, "テスト要求 move preview")
        path = runstore.run_dir(self.repo, run_id)
        self.assertTrue(os.path.isdir(path))
        self.assertTrue(os.path.exists(runstore.metadata_path(self.repo, run_id)))
        self.assertEqual(runstore.get_current(self.repo), run_id)
        # A second run must not collide with or overwrite the first.
        run_id_2 = runstore.create_run(self.repo, "別の要求")
        self.assertNotEqual(run_id, run_id_2)
        self.assertTrue(os.path.isdir(runstore.run_dir(self.repo, run_id)))

    def test_baseline_recording(self):
        # Introduce an uncommitted change before creating the run, so the
        # baseline must capture a dirty tree, not a clean one.
        with open(os.path.join(self.repo, "README.md"), "a", encoding="utf-8") as f:
            f.write("dirty\n")
        expected_status = gitutil.status_short(self.repo)
        expected_diffstat = gitutil.diff_stat(self.repo)
        expected_head = gitutil.head(self.repo)
        expected_branch = gitutil.branch(self.repo)

        old_cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            ns = argparse.Namespace(request="baseline確認", file=None, clipboard=False)
            self.assertEqual(cli.cmd_new(ns), 0)
        finally:
            os.chdir(old_cwd)

        run_id = runstore.get_current(self.repo)
        baseline = runstore.read_run_file(self.repo, run_id, "baseline.md")
        self.assertIn(expected_head, baseline)
        self.assertIn(expected_branch, baseline)
        self.assertIn(expected_diffstat.splitlines()[-1], baseline)
        for line in expected_status.splitlines():
            self.assertIn(line, baseline)


class PromptGenerationTests(unittest.TestCase):
    """codex_prompt.md / claude各種prompt の生成確認"""

    def test_extract_markdown_sections(self):
        text = "# Title\n\n## A\ncontent a\n\n## B\ncontent b\nline2\n"
        sections = templates.extract_markdown_sections(text)
        self.assertEqual(sections["A"], "content a")
        self.assertEqual(sections["B"], "content b\nline2")

    def test_codex_prompt_contains_required_sections(self):
        plan_sections = {
            "変更対象ファイル候補": "dist/ui.mjs",
            "関連関数": "renderMap",
            "利用すべき既存API": "moveOptions",
            "変更してはいけない部分": "engine.mjsの戦闘計算",
            "追加すべきテスト": "移動プレビューのテスト",
            "実装難易度": "中",
        }
        prompt = templates.render_codex_prompt(
            run_id="2026-01-01_000000_test",
            request_text="移動プレビューを改善する",
            plan_sections=plan_sections,
            repo_root=tempfile.gettempdir(),  # GAME_RULES.md won't exist here -> DESIGN.md fallback
            run_dir_rel="docs/agent_runs/2026-01-01_000000_test",
        )
        for required in [
            "移動プレビューを改善する", "dist/ui.mjs", "renderMap", "moveOptions",
            "engine.mjsの戦闘計算", "移動プレビューのテスト", "完了条件", "テスト方法",
            "報告ファイル", "最初に読むべきファイル", "DESIGN.md",
        ]:
            self.assertIn(required, prompt)

    def test_spec_reference_prefers_game_rules_when_present(self):
        tmp = tempfile.mkdtemp(prefix="spec-ref-")
        try:
            self.assertEqual(templates.spec_reference_path(tmp), "DESIGN.md")
            with open(os.path.join(tmp, "GAME_RULES.md"), "w", encoding="utf-8") as f:
                f.write("rules\n")
            self.assertEqual(templates.spec_reference_path(tmp), "GAME_RULES.md")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class ExecutorClassificationTests(unittest.TestCase):
    """推奨executorのparse。想定形式・崩れた形式の両方を確認"""

    def test_parses_claude(self):
        text = "## 推奨executor\nCLAUDE\n### 判断理由\n小規模のため\n"
        self.assertEqual(classify.parse_executor(text).executor, "CLAUDE")

    def test_parses_codex(self):
        text = "## 推奨executor\n\nCODEX\n\n新規システムのため\n"
        self.assertEqual(classify.parse_executor(text).executor, "CODEX")

    def test_parses_human_required(self):
        text = "## 推奨executor\nHUMAN_REQUIRED\n仕様が矛盾しています\n"
        decision = classify.parse_executor(text)
        self.assertEqual(decision.executor, "HUMAN_REQUIRED")
        self.assertEqual(decision.matched_via, "heading")

    def test_missing_field_defaults_to_human_required(self):
        text = "# Claude Plan\n## 要求の解釈\nなにか\n"
        decision = classify.parse_executor(text)
        self.assertEqual(decision.executor, "HUMAN_REQUIRED")
        self.assertEqual(decision.matched_via, "not_found")

    def test_parses_bold_markdown_around_the_token(self):
        # Observed from a real `claude -p` planner response during the E2E
        # test: "## 推奨executor\n**CLAUDE**\n理由...\n".
        text = "## 推奨executor\n**CLAUDE**\n単純な変更のため。\n"
        decision = classify.parse_executor(text)
        self.assertEqual(decision.executor, "CLAUDE")
        self.assertEqual(decision.matched_via, "heading")

    def test_does_not_false_match_examples_earlier_in_document(self):
        text = (
            "## CODEXを推奨する例\n新規ゲームシステムなど\n\n"
            "## 推奨executor\nCLAUDE\n"
        )
        self.assertEqual(classify.parse_executor(text).executor, "CLAUDE")


class LockTests(unittest.TestCase):
    """排他制御: 二重取得の禁止、解放、stale lockの確認・解除"""

    def setUp(self):
        self.repo = tempfile.mkdtemp(prefix="agent-flow-lock-")

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def test_acquire_blocks_second_caller_then_release_frees_it(self):
        info = lock.acquire(self.repo, "run-a", "implement")
        self.assertEqual(info.pid, os.getpid())
        with self.assertRaises(lock.LockHeldError):
            lock.acquire(self.repo, "run-b", "qa")
        self.assertTrue(lock.release(self.repo, "run-a"))
        # Now free again.
        lock.acquire(self.repo, "run-c", "implement")
        lock.release(self.repo, "run-c")

    def test_context_manager_releases_on_exception(self):
        try:
            with lock.held_lock(self.repo, "run-x", "implement"):
                raise RuntimeError("boom")
        except RuntimeError:
            pass
        self.assertIsNone(lock.read_lock(self.repo))

    def test_stale_lock_detected_and_unlockable_without_force(self):
        proc = subprocess.Popen(["true"])
        proc.wait()
        dead_pid = proc.pid
        import json
        with open(os.path.join(self.repo, lock.LOCK_FILENAME), "w", encoding="utf-8") as f:
            json.dump({"pid": dead_pid, "run_id": "stale-run", "stage": "implement", "acquired_at": "x"}, f)

        info = lock.read_lock(self.repo)
        self.assertTrue(lock.is_stale(info))
        message = lock.unlock(self.repo, force=False)
        self.assertIn("解除しました", message)
        self.assertIsNone(lock.read_lock(self.repo))

    def test_live_lock_refuses_unlock_without_force(self):
        lock.acquire(self.repo, "run-live", "qa")
        with self.assertRaises(lock.LockHeldError):
            lock.unlock(self.repo, force=False)
        # force=True must still be able to clear it.
        message = lock.unlock(self.repo, force=True)
        self.assertIn("強制解除", message)


class ExternalCommandFailureTests(unittest.TestCase):
    """外部コマンド失敗時にログが失われず、例外も飲み込まれないことの確認"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="agent-flow-cmdlog-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_nonzero_exit_is_captured_not_raised(self):
        log_path = os.path.join(self.tmp, "cmd.log")
        result = logging_util.run_logged(["python3", "-c", "import sys; sys.exit(7)"], cwd=self.tmp, log_path=log_path)
        self.assertEqual(result.exit_code, 7)
        self.assertFalse(result.ok)
        self.assertTrue(os.path.exists(log_path))
        with open(log_path, encoding="utf-8") as f:
            self.assertIn("exit_code: 7", f.read())

    def test_missing_executable_is_captured_not_raised(self):
        log_path = os.path.join(self.tmp, "cmd2.log")
        result = logging_util.run_logged(["this-binary-does-not-exist-xyz"], cwd=self.tmp, log_path=log_path)
        self.assertFalse(result.ok)
        self.assertIsNotNone(result.error)
        with open(log_path, encoding="utf-8") as f:
            self.assertIn("ERROR", f.read())


class PreservesUncommittedChangesTests(unittest.TestCase):
    """既存の未コミット差分を、new/plan(dry-run) 実行前後で破壊しないことの確認"""

    def setUp(self):
        self.repo = make_fixture_repo()
        with open(os.path.join(self.repo, "README.md"), "a", encoding="utf-8") as f:
            f.write("pre-existing uncommitted work\n")
        with open(os.path.join(self.repo, "untracked.txt"), "w", encoding="utf-8") as f:
            f.write("also uncommitted\n")

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def test_new_and_dry_run_plan_leave_pre_existing_diff_untouched(self):
        before_status = gitutil.status_short(self.repo)
        before_diff = gitutil.diff_full(self.repo)

        old_cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            self.assertEqual(cli.cmd_new(argparse.Namespace(request="壊さないことの確認", file=None, clipboard=False)), 0)
            run_id = runstore.get_current(self.repo)
            plan_ns = argparse.Namespace(run=run_id, dry_run=True, model=None)
            self.assertEqual(cli.cmd_plan(plan_ns), 0)
        finally:
            os.chdir(old_cwd)

        after_status = gitutil.status_short(self.repo)
        after_diff = gitutil.diff_full(self.repo)

        # The pre-existing modification/untracked file must still be exactly
        # as dirty as before (agent-flow's own new files show up as extra
        # untracked entries, which is expected and fine).
        self.assertIn("README.md", after_status)
        self.assertIn("untracked.txt", after_status)
        self.assertEqual(before_diff, after_diff)


class DryRunDoesNotInvokeAITests(unittest.TestCase):
    """--dry-run 時にclaude/codexアダプタが一切呼び出されないことの確認"""

    def setUp(self):
        self.repo = make_fixture_repo()
        self._orig_claude_invoke = claude_adapter.invoke
        self._orig_codex_invoke = codex_adapter.invoke

        def boom_claude(*args, **kwargs):
            raise AssertionError("claude_adapter.invoke must not be called in --dry-run")

        def boom_codex(*args, **kwargs):
            raise AssertionError("codex_adapter.invoke must not be called in --dry-run")

        claude_adapter.invoke = boom_claude
        codex_adapter.invoke = boom_codex

    def tearDown(self):
        claude_adapter.invoke = self._orig_claude_invoke
        codex_adapter.invoke = self._orig_codex_invoke
        shutil.rmtree(self.repo, ignore_errors=True)

    def test_plan_implement_qa_dry_run_never_call_adapters(self):
        old_cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            self.assertEqual(cli.cmd_new(argparse.Namespace(request="dry-run確認", file=None, clipboard=False)), 0)
            run_id = runstore.get_current(self.repo)

            plan_ns = argparse.Namespace(run=run_id, dry_run=True, model=None)
            self.assertEqual(cli.cmd_plan(plan_ns), 0)
            # A dry-run plan cannot know the real executor, so it safely
            # defaults to HUMAN_REQUIRED (verified by ExecutorClassification
            # tests). To exercise the implement/qa dry-run paths themselves,
            # simulate that triage already picked CLAUDE -- this is exactly
            # what a human re-running `plan` for real would produce.
            runstore.update_metadata(self.repo, run_id, executor="CLAUDE")

            impl_ns = argparse.Namespace(run=run_id, dry_run=True, model=None, no_codex=False, claude_only=False)
            self.assertEqual(cli.cmd_implement(impl_ns), 0)

            qa_ns = argparse.Namespace(run=run_id, dry_run=True, model=None)
            self.assertEqual(cli.cmd_qa(qa_ns), 0)
        finally:
            os.chdir(old_cwd)

        self.assertIsNotNone(runstore.read_run_file(self.repo, run_id, "claude_plan.md"))
        self.assertIsNotNone(runstore.read_run_file(self.repo, run_id, "post_codex.md"))
        self.assertIsNotNone(runstore.read_run_file(self.repo, run_id, "claude_qa.md"))
        # Lock must not be left behind after a dry-run pipeline.
        self.assertIsNone(lock.read_lock(self.repo))


SAMPLE_PACKET = """--- AGENT-FLOW REQUEST ---
title: movement-preview-improvement
priority: normal

goal:
移動予定位置からの攻撃範囲を表示する。

requirements:
- 移動確定前にはゲーム状態を変更しない
- 移動元と未来位置を表示

do_not_change:
- 戦闘計算

design_status:
confirmed

notes:
既存の移動プレビューを拡張する。
--- END AGENT-FLOW REQUEST ---
"""


class RequestPacketParseTests(unittest.TestCase):
    """ChatGPT Request Packetのparse"""

    def test_parses_all_known_fields(self):
        p = packet.parse_request_packet(SAMPLE_PACKET)
        self.assertTrue(p.is_structured)
        self.assertEqual(p.title, "movement-preview-improvement")
        self.assertEqual(p.priority, "normal")
        self.assertEqual(p.goal, "移動予定位置からの攻撃範囲を表示する。")
        self.assertEqual(p.requirements, ["移動確定前にはゲーム状態を変更しない", "移動元と未来位置を表示"])
        self.assertEqual(p.do_not_change, ["戦闘計算"])
        self.assertEqual(p.design_status, "confirmed")
        self.assertEqual(p.notes, "既存の移動プレビューを拡張する。")

    def test_unknown_fields_are_preserved_not_discarded(self):
        text = SAMPLE_PACKET.replace(
            "--- END AGENT-FLOW REQUEST ---", "future_field:\nsome value\n--- END AGENT-FLOW REQUEST ---"
        )
        p = packet.parse_request_packet(text)
        self.assertIn("future_field", p.extra_fields)
        self.assertEqual(p.extra_fields["future_field"], "some value")

    def test_freeform_fallback_without_markers(self):
        p = packet.parse_request_packet("マーカーなしの普通の要求文です。")
        self.assertFalse(p.is_structured)
        self.assertEqual(p.goal, "マーカーなしの普通の要求文です。")


class RequestOriginalNormalizedTests(unittest.TestCase):
    """request_original.md / request_normalized.md"""

    def setUp(self):
        self.repo = make_fixture_repo()

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def test_original_is_byte_identical_to_input_and_normalized_differs(self):
        old_cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            ns = argparse.Namespace(request=SAMPLE_PACKET, file=None, clipboard=False)
            self.assertEqual(cli.cmd_new(ns), 0)
        finally:
            os.chdir(old_cwd)
        run_id = runstore.get_current(self.repo)
        original = runstore.read_run_file(self.repo, run_id, "request_original.md")
        normalized = runstore.read_run_file(self.repo, run_id, "request_normalized.md")
        self.assertEqual(original, SAMPLE_PACKET)
        self.assertIn("移動予定位置からの攻撃範囲を表示する。", normalized)
        self.assertIn("## requirements", normalized)
        self.assertNotEqual(original, normalized)


class NewCommandInputSourceTests(unittest.TestCase):
    """stdin入力 / --file入力"""

    def setUp(self):
        self.repo = make_fixture_repo()

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def test_stdin_input(self):
        old_cwd = os.getcwd()
        old_stdin = sys.stdin
        sys.stdin = io.StringIO(SAMPLE_PACKET)
        os.chdir(self.repo)
        try:
            ns = argparse.Namespace(request=None, file=None, clipboard=False)
            self.assertEqual(cli.cmd_new(ns), 0)
        finally:
            os.chdir(old_cwd)
            sys.stdin = old_stdin
        run_id = runstore.get_current(self.repo)
        self.assertEqual(runstore.read_run_file(self.repo, run_id, "request_original.md"), SAMPLE_PACKET)

    def test_file_input(self):
        file_path = os.path.join(self.repo, "incoming_request.md")
        with open(file_path, "w", encoding="utf-8") as f:
            f.write(SAMPLE_PACKET)
        old_cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            ns = argparse.Namespace(request=None, file=file_path, clipboard=False)
            self.assertEqual(cli.cmd_new(ns), 0)
        finally:
            os.chdir(old_cwd)
        run_id = runstore.get_current(self.repo)
        self.assertEqual(runstore.read_run_file(self.repo, run_id, "request_original.md"), SAMPLE_PACKET)


class ClipboardBackendTests(unittest.TestCase):
    """clipboard backend検出 / clipboardなしfallback"""

    def test_no_backend_detected_when_nothing_on_path(self):
        original_which = clipboard.shutil.which
        clipboard.shutil.which = lambda name: None
        try:
            self.assertIsNone(clipboard.available_read_backend())
            self.assertIsNone(clipboard.available_write_backend())
            with self.assertRaises(clipboard.ClipboardUnavailableError) as ctx:
                clipboard.read_clipboard()
            self.assertIn(clipboard.NO_BACKEND_MESSAGE, str(ctx.exception))
            self.assertFalse(clipboard.write_clipboard("x"))
        finally:
            clipboard.shutil.which = original_which

    def test_new_command_reports_clear_error_when_clipboard_requested_but_unavailable(self):
        repo = make_fixture_repo()
        original_which = clipboard.shutil.which
        clipboard.shutil.which = lambda name: None
        old_cwd = os.getcwd()
        os.chdir(repo)
        try:
            ns = argparse.Namespace(request=None, file=None, clipboard=True)
            with self.assertRaises(SystemExit) as ctx:
                cli.cmd_new(ns)
            self.assertIn(clipboard.NO_BACKEND_MESSAGE, str(ctx.exception))
        finally:
            os.chdir(old_cwd)
            clipboard.shutil.which = original_which
            shutil.rmtree(repo, ignore_errors=True)


class ReviewPacketTests(unittest.TestCase):
    """Review Packet生成 / report --chatgpt / HUMAN_REQUIRED Review Packet"""

    def setUp(self):
        self.repo = make_fixture_repo()

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def _make_run(self):
        old_cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            cli.cmd_new(argparse.Namespace(request="レビューパケット確認", file=None, clipboard=False))
        finally:
            os.chdir(old_cwd)
        return runstore.get_current(self.repo)

    def test_render_review_packet_has_required_markers_and_fields(self):
        text = packet.render_review_packet(
            run_id="r1", status="OK", request_title="test", implemented=["x"],
            tests_command="npm test", tests_passed=10, tests_failed=0, qa=["ok"],
            changed=["a.mjs"], remaining=[], design_questions=[], regressions=[], recommended_next=[],
        )
        self.assertIn(packet.REVIEW_START, text)
        self.assertIn(packet.REVIEW_END, text)
        for field in ["run:", "status:", "request:", "implemented:", "tests:", "qa:", "changed:", "remaining:", "design_questions:", "regressions:", "recommended_next:"]:
            self.assertIn(field, text)

    def test_report_chatgpt_prints_packet_to_stdout(self):
        run_id = self._make_run()
        old_cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            self.assertEqual(cli.cmd_report(argparse.Namespace(run=run_id, chatgpt=False, clipboard=False)), 0)
            buf = io.StringIO()
            import contextlib
            with contextlib.redirect_stdout(buf):
                self.assertEqual(cli.cmd_report(argparse.Namespace(run=run_id, chatgpt=True, clipboard=False)), 0)
        finally:
            os.chdir(old_cwd)
        printed = buf.getvalue()
        self.assertIn(packet.REVIEW_START, printed)
        self.assertIn(run_id, printed)

    def test_human_required_generates_review_packet_and_needs_human(self):
        run_id = self._make_run()
        human_required_plan = (
            "# Claude Plan\n## 要求の解釈\nテスト\n"
            "## 仕様上の不明点\nFacingのデフォルトはどちらですか？\n"
            "## 推奨executor\nHUMAN_REQUIRED\n"
        )

        def fake_invoke(*, role, prompt, repo_root, log_path, model=None, timeout=None, profile="manual", config=None):
            runstore.write_run_file(repo_root, run_id, "claude_plan.md", human_required_plan)
            fake_result = type("R", (), {"ok": True, "exit_code": 0})()
            return type("Inv", (), {"result": fake_result, "parsed_json": None})()

        original_invoke = claude_adapter.invoke
        claude_adapter.invoke = fake_invoke
        old_cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            rc = cli.cmd_plan(argparse.Namespace(run=run_id, dry_run=False, model=None))
        finally:
            os.chdir(old_cwd)
            claude_adapter.invoke = original_invoke

        self.assertEqual(rc, 0)
        meta = runstore.load_metadata(self.repo, run_id)
        self.assertEqual(meta["executor"], "HUMAN_REQUIRED")
        self.assertIsNotNone(runstore.read_run_file(self.repo, run_id, "needs_human.md"))
        review = runstore.read_run_file(self.repo, run_id, "chatgpt_review_packet.md")
        self.assertIsNotNone(review)
        self.assertIn("HUMAN_REQUIRED", review)
        self.assertIn("Facingのデフォルトはどちらですか？", review)


class ResumeTests(unittest.TestCase):
    """resumeで過去データを破壊しないことの確認"""

    def setUp(self):
        self.repo = make_fixture_repo()
        old_cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            cli.cmd_new(argparse.Namespace(request="resume確認", file=None, clipboard=False))
        finally:
            os.chdir(old_cwd)
        self.run_id = runstore.get_current(self.repo)
        runstore.write_run_file(
            self.repo, self.run_id, "claude_plan.md",
            "# Claude Plan\n## 仕様上の不明点\n未確定\n## 推奨executor\nHUMAN_REQUIRED\n",
        )
        runstore.update_metadata(self.repo, self.run_id, executor="HUMAN_REQUIRED")

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def _resume(self, response_text):
        old_cwd = os.getcwd()
        old_stdin = sys.stdin
        sys.stdin = io.StringIO(response_text)
        os.chdir(self.repo)
        try:
            return cli.cmd_resume(argparse.Namespace(run_id=self.run_id, file=None, clipboard=False, dry_run=True, model=None))
        finally:
            os.chdir(old_cwd)
            sys.stdin = old_stdin

    def test_two_resume_rounds_preserve_all_prior_artifacts(self):
        original_plan = runstore.read_run_file(self.repo, self.run_id, "claude_plan.md")

        self.assertEqual(self._resume("A案でお願いします"), 0)
        self.assertEqual(self._resume("やっぱりB案で"), 0)

        # The original plan must never be touched by resume.
        self.assertEqual(runstore.read_run_file(self.repo, self.run_id, "claude_plan.md"), original_plan)
        # Both rounds of human input must survive, unmodified and distinct.
        r1 = runstore.read_run_file(self.repo, self.run_id, "human_response_001.md")
        r2 = runstore.read_run_file(self.repo, self.run_id, "human_response_002.md")
        self.assertEqual(r1, "A案でお願いします")
        self.assertEqual(r2, "やっぱりB案で")
        # Both resume plan attempts must exist side by side.
        self.assertIsNotNone(runstore.read_run_file(self.repo, self.run_id, "claude_plan_resume_001.md"))
        self.assertIsNotNone(runstore.read_run_file(self.repo, self.run_id, "claude_plan_resume_002.md"))
        self.assertEqual(runstore.latest_plan_filename(self.repo, self.run_id), "claude_plan_resume_002.md")


class ConfigFileTests(unittest.TestCase):
    """設定ファイル(.agent-flow.json)読込"""

    def setUp(self):
        self.repo = tempfile.mkdtemp(prefix="agent-flow-config-")

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def test_defaults_used_when_no_config_file(self):
        cfg = config_mod.load_config(self.repo)
        self.assertEqual(cfg["commands"]["test"], "npm test")
        self.assertEqual(cfg["context"]["rules"], ["GAME_RULES.md", "DESIGN.md"])
        self.assertEqual(cfg["project"]["name"], os.path.basename(self.repo))

    def test_project_config_overrides_merge_over_defaults(self):
        with open(os.path.join(self.repo, config_mod.CONFIG_FILENAME), "w", encoding="utf-8") as f:
            json_text = '{"project": {"name": "friend-project"}, "commands": {"test": "pytest"}}'
            f.write(json_text)
        cfg = config_mod.load_config(self.repo)
        self.assertEqual(cfg["project"]["name"], "friend-project")
        self.assertEqual(cfg["commands"]["test"], "pytest")
        # Untouched defaults must survive the merge.
        self.assertEqual(cfg["commands"]["start"], "npm start")
        self.assertEqual(cfg["agents"]["default"], "claude")

    def test_spec_reference_path_follows_configured_chain(self):
        cfg = config_mod.load_config(self.repo)
        cfg["context"]["rules"] = ["CUSTOM_RULES.md", "FALLBACK.md"]
        self.assertEqual(config_mod.spec_reference_path(self.repo, cfg), "FALLBACK.md")
        with open(os.path.join(self.repo, "CUSTOM_RULES.md"), "w", encoding="utf-8") as f:
            f.write("rules\n")
        self.assertEqual(config_mod.spec_reference_path(self.repo, cfg), "CUSTOM_RULES.md")

    def test_default_provider_budget_hints_are_unknown_not_a_guessed_middle_value(self):
        cfg = config_mod.load_config(self.repo)
        self.assertEqual(config_mod.budget_hint(cfg, "claude"), "unknown")
        self.assertEqual(config_mod.budget_hint(cfg, "codex"), "unknown")
        self.assertEqual(cfg["providers"]["local"]["availability"], "unavailable")

    def test_project_config_can_set_a_real_budget_hint_per_provider(self):
        with open(os.path.join(self.repo, config_mod.CONFIG_FILENAME), "w", encoding="utf-8") as f:
            f.write('{"providers": {"claude": {"budget_hint": "low"}, "codex": {"budget_hint": "HIGH"}}}')
        cfg = config_mod.load_config(self.repo)
        self.assertEqual(config_mod.budget_hint(cfg, "claude"), "low")
        self.assertEqual(config_mod.budget_hint(cfg, "codex"), "high")

    def test_invalid_or_missing_budget_hint_resolves_to_unknown_never_a_guess(self):
        with open(os.path.join(self.repo, config_mod.CONFIG_FILENAME), "w", encoding="utf-8") as f:
            f.write('{"providers": {"claude": {"budget_hint": "extremely high"}}}')
        cfg = config_mod.load_config(self.repo)
        self.assertEqual(config_mod.budget_hint(cfg, "claude"), "unknown")
        self.assertEqual(config_mod.budget_hint(cfg, "some_future_provider"), "unknown")

    def test_default_config_exposes_models_and_budget_without_breaking_old_shape(self):
        cfg = config_mod.load_config(self.repo)
        self.assertEqual(cfg["models"]["default"], "sonnet")
        self.assertEqual(cfg["models"]["escalation"], "opus")
        self.assertIsNone(cfg["budget"]["max_cost_usd_per_run"])
        self.assertEqual(cfg["budget"]["max_opus_calls_per_run"], 1)
        self.assertEqual(cfg["workflow"]["max_sonnet_fix_rounds"], 2)
        # Old shape (pre-v0.3 keys) must still be intact.
        self.assertEqual(cfg["commands"]["test"], "npm test")

    def test_resolve_model_defaults_to_sonnet_when_unspecified(self):
        cfg = config_mod.load_config(self.repo)
        self.assertEqual(config_mod.resolve_model(None, cfg), "sonnet")

    def test_resolve_model_cli_override_always_wins(self):
        cfg = config_mod.load_config(self.repo)
        cfg["models"]["default"] = "opus"  # even if a project weirdly configures this
        self.assertEqual(config_mod.resolve_model("fable", cfg), "fable")

    def test_resolve_model_escalation_uses_escalation_slot(self):
        cfg = config_mod.load_config(self.repo)
        self.assertEqual(config_mod.resolve_model(None, cfg, escalation=True), "opus")
        self.assertEqual(config_mod.resolve_model("sonnet", cfg, escalation=True), "sonnet")

    def test_resolve_model_survives_a_config_file_predating_the_models_key(self):
        with open(os.path.join(self.repo, config_mod.CONFIG_FILENAME), "w", encoding="utf-8") as f:
            f.write('{"commands": {"test": "pytest"}}')
        cfg = config_mod.load_config(self.repo)
        self.assertEqual(config_mod.resolve_model(None, cfg), "sonnet")


from agent_flow import fingerprint  # noqa: E402


class ExternalChangeDetectionTests(unittest.TestCase):
    """EXTERNAL_CHANGE_DETECTED: 検出・自動停止・Review Packet・baseline履歴"""

    def setUp(self):
        self.repo = make_fixture_repo()
        old_cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            cli.cmd_new(argparse.Namespace(request="外部変更検出テスト", file=None, clipboard=False))
        finally:
            os.chdir(old_cwd)
        self.run_id = runstore.get_current(self.repo)

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def _external_edit(self):
        with open(os.path.join(self.repo, "README.md"), "a", encoding="utf-8") as f:
            f.write("edited by an unrelated process\n")
        with open(os.path.join(self.repo, "new_from_outside.md"), "w", encoding="utf-8") as f:
            f.write("created by an unrelated process\n")

    def test_idle_window_change_is_detected_and_halts_automatically(self):
        self._external_edit()
        old_cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            rc = cli.cmd_plan(argparse.Namespace(run=self.run_id, dry_run=True, model=None))
        finally:
            os.chdir(old_cwd)
        self.assertEqual(rc, cli.EXTERNAL_CHANGE_EXIT_CODE)
        meta = runstore.load_metadata(self.repo, self.run_id)
        self.assertTrue(meta.get("external_change_detected"))

    def test_new_untracked_file_alone_is_detected(self):
        with open(os.path.join(self.repo, "surprise.md"), "w", encoding="utf-8") as f:
            f.write("nobody asked for this file\n")
        old_cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            rc = cli.cmd_plan(argparse.Namespace(run=self.run_id, dry_run=True, model=None))
        finally:
            os.chdir(old_cwd)
        self.assertEqual(rc, cli.EXTERNAL_CHANGE_EXIT_CODE)
        report = runstore.read_run_file(self.repo, self.run_id, "external_change_001.md")
        self.assertIn("surprise.md", report)

    def test_review_packet_generated_on_detection(self):
        self._external_edit()
        old_cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            cli.cmd_plan(argparse.Namespace(run=self.run_id, dry_run=True, model=None))
        finally:
            os.chdir(old_cwd)
        review = runstore.read_run_file(self.repo, self.run_id, "chatgpt_review_packet.md")
        self.assertIsNotNone(review)
        self.assertIn("status: EXTERNAL_CHANGE_DETECTED", review)
        self.assertIn("README.md", review)
        self.assertIn("recommended_next", review)
        self.assertIn("--accept-baseline", review)

    def test_baseline_history_preserved_across_accept(self):
        self._external_edit()
        old_cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            cli.cmd_plan(argparse.Namespace(run=self.run_id, dry_run=True, model=None))
            baseline_1 = runstore.load_latest_baseline_snapshot(self.repo, self.run_id)
            rc = cli.cmd_resume(argparse.Namespace(
                run_id=self.run_id, file=None, clipboard=False, dry_run=True, model=None, accept_baseline=True,
            ))
        finally:
            os.chdir(old_cwd)
        self.assertEqual(rc, 0)
        files = runstore.list_baseline_snapshots(self.repo, self.run_id)
        self.assertEqual(files, ["baseline_001.json", "baseline_002.json"])
        # baseline_001 (pre-external-change) must be untouched by the accept.
        with open(runstore.run_path(self.repo, self.run_id, "baseline_001.json"), encoding="utf-8") as f:
            import json
            self.assertEqual(json.load(f), baseline_1)
        meta = runstore.load_metadata(self.repo, self.run_id)
        self.assertFalse(meta.get("external_change_detected"))

    def test_accept_baseline_unblocks_the_halted_phase(self):
        self._external_edit()
        old_cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            rc1 = cli.cmd_plan(argparse.Namespace(run=self.run_id, dry_run=True, model=None))
            self.assertEqual(rc1, cli.EXTERNAL_CHANGE_EXIT_CODE)
            cli.cmd_resume(argparse.Namespace(
                run_id=self.run_id, file=None, clipboard=False, dry_run=True, model=None, accept_baseline=True,
            ))
            rc2 = cli.cmd_plan(argparse.Namespace(run=self.run_id, dry_run=True, model=None))
        finally:
            os.chdir(old_cwd)
        self.assertEqual(rc2, 0)

    def test_normal_implement_does_not_false_positive_on_its_own_ai_edits(self):
        run_id = self.run_id
        runstore.update_metadata(self.repo, run_id, executor="CLAUDE")
        runstore.write_run_file(self.repo, run_id, "claude_plan.md", "# plan\n## 推奨executor\nCLAUDE\n")
        runstore.mark_step(self.repo, run_id, "plan", "completed", executor="CLAUDE")

        def fake_invoke(*, role, prompt, repo_root, log_path, model=None, timeout=None, profile="manual", config=None):
            # Simulate the AI legitimately editing a game file during implement.
            with open(os.path.join(repo_root, "README.md"), "a", encoding="utf-8") as f:
                f.write("legitimate AI edit\n")
            fake_result = type("R", (), {"ok": True, "exit_code": 0})()
            return type("Inv", (), {"result": fake_result, "parsed_json": None})()

        original_invoke = claude_adapter.invoke
        claude_adapter.invoke = fake_invoke
        old_cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            rc = cli.cmd_implement(argparse.Namespace(
                run=run_id, dry_run=False, model=None, no_codex=False, claude_only=False,
            ))
        finally:
            os.chdir(old_cwd)
            claude_adapter.invoke = original_invoke
        self.assertEqual(rc, 0, "implement must not false-positive on the AI's own legitimate edits")
        meta = runstore.load_metadata(self.repo, run_id)
        self.assertFalse(meta.get("external_change_detected"))

    def test_failed_implement_invocation_is_not_reported_as_completed(self):
        """A quota-exhausted (or otherwise failed) claude invocation during
        implement must halt, not be silently treated as a successful
        implementation. Found live 2026-09-13: a real 429 mid-implement
        produced an `implement: completed` run and a final report claiming
        success, despite zero code changes -- cmd_implement's CLAUDE/CODEX
        branches never checked invocation.result.ok, unlike cmd_plan/cmd_qa
        which both do."""
        run_id = self.run_id
        runstore.update_metadata(self.repo, run_id, executor="CLAUDE")
        runstore.write_run_file(self.repo, run_id, "claude_plan.md", "# plan\n## 推奨executor\nCLAUDE\n")
        runstore.mark_step(self.repo, run_id, "plan", "completed", executor="CLAUDE")

        def fake_invoke(*, role, prompt, repo_root, log_path, model=None, timeout=None, profile="manual", config=None):
            # Simulate a quota-exhausted call: no files touched, ok=False.
            fake_result = type("R", (), {"ok": False, "exit_code": 1})()
            return type("Inv", (), {"result": fake_result, "parsed_json": None})()

        original_invoke = claude_adapter.invoke
        claude_adapter.invoke = fake_invoke
        old_cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            rc = cli.cmd_implement(argparse.Namespace(
                run=run_id, dry_run=False, model=None, no_codex=False, claude_only=False,
            ))
        finally:
            os.chdir(old_cwd)
            claude_adapter.invoke = original_invoke
        self.assertNotEqual(rc, 0, "a failed AI invocation must not report success (rc=0)")
        meta = runstore.load_metadata(self.repo, run_id)
        self.assertEqual(meta.get("steps", {}).get("implement", {}).get("status"), "failed")

    def test_failed_codex_implement_invocation_is_not_reported_as_completed(self):
        """Same as above, for the CODEX executor branch."""
        run_id = self.run_id
        runstore.update_metadata(self.repo, run_id, executor="CODEX")
        runstore.write_run_file(self.repo, run_id, "claude_plan.md", "# plan\n## 推奨executor\nCODEX\n")
        runstore.mark_step(self.repo, run_id, "plan", "completed", executor="CODEX")

        def fake_invoke(*, prompt, repo_root, log_path, last_message_path, sandbox="workspace-write", model=None, reasoning_effort=None, timeout=None):
            fake_result = type("R", (), {"ok": False, "exit_code": 1})()
            return type("Inv", (), {"result": fake_result, "last_message": None})()

        original_available = codex_adapter.is_available
        original_invoke = codex_adapter.invoke
        codex_adapter.is_available = lambda: True
        codex_adapter.invoke = fake_invoke
        old_cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            rc = cli.cmd_implement(argparse.Namespace(
                run=run_id, dry_run=False, model=None, no_codex=False, claude_only=False,
            ))
        finally:
            os.chdir(old_cwd)
            codex_adapter.is_available = original_available
            codex_adapter.invoke = original_invoke
        self.assertNotEqual(rc, 0, "a failed Codex invocation must not report success (rc=0)")
        meta = runstore.load_metadata(self.repo, run_id)
        self.assertEqual(meta.get("steps", {}).get("implement", {}).get("status"), "failed")


class NoDestructiveGitOperationsTests(unittest.TestCase):
    """agent-flow自身のコードにdestructiveなgit操作が実装されていないことの確認"""

    FORBIDDEN_PATTERNS = ["reset", "--hard", "checkout", "restore", "clean", "-fd", "push"]

    def test_gitutil_only_implements_read_only_operations(self):
        gitutil_path = os.path.join(os.path.dirname(cli.__file__), "gitutil.py")
        with open(gitutil_path, encoding="utf-8") as f:
            src = f.read()
        # gitutil.py is the single place allowed to build `git <subcommand>`
        # argv lists; it must only ever call read-only subcommands.
        # ls-files/log added in v0.8 for context_reducer.py (tracked file
        # list + recent-history signal) -- both are pure reads.
        allowed = {"rev-parse", "branch", "status", "diff", "ls-files", "log"}
        import re as _re
        for call in _re.findall(r'\["git",\s*"([a-z-]+)"', src):
            self.assertIn(call, allowed, f"unexpected git subcommand in gitutil.py: {call}")

    def test_no_destructive_subcommand_strings_outside_the_disallow_list(self):
        tools_dir = os.path.dirname(os.path.dirname(os.path.abspath(cli.__file__)))
        self_path = os.path.abspath(__file__)
        offenders = []
        for root, _dirs, files in os.walk(tools_dir):
            if "__pycache__" in root:
                continue
            for name in files:
                if not name.endswith(".py"):
                    continue
                path = os.path.join(root, name)
                if os.path.abspath(path) == self_path:
                    continue  # this test file itself documents/searches for these strings
                with open(path, encoding="utf-8") as f:
                    lines = f.readlines()
                for lineno, line in enumerate(lines, 1):
                    window = "".join(lines[max(0, lineno - 3):lineno + 1]).lower()
                    if "bash(git" in window or "disallow" in window:
                        continue  # the claude_adapter denylist mentions these on purpose
                    if "行っていません" in window or "禁止" in window or "しないこと" in window:
                        continue  # user-facing/prompt text stating these are NOT performed
                    if any(tok in line for tok in ["reset --hard", 'checkout", "--', "restore .", "clean -fd", "git push"]):
                        offenders.append(f"{path}:{lineno}: {line.strip()}")
        self.assertEqual(offenders, [])


class GitutilNoCommitsTests(unittest.TestCase):
    """v0.9 adversarial testing (2026-09-13): a freshly `git init`'d
    repository with zero commits is a real, plausible state (a brand
    new project's very first `agent-flow new`/`status`), not just a
    theoretical edge case -- gitutil.head() used to raise GitError
    (unhandled all the way up to main()'s generic "gitエラー: ..."
    handler) instead of reporting it as a normal, displayable value."""

    def setUp(self):
        self.repo = tempfile.mkdtemp(prefix="agent-flow-no-commits-")
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def test_head_reports_no_commits_yet_instead_of_raising(self):
        self.assertEqual(gitutil.head(self.repo), "(no commits yet)")

    def test_head_reflects_the_first_commit_once_it_exists(self):
        self.assertEqual(gitutil.head(self.repo), "(no commits yet)")
        with open(os.path.join(self.repo, "a.txt"), "w", encoding="utf-8") as f:
            f.write("x")
        subprocess.run(["git", "add", "a.txt"], cwd=self.repo, check=True)
        subprocess.run(["git", "-c", "user.email=t@example.com", "-c", "user.name=t",
                         "commit", "-q", "-m", "first"], cwd=self.repo, check=True)
        head_after = gitutil.head(self.repo)
        self.assertNotEqual(head_after, "(no commits yet)")
        self.assertEqual(len(head_after), 40)  # a real commit sha

    def test_other_gitutil_reads_are_unaffected_by_zero_commits(self):
        # branch/status_short/diff_stat must keep working exactly as
        # they already did -- only head() needed this fallback.
        self.assertEqual(gitutil.status_short(self.repo), "")
        self.assertIsInstance(gitutil.branch(self.repo), str)

    def test_cmd_status_succeeds_on_a_zero_commit_repository(self):
        import contextlib

        old_cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli.cmd_status(argparse.Namespace())
        finally:
            os.chdir(old_cwd)
        self.assertEqual(rc, 0)
        self.assertIn("(no commits yet)", buf.getvalue())

    def test_build_snapshot_succeeds_on_a_zero_commit_repository(self):
        snap = fingerprint.build_snapshot(self.repo, run_dir_rel="docs/agent_runs/dummy")
        self.assertEqual(snap["head"], "(no commits yet)")

    def test_a_genuine_git_failure_other_than_missing_head_still_raises(self):
        # head() must not swallow every git error -- only the specific
        # "HEAD doesn't resolve yet" case. A repo whose .git is missing
        # entirely (not just commit-less) is a different, real failure.
        not_a_repo = tempfile.mkdtemp(prefix="agent-flow-not-a-repo-")
        try:
            with self.assertRaises(gitutil.GitError):
                gitutil.head(not_a_repo)
        finally:
            shutil.rmtree(not_a_repo, ignore_errors=True)


class PermissionProfileTests(unittest.TestCase):
    """権限プロファイルの解決とツールスコープの確認"""

    def test_resolve_profile_defaults_to_manual(self):
        cfg = config_mod.load_config(tempfile.mkdtemp(prefix="profile-"))
        self.assertEqual(config_mod.resolve_profile(None, cfg), "manual")

    def test_explicit_profile_always_wins_over_config(self):
        cfg = config_mod.load_config(tempfile.mkdtemp(prefix="profile-"))
        cfg["permissions"]["profile"] = "safe"
        self.assertEqual(config_mod.resolve_profile("auto", cfg), "auto")

    def test_config_can_opt_into_auto_without_a_flag(self):
        cfg = config_mod.load_config(tempfile.mkdtemp(prefix="profile-"))
        cfg["permissions"]["profile"] = "auto"
        self.assertEqual(config_mod.resolve_profile(None, cfg), "auto")

    def test_invalid_profile_rejected(self):
        cfg = config_mod.load_config(tempfile.mkdtemp(prefix="profile-"))
        with self.assertRaises(ValueError):
            config_mod.resolve_profile("dangerous", cfg)

    def test_auto_profile_widens_git_read_access_without_weakening_denylist(self):
        manual = claude_adapter.resolve_tools("implement", "manual")
        auto = claude_adapter.resolve_tools("implement", "auto")
        self.assertNotIn("Bash(git log*)", manual["allowed"])
        self.assertIn("Bash(git log*)", auto["allowed"])
        self.assertIn("Bash(git show*)", auto["allowed"])
        for pattern in claude_adapter.DESTRUCTIVE_DISALLOW:
            self.assertIn(pattern, manual["disallowed"])
            self.assertIn(pattern, auto["disallowed"])

    def test_safe_profile_never_grants_edit_or_bash_even_for_mutating_roles(self):
        for role in ("implement", "qa"):
            tools = claude_adapter.resolve_tools(role, "safe")
            self.assertNotIn("Edit", tools["allowed"])
            self.assertFalse(any(t.startswith("Bash") for t in tools["allowed"]))

    def test_planner_scope_is_identical_across_all_profiles(self):
        scopes = [claude_adapter.resolve_tools("planner", p) for p in ("safe", "manual", "auto")]
        self.assertTrue(all(s == scopes[0] for s in scopes))


class AutoFixLoopTests(unittest.TestCase):
    """自動修正ループ: 上限到達でFAILED停止、それ以前は成功で終了"""

    def _repo_with_always_failing_tests(self, max_rounds: int) -> str:
        repo = make_fixture_repo()
        fake_test_cmd = (
            'python3 -c "'
            'print(chr(8505)+\' tests 1\');'
            'print(chr(8505)+\' pass 0\');'
            'print(chr(8505)+\' fail 1\');'
            'import sys;sys.exit(1)"'
        )
        with open(os.path.join(repo, ".agent-flow.json"), "w", encoding="utf-8") as f:
            import json
            json.dump({
                "commands": {"test": fake_test_cmd},
                "workflow": {"max_auto_fix_rounds": max_rounds},
            }, f)
        return repo

    def _mock_invoke_always_claude_never_fixes(self, calls: list):
        def fake_invoke(*, role, prompt, repo_root, log_path, model=None, timeout=None,
                         profile="manual", config=None):
            calls.append(role)
            if role == "planner":
                run_id = runstore.get_current(repo_root)
                runstore.write_run_file(
                    repo_root, run_id, "claude_plan.md",
                    "# plan\n## 要求の解釈\nテスト\n## 推奨executor\nCLAUDE\n",
                )
            elif role == "qa":
                run_id = runstore.get_current(repo_root)
                # Mirror cmd_qa's own round-suffix scheme (round1 has no
                # suffix; round2+ is _NNN) so the file we write matches the
                # name cmd_qa reads back for whichever round is active.
                if runstore.read_run_file(repo_root, run_id, "claude_qa.md") is None:
                    suffix = ""
                else:
                    n = 2
                    while runstore.read_run_file(repo_root, run_id, f"claude_qa_{n:03d}.md") is not None:
                        n += 1
                    suffix = f"_{n:03d}"
                runstore.write_run_file(
                    repo_root, run_id, f"claude_qa{suffix}.md",
                    "# Claude QA Report\n\n修正を試みたが解決しなかった想定。\n",
                )
            fake_result = type("R", (), {"ok": True, "exit_code": 0})()
            return type("Inv", (), {"result": fake_result, "parsed_json": None})()
        return fake_invoke

    def test_stops_as_failed_after_max_rounds_of_persistent_failure(self):
        max_rounds = 2
        repo = self._repo_with_always_failing_tests(max_rounds)
        calls: list = []
        original_invoke = claude_adapter.invoke
        claude_adapter.invoke = self._mock_invoke_always_claude_never_fixes(calls)
        old_cwd = os.getcwd()
        os.chdir(repo)
        try:
            rc = cli.cmd_run(argparse.Namespace(
                request="常に失敗するテストの自動修正上限確認", file=None, clipboard=False,
                auto=True, stop_after_plan=False, no_codex=False, claude_only=False, claude=True,
                dry_run=False, model=None,
            ))
            run_id = runstore.get_current(repo)
        finally:
            os.chdir(old_cwd)
            claude_adapter.invoke = original_invoke
            shutil.rmtree(repo, ignore_errors=True)

        self.assertEqual(rc, cli.FAILED_EXIT_CODE)
        self.assertEqual(calls.count("qa"), max_rounds)
        self.assertIn("planner", calls)

    def test_succeeds_without_exhausting_rounds_when_tests_pass(self):
        repo = make_fixture_repo()
        with open(os.path.join(repo, ".agent-flow.json"), "w", encoding="utf-8") as f:
            import json
            json.dump({"commands": {"test": "true"}}, f)  # a command that always exits 0
        calls: list = []

        def fake_invoke(*, role, prompt, repo_root, log_path, model=None, timeout=None,
                         profile="manual", config=None):
            calls.append(role)
            run_id = runstore.get_current(repo_root)
            if role == "planner":
                runstore.write_run_file(
                    repo_root, run_id, "claude_plan.md",
                    "# plan\n## 要求の解釈\nテスト\n## 推奨executor\nCLAUDE\n",
                )
            elif role == "qa":
                runstore.write_run_file(repo_root, run_id, "claude_qa.md", "# Claude QA Report\n\n問題なし。\n")
            fake_result = type("R", (), {"ok": True, "exit_code": 0})()
            return type("Inv", (), {"result": fake_result, "parsed_json": None})()

        original_invoke = claude_adapter.invoke
        claude_adapter.invoke = fake_invoke
        old_cwd = os.getcwd()
        os.chdir(repo)
        try:
            rc = cli.cmd_run(argparse.Namespace(
                request="正常系", file=None, clipboard=False,
                auto=True, stop_after_plan=False, no_codex=False, claude_only=False, claude=True,
                dry_run=False, model=None,
            ))
        finally:
            os.chdir(old_cwd)
            claude_adapter.invoke = original_invoke
            shutil.rmtree(repo, ignore_errors=True)

        self.assertEqual(rc, 0)
        self.assertEqual(calls.count("qa"), 1)


class TestCountParsingTests(unittest.TestCase):
    """テスト件数パースの汎用性: node --test / python unittest / 未知フォーマットのexit_codeフォールバック"""

    def test_node_test_format_parsed_exactly(self):
        text = "ℹ tests 81\nℹ pass 81\nℹ fail 0\n"
        counts = cli._test_counts(text, exit_code=0)
        self.assertEqual(counts["total"], 81)
        self.assertFalse(counts["failed_bool"])

    def test_python_unittest_success_format_parsed(self):
        text = "test_add (test_app.TestApp.test_add) ... ok\n\n----------------------------------------------------------------------\nRan 1 test in 0.000s\n\nOK\n"
        counts = cli._test_counts(text, exit_code=0)
        self.assertEqual(counts["total"], 1)
        self.assertEqual(counts["failed"], 0)
        self.assertFalse(counts["failed_bool"])

    def test_python_unittest_failure_format_parsed(self):
        text = "Ran 3 tests in 0.001s\n\nFAILED (failures=1, errors=1)\n"
        counts = cli._test_counts(text, exit_code=1)
        self.assertEqual(counts["total"], 3)
        self.assertEqual(counts["failed"], 2)
        self.assertTrue(counts["failed_bool"])

    def test_unknown_format_falls_back_to_exit_code_not_silent_success(self):
        counts_ok = cli._test_counts("something a future test runner prints", exit_code=0)
        counts_fail = cli._test_counts("something a future test runner prints", exit_code=1)
        self.assertIsNone(counts_ok["total"])
        self.assertFalse(counts_ok["failed_bool"])
        self.assertIsNone(counts_fail["total"])
        self.assertTrue(counts_fail["failed_bool"], "an unparseable but nonzero-exit test run must never be treated as passing")


from agent_flow import metrics as metrics_mod, preflight  # noqa: E402

LOW_RISK_PACKET = """--- AGENT-FLOW REQUEST ---
title: add-subtract-function
priority: low

goal:
既存のadd()を壊さずsubtract()を追加する。

requirements:
- subtract(a, b)を追加
- unittestを追加

do_not_change:
- add()の既存挙動

design_status:
confirmed
--- END AGENT-FLOW REQUEST ---
"""


def make_preflight_repo(*, fast_path="off", test_cmd="true", with_rules=True) -> str:
    """Fixture whose config and spec file let a well-formed request reach LOW."""
    path = make_fixture_repo()
    if with_rules:
        with open(os.path.join(path, "RULES.md"), "w", encoding="utf-8") as f:
            f.write("# rules\n")
    import json as _json
    with open(os.path.join(path, ".agent-flow.json"), "w", encoding="utf-8") as f:
        _json.dump({
            "commands": {"test": test_cmd},
            "context": {"rules": ["RULES.md"]},
            "workflow": {"fast_path": fast_path},
        }, f)
    return path


class StaticPreflightTests(unittest.TestCase):
    """LLMを呼ばない静的リスク判定"""

    def setUp(self):
        self.repo = make_preflight_repo()
        self.config = config_mod.load_config(self.repo)

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def _risk(self, text):
        return preflight.evaluate(packet.parse_request_packet(text), repo_root=self.repo, config=self.config)

    def test_well_formed_request_reaches_low(self):
        result = self._risk(LOW_RISK_PACKET)
        self.assertEqual(result.risk, preflight.RISK_LOW)
        self.assertTrue(result.fast_path_eligible)
        self.assertEqual(result.signals, ())

    def test_design_status_not_confirmed_blocks_low(self):
        result = self._risk(LOW_RISK_PACKET.replace("confirmed", "draft"))
        self.assertEqual(result.risk, preflight.RISK_MEDIUM)
        self.assertIn("R01_design_status", [s.rule_id for s in result.signals])

    def test_vague_or_empty_do_not_change_blocks_low(self):
        vague = self._risk(LOW_RISK_PACKET.replace("- add()の既存挙動", "- なし"))
        self.assertEqual(vague.risk, preflight.RISK_MEDIUM)
        removed = LOW_RISK_PACKET.replace("do_not_change:\n- add()の既存挙動\n\n", "")
        self.assertNotEqual(self._risk(removed).risk, preflight.RISK_LOW)

    def test_freeform_request_never_reaches_low(self):
        result = self._risk("subtract を追加してください")
        self.assertNotEqual(result.risk, preflight.RISK_LOW)
        self.assertIn("R03_unstructured", [s.rule_id for s in result.signals])

    def test_public_behavior_change_is_high(self):
        result = self._risk(LOW_RISK_PACKET.replace("unittestを追加", "公開APIのシグネチャを変更"))
        self.assertEqual(result.risk, preflight.RISK_HIGH)

    def test_state_model_change_is_high(self):
        result = self._risk(LOW_RISK_PACKET.replace("unittestを追加", "セーブデータのマイグレーションを追加"))
        self.assertEqual(result.risk, preflight.RISK_HIGH)

    def test_security_sensitive_is_high(self):
        result = self._risk(LOW_RISK_PACKET.replace("unittestを追加", "認証tokenの検証を追加"))
        self.assertEqual(result.risk, preflight.RISK_HIGH)

    def test_orchestrator_self_modification_is_high(self):
        result = self._risk(LOW_RISK_PACKET.replace("- subtract(a, b)を追加", "- tools/agent_flow/cli.py を変更"))
        self.assertEqual(result.risk, preflight.RISK_HIGH)

    def test_missing_test_command_is_high(self):
        repo = make_preflight_repo(test_cmd="")
        try:
            cfg = config_mod.load_config(repo)
            result = preflight.evaluate(packet.parse_request_packet(LOW_RISK_PACKET), repo_root=repo, config=cfg)
            self.assertEqual(result.risk, preflight.RISK_HIGH)
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    def test_unrunnable_test_command_is_high(self):
        repo = make_preflight_repo(test_cmd="this-binary-does-not-exist-xyz --run")
        try:
            cfg = config_mod.load_config(repo)
            result = preflight.evaluate(packet.parse_request_packet(LOW_RISK_PACKET), repo_root=repo, config=cfg)
            self.assertEqual(result.risk, preflight.RISK_HIGH)
            self.assertIn("R08b_test_command_missing", [s.rule_id for s in result.signals])
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    def test_missing_canonical_spec_records_unknown_and_blocks_low(self):
        repo = make_preflight_repo(with_rules=False)
        try:
            cfg = config_mod.load_config(repo)
            result = preflight.evaluate(packet.parse_request_packet(LOW_RISK_PACKET), repo_root=repo, config=cfg)
            self.assertNotEqual(result.risk, preflight.RISK_LOW)
            self.assertTrue(result.unknowns, "a rule that cannot be evaluated must be recorded as unknown")
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    def test_result_is_deterministic(self):
        import json as _json
        first = _json.dumps(self._risk(LOW_RISK_PACKET).to_dict(), sort_keys=True)
        second = _json.dumps(self._risk(LOW_RISK_PACKET).to_dict(), sort_keys=True)
        self.assertEqual(first, second)

    def test_risk_is_monotonic_signals_only_escalate(self):
        base = self._risk(LOW_RISK_PACKET).risk
        escalated = self._risk(LOW_RISK_PACKET.replace("unittestを追加", "認証tokenを扱う")).risk
        self.assertEqual(base, preflight.RISK_LOW)
        self.assertEqual(escalated, preflight.RISK_HIGH)
        # Adding a risky phrase must never make a request look safer.
        self.assertGreaterEqual(preflight._ORDER[escalated], preflight._ORDER[base])

    def test_evaluate_runs_without_any_ai_adapter(self):
        original_claude, original_codex = claude_adapter.invoke, codex_adapter.invoke

        def boom(*args, **kwargs):
            raise AssertionError("preflight must never invoke an AI adapter")

        claude_adapter.invoke = boom
        codex_adapter.invoke = boom
        try:
            self.assertEqual(self._risk(LOW_RISK_PACKET).risk, preflight.RISK_LOW)
        finally:
            claude_adapter.invoke = original_claude
            codex_adapter.invoke = original_codex

    def test_preflight_source_does_not_import_ai_adapters(self):
        """Checks real imports, not prose: the module docstring legitimately
        names the adapters while explaining why it must not import them."""
        import ast
        with open(preflight.__file__, encoding="utf-8") as f:
            tree = ast.parse(f.read())
        imported: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported += [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                imported.append(node.module or "")
                imported += [f"{node.module or ''}.{alias.name}" for alias in node.names]
        joined = " ".join(imported)
        for forbidden in ("claude_adapter", "codex_adapter", "subprocess"):
            self.assertNotIn(forbidden, joined, f"preflight.py must not import {forbidden}")


class FastPathTests(unittest.TestCase):
    """LOW risk fast path: planner/QAの省略と、安全条件の維持"""

    def setUp(self):
        self.original_invoke = claude_adapter.invoke
        self.calls: list = []

    def tearDown(self):
        claude_adapter.invoke = self.original_invoke

    def _install_fake(self, *, implement_body=None, post_body="実行者: CLAUDE\n実装しました。\n"):
        calls = self.calls

        def fake_invoke(*, role, prompt, repo_root, log_path, model=None, timeout=None,
                         profile="manual", config=None):
            calls.append(role)
            run_id = runstore.get_current(repo_root)
            if role == "planner":
                runstore.write_run_file(repo_root, run_id, "claude_plan.md",
                                        "# plan\n## 要求の解釈\nテスト\n## 推奨executor\nCLAUDE\n")
            elif role == "implement":
                if implement_body is not None:
                    implement_body(repo_root)
                else:
                    with open(os.path.join(repo_root, "app.py"), "a", encoding="utf-8") as f:
                        f.write("\ndef subtract(a, b):\n    return a - b\n")
                runstore.write_run_file(repo_root, run_id, "post_codex.md", post_body)
            elif role == "qa":
                if runstore.read_run_file(repo_root, run_id, "claude_qa.md") is None:
                    suffix = ""
                else:
                    n = 2
                    while runstore.read_run_file(repo_root, run_id, f"claude_qa_{n:03d}.md") is not None:
                        n += 1
                    suffix = f"_{n:03d}"
                runstore.write_run_file(repo_root, run_id, f"claude_qa{suffix}.md", "# QA\n問題なし\n")
            result = type("R", (), {"ok": True, "exit_code": 0})()
            return type("I", (), {"result": result, "parsed_json": None})()

        claude_adapter.invoke = fake_invoke

    def _run(self, repo, *, mode=None, dry_run=False):
        old_cwd = os.getcwd()
        os.chdir(repo)
        try:
            with open(os.path.join(repo, "req.md"), "w", encoding="utf-8") as f:
                f.write(LOW_RISK_PACKET)
            return cli.cmd_run(argparse.Namespace(
                request=None, file="req.md", clipboard=False, auto=True, stop_after_plan=False,
                no_codex=False, claude_only=False, claude=True, dry_run=dry_run, model=None, mode=mode,
            ))
        finally:
            os.chdir(old_cwd)

    def test_default_config_keeps_the_original_three_phase_pipeline(self):
        repo = make_preflight_repo(fast_path="off")
        self._install_fake()
        try:
            rc = self._run(repo)
            self.assertEqual(rc, 0)
            # Regression guard: without opting in, behaviour is unchanged.
            self.assertEqual(self.calls, ["planner", "implement", "qa"])
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    def test_low_risk_with_fast_path_enabled_skips_planner_and_qa(self):
        repo = make_preflight_repo(fast_path="auto")
        self._install_fake()
        try:
            rc = self._run(repo)
            run_id = runstore.get_current(repo)
            meta = runstore.load_metadata(repo, run_id)
            self.assertEqual(rc, 0)
            self.assertEqual(self.calls, ["implement"])
            self.assertEqual(meta["mode"], "fast")
            self.assertEqual(meta["steps"]["plan"]["status"], "skipped_fast_path")
            self.assertEqual(meta["steps"]["qa"]["status"], "skipped_fast_path")
            self.assertIsNone(runstore.read_run_file(repo, run_id, "claude_plan.md"))
            self.assertIsNone(runstore.read_run_file(repo, run_id, "claude_qa.md"))
            self.assertIsNotNone(runstore.read_run_file(repo, run_id, "final_report.md"))
            self.assertIsNotNone(runstore.read_run_file(repo, run_id, "chatgpt_review_packet.md"))
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    def test_medium_risk_uses_baseline_even_when_fast_path_enabled(self):
        repo = make_preflight_repo(fast_path="auto", with_rules=False)  # missing spec -> unknown -> MEDIUM
        self._install_fake()
        try:
            rc = self._run(repo)
            self.assertEqual(rc, 0)
            self.assertIn("planner", self.calls)
            self.assertIn("qa", self.calls)
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    def test_mode_fast_cannot_override_a_non_low_verdict(self):
        repo = make_preflight_repo(fast_path="off", with_rules=False)
        self._install_fake()
        try:
            with self.assertRaises(SystemExit):
                self._run(repo, mode="fast")
            self.assertEqual(self.calls, [], "no AI call may happen when the fast path is refused")
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    def test_fast_path_stops_on_test_failure_by_default(self):
        repo = make_preflight_repo(fast_path="auto", test_cmd="false")
        self._install_fake()
        try:
            rc = self._run(repo)
            self.assertEqual(rc, cli.FAILED_EXIT_CODE)
            self.assertEqual(self.calls, ["implement"], "default policy must not silently escalate to QA")
            run_id = runstore.get_current(repo)
            self.assertIn("FAILED", runstore.read_run_file(repo, run_id, "chatgpt_review_packet.md"))
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    def test_fast_path_can_fall_back_to_qa_on_test_failure_when_configured(self):
        repo = make_preflight_repo(fast_path="auto", test_cmd="false")
        import json as _json
        with open(os.path.join(repo, ".agent-flow.json"), encoding="utf-8") as f:
            cfg = _json.load(f)
        cfg["workflow"]["fast_path_on_test_failure"] = "fallback_to_qa"
        cfg["workflow"]["max_auto_fix_rounds"] = 1
        with open(os.path.join(repo, ".agent-flow.json"), "w", encoding="utf-8") as f:
            _json.dump(cfg, f)
        self._install_fake()
        try:
            rc = self._run(repo)
            self.assertIn("qa", self.calls)
            meta = runstore.load_metadata(repo, runstore.get_current(repo))
            self.assertTrue(meta["fast_path_fallback"])
            self.assertEqual(rc, cli.FAILED_EXIT_CODE)  # still failing after the allowed round
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    def test_fast_path_falls_back_when_implementer_raises_a_spec_question(self):
        repo = make_preflight_repo(fast_path="auto")
        self._install_fake(post_body="実行者: CLAUDE\n\n## 仕様確認が必要\nどちらの挙動が正ですか？\n")
        try:
            rc = self._run(repo)
            self.assertEqual(rc, 0)
            self.assertIn("planner", self.calls, "a spec question must hand the run back to the planner")
            meta = runstore.load_metadata(repo, runstore.get_current(repo))
            self.assertTrue(meta["fast_path_fallback"])
            self.assertEqual(meta["fast_path_fallback_reason"], "spec_question_raised_by_implementer")
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    def test_fast_path_falls_back_when_no_change_is_produced(self):
        repo = make_preflight_repo(fast_path="auto")
        self._install_fake(implement_body=lambda repo_root: None)
        try:
            rc = self._run(repo)
            self.assertEqual(rc, 0)
            meta = runstore.load_metadata(repo, runstore.get_current(repo))
            self.assertTrue(meta["fast_path_fallback"])
            self.assertEqual(meta["fast_path_fallback_reason"], "no_change_produced")
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    def test_fast_path_halts_on_external_change_without_falling_back(self):
        repo = make_preflight_repo(fast_path="auto")
        self._install_fake()
        old_cwd = os.getcwd()
        os.chdir(repo)
        try:
            with open(os.path.join(repo, "req.md"), "w", encoding="utf-8") as f:
                f.write(LOW_RISK_PACKET)
            self.assertEqual(cli.cmd_new(argparse.Namespace(request=None, file="req.md", clipboard=False)), 0)
            run_id = runstore.get_current(repo)
            # An unrelated process edits the tree between `new` and `implement`.
            with open(os.path.join(repo, "app.py"), "a", encoding="utf-8") as f:
                f.write("# edited by an unrelated process\n")
            config = config_mod.load_config(repo)
            rc = cli._run_fast_path(repo, run_id, argparse.Namespace(
                dry_run=False, model=None, no_codex=False), config, "manual")
        finally:
            os.chdir(old_cwd)
        self.assertEqual(rc, cli.EXTERNAL_CHANGE_EXIT_CODE)
        self.assertNotIn("planner", self.calls, "external change must stop, not fall back into more AI calls")
        shutil.rmtree(repo, ignore_errors=True)

    def test_fast_implement_prompt_carries_every_do_not_change_item_verbatim(self):
        prompt = templates.render_claude_fast_implement_prompt(
            run_id="r1", request_text="x",
            packet_fields={"requirements": ["subtract(a, b)を追加"], "do_not_change": ["add()の既存挙動", "既存のテスト"]},
            repo_root=tempfile.gettempdir(), run_dir_rel="docs/agent_runs/r1",
            test_command="pytest -q",
        )
        self.assertIn("add()の既存挙動", prompt)
        self.assertIn("既存のテスト", prompt)
        self.assertIn("pytest -q", prompt)
        self.assertIn("仕様確認が必要", prompt)
        self.assertIn("計画フェーズ", prompt)

    def test_fast_path_dry_run_invokes_no_adapter(self):
        repo = make_preflight_repo(fast_path="auto")
        original = claude_adapter.invoke

        def boom(*args, **kwargs):
            raise AssertionError("dry-run must not invoke the adapter")

        claude_adapter.invoke = boom
        try:
            rc = self._run(repo, dry_run=True)
            self.assertEqual(rc, 0)
        finally:
            claude_adapter.invoke = original
            shutil.rmtree(repo, ignore_errors=True)


class MetricsCollectionTests(unittest.TestCase):
    """metrics: 実測値のみを扱い、欠測をunknownとして保つ"""

    def setUp(self):
        self.repo = make_fixture_repo()
        self.run_id = runstore.create_run(self.repo, "metrics確認")

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def _write_meta(self, **fields):
        meta = runstore.load_metadata(self.repo, self.run_id)
        meta.update(fields)
        runstore.save_metadata(self.repo, self.run_id, meta)

    def test_full_metadata_populates_every_field(self):
        self._write_meta(
            executor="CLAUDE", final_status="OK",
            tests_after_qa_counts={"total": 2, "passed": 2, "failed": 0, "failed_bool": False, "exit_code": 0},
            metrics={
                "start_time": "2026-09-11T02:06:58+0900", "end_time": "2026-09-11T02:08:54+0900",
                "ai_invocation_count": 3, "test_invocation_count": 2, "human_required_count": 0,
                "changed_file_count": 3,
                "token_usage_by_call": [
                    {"role": "planner", "cost_usd": 0.1, "input_tokens": 8, "output_tokens": 100,
                     "cache_read_input_tokens": 10, "cache_creation_input_tokens": 5},
                    {"role": "implement", "cost_usd": 0.2, "input_tokens": 10, "output_tokens": 200,
                     "cache_read_input_tokens": 20, "cache_creation_input_tokens": 6},
                ],
            },
        )
        row = metrics_mod.collect_run(self.repo, self.run_id)
        self.assertEqual(row.get("input_tokens"), 18)
        self.assertEqual(row.get("uncached_equivalent_input_tokens"), 18 + 11 + 30)
        self.assertAlmostEqual(row.get("total_cost_usd"), 0.3)
        self.assertEqual(row.get("elapsed_seconds"), 116.0)
        self.assertEqual(row.get("ai_invocation_planner"), 1)
        self.assertEqual(row.get("task_result"), "OK")
        self.assertEqual(row.get("token_source"), "metadata")

    def test_tokens_are_recovered_from_invoke_logs_when_metadata_lacks_them(self):
        payload = {"total_cost_usd": 0.25, "usage": {"input_tokens": 8, "output_tokens": 1928,
                                                      "cache_read_input_tokens": 100, "cache_creation_input_tokens": 50}}
        import json as _json
        log = ("$ claude -p\ncwd: /x\nexit_code: 0\n\n--- stdout ---\n"
               + _json.dumps(payload) + "\n--- stderr ---\n\n")
        runstore.write_run_file(self.repo, self.run_id, "claude_implement_invoke.log", log)
        self._write_meta(metrics={"token_usage": "unknown", "start_time": "2026-09-11T02:00:00+0900"})
        row = metrics_mod.collect_run(self.repo, self.run_id)
        self.assertEqual(row.get("token_source"), "invoke_log")
        self.assertEqual(row.get("output_tokens"), 1928)
        self.assertEqual(row.get("ai_invocation_implement"), 1)

    def test_missing_end_time_is_unknown_not_zero(self):
        self._write_meta(metrics={"start_time": "2026-09-11T02:00:00+0900"})
        row = metrics_mod.collect_run(self.repo, self.run_id)
        self.assertEqual(row.get("elapsed_seconds"), metrics_mod.UNKNOWN)

    def test_provider_breakdown_separates_claude_and_codex_and_reports_no_codex_cost(self):
        self._write_meta(metrics={"token_usage_by_call": [
            {"role": "implement", "cost_usd": 0.2, "input_tokens": 10, "output_tokens": 20,
             "cache_read_input_tokens": 1, "cache_creation_input_tokens": 2},
            {"role": "qa", "cost_usd": 0.1, "input_tokens": 5, "output_tokens": 8,
             "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
            {"role": "codex", "input_tokens": 16288, "output_tokens": 5,
             "cache_read_input_tokens": 7680, "cache_creation_input_tokens": 0},
        ]})
        row = metrics_mod.collect_run(self.repo, self.run_id)
        self.assertEqual(row.get("claude_calls"), 2)
        self.assertEqual(row.get("claude_input_tokens"), 15)
        self.assertAlmostEqual(row.get("claude_cost_usd"), 0.3)
        self.assertEqual(row.get("codex_calls"), 1)
        self.assertEqual(row.get("codex_input_tokens"), 16288)
        self.assertEqual(row.get("codex_output_tokens"), 5)
        # codex-cli's --json usage event carries no cost figure -- a call
        # that never reported cost_usd must stay unknown, not become 0.
        self.assertEqual(row.get("codex_cost_usd"), metrics_mod.UNKNOWN)
        # No local-preprocessor call was recorded in this run, but other
        # providers *were* measured -- local_calls is a real "0 calls
        # happened", not "nothing could be measured".
        self.assertEqual(row.get("local_calls"), 0)

    def test_provider_calls_are_zero_but_token_fields_stay_unknown_when_nothing_was_measured(self):
        row = metrics_mod.collect_run(self.repo, self.run_id)
        self.assertEqual(row.get("claude_calls"), 0)
        self.assertEqual(row.get("codex_calls"), 0)
        self.assertEqual(row.get("codex_input_tokens"), metrics_mod.UNKNOWN)

    def test_codex_jsonl_usage_is_recovered_from_invoke_log(self):
        real_jsonl = (
            '{"type":"thread.started","thread_id":"x"}\n'
            '{"type":"turn.started"}\n'
            '{"type":"turn.completed","usage":{"input_tokens":16288,"cached_input_tokens":7680,'
            '"cache_write_input_tokens":0,"output_tokens":5,"reasoning_output_tokens":0}}\n'
        )
        log = "$ codex exec --json\ncwd: /x\nexit_code: 0\n\n--- stdout ---\n" + real_jsonl + "--- stderr ---\n\n"
        runstore.write_run_file(self.repo, self.run_id, "codex_output.log", log)
        self._write_meta(metrics={"start_time": "2026-09-11T02:00:00+0900"})
        row = metrics_mod.collect_run(self.repo, self.run_id)
        self.assertEqual(row.get("token_source"), "invoke_log")
        self.assertEqual(row.get("codex_input_tokens"), 16288)
        self.assertEqual(row.get("codex_output_tokens"), 5)
        self.assertEqual(row.get("codex_cache_read_input_tokens"), 7680)

    def test_partial_token_reporting_is_unknown_with_a_note(self):
        self._write_meta(metrics={"token_usage_by_call": [
            {"role": "planner", "input_tokens": 5},
            {"role": "implement"},  # this call reported nothing
        ]})
        row = metrics_mod.collect_run(self.repo, self.run_id)
        self.assertEqual(row.get("input_tokens"), metrics_mod.UNKNOWN)
        self.assertIn("partial: 1/2", row.get("notes"))

    def test_diff_rows_propagates_unknown(self):
        self._write_meta(metrics={"ai_invocation_count": 3})
        a = metrics_mod.collect_run(self.repo, self.run_id)
        other = runstore.create_run(self.repo, "比較先")
        b = metrics_mod.collect_run(self.repo, other)
        diff = metrics_mod.diff_rows(a, b)
        self.assertEqual(diff["input_tokens"]["delta"], metrics_mod.UNKNOWN)
        self.assertEqual(diff["input_tokens"]["ratio"], metrics_mod.UNKNOWN)

    def test_unparseable_log_yields_no_record_rather_than_zero(self):
        runstore.write_run_file(self.repo, self.run_id, "claude_qa_invoke.log", "garbage, no stdout section")
        self._write_meta(metrics={"token_usage": "unknown"})
        row = metrics_mod.collect_run(self.repo, self.run_id)
        self.assertEqual(row.get("input_tokens"), metrics_mod.UNKNOWN)
        self.assertEqual(row.get("token_source"), "unavailable")

    def test_models_used_is_read_back_from_metadata_records(self):
        self._write_meta(metrics={"token_usage_by_call": [
            {"role": "planner", "models": ["claude-sonnet-5"]},
            {"role": "implement", "models": ["claude-haiku-4-5-20251001", "claude-sonnet-5"]},
        ]})
        row = metrics_mod.collect_run(self.repo, self.run_id)
        self.assertIn("claude-sonnet-5", row.get("models_used"))
        self.assertIn("claude-haiku-4-5-20251001", row.get("models_used"))

    def test_models_used_falls_back_to_logs_when_metadata_predates_the_field(self):
        """Regression: the first real A/B run reported models_used=unknown
        because metadata carried token figures (so no log scan happened) but
        no model names. Metadata without models must still consult the logs."""
        payload = {
            "total_cost_usd": 0.1,
            "usage": {"input_tokens": 5, "output_tokens": 10,
                      "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
            "modelUsage": {"claude-sonnet-5": {"inputTokens": 5}},
        }
        log = ("$ claude -p\ncwd: /x\nexit_code: 0\n\n--- stdout ---\n"
               + json.dumps(payload) + "\n\n--- stderr ---\n\n")
        runstore.write_run_file(self.repo, self.run_id, "claude_implement_invoke.log", log)
        # Metadata has usage but no "models" key -- the shape produced before
        # the fix.
        self._write_meta(metrics={"token_usage_by_call": [
            {"role": "implement", "cost_usd": 0.1, "input_tokens": 5, "output_tokens": 10,
             "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
        ]})
        row = metrics_mod.collect_run(self.repo, self.run_id)
        self.assertEqual(row.get("token_source"), "metadata")
        self.assertEqual(row.get("models_used"), "claude-sonnet-5")

    def test_render_table_never_emits_a_blank_measurement_cell(self):
        row = metrics_mod.collect_run(self.repo, self.run_id)
        table = metrics_mod.render_table([row], fmt="md")
        for line in table.splitlines():
            if line.startswith("| ") and "---" not in line:
                self.assertNotIn("|  |", line, "an empty cell hides whether a value was measured")


class ProviderAggregateMetricsTests(unittest.TestCase):
    """v0.10 cross-run provider distribution metrics, added after the
    2026-09-13 Night Ops run where Claude quota exhaustion wasn't
    distinguishable from any other failure in the run's own records."""

    def setUp(self):
        self.repo = make_fixture_repo()

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def _run_with(self, label, *, calls=None, failures=None):
        run_id = runstore.create_run(self.repo, label)
        meta = runstore.load_metadata(self.repo, run_id)
        metrics = {}
        if calls is not None:
            metrics["token_usage_by_call"] = calls
        if failures is not None:
            metrics["invocation_failures"] = failures
        meta["metrics"] = metrics
        runstore.save_metadata(self.repo, run_id, meta)
        return run_id

    def test_provider_usage_share_is_a_real_fraction_of_measured_calls(self):
        ids = [
            self._run_with("A", calls=[{"role": "implement"}, {"role": "codex"}]),
            self._run_with("B", calls=[{"role": "implement"}, {"role": "implement"}]),
        ]
        share = metrics_mod.aggregate_provider_metrics(self.repo, ids)["provider_usage_share"]
        self.assertAlmostEqual(share["claude"], 0.75)
        self.assertAlmostEqual(share["codex"], 0.25)
        self.assertEqual(share["local"], 0.0)

    def test_provider_usage_share_is_unknown_when_no_run_ever_measured_a_call(self):
        ids = [self._run_with("A")]
        share = metrics_mod.aggregate_provider_metrics(self.repo, ids)["provider_usage_share"]
        self.assertEqual(share["claude"], metrics_mod.UNKNOWN)

    def test_tasks_before_first_provider_exhaustion_counts_prior_runs_in_chronological_order(self):
        ids = [
            self._run_with("A"),
            self._run_with("B"),
            self._run_with("C", failures=[{"provider": "claude", "category": "PROVIDER_QUOTA_EXHAUSTED"}]),
            self._run_with("D"),
        ]
        result = metrics_mod.aggregate_provider_metrics(self.repo, ids)["tasks_before_first_provider_exhaustion"]
        self.assertEqual(result["claude"], 2)  # A and B ran before C hit it
        self.assertEqual(result["codex"], "not_observed")

    def test_tasks_before_first_provider_exhaustion_is_unknown_only_when_there_is_no_run_data(self):
        result = metrics_mod.aggregate_provider_metrics(self.repo, [])["tasks_before_first_provider_exhaustion"]
        self.assertEqual(result["claude"], metrics_mod.UNKNOWN)

    def test_unused_provider_capacity_at_stop_is_always_unknown_never_a_guessed_number(self):
        result = metrics_mod.aggregate_provider_metrics(self.repo, [self._run_with("A")])["unused_provider_capacity_at_stop"]
        self.assertEqual(result, {"claude": metrics_mod.UNKNOWN, "codex": metrics_mod.UNKNOWN, "local": metrics_mod.UNKNOWN})


class MetricsCorruptRunReportingTests(unittest.TestCase):
    """v0.9 adversarial testing (2026-09-13): `metrics --run X` used to
    report a run with a corrupted metadata.json the exact same way as a
    run that simply doesn't exist ("対象のrunがありません"), because
    metrics_mod.collect_runs() silently skips unreadable runs (correct
    for --all, which shouldn't abort a bulk scan over one bad run, but
    misleading for an explicitly named --run -- a human debugging "why
    is my run missing" needs to know it exists but is corrupted, not
    guess they mistyped the id)."""

    def setUp(self):
        self.repo = make_fixture_repo()
        self.run_id = runstore.create_run(self.repo, "corrupt metadata確認")

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def _cmd_metrics(self, **overrides):
        defaults = dict(run=None, all=False, compare=None, format="md", no_log_scan=False)
        defaults.update(overrides)
        import contextlib

        old_cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli.cmd_metrics(argparse.Namespace(**defaults))
            return rc, buf.getvalue()
        finally:
            os.chdir(old_cwd)

    def test_corrupt_metadata_is_distinguished_from_a_missing_run(self):
        with open(runstore.metadata_path(self.repo, self.run_id), "w", encoding="utf-8") as f:
            f.write("{ not valid json")
        rc, out = self._cmd_metrics(run=[self.run_id])
        self.assertEqual(rc, 1)
        self.assertIn("読み込めませんでした", out)
        self.assertIn(self.run_id, out)

    def test_a_truly_nonexistent_run_still_gets_a_clear_message(self):
        rc, out = self._cmd_metrics(run=["no-such-run-at-all"])
        self.assertEqual(rc, 1)
        self.assertIn("存在しません", out)

    def test_all_runs_scan_still_silently_skips_one_bad_run_among_good_ones(self):
        good_run = runstore.create_run(self.repo, "正常なrun")
        with open(runstore.metadata_path(self.repo, self.run_id), "w", encoding="utf-8") as f:
            f.write("{ not valid json")
        rc, out = self._cmd_metrics(all=True)
        self.assertEqual(rc, 0)
        self.assertIn(good_run, out)


class AbHarnessTests(unittest.TestCase):
    """A/B比較ハーネス（実AI・実worktree実行なし）"""

    def setUp(self):
        from agent_flow import ab_compare
        self.ab = ab_compare

    def test_arm_configs_differ_in_exactly_one_key(self):
        base = {"commands": {"test": "pytest"}, "workflow": {"max_auto_fix_rounds": 3}}
        a = self.ab.build_arm_config(base, self.ab.ARM_A)
        b = self.ab.build_arm_config(base, self.ab.ARM_B)
        self.assertEqual(self.ab.config_key_diff(a, b), ["workflow.fast_path"])
        self.assertEqual(a["workflow"]["fast_path"], "off")
        self.assertEqual(b["workflow"]["fast_path"], "auto")
        # The rest of the configuration must survive untouched.
        self.assertEqual(a["commands"], base["commands"])
        self.assertEqual(b["workflow"]["max_auto_fix_rounds"], 3)

    def test_alternate_order_counterbalances_position(self):
        self.assertEqual(self.ab.plan_order(2, "alternate"), ["A", "B", "B", "A"])
        self.assertEqual(self.ab.plan_order(1, "alternate"), ["A", "B"])
        self.assertEqual(self.ab.plan_order(2, "fixed"), ["A", "B", "A", "B"])

    def test_cache_confound_labels_absence_as_unknown_not_zero(self):
        self.assertEqual(self.ab.classify_cache_confound({}, 330), "unknown")
        self.assertEqual(self.ab.classify_cache_confound({"input_tokens": 5}, 330), "unknown")
        self.assertEqual(self.ab.classify_cache_confound({"cache_read_input_tokens": 12000}, 330), "possible")
        self.assertEqual(self.ab.classify_cache_confound({"cache_read_input_tokens": 0}, 330), "mitigated_by_cooldown")
        self.assertEqual(self.ab.classify_cache_confound({"cache_read_input_tokens": 0}, 10), "possible")

    def test_dirty_baseline_repo_is_refused(self):
        repo = make_fixture_repo()
        try:
            self.assertEqual(self.ab.preconditions(repo), [])
            with open(os.path.join(repo, "README.md"), "a", encoding="utf-8") as f:
                f.write("uncommitted\n")
            problems = self.ab.preconditions(repo)
            self.assertTrue(problems)
            self.assertIn("未コミット", problems[0])
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    def test_remove_worktree_refuses_paths_outside_its_own_temp_dir(self):
        repo = make_fixture_repo()
        try:
            note = self.ab.remove_worktree(repo, "/home/someone/important-project")
            self.assertIn("skipped", note)
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    def test_source_uses_only_safe_git_subcommands(self):
        """Inspects the actual argv lists, not prose -- the module docstring
        legitimately mentions --force while explaining that it is never used."""
        import ast
        import re as _re
        with open(self.ab.__file__, encoding="utf-8") as f:
            src = f.read()
        allowed = {"rev-parse", "worktree", "status", "log", "--version"}
        for match in _re.findall(r'\["git",\s*"([a-z-]+)"', src):
            self.assertIn(match, allowed, f"unexpected git subcommand in ab_compare.py: {match}")
        for match in _re.findall(r'"worktree",\s*"([a-z]+)"', src):
            self.assertIn(match, {"add", "list", "remove"})

        # Every string literal that appears inside a subprocess argv list must
        # be free of --force, regardless of what the comments say.
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.List):
                literals = [e.value for e in node.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]
                if literals and literals[0] == "git":
                    self.assertNotIn("--force", literals, "worktree removal must never be forced")

    def test_dry_run_prepares_everything_without_invoking_any_ai(self):
        repo = make_preflight_repo(fast_path="off")
        out = tempfile.mkdtemp(prefix="ab-out-")
        request = os.path.join(out, "req.md")
        with open(request, "w", encoding="utf-8") as f:
            f.write(LOW_RISK_PACKET)
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "config"], cwd=repo, check=True)

        original = claude_adapter.invoke

        def boom(*args, **kwargs):
            raise AssertionError("dry-run must not invoke Claude")

        claude_adapter.invoke = boom
        printed: list = []
        try:
            session = self.ab.run_experiment(
                baseline_repo=repo, request_file=request, out_dir=out,
                repeats=1, cooldown_seconds=0, dry_run=True, printer=printed.append,
            )
            self.assertTrue(os.path.isdir(session))
            with open(os.path.join(session, "env.json"), encoding="utf-8") as f:
                env = json.load(f)
            self.assertEqual(env["config_diff"], ["workflow.fast_path"])
            self.assertEqual(len(env["request_sha256"]), 64)
            comparison = open(os.path.join(session, "comparison.md"), encoding="utf-8").read()
            self.assertIn("prompt cache", comparison)
            self.assertIn("補正していない", comparison)
        finally:
            claude_adapter.invoke = original
            shutil.rmtree(out, ignore_errors=True)
            shutil.rmtree(repo, ignore_errors=True)


HIGH_RISK_PACKET = LOW_RISK_PACKET.replace("unittestを追加", "認証tokenの検証を追加")


class EscalationTests(unittest.TestCase):
    """Model Escalation v0.3: Sonnetデフォルト、HIGH risk専用のescalation candidate
    判定、Escalation Packet、cost guard、HUMAN_REQUIREDとの非混同。実Claude/Opus
    は一切呼び出さない。"""

    def setUp(self):
        self.original_invoke = claude_adapter.invoke
        self.calls: list = []

    def tearDown(self):
        claude_adapter.invoke = self.original_invoke

    # -- 1: Sonnetがデフォルトモデルとして選ばれる ---------------------------

    def test_cmd_plan_resolves_unspecified_model_to_sonnet(self):
        repo = make_fixture_repo()
        run_id = runstore.create_run(repo, "モデル解決確認")
        runstore.update_metadata(repo, run_id, request_normalized_text="テスト要求")
        captured = {}

        def fake_invoke(*, role, prompt, repo_root, log_path, model=None, timeout=None, profile="manual", config=None):
            captured["model"] = model
            runstore.write_run_file(repo_root, run_id, "claude_plan.md", "## 推奨executor\nCLAUDE\n")
            result = type("R", (), {"ok": True, "exit_code": 0})()
            return type("I", (), {"result": result, "parsed_json": None})()

        claude_adapter.invoke = fake_invoke
        old_cwd = os.getcwd()
        os.chdir(repo)
        try:
            cli.cmd_plan(argparse.Namespace(run=run_id, dry_run=False, model=None))
        finally:
            os.chdir(old_cwd)
            shutil.rmtree(repo, ignore_errors=True)
        self.assertEqual(captured.get("model"), "sonnet")

    # -- 2: CLIの--modelは常にconfigより優先される ---------------------------

    def test_cmd_plan_cli_model_override_wins_over_config(self):
        repo = make_fixture_repo()
        with open(os.path.join(repo, config_mod.CONFIG_FILENAME), "w", encoding="utf-8") as f:
            json.dump({"models": {"default": "opus"}}, f)
        run_id = runstore.create_run(repo, "モデル上書き確認")
        runstore.update_metadata(repo, run_id, request_normalized_text="テスト要求")
        captured = {}

        def fake_invoke(*, role, prompt, repo_root, log_path, model=None, timeout=None, profile="manual", config=None):
            captured["model"] = model
            runstore.write_run_file(repo_root, run_id, "claude_plan.md", "## 推奨executor\nCLAUDE\n")
            result = type("R", (), {"ok": True, "exit_code": 0})()
            return type("I", (), {"result": result, "parsed_json": None})()

        claude_adapter.invoke = fake_invoke
        old_cwd = os.getcwd()
        os.chdir(repo)
        try:
            cli.cmd_plan(argparse.Namespace(run=run_id, dry_run=False, model="fable"))
        finally:
            os.chdir(old_cwd)
            shutil.rmtree(repo, ignore_errors=True)
        self.assertEqual(captured.get("model"), "fable")

    # -- 6/7: HUMAN_REQUIRED / EXTERNAL_CHANGE_DETECTEDは絶対にescalation対象外 --

    def test_human_required_is_never_an_escalation_candidate(self):
        meta = {"executor": "HUMAN_REQUIRED", "halted_human_required": True}
        self.assertEqual(escalation.is_excluded(meta), "HUMAN_REQUIRED")
        decision = escalation.evaluate(
            meta, config_mod.DEFAULT_CONFIG, sonnet_attempts=99,
            test_counts={"failed_bool": True, "failed": 5},
        )
        self.assertFalse(decision.candidate)
        self.assertEqual(decision.excluded_by, "HUMAN_REQUIRED")

    def test_external_change_detected_is_never_an_escalation_candidate(self):
        meta = {"external_change_detected": True}
        self.assertEqual(escalation.is_excluded(meta), "EXTERNAL_CHANGE_DETECTED")
        decision = escalation.evaluate(
            meta, config_mod.DEFAULT_CONFIG, sonnet_attempts=99,
            test_counts={"failed_bool": True, "failed": 5},
        )
        self.assertFalse(decision.candidate)

    def test_reverted_changes_is_never_an_escalation_candidate(self):
        meta = {"reverted_changes_detected": True}
        self.assertEqual(escalation.is_excluded(meta), "REVERTED_CHANGES_DETECTED")

    # -- 3/4: テストPASS時は非escalation、閾値未到達も非escalation -------------

    def test_evaluate_does_not_flag_passing_tests(self):
        decision = escalation.evaluate(
            {}, config_mod.DEFAULT_CONFIG, sonnet_attempts=5,
            test_counts={"failed_bool": False, "failed": 0},
        )
        self.assertFalse(decision.candidate)

    def test_evaluate_stays_below_threshold_on_first_failure(self):
        decision = escalation.evaluate(
            {}, {"workflow": {"max_sonnet_fix_rounds": 2}}, sonnet_attempts=1,
            test_counts={"failed_bool": True, "failed": 1},
        )
        self.assertFalse(decision.candidate)

    def test_evaluate_becomes_candidate_once_rounds_exhausted(self):
        decision = escalation.evaluate(
            {}, {"workflow": {"max_sonnet_fix_rounds": 2}}, sonnet_attempts=2,
            test_counts={"failed_bool": True, "failed": 1},
        )
        self.assertTrue(decision.candidate)
        self.assertEqual(decision.condition_id, escalation.CONDITION_ROUNDS_EXHAUSTED)

    def test_sonnet_self_report_can_trigger_escalation_before_round_exhaustion(self):
        text = (
            "# Claude QA Report\n\n## モデルエスカレーション推奨\n"
            "condition: C4_high_complexity_reasoning_needed\n"
            "reason: 状態遷移の設計判断ではなく実装上の複雑さで、より強い推論が必要\n\n"
        )
        decision = escalation.evaluate(
            {}, {"workflow": {"max_sonnet_fix_rounds": 5}}, sonnet_attempts=1,
            test_counts={"failed_bool": True, "failed": 1}, sonnet_report_text=text,
        )
        self.assertTrue(decision.candidate)
        self.assertEqual(decision.condition_id, escalation.CONDITION_COMPLEXITY)

    # -- 5/8/9/10: HIGH risk + 自動修正2回失敗 -> ESCALATION_READY + Packet -----

    def _high_risk_repo(self):
        repo = make_preflight_repo(fast_path="off", test_cmd="false")
        with open(os.path.join(repo, ".agent-flow.json"), encoding="utf-8") as f:
            cfg = json.load(f)
        cfg["workflow"]["max_sonnet_fix_rounds"] = 2
        cfg["workflow"]["max_auto_fix_rounds"] = 5  # must not fire before escalation does
        with open(os.path.join(repo, ".agent-flow.json"), "w", encoding="utf-8") as f:
            json.dump(cfg, f)
        return repo

    def _fake_invoke_never_fixes(self):
        def fake_invoke(*, role, prompt, repo_root, log_path, model=None, timeout=None, profile="manual", config=None):
            self.calls.append(role)
            run_id = runstore.get_current(repo_root)
            if role == "qa":
                if runstore.read_run_file(repo_root, run_id, "claude_qa.md") is None:
                    suffix = ""
                else:
                    n = 2
                    while runstore.read_run_file(repo_root, run_id, f"claude_qa_{n:03d}.md") is not None:
                        n += 1
                    suffix = f"_{n:03d}"
                runstore.write_run_file(
                    repo_root, run_id, f"claude_qa{suffix}.md",
                    "# Claude QA Report\n\n原因を調査したが、この修正では解決できなかった。\n",
                )
            result = type("R", (), {"ok": True, "exit_code": 0})()
            return type("I", (), {"result": result, "parsed_json": None})()
        return fake_invoke

    def test_high_risk_persistent_failure_becomes_escalation_ready(self):
        repo = self._high_risk_repo()
        claude_adapter.invoke = self._fake_invoke_never_fixes()
        old_cwd = os.getcwd()
        os.chdir(repo)
        try:
            with open(os.path.join(repo, "req.md"), "w", encoding="utf-8") as f:
                f.write(HIGH_RISK_PACKET)
            self.assertEqual(cli.cmd_new(argparse.Namespace(request=None, file="req.md", clipboard=False)), 0)
            run_id = runstore.get_current(repo)
            meta = runstore.load_metadata(repo, run_id)
            self.assertEqual(meta["preflight_risk"], preflight.RISK_HIGH)
            runstore.update_metadata(repo, run_id, executor="CLAUDE")

            # A very distinctive marker that would only appear in the
            # Escalation Packet if a full raw log were embedded verbatim.
            with open(runstore.run_path(repo, run_id, "tests.log"), "w", encoding="utf-8") as f:
                f.write("RAW_LOG_MARKER_MUST_NOT_LEAK " * 50 + "\n")

            config = config_mod.load_config(repo)
            rc = cli.cmd_implement(argparse.Namespace(
                run=run_id, dry_run=False, model=None, no_codex=False, claude_only=False,
            ))
            self.assertEqual(rc, 0)

            rc = cli._auto_fix_loop(repo, run_id, argparse.Namespace(dry_run=False, model=None), config, None)
        finally:
            os.chdir(old_cwd)

        try:
            self.assertEqual(rc, cli.ESCALATION_EXIT_CODE)
            meta = runstore.load_metadata(repo, run_id)
            esc = meta.get("escalation")
            self.assertTrue(esc["candidate"])
            self.assertEqual(esc["sonnet_attempts"], 2)
            self.assertEqual(esc["from_model"], "sonnet")
            self.assertEqual(esc["to_model"], "opus")
            self.assertFalse(esc["executed"])
            # HUMAN_REQUIRED and ESCALATION_READY must never be conflated.
            self.assertFalse(meta.get("halted_human_required"))
            self.assertNotEqual(meta.get("executor"), "HUMAN_REQUIRED")

            packet_text = runstore.read_run_file(repo, run_id, "escalation_packet.md")
            self.assertIsNotNone(packet_text)
            self.assertIn("--- AGENT-FLOW ESCALATION PACKET ---", packet_text)
            for label in (
                "run:", "request:", "current_executor:", "target_executor:", "escalation_reason:",
                "original_goal:", "confirmed_requirements:", "do_not_change:", "attempts:",
                "changed_files:", "relevant_files:", "relevant_functions:", "current_diff_summary:",
                "failing_tests:", "tests_still_passing:", "sonnet_findings:", "canonical_rules:",
                "known_non_causes:", "constraints:", "task_for_opus:",
            ):
                self.assertIn(label, packet_text, f"escalation_packet.md missing field: {label}")
            self.assertIn("認証token", packet_text)  # original_goal/requirements carried through
            self.assertIn("do_not_changeに記載", packet_text)
            # No full raw-log dump: only a short reference to the run dir.
            self.assertNotIn("RAW_LOG_MARKER_MUST_NOT_LEAK", packet_text)
            self.assertLess(len(packet_text), 4000)

            review = runstore.read_run_file(repo, run_id, "chatgpt_review_packet.md")
            self.assertIn("status: ESCALATION_READY", review)
            self.assertIn("Sonnet → Opus", review)
            self.assertNotIn("RAW_LOG_MARKER_MUST_NOT_LEAK", review)

            self.assertEqual(self.calls.count("qa"), 2)
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    # -- 11: max_opus_calls_per_run のcost guard強制（cmd_escalate、実Opus呼び出しなし）--

    def _repo_with_ready_escalation(self, *, opus_calls_already: int, max_opus_calls: int):
        repo = make_fixture_repo()
        run_id = runstore.create_run(repo, "escalate承認確認")
        runstore.update_metadata(repo, run_id, escalation=escalation.build_escalation_state(
            candidate=True, from_model="sonnet", to_model="opus",
            reason="2回のSonnet修正後もテスト失敗", sonnet_attempts=2,
        ))
        runstore.write_run_file(
            repo, run_id, "escalation_packet.md",
            "--- AGENT-FLOW ESCALATION PACKET ---\nrun: x\n--- END AGENT-FLOW ESCALATION PACKET ---\n",
        )
        runstore.write_run_file(
            repo, run_id, "model_transition_packet.md",
            "--- AGENT-FLOW MODEL TRANSITION ---\nrun: x\n--- END AGENT-FLOW MODEL TRANSITION ---\n",
        )
        meta = runstore.load_metadata(repo, run_id)
        meta["metrics"] = {"token_usage_by_call": [
            {"role": "escalate", "models": ["claude-opus-5"], "cost_usd": 1.0,
             "input_tokens": 10, "output_tokens": 10,
             "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
            for _ in range(opus_calls_already)
        ]}
        runstore.save_metadata(repo, run_id, meta)
        with open(os.path.join(repo, config_mod.CONFIG_FILENAME), "w", encoding="utf-8") as f:
            json.dump({"budget": {"max_opus_calls_per_run": max_opus_calls}}, f)
        return repo, run_id

    def test_escalate_command_rejects_when_opus_call_budget_exhausted(self):
        repo, run_id = self._repo_with_ready_escalation(opus_calls_already=1, max_opus_calls=1)

        def boom(*args, **kwargs):
            raise AssertionError("cost guardで拒否されるはずが、Claude/Opusが呼ばれた")
        claude_adapter.invoke = boom
        old_cwd = os.getcwd()
        os.chdir(repo)
        try:
            rc = cli.cmd_escalate(argparse.Namespace(run_id=run_id, model=None))
        finally:
            os.chdir(old_cwd)
            shutil.rmtree(repo, ignore_errors=True)
        self.assertEqual(rc, 1)

    def test_escalate_command_approves_without_calling_real_opus_when_budget_allows(self):
        repo, run_id = self._repo_with_ready_escalation(opus_calls_already=0, max_opus_calls=1)

        def boom(*args, **kwargs):
            raise AssertionError("v0.3のこのターンでは実Opus呼び出しがあってはならない")
        claude_adapter.invoke = boom
        old_cwd = os.getcwd()
        os.chdir(repo)
        try:
            rc = cli.cmd_escalate(argparse.Namespace(run_id=run_id, model=None))
        finally:
            os.chdir(old_cwd)
        try:
            self.assertEqual(rc, 0)
            meta = runstore.load_metadata(repo, run_id)
            self.assertTrue(meta["escalation"]["approved"])
            self.assertFalse(meta["escalation"]["executed"])
            self.assertEqual(meta["escalation"]["to_model"], "opus")
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    def test_escalate_command_refuses_a_non_candidate_run(self):
        repo = make_fixture_repo()
        run_id = runstore.create_run(repo, "非candidate確認")
        old_cwd = os.getcwd()
        os.chdir(repo)
        try:
            with self.assertRaises(SystemExit):
                cli.cmd_escalate(argparse.Namespace(run_id=run_id, model=None))
        finally:
            os.chdir(old_cwd)
            shutil.rmtree(repo, ignore_errors=True)

    # -- 12: モデル別metrics集計 ------------------------------------------

    def test_metrics_breaks_down_tokens_and_calls_by_model(self):
        repo = make_fixture_repo()
        run_id = runstore.create_run(repo, "per-model確認")
        meta = runstore.load_metadata(repo, run_id)
        meta["metrics"] = {"token_usage_by_call": [
            {"role": "planner", "models": ["claude-sonnet-5"], "cost_usd": 0.1,
             "input_tokens": 100, "output_tokens": 50, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
            {"role": "qa", "models": ["claude-sonnet-5"], "cost_usd": 0.2,
             "input_tokens": 200, "output_tokens": 80, "cache_read_input_tokens": 10, "cache_creation_input_tokens": 0},
            {"role": "escalate", "models": ["claude-opus-5"], "cost_usd": 1.5,
             "input_tokens": 300, "output_tokens": 120, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
        ]}
        runstore.save_metadata(repo, run_id, meta)
        try:
            row = metrics_mod.collect_run(repo, run_id)
            self.assertEqual(row.get("sonnet_calls"), 2)
            self.assertEqual(row.get("opus_calls"), 1)
            self.assertEqual(row.get("sonnet_input_tokens"), 300)
            self.assertEqual(row.get("sonnet_cost_usd"), 0.1 + 0.2)
            self.assertEqual(row.get("opus_input_tokens"), 300)
            self.assertEqual(row.get("opus_cost_usd"), 1.5)
            self.assertEqual(row.get("total_cost"), row.get("total_cost_usd"))
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    def test_metrics_model_calls_are_zero_not_unknown_when_none_of_that_model_ran(self):
        repo = make_fixture_repo()
        run_id = runstore.create_run(repo, "opusゼロ確認")
        meta = runstore.load_metadata(repo, run_id)
        meta["metrics"] = {"token_usage_by_call": [
            {"role": "planner", "models": ["claude-sonnet-5"], "cost_usd": 0.1,
             "input_tokens": 100, "output_tokens": 50, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
        ]}
        runstore.save_metadata(repo, run_id, meta)
        try:
            row = metrics_mod.collect_run(repo, run_id)
            self.assertEqual(row.get("opus_calls"), 0)
            self.assertEqual(row.get("opus_cost_usd"), 0)
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    # -- 13: ESCALATION_READY用ChatGPT Review Packet -----------------------

    def test_escalation_review_packet_matches_expected_shape(self):
        text = packet.render_escalation_review_packet(
            run_id="r1", request_title="通信更新機能の追加", sonnet_attempts=2,
            tests_passed=79, tests_failed=2, cost_so_far=0.42,
            reason="同じ通信更新テストが2回の修正後も失敗。",
            failing_tests=["tests/qa.test.mjs 通信更新"],
        )
        self.assertIn("--- CHATGPT REVIEW PACKET ---", text)
        self.assertIn("status: ESCALATION_READY", text)
        self.assertIn("run: r1", text)
        self.assertIn("- attempts: 2", text)
        self.assertIn("- tests: 79 passed / 2 failed", text)
        self.assertIn("- cost: $0.42", text)
        self.assertIn("同じ通信更新テストが2回の修正後も失敗。", text)
        self.assertIn("proposed:\nSonnet → Opus", text)
        self.assertIn("human_action:", text)
        self.assertIn("--- END CHATGPT REVIEW PACKET ---", text)

    # -- 18: escalation.pyに破壊的git操作や生AI呼び出しが実装されていないこと --

    def test_escalation_module_touches_neither_git_nor_ai_adapters(self):
        import ast
        with open(escalation.__file__, encoding="utf-8") as f:
            tree = ast.parse(f.read())
        imported: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported += [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                imported.append(node.module or "")
                imported += [f"{node.module or ''}.{alias.name}" for alias in node.names]
        joined = " ".join(imported)
        for forbidden in ("claude_adapter", "codex_adapter", "subprocess", "gitutil"):
            self.assertNotIn(forbidden, joined, f"escalation.py must not import {forbidden}")


class ModelPolicyTests(unittest.TestCase):
    """Model Policy Lock / Model Usage Audit v0.4: run単位のpolicy固定、
    config drift、requested-vs-actualの4状態分類。実Claude/Opusは呼ばない。"""

    def setUp(self):
        self.original_invoke = claude_adapter.invoke

    def tearDown(self):
        claude_adapter.invoke = self.original_invoke

    # -- 1: run開始時（=最初のAI呼び出し前）にmodel policyがlockされる -------

    def test_first_lock_snapshots_full_policy_from_defaults(self):
        repo = make_fixture_repo()
        run_id = runstore.create_run(repo, "policy lock確認")
        config = config_mod.load_config(repo)
        try:
            policy = cli._lock_model_policy(repo, run_id, config, None)
            self.assertEqual(policy["default"], "sonnet")
            self.assertEqual(policy["escalation"], "opus")
            self.assertEqual(policy["source"], "default")
            self.assertIn("locked_at", policy)
            self.assertIn("config_hash", policy)
            meta = runstore.load_metadata(repo, run_id)
            self.assertEqual(meta["model_policy"], policy)
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    def test_first_lock_honors_cli_override_as_source(self):
        repo = make_fixture_repo()
        run_id = runstore.create_run(repo, "cli override lock確認")
        config = config_mod.load_config(repo)
        try:
            policy = cli._lock_model_policy(repo, run_id, config, "fable")
            self.assertEqual(policy["default"], "fable")
            self.assertEqual(policy["source"], "cli_override")
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    # -- 2: config変更後も既存runのmodelは変わらない（driftは記録のみ） -------

    def test_config_change_after_lock_does_not_retarget_the_run(self):
        repo = make_fixture_repo()
        run_id = runstore.create_run(repo, "drift確認")
        try:
            policy1 = cli._lock_model_policy(repo, run_id, config_mod.load_config(repo), None)
            self.assertEqual(policy1["default"], "sonnet")

            with open(os.path.join(repo, config_mod.CONFIG_FILENAME), "w", encoding="utf-8") as f:
                json.dump({"models": {"default": "opus"}}, f)
            policy2 = cli._lock_model_policy(repo, run_id, config_mod.load_config(repo), None)
            self.assertEqual(policy2["default"], "sonnet", "既存runのmodelがconfig変更で変わってはいけない")

            meta = runstore.load_metadata(repo, run_id)
            drift = meta.get("model_policy_drift")
            self.assertIsNotNone(drift)
            self.assertEqual(drift["locked_default"], "sonnet")
            self.assertEqual(drift["current_default"], "opus")
            self.assertEqual(drift["action"], "run continues using locked policy")
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    def test_cli_model_on_an_already_locked_run_is_ignored_with_a_warning(self):
        repo = make_fixture_repo()
        run_id = runstore.create_run(repo, "暗黙変更防止確認")
        try:
            cli._lock_model_policy(repo, run_id, config_mod.load_config(repo), None)
            policy2 = cli._lock_model_policy(repo, run_id, config_mod.load_config(repo), "opus")
            self.assertEqual(policy2["default"], "sonnet", "既存runへの--modelは暗黙に反映されてはいけない")
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    # -- 3: resumeでもpolicyが維持される ------------------------------------

    def test_resume_style_relock_reuses_the_stored_policy(self):
        repo = make_fixture_repo()
        run_id = runstore.create_run(repo, "resume policy確認")
        try:
            cli._lock_model_policy(repo, run_id, config_mod.load_config(repo), None)  # plan時
            # resumeが --model opus 付きで呼ばれても、lock済みpolicyを使う。
            policy = cli._lock_model_policy(repo, run_id, config_mod.load_config(repo), "opus")
            self.assertEqual(policy["default"], "sonnet")
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    # -- 4: 新runでは新configが反映される -----------------------------------

    def test_new_run_picks_up_the_current_config(self):
        repo = make_fixture_repo()
        run_id1 = runstore.create_run(repo, "run1")
        try:
            policy1 = cli._lock_model_policy(repo, run_id1, config_mod.load_config(repo), None)
            self.assertEqual(policy1["default"], "sonnet")

            with open(os.path.join(repo, config_mod.CONFIG_FILENAME), "w", encoding="utf-8") as f:
                json.dump({"models": {"default": "opus"}}, f)
            run_id2 = runstore.create_run(repo, "run2")
            policy2 = cli._lock_model_policy(repo, run_id2, config_mod.load_config(repo), None)
            self.assertEqual(policy2["default"], "opus")
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    # -- family抽出: 未知モデルを既知familyへ誤分類しない ---------------------

    def test_model_family_extracts_known_families(self):
        self.assertEqual(model_audit.model_family("claude-sonnet-5"), "sonnet")
        self.assertEqual(model_audit.model_family("claude-opus-5"), "opus")
        self.assertEqual(model_audit.model_family("claude-haiku-4-5-20251001"), "haiku")
        self.assertEqual(model_audit.model_family("sonnet"), "sonnet")

    def test_model_family_returns_none_for_unknown_names(self):
        self.assertIsNone(model_audit.model_family("some-brand-new-model-x"))
        self.assertIsNone(model_audit.model_family(""))
        self.assertIsNone(model_audit.model_family(None))

    # -- 5/6/7/8/9: CONSISTENT / MIXED_USAGE / UNVERIFIED / MODEL_MISMATCH ---

    def test_classify_usage_consistent(self):
        result = model_audit.classify_usage("sonnet", ["claude-sonnet-5"])
        self.assertEqual(result["status"], model_audit.STATUS_CONSISTENT)

    def test_classify_usage_mixed_usage_is_not_a_mismatch(self):
        result = model_audit.classify_usage("sonnet", ["claude-sonnet-5", "claude-haiku-4-5-20251001"])
        self.assertEqual(result["status"], model_audit.STATUS_MIXED_USAGE)

    def test_classify_usage_mismatch_only_when_fully_identified_and_different(self):
        result = model_audit.classify_usage("sonnet", ["claude-opus-5"])
        self.assertEqual(result["status"], model_audit.STATUS_MODEL_MISMATCH)

    def test_classify_usage_unverified_when_no_actual_models_recorded(self):
        self.assertEqual(model_audit.classify_usage("sonnet", [])["status"], model_audit.STATUS_UNVERIFIED)
        self.assertEqual(model_audit.classify_usage("sonnet", None)["status"], model_audit.STATUS_UNVERIFIED)

    def test_classify_usage_unknown_actual_model_falls_back_to_unverified_not_mismatch(self):
        result = model_audit.classify_usage("sonnet", ["some-brand-new-model-x"])
        self.assertEqual(result["status"], model_audit.STATUS_UNVERIFIED,
                          "確信が持てない未知モデルはMISMATCHではなく安全側のUNVERIFIEDへ倒す")

    def test_classify_usage_unverified_when_requested_family_itself_unknown(self):
        result = model_audit.classify_usage("some-future-alias", ["claude-sonnet-5"])
        self.assertEqual(result["status"], model_audit.STATUS_UNVERIFIED)

    # -- 10: default=Sonnet / escalation=Opus の役割分離 ---------------------

    def test_escalate_uses_the_locked_escalation_model_not_current_config(self):
        repo = make_fixture_repo()
        run_id = runstore.create_run(repo, "escalation policy分離確認")
        cli._lock_model_policy(repo, run_id, config_mod.load_config(repo), None)  # default=sonnet, escalation=opus
        runstore.update_metadata(repo, run_id, escalation=escalation.build_escalation_state(
            candidate=True, from_model="sonnet", to_model="opus", reason="test", sonnet_attempts=2,
        ))
        runstore.write_run_file(
            repo, run_id, "escalation_packet.md",
            "--- AGENT-FLOW ESCALATION PACKET ---\n--- END AGENT-FLOW ESCALATION PACKET ---\n",
        )
        runstore.write_run_file(
            repo, run_id, "model_transition_packet.md",
            "--- AGENT-FLOW MODEL TRANSITION ---\n--- END AGENT-FLOW MODEL TRANSITION ---\n",
        )
        # config changes AFTER lock -- escalation target must stay the locked "opus".
        with open(os.path.join(repo, config_mod.CONFIG_FILENAME), "w", encoding="utf-8") as f:
            json.dump({"models": {"escalation": "fable"}}, f)

        def boom(*args, **kwargs):
            raise AssertionError("v0.4のこのターンでも実Opus呼び出しがあってはならない")
        claude_adapter.invoke = boom
        old_cwd = os.getcwd()
        os.chdir(repo)
        try:
            rc = cli.cmd_escalate(argparse.Namespace(run_id=run_id, model=None))
        finally:
            os.chdir(old_cwd)
        try:
            self.assertEqual(rc, 0)
            meta = runstore.load_metadata(repo, run_id)
            self.assertEqual(meta["escalation"]["to_model"], "opus", "escalation_modelはlock済みの値を使うべき")
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    # -- 11: HUMAN_REQUIREDではOpusを使わない（policyの有無に関わらず）--------

    def test_human_required_run_never_becomes_an_escalation_candidate_even_with_locked_policy(self):
        repo = make_fixture_repo()
        run_id = runstore.create_run(repo, "human required確認")
        try:
            cli._lock_model_policy(repo, run_id, config_mod.load_config(repo), None)
            runstore.update_metadata(repo, run_id, executor="HUMAN_REQUIRED", halted_human_required=True)
            meta = runstore.load_metadata(repo, run_id)
            self.assertIsNotNone(meta.get("model_policy"))
            self.assertEqual(escalation.is_excluded(meta), "HUMAN_REQUIRED")
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    # -- metricsへのrequested/observed/status/drift反映 -----------------------

    def test_metrics_reports_model_usage_status_and_drift(self):
        repo = make_fixture_repo()
        run_id = runstore.create_run(repo, "audit metrics確認")
        meta = runstore.load_metadata(repo, run_id)
        meta["metrics"] = {"token_usage_by_call": [
            {"role": "implement", "requested_model": "sonnet",
             "actual_models": ["claude-sonnet-5", "claude-haiku-4-5-20251001"],
             "cost_usd": 0.1, "input_tokens": 10, "output_tokens": 5,
             "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
        ]}
        meta["model_policy"] = {"default": "sonnet", "escalation": "opus", "locked_at": "2026-09-12T00:00:00+0900"}
        meta["model_policy_drift"] = {
            "locked_default": "sonnet", "locked_escalation": "opus",
            "current_default": "opus", "current_escalation": "opus",
            "action": "run continues using locked policy",
        }
        runstore.save_metadata(repo, run_id, meta)
        try:
            row = metrics_mod.collect_run(repo, run_id)
            self.assertEqual(row.get("requested_models"), "sonnet")
            self.assertIn("claude-sonnet-5", row.get("observed_models"))
            self.assertIn("claude-haiku-4-5-20251001", row.get("observed_models"))
            self.assertEqual(row.get("model_usage_status"), model_audit.STATUS_MIXED_USAGE)
            self.assertNotEqual(row.get("model_policy_drift"), "")
            self.assertEqual(row.get("model_policy_locked_at"), "2026-09-12T00:00:00+0900")
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    def test_metrics_model_usage_status_unknown_when_nothing_recorded(self):
        repo = make_fixture_repo()
        run_id = runstore.create_run(repo, "no usage確認")
        try:
            row = metrics_mod.collect_run(repo, run_id)
            self.assertEqual(row.get("model_usage_status"), metrics_mod.UNKNOWN)
            self.assertEqual(row.get("model_policy_drift"), "")
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    # -- ChatGPT Review Packetのmodel note: 問題がある時だけ出す -------------

    def test_model_audit_note_is_none_when_usage_is_consistent(self):
        meta = {"metrics": {"token_usage_by_call": [
            {"role": "implement", "requested_model": "sonnet", "actual_models": ["claude-sonnet-5"]},
        ]}}
        self.assertIsNone(cli._model_audit_note("/tmp", "run-x", meta))

    def test_model_audit_note_is_none_when_nothing_was_measured(self):
        self.assertIsNone(cli._model_audit_note("/tmp", "run-x", {}))

    def test_model_audit_note_flags_mixed_usage(self):
        meta = {"metrics": {"token_usage_by_call": [
            {"role": "implement", "requested_model": "sonnet",
             "actual_models": ["claude-sonnet-5", "claude-haiku-4-5-20251001"]},
        ]}}
        note = cli._model_audit_note("/tmp", "run-x", meta)
        self.assertIn("MIXED_USAGE", note)
        self.assertIn("claude-haiku-4-5-20251001", note)

    def test_model_audit_note_flags_policy_drift(self):
        meta = {"metrics": {}, "model_policy_drift": {
            "locked_default": "sonnet", "locked_escalation": "opus",
            "current_default": "opus", "current_escalation": "opus",
            "action": "run continues using locked policy",
        }}
        note = cli._model_audit_note("/tmp", "run-x", meta)
        self.assertIn("MODEL_POLICY_DRIFT", note)
        self.assertIn("locked: default=sonnet", note)
        self.assertIn("current_config: default=opus", note)

    def test_review_packet_stays_terse_when_model_note_is_none(self):
        text = packet.render_review_packet(
            run_id="r1", status="OK", request_title="t", implemented=["x"],
            tests_command="npm test", tests_passed=1, tests_failed=0,
            qa=["ok"], changed=["a.py"], remaining=[], design_questions=[],
            regressions=[], recommended_next=[], model_note=None,
        )
        self.assertNotIn("model:", text)
        self.assertNotIn("MODEL_POLICY_DRIFT", text)

    # -- 15: 破壊的操作・生AI呼び出しがmodel_audit.py/config.pyの新規部分に無いこと --

    def test_model_audit_module_touches_neither_git_nor_ai_adapters(self):
        import ast
        with open(model_audit.__file__, encoding="utf-8") as f:
            tree = ast.parse(f.read())
        imported: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported += [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                imported.append(node.module or "")
                imported += [f"{node.module or ''}.{alias.name}" for alias in node.names]
        joined = " ".join(imported)
        for forbidden in ("claude_adapter", "codex_adapter", "subprocess", "gitutil"):
            self.assertNotIn(forbidden, joined, f"model_audit.py must not import {forbidden}")


MEDIUM_RISK_PACKET = LOW_RISK_PACKET  # used with make_preflight_repo(with_rules=False) for MEDIUM


def _routing_repo(*, fast_path="auto", claude_hint="unknown", codex_hint="unknown", with_rules=True, test_cmd="true") -> str:
    """Like make_preflight_repo(), plus providers.*.budget_hint -- kept as
    a separate helper (rather than extending make_preflight_repo) so this
    v0.11 addition cannot change the config shape any pre-existing test
    relies on."""
    path = make_fixture_repo()
    if with_rules:
        with open(os.path.join(path, "RULES.md"), "w", encoding="utf-8") as f:
            f.write("# rules\n")
    import json as _json
    with open(os.path.join(path, ".agent-flow.json"), "w", encoding="utf-8") as f:
        _json.dump({
            "commands": {"test": test_cmd},
            "context": {"rules": ["RULES.md"]},
            "workflow": {"fast_path": fast_path},
            "providers": {
                "claude": {"budget_hint": claude_hint},
                "codex": {"budget_hint": codex_hint},
            },
        }, f)
    return path


class CodexFirstRoutingTests(unittest.TestCase):
    """v0.11 end-to-end: cmd_run must route LOW/MEDIUM to Codex without any
    Claude call (the acceptance criterion), HIGH stays on Claude
    regardless of budget_hint, and HUMAN_REQUIRED is never reassigned to
    either provider by the routing layer."""

    def setUp(self):
        self.orig_claude_invoke = claude_adapter.invoke
        self.orig_codex_invoke = codex_adapter.invoke
        self.orig_codex_available = codex_adapter.is_available
        self.claude_calls: list = []
        self.codex_calls: list = []

    def tearDown(self):
        claude_adapter.invoke = self.orig_claude_invoke
        codex_adapter.invoke = self.orig_codex_invoke
        codex_adapter.is_available = self.orig_codex_available

    def _forbid_claude(self):
        def boom(*args, **kwargs):
            raise AssertionError("claude_adapter.invoke must not be called for this routing decision")
        claude_adapter.invoke = boom

    def _install_claude_fake(self, *, executor_text="CLAUDE"):
        calls = self.claude_calls

        def fake_invoke(*, role, prompt, repo_root, log_path, model=None, timeout=None, profile="manual", config=None):
            calls.append(role)
            run_id = runstore.get_current(repo_root)
            if role == "planner":
                runstore.write_run_file(repo_root, run_id, "claude_plan.md",
                                        f"# plan\n## 要求の解釈\nテスト\n## 推奨executor\n{executor_text}\n")
            elif role == "implement":
                with open(os.path.join(repo_root, "app.py"), "a", encoding="utf-8") as f:
                    f.write("\ndef subtract(a, b):\n    return a - b\n")
                runstore.write_run_file(repo_root, run_id, "post_codex.md", "実行者: CLAUDE\n実装しました。\n")
            elif role == "qa":
                runstore.write_run_file(repo_root, run_id, "claude_qa.md", "# QA\n問題なし\n")
            result = type("R", (), {"ok": True, "exit_code": 0})()
            return type("I", (), {"result": result, "parsed_json": None})()

        claude_adapter.invoke = fake_invoke

    def _install_codex_fake(self, *, ok=True):
        calls = self.codex_calls

        def fake_invoke(*, prompt, repo_root, log_path, last_message_path, sandbox="workspace-write",
                        approval="never", model=None, reasoning_effort=None, timeout=None):
            calls.append("implement")
            if ok:
                with open(os.path.join(repo_root, "app.py"), "a", encoding="utf-8") as f:
                    f.write("\ndef subtract(a, b):\n    return a - b\n")
            result = type("R", (), {
                "ok": ok, "exit_code": 0 if ok else 1, "stdout": "", "stderr": "", "error": None,
            })()
            return type("Inv", (), {"result": result, "last_message": "実装しました。", "parsed_usage": None})()

        codex_adapter.invoke = fake_invoke
        codex_adapter.is_available = lambda: True

    def _run(self, repo, *, forced=None):
        forced = forced or {}
        old_cwd = os.getcwd()
        os.chdir(repo)
        try:
            with open(os.path.join(repo, "req.md"), "w", encoding="utf-8") as f:
                f.write(LOW_RISK_PACKET)
            return cli.cmd_run(argparse.Namespace(
                request=None, file="req.md", clipboard=False, auto=True, stop_after_plan=False,
                no_codex=forced.get("no_codex", False), claude_only=forced.get("claude_only", False),
                claude=forced.get("claude", False), dry_run=False, model=None, mode=None,
            ))
        finally:
            os.chdir(old_cwd)

    # -- 1: LOW -> Codex selected -> Claude call 0 --------------------------

    def test_1_low_risk_routes_to_codex_with_zero_claude_calls(self):
        repo = _routing_repo(fast_path="auto")
        self._forbid_claude()
        self._install_codex_fake()
        try:
            rc = self._run(repo)
            run_id = runstore.get_current(repo)
            meta = runstore.load_metadata(repo, run_id)
            self.assertEqual(rc, 0)
            self.assertEqual(self.codex_calls, ["implement"])
            self.assertEqual(meta["executor"], "CODEX")
            self.assertEqual(meta["selected_provider"], "codex")
            self.assertEqual(meta["risk_level"], preflight.RISK_LOW)
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    # -- 2: MEDIUM -> Codex first (default hints) ----------------------------

    def test_2_medium_risk_with_unknown_hints_routes_to_codex_first(self):
        repo = _routing_repo(fast_path="auto", with_rules=False)  # missing spec -> unknown -> MEDIUM
        self._forbid_claude()
        self._install_codex_fake()
        try:
            rc = self._run(repo)
            run_id = runstore.get_current(repo)
            meta = runstore.load_metadata(repo, run_id)
            self.assertEqual(rc, 0)
            self.assertEqual(self.codex_calls, ["implement"])
            self.assertEqual(meta["preflight_risk"], preflight.RISK_MEDIUM)
            self.assertEqual(meta["executor"], "CODEX")
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    # -- 3: HIGH -> Claude ----------------------------------------------------

    def test_3_high_risk_uses_claude_regardless_of_budget_hint(self):
        repo = _routing_repo(fast_path="auto", claude_hint="low", codex_hint="high")
        self._install_claude_fake()

        def boom_codex(*args, **kwargs):
            raise AssertionError("codex_adapter.invoke must not be called for a HIGH-risk request")
        codex_adapter.invoke = boom_codex
        try:
            old_cwd = os.getcwd()
            os.chdir(repo)
            try:
                with open(os.path.join(repo, "req.md"), "w", encoding="utf-8") as f:
                    f.write(HIGH_RISK_PACKET)
                rc = cli.cmd_run(argparse.Namespace(
                    request=None, file="req.md", clipboard=False, auto=True, stop_after_plan=False,
                    no_codex=False, claude_only=False, claude=False, dry_run=False, model=None, mode=None,
                ))
            finally:
                os.chdir(old_cwd)
            run_id = runstore.get_current(repo)
            meta = runstore.load_metadata(repo, run_id)
            self.assertEqual(rc, 0)
            self.assertEqual(meta["preflight_risk"], preflight.RISK_HIGH)
            self.assertEqual(meta["executor"], "CLAUDE")
            self.assertIn("planner", self.claude_calls)
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    # -- 4: Claude budget LOW -> unnecessary Claude avoided (MEDIUM) --------

    def test_4_medium_with_claude_low_and_codex_high_still_prefers_codex(self):
        repo = _routing_repo(fast_path="auto", with_rules=False, claude_hint="low", codex_hint="high")
        self._forbid_claude()
        self._install_codex_fake()
        try:
            rc = self._run(repo)
            run_id = runstore.get_current(repo)
            meta = runstore.load_metadata(repo, run_id)
            self.assertEqual(rc, 0)
            self.assertEqual(meta["executor"], "CODEX")
            self.assertEqual(self.codex_calls, ["implement"])
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    # -- 5: Codex budget LOW -> policy-compliant fallback (MEDIUM) ----------

    def test_5_medium_with_codex_low_and_claude_high_routes_directly_to_claude_baseline(self):
        repo = _routing_repo(fast_path="auto", with_rules=False, claude_hint="high", codex_hint="low")
        self._install_claude_fake()

        def boom_codex(*args, **kwargs):
            raise AssertionError("codex is budget-constrained; policy says claude directly, not a Codex attempt first")
        codex_adapter.invoke = boom_codex
        try:
            rc = self._run(repo)
            run_id = runstore.get_current(repo)
            meta = runstore.load_metadata(repo, run_id)
            self.assertEqual(rc, 0)
            self.assertEqual(meta["preflight_risk"], preflight.RISK_MEDIUM)
            self.assertEqual(meta["executor"], "CLAUDE")
            # This is the *baseline* pipeline (_resolve_run_mode chose
            # "baseline" directly, from the routing decision), not a
            # fast-path attempt that failed and fell back -- so the
            # fast_path/fast_path_fallback bookkeeping was never touched.
            self.assertNotIn("fast_path", meta)
            self.assertFalse(meta.get("fast_path_fallback", False))
            self.assertIn("planner", self.claude_calls)
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    # -- 6: HUMAN_REQUIRED -> provider is never guessed ----------------------

    def test_6_human_required_from_planner_is_not_reassigned_by_routing(self):
        # MEDIUM + codex constrained + claude headroom routes to baseline
        # (see test 5); here the Claude planner itself produces an
        # unparseable "推奨executor", which classify.py's existing
        # fail-safe must turn into HUMAN_REQUIRED -- routing.py must never
        # see or override that outcome.
        repo = _routing_repo(fast_path="auto", with_rules=False, claude_hint="high", codex_hint="low")
        self._install_claude_fake(executor_text="どちらとも言えません")

        def boom_codex(*args, **kwargs):
            raise AssertionError("codex must not be called once HUMAN_REQUIRED is decided")
        codex_adapter.invoke = boom_codex
        try:
            rc = self._run(repo)
            run_id = runstore.get_current(repo)
            meta = runstore.load_metadata(repo, run_id)
            self.assertEqual(rc, 2)
            self.assertEqual(meta["executor"], "HUMAN_REQUIRED")
            self.assertNotIn("implement", self.codex_calls)
        finally:
            shutil.rmtree(repo, ignore_errors=True)


class ModelTransitionTests(unittest.TestCase):
    """Context Transition v0.5: newでのpolicy lock、legacy fallback、
    risk非依存のruntime escalation、model_transition_packet.md、
    context accounting。実Claude/Opusは呼ばない。"""

    def setUp(self):
        self.original_invoke = claude_adapter.invoke
        self.calls: list = []

    def tearDown(self):
        claude_adapter.invoke = self.original_invoke

    # -- 1/2: new時にlock、new後のconfig変更でも不変 -------------------------

    def test_cmd_new_locks_model_policy_immediately(self):
        repo = make_fixture_repo()
        old_cwd = os.getcwd()
        os.chdir(repo)
        try:
            with open(os.path.join(repo, "req.md"), "w", encoding="utf-8") as f:
                f.write("シンプルな確認用request")
            self.assertEqual(cli.cmd_new(argparse.Namespace(request=None, file="req.md", clipboard=False, model=None)), 0)
        finally:
            os.chdir(old_cwd)
        try:
            run_id = runstore.get_current(repo)
            meta = runstore.load_metadata(repo, run_id)
            self.assertIsNotNone(meta.get("model_policy"), "cmd_newの時点でmodel policyがlockされているべき")
            self.assertEqual(meta["model_policy"]["default"], "sonnet")
            self.assertEqual(meta.get("model_transition_policy"), {"mode": "compressed", "inherit_full_context": False})
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    def test_config_change_after_new_does_not_change_the_run(self):
        repo = make_fixture_repo()
        old_cwd = os.getcwd()
        os.chdir(repo)
        try:
            with open(os.path.join(repo, "req.md"), "w", encoding="utf-8") as f:
                f.write("config変更耐性の確認用request")
            cli.cmd_new(argparse.Namespace(request=None, file="req.md", clipboard=False, model=None))
            run_id = runstore.get_current(repo)
            with open(os.path.join(repo, config_mod.CONFIG_FILENAME), "w", encoding="utf-8") as f:
                json.dump({"models": {"default": "opus"}}, f)
            # plan相当の呼び出し（_lock_model_policy）がlock済みpolicyを再利用するはず。
            policy = cli._lock_model_policy(repo, run_id, config_mod.load_config(repo), None)
        finally:
            os.chdir(old_cwd)
        try:
            self.assertEqual(policy["default"], "sonnet")
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    # -- 3: legacy run（cmd_newを経由しない）は最初のAI callでfallback lock ---

    def test_legacy_run_without_cmd_new_locks_on_first_ai_call(self):
        repo = make_fixture_repo()
        run_id = runstore.create_run(repo, "legacy run確認")  # cmd_newを経由しない
        meta = runstore.load_metadata(repo, run_id)
        self.assertIsNone(meta.get("model_policy"), "前提: create_run直後はまだlockされていない")
        try:
            policy = cli._lock_model_policy(repo, run_id, config_mod.load_config(repo), None)
            self.assertEqual(policy["default"], "sonnet")
            meta = runstore.load_metadata(repo, run_id)
            self.assertIsNotNone(meta.get("model_policy"))
            self.assertIsNotNone(meta.get("model_transition_policy"))
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    # -- 4/5/6: LOW fast path の段階的escalation ------------------------------

    def _install_fake_low_flow(self, *, always_fail_qa=True):
        calls = self.calls

        def fake_invoke(*, role, prompt, repo_root, log_path, model=None, timeout=None, profile="manual", config=None):
            calls.append(role)
            run_id = runstore.get_current(repo_root)
            if role == "planner":
                runstore.write_run_file(repo_root, run_id, "claude_plan.md", "## 推奨executor\nCLAUDE\n")
            elif role == "implement":
                runstore.write_run_file(repo_root, run_id, "post_codex.md", "実行者: CLAUDE\n実装しました。\n")
            elif role == "qa":
                if runstore.read_run_file(repo_root, run_id, "claude_qa.md") is None:
                    suffix = ""
                else:
                    n = 2
                    while runstore.read_run_file(repo_root, run_id, f"claude_qa_{n:03d}.md") is not None:
                        n += 1
                    suffix = f"_{n:03d}"
                runstore.write_run_file(
                    repo_root, run_id, f"claude_qa{suffix}.md",
                    "# Claude QA Report\n\n原因を調査したが、この修正では解決できなかった。\n",
                )
            result = type("R", (), {"ok": True, "exit_code": 0})()
            return type("I", (), {"result": result, "parsed_json": None})()

        claude_adapter.invoke = fake_invoke

    def _low_risk_fallback_repo(self, *, max_sonnet_fix_rounds=2, max_auto_fix_rounds=5):
        repo = make_preflight_repo(fast_path="auto", test_cmd="false")
        with open(os.path.join(repo, config_mod.CONFIG_FILENAME), encoding="utf-8") as f:
            cfg = json.load(f)
        cfg["workflow"]["fast_path_on_test_failure"] = "fallback_to_qa"
        cfg["workflow"]["max_sonnet_fix_rounds"] = max_sonnet_fix_rounds
        cfg["workflow"]["max_auto_fix_rounds"] = max_auto_fix_rounds
        with open(os.path.join(repo, config_mod.CONFIG_FILENAME), "w", encoding="utf-8") as f:
            json.dump(cfg, f)
        return repo

    def _run_low(self, repo):
        old_cwd = os.getcwd()
        os.chdir(repo)
        try:
            with open(os.path.join(repo, "req.md"), "w", encoding="utf-8") as f:
                f.write(LOW_RISK_PACKET)
            return cli.cmd_run(argparse.Namespace(
                request=None, file="req.md", clipboard=False, auto=True, stop_after_plan=False,
                no_codex=False, claude_only=False, claude=True, dry_run=False, model=None, mode=None,
            ))
        finally:
            os.chdir(old_cwd)

    def test_low_fast_path_pass_has_no_escalation(self):
        repo = make_preflight_repo(fast_path="auto", test_cmd="true")
        self._install_fake_low_flow()
        try:
            rc = self._run_low(repo)
            self.assertEqual(rc, 0)
            meta = runstore.load_metadata(repo, runstore.get_current(repo))
            self.assertIsNone(meta.get("escalation"))
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    def test_low_fast_path_persistent_failure_goes_through_fallback_before_escalating(self):
        repo = self._low_risk_fallback_repo(max_sonnet_fix_rounds=2, max_auto_fix_rounds=5)
        self._install_fake_low_flow()
        try:
            rc = self._run_low(repo)
            self.assertEqual(rc, cli.ESCALATION_EXIT_CODE, "LOWでもfix上限到達でescalationできるべき（廃止された制約）")
            meta = runstore.load_metadata(repo, runstore.get_current(repo))
            self.assertTrue(meta["escalation"]["candidate"])
            # Staged, not immediate: this run only reaches escalation because
            # its LOW-risk fast path failed and fell back to the full
            # baseline workflow first -- never a direct fast-path-fail-to-
            # Opus jump.
            self.assertTrue(meta.get("fast_path_fallback"), "即Opusではなく、baseline fallbackを経由しているべき")
            self.assertEqual(meta["preflight_risk"], preflight.RISK_LOW, "initial riskはLOWのまま（判定はworkflow選択のみに使う）")
            self.assertIsNotNone(runstore.read_run_file(repo, runstore.get_current(repo), "model_transition_packet.md"))
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    # -- 7: MEDIUMで修正上限到達 → ESCALATION_READY --------------------------

    def test_medium_risk_persistent_failure_escalates(self):
        repo = make_preflight_repo(fast_path="off", with_rules=False, test_cmd="false")  # missing spec -> MEDIUM
        with open(os.path.join(repo, config_mod.CONFIG_FILENAME), encoding="utf-8") as f:
            cfg = json.load(f)
        cfg["workflow"]["max_sonnet_fix_rounds"] = 2
        cfg["workflow"]["max_auto_fix_rounds"] = 5
        with open(os.path.join(repo, config_mod.CONFIG_FILENAME), "w", encoding="utf-8") as f:
            json.dump(cfg, f)
        self._install_fake_low_flow()
        try:
            rc = self._run_low(repo)
            run_id = runstore.get_current(repo)
            meta = runstore.load_metadata(repo, run_id)
            self.assertEqual(meta["preflight_risk"], preflight.RISK_MEDIUM)
            self.assertEqual(rc, cli.ESCALATION_EXIT_CODE)
            self.assertTrue(meta["escalation"]["candidate"])
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    # -- 9/10: HUMAN_REQUIRED/EXTERNAL_CHANGEはescalation禁止（precondition経由）--

    def test_unconfirmed_design_status_blocks_escalation_even_at_round_limit(self):
        decision = escalation.evaluate(
            {}, {"workflow": {"max_sonnet_fix_rounds": 1}}, sonnet_attempts=5,
            test_counts={"failed_bool": True, "failed": 1},
            req=packet.parse_request_packet(LOW_RISK_PACKET.replace("confirmed", "draft")),
            preflight_signals=["R01_design_status"],
        )
        self.assertFalse(decision.candidate)

    def test_canonical_conflict_signal_blocks_escalation(self):
        decision = escalation.evaluate(
            {}, {"workflow": {"max_sonnet_fix_rounds": 1}}, sonnet_attempts=5,
            test_counts={"failed_bool": True, "failed": 1},
            req=packet.parse_request_packet(LOW_RISK_PACKET),
            preflight_signals=["R09c_self_contradiction"],
        )
        self.assertFalse(decision.candidate)

    def test_human_required_blocks_escalation_regardless_of_risk(self):
        decision = escalation.evaluate(
            {"executor": "HUMAN_REQUIRED", "halted_human_required": True},
            {"workflow": {"max_sonnet_fix_rounds": 1}}, sonnet_attempts=5,
            test_counts={"failed_bool": True, "failed": 1},
            req=packet.parse_request_packet(LOW_RISK_PACKET), preflight_signals=[],
        )
        self.assertFalse(decision.candidate)
        self.assertEqual(decision.excluded_by, "HUMAN_REQUIRED")

    def test_external_change_blocks_escalation_regardless_of_risk(self):
        decision = escalation.evaluate(
            {"external_change_detected": True},
            {"workflow": {"max_sonnet_fix_rounds": 1}}, sonnet_attempts=5,
            test_counts={"failed_bool": True, "failed": 1},
            req=packet.parse_request_packet(LOW_RISK_PACKET), preflight_signals=[],
        )
        self.assertFalse(decision.candidate)
        self.assertEqual(decision.excluded_by, "EXTERNAL_CHANGE_DETECTED")

    # -- 11/12/13/14: model_transition_packet.md ------------------------------

    def test_render_model_transition_packet_contains_required_fields(self):
        text = packet.render_model_transition_packet(
            run_id="r1", from_model="sonnet", to_model="opus", reason="fix上限到達",
            goal="subtractを追加する", confirmed_requirements=["subtract(a,b)を追加"],
            do_not_change=["add()の既存挙動"], current_state="tests failing",
            changed_files=["calc.py"], relevant_files=["calc.py"], relevant_functions=["subtract"],
            current_diff_summary="1 file changed", failing_tests=["test_subtract"],
            tests_passing="passed=3", previous_agent_findings="原因不明",
            canonical_rules=["RULES.md"], open_implementation_problem="境界値でずれる",
        )
        self.assertIn("--- AGENT-FLOW MODEL TRANSITION ---", text)
        for label in (
            "run:", "from_model:", "to_model:", "reason:", "goal:", "confirmed_requirements:",
            "do_not_change:", "current_state:", "changed_files:", "relevant_files:",
            "relevant_functions:", "current_diff_summary:", "failing_tests:", "tests_passing:",
            "previous_agent_findings:", "canonical_rules:", "open_implementation_problem:",
            "context_policy:", "full_previous_conversation_included:",
        ):
            self.assertIn(label, text, f"model_transition_packet.md missing field: {label}")
        self.assertIn("context_policy:\ncompressed_handoff", text)
        self.assertIn("full_previous_conversation_included:\nfalse", text)
        self.assertIn("--- END AGENT-FLOW MODEL TRANSITION ---", text)

    def test_transition_packet_never_embeds_a_full_conversation_marker(self):
        # The function has no parameter that could carry a full transcript;
        # this proves passing a deliberately oversized "finding" still only
        # ends up as exactly what was passed (a summary is the caller's
        # responsibility), not silently expanded or duplicated.
        text = packet.render_model_transition_packet(
            run_id="r1", from_model="sonnet", to_model="opus", reason="x",
            goal="g", confirmed_requirements=[], do_not_change=[], current_state="s",
            changed_files=[], relevant_files=[], relevant_functions=[],
            current_diff_summary="d", failing_tests=[], tests_passing="p",
            previous_agent_findings="FINDINGS_MARKER", canonical_rules=[],
            open_implementation_problem="o",
        )
        self.assertEqual(text.count("FINDINGS_MARKER"), 1)

    def test_reverse_direction_transition_packet_is_symmetric(self):
        text = packet.render_model_transition_packet(
            run_id="r1", from_model="opus", to_model="sonnet", reason="Opusが原因を特定・修正済み",
            goal="g", confirmed_requirements=[], do_not_change=[], current_state="fixed",
            changed_files=["calc.py"], relevant_files=["calc.py"], relevant_functions=[],
            current_diff_summary="d", failing_tests=[], tests_passing="passed=5",
            previous_agent_findings="Opusの発見内容の要約", canonical_rules=[],
            open_implementation_problem="(解決済み、通常作業へ復帰)",
        )
        self.assertIn("from_model: opus", text)
        self.assertIn("to_model: sonnet", text)
        self.assertIn("full_previous_conversation_included:\nfalse", text)

    def test_escalation_writes_a_context_limited_transition_packet(self):
        repo = self._low_risk_fallback_repo(max_sonnet_fix_rounds=2, max_auto_fix_rounds=5)
        self._install_fake_low_flow()
        try:
            rc = self._run_low(repo)
            run_id = runstore.get_current(repo)
            self.assertEqual(rc, cli.ESCALATION_EXIT_CODE)
            text = runstore.read_run_file(repo, run_id, "model_transition_packet.md")
            self.assertIsNotNone(text)
            self.assertIn("from_model: sonnet", text)
            self.assertIn("to_model: opus", text)

            meta = runstore.load_metadata(repo, run_id)
            transitions = meta["metrics"]["model_transitions"]
            self.assertEqual(len(transitions), 1)
            self.assertEqual(transitions[0]["context_files"], ["model_transition_packet.md"])
            self.assertFalse(transitions[0]["full_context_reused"])

            row = metrics_mod.collect_run(repo, run_id)
            self.assertEqual(row.get("transition_count"), 1)
            self.assertEqual(row.get("transition_from_model"), "sonnet")
            self.assertEqual(row.get("transition_to_model"), "opus")
            self.assertGreater(row.get("transition_packet_bytes"), 0)
            self.assertEqual(row.get("transition_context_files"), "model_transition_packet.md")
            self.assertFalse(row.get("full_context_reused"))
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    # -- 15: Sonnet→Opusは独立invocationとして構成される（会話継続の禁止）------

    def test_escalation_flow_never_invokes_claude_adapter_with_opus(self):
        repo = self._low_risk_fallback_repo(max_sonnet_fix_rounds=2, max_auto_fix_rounds=5)
        calls_with_model = []

        def fake_invoke(*, role, prompt, repo_root, log_path, model=None, timeout=None, profile="manual", config=None):
            calls_with_model.append(model)
            run_id = runstore.get_current(repo_root)
            if role == "planner":
                runstore.write_run_file(repo_root, run_id, "claude_plan.md", "## 推奨executor\nCLAUDE\n")
            elif role == "implement":
                runstore.write_run_file(repo_root, run_id, "post_codex.md", "実行者: CLAUDE\n")
            elif role == "qa":
                if runstore.read_run_file(repo_root, run_id, "claude_qa.md") is None:
                    suffix = ""
                else:
                    n = 2
                    while runstore.read_run_file(repo_root, run_id, f"claude_qa_{n:03d}.md") is not None:
                        n += 1
                    suffix = f"_{n:03d}"
                runstore.write_run_file(repo_root, run_id, f"claude_qa{suffix}.md", "# QA\n直らない。\n")
            result = type("R", (), {"ok": True, "exit_code": 0})()
            return type("I", (), {"result": result, "parsed_json": None})()

        claude_adapter.invoke = fake_invoke
        try:
            rc = self._run_low(repo)
            self.assertEqual(rc, cli.ESCALATION_EXIT_CODE)
            self.assertTrue(all(m != "opus" for m in calls_with_model),
                             "escalation決定までの全呼び出しはSonnetであるべき（Opusは別invocation）")
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    # -- 16: Opus→Sonnetもpacket方式（構造のみ、テスト#11相当を逆方向で確認済み）--
    # test_reverse_direction_transition_packet_is_symmetric で検証済み。

    # -- classify_transition: 期待したto_model familyが確認できない場合 --------

    def test_classify_transition_consistent(self):
        self.assertEqual(
            model_audit.classify_transition("opus", ["claude-opus-5"])["status"], model_audit.STATUS_CONSISTENT,
        )

    def test_classify_transition_mismatch_when_expected_family_absent(self):
        self.assertEqual(
            model_audit.classify_transition("opus", ["claude-sonnet-5"])["status"], model_audit.STATUS_MODEL_MISMATCH,
        )

    def test_classify_transition_unverified_when_no_actual_usage_yet(self):
        self.assertEqual(
            model_audit.classify_transition("opus", [])["status"], model_audit.STATUS_UNVERIFIED,
        )

    # -- 17: max_opus_calls_per_run は維持されている --------------------------

    def test_max_opus_calls_per_run_still_enforced_after_v05_changes(self):
        allowed, _ = escalation.check_budget(opus_calls_so_far=1, total_cost_so_far=0.0, config={"budget": {"max_opus_calls_per_run": 1}})
        self.assertFalse(allowed)

    # -- 22: 破壊的git操作なし（今回追加した関数のソース検査） -----------------

    def test_new_v05_functions_do_not_touch_git_or_call_ai_adapters(self):
        import ast
        for path in (escalation.__file__, model_audit.__file__):
            with open(path, encoding="utf-8") as f:
                tree = ast.parse(f.read())
            imported: list[str] = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imported += [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    imported.append(node.module or "")
                    imported += [f"{node.module or ''}.{alias.name}" for alias in node.names]
            joined = " ".join(imported)
            for forbidden in ("claude_adapter", "codex_adapter", "subprocess", "gitutil"):
                self.assertNotIn(forbidden, joined, f"{path} must not import {forbidden}")


class ManagedEscalationTests(unittest.TestCase):
    """Managed Escalation v0.6: agent-flow escalate --execute。実Opusは
    呼ばず、claude_adapter.invoke(role="escalation") を常にmonkeypatchして検証する。"""

    def setUp(self):
        self.original_invoke = claude_adapter.invoke

    def tearDown(self):
        claude_adapter.invoke = self.original_invoke

    def _repo_ready_for_execute(self, *, test_cmd="true", max_opus_calls=1):
        repo = make_fixture_repo()
        run_id = runstore.create_run(repo, "execute確認")
        cli._lock_model_policy(repo, run_id, config_mod.load_config(repo), None)
        runstore.update_metadata(repo, run_id, escalation=escalation.build_escalation_state(
            candidate=True, from_model="sonnet", to_model="opus",
            reason="2回のSonnet修正後もテスト失敗", sonnet_attempts=2,
        ))
        runstore.write_run_file(
            repo, run_id, "escalation_packet.md",
            "--- AGENT-FLOW ESCALATION PACKET ---\nrun: x\ntask_for_opus:\nFIX_THE_BUG_MARKER\n"
            "--- END AGENT-FLOW ESCALATION PACKET ---\n",
        )
        runstore.write_run_file(
            repo, run_id, "model_transition_packet.md",
            "--- AGENT-FLOW MODEL TRANSITION ---\nrun: x\n--- END AGENT-FLOW MODEL TRANSITION ---\n",
        )
        with open(os.path.join(repo, config_mod.CONFIG_FILENAME), "w", encoding="utf-8") as f:
            json.dump({"commands": {"test": test_cmd}, "budget": {"max_opus_calls_per_run": max_opus_calls}}, f)
        return repo, run_id

    def _fake_opus_invoke(self, *, actual_models=("claude-opus-5",), ok=True, edit_files=True):
        captured = {}

        def fake_invoke(*, role, prompt, repo_root, log_path, model=None, timeout=None, profile="manual", config=None):
            captured["model"] = model
            captured["prompt"] = prompt
            captured["role"] = role
            if edit_files:
                with open(os.path.join(repo_root, "fixed_by_opus.py"), "w", encoding="utf-8") as f:
                    f.write("# fixed\n")
            pj = {
                "total_cost_usd": 1.23,
                "usage": {"input_tokens": 500, "output_tokens": 200,
                          "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
                "modelUsage": {m: {} for m in actual_models},
            }
            result = type("R", (), {"ok": ok, "exit_code": 0 if ok else 1})()
            return type("I", (), {"result": result, "parsed_json": pj})()

        claude_adapter.invoke = fake_invoke
        return captured

    def _execute(self, repo, run_id, *, model=None):
        old_cwd = os.getcwd()
        os.chdir(repo)
        try:
            return cli.cmd_escalate(argparse.Namespace(run_id=run_id, model=model, execute=True))
        finally:
            os.chdir(old_cwd)

    # -- 1/2/3: ESCALATION_READY以外・HUMAN_REQUIRED・EXTERNAL_CHANGEは拒否 ---

    def test_execute_requires_escalation_candidate(self):
        repo = make_fixture_repo()
        run_id = runstore.create_run(repo, "非candidate確認")
        try:
            with self.assertRaises(SystemExit):
                self._execute(repo, run_id)
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    def test_execute_rejected_for_human_required(self):
        repo, run_id = self._repo_ready_for_execute()
        runstore.update_metadata(repo, run_id, executor="HUMAN_REQUIRED", halted_human_required=True)

        def boom(*a, **k):
            raise AssertionError("HUMAN_REQUIREDなのにOpusが呼ばれた")
        claude_adapter.invoke = boom
        try:
            with self.assertRaises(SystemExit):
                self._execute(repo, run_id)
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    def test_execute_rejected_for_external_change(self):
        repo, run_id = self._repo_ready_for_execute()
        runstore.update_metadata(repo, run_id, external_change_detected=True)

        def boom(*a, **k):
            raise AssertionError("EXTERNAL_CHANGE_DETECTEDなのにOpusが呼ばれた")
        claude_adapter.invoke = boom
        try:
            with self.assertRaises(SystemExit):
                self._execute(repo, run_id)
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    # -- 4/18: cost guard（max_opus_calls_per_run） ---------------------------

    def test_execute_respects_cost_guard(self):
        repo, run_id = self._repo_ready_for_execute(max_opus_calls=1)
        meta = runstore.load_metadata(repo, run_id)
        meta["metrics"] = {"token_usage_by_call": [
            {"role": "escalation", "requested_model": "opus", "actual_models": ["claude-opus-5"],
             "cost_usd": 1.0, "input_tokens": 10, "output_tokens": 10,
             "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
        ]}
        runstore.save_metadata(repo, run_id, meta)

        def boom(*a, **k):
            raise AssertionError("cost guardで拒否されるはずがOpusが呼ばれた")
        claude_adapter.invoke = boom
        try:
            rc = self._execute(repo, run_id)
            self.assertEqual(rc, 1)
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    # -- 5/6: escalation modelはlocked policyから取得、config変更後も不変 -----

    def test_execute_uses_locked_escalation_model_regardless_of_config_change(self):
        repo, run_id = self._repo_ready_for_execute(test_cmd="true")
        with open(os.path.join(repo, config_mod.CONFIG_FILENAME), encoding="utf-8") as f:
            cfg = json.load(f)
        cfg["models"] = {"escalation": "fable"}  # changed AFTER the run's policy was locked
        with open(os.path.join(repo, config_mod.CONFIG_FILENAME), "w", encoding="utf-8") as f:
            json.dump(cfg, f)
        captured = self._fake_opus_invoke()
        try:
            self._execute(repo, run_id)
            self.assertEqual(captured["model"], "opus", "escalation targetはlock済みの値であるべき")
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    # -- 7/8/9: fresh invocation、会話全文非継承、compressed packet利用 --------

    def test_execute_invocation_is_recorded_as_fresh(self):
        repo, run_id = self._repo_ready_for_execute()
        self._fake_opus_invoke()
        try:
            self._execute(repo, run_id)
            meta = runstore.load_metadata(repo, run_id)
            transitions = meta["metrics"]["model_transitions"]
            self.assertEqual(transitions[-1]["invocation_mode"], "fresh")
            self.assertEqual(transitions[-1]["context_policy"], "compressed")
            self.assertFalse(transitions[-1]["full_context_reused"])
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    def test_execute_prompt_contains_compressed_packets_not_full_conversation(self):
        repo, run_id = self._repo_ready_for_execute()
        captured = self._fake_opus_invoke()
        try:
            self._execute(repo, run_id)
            prompt = captured["prompt"]
            self.assertIn("FIX_THE_BUG_MARKER", prompt)  # escalation_packet.md content made it through
            self.assertIn("--- AGENT-FLOW MODEL TRANSITION ---", prompt)  # transition packet too
            self.assertEqual(captured["role"], "escalation")
            # Nothing resembling a full prior conversation transcript is
            # constructed anywhere in this path -- the prompt is built only
            # from the two packet files plus a fixed instruction template.
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    # -- 10/11/12: requested_model/actual_models/Opus usage metrics ----------

    def test_execute_records_requested_and_actual_models(self):
        repo, run_id = self._repo_ready_for_execute()
        self._fake_opus_invoke(actual_models=("claude-opus-5",))
        try:
            self._execute(repo, run_id)
            meta = runstore.load_metadata(repo, run_id)
            records = meta["metrics"]["token_usage_by_call"]
            last = records[-1]
            self.assertEqual(last["role"], "escalation")
            self.assertEqual(last["requested_model"], "opus")
            self.assertEqual(last["actual_models"], ["claude-opus-5"])
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    def test_execute_updates_opus_usage_metrics(self):
        repo, run_id = self._repo_ready_for_execute()
        self._fake_opus_invoke()
        try:
            self._execute(repo, run_id)
            row = metrics_mod.collect_run(repo, run_id)
            self.assertEqual(row.get("opus_calls"), 1)
            self.assertGreater(row.get("opus_cost_usd"), 0)
            self.assertNotEqual(row.get("opus_elapsed_seconds"), metrics_mod.UNKNOWN)
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    # -- 13/14: test PASS/FAILによるESCALATION_RESOLVED/FAILED ---------------

    def test_execute_test_pass_resolves(self):
        repo, run_id = self._repo_ready_for_execute(test_cmd="true")
        self._fake_opus_invoke()
        try:
            rc = self._execute(repo, run_id)
            self.assertEqual(rc, 0)
            meta = runstore.load_metadata(repo, run_id)
            self.assertEqual(meta["final_status"], "ESCALATION_RESOLVED")
            self.assertIn("ESCALATION_RESOLVED", runstore.read_run_file(repo, run_id, "chatgpt_review_packet.md"))
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    def test_execute_test_fail_marks_failed(self):
        repo, run_id = self._repo_ready_for_execute(test_cmd="false")
        self._fake_opus_invoke()
        try:
            rc = self._execute(repo, run_id)
            self.assertEqual(rc, 1)
            meta = runstore.load_metadata(repo, run_id)
            self.assertEqual(meta["final_status"], "ESCALATION_FAILED")
            self.assertIn("ESCALATION_FAILED", runstore.read_run_file(repo, run_id, "chatgpt_review_packet.md"))
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    def test_execute_opus_cli_error_itself_marks_failed_without_running_tests(self):
        repo, run_id = self._repo_ready_for_execute(test_cmd="true")
        self._fake_opus_invoke(ok=False)
        try:
            rc = self._execute(repo, run_id)
            self.assertEqual(rc, 1)
            meta = runstore.load_metadata(repo, run_id)
            self.assertEqual(meta["final_status"], "ESCALATION_FAILED")
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    # -- 15: 失敗後、2回目のOpus呼び出しを自動実行しない -----------------------

    def test_execute_does_not_auto_retry_opus_after_failure(self):
        repo, run_id = self._repo_ready_for_execute(test_cmd="false", max_opus_calls=1)
        self._fake_opus_invoke()
        try:
            rc1 = self._execute(repo, run_id)
            self.assertEqual(rc1, 1)

            def boom(*a, **k):
                raise AssertionError("max_opus_calls_per_run=1のはずが2回目のOpusが呼ばれた")
            claude_adapter.invoke = boom
            rc2 = self._execute(repo, run_id)
            self.assertEqual(rc2, 1)
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    # -- 16/17: MODEL_MISMATCH / MIXED_USAGE audit ----------------------------

    def test_execute_flags_model_mismatch_when_opus_never_billed(self):
        repo, run_id = self._repo_ready_for_execute()
        self._fake_opus_invoke(actual_models=("claude-sonnet-5",))
        try:
            self._execute(repo, run_id)
            meta = runstore.load_metadata(repo, run_id)
            self.assertEqual(meta["model_usage_status_after_escalation"], model_audit.STATUS_MODEL_MISMATCH)
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    def test_execute_flags_mixed_usage_when_opus_plus_helper_model_billed(self):
        repo, run_id = self._repo_ready_for_execute()
        self._fake_opus_invoke(actual_models=("claude-opus-5", "claude-haiku-4-5-20251001"))
        try:
            self._execute(repo, run_id)
            meta = runstore.load_metadata(repo, run_id)
            self.assertEqual(meta["model_usage_status_after_escalation"], model_audit.STATUS_MIXED_USAGE)
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    # -- 23: 破壊的操作なし（claude_adapterのescalation role追加分含む） -------

    def test_claude_adapter_escalation_role_gets_no_extra_destructive_allowance(self):
        implement_scope = claude_adapter.resolve_tools("implement", "manual")
        escalation_scope = claude_adapter.resolve_tools("escalation", "manual")
        self.assertEqual(set(escalation_scope["disallowed"]), set(implement_scope["disallowed"]))
        for pattern in claude_adapter.DESTRUCTIVE_DISALLOW:
            self.assertIn(pattern, escalation_scope["disallowed"])


class TransientArtifactFingerprintTests(unittest.TestCase):
    """v0.6.1 hardening: an untracked test-tooling byproduct (e.g.
    __pycache__/*.pyc regenerated by running the configured test command)
    must never by itself cause EXTERNAL_CHANGE_DETECTED, while a tracked
    source modification or an unrecognized untracked file must still be
    caught -- this is the real 2026-09-12 E2E finding
    (__pycache__/calc.cpython-314.pyc falsely halted a real Opus run)."""

    def setUp(self):
        self.repo = make_fixture_repo()

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def _write(self, rel, content=""):
        path = os.path.join(self.repo, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)

    def test_untracked_pycache_creation_is_not_external_change(self):
        before = fingerprint.build_snapshot(self.repo)
        self._write("__pycache__/mod.cpython-314.pyc", "binary-ish-v1")
        after = fingerprint.build_snapshot(self.repo)
        drift = fingerprint.diff_snapshots(before, after)
        self.assertTrue(drift.is_clean)
        self.assertIn("__pycache__/mod.cpython-314.pyc", drift.transient_artifacts)

    def test_untracked_pycache_content_change_is_not_external_change(self):
        self._write("__pycache__/mod.cpython-314.pyc", "v1")
        before = fingerprint.build_snapshot(self.repo)
        self._write("__pycache__/mod.cpython-314.pyc", "v2 (recompiled)")
        after = fingerprint.build_snapshot(self.repo)
        drift = fingerprint.diff_snapshots(before, after)
        self.assertTrue(drift.is_clean)
        self.assertIn("__pycache__/mod.cpython-314.pyc", drift.transient_artifacts)

    def test_pytest_cache_and_loose_pyc_are_also_exempted_by_default(self):
        before = fingerprint.build_snapshot(self.repo)
        self._write(".pytest_cache/v/cache/lastfailed", "{}")
        self._write("tests/__pycache__/test_x.cpython-314.pyc", "x")
        self._write("standalone.pyc", "y")
        after = fingerprint.build_snapshot(self.repo)
        drift = fingerprint.diff_snapshots(before, after)
        self.assertTrue(drift.is_clean)
        self.assertEqual(len(drift.transient_artifacts), 3)

    def test_unknown_untracked_file_is_still_external_change(self):
        before = fingerprint.build_snapshot(self.repo)
        self._write("suspicious_new_file.py", "print('hi')\n")
        after = fingerprint.build_snapshot(self.repo)
        drift = fingerprint.diff_snapshots(before, after)
        self.assertFalse(drift.is_clean)
        self.assertIn("suspicious_new_file.py", drift.added)
        self.assertEqual(drift.transient_artifacts, [])

    def test_tracked_source_modification_is_still_external_change(self):
        # README.md is clean (matches HEAD) at the "before" snapshot, so
        # tampering it is a clean->dirty transition -- classified as
        # `added` (newly dirty), not `modified` (already-dirty-and-changed
        # further). Either way it must not be clean and must not be
        # misclassified as a transient artifact.
        before = fingerprint.build_snapshot(self.repo)
        self._write("README.md", "tampered\n")
        after = fingerprint.build_snapshot(self.repo)
        drift = fingerprint.diff_snapshots(before, after)
        self.assertFalse(drift.is_clean)
        self.assertIn("README.md", drift.added)
        self.assertNotIn("README.md", drift.transient_artifacts)

    def test_tracked_source_already_dirty_gets_further_modified_is_still_flagged(self):
        # This exercises the actual `modified` branch (dirty-at-before,
        # dirty-with-a-different-hash-at-after), distinct from the
        # clean->dirty `added` case above.
        self._write("README.md", "first uncommitted change\n")
        before = fingerprint.build_snapshot(self.repo)
        self._write("README.md", "second uncommitted change\n")
        after = fingerprint.build_snapshot(self.repo)
        drift = fingerprint.diff_snapshots(before, after)
        self.assertFalse(drift.is_clean)
        self.assertIn("README.md", drift.modified)
        self.assertNotIn("README.md", drift.transient_artifacts)

    def test_tracked_file_matching_transient_pattern_name_is_not_exempted(self):
        # A file matching a transient-artifact pattern that is nonetheless
        # git-tracked must never be exempted -- only UNTRACKED matches are
        # (the "do not casually ignore tracked source changes" requirement).
        self._write("weird.pyc", "tracked bytecode look-alike\n")
        subprocess.run(["git", "add", "weird.pyc"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "add weird.pyc"], cwd=self.repo, check=True)
        before = fingerprint.build_snapshot(self.repo)
        self._write("weird.pyc", "tampered\n")
        after = fingerprint.build_snapshot(self.repo)
        drift = fingerprint.diff_snapshots(before, after)
        self.assertFalse(drift.is_clean)
        self.assertIn("weird.pyc", drift.added)
        self.assertNotIn("weird.pyc", drift.transient_artifacts)

    def test_removed_path_matching_pattern_is_still_flagged(self):
        # Disappearance is never treated as an expected transient artifact,
        # even if the vanished path's name matches a pattern.
        self._write("__pycache__/mod.cpython-314.pyc", "present")
        before = fingerprint.build_snapshot(self.repo)
        os.remove(os.path.join(self.repo, "__pycache__", "mod.cpython-314.pyc"))
        after = fingerprint.build_snapshot(self.repo)
        drift = fingerprint.diff_snapshots(before, after)
        self.assertFalse(drift.is_clean)
        self.assertIn("__pycache__/mod.cpython-314.pyc", drift.removed)

    def test_custom_transient_patterns_are_project_configurable(self):
        before = fingerprint.build_snapshot(self.repo)
        self._write("build/output.tmp", "scratch\n")
        after = fingerprint.build_snapshot(self.repo)
        # Not covered by the built-in default -- still flagged.
        self.assertFalse(fingerprint.diff_snapshots(before, after).is_clean)
        # A project can widen the allowlist explicitly.
        drift = fingerprint.diff_snapshots(before, after, transient_patterns=("*.tmp",))
        self.assertTrue(drift.is_clean)

    def test_cli_transient_patterns_reads_project_config(self):
        default_config = config_mod.load_config(self.repo)
        self.assertEqual(
            cli._transient_patterns(default_config), fingerprint.DEFAULT_TRANSIENT_ARTIFACT_EXCLUDES,
        )
        with open(os.path.join(self.repo, config_mod.CONFIG_FILENAME), "w", encoding="utf-8") as f:
            json.dump({"fingerprint": {"transient_artifact_excludes": ["*.tmp"]}}, f)
        custom_config = config_mod.load_config(self.repo)
        self.assertEqual(cli._transient_patterns(custom_config), ("*.tmp",))

    def test_active_drift_check_ignores_test_generated_pycache(self):
        # Integration-level: the same guard cli.py actually uses around a
        # test run (_active_drift_check / _run_tests_with_drift_guard)
        # must not halt on a __pycache__ regenerated between before/after.
        run_id = runstore.create_run(self.repo, "pycacheドリフト確認")
        config = config_mod.load_config(self.repo)
        meta = runstore.load_metadata(self.repo, run_id)
        before = fingerprint.build_snapshot(self.repo, run_dir_rel=cli._run_dir_rel(run_id))
        self._write("__pycache__/mod.cpython-314.pyc", "generated by running the test command")
        rc = cli._active_drift_check(self.repo, run_id, config, meta, "test", before)
        self.assertIsNone(rc)
        meta_after = runstore.load_metadata(self.repo, run_id)
        self.assertEqual(meta_after.get("metrics", {}).get("transient_artifacts_ignored_count", 0), 1)
        self.assertFalse(meta_after.get("external_change_detected", False))


class TestAttemptSemanticsTests(unittest.TestCase):
    """v0.6.1: cli._record_test_attempt splits what v0.6's single
    transient_failure_observed flag conflated. The real 2026-09-12 E2E run
    had Opus genuinely fix calc.py (FAIL -> code change -> PASS) but v0.6
    recorded transient_failure_observed=true for it, which is wrong --
    that is a resolved failure, not flakiness."""

    def setUp(self):
        self.repo = make_fixture_repo()
        self.run_id = runstore.create_run(self.repo, "test-attempt-semantics確認")

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def _metrics(self):
        return runstore.load_metadata(self.repo, self.run_id).get("metrics", {})

    def test_same_code_state_fail_then_pass_is_transient(self):
        cli._record_test_attempt(self.repo, self.run_id, {"failed_bool": True, "failed": 1})
        # Nothing touches the working tree between attempts -- same code.
        cli._record_test_attempt(self.repo, self.run_id, {"failed_bool": False, "failed": 0})
        m = self._metrics()
        self.assertTrue(m["initial_failure_observed"])
        self.assertTrue(m["transient_failure_observed"])
        self.assertFalse(m["failure_resolved_by_change"])

    def test_code_change_between_fail_and_pass_is_not_transient(self):
        cli._record_test_attempt(self.repo, self.run_id, {"failed_bool": True, "failed": 1})
        with open(os.path.join(self.repo, "README.md"), "a", encoding="utf-8") as f:
            f.write("a real fix happened here\n")
        cli._record_test_attempt(self.repo, self.run_id, {"failed_bool": False, "failed": 0})
        m = self._metrics()
        self.assertTrue(m["initial_failure_observed"])
        self.assertFalse(m["transient_failure_observed"])
        self.assertTrue(m["failure_resolved_by_change"])

    def test_pass_then_pass_flags_nothing(self):
        cli._record_test_attempt(self.repo, self.run_id, {"failed_bool": False, "failed": 0})
        cli._record_test_attempt(self.repo, self.run_id, {"failed_bool": False, "failed": 0})
        m = self._metrics()
        self.assertFalse(m["initial_failure_observed"])
        self.assertFalse(m["transient_failure_observed"])
        self.assertFalse(m["failure_resolved_by_change"])

    def test_first_attempt_failure_is_recorded_even_if_never_resolved(self):
        cli._record_test_attempt(self.repo, self.run_id, {"failed_bool": True, "failed": 1})
        m = self._metrics()
        self.assertTrue(m["initial_failure_observed"])
        self.assertFalse(m["transient_failure_observed"])
        self.assertFalse(m["failure_resolved_by_change"])

    def test_initial_failure_stays_true_even_after_a_later_resolution(self):
        cli._record_test_attempt(self.repo, self.run_id, {"failed_bool": True, "failed": 1})
        with open(os.path.join(self.repo, "README.md"), "a", encoding="utf-8") as f:
            f.write("fix\n")
        cli._record_test_attempt(self.repo, self.run_id, {"failed_bool": False, "failed": 0})
        m = self._metrics()
        self.assertTrue(m["initial_failure_observed"])  # never cleared


class HumanInterventionMetricsTests(unittest.TestCase):
    """v0.6.1: human_required_count (a blocking HUMAN_REQUIRED halt) and
    human_approval_count (an explicit sign-off act -- a y/N gate answered
    "y", or a human running `agent-flow escalate`) are independent
    counters; neither implies the other, and human_total_interventions is
    their sum (plus the pre-existing human_intervention_count sources)."""

    def _repo_ready_for_escalate_approval(self):
        repo = make_fixture_repo()
        run_id = runstore.create_run(repo, "approval確認")
        cli._lock_model_policy(repo, run_id, config_mod.load_config(repo), None)
        runstore.update_metadata(repo, run_id, escalation=escalation.build_escalation_state(
            candidate=True, from_model="sonnet", to_model="opus",
            reason="2回のSonnet修正後もテスト失敗", sonnet_attempts=2,
        ))
        runstore.write_run_file(
            repo, run_id, "escalation_packet.md",
            "--- AGENT-FLOW ESCALATION PACKET ---\nrun: x\n--- END AGENT-FLOW ESCALATION PACKET ---\n",
        )
        runstore.write_run_file(
            repo, run_id, "model_transition_packet.md",
            "--- AGENT-FLOW MODEL TRANSITION ---\nrun: x\n--- END AGENT-FLOW MODEL TRANSITION ---\n",
        )
        return repo, run_id

    def test_escalate_approval_bumps_approval_not_required(self):
        repo, run_id = self._repo_ready_for_escalate_approval()
        old_cwd = os.getcwd()
        os.chdir(repo)
        try:
            rc = cli.cmd_escalate(argparse.Namespace(run_id=run_id, model=None, execute=False))
        finally:
            os.chdir(old_cwd)
        try:
            self.assertEqual(rc, 0)
            meta = runstore.load_metadata(repo, run_id)
            self.assertEqual(meta["metrics"].get("human_approval_count", 0), 1)
            self.assertEqual(meta["metrics"].get("human_required_count", 0), 0)
            self.assertFalse(meta.get("halted_human_required", False))
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    def test_human_required_bumps_required_not_approval(self):
        repo = make_preflight_repo(test_cmd="true")
        run_id = runstore.create_run(repo, "human-required確認")
        old_cwd = os.getcwd()
        os.chdir(repo)
        try:
            config = config_mod.load_config(repo)
            meta = runstore.load_metadata(repo, run_id)
            plan_text = "# Claude Plan\n\n## 実行者\nHUMAN_REQUIRED\n\n## 仕様上の不明点\nテスト\n"
            cli._handle_human_required(repo, run_id, config, meta, plan_text)
        finally:
            os.chdir(old_cwd)
        try:
            meta = runstore.load_metadata(repo, run_id)
            self.assertEqual(meta["metrics"].get("human_required_count", 0), 1)
            self.assertEqual(meta["metrics"].get("human_approval_count", 0), 0)
            self.assertTrue(meta.get("halted_human_required"))
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    def test_human_total_interventions_sums_required_and_approval(self):
        repo, run_id = self._repo_ready_for_escalate_approval()
        old_cwd = os.getcwd()
        os.chdir(repo)
        try:
            cli.cmd_escalate(argparse.Namespace(run_id=run_id, model=None, execute=False))
        finally:
            os.chdir(old_cwd)
        try:
            row = metrics_mod.collect_run(repo, run_id)
            self.assertEqual(row.get("human_approval_count"), 1)
            self.assertGreaterEqual(row.get("human_total_interventions"), 1)
        finally:
            shutil.rmtree(repo, ignore_errors=True)


class RealE2ERegressionFixtureTests(unittest.TestCase):
    """Regression fixture pinning the real Opus E2E run performed on
    2026-09-12 (disposable repo agent-flow-e2e-v06, run
    2026-09-12_030829_fix-apply-discount-percentage-bug, agent-flow
    commit 46212205905c1cb494d8dbcbdd1ded93629dfb3b / 4621220):

      opus_calls=1, requested=opus,
      actual=[claude-opus-5, claude-haiku-4-5-20251001] (MIXED_USAGE),
      cost=$0.3802825, only calc.py changed,
      tests before=1 passed/2 failed, tests after=3 passed/0 failed.

    claude_adapter.invoke is monkeypatched to return exactly these
    real, historically-observed numbers -- this test calls no real AI and
    incurs no cost; it only pins that today's classification/metrics code
    still reproduces the real historical result. (The real run's
    finalization step separately hit EXTERNAL_CHANGE_DETECTED due to an
    untracked __pycache__ artifact in that disposable repo -- covered by
    TransientArtifactFingerprintTests instead, since that repo lacked a
    .gitignore; the fixture here uses `true` as the test command, as the
    other Managed Escalation fixtures do, so it is not re-triggered.)"""

    def setUp(self):
        self.original_invoke = claude_adapter.invoke

    def tearDown(self):
        claude_adapter.invoke = self.original_invoke

    def test_reproduces_2026_09_12_real_opus_e2e_result(self):
        repo = make_fixture_repo()
        run_id = runstore.create_run(repo, "fix-apply-discount-percentage-bug")
        cli._lock_model_policy(repo, run_id, config_mod.load_config(repo), None)
        runstore.update_metadata(repo, run_id, escalation=escalation.build_escalation_state(
            candidate=True, from_model="sonnet", to_model="opus",
            reason="2回のSonnet修正後もテストが失敗しています（2）", sonnet_attempts=2,
        ))
        runstore.write_run_file(
            repo, run_id, "escalation_packet.md",
            "--- AGENT-FLOW ESCALATION PACKET ---\nrun: x\ntask_for_opus:\n"
            "fix apply_discount\n--- END AGENT-FLOW ESCALATION PACKET ---\n",
        )
        runstore.write_run_file(
            repo, run_id, "model_transition_packet.md",
            "--- AGENT-FLOW MODEL TRANSITION ---\nrun: x\n--- END AGENT-FLOW MODEL TRANSITION ---\n",
        )
        with open(os.path.join(repo, config_mod.CONFIG_FILENAME), "w", encoding="utf-8") as f:
            json.dump({"commands": {"test": "true"}, "budget": {"max_opus_calls_per_run": 1}}, f)

        def fake_invoke_matching_real_e2e(
            *, role, prompt, repo_root, log_path, model=None, timeout=None, profile="manual", config=None,
        ):
            with open(os.path.join(repo_root, "calc.py"), "w", encoding="utf-8") as f:
                f.write("def apply_discount(price, pct):\n    return price - price * pct / 100\n")
            pj = {
                "total_cost_usd": 0.3802825,
                "usage": {
                    "input_tokens": 11, "output_tokens": 3188,
                    "cache_read_input_tokens": 108259, "cache_creation_input_tokens": 24427,
                },
                "modelUsage": {"claude-opus-5": {}, "claude-haiku-4-5-20251001": {}},
            }
            result = type("R", (), {"ok": True, "exit_code": 0})()
            return type("I", (), {"result": result, "parsed_json": pj})()

        claude_adapter.invoke = fake_invoke_matching_real_e2e
        old_cwd = os.getcwd()
        os.chdir(repo)
        try:
            rc = cli.cmd_escalate(argparse.Namespace(run_id=run_id, model=None, execute=True))
        finally:
            os.chdir(old_cwd)

        try:
            self.assertEqual(rc, 0)
            row = metrics_mod.collect_run(repo, run_id)
            self.assertEqual(row.get("opus_calls"), 1)
            self.assertEqual(row.get("requested_models"), "opus")
            observed = row.get("observed_models") or ""
            self.assertIn("claude-opus-5", observed)
            self.assertIn("claude-haiku-4-5-20251001", observed)
            self.assertEqual(row.get("model_usage_status"), model_audit.STATUS_MIXED_USAGE)
            self.assertAlmostEqual(row.get("opus_cost_usd"), 0.3802825)
            meta = runstore.load_metadata(repo, run_id)
            self.assertEqual(meta["final_status"], "ESCALATION_RESOLVED")
            with open(os.path.join(repo, "calc.py"), encoding="utf-8") as f:
                self.assertIn("price * pct / 100", f.read())
        finally:
            shutil.rmtree(repo, ignore_errors=True)


class ReconcileTests(unittest.TestCase):
    """v0.6.2: `agent-flow reconcile <RUN_ID>` finalizes a run whose Opus
    invocation already succeeded and whose post-invocation tests already
    passed, but which got stuck at a non-final status (the real
    2026-09-12 run's EXTERNAL_CHANGE_DETECTED false positive from
    __pycache__, separately fixed at the classification level by v0.6.1)
    -- entirely without calling any AI. claude_adapter.invoke is
    monkeypatched to fail the test immediately if called at all."""

    def setUp(self):
        self.original_invoke = claude_adapter.invoke
        claude_adapter.invoke = self._boom
        self.repo = None

    def tearDown(self):
        claude_adapter.invoke = self.original_invoke
        if self.repo:
            shutil.rmtree(self.repo, ignore_errors=True)

    @staticmethod
    def _boom(*args, **kwargs):
        raise AssertionError("reconcile must never call claude_adapter.invoke")

    def _stuck_repo(self, *, test_cmd="python3 -m unittest discover -s tests -v"):
        """Reproduces the exact shape of the real 2026-09-12 run after
        Opus fixed calc.py but before the (now separately fixed)
        __pycache__ false positive halted finalization: calc.py already
        correctly fixed, tests_after_escalation already recorded as
        passing, escalation.executed=True, final_status not yet
        RESOLVED/FAILED, and a halt_snapshot.json pinned to the moment of
        the halt (including the untracked __pycache__ artifact that
        falsely triggered it)."""
        repo = make_fixture_repo()
        os.makedirs(os.path.join(repo, "tests"), exist_ok=True)
        with open(os.path.join(repo, "calc.py"), "w", encoding="utf-8") as f:
            f.write("def apply_discount(price, pct):\n    return price - price * pct / 100\n")
        with open(os.path.join(repo, "tests", "test_calc.py"), "w", encoding="utf-8") as f:
            f.write(
                "import os, sys, unittest\n"
                "sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))\n"
                "from calc import apply_discount\n"
                "class T(unittest.TestCase):\n"
                "    def test_ten_pct(self):\n"
                "        self.assertEqual(apply_discount(200, 10), 180)\n"
            )
        with open(os.path.join(repo, config_mod.CONFIG_FILENAME), "w", encoding="utf-8") as f:
            json.dump({"commands": {"test": test_cmd}, "budget": {"max_opus_calls_per_run": 1}}, f)

        run_id = runstore.create_run(repo, "fix-apply-discount-percentage-bug")
        cli._lock_model_policy(repo, run_id, config_mod.load_config(repo), None)
        runstore.update_metadata(
            repo, run_id,
            escalation=escalation.build_escalation_state(
                candidate=True, from_model="sonnet", to_model="opus",
                reason="2回のSonnet修正後もテストが失敗しています（2）", sonnet_attempts=2,
            ),
            final_status="ESCALATION_READY",
            tests_after_escalation="総数 1 / 成功 1 / 失敗 0",
            tests_after_escalation_counts={"total": 1, "passed": 1, "failed": 0, "failed_bool": False, "exit_code": 0},
            external_change_detected=True, external_change_phase="test", external_change_moment="during",
        )
        meta = runstore.load_metadata(repo, run_id)
        meta["escalation"] = {**meta["escalation"], "approved": True, "executed": True, "invocation_mode": "fresh"}
        meta.setdefault("metrics", {})
        meta["metrics"]["token_usage_by_call"] = [{
            "role": "escalation", "requested_model": "opus",
            "actual_models": ["claude-opus-5", "claude-haiku-4-5-20251001"],
            "cost_usd": 0.3802825, "input_tokens": 11, "output_tokens": 3188,
            "cache_read_input_tokens": 108259, "cache_creation_input_tokens": 24427,
        }]
        meta["metrics"]["opus_invocation_count"] = 1
        runstore.save_metadata(repo, run_id, meta)

        # The state at the moment of the (since-fixed) halt: calc.py
        # already fixed, plus the untracked __pycache__ artifact that
        # falsely triggered EXTERNAL_CHANGE_DETECTED pre-v0.6.1.
        os.makedirs(os.path.join(repo, "__pycache__"), exist_ok=True)
        with open(os.path.join(repo, "__pycache__", "calc.cpython-314.pyc"), "w", encoding="utf-8") as f:
            f.write("compiled")
        halt_snapshot = fingerprint.build_snapshot(repo, run_dir_rel=cli._run_dir_rel(run_id))
        runstore.write_run_file(
            repo, run_id, "halt_snapshot.json",
            json.dumps(halt_snapshot, ensure_ascii=False, indent=2, sort_keys=True),
        )
        self.repo = repo
        return repo, run_id

    def _reconcile(self, repo, run_id):
        old_cwd = os.getcwd()
        os.chdir(repo)
        try:
            return cli.cmd_reconcile(argparse.Namespace(run_id=run_id))
        finally:
            os.chdir(old_cwd)

    def test_reconcile_resolves_the_real_e2e_stuck_run(self):
        repo, run_id = self._stuck_repo()
        rc = self._reconcile(repo, run_id)
        self.assertEqual(rc, 0)
        meta = runstore.load_metadata(repo, run_id)
        self.assertEqual(meta["final_status"], "ESCALATION_RESOLVED")
        self.assertFalse(meta.get("external_change_detected"))
        self.assertTrue(meta.get("external_change_reconciled"))
        m = meta["metrics"]
        self.assertEqual(m.get("reconcile_count"), 1)
        self.assertEqual(m.get("reconcile_result"), "ESCALATION_RESOLVED")
        self.assertEqual(m.get("additional_ai_calls"), 0)
        self.assertEqual(m.get("additional_ai_cost"), 0)
        self.assertIn("成功", m.get("reconcile_tests", ""))
        self.assertNotEqual(m.get("reconcile_elapsed"), metrics_mod.UNKNOWN)
        # Original Opus usage is untouched by reconcile.
        self.assertEqual(m.get("opus_invocation_count"), 1)
        self.assertEqual(len(m.get("token_usage_by_call", [])), 1)
        review = runstore.read_run_file(repo, run_id, "chatgpt_review_packet.md")
        self.assertIn("ESCALATION_RESOLVED", review)

    def test_reconcile_rejects_genuine_external_change_since_halt(self):
        repo, run_id = self._stuck_repo()
        # A real, unexplained change appearing *after* the halt -- not
        # present in halt_snapshot.json, not a transient pattern.
        with open(os.path.join(repo, "unexpected_new_file.py"), "w", encoding="utf-8") as f:
            f.write("# who wrote this?\n")
        rc = self._reconcile(repo, run_id)
        self.assertNotEqual(rc, 0)
        meta = runstore.load_metadata(repo, run_id)
        self.assertNotEqual(meta["final_status"], "ESCALATION_RESOLVED")
        self.assertEqual(meta["metrics"].get("reconcile_result"), "REJECTED_EXTERNAL_CHANGE")
        self.assertEqual(meta["metrics"].get("additional_ai_calls"), 0)
        self.assertEqual(meta["metrics"].get("additional_ai_cost"), 0)

    def test_reconcile_rejects_when_tests_currently_fail(self):
        repo, run_id = self._stuck_repo()
        # Break the fix after the fact -- current reality no longer passes,
        # even though it did at halt time.
        with open(os.path.join(repo, "calc.py"), "w", encoding="utf-8") as f:
            f.write("def apply_discount(price, pct):\n    return price - pct\n")
        # Keep halt_snapshot.json consistent with this new state so step 1
        # (the "anything change since halt" check) passes and step 2 (the
        # actual test re-run) is what rejects -- this test is specifically
        # about the "tests FAIL -> reject" path, not the drift-check path.
        halt_snapshot = fingerprint.build_snapshot(repo, run_dir_rel=cli._run_dir_rel(run_id))
        runstore.write_run_file(
            repo, run_id, "halt_snapshot.json",
            json.dumps(halt_snapshot, ensure_ascii=False, indent=2, sort_keys=True),
        )
        rc = self._reconcile(repo, run_id)
        self.assertNotEqual(rc, 0)
        meta = runstore.load_metadata(repo, run_id)
        self.assertNotEqual(meta["final_status"], "ESCALATION_RESOLVED")
        self.assertEqual(meta["metrics"].get("reconcile_result"), "REJECTED_TESTS_FAILED")
        self.assertEqual(meta["metrics"].get("additional_ai_calls"), 0)
        self.assertEqual(meta["metrics"].get("additional_ai_cost"), 0)

    def test_reconcile_never_resolves_human_required(self):
        repo, run_id = self._stuck_repo()
        runstore.update_metadata(repo, run_id, executor="HUMAN_REQUIRED", halted_human_required=True)
        old_cwd = os.getcwd()
        os.chdir(repo)
        try:
            with self.assertRaises(SystemExit):
                cli.cmd_reconcile(argparse.Namespace(run_id=run_id))
        finally:
            os.chdir(old_cwd)
        meta = runstore.load_metadata(repo, run_id)
        self.assertNotEqual(meta.get("final_status"), "ESCALATION_RESOLVED")

    def test_reconcile_never_resolves_reverted_changes(self):
        repo, run_id = self._stuck_repo()
        runstore.update_metadata(repo, run_id, reverted_changes_detected=True)
        old_cwd = os.getcwd()
        os.chdir(repo)
        try:
            with self.assertRaises(SystemExit):
                cli.cmd_reconcile(argparse.Namespace(run_id=run_id))
        finally:
            os.chdir(old_cwd)

    def test_reconcile_requires_ai_invocation_already_executed(self):
        repo = make_fixture_repo()
        run_id = runstore.create_run(repo, "未実行確認")
        old_cwd = os.getcwd()
        os.chdir(repo)
        try:
            with self.assertRaises(SystemExit):
                cli.cmd_reconcile(argparse.Namespace(run_id=run_id))
        finally:
            os.chdir(old_cwd)
            shutil.rmtree(repo, ignore_errors=True)

    def test_reconcile_is_a_noop_when_already_finalized(self):
        repo, run_id = self._stuck_repo()
        runstore.update_metadata(repo, run_id, final_status="ESCALATION_RESOLVED")
        rc = self._reconcile(repo, run_id)
        self.assertEqual(rc, 0)
        # A no-op return must not fabricate reconcile bookkeeping either.
        meta = runstore.load_metadata(repo, run_id)
        self.assertNotIn("reconcile_count", meta.get("metrics", {}))

    def test_reconcile_does_not_change_opus_usage_or_budget_accounting(self):
        repo, run_id = self._stuck_repo()
        rc = self._reconcile(repo, run_id)
        self.assertEqual(rc, 0)
        row = metrics_mod.collect_run(repo, run_id)
        self.assertEqual(row.get("opus_calls"), 1)  # unchanged by reconcile
        self.assertAlmostEqual(row.get("opus_cost_usd"), 0.3802825)  # unchanged
        self.assertEqual(row.get("additional_ai_calls"), 0)
        self.assertEqual(row.get("additional_ai_cost"), 0)

    def test_reconcile_extends_v061_test_attempt_bookkeeping_without_corrupting_it(self):
        repo, run_id = self._stuck_repo()
        before_attempts = runstore.load_metadata(repo, run_id)["metrics"].get("test_attempts", 0)
        rc = self._reconcile(repo, run_id)
        self.assertEqual(rc, 0)
        m = runstore.load_metadata(repo, run_id)["metrics"]
        self.assertEqual(m.get("test_attempts", 0), before_attempts + 1)
        self.assertEqual(m.get("final_test_result"), "OK")
        self.assertFalse(m.get("transient_failure_observed"))

    def test_reconcile_falls_back_to_baseline_when_no_halt_snapshot_exists(self):
        # A run reconcile is not really meant for (no halt_snapshot.json)
        # must still work via the older baseline_NNN.json mechanism rather
        # than skipping the drift check outright.
        repo, run_id = self._stuck_repo()
        os.remove(runstore.run_path(repo, run_id, "halt_snapshot.json"))
        runstore.save_baseline_snapshot(repo, run_id, fingerprint.build_snapshot(repo, run_dir_rel=cli._run_dir_rel(run_id)))
        rc = self._reconcile(repo, run_id)
        self.assertEqual(rc, 0)


class LocalPreprocessorQaIntegrationTests(unittest.TestCase):
    """v0.8.5 Task A: the opt-in bridge from the real QA/test-failure path
    (cli._maybe_preprocess_failed_test_log, called from the same 4 sites
    _record_test_attempt already is) into the Local Preprocessor. Default
    behavior (flag off) must be provably unchanged; a preprocessing
    failure must never affect the calling phase's own result."""

    def setUp(self):
        self.repo = make_fixture_repo()
        self.run_id = runstore.create_run(self.repo, "preprocess-log qa統合確認")
        runstore.write_run_file(
            self.repo, self.run_id, "tests.log",
            "test_a ... ok\ntest_b ... FAIL\nAssertionError: 1 != 2\n",
        )

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def _artifact_path(self):
        return runstore.run_path(self.repo, self.run_id, "preprocessed_log.json")

    def test_default_off_never_writes_an_artifact_even_on_failure(self):
        counts = {"failed_bool": True, "failed": 1}
        cli._maybe_preprocess_failed_test_log(self.repo, self.run_id, config_mod.DEFAULT_CONFIG, counts)
        self.assertFalse(os.path.exists(self._artifact_path()))
        meta = runstore.load_metadata(self.repo, self.run_id)
        self.assertNotIn("preprocess_log_auto_run_error", meta)

    def test_enabled_but_test_passed_does_not_write_an_artifact(self):
        config = {"local_preprocessor": {"auto_run_on_qa_failure": True}}
        counts = {"failed_bool": False, "failed": 0}
        cli._maybe_preprocess_failed_test_log(self.repo, self.run_id, config, counts)
        self.assertFalse(os.path.exists(self._artifact_path()))

    def test_enabled_and_failed_writes_a_structured_artifact_with_evidence(self):
        config = {"local_preprocessor": {"auto_run_on_qa_failure": True}}
        counts = {"failed_bool": True, "failed": 1}
        cli._maybe_preprocess_failed_test_log(self.repo, self.run_id, config, counts)
        self.assertTrue(os.path.exists(self._artifact_path()))
        with open(self._artifact_path(), encoding="utf-8") as f:
            data = json.load(f)
        self.assertGreater(len(data["findings"]), 0)
        # Evidence must reference the original log, not just a bare claim.
        self.assertEqual(data["findings"][0]["evidence"][0]["file"], "tests.log")
        self.assertEqual(data["source"], "deterministic")  # no enhancement configured

    def test_no_counts_is_a_safe_no_op(self):
        config = {"local_preprocessor": {"auto_run_on_qa_failure": True}}
        cli._maybe_preprocess_failed_test_log(self.repo, self.run_id, config, None)
        self.assertFalse(os.path.exists(self._artifact_path()))

    def test_preprocessing_failure_is_swallowed_and_recorded_not_raised(self):
        config = {"local_preprocessor": {"auto_run_on_qa_failure": True, "limits": "not-a-dict-on-purpose"}}
        counts = {"failed_bool": True, "failed": 1}
        # Must not raise despite the malformed config -- this is exactly
        # the "a bug in preprocessing must never fail the calling phase"
        # requirement.
        cli._maybe_preprocess_failed_test_log(self.repo, self.run_id, config, counts)
        meta = runstore.load_metadata(self.repo, self.run_id)
        self.assertIn("preprocess_log_auto_run_error", meta)

    def test_missing_log_file_is_a_safe_no_op(self):
        run_id2 = runstore.create_run(self.repo, "ログ無し")
        config = {"local_preprocessor": {"auto_run_on_qa_failure": True}}
        counts = {"failed_bool": True, "failed": 1}
        cli._maybe_preprocess_failed_test_log(self.repo, run_id2, config, counts)
        self.assertFalse(os.path.exists(runstore.run_path(self.repo, run_id2, "preprocessed_log.json")))

    def test_real_cmd_reconcile_call_site_invokes_the_bridge_on_failure(self):
        # End-to-end through an actual call site (not just the isolated
        # function above): reuses ReconcileTests' own fixture (a run
        # stuck exactly like the real 2026-09-12 case), then breaks the
        # fix the same way test_reconcile_rejects_when_tests_currently_fail
        # does, so reconcile's fresh test re-run genuinely fails. With
        # auto_run_on_qa_failure enabled, preprocessed_log.json must
        # appear alongside reconcile's normal (rejected) result -- proving
        # the wiring at cli.py's real call site, not just the isolated
        # function tested above.
        rt = ReconcileTests()
        rt.setUp()
        try:
            repo, run_id = rt._stuck_repo()
            with open(os.path.join(repo, "calc.py"), "w", encoding="utf-8") as f:
                f.write("def apply_discount(price, pct):\n    return price - pct\n")
            with open(os.path.join(repo, config_mod.CONFIG_FILENAME), "r", encoding="utf-8") as f:
                raw_config = json.load(f)
            raw_config["local_preprocessor"] = {"auto_run_on_qa_failure": True}
            with open(os.path.join(repo, config_mod.CONFIG_FILENAME), "w", encoding="utf-8") as f:
                json.dump(raw_config, f)
            # Rebuild halt_snapshot.json AFTER both edits above, matching
            # test_reconcile_rejects_when_tests_currently_fail's rationale:
            # keep the "anything changed since halt" check clean so the
            # actual test re-run is what rejects, not stale drift.
            halt_snapshot = fingerprint.build_snapshot(repo, run_dir_rel=cli._run_dir_rel(run_id))
            runstore.write_run_file(
                repo, run_id, "halt_snapshot.json",
                json.dumps(halt_snapshot, ensure_ascii=False, indent=2, sort_keys=True),
            )

            rc = rt._reconcile(repo, run_id)

            self.assertNotEqual(rc, 0)  # reconcile still correctly rejects on test failure
            meta = runstore.load_metadata(repo, run_id)
            self.assertEqual(meta["metrics"].get("reconcile_result"), "REJECTED_TESTS_FAILED")
            self.assertTrue(os.path.exists(runstore.run_path(repo, run_id, "preprocessed_log.json")))
        finally:
            rt.tearDown()


class ProviderQuotaPauseResumeTests(unittest.TestCase):
    """v0.12 end-to-end: a real PROVIDER_QUOTA_EXHAUSTED-shaped failure
    during `cmd_run` either falls back to the other provider once (safe
    cases) or PAUSEs the run (HIGH risk / excluded states) -- never an
    immediate "just try the other AI" regardless of context, and never
    more than one fallback per run."""

    def setUp(self):
        self.orig_claude_invoke = claude_adapter.invoke
        self.orig_codex_invoke = codex_adapter.invoke
        self.orig_codex_available = codex_adapter.is_available
        self.claude_calls: list = []
        self.codex_calls: list = []

    def tearDown(self):
        claude_adapter.invoke = self.orig_claude_invoke
        codex_adapter.invoke = self.orig_codex_invoke
        codex_adapter.is_available = self.orig_codex_available

    def _install_codex_quota_exhausted_fake(self):
        calls = self.codex_calls

        def fake_invoke(*, prompt, repo_root, log_path, last_message_path, sandbox="workspace-write",
                        approval="never", model=None, reasoning_effort=None, timeout=None):
            calls.append("implement")
            result = type("R", (), {
                "ok": False, "exit_code": 1, "stdout": "",
                "stderr": "Error: you have exceeded your usage limit for this account", "error": None,
            })()
            return type("Inv", (), {"result": result, "last_message": None, "parsed_usage": None})()

        codex_adapter.invoke = fake_invoke
        codex_adapter.is_available = lambda: True

    def _install_claude_success_fake(self):
        calls = self.claude_calls

        def fake_invoke(*, role, prompt, repo_root, log_path, model=None, timeout=None, profile="manual", config=None):
            calls.append(role)
            run_id = runstore.get_current(repo_root)
            with open(os.path.join(repo_root, "app.py"), "a", encoding="utf-8") as f:
                f.write("\ndef subtract(a, b):\n    return a - b\n")
            runstore.write_run_file(repo_root, run_id, "post_codex.md", "実行者: CLAUDE\n実装しました。\n")
            result = type("R", (), {"ok": True, "exit_code": 0})()
            return type("I", (), {"result": result, "parsed_json": None})()

        claude_adapter.invoke = fake_invoke

    def _run(self, repo, packet_text):
        old_cwd = os.getcwd()
        os.chdir(repo)
        try:
            with open(os.path.join(repo, "req.md"), "w", encoding="utf-8") as f:
                f.write(packet_text)
            return cli.cmd_run(argparse.Namespace(
                request=None, file="req.md", clipboard=False, auto=True, stop_after_plan=False,
                no_codex=False, claude_only=False, claude=False, dry_run=False, model=None, mode=None,
            ))
        finally:
            os.chdir(old_cwd)

    def test_low_risk_codex_quota_exhaustion_falls_back_to_claude_and_completes(self):
        repo = _routing_repo(fast_path="auto")
        self._install_codex_quota_exhausted_fake()
        self._install_claude_success_fake()
        try:
            rc = self._run(repo, LOW_RISK_PACKET)
            run_id = runstore.get_current(repo)
            meta = runstore.load_metadata(repo, run_id)
            self.assertEqual(rc, 0)
            self.assertEqual(self.codex_calls, ["implement"])
            self.assertEqual(self.claude_calls, ["implement"])
            self.assertEqual(meta["executor"], "CLAUDE")
            self.assertEqual(meta.get("provider_fallback_count"), 1)
            fallbacks = meta.get("metrics", {}).get("provider_fallbacks", [])
            self.assertEqual(len(fallbacks), 1)
            self.assertEqual(fallbacks[0]["from_provider"], "codex")
            self.assertEqual(fallbacks[0]["to_provider"], "claude")
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    def test_high_risk_codex_quota_exhaustion_pauses_instead_of_falling_back(self):
        # HIGH risk's human-approval gate (cmd_run's high_gate mode) always
        # stops non-interactively before implement is ever reached -- that
        # gate is pre-existing/unrelated behavior, so this test invokes
        # cmd_implement directly (as the existing
        # test_failed_codex_implement_invocation_is_not_reported_as_completed
        # test already does for the same reason) to reach the actual
        # decision under test: a HIGH-risk quota-exhaustion PAUSEs, never
        # silently falls back to Claude.
        repo = _routing_repo(fast_path="auto")
        old_cwd = os.getcwd()
        os.chdir(repo)
        try:
            self.assertEqual(cli.cmd_new(argparse.Namespace(request=HIGH_RISK_PACKET, file=None, clipboard=False, model=None)), 0)
            run_id = runstore.get_current(repo)
            runstore.update_metadata(repo, run_id, executor="CODEX", preflight_risk=preflight.RISK_HIGH, mode="fast")
            runstore.mark_step(repo, run_id, "plan", "skipped_fast_path")

            self._install_codex_quota_exhausted_fake()

            def boom_claude(*args, **kwargs):
                raise AssertionError("HIGH risk quota exhaustion must PAUSE, never silently fall back to Claude")
            claude_adapter.invoke = boom_claude

            rc = cli.cmd_implement(argparse.Namespace(run=run_id, dry_run=False, model=None, no_codex=False, claude_only=False))
            meta = runstore.load_metadata(repo, run_id)
            self.assertEqual(rc, cli.PAUSED_EXIT_CODE)
            self.assertEqual(meta["time_control"]["state"], "PAUSED")
            self.assertIn("HIGH", meta["time_control"]["pause_reason"])
        finally:
            os.chdir(old_cwd)
            shutil.rmtree(repo, ignore_errors=True)

    def test_a_second_capacity_failure_after_one_fallback_pauses_not_ping_pongs(self):
        # codex exhausted -> fallback to claude -> claude *also* fails
        # with a capacity-shaped error -> must PAUSE, never bounce back
        # to codex a second time.
        repo = _routing_repo(fast_path="auto")
        self._install_codex_quota_exhausted_fake()

        def claude_also_exhausted(*, role, prompt, repo_root, log_path, model=None, timeout=None, profile="manual", config=None):
            self.claude_calls.append(role)
            result = type("R", (), {"ok": False, "exit_code": 1})()
            result.stdout, result.stderr, result.error = "", "rate_limit_error: please retry later", None
            return type("I", (), {"result": result, "parsed_json": None})()

        claude_adapter.invoke = claude_also_exhausted
        try:
            rc = self._run(repo, LOW_RISK_PACKET)
            run_id = runstore.get_current(repo)
            meta = runstore.load_metadata(repo, run_id)
            self.assertEqual(rc, cli.PAUSED_EXIT_CODE)
            self.assertEqual(meta["time_control"]["state"], "PAUSED")
            self.assertEqual(meta.get("provider_fallback_count"), 1)  # never incremented a 2nd time
            self.assertEqual(sorted(meta.get("provider_exhausted", [])), ["claude", "codex"])
        finally:
            shutil.rmtree(repo, ignore_errors=True)


class ManualPauseContinueTests(unittest.TestCase):
    """cmd_pause / cmd_continue: operational manual control, and the
    external-change safety check on resume (reusing _idle_drift_check
    exactly as any other phase transition already does)."""

    def setUp(self):
        self.repo = _routing_repo(fast_path="auto")
        old_cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            self.assertEqual(cli.cmd_new(argparse.Namespace(request=LOW_RISK_PACKET, file=None, clipboard=False, model=None)), 0)
            self.run_id = runstore.get_current(self.repo)
        finally:
            os.chdir(old_cwd)

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def test_pause_then_continue_with_no_external_change_resumes_cleanly(self):
        old_cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            rc = cli.cmd_pause(argparse.Namespace(run=self.run_id, reason="test pause"))
            self.assertEqual(rc, 0)
            meta = runstore.load_metadata(self.repo, self.run_id)
            self.assertEqual(meta["time_control"]["state"], "PAUSED")
            self.assertEqual(meta["time_control"]["pause_reason"], "test pause")

            rc = cli.cmd_continue(argparse.Namespace(run=self.run_id))
            self.assertEqual(rc, 0)
            meta = runstore.load_metadata(self.repo, self.run_id)
            self.assertEqual(meta["time_control"]["state"], "RUNNING")
            self.assertIsNone(meta["time_control"]["pause_reason"])
        finally:
            os.chdir(old_cwd)

    def test_continuing_a_run_that_is_not_paused_is_refused(self):
        old_cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            rc = cli.cmd_continue(argparse.Namespace(run=self.run_id))
            self.assertNotEqual(rc, 0)
        finally:
            os.chdir(old_cwd)

    def test_external_change_while_paused_is_caught_on_continue(self):
        old_cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            self.assertEqual(cli.cmd_pause(argparse.Namespace(run=self.run_id, reason="test pause")), 0)
            # Simulate an unrelated process editing the tree while paused.
            with open(os.path.join(self.repo, "app.py"), "a", encoding="utf-8") as f:
                f.write("\n# edited while paused\n")
            subprocess.run(["git", "add", "-A"], cwd=self.repo, check=True, capture_output=True)

            rc = cli.cmd_continue(argparse.Namespace(run=self.run_id))
            self.assertNotEqual(rc, 0)
            meta = runstore.load_metadata(self.repo, self.run_id)
            self.assertTrue(meta.get("external_change_detected"))
            # Must still be PAUSED, not silently flipped to RUNNING.
            self.assertEqual(meta["time_control"]["state"], "PAUSED")
        finally:
            os.chdir(old_cwd)


class ActiveTimeVsHardDeadlineIntegrationTests(unittest.TestCase):
    """_get_or_init_time_control() actually reads the new
    workflow.active_budget_minutes/hard_deadline_at/
    finalization_reserve_minutes config keys (v0.12) -- this is the glue
    test between config.py and run_time.py; run_time.py's own tests cover
    the time-math exhaustively with fake clocks."""

    def test_time_control_is_initialized_from_workflow_config_on_first_use(self):
        repo = _routing_repo(fast_path="auto")
        try:
            import json as _json
            cfg_path = os.path.join(repo, ".agent-flow.json")
            with open(cfg_path, encoding="utf-8") as f:
                raw_cfg = _json.load(f)
            raw_cfg["workflow"]["active_budget_minutes"] = 300
            raw_cfg["workflow"]["finalization_reserve_minutes"] = 30
            with open(cfg_path, "w", encoding="utf-8") as f:
                _json.dump(raw_cfg, f)

            old_cwd = os.getcwd()
            os.chdir(repo)
            try:
                self.assertEqual(cli.cmd_new(argparse.Namespace(request=LOW_RISK_PACKET, file=None, clipboard=False, model=None)), 0)
                run_id = runstore.get_current(repo)
                meta = runstore.load_metadata(repo, run_id)
                config = config_mod.load_config(repo)
                rt = cli._get_or_init_time_control(repo, run_id, meta, config)
                self.assertEqual(rt.active_budget_minutes, 300)
                self.assertEqual(rt.finalization_reserve_minutes, 30)
                self.assertEqual(rt.state, run_time.RUNNING)
            finally:
                os.chdir(old_cwd)
        finally:
            shutil.rmtree(repo, ignore_errors=True)


class SessionGateTests(unittest.TestCase):
    """v0.13: cli._check_session_gate() -- the actual connection point for
    a long-run (many sequential `agent-flow new` calls). Fake clock only
    (the `now` parameter), no sleep. Directly exercises the gate function
    rather than going through cmd_new end-to-end, since cmd_new has no
    time-injection seam of its own (real CLI use never needs one) and
    this is sufficient to pin the actual decision logic under test."""

    def setUp(self):
        self.repo = _routing_repo(fast_path="auto")

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def _seed_session(self, **start_kwargs):
        config = config_mod.load_config(self.repo)
        rt = run_time.RunTimeState.start(**start_kwargs)
        runstore.save_session_time_control(self.repo, rt.to_dict())
        return config

    def test_1_new_task_allowed_well_within_active_budget(self):
        config = self._seed_session(
            now="2026-09-14T20:00:00+0900", active_budget_minutes=300, finalization_reserve_minutes=30,
        )
        gate = cli._check_session_gate(self.repo, config, now="2026-09-14T21:00:00+0900")
        self.assertIsNone(gate)
        # Must not have mutated the session as a side effect of a mere check.
        raw = runstore.load_session_time_control(self.repo)
        self.assertEqual(raw["state"], "RUNNING")

    def test_2_finalization_reserve_reached_blocks_new_task_and_enters_finalizing(self):
        config = self._seed_session(
            now="2026-09-14T20:00:00+0900", active_budget_minutes=300, finalization_reserve_minutes=30,
        )
        # 4h30m elapsed of a 5h budget -- exactly the reserve boundary.
        gate = cli._check_session_gate(self.repo, config, now="2026-09-15T00:30:00+0900")
        self.assertEqual(gate, cli.SESSION_FINALIZING_EXIT_CODE)
        raw = runstore.load_session_time_control(self.repo)
        self.assertEqual(raw["state"], "FINALIZING")

    def test_3_hard_deadline_blocks_new_task_even_with_active_budget_remaining(self):
        config = self._seed_session(
            now="2026-09-14T20:00:00+0900", active_budget_minutes=600,
            hard_deadline_at="2026-09-14T21:00:00+0900",
        )
        gate = cli._check_session_gate(self.repo, config, now="2026-09-14T22:00:00+0900")
        self.assertEqual(gate, cli.SESSION_DEADLINE_EXIT_CODE)

    def test_4_paused_session_blocks_new_task(self):
        config = self._seed_session(now="2026-09-14T20:00:00+0900", active_budget_minutes=300)
        rt = run_time.RunTimeState.from_dict(runstore.load_session_time_control(self.repo))
        rt.pause("2026-09-14T21:00:00+0900", reason="claude quota exhausted", category=run_time.PAUSE_PROVIDER_QUOTA)
        runstore.save_session_time_control(self.repo, rt.to_dict())
        gate = cli._check_session_gate(self.repo, config, now="2026-09-14T21:30:00+0900")
        self.assertEqual(gate, cli.SESSION_PAUSED_EXIT_CODE)

    def test_unbounded_session_never_blocks(self):
        # No active_budget_minutes/hard_deadline_at configured at all --
        # must behave identically to every pre-v0.13 run (never gated).
        config = config_mod.load_config(self.repo)
        gate = cli._check_session_gate(self.repo, config, now="2099-01-01T00:00:00+0900")
        self.assertIsNone(gate)

    def test_cmd_new_is_actually_refused_once_finalizing(self):
        # End-to-end: cmd_new (not just the gate function) must refuse.
        config_path = os.path.join(self.repo, ".agent-flow.json")
        with open(config_path, encoding="utf-8") as f:
            raw_cfg = json.load(f)
        raw_cfg["workflow"]["active_budget_minutes"] = 300
        raw_cfg["workflow"]["finalization_reserve_minutes"] = 30
        with open(config_path, "w", encoding="utf-8") as f:
            json.dump(raw_cfg, f)
        rt = run_time.RunTimeState.start(
            "2026-09-14T20:00:00+0900", active_budget_minutes=300, finalization_reserve_minutes=30,
        )
        rt.finalize("2026-09-15T00:35:00+0900")  # already past the reserve boundary
        runstore.save_session_time_control(self.repo, rt.to_dict())
        old_cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            rc = cli.cmd_new(argparse.Namespace(request=LOW_RISK_PACKET, file=None, clipboard=False, model=None))
            self.assertEqual(rc, cli.SESSION_FINALIZING_EXIT_CODE)
            self.assertIsNone(runstore.get_current(self.repo))  # no run was created
        finally:
            os.chdir(old_cwd)


class SessionContinueTests(unittest.TestCase):
    """agent-flow continue --session: distinguishes a provider-capacity
    pause (resumable once real time has passed) from FINALIZING due to
    active-budget exhaustion (must refuse unless the budget was actually
    raised in config -- never silently reset the same spent budget)."""

    def setUp(self):
        self.repo = _routing_repo(fast_path="auto")

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def _config_path(self):
        return os.path.join(self.repo, ".agent-flow.json")

    def _set_workflow_budget(self, minutes):
        with open(self._config_path(), encoding="utf-8") as f:
            raw = json.load(f)
        raw["workflow"]["active_budget_minutes"] = minutes
        with open(self._config_path(), "w", encoding="utf-8") as f:
            json.dump(raw, f)

    def test_continue_session_refuses_when_budget_was_not_raised(self):
        self._set_workflow_budget(300)
        rt = run_time.RunTimeState.start("2026-09-14T20:00:00+0900", active_budget_minutes=300, finalization_reserve_minutes=30)
        rt.finalize()
        runstore.save_session_time_control(self.repo, rt.to_dict())
        old_cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            rc = cli.cmd_continue(argparse.Namespace(run=None, session=True))
        finally:
            os.chdir(old_cwd)
        self.assertEqual(rc, cli.SESSION_FINALIZING_EXIT_CODE)
        raw = runstore.load_session_time_control(self.repo)
        self.assertEqual(raw["state"], "FINALIZING")  # still finalizing, not silently reopened

    def test_continue_session_succeeds_once_budget_is_actually_raised(self):
        self._set_workflow_budget(300)
        rt = run_time.RunTimeState.start("2026-09-14T20:00:00+0900", active_budget_minutes=300, finalization_reserve_minutes=30)
        rt.finalize()
        runstore.save_session_time_control(self.repo, rt.to_dict())
        self._set_workflow_budget(600)  # human raises the budget
        old_cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            rc = cli.cmd_continue(argparse.Namespace(run=None, session=True))
        finally:
            os.chdir(old_cwd)
        self.assertEqual(rc, 0)
        raw = runstore.load_session_time_control(self.repo)
        self.assertEqual(raw["state"], "RUNNING")
        self.assertEqual(raw["active_budget_minutes"], 600)

    def test_continue_session_resumes_a_provider_capacity_pause_without_needing_a_budget_change(self):
        rt = run_time.RunTimeState.start("2026-09-14T20:00:00+0900", active_budget_minutes=300)
        rt.pause(reason="codex quota exhausted", category=run_time.PAUSE_PROVIDER_QUOTA)
        runstore.save_session_time_control(self.repo, rt.to_dict())
        old_cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            rc = cli.cmd_continue(argparse.Namespace(run=None, session=True))
        finally:
            os.chdir(old_cwd)
        self.assertEqual(rc, 0)
        raw = runstore.load_session_time_control(self.repo)
        self.assertEqual(raw["state"], "RUNNING")


class PlannerQaEscalateQuotaPauseTests(unittest.TestCase):
    """v0.13: planner/QA/escalate have no implemented Codex alternative,
    so a capacity failure there must PAUSE (never claim a fallback that
    cannot actually happen) -- distinct from implement, which really can
    fall back (already covered by ProviderQuotaPauseResumeTests)."""

    def setUp(self):
        self.orig_claude_invoke = claude_adapter.invoke

    def tearDown(self):
        claude_adapter.invoke = self.orig_claude_invoke

    def _quota_exhausted_claude_fake(self):
        def fake_invoke(*, role, prompt, repo_root, log_path, model=None, timeout=None, profile="manual", config=None):
            result = type("R", (), {
                "ok": False, "exit_code": 1, "stdout": "",
                "stderr": "Error: you have exceeded your usage limit for this account", "error": None,
            })()
            return type("I", (), {"result": result, "parsed_json": None})()
        claude_adapter.invoke = fake_invoke

    def test_5_planner_quota_failure_pauses_not_fails(self):
        repo = _routing_repo(fast_path="off")  # baseline path: cmd_plan calls the planner
        self._quota_exhausted_claude_fake()
        old_cwd = os.getcwd()
        os.chdir(repo)
        try:
            self.assertEqual(cli.cmd_new(argparse.Namespace(request=LOW_RISK_PACKET, file=None, clipboard=False, model=None)), 0)
            run_id = runstore.get_current(repo)
            rc = cli.cmd_plan(argparse.Namespace(run=run_id, dry_run=False, model=None, profile=None))
            meta = runstore.load_metadata(repo, run_id)
            self.assertEqual(rc, cli.PAUSED_EXIT_CODE)
            self.assertEqual(meta["time_control"]["state"], "PAUSED")
            self.assertIsNone(meta.get("executor"))  # never silently assigned a fallback executor
        finally:
            os.chdir(old_cwd)
            shutil.rmtree(repo, ignore_errors=True)

    def test_7_qa_quota_failure_pauses_not_fails(self):
        repo = _routing_repo(fast_path="off")
        old_cwd = os.getcwd()
        os.chdir(repo)
        try:
            self.assertEqual(cli.cmd_new(argparse.Namespace(request=LOW_RISK_PACKET, file=None, clipboard=False, model=None)), 0)
            run_id = runstore.get_current(repo)
            runstore.update_metadata(repo, run_id, executor="CLAUDE")
            runstore.mark_step(repo, run_id, "implement", "completed")
            runstore.update_metadata(repo, run_id, tests_after_implement_counts={"passed": 1, "failed": 0, "failed_bool": False, "total": 1, "exit_code": 0})

            self._quota_exhausted_claude_fake()
            rc = cli.cmd_qa(argparse.Namespace(run=run_id, dry_run=False, model=None, profile=None, qa_round=1))
            meta = runstore.load_metadata(repo, run_id)
            self.assertEqual(rc, cli.PAUSED_EXIT_CODE)
            self.assertEqual(meta["time_control"]["state"], "PAUSED")
        finally:
            os.chdir(old_cwd)
            shutil.rmtree(repo, ignore_errors=True)

    def test_8_escalation_quota_failure_pauses_not_escalation_failed(self):
        repo = make_fixture_repo()
        run_id = runstore.create_run(repo, "escalate quota確認")
        cli._lock_model_policy(repo, run_id, config_mod.load_config(repo), None)
        runstore.update_metadata(repo, run_id, executor="CLAUDE", preflight_risk=preflight.RISK_MEDIUM, escalation=escalation.build_escalation_state(
            candidate=True, from_model="sonnet", to_model="opus", reason="2回のSonnet修正後もテスト失敗", sonnet_attempts=2,
        ))
        runstore.write_run_file(
            repo, run_id, "escalation_packet.md",
            "--- AGENT-FLOW ESCALATION PACKET ---\nrun: x\ntask_for_opus:\nFIX_THE_BUG_MARKER\n"
            "--- END AGENT-FLOW ESCALATION PACKET ---\n",
        )
        runstore.write_run_file(
            repo, run_id, "model_transition_packet.md",
            "--- AGENT-FLOW MODEL TRANSITION ---\nrun: x\n--- END AGENT-FLOW MODEL TRANSITION ---\n",
        )
        with open(os.path.join(repo, config_mod.CONFIG_FILENAME), "w", encoding="utf-8") as f:
            json.dump({"commands": {"test": "true"}, "budget": {"max_opus_calls_per_run": 1}}, f)

        self._quota_exhausted_claude_fake()
        old_cwd = os.getcwd()
        os.chdir(repo)
        try:
            rc = cli.cmd_escalate(argparse.Namespace(run_id=run_id, model=None, execute=True))
            meta = runstore.load_metadata(repo, run_id)
            self.assertEqual(rc, cli.PAUSED_EXIT_CODE)
            self.assertEqual(meta["time_control"]["state"], "PAUSED")
            self.assertNotEqual(meta.get("final_status"), "ESCALATION_FAILED")
        finally:
            os.chdir(old_cwd)
            shutil.rmtree(repo, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
