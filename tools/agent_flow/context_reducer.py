"""Minimal Deterministic Context Reducer (v0.8).

Top-level goal: before handing a task to an expensive cloud AI, shrink the
search space using cheap, non-LLM, deterministic processing -- git state,
filename/path token matching, content search (ripgrep if available, a
pure-Python fallback otherwise), a simple import/reference scan, and
recent git history -- instead of letting the AI explore the whole
repository unaided.

Explicitly NOT implemented here (later phases): a local LLM, a remote
worker, embeddings, a vector DB, MCP, AST-level parsing, a language
server, semantic search, a GUI, or adaptive routing. No AI of any kind
(Sonnet/Opus/Haiku/Codex) is called by this module, ever -- it does not
even import the claude/codex adapters.

Read-only: this module never writes to any file under version control
and never runs a git command that isn't a pure read (status/diff/
ls-files/log). It only writes its own output into the run directory
(context_candidates.json / context_packet.md), via cli.py's runstore
calls -- this module itself does not touch the filesystem outside of
reading source files to search their content.

Design rules carried over from metrics.py/benchmark.py, unchanged:
  - Never invent a number. A byte count read from disk is "measured"; a
    token count is always "estimated" (no tokenizer exists here) and
    never presented as if it were measured.
  - Ranking is a small, fully-visible set of additive integer weights
    (see RANKING_WEIGHTS) plus a human-readable reason string per point
    scored -- never a black box, and never a similarity score from a
    model.
  - When the signal is weak or ambiguous, say so (confidence="LOW",
    selection_incomplete=True) rather than presenting a guess as if it
    were a confident answer. Zero candidates is reported as zero, not
    papered over.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from typing import Optional

from . import benchmark, gitutil, packet, runstore

# ---------------------------------------------------------------------------
# What this module will and will not read as "content" -- a generated/
# vendor/binary file is neither meaningful evidence nor safe to dump into
# a context packet. This denylist is intentionally short and visible
# (not a black box); a project can't currently override it, but nothing
# here is faked -- it's just conservative about default noise.
# ---------------------------------------------------------------------------
GENERATED_OR_VENDOR_DIR_MARKERS = (
    "node_modules/", "/node_modules/", ".git/", "dist/", "build/",
    "__pycache__/", ".pytest_cache/", "vendor/", ".venv/", "venv/",
    "target/", ".next/", "coverage/",
    # Not "generated" in the build-output sense, but for the same reason
    # as everything else here: agent-flow's own run bookkeeping (Request
    # Packets, plans, reports, prior context_candidates.json files) is
    # never itself project source, and must never recommend itself as a
    # context candidate for a task.
    f"docs/{runstore.RUNS_DIRNAME}/",
)
GENERATED_OR_VENDOR_FILENAMES = (
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock",
    "Cargo.lock", "composer.lock",
)
BINARY_LIKE_EXTENSIONS = (
    ".png", ".jpg", ".jpeg", ".gif", ".ico", ".webp", ".pdf", ".zip",
    ".tar", ".gz", ".woff", ".woff2", ".ttf", ".eot", ".mp3", ".mp4",
    ".wasm", ".so", ".dll", ".exe", ".pyc", ".class", ".jar",
)


def is_generated_or_vendor_path(path: str) -> bool:
    lowered = path.lower()
    if any(marker in (path + "/") or marker in path for marker in GENERATED_OR_VENDOR_DIR_MARKERS):
        return True
    basename = os.path.basename(path)
    return basename in GENERATED_OR_VENDOR_FILENAMES


def is_binary_like_extension(path: str) -> bool:
    return path.lower().endswith(BINARY_LIKE_EXTENSIONS)


def looks_binary_content(sample: bytes) -> bool:
    """Cheap, well-known heuristic: a NUL byte anywhere in a sample means
    "not text" for essentially every real source file. No content
    inspection beyond this; never assumed for a project without checking."""
    return b"\x00" in sample


def read_text_sample(path: str, *, max_bytes: int) -> Optional[str]:
    """Reads up to max_bytes of a file as UTF-8 text, or None if it looks
    binary / can't be decoded / can't be read at all (e.g. a symlink to
    nowhere). Never raises -- an unreadable file is simply not searchable
    content, not a fatal error for the whole reduction."""
    try:
        with open(path, "rb") as f:
            sample = f.read(max_bytes)
    except OSError:
        return None
    if looks_binary_content(sample):
        return None
    try:
        return sample.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return None


# ---------------------------------------------------------------------------
# Keyword extraction (deterministic, no LLM). Only ASCII-ish identifier-
# shaped tokens are extracted -- this is an honest limitation, not hidden:
# free-form Japanese prose in a goal rarely appears verbatim in file/
# symbol names anyway, whereas an explicit identifier (a function name, a
# module path fragment) usually does and tokenizes cleanly as-is.
# ---------------------------------------------------------------------------
_TOKEN_RE = re.compile(r"[A-Za-z0-9_]{3,}")
_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "into", "should",
    "must", "not", "when", "then", "add", "use", "get", "set",
})


def extract_keywords(req: "packet.RequestPacket") -> list[str]:
    """Deterministic keyword extraction from a Request Packet's goal +
    title + requirements text. No semantic judgement -- pure tokenization
    plus a short, fixed stopword list. Order-preserving, de-duplicated."""
    text_parts = [req.title or "", req.goal or "", "\n".join(req.requirements or [])]
    seen: dict[str, None] = {}
    for text in text_parts:
        for match in _TOKEN_RE.finditer(text):
            token = match.group(0)
            lowered = token.lower()
            if lowered in _STOPWORDS:
                continue
            seen.setdefault(token, None)
    return list(seen.keys())


# ---------------------------------------------------------------------------
# Content search: ripgrep if available (rg -n -F -i), a pure-Python
# fallback scan otherwise. The method actually used is always recorded in
# the reason string -- never silently substituted without saying so.
# ---------------------------------------------------------------------------

def rg_available() -> bool:
    return shutil.which("rg") is not None


def search_keyword_rg(repo_root: str, keyword: str, *, max_matches_per_file: int) -> dict:
    """{path: [(line_no, line_text), ...]} via ripgrep, fixed-string,
    case-insensitive, tracked files only (rg respects .gitignore by
    default, which already excludes most generated/vendor noise)."""
    proc = subprocess.run(
        ["rg", "-n", "-F", "-i", "--no-heading", "--", keyword, "."],
        cwd=repo_root, capture_output=True, text=True,
    )
    # rg exit code 1 means "no matches" -- not an error.
    if proc.returncode not in (0, 1):
        return {}
    results: dict[str, list] = {}
    for line in proc.stdout.splitlines():
        parts = line.split(":", 2)
        if len(parts) < 3:
            continue
        path, line_no, text = parts[0], parts[1], parts[2]
        path = path[2:] if path.startswith("./") else path
        bucket = results.setdefault(path, [])
        if len(bucket) < max_matches_per_file:
            bucket.append((int(line_no), text.strip()[:200]))
    return results


def search_keyword_python(
    repo_root: str, keyword: str, candidate_paths: list, *,
    max_matches_per_file: int, max_bytes_per_file: int = 200_000,
) -> dict:
    """Pure-Python fallback content search over a given path list (never
    the whole tracked-file set -- callers restrict this to a manageable
    candidate pool first, see reduce_context). Case-insensitive substring
    match per line. Used only when ripgrep is not installed."""
    needle = keyword.lower()
    results: dict[str, list] = {}
    for rel_path in candidate_paths:
        full = os.path.join(repo_root, rel_path)
        text = read_text_sample(full, max_bytes=max_bytes_per_file)
        if text is None:
            continue
        bucket = []
        for i, line in enumerate(text.splitlines(), start=1):
            if needle in line.lower():
                bucket.append((i, line.strip()[:200]))
                if len(bucket) >= max_matches_per_file:
                    break
        if bucket:
            results[rel_path] = bucket
    return results


# ---------------------------------------------------------------------------
# Simple import/reference scan (regex-based, not an AST). Only resolves a
# reference if the resulting path actually exists among tracked files --
# never guesses a path into existence.
# ---------------------------------------------------------------------------
_REFERENCE_PATTERNS = (
    re.compile(r"""(?:from|import)\s+['"]([./][\w./-]+)['"]"""),   # JS/TS
    re.compile(r"""require\(\s*['"]([./][\w./-]+)['"]\s*\)"""),    # CommonJS
    re.compile(r"""^\s*from\s+([\w.]+)\s+import\b""", re.MULTILINE),  # Python
    re.compile(r"""^\s*import\s+([\w.]+)\b""", re.MULTILINE),          # Python
)


