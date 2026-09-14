"""Japanese labels for human-facing text output (v1.4).

Scope is deliberately narrow: this module only ever affects text a
human reads on a terminal or in the Dashboard (agent-flow status /
resource status / doctor / dashboard.py). It never touches:

  - internal enum values stored in metadata.json / config / any JSON
    output (--json flags, run metadata, frozen specs, etc.)
  - values any existing parser/automation depends on (metrics.py's
    field names, packet.py's field syntax, resource_rebalance's
    PRESSURE_* constants, run_time's state constants) -- all of those
    stay exactly as they are.

Every label function returns "日本語 (RAW_VALUE)" -- the English/enum
value is always kept alongside the Japanese word, never replaced, so a
human can still grep/report the raw value and nothing is silently lost
in translation. An unrecognized value never raises and never becomes
blank -- it falls back to "value (value)" so a future new enum member
is still visible, just not yet translated.
"""
from __future__ import annotations

from typing import Optional

_RISK = {"LOW": "低", "MEDIUM": "中", "HIGH": "高", "UNKNOWN": "不明"}

_RUN_STATE = {
    "RUNNING": "実行中", "PAUSED": "一時停止", "FINALIZING": "終了処理中",
    "DONE": "完了", "FAILED": "失敗", "HUMAN_REQUIRED": "要人間判断",
    "WAITING_FOR_CAPACITY": "容量回復待ち",
}

_PRESSURE = {"NORMAL": "通常", "ELEVATED": "上昇", "HIGH": "高"}

_RESOURCE_SOURCE = {"manual": "手動", "scheduled_reset": "定期リセット"}

_PROVIDER_HEALTH = {
    "AVAILABLE": "利用可能", "MISCONFIGURED": "設定不整合",
    "UNAVAILABLE": "利用不可", "UNKNOWN": "不明",
}

_TASK_STATE = {
    "DISCUSSING": "検討中", "PROPOSED": "提案済み",
    "NEEDS_REVISION": "要修正", "APPROVED": "承認済み",
}

_BOOL = {True: "あり", False: "なし"}


def _lookup(table: dict, value) -> str:
    if value is None:
        return "不明 (未設定)"
    raw = str(value)
    ja = table.get(raw)
    if ja is None:
        # Case-insensitive fallback (values may arrive lowercased, e.g.
        # resource_source) before finally giving up and echoing the raw
        # value untranslated -- never raises, never blank.
        ja = table.get(raw.upper()) or table.get(raw.lower())
    if ja is None:
        return f"{raw} ({raw})"
    return f"{ja} ({raw})"


def label_risk(value: Optional[str]) -> str:
    return _lookup(_RISK, value)


def label_run_state(value: Optional[str]) -> str:
    return _lookup(_RUN_STATE, value)


def label_pressure(value: Optional[str]) -> str:
    return _lookup(_PRESSURE, value)


def label_resource_source(value: Optional[str]) -> str:
    if value is None:
        return "未設定"
    return _lookup(_RESOURCE_SOURCE, value)


def label_provider_health(value: Optional[str]) -> str:
    return _lookup(_PROVIDER_HEALTH, value)


def label_task_state(value: Optional[str]) -> str:
    return _lookup(_TASK_STATE, value)


def label_bool(value) -> str:
    if value not in (True, False):
        return "不明"
    return _BOOL[value]
