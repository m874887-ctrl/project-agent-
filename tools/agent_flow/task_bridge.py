"""ChatGPT -> Task Intake Bridge (v0.1).

The boundary between an external conversational frontend (ChatGPT today;
Claude/a local LLM/anything else later -- see module docstring note
below) and the existing, unmodified Task Intake state machine
(task_intake.py). This module does not add a second workflow:

    ChatGPT (or any tool) produces one JSON document (the "Exchange
    Envelope", schema below)
      -> parse_envelope() validates it, strictly, with no semantic
         guessing
      -> import_proposal() hands the validated fields straight to
         task_intake.create_task() -- the SAME function `agent-flow
         task create` already calls
      -> from there on, the proposal is an ordinary TaskProposal: show/
         revise/reject/approve/to-packet all work completely unchanged

No ChatGPT/OpenAI/Claude API call happens anywhere in this module or in
the CLI command built on top of it (see cli.py's cmd_task_import). A
human runs the external conversation themselves, saves what it produced
as a JSON file (or pipes it directly), and this module's only job is to
validate that JSON and hand it to task_intake -- never to interpret,
translate, summarize, or "improve" its content. See "No semantic
processing" below; this is deliberate and load-bearing, not an
oversight to fix later.

Exchange Envelope schema (v"1", the only version this Bridge
understands):

    {
      "schema_version": "1",
      "proposal": {
        "title": "...",                  # optional, str or null
        "goal": "...",                   # REQUIRED, non-empty str
        "requirements": ["...", ...],    # optional, list[str]
        "do_not_change": ["...", ...],   # optional, list[str]
        "acceptance": ["...", ...],      # optional, list[str]
        "risk_hint": "low"|"medium"|"high"|"unknown",  # optional
        "open_questions": ["...", ...],  # optional, list[str]
        "notes": "..."                   # optional, str or null
      }
    }

Field names and meaning are IDENTICAL to task_intake.TaskProposal's own
fields (which are themselves already aligned with packet.RequestPacket
-- see task_intake.py's module docstring) -- this is deliberately a
thin envelope around the exact same shape, not a third schema with its
own translation layer. `schema_version` is a top-level string (not an
int) so a future "2" can mean anything without this module having ever
assumed version numbers are numeric or sequential in a particular way.

Why an envelope at all, instead of accepting the bare proposal object
task_intake already accepts via `agent-flow task create --file`? Two
reasons:
  1. `--file` for create/revise is an internal convenience (a human
     hand-editing a JSON file that already matches TaskProposal's
     internal shape 1:1, no version negotiation). The Bridge is a
     boundary with an external, less-trusted producer -- it needs its
     own explicit version marker so a future format change is
     detectable rather than silently misparsed.
  2. `schema_version` is exactly the seam future extensions (see
     "Semantic Preservation" below) will need: a "2" envelope could add
     a field without this module ever having to guess whether an
     old-shaped document meant the new thing or not.

## Validation, not semantic completion

Every check below is a **shape** check (JSON structure, field types,
value domain, given required fields) -- never a **content** judgment.
Validation failures are always explicit and refuse the whole import;
nothing here ever guesses a missing `goal`, invents a `risk_hint`,
drops an "extra" field silently, or otherwise fills in what a human
did not actually provide. A malformed/incomplete envelope is refused
with a clear reason (BridgeValidationError), never partially imported.

An unrecognized field inside `proposal` is refused rather than silently
dropped -- for the same reason `task_intake.revise_task()` already
refuses an unknown field name (see that function's docstring): a human
who typed something expects it to either land somewhere real or be
told clearly that it didn't, never to vanish unremarked.

## No semantic processing (Semantic Preservation, v0.1 scope)

This Bridge does not translate, summarize, compress, or otherwise
transform any string value. A Japanese `goal`/`requirements`/`notes`/
`acceptance` string that comes in is byte-identical to what
`task_intake.load_proposal()` (and later `render_request_packet_text()`)
report back out. No language detection, no round-trip through another
language, no LLM call of any kind happens in this module.

A future version may want to let a producer mark individual fields
with a preservation intent (e.g. VERBATIM / SEMANTIC_LOCK /
COMPRESSIBLE / MACHINE_ONLY, for a hypothetical future "Semantic
Compiler" that could compress MACHINE_ONLY content for a model's
context while leaving VERBATIM content untouched). v0.1 deliberately
does NOT implement any such classification, translation, or automatic
compression -- that remains a research topic. The envelope's shape
(`schema_version` at the top, `proposal` as a nested object) is chosen
so that a later schema_version could add such per-field metadata
without breaking this version's parser, but nothing here anticipates,
stubs, or partially implements that classification today.
"""
from __future__ import annotations

import json
from typing import Optional

from . import task_intake

SCHEMA_VERSION = "1"
SUPPORTED_SCHEMA_VERSIONS = ("1",)

