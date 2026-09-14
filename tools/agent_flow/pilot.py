"""Codex-only External Pilot (v0.1).

For a collaborator who does not use Claude at all: agent-flow's
measurement/context-reduction value delivered through Codex alone,
with a structural guarantee of zero Claude calls, using the existing
routing/session-gate/fast-path machinery unmodified -- this module
adds no second workflow, no second state machine, and no new provider.

Design summary (see docs/AGENT_FLOW.md's Pilot section for the full
reasoning):

  - Pilot is config, not code branching elsewhere: `config["pilot"]`
    (see config.py's DEFAULT_CONFIG) has `enabled`/`claude_disabled`/
    `codex_model`/`codex_reasoning_effort`. Every field defaults to
    "off"/None, so a project that never runs `agent-flow pilot init`
    sees zero behavior change anywhere in agent-flow.
  - The actual "never call Claude" guarantee lives in cli.py, at the
    one function every fast-path-can't-continue case already funnels
    through (`_fast_fallback_to_baseline`) -- see that function's
    pilot guard -- plus `cmd_pilot_run`, which never invokes the
    Claude planner (`cmd_plan`) at all, unlike `cmd_run`. This module
    holds only the pure, side-effect-free pieces: config accessors and
    a read-only preflight report. It does not reimplement
    preflight.py/routing.py/resource_rebalance.py/provider_health.py
    -- it calls them.
  - Nothing here writes to git, touches global git config, touches
    `~/.codex/config.toml`, or performs any destructive repo operation.
    The only file this module's callers (cli.py's `pilot init`) ever
    write is the project-local `.agent-flow.json` -- the same file
    `resource set`/`resource schedule set` already write to, via the
    same config.py raw-read/raw-write helpers, never a second config
    system.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Optional

from . import config as config_mod, provider_health

VALID_REASONING_EFFORTS = ("low", "medium", "high")


def _pilot_section(config: dict) -> dict:
    return config.get("pilot", {}) or {}


def is_pilot_enabled(config: dict) -> bool:
    return bool(_pilot_section(config).get("enabled"))


def is_claude_disabled(config: dict) -> bool:
    """True only when pilot.claude_disabled is explicitly True. This is
    the single flag cli.py's Claude=0 guarantees key off of -- see
    `_fast_fallback_to_baseline` and `cmd_pilot_run`."""
    return bool(_pilot_section(config).get("claude_disabled"))


def codex_profile(config: dict) -> dict:
    """{"model": str|None, "reasoning_effort": str|None} -- the
    per-invocation Codex profile Pilot wants applied. Both None means
    "no override, let codex-cli use its own configured/default model",
    identical to every non-Pilot call site's existing behavior."""
    section = _pilot_section(config)
    return {
        "model": section.get("codex_model"),
        "reasoning_effort": section.get("codex_reasoning_effort"),
    }


def build_pilot_config_patch(
    *, claude_disabled: bool = True, codex_model: Optional[str] = None,
    codex_reasoning_effort: Optional[str] = None,
) -> dict:
    """The `.agent-flow.json` fragment `agent-flow pilot init` writes --
    just `pilot.*` plus `workflow.fast_path = "force"` (the existing,
    unmodified v0.11 mechanism that already skips the Claude planner
    for LOW risk and codex-routed MEDIUM risk; Pilot does not invent a
    second fast-path mechanism, it only turns the existing one on and
    adds the hard refusal for the cases it can't cover -- see
    cli._fast_fallback_to_baseline). Returned as a plain dict for the
    caller to merge into the raw config file the same way
    config.update_resource_state()/update_reset_schedule() already do
    (read raw JSON, merge, write raw JSON) -- this function never
    touches disk itself."""
    return {
        "workflow": {"fast_path": "force"},
        "pilot": {
            "enabled": True,
            "claude_disabled": claude_disabled,
            "codex_model": codex_model,
            "codex_reasoning_effort": codex_reasoning_effort,
        },
    }


@dataclass(frozen=True)
class PilotPreflightItem:
    ok: bool
    label: str
    detail: str
    fix_hint: Optional[str] = None  # Japanese, only set when ok is False

    def to_dict(self) -> dict:
        return {"ok": self.ok, "label": self.label, "detail": self.detail, "fix_hint": self.fix_hint}


@dataclass(frozen=True)
class PilotPreflightReport:
    items: list = field(default_factory=list)

    @property
    def all_ok(self) -> bool:
        return all(item.ok for item in self.items)

    def to_dict(self) -> dict:
        return {"all_ok": self.all_ok, "items": [i.to_dict() for i in self.items]}


def check_pilot_preflight(repo_root: str, config: dict) -> PilotPreflightReport:
    """Read-only. Never installs, never writes, never repairs anything --
    every failing item carries a `fix_hint` for a human to act on
    themselves (see the module docstring's "no auto-repair" stance,
    the same one provider_health.py already established for the
    original codex-cli-model-mismatch incident). Reuses
    provider_health.py for the Codex CLI check rather than re-probing
    it here."""
    items = []

    health = provider_health.health_map().get("codex")
    if health is None:
        items.append(PilotPreflightItem(
            ok=False, label="Codex CLI", detail="確認できませんでした",
            fix_hint="agent-flow doctor を実行して詳細を確認してください。",
        ))
    elif health.status == provider_health.UNAVAILABLE:
        items.append(PilotPreflightItem(
            ok=False, label="Codex CLI", detail=health.reason,
            fix_hint="codex-cliをインストールし、PATHへ通してください（agent-flowは自動インストールしません）。",
        ))
    elif health.status == provider_health.MISCONFIGURED:
        items.append(PilotPreflightItem(
            ok=False, label="Codex CLI", detail=health.reason,
            fix_hint="; ".join(health.advisories) or "codex-cliの設定を確認してください。",
        ))
    else:
        items.append(PilotPreflightItem(
            ok=True, label="Codex CLI", detail=f"{health.status}（version={health.cli_version or '不明'}）",
        ))

    writable = os.access(repo_root, os.W_OK)
    items.append(PilotPreflightItem(
        ok=writable, label="プロジェクト書き込み権限", detail=repo_root,
        fix_hint=None if writable else f"{repo_root} への書き込み権限を確認してください。",
    ))

    try:
        config_mod.load_config(repo_root)
        items.append(PilotPreflightItem(ok=True, label="設定ファイル", detail=".agent-flow.json（存在すれば読み込み成功、なければ既定値）"))
    except ValueError as exc:
        items.append(PilotPreflightItem(
            ok=False, label="設定ファイル", detail=str(exc),
            fix_hint=".agent-flow.json のJSON構文を修正してください。",
        ))

    pilot_section = _pilot_section(config)
    model = pilot_section.get("codex_model")
    effort = pilot_section.get("codex_reasoning_effort")
    if effort is not None and effort not in VALID_REASONING_EFFORTS:
        items.append(PilotPreflightItem(
            ok=False, label="Codex reasoning effort設定", detail=f"不正な値: {effort!r}",
            fix_hint=f"{', '.join(VALID_REASONING_EFFORTS)} のいずれかを指定してください。",
        ))
    else:
        items.append(PilotPreflightItem(
            ok=True, label="Codex model / effort指定",
            detail=f"model={model or '(未指定、codex-cli既定値を使用)'} effort={effort or '(未指定、codex-cli既定値を使用)'}",
        ))

    return PilotPreflightReport(items=items)
