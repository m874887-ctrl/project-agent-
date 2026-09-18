"""Deadline-Aware Unattended Run (v0.1).

The goal is not "run AI unsupervised for N hours" -- it is "make
progress inside a human-absence window while respecting provider
availability, and stop safely well before the human is expected back."

This is a thin layer over machinery that already exists, not a new
state machine:

  - WAITING_FOR_CAPACITY / RUNNING / FINALIZING are all states of the
    SAME session-level `run_time.RunTimeState` that v0.13's
    `.session_time_control.json` already used for RUNNING/PAUSED/
    FINALIZING -- this module adds exactly one new state
    (WAITING_FOR_CAPACITY, see run_time.py) and a deterministic,
    rule-based function that decides which of the two starting states
    a session should begin in.
  - The actual RUNNING -> FINALIZING transition, and the refusal to
    start new work past the hard deadline or the active-time budget,
    were already fully implemented in v0.13's `cli._check_session_gate`
    (called every time `agent-flow new`/`run`/`pilot run` tries to
    start a task) -- this module does not reimplement that, it only
    teaches the same gate to also recognize WAITING_FOR_CAPACITY (see
    cli.py's edit to `_check_session_gate`).
  - There is no background process, daemon, or scheduler here, and
    this module never starts one. An unattended stretch is realized by
    a human (or a simple external loop/cron the human sets up
    themselves) periodically invoking an ordinary agent-flow command
    (`agent-flow pilot run "..."` or `agent-flow run ...`) -- each such
    call already passes through the session gate, which is where
    WAITING_FOR_CAPACITY -> RUNNING, and RUNNING -> FINALIZING, both
    actually happen. See docs/AGENT_FLOW.md's v0.1 section for the
    recommended external loop shape.
  - Exactly one provider is ever active at a time -- this was already
    true of every execution path in this project (routing.py picks one
    provider per task; nothing here introduces parallel Claude+Codex
    editing of the same repo).
  - A provider that fails mid-task is already handled by the existing
    provider_fallback.py (FALLBACK once, then PAUSE -- never an
    infinite retry loop) and provider_health.py (a definitively broken
    provider is never opportunistically routed to). Nothing here builds
    a second, competing failure-handling path.

WAITING_FOR_CAPACITY decision (v0.1, deliberately simple rule-based
logic, not a prediction model):

  1. If at least one provider looks usable right now (not a
     definitively broken provider_health status, and its
     remaining_capacity_hint is not explicitly "low"), start RUNNING
     immediately. "unknown" capacity is treated as usable, not as a
     reason to wait -- an unset hint must never become a reason to
     stall (same "never let unknown behave like a constraint that was
     never actually asserted" rule routing.py already follows for
     budget_hint).
  2. Otherwise, look at the soonest configured provider reset (via
     resource_rebalance.reset_pressure()'s hours_until_reset -- itself
     already reset-schedule-aware, see reset_schedule.py). If none is
     configured, or the soonest one is farther away than
     max_capacity_wait allows, or waiting would eat into the absence
     window enough that there would not be enough time left for both
     max_active_work and the finalization reserve afterward, start
     RUNNING immediately anyway -- waiting must never become
     "wait for both providers to recover no matter the cost."
  3. Only when waiting is both possible (a reset is coming) and worth
     it (leaves enough time afterward) does the session actually begin
     in WAITING_FOR_CAPACITY, with wait_until set to that reset time.

The hard deadline always wins over any of this: if the deadline has
already passed at decision time, the session goes straight to
FINALIZING and never starts RUNNING or WAITING_FOR_CAPACITY at all.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional

from . import config as config_mod, provider_health, reset_schedule, resource_rebalance, run_time

ISO_FMT = run_time.ISO_FMT
_DURATION_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*(h|d|m)$", re.IGNORECASE)


def parse_duration_minutes(value: str) -> float:
    """Accepts the same "6h"/"2d"/"30m" shape config.py's own
    parse_relative_time() already accepts for reset_at values -- kept
    as a small, self-contained parser here (rather than importing
    config.py's private regex) because this one returns a duration in
    minutes, not an absolute timestamp; the two are different enough
    return shapes that sharing the implementation would mean one of
    the two callers unpacking a result it doesn't want."""
    m = _DURATION_RE.match(value.strip())
    if not m:
        raise ValueError(f"時間の形式が不正です: {value!r}（例: 10h, 90m, 1d）")
    amount = float(m.group(1))
    unit = m.group(2).lower()
    if unit == "h":
        return amount * 60.0
    if unit == "d":
        return amount * 1440.0
    return amount  # "m"


def _parse_now(now: Optional[str]) -> datetime:
    if now is None:
        return datetime.now().astimezone()
    return datetime.strptime(now, ISO_FMT)


KNOWN_USABLE = "known_usable"
KNOWN_LOW = "known_low"
UNKNOWN_PROBE = "unknown"


@dataclass(frozen=True)
class CapacityDecision:
    state: str  # run_time.RUNNING | run_time.WAITING_FOR_CAPACITY
    wait_until: Optional[str]
    reason: str
    # KNOWN_USABLE / UNKNOWN_PROBE / KNOWN_LOW -- WHY state==RUNNING was
    # chosen (meaningless when state==WAITING_FOR_CAPACITY, always
    # KNOWN_LOW there since neither provider was usable). Kept distinct
    # from `reason` (prose) so a test/caller can assert on this without
    # string-matching Japanese text -- see classify_provider()'s
    # docstring for why UNKNOWN_PROBE must never collapse into
    # KNOWN_USABLE here.
    basis: str = KNOWN_LOW
    # Both providers' reset_pressure, for visibility (status/preview) --
    # never used to justify anything beyond what `reason` already says.
    pressures: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "state": self.state, "wait_until": self.wait_until, "reason": self.reason,
            "basis": self.basis, "pressures": {k: v.to_dict() for k, v in self.pressures.items()},
        }


