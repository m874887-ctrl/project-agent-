# Codex Implementation Report

## 対象
- Date: 2026-09-16
- Branch: experiment/managed-escalation-v0.6
- Start HEAD / End HEAD: 3b83e104fcff2522c4a3b39f9b559857833c2aef
- Commit: なし。pushなし。
- Start git status: 前回Medium配置・テスト・報告・STATUS、`.claude/launch.json`の変更、および既存の未追跡agent-flow/run記録あり。いずれも保持。
- End git status: 上記にengine変更・新規ammoテスト・前回報告アーカイブを追加。報告とSTATUSを今回ラウンドへ更新。実測全文は末尾。

## 今回の依頼
Ammo Recovery AI v0.1。完全弾切れ部隊が既存補給源へ戻り、補給後に通常AIへ復帰する最小経路。補給システムや移動ルールの新設はしない。

## 実装内容
### Existing Supply Rules（実コード確認）
- 自軍baseと距離<=1（同一hexを含む）、または生存する自軍のtypeがtruckで始まる部隊と距離<=1で補給可能。baseはHP>0が必要。隣接する自軍baseが優先され、停止基地の隣にtruckがいても基地の停止判定が優先される既存仕様を維持。
- 補給は`resupply`行動時。隣接した瞬間やtickでの自動弾薬回復ではない。
- fire=6、suppress=4、at=2、smoke=1へ全PPを補充。欠損PPあたり物資消費は通常1・制圧2・対戦車3・煙幕3。陣営共通resources不足時は補給不可。
- コストは20 TU＋基地損傷による追加0〜10 TU、実際のnextには既存装備重量補正も加わる。
- truckは通常の移動可能unit。既存AIでは他部隊同様に敵情報・objectiveへ向かう。独自在庫や配車はなく、共通物資の範囲内で補給するため無条件の無限補給ではない。

### AI Changes
- 既存の完全弾切れ定義（武器あり、fire/suppress/atがすべて厳密に0）を`ammoEmpty`として再利用。smoke残量は対象外。残弾あり部隊に予防的補給を追加していない。
- 完全弾切れ → 現在位置で合法に補給可能ならresupply → それ以外は到達可能な補給hexのうち累積地形移動コストが最小の地点へ移動 → 補給で定義から外れ、通常AIに復帰。
- `resupplyInfo()`を実行側とAI候補判定で共有。資源不足・敵補給源・停止基地を対象外とする。
- `movementBudget()`に既存移動量式を抽出。`path()`の既存重み付き探索へ計画用budgetとedgeLimitを追加。通常呼出の移動量と判定は従来どおり。回復経路探索だけは複数行動先まで探索し、一行動でも越えられない地形コストは除外する。
- 実行は通常の`act()`→`validateMove()`経由。味方と既知の敵の占有を避ける。未発見の敵の座標は利用せず、遭遇時は既存移動処理で停止する。
- 砲兵は必要なら既存packを実行し、撤収完了まで待つ。
- 補給候補なし・到達不能時は既存の自軍基地への後退候補評価（congestion込み）へ戻る。移動不可ならscan。完全弾切れ時は敵目標へ切り替えず、capture/deployも優先しない。
- 変更関数: `Game.ai`、`Game.path`、`Game.perform`のresupply分岐。追加: `movementBudget`、`resupplyInfo`、`ammoRecovery`。
- 通常combat・FOW・補給量・地形・movement semantics・spectator実装は変更なし。既存relief、congestion、overcommitの評価式は維持。

## 変更ファイル
- `dist/engine.mjs`: 補給回復判断と既存判定の共通化。
- `tests/ammo_recovery.test.mjs`: 新規12件。
- `docs/agent_reports/codex/latest.md`: 今回報告。
- `docs/agent_reports/codex/2026-09-16_medium-contact-gap.md`: 前回未コミット報告を保持。
- `docs/agent_reports/STATUS.md`: 最新索引整合。
前回の`dist/scenario_medium.mjs`と`tests/scenario_medium.test.mjs`には今回変更を加えていない。

