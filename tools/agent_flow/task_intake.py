"""Conversational Task Intake (v0.1).

Adds one boundary above the existing Request Packet, not a second run
state machine:

    human conversation
      -> Task Proposal (DISCUSSING/PROPOSED/NEEDS_REVISION)
      -> APPROVED
      -> Frozen Execution Spec (immutable snapshot)
      -> Request Packet (packet.RequestPacket, see to_request_packet())
      -> existing agent-flow (cmd_new / runstore / RunTimeState, unchanged)

This module deliberately does NOT reimplement anything past APPROVED.
Once a spec is frozen, handing it to `agent-flow new --file <path>` (see
render_request_packet_text()) is a separate, explicit human action --
approving a proposal never starts an AI call or a run on its own.

No ChatGPT/Claude/Codex API integration here. This is the internal
model + CLI a future conversational frontend (or a human, directly)
would populate; parsing free-form chat into these fields is out of
scope for v0.1 (see docs/AGENT_FLOW.md's v0.1 section for the intended
integration seam).

States (deliberately just these four -- RUNNING and beyond belong to
run_time.RunTimeState, untouched by this module):

    DISCUSSING     no goal yet; still being drafted
    PROPOSED       has a goal; ready for a human to review/approve
    NEEDS_REVISION either a reviewer explicitly asked for changes
                   (reject()), or a change was requested against an
                   already-APPROVED spec (revise() demotes it here --
                   an approved spec is never silently overwritten)
    APPROVED       frozen; see FrozenExecutionSpec

Version numbers increase monotonically and are never reused, which is
what makes freeze immutability structural rather than a convention: a
frozen_spec_v{N}.json file is written once, for exactly the version
that was APPROVED at that moment, and no later revise() can ever
produce that same version number again.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from typing import Optional

from . import packet as packet_mod

TASKS_DIRNAME = "agent_tasks"
CURRENT_POINTER = ".current_task"

DISCUSSING = "DISCUSSING"
PROPOSED = "PROPOSED"
NEEDS_REVISION = "NEEDS_REVISION"
APPROVED = "APPROVED"
VALID_STATES = (DISCUSSING, PROPOSED, NEEDS_REVISION, APPROVED)

# Fields a human/future-frontend can set on a proposal. Deliberately named
# to match packet.RequestPacket's own fields (title/goal/requirements/
# do_not_change/notes) wherever the concept is the same, so conversion is
# a straight passthrough rather than a second schema to keep in sync --
# acceptance/risk_hint/open_questions are the only genuinely new fields
# Task Intake adds on top of the Request Packet.
_EDITABLE_FIELDS = (
    "title", "goal", "requirements", "do_not_change", "acceptance",
    "risk_hint", "open_questions", "notes",
)
_LIST_FIELDS = ("requirements", "do_not_change", "acceptance", "open_questions")

VALID_RISK_HINTS = ("low", "medium", "high", "unknown")


class TaskIntakeError(ValueError):
    """Invalid state transition, or a safety refusal (e.g. approving with
    unresolved open_questions). Always carries a human-readable reason;
    never raised for anything this module could safely just do."""


def tasks_root(repo_root: str) -> str:
    return os.path.join(repo_root, "docs", TASKS_DIRNAME)


def task_dir(repo_root: str, task_id: str) -> str:
    return os.path.join(tasks_root(repo_root), task_id)


def _slugify(text: str, max_len: int = 40) -> str:
    text = (text or "").strip()
    text = re.sub(r"\s+", "-", text)
    text = text.replace("/", "_").replace("\x00", "")
    text = text.strip("-_.")
    text = text[:max_len].strip("-_.")
    return text or "task"


def _new_task_id(slug_source: str) -> str:
    ts = time.strftime("%Y-%m-%d_%H%M%S")
    return f"{ts}_{_slugify(slug_source)}"


def current_pointer_path(repo_root: str) -> str:
    return os.path.join(tasks_root(repo_root), CURRENT_POINTER)


def set_current_task(repo_root: str, task_id: str) -> None:
    os.makedirs(tasks_root(repo_root), exist_ok=True)
    with open(current_pointer_path(repo_root), "w", encoding="utf-8") as f:
        f.write(task_id.strip() + "\n")


def get_current_task(repo_root: str) -> Optional[str]:
    path = current_pointer_path(repo_root)
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        task_id = f.read().strip()
    return task_id or None


def resolve_task(repo_root: str, task_id: Optional[str]) -> str:
    if task_id:
        if not os.path.isdir(task_dir(repo_root, task_id)):
            raise FileNotFoundError(f"task not found: {task_id}")
        return task_id
    current = get_current_task(repo_root)
    if not current:
        raise FileNotFoundError(
            "現在のtaskがありません。先に `agent-flow task create` を実行するか、task_idを指定してください。"
        )
    if not os.path.isdir(task_dir(repo_root, current)):
        raise FileNotFoundError(f"current task pointer is stale: {current}")
    return current


def list_tasks(repo_root: str) -> list:
    root = tasks_root(repo_root)
    if not os.path.isdir(root):
        return []
    return sorted(name for name in os.listdir(root) if os.path.isdir(os.path.join(root, name)))


@dataclass
class TaskProposal:
    task_id: str
    version: int
    state: str
    title: Optional[str] = None
    goal: str = ""
    requirements: list = field(default_factory=list)
    do_not_change: list = field(default_factory=list)
    acceptance: list = field(default_factory=list)
    risk_hint: str = "unknown"
    open_questions: list = field(default_factory=list)
    notes: Optional[str] = None
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict:
        return {
            "task_id": self.task_id, "version": self.version, "state": self.state,
            "title": self.title, "goal": self.goal, "requirements": list(self.requirements),
            "do_not_change": list(self.do_not_change), "acceptance": list(self.acceptance),
            "risk_hint": self.risk_hint, "open_questions": list(self.open_questions),
            "notes": self.notes, "created_at": self.created_at, "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "TaskProposal":
        return cls(
            task_id=data["task_id"], version=data["version"], state=data["state"],
            title=data.get("title"), goal=data.get("goal", ""),
            requirements=list(data.get("requirements", [])), do_not_change=list(data.get("do_not_change", [])),
            acceptance=list(data.get("acceptance", [])), risk_hint=data.get("risk_hint", "unknown"),
            open_questions=list(data.get("open_questions", [])), notes=data.get("notes"),
            created_at=data.get("created_at", ""), updated_at=data.get("updated_at", ""),
        )


@dataclass(frozen=True)
class FrozenExecutionSpec:
    task_id: str
    version: int
    content_hash: str
    created_at: str
    approved_at: str
    title: Optional[str]
    goal: str
    requirements: list
    do_not_change: list
    acceptance: list
    risk_hint: str
    notes: Optional[str]

    def to_dict(self) -> dict:
        return {
            "task_id": self.task_id, "version": self.version, "content_hash": self.content_hash,
            "created_at": self.created_at, "approved_at": self.approved_at, "title": self.title,
            "goal": self.goal, "requirements": list(self.requirements),
            "do_not_change": list(self.do_not_change), "acceptance": list(self.acceptance),
            "risk_hint": self.risk_hint, "notes": self.notes,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "FrozenExecutionSpec":
        return cls(
            task_id=data["task_id"], version=data["version"], content_hash=data["content_hash"],
            created_at=data["created_at"], approved_at=data["approved_at"], title=data.get("title"),
            goal=data.get("goal", ""), requirements=list(data.get("requirements", [])),
            do_not_change=list(data.get("do_not_change", [])), acceptance=list(data.get("acceptance", [])),
            risk_hint=data.get("risk_hint", "unknown"), notes=data.get("notes"),
        )


def _content_hash(fields: dict) -> str:
    canonical = json.dumps(fields, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _proposal_path(repo_root: str, task_id: str) -> str:
    return os.path.join(task_dir(repo_root, task_id), "proposal.json")


def _history_path(repo_root: str, task_id: str) -> str:
    return os.path.join(task_dir(repo_root, task_id), "history.json")


def _frozen_spec_path(repo_root: str, task_id: str, version: int) -> str:
    return os.path.join(task_dir(repo_root, task_id), f"frozen_spec_v{version}.json")


def _atomic_write_json(path: str, data: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)
    os.replace(tmp, path)


def load_proposal(repo_root: str, task_id: str) -> TaskProposal:
    with open(_proposal_path(repo_root, task_id), "r", encoding="utf-8") as f:
        return TaskProposal.from_dict(json.load(f))


def _save_proposal(repo_root: str, proposal: TaskProposal) -> None:
    _atomic_write_json(_proposal_path(repo_root, proposal.task_id), proposal.to_dict())


def load_history(repo_root: str, task_id: str) -> list:
    path = _history_path(repo_root, task_id)
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _append_history(repo_root: str, task_id: str, entry: dict) -> None:
    history = load_history(repo_root, task_id)
    history.append(entry)
    _atomic_write_json(_history_path(repo_root, task_id), history)


def _normalize_risk_hint(value: Optional[str]) -> str:
    v = (value or "unknown").strip().lower()
    return v if v in VALID_RISK_HINTS else "unknown"


def create_task(
    repo_root: str, *, title: Optional[str] = None, goal: Optional[str] = None,
    requirements: Optional[list] = None, do_not_change: Optional[list] = None,
    acceptance: Optional[list] = None, risk_hint: Optional[str] = None,
    open_questions: Optional[list] = None, notes: Optional[str] = None,
) -> TaskProposal:
    """A goal present at creation starts the proposal directly at PROPOSED
    (it already has enough to review); no goal yet starts at DISCUSSING
    (still being drafted -- matches how a real conversation begins before
    a clear goal has emerged)."""
    goal_text = (goal or "").strip()
    task_id = _new_task_id(title or goal_text or "task")
    path = task_dir(repo_root, task_id)
    if os.path.exists(path):
        suffix = 2
        base = task_id
        while os.path.exists(task_dir(repo_root, f"{base}-{suffix}")):
            suffix += 1
        task_id = f"{base}-{suffix}"
        path = task_dir(repo_root, task_id)
    os.makedirs(path, exist_ok=False)

    now = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    proposal = TaskProposal(
        task_id=task_id, version=1, state=(PROPOSED if goal_text else DISCUSSING),
        title=title, goal=goal_text, requirements=list(requirements or []),
        do_not_change=list(do_not_change or []), acceptance=list(acceptance or []),
        risk_hint=_normalize_risk_hint(risk_hint), open_questions=list(open_questions or []),
        notes=notes, created_at=now, updated_at=now,
    )
    _save_proposal(repo_root, proposal)
    _append_history(repo_root, task_id, {
        "at": now, "version": 1, "from_state": None, "to_state": proposal.state,
        "action": "create", "changed_fields": [],
    })
    set_current_task(repo_root, task_id)
    return proposal


def revise_task(repo_root: str, task_id: str, **updates) -> TaskProposal:
    """Applies field updates, bumps version, and records what changed.

    State transition rule (the core of the "don't silently overwrite an
    approved spec" requirement):
      - from APPROVED: demoted to NEEDS_REVISION -- the frozen spec for
        the previous version is untouched (see FrozenExecutionSpec/
        _frozen_spec_path: it is keyed by version number, and version
        numbers never repeat).
      - from DISCUSSING/PROPOSED/NEEDS_REVISION: becomes PROPOSED once a
        goal is present (ready for review again), else stays DISCUSSING.

    Unknown field names raise TaskIntakeError rather than being silently
    ignored or stuffed somewhere unexpected."""
    proposal = load_proposal(repo_root, task_id)
    unknown = set(updates) - set(_EDITABLE_FIELDS)
    if unknown:
        raise TaskIntakeError(f"未知のfieldです: {sorted(unknown)}（有効: {list(_EDITABLE_FIELDS)}）")

    before = proposal.to_dict()
    changed_fields = []
    for key, value in updates.items():
        if key == "risk_hint":
            value = _normalize_risk_hint(value)
        if key in _LIST_FIELDS:
            value = list(value) if value is not None else []
        if before.get(key) != value:
            changed_fields.append(key)
        setattr(proposal, key, value)

    from_state = proposal.state
    if from_state == APPROVED:
        to_state = NEEDS_REVISION
    elif (proposal.goal or "").strip():
        to_state = PROPOSED
    else:
        to_state = DISCUSSING
    proposal.state = to_state
    proposal.version += 1
    proposal.updated_at = time.strftime("%Y-%m-%dT%H:%M:%S%z")

    _save_proposal(repo_root, proposal)
    _append_history(repo_root, task_id, {
        "at": proposal.updated_at, "version": proposal.version,
        "from_state": from_state, "to_state": to_state,
        "action": "revise", "changed_fields": changed_fields,
    })
    return proposal


def reject_task(repo_root: str, task_id: str, *, reason: str) -> TaskProposal:
    """Reviewer explicitly asks for changes. Valid only from PROPOSED --
    matches "who can ask for a revision" being a review-time action, not
    something that makes sense against a draft (DISCUSSING) or an
    already-rejected/approved proposal."""
    proposal = load_proposal(repo_root, task_id)
    if proposal.state != PROPOSED:
        raise TaskIntakeError(
            f"rejectはPROPOSED状態のみ可能です（現在の状態: {proposal.state}）"
        )
    proposal.state = NEEDS_REVISION
    proposal.updated_at = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    _save_proposal(repo_root, proposal)
    _append_history(repo_root, task_id, {
        "at": proposal.updated_at, "version": proposal.version,
        "from_state": PROPOSED, "to_state": NEEDS_REVISION,
        "action": "reject", "reason": reason, "changed_fields": [],
    })
    return proposal


def approve_task(repo_root: str, task_id: str) -> tuple:
    """Valid only from PROPOSED. Refuses (TaskIntakeError, no bypass) when
    open_questions is non-empty -- the same "do not proceed on an
    unresolved ambiguity" discipline as the existing HUMAN_REQUIRED /
    design_status=confirmed gates elsewhere in agent-flow (see
    preflight.py's R01_design_status and escalation.py's is_excluded);
    this module does not weaken that by offering a force flag.

    Returns (proposal, frozen_spec). Freezing never mutates the proposal
    object's own history of prior versions and never starts any run or
    AI call -- execution start stays a separate, later action."""
    proposal = load_proposal(repo_root, task_id)
    if proposal.state != PROPOSED:
        raise TaskIntakeError(
            f"approve はPROPOSED状態のみ可能です（現在の状態: {proposal.state}）。"
            f"NEEDS_REVISIONの場合はrevise、DISCUSSINGの場合はgoalを設定してから再度お試しください。"
        )
    if proposal.open_questions:
        raise TaskIntakeError(
            f"open_questionsが未解決のため承認できません: {proposal.open_questions}。"
            f"revise で解消してから再度approveしてください（強制承認は行いません）。"
        )

    now = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    frozen_fields = {
        "title": proposal.title, "goal": proposal.goal, "requirements": list(proposal.requirements),
        "do_not_change": list(proposal.do_not_change), "acceptance": list(proposal.acceptance),
        "risk_hint": proposal.risk_hint, "notes": proposal.notes,
    }
    content_hash = _content_hash(frozen_fields)
    spec = FrozenExecutionSpec(
        task_id=task_id, version=proposal.version, content_hash=content_hash,
        created_at=proposal.created_at, approved_at=now, **frozen_fields,
    )
    _atomic_write_json(_frozen_spec_path(repo_root, task_id, proposal.version), spec.to_dict())

    proposal.state = APPROVED
    proposal.updated_at = now
    _save_proposal(repo_root, proposal)
    _append_history(repo_root, task_id, {
        "at": now, "version": proposal.version, "from_state": PROPOSED, "to_state": APPROVED,
        "action": "approve", "content_hash": content_hash, "changed_fields": [],
    })
    return proposal, spec


def load_frozen_spec(repo_root: str, task_id: str, version: Optional[int] = None) -> Optional[FrozenExecutionSpec]:
    """Latest frozen version by default (the proposal's own `version` at
    load time if it is currently APPROVED, otherwise the highest
    frozen_spec_v*.json found on disk -- a task can be APPROVED, then
    revised into NEEDS_REVISION, and the earlier freeze must still be
    readable as history)."""
    if version is None:
        n = 0
        d = task_dir(repo_root, task_id)
        if os.path.isdir(d):
            for name in os.listdir(d):
                m = re.match(r"^frozen_spec_v(\d+)\.json$", name)
                if m:
                    n = max(n, int(m.group(1)))
        version = n
    if not version:
        return None
    path = _frozen_spec_path(repo_root, task_id, version)
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        return FrozenExecutionSpec.from_dict(json.load(f))


def to_request_packet(spec: FrozenExecutionSpec) -> packet_mod.RequestPacket:
    """Direct field mapping, no text round-trip -- title/goal/requirements/
    do_not_change/notes share the same names and meaning as
    packet.RequestPacket's own fields by design (see module docstring),
    so this is a passthrough rather than a translation. design_status is
    always "confirmed": approval *is* the design confirmation act (the
    same condition preflight.py's R01 rule checks for). acceptance/
    risk_hint have no native RequestPacket slot, so they ride in
    extra_fields (parsed/preserved generically by packet.py, never
    silently dropped) rather than inventing new RequestPacket fields."""
    extra = {}
    if spec.acceptance:
        extra["acceptance"] = "\n".join(f"- {a}" for a in spec.acceptance)
    if spec.risk_hint and spec.risk_hint != "unknown":
        extra["task_intake_risk_hint"] = spec.risk_hint
    return packet_mod.RequestPacket(
        title=spec.title, priority=None, goal=spec.goal,
        requirements=list(spec.requirements), do_not_change=list(spec.do_not_change),
        design_status="confirmed", notes=spec.notes, extra_fields=extra,
        is_structured=True, raw_text=render_request_packet_text(spec),
    )


def render_request_packet_text(spec: FrozenExecutionSpec) -> str:
    """Renders the same `--- AGENT-FLOW REQUEST ---` block format
    packet.parse_request_packet() reads (see packet.py's module
    docstring) -- this is the actual handoff artifact: write it to a
    file, then `agent-flow new --file <path>` picks it up through the
    existing, unmodified Request Packet path. Every line here is checked
    against packet._KEY_RE's "identifier immediately followed by a
    colon" rule so nothing inside a multi-line block (notes) is
    misparsed as a new top-level field."""
    lines = [packet_mod.REQUEST_START, ""]
    if spec.title:
        lines.append(f"title: {spec.title}")
    lines.append("goal:")
    lines.append(spec.goal or "")
    if spec.requirements:
        lines.append("requirements:")
        lines += [f"- {r}" for r in spec.requirements]
    if spec.do_not_change:
        lines.append("do_not_change:")
        lines += [f"- {d}" for d in spec.do_not_change]
    lines.append("design_status: confirmed")

    notes_lines = []
    if spec.notes:
        notes_lines.append(spec.notes)
    if spec.acceptance:
        notes_lines.append("")
        notes_lines.append("acceptance criteria (Task Intake由来):")
        notes_lines += [f"- {a}" for a in spec.acceptance]
    if spec.risk_hint and spec.risk_hint != "unknown":
        notes_lines.append("")
        notes_lines.append(f"risk_hint (Task Intake申告、preflightの正式判定を置き換えない): {spec.risk_hint}")
    if notes_lines:
        lines.append("notes:")
        lines += notes_lines

    lines += ["", packet_mod.REQUEST_END]
    return "\n".join(lines) + "\n"