def resolve_reference(raw_ref: str, from_path: str, tracked: set) -> Optional[str]:
    """Best-effort, deterministic resolution of one raw import/reference
    string to a tracked repo-relative path. Returns None (not a guess)
    when nothing matching exists in the tracked-file set."""
    if raw_ref.startswith("."):
        base_dir = os.path.dirname(from_path)
        candidate = os.path.normpath(os.path.join(base_dir, raw_ref))
        for suffix in ("", ".js", ".ts", ".mjs", ".py", "/index.js", "/index.ts"):
            probe = candidate + suffix
            if probe in tracked:
                return probe
        return None
    # Python dotted module path, e.g. "agent_flow.cli" -> "agent_flow/cli.py".
    dotted = raw_ref.replace(".", "/")
    for suffix in (".py", "/__init__.py"):
        for probe in (dotted + suffix, os.path.join(os.path.dirname(from_path), dotted) + suffix):
            probe = os.path.normpath(probe)
            if probe in tracked:
                return probe
    return None


def references_from_file(repo_root: str, rel_path: str, tracked: set, *, max_bytes: int = 200_000) -> list:
    text = read_text_sample(os.path.join(repo_root, rel_path), max_bytes=max_bytes)
    if text is None:
        return []
    found = []
    for pattern in _REFERENCE_PATTERNS:
        for m in pattern.finditer(text):
            resolved = resolve_reference(m.group(1), rel_path, tracked)
            if resolved and resolved != rel_path:
                found.append(resolved)
    return found


