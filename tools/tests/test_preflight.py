"""Regression tests for preflight R07b and R09c risk classification.

Run from ``tools/`` with::

    python3 -m unittest tests.test_preflight -v
"""
from __future__ import annotations

import os
import unittest

from agent_flow import config as config_mod
from agent_flow import packet, preflight


REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def evaluate_packet(*, goal: str, requirements: list[str], do_not_change: list[str]):
    raw = "\n".join(
        [
            packet.REQUEST_START,
            "title: preflight regression fixture",
            "priority: low",
            "goal:",
            goal,
            "requirements:",
            *(f"- {item}" for item in requirements),
            "do_not_change:",
            *(f"- {item}" for item in do_not_change),
            "design_status: confirmed",
            "notes: deterministic unittest fixture",
            packet.REQUEST_END,
        ]
    )
    request = packet.parse_request_packet(raw)
    config = config_mod.load_config(REPO_ROOT)
    return preflight.evaluate(request, repo_root=REPO_ROOT, config=config)


def rule_ids(result: preflight.PreflightResult) -> set[str]:
    return {signal.rule_id for signal in result.signals}


class PreflightRegressionTests(unittest.TestCase):
    def test_r04b_does_not_escalate_six_requirements_in_single_directory(self):
        result = evaluate_packet(
            goal="単一ディレクトリ内の変更要求数だけでは対象範囲を広いと判定しない。",
            requirements=[
                f"tools/tests/test_{name}.py に回帰テストを追加する"
                for name in ("agent_flow", "benchmark", "dashboard", "doctor", "pilot", "routing")
            ],
            do_not_change=["tools/agent_flow/preflight.py は変更しない"],
        )

        self.assertNotIn("R04b_breadth_medium", rule_ids(result))

    def test_r04b_escalates_scope_across_two_directories(self):
        result = evaluate_packet(
            goal="複数ディレクトリに跨る変更要求を対象範囲が広いと判定する。",
            requirements=[
                "tools/tests/test_preflight.py に回帰テストを追加する",
                "docs/AI_HANDOFF.md を更新する",
            ],
            do_not_change=["DESIGN.md の既存仕様は変更しない"],
        )

        self.assertIn("R04b_breadth_medium", rule_ids(result))

    def test_r04b_does_not_escalate_five_requirements(self):
        result = evaluate_packet(
            goal="限定された変更要求数では対象範囲を広いと判定しない。",
            requirements=[
                f"tools/tests/test_{name}.py に回帰テストを追加する"
                for name in ("agent_flow", "benchmark", "dashboard", "doctor", "pilot")
            ],
            do_not_change=["tools/agent_flow/preflight.py は変更しない"],
        )

        self.assertNotIn("R04b_breadth_medium", rule_ids(result))

    def test_r04a_escalates_ten_or_more_requirements(self):
        result = evaluate_packet(
            goal="要求数が高リスク閾値以上なら対象範囲が大きいと判定する。",
            requirements=[
                f"tools/tests/test_preflight.py に回帰テストケース{i}を追加する"
                for i in range(10)
            ],
            do_not_change=["tools/agent_flow/preflight.py は変更しない"],
        )

        self.assertIn("R04a_breadth_high", rule_ids(result))

    def test_r07b_does_not_escalate_protected_orchestrator_path(self):
        result = evaluate_packet(
            goal="既存の静的risk判定について回帰テストで現在の挙動を確認する。",
            requirements=["tools/tests/test_preflight.py に回帰テストを追加する"],
            do_not_change=["既存の tools/agent_flow/preflight.py は変更しない"],
        )

        self.assertNotEqual(preflight.RISK_HIGH, result.risk)
        self.assertNotIn("R07b_orchestrator", rule_ids(result))

    def test_r07b_escalates_orchestrator_edit_target(self):
        result = evaluate_packet(
            goal="オーケストレーターの静的risk判定を明示された要件どおりに保守する。",
            requirements=["tools/agent_flow/preflight.py を修正する"],
            do_not_change=["DESIGN.md の既存仕様は変更しない"],
        )

        self.assertEqual(preflight.RISK_HIGH, result.risk)
        self.assertIn("R07b_orchestrator", rule_ids(result))

    def test_r09c_allows_append_only_with_existing_scope_protection(self):
        result = evaluate_packet(
            goal="preflightの安全な追記要求が自己矛盾と誤判定されないことを確認する。",
            requirements=["tools/tests/test_preflight.py に新規テストを追加する"],
            do_not_change=["tools/tests/test_preflight.py の既存テストは変更しない"],
        )

        self.assertNotEqual(preflight.RISK_HIGH, result.risk)
        self.assertNotIn("R09c_self_contradiction", rule_ids(result))

    def test_r09c_escalates_same_path_without_safe_scopes(self):
        result = evaluate_packet(
            goal="同じ対象への相反する指示をHIGHへ昇格できることを確認する。",
            requirements=["tools/tests/test_preflight.py を更新する"],
            do_not_change=["tools/tests/test_preflight.py は変更しない"],
        )

        self.assertEqual(preflight.RISK_HIGH, result.risk)
        self.assertIn("R09c_self_contradiction", rule_ids(result))

    def test_r10c_allows_fixed_enumeration_in_goal(self):
        result = evaluate_packet(
            goal="unit test、selftest等の固定された検証項目を実行する。",
            requirements=["既存のテスト結果を確認する"],
            do_not_change=["既存の実装ファイルは変更しない"],
        )

        self.assertNotIn("R10c_vague_marker", rule_ids(result))

    def test_r10c_allows_concrete_file_enumeration_in_goal(self):
        result = evaluate_packet(
            goal="README.md、DESIGN.md等の具体的なファイルを確認する。",
            requirements=["指定されたファイルの内容を確認する"],
            do_not_change=["既存のファイルは変更しない"],
        )

        self.assertNotIn("R10c_vague_marker", rule_ids(result))

    def test_r10c_detects_required_scope_expansion_in_goal(self):
        result = evaluate_packet(
            goal="必要なファイル等を更新して動作を確認する。",
            requirements=["対象範囲の判定結果を確認する"],
            do_not_change=["既存の仕様は変更しない"],
        )

        self.assertIn("R10c_vague_marker", rule_ids(result))

    def test_r10c_detects_related_scope_expansion_in_goal(self):
        result = evaluate_packet(
            goal="関連箇所などを修正して回帰を防止する。",
            requirements=["対象範囲の判定結果を確認する"],
            do_not_change=["既存の仕様は変更しない"],
        )

        self.assertIn("R10c_vague_marker", rule_ids(result))

    def test_r11_allows_explicitly_created_missing_path(self):
        result = evaluate_packet(
            goal="存在しないテストファイルを新規作成する要求の判定を確認する。",
            requirements=["tools/tests/test_example_r11.py を新規作成する"],
            do_not_change=["既存のテストファイルは変更しない"],
        )

        self.assertNotIn("R11_missing_path", rule_ids(result))

    def test_r11_escalates_missing_path_referenced_without_creation_term(self):
        result = evaluate_packet(
            goal="存在しないモジュールを参照して動作を確認する。",
            requirements=["tools/agent_flow/nonexistent_module_r11.py を参照して動作を確認する"],
            do_not_change=["既存の実装ファイルは変更しない"],
        )

        self.assertIn("R11_missing_path", rule_ids(result))

    def test_r11_escalates_ambiguous_missing_path(self):
        result = evaluate_packet(
            goal="存在しないモジュールに関する調査を行う。",
            requirements=["tools/agent_flow/ambiguous_module_r11.py に関する調査を行う"],
            do_not_change=["既存の実装ファイルは変更しない"],
        )

        self.assertIn("R11_missing_path", rule_ids(result))

    def test_r11_creation_verb_exempts_missing_path(self):
        dummy_path = "tools/tests/new_creation_verb_r11.py"
        result = evaluate_packet(
            goal="指定したテストファイルを新設する要求の判定を確認する。",
            requirements=[f"{dummy_path} を新設する"],
            do_not_change=["既存のテストファイルは変更しない"],
        )

        self.assertNotIn("R11_missing_path", rule_ids(result))

    def test_r11_without_creation_verb_keeps_missing_path_detection(self):
        dummy_path = "tools/agent_flow/missing_without_creation_verb_r11.py"
        result = evaluate_packet(
            goal="指定したモジュールを参照して動作を確認する。",
            requirements=[f"{dummy_path} を参照して動作を確認する"],
            do_not_change=["既存の実装ファイルは変更しない"],
        )

        self.assertIn("R11_missing_path", rule_ids(result))

    def test_r11_ambiguous_reference_keeps_missing_path_detection(self):
        dummy_path = "tools/agent_flow/ambiguous_reference_r11.py"
        result = evaluate_packet(
            goal="指定したモジュールに関する調査を行う。",
            requirements=[f"{dummy_path} に関する調査を行う"],
            do_not_change=["既存の実装ファイルは変更しない"],
        )

        self.assertIn("R11_missing_path", rule_ids(result))


if __name__ == "__main__":
    unittest.main()
