"""Adapter around the real `claude` CLI, verified against `claude --help`.

Roles map to different permission scopes so each stage only gets the
access it actually needs:

- planner : read-only research + write exactly one new report file.
            No Edit, no Bash -- cannot touch existing game code.
- implement / qa / escalation : may Edit/Write and run `npm test`, but
            every destructive git subcommand is explicitly disallowed at
            the CLI level (--disallowedTools), not just asked-nicely in
            the prompt text. `escalation` (v0.6, Managed Escalation) is
            the Opus role: it gets the same normal project-edit scope as
            implement/qa, not more -- the same DESTRUCTIVE_DISALLOW list
            applies regardless of which model is invoked with this role.

This module never invokes a git subcommand itself; it only shells out to
the `claude` binary. All flags used below were confirmed to exist via
`claude --help` before being written (see docs/AGENT_FLOW.md).
"""
from __future__ import annotations

import json
import os
import shutil
import sys
from dataclasses import dataclass
from typing import Optional

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from agent_flow.logging_util import CommandResult, run_logged  # noqa: E402

NAME = "claude"

# Destructive / high-blast-radius operations. These are disallowed in every
# profile, including "auto" -- --auto widens what agent-flow will run
# without asking, it never widens into things explicitly banned by the
# user's safety requirements.
DESTRUCTIVE_DISALLOW = [
    "Bash(git reset*)",
    "Bash(git checkout -- *)",
    "Bash(git restore*)",
    "Bash(git clean*)",
    "Bash(git push*)",
    "Bash(git commit*)",
    "Bash(git branch -d*)",
    "Bash(git branch -D*)",
    "Bash(git remote*)",
    "Bash(sudo*)",
    "Bash(rm -rf*)",
    "Bash(shutdown*)",
    "Bash(reboot*)",
]

READ_ONLY_TOOLS = ["Read", "Grep", "Glob"]
BASE_MUTATING_TOOLS = ["Read", "Grep", "Glob", "Edit", "Write"]
BASE_GIT_READ_BASH = ["Bash(git status*)", "Bash(git diff*)"]
AUTO_EXTRA_GIT_READ_BASH = ["Bash(git log*)", "Bash(git show*)", "Bash(git rev-parse*)", "Bash(git branch*)"]


def _test_bash_pattern(config: Optional[dict]) -> str:
    cmd = (config or {}).get("commands", {}).get("test", "npm test")
    return f"Bash({cmd}*)"


def _optional_command_bash_patterns(config: Optional[dict], profile: str) -> list[str]:
    if profile != "auto" or not config:
        return []
    patterns = []
    for key in ("build", "lint"):
        cmd = config.get("commands", {}).get(key)
        if cmd:
            patterns.append(f"Bash({cmd}*)")
    return patterns


def resolve_tools(role: str, profile: str, config: Optional[dict] = None) -> dict:
    """Tool scope for a given (role, permission profile) pair.

    `role` decides the *shape* (planner is always read-only and can only
    Write inside its own run directory by prompt convention -- see
    docs/AGENT_FLOW.md's documented residual risk on Write not being
    perfectly path-scoped). `profile` only ever widens or narrows the
    *mutating* roles (implement/qa); planner's scope never changes with
    profile, since giving a triage step Edit/Bash access was never the ask.
    """
    if role not in ("planner", "implement", "qa", "escalation"):
        raise ValueError(f"unknown role: {role}")
    if profile not in ("safe", "manual", "auto"):
        raise ValueError(f"unknown profile: {profile}")

    if role == "planner" or profile == "safe":
        return {
            "allowed": READ_ONLY_TOOLS + (["Write"] if role == "planner" else []),
            "disallowed": [],
            "permission_mode": "acceptEdits",
        }

    allowed = list(BASE_MUTATING_TOOLS) + [_test_bash_pattern(config)] + list(BASE_GIT_READ_BASH)
    if profile == "auto":
        allowed += AUTO_EXTRA_GIT_READ_BASH
        allowed += _optional_command_bash_patterns(config, profile)
    return {
        "allowed": allowed,
        "disallowed": list(DESTRUCTIVE_DISALLOW),
        "permission_mode": "acceptEdits",
    }


class ClaudeUnavailableError(RuntimeError):
    pass


def is_available() -> bool:
    return shutil.which("claude") is not None


@dataclass
class ClaudeInvocation:
    result: CommandResult
    parsed_json: Optional[dict]


def invoke(
    *,
    role: str,
    prompt: str,
    repo_root: str,
    log_path: str,
    profile: str = "manual",
    config: Optional[dict] = None,
    model: Optional[str] = None,
    timeout: Optional[float] = 1800,
) -> ClaudeInvocation:
    if not is_available():
        raise ClaudeUnavailableError("`claude` executable not found on PATH")

    scope = resolve_tools(role, profile, config)
    args = [
        "claude",
        "-p", prompt,
        "--output-format", "json",
        "--permission-mode", scope["permission_mode"],
    ]
    if scope["allowed"]:
        args += ["--allowedTools", *scope["allowed"]]
    if scope["disallowed"]:
        args += ["--disallowedTools", *scope["disallowed"]]
    if model:
        args += ["--model", model]

    result = run_logged(args, cwd=repo_root, log_path=log_path, timeout=timeout)

    parsed = None
    if result.exit_code == 0 and result.stdout.strip():
        try:
            parsed = json.loads(result.stdout)
        except json.JSONDecodeError:
            parsed = None

    return ClaudeInvocation(result=result, parsed_json=parsed)
