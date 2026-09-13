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

VALID_STATES = (RUNNING, PAUSED, FINALIZING, DONE, FAILED, HUMAN_REQUIRED)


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
    pause_provider_state: Optional[dict] = None  # e.g. {"claude": "PROVIDER_QUOTA_EXHAUSTED"}
    paused_at: Optional[str] = None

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

    # -- transitions ------------------------------------------------------

    def pause(self, now: Optional[str] = None, *, reason: str, provider_state: Optional[dict] = None) -> "RunTimeState":
        if self.state != RUNNING and self.state != FINALIZING:
            raise ValueError(f"cannot pause from state {self.state}")
        now = now or _now_str()
        if self.segments and self.segments[-1].ended_at is None:
            self.segments[-1].ended_at = now
        self.state = PAUSED
        self.pause_reason = reason
        self.pause_provider_state = provider_state
        self.paused_at = now
        return self

    def resume(self, now: Optional[str] = None) -> "RunTimeState":
        if self.state != PAUSED:
            raise ValueError(f"cannot resume from state {self.state}")
        now = now or _now_str()
        self.segments.append(Segment(started_at=now))
        self.state = RUNNING
        self.pause_reason = None
        self.pause_provider_state = None
        self.paused_at = None
        return self

    def finalize(self, now: Optional[str] = None) -> "RunTimeState":
        if self.state not in (RUNNING, FINALIZING):
            raise ValueError(f"cannot enter FINALIZING from state {self.state}")
        self.state = FINALIZING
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
            "pause_provider_state": self.pause_provider_state,
            "paused_at": self.paused_at,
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
            pause_provider_state=d.get("pause_provider_state"),
            paused_at=d.get("paused_at"),
        )
