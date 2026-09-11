"""Runtime abstraction for the Optional Local Preprocessor (v0.8.5).

Boundary: LocalPreprocessor -> RuntimeAdapter -> local/remote implementation.
This module defines only the RuntimeAdapter side of that boundary --
hardware-agnostic, swappable, and honest about what is and isn't actually
implemented tonight.

Explicitly NOT built here (deferred, see docs/AGENT_FLOW.md): a custom
cluster, a job queue, distributed inference, GPU-specific code, or a
large remote-execution framework. This is a single configurable
local-command boundary (LocalLlmRuntimeAdapter) and a single configurable
host:port boundary (RemoteRuntimeAdapter, interface/probe only -- no wire
protocol is implemented).

Hardware is described by HardwareProfile, pure data supplied by config or
a runtime's own self-report -- nothing in this module's *logic* branches
on a specific GPU model. RTX3070 8GB is used only as an example/reference/
test hardware profile in docs and tests, never as a code condition (grep
this file: it does not appear here).

Never calls any Sonnet/Opus/Haiku/Codex adapter -- this module has no
import of claude_adapter/codex_adapter and no relationship to them.
"""
from __future__ import annotations

import shlex
import shutil
import socket
import subprocess
import time
from dataclasses import dataclass, field
from typing import Optional, Protocol

UNKNOWN = "unknown"

TIER_DETERMINISTIC = "deterministic"
TIER_LOCAL_LLM = "local_llm"
TIER_REMOTE = "remote"
VALID_TIERS = (TIER_DETERMINISTIC, TIER_LOCAL_LLM, TIER_REMOTE)


@dataclass(frozen=True)
class HardwareProfile:
    """Abstract, data-only description of where a runtime executes.
    Every field defaults to "unknown"/generic -- a caller must say what
    it actually is; this module never infers or assumes one."""
    kind: str = "unknown"        # "cpu" | "gpu" | "remote" | "unknown"
    vram_gb: object = UNKNOWN    # a number, or "unknown" -- never guessed
    location: str = "local"      # "local" | "remote"
    label: str = ""              # free-form human label (e.g. for docs/tests)

    def to_dict(self) -> dict:
        return {"kind": self.kind, "vram_gb": self.vram_gb, "location": self.location, "label": self.label}

    @staticmethod
    def from_dict(d: dict) -> "HardwareProfile":
        return HardwareProfile(
            kind=d.get("kind", "unknown"), vram_gb=d.get("vram_gb", UNKNOWN),
            location=d.get("location", "local"), label=d.get("label", ""),
        )


@dataclass
class RuntimeResult:
    tier: str
    ok: bool
    output: object = UNKNOWN
    elapsed_seconds: object = UNKNOWN
    notes: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "tier": self.tier, "ok": self.ok, "output": self.output,
            "elapsed_seconds": self.elapsed_seconds, "notes": list(self.notes),
        }

    @staticmethod
    def from_dict(d: dict) -> "RuntimeResult":
        return RuntimeResult(
            tier=d["tier"], ok=d["ok"], output=d.get("output", UNKNOWN),
            elapsed_seconds=d.get("elapsed_seconds", UNKNOWN), notes=list(d.get("notes", [])),
        )


class RuntimeAdapter(Protocol):
    """The minimal shape a conforming runtime adapter exposes (mirrors
    tools/agents/base.py's AgentAdapter Protocol -- documentation-as-code,
    not an enforced plugin system). A conforming implementation needs:

        TIER: str  (one of VALID_TIERS)
        def is_available(self) -> bool
        def describe(self) -> HardwareProfile
        def run(self, text: str, *, timeout: float | None = None) -> RuntimeResult

    is_available() must be cheap and side-effect-free (a local `which`
    check or a short read-only connect probe -- never a call that
    installs, downloads, or configures anything). run() must degrade to
    RuntimeResult(ok=False, ...) rather than raise when the tier turns out
    not to actually work, so a caller can always fall back to the next
    tier (or to deterministic-only) without a try/except per adapter.
    """

    TIER: str

    def is_available(self) -> bool: ...
    def describe(self) -> HardwareProfile: ...
    def run(self, text: str, *, timeout: Optional[float] = None) -> RuntimeResult: ...


