"""Parse the "推奨executor" decision out of a claude_plan.md report.

Fail-safe by design: if the field is missing or unparseable, this returns
HUMAN_REQUIRED rather than guessing CLAUDE or CODEX. An ambiguous plan
should stop automation, not silently pick a side.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

VALID_EXECUTORS = ("CLAUDE", "CODEX", "HUMAN_REQUIRED")

_HEADING_RE = re.compile(
    # Tolerates a leading "- "/"* " bullet and/or **bold**/*italic* markdown
    # around the token -- observed in practice from a real Claude response
    # ("## 推奨executor\n**CLAUDE**\n...").
    r"#{1,6}\s*推奨executor\s*\n+\s*(?:[-*]\s*)?\**(CLAUDE|CODEX|HUMAN_REQUIRED)\**\b",
    re.IGNORECASE,
)
_FALLBACK_RE = re.compile(r"\b(CLAUDE|CODEX|HUMAN_REQUIRED)\b")


@dataclass
class ExecutorDecision:
    executor: str
    matched_via: str  # "heading" | "fallback" | "not_found"
    raw_snippet: Optional[str]


def parse_executor(plan_text: str) -> ExecutorDecision:
    match = _HEADING_RE.search(plan_text)
    if match:
        value = match.group(1).upper()
        return ExecutorDecision(executor=value, matched_via="heading", raw_snippet=match.group(0))

    # Fallback: look only at the tail of the document (after the last
    # occurrence of the heading text, if present at all without the exact
    # expected shape) to reduce the chance of matching an unrelated mention
    # of one of these words earlier in the plan (e.g. in "CODEXを推奨する例").
    idx = plan_text.rfind("推奨executor")
    search_region = plan_text[idx:] if idx != -1 else plan_text
    match = _FALLBACK_RE.search(search_region)
    if match:
        return ExecutorDecision(
            executor=match.group(1).upper(), matched_via="fallback", raw_snippet=match.group(0)
        )

    return ExecutorDecision(executor="HUMAN_REQUIRED", matched_via="not_found", raw_snippet=None)
