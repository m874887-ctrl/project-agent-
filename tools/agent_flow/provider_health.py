"""Provider Health preflight (v1.3) -- "the CLI exists, but can it
actually run?".

Motivation: a real dogfood run lost a full task to a provider that
passed every existing check. `codex` was on PATH, `codex --version`
worked, routing happily sent LOW/MEDIUM work to it -- and every actual
call died with an HTTP 400 because the *host's* `~/.codex/config.toml`
pinned a `model` the installed codex-cli could not use. Nothing in
agent-flow noticed until the call failed deep inside the run.

This module classifies a provider into one of four states, using only
safe, read-only, non-AI evidence:

    UNAVAILABLE   the CLI is not installed / not on PATH at all.
    MISCONFIGURED the CLI is present but demonstrably broken right now
                  (its own `--version` fails, or its config file exists
                  and cannot be parsed). Definitive, and it is the
                  provider's *local* setup that is wrong.
    UNKNOWN       the CLI is present and every local check passes, but
                  nothing here can prove a real call would succeed.
                  This is the normal, healthy-looking state.
    AVAILABLE     reserved for evidence that a real call actually
                  worked. **No static probe in this module ever returns
                  it** -- see the "why AVAILABLE is unreachable" note
                  below.

Why AVAILABLE is unreachable from static checks
-----------------------------------------------
Whether a given model name is usable is decided by the provider's
*server*, not by anything on this machine: the pinned model may not
exist, may be gated to another account/tier, or may have been retired
since the CLI shipped. A local file saying `model = "x"` is a
statement of intent, not proof of capability. Claiming AVAILABLE from
that would be exactly the guess that caused the original incident, so
this module refuses to: the best a purely static preflight can honestly
report is UNKNOWN ("nothing is visibly wrong"). Proving AVAILABLE would
require a real model call, which this module is explicitly forbidden to
make (no `codex exec`, no probe prompts, no AI invocation of any kind).

The pinned model name is still *reported* -- as an advisory naming the
first thing to check when calls start failing -- because surfacing it
is useful even though validating it is impossible. This module never
edits a config file, never changes a model, and never upgrades a CLI;
every remedy it knows about is printed as a suggestion for a human.

Routing safety (see resource_rebalance.rebalance's `health` parameter):
health is consulted only to *suppress* an opportunistic reroute toward
a provider that is definitively broken. It never creates a reroute,
never overrides a risk-based routing decision, and UNKNOWN never counts
as broken -- "unproven" must not behave like "failed".
"""
from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass, field
from typing import Callable, Optional

try:  # Python 3.11+; absent on older interpreters (then TOML is simply not parsed)
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - depends on interpreter version
    tomllib = None

AVAILABLE = "AVAILABLE"
MISCONFIGURED = "MISCONFIGURED"
UNAVAILABLE = "UNAVAILABLE"
UNKNOWN = "UNKNOWN"

# Only these two are definitive enough to change any routing behavior.
# UNKNOWN deliberately is not: an unproven provider is not a failed one.
BLOCKING_STATUSES = (UNAVAILABLE, MISCONFIGURED)

VERSION_PROBE_TIMEOUT_SECONDS = 3.0


@dataclass(frozen=True)
class ProviderHealth:
    provider: str
    status: str  # AVAILABLE | MISCONFIGURED | UNAVAILABLE | UNKNOWN
    reason: str
    cli_path: Optional[str] = None
    cli_version: Optional[str] = None
    configured_model: Optional[str] = None  # pinned in the provider's own config, unverifiable here
    config_path: Optional[str] = None
    # Human-actionable suggestions only -- nothing here is ever applied
    # automatically (no config edits, no model changes, no CLI upgrades).
    advisories: list = field(default_factory=list)

    @property
    def blocks_opportunistic_routing(self) -> bool:
        """True only for definitively broken providers. Used to suppress a
        reset-pressure reroute *toward* this provider; never to create one,
        and never consulted for a risk-based (LOW/HIGH) routing decision."""
        return self.status in BLOCKING_STATUSES

    def to_dict(self) -> dict:
        return {
            "provider": self.provider, "status": self.status, "reason": self.reason,
            "cli_path": self.cli_path, "cli_version": self.cli_version,
            "configured_model": self.configured_model, "config_path": self.config_path,
            "advisories": list(self.advisories),
        }


def _default_version_probe(argv: list) -> tuple:
    """Returns (exit_code, first_output_line). Raises OSError/TimeoutExpired
    on failure -- callers treat that as "the CLI is present but broken"."""
    proc = subprocess.run(
        argv, capture_output=True, text=True, errors="replace",
        timeout=VERSION_PROBE_TIMEOUT_SECONDS,
    )
    text = (proc.stdout or proc.stderr or "").strip()
    return proc.returncode, (text.splitlines()[0] if text else "")


def codex_config_path(*, codex_home: Optional[str] = None) -> str:
    """Path codex-cli reads its own settings from. Honors CODEX_HOME the
    same way codex-cli does; this module only ever *reads* this file."""
    home = codex_home or os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")
    return os.path.join(home, "config.toml")


