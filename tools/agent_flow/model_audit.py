"""Model Usage Audit: classifies whether the model(s) a call actually
billed match what was requested, without ever assuming a naive 1:1 name
comparison.

Why this exists: a real Claude CLI call made with `--model sonnet` can
still report more than one model in its `modelUsage` (observed in practice:
`claude-sonnet-5` alongside `claude-haiku-4-5-20251001` in a single
invocation). Treating that as `requested != actual -> MISMATCH` would be a
false alarm. Classification instead happens at the *model family* level
(sonnet / opus / haiku / ...), and is deliberately conservative: whenever
family identification is not fully confident, the result is UNVERIFIED,
never MODEL_MISMATCH. See classify_usage()'s docstring for the exact rule.

No AI adapter, no git, no subprocess -- this module only classifies data
someone else already recorded.
"""
from __future__ import annotations

from typing import Optional

STATUS_CONSISTENT = "CONSISTENT"
STATUS_MIXED_USAGE = "MIXED_USAGE"
STATUS_UNVERIFIED = "UNVERIFIED"
STATUS_MODEL_MISMATCH = "MODEL_MISMATCH"

# Known model name families. Extend this tuple as new families ship --
# nothing else in this module needs to change to recognize a new alias or
# a new real model name, since family extraction is just a substring check
# against this list.
KNOWN_FAMILIES = ("sonnet", "opus", "haiku", "fable")

# Worst-first ordering used when aggregating multiple calls' statuses into
# one overall status (see aggregate_status()).
SEVERITY = {STATUS_MODEL_MISMATCH: 3, STATUS_MIXED_USAGE: 2, STATUS_UNVERIFIED: 1, STATUS_CONSISTENT: 0}


def model_family(name: Optional[str]) -> Optional[str]:
    """Extracts a known family (e.g. "sonnet") from a real model name
    (e.g. "claude-sonnet-5") or a bare alias ("sonnet"). Returns None for
    anything that doesn't contain a known family token -- never a guessed
    family, so a genuinely new/unknown model name is never silently
    misclassified into an existing one."""
    if not name:
        return None
    lowered = name.lower()
    for family in KNOWN_FAMILIES:
        if family in lowered:
            return family
    return None


def classify_usage(requested_model: Optional[str], actual_models: Optional[list[str]]) -> dict:
    """Classifies one call's requested-vs-actual model usage into exactly
    one of CONSISTENT / MIXED_USAGE / UNVERIFIED / MODEL_MISMATCH.

    Rules, safest-first:
    - No actual_models recorded at all -> UNVERIFIED (nothing to compare).
    - requested_model's family can't be identified -> UNVERIFIED (we don't
      know what we'd even be checking actual_models against).
    - The requested family IS found among actual_models' families:
        - and nothing else is present -> CONSISTENT
        - and something else is also present -> MIXED_USAGE (informational,
          never escalated to MODEL_MISMATCH by itself)
    - The requested family is NOT found among actual_models' families:
        - but at least one actual model's family is unidentifiable ->
          UNVERIFIED (that unidentified model could, for all we know, BE
          the requested family under a name this module doesn't recognize
          yet -- never guess a mismatch when there is real ambiguity)
        - and every actual model's family was positively identified as
          something other than requested -> MODEL_MISMATCH
    """
    requested_family = model_family(requested_model)
    if not actual_models:
        return {"status": STATUS_UNVERIFIED, "requested_family": requested_family, "actual_families": []}
    if requested_family is None:
        actual_families = [model_family(m) for m in actual_models]
        return {"status": STATUS_UNVERIFIED, "requested_family": None, "actual_families": actual_families}

    actual_families = [model_family(m) for m in actual_models]
    if requested_family in actual_families:
        others = {f for f in actual_families if f != requested_family}
        status = STATUS_MIXED_USAGE if others else STATUS_CONSISTENT
        return {"status": status, "requested_family": requested_family, "actual_families": actual_families}

    if any(f is None for f in actual_families):
        return {"status": STATUS_UNVERIFIED, "requested_family": requested_family, "actual_families": actual_families}
    return {"status": STATUS_MODEL_MISMATCH, "requested_family": requested_family, "actual_families": actual_families}


def aggregate_status(statuses: list[str]) -> str:
    """Worst-first rollup of several calls' statuses into one. Empty input
    is UNVERIFIED (nothing was measured), never CONSISTENT (that would
    claim a check that never happened)."""
    if not statuses:
        return STATUS_UNVERIFIED
    return max(statuses, key=lambda s: SEVERITY.get(s, SEVERITY[STATUS_UNVERIFIED]))


ROLES = ("planner", "resume_planner", "implement", "qa", "escalate", "codex", "other")


def model_usage_by_role(records: list[dict]) -> dict:
    """Per-role breakdown: {role: {requested_model, actual_models, status}}
    for the *last* record seen for that role (later rounds supersede
    earlier ones in the same role, e.g. qa round 2 supersedes round 1)."""
    by_role: dict[str, dict] = {}
    for record in records:
        role = record.get("role", "other")
        requested = record.get("requested_model")
        actual = record.get("actual_models") or record.get("models")
        classification = classify_usage(requested, actual)
        by_role[role] = {
            "requested_model": requested,
            "actual_models": actual or [],
            "status": classification["status"],
        }
    return by_role
