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


def invoke(
    *,
    prompt: str,
    repo_root: str,
    log_path: str,
    last_message_path: str,
    sandbox: str = "workspace-write",
    approval: str = "never",
    model: Optional[str] = None,
    timeout: Optional[float] = 3600,
) -> CodexInvocation:
    if not is_available():
        raise CodexUnavailableError("`codex` executable not found on PATH")

    args = [
        "codex", "exec",
        "-C", repo_root,
        "-s", sandbox,
        "-o", last_message_path,
    ]
    if model:
        args += ["-m", model]

    result = run_logged(args, cwd=repo_root, log_path=log_path, stdin_text=prompt, timeout=timeout)

    last_message = None
    if os.path.exists(last_message_path):
        with open(last_message_path, "r", encoding="utf-8") as f:
            last_message = f.read()

    return CodexInvocation(result=result, last_message=last_message)
