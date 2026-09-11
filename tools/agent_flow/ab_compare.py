"""A/B harness: run the same request through the baseline workflow and the
fast path, under conditions that differ in as little as possible.

What this module is careful about, and why:

* **Isolation.** Each arm runs in its own `git worktree` under a temp dir, in
  its own process. Sharing a working tree would let arm A's edits become
  arm B's starting point; sharing a process would leak cwd, the
  `.current_run` pointer and module state.

* **One deliberate difference.** The two arms' configs are diffed before
  anything runs, and the run is refused unless `workflow.fast_path` is the
  only key that differs. Otherwise the experiment silently measures
  something other than "planner+QA vs no planner+QA".

* **Prompt caching.** Anthropic's cache makes a later identical prefix much
  cheaper, so whichever arm runs second can look artificially good. This is
  mitigated (counterbalanced ordering, cooldown between arms) and, where it
  cannot be eliminated, *labelled* -- `classify_cache_confound` marks each
  measurement rather than silently correcting it. `usage.input_tokens`
  excludes cached tokens, which is exactly why metrics.py reports the four
  token buckets separately and sums them into an uncached-equivalent figure.

No destructive git command appears anywhere in this file. Worktrees are only
removed on explicit request, never with `--force`, and only under the temp
directory this module created.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, asdict
from typing import Optional

from . import gitutil, metrics as metrics_mod

DEFAULT_COOLDOWN_SECONDS = 330  # 5-minute ephemeral TTL plus margin
EPHEMERAL_TTL_SECONDS = 300
ARM_A, ARM_B = "A", "B"
TEMP_PREFIX = "agent-flow-ab-"
# Pinned rather than left to the CLI default: if the default shifted between
# the two arms, the comparison would silently be measuring models, not
# workflows. "sonnet" is the alias documented by `claude --help`; the model
# names actually billed are read back from each response and recorded.
DEFAULT_MODEL = "sonnet"


@dataclass(frozen=True)
class ArmSpec:
    arm: str
    fast_path: str
    worktree: str
    position: int


def preconditions(repo_root: str) -> list[str]:
    """Reasons the experiment must not start. Empty list means it may."""
    problems = []
    try:
        dirty = gitutil.status_short(repo_root)
    except gitutil.GitError as exc:
        return [f"git status を取得できません: {exc}"]
    if dirty.strip():
        problems.append(
            "ベースリポジトリに未コミットの変更があります。A/B双方の初期状態を同一にできないため実行できません。\n"
            "  先にコミットするか、別の clean なリポジトリを --baseline-repo に指定してください。\n"
            f"  検出された変更:\n{dirty}"
        )
    return problems


def build_arm_config(base_config: dict, arm: str) -> dict:
    """The two arm configs, identical except for the one setting under test."""
    import copy
    config = copy.deepcopy(base_config)
    workflow = config.setdefault("workflow", {})
    workflow["fast_path"] = "off" if arm == ARM_A else "auto"
    return config


def _flatten(config: dict, prefix: str = "") -> dict:
    flat = {}
    for key, value in config.items():
        path = f"{prefix}{key}"
        if isinstance(value, dict):
            flat.update(_flatten(value, prefix=f"{path}."))
        else:
            flat[path] = value
    return flat


def config_key_diff(a: dict, b: dict) -> list[str]:
    flat_a, flat_b = _flatten(a), _flatten(b)
    keys = set(flat_a) | set(flat_b)
    return sorted(k for k in keys if flat_a.get(k) != flat_b.get(k))


def plan_order(repeats: int, order: str = "alternate") -> list[str]:
    """Arm execution order. "alternate" counterbalances position so that
    neither arm is always the one that benefits from a warm cache."""
    if order == "fixed":
        return [ARM_A, ARM_B] * repeats
    sequence = []
    for i in range(repeats):
        sequence += [ARM_A, ARM_B] if i % 2 == 0 else [ARM_B, ARM_A]
    return sequence


def classify_cache_confound(usage: dict, cooldown_s: int, ttl_s: int = EPHEMERAL_TTL_SECONDS) -> str:
    """How much prompt caching could have skewed this measurement.

    "unknown" is used when the CLI reported nothing -- absence of a figure is
    not evidence that nothing was cached.
    """
    if not usage or "cache_read_input_tokens" not in usage:
        return "unknown"
    if (usage.get("cache_read_input_tokens") or 0) > 0:
        return "possible"
    return "mitigated_by_cooldown" if cooldown_s >= ttl_s else "possible"


def sha256_of_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _capture(command: list[str], cwd: Optional[str] = None) -> str:
    try:
        proc = subprocess.run(command, cwd=cwd, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() else "unknown"


def collect_env(repo_root: str) -> dict:
    return {
        "claude_version": _capture(["claude", "--version"]),
        "git_head": _capture(["git", "rev-parse", "HEAD"], cwd=repo_root),
        "git_branch": _capture(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_root),
        "python_version": sys.version.split()[0],
        "kernel": _capture(["uname", "-r"]),
        "anthropic_model_env": os.environ.get("ANTHROPIC_MODEL", "unset"),
        "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }


def add_worktree(repo_root: str, target: str, ref: str) -> None:
    """Create a detached worktree. Never removes or resets anything."""
    proc = subprocess.run(
        ["git", "worktree", "add", "--detach", target, ref],
        cwd=repo_root, capture_output=True, text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git worktree add failed: {proc.stderr.strip()}")


def remove_worktree(repo_root: str, target: str) -> str:
    """Remove a worktree this module created. Refuses anything outside the
    temp directory, and never passes --force: a worktree with unexpected
    contents is a thing to look at, not to delete."""
    real = os.path.realpath(target)
    if TEMP_PREFIX not in real:
        return f"skipped (not an agent-flow temp worktree): {target}"
    proc = subprocess.run(
        ["git", "worktree", "remove", target],
        cwd=repo_root, capture_output=True, text=True,
    )
    if proc.returncode != 0:
        return (f"手動で確認してください（自動削除しません）: {target}\n"
                f"  git worktree remove {target}\n  理由: {proc.stderr.strip()}")
    return f"removed: {target}"


CAVEATS = f"""## 指標の定義に関する注意

