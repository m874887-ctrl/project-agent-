"""Run directory management: docs/agent_runs/<run_id>/ lifecycle."""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Optional

RUNS_DIRNAME = "agent_runs"
CURRENT_POINTER = ".current_run"


def runs_root(repo_root: str) -> str:
    return os.path.join(repo_root, "docs", RUNS_DIRNAME)


def slugify(request_text: str, max_len: int = 40) -> str:
    """Build a filesystem-safe slug.

    Non-ASCII (e.g. Japanese) text is kept as-is -- Linux filesystems used by
    this project handle UTF-8 filenames fine, and a lossy romanization would
    make the directory name less useful than the original request text.
    Only characters that are actually unsafe in a path component are
    stripped: "/", NUL, and surrounding whitespace/punctuation.
    """
    text = request_text.strip()
    text = re.sub(r"\s+", "-", text)
    text = text.replace("/", "_").replace("\x00", "")
    text = text.strip("-_.")
    text = text[:max_len].strip("-_.")
    return text or "run"


def new_run_id(request_text: str) -> str:
    ts = time.strftime("%Y-%m-%d_%H%M%S")
    return f"{ts}_{slugify(request_text)}"


def run_dir(repo_root: str, run_id: str) -> str:
    return os.path.join(runs_root(repo_root), run_id)


def current_pointer_path(repo_root: str) -> str:
    return os.path.join(runs_root(repo_root), CURRENT_POINTER)


def set_current(repo_root: str, run_id: str) -> None:
    os.makedirs(runs_root(repo_root), exist_ok=True)
    with open(current_pointer_path(repo_root), "w", encoding="utf-8") as f:
        f.write(run_id.strip() + "\n")


def get_current(repo_root: str) -> Optional[str]:
    path = current_pointer_path(repo_root)
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        run_id = f.read().strip()
    return run_id or None


# v0.13: a long-run "session" (many sequential `agent-flow new`/`run`
# invocations, e.g. an unattended multi-hour stretch) needs ONE
# continuous active-time budget spanning every task in it, not a fresh
# one per run -- each CLI invocation is a separate process with no
# shared memory, so this has to be a small file at the runs root,
# exactly the same pattern as CURRENT_POINTER above. Distinct from any
# single run's own metadata["time_control"] (per-run pause bookkeeping,
# v0.12, unchanged).
SESSION_TIME_CONTROL_FILENAME = ".session_time_control.json"


def session_time_control_path(repo_root: str) -> str:
    return os.path.join(runs_root(repo_root), SESSION_TIME_CONTROL_FILENAME)


def load_session_time_control(repo_root: str) -> Optional[dict]:
    path = session_time_control_path(repo_root)
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_session_time_control(repo_root: str, data: dict) -> None:
    os.makedirs(runs_root(repo_root), exist_ok=True)
    path = session_time_control_path(repo_root)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)
    os.replace(tmp, path)


# v0.1 First Live Run Hardening: the foreground unattended supervisor's own
# "has the one configured task already been attempted" marker -- a small
# sibling file to SESSION_TIME_CONTROL_FILENAME, same atomic-write pattern,
# deliberately NOT folded into run_time.RunTimeState (that dataclass stays
# a pure time/state machine with no notion of "which task", matching the
# same separation of concerns config.py/resource_rebalance.py already keep).
UNATTENDED_TASK_FILENAME = ".unattended_task.json"


def unattended_task_path(repo_root: str) -> str:
    return os.path.join(runs_root(repo_root), UNATTENDED_TASK_FILENAME)


def load_unattended_task(repo_root: str) -> Optional[dict]:
    path = unattended_task_path(repo_root)
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_unattended_task(repo_root: str, data: dict) -> None:
    os.makedirs(runs_root(repo_root), exist_ok=True)
    path = unattended_task_path(repo_root)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)
    os.replace(tmp, path)


