"""Japanese human-facing labels (v1.4, human_labels.py).

Every label must keep the raw enum value alongside the Japanese word
(never replace it), and must never raise or go blank for an
unrecognized value -- a future new enum member must still be visible,
just not yet translated. No AI calls; pure function tests."""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from agent_flow import human_labels as hl  # noqa: E402


class RiskLabelTests(unittest.TestCase):
    def test_known_values(self):
        self.assertEqual(hl.label_risk("LOW"), "低 (LOW)")
        self.assertEqual(hl.label_risk("MEDIUM"), "中 (MEDIUM)")
        self.assertEqual(hl.label_risk("HIGH"), "高 (HIGH)")
        self.assertEqual(hl.label_risk("UNKNOWN"), "不明 (UNKNOWN)")

    def test_unrecognized_value_falls_back_without_raising(self):
        self.assertEqual(hl.label_risk("SOMETHING_NEW"), "SOMETHING_NEW (SOMETHING_NEW)")

    def test_none_is_safe(self):
        self.assertEqual(hl.label_risk(None), "不明 (未設定)")


class RunStateLabelTests(unittest.TestCase):
    def test_known_values(self):
        self.assertEqual(hl.label_run_state("RUNNING"), "実行中 (RUNNING)")
        self.assertEqual(hl.label_run_state("PAUSED"), "一時停止 (PAUSED)")
        self.assertEqual(hl.label_run_state("FINALIZING"), "終了処理中 (FINALIZING)")
        self.assertEqual(hl.label_run_state("DONE"), "完了 (DONE)")
        self.assertEqual(hl.label_run_state("FAILED"), "失敗 (FAILED)")
        self.assertEqual(hl.label_run_state("HUMAN_REQUIRED"), "要人間判断 (HUMAN_REQUIRED)")

    def test_unrecognized_value_falls_back(self):
        self.assertEqual(hl.label_run_state("NEW_STATE"), "NEW_STATE (NEW_STATE)")


class PressureLabelTests(unittest.TestCase):
    def test_known_values(self):
        self.assertEqual(hl.label_pressure("NORMAL"), "通常 (NORMAL)")
        self.assertEqual(hl.label_pressure("ELEVATED"), "上昇 (ELEVATED)")
        self.assertEqual(hl.label_pressure("HIGH"), "高 (HIGH)")


class ResourceSourceLabelTests(unittest.TestCase):
    def test_known_values(self):
        self.assertEqual(hl.label_resource_source("manual"), "手動 (manual)")
        self.assertEqual(hl.label_resource_source("scheduled_reset"), "定期リセット (scheduled_reset)")

    def test_none_is_mise_na_setting_not_a_guess(self):
        self.assertEqual(hl.label_resource_source(None), "未設定")

    def test_unrecognized_value_falls_back(self):
        self.assertEqual(hl.label_resource_source("weird_source"), "weird_source (weird_source)")


class ProviderHealthLabelTests(unittest.TestCase):
    def test_known_values(self):
        self.assertEqual(hl.label_provider_health("AVAILABLE"), "利用可能 (AVAILABLE)")
        self.assertEqual(hl.label_provider_health("MISCONFIGURED"), "設定不整合 (MISCONFIGURED)")
        self.assertEqual(hl.label_provider_health("UNAVAILABLE"), "利用不可 (UNAVAILABLE)")
        self.assertEqual(hl.label_provider_health("UNKNOWN"), "不明 (UNKNOWN)")


class TaskStateLabelTests(unittest.TestCase):
    def test_known_values(self):
        self.assertEqual(hl.label_task_state("DISCUSSING"), "検討中 (DISCUSSING)")
        self.assertEqual(hl.label_task_state("PROPOSED"), "提案済み (PROPOSED)")
        self.assertEqual(hl.label_task_state("NEEDS_REVISION"), "要修正 (NEEDS_REVISION)")
        self.assertEqual(hl.label_task_state("APPROVED"), "承認済み (APPROVED)")


class BoolLabelTests(unittest.TestCase):
    def test_true_false(self):
        self.assertEqual(hl.label_bool(True), "あり")
        self.assertEqual(hl.label_bool(False), "なし")

    def test_non_bool_is_unknown(self):
        self.assertEqual(hl.label_bool(None), "不明")
        self.assertEqual(hl.label_bool("not a bool"), "不明")


if __name__ == "__main__":
    unittest.main()