def classify_provider(
    config: dict, provider: str, pressure, health, *, now: Optional[str] = None,
) -> str:
    """One of KNOWN_USABLE / KNOWN_LOW / UNKNOWN_PROBE -- the tri-state
    distinction v0.1's original binary "usable or not" collapsed
    (First Live Run Hardening, see module docstring). A provider with
    capacity_hint "unknown" is never reported the same way as one
    confirmed "medium"/"high": both may currently let a session
    proceed to RUNNING, but the recorded *reason* for doing so must
    say which happened -- "a provider is known to have room" is a
    different, stronger claim than "nothing is known to be wrong, so
    we are trying" (see UNKNOWN_PROBE's use in decide_capacity_state).
    UNKNOWN is still never treated as failure/insufficient (capacity 0)
    either -- it is its own third value, not silently coerced to
    either KNOWN_USABLE or KNOWN_LOW.

    v0.1.2 (First Live Run Hardening follow-up, found via audit): a
    stale manual capacity_hint must not be trusted as if it were fresh
    -- config.is_resource_state_stale()'s existing 12-hour rule already
    flags this for human-facing display (`doctor`/`resource status`),
    but nothing gated the *decision* logic on it before now. Only
    applies when no reset_schedule is configured for `provider` -- a
    schedule-managed provider already has its own freshness handling
    (see reset_schedule.effective_resource_state's manual-vs-scheduled
    priority rule), so the 12-hour manual-only staleness check would be
    redundant/wrong there. A stale manual hint downgrades to
    UNKNOWN_PROBE, never silently to KNOWN_LOW -- staleness means "we
    can no longer trust this said anything," not "we now know it's
    insufficient."""
    if health is not None and health.blocks_opportunistic_routing:
        return KNOWN_LOW
    if config_mod.reset_schedule_config(config, provider) is None:
        if config_mod.is_resource_state_stale(config, provider, now=now) is True:
            return UNKNOWN_PROBE
    if pressure.capacity_hint == "low":
        return KNOWN_LOW
    if pressure.capacity_hint in ("medium", "high"):
        return KNOWN_USABLE
    return UNKNOWN_PROBE


def _is_usable(config: dict, provider: str, pressure, health, *, now: Optional[str] = None) -> bool:
    return classify_provider(config, provider, pressure, health, now=now) != KNOWN_LOW