# ---------------------------------------------------------------------------
# Candidate / evidence shape.
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Evidence:
    """Where one scoring signal actually came from -- concrete enough
    that a human or a later AI can go back to the source and check it,
    even if this reducer's ranking is wrong. Mirrors v0.7's
    benchmark.EvidenceRef shape (file/line_range/content_hash) with an
    added `match` field for what was actually found there. Kept as a
    separate type -- not by extending benchmark.EvidenceRef -- so v0.7's
    already-shipped schema is never modified by this module."""
    file: str
    line_range: Optional[str] = None
    content_hash: Optional[str] = None
    match: Optional[str] = None

    def to_benchmark_evidence_ref(self) -> "benchmark.EvidenceRef":
        return benchmark.EvidenceRef(file=self.file, line_range=self.line_range, content_hash=self.content_hash)

    def to_dict(self) -> dict:
        return {"file": self.file, "line_range": self.line_range, "content_hash": self.content_hash, "match": self.match}

    @staticmethod
    def from_dict(d: dict) -> "Evidence":
        return Evidence(file=d["file"], line_range=d.get("line_range"), content_hash=d.get("content_hash"), match=d.get("match"))


@dataclass
class Candidate:
    """A path this reducer thinks is relevant, with a fully-visible
    reason for every point of its score -- never a bare similarity
    number."""
    path: str
    score: int = 0
    reasons: list = field(default_factory=list)     # list[str]
    evidence: list = field(default_factory=list)     # list[Evidence]

    def add(self, points: int, reason: str, evidence: Optional[Evidence] = None) -> None:
        self.score += points
        self.reasons.append(reason)
        if evidence is not None:
            self.evidence.append(evidence)

    def to_dict(self) -> dict:
        return {
            "path": self.path, "score": self.score, "reasons": list(self.reasons),
            "evidence": [e.to_dict() for e in self.evidence],
        }

    @staticmethod
    def from_dict(d: dict) -> "Candidate":
        return Candidate(
            path=d["path"], score=d.get("score", 0), reasons=list(d.get("reasons", [])),
            evidence=[Evidence.from_dict(e) for e in d.get("evidence", [])],
        )


