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

from agent_flow import classify, cli, clipboard, config as config_mod, gitutil, lock, logging_util, packet, runstore, templates  # noqa: E402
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


class NoDestructiveGitOperationsTests(unittest.TestCase):
    """agent-flow自身のコードにdestructiveなgit操作が実装されていないことの確認"""

    FORBIDDEN_PATTERNS = ["reset", "--hard", "checkout", "restore", "clean", "-fd", "push"]

    def test_gitutil_only_implements_read_only_operations(self):
        gitutil_path = os.path.join(os.path.dirname(cli.__file__), "gitutil.py")
        with open(gitutil_path, encoding="utf-8") as f:
            src = f.read()
        # gitutil.py is the single place allowed to build `git <subcommand>`
        # argv lists; it must only ever call read-only subcommands.
        allowed = {"rev-parse", "branch", "status", "diff"}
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


if __name__ == "__main__":
    unittest.main()
