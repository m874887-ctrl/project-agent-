# Claude QA Report

## 対象
- Date: 2026-09-11
- Branch: main
- HEAD: `9893050d0ce88a4678b650fef802ac1e0acb39ba`（未コミット差分あり。initial commitのまま）
- 開始時 git status:
  ```
   M DESIGN.md
   M README.md
   M dist/engine.mjs
   M dist/index.html
   M dist/style.css
   M dist/ui.mjs
  ?? .gitignore
  ?? dist/preview.mjs
  ?? dist/scenario.mjs
  ?? docs/
  ?? tests/preview.test.mjs
  ?? tests/qa.test.mjs
  ?? tests/scenario.test.mjs
  ?? tools/
  ```

## Codex報告確認
- **`docs/agent_reports/codex/latest.md`は本ラウンドの報告ではない**（重要・プロセス上の指摘、詳細は後述「仕様確認が必要」参照）。同ファイルはmtimeベースで2026-09-10 18:53頃に書かれた内容で、プレビュー機能の初期実装＋マップ拡張（26×9化）を扱ったもの。今回ユーザーから指示された「移動・攻撃プレビューUIの実装」の実体は `docs/UI_PREVIEW_QA.md`（確認日：2026-09-11、Codex作成）に書かれていた。
- 実際に今回のQA対象として読んだCodex側の記録: `docs/UI_PREVIEW_QA.md`
- 今回検証対象とした変更: `dist/preview.mjs`（新規）、`dist/engine.mjs`（validateMove/path・validateShotを実行と共用の読み取り専用メソッドへ整理）、`dist/ui.mjs`（自動ハイライト・経路・ゴースト・Facing・確認パネル・移動＋射撃UIへ全面更新）、`dist/index.html`・`dist/style.css`（確認パネル・凡例・オーバーレイ表示）、`tests/preview.test.mjs`（11件）。`dist/data.mjs`・`dist/scenario.mjs`は今回未変更（バイト一致を確認）。

## 実行したテスト
- `npm test`（`node --test tests/*.test.mjs`）: 81件実行
- E2E: 実施（claude-in-chromeでの実ブラウザ操作。詳細は下記）
- 手動/ブラウザ確認: `http://localhost:4173/`（既存のCodexサーバー、PID 58843、dist/ui.mjsとmd5一致を確認してから使用）で以下を実操作
  - 移動可能範囲・攻撃可能範囲の自動ハイライト表示
  - 移動先クリック→経路線・ゴースト・「現在」「予定」ラベル表示
  - 予定Facing変更→ゴースト矢印の回転（DOM上で`rotate(180,...)`等のtransform値を直接検証し、実部隊のFacingは変化しないことも確認）
  - キャンセル→HP/PP/次回行動/Facing/ステルス等が全て元の値に復元されることを確認
  - 移動予定先の変更（再クリックでの上書き）→古い予定の残留なしを確認
  - 移動確定→戦闘記録ログに`[0 TU] u1 move / 次回 11 TU`が記録され、パネル・roster双方の次回行動TUと一致
  - 制圧射撃モードへの切替→移動後攻撃範囲（紫点線）の表示→「移動後の射撃対象を指定」→対象hexクリック→「移動＋射撃を実行」→戦闘記録に`[0 TU] u2 movefire / 次回 64 TU`が記録され、事前パネル表示（64TU・弾薬2回分）と一致
  - 対戦車射撃モードへの切替→斥候（装備が`small`でlightATを持たない）で0hexと表示され、`validateShot`のAT装備チェックと整合することを確認
- その他: `dist/engine.mjs`・`dist/preview.mjs`・`dist/ui.mjs`・`dist/data.mjs`・`dist/index.html`の全文を読み、`validateMove`/`path`/`validateShot`/`shoot`/`perform`のコスト計算式と`preview.mjs`側の再計算式を突き合わせ（下記の通り数式レベルで一致を確認）

## 結果
- 総テスト数: 81
- 成功: 81
- 失敗: 0
- ブラウザE2E: 上記の主要フロー（経路・ゴースト・Facing・確定・キャンセル・移動＋射撃）すべて想定どおり動作。コンソールエラーなし。

## 発見した不具合
明白な実装バグは発見されなかった。

コード精査で以下の点を重点的に検証し、いずれも整合していることを確認した:
- `moveOptions`/`attackOptions`は`game.validateMove`/`game.validateShot`をそのまま呼び出しており、実行系（`perform`内の`move`/`fire`/`suppress`/`at`ケース）と完全に同一の判定関数を共用している（`dist/preview.mjs:7-23`、`dist/engine.mjs:8-13,43`）。
- `projectMove`のコスト計算（`actionDelay(moveCost(route))`、movefire時は`actionDelay(moveCost+shotCost+penalty)`）は、`perform`の`move`/`movefire`ケースが返す`cost`と`act()`側の`actionDelay`適用回数（1回）が数式レベルで一致する。
- `cloneGame`は`structuredClone`ベースで、プレビュー計算はすべて複製ゲーム上で行われ、実`Game`インスタンスを一切変更しない（`dist/preview.mjs:4-6,24-44`）。ブラウザ実操作でもキャンセル後にHP/PP/Facing/次回行動が完全に元へ戻ることを確認済み。
- `mapmode`（クリック用途）セレクトは`plan.destination`がある間`disabled`になる（`dist/ui.mjs:34`）ため、「対象指定モードなのに移動予約と衝突する」経路はUI操作からは到達できない。

