"""Markdown rendering for every file agent-flow writes into a run directory.

Kept deliberately low-tech (plain string formatting, no template engine
dependency) since these are short, fixed-shape documents.
"""
from __future__ import annotations

import os
import re
from typing import Optional

from . import config as _config


def spec_reference_path(repo_root: str, config: Optional[dict] = None) -> str:
    """The canonical spec file, per the project's .agent-flow.json
    `context.rules` chain (first existing candidate wins; defaults to
    GAME_RULES.md -> DESIGN.md, matching this project before any config
    file existed). Never creates the file -- only reports which one to
    reference."""
    if config is None:
        config = _config.load_config(repo_root)
    return _config.spec_reference_path(repo_root, config)


# ---------------------------------------------------------------------------
# new: request.md / baseline.md
# ---------------------------------------------------------------------------

def render_request_md(*, run_id: str, request_text: str, created_at: str) -> str:
    return f"""# Request — {run_id}

## ユーザー要求
{request_text}

## 作成日時
{created_at}
"""


def render_baseline_md(
    *, run_id: str, branch: str, head: str, status_short: str, diff_stat: str
) -> str:
    status_block = status_short or "(クリーン)"
    diff_block = diff_stat or "(差分なし)"
    return f"""# Baseline — {run_id}

このrun開始**前**の状態のスナップショット。以後の各段階が生成する差分は、
ここに記録された内容との比較でのみ「このrunによる変更」と判断できる。

## 開始branch
{branch}

## 開始HEAD
{head}

## 開始時 git status --short
```
{status_block}
```

## 開始時 git diff --stat
```
{diff_block}
```
"""


# ---------------------------------------------------------------------------
# plan: prompt fed to the Claude planner
# ---------------------------------------------------------------------------

PLAN_REQUIRED_HEADINGS = [
    "要求の解釈",
    "変更対象ファイル候補",
    "関連関数",
    "利用すべき既存API",
    "変更してはいけない部分",
    "追加すべきテスト",
    "仕様上の不明点",
    "実装難易度",
    "推奨executor",
]


def render_planner_prompt(
    *, run_id: str, request_text: str, repo_root: str, run_dir_rel: str
) -> str:
    spec_ref = spec_reference_path(repo_root)
    headings = "\n".join(f"## {h}" for h in PLAN_REQUIRED_HEADINGS)
    return f"""あなたはこのリポジトリの実装計画を立てる「planner / triage」役です。
今は実装しないでください。調査と判断のみを行い、結果をファイルに書いてください。

# 今回の要求
{request_text}

# 最初に読むべきファイル（この順で）
1. `docs/AI_HANDOFF.md`
2. `docs/agent_reports/STATUS.md`
3. `docs/agent_reports/codex/latest.md`
4. `{spec_ref}` （ゲーム仕様。正本として扱い、書き換えないこと）
5. 上記から関連すると判断したコード・テスト（`dist/*.mjs`, `tests/*.test.mjs`）

# あなたが行うこと
1. 上記ファイルと関連コードを読む。
2. 要求を実現するために必要な変更を調査する。
3. 以下の見出し構成で `{run_dir_rel}/claude_plan.md` というファイルを
   Writeツールで新規作成する（このファイル以外は一切変更しないこと）。

```
# Claude Plan — {run_id}

{headings}
```

# 各見出しの内容
- 要求の解釈: 要求を自分の言葉で言い換える
- 変更対象ファイル候補: 実際に変更が必要そうなファイルパスの一覧
- 関連関数: 変更に関わる既存の関数・クラス名
- 利用すべき既存API: 新規実装せず再利用すべき既存の関数・データ構造
- 変更してはいけない部分: ゲーム仕様・既存テスト・無関係な機能のうち触れてはいけない範囲
- 追加すべきテスト: 今回の変更で追加すべき自動テストの観点
- 仕様上の不明点: {spec_ref}や既存ドキュメントから判断できない点（なければ「なし」と書く）
- 実装難易度: 小/中/大 の3段階と一言理由
- 推奨executor: 見出し直後の1行に **CLAUDE** / **CODEX** / **HUMAN_REQUIRED** の
  いずれか1語だけを書く（この後に判断理由を続けてよい）

# executor判定の目安
- CLAUDE: 明白なバグ修正・テスト追加・小規模UI修正・ドキュメント・既存関数の小さな変更・
  単純なリファクタリング・Codex実装後の回帰バグ修正
- CODEX: 新規ゲームシステム・複数モジュールを跨ぐ状態遷移・大規模UI構造変更・
  ゲームロジックとUI双方に大きく影響する機能・新しいアルゴリズムやデータモデル
- HUMAN_REQUIRED: 仕様が矛盾している・{spec_ref}から判断不能・
  ゲームデザインを決めないと実装できない
  （この場合、実装のための判断は書かず、人間に確認すべき質問を「仕様上の不明点」に
  具体的に書くこと）

# 制約
- ゲームロジック・UI・{spec_ref}は変更しない（読むだけ）。
- `{run_dir_rel}/claude_plan.md` 以外のファイルを作成・変更しない。
- 無関係な長大ドキュメントの全文をclaude_plan.mdへ引用しない。要点のみ書く。
"""