class LocalLlmRuntimeAdapter:
    """A local LLM reached via a user-configured shell command (e.g. a
    thin wrapper around ollama/llama.cpp/whatever the user has installed
    -- this module downloads nothing and assumes no specific binary).
    is_available() is False whenever no command is configured or the
    command's executable isn't on PATH; that is the normal, expected
    state until a human separately sets one up."""

    TIER = TIER_LOCAL_LLM

    def __init__(self, *, command: Optional[str], hardware: Optional[HardwareProfile] = None, timeout_default: float = 60.0):
        self._command = command
        self._hardware = hardware or HardwareProfile(kind="gpu", location="local")
        self._timeout_default = timeout_default

    def is_available(self) -> bool:
        if not self._command:
            return False
        try:
            exe = shlex.split(self._command)[0]
        except ValueError:
            return False
        return bool(shutil.which(exe))

    def describe(self) -> HardwareProfile:
        return self._hardware

    def run(self, text: str, *, timeout: Optional[float] = None) -> RuntimeResult:
        if not self.is_available():
            return RuntimeResult(tier=self.TIER, ok=False, notes=["local_llm command not configured or not found on PATH"])
        start = time.time()
        try:
            proc = subprocess.run(
                shlex.split(self._command), input=text, capture_output=True, text=True,
                timeout=timeout or self._timeout_default,
            )
        except subprocess.TimeoutExpired:
            return RuntimeResult(tier=self.TIER, ok=False, elapsed_seconds=timeout or self._timeout_default,
                                  notes=["local_llm command timed out"])
        except OSError as exc:
            return RuntimeResult(tier=self.TIER, ok=False, notes=[f"local_llm command failed to start: {exc}"])
        elapsed = round(time.time() - start, 3)
        if proc.returncode != 0:
            return RuntimeResult(tier=self.TIER, ok=False, elapsed_seconds=elapsed,
                                  notes=[f"exit_code={proc.returncode}: {proc.stderr.strip()[:300]}"])
        return RuntimeResult(tier=self.TIER, ok=True, output=proc.stdout, elapsed_seconds=elapsed)


class RemoteRuntimeAdapter:
    """A single, configurable LAN host:port boundary for a future remote
    worker. No cluster/job-queue/distributed-inference framework exists
    here -- this is deliberately just the boundary. is_available() does a
    short, read-only TCP connect probe (never an HTTP request with side
    effects, never a configuration change) and ONLY when host+port are
    both configured; unconfigured is the default and is never treated as
    an error.

    run() is honestly unimplemented (v0.8.5 interface-only): no wire
    protocol has been designed or tested against a real reachable worker,
    and this module will not guess one. A future phase implements it once
    an actual remote worker exists to verify against."""

    TIER = TIER_REMOTE

    def __init__(self, *, host: Optional[str], port: Optional[int], hardware: Optional[HardwareProfile] = None, connect_timeout: float = 1.0):
        self._host = host
        self._port = port
        self._hardware = hardware or HardwareProfile(kind="remote", location="remote")
        self._connect_timeout = connect_timeout

    def is_available(self) -> bool:
        if not self._host or not self._port:
            return False
        try:
            with socket.create_connection((self._host, self._port), timeout=self._connect_timeout):
                return True
        except OSError:
            return False

    def describe(self) -> HardwareProfile:
        return self._hardware

    def run(self, text: str, *, timeout: Optional[float] = None) -> RuntimeResult:
        return RuntimeResult(
            tier=self.TIER, ok=False,
            notes=["remote runtime wire protocol not implemented yet (v0.8.5 is interface/probe-only)"],
        )


def load_runtime_config(config: dict) -> dict:
    raw = (config.get("local_preprocessor", {}) or {})
    return {
        "enhancement_chain": list(raw.get("enhancement_chain", [])),  # e.g. ["local_llm", "remote"]
        "local_llm": {
            "command": (raw.get("local_llm", {}) or {}).get("command"),
            "hardware": HardwareProfile.from_dict((raw.get("local_llm", {}) or {}).get("hardware", {}) or {}),
        },
        "remote": {
            "host": (raw.get("remote", {}) or {}).get("host"),
            "port": (raw.get("remote", {}) or {}).get("port"),
            "hardware": HardwareProfile.from_dict((raw.get("remote", {}) or {}).get("hardware", {}) or {}),
        },
    }


def build_enhancement_chain(config: dict) -> list:
    """Builds the ordered list of *optional* enhancement runtime adapters
    (deterministic processing itself is not a RuntimeAdapter -- it always
    runs directly, see local_preprocessor.py). An empty/unconfigured
    project yields an empty list, which is the normal, fully-supported
    "deterministic-only" state, not a degraded one."""
    runtime_config = load_runtime_config(config)
    available_ctors = {
        TIER_LOCAL_LLM: lambda: LocalLlmRuntimeAdapter(
            command=runtime_config["local_llm"]["command"], hardware=runtime_config["local_llm"]["hardware"],
        ),
        TIER_REMOTE: lambda: RemoteRuntimeAdapter(
            host=runtime_config["remote"]["host"], port=runtime_config["remote"]["port"],
            hardware=runtime_config["remote"]["hardware"],
        ),
    }
    chain = []
    for tier in runtime_config["enhancement_chain"]:
        ctor = available_ctors.get(tier)
        if ctor is not None:
            chain.append(ctor())
    return chain


def first_available(adapters: list) -> Optional["RuntimeAdapter"]:
    for adapter in adapters:
        if adapter.is_available():
            return adapter
    return None