# Ranking weights: a small, fully-visible, additive point scheme -- not a
# learned/black-box score. Chosen so that a file with multiple independent
# signals (e.g. changed AND keyword-matched) clearly outranks one with
# only a single weak signal, without claiming any statistical meaning.
RANKING_WEIGHTS = {
    "changed_file": 10,        # currently dirty per `git status`
    "filename_match": 5,       # per distinct keyword found in the path
    "content_match": 3,        # per file with >=1 content match for a keyword
    "referenced_by_changed": 6,  # imported/required by a currently-changed file
    "recent_history": 2,       # appears in recently-touched files (git log)
}


@dataclass
class ContextAccountingFigures:
    """Real, measured byte counts backing the estimated-token
    ContextAccounting values (see reduce_context) -- kept alongside them
    so the measured ground truth is never lost behind the estimate.

    repository_total_bytes: every tracked file, including binary/
    generated/vendor content that was never going to be sent to a cloud
    AI as text in the first place. Reference only -- NEVER used to
    compute a reduction/avoided figure (see raw_candidate_bytes below for
    why: doing so would let excluding a large binary asset masquerade as
    "AI context saved").

    raw_candidate_bytes: eligible text corpus only -- tracked files with
    is_generated_or_vendor_path()/is_binary_like_extension() already
    excluded. This is the actual "what could plausibly have been sent"
    baseline that avoided_bytes is measured against.

    filtered_bytes: bytes of the *eligible* candidates this reducer
    actually selected (kept, post-limits). A candidate that entered the
    ranked list only via a signal like changed_file (e.g. a modified
    binary asset) is excluded from this sum even if it appears in
    ReductionResult.candidates -- the candidate list is a "what's
    relevant" answer, this figure is specifically a text-context budget.

    avoided_bytes: raw_candidate_bytes - filtered_bytes. Never includes
    bytes that were excluded for being binary/generated/vendor -- only
    eligible text that this reducer chose not to select.
    """
    repository_total_bytes: int
    raw_candidate_bytes: int
    filtered_bytes: int
    avoided_bytes: int


def _estimate_tokens_from_bytes(n: int) -> int:
    """A common rough heuristic (~4 bytes/token for source-code-like
    text). Always "estimated" -- no tokenizer exists in this module, and
    this number is never presented as measured."""
    return max(0, round(n / 4))


@dataclass
class ReductionResult:
    run_id: str
    keywords: list
    candidates: list                 # list[Candidate], already ranked+truncated
    excluded_by_limit: list          # list[str] paths that ranked but were cut
    confidence: str                  # "LOW" | "MEDIUM" | "HIGH"
    selection_incomplete: bool
    limits: dict
    context_accounting: "benchmark.ContextAccounting"
    accounting_figures: ContextAccountingFigures
    notes: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "run_id": self.run_id, "keywords": list(self.keywords),
            "candidates": [c.to_dict() for c in self.candidates],
            "excluded_by_limit": list(self.excluded_by_limit),
            "confidence": self.confidence, "selection_incomplete": self.selection_incomplete,
            "limits": dict(self.limits),
            "context_accounting": self.context_accounting.to_dict(),
            "accounting_figures": {
                # Reference only -- every tracked file, including binary/
                # generated/vendor. NEVER used to compute a reduction claim.
                "repository_total_bytes": self.accounting_figures.repository_total_bytes,
                "raw_candidate_bytes": self.accounting_figures.raw_candidate_bytes,
                "filtered_bytes": self.accounting_figures.filtered_bytes,
                "avoided_bytes": self.accounting_figures.avoided_bytes,
            },
            "notes": list(self.notes),
            "method": "deterministic (no AI/LLM call)",
        }


