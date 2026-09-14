"""Reset-Aware Resource Rebalance v1.

Goal (from the brief this exists to satisfy): when one provider's quota
window is about to reset with capacity still unused, and the other
provider is comparatively constrained, shift MEDIUM-risk work toward the
about-to-expire provider so that capacity does not simply lapse unused
-- not "use whichever provider looks cheap right now" for its own sake.

This is NOT a scheduler and does not become one: it is consulted at the
exact same point routing.select_executor() already is (task start,
inside cli._resolve_provider_with_rebalance -- called from both
_resolve_run_mode and _run_fast_path), as one more deterministic layer
on top of the existing budget_hint-based policy. No job queue, no
backlog, no autonomous planning loop.

Scope deliberately narrowed to MEDIUM risk only:
  - LOW risk keeps its unconditional Codex routing (see routing.py's own
    "Claude calls = 0" acceptance criterion, v0.11) untouched, always --
    reset pressure never reroutes a LOW task to Claude. LOW is already
    at the "spare" provider by design, so there is nothing to rebalance
    for it anyway.
  - HIGH risk is never touched, regardless of any capacity/reset
    numbers -- an explicit, absolute rule (see rebalance()).

Only HIGH reset pressure changes anything in v1. ELEVATED pressure is
computed and recorded (for visibility -- see cli status/doctor output)
but never changes a routing decision on its own; this keeps the policy
small, deterministic, and easy to explain rather than a tunable
optimizer with many interacting thresholds.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from . import config as config_mod
from . import preflight, reset_schedule, routing

PRESSURE_NORMAL = "NORMAL"
PRESSURE_ELEVATED = "ELEVATED"
PRESSURE_HIGH = "HIGH"

ISO_FMT = "%Y-%m-%dT%H:%M:%S%z"


@dataclass(frozen=True)
class ResetPressure:
    provider: str
    pressure: str  # NORMAL | ELEVATED | HIGH
    capacity_hint: str  # low | medium | high | unknown -- as reported by config
    reset_at: Optional[str]
    hours_until_reset: Optional[float]  # None if reset_at unset/unparseable/already past
    reason: str
    # v1.2 (reset_schedule.py): populated only when a reset_schedule is
    # configured for this provider -- None/None/None otherwise, matching
    # pre-v1.2 behavior exactly. source is "manual" | "scheduled_reset" |
    # None (no schedule, or schedule present but no capacity signal yet).
    source: Optional[str] = None
    updated_at: Optional[str] = None
    latest_reset: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "provider": self.provider, "pressure": self.pressure, "capacity_hint": self.capacity_hint,
            "reset_at": self.reset_at, "hours_until_reset": self.hours_until_reset, "reason": self.reason,
            "source": self.source, "updated_at": self.updated_at, "latest_reset": self.latest_reset,
        }


def _parse_reset_at(value: str) -> Optional[datetime]:
    try:
        return datetime.strptime(value, ISO_FMT)
    except (ValueError, TypeError):
        return None


def reset_pressure(config: dict, provider: str, *, now: Optional[str] = None) -> ResetPressure:
    """Deterministic NORMAL/ELEVATED/HIGH classification for one
    provider. Every early-exit below is a *safe* fallback to NORMAL --
    "no pressure, nothing to reallocate for" -- never a guess that
    capacity is available when it is not confirmed to be:

      - capacity_hint is "unknown" or "low": nothing spare to spend.
      - reset_at is unset, unparseable, or already in the past: no
        usable reset-timing signal (a stale/invalid reset_at must not
        be treated as "reset is imminent" -- that would be inventing
        urgency from bad data).

    capacity/reset_at are resolved via reset_schedule.effective_resource_state()
    (v1.2), which is a pure passthrough of the manual config fields when no
    reset_schedule is registered for `provider` -- so every v1/v1.1 caller
    that never touched reset_schedule sees byte-identical behavior here.
    """
    state = reset_schedule.effective_resource_state(config, provider, now=now)
    capacity = state["capacity"]
    raw_reset_at = state["reset_at"]
    source = state["source"]
    updated_at = state["updated_at"]
    latest_reset = state["latest_reset"]

    if capacity in ("unknown", "low"):
        return ResetPressure(
            provider=provider, pressure=PRESSURE_NORMAL, capacity_hint=capacity,
            reset_at=raw_reset_at, hours_until_reset=None,
            reason=f"capacity_hint={capacity} -- no spare capacity to reallocate",
            source=source, updated_at=updated_at, latest_reset=latest_reset,
        )
    if raw_reset_at is None:
        return ResetPressure(
            provider=provider, pressure=PRESSURE_NORMAL, capacity_hint=capacity,
            reset_at=None, hours_until_reset=None, reason="reset_at not configured",
            source=source, updated_at=updated_at, latest_reset=latest_reset,
        )
    reset_dt = _parse_reset_at(raw_reset_at)
    if reset_dt is None:
        return ResetPressure(
            provider=provider, pressure=PRESSURE_NORMAL, capacity_hint=capacity,
            reset_at=raw_reset_at, hours_until_reset=None,
            reason=f"reset_at ({raw_reset_at!r}) is not a valid ISO-8601 timestamp -- safe fallback",
            source=source, updated_at=updated_at, latest_reset=latest_reset,
        )
    now_dt = _parse_reset_at(now) if now else datetime.now().astimezone()
    hours = (reset_dt - now_dt).total_seconds() / 3600.0
    if hours <= 0:
        return ResetPressure(
            provider=provider, pressure=PRESSURE_NORMAL, capacity_hint=capacity,
            reset_at=raw_reset_at, hours_until_reset=hours,
            reason="reset_at is already in the past -- safe fallback (treat as no pressure, not as maximal urgency)",
            source=source, updated_at=updated_at, latest_reset=latest_reset,
        )

    rr_config = config.get("resource_rebalance", {}) or {}
    soon_hours = float(rr_config.get("reset_soon_hours", 6.0))
    elevated_hours = float(rr_config.get("reset_elevated_hours", 24.0))

    if hours <= soon_hours and capacity == "high":
        return ResetPressure(
            provider=provider, pressure=PRESSURE_HIGH, capacity_hint=capacity,
            reset_at=raw_reset_at, hours_until_reset=hours,
            reason=f"capacity_hint=high and reset in {hours:.1f}h (<= {soon_hours}h)",
            source=source, updated_at=updated_at, latest_reset=latest_reset,
        )
    if hours <= elevated_hours and capacity in ("high", "medium"):
        return ResetPressure(
            provider=provider, pressure=PRESSURE_ELEVATED, capacity_hint=capacity,
            reset_at=raw_reset_at, hours_until_reset=hours,
            reason=f"capacity_hint={capacity} and reset in {hours:.1f}h (<= {elevated_hours}h)",
            source=source, updated_at=updated_at, latest_reset=latest_reset,
        )
    return ResetPressure(
        provider=provider, pressure=PRESSURE_NORMAL, capacity_hint=capacity,
        reset_at=raw_reset_at, hours_until_reset=hours,
        reason=f"reset in {hours:.1f}h -- beyond both thresholds",
        source=source, updated_at=updated_at, latest_reset=latest_reset,
    )


@dataclass(frozen=True)
class RebalanceResult:
    selected_provider: str
    normal_provider: str
    applied: bool
    reason: str
    risk: str
    pressures: dict  # {"claude": ResetPressure, "codex": ResetPressure}

    def to_dict(self) -> dict:
        return {
            "selected_provider": self.selected_provider, "normal_provider": self.normal_provider,
            "rebalance_applied": self.applied, "rebalance_reason": self.reason, "risk_level": self.risk,
            "reset_pressure": {k: v.to_dict() for k, v in self.pressures.items()},
        }


def rebalance(
    decision: "routing.RoutingDecision", config: dict, *, now: Optional[str] = None,
    health: Optional[dict] = None,
) -> RebalanceResult:
    """Takes routing.select_executor()'s normal decision and applies
    reset-aware reallocation on top of it, or leaves it untouched.
    Always computes and returns both providers' reset pressure (for
    status/doctor visibility and decision-metadata recording) even when
    it does not change anything.

    `health` (v1.3, optional) is a {provider: provider_health.ProviderHealth}
    map. It can only ever *suppress* a reroute toward a definitively
    broken provider (UNAVAILABLE/MISCONFIGURED) -- spare capacity on a
    provider that cannot run anything is not a reason to send work there.
    It never creates a reroute, never overrides the risk-based decision,
    and UNKNOWN is never treated as broken. Omitting it (the default)
    disables health gating entirely, which is exactly the pre-v1.3
    behavior."""
    claude_pressure = reset_pressure(config, "claude", now=now)
    codex_pressure = reset_pressure(config, "codex", now=now)
    pressures = {"claude": claude_pressure, "codex": codex_pressure}
    normal = decision.provider

    if decision.risk != preflight.RISK_MEDIUM:
        return RebalanceResult(
            selected_provider=normal, normal_provider=normal, applied=False,
            reason=f"reset-aware rebalance only applies to MEDIUM risk in v1 (this task is {decision.risk})",
            risk=decision.risk, pressures=pressures,
        )

    other = "claude" if normal == "codex" else "codex"
    other_pressure = pressures[other]

    if other_pressure.pressure != PRESSURE_HIGH:
        return RebalanceResult(
            selected_provider=normal, normal_provider=normal, applied=False,
            reason=f"{other} reset pressure is {other_pressure.pressure} (not HIGH) -- keeping normal routing",
            risk=decision.risk, pressures=pressures,
        )

    other_health = (health or {}).get(other)
    if other_health is not None and other_health.blocks_opportunistic_routing:
        return RebalanceResult(
            selected_provider=normal, normal_provider=normal, applied=False,
            reason=f"{other} reset pressure is HIGH but its provider health is {other_health.status} "
                   f"({other_health.reason}) -- 余っている枠を理由にした振り替えは行いません",
            risk=decision.risk, pressures=pressures,
        )

    return RebalanceResult(
        selected_provider=other, normal_provider=normal, applied=True,
        reason=f"{other.upper()}_CAPACITY_{other_pressure.capacity_hint.upper()}_RESET_SOON "
               f"({other_pressure.reason})",
        risk=decision.risk, pressures=pressures,
    )
