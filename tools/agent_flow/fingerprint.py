"""Structured repo-state fingerprinting, used to detect changes made by
processes outside agent-flow's own control (e.g. a human or a separately
running Codex session editing the same worktree).

This is deliberately content-hash based rather than mtime based: mtimes
are cheap to spoof/miss (some tools rewrite a file with identical content,
some editors touch mtimes on save-without-change) and are not reliable
across the kind of gaps agent-flow cares about (idle time between CLI
invocations, which can span minutes).

Nothing here mutates the working tree or the index. Read-only.
"""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field

from . import gitutil, runstore

LOCK_FILENAME = ".agent-flow.lock"


def _hash_file(path: str) -> str | None:
    if not os.path.isfile(path):
        return None
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _default_excludes(run_dir_rel: str | None) -> list[str]:
    current_pointer = f"{runstore.RUNS_DIRNAME}/{runstore.CURRENT_POINTER}"
    excludes = [LOCK_FILENAME, f"docs/{current_pointer}"]
    if run_dir_rel:
        excludes.append(run_dir_rel.rstrip("/") + "/")
        excludes.append(run_dir_rel.rstrip("/"))
    return excludes


def _is_excluded(path: str, excludes: list[str]) -> bool:
    return any(path == e or path.startswith(e) for e in excludes)


def build_snapshot(repo_root: str, *, run_dir_rel: str | None = None) -> dict:
    """A snapshot of every currently-dirty path (tracked-modified or
    untracked), each with a content hash, plus HEAD/branch. Paths under
    `run_dir_rel` (agent-flow's own scratch directory for this run) and
    the lock file are always excluded -- agent-flow writing there is not
    an "external" change by definition."""
    excludes = _default_excludes(run_dir_rel)
    paths: dict[str, dict] = {}
    for status, path in _status_entries(repo_root):
        if _is_excluded(path, excludes):
            continue
        full = os.path.join(repo_root, path)
        paths[path] = {"status": status, "hash": _hash_file(full)}
    return {
        "head": gitutil.head(repo_root),
        "branch": gitutil.branch(repo_root),
        "paths": paths,
    }


def _status_entries(repo_root: str) -> list[tuple[str, str]]:
    return gitutil.status_entries_z(repo_root)


_STATUS_LABELS = {
    "??": "created (untracked)",
    "A": "created (staged)",
    "M": "modified",
    "D": "deleted",
    "R": "renamed",
    "C": "copied",
}


def _status_label(code: str) -> str:
    return _STATUS_LABELS.get(code, f"changed ({code})")


@dataclass
class DriftResult:
    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    modified: list[str] = field(default_factory=list)
    head_changed: bool = False
    before_head: str = ""
    after_head: str = ""
    after_paths: dict = field(default_factory=dict)

    @property
    def is_clean(self) -> bool:
        return not (self.added or self.removed or self.modified or self.head_changed)

    def describe(self) -> list[str]:
        lines = []
        for p in self.added:
            status = self.after_paths.get(p, {}).get("status", "")
            lines.append(f"{p} newly dirty ({_status_label(status)}; clean at last baseline)")
        lines += [f"{p} no longer dirty (reverted to baseline, or removed)" for p in self.removed]
        lines += [f"{p} content changed since last baseline" for p in self.modified]
        if self.head_changed:
            lines.append(f"HEAD changed ({self.before_head} -> {self.after_head})")
        return lines


def diff_snapshots(before: dict, after: dict) -> DriftResult:
    before_paths, after_paths = before["paths"], after["paths"]
    added = sorted(p for p in after_paths if p not in before_paths)
    removed = sorted(p for p in before_paths if p not in after_paths)
    modified = sorted(
        p for p in before_paths
        if p in after_paths and before_paths[p]["hash"] != after_paths[p]["hash"]
    )
    return DriftResult(
        added=added, removed=removed, modified=modified,
        head_changed=before["head"] != after["head"],
        before_head=before["head"], after_head=after["head"],
        after_paths=after_paths,
    )
