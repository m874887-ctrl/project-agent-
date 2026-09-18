from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import signal
import sys
import time
from datetime import datetime
from typing import Optional

from . import (
    benchmark, classify, clipboard, codex_activity, config as config_mod, context_reducer, dashboard, deadline,
    doctor, escalation, experiment_export, failure_classify, fingerprint, gitutil, local_preprocessor, lock, metrics as metrics_mod,
    human_labels, model_audit, packet, pilot, preflight, provider_fallback, provider_health, reset_schedule,
    resource_rebalance, routing, run_time, runstore, status_sync, task_bridge, task_intake, templates, unattended,
)
from .logging_util import run_logged

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from agents import claude_adapter, codex_adapter  # noqa: E402

DIFF_INLINE_LIMIT = 20000


def find_repo_root() -> str:
    try:
        return gitutil.toplevel(os.getcwd())
    except gitutil.GitError as exc:
        raise SystemExit(f"gitリポジトリの中で実行してください: {exc}")


def _run_dir_rel(run_id: str) -> str:
    return f"docs/agent_runs/{run_id}"


def _parse_test_counts_from_text(text: str) -> Optional[dict]:
    """Best-effort count extraction for a couple of known test-runner output
    shapes. Returns None (not a failure) when the format isn't recognized --
    `_test_counts` below always falls back to the process exit code, which
    is the one signal every test framework provides, so an unparseable
    summary never means "assume success"."""
    # node --test (this project's own runner)
    tests = re.search(r"ℹ tests (\d+)", text)
    passed = re.search(r"ℹ pass (\d+)", text)
    failed = re.search(r"ℹ fail (\d+)", text)
    if tests and passed and failed:
        return {"total": int(tests.group(1)), "passed": int(passed.group(1)), "failed": int(failed.group(1))}
    # python -m unittest [-v]
    m = re.search(r"Ran (\d+) tests?", text)
    if m:
        total = int(m.group(1))
        fail_m = re.search(r"FAILED \(([^)]*)\)", text)
        if fail_m:
            failed = sum(int(n) for n in re.findall(r"(?:failures|errors)=(\d+)", fail_m.group(1)))
        else:
            failed = 0
        return {"total": total, "passed": total - failed, "failed": failed}
    return None


def _test_counts(combined_output: str, exit_code: Optional[int]) -> dict:
    """Always returns usable counts. `total`/`passed`/`failed` are the
    parsed numbers when a known format matched, else None; `failed_bool`
    (used for pass/fail decisions everywhere else) prefers the parsed
    count but falls back to the exit code -- every test command has one,
    even ones this parser has never seen before."""
    parsed = _parse_test_counts_from_text(combined_output)
    if parsed:
        return {**parsed, "exit_code": exit_code, "failed_bool": parsed["failed"] > 0}
    return {
        "total": None, "passed": None, "failed": None,
        "exit_code": exit_code, "failed_bool": bool(exit_code),
    }


def _test_summary(counts: dict) -> str:
    if counts["total"] is not None:
        return f"総数 {counts['total']} / 成功 {counts['passed']} / 失敗 {counts['failed']}"
    status = "失敗" if counts["failed_bool"] else "成功"
    return f"(件数は解析できませんでした。exit_code={counts['exit_code']} から{status}と判定。tests.log参照)"


def _run_tests(repo_root: str, log_path: str, config: dict) -> tuple[str, str, dict]:
    result = run_logged(config_mod.test_command(config), cwd=repo_root, log_path=log_path, timeout=300)
    combined = result.stdout + "\n" + result.stderr
    counts = _test_counts(combined, result.exit_code)
    return _test_summary(counts), combined, counts


def _print(msg: str) -> None:
    print(msg)


def _read_text_source(
    *, inline: Optional[str], file_path: Optional[str], use_clipboard: bool, label: str
) -> str:
    """Shared input resolution for `new` and `resume`: --file > --clipboard
    > inline positional > stdin, in that precedence order."""
    if file_path:
        with open(file_path, "r", encoding="utf-8") as f:
            return f.read()
    if use_clipboard:
        try:
            return clipboard.read_clipboard()
        except clipboard.ClipboardUnavailableError as exc:
            raise SystemExit(str(exc))
    if inline:
        return inline
    if sys.stdin.isatty():
        _print(f"{label}を標準入力から読み込みます。入力後 Ctrl+D で終了してください。")
    return sys.stdin.read()


def _load_config(repo_root: str) -> dict:
    try:
        return config_mod.load_config(repo_root)
    except ValueError as exc:
        raise SystemExit(str(exc))


def _record_token_usage(
    repo_root: str, run_id: str, role: str, invocation, *,
    requested_model: Optional[str] = None, policy_model: Optional[str] = None,
) -> None:
    """Best-effort: `claude -p --output-format json` reports real token/cost
    figures when the call succeeds. Never invent a number -- if the field
    isn't in the JSON, it's simply omitted from the record, and the
    summary metric stays "unknown" until at least one real record exists.

    `requested_model` is what was actually passed to claude_adapter.invoke()
    for this call; `policy_model` is the run's locked model_policy value it
    was resolved from (see _lock_model_policy). They agree in every path
    this turn wires up -- both are recorded anyway so a future call that
    legitimately diverges (e.g. a one-off override) is auditable rather
    than silently indistinguishable from the normal case."""
    pj = getattr(invocation, "parsed_json", None)
    if not pj:
        return
    usage = pj.get("usage") or {}
    record = {"role": role, "cost_usd": pj.get("total_cost_usd")}
    if requested_model is not None:
        record["requested_model"] = requested_model
    if policy_model is not None:
        record["policy_model"] = policy_model
    for key in ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"):
        if key in usage:
            record[key] = usage[key]
    # The models actually billed for this call. Recorded from the response
    # rather than assumed from the requested alias -- a session can involve
    # more than one model, and the alias is only a request. actual_models is
    # the canonical name (see model_audit.py); models is kept alongside it
    # for backward compatibility with records/tests written before v0.4.
    if pj.get("modelUsage"):
        actual = sorted(pj["modelUsage"].keys())
        record["actual_models"] = actual
        record["models"] = actual
    _append_token_record_and_recompute(repo_root, run_id, record)


def _record_codex_token_usage(
    repo_root: str, run_id: str, invocation, *, requested_model: Optional[str] = None,
    context_stats: Optional[dict] = None, activity: Optional["codex_activity.CodexActivity"] = None,
) -> None:
    """Codex counterpart of _record_token_usage(). `codex exec --json`
    reports real measured input/output/cache token counts (see
    agents.codex_adapter.parse_usage_jsonl) but no cost figure -- cost_usd
    is simply omitted from the record (never set to 0 or guessed), so
    every downstream sum/UNKNOWN rule already in metrics.py treats codex
    cost the same way it treats any other call that reported no cost.

    v0.11: also folds in prompt/context sizing (context_stats, from
    _gather_fast_mode_context) and post-hoc activity analysis (activity,
    from codex_activity.analyze_codex_log on the just-written log) into
    the same per-call record, so a single row answers both "what did this
    call cost" and "what did agent-flow give it vs. what did it go find
    on its own". Appends a record whenever ANY of usage/context_stats/
    activity has data -- previously a call whose usage never parsed (e.g.
    it failed before any turn completed) got no record at all, which
    would have silently dropped the context/activity data too."""
    usage = getattr(invocation, "parsed_usage", None)
    record: dict = {"role": "codex", "provider": "codex"}
    if requested_model is not None:
        record["requested_model"] = requested_model
    has_data = False
    if usage:
        has_data = True
        for key in ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"):
            if key in usage:
                record[key] = usage[key]
    if context_stats:
        has_data = True
        record.update(context_stats)
    if activity is not None:
        has_data = True
        record["codex_activity"] = activity.to_dict()
    if not has_data:
        return
    _append_token_record_and_recompute(repo_root, run_id, record)


# Deliberately small: this embeds *full file content* (not pointers), so
# it must stay much tighter than context_reducer's own max_context_bytes
# (200_000 by default, sized for its pointer-only packet). Fixed rather
# than config-driven for now -- v0.11's brief is a minimal, measured
# improvement, not a new tunable subsystem.
_FAST_MODE_MAX_SUPPLIED_FILES = 5
_FAST_MODE_MAX_SUPPLIED_BYTES = 6000


