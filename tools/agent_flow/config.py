"""Project-specific configuration, externalized so agent-flow's core stays
project-agnostic. Reading `.agent-flow.json` (if present) at the repo root
and merging it over defaults that happen to match this project (hex-front)
is the only place project-specific values are allowed to live -- nothing
in cli.py/templates.py should hardcode a project name, absolute path, or
build/test command directly.

No YAML dependency: JSON only, since it's stdlib and the shape needed here
is simple (see docs/AGENT_FLOW.md for the full example).
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from copy import deepcopy
from typing import Optional

CONFIG_FILENAME = ".agent-flow.json"

DEFAULT_CONFIG = {
    "project": {"name": None},  # None -> derive from the repo directory name
    "commands": {
        "test": "npm test", "start": "npm start",
        "build": None, "lint": None,  # optional; unset means "not offered" to the auto profile
    },
    "context": {
        "rules": ["GAME_RULES.md", "DESIGN.md"],
        "handoff": ["docs/AI_HANDOFF.md"],
        "status": "docs/agent_reports/STATUS.md",
        "latest_report": "docs/agent_reports/codex/latest.md",
    },
    "agents": {"default": "claude"},
    "workflow": {
        "max_auto_fix_rounds": 3,
        "stop_on_external_change": True,
        # Fast path is opt-in. While "off", cmd_run behaves exactly as it did
        # before the fast path existed -- same phases, same exit codes.
        "fast_path": "off",                   # off | auto | force
        "fast_path_on_test_failure": "stop",  # stop | fallback_to_qa
        "fast_path_on_no_change": "fallback",  # fallback | stop
        # Bound on Sonnet auto-fix rounds before a HIGH-risk failure becomes
        # an ESCALATION_CANDIDATE instead of retrying forever. Distinct from
        # max_auto_fix_rounds (the pre-existing QA auto-fix loop bound) --
        # this one governs the escalation decision, not the loop itself.
        "max_sonnet_fix_rounds": 2,
        # v0.12: active-time budget (real work time only, excluding any
        # PAUSED stretch -- see run_time.py) vs. a separate hard wall-clock
        # deadline that keeps advancing during a pause. Both None means
        # "unbounded", matching pre-v0.12 behavior exactly (no run has ever
        # been time-limited). finalization_reserve_minutes only matters
        # once active_budget_minutes is set: it is the tail of that budget
        # reserved for tests/report instead of new work.
        "active_budget_minutes": None,
        "hard_deadline_at": None,          # ISO-8601 with offset, e.g. "2026-09-16T18:00:00+0900"
        "finalization_reserve_minutes": 0.0,
    },
    # v0.6.1: paths matching these patterns are never, by themselves,
    # classified as an EXTERNAL_CHANGE -- they must also be untracked (a
    # tracked file is never exempted regardless of name, see
    # fingerprint._is_transient_artifact). Overridable per project; this
    # default only covers Python's own well-known tooling byproducts.
    "fingerprint": {
        "transient_artifact_excludes": ["__pycache__/", "*.pyc", ".pytest_cache/"],
    },
    "permissions": {"profile": "manual"},  # safe | manual | auto -- only overridden by explicit --auto/--profile
    # Sonnet is the default executor model for every role; Opus is only ever
    # named as the escalation target, never invoked routinely. --model on
    # the CLI always overrides this (see cli.py's model resolution).
    "models": {"default": "sonnet", "escalation": "opus"},
    "budget": {
        # None (null in JSON) means "no cap" -- do not invent a number here.
        "max_cost_usd_per_run": None,
        # Escalation is opt-in and metered: at most one real Opus call per
        # run unless a human raises this explicitly.
        "max_opus_calls_per_run": 1,
    },
    # Provider availability / budget hints (v0.10). Neither CLI reports a
    # real-time remaining-quota figure, so "quota" always stays "unknown"
    # here -- inventing a number would contradict metrics.py's core rule.
    # "budget_hint" is a human-set signal only (LOW/MEDIUM/HIGH/UNKNOWN),
    # meant to feed a routing policy (see docs/AGENT_FLOW.md's Provider
    # Routing design note) without ever being treated as a measurement.
    # reset_schedule (v1.2, see reset_schedule.py) is None by default --
    # "no recurring schedule registered, manage reset_at/capacity by hand"
    # is the normal, fully-supported starting state. When set, it is a
    # dict like {"type": "weekly", "weekday": "sunday", "time": "18:00",
    # "timezone": "Asia/Tokyo", "after_reset_capacity_hint": "high"} --
    # see reset_schedule.validate_schedule() for the accepted shape. No
    # real provider's actual reset time/day is ever hardcoded here.
    "providers": {
        "claude": {"quota": "unknown", "budget_hint": "unknown", "remaining_capacity_hint": "unknown", "reset_at": None, "resource_updated_at": None, "resource_source": None, "reset_schedule": None},
        "codex": {"quota": "unknown", "budget_hint": "unknown", "remaining_capacity_hint": "unknown", "reset_at": None, "resource_updated_at": None, "resource_source": None, "reset_schedule": None},
        "local": {"availability": "unavailable", "budget_hint": "unknown"},
    },
    # Reset-Aware Resource Rebalance v1 (see resource_rebalance.py /
    # docs/AGENT_FLOW.md's v1 section). remaining_capacity_hint/reset_at
    # above are, like budget_hint, human-set signals only -- no CLI here
    # exposes a real remaining-quota API, so these are never computed or
    # guessed. Thresholds are deliberately simple (two numbers, not a
    # learned model): reset_soon_hours is the "about to expire, spend it"
    # boundary (-> HIGH reset pressure when capacity is also "high"),
    # reset_elevated_hours is the wider "worth watching" boundary (->
    # ELEVATED, informational only in v1 -- see reset_pressure()'s
    # docstring for why ELEVATED never changes routing on its own).
    "resource_rebalance": {
        "reset_soon_hours": 6.0,
        "reset_elevated_hours": 24.0,
    },
    # Sustained Throughput Benchmark (v0.7, see docs/AGENT_FLOW.md). Model
    # names here are opaque strings this project never validates or
    # assumes exist -- they reuse the same abstract family labels already
    # used by "models" above (sonnet/opus/haiku), not a claim that any
    # specific model ID is currently available. Confirm real model names
    # via the `claude`/`codex` CLIs themselves before any actual
    # experiment; do not guess. Strategies are illustrative defaults, not
    # a recommendation -- the whole point of v0.7 is measuring which chain
    # actually wins on total cost per successful task, which is not
    # knowable in advance.
    "benchmark": {
        "strategies": {
            "A": {"label": "Sonnet only", "chain": ["sonnet"]},
            "B": {"label": "Haiku -> Sonnet", "chain": ["haiku", "sonnet"]},
            "C": {"label": "Sonnet -> Opus", "chain": ["sonnet", "opus"]},
            "D": {"label": "Haiku -> Sonnet -> Opus", "chain": ["haiku", "sonnet", "opus"]},
        },
        "budgets_usd": [1, 5, 10],
    },
    # Minimal Deterministic Context Reducer (v0.8, see docs/AGENT_FLOW.md).
    # Output caps so a large repository never produces an unbounded
    # candidate list or context packet.
    "context_reducer": {
        "max_candidate_files": 20,
        "max_matches_per_file": 5,
        "max_context_bytes": 200000,
    },
    # Optional Local Preprocessor (v0.8.5, see docs/AGENT_FLOW.md).
    # Deterministic extraction always runs regardless of this section.
    # enhancement_chain is empty by default -- "no local LLM / remote
    # worker configured" is the normal, fully-supported state, not a
    # degraded one. Hardware fields are intentionally generic/empty here;
    # a project fills in its own real values. This project never
    # hardcodes a specific GPU (e.g. RTX3070) into default config or
    # runtime logic -- see docs/AGENT_FLOW.md for that as a documented
    # reference/test hardware example only.
    "local_preprocessor": {
        "enhancement_chain": [],  # e.g. ["local_llm", "remote"], order = try-first
        "local_llm": {
            "command": None, "hardware": {"kind": "unknown", "vram_gb": "unknown", "location": "local", "label": ""},
            # Release-hardening caps (see runtime_adapter.LocalLlmRuntimeAdapter):
            # a hung/runaway local process is killed after timeout_seconds;
            # its response is capped at max_output_chars before ever being
            # stored in a run's JSON output.
            "timeout_seconds": 60.0, "max_output_chars": 100000,
        },
        "remote": {"host": None, "port": None, "hardware": {"kind": "unknown", "vram_gb": "unknown", "location": "remote", "label": ""}},
        "limits": {"max_findings": 50, "max_input_bytes": 5000000, "max_line_chars": 300},
        # v0.8.5 Task A: opt-in bridge from the real QA/test-failure path.
        # False means every existing implement/qa/escalate/reconcile call
        # site behaves exactly as before this existed -- no new file, no
        # new metric. Only when explicitly set True does a failed test
        # attempt also get deterministically preprocessed into
        # preprocessed_log.json (an artifact only; nothing is injected
        # into any AI prompt).
        "auto_run_on_qa_failure": False,
    },
    # Codex-only External Pilot (v0.1, see pilot.py). Disabled by default --
    # a project that never runs `agent-flow pilot init` sees zero behavior
    # change anywhere (every existing routing/execution path is untouched
    # unless pilot.claude_disabled is explicitly True). claude_disabled is
    # the one field with real teeth: cli.py's single fast-path-to-baseline
    # fallback choke point (_fast_fallback_to_baseline) refuses instead of
    # calling Claude whenever it is True, and cmd_pilot_run never calls the
    # Claude planner at all. codex_model/codex_reasoning_effort are the
    # per-invocation Codex profile (see agents.codex_adapter.invoke's
    # model/reasoning_effort parameters) applied only when set -- None
    # means "let codex-cli use its own configured/default model", the same
    # pre-v0.1-pilot behavior everywhere else in this project.
    "pilot": {
        "enabled": False,
        "claude_disabled": False,
        "codex_model": None,
        "codex_reasoning_effort": None,
    },
}

VALID_PROFILES = ("safe", "manual", "auto")


def _deep_merge(base: dict, override: dict) -> dict:
    result = deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def load_config(repo_root: str) -> dict:
    config = deepcopy(DEFAULT_CONFIG)
    path = os.path.join(repo_root, CONFIG_FILENAME)
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            try:
                user_config = json.load(f)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{CONFIG_FILENAME} の形式が不正です: {exc}")
        config = _deep_merge(config, user_config)
    if not config["project"].get("name"):
        config["project"]["name"] = os.path.basename(os.path.abspath(repo_root))
    return config


def spec_reference_path(repo_root: str, config: dict) -> str:
    for candidate in config["context"]["rules"]:
        if os.path.exists(os.path.join(repo_root, candidate)):
            return candidate
    # None of the configured candidates exist yet -- report the last
    # (most-fallback) one, matching the documented interim policy: while
    # the canonical file doesn't exist, treat the last entry in the chain
    # as the provisional stand-in (e.g. DESIGN.md before GAME_RULES.md
    # exists), not the not-yet-created canonical name itself.
    return config["context"]["rules"][-1]


def test_command(config: dict) -> list[str]:
    import shlex
    return shlex.split(config["commands"]["test"])


def resolve_model(explicit_model: str | None, config: dict, *, escalation: bool = False) -> str:
    """CLI --model always wins. Otherwise: config.models.escalation when an
    escalation call is being made, else config.models.default ("sonnet"
    unless the project overrides it). Never guesses a model name that isn't
    one of these two configured sources."""
    if explicit_model:
        return explicit_model
    models_cfg = config.get("models", {}) or {}
    if escalation:
        return models_cfg.get("escalation") or DEFAULT_CONFIG["models"]["escalation"]
    return models_cfg.get("default") or DEFAULT_CONFIG["models"]["default"]


def _config_hash(config: dict) -> str:
    """Fingerprint of only the config sections a model policy actually
    depends on. Used purely for provenance/debugging in metadata -- drift
    detection itself compares the effective model values directly (see
    detect_model_policy_drift), not this hash, since a hash mismatch alone
    can't say *what* changed."""
    relevant = {"models": config.get("models", {})}
    return hashlib.sha256(json.dumps(relevant, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def _raw_config_has_models_section(repo_root: str) -> bool:
    path = os.path.join(repo_root, CONFIG_FILENAME)
    if not os.path.exists(path):
        return False
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, json.JSONDecodeError):
        return False
    return isinstance(raw, dict) and "models" in raw


def build_model_policy(repo_root: str, config: dict, *, cli_model: Optional[str] = None) -> dict:
    """Snapshot of the model policy for a run, computed once and then
    locked into that run's metadata (see cli.py's _lock_model_policy).

    Priority is CLI override > project config > built-in default, same as
    resolve_model() -- this just captures the *result* of that decision,
    plus provenance (`source`), so a later change to .agent-flow.json can
    never silently retarget an in-progress run.
    """
    default_model = resolve_model(cli_model, config, escalation=False)
    escalation_model = resolve_model(None, config, escalation=True)
    if cli_model:
        source = "cli_override"
    elif _raw_config_has_models_section(repo_root):
        source = "config"
    else:
        source = "default"
    return {
        "default": default_model,
        "escalation": escalation_model,
        "source": source,
        "locked_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "config_hash": _config_hash(config),
    }


def detect_model_policy_drift(policy: dict, config: dict) -> Optional[dict]:
    """Whether the *current* config's model settings differ from what was
    locked for this run. Returns None when they still agree.

    This never changes which model the run actually uses -- a run keeps
    using its locked policy regardless of what this returns. It exists
    purely so the drift is visible (MODEL_POLICY_DRIFT) instead of silent.
    Distinct from EXTERNAL_CHANGE_DETECTED: this is an intentional config
    edit, not an unexpected concurrent edit to the working tree, and it
    never halts anything -- config changes are never reverted."""
    current_default = (config.get("models") or {}).get("default") or DEFAULT_CONFIG["models"]["default"]
    current_escalation = (config.get("models") or {}).get("escalation") or DEFAULT_CONFIG["models"]["escalation"]
    if current_default == policy.get("default") and current_escalation == policy.get("escalation"):
        return None
    return {
        "locked_default": policy.get("default"),
        "locked_escalation": policy.get("escalation"),
        "current_default": current_default,
        "current_escalation": current_escalation,
        "action": "run continues using locked policy",
    }


VALID_BUDGET_HINTS = ("low", "medium", "high", "unknown")


def budget_hint(config: dict, provider: str) -> str:
    """A project's self-reported sense of how much headroom `provider`
    (claude/codex/local) has right now -- "low"/"medium"/"high", or
    "unknown" (the default) when nobody has set it. This is never derived
    from real usage data (no CLI here exposes a live quota figure); it
    exists purely as an input a routing policy can consult, set by a human
    editing .agent-flow.json. An invalid/missing value always resolves to
    "unknown" rather than guessing "medium" as a false middle ground."""
    hint = ((config.get("providers", {}) or {}).get(provider, {}) or {}).get("budget_hint", "unknown")
    hint = str(hint).lower() if hint else "unknown"
    return hint if hint in VALID_BUDGET_HINTS else "unknown"


def remaining_capacity_hint(config: dict, provider: str) -> str:
    """Same discipline as budget_hint(), for a separate question: not
    "how constrained is this provider overall" but "how much of its
    currently-available window is left, specifically for Reset-Aware
    Resource Rebalance's use (see resource_rebalance.py)." Human-set
    only; an invalid/missing value is always "unknown", never guessed."""
    hint = ((config.get("providers", {}) or {}).get(provider, {}) or {}).get("remaining_capacity_hint", "unknown")
    hint = str(hint).lower() if hint else "unknown"
    return hint if hint in VALID_BUDGET_HINTS else "unknown"


def provider_reset_at(config: dict, provider: str) -> Optional[str]:
    """ISO-8601 timestamp (with offset) a human recorded as this
    provider's next quota reset, or None if unset. Never validated or
    parsed here -- resource_rebalance.reset_pressure() is responsible for
    treating an unparseable or already-past value as "no pressure" (a
    safe fallback), not this accessor."""
    value = ((config.get("providers", {}) or {}).get(provider, {}) or {}).get("reset_at")
    return value if isinstance(value, str) and value.strip() else None


VALID_CAPACITY_HINTS = ("low", "medium", "high", "unknown")
VALID_PROVIDERS = ("claude", "codex")
ISO_FMT = "%Y-%m-%dT%H:%M:%S%z"
_RELATIVE_PATTERN = None  # lazy-compiled


def _relative_re():
    global _RELATIVE_PATTERN
    if _RELATIVE_PATTERN is None:
        import re
        _RELATIVE_PATTERN = re.compile(r"^(\d+(?:\.\d+)?)\s*(h|d|m)$", re.IGNORECASE)
    return _RELATIVE_PATTERN


def parse_relative_time(value: str, *, now: str | None = None) -> str:
    """Convert '6h', '2d', '30m' to an absolute ISO-8601 timestamp string.
    Returns the absolute timestamp. Raises ValueError on bad input."""
    from datetime import datetime, timedelta, timezone
    m = _relative_re().match(value.strip())
    if not m:
        raise ValueError(f"相対時間の形式が不正です: {value!r}（例: 6h, 2d, 30m）")
    amount = float(m.group(1))
    unit = m.group(2).lower()
    if unit == "h":
        delta = timedelta(hours=amount)
    elif unit == "d":
        delta = timedelta(days=amount)
    elif unit == "m":
        delta = timedelta(minutes=amount)
    else:
        raise ValueError(f"未対応の単位: {unit}")
    if now:
        now_dt = datetime.strptime(now, ISO_FMT)
    else:
        now_dt = datetime.now().astimezone()
    target = now_dt + delta
    return target.strftime(ISO_FMT)


def parse_reset_time(value: str, *, now: str | None = None) -> str:
    """Accept either an absolute ISO-8601 timestamp or a relative offset
    (6h, 2d, 30m). Returns an absolute ISO-8601 string. Raises ValueError."""
    from datetime import datetime
    value = value.strip()
    if _relative_re().match(value):
        return parse_relative_time(value, now=now)
    try:
        datetime.strptime(value, ISO_FMT)
        return value
    except ValueError:
        pass
    raise ValueError(f"reset時刻の形式が不正です: {value!r}（ISO-8601例: 2026-09-14T18:00:00+0900 または相対: 6h, 2d）")


def provider_resource_updated_at(config: dict, provider: str) -> str | None:
    value = ((config.get("providers", {}) or {}).get(provider, {}) or {}).get("resource_updated_at")
    return value if isinstance(value, str) and value.strip() else None


def provider_resource_source(config: dict, provider: str) -> str | None:
    value = ((config.get("providers", {}) or {}).get(provider, {}) or {}).get("resource_source")
    return value if isinstance(value, str) and value.strip() else None


def _load_raw_config(repo_root: str) -> dict:
    """Load the raw user-written .agent-flow.json (not merged with defaults)."""
    path = os.path.join(repo_root, CONFIG_FILENAME)
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def _save_raw_config(repo_root: str, raw: dict) -> None:
    path = os.path.join(repo_root, CONFIG_FILENAME)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(raw, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")


def update_resource_state(
    repo_root: str, provider: str, *,
    capacity: str | None = None,
    reset_at: str | None = None,
    source: str = "manual",
    now: str | None = None,
) -> dict:
    """Update a provider's resource state in .agent-flow.json.
    Returns the updated provider section."""
    if provider not in VALID_PROVIDERS:
        raise ValueError(f"不正なprovider: {provider!r}（{', '.join(VALID_PROVIDERS)}のいずれか）")
    if capacity is not None and capacity not in VALID_CAPACITY_HINTS:
        raise ValueError(f"不正なcapacity: {capacity!r}（{', '.join(VALID_CAPACITY_HINTS)}のいずれか）")

    raw = _load_raw_config(repo_root)
    if "providers" not in raw:
        raw["providers"] = {}
    if provider not in raw["providers"]:
        raw["providers"][provider] = {}

    prov = raw["providers"][provider]
    if capacity is not None:
        prov["remaining_capacity_hint"] = capacity
    if reset_at is not None:
        prov["reset_at"] = reset_at

    from datetime import datetime
    if now:
        prov["resource_updated_at"] = now
    else:
        prov["resource_updated_at"] = datetime.now().astimezone().strftime(ISO_FMT)
    prov["resource_source"] = source

    _save_raw_config(repo_root, raw)
    return prov


def clear_resource_state(repo_root: str, provider: str) -> None:
    """Reset a provider's resource state to defaults in .agent-flow.json."""
    if provider not in VALID_PROVIDERS:
        raise ValueError(f"不正なprovider: {provider!r}（{', '.join(VALID_PROVIDERS)}のいずれか）")

    raw = _load_raw_config(repo_root)
    if "providers" not in raw or provider not in raw.get("providers", {}):
        return
    prov = raw["providers"][provider]
    for key in ("remaining_capacity_hint", "reset_at", "resource_updated_at", "resource_source"):
        prov.pop(key, None)
    if not prov:
        del raw["providers"][provider]
    if not raw.get("providers"):
        raw.pop("providers", None)
    _save_raw_config(repo_root, raw)


def is_resource_state_stale(config: dict, provider: str, *, now: str | None = None, stale_hours: float = 12.0) -> bool | None:
    """True if the resource state for this provider was last updated more than
    stale_hours ago. None if updated_at is not set (unknown freshness)."""
    from datetime import datetime
    updated_at = provider_resource_updated_at(config, provider)
    if not updated_at:
        return None
    try:
        updated_dt = datetime.strptime(updated_at, ISO_FMT)
    except ValueError:
        return None
    if now:
        now_dt = datetime.strptime(now, ISO_FMT)
    else:
        now_dt = datetime.now().astimezone()
    hours = (now_dt - updated_dt).total_seconds() / 3600.0
    return hours > stale_hours


def reset_schedule_config(config: dict, provider: str) -> dict | None:
    """A provider's registered recurring reset schedule (v1.2, see
    reset_schedule.py), or None if not configured -- the normal default
    state. Never validated here (reset_schedule.validate_schedule() is
    the single validation point, called by cli.py before this is ever
    persisted); this accessor just returns whatever dict is present, or
    None for anything that isn't actually a dict (defensive against a
    hand-edited .agent-flow.json)."""
    value = ((config.get("providers", {}) or {}).get(provider, {}) or {}).get("reset_schedule")
    return value if isinstance(value, dict) else None


def update_reset_schedule(repo_root: str, provider: str, schedule: dict) -> dict:
    """Persist a provider's reset schedule into .agent-flow.json. Callers
    (cli.py) are expected to have already validated `schedule` via
    reset_schedule.validate_schedule() -- this function only writes."""
    if provider not in VALID_PROVIDERS:
        raise ValueError(f"不正なprovider: {provider!r}（{', '.join(VALID_PROVIDERS)}のいずれか）")

    raw = _load_raw_config(repo_root)
    if "providers" not in raw:
        raw["providers"] = {}
    if provider not in raw["providers"]:
        raw["providers"][provider] = {}
    raw["providers"][provider]["reset_schedule"] = schedule
    _save_raw_config(repo_root, raw)
    return schedule


def clear_reset_schedule(repo_root: str, provider: str) -> None:
    """Remove a provider's reset schedule from .agent-flow.json, reverting
    to manual-only reset_at/capacity management. Does not touch the
    provider's manual remaining_capacity_hint/reset_at/resource_updated_at
    -- those are a separate lifecycle (see clear_resource_state)."""
    if provider not in VALID_PROVIDERS:
        raise ValueError(f"不正なprovider: {provider!r}（{', '.join(VALID_PROVIDERS)}のいずれか）")

    raw = _load_raw_config(repo_root)
    if "providers" not in raw or provider not in raw.get("providers", {}):
        return
    prov = raw["providers"][provider]
    prov.pop("reset_schedule", None)
    if not prov:
        del raw["providers"][provider]
    if not raw.get("providers"):
        raw.pop("providers", None)
    _save_raw_config(repo_root, raw)


def update_pilot_config(repo_root: str, patch: dict) -> dict:
    """Merge `patch` (see pilot.build_pilot_config_patch()) into
    .agent-flow.json. Only ever touches the project-local config file --
    same read-raw/merge/write-raw pattern update_reset_schedule() above
    already uses, never a second config system. Never touches git state,
    global git config, or ~/.codex/config.toml."""
    raw = _load_raw_config(repo_root)
    merged = _deep_merge(raw, patch)
    _save_raw_config(repo_root, merged)
    return merged


def resolve_profile(explicit_profile: str | None, config: dict) -> str:
    """--profile (or --auto, mapped to "auto" by the caller) always wins;
    otherwise falls back to .agent-flow.json's permissions.profile, and
    finally to "manual" if even that is missing/invalid. Never silently
    upgrades to "auto" -- that only ever happens via an explicit flag."""
    if explicit_profile:
        if explicit_profile not in VALID_PROFILES:
            raise ValueError(f"invalid profile: {explicit_profile} (must be one of {VALID_PROFILES})")
        return explicit_profile
    configured = config.get("permissions", {}).get("profile", "manual")
    return configured if configured in VALID_PROFILES else "manual"
