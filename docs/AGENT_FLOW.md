# agent-flow — ローカルAI作業オーケストレーター

`./tools/agent-flow` は、このリポジトリでの
「人間+ChatGPT → Claude Code調査 → Codex実装 → Claude Code QA → 報告」
というやり取りにおける、人手のコピー＆ペーストを減らすためのローカルCLIです。

**別PC・初めての環境で使い始める場合は、まず
[docs/AGENT_FLOW_QUICKSTART.md](AGENT_FLOW_QUICKSTART.md)を参照して
ください。** 最初に実行すべきコマンド（`./tools/agent-flow doctor`）
とfresh installation手順をまとめています。本ドキュメントは全機能の
詳細リファレンスです。

## 目的

- Claude/Codex間の引き継ぎ（依頼文・調査結果・実装内容・QA結果）をファイルとして
  リポジトリ内に残し、手作業のコピペを減らす。
- Codexのトークン消費を抑えるため、Claudeで十分な小規模変更まで毎回Codexへ
  丸投げしない（`plan`段階でexecutorを振り分ける）。
- 何が起きたか（誰が・いつ・何を変更し・テストがどうだったか）を
  `docs/agent_runs/`に時系列で必ず残す。
- **ChatGPTとClaude Code間のやり取りも、短い「Packet」だけで往復させる。**
  ChatGPTとの長い会話全文やClaudeの思考過程・全ログをコピペする必要をなくす
  （後述「トークン効率の思想」）。

このツールの主目的は**AIの並列実行や完全自動化ではありません**。主目的は
トークン消費と人間のコピペ作業を減らすことです。

## 既知の正常動作チェックポイント（ロールバック基準点）

Token Optimization実験（`experiment/token-optimization-v0.2`ブランチ以降）を
開始する前に、agent-flow v0.1 + HEX FRONTの動作確認済み状態を以下として
固定しています。

```
Known-good baseline (tag):  agent-flow-v0.1-e2e-baseline
Checkpoint commit:          1cab82ff6f87251f2b9146a6e97bb773b2a345f7
Experiment branch:          experiment/token-optimization-v0.2
```

このタグの時点で確認済みの内容:
- `./tools/agent-flow selftest`: 55/55 PASS
- HEX FRONT `npm test`: 81/81 PASS
- 実際の`claude` CLIを使ったE2E（Request Packet → plan → implement →
  test → QA → Review Packet）が、使い捨てリポジトリ上で人間の介入なしに完走

Token Optimization v0.2（static preflight・LOW risk fast path・A/B比較ハーネス）を
実Sonnet A/B実験で検証したのち、以下を第2のロールバック基準点として固定しています。

```
Known-good baseline (tag):  agent-flow-v0.2-fast-path-baseline
Experiment branch:          experiment/model-escalation-v0.3
```

このタグの時点で確認済みの内容:
- `./tools/agent-flow selftest`: 97/97 PASS
- HEX FRONT `npm test`: 81/81 PASS
- 実Sonnetを使ったA/B比較（baseline workflow vs LOW risk fast path）を
  使い捨てリポジトリ上で実施し、fast pathが要求を満たすことを確認済み

### このタグへ戻る方法（安全な手順）

実験用ブランチでの作業中に問題が起きた場合、まず**現在の作業を保存してから**
baselineへ戻ってください。作業内容を無条件に破棄するコマンドをここに
自動実行手順として書くことはしません。

```bash
# 1. 現在の状態を確認する（何を残すべきか把握する）
git status --short
git diff --stat

# 2. 残したい変更があれば、まず保存する（例: 別ブランチへコミット、
#    または git stash push -u で退避。stashは元のブランチに戻れば
#    いつでも git stash pop で復元できる）
git switch -c wip/before-rollback   # 例: 一時ブランチへ逃がす
git add -A && git commit -m "wip: before rollback to baseline"

# 3. 保存を確認したうえで、確認済みの状態を新しい作業ブランチとして再開する
git switch main
git switch -c <新しい作業ブランチ名> agent-flow-v0.1-e2e-baseline
```
`experiment/token-optimization-v0.2`ブランチ自体を削除・上書きする必要は
ありません（`agent-flow-v0.1-e2e-baseline`はタグとして独立して残るため、
実験ブランチをいくつ作っても基準点は不変です）。

**ゲーム機能の追加ではありません。** このツール自体はゲームロジック・UI・
`GAME_RULES.md`/`DESIGN.md`の内容を一切変更しません。

## 構成

```
tools/
  agent-flow              # 実行エントリポイント（python3）
  agent_flow/              # 本体ロジック（すべてプロジェクト非依存 = hex-front固有値を含まない）
    cli.py                 # サブコマンド実装
    gitutil.py              # git読み取り専用ヘルパー（破壊的操作は一切含まない）
    runstore.py             # docs/agent_runs/<run_id>/ の作成・メタデータ・履歴保存管理
    lock.py                 # .agent-flow.lock による排他制御
    logging_util.py         # 外部コマンド実行とログ保存
    classify.py              # claude_plan.md からexecutor判定を抽出
    templates.py             # 各種Markdown（baseline/プロンプト/最終報告）の生成
    packet.py                # ChatGPT Request Packet / Review Packet のparse・render
    clipboard.py             # wl-copy/wl-paste, xclip, xsel によるclipboard入出力
    config.py                # .agent-flow.json 読込（プロジェクト固有値の外部化）
    status_sync.py           # docs/agent_reports/ への同期
  agents/
    base.py                  # AgentAdapterが満たすべき最小限の境界（Protocol）
    claude_adapter.py        # `claude -p ...` 呼び出し（role別に権限を制限）
    codex_adapter.py         # `codex exec ...` 呼び出し
  tests/
    test_agent_flow.py       # オーケストレーター自身のテスト（ゲーム本体のテストとは無関係）

.agent-flow.json           # 任意。プロジェクト固有値の上書き（後述）

docs/
  agent_runs/
    <YYYY-MM-DD_HHMMSS_slug>/   # 1回の作業単位。過去runは上書きしない
      request_original.md       # ChatGPTから受け取った原文（絶対に上書きしない）
      request_normalized.md     # agent-flowが内部処理用に正規化したもの
      baseline.md
      claude_plan_prompt.md / claude_plan.md
      needs_human.md / chatgpt_review_packet.md          (HUMAN_REQUIREDの場合)
      human_response_001.md, claude_plan_resume_001.md, ...  (resumeした場合。履歴として追加、上書きしない)
      codex_prompt.md / codex_output.log / codex_last_message.md   (executor=CODEXの場合)
      claude_implement_prompt.md / claude_implement_invoke.log      (executor=CLAUDEの場合)
      post_codex.md            # 実行者に関わらずこのファイル名を使う（冒頭に実行者を明記）
      claude_qa_prompt.md / claude_qa.md
      tests.log                 # 実装直後・QA後（・HUMAN_REQUIRED時のbaseline確認）のテスト結果
      final_report.md
      chatgpt_review_packet.md  # ChatGPTへそのまま貼る短い要約（内容が変わるたび旧版は
                                 # chatgpt_review_packet_001.md等へ退避してから上書き）
      metadata.json              # steps / executor / metrics(トークン使用量等、実測できたものだけ)
```

## 通常の使い方

```bash
# 1. 現状確認
./tools/agent-flow status

# 2. 一括実行（承認ゲートあり、対話端末が必要）
./tools/agent-flow run "移動プレビューを改善する"

# 個別に進める場合
./tools/agent-flow new "移動プレビューを改善する"
./tools/agent-flow plan
./tools/agent-flow implement
./tools/agent-flow qa
./tools/agent-flow report
```

`plan`以降の各コマンドは、`--run <run_id>`を省略すると直前に作成した
（または最後に`--run`で明示した）runを自動的に対象にします
（`docs/agent_runs/.current_run`で管理）。

## ChatGPT Request Packet

ChatGPTとの相談結果を、次のようなMarkdownブロックとしてコピーし、
`agent-flow new` へそのまま渡せます（完全にこの形式へ固定する必要はなく、
マーカーがなければ全文をgoalとして扱うfreeform fallbackもあります）。

```
--- AGENT-FLOW REQUEST ---
title: movement-preview-improvement
priority: normal

goal:
移動予定位置からの攻撃範囲を表示する。

requirements:
- 移動確定前にはゲーム状態を変更しない
- 移動元と未来位置を表示

do_not_change:
- 戦闘計算

design_status:
confirmed

notes:
既存の移動プレビューを拡張する。
--- END AGENT-FLOW REQUEST ---
```

扱えるフィールド: `title`, `priority`, `goal`, `requirements`, `do_not_change`,
`design_status`, `notes`。未知のフィールドも破棄せず`request_normalized.md`へ
保存されます。

## Request入力（stdin / --file / --clipboard）

```bash
# 1) stdin（貼り付け → Ctrl+D）
./tools/agent-flow new

# 2) ファイル
./tools/agent-flow new --file request.md

# 3) クリップボード（wl-paste / xclip / xsel を自動検出）
./tools/agent-flow new --clipboard

# 4) 従来通り、引数に直接書く
./tools/agent-flow new "軽微な修正の依頼など"
```
優先順位は `--file` > `--clipboard` > 引数 > stdin。クリップボードbackendが
何も見つからない場合は「clipboard backendがありません。stdinまたは--fileを
使用してください」と表示して終了します（stdin/--fileは常に使えるため、
clipboard機能のためだけの追加の重い依存は入れていません）。

受け取った原文は`request_original.md`へ**そのまま**保存され、以後どの処理
からも書き換えられません。Claudeへ渡すのはそこから正規化した
`request_normalized.md`の内容だけです。

## Claude単独フロー

```bash
./tools/agent-flow run "軽微な修正の依頼" --claude
# --claude-only は同義（既存の --no-codex 相当の強制指定と併用可）
```
plannerがCODEXを推奨していても、実装・QAともにClaudeだけで完結させます。
実装とQAは別プロンプト（`claude_implement_prompt.md` / `claude_qa_prompt.md`）
に分離されており、QAはRequest・baseline・`git diff`・テスト結果・
仕様参照先・関連コードを基準に、実装したClaude自身とは独立した観点で
レビューします。

## HUMAN_REQUIRED → ChatGPT → resume

plannerが以下のいずれかに該当すると判断した場合、自動実装を停止し
`chatgpt_review_packet.md`（`status: HUMAN_REQUIRED`）を生成します。

- 仕様が矛盾している / 不足している
- 仕様書とRequestが矛盾する
- ゲームデザイン上の判断が必要
- 複数の実装案で挙動が変わり得る

```bash
./tools/agent-flow report --chatgpt --run <RUN_ID>   # ChatGPTへ貼る
# ChatGPTで質問に回答してもらい、その回答を…
./tools/agent-flow resume <RUN_ID>                    # stdinで回答を渡して再開
```
`resume`はplannerを再度呼び出し、既存の`claude_plan.md`は上書きせず
`claude_plan_resume_001.md`（2回目以降は`_002.md`, ...）として新しい計画を
保存します。人間の回答も`human_response_001.md`, `human_response_002.md`,
... として蓄積され、過去のやり取りは一切失われません。再判定がCLAUDE/CODEXに
変われば、`agent-flow implement`からそのまま続行できます。

## ChatGPT Review Packet と report --chatgpt

`report`は常に`final_report.md`（詳細）と`chatgpt_review_packet.md`
（要約、ChatGPTへ貼る用）の両方を生成します。Review Packetには
大量のstdout・全diff・全テストログ・Claudeの思考過程は含めません
（詳細はrunディレクトリ側にあります）。

```bash
./tools/agent-flow report --chatgpt                 # 最新runの内容を標準出力
./tools/agent-flow report --chatgpt --run <RUN_ID>  # 指定run
./tools/agent-flow report --chatgpt --clipboard     # クリップボードへコピー（不可ならstdoutへfallback）
```

## プロジェクト設定の外部化（.agent-flow.json）

`tools/agent_flow/`のコア部分にプロジェクト名・絶対パス・`npm test`等の
コマンド・仕様書のファイル名を直接書き込むことはしていません。リポジトリ
ルートに`.agent-flow.json`を置くと上書きできます（未設置の場合は
hex-frontの現状に一致するデフォルト値を使用）。

```json
{
  "project": { "name": "hex-front" },
  "commands": { "test": "npm test", "start": "npm start" },
  "context": {
    "rules": ["GAME_RULES.md", "DESIGN.md"],
    "handoff": ["docs/AI_HANDOFF.md"]
  },
  "agents": { "default": "claude" }
}
```
`context.rules`は先頭から順に存在確認され、最初に見つかったファイルが
仕様の正本として使われます（どれも存在しなければ最後の項目を暫定参照先と
して報告します）。YAMLライブラリ等の新規依存は追加していません（標準の
`json`のみ）。

`.agent-flow.json`を配置しない、または一部のキーだけを書く場合は、
書かなかったキーがすべて`config.DEFAULT_CONFIG`の値で補われます
（`_deep_merge`によるマージ、後述のv0.7/v0.8/v0.8.5の各セクションも
同様）。JSONの形式が壊れている場合はエラーメッセージに
「`.agent-flow.json` の形式が不正です: 〜」と具体的な構文エラー内容が
表示され、既定値へのフォールバックはしません（設定ミスを静かに
無視しないため）。

v0.7以降で追加された機能（Sustained Throughput Benchmark、Minimal
Deterministic Context Reducer、Optional Local Preprocessor）は
**すべて既定オフ・既定generic値**であり、`.agent-flow.json`に何も
書かなければ一切動作に影響しない。たとえばLocal LLM/remote workerを
一切使わない（最も一般的な状態）場合、`.agent-flow.json`自体を配置
しなくてよい。以下は、それらを明示的に一部opt-inする場合の例
（GPUや特定ハードウェアの用意は一切不要 — `local_llm`/`remote`の
どちらも未設定のままで`preprocess-log`は決定論的抽出のみで正常動作する）:

```json
{
  "local_preprocessor": {
    "auto_run_on_qa_failure": true,
    "enhancement_chain": []
  },
  "context_reducer": {
    "max_candidate_files": 20
  }
}
```

## AgentAdapterの拡張方法

`tools/agents/base.py`に、将来Codex以外（Gemini CLI、ローカルLLM等）を
追加する際に揃えるべき最小限の境界（`AdapterResult`: agent名・role・
exit_code・stdout・stderr・metrics）を定義しています。実際の呼び出しは
`claude_adapter.py`/`codex_adapter.py`のように、各CLIの`--help`を
**実際に確認してから**実装してください。存在しないCLI仕様を推測して
実装しないこと（本ドキュメントもその方針で書かれています）。現時点では
Codex以外のアダプタは実装していません（優先度は低いため今回は見送り）。

## トークン効率の思想

このツールの目的はAIの並列実行ではありません。主目的は次の通りです。

- ChatGPTとの長い会話全文をClaude Codeへ渡さない（Request Packetだけ渡す）
- 同じリポジトリ探索を毎回Claudeにやり直させない（`docs/AI_HANDOFF.md`や
  `docs/agent_reports/`の既存レポートを先に読ませる）
- 高価なAI（Codex）へは必要な部分だけを渡す（`codex_prompt.md`は
  `claude_plan.md`から抽出した要点のみで、無関係な長大ドキュメントの全文は
  含めない）
- 既知の情報をレポートとして再利用する（`docs/agent_reports/`との連携）
- 人間のAI間コピペを減らす（Request Packet / Review Packetの往復）
- トークン上限による開発停止を減らす

## 承認ゲート

```
REQUEST → new
    ↓
Claude PLAN（実行者振り分け: CLAUDE / CODEX / HUMAN_REQUIRED）
    ↓
[--auto でなければ、対話端末でy/N確認]
    ↓
ClaudeまたはCodex IMPLEMENT
    ↓
npm test
    ↓
Claude QA（必要なら小規模バグ修正 → 再テスト）
    ↓
FINAL REPORT
```

- `HUMAN_REQUIRED`と判定された場合、`--auto`を付けていても自動実装は**必ず停止**します
  （`needs_human.md`を確認してください）。これは承認ゲートではなく明確な停止条件です。
- 非対話環境（CIなど、標準入力がTTYでない）で`--auto`なしに`run`を実行すると、
  ハングを避けるため`plan`の後で安全に停止します。

## Claudeだけを使う方法（Codexのトークン節約）

```bash
./tools/agent-flow run "テスト追加や小さな修正" --no-codex
# または
./tools/agent-flow run "..." --claude-only
```
plannerがCODEXを推奨していても、Claudeでの実装に強制的に切り替えます
（`HUMAN_REQUIRED`は上書きされません）。

## Codexを使う方法

`plan`がCODEXと判定した場合、`implement`段階で自動的に
`codex_prompt.md`を生成し、`codex exec`を非対話実行します。
`codex` CLIがこの環境に存在しない場合は、自動実行の代わりに
「このファイルをCodexへ渡してください」というメッセージと
`codex_prompt.md`のパスを表示して停止します（段階的フォールバック）。

## dry-run

```bash
./tools/agent-flow run "..." --dry-run
```
`claude`/`codex`の実際の呼び出しを一切行わず、各段階のプロンプトファイル
生成とディレクトリ構造の作成だけを行います（`npm test`自体は無害なので
実行します）。オーケストレーターの動作確認や、実際にAIを呼ぶ前の
プロンプト内容の確認に使ってください。

## 失敗時の復旧

- 各外部コマンド（`claude`, `codex`, `npm test`）の実行は必ず
  runディレクトリ内の`*.log`ファイルへ記録されます。失敗してもログは
  失われません。
- `plan`/`implement`/`qa`のいずれかが失敗した場合、`metadata.json`の
  `steps`に`failed`として記録され、対応するログファイルのパスが
  画面に表示されます。原因を確認し、必要なら同じコマンドを再実行してください
  （runディレクトリ自体は壊れないので、やり直しは安全です）。
- Codexの`implement`実行後は、実装開始前から存在した未コミット差分が
  消えていないかを自動チェックします（`post_codex.md`の
  「実装開始前から存在した変更の消失チェック」）。警告が出た場合は
  **その場でrun/implementを再実行せず**、`git diff`・`git status`を
  人間が直接確認してください。

## lock解除

```bash
./tools/agent-flow lock-status
./tools/agent-flow unlock          # 停止済みプロセスのlockのみ解除
./tools/agent-flow unlock --force  # 稼働中プロセスのlockも強制解除（緊急時のみ）
```
`.agent-flow.lock`はリポジトリルートに作られるJSONファイルで、`implement`と
`qa`の実行中だけ保持されます（ClaudeとCodexが同じ作業ツリーを同時に
編集しないための排他制御）。異常終了でlockが残った場合、まず
`lock-status`でPIDが本当に生きているか確認し、死んでいれば
`unlock`（force無し）で安全に解除できます。

## ログの場所

- 外部コマンド呼び出しのログ: 各runディレクトリ内の`*.log`ファイル
  （`claude_plan_invoke.log`, `codex_output.log`, `claude_qa_invoke.log`など）。
  実行時刻・コマンド・exit code・stdout・stderrを含みます。
- テスト結果: 各runディレクトリの`tests.log`（実装直後とQA後の両方）。
- 排他制御の記録: `.agent-flow.lock`（実行中のみ存在）。

## agent_reportsとの関係

`docs/agent_reports/`（`STATUS.md`, `codex/latest.md`, `claude/latest.md`,
`templates/`）は、agent-flow導入前から存在する引き継ぎドキュメント基盤です。
agent-flowはこれを置き換えず、以下のように連携します。

- `plan`はプロンプトの中で`docs/AI_HANDOFF.md`・`docs/agent_reports/STATUS.md`・
  `docs/agent_reports/codex/latest.md`を読むようClaudeへ指示します。
- `implement`でexecutor=CODEXの場合のみ、`docs/agent_reports/codex/latest.md`を
  そのrunの内容で更新します（CLAUDEが実装した回では更新しません。実行者は
  各runの`post_codex.md`と`final_report.md`で分かります）。
- `qa`は必ず`docs/agent_reports/claude/latest.md`を更新します。
- `report`は`docs/agent_reports/STATUS.md`の「Current branch」「Current HEAD」の
  2行だけを更新します。それ以外の記述（運用ルールなど）は書き換えません。
- 過去の詳細はすべて`docs/agent_runs/<run_id>/`側に残ります。
  `latest.md`は最新1件の要約だけを保持し、肥大化させません。

## GAME_RULES.mdの扱い

`GAME_RULES.md`が存在すればそれを仕様の正本として扱います。存在しない間は
`docs/agent_reports/STATUS.md`の方針どおり`DESIGN.md`を暫定的な参照先として
使います（`tools/agent_flow/templates.py`の`spec_reference_path()`が自動判定）。
**agent-flowはGAME_RULES.mdを自動生成しません。** 仕様そのものの決定・変更は
常に人間/ChatGPT側で行い、実装依頼という形でこのフローに反映してください。

## 禁止されているGit操作

このオーケストレーター自身のコードは、以下の破壊的なgit操作を
**一切実装していません**（`tools/agent_flow/gitutil.py`は読み取り専用の
git呼び出ししか持ちません）。

- `git reset --hard`
- `git checkout -- .`
- `git restore .`
- `git clean -fd`
- `git push` / force push

Claude adapterには、上記に対応するBashパターン
（`Bash(git reset*)`, `Bash(git checkout -- *)`, `Bash(git restore*)`,
`Bash(git clean*)`, `Bash(git push*)`）を`--disallowedTools`として明示的に
禁止しています。加えて`git commit`も禁止しており、**自動commitは行いません**
（将来実装する場合もopt-inとする方針です）。

Codex (`codex exec`) 側にはClaude CLIのような個別ツール禁止リストが
存在しないため、`-s workspace-write`（フルディスクアクセスではない）に
加えて、プロンプト内で明示的に禁止コマンドを指示し、実行前後の
`git status`差分を比較して「実装開始前から存在した変更が消えていないか」を
自動チェックすることで対処しています。これは技術的な強制ではなく検知の
仕組みである点に注意してください（`post_codex.md`の警告を必ず確認すること）。

## 外部プロセスによる並行編集の検出（EXTERNAL_CHANGE_DETECTED）

`.agent-flow.lock`は**agent-flowを経由するプロセス同士**の同時実行だけを防ぎます。
実際にこのツールの開発中、agent-flowとは無関係な（ユーザーが別途起動した）
Codexセッションが`README.md`・`dist/ui.mjs`を、`docs/UI_PREVIEW_QA.md`を
新規作成する形で並行編集する、という出来事が実際に起きました。lockはこれを
防げません（lockはagent-flowの外の世界を知らないため）。この機能は、それを
**止めるのではなく、検出して安全に一時停止する**ためのものです。

### 検出の仕組み（fingerprint）

`tools/agent_flow/fingerprint.py`が、`git status --porcelain -z --untracked-files=all`
（`-z`が必須: 日本語等の非ASCIIファイル名は既定の出力だと8進数エスケープされ
文字列一致が壊れるため）を使って、現在dirtyな全パス（追跡済み変更＋
未追跡ファイル）それぞれのSHA-256ハッシュを記録した「スナップショット」を作る。
このrun自身のディレクトリ（`docs/agent_runs/<run_id>/`）と`.agent-flow.lock`は
常に除外する（agent-flow自身の正常な書き込みを外部変更と誤認しないため）。