一時的に「クリック直後に画面が無応答になる」事象を観測したが、再現手順を変えて2回追試した結果、同一操作・同一座標でも別タブでは発生せず、該当タブを閉じて作り直すと消えた。claude-in-chrome拡張とそのタブの接続不良と判断し、アプリ側のバグとしては扱っていない（ページの再読み込み自体は正常に成功しており、JS側の無限ループ等の証跡はなし）。

## 修正したファイル
なし（明白な実装バグが見つからなかったため、コード変更は行っていません）。

## 仕様確認が必要

### 1. 移動予定のUI表現とFog of Warの整合性（ユーザーから名指しで確認を依頼された項目）
- 確認結果: **矛盾なし、対応済み**と判断。`dist/ui.mjs`の確認パネルには常に「地雷・未発見敵・待ち伏せで移動や射撃が中断する可能性があります。」という注記が表示されており（`renderPanel`内、`plan.destination`がある間は常時表示）、「予定位置は到達保証ではない」という既存仕様とUI表現の間に矛盾は見当たらなかった。`path()`が接触未満（intel level<2）の敵を占有チェックから除外し、実行時の`perform`内で初めて衝突・地雷・待ち伏せが判定される、という仕様どおりの挙動もブラウザ上のロジックと一致している。
- 改善提案（HUMAN_REQUIRED不要、UX上の任意改善）: 注記が確認パネル最下部に小さいテキストで1行のみのため、初見のプレイヤーが見落とす可能性がある。警告色・アイコン化や、ゴースト表示自体に「予定」であることを示す視覚的強調（破線は既にあるが、例えば「?」マーク等）を追加すると、より確実に伝わる。ただしゲーム仕様自体の変更ではないため独断で実装せず提案に留める。

### 2. `docs/agent_reports/codex/latest.md`が更新されていない（プロセス上の問題、HUMAN_REQUIRED）
- `docs/agent_reports/STATUS.md`は「Codexは作業終了時に必ず`docs/agent_reports/codex/latest.md`を更新する」運用を定めているが、今回のプレビューUI実装ラウンドではこのファイルが更新されず、代わりに`docs/UI_PREVIEW_QA.md`という別ファイルにCodex自身の完了報告が書かれていた。`docs/agent_reports/codex/latest.md`は前回ラウンド（マップ拡張＋プレビュー初期実装）の内容のまま残っており、次にこのリポジトリを引き継ぐエージェントが`STATUS.md`の指示どおり`docs/agent_reports/codex/latest.md`だけを読むと、今回のUI変更（移動確認パネル・移動＋射撃フロー等）を見落とす。
- 対応: Claude Codeの権限では他エージェントの報告運用を代わりに修正しない（`docs/agent_reports/codex/`はCodex側の運用ファイルのため）。ユーザー側からCodexへ、次回作業終了時は`docs/agent_reports/codex/latest.md`を`docs/UI_PREVIEW_QA.md`の内容で上書き（または統合）するよう伝えることを推奨する。

### 3. 衛生兵`emergency`フラグ問題（前回QAからの継続、今回差分とは無関係）
- 前回報告済みの`dist/engine.mjs`の`damage()`内`emergency`フラグ永久ロック疑義は、今回の差分では触れられておらず未解決のまま。再掲のみで、今回改めて調査はしていない。詳細は前回相当の記録（本ファイルの直前版、もしくは`docs/agent_reports/codex/latest.md`の既知の問題欄）を参照。

## 未解決
- `docs/UI_PREVIEW_QA.md`に記載の「300ケース比較で結果・状態一致」は、比較用スクリプトや差分ログが成果物として残っていないため、今回のQAでは独立に再現・検証できていない。`tests/preview.test.mjs`の11件（境界値・複数兵種・全hex走査を含む）が自動テストとして再現可能な担保になっている。
- ブラウザでの操作は約1100×900のビューポートのみで確認。README/UI_PREVIEW_QA.mdが既に指摘している「あらゆるウィンドウ幅・タッチ端末での視覚検証は未実施」は今回も未解消。

## 次回QA推奨
- `docs/agent_reports/codex/latest.md`が`docs/UI_PREVIEW_QA.md`の内容で更新された後、両ファイルの整合を再確認する。
- 衛生兵`emergency`フラグの仕様確認結果が得られ次第、対応するテスト（`qa-K [needs spec review]`）を正式仕様に合わせて更新する。
- 実際に敵と接触した状態（識別済みintel level 3等）での通常射撃プレビュー、待ち伏せ発動時のプレビューとの乖離（ゴースト位置に到達したがambushで損害を受けるケース）を、シード固定のシナリオで手動確認する。
