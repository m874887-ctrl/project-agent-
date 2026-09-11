"""Sustained Throughput Benchmark (v0.7).

Top-level goal (see docs/AGENT_FLOW.md's "Sustained Throughput Benchmark
(v0.7)" section for the full rationale): optimize sustained throughput
under a fixed budget -- how much work actually gets completed before the
budget/token allowance runs out -- not the minimum latency of a single
task, and not per-call model price. "Haiku is cheap so always use Haiku"
and "Opus is strong so always use Opus" are both explicitly out of scope
as decision rules; this module exists to measure which model chain
("strategy") actually wins on TOTAL cost per successful task (including
every retry, fix round, fallback, and escalation), not to assume the
answer.

Nothing in this module calls any AI. It only:
  - defines the shape of a benchmark task, a model-chain strategy, and a
    single task-attempt result (benchmark.TaskResult);
  - aggregates already-recorded numbers into a StrategyReport;
  - runs a budget-constrained "how many tasks complete" simulation over
    recorded per-task total costs;
  - converts an already-completed real agent-flow run's metadata into a
    source="measured" TaskResult (import_measured_run).

Design rules carried over from metrics.py, unchanged:
  - Never invent a number. A value that cannot be read from recorded data
    is the string "unknown", not 0, not an average, not an estimate.
  - measured / fixture / simulated are never silently blended into one
    reported aggregate (aggregate_strategy raises if given mixed sources).
  - Success is decided by a task's own recorded test/validation result
    (metrics._task_result via metrics.collect_run), never by a model's
    self-report.
"""
from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from typing import Optional

from . import metrics as metrics_mod, runstore

UNKNOWN = "unknown"

# TRIVIAL/LOW/MEDIUM per the initial spec; HIGH (or any future class) is
# added by extending this tuple only -- nothing else in this module
# hardcodes the set of task classes.
TASK_CLASSES = ("TRIVIAL", "LOW", "MEDIUM")

SOURCE_MEASURED = "measured"    # pulled from a real, completed agent-flow run
SOURCE_FIXTURE = "fixture"      # deterministic data authored for selftest only
SOURCE_SIMULATED = "simulated"  # an explicitly-labeled hypothetical/projected record
VALID_SOURCES = (SOURCE_MEASURED, SOURCE_FIXTURE, SOURCE_SIMULATED)

# What metrics._task_result()/collect_run's task_result already classify
# as an actual, mechanically-verified success (real test counts or a
# reconcile re-verification) -- reused as-is, never re-decided here.
SUCCESS_STATUSES = ("OK", "ESCALATION_RESOLVED")

# successful_tasks_per_dollar when every successful task's total cost is a
# real, known $0 -- distinct from UNKNOWN (missing data). $0 successes are
# not "unknown", but a "tasks per dollar" ratio is undefined (division by
# a real zero, not a missing value), so this module does not invent a
# number for it either; it names the situation instead of picking one.
ZERO_COST_LABEL = "infinite (zero measured cost)"


def _is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


@dataclass(frozen=True)
class BenchmarkTask:
    """A benchmark task's identity and how to mechanically judge success.

    validation_command, when set, is a real command whose exit code/test
    counts determine success -- never a model's own self-report. It is
    optional only because an *imported* measured record already has its
    own configured test command serve that role (see import_measured_run);
    a task authored directly for benchmarking should always set it.
    """
    task_id: str
    title: str
    task_class: str
    goal: str = ""
    validation_command: Optional[str] = None
    do_not_change: tuple[str, ...] = ()

    def __post_init__(self):
        if self.task_class not in TASK_CLASSES:
            raise ValueError(f"unknown task_class: {self.task_class!r} (must be one of {TASK_CLASSES})")


@dataclass(frozen=True)
class Strategy:
    """An ordered model chain. Convention (not enforced): chain[0] is the
    cheapest stage tried first, later stages are fallback/escalation
    targets tried only if an earlier stage's result did not pass
    validation. Model names are opaque strings this module never
    validates or assumes exist."""
    name: str
    label: str
    chain: tuple[str, ...]

    def is_expensive_stage(self, stage_index: int) -> bool:
        """"Expensive" is defined purely structurally: any stage beyond
        the first. This module makes no claim about which named model is
        actually more expensive in dollars -- that is exactly the kind of
        assumption v0.7 exists to stop making in advance."""
        return stage_index > 0


