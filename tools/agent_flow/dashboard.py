"""Minimal read-only Local Dashboard (v0.9).

`agent-flow dashboard` starts a tiny HTTP server (Python stdlib only --
no new pip/npm dependency) bound to 127.0.0.1 by default so a human can
*look at* what agent-flow has already produced -- run list, per-run
pipeline/metrics/context/test/preprocessor state, and raw artifact
files -- without touching a terminal or a text editor. It does not
start runs, does not call any AI, does not touch git, and does not
write anything: every route here is a GET that only reads files already
under `docs/agent_runs/<run_id>/` (via runstore.py) or runs the
existing read-only `doctor` checks. There is no do_POST/PUT/DELETE
handler at all -- http.server's BaseHTTPRequestHandler answers those
with 501 Unsupported Method automatically.

Source of truth is always the run directory on disk; this module keeps
no state of its own and never imports claude_adapter/codex_adapter or
any git-mutating helper.

Security model, concretely:
  - bind address defaults to 127.0.0.1 (loopback only). A non-loopback
    host (anything that is not 127.0.0.0/8, ::1, or the literal
    "localhost") is refused unless the caller also passes
    --allow-remote -- this dashboard has no authentication and no
    artifact redaction, so binding it to a LAN-reachable address is a
    self-responsibility opt-in, never an accident (v0.8.7 release
    hardening; see is_loopback_host()/RemoteBindRefused below).
  - every artifact byte written into an HTTP response is
    html.escape()'d before being placed inside a <pre> block -- an
    artifact's content is never interpreted as HTML/JS, no matter what
    it contains.
  - a requested run_id must be an exact, unmodified match against
    runstore.list_runs() (no traversal via the run_id segment); a
    requested artifact filename must contain no path separators and
    must be an exact match against a real file already listed via
    os.listdir() of that run's own directory (no traversal via the
    filename segment, no serving of anything outside that directory,
    no guessing at "expected" filenames that could miss real files or
    accidentally accept synthetic ones).
"""
from __future__ import annotations

import html
import http.server
import ipaddress
import json
import os
import re
import urllib.parse
from typing import Optional

from . import doctor, metrics as metrics_mod, runstore

HOST_DEFAULT = "127.0.0.1"
PORT_DEFAULT = 8765

_LOOPBACK_HOSTNAMES = {"localhost"}


def is_loopback_host(host: str) -> bool:
    """True only for 127.0.0.0/8, ::1, or the literal "localhost" --
    never resolved via DNS (a hostname that merely happens to resolve
    to loopback on one machine is not a safe basis for a security
    decision that must hold everywhere this runs). Anything else
    (0.0.0.0, a LAN IP, a machine hostname, "*") is non-loopback and
    requires --allow-remote."""
    if host in _LOOPBACK_HOSTNAMES:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class RemoteBindRefused(Exception):
    """Raised by create_server()/run_dashboard() when asked to bind a
    non-loopback host without --allow-remote. Carries the offending
    host so the caller (cli.py) can render refusal_message(host)."""

    def __init__(self, host: str):
        self.host = host
        super().__init__(f"non-loopback bind refused without --allow-remote: {host}")


def refusal_message(host: str) -> str:
    return (
        f"Dashboardのbindを拒否しました（host={host}はloopbackではありません）。\n"
        "  - Dashboard has no authentication\n"
        "  - run artifacts may contain sensitive information\n"
        "  - remote exposure requires --allow-remote\n"
        "\n"
        "Dashboardは認証を持たず、run artifactの内容（Request/実装内容/テスト結果等）を\n"
        "redactionせずそのまま表示します。LANや他ホストからアクセスさせる意図がある場合の\n"
        "み、自己責任の上で明示的に --allow-remote を指定してください:\n"
        f"  ./tools/agent-flow dashboard --host {host} --allow-remote\n"
        "通常はlocalhost（既定の127.0.0.1）での利用を推奨します。"
    )

UNKNOWN = "unknown"

