"""Active-time budget vs. hard wall-clock deadline, kept as two genuinely
separate concepts (v0.12).

Motivation: a Night Ops-style run budgeted for 5 *active* hours that hits
a provider quota and sits PAUSED for several hours before resuming must
not have that pause time counted against its work budget -- otherwise
resuming becomes pointless (the budget is already "spent" by wall clock
alone). deadline.py (v0.10) already separates "when does the whole thing
have to be done" from step count; this module adds the piece that was
still conflated: time spent *not running* (paused) must never count as
active work, while a separately-tracked hard deadline (if one exists)
keeps advancing regardless of pause state.

Design: active time is the sum of closed "segments" (started_at..
ended_at pairs), each representing one RUNNING stretch. A pause closes
the current segment; a resume opens a new one. This is recomputed from
the segment list every time (never a single incrementing counter that
could drift or double-count), and is fully driven by injected timestamps
-- nothing here reads the real clock itself except via the optional
`now` default in a couple of convenience wrappers, mirroring
deadline.py's own pattern. No sleep-based testing is required or used.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional

ISO_FMT = "%Y-%m-%dT%H:%M:%S%z"

# Run states (v0.12). HUMAN_REQUIRED is deliberately NOT introduced as a
# new value here -- it continues to be represented exactly as it already
# was (meta["executor"] == "HUMAN_REQUIRED" / meta["halted_human_required"],
# see cli.py/escalation.py), so nothing that already checks those fields
# needs to change. RunTimeState.state can still be set to HUMAN_REQUIRED
# for display/status purposes, but no gating logic anywhere should ever
# derive HUMAN_REQUIRED status FROM this field -- always from the
# existing executor/halted_human_required source of truth.
RUNNING = "RUNNING"
PAUSED = "PAUSED"
FINALIZING = "FINALIZING"
DONE = "DONE"
FAILED = "FAILED"
HUMAN_REQUIRED = "HUMAN_REQUIRED"
# Deadline-Aware Unattended Run (v0.1, see unattended.py). A session-level
# pre-RUNNING state only -- no per-run RunTimeState ever starts here (see
# RunTimeState.start(), unchanged). Distinct from PAUSED: PAUSED means work
# was interrupted mid-flight; WAITING_FOR_CAPACITY means work has not
# started yet because a cheap, deterministic, rule-based check (see
# unattended.decide_capacity_state) judged that a nearby provider reset was
# worth waiting for. No segment is open while waiting, so active-time
# accounting never counts the wait itself as work.
WAITING_FOR_CAPACITY = "WAITING_FOR_CAPACITY"

VALID_STATES = (RUNNING, PAUSED, FINALIZING, DONE, FAILED, HUMAN_REQUIRED, WAITING_FOR_CAPACITY)

# v0.13: machine-readable *why* a pause happened, distinct from the
# human-readable `pause_reason` sentence -- resume (see cli.cmd_continue)
# must treat these differently. A provider-capacity pause is expected to
# resolve itself with real wall-clock time (a quota window rolling over),
# so a plain `continue` is safe once the human/orchestrator believes
# enough time has passed. An active-budget pause is NOT expected to
# resolve on its own -- the configured budget is simply spent -- so
# `continue` must refuse unless the budget was actually raised, never
# silently grant more work on the old budget.
PAUSE_PROVIDER_QUOTA = "PROVIDER_QUOTA_EXHAUSTED"
PAUSE_RATE_LIMIT = "RATE_LIMIT"
PAUSE_ACTIVE_BUDGET_EXHAUSTED = "ACTIVE_BUDGET_EXHAUSTED"
PAUSE_HARD_DEADLINE = "HARD_DEADLINE_REACHED"
PAUSE_MANUAL = "MANUAL"


def _parse(ts: str) -> datetime:
    return datetime.strptime(ts, ISO_FMT)


def _format(dt: datetime) -> str:
    return dt.strftime(ISO_FMT)


def _now_str() -> str:
    return _format(datetime.now().astimezone())


@dataclass
class Segment:
    started_at: str
    ended_at: Optional[str] = None  # None means still open (currently RUNNING)

    def duration_seconds(self, now: str) -> float:
        end = self.ended_at or now
        return max(0.0, (_parse(end) - _parse(self.started_at)).total_seconds())

    def to_dict(self) -> dict:
        return {"started_at": self.started_at, "ended_at": self.ended_at}

    @staticmethod
    def from_dict(d: dict) -> "Segment":
        return Segment(started_at=d["started_at"], ended_at=d.get("ended_at"))


@dataclass
class RunTimeState:
    """The full time-control record for one run, serializable as-is into
    run metadata (see runstore.py). Every field here is either a real
    timestamp, a real duration derived from real timestamps, or an
    explicit human-set budget -- nothing is guessed."""

    state: str = RUNNING
    segments: list = field(default_factory=list)  # list[Segment]
    active_budget_minutes: Optional[float] = None  # None = no active-time cap
    hard_deadline_at: Optional[str] = None          # None = no hard deadline
    finalization_reserve_minutes: float = 0.0
    pause_reason: Optional[str] = None
    pause_category: Optional[str] = None  # one of the PAUSE_* constants above
    pause_provider_state: Optional[dict] = None  # e.g. {"claude": "PROVIDER_QUOTA_EXHAUSTED"}
    paused_at: Optional[str] = None
    # Recorded at the moment of an ACTIVE_BUDGET_EXHAUSTED pause so resume
    # can detect whether the budget was actually raised since -- compared
    # against the *current* config value, never silently reset itself.
    budget_minutes_at_pause: Optional[float] = None
    # Deadline-Aware Unattended Run (v0.1): set only while state is
    # WAITING_FOR_CAPACITY -- the absolute timestamp a human-configured
    # max_capacity_wait decided is not worth waiting past. Always cleared
    # (None) once the session leaves WAITING_FOR_CAPACITY, in either
    # direction (begin_active_work or finalize).
    wait_until: Optional[str] = None

    # -- construction ---------------------------------------------------

    @staticmethod
    def start(now: Optional[str] = None, *, active_budget_minutes: Optional[float] = None,
              hard_deadline_at: Optional[str] = None, finalization_reserve_minutes: float = 0.0) -> "RunTimeState":
        now = now or _now_str()
        return RunTimeState(
            state=RUNNING, segments=[Segment(started_at=now)],
            active_budget_minutes=active_budget_minutes, hard_deadline_at=hard_deadline_at,
            finalization_reserve_minutes=finalization_reserve_minutes,
        )

    @staticmethod
    def start_waiting_for_capacity(
        now: Optional[str] = None, *, wait_until: str, active_budget_minutes: Optional[float] = None,
        hard_deadline_at: Optional[str] = None, finalization_reserve_minutes: float = 0.0,
    ) -> "RunTimeState":
        """A session that begins in WAITING_FOR_CAPACITY instead of
        RUNNING -- no segment is opened yet, so the wait itself never
        counts against active_budget_minutes. `wait_until` is the
        already-decided absolute cutoff (see unattended.py); this
        constructor does not compute it."""
        return RunTimeState(
            state=WAITING_FOR_CAPACITY, segments=[], wait_until=wait_until,
            active_budget_minutes=active_budget_minutes, hard_deadline_at=hard_deadline_at,
            finalization_reserve_minutes=finalization_reserve_minutes,
        )

    # -- transitions ------------------------------------------------------

    def begin_active_work(self, now: Optional[str] = None) -> "RunTimeState":
        """WAITING_FOR_CAPACITY -> RUNNING: opens the first segment now,
        the same way start() does for a session that never waited."""
        if self.state != WAITING_FOR_CAPACITY:
            raise ValueError(f"cannot begin_active_work from state {self.state} (must be WAITING_FOR_CAPACITY)")
        now = now or _now_str()
        self.segments.append(Segment(started_at=now))
        self.state = RUNNING
        self.wait_until = None
        return self

    def capacity_wait_expired(self, now: Optional[str] = None) -> bool:
        """True once `now` has reached wait_until, or if wait_until was
        never set (nothing to wait for -- treated as already expired
        rather than waiting forever)."""
        if self.wait_until is None:
            return True
        now = now or _now_str()
        return _parse(now) >= _parse(self.wait_until)

    def pause(
        self, now: Optional[str] = None, *, reason: str,
        category: str = PAUSE_MANUAL, provider_state: Optional[dict] = None,
    ) -> "RunTimeState":
        if self.state != RUNNING and self.state != FINALIZING:
            raise ValueError(f"cannot pause from state {self.state}")
        now = now or _now_str()
        if self.segments and self.segments[-1].ended_at is None:
            self.segments[-1].ended_at = now
        self.state = PAUSED
        self.pause_reason = reason
        self.pause_category = category
        self.pause_provider_state = provider_state
        self.paused_at = now
        self.budget_minutes_at_pause = self.active_budget_minutes if category == PAUSE_ACTIVE_BUDGET_EXHAUSTED else None
        return self

    def resume(self, now: Optional[str] = None) -> "RunTimeState":
        if self.state != PAUSED:
            raise ValueError(f"cannot resume from state {self.state}")
        now = now or _now_str()
        self.segments.append(Segment(started_at=now))
        self.state = RUNNING
        self.pause_reason = None
        self.pause_category = None
        self.pause_provider_state = None
        self.paused_at = None
        self.budget_minutes_at_pause = None
        return self

    def finalize(self, now: Optional[str] = None) -> "RunTimeState":
        """RUNNING, FINALIZING (no-op), or WAITING_FOR_CAPACITY (v0.1) may
        all enter FINALIZING -- the hard deadline must win even if a
        session never got past waiting and did zero work (see
        unattended.py's module docstring: the hard deadline is always
        checked first, before any capacity-wait decision)."""
        if self.state not in (RUNNING, FINALIZING, WAITING_FOR_CAPACITY):
            raise ValueError(f"cannot enter FINALIZING from state {self.state}")
        self.wait_until = None
        self.state = FINALIZING
        return self

    def reopen_with_new_budget(self, new_active_budget_minutes: float) -> "RunTimeState":
        """v0.13: the ONLY way FINALIZING (reached because the active
        budget, minus reserve, was spent -- see cli._check_session_gate)
        goes back to RUNNING. Requires the caller to have already
        verified `new_active_budget_minutes` is strictly larger than the
        budget currently in effect -- this method itself does not
        silently grant more time, it only applies a budget the caller
        already decided was actually raised (see
        cli.cmd_continue's ACTIVE_BUDGET_EXHAUSTED handling)."""
        if self.state != FINALIZING:
            raise ValueError(f"cannot reopen from state {self.state} (must be FINALIZING)")
        if self.active_budget_minutes is not None and new_active_budget_minutes <= self.active_budget_minutes:
            raise ValueError(
                f"new_active_budget_minutes ({new_active_budget_minutes}) must exceed the current budget "
                f"({self.active_budget_minutes}) -- reopening must never silently keep the same, already-spent budget"
            )
        self.active_budget_minutes = new_active_budget_minutes
        self.state = RUNNING
        return self

    def finish(self, now: Optional[str] = None, *, failed: bool = False) -> "RunTimeState":
        now = now or _now_str()
        if self.segments and self.segments[-1].ended_at is None:
            self.segments[-1].ended_at = now
        self.state = FAILED if failed else DONE
        return self

    # -- queries ------------------------------------------------------------

    def active_elapsed_seconds(self, now: Optional[str] = None) -> float:
        """Sum of every closed segment's duration, plus the open segment's
        duration up to `now` if one is open (i.e. state is RUNNING).
        Time spent PAUSED is never included -- there is simply no segment
        covering it."""
        now = now or _now_str()
        return sum(s.duration_seconds(now) for s in self.segments)

    def remaining_active_budget_seconds(self, now: Optional[str] = None) -> Optional[float]:
        if self.active_budget_minutes is None:
            return None
        return self.active_budget_minutes * 60.0 - self.active_elapsed_seconds(now)

    def remaining_active_budget_seconds_after_reserve(self, now: Optional[str] = None) -> Optional[float]:
        """Remaining active-time budget minus the finalization reserve --
        this is what should gate "may a NEW task start", distinct from
        the raw remaining budget (which still includes the reserved
        tail)."""
        remaining = self.remaining_active_budget_seconds(now)
        if remaining is None:
            return None
        return remaining - self.finalization_reserve_minutes * 60.0

    def should_start_new_task(self, now: Optional[str] = None) -> bool:
        """False once the active-time budget minus the finalization
        reserve is spent, OR the hard deadline has passed, OR the run is
        not currently RUNNING (paused/finalizing/done/failed/human
        required all mean "do not start new work"). True when no budget
        or deadline was ever configured (an unbounded run)."""
        if self.state != RUNNING:
            return False
        remaining = self.remaining_active_budget_seconds_after_reserve(now)
        if remaining is not None and remaining <= 0:
            return False
        if self.past_hard_deadline(now):
            return False
        return True

    def past_hard_deadline(self, now: Optional[str] = None) -> bool:
        """Hard deadline is wall-clock -- it advances during a pause too,
        unlike active_elapsed_seconds. A run with no configured
        hard_deadline_at is never "past" one."""
        if self.hard_deadline_at is None:
            return False
        now = now or _now_str()
        return _parse(now) >= _parse(self.hard_deadline_at)

    # -- serialization --------------------------------------------------

    def to_dict(self) -> dict:
        return {
            "state": self.state,
            "segments": [s.to_dict() for s in self.segments],
            "active_budget_minutes": self.active_budget_minutes,
            "hard_deadline_at": self.hard_deadline_at,
            "finalization_reserve_minutes": self.finalization_reserve_minutes,
            "pause_reason": self.pause_reason,
            "pause_category": self.pause_category,
            "pause_provider_state": self.pause_provider_state,
            "paused_at": self.paused_at,
            "budget_minutes_at_pause": self.budget_minutes_at_pause,
            "wait_until": self.wait_until,
        }

    @staticmethod
    def from_dict(d: dict) -> "RunTimeState":
        return RunTimeState(
            state=d.get("state", RUNNING),
            segments=[Segment.from_dict(s) for s in d.get("segments", [])],
            active_budget_minutes=d.get("active_budget_minutes"),
            hard_deadline_at=d.get("hard_deadline_at"),
            finalization_reserve_minutes=d.get("finalization_reserve_minutes", 0.0),
            pause_reason=d.get("pause_reason"),
            pause_category=d.get("pause_category"),
            pause_provider_state=d.get("pause_provider_state"),
            paused_at=d.get("paused_at"),
            budget_minutes_at_pause=d.get("budget_minutes_at_pause"),
            wait_until=d.get("wait_until"),
        )
