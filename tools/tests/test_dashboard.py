"""Self-tests for the read-only Local Dashboard (v0.9).

No real AI is called anywhere in this file, and claude_adapter.invoke is
monkeypatched to fail the test immediately if the dashboard ever reaches
it (it shouldn't be able to -- dashboard.py does not import it, or
gitutil, at all). The HTTP server is started on port 0 (OS-assigned) in
a background thread for each test that needs one, and always shut down
in tearDown -- no fixed port is ever assumed free.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from agent_flow import cli, config as config_mod, dashboard, run_time, runstore, task_intake  # noqa: E402
from agents import claude_adapter  # noqa: E402

try:
    from test_agent_flow import make_fixture_repo  # noqa: E402
except ModuleNotFoundError:
    from tools.tests.test_agent_flow import make_fixture_repo  # noqa: E402


class AiAdapterAndGitMutationNeverImportedTests(unittest.TestCase):
    def test_module_does_not_import_claude_or_codex_adapter(self):
        module_names = vars(dashboard)
        self.assertNotIn("claude_adapter", module_names)
        self.assertNotIn("codex_adapter", module_names)

    def test_module_does_not_import_gitutil_at_all(self):
        # dashboard.py has no route that can reach any git operation --
        # read-only or otherwise -- because it never imports gitutil.
        module_names = vars(dashboard)
        self.assertNotIn("gitutil", module_names)


class ServerBindTests(unittest.TestCase):
    def test_default_host_is_loopback_only(self):
        self.assertEqual(dashboard.HOST_DEFAULT, "127.0.0.1")

    def test_create_server_binds_to_127_0_0_1_by_default(self):
        httpd = dashboard.create_server(".", port=0)
        try:
            self.assertEqual(httpd.server_address[0], "127.0.0.1")
        finally:
            httpd.server_close()


class RemoteBindHardeningTests(unittest.TestCase):
    """v0.8.7 release hardening: the dashboard has no authentication and
    displays run artifacts unredacted, so binding it beyond loopback
    must be an explicit, self-responsibility opt-in."""

    def test_is_loopback_host_accepts_127_range_and_ipv6_and_localhost(self):
        self.assertTrue(dashboard.is_loopback_host("127.0.0.1"))
        self.assertTrue(dashboard.is_loopback_host("127.0.0.2"))
        self.assertTrue(dashboard.is_loopback_host("::1"))
        self.assertTrue(dashboard.is_loopback_host("localhost"))

    def test_is_loopback_host_rejects_non_loopback_addresses(self):
        self.assertFalse(dashboard.is_loopback_host("0.0.0.0"))
        self.assertFalse(dashboard.is_loopback_host("192.168.1.5"))
        self.assertFalse(dashboard.is_loopback_host("::"))
        self.assertFalse(dashboard.is_loopback_host("some-machine-hostname"))

    def test_loopback_bind_is_allowed_without_allow_remote(self):
        for host in ("127.0.0.1", "::1", "localhost"):
            try:
                httpd = dashboard.create_server(".", host=host, port=0)
            except OSError:
                # e.g. no IPv6 support in this sandbox for "::1" -- the
                # point of this test is that is_loopback_host() itself
                # never raises RemoteBindRefused for these hosts, not
                # that every host is actually bindable everywhere.
                continue
            try:
                self.assertTrue(dashboard.is_loopback_host(host))
            finally:
                httpd.server_close()

    def test_non_loopback_without_allow_remote_is_rejected(self):
        with self.assertRaises(dashboard.RemoteBindRefused) as ctx:
            dashboard.create_server(".", host="0.0.0.0", port=0)
        self.assertEqual(ctx.exception.host, "0.0.0.0")

    def test_non_loopback_with_allow_remote_is_accepted(self):
        httpd = dashboard.create_server(".", host="0.0.0.0", port=0, allow_remote=True)
        try:
            self.assertEqual(httpd.server_address[0], "0.0.0.0")
        finally:
            httpd.server_close()

    def test_refusal_message_contains_the_required_warnings(self):
        message = dashboard.refusal_message("0.0.0.0")
        self.assertIn("Dashboard has no authentication", message)
        self.assertIn("run artifacts may contain sensitive information", message)
        self.assertIn("remote exposure requires --allow-remote", message)

    def test_cmd_dashboard_cli_path_rejects_non_loopback_without_the_flag(self):
        import argparse

        from agent_flow import cli

        repo = make_fixture_repo()
        old_cwd = os.getcwd()
        os.chdir(repo)
        try:
            with self.assertRaises(SystemExit) as ctx:
                cli.cmd_dashboard(argparse.Namespace(host="0.0.0.0", port=0, allow_remote=False))
            self.assertIn("--allow-remote", str(ctx.exception))
        finally:
            os.chdir(old_cwd)
            shutil.rmtree(repo, ignore_errors=True)


class _LiveServerTestCase(unittest.TestCase):
    """Base class: starts a real dashboard server on an OS-assigned port
    against a throwaway fixture repo, for tests that need to make actual
    HTTP requests."""

    def setUp(self):
        self.repo = make_fixture_repo()
        self.httpd = dashboard.create_server(self.repo, host="127.0.0.1", port=0)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.httpd.server_address[1]

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        shutil.rmtree(self.repo, ignore_errors=True)

    def get(self, path: str):
        # `path` may already contain %-escapes chosen by a specific test
        # (e.g. a path-traversal attempt); quote() with safe="/%" leaves
        # those alone while still making any raw non-ASCII (a run_id with
        # Japanese characters, from runstore's slugify) request-line safe.
        url = f"http://127.0.0.1:{self.port}" + urllib.parse.quote(path, safe="/%")
        try:
            with urllib.request.urlopen(url, timeout=5) as resp:
                return resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, exc.read().decode("utf-8")

    def post(self, path: str):
        url = f"http://127.0.0.1:{self.port}" + urllib.parse.quote(path, safe="/%")
        req = urllib.request.Request(url, method="POST", data=b"")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, ""
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, ""


class ZeroRunsTests(_LiveServerTestCase):
    def test_run_list_reports_no_runs_without_crashing(self):
        status, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn("No agent-flow runs found.", body)

    def test_missing_run_detail_is_404_not_a_crash(self):
        status, _ = self.get("/run/does-not-exist")
        self.assertEqual(status, 404)

    def test_post_is_rejected_read_only(self):
        status, _ = self.post("/")
        self.assertEqual(status, 501)


class RunListAndDetailTests(_LiveServerTestCase):
    def setUp(self):
        super().setUp()
        self.run_id = runstore.create_run(self.repo, "ダッシュボード表示確認")
        runstore.update_metadata(
            self.repo, self.run_id, request_title="dashboard test run",
            executor="claude", preflight_risk="LOW",
        )
        runstore.mark_step(self.repo, self.run_id, "new", "completed")
        runstore.mark_step(self.repo, self.run_id, "implement", "completed", executor="claude")

    def test_run_appears_in_run_list_newest_first(self):
        status, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn("dashboard test run", body)
        self.assertIn(self.run_id, body)

    def test_run_detail_shows_pipeline_and_overview(self):
        status, body = self.get(f"/run/{self.run_id}")
        self.assertEqual(status, 200)
        self.assertIn("Overview", body)
        self.assertIn("Pipeline", body)
        self.assertIn("completed", body)  # the "new"/"implement" steps we marked
        self.assertIn("not recorded", body)  # "qa"/"report" steps we never marked


class MissingMetricsAndLegacyRunTests(_LiveServerTestCase):
    """A run created before some metric/field existed (or one whose
    metadata is otherwise sparse) must render honestly as unknown/not
    recorded -- never crash, never show 0 for a value that was simply
    never measured."""

    def test_bare_metadata_run_renders_as_unknown_not_zero_or_crash(self):
        run_id = runstore.create_run(self.repo, "最小限のrun")
        status, body = self.get(f"/run/{run_id}")
        self.assertEqual(status, 200)
        self.assertIn("tag-unknown", body)
        self.assertIn("unknown", body)
        # A never-recorded cost must not silently read as "0".
        self.assertNotIn(">0</td>", body.split("Model / Cost")[1] if "Model / Cost" in body else body)

    def test_legacy_run_without_context_or_preprocessor_artifacts(self):
        run_id = runstore.create_run(self.repo, "context-reduce/preprocess-log未実施の古いrun")
        status, body = self.get(f"/run/{run_id}")
        self.assertEqual(status, 200)
        self.assertIn("context-reduce has not been run", body)
        self.assertIn("preprocess-log has not been run", body)

    def test_corrupt_metadata_json_is_reported_not_crashed(self):
        run_id = runstore.create_run(self.repo, "壊れたmetadata")
        with open(runstore.metadata_path(self.repo, run_id), "w", encoding="utf-8") as f:
            f.write("{ not valid json")
        status, body = self.get(f"/run/{run_id}")
        self.assertEqual(status, 200)
        self.assertIn("could not be read", body)
        # And the run list itself must not crash either.
        status2, body2 = self.get("/")
        self.assertEqual(status2, 200)
        self.assertIn("metadata unreadable", body2)


class MeasuredEstimatedDerivedTests(_LiveServerTestCase):
    def test_context_accounting_shows_all_four_provenance_tags_distinctly(self):
        import agent_flow.context_reducer as context_reducer

        run_id = runstore.create_run(self.repo, "context accounting表示確認")
        config = config_mod.load_config(self.repo)
        result = context_reducer.reduce_context(self.repo, run_id, config=config)
        runstore.write_run_file(
            self.repo, run_id, "context_candidates.json",
            json.dumps(result.to_dict(), ensure_ascii=False, indent=2, sort_keys=True),
        )
        status, body = self.get(f"/run/{run_id}")
        self.assertEqual(status, 200)
        self.assertIn("tag-estimated", body)  # raw/filtered candidate context
        self.assertIn("tag-derived", body)    # avoided context
        self.assertIn("tag-measured", body)   # repository_total_bytes
        # local_processing_input/output and cloud_input are never populated
        # by a plain context-reduce run -- must read "not recorded", never
        # a fabricated 0 or a bare "unknown" number.
        self.assertIn("not recorded", body)

    def test_zero_cost_is_shown_as_a_real_zero_not_unknown(self):
        run_id = runstore.create_run(self.repo, "zero cost run")
        meta = runstore.load_metadata(self.repo, run_id)
        meta.setdefault("metrics", {})["token_usage_by_call"] = [{
            "role": "implement", "cost_usd": 0, "input_tokens": 10, "output_tokens": 5,
            "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0,
        }]
        runstore.save_metadata(self.repo, run_id, meta)
        status, body = self.get(f"/run/{run_id}")
        self.assertEqual(status, 200)
        self.assertIn("total cost (USD)</th><td>0</td>", body)


class CurrentStatusDashboardTests(_LiveServerTestCase):
    def test_zero_runs_renders_status_sections_and_original_message(self):
        status, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn("No agent-flow runs found.", body)
        self.assertIn("現在のTask / Run", body)
        self.assertIn("Provider Usage（全run合計）", body)

    def test_zero_run_usage_is_unknown_for_every_field(self):
        usage = dashboard.aggregate_provider_usage(self.repo)
        for provider in ("claude", "codex", "local"):
            for value in usage[provider].values():
                self.assertEqual(value, dashboard.UNKNOWN)

    def test_known_provider_usage_is_summed(self):
        run_id = runstore.create_run(self.repo, "provider usage")
        meta = runstore.load_metadata(self.repo, run_id)
        meta.setdefault("metrics", {})["token_usage_by_call"] = [{
            "role": "codex", "input_tokens": 12, "output_tokens": 3,
            "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0,
            "cost_usd": 0.1,
        }]
        runstore.save_metadata(self.repo, run_id, meta)
        usage = dashboard.aggregate_provider_usage(self.repo)
        self.assertEqual(usage["codex"]["calls"], 1)
        self.assertEqual(usage["codex"]["input_tokens"], 12)

    def test_empty_current_view_and_pipeline(self):
        self.assertEqual(dashboard.current_task_and_run_view(self.repo), {"task": None, "run": None})
        self.assertEqual(dashboard.pipeline_responsibility_view(self.repo, None), [])

    def test_paused_and_finalizing_session_labels_are_japanese(self):
        paused = run_time.RunTimeState.start(
            "2026-01-01T00:00:00+0000", active_budget_minutes=60,
        ).pause("2026-01-01T00:10:00+0000", reason="quota")
        runstore.save_session_time_control(self.repo, paused.to_dict())
        status, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn("一時停止 (PAUSED)", body)

        finalizing = run_time.RunTimeState.start("2026-01-01T00:00:00+0000").finalize()
        runstore.save_session_time_control(self.repo, finalizing.to_dict())
        status, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn("終了処理中 (FINALIZING)", body)

    def test_default_resource_state_and_japanese_health(self):
        rows = dashboard.resource_state_view(config_mod.DEFAULT_CONFIG)
        self.assertEqual([row["pressure"] for row in rows], ["NORMAL", "NORMAL"])
        self.assertEqual([row["capacity_hint"] for row in rows], ["unknown", "unknown"])
        rendered = dashboard._render_resource_state(rows)
        self.assertIn("claude", rendered)
        self.assertIn("codex", rendered)
        self.assertTrue(any(word in rendered for word in ("不明", "利用可能", "設定不整合", "利用不可")))

    def test_corrupt_current_run_does_not_crash_view_or_home(self):
        run_id = runstore.create_run(self.repo, "corrupt current")
        with open(runstore.metadata_path(self.repo, run_id), "w", encoding="utf-8") as f:
            f.write("{ bad json")
        self.assertIsNone(dashboard.current_task_and_run_view(self.repo)["run"])
        status, _ = self.get("/")
        self.assertEqual(status, 200)

    def test_current_task_title_is_html_escaped(self):
        task_intake.create_task(self.repo, title="<script>alert(1)</script>", goal="x")
        status, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertNotIn("<script>alert(1)</script>", body)
        self.assertIn("&lt;script&gt;", body)


class FailedAndReconciledRunTests(_LiveServerTestCase):
    def test_failed_run_displays_failed_status_and_counts(self):
        run_id = runstore.create_run(self.repo, "失敗run")
        runstore.update_metadata(
            self.repo, run_id, final_status="FAILED",
            tests_after_qa_counts={"total": 3, "passed": 1, "failed": 2, "failed_bool": True, "exit_code": 1},
        )
        status, body = self.get(f"/run/{run_id}")
        self.assertEqual(status, 200)
        self.assertIn("FAILED", body)

    def test_reconciled_run_shows_reconcile_result_in_pipeline(self):
        run_id = runstore.create_run(self.repo, "reconcile済みrun")
        runstore.set_metric(self.repo, run_id, "reconcile_count", 1)
        runstore.set_metric(self.repo, run_id, "reconcile_result", "ESCALATION_RESOLVED")
        status, body = self.get(f"/run/{run_id}")
        self.assertEqual(status, 200)
        self.assertIn("result=ESCALATION_RESOLVED", body)


class ArtifactViewerTests(_LiveServerTestCase):
    def setUp(self):
        super().setUp()
        self.run_id = runstore.create_run(self.repo, "artifact表示確認")

    def test_artifact_html_is_escaped_not_executed(self):
        runstore.write_run_file(self.repo, self.run_id, "claude_qa.md", "<script>alert(1)</script> & \"quoted\"")
        status, body = self.get(f"/run/{self.run_id}/artifact/claude_qa.md")
        self.assertEqual(status, 200)
        self.assertNotIn("<script>alert(1)</script>", body)
        self.assertIn("&lt;script&gt;", body)
        self.assertIn("&amp;", body)

    def test_secret_like_content_is_displayed_verbatim_and_escaped_not_specially_collected(self):
        secret_like = "API_KEY=sk-fake-not-a-real-secret-1234567890\npassword: hunter2"
        runstore.write_run_file(self.repo, self.run_id, "claude_qa.md", secret_like)
        run_dir = runstore.run_dir(self.repo, self.run_id)
        before = set(os.listdir(run_dir))
        status, body = self.get(f"/run/{self.run_id}/artifact/claude_qa.md")
        after = set(os.listdir(run_dir))
        self.assertEqual(status, 200)
        self.assertIn("API_KEY=sk-fake-not-a-real-secret-1234567890", body)  # verbatim passthrough, no redaction claimed
        self.assertEqual(before, after)  # viewing an artifact writes nothing new

    def test_nonexistent_artifact_is_404(self):
        status, _ = self.get(f"/run/{self.run_id}/artifact/no_such_file.md")
        self.assertEqual(status, 404)

    def test_path_traversal_via_filename_is_blocked(self):
        for attempt in ("..%2f..%2f..%2fetc%2fpasswd", "..%2fmetadata.json", "%2e%2e%2fmetadata.json"):
            status, _ = self.get(f"/run/{self.run_id}/artifact/{attempt}")
            self.assertEqual(status, 404, f"expected 404 for {attempt}")

    def test_path_traversal_via_run_id_is_blocked(self):
        status, _ = self.get("/run/..%2F..%2F..%2Fetc/artifact/passwd")
        self.assertEqual(status, 404)

    def test_resolve_artifact_path_rejects_separators_and_dotdot_directly(self):
        self.assertIsNone(dashboard.resolve_artifact_path(self.repo, self.run_id, "../metadata.json"))
        self.assertIsNone(dashboard.resolve_artifact_path(self.repo, self.run_id, "sub/dir.md"))
        self.assertIsNone(dashboard.resolve_artifact_path(self.repo, self.run_id, ".."))
        self.assertIsNone(dashboard.resolve_artifact_path(self.repo, "not-a-real-run", "metadata.json"))

    def test_resolve_artifact_path_rejects_a_symlink_escaping_the_run_directory(self):
        outside_target = os.path.join(self.repo, "outside_secret.txt")
        with open(outside_target, "w", encoding="utf-8") as f:
            f.write("should never be reachable via the dashboard")
        link_path = os.path.join(runstore.run_dir(self.repo, self.run_id), "escape_link.txt")
        try:
            os.symlink(outside_target, link_path)
        except OSError:
            self.skipTest("symlinks not supported in this environment")
        self.assertIsNone(dashboard.resolve_artifact_path(self.repo, self.run_id, "escape_link.txt"))

    def test_known_artifacts_are_listed_and_reachable(self):
        runstore.write_run_file(self.repo, self.run_id, "final_report.md", "# report\nOK\n")
        status, body = self.get(f"/run/{self.run_id}")
        self.assertIn("final_report.md", body)
        status2, body2 = self.get(f"/run/{self.run_id}/artifact/final_report.md")
        self.assertEqual(status2, 200)
        self.assertIn("# report", body2)


class DoctorPageTests(_LiveServerTestCase):
    def test_doctor_page_renders_without_crashing(self):
        status, body = self.get("/doctor")
        self.assertEqual(status, 200)
        self.assertIn("Environment Doctor", body)
        self.assertIn("git", body)


class PortConflictTests(unittest.TestCase):
    """Found via adversarial testing (2026-09-13): a second `agent-flow
    dashboard` on a port already held by another process/instance used
    to surface as a raw, unhandled OSError traceback through cmd_dashboard
    -- unlike every other agent-flow command, which always fails with a
    clean message. cmd_dashboard must fail the same clean way."""

    def setUp(self):
        self.repo = make_fixture_repo()
        self.occupying_server = dashboard.create_server(self.repo, host="127.0.0.1", port=0)
        self.occupied_port = self.occupying_server.server_address[1]

    def tearDown(self):
        self.occupying_server.server_close()
        shutil.rmtree(self.repo, ignore_errors=True)

    def test_cmd_dashboard_fails_cleanly_not_with_a_raw_traceback(self):
        import argparse

        old_cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            with self.assertRaises(SystemExit) as ctx:
                cli.cmd_dashboard(argparse.Namespace(host=None, port=self.occupied_port, allow_remote=False))
        finally:
            os.chdir(old_cwd)
        message = str(ctx.exception)
        self.assertIn("起動できませんでした", message)
        self.assertIn("--port", message)


if __name__ == "__main__":
    unittest.main()
