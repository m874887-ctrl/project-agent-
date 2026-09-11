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
ESCALATION_START = "--- AGENT-FLOW ESCALATION PACKET ---"
ESCALATION_END = "--- END AGENT-FLOW ESCALATION PACKET ---"
TRANSITION_START = "--- AGENT-FLOW MODEL TRANSITION ---"
TRANSITION_END = "--- END AGENT-FLOW MODEL TRANSITION ---"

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
    # Model Usage Audit (v0.4): a short, pre-formatted block. Only ever
    # passed by the caller when something is actually noteworthy (a model
    # mismatch, mixed usage, or a policy drift) -- the normal, all-clear
    # case passes None so the packet stays exactly as terse as it was
    # before v0.4 existed. See cli.py's _model_audit_note().
    model_note: Optional[str] = None,
) -> str:
    if tests_passed is None and tests_failed is None:
        tests_result = tests_note or "unknown"
    else:
        tests_result = f"{tests_passed} passed / {tests_failed} failed" + (f" ({tests_note})" if tests_note else "")

    extra = ""
    if detected is not None:
        extra += f"""
detected:
{_bulleted(detected)}

phase: {phase or ''}

action: {action or ''}

question:
{question or ''}
"""
    if model_note:
        extra += f"\n{model_note}\n"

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


def render_escalation_review_packet(
    *,
    run_id: str,
    request_title: str,
    sonnet_attempts: int,
    tests_passed: Optional[int],
    tests_failed: Optional[int],
    cost_so_far,
    reason: str,
    failing_tests: list[str],
    from_model: str = "Sonnet",
    to_model: str = "Opus",
    opus_context_note: str = "Escalation Packet作成済み",
    human_action: str = "Opus escalationを実行するか確認してください。",
    # v0.5: runtime escalation no longer depends on initial risk, so the
    # packet says which risk this run actually started as, and whether it
    # got here via a fast-path fallback (a LOW-risk request that failed and
    # fell back to the full baseline before exhausting its fix rounds) --
    # both optional so pre-v0.5 callers/tests keep working unchanged.
    initial_risk: Optional[str] = None,
    fallback_used: Optional[bool] = None,
    transition_context: str = "compressed",
    full_context_reused: bool = False,
) -> str:
    """ESCALATION_READY variant of the ChatGPT Review Packet -- a distinct
    field shape from render_review_packet() because the audience's question
    is different ("should Sonnet hand this to Opus?", not "is this task
    done?"). status is always the literal string ESCALATION_READY, which is
    a different state from HUMAN_REQUIRED: this means "the spec is clear but
    Sonnet could not resolve the implementation", never "a spec/design
    decision is needed" -- that case must go through render_review_packet's
    HUMAN_REQUIRED status path instead, not through this function."""
    if tests_passed is None and tests_failed is None:
        tests_line = "unknown"
    else:
        tests_line = f"{tests_passed} passed / {tests_failed} failed"
    cost_line = f"${cost_so_far}" if isinstance(cost_so_far, (int, float)) else "unknown"
    extra = ""
    if initial_risk is not None or fallback_used is not None:
        extra = f"""
initial_risk: {initial_risk or 'unknown'}
sonnet_attempts: {sonnet_attempts}
fallback_used: {'true' if fallback_used else 'false'}
"""
    return f"""{REVIEW_START}

status: ESCALATION_READY
run: {run_id}

request:
{request_title}

sonnet:
- attempts: {sonnet_attempts}
- tests: {tests_line}
- cost: {cost_line}
{extra}
reason:
{reason}

failing:
{_bulleted(failing_tests)}

proposed:
{from_model} → {to_model}

opus_context:
{opus_context_note}

transition:
  from: {from_model}
  to: {to_model}
  context: {transition_context}
  full_context_reused: {'true' if full_context_reused else 'false'}

human_action:
{human_action}

{REVIEW_END}
"""


