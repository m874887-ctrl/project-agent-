"""Privacy-safe experiment exports from already-recorded run metrics.

Exports are built from a fixed allowlist of aggregate metrics and routing
metadata.  They never include source/file contents, prompt text, diffs,
secrets, repository paths or names, or changed file names; unknown values
remain ``UNKNOWN`` or ``None`` and are never guessed.
"""
from __future__ import annotations

from typing import Optional

from . import config as config_mod, metrics as metrics_mod, pilot, runstore


def _provider_name(value: object) -> Optional[str]:
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    return normalized if normalized in ("claude", "codex") else None


def export_run(repo_root: str, run_id: str) -> dict:
    """Return one run's privacy-safe export record."""
    values = metrics_mod.collect_run(repo_root, run_id, allow_log_scan=True).values
    meta = runstore.load_metadata(repo_root, run_id)
    config = config_mod.load_config(repo_root)

    provider = meta.get("selected_provider") or values.get("executor")
    provider_key = _provider_name(meta.get("selected_provider")) or _provider_name(provider)
    profile = pilot.codex_profile(config)
    requested_model = values.get("requested_models", metrics_mod.UNKNOWN)
    requested_effort = None
    if provider_key == "codex":
        requested_model = profile.get("model") or requested_model
        requested_effort = profile.get("reasoning_effort")

    observed = values.get("observed_models", metrics_mod.UNKNOWN)
    actual_model_confirmed = observed not in (None, "", metrics_mod.UNKNOWN)
    failures = meta.get("invocation_failures") or []
    last_failure = failures[-1] if failures and isinstance(failures[-1], dict) else None

    def provider_metric(suffix: str):
        if provider_key is None:
            return metrics_mod.UNKNOWN
        return values.get(f"{provider_key}_{suffix}", metrics_mod.UNKNOWN)

    return {
        "timestamp": meta.get("created_at"),
        "run_id": run_id,
        "task_category": values.get("preflight_risk", metrics_mod.UNKNOWN),
        "provider": provider,
        "requested_model": requested_model,
        "requested_effort": requested_effort,
        "actual_model_confirmed": actual_model_confirmed,
        "actual_effort_confirmed": False,
        "calls": {
            "claude": values.get("claude_calls", metrics_mod.UNKNOWN),
            "codex": values.get("codex_calls", metrics_mod.UNKNOWN),
        },
        "tokens": {
            "input": provider_metric("input_tokens"),
            "cached_input": provider_metric("cache_read_input_tokens"),
            "output": provider_metric("output_tokens"),
            "reasoning_output": None,
        },
        "elapsed_seconds": values.get("elapsed_seconds", metrics_mod.UNKNOWN),
        "test_result": values.get("task_result", metrics_mod.UNKNOWN),
        "failure_class": last_failure.get("category") if last_failure else None,
        "routing": {
            "normal_provider": meta.get("normal_provider"),
            "selected_provider": meta.get("selected_provider"),
            "rebalance_applied": meta.get("rebalance_applied"),
            "rebalance_reason": meta.get("rebalance_reason"),
        },
        "pilot_blocked": meta.get("pilot_blocked", False),
        "human_feedback": None,
    }


def export_runs(repo_root: str, run_ids=None) -> list[dict]:
    """Export ``run_ids``, or every recorded run when omitted."""
    selected = runstore.list_runs(repo_root) if run_ids is None else run_ids
    return [export_run(repo_root, run_id) for run_id in selected]
