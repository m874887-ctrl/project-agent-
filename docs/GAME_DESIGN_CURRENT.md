# HEX FRONT 1947 — 共通設計メモ

このファイルは **設計の正本** です。作業履歴・実装報告・テスト結果は含みません。

- **読む対象**: 人間 / ChatGPT / Codex / Claude Code / agent-flow
- **更新タイミング**: 人間が設計方針を確定・変更したとき。Codex/agentが勝手に変更しない
- **参照タイミング**: 設計判断を伴うtask、複数システムを跨ぐtask、DESIGN REQUIREDに近いtask
- **省略してよい場合**: 単純な座標変更、局所的なtest追加、既に方針が確定している修正
- **関連ファイル**: `docs/agent_reports/STATUS.md`（報告索引）、`docs/AI_HANDOFF.md`（環境情報）

---

## A. Game Direction

HEX FRONTが目指していること（2026-09-16時点、人間確定）。

- WW2風架空戦記 + SF要素（異常電波帯）
- hex grid戦術SLG、ブラウザのみで動作、no build step
- 研究・試作段階（数値は仮仕様）
- 機能数より**面白さ**を優先
- 小さく実装 → AI vs AI Spectator観察 → 改善のサイクル
- **陣取りゲーム要素を強める方向**: 重要地点・拠点・戦線を奪い合うゲームとして整理する
- AI観察性を重視（Spectator Modeがゲームバランス検証の主手段）

---

## B. Accepted Design

人間が方針を決め、実装または採用確定しているもの。
**ここに書かれた内容をCodexが勝手に覆さない**。

### Map / Frontline

- `ACCEPTED` Medium Mapでは縦深を確保する（前衛 / 第二線 / 後方支援の3層構造）
- `ACCEPTED` 後退可能な後方空間を残す（reserve unitが自軍edgeに密着しない）
- `ACCEPTED` 側面迂回・複数渡河点を成立させる（1橋が唯一のルートにならない）
- `ACCEPTED` mapの狭さ自体もcongestion原因として扱う（AIだけの問題にしない）
- `ACCEPTED` 前衛同士の初期距離を確保する（9〜11hex目安、TU0からの即時発見を防ぐ）

### Supply

- `ACCEPTED` 拠点（Base）は無限補給源でよい（Spatial Supplyは将来候補）
- `ACCEPTED` Ammo Recovery v0.1実装済み: 完全弾切れunitがbase / supply truckへ移動して補給
- `ACCEPTED` resupply後は通常AIへ復帰（補給完了後に特殊フラグを残さない）
- `ACCEPTED` リスタート / 戦線復帰は完全補給を基本とする

### Combat Capability

- `ACCEPTED` ammo総量だけで有効戦闘能力を判断しない
- `ACCEPTED` 弾幕/制圧弾のみ残存（通常射撃・AT弾切れ）は「有効戦闘能力なし」と扱う方向
- `ACCEPTED` 戦力優位を考慮して残留 / 後退を判断する方向（局所戦力比の概念）

### Support Units

- `ACCEPTED` 後方支援unit（artillery / command / medic / truck）は基本的に前線から数hex後方
- `ACCEPTED` 必要なタイミングで前進して支援し、完了後に再び後方へ下がる方向
- `ACCEPTED` Supply Truckは前線へcombat unit同様に突撃させない方向
- `ACCEPTED` Commandは通信可能距離を維持しながら前線と後方の中間地点が理想

### Spectator Mode

- `ACCEPTED` AI観察性を重視し、HP/status表示はSpectator限定
- `ACCEPTED` 通常プレイのFOWを破らない（`spectatorTag()`は`renderSpectatorMap()`からのみ呼ぶ）
- `ACCEPTED` 速度切り替え 0.25x〜16x、一時停止・1手ずつ進める操作を維持
- `ACCEPTED` stalemate検出: 直近300 TU交戦なしで警告を出す（AIを強制終了しない）

---

## C. Design Candidates

有望だが**人間がまだ確定していない**案。
実装前に必ず確認が必要。数値・条件はすべて未決。

### Local Superiority（局所戦力比）

- 前線unit / 接触地点を起点に局所戦闘範囲を作る
- その半径内の戦力で優位 / 劣勢を判定する
- 将来的に「数TU以内に支援可能」判定へ拡張候補
- **未決**: 半径、unit valueの計算方法（HP / armor / ammo / suppressionの重みは未定）

### Relief / Position Swap（前衛交代）

- retreatする前衛unitと隣接後方unitのposition swapを許可
- 後方側unitがaction / timeline costを支払い、retreat側はaction costなし
- 団子化防止・前衛を後ろへ通す目的
- **未決**: player操作への許可可否、交換条件、1 actionあたりの回数、timeline cost、攻撃的swapへの悪用防止

