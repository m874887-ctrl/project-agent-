"""Decide what happens after a Claude/Codex invocation fails with a
provider-capacity classification (see failure_classify.py) -- v0.12.

This module answers exactly one question: given a failure category, the
provider that failed, this request's static risk, and the run's existing
safety state, should agent-flow (a) fall back to the other provider once,
(b) pause the run for a human, or (c) leave the existing "mark step
failed, stop" behavior completely alone (STOP). It never itself calls an
AI, never retries the same provider, and never falls back more than once
per run (MAX_FALLBACKS_PER_RUN) -- a second capacity failure after a
fallback already happened always pauses, never ping-pongs.

Deliberately reuses escalation.py's existing safety preconditions
(is_excluded / CANONICAL_CONFLICT_SIGNALS) rather than re-deriving them:
the same categories that must never be worked around by a stronger model
(HUMAN_REQUIRED, EXTERNAL_CHANGE_DETECTED, REVERTED_CHANGES_DETECTED, a
canonical-spec-conflict signal) must equally never be worked around by
switching providers -- a provider swap is not a substitute for a human
decision any more than Opus escalation is.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from . import escalation, failure_classify, preflight

FALLBACK = "FALLBACK"
PAUSE = "PAUSE"
STOP = "STOP"  # existing pre-v0.12 behavior: mark the step failed, do nothing else

MAX_FALLBACKS_PER_RUN = 1

# Only these two categories are ever about *provider capacity* -- a
# CONTEXT_LIMIT or INVOCATION_FAILED failure is not fixed by switching
# providers (a context-too-large failure would likely recur with a
# different token budget on the other provider too; a generic invocation
# failure -- crash, missing binary, bad flags -- says nothing about the
# *other* provider's availability at all). Both keep the pre-existing
# STOP behavior unchanged.
_CAPACITY_CATEGORIES = (failure_classify.PROVIDER_QUOTA_EXHAUSTED, failure_classify.RATE_LIMIT)


@dataclass(frozen=True)
class FallbackDecision:
    action: str  # FALLBACK | PAUSE | STOP
    reason: str
    target_provider: Optional[str] = None

    def to_dict(self) -> dict:
        return {"action": self.action, "reason": self.reason, "target_provider": self.target_provider}


def decide(
    *, category: str, failed_provider: str, risk: str, meta: dict,
    req=None, preflight_signals: Optional[list] = None,
    other_provider_known_exhausted: bool = False, fallback_count_so_far: int = 0,
) -> FallbackDecision:
    if category not in _CAPACITY_CATEGORIES:
        return FallbackDecision(
            STOP, f"{category}はprovider容量の問題ではないため、既存のstop-on-failure挙動を維持します",
        )

    excluded = escalation.is_excluded(meta)
    if excluded:
        return FallbackDecision(
            PAUSE, f"{excluded}状態のためprovider切替では解決できません。人間の判断待ちでPAUSEします",
        )

    if preflight_signals and (set(preflight_signals) & set(escalation.CANONICAL_CONFLICT_SIGNALS)):
        return FallbackDecision(
            PAUSE, "canonical仕様との矛盾/書き換えシグナルがあるため、provider切替で回避せずPAUSEします",
        )

    if req is not None:
        design_status = (getattr(req, "design_status", None) or "").strip().lower()
        if design_status != "confirmed":
            return FallbackDecision(
                PAUSE, "design_statusがconfirmedではないため、provider切替では解決できずPAUSEします",
            )

    if risk == preflight.RISK_HIGH:
        return FallbackDecision(
            PAUSE, "HIGH risk taskはprovider切替で代替せず、人間の判断待ちでPAUSEします（コスト理由での格下げ禁止と同じ原則）",
        )

    if other_provider_known_exhausted:
        return FallbackDecision(
            PAUSE, "両providerとも容量枯渇が報告済みのためfallback先がなく、PAUSEします",
        )

    if fallback_count_so_far >= MAX_FALLBACKS_PER_RUN:
        return FallbackDecision(
            PAUSE, f"このrunで既にfallbackを{fallback_count_so_far}回実施済み（上限{MAX_FALLBACKS_PER_RUN}）のため、"
                   f"これ以上provider間を往復させずPAUSEします",
        )

    other = "claude" if failed_provider == "codex" else "codex"
    return FallbackDecision(
        FALLBACK,
        f"{failed_provider}が{category}のため、{other}（現時点で枯渇報告なし）へ切り替えます"
        f"（risk={risk}はHIGHではなく、HUMAN_REQUIRED/EXTERNAL_CHANGE/仕様矛盾のいずれも検出されていません）",
        target_provider=other,
    )
