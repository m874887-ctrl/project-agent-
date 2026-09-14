"""Read-only environment diagnostics (v0.9 `agent-flow doctor`).

Built for the "fresh machine, tomorrow, real dogfooding" scenario: the
very first command a new user on a new PC should run before touching
anything else. Every check here is read-only --

  - version/`--which`-style probes of external tools (git/python/node/
    npm/ripgrep/claude/codex): never installs, never modifies PATH or
    any config.
  - the *configured* local/remote runtime is only ever probed via the
    same read-only checks runtime_adapter.py's own adapters already use
    for is_available() (a PATH lookup for local_llm, a short TCP
    connect for remote) -- this module never executes a configured
    local LLM command and never sends anything to a remote worker.
  - GPU information is collected purely as reference metadata (best-
    effort `nvidia-smi`, ignored entirely if absent) -- nothing in this
    module or elsewhere in agent-flow branches its behavior on a
    specific GPU vendor/model. A CPU-only machine, a non-NVIDIA GPU, or
    no GPU at all are all fully supported, unremarkable states.

Never calls claude_adapter/codex_adapter (only checks whether their
underlying CLIs exist on PATH -- it never invokes them with a prompt).
"""
from __future__ import annotations

import os
import platform
import shlex
import shutil
import subprocess
import sys
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Optional

from . import config as config_mod, human_labels, provider_health, resource_rebalance, run_time, runstore, runtime_adapter

UNKNOWN = "unknown"
CHECK_TIMEOUT_SECONDS = 3.0


@dataclass
class CheckResult:
    category: str
    name: str
    found: bool
    detail: str = UNKNOWN
    notes: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"category": self.category, "name": self.name, "found": self.found,
                "detail": self.detail, "notes": list(self.notes)}


@dataclass
class DoctorReport:
    checks: list

    def to_dict(self) -> dict:
        return {"checks": [c.to_dict() for c in self.checks]}

    def any_critical_missing(self) -> bool:
        """git and python are the only two this tool cannot function
        without at all; everything else (node/npm/ripgrep/claude/codex/
        local runtime) is legitimately optional depending on what a
        given run actually needs."""
        critical = {"git", "python"}
        found_names = {c.name for c in self.checks if c.found}
        return not critical.issubset(found_names)


def _probe_version(name: str, argv: list, *, category: str) -> CheckResult:
    exe = shutil.which(argv[0])
    if not exe:
        return CheckResult(category=category, name=name, found=False, detail=UNKNOWN,
                            notes=["PATH上に見つかりません"])
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, errors="replace", timeout=CHECK_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return CheckResult(category=category, name=name, found=True, detail=UNKNOWN,
                            notes=[f"path={exe}", f"バージョン確認に失敗しました: {exc}"])
    text_out = (proc.stdout or proc.stderr or "").strip()
    detail = text_out.splitlines()[0] if text_out else UNKNOWN
    notes = [f"path={exe}"]
    if proc.returncode != 0:
        notes.append(f"--versionがexit_code={proc.returncode}を返しました（バイナリ自体は見つかっています）")
    return CheckResult(category=category, name=name, found=True, detail=detail, notes=notes)


def probe_gpu_reference_info() -> CheckResult:
    """Best-effort, NVIDIA-only, reference metadata. Absence of
    nvidia-smi (non-NVIDIA GPU, CPU-only machine, or just not
    installed) is not an error and is never used to change any
    behavior -- see the module docstring."""
    exe = shutil.which("nvidia-smi")
    if not exe:
        return CheckResult(
            category="hardware_reference", name="gpu", found=False, detail=UNKNOWN,
            notes=["nvidia-smiが見つかりません（非NVIDIA環境／未インストールの可能性）。",
                   "参考metadataが取れないだけで、diagnosisにも動作にも影響しません。"],
        )
    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"],
            capture_output=True, text=True, errors="replace", timeout=CHECK_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return CheckResult(category="hardware_reference", name="gpu", found=True, detail=UNKNOWN,
                            notes=[f"nvidia-smiの実行に失敗しました: {exc}"])
    text_out = proc.stdout.strip()
    detail = text_out.splitlines()[0] if text_out else UNKNOWN
    return CheckResult(
        category="hardware_reference", name="gpu", found=True, detail=detail,
        notes=["参考metadataのみ。agent-flowはこの値でロジックを分岐しません（特定GPUへの依存なし）。"],
    )


