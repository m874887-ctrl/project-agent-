"""Turn run metadata into comparable measurement rows.

Design rule that outranks convenience everywhere in this module: **never
invent a number**. A value that cannot be read from recorded data is the
string "unknown", not 0, not an average, not a scaled estimate. A partial
reading (e.g. only 2 of 3 AI calls reported token usage) is also "unknown"
for that field, with the partial figure noted separately in `notes` so a
human can see it without it silently entering a comparison table.

Two sources are read, in priority order:
1. `metadata.json` -- written by agent-flow itself as a run progresses.
2. `*_invoke.log` -- the raw `run_logged()` transcript of each AI call.
   This is the only way to recover token figures for runs that executed
   before token recording existed, and it is read verbatim (no guessing).
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional

from . import model_audit, runstore

UNKNOWN = "unknown"

FIELDS = (
    "run_id", "mode", "executor", "preflight_risk", "fast_path_fallback",
    "models_used",
    "ai_invocation_total", "ai_invocation_planner", "ai_invocation_implement",
    "ai_invocation_qa", "ai_invocation_other",
    "input_tokens", "output_tokens",
    "cache_read_input_tokens", "cache_creation_input_tokens",
    # Derived comparison figure, NOT a billed quantity -- see the note in
    # collect_run() and the caveat printed in comparison.md.
    "uncached_equivalent_input_tokens",
    "total_cost_usd", "elapsed_seconds",
    "test_invocation_count", "human_intervention_count",
    "task_result", "tests_passed", "tests_failed", "changed_file_count",
    "token_source", "notes",
    # Model Escalation v0.3: per-model breakdown and escalation bookkeeping.
    # "sonnet"/"opus" are substring-matched against real modelUsage keys
    # (e.g. "claude-sonnet-5") -- never fabricated, just classified from
    # names already recorded. total_cost/total_elapsed duplicate
    # total_cost_usd/elapsed_seconds under the escalation-report field names
    # the spec asked for; they are intentional aliases, not new sources.
    "sonnet_calls", "opus_calls",
    "sonnet_input_tokens", "sonnet_output_tokens",
    "sonnet_cache_read_input_tokens", "sonnet_cache_creation_input_tokens", "sonnet_cost_usd",
    "opus_input_tokens", "opus_output_tokens",
    "opus_cache_read_input_tokens", "opus_cache_creation_input_tokens", "opus_cost_usd",
    # Provider Usage Accounting (v0.10): claude/codex/local summed
    # independently of the sonnet/opus per-model split above (a "claude"
    # call is always exactly a sonnet or opus call today, so
    # claude_calls == sonnet_calls + opus_calls; kept as its own field
    # rather than computed inline so a future third Claude-family model
    # doesn't require touching every caller). codex_cost_usd is UNKNOWN by
    # design -- codex-cli's `--json` usage event reports no cost figure.
    # local_* stays UNKNOWN/0 until a local-preprocessor call is ever
    # actually recorded into token_usage_by_call (see runtime_adapter.py);
    # its presence here is scaffolding, not a claim that it is populated.
    "claude_calls", "claude_input_tokens", "claude_output_tokens",
    "claude_cache_read_input_tokens", "claude_cache_creation_input_tokens", "claude_cost_usd",
    "codex_calls", "codex_input_tokens", "codex_output_tokens",
    "codex_cache_read_input_tokens", "codex_cache_creation_input_tokens", "codex_cost_usd",
    "local_calls", "local_input_tokens", "local_output_tokens",
    "local_cache_read_input_tokens", "local_cache_creation_input_tokens", "local_cost_usd",
    "escalation_count", "escalation_reason", "sonnet_fix_rounds",
    "cost_before_escalation", "total_cost",
    "elapsed_before_escalation", "total_elapsed",
    "final_executor", "final_model", "final_result",
    # Model Policy Lock / Model Usage Audit v0.4.
    "requested_models", "observed_models", "model_usage_status",
    "model_policy_drift", "model_policy_locked_at",
    # Context Transition v0.5.
    "transition_count", "transition_from_model", "transition_to_model",
    "transition_packet_bytes", "transition_packet_chars",
    "transition_context_files", "full_context_reused",
    # Managed Escalation v0.6.
    "opus_elapsed_seconds",
    "test_attempts", "first_test_result", "final_test_result",
    # v0.6.1: transient_failure_observed narrowed to mean same-code-state
    # FAIL->PASS only; initial_failure_observed/failure_resolved_by_change
    # split out the two concepts v0.6 had conflated into it. See
    # cli._record_test_attempt.
    "initial_failure_observed", "failure_resolved_by_change", "transient_failure_observed",
    "transient_artifacts_ignored_count",
    # v0.6.1: human_required_count (already in human_intervention_count,
    # kept for compatibility) split from human_approval_count (an explicit
    # human sign-off, e.g. a y/N gate or running `agent-flow escalate`) --
    # neither implies the other. human_total_interventions is their sum
    # plus every other thing human_intervention_count already counted.
    "human_approval_count", "human_total_interventions",
    # Reconcile v0.6.2: finalizing a run without any additional AI call.
    # additional_ai_calls/additional_ai_cost are always exactly 0 whenever
    # reconcile has run at all (never merely absent) -- see
    # cli._reconcile_finish.
    "reconcile_count", "reconcile_tests", "reconcile_result", "reconcile_elapsed",
    "additional_ai_calls", "additional_ai_cost",
)

UNCACHED_EQUIVALENT_NOTE = (
    "uncached_equivalent_input_tokens は "
    "input + cache_creation + cache_read の単純和です。"
    "**課金トークン数ではありません。**"
    "キャッシュの有無を無視したときの入力規模を arm 間で比較するための派生指標であり、"
    "実際の課金は total_cost_usd を参照してください"
    "（cache read は通常の入力より大幅に安く、cache creation は割高です）。"
)

TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")

# Role is derived from the log filename, which agent-flow controls -- never
# guessed from log contents.
_LOG_ROLE_PATTERNS = (
    (re.compile(r"^claude_plan_invoke\.log$"), "planner"),
    (re.compile(r"^claude_plan_resume_invoke_\d+\.log$"), "resume_planner"),
    (re.compile(r"^claude_implement_invoke\.log$"), "implement"),
    (re.compile(r"^claude_qa_invoke(_\d+)?\.log$"), "qa"),
    (re.compile(r"^codex_output\.log$"), "codex"),
)

_STDOUT_RE = re.compile(r"\n--- stdout ---\n(.*)\n--- stderr ---\n", re.S)

# Provider-level accounting (v0.10): every call already carries a "role"
# (planner/implement/qa/resume_planner/codex); this maps role -> provider
# so Claude/Codex/Local can be summed independently, in addition to the
# pre-existing per-model (sonnet/opus) breakdown. "local" has no role
# pattern above yet because no caller records local-preprocessor calls into
# token_usage_by_call today -- see docs/AGENT_FLOW.md's Local LLM section.
# A record missing here (role is None, e.g. a future role not yet mapped)
# is simply excluded from every provider bucket rather than guessed.
_ROLE_TO_PROVIDER = {
    "planner": "claude", "resume_planner": "claude", "implement": "claude", "qa": "claude",
    "codex": "codex",
}


@dataclass(frozen=True)
class RunMetrics:
    run_id: str
    values: dict

    def get(self, key: str) -> Any:
        return self.values.get(key, UNKNOWN)


def role_for_log(filename: str) -> Optional[str]:
    for pattern, role in _LOG_ROLE_PATTERNS:
        if pattern.match(filename):
            return role
    return None


def parse_invoke_log(text: str) -> Optional[dict]:
    """Extract the JSON object a `claude -p --output-format json` call wrote
    to stdout, out of a run_logged() transcript. Returns None when the
    transcript has no stdout section or it is not JSON -- callers must treat
    None as "no data", never as zero."""
    match = _STDOUT_RE.search(text)
    if not match:
        return None
    try:
        return json.loads(match.group(1).strip())
    except (json.JSONDecodeError, ValueError):
        return None


def parse_codex_invoke_log(text: str) -> Optional[dict]:
    """Codex counterpart of parse_invoke_log(): `codex exec --json` writes
    one JSON object per stdout line (JSONL), not a single JSON document, so
    this cannot reuse json.loads() on the whole stdout section the way the
    Claude path does. Sums every turn.completed event's usage in the log
    the same way agents.codex_adapter.parse_usage_jsonl() does for a live
    call -- duplicated rather than imported to keep tools/agent_flow/ from
    depending on tools/agents/ (the reverse already holds). Returns None
    when the transcript has no stdout section or no turn.completed usage
    was ever recorded (e.g. a log written before --json existed, or a call
    that failed before any turn finished)."""
    match = _STDOUT_RE.search(text)
    if not match:
        return None
    totals: dict[str, int] = {}
    seen = False
    for line in match.group(1).strip().splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") != "turn.completed":
            continue
        usage = event.get("usage") or {}
        if not usage:
            continue
        seen = True
        totals["input_tokens"] = totals.get("input_tokens", 0) + int(usage.get("input_tokens") or 0)
        totals["output_tokens"] = totals.get("output_tokens", 0) + int(usage.get("output_tokens") or 0) + int(usage.get("reasoning_output_tokens") or 0)
        totals["cache_read_input_tokens"] = totals.get("cache_read_input_tokens", 0) + int(usage.get("cached_input_tokens") or 0)
        totals["cache_creation_input_tokens"] = totals.get("cache_creation_input_tokens", 0) + int(usage.get("cache_write_input_tokens") or 0)
    if not seen:
        return None
    return {"usage": totals}


def scan_invoke_logs(repo_root: str, run_id: str) -> list[dict]:
    """Token/cost records recovered from this run's AI invocation logs.

    Only keys the CLI actually reported are present in each record -- an
    absent key means "the CLI did not report it", which is different from
    zero and is preserved as such downstream.
    """
    run_path = runstore.run_dir(repo_root, run_id)
    if not os.path.isdir(run_path):
        return []
    records: list[dict] = []
    for filename in sorted(os.listdir(run_path)):
        role = role_for_log(filename)
        if role is None:
            continue
        with open(os.path.join(run_path, filename), "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
        parsed = parse_codex_invoke_log(text) if role == "codex" else parse_invoke_log(text)
        if not parsed:
            continue
        usage = parsed.get("usage") or {}
        record: dict = {"role": role, "source_file": filename}
        if "total_cost_usd" in parsed:
            record["cost_usd"] = parsed["total_cost_usd"]
        for key in TOKEN_FIELDS:
            if key in usage:
                record[key] = usage[key]
        # The models the CLI actually billed for this call. Recorded verbatim
        # rather than assuming the requested alias was honoured -- a session
        # can legitimately involve more than one model.
        if parsed.get("modelUsage"):
            record["models"] = sorted(parsed["modelUsage"].keys())
        records.append(record)
    return records


def _sum_or_unknown(records: list[dict], key: str) -> tuple[Any, Optional[str]]:
    """Sum `key` across records. Returns (value, note).

    If only some records carry the key, the value is UNKNOWN and the note
    records the partial sum -- a partial total must never be presented as
    if it were the whole.
    """
    if not records:
        return UNKNOWN, None
    present = [r[key] for r in records if key in r and r[key] is not None]
    if not present:
        return UNKNOWN, None
    if len(present) < len(records):
        return UNKNOWN, f"partial: {len(present)}/{len(records)} calls reported {key} (sum={sum(present)})"
    return sum(present), None


def _elapsed_seconds(metrics: dict) -> Any:
    start, end = metrics.get("start_time"), metrics.get("end_time")
    if not start or not end:
        return UNKNOWN
    try:
        fmt = "%Y-%m-%dT%H:%M:%S%z"
        return round((datetime.strptime(end, fmt) - datetime.strptime(start, fmt)).total_seconds(), 3)
    except (ValueError, TypeError):
        return UNKNOWN


def per_model_breakdown(records: list[dict], substrings: tuple[str, ...]) -> dict:
    """Sums token/cost fields across records whose `models` list contains a
    name matching any of `substrings` (case-insensitive substring, e.g.
    "sonnet" or "opus" against real modelUsage keys like "claude-sonnet-5").

    calls=0 with numeric 0s means "measured, and none happened" -- distinct
    from UNKNOWN, which means "no call/model data existed to measure at
    all" (e.g. a run predating model recording, log scan disabled). Only
    the latter case reports UNKNOWN.
    """
    matched = [
        r for r in records
        if any(s in m.lower() for m in (r.get("actual_models") or r.get("models") or []) for s in substrings)
    ]
    out: dict[str, Any] = {"calls": len(matched)}
    zero_or_unknown = 0 if records else UNKNOWN
    for field in TOKEN_FIELDS + ("cost_usd",):
        if not matched:
            out[field] = zero_or_unknown
            continue
        value, note = _sum_or_unknown(matched, field)
        out[field] = value
        if note:
            out[f"{field}_note"] = note
    return out


def per_provider_breakdown(records: list[dict], provider: str) -> dict:
    """Sums token/cost fields across records whose role maps to `provider`
    (see _ROLE_TO_PROVIDER). Same calls=0-vs-UNKNOWN convention as
    per_model_breakdown(): 0 means "measured, and none happened", UNKNOWN
    means "no call data existed to measure at all"."""
    matched = [r for r in records if _ROLE_TO_PROVIDER.get(r.get("role")) == provider]
    out: dict[str, Any] = {"calls": len(matched)}
    zero_or_unknown = 0 if records else UNKNOWN
    for field in TOKEN_FIELDS + ("cost_usd",):
        if not matched:
            out[field] = zero_or_unknown
            continue
        value, note = _sum_or_unknown(matched, field)
        out[field] = value
        if note:
            out[f"{field}_note"] = note
    return out


def _task_result(meta: dict) -> str:
    if meta.get("final_status"):
        return str(meta["final_status"])
    if meta.get("external_change_detected"):
        return "EXTERNAL_CHANGE_DETECTED"
    if meta.get("halted_human_required"):
        return "HUMAN_REQUIRED"
    escalation = meta.get("escalation") or {}
    if escalation.get("candidate"):
        return "ESCALATION_EXECUTED" if escalation.get("executed") else "ESCALATION_READY"
    if meta.get("failed"):
        return "FAILED"
    counts = meta.get("tests_after_qa_counts") or meta.get("tests_after_implement_counts")
    if meta.get("steps", {}).get("report", {}).get("status") == "completed" and counts:
        return "FAILED" if counts.get("failed_bool") else "OK"
    return "INCOMPLETE"


def _describe_drift(drift: dict) -> str:
    return (
        f"locked default={drift.get('locked_default')} escalation={drift.get('locked_escalation')}; "
        f"current default={drift.get('current_default')} escalation={drift.get('current_escalation')}"
    )


def model_usage_by_role(repo_root: str, run_id: str, *, allow_log_scan: bool = True) -> dict:
    """Per-role (planner/implement/qa/escalation) requested-vs-actual model
    breakdown for one run. A thin wrapper around model_audit.model_usage_by_role
    that sources records the same way collect_run() does (metadata first,
    falling back to raw invoke logs)."""
    meta = runstore.load_metadata(repo_root, run_id)
    records = (meta.get("metrics", {}) or {}).get("token_usage_by_call") or []
    if not records and allow_log_scan:
        records = scan_invoke_logs(repo_root, run_id)
    return model_audit.model_usage_by_role(records)


def _human_intervention_count(repo_root: str, run_id: str, metrics: dict) -> int:
    responses = runstore.list_indexed_files(repo_root, run_id, "human_response", ".md")
    return (
        int(metrics.get("human_required_count", 0) or 0)
        + int(metrics.get("external_change_detected_count", 0) or 0)
        + len(responses)
    )


def _human_total_interventions(repo_root: str, run_id: str, metrics: dict) -> int:
    """v0.6.1: superset of _human_intervention_count that also counts
    explicit approval acts (a y/N gate answered "y", or a human running
    `agent-flow escalate`) -- neither of those is a HUMAN_REQUIRED halt, so
    the pre-existing count never included them. Intended for measuring
    "how much human involvement did this run need, of any kind" (e.g. for
    a future autonomy-within-budget evaluation), distinct from
    human_required_count (blocking spec ambiguity only) and
    human_approval_count (routine sign-off only) individually."""
    return _human_intervention_count(repo_root, run_id, metrics) + int(metrics.get("human_approval_count", 0) or 0)


def collect_run(repo_root: str, run_id: str, *, allow_log_scan: bool = True) -> RunMetrics:
    meta = runstore.load_metadata(repo_root, run_id)
    metrics = meta.get("metrics", {}) or {}
    notes: list[str] = []

    by_call = metrics.get("token_usage_by_call")
    token_source = "unavailable"
    records: list[dict] = []
    if by_call:
        records = list(by_call)
        token_source = "metadata"
    elif allow_log_scan:
        records = scan_invoke_logs(repo_root, run_id)
        if records:
            token_source = "invoke_log"

    token_values: dict[str, Any] = {}
    for key in TOKEN_FIELDS:
        value, note = _sum_or_unknown(records, key)
        token_values[key] = value
        if note:
            notes.append(note)

    cost, cost_note = _sum_or_unknown(records, "cost_usd")
    if cost_note:
        notes.append(cost_note)

    # Pure sum of the three prompt-side buckets: how much input the model had
    # to be given, ignoring whether any of it was served from cache.
    # NOT a billed quantity -- cached reads cost far less than fresh input and
    # cache writes cost more, so this must never be presented as spend. Cost
    # is reported separately from the CLI's own measured total_cost_usd.
    parts = [token_values["input_tokens"], token_values["cache_creation_input_tokens"], token_values["cache_read_input_tokens"]]
    uncached_equivalent = sum(parts) if all(p != UNKNOWN for p in parts) else UNKNOWN

    models: list[str] = []
    model_records = records
    for record in records:
        for model in (record.get("actual_models") or record.get("models") or []):
            if model not in models:
                models.append(model)
    if not models and allow_log_scan:
        # Metadata written before model recording existed still has the
        # figures in the raw logs; read them rather than reporting unknown.
        model_records = scan_invoke_logs(repo_root, run_id)
        for record in model_records:
            for model in (record.get("actual_models") or record.get("models") or []):
                if model not in models:
                    models.append(model)

    sonnet_breakdown = per_model_breakdown(model_records, ("sonnet",))
    opus_breakdown = per_model_breakdown(model_records, ("opus",))
    claude_breakdown = per_provider_breakdown(records, "claude")
    codex_breakdown = per_provider_breakdown(records, "codex")
    local_breakdown = per_provider_breakdown(records, "local")
    escalation = meta.get("escalation") or {}

    requested_models: list[str] = []
    usage_statuses: list[str] = []
    for record in model_records:
        requested = record.get("requested_model")
        if requested and requested not in requested_models:
            requested_models.append(requested)
        actual = record.get("actual_models") or record.get("models")
        if requested or actual:
            usage_statuses.append(model_audit.classify_usage(requested, actual)["status"])

    model_policy = meta.get("model_policy") or {}
    drift = meta.get("model_policy_drift")
    transitions = metrics.get("model_transitions") or []
    last_transition = transitions[-1] if transitions else None

    role_counts: dict[str, int] = {}
    for record in records:
        role_counts[record.get("role", "other")] = role_counts.get(record.get("role", "other"), 0) + 1
    per_role_known = bool(records)

    counts = meta.get("tests_after_qa_counts") or meta.get("tests_after_implement_counts") or {}
    tests_passed = counts.get("passed") if counts.get("passed") is not None else UNKNOWN
    tests_failed = counts.get("failed") if counts.get("failed") is not None else UNKNOWN
    if counts and counts.get("total") is None:
        notes.append(f"test counts unparsed; exit_code={counts.get('exit_code')}")

    values = {
        "run_id": run_id,
        "mode": meta.get("mode", "baseline"),
        "executor": meta.get("executor") or UNKNOWN,
        "preflight_risk": meta.get("preflight_risk") or UNKNOWN,
        "fast_path_fallback": bool(meta.get("fast_path_fallback", False)),
        "models_used": ",".join(models) if models else UNKNOWN,
        "ai_invocation_total": metrics.get("ai_invocation_count", UNKNOWN),
        "ai_invocation_planner": role_counts.get("planner", 0) + role_counts.get("resume_planner", 0) if per_role_known else UNKNOWN,
        "ai_invocation_implement": role_counts.get("implement", 0) if per_role_known else UNKNOWN,
        "ai_invocation_qa": role_counts.get("qa", 0) if per_role_known else UNKNOWN,
        "ai_invocation_other": role_counts.get("codex", 0) + role_counts.get("other", 0) if per_role_known else UNKNOWN,
        "uncached_equivalent_input_tokens": uncached_equivalent,
        "total_cost_usd": cost,
        "elapsed_seconds": _elapsed_seconds(metrics),
        "test_invocation_count": metrics.get("test_invocation_count", UNKNOWN),
        "human_intervention_count": _human_intervention_count(repo_root, run_id, metrics),
        "task_result": _task_result(meta),
        "tests_passed": tests_passed,
        "tests_failed": tests_failed,
        "changed_file_count": metrics.get("changed_file_count", UNKNOWN),
        "token_source": token_source,
        "notes": "; ".join(notes) if notes else "",
        "sonnet_calls": sonnet_breakdown["calls"],
        "opus_calls": opus_breakdown["calls"],
        "sonnet_input_tokens": sonnet_breakdown["input_tokens"],
        "sonnet_output_tokens": sonnet_breakdown["output_tokens"],
        "sonnet_cache_read_input_tokens": sonnet_breakdown["cache_read_input_tokens"],
        "sonnet_cache_creation_input_tokens": sonnet_breakdown["cache_creation_input_tokens"],
        "sonnet_cost_usd": sonnet_breakdown["cost_usd"],
        "opus_input_tokens": opus_breakdown["input_tokens"],
        "opus_output_tokens": opus_breakdown["output_tokens"],
        "opus_cache_read_input_tokens": opus_breakdown["cache_read_input_tokens"],
        "opus_cache_creation_input_tokens": opus_breakdown["cache_creation_input_tokens"],
        "opus_cost_usd": opus_breakdown["cost_usd"],
        "claude_calls": claude_breakdown["calls"],
        "claude_input_tokens": claude_breakdown["input_tokens"],
        "claude_output_tokens": claude_breakdown["output_tokens"],
        "claude_cache_read_input_tokens": claude_breakdown["cache_read_input_tokens"],
        "claude_cache_creation_input_tokens": claude_breakdown["cache_creation_input_tokens"],
        "claude_cost_usd": claude_breakdown["cost_usd"],
        "codex_calls": codex_breakdown["calls"],
        "codex_input_tokens": codex_breakdown["input_tokens"],
        "codex_output_tokens": codex_breakdown["output_tokens"],
        "codex_cache_read_input_tokens": codex_breakdown["cache_read_input_tokens"],
        "codex_cache_creation_input_tokens": codex_breakdown["cache_creation_input_tokens"],
        "codex_cost_usd": codex_breakdown["cost_usd"],
        "local_calls": local_breakdown["calls"],
        "local_input_tokens": local_breakdown["input_tokens"],
        "local_output_tokens": local_breakdown["output_tokens"],
        "local_cache_read_input_tokens": local_breakdown["cache_read_input_tokens"],
        "local_cache_creation_input_tokens": local_breakdown["cache_creation_input_tokens"],
        "local_cost_usd": local_breakdown["cost_usd"],
        "escalation_count": 1 if escalation.get("candidate") else 0,
        "escalation_reason": escalation.get("reason") or "",
        "sonnet_fix_rounds": escalation.get("sonnet_attempts", UNKNOWN),
        "cost_before_escalation": meta.get("cost_before_escalation", UNKNOWN),
        "total_cost": cost,
        "elapsed_before_escalation": meta.get("elapsed_before_escalation", UNKNOWN),
        "total_elapsed": _elapsed_seconds(metrics),
        "final_executor": meta.get("executor") or UNKNOWN,
        "final_model": models[-1] if models else UNKNOWN,
        "final_result": _task_result(meta),
        "requested_models": ",".join(requested_models) if requested_models else UNKNOWN,
        "observed_models": ",".join(models) if models else UNKNOWN,
        "model_usage_status": model_audit.aggregate_status(usage_statuses) if usage_statuses else UNKNOWN,
        # "" (not UNKNOWN) means "checked, no drift" -- a real measurement,
        # distinct from "never checked". See config.detect_model_policy_drift.
        "model_policy_drift": _describe_drift(drift) if drift else "",
        "model_policy_locked_at": model_policy.get("locked_at", UNKNOWN),
        "transition_count": len(transitions),
        # "" / 0 (not UNKNOWN) when there were zero transitions -- that is
        # itself a known fact ("this run never transitioned models"), not a
        # measurement gap.
        "transition_from_model": last_transition.get("from_model", "") if last_transition else "",
        "transition_to_model": last_transition.get("to_model", "") if last_transition else "",
        "transition_packet_bytes": last_transition.get("packet_bytes", 0) if last_transition else 0,
        "transition_packet_chars": last_transition.get("packet_chars", 0) if last_transition else 0,
        "transition_context_files": ",".join(last_transition.get("context_files", [])) if last_transition else "",
        "full_context_reused": any(t.get("full_context_reused") for t in transitions) if transitions else False,
        "opus_elapsed_seconds": metrics.get("opus_elapsed_seconds", UNKNOWN),
        "test_attempts": metrics.get("test_attempts", UNKNOWN),
        "first_test_result": metrics.get("first_test_result", UNKNOWN),
        "final_test_result": metrics.get("final_test_result", UNKNOWN),
        "initial_failure_observed": metrics.get("initial_failure_observed", False),
        "failure_resolved_by_change": metrics.get("failure_resolved_by_change", False),
        "transient_failure_observed": metrics.get("transient_failure_observed", False),
        "transient_artifacts_ignored_count": metrics.get("transient_artifacts_ignored_count", 0),
        "human_approval_count": int(metrics.get("human_approval_count", 0) or 0),
        "human_total_interventions": _human_total_interventions(repo_root, run_id, metrics),
        "reconcile_count": metrics.get("reconcile_count", 0),
        "reconcile_tests": metrics.get("reconcile_tests", UNKNOWN),
        "reconcile_result": metrics.get("reconcile_result", UNKNOWN),
        "reconcile_elapsed": metrics.get("reconcile_elapsed", UNKNOWN),
        "additional_ai_calls": metrics.get("additional_ai_calls", UNKNOWN),
        "additional_ai_cost": metrics.get("additional_ai_cost", UNKNOWN),
        **token_values,
    }
    return RunMetrics(run_id=run_id, values={k: values.get(k, UNKNOWN) for k in FIELDS})


def collect_runs(repo_root: str, run_ids: Optional[list[str]] = None, *, allow_log_scan: bool = True) -> list[RunMetrics]:
    ids = run_ids if run_ids is not None else runstore.list_runs(repo_root)
    rows = []
    for run_id in ids:
        try:
            rows.append(collect_run(repo_root, run_id, allow_log_scan=allow_log_scan))
        except (FileNotFoundError, json.JSONDecodeError):
            continue
    return rows


def diff_rows(a: RunMetrics, b: RunMetrics) -> dict:
    """Field-by-field A vs B. Any field that is UNKNOWN on either side
    yields UNKNOWN delta/ratio rather than treating the missing side as 0."""
    result = {}
    for field in FIELDS:
        av, bv = a.get(field), b.get(field)
        entry: dict[str, Any] = {"a": av, "b": bv, "delta": UNKNOWN, "ratio": UNKNOWN}
        if isinstance(av, (int, float)) and isinstance(bv, (int, float)) and not isinstance(av, bool) and not isinstance(bv, bool):
            entry["delta"] = round(bv - av, 6)
            entry["ratio"] = round(bv / av, 6) if av else UNKNOWN
        result[field] = entry
    return result


def provider_usage_share(rows: list[RunMetrics]) -> dict:
    """Fraction of total AI calls (across the given rows) made through each
    provider. UNKNOWN for a provider whose call count was never measured
    in ANY row; 0.0 is a real "this provider was never used", distinct
    from that."""
    counts = {"claude": 0, "codex": 0, "local": 0}
    any_known = False
    for row in rows:
        for provider in counts:
            value = row.get(f"{provider}_calls")
            if isinstance(value, int):
                counts[provider] += value
                any_known = True
    total = sum(counts.values())
    if not any_known or total == 0:
        return {p: UNKNOWN for p in counts}
    return {p: round(counts[p] / total, 4) for p in counts}


def tasks_before_first_provider_exhaustion(repo_root: str, run_ids: Optional[list[str]] = None) -> dict:
    """For each provider, how many runs (in chronological order, i.e.
    runstore.list_runs()'s own sort order) completed before the first one
    whose recorded invocation_failures include a PROVIDER_QUOTA_EXHAUSTED
    classification for that provider (see failure_classify.py /
    cli._record_invocation_failure).

    Returns an int (count of prior runs) if exhaustion was ever observed
    for that provider, the string "not_observed" if every given run was
    checked and none showed it, or UNKNOWN only when there was no run data
    to check at all (an empty run set) -- "never happened, in what we
    could check" must never collapse into "we don't know"."""
    ids = run_ids if run_ids is not None else runstore.list_runs(repo_root)
    if not ids:
        return {"claude": UNKNOWN, "codex": UNKNOWN, "local": UNKNOWN}
    result: dict[str, Any] = {"claude": "not_observed", "codex": "not_observed", "local": "not_observed"}
    for index, run_id in enumerate(ids):
        try:
            meta = runstore.load_metadata(repo_root, run_id)
        except (FileNotFoundError, json.JSONDecodeError):
            continue
        failures = (meta.get("metrics", {}) or {}).get("invocation_failures") or []
        for failure in failures:
            provider = failure.get("provider")
            if provider in result and result[provider] == "not_observed" and failure.get("category") == "PROVIDER_QUOTA_EXHAUSTED":
                result[provider] = index
    return result


def unused_provider_capacity_at_stop() -> dict:
    """Deliberately always UNKNOWN for every provider: neither the claude
    nor codex CLI exposes a live remaining-quota figure (confirmed via
    `--help` and real invocation output as of the versions this project
    has verified against -- see docs/AGENT_FLOW.md). Reporting anything
    other than UNKNOWN here would mean inventing a number, which is the
    one thing this module refuses to do. Kept as a function (not a
    constant) so a future CLI version that does expose this can replace
    the body without changing every call site."""
    return {"claude": UNKNOWN, "codex": UNKNOWN, "local": UNKNOWN}


def aggregate_provider_metrics(repo_root: str, run_ids: Optional[list[str]] = None) -> dict:
    """Cross-run provider-distribution metrics (v0.10) for a batch of runs
    -- provider_usage_share and tasks_before_first_provider_exhaustion are
    real, measured-only figures; unused_provider_capacity_at_stop is
    always unknown by design (see its own docstring)."""
    ids = run_ids if run_ids is not None else runstore.list_runs(repo_root)
    rows = collect_runs(repo_root, ids)
    return {
        "provider_usage_share": provider_usage_share(rows),
        "tasks_before_first_provider_exhaustion": tasks_before_first_provider_exhaustion(repo_root, ids),
        "unused_provider_capacity_at_stop": unused_provider_capacity_at_stop(),
    }


def render_table(rows: list[RunMetrics], *, fmt: str = "md") -> str:
    if fmt == "json":
        return json.dumps([r.values for r in rows], ensure_ascii=False, indent=2, sort_keys=True)

    def cell(value: Any) -> str:
        if value is None:
            return UNKNOWN
        if value == "":
            # An empty `notes` means "nothing to flag", which is real
            # information -- not a missing measurement. Only None is unknown.
            return "-"
        return str(value)

    if fmt == "tsv":
        lines = ["\t".join(FIELDS)]
        lines += ["\t".join(cell(r.get(f)) for f in FIELDS) for r in rows]
        return "\n".join(lines)

    # Markdown: transposed (fields as rows) because there are many fields and
    # usually only a couple of runs being compared.
    header = "| field | " + " | ".join(r.run_id for r in rows) + " |"
    sep = "|---|" + "---|" * len(rows)
    lines = [header, sep]
    for field in FIELDS:
        lines.append(f"| {field} | " + " | ".join(cell(r.get(field)) for r in rows) + " |")
    return "\n".join(lines)
