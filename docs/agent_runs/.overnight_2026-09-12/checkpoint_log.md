# Overnight autonomous session — 2026-09-12開始

ユーザーは約8時間離席。v0.8チェックポイント後、v0.8.5 Optional Local
Preprocessorの設計・安全実装へ進む。実AI追加呼び出しは行わない
（agent-flowのテストはmock/fixture/stubのみ）。

## checkpoint 0 (開始時点)
- HEAD: 33fc1c2 (tag: agent-flow-v0.8-context-reducer-baseline)
- git status: clean
- selftest: 292/292 PASS
- npm test: 81/81 PASS
- 次: v0.8.5設計開始

## checkpoint 1: v0.8.5 Optional Local Preprocessor 実装完了

### 実装内容
- `tools/agent_flow/runtime_adapter.py`（新規）: `RuntimeAdapter` Protocol
  （`tools/agents/base.py`のAgentAdapter Protocolと同じ「documentation-as-code」
  方式）。`HardwareProfile`（kind/vram_gb/location/label、完全にgeneric）、
  `LocalLlmRuntimeAdapter`（ユーザー設定シェルコマンド経由、未設定/PATH上に
  無ければis_available()=False）、`RemoteRuntimeAdapter`（host:port境界のみ、
  is_available()は短いread-only TCP probe、run()は正直に未実装）。
  **特定GPU（RTX3070等）は既定configにもロジックにも一切ハードコードしていない**
  （テストで確認済み: `test_default_config_never_hardcodes_a_specific_gpu_model`）。
- `tools/agent_flow/local_preprocessor.py`（新規）: 決定論的ログ前処理
  （FAILURE_MARKERS regex、Evidence付き、v0.8のEvidence形式を再利用）。
  optionalな拡張段（local_llm/remote）は`enhancement_chain`の中で最初に
  利用可能なものを1つだけ試し、無ければ/失敗すればdeterministic-onlyへ
  フォールバック（劣化ではなく正常状態として扱う）。
- CLI: `agent-flow preprocess-log <RUN_ID> [--file tests.log]`（read-only、
  実AI呼び出しなし）
- `.agent-flow.json`に`local_preprocessor`セクション追加（既定: 全てgeneric/未設定）
- `docs/AGENT_FLOW.md`にv0.8（Context Reducer、今まで未記載だった分）と
  v0.8.5の両方のドキュメントを追記

### 検証（実AI呼び出しゼロ）
- selftest: **335/335 PASS**（292 pre-existing + 43新規:
  test_runtime_adapter.py 21件、test_local_preprocessor.py 22件）
- npm test: 81/81 PASS
- git diff --check: clean
- 実CLIでの動作確認: `/tmp/agent-flow-e2e-v06`の実runに対し
  `preprocess-log`を実行し、実際の`tests.log`（2026-09-12の実Opus E2Eで
  生成したもの）から27件のfindingsを正しく抽出できることを確認
  （enhancement_tier_used=null、deterministic-onlyの正常動作）

### 暫定判断（重要でない細部、ログとして記録）
- `LocalLlmRuntimeAdapter`のテストでは`cat`/`false`/`sleep`という無害な
  既存バイナリを「偽のlocal LLMコマンド」として使い、subprocess経路のみを
  検証（実モデルは一切呼んでいない）
- Pythonトレースバックの`File "path", line N`形式を拾うため、FAILマーカー
  行の前後4行程度をウィンドウ検索する実装にした（トレースバックは複数行に
  またがるため、マーカー行単体の正規表現一致では拾えなかった）
- `docs/agent_runs/`（agent-flow自身のbookkeeping）を候補・content探索
  から除外する処理をv0.8側にも追加（`git add -A`で誤って巻き込まれる
  実例をテスト中に発見したため、実バグ修正として対応済み）

### 次
- v0.8.5はここでcheckpoint commit予定（新規tagは作成しない、名前指定が
  無いため）
- 以降は優先順位（correctness > recoverability > test coverage > useful
  progress > feature count）に従い、機能追加よりedge case/docs/技術的
  負債の確認を優先する方針

## checkpoint 2: v0.8.5タグ作成 + 当日タスク（実運用接続を最優先）

- HEAD (この日の開始時点): `66331a9` に
  `agent-flow-v0.8.5-local-preprocessor-boundary`タグを作成済み
  （selftest 336/336, npm 81/81, 追加AI呼び出し0, ローカルLLM実行なし,
  ハードウェア分岐なしを確認済み。push禁止のため未push）
- 優先順位: 1.実運用への接続 > 2.correctness > 3.safety > 4.dogfooding
  準備 > 5.installability/docs > 6.feature count

### Task C: `LocalLlmRuntimeAdapter`のrelease hardening — 完了（コミット済み）
- commit `9944427`。shell injection対策（`shlex.split`+argv実行、
  `shell=True`不使用）、`max_output_chars`による出力上限、
  `timeout_seconds`、`errors="replace"`によるmalformed output耐性、
  stderr抜粋の300文字キャップ。selftestに反映済み。

### Task D: `RemoteRuntimeAdapter`インターフェース確認 — 完了（コミット済み）
- commit `f266ad2`。wire protocolは未実装のまま
  （`ERROR_KIND_NOT_IMPLEMENTED`を正直に返す）。`RuntimeResult`へ
  `error_kind`/`evidence`を後方互換の形で追加、`RuntimeAdapter.capabilities()`
  を新設。独自cluster/job queueは作らず、既存の最小拡張のみ。

