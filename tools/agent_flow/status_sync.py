"""Keep docs/agent_reports/{STATUS.md,codex/latest.md,claude/latest.md} in
sync with the outcome of a run, without letting latest.md grow without
bound -- full detail always lives in docs/agent_runs/<run_id>/, these files
only hold a short pointer plus the template's own sections.
"""
from __future__ import annotations

import os
import re
import time

AGENT_REPORTS = os.path.join("docs", "agent_reports")


def _read(path: str) -> str:
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def _write(path: str, content: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)


def update_status_minimal(repo_root: str, *, branch: str, head: str) -> None:
    """Targeted in-place replacement of just the branch/HEAD lines.

    Never regenerates STATUS.md wholesale -- the policy sections it carries
    (handoff rules, GAME_RULES.md handling, etc.) are hand-authored and must
    survive automated updates untouched.
    """
    path = os.path.join(repo_root, AGENT_REPORTS, "STATUS.md")
    if not os.path.exists(path):
        return
    text = _read(path)
    text = re.sub(r"(?m)^- Current branch: `.*`$", f"- Current branch: `{branch}`", text)
    text = re.sub(r"(?m)^- Current HEAD: `.*`$", f"- Current HEAD: `{head}`", text)
    _write(path, text)


def update_codex_latest(repo_root: str, *, run_id: str, body: str) -> None:
    path = os.path.join(repo_root, AGENT_REPORTS, "codex", "latest.md")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    header = (
        f"> agent-flow run: `docs/agent_runs/{run_id}/`"
        f"（詳細は同ディレクトリのpost_codex.mdを参照）\n\n"
    )
    _write(path, header + body)


def update_claude_latest(repo_root: str, *, run_id: str, body: str) -> None:
    path = os.path.join(repo_root, AGENT_REPORTS, "claude", "latest.md")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    header = (
        f"> agent-flow run: `docs/agent_runs/{run_id}/`"
        f"（詳細は同ディレクトリのclaude_qa.mdを参照）\n\n"
    )
    _write(path, header + body)