def load_strategies(config: dict) -> dict[str, Strategy]:
    raw = (config.get("benchmark", {}) or {}).get("strategies", {}) or {}
    return {
        name: Strategy(name=name, label=spec.get("label", name), chain=tuple(spec.get("chain", [])))
        for name, spec in raw.items()
    }


def load_budgets_usd(config: dict) -> tuple[float, ...]:
    raw = (config.get("benchmark", {}) or {}).get("budgets_usd", []) or []
    return tuple(float(b) for b in raw)


@dataclass
class TaskAttempt:
    """One model invocation within a task's attempt chain (the initial
    try, a fix round, a fallback to the next model, or an escalation).
    Every field defaults to "unknown" rather than 0/False -- a missing
    value must never silently read as "free" or "failed"."""
    model: str
    stage_index: int
    role: str = UNKNOWN
    cost_usd: object = UNKNOWN
    input_tokens: object = UNKNOWN
    output_tokens: object = UNKNOWN
    cache_read_input_tokens: object = UNKNOWN
    cache_creation_input_tokens: object = UNKNOWN


# Context accounting (schema only -- no Context Selector exists yet).
# Every figure must say how it was obtained; "measured" is never the
# default, callers must claim it explicitly.
CONTEXT_PROVENANCE = ("measured", "estimated", "derived", "unknown")


@dataclass(frozen=True)
class ContextValue:
    """A single context-accounting figure paired with its provenance."""
    value: object = UNKNOWN  # a count (tokens/chars/bytes) or "unknown"
    provenance: str = "unknown"

    def __post_init__(self):
        if self.provenance not in CONTEXT_PROVENANCE:
            raise ValueError(f"unknown provenance: {self.provenance!r} (must be one of {CONTEXT_PROVENANCE})")


@dataclass
class ContextAccounting:
    """Schema for a future Context Selector's accounting. This module
    implements no filtering/selection logic -- only the shape to record
    its results in once such a component exists. Every field is optional
    (None = not recorded) and, when present, is a ContextValue carrying
    its own provenance rather than a bare number."""
    raw_candidate_context: Optional[ContextValue] = None
    deterministic_filtered_context: Optional[ContextValue] = None
    local_processing_input: Optional[ContextValue] = None
    local_processing_output: Optional[ContextValue] = None
    cloud_input: Optional[ContextValue] = None
    avoided_context: Optional[ContextValue] = None

    _FIELDS = (
        "raw_candidate_context", "deterministic_filtered_context",
        "local_processing_input", "local_processing_output",
        "cloud_input", "avoided_context",
    )

    def to_dict(self) -> dict:
        def _cv(v):
            return None if v is None else {"value": v.value, "provenance": v.provenance}
        return {name: _cv(getattr(self, name)) for name in self._FIELDS}

    @staticmethod
    def from_dict(d: Optional[dict]) -> Optional["ContextAccounting"]:
        if not d:
            return None
        def _cv(raw):
            return None if raw is None else ContextValue(value=raw.get("value", UNKNOWN), provenance=raw.get("provenance", "unknown"))
        return ContextAccounting(**{name: _cv(d.get(name)) for name in ContextAccounting._FIELDS})


@dataclass(frozen=True)
class EvidenceRef:
    """A future Context Selector's justification for including/excluding
    a piece of context: a file, an optional line range within it, and an
    optional content hash (to detect the referenced content having since
    changed). No selection logic here, only the reference shape."""
    file: str
    line_range: Optional[str] = None   # e.g. "12-48"; free-form, not parsed here
    content_hash: Optional[str] = None