def check_local_runtime(config: dict) -> list:
    rt = runtime_adapter.load_runtime_config(config)
    active_tiers = set(rt["enhancement_chain"])
    results = []

    llm_command = rt["local_llm"]["command"]
    if not llm_command:
        results.append(CheckResult(
            category="local_runtime", name="local_preprocessor.local_llm", found=False, detail="未設定",
            notes=["これは正常な既定状態です。preprocess-logはdeterministic-onlyで完全に動作します。"],
        ))
    else:
        adapter = runtime_adapter.LocalLlmRuntimeAdapter(
            command=llm_command, hardware=rt["local_llm"]["hardware"],
            timeout_default=rt["local_llm"]["timeout_seconds"],
            max_output_chars=rt["local_llm"]["max_output_chars"],
        )
        available = adapter.is_available()  # PATH lookup only -- never executes the command
        hw = adapter.describe()
        results.append(CheckResult(
            category="local_runtime", name="local_preprocessor.local_llm", found=available, detail=llm_command,
            notes=[
                "enhancement_chainに含まれています" if "local_llm" in active_tiers
                else "enhancement_chainに含まれていません（設定のみで未使用）",
                f"hardware(参考metadata): kind={hw.kind} vram_gb={hw.vram_gb} label={hw.label or UNKNOWN}",
            ],
        ))

    host, port = rt["remote"]["host"], rt["remote"]["port"]
    if not host or not port:
        results.append(CheckResult(
            category="local_runtime", name="local_preprocessor.remote", found=False, detail="未設定",
            notes=["これは正常な既定状態です。"],
        ))
    else:
        adapter = runtime_adapter.RemoteRuntimeAdapter(host=host, port=port, hardware=rt["remote"]["hardware"])
        available = adapter.is_available()  # short read-only TCP connect probe only
        results.append(CheckResult(
            category="local_runtime", name="local_preprocessor.remote", found=available, detail=f"{host}:{port}",
            notes=[
                "enhancement_chainに含まれています" if "remote" in active_tiers
                else "enhancement_chainに含まれていません（設定のみで未使用）",
                "TCP接続確認のみ（wireプロトコルは未実装、run()は常にnot_implementedを返します）。",
            ],
        ))
    return results


def check_configured_commands(config: dict) -> list:
    results = []
    for key in ("test", "start", "build", "lint"):
        cmd = (config.get("commands", {}) or {}).get(key)
        if not cmd:
            results.append(CheckResult(category="commands", name=f"commands.{key}", found=False, detail="未設定"))
            continue
        try:
            argv = shlex.split(cmd)
        except ValueError:
            results.append(CheckResult(category="commands", name=f"commands.{key}", found=False, detail=cmd,
                                        notes=["シェル引数として解析できません"]))
            continue
        exe = shutil.which(argv[0]) if argv else None
        results.append(CheckResult(
            category="commands", name=f"commands.{key}", found=bool(exe), detail=cmd,
            notes=[f"実行可能ファイル: {exe or '見つかりません'}", "このコマンド自体は実行していません（解決可否のみ確認）"],
        ))
    return results


def check_resource_state(repo_root: str, config: dict) -> list:
    """v1 Reset-Aware Resource Rebalance: minimal read-only visibility,
    shared with `status` (see cli._print_resource_state) -- reports
    configured capacity_hint/reset_at and the derived reset pressure per
    provider, plus session-level active-time state if a long-run session
    is in progress. `found=True` here means "informational, nothing
    missing" -- these checks never fail doctor, they only report state."""
    results = []
    healths = provider_health.health_map()
    for provider in ("claude", "codex"):
        health = healths.get(provider)
        if health is not None:
            # v1.3 Provider Health preflight: "the CLI exists" is not the
            # same question as "a call would work". found=False marks a
            # definitively broken provider so it stands out in the report;
            # UNKNOWN (nothing visibly wrong, unprovable without a real
            # call) is reported as found -- see provider_health.py.
            results.append(CheckResult(
                category="resource", name=f"health.{provider}",
                found=not health.blocks_opportunistic_routing,
                detail=f"{human_labels.label_provider_health(health.status)} ({health.reason})",
                notes=([f"CLI: {health.cli_path or '未検出'} version={health.cli_version or '不明'}"]
                       + ([f"configured model: {health.configured_model} ({health.config_path})"]
                          if health.configured_model else [])
                       + list(health.advisories)),
            ))
        pressure = resource_rebalance.reset_pressure(config, provider)
        schedule = config_mod.reset_schedule_config(config, provider)
        notes = [f"reset_at: {pressure.reset_at or '未設定'}", pressure.reason]
        if schedule:
            notes.append(
                f"reset_schedule: weekly {schedule.get('weekday')} {schedule.get('time')} {schedule.get('timezone')}"
                f" (latest_reset: {pressure.latest_reset or '不明'})"
            )
            notes.append(f"capacity source: {human_labels.label_resource_source(pressure.source)} (updated_at: {pressure.updated_at or '未設定'})")
            detail = f"capacity_hint={pressure.capacity_hint} reset_pressure={human_labels.label_pressure(pressure.pressure)} [schedule]"
        else:
            updated_at = config_mod.provider_resource_updated_at(config, provider)
            source = config_mod.provider_resource_source(config, provider)
            stale = config_mod.is_resource_state_stale(config, provider)
            if updated_at:
                notes.append(f"updated_at: {updated_at} (source: {human_labels.label_resource_source(source)})")
            if stale is True:
                notes.append(
                    "⚠ resource stateが古くなっています（12時間以上未更新）。agent-flow resource set で更新するか、"
                    "agent-flow resource schedule set でreset scheduleを登録してください。"
                )
            elif stale is None and pressure.capacity_hint not in ("unknown",):
                notes.append("updated_atが記録されていません。agent-flow resource set コマンドで設定すると鮮度が追跡されます。")
            detail = f"capacity_hint={pressure.capacity_hint} reset_pressure={human_labels.label_pressure(pressure.pressure)}"
            if stale is True:
                detail += " [STALE]"
        results.append(CheckResult(
            category="resource", name=f"provider.{provider}", found=True,
            detail=detail, notes=notes,
        ))
    session_raw = runstore.load_session_time_control(repo_root)
    if session_raw:
        rt = run_time.RunTimeState.from_dict(session_raw)
        remaining = rt.remaining_active_budget_seconds_after_reserve()
        detail = human_labels.label_run_state(rt.state)
        if remaining is not None:
            detail += f" (残りactive budget 約{round(remaining / 60)}分)"
        if rt.hard_deadline_at:
            detail += f" hard_deadline_at={rt.hard_deadline_at}"
        results.append(CheckResult(category="resource", name="session state", found=True, detail=detail))
    else:
        results.append(CheckResult(category="resource", name="session state", found=True, detail="未開始（unbounded）"))
    return results