## テスト
- 開始: git status/log実測、`npm test` 122/122 PASS。
- 最終: `npm test` 134/134 PASS、fail0、skip0。既存122件削除・無効化なし。
- 新規12件: A基地補給のタイミング・全PP・資源消費、B味方truck補給、C敵補給源除外、D/E複数移動→補給→通常復帰、F地形/占有で到達不能、残弾あり/資源不足/停止基地、基地遮断時truck選択とFOW、砲兵撤収/機動不能、Medium補給accessibility、距離0/1/2境界、地形迂回、既知占有回避/未発見敵遭遇時の停止。
- `git diff --check`確認。

### Medium Map Supply Accessibility
- 西base2:6。到達可能な隣接hex: 3:6、2:7、1:7、1:6、2:5、3:5。
- 東base35:6。36:6、35:7、34:7、34:6、35:5、36:5。
- 西truck7:9。8:9、7:10、6:10、6:9、7:8、8:8。東truckなし。
- 各陣営の初期斥候から、現在の味方占有を反映した既存移動探索で上記補給hexへの到達性と補給可能判定を確認。完全封鎖なし。基地間BFSのみで代用していない。

## ブラウザ確認
- 一時fixtureを`/tmp/hex-ammo-smoke-of4qk04c`に作成。実際のengineとUIを利用し、初期状態だけ歩兵1部隊・弾切れ・安全な平地・基地に差し替え。本番UI/初期配置ファイル、ユーザーの保存データは変更していない。
- 実ブラウザ`http://127.0.0.1:18473/`でSpectatorのStepを5回操作。
- 初期: 歩兵10:4、表示「10/10 弾切」。
- TU0: 7:4へ移動、next32。TU32: 4:4へ移動、next64。TU64: 2:4へ移動、next86。いずれも弾切タグあり。
- TU86: resupply、next108、弾切タグ消失。
- TU108: 通常AIの前進で5:4、next140。回復分岐に留まらない。
- 停止・例外なし。console error0件。自然発生待ちの長時間観戦は実施していない。
- truck経由の回復は自動テストで確認。ブラウザfixtureはbase経由1例のみ。

## 仮仕様
なし。低弾薬閾値や新たな補給量を導入していない。

## 仕様と異なる暫定実装
なし。複数行動先の探索は既存移動グラフの計画上の拡張であり、補給ネットワークではない。

## 既知の問題 / Known Limitations
- truck自身の前線進出は既存のまま。dispatch、配車、在庫、補給線は未実装。
- 動くtruckや味方による通路閉塞には各行動で経路を再評価。予約や待ち合わせはない。
- 完全包囲・物資枯渇・機動不能では補給成功を保証しない。未知敵には透視せず、接触で停止する。
- 回復後は通常AIへ戻るだけで、元の前線位置や任務の保持はない。
- 弾切れ定義は既存どおりなので、使えない種類のPPが残っていても完全弾切れ扱いにはしない。

## DESIGN REQUIRED
今回のv0.1には不要。高度なtruck運用や補給線は別設計が必要。

## Claudeに確認してほしい項目
共有補給判定の既存仕様との一致、経路探索のFOW・地形・占有、完全弾切れ以外の通常AI回帰、134件テスト。

## 次の作業候補
必要なら本差分の独立QA。補給車AIの改善は別タスク。

## Stop Reason
KNOWN LIMITATION — v0.1の補給・復帰経路は完成。上記制限を残して終了。