@dataclass
class TaskResult:
    """The full record of one (task, strategy) execution, tagged with
    exactly one source. Never construct one by guessing a field you don't
    actually have -- leave it "unknown"."""
    task_id: str
    task_class: str
    strategy_name: str
    source: str
    success: bool
    attempts: list = field(default_factory=list)  # list[TaskAttempt]
    human_required_count: object = UNKNOWN
    human_approval_count: object = UNKNOWN
    human_total_interventions: object = UNKNOWN
    escalation_count: object = UNKNOWN
    fallback_count: object = UNKNOWN
    retry_fix_rounds: object = UNKNOWN
    total_elapsed_seconds: object = UNKNOWN
    # model/task/commit/workflow/order/cache_status/environment(_id)/
    # execution_node/machine_id/cpu/gpu/vram/local_or_remote -- see
    # docs/AGENT_FLOW.md's v0.7 section. Any key not supplied is simply
    # absent (callers should read via .get(..., UNKNOWN)), never invented.
    experiment_metadata: dict = field(default_factory=dict)
    # Schema-only, for a future Context Selector / local-LLM / cloud-agent
    # pipeline stage -- no such stage is implemented in this module.
    context_accounting: Optional[ContextAccounting] = None
    evidence: list = field(default_factory=list)  # list[EvidenceRef]

    def __post_init__(self):
        if self.source not in VALID_SOURCES:
            raise ValueError(f"unknown source: {self.source!r} (must be one of {VALID_SOURCES})")
        if self.task_class not in TASK_CLASSES:
            raise ValueError(f"unknown task_class: {self.task_class!r} (must be one of {TASK_CLASSES})")

    @property
    def total_cost_usd(self):
        """initial model cost + retries + fix rounds + fallback model cost
        + escalation model cost -- the sum of every attempt, never just
        the first/cheapest one. "unknown" if there are no attempts, or if
        ANY attempt's cost is unknown (a partial sum would understate the
        true total, which this module never reports as if it were
        complete)."""
        if not self.attempts:
            return UNKNOWN
        costs = [a.cost_usd for a in self.attempts]
        if any(not _is_number(c) for c in costs):
            return UNKNOWN
        return round(sum(costs), 6)

    @property
    def expensive_model_calls(self) -> int:
        return sum(1 for a in self.attempts if a.stage_index > 0)

    def to_dict(self) -> dict:
        return {
            "task_id": self.task_id, "task_class": self.task_class,
            "strategy_name": self.strategy_name, "source": self.source, "success": self.success,
            "attempts": [dict(vars(a)) for a in self.attempts],
            "human_required_count": self.human_required_count,
            "human_approval_count": self.human_approval_count,
            "human_total_interventions": self.human_total_interventions,
            "escalation_count": self.escalation_count, "fallback_count": self.fallback_count,
            "retry_fix_rounds": self.retry_fix_rounds, "total_elapsed_seconds": self.total_elapsed_seconds,
            "experiment_metadata": dict(self.experiment_metadata),
            "context_accounting": self.context_accounting.to_dict() if self.context_accounting else None,
            "evidence": [dict(vars(e)) for e in self.evidence],
        }

    @staticmethod
    def from_dict(d: dict) -> "TaskResult":
        attempts = [TaskAttempt(**a) for a in d.get("attempts", [])]
        evidence = [EvidenceRef(**e) for e in d.get("evidence", [])]
        return TaskResult(
            task_id=d["task_id"], task_class=d["task_class"], strategy_name=d["strategy_name"],
            source=d["source"], success=d["success"], attempts=attempts,
            human_required_count=d.get("human_required_count", UNKNOWN),
            human_approval_count=d.get("human_approval_count", UNKNOWN),
            human_total_interventions=d.get("human_total_interventions", UNKNOWN),
            escalation_count=d.get("escalation_count", UNKNOWN),
            fallback_count=d.get("fallback_count", UNKNOWN),
            retry_fix_rounds=d.get("retry_fix_rounds", UNKNOWN),
            total_elapsed_seconds=d.get("total_elapsed_seconds", UNKNOWN),
            experiment_metadata=dict(d.get("experiment_metadata", {})),
            context_accounting=ContextAccounting.from_dict(d.get("context_accounting")),
            evidence=evidence,
        )


