"""Optional Local Preprocessor (v0.8.5).

First target use case (deliberately narrow, see docs/AGENT_FLOW.md):

    large build/test log -> deterministic preprocessing -> optional
    local LLM (or remote worker) -> evidence-attached structured JSON

The deterministic stage always runs and is always sufficient on its own
-- it never depends on a local LLM or remote worker existing. The
optional enhancement stage (runtime_adapter.RuntimeAdapter: local_llm or
remote) is tried only if configured and available; when it is not (the
expected state until a human sets one up), the result is deterministic-
only and says so explicitly (enhancement_tier_used=None), never silently
degraded without saying which stage actually ran.

Calls no Sonnet/Opus/Haiku/Codex adapter -- this module does not import
claude_adapter/codex_adapter. The optional enhancement stage is a
*local* or *LAN-remote* runtime (runtime_adapter.py), never a hosted
cloud AI call; keeping that call out of this module structurally is
deliberate, not incidental.

Design rules carried over from context_reducer.py/benchmark.py:
  - Never invent a number. Line/byte counts read from the log are
    measured; anything from an enhancement runtime is provenance-tagged
    by which tier actually produced it.
  - Every finding carries evidence a human (or a later AI) can check
    against the original log -- never a bare claim.
  - Output is bounded (max_findings, max_input_bytes, per-line/per-match
    truncation) so a huge log never produces unbounded output.
"""
from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, field
from typing import Optional

from . import context_reducer, runtime_adapter

UNKNOWN = "unknown"

# A small, fully-visible set of markers -- not a black box, not a
# learned classifier. Ordered roughly by how strongly each implies an
# actual failure (used only for the `kind` label, not for scoring).
FAILURE_MARKERS = (
    ("traceback", re.compile(r"Traceback \(most recent call last\)", re.IGNORECASE)),
    ("assertion_error", re.compile(r"AssertionError", re.IGNORECASE)),
    ("exception", re.compile(r"\bException\b")),
    ("fail_marker", re.compile(r"\bFAIL(?:ED)?\b")),
    ("error_marker", re.compile(r"\bERROR\b|Error:")),
)

# path:line references inside a flagged line -- best-effort, regex-based
# (not an AST/stack-frame parser). Only becomes Evidence if the path
# actually exists in the given repo (never fabricated). Two shapes are
# recognized: a bare "path.ext:123" (common in JS/TS/Go/Rust tool output)
# and Python's traceback 'File "path", line 123' -- checked in this order.
_FILE_LINE_RE = re.compile(r"([\w./\\-]+\.[A-Za-z]{1,5}):(\d+)")
_PYTHON_TRACEBACK_RE = re.compile(r'File "([^"]+)", line (\d+)')

# How many lines after a "Traceback (most recent call last):" header a
# later finding (its exception-message line) is still considered part
# of that same traceback for file:line resolution purposes. 3 covers
# the standard single-frame shape (header, File line, code line,
# message line); deeper multi-frame tracebacks are a known, accepted
# best-effort limitation (see deterministic_extract's docstring).
TRACEBACK_ASSOCIATION_LINES = 3

DEFAULT_LIMITS = {"max_findings": 50, "max_input_bytes": 5_000_000, "max_line_chars": 300}


def load_limits(config: dict) -> dict:
    raw = (config.get("local_preprocessor", {}) or {}).get("limits", {}) or {}
    return {
        "max_findings": int(raw.get("max_findings", DEFAULT_LIMITS["max_findings"])),
        "max_input_bytes": int(raw.get("max_input_bytes", DEFAULT_LIMITS["max_input_bytes"])),
        "max_line_chars": int(raw.get("max_line_chars", DEFAULT_LIMITS["max_line_chars"])),
    }


@dataclass
class LogFinding:
    kind: str
    line_no: int
    text: str
    evidence: list = field(default_factory=list)  # list[context_reducer.Evidence]

    def to_dict(self) -> dict:
        return {
            "kind": self.kind, "line_no": self.line_no, "text": self.text,
            "evidence": [e.to_dict() for e in self.evidence],
        }

    @staticmethod
    def from_dict(d: dict) -> "LogFinding":
        return LogFinding(
            kind=d["kind"], line_no=d["line_no"], text=d["text"],
            evidence=[context_reducer.Evidence.from_dict(e) for e in d.get("evidence", [])],
        )