## 終了時 git status --short
```text
 M .claude/launch.json
 M dist/engine.mjs
 M dist/scenario_medium.mjs
 M docs/agent_reports/STATUS.md
 M docs/agent_reports/codex/latest.md
 M tests/scenario_medium.test.mjs
?? .agent-flow.json
?? docs/agent_reports/codex/2026-09-16_medium-contact-gap.md
?? docs/agent_runs/.current_run
?? docs/agent_runs/2026-09-13_032628_移動予定パネルの中断警告を視覚的に強調する/
?? docs/agent_runs/2026-09-13_035918_待ち伏せ移動プレビューと実行結果の乖離を検証する回帰テストを追加/
?? docs/agent_runs/2026-09-13_035945_待ち伏せと移動プレビューの乖離を検証する回帰テストを追加/
?? docs/agent_runs/2026-09-13_040025_待ち伏せと移動プレビューの乖離を検証する回帰テストを追加/
?? docs/agent_runs/2026-09-13_052534_部隊詳細パネルに待ち伏せ状態を表示する/
?? docs/agent_runs/2026-09-13_052601_部隊詳細パネルに待ち伏せ状態を表示する/
?? docs/agent_runs/2026-09-13_052832_部隊詳細パネルに武装破壊状態を表示する/
?? docs/agent_runs/2026-09-13_053152_勝利条件が成立しても画面に何も表示されない状態を修正する/
?? docs/agent_runs/2026-09-13_055020_通信要員無力化による装備変化を部隊詳細パネルで分かりやすくする/
?? docs/agent_runs/2026-09-13_055359_戦闘序列一覧で重症部隊をひと目で分かるようにする/
?? docs/agent_runs/2026-09-13_055417_戦闘序列一覧で重症部隊をひと目で分かるようにする/
?? docs/agent_runs/2026-09-13_055717_地図凡例に森林と山岳の記号の説明を追加する/
?? docs/agent_runs/2026-09-13_055958_hexにカーソルを合わせると地形の数値が分かるようにする/
?? docs/agent_runs/2026-09-13_060313_disarmとsnipeコマンドの実行経路に回帰テストを追加する/
?? docs/agent_runs/2026-09-13_061104_hide・posture・dig・mineコマンドの実行経路に回帰テストを追加す/
?? docs/agent_runs/2026-09-13_061118_hide・posture・dig・mineコマンドの実行経路に回帰テストを追加す/
?? docs/agent_runs/2026-09-13_061355_bridge・equipment・recruit・refit・smokeコマンド/
?? docs/agent_runs/2026-09-13_062051_部隊詳細パネルの状態表示が英語のまま出ている箇所を日本語化する/
?? docs/agent_runs/2026-09-13_062106_部隊詳細パネルの状態表示が英語のまま出ている箇所を日本語化する/
?? docs/agent_runs/2026-09-13_062628_初回訪問時に操作説明ダイアログを自動表示する/
?? docs/agent_runs/2026-09-13_062900_陣地占領の累積進捗を部隊詳細パネルに表示する/
?? docs/agent_runs/2026-09-13_063130_陣地の待機人員数を部隊詳細パネルに表示する/
?? docs/agent_runs/2026-09-13_063438_補給車の積載人数に上限を併記する/
?? docs/agent_runs/2026-09-13_063749_行動可能部隊が8件を超えると行動キューから消える不具合を修正する/
?? docs/agent_runs/2026-09-13_063944_hexホバー表示の山岳移動コストがInfinityと出る問題を直す/
?? docs/agent_runs/2026-09-13_065225_塹壕hexに森林・山岳と同様の識別記号を追加する/
?? docs/agent_runs/2026-09-13_065513_側背面からの被弾で反応遅延が加算される仕様に回帰テストを追加する/
?? docs/agent_runs/2026-09-13_065759_移動直後の対象は命中しにくくなる仕様に回帰テストを追加する/
?? docs/agent_runs/2026-09-13_070406_突撃兵の行軍射撃命中ボーナスに回帰テストを追加する/
?? docs/agent_runs/2026-09-13_071055_陣地上の対象への遮蔽ボーナスに回帰テストを追加する/
?? docs/agent_runs/2026-09-13_071834_車両の機動損傷耐性(resistance)に回帰テストを追加する/
?? docs/agent_runs/2026-09-13_072122_機動不能を理由に降伏勧告が可能になる条件に回帰テストを追加する/
?? docs/agent_runs/2026-09-13_101559_機動不能を理由に降伏勧告が可能になる条件に回帰テストを追加する/
?? tests/ammo_recovery.test.mjs
```