def import_measured_run(
    repo_root: str, run_id: str, *, strategy_name: str, task_class: str,
    task_id: Optional[str] = None, order: Optional[int] = None,
    cache_status: str = UNKNOWN, environment: str = UNKNOWN,
    environment_id: str = UNKNOWN, execution_node: str = UNKNOWN,
    machine_id: str = UNKNOWN, cpu: str = UNKNOWN, gpu: str = UNKNOWN,
    vram: str = UNKNOWN, local_or_remote: str = UNKNOWN,
) -> TaskResult:
    """Converts an already-completed real agent-flow run into a
    source="measured" TaskResult. Reads only what the run itself already
    recorded (via metrics.collect_run + the raw metadata's
    token_usage_by_call) -- never infers a number the run didn't report.

    Each recorded AI call (token_usage_by_call, already chronologically
    ordered by agent-flow itself) becomes one TaskAttempt; success comes
    from metrics._task_result()'s existing, test-count-derived
    classification (via collect_run's task_result field) -- never from a
    model's self-report.

    environment_id/execution_node/machine_id/cpu/gpu/vram/local_or_remote
    are all caller-supplied and default to "unknown" -- this function does
    not probe the local machine or guess any of them (see
    check_environment_comparability, which uses environment_id to refuse
    treating two differently-sourced strategies as a clean A/B)."""
    meta = runstore.load_metadata(repo_root, run_id)
    row = metrics_mod.collect_run(repo_root, run_id)
    calls = (meta.get("metrics", {}) or {}).get("token_usage_by_call") or []

    attempts = []
    for i, call in enumerate(calls):
        actual = call.get("actual_models") or call.get("models") or []
        model_label = call.get("requested_model") or (actual[0] if actual else UNKNOWN)
        attempts.append(TaskAttempt(
            model=model_label, stage_index=i, role=call.get("role", UNKNOWN),
            cost_usd=call.get("cost_usd", UNKNOWN),
            input_tokens=call.get("input_tokens", UNKNOWN),
            output_tokens=call.get("output_tokens", UNKNOWN),
            cache_read_input_tokens=call.get("cache_read_input_tokens", UNKNOWN),
            cache_creation_input_tokens=call.get("cache_creation_input_tokens", UNKNOWN),
        ))

    success = row.get("task_result") in SUCCESS_STATUSES
    run_metrics = meta.get("metrics", {}) or {}

    return TaskResult(
        task_id=task_id or run_id, task_class=task_class, strategy_name=strategy_name,
        source=SOURCE_MEASURED, success=success, attempts=attempts,
        human_required_count=run_metrics.get("human_required_count", UNKNOWN),
        human_approval_count=row.get("human_approval_count"),
        human_total_interventions=row.get("human_total_interventions"),
        escalation_count=row.get("escalation_count"),
        fallback_count=(1 if row.get("fast_path_fallback") else 0),
        retry_fix_rounds=row.get("sonnet_fix_rounds"),
        total_elapsed_seconds=row.get("elapsed_seconds"),
        experiment_metadata={
            "model": row.get("models_used"),
            "task": task_id or run_id,
            "commit": meta.get("start_head", UNKNOWN),
            "workflow": meta.get("mode", UNKNOWN),
            "order": order if order is not None else UNKNOWN,
            "cache_status": cache_status,
            "environment": environment,
            # Environment/hardware identity (v0.7 comparison-safety
            # extension). All caller-supplied, never probed/guessed here.
            "environment_id": environment_id,
            "execution_node": execution_node,
            "machine_id": machine_id,
            "cpu": cpu,
            "gpu": gpu,
            "vram": vram,
            "local_or_remote": local_or_remote,
            "run_id": run_id,
            "task_result": row.get("task_result"),
        },
    )


def _stats(values: list) -> dict:
    """mean/median/min/max over the known (numeric) values only, plus how
    many were known vs. excluded as unknown -- never averages over a
    partial set while claiming it covers everything."""
    known = [v for v in values if _is_number(v)]
    if not known:
        return {"mean": UNKNOWN, "median": UNKNOWN, "min": UNKNOWN, "max": UNKNOWN, "n": 0, "n_unknown": len(values)}
    return {
        "mean": round(statistics.fmean(known), 6),
        "median": round(statistics.median(known), 6),
        "min": round(min(known), 6),
        "max": round(max(known), 6),
        "n": len(known),
        "n_unknown": len(values) - len(known),
    }


