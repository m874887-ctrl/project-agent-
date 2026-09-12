> agent-flow run: `docs/agent_runs/2026-09-13_065759_移動直後の対象は命中しにくくなる仕様に回帰テストを追加する/`（詳細は同ディレクトリのclaude_qa.mdを参照）

# Claude QA Report

## 対象
- Date: 2026-09-13
- Branch: experiment/managed-escalation-v0.6
- HEAD: d71c13425a4e7f4580fde361ced590ed48a7a296
- 開始時 git status: `M tests/qa.test.mjs`（今回の実装差分のみ。他は`docs/agent_runs/**`配下の未追跡run記録で、本タスクとは無関係）

## Codex報告確認
- 読んだCodex report: `docs/agent_reports/codex/latest.md`
- 今回検証対象とした変更: 上記latest.mdは2026-09-11のUI実装ラウンドの報告であり、今回のテスト追加（2026-09-13）は含まれていない（今回はCODEX不使用、CLAUDE単独実行）。今回の変更内容は`claude_plan.md`・`post_codex.md`に記録された内容のみを検証対象とした。

## 実行したテスト
- npm test（`node --test tests/*.test.mjs`）
- E2E: 対象外（テストコード追加のみでUI/挙動変更なし）
- 手動/ブラウザ確認: 対象外（ゲームロジック・UIの変更なし）
- その他: `git diff`によるコード差分の目視確認、`dist/engine.mjs`のshoot()実装と計算式の手計算検証

## 結果
- 総テスト数: 98
- 成功: 98
- 失敗: 0

## 発見した不具合
なし。

## 検証内容の詳細
1. **要求との一致**: `tests/qa.test.mjs`に`qa-F a target that just moved is harder to hit`が1件追加されているのみで、既存33件（qa-F含む）は変更なし。`git diff`は`tests/qa.test.mjs`の14行追加のみで、`dist/engine.mjs`・`dist/data.mjs`など他ファイルへの変更は皆無（`do_not_change`要件を満たす）。
2. **命中率計算式との整合**: `dist/engine.mjs`のshoot()内、acc計算式は
   `w.accuracy - dist*.04 + (歩兵ならP[posture].accuracy) + (assault+march補正) - (moved引数補正) - cover - (target.movedUntil>this.time?.1:0) + (sniper+制圧中target?.2)`。
   追加テストの条件（sniper狙撃兵=infantry扱い、posture既定'combat'→補正0、距離3、地形plain→cover0、`act('fire',...)`経由でmoved引数はfalse既定、suppressedUntil未設定）で手計算すると、
   `movedUntil`なし: acc = .9 - .12 = .78、`movedUntil`あり: acc = .78 - .1 = .68。
   固定乱数`g.rand=()=>0.7`により `0.7<0.78`(true=命中) と `0.7<0.68`(false=外れ) に反転し、テストのassertと完全に一致。実装レポート記載の数値・テストコードとも合致することを確認した。
3. **既存テストへの影響**: 追加テストはqa-Fセクション内で独立した`arena()`インスタンスを生成しており、既存の`qa-F sniper fire is more likely to hit a suppressed target`や後続の`qa-F suppression can target hexes...`と状態を共有しない。既存テストの意図・並び・アサーションに変更なし。
4. **表示と内部判定の一致**: 本タスクはテストのみの追加でUI表示に関わる変更を含まないため、表示・内部判定間の不一致は生じ得ない。
5. **回帰確認**: `npm test`を再実行し、98/98成功（実装直後のtests.logと同じ結果）を確認済み。

## 修正したファイル
なし（QA側での修正は不要と判断）。

## 仕様確認が必要
なし。今回のタスクは既存仕様（`dist/engine.mjs`実装済みの`movedUntil`命中率補正）に対する回帰テスト追加のみであり、DESIGN.mdとの矛盾や仕様上の曖昧点は見当たらない。

## 未解決
- `docs/agent_reports/codex/latest.md`は2026-09-11のUI実装ラウンドの内容のままで、本タスク（2026-09-13のテスト追加）を反映していない。ただし本タスクはCLAUDE単独実行でCodexを使用しておらず、`claude_plan.md`が推奨executorをCLAUDEのみと明示しているため、latest.mdの更新漏れではなく想定どおりの運用と判断する。

## 次回QA推奨
- 特になし。次にengine.mjsの命中率計算式へ変更が入る際は、本テストが境界値のまま追従できるか（acc値のズレでフレークにならないか）を合わせて確認する。
