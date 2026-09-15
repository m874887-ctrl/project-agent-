# Codex Implementation Report

## 対象
- Date: 2026-09-16
- Branch: experiment/managed-escalation-v0.6
- Start HEAD: 3b83e104fcff2522c4a3b39f9b559857833c2aef
- 実装checkpoint後HEAD / 本報告作成時HEAD: b6171e1a2fb7d71560732c85666f7a19eefccbde
- 終了HEAD: 本報告を保存する文書専用コミット。確定hashは最終応答およびgit logを参照。
- Start git status: Medium配置・Ammo Recovery実装と報告が未コミット。無関係な`.claude/launch.json`、`.agent-flow.json`、`docs/agent_runs/`記録も存在。
- End git status: 無関係な既存変更のみ（末尾の全文）。pushなし。

## 今回の依頼
Medium配置とAmmo Recovery v0.1を独立checkpoint化し、通常MediumのAI vs AIで自然発生を軽量観察する。追加AI改修なし。

## 実装内容
今回は既存差分のコミットと観察のみ。ゲームコード・テストの追加修正なし。

### 差分分類・commit
- A / 55c9b50461d8603410960792659c078bf14cd9a7: `feat(hex-front): widen medium-map initial contact gap`。scenario_medium、対応テスト、Medium報告アーカイブの3ファイル。
- B / b6171e1a2fb7d71560732c85666f7a19eefccbde: `feat(hex-front): add ammo recovery behavior`。engine、ammo_recoveryテスト、当時のlatest報告、STATUSの4ファイル。
- C / 無関係な既存変更: `.claude/launch.json`、`.agent-flow.json`、`docs/agent_runs/.current_run`、既存run33ディレクトリ。stage/commit/変更/削除していない。
- 2commit直後のstatusでCのみ残存を確認。本観察報告とSTATUS更新は別の文書専用コミットにする。

### Medium Map Commit
- 西前衛(16,3)/(16,9)→(14,3)/(14,9)。東前衛(21,3)/(21,9)→(24,3)/(24,9)。最短前衛間隔5→10hex。
- 東工兵22:6→30:3。前衛・第二線・後方の役割順序、層間q差最低3を維持。
- 後方余白は西4列・東5列。地形・寸法・兵種構成は不変。

### Ammo Recovery Commit
- 既存定義の完全弾切れ（武器あり、fire/suppress/atすべて0）のみ、到達可能な自軍base/truckの補給hexへ移動し、距離<=1でresupply。その後通常AIへ復帰。
- 補給不能時は自軍基地への既存後退評価へfallback、移動できなければscan。敵目標への前進は選ばない。
- 主要関数: ai、path、performのresupply分岐。追加helper: movementBudget、resupplyInfo、ammoRecovery。
- 既存補給量・資源・タイミング、移動の実行規則は変更なし。詳細実装報告はb6171e1時点のlatestに保存されている。

## 変更ファイル
今回の新規編集は`docs/agent_reports/codex/latest.md`と`docs/agent_reports/STATUS.md`のみ。その他は既存差分を上記2commitへ保存。

## テスト
- 開始時: git status --short、git log -1 --oneline、git diff --stat、npm testを実測。
- checkpoint前: 134/134 PASS、fail0、skip0。
- 2commit後: git log -3、git status --short、npm testを実測。134/134 PASS、fail0、skip0。
- 今回の新規テスト0件。既存テスト削除・無効化なし。

## ブラウザ確認 / Natural Observation
- 通常初期状態の`http://localhost:4173/?map=medium`、seed1947。人工fixtureなし。
- Spectator 2x→4x→8xで613 TUまで観察しPause。16x不要、長時間放置・追加seedなし。
- 自然発生: NO / NATURAL OCCURRENCE NOT OBSERVED。完全弾切れ発生TU・unitは該当なし。取得したタグにも「弾切」なし。
- Recoveryの補給先選択・後退・到達・resupply・タグ消失・通常復帰は、自然条件ではすべて未確認。前回fixtureでの成功と区別する。
- 補助計測: 同じ通常初期状態・seed1947を既存spectatorStepで500 TUまで再現（303行動）。完全弾切れ0、resupply0、行動error0。move58/deploy2/fire63/scan180。初期状態やAIを変更していない。

### Supply Truck
- OBSERVED（同条件の補助計測で座標/TUを確認）: 西truckは7:9→TU0で14:11→TU52で18:11→TU89で18:10、TU113に撃破。
- 前線付近へ進出し、補給源として後方に維持されなかった。
- 完全弾切れがないため、追いかけっこ・実際の補給地点としての有用性は未確認。

### Stalemate
- 中央で索敵を繰り返す停滞を観察。完全包囲の成立は未確認。
- 500 TUでu3/u4/u6/u9/u12/u13/u15はfire=0だがsuppress=4、at=2を保持。陣営resourcesは双方80。
- 分類はammo-relatedに近いが「完全弾切れ」ではない。現AIは通常射撃を使い切っても残存PPにより回復条件に入らない。weapon capabilityが主因かは未確定。供給資源枯渇の事例ではない。回復経路が原因とは確認できない。
- この一例から全seedの挙動やバランスを断定しない。

### Bugs
- simulation停止なし（時刻は進行）。console error0件。
- recoveryのpathing異常・loopは未確認（自然発生なし）。索敵の反復は観察したが、無限実行ループと混同しない。

## 仮仕様
追加なし。

## 仕様と異なる暫定実装
追加なし。

## 既知の問題
通常射撃の枯渇と完全弾切れ定義の差により、今回の自然条件ではAmmo Recoveryを発動できなかった。truck前線進出も残る。定義・攻撃種別選択・truck運用の変更は別タスクの設計判断とする。

## Claudeに確認してほしい項目
2commitの分離、134件回帰テスト、通常射撃PP枯渇と完全弾切れ条件の差。観察を理由に無断で条件を変更しないこと。

## 次の作業候補
必要なら上記の弾薬定義と通常AIの兵装選択を別タスクで検討する。

## Changes During Observation
なし（ゲームコード・AI・テスト）。観察後の文書記録のみ。

## Stop Reason
KNOWN LIMITATION

## git status --short（2checkpoint後、終了時にも一致を確認する）
```text
 M .claude/launch.json
?? .agent-flow.json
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
```