def run_doctor(repo_root: str, *, git_error: Optional[str] = None) -> DoctorReport:
    """`repo_root` is the directory doctor should treat as the project
    root for config/commands checks. `git_error` (from the caller's own
    attempt to resolve a real git toplevel, e.g. gitutil.toplevel()) is
    optional: when given, doctor still runs every other check using
    `repo_root` as a best-effort fallback (normally os.getcwd()) instead
    of refusing to run at all -- doctor's whole purpose is telling a
    fresh user what's missing, and "not inside a git repository yet" is
    exactly the kind of thing it should report, not choke on. Every
    other agent-flow subcommand still requires a real git repository;
    this fallback is doctor-only."""
    checks = [
        _probe_version("git", ["git", "--version"], category="vcs"),
    ]
    if git_error is not None:
        checks.append(CheckResult(
            category="vcs", name="git repository (cwd)", found=False, detail="not a git repository",
            notes=[
                git_error,
                "以降の.agent-flow.json/commands等の確認は、暫定的にこのディレクトリ自体を"
                "repo_rootとして行っています（正式なgitリポジトリではないため不正確な可能性があります）。",
            ],
        ))
    else:
        checks.append(CheckResult(category="vcs", name="git repository (cwd)", found=True, detail=repo_root))
    checks += [
        CheckResult(category="runtime", name="python", found=True,
                    detail=f"{platform.python_version()} ({sys.executable})"),
        _probe_version("node", ["node", "--version"], category="runtime"),
        _probe_version("npm", ["npm", "--version"], category="runtime"),
        _probe_version("ripgrep", ["rg", "--version"], category="tooling"),
        _probe_version("claude", ["claude", "--version"], category="ai_cli"),
        _probe_version("codex", ["codex", "--version"], category="ai_cli"),
    ]

    try:
        config = config_mod.load_config(repo_root)
        has_override = os.path.exists(os.path.join(repo_root, config_mod.CONFIG_FILENAME))
        checks.append(CheckResult(
            category="config", name=".agent-flow.json", found=has_override,
            detail="読み込み成功" if has_override else "未配置（既定値を使用、これは正常です）",
        ))
    except ValueError as exc:
        config = deepcopy(config_mod.DEFAULT_CONFIG)
        checks.append(CheckResult(
            category="config", name=".agent-flow.json", found=False, detail=str(exc),
            notes=["既定値へは自動フォールバックしていません。まずこのJSON構文エラーを修正してください。"],
        ))

    checks.extend(check_local_runtime(config))
    checks.append(probe_gpu_reference_info())
    checks.extend(check_configured_commands(config))
    checks.extend(check_resource_state(repo_root, config))
    return DoctorReport(checks=checks)


def format_report(report: DoctorReport) -> str:
    lines = []
    last_category: Optional[str] = None
    for c in report.checks:
        if c.category != last_category:
            lines.append(f"-- {c.category} --")
            last_category = c.category
        mark = "OK" if c.found else "--"
        lines.append(f"[{mark}] {c.name}: {c.detail}")
        for note in c.notes:
            lines.append(f"      {note}")
    if report.any_critical_missing():
        lines.append("")
        lines.append("[警告] git または python が見つかりません。agent-flowはこれらなしでは動作できません。")
    not_a_repo = any(c.name == "git repository (cwd)" and not c.found for c in report.checks)
    if not_a_repo:
        lines.append("")
        lines.append(
            "[警告] 現在のディレクトリはgitリポジトリではありません。doctor以外のほとんどの"
            "agent-flowコマンド（new/plan/implement/qa/report等）はgitリポジトリの中でのみ動作します。"
        )
    return "\n".join(lines)
