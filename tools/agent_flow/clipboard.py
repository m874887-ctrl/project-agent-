"""Clipboard access via whatever backend actually exists on this machine.

No new external dependency: everything here shells out to a standard
clipboard CLI tool if present (wl-clipboard/xclip/xsel on Linux, pbcopy/
pbpaste on macOS). No backend is assumed -- each is detected with
shutil.which before use.
"""
from __future__ import annotations

import shutil
import subprocess
from typing import Optional

READ_BACKENDS = [
    ("wl-paste", ["wl-paste", "--no-newline"]),
    ("xclip", ["xclip", "-selection", "clipboard", "-o"]),
    ("xsel", ["xsel", "--clipboard", "--output"]),
    ("pbpaste", ["pbpaste"]),
]
WRITE_BACKENDS = [
    ("wl-copy", ["wl-copy"]),
    ("xclip", ["xclip", "-selection", "clipboard"]),
    ("xsel", ["xsel", "--clipboard", "--input"]),
    ("pbcopy", ["pbcopy"]),
]

NO_BACKEND_MESSAGE = "clipboard backendがありません。stdinまたは--fileを使用してください"


class ClipboardUnavailableError(RuntimeError):
    pass


def _first_available(backends: list[tuple[str, list[str]]]) -> Optional[tuple[str, list[str]]]:
    for name, argv in backends:
        if shutil.which(argv[0]):
            return name, argv
    return None


def available_read_backend() -> Optional[str]:
    found = _first_available(READ_BACKENDS)
    return found[0] if found else None


def available_write_backend() -> Optional[str]:
    found = _first_available(WRITE_BACKENDS)
    return found[0] if found else None


# Clipboard tools can hang indefinitely in headless / virtual displays
# (observed in practice: `xclip -o` took well over 120s before failing on
# this machine's DISPLAY). Always bound the call so a missing/broken
# display never blocks the CLI.
_TIMEOUT_S = 5


def read_clipboard() -> str:
    found = _first_available(READ_BACKENDS)
    if not found:
        raise ClipboardUnavailableError(NO_BACKEND_MESSAGE)
    _name, argv = found
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        raise ClipboardUnavailableError(
            f"{argv[0]} が{_TIMEOUT_S}秒応答しませんでした（ディスプレイ/クリップボード環境を確認してください）"
        )
    if proc.returncode != 0:
        raise ClipboardUnavailableError(f"{argv[0]} の実行に失敗しました: {proc.stderr.strip()}")
    return proc.stdout


def write_clipboard(text: str) -> bool:
    """Returns True if the text was copied, False if no backend exists or
    the backend failed/timed out (callers should fall back to printing to
    stdout in that case)."""
    found = _first_available(WRITE_BACKENDS)
    if not found:
        return False
    _name, argv = found
    try:
        proc = subprocess.run(argv, input=text, capture_output=True, text=True, timeout=_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return False
    return proc.returncode == 0
