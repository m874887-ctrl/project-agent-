> agent-flow run: `docs/agent_runs/2026-09-13_040025_待ち伏せと移動プレビューの乖離を検証する回帰テストを追加/`（詳細は同ディレクトリのclaude_qa.mdを参照）

# Claude QA Report

## 対象
- Date: 2026-09-13
- Branch: experiment/managed-escalation-v0.6
- HEAD: 1f32030d7297602fde4044a3906259ec854929b8
- 開始時 git status:
```
 M tests/qa.test.mjs
?? docs/agent_runs/.current_run
?? docs/agent_runs/2026-09-13_032628_.../
?? docs/agent_runs/2026-09-13_035918_.../
?? docs/agent_runs/2026-09-13_035945_.../
?? docs/agent_runs/2026-09-13_040025_待ち伏せと移動プレビューの乖離を検証する回帰テストを追加/
```
（`tests/qa.test.mjs`以外はすべて`docs/agent_runs`配下の過去ラウンドの記録・メタデータで、今回のコード変更対象ではない）

## Codex報告確認
- 読んだCodex report: `docs/agent_reports/codex/latest.md`（2026-09-11のUI実装ラウンド報告。今回のタスクでは更新されていない＝今回はCodex実装ラウンドではなくCLAUDE単独実装）。
- 今回検証対象とした変更: `request_normalized.md` / `claude_plan.md` / `post_codex.md`（実行者CLAUDE）に基づき、`tests/qa.test.mjs`へ追加された回帰テスト1件
  （`qa-M move preview shows full arrival while an ambush reaction actually halts the unit mid-route`）。

## 実行したテスト
- `npm test`（独立に再実行し、実装直後の`tests.log`と同じ結果になることを確認）
- コードリーディングによる数値の裏取り：`dist/engine.mjs`の`move`/`movefire`ケース内の待ち伏せ判定ループ（`watcher.ambushUntil>this.time && arc(...)<=1 && ... && dist(...)<=range && watcher.pp.fire>0`）、`shoot()`/`validateShot()`のヒット率・ダメージ式、`dist/preview.mjs`の`projectMove()`（待ち伏せ・地雷・衝突を一切シミュレートせず経路全体をそのまま`Object.assign`するのみ）を実際に読み、テスト中の座標・HP・射程・ダメージの数値がすべて実装と整合することを手計算で確認した。
  - 待ち伏せ側`a`（infantry, facing 0）と移動側`m`（sniper, (5,0)→(2,0)）で、`(3,0)`地点（dist=3=rifle射程、arc=0）でのみ待ち伏せ条件が満たされ、`(4,0)`（dist=4、射程外）では発火しないことを確認。
  - `rifle.damage=24`、`sniper.hp=24`、装甲なし（factor=1）、`men/30=1`より命中時ダメージ=24でちょうどHP0＝戦闘不能になることを確認。
  - `pp.fire`初期値6→射撃1回で5、`ambushUntil`は発射直後に0クリアされることを確認。
- E2E/ブラウザ確認: 未実施。今回の変更はテストファイルのみの追加でUI・エンジンの挙動変更を伴わないため不要と判断。

## 結果
- 総テスト数: 82
- 成功: 82
- 失敗: 0

## 発見した不具合
なし。

- `git diff`は`tests/qa.test.mjs`への30行追加のみで、`dist/engine.mjs`・`dist/preview.mjs`・`dist/ui.mjs`は`do_not_change`どおり無変更であることを確認した。
- 追加テストの意図（要求の3項目：①待ち伏せ射程内を通過する移動の計画、②プレビューが経路全体の到達を示すこと、③固定乱数で実行すると経路上で待ち伏せ射撃を受けプレビューと状態が食い違うこと）はすべてテスト内のアサーションでカバーされている。
- `DESIGN.md`の「反応遅延｜待ち伏せトリガーと反応射撃」「射撃体勢と待ち伏せ｜...60TUの予約式待ち伏せ」の記述、および`docs/agent_reports/codex/latest.md`「仕様と異なる暫定実装」節（プレビューは到達を仮定し、実行時の妨害を予測しない旨を既知の仕様として明記）と矛盾しない。
- 既存テスト（`tests/core.test.mjs`の待ち伏せテスト、`tests/preview.test.mjs`、`tests/qa.test.mjs`の既存A〜Lテスト）は変更されておらず、新規テストは末尾に追記されているのみで既存アサーションの意図は変わっていない。
- 表示（プレビュー）と内部判定（実行結果）の不一致は、まさに本テストが固定化しようとしている既知仕様であり、バグではない。

## 修正したファイル
なし（明白なバグが見つからなかったため、追加の修正は行っていない）。

## 仕様確認が必要
なし。本タスクは`design_status: confirmed`の既知仕様（プレビューが待ち伏せ反応射撃を予測しない）を固定する回帰テストの追加のみであり、今回のQAで新たな仕様判断を要する論点は見つからなかった。

参考（本タスクとは無関係の既存の申し送り事項。今回は調査・修正していない）:
- `docs/agent_reports/codex/latest.md`「既知の問題」に記載の衛生兵`emergency`フラグの永久ロック疑義は、前回QAから仕様確認待ちのまま継続している別件であり、今回のスコープ外。

## 未解決
なし（本タスクの範囲内では）。

## 次回QA推奨
- 衛生兵`emergency`フラグの仕様確認（別件、継続の申し送り事項）。
- 今回追加した`qa-M`テストが依拠する数値（`W.rifle.range/damage`、`U.sniper.hp`など）は`dist/data.mjs`のバランス調整時に変更され得るため、将来そのファイルを変更する際はこのテストの座標・期待値も合わせて見直すこと。