### Friendly Pass-through（味方通過）

- 味方occupied hexを移動経路として通過可能にする案
- 停止は禁止する方向
- 団子化防止に使える可能性
- **未決**: 通過時のmovement cost、「味方をまたいだ分を完全無料」案はバランス要検討、通過unit数制限

### Objective Reinforcement（拠点増援）

- 終盤硬直対策として占領拠点からspecial unit / reinforcementを出す案
- 拠点占領の価値を高める効果
- snowballリスクあり
- **未決**: 出撃条件・回数・cost・出撃delay・勝敗条件との関係

### Spatial Supply Route（空間補給路）

- Baseを無限供給源としつつ、道路・橋・truckで補給経路を表現する候補
- Supply Truckを前線補給の中継点として使う案
- 敵による補給経路遮断も候補
- **未決**: 単純BFSか道路ベースか、truck中継の扱い、敵による遮断条件、補給範囲 / route semantics

### Vehicle Close Combat（車両近接戦闘）

- 車両がsoft targetへ体当たり等で戦闘継続する案（弾切れ車両の活用）
- **未決**: 条件・ダメージ値・AI判断タイミング。まだ未採用

---

## D. DESIGN REQUIRED

Codex / agentが勝手に確定してはいけない事項。
実装前に人間の判断が必要。

### Relief / Position Swap

- player操作にも許可するか
- 交換条件（HP条件、ammo条件など）
- 1 actionあたりの回数制限
- timeline cost詳細
- 攻撃的swapへの悪用防止策

### Friendly Pass-through

- movement cost（無料か地形costか）
- 通過unit数制限（1手に何unitまでか）
- terrain costとの関係
- retreat専用か通常移動にも許可するか

### Local Superiority（実装詳細）

- 半径の数値
- unit valueの計算方法（HP / armor / ammo / suppressionの重みは未定）
- 数だけで判断するか、装備・状態を加味するか

### Spatial Supply Route

- 単純BFSか道路ベースか
- truck中継の扱い（truck位置を補給の終端とするか中継点とするか）
- 敵による遮断条件
- 補給範囲 / route semantics

### Objective Reinforcement

- 何のunit typeをspawnできるか
- snowball対策（制限回数・HP条件など）
- 使用回数
- 出撃delay
- cost
- 勝敗条件との関係

### Endgame / 終了条件

- 全滅まで継続するか
- 拠点支配（占領完了）で決着可能にするか
- 降伏 / 撤退を入れるか
- stalemate時の正式処理（現状は300 TU警告のみ）

---

## E. Known Limitations

現在分かっているゲームの制約。設計変更なしに解決できないもの。

- `KNOWN LIMITATION` Spatial Supply Route未実装（Baseが無限補給源）
- `KNOWN LIMITATION` Relief/Rotation（前衛交代）未実装。hex占有仕様変更が必要
- `KNOWN LIMITATION` Medium Mapでも中央集中が残る傾向（初期距離調整で軽減中だが根本は未解決）
- `KNOWN LIMITATION` Supply Truckが前線へ出る既存傾向（AIのtruck向け特例未実装）
- `KNOWN LIMITATION` 通常射撃PPのみ枯渇した停滞状態でscan反復するケースがある（弾切れ判定が不完全な可能性）
- `KNOWN LIMITATION` 終盤stalemate（AT弾枯渇後に戦車が残存すると互いに交戦不能になるケース）
- `KNOWN LIMITATION` flank利用頻度の評価不足（短時間観察では確認困難）
- `KNOWN LIMITATION` Friendly Pass-throughなし（味方occupiedのhexを通過不可）

---

## F. Current Checkpoint

最終実測値を記録（詳細は`docs/agent_reports/STATUS.md`を参照）。

| 項目 | 内容 |
|---|---|
| npm test | 134 pass / 0 fail（2026-09-26確認） |
| HEAD | `486ae2b`（本ファイル作成時点、実HEADは`git log -1`で確認） |
| Branch | `experiment/managed-escalation-v0.6` |

主な実装済みcheckpoint:

- Spectator HP/status tags（FOW維持）
- Medium Map opt-in（`?map=medium`、38×13、5渡河点、3層縦深）
- Ammo Recovery v0.1（完全弾切れunit→base / supply truck移動→復帰）
- Stalemate検出（300 TU交戦なし警告）
- 移動履歴表示（TU-bounded trail、display-only）
- Speed multiplier 0.25x〜16x、Pause / Step

---

*このファイルに推測・作業メモ・実装詳細を追記しない。*
*設計正本として最小かつ正確に保つ。*