### Task A: `preprocess-log`を実QAフローへ安全に接続 — 完了（このチェックポイントでコミット）
- `cli._maybe_preprocess_failed_test_log`を追加し、
  `_record_test_attempt`の直後（`cmd_implement`/`cmd_qa`/
  `_execute_escalation`/`cmd_reconcile`の4箇所）から呼び出す。
- 既定`local_preprocessor.auto_run_on_qa_failure=false`でオフ、
  opt-inでのみ動作。例外は`try/except Exception`で握りつぶし
  `preprocess_log_auto_run_error`としてmetadataに記録するのみで、
  呼び出し元の成否には一切影響しない。
- 新規selftest 8件（`LocalPreprocessorQaIntegrationTests`）:
  既定オフでの完全no-op、成功時no-op、失敗時のみ成果物生成、
  counts無しでのno-op、内部例外の握りつぶし確認、ログ欠落時の
  no-op、実`cmd_reconcile`呼び出し口を通したE2E確認
  （`ReconcileTests._stuck_repo()`を再利用し、テスト失敗を作り出して
  `preprocessed_log.json`が実際に生成されることを確認）。
- 実装時に`replace_all`の部分文字列衝突で2箇所が二重挿入される
  バグを自己検出（grepで発見）、手動修正して`grep`+`py_compile`で
  再確認済み。
- selftest: **364/364 PASS**、npm test: 81/81 PASS、
  `git diff --check`: clean。
- 見送った範囲（意図的、大規模化回避）: 生成した
  `preprocessed_log.json`を既存のAIプロンプトへ自動注入することは
  していない（成果物生成までで止める、というユーザー指示に明示的に
  従った）。

### 次
- Task B（dogfooding検証）へ進む

## checkpoint 3: Task B dogfooding検証 — 完了、実バグ1件発見・修正済み

実AI呼び出しなし。`tools/agent_flow/local_preprocessor.preprocess_log`を
下記ケースへ直接適用して検証（一部は実際に`node --test`を空のscratch
テストファイルで走らせて得た**本物の**失敗ログを使用、他は決定論的
抽出器の境界を狙った合成ログ）。

### 検証したケースと結果
| ケース | 結果 |
|---|---|
| 空ログ | findings=0、`source="deterministic"`。例外なし |
| warnings-onlyログ（WARNING/warn/[WARN]、"0 failed"等の要約行含む） | findings=0（誤検知なし。FAILURE_MARKERSが大文字小文字/単語境界を区別する設計により、"errors found"等の地の文には反応しない） |
| 同一エラー×200行 | findings=50でcap、`findings_truncated=True`（設定上限通り） |
| 実`node --test`失敗ログ（本物、assert失敗+throw Error 2件） | findings=2（assertion_error, error_marker）を正しく検出 |
| 複数種の失敗混在ログ（FAIL/Traceback/Exception/ERRORを1ログに混在） | findings=5、種別ごとに正しく分離 |
| 存在しないファイルを指すTraceback | file:line evidenceは**生成されない**（fabricationなしを確認） |
| 巨大ログ（約5.1MB、上限5MB超）、失敗が末尾 | truncated=True、末尾側が保持されるため検出成功 |
| 巨大ログ、失敗が先頭 | truncated=True、**検出されず**（想定通りの既知のfalse negative。tail-preserving truncationの仕様上の trade-off として記録） |

### 発見した実バグ（このチェックポイントで修正・コミット済み: `dc2e47c`）
複数の異なる失敗が近接している実ログ（例: 無関係な`FAIL`行のすぐ後に
別のtracebackが続く）で、file:line evidence解決の窓（当時: 該当行の
前後数行）が**無関係な行のtraceback参照を誤って引き継いでしまう**
misattributionを発見。「evidenceは常に検証可能・決して捏造しない」
という本モジュールの設計原則に反するため、機能追加ではなく
correctness fixとして即修正。窓の起点を「該当findingの行番号」から
「実際に検出したtracebackヘッダーの行番号」へ変更し、無関係な
flatマーカーは自分の行しか見ないよう修正。回帰テスト1件追加
（`test_an_unrelated_flat_marker_never_inherits_a_nearby_tracebacks_file_reference`）。
selftest 365/365、npm 81/81、`git diff --check` clean。

### サイズ計測（実測、measured）
| ログ種別 | raw bytes | structured JSON bytes | 比率 |
|---|---|---|---|
| 実node失敗ログ | 1,929 | 1,084 | 0.56x（圧縮） |
| 同一エラー×200（50件でcap） | 7,892 | 12,312 | **1.56x（膨張）** |
| 巨大ログ（5.1MB、1件のみヒット） | 5,130,034 | 843 | 0.00016x（大幅圧縮） |

**記録しておくべき非自明な結果**: findings数が多い/各findingのevidence
情報量が元の1行より大きい場合、構造化出力は生ログより**大きくなる**
（上表の「同一エラー×200」ケース）。「preprocessingは常にサイズを
削減する」という前提は誤りであり、商品化時の説明でこれを圧縮率として
一律に謳ってはならない（v0.8のContextAccounting修正時と同じ「過大表示
しない」原則をここでも維持）。一方で「大半のログ行がノイズで実際の
失敗が少数」という典型的なテスト失敗ログの形では大幅な削減が実測できた。

### 次
- Task E（release-readiness、余力があれば）へ進む。安全に進められる
  作業が尽きた場合はここで停止し最終報告を作成する。