- **`uncached_equivalent_input_tokens` は課金トークン数ではありません。**
  {metrics_mod.UNCACHED_EQUIVALENT_NOTE}

## 測定上の注意（補正していない事項）

- **prompt cache**: Anthropicのcacheにより、同一prefixを後から実行した側が安くなる場合があります。
  本ハーネスは順序のcounterbalanceとcooldownで緩和していますが、**除去はできません**。
  各測定行の `cache_confound` 列を確認してください（`unknown` は「CLIが報告しなかった」であり、
  「キャッシュされなかった」ではありません）。
- **cooldownは保証ではない**: 既定330秒は5分TTLを前提とした緩和です。1時間TTLが使われていた場合、
  この待機では冷えません。
- **`input_tokens` 単体の比較は誤り**: この値はキャッシュされなかった残りだけです。
  総プロンプト量は `uncached_equivalent_input_tokens`（input + cache_creation + cache_read）を、
  実支払額は `total_cost_usd` を参照してください。
- **制御できない要因**: サーバ側のキャッシュ状態、アカウントのレート制限による所要時間の変動、
  実行マシンの負荷。これらは補正せず、限界として記載します。
- **fallbackしたrunはA/Bどちらでもない**: `fast_path_fallback=true` の行はハイブリッドです。
  cleanな比較から除外して別途確認してください。
