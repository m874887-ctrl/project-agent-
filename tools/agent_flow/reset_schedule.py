"""Reset Schedule Automation (v1.2).

Lets a human register a provider's recurring quota-reset schedule once
(weekday + time + timezone) instead of re-entering `reset_at` by hand
every week (see docs/AGENT_FLOW.md's v1.2 section). This is a pure,
stateless calculation consulted at command-run time -- not a
background process:

  - No daemon, no cron/systemd/launchd/Task Scheduler dependency. Every
    agent-flow command that needs "when does provider X reset" calls
    compute_reset_times()/effective_resource_state() fresh, using
    whatever `now` is at that moment (fake-clock injectable via an
    ISO-8601 string, same discipline as resource_rebalance.py and
    run_time.py -- no sleep-based tests anywhere).
  - v1.2 only supports weekly recurrence (`type: "weekly"`), but the
    schedule dict's shape (`type` field first, additional fields only
    meaningful for that type) is deliberately open so a future
    "daily"/"monthly"/custom-interval type could be added without
    changing this module's public functions' signatures.
  - Computing "next reset" is a separate question from "current
    capacity" -- this module never turns a reset schedule alone into a
    capacity number. The only capacity value it will ever report is
    `after_reset_capacity_hint`, and only when a human explicitly
    configured one; absent that, capacity after a reset is "unknown",
    a safe default (see effective_resource_state's docstring for the
    full manual-vs-scheduled priority rule).

Uses the stdlib `zoneinfo` module (PEP 615, Python 3.9+) rather than a
new dependency; no timezone is ever hardcoded into behavior -- the
project never assumes any specific provider's real reset time (see
docs/AGENT_FLOW.md's v1.2 section for the explicit "do not hardcode a
real provider reset time" note carried over from v1). zoneinfo
recomputes each datetime's UTC offset from its (date, time) pair on
every access, so weekly arithmetic (`+ timedelta(days=7)`) stays
correct across a DST transition without any special-casing here.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import config as config_mod

WEEKDAY_NAMES = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
VALID_SCHEDULE_TYPES = ("weekly",)
ISO_FMT = "%Y-%m-%dT%H:%M:%S%z"
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def validate_schedule(schedule: dict) -> None:
    """Raises ValueError with a human-readable (Japanese) message on any
    invalid field. Called by cli.py before persisting -- config.py's
    update_reset_schedule() itself does not re-validate (mirrors the
    existing parse_reset_time() / update_resource_state() split from
    v1.1: validation happens once, at the CLI boundary)."""
    schedule_type = schedule.get("type")
    if schedule_type not in VALID_SCHEDULE_TYPES:
        raise ValueError(
            f"未対応のschedule type: {schedule_type!r}（v1.2では{VALID_SCHEDULE_TYPES}のみ対応）"
        )
    weekday = str(schedule.get("weekday", "")).lower()
    if weekday not in WEEKDAY_NAMES:
        raise ValueError(f"不正なweekday: {schedule.get('weekday')!r}（{', '.join(WEEKDAY_NAMES)}のいずれか）")
    time_str = str(schedule.get("time", ""))
    if not _TIME_RE.match(time_str):
        raise ValueError(f"不正な時刻形式: {time_str!r}（HH:MM、24時間表記、例: 18:00）")
    tz_name = schedule.get("timezone")
    if not tz_name:
        raise ValueError("timezoneを指定してください（IANA tz database名、例: Asia/Tokyo）")
    try:
        ZoneInfo(str(tz_name))
    except (ZoneInfoNotFoundError, ValueError, KeyError) as exc:
        raise ValueError(
            f"不正なtimezone: {tz_name!r}（IANA tz database名を指定してください、例: Asia/Tokyo）: {exc}"
        )
    after_hint = schedule.get("after_reset_capacity_hint")
    if after_hint is not None and after_hint not in config_mod.VALID_CAPACITY_HINTS:
        raise ValueError(
            f"不正なafter_reset_capacity_hint: {after_hint!r}（{', '.join(config_mod.VALID_CAPACITY_HINTS)}のいずれか）"
        )


def _parse_time(value: str) -> tuple:
    m = _TIME_RE.match(value)
    if not m:
        raise ValueError(f"不正な時刻形式: {value!r}（HH:MM、24時間表記）")
    return int(m.group(1)), int(m.group(2))


def parse_now(now: Optional[str] = None) -> datetime:
    """Real clock when `now` is None (interactive CLI use); an injected
    ISO-8601 string in every test (fake-clock only, see module
    docstring) -- identical convention to resource_rebalance.py."""
    if now is None:
        return datetime.now().astimezone()
    try:
        return datetime.strptime(now, ISO_FMT)
    except ValueError as exc:
        raise ValueError(f"不正なnow形式: {now!r}: {exc}")


def compute_reset_times(schedule: dict, *, now: Optional[str] = None) -> tuple:
    """Returns (latest_reset, next_reset) as tz-aware datetimes in the
    schedule's own timezone, computed deterministically from `now`.

    Algorithm: find this week's candidate reset instant (today shifted
    to the target weekday, at the target time). If that candidate is
    still in the future relative to `now`, it *is* the next reset and
    the latest reset was exactly one week earlier. If the candidate is
    already in the past (or is right now), it *is* the latest reset and
    the next reset is exactly one week later. This handles every case
    (target weekday later this week, earlier this week, or today
    before/after the target time) with the same formula, no branching
    on which case it is."""
    tz = ZoneInfo(str(schedule["timezone"]))
    now_local = parse_now(now).astimezone(tz)
    weekday_idx = WEEKDAY_NAMES.index(str(schedule["weekday"]).lower())
    hour, minute = _parse_time(str(schedule["time"]))
    days_ahead = (weekday_idx - now_local.weekday()) % 7
    candidate = now_local.replace(hour=hour, minute=minute, second=0, microsecond=0) + timedelta(days=days_ahead)
    if candidate <= now_local:
        latest_reset = candidate
        next_reset = candidate + timedelta(days=7)
    else:
        next_reset = candidate
        latest_reset = candidate - timedelta(days=7)
    return latest_reset, next_reset


def effective_resource_state(config: dict, provider: str, *, now: Optional[str] = None) -> dict:
    """Resolves the capacity/reset_at agent-flow should actually use for
    `provider`, blending manual input (config.py's remaining_capacity_hint
    /reset_at/resource_updated_at/resource_source, set via `agent-flow
    resource set`) with an optional reset_schedule (set via `agent-flow
    resource schedule set`).

    Returns {"capacity", "reset_at", "source", "updated_at",
    "latest_reset", "next_reset"}.

    When no reset_schedule is configured for this provider: this is
    simply the manual state, unchanged from pre-v1.2 behavior (byte for
    byte) -- reset_pressure() calling this must not alter any existing
    v1/v1.1 test's outcome.

    When a reset_schedule IS configured, reset_at always becomes the
    schedule's computed next_reset (that is the entire point of v1.2:
    a human no longer types a fresh reset_at in every week). Capacity
    is chosen by comparing the manual state's resource_updated_at
    against the schedule's latest reset boundary:

      - manual resource_updated_at >= latest_reset: the human updated
        capacity *after* the most recent reset already happened --
        that value is still current, so manual wins (source stays
        "manual").
      - manual resource_updated_at < latest_reset, or never set at
        all: that manual value predates the last reset and is
        presumed stale for capacity purposes (a reset came and went
        since anyone last looked) -- capacity falls back to the
        schedule's after_reset_capacity_hint (source "scheduled_reset")
        if a human configured one, else the safe "unknown" default
        with no source claimed. Never invented as "must be full again"
        on its own.
    """
    schedule = config_mod.reset_schedule_config(config, provider)
    manual_capacity = config_mod.remaining_capacity_hint(config, provider)
    manual_reset_at = config_mod.provider_reset_at(config, provider)
    manual_updated_at = config_mod.provider_resource_updated_at(config, provider)
    manual_source = config_mod.provider_resource_source(config, provider)

    if not schedule:
        return {
            "capacity": manual_capacity, "reset_at": manual_reset_at,
            "source": manual_source, "updated_at": manual_updated_at,
            "latest_reset": None, "next_reset": None,
        }

    latest_reset_dt, next_reset_dt = compute_reset_times(schedule, now=now)
    latest_reset_str = latest_reset_dt.strftime(ISO_FMT)
    next_reset_str = next_reset_dt.strftime(ISO_FMT)

    manual_updated_dt = None
    if manual_updated_at:
        try:
            manual_updated_dt = datetime.strptime(manual_updated_at, ISO_FMT)
        except ValueError:
            manual_updated_dt = None

    manual_is_current = manual_updated_dt is not None and manual_updated_dt >= latest_reset_dt
    if manual_is_current:
        return {
            "capacity": manual_capacity, "reset_at": next_reset_str,
            "source": "manual", "updated_at": manual_updated_at,
            "latest_reset": latest_reset_str, "next_reset": next_reset_str,
        }

    after_hint = schedule.get("after_reset_capacity_hint")
    if after_hint and after_hint in config_mod.VALID_CAPACITY_HINTS and after_hint != "unknown":
        return {
            "capacity": after_hint, "reset_at": next_reset_str,
            "source": "scheduled_reset", "updated_at": latest_reset_str,
            "latest_reset": latest_reset_str, "next_reset": next_reset_str,
        }
    return {
        "capacity": "unknown", "reset_at": next_reset_str,
        "source": None, "updated_at": None,
        "latest_reset": latest_reset_str, "next_reset": next_reset_str,
    }
