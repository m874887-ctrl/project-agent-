"""Deterministic executor routing (Codex-first, v0.11).

Motivation: a dogfood run showed 44 Claude calls against 1 Codex call.
The planner-based executor decision (see classify.py) is itself a Claude
call, so even routing *implementation* to Codex never reduced Claude
usage to zero -- Claude was always asked first, as planner, which model
to hand the work to. This module never calls an LLM (same discipline as
preflight.py): the choice is a pure function of the already-computed
static risk level (preflight.py, unchanged) and the human-set
`providers.*.budget_hint` config values (unchanged from v0.10 except that
they are now actually read by something).

Policy (fixed, not configurable beyond budget_hint -- see
docs/AGENT_FLOW.md's v0.11 section for the rationale and the explicitly
rejected alternatives):

    HIGH   -> always claude, regardless of budget_hint. HIGH risk exists
              precisely because tests are not a sufficient safety net; a
              cheap provider must never be substituted for that reason.
    LOW    -> always codex. This is the acceptance criterion this module
              exists to satisfy ("LOW risk task, Claude calls = 0") --
              there is deliberately no budget_hint branch here that could
              reintroduce a Claude call for a LOW-risk task.
    MEDIUM -> codex, UNLESS codex's own budget_hint is exactly "low" AND
              claude's budget_hint is "medium" or "high" -- in which case
              claude is used directly instead of attempting (and likely
              failing/retrying against) a constrained Codex. Any other
              combination, including "unknown" on either side, keeps the
              MEDIUM default of codex. "unknown" is never treated as
              "low" -- an unset hint must never quietly behave like a
              constraint that was never actually asserted.

This module decides *the initial choice only*. Whether a MEDIUM task that
starts on Codex later falls back to Claude because of a real failure
signal (test failure, invocation error, an explicit spec question) is a
runtime decision made in cli.py's routed-path flow, not here -- this
function is never re-consulted mid-run to "reconsider" based on how the
Codex attempt is going.
"""
from __future__ import annotations

from dataclasses import dataclass

from . import config as config_mod
from . import preflight

PROVIDER_CLAUDE = "claude"
PROVIDER_CODEX = "codex"


@dataclass(frozen=True)
class RoutingDecision:
    provider: str  # "claude" | "codex"
    reason: str
    risk: str
    claude_budget_hint: str
    codex_budget_hint: str

    def to_dict(self) -> dict:
        return {
            "provider": self.provider,
            "reason": self.reason,
            "risk": self.risk,
            "claude_budget_hint": self.claude_budget_hint,
            "codex_budget_hint": self.codex_budget_hint,
        }


def select_executor(risk: str, config: dict) -> RoutingDecision:
    claude_hint = config_mod.budget_hint(config, "claude")
    codex_hint = config_mod.budget_hint(config, "codex")

    if risk == preflight.RISK_HIGH:
        return RoutingDecision(
            provider=PROVIDER_CLAUDE,
            reason="HIGH risk: budget_hintに関わらず常にClaude（安全側の判定にコストを理由に妥協しない）",
            risk=risk, claude_budget_hint=claude_hint, codex_budget_hint=codex_hint,
        )

    if risk == preflight.RISK_LOW:
        return RoutingDecision(
            provider=PROVIDER_CODEX,
            reason="LOW risk: 常にCodexを優先（Claude呼び出し0件を維持する方針）",
            risk=risk, claude_budget_hint=claude_hint, codex_budget_hint=codex_hint,
        )

    # MEDIUM
    if codex_hint == "low" and claude_hint in ("medium", "high"):
        return RoutingDecision(
            provider=PROVIDER_CLAUDE,
            reason=f"MEDIUM risk: codex budget_hint=low かつ claude budget_hint={claude_hint} のためClaudeを直接使用",
            risk=risk, claude_budget_hint=claude_hint, codex_budget_hint=codex_hint,
        )
    return RoutingDecision(
        provider=PROVIDER_CODEX,
        reason="MEDIUM risk: Codexを優先（明確な失敗シグナルが出た場合のみbaseline workflow経由でClaudeへ）",
        risk=risk, claude_budget_hint=claude_hint, codex_budget_hint=codex_hint,
    )