### チェックのタイミング

`new`実行時に最初のスナップショットを`baseline_001.json`として保存する。
以後、`plan` / `implement` / `qa`それぞれの**開始直後**に、直前に保存された
baselineとの差分を確認する（=「agent-flowが何も実行していない待機中」に
何が変わったかのチェック）。加えて:

- `plan`（読み取り専用のはずのフェーズ）: planner呼び出しの**前後**でも比較する。
  plannerはRead/Grep/Glob/Writeのみでrun自身のディレクトリ以外を触れないはずなので、
  何か変化があれば疑わしい。
- `test`（`implement`/`qa`内部で`npm test`相当を実行する瞬間）: テスト実行の
  **前後**で比較する。テストの実行がソースを書き換えることは通常ないため、
  ここで差分が出れば強く疑わしい。
- `implement`/`qa`のAI呼び出し自体（CodexまたはClaudeが実装・修正する区間）は
  **意図的に比較しない**。実装担当のAIが広範囲のファイルを変更するのは
  正常な動作であり、それを「外部変更」と誤認しないための設計判断。

これは「完全なプロセス帰属」（どのファイル変更がどのプロセスによるものか）を
行っているわけではない。「agent-flowが実際に何かを実行していた区間」と
「agent-flowが何もしていなかった区間」を区別し、後者に起きた変化・および
前者のうち本来何も変えないはずの区間に起きた変化だけを検出する、という
現実的な設計にしている。

### 誤検出対策

- 実装・QAのAI呼び出し区間は比較対象から除外（上記）。
- run自身の作業ディレクトリと`.agent-flow.lock`は常に除外。
- 判定できない場合は安全側（停止）に倒す。データの削除・復元は一切行わない
  （`git reset` / `git checkout -- .` / `git restore .` / `git clean -fd` 等は
  このツールのコードに一切実装されていない）。

### EXTERNAL_CHANGE_DETECTED時の動作

該当フェーズを即座に停止し、以下を生成する。

- `external_change_NNN.md`（検出内容の詳細。複数回検出されれば連番で追加され、
  上書きされない）
- `chatgpt_review_packet.md`（`status: EXTERNAL_CHANGE_DETECTED`。
  `detected` / `phase` / `action` / `question` フィールドを追加で含む）

終了コードは`4`（他の失敗系コードと区別できる専用の値）。

### resumeでのbaseline承認

```bash
./tools/agent-flow report --chatgpt        # 検出内容をChatGPTへ
# 人間が変更内容を確認し、維持してよいと判断したら
./tools/agent-flow resume <RUN_ID> --accept-baseline
./tools/agent-flow <停止していたフェーズ> --run <RUN_ID>   # 例: implement / qa / plan
```
`--accept-baseline`は現在の状態を`baseline_002.json`（以後`_003`, ...）として
**追加**保存するだけで、`baseline_001.json`など過去のbaselineは一切上書き・
削除しない。ファイルの中身も一切変更しない（承認＝「この状態を次の比較基準に
する」という記録だけ）。

## Workspace Isolation 設計（将来拡張・今回は未実装）

理想は`agent-flow run --isolated`でAIを本体worktreeの外で作業させ、
そもそも衝突が起きない構造にすることです。今回は設計のみとし、実装は
見送りました（理由は各方式のリスクの節を参照）。

### Clean repoの場合（実装は比較的容易）

コミット済みの状態から始めるだけなら、標準の`git worktree`で十分。

```bash
git worktree add <isolated_path> <branch-or-commit>
# <isolated_path> 側でCodex/Claudeに作業させる
# 完了後、通常のPRやマージ手順で本体へ取り込む
git worktree remove <isolated_path>
```
本体worktreeのファイルには一切触れないため、今回のような並行編集問題は
構造的に起こり得ない。**リスクは低い。**

### Dirty repoの場合（今回のhex-frontの実態。リスクが高く、今回は未実装）

このリポジトリは常に大量の未コミット変更を抱えている。`git worktree add`は
指定したcommit/branchから**クリーンな状態**で新しいディレクトリを作るため、
そのままでは未コミットの変更が新しいworktreeに反映されない＝Codexの
これまでの作業が「無かったこと」になった状態でAIに渡してしまう。

検討した案（**未実装・未検証**）:

1. `git stash create` で、現在の未コミット差分を**作業ツリーに一切触れず**
   dangling commitオブジェクトとして取得する（`stash push`/`stash save`とは
   異なり、これ単体では作業ツリーもindexも変更しない）。
2. `git worktree add <isolated_path> <現在のHEAD>` で分離ディレクトリを作る。
3. 分離ディレクトリの中だけで `git checkout <stashオブジェクト> -- .`
   （または `git stash apply <stashオブジェクト>`）を実行し、未コミット差分を
   分離ディレクトリ側にだけ複製する。本体worktreeには触れない。
4. 分離ディレクトリでAIに作業させ、完了後は差分をレビューしてから
   本体へ取り込む（パッチ適用、または個別ファイルコピー）。

**リスク・未解決点（だから今回実装しなかった）:**
- 手順3のタイミングと、本体worktree側で並行して別のプロセス（今回のCodexの
  ような）がさらに変更を加えるタイミングが重なった場合の扱いが未検証。
- 大きなuntrackedファイル（`dist/`のビルド成果物等）を含む場合の
  `stash create`の挙動・パフォーマンスが未検証。
- 分離ディレクトリでの変更を本体へ戻す際、本体側がその間にさらに変化していたら
  （今回の外部変更検出の対象そのもの）どう突き合わせるかは別途設計が必要。
- `git worktree`はデフォルトで同じブランチを二重チェックアウトすることを
  拒否するため、一時ブランチの命名・後始末のルールが必要。

これらを詰めないまま実装すると、「隔離したつもりが実は本体を壊す」という
今回防ぎたい問題を別の形で再発させかねないため、設計止まりとしている。
実装する場合は、まず小さなテスト用リポジトリで上記1〜3の手順を単体検証してから
本体へ組み込むことを推奨する。

## static preflight と LOW risk fast path（v0.2）

Baseline workflow は 1タスクあたり AI呼び出し3回（planner / implement / QA）です。
仕様が確定していて単一モジュールに閉じた小さな要求では、planner と QA が過剰な場合があります。
そこで **LLMを一切呼ばない静的判定** でリスクを見積もり、LOW のときだけ
`Request → implement → test → report`（**AI呼び出し1回**）へ短縮できます。

### リスク判定（`tools/agent_flow/preflight.py`）

判定はホワイトリスト方式です。

```
risk = MEDIUM if 判定不能項目あり else LOW   # 出発点
risk = max(risk, 各シグナルのrisk)           # シグナルは昇格のみ
```

つまり **LOW は「全ゲートを積極的に証明できた」場合だけ** であり、
「特に問題が見つからなかった」では LOW になりません。降格する経路はコード上存在しません。

| risk | 意味 | 挙動 |
|---|---|---|
| **LOW** | 全ゲートを静的に肯定証明できた | fast path 可（planner/QA省略） |
| **MEDIUM** | 判定不能項目がある、または範囲が広め | baseline workflow |
| **HIGH** | テストという唯一の安全網が構造的に不十分、または影響範囲が単一モジュールを超えることが確定 | baseline workflow **＋ `--auto` でも人間の承認を要求** |

主なルール：