DEFAULT_LIMITS = {"max_candidate_files": 20, "max_matches_per_file": 5, "max_context_bytes": 200_000}


def load_limits(config: dict) -> dict:
    raw = (config.get("context_reducer", {}) or {})
    return {
        "max_candidate_files": int(raw.get("max_candidate_files", DEFAULT_LIMITS["max_candidate_files"])),
        "max_matches_per_file": int(raw.get("max_matches_per_file", DEFAULT_LIMITS["max_matches_per_file"])),
        "max_context_bytes": int(raw.get("max_context_bytes", DEFAULT_LIMITS["max_context_bytes"])),
    }


def _confidence_for(candidates: list, keywords: list) -> str:
    """Deterministic, documented rule -- not a model's judgement call.

    - No candidates at all: LOW.
    - No keywords could be extracted (only git-status-derived signal, if
      any): MEDIUM at best -- a real signal, but a narrow one.
    - Keywords existed and at least one surviving candidate was reached
      via >=2 independent reason types: HIGH.
    - Otherwise (keywords existed, single-signal-type candidates only): MEDIUM.
    """
    if not candidates:
        return "LOW"
    if not keywords:
        return "MEDIUM"
    for c in candidates:
        distinct_kinds = len({r.split(":")[0] for r in c.reasons})
        if distinct_kinds >= 2:
            return "HIGH"
    return "MEDIUM"


