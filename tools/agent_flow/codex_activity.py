"""Best-effort analysis of what a Codex invocation actually did, parsed
from its own `--json` event stream (see agents/codex_adapter.py).

Two different kinds of number live in this module and must never be
confused:

  MEASURED  -- read directly off a field Codex itself reported (e.g. the
              exact byte length of a command's `aggregated_output`, or the
              `usage` object's own token counts). Never adjusted, never
              estimated.

  HEURISTIC -- derived by pattern-matching the free-form shell command
              text Codex chose to run (e.g. "was this a file read, and
              which file"). Codex can run *any* shell command in any
              shape; a regex over `sed -n '1,240p' foo.py` cannot cover
              every way to read a file. Every heuristic field here is
              documented as such and can legitimately under- or
              over-count -- it is a triage aid, not ground truth.

This module never calls Codex, never modifies a run, and is read-only
over an already-completed invocation's log text.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Optional

# Commands recognized as "reading a specific file's content" for the
# extra_read_count / repeated_file_read_count heuristic. Each pattern's
# first group is treated as the file path read. This is necessarily
# incomplete (e.g. `python -c "open('x').read()"` is invisible to this),
# so extra_read_count is a lower bound, not an exact count.
_READ_PATTERNS = (
    re.compile(r"sed\s+-n\s+'?[\d,]+p'?\s+([^\s;&|]+)"),
    re.compile(r"\bcat\s+([^\s;&|>]+)"),
    re.compile(r"\bhead\s+(?:-n\s*\d+\s+)?([^\s;&|]+)"),
    re.compile(r"\btail\s+(?:-n\s*\d+\s+)?([^\s;&|]+)"),
)
# Commands recognized as "searching/listing" (as opposed to reading one
# known file) for the extra_search_count heuristic.
_SEARCH_PATTERNS = (
    re.compile(r"\brg\b"),
    re.compile(r"\bgrep\b"),
    re.compile(r"\bfind\b"),
    re.compile(r"\bls\b"),
)


@dataclass
class CodexActivity:
    # MEASURED, directly from item.completed/turn.completed events.
    command_execution_count: int = 0
    file_change_count: int = 0
    total_command_output_bytes: int = 0
    turn_count: int = 0
    # HEURISTIC, parsed from shell command text (see module docstring).
    extra_search_count: int = 0
    extra_read_count: int = 0
    repeated_file_read_count: int = 0
    repeated_read_bytes: int = 0
    read_files: list = field(default_factory=list)  # heuristic file list, may contain nonexistent paths Codex tried
    commands: list = field(default_factory=list)  # raw command strings, for manual inspection
    # From the (single, cumulative-for-the-call) turn.completed usage event,
    # if present -- these are MEASURED, verbatim from Codex.
    usage: Optional[dict] = None
    parse_ok: bool = False
    notes: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "command_execution_count": self.command_execution_count,
            "file_change_count": self.file_change_count,
            "total_command_output_bytes": self.total_command_output_bytes,
            "turn_count": self.turn_count,
            "extra_search_count": self.extra_search_count,
            "extra_read_count": self.extra_read_count,
            "repeated_file_read_count": self.repeated_file_read_count,
            "repeated_read_bytes": self.repeated_read_bytes,
            "read_files": list(self.read_files),
            "usage": self.usage,
            "parse_ok": self.parse_ok,
            "notes": list(self.notes),
        }


def _extract_stdout_section(raw_log_text: str) -> Optional[str]:
    marker_start = "\n--- stdout ---\n"
    marker_end = "\n--- stderr ---"
    start = raw_log_text.find(marker_start)
    if start == -1:
        return None
    start += len(marker_start)
    end = raw_log_text.find(marker_end, start)
    if end == -1:
        return raw_log_text[start:]
    return raw_log_text[start:end]


def _read_targets(command: str) -> list:
    hits = []
    for pattern in _READ_PATTERNS:
        for m in pattern.finditer(command):
            hits.append(m.group(1).strip("'\""))
    return hits


def analyze_codex_log(raw_log_text: str) -> CodexActivity:
    """Parse a `run_logged()`-formatted codex_output.log (i.e. the file
    agents/codex_adapter.invoke() already writes) into a CodexActivity.
    Returns parse_ok=False (all counts stay 0, not guessed) if the log has
    no stdout section or no line in it is valid JSON -- e.g. a log from a
    codex-cli version predating `--json`, or an invocation that failed
    before emitting anything."""
    activity = CodexActivity()
    stdout = _extract_stdout_section(raw_log_text)
    if stdout is None:
        activity.notes.append("stdoutセクションが見つかりません（--jsonなしの古いログの可能性）")
        return activity

    read_counter: dict[str, int] = {}
    read_bytes: dict[str, int] = {}
    any_event = False

    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        any_event = True
        etype = event.get("type")
        if etype == "turn.started":
            activity.turn_count += 1
        elif etype == "turn.completed":
            usage = event.get("usage")
            if usage:
                activity.usage = usage
        elif etype == "item.completed":
            item = event.get("item", {}) or {}
            item_type = item.get("item_type") or item.get("type")
            if item_type == "command_execution":
                command = item.get("command") or ""
                activity.command_execution_count += 1
                activity.commands.append(command)
                output = item.get("aggregated_output") or ""
                out_len = len(output.encode("utf-8", errors="replace"))
                activity.total_command_output_bytes += out_len
                if any(p.search(command) for p in _SEARCH_PATTERNS):
                    activity.extra_search_count += 1
                for target in _read_targets(command):
                    activity.extra_read_count += 1
                    read_counter[target] = read_counter.get(target, 0) + 1
                    # Best-effort per-file byte attribution: the whole
                    # command's output is split evenly across every read
                    # target in that one command (a single command can
                    # read several files at once, e.g. several `sed -n`
                    # calls chained with `;`) -- an approximation, not a
                    # per-file measurement, since aggregated_output does
                    # not separate them.
                    read_bytes[target] = read_bytes.get(target, 0) + (
                        out_len // max(1, len(_read_targets(command)))
                    )
            elif item_type == "file_change":
                activity.file_change_count += 1

    activity.parse_ok = any_event
    activity.read_files = sorted(read_counter.keys())
    activity.repeated_file_read_count = sum(1 for n in read_counter.values() if n > 1)
    activity.repeated_read_bytes = sum(
        read_bytes[f] * (read_counter[f] - 1) for f in read_counter if read_counter[f] > 1
    )
    if not any_event:
        activity.notes.append("stdoutにJSONLイベントが見つかりませんでした")
    return activity