| ID | 条件 | 判定 |
|---|---|---|
| R01 | `design_status` が `confirmed` でない | MEDIUM |
| R02 | `do_not_change` が空、または曖昧語（なし/TBD/適宜…）・4文字未満 | MEDIUM |
| R03 | Request Packet形式でない（freeform） | MEDIUM |
| R04 | 跨るトップレベルdirが3以上、または requirements 10件以上 | **HIGH** |
| R05 | public behavior変更語（API/シグネチャ/破壊的/後方互換/スキーマ/rename/廃止…） | **HIGH** |
| R06 | state model語（状態遷移/データモデル/永続化/セーブデータ/migration…） | **HIGH** |
| R07 | security語（認証/token/secret/権限/sudo/eval(/shell=True…）、または `tools/`・`.agent-flow.json` の改変 | **HIGH** |
| R08 | test commandが未設定、または `shutil.which()` で見つからない | **HIGH** |
| R09 | canonical specの書き換え要求、requirements と do_not_change の自己矛盾 | **HIGH** |
| R10 | goalが空/30文字未満、曖昧マーカー（など/適宜/よしなに/TBD…） | HIGH / MEDIUM |
| R11 | 要求が名指しするパスが存在しない | MEDIUM |

判定結果は毎回 `preflight.json` / `preflight.md` としてrunディレクトリに保存され、
fast path が無効でも risk は観測できます。

### 有効化（既定は off）

```json
{
  "workflow": {
    "fast_path": "off",                    // off | auto | force
    "fast_path_on_test_failure": "stop",   // stop | fallback_to_qa
    "fast_path_on_no_change": "fallback"   // fallback | stop
  }
}
```
**既定 `off` のため、opt-inするまで `agent-flow run` の挙動は従来と完全に同一です**
（selftest がこの不変性を明示的に検証しています）。

```bash
./tools/agent-flow run --file req.md --claude --auto              # configに従う
./tools/agent-flow run --file req.md --claude --auto --mode fast  # LOWのときのみfast path
./tools/agent-flow run --file req.md --claude --auto --mode baseline  # 常に通常workflow
```

**`--mode fast` はリスクゲートを下げられません。** preflight が LOW 以外なら
exit 6 で拒否され、AIは一度も呼ばれません。フラグは fast path を*抑止*できますが
*許可*はできない、という非対称性を意図的に持たせています。

### fast path でも維持される停止条件

fast path は専用の実装を持たず、既存の `cmd_implement` を経由します。
そのため以下は**構造的に**継承されます。

| 条件 | 動作 |
|---|---|
| EXTERNAL_CHANGE_DETECTED | STOP（fallbackしない。他プロセスが触ったツリーでAIを再駆動しない） |
| REVERTED_CHANGES | STOP（データ消失の可能性） |
| lock保持中 / claude CLI不在 / implement異常終了 | STOP |
| preflight再評価がLOWでない | baseline へ FALLBACK |
| 変更が1つも生成されなかった | baseline へ FALLBACK（LOW誤判定の典型症状） |
| implementが「仕様確認が必要」と書いた | baseline へ FALLBACK（plannerが本来検出すべき事象） |
| テスト失敗 | 既定 STOP（`fallback_to_qa` 設定時はQA自動修正ループへ） |

fallback した run は A でも B でもないハイブリッドです。`fast_path_fallback=true` が
metadata と metrics に記録されるので、比較時は clean な結果から分離してください。

## 測定基盤と A/B 比較（`metrics` / `experiment ab`）

```bash
./tools/agent-flow metrics --all                      # 全runを表に
./tools/agent-flow metrics --compare RUN_A RUN_B      # 2つのrunを差分付きで比較
```

取得項目: executor / AI呼び出し回数（planner・implement・QA別）/ input・output・
cache read・cache creation tokens / total cost USD / elapsed / test実行回数 /
human intervention / task result / tests passed・failed / changed files。

**推測値は出力しません。** 測定できなかった値は `"unknown"` です。
特に以下は意図的な設計です。

- 3回のAI呼び出しのうち2回しかusageを報告しなかった場合、合計は `"unknown"` とし、
  部分合計は `notes` に退避します（部分合計を全体のように見せない）
- `end_time` が無ければ `elapsed_seconds` は `"unknown"`（**0にしない**）
- token記録機能の実装前に走ったrunも、`*_invoke.log` から**実測値を後追い抽出**できます
  （`token_source` が `metadata` か `invoke_log` かで出所が分かります）

### prompt cache の扱い

Anthropic の prompt cache により、**後に実行した側が安く見える**可能性があります。
本ハーネスはこれを補正せず、緩和と明示で扱います。

- `usage.input_tokens` は**キャッシュされなかった残りだけ**です。これ単体でarm間を
  比較するのは誤りなので、4フィールド（input / output / cache_read / cache_creation）を
  分離して出し、`uncached_equivalent_input_tokens`（3つの和＝キャッシュ中立の実仕事量）と
  `total_cost_usd`（実支払額）を併記します
- 順序を counterbalance（`--repeats 2 --order alternate` → A,B,B,A）
- arm間に cooldown（既定330秒＝5分TTL＋余裕）。ただし1時間TTLが使われていた場合は
  冷えないため、**保証ではなく緩和**です
- 各測定行に `cache_confound` ラベル（`unknown` は「CLIが報告しなかった」であって
  「キャッシュされなかった」ではありません）

```bash
./tools/agent-flow experiment ab \
  --baseline-repo /path/to/clean-repo \
  --request-file req.md \
  --out ./ab_results \
  --dry-run                      # まず計画だけ確認（AIを呼ばない）
```

A/B の初期状態を揃える仕組み: `git worktree` による分離 / cleanなbaseline必須（dirtyなら拒否）/
Request Packet の SHA-256 記録 / **2つのconfigの差分が `workflow.fast_path` の1キーだけであることを
実行前にassert** / arm毎に別プロセス / 逐次実行のみ / 環境情報の記録。

破壊的git操作は含みません。worktreeの削除は `--cleanup` 明示時のみ、`--force` は使わず、
自分が作った一時ディレクトリ配下であることを検証してから実行します。

## Model Escalation（v0.3）: Sonnetを既定にし、Opusは必要な局面だけで使う

このツールの token 効率の思想（後述）をモデル選択にも適用したものです。核心は一文で言えます。

> **「安いモデルだけを使う」のではなく、「高性能モデルを必要な局面だけで使う」こと。**

### モデル戦略（risk別）

| risk | 使うモデル | Opusへの扱い |
|---|---|---|
| LOW | Sonnet実装のみ（fast path） | 対象外 |
| MEDIUM | Sonnet planner + implement + QA + Sonnet fix | 対象外 |
| HIGH | 既定はbaseline workflow（Opusへ自動昇格しない） | 下記ホワイトリスト条件を満たした場合のみ **escalation candidate** |
| HUMAN_REQUIRED | — | **常に対象外**。Opusは人間の判断の代替ではない |

`.agent-flow.json`にモデルを明示指定しない限り、すべての役割（planner/implement/QA）は
既定で **Sonnet** を使います（`models.default`）。CLIの`--model`は常にconfigより優先されます。

```json
{
  "models": {"default": "sonnet", "escalation": "opus"}
}
```

### HIGH riskがescalation candidateになる条件（ホワイトリスト、保守的に開始）

1. Sonnet実装後のテスト失敗
2. `max_sonnet_fix_rounds`（既定2）回のSonnet修正後も同じ/関連するテストが失敗
3. Sonnet QAが問題を特定できたが、自力で修正できないと判断した
4. アーキテクチャ/状態遷移が複雑で、Sonnet自身がより強い推論が必要だと明言した
5. 修正が同じ根本原因の周りを堂々巡りしている
6. 要求自体は明確だが、局所的な小修正では解決できないことが判明した

条件3〜6は、Sonnet自身が `## モデルエスカレーション推奨` という見出しで構造化された
自己申告を行った場合にのみ発火します（`tools/agent_flow/escalation.py`の
`scan_sonnet_escalation_signal`）。プレーンな文章から「Sonnetが困っていそう」と
自動的に推測するコードパスは存在しません。

### escalationしてはいけないもの（絶対にOpusへ回さない）

HUMAN_REQUIRED / canonical仕様との矛盾 / 仕様の曖昧さ / secret・credentialの要求 /
破壊的操作の要求 / リポジトリ外部への変更要求 / EXTERNAL_CHANGE_DETECTED /
REVERTED_CHANGES / 未確認の外部依存追加 / セキュリティ上の判断。

これらは`tools/agent_flow/escalation.py`の`EXCLUDED_STATUSES`と、preflightのHIGH判定
そのものによって塞がれています。

**重要な制約**: 仕様不明をOpusへ丸投げして解決させることはありません。
「高性能モデルなら仕様も勝手に決めてよい」という挙動は禁止です。仕様が不明な場合は
常にHUMAN_REQUIREDへ向かい、escalationの対象にはなりません。

### HUMAN_REQUIRED と ESCALATION_READY は別の状態

```
HUMAN_REQUIRED:    仕様・設計判断が必要
ESCALATION_READY:  仕様は明確だがSonnetでは実装解決が困難
```

この2つを混同しません。OpusはHUMAN_REQUIREDの代替ではありません。
`_write_escalation_ready()`が書き込むmetadataは`halted_human_required`を
一切触らないため、`resume`のHUMAN_REQUIRED専用経路とescalationの経路は
コード上も交わりません。

### Escalation Packet（`escalation_packet.md`）

HIGH riskのrunがescalation candidateになると、runディレクトリへ
`escalation_packet.md`を書き出し、`ESCALATION_READY`のまま**停止**します。
**完全な生ログは含めません**（詳細はrun directoryを参照する形にしています）。

```
--- AGENT-FLOW ESCALATION PACKET ---

run: <run_id>
request: <title>
current_executor: CLAUDE
target_executor: OPUS
escalation_reason: 2回のSonnet修正後もテストが失敗しています（...）

detail_location:
このpacketには完全なログを含めていません。詳細は run directory を参照してください: docs/agent_runs/<run_id>

original_goal:
...

confirmed_requirements:
- ...

do_not_change:
- ...

attempts:
- Sonnet attempt 1
- Sonnet attempt 2

changed_files:
- ...

relevant_files:
- ...
relevant_functions:
- ...

current_diff_summary:
（git diff --stat の要約。フルdiffではない）

failing_tests:
- ...

tests_still_passing:
passed=...

sonnet_findings:
docs/agent_runs/<run_id>/claude_qa_002.md を参照

canonical_rules:
- RULES.md

known_non_causes:
- ...

constraints:
- 破壊的なgit操作を行わない
- do_not_changeに記載された項目を変更しない
- 確定していない仕様を新たに決めない（仕様不明はHUMAN_REQUIREDへ）

task_for_opus:
原因を特定し、既存仕様を維持したまま
現在の失敗を最小変更で修正する。

--- END AGENT-FLOW ESCALATION PACKET ---
```

Opusに渡す情報は意図的に最小化しています。デフォルトで**渡さないもの**:
過去の全run分のログ、無関係なソースファイル、ChatGPTとの会話全文、
テストログ全文、git履歴全体、plannerの冗長な思考過程。必要になった場合のみ、
人間の判断で追加で取得します。

### cost guard（`budget`）

```json
{
  "budget": {
    "max_cost_usd_per_run": null,
    "max_opus_calls_per_run": 1
  }
}
```

`max_opus_calls_per_run`（既定1）と、判明している範囲の`total_cost_usd`を
`max_cost_usd_per_run`（既定null=上限なし）と比較し、超過していればescalationを
拒否します。**Opus単価を将来値としてコードにハードコードすることはしません**。
まだ実測できていない金額を見積もりで補うことも行いません。

### 手動escalate（実Opus呼び出しはまだ実装していません）

```bash
./tools/agent-flow escalate <RUN_ID>
```

`ESCALATION_CANDIDATE`のrunに対し、cost guardの確認・承認記録
（`escalation.approved = true`）までを行います。**このコマンドは実際には
Claude/Opus CLIを呼び出しません**。将来のターンで、このコマンドの延長線上に
実Opus呼び出し（および将来の`--auto-escalate`フラグ）を配線する想定で
構造だけを用意しています。承認後に実行される想定のコマンドは画面に表示されます
（例: `claude -p --model opus < docs/agent_runs/<run_id>/escalation_packet.md`）。

### metadataのescalation状態

```yaml
escalation:
  candidate: true
  from_model: sonnet
  to_model: opus
  reason: "2回のSonnet修正後もテストが失敗しています"
  sonnet_attempts: 2
  approved: false
  executed: false
```

### ChatGPT Review Packet（ESCALATION_READY）

```
--- CHATGPT REVIEW PACKET ---

status: ESCALATION_READY
run: <run_id>

request:
<title>

sonnet:
- attempts: 2
- tests: 79 passed / 2 failed
- cost: $0.42

reason:
同じ通信更新テストが2回の修正後も失敗。

failing:
- tests/qa.test.mjs 通信更新

proposed:
Sonnet → Opus

opus_context:
Escalation Packet作成済み

human_action:
Opus escalationを実行するか確認してください。

--- END CHATGPT REVIEW PACKET ---
```

### モデル別metrics

`./tools/agent-flow metrics`は、Sonnet/Opusそれぞれについて
input/output/cache_read/cache_creation tokens と cost を分けて集計します
（`sonnet_calls`/`opus_calls`/`sonnet_cost_usd`/`opus_cost_usd`等）。
`opus_calls = 0`は「測定した上でゼロ回だった」という事実であり、
データが無くて分からない`"unknown"`とは区別しています。

## Model Policy Lock / Model Usage Audit（v0.4）

v0.3までは、AI呼び出しのたびに`config.resolve_model()`を再実行していました。
このため、同一run進行中に`.agent-flow.json`が変更されると、
planner/implement/QAで意図せず異なるモデルを使う余地がありました。v0.4はこれを閉じます。

### model policyのlock

runの最初のAI呼び出し（通常は`plan`、fast pathでは`implement`）で、
**default/escalation両方を含むmodel policy全体**を一度だけmetadataへ固定します。

```json
"model_policy": {
  "default": "sonnet",
  "escalation": "opus",
  "source": "default",
  "locked_at": "2026-09-12T00:00:00+0900",
  "config_hash": "..."
}
```

`source`は`cli_override` / `config` / `default`のいずれか（優先順位はCLI指定 > config > 既定値、
既存の`resolve_model()`と同じ）。**lock後は、そのrunに対して`.agent-flow.json`が変更されても
実行モデルは変化しません**（`tools/agent_flow/cli.py`の`_lock_model_policy()`）。

- 2回目以降の呼び出しは常にlock済みpolicyを再利用し、現在のconfigを見に行きません。
- `resume`も同じ関数を通るため、同様にlock済みpolicyを維持します。
- 新しい設定を反映したい場合は、原則として**新しいrunを作成**してください。

### CLI override（既存runへの暗黙変更を防ぐ）

既にpolicyがlockされているrunに対して`--model`を指定しても、**無言では反映されません**。
警告を表示した上でlock済みの値を使い続けます。

```
警告: このrunのmodel policyは既に固定されています（default=sonnet）。
--model opus は無視されました。新しい設定で実行するには新しいrunを作成してください。
```

`--override-model-policy`のような明示フラグは今回実装していません
（暗黙変更を防ぐという目的には「拒否/警告」で十分と判断したため）。

### config drift の検出（EXTERNAL_CHANGE_DETECTEDとは別扱い）

lock後に`.agent-flow.json`のmodels設定が変わった場合、**実行は変更せず**、
`model_policy_drift`としてmetadataに記録するだけです。config変更を勝手に元へ戻すことはしません。

```
locked:
default=sonnet
escalation=opus

current config:
default=opus
escalation=opus

action:
run continues using locked policy
```

これはEXTERNAL_CHANGE_DETECTED（作業ツリーへの想定外の変更）とは別の概念です。
意図的なconfig編集を異常として扱うものではありません。

### escalationとの整合

`model_policy.default`と`model_policy.escalation`は別々にlockされます。
通常のplanner/implement/QAは常に`default`（Sonnet）を使い、
`ESCALATION_READY`後に`agent-flow escalate`を実行したときだけ`escalation`（Opus）を使います。
HUMAN_REQUIREDのrunはこの仕組みと無関係に、引き続きモデル変更では解決しません
（`escalation.is_excluded()`が最優先で弾きます）。

### requested / policy / actual の記録

各AI呼び出しの記録に、最低限以下を保存します。

```json
{
  "role": "implement",
  "requested_model": "sonnet",
  "policy_model": "sonnet",
  "actual_models": ["claude-sonnet-5", "claude-haiku-4-5-20251001"],
  "cost_usd": 0.1
}
```

`actual_models`はCLIが実際に返した`modelUsage`のキーです。取得できなければ記録しません
（推測して埋めることはしません）。`models`キーもv0.3互換のため併記しています。

### 4状態分類（単純な文字列比較はしない）

`requested_model != actual_models`という単純比較は禁止しています。実測では、
`requested_model: sonnet`に対して`modelUsage`が`claude-sonnet-5`と
`claude-haiku-4-5-20251001`の両方を含むケースが確認されているためです。
判定は**モデルfamily単位**（`tools/agent_flow/model_audit.py`の`model_family()`）で行います。

| 状態 | 条件 |
|---|---|
| `CONSISTENT` | requested familyに対応するactual modelが確認でき、他は無い |
| `MIXED_USAGE` | requested familyは確認できるが、別familyも同じ呼び出しに含まれる（情報/警告であり、即MISMATCHにはしない） |
| `UNVERIFIED` | modelUsageが無い／requested/actualのfamilyが確信を持って識別できない |
| `MODEL_MISMATCH` | requested familyに対応するmodelが無く、observedの全てが確信を持って**別の既知family**だと識別できた場合のみ |

family判定に確信が持てない場合は、**常にUNVERIFIED側へ倒します**（安全側）。
未知のモデル名を既知のfamilyへ誤って分類することはありません
（`KNOWN_FAMILIES = ("sonnet", "opus", "haiku", "fable")`。将来のモデル名追加はこのタプルを
増やすだけで対応できる構造です）。

### metrics追加

`requested_models` / `observed_models` / `model_usage_status` /
`model_policy_drift` / `model_policy_locked_at`。
`sonnet_calls`/`opus_calls`等のper-model集計（v0.3）と併せて確認できます。
role別（planner/implement/qa/escalation）の内訳は`metrics.model_usage_by_role()`から取得できます。

### ChatGPT Review Packet

**通常は何も追加しません**（冗長化を避けるため）。問題がある場合のみ、簡潔なブロックを追記します。

```
model:
requested: sonnet
observed:
- claude-sonnet-5
- claude-haiku-4-5-20251001
status: MIXED_USAGE
```

```
status: MODEL_POLICY_DRIFT
locked: default=sonnet escalation=opus
current_config: default=opus escalation=opus
action: run continues using locked policy
```

## Context Transition（v0.5）: モデルを変えるときは会話を引き継がない

**設計思想**: モデルを変更する場合、長大な既存会話コンテキストを別モデルへ再送しません。
代わりに次の構造を使います。

```
Agent A
  ↓
compressed handoff（model_transition_packet.md）
  ↓
Agent B（新規・独立invocation）
```

目的は4つです。

1. **モデル切替時の重複input削減** — 同じ文脈を2度読ませない
2. **高価なモデルへ不要な文脈を送らない** — Opusには要約と参照だけを渡す
3. **runの再現性向上** — 「何を渡したか」がpacketとして残り、後から検証できる
4. **モデル別コスト測定を明確化** — Sonnet分とOpus分の入力規模が混ざらない

### model policy lockのタイミング改善

v0.4では最初のAI呼び出し直前にlockしていましたが、v0.5では**`agent-flow new`でrunを
作成する時点**でlockします。

```
Requestを登録（new）
  ↓ ここでmodel policyをsnapshot
.agent-flow.json変更
  ↓
plan開始
```

これにより「登録直後にconfigが変わっても、そのrunのモデルは変わらない」という保証が
plan開始前から成立します。`cmd_new`を経由しない（既存の）runにはmodel_policyが無いため、
従来通り**最初のAI呼び出し時にfallbackでlock**します（後方互換）。

### runtime escalation: 初期riskは「入口」、escalationは「実行時の証明」

v0.3〜v0.4では、HIGH risk以外はOpus escalation candidateになれませんでした。
v0.5でこの制約を廃止します。

- 静的な初期risk（LOW/MEDIUM/HIGH）は**どのworkflowに入るか**だけを決めます。
- Opus escalationは**実行時にSonnetでは解決困難と証明されたか**で判定します。

```
LOW  → fast path → Sonnet implement → test FAIL
     → baseline workflowへfallback → Sonnet fix → なお失敗 → ESCALATION_READY
MEDIUM → Sonnet workflow → 修正上限到達 → ESCALATION_READY
HIGH → 従来通り候補
```

**段階的昇格であり、失敗の代替ではありません。** LOW risk fast pathの1回目の失敗で
即Opusへ上げることはありません。必ずbaseline fallback→Sonnet fix→上限到達、という
段階を経てから`ESCALATION_READY`になります（`tools/agent_flow/cli.py`の
`_auto_fix_loop`が唯一のescalation判定経路であり、fast path失敗から直接Opusへ
向かうコードパスは存在しません）。

### escalationの前提条件（riskに関係なく必須）

- design_statusがconfirmedである（仕様不明はHUMAN_REQUIREDへ）
- HUMAN_REQUIREDではない
- canonical rulesとの矛盾/書き換えシグナルがない
- EXTERNAL_CHANGE_DETECTEDではない
- REVERTED_CHANGESではない
- Sonnetの規定修正回数（`max_sonnet_fix_rounds`）を使い切った、または明確な
  escalation理由（Sonnetの自己申告）がある

いずれか一つでも欠けば`ESCALATION_READY`にはなりません
（`tools/agent_flow/escalation.py`の`check_preconditions()`）。

### Model Transition Packet（`model_transition_packet.md`）

Opus escalationを含む、あらゆるモデル切替に使える汎用フォーマットです。
Opus escalation時は既存の`escalation_packet.md`（`agent-flow escalate`が読む主体）に加えて、
このpacketも生成します。

```
--- AGENT-FLOW MODEL TRANSITION ---

run: ...
from_model: sonnet
to_model: opus
reason: ...

goal:
...

confirmed_requirements:
- ...

do_not_change:
- ...

current_state:
...

changed_files:
- ...
relevant_files:
- ...
relevant_functions:
- ...

current_diff_summary:
...

failing_tests:
- ...

tests_passing:
...

previous_agent_findings:
...

canonical_rules:
- ...

open_implementation_problem:
...

context_policy:
compressed_handoff

full_previous_conversation_included:
false

--- END AGENT-FLOW MODEL TRANSITION ---
```

**含めないもの**: Claude会話全文 / Plannerの長い出力全文 / 過去run全文 / 全git履歴 /
全テストログ / 無関係なソースコード。`context_policy`と
`full_previous_conversation_included`は関数の構造上の保証であり、呼び出し側が
変更できるパラメータではありません（`packet.render_model_transition_packet()`）。

このフォーマットは方向に依存しません。将来Opusが問題を解決し通常作業へ戻す場合
（reverse transition）も、Opus会話全文をSonnetへ渡さず、同じpacket方式
（`from_model=opus, to_model=sonnet`）を使う想定です。今回は実Opusを呼ばないため、
構造とテストのみ用意しています。

### context accounting

```
transition_count
transition_from_model
transition_to_model
transition_packet_bytes
transition_packet_chars
transition_context_files
full_context_reused        # 常にfalse（構造上full contextを再利用する経路が無い）
```

`transition_packet_bytes`/`chars`は実際に書き出したpacketの実測サイズです。
**token数をCLIから取得できない段階で、文字数から推定してtoken数として記録することは
しません。** token数はCLIが実際に報告した場合のみ、既存のtoken系metricsに載ります。

### model usage auditとの統合

`CONSISTENT` / `MIXED_USAGE` / `UNVERIFIED` / `MODEL_MISMATCH`
（v0.4）に加え、`MODEL_POLICY_DRIFT`をそのまま維持します。
モデル遷移についても同じ枠組みを使います
（`model_audit.classify_transition(expected_to_model, actual_models_after)`）。
`expected_to_model="opus"`に対し、実際のmodelUsageにOpus familyが一度も現れなければ
`MODEL_MISMATCH`（他familyのみ確認できた場合）または`UNVERIFIED`
（modelUsageが無い、またはfamily識別に確信が持てない場合）として記録できる構造です。
実AIを呼んでいないため、現時点ではこの分類は構造とテストのみで検証しています。

### budget guardの維持

`max_opus_calls_per_run = 1` / `max_sonnet_fix_rounds = 2` は変更していません。
Opus transition（`agent-flow escalate`）の前には必ずcost guardが働きます。
未知の料金を推定して拒否することはせず、呼び出し回数の上限は確実に適用されます。

### ChatGPT Review Packet（ESCALATION_READY、拡張）

```
status: ESCALATION_READY
run: ...

sonnet:
- attempts: 2
- tests: ...
- cost: ...

initial_risk: LOW
sonnet_attempts: 2
fallback_used: true

reason:
...

transition:
  from: Sonnet
  to: Opus
  context: compressed
  full_context_reused: false

human_action:
Opus escalationを実行するか確認してください。
```

## Managed Escalation（v0.6）: `escalate --execute`で実際にOpusを実行する

v0.3〜v0.5は`ESCALATION_READY`（承認記録のみ、実Opus呼び出しなし）で止まって
いました。v0.6は`agent-flow escalate <RUN_ID> --execute`を追加し、承認済みの
runに対して実際にOpusを1回起動します。

```bash
./tools/agent-flow escalate <RUN_ID>              # 従来通り: 承認のみ、Opusは呼ばない
./tools/agent-flow escalate <RUN_ID> --execute    # v0.6: 承認 + 実際にOpusを起動
```

### fresh invocation（Sonnet会話の非継承）

`--execute`が行うのは、Sonnetのセッションを引き継ぐことではなく、**新規・
独立したAI呼び出し**です。

```
claude_adapter.invoke(role="escalation", model=<locked escalation model>, ...)
```

Sonnetとの会話全文・思考過程・過去run全体は一切渡しません。Opusへ渡す文脈は
以下の2つの**圧縮済みpacketのみ**です（[Context Transition（v0.5）](#context-transitionv05-モデルを変えるときは会話を引き継がない)
と同じ思想）。

- `escalation_packet.md`（`agent-flow escalate`承認時に生成済み）
- `model_transition_packet.md`（`from_model`/`to_model`・確定要求・
  do_not_change・現在の差分要約などを含む圧縮済みハンドオフ）

`invocation_mode: "fresh"` / `context_policy: "compressed"` /
`full_context_reused: false` としてmetadataに記録されます
（`full_context_reused`はコード構造上、常にfalse以外になり得ません）。

### locked escalation model

呼び出すモデルは、そのrunの`new`時点（または最初のAI呼び出し時点、
後方互換の場合）にlockされた`model_policy.escalation`です
（[Model Policy Lock（v0.4）](#model-policy-lock--model-usage-auditv04)参照）。
`--execute`実行時に`.agent-flow.json`のescalation設定を変更していても、
lock済みの値がそのまま使われます（無言で追従することはありません）。

### cost guard（`max_opus_calls_per_run`）

`--execute`の前に、そのrunで過去に成功したOpus呼び出し回数を
`max_opus_calls_per_run`（既定1）と比較します。上限に達していれば拒否し、
Opusは一度も呼ばれません。1回目の`--execute`が失敗した場合でも、
同じrunに対する2回目の`--execute`は自動的には再実行されません
（人間が明示的にもう一度コマンドを実行する必要があります。もう一度実行しても
cost guardが上限を見て拒否するので、無限リトライにはなりません）。

### Opus後は必ずconfigured testsを再実行する

Opusの呼び出しがCLIエラー無く終わったこと自体は成功を意味しません。
`--execute`はOpus完了後に必ず`.agent-flow.json`の`commands.test`
（既定`npm test`相当）を再実行し、その結果だけで最終状態を判定します。

| 結果 | 最終状態 |
|---|---|
| Opus呼び出し自体が失敗（exit_code != 0等） | `ESCALATION_FAILED`（テストは再実行しない） |
| Opus完了 → 再テストPASS | `ESCALATION_RESOLVED` |
| Opus完了 → 再テストFAIL | `ESCALATION_FAILED` |

どちらの場合も`chatgpt_review_packet.md`が
`render_escalation_result_review_packet()`により上書き生成されます
（旧版は`archive_if_changed`で退避してから上書き、他のReview Packetと同じ
履歴保存ルール）。

### requested / actual model audit

Opus呼び出し後、実際に課金された`modelUsage`のfamilyを
[Model Usage Audit（v0.4）](#model-policy-lock--model-usage-auditv04)と同じ
4状態分類（`CONSISTENT`/`MIXED_USAGE`/`UNVERIFIED`/`MODEL_MISMATCH`）で判定し、
`model_usage_status_after_escalation`としてmetadataに記録します。要求した
familyのモデルが一度も課金されていなければ`MODEL_MISMATCH`、要求family以外も
混在していれば`MIXED_USAGE`です。

### transient/flakyなテスト結果を隠さない

`implement`/`qa`/`escalate`のいずれかがテストを実行するたびに、そのrun内で
初めて観測した結果（`first_test_result`）を記録し、以後上書きしません。
後の呼び出しでテストがPASSに転じても、`first_test_result`が`FAILED`だった
事実は消えず、`transient_failure_observed`としてmetadataに残ります
（`final_test_result`は直近の結果）。「最終的に直った」ことと「一度失敗した」
ことの両方を、どちらか一方で隠さずに残す設計です。

### 手動escalate（v0.3）との関係

`agent-flow escalate <RUN_ID>`（`--execute`無し）の挙動はv0.3〜v0.5から
変更していません。承認記録のみでOpusは呼びません。`--execute`は既存の
承認フローの後段に追加した拡張です。

## Reconcile / Finalize（v0.6.2）: AIを再呼び出しせず完了済みrunを確定する

Opusが既に正しく修正し、修正後テストも既にPASSしているのに、安全装置（外部
変更検出）や一時的な理由で`final_status`だけ確定できなかったrunを、**AIを
一切再呼び出しせず**再検証して確定するためのコマンドです。

```bash
./tools/agent-flow reconcile <RUN_ID>
```

必須条件（いずれか欠けても確定しない）:

- `escalation.executed = true`（AI呼び出し自体は既に完了している）
- HUMAN_REQUIRED・REVERTED_CHANGES_DETECTEDではない（これらは人間の判断が必要で、reconcileでは絶対に解決しない）
- halt時点のスナップショット（`halt_snapshot.json`、`_handle_external_change`が
  halt発生のたびに保存）と現在のgit状態を比較し、説明のつかない変更が無い
  （v0.6.1のtransient artifact除外ルールをそのまま使用）
- configured testsを再実行し、現在も確実にPASSする

これら全てが成立して初めて`ESCALATION_RESOLVED`に確定します。いずれか
失敗すれば理由を明示して停止し、**AIを自動再実行することはありません**。

`request`/`do_not_change`の**意味的な**再検証はAIを呼ばずには行えないため
reconcileでは行いません。代わりに「halt時点でAIの出力として既にレビュー・
受理された内容から何も変わっていないこと」を機械的に確認することで、
新たにdo_not_changeへ違反しうる新規変更が存在しないことを担保します。

`reconcile_count`・`reconcile_tests`・`reconcile_result`・`reconcile_elapsed`・
`additional_ai_calls`（常に0）・`additional_ai_cost`（常に0）を記録します。
既存のAI呼び出し回数・トークン・コスト・`opus_calls`等のmetricsには一切
触れません。

## Sustained Throughput Benchmark（v0.7）

**最上位の最適化目標**:

> Optimize sustained throughput under a fixed budget, not minimum latency per task.

日本語で言えば: **単発の最速完了ではなく、限られた予算・トークン枠の中で、
開発を止めずに最も多くの作業を完了することを最適化する**、という意味です。

これは「安いモデル優先」（Haikuが安いから常にHaiku）とも「強いモデル優先」
（Opusが強いから常にOpus）とも異なります。最適化対象は**モデル単価では
なく、失敗・再試行・fallbackを含めた期待総コストの最小化**です。

### 全体構成（`tools/agent_flow/benchmark.py`）

このモジュールは実AIを一切呼び出しません。既に記録済みの数値を集計・
シミュレーションするだけです。

- `BenchmarkTask`: task_id・title・task_class（`TRIVIAL`/`LOW`/`MEDIUM`、
  将来`HIGH`等を追加する場合はこのタプルを拡張するだけでよい構造）・
  goal・`validation_command`（機械検証の実体）を持つ。**モデル自身の
  自己採点を成功判定に使うことはありません**。成功判定は既存の
  `metrics._task_result()`（実際のテスト件数、またはv0.6.2 reconcileに
  よる独立した再検証の結果）をそのまま再利用します。
- `Strategy`: `name`・`label`・`chain`（モデル名の並び、例:
  `["haiku", "sonnet", "opus"]`）。**モデル名はハードコードせず**
  `.agent-flow.json`の`benchmark.strategies`から読み込みます。既定値
  として例示しているA〜D（下記）のモデル名は、この既存コードベースが
  既に使っている抽象的なfamilyラベル（`models.default`/`models.escalation`
  と同じ語彙）であり、**特定のモデルが現在実際に利用可能であることを
  確認したものではありません**。実験を行う際は、必ず`claude`/`codex`
  CLI自身で利用可能なモデル名を確認してから使ってください（推測しない）。
- `TaskAttempt`: 1回のモデル呼び出し（初回・fix round・fallback・
  escalationのいずれか）の記録（model・stage_index・cost_usd・各種
  token数）。
- `TaskResult`: 1つの(task, strategy)実行の全記録。`source`
  （`measured`/`fixture`/`simulated`のいずれか、必須）でタグ付けされ、
  `total_cost_usd`は**そのタスクで発生した全attemptのコストの合計**
  （初回＋再試行＋fix round＋fallback＋escalation）です。例えば
  Haiku $0.03で失敗→Sonnet $0.18で成功、なら`total_cost_usd = $0.21`
  であり、Haikuの$0.03だけを見て評価することはありません。

### strategy例（config.pyの既定値）

```json
{
  "benchmark": {
    "strategies": {
      "A": {"label": "Sonnet only", "chain": ["sonnet"]},
      "B": {"label": "Haiku -> Sonnet", "chain": ["haiku", "sonnet"]},
      "C": {"label": "Sonnet -> Opus", "chain": ["sonnet", "opus"]},
      "D": {"label": "Haiku -> Sonnet -> Opus", "chain": ["haiku", "sonnet", "opus"]}
    },
    "budgets_usd": [1, 5, 10]
  }
}
```

### 主要指標（`aggregate_strategy()`が返す`StrategyReport`）

1. `successful_tasks_per_dollar`
2. `average_total_cost_per_successful_task`
3. budget内での`completed_tasks`（`simulate_budget_completions()`）
4. `elapsed_stats`（成功taskの`total_elapsed_seconds`）
5. `human_interventions_per_successful_task`（v0.6.1/v0.6.2の
   `human_required_count`/`human_approval_count`/`human_total_interventions`
   を再利用。同じ成功率でも人間承認を大量に要求するstrategyは、継続運用
   上不利であることをここで可視化する）
6. `fallback_count`
7. `escalation_count`
8. `retry_fix_rounds`
9. `expensive_model_calls`（chainの2段目以降が呼ばれた回数。「どのモデルが
   高いか」を仮定せず、純粋に「最初の段より先に進んだ回数」として定義）
10. 予算超過リスク: `simulate_budget_completions()`が記録済みのcostを
    実行順（`experiment_metadata.order`）に消費していき、budgetを
    超える直前で打ち切る形でシミュレーションする（未知のcostに当たった
    時点で`capped_by_unknown_cost=True`として打ち切り、それ以降を
    推測しない）。

**never invent a number**の原則はmetrics.pyと完全に同じです。あるtaskの
attemptのうち1つでもcostが不明なら、そのtaskの`total_cost_usd`は
`"unknown"`（部分合計を総コストのように見せない）。集計対象のtaskに
1つでも不明なcostのものが混ざれば、strategy全体の`total_cost_usd`も
`"unknown"`になります。

`cost_stats`/`elapsed_stats`はmean/median/min/maxに加え、既知値の件数
(`n`)と除外した不明値の件数(`n_unknown`)を保持します。全ての
`StrategyReport`には`sample_size_caveat`が必ず付き、**現時点ではサンプル数が
少なく統計的有意差を主張できる規模ではない旨**を明記します。

### historical data integrity（実測・fixture・simulationの区別）

`TaskResult.source`は`measured`（実際に完了したagent-flow runから
`import_measured_run()`で取り込んだもの）・`fixture`（selftest専用の
決め打ちデータ）・`simulated`（人間が明示的に構築した仮定・投影データ）
のいずれかで**必須**です。`aggregate_strategy()`は**sourceが混在した
データを渡すと例外を送出**し、測定値とシミュレーション/fixtureを
黙って混ぜて集計することを防ぎます。同様に、異なるstrategy名が混在した
入力も拒否します。

`import_measured_run(repo_root, run_id, *, strategy_name, task_class, ...)`
は、実際に完了した既存run（`docs/agent_runs/<run_id>/metadata.json`）を
読むだけで、実AIは一切呼び出しません。各AI呼び出し記録
（`token_usage_by_call`、既に時系列順）をそのまま1つの`TaskAttempt`に
対応させ、成功判定は既存の`task_result`分類をそのまま使います。
`experiment_metadata`には`model`・`task`・`commit`（`start_head`）・
`workflow`（`mode`）・`order`・`cache_status`・`environment`を保存します
（`order`/`cache_status`/`environment`は呼び出し側が明示的に渡さない
限り`"unknown"`のままで、推測しません）。**異なる実験条件
（モデル・タスク内容・commit・ワークフロー・キャッシュ状態・実行環境が
異なるもの）を直接同一条件として比較しないでください。**

既存の実測データ（LOW fast path A/B実験、Managed Opus E2E）は、この
`import_measured_run()`を使ってbenchmark datasetへ取り込めます
（実データの例: 2026-09-12のManaged Opus E2E runを
`agent-flow benchmark-import <RUN_ID> --strategy C --task-class MEDIUM`
で取り込み済み。この特定のrunはSonnet段がスタブ呼び出しでtoken記録が
無いため、実Opus呼び出し1件のみのpartialな記録である点に注意）。

### CLI

```bash
./tools/agent-flow benchmark-strategies                  # 設定済みstrategy一覧
./tools/agent-flow benchmark-import <RUN_ID> \
  --strategy A --task-class LOW [--task-id ID] \
  [--order N] [--cache-status ...] [--environment ...]   # 実runを取り込む（source=measured固定）
./tools/agent-flow benchmark-report --strategy A \
  [--source measured|fixture|simulated] [--budget N ...] # 集計 + budgetシミュレーション
```

`benchmark-report`は、対象strategyの記録に複数のsourceが混在している
場合、`--source`の明示を要求して拒否します（黙って混在集計しません）。

いずれのコマンドも実AIを呼び出しません。実際にA〜Dを比較する最初の実験は、
別途`agent-flow run`を実際のモデルで実行してから`benchmark-import`する
形で行うことを想定しています（このコマンド自体は実験の実行系ではなく、
既に得られた結果の会計・集計系です）。

## Minimal Deterministic Context Reducer（v0.8）

**目的**: 高価なクラウドAIにリポジトリ全体を探索させる前に、非LLM・
決定論的な処理（`tools/agent_flow/context_reducer.py`）で検索空間を
縮小する。実AIは一切呼び出さない。

```bash
./tools/agent-flow context-reduce <RUN_ID>
```
そのrunの`request_original.md`を読み、5種の決定論的シグナルで候補
ファイルをスコアリングし、`context_candidates.json`・`context_packet.md`
をrunディレクトリへ書き出す（read-only、project sourceは変更しない）。

シグナルと配点（`RANKING_WEIGHTS`、完全公開、ブラックボックスなし）:

| シグナル | 点数 |
|---|---|
| changed_file（`git status`） | +10 |
| filename_match（キーワード1件につき） | +5 |
| content_match（ripgrepまたはPython実装フォールバック） | +3 |
| referenced_by_changed（簡易import/require解析） | +6 |
| recent_history（`git log`直近20件） | +2 |

各候補は`score`だけでなく`reasons`（理由の文字列）と`evidence`
（file/line_range/content_hash/match）を必ず保持する。`confidence`
（LOW/MEDIUM/HIGH）と`selection_incomplete`も明示的なルールで決定し、
0件は0件のまま正直に報告する（モデルの自己申告は一切使わない）。

`node_modules/`・`dist/`・画像/バイナリ拡張子・`docs/agent_runs/`
（agent-flow自身のrun記録）等は候補生成から除外する。

`ContextAccounting`（v0.7スキーマをそのまま再利用）は、binary/generated/
vendorを除いた**eligible text corpusのみ**を基準に算出する:

- `repository_total_bytes`: 参考値のみ（全tracked files、binary含む）。削減量計算には**使用しない**
- `raw_candidate_context`: eligible text corpusの推定トークン数（`estimated`）
- `deterministic_filtered_context`: 選択された候補のうちeligibleなものだけの推定トークン数（`estimated`）
- `avoided_context`: 上記2つの差（`derived`）

変更されたbinaryファイルは候補リストには出るが（`changed_file`シグナル
経由で提示する価値はあるため）、`deterministic_filtered_context`の
バイト数には算入しない。binary/generated/vendorを除外したことを
「AI token削減」として計上することは決してしない。

出力上限は`.agent-flow.json`の`context_reducer`（`max_candidate_files`・
`max_matches_per_file`・`max_context_bytes`、既定20/5/200000）で設定可能。

## Optional Local Preprocessor（v0.8.5）

**最初の用途を極力限定**: 大きなbuild/testログ → 決定論的前処理 →
（設定されていれば）optional local LLM/remote worker → evidence付き
structured JSON。

**境界**: `LocalPreprocessor` → `RuntimeAdapter` → local/remote実装、
という差し替え可能な境界を`tools/agent_flow/runtime_adapter.py`と
`tools/agent_flow/local_preprocessor.py`に分けて実装している。

```bash
./tools/agent-flow preprocess-log <RUN_ID> [--file tests.log]
```

### 決定論的抽出（常に動作する、Local LLM不要）

`FAILURE_MARKERS`（`Traceback`/`AssertionError`/`Exception`/`FAIL`/
`ERROR`、完全公開の小さな一覧）に一致する行を`LogFinding`として抽出。
各findingは元ログの行番号・内容ハッシュへのEvidence（v0.8の`Evidence`
形式を再利用）を必ず持ち、Pythonトレースバックの`File "path", line N`
形式・`path:N`形式のどちらからも、**実際にtrackedなファイルとして
存在する場合のみ**追加のEvidenceとして解決する（存在しないパスを
でっち上げることはしない）。`max_findings`・`max_input_bytes`・
`max_line_chars`で出力を制限する（`.agent-flow.json`の
`local_preprocessor.limits`、既定50/5000000/300）。

### RuntimeAdapter抽象化（optional enhancement段のみ）

決定論的抽出そのものはRuntimeAdapterではない（常に直接実行される）。
**optionalな拡張段**（local_llmまたはremote）だけがこの抽象を通す。

```python
class RuntimeAdapter(Protocol):
    TIER: str
    def is_available(self) -> bool: ...
    def describe(self) -> HardwareProfile: ...
    def run(self, text: str, *, timeout: float | None = None) -> RuntimeResult: ...
```

- `LocalLlmRuntimeAdapter`: ユーザー設定のシェルコマンド経由（例:
  ollama/llama.cppのラッパー）。特定のバイナリ・モデルの存在を仮定
  しない。コマンド未設定またはPATH上に無ければ`is_available() = False`
  （これが今夜の既定状態であり、劣化ではなく正常な状態として扱う）。
- `RemoteRuntimeAdapter`: LAN上の`host:port`という単一の設定可能な境界
  のみ。独自cluster・job queue・distributed inferenceは実装しない。
  `is_available()`は短いread-onlyのTCP接続確認のみ行い（設定変更なし）、
  未設定なら常に`False`。`run()`は**正直に未実装**（実際に疎通する
  remote workerが無い状態でwireプロトコルを推測して実装することはしない）。

**ハードウェアの抽象化**: `HardwareProfile`（kind/vram_gb/location/label）
は純粋なデータであり、コード内のどこにも特定GPUの分岐は存在しない。
RTX3070 8GBは、このドキュメントおよびテストにおける
**reference/test hardwareの一例**として扱うのみで、既定configや
実行ロジックにハードコードしていない（`config.DEFAULT_CONFIG`の
`local_preprocessor`セクションは全てgeneric/未設定）。将来
CPU-only／4-8GB／12-16GB／24GB+／LAN上の別マシンへ拡張する際も、
`HardwareProfile`と`enhancement_chain`の設定を追加するだけでよい構造。

### パイプラインの実行順序

```
決定論的抽出（常に実行、常に十分）
  ↓
enhancement_chain中で最初にis_available()==Trueなadapterを1つだけ試す
  ↓（利用可能なadapterが無い、または失敗した場合）
deterministic-onlyの結果をそのまま返す（enhancement_tier_used=None）
```

Local LLM/remoteが存在しない場合でも、この構造により常に正常な
`PreprocessorResult`（`source="deterministic"`）が返る。実Sonnet/Opus/
Haiku/Codexは一切呼び出さない（この経路には存在しない）。

### Release hardening（`LocalLlmRuntimeAdapter`）

- **shell injection**: 設定コマンドは`shlex.split`で argv リストへ変換して直接実行（`shell=True`は使わない）。`text`は常にstdin経由で渡し、コマンド文字列へ埋め込むことはしないため、注入面が構造的に存在しない
- **出力上限**: `max_output_chars`（既定10万文字、`.agent-flow.json`の`local_preprocessor.local_llm.max_output_chars`）で切り詰め、切り詰めた事実を`notes`に明記。無制限dumpをしない
- **timeout**: `timeout_seconds`（既定60秒、同じく設定可能）。ハングしたプロセスは確実に打ち切る
- **malformed output**: 標準出力・標準エラーの非UTF-8バイトは`errors="replace"`でデコードし、`UnicodeDecodeError`で例外を送出しない（`run()`は必ず`RuntimeResult(ok=False)`に落ちる契約を維持）
- **invalid JSON**: このモジュールは出力をJSONとしてパースしない（不透明な文字列として保持）ため、壊れる経路自体が存在しない
- **secret leakage**: 設定コマンドの出力に含まれうるsecretのスキャン・redactionは意図的に未実装（スコープ外、docstringに明記）。secretを含みうるコマンドを設定しないことは利用者の責任

### Interface完成（Task D、wire protocolは未実装のまま）

将来の実`RemoteRuntimeAdapter`に必要な要素を整理し、後方互換を壊さない
最小追加のみ行った:

| 要素 | 対応 |
|---|---|
| request | `run()`の`text`引数 |
| response | `RuntimeResult.output` |
| evidence | `RuntimeResult.evidence`（新規、既定は空リスト） |
| timeout | `run()`の`timeout`引数 |
| error | `RuntimeResult.ok`/`.notes`に加え、新規`error_kind`（固定語彙: `VALID_ERROR_KINDS`） |
| capability | 新規`RuntimeAdapter.capabilities() -> RuntimeCapabilities` |
| model/runtime metadata | `RuntimeCapabilities.model_name`/`.runtime_name` |

`error_kind`/`evidence`は`RuntimeResult`への追加フィールド（既定値あり）
のため、既存の`to_dict`/`from_dict`との後方互換性は壊れていない
（旧形式の辞書からの復元も引き続き動作することをテストで確認済み）。
`capabilities()`は両adapterで既定`RuntimeCapabilities()`（全て`unknown`）
を返す — 任意のシェルコマンドやまだ接続していないremote workerからは
実際のモデル名・runtime名を知りようがないため。wireプロトコル自体は
今回も実装していない（実際に疎通するworkerが無い状態で推測実装しない
という方針を継続）。

### 実QAフローへの接続（Task A、`auto_run_on_qa_failure`）

`preprocess-log`サブコマンド（手動実行）とは別に、`implement`/`qa`/
escalation実行/`reconcile`の4箇所（テストコマンドを実行し`tests.log`
を確定させた直後、`_record_test_attempt`のすぐ後）に
`cli._maybe_preprocess_failed_test_log`という橋渡しを追加した。

```
テストFAIL → tests.log確定（既存の挙動そのまま）
  ↓
auto_run_on_qa_failureがtrueで、かつ今回の試行がFAILのときだけ
  ↓
決定論的抽出（＋設定されていればenhancement）を tests.log に対して実行
  ↓
preprocessed_log.json をrunディレクトリへ保存（成果物のみ）
```

満たしている条件（すべて実装で担保、テストで確認済み）:

- **既定はオフ**: `.agent-flow.json`の`local_preprocessor.auto_run_on_qa_failure`
  （既定`false`）。オフのままなら4呼び出し箇所とも何も起きない
  （新規ファイルなし・新規メトリクスなし）— 既存のimplement/qa/
  escalate/reconcileの挙動はバイト単位で変わらない
- **opt-in**: 上記フラグを`true`にした場合のみ動作する
- **Local LLM未設定でも正常動作**: `enhancement_chain`が空のままなら
  `source="deterministic"`の結果がそのまま保存される
- **QA自体は失敗しない**: 呼び出しは`try/except Exception`で包み、
  例外は`preprocess_log_auto_run_error`としてrunのmetadataへ記録した
  上で握りつぶす。呼び出し元（`cmd_implement`/`cmd_qa`/
  `_execute_escalation`/`cmd_reconcile`）の戻り値・exit codeには一切
  影響しない
- **元のtest failure情報を隠さない**: `tests.log`自体は本関数の実行
  より前に確定済み。本関数が失敗しても`tests.log`はそのまま残る
- **evidence保持・元ログへの参照保持**: 生成される`LogFinding`はすべて
  `source_label=tests.log`を指す`Evidence`を持つ（既存の
  `deterministic_extract`のcontract通り）
- **追加のAI呼び出しなし**: このパスに`claude_adapter`/`codex_adapter`
  の呼び出しは存在しない（`local_preprocessor.py`が構造的にimportし
  ていない、既存テストで確認済み）

**あえてやらなかったこと**: 生成された`preprocessed_log.json`を既存の
AIプロンプト（Sonnet/Opusへの指示文）へ自動注入することはしていない。
これは既存のプロンプト構築ロジックに触れる変更になり、今回のスコープ
（成果物生成までで安全に止める）を超えるため、意図的に見送った。

## Environment Doctor（v0.9、read-only診断）

フレッシュな環境（別ユーザー・別PC）で最初に実行すべきコマンド。
詳しい手順は[docs/AGENT_FLOW_QUICKSTART.md](AGENT_FLOW_QUICKSTART.md)
を参照してください。

```bash
./tools/agent-flow doctor          # 人間可読
./tools/agent-flow doctor --json   # JSON出力
```

確認する内容（すべてread-only、`tools/agent_flow/doctor.py`）:

- git / python / node / npm / ripgrep / claude CLI / codex CLI の有無
  とバージョン（`--version`相当のプロセス起動のみ。インストール・
  PATH変更は一切しない）
- 設定済みの`local_preprocessor.local_llm`/`.remote`
  （`runtime_adapter.py`の`is_available()`をそのまま再利用 —
  local_llmはPATH確認のみ、remoteは短いread-only TCP接続確認のみ。
  どちらも実際にコマンドを実行したりデータを送ったりしない）
- `commands.test`/`start`/`build`/`lint`が解決可能か
  （**コマンド自体は実行しない**。実行可能ファイルの存在確認のみ）
- GPU情報（`nvidia-smi`があれば参考metadataとして表示。**この値で
  agent-flowの挙動が分岐することはない** — 非NVIDIA環境・CPUのみの
  環境でも`unknown`と表示されるだけで、診断結果にも動作にも一切
  影響しない）

どの項目が見つからなくても`doctor`自体は必ずexit 0で終わる
（診断であって実行ゲートではない）。git・pythonの両方が見つからない
場合のみ末尾に警告行が付く。

**doctorはgitリポジトリの外でも動作する（2026-09-13の
install/uninstall検証で発見・修正）。** 他の全サブコマンド
（`new`/`plan`/`implement`/`qa`/`report`等）は`find_repo_root()`経由で
実gitリポジトリを必須とするが、doctorだけは「フレッシュな環境で
最初に安全に実行できる」という目的上、zip展開直後で`git init`前の
ディレクトリ等でも例外を投げず、「git repository (cwd): not a git
repository」という診断項目として報告した上で、残りのチェック
（git/python/node/npm/ripgrep/claude/codex等の存在確認）は
そのままcwdを暫定repo_rootとして続行する。

## Local Dashboard（v0.9、read-only）

`docs/agent_runs/<RUN_ID>/`の既存成果物（metadata/metrics/Request
Packet/Context Packet/preprocess結果/test結果/Review Packet等）を
人間が視覚的に確認するためのread-only Webビューア。**GUIからagent-flow
を操作することは目的ではない**（run開始・AI呼び出し・git操作・
config変更・shell実行・file削除は一切できない — `do_GET`しか実装して
おらず、POST/PUT/DELETE等はhttp.server標準動作により自動的に
`501 Unsupported method`になる）。

```bash
./tools/agent-flow dashboard                # http://127.0.0.1:8765/
./tools/agent-flow dashboard --port 9000    # port変更
```

新しい状態DBは作らない。表示内容はすべて既存のrunディレクトリを
その場で読むだけ（`runstore.py`/`metrics.py`経由）。

表示内容: Run一覧（新しい順）/ 選択Run概要（status・risk・executor・
requested/actual model・invocation数・cost・elapsed・human
interventions）/ Pipeline（Request〜Reportの各段階、**記録が無い段は
「not recorded」と表示し、推測でcompleted扱いしない**）/ Context
（repository total・raw candidate・deterministic filtered・local
processing input/output・cloud input・avoided、それぞれ
measured/estimated/derived/unknownタグ付き。未記録は0ではなく
「not recorded」）/ Tests / Model・Cost / Local Preprocessor（source・
raw/structured bytes・圧縮率——structured側が大きい場合もそのまま
正直に表示）/ Artifact viewer（そのrunディレクトリに実在するファイルを
`html.escape()`済み`<pre>`で表示、HTML/JSとして解釈されない）。

### セキュリティ、v0.8.7 release hardening: non-loopback bindの明示化

Dashboardは認証を持たず、artifactもredactionせずそのまま表示する。
そのため既定では**loopback（127.0.0.1 / ::1 / "localhost"）以外への
bindを拒否**する。

```bash
./tools/agent-flow dashboard --host 0.0.0.0
# => 拒否される:
#   Dashboard has no authentication
#   run artifacts may contain sensitive information
#   remote exposure requires --allow-remote

./tools/agent-flow dashboard --host 0.0.0.0 --allow-remote
# => 明示指定した場合のみ起動する（完全に自己責任）
```

`is_loopback_host()`はDNS解決を一切行わない（`127.0.0.0/8`・`::1`・
文字列`"localhost"`の直接判定のみ）。**通常はlocalhost（既定の
127.0.0.1）での利用を推奨する。** LANや他ホストへ公開する意図が
本当にある場合のみ、内容にsensitiveな情報が含まれうることを理解した
上で`--allow-remote`を使うこと。

その他の変更しないセキュリティ特性（v0.9から継続）:
- run_idはリクエスト時に`runstore.list_runs()`の実在するrunと完全一致
  する場合のみ受理（traversal不可）
- artifactのfilenameはセパレータ・`..`を拒否した上で、`os.listdir()`が
  返す実在ファイルとの完全一致のみ受理し、`os.path.realpath`による
  containment検証も行う（symlinkによる脱出も遮断）
- `claude_adapter`/`codex_adapter`/`gitutil`のいずれもimportしない

## v0.10 Provider Load Distribution（2026-09-13、Night Ops振り返り対応）

2026-09-13の無人5時間run（"Night Ops"）で実際に起きた「Claude利用枠へ
負荷が集中し、Claude枠だけ先に枯れる」「予定5時間・実働約6時間24分」
という2つの問題への対応。**今回はagent-flowの全面再設計はしていない**
（既存のrisk分類・実行フロー・executor選択ロジックはそのまま）。実装
したのは計測・分類・締切チェックのみで、ルーティングの挙動自体は
デフォルトで一切変わらない。

### 実装したもの

- **Provider Usage Accounting**（`metrics.py`, `agents/codex_adapter.py`）
  Claude/Codex/Localを独立して集計できるようになった。目玉は
  Codexの実測token化: `codex exec --json`が`turn.completed`イベントで
  `usage`（input_tokens/cached_input_tokens/cache_write_input_tokens/
  output_tokens/reasoning_output_tokens）を実際に返すことを2026-09-13
  時点のcodex-cli 0.147.0で実機確認し（`docs`のどこにも事前記載が
  なかったため、`codex exec --help`と実呼び出しで検証）、
  `codex_adapter.parse_usage_jsonl()`で取り込むようにした。ただし
  **codexはcost（USD）を一切報告しない**ため、`codex_cost_usd`は常に
  `unknown`。`collect_run()`の戻り値に`claude_calls`/`codex_calls`/
  `local_calls`とそれぞれのtoken/cost集計フィールドが追加された
  （`local_*`は現状すべて0/unknown — local-preprocessorの呼び出しが
  `token_usage_by_call`へ記録される経路がまだ存在しないため。実装の
  余地であって「動いているのに0」ではない）。
- **Provider failure classification**（`failure_classify.py`）
  `PROVIDER_QUOTA_EXHAUSTED` / `RATE_LIMIT` / `CONTEXT_LIMIT` /
  `INVOCATION_FAILED`の4分類。stdout/stderr/起動エラー文字列への
  ヒューリスティック一致であり、`confidence`が`"heuristic"`か
  `"unclassified"`かを必ず併記する（分類できたと言い切れる場面としか
  言い張らない）。既存の6箇所すべての「AI呼び出し失敗」パスに
  追加済み（挙動・戻り値・exit codeは一切変更していない、純粋な
  追加計測）。無限retryのコードパスは監査した範囲では元々存在しない
  （QA自動修正ループは`max_auto_fix_rounds`で既に境界あり）。
- **Long-run deadline**（`deadline.py`, `agent-flow deadline`）
  `--started-at`/`--hours`/`--reserve-minutes`から`deadline_at`と
  `stop_new_tasks_at`を実時計（`datetime.now()`）で計算する、状態を
  持たないコマンド。AI自身の経過時間の感覚に依存しない。今回は
  `cmd_run`など既存パイプラインへの自動組み込みはしていない
  （呼ぶかどうかはオーケストレーター側＝人間またはAIエージェントの
  判断に委ねている）。
- **Provider availability / budget hint**（`config.py`の`providers`
  セクション）`{claude,codex,local}.budget_hint`（low/medium/high/
  unknown）と`quota`（常に`"unknown"`——実際のCLIから残量を取得する
  手段が存在しないため）。ルーティング判断への入力候補として用意した
  設定面のみで、これを読んで挙動を変えるロジックはまだない（下記
  Provider Routingの設計メモ参照）。
- **Metrics**: `metrics.aggregate_provider_metrics()`で
  `provider_usage_share`（実測calls数からの比率、未計測なら`unknown`）、
  `tasks_before_first_provider_exhaustion`（PROVIDER_QUOTA_EXHAUSTEDが
  最初に記録されたrunより前に完了したrun数。一度も観測されなければ
  `"not_observed"`、run自体が無ければ`unknown`）、
  `unused_provider_capacity_at_stop`（**常に`unknown`** — 測定手段が
  存在しないため。将来CLIが対応したら差し替える前提の関数）を追加。

### 設計メモ（未実装 — 次回以降の検討事項）

- **Provider Routing（B3, Codex-first）**: 提案するpolicy案は
  「TRIVIAL→deterministic、LOW→Codex first、MEDIUM→Codex first→
  failure/evidenceに応じClaude、HIGH→Claude」。既存の`classify.py`の
  risk判定とexecutor選択（`cmd_implement`のCLAUDE/CODEX分岐）は密結合
  しており、デフォルト挙動を変えると既存の全runの振る舞いに影響する
  ため、今回は実装を見送った。導入する場合は
  `workflow.default_executor_policy`のようなopt-inフラグを新設し、
  既定値では現行動作（Claudeが標準executor）を一切変えない形にすべき。
  上記の`providers.*.budget_hint`はこのpolicyへの入力として使える
  ように設計してある。
- **Conversational Task Intake（B7）**: `DISCUSSING → PROPOSED →
  APPROVED → RUNNING → REVIEW → DONE`という状態遷移をRequest Packet
  の前段に置く案。最小data modelとしては、既存の`packet.py`の
  Request Packetに`status`フィールドを1つ追加し、`new`が
  `DISCUSSING`で作成→人間またはAIの対話で内容を詰める→`APPROVED`に
  なって初めて`plan`/`implement`が動く、という形が既存構造に一番
  近い拡張になる。外部ChatGPT API連携・pluginは今回スコープ外とした
  指示どおり実装していない。
- **Dashboard可視化（B8）**: `dashboard.py`は既に`executor`/`model`と
  step別status tableを持っており、「誰が何を担当したか」の主要な
  metadataは揃っている。今回追加したprovider別内訳
  （`claude_calls`/`codex_calls`/`local_calls`等）も`collect_run()`
  経由で既に取得可能なため、**表示側の追加metadataは不要**——見た目の
  実装（テーブルへの列追加等）だけが残っている。今回は指示どおり
  大規模なDashboard改造はしていない。
- **Local LLM（B9）**: このManjaro機には実行可能なLocal LLM runtime/
  GPUが無いため、実接続は行っていない。`config.py`の`local_preprocessor`
  セクション、`local`のprovider集計フィールド、`unused_provider_
  capacity_at_stop`のような関数シグネチャは、将来local runtimeが
  繋がった際にそのまま値を埋められるよう設計してある（interfaceの
  形は変えなくて済むはず、という設計上の期待であり、実際に繋いで
  検証したものではない）。

## v0.11 Codex-first routing と Context-first prompting（2026-09-14）

### Codex-first routing

`routing.py`（LLM呼び出しなし）が、既存の静的preflight risk（LOW/MEDIUM/
HIGH、preflight.py、変更なし）と`providers.*.budget_hint`（v0.10で追加
済み、本バージョンで初めて実際に参照）だけからexecutorを決定論的に選ぶ。
以前は非fast-pathの全requestでClaude plannerを必ず呼び、その応答文
（`## 推奨executor`）をclassify.pyがパースしてCLAUDE/CODEXを決めていた
ため、「実装executorをCodexへ変えてもClaude 0-callにならない」構造上の
問題があった。

- LOW: 常にCodex（budget_hintに関わらず。Claude呼び出し0件がacceptance
  criterion）。
- MEDIUM: デフォルトCodex first。`codex budget_hint=="low"` かつ
  `claude budget_hint`が`medium`/`high`の場合のみ直接baseline
  （Claude planner）へ。それ以外の失敗（仕様確認要求・無変更・設定次第の
  test失敗）は既存の`_run_fast_path`/`_fast_fallback_to_baseline`の
  フォールバック機構をそのまま利用（新規escalationロジックは追加して
  いない）。
- HIGH: 常にClaude、budget_hintは一切参照しない。

実E2E（安全なdummy repo、実Codex呼び出し）で発見・修正した実バグ：
`cmd_implement`のCODEXブランチが、Claude用にロックされたmodel policy
（例: `"sonnet"`）をそのまま`codex exec -m`へ渡しており、codex-cliが
HTTP 400で拒否していた（`"sonnet" model is not supported`）。これは
baseline経由でCODEXが選ばれた場合も同様に壊れていたはずで、`model=None`
に修正しcodex-cli自身の既定モデルを使うようにした。

### Context-first prompting（177,758 input tokensの診断と改善）

**診断**: LOW risk dummy task（`subtract()`を1関数追加するだけの最小
タスク）でCodex呼び出しの`turn.completed`イベントを実測したところ：

| | Run A（診断時点の実装） |
|---|---|
| input_tokens | 165,540 |
| cached_input_tokens | 133,632 |
| output_tokens (+reasoning) | 1,878 + 271 |
| command_execution数 | 6 |
| 検索系コマンド数 | 3（`rg --files`、`find`×2） |
| 読み込み対象ファイル数（heuristic） | 7（うち`docs/AI_HANDOFF.md`と
  `docs/agent_reports/templates/codex_report_template.md`はこの
  dummy repoに**存在しない**） |
| 重複読み込み | 1件（自分が書いたreportを2回読む） |

`agent-flow`が送るCodexプロンプト自体はわずか2,260バイトで、
「`docs/AI_HANDOFF.md`と`{spec}`を読んでください」という**存在確認を
していない**指示と、plannerを経由しない（fast/routed path）場合は
`plan_sections`が空のため生まれる複数の「(claude_plan.mdに記載なし)」
placeholderだけの内容だった。加えて「完了条件」に`npm test`が**test
commandの設定値を無視してハードコード**されていた（このdummy repoは
npmを使わないのに、Codexが`package.json`の有無を律儀に確認しに行く
無駄なコマンドが実際に発生した）。既存の`context_reducer.py`
（deterministic Context Reducer、v0.8で実装済み）は、fast/routed path
のCodex実装ステップからは**一度も呼ばれていなかった**。

`input_tokens`と`cached_input_tokens`の包含関係（`cached_input_tokens`
が`input_tokens`の内訳/部分集合なのか、別枠の加算値なのか）は、
codex-cli 0.147.0のREADME・`--help`・ローカルに入手可能などの資料でも
明記が見つからず、**確認できませんでした（UNKNOWN）**。そのため
`165758 - 154112`のような差分を「実消費token数」と定義することはして
いません。実測できたのは両フィールドの生値のみです。

**改善**: `_gather_fast_mode_context()`（cli.py）が、fast/routed path
でも既存の`context_reducer.reduce_context()`を呼び出し、上位候補
（既定: 最大5ファイル・合計6,000バイトまで。pointerのみの
`context_packet.md`とは別に、実際のfile contentをprompt本文へ直接
埋め込む）を`render_codex_prompt()`の新しい`supplied_files`引数へ渡す。
存在しないファイルへの参照（AI_HANDOFF.md・report template）は
`os.path.exists`で事前確認し、存在する場合のみ案内する。Codexの追加
search/readは禁止していない（sandboxはworkspace-writeのまま、
promptの文言でも明示的に許可）。

**A/B実測**（同一初期状態のdummy repoを複製、同一request、実Codex呼び出し、
単発比較・一般化は避けること）:

| | A（旧prompt） | B（context-first） | 差分 |
|---|---|---|---|
| input_tokens | 165,540 | 147,582 | -17,958（-10.8%） |
| cached_input_tokens | 133,504 | 133,632 | +128（誤差範囲） |
| output_tokens(+reasoning) | 2,149 | 1,537 | -612（-28.5%） |
| command_execution数 | 6 | 5 | -1 |
| 検索系コマンド数 | 3 | 0 | -3（100%削減） |
| 読み込み対象数（heuristic） | 7 | 4 | -3 |
| 重複読み込み | 1件 | 0件 | 解消 |
| コマンド出力バイト数 | 2,854 | 1,010 | -1,844（-64.6%） |
| elapsed | 56.5秒 | 44.9秒 | -11.6秒（-20.5%） |
| prompt_bytes | 2,260 | 3,777 | +1,517（埋め込みcontentの分） |
| tests | PASS | PASS | 変化なし |
| Claude calls | 0 | 0 | 変化なし |

confound: 2回のrunは12分ほど離れて実行されており、Codex側のcache状態
（`cached_input_tokens`が完全同一でなく128トークンだけ異なる）が両者で
完全に同一とは言えない。単発A/Bであり、一般化（「常に10%減る」等）は
していない。

### Metrics（Codex invocationごと、実測できたもののみ）

`token_usage_by_call`の各codexレコードに追加: `prompt_bytes`
`request_packet_bytes`（すべて実測、bytes）、`context_packet_bytes`
`supplied_file_count`/`supplied_source_bytes`（fast/routed pathのみ
非ゼロ、baseline pathでは実際に0であり「未計測」ではない）、
`codex_activity`（`codex_activity.py`が`--json`イベントログから解析。
`command_execution_count`/`file_change_count`/`total_command_output_
bytes`/`turn_count`/`usage`はイベントから直接の実測値、
`extra_search_count`/`extra_read_count`/`repeated_file_read_count`/
`repeated_read_bytes`はシェルコマンド文字列を正規表現で解析した
**heuristic**——Codexは任意のコマンドを実行できるため、これらは
下限の目安であり保証された正確な値ではない）。

### 外側のClaude Code sessionとの区別

本ドキュメント・metricsで言う`claude_calls`/`codex_calls`は、
**agent-flowが自分でCLIを呼び出した回数**（`claude_adapter.invoke`/
`codex_adapter.invoke`）のみを指す。現在この開発作業自体を行っている
外側のClaude Code session（Claude Sonnet 5、agent-flowを開発している
本エージェント自身）のtoken/costはこれに一切含まれない——別物であり、
このセッション自身が自分のtoken/cost使用量を取得する手段はこの環境
には存在しないため:

```
OUTER_CLAUDE_SESSION_USAGE: UNKNOWN
```

推測はしていない。

### Project Briefについて

「毎回同じ安定情報を再読している」ことは今回実測できた
（`docs/AI_HANDOFF.md`・`app.py`・`DESIGN.md`等、requestの内容に依らず
ほぼ固定のファイル集合が読まれていた）。ただし今回のA/B改善で
すでに大部分（検索コマンド3→0、読み込み7→4）が解消されたため、
Vector DB/embeddings/semantic index/巨大repository summary/AST
database/Local LLMのような大規模な仕組みは**依然として不要**という
判断を維持する。次に有効そうなのは、より単純な「小さなStable Project
Brief」（1ファイル、対象repoの不変情報だけを列挙）だが、今回は導入して
いない——上記A/B改善の効果が実運用（HEX FRONT等の実プロジェクト）でも
再現するかを先に確認してから判断すべき。

### 次に大きい浪費箇所（次回以降の候補、未着手）

- `cached_input_tokens`が両runでほぼ同一（133,504→133,632）である
  ことから、`input_tokens`の大半はCodex CLI自身のsystem prompt/tool
  定義のharness overheadであり、agent-flow側のprompt改善では削減
  できない可能性が高い（ただし包含関係がUNKNOWNのため断定はしない）。
  この部分が本当に支配的かは、複数task・複数試行での再現確認が必要。
- `.agent-flow.json`や`req.md`のような、実装対象そのものではない
  ファイルもcontext_reducerの keyword-match でsupplied_filesに入って
  しまうことがある（Run B参照）。除外リストの追加を検討する余地あり。
- Codex自身が`AGENTS.md`を探しに行く挙動（codex-cli自身の既定動作）は
  今回のprompt改善では変えられない。

## v0.12 Provider quota fallback / Pause・Resume / Active-time budget（2026-09-14）

### 変更前のrun/time semantics

runには単発の`created_at`しかなく、「進行中/停止中」を表す正式なstateは
存在しなかった（`executor=="HUMAN_REQUIRED"`や`external_change_detected`
フラグが個別に意味を持つのみ）。時間の概念はdeadline.py（v0.10、状態を
持たない単発計算コマンド）しかなく、pauseという概念自体が無かったため、
「一時停止していた時間」を除外する仕組みも存在しなかった。

### 変更後のstate model

新規`run_time.py`（実時計注入で完全にfake-clock testable、sleep不使用）が
`RunTimeState`を導入: `RUNNING`/`PAUSED`/`FINALIZING`/`DONE`/`FAILED`/
`HUMAN_REQUIRED`。**`HUMAN_REQUIRED`はこのfieldから判定に使われることは
一切ない**——既存の`meta["executor"]=="HUMAN_REQUIRED"`/
`halted_human_required`が唯一の正となる既存機構のまま（表示用にこの値を
取りうるだけ）。active時間は「閉じたsegmentの合計」として計算され、
単一incrementingカウンタは使っていない（pauseでsegmentを閉じ、resumeで
新しいsegmentを開く。ズレ・二重計上が起きない設計）。

### quota exhaustion時の挙動

`cmd_implement`のCLAUDE/CODEX実装失敗パス（実装ステップのみ、今回の
スコープ）に`provider_fallback.decide()`を接続。既存の
`failure_classify.py`（v0.10実装済み、今回初めて実際に接続）の
`PROVIDER_QUOTA_EXHAUSTED`/`RATE_LIMIT`のみをfallback/pause対象とし、
`CONTEXT_LIMIT`/`INVOCATION_FAILED`は既存のSTOP挙動のまま変更していない
（provider切替で直る性質の失敗ではないため）。

### Claude→Codex fallback / Codex→Claude fallback

`escalation.py`の既存安全判定（`is_excluded`、
`CANONICAL_CONFLICT_SIGNALS`）をそのまま再利用。安全な場合のみ
`meta["executor"]`を切替え、`PROVIDER_FALLBACK_EXIT_CODE`を返す。
`_run_fast_path`/`cmd_run`がこのexit codeを検知したら**一度だけ**
`cmd_implement`を再実行（新しい`no_codex`/`claude_only`強制なしで）。

### fallbackしない条件

HIGH risk（budget_hintに関わらず）、`HUMAN_REQUIRED`、
`EXTERNAL_CHANGE_DETECTED`、`REVERTED_CHANGES_DETECTED`、
canonical仕様矛盾シグナル、design_status未confirmed、
両provider枯渇報告済み、このrunで既に1回fallback済み
（`MAX_FALLBACKS_PER_RUN=1`、ping-pong禁止）——いずれもPAUSEへ。
非capacity系分類（CONTEXT_LIMIT/INVOCATION_FAILED）は常にSTOP
（既存挙動、無変更）。

### pause metadata

`meta["time_control"]`に`state`/`segments`/`pause_reason`/`paused_at`/
`pause_provider_state`/`active_budget_minutes`/`hard_deadline_at`/
`finalization_reserve_minutes`を保存。PAUSE時には
`runstore.save_baseline_snapshot`で現在の作業ツリーを新baselineとして
保存する（`_idle_drift_check`が使う既存機構をそのまま再利用）。

### resume safety

新規`agent-flow continue --run <id>`（既存の`resume`はHUMAN_REQUIRED用
のため名称衝突を避けて新設）。resume時は`_idle_drift_check`
（既存、無変更）をそのまま呼び出し、pause中の外部変更を検出した場合は
既存のEXTERNAL_CHANGE_DETECTED処理へ委譲する（新しいdrift検出ロジックは
一切追加していない）。

### active-time budget / hard deadline

`config.py`の`workflow.active_budget_minutes`/`hard_deadline_at`/
`finalization_reserve_minutes`（すべて既定None/0、既存runの挙動は
無変更）から`RunTimeState`を初期化。**active時間はpause中は進まず**、
**hard deadlineはpause中も実時計どおり進む**——`run_time.py`の
`active_elapsed_seconds()`/`past_hard_deadline()`で明確に分離。
`should_start_new_task()`がfinalization reserveを差し引いた残り予算と
hard deadlineの両方を見て新規タスク着手可否を返す（今回はこの関数を
呼ぶ自動finalizationループ自体はcli.pyへ組み込んでいない——関数として
提供し、`agent-flow deadline`同様、呼び出し側の判断に委ねる設計）。

### 実測（今回の開発作業自体をdogfood、安全なdisposable dummy repo）

安全のため、cli.py編集中の同一working tree上でagent-flow自身を実行する
ことはせず（run自体が不安定になるリスクを避けるため）、実装完了後の
`tools/`を毎回disposable dummy repoへコピーして実行した。

LOW risk task（`multiply()`を1関数追加）:

| | 値 |
|---|---|
| Claude calls | 0 |
| Codex calls | 1 |
| Codex input_tokens | 108,271 |
| Codex cache_read(cached)_input_tokens | 84,864 |
| Codex output_tokens(+reasoning) | 957+66 |
| Codex prompt_bytes | 3,069 |
| Codex context_packet_bytes | 1,263 |
| Codex supplied_file_count | 3 |
| Codex supplied_source_bytes | 270 |
| extra_search_count | 0 |
| extra_read_count | 5（うち1件repeated: 自分の書いたreportの再読） |
| elapsed | 31.7秒 |
| tests | PASS |

`outer_claude_session_usage: UNKNOWN`（本開発session自身のtoken/cost
取得手段は引き続き存在しない）。

### 今回やらなかったこと（意図的、次回以降の候補）

- `provider_fallback`/`_pause_run`の接続はimplementステップのみ
  （planner/QA/resume/escalateの各失敗site は既存のSTOPのまま。
  `failure_classify.py`による分類自体は全siteで既に記録されている）。
- `should_start_new_task()`を実際に呼んで新規task着手を止める
  finalizationループはcli.pyへ未接続（関数として提供のみ）。
- reset-aware spend-down、Local LLM、Conversational Task Intake、
  Dashboard改造は指示どおり未着手。ただし`providers.*`
  config面・`time_control`のフィールド形は、将来
  reset time/remaining capacityを追加しても構造を壊さずに拡張できる
  形にしてある（新フィールド追加で対応可能、既存フィールドの
  意味変更は不要）。

## v0.13 Long-run time control / Provider failure coverage拡大（2026-09-14）

### 実際に接続したlong-run経路

agent-flowには複数task/runをまたぐ内部scheduler/loopは存在しない
（長時間の無人運転は、人間または外部のAIエージェントが
`agent-flow new`/`run`を連続して呼び出すことで成立している）。
そのため「実際に使われているlong-run経路」は`cmd_new()`そのもの
——新しいtaskを作る、この関数呼び出しの瞬間——であり、ここに
`_check_session_gate()`を接続した。新しいschedulerは作っていない。

session状態（`RunTimeState`、v0.12で実装済みの同じクラスを別scopeで
再利用）は`docs/agent_runs/.session_time_control.json`に永続化
（`.current_run`ポインタと同じ形のファイル）。各`agent-flow`呼び出しは
独立プロセスのため、この永続化がないと予算がプロセスをまたいで
維持できない。

### 新task停止判定

`_check_session_gate()`が`cmd_new()`の先頭で毎回呼ばれる。
`workflow.active_budget_minutes`/`hard_deadline_at`が両方とも未設定
（既定値）なら何もチェックせず素通りする——**既存の全runと同じ
無制限挙動を一切変えていない**。

### FINALIZING遷移

active budget（finalization reserve控除後）に到達すると、
新task作成を拒否した上でsessionをFINALIZINGへ遷移する。
**進行中のrunには一切触れない**——`cmd_implement`/`cmd_qa`/
`cmd_report`はこのgateの対象外なので、budget到達の瞬間に実行中だった
taskはそのまま既存のtests/report経路で正常終了できる。

### planner / implementation / QA / resume / escalate failure behavior

実コードを調査した結果、**Codexを使うのは`cmd_implement`のCODEX
分岐のみ**で、planner・QA・resume・escalateはすべて`claude_adapter`
のみを使用しており、実装済みのCodex代替経路が存在しないことを確認した
（`grep`でCodex参照ゼロを確認）。そのため：

- **implementation**: 既存どおりfallback可能（v0.12実装済み）。
- **planner**: `has_fallback_target=False`でPAUSE専用（Codex plannerが
  存在しないため、fallbackと詐称しない）。
- **QA**: 同様にPAUSE専用（reviewerロールであり、実装先executorの
  選択ではないため、そもそもfallbackという概念が成立しない）。
- **resume**: 同様にPAUSE専用。resume自体が持つdrift検証（既存、
  無変更）はそのまま維持。
- **escalate**: 同様にPAUSE専用。Opus自体がClaudeの上位tierであり、
  「別provider」ではないため、fallbackという概念がそもそも無意味
  （brief内の懸念どおり）。

共通helper（`_route_provider_failure`の`has_fallback_target`引数）で
実装したが、各stageの意味（実装/計画/review/resume整合性/
escalation）そのものは変更していない。

### fallback上限

v0.12から変更なし：同一run内で最大1回、両provider枯渇報告済みなら
即PAUSE。今回新設したplanner/QA/resume/escalateはfallback先が
存在しないため、この上限に達するまでもなく常にPAUSE。

### PAUSEDからのcontinue区別

`RunTimeState`に`pause_category`（`PROVIDER_QUOTA_EXHAUSTED`/
`RATE_LIMIT`/`ACTIVE_BUDGET_EXHAUSTED`/`HARD_DEADLINE_REACHED`/
`MANUAL`）を追加。`agent-flow continue --session`は：

- provider容量系pauseなら普通に`.resume()`（実時計が経過すれば
  自然に解消する性質のため）。
- **budget枯渇によるFINALIZING**は、config の
  `workflow.active_budget_minutes`が記録時の値より**実際に大きく
  なっていない限り拒否**する（`RunTimeState.reopen_with_new_budget()`
  が値の比較を強制、同じ値・小さい値は例外を送出）。continueだけで
  勝手に予算を増やすことはできない。

### 実開発計測（今回もdisposable dummy repoでdogfood）

編集中のtools/自体をそのまま実行するリスクを避けるため、実装完了後に
毎回disposableなdummy repoへ`tools/`をコピーして実行した（前回・
前々回と同じ方式）。

LOW risk task（`divide()`を1関数追加、ゼロ除算のValueError処理含む）:

| | 値 |
|---|---|
| Claude calls | 0 |
| Codex calls | 1 |
| Codex input_tokens | 108,913 |
| Codex cached_input_tokens | 88,960 |
| Codex output_tokens(+reasoning) | 1,071+70 |
| prompt_bytes | 3,133 |
| context_packet_bytes | 1,271 |
| supplied_file_count | 3 |
| extra_search_count | 1 |
| extra_read_count | 4（重複0） |
| elapsed | 33.6秒 |
| tests | PASS（実際に`python3 test_app.py`を実行して確認） |

`outer_claude_session_usage: UNKNOWN`（本開発session自身のtoken/cost
取得手段は引き続き存在しない）。

### 今回やらなかったこと

- reset-aware resource rebalance、spend-down mode、speed mode、
  Conversational Task Intake、Local LLM、Dashboardは指示どおり未着手。
  ただし`RunTimeState`/`providers.*`の構造は、将来
  reset time・remaining capacity hint・現在のrun進捗を追加する際に
  既存フィールドの意味を変えずに拡張できる形を維持している
  （新フィールド追加のみで対応可能）。
- session gateは`cmd_new`にのみ接続。`cmd_run`は内部で`cmd_new`を
  呼ぶため自動的にgateが効くが、`agent-flow implement`等を
  run作成なしに単独実行するケースはgate対象外のまま
  （設計上、意図的——進行中のrunを妨げないため）。

## v1 Reset-Aware Resource Rebalance（2026-09-14）

### 目的

Claude/Codexどちらかのquota windowがまもなくresetし、そこに未使用の
余力（capacity）が残っている一方、もう片方のproviderが相対的に
逼迫している場合、その失効間近のcapacityをMEDIUM risk taskへ
再配分し、単に無駄に失効させない。**token消費量の最大化が目的ではない**
——「余っているから使う」ではなく「resetで失効する前に、既存の
安全なroutingが選ばなかった方のproviderへ寄せる」ことだけを行う。

新しいjob queue／backlog scheduler／自律的planning loopは作っていない。
既存の`cmd_new()`起点のsession-gate構造（v0.13）と、`routing.py`の
`select_executor()`が呼ばれる2箇所（`_resolve_run_mode`と
`_run_fast_path`）にそのまま接続しただけ。

### 資源状態モデル（`config.py`）

`providers.<claude|codex>`に既存の`quota`/`budget_hint`と並べて
2つのフィールドを追加：

- `remaining_capacity_hint`: `"low"|"medium"|"high"|"unknown"`
  （既定`"unknown"`）。**人間が設定する値のみ**——推測や自動計測は
  一切行わない。`budget_hint`とは別契約の値であり、意図的に混在させて
  いない（`budget_hint`は既存routing判断用、これは今回のreset判定専用）。
- `reset_at`: ISO-8601文字列またはNone（既定None）。ここではparse/
  validationを一切行わない——それは`resource_rebalance.reset_pressure()`
  の責務（不正値は常に安全側=NORMALへfallback）。

新設`resource_rebalance`セクションに2つの閾値（時間, 既定値）：
`reset_soon_hours=6.0`、`reset_elevated_hours=24.0`。

### Reset pressure判定（`resource_rebalance.reset_pressure()`）

決定論的にNORMAL/ELEVATED/HIGHの3段階を返す。安全側fallbackの原則：

- `remaining_capacity_hint`が`"unknown"`または`"low"`
  → 常にNORMAL（再配分すべき余力なしと判断、絶対に「余っている」とは
  みなさない）。
- `reset_at`が未設定・parse不能・すでに過去
  → 常にNORMAL（不正/古いreset_atを「resetが差し迫っている」という
  緊急性の根拠には絶対にしない）。
- `capacity_hint="high"` かつ reset まで `reset_soon_hours`以内
  → HIGH。
- `capacity_hint`が`"high"`または`"medium"` かつ reset まで
  `reset_elevated_hours`以内 → ELEVATED。
- それ以外 → NORMAL。

ELEVATEDは**v1では記録のみ**（`status`/`doctor`で可視化）で、
routingには一切影響しない。実際にrerouteを起こすのはHIGHのみ
——閾値を1段だけにすることで、決定論的かつ説明可能な単純な policy
のまま維持する（brief指定の「巨大なoptimization engineにしない」を
優先）。

### Rebalance適用範囲（`resource_rebalance.rebalance()`）

- **LOW riskには一切適用しない**。LOW risk taskは`routing.py`
  v0.11の「Claude calls = 0」acceptance criterionにより既に常時
  Codexへ確定しているため、そもそも再配分すべき対象ではない
  ——ここへreset pressureを絡めると、既存の重要な不変条件を再び
  開けてしまうことになるため、意図的にスコープ外とした（発案時の
  設計判断であり、brief内の3つの実例が全てLOW以外だったことからも
  一致する）。
- **HIGH riskには一切適用しない**。安全性最優先のため、両providerが
  どれだけ余っていても、HIGH riskは常にClaude固定のまま
  （`routing.py`のHIGH判定自体を変更していない）。
- **MEDIUM riskのみ**が対象。`routing.select_executor()`が通常
  選んだprovider（`normal_provider`）とは**別の**providerの
  reset pressureがHIGHのときだけ、そちらへreroute
  （`selected_provider`）する。両方が同時にHIGHでも、判定は常に
  「normal以外の方を見る」という1本のルールなので非対称にならず
  決定論的。

### 呼び出し経路

`cli._resolve_provider_with_rebalance(risk, config)`という1つの
共有helperを新設し、`_resolve_run_mode()`（fast/baseline判定）と
`_run_fast_path()`（実際のprovider選択）の両方がこれを経由する
——2箇所が別々に判断してmode選択と実際の実行providerが
食い違う、という事態を防ぐ。`routing.select_executor()`自体は
一切変更していない（rebalanceはその結果を包む層として追加）。

### 決定metadata

`runstore.update_metadata()`に以下を追加記録（fast pathの
provider選択時のみ、既存の`selected_provider`/`risk_level`/
`budget_hint_claude`/`budget_hint_codex`と並べて）：

`normal_provider`（rebalance前の通常routing結果）、
`rebalance_applied`（bool）、`rebalance_reason`、
`reset_pressure`（claude/codexそれぞれのpressure/capacity_hint/
reset_at/reasonを含む辞書）、`provider_capacity_hint`
（実際に選ばれたproviderのcapacity_hint）。

### Safety override（変更していないもの）

以下は今回一切変更していない・rebalanceが一切介入できない：

- HIGH risk判定そのもの（常にClaude）。
- `HUMAN_REQUIRED`判定（`meta["executor"]`/`halted_human_required`
  が唯一の権威、v0.7以来不変）。
- 外部変更検出（`EXTERNAL_CHANGE_DETECTED`）。
- active-time budget / finalization / hard-deadline gate
  （`cli._check_session_gate()`、v0.13）——rebalanceは
  `_resolve_run_mode`/`_run_fast_path`という、session gateを
  通過した**後**の地点でのみ呼ばれるため、構造上gateをbypassしようが
  ない（テストで確認済み、後述）。

### `status`/`doctor`への最小限の可視化

Dashboard改修は行っていない。`agent-flow status`と`agent-flow doctor`
の両方に、共有関数（`cli._print_resource_state()` /
`doctor.check_resource_state()`）で以下を追加表示：

- session state（RUNNING/PAUSED/FINALIZING等）、残りactive budget、
  hard_deadline_at（v0.13から存在、統合表示）。
- 各providerの`capacity_hint`/`reset_at`/`reset_pressure`。
- （`status`のみ）直近runのrebalance決定
  （適用有無、`normal_provider → selected_provider`、reason）。

### テスト（`tools/tests/test_resource_rebalance.py`、fake-clock only）

1. reset far away → NORMAL pressure、routing不変。
2. Codex余力+reset間近 → MEDIUM taskがCodexへreroute。
3. Claude余力+reset間近 → MEDIUM taskがClaudeへreroute。
4. HIGH risk → 両provider余っていても再配分されない。
5. `capacity_hint=unknown` → reset_atがどれだけ近くてもNORMALのまま
   （余力ありとは絶対にみなさない）。
6. FINALIZING中は、reset的には有利な条件が揃っていても新task開始を
   拒否したまま（session gateの優先順位確認）。
7. hard deadline到達も同様に優先される。
8. 両provider同時に余力+reset間近 → 常に「normal以外」を見るルールで
   決定論的に解決される（同一入力で再実行しても同じ結果）。
9. `reset_at`が過去／parse不能 → 安全側NORMALへfallback。

（LOW riskが一切rebalanceされないことの確認、ELEVATEDだけでは
rerouteされないことの確認を含め、計13 test。）

### 実開発計測（disposable dummy repoでdogfood）

前回・前々回と同じ方式：編集中の`tools/`を直接実行せず、
disposableなdummy repoへコピーして実行。

2パターンを実測。いずれも`subtract()`関数1個+unittest1個という
同一のMEDIUM risk taskで、config内のbudget_hint/remaining_capacity_hint
だけを変えて実行した。

**パターン1: rebalance不適用（normal routingと一致するケース）**

`budget_hint`は両方unknown（既定MEDIUM policyは常にcodex）、
Codexの`remaining_capacity_hint=high`+`reset_at`を約2時間後に設定。
normalの選択が既にcodexのため、rebalanceが見る「normal以外」=claude
はcapacity_hint=unknownでNORMAL pressureのまま、再配分は発生しない
（設計どおり）。

| | 値 |
|---|---|
| `normal_provider` | codex |
| `rebalance_applied` | false |
| 実行executor | CODEX |
| tests | PASS（2/2） |

**パターン2: rebalance適用（実際に再配分が発生するケース）**

`budget_hint`をclaude=medium/codex=lowに設定——既存policy
（`routing.py`）だけならMEDIUM taskはClaudeへ通常routingされる状況を
意図的に作った上で、Codexの`remaining_capacity_hint=high`+
`reset_at`を約1.9時間後に設定。実際にCodexへreroute**された**：

| | 値 |
|---|---|
| `budget_hint_claude` / `budget_hint_codex` | medium / low |
| `normal_provider`（rebalance前） | claude |
| `selected_provider`（rebalance後、実行executor） | **codex** |
| `rebalance_applied` | **true** |
| `rebalance_reason` | `CODEX_CAPACITY_HIGH_RESET_SOON (capacity_hint=high and reset in 1.9h (<= 6.0h))` |
| `reset_pressure.codex` | HIGH |
| `reset_pressure.claude` | NORMAL（capacity_hint=unknown） |
| Claude calls | 0 |
| Codex calls | 1 |
| Codex input_tokens | 125,256 |
| Codex cached_input_tokens | 101,632 |
| Codex output_tokens(+reasoning) | 1,378+156 |
| elapsed（codex exec） | 35.3秒 |
| tests | PASS（2/2、実際に`python3 test_app.py`を実行して確認） |

（付記：この計測を行ったホスト環境では、codex-cliのglobal既定
model（`gpt-6-astra`）がインストール済みCLIバージョン0.147.0では
サポートされておらず単体で400エラーになる、という
agent-flowとは無関係のホスト側の環境不整合を発見した。これは
`cli.py`のCODEX実行が`model=None`（codex-cli自身の既定を使う、
v0.11の既存の意図的な設計）である限り再現するため、計測用の
disposable copyでのみ一時的に動作確認済みの`gpt-5.5`を明示指定
して回避した。実リポジトリの`tools/`・.codex/config.tomlは
一切変更していない。次のbottleneckの1つとしても後述する。）

`outer_claude_session_usage: UNKNOWN`（本開発session自身のtoken/
cost取得手段は引き続き存在しない）。

### 今回やらなかったこと

自律的backlog scheduler、Conversational Task Intake、Local LLM
接続、Dashboard改修、speed mode、学習型adaptive routing、
Vector DB/embeddings、HEX FRONT本体——指示どおり一切着手していない。

## v1.1 Resource State Input（2026-09-14）

v1 Reset-Aware Resource Rebalanceの日常運用性改善。
`.agent-flow.json`を直接編集しなくても、CLIからprovider resource stateを設定・確認・クリアできるようにした。

### Resource State CLI

```bash
# 現在のresource stateを一覧表示
agent-flow resource status

# providerのcapacity/reset時刻を設定
agent-flow resource set claude --capacity high --reset-in 6h
agent-flow resource set codex --capacity medium --reset-at "2026-09-14T18:00:00+0900"

# 複数フィールドを同時に設定
agent-flow resource set claude --capacity high --reset-in 2d

# providerのresource stateをクリア（デフォルトへ戻す）
agent-flow resource clear claude
```

### 相対時間

`--reset-in` は `6h`（6時間後）、`2d`（2日後）、`30m`（30分後）の形式を受け付ける。
内部的にはローカルタイムゾーンの絶対ISO-8601タイムスタンプへ正規化して保存する。
`--reset-at` は従来どおり絶対ISO-8601タイムスタンプ。両者を同時指定はできない。

### Freshness tracking

`resource set` コマンドは自動的に以下を記録する：
- `resource_updated_at`: 設定変更時刻（ISO-8601）
- `resource_source`: 設定元（現在は `manual` のみ）

`resource status` と `agent-flow status` は12時間以上未更新の場合 `[STALE]` マークを表示。
`doctor` も同様にstale状態を警告し、`agent-flow resource set` での更新を促す。

reset_atを過ぎた後にcapacityを推測することは一切行わない（設計方針通り）。
古い情報はSTALEとして表示し、人間に更新を促すのみ。

### 既存Reset-Awareとの接続

`resource set` で設定した値は `.agent-flow.json` の `providers` セクションに直接書き込まれるため、
次の `agent-flow new` / `agent-flow run` 実行時に `resource_rebalance.rebalance()` が即座に反映する。
別のresource cacheは存在しない。config/stateが唯一のsource of truth。

### テスト

19テスト追加（計588、全PASS）：
- capacity set / reset-at set / reset-in set / clear
- unknown default / invalid capacity rejection / invalid time rejection
- past reset safe handling / stale detection / freshness tracking
- rebalance即時反映 / LOW不変 / HIGH不変 / far reset→通常routing
- parse_reset_time absolute/relative/garbage

## v1.2 Reset Schedule Automation（2026-09-14）

v1.1で解決した「毎回`.agent-flow.json`を手編集しなくてよい」を一歩進め、
「毎週`reset_at`を再入力しなくてよい」状態にする。providerごとの
recurring reset scheduleを一度登録すれば、以後agent-flow自身が
現在時刻から次回resetを計算する。

### 設計方針（禁止事項の確認）

- **daemon/scheduler化しない**: background process、cron、systemd
  timer、launchd、Windows Task Schedulerのいずれにも依存しない。
  すべての計算は「そのagent-flowコマンド実行時点のnow」から
  都度・決定論的に導出する（`reset_schedule.compute_reset_times()`）。
  fake-clockで完全にテスト可能（`now`引数はISO-8601文字列）。
- **capacityとscheduleは別問題**: reset時刻が分かることと、現在の
  残量が分かることは独立。scheduleから残量%を推測することは一切
  行わない。
- **別state machineを増やさない**: `reset_schedule.py`はpure functionの
  集まりで、永続stateは`.agent-flow.json`の`providers.<name>.reset_schedule`
  のみ。既存のresource_rebalance/session gateとは別のstate machineでは
  ない。

### Schedule data model

```json
"providers": {
  "claude": {
    "reset_schedule": {
      "type": "weekly",
      "weekday": "sunday",
      "time": "18:00",
      "timezone": "Asia/Tokyo",
      "after_reset_capacity_hint": "high"
    }
  },
  "codex": {
    "reset_schedule": {
      "type": "weekly",
      "weekday": "tuesday",
      "time": "04:00",
      "timezone": "Asia/Tokyo"
    }
  }
}
```

`type`フィールドを先頭に置くことで、将来`daily`/`monthly`/custom
intervalを追加してもこのモジュールの公開関数のシグネチャを
変えずに拡張できる構造にしている（v1.2では`weekly`のみ実装）。

実際のprovider reset時刻はコードへハードコードしない。すべて
ユーザー設定。

### CLI

```bash
# providerごとに独立してscheduleを登録
agent-flow resource schedule set claude --weekday sunday --time 18:00 --timezone Asia/Tokyo --after-reset-capacity high
agent-flow resource schedule set codex --weekday tuesday --time 04:00 --timezone Asia/Tokyo --after-reset-capacity medium

# 登録済みscheduleと次回resetを確認
agent-flow resource schedule status

# scheduleを削除（手動管理へ戻る）
agent-flow resource schedule clear claude
```

`--weekday`はargparse choicesでmonday〜sundayのみ許可。`--time`は
`HH:MM`（24時間表記）。`--timezone`はIANA tz database名
（`zoneinfo.ZoneInfo`で検証、不正な名前は即座に拒否）。
`--after-reset-capacity`は既存のlow/medium/high/unknownをそのまま
利用（別の数値capacity systemは作らない）。

### next reset計算

`reset_schedule.compute_reset_times(schedule, now=...)`が
`(latest_reset, next_reset)`を返す。アルゴリズムは「今週の対象曜日・
対象時刻の候補時刻」を1つ計算し、それが`now`より未来ならnext_reset
（latest_resetはその7日前）、過去または現在ならlatest_reset
（next_resetはその7日後）とするだけの単純な式で、対象曜日が今週
まだ来ていない/今週すでに過ぎた/今日ちょうどその曜日、のすべての
場合を同じ式で処理する。

timezoneは標準ライブラリの`zoneinfo`（PEP 615、Python 3.9+、新規
依存なし）を使用。DSTを持つtimezoneでも、`zoneinfo`は日時から
offsetを都度再計算するため、`+ timedelta(days=7)`のような週次演算が
DST境界をまたいでも壊れない（実測で確認済み: America/New_Yorkの
DST切替週をまたいでoffsetが自動的に-05:00→-04:00へ切り替わることを
確認）。

### reset後capacity policy（after_reset_capacity_hint）

resetが実際に起きた後のcapacityを推測することは一切しない。
ユーザーが明示的に`after_reset_capacity_hint`を設定した場合のみ、
resetを跨いだ後そのhintを採用する。未設定なら常にUNKNOWNへ
安全側fallbackする。

### Manual state優先順位（`reset_schedule.effective_resource_state()`）

Reset-Aware Resource Rebalanceが実際に使うcapacity/reset_atは、
以下のルールで解決される：

1. scheduleが未設定 -- v1.1までと完全に同じ（手動`remaining_capacity_hint`
   /`reset_at`をそのまま使用）。
2. scheduleが設定済み -- `reset_at`は常にscheduleが計算した
   next_resetを使う（毎週手入力が不要になる本質部分）。capacityは：
   - 手動`resource_updated_at` >= schedule上のlatest_reset:
     直近resetの**後**に人間が更新した値なので、まだ有効。
     manual優先、`source: manual`。
   - 手動`resource_updated_at` < latest_reset、または未設定:
     直近resetより**前**の情報で、resetを跨いで古くなっている。
     `after_reset_capacity_hint`があればそれを採用
     （`source: scheduled_reset`）、なければUNKNOWNへfallback
     （`source: None`）。

次のresetを跨いだ古いmanual stateをそのまま信用しない、という
ユーザー要求どおりの設計。

### Source tracking

既存`resource_source`を拡張し、`manual` / `scheduled_reset` /
`None`（unknown）を区別する。`agent-flow resource status`・
`agent-flow status`・`doctor`のいずれでも確認可能。

### 既存staleness機構との関係

v1.1の12時間staleness警告（`is_resource_state_stale`）は、
schedule未設定のproviderに対してのみ引き続き適用される
（後方互換、挙動変更なし）。schedule設定済みのproviderには
この12時間警告は表示しない -- schedule自身がreset境界に対する
鮮度判定を担うため、「毎週忘れずに更新してください」という
nagは不要になる（これが今回の成功条件そのもの）。

### Reset-Awareとの統合

`resource_rebalance.reset_pressure()`は内部で
`reset_schedule.effective_resource_state()`を呼ぶよう変更したが、
scheduleが未設定の場合は既存のmanual読み取りとbyte-for-byte同じ
動作をする（v1/v1.1の全32テストは無変更のままPASS）。LOW→Codex固定、
HIGH→safety優先、MEDIUMのみrebalance、というpolicyの構造自体は
一切変更していない。

### Session gateとの優先順位

active-time budget、hard deadline、FINALIZING、HUMAN_REQUIRED、
external changeはすべて今回もreset-awareより優先される。schedule
由来の有利な signal（resetが近くcapacity高、など）があっても、
FINALIZING状態から新規taskを開始させることはない（test_16で確認）。

### Visibility

`agent-flow resource status`・`agent-flow status`・`doctor`に
schedule / latest reset / next reset / reset in / capacity / source
を追加表示。Dashboard改修は行っていない。

### テスト

23テスト追加（計611、全PASS）：
- Claude/Codex独立weekly schedule（別曜日・別timezone）
- next reset計算（一般ケース、reset直前、reset直後）
- manual優先/superseded（新しい/古いmanual state）
- after_reset_capacity_hintあり/なし
- schedule clear（v1.1相当の挙動へ復帰）
- 不正timezone/time/weekday/type/after_reset_capacity_hint拒否
- provider間の完全独立性
- resource_rebalanceがschedule由来next resetのみで動作
- LOW/HIGH routing不変
- FINALIZING優先順位不変（schedule由来signalでも）

### Automatic Discovery調査結果（今回も対象外）

v1.1と同様、Claude Code CLI / Codex CLIのいずれにも、実際のquota
残量や正確なreset時刻を返す公式かつ安定したmachine-readableな
取得経路はコードベース上に見当たらない。v1.2はユーザーが登録した
schedule *時刻* から次回resetを計算するのみで、実際のquota消費量
そのものの自動取得は引き続き範囲外。

## v1.3 Provider Health preflight（2026-09-14）

「CLIが存在する」ことと「実際に呼び出せる」ことは別問題である、という
一点だけを扱う。過去のdogfoodで、`codex`はPATH上にあり`codex --version`
も通るのに、ホストの`~/.codex/config.toml`が当時のcodex-cliで使えない
modelをpinしていたため、実際の呼び出しが全てHTTP 400で失敗し、task
1件分を失った。既存のcheck（PATH有無）はこれを一切検出できなかった。

### 4状態の分類（[provider_health.py](tools/agent_flow/provider_health.py)）

| status | 意味 |
| --- | --- |
| `UNAVAILABLE` | CLIがPATH上に存在しない |
| `MISCONFIGURED` | CLIは存在するが現に壊れている（`--version`が失敗する、config.tomlが構文エラー） |
| `UNKNOWN` | ローカルの確認は全て通ったが、実際の呼び出し成功は証明できない（正常時の既定状態） |
| `AVAILABLE` | 実呼び出しの成功という証拠専用。**static checkからは決して返さない** |

### なぜAVAILABLEにならないのか

あるmodelが使えるかを決めるのはprovider側のserverであって、この
マシン上の何かではない。pinされたmodelは、存在しないかもしれないし、
別のtier限定かもしれないし、CLI出荷後に廃止されたかもしれない。
ローカルの設定ファイルにある`model = "x"`は*意図*の表明であって
*能力*の証明ではない。そこからAVAILABLEを主張することは、元の事故を
引き起こしたのと全く同じ推測になる。よってstatic preflightが正直に
言える最良の状態はUNKNOWN（「目に見える異常はない」）であり、
AVAILABLEの証明には実model呼び出しが必要だが、このmoduleはそれを
明示的に禁じられている（`codex exec`禁止、probe prompt禁止）。

pinされたmodel名は**報告はする**（呼び出しが失敗し始めたとき最初に
確認すべき場所として）。検証はできないが、提示する価値はあるため。

### 自動修復は一切しない

config.tomlの書き換え、model変更、CLIのupgradeはいずれも行わない。
判明した対処法はすべて人間向けのadvisoryとして表示するのみ。

### routingとの接続（安全側のみ）

`resource_rebalance.rebalance()`に optional な`health`引数を追加した。
用途は一つだけ：**明確に壊れているprovider（UNAVAILABLE/MISCONFIGURED）
へのreset-pressure由来のrerouteを抑止する**こと。「枠が余っている」は
「何も実行できないproviderへ仕事を振る」理由にはならない。

- rerouteを新たに*作る*ことはない
- risk基準のrouting判断（LOW→codex、HIGH→claude）には一切干渉しない
- UNKNOWNは故障扱いしない（「未証明」を「失敗」と同じ扱いにしない）
- `health`引数を省略すると健全性gateは完全に無効 = v1.2までと同一挙動
  （既存テストは全て無変更でPASS）

### LOW → Codex zero-Claude-call方針との関係（要件6の調査結果）

v0.11以来、LOW riskは無条件にCodexへ振られる。これは「LOW riskタスクの
Claude呼び出し0件」というacceptance criterionそのものであり、
`routing.select_executor()`にはこれを覆す分岐が意図的に存在しない。

Providerが明確に壊れている場合の選択肢を検討した：

1. **Claudeへ自動fallback** — 却下。zero-Claude-call不変条件を、ユーザーの
   知らないうちに破る。コスト面でも方針面でも黙って変えてよいものではない。
2. **そのまま呼び出して失敗させる** — 却下。元の事故の再現そのもの。
3. **明示的に停止して人間へ報告** — 採用。

実装は最小限で、既存の「codex CLIが見つからない」分岐と同じ形にした
（`cli._codex_health_block`）。MISCONFIGUREDのときのみ、codexを呼ばずに
`post_codex.md`へ理由・対処案・手動実行用promptのパスを書き出して停止する。
UNAVAILABLEは既存分岐がすでに担当しているため変更なし。UNKNOWNは
一切blockしない。AI呼び出しを行わないためコストも発生しない。

### Visibility

- `agent-flow doctor` — `health.claude` / `health.codex` として status・
  理由・CLI path・version・pinされたmodel・advisoryを表示。明確に壊れて
  いる場合のみ`[--]`で目立たせる（doctorをfailさせはしない）。
- `agent-flow status` — `codex CLI : あり / health=UNKNOWN` の形で1行。
- `agent-flow resource status` — provider毎にhealthとadvisoryを表示。
- Dashboardは改修していない。

### テスト

20テスト追加（計631、全PASS）。PATH検索・`--version` probe・config位置は
すべて注入可能な seam にしてあるため、実ホストのCLI状態に依存せず
決定論的に全分岐を検証できる。AI呼び出しはゼロ。

- CLIなし → UNAVAILABLE
- version取得成功 → UNKNOWN（AVAILABLEにならないことを明示的に検証）
- version非ゼロ終了／例外 → MISCONFIGURED
- config.toml構文エラー → MISCONFIGURED
- pinされたmodelがadvisoryとして出るが検証はされない（事故の再現形）
- health不良時のReset-Aware reroute抑止（MISCONFIGURED/UNAVAILABLE）
- UNKNOWNではreroute抑止されない
- `health`省略時はv1.2と同一挙動
- HIGH/LOWのrouting不変、`select_executor`がhealthに影響されないこと

## v0.1 Conversational Task Intake（2026-09-14）

既存Request Packetの**上**に、会話からの入力を整理するための一段を追加する。
Request Packet自体は実行系へ渡す内部IRとして今後もそのまま維持する。

```
human conversation
  -> Task Proposal (DISCUSSING/PROPOSED/NEEDS_REVISION)
  -> APPROVED
  -> Frozen Execution Spec（不変スナップショット）
  -> Request Packet（packet.RequestPacket、既存・無変更）
  -> 既存agent-flow（cmd_new / runstore / RunTimeState、無変更）
```

ChatGPT/Claude APIの統合は今回一切行わない。将来そこを接続できる
内部モデルとCLIを作ることが目的（詳細は最終報告の末尾を参照）。

### state（既存run state machineとは別物、意図的に最小）

`DISCUSSING` → `PROPOSED` → `NEEDS_REVISION` → `APPROVED` の4つのみ。
`RUNNING`以降は既存の`run_time.RunTimeState`が担当しており、
[task_intake.py](tools/agent_flow/task_intake.py)は一切それを再実装しない。

- goal未設定で作成 → `DISCUSSING`
- goal設定済みで作成、またはrevise後にgoalが埋まる → `PROPOSED`
- reviewerが`reject`（PROPOSEDのみ可） → `NEEDS_REVISION`
- APPROVED済みへ`revise` → `NEEDS_REVISION`（サイレント上書き禁止）
- `approve`（PROPOSEDのみ可、open_questions空必須） → `APPROVED`

### Task Proposal data model

`title / goal / requirements / do_not_change / acceptance / risk_hint /
open_questions / notes` を保持。前半5つ（title/goal/requirements/
do_not_change/notes）は既存`packet.RequestPacket`と同名・同義で、
二重schemaにならないよう意図的に揃えている。acceptance/risk_hint/
open_questionsはTask Intakeが新たに追加する概念。

### CLI

```bash
agent-flow task create --title "..." --goal "..." --requirement "..." --acceptance "..." --risk-hint medium
agent-flow task show [task_id] [--json]
agent-flow task list
agent-flow task revise [task_id] --goal "..." --open-question "..."
agent-flow task reject [task_id] --reason "..."
agent-flow task approve [task_id]
agent-flow task history [task_id]
agent-flow task to-packet [task_id] --out <path>
```

`--file <JSON>`でも同じfieldを渡せる（`--open-question ""`のような
append flagでは空文字列が1件追加されるだけで消去にならない点に注意 --
listを完全に空にしたい場合は`--file`でJSONの`"open_questions": []`を
渡すのが確実）。`task_id`は全コマンドで省略可能（省略時は
`.current_task`ポインタが指す最新task、既存`--run`省略時の挙動と同じ
慣習）。

### Revision history

`revise`のたびにversionを1増やし、`history.json`へ
`{at, version, from_state, to_state, action, changed_fields}`を
追記する（巨大なdiff engineは実装していない -- 変更されたfield名の
listのみ）。

### Approval / Freeze

`approve`が成功した瞬間、その時点の内容を`FrozenExecutionSpec`として
`frozen_spec_v{version}.json`へ書き出す。version番号は単調増加で
再利用されないため、freezeの不変性は「書き換えない」という規約では
なく構造的に保証される -- 一度書かれたversion Nのfrozen specを
後から別内容で上書きする経路がそもそも存在しない。`content_hash`は
title/goal/requirements/do_not_change/acceptance/risk_hint/notesの
canonical JSONに対するsha256。

### 承認後の変更

APPROVED済みproposalへ`revise`すると、versionを増やしつつ状態を
`NEEDS_REVISION`へ戻す（黙って上書きしない）。既に書かれた
`frozen_spec_v{旧version}.json`はそのまま残り、再度`approve`すると
新versionの内容で新しい`frozen_spec_v{新version}.json`が作られる。

### HUMAN_REQUIREDとの関係

`open_questions`が1件でも残っている状態での`approve`は常に拒否する
（`TaskIntakeError`、bypass flagなし）。これは既存の
`preflight.py`のR01（`design_status`が`confirmed`でなければMEDIUM
signal）や`escalation.py`の`is_excluded`と同じ「未解決の曖昧さを
理由なく進めない」原則を、承認前のTask Intake層でも適用したもの。
既存のHUMAN_REQUIRED安全性を弱める変更は行っていない。

### Request Packet変換

`task_intake.to_request_packet(spec)`が`packet.RequestPacket`を
直接構築する（テキストを介さない直接mapping）。
`task_intake.render_request_packet_text(spec)`は
`--- AGENT-FLOW REQUEST ---`ブロックを実際にレンダリングし、
`packet.parse_request_packet()`でパースし直せることをテストで確認
済み。`design_status`は常に`confirmed`（承認そのものが設計確定行為
であるため）。acceptance/risk_hintはRequestPacketにネイティブな
フィールドがないため、notesブロック内に人間可読な形で埋め込む
（`packet.py`の`extra_fields`は空のまま保たれ、何も誤って
トップレベルfieldとして誤パースされないことを確認済み）。

Integration seam: `agent-flow task to-packet <id> --out /tmp/x.md`
でファイルへ書き出し、`agent-flow new --file /tmp/x.md`で既存の
Request Packet経路へそのまま渡せることを実機で確認した
（既存`cmd_new`は無変更）。approve自体はAI実行もrunの作成も一切
トリガーしない -- 実行開始は常に別の明示的操作のまま。

### Persistence

`docs/agent_tasks/<task_id>/`配下に`proposal.json`（現在の状態）・
`history.json`（revision履歴）・`frozen_spec_v{N}.json`（承認毎の
不変スナップショット）を保存。新しいDBは作っておらず、既存
`docs/agent_runs/`と同じ「repo-localな平ファイル」という設計思想を
踏襲している。`.current_task`ポインタも既存`.current_run`と同型。

### テスト

30テスト追加（計661、全PASS）。AI呼び出しはゼロ。

- proposal create（goalあり/なし）・show・revise・version増加
- 承認・frozen hashの決定性
- 承認後の別taskの再編集がfrozen specへ影響しないこと
- APPROVED済みへのrevise → NEEDS_REVISION（サイレント上書きなし）
- open_questions未解決時のapprove拒否（bypassなし）
- Request Packet変換（直接object + レンダリングテキストの実パーサ経由round-trip）
- persistence/reload（複数revision後の再読み込み、list_tasks）
- 不正な状態遷移拒否（DISCUSSING/NEEDS_REVISION/APPROVED-again からのapprove、非PROPOSEDからのreject）

## v1.4 Dashboard分散状況可視化 + 日本語人間向け表示（2026-09-14）

### 目的

「今、誰が何をしているか」「どのAIへどれだけ負荷が掛かっているか」
「なぜそのproviderが選ばれたか」を人間が数秒で把握できるようにする。
既存の`ThreadingHTTPServer`構成・read-only原則・security modelは維持し、
新しいWeb frameworkは導入していない。

### Dashboardに追加した6セクション

`agent-flow dashboard`のトップページ（run一覧の上部）に、既存の
`_page()`/`<section>`パターンをそのまま踏襲した6セクションを追加：

1. **現在のTask / Run** -- `task_intake`のcurrent task（title/state/
   risk_hint）と、`runstore`のcurrent run（status/risk/selected
   provider/model/elapsed）。どちらも未着手なら「現在のtaskはありません」
   /「現在のrunはありません」と表示（クラッシュしない）。
2. **Pipeline担当** -- 要求整理/Context/実装/レビュー/テストの各stageが
   Static/Claude/Codex/Task Intake/なし、のいずれかを既存metadataから
   判定して表示。
3. **Provider Usage（全run合計）** -- `metrics.collect_runs()`を全run分
   集計。calls/input/output/cache read/cache creation/cost。
   **UNKNOWNを0扱いしない**（全runでUNKNOWNならUNKNOWN、1件でも実測が
   あればその実測分のみ合算）。
4. **Resource State** -- providerごとにcapacity_hint/source/latest
   reset/next reset/reset までの残り時間/pressure/provider health。
5. **Routing Decision** -- 現在runのmetadataから通常担当/実際の担当/
   再配分あり・なし/理由/riskを表示。
6. **Session / Long-run State** -- `RunTimeState`からstate/active budget
   残り/hard_deadline_at/finalization_reserve、PAUSED時はpause理由等。

いずれも既存の`esc()`/`fmt_value()`のみを経由してHTMLへ出力しており、
新しいHTTPルート・POST/PUT/DELETE・ファイル書き込みは一切追加していない
（read-only原則・loopback既定・no-auth警告・path検証を弱める変更は
含まれていない）。

### 日本語人間向け表示（human_labels.py）

新モジュール[human_labels.py](tools/agent_flow/human_labels.py)が、
`LOW/MEDIUM/HIGH/UNKNOWN`・`RUNNING/PAUSED/FINALIZING/DONE/FAILED/
HUMAN_REQUIRED`・`NORMAL/ELEVATED/HIGH`（reset pressure）・
`manual/scheduled_reset`・`AVAILABLE/MISCONFIGURED/UNAVAILABLE/UNKNOWN`
（provider health）・`DISCUSSING/PROPOSED/NEEDS_REVISION/APPROVED`
（task state）を日本語ラベルへ変換する。**生の値は常に併記**
（例: `"不明 (UNKNOWN)"`）し、置き換えない -- 既存automation・JSON出力・
metadata.json・configの内部値には一切影響しない（`--json`出力は無変更）。
未知の値は例外を投げず`"value (value)"`にfallbackする。

`agent-flow status`・`agent-flow resource status`・
`agent-flow resource schedule status`・`doctor`・Dashboardの該当箇所へ
この`human_labels`を適用した。

### Codex実行 profile の per-invocation制御

[codex_adapter.py](tools/agents/codex_adapter.py)の`invoke()`に
`reasoning_effort`引数を追加。`codex exec`には専用の
`--reasoning-effort`フラグが存在しない（`codex exec --help`で確認済み）
ため、汎用の`-c model_reasoning_effort="<value>"`オーバーライドを使って
invocation単位で指定する。`~/.codex/config.toml`は一切書き換えない
（既存のglobal defaultはそのまま）。

### 実Codex呼び出しによる開発分担の実証

今回の主目的の一つ「Claude週間枠を温存し通常実装をCodexへ寄せる」を
実際に実行して検証した：

- `agent-flow resource set claude --capacity low` /
  `agent-flow resource set codex --capacity high` で運用上のcapacity
  hintを更新（既存reset scheduleは変更していない）。
- Dashboard実装（`dashboard.py`の6セクション追加 + `test_dashboard.py`
  への21テスト追加）を、実際に`codex exec -m gpt-5.6-sol -c
  model_reasoning_effort="low"`で1回invocationし、Codexに実装させた。
  実測usage: input_tokens=692894 (うちcached_input_tokens=620416)、
  output_tokens=8658、reasoning_output_tokens=1136。
- `human_labels.py`本体とCLI/doctor.pyへの日本語ラベル配線はClaude自身
  が直接実装した（既存の多数の人間向け出力箇所へ横断的に触れる
  設計判断のため）。
- Codexの出力は実際に`./tools/agent-flow selftest`・
  `python3 -m unittest tools.tests.test_dashboard`・実HTTPリクエストで
  検証し、未使用import 2件（`routing`/`reset_schedule`）をClaude側で
  除去した以外は無修正でPASSした。

## v0.1 ChatGPT → Task Intake Bridge（2026-09-14）

### 目的

ChatGPT等の外部会話フロントエンドで仕様を整理したあと、人間が長い
Claude Code向けプロンプトを手でコピーする手間をなくす、最小の境界を
追加する。ChatGPT APIは組み込まない -- ChatGPTが生成した構造化JSONを
人間が1回コピー（またはファイル保存）してagent-flowへ渡せれば十分、
というのが今回のスコープ。

```
ChatGPTで会話
  ↓
Task Proposal形式のJSON（Exchange Envelope）
  ↓
agent-flow task import（新規、今回追加）
  ↓
既存Task Intake（v0.1、無変更）: show / revise / reject / approve
  ↓
Frozen Execution Spec（既存、無変更）
  ↓
Request Packet（既存、無変更）
  ↓
既存実行系（agent-flow new、無変更）
```

既存のTaskProposal / DISCUSSING・PROPOSED・NEEDS_REVISION・APPROVED /
revision history / approval freeze / Request Packet変換 /
repo-local persistenceは**一切再実装していない**。今回作ったのは
「外部フロントエンドが既存Task Intakeへ入るための境界」だけ。

### Exchange Envelope（schema_version付き薄いラッパー）

[task_bridge.py](tools/agent_flow/task_bridge.py)が定義する形式：

```json
{
  "schema_version": "1",
  "proposal": {
    "title": "...",
    "goal": "...",
    "requirements": ["...", "..."],
    "do_not_change": ["...", "..."],
    "acceptance": ["...", "..."],
    "risk_hint": "low|medium|high|unknown",
    "open_questions": ["...", "..."],
    "notes": "..."
  }
}
```

`proposal`内のfield名・意味は既存`TaskProposal`とそのまま一致（第三の
schemaを作っていない）。`schema_version`をトップレベルに置くことで、
将来versionを追加してもこのBridgeの公開関数のシグネチャを変えずに
拡張できる。v0.1が対応するのは`"1"`のみ。

### Semantic Preservation（将来拡張の余地のみ、今回は未実装）

将来VERBATIM / SEMANTIC_LOCK / COMPRESSIBLE / MACHINE_ONLYのような
per-field分類を追加できるよう、envelopeの形（トップレベルに
`schema_version`、ネストした`proposal`）は拡張を阻害しない構造にして
ある。**ただし今回はこれらの分類・自動翻訳・自動圧縮のいずれも実装
していない**（意図的に研究対象として保留）。

### CLI

```bash
agent-flow task import --file proposal.json
cat proposal.json | agent-flow task import
```
既存の`_read_text_source`（`--file` > inline > stdin、ただし
importには`--clipboard`もinline引数もない）をそのまま再利用。
新しいstdin読み込み経路は作っていない。Linux/macOS/Windowsいずれでも
動作するパイプ/ファイルのみを使用し、環境依存のクリップボード連携は
必須要件から除外した（既存portable helperの追加利用は今回不要だった）。

### Validation（意味補完なし）

[task_bridge.py](tools/agent_flow/task_bridge.py)の`parse_envelope()`
がshapeのみを検証する: 不正なJSON、schema_versionの欠落・未対応、
proposalの欠落・非object、goalの欠落・空文字列・非文字列、list
fieldの型不一致（文字列以外の要素を含む）、`proposal`内の未知の
field、`risk_hint`の不正な値、をすべて明示的に拒否する。

goal欠落をAIで推測して埋める、未知のfieldを黙って捨てる、
risk_hintの不正値を黙って`unknown`へ丸める、といった「勝手な意味
補完」は一切行わない（内部のtask_intake.revise_taskがすでに未知
fieldを拒否する設計と一貫させた）。失敗時は`BridgeValidationError`
を送出し、taskは一切作成されない（部分importは存在しない）。

### 日本語表現保持

Bridgeはどの文字列値も翻訳・要約・言い換えしない。実際に
「初心者に寄り添うように見せかけて疑問を増やす」という日本語の
goalと、「不安を煽って離脱を防ぐ」という括弧付き引用を含むnotesを
importし、その後 approve → to-packet → `agent-flow new --file`まで
実行し、**Request Packetの本文中で1文字も変化していないこと**を
実際のCLI出力で目視確認した（後述の実動作確認を参照）。

### Preview優先・承認安全性

`agent-flow task import`は成功しても**PROPOSED状態のTaskProposalを
作成するだけ**で、承認もAI実行も一切行わない。既存の
`agent-flow task show` / `revise` / `approve`がそのまま使える状態で
止まる。コマンド出力にも「この時点では承認・実行はされていません」
という明示的な注記を毎回表示する。open_questionsが残っている場合の
`approve`拒否（bypassなし）は既存`task_intake.approve_task()`の挙動
をそのまま継承しており、Bridge側で別途弱めても強めてもいない。

### Request Packetへの引き渡し

importされたtaskは、既存の`agent-flow task approve` →
`agent-flow task to-packet --out <path>` → `agent-flow new --file
<path>`という既存の経路をそのまま使って実行系へ渡せる。Bridge自体は
Request Packet生成に一切関与しない（`task_intake.render_request_packet_text`
を無変更のまま呼ぶだけ）。

### 実動作確認

disposableなrepoで実際に確認した：
1. ChatGPT風の日本語JSON（title/goal/requirements/do_not_change/
   acceptance/notesすべて日本語）を`--file`でimport → PROPOSED状態で
   作成、goal等が完全一致することを確認。
2. 同じJSONをstdin経由（`cat ... | agent-flow task import`）でも
   import成功を確認。
3. `agent-flow task approve` → `agent-flow task to-packet --out` →
   実際にRequest Packetファイルを目視し、日本語文字列が一切変化して
   いないことを確認。
4. `agent-flow new --file <packet>`で既存実行系（無変更）が
   Request Packetを正しく認識することを確認。
5. `schema_version: "99"`（未対応バージョン）を実CLIでimportし、
   exit code 1・taskが1件も作成されないこと（import前後で
   `agent-flow task list`の件数が変化しない）を確認。

### テスト

20テスト追加（計702、全PASS）: valid JSON import / stdin import /
file import / malformed JSON拒否 / schema_version拒否 / 必須field
欠落 / 型不正 / 未知field拒否 / 日本語文字列完全保持 /
open_questions保持 / importだけではapproveされない / importだけでは
AI実行されない（`runstore.get_current`が変化しない） / revise可能 /
approve可能 / frozen spec生成 / Request Packet変換 /
round-tripでの意味内容不変 / persistence/reload / 既存Task Intake
regression（`test_task_intake.py`が無修正でPASS）。

## v0.1 Codex-only External Pilot（2026-09-15）

### 目的

agent-flowを知らない外部協力者（Codex CLIは普段使う、Claudeは使わなくて
よい）が、agent-flowの計測・context削減機能を最小の負担で自分の開発へ
導入できる構成。友人の実検証を待たず、「いつ渡しても5〜10分で開始
できる状態」を今回の完了条件とした。

### Pilotの仕組み（新しいrouting/state machineは作っていない）

Pilotは既存の仕組みを組み合わせるだけの薄い層：

- `config["pilot"]`（新規、既定は全てOFF）: `enabled` / `claude_disabled`
  / `codex_model` / `codex_reasoning_effort`。[pilot.py](tools/agent_flow/pilot.py)
  の純粋なaccessor関数群のみで、副作用のある処理は持たない。
- `agent-flow pilot init`が書き込むのは`.agent-flow.json`の`pilot.*`と
  `workflow.fast_path = "force"`（**既存v0.11 fast pathをそのまま
  常時有効化するだけ**、新しいfast path実装は作っていない）。
- **Claude呼び出し0件の保証は2箇所の独立したguard**で構成される：
  1. `cmd_pilot_run`は`cmd_run`と違い、`cmd_plan`（Claude planner呼び出し）
     を一切呼ばない構造になっている。`_resolve_run_mode()`の判定結果が
     `"fast"`でなければ、実装を一切開始せず`PILOT_BLOCKED_EXIT_CODE`
     (13)で停止する。
  2. 既存の`_fast_fallback_to_baseline()`（fast pathが継続不能になった
     唯一の合流点、既存のCodex-first routing実装から流用）に
     `pilot.is_claude_disabled(config)`チェックを追加。trueならClaudeへ
     fallbackせず同じく停止する。これがdefense-in-depthの2段目。
- `agents.codex_adapter.invoke()`の既存`reasoning_effort`引数
  （`-c model_reasoning_effort="..."`、v1.4で追加済み）を、Pilot設定が
  ある場合のみ`cmd_implement`のCodex分岐へ渡す。`~/.codex/config.toml`
  は一切書き換えない。

### CLI

```bash
agent-flow pilot init --codex-model gpt-5.6-sol --codex-effort low
agent-flow pilot doctor
agent-flow pilot run "READMEへ短い説明を追加する"
agent-flow experiment export --all --out share.json
```
`pilot init`は`.agent-flow.json`のみを書き込み、git操作は一切行わない
（dirty worktreeでも安全に実行可能なことを実機確認済み）。`--allow-claude`
を明示しない限り`claude_disabled=true`が既定。

### doctor/preflight

`agent-flow pilot doctor`は既存の`provider_health.py`（Codex CLI
存在・version・設定不整合検出）を再利用したread-only確認。書き込み
権限・設定ファイル読み込み可否・指定したmodel/effortの妥当性も確認。
不足項目には日本語で対処方法（`fix_hint`）を明示し、自動修復は一切
行わない。

### Experiment Export（privacy-safe）

[experiment_export.py](tools/agent_flow/experiment_export.py)が
固定allowlistのみをexportする: timestamp/run_id/task_category
(risk)/provider/requested_model/requested_effort/
actual_model_confirmed（実際に確認できた場合のみtrue）/
actual_effort_confirmed（常にfalse -- codex-cliにeffortを返す
fieldが存在しないため）/calls/tokens（provider別）/
elapsed_seconds/test_result/failure_class/routing情報/
`human_feedback`（常にnull、人間が後から手で追記するための
optional hookのみ、アンケート機能は作っていない）。

**ソースコード本文・prompt本文・git diff本文・secrets・repo path・
changed fileの名前はexportに一切含めない**（`dict(meta)`のような
丸ごとcopyはせず、既知の安全なfieldのみを個別に転記）。取得不能な
値は`null`または`"UNKNOWN"`のまま（0への丸め込み・推測は行わない）。

### 実機確認（disposable/unrelated repoで実施）

1. `pilot doctor`（init前）→ 合格。
2. dirty worktree（未commitファイルあり）で`pilot init`実行 →
   成功し、既存の未commitファイルの内容・git statusの該当行が
   一切変化しないことを確認。
3. `pilot run --file <request>`で実際に`codex exec -m gpt-5.6-sol
   -c model_reasoning_effort="low"`が実行され、`src/math.js`へ
   `subtract`関数が実際に追加されたことを確認（invoke logに
   実際のコマンドライン全体を記録、実測token: input=143728
   cached_input=120960 output=1466、elapsed=41秒）。
4. metadata上でClaude呼び出しが0件（`calls.claude: 0`）であることを
   確認。
5. `experiment export --all --out`で実際にJSONを書き出し、
   ソースコード本文（"subtract"のような関数本体文字列）・repo絶対
   パス・prompt本文がいずれも出力に含まれないことをgrepで確認
   （run_idに含まれるtitleスラグ自体は仕様どおり含まれる -- これは
   コード内容ではない）。

### テスト

18テスト追加（計720、全PASS）: `test_pilot.py`（Pilot既定OFF・
init永続化・invalid effort拒否・Codex CLI欠如検出・LOW risk taskの
Claude呼び出し0件・init未実行時の拒否・HIGH risk taskの即時block・
dirty worktree安全性・fast_fallback guard）、
`test_experiment_export.py`（実測token export・legacy runでの
UNKNOWN保持・privacy marker/repo pathの非流出・failure_class・
CLI引数解析・round-trip）。全てAI呼び出しなし（`codex_adapter.invoke`/
`claude_adapter.invoke`を明示的にmonkeypatch）。

## v0.1 Deadline-Aware Unattended Run（2026-09-15）

### 目的

「人間が不在の時間窓の中で、providerの利用可能状態やresetを考慮しつつ
作業を進め、十分なfinalization時間を確保して、安全に停止する」ための
最小基盤。「10時間放置して最大限働かせる」ことが目的ではなく、
「戻った時点で安全に止まっていること」を優先する。

### 既存機構の薄い束ねとして実装（新しいstate machineではない）

v0.13で既に、`.session_time_control.json`（`run_time.RunTimeState`の
session版）とそれを毎回チェックする`cli._check_session_gate()`（毎回の
`agent-flow new`/`run`/`pilot run`の起点）が存在し、hard deadline到達・
active budget（finalization reserve控除後）消費時のFINALIZING自動移行
は**既にv0.13で実装済み**だった。v0.1で新規に追加したのは以下のみ：

1. `run_time.py`へ新state `WAITING_FOR_CAPACITY`を1つだけ追加
   （`RUNNING`/`PAUSED`/`FINALIZING`/`DONE`/`FAILED`/`HUMAN_REQUIRED`
   の並び）。RUNNING開始前の「まだ何も始めていない」状態で、PAUSED
   （作業中断）とは意図的に区別している。
2. [unattended.py](tools/agent_flow/unattended.py)（新規）: 決定論的な
   rule-based判定（`decide_capacity_state`）のみ。AI呼び出しなし、
   予測モデルなし。
3. `_check_session_gate()`へWAITING_FOR_CAPACITYの再評価を追加
   （既存のFINALIZING自動移行ロジックとほぼ同じ形）。
4. `agent-flow unattended start/status/preview`（新規CLI）。

**バックグラウンドプロセス・daemon・schedulerは一切作っていない**。
不在時間中の実際の進行は、人間または外部のloop/cronが
`agent-flow pilot run "<task>"`等を定期的に呼び出すことで実現する
想定。各呼び出しは既存のsession gateを自然に通過するため、
WAITING_FOR_CAPACITY→RUNNING、RUNNING→FINALIZINGの遷移も、
その定期呼び出しのたびに自動的に評価される（別途"tick"コマンドは
不要だった）。

### 状態遷移

```
WAITING_FOR_CAPACITY → RUNNING → FINALIZING → （安全停止 = 新規work開始なしの状態を維持）
```
hard deadlineは常に最優先。WAITING_FOR_CAPACITY中に到達しても、一度も
RUNNINGにならずFINALIZINGへ直行する（`RunTimeState.finalize()`を
WAITING_FOR_CAPACITYからも呼べるよう最小拡張した）。

### 入力（CLI）

```bash
agent-flow unattended preview --absence-window 10h --max-active-work 5h \
  --finalization-reserve 30m --max-capacity-wait 3h
agent-flow unattended start --absence-window 10h --max-active-work 5h
agent-flow unattended status
```
duration入力（`10h`/`30m`/`1d`）のみv0.1で対応（絶対時刻入力は
今回未対応、既存`config.parse_relative_time`と同じ表記に揃えた）。
`--finalization-reserve`既定30分、`--max-capacity-wait`既定3時間。
`start`は既存sessionがRUNNING/WAITING_FOR_CAPACITY/PAUSED/FINALIZING
のいずれかであれば`--force`なしで拒否する（不在時間窓の開始時に
既存sessionを誤って上書きするのが最も危険なため）。

### WAITING_FOR_CAPACITY判断（単純なrule-based、予測なし）

1. 少なくとも一方のproviderが「利用可能」（`provider_health`が
   明確に故障と判定しておらず、かつ`remaining_capacity_hint`が
   `low`ではない。`unknown`は利用可能として扱う——未設定の値を
   制約として扱わない、という既存routingの原則を踏襲）なら、
   即座にRUNNING。
2. 両方とも利用不可なら、次のreset時刻（`reset_schedule`/手動
   `reset_at`のいずれか、capacity_hintによるgateなしで直接参照——
   `resource_rebalance.reset_pressure()`のhours_until_resetは
   「余力の再配分」用に設計されておりcapacity=lowの場合は常に
   Noneを返すため、今回はそれを流用せず`reset_schedule.effective_resource_state()`
   のreset_atを直接使うよう設計した）を確認する。
3. resetが`--max-capacity-wait`の範囲内、かつ待った後も
   `--max-active-work` + `--finalization-reserve`分の時間が
   不在時間窓に残るなら、そのresetまでWAITING_FOR_CAPACITY。
4. それ以外（reset情報がない/範囲外/待つと時間が足りなくなる）は
   常にRUNNINGへ即進む——「両方回復するまで待つ」設計には**しない**。

### Provider単一稼働・失敗時の扱い

ACTIVE PROVIDER = 1は既存routing（1task=1provider）がそもそも保証して
おり、新たな並列制御は追加していない。provider失敗時の安全な
fallback/pause（無限retryしない）も既存`provider_fallback.py`/
`provider_health.py`をそのまま再利用し、双方向の複雑なhandoffは
v0.1のスコープ外のまま。

### UNKNOWNの扱い

`capacity_hint=unknown`は「利用不可」ではなく「利用可能」として扱う
（0や「十分」とは別の第三の意味として維持、既存原則を継承）。
reset_atが未設定・不正な形式の場合は「今すぐresetする」と推測せず、
安全側（待つ根拠なし→即開始）にfallbackする。

### Dry-run / Preview

`agent-flow unattended preview`は何も書き込まず、現在時刻・安全停止
期限・判定・待機予定・作業開始見込み・終了処理開始見込み・両provider
のcapacity/reset_pressureを日本語で表示する。`unattended start`も
同じフォーマットで実際に書き込んだ内容を表示する。`unattended status`
は現在のsession状態と、WAITING_FOR_CAPACITY中ならcapacityの再評価
結果を表示する（read-only、何も変更しない）。

### テスト

24テスト追加（計744、全PASS）。要求されたシナリオA〜G全て:
reset待機が成立するケース・待つ価値がない3パターン（reset遠すぎ/
待つと時間不足/reset情報なしで無限待機にしない）・finalization
移行・hard deadline（RUNNING中/WAITING_FOR_CAPACITY中の両方）・
max active work超過・UNKNOWN非ゼロ扱い・SAFE_STOP到達（RUNNING経由/
WAITING_FOR_CAPACITY直行の両方）。すべてfake-clock、AI呼び出しなし。

### KNOWN LIMITATION

- 実際の10時間放置runはこのセッションでは開始していない（ユーザー
  確認後に実施）。
- 不在時間中の実際の作業進行は、人間または外部loop/cronが
  `agent-flow pilot run`等を定期的に呼び出す前提——agent-flow自身は
  何もバックグラウンドで動き続けない。この「定期呼び出し」自体を
  安全に自動化する仕組み（cron設定例等）はドキュメント上の推奨のみで、
  agent-flow本体には含めていない。
- WAITING_FOR_CAPACITYの再評価は「次にagent-flowコマンドが呼ばれた
  とき」にのみ発生する（真のリアルタイム監視ではない）。外部loopの
  呼び出し間隔が長すぎると、resetを検知してRUNNINGへ移るタイミングが
  遅れる可能性がある。**v0.1.1のforeground supervisorはこの制限を
  解消した**（下記参照）。

## v0.1.1 First Live Run Hardening（2026-09-15）

初回10時間無人実走の前に、v0.1の残課題を解消する。

### Foreground Supervisor（新規CLI: `agent-flow unattended supervise`）

「寝る前に1回起動すれば、そのforeground process自身が待機・実行・
finalization・safe stopまで管理する」という要求を満たす、新しい
foreground supervisorコマンド。**daemon化はしていない**——1つの
foreground processが、内部で

```
WAITING_FOR_CAPACITY → （sleep→再評価を繰り返す） → RUNNING
  → 設定された1つのtaskを1回だけ実行 → FINALIZING → SAFE_STOP → 終了
```

を自分でループしながら管理する。実行方法：
```bash
agent-flow unattended supervise "<task>" \
  --absence-window 10h --max-active-work 5h \
  --finalization-reserve 30m --max-capacity-wait 3h
```
既存の`unattended start`/`preview`/`status`はそのまま維持。
`supervise`は「実際に1つのforeground processが最後まで面倒を見る」
新モードとして追加した。

内部実装は、v0.1の`_check_session_gate`と全く同じ決定ロジックを
[unattended.py](tools/agent_flow/unattended.py)の`supervise_step()`
という**純粋関数**（AI呼び出し・sleep・signal処理を一切含まない）
へ切り出し、それをcli.py側のloopが実際のsleep/signal/task実行で
薄く包む構成にした。これにより判定ロジック自体はfake-clockで
完全にテスト可能なまま、実際のforeground loop機構だけを分離して
実機検証できる。

### WAITING中のwake/recheck方式（busy polling禁止）

`unattended.compute_sleep_seconds()`が、wait_until/hard_deadline_at
までの実時間から次回sleep時間を算出する（`[5秒, 600秒]`にclamp）。
固定の短い間隔でpollingすることはない。AI tokenはWAITING監視だけでは
一切消費しない（`supervise_step()`はAI呼び出しを含まないことを
テストでも静的に確認済み: モジュールソース中に`claude_adapter`/
`codex_adapter`/`time.sleep`が存在しないことを確認するテストを追加）。

### 同一task/run重複防止

新規ファイル`.unattended_task.json`（`.session_time_control.json`と
同じatomic write方式）に、「このsessionのtaskへ着手したか」
「どのrun_idが作られたか」「exit_codeは何だったか」を記録する。
supervisorは設定された1つのtaskを**1 session内で1回だけ**実行し、
実行後は成功・失敗を問わず即座にFINALIZINGへ移行して終了する
（既存architecture上、同一runを非対話的に安全に"resume"する明確な
方法がないため、リトライは行わない——不明瞭な再実行方式を勝手に
作らないという方針どおり）。supervisorが再度起動された場合
（例えば誤って2回起動した場合）、`.unattended_task.json`の
`task_attempted`が既にtrueなら**何も実行せず**結果を表示して終了する
（`--force`で明示的に上書きしない限り）。実機E2Eで、同じcommandを
再度実行しても新しいrun/taskが作られないことを確認済み。

### UNKNOWN semanticsの修正

v0.1の「lowでなければ即開始」という二値判定を、三値
（`known_usable` / `known_low` / `unknown`）へ拡張した
（`unattended.classify_provider()`）。UNKNOWNのproviderが存在する
だけで開始する場合、判断理由（`CapacityDecision.basis`）は
必ず`unknown`として記録され、`known_usable`と混同されない。
実際に「capacity十分だから開始」ではなく「情報不足のため試行します
（0や十分とはみなしていません）」という文言で人間向けにも明示する。
UNKNOWNを0や「十分」に変換する既存禁止原則は維持。

### In-flight provider callのdeadline保証範囲（調査結果）

既存`logging_util.run_logged()`は`subprocess.run(..., timeout=...)`を
直接使用しており、Pythonの標準ライブラリ仕様上、timeout到達時は
子プロセスへ自動的にkillが送られ、`TimeoutExpired`として制御が
戻る（**無期限にhangする経路はない**）。既定timeoutは
`codex_adapter.invoke`が3600秒（60分）、`claude_adapter.invoke`が
1800秒（30分）。

**保証される範囲**: 1回のprovider呼び出しが無期限にぶら下がることは
ない。最悪でも上記timeout秒数以内に強制終了され、`CommandResult.
timed_out=True`として呼び出し元へ制御が戻る。

**保証されない範囲**: finalization境界やhard deadlineの直前に開始
されたcallは、その境界を最大で上記timeout秒数分オーバーランしうる
（例: finalization reserve突入の1分前にCodex callが始まった場合、
最悪60分オーバーランしうる）。呼び出し単位のtimeoutをhard
deadlineまでの残り時間に応じて動的に縮小する仕組みは、今回は
実装していない（"大規模な強制終了機構をいきなり作らない"という
方針のため）。

**初回実走での安全な上限設定**: 既存session gate
（`_check_session_gate`/`_run_fast_path`）は、budget-minus-reserve
到達後は新規taskを一切開始しないため、新規に長時間callが発生する
窓は「finalization reserveへ入る直前」に限られる。今回のsupervisorは
1 session = 1 taskであり、そのtask実行は`RUNNING`直後の1回のみ
（新規taskの繰り返し開始が無いため、複数callが積み重なってhard
deadlineを大きく超過するリスクはない）。**`--finalization-reserve`
を、使用providerの既定timeout（Codexなら60分）より十分大きく
設定することを強く推奨する**（例: `--finalization-reserve 90m`）。
これにより、1回のtask実行がfinalization reserve中に食い込んでも、
hard deadline到達前に安全側の余裕を確保できる。

**BLOCKER判定**: 「10時間無人runで永続的にぶら下がる可能性」は
確認されなかった（subprocess timeoutにより必ず制御が戻るため）。
BLOCKERとしては報告しない。ただし上記の「境界を最大60分
オーバーランしうる」制約は、finalization reserve設定で吸収する
運用が前提となる。

### Signal時の安全停止

foreground supervisorはSIGINT/SIGTERMを捕捉し、現在のloop iteration
の区切り（sleepの合間、または1回のtask実行完了直後）で安全に
終了する。複雑なsignal frameworkは作らず、フラグを立てて次の
チェックポイントで停止するだけの最小実装。sleep中は最大2秒間隔で
flagを確認するため、シグナル受信からおよそ数秒以内に停止する。

**task実行中（RUNNING、Codex呼び出し中）にsignalを受けた場合**:
現在の実装は、そのcall自体を強制終了しない（進行中のsubprocessへは
影響しない——`subprocess.run`はPython側のsignal到達で即座に中断
される保証がなく、複雑な割り込み機構を今回は作っていないため）。
ただしこれは1 session = 1 taskの設計上、そのcallはどのみち
"最後で唯一の"callであるため、signal受信後もそのまま完了を待つのは
安全側の挙動（signal到達直後にAI callを新規に開始することは絶対に
ない）。

**session破壊の防止**: `.session_time_control.json`/
`.unattended_task.json`はいずれも既存の atomic write（一時ファイル
への書き込み後`os.replace`）を使用しており、これはsignal handlerの
実装とは独立してSIGKILL等の非捕捉シグナルでも保証される——
プロセスが即座に終了しても、直前に正常完了した書き込みの内容が
破損することはない。

### テスト

16テスト追加（計760、全PASS）: WAITINGから時間経過後の再評価
（compute_sleep_seconds）・reset待ち後のRUNNING移行
（supervise_step）・busy loopしないこと（sleep秒数のclamp確認、
及びsupervise_step自体がAI呼び出し/sleepを一切含まないことの
静的確認）・deadlineでの終了（RUNNING中/WAITING中の両方）・
max active work超過時の非継続・同一task/run重複生成防止
（`.unattended_task.json`の永続化と再起動時の拒否を実CLI経由で
確認）・UNKNOWNがknown_usableとして記録されないこと・
signal安全停止（`_sleep_interruptible`のchunk化sleep挙動）。

### 短時間E2E simulation結果（実機、実Codex呼び出しを含む）

disposable repoで、reset_atを実時刻の約18秒後に設定し、実際に
`agent-flow unattended supervise`をforeground processとして起動：

1. WAITING_FOR_CAPACITY開始（両provider capacity_hint=low）。
2. busy pollingせず、5秒sleepしてから自動的に再評価。
3. reset時刻経過を検知し、RUNNINGへ自動遷移。
4. 実際に`codex exec -m gpt-5.6-sol -c model_reasoning_effort="low"`
   を1回呼び出し（実測: 20.3秒で完了、exit_code=1——このfixture環境
   固有の失敗で、supervisor自体の不具合ではない）。
5. 失敗を検知し、**リトライせず**、`.unattended_task.json`へ
   `task_attempted=true, exit_code=1`を記録。
6. 即座にFINALIZINGへ移行し、SAFE STOPとして正常終了（exit=0）。
7. 同じcommandを再実行 → 重複実行防止が働き、新しいrun/taskを
   作成せず終了。

これにより「外部cronや人間による再呼び出しなしで、1回のforeground
起動からWAITING→RUNNING→FINALIZING→SAFE_STOPまで安全に到達できる」
という今回の成功条件を実機で確認した（失敗系の安全停止も含む）。

## v0.1.2 Post-Audit Fixes（2026-09-18）

初回長時間run実測の事後解析（agent-flowを一切経由しない手動運用で
行われていたことが判明）の過程で、コードレビューにより2件の問題を
発見・修正した。実際のunattended run実行データは今回も取得できて
いない（利用実績が依然ゼロのため）が、監査自体は価値のある成果を
生んだ。

### 修正1: supervisorがsession PAUSED時にcrashするバグ

`cmd_unattended_supervise`のtask実行後処理が、`RunTimeState.finalize()`
を無条件に呼び出していた。しかしprovider quota/rate limit失敗時は
`cli._pause_run`がSESSION全体をPAUSEDにする（runだけでなく）ため、
`finalize()`（RUNNING/FINALIZING/WAITING_FOR_CAPACITYからのみ遷移
可能）はPAUSEDから呼ばれると`ValueError`で例外を送出していた。
正常系のみ検証されており、この分岐は未検証だった。

修正: `finalize()`が受理する状態でのみ呼び出すよう変更。PAUSED等
それ以外の状態は変更せずそのまま保持し、人間向けに明示するのみ。
既存の`agent-flow continue --session`がPAUSEDの再開方法をすでに
持っているため、新しい復旧経路は追加していない。

### 修正2: Resource State staleness未チェック

v1.1で`doctor`/`resource status`（人間向け表示）はcapacity_hintの
鮮度（12時間）を警告していたが、**unattended runの意思決定ロジック
自体**（`unattended.classify_provider()`）はこの鮮度を一切参照して
おらず、何日も前の手動capacity設定を新鮮なものと同様に信頼して
しまっていた（実際、このrepoの`.agent-flow.json`には2026-09-14付けの
`codex=high`設定が2026-09-18時点でも残っており、修正前はこれを
`known_usable`として扱っていたことを実機で確認）。

修正: `classify_provider()`が`config.is_resource_state_stale()`
（既存、無変更）を呼び出し、staleかつreset_scheduleが未設定の場合は
`UNKNOWN_PROBE`へ降格するよう変更。reset_schedule設定済みprovider
は対象外（そちらは既存の鮮度管理ロジックを持つため）。stale ==
「不十分」ではなく「もはや信用できない」を意味するため、`KNOWN_LOW`
ではなく`UNKNOWN_PROBE`へ倒す——UNKNOWNを0や「不十分」とみなさない
既存原則をここでも維持。

修正後、実際にこのrepoの`.agent-flow.json`（stale状態のまま）で
`unattended.decide_capacity_state()`を実行し、`basis`が`unknown`
（`known_usable`ではない）に正しく変わることを確認済み。

### テスト

3テスト追加（計764、全PASS）: session PAUSED時のsupervisor非crash
（`cmd_pilot_run`をmockして意図的にsession PAUSEDを再現）、stale
capacity_hintのUNKNOWN_PROBE降格、fresh capacity_hintは引き続き
信頼されること、reset_schedule設定済みproviderでは干渉しないこと。

## 既知の制限事項（release前に把握しておくべきこと）

実運用（dogfooding）前に把握しておくべき、意図的なtrade-offおよび
未実装の範囲をここに集約する。いずれも「隠れた欠陥」ではなく、設計上
明示的に選んだ制限・今回のスコープ外として見送った範囲。

- **`preprocess-log`はAIプロンプトへ自動注入されない**（v0.8.5 Task A）。
  `auto_run_on_qa_failure`を有効にしても、生成される`preprocessed_log.json`
  は成果物として保存されるだけで、Sonnet/Opus/Codexへの指示文へ自動的に
  混ぜ込まれることはない。既存のプロンプト構築ロジックへ手を入れる
  大きめの変更になるため、今回は意図的に見送った。
- **決定論的抽出は多段（multi-frame）のPythonトレースバックを完全には
  追えない**。1ヘッダー+1フレームの単純な形（本ツールの主要な想定）は
  正しく解決するが、複数フレームが連なる複雑なトレースバックでは、
  どのフレームのfile:line参照を採用するかまでは判定しない
  （AST/スタックフレームパーサーではなく、あくまでbest-effortの正規表現）。
- **巨大ログはtail優先で切り詰められる**（`max_input_bytes`、既定5MB）。
  失敗がログの末尾付近にある典型的なケースでは有効だが、失敗が先頭に
  あり残りが大量の正常ログで埋まっている場合は検出されない
  （dogfoodingで実際に確認済みのfalse negative、`docs/agent_runs/
  .overnight_2026-09-12/checkpoint_log.md`のcheckpoint 3参照）。
- **構造化出力は常に元ログより小さくなるわけではない**。短い行が
  大量に繰り返されるログでは、各findingに付与されるEvidence
  （行番号・ハッシュ等）のオーバーヘッドにより、構造化JSONが元の
  生ログより大きくなることを実測で確認している（同checkpoint 3参照）。
  「圧縮率」を一律の商品訴求として謳わないこと。
- **`RemoteRuntimeAdapter`のwireプロトコルは未実装**（v0.8.5 Task D）。
  接続確認（`is_available()`）のみでき、`run()`は常に
  `error_kind="not_implemented"`を返す。実際に疎通するLAN上の
  workerが用意できるまで、推測での実装はしない方針。
- **`LocalLlmRuntimeAdapter`はsecretのスキャン・redactionをしない**
  （v0.8.5 Task C、スコープ外と明記済み）。secretを含みうる出力を返す
  コマンドを設定しないことは利用者の責任。
- **`tools/agent_flow/cli.py`は約2700行の単一ファイル**。今回は
  意図的にリファクタしていない（大規模refactorは今回のスコープ外との
  明示指示のため）。新規サブコマンドを追加する際の可読性コストとして
  認識しておくこと。
- **Local Dashboard（v0.9）は認証もartifact redactionも持たない**。
  既定のloopback bindのまま使うことを強く推奨する。`--allow-remote`
  はLAN公開が本当に必要な場合のみの自己責任機能であり、有効にすると
  run artifact（Requestの内容やテスト出力等）がネットワーク上の誰から
  でも無認証で閲覧可能になる。

## オーケストレーター自身のテスト

```bash
./tools/agent-flow selftest
# または
python3 -m unittest discover -s tools/tests -v
```
外部依存なし、実際の`claude`/`codex`は呼び出さず、使い捨てのgitリポジトリ
（`tempfile`配下）に対してのみ動作します。ゲーム本体の`npm test`とは完全に
独立しています。