def render_escalation_packet(
    *,
    run_id: str,
    run_dir_rel: str,
    request_title: str,
    current_executor: str,
    target_executor: str,
    escalation_reason: str,
    original_goal: str,
    confirmed_requirements: list[str],
    do_not_change: list[str],
    attempts: list[str],
    changed_files: list[str],
    relevant_files: list[str],
    relevant_functions: list[str],
    current_diff_summary: str,
    failing_tests: list[str],
    tests_still_passing: str,
    sonnet_findings: str,
    canonical_rules: list[str],
    known_non_causes: list[str],
    constraints: list[str],
    task_for_opus: str = "原因を特定し、既存仕様を維持したまま\n現在の失敗を最小変更で修正する。",
) -> str:
    """The context handed to Opus if a human approves the escalation.

    Deliberately excludes full raw logs -- callers must pass summaries
    (a diff *summary*, not the full diff; failing test *names and short
    error summaries*, not full tests.log). `run_dir_rel` is included so a
    human or Opus can go pull more detail from the run directory itself
    on demand, rather than this packet trying to embed everything
    up front (see docs/AGENT_FLOW.md's context-minimization section)."""
    return f"""{ESCALATION_START}

run: {run_id}
request: {request_title}
current_executor: {current_executor}
target_executor: {target_executor}
escalation_reason: {escalation_reason}

detail_location:
このpacketには完全なログを含めていません。詳細は run directory を参照してください: {run_dir_rel}

original_goal:
{original_goal}

confirmed_requirements:
{_bulleted(confirmed_requirements)}

do_not_change:
{_bulleted(do_not_change)}

attempts:
{_bulleted(attempts)}

changed_files:
{_bulleted(changed_files)}

relevant_files:
{_bulleted(relevant_files)}

relevant_functions:
{_bulleted(relevant_functions)}

current_diff_summary:
{current_diff_summary or '(なし)'}

failing_tests:
{_bulleted(failing_tests)}

tests_still_passing:
{tests_still_passing or '(不明)'}

sonnet_findings:
{sonnet_findings or '(なし)'}

canonical_rules:
{_bulleted(canonical_rules)}

known_non_causes:
{_bulleted(known_non_causes)}

constraints:
{_bulleted(constraints)}

task_for_opus:
{task_for_opus}

{ESCALATION_END}
"""


def render_model_transition_packet(
    *,
    run_id: str,
    from_model: str,
    to_model: str,
    reason: str,
    goal: str,
    confirmed_requirements: list[str],
    do_not_change: list[str],
    current_state: str,
    changed_files: list[str],
    relevant_files: list[str],
    relevant_functions: list[str],
    current_diff_summary: str,
    failing_tests: list[str],
    tests_passing: str,
    previous_agent_findings: str,
    canonical_rules: list[str],
    open_implementation_problem: str,
) -> str:
    """Generic, direction-agnostic model handoff packet (v0.5).

    Used whenever the acting model's *family* changes (Sonnet -> Opus,
    and symmetrically Opus -> Sonnet once a future reverse-transition path
    exists) so the new model gets a compressed, curated handoff instead of
    the entire prior conversation. `from_model`/`to_model` are just labels
    here; nothing about this function is Opus-specific, which is what lets
    the same shape serve a future reverse transition unmodified.

    context_policy is hardcoded to "compressed_handoff" and
    full_previous_conversation_included is hardcoded to "false" -- this is
    a structural guarantee of this function, not a configurable knob. A
    caller cannot accidentally produce a packet that claims to include the
    full conversation, because there is no parameter for that here.

    Callers MUST NOT pass in: full chat transcripts, a planner's complete
    raw output, past runs' full contents, full git history, full test
    logs, or unrelated source files. Every field here is meant to already
    be a summary/reference (see docs/AGENT_FLOW.md's context-minimization
    section) -- this function does not truncate or summarize for you.
    """
    return f"""{TRANSITION_START}

run: {run_id}
from_model: {from_model}
to_model: {to_model}
reason: {reason}

goal:
{goal}

confirmed_requirements:
{_bulleted(confirmed_requirements)}

do_not_change:
{_bulleted(do_not_change)}

current_state:
{current_state or '(なし)'}

changed_files:
{_bulleted(changed_files)}

relevant_files:
{_bulleted(relevant_files)}

relevant_functions:
{_bulleted(relevant_functions)}

current_diff_summary:
{current_diff_summary or '(なし)'}

failing_tests:
{_bulleted(failing_tests)}

tests_passing:
{tests_passing or '(不明)'}

previous_agent_findings:
{previous_agent_findings or '(なし)'}

canonical_rules:
{_bulleted(canonical_rules)}

open_implementation_problem:
{open_implementation_problem or '(なし)'}

context_policy:
compressed_handoff

full_previous_conversation_included:
false

{TRANSITION_END}
"""


