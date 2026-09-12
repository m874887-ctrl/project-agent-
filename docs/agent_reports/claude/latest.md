> agent-flow run: `docs/agent_runs/2026-09-13_060313_disarmとsnipeコマンドの実行経路に回帰テストを追加する/`（詳細は同ディレクトリのclaude_qa.mdを参照）

# Claude QA Report

## 対象
- Date: 2026-09-13
- Branch: experiment/managed-escalation-v0.6
- HEAD: 41dfa8f7696c1a7291b14e7adf7e55853901e74b
- 開始時 git status: `M tests/qa.test.mjs`（他は`docs/agent_runs/`配下の過去実行分の未追跡ディレクトリのみ。今回の実装対象と無関係）

## Codex報告確認
- 読んだCodex report: 本タスクではCodexは介在していない（`claude_plan.md`推奨executorが`CLAUDE`のため、実装もClaude担当。`docs/agent_reports/codex/latest.md`は前回UIラウンドの報告であり、本タスクとは無関係なので参考程度に確認のみ）。
- 今回検証対象とした変更: `tests/qa.test.mjs`への`qa-N`セクション5件のテスト追加（`post_codex.md`相当として実装レポート`claude_implement_invoke.log`/`post_codex.md`を確認）。

## 実行したテスト
- npm test（`node --test tests/*.test.mjs`）
- E2E: 対象外（テスト追加のみのタスクのため未実施）
- 手動/ブラウザ確認: 対象外（UI変更なし）
- その他: `dist/engine.mjs`の`disarm`/`snipe`ケース、`validateShot`/`shoot`、`data.mjs`のユニット定数（`inf.hp=120`, `men=30`, `sniper`の`hp=24,men=6,weapon:'sniper'`, `W.sniper={range:6,accuracy:.9,damage:32,penetration:0}`）を読み合わせ、テストの前提値（`maxHP`、`pp`初期値6/2/4、乱数消費回数、`radioRestore`計算）が実装と整合するかを手計算で検証。

## 結果
- 総テスト数: 87
- 成功: 87
- 失敗: 0
（既存82件 + 今回追加の`qa-N`5件。`docs/.../tests.log`の実装直後ログと一致）

## 発見した不具合
なし。

## 修正したファイル
なし（コード修正不要と判断）。

## 検証の詳細
- **要求との対応**: `request_normalized.md`が求める5観点（disarm前提条件エラー／disarm成功時の`disarmed`と`pp.fire/at/suppress`ゼロ化／disarm失敗時の状態不変／snipe前提条件エラー／snipe成功時の`equipment='none'`と`radioRestore`設定）を、追加された5テストがそれぞれ過不足なくカバーしている。
- **do_not_changeの遵守**: `git diff`は`tests/qa.test.mjs`への54行追加のみで、`dist/engine.mjs`の`disarm`/`snipe`ケース、および既存テストケース（B〜M）は変更されていないことを確認した。
- **前提条件のトレース**:
  - disarm不成立テストは、敵を配置したまま`hp`を変更しないため`e.hp=120`・`maxHP(e)=120`となり、`enemy.hp<maxHP*.3`（120<36）が偽になり`need()`で例外が出ることを実装コードから確認。意図通り「瀕死条件の不成立」を検証できている。
  - disarm成立系2件は`e.hp = maxHP(e)*0.25 = 30`とし、`intel()`ヘルパーで`level:3, current:true`を付与、`dist(u,e)=1`（隣接）で全条件を満たす。`g.rand=()=>0`/`()=>0.99`で成功・失敗を分岐させ、`pp`初期値`{fire:6,suppress:4,at:2,smoke:1}`との比較も実装のadd()定義と一致。
  - snipe不成立テストは`intel(g,a,e,2)`でレベル2に留め、`case 'snipe'`の`level===3`という厳密一致条件（`>=`ではない）を正しく突く設計になっている。
  - snipe成功テストは`sniper`の射程6・命中率.9に対し`dist=1`で射程内、`g.rand=()=>0`により`shoot()`内の命中判定と`snipe`内の無力化判定（乱数を再度消費）の両方を成功させている。`g.time===0`のため`radioRestore===45`となる点も計算どおり。
- **既存機能への影響**: 追加テストは新規`describe`ブロックなしのフラットな`test()`追加であり、既存の`arena()`/`intel()`ヘルパーの呼び出し方法・返り値を変更していない。既存`qa-L surrender`テスト内で`e.disarmed=true`を直接代入している箇所があるが、これは`disarm`コマンドの実行経路とは独立した状態設定であり、今回のテストと干渉しない。
- **表示と内部判定の一致**: 本タスクはUIを含まないためこの観点は非該当。

## 仕様確認が必要
- なし。本タスクは仕様追加を伴わない回帰テストの追加であり、`DESIGN.md`・既存実装との矛盾も確認されなかった。

## 未解決
- なし（本タスクのスコープ内で未解決の問題は見つからなかった）。

## 次回QA推奨
- 本タスクとは別件だが、`docs/agent_reports/codex/latest.md`に記載のある衛生兵`emergency`フラグの仕様確認（前回QAから持ち越し）は引き続き人間/ChatGPTの判断待ちであり、今回のQAでも対応・調査していない。