def render_resume_prompt(
    *,
    run_id: str,
    repo_root: str,
    run_dir_rel: str,
    previous_plan_filename: str,
    human_response_filenames: list[str],
    new_plan_filename: str,
) -> str:
    spec_ref = spec_reference_path(repo_root)
    headings = "\n".join(f"## {h}" for h in PLAN_REQUIRED_HEADINGS)
    responses_list = "\n".join(f"- `{run_dir_rel}/{f}`" for f in human_response_filenames)
    return f"""前回、あなたはこのrunをHUMAN_REQUIREDと判定し、人間へ質問しました。
人間（ChatGPT経由）から回答が届いたので、計画を見直してください。

# 読むもの（この順で）
1. `{run_dir_rel}/request_normalized.md`
2. `{run_dir_rel}/{previous_plan_filename}`（前回の計画と、あなたが挙げた質問）
3. 人間からの回答（新しい順、すべて確認すること）:
{responses_list}
4. `{spec_ref}`

# あなたが行うこと
1. 上記の回答を踏まえて計画を更新する。
2. 以下の見出し構成で `{run_dir_rel}/{new_plan_filename}` を
   Writeツールで新規作成する（**前回の計画ファイルは上書きしないこと**。
   このファイル以外は変更しないこと）。

```
# Claude Plan (resume) — {run_id}

{headings}
```

# 判定の指針
回答によって仕様が確定したなら CLAUDE または CODEX を選び直してよい。
まだ回答が不十分、または新たな矛盾がある場合は再び HUMAN_REQUIRED とし、
「仕様上の不明点」に次に確認すべき質問を具体的に書くこと。

# 制約
- ゲームロジック・UI・{spec_ref}は変更しない（読むだけ）。
- `{run_dir_rel}/{new_plan_filename}` 以外のファイルを作成・変更しない。
"""


# ---------------------------------------------------------------------------
# implement: extracting sections from claude_plan.md, building codex prompt
# ---------------------------------------------------------------------------

def extract_markdown_sections(text: str) -> dict[str, str]:
    """Split a markdown doc into {heading_text: body_text} on '## ' headings."""
    sections: dict[str, str] = {}
    current_heading: Optional[str] = None
    current_lines: list[str] = []
    for line in text.splitlines():
        m = re.match(r"^#{2,6}\s+(.*)$", line)
        if m:
            if current_heading is not None:
                sections[current_heading] = "\n".join(current_lines).strip()
            current_heading = m.group(1).strip()
            current_lines = []
        else:
            current_lines.append(line)
    if current_heading is not None:
        sections[current_heading] = "\n".join(current_lines).strip()
    return sections