def _hours_until_reset(config: dict, provider: str, *, now: Optional[str]) -> Optional[float]:
    """Time until `provider`'s next reset, independent of its current
    capacity_hint -- deliberately NOT resource_rebalance.reset_pressure()'s
    hours_until_reset, which only ever gets populated when capacity is
    already "high"/"medium" (that field answers "is there spare capacity
    worth reallocating", a different question from "will an exhausted
    provider recover soon"). reset_schedule.effective_resource_state()'s
    reset_at is the right source here: it resolves to the schedule-
    computed next reset when a schedule is configured, or the manual
    reset_at otherwise, in either case regardless of the current
    capacity_hint value."""
    state = reset_schedule.effective_resource_state(config, provider, now=now)
    raw_reset_at = state.get("reset_at")
    if not raw_reset_at:
        return None
    try:
        reset_dt = datetime.strptime(raw_reset_at, ISO_FMT)
    except (ValueError, TypeError):
        return None
    now_dt = _parse_now(now)
    hours = (reset_dt - now_dt).total_seconds() / 3600.0
    return hours if hours > 0 else None


def capacity_now_usable(config: dict, *, now: Optional[str] = None) -> bool:
    """Just the "is at least one provider usable right now" half of
    decide_capacity_state()'s rule -- used by cli._check_session_gate to
    re-evaluate a session already sitting in WAITING_FOR_CAPACITY,
    without needing the original absence-window/max-active-work/
    max-capacity-wait parameters again (those were only needed once, to
    decide wait_until in the first place; whether conditions have
    *improved since* only needs this simpler check)."""
    claude_p = resource_rebalance.reset_pressure(config, "claude", now=now)
    codex_p = resource_rebalance.reset_pressure(config, "codex", now=now)
    healths = provider_health.health_map()
    return (_is_usable(config, "claude", claude_p, healths.get("claude"), now=now)
            or _is_usable(config, "codex", codex_p, healths.get("codex"), now=now))


def decide_capacity_state(
    config: dict, *, now: Optional[str] = None,
    max_capacity_wait_minutes: float, absence_window_minutes: float,
    max_active_work_minutes: float, finalization_reserve_minutes: float,
) -> CapacityDecision:
    """Deterministic, rule-based, no AI call. See module docstring for
    the full rule. Always computes and returns both providers'
    reset_pressure (for visibility), even when the decision doesn't
    depend on the details."""
    claude_p = resource_rebalance.reset_pressure(config, "claude", now=now)
    codex_p = resource_rebalance.reset_pressure(config, "codex", now=now)
    pressures = {"claude": claude_p, "codex": codex_p}
    healths = provider_health.health_map()

    claude_class = classify_provider(config, "claude", claude_p, healths.get("claude"), now=now)
    codex_class = classify_provider(config, "codex", codex_p, healths.get("codex"), now=now)

    if KNOWN_USABLE in (claude_class, codex_class):
        usable_names = [p for p, c in (("claude", claude_class), ("codex", codex_class)) if c == KNOWN_USABLE]
        return CapacityDecision(
            state=run_time.RUNNING, wait_until=None, basis=KNOWN_USABLE,
            reason=f"少なくとも1つのprovider（{', '.join(usable_names)}）が既知のusable capacity"
                   f"（capacity_hintがmedium/high）を持つため、開始します",
            pressures=pressures,
        )

    if UNKNOWN_PROBE in (claude_class, codex_class):
        return CapacityDecision(
            state=run_time.RUNNING, wait_until=None, basis=UNKNOWN_PROBE,
            reason="known usableなproviderはありませんが、capacity_hintがunknownのproviderがあり、"
                   "情報不足のため試行します（0や十分とはみなしていません）",
            pressures=pressures,
        )

    candidates = [
        h for h in (
            _hours_until_reset(config, "claude", now=now),
            _hours_until_reset(config, "codex", now=now),
        ) if h is not None
    ]
    if not candidates:
        return CapacityDecision(
            state=run_time.RUNNING, wait_until=None,
            reason="両providerともcapacity不足ですが、reset時刻の情報がなく待つ根拠がないため、すぐ開始します",
            pressures=pressures,
        )

    soonest_hours = min(candidates)
    max_wait_hours = max_capacity_wait_minutes / 60.0
    if soonest_hours > max_wait_hours:
        return CapacityDecision(
            state=run_time.RUNNING, wait_until=None,
            reason=f"次のresetまで約{soonest_hours:.1f}時間で、待機許容時間（約{max_wait_hours:.1f}時間）を"
                   f"超えるため、待たずにすぐ開始します",
            pressures=pressures,
        )

    remaining_after_wait = absence_window_minutes - soonest_hours * 60.0
    required_after_wait = max_active_work_minutes + finalization_reserve_minutes
    if remaining_after_wait < required_after_wait:
        return CapacityDecision(
            state=run_time.RUNNING, wait_until=None,
            reason=(
                f"次のresetまで約{soonest_hours:.1f}時間待つと、不在時間窓の残りが"
                f"約{remaining_after_wait / 60.0:.1f}時間になり、最大実作業時間+finalization reserve"
                f"（約{required_after_wait / 60.0:.1f}時間）を確保できなくなるため、待たずにすぐ開始します"
            ),
            pressures=pressures,
        )

    now_dt = _parse_now(now)
    wait_until = (now_dt + timedelta(hours=soonest_hours)).strftime(ISO_FMT)
    return CapacityDecision(
        state=run_time.WAITING_FOR_CAPACITY, wait_until=wait_until,
        reason=f"両providerとも現在capacity不足ですが、約{soonest_hours:.1f}時間後にresetが見込まれ、"
               f"待った後も十分な作業時間が残るため、resetまで待機します",
        pressures=pressures,
    )