def resolve_run(repo_root: str, run_id: Optional[str]) -> str:
    """Resolve an explicit --run value, or fall back to the current pointer."""
    if run_id:
        if not os.path.isdir(run_dir(repo_root, run_id)):
            raise FileNotFoundError(f"run not found: {run_id}")
        return run_id
    current = get_current(repo_root)
    if not current:
        raise FileNotFoundError(
            "現在のrunがありません。先に `agent-flow new \"<要求>\"` を実行するか、"
            "--run <run_id> を指定してください。"
        )
    if not os.path.isdir(run_dir(repo_root, current)):
        raise FileNotFoundError(f"current run pointer is stale: {current}")
    return current


METADATA_FILENAME = "metadata.json"


def metadata_path(repo_root: str, run_id: str) -> str:
    return os.path.join(run_dir(repo_root, run_id), METADATA_FILENAME)


def load_metadata(repo_root: str, run_id: str) -> dict:
    path = metadata_path(repo_root, run_id)
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_metadata(repo_root: str, run_id: str, data: dict) -> None:
    path = metadata_path(repo_root, run_id)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)
    os.replace(tmp, path)


def update_metadata(repo_root: str, run_id: str, **fields: Any) -> dict:
    data = load_metadata(repo_root, run_id)
    data.update(fields)
    data["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    save_metadata(repo_root, run_id, data)
    return data


def bump_metric(repo_root: str, run_id: str, key: str, delta: int = 1) -> dict:
    data = load_metadata(repo_root, run_id)
    metrics = data.setdefault("metrics", {})
    metrics[key] = metrics.get(key, 0) + delta
    save_metadata(repo_root, run_id, data)
    return data


def set_metric(repo_root: str, run_id: str, key: str, value: Any) -> dict:
    data = load_metadata(repo_root, run_id)
    data.setdefault("metrics", {})[key] = value
    save_metadata(repo_root, run_id, data)
    return data


def append_metric_record(repo_root: str, run_id: str, key: str, record: Any) -> dict:
    """Like append_metric_list but never dedupes -- for a log of per-call
    records (e.g. token usage) where two calls can legitimately produce an
    identical-looking entry."""
    data = load_metadata(repo_root, run_id)
    metrics = data.setdefault("metrics", {})
    metrics.setdefault(key, []).append(record)
    save_metadata(repo_root, run_id, data)
    return data


def append_metric_list(repo_root: str, run_id: str, key: str, *values: Any) -> dict:
    data = load_metadata(repo_root, run_id)
    metrics = data.setdefault("metrics", {})
    existing = metrics.setdefault(key, [])
    for v in values:
        if v not in existing:
            existing.append(v)
    save_metadata(repo_root, run_id, data)
    return data


def mark_step(repo_root: str, run_id: str, step: str, status: str, **extra: Any) -> dict:
    data = load_metadata(repo_root, run_id)
    steps = data.setdefault("steps", {})
    steps[step] = {
        "status": status,
        "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        **extra,
    }
    save_metadata(repo_root, run_id, data)
    return data


def create_run(repo_root: str, request_text: str) -> str:
    run_id = new_run_id(request_text)
    path = run_dir(repo_root, run_id)
    if os.path.exists(path):
        # Extremely unlikely (same-second collision); disambiguate rather
        # than overwrite a previous run.
        suffix = 2
        base = run_id
        while os.path.exists(run_dir(repo_root, f"{base}-{suffix}")):
            suffix += 1
        run_id = f"{base}-{suffix}"
        path = run_dir(repo_root, run_id)
    os.makedirs(path, exist_ok=False)
    metadata = {
        "run_id": run_id,
        "request": request_text,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "steps": {},
        "executor": None,
        "codex_used": False,
    }
    save_metadata(repo_root, run_id, metadata)
    set_current(repo_root, run_id)
    return run_id


def list_runs(repo_root: str) -> list[str]:
    root = runs_root(repo_root)
    if not os.path.isdir(root):
        return []
    return sorted(
        name
        for name in os.listdir(root)
        if os.path.isdir(os.path.join(root, name))
    )


def run_path(repo_root: str, run_id: str, filename: str) -> str:
    return os.path.join(run_dir(repo_root, run_id), filename)


def archive_if_changed(repo_root: str, run_id: str, filename: str, new_content: str) -> None:
    """Before overwriting `filename`, preserve its previous content under a
    numbered sibling (e.g. chatgpt_review_packet_001.md) if it already
    exists and would actually change. Used for files that must show their
    full history across a resume cycle (the Review Packet) without ever
    losing the single "current" file callers expect to read."""
    existing = read_run_file(repo_root, run_id, filename)
    if existing is None or existing == new_content:
        return
    stem, _, ext = filename.rpartition(".")
    stem = stem or filename
    ext = f".{ext}" if ext else ""
    n = 1
    while os.path.exists(run_path(repo_root, run_id, f"{stem}_{n:03d}{ext}")):
        n += 1
    write_run_file(repo_root, run_id, f"{stem}_{n:03d}{ext}", existing)


def next_indexed_filename(repo_root: str, run_id: str, prefix: str, ext: str) -> str:
    """e.g. prefix='human_response', ext='.md' -> 'human_response_002.md'
    if _001 already exists."""
    n = 1
    while os.path.exists(run_path(repo_root, run_id, f"{prefix}_{n:03d}{ext}")):
        n += 1
    return f"{prefix}_{n:03d}{ext}"


def save_baseline_snapshot(repo_root: str, run_id: str, snapshot: dict) -> str:
    """Persist a fingerprint.build_snapshot() result as the next
    baseline_NNN.json in this run's history. Never overwrites a prior one."""
    n = 1
    while os.path.exists(run_path(repo_root, run_id, f"baseline_{n:03d}.json")):
        n += 1
    filename = f"baseline_{n:03d}.json"
    path = run_path(repo_root, run_id, filename)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(snapshot, f, ensure_ascii=False, indent=2, sort_keys=True)
    update_metadata(repo_root, run_id, current_baseline_index=n)
    return filename


def load_latest_baseline_snapshot(repo_root: str, run_id: str) -> Optional[dict]:
    n, best = 0, None
    while os.path.exists(run_path(repo_root, run_id, f"baseline_{n + 1:03d}.json")):
        n += 1
    if n == 0:
        return None
    with open(run_path(repo_root, run_id, f"baseline_{n:03d}.json"), "r", encoding="utf-8") as f:
        return json.load(f)


def list_baseline_snapshots(repo_root: str, run_id: str) -> list[str]:
    return list_indexed_files(repo_root, run_id, "baseline", ".json")


def list_indexed_files(repo_root: str, run_id: str, prefix: str, ext: str) -> list[str]:
    n, found = 1, []
    while os.path.exists(run_path(repo_root, run_id, f"{prefix}_{n:03d}{ext}")):
        found.append(f"{prefix}_{n:03d}{ext}")
        n += 1
    return found


def latest_plan_filename(repo_root: str, run_id: str) -> str:
    """claude_plan.md, or the highest-numbered claude_plan_resume_NNN.md if
    `resume` has produced one since. Never returns a path to a file that
    doesn't exist unless neither does (caller handles that)."""
    best_n, best_name = 0, "claude_plan.md"
    n = 1
    while True:
        candidate = f"claude_plan_resume_{n:03d}.md"
        if os.path.exists(run_path(repo_root, run_id, candidate)):
            best_n, best_name = n, candidate
            n += 1
        else:
            break
    return best_name


def write_run_file(repo_root: str, run_id: str, filename: str, content: str) -> str:
    path = run_path(repo_root, run_id, filename)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    return path


def read_run_file(repo_root: str, run_id: str, filename: str) -> Optional[str]:
    path = run_path(repo_root, run_id, filename)
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        return f.read()