def _sum_known_or_unknown(values: list):
    """Sum, but only if every value is known -- otherwise "unknown" (a
    partial sum would understate the true total)."""
    if not values or any(not _is_number(v) for v in values):
        return UNKNOWN
    return sum(values)


@dataclass
class StrategyReport:
    strategy_name: str
    source: str
    tasks: int
    successful: int
    failed: int
    successful_tasks_per_dollar: object
    average_total_cost_per_successful_task: object
    cost_stats: dict
    elapsed_stats: dict
    human_interventions_per_successful_task: object
    fallback_count: object
    escalation_count: object
    retry_fix_rounds: object
    expensive_model_calls: int
    total_cost_usd: object
    by_task_class: dict
    sample_size_caveat: str
    # The set of experiment_metadata["environment_id"] values seen in this
    # aggregate (may include "unknown"). See check_environment_comparability.
    environment_ids: frozenset = field(default_factory=frozenset)


def aggregate_strategy(results: list) -> StrategyReport:
    """Aggregates a list of TaskResult for exactly one strategy and
    exactly one source. Raises if given mixed strategies or mixed sources
    -- measured/fixture/simulated must never be blended into a single
    reported aggregate (see docs/AGENT_FLOW.md's "historical data
    integrity" note)."""
    if not results:
        raise ValueError("aggregate_strategy: results is empty")
    strategy_names = {r.strategy_name for r in results}
    if len(strategy_names) > 1:
        raise ValueError(f"aggregate_strategy: mixed strategies {strategy_names} -- aggregate one strategy at a time")
    sources = {r.source for r in results}
    if len(sources) > 1:
        raise ValueError(
            f"aggregate_strategy: mixed sources {sources} -- measured/fixture/simulated "
            "must never be blended into a single reported aggregate"
        )

    strategy_name = results[0].strategy_name
    source = results[0].source
    successes = [r for r in results if r.success]
    failures = [r for r in results if not r.success]

    total_costs = [r.total_cost_usd for r in results]
    total_cost_usd = _sum_known_or_unknown(total_costs) if all(_is_number(c) for c in total_costs) else UNKNOWN
    if total_cost_usd != UNKNOWN:
        total_cost_usd = round(total_cost_usd, 6)

    success_costs = [r.total_cost_usd for r in successes]
    cost_stats = _stats(success_costs)
    elapsed_stats = _stats([r.total_elapsed_seconds for r in successes])

    sum_success_cost = _sum_known_or_unknown(success_costs)
    if successes and sum_success_cost != UNKNOWN:
        average_total_cost_per_successful_task = round(sum_success_cost / len(successes), 6)
        if sum_success_cost > 0:
            successful_tasks_per_dollar = round(len(successes) / sum_success_cost, 6)
        else:
            # A real, known $0 total cost -- distinct from sum_success_cost
            # being UNKNOWN (handled in the else branch below). "tasks per
            # dollar" is undefined for a genuinely free success, not
            # unknown; name that instead of dividing by zero or guessing.
            successful_tasks_per_dollar = ZERO_COST_LABEL
    else:
        average_total_cost_per_successful_task = UNKNOWN
        successful_tasks_per_dollar = UNKNOWN

    def _sum_field(attr):
        return _sum_known_or_unknown([getattr(r, attr) for r in results])

    fallback_count = _sum_field("fallback_count")
    escalation_count = _sum_field("escalation_count")
    retry_fix_rounds = _sum_field("retry_fix_rounds")
    expensive_model_calls = sum(r.expensive_model_calls for r in results)

    hi_values = [r.human_total_interventions for r in successes]
    sum_hi = _sum_known_or_unknown(hi_values)
    human_interventions_per_successful_task = (
        round(sum_hi / len(successes), 6) if successes and sum_hi != UNKNOWN else UNKNOWN
    )

    by_task_class = {}
    for tc in TASK_CLASSES:
        subset = [r for r in results if r.task_class == tc]
        if not subset:
            continue
        subset_success = [r for r in subset if r.success]
        subset_cost = _sum_known_or_unknown([r.total_cost_usd for r in subset_success])
        by_task_class[tc] = {
            "tasks": len(subset), "successful": len(subset_success),
            "total_cost_usd": round(subset_cost, 6) if subset_cost != UNKNOWN else UNKNOWN,
        }

    environment_ids = frozenset(
        r.experiment_metadata.get("environment_id", UNKNOWN) for r in results
    )

    return StrategyReport(
        strategy_name=strategy_name, source=source,
        tasks=len(results), successful=len(successes), failed=len(failures),
        successful_tasks_per_dollar=successful_tasks_per_dollar,
        average_total_cost_per_successful_task=average_total_cost_per_successful_task,
        cost_stats=cost_stats, elapsed_stats=elapsed_stats,
        human_interventions_per_successful_task=human_interventions_per_successful_task,
        fallback_count=fallback_count, escalation_count=escalation_count,
        retry_fix_rounds=retry_fix_rounds, expensive_model_calls=expensive_model_calls,
        total_cost_usd=total_cost_usd, by_task_class=by_task_class,
        environment_ids=environment_ids,
        sample_size_caveat=(
            f"n={len(results)}件（成功{len(successes)}件、失敗{len(failures)}件）。"
            "サンプル数が少なく、統計的有意差を主張できる規模ではありません。"
        ),
    )


