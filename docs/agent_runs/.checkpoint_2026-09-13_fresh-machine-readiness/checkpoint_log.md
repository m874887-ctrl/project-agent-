# 2026-09-13: 明日の別PC・別ユーザーでの実地投入に向けた準備

前提: v0.8.5までの内容は`docs/agent_runs/.overnight_2026-09-12/
checkpoint_log.md`を参照。今日の目的は新機能開発ではなく、
「明日その場ですぐ実地試験できる状態」を作ること。優先順位は
1.stable checkpoint化 2.Fresh machine向けQuick Start 3.sample config整理
4.doctorコマンド 5.Local LLM runtime説明改善 6.dogfooding手順作成
7.measured/estimated metrics収集準備 8.known limitations整理。

実AI追加呼び出し: 0件。Local LLM実モデルdownload・runtimeインストール・
RemoteRuntimeAdapter.run()の実装・LAN protocol設計は行っていない
（すべて明日の実機判断待ちとして明示的に見送り）。

## checkpoint 4: `agent-flow doctor`（read-only環境診断、v0.9）

- `tools/agent_flow/doctor.py`（新規）: git/python/node/npm/ripgrep/
  claude CLI/codex CLIの`--version`相当probe、設定済み
  `local_preprocessor.local_llm`/`.remote`の状態
  （`runtime_adapter.py`の`is_available()`を再利用 — PATH確認と
  短いread-only TCP接続確認のみ、実行・送信は一切しない）、
  `commands.test`等の解決可否（コマンド自体は実行しない）、GPU情報
  （`nvidia-smi`があれば参考metadataとして表示するのみ、この値で
  分岐する処理はコード上どこにも存在しない）。
- CLI: `./tools/agent-flow doctor [--json]`。必ずexit 0（診断であって
  ゲートではない）。git・pythonの両方が無い場合のみ末尾に警告。
- selftest 13件追加(`test_doctor.py`): 全ツール欠落時も例外を投げない、
  設定済みlocal_llmコマンドを実行しないことの確認（subprocess.runを
  monkeypatchしAssertionErrorで検知）、壊れた`.agent-flow.json`を
  クラッシュせず報告、CLI経由(`--json`含む)の疎通確認。
- commit: `ca824a9`
- 実機確認: このPC上で実行し、git/python/node/npm/claude/codexは
  正しく検出、ripgrepとGPU(nvidia-smi)は「未検出・unknown」として
  正常に報告されることを確認（このPCにripgrepが入っておらず、
  nvidia-smiも無いため — doctorの動作としては期待通り）。

## checkpoint 5: Fresh Machine Quick Start + sample config（v0.9）

- `docs/AGENT_FLOW_QUICKSTART.md`（新規）: 「最初の30分」用の独立ドキュメント。
  0.最初に実行するコマンド(`doctor`) / A.fresh installation手順 /
  B.sample config配置 / C.Local runtime接続手順(今日は未接続のまま、
  接続する場合の具体手順のみ記載) / D.dogfooding experiment手順(A〜F) /
  E.実験記録項目(measured/estimated区別の表) / 未解決事項。
- `docs/examples/agent-flow.sample.json`（新規）: コピー用の設定例
  （v0.1〜v0.8.5の全セクションを含む）。`config._deep_merge`で
  正しくマージされることを確認済み。
- `docs/AGENT_FLOW.md`: 冒頭にQuick Startへの導線を追加、
  「Environment Doctor（v0.9）」セクションを新設。
- commit: `6e0f5f1`

## 検証（実AI呼び出しゼロ、全てcheckpoint 4/5共通）

- selftest: **378/378 PASS**（前日365 + doctor用13件）
- npm test: 81/81 PASS
- `git diff --check`: clean

## 次（明日以降の判断事項、AGENT_FLOW_QUICKSTART.mdの「未解決事項」と同一）

- Remote execution: 実機を見てから判断
- Local LLMの実runtime選定・接続
- `.agent-flow.json`をリポジトリ共有にするか個人ローカルにするか
- 今回のHEADへのgitタグ付け要否（今回も新規タグは作成していない）
