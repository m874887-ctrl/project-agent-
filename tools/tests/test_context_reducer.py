"""Self-tests for the Minimal Deterministic Context Reducer (v0.8).

No real AI is called anywhere in this file, and claude_adapter.invoke is
monkeypatched to fail the test immediately if reduce_context ever reaches
it -- this module is supposed to be entirely AI-free.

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

from agent_flow import benchmark, config as config_mod, context_reducer, packet, runstore  # noqa: E402
from agents import claude_adapter  # noqa: E402

from test_agent_flow import make_fixture_repo  # noqa: E402


REQUEST_TEXT = """--- AGENT-FLOW REQUEST ---
title: adjust-session-timeout-handling
priority: normal

goal:
session.pyのタイムアウト処理(handle_timeout)を修正する。

requirements:
- handle_timeout が呼ばれたら session を失効させる

do_not_change:
- 関数シグネチャ

design_status:
confirmed

notes:
(none)
--- END AGENT-FLOW REQUEST ---
"""


def _write(repo, rel_path, content=""):
    full = os.path.join(repo, rel_path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w", encoding="utf-8") as f:
        f.write(content)


def _git(repo, *args):
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


class ContextReducerTestBase(unittest.TestCase):
    def setUp(self):
        self.original_invoke = claude_adapter.invoke
        claude_adapter.invoke = self._boom
        self.repo = make_fixture_repo()
        self.run_id = runstore.create_run(self.repo, "context reducer確認")
        runstore.write_run_file(self.repo, self.run_id, "request_original.md", REQUEST_TEXT)

    def tearDown(self):
        claude_adapter.invoke = self.original_invoke
        shutil.rmtree(self.repo, ignore_errors=True)

    @staticmethod
    def _boom(*args, **kwargs):
        raise AssertionError("context_reducer must never call claude_adapter.invoke")

    def _reduce(self, config=None):
        return context_reducer.reduce_context(self.repo, self.run_id, config=config or config_mod.DEFAULT_CONFIG)


class KeywordExtractionTests(unittest.TestCase):
    def test_extracts_identifier_shaped_tokens_from_goal_and_requirements(self):
        req = packet.parse_request_packet(REQUEST_TEXT)
        keywords = context_reducer.extract_keywords(req)
        self.assertIn("session", keywords)
        self.assertIn("handle_timeout", keywords)

    def test_no_keywords_for_pure_japanese_prose(self):
        req = packet.RequestPacket(title="", priority="normal", goal="これは日本語だけの説明です")
        self.assertEqual(context_reducer.extract_keywords(req), [])


class FilenameMatchTests(ContextReducerTestBase):
    def test_filename_match_scores_and_records_reason(self):
        _write(self.repo, "src/auth/session.py", "def handle_timeout():\n    pass\n")
        _git(self.repo, "add", "src/auth/session.py")
        _git(self.repo, "commit", "-q", "-m", "add session.py")

        result = self._reduce()
        paths = {c.path: c for c in result.candidates}
        self.assertIn("src/auth/session.py", paths)
        reasons = paths["src/auth/session.py"].reasons
        self.assertTrue(any(r.startswith("filename_match:") for r in reasons))


class ContentMatchTests(ContextReducerTestBase):
    """rg is not assumed to be installed -- the python fallback path is
    what actually runs in this environment; the rg-parsing code path is
    tested separately by feeding it canned subprocess output."""

    def test_python_fallback_content_match(self):
        _write(self.repo, "src/unrelated_name.py", "# nothing about the keyword in the filename\n"
                                                    "def handle_timeout():\n    session.expire()\n")
        _git(self.repo, "add", "src/unrelated_name.py")
        _git(self.repo, "commit", "-q", "-m", "add file with matching content only")

        result = self._reduce()
        paths = {c.path: c for c in result.candidates}
        self.assertIn("src/unrelated_name.py", paths)
        reasons = paths["src/unrelated_name.py"].reasons
        self.assertTrue(any(r.startswith("content_match:") for r in reasons))
        # Evidence must point back to a real line, not just a bare score.
        self.assertTrue(any(e.match and "session" in e.match.lower() or "timeout" in (e.match or "").lower()
                             for e in paths["src/unrelated_name.py"].evidence))

    def test_rg_output_parsing_does_not_require_rg_installed(self):
        # Feed canned ripgrep-style output directly to the parser, so this
        # test is meaningful even in an environment without rg installed.
        import unittest.mock as mock
        fake_proc = subprocess.CompletedProcess(
            args=["rg"], returncode=0,
            stdout="./src/session.py:12:    handle_timeout(session)\n",
            stderr="",
        )
        with mock.patch("agent_flow.context_reducer.subprocess.run", return_value=fake_proc):
            hits = context_reducer.search_keyword_rg(self.repo, "handle_timeout", max_matches_per_file=5)
        self.assertIn("src/session.py", hits)
        self.assertEqual(hits["src/session.py"][0][0], 12)


class ChangedFilePriorityTests(ContextReducerTestBase):
    def test_changed_file_outranks_a_purely_keyword_matched_file(self):
        _write(self.repo, "src/session_helper.py", "# just a filename match\n")
        _write(self.repo, "src/unrelated.py", "# not touched, not matched by keyword\n")
        _git(self.repo, "add", "src/session_helper.py", "src/unrelated.py")
        _git(self.repo, "commit", "-q", "-m", "baseline")
        # Now dirty src/unrelated.py without it matching any keyword by name/content.
        _write(self.repo, "src/unrelated.py", "# still not matched by keyword\nx = 1\n")

        result = self._reduce()
        by_path = {c.path: c for c in result.candidates}
        self.assertIn("src/unrelated.py", by_path)
        self.assertIn("src/session_helper.py", by_path)
        self.assertGreater(by_path["src/unrelated.py"].score, by_path["src/session_helper.py"].score)
        self.assertTrue(any(r.startswith("changed_file:") for r in by_path["src/unrelated.py"].reasons))


class MultiReasonRankingTests(ContextReducerTestBase):
    def test_multiple_independent_reasons_increase_score_and_confidence(self):
        _write(self.repo, "src/session.py", "def handle_timeout():\n    pass\n")
        _write(self.repo, "src/only_filename_match_session.py", "# no content match\n")
        _git(self.repo, "add", "src/session.py", "src/only_filename_match_session.py")
        _git(self.repo, "commit", "-q", "-m", "baseline")
        _write(self.repo, "src/session.py", "def handle_timeout():\n    session_expire()\n")

        result = self._reduce()
        by_path = {c.path: c for c in result.candidates}
        multi = by_path["src/session.py"]
        single = by_path["src/only_filename_match_session.py"]
        self.assertGreater(len(multi.reasons), len(single.reasons))
        self.assertGreater(multi.score, single.score)
        self.assertEqual(result.confidence, "HIGH")


class CandidateLimitTests(ContextReducerTestBase):
    def test_max_candidate_files_is_enforced_and_excess_is_reported(self):
        for i in range(10):
            _write(self.repo, f"src/session_file_{i}.py", "session\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "many matches")

        config = {"context_reducer": {"max_candidate_files": 3, "max_matches_per_file": 5, "max_context_bytes": 10_000_000}}
        result = self._reduce(config=config)
        self.assertLessEqual(len(result.candidates), 3)
        self.assertTrue(result.selection_incomplete)
        self.assertGreaterEqual(len(result.excluded_by_limit), 7)

    def test_max_context_bytes_is_enforced(self):
        _write(self.repo, "src/session_big.py", "x = 1\n" * 100000)  # large file
        _write(self.repo, "src/session_small.py", "session\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "one huge one small")

        config = {"context_reducer": {"max_candidate_files": 20, "max_matches_per_file": 5, "max_context_bytes": 100}}
        result = self._reduce(config=config)
        total = sum(os.path.getsize(os.path.join(self.repo, c.path)) for c in result.candidates)
        self.assertLessEqual(total, max(100, os.path.getsize(os.path.join(self.repo, result.candidates[0].path))) if result.candidates else 0)


class EvidencePersistenceTests(ContextReducerTestBase):
    def test_evidence_is_recorded_and_round_trips_through_json(self):
        _write(self.repo, "src/session.py", "def handle_timeout():\n    pass\n")
        _git(self.repo, "add", "src/session.py")
        _git(self.repo, "commit", "-q", "-m", "add")

        result = self._reduce()
        d = result.to_dict()
        restored_candidates = [context_reducer.Candidate.from_dict(c) for c in json.loads(json.dumps(d))["candidates"]]
        target = next(c for c in restored_candidates if c.path == "src/session.py")
        self.assertTrue(target.evidence)
        self.assertEqual(target.evidence[0].file, "src/session.py")

    def test_evidence_converts_to_benchmark_evidence_ref_without_touching_v07_schema(self):
        ev = context_reducer.Evidence(file="a.py", line_range="1-2", content_hash="deadbeef", match="session")
        ref = ev.to_benchmark_evidence_ref()
        self.assertIsInstance(ref, benchmark.EvidenceRef)
        self.assertEqual(ref.file, "a.py")
        self.assertEqual(ref.line_range, "1-2")
        self.assertEqual(ref.content_hash, "deadbeef")
        # benchmark.EvidenceRef intentionally has no `match` field -- v0.7's
        # schema is untouched by v0.8.
        self.assertFalse(hasattr(ref, "match"))


class DeterministicOutputTests(ContextReducerTestBase):
    def test_running_twice_on_the_same_repo_yields_identical_ranking(self):
        _write(self.repo, "src/session.py", "def handle_timeout():\n    pass\n")
        _write(self.repo, "src/other.py", "session\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "add")

        first = self._reduce()
        second = self._reduce()
        self.assertEqual(
            [(c.path, c.score) for c in first.candidates],
            [(c.path, c.score) for c in second.candidates],
        )


class NoMatchTests(ContextReducerTestBase):
    def test_zero_candidates_is_reported_honestly_not_papered_over(self):
        # Nothing in the repo matches any keyword and nothing is changed.
        result = self._reduce()
        self.assertEqual(result.candidates, [])
        self.assertEqual(result.confidence, "LOW")
        self.assertFalse(result.selection_incomplete)  # no truncation happened, just genuinely nothing found... but keywords existed
        # NOTE: keywords were extracted (session, handle_timeout) but found
        # nothing -- selection_incomplete reflects truncation/no-keywords,
        # not "found nothing despite trying"; zero found is its own honest
        # state (candidates == []), not disguised as either high or low
        # confidence success.


class AmbiguousHandlingTests(ContextReducerTestBase):
    def test_no_keywords_extracted_yields_medium_confidence_and_incomplete_flag(self):
        runstore.write_run_file(self.repo, self.run_id, "request_original.md", "何をすべきか、詳細は追って連絡します。\n")
        result = self._reduce()
        self.assertEqual(result.keywords, [])
        self.assertTrue(result.selection_incomplete)
        self.assertIn("キーワードを抽出できませんでした", "".join(result.notes))


class GeneratedAndBinaryFileHandlingTests(ContextReducerTestBase):
    def test_node_modules_path_is_excluded_from_filename_matching(self):
        _write(self.repo, "node_modules/session-lib/index.js", "session\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "vendor dep")

        result = self._reduce()
        paths = {c.path for c in result.candidates}
        self.assertNotIn("node_modules/session-lib/index.js", paths)

    def test_binary_extension_is_excluded(self):
        _write(self.repo, "assets/session_icon.png", "not really a png but has the right extension\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "asset")

        result = self._reduce()
        paths = {c.path for c in result.candidates}
        self.assertNotIn("assets/session_icon.png", paths)

    def test_read_text_sample_refuses_actual_binary_content(self):
        binary_path = os.path.join(self.repo, "weird_no_extension_session")
        with open(binary_path, "wb") as f:
            f.write(b"session\x00\x01\x02binarydata")
        self.assertIsNone(context_reducer.read_text_sample(binary_path, max_bytes=1000))


class ContextAccountingIntegrationTests(ContextReducerTestBase):
    def test_context_accounting_figures_are_estimated_tokens_from_measured_bytes(self):
        _write(self.repo, "src/session.py", "def handle_timeout():\n    pass\n" * 10)
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "add")

        result = self._reduce()
        ca = result.context_accounting
        self.assertIsInstance(ca, benchmark.ContextAccounting)
        self.assertEqual(ca.raw_candidate_context.provenance, "estimated")
        self.assertEqual(ca.deterministic_filtered_context.provenance, "estimated")
        self.assertEqual(ca.avoided_context.provenance, "derived")
        # The underlying byte counts are real/measured and kept alongside.
        self.assertGreaterEqual(result.accounting_figures.raw_candidate_bytes, result.accounting_figures.filtered_bytes)
        self.assertEqual(
            result.accounting_figures.avoided_bytes,
            result.accounting_figures.raw_candidate_bytes - result.accounting_figures.filtered_bytes,
        )

    def test_context_accounting_interops_with_v07_task_result(self):
        result = self._reduce()
        task_result = benchmark.TaskResult(
            task_id="t1", task_class="LOW", strategy_name="A", source="fixture",
            success=True, attempts=[], context_accounting=result.context_accounting,
        )
        restored = benchmark.TaskResult.from_dict(json.loads(json.dumps(task_result.to_dict())))
        self.assertEqual(
            restored.context_accounting.raw_candidate_context.value,
            result.context_accounting.raw_candidate_context.value,
        )

    def test_binary_and_vendor_files_never_inflate_avoided_context(self):
        # A large "binary" asset and a large vendor file must not count
        # toward raw_candidate_context (and therefore must not appear as
        # "avoided AI context" either) -- they were never eligible to be
        # sent to a cloud AI as text in the first place.
        _write(self.repo, "src/session.py", "session\n")  # small, eligible, matched
        _write(self.repo, "assets/big.png", "x" * 500_000)  # large, binary-extension, NOT eligible
        _write(self.repo, "node_modules/some-lib/index.js", "session\n" * 50_000)  # large, vendor, NOT eligible
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "add binary and vendor noise")

        result = self._reduce()
        fig = result.accounting_figures
        # The vendor/binary files are huge; if they leaked into raw/avoided
        # accounting the numbers would be dominated by them (>500KB). They
        # must not be, even though repository_total_bytes does include them.
        self.assertLess(fig.raw_candidate_bytes, 10_000)
        self.assertLess(fig.avoided_bytes, 10_000)
        self.assertGreater(fig.repository_total_bytes, 500_000)  # reference figure DOES include them

    def test_repository_total_bytes_is_never_used_in_the_reduction_math(self):
        _write(self.repo, "src/session.py", "session\n")
        with open(os.path.join(self.repo, "big_binary.zip"), "wb") as f:
            f.write(b"\x00" * 1_000_000)
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "add a huge tracked binary")

        result = self._reduce()
        fig = result.accounting_figures
        self.assertNotEqual(fig.raw_candidate_bytes, fig.repository_total_bytes)
        self.assertNotEqual(fig.avoided_bytes, fig.repository_total_bytes - fig.filtered_bytes)

    def test_changed_binary_candidate_is_listed_but_excluded_from_filtered_bytes(self):
        # A binary file that becomes a candidate via the changed_file
        # signal may legitimately appear in the candidate list (it *is*
        # relevant information), but its bytes must not count toward
        # deterministic_filtered_context -- that figure is specifically a
        # text-context budget, not "everything listed as relevant".
        _write(self.repo, "assets/icon.png", "not really png but has the extension\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "baseline")
        _write(self.repo, "assets/icon.png", "changed binary-ish content\n")

        result = self._reduce()
        paths = {c.path for c in result.candidates}
        self.assertIn("assets/icon.png", paths)  # still surfaced as relevant
        self.assertEqual(result.accounting_figures.filtered_bytes, 0)  # but not counted as text context


class SourceFilesUnmodifiedTests(ContextReducerTestBase):
    def test_reduce_context_does_not_modify_any_tracked_file(self):
        _write(self.repo, "src/session.py", "def handle_timeout():\n    pass\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "add")
        before = subprocess.run(["git", "status", "--short"], cwd=self.repo, capture_output=True, text=True).stdout

        self._reduce()

        after_tracked_only = subprocess.run(
            ["git", "status", "--short"], cwd=self.repo, capture_output=True, text=True,
        ).stdout
        # Only the run directory's own new output files may appear as
        # untracked additions; no tracked file may show as modified.
        for line in after_tracked_only.splitlines():
            self.assertFalse(line.startswith(" M "), f"a tracked file was modified: {line}")
        self.assertEqual(before, "")  # sanity: repo really was clean beforehand

    def test_context_reducer_never_constructs_a_raw_git_subprocess_call(self):
        # gitutil.py is the single place allowed to build `git <subcommand>`
        # argv lists, and is separately verified read-only by
        # test_agent_flow.NoDestructiveGitOperationsTests. This module
        # must delegate all git access to gitutil rather than building its
        # own -- checked by confirming it never spells the literal "git"
        # argv token at all (its only direct subprocess calls are to `rg`).
        with open(context_reducer.__file__, "r", encoding="utf-8") as f:
            source = f.read()
        self.assertNotIn('"git"', source)
        self.assertNotIn("'git'", source)


class AiAdapterNeverCalledTests(ContextReducerTestBase):
    def test_module_does_not_import_claude_or_codex_adapter(self):
        # Checks the module's actual namespace (what names it bound via
        # import), not its source text -- the docstrings legitimately
        # *mention* claude_adapter/codex_adapter by name to explain that
        # they are never imported, which a naive text search would
        # misflag as a violation.
        module_names = vars(context_reducer)
        self.assertNotIn("claude_adapter", module_names)
        self.assertNotIn("codex_adapter", module_names)

    def test_reduce_context_completes_without_touching_the_monkeypatched_boom(self):
        _write(self.repo, "src/session.py", "def handle_timeout():\n    pass\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "add")
        # setUp already made claude_adapter.invoke raise on any call --
        # simply completing without an AssertionError is the proof.
        self._reduce()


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
        raise AssertionError("context_reducer must never call claude_adapter.invoke")

    def test_context_reduce_cli_writes_both_output_files(self):
        import argparse
        from agent_flow import cli

        run_id = runstore.create_run(self.repo, "cli経由確認")
        runstore.write_run_file(self.repo, run_id, "request_original.md", REQUEST_TEXT)
        _write(self.repo, "src/session.py", "def handle_timeout():\n    pass\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "add")

        old_cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            rc = cli.cmd_context_reduce(argparse.Namespace(run_id=run_id))
            self.assertEqual(rc, 0)
        finally:
            os.chdir(old_cwd)

        candidates_path = runstore.run_path(self.repo, run_id, "context_candidates.json")
        packet_path = runstore.run_path(self.repo, run_id, "context_packet.md")
        self.assertTrue(os.path.exists(candidates_path))
        self.assertTrue(os.path.exists(packet_path))
        with open(candidates_path, encoding="utf-8") as f:
            data = json.load(f)
        self.assertIn("candidates", data)
        with open(packet_path, encoding="utf-8") as f:
            text = f.read()
        self.assertIn("CONTEXT CANDIDATE PACKET", text)

    def test_context_reduce_rejects_unknown_run_id(self):
        import argparse
        from agent_flow import cli

        old_cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            with self.assertRaises(SystemExit):
                cli.cmd_context_reduce(argparse.Namespace(run_id="does-not-exist"))
        finally:
            os.chdir(old_cwd)


class FastModeContextGatheringTests(ContextReducerTestBase):
    """v0.11: cli._gather_fast_mode_context() reuses this same reducer to
    embed real file content into the Codex prompt for the fast/routed
    (planner-skipping) path -- these tests are about that embedding step,
    not the reducer's ranking itself (covered above)."""

    def setUp(self):
        super().setUp()
        _write(self.repo, "session.py", "def handle_timeout():\n    pass\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "add session.py")

    def test_supplied_files_contain_real_content_of_a_ranked_candidate(self):
        from agent_flow import cli, config as config_mod
        result = cli._gather_fast_mode_context(self.repo, self.run_id, config_mod.DEFAULT_CONFIG)
        paths = [p for p, _ in result["supplied_files"]]
        self.assertIn("session.py", paths)
        content = dict(result["supplied_files"])["session.py"]
        self.assertIn("handle_timeout", content)

    def test_stats_byte_counts_are_internally_consistent(self):
        from agent_flow import cli, config as config_mod
        result = cli._gather_fast_mode_context(self.repo, self.run_id, config_mod.DEFAULT_CONFIG)
        stats = result["stats"]
        actual_supplied_bytes = sum(len(c.encode("utf-8")) for _, c in result["supplied_files"])
        self.assertEqual(stats["supplied_source_bytes"], actual_supplied_bytes)
        self.assertEqual(stats["supplied_file_count"], len(result["supplied_files"]))
        self.assertEqual(stats["context_packet_bytes"], len(result["context_packet_text"].encode("utf-8")))

    def test_supplied_files_never_exceed_the_fixed_file_and_byte_caps(self):
        from agent_flow import cli, config as config_mod
        # Add enough additional keyword-matching, non-generated files that
        # the reducer would rank more than the cap if nothing bounded it.
        for i in range(10):
            _write(self.repo, f"session_extra_{i}.py", "def handle_timeout():\n" + ("    x = 1\n" * 500))
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "more session files")
        result = cli._gather_fast_mode_context(self.repo, self.run_id, config_mod.DEFAULT_CONFIG)
        self.assertLessEqual(len(result["supplied_files"]), cli._FAST_MODE_MAX_SUPPLIED_FILES)
        self.assertLessEqual(result["stats"]["supplied_source_bytes"], cli._FAST_MODE_MAX_SUPPLIED_BYTES)

    def test_context_packet_md_is_a_pointer_summary_not_full_content(self):
        # The context_packet.md written alongside supplied_files stays the
        # existing lightweight pointer format (see render_context_packet's
        # own docstring) -- full content only goes into the prompt via
        # supplied_files, never duplicated into this file too.
        from agent_flow import cli, config as config_mod
        result = cli._gather_fast_mode_context(self.repo, self.run_id, config_mod.DEFAULT_CONFIG)
        self.assertIn("CONTEXT CANDIDATE PACKET", result["context_packet_text"])
        self.assertLess(len(result["context_packet_text"]), 4000)


if __name__ == "__main__":
    unittest.main()