def check_codex_health(
    *,
    which: Optional[Callable] = None,
    version_probe: Optional[Callable] = None,
    codex_home: Optional[str] = None,
) -> ProviderHealth:
    """Read-only classification of the local codex-cli setup. Every seam
    (PATH lookup, version probe, config location) is injectable so tests
    cover each branch deterministically without touching the real host."""
    which = which or shutil.which
    version_probe = version_probe or _default_version_probe

    cli_path = which("codex")
    if not cli_path:
        return ProviderHealth(
            provider="codex", status=UNAVAILABLE,
            reason="`codex` CLIがPATH上に見つかりません",
            advisories=["codex-cliをインストールするか、PATHを確認してください（agent-flowは自動インストールしません）。"],
        )

    try:
        exit_code, version_text = version_probe(["codex", "--version"])
    except Exception as exc:  # OSError / TimeoutExpired / anything the probe raises
        return ProviderHealth(
            provider="codex", status=MISCONFIGURED, cli_path=cli_path,
            reason=f"`codex --version`の実行に失敗しました: {exc}",
            advisories=["codex-cliのインストールが壊れている可能性があります。手動で `codex --version` を確認してください。"],
        )
    if exit_code != 0:
        return ProviderHealth(
            provider="codex", status=MISCONFIGURED, cli_path=cli_path,
            reason=f"`codex --version`がexit_code={exit_code}を返しました（CLIは存在しますが正常に動作していません）",
            advisories=["codex-cliの再インストール／アップグレードを検討してください（agent-flowは自動で変更しません）。"],
        )

    config_path = codex_config_path(codex_home=codex_home)
    configured_model = None
    if os.path.exists(config_path):
        if tomllib is None:
            return ProviderHealth(
                provider="codex", status=UNKNOWN, cli_path=cli_path, cli_version=version_text,
                config_path=config_path,
                reason="config.tomlは存在しますが、この実行環境のPythonにtomllibがないため解析していません",
            )
        try:
            with open(config_path, "rb") as f:
                parsed = tomllib.load(f)
        except (OSError, tomllib.TOMLDecodeError) as exc:
            return ProviderHealth(
                provider="codex", status=MISCONFIGURED, cli_path=cli_path, cli_version=version_text,
                config_path=config_path,
                reason=f"codexのconfig.tomlを読み込めません（構文エラー等）: {exc}",
                advisories=[f"{config_path} のTOML構文を修正してください（agent-flowは設定を書き換えません）。"],
            )
        model_value = parsed.get("model")
        if isinstance(model_value, str) and model_value.strip():
            configured_model = model_value.strip()

    advisories = []
    if configured_model:
        # The historical incident in one line: a pinned model that this
        # CLI/account cannot actually use fails only at call time, with an
        # HTTP 400. Naming it here is the useful half; validating it is
        # impossible without a real model call, so we do not pretend to.
        advisories.append(
            f"config.tomlはmodel={configured_model!r}を指定していますが、"
            f"そのmodelがserver側で実際に利用可能かはstatic checkでは検証できません。"
            f"codex呼び出しがHTTP 400等で失敗する場合、まずこの設定を確認してください。"
        )
        reason = (
            f"CLIは正常（version={version_text or '不明'}）。ただしmodel={configured_model!r}が"
            f"実際に使用可能かはAI呼び出しなしでは確認できないため、AVAILABLEとは断定しません"
        )
    else:
        reason = (
            f"CLIは正常（version={version_text or '不明'}）。config.tomlでmodelは固定されていません。"
            f"実際の呼び出し成否はAI呼び出しなしでは確認できないため、AVAILABLEとは断定しません"
        )

    return ProviderHealth(
        provider="codex", status=UNKNOWN, cli_path=cli_path, cli_version=version_text,
        configured_model=configured_model, config_path=config_path if os.path.exists(config_path) else None,
        reason=reason, advisories=advisories,
    )


def check_claude_health(
    *, which: Optional[Callable] = None, version_probe: Optional[Callable] = None,
) -> ProviderHealth:
    """Same discipline as check_codex_health, minus the config-file check
    (the Claude CLI keeps no equivalent local model pin that agent-flow
    reads). Never returns AVAILABLE for the same reason."""
    which = which or shutil.which
    version_probe = version_probe or _default_version_probe

    cli_path = which("claude")
    if not cli_path:
        return ProviderHealth(
            provider="claude", status=UNAVAILABLE,
            reason="`claude` CLIがPATH上に見つかりません",
            advisories=["Claude Code CLIをインストールするか、PATHを確認してください。"],
        )
    try:
        exit_code, version_text = version_probe(["claude", "--version"])
    except Exception as exc:
        return ProviderHealth(
            provider="claude", status=MISCONFIGURED, cli_path=cli_path,
            reason=f"`claude --version`の実行に失敗しました: {exc}",
            advisories=["Claude Code CLIのインストール状態を確認してください。"],
        )
    if exit_code != 0:
        return ProviderHealth(
            provider="claude", status=MISCONFIGURED, cli_path=cli_path,
            reason=f"`claude --version`がexit_code={exit_code}を返しました",
            advisories=["Claude Code CLIの再インストール／アップグレードを検討してください。"],
        )
    return ProviderHealth(
        provider="claude", status=UNKNOWN, cli_path=cli_path, cli_version=version_text,
        reason=f"CLIは正常（version={version_text or '不明'}）。実際の呼び出し成否は事前には確認できません",
    )


def check_health(provider: str, **kwargs) -> ProviderHealth:
    if provider == "codex":
        return check_codex_health(**kwargs)
    if provider == "claude":
        return check_claude_health(**{k: v for k, v in kwargs.items() if k != "codex_home"})
    return ProviderHealth(provider=provider, status=UNKNOWN, reason="health checkに対応していないproviderです")


_CACHE: dict = {}


def health_map(*, refresh: bool = False) -> dict:
    """{provider: ProviderHealth} for both providers, memoized per process.

    Memoized because a single agent-flow command can consult health more
    than once (mode selection, then provider selection) and each check
    spawns a `--version` subprocess; the host's CLI setup cannot
    meaningfully change mid-command. Tests call reset_cache()."""
    global _CACHE
    if refresh or not _CACHE:
        _CACHE = {"claude": check_claude_health(), "codex": check_codex_health()}
    return _CACHE


def reset_cache() -> None:
    global _CACHE
    _CACHE = {}