def reduce_context(repo_root: str, run_id: str, *, config: dict) -> ReductionResult:
    """The full deterministic reduction pipeline. Read-only: only reads
    git state and file contents; never writes to the working tree and
    never runs a destructive git command. Calls no AI adapter -- this
    module does not import claude_adapter/codex_adapter at all."""
    limits = load_limits(config)
    notes = []

    request_text = runstore.read_run_file(repo_root, run_id, "request_original.md") or ""
    req = packet.parse_request_packet(request_text)
    keywords = extract_keywords(req)
    if not keywords:
        notes.append("Request Packetからキーワードを抽出できませんでした（goal/title/requirementsが空か、識別子らしきトークンが無い）。")

    tracked = gitutil.tracked_files(repo_root)
    tracked_set = set(tracked)
    changed = sorted(gitutil.status_paths(repo_root) & tracked_set)
    recent = gitutil.recent_touched_files(repo_root, limit=20)

    candidates: dict[str, Candidate] = {}

    def _get(path: str) -> Candidate:
        return candidates.setdefault(path, Candidate(path=path))

    # -- signal 1: currently changed (git status) --------------------------
    for path in changed:
        _get(path).add(RANKING_WEIGHTS["changed_file"], "changed_file: git status", None)

    # -- signal 2: filename/path token match --------------------------------
    searchable = [p for p in tracked if not is_generated_or_vendor_path(p) and not is_binary_like_extension(p)]
    for keyword in keywords:
        needle = keyword.lower()
        for path in searchable:
            if needle in path.lower():
                _get(path).add(
                    RANKING_WEIGHTS["filename_match"], f"filename_match: {keyword}",
                    Evidence(file=path, match=keyword),
                )

    # -- signal 3: content match (rg if available, else python fallback) ---
    method = "rg" if rg_available() else "python-fallback"
    if method == "rg":
        for keyword in keywords:
            hits = search_keyword_rg(repo_root, keyword, max_matches_per_file=limits["max_matches_per_file"])
            for path, lines in hits.items():
                if path not in tracked_set or is_generated_or_vendor_path(path) or is_binary_like_extension(path):
                    continue
                first_line, first_text = lines[0]
                _get(path).add(
                    RANKING_WEIGHTS["content_match"], f"content_match: {keyword} (rg)",
                    Evidence(file=path, line_range=f"{first_line}-{lines[-1][0]}", match=first_text),
                )
    else:
        notes.append("ripgrep (rg) が見つからないため、content matchはPython実装のフォールバックで行いました。")
        # Bound the pure-Python scan to a reasonable candidate pool (not
        # every tracked file) so this stays cheap on a large repository.
        scan_pool = searchable[: max(200, limits["max_candidate_files"] * 10)]
        for keyword in keywords:
            hits = search_keyword_python(repo_root, keyword, scan_pool, max_matches_per_file=limits["max_matches_per_file"])
            for path, lines in hits.items():
                first_line, first_text = lines[0]
                _get(path).add(
                    RANKING_WEIGHTS["content_match"], f"content_match: {keyword} (python-fallback)",
                    Evidence(file=path, line_range=f"{first_line}-{lines[-1][0]}", match=first_text),
                )

    # -- signal 4: referenced by a changed file (simple import scan) -------
    for changed_path in changed:
        if is_generated_or_vendor_path(changed_path) or is_binary_like_extension(changed_path):
            continue
        for ref_path in references_from_file(repo_root, changed_path, tracked_set):
            _get(ref_path).add(
                RANKING_WEIGHTS["referenced_by_changed"], f"referenced_by_changed: {changed_path}",
                Evidence(file=changed_path, match=ref_path),
            )

    # -- signal 5: recent git history (only for keyword-matched paths, to
    #    avoid an unconditional score bump for every recently-touched file
    #    regardless of relevance) --------------------------------------
    if keywords:
        recent_set = set(recent)
        for path in list(candidates.keys()):
            if path in recent_set:
                _get(path).add(RANKING_WEIGHTS["recent_history"], "recent_history: git log", None)

    # -- rank: score desc, then path asc for a fully deterministic order --
    ranked = sorted(candidates.values(), key=lambda c: (-c.score, c.path))

    max_files = limits["max_candidate_files"]
    kept = ranked[:max_files]
    excluded_by_limit = [c.path for c in ranked[max_files:]]

    # -- enforce max_context_bytes on top of max_candidate_files: keep
    #    ranked order, drop from the tail once the byte budget is spent --
    max_bytes = limits["max_context_bytes"]
    final_kept = []
    spent_bytes = 0
    for c in kept:
        try:
            size = os.path.getsize(os.path.join(repo_root, c.path))
        except OSError:
            size = 0
        if final_kept and spent_bytes + size > max_bytes:
            excluded_by_limit.append(c.path)
            continue
        spent_bytes += size
        final_kept.append(c)
    kept = final_kept

    selection_incomplete = bool(excluded_by_limit) or not keywords
    confidence = _confidence_for(kept, keywords)

    # -- context accounting (v0.7 schema, token counts always "estimated") --
    #
    # repository_total_bytes covers every tracked file (reference only,
    # never used below); raw/filtered/avoided are computed over the
    # *eligible text corpus* only (searchable: not generated/vendor, not a
    # binary-like extension) -- the same filter already used for the
    # filename/content-match signals above. This is deliberate: a binary
    # asset or a node_modules/ file was never going to be sent to a cloud
    # AI as text context, so excluding it must never be counted as
    # "avoided AI context" (that would overstate the reduction).
    def _total_bytes(paths) -> int:
        total = 0
        for p in paths:
            try:
                total += os.path.getsize(os.path.join(repo_root, p))
            except OSError:
                pass
        return total

    eligible_set = set(searchable)
    repository_total_bytes = _total_bytes(tracked)
    raw_bytes = _total_bytes(searchable)
    filtered_bytes = _total_bytes([c.path for c in kept if c.path in eligible_set])
    avoided_bytes = max(0, raw_bytes - filtered_bytes)

    context_accounting = benchmark.ContextAccounting(
        raw_candidate_context=benchmark.ContextValue(
            value=_estimate_tokens_from_bytes(raw_bytes), provenance="estimated",
        ),
        deterministic_filtered_context=benchmark.ContextValue(
            value=_estimate_tokens_from_bytes(filtered_bytes), provenance="estimated",
        ),
        avoided_context=benchmark.ContextValue(
            value=_estimate_tokens_from_bytes(avoided_bytes), provenance="derived",
        ),
    )

    return ReductionResult(
        run_id=run_id, keywords=keywords, candidates=kept, excluded_by_limit=excluded_by_limit,
        confidence=confidence, selection_incomplete=selection_incomplete, limits=limits,
        context_accounting=context_accounting,
        accounting_figures=ContextAccountingFigures(
            repository_total_bytes=repository_total_bytes,
            raw_candidate_bytes=raw_bytes, filtered_bytes=filtered_bytes, avoided_bytes=avoided_bytes,
        ),
        notes=notes,
    )