def render_codex_prompt(
    *,
    run_id: str,
    request_text: str,
    plan_sections: dict[str, str],
    repo_root: str,
    run_dir_rel: str,
    test_command: str = "npm test",
    supplied_files: Optional[list[tuple[str, str]]] = None,
    config: Optional[dict] = None,
) -> str:
    """`supplied_files` (v0.11 context-first prompting): an optional list
    of (path, content) already read by agent-flow (see
    cli._gather_fast_mode_context / context_reducer.py) and embedded
    directly, so Codex does not have to rediscover what the deterministic
    Context Reducer already knows. None (the default, and always the
    case for the baseline/planner-driven path, which already has real
    plan_sections content from the Claude planner) reproduces the exact
    prior prompt shape for that path.

    Two bugs fixed here regardless of `supplied_files` (found via a real
    end-to-end Codex run -- see docs/AGENT_FLOW.md's v0.11 section):
    the completion criteria always said "`npm test`" verbatim instead of
    using `test_command`, and the "read these files first" / "update this
    report template" instructions named `docs/AI_HANDOFF.md` and
    `docs/agent_reports/templates/codex_report_template.md`
    unconditionally even on projects where neither exists (observed
    directly: Codex spent a command trying to read both and finding
    nothing). Both are now existence-checked first.
    """
    if config is None:
        config = _config.load_config(repo_root)
    spec_ref = _config.spec_reference_path(repo_root, config)
    spec_exists = os.path.exists(os.path.join(repo_root, spec_ref))

    handoff_candidates = (config.get("context", {}) or {}).get("handoff") or []
    existing_handoff = [h for h in handoff_candidates if os.path.exists(os.path.join(repo_root, h))]

    report_template_rel = "docs/agent_reports/templates/codex_report_template.md"
    report_template_exists = os.path.exists(os.path.join(repo_root, report_template_rel))

    def sec(name: str, default: str = "(claude_plan.mdに記載なし)") -> str:
        return plan_sections.get(name, default) or default

    read_first = [f"`{h}`" for h in existing_handoff]
    if spec_exists:
        read_first.append(f"`{spec_ref}`")
    read_first.append("下記「変更対象候補」に挙げたファイル（あれば）")
    read_first_block = "\n".join(f"{i}. {line}" for i, line in enumerate(read_first, 1))

    if supplied_files:
        parts = [
            "## 提供済みcontext（agent-flowが事前に取得済み）", "",
            "以下はこの要求と関連度が高いと判定し、あらかじめ読み込んだファイルです。",
            "まずこの内容を使って作業してください。不足・不明点がある場合のみ、",
            "追加のsearch/readを自由に行って構いません（禁止されていません）。", "",
        ]
        for path, content in supplied_files:
            parts += [f"### `{path}`", "```", content, "```", ""]
        supplied_block = "\n".join(parts)
    else:
        supplied_block = ""

    spec_note = (
        f"`{spec_ref}` を正本として扱うこと。矛盾する変更をしないこと。\n"
        f"仕様そのものが曖昧で判断できない場合は実装を止め、その旨を\n"
        f"`docs/agent_reports/codex/latest.md`（このrunの報告）に明記すること。"
        if spec_exists else
        f"`{spec_ref}`（仕様参照候補）はこの作業ツリーに存在しません。"
        f"「今回の要求」と「変更禁止範囲」のみを正として扱ってください。"
    )

    report_note = (
        f"作業完了時に `docs/agent_reports/codex/latest.md` を\n"
        f"`{report_template_rel}` の形式で更新すること。"
        "このファイルは毎回全文が置き換わる前回runの報告であり、"
        "今回の作業内容とは無関係なので、既存の中身を読む必要はない"
        "（テンプレートの見出し構成に沿って新規に書けば十分）。"
        if report_template_exists else
        "作業完了時に `docs/agent_reports/codex/latest.md` へ、実施内容・"
        "変更ファイル・テスト結果を簡潔に記載すること"
        "（このリポジトリに報告テンプレートファイルは存在しません）。"
        "このファイルは毎回全文が置き換わる前回runの報告であり、"
        "今回の作業内容とは無関係なので、既存の中身を読む必要はない。"
    )

    return f"""# Codexへの実装依頼

このプロンプトは`{run_dir_rel}/claude_plan.md`から自動生成されています。
リポジトリ全体を最初から再調査する必要はありません。下記の「最初に読むべき
ファイル」「提供済みcontext」と、あなた自身の判断で必要になった箇所だけを
読んでください。

## 今回の要求
{request_text}

## 最初に読むべきファイル
{read_first_block}

{supplied_block}
## 変更対象候補
{sec("変更対象ファイル候補")}

## 関連関数
{sec("関連関数")}

## 利用する既存API
{sec("利用すべき既存API")}

## 変更禁止範囲
{sec("変更してはいけない部分")}
（上記に加えて、恒久ルール: {spec_ref if spec_exists else "既存仕様"}の内容そのもの・既存テストの意図・
本オーケストレーター関連ファイル(`tools/`, `docs/agent_reports/`, `docs/agent_runs/`)は
変更しないこと）

## 仕様参照先
{spec_note}

## 関連テスト
{sec("追加すべきテスト")}

## 完了条件
- 上記「今回の要求」を満たす変更が実装されている
- `{test_command}` がすべて成功する
- 既存の仕様・既存テストの意図を壊していない

## テスト方法
```
{test_command}
```

## 報告ファイル
{report_note}

## 実装難易度（planner評価）
{sec("実装難易度")}
"""


