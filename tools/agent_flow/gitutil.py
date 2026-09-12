"""Read-only git helpers for agent-flow.

Intentionally contains no destructive git operations (no reset/checkout/
restore/clean/push). Every function here only reads repository state.
"""
from __future__ import annotations

import subprocess
from dataclasses import dataclass


class GitError(RuntimeError):
    pass


def _run(repo_root: str, args: list[str]) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def toplevel(repo_root: str) -> str:
    return _run(repo_root, ["rev-parse", "--show-toplevel"]).strip()


def branch(repo_root: str) -> str:
    return _run(repo_root, ["branch", "--show-current"]).strip()


def head(repo_root: str) -> str:
    """`git rev-parse HEAD`, or the literal "(no commits yet)" on a
    freshly initialized repository that has no commits at all -- a
    real, plausible state (a brand-new project's very first
    `agent-flow new`), not an error every caller should have to
    special-case. Any other git failure still raises GitError as
    before; only the specific "HEAD doesn't resolve yet" case is
    treated as a normal, reportable value rather than a fatal one."""
    proc = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo_root, capture_output=True, text=True)
    if proc.returncode != 0:
        if "unknown revision or path not in the working tree" in proc.stderr:
            return "(no commits yet)"
        raise GitError(f"git rev-parse HEAD failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def status_short(repo_root: str) -> str:
    return _run(repo_root, ["status", "--short"]).rstrip("\n")


def status_short_all(repo_root: str) -> str:
    """Like status_short, but with --untracked-files=all so an entirely
    untracked directory (e.g. docs/, before anything under it is git-added)
    is expanded into individual file paths instead of collapsed into a
    single `?? docs/` line. Needed for fingerprinting: without this, two
    unrelated untracked files under the same untracked parent directory
    are indistinguishable from git's porcelain output."""
    return _run(repo_root, ["status", "--short", "--untracked-files=all"]).rstrip("\n")


def status_entries_z(repo_root: str) -> list[tuple[str, str]]:
    """(status_code, path) pairs via `git status --porcelain -z`.

    -z is essential, not cosmetic: by default git C-quotes and octal-escapes
    any non-ASCII filename in its text output (e.g. a Japanese run-id
    directory becomes `"docs/agent_runs/...\\346..."`), which silently
    breaks plain string-prefix matching used elsewhere to exclude
    agent-flow's own run directory from external-change detection. -z
    disables that quoting and NUL-separates records instead, which also
    lets rename entries (which carry an extra NUL-separated orig-path
    field) be parsed unambiguously.
    """
    proc = subprocess.run(
        ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all"],
        cwd=repo_root, capture_output=True, text=True,
    )
    if proc.returncode != 0:
        raise GitError(f"git status -z failed: {proc.stderr.strip()}")
    tokens = proc.stdout.split("\0")
    entries: list[tuple[str, str]] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if not tok:
            i += 1
            continue
        code, path = tok[:2], tok[3:]
        entries.append((code.strip(), path))
        i += 2 if ("R" in code or "C" in code) else 1
    return entries


def diff_stat(repo_root: str) -> str:
    return _run(repo_root, ["diff", "--stat"]).rstrip("\n")


def diff_full(repo_root: str) -> str:
    return _run(repo_root, ["diff"])


@dataclass(frozen=True)
class StatusEntry:
    code: str
    path: str


def status_paths(repo_root: str) -> set[str]:
    """Return the set of paths currently reported by `git status --short`.

    Used as a before/after snapshot to detect whether an external agent
    (Codex) silently reverted or removed pre-existing uncommitted work.
    """
    out = status_short(repo_root)
    paths: set[str] = set()
    for line in out.splitlines():
        if not line.strip():
            continue
        # porcelain short format: "XY path" (path may be quoted if it has spaces)
        entry = line[3:].strip()
        if " -> " in entry:  # renames
            entry = entry.split(" -> ", 1)[1]
        paths.add(entry.strip('"'))
    return paths


def tracked_files(repo_root: str) -> list[str]:
    """All git-tracked paths (`git ls-files -z`). -z for the same reason
    as status_entries_z: non-ASCII filenames are otherwise C-quoted/
    octal-escaped by git, which would silently break exact-path matching
    elsewhere. Read-only."""
    proc = subprocess.run(
        ["git", "ls-files", "-z"], cwd=repo_root, capture_output=True, text=True,
    )
    if proc.returncode != 0:
        raise GitError(f"git ls-files failed: {proc.stderr.strip()}")
    return [p for p in proc.stdout.split("\0") if p]


def recent_touched_files(repo_root: str, *, limit: int = 20) -> list[str]:
    """Tracked file paths touched by the most recent `limit` commits, most
    recently touched first, de-duplicated. Read-only (`git log
    --name-only`, no destructive operation). Best-effort: a shallow/empty
    repo simply yields fewer or zero entries, never an error."""
    proc = subprocess.run(
        ["git", "log", f"-n{limit}", "--name-only", "--pretty=format:", "-z"],
        cwd=repo_root, capture_output=True, text=True,
    )
    if proc.returncode != 0:
        return []
    seen: dict[str, None] = {}
    for entry in proc.stdout.split("\0"):
        entry = entry.strip()
        if entry:
            seen.setdefault(entry, None)
    return list(seen.keys())


def detect_reverted_paths(before: set[str], after: set[str]) -> set[str]:
    """Paths that had uncommitted changes before but no longer show up after.

    This does not prove data loss (the agent may have legitimately finished
    and cleanly re-saved a file to match HEAD), but it is a cheap signal
    worth flagging for human review since it can also mean a destructive
    git operation silently ran.
    """
    return before - after
