"""Adapter around the real `codex` CLI, verified against `codex exec --help`.

Non-interactive execution uses `codex exec`. Verified flags (re-checked
against codex-cli 0.147.0 -- see the `approval` note below for a flag that
was verified in an earlier codex-cli version and has since been removed):

- `-C, --cd <DIR>`         explicit working root (we always pass repo_root)
- `-s, --sandbox <MODE>`   read-only | workspace-write | danger-full-access
- `-o, --output-last-message <FILE>` writes the agent's final message

We default to `-s workspace-write`: Codex may edit files inside the repo
(needed to implement anything) but cannot escalate to full-disk access.
This is a sandbox-level restriction, not a git-subcommand allowlist --
`codex exec` has no per-tool allow/deny flag like the Claude CLI does, so
destructive git commands are only blocked by the explicit instructions
inside the prompt plus the before/after `git status` comparison the
orchestrator performs around this call (see
agent_flow.gitutil.detect_reverted_paths). This limitation is documented
in docs/AGENT_FLOW.md rather than silently assumed away.

`-a, --ask-for-approval` no longer exists on `codex exec` in codex-cli
0.147.0 (confirmed via `codex exec --help`; passing it fails immediately
with "error: unexpected argument '-a' found", exit code 2, before any
model call is made -- every CODEX-executor `agent-flow implement` call was
silently broken until this was found and fixed). `codex exec` never
prompts for approval headlessly regardless (confirmed empirically: a real
call with no `-a`/`--approve-for-me`/`--dangerously-bypass-approvals-and-
sandbox` flag at all completes cleanly under `-s read-only`), so the
`approval` parameter below is kept for call-site/API compatibility but is
no longer translated into a CLI flag -- there is nothing left to pass it
to.

The prompt is always sent via stdin, matching the documented behavior
("If not provided as an argument ... instructions are read from stdin").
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


NAME = "codex"


class CodexUnavailableError(RuntimeError):
    pass


def is_available() -> bool:
    return shutil.which("codex") is not None


@dataclass
class CodexInvocation:
    result: CommandResult
    last_message: Optional[str]
    # Real measured usage for this call, or None if `--json` produced no
    # parseable turn.completed event (older codex-cli, a failed call before
    # any turn finished, etc.) -- never fabricated, see parse_usage_jsonl().
    parsed_usage: Optional[dict]


# `codex exec --json` prints one JSON object per line to stdout ("Print
# events to stdout as JSONL", confirmed via `codex exec --help` on
# codex-cli 0.147.0). A `turn.completed` event carries the turn's real
# measured usage, e.g.:
#   {"type":"turn.completed","usage":{"input_tokens":16288,
#    "cached_input_tokens":7680,"cache_write_input_tokens":0,
#    "output_tokens":5,"reasoning_output_tokens":0}}
# Field names are normalized to the same vocabulary claude_adapter/metrics
# already use (input_tokens/output_tokens/cache_read_input_tokens/
# cache_creation_input_tokens) so both providers can be summed and
# tabulated together. reasoning_output_tokens is folded into output_tokens
# since it is generated (and billed) output, not a separate token pool.
# No cost figure exists in this event -- codex-cli does not compute a USD
# cost the way `claude --output-format json` does, so cost stays
# unknown for every codex call (see docs/AGENT_FLOW.md).
def parse_usage_jsonl(stdout_text: str) -> Optional[dict]:
    totals: dict[str, int] = {}
    seen = False
    for line in stdout_text.splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") != "turn.completed":
            continue
        usage = event.get("usage") or {}
        if not usage:
            continue
        seen = True
        totals["input_tokens"] = totals.get("input_tokens", 0) + int(usage.get("input_tokens") or 0)
        totals["output_tokens"] = totals.get("output_tokens", 0) + int(usage.get("output_tokens") or 0) + int(usage.get("reasoning_output_tokens") or 0)
        totals["cache_read_input_tokens"] = totals.get("cache_read_input_tokens", 0) + int(usage.get("cached_input_tokens") or 0)
        totals["cache_creation_input_tokens"] = totals.get("cache_creation_input_tokens", 0) + int(usage.get("cache_write_input_tokens") or 0)
    return totals if seen else None


def invoke(
    *,
    prompt: str,
    repo_root: str,
    log_path: str,
    last_message_path: str,
    sandbox: str = "workspace-write",
    approval: str = "never",
    model: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
    timeout: Optional[float] = 3600,
) -> CodexInvocation:
    if not is_available():
        raise CodexUnavailableError("`codex` executable not found on PATH")

    args = [
        "codex", "exec",
        "--json",
        "-C", repo_root,
        "-s", sandbox,
        "-o", last_message_path,
    ]
    if model:
        args += ["-m", model]
    if reasoning_effort:
        # No dedicated --reasoning-effort flag exists on `codex exec`
        # (confirmed via `codex exec --help` on codex-cli 0.147.0); the
        # documented way to set it per-invocation is the generic -c
        # override onto the same dotted config key the CLI reads from
        # config.toml (`model_reasoning_effort`). This is deliberately
        # per-invocation only -- it never writes to config.toml itself,
        # so it cannot silently change the host's own default profile.
        args += ["-c", f'model_reasoning_effort="{reasoning_effort}"']

    result = run_logged(args, cwd=repo_root, log_path=log_path, stdin_text=prompt, timeout=timeout)

    last_message = None
    if os.path.exists(last_message_path):
        with open(last_message_path, "r", encoding="utf-8") as f:
            last_message = f.read()

    parsed_usage = parse_usage_jsonl(result.stdout) if result.stdout else None

    return CodexInvocation(result=result, last_message=last_message, parsed_usage=parsed_usage)