def render_context_packet(result: ReductionResult) -> str:
    """A short, human/AI-readable Markdown summary -- deliberately not
    the full file contents (see docs/AGENT_FLOW.md's token-efficiency
    philosophy). The later cloud agent is expected to read the listed
    files itself; this packet only tells it where to look and why."""
    lines = [
        "--- CONTEXT CANDIDATE PACKET ---", "",
        f"run: {result.run_id}",
        f"confidence: {result.confidence}",
        f"selection_incomplete: {'true' if result.selection_incomplete else 'false'}",
        f"keywords: {', '.join(result.keywords) if result.keywords else '(none extracted)'}",
        "",
        "candidates:",
    ]
    if not result.candidates:
        lines.append("- (該当候補なし)")
    for c in result.candidates:
        lines.append(f"- {c.path} (score={c.score})")
        for reason in c.reasons:
            lines.append(f"    - {reason}")
    if result.excluded_by_limit:
        lines.append("")
        lines.append(f"excluded_by_limit ({len(result.excluded_by_limit)}件、上限のため除外):")
        for path in result.excluded_by_limit[:10]:
            lines.append(f"- {path}")
        if len(result.excluded_by_limit) > 10:
            lines.append(f"- ...他{len(result.excluded_by_limit) - 10}件")
    lines += [
        "",
        f"repository_total_bytes (参考値、削減量には未使用): {result.accounting_figures.repository_total_bytes} bytes, measured"
        " -- binary/generated/vendorを含む全tracked filesの合計",
        "context_accounting (binary/generated/vendorを除いたeligible text corpusのみが基準):",
        f"  raw_candidate_context (estimated tokens): {result.context_accounting.raw_candidate_context.value}"
        f" ({result.accounting_figures.raw_candidate_bytes} bytes, measured)",
        f"  deterministic_filtered_context (estimated tokens): {result.context_accounting.deterministic_filtered_context.value}"
        f" ({result.accounting_figures.filtered_bytes} bytes, measured)",
        f"  avoided_context (derived, estimated tokens): {result.context_accounting.avoided_context.value}"
        f" ({result.accounting_figures.avoided_bytes} bytes, derived)",
        "",
    ]
    if result.notes:
        lines.append("notes:")
        for n in result.notes:
            lines.append(f"- {n}")
        lines.append("")
    lines += [
        "method: deterministic only (no LLM/AI semantic judgement was used to produce this packet)",
        "",
        "--- END CONTEXT CANDIDATE PACKET ---",
    ]
    return "\n".join(lines) + "\n"