CLAUDE_IMPLEMENT_SYSTEM_NOTE = (
    "あなたは今回、小規模な実装をplannerの計画に従って直接行う担当です。"
    "計画にない変更や仕様変更は行わないでください。"
)


def render_claude_implement_prompt(
    *,
    run_id: str,
    request_text: str,
    plan_sections: dict[str, str],
    repo_root: str,
    run_dir_rel: str,
    test_command: str = "npm test",
) -> str:
    spec_ref = spec_reference_path(repo_root)

    def sec(name: str, default: str = "(claude_plan.mdに記載なし)") -> str:
        return plan_sections.get(name, default) or default

    return f"""{CLAUDE_IMPLEMENT_SYSTEM_NOTE}

# 今回の要求
{request_text}

# 参照
- 計画全文: `{run_dir_rel}/claude_plan.md`
- 仕様正本: `{spec_ref}`

# 変更対象候補
{sec("変更対象ファイル候補")}

# 利用する既存API
{sec("利用すべき既存API")}

# 変更してはいけない部分
{sec("変更してはいけない部分")}
（加えて `{spec_ref}` の仕様内容そのもの、および `tools/`・`docs/agent_reports/`・
`docs/agent_runs/` は変更しないこと）

# 追加すべきテスト
{sec("追加すべきテスト")}

# 作業手順
1. 上記に従って実装する。
2. `{test_command}` を実行し、全件成功することを確認する。
3. `{run_dir_rel}/post_codex.md` に、実施した変更内容・変更ファイル一覧・
   テスト結果を簡潔に書く（このファイルは実行者がCodexでなくCLAUDEであった
   場合にも同名で使う運用になっている。冒頭に「実行者: CLAUDE」と明記すること）。

# 制約
- 仕様上の判断が必要になった場合は実装を止め、その旨と質問内容を
  `{run_dir_rel}/post_codex.md` の末尾に「仕様確認が必要」として書き、
  それ以上コードを変更しないこと。
"""


