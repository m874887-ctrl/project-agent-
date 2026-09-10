"""Request Packet / Review Packet parsing and rendering.

A Request Packet is a short, human-writable, machine-parseable Markdown
block a human copies out of a ChatGPT conversation:

    --- AGENT-FLOW REQUEST ---
    title: ...
    priority: ...
    goal:
    ...
    requirements:
    - ...
    do_not_change:
    - ...
    design_status: ...
    notes:
    ...
    --- END AGENT-FLOW REQUEST ---

Not every field is required and the format is intentionally forgiving: if
the markers are absent, the whole input is treated as a freeform goal so
existing plain-text `agent-flow new "..."` usage keeps working unchanged.

A Review Packet is the reverse direction: a short summary agent-flow
produces at the end (or at a HUMAN_REQUIRED halt) meant to be pasted back
into ChatGPT. One rendering function covers both a normal completion and a
HUMAN_REQUIRED halt so downstream consumers only ever parse one shape.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

REQUEST_START = "--- AGENT-FLOW REQUEST ---"
REQUEST_END = "--- END AGENT-FLOW REQUEST ---"
REVIEW_START = "--- CHATGPT REVIEW PACKET ---"
REVIEW_END = "--- END CHATGPT REVIEW PACKET ---"

KNOWN_FIELDS = ("title", "priority", "goal", "requirements", "do_not_change", "design_status", "notes")
_LIST_FIELDS = ("requirements", "do_not_change")
_KEY_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*):[ \t]*(.*)$")


@dataclass
class RequestPacket:
    title: Optional[str] = None
    priority: Optional[str] = None
    goal: str = ""
    requirements: list[str] = field(default_factory=list)
    do_not_change: list[str] = field(default_factory=list)
    design_status: Optional[str] = None
    notes: Optional[str] = None
    extra_fields: dict[str, str] = field(default_factory=dict)
    is_structured: bool = False
    raw_text: str = ""


def _split_fields(body: str) -> dict[str, str]:
    """Split packet body into {field_name: raw_block_text}, in order."""
    fields: dict[str, str] = {}
    current_key: Optional[str] = None
    current_lines: list[str] = []

    def flush():
        if current_key is not None:
            fields[current_key] = "\n".join(current_lines).strip("\n")

    for line in body.splitlines():
        m = _KEY_RE.match(line)
        if m:
            flush()
            current_key = m.group(1)
            current_lines = [m.group(2)] if m.group(2) else []
        else:
            current_lines.append(line)
    flush()
    return fields


def _as_list(block: str) -> list[str]:
    items = []
    for line in block.splitlines():
        stripped = line.strip()
        if stripped.startswith("- "):
            items.append(stripped[2:].strip())
        elif stripped.startswith("-") and len(stripped) > 1:
            items.append(stripped[1:].strip())
    return items


def _as_text(block: str) -> str:
    return block.strip()


def parse_request_packet(raw_text: str) -> RequestPacket:
    text = raw_text.replace("\r\n", "\n")
    start_idx = text.find(REQUEST_START)
    end_idx = text.find(REQUEST_END)

    if start_idx == -1 or end_idx == -1 or end_idx < start_idx:
        # Freeform fallback: whole input becomes the goal, unchanged from
        # the original plain-text `new "<request>"` behavior.
        return RequestPacket(goal=text.strip(), is_structured=False, raw_text=raw_text)

    body = text[start_idx + len(REQUEST_START):end_idx]
    fields = _split_fields(body)

    packet = RequestPacket(is_structured=True, raw_text=raw_text)
    for key, block in fields.items():
        if key == "title":
            packet.title = _as_text(block) or None
        elif key == "priority":
            packet.priority = _as_text(block) or None
        elif key == "goal":
            packet.goal = _as_text(block)
        elif key in _LIST_FIELDS:
            setattr(packet, key, _as_list(block))
        elif key == "design_status":
            packet.design_status = _as_text(block) or None
        elif key == "notes":
            packet.notes = _as_text(block) or None
        else:
            # Unknown field: keep it, never silently discard.
            packet.extra_fields[key] = _as_text(block)
    return packet


def render_normalized_md(packet: RequestPacket, *, run_id: str) -> str:
    lines = [f"# Request (normalized) — {run_id}", ""]
    if packet.title:
        lines += [f"## title", packet.title, ""]
    if packet.priority:
        lines += [f"## priority", packet.priority, ""]
    lines += ["## goal", packet.goal or "(未記載)", ""]
    if packet.requirements:
        lines += ["## requirements"] + [f"- {r}" for r in packet.requirements] + [""]
    if packet.do_not_change:
        lines += ["## do_not_change"] + [f"- {d}" for d in packet.do_not_change] + [""]
    if packet.design_status:
        lines += ["## design_status", packet.design_status, ""]
    if packet.notes:
        lines += ["## notes", packet.notes, ""]
    for key, value in packet.extra_fields.items():
        lines += [f"## {key} (未知フィールド)", value, ""]
    if not packet.is_structured:
        lines += ["## 備考", "Request Packet形式（--- AGENT-FLOW REQUEST ---）ではないため、"
                  "全文をgoalとして扱っています。", ""]
    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------------------
# Review Packet
# ---------------------------------------------------------------------------

def _bulleted(items: list[str]) -> str:
    if not items:
        return "- (なし)"
    return "\n".join(f"- {i}" for i in items)


def render_review_packet(
    *,
    run_id: str,
    status: str,
    request_title: str,
    implemented: list[str],
    tests_command: str,
    tests_passed: Optional[int],
    tests_failed: Optional[int],
    tests_note: str = "",
    qa: list[str],
    changed: list[str],
    remaining: list[str],
    design_questions: list[str],
    regressions: list[str],
    recommended_next: list[str],
    # Only populated for status == EXTERNAL_CHANGE_DETECTED. Kept as extra
    # optional fields on the same packet shape (rather than a second,
    # differently-shaped packet) so downstream consumers only ever parse
    # one format regardless of status.
    detected: Optional[list[str]] = None,
    phase: Optional[str] = None,
    action: Optional[str] = None,
    question: Optional[str] = None,
) -> str:
    if tests_passed is None and tests_failed is None:
        tests_result = tests_note or "unknown"
    else:
        tests_result = f"{tests_passed} passed / {tests_failed} failed" + (f" ({tests_note})" if tests_note else "")

    extra = ""
    if detected is not None:
        extra = f"""
detected:
{_bulleted(detected)}

phase: {phase or ''}

action: {action or ''}

question:
{question or ''}
"""

    body = f"""{REVIEW_START}

run: {run_id}
status: {status}
request: {request_title}

implemented:
{_bulleted(implemented)}

tests:
- command: {tests_command}
- result: {tests_result}

qa:
{_bulleted(qa)}

changed:
{_bulleted(changed)}

remaining:
{_bulleted(remaining)}

design_questions:
{_bulleted(design_questions)}

regressions:
{_bulleted(regressions)}

recommended_next:
{_bulleted(recommended_next)}
{extra}
{REVIEW_END}
"""
    return body