@dataclass
class PreprocessorResult:
    findings: list                    # list[LogFinding], deterministic
    original_bytes: int                # measured
    scanned_lines: int                 # measured
    truncated: bool                    # input exceeded max_input_bytes
    findings_truncated: bool           # more matches existed than max_findings
    enhancement_tier_used: Optional[str]   # None | "local_llm" | "remote"
    enhancement: Optional["runtime_adapter.RuntimeResult"]
    limits: dict
    notes: list = field(default_factory=list)

    @property
    def source(self) -> str:
        return "deterministic" if not self.enhancement_tier_used else f"deterministic+{self.enhancement_tier_used}"

    def to_dict(self) -> dict:
        return {
            "findings": [f.to_dict() for f in self.findings],
            "original_bytes": self.original_bytes, "scanned_lines": self.scanned_lines,
            "truncated": self.truncated, "findings_truncated": self.findings_truncated,
            "enhancement_tier_used": self.enhancement_tier_used,
            "enhancement": self.enhancement.to_dict() if self.enhancement else None,
            "limits": dict(self.limits), "notes": list(self.notes),
            "source": self.source,
            "method": "deterministic extraction always runs; enhancement stage never calls a hosted cloud AI",
        }

    @staticmethod
    def from_dict(d: dict) -> "PreprocessorResult":
        return PreprocessorResult(
            findings=[LogFinding.from_dict(f) for f in d.get("findings", [])],
            original_bytes=d["original_bytes"], scanned_lines=d["scanned_lines"],
            truncated=d["truncated"], findings_truncated=d["findings_truncated"],
            enhancement_tier_used=d.get("enhancement_tier_used"),
            enhancement=runtime_adapter.RuntimeResult.from_dict(d["enhancement"]) if d.get("enhancement") else None,
            limits=dict(d.get("limits", {})), notes=list(d.get("notes", [])),
        )


def _hash_line(line: str) -> str:
    return hashlib.sha256(line.encode("utf-8", errors="replace")).hexdigest()[:16]


def deterministic_extract(
    text: str, *, source_label: str, repo_root: Optional[str] = None, limits: Optional[dict] = None,
) -> tuple:
    """Scans log text line-by-line for FAILURE_MARKERS, builds one
    LogFinding per matching line (first matching marker kind wins),
    capped at limits["max_findings"]. Each finding gets an Evidence
    pointing back at (source_label, this line number, a hash of the
    line) so a human/AI can verify it against the original log; if the
    line also contains a file:line reference that resolves to a real
    tracked file (when repo_root is given), a second Evidence entry
    points at that file too -- never fabricated if it doesn't resolve.

    File:line resolution is anchored to an actual "Traceback (most
    recent call last):" header, not to each finding's own line number.
    A Python traceback's 'File "x", line N' always appears shortly
    AFTER its header, so the header's own finding searches forward for
    it; a same-traceback exception-message line (e.g. the
    AssertionError/Error: line) that follows within
    TRACEBACK_ASSOCIATION_LINES searches that same header-anchored
    window too. Every other finding (a flat one-line marker with no
    traceback header nearby, e.g. "test 2: FAIL" or a one-line
    lint/tool error) only checks its own line -- dogfooding on a real
    mixed log found that a naive per-finding +-N-line window let an
    unrelated flat marker sitting a couple of lines away from a
    different traceback inherit *that* traceback's file reference,
    which is exactly the "never fabricate/misattribute evidence" rule
    this module is built around."""
    limits = limits or DEFAULT_LIMITS
    max_line_chars = limits["max_line_chars"]
    tracked = set(context_reducer.gitutil.tracked_files(repo_root)) if repo_root else None

    findings = []
    lines = text.splitlines()
    active_traceback_line = None  # 1-indexed line of the nearest still-relevant traceback header
    for i, line in enumerate(lines, start=1):
        if active_traceback_line is not None and i - active_traceback_line > TRACEBACK_ASSOCIATION_LINES:
            active_traceback_line = None

        matched_kind = None
        for kind, pattern in FAILURE_MARKERS:
            if pattern.search(line):
                matched_kind = kind
                break
        if matched_kind == "traceback":
            active_traceback_line = i
        if matched_kind is None:
            continue
        truncated_line = line.strip()[:max_line_chars]
        evidence = [context_reducer.Evidence(
            file=source_label, line_range=str(i), content_hash=_hash_line(line), match=truncated_line,
        )]
        if tracked is not None:
            if matched_kind == "traceback":
                anchor = i
            elif active_traceback_line is not None:
                anchor = active_traceback_line
            else:
                anchor = None
            search_lines = (
                lines[anchor - 1: min(len(lines), anchor + 3)] if anchor is not None else [line]
            )
            seen_refs = set()
            for wline in search_lines:
                m = _PYTHON_TRACEBACK_RE.search(wline) or _FILE_LINE_RE.search(wline)
                if not m:
                    continue
                candidate_path, ref_line = m.group(1), m.group(2)
                normalized = os.path.normpath(candidate_path)
                if normalized in tracked and (normalized, ref_line) not in seen_refs:
                    seen_refs.add((normalized, ref_line))
                    evidence.append(context_reducer.Evidence(file=normalized, line_range=ref_line, match=truncated_line))
        findings.append(LogFinding(kind=matched_kind, line_no=i, text=truncated_line, evidence=evidence))
        if len(findings) >= limits["max_findings"]:
            return findings, len(lines), True
    return findings, len(lines), False