MIN_SLEEP_SECONDS = 5.0
MAX_SLEEP_SECONDS = 600.0  # 10 minutes -- an upper bound on how stale the
                            # supervisor's view of the world is allowed to
                            # get, not a target interval; see
                            # compute_sleep_seconds()'s docstring.


def compute_sleep_seconds(rt: "run_time.RunTimeState", *, now: Optional[str] = None) -> float:
    """First Live Run Hardening: how long the foreground supervisor
    should sleep before its next re-check while WAITING_FOR_CAPACITY --
    never busy-polling. Derived from real deadlines (wait_until,
    hard_deadline_at), not a fixed short interval: sleeps until
    whichever is soonest, clamped to [MIN_SLEEP_SECONDS,
    MAX_SLEEP_SECONDS] so a single sleep call is never longer than 10
    minutes (keeping the process responsive to a signal, and to a
    provider recovering earlier than wait_until predicted -- see
    unattended.capacity_now_usable, re-checked by the caller on every
    wake) and never shorter than 5 seconds (no tight loop even if a
    deadline is only moments away)."""
    now_dt = _parse_now(now)
    candidates = []
    if rt.wait_until:
        try:
            candidates.append((datetime.strptime(rt.wait_until, ISO_FMT) - now_dt).total_seconds())
        except (ValueError, TypeError):
            pass
    if rt.hard_deadline_at:
        try:
            candidates.append((datetime.strptime(rt.hard_deadline_at, ISO_FMT) - now_dt).total_seconds())
        except (ValueError, TypeError):
            pass
    if not candidates:
        return MAX_SLEEP_SECONDS
    soonest = min(c for c in candidates if c > 0) if any(c > 0 for c in candidates) else MIN_SLEEP_SECONDS
    return max(MIN_SLEEP_SECONDS, min(soonest, MAX_SLEEP_SECONDS))


# Foreground supervisor step outcomes (First Live Run Hardening, see
# module docstring). Deliberately a *pure* function (supervise_step,
# below) separate from any actual sleeping/signal-handling/task
# execution -- those side effects live only in cli.cmd_unattended_supervise,
# so the decision logic itself stays exactly as fake-clock-testable as
# everything else in this module, with no wall-clock sleep required to
# test it.
ACTION_CONTINUE = "continue"  # state changed; loop again immediately, no sleep
ACTION_SLEEP = "sleep"        # still WAITING_FOR_CAPACITY; sleep sleep_seconds, then re-check
ACTION_RUN_TASK = "run_task"  # state is RUNNING; caller should execute the one configured task now
ACTION_STOP = "stop"          # a terminal/no-further-action state (FINALIZING, or anything unexpected)


