"""Best-effort classification of why an AI CLI invocation failed.

Motivation: during the 2026-09-13 unattended run ("Night Ops"), a Claude
usage-limit exhaustion was indistinguishable in the run's own records from
any other kind of failure (a real bug, a timeout, a missing binary). This
module gives every failed invocation a category so a human (or a future
routing policy) can tell "we ran out of Claude quota" apart from "the CLI
crashed" apart from "the prompt was too long for this model" without
re-reading raw stderr by hand.

This is pattern matching over CLI stdout/stderr text, not a structured API
response -- neither `claude`'s nor `codex`'s CLI exposes a typed error code
for these cases as of the versions this project has been verified against
(see docs/AGENT_FLOW.md). Every result therefore carries a `confidence` of
"heuristic" (a known substring matched) or "unclassified" (none did, so it
falls back to the generic INVOCATION_FAILED bucket) -- never claim
certainty this module cannot actually have. Patterns are deliberately
broad/English+Japanese and may both over- and under-match; treat this as a
triage aid, not ground truth.
"""
from __future__ import annotations

import re
from typing import Optional

PROVIDER_QUOTA_EXHAUSTED = "PROVIDER_QUOTA_EXHAUSTED"
RATE_LIMIT = "RATE_LIMIT"
CONTEXT_LIMIT = "CONTEXT_LIMIT"
INVOCATION_FAILED = "INVOCATION_FAILED"

CATEGORIES = (PROVIDER_QUOTA_EXHAUSTED, RATE_LIMIT, CONTEXT_LIMIT, INVOCATION_FAILED)

# Checked in this order -- quota/usage-limit phrasing is checked before the
# more generic "rate limit" bucket since "usage limit" text sometimes also
# contains the word "limit" alone, which would otherwise mis-sort into
# RATE_LIMIT.
_PATTERNS: tuple[tuple[str, re.Pattern], ...] = (
    (PROVIDER_QUOTA_EXHAUSTED, re.compile(
        r"usage limit|usage cap|monthly limit|quota exceeded|quota_exceeded|"
        r"利用制限|使用量上限|月間.{0,4}上限",
        re.IGNORECASE,
    )),
    (RATE_LIMIT, re.compile(
        r"rate limit|rate_limit|too many requests|\b429\b|レート制限",
        re.IGNORECASE,
    )),
    (CONTEXT_LIMIT, re.compile(
        r"context length|context_length_exceeded|maximum context|prompt is too long|"
        r"context window|コンテキスト長|コンテキストウィンドウ",
        re.IGNORECASE,
    )),
)


def classify_text(text: str) -> Optional[str]:
    """First matching category for raw CLI output, or None if nothing
    matched (caller decides the INVOCATION_FAILED fallback)."""
    for category, pattern in _PATTERNS:
        if pattern.search(text):
            return category
    return None


def classify_failure(result) -> dict:
    """Classify a failed `CommandResult` (or any object exposing the same
    stdout/stderr/error/timed_out attributes). Only meaningful to call when
    the invocation actually failed -- callers are responsible for checking
    `not result.ok` (or equivalent) first; this function does not itself
    re-derive success/failure.

    Returns {"category": one of CATEGORIES, "confidence": "heuristic" |
    "unclassified", "matched_in": "stdout"|"stderr"|"error"|None}.
    """
    stdout = getattr(result, "stdout", "") or ""
    stderr = getattr(result, "stderr", "") or ""
    error = getattr(result, "error", "") or ""

    for label, text in (("stderr", stderr), ("stdout", stdout), ("error", error)):
        category = classify_text(text)
        if category:
            return {"category": category, "confidence": "heuristic", "matched_in": label}

    return {"category": INVOCATION_FAILED, "confidence": "unclassified", "matched_in": None}