PIPELINE_STEPS = ("new", "context_reduce", "implement", "tests", "qa", "escalate", "reconcile", "report")
PIPELINE_LABELS = {
    "new": "Request", "context_reduce": "Context Reduction", "implement": "Implementation",
    "tests": "Tests", "qa": "QA", "escalate": "Escalation", "reconcile": "Reconcile", "report": "Report",
}

_TEST_COMMAND_LOG_RE = re.compile(r"^=== (.+?) \(", re.MULTILINE)


def esc(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _is_unknown(value) -> bool:
    return value is None or value == UNKNOWN or value == metrics_mod.UNKNOWN


def fmt_value(value) -> str:
    """Renders a scalar. `unknown`/None is always shown as a visibly
    distinct literal, never blank and never 0 -- see the module-level
    "never invent a number" rule already used across metrics.py/
    context_reducer.py/benchmark.py."""
    if _is_unknown(value):
        return '<span class="tag tag-unknown">unknown</span>'
    return esc(value)


def fmt_provenance_value(entry: Optional[dict]) -> str:
    """entry is a benchmark.ContextValue-shaped dict ({"value", "provenance"})
    or None (field never recorded for this run, e.g. local_processing_input/
    cloud_input on a plain context-reduce result -- that is an honest
    "not recorded", not a synonym for unknown/0)."""
    if entry is None:
        return '<span class="tag tag-unknown">not recorded</span>'
    value = entry.get("value")
    provenance = entry.get("provenance", "unknown")
    cls = f"tag-{provenance}" if provenance in ("measured", "estimated", "derived", "unknown") else "tag-unknown"
    return f"{fmt_value(value)} <span class=\"tag {cls}\">{esc(provenance)}</span>"


def _run_title(meta: dict, run_id: str) -> str:
    title = meta.get("request_title")
    if title:
        return title
    # run_id shape: YYYY-MM-DD_HHMMSS_slug -- fall back to the slug part
    # rather than "unknown" when no Request Packet title was ever parsed.
    parts = run_id.split("_", 2)
    return parts[2] if len(parts) == 3 else run_id


def list_run_summaries(repo_root: str) -> list:
    """One row per run, newest first. Uses allow_log_scan=False (fast,
    metadata-only) since this listing can cover many runs -- the detail
    page re-collects with log scanning enabled for full accuracy."""
    rows = []
    for run_id in reversed(runstore.list_runs(repo_root)):
        try:
            meta = runstore.load_metadata(repo_root, run_id)
        except (OSError, json.JSONDecodeError) as exc:
            rows.append({
                "run_id": run_id, "title": run_id, "timestamp": UNKNOWN, "final_status": UNKNOWN,
                "executor": UNKNOWN, "model": UNKNOWN, "task_class": UNKNOWN,
                "corrupt": True, "corrupt_reason": str(exc),
            })
            continue
        row_metrics = metrics_mod.collect_run(repo_root, run_id, allow_log_scan=False)
        rows.append({
            "run_id": run_id,
            "title": _run_title(meta, run_id),
            "timestamp": meta.get("created_at", UNKNOWN),
            "final_status": row_metrics.get("task_result"),
            "executor": meta.get("executor") or UNKNOWN,
            "model": row_metrics.get("observed_models"),
            "task_class": meta.get("preflight_risk") or UNKNOWN,
            "corrupt": False,
        })
    return rows


def _read_json_artifact(repo_root: str, run_id: str, filename: str) -> Optional[dict]:
    text = runstore.read_run_file(repo_root, run_id, filename)
    if text is None:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def _pipeline_state(repo_root: str, run_id: str, meta: dict, row_metrics) -> list:
    steps_recorded = meta.get("steps", {}) or {}
    out = []
    for key in PIPELINE_STEPS:
        if key == "context_reduce":
            exists = runstore.read_run_file(repo_root, run_id, "context_candidates.json") is not None
            status = "record exists" if exists else "not run"
        elif key == "tests":
            attempts = row_metrics.get("test_attempts")
            if _is_unknown(attempts):
                status = "no test attempts recorded"
            else:
                status = f"{attempts} attempt(s), last={row_metrics.get('final_test_result')}"
        elif key == "escalate":
            escalation = meta.get("escalation") or {}
            if not escalation:
                status = "not a candidate"
            else:
                bits = [
                    f"candidate={escalation.get('candidate', False)}",
                    f"approved={escalation.get('approved', False)}",
                    f"executed={escalation.get('executed', False)}",
                ]
                recorded = steps_recorded.get("escalate")
                if recorded:
                    bits.append(f"step={recorded.get('status')}")
                status = ", ".join(bits)
        elif key == "reconcile":
            count = row_metrics.get("reconcile_count")
            status = "not run" if (_is_unknown(count) or not count) else f"result={row_metrics.get('reconcile_result')}"
        else:
            recorded = steps_recorded.get(key)
            status = recorded.get("status") if recorded else "not recorded"
        out.append({"key": key, "label": PIPELINE_LABELS[key], "status": status})
    return out


def _test_command_from_log(text: Optional[str]) -> str:
    if not text:
        return UNKNOWN
    match = _TEST_COMMAND_LOG_RE.search(text)
    return match.group(1) if match else UNKNOWN


def _local_preprocessor_view(repo_root: str, run_id: str) -> Optional[dict]:
    raw_text = runstore.read_run_file(repo_root, run_id, "preprocessed_log.json")
    if raw_text is None:
        return None
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError:
        return {"parse_error": True}
    raw_bytes = data.get("original_bytes")
    structured_bytes = len(raw_text.encode("utf-8"))  # measured directly from what's on disk right now
    ratio = UNKNOWN
    if isinstance(raw_bytes, int) and raw_bytes > 0:
        ratio = round(structured_bytes / raw_bytes, 3)
    findings = data.get("findings", [])
    evidence_count = sum(len(f.get("evidence", [])) for f in findings)
    return {
        "source": data.get("source", UNKNOWN),
        "raw_bytes": raw_bytes if raw_bytes is not None else UNKNOWN,
        "structured_bytes": structured_bytes,
        "ratio": ratio,
        "findings_count": len(findings),
        "findings_truncated": data.get("findings_truncated", False),
        "evidence_count": evidence_count,
        "enhancement_tier_used": data.get("enhancement_tier_used"),
        "notes": data.get("notes", []),
    }


def run_detail(repo_root: str, run_id: str) -> Optional[dict]:
    if run_id not in runstore.list_runs(repo_root):
        return None
    try:
        meta = runstore.load_metadata(repo_root, run_id)
    except (OSError, json.JSONDecodeError) as exc:
        return {"run_id": run_id, "corrupt": True, "corrupt_reason": str(exc)}

    row_metrics = metrics_mod.collect_run(repo_root, run_id, allow_log_scan=True)
    context_data = _read_json_artifact(repo_root, run_id, "context_candidates.json")
    tests_log = runstore.read_run_file(repo_root, run_id, "tests.log")

    run_directory = runstore.run_dir(repo_root, run_id)
    try:
        artifact_names = sorted(
            name for name in os.listdir(run_directory) if os.path.isfile(os.path.join(run_directory, name))
        )
    except OSError:
        artifact_names = []

    return {
        "run_id": run_id,
        "corrupt": False,
        "title": _run_title(meta, run_id),
        "timestamp": meta.get("created_at", UNKNOWN),
        "meta": meta,
        "metrics": row_metrics,
        "pipeline": _pipeline_state(repo_root, run_id, meta, row_metrics),
        "context": context_data,
        "test_command": _test_command_from_log(tests_log),
        "local_preprocessor": _local_preprocessor_view(repo_root, run_id),
        "artifact_names": artifact_names,
    }


def resolve_artifact_path(repo_root: str, run_id: str, filename: str) -> Optional[str]:
    """Only ever resolves to a real file that is: (a) inside a run_id
    that genuinely exists per runstore.list_runs(), (b) a bare filename
    with no path separators/parent-dir components, and (c) actually
    present in that exact run directory right now (os.listdir(), not a
    static allowlist -- so a real artifact is never missed and nothing
    outside the directory is ever reachable, even via a symlink)."""
    if run_id not in runstore.list_runs(repo_root):
        return None
    if not filename or "/" in filename or "\\" in filename or filename in (".", ".."):
        return None
    run_directory = runstore.run_dir(repo_root, run_id)
    real_run_dir = os.path.realpath(run_directory)
    candidate = os.path.realpath(os.path.join(run_directory, filename))
    if os.path.commonpath([real_run_dir, candidate]) != real_run_dir:
        return None
    if not os.path.isfile(candidate):
        return None
    return candidate


PAGE_STYLE = """
body { font-family: -apple-system, "Segoe UI", sans-serif; margin: 0; padding: 0; background: #f7f7f8; color: #1a1a1a; }
header { background: #20242c; color: #fff; padding: 12px 20px; }
header a { color: #fff; margin-right: 16px; text-decoration: none; font-weight: 600; }
header .subtitle { color: #9aa4b2; font-size: 12px; margin-top: 2px; }
main { padding: 20px; max-width: 1100px; margin: 0 auto; }
table { border-collapse: collapse; width: 100%; background: #fff; }
th, td { border: 1px solid #ddd; padding: 6px 10px; font-size: 13px; text-align: left; vertical-align: top; }
th { background: #eef0f3; }
a { color: #1a5fb4; }
section { background: #fff; border: 1px solid #ddd; border-radius: 6px; padding: 14px 18px; margin-bottom: 16px; }
section h2 { margin-top: 0; font-size: 15px; }
.tag { display: inline-block; font-size: 10px; padding: 1px 6px; border-radius: 10px; margin-left: 4px; font-weight: 600; }
.tag-measured { background: #dff3e3; color: #1e6b34; }
.tag-estimated { background: #fff2cc; color: #8a6d00; }
.tag-derived { background: #e0e7ff; color: #33359e; }
.tag-unknown { background: #eee; color: #666; }
pre.artifact { background: #1e1e1e; color: #ddd; padding: 12px; overflow-x: auto; white-space: pre-wrap; word-break: break-word; font-size: 12px; }
.status-ok { color: #1e6b34; font-weight: 600; }
.status-fail { color: #a3181d; font-weight: 600; }
.pill { display: inline-block; padding: 2px 8px; border-radius: 10px; background: #eef0f3; font-size: 12px; }
"""


def _page(title: str, body: str) -> str:
    return (
        "<!doctype html><html><head><meta charset=\"utf-8\">"
        f"<title>{esc(title)}</title><style>{PAGE_STYLE}</style></head><body>"
        "<header><a href=\"/\">agent-flow dashboard</a><a href=\"/doctor\">doctor</a>"
        "<div class=\"subtitle\">read-only local viewer -- no run start, no AI call, no git mutation</div></header>"
        f"<main>{body}</main></body></html>"
    )


def render_run_list(repo_root: str) -> str:
    rows = list_run_summaries(repo_root)
    if not rows:
        return _page("agent-flow dashboard", "<p>No agent-flow runs found.</p>")
    body = ["<h1>Runs</h1><table><tr><th>run id</th><th>title</th><th>timestamp</th>"
            "<th>final status</th><th>executor/model</th><th>task class</th></tr>"]
    for r in rows:
        if r["corrupt"]:
            body.append(
                f"<tr><td>{esc(r['run_id'])}</td><td colspan=5>"
                f"<span class='tag tag-unknown'>metadata unreadable</span> {esc(r['corrupt_reason'])}</td></tr>"
            )
            continue
        link = f"/run/{urllib.parse.quote(r['run_id'])}"
        body.append(
            "<tr>"
            f"<td><a href=\"{link}\">{esc(r['run_id'])}</a></td>"
            f"<td>{esc(r['title'])}</td>"
            f"<td>{fmt_value(r['timestamp'])}</td>"
            f"<td>{fmt_value(r['final_status'])}</td>"
            f"<td>{fmt_value(r['executor'])} / {fmt_value(r['model'])}</td>"
            f"<td>{fmt_value(r['task_class'])}</td>"
            "</tr>"
        )
    body.append("</table>")
    return _page("agent-flow dashboard", "".join(body))


def _render_overview(detail: dict) -> str:
    m = detail["metrics"]
    return (
        "<section><h2>Overview</h2><table>"
        f"<tr><th>status</th><td>{fmt_value(m.get('task_result'))}</td></tr>"
        f"<tr><th>risk/task class</th><td>{fmt_value(detail['meta'].get('preflight_risk'))}</td></tr>"
        f"<tr><th>executor</th><td>{fmt_value(m.get('executor'))}</td></tr>"
        f"<tr><th>requested model</th><td>{fmt_value(m.get('requested_models'))}</td></tr>"
        f"<tr><th>actual model</th><td>{fmt_value(m.get('observed_models'))}</td></tr>"
        f"<tr><th>AI invocation count</th><td>{fmt_value(m.get('ai_invocation_total'))}</td></tr>"
        f"<tr><th>total cost (USD)</th><td>{fmt_value(m.get('total_cost_usd'))}</td></tr>"
        f"<tr><th>elapsed (seconds)</th><td>{fmt_value(m.get('elapsed_seconds'))}</td></tr>"
        f"<tr><th>human interventions</th><td>{fmt_value(m.get('human_total_interventions'))}</td></tr>"
        "</table></section>"
    )


def _render_pipeline(detail: dict) -> str:
    rows = "".join(
        f"<tr><td>{esc(s['label'])}</td><td>{fmt_value(s['status'])}</td></tr>" for s in detail["pipeline"]
    )
    return f"<section><h2>Pipeline</h2><table><tr><th>step</th><th>status</th></tr>{rows}</table></section>"


def _render_context(detail: dict) -> str:
    ctx = detail["context"]
    if ctx is None:
        return "<section><h2>Context</h2><p>context-reduce has not been run for this run yet.</p></section>"
    figures = ctx.get("accounting_figures", {}) or {}
    acc = ctx.get("context_accounting", {}) or {}
    rows = [
        ("repository total (bytes, reference only)", f"{fmt_value(figures.get('repository_total_bytes'))} <span class='tag tag-measured'>measured</span>"),
        ("raw candidate context", fmt_provenance_value(acc.get("raw_candidate_context"))),
        ("deterministic filtered context", fmt_provenance_value(acc.get("deterministic_filtered_context"))),
        ("local processing input", fmt_provenance_value(acc.get("local_processing_input"))),
        ("local processing output", fmt_provenance_value(acc.get("local_processing_output"))),
        ("cloud input", fmt_provenance_value(acc.get("cloud_input"))),
        ("avoided context", fmt_provenance_value(acc.get("avoided_context"))),
    ]
    body = "".join(f"<tr><th>{esc(label)}</th><td>{value}</td></tr>" for label, value in rows)
    return f"<section><h2>Context</h2><table>{body}</table></section>"


def _render_tests(detail: dict) -> str:
    m = detail["metrics"]
    return (
        "<section><h2>Tests</h2><table>"
        f"<tr><th>test command (from tests.log)</th><td>{fmt_value(detail['test_command'])}</td></tr>"
        f"<tr><th>latest result</th><td>{fmt_value(m.get('final_test_result'))}</td></tr>"
        f"<tr><th>passed</th><td>{fmt_value(m.get('tests_passed'))}</td></tr>"
        f"<tr><th>failed</th><td>{fmt_value(m.get('tests_failed'))}</td></tr>"
        f"<tr><th>test attempts (this run)</th><td>{fmt_value(m.get('test_attempts'))}</td></tr>"
        "</table></section>"
    )


def _render_model_cost(detail: dict) -> str:
    m = detail["metrics"]
    return (
        "<section><h2>Model / Cost</h2><table>"
        f"<tr><th>invocation count</th><td>{fmt_value(m.get('ai_invocation_total'))}</td></tr>"
        f"<tr><th>requested model</th><td>{fmt_value(m.get('requested_models'))}</td></tr>"
        f"<tr><th>actual model</th><td>{fmt_value(m.get('observed_models'))}</td></tr>"
        f"<tr><th>total cost (USD)</th><td>{fmt_value(m.get('total_cost_usd'))}</td></tr>"
        f"<tr><th>input tokens</th><td>{fmt_value(m.get('input_tokens'))}</td></tr>"
        f"<tr><th>output tokens</th><td>{fmt_value(m.get('output_tokens'))}</td></tr>"
        f"<tr><th>cache read input tokens</th><td>{fmt_value(m.get('cache_read_input_tokens'))}</td></tr>"
        f"<tr><th>cache creation input tokens</th><td>{fmt_value(m.get('cache_creation_input_tokens'))}</td></tr>"
        "</table></section>"
    )


def _render_local_preprocessor(detail: dict) -> str:
    lp = detail["local_preprocessor"]
    if lp is None:
        return "<section><h2>Local Preprocessor</h2><p>preprocess-log has not been run for this run yet.</p></section>"
    if lp.get("parse_error"):
        return "<section><h2>Local Preprocessor</h2><p>preprocessed_log.json exists but could not be parsed as JSON.</p></section>"
    ratio_html = fmt_value(lp["ratio"])
    if lp["ratio"] != UNKNOWN and isinstance(lp["ratio"], (int, float)) and lp["ratio"] > 1:
        ratio_html += " <span class='tag tag-unknown'>structured output is LARGER than raw log</span>"
    return (
        "<section><h2>Local Preprocessor</h2><table>"
        f"<tr><th>source</th><td>{fmt_value(lp['source'])}</td></tr>"
        f"<tr><th>raw bytes</th><td>{fmt_value(lp['raw_bytes'])} <span class='tag tag-measured'>measured</span></td></tr>"
        f"<tr><th>structured bytes</th><td>{fmt_value(lp['structured_bytes'])} <span class='tag tag-measured'>measured</span></td></tr>"
        f"<tr><th>compression ratio (structured/raw)</th><td>{ratio_html} <span class='tag tag-derived'>derived</span></td></tr>"
        f"<tr><th>findings</th><td>{fmt_value(lp['findings_count'])} (truncated={esc(lp['findings_truncated'])})</td></tr>"
        f"<tr><th>evidence count</th><td>{fmt_value(lp['evidence_count'])}</td></tr>"
        "</table></section>"
    )


def _render_artifacts(detail: dict) -> str:
    run_id = detail["run_id"]
    if not detail["artifact_names"]:
        return "<section><h2>Artifacts</h2><p>No files in this run directory.</p></section>"
    items = "".join(
        f"<li><a href=\"/run/{urllib.parse.quote(run_id)}/artifact/{urllib.parse.quote(name)}\">{esc(name)}</a></li>"
        for name in detail["artifact_names"]
    )
    return f"<section><h2>Artifacts</h2><ul>{items}</ul></section>"


def render_run_detail(detail: dict) -> str:
    if detail["corrupt"]:
        return _page(detail["run_id"], f"<p>metadata.json could not be read: {esc(detail['corrupt_reason'])}</p>")
    body = (
        f"<h1>{esc(detail['title'])}</h1><p class=\"pill\">{esc(detail['run_id'])}</p>"
        + _render_overview(detail) + _render_pipeline(detail) + _render_context(detail)
        + _render_tests(detail) + _render_model_cost(detail) + _render_local_preprocessor(detail)
        + _render_artifacts(detail)
    )
    return _page(detail["title"], body)


def render_artifact(run_id: str, filename: str, content: str) -> str:
    body = (
        f"<p><a href=\"/run/{urllib.parse.quote(run_id)}\">&laquo; back to {esc(run_id)}</a></p>"
        f"<h1>{esc(filename)}</h1><pre class=\"artifact\">{esc(content)}</pre>"
    )
    return _page(filename, body)


def render_not_found(message: str = "Not found.") -> str:
    return _page("Not found", f"<p>{esc(message)}</p>")


def render_doctor_page(repo_root: str) -> str:
    report = doctor.run_doctor(repo_root)
    row_parts = []
    for c in report.checks:
        found_html = "<span class='status-ok'>OK</span>" if c.found else "<span class='status-fail'>--</span>"
        notes_html = "; ".join(esc(n) for n in c.notes)
        row_parts.append(
            f"<tr><td>{esc(c.category)}</td><td>{esc(c.name)}</td><td>{found_html}</td>"
            f"<td>{esc(c.detail)}</td><td>{notes_html}</td></tr>"
        )
    rows = "".join(row_parts)
    body = (
        "<h1>Environment Doctor</h1>"
        "<p>Read-only, re-run fresh on every page load (git/python/node/npm/ripgrep/claude/codex "
        "version probes + a PATH check / short TCP probe for any configured local runtime). "
        "Nothing is installed or changed.</p>"
        f"<table><tr><th>category</th><th>check</th><th>found</th><th>detail</th><th>notes</th></tr>{rows}</table>"
    )
    return _page("agent-flow doctor", body)


class _DashboardRequestHandler(http.server.BaseHTTPRequestHandler):
    server_version = "agent-flow-dashboard/0.1"
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):  # noqa: A002 -- stdlib signature
        pass  # keep terminal/test output quiet; nothing sensitive would be logged either way

    def _send(self, status: int, body: str) -> None:
        encoded = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(encoded)

    def do_GET(self) -> None:  # noqa: N802 -- stdlib method name
        repo_root = self.server.agent_flow_repo_root  # type: ignore[attr-defined]
        try:
            parsed = urllib.parse.urlsplit(self.path)
            parts = [p for p in parsed.path.split("/") if p != ""]

            if not parts:
                self._send(200, render_run_list(repo_root))
                return
            if parts == ["doctor"]:
                self._send(200, render_doctor_page(repo_root))
                return
            if len(parts) == 2 and parts[0] == "run":
                run_id = urllib.parse.unquote(parts[1])
                detail = run_detail(repo_root, run_id)
                if detail is None:
                    self._send(404, render_not_found(f"run not found: {run_id}"))
                    return
                self._send(200, render_run_detail(detail))
                return
            if len(parts) == 4 and parts[0] == "run" and parts[2] == "artifact":
                run_id = urllib.parse.unquote(parts[1])
                filename = urllib.parse.unquote(parts[3])
                path = resolve_artifact_path(repo_root, run_id, filename)
                if path is None:
                    self._send(404, render_not_found("artifact not found"))
                    return
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    content = f.read()
                self._send(200, render_artifact(run_id, filename, content))
                return
            self._send(404, render_not_found())
        except Exception as exc:  # noqa: BLE001 -- one bad request must never kill the server thread
            self._send(500, render_not_found(f"internal error: {exc}"))


class DashboardServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, handler_class, *, repo_root: str):
        super().__init__(server_address, handler_class)
        self.agent_flow_repo_root = repo_root


def create_server(
    repo_root: str, *, host: str = HOST_DEFAULT, port: int = PORT_DEFAULT, allow_remote: bool = False,
) -> DashboardServer:
    """Raises RemoteBindRefused if `host` is not loopback and
    `allow_remote` is not explicitly True -- checked before the socket
    is ever opened, so a rejected call binds nothing at all."""
    if not is_loopback_host(host) and not allow_remote:
        raise RemoteBindRefused(host)
    return DashboardServer((host, port), _DashboardRequestHandler, repo_root=repo_root)


def run_dashboard(
    repo_root: str, *, host: str = HOST_DEFAULT, port: int = PORT_DEFAULT, allow_remote: bool = False,
) -> None:
    httpd = create_server(repo_root, host=host, port=port, allow_remote=allow_remote)
    try:
        httpd.serve_forever()
    finally:
        httpd.server_close()
