"""Opus escalation candidate detection.

Model strategy this module exists to enforce (v0.5: escalation eligibility
is decided at *runtime*, independent of which workflow the request started
in -- initial static risk only ever decided which workflow to enter, never
whether escalation is allowed):

    LOW    -> fast path first. A test failure there can fall back to the
              full baseline workflow (Sonnet fix rounds), and *that* can
              still become an escalation candidate -- LOW no longer bans it.
    MEDIUM -> Sonnet planner + implement + QA + Sonnet fixes (baseline).
              Exhausting the fix-round budget can become a candidate too.
    HIGH   -> baseline workflow by default, same candidate path as above.
    (HUMAN_REQUIRED is a separate axis entirely -- see EXCLUDED_STATUSES.)

What actually gates escalation is check_preconditions(): the spec must be
confirmed, the run must not be HUMAN_REQUIRED/EXTERNAL_CHANGE_DETECTED/
REVERTED_CHANGES_DETECTED, and there must be no canonical-spec-conflict
signal from preflight. Only once every precondition holds does evaluate()
look at the round-count/self-report whitelist below.

Core rule this module must never violate: spec ambiguity is never Opus's
job to resolve. "A more capable model may decide the spec on its own" is
forbidden behaviour. Anything ambiguous routes to HUMAN_REQUIRED, never to
an escalation candidate -- the two must never be conflated. Opus is invoked
(later, manually, by a human running `agent-flow escalate <RUN_ID>`) only to
apply *more reasoning* to an already-confirmed spec that Sonnet has
concretely failed to implement within a bounded number of attempts.

Escalation is a staged fallback, never an immediate substitute for a first
failure: a request only reaches evaluate() with a real chance of becoming a
candidate after it has already gone through the normal Sonnet fix-round
loop (see cli.py's _auto_fix_loop) -- there is no code path that jumps a
LOW-risk fast-path failure straight to Opus.

No real Opus (or Sonnet) call happens anywhere in this module -- it only
classifies metadata/text that some other part of the pipeline already
produced.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

# Statuses that must NEVER become an Opus escalation candidate, regardless of
# Sonnet attempt count or anything Sonnet said. These mean "a human must
# decide", not "Sonnet couldn't implement it" -- Opus is not a substitute
# for a human spec/design decision, an external-change recovery, or a
# reverted-changes recovery.
EXCLUDED_STATUSES = (
    "HUMAN_REQUIRED",
    "EXTERNAL_CHANGE_DETECTED",
    "REVERTED_CHANGES_DETECTED",
)

# preflight.py rule IDs that mean "this request conflicts with (or tries to
# rewrite) the canonical spec". A request carrying one of these can never
# become an escalation candidate, regardless of risk level -- Opus is not
# there to arbitrate a spec conflict, only to implement an agreed spec.
CANONICAL_CONFLICT_SIGNALS = ("R09b_spec_edit", "R09c_self_contradiction")

CONDITION_TEST_FAILURE = "C1_test_failure_after_implementation"
CONDITION_ROUNDS_EXHAUSTED = "C2_fix_rounds_exhausted"
CONDITION_QA_CANNOT_FIX = "C3_qa_identifies_but_cannot_fix"
CONDITION_COMPLEXITY = "C4_high_complexity_reasoning_needed"
CONDITION_CYCLING = "C5_fixes_cycling_same_root_cause"
CONDITION_PROVABLY_LOCAL_UNFIXABLE = "C6_provably_not_locally_fixable"

# Conditions Sonnet itself can raise via the structured self-report marker,
# independent of round count. C1/C2 are round-count-driven and are decided
# by evaluate() itself, never by parsing Sonnet's prose.
_SONNET_SIGNALABLE_CONDITIONS = (
    CONDITION_QA_CANNOT_FIX, CONDITION_COMPLEXITY, CONDITION_CYCLING,
    CONDITION_PROVABLY_LOCAL_UNFIXABLE,
)

# The heading Sonnet's QA/fix prompts are instructed to emit when it
# concludes (on its own, about its own attempt -- not about the spec) that a
# stronger model is warranted. See templates.py for the prompt wording that
# introduces this to Sonnet.
_SONNET_SIGNAL_RE = re.compile(
    r"##\s*モデルエスカレーション推奨\s*\n"
    r"condition:\s*(?P<condition>[A-Za-z0-9_]+)\s*\n"
    r"reason:\s*(?P<reason>.+?)(?:\n\s*\n|\Z)",
    re.DOTALL,
)


@dataclass(frozen=True)
class EscalationDecision:
    candidate: bool
    condition_id: Optional[str] = None
    reason: Optional[str] = None
    excluded_by: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "candidate": self.candidate,
            "condition_id": self.condition_id,
            "reason": self.reason,
            "excluded_by": self.excluded_by,
        }


def is_excluded(meta: dict) -> Optional[str]:
    """The excluded status name if this run must never be an escalation
    candidate, else None. Always checked first, before any whitelist
    condition -- exclusion always wins over a whitelist match."""
    if meta.get("executor") == "HUMAN_REQUIRED" or meta.get("halted_human_required"):
        return "HUMAN_REQUIRED"
    if meta.get("external_change_detected"):
        return "EXTERNAL_CHANGE_DETECTED"
    if meta.get("reverted_changes_detected"):
        return "REVERTED_CHANGES_DETECTED"
    return None


def scan_sonnet_escalation_signal(text: str) -> Optional[dict]:
    """Sonnet's own structured self-report that it believes a stronger model
    is needed (C3/C4/C5/C6). There is deliberately no code path that infers
    "Sonnet is struggling" from free-form prose -- only this exact marker."""
    if not text:
        return None
    m = _SONNET_SIGNAL_RE.search(text)
    if not m:
        return None
    condition = m.group("condition").strip()
    if condition not in _SONNET_SIGNALABLE_CONDITIONS:
        return None
    return {"condition": condition, "reason": m.group("reason").strip()}


def check_preconditions(
    meta: dict, req=None, preflight_signals: Optional[list[str]] = None,
) -> Optional[EscalationDecision]:
    """Hard gate, checked before any whitelist condition. Returns a
    non-candidate EscalationDecision if a precondition fails, else None
    (meaning: proceed to the round-count/self-report whitelist).

    `req` (a parsed RequestPacket) and `preflight_signals` are optional so
    every pre-v0.5 caller of evaluate() -- which never supplied them --
    keeps working unchanged: without a req, the design-confirmed check is
    skipped (there's nothing to check), and without preflight_signals, the
    canonical-conflict check is skipped likewise. cli.py's real call sites
    always supply both."""
    excluded = is_excluded(meta)
    if excluded:
        return EscalationDecision(
            candidate=False, excluded_by=excluded,
            reason=f"{excluded} はOpus escalationの対象外（人間の判断が必要な事象のため）",
        )
    if req is not None:
        design_status = (getattr(req, "design_status", None) or "").strip().lower()
        if design_status != "confirmed":
            return EscalationDecision(
                candidate=False,
                reason="design_statusがconfirmedではないため対象外（仕様不明はHUMAN_REQUIREDへ）",
            )
    if preflight_signals and (set(preflight_signals) & set(CANONICAL_CONFLICT_SIGNALS)):
        return EscalationDecision(
            candidate=False,
            reason="canonical仕様との矛盾/書き換えシグナルがあるため対象外",
        )
    return None


def evaluate(
    meta: dict,
    config: dict,
    *,
    sonnet_attempts: int,
    test_counts: Optional[dict],
    sonnet_report_text: str = "",
    req=None,
    preflight_signals: Optional[list[str]] = None,
) -> EscalationDecision:
    """Whether the current failure is an Opus escalation candidate.

    Called for any risk level (v0.5) -- initial risk decides which
    workflow a request enters, not whether it may later escalate. What
    actually gates this is check_preconditions() below.
    """
    pre = check_preconditions(meta, req, preflight_signals)
    if pre is not None:
        return pre

    signal = scan_sonnet_escalation_signal(sonnet_report_text)
    if signal:
        return EscalationDecision(candidate=True, condition_id=signal["condition"], reason=signal["reason"])

    if not test_counts or not test_counts.get("failed_bool", False):
        return EscalationDecision(candidate=False, reason="テストが失敗していない")

    max_rounds = max(1, int((config.get("workflow", {}) or {}).get("max_sonnet_fix_rounds", 2)))
    if sonnet_attempts < max_rounds:
        return EscalationDecision(
            candidate=False,
            reason=f"Sonnet修正 {sonnet_attempts}/{max_rounds} 回目、まだ閾値未到達",
        )
    failed_desc = test_counts.get("failed") if test_counts.get("failed") is not None else f"exit_code={test_counts.get('exit_code')}"
    return EscalationDecision(
        candidate=True, condition_id=CONDITION_ROUNDS_EXHAUSTED,
        reason=f"{max_rounds}回のSonnet修正後もテストが失敗しています（{failed_desc}）",
    )


def check_budget(*, opus_calls_so_far: int, total_cost_so_far, config: dict) -> tuple[bool, Optional[str]]:
    """Whether a (future) real Opus call is currently allowed under the cost
    guard. Compares only MEASURED so-far figures against the configured
    caps -- there is no per-call Opus price hardcoded here, so a
    prospective-call check against max_cost_usd_per_run is intentionally not
    attempted (that would mean fabricating an unknown unit price)."""
    budget = config.get("budget", {}) or {}
    max_calls = budget.get("max_opus_calls_per_run")
    if max_calls is not None and opus_calls_so_far >= int(max_calls):
        return False, f"max_opus_calls_per_run（{max_calls}）に達しています（現在 {opus_calls_so_far} 回）"
    max_cost = budget.get("max_cost_usd_per_run")
    if max_cost is not None and isinstance(total_cost_so_far, (int, float)) and total_cost_so_far >= float(max_cost):
        return False, f"max_cost_usd_per_run（${max_cost}）に既に達しています（現在 ${total_cost_so_far}）"
    return True, None


def build_escalation_state(
    *, candidate: bool, from_model: str, to_model: str, reason: Optional[str],
    sonnet_attempts: int, approved: bool = False, executed: bool = False,
) -> dict:
    return {
        "candidate": candidate,
        "from_model": from_model,
        "to_model": to_model,
        "reason": reason,
        "sonnet_attempts": sonnet_attempts,
        "approved": approved,
        "executed": executed,
    }