def render_claude_fast_implement_prompt(
    *,
    run_id: str,
    request_text: str,
    packet_fields: dict,
    repo_root: str,
    run_dir_rel: str,
    test_command: str = "npm test",
    preflight_summary: str = "",
) -> str:
    """Fast-path implement prompt: same job as render_claude_implement_prompt,
    but the constraints come straight from the Request Packet because no
    planner ran to restate them.

    The wording is deliberately kept as close as possible to the normal
    implement prompt. The only intended difference is the *source* of the
    constraints (packet vs plan) -- if the two prompts drift apart in tone or
    detail, an A/B comparison stops measuring "planner vs no planner" and
    starts measuring "which prompt was written better".
    """
    spec_ref = spec_reference_path(repo_root)
    do_not_change = packet_fields.get("do_not_change") or []
    requirements = packet_fields.get("requirements") or []
    dnc_block = "\n".join(f"- {item}" for item in do_not_change) if do_not_change else "(明示なし)"
    req_block = "\n".join(f"- {item}" for item in requirements) if requirements else "(明示なし)"

    return f"""あなたは今回、小規模な実装を直接行う担当です。
**この作業では計画フェーズ（planner）を省略しています。**
要求に書かれていないことは実装しないでください。

# 今回の要求
{request_text}

# 参照
- 要求の正規化版: `{run_dir_rel}/request_normalized.md`
- 静的判定結果: `{run_dir_rel}/preflight.md`
- 仕様正本: `{spec_ref}`

# 要件
{req_block}

# 変更してはいけない部分
{dnc_block}
（加えて `{spec_ref}` の仕様内容そのもの、および `tools/`・`docs/agent_reports/`・
`docs/agent_runs/` は変更しないこと）

# 作業手順
1. 上記の要件を満たす実装を行う。要求に書かれていない変更は行わない。
2. `{test_command}` を実行し、全件成功することを確認する。
3. `{run_dir_rel}/post_codex.md` に、実施した変更内容・変更ファイル一覧・
   テスト結果を簡潔に書く。冒頭に「実行者: CLAUDE」と明記すること。

# 制約
- 仕様上の判断が必要になった場合は実装を止め、その旨と質問内容を
  `{run_dir_rel}/post_codex.md` の末尾に「仕様確認が必要」として書き、
  それ以上コードを変更しないこと。
  （計画フェーズを省略しているため、判断に迷ったら進めずに止めてください。）

{preflight_summary}"""


# ---------------------------------------------------------------------------
# qa: prompt fed to the Claude QA pass
# ---------------------------------------------------------------------------

def render_claude_qa_prompt(
    *,
    run_id: str,
    request_text: str,
    repo_root: str,
    run_dir_rel: str,
    executor: str,
    test_summary_before: str,
) -> str:
    spec_ref = spec_reference_path(repo_root)
    return f"""あなたはこの変更のQA担当です。実装したのはあなた自身ではありません
（今回の実装者: {executor}）。以下を確認してください。

# 今回の要求
{request_text}

# 読むもの
1. `{run_dir_rel}/request.md`
2. `{run_dir_rel}/claude_plan.md`
3. `{run_dir_rel}/codex_prompt.md`（存在する場合）
4. `{run_dir_rel}/post_codex.md`
5. `docs/agent_reports/codex/latest.md`（今回更新されていればそれを優先して読む）
6. `{spec_ref}`
7. `git diff` の内容（必要ならbashで確認してよい）
8. `{run_dir_rel}/tests.log`（実装直後のテスト結果。参考: {test_summary_before}）

# 確認すること
- 要求どおり実装されているか
- {spec_ref} と矛盾しないか
- 既存機能を壊していないか（既存テストの意図が変わっていないか）
- テストが十分か（不足があれば追加してよい）
- 表示と内部判定が一致するか
- 回帰バグがないか

# 対応方針
- 明白な小規模バグはあなた自身で修正してよい。修正したら再度 `npm test` を
  実行し、全件成功することを確認すること。
- **仕様変更が必要な問題は修正せず**、HUMAN_REQUIREDとして扱うこと
  （{spec_ref} を書き換えない）。

# 出力
`{run_dir_rel}/claude_qa.md` を、
`docs/agent_reports/templates/claude_report_template.md` の見出し構成で
Writeツールにより新規作成すること。「仕様確認が必要」の節には、Claudeの
判断だけで仕様変更せず人間/ChatGPTへ確認すべき項目のみを書くこと。
"""


