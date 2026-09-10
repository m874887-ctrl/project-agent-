"""Simple exclusive lock so Claude and Codex never edit the worktree at once.

Uses a single JSON lock file at the repo root (.agent-flow.lock). This is not
meant to be bulletproof (no fcntl advisory locking) -- it is meant to stop
*this orchestrator* from starting a second mutating stage while one is
already running, and to make stale locks easy to diagnose after a crash.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, asdict
from typing import Optional

LOCK_FILENAME = ".agent-flow.lock"


class LockHeldError(RuntimeError):
    def __init__(self, info: "LockInfo"):
        self.info = info
        super().__init__(
            f"lock held by pid={info.pid} run={info.run_id} stage={info.stage} "
            f"since {info.acquired_at}"
        )


@dataclass
class LockInfo:
    pid: int
    run_id: str
    stage: str
    acquired_at: str

    @staticmethod
    def from_dict(d: dict) -> "LockInfo":
        return LockInfo(
            pid=int(d["pid"]),
            run_id=str(d.get("run_id", "")),
            stage=str(d.get("stage", "")),
            acquired_at=str(d.get("acquired_at", "")),
        )


def _lock_path(repo_root: str) -> str:
    return os.path.join(repo_root, LOCK_FILENAME)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # Process exists but is owned by someone else -- treat as alive.
        return True
    return True


def read_lock(repo_root: str) -> Optional[LockInfo]:
    path = _lock_path(repo_root)
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        try:
            data = json.load(f)
        except json.JSONDecodeError:
            # Corrupt lock file: treat as held-by-unknown so it still blocks
            # and surfaces for manual inspection, rather than silently
            # pretending nothing is wrong.
            return LockInfo(pid=-1, run_id="?", stage="?", acquired_at="?")
    return LockInfo.from_dict(data)


def is_stale(info: LockInfo) -> bool:
    return not _pid_alive(info.pid)


def acquire(repo_root: str, run_id: str, stage: str) -> LockInfo:
    existing = read_lock(repo_root)
    if existing is not None and not is_stale(existing):
        raise LockHeldError(existing)
    info = LockInfo(
        pid=os.getpid(),
        run_id=run_id,
        stage=stage,
        acquired_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    )
    with open(_lock_path(repo_root), "w", encoding="utf-8") as f:
        json.dump(asdict(info), f, ensure_ascii=False, indent=2)
    return info


def release(repo_root: str, run_id: str) -> bool:
    """Remove the lock only if it belongs to this run (or the current pid).

    Returns True if a lock was removed.
    """
    existing = read_lock(repo_root)
    if existing is None:
        return False
    if existing.run_id != run_id and existing.pid != os.getpid():
        # Not ours -- do not touch someone else's active lock.
        return False
    os.remove(_lock_path(repo_root))
    return True


def unlock(repo_root: str, force: bool = False) -> str:
    """Manual recovery command. Refuses to clear a lock held by a live PID
    unless force=True is passed explicitly by the human operator."""
    existing = read_lock(repo_root)
    if existing is None:
        return "ロックは存在しません。"
    if not force and not is_stale(existing):
        raise LockHeldError(existing)
    os.remove(_lock_path(repo_root))
    reason = "強制解除" if (not is_stale(existing) and force) else "停止済みプロセスのため解除"
    return f"ロックを解除しました（{reason}）: pid={existing.pid} run={existing.run_id} stage={existing.stage}"


def status(repo_root: str) -> str:
    existing = read_lock(repo_root)
    if existing is None:
        return "ロックなし（空き）"
    if is_stale(existing):
        return (
            f"ロックあり（停止済みプロセス, 解除可能）: pid={existing.pid} "
            f"run={existing.run_id} stage={existing.stage} since={existing.acquired_at}"
        )
    return (
        f"ロックあり（稼働中プロセス）: pid={existing.pid} run={existing.run_id} "
        f"stage={existing.stage} since={existing.acquired_at}"
    )


class held_lock:
    """Context manager: acquire on enter, release on exit (even on error)."""

    def __init__(self, repo_root: str, run_id: str, stage: str):
        self.repo_root = repo_root
        self.run_id = run_id
        self.stage = stage

    def __enter__(self) -> LockInfo:
        self.info = acquire(self.repo_root, self.run_id, self.stage)
        return self.info

    def __exit__(self, exc_type, exc, tb) -> bool:
        release(self.repo_root, self.run_id)
        return False