# v0.6.1: packet_bytes/packet_chars (the on-disk size of escalation_packet.md
# + model_transition_packet.md) and the Claude CLI's own reported token usage
# (input/output/cache_read/cache_creation) are two unrelated measurements --
# the former is what agent-flow wrote, the latter is what was actually
# billed. Never sum or substitute one for the other; this note is included
# any time both appear in the same report so a reader never conflates them.
PACKET_SIZE_VS_USAGE_NOTE = (
    "packet_bytes/packet_chars は escalation_packet.md と "
    "model_transition_packet.md というファイルの実測サイズ（agent-flowが実際に "
    "書き出したバイト数・文字数）です。Claude CLIが報告するinput/output/"
    "cache_read/cache_creation tokensとは別の指標であり、文字数からトークン数を"
    "推定することはしていません。**packet size != billed/model context usage**"
)


def render_escalation_result_review_packet(
    *,
    run_id: str,
    request_title: str,
    status: str,  # "ESCALATION_RESOLVED" | "ESCALATION_FAILED"
    sonnet_attempts: int,
    sonnet_cost,
    opus_calls: int,
    opus_requested: Optional[str],
    opus_observed: list[str],
    opus_cost,
    tests_passed: Optional[int],
    tests_failed: Optional[int],
    result_summary: str,
    transition_context: str = "compressed",
    full_context_reused: bool = False,
    opus_input_tokens=None,
    opus_output_tokens=None,
    opus_cache_read_input_tokens=None,
    opus_cache_creation_input_tokens=None,
    transition_packet_bytes=None,
    transition_packet_chars=None,
) -> str:
    """Managed Escalation (v0.6) outcome packet -- posted after `agent-flow
    escalate --execute` actually ran Opus and re-ran the configured tests.
    status is always exactly ESCALATION_RESOLVED (tests passed) or
    ESCALATION_FAILED (Opus errored, or tests still failed) -- Opus
    finishing without a CLI error is deliberately not enough on its own to
    report success; see cli.py's _execute_escalation.

    v0.6.1: opus_* token fields and transition_packet_bytes/chars are kept
    as separate, un-summed figures (see PACKET_SIZE_VS_USAGE_NOTE) -- v0.6
    only surfaced opus_cost here, which read as "the size of what Opus saw"
    when it is actually "what was billed"; the two are unrelated numbers.
    """
    def _cost(v):
        return f"${v}" if isinstance(v, (int, float)) else "unknown"

    def _num(v):
        return str(v) if isinstance(v, (int, float)) else "unknown"

    tests_line = (
        f"{tests_passed} passed / {tests_failed} failed"
        if tests_passed is not None or tests_failed is not None else "unknown"
    )
    return f"""{REVIEW_START}

status: {status}
run: {run_id}

request:
{request_title}

sonnet:
  attempts: {sonnet_attempts}
  cost: {_cost(sonnet_cost)}

opus:
  calls: {opus_calls}
  requested: {opus_requested or 'unknown'}
  observed:
{_bulleted(opus_observed)}
  cost: {_cost(opus_cost)}

opus_tokens:
  input: {_num(opus_input_tokens)}
  output: {_num(opus_output_tokens)}
  cache_read: {_num(opus_cache_read_input_tokens)}
  cache_creation: {_num(opus_cache_creation_input_tokens)}

context_packet_size:
  escalation_packet + model_transition_packet (bytes): {_num(transition_packet_bytes)}
  escalation_packet + model_transition_packet (chars): {_num(transition_packet_chars)}

transition:
  context: {transition_context}
  full_context_reused: {'true' if full_context_reused else 'false'}

tests:
  result: {tests_line}

result:
{result_summary}

note:
{PACKET_SIZE_VS_USAGE_NOTE}

{REVIEW_END}
"""