def render_escalation_execute_prompt(
    *, run_id: str, repo_root: str, run_dir_rel: str, test_command: str,
    escalation_packet: str, transition_packet: str,
) -> str:
    """Managed Escalation (v0.6): the *only* input this Opus invocation
    receives is these two already-compressed packets -- Sonnet's full
    conversation/session is never forwarded (see docs/AGENT_FLOW.md's
    Context Transition section). Embedding the packets directly (rather
    than telling Opus to go read the files) is intentional: they were
    already curated to be small, so embedding them is the whole content
    budget, not a shortcut around it."""
    spec_ref = spec_reference_path(repo_root)
    return f"""あなたはこの実装で行き詰まったSonnetから引き継いだ、より強い推論が
必要な局面のために呼ばれたモデルです。以下はSonnetによる圧縮済みの引き継ぎ
情報であり、これが今回あなたに渡される文脈の全てです
（Sonnetとの会話全文は渡されていません。意図的な設計です）。

{escalation_packet}

{transition_packet}

# あなたの役割
上記の task_for_opus / open_implementation_problem に従い、原因を特定し、
既存仕様（{spec_ref}）を維持したまま最小変更で修正してください。

# 制約（厳守）
- 破壊的なgitコマンド（reset/checkout --/restore/clean/push/commit等）を実行しない
- sudoを使わない
- このリポジトリの外を変更しない
- secret/credentialを取得・出力しない
- 自分でgit commitしない（コミットは人間が行う）
- do_not_change に記載された項目を変更しない
- 確定していない仕様を新たに決めない（判断が必要ならその旨を出力に明記し、
  仕様変更はしないこと）

# テストについて
修正後のテスト実行（`{test_command}`）はagent-flowが別途行い、その結果で
ESCALATION_RESOLVED / ESCALATION_FAILED を判定します。あなたが実行する
必要はありません。

# 出力
何を原因と特定し、何をどう変更したかを簡潔に出力してください。
"""


# ---------------------------------------------------------------------------
# final report
# ---------------------------------------------------------------------------

def render_final_report(
    *,
    run_id: str,
    request_text: str,
    executor: str,
    start_head: str,
    end_head: str,
    baseline_status: str,
    baseline_diff_stat: str,
    new_diff_stat: str,
    plan_summary: str,
    codex_used: bool,
    codex_summary: str,
    qa_summary: str,
    tests_before: str,
    tests_after: str,
    changed_files: str,
    unresolved: str,
    spec_questions: str,
    next_steps: str,
) -> str:
    return f"""# Final Report — {run_id}

## Run ID
{run_id}

## Request
{request_text}

## Executor
{executor}

## Start HEAD
{start_head}

## End HEAD
{end_head}

## 開始前から存在した変更
```
{baseline_status or "(クリーン)"}
```
```
{baseline_diff_stat or "(差分なし)"}
```

## 今回追加された変更（diff --stat, run開始時点との比較）
```
{new_diff_stat or "(差分なし、またはbaseline取得前)"}
```

## Claude planner結果
{plan_summary}

## Codex使用有無
{"はい" if codex_used else "いいえ"}

## Codex作業概要
{codex_summary}

## Claude QA概要
{qa_summary}

## テスト結果（実装直後）
{tests_before}

## テスト結果（QA後）
{tests_after}

## 変更ファイル
{changed_files}

## 未解決問題
{unresolved}

## 仕様確認事項
{spec_questions}

## 次の推奨作業
{next_steps}
"""
