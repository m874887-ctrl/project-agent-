> agent-flow run: `docs/agent_runs/2026-09-13_071055_陣地上の対象への遮蔽ボーナスに回帰テストを追加する/`（詳細は同ディレクトリのclaude_qa.mdを参照）

# Claude QA Report

## 対象
- Date: 2026-09-13
- Branch: experiment/managed-escalation-v0.6
- HEAD: b1a01c6d8cad4693497a66796c573cafe6af8b3a
- 開始時 git status: `M tests/qa.test.mjs`（新規テスト1件の追加のみ。ほか `docs/agent_runs/` 配下に本タスクを含む多数のrunディレクトリが未追跡だが、いずれも過去の実行記録であり本レビュー対象の変更ではない）

## Codex報告確認
- 読んだ報告: `docs/agent_runs/.../claude_plan.md`、`post_codex.md`（本タスクの実装者はCLAUDEであり、Codexの実装報告は存在しない。オーケストレーターが自動収集した `git diff`/`git status` を `post_codex.md` に記録している）
- 今回検証対象とした変更: `tests/qa.test.mjs` への新規test 1件（`qa-F a target on a full-strength friendly base is harder to hit than the same target off-base`）

## 実行したテスト
- `npm test`（全件）
- `dist/engine.mjs` の `shoot()` 命中率計算式を読み、テストのコメントにある机上計算（`acc=.78`→`.58`、`rand=0.7`で反転）を独立に再計算して検証
- `arc(target, shooter)` が実際に前面判定（`<=1`）になることを `dist/data.mjs` の `direction()`/`adjacent()`/`DIR` 定義から手計算で検証（座標(3,0)・facing=3・shooter(0,0)で `direction=3`, `arc=0`）
- `DESIGN.md` の該当行（陣地防御＝「耐久比の遮蔽命中補正」）との整合性確認
- `dist/scenario.mjs` の `createBases()` と比較し、テスト内で組み立てた陣地オブジェクトの形（`q,r,side,hp,maxHp`）が本番のものと矛盾しないか確認

## 結果
- 総テスト数: 100
- 成功: 100
- 失敗: 0
（`tests.log`記載の実装直後の結果と一致。QA時点で再実行しても同一）

## 発見した不具合
なし。

## 修正したファイル
なし（修正不要と判断）。

## 検証詳細（判断根拠）
- 追加テストは既存の `qa-F a target that just moved is harder to hit` と全く同じ shooter/target 座標・side・`rand()=0.7` 固定を使っており、陣地なし条件（`hasBase=false`）の期待値 `lastHit=true` は既存テストの「moved=false」ケースと同一の命中率計算経路を通るため、既存の合格実績と整合している。
- `dist/engine.mjs:45` の該当式 `cover=(T[...].cover+(fort?.hp||0)/150*.2)*(arc(target,u)<=1?1:.35)` をテストのコメント通りに手計算すると、陣地なし: `acc=.9-3*.04=.78`、満耐久陣地あり: `acc=.78-.2=.58` となり、`rand()=0.7` を境に `lastHit` が `true→false` に反転することを確認した。実装コード自体は本タスクで変更されていない。
- `DESIGN.md:33`「陣地防御｜HPとは別の防御係数未指定｜耐久比の遮蔽命中補正」と実装が一致しており、仕様との矛盾はない。
- 既存テストケースは1件も変更されておらず（diffは追加16行のみ）、既存機能への影響はない。
- 表示（UI）側はこの変更に含まれない（テスト追加のみ）ため、表示と内部判定の不一致は生じない。
- テストの十分性: 要求は「1件のテストを追加し、境界乱数値でlastHitの反転を確認する」という限定スコープであり、追加されたテストはそれを過不足なく満たしている。陣地HPが部分的な場合や、陣地が側面/背面（`arc>1`、`*0.35`倍率）にある場合の追加テストはスコープ外だが、あれば将来的な回帰カバレッジとしては有用（下記「次回QA推奨」参照）。

## 仕様確認が必要
なし。今回の変更はテスト追加のみで、実装・仕様ともに既存のDESIGN.md記載と一致しており、判断が必要な曖昧点は見つからなかった。

## 未解決
なし。

## 次回QA推奨
- 今回はスコープ通り「満耐久・前面」の1パターンのみ検証した。余力があれば、陣地HPが部分的な場合（例: hp=75で`cover`が半減すること）や、陣地上の対象が側面/背面（`arc>1`で係数`*0.35`）になるケースの回帰テストを別タスクとして追加すると、`shoot()`のcover計算式の分岐をより広くカバーできる。