@dataclass(frozen=True)
class SuperviseStepResult:
    action: str
    rt: "run_time.RunTimeState"
    message: str
    sleep_seconds: Optional[float] = None


def supervise_step(rt: "run_time.RunTimeState", config: dict, *, now: Optional[str] = None) -> SuperviseStepResult:
    """One state-machine step for the foreground supervisor, given the
    session's current RunTimeState. Mutates and returns the same `rt`
    object in place (matching RunTimeState's own transition methods'
    convention) -- the caller is responsible for persisting it via
    runstore.save_session_time_control after every call, exactly like
    cli._check_session_gate already does for the non-supervisor path.

    This function never sleeps, never touches a signal, and never
    executes any task -- see ACTION_* above for what it asks the caller
    to do instead."""
    if rt.state == run_time.WAITING_FOR_CAPACITY:
        if rt.past_hard_deadline(now):
            rt.finalize(now)
            return SuperviseStepResult(
                ACTION_STOP, rt, "hard deadlineに到達したため、容量回復待ちのままFINALIZINGへ移行しました。",
            )
        if rt.capacity_wait_expired(now) or capacity_now_usable(config, now=now):
            rt.begin_active_work(now)
            return SuperviseStepResult(ACTION_CONTINUE, rt, "容量回復待ちを終了し、RUNNINGへ移行しました。")
        sleep_for = compute_sleep_seconds(rt, now=now)
        return SuperviseStepResult(
            ACTION_SLEEP, rt, f"容量回復待ち中です（待機予定: {rt.wait_until}）。",
            sleep_seconds=sleep_for,
        )

    if rt.state == run_time.RUNNING:
        if rt.past_hard_deadline(now):
            rt.finalize(now)
            return SuperviseStepResult(ACTION_STOP, rt, "hard deadlineに到達したため、FINALIZINGへ移行しました。")
        return SuperviseStepResult(ACTION_RUN_TASK, rt, "RUNNINGです。設定されたtaskを1回だけ実行します。")

    return SuperviseStepResult(
        ACTION_STOP, rt, f"session状態は{rt.state}です。これ以上supervisorが行うことはありません。",
    )


@dataclass(frozen=True)
class UnattendedParams:
    absence_window_minutes: float
    max_active_work_minutes: float
    finalization_reserve_minutes: float
    max_capacity_wait_minutes: float


def build_preview(config: dict, params: UnattendedParams, *, now: Optional[str] = None) -> dict:
    """Pure read-only "what would happen" report -- never writes
    anything, never mutates any session file. Used by both `unattended
    preview` (hypothetical parameters, no session yet) and `unattended
    status` (rendering the actually-persisted session alongside a fresh
    re-evaluation for comparison)."""
    now_dt = _parse_now(now)
    now_str = now_dt.strftime(ISO_FMT)
    hard_deadline_at = (now_dt + timedelta(minutes=params.absence_window_minutes)).strftime(ISO_FMT)

    past_deadline_already = False  # by construction: absence_window is always > 0 minutes from now
    decision = decide_capacity_state(
        config, now=now_str,
        max_capacity_wait_minutes=params.max_capacity_wait_minutes,
        absence_window_minutes=params.absence_window_minutes,
        max_active_work_minutes=params.max_active_work_minutes,
        finalization_reserve_minutes=params.finalization_reserve_minutes,
    )

    if decision.state == run_time.WAITING_FOR_CAPACITY:
        work_start_estimate = decision.wait_until
    else:
        work_start_estimate = now_str
    finalization_start_estimate = (
        _parse_now(work_start_estimate) + timedelta(minutes=params.max_active_work_minutes)
    ).strftime(ISO_FMT)

    return {
        "now": now_str,
        "hard_deadline_at": hard_deadline_at,
        "max_active_work_minutes": params.max_active_work_minutes,
        "finalization_reserve_minutes": params.finalization_reserve_minutes,
        "max_capacity_wait_minutes": params.max_capacity_wait_minutes,
        "decision": decision.to_dict(),
        "work_start_estimate": work_start_estimate,
        "finalization_start_estimate": finalization_start_estimate,
        "safe_stop_by": hard_deadline_at,
    }
