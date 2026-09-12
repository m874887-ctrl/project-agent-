> agent-flow run: `docs/agent_runs/2026-09-13_070406_突撃兵の行軍射撃命中ボーナスに回帰テストを追加する/`（詳細は同ディレクトリのclaude_qa.mdを参照）

# Claude QA Report

## 対象
- Date: 2026-09-13
- Branch: experiment/managed-escalation-v0.6
- HEAD: b8101f9ae89947dc4a448c2bc7de069528648ff6
- 開始時 git status: `M tests/qa.test.mjs`（他はすべて過去runの未追跡ディレクトリで本タスクと無関係）

## Codex報告確認
- 読んだCodex report: 本タスクに `codex_prompt.md` は存在せず（実行者はCLAUDE単独）。`post_codex.md`（実施内容サマリ）、`claude_plan.md`（実装計画）、`tests.log`（実装直後のnpm test結果）を確認した。
- 今回検証対象とした変更: `tests/qa.test.mjs` への回帰テスト1件の追加（差分 +17行、既存部分の変更なし）。

## 実行したテスト
- npm test（自分で再実行し、tests.log記載の結果と一致することを確認）
- E2E: 対象外（テスト追加のみのタスクのため）
- 手動/ブラウザ確認: 対象外（UI変更なし）
- その他: `dist/engine.mjs` の `shoot()` 内 `acc` 計算式、`dist/data.mjs` の `W.rifle`/`W.smg`/`P.march`/`U.assault` 定数、`Game.add()` のシグネチャ、`dist()` のhex距離計算を直接読み、テストコード内のコメントに書かれた数式（歩兵 acc=.54、突撃兵 acc=.64、rand=0.6での反転）を手計算で再検証した。

## 結果
- 総テスト数: 99
- 成功: 99
- 失敗: 0

## 発見した不具合
なし。

## 修正したファイル
なし（修正不要と判断）。

## 検証の詳細
- 要求どおりの実装か: 満たしている。`tests/qa.test.mjs` に `qa-F` グループとして1件のみ追加されており、既存の33件（`qa-B`〜`qa-Q`系列）の内容・順序はdiff上変更なしと確認した。
- 命中率計算の再検証（`dist/engine.mjs:45` の `acc` 式、`dist/data.mjs` の定数値と突き合わせ）:
  - 歩兵（`rifle` accuracy .76、`d.infantry===true`、`posture='march'`→`P.march.accuracy=-.18`、`assault`条件不成立）: `.76 - 1×.04 - .18 = .54` → `rand()=0.6` で `0.6<.54` は偽 → `lastHit=false`。
  - 突撃兵（`smg` accuracy .72、`d.infantry===true`（`U.assault`も歩兵ベース定義のため）、`posture='march'`→`-.18`、`u.type==='assault'&&posture==='march'`→`+.14`）: `.72 - 1×.04 - .18 + .14 = .64` → `rand()=0.6` で `0.6<.64` は真 → `lastHit=true`。
  - `dist=1`（`g.add('assault',0,0,0)` と `g.add('infantry',1,1,0)` のhex距離）、地形は`arena()`によりplain（`cover=0`）、`moved`は既定`false`、`target.movedUntil`は初期値0で`this.time`超過なし、`sniper`補正も不成立と確認し、テストコメントの前提条件はすべて実コードと一致している。
- `g.act(shooter.id,'fire',target)` の呼び出し経路（`act`→`perform`の`case 'fire'`→`shoot(u,p,'fire')`）を追跡し、`kind='fire'`・`moved=false`でテストの想定どおりに評価されることを確認した。
- `validateShot`が要求する`intel[target.id].level>=2`かつ`current:true`を`intel()`ヘルパーが満たしていること、`pp.fire`初期値6が消費に足りることも確認した。
- 表示と内部判定の一致: 本タスクはUI非関与のロジックテスト追加のみであり、該当なし。
- 既存機能・既存テストの意図: diffは追記のみで、既存33件のtest本文・アサーションは一切変更されていない。既存`qa-F`2件と同一のパターン（`trial(...)`関数＋固定`g.rand`＋`lastHit`の反転確認）を踏襲しており、既存のテスト方針からの逸脱もない。
- `engine.mjs`の命中率計算式・`data.mjs`の数値定義: 一切変更されていないことをdiffで確認済み（`do_not_change`要件を満たす）。
- DESIGN.mdとの整合性: DESIGN.mdは突撃兵の行軍命中ボーナスという個別定数レベルの仕様には言及していないが、矛盾する記述も存在しない。テスト追加はゲームロジックを変更しないため、DESIGN.mdとの不整合は生じない。
- 回帰バグ: なし。npm testを自分で再実行し、tests.log記載（総数99/成功99/失敗0）と一致する結果を得た。

## テストの十分性についての所見
- 要求（境界となる乱数値でlastHitが反転することの確認）は満たされている。追加で必要な補完テストは見当たらない（例えば「combat姿勢の突撃兵にはボーナスが付かないこと」の確認は要求に含まれておらず、スコープ外の追加テストであるため今回は追加しなかった）。

## 仕様確認が必要
なし。今回のタスクはテスト追加のみで、仕様判断を要する論点は見つからなかった。

## 未解決
なし。

## 次回QA推奨
- 特になし。低優先度のテスト整備タスクであり、追加のフォローアップは不要と判断する。
