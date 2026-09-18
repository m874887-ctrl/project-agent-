"""Static risk triage for a Request Packet -- decides whether a request is
safe to run without a Claude planner and without an AI QA pass.

**No LLM is called from this module, ever.** The whole point is to avoid
spending an AI call just to decide whether to spend AI calls. Everything
here reads the parsed Request Packet plus cheap local facts (which files
exist, whether the configured test command is runnable). `claude_adapter`
and `codex_adapter` are deliberately not imported; a self-test asserts this.

Risk is assigned by a whitelist, not a blacklist:

    risk = MEDIUM if unknowns else LOW      # starting point
    risk = max(risk, *[signal.risk ...])    # signals only ever escalate

so LOW means "every gate was positively proven", never "nothing looked
obviously wrong". A rule that cannot evaluate (missing spec file, absent
information) registers an *unknown*, which by itself blocks LOW. There is
no code path that lowers a risk level.

The three levels differ in actual control flow, not just labelling:
  LOW    -> fast path eligible (planner + QA skipped)
  MEDIUM -> normal baseline workflow
  HIGH   -> baseline workflow AND a forced human approval gate, because
            either the only safety net (tests) is structurally unusable, or
            the blast radius provably exceeds a single module.
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
from dataclasses import dataclass, field
from typing import Optional

from . import config as config_mod

RISK_LOW = "LOW"
RISK_MEDIUM = "MEDIUM"
RISK_HIGH = "HIGH"
_ORDER = {RISK_LOW: 0, RISK_MEDIUM: 1, RISK_HIGH: 2}

# --- rule vocabularies -----------------------------------------------------

VAGUE_DO_NOT_CHANGE = {
    "なし", "特になし", "none", "n/a", "na", "tbd", "-", "?", "未定",
    "適宜", "基本的に", "なるべく", "たぶん", "おまかせ", "お任せ",
}
VAGUE_MARKERS = (
    "適宜", "いい感じ", "よしなに", "たぶん", "かもしれない",
    "検討", "改善全般", "tbd", "どちらでも", "お任せ", "おまかせ",
)
VAGUE_ENUMERATION = ("等", "など")
SCOPE_EXPANDING = (
    "必要な", "関連する", "関連箇所", "その他", "必要に応じ",
)
PUBLIC_BEHAVIOR_TERMS = (
    "api", "インターフェース", "公開", "signature", "シグネチャ", "破壊的",
    "breaking", "後方互換", "backward compat", "仕様変更", "出力形式",
    "スキーマ", "schema", "cli引数", "rename", "リネーム", "廃止", "deprecat",
)
STATE_MODEL_TERMS = (
    "状態遷移", "state machine", "ステートマシン", "データモデル", "data model",
    "永続化", "persist", "セーブデータ", "save data", "マイグレーション",
    "migration", "新規ゲームシステム", "ターン処理",
)
SECURITY_TERMS = (
    "認証", "auth", "token", "秘密", "secret", "credential", "パスワード",
    "password", "権限", "permission", "sudo", "暗号", "crypt", "sanitiz",
    "エスケープ", "injection", "csrf", "xss", "eval(", "subprocess",
    "os.system", "shell=true",
)
ORCHESTRATOR_PATHS = ("tools/agent_flow", "tools/agents", ".agent-flow.json", ".github/")
SPEC_EDIT_VERBS = ("変更", "修正", "更新", "書き換え", "edit", "change", "update", "rewrite")
APPEND_ONLY_TERMS = ("追加", "追記", "append", "新規", "add ")
EXISTING_SCOPE_TERMS = ("既存", "current", "existing")
CREATION_TERMS = ("新規作成", "新規に作成", "を作成する", "を新規", "create", "新設する")

_PATH_TOKEN_RE = re.compile(r"[A-Za-z0-9_\-./]+\.[A-Za-z0-9]{1,6}|[A-Za-z0-9_\-]+/[A-Za-z0-9_\-./]*")


@dataclass(frozen=True)
class Signal:
    rule_id: str
    risk: str
    reason: str
    evidence: str


@dataclass(frozen=True)
class PreflightResult:
    risk: str
    signals: tuple[Signal, ...] = ()
    gates_passed: tuple[str, ...] = ()
    unknowns: tuple[str, ...] = ()
    fast_path_eligible: bool = False

    def to_dict(self) -> dict:
        return {
            "risk": self.risk,
            "fast_path_eligible": self.fast_path_eligible,
            "signals": [
                {"rule_id": s.rule_id, "risk": s.risk, "reason": s.reason, "evidence": s.evidence}
                for s in self.signals
            ],
            "gates_passed": list(self.gates_passed),
            "unknowns": list(self.unknowns),
        }

    def render_md(self, *, run_id: str) -> str:
        lines = [f"# Static Preflight — {run_id}", "", f"## 判定", f"**{self.risk}**",
                 f"（fast path {'可' if self.fast_path_eligible else '不可'}）", ""]
        lines += ["## 判定に使った情報", "LLMは一切呼び出していません。Request Packetの構造と、",
                  "ローカルの静的情報（ファイルの存在・テストコマンドの実行可否）のみを使用しています。", ""]
        if self.signals:
            lines += ["## 昇格シグナル", "", "| rule | risk | 理由 | 根拠 |", "|---|---|---|---|"]
            for s in self.signals:
                lines.append(f"| {s.rule_id} | {s.risk} | {s.reason} | `{s.evidence}` |")
            lines.append("")
        else:
            lines += ["## 昇格シグナル", "なし", ""]
        if self.unknowns:
            lines += ["## 判定不能項目（LOWを阻害）"] + [f"- {u}" for u in self.unknowns] + [""]
        if self.gates_passed:
            lines += ["## 通過したゲート"] + [f"- {g}" for g in self.gates_passed] + [""]
        return "\n".join(lines)


def _normalize(text: str) -> str:
    return (text or "").strip().lower().rstrip("。.、,")


def _all_text(req) -> str:
    parts = [req.goal or "", " ".join(req.requirements or []), req.notes or ""]
    return " ".join(parts).lower()


def _matching_term(haystack: str, terms) -> Optional[str]:
    for term in terms:
        if term in haystack:
            return term
    return None


def _top_level_dirs(repo_root: str) -> set[str]:
    try:
        return {
            name for name in os.listdir(repo_root)
            if os.path.isdir(os.path.join(repo_root, name)) and not name.startswith(".")
        }
    except OSError:
        return set()


def _referenced_paths(req) -> set[str]:
    text = " ".join([req.goal or "", " ".join(req.requirements or []), " ".join(req.do_not_change or []), req.notes or ""])
    return {m.group(0).strip("`'\"") for m in _PATH_TOKEN_RE.finditer(text)}


def _split_sentences(text: str) -> list[str]:
    return [s for s in re.split(r"[\n。]", text or "") if s.strip()]


def _orchestrator_edit_target(req) -> Optional[str]:
    """R07b should escalate only when an orchestrator path is named as an
    actual *change target*, not merely referenced. A path mentioned only
    in do_not_change means "protect it", never "modify it", so
    do_not_change is deliberately excluded from this scan. A path
    mentioned in goal/requirements without any edit verb nearby (same
    sentence/bullet) is a read-only reference (e.g. describing existing
    behaviour for context) -- only a path that co-occurs with an edit verb
    in goal/requirements text counts as a genuine modification target.
    """
    candidate_lines = list(req.requirements or []) + _split_sentences(req.goal or "")
    for line in candidate_lines:
        if not _matching_term(line.lower(), SPEC_EDIT_VERBS):
            continue
        line_paths = _referenced_paths_of([line])
        orchestrator_paths = [p for p in line_paths if any(p.startswith(o) or o in p for o in ORCHESTRATOR_PATHS)]
        if orchestrator_paths:
            return orchestrator_paths[0]
    return None


def _lines_mentioning(lines, path: str) -> list[str]:
    return [line for line in (lines or []) if path in _referenced_paths_of([line])]


def _is_append_only(lines: list[str]) -> bool:
    return bool(lines) and all(_matching_term(line.lower(), APPEND_ONLY_TERMS) for line in lines)


def _is_existing_scoped(lines: list[str]) -> bool:
    return bool(lines) and all(_matching_term(line.lower(), EXISTING_SCOPE_TERMS) for line in lines)


def _vague_enumeration_in_expanding_scope(req) -> Optional[str]:
    """Return the vague enumeration term (等/など) only when it co-occurs
    with a scope-expanding expression on the same line/bullet, meaning the
    combination genuinely opens up the task scope. A bare '等' in a fixed
    enumeration like 'unit test、selftest等' is benign."""
    candidate_lines = (
        list(req.requirements or [])
        + _split_sentences(req.goal or "")
        + _split_sentences(req.notes or "")
    )
    for line in candidate_lines:
        low = line.lower()
        enum_term = _matching_term(low, VAGUE_ENUMERATION)
        if enum_term and _matching_term(low, SCOPE_EXPANDING):
            return enum_term
    return None


def _explicitly_new_paths(req) -> set[str]:
    """R11 should not escalate a path that goal/requirements explicitly
    name as something to *create* -- a missing path is exactly what "create
    a new file" means, not an anomaly. do_not_change is excluded (naming a
    path there is never a creation instruction). Only a path that
    co-occurs with a creation term (as opposed to merely being nearby in
    the same packet) is treated as an intentional new-file target; a path
    mentioned without one still counts as missing, same as before, so a
    typo'd or wrongly-assumed-to-exist reference is still caught.
    """
    new_paths: set[str] = set()
    candidate_lines = list(req.requirements or []) + _split_sentences(req.goal or "")
    for line in candidate_lines:
        if not _matching_term(line.lower(), CREATION_TERMS):
            continue
        new_paths |= _referenced_paths_of([line])
    return new_paths


def evaluate(req, *, repo_root: str, config: dict) -> PreflightResult:
    signals: list[Signal] = []
    unknowns: list[str] = []
    gates: list[str] = []

    def add(rule_id: str, risk: str, reason: str, evidence: str) -> None:
        signals.append(Signal(rule_id=rule_id, risk=risk, reason=reason, evidence=evidence))

    body = _all_text(req)
    referenced = _referenced_paths(req)

    # R03: freeform requests carry no structured guarantees at all.
    if not getattr(req, "is_structured", False):
        add("R03_unstructured", RISK_MEDIUM, "Request Packet形式ではない", "no AGENT-FLOW REQUEST markers")
    else:
        gates.append("R03: Request Packet形式である")

    # R01: design_status must be exactly "confirmed".
    if _normalize(req.design_status or "") != "confirmed":
        add("R01_design_status", RISK_MEDIUM, "design_statusがconfirmedではない", str(req.design_status))
    else:
        gates.append("R01: design_status = confirmed")

    # R02: do_not_change must be present and specific.
    dnc = [d for d in (req.do_not_change or []) if d and d.strip()]
    if not dnc:
        add("R02a_do_not_change_empty", RISK_MEDIUM, "do_not_changeが空", "[]")
    else:
        vague = [d for d in dnc if _normalize(d) in VAGUE_DO_NOT_CHANGE or len(d.strip()) < 4]
        if vague:
            add("R02b_do_not_change_vague", RISK_MEDIUM, "do_not_changeが曖昧または短すぎる", vague[0])
        else:
            gates.append(f"R02: do_not_changeが{len(dnc)}件、いずれも具体的")

    # R04: breadth. Distinct existing top-level dirs mentioned, and sheer
    # requirement count, both proxy for blast radius. When all work stays
    # within a single top-level dir, requirement count alone is a weak
    # complexity signal — other rules (R05–R11) catch genuine risk — so
    # req_count triggers R04b only when it co-occurs with multi-dir scope.
    top_dirs = _top_level_dirs(repo_root)
    touched = {p.split("/")[0] for p in referenced if "/" in p} & top_dirs
    req_count = len(req.requirements or [])
    if len(touched) >= 3 or req_count >= 10:
        add("R04a_breadth_high", RISK_HIGH, "複数モジュールに大きく跨る", f"dirs={sorted(touched)} requirements={req_count}")
    elif len(touched) >= 2 or (req_count >= 6 and len(touched) >= 2) or len(req.goal or "") > 1200:
        add("R04b_breadth_medium", RISK_MEDIUM, "対象範囲がやや広い", f"dirs={sorted(touched)} requirements={req_count}")
    else:
        gates.append(f"R04: 対象範囲が限定的（dirs={sorted(touched) or '単一/不明'} requirements={req_count}）")

    # R05/R06/R07a: categories whose blast radius is not containable by a
    # local test run, so they must not skip planner review.
    for rule_id, terms, label in (
        ("R05_public_behavior", PUBLIC_BEHAVIOR_TERMS, "public behaviorが変わる可能性"),
        ("R06_state_model", STATE_MODEL_TERMS, "state model変更の可能性"),
        ("R07a_security", SECURITY_TERMS, "security-sensitive"),
    ):
        hit = _matching_term(body, terms)
        if hit:
            add(rule_id, RISK_HIGH, label, hit)

    # R07b: modifying the orchestrator itself (not merely referencing it --
    # see _orchestrator_edit_target's docstring).
    orchestrator_hit = _orchestrator_edit_target(req)
    if orchestrator_hit:
        add("R07b_orchestrator", RISK_HIGH, "オーケストレーター自身の改変", orchestrator_hit)

    # R08: tests are the only safety net once planner and QA are skipped.
    test_cmd = (config.get("commands", {}) or {}).get("test")
    if not test_cmd or not str(test_cmd).strip():
        add("R08a_no_test_command", RISK_HIGH, "test commandが未設定", str(test_cmd))
    else:
        try:
            executable = shlex.split(str(test_cmd))[0]
        except ValueError:
            executable = ""
        if not executable:
            add("R08a_no_test_command", RISK_HIGH, "test commandを解釈できない", str(test_cmd))
        elif shutil.which(executable) is None:
            add("R08b_test_command_missing", RISK_HIGH, "test commandが実行できない", executable)
        else:
            gates.append(f"R08: test command実行可能（{executable}）")

    # R09: conflicts with the canonical spec.
    spec_name = config_mod.spec_reference_path(repo_root, config)
    spec_exists = os.path.exists(os.path.join(repo_root, spec_name))
    if not spec_exists:
        unknowns.append(f"canonical spec `{spec_name}` が存在せず、競合判定ができない")
    else:
        gates.append(f"R09: canonical spec `{spec_name}` を確認可能")
        spec_lower = spec_name.lower()
        for line in list(req.requirements or []) + [req.goal or ""]:
            low = line.lower()
            if spec_lower in low and _matching_term(low, SPEC_EDIT_VERBS):
                add("R09b_spec_edit", RISK_HIGH, "canonical specの書き換え要求", line.strip()[:80])
                break
    # R09c: same-file mentions in both requirements and do_not_change are
    # only a real contradiction when the scopes actually collide. "add a
    # new test, don't touch the existing ones" is a normal, safe pattern --
    # both sides talk about the same file but not the same content, so it
    # is not flagged. Anything else involving the same path (a blanket
    # do_not_change against non-append-only requirements) stays HIGH.
    overlap = {p for p in _referenced_paths_of(req.requirements)} & {p for p in _referenced_paths_of(req.do_not_change)}
    true_contradictions = set()
    for path in overlap:
        req_lines = _lines_mentioning(req.requirements, path)
        dnc_lines = _lines_mentioning(req.do_not_change, path)
        if _is_append_only(req_lines) and _is_existing_scoped(dnc_lines):
            continue
        true_contradictions.add(path)
    if true_contradictions:
        add("R09c_self_contradiction", RISK_HIGH, "requirementsとdo_not_changeが同じ対象を指している",
            sorted(true_contradictions)[0])

    # R10: the request itself must be legible.
    goal = (req.goal or "").strip()
    if not goal:
        add("R10a_empty_goal", RISK_HIGH, "goalが空", "")
    elif len(goal) < 30 and not req.requirements:
        add("R10b_thin_goal", RISK_MEDIUM, "goalが短くrequirementsも無い", goal[:40])
    vague_hit = _matching_term(body, VAGUE_MARKERS)
    if vague_hit:
        add("R10c_vague_marker", RISK_MEDIUM, "曖昧な表現が含まれる", vague_hit)
    elif not vague_hit:
        enum_hit = _vague_enumeration_in_expanding_scope(req)
        if enum_hit:
            add("R10c_vague_marker", RISK_MEDIUM, "曖昧な表現が含まれる", enum_hit)

    # R11: a named file that does not exist means new-module creation, which
    # is exactly the kind of open-ended work a planner should scope first.
    # Only paths that look repo-relative are considered, so an incidental
    # mention like "subtract(5, 3)" is not mistaken for a missing file.
    missing = sorted(
        p for p in referenced
        if ("/" in p or "." in p) and not os.path.exists(os.path.join(repo_root, p))
    )
    repo_relative_missing = [p for p in missing if p.split("/")[0] in top_dirs or "/" in p]
    explicitly_new = _explicitly_new_paths(req)
    unexplained_missing = [p for p in repo_relative_missing if p not in explicitly_new]
    if unexplained_missing:
        add("R11_missing_path", RISK_MEDIUM, "要求が名指しするパスが存在しない", unexplained_missing[0])

    # R12: opt-in dirty-worktree gate (disabled by default; hex-front is
    # permanently dirty by design, so this would otherwise never allow LOW).
    threshold = (config.get("preflight", {}) or {}).get("dirty_worktree_medium_threshold")
    if threshold is not None:
        from . import gitutil
        try:
            dirty = len(gitutil.status_paths(repo_root))
            if dirty > int(threshold):
                add("R12_dirty_worktree", RISK_MEDIUM, "作業ツリーの未コミット変更が多い", f"{dirty} paths")
        except Exception:
            unknowns.append("git statusを取得できず、作業ツリーの状態を判定できない")

    risk = RISK_MEDIUM if unknowns else RISK_LOW
    for signal in signals:
        if _ORDER[signal.risk] > _ORDER[risk]:
            risk = signal.risk

    return PreflightResult(
        risk=risk,
        signals=tuple(signals),
        gates_passed=tuple(gates),
        unknowns=tuple(unknowns),
        fast_path_eligible=(risk == RISK_LOW),
    )


def _referenced_paths_of(items) -> set[str]:
    text = " ".join(items or [])
    return {m.group(0).strip("`'\"") for m in _PATH_TOKEN_RE.finditer(text)}
