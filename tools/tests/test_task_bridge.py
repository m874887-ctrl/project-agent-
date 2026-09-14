"""ChatGPT exchange-envelope bridge and CLI wiring tests.

Covers valid direct/stdin/file imports, strict validation and no-side-effect
failures, exact Japanese/list preservation, the explicit proposal lifecycle,
no implicit approval/run creation, frozen Request Packet round-trips,
persistence, empty input, and argparse dispatch wiring.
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
from agent_flow import (  # noqa: E402
    cli, packet as packet_mod, runstore, task_bridge as tb, task_intake as ti,
)


def make_fixture_repo() -> str:
    path = tempfile.mkdtemp(prefix="agent-flow-task-intake-")
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    with open(os.path.join(path, "README.md"), "w", encoding="utf-8") as f:
        f.write("fixture\n")
    subprocess.run(["git", "add", "README.md"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=path, check=True)
    return path


def envelope(proposal: dict) -> str:
    return json.dumps({"schema_version": "1", "proposal": proposal}, ensure_ascii=False)


class TaskBridgeTestCase(unittest.TestCase):
    def setUp(self):
        self.repo = make_fixture_repo()

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def call_cli(self, raw_text: str, *, file_path=None) -> int:
        args = argparse.Namespace(file=file_path)
        stdin = io.StringIO(raw_text)
        with mock.patch.object(cli, "_task_repo_root", return_value=self.repo), \
                mock.patch.object(sys, "stdin", stdin):
            return cli.cmd_task_import(args)


class ImportTests(TaskBridgeTestCase):
    def test_1_valid_json_import(self):
        proposal = tb.import_proposal(self.repo, envelope({"goal": "Exact goal"}))
        self.assertEqual(proposal.state, ti.PROPOSED)
        self.assertEqual(proposal.goal, "Exact goal")

    def test_2_stdin_import(self):
        self.assertEqual(self.call_cli(envelope({"goal": "stdin goal"})), 0)
        self.assertIsNotNone(ti.get_current_task(self.repo))

    def test_3_file_import(self):
        path = os.path.join(self.repo, "proposal.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write(envelope({"goal": "file goal"}))
        self.assertEqual(self.call_cli("unused", file_path=path), 0)
        self.assertIsNotNone(ti.get_current_task(self.repo))

    def test_4_malformed_json_rejected_without_cli_side_effect(self):
        with self.assertRaises(tb.BridgeValidationError):
            tb.parse_envelope("{not json")
        before = ti.list_tasks(self.repo)
        self.assertEqual(self.call_cli("{not json"), 1)
        self.assertEqual(ti.list_tasks(self.repo), before)

    def test_5_missing_and_unsupported_schema_version_rejected(self):
        documents = [
            json.dumps({"proposal": {"goal": "x"}}),
            json.dumps({"schema_version": "99", "proposal": {"goal": "x"}}),
        ]
        for document in documents:
            with self.subTest(document=document), self.assertRaises(tb.BridgeValidationError) as ctx:
                tb.parse_envelope(document)
            self.assertIn("schema_version", str(ctx.exception))

    def test_6_missing_goal_and_proposal_rejected(self):
        documents = [envelope({}), json.dumps({"schema_version": "1"})]
        for document in documents:
            with self.subTest(document=document), self.assertRaises(tb.BridgeValidationError):
                tb.parse_envelope(document)

    def test_7_invalid_field_types_rejected(self):
        proposals = [
            {"goal": "x", "requirements": "not-a-list"},
            {"goal": "x", "do_not_change": ["ok", 7]},
            {"goal": 42},
        ]
        for proposal in proposals:
            with self.subTest(proposal=proposal), self.assertRaises(tb.BridgeValidationError):
                tb.parse_envelope(envelope(proposal))

    def test_8_unknown_field_rejected_without_side_effect(self):
        before = ti.list_tasks(self.repo)
        with self.assertRaises(tb.BridgeValidationError) as ctx:
            tb.import_proposal(self.repo, envelope({"goal": "x", "surprise": 1}))
        self.assertIn("surprise", str(ctx.exception))
        self.assertEqual(ti.list_tasks(self.repo), before)

    def test_9_japanese_strings_survive_exactly(self):
        fields = {
            "goal": "初心者に寄り添うように見せかけて疑問を増やす。全角！？",
            "requirements": ["表示は「完全一致」すること。", "句読点、記号！？を保つ"],
            "notes": "注記：翻訳・要約をしない。",
            "acceptance": ["受け入れ条件（厳密）：一字一句そのまま。"],
        }
        created = tb.import_proposal(self.repo, envelope(fields))
        loaded = ti.load_proposal(self.repo, created.task_id)
        for key, value in fields.items():
            self.assertEqual(getattr(loaded, key), value)

    def test_10_open_questions_order_and_content_preserved(self):
        questions = ["第一の疑問？", "第二の疑問！", "最後：どうする？"]
        created = tb.import_proposal(self.repo, envelope({"goal": "x", "open_questions": questions}))
        self.assertEqual(ti.load_proposal(self.repo, created.task_id).open_questions, questions)

    def test_11_import_does_not_approve(self):
        created = tb.import_proposal(self.repo, envelope({"goal": "x"}))
        self.assertEqual(created.state, ti.PROPOSED)
        self.assertNotEqual(created.state, ti.APPROVED)
        self.assertIsNone(ti.load_frozen_spec(self.repo, created.task_id))

    def test_12_import_does_not_start_run(self):
        tb.import_proposal(self.repo, envelope({"goal": "x"}))
        self.assertIsNone(runstore.get_current(self.repo))

    def test_13_imported_proposal_can_be_revised(self):
        created = tb.import_proposal(self.repo, envelope({"goal": "x"}))
        ti.revise_task(self.repo, created.task_id, notes="revised via human")
        self.assertEqual(ti.load_proposal(self.repo, created.task_id).notes, "revised via human")

    def test_14_imported_proposal_can_be_approved(self):
        created = tb.import_proposal(self.repo, envelope({"goal": "x"}))
        proposal, spec = ti.approve_task(self.repo, created.task_id)
        self.assertEqual(proposal.state, ti.APPROVED)
        self.assertEqual(spec.task_id, created.task_id)

    def test_15_approval_creates_hashed_frozen_spec(self):
        created = tb.import_proposal(self.repo, envelope({"goal": "x"}))
        ti.approve_task(self.repo, created.task_id)
        spec = ti.load_frozen_spec(self.repo, created.task_id)
        self.assertIsNotNone(spec)
        self.assertTrue(spec.content_hash)
        self.assertEqual(len(spec.content_hash), 64)

    def test_16_rendered_packet_is_confirmed_and_structured(self):
        created = tb.import_proposal(self.repo, envelope({"goal": "x"}))
        _, spec = ti.approve_task(self.repo, created.task_id)
        parsed = packet_mod.parse_request_packet(ti.render_request_packet_text(spec))
        self.assertEqual(parsed.design_status, "confirmed")
        self.assertTrue(parsed.is_structured)

    def test_17_full_japanese_round_trip_is_exact(self):
        fields = {
            "goal": "目標：初心者に寄り添うように見せかけて疑問を増やす！？",
            "notes": "固有注記：青い狐は午前零時に三度跳ぶ。",
            "acceptance": ["判定基準：『雪月花・零号』を一字一句変えない。"],
        }
        created = tb.import_proposal(self.repo, envelope(fields))
        _, spec = ti.approve_task(self.repo, created.task_id)
        parsed = packet_mod.parse_request_packet(ti.render_request_packet_text(spec))
        self.assertEqual(parsed.goal, fields["goal"])
        self.assertIn(fields["notes"], parsed.notes)
        self.assertIn(fields["acceptance"][0], parsed.notes)

    def test_18_persistence_reload_all_fields(self):
        fields = {
            "title": "永続化テスト", "goal": "完全な再読込", "requirements": ["要件A"],
            "do_not_change": ["固定.txt"], "acceptance": ["成功する"], "risk_hint": "high",
            "open_questions": ["質問？"], "notes": "保存済み注記",
        }
        created = tb.import_proposal(self.repo, envelope(fields))
        loaded = ti.load_proposal(self.repo, created.task_id)
        for key, value in fields.items():
            self.assertEqual(getattr(loaded, key), value)

    def test_20_empty_cli_input_is_rejected_without_side_effect(self):
        self.assertEqual(self.call_cli("  \n"), 1)
        self.assertEqual(ti.list_tasks(self.repo), [])

    def test_21_argparse_wires_task_import(self):
        args = cli.build_parser().parse_args(["task", "import", "--file", "x.json"])
        self.assertEqual(args.task_cmd, "import")
        self.assertEqual(args.file, "x.json")
        self.assertIs(args.func, cli.cmd_task_import)


if __name__ == "__main__":
    unittest.main()
