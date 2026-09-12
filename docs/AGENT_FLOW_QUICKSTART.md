# agent-flow Quick Start（Fresh Machine向け、v0.9）

明日、別ユーザー・別PC環境でagent-flowを実際のゲーム制作へ投入する
ための最短手順です。詳細な設計・全機能の説明は
[docs/AGENT_FLOW.md](AGENT_FLOW.md)を参照してください（本書はその
「最初の30分」だけを切り出したものです）。

**このPCが高性能GPU/大容量RAMを持っていても、agent-flow自体は
それに一切依存しません。** GPUは「あれば速いローカルLLMが使えるかも
しれない参考環境」でしかなく、CPUのみ・GPUなし・Local LLM未設定の
どれでも完全に正常動作します（詳細は
[AGENT_FLOW.md「既知の制限事項」](AGENT_FLOW.md#既知の制限事項release前に把握しておくべきこと)手前の各セクション参照）。

## 0. 最初に実行するコマンド

```bash
./tools/agent-flow doctor
```

read-onlyの環境診断です。**何もインストールせず、OS設定も一切変更
しません。** git/python/node/npm/ripgrep/claude CLI/codex CLIの有無、
設定済みlocal/remote runtimeの状態、`commands.test`等が解決できるか、
GPU情報（参考metadataのみ、判定には使用しない）を一覧表示します。
`--json`でJSON出力も可能です。

不足しているツールがあっても`doctor`自体は必ずexit 0で終わります
（診断であってゲートではありません）。git/pythonが両方見つからない
場合のみ末尾に警告が出ます。

## A. Fresh installation

```bash
# 1. リポジトリを取得済みの前提（このファイルが読めている時点で完了）
cd hex-front

# 2. 環境診断（0番と同じ、必ず最初に）
./tools/agent-flow doctor

# 3. ゲーム本体のテストが独立して通ることを確認（agent-flowより前に）
npm test        # 81/81 PASSが期待値（このリポジトリの既知の状態）

# 4. agent-flow自身のテストを確認
./tools/agent-flow selftest
# または: python3 -m unittest discover -s tools/tests
# 378/378 PASSが期待値（v0.9時点）
```

ここまでで「このPC上でagent-flowが安全に動く土台がある」ことが
確認できます。**実AI呼び出しはまだ一切発生していません**
（selftestは全てmock/fixture/実バイナリ経由）。

## B. sample configの配置（任意）

`.agent-flow.json`を置かなければ、hex-frontに合わせた既定値が
そのまま使われます（プロジェクト名・`npm test`・GAME_RULES.md等）。
何かを上書きしたい場合だけ、サンプルをコピーして必要な行だけ
編集してください。

```bash
cp docs/examples/agent-flow.sample.json .agent-flow.json
# 必要な項目だけ編集する。書かなかったキーは既定値のまま。
```

JSONが壊れている場合、`doctor`および他の全コマンドが
「`.agent-flow.json` の形式が不正です: 〜」と具体的なエラーを表示し、
**既定値へ静かにフォールバックしません**（設定ミスの見逃し防止）。

## C. Local runtime接続手順（Local LLMを使う場合のみ、完全に任意）

**Local LLM/remote workerを設定しなくても、`preprocess-log`は
deterministic-only（決定論的抽出のみ）で完全に動作します。** これが
既定・かつ正式にサポートされた状態です。今日はモデルのdownloadや
runtimeのインストールは行っていません（現時点でこの機能は
「境界のみ実装済み、実runtime未接続」の状態です）。

明日、実際にollama/llama.cpp等のローカルLLMを使いたくなった場合の
手順:

```bash
# 1. まず doctor で現状を確認（設定前は「未設定」と出るのが正常）
./tools/agent-flow doctor

# 2. .agent-flow.json に実行コマンドを設定する
#    (例: ollamaでプロンプトをstdin経由で渡すラッパーコマンドなど。
#     具体的なコマンド文字列は、実際にインストールしたruntimeの
#     `--help` を必ず先に確認してから決めること。存在しないCLI
#     仕様を推測して書かないこと。)
```
```json
{
  "local_preprocessor": {
    "enhancement_chain": ["local_llm"],
    "local_llm": {
      "command": "<実際にインストールしたコマンド、必ず--helpで確認>",
      "hardware": { "kind": "gpu", "vram_gb": "<実測値>", "location": "local", "label": "<任意のメモ>" },
      "timeout_seconds": 60.0,
      "max_output_chars": 100000
    }
  }
}
```
```bash
# 3. 再度 doctor で「configured, available」になったか確認
#    (実行はしない -- PATH解決の確認のみ)
./tools/agent-flow doctor

# 4. 実際に動かして確認したい場合は、既存runに対して直接:
./tools/agent-flow preprocess-log <RUN_ID>
# source が "deterministic+local_llm" になっていれば接続成功。
# "deterministic" のままなら enhancement は使われていない
# （is_available()==False か、command未設定）。
```

`hardware`フィールドは**参考metadataとしてのみ**保存され、
agent-flowの動作を分岐させることはありません（特定GPU名への
依存は一切ない設計 — 詳細はAGENT_FLOW.mdの該当セクション参照）。

Remote worker（LAN上の別マシン）を使うかどうかは、実機を見てから
判断する前提のため、今回は`RemoteRuntimeAdapter`の接続確認
（`host`/`port`を設定した場合の`is_available()`短時間TCP probe）
までしか用意していません。`run()`はwireプロトコル未実装のため、
実際に処理を依頼することはまだできません。

## D. Dogfooding experiment手順

実際のゲーム制作タスクへ投入する前に、以下の順で確認することを
推奨します。各ステップの結果は下記「実験記録項目」に沿って記録して
ください。

1. **Fresh installation**（本書のA節を実施し、結果を記録）
2. **Deterministic-only preprocessing**: Local LLM未設定のまま、
   実際に失敗するテストを1つ意図的に作るか、既存の失敗ログがあれば
   それを使い、`./tools/agent-flow preprocess-log <RUN_ID>`を実行。
   `source: deterministic`であることと、findingsが元のtests.logの
   内容と対応していることを目視確認する。
3. **Optional local LLM preprocessing**（Local LLMを用意した場合のみ）:
   本書C節の手順で接続後、同じログに対して再実行し、
   `source: deterministic+local_llm`になること、`enhancement`
   フィールドに実際の出力が入っていることを確認する。
   接続していない場合はこのステップをスキップしてよい
   （スキップ自体もB/Cどちらの状態で試したかとして記録）。
4. **Real HEX FRONT task**: 実際の小さな作業（バグ修正・小機能追加等）
   を`./tools/agent-flow new` → `plan` → `implement` → `qa` →
   `report`（または`run`で一括）に通す。可能なら`--profile manual`
   から始め、挙動に慣れたら`safe`/`auto`を検討する。
5. **Metrics collection**（下記「実験記録項目」参照）
6. **User feedback**: 使ってみた所感（迷った操作、分かりにくかった
   メッセージ、期待と違った挙動）を`docs/agent_runs/`配下か、
   このQuick Start自体へのメモとして残す。次回以降の改善判断材料
   にする。

## 実験記録項目（measured / estimated を区別すること）

`docs/AGENT_FLOW.md`のContextAccounting/ベンチマーク関連セクションと
同じ原則です。**実測(measured)と推定(estimated)を混ぜて記録しない
こと。** 記録に迷う値は素直に「unknown」と書くこと（推測で埋めない）。

| 項目 | 種別 | 記録例 |
|---|---|---|
| `doctor`の出力全体（実行日時付き） | measured | 環境のスナップショットとして保存 |
| selftest件数・結果 | measured | 例: 378/378 PASS |
| npm test件数・結果 | measured | 例: 81/81 PASS |
| 実行したrun ID・使用executor（claude/codex） | measured | `docs/agent_runs/<run_id>/metadata.json`参照 |
| 実AI呼び出し回数・コスト | measured（`metrics`コマンドの出力をそのまま使う。手計算しない） | `./tools/agent-flow metrics --run <run_id>` |
| `preprocess-log`のfindings数・source | measured | 実行結果をそのまま記録 |
| Local LLMのhardware情報 | measured（実際に確認した値のみ）／unknown（未確認なら） | vram_gb等を推測で埋めない |
| 「体感の速さ・使いやすさ」等の主観 | 明示的に「主観所感」と分類 | measured/estimatedのどちらにも混ぜない |

## 未解決事項（今回スコープ外・明日以降の判断待ち）

- **Remote execution**: 実機を見てから判断する前提のため、今日は
  `RemoteRuntimeAdapter.run()`の実装（wireプロトコル設計含む）を
  行っていません。LAN上の実workerが用意でき次第、改めて設計判断が
  必要です。
- **Local LLMの実モデル**: 今日はダウンロード・インストールを
  行っていません。明日どのruntime（ollama/llama.cpp等）を使うかは
  現地の判断です。
- **`.agent-flow.json`をリポジトリにコミットするかどうか**:
  プロジェクト全体で共有する設定にするか、個人のローカル設定
  （gitignore対象）にするかは、明日の運用方針次第です
  （現状どちらのパターンにも対応できる実装ですが、方針自体は未決定）。
- **stable checkpointへのgitタグ付け**: 今回は既存の運用ルール
  （名前を明示的に指定されない限り新規タグを作成しない）に従い、
  新しいgitタグは作成していません。明日の作業開始点として
  タグ付けするかどうかは判断待ちです（現在のHEADはcheckpoint commit
  として`docs/agent_runs/.overnight_2026-09-12/checkpoint_log.md`に
  記録済み）。
