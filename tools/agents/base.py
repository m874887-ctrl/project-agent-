"""The boundary every agent adapter (claude_adapter, codex_adapter, and any
future one -- Gemini CLI, a local LLM runner, etc.) is expected to fit.

This is documentation-as-code, not an enforced plugin system: cli.py still
calls claude_adapter.invoke(...) and codex_adapter.invoke(...) directly
with their own role-specific kwargs, because those two adapters need
different permission/sandbox flags that don't generalize cleanly yet (see
docs/AGENT_FLOW.md). What *is* shared, and what a new adapter must produce,
is the AdapterResult shape below -- so that cli.py's logging, metadata
metrics, and error handling only need to understand one result type
regardless of which underlying CLI produced it.

Do not implement a new adapter's CLI flags by guessing. Verify the real
`--help` output first, the same way claude_adapter/codex_adapter were
built (see docs/AGENT_FLOW.md's "CLI仕様の確認" note).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional, Protocol


@dataclass
class AdapterResult:
    agent_name: str
    role: str
    exit_code: Optional[int]
    stdout: str
    stderr: str
    # Whatever the underlying CLI actually reports (e.g. total_cost_usd,
    # token counts). Never populate a field here with a guess -- if the
    # CLI didn't report it, omit the key or use the string "unknown".
    metrics: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.exit_code == 0


class AgentAdapter(Protocol):
    """The minimal shape a conforming adapter module exposes.

    A conforming module needs at least:
        NAME: str
        def is_available() -> bool
        def invoke(*, role: str, prompt: str, cwd: str, log_path: str,
                    model: str | None = None, timeout: float | None = None,
                    **role_specific_kwargs) -> <something with .result: AdapterResult-like>

    claude_adapter.py and codex_adapter.py both satisfy this shape today
    (their `invoke()` return types carry a `.result` with
    exit_code/stdout/stderr; see ClaudeInvocation/CodexInvocation). A new
    adapter should return something with the same `.result.exit_code`,
    `.result.stdout`, `.result.stderr` fields so cli.py's error handling
    (checking `invocation.result.ok`, logging `invocation.result.exit_code`)
    keeps working without a special case per agent.
    """

    NAME: str

    def is_available(self) -> bool: ...

    def invoke(self, *, role: str, prompt: str, cwd: str, log_path: str): ...
