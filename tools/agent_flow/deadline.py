"""Wall-clock deadline tracking for a long unattended run.

Motivation: the 2026-09-13 "Night Ops" run was budgeted for 5 hours and
actually ran ~6h24m. The overrun happened because nothing outside the AI's
own sense of elapsed time was checked -- there was no independent, real
clock the orchestrating agent could query. This module is deliberately
stateless: every function takes real timestamps in and returns real
timestamps out, computed from `datetime.now()` (or an injected `now` for
testing), never from a step count, token count, or the AI's own belief
about how much time has passed.

Usage shape: an orchestrating agent (human or AI) records when a long run
started, decides a total budget and how much of the tail end to reserve
for finalization (tests/report, no new work), and then queries
`check_deadline()` before starting each new task. This module does not
itself stop anything -- it only ever answers "what does the wall clock
say right now", so the actual stop decision stays with the caller.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

ISO_FMT = "%Y-%m-%dT%H:%M:%S%z"


def _parse(ts: str) -> datetime:
    return datetime.strptime(ts, ISO_FMT)


def _format(dt: datetime) -> str:
    return dt.strftime(ISO_FMT)


@dataclass(frozen=True)
class DeadlinePlan:
    started_at: str
    total_minutes: float
    finalization_reserved_minutes: float
    deadline_at: str
    stop_new_tasks_at: str

    def as_dict(self) -> dict:
        return {
            "started_at": self.started_at,
            "total_minutes": self.total_minutes,
            "finalization_reserved_minutes": self.finalization_reserved_minutes,
            "deadline_at": self.deadline_at,
            "stop_new_tasks_at": self.stop_new_tasks_at,
        }


def plan_deadline(started_at: str, total_minutes: float, finalization_reserved_minutes: float) -> DeadlinePlan:
    """`deadline_at` = started_at + total_minutes (the hard end of the run).
    `stop_new_tasks_at` = deadline_at - finalization_reserved_minutes (the
    point after which no *new* task should be started, leaving the
    reserved tail for tests/report/finalize). Raises ValueError rather
    than silently clamping if the reserved tail is larger than the whole
    budget -- that is a caller configuration mistake, not something to
    guess a fix for."""
    if finalization_reserved_minutes >= total_minutes:
        raise ValueError(
            f"finalization_reserved_minutes ({finalization_reserved_minutes}) must be less than "
            f"total_minutes ({total_minutes})"
        )
    start = _parse(started_at)
    deadline = start + timedelta(minutes=total_minutes)
    stop_new = deadline - timedelta(minutes=finalization_reserved_minutes)
    return DeadlinePlan(
        started_at=started_at, total_minutes=total_minutes,
        finalization_reserved_minutes=finalization_reserved_minutes,
        deadline_at=_format(deadline), stop_new_tasks_at=_format(stop_new),
    )


def check_deadline(plan: DeadlinePlan, now: Optional[str] = None) -> dict:
    """Where `now` (real wall clock, ISO-8601 with offset; defaults to the
    actual current time) sits relative to a previously computed plan.
    Never reads elapsed time from anything other than real timestamps."""
    now_dt = _parse(now) if now else datetime.now().astimezone()
    deadline_dt = _parse(plan.deadline_at)
    stop_new_dt = _parse(plan.stop_new_tasks_at)
    return {
        "now": _format(now_dt),
        "deadline_at": plan.deadline_at,
        "stop_new_tasks_at": plan.stop_new_tasks_at,
        "past_stop_new_tasks_at": now_dt >= stop_new_dt,
        "past_deadline": now_dt >= deadline_dt,
        "minutes_until_stop_new_tasks": round((stop_new_dt - now_dt).total_seconds() / 60, 2),
        "minutes_until_deadline": round((deadline_dt - now_dt).total_seconds() / 60, 2),
    }
