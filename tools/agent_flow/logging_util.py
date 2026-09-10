"""Run external commands while always preserving a log of what happened.

Used for both plain shell commands (npm test) and AI CLI invocations
(claude / codex). Failures never raise silently discarded exceptions --
the log is written to disk before any exception propagates, and the
returned CommandResult always carries stdout/stderr/exit code even on
failure so callers can decide how to react.
"""
from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass
from typing import Optional, Sequence


@dataclass
class CommandResult:
    command: list[str]
    cwd: str
    started_at: str
    finished_at: str
    duration_s: float
    exit_code: Optional[int]
    stdout: str
    stderr: str
    timed_out: bool = False
    error: Optional[str] = None

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out and self.error is None


def run_logged(
    command: Sequence[str],
    cwd: str,
    log_path: str,
    stdin_text: Optional[str] = None,
    timeout: Optional[float] = None,
    env: Optional[dict] = None,
) -> CommandResult:
    """Run `command`, always writing a human-readable log to `log_path`.

    Never raises on subprocess failure (nonzero exit, timeout, or the
    executable being missing) -- all of those are captured into the
    CommandResult and the log file instead, so a failing external tool
    cannot cause the orchestrator to lose its trail.
    """
    started = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    start_perf = time.monotonic()
    stdout, stderr, exit_code, timed_out, error = "", "", None, False, None
    try:
        proc = subprocess.run(
            list(command),
            cwd=cwd,
            input=stdin_text,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
        stdout, stderr, exit_code = proc.stdout, proc.stderr, proc.returncode
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        stdout = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
        stderr = (exc.stderr or "") if isinstance(exc.stderr, str) else ""
        error = f"timeout after {timeout}s"
    except FileNotFoundError as exc:
        error = f"executable not found: {exc}"
    except OSError as exc:
        error = f"OS error launching command: {exc}"

    finished = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    duration = time.monotonic() - start_perf

    result = CommandResult(
        command=list(command),
        cwd=cwd,
        started_at=started,
        finished_at=finished,
        duration_s=round(duration, 3),
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        timed_out=timed_out,
        error=error,
    )

    with open(log_path, "w", encoding="utf-8") as f:
        f.write(f"$ {' '.join(command)}\n")
        f.write(f"cwd: {cwd}\n")
        f.write(f"started_at: {started}\n")
        f.write(f"finished_at: {finished}\n")
        f.write(f"duration_s: {result.duration_s}\n")
        f.write(f"exit_code: {exit_code}\n")
        if timed_out:
            f.write(f"TIMED OUT after {timeout}s\n")
        if error:
            f.write(f"ERROR: {error}\n")
        f.write("\n--- stdout ---\n")
        f.write(stdout)
        f.write("\n--- stderr ---\n")
        f.write(stderr)
        f.write("\n")

    return result
