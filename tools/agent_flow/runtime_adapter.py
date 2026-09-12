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


DEFAULT_MAX_OUTPUT_CHARS = 100_000  # release hardening: never store/propagate an unbounded response


class LocalLlmRuntimeAdapter:
    """A local LLM reached via a user-configured shell command (e.g. a
    thin wrapper around ollama/llama.cpp/whatever the user has installed
    -- this module downloads nothing and assumes no specific binary).
    is_available() is False whenever no command is configured or the
    command's executable isn't on PATH; that is the normal, expected
    state until a human separately sets one up.

    Security notes (v0.8.5 release hardening pass):
    - No shell injection surface: the configured command is parsed once
      via shlex.split into an argv list and executed directly (no
      shell=True, ever); the input `text` is passed only via stdin, never
      interpolated into a command string. A malicious-looking `text`
      (e.g. containing "; rm -rf /" or backticks) is inert here --
      see test_runtime_adapter.py's shell-metacharacter test.
    - Output is capped at max_output_chars (default 100,000) before ever
      being stored in a RuntimeResult or written to a run's JSON output;
      a truncated response is noted, never silently presented as
      complete. This bounds the JSON artifact produced downstream, not
      the transient memory `communicate()` itself buffers before
      returning -- fully bounding that would need a streaming (chunked)
      read loop, deferred until a real local LLM exists to test it
      against (there is no meaningful risk today: nothing produces such
      output yet).
    - This module does not parse the command's stdout as JSON or execute
      any part of it -- it is stored as an opaque string. "Malformed
      output" and "invalid JSON" therefore have no code path to corrupt;
      a caller that later chooses to parse this output is responsible
      for its own validation. Non-UTF-8 bytes on stdout/stderr (a real
      malformed-output case) are decoded with errors="replace" rather
      than raising UnicodeDecodeError -- run() must degrade to
      RuntimeResult(ok=False, ...), never raise, and a naive text=True
      subprocess call would otherwise crash on this input.
    - Secret leakage: this adapter has no way to know whether a user's
      configured command's stdout/stderr contains a secret (e.g. an
      accidentally-echoed environment variable). It does not scan for or
      redact secrets (out of scope -- see docs/AGENT_FLOW.md); the output
      is written verbatim (up to the cap) into a project-local JSON file.
      Do not configure a local_llm command whose output may contain
      secrets you don't want committed to the repo.
    """

    TIER = TIER_LOCAL_LLM

    def __init__(
        self, *, command: Optional[str], hardware: Optional[HardwareProfile] = None,
        timeout_default: float = 60.0, max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS,
    ):
        self._command = command
        self._hardware = hardware or HardwareProfile(kind="gpu", location="local")
        self._timeout_default = timeout_default
        self._max_output_chars = max_output_chars

    def _argv(self) -> Optional[list]:
        if not self._command:
            return None
        try:
            return shlex.split(self._command)
        except ValueError:
            return None

    def is_available(self) -> bool:
        argv = self._argv()
        if not argv:
            return False
        return bool(shutil.which(argv[0]))

    def describe(self) -> HardwareProfile:
        return self._hardware

    @staticmethod
    def _cap(text: str, max_chars: int) -> tuple:
        if len(text) <= max_chars:
            return text, False
        return text[:max_chars], True

    def run(self, text: str, *, timeout: Optional[float] = None) -> RuntimeResult:
        argv = self._argv()
        if not argv or not self.is_available():
            return RuntimeResult(tier=self.TIER, ok=False, notes=["local_llm command not configured or not found on PATH"])
        effective_timeout = timeout or self._timeout_default
        start = time.time()
        try:
            proc = subprocess.run(
                argv, input=text, capture_output=True, text=True, errors="replace", timeout=effective_timeout,
            )
        except subprocess.TimeoutExpired:
            return RuntimeResult(tier=self.TIER, ok=False, elapsed_seconds=effective_timeout,
                                  notes=[f"local_llm command timed out after {effective_timeout}s"])
        except OSError as exc:
            return RuntimeResult(tier=self.TIER, ok=False, notes=[f"local_llm command failed to start: {exc}"])
        elapsed = round(time.time() - start, 3)
        if proc.returncode != 0:
            stderr_capped, _ = self._cap(proc.stderr.strip(), 300)
            return RuntimeResult(tier=self.TIER, ok=False, elapsed_seconds=elapsed,
                                  notes=[f"exit_code={proc.returncode}: {stderr_capped}"])
        output_capped, was_truncated = self._cap(proc.stdout, self._max_output_chars)
        notes = [f"output truncated at {self._max_output_chars} chars"] if was_truncated else []
        return RuntimeResult(tier=self.TIER, ok=True, output=output_capped, elapsed_seconds=elapsed, notes=notes)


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
    local_llm_raw = raw.get("local_llm", {}) or {}
    remote_raw = raw.get("remote", {}) or {}
    return {
        "enhancement_chain": list(raw.get("enhancement_chain", [])),  # e.g. ["local_llm", "remote"]
        "local_llm": {
            "command": local_llm_raw.get("command"),
            "hardware": HardwareProfile.from_dict(local_llm_raw.get("hardware", {}) or {}),
            "timeout_seconds": float(local_llm_raw.get("timeout_seconds", 60.0)),
            "max_output_chars": int(local_llm_raw.get("max_output_chars", DEFAULT_MAX_OUTPUT_CHARS)),
        },
        "remote": {
            "host": remote_raw.get("host"),
            "port": remote_raw.get("port"),
            "hardware": HardwareProfile.from_dict(remote_raw.get("hardware", {}) or {}),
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
            timeout_default=runtime_config["local_llm"]["timeout_seconds"],
            max_output_chars=runtime_config["local_llm"]["max_output_chars"],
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