"""


HEADLINE_FIELDS = (
    "total_cost_usd", "input_tokens", "output_tokens",
    "cache_read_input_tokens", "cache_creation_input_tokens",
    "uncached_equivalent_input_tokens", "ai_invocation_total",
    "elapsed_seconds", "human_intervention_count", "task_result",
    "tests_passed", "tests_failed",
)


def render_comparison(rows: list[dict], *, env: dict, request_sha: str, config_diff: list[str]) -> str:
    lines = ["# A/B比較結果", "", "## 実行条件", "",
             f"- Request Packet SHA-256: `{request_sha}`",
             f"- config差分（これ以外は同一）: `{config_diff}`",
             f"- 指定model: `{env.get('requested_model')}`",
             f"- claude CLI: `{env.get('claude_version')}`",
             f"- baseline HEAD: `{env.get('git_head')}`",
             f"- python: `{env.get('python_version')}`", ""]

    lines += ["## 主要指標", "",
              f"> {metrics_mod.UNCACHED_EQUIVALENT_NOTE}", ""]
    if rows:
        header = ["指標"] + [f"{r.get('arm')} (pos{r.get('position')})" for r in rows]
        lines.append("| " + " | ".join(header) + " |")
        lines.append("|" + "---|" * len(header))
        label_map = {
            "total_cost_usd": "total cost USD（実課金）",
            "input_tokens": "input tokens（非キャッシュ分のみ）",
            "output_tokens": "output tokens",
            "cache_read_input_tokens": "cache read tokens",
            "cache_creation_input_tokens": "cache creation tokens",
            "uncached_equivalent_input_tokens": "uncached equivalent input（派生指標・非課金）",
            "ai_invocation_total": "AI invocation count",
            "elapsed_seconds": "elapsed seconds",
            "human_intervention_count": "human intervention count",
            "task_result": "task result",
            "tests_passed": "tests passed",
            "tests_failed": "tests failed",
        }
        for field in HEADLINE_FIELDS:
            cells = [str(r.get(field, metrics_mod.UNKNOWN)) for r in rows]
            lines.append(f"| {label_map[field]} | " + " | ".join(cells) + " |")
        lines += ["", "使用model（CLIが実際に課金した内訳）:"]
        for row in rows:
            lines.append(f"- {row.get('arm')}: `{row.get('models_used', metrics_mod.UNKNOWN)}`")

    lines += ["", "## 全測定値", ""]
    if rows:
        columns = ["arm", "position", "exit_code", "cache_confound", "cooldown_s"] + list(metrics_mod.FIELDS)
        lines.append("| " + " | ".join(columns) + " |")
        lines.append("|" + "---|" * len(columns))
        for row in rows:
            lines.append("| " + " | ".join(str(row.get(c, metrics_mod.UNKNOWN)) for c in columns) + " |")
    else:
        lines.append("(測定行なし)")
    lines += ["", CAVEATS]
    return "\n".join(lines)


def run_experiment(
    *,
    baseline_repo: str,
    request_file: str,
    out_dir: str,
    repeats: int = 1,
    order: str = "alternate",
    cooldown_seconds: int = DEFAULT_COOLDOWN_SECONDS,
    model: Optional[str] = DEFAULT_MODEL,
    agent_flow_bin: Optional[str] = None,
    cleanup: bool = False,
    dry_run: bool = False,
    printer=print,
) -> str:
    """Execute the experiment and return the output directory path.

    With dry_run=True nothing is launched: worktrees and configs are prepared
    and the exact commands are printed, so the plan can be reviewed before any
    billable call happens.
    """
    problems = preconditions(baseline_repo)
    if problems:
        raise SystemExit("A/B実験を開始できません:\n" + "\n".join(problems))

    agent_flow_bin = agent_flow_bin or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "agent-flow")
    base_config_path = os.path.join(baseline_repo, ".agent-flow.json")
    base_config = {}
    if os.path.exists(base_config_path):
        with open(base_config_path, encoding="utf-8") as f:
            base_config = json.load(f)

    config_a, config_b = build_arm_config(base_config, ARM_A), build_arm_config(base_config, ARM_B)
    diff = config_key_diff(config_a, config_b)
    if diff != ["workflow.fast_path"]:
        raise SystemExit(
            "A/Bのconfig差分が workflow.fast_path 以外にも存在します。条件が揃わないため中止します:\n"
            f"  {diff}"
        )

    session_dir = os.path.join(out_dir, time.strftime("ab_%Y-%m-%d_%H%M%S"))
    os.makedirs(session_dir, exist_ok=True)
    shutil.copy2(request_file, os.path.join(session_dir, "request.md"))
    request_sha = sha256_of_file(request_file)
    env = collect_env(baseline_repo)
    env["requested_model"] = model or "CLI default (not pinned)"
    env_path = os.path.join(session_dir, "env.json")
    with open(env_path, "w", encoding="utf-8") as f:
        json.dump({**env, "request_sha256": request_sha, "config_diff": diff,
                   "cooldown_seconds": cooldown_seconds, "order": order, "repeats": repeats},
                  f, ensure_ascii=False, indent=2, sort_keys=True)

    head = gitutil.head(baseline_repo)
    workspace = tempfile.mkdtemp(prefix=TEMP_PREFIX)
    sequence = plan_order(repeats, order)
    rows: list[dict] = []
    cleanup_notes: list[str] = []

    try:
        for position, arm in enumerate(sequence, start=1):
            worktree = os.path.join(workspace, f"arm_{arm}_{position}")
            add_worktree(baseline_repo, worktree, head)
            config = config_a if arm == ARM_A else config_b
            with open(os.path.join(worktree, ".agent-flow.json"), "w", encoding="utf-8") as f:
                json.dump(config, f, ensure_ascii=False, indent=2, sort_keys=True)
            local_request = os.path.join(worktree, "ab_request.md")
            shutil.copy2(request_file, local_request)

            command = [sys.executable, agent_flow_bin, "run", "--file", "ab_request.md",
                       "--claude", "--auto"]
            if model:
                command += ["--model", model]

            printer(f"[{position}/{len(sequence)}] arm={arm} worktree={worktree}")
            printer("  $ " + " ".join(command))
            if dry_run:
                rows.append({"arm": arm, "position": position, "exit_code": "dry_run",
                             "cache_confound": "unknown", "cooldown_s": cooldown_seconds,
                             "worktree": worktree})
                continue

            if position > 1 and cooldown_seconds > 0:
                printer(f"  cooldown {cooldown_seconds}s ...")
                time.sleep(cooldown_seconds)

            proc = subprocess.run(command, cwd=worktree, capture_output=True, text=True)
            with open(os.path.join(session_dir, f"arm_{arm}_{position}.log"), "w", encoding="utf-8") as f:
                f.write(proc.stdout + "\n--- stderr ---\n" + proc.stderr)

            run_id = None
            pointer = os.path.join(worktree, "docs", "agent_runs", ".current_run")
            if os.path.exists(pointer):
                with open(pointer, encoding="utf-8") as f:
                    run_id = f.read().strip()

            row: dict = {"arm": arm, "position": position, "exit_code": proc.returncode,
                         "cooldown_s": cooldown_seconds if position > 1 else 0,
                         "worktree": worktree, "run_id": run_id or metrics_mod.UNKNOWN}
            if run_id:
                measured = metrics_mod.collect_run(worktree, run_id)
                row.update(measured.values)
                usages = metrics_mod.scan_invoke_logs(worktree, run_id)
                merged_usage: dict = {}
                for record in usages:
                    for key in metrics_mod.TOKEN_FIELDS:
                        if key in record:
                            merged_usage[key] = merged_usage.get(key, 0) + record[key]
                row["cache_confound"] = classify_cache_confound(
                    merged_usage, row["cooldown_s"])
                src = os.path.join(worktree, "docs", "agent_runs", run_id)
                if os.path.isdir(src):
                    shutil.copytree(src, os.path.join(session_dir, f"run_{arm}_{position}"), dirs_exist_ok=True)
            else:
                row["cache_confound"] = "unknown"
            rows.append(row)

        # Record what was actually billed, not just what was asked for.
        observed = sorted({m for row in rows for m in str(row.get("models_used", "")).split(",") if m and m != metrics_mod.UNKNOWN})
        if observed:
            with open(env_path, encoding="utf-8") as f:
                stored = json.load(f)
            stored["models_actually_used"] = observed
            with open(env_path, "w", encoding="utf-8") as f:
                json.dump(stored, f, ensure_ascii=False, indent=2, sort_keys=True)
            env["models_actually_used"] = observed

        with open(os.path.join(session_dir, "runs.jsonl"), "w", encoding="utf-8") as f:
            for row in rows:
                f.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
        with open(os.path.join(session_dir, "comparison.md"), "w", encoding="utf-8") as f:
            f.write(render_comparison(rows, env=env, request_sha=request_sha, config_diff=diff))
    finally:
        if cleanup:
            for position, arm in enumerate(sequence, start=1):
                cleanup_notes.append(remove_worktree(baseline_repo, os.path.join(workspace, f"arm_{arm}_{position}")))
            for note in cleanup_notes:
                printer(note)
        else:
            printer(f"worktreeを残しています（確認後に手動削除してください）: {workspace}")

    return session_dir
