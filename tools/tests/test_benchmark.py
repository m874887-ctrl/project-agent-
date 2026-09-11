"""Self-tests for the Sustained Throughput Benchmark (v0.7).

No real AI is called anywhere in this file. Most tests construct
benchmark.TaskResult/TaskAttempt records directly (pure data, no git repo
needed); a few build a disposable git repo (via make_fixture_repo, shared
with test_agent_flow.py's convention) to exercise import_measured_run
against a real agent-flow run's recorded metadata.

Run with:
    python3 -m unittest discover -s tools/tests
or:
    ./tools/agent-flow selftest
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from agent_flow import benchmark, config as config_mod, runstore  # noqa: E402

# Reuse test_agent_flow's disposable-repo helper rather than duplicating it.
from test_agent_flow import make_fixture_repo  # noqa: E402


def _attempt(model, stage_index, cost, **kw):
    return benchmark.TaskAttempt(model=model, stage_index=stage_index, cost_usd=cost, **kw)


def _result(task_id, task_class, strategy_name, source, success, attempts, **kw):
    return benchmark.TaskResult(
        task_id=task_id, task_class=task_class, strategy_name=strategy_name,
        source=source, success=success, attempts=attempts, **kw,
    )


class TaskAndStrategyShapeTests(unittest.TestCase):
    def test_unknown_task_class_is_rejected(self):
        with self.assertRaises(ValueError):
            benchmark.BenchmarkTask(task_id="x", title="x", task_class="ULTRA_HIGH")

    def test_unknown_source_is_rejected(self):
        with self.assertRaises(ValueError):
            _result("t1", "LOW", "A", "guessed", True, [_attempt("sonnet", 0, 0.1)])

    def test_task_classes_are_extensible_without_touching_other_constants(self):
        self.assertIn("TRIVIAL", benchmark.TASK_CLASSES)
        self.assertIn("LOW", benchmark.TASK_CLASSES)
        self.assertIn("MEDIUM", benchmark.TASK_CLASSES)
        # HIGH is documented as a future extension of this tuple, not yet present.
        self.assertNotIn("HIGH", benchmark.TASK_CLASSES)

    def test_load_strategies_reads_config_without_hardcoding_model_names(self):
        config = {"benchmark": {"strategies": {
            "Z": {"label": "custom", "chain": ["some-future-model", "another-model"]},
        }}}
        strategies = benchmark.load_strategies(config)
        self.assertEqual(set(strategies.keys()), {"Z"})
        self.assertEqual(strategies["Z"].chain, ("some-future-model", "another-model"))

    def test_default_config_defines_the_four_example_strategies(self):
        strategies = benchmark.load_strategies(config_mod.DEFAULT_CONFIG)
        self.assertEqual(set(strategies.keys()), {"A", "B", "C", "D"})
        self.assertEqual(strategies["A"].chain, ("sonnet",))
        self.assertEqual(strategies["D"].chain, ("haiku", "sonnet", "opus"))

    def test_is_expensive_stage_is_purely_structural(self):
        s = benchmark.Strategy(name="D", label="", chain=("haiku", "sonnet", "opus"))
        self.assertFalse(s.is_expensive_stage(0))
        self.assertTrue(s.is_expensive_stage(1))
        self.assertTrue(s.is_expensive_stage(2))


class SingleModelStrategyAggregationTests(unittest.TestCase):
    """単一モデルのみのstrategy（chainの長さ1、1回の呼び出しで完結）の集計。"""

    def test_single_attempt_success_aggregates_cleanly(self):
        results = [
            _result("t1", "LOW", "A", "fixture", True, [_attempt("sonnet", 0, 0.10)]),
            _result("t2", "LOW", "A", "fixture", True, [_attempt("sonnet", 0, 0.20)]),
        ]
        report = benchmark.aggregate_strategy(results)
        self.assertEqual(report.tasks, 2)
        self.assertEqual(report.successful, 2)
        self.assertEqual(report.failed, 0)
        self.assertEqual(report.total_cost_usd, 0.30)
        self.assertEqual(report.average_total_cost_per_successful_task, 0.15)
        self.assertEqual(report.successful_tasks_per_dollar, round(2 / 0.30, 6))
        self.assertEqual(report.expensive_model_calls, 0)  # chain[0]-only strategy


class FallbackAndEscalationTotalCostTests(unittest.TestCase):
    """「Haiku $0.03 fail -> Sonnet $0.18 pass -> total $0.21」を、
    Haikuの$0.03だけを見て評価しないことの確認。"""

    def test_fallback_total_cost_sums_every_stage_not_just_the_first(self):
        r = _result(
            "t1", "LOW", "B", "fixture", True,
            [_attempt("haiku", 0, 0.03), _attempt("sonnet", 1, 0.18)],
        )
        self.assertEqual(r.total_cost_usd, 0.21)
        self.assertEqual(r.expensive_model_calls, 1)  # only the sonnet fallback counts

    def test_escalation_total_cost_sums_every_stage(self):
        r = _result(
            "t1", "MEDIUM", "C", "fixture", True,
            [_attempt("sonnet", 0, 0.18), _attempt("sonnet", 0, 0.05), _attempt("opus", 1, 0.40)],
        )
        # Two sonnet attempts (initial + one fix round) plus one opus escalation.
        self.assertAlmostEqual(r.total_cost_usd, 0.63)
        self.assertEqual(r.expensive_model_calls, 1)

    def test_aggregate_reflects_full_fallback_cost_not_cheapest_stage_alone(self):
        cheap_only = _result("t_cheap", "LOW", "B", "fixture", True, [_attempt("haiku", 0, 0.03)])
        needed_fallback = _result(
            "t_fallback", "LOW", "B", "fixture", True,
            [_attempt("haiku", 0, 0.03), _attempt("sonnet", 1, 0.18)],
        )
        report = benchmark.aggregate_strategy([cheap_only, needed_fallback])
        # Naively summing only the first stage would give 0.06; the true
        # total must include the fallback's sonnet cost.
        self.assertAlmostEqual(report.total_cost_usd, 0.24)
        self.assertNotAlmostEqual(report.total_cost_usd, 0.06)


class FailedTaskHandlingTests(unittest.TestCase):
    def test_failed_task_counted_but_excluded_from_success_cost_stats(self):
        results = [
            _result("t1", "LOW", "A", "fixture", True, [_attempt("sonnet", 0, 0.10)]),
            _result("t2", "LOW", "A", "fixture", False, [_attempt("sonnet", 0, 0.10)]),
        ]
        report = benchmark.aggregate_strategy(results)
        self.assertEqual(report.tasks, 2)
        self.assertEqual(report.successful, 1)
        self.assertEqual(report.failed, 1)
        # total_cost_usd covers both (the failed attempt was still money spent).
        self.assertAlmostEqual(report.total_cost_usd, 0.20)
        # but average_total_cost_per_successful_task is over successes only.
        self.assertAlmostEqual(report.average_total_cost_per_successful_task, 0.10)

    def test_all_failed_yields_unknown_success_cost_metrics_not_zero(self):
        results = [_result("t1", "LOW", "A", "fixture", False, [_attempt("sonnet", 0, 0.10)])]
        report = benchmark.aggregate_strategy(results)
        self.assertEqual(report.successful, 0)
        # Must be "unknown" (no successes to average), never fabricated 0.
        self.assertEqual(report.average_total_cost_per_successful_task, benchmark.UNKNOWN)
        self.assertEqual(report.successful_tasks_per_dollar, benchmark.UNKNOWN)


class SuccessfulTasksPerDollarTests(unittest.TestCase):
    def test_computed_from_successful_tasks_and_their_total_cost(self):
        results = [
            _result("t1", "LOW", "A", "fixture", True, [_attempt("sonnet", 0, 0.5)]),
            _result("t2", "LOW", "A", "fixture", True, [_attempt("sonnet", 0, 0.5)]),
        ]
        report = benchmark.aggregate_strategy(results)
        self.assertEqual(report.successful_tasks_per_dollar, 2.0)

    def test_zero_cost_success_does_not_divide_by_zero(self):
        results = [_result("t1", "LOW", "A", "fixture", True, [_attempt("sonnet", 0, 0)])]
        report = benchmark.aggregate_strategy(results)
        # A real, known $0 -- must not crash, and must not be reported as
        # the generic UNKNOWN (that would conflate "genuinely free" with
        # "cost not recorded").
        self.assertEqual(report.successful_tasks_per_dollar, benchmark.ZERO_COST_LABEL)
        self.assertNotEqual(report.successful_tasks_per_dollar, benchmark.UNKNOWN)
        # average_total_cost_per_successful_task is a plain, correct 0 --
        # not "unknown" either (the cost really is known to be zero).
        self.assertEqual(report.average_total_cost_per_successful_task, 0)

    def test_zero_measured_cost_is_distinguishable_from_unknown_cost(self):
        zero_cost = _result("t1", "LOW", "A", "fixture", True, [_attempt("sonnet", 0, 0)])
        unknown_cost = _result("t2", "LOW", "B", "fixture", True, [_attempt("sonnet", 0, benchmark.UNKNOWN)])
        zero_report = benchmark.aggregate_strategy([zero_cost])
        unknown_report = benchmark.aggregate_strategy([unknown_cost])
        self.assertEqual(zero_report.successful_tasks_per_dollar, benchmark.ZERO_COST_LABEL)
        self.assertEqual(unknown_report.successful_tasks_per_dollar, benchmark.UNKNOWN)
        self.assertNotEqual(zero_report.successful_tasks_per_dollar, unknown_report.successful_tasks_per_dollar)


class BudgetSimulationTests(unittest.TestCase):
    def test_completions_stop_when_budget_would_be_exceeded(self):
        results = [
            _result("t1", "LOW", "A", "fixture", True, [_attempt("sonnet", 0, 0.4)],
                    experiment_metadata={"order": 1}),
            _result("t2", "LOW", "A", "fixture", True, [_attempt("sonnet", 0, 0.4)],
                    experiment_metadata={"order": 2}),
            _result("t3", "LOW", "A", "fixture", True, [_attempt("sonnet", 0, 0.4)],
                    experiment_metadata={"order": 3}),
        ]
        sim = benchmark.simulate_budget_completions(results, 1.0)
        self.assertEqual(sim["completed_tasks"], 2)  # 0.4+0.4=0.8 fits, +0.4=1.2 does not
        self.assertAlmostEqual(sim["spent_usd"], 0.8)
        self.assertFalse(sim["capped_by_unknown_cost"])

    def test_failed_task_still_consumes_budget_but_does_not_count_as_completed(self):
        results = [
            _result("t1", "LOW", "A", "fixture", False, [_attempt("sonnet", 0, 0.5)],
                    experiment_metadata={"order": 1}),
            _result("t2", "LOW", "A", "fixture", True, [_attempt("sonnet", 0, 0.4)],
                    experiment_metadata={"order": 2}),
        ]
        sim = benchmark.simulate_budget_completions(results, 1.0)
        self.assertEqual(sim["completed_tasks"], 1)
        self.assertAlmostEqual(sim["spent_usd"], 0.9)

    def test_unknown_cost_task_caps_the_simulation_instead_of_being_skipped(self):
        results = [
            _result("t1", "LOW", "A", "fixture", True, [_attempt("sonnet", 0, 0.2)],
                    experiment_metadata={"order": 1}),
            _result("t2", "LOW", "A", "fixture", True, [],  # no attempts -> total_cost_usd is "unknown"
                    experiment_metadata={"order": 2}),
            _result("t3", "LOW", "A", "fixture", True, [_attempt("sonnet", 0, 0.2)],
                    experiment_metadata={"order": 3}),
        ]
        sim = benchmark.simulate_budget_completions(results, 10.0)
        self.assertTrue(sim["capped_by_unknown_cost"])
        self.assertEqual(sim["completed_tasks"], 1)  # only t1, before hitting the unknown one

    def test_missing_order_sorts_last_not_first(self):
        no_order = _result("t_noorder", "LOW", "A", "fixture", True, [_attempt("sonnet", 0, 0.1)])
        ordered = _result("t_ordered", "LOW", "A", "fixture", True, [_attempt("sonnet", 0, 0.1)],
                           experiment_metadata={"order": 1})
        sim = benchmark.simulate_budget_completions([no_order, ordered], 0.1)
        # Only one task's worth of budget -- must be the one with an
        # explicit order, not whichever happened to be first in the list.
        self.assertEqual(sim["completed_tasks"], 1)
        self.assertAlmostEqual(sim["spent_usd"], 0.1)


class HumanInterventionAggregationTests(unittest.TestCase):
    def test_human_interventions_per_successful_task_is_averaged_over_successes(self):
        results = [
            _result("t1", "LOW", "A", "fixture", True, [_attempt("sonnet", 0, 0.1)],
                    human_total_interventions=0),
            _result("t2", "LOW", "A", "fixture", True, [_attempt("sonnet", 0, 0.1)],
                    human_total_interventions=2),
        ]
        report = benchmark.aggregate_strategy(results)
        self.assertEqual(report.human_interventions_per_successful_task, 1.0)

    def test_same_success_rate_different_human_load_is_visible(self):
        low_touch = [
            _result(f"t{i}", "LOW", "A", "fixture", True, [_attempt("sonnet", 0, 0.1)],
                    human_total_interventions=0)
            for i in range(3)
        ]
        high_touch = [
            _result(f"t{i}", "LOW", "D", "fixture", True, [_attempt("opus", 0, 0.1)],
                    human_total_interventions=3)
            for i in range(3)
        ]
        report_low = benchmark.aggregate_strategy(low_touch)
        report_high = benchmark.aggregate_strategy(high_touch)
        self.assertEqual(report_low.successful, report_high.successful)  # same success rate
        self.assertLess(
            report_low.human_interventions_per_successful_task,
            report_high.human_interventions_per_successful_task,
        )  # but the human load is visibly different


class UnknownMetricHandlingTests(unittest.TestCase):
    def test_missing_cost_makes_total_cost_unknown_not_zero(self):
        r = _result("t1", "LOW", "A", "fixture", True, [_attempt("sonnet", 0, benchmark.UNKNOWN)])
        self.assertEqual(r.total_cost_usd, benchmark.UNKNOWN)

    def test_no_attempts_makes_total_cost_unknown(self):
        r = _result("t1", "LOW", "A", "fixture", True, [])
        self.assertEqual(r.total_cost_usd, benchmark.UNKNOWN)

    def test_partial_unknown_cost_in_a_group_makes_aggregate_total_unknown(self):
        results = [
            _result("t1", "LOW", "A", "fixture", True, [_attempt("sonnet", 0, 0.1)]),
            _result("t2", "LOW", "A", "fixture", True, [_attempt("sonnet", 0, benchmark.UNKNOWN)]),
        ]
        report = benchmark.aggregate_strategy(results)
        self.assertEqual(report.total_cost_usd, benchmark.UNKNOWN)  # never a partial sum

    def test_stats_report_how_many_values_were_unknown(self):
        stats = benchmark._stats([1.0, benchmark.UNKNOWN, 3.0])
        self.assertEqual(stats["n"], 2)
        self.assertEqual(stats["n_unknown"], 1)
        self.assertEqual(stats["mean"], 2.0)


class SourceDistinctionTests(unittest.TestCase):
    """measured/fixture/simulatedを混同・混在集計しないこと。"""

    def test_mixed_sources_are_rejected_by_aggregate(self):
        results = [
            _result("t1", "LOW", "A", "measured", True, [_attempt("sonnet", 0, 0.1)]),
            _result("t2", "LOW", "A", "fixture", True, [_attempt("sonnet", 0, 0.1)]),
        ]
        with self.assertRaises(ValueError):
            benchmark.aggregate_strategy(results)

    def test_mixed_strategies_are_rejected_by_aggregate(self):
        results = [
            _result("t1", "LOW", "A", "fixture", True, [_attempt("sonnet", 0, 0.1)]),
            _result("t2", "LOW", "B", "fixture", True, [_attempt("sonnet", 0, 0.1)]),
        ]
        with self.assertRaises(ValueError):
            benchmark.aggregate_strategy(results)

    def test_single_source_datasets_aggregate_independently(self):
        measured = [_result("t1", "LOW", "A", "measured", True, [_attempt("sonnet", 0, 0.1)])]
        simulated = [_result("t1", "LOW", "A", "simulated", True, [_attempt("sonnet", 0, 999.0)])]
        report_m = benchmark.aggregate_strategy(measured)
        report_s = benchmark.aggregate_strategy(simulated)
        self.assertEqual(report_m.source, "measured")
        self.assertEqual(report_s.source, "simulated")
        self.assertNotEqual(report_m.total_cost_usd, report_s.total_cost_usd)

    def test_to_dict_from_dict_round_trip_preserves_source(self):
        r = _result("t1", "LOW", "A", "simulated", True, [_attempt("sonnet", 0, 0.1)])
        restored = benchmark.TaskResult.from_dict(json.loads(json.dumps(r.to_dict())))
        self.assertEqual(restored.source, "simulated")
        self.assertEqual(restored.total_cost_usd, 0.1)


class TaskClassBreakdownTests(unittest.TestCase):
    def test_by_task_class_reports_separate_counts_and_cost(self):
        results = [
            _result("t1", "TRIVIAL", "A", "fixture", True, [_attempt("sonnet", 0, 0.01)]),
            _result("t2", "LOW", "A", "fixture", True, [_attempt("sonnet", 0, 0.10)]),
            _result("t3", "MEDIUM", "A", "fixture", False, [_attempt("sonnet", 0, 0.30)]),
        ]
        report = benchmark.aggregate_strategy(results)
        self.assertEqual(report.by_task_class["TRIVIAL"], {"tasks": 1, "successful": 1, "total_cost_usd": 0.01})
        self.assertEqual(report.by_task_class["LOW"], {"tasks": 1, "successful": 1, "total_cost_usd": 0.10})
        self.assertEqual(report.by_task_class["MEDIUM"]["successful"], 0)
        self.assertNotIn("HIGH", report.by_task_class)  # not present in this dataset


class ImportMeasuredRunCompatibilityTests(unittest.TestCase):
    """既存metrics(v0.3〜v0.6.2)と整合すること。実AIは呼ばない
    （token_usage_by_callを直接メタデータへ書き込むだけ）。"""

    def setUp(self):
        self.repo = make_fixture_repo()

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def _run_with(self, *, final_status, calls, extra_metrics=None, escalation_state=None):
        run_id = runstore.create_run(self.repo, "benchmark互換確認")
        meta = runstore.load_metadata(self.repo, run_id)
        meta.setdefault("metrics", {})
        meta["metrics"]["token_usage_by_call"] = calls
        if extra_metrics:
            meta["metrics"].update(extra_metrics)
        meta["final_status"] = final_status
        # create_run() alone doesn't set start_head/mode (that's cmd_new's
        # job against real git state) -- set a realistic value so this
        # fixture matches what an actual run's metadata looks like.
        meta["start_head"] = "deadbeef1234567890"
        meta["mode"] = "baseline"
        if escalation_state is not None:
            meta["escalation"] = escalation_state
        runstore.save_metadata(self.repo, run_id, meta)
        return run_id

    def test_successful_run_maps_to_success_true_via_existing_task_result(self):
        run_id = self._run_with(
            final_status="OK",
            calls=[{
                "role": "implement", "requested_model": "sonnet", "actual_models": ["claude-sonnet-5"],
                "cost_usd": 0.12, "input_tokens": 100, "output_tokens": 200,
                "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0,
            }],
        )
        result = benchmark.import_measured_run(self.repo, run_id, strategy_name="A", task_class="LOW")
        self.assertEqual(result.source, "measured")
        self.assertTrue(result.success)
        self.assertEqual(len(result.attempts), 1)
        self.assertEqual(result.attempts[0].model, "sonnet")
        self.assertEqual(result.total_cost_usd, 0.12)

    def test_failed_run_maps_to_success_false(self):
        run_id = self._run_with(
            final_status="ESCALATION_FAILED",
            calls=[{"role": "escalation", "requested_model": "opus", "actual_models": ["claude-opus-5"], "cost_usd": 0.5}],
        )
        result = benchmark.import_measured_run(self.repo, run_id, strategy_name="C", task_class="MEDIUM")
        self.assertFalse(result.success)

    def test_multi_call_run_becomes_multiple_ordered_attempts(self):
        run_id = self._run_with(
            final_status="OK",
            calls=[
                {"role": "implement", "requested_model": "sonnet", "actual_models": ["claude-sonnet-5"], "cost_usd": 0.10},
                {"role": "qa", "requested_model": "sonnet", "actual_models": ["claude-sonnet-5"], "cost_usd": 0.05},
                {"role": "escalation", "requested_model": "opus", "actual_models": ["claude-opus-5"], "cost_usd": 0.40},
            ],
        )
        result = benchmark.import_measured_run(self.repo, run_id, strategy_name="C", task_class="MEDIUM")
        self.assertEqual([a.stage_index for a in result.attempts], [0, 1, 2])
        self.assertAlmostEqual(result.total_cost_usd, 0.55)
        self.assertEqual(result.expensive_model_calls, 2)  # stage_index 1 and 2

    def test_human_intervention_fields_reuse_v061_metrics(self):
        run_id = self._run_with(
            final_status="OK",
            calls=[{"role": "implement", "requested_model": "sonnet", "actual_models": ["claude-sonnet-5"], "cost_usd": 0.1}],
            extra_metrics={"human_required_count": 0, "human_approval_count": 1},
        )
        result = benchmark.import_measured_run(self.repo, run_id, strategy_name="A", task_class="LOW")
        self.assertEqual(result.human_required_count, 0)
        self.assertEqual(result.human_approval_count, 1)
        self.assertEqual(result.human_total_interventions, 1)

    def test_reconcile_resolved_run_is_imported_as_a_success(self):
        # v0.6.2 reconcile sets final_status="ESCALATION_RESOLVED" without
        # any additional AI call -- benchmark import must recognize that
        # exactly like a directly-resolved escalation.
        run_id = self._run_with(
            final_status="ESCALATION_RESOLVED",
            calls=[{"role": "escalation", "requested_model": "opus", "actual_models": ["claude-opus-5"], "cost_usd": 0.38}],
            escalation_state={"candidate": True, "executed": True, "to_model": "opus"},
        )
        result = benchmark.import_measured_run(self.repo, run_id, strategy_name="C", task_class="MEDIUM")
        self.assertTrue(result.success)
        self.assertEqual(result.escalation_count, 1)

    def test_experiment_metadata_carries_commit_and_workflow(self):
        run_id = self._run_with(final_status="OK", calls=[
            {"role": "implement", "requested_model": "sonnet", "actual_models": ["claude-sonnet-5"], "cost_usd": 0.1},
        ])
        result = benchmark.import_measured_run(
            self.repo, run_id, strategy_name="A", task_class="LOW",
            order=3, cache_status="warm", environment="ci-linux",
        )
        meta = result.experiment_metadata
        self.assertEqual(meta["order"], 3)
        self.assertEqual(meta["cache_status"], "warm")
        self.assertEqual(meta["environment"], "ci-linux")
        self.assertNotEqual(meta["commit"], benchmark.UNKNOWN)  # start_head is always set by create_run


class CliBenchmarkWiringTests(unittest.TestCase):
    """The public CLI path (benchmark-strategies/-import/-report) round-trips
    without calling any AI."""

    def setUp(self):
        self.repo = make_fixture_repo()

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def test_import_then_report_round_trip_via_cli(self):
        import argparse
        from agent_flow import cli

        run_id = runstore.create_run(self.repo, "cli経由確認")
        meta = runstore.load_metadata(self.repo, run_id)
        meta.setdefault("metrics", {})
        meta["metrics"]["token_usage_by_call"] = [
            {"role": "implement", "requested_model": "sonnet", "actual_models": ["claude-sonnet-5"], "cost_usd": 0.2},
        ]
        meta["final_status"] = "OK"
        runstore.save_metadata(self.repo, run_id, meta)

        old_cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            rc = cli.cmd_benchmark_import(argparse.Namespace(
                run_id=run_id, strategy="A", task_class="LOW", task_id=None,
                order=1, cache_status=None, environment=None,
                environment_id=None, execution_node=None, machine_id=None,
                cpu=None, gpu=None, vram=None, local_or_remote=None,
            ))
            self.assertEqual(rc, 0)
            record_path = os.path.join(self.repo, "docs", "benchmark", "A", f"{run_id}.json")
            self.assertTrue(os.path.exists(record_path))

            rc = cli.cmd_benchmark_report(argparse.Namespace(strategy="A", source=None, budget=[1.0]))
            self.assertEqual(rc, 0)
        finally:
            os.chdir(old_cwd)

    def test_report_refuses_to_blend_sources_silently(self):
        import argparse
        from agent_flow import cli

        os.makedirs(os.path.join(self.repo, "docs", "benchmark", "A"), exist_ok=True)
        measured = benchmark.TaskResult(
            task_id="m1", task_class="LOW", strategy_name="A", source="measured",
            success=True, attempts=[_attempt("sonnet", 0, 0.1)],
        )
        fixture = benchmark.TaskResult(
            task_id="f1", task_class="LOW", strategy_name="A", source="fixture",
            success=True, attempts=[_attempt("sonnet", 0, 0.1)],
        )
        with open(os.path.join(self.repo, "docs", "benchmark", "A", "m1.json"), "w", encoding="utf-8") as f:
            json.dump(measured.to_dict(), f)
        with open(os.path.join(self.repo, "docs", "benchmark", "A", "f1.json"), "w", encoding="utf-8") as f:
            json.dump(fixture.to_dict(), f)

        old_cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            with self.assertRaises(SystemExit):
                cli.cmd_benchmark_report(argparse.Namespace(strategy="A", source=None, budget=None))
            # Explicit --source must still work.
            rc = cli.cmd_benchmark_report(argparse.Namespace(strategy="A", source="measured", budget=None))
            self.assertEqual(rc, 0)
        finally:
            os.chdir(old_cwd)


class FutureStrategyStageSchemaTests(unittest.TestCase):
    """v0.7 follow-up: schema-level room for a future
    deterministic -> local_llm -> cloud_agent chain. No stage executor is
    implemented -- this only confirms the existing Strategy/chain shape
    already accepts arbitrary stage-name strings without modification."""

    def test_chain_accepts_non_cloud_model_stage_names_unmodified(self):
        s = benchmark.Strategy(
            name="Z", label="future hybrid pipeline",
            chain=("deterministic", "local_llm", "cloud_agent"),
        )
        self.assertEqual(s.chain, ("deterministic", "local_llm", "cloud_agent"))
        self.assertFalse(s.is_expensive_stage(0))
        self.assertTrue(s.is_expensive_stage(1))
        self.assertTrue(s.is_expensive_stage(2))

    def test_config_driven_future_chain_round_trips_through_load_strategies(self):
        config = {"benchmark": {"strategies": {
            "Z": {"label": "future hybrid pipeline", "chain": ["deterministic", "local_llm", "cloud_agent"]},
        }}}
        strategies = benchmark.load_strategies(config)
        self.assertEqual(strategies["Z"].chain, ("deterministic", "local_llm", "cloud_agent"))

    def test_task_attempt_accepts_a_non_cloud_model_label(self):
        # TaskAttempt.model is an opaque string everywhere in this module;
        # a "deterministic" or "local_llm" stage attempt is not special-cased.
        a = benchmark.TaskAttempt(model="local_llm", stage_index=1, cost_usd=0.0)
        r = benchmark.TaskResult(
            task_id="t1", task_class="LOW", strategy_name="Z", source="fixture",
            success=True, attempts=[benchmark.TaskAttempt(model="deterministic", stage_index=0, cost_usd=0.0), a],
        )
        self.assertEqual(r.total_cost_usd, 0)
        self.assertEqual(r.expensive_model_calls, 1)  # only stage_index 1 (local_llm)


class EnvironmentMetadataTests(unittest.TestCase):
    """v0.7 follow-up: environment_id/execution_node/machine_id/cpu/gpu/
    vram/local_or_remote, all unknown-by-default and caller-supplied only
    (never probed/guessed)."""

    def setUp(self):
        self.repo = make_fixture_repo()

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def _basic_run(self):
        run_id = runstore.create_run(self.repo, "environment metadata確認")
        meta = runstore.load_metadata(self.repo, run_id)
        meta.setdefault("metrics", {})
        meta["metrics"]["token_usage_by_call"] = [
            {"role": "implement", "requested_model": "sonnet", "actual_models": ["claude-sonnet-5"], "cost_usd": 0.1},
        ]
        meta["final_status"] = "OK"
        runstore.save_metadata(self.repo, run_id, meta)
        return run_id

    def test_environment_fields_default_to_unknown_when_not_supplied(self):
        run_id = self._basic_run()
        result = benchmark.import_measured_run(self.repo, run_id, strategy_name="A", task_class="LOW")
        meta = result.experiment_metadata
        for key in ("environment_id", "execution_node", "machine_id", "cpu", "gpu", "vram", "local_or_remote"):
            self.assertIn(key, meta)
            self.assertEqual(meta[key], benchmark.UNKNOWN)

    def test_environment_fields_are_recorded_when_supplied(self):
        run_id = self._basic_run()
        result = benchmark.import_measured_run(
            self.repo, run_id, strategy_name="A", task_class="LOW",
            environment_id="manjaro-desktop-01", execution_node="node-1",
            machine_id="b550mpro4-abcd", cpu="Ryzen 5 5600", gpu="none",
            vram="unknown", local_or_remote="local",
        )
        meta = result.experiment_metadata
        self.assertEqual(meta["environment_id"], "manjaro-desktop-01")
        self.assertEqual(meta["execution_node"], "node-1")
        self.assertEqual(meta["machine_id"], "b550mpro4-abcd")
        self.assertEqual(meta["cpu"], "Ryzen 5 5600")
        self.assertEqual(meta["local_or_remote"], "local")

    def test_environment_metadata_survives_json_round_trip(self):
        run_id = self._basic_run()
        result = benchmark.import_measured_run(
            self.repo, run_id, strategy_name="A", task_class="LOW", environment_id="env-x",
        )
        restored = benchmark.TaskResult.from_dict(json.loads(json.dumps(result.to_dict())))
        self.assertEqual(restored.experiment_metadata["environment_id"], "env-x")


class ContextAccountingSchemaTests(unittest.TestCase):
    """v0.7 follow-up: schema-only accounting for a future Context
    Selector (raw_candidate_context / deterministic_filtered_context /
    local_processing_input / local_processing_output / cloud_input /
    avoided_context), each with measured/estimated/derived/unknown
    provenance. No selection logic is implemented."""

    def test_unknown_provenance_value_is_rejected(self):
        with self.assertRaises(ValueError):
            benchmark.ContextValue(value=100, provenance="guessed")

    def test_all_four_provenance_kinds_are_accepted(self):
        for p in ("measured", "estimated", "derived", "unknown"):
            benchmark.ContextValue(value=1, provenance=p)  # must not raise

    def test_context_accounting_round_trips_through_task_result(self):
        ca = benchmark.ContextAccounting(
            raw_candidate_context=benchmark.ContextValue(value=50000, provenance="measured"),
            deterministic_filtered_context=benchmark.ContextValue(value=12000, provenance="derived"),
            cloud_input=benchmark.ContextValue(value=3000, provenance="measured"),
            avoided_context=benchmark.ContextValue(value=47000, provenance="derived"),
            # local_processing_input/output intentionally left unset (None)
        )
        r = benchmark.TaskResult(
            task_id="t1", task_class="LOW", strategy_name="A", source="fixture",
            success=True, attempts=[_attempt("sonnet", 0, 0.1)], context_accounting=ca,
        )
        restored = benchmark.TaskResult.from_dict(json.loads(json.dumps(r.to_dict())))
        self.assertEqual(restored.context_accounting.raw_candidate_context.value, 50000)
        self.assertEqual(restored.context_accounting.raw_candidate_context.provenance, "measured")
        self.assertEqual(restored.context_accounting.deterministic_filtered_context.provenance, "derived")
        self.assertIsNone(restored.context_accounting.local_processing_input)

    def test_task_result_without_context_accounting_serializes_as_none(self):
        r = _result("t1", "LOW", "A", "fixture", True, [_attempt("sonnet", 0, 0.1)])
        d = r.to_dict()
        self.assertIsNone(d["context_accounting"])
        restored = benchmark.TaskResult.from_dict(json.loads(json.dumps(d)))
        self.assertIsNone(restored.context_accounting)


class EvidenceProvenanceSchemaTests(unittest.TestCase):
    """v0.7 follow-up: file/line-range/hash evidence references for a
    future Context Selector's inclusion/exclusion justification. No
    Context Selector logic is implemented."""

    def test_evidence_ref_round_trips_through_task_result(self):
        r = benchmark.TaskResult(
            task_id="t1", task_class="LOW", strategy_name="A", source="fixture",
            success=True, attempts=[_attempt("sonnet", 0, 0.1)],
            evidence=[
                benchmark.EvidenceRef(file="tools/agent_flow/cli.py", line_range="120-160", content_hash="abc123"),
                benchmark.EvidenceRef(file="docs/AGENT_FLOW.md"),  # line_range/content_hash optional
            ],
        )
        restored = benchmark.TaskResult.from_dict(json.loads(json.dumps(r.to_dict())))
        self.assertEqual(len(restored.evidence), 2)
        self.assertEqual(restored.evidence[0].file, "tools/agent_flow/cli.py")
        self.assertEqual(restored.evidence[0].line_range, "120-160")
        self.assertEqual(restored.evidence[0].content_hash, "abc123")
        self.assertIsNone(restored.evidence[1].line_range)

    def test_task_result_without_evidence_serializes_as_empty_list(self):
        r = _result("t1", "LOW", "A", "fixture", True, [_attempt("sonnet", 0, 0.1)])
        self.assertEqual(r.to_dict()["evidence"], [])


class ComparisonSafetyTests(unittest.TestCase):
    """v0.7 follow-up: environment_id mismatches between two strategy
    reports must be flagged (warning) or refusable (raise), not silently
    treated as a clean same-conditions model A/B."""

    def _report_with_env(self, strategy_name, env_ids):
        results = [
            _result(f"t{i}", "LOW", strategy_name, "measured", True, [_attempt("sonnet", 0, 0.1)],
                    experiment_metadata={"environment_id": env})
            for i, env in enumerate(env_ids)
        ]
        return benchmark.aggregate_strategy(results)

    def test_disjoint_known_environments_produce_a_warning(self):
        report_a = self._report_with_env("A", ["env-x"])
        report_b = self._report_with_env("B", ["env-y"])
        warnings = benchmark.check_environment_comparability(report_a, report_b)
        self.assertTrue(warnings)
        self.assertIn("A", warnings[0])
        self.assertIn("B", warnings[0])

    def test_disjoint_known_environments_can_be_refused_outright(self):
        report_a = self._report_with_env("A", ["env-x"])
        report_b = self._report_with_env("B", ["env-y"])
        with self.assertRaises(ValueError):
            benchmark.assert_comparable_environments(report_a, report_b)

    def test_shared_environment_produces_no_warning(self):
        report_a = self._report_with_env("A", ["env-x"])
        report_b = self._report_with_env("B", ["env-x"])
        self.assertEqual(benchmark.check_environment_comparability(report_a, report_b), [])
        benchmark.assert_comparable_environments(report_a, report_b)  # must not raise

    def test_unknown_environment_on_either_side_does_not_by_itself_warn(self):
        # Most currently-imported data predates environment_id -- treating
        # "unknown" itself as disqualifying would make the check useless.
        report_a = self._report_with_env("A", [benchmark.UNKNOWN])
        report_b = self._report_with_env("B", ["env-y"])
        self.assertEqual(benchmark.check_environment_comparability(report_a, report_b), [])

    def test_strategy_report_exposes_the_environment_ids_it_saw(self):
        report = self._report_with_env("A", ["env-x", "env-x", benchmark.UNKNOWN])
        self.assertEqual(report.environment_ids, frozenset({"env-x", benchmark.UNKNOWN}))


if __name__ == "__main__":
    unittest.main()