def simulate_budget_completions(results: list, budget_usd: float) -> dict:
    """How many tasks complete (successfully) within budget_usd, spending
    in the order recorded (experiment_metadata["order"]; results without
    a numeric order sort last, after everything that has one). Never
    assumes a task's cost when it is unknown -- the simulation stops
    (capped_by_unknown_cost=True) at the first such task in sequence
    rather than silently skipping it and understating spend."""
    def _order_key(r):
        o = r.experiment_metadata.get("order")
        return o if _is_number(o) else float("inf")

    ordered = sorted(results, key=_order_key)
    spent = 0.0
    completed = 0
    attempted = 0
    capped = False
    for r in ordered:
        cost = r.total_cost_usd
        if not _is_number(cost):
            capped = True
            break
        if spent + cost > budget_usd:
            break
        spent += cost
        attempted += 1
        if r.success:
            completed += 1
    return {
        "budget_usd": budget_usd, "completed_tasks": completed, "attempted_tasks": attempted,
        "spent_usd": round(spent, 6), "capped_by_unknown_cost": capped,
    }


def check_environment_comparability(report_a: StrategyReport, report_b: StrategyReport) -> list:
    """Comparison safety: returns a list of warning strings (empty if
    there's no reason to doubt comparability). Does not raise -- callers
    decide whether a warning should be fatal for their purpose (see
    assert_comparable_environments for the raising variant).

    Flags exactly the case this exists to catch: both reports have at
    least one *known* (non-"unknown") environment_id, and those known
    sets share nothing in common -- i.e. every known environment differs
    between the two strategies, so treating them as a clean, same-
    conditions model A/B would be misleading. Does NOT warn merely
    because environment_id is "unknown" on one or both sides -- most
    currently-imported data predates this field, and treating "unknown"
    itself as disqualifying would make the check useless in practice;
    it only fires when there is positive evidence of a mismatch."""
    known_a = {e for e in report_a.environment_ids if e and e != UNKNOWN}
    known_b = {e for e in report_b.environment_ids if e and e != UNKNOWN}
    if known_a and known_b and not (known_a & known_b):
        return [
            f"{report_a.strategy_name}の実行環境{sorted(known_a)}と"
            f"{report_b.strategy_name}の実行環境{sorted(known_b)}が重なっておらず、"
            "同一条件のmodel A/B比較として扱うべきではありません。"
        ]
    return []


def assert_comparable_environments(report_a: StrategyReport, report_b: StrategyReport) -> None:
    """Raises ValueError (comparison refused) if
    check_environment_comparability finds a mismatch."""
    warnings = check_environment_comparability(report_a, report_b)
    if warnings:
        raise ValueError("; ".join(warnings))