def preprocess_log(
    text: str, *, source_label: str, config: dict, repo_root: Optional[str] = None,
    enhancement_chain: Optional[list] = None,
) -> PreprocessorResult:
    """The full pipeline. Deterministic extraction always runs first and
    is always what's returned if no enhancement runtime is available or
    configured -- that is a fully-supported outcome, not a degraded one.

    enhancement_chain lets a caller inject fakes/stubs for testing
    (selftest never lets this reach a real local LLM or remote worker
    unless the caller explicitly constructed one against a real,
    available command/host); when omitted, it is built from config via
    runtime_adapter.build_enhancement_chain (which itself never invents
    an available runtime -- an unconfigured project yields an empty
    chain, deterministic-only)."""
    limits = load_limits(config)
    notes = []

    original_bytes = len(text.encode("utf-8", errors="replace"))
    truncated = False
    if original_bytes > limits["max_input_bytes"]:
        # Truncate from the tail's perspective is wrong for logs (the
        # failure is usually near the end); truncate from the FRONT
        # instead, keeping the most recent max_input_bytes.
        text = text.encode("utf-8", errors="replace")[-limits["max_input_bytes"]:].decode("utf-8", errors="replace")
        truncated = True
        notes.append(f"入力が{limits['max_input_bytes']}バイトを超えたため、末尾側{limits['max_input_bytes']}バイトのみを走査しました。")

    findings, scanned_lines, findings_truncated = deterministic_extract(
        text, source_label=source_label, repo_root=repo_root, limits=limits,
    )
    if findings_truncated:
        notes.append(f"一致件数が上限（{limits['max_findings']}件）に達したため、それ以降の走査を打ち切りました。")

    chain = enhancement_chain if enhancement_chain is not None else runtime_adapter.build_enhancement_chain(config)
    adapter = runtime_adapter.first_available(chain)
    enhancement_tier_used = None
    enhancement_result = None
    if adapter is None:
        notes.append("local_llm/remote enhancementは未設定または利用不可のため、deterministic-onlyの結果です。")
    else:
        enhancement_result = adapter.run("\n".join(f.text for f in findings))
        if enhancement_result.ok:
            enhancement_tier_used = adapter.TIER
        else:
            notes.append(f"{adapter.TIER} enhancementを試みましたが失敗しました: {enhancement_result.notes}")

    return PreprocessorResult(
        findings=findings, original_bytes=original_bytes, scanned_lines=scanned_lines,
        truncated=truncated, findings_truncated=findings_truncated,
        enhancement_tier_used=enhancement_tier_used, enhancement=enhancement_result,
        limits=limits, notes=notes,
    )