def _gather_fast_mode_context(repo_root: str, run_id: str, config: dict) -> dict:
    """v0.11 context-first prompting: reuse the existing deterministic
    Context Reducer (context_reducer.py -- no AI call, already used
    elsewhere for the ChatGPT review packet) to find files relevant to
    this request, and embed their *actual content* directly into the
    Codex prompt via render_codex_prompt's `supplied_files`, instead of
    only naming files and letting Codex rediscover them via shell
    exploration. This is what a real end-to-end run showed was missing:
    the reducer already existed but was never invoked on the fast/routed
    (planner-skipping) implement path.

    Read-only, deterministic, no AI call. Bounded by
    _FAST_MODE_MAX_SUPPLIED_FILES/_FAST_MODE_MAX_SUPPLIED_BYTES so this
    cannot itself become the next source of prompt bloat; a candidate
    that would exceed the remaining byte budget is truncated (noted
    inline) rather than silently dropped, so at least a partial, real
    excerpt is still supplied.
    """
    result = context_reducer.reduce_context(repo_root, run_id, config=config)
    supplied_files: list[tuple[str, str]] = []
    total_bytes = 0
    for candidate in result.candidates:
        if len(supplied_files) >= _FAST_MODE_MAX_SUPPLIED_FILES:
            break
        full_path = os.path.join(repo_root, candidate.path)
        try:
            with open(full_path, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()
        except OSError:
            continue
        content_bytes = content.encode("utf-8")
        if total_bytes + len(content_bytes) > _FAST_MODE_MAX_SUPPLIED_BYTES:
            suffix = "\n...(truncated, budget内で収まらないため省略)"
            remaining = _FAST_MODE_MAX_SUPPLIED_BYTES - total_bytes - len(suffix.encode("utf-8"))
            if remaining < 200:
                break
            content = content_bytes[:remaining].decode("utf-8", errors="ignore") + suffix
            content_bytes = content.encode("utf-8")
        supplied_files.append((candidate.path, content))
        total_bytes += len(content_bytes)

    context_packet_text = context_reducer.render_context_packet(result)
    return {
        "supplied_files": supplied_files,
        "context_packet_text": context_packet_text,
        "stats": {
            "context_packet_bytes": len(context_packet_text.encode("utf-8")),
            "supplied_file_count": len(supplied_files),
            "supplied_source_bytes": total_bytes,
            "reduction_candidate_count": len(result.candidates),
            "reduction_confidence": result.confidence,
        },
    }


def _append_token_record_and_recompute(repo_root: str, run_id: str, record: dict) -> None:
    runstore.append_metric_record(repo_root, run_id, "token_usage_by_call", record)

    meta = runstore.load_metadata(repo_root, run_id)
    calls = meta.get("metrics", {}).get("token_usage_by_call", [])
    total_cost = sum(c["cost_usd"] for c in calls if c.get("cost_usd") is not None)
    total_in = sum(c["input_tokens"] for c in calls if c.get("input_tokens") is not None)
    total_out = sum(c["output_tokens"] for c in calls if c.get("output_tokens") is not None)
    runstore.set_metric(
        repo_root, run_id, "token_usage",
        {"total_cost_usd": round(total_cost, 6), "input_tokens": total_in, "output_tokens": total_out, "calls": len(calls)},
    )


def _record_invocation_failure(repo_root: str, run_id: str, step: str, invocation, *, provider: str = "claude") -> dict:
    """Best-effort classification (see failure_classify.py) of why an AI
    CLI call failed, recorded alongside the existing "failed" step marker
    -- purely additive instrumentation, never changes control flow or
    causes a retry. `provider` tags which CLI failed (claude/codex) so
    cross-run aggregates (see metrics.aggregate_provider_metrics) can
    answer "how many tasks ran before Claude's quota was first hit" per
    provider, not just in aggregate. Returns the classification dict for
    the caller to log if useful."""
    classification = failure_classify.classify_failure(invocation.result)
    runstore.append_metric_record(repo_root, run_id, "invocation_failures", {
        "step": step, "provider": provider, "exit_code": invocation.result.exit_code, **classification,
    })
    return classification


# ---------------------------------------------------------------------------
# v0.12: provider quota fallback, pause/resume, active-time vs. hard deadline
# ---------------------------------------------------------------------------

def _get_or_init_time_control(repo_root: str, run_id: str, meta: dict, config: dict) -> "run_time.RunTimeState":
    """The run's RunTimeState, restored from meta["time_control"] if
    present, else lazily initialized (anchored at the run's own
    created_at, not "now" -- so active_elapsed correctly includes time
    already spent before this is first called) from optional
    workflow.active_budget_minutes / workflow.hard_deadline_at /
    workflow.finalization_reserve_minutes config values. A run that never
    configures any of these still gets a RunTimeState (state=RUNNING, no
    budget/deadline), so pause/resume/status all have something real to
    operate on -- but should_start_new_task() is always True for it,
    identical to today's unbounded behavior."""
    raw = meta.get("time_control")
    if raw:
        return run_time.RunTimeState.from_dict(raw)
    workflow = config.get("workflow", {}) or {}
    return run_time.RunTimeState.start(
        meta.get("created_at"),
        active_budget_minutes=workflow.get("active_budget_minutes"),
        hard_deadline_at=workflow.get("hard_deadline_at"),
        finalization_reserve_minutes=float(workflow.get("finalization_reserve_minutes") or 0.0),
    )


def _save_time_control(repo_root: str, run_id: str, rt: "run_time.RunTimeState") -> None:
    runstore.update_metadata(repo_root, run_id, time_control=rt.to_dict())


# v0.13 ---------------------------------------------------------------------
# A "session" is the sequence of `agent-flow new`/`run` invocations that
# make up one long unattended stretch (e.g. Night Ops). It needs ONE
# continuous active-time budget spanning every task in it -- a per-run
# RunTimeState (above) cannot answer "should a brand new task even start",
# since a fresh run has never accumulated any elapsed time of its own.
# This reuses the exact same RunTimeState class, just persisted at the
# runs root (runstore.session_time_control_path) instead of inside one
# run's metadata.json -- not a second state machine, the same one at a
# different scope.

def _get_or_init_session_time_control(repo_root: str, config: dict) -> "run_time.RunTimeState":
    raw = runstore.load_session_time_control(repo_root)
    if raw:
        return run_time.RunTimeState.from_dict(raw)
    workflow = config.get("workflow", {}) or {}
    rt = run_time.RunTimeState.start(
        active_budget_minutes=workflow.get("active_budget_minutes"),
        hard_deadline_at=workflow.get("hard_deadline_at"),
        finalization_reserve_minutes=float(workflow.get("finalization_reserve_minutes") or 0.0),
    )
    runstore.save_session_time_control(repo_root, rt.to_dict())
    return rt


def _save_session_time_control(repo_root: str, rt: "run_time.RunTimeState") -> None:
    runstore.save_session_time_control(repo_root, rt.to_dict())


def _pause_session(repo_root: str, config: dict, *, reason: str, category: str, provider_state: Optional[dict] = None) -> None:
    rt = _get_or_init_session_time_control(repo_root, config)
    if rt.state == run_time.PAUSED:
        return  # already paused (e.g. a second stage failed before anyone resumed) -- nothing to do
    rt.pause(reason=reason, category=category, provider_state=provider_state)
    _save_session_time_control(repo_root, rt)


def _pause_run(
    repo_root: str, run_id: str, config: dict, meta: dict, *, reason: str,
    phase: str = "unknown", category: str = run_time.PAUSE_MANUAL, provider_state: Optional[dict] = None,
) -> None:
    """Transition to PAUSED and snapshot the working tree as the new
    baseline -- reuses the exact same fingerprint/baseline machinery
    _idle_drift_check already relies on, so a resume automatically gets
    external-change protection for anything that happened during the
    pause, with no new drift-detection logic. Also pauses the session
    (see above) for a provider-capacity reason -- a Claude/Codex quota
    exhaustion affects the whole session's ability to do more work, not
    only this one run."""
    rt = _get_or_init_time_control(repo_root, run_id, meta, config)
    rt.pause(reason=reason, category=category, provider_state=provider_state)
    _save_time_control(repo_root, run_id, rt)
    runstore.save_baseline_snapshot(repo_root, run_id, _snapshot(repo_root, run_id))
    runstore.mark_step(repo_root, run_id, "pause", "paused", reason=reason, phase=phase)
    if category in (run_time.PAUSE_PROVIDER_QUOTA, run_time.PAUSE_RATE_LIMIT):
        _pause_session(repo_root, config, reason=reason, category=category, provider_state=provider_state)


def _route_provider_failure(
    repo_root: str, run_id: str, config: dict, meta: dict, classification: dict, *, provider: str, risk: str,
    has_fallback_target: bool = True,
) -> "provider_fallback.FallbackDecision":
    """Wraps provider_fallback.decide() with this run's actual context
    (parsed Request Packet, preflight signals, prior fallback count, and
    whether the *other* provider has itself already been reported
    exhausted this run).

    `has_fallback_target=False` (planner/QA/resume/escalate -- see their
    call sites) downgrades what would otherwise be a FALLBACK into a
    PAUSE: none of those stages has an implemented alternate-provider
    path today (they are Claude-only; there is no "Codex planner",
    "Codex QA reviewer", or "Codex escalation target" in this codebase),
    so switching providers is not an available action for them -- the
    correct response to a capacity failure there is to preserve the
    work done so far and wait, not to fail outright (the pre-v0.13
    behavior) or claim a fallback that cannot actually happen.
    """
    req = packet.parse_request_packet(runstore.read_run_file(repo_root, run_id, "request_original.md") or "")
    other_provider = "claude" if provider == "codex" else "codex"
    exhausted_providers = set(meta.get("provider_exhausted", []) or [])
    decision = provider_fallback.decide(
        category=classification.get("category", failure_classify.INVOCATION_FAILED),
        failed_provider=provider, risk=risk, meta=meta, req=req,
        preflight_signals=meta.get("preflight_signals"),
        other_provider_known_exhausted=other_provider in exhausted_providers,
        fallback_count_so_far=int(meta.get("provider_fallback_count", 0) or 0),
    )
    if decision.action == provider_fallback.FALLBACK and not has_fallback_target:
        return provider_fallback.FallbackDecision(
            provider_fallback.PAUSE,
            f"{decision.reason}（ただしこのstageには実装済みの代替providerがないためPAUSEします）",
        )
    return decision


def _apply_provider_failure_decision(
    repo_root: str, run_id: str, config: dict, meta: dict, decision: "provider_fallback.FallbackDecision", *,
    provider: str, category: str, phase: str = "unknown",
) -> int:
    """Acts on a FallbackDecision that was not STOP (STOP means: do
    nothing here, let the existing pre-v0.12 failure path continue
    exactly as before). Returns the exit code the caller should return
    immediately. `category` (PAUSE_PROVIDER_QUOTA or PAUSE_RATE_LIMIT --
    the caller already knows which, from the classification) is threaded
    through to _pause_run/_pause_session for the resume-safety
    distinction cmd_continue makes (see run_time.PAUSE_* docs)."""
    exhausted = set(meta.get("provider_exhausted", []) or [])
    if decision.action == provider_fallback.PAUSE:
        exhausted.add(provider)
        runstore.update_metadata(repo_root, run_id, provider_exhausted=sorted(exhausted))
        _pause_run(
            repo_root, run_id, config, meta, reason=f"{decision.reason}", phase=phase, category=category,
            provider_state={p: "PROVIDER_QUOTA_EXHAUSTED" for p in exhausted},
        )
        _print(f"PAUSED: {decision.reason}")
        _print(f"再開するには: agent-flow continue --run {run_id}")
        return PAUSED_EXIT_CODE

    # FALLBACK
    exhausted.add(provider)
    runstore.update_metadata(
        repo_root, run_id, executor=decision.target_provider.upper(),
        executor_matched_via=f"provider_fallback ({decision.reason})",
        provider_exhausted=sorted(exhausted),
        provider_fallback_count=int(meta.get("provider_fallback_count", 0) or 0) + 1,
    )
    runstore.append_metric_record(repo_root, run_id, "provider_fallbacks", {
        "from_provider": provider, "to_provider": decision.target_provider, "reason": decision.reason, "phase": phase,
    })
    _print(f"PROVIDER FALLBACK: {decision.reason}")
    _print(f"executorを{decision.target_provider.upper()}へ切り替えました。再実行するには: agent-flow implement --run {run_id}")
    return PROVIDER_FALLBACK_EXIT_CODE


def _check_session_gate(repo_root: str, config: dict, *, now: Optional[str] = None) -> Optional[int]:
    """v0.13: the actual "long-run" connection point -- checked once, at
    the top of cmd_new(), which is the real "about to start a new task"
    moment in agent-flow's existing structure (there is no separate
    internal scheduler/loop to hook into; a long-run session is just
    many sequential `agent-flow new`/`run` invocations by a human or an
    orchestrating AI, so this is where "should a new task start" has to
    live). Returns None when a new task may proceed (including the
    entirely-unbounded case: no active_budget_minutes/hard_deadline_at
    configured at all, identical to every run before v0.13). Returns an
    exit code otherwise -- the caller must not create a new run.

    `now` is a testability seam only (fake-clock regression tests --
    real CLI use always leaves it None, meaning "the real current time").

    Does NOT touch any already-in-progress run: cmd_implement/cmd_qa/
    cmd_report etc. are never gated here, so a task already under way
    when the budget is exhausted still finishes via its own existing
    tests/report path, exactly as the brief asked for.
    """
    session_rt = _get_or_init_session_time_control(repo_root, config)

    if session_rt.state == run_time.PAUSED:
        _print(f"session is PAUSED（{session_rt.pause_category}）: {session_rt.pause_reason}")
        _print(f"再開するには: agent-flow continue --session")
        return SESSION_PAUSED_EXIT_CODE

    if session_rt.state == run_time.WAITING_FOR_CAPACITY:
        # Deadline-Aware Unattended Run (v0.1): the hard deadline always
        # wins, even if the session never got past waiting and did zero
        # work (see unattended.py's module docstring).
        if session_rt.past_hard_deadline(now):
            session_rt.finalize(now)
            _save_session_time_control(repo_root, session_rt)
            _print("hard_deadline_atに到達したため、容量回復待ちのまま新規taskを開始せずFINALIZINGへ移行しました。")
            return SESSION_DEADLINE_EXIT_CODE
        # Re-evaluate: either the configured wait_until cutoff has passed,
        # or a provider became usable earlier than expected -- either way
        # this is a cheap, no-AI-call, rule-based re-check (see
        # unattended.capacity_now_usable), safe to run on every command
        # invocation, not just on a fixed schedule.
        if session_rt.capacity_wait_expired(now) or unattended.capacity_now_usable(config, now=now):
            session_rt.begin_active_work(now)
            _save_session_time_control(repo_root, session_rt)
            _print("容量回復待ち（WAITING_FOR_CAPACITY）を終了し、RUNNINGへ移行しました。")
            # Fall through: session_rt is now RUNNING, continue the normal
            # budget/deadline evaluation below using the same object.
        else:
            _print(f"session は容量回復待ち（WAITING_FOR_CAPACITY）です。待機予定: {session_rt.wait_until}")
            _print("しばらくしてから同じコマンドを再実行するか、`agent-flow unattended status` で状況を確認してください。")
            return SESSION_WAITING_EXIT_CODE

    if session_rt.active_budget_minutes is None and session_rt.hard_deadline_at is None:
        return None  # unbounded session -- pre-v0.13 behavior, unchanged

    if session_rt.should_start_new_task(now):
        return None

    if session_rt.past_hard_deadline(now):
        _print("hard_deadline_atに到達したため新規taskを開始しません。")
        return SESSION_DEADLINE_EXIT_CODE

    # Not paused, not past the hard deadline, but should_start_new_task()
    # is False: the active-time budget (minus finalization reserve) is
    # spent. Enter FINALIZING -- new tasks stop, but nothing about an
    # already-in-progress run is touched.
    if session_rt.state == run_time.RUNNING:
        session_rt.finalize()
        _save_session_time_control(repo_root, session_rt)
    _print("active budget（finalization reserve控除後）に到達したためFINALIZINGへ移行しました。")
    _print("新規taskは開始しません。進行中のtaskがあれば、そのまま tests/report で完了させてください。")
    return SESSION_FINALIZING_EXIT_CODE


def _resolve_profile(args: argparse.Namespace, config: dict) -> str:
    try:
        return config_mod.resolve_profile(getattr(args, "profile", None), config)
    except ValueError as exc:
        raise SystemExit(str(exc))


def _lock_model_policy(repo_root: str, run_id: str, config: dict, cli_model: Optional[str]) -> dict:
    """Model Policy Lock (v0.4, timing improved in v0.5): a run's model
    policy is snapshotted once and every later call for that run reuses the
    stored policy -- .agent-flow.json changing mid-run never retargets an
    in-progress run (only MODEL_POLICY_DRIFT gets recorded, informationally).

    As of v0.5, `cmd_new` calls this immediately at run creation, so the
    normal case locks *before* `plan` ever runs (Request登録 -> config変更
    -> plan開始 でもmodelが変わらない). This function is also still called
    from cmd_plan/cmd_implement/cmd_qa/cmd_resume, which makes it double as
    the backward-compatible fallback for runs created before v0.5 (or by
    anything that calls runstore.create_run() directly): whichever call
    finds no model_policy yet is the one that locks it.

    `cli_model` is the raw --model value for *this* call (may be None). It
    only has any effect on the call that actually performs the lock (it
    becomes part of the locked policy's "default"); on every later call it
    is compared against the already-locked policy and, if different,
    ignored with a warning -- an existing run's model is never silently
    changed. Use a new run to pick up a new policy.

    The same lock event also fixes this run's model_transition_policy
    (v0.5): compressed-handoff only, never full-context inheritance. See
    packet.render_model_transition_packet()."""
    meta = runstore.load_metadata(repo_root, run_id)
    policy = meta.get("model_policy")
    if policy is None:
        policy = config_mod.build_model_policy(repo_root, config, cli_model=cli_model)
        runstore.update_metadata(
            repo_root, run_id, model_policy=policy,
            model_transition_policy={"mode": "compressed", "inherit_full_context": False},
        )
        return policy

    drift = config_mod.detect_model_policy_drift(policy, config)
    runstore.update_metadata(repo_root, run_id, model_policy_drift=drift)
    if cli_model and cli_model != policy["default"]:
        _print(
            f"警告: このrunのmodel policyは既に固定されています（default={policy['default']}）。"
            f"--model {cli_model} は無視されました。新しい設定で実行するには新しいrunを作成してください。"
        )
    return policy


EXTERNAL_CHANGE_EXIT_CODE = 4


def _seconds_between(start_ts: str, end_ts: str) -> object:
    """Elapsed seconds between two "%Y-%m-%dT%H:%M:%S%z" timestamps, or
    "unknown" if either is missing/malformed -- never a guess (same rule as
    metrics._elapsed_seconds, duplicated here rather than imported to keep
    metrics.py free of any cli.py dependency)."""
    if not start_ts or not end_ts:
        return "unknown"
    try:
        fmt = "%Y-%m-%dT%H:%M:%S%z"
        return round((datetime.strptime(end_ts, fmt) - datetime.strptime(start_ts, fmt)).total_seconds(), 3)
    except (ValueError, TypeError):
        return "unknown"


def _snapshot(repo_root: str, run_id: str) -> dict:
    return fingerprint.build_snapshot(repo_root, run_dir_rel=_run_dir_rel(run_id))


def _transient_patterns(config: dict) -> tuple[str, ...]:
    """Project-configured (or default) patterns for paths that must never,
    by themselves, count as an EXTERNAL_CHANGE (v0.6.1). See
    fingerprint.DEFAULT_TRANSIENT_ARTIFACT_EXCLUDES and
    config.DEFAULT_CONFIG["fingerprint"]."""
    raw = (config.get("fingerprint", {}) or {}).get("transient_artifact_excludes")
    if not raw:
        return fingerprint.DEFAULT_TRANSIENT_ARTIFACT_EXCLUDES
    return tuple(raw)


def _note_transient_artifacts(repo_root: str, run_id: str, drift: "fingerprint.DriftResult") -> None:
    """Observability only: record that EXPECTED_TRANSIENT_ARTIFACT paths
    were seen and correctly excluded from driving EXTERNAL_CHANGE_DETECTED
    -- even when the overall check was clean, so this is never silent."""
    if not drift.transient_artifacts:
        return
    runstore.bump_metric(repo_root, run_id, "transient_artifacts_ignored_count", delta=len(drift.transient_artifacts))


def _idle_drift_check(repo_root: str, run_id: str, config: dict, meta: dict, phase: str) -> Optional[int]:
    """Compare current state against the last saved baseline, i.e. detect
    anything that changed *while agent-flow was not running at all* (the
    gap between the previous command exiting and this one starting). This
    is the check that would have caught an unrelated Codex/human session
    editing the worktree between two agent-flow invocations."""
    before = runstore.load_latest_baseline_snapshot(repo_root, run_id)
    if before is None:
        return None
    after = _snapshot(repo_root, run_id)
    drift = fingerprint.diff_snapshots(before, after, transient_patterns=_transient_patterns(config))
    _note_transient_artifacts(repo_root, run_id, drift)
    if drift.is_clean:
        return None
    return _handle_external_change(repo_root, run_id, config, meta, phase, drift, moment="idle")


def _active_drift_check(
    repo_root: str, run_id: str, config: dict, meta: dict, phase: str, before: dict
) -> Optional[int]:
    """Compare state immediately before/after a sub-step that should never
    touch anything outside this run's own directory (the planner's AI call,
    or running the test command). Any difference here cannot reasonably be
    attributed to agent-flow itself -- except paths matching a configured
    transient-artifact pattern (e.g. __pycache__/*.pyc regenerated by the
    test command itself, TEST_SIDE_EFFECT), which diff_snapshots already
    excludes from driftedness."""
    after = _snapshot(repo_root, run_id)
    drift = fingerprint.diff_snapshots(before, after, transient_patterns=_transient_patterns(config))
    _note_transient_artifacts(repo_root, run_id, drift)
    if drift.is_clean:
        return None
    return _handle_external_change(repo_root, run_id, config, meta, phase, drift, moment="during")


def _handle_external_change(
    repo_root: str, run_id: str, config: dict, meta: dict, phase: str,
    drift: "fingerprint.DriftResult", moment: str, resume_command: Optional[str] = None,
) -> int:
    run_dir_rel = _run_dir_rel(run_id)
    resume_command = resume_command or phase
    report_filename = runstore.next_indexed_filename(repo_root, run_id, "external_change", ".md")
    when = "agent-flowが何も実行していない待機中" if moment == "idle" else f"{phase}フェーズの実行中"
    report = f"""# EXTERNAL_CHANGE_DETECTED — {run_id}

## 検出タイミング
{phase}フェーズ開始前後の比較（{when}に発生）

## 検出された変更
{chr(10).join(f"- {d}" for d in drift.describe())}

## 対応
自動処理をここで停止しました。以下は行っていません（今後も行いません）。
- git reset / git checkout -- . / git restore . / git clean -fd 等による復元
- 検出した変更の削除・上書き

## 次にすること
1. 上記の変更内容を人間が確認する。
2. 変更を維持してよければ:
   `agent-flow resume {run_id} --accept-baseline`
   を実行し、この状態を新しいbaselineとして承認してから
   `agent-flow {resume_command} --run {run_id}` をやり直してください。
3. 変更が問題（意図しない上書き等）であれば、
   agent-flowの外でその変更自体の扱いを人間が判断してください。
   agent-flowは既存の未コミット差分を破壊しないため、
   このrunのbaseline化を待つ以外の自動処理は行いません。
"""
    runstore.write_run_file(repo_root, run_id, report_filename, report)

    counts = meta.get("tests_after_qa_counts") or meta.get("tests_after_implement_counts")
    review = packet.render_review_packet(
        run_id=run_id, status="EXTERNAL_CHANGE_DETECTED",
        request_title=meta.get("request_title") or meta.get("request", ""),
        implemented=["(一時停止中)"], tests_command=config["commands"]["test"],
        tests_passed=counts["passed"] if counts else None,
        tests_failed=counts["failed"] if counts else None,
        tests_note="" if counts else "unknown",
        qa=[], changed=[], remaining=[f"{report_filename}を確認"],
        design_questions=[], regressions=[],
        recommended_next=[f"agent-flow resume {run_id} --accept-baseline"],
        detected=drift.describe(), phase=phase, action="automation paused",
        question="別プロセスによる変更が存在します。この変更を維持した状態でbaselineを更新して再開するか確認してください。",
    )
    runstore.archive_if_changed(repo_root, run_id, "chatgpt_review_packet.md", review)
    runstore.write_run_file(repo_root, run_id, "chatgpt_review_packet.md", review)

    runstore.bump_metric(repo_root, run_id, "external_change_detected_count")
    runstore.update_metadata(
        repo_root, run_id, external_change_detected=True,
        external_change_phase=phase, external_change_moment=moment,
        external_change_resume_command=resume_command,
    )
    runstore.mark_step(repo_root, run_id, phase, "halted_external_change")

    # v0.6.2: pin the exact state at the moment of the halt, separately
    # from the baseline_NNN.json lineage used by _idle_drift_check/resume
    # --accept-baseline. `reconcile` compares against THIS (not the stale
    # pre-phase baseline) so an AI's own already-reviewed edit made before
    # the halt is never itself mistaken for drift when re-verifying later.
    # Overwritten on every halt -- only the most recent one is meaningful.
    runstore.write_run_file(
        repo_root, run_id, "halt_snapshot.json",
        json.dumps(_snapshot(repo_root, run_id), ensure_ascii=False, indent=2, sort_keys=True),
    )

    _print(f"EXTERNAL_CHANGE_DETECTED（{when}）。自動処理を停止しました: {run_dir_rel}/{report_filename}")
    _print(f"ChatGPT Review Packet: {run_dir_rel}/chatgpt_review_packet.md")
    return EXTERNAL_CHANGE_EXIT_CODE


def _handle_reverted_changes(
    repo_root: str, run_id: str, config: dict, meta: dict, phase: str, reverted: set,
) -> int:
    """A path that was dirty before this phase's AI call is no longer dirty
    afterward -- either the AI (or something else) ran a destructive git
    operation, or it legitimately rewrote a file back to match HEAD. Either
    way this is exactly the "existing changes may have been lost" stop
    condition: halt and let a human look, never guess and continue."""
    run_dir_rel = _run_dir_rel(run_id)
    report_filename = runstore.next_indexed_filename(repo_root, run_id, "reverted_changes", ".md")
    report = f"""# REVERTED_CHANGES_DETECTED — {run_id}

## 検出タイミング
{phase}フェーズの実行後

## 消失したパス
実装開始前から未コミットの変更として存在していたが、{phase}実行後に
`git status`から消えた（＝HEADの内容と一致する状態に戻った）パス:

{chr(10).join(f"- {p}" for p in sorted(reverted))}

## 対応
自動処理をここで停止しました。以下は行っていません（今後も行いません）。
- git reset / git checkout -- . / git restore . / git clean -fd 等による復元

## 次にすること
1. 上記パスの現在の内容を人間が直接確認する（意図した変更か、データ消失か）。
2. 問題なければ `agent-flow resume {run_id} --accept-baseline` を実行してから
   `agent-flow {phase} --run {run_id}` をやり直してください。
3. データ消失であれば、agent-flowの外（git reflog等）で復旧を検討してください。
"""
    runstore.write_run_file(repo_root, run_id, report_filename, report)

    counts = meta.get("tests_after_qa_counts") or meta.get("tests_after_implement_counts")
    review = packet.render_review_packet(
        run_id=run_id, status="REVERTED_CHANGES_DETECTED",
        request_title=meta.get("request_title") or meta.get("request", ""),
        implemented=["(一時停止中)"], tests_command=config["commands"]["test"],
        tests_passed=counts["passed"] if counts else None,
        tests_failed=counts["failed"] if counts else None,
        tests_note="" if counts else "unknown",
        qa=[], changed=[], remaining=[f"{report_filename}を確認"],
        design_questions=[], regressions=[f"{p} が消失した可能性" for p in sorted(reverted)],
        recommended_next=[f"agent-flow resume {run_id} --accept-baseline"],
        detected=[f"{p} reverted to HEAD (was dirty before this phase)" for p in sorted(reverted)],
        phase=phase, action="automation paused",
        question="実装開始前から存在した未コミット変更が消えています。データ消失の可能性があるため、"
                  "現在の内容を確認し、問題なければbaselineを更新して再開してください。",
    )
    runstore.archive_if_changed(repo_root, run_id, "chatgpt_review_packet.md", review)
    runstore.write_run_file(repo_root, run_id, "chatgpt_review_packet.md", review)

    runstore.bump_metric(repo_root, run_id, "external_change_detected_count")
    runstore.update_metadata(
        repo_root, run_id, external_change_detected=True,
        external_change_phase=phase, external_change_moment="reverted",
        external_change_resume_command=phase,
    )
    _print(f"REVERTED_CHANGES_DETECTED。自動処理を停止しました: {run_dir_rel}/{report_filename}")
    _print(f"ChatGPT Review Packet: {run_dir_rel}/chatgpt_review_packet.md")
    return EXTERNAL_CHANGE_EXIT_CODE


def _code_state_hash(repo_root: str) -> str:
    """Cheap fingerprint of the current working-tree code state (tracked
    diff content + full status, so both edits to tracked files and new/
    removed untracked files change it). Used only to tell whether two
    consecutive test attempts ran against the *same* code or *different*
    code -- this is what separates a genuine transient/flaky result from a
    result that changed because the code changed. Not a security check
    (that is fingerprint.py's job); a cheap non-cryptographic-strength use
    of sha256 is fine here."""
    blob = gitutil.diff_full(repo_root) + "\x00" + gitutil.status_short(repo_root)
    return hashlib.sha256(blob.encode("utf-8", errors="replace")).hexdigest()


def _record_test_attempt(repo_root: str, run_id: str, counts: Optional[dict]) -> None:
    """Test-retry/flakiness bookkeeping (v0.6.1). Each of
    implement/qa/escalation runs the configured test command once per call
    (this is not itself a retry loop); across however many such calls a
    single run makes:

    - initial_failure_observed: true iff the *very first* recorded attempt
      in this run was FAILED. Never cleared by anything that happens later.
    - failure_resolved_by_change: true iff a FAILED attempt was followed by
      an OK attempt *and* the code state differed between the two (the
      normal, expected case -- implement/qa/escalation actually fixed
      something). This is NOT flakiness.
    - transient_failure_observed: true iff a FAILED attempt was followed by
      an OK attempt with *no* code change in between -- i.e. literally the
      same code produced different results on different runs. v0.6 set
      this whenever FAILED was ever followed by OK regardless of whether
      code changed, which wrongly labeled "Opus/Sonnet fixed the bug" as
      flakiness; v0.6.1 requires the code-state hash to match."""
    result = "unknown" if not counts else ("FAILED" if counts.get("failed_bool") else "OK")
    code_hash = _code_state_hash(repo_root)
    meta = runstore.load_metadata(repo_root, run_id)
    metrics = meta.get("metrics", {}) or {}
    attempts = int(metrics.get("test_attempts", 0)) + 1

    first_result = metrics.get("first_test_result", result)
    initial_failure_observed = bool(metrics.get("initial_failure_observed", False)) or (
        attempts == 1 and result == "FAILED"
    )

    last_result = metrics.get("final_test_result")
    last_code_hash = metrics.get("last_test_code_state_hash")
    failure_resolved_by_change = bool(metrics.get("failure_resolved_by_change", False))
    transient_failure_observed = bool(metrics.get("transient_failure_observed", False))
    if last_result == "FAILED" and result == "OK" and last_code_hash is not None:
        if last_code_hash == code_hash:
            transient_failure_observed = True
        else:
            failure_resolved_by_change = True

    runstore.set_metric(repo_root, run_id, "test_attempts", attempts)
    runstore.set_metric(repo_root, run_id, "first_test_result", first_result)
    runstore.set_metric(repo_root, run_id, "final_test_result", result)
    runstore.set_metric(repo_root, run_id, "initial_failure_observed", initial_failure_observed)
    runstore.set_metric(repo_root, run_id, "failure_resolved_by_change", failure_resolved_by_change)
    runstore.set_metric(repo_root, run_id, "transient_failure_observed", transient_failure_observed)
    runstore.set_metric(repo_root, run_id, "last_test_code_state_hash", code_hash)


def _maybe_preprocess_failed_test_log(
    repo_root: str, run_id: str, config: dict, counts: Optional[dict], log_filename: str = "tests.log",
) -> None:
    """Optional (v0.8.5 Task A) bridge from the real QA/test-failure path
    into the Local Preprocessor. Opt-in via
    local_preprocessor.auto_run_on_qa_failure (default False) -- with it
    left at the default, this function is a no-op and every existing
    implement/qa/escalate/reconcile call site behaves exactly as before
    (no new file, no new metric, nothing). This is deliberately called
    from the same 4 sites _record_test_attempt already is, right after
    tests.log is finalized for that attempt.

    When enabled and the attempt actually failed, runs the deterministic
    (+ optional local/remote enhancement, same as `preprocess-log`)
    pipeline against that same tests.log and saves
    preprocessed_log.json into this run's directory -- an artifact only.
    This does NOT inject anything into any AI prompt (that would be a
    larger workflow change, out of scope here; see docs/AGENT_FLOW.md).

    Never allowed to affect the calling phase's own success/failure: any
    exception here is caught, recorded in metadata for visibility, and
    swallowed. A bug in this optional preprocessing step must never hide
    or replace the real test-failure information that already lives in
    tests.log and *_counts -- that information was already fully written
    before this function is ever called."""
    if not (config.get("local_preprocessor", {}) or {}).get("auto_run_on_qa_failure", False):
        return
    if not counts or not counts.get("failed_bool"):
        return
    try:
        text = runstore.read_run_file(repo_root, run_id, log_filename)
        if text is None:
            return
        result = local_preprocessor.preprocess_log(text, source_label=log_filename, config=config, repo_root=repo_root)
        runstore.write_run_file(
            repo_root, run_id, "preprocessed_log.json",
            json.dumps(result.to_dict(), ensure_ascii=False, indent=2, sort_keys=True),
        )
    except Exception as exc:  # noqa: BLE001 -- deliberately broad, see docstring
        runstore.update_metadata(repo_root, run_id, preprocess_log_auto_run_error=str(exc)[:500])


def _run_tests_with_drift_guard(
    repo_root: str, run_id: str, config: dict, log_path: str
) -> tuple[str, str, Optional[dict], "fingerprint.DriftResult"]:
    before = _snapshot(repo_root, run_id)
    summary, combined, counts = _run_tests(repo_root, log_path, config)
    after = _snapshot(repo_root, run_id)
    drift = fingerprint.diff_snapshots(before, after, transient_patterns=_transient_patterns(config))
    _note_transient_artifacts(repo_root, run_id, drift)
    return summary, combined, counts, drift


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------

def _print_resource_state(repo_root: str, config: dict) -> None:
    """v1 Reset-Aware Resource Rebalance: minimal shared visibility block
    for `status`/`doctor` (see resource_rebalance.py) -- no Dashboard
    changes. Session-level time control plus each provider's configured
    capacity_hint/reset_at and the reset pressure derived from them."""
    session_raw = runstore.load_session_time_control(repo_root)
    if session_raw:
        session_rt = run_time.RunTimeState.from_dict(session_raw)
        remaining = session_rt.remaining_active_budget_seconds_after_reserve()
        remaining_note = f" / 残りactive budget: 約{round(remaining / 60)}分" if remaining is not None else ""
        deadline_note = f" / hard_deadline_at: {session_rt.hard_deadline_at}" if session_rt.hard_deadline_at else ""
        _print(f"session state : {human_labels.label_run_state(session_rt.state)}{remaining_note}{deadline_note}")
    else:
        _print("session state : (未開始、unbounded)")

    for provider in (routing.PROVIDER_CLAUDE, routing.PROVIDER_CODEX):
        pressure = resource_rebalance.reset_pressure(config, provider)
        reset_note = pressure.reset_at or "(未設定)"
        schedule = config_mod.reset_schedule_config(config, provider)
        if schedule:
            # Schedule-managed: no 12h staleness nag (see
            # reset_schedule.effective_resource_state) -- the schedule
            # itself accounts for freshness relative to the last reset.
            extra = f" source={human_labels.label_resource_source(pressure.source)} [schedule]"
        else:
            stale = config_mod.is_resource_state_stale(config, provider)
            extra = " [STALE]" if stale is True else ""
        _print(f"  {provider:<6}: capacity_hint={pressure.capacity_hint} reset_at={reset_note} "
               f"reset_pressure={human_labels.label_pressure(pressure.pressure)}{extra}")


def cmd_status(args: argparse.Namespace) -> int:
    repo_root = find_repo_root()
    config = _load_config(repo_root)
    branch = gitutil.branch(repo_root)
    head = gitutil.head(repo_root)
    status_short = gitutil.status_short(repo_root)
    lock_status = lock.status(repo_root)
    current = runstore.get_current(repo_root)

    _print(f"repo root : {repo_root}")
    _print(f"branch    : {branch}")
    _print(f"HEAD      : {head}")
    _print(f"git status:\n{status_short or '  (クリーン)'}")
    _print(f"lock      : {lock_status}")
    _print(f"claude CLI: {'あり' if claude_adapter.is_available() else 'なし'}")
    codex_health = provider_health.health_map().get("codex")
    _print(f"codex CLI : {'あり' if codex_adapter.is_available() else 'なし'}"
           f"{f' / health={human_labels.label_provider_health(codex_health.status)}' if codex_health else ''}")
    _print(f"clipboard : read={clipboard.available_read_backend() or 'なし'} write={clipboard.available_write_backend() or 'なし'}")
    _print_resource_state(repo_root, config)
    if current:
        try:
            meta = runstore.load_metadata(repo_root, current)
            steps = meta.get("steps", {})
            phase = list(steps.keys())[-1] if steps else "(未着手)"
            title = meta.get("request_title") or meta.get("request")
            human_required = meta.get("executor") == "HUMAN_REQUIRED" or bool(meta.get("halted_human_required"))
            test_status = meta.get("tests_after_qa") or meta.get("tests_after_implement") or "(未実施)"
            _print(f"active run    : {current}")
            _print(f"  request title : {title}")
            _print(f"  current phase : {phase} ({steps.get(phase, {}).get('status') if steps else '-'})")
            _print(f"  executor      : {meta.get('executor')}")
            _print(f"  baseline HEAD : {meta.get('start_head')}")
            _print(f"  current HEAD  : {head}")
            _print(f"  test status   : {test_status}")
            _print(f"  HUMAN_REQUIRED: {'はい' if human_required else 'いいえ'}")
            _print(f"  EXTERNAL_CHANGE_DETECTED: {'はい (' + str(meta.get('external_change_phase')) + ')' if meta.get('external_change_detected') else 'いいえ'}")
            if meta.get("time_control"):
                rt = run_time.RunTimeState.from_dict(meta["time_control"])
                remaining = rt.remaining_active_budget_seconds_after_reserve()
                remaining_note = f" / 残りactive budget: 約{round(remaining / 60)}分" if remaining is not None else ""
                deadline_note = f" / hard_deadline_at: {rt.hard_deadline_at}" if rt.hard_deadline_at else ""
                _print(f"  run_state     : {human_labels.label_run_state(rt.state)}{remaining_note}{deadline_note}")
                if rt.state == run_time.PAUSED:
                    _print(f"    pause理由   : {rt.pause_reason}")
                    _print(f"    paused_at   : {rt.paused_at}")
                    _print(f"    provider状態: {rt.pause_provider_state}")
            if "rebalance_applied" in meta:
                normal_provider = meta.get("normal_provider")
                selected_provider = meta.get("selected_provider")
                if meta.get("rebalance_applied"):
                    _print(f"  resource rebalance: 適用 ({normal_provider} → {selected_provider}) -- {meta.get('rebalance_reason')}")
                else:
                    _print(f"  resource rebalance: 未適用 (通常routing通り: {normal_provider}) -- {meta.get('rebalance_reason')}")
            _print(f"  baseline履歴    : {meta.get('current_baseline_index', 0)}件 ({', '.join(runstore.list_baseline_snapshots(repo_root, current)) or 'なし'})")
            review = runstore.read_run_file(repo_root, current, "chatgpt_review_packet.md")
            _print(f"  review packet : {'あり (' + _run_dir_rel(current) + '/chatgpt_review_packet.md)' if review else 'なし'}")
        except FileNotFoundError:
            _print(f"active run: {current} (メタデータ読み込み失敗)")
    else:
        _print("active run: (なし)")
    return 0


# ---------------------------------------------------------------------------
# new
# ---------------------------------------------------------------------------

def cmd_new(args: argparse.Namespace) -> int:
    repo_root = find_repo_root()
    config = _load_config(repo_root)

    gate = _check_session_gate(repo_root, config)
    if gate is not None:
        return gate

    raw_text = _read_text_source(
        inline=getattr(args, "request", None), file_path=args.file,
        use_clipboard=args.clipboard, label="Request Packet",
    )
    if not raw_text.strip():
        raise SystemExit("要求が空です。stdin/--file/--clipboard/引数のいずれかで内容を渡してください。")

    req_packet = packet.parse_request_packet(raw_text)
    slug_source = req_packet.title or req_packet.goal or raw_text
    short_request = req_packet.title or (req_packet.goal[:80] if req_packet.goal else raw_text.strip()[:80])

    run_id = runstore.create_run(repo_root, slug_source)

    branch = gitutil.branch(repo_root)
    head = gitutil.head(repo_root)
    status_short = gitutil.status_short(repo_root)
    diff_stat = gitutil.diff_stat(repo_root)

    runstore.write_run_file(repo_root, run_id, "request_original.md", raw_text)
    normalized = packet.render_normalized_md(req_packet, run_id=run_id)
    runstore.write_run_file(repo_root, run_id, "request_normalized.md", normalized)

    # Static triage: no AI call, purely the packet structure plus cheap local
    # facts. Recorded on every run so risk is observable even when the fast
    # path is disabled.
    pf = preflight.evaluate(req_packet, repo_root=repo_root, config=config)
    runstore.write_run_file(
        repo_root, run_id, "preflight.json",
        json.dumps(pf.to_dict(), ensure_ascii=False, indent=2, sort_keys=True) + "\n",
    )
    runstore.write_run_file(repo_root, run_id, "preflight.md", pf.render_md(run_id=run_id))

    runstore.write_run_file(
        repo_root, run_id, "baseline.md",
        templates.render_baseline_md(
            run_id=run_id, branch=branch, head=head,
            status_short=status_short, diff_stat=diff_stat,
        ),
    )
    runstore.update_metadata(
        repo_root, run_id,
        request=short_request,
        request_normalized_text=normalized,
        request_title=req_packet.title,
        request_priority=req_packet.priority,
        request_design_status=req_packet.design_status,
        request_is_structured=req_packet.is_structured,
        preflight_risk=pf.risk,
        preflight_signals=[s.rule_id for s in pf.signals],
        preflight_fast_path_eligible=pf.fast_path_eligible,
        start_branch=branch, start_head=head,
        baseline_status_short=status_short, baseline_diff_stat=diff_stat,
        metrics={
            "start_time": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "ai_invocation_count": 0,
            "test_invocation_count": 0,
            "human_required_count": 0,
            "human_approval_count": 0,
            "context_files": [],
            "token_usage": "unknown",
            "preflight_risk": pf.risk,
        },
    )
    # v0.5: lock the model policy at run creation, before anything else can
    # change .agent-flow.json. If cmd_new is ever bypassed (e.g. tests that
    # call runstore.create_run() directly), the same _lock_model_policy()
    # call inside cmd_plan/cmd_implement/cmd_qa/cmd_resume locks it instead,
    # on that run's first AI call -- the backward-compatible fallback path.
    _lock_model_policy(repo_root, run_id, config, getattr(args, "model", None))

    initial_snapshot = _snapshot(repo_root, run_id)
    runstore.save_baseline_snapshot(repo_root, run_id, initial_snapshot)
    runstore.mark_step(repo_root, run_id, "new", "completed")

    _print(f"run作成: {run_id}")
    _print(f"  {runstore.run_dir(repo_root, run_id)}")
    if req_packet.is_structured:
        _print(f"  Request Packetを認識しました（title: {req_packet.title or '(なし)'}）")
    else:
        _print("  Request Packet形式ではないため、全文をgoalとして扱いました。")
    return 0


# ---------------------------------------------------------------------------
# plan
# ---------------------------------------------------------------------------

def cmd_plan(args: argparse.Namespace) -> int:
    repo_root = find_repo_root()
    run_id = runstore.resolve_run(repo_root, args.run)
    meta = runstore.load_metadata(repo_root, run_id)
    config = _load_config(repo_root)
    request_text = meta.get("request_normalized_text") or meta["request"]
    run_dir_rel = _run_dir_rel(run_id)

    halt = _idle_drift_check(repo_root, run_id, config, meta, "plan")
    if halt is not None:
        return halt

    policy = _lock_model_policy(repo_root, run_id, config, args.model)
    args.model = policy["default"]

    prompt = templates.render_planner_prompt(
        run_id=run_id, request_text=request_text, repo_root=repo_root, run_dir_rel=run_dir_rel,
    )
    runstore.write_run_file(repo_root, run_id, "claude_plan_prompt.md", prompt)

    if args.dry_run:
        dry_plan_text = (
            "# Claude Plan (dry-run)\n\n--dry-run のためAIは実行していません。\n"
            "## 推奨executor\nHUMAN_REQUIRED\n"
            "(dry-runのため実際には未判定。人間が明示的に選び直すまで安全側に倒しています)\n"
        )
        runstore.write_run_file(repo_root, run_id, "claude_plan.md", dry_plan_text)
        decision = classify.parse_executor(dry_plan_text)
        runstore.update_metadata(
            repo_root, run_id, executor=decision.executor,
            executor_matched_via="dry_run_placeholder",
        )
        runstore.mark_step(repo_root, run_id, "plan", "dry_run", executor=decision.executor)
        _print("dry-run: plannerは実行していません（claude_plan_prompt.mdのみ生成）")
        _print(f"dry-run executor placeholder: {decision.executor}（実行するには --dry-run なしでplanをやり直してください）")
        return 0

    profile = _resolve_profile(args, config)
    log_path = runstore.run_path(repo_root, run_id, "claude_plan_invoke.log")
    before_call = _snapshot(repo_root, run_id)
    try:
        invocation = claude_adapter.invoke(
            role="planner", prompt=prompt, repo_root=repo_root, log_path=log_path,
            profile=profile, config=config, model=args.model,
        )
    except claude_adapter.ClaudeUnavailableError as exc:
        runstore.mark_step(repo_root, run_id, "plan", "failed", error=str(exc))
        _print(f"claude CLIが利用できません: {exc}")
        _print(f"手動でこのプロンプトをClaude Codeへ渡してください: {run_dir_rel}/claude_plan_prompt.md")
        return 1
    runstore.bump_metric(repo_root, run_id, "ai_invocation_count")
    _record_token_usage(repo_root, run_id, "planner", invocation, requested_model=args.model, policy_model=policy["default"])

    # planner has Read/Grep/Glob/Write only, scoped to writing its own plan
    # file -- it should never touch anything outside the run directory.
    halt = _active_drift_check(repo_root, run_id, config, meta, "plan", before_call)
    if halt is not None:
        return halt

    if not invocation.result.ok:
        runstore.mark_step(repo_root, run_id, "plan", "failed", exit_code=invocation.result.exit_code)
        classification = _record_invocation_failure(repo_root, run_id, "plan", invocation)
        # has_fallback_target=False: there is no Codex planner in this
        # codebase -- a capacity failure here can only PAUSE (preserving
        # the run so `agent-flow continue` can retry planning later),
        # never claim a provider switch that does not actually exist.
        decision = _route_provider_failure(
            repo_root, run_id, config, meta, classification,
            provider="claude", risk=meta.get("preflight_risk") or preflight.RISK_MEDIUM,
            has_fallback_target=False,
        )
        if decision.action != provider_fallback.STOP:
            return _apply_provider_failure_decision(
                repo_root, run_id, config, meta, decision, provider="claude",
                category=classification.get("category"), phase="plan",
            )
        _print(f"planner呼び出しが失敗しました（exit={invocation.result.exit_code}）。ログ: {log_path}")
        return 1

    plan_text = runstore.read_run_file(repo_root, run_id, "claude_plan.md")
    if not plan_text:
        runstore.mark_step(repo_root, run_id, "plan", "failed", error="claude_plan.md not written")
        _print(f"claude_plan.mdが作成されませんでした。ログを確認してください: {log_path}")
        return 1

    decision = classify.parse_executor(plan_text)
    runstore.update_metadata(repo_root, run_id, executor=decision.executor, executor_matched_via=decision.matched_via)
    runstore.mark_step(repo_root, run_id, "plan", "completed", executor=decision.executor)

    _print(f"plan完了。推奨executor: {decision.executor} (判定方法: {decision.matched_via})")

    if decision.executor == "HUMAN_REQUIRED":
        halt = _handle_human_required(repo_root, run_id, config, meta, plan_text)
        if halt is not None:
            return halt
    runstore.save_baseline_snapshot(repo_root, run_id, _snapshot(repo_root, run_id))
    return 0


def _handle_human_required(repo_root: str, run_id: str, config: dict, meta: dict, plan_text: str) -> Optional[int]:
    run_dir_rel = _run_dir_rel(run_id)
    sections = templates.extract_markdown_sections(plan_text)
    questions_block = sections.get("仕様上の不明点", "(記載なし)")
    needs_human = (
        f"# Human確認が必要 — {run_id}\n\n"
        f"plannerが HUMAN_REQUIRED と判定したため、自動実装を停止しています。\n\n"
        f"## 仕様上の不明点\n{questions_block}\n\n"
        f"## 要求の解釈\n{sections.get('要求の解釈', '(記載なし)')}\n"
    )
    runstore.write_run_file(repo_root, run_id, "needs_human.md", needs_human)
    runstore.bump_metric(repo_root, run_id, "human_required_count")
    runstore.update_metadata(repo_root, run_id, halted_human_required=True)
    _print(f"人間の確認が必要です: {run_dir_rel}/needs_human.md")

    baseline_tests_log = runstore.run_path(repo_root, run_id, "tests.log")
    with open(baseline_tests_log, "w", encoding="utf-8") as f:
        f.write(f"=== {config['commands']['test']} (plan/HUMAN_REQUIRED時点のbaseline確認) ===\n")
    summary, combined, counts, drift = _run_tests_with_drift_guard(repo_root, run_id, config, baseline_tests_log + ".tmp")
    with open(baseline_tests_log, "a", encoding="utf-8") as f:
        f.write(combined + f"\n\nsummary: {summary}\n")
    os.remove(baseline_tests_log + ".tmp")
    runstore.bump_metric(repo_root, run_id, "test_invocation_count")
    if not drift.is_clean:
        return _handle_external_change(repo_root, run_id, config, meta, "test", drift, moment="during", resume_command="plan")

    review = packet.render_review_packet(
        run_id=run_id, status="HUMAN_REQUIRED",
        request_title=meta.get("request_title") or meta.get("request", ""),
        implemented=["not started"],
        tests_command=config["commands"]["test"],
        tests_passed=counts["passed"] if counts else None,
        tests_failed=counts["failed"] if counts else None,
        tests_note="baseline" if counts else summary,
        qa=[], changed=[],
        remaining=["仕様確認待ちのため未着手"],
        design_questions=_bullets_from_block(questions_block),
        regressions=[], recommended_next=[f"design_questionsに回答の上 `agent-flow resume {run_id}` を実行"],
    )
    runstore.archive_if_changed(repo_root, run_id, "chatgpt_review_packet.md", review)
    runstore.write_run_file(repo_root, run_id, "chatgpt_review_packet.md", review)
    _print(f"ChatGPTへ渡すReview Packetを生成しました: {run_dir_rel}/chatgpt_review_packet.md")


def _bullets_from_block(block: str) -> list[str]:
    items = [line.strip("- ").strip() for line in block.splitlines() if line.strip()]
    return items or ["(記載なし)"]


# ---------------------------------------------------------------------------
# implement
# ---------------------------------------------------------------------------

def _resolve_executor(meta: dict, args: argparse.Namespace) -> tuple[str, Optional[str]]:
    executor = meta.get("executor")
    if executor is None:
        raise SystemExit("先に `agent-flow plan` を実行してください。")
    if executor == "HUMAN_REQUIRED":
        return executor, None
    if (args.no_codex or args.claude_only) and executor == "CODEX":
        return "CLAUDE", "CODEX->CLAUDE (--no-codex/--claude-only)"
    return executor, None


def cmd_implement(args: argparse.Namespace) -> int:
    repo_root = find_repo_root()
    run_id = runstore.resolve_run(repo_root, args.run)
    meta = runstore.load_metadata(repo_root, run_id)
    run_dir_rel = _run_dir_rel(run_id)

    executor, override_note = _resolve_executor(meta, args)
    if executor == "HUMAN_REQUIRED":
        _print(f"HUMAN_REQUIRED のため自動実装を停止しています: {run_dir_rel}/needs_human.md")
        return 2
    if override_note:
        runstore.update_metadata(repo_root, run_id, executor_override=override_note)
        _print(f"executorを上書き: {override_note}")

    config = _load_config(repo_root)
    policy = _lock_model_policy(repo_root, run_id, config, args.model)
    args.model = policy["default"]
    profile = _resolve_profile(args, config)
    request_text = meta.get("request_normalized_text") or meta["request"]
    test_cmd_str = config["commands"]["test"]
    fast_mode = meta.get("mode") == "fast"

    fast_context = None
    if fast_mode:
        # No planner ran, so there is no plan file to read; the constraints
        # come from the Request Packet instead. v0.11: also run the
        # existing deterministic Context Reducer here and embed its top
        # candidates' real content into the Codex prompt (see
        # _gather_fast_mode_context) -- this is the context-first
        # improvement; nothing changes for the baseline (planner-driven)
        # path below, which already gets real plan_sections content.
        plan_sections = {}
        fast_context = _gather_fast_mode_context(repo_root, run_id, config)
        runstore.write_run_file(repo_root, run_id, "context_packet.md", fast_context["context_packet_text"])
        runstore.append_metric_list(
            repo_root, run_id, "context_files", "request_normalized.md", "preflight.md", "context_packet.md",
        )
    else:
        plan_filename = runstore.latest_plan_filename(repo_root, run_id)
        plan_text = runstore.read_run_file(repo_root, run_id, plan_filename) or ""
        plan_sections = templates.extract_markdown_sections(plan_text)
        runstore.append_metric_list(repo_root, run_id, "context_files", plan_filename, "request_normalized.md")

    halt = _idle_drift_check(repo_root, run_id, config, meta, "implement")
    if halt is not None:
        return halt

    try:
        lock_info = lock.acquire(repo_root, run_id, "implement")
    except lock.LockHeldError as exc:
        _print(f"ロック取得に失敗しました: {exc}")
        return 3

    try:
        before_paths = gitutil.status_paths(repo_root)
        codex_used = False

        if executor == "CODEX":
            codex_prompt = templates.render_codex_prompt(
                run_id=run_id, request_text=request_text, plan_sections=plan_sections,
                repo_root=repo_root, run_dir_rel=run_dir_rel, test_command=test_cmd_str,
                supplied_files=(fast_context["supplied_files"] if fast_context else None),
                config=config,
            )
            runstore.write_run_file(repo_root, run_id, "codex_prompt.md", codex_prompt)
            prompt_path = f"{run_dir_rel}/codex_prompt.md"
            # v0.11 metrics: exact, measured byte counts for this call's
            # prompt/context sizing -- request_packet_bytes/prompt_bytes
            # are always known; context_packet_bytes/supplied_* are 0 (a
            # real fact: none was built) when this is the baseline
            # (planner-driven) path, not unknown.
            codex_context_stats = {
                "prompt_bytes": len(codex_prompt.encode("utf-8")),
                "request_packet_bytes": len(request_text.encode("utf-8")),
                "context_packet_bytes": (fast_context["stats"]["context_packet_bytes"] if fast_context else 0),
                "supplied_file_count": (fast_context["stats"]["supplied_file_count"] if fast_context else 0),
                "supplied_source_bytes": (fast_context["stats"]["supplied_source_bytes"] if fast_context else 0),
            }

            if args.dry_run:
                post = f"# Post-implement (dry-run)\n\n実行者: CODEX (dry-run, 未実行)\n"
                runstore.write_run_file(repo_root, run_id, "post_codex.md", post)
            elif not codex_adapter.is_available():
                post = (
                    f"# Post-implement\n\n実行者: CODEX\n\n"
                    f"`codex` CLIがこの環境で見つからないため自動実行していません。\n"
                    f"このファイルをCodexへ渡してください: `{prompt_path}`\n"
                )
                runstore.write_run_file(repo_root, run_id, "post_codex.md", post)
            elif _codex_health_block(repo_root, run_id, prompt_path):
                # v1.3 Provider Health preflight: the CLI exists but is
                # demonstrably broken locally, so the call would fail
                # anyway (the original incident burned a whole task on an
                # HTTP 400 from a pinned model). Stop explicitly instead:
                # never silently fall back to Claude (that would break the
                # LOW-risk "Claude calls = 0" invariant this project's
                # routing exists to hold), and never auto-repair the
                # provider's config -- _codex_health_block has already
                # recorded the reason and the suggested human actions.
                pass
            else:
                log_path = runstore.run_path(repo_root, run_id, "codex_output.log")
                last_msg_path = runstore.run_path(repo_root, run_id, "codex_last_message.md")
                # v0.11 fix (found via a real end-to-end Codex-first run):
                # args.model at this point is the *Claude* model policy's
                # locked default (e.g. "sonnet"), overwritten a few lines
                # above regardless of executor -- codex-cli rejects that
                # alias outright ("The 'sonnet' model is not supported...",
                # HTTP 400) since it is not a Codex model name. Codex has no
                # equivalent policy of its own yet, so the correct thing
                # is to let codex-cli use its own configured/default model
                # rather than forward a Claude-flavored value it cannot use.
                # Codex-only Pilot (v0.1): a project-local pilot.codex_model/
                # codex_reasoning_effort override, applied only when Pilot
                # actually set one -- None/None here reproduces the exact
                # pre-Pilot behavior described above (let codex-cli decide).
                pilot_codex = pilot.codex_profile(config)
                invocation = codex_adapter.invoke(
                    prompt=codex_prompt, repo_root=repo_root, log_path=log_path,
                    last_message_path=last_msg_path, model=pilot_codex["model"],
                    reasoning_effort=pilot_codex["reasoning_effort"],
                )
                codex_used = True
                runstore.bump_metric(repo_root, run_id, "ai_invocation_count")
                # v0.11: post-hoc activity analysis of the log this same
                # call just wrote -- what Codex actually did (searches,
                # reads, repeats), not just what it cost. Best-effort
                # (see codex_activity.py); never raises on a malformed log.
                try:
                    with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                        codex_call_activity = codex_activity.analyze_codex_log(f.read())
                except OSError:
                    codex_call_activity = None
                _record_codex_token_usage(
                    repo_root, run_id, invocation, requested_model=None,
                    context_stats=codex_context_stats, activity=codex_call_activity,
                )
                if not invocation.result.ok:
                    runstore.mark_step(repo_root, run_id, "implement", "failed", exit_code=invocation.result.exit_code)
                    classification = _record_invocation_failure(repo_root, run_id, "implement_codex", invocation, provider="codex")
                    decision = _route_provider_failure(
                        repo_root, run_id, config, meta, classification,
                        provider="codex", risk=meta.get("preflight_risk") or preflight.RISK_MEDIUM,
                    )
                    if decision.action != provider_fallback.STOP:
                        return _apply_provider_failure_decision(
                            repo_root, run_id, config, meta, decision, provider="codex",
                            category=classification.get("category"), phase="implement",
                        )
                    _print(f"Codex呼び出しが失敗しました（exit={invocation.result.exit_code}）。ログ: {log_path}")
                    return 1
                post = (
                    f"# Post-implement\n\n実行者: CODEX\n\n"
                    f"exit_code: {invocation.result.exit_code}\n\n"
                    f"## 最終メッセージ\n{invocation.last_message or '(なし)'}\n"
                )
                runstore.write_run_file(repo_root, run_id, "post_codex.md", post)
        else:  # CLAUDE
            if fast_mode:
                req = packet.parse_request_packet(
                    runstore.read_run_file(repo_root, run_id, "request_original.md") or ""
                )
                claude_prompt = templates.render_claude_fast_implement_prompt(
                    run_id=run_id, request_text=request_text,
                    packet_fields={"requirements": req.requirements, "do_not_change": req.do_not_change},
                    repo_root=repo_root, run_dir_rel=run_dir_rel, test_command=test_cmd_str,
                )
            else:
                claude_prompt = templates.render_claude_implement_prompt(
                    run_id=run_id, request_text=request_text, plan_sections=plan_sections,
                    repo_root=repo_root, run_dir_rel=run_dir_rel, test_command=test_cmd_str,
                )
            runstore.write_run_file(repo_root, run_id, "claude_implement_prompt.md", claude_prompt)

            if args.dry_run:
                post = "# Post-implement (dry-run)\n\n実行者: CLAUDE (dry-run, 未実行)\n"
                runstore.write_run_file(repo_root, run_id, "post_codex.md", post)
            else:
                log_path = runstore.run_path(repo_root, run_id, "claude_implement_invoke.log")
                try:
                    invocation = claude_adapter.invoke(
                        role="implement", prompt=claude_prompt, repo_root=repo_root,
                        log_path=log_path, profile=profile, config=config, model=args.model,
                    )
                    runstore.bump_metric(repo_root, run_id, "ai_invocation_count")
                    _record_token_usage(repo_root, run_id, "implement", invocation, requested_model=args.model, policy_model=policy["default"])
                    if not invocation.result.ok:
                        runstore.mark_step(repo_root, run_id, "implement", "failed", exit_code=invocation.result.exit_code)
                        classification = _record_invocation_failure(repo_root, run_id, "implement_claude", invocation)
                        decision = _route_provider_failure(
                            repo_root, run_id, config, meta, classification,
                            provider="claude", risk=meta.get("preflight_risk") or preflight.RISK_MEDIUM,
                        )
                        if decision.action != provider_fallback.STOP:
                            return _apply_provider_failure_decision(
                                repo_root, run_id, config, meta, decision, provider="claude",
                                category=classification.get("category"), phase="implement",
                            )
                        _print(f"Claude呼び出しが失敗しました（exit={invocation.result.exit_code}）。ログ: {log_path}")
                        return 1
                    exit_note = f"exit_code: {invocation.result.exit_code}"
                except claude_adapter.ClaudeUnavailableError as exc:
                    exit_note = f"claude CLIが利用できません: {exc}"
                existing_post = runstore.read_run_file(repo_root, run_id, "post_codex.md")
                if not existing_post:
                    runstore.write_run_file(
                        repo_root, run_id, "post_codex.md",
                        f"# Post-implement\n\n実行者: CLAUDE\n\n{exit_note}\n",
                    )

        after_paths = gitutil.status_paths(repo_root)
        reverted = gitutil.detect_reverted_paths(before_paths, after_paths)

        if reverted:
            runstore.update_metadata(repo_root, run_id, codex_used=codex_used, reverted_baseline_paths=sorted(reverted))
            runstore.mark_step(repo_root, run_id, "implement", "halted_reverted_changes", executor=executor)
            return _handle_reverted_changes(repo_root, run_id, config, meta, "implement", reverted)

        status_short = gitutil.status_short(repo_root)
        diff_stat = gitutil.diff_stat(repo_root)
        diff_full = gitutil.diff_full(repo_root)
        diff_note = diff_full
        if len(diff_full) > DIFF_INLINE_LIMIT:
            runstore.write_run_file(repo_root, run_id, "full_diff.patch", diff_full)
            diff_note = f"(差分が大きいため {run_dir_rel}/full_diff.patch へ保存)"

        collected = [
            "\n## 収集した差分情報（オーケストレーターによる自動収集）",
            f"### git status --short\n```\n{status_short or '(クリーン)'}\n```",
            f"### git diff --stat\n```\n{diff_stat or '(差分なし)'}\n```",
            "### 実装開始前から存在した変更の消失チェック\n問題なし（消失したパスはありません）",
        ]
        if len(diff_full) <= DIFF_INLINE_LIMIT:
            collected.append(f"### git diff\n```diff\n{diff_note}\n```")
        else:
            collected.append(f"### git diff\n{diff_note}")

        with open(runstore.run_path(repo_root, run_id, "post_codex.md"), "a", encoding="utf-8") as f:
            f.write("\n".join(collected) + "\n")

        tests_log_path = runstore.run_path(repo_root, run_id, "tests.log")
        with open(tests_log_path, "w", encoding="utf-8") as f:
            f.write(f"=== {test_cmd_str} (実装直後, {time.strftime('%Y-%m-%dT%H:%M:%S%z')}) ===\n")
        summary, combined, counts, test_drift = _run_tests_with_drift_guard(repo_root, run_id, config, tests_log_path + ".tmp")
        with open(tests_log_path, "a", encoding="utf-8") as f:
            f.write(combined + f"\n\nsummary: {summary}\n")
        os.remove(tests_log_path + ".tmp")
        runstore.bump_metric(repo_root, run_id, "test_invocation_count")
        _record_test_attempt(repo_root, run_id, counts)
        _maybe_preprocess_failed_test_log(repo_root, run_id, config, counts)

        runstore.update_metadata(
            repo_root, run_id, codex_used=codex_used,
            post_implement_head=gitutil.head(repo_root),
            tests_after_implement=summary,
            tests_after_implement_counts=counts,
        )

        if not test_drift.is_clean:
            runstore.mark_step(repo_root, run_id, "implement", "halted_external_change", executor=executor)
            return _handle_external_change(repo_root, run_id, config, meta, "test", test_drift, moment="during", resume_command="implement")

        runstore.mark_step(repo_root, run_id, "implement", "dry_run" if args.dry_run else "completed", executor=executor)

        if codex_used:
            _sync_codex_report(repo_root, run_id, test_cmd_str)

        # Baseline is taken last, after every write agent-flow itself makes
        # this phase (including the docs/agent_reports/ sync above) -- that
        # sync is expected and must not be mistaken for external drift by
        # the *next* phase's idle-window check.
        runstore.save_baseline_snapshot(repo_root, run_id, _snapshot(repo_root, run_id))

        _print(f"implement完了 (executor={executor}). テスト: {summary}")
        return 0
    finally:
        lock.release(repo_root, run_id)


def _sync_codex_report(repo_root: str, run_id: str, test_cmd_str: str = "npm test") -> None:
    meta = runstore.load_metadata(repo_root, run_id)
    template_path = os.path.join(repo_root, "docs", "agent_reports", "templates", "codex_report_template.md")
    body = f"""# Codex Implementation Report

## 対象
- Date: {time.strftime('%Y-%m-%d')}
- Branch: {meta.get('start_branch')}
- Start HEAD: `{meta.get('start_head')}`
- End HEAD: `{meta.get('post_implement_head')}`
- Start git status:
```
{meta.get('baseline_status_short') or '(クリーン)'}
```
- End git status:
```
{gitutil.status_short(repo_root) or '(クリーン)'}
```

## 今回の依頼
{meta.get('request')}

## テスト
- 実行したコマンド: `{test_cmd_str}`
- 結果: {meta.get('tests_after_implement')}

## 変更ファイル
`git diff --stat` を参照: `docs/agent_runs/{run_id}/post_codex.md`

## 既知の問題
`docs/agent_runs/{run_id}/post_codex.md` の警告セクションを参照

(このレポートは agent-flow implement により自動生成されました。
テンプレート: {template_path})
"""
    status_sync.update_codex_latest(repo_root, run_id=run_id, body=body)


# ---------------------------------------------------------------------------
# qa
# ---------------------------------------------------------------------------

def cmd_qa(args: argparse.Namespace) -> int:
    repo_root = find_repo_root()
    run_id = runstore.resolve_run(repo_root, args.run)
    meta = runstore.load_metadata(repo_root, run_id)
    run_dir_rel = _run_dir_rel(run_id)

    implement_step = meta.get("steps", {}).get("implement", {})
    if implement_step.get("status") not in ("completed", "dry_run"):
        raise SystemExit("先に `agent-flow implement` を完了させてください（未完了または外部変更で停止中の可能性があります）。")

    config = _load_config(repo_root)
    policy = _lock_model_policy(repo_root, run_id, config, args.model)
    args.model = policy["default"]
    profile = _resolve_profile(args, config)
    executor = meta.get("executor", "?")
    tests_before = meta.get("tests_after_implement", "(不明)")
    request_text = meta.get("request_normalized_text") or meta["request"]
    round_num = getattr(args, "qa_round", 1)
    suffix = "" if round_num == 1 else f"_{round_num:03d}"

    halt = _idle_drift_check(repo_root, run_id, config, meta, "qa")
    if halt is not None:
        return halt

    try:
        lock.acquire(repo_root, run_id, "qa")
    except lock.LockHeldError as exc:
        _print(f"ロック取得に失敗しました: {exc}")
        return 3

    try:
        prompt = templates.render_claude_qa_prompt(
            run_id=run_id, request_text=request_text, repo_root=repo_root,
            run_dir_rel=run_dir_rel, executor=executor, test_summary_before=tests_before,
        )
        if round_num > 1:
            prompt += (
                f"\n# 追加コンテキスト（自動修正ラウンド {round_num}）\n"
                f"前回のQA（`{run_dir_rel}/claude_qa{'' if round_num == 2 else f'_{round_num-1:03d}'}.md`）"
                f"後もテストが失敗しています。`{run_dir_rel}/tests.log`の最新の失敗内容を確認し、修正してください。\n"
            )
        runstore.write_run_file(repo_root, run_id, f"claude_qa_prompt{suffix}.md", prompt)

        if args.dry_run:
            runstore.write_run_file(
                repo_root, run_id, f"claude_qa{suffix}.md",
                "# Claude QA Report (dry-run)\n\n--dry-run のためAIは実行していません。\n",
            )
            runstore.mark_step(repo_root, run_id, "qa", "dry_run")
            _print("dry-run: QAは実行していません（claude_qa_prompt.mdのみ生成）")
            return 0

        log_path = runstore.run_path(repo_root, run_id, f"claude_qa_invoke{suffix}.log")
        try:
            invocation = claude_adapter.invoke(
                role="qa", prompt=prompt, repo_root=repo_root, log_path=log_path,
                profile=profile, config=config, model=args.model,
            )
            runstore.bump_metric(repo_root, run_id, "ai_invocation_count")
            _record_token_usage(repo_root, run_id, "qa", invocation, requested_model=args.model, policy_model=policy["default"])
        except claude_adapter.ClaudeUnavailableError as exc:
            runstore.mark_step(repo_root, run_id, "qa", "failed", error=str(exc))
            _print(f"claude CLIが利用できません: {exc}")
            _print(f"手動でこのプロンプトをClaude Codeへ渡してください: {run_dir_rel}/claude_qa_prompt{suffix}.md")
            return 1

        if not invocation.result.ok:
            runstore.mark_step(repo_root, run_id, "qa", "failed", exit_code=invocation.result.exit_code)
            classification = _record_invocation_failure(repo_root, run_id, "qa", invocation)
            # has_fallback_target=False: QA is a reviewer role, not an
            # executor choice -- there is no Codex QA reviewer path to
            # fall back to. The implementation this QA pass was checking
            # is already done and untouched; PAUSE preserves it so QA can
            # simply be re-run (via `agent-flow qa`) after `continue`.
            decision = _route_provider_failure(
                repo_root, run_id, config, meta, classification,
                provider="claude", risk=meta.get("preflight_risk") or preflight.RISK_MEDIUM,
                has_fallback_target=False,
            )
            if decision.action != provider_fallback.STOP:
                return _apply_provider_failure_decision(
                    repo_root, run_id, config, meta, decision, provider="claude",
                    category=classification.get("category"), phase="qa",
                )
            _print(f"QA呼び出しが失敗しました（exit={invocation.result.exit_code}）。ログ: {log_path}")
            return 1

        qa_text = runstore.read_run_file(repo_root, run_id, f"claude_qa{suffix}.md")
        if not qa_text:
            runstore.mark_step(repo_root, run_id, "qa", "failed", error=f"claude_qa{suffix}.md not written")
            _print(f"claude_qa{suffix}.mdが作成されませんでした。ログを確認してください: {log_path}")
            return 1

        tests_log_path = runstore.run_path(repo_root, run_id, "tests.log")
        with open(tests_log_path, "a", encoding="utf-8") as f:
            f.write(f"\n\n=== {config['commands']['test']} (QA後 round{round_num}, {time.strftime('%Y-%m-%dT%H:%M:%S%z')}) ===\n")
        summary, combined, counts, test_drift = _run_tests_with_drift_guard(repo_root, run_id, config, tests_log_path + ".tmp")
        with open(tests_log_path, "a", encoding="utf-8") as f:
            f.write(combined + f"\n\nsummary: {summary}\n")
        os.remove(tests_log_path + ".tmp")
        runstore.bump_metric(repo_root, run_id, "test_invocation_count")
        _record_test_attempt(repo_root, run_id, counts)
        _maybe_preprocess_failed_test_log(repo_root, run_id, config, counts)

        runstore.update_metadata(
            repo_root, run_id, tests_after_qa=summary, tests_after_qa_counts=counts,
            post_qa_head=gitutil.head(repo_root),
        )

        if not test_drift.is_clean:
            runstore.mark_step(repo_root, run_id, "qa", "halted_external_change")
            return _handle_external_change(repo_root, run_id, config, meta, "test", test_drift, moment="during", resume_command="qa")

        runstore.mark_step(repo_root, run_id, "qa", "completed", round=round_num)
        status_sync.update_claude_latest(repo_root, run_id=run_id, body=qa_text)
        # Baseline last, after the docs/agent_reports/ sync above -- see the
        # matching comment in cmd_implement for why the ordering matters.
        runstore.save_baseline_snapshot(repo_root, run_id, _snapshot(repo_root, run_id))

        _print(f"QA完了。テスト(QA後): {summary}")
        return 0
    finally:
        lock.release(repo_root, run_id)


# ---------------------------------------------------------------------------
# report
# ---------------------------------------------------------------------------

def cmd_report(args: argparse.Namespace) -> int:
    repo_root = find_repo_root()
    run_id = runstore.resolve_run(repo_root, args.run)
    meta = runstore.load_metadata(repo_root, run_id)

    branch = gitutil.branch(repo_root)
    head = gitutil.head(repo_root)
    new_diff_stat = gitutil.diff_stat(repo_root)

    config = _load_config(repo_root)
    plan_filename = runstore.latest_plan_filename(repo_root, run_id)
    plan_text = runstore.read_run_file(repo_root, run_id, plan_filename) or "(plan未実施)"
    plan_sections = templates.extract_markdown_sections(plan_text)
    post_codex = runstore.read_run_file(repo_root, run_id, "post_codex.md") or "(implement未実施)"
    claude_qa = runstore.read_run_file(repo_root, run_id, "claude_qa.md") or "(qa未実施)"
    qa_sections = templates.extract_markdown_sections(claude_qa)

    final = templates.render_final_report(
        run_id=run_id,
        request_text=meta.get("request", ""),
        executor=meta.get("executor") or "(未判定)",
        start_head=meta.get("start_head", "?"),
        end_head=meta.get("post_qa_head") or meta.get("post_implement_head") or head,
        baseline_status=meta.get("baseline_status_short", ""),
        baseline_diff_stat=meta.get("baseline_diff_stat", ""),
        new_diff_stat=new_diff_stat,
        plan_summary=plan_sections.get("要求の解釈", "(なし)"),
        codex_used=bool(meta.get("codex_used")),
        codex_summary=post_codex,
        qa_summary=claude_qa,
        tests_before=meta.get("tests_after_implement", "(未実施)"),
        tests_after=meta.get("tests_after_qa", "(未実施)"),
        changed_files=new_diff_stat or "(差分なし)",
        unresolved=qa_sections.get("未解決", "(記載なし)"),
        spec_questions=qa_sections.get("仕様確認が必要", "(記載なし)"),
        next_steps=qa_sections.get("次回QA推奨", "(記載なし)"),
    )
    runstore.write_run_file(repo_root, run_id, "final_report.md", final)

    counts = meta.get("tests_after_qa_counts") or meta.get("tests_after_implement_counts")
    changed_files_list = [line.split("|")[0].strip() for line in new_diff_stat.splitlines() if "|" in line]
    status = "HUMAN_REQUIRED" if meta.get("halted_human_required") else ("OK" if counts and not counts["failed_bool"] else "FAILED" if counts else "UNKNOWN")
    review = packet.render_review_packet(
        run_id=run_id, status=status,
        request_title=meta.get("request_title") or meta.get("request", ""),
        implemented=[plan_sections.get("要求の解釈") or meta.get("request_title") or meta.get("request", "")],
        tests_command=config["commands"]["test"],
        tests_passed=counts["passed"] if counts else None,
        tests_failed=counts["failed"] if counts else None,
        tests_note="" if counts else (meta.get("tests_after_qa") or meta.get("tests_after_implement") or "unknown"),
        qa=_bullets_from_block(qa_sections.get("修正したファイル", "")) or ["claude_qa.md参照"],
        changed=changed_files_list or ["(差分なし)"],
        remaining=_bullets_from_block(qa_sections.get("未解決", "")),
        design_questions=_bullets_from_block(qa_sections.get("仕様確認が必要", "")),
        regressions=["なし（詳細はtests.log参照）"] if counts and not counts["failed_bool"] else ["tests.log参照"],
        recommended_next=_bullets_from_block(qa_sections.get("次回QA推奨", "")),
        model_note=_model_audit_note(repo_root, run_id, meta),
    )
    runstore.archive_if_changed(repo_root, run_id, "chatgpt_review_packet.md", review)
    runstore.write_run_file(repo_root, run_id, "chatgpt_review_packet.md", review)

    # Persist the status the report itself concluded, so metrics reads a
    # recorded fact instead of re-deriving it from scattered flags.
    runstore.update_metadata(repo_root, run_id, final_status=status)
    runstore.mark_step(repo_root, run_id, "report", "completed")
    runstore.set_metric(repo_root, run_id, "end_time", time.strftime("%Y-%m-%dT%H:%M:%S%z"))
    runstore.set_metric(repo_root, run_id, "changed_file_count", len(changed_files_list))

    status_sync.update_status_minimal(repo_root, branch=branch, head=head)

    if getattr(args, "chatgpt", False):
        if getattr(args, "clipboard", False):
            copied = clipboard.write_clipboard(review)
            if copied:
                _print("chatgpt_review_packet.md をクリップボードへコピーしました。")
            else:
                _print("(clipboard backendが使えないため標準出力します)")
                _print(review)
        else:
            _print(review)
    else:
        _print(f"最終報告を作成しました: {_run_dir_rel(run_id)}/final_report.md")
        _print(f"ChatGPT Review Packet: {_run_dir_rel(run_id)}/chatgpt_review_packet.md")
    return 0


# ---------------------------------------------------------------------------
# resume
# ---------------------------------------------------------------------------

def cmd_resume(args: argparse.Namespace) -> int:
    repo_root = find_repo_root()
    run_id = args.run_id
    if not os.path.isdir(runstore.run_dir(repo_root, run_id)):
        raise SystemExit(f"runが見つかりません: {run_id}")
    meta = runstore.load_metadata(repo_root, run_id)
    config = _load_config(repo_root)
    policy = _lock_model_policy(repo_root, run_id, config, getattr(args, "model", None))
    args.model = policy["default"]
    run_dir_rel = _run_dir_rel(run_id)

    if getattr(args, "accept_baseline", False):
        return _accept_baseline(repo_root, run_id, meta)

    if meta.get("external_change_detected"):
        raise SystemExit(
            "このrunはEXTERNAL_CHANGE_DETECTEDで停止しています。\n"
            f"内容を確認の上、`agent-flow resume {run_id} --accept-baseline` を実行してください\n"
            "（人間からの回答を渡す通常のresumeは、HUMAN_REQUIREDで停止した場合に使うものです）。"
        )

    response_text = _read_text_source(
        inline=None, file_path=args.file, use_clipboard=args.clipboard, label="人間からの回答",
    )
    if not response_text.strip():
        raise SystemExit("回答が空です。stdin/--file/--clipboardのいずれかで内容を渡してください。")

    response_filename = runstore.next_indexed_filename(repo_root, run_id, "human_response", ".md")
    runstore.write_run_file(repo_root, run_id, response_filename, response_text)
    _print(f"回答を保存しました: {run_dir_rel}/{response_filename}")

    previous_plan = runstore.latest_plan_filename(repo_root, run_id)
    all_responses = runstore.list_indexed_files(repo_root, run_id, "human_response", ".md")
    # response_filename is already the newest and thus already included above.
    n = len(runstore.list_indexed_files(repo_root, run_id, "claude_plan_resume", ".md")) + 1
    new_plan_filename = f"claude_plan_resume_{n:03d}.md"

    prompt = templates.render_resume_prompt(
        run_id=run_id, repo_root=repo_root, run_dir_rel=run_dir_rel,
        previous_plan_filename=previous_plan, human_response_filenames=all_responses,
        new_plan_filename=new_plan_filename,
    )
    prompt_filename = f"claude_plan_resume_prompt_{n:03d}.md"
    runstore.write_run_file(repo_root, run_id, prompt_filename, prompt)

    if args.dry_run:
        placeholder = (
            f"# Claude Plan (resume, dry-run) — {run_id}\n\n--dry-run のためAIは実行していません。\n"
            "## 推奨executor\nHUMAN_REQUIRED\n"
        )
        runstore.write_run_file(repo_root, run_id, new_plan_filename, placeholder)
        decision = classify.parse_executor(placeholder)
        runstore.update_metadata(repo_root, run_id, executor=decision.executor, executor_matched_via="dry_run_placeholder")
        runstore.mark_step(repo_root, run_id, f"resume_{n:03d}", "dry_run")
        _print("dry-run: plannerは実行していません（プロンプト生成のみ）")
        return 0

    log_path = runstore.run_path(repo_root, run_id, f"claude_plan_resume_invoke_{n:03d}.log")
    try:
        invocation = claude_adapter.invoke(
            role="planner", prompt=prompt, repo_root=repo_root, log_path=log_path,
            profile=_resolve_profile(args, config), config=config, model=args.model,
        )
        runstore.bump_metric(repo_root, run_id, "ai_invocation_count")
        _record_token_usage(repo_root, run_id, "resume_planner", invocation, requested_model=args.model, policy_model=policy["default"])
    except claude_adapter.ClaudeUnavailableError as exc:
        runstore.mark_step(repo_root, run_id, f"resume_{n:03d}", "failed", error=str(exc))
        _print(f"claude CLIが利用できません: {exc}")
        _print(f"手動でこのプロンプトをClaude Codeへ渡してください: {run_dir_rel}/{prompt_filename}")
        return 1

    if not invocation.result.ok:
        runstore.mark_step(repo_root, run_id, f"resume_{n:03d}", "failed", exit_code=invocation.result.exit_code)
        classification = _record_invocation_failure(repo_root, run_id, f"resume_{n:03d}", invocation)
        # has_fallback_target=False: resume re-invokes the (Claude-only)
        # planner after a human answered a HUMAN_REQUIRED question -- the
        # human's answer and the drift-check already performed above are
        # the priority to preserve, not a provider choice that does not
        # exist here either. PAUSE keeps the saved response intact for
        # a later `agent-flow resume` retry after `continue`.
        decision = _route_provider_failure(
            repo_root, run_id, config, meta, classification,
            provider="claude", risk=meta.get("preflight_risk") or preflight.RISK_MEDIUM,
            has_fallback_target=False,
        )
        if decision.action != provider_fallback.STOP:
            return _apply_provider_failure_decision(
                repo_root, run_id, config, meta, decision, provider="claude",
                category=classification.get("category"), phase=f"resume_{n:03d}",
            )
        _print(f"resume呼び出しが失敗しました（exit={invocation.result.exit_code}）。ログ: {log_path}")
        return 1

    new_plan_text = runstore.read_run_file(repo_root, run_id, new_plan_filename)
    if not new_plan_text:
        runstore.mark_step(repo_root, run_id, f"resume_{n:03d}", "failed", error=f"{new_plan_filename} not written")
        _print(f"{new_plan_filename} が作成されませんでした。ログを確認してください: {log_path}")
        return 1

    decision = classify.parse_executor(new_plan_text)
    runstore.update_metadata(repo_root, run_id, executor=decision.executor, executor_matched_via=decision.matched_via, halted_human_required=(decision.executor == "HUMAN_REQUIRED"))
    runstore.mark_step(repo_root, run_id, f"resume_{n:03d}", "completed", executor=decision.executor)
    _print(f"resume完了。推奨executor: {decision.executor} (判定方法: {decision.matched_via})")

    if decision.executor == "HUMAN_REQUIRED":
        meta = runstore.load_metadata(repo_root, run_id)
        halt = _handle_human_required(repo_root, run_id, config, meta, new_plan_text)
        if halt is not None:
            return halt
    else:
        _print(f"実装を続けるには: agent-flow implement --run {run_id}")
    return 0


def _accept_baseline(repo_root: str, run_id: str, meta: dict) -> int:
    """The EXTERNAL_CHANGE_DETECTED counterpart to the HUMAN_REQUIRED resume
    flow: a human has reviewed the detected changes and wants to keep them.
    This only ever *records* the current state as the new reference point
    (baseline_NNN.json, additive, old baselines untouched) -- it never
    modifies, stages, or commits any file."""
    run_dir_rel = _run_dir_rel(run_id)
    if not meta.get("external_change_detected"):
        _print("このrunはEXTERNAL_CHANGE_DETECTEDで停止していません。--accept-baselineは不要です。")
        return 0

    snapshot = fingerprint.build_snapshot(repo_root, run_dir_rel=run_dir_rel)
    filename = runstore.save_baseline_snapshot(repo_root, run_id, snapshot)
    resume_command = meta.get("external_change_resume_command") or meta.get("external_change_phase", "plan")
    runstore.update_metadata(
        repo_root, run_id, external_change_detected=False,
        external_change_phase=None, external_change_moment=None, external_change_resume_command=None,
    )
    _print(f"新しいbaselineを承認しました: {run_dir_rel}/{filename}")
    _print(f"停止していたフェーズを再開してください: agent-flow {resume_command} --run {run_id}")
    return 0


# ---------------------------------------------------------------------------
# lock-status / unlock
# ---------------------------------------------------------------------------

def cmd_metrics(args: argparse.Namespace) -> int:
    repo_root = find_repo_root()
    allow_log_scan = not args.no_log_scan

    if args.compare:
        run_a, run_b = args.compare
        row_a = metrics_mod.collect_run(repo_root, run_a, allow_log_scan=allow_log_scan)
        row_b = metrics_mod.collect_run(repo_root, run_b, allow_log_scan=allow_log_scan)
        _print(metrics_mod.render_table([row_a, row_b], fmt=args.format))
        if args.format == "md":
            _print("")
            _print("## 差分 (B - A)")
            _print("| field | A | B | delta | ratio |")
            _print("|---|---|---|---|---|")
            for field, entry in metrics_mod.diff_rows(row_a, row_b).items():
                if entry["delta"] == metrics_mod.UNKNOWN and entry["a"] == entry["b"]:
                    continue
                _print(f"| {field} | {entry['a']} | {entry['b']} | {entry['delta']} | {entry['ratio']} |")
        return 0

    run_ids = args.run if args.run else (None if args.all else [runstore.resolve_run(repo_root, None)])
    rows = metrics_mod.collect_runs(repo_root, run_ids, allow_log_scan=allow_log_scan)
    if not rows:
        # metrics_mod.collect_runs() silently skips a run whose
        # metadata.json is missing/corrupt (reasonable for --all, which
        # scans every run and shouldn't abort on one bad one) -- but for
        # an explicitly named --run, "no rows" must not be reported the
        # same way as "that run doesn't exist"; a corrupted run is a real
        # problem worth surfacing distinctly, not something to hide
        # behind a generic not-found message (found via adversarial
        # testing, 2026-09-13).
        if run_ids:
            problems = []
            for rid in run_ids:
                if not os.path.isdir(runstore.run_dir(repo_root, rid)):
                    problems.append(f"{rid}: runディレクトリが存在しません")
                else:
                    try:
                        runstore.load_metadata(repo_root, rid)
                    except (OSError, json.JSONDecodeError) as exc:
                        problems.append(f"{rid}: metadata.jsonが読み込めません（{exc}）")
            if problems:
                _print("対象のrunを読み込めませんでした:")
                for p in problems:
                    _print(f"  {p}")
                return 1
        _print("対象のrunがありません。")
        return 1
    _print(metrics_mod.render_table(rows, fmt=args.format))
    return 0


def cmd_experiment(args: argparse.Namespace) -> int:
    if getattr(args, "experiment_cmd", None) == "export":
        return cmd_experiment_export(args)
    from . import ab_compare
    cooldown = args.cooldown_seconds
    if cooldown is None:
        cooldown = ab_compare.DEFAULT_COOLDOWN_SECONDS
    session = ab_compare.run_experiment(
        baseline_repo=os.path.abspath(args.baseline_repo),
        request_file=os.path.abspath(args.request_file),
        out_dir=os.path.abspath(args.out),
        repeats=args.repeats, order=args.order,
        cooldown_seconds=cooldown, model=args.model,
        cleanup=args.cleanup, dry_run=args.dry_run, printer=_print,
    )
    _print(f"結果: {session}")
    if args.dry_run:
        _print("（--dry-run のため実際のAI呼び出しは行っていません）")
    return 0


def cmd_experiment_export(args: argparse.Namespace) -> int:
    repo_root = find_repo_root()
    if args.run:
        records = experiment_export.export_runs(repo_root, args.run)
    elif args.all:
        records = experiment_export.export_runs(repo_root)
    else:
        _print("--run または --all を指定してください。")
        return 1

    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(records, f, ensure_ascii=False, indent=2, sort_keys=True)
        _print(f"privacy-safeな実験結果を書き出しました: {args.out}（{len(records)}件）")
    else:
        print(json.dumps(records, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


def cmd_escalate(args: argparse.Namespace) -> int:
    """Approve (and, with --execute, actually run) an Opus escalation for a
    run already marked ESCALATION_CANDIDATE.

    Without --execute: validates everything and records approval only --
    unchanged from v0.3/v0.4/v0.5 behaviour, no AI call.

    With --execute (Managed Escalation, v0.6): after the same validation,
    this makes one real, independent `claude_adapter.invoke(role=
    "escalation", model=<locked escalation model>, ...)` call. It is a
    fresh invocation with a fresh prompt built only from
    escalation_packet.md + model_transition_packet.md (see
    templates.render_escalation_execute_prompt) -- there is no session or
    conversation object from any prior Sonnet call for this to continue;
    the plumbing structurally cannot forward one because none is captured
    or threaded through anywhere in this codebase.
    """
    repo_root = find_repo_root()
    run_id = args.run_id
    if not os.path.isdir(runstore.run_dir(repo_root, run_id)):
        raise SystemExit(f"runが見つかりません: {run_id}")
    meta = runstore.load_metadata(repo_root, run_id)
    config = _load_config(repo_root)
    run_dir_rel = _run_dir_rel(run_id)

    esc = meta.get("escalation") or {}
    if not esc.get("candidate"):
        raise SystemExit(f"このrunはESCALATION_CANDIDATEではありません。escalation state: {esc or '(なし)'}")

    excluded = escalation.is_excluded(meta)
    if excluded:
        raise SystemExit(f"{excluded} のためescalationできません（Opusは人間の判断の代替ではありません）。")

    packet_path_abs = runstore.run_path(repo_root, run_id, "escalation_packet.md")
    if not os.path.exists(packet_path_abs):
        raise SystemExit(f"escalation_packet.mdが見つかりません: {run_dir_rel}/escalation_packet.md")
    transition_packet_path_abs = runstore.run_path(repo_root, run_id, "model_transition_packet.md")
    if not os.path.exists(transition_packet_path_abs):
        raise SystemExit(f"model_transition_packet.mdが見つかりません: {run_dir_rel}/model_transition_packet.md")

    row = metrics_mod.collect_run(repo_root, run_id)
    opus_calls_so_far = row.get("opus_calls")
    opus_calls_so_far = opus_calls_so_far if isinstance(opus_calls_so_far, int) else 0
    total_cost_so_far = row.get("total_cost_usd")
    allowed, budget_reason = escalation.check_budget(
        opus_calls_so_far=opus_calls_so_far, total_cost_so_far=total_cost_so_far, config=config,
    )
    if not allowed:
        _print(f"cost guardによりescalationを拒否しました: {budget_reason}")
        return 1

    # Escalation uses this run's *locked* escalation model, never one
    # re-resolved from whatever config looks like right now -- same
    # no-silent-retarget rule as the default model (see _lock_model_policy).
    # A run reaching here always went through implement+qa first, so a
    # policy should already be locked; the fallback only covers the
    # theoretical case where it somehow isn't.
    policy = meta.get("model_policy")
    if policy is None:
        policy = config_mod.build_model_policy(repo_root, config, cli_model=None)
        runstore.update_metadata(repo_root, run_id, model_policy=policy)
    target_model = policy["escalation"]
    cli_model = getattr(args, "model", None)
    if cli_model and cli_model != target_model:
        _print(
            f"警告: このrunのescalation policyは{target_model}に固定されています。"
            f"--model {cli_model} は無視されました。"
        )
    runstore.update_metadata(repo_root, run_id, escalation={**esc, "approved": True, "to_model": target_model})
    # v0.6.1: a human explicitly ran `agent-flow escalate` (with or without
    # --execute) -- distinct from human_required_count (a blocking spec
    # ambiguity) and never conflated with it. See metrics.py.
    runstore.bump_metric(repo_root, run_id, "human_approval_count")
    runstore.mark_step(repo_root, run_id, "escalate", "approved_not_executed")

    if not getattr(args, "execute", False):
        _print(f"escalation承認: {run_id}（{esc.get('from_model', 'sonnet')} → {target_model}）")
        _print(f"  Escalation Packet: {run_dir_rel}/escalation_packet.md")
        _print(
            f"実行するには: agent-flow escalate {run_id} --execute\n"
            f"  （承認のみのこのモードでは実Opus呼び出しは行っていません）"
        )
        return 0

    return _execute_escalation(repo_root, run_id, config, meta, policy, target_model, run_dir_rel)


def _execute_escalation(
    repo_root: str, run_id: str, config: dict, meta: dict, policy: dict,
    target_model: str, run_dir_rel: str,
) -> int:
    """The actual Opus call (Managed Escalation, v0.6). Never called from
    anywhere except cmd_escalate's --execute branch, and never called by
    this session against a real `claude` binary -- every selftest reaching
    this function monkeypatches claude_adapter.invoke.

    Drift handling mirrors cmd_implement, not cmd_qa: Opus is *expected* to
    edit project files (that's the point of granting it edit access), so
    this only guards against an idle-window external edit beforehand and a
    revert-looking result afterward -- not "any diff at all", which is
    what cmd_qa's stricter _active_drift_check would wrongly flag here."""
    halt = _idle_drift_check(repo_root, run_id, config, meta, "escalate")
    if halt is not None:
        return halt

    profile = _resolve_profile(argparse.Namespace(profile=None, auto=False), config)
    escalation_packet_text = runstore.read_run_file(repo_root, run_id, "escalation_packet.md") or ""
    transition_packet_text = runstore.read_run_file(repo_root, run_id, "model_transition_packet.md") or ""
    prompt = templates.render_escalation_execute_prompt(
        run_id=run_id, repo_root=repo_root, run_dir_rel=run_dir_rel,
        test_command=config["commands"]["test"],
        escalation_packet=escalation_packet_text, transition_packet=transition_packet_text,
    )
    runstore.write_run_file(repo_root, run_id, "opus_escalation_prompt.md", prompt)

    before_paths = gitutil.status_paths(repo_root)
    log_path = runstore.run_path(repo_root, run_id, "opus_escalation_invoke.log")
    start_time = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    try:
        invocation = claude_adapter.invoke(
            role="escalation", prompt=prompt, repo_root=repo_root, log_path=log_path,
            profile=profile, config=config, model=target_model,
        )
    except claude_adapter.ClaudeUnavailableError as exc:
        _print(f"claude CLIが利用できません: {exc}")
        return 1
    end_time = time.strftime("%Y-%m-%dT%H:%M:%S%z")

    after_paths = gitutil.status_paths(repo_root)
    reverted = gitutil.detect_reverted_paths(before_paths, after_paths)
    if reverted:
        runstore.update_metadata(repo_root, run_id, reverted_baseline_paths=sorted(reverted))
        runstore.mark_step(repo_root, run_id, "escalate", "halted_reverted_changes")
        return _handle_reverted_changes(repo_root, run_id, config, meta, "escalate", reverted)

    runstore.bump_metric(repo_root, run_id, "ai_invocation_count")
    runstore.bump_metric(repo_root, run_id, "opus_invocation_count")
    _record_token_usage(
        repo_root, run_id, "escalation", invocation,
        requested_model=target_model, policy_model=target_model,
    )
    runstore.set_metric(repo_root, run_id, "opus_elapsed_seconds", _seconds_between(start_time, end_time))

    esc = meta.get("escalation") or {}
    pj = getattr(invocation, "parsed_json", None)
    actual_models = sorted((pj or {}).get("modelUsage", {}).keys())
    transition_classification = model_audit.classify_transition(target_model, actual_models)

    _write_model_transition_packet(
        repo_root, run_id, from_model=policy["default"], to_model=target_model,
        reason="escalation_executed",
        req=packet.parse_request_packet(runstore.read_run_file(repo_root, run_id, "request_original.md") or ""),
        current_state=f"opus invocation exit_code={invocation.result.exit_code}",
        changed_files=[line.split("|")[0].strip() for line in gitutil.diff_stat(repo_root).splitlines() if "|" in line],
        relevant_files=[], relevant_functions=[],
        current_diff_summary=gitutil.diff_stat(repo_root),
        failing_tests=[], tests_passing="(実行前)",
        previous_agent_findings=f"{run_dir_rel}/opus_escalation_invoke.log を参照",
        canonical_rules=list((config.get("context", {}) or {}).get("rules", [])),
        open_implementation_problem="", invocation_mode="fresh",
    )

    runstore.update_metadata(
        repo_root, run_id,
        escalation={
            **esc, "approved": True, "executed": True, "to_model": target_model,
            "invocation_mode": "fresh", "context_policy": "compressed", "full_context_reused": False,
        },
        model_usage_status_after_escalation=transition_classification["status"],
    )

    if not invocation.result.ok:
        runstore.mark_step(repo_root, run_id, "escalate", "failed", exit_code=invocation.result.exit_code)
        classification = _record_invocation_failure(repo_root, run_id, "escalate", invocation)
        # has_fallback_target=False: Opus IS Claude (a stronger tier, not
        # a different provider), so its quota exhaustion means Claude's
        # own quota is exhausted -- falling back to Codex would not be a
        # meaningful substitute for the extra reasoning this escalation
        # was specifically invoked for (as flagged in the brief: "the
        # escalation target itself failing" is not fixed by returning to
        # the provider that already exhausted a normal Sonnet attempt
        # budget). PAUSE preserves the escalation-ready state; STOP
        # (ESCALATION_FAILED) is reserved for a real Opus failure, not a
        # capacity issue that can resolve with time.
        decision = _route_provider_failure(
            repo_root, run_id, config, meta, classification,
            provider="claude", risk=meta.get("preflight_risk") or preflight.RISK_MEDIUM,
            has_fallback_target=False,
        )
        if decision.action != provider_fallback.STOP:
            return _apply_provider_failure_decision(
                repo_root, run_id, config, meta, decision, provider="claude",
                category=classification.get("category"), phase="escalate",
            )
        runstore.update_metadata(repo_root, run_id, final_status="ESCALATION_FAILED")
        _write_escalation_result_report(repo_root, run_id, config, meta, target_model, ok=False, counts=None)
        _print(f"Opus呼び出しが失敗しました（exit={invocation.result.exit_code}）。ESCALATION_FAILEDとして記録しました。")
        return 1

    # Opus finishing without error is not success -- only a configured test
    # PASS counts. This mirrors cmd_implement/cmd_qa's drift-guarded test run.
    tests_log_path = runstore.run_path(repo_root, run_id, "tests.log")
    with open(tests_log_path, "a", encoding="utf-8") as f:
        f.write(f"\n\n=== {config['commands']['test']} (Opus escalation後, {time.strftime('%Y-%m-%dT%H:%M:%S%z')}) ===\n")
    summary, combined, counts, drift = _run_tests_with_drift_guard(repo_root, run_id, config, tests_log_path + ".tmp")
    with open(tests_log_path, "a", encoding="utf-8") as f:
        f.write(combined + f"\n\nsummary: {summary}\n")
    os.remove(tests_log_path + ".tmp")
    runstore.bump_metric(repo_root, run_id, "test_invocation_count")
    _record_test_attempt(repo_root, run_id, counts)
    _maybe_preprocess_failed_test_log(repo_root, run_id, config, counts)
    runstore.update_metadata(repo_root, run_id, tests_after_escalation=summary, tests_after_escalation_counts=counts)

    if not drift.is_clean:
        runstore.mark_step(repo_root, run_id, "escalate", "halted_external_change")
        return _handle_external_change(
            repo_root, run_id, config, meta, "test", drift, moment="during", resume_command="escalate",
        )

    ok = bool(counts) and not counts.get("failed_bool")
    final_status = "ESCALATION_RESOLVED" if ok else "ESCALATION_FAILED"
    runstore.update_metadata(repo_root, run_id, final_status=final_status)
    runstore.mark_step(repo_root, run_id, "escalate", "resolved" if ok else "failed_after_execute")
    _write_escalation_result_report(repo_root, run_id, config, meta, target_model, ok=ok, counts=counts)

    _print(f"{final_status}: テスト {summary}")
    _print(f"  ログ: {run_dir_rel}/opus_escalation_invoke.log")
    return 0 if ok else 1


def cmd_deadline(args: argparse.Namespace) -> int:
    """Wall-clock-only long-run deadline check (see deadline.py). Stateless:
    every call recomputes from `--started-at`/`--hours`/`--reserve-minutes`
    plus the real current time -- nothing here reads step counts, AI call
    counts, or any other proxy for elapsed time. Intended to be called
    repeatedly (by a human or an orchestrating AI) across a long
    unattended run to decide "is it still safe to start a new task"
    without trusting the run's own sense of how much time has passed."""
    try:
        plan = deadline.plan_deadline(
            started_at=args.started_at, total_minutes=args.hours * 60.0,
            finalization_reserved_minutes=args.reserve_minutes,
        )
    except ValueError as exc:
        _print(str(exc))
        return 1
    status = deadline.check_deadline(plan, now=args.now)
    payload = {**plan.as_dict(), **status}
    if args.json:
        _print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        _print(f"開始: {plan.started_at}")
        _print(f"締切: {plan.deadline_at}（残り {status['minutes_until_deadline']} 分）")
        _print(f"新規タスク停止目安: {plan.stop_new_tasks_at}（残り {status['minutes_until_stop_new_tasks']} 分）")
        if status["past_deadline"]:
            _print("PAST_DEADLINE: 締切を過ぎています。新規タスクを開始せず、finalize（tests/report）のみ行ってください。")
        elif status["past_stop_new_tasks_at"]:
            _print("STOP_NEW_TASKS: 新規タスク停止時刻を過ぎています。今のタスクを終えたらfinalizeへ移ってください。")
        else:
            _print("CONTINUE: 新規タスクを開始してよい時間帯です。")
    return 0


def cmd_selftest(args: argparse.Namespace) -> int:
    tools_dir = os.path.dirname(os.path.abspath(__file__)) + "/.."
    import subprocess as _subprocess
    proc = _subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"],
        cwd=os.path.abspath(tools_dir),
    )
    return proc.returncode


def cmd_pause(args: argparse.Namespace) -> int:
    """Manual pause (v0.12) -- the same _pause_run() a PROVIDER_QUOTA_EXHAUSTED/
    RATE_LIMIT failure triggers automatically during `implement`, exposed
    directly for operational use (e.g. a human or an external monitor
    pausing a run ahead of a known quota reset window) and for tests."""
    repo_root = find_repo_root()
    run_id = runstore.resolve_run(repo_root, args.run)
    meta = runstore.load_metadata(repo_root, run_id)
    config = _load_config(repo_root)
    rt = _get_or_init_time_control(repo_root, run_id, meta, config)
    if rt.state not in (run_time.RUNNING, run_time.FINALIZING):
        _print(f"このrunは一時停止できる状態ではありません（現在: {rt.state}）。")
        return 1
    reason = args.reason or "manual pause"
    _pause_run(repo_root, run_id, config, meta, reason=reason)
    _print(f"PAUSEDにしました（理由: {reason}）。再開するには: agent-flow continue --run {run_id}")
    return 0


_PAUSE_PHASE_NEXT_COMMAND = {
    "plan": "plan", "implement": "implement", "implement_codex": "implement", "implement_claude": "implement",
    "qa": "qa", "escalate": "escalate",
}


def _continue_session(repo_root: str, config: dict, *, quiet_if_not_paused: bool = False) -> Optional[int]:
    """The session-level half of `agent-flow continue` (see cmd_continue).
    Returns None on success (or when there was nothing to resume and the
    caller asked to stay quiet about it), else an exit code.

    The ACTIVE_BUDGET_EXHAUSTED distinction lives here: unlike a
    provider-capacity pause/finalization (expected to resolve with real
    wall-clock time -- a quota window rolling over), a budget-exhaustion
    must never be waved through by `continue` alone. The current config's
    workflow.active_budget_minutes has to be a strictly larger number
    than what was in effect when the session stopped, or this refuses --
    matching the brief's explicit "continueだけで勝手に予算を増やさない"
    requirement.
    """
    session_rt = _get_or_init_session_time_control(repo_root, config)
    current_budget = (config.get("workflow", {}) or {}).get("active_budget_minutes")

    if session_rt.state == run_time.PAUSED:
        if session_rt.pause_category == run_time.PAUSE_ACTIVE_BUDGET_EXHAUSTED:
            if current_budget is None or session_rt.budget_minutes_at_pause is None or current_budget <= session_rt.budget_minutes_at_pause:
                _print(
                    f"sessionはactive budget枯渇でPAUSED中です。configのworkflow.active_budget_minutesを"
                    f"現在値（{session_rt.budget_minutes_at_pause}分）より大きくしてから再度お試しください。"
                )
                return SESSION_PAUSED_EXIT_CODE
            session_rt.active_budget_minutes = current_budget
        session_rt.resume()
        _save_session_time_control(repo_root, session_rt)
        _print("session（provider容量待ち）を再開しました。")
        return None

    if session_rt.state == run_time.FINALIZING:
        if current_budget is None or session_rt.active_budget_minutes is None or current_budget <= session_rt.active_budget_minutes:
            _print(
                f"sessionはactive budget到達でFINALIZING中です。続けるにはconfigのworkflow.active_budget_minutesを"
                f"現在値（{session_rt.active_budget_minutes}分）より大きくしてください。"
            )
            return SESSION_FINALIZING_EXIT_CODE
        session_rt.reopen_with_new_budget(current_budget)
        _save_session_time_control(repo_root, session_rt)
        _print(f"sessionのactive budgetを{current_budget}分へ更新し、RUNNINGへ戻しました。")
        return None

    if not quiet_if_not_paused:
        _print(f"sessionはPAUSED/FINALIZING状態ではありません（現在: {session_rt.state}）。")
        return 1
    return None


def cmd_continue(args: argparse.Namespace) -> int:
    """Resume a PAUSED run, or (with --session) the session-level
    active-time budget gate (v0.13) -- distinct from the pre-existing
    `resume` subcommand, which re-runs the planner after a human answers
    a HUMAN_REQUIRED question. This resumes work that was PAUSED for
    provider-capacity or operational reasons, or a session that reached
    FINALIZING because its active budget was spent.

    External-change safety (run-level) reuses _idle_drift_check exactly
    as any other phase already does -- the baseline saved at pause time
    (see _pause_run) is what it diffs against, so a change made to the
    repository while paused is caught the same way any other
    between-invocations drift already is, with no new detection logic.
    A capacity pause on a run also paused the session (see _pause_run),
    so resuming the run here also resumes the session in the same call.
    """
    repo_root = find_repo_root()
    config = _load_config(repo_root)

    if getattr(args, "session", False):
        result = _continue_session(repo_root, config)
        return result if result is not None else 0

    run_id = runstore.resolve_run(repo_root, args.run)
    meta = runstore.load_metadata(repo_root, run_id)
    rt = _get_or_init_time_control(repo_root, run_id, meta, config)
    if rt.state != run_time.PAUSED:
        _print(f"このrunはPAUSED状態ではありません（現在: {rt.state}）。")
        return 1
    halt = _idle_drift_check(repo_root, run_id, config, meta, "continue")
    if halt is not None:
        return halt
    paused_phase = meta.get("steps", {}).get("pause", {}).get("phase", "implement")
    rt.resume()
    _save_time_control(repo_root, run_id, rt)
    runstore.mark_step(repo_root, run_id, "continue", "resumed")

    session_result = _continue_session(repo_root, config, quiet_if_not_paused=True)

    remaining = rt.remaining_active_budget_seconds_after_reserve()
    remaining_note = f"（残り active budget: 約{round(remaining / 60)}分）" if remaining is not None else ""
    next_cmd = _PAUSE_PHASE_NEXT_COMMAND.get(paused_phase.split("_")[0] if paused_phase.startswith("resume_") else paused_phase, "implement")
    _print(f"再開しました{remaining_note}。続きは: agent-flow {next_cmd} --run {run_id}")
    return 0 if session_result is None else session_result


def cmd_lock_status(args: argparse.Namespace) -> int:
    repo_root = find_repo_root()
    _print(lock.status(repo_root))
    return 0


def cmd_unlock(args: argparse.Namespace) -> int:
    repo_root = find_repo_root()
    try:
        _print(lock.unlock(repo_root, force=args.force))
        return 0
    except lock.LockHeldError as exc:
        _print(f"稼働中のプロセスが保持しているため解除できません: {exc}")
        _print("本当に解除する場合は `--force` を付けてください。")
        return 1


# ---------------------------------------------------------------------------
# run (orchestrates the whole pipeline)
# ---------------------------------------------------------------------------

def cmd_run(args: argparse.Namespace) -> int:
    repo_root = find_repo_root()
    claude_only = args.claude_only or args.claude
    # --auto is the only thing that upgrades the effective permission
    # profile to "auto" -- without it, .agent-flow.json's configured
    # profile (default "manual") is used, matching the requirement that
    # auto-widened permissions only ever apply when explicitly requested.
    profile = "auto" if args.auto else None

    new_ns = argparse.Namespace(request=args.request, file=args.file, clipboard=args.clipboard, model=args.model)
    if cmd_new(new_ns) != 0:
        return 1
    run_id = runstore.get_current(repo_root)

    config = _load_config(repo_root)
    # Model policy is locked lazily by whichever of cmd_plan/cmd_implement
    # runs first for this run (see _lock_model_policy) -- args.model stays
    # the raw --model value (possibly None) so that first lock correctly
    # captures whether the CLI actually overrode anything.
    mode = _resolve_run_mode(repo_root, run_id, args, config)
    if mode == "fast":
        return _run_fast_path(repo_root, run_id, args, config, profile)

    plan_ns = argparse.Namespace(run=run_id, dry_run=args.dry_run, model=args.model, profile=profile)
    rc = cmd_plan(plan_ns)
    if rc != 0:
        return rc

    meta = runstore.load_metadata(repo_root, run_id)
    if meta.get("executor") == "HUMAN_REQUIRED":
        _print("HUMAN_REQUIRED のためここで停止します。")
        return 2

    if args.stop_after_plan:
        _print(f"--stop-after-plan のため停止します。続きは `agent-flow implement --run {run_id}` から。")
        return 0

    # A HIGH static-risk request always faces a human before code is written,
    # even under --auto: the categories that produce HIGH are exactly the ones
    # where a local test run cannot be the only safety net.
    if mode == "high_gate":
        _print("preflightがHIGHと判定しました。--auto指定でも実装前に確認が必要です。")
        _print(f"  詳細: {_run_dir_rel(run_id)}/preflight.md")
        if not sys.stdin.isatty():
            _print("非対話環境のため停止します。内容を確認後、`agent-flow implement --run "
                   f"{run_id}` で個別に再開してください。")
            return 0
        answer = input("HIGH risk と判定されています。実装へ進みますか？ [y/N] ").strip().lower()
        if answer != "y":
            _print("中断しました。")
            return 0
        runstore.bump_metric(repo_root, run_id, "human_approval_count")
    elif not args.auto:
        if not sys.stdin.isatty():
            _print("非対話環境で --auto が指定されていません。安全のため停止します。")
            _print(f"確認後 `agent-flow implement --run {run_id}` から再開してください。")
            return 0
        _print(f"推奨executor: {meta.get('executor')}")
        answer = input("実装へ進みますか？ [y/N] ").strip().lower()
        if answer != "y":
            _print("中断しました。")
            return 0
        runstore.bump_metric(repo_root, run_id, "human_approval_count")

    implement_ns = argparse.Namespace(
        run=run_id, dry_run=args.dry_run, model=args.model, profile=profile,
        no_codex=args.no_codex, claude_only=claude_only,
    )
    rc = cmd_implement(implement_ns)
    # v0.12: see the matching comment in _run_fast_path -- a fallback
    # target is retried once, without the original run's --no-codex/
    # --claude-only forcing, since a real capacity failure just occurred
    # on the provider that forcing pointed at.
    if rc == PROVIDER_FALLBACK_EXIT_CODE:
        rc = cmd_implement(argparse.Namespace(
            run=run_id, dry_run=args.dry_run, model=args.model, profile=profile,
            no_codex=False, claude_only=False,
        ))
    if rc != 0:
        return rc

    rc = _auto_fix_loop(repo_root, run_id, args, config, profile)
    if rc != 0:
        return rc

    report_ns = argparse.Namespace(run=run_id)
    return cmd_report(report_ns)


FAILED_EXIT_CODE = 5
FAST_PATH_REFUSED_EXIT_CODE = 6
ESCALATION_EXIT_CODE = 7
PAUSED_EXIT_CODE = 8
PROVIDER_FALLBACK_EXIT_CODE = 9
SESSION_PAUSED_EXIT_CODE = 10
SESSION_DEADLINE_EXIT_CODE = 11
SESSION_FINALIZING_EXIT_CODE = 12
PILOT_BLOCKED_EXIT_CODE = 13  # Codex-only Pilot (v0.1): refused rather than falling back to Claude
SESSION_WAITING_EXIT_CODE = 14  # Deadline-Aware Unattended Run (v0.1): session is WAITING_FOR_CAPACITY


def _codex_health_block(repo_root: str, run_id: str, prompt_path: str) -> bool:
    """v1.3: returns True (and records why) when Codex is present on PATH
    but definitively broken locally, so the caller must not invoke it.

    Only MISCONFIGURED blocks here -- a missing CLI is already handled by
    the caller's own is_available() branch, and UNKNOWN (the normal state
    for a healthy-looking install) never blocks: an unproven provider is
    not a failed one. Deliberately does not fall back to Claude and does
    not touch the provider's configuration; it reports and stops."""
    health = provider_health.health_map().get("codex")
    if health is None or health.status != provider_health.MISCONFIGURED:
        return False

    advisory_lines = "\n".join(f"- {a}" for a in health.advisories) or "- （具体的な対処提案はありません）"
    post = (
        f"# Post-implement\n\n実行者: CODEX（未実行）\n\n"
        f"## PROVIDER_HEALTH: {health.status}\n\n"
        f"{health.reason}\n\n"
        f"`codex` CLIは存在しますが、この状態では呼び出しても失敗するため実行していません。\n"
        f"AI呼び出しは行っていません（コストは発生していません）。\n\n"
        f"### 人間による対処が必要です\n\n{advisory_lines}\n\n"
        f"agent-flowは設定の自動書き換え・model変更・CLIのアップグレードを行いません。\n"
        f"Claudeへの自動fallbackも行いません（LOW riskタスクのClaude呼び出し0件方針を維持するため）。\n\n"
        f"手動で実行する場合はこのファイルをCodexへ渡してください: `{prompt_path}`\n"
    )
    runstore.write_run_file(repo_root, run_id, "post_codex.md", post)
    runstore.update_metadata(
        repo_root, run_id,
        codex_provider_health=health.status,
        codex_provider_health_reason=health.reason,
    )
    _print(f"[PROVIDER_HEALTH] codex: {health.status} -- {health.reason}")
    _print("codexを呼び出さずに停止しました。自動修復・自動fallbackは行いません。")
    return True


def _resolve_provider_with_rebalance(risk: str, config: dict):
    """v1 Reset-Aware Resource Rebalance: the single place both mode
    selection (_resolve_run_mode) and provider selection (_run_fast_path)
    go through, so they always agree on the same effective provider.

    Wraps routing.select_executor() -- unchanged, still the "normal"
    decision -- with resource_rebalance.rebalance(), which only ever
    overrides it for MEDIUM risk when the normally-chosen provider's
    alternate has HIGH reset pressure (see resource_rebalance.py for why
    LOW/HIGH risk are never touched). Returns (decision, rebalance_result);
    the effective provider to use is rebalance_result.selected_provider.

    v1.3: the real provider-health map is passed in, so a reset-pressure
    reroute can never send work to a definitively broken provider. Health
    only ever suppresses a reroute here -- the risk-based routing decision
    itself (LOW->codex, HIGH->claude) is untouched by it.
    """
    decision = routing.select_executor(risk, config)
    rebalance_result = resource_rebalance.rebalance(
        decision, config, health=provider_health.health_map(),
    )
    return decision, rebalance_result


def _resolve_run_mode(repo_root: str, run_id: str, args: argparse.Namespace, config: dict) -> str:
    """Decide between "fast", "baseline" and "high_gate".

    Safety property worth stating plainly: `--mode fast` cannot *grant* the
    fast path. It can only express a preference that is honoured when static
    preflight already said LOW. A flag may narrow what runs automatically;
    it may never widen it.
    """
    meta = runstore.load_metadata(repo_root, run_id)
    risk = meta.get("preflight_risk")
    setting = (config.get("workflow", {}) or {}).get("fast_path", "off")
    explicit = getattr(args, "mode", None)

    if explicit == "baseline":
        return "high_gate" if risk == preflight.RISK_HIGH else "baseline"
    if explicit == "fast":
        if risk != preflight.RISK_LOW:
            raise SystemExit(
                f"--mode fast は preflight が LOW のときのみ使用できます（現在: {risk}）。\n"
                f"  詳細: {_run_dir_rel(run_id)}/preflight.md"
            )
        return "fast"
    if risk == preflight.RISK_HIGH:
        return "high_gate"
    if risk == preflight.RISK_LOW and setting in ("auto", "force"):
        return "fast"
    # v0.11 Codex-first routing: a MEDIUM request also takes the routed
    # (planner-skipping) path when static risk + budget_hint policy says
    # codex should handle it -- the Claude planner call that previously
    # decided "which executor" for every MEDIUM request is exactly what
    # this reuses "fast" (now "routed path") to avoid. If policy instead
    # says claude for this MEDIUM request, mode stays "baseline" (the
    # existing Claude planner + implement + QA pipeline, unchanged).
    if risk == preflight.RISK_MEDIUM and setting in ("auto", "force"):
        _decision, rebalance_result = _resolve_provider_with_rebalance(risk, config)
        if rebalance_result.selected_provider == routing.PROVIDER_CODEX:
            return "fast"
    return "baseline"


def _run_fast_path(
    repo_root: str, run_id: str, args: argparse.Namespace, config: dict, profile: Optional[str],
) -> int:
    """Request -> implement -> test -> report, with no planner and no AI QA.

    Implementation still goes through cmd_implement, so every stop condition
    it enforces (lock, idle/active drift, reverted changes, test failure)
    applies unchanged. Nothing about the safety envelope is re-implemented
    here -- only the phases around it are skipped.

    v0.11: this is also the routed (Codex-first) path for MEDIUM risk, not
    only LOW -- see routing.py and _resolve_run_mode(). Which provider does
    the implement step is decided once here, deterministically, and is
    never a Claude call itself (that was the whole problem this replaces:
    a Claude planner call previously decided "CLAUDE or CODEX" for every
    non-fast-path request).
    """
    run_dir_rel = _run_dir_rel(run_id)

    # Re-evaluate rather than trusting the recorded verdict: metadata could
    # have been edited, or the config could have changed since `new`.
    req = packet.parse_request_packet(runstore.read_run_file(repo_root, run_id, "request_original.md") or "")
    pf = preflight.evaluate(req, repo_root=repo_root, config=config)
    if pf.risk == preflight.RISK_HIGH:
        return _fast_fallback_to_baseline(
            repo_root, run_id, args, config, profile,
            reason=f"preflight_reevaluated_{pf.risk}",
        )

    decision, rebalance_result = _resolve_provider_with_rebalance(pf.risk, config)
    # An explicit --claude-only/--claude/--no-codex always wins over the
    # routing policy -- a human (or an orchestrating agent) asking for
    # Claude by name is a narrowing of automation, which existing flags
    # are already documented to be allowed to do (see _resolve_executor's
    # docstring: "a flag may narrow what runs automatically; it may never
    # widen it").
    forced_claude = bool(getattr(args, "claude_only", False) or getattr(args, "claude", False) or getattr(args, "no_codex", False))
    provider = routing.PROVIDER_CLAUDE if forced_claude else rebalance_result.selected_provider

    if pf.risk == preflight.RISK_MEDIUM and provider != routing.PROVIDER_CODEX:
        return _fast_fallback_to_baseline(
            repo_root, run_id, args, config, profile,
            reason=f"preflight_reevaluated_{pf.risk}_routed_to_{provider}",
        )

    if forced_claude:
        selection_reason = "CLI override (--claude-only/--claude/--no-codex)"
    elif rebalance_result.applied:
        selection_reason = rebalance_result.reason
    else:
        selection_reason = decision.reason

    runstore.update_metadata(
        repo_root, run_id, mode="fast", executor=provider.upper(),
        executor_matched_via="static_preflight_routing" if not forced_claude else "static_preflight_routing_forced_claude",
        fast_path=True, fast_path_fallback=False,
        selected_provider=provider, selection_reason=selection_reason,
        risk_level=pf.risk,
        budget_hint_claude=decision.claude_budget_hint, budget_hint_codex=decision.codex_budget_hint,
        # v1 Reset-Aware Resource Rebalance decision trail (see
        # resource_rebalance.py). normal_provider is what routing.py alone
        # would have picked; selected_provider above is what actually ran
        # (which also reflects a forced-claude override, if any).
        normal_provider=rebalance_result.normal_provider,
        rebalance_applied=rebalance_result.applied,
        rebalance_reason=rebalance_result.reason,
        reset_pressure={k: v.to_dict() for k, v in rebalance_result.pressures.items()},
        provider_capacity_hint=rebalance_result.pressures[rebalance_result.selected_provider].capacity_hint,
    )
    runstore.mark_step(repo_root, run_id, "plan", "skipped_fast_path")
    _print(f"preflight: {pf.risk} → routed path（planner/QAを省略、executor={provider.upper()}）。詳細: {run_dir_rel}/preflight.md")

    implement_ns = argparse.Namespace(
        run=run_id, dry_run=args.dry_run, model=args.model, profile=profile,
        no_codex=(provider == routing.PROVIDER_CLAUDE), claude_only=(provider == routing.PROVIDER_CLAUDE),
    )
    rc = cmd_implement(implement_ns)

    # v0.12: a PROVIDER_FALLBACK_EXIT_CODE means _apply_provider_failure_decision
    # already updated meta["executor"] to the other provider and recorded
    # why -- retry cmd_implement exactly once, this time without forcing
    # no_codex/claude_only (those reflected the *original* routing choice,
    # not the fallback target), so it picks up the new executor naturally.
    # provider_fallback.decide()'s own MAX_FALLBACKS_PER_RUN already
    # guarantees a second capacity failure here becomes PAUSE, not another
    # FALLBACK -- this loop can never spin.
    if rc == PROVIDER_FALLBACK_EXIT_CODE:
        retry_ns = argparse.Namespace(
            run=run_id, dry_run=args.dry_run, model=args.model, profile=profile,
            no_codex=False, claude_only=False,
        )
        rc = cmd_implement(retry_ns)

    # Anything that is not a clean success is a stop, not a retry: these exit
    # codes mean the working tree or another process is in a state where
    # re-driving an AI would be unsafe or pointless.
    if rc != 0:
        if rc == PAUSED_EXIT_CODE:
            _print("fast pathがPAUSEDになりました。")
        else:
            _print(f"fast pathのimplementが成功しませんでした（exit={rc}）。fallbackせず停止します。")
        return rc

    meta = runstore.load_metadata(repo_root, run_id)

    post = runstore.read_run_file(repo_root, run_id, "post_codex.md") or ""
    if "仕様確認が必要" in post:
        return _fast_fallback_to_baseline(
            repo_root, run_id, args, config, profile, reason="spec_question_raised_by_implementer",
        )

    if not args.dry_run and gitutil.diff_stat(repo_root).strip() == "" and not _has_new_untracked(repo_root, run_id, meta):
        policy = (config.get("workflow", {}) or {}).get("fast_path_on_no_change", "fallback")
        if policy == "fallback":
            return _fast_fallback_to_baseline(
                repo_root, run_id, args, config, profile, reason="no_change_produced",
            )
        _print("fast pathで変更が生成されませんでした（fast_path_on_no_change=stop）。")
        return FAILED_EXIT_CODE

    counts = meta.get("tests_after_implement_counts")
    if counts and counts.get("failed_bool"):
        policy = (config.get("workflow", {}) or {}).get("fast_path_on_test_failure", "stop")
        if policy == "fallback_to_qa":
            _print("fast pathでテストが失敗しました。QAによる自動修正へフォールバックします。")
            runstore.update_metadata(repo_root, run_id, fast_path_fallback=True,
                                     fast_path_fallback_reason="test_failure_to_qa")
            runstore.bump_metric(repo_root, run_id, "fast_path_fallback_count")
            rc = _auto_fix_loop(repo_root, run_id, args, config, profile)
            if rc != 0:
                return rc
            return cmd_report(argparse.Namespace(run=run_id))
        _print("fast pathでテストが失敗しました（fast_path_on_test_failure=stop）。")
        _write_failed_report(repo_root, run_id, config, meta, 0)
        return FAILED_EXIT_CODE

    runstore.mark_step(repo_root, run_id, "qa", "skipped_fast_path")
    return cmd_report(argparse.Namespace(run=run_id))


def _has_new_untracked(repo_root: str, run_id: str, meta: dict) -> bool:
    """Whether implement added untracked files beyond what existed at run
    start. A new file is a real change even when `git diff --stat` (tracked
    only) is empty."""
    baseline_paths = set()
    for line in (meta.get("baseline_status_short") or "").splitlines():
        if line.strip():
            baseline_paths.add(line[3:].strip())
    current = gitutil.status_paths(repo_root)
    run_dir_prefix = _run_dir_rel(run_id)
    new_paths = {p for p in current - baseline_paths if not p.startswith(run_dir_prefix) and p != "docs/"}
    return bool(new_paths)


def _fast_fallback_to_baseline(
    repo_root: str, run_id: str, args: argparse.Namespace, config: dict,
    profile: Optional[str], *, reason: str,
) -> int:
    """Hand the run back to the full workflow, starting from the planner.

    A run that took this path is neither a clean A nor a clean B result; the
    `fast_path_fallback` flag exists so comparisons can separate it out
    rather than quietly averaging a hybrid into one of the arms.

    `escalation_reason` duplicates `fast_path_fallback_reason` under the
    name v0.11's routing metadata convention uses (selected_provider/
    selection_reason/risk_level/budget_hint_*/escalation_reason) -- kept
    as an intentional alias rather than a rename so nothing that already
    reads fast_path_fallback_reason needs to change.

    Codex-only Pilot (v0.1): this is the ONE place every "fast path
    cannot continue" case (HIGH risk on re-evaluation, MEDIUM routed to
    Claude, a spec question raised mid-implement) already funnels
    through, and it is exactly the place that would otherwise call
    Claude (cmd_plan, then cmd_implement(claude_only=True) below). When
    pilot.claude_disabled is set, refuse here instead -- never fall
    back to Claude, never silently downgrade the task. This is the
    structural half of Pilot's "Claude calls = 0" guarantee; the other
    half is cmd_pilot_run never calling cmd_plan at all.
    """
    if pilot.is_claude_disabled(config):
        runstore.update_metadata(
            repo_root, run_id, fast_path_fallback=True, fast_path_fallback_reason=reason,
            pilot_blocked=True, pilot_blocked_reason=reason, mode="pilot_blocked",
        )
        runstore.mark_step(repo_root, run_id, "fast_path", "pilot_blocked", reason=reason)
        _print(f"Pilotモード（Claude無効）のため、Claudeへのfallbackを行わず停止します（理由: {reason}）。")
        _print("このtaskはCodex-only Pilotでは自動実行できません。Claudeを利用できる環境で人間が確認・"
               "対応してください（`agent-flow implement --claude-only` 等）。")
        return PILOT_BLOCKED_EXIT_CODE

    runstore.update_metadata(
        repo_root, run_id, fast_path_fallback=True, fast_path_fallback_reason=reason,
        escalation_reason=reason, mode="fast_fallback",
    )
    runstore.bump_metric(repo_root, run_id, "fast_path_fallback_count")
    runstore.mark_step(repo_root, run_id, "fast_path", "fallback", reason=reason)
    _print(f"fast pathからbaseline workflowへフォールバックします（理由: {reason}）")

    rc = cmd_plan(argparse.Namespace(run=run_id, dry_run=args.dry_run, model=args.model, profile=profile))
    if rc != 0:
        return rc
    meta = runstore.load_metadata(repo_root, run_id)
    if meta.get("executor") == "HUMAN_REQUIRED":
        _print("HUMAN_REQUIRED のためここで停止します。")
        return 2

    rc = cmd_implement(argparse.Namespace(
        run=run_id, dry_run=args.dry_run, model=args.model, profile=profile,
        no_codex=args.no_codex, claude_only=True,
    ))
    if rc != 0:
        return rc
    rc = _auto_fix_loop(repo_root, run_id, args, config, profile)
    if rc != 0:
        return rc
    return cmd_report(argparse.Namespace(run=run_id))


def _auto_fix_loop(
    repo_root: str, run_id: str, args: argparse.Namespace, config: dict,
    profile: Optional[str], *, start_round: int = 1,
) -> int:
    """QA, then re-QA while tests still fail, up to max_auto_fix_rounds.

    Shared by the normal pipeline and by the fast path's fallback so both
    behave identically; the behaviour here is unchanged from when it was
    inline in cmd_run (AutoFixLoopTests pins that)."""
    max_rounds = max(1, int(config.get("workflow", {}).get("max_auto_fix_rounds", 3)))
    round_num = start_round
    while True:
        qa_ns = argparse.Namespace(run=run_id, dry_run=args.dry_run, model=args.model, profile=profile)
        qa_ns.qa_round = round_num
        rc = cmd_qa(qa_ns)
        if rc != 0:
            return rc
        meta = runstore.load_metadata(repo_root, run_id)
        counts = meta.get("tests_after_qa_counts")
        if args.dry_run or not counts or not counts.get("failed_bool", False):
            return 0

        # Opus escalation eligibility (v0.5) no longer depends on initial
        # static risk -- LOW/MEDIUM/HIGH are all considered equally here.
        # escalation.check_preconditions() (called inside evaluate()) is
        # what actually gates it: design must be confirmed, no
        # HUMAN_REQUIRED/EXTERNAL_CHANGE/REVERTED_CHANGES, no canonical
        # conflict signal. Checked every round so a Sonnet self-report
        # (C3-C6) can fire before max_sonnet_fix_rounds is reached.
        qa_suffix = "" if round_num == 1 else f"_{round_num:03d}"
        qa_text = runstore.read_run_file(repo_root, run_id, f"claude_qa{qa_suffix}.md") or ""
        req = packet.parse_request_packet(runstore.read_run_file(repo_root, run_id, "request_original.md") or "")
        decision = escalation.evaluate(
            meta, config, sonnet_attempts=round_num, test_counts=counts,
            sonnet_report_text=qa_text, req=req, preflight_signals=meta.get("preflight_signals"),
        )
        if decision.candidate:
            _write_escalation_ready(repo_root, run_id, config, meta, decision, round_num, counts)
            return ESCALATION_EXIT_CODE

        if round_num >= max_rounds:
            _print(f"自動修正の上限（{max_rounds}回）に達してもテストが失敗しています。FAILEDとして停止します。")
            _write_failed_report(repo_root, run_id, config, meta, round_num)
            return FAILED_EXIT_CODE
        failed_desc = counts.get("failed") if counts.get("failed") is not None else f"exit_code={counts.get('exit_code')}"
        _print(f"テストが失敗しています（{failed_desc}）。自動修正ラウンド {round_num + 1} へ進みます。")
        round_num += 1


def _model_audit_note(repo_root: str, run_id: str, meta: dict) -> Optional[str]:
    """Short model-status block for the ChatGPT Review Packet -- only
    returns something when there's actually a problem to flag (MIXED_USAGE,
    MODEL_MISMATCH, or a MODEL_POLICY_DRIFT). The common, all-clear case
    (CONSISTENT or UNVERIFIED, no drift) returns None so packets stay as
    terse as they were before v0.4 -- "通常は冗長にしない" per spec."""
    records = (meta.get("metrics", {}) or {}).get("token_usage_by_call") or []
    worst_role, worst_record, worst_status = None, None, None
    for record in records:
        requested = record.get("requested_model")
        actual = record.get("actual_models") or record.get("models")
        classification = model_audit.classify_usage(requested, actual)
        status = classification["status"]
        if status in (model_audit.STATUS_MIXED_USAGE, model_audit.STATUS_MODEL_MISMATCH):
            if worst_status is None or model_audit.SEVERITY[status] > model_audit.SEVERITY[worst_status]:
                worst_role, worst_record, worst_status = record.get("role"), record, status

    lines: list[str] = []
    if worst_status:
        actual = worst_record.get("actual_models") or worst_record.get("models") or []
        lines.append("model:")
        lines.append(f"requested: {worst_record.get('requested_model')}")
        lines.append("observed:")
        lines += [f"- {m}" for m in actual]
        lines.append(f"status: {worst_status}")
        if worst_role:
            lines.append(f"role: {worst_role}")

    drift = meta.get("model_policy_drift")
    if drift:
        if lines:
            lines.append("")
        lines.append("status: MODEL_POLICY_DRIFT")
        lines.append(f"locked: default={drift.get('locked_default')} escalation={drift.get('locked_escalation')}")
        lines.append(f"current_config: default={drift.get('current_default')} escalation={drift.get('current_escalation')}")
        lines.append(f"action: {drift.get('action')}")

    return "\n".join(lines) if lines else None


def _write_failed_report(repo_root: str, run_id: str, config: dict, meta: dict, rounds_used: int) -> None:
    run_dir_rel = _run_dir_rel(run_id)
    counts = meta.get("tests_after_qa_counts") or {}
    review = packet.render_review_packet(
        run_id=run_id, status="FAILED",
        request_title=meta.get("request_title") or meta.get("request", ""),
        implemented=["自動修正を試行したが未解決"],
        tests_command=config["commands"]["test"],
        tests_passed=counts.get("passed"), tests_failed=counts.get("failed"),
        tests_note=f"{rounds_used}回の自動修正ラウンド後も失敗",
        qa=[f"{run_dir_rel}/tests.log と claude_qa*.md を参照"],
        changed=[], remaining=["テスト失敗の原因調査"],
        design_questions=[], regressions=["tests.log参照"],
        recommended_next=["人間による原因調査、または仕様確認が必要か判断"],
        model_note=_model_audit_note(repo_root, run_id, meta),
    )
    runstore.archive_if_changed(repo_root, run_id, "chatgpt_review_packet.md", review)
    runstore.write_run_file(repo_root, run_id, "chatgpt_review_packet.md", review)
    runstore.update_metadata(repo_root, run_id, failed=True, failed_after_rounds=rounds_used)
    runstore.mark_step(repo_root, run_id, "qa", "failed_max_rounds")


def _write_model_transition_packet(
    repo_root: str, run_id: str, *, from_model: str, to_model: str, reason: str,
    req, current_state: str, changed_files: list[str], relevant_files: list[str],
    relevant_functions: list[str], current_diff_summary: str, failing_tests: list[str],
    tests_passing: str, previous_agent_findings: str, canonical_rules: list[str],
    open_implementation_problem: str, invocation_mode: str = "planned",
) -> str:
    """Writes model_transition_packet.md and records context-accounting
    metrics for it (transition_count, byte/char size, which files were
    actually handed over, full_context_reused=false). This is the only
    thing the *next* model's invocation is meant to receive as context --
    see docs/AGENT_FLOW.md's Context Transition section for why."""
    text = packet.render_model_transition_packet(
        run_id=run_id, from_model=from_model, to_model=to_model, reason=reason,
        goal=req.goal or "", confirmed_requirements=req.requirements or [],
        do_not_change=req.do_not_change or [], current_state=current_state,
        changed_files=changed_files, relevant_files=relevant_files,
        relevant_functions=relevant_functions, current_diff_summary=current_diff_summary,
        failing_tests=failing_tests, tests_passing=tests_passing,
        previous_agent_findings=previous_agent_findings, canonical_rules=canonical_rules,
        open_implementation_problem=open_implementation_problem,
    )
    runstore.write_run_file(repo_root, run_id, "model_transition_packet.md", text)
    context_files = ["model_transition_packet.md"]
    transition_record = {
        "from_model": from_model,
        "to_model": to_model,
        # "planned" (ESCALATION_READY, not executed yet) or "fresh" (v0.6:
        # --execute actually made a brand-new, independent AI invocation
        # for to_model -- never a continuation of from_model's session).
        "invocation_mode": invocation_mode,
        "context_policy": "compressed",
        "packet_bytes": len(text.encode("utf-8")),
        "packet_chars": len(text),
        "context_files": context_files,
        # Structural guarantee, not a measurement: this codebase has no
        # code path that forwards a prior conversation wholesale to a new
        # model. See render_model_transition_packet()'s docstring.
        "full_context_reused": False,
    }
    runstore.append_metric_record(repo_root, run_id, "model_transitions", transition_record)
    runstore.bump_metric(repo_root, run_id, "transition_count")
    return text


def _write_escalation_result_report(
    repo_root: str, run_id: str, config: dict, meta: dict, target_model: str,
    *, ok: bool, counts: Optional[dict],
) -> None:
    """ESCALATION_RESOLVED / ESCALATION_FAILED outcome packet, written after
    `agent-flow escalate --execute` has actually run Opus (and, if Opus
    didn't error, re-run the configured tests)."""
    row = metrics_mod.collect_run(repo_root, run_id)
    status = "ESCALATION_RESOLVED" if ok else "ESCALATION_FAILED"
    if ok:
        result_summary = f"Opusによる修正後、テストが成功しました（{row.get('total_cost_usd')}ドル）。"
    elif counts is None:
        result_summary = "Opus呼び出し自体が失敗しました（ログ参照）。"
    else:
        failed_desc = counts.get("failed") if counts.get("failed") is not None else f"exit_code={counts.get('exit_code')}"
        result_summary = f"Opusによる修正後もテストが失敗しています（{failed_desc}）。"

    observed = row.get("observed_models")
    observed_list = observed.split(",") if isinstance(observed, str) and observed and observed != metrics_mod.UNKNOWN else []
    review = packet.render_escalation_result_review_packet(
        run_id=run_id, request_title=meta.get("request_title") or meta.get("request", ""),
        status=status, sonnet_attempts=(meta.get("escalation") or {}).get("sonnet_attempts", 0),
        sonnet_cost=row.get("sonnet_cost_usd"), opus_calls=row.get("opus_calls") if isinstance(row.get("opus_calls"), int) else 0,
        opus_requested=target_model, opus_observed=observed_list, opus_cost=row.get("opus_cost_usd"),
        tests_passed=counts.get("passed") if counts else None, tests_failed=counts.get("failed") if counts else None,
        result_summary=result_summary,
        # v0.6.1: kept separate from opus_cost above -- see
        # packet.PACKET_SIZE_VS_USAGE_NOTE.
        opus_input_tokens=row.get("opus_input_tokens"), opus_output_tokens=row.get("opus_output_tokens"),
        opus_cache_read_input_tokens=row.get("opus_cache_read_input_tokens"),
        opus_cache_creation_input_tokens=row.get("opus_cache_creation_input_tokens"),
        transition_packet_bytes=row.get("transition_packet_bytes"),
        transition_packet_chars=row.get("transition_packet_chars"),
    )
    runstore.archive_if_changed(repo_root, run_id, "chatgpt_review_packet.md", review)
    runstore.write_run_file(repo_root, run_id, "chatgpt_review_packet.md", review)


RECONCILE_PHASE = "reconcile"


def _reconcile_finish(
    repo_root: str, run_id: str, *, start_time: str, result: str, tests_summary: str = "(not run)",
) -> None:
    """v0.6.2: always records the same bookkeeping regardless of which
    branch of cmd_reconcile exits, so "reconcile made no AI call" is an
    auditable fact on every attempt (additional_ai_calls/additional_ai_cost
    are always exactly 0, never merely absent on the paths that don't set
    them) rather than something only true on the success path."""
    runstore.bump_metric(repo_root, run_id, "reconcile_count")
    runstore.set_metric(repo_root, run_id, "reconcile_tests", tests_summary)
    runstore.set_metric(repo_root, run_id, "reconcile_result", result)
    runstore.set_metric(
        repo_root, run_id, "reconcile_elapsed",
        _seconds_between(start_time, time.strftime("%Y-%m-%dT%H:%M:%S%z")),
    )
    runstore.set_metric(repo_root, run_id, "additional_ai_calls", 0)
    runstore.set_metric(repo_root, run_id, "additional_ai_cost", 0)


def cmd_reconcile(args: argparse.Namespace) -> int:
    """v0.6.2: finalize a run whose AI invocation already succeeded (and,
    typically, whose post-invocation tests already passed) but which ended
    up stuck at a non-final status for a since-resolved or otherwise
    transient reason -- most concretely, the real 2026-09-12 run whose
    Opus fix was correct but whose finalization step hit
    EXTERNAL_CHANGE_DETECTED from an untracked __pycache__ artifact (a
    false positive fixed at the classification level by v0.6.1, but this
    run had already halted under the old rules before that fix existed).

    Calls NO AI whatsoever: re-fingerprints the working tree, re-runs the
    configured tests, and re-checks the conditions that were true when the
    AI invocation completed. Never increments any AI-invocation, token, or
    cost metric (additional_ai_calls/additional_ai_cost are always
    recorded as exactly 0 -- see _reconcile_finish).

    What "re-verify request/do_not_change/safety" means here, concretely:
    those cannot be re-verified *semantically* without calling an AI,
    which this command must never do -- so reconcile does not attempt
    that. What it verifies mechanically is that nothing has changed in
    this working tree since the moment the AI invocation finished (the
    halt_snapshot.json comparison below, written by
    _handle_external_change at halt time). If that holds, whatever was
    already reviewed and accepted as the AI's output at halt time is
    exactly what is being finalized now -- there is no new content that
    could have newly violated do_not_change or the original request.
    """
    repo_root = find_repo_root()
    run_id = args.run_id
    if not os.path.isdir(runstore.run_dir(repo_root, run_id)):
        raise SystemExit(f"runが見つかりません: {run_id}")
    meta = runstore.load_metadata(repo_root, run_id)
    config = _load_config(repo_root)
    run_dir_rel = _run_dir_rel(run_id)
    start_time = time.strftime("%Y-%m-%dT%H:%M:%S%z")

    # HUMAN_REQUIRED and REVERTED_CHANGES are never silently resolved by
    # reconcile -- both need a human, not a mechanical re-verification.
    # The run's *own* external_change_detected flag from the halt this
    # command exists to resolve is deliberately NOT treated as a standing
    # exclusion here (unlike escalation.is_excluded, which would refuse
    # every run this command is meant to help) -- it is exactly the stale
    # state reconcile re-evaluates below via halt_snapshot.json.
    if meta.get("halted_human_required") or meta.get("executor") == "HUMAN_REQUIRED":
        raise SystemExit(f"{run_id} はHUMAN_REQUIREDです。reconcileでは解決できません（人間の判断が必要です）。")
    if meta.get("reverted_changes_detected"):
        raise SystemExit(f"{run_id} はREVERTED_CHANGES_DETECTEDです。reconcileでは解決できません（人間の判断が必要です）。")

    esc = meta.get("escalation") or {}
    if not esc.get("executed"):
        raise SystemExit(
            f"{run_id} はOpus escalationがまだ実行されていません（escalation.executed=false）。"
            "reconcileはAI呼び出しが既に完了しているrunの再検証専用です。"
        )
    if meta.get("final_status") in ("ESCALATION_RESOLVED", "ESCALATION_FAILED"):
        _print(f"{run_id} は既に確定しています（final_status={meta.get('final_status')}）。reconcileは不要です。")
        return 0

    # 1. Has anything changed since the AI invocation actually finished?
    #    Compared against halt_snapshot.json, NOT the stale pre-AI-call
    #    baseline -- the latter would wrongly flag the AI's own
    #    already-reviewed edit (e.g. calc.py's fix) as drift.
    halt_snapshot_raw = runstore.read_run_file(repo_root, run_id, "halt_snapshot.json")
    reference = (
        json.loads(halt_snapshot_raw) if halt_snapshot_raw
        else runstore.load_latest_baseline_snapshot(repo_root, run_id)
    )
    if reference is not None:
        now_snapshot = _snapshot(repo_root, run_id)
        drift = fingerprint.diff_snapshots(reference, now_snapshot, transient_patterns=_transient_patterns(config))
        _note_transient_artifacts(repo_root, run_id, drift)
        if not drift.is_clean:
            _reconcile_finish(repo_root, run_id, start_time=start_time, result="REJECTED_EXTERNAL_CHANGE")
            return _handle_external_change(
                repo_root, run_id, config, meta, RECONCILE_PHASE, drift, moment="idle", resume_command="reconcile",
            )

    # 2. Re-run the configured tests now -- never trust old cached counts
    #    alone; the point of reconcile is an independent, fresh check.
    tests_log_path = runstore.run_path(repo_root, run_id, "tests.log")
    with open(tests_log_path, "a", encoding="utf-8") as f:
        f.write(f"\n\n=== {config['commands']['test']} (reconcile, {time.strftime('%Y-%m-%dT%H:%M:%S%z')}) ===\n")
    summary, combined, counts, test_drift = _run_tests_with_drift_guard(repo_root, run_id, config, tests_log_path + ".tmp")
    with open(tests_log_path, "a", encoding="utf-8") as f:
        f.write(combined + f"\n\nsummary: {summary}\n")
    os.remove(tests_log_path + ".tmp")
    runstore.bump_metric(repo_root, run_id, "test_invocation_count")
    _record_test_attempt(repo_root, run_id, counts)
    _maybe_preprocess_failed_test_log(repo_root, run_id, config, counts)

    if not test_drift.is_clean:
        _reconcile_finish(repo_root, run_id, start_time=start_time, result="REJECTED_EXTERNAL_CHANGE", tests_summary=summary)
        return _handle_external_change(
            repo_root, run_id, config, meta, RECONCILE_PHASE, test_drift, moment="during", resume_command="reconcile",
        )

    ok = bool(counts) and not counts.get("failed_bool")
    if not ok:
        _reconcile_finish(repo_root, run_id, start_time=start_time, result="REJECTED_TESTS_FAILED", tests_summary=summary)
        _print(f"reconcile拒否: 現在のテストが失敗しています（{summary}）。AIは再実行しません。")
        _print(f"詳細: {run_dir_rel}/tests.log")
        return 1

    _reconcile_finish(repo_root, run_id, start_time=start_time, result="ESCALATION_RESOLVED", tests_summary=summary)
    runstore.update_metadata(
        repo_root, run_id, final_status="ESCALATION_RESOLVED",
        tests_after_reconcile=summary, tests_after_reconcile_counts=counts,
        external_change_detected=False, external_change_reconciled=True,
    )
    runstore.mark_step(repo_root, run_id, RECONCILE_PHASE, "resolved")
    target_model = esc.get("to_model") or (meta.get("model_policy") or {}).get("escalation", "opus")
    meta_for_report = runstore.load_metadata(repo_root, run_id)
    _write_escalation_result_report(repo_root, run_id, config, meta_for_report, target_model, ok=True, counts=counts)
    _print(f"ESCALATION_RESOLVED: reconcileにより確定しました（AI呼び出しなし）。テスト {summary}")
    return 0


# ---------------------------------------------------------------------------
# Sustained Throughput Benchmark (v0.7) -- see docs/AGENT_FLOW.md.
# Nothing below calls any AI. It only imports already-recorded run data as
# benchmark.TaskResult records (JSON files under docs/benchmark/<strategy>/)
# and aggregates/simulates over them.
# ---------------------------------------------------------------------------

BENCHMARK_DIRNAME = "benchmark"


def _benchmark_dir(repo_root: str, strategy_name: str) -> str:
    return os.path.join(repo_root, "docs", BENCHMARK_DIRNAME, strategy_name)


def _write_benchmark_record(repo_root: str, result: "benchmark.TaskResult") -> str:
    d = _benchmark_dir(repo_root, result.strategy_name)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, f"{result.task_id}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(result.to_dict(), f, ensure_ascii=False, indent=2, sort_keys=True)
    return path


def _load_benchmark_records(repo_root: str, strategy_name: str, *, source: Optional[str] = None) -> list:
    d = _benchmark_dir(repo_root, strategy_name)
    if not os.path.isdir(d):
        return []
    results = []
    for name in sorted(os.listdir(d)):
        if not name.endswith(".json"):
            continue
        with open(os.path.join(d, name), "r", encoding="utf-8") as f:
            data = json.load(f)
        r = benchmark.TaskResult.from_dict(data)
        if source is None or r.source == source:
            results.append(r)
    return results


def cmd_benchmark_strategies(args: argparse.Namespace) -> int:
    """Lists the configured strategies (.agent-flow.json's
    benchmark.strategies) -- calls no AI, makes no claim about which
    named model is actually available; confirm that via the claude/codex
    CLIs themselves before an actual experiment."""
    repo_root = find_repo_root()
    config = _load_config(repo_root)
    strategies = benchmark.load_strategies(config)
    if not strategies:
        _print("設定されたstrategyがありません（.agent-flow.jsonのbenchmark.strategiesを確認してください）。")
        return 0
    for name, s in strategies.items():
        _print(f"{name}: {s.label}  chain={' -> '.join(s.chain) or '(空)'}")
    _print(f"budgets_usd: {list(benchmark.load_budgets_usd(config))}")
    return 0


def cmd_benchmark_import(args: argparse.Namespace) -> int:
    """Converts an already-completed real agent-flow run into a
    source=measured benchmark record. Calls no AI; reads only what that
    run already recorded."""
    repo_root = find_repo_root()
    if not os.path.isdir(runstore.run_dir(repo_root, args.run_id)):
        raise SystemExit(f"runが見つかりません: {args.run_id}")
    result = benchmark.import_measured_run(
        repo_root, args.run_id, strategy_name=args.strategy, task_class=args.task_class,
        task_id=args.task_id, order=args.order,
        cache_status=args.cache_status or benchmark.UNKNOWN,
        environment=args.environment or benchmark.UNKNOWN,
        environment_id=args.environment_id or benchmark.UNKNOWN,
        execution_node=args.execution_node or benchmark.UNKNOWN,
        machine_id=args.machine_id or benchmark.UNKNOWN,
        cpu=args.cpu or benchmark.UNKNOWN,
        gpu=args.gpu or benchmark.UNKNOWN,
        vram=args.vram or benchmark.UNKNOWN,
        local_or_remote=args.local_or_remote or benchmark.UNKNOWN,
    )
    path = _write_benchmark_record(repo_root, result)
    _print(f"取り込み完了: {os.path.relpath(path, repo_root)}")
    _print(f"  source=measured success={result.success} total_cost_usd={result.total_cost_usd} attempts={len(result.attempts)}")
    return 0


def cmd_benchmark_report(args: argparse.Namespace) -> int:
    """Aggregates stored benchmark records for one strategy (and,
    mandatorily, exactly one source -- refuses to silently blend
    measured/fixture/simulated) and prints the headline metrics plus a
    budget-completion simulation for each configured/requested budget.
    Calls no AI."""
    repo_root = find_repo_root()
    config = _load_config(repo_root)
    results = _load_benchmark_records(repo_root, args.strategy, source=args.source)
    if not results:
        suffix = f" source={args.source}" if args.source else ""
        _print(f"strategy={args.strategy}{suffix} の記録がありません。")
        return 1
    if args.source is None:
        sources = {r.source for r in results}
        if len(sources) > 1:
            raise SystemExit(
                f"strategy={args.strategy} には複数のsourceが混在しています（{sorted(sources)}）。"
                "--source measured|fixture|simulated を指定してください（混在集計は行いません）。"
            )
    report = benchmark.aggregate_strategy(results)
    _print(f"strategy: {report.strategy_name} ({report.source})")
    _print(f"tasks: {report.tasks}")
    _print(f"successful: {report.successful}")
    _print(f"failed: {report.failed}")
    _print(f"total_cost_usd: {report.total_cost_usd}")
    _print(f"average_total_cost_per_successful_task: {report.average_total_cost_per_successful_task}")
    _print(f"successful_tasks_per_dollar: {report.successful_tasks_per_dollar}")
    _print(f"cost_stats(成功taskのtotal_cost_usd): {report.cost_stats}")
    _print(f"elapsed_stats(成功taskのtotal_elapsed_seconds): {report.elapsed_stats}")
    _print(f"human_interventions_per_successful_task: {report.human_interventions_per_successful_task}")
    _print(f"fallback_count: {report.fallback_count}")
    _print(f"escalation_count: {report.escalation_count}")
    _print(f"retry_fix_rounds: {report.retry_fix_rounds}")
    _print(f"expensive_model_calls: {report.expensive_model_calls}")
    _print(f"by_task_class: {report.by_task_class}")
    _print(report.sample_size_caveat)
    budgets = args.budget if args.budget else list(benchmark.load_budgets_usd(config))
    for b in budgets:
        sim = benchmark.simulate_budget_completions(results, float(b))
        _print(
            f"budget ${sim['budget_usd']}: completed_tasks={sim['completed_tasks']} "
            f"spent_usd={sim['spent_usd']} capped_by_unknown_cost={sim['capped_by_unknown_cost']}"
        )
    return 0


# ---------------------------------------------------------------------------
# Minimal Deterministic Context Reducer (v0.8) -- see docs/AGENT_FLOW.md.
# Read-only, calls no AI. Writes only into the target run's own directory.
# ---------------------------------------------------------------------------

def cmd_context_reduce(args: argparse.Namespace) -> int:
    """Runs the deterministic context reducer against an existing run's
    Request Packet and writes context_candidates.json + context_packet.md
    into that run's directory. Read-only: touches no project source file,
    runs no destructive git command, and calls no AI adapter (this
    command's code path never imports claude_adapter/codex_adapter)."""
    repo_root = find_repo_root()
    run_id = args.run_id
    if not os.path.isdir(runstore.run_dir(repo_root, run_id)):
        raise SystemExit(f"runが見つかりません: {run_id}")
    config = _load_config(repo_root)
    result = context_reducer.reduce_context(repo_root, run_id, config=config)

    runstore.write_run_file(
        repo_root, run_id, "context_candidates.json",
        json.dumps(result.to_dict(), ensure_ascii=False, indent=2, sort_keys=True),
    )
    runstore.write_run_file(repo_root, run_id, "context_packet.md", context_reducer.render_context_packet(result))

    run_dir_rel = _run_dir_rel(run_id)
    _print(f"confidence: {result.confidence} / selection_incomplete: {result.selection_incomplete}")
    _print(f"candidates: {len(result.candidates)}件（上限超過による除外 {len(result.excluded_by_limit)}件）")
    _print(f"書き出し: {run_dir_rel}/context_candidates.json, {run_dir_rel}/context_packet.md")
    return 0


# ---------------------------------------------------------------------------
# Optional Local Preprocessor (v0.8.5) -- see docs/AGENT_FLOW.md.
# Deterministic extraction always runs; the optional enhancement stage is
# a local/LAN-remote runtime (runtime_adapter.py), never a hosted cloud
# AI. Read-only w.r.t. project source; only reads the target run's own
# log file and writes into that run's own directory.
# ---------------------------------------------------------------------------

def cmd_preprocess_log(args: argparse.Namespace) -> int:
    """Runs the deterministic (+ optional local/remote enhancement, if
    configured and available) log preprocessor against an existing run's
    log file and writes preprocessed_log.json into that run's directory.
    Calls no Sonnet/Opus/Haiku/Codex adapter."""
    repo_root = find_repo_root()
    run_id = args.run_id
    if not os.path.isdir(runstore.run_dir(repo_root, run_id)):
        raise SystemExit(f"runが見つかりません: {run_id}")
    log_filename = args.file or "tests.log"
    text = runstore.read_run_file(repo_root, run_id, log_filename)
    if text is None:
        raise SystemExit(f"ログファイルが見つかりません: {_run_dir_rel(run_id)}/{log_filename}")

    config = _load_config(repo_root)
    result = local_preprocessor.preprocess_log(
        text, source_label=log_filename, config=config, repo_root=repo_root,
    )
    runstore.write_run_file(
        repo_root, run_id, "preprocessed_log.json",
        json.dumps(result.to_dict(), ensure_ascii=False, indent=2, sort_keys=True),
    )
    run_dir_rel = _run_dir_rel(run_id)
    _print(f"source: {result.source}")
    _print(f"findings: {len(result.findings)}件（findings_truncated={result.findings_truncated}）")
    _print(f"書き出し: {run_dir_rel}/preprocessed_log.json")
    return 0


# ---------------------------------------------------------------------------
# task (Conversational Task Intake, v0.1)
# ---------------------------------------------------------------------------

def _task_repo_root() -> str:
    return find_repo_root()


def _load_task_fields_from_args_or_file(args: argparse.Namespace) -> dict:
    """--file (a JSON object with the same field names as TaskProposal) if
    given, else individual CLI flags. Mirrors the existing --file/CLI-args
    precedence pattern used elsewhere in this CLI (see _read_text_source),
    except a Task Proposal has several structured fields rather than one
    text blob, so this returns a dict of only the fields actually
    supplied (unset flags/JSON keys are simply absent, never defaulted
    here -- callers decide what "absent" means for create vs revise)."""
    if getattr(args, "file", None):
        with open(args.file, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise SystemExit("--file の内容はJSON objectである必要があります")
        return data

    fields = {}
    if getattr(args, "title", None) is not None:
        fields["title"] = args.title
    if getattr(args, "goal", None) is not None:
        fields["goal"] = args.goal
    if getattr(args, "requirement", None):
        fields["requirements"] = list(args.requirement)
    if getattr(args, "do_not_change", None):
        fields["do_not_change"] = list(args.do_not_change)
    if getattr(args, "acceptance", None):
        fields["acceptance"] = list(args.acceptance)
    if getattr(args, "risk_hint", None) is not None:
        fields["risk_hint"] = args.risk_hint
    if getattr(args, "open_question", None):
        fields["open_questions"] = list(args.open_question)
    if getattr(args, "notes", None) is not None:
        fields["notes"] = args.notes
    return fields


def _print_proposal(proposal, *, header: Optional[str] = None) -> None:
    if header:
        _print(header)
    _print(f"task_id  : {proposal.task_id}")
    _print(f"状態     : {human_labels.label_task_state(proposal.state)}")
    _print(f"version  : {proposal.version}")
    _print(f"title    : {proposal.title or '(未設定)'}")
    _print(f"goal     : {proposal.goal or '(未設定)'}")
    _print(f"requirements:")
    for r in proposal.requirements:
        _print(f"  - {r}")
    _print(f"do_not_change:")
    for d in proposal.do_not_change:
        _print(f"  - {d}")
    _print(f"acceptance:")
    for a in proposal.acceptance:
        _print(f"  - {a}")
    _print(f"risk_hint: {human_labels.label_risk(proposal.risk_hint)}")
    _print(f"open_questions:")
    for q in proposal.open_questions:
        _print(f"  - {q}")
    _print(f"notes    : {proposal.notes or '(なし)'}")
    _print(f"created_at: {proposal.created_at}")
    _print(f"updated_at: {proposal.updated_at}")


def cmd_task_create(args: argparse.Namespace) -> int:
    repo_root = _task_repo_root()
    fields = _load_task_fields_from_args_or_file(args)
    proposal = task_intake.create_task(repo_root, **fields)
    _print_proposal(proposal, header=f"task作成: {proposal.task_id}")
    if proposal.state == task_intake.DISCUSSING:
        _print("\n(goalが未設定のためDISCUSSING状態です。`agent-flow task revise` でgoalを追加してください。)")
    return 0


def cmd_task_import(args: argparse.Namespace) -> int:
    repo_root = _task_repo_root()
    raw_text = _read_text_source(
        inline=None, file_path=args.file, use_clipboard=False,
        label="Task Proposal (exchange envelope)",
    )
    if not raw_text.strip():
        _print("importする内容が空です。--file または標準入力で渡してください。")
        return 1
    try:
        proposal = task_bridge.import_proposal(repo_root, raw_text)
    except task_bridge.BridgeValidationError as exc:
        _print(f"importを拒否しました: {exc}")
        return 1
    _print_proposal(proposal, header=f"外部proposalをimportしました: {proposal.task_id}")
    _print("\nこの時点では承認・実行はされていません。内容を確認し、必要なら"
           "`agent-flow task revise` で修正した上で `agent-flow task approve` を実行してください。")
    return 0


def cmd_task_show(args: argparse.Namespace) -> int:
    repo_root = _task_repo_root()
    try:
        task_id = task_intake.resolve_task(repo_root, getattr(args, "task_id", None))
        proposal = task_intake.load_proposal(repo_root, task_id)
    except FileNotFoundError as exc:
        _print(str(exc))
        return 1
    if getattr(args, "json", False):
        print(json.dumps(proposal.to_dict(), ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    _print_proposal(proposal)
    spec = task_intake.load_frozen_spec(repo_root, task_id)
    if spec:
        _print(f"\nfrozen_spec: version={spec.version} content_hash={spec.content_hash[:12]}... approved_at={spec.approved_at}")
    return 0


def cmd_task_list(args: argparse.Namespace) -> int:
    repo_root = _task_repo_root()
    task_ids = task_intake.list_tasks(repo_root)
    if not task_ids:
        _print("taskはまだありません。")
        return 0
    for task_id in task_ids:
        try:
            proposal = task_intake.load_proposal(repo_root, task_id)
            _print(f"{task_id}  [{proposal.state}]  v{proposal.version}  {proposal.title or proposal.goal[:60] or '(未設定)'}")
        except (OSError, KeyError, json.JSONDecodeError):
            _print(f"{task_id}  [読み込み失敗]")
    return 0


def cmd_task_revise(args: argparse.Namespace) -> int:
    repo_root = _task_repo_root()
    fields = _load_task_fields_from_args_or_file(args)
    if not fields:
        _print("更新するfieldを1つ以上指定してください（--goal, --requirement, --file 等）。")
        return 1
    try:
        task_id = task_intake.resolve_task(repo_root, args.task_id)
        proposal = task_intake.revise_task(repo_root, task_id, **fields)
    except (FileNotFoundError, task_intake.TaskIntakeError) as exc:
        _print(str(exc))
        return 1
    _print_proposal(proposal, header=f"task更新: {proposal.task_id} (version {proposal.version})")
    return 0


def cmd_task_reject(args: argparse.Namespace) -> int:
    repo_root = _task_repo_root()
    try:
        task_id = task_intake.resolve_task(repo_root, args.task_id)
        proposal = task_intake.reject_task(repo_root, task_id, reason=args.reason or "")
    except (FileNotFoundError, task_intake.TaskIntakeError) as exc:
        _print(str(exc))
        return 1
    _print(f"{proposal.task_id} を NEEDS_REVISION にしました。理由: {args.reason or '(未記載)'}")
    return 0


def cmd_task_approve(args: argparse.Namespace) -> int:
    repo_root = _task_repo_root()
    try:
        task_id = task_intake.resolve_task(repo_root, args.task_id)
        proposal, spec = task_intake.approve_task(repo_root, task_id)
    except (FileNotFoundError, task_intake.TaskIntakeError) as exc:
        _print(str(exc))
        return 1
    _print(f"{proposal.task_id} を承認しました（version {spec.version}）。")
    _print(f"content_hash: {spec.content_hash}")
    _print(f"frozen_spec_v{spec.version}.json として保存しました。")
    _print("AI実行は開始していません。実行するには `agent-flow task to-packet` でRequest Packetへ変換し、"
           "`agent-flow new --file <path>` を実行してください。")
    return 0


def cmd_task_history(args: argparse.Namespace) -> int:
    repo_root = _task_repo_root()
    try:
        task_id = task_intake.resolve_task(repo_root, args.task_id)
    except FileNotFoundError as exc:
        _print(str(exc))
        return 1
    history = task_intake.load_history(repo_root, task_id)
    if not history:
        _print("履歴がありません。")
        return 0
    for entry in history:
        changed = f" changed={entry['changed_fields']}" if entry.get("changed_fields") else ""
        reason = f" reason={entry['reason']!r}" if entry.get("reason") else ""
        _print(f"{entry['at']}  v{entry['version']}  {entry['from_state']} -> {entry['to_state']}  "
               f"({entry['action']}){changed}{reason}")
    return 0


def cmd_task_to_packet(args: argparse.Namespace) -> int:
    repo_root = _task_repo_root()
    try:
        task_id = task_intake.resolve_task(repo_root, args.task_id)
        proposal = task_intake.load_proposal(repo_root, task_id)
    except FileNotFoundError as exc:
        _print(str(exc))
        return 1
    if proposal.state != task_intake.APPROVED:
        _print(f"taskはAPPROVED状態ではありません（現在: {proposal.state}）。先にapproveしてください。")
        return 1
    spec = task_intake.load_frozen_spec(repo_root, task_id)
    if spec is None:
        _print("frozen specが見つかりません（内部不整合）。")
        return 1
    text = task_intake.render_request_packet_text(spec)
    if getattr(args, "out", None):
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(text)
        _print(f"Request Packetを書き出しました: {args.out}")
        _print(f"実行するには: agent-flow new --file {args.out}")
    else:
        print(text)
    return 0


def cmd_task(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "task_cmd", None)
    dispatch = {
        "create": cmd_task_create, "show": cmd_task_show, "list": cmd_task_list,
        "revise": cmd_task_revise, "reject": cmd_task_reject, "approve": cmd_task_approve,
        "history": cmd_task_history, "to-packet": cmd_task_to_packet, "import": cmd_task_import,
    }
    handler = dispatch.get(subcmd)
    if handler is None:
        _print("サブコマンドを指定してください: create, show, list, revise, reject, approve, history, to-packet, import")
        return 1
    return handler(args)


# ---------------------------------------------------------------------------
# pilot (Codex-only External Pilot, v0.1)
# ---------------------------------------------------------------------------

def cmd_pilot_init(args: argparse.Namespace) -> int:
    """Writes pilot.*/workflow.fast_path into the project-local
    .agent-flow.json only -- never touches git state, global git config,
    or ~/.codex/config.toml (see pilot.py's module docstring). Safe to
    run in a dirty worktree: this command performs no git operation of
    any kind."""
    repo_root = find_repo_root()
    codex_model = getattr(args, "codex_model", None)
    codex_effort = getattr(args, "codex_effort", None)
    if codex_effort is not None and codex_effort not in pilot.VALID_REASONING_EFFORTS:
        _print(f"不正な--codex-effort: {codex_effort!r}（{', '.join(pilot.VALID_REASONING_EFFORTS)}のいずれか）")
        return 1
    patch = pilot.build_pilot_config_patch(
        claude_disabled=not getattr(args, "allow_claude", False),
        codex_model=codex_model, codex_reasoning_effort=codex_effort,
    )
    config_mod.update_pilot_config(repo_root, patch)
    _print("Pilotを初期化しました（.agent-flow.json のみを更新、git操作は行っていません）。")
    _print(f"  claude_disabled : {human_labels.label_bool(patch['pilot']['claude_disabled'])}")
    _print(f"  codex_model     : {codex_model or '(未指定、codex-cli既定値を使用)'}")
    _print(f"  codex_effort    : {codex_effort or '(未指定、codex-cli既定値を使用)'}")
    _print(f"  workflow.fast_path: force（既存v0.11 fast pathを常時有効化）")
    _print("\n次は `agent-flow pilot doctor` で環境を確認し、"
           "`agent-flow pilot run \"<やりたいこと>\"` でtaskを実行してください。")
    return 0


def cmd_pilot_doctor(args: argparse.Namespace) -> int:
    """Read-only. Reuses provider_health.py/doctor.py -- does not
    re-probe anything itself beyond a writable-path check and a config
    load, and never installs/repairs anything (every failing item
    carries a human-actionable fix_hint instead)."""
    repo_root = find_repo_root()
    config = _load_config(repo_root)
    report = pilot.check_pilot_preflight(repo_root, config)
    _print("PILOT PREFLIGHT")
    for item in report.items:
        mark = "OK" if item.ok else "--"
        _print(f"[{mark}] {item.label}: {item.detail}")
        if not item.ok and item.fix_hint:
            _print(f"      対処: {item.fix_hint}")
    _print("")
    if report.all_ok:
        _print("Pilotを開始できる状態です（合格 (PASS)）。")
    else:
        _print("上記の未解決項目があります（一部合格 (PARTIAL)）。対処後に再実行してください。")
    return 0 if report.all_ok else 1


def cmd_pilot_run(args: argparse.Namespace) -> int:
    """The Codex-only task runner. Structurally never calls the Claude
    planner (cmd_plan) under any circumstance -- unlike cmd_run, which
    always calls cmd_plan for anything other than "fast" mode (see
    cmd_run's own code: cmd_plan runs before mode=="high_gate" is even
    checked). This function instead computes the mode itself and
    refuses outright, before starting cmd_implement, whenever the fast
    path is not available for this task -- see PILOT_BLOCKED_EXIT_CODE.
    The second, independent guarantee (_fast_fallback_to_baseline's own
    pilot check) covers the case where risk is re-evaluated differently
    once inside _run_fast_path."""
    repo_root = find_repo_root()
    config = _load_config(repo_root)
    if not pilot.is_claude_disabled(config):
        _print("pilot.claude_disabled が有効ではありません。先に `agent-flow pilot init` を実行してください。")
        return 1

    gate = _check_session_gate(repo_root, config)
    if gate is not None:
        return gate

    new_ns = argparse.Namespace(request=args.request, file=args.file, clipboard=False, model=None)
    if cmd_new(new_ns) != 0:
        return 1
    run_id = runstore.get_current(repo_root)

    mode = _resolve_run_mode(repo_root, run_id, argparse.Namespace(mode=None), config)
    if mode != "fast":
        _print(f"このtaskはCodex-only Pilotのfast pathで実行できません（判定: {mode}）。")
        _print("Claudeが必要な可能性のあるtaskのため、Pilotでは自動実行しません。"
               "内容を人間が確認し、Claudeを利用できる環境で対応してください。")
        runstore.update_metadata(repo_root, run_id, pilot_blocked=True, pilot_blocked_reason=f"initial_mode={mode}")
        runstore.mark_step(repo_root, run_id, "pilot", "blocked", reason=f"initial_mode={mode}")
        return PILOT_BLOCKED_EXIT_CODE

    profile = _resolve_profile(argparse.Namespace(profile=None), config)
    fast_ns = argparse.Namespace(
        dry_run=getattr(args, "dry_run", False), model=None,
        claude_only=False, claude=False, no_codex=False,
    )
    return _run_fast_path(repo_root, run_id, fast_ns, config, profile)


def cmd_pilot(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "pilot_cmd", None)
    dispatch = {"init": cmd_pilot_init, "doctor": cmd_pilot_doctor, "run": cmd_pilot_run}
    handler = dispatch.get(subcmd)
    if handler is None:
        _print("サブコマンドを指定してください: init, doctor, run")
        return 1
    return handler(args)


# ---------------------------------------------------------------------------
# unattended (Deadline-Aware Unattended Run, v0.1)
# ---------------------------------------------------------------------------

_UNATTENDED_DEFAULT_FINALIZATION_RESERVE = "30m"
_UNATTENDED_DEFAULT_MAX_CAPACITY_WAIT = "3h"


def _unattended_params_from_args(args: argparse.Namespace) -> "unattended.UnattendedParams":
    absence = unattended.parse_duration_minutes(args.absence_window)
    max_active = unattended.parse_duration_minutes(args.max_active_work)
    reserve = unattended.parse_duration_minutes(args.finalization_reserve or _UNATTENDED_DEFAULT_FINALIZATION_RESERVE)
    max_wait = unattended.parse_duration_minutes(args.max_capacity_wait or _UNATTENDED_DEFAULT_MAX_CAPACITY_WAIT)
    return unattended.UnattendedParams(
        absence_window_minutes=absence, max_active_work_minutes=max_active,
        finalization_reserve_minutes=reserve, max_capacity_wait_minutes=max_wait,
    )


def _print_unattended_preview(preview: dict) -> None:
    decision = preview["decision"]
    _print(f"現在時刻       : {preview['now']}")
    _print(f"安全停止期限   : {preview['safe_stop_by']}（hard deadline）")
    _print(f"最大実作業時間 : {preview['max_active_work_minutes']:.0f}分")
    _print(f"finalization reserve: {preview['finalization_reserve_minutes']:.0f}分")
    _print(f"容量回復待ち許容: {preview['max_capacity_wait_minutes']:.0f}分")
    _print("")
    _print(f"判定: {human_labels.label_run_state(decision['state'])}")
    _print(f"理由: {decision['reason']}")
    if decision["state"] == run_time.WAITING_FOR_CAPACITY:
        _print(f"待機予定        : {decision['wait_until']}")
    _print(f"作業開始見込み  : {preview['work_start_estimate']}")
    _print(f"終了処理開始見込み: {preview['finalization_start_estimate']}")
    _print("")
    for provider, p in decision["pressures"].items():
        _print(f"  {provider:<6}: capacity_hint={p['capacity_hint']} reset_pressure={human_labels.label_pressure(p['pressure'])} "
               f"reset_at={p['reset_at'] or '未設定'}")


def cmd_unattended_preview(args: argparse.Namespace) -> int:
    """Pure what-if: never touches any file. Safe to run any number of
    times, including with no repo state at all configured yet."""
    repo_root = find_repo_root()
    config = _load_config(repo_root)
    try:
        params = _unattended_params_from_args(args)
    except ValueError as exc:
        _print(str(exc))
        return 1
    preview = unattended.build_preview(config, params)
    _print("UNATTENDED PREVIEW（何も書き込んでいません）")
    _print_unattended_preview(preview)
    return 0


def cmd_unattended_start(args: argparse.Namespace) -> int:
    """Actually creates .session_time_control.json (the same file
    _check_session_gate already reads on every `agent-flow new`/`run`/
    `pilot run`). Refuses to overwrite an existing, still-relevant
    session (RUNNING/WAITING_FOR_CAPACITY/PAUSED/FINALIZING) unless
    --force is given -- an unattended absence window is exactly the
    situation where silently resetting someone's in-progress clock
    would be most dangerous to discover after the fact."""
    repo_root = find_repo_root()
    config = _load_config(repo_root)
    try:
        params = _unattended_params_from_args(args)
    except ValueError as exc:
        _print(str(exc))
        return 1

    existing = runstore.load_session_time_control(repo_root)
    if existing and existing.get("state") in (
        run_time.RUNNING, run_time.WAITING_FOR_CAPACITY, run_time.PAUSED, run_time.FINALIZING,
    ) and not getattr(args, "force", False):
        _print(f"既存のsessionが{human_labels.label_run_state(existing.get('state'))}状態です。"
               f"上書きするには --force を指定してください（既存session情報は失われます）。")
        _print("状況確認: `agent-flow unattended status`")
        return 1

    now_str = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    preview = unattended.build_preview(config, params, now=now_str)
    decision_state = preview["decision"]["state"]

    if decision_state == run_time.WAITING_FOR_CAPACITY:
        rt = run_time.RunTimeState.start_waiting_for_capacity(
            now_str, wait_until=preview["decision"]["wait_until"],
            active_budget_minutes=params.max_active_work_minutes,
            hard_deadline_at=preview["hard_deadline_at"],
            finalization_reserve_minutes=params.finalization_reserve_minutes,
        )
    else:
        rt = run_time.RunTimeState.start(
            now_str, active_budget_minutes=params.max_active_work_minutes,
            hard_deadline_at=preview["hard_deadline_at"],
            finalization_reserve_minutes=params.finalization_reserve_minutes,
        )
    runstore.save_session_time_control(repo_root, rt.to_dict())

    _print("Unattended sessionを開始しました。")
    _print_unattended_preview(preview)
    _print("")
    _print("このコマンド自体は何も実行し続けません。実際の作業は、人間または外部のloop/cronが")
    _print("`agent-flow pilot run \"<task>\"` 等を定期的に呼び出すことで進みます。")
    _print("各呼び出しは既存のsession gateを通るため、容量回復待ち・finalizing・hard deadlineは自動的に尊重されます。")
    return 0


def cmd_unattended_status(args: argparse.Namespace) -> int:
    """Read-only. Shows the actually-persisted session state, plus a
    fresh capacity_now_usable() re-check for reference (never mutates
    anything -- mutation only happens inside _check_session_gate, at
    the moment a real task tries to start)."""
    repo_root = find_repo_root()
    config = _load_config(repo_root)
    raw = runstore.load_session_time_control(repo_root)
    if raw is None:
        _print("Unattended sessionは開始されていません（`agent-flow unattended start` で開始できます）。")
        return 0
    rt = run_time.RunTimeState.from_dict(raw)
    _print(f"状態           : {human_labels.label_run_state(rt.state)}")
    remaining = rt.remaining_active_budget_seconds_after_reserve()
    if remaining is not None:
        _print(f"残りactive budget: 約{round(remaining / 60)}分")
    if rt.hard_deadline_at:
        _print(f"安全停止期限   : {rt.hard_deadline_at}")
    if rt.state == run_time.WAITING_FOR_CAPACITY:
        _print(f"待機予定       : {rt.wait_until}")
        usable_now = unattended.capacity_now_usable(config)
        _print(f"現在capacity再評価: {'利用可能あり（次回コマンド実行時にRUNNINGへ移行）' if usable_now else '未回復'}")
    if rt.state == run_time.PAUSED:
        _print(f"一時停止理由   : {rt.pause_reason}")
    task = runstore.load_unattended_task(repo_root)
    if task:
        attempted = task.get("task_attempted")
        detail = f" (run_id={task.get('run_id')}, exit_code={task.get('exit_code')})" if attempted else ""
        _print(f"supervisor task: {'着手済み' if attempted else '未着手'}{detail}")
    return 0


def _sleep_interruptible(seconds: float, stop_flag: dict, *, chunk_seconds: float = 2.0) -> None:
    """time.sleep() broken into small chunks so a signal-set stop_flag is
    noticed within ~chunk_seconds, not only after the full duration --
    the "no busy polling" rule (unattended.MIN_SLEEP_SECONDS keeps the
    caller from ever computing a near-zero sleep target in the first
    place) is about how often the CAPACITY/deadline is re-evaluated,
    which is unrelated to this -- this just keeps Ctrl+C/SIGTERM
    responsive during a single long sleep call."""
    remaining = seconds
    while remaining > 0 and not stop_flag.get("stop"):
        step = min(chunk_seconds, remaining)
        time.sleep(step)
        remaining -= step


def cmd_unattended_supervise(args: argparse.Namespace) -> int:
    """First Live Run Hardening: a single foreground process that owns
    WAITING_FOR_CAPACITY -> RUNNING -> (the one configured task, exactly
    once) -> FINALIZING -> SAFE_STOP end to end, with no external cron/
    daemon/human re-invocation required. Every transition still goes
    through the exact same unattended.py rule-based decisions and
    run_time.RunTimeState methods `agent-flow unattended start` and
    `cli._check_session_gate` already use -- this function only adds
    the loop, the sleep, and the exactly-once task-execution guard
    around them; see unattended.supervise_step's docstring for the pure
    decision core this drives."""
    repo_root = find_repo_root()
    config = _load_config(repo_root)

    if not args.request and not args.file:
        _print("--request または --file でtaskを指定してください（unattended supervisorは1 session = 1 taskです）。")
        return 1
    try:
        params = _unattended_params_from_args(args)
    except ValueError as exc:
        _print(str(exc))
        return 1

    existing_task = runstore.load_unattended_task(repo_root)
    if existing_task and existing_task.get("task_attempted") and not getattr(args, "force", False):
        _print("このsessionは既にtaskへ着手済みです。重複実行を防ぐため再実行しません。")
        _print(f"  対象run_id : {existing_task.get('run_id') or '(作成されず)'}")
        _print(f"  結果exit_code: {existing_task.get('exit_code')}")
        _print("状況確認: `agent-flow status` / `agent-flow report --run <id>`")
        _print("別のtaskとして再度実行したい場合は --force を指定してください（新しいsessionとして開始します）。")
        return 0

    existing_session = runstore.load_session_time_control(repo_root)
    if existing_session and existing_session.get("state") in (
        run_time.RUNNING, run_time.WAITING_FOR_CAPACITY, run_time.PAUSED, run_time.FINALIZING,
    ) and not getattr(args, "force", False):
        _print(f"既存のsessionが{human_labels.label_run_state(existing_session.get('state'))}状態です。"
               f"上書きするには --force を指定してください。")
        _print("状況確認: `agent-flow unattended status`")
        return 1

    now_str = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    preview = unattended.build_preview(config, params, now=now_str)
    decision_state = preview["decision"]["state"]
    if decision_state == run_time.WAITING_FOR_CAPACITY:
        rt = run_time.RunTimeState.start_waiting_for_capacity(
            now_str, wait_until=preview["decision"]["wait_until"],
            active_budget_minutes=params.max_active_work_minutes,
            hard_deadline_at=preview["hard_deadline_at"],
            finalization_reserve_minutes=params.finalization_reserve_minutes,
        )
    else:
        rt = run_time.RunTimeState.start(
            now_str, active_budget_minutes=params.max_active_work_minutes,
            hard_deadline_at=preview["hard_deadline_at"],
            finalization_reserve_minutes=params.finalization_reserve_minutes,
        )
    runstore.save_session_time_control(repo_root, rt.to_dict())
    runstore.save_unattended_task(repo_root, {
        "task_attempted": False, "run_id": None, "exit_code": None,
        "request_preview": (args.request or f"--file {args.file}" or "")[:80],
        "started_at": now_str, "completed_at": None,
    })

    _print("Unattended supervisorを開始しました（foreground process。Ctrl+Cで安全に停止できます）。")
    _print_unattended_preview(preview)
    _print("")

    stop_flag = {"stop": False}

    def _handle_signal(signum, frame):  # noqa: ANN001 -- stdlib signal handler signature
        stop_flag["stop"] = True

    installed_handlers = {}
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is None:
            continue
        try:
            installed_handlers[sig] = signal.signal(sig, _handle_signal)
        except (ValueError, OSError):
            pass  # not the main thread, or unsupported on this platform -- best-effort only

    exit_code = 0
    try:
        while True:
            if stop_flag["stop"]:
                _print("signalを受信しました。現在のsession状態を保持したまま安全に停止します。")
                exit_code = 130
                break

            raw = runstore.load_session_time_control(repo_root)
            if raw is None:
                _print("session情報が見つかりません（想定外）。停止します。")
                exit_code = 1
                break
            step_rt = run_time.RunTimeState.from_dict(raw)
            # Reload .agent-flow.json fresh on every iteration (found via
            # architecture audit): a human waking up mid-wait to manually
            # bump a provider's capacity_hint (`agent-flow resource set`)
            # must be noticed on the very next re-check, not only after
            # the supervisor process is restarted -- this foreground
            # process can legitimately run for hours, so a config
            # snapshot taken once at startup would silently ignore any
            # such intervention for its entire remaining lifetime.
            config = _load_config(repo_root)
            result = unattended.supervise_step(step_rt, config)
            runstore.save_session_time_control(repo_root, result.rt.to_dict())
            _print(result.message)

            if result.action == unattended.ACTION_CONTINUE:
                continue
            if result.action == unattended.ACTION_SLEEP:
                _print(f"次回再評価まで約{int(result.sleep_seconds)}秒sleepします（busy pollingしません）。")
                _sleep_interruptible(result.sleep_seconds, stop_flag)
                continue
            if result.action == unattended.ACTION_RUN_TASK:
                before_run_id = runstore.get_current(repo_root)
                pilot_args = argparse.Namespace(request=args.request, file=args.file, dry_run=False)
                task_exit_code = cmd_pilot_run(pilot_args)
                after_run_id = runstore.get_current(repo_root)
                created_run_id = after_run_id if after_run_id != before_run_id else None
                runstore.save_unattended_task(repo_root, {
                    "task_attempted": True, "run_id": created_run_id, "exit_code": task_exit_code,
                    "request_preview": (args.request or f"--file {args.file}" or "")[:80],
                    "started_at": now_str, "completed_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                })
                _print(f"taskの実行が完了しました（exit_code={task_exit_code}, "
                       f"run_id={created_run_id or '(作成されず)'}）。")
                _print("1 session = 1 taskのため、これ以上のtaskは開始しません。終了処理へ移行します。")
                raw2 = runstore.load_session_time_control(repo_root)
                rt2 = run_time.RunTimeState.from_dict(raw2)
                # Only finalize from a state RunTimeState.finalize() actually
                # accepts (RUNNING/FINALIZING/WAITING_FOR_CAPACITY). The one
                # task's own execution may have already left the SESSION
                # PAUSED (see cli._pause_run: a provider quota/rate-limit
                # failure mid-task pauses the whole session, not just the
                # run) -- calling finalize() there would raise ValueError
                # and crash the supervisor right after a legitimate,
                # already-recorded outcome. A PAUSED session is itself a
                # meaningful, informative stop state (existing `agent-flow
                # continue --session` already knows how to resume it) and
                # is left exactly as the task execution set it.
                if rt2.state in (run_time.RUNNING, run_time.WAITING_FOR_CAPACITY, run_time.FINALIZING):
                    if rt2.state != run_time.FINALIZING:
                        rt2.finalize()
                        runstore.save_session_time_control(repo_root, rt2.to_dict())
                else:
                    _print(f"session状態は{human_labels.label_run_state(rt2.state)}のため、"
                           f"そのまま保持します（自動でFINALIZINGへは変更しません）。")
                exit_code = 0
                break
            # ACTION_STOP
            break
    finally:
        for sig, handler in installed_handlers.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass

    final_raw = runstore.load_session_time_control(repo_root)
    final_rt = run_time.RunTimeState.from_dict(final_raw) if final_raw else None
    _print("")
    if final_rt is not None:
        _print(f"SAFE STOP: 最終状態 = {human_labels.label_run_state(final_rt.state)}")
    return exit_code


def cmd_unattended(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "unattended_cmd", None)
    dispatch = {
        "start": cmd_unattended_start, "status": cmd_unattended_status, "preview": cmd_unattended_preview,
        "supervise": cmd_unattended_supervise,
    }
    handler = dispatch.get(subcmd)
    if handler is None:
        _print("サブコマンドを指定してください: start, status, preview, supervise")
        return 1
    return handler(args)


def cmd_resource(args: argparse.Namespace) -> int:
    """Resource state management for Reset-Aware Resource Rebalance."""
    subcmd = getattr(args, "resource_cmd", None)
    if subcmd == "status":
        return _cmd_resource_status(args)
    elif subcmd == "set":
        return _cmd_resource_set(args)
    elif subcmd == "clear":
        return _cmd_resource_clear(args)
    elif subcmd == "schedule":
        schedule_cmd = getattr(args, "schedule_cmd", None)
        if schedule_cmd == "set":
            return _cmd_resource_schedule_set(args)
        elif schedule_cmd == "status":
            return _cmd_resource_schedule_status(args)
        elif schedule_cmd == "clear":
            return _cmd_resource_schedule_clear(args)
        else:
            _print("サブコマンドを指定してください: schedule set, schedule status, schedule clear")
            return 1
    else:
        _print("サブコマンドを指定してください: status, set, clear, schedule")
        return 1


def _cmd_resource_status(args: argparse.Namespace) -> int:
    repo_root = find_repo_root()
    config = _load_config(repo_root)
    _print("RESOURCE STATE")
    healths = provider_health.health_map()
    for provider in (routing.PROVIDER_CLAUDE, routing.PROVIDER_CODEX):
        pressure = resource_rebalance.reset_pressure(config, provider)
        schedule = config_mod.reset_schedule_config(config, provider)
        health = healths.get(provider)
        reset_display = pressure.reset_at or "未設定"
        if pressure.hours_until_reset is not None and pressure.hours_until_reset > 0:
            h = int(pressure.hours_until_reset)
            m = int((pressure.hours_until_reset - h) * 60)
            reset_display += f" (残り{h}h{m:02d}m)"
        elif pressure.hours_until_reset is not None and pressure.hours_until_reset <= 0:
            reset_display += " (期限切れ)"
        _print(f"\n  {provider.upper()}")
        if schedule:
            _print(f"    schedule     : weekly {schedule.get('weekday')} {schedule.get('time')} {schedule.get('timezone')}")
            _print(f"    latest reset : {pressure.latest_reset or '未計算'}")
        _print(f"    capacity     : {pressure.capacity_hint}")
        _print(f"    reset (next) : {reset_display}")
        _print(f"    pressure     : {human_labels.label_pressure(pressure.pressure)}")
        _print(f"    source       : {human_labels.label_resource_source(pressure.source)}")
        if health:
            _print(f"    health       : {human_labels.label_provider_health(health.status)} -- {health.reason}")
            for advisory in health.advisories:
                _print(f"      ! {advisory}")
        if schedule:
            _print(f"    updated      : {pressure.updated_at or '未設定'}")
        else:
            updated_at = config_mod.provider_resource_updated_at(config, provider)
            stale = config_mod.is_resource_state_stale(config, provider)
            stale_mark = ""
            if stale is True:
                stale_mark = " [STALE]"
            elif stale is None and pressure.capacity_hint != "unknown":
                stale_mark = " [updated_at未記録]"
            _print(f"    updated      : {updated_at or '未設定'}{stale_mark}")
    _print("")
    return 0


def _cmd_resource_set(args: argparse.Namespace) -> int:
    repo_root = find_repo_root()
    provider = args.provider

    capacity = getattr(args, "capacity", None)
    reset_at_raw = getattr(args, "reset_at", None)
    reset_in_raw = getattr(args, "reset_in", None)

    if capacity is None and reset_at_raw is None and reset_in_raw is None:
        _print("--capacity, --reset-at, --reset-in のいずれかを指定してください。")
        return 1

    if reset_at_raw and reset_in_raw:
        _print("--reset-at と --reset-in は同時に指定できません。")
        return 1

    reset_at = None
    if reset_at_raw:
        try:
            reset_at = config_mod.parse_reset_time(reset_at_raw)
        except ValueError as exc:
            _print(str(exc))
            return 1
    elif reset_in_raw:
        try:
            reset_at = config_mod.parse_relative_time(reset_in_raw)
        except ValueError as exc:
            _print(str(exc))
            return 1

    try:
        result = config_mod.update_resource_state(
            repo_root, provider, capacity=capacity, reset_at=reset_at,
        )
    except ValueError as exc:
        _print(str(exc))
        return 1

    _print(f"{provider} resource state を更新しました:")
    _print(f"  remaining_capacity_hint: {result.get('remaining_capacity_hint', 'unknown')}")
    _print(f"  reset_at: {result.get('reset_at') or '未設定'}")
    _print(f"  updated_at: {result.get('resource_updated_at')}")
    _print(f"  source: {result.get('resource_source')}")

    config = _load_config(repo_root)
    pressure = resource_rebalance.reset_pressure(config, provider)
    _print(f"  reset_pressure: {human_labels.label_pressure(pressure.pressure)} ({pressure.reason})")
    return 0


def _cmd_resource_clear(args: argparse.Namespace) -> int:
    repo_root = find_repo_root()
    provider = args.provider

    try:
        config_mod.clear_resource_state(repo_root, provider)
    except ValueError as exc:
        _print(str(exc))
        return 1

    _print(f"{provider} resource state をクリアしました。")
    return 0


def _cmd_resource_schedule_set(args: argparse.Namespace) -> int:
    """v1.2: register a provider's recurring weekly reset schedule once,
    so `agent-flow resource set --reset-in ...` no longer needs to be
    re-run every week (see reset_schedule.py's module docstring). This
    only ever writes a schedule -- the provider's manual
    remaining_capacity_hint is untouched and still overrides it until
    the next scheduled reset actually passes (see
    reset_schedule.effective_resource_state)."""
    repo_root = find_repo_root()
    provider = args.provider
    schedule = {
        "type": "weekly",
        "weekday": args.weekday.lower(),
        "time": args.time,
        "timezone": args.timezone,
    }
    if getattr(args, "after_reset_capacity", None):
        schedule["after_reset_capacity_hint"] = args.after_reset_capacity

    try:
        reset_schedule.validate_schedule(schedule)
    except ValueError as exc:
        _print(str(exc))
        return 1

    config_mod.update_reset_schedule(repo_root, provider, schedule)

    _print(f"{provider} reset scheduleを登録しました:")
    _print(f"  type    : weekly")
    _print(f"  weekday : {schedule['weekday']}")
    _print(f"  time    : {schedule['time']}")
    _print(f"  timezone: {schedule['timezone']}")
    _print(f"  after_reset_capacity_hint: {schedule.get('after_reset_capacity_hint') or '(未設定 -- reset後はUNKNOWNとして扱う)'}")

    latest, next_ = reset_schedule.compute_reset_times(schedule)
    _print(f"  latest reset: {latest.strftime(reset_schedule.ISO_FMT)}")
    _print(f"  next reset  : {next_.strftime(reset_schedule.ISO_FMT)}")
    _print("以後、毎週このscheduleから自動的にnext resetが計算されます（手動でreset_atを再入力する必要はありません）。")
    return 0


def _cmd_resource_schedule_status(args: argparse.Namespace) -> int:
    repo_root = find_repo_root()
    config = _load_config(repo_root)
    _print("RESET SCHEDULE")
    for provider in (routing.PROVIDER_CLAUDE, routing.PROVIDER_CODEX):
        schedule = config_mod.reset_schedule_config(config, provider)
        _print(f"\n  {provider.upper()}")
        if not schedule:
            _print("    (未設定 -- agent-flow resource set --reset-at/--reset-in で手動管理中)")
            continue
        _print(f"    type        : {schedule.get('type')}")
        _print(f"    weekday     : {schedule.get('weekday')}")
        _print(f"    time        : {schedule.get('time')}")
        _print(f"    timezone    : {schedule.get('timezone')}")
        _print(f"    after_reset_capacity_hint: {schedule.get('after_reset_capacity_hint') or '(未設定 -- reset後はUNKNOWN)'}")
        try:
            latest, next_ = reset_schedule.compute_reset_times(schedule)
        except ValueError as exc:
            _print(f"    ⚠ schedule計算エラー: {exc}")
            continue
        now_dt = reset_schedule.parse_now(None)
        reset_in_h = (next_ - now_dt).total_seconds() / 3600.0
        h = int(reset_in_h)
        m = int((reset_in_h - h) * 60)
        _print(f"    latest reset: {latest.strftime(reset_schedule.ISO_FMT)}")
        _print(f"    next reset  : {next_.strftime(reset_schedule.ISO_FMT)} (残り{h}h{m:02d}m)")
        state = reset_schedule.effective_resource_state(config, provider)
        _print(f"    現在のcapacity: {state['capacity']} (source: {human_labels.label_resource_source(state['source'])})")
    _print("")
    return 0


def _cmd_resource_schedule_clear(args: argparse.Namespace) -> int:
    repo_root = find_repo_root()
    provider = args.provider

    try:
        config_mod.clear_reset_schedule(repo_root, provider)
    except ValueError as exc:
        _print(str(exc))
        return 1

    _print(f"{provider} reset scheduleをクリアしました（手動管理に戻ります）。")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    """v0.9: read-only environment diagnostics -- the first command a
    fresh machine/fresh user should run. Never installs anything, never
    changes OS/environment state, never executes a configured local LLM
    command or contacts a remote worker beyond a short TCP probe (see
    doctor.py's module docstring). Always exits 0 -- this is a report,
    not a gate; a run's own preflight/permission checks are what
    actually stop unsafe actions.

    Deliberately does NOT use find_repo_root() (which raises SystemExit
    outside a git repository) -- unlike every other subcommand, doctor
    must still run and report something useful on a fresh checkout that
    isn't a git repository yet (e.g. a zip download extracted before
    `git init`). It falls back to the current directory and surfaces
    the git error as its own diagnostic line instead of refusing to run
    (a real gap found during 2026-09-13 install/uninstall testing)."""
    try:
        repo_root = gitutil.toplevel(os.getcwd())
        git_error = None
    except gitutil.GitError as exc:
        repo_root = os.getcwd()
        git_error = str(exc)
    report = doctor.run_doctor(repo_root, git_error=git_error)
    if getattr(args, "json", False):
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(doctor.format_report(report))
    return 0


def cmd_dashboard(args: argparse.Namespace) -> int:
    """v0.9: read-only Local Dashboard. Starts a stdlib-only HTTP server
    (no new dependency) bound to 127.0.0.1 by default -- see
    dashboard.py's module docstring for the full security model. Never
    starts a run, never calls an AI adapter, never touches git, never
    writes anything; blocks until Ctrl+C.

    v0.8.7 release hardening: a non-loopback --host is refused unless
    --allow-remote is also passed -- the dashboard has no
    authentication and displays run artifacts unredacted, so exposing
    it beyond localhost must be an explicit, self-responsibility choice
    (see dashboard.RemoteBindRefused / dashboard.refusal_message)."""
    repo_root = find_repo_root()
    host = args.host or dashboard.HOST_DEFAULT
    port = args.port if args.port is not None else dashboard.PORT_DEFAULT
    try:
        httpd = dashboard.create_server(repo_root, host=host, port=port, allow_remote=args.allow_remote)
    except dashboard.RemoteBindRefused as exc:
        raise SystemExit(dashboard.refusal_message(exc.host))
    except OSError as exc:
        # e.g. "Address already in use" when another process (or another
        # `agent-flow dashboard`) already holds this port -- a plain,
        # expected startup failure, not a bug worth a raw traceback.
        raise SystemExit(
            f"Dashboardを起動できませんでした（host={host} port={port}）: {exc}\n"
            "別のプロセスがこのportを使用中の可能性があります。--portで別のportを指定してください。"
        )
    bound_host, bound_port = httpd.server_address[0], httpd.server_address[1]
    _print(f"agent-flow dashboard: http://{bound_host}:{bound_port}/")
    _print("read-only（run開始・AI呼び出し・git操作は一切行いません）。Ctrl+Cで終了。")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        _print("\n停止しました。")
    finally:
        httpd.server_close()
    return 0


def _write_escalation_ready(
    repo_root: str, run_id: str, config: dict, meta: dict,
    decision: "escalation.EscalationDecision", round_num: int, counts: dict,
) -> None:
    """HIGH-risk, whitelisted escalation candidate: write the Escalation
    Packet + an ESCALATION_READY review packet, and stop -- no real Opus
    call happens here or anywhere reachable from _auto_fix_loop. A human
    runs `agent-flow escalate <RUN_ID>` afterwards to actually invoke Opus
    (still not wired to a real call this turn; see cmd_escalate)."""
    run_dir_rel = _run_dir_rel(run_id)
    req = packet.parse_request_packet(runstore.read_run_file(repo_root, run_id, "request_original.md") or "")

    attempts = [f"Sonnet attempt {i}" for i in range(1, round_num + 1)]
    diff_stat = gitutil.diff_stat(repo_root)
    changed_files = [line.split("|")[0].strip() for line in diff_stat.splitlines() if "|" in line]
    failed_desc = counts.get("failed") if counts.get("failed") is not None else f"exit_code={counts.get('exit_code')}"
    qa_suffix = "" if round_num == 1 else f"_{round_num:03d}"
    qa_text = runstore.read_run_file(repo_root, run_id, f"claude_qa{qa_suffix}.md") or ""

    row = metrics_mod.collect_run(repo_root, run_id)
    cost_so_far = row.get("total_cost_usd")
    elapsed_so_far = row.get("elapsed_seconds")

    escalation_packet_md = packet.render_escalation_packet(
        run_id=run_id, run_dir_rel=run_dir_rel,
        request_title=meta.get("request_title") or meta.get("request", ""),
        current_executor=meta.get("executor") or "CLAUDE",
        target_executor="OPUS",
        escalation_reason=decision.reason or decision.condition_id or "",
        original_goal=req.goal or meta.get("request", ""),
        confirmed_requirements=req.requirements or [],
        do_not_change=req.do_not_change or [],
        attempts=attempts,
        changed_files=changed_files,
        # Best-effort: agent-flow does not do call-graph analysis, so
        # relevant_files/functions default to the changed-files list. A
        # human can enrich this before actually approving the escalation.
        relevant_files=changed_files,
        relevant_functions=[],
        current_diff_summary=diff_stat,
        failing_tests=[f"{failed_desc}（{run_dir_rel}/tests.logを参照。個別テスト名は未解析）"],
        tests_still_passing=f"passed={counts.get('passed')}" if counts.get("passed") is not None else "(不明)",
        sonnet_findings=f"{run_dir_rel}/claude_qa{qa_suffix}.md を参照",
        canonical_rules=list((config.get("context", {}) or {}).get("rules", [])),
        known_non_causes=[],
        constraints=[
            "破壊的なgit操作を行わない",
            "do_not_changeに記載された項目を変更しない",
            "確定していない仕様を新たに決めない（仕様不明はHUMAN_REQUIREDへ）",
        ],
    )
    runstore.write_run_file(repo_root, run_id, "escalation_packet.md", escalation_packet_md)

    policy = meta.get("model_policy") or config_mod.build_model_policy(repo_root, config, cli_model=None)

    # v0.5: also produce the generic model_transition_packet.md + context
    # accounting for this Sonnet->Opus handoff. escalation_packet.md above
    # remains the primary artifact `agent-flow escalate` reads; this is the
    # same "compressed handoff, never full conversation" content in the
    # direction-agnostic shape other transitions (e.g. a future Opus->Sonnet
    # reverse handoff) will reuse.
    _write_model_transition_packet(
        repo_root, run_id, from_model=policy["default"], to_model=policy["escalation"],
        reason=decision.reason or decision.condition_id or "",
        req=req, current_state=f"executor={meta.get('executor')}, preflight_risk={meta.get('preflight_risk')}",
        changed_files=changed_files, relevant_files=changed_files, relevant_functions=[],
        current_diff_summary=diff_stat,
        failing_tests=[f"{failed_desc}（{run_dir_rel}/tests.logを参照）"],
        tests_passing=f"passed={counts.get('passed')}" if counts.get("passed") is not None else "(不明)",
        previous_agent_findings=f"{run_dir_rel}/claude_qa{qa_suffix}.md を参照",
        canonical_rules=list((config.get("context", {}) or {}).get("rules", [])),
        open_implementation_problem=decision.reason or "",
    )

    review = packet.render_escalation_review_packet(
        run_id=run_id, request_title=meta.get("request_title") or meta.get("request", ""),
        sonnet_attempts=round_num, tests_passed=counts.get("passed"), tests_failed=counts.get("failed"),
        cost_so_far=cost_so_far, reason=decision.reason or "", failing_tests=[str(failed_desc)],
        initial_risk=meta.get("preflight_risk"), fallback_used=bool(meta.get("fast_path_fallback")),
    )
    runstore.archive_if_changed(repo_root, run_id, "chatgpt_review_packet.md", review)
    runstore.write_run_file(repo_root, run_id, "chatgpt_review_packet.md", review)

    state = escalation.build_escalation_state(
        candidate=True, from_model=policy["default"], to_model=policy["escalation"],
        reason=decision.reason, sonnet_attempts=round_num,
    )
    runstore.update_metadata(
        repo_root, run_id, escalation=state,
        cost_before_escalation=cost_so_far, elapsed_before_escalation=elapsed_so_far,
        final_status="ESCALATION_READY",
    )
    runstore.mark_step(repo_root, run_id, "qa", "escalation_ready", condition=decision.condition_id)
    _print(f"ESCALATION_READY: {decision.reason}")
    _print(f"  Escalation Packet: {run_dir_rel}/escalation_packet.md")
    _print(f"  Model Transition Packet: {run_dir_rel}/model_transition_packet.md")
    _print(f"  実行するには（実Opus呼び出しは別途承認が必要）: agent-flow escalate {run_id}")


# ---------------------------------------------------------------------------
# argument parser
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agent-flow", description="Local AI work orchestrator for HEX FRONT 1947")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="現在の状態を表示").set_defaults(func=cmd_status)

    p_new = sub.add_parser("new", help="新しいrunを作成（Request Packet対応）")
    p_new.add_argument("request", nargs="?", default=None, help="要求文またはRequest Packetを直接指定（省略時はstdin）")
    p_new.add_argument("--file", default=None, help="Request Packetをファイルから読み込む")
    p_new.add_argument("--clipboard", action="store_true", help="Request Packetをクリップボードから読み込む")
    p_new.add_argument("--model", default=None, help="このrunのmodel policyをlockする際のdefault model（省略時はconfig）")
    p_new.set_defaults(func=cmd_new)

    def add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--run", default=None, help="対象run ID（省略時は最新run）")
        p.add_argument("--dry-run", action="store_true", help="AIを実行せずプロンプト生成のみ行う")
        p.add_argument("--model", default=None, help="AI呼び出しに使うmodel（省略時はCLIのデフォルト）")
        p.add_argument(
            "--profile", choices=["safe", "manual", "auto"], default=None,
            help="権限プロファイル（省略時は.agent-flow.jsonのpermissions.profile、既定はmanual）",
        )

    p_plan = sub.add_parser("plan", help="Claude plannerによる調査・振り分け")
    add_common(p_plan)
    p_plan.set_defaults(func=cmd_plan)

    p_impl = sub.add_parser("implement", help="Claude または Codex による実装")
    add_common(p_impl)
    p_impl.add_argument("--no-codex", action="store_true", help="CODEX判定でもCLAUDEで実装する")
    p_impl.add_argument("--claude-only", action="store_true", help="--no-codexと同義")
    p_impl.set_defaults(func=cmd_implement)

    p_qa = sub.add_parser("qa", help="Claude QA")
    add_common(p_qa)
    p_qa.set_defaults(func=cmd_qa)

    p_report = sub.add_parser("report", help="最終報告の作成")
    p_report.add_argument("--run", default=None)
    p_report.add_argument("--chatgpt", action="store_true", help="ChatGPT Review Packetを標準出力（またはclipboard）へ")
    p_report.add_argument("--clipboard", action="store_true", help="--chatgptと併用: clipboardへコピー")
    p_report.set_defaults(func=cmd_report)

    p_resume = sub.add_parser("resume", help="HUMAN_REQUIREDで停止したrunに人間の回答を反映して再開")
    p_resume.add_argument("run_id")
    p_resume.add_argument("--file", default=None, help="回答をファイルから読み込む")
    p_resume.add_argument("--clipboard", action="store_true", help="回答をクリップボードから読み込む")
    p_resume.add_argument("--dry-run", action="store_true")
    p_resume.add_argument("--model", default=None)
    p_resume.add_argument("--profile", choices=["safe", "manual", "auto"], default=None)
    p_resume.add_argument(
        "--accept-baseline", action="store_true",
        help="EXTERNAL_CHANGE_DETECTEDで停止したrunについて、現在の状態を新しいbaselineとして承認する",
    )
    p_resume.set_defaults(func=cmd_resume)

    p_escalate = sub.add_parser(
        "escalate",
        help="ESCALATION_CANDIDATEのrunを承認する（--executeで実際にOpusを起動）",
    )
    p_escalate.add_argument("run_id")
    p_escalate.add_argument("--model", default=None, help="Opus役として使うmodel（既定: config.models.escalation = opus）")
    p_escalate.add_argument(
        "--execute", action="store_true",
        help="承認だけでなく、実際にOpusを新規独立invocationとして起動する（Managed Escalation, v0.6）",
    )
    p_escalate.set_defaults(func=cmd_escalate)

    p_reconcile = sub.add_parser(
        "reconcile",
        help="AI呼び出し済み・テストPASS済みだが確定できなかったrunを、AIを再呼び出しせず再検証して確定する（v0.6.2）",
    )
    p_reconcile.add_argument("run_id")
    p_reconcile.set_defaults(func=cmd_reconcile)

    p_bstrat = sub.add_parser(
        "benchmark-strategies", help="設定済みのbenchmark strategy一覧を表示する（v0.7、実AI呼び出しなし）",
    )
    p_bstrat.set_defaults(func=cmd_benchmark_strategies)

    p_bimport = sub.add_parser(
        "benchmark-import", help="実行済みrunをbenchmark記録として取り込む（v0.7、実AI呼び出しなし）",
    )
    p_bimport.add_argument("run_id")
    p_bimport.add_argument("--strategy", required=True, help="benchmark.strategiesのキー")
    p_bimport.add_argument("--task-class", required=True, choices=list(benchmark.TASK_CLASSES))
    p_bimport.add_argument("--task-id", default=None, help="省略時はrun_idをそのまま使う")
    p_bimport.add_argument("--order", type=int, default=None, help="budget simulationでの実行順序")
    p_bimport.add_argument("--cache-status", default=None)
    p_bimport.add_argument("--environment", default=None)
    p_bimport.add_argument("--environment-id", default=None, help="A/B比較の妥当性判定に使う安定識別子")
    p_bimport.add_argument("--execution-node", default=None)
    p_bimport.add_argument("--machine-id", default=None)
    p_bimport.add_argument("--cpu", default=None)
    p_bimport.add_argument("--gpu", default=None)
    p_bimport.add_argument("--vram", default=None)
    p_bimport.add_argument("--local-or-remote", default=None, choices=["local", "remote", None])
    p_bimport.set_defaults(func=cmd_benchmark_import)

    p_breport = sub.add_parser(
        "benchmark-report", help="strategy別にbenchmark記録を集計する（v0.7、実AI呼び出しなし）",
    )
    p_breport.add_argument("--strategy", required=True)
    p_breport.add_argument(
        "--source", choices=list(benchmark.VALID_SOURCES), default=None,
        help="measured/fixture/simulatedが混在する場合は指定必須（混在集計は行わない）",
    )
    p_breport.add_argument("--budget", type=float, action="append", default=None, help="複数指定可（既定: config）")
    p_breport.set_defaults(func=cmd_benchmark_report)

    p_creduce = sub.add_parser(
        "context-reduce",
        help="決定論的処理でrunのRequest Packetから関連候補ファイルを絞り込む（v0.8、read-only・実AI呼び出しなし）",
    )
    p_creduce.add_argument("run_id")
    p_creduce.set_defaults(func=cmd_context_reduce)

    p_preprocess = sub.add_parser(
        "preprocess-log",
        help="決定論的処理(+設定済みならlocal/remote enhancement)でrunのログから構造化findingsを抽出する（v0.8.5、実AI呼び出しなし）",
    )
    p_preprocess.add_argument("run_id")
    p_preprocess.add_argument("--file", default=None, help="run directory内の対象ログファイル名（既定: tests.log）")
    p_preprocess.set_defaults(func=cmd_preprocess_log)

    p_doctor = sub.add_parser(
        "doctor",
        help="環境診断（read-only、v0.9）: git/python/node/npm/ripgrep/claude/codex/設定済みlocal runtime/GPU参考情報/commandsを確認する。自動installやOS変更は一切行わない",
    )
    p_doctor.add_argument("--json", action="store_true", help="人間可読の代わりにJSONで出力する")
    p_doctor.set_defaults(func=cmd_doctor)

    p_dashboard = sub.add_parser(
        "dashboard",
        help="read-onlyのLocal Dashboardを起動する（v0.9、既定でlocalhostのみbind。run開始・AI呼び出し・git操作は一切しない）",
    )
    p_dashboard.add_argument("--host", default=None, help=f"既定: {dashboard.HOST_DEFAULT}（loopback以外は--allow-remote必須）")
    p_dashboard.add_argument("--port", type=int, default=None, help=f"既定: {dashboard.PORT_DEFAULT}")
    p_dashboard.add_argument(
        "--allow-remote", action="store_true",
        help="non-loopback hostへのbindを明示的に許可する（Dashboardは認証を持たずartifactを無redactionで表示するため自己責任機能）",
    )
    p_dashboard.set_defaults(func=cmd_dashboard)

    p_metrics = sub.add_parser("metrics", help="run単位のmetricsを比較可能な表にする")
    p_metrics.add_argument("--run", action="append", default=None, help="対象run ID（複数指定可）")
    p_metrics.add_argument("--all", action="store_true", help="全runを対象にする")
    p_metrics.add_argument("--compare", nargs=2, metavar=("RUN_A", "RUN_B"), default=None)
    p_metrics.add_argument("--format", choices=["md", "tsv", "json"], default="md")
    p_metrics.add_argument("--no-log-scan", action="store_true", help="invokeログからのトークン復元を行わない")
    p_metrics.set_defaults(func=cmd_metrics)

    p_experiment = sub.add_parser("experiment", help="A/B比較実験（baseline workflow vs fast path）")
    exp_sub = p_experiment.add_subparsers(dest="experiment_cmd", required=True)
    p_ab = exp_sub.add_parser("ab", help="同一Request・同一baselineでA/Bを逐次実行する")
    p_ab.add_argument("--baseline-repo", required=True, help="実験用のcleanなgitリポジトリ")
    p_ab.add_argument("--request-file", required=True, help="Request Packetファイル")
    p_ab.add_argument("--out", default="./ab_results", help="結果の出力先ディレクトリ")
    p_ab.add_argument("--repeats", type=int, default=1, help="A/Bを何セット実行するか")
    p_ab.add_argument("--order", choices=["alternate", "fixed"], default="alternate")
    p_ab.add_argument("--cooldown-seconds", type=int, default=None,
                      help="arm間の待機秒数（既定330秒。prompt cacheの緩和用）")
    p_ab.add_argument("--model", default="sonnet",
                      help="両armに明示指定するmodel（既定: sonnet。CLIデフォルト任せにしない）")
    p_ab.add_argument("--cleanup", action="store_true", help="終了後にworktreeを削除する（--forceは使いません）")
    p_ab.add_argument("--dry-run", action="store_true", help="AIを呼ばず、実行計画とコマンドのみ表示")
    p_ab.set_defaults(func=cmd_experiment)

    p_export = exp_sub.add_parser(
        "export", help="run計測結果をprivacy-safeなJSONとしてexportする（ソースコード・prompt本文・secretsは含めない）",
    )
    p_export.add_argument("--run", action="append", default=None, help="対象run_id（複数指定可）")
    p_export.add_argument("--all", action="store_true", help="全runを対象にする")
    p_export.add_argument("--out", default=None, help="出力先ファイル（省略時は標準出力）")
    p_export.set_defaults(func=cmd_experiment)

    p_deadline = sub.add_parser("deadline", help="実時計ベースの長時間run締切チェック（AI自身の時間感覚に依存しない）")
    p_deadline.add_argument("--started-at", required=True, help="run開始時刻（ISO8601、例: 2026-09-13T20:00:00+0900）")
    p_deadline.add_argument("--hours", type=float, required=True, help="run全体の予定時間（時間単位）")
    p_deadline.add_argument("--reserve-minutes", type=float, default=30.0,
                            help="締切直前に新規タスクを止めてfinalize（tests/report）に充てる分数（既定30分）")
    p_deadline.add_argument("--now", default=None, help="現在時刻を明示指定（省略時は実時計を使用、主にテスト用）")
    p_deadline.add_argument("--json", action="store_true", help="JSON形式で出力")
    p_deadline.set_defaults(func=cmd_deadline)

    sub.add_parser("selftest", help="オーケストレーター自身のテストを実行").set_defaults(func=cmd_selftest)

    p_pause = sub.add_parser("pause", help="runを一時停止する（v0.12。provider quota枯渇時は自動でも実行される）")
    p_pause.add_argument("--run", default=None, help="対象run_id（省略時は現在のrun）")
    p_pause.add_argument("--reason", default=None, help="一時停止理由（省略時は'manual pause'）")
    p_pause.set_defaults(func=cmd_pause)

    p_continue = sub.add_parser("continue", help="PAUSED状態のrun/sessionを再開する（v0.12/v0.13。HUMAN_REQUIRED用のresumeとは別）")
    p_continue.add_argument("--run", default=None, help="対象run_id（省略時は現在のrun）")
    p_continue.add_argument("--session", action="store_true", help="run単位ではなくsession（long-run全体）のactive budget gateを再開する")
    p_continue.set_defaults(func=cmd_continue)

    p_task = sub.add_parser(
        "task",
        help="Conversational Task Intake（v0.1）: 会話 -> Task Proposal -> Approval -> Frozen Spec -> Request Packet",
    )
    task_sub = p_task.add_subparsers(dest="task_cmd", required=True)

    def add_task_fields(p: argparse.ArgumentParser) -> None:
        p.add_argument("--file", default=None, help="fieldをJSON objectとして記載したファイル（個別flagより優先）")
        p.add_argument("--title", default=None)
        p.add_argument("--goal", default=None)
        p.add_argument("--requirement", action="append", default=None, help="複数指定可。指定時は既存requirementsを置き換える")
        p.add_argument("--do-not-change", action="append", default=None, help="複数指定可。指定時は既存do_not_changeを置き換える")
        p.add_argument("--acceptance", action="append", default=None, help="複数指定可。指定時は既存acceptanceを置き換える")
        p.add_argument("--risk-hint", choices=list(task_intake.VALID_RISK_HINTS), default=None)
        p.add_argument("--open-question", action="append", default=None, help="複数指定可。指定時は既存open_questionsを置き換える")
        p.add_argument("--notes", default=None)

    p_task_create = task_sub.add_parser("create", help="新しいTask Proposalを作成する（goal未指定ならDISCUSSING状態）")
    add_task_fields(p_task_create)
    p_task_create.set_defaults(func=cmd_task)

    p_task_show = task_sub.add_parser("show", help="Task Proposalを表示する（省略時は現在のtask）")
    p_task_show.add_argument("task_id", nargs="?", default=None)
    p_task_show.add_argument("--json", action="store_true")
    p_task_show.set_defaults(func=cmd_task)

    p_task_list = task_sub.add_parser("list", help="全taskを一覧表示する")
    p_task_list.set_defaults(func=cmd_task)

    p_task_revise = task_sub.add_parser("revise", help="Task Proposalを更新する（version増加、変更履歴を記録）")
    p_task_revise.add_argument("task_id", nargs="?", default=None)
    add_task_fields(p_task_revise)
    p_task_revise.set_defaults(func=cmd_task)

    p_task_reject = task_sub.add_parser("reject", help="PROPOSED状態のtaskへ修正を要求する（NEEDS_REVISIONへ）")
    p_task_reject.add_argument("task_id", nargs="?", default=None)
    p_task_reject.add_argument("--reason", default=None)
    p_task_reject.set_defaults(func=cmd_task)

    p_task_approve = task_sub.add_parser(
        "approve",
        help="PROPOSED状態のtaskを承認してExecution Specをfreezeする（open_questions未解決なら拒否。AI実行は開始しない）",
    )
    p_task_approve.add_argument("task_id", nargs="?", default=None)
    p_task_approve.set_defaults(func=cmd_task)

    p_task_history = task_sub.add_parser("history", help="taskのrevision/approval履歴を表示する")
    p_task_history.add_argument("task_id", nargs="?", default=None)
    p_task_history.set_defaults(func=cmd_task)

    p_task_to_packet = task_sub.add_parser(
        "to-packet",
        help="APPROVED済みtaskのFrozen SpecをRequest Packet形式へ変換する（`agent-flow new --file`へ渡せる）",
    )
    p_task_to_packet.add_argument("task_id", nargs="?", default=None)
    p_task_to_packet.add_argument("--out", default=None, help="出力先ファイル（省略時は標準出力）")
    p_task_to_packet.set_defaults(func=cmd_task)

    p_task_import = task_sub.add_parser(
        "import",
        help="外部フロントエンド（ChatGPT等）が生成したExchange Envelope（schema_version付きJSON）からTask Proposalを作成する（--fileまたは標準入力）",
    )
    p_task_import.add_argument("--file", default=None, help="Exchange EnvelopeをJSONファイルから読み込む（省略時は標準入力）")
    p_task_import.set_defaults(func=cmd_task_import)

    p_pilot = sub.add_parser(
        "pilot",
        help="Codex-only External Pilot（v0.1）: Claude非依存でagent-flowの計測/context削減機能を使う最小構成",
    )
    pilot_sub = p_pilot.add_subparsers(dest="pilot_cmd", required=True)

    p_pilot_init = pilot_sub.add_parser(
        "init", help="project-localな.agent-flow.jsonへPilot設定を書き込む（git操作なし）",
    )
    p_pilot_init.add_argument("--codex-model", default=None, help="Codex呼び出しへ適用するmodel（例: gpt-5.6-sol）")
    p_pilot_init.add_argument(
        "--codex-effort", default=None, choices=list(pilot.VALID_REASONING_EFFORTS),
        help="Codex呼び出しへ適用するreasoning effort",
    )
    p_pilot_init.add_argument(
        "--allow-claude", action="store_true",
        help="Claudeへのfallbackを許可する（既定はclaude_disabled=trueでClaude呼び出し0件を維持）",
    )
    p_pilot_init.set_defaults(func=cmd_pilot)

    p_pilot_doctor = pilot_sub.add_parser(
        "doctor", help="Pilot開始前のread-only preflight確認（Codex CLI/書き込み権限/設定を確認）",
    )
    p_pilot_doctor.set_defaults(func=cmd_pilot)

    p_pilot_run = pilot_sub.add_parser(
        "run", help="Codex-onlyでtaskを実行する（Claudeが必要と判定された場合は自動実行せず停止する）",
    )
    p_pilot_run.add_argument("request", nargs="?", default=None, help="要求文またはRequest Packet（省略時はstdin）")
    p_pilot_run.add_argument("--file", default=None, help="Request Packetをファイルから読み込む")
    p_pilot_run.add_argument("--dry-run", action="store_true", help="AIを実行せずプロンプト生成のみ行う")
    p_pilot_run.set_defaults(func=cmd_pilot)

    p_unattended = sub.add_parser(
        "unattended",
        help="Deadline-Aware Unattended Run（v0.1）: 不在時間窓の中で安全に作業し、確実に終了処理へ移行するsession管理",
    )
    unattended_sub = p_unattended.add_subparsers(dest="unattended_cmd", required=True)

    def add_unattended_params(p: argparse.ArgumentParser) -> None:
        p.add_argument("--absence-window", required=True, help="不在可能時間（例: 10h）。hard deadline = 現在時刻 + この値")
        p.add_argument("--max-active-work", required=True, help="最大実作業時間（active budget、例: 5h）")
        p.add_argument("--finalization-reserve", default=None,
                       help=f"終了処理のために確保する時間（例: 30m。既定: {_UNATTENDED_DEFAULT_FINALIZATION_RESERVE}）")
        p.add_argument("--max-capacity-wait", default=None,
                       help=f"provider容量回復待ちを許容する最大時間（例: 3h。既定: {_UNATTENDED_DEFAULT_MAX_CAPACITY_WAIT}）")

    p_unattended_preview = unattended_sub.add_parser(
        "preview", help="何も書き込まずに判定結果だけを確認する（dry-run）",
    )
    add_unattended_params(p_unattended_preview)
    p_unattended_preview.set_defaults(func=cmd_unattended)

    p_unattended_start = unattended_sub.add_parser(
        "start", help="unattended sessionを実際に開始する（.session_time_control.jsonへ書き込み）",
    )
    add_unattended_params(p_unattended_start)
    p_unattended_start.add_argument("--force", action="store_true", help="既存の進行中sessionを上書きする")
    p_unattended_start.set_defaults(func=cmd_unattended)

    p_unattended_status = unattended_sub.add_parser(
        "status", help="現在のunattended session状態を表示する（read-only）",
    )
    p_unattended_status.set_defaults(func=cmd_unattended)

    p_unattended_supervise = unattended_sub.add_parser(
        "supervise",
        help="foreground supervisor: 1回の起動でWAITING_FOR_CAPACITY→RUNNING→FINALIZING→SAFE_STOPまで管理する"
             "（cron/daemon不要。Ctrl+Cで安全に停止可能。1 session = 1 task）",
    )
    add_unattended_params(p_unattended_supervise)
    p_unattended_supervise.add_argument("request", nargs="?", default=None, help="実行するtask（省略時は--file必須）")
    p_unattended_supervise.add_argument("--file", default=None, help="taskをRequest Packetファイルから読み込む")
    p_unattended_supervise.add_argument("--force", action="store_true", help="既存の未完了session/着手済みtaskを上書きする")
    p_unattended_supervise.set_defaults(func=cmd_unattended)

    p_resource = sub.add_parser(
        "resource",
        help="provider resource stateの確認・設定（remaining_capacity_hint/reset_at、Reset-Aware Resource Rebalance v1用）",
    )
    resource_sub = p_resource.add_subparsers(dest="resource_cmd", required=True)
    resource_sub.add_parser("status", help="provider resource stateを表示する").set_defaults(func=cmd_resource)
    p_res_set = resource_sub.add_parser("set", help="providerのresource stateを設定する")
    p_res_set.add_argument("provider", choices=list(config_mod.VALID_PROVIDERS), help="対象provider")
    p_res_set.add_argument("--capacity", choices=list(config_mod.VALID_CAPACITY_HINTS), default=None,
                           help="remaining_capacity_hint（low/medium/high/unknown）")
    p_res_set.add_argument("--reset-at", default=None, help="次回reset時刻（ISO-8601、例: 2026-09-14T18:00:00+0900）")
    p_res_set.add_argument("--reset-in", default=None, help="次回resetまでの相対時間（例: 6h, 2d, 30m）")
    p_res_set.set_defaults(func=cmd_resource)
    p_res_clear = resource_sub.add_parser("clear", help="providerのresource stateをクリアする")
    p_res_clear.add_argument("provider", choices=list(config_mod.VALID_PROVIDERS), help="対象provider")
    p_res_clear.set_defaults(func=cmd_resource)

    p_res_schedule = resource_sub.add_parser(
        "schedule",
        help="providerの週次reset scheduleを登録する（v1.2。一度登録すればreset_atの毎週手入力が不要になる）",
    )
    schedule_sub = p_res_schedule.add_subparsers(dest="schedule_cmd", required=True)
    p_sched_set = schedule_sub.add_parser("set", help="providerの週次reset scheduleを登録・更新する")
    p_sched_set.add_argument("provider", choices=list(config_mod.VALID_PROVIDERS), help="対象provider")
    p_sched_set.add_argument(
        "--weekday", required=True, choices=list(reset_schedule.WEEKDAY_NAMES),
        help="reset曜日（例: sunday）",
    )
    p_sched_set.add_argument("--time", required=True, help="reset時刻（HH:MM、24時間表記、例: 18:00）")
    p_sched_set.add_argument("--timezone", required=True, help="IANA tz database名（例: Asia/Tokyo）")
    p_sched_set.add_argument(
        "--after-reset-capacity", choices=list(config_mod.VALID_CAPACITY_HINTS), default=None,
        help="reset直後のcapacityとして扱う値（未指定ならreset後はUNKNOWNのまま、推測しない）",
    )
    p_sched_set.set_defaults(func=cmd_resource)
    schedule_sub.add_parser("status", help="登録済みのreset scheduleと次回resetを表示する").set_defaults(func=cmd_resource)
    p_sched_clear = schedule_sub.add_parser("clear", help="providerのreset scheduleを削除する（手動管理に戻る）")
    p_sched_clear.add_argument("provider", choices=list(config_mod.VALID_PROVIDERS), help="対象provider")
    p_sched_clear.set_defaults(func=cmd_resource)

    sub.add_parser("lock-status", help="ロック状態を表示").set_defaults(func=cmd_lock_status)
    p_unlock = sub.add_parser("unlock", help="ロックを解除")
    p_unlock.add_argument("--force", action="store_true", help="稼働中プロセスのロックも強制解除")
    p_unlock.set_defaults(func=cmd_unlock)

    p_run = sub.add_parser("run", help="new -> plan -> implement -> qa -> report を一括実行")
    p_run.add_argument("request", nargs="?", default=None)
    p_run.add_argument("--file", default=None, help="Request Packetをファイルから読み込む")
    p_run.add_argument("--clipboard", action="store_true", help="Request Packetをクリップボードから読み込む")
    p_run.add_argument("--auto", action="store_true", help="承認ゲートを省略")
    p_run.add_argument("--stop-after-plan", action="store_true")
    p_run.add_argument("--no-codex", action="store_true")
    p_run.add_argument("--claude-only", action="store_true")
    p_run.add_argument("--claude", action="store_true", help="--claude-onlyと同義（Claude単独フロー）")
    p_run.add_argument("--dry-run", action="store_true")
    p_run.add_argument("--model", default=None)
    p_run.add_argument(
        "--mode", choices=["auto", "baseline", "fast"], default=None,
        help="auto=preflight判定に従う / baseline=常に通常workflow / fast=LOW時のみfast path（LOW以外は拒否）",
    )
    p_run.set_defaults(func=cmd_run)

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except FileNotFoundError as exc:
        _print(str(exc))
        return 1
    except SystemExit:
        raise
    except gitutil.GitError as exc:
        _print(f"gitエラー: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
