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

from . import provider_health, reset_schedule, resource_rebalance, run_time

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


@dataclass(frozen=True)
class CapacityDecision:
    state: str  # run_time.RUNNING | run_time.WAITING_FOR_CAPACITY
    wait_until: Optional[str]
    reason: str
    # Both providers' reset_pressure, for visibility (status/preview) --
    # never used to justify anything beyond what `reason` already says.
    pressures: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "state": self.state, "wait_until": self.wait_until, "reason": self.reason,
            "pressures": {k: v.to_dict() for k, v in self.pressures.items()},
        }


def _is_usable(pressure, health) -> bool:
    if health is not None and health.blocks_opportunistic_routing:
        return False
    return pressure.capacity_hint != "low"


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
    return _is_usable(claude_p, healths.get("claude")) or _is_usable(codex_p, healths.get("codex"))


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

    if _is_usable(claude_p, healths.get("claude")) or _is_usable(codex_p, healths.get("codex")):
        return CapacityDecision(
            state=run_time.RUNNING, wait_until=None,
            reason="少なくとも1つのproviderが現在利用可能（capacity_hintがlowではない）なため、すぐ開始します",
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