# Same field set task_intake.TaskProposal exposes for creation (see
# task_intake._EDITABLE_FIELDS) minus nothing -- the envelope's
# `proposal` object is a 1:1 shape match, not a subset or superset.
_KNOWN_PROPOSAL_FIELDS = (
    "title", "goal", "requirements", "do_not_change", "acceptance",
    "risk_hint", "open_questions", "notes",
)
_LIST_FIELDS = ("requirements", "do_not_change", "acceptance", "open_questions")
_STRING_OR_NULL_FIELDS = ("title", "notes")


class BridgeValidationError(ValueError):
    """The envelope failed a shape check. Always carries a human-readable
    reason naming exactly what was wrong; the import that raised this
    creates nothing (no partial TaskProposal, no side effect)."""


def _fail(reason: str) -> None:
    raise BridgeValidationError(reason)


def parse_envelope(raw_text: str) -> dict:
    """Validates `raw_text` as an Exchange Envelope and returns a clean
    fields dict suitable for `task_intake.create_task(repo_root, **fields)`.

    Raises BridgeValidationError (never returns a partial/best-guess
    result) for:
      - malformed JSON
      - the envelope not being a JSON object
      - a missing or unsupported schema_version
      - a missing or non-object `proposal`
      - a missing/empty/non-string `goal` (the one required field --
        everything else task_intake.create_task() already defaults
        safely, same as `agent-flow task create` with no flags)
      - any of the list fields not being a list of strings
      - title/notes present but not a string or null
      - risk_hint present but not one of task_intake.VALID_RISK_HINTS
        (never silently normalized to "unknown" here -- that silent
        fallback is task_intake's own internal safety net for values
        already inside the system; a value arriving from an external
        producer that is invalid is reported, not corrected for it)
      - any unrecognized key inside `proposal`

    No field value is ever transformed, translated, or summarized --
    only its shape is checked. A validated `goal`/`notes`/etc. string
    comes back character-for-character identical to what was in
    `raw_text`.
    """
    try:
        envelope = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        _fail(f"JSONとして解析できません: {exc}")

    if not isinstance(envelope, dict):
        _fail(f"envelopeはJSON objectである必要があります（実際の型: {type(envelope).__name__}）")

    if "schema_version" not in envelope:
        _fail("schema_versionが指定されていません")
    schema_version = envelope["schema_version"]
    if not isinstance(schema_version, str):
        _fail(f"schema_versionは文字列である必要があります（実際の型: {type(schema_version).__name__}）")
    if schema_version not in SUPPORTED_SCHEMA_VERSIONS:
        _fail(
            f"未対応のschema_version: {schema_version!r}"
            f"（対応バージョン: {', '.join(SUPPORTED_SCHEMA_VERSIONS)}）"
        )

    if "proposal" not in envelope:
        _fail("proposalが指定されていません")
    proposal = envelope["proposal"]
    if not isinstance(proposal, dict):
        _fail(f"proposalはJSON objectである必要があります（実際の型: {type(proposal).__name__}）")

    unknown = sorted(set(proposal) - set(_KNOWN_PROPOSAL_FIELDS))
    if unknown:
        _fail(
            f"proposal内に未知のfieldがあります: {unknown}"
            f"（有効なfield: {list(_KNOWN_PROPOSAL_FIELDS)}）"
        )

    goal = proposal.get("goal")
    if not isinstance(goal, str) or not goal.strip():
        _fail("proposal.goalは必須で、空でない文字列である必要があります")

    fields: dict = {"goal": goal}

    for key in _STRING_OR_NULL_FIELDS:
        if key not in proposal:
            continue
        value = proposal[key]
        if value is not None and not isinstance(value, str):
            _fail(f"proposal.{key}は文字列またはnullである必要があります（実際の型: {type(value).__name__}）")
        fields[key] = value

    for key in _LIST_FIELDS:
        if key not in proposal:
            continue
        value = proposal[key]
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            _fail(f"proposal.{key}は文字列のlistである必要があります")
        fields[key] = value

    if "risk_hint" in proposal:
        risk_hint = proposal["risk_hint"]
        if not isinstance(risk_hint, str) or risk_hint not in task_intake.VALID_RISK_HINTS:
            _fail(
                f"proposal.risk_hintが不正です: {risk_hint!r}"
                f"（有効な値: {list(task_intake.VALID_RISK_HINTS)}）"
            )
        fields["risk_hint"] = risk_hint

    return fields


def import_proposal(repo_root: str, raw_text: str) -> task_intake.TaskProposal:
    """Validates `raw_text` (see parse_envelope()) and, only if valid,
    creates a new TaskProposal via the existing, unmodified
    task_intake.create_task() -- the identical function `agent-flow task
    create` already uses. This never approves anything, never starts a
    run, never calls any AI: the result is a PROPOSED proposal (goal is
    required by parse_envelope(), so create_task() never lands in
    DISCUSSING here) sitting exactly where `agent-flow task create`
    would leave it, waiting for a human to `show`/`revise`/`approve` it
    through the existing, unmodified commands."""
    fields = parse_envelope(raw_text)
    return task_intake.create_task(repo_root, **fields)
