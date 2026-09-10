# AI引き継ぎ情報 — HEX FRONT 1947

このファイルはClaude Code等の別AIエージェントがQA・デバッグ作業を引き継ぐために作成した。
下記はすべて実環境（2026-09-10確認時点）から直接確認した値であり、推測は含まない。

> **2026-09-10追記**: エージェント間の報告基盤として `docs/agent_reports/STATUS.md` を新設した。
> 新しいセッションはまず `docs/agent_reports/STATUS.md` を読み、そこから本ファイル・`docs/agent_reports/codex/latest.md`・`docs/agent_reports/claude/latest.md` へ進む運用に変更している。本ファイルは環境・起動手順の詳細リファレンスとして引き続き有効。

## 環境情報（確認時点）

| 項目 | 値 |
|---|---|
| 作業ディレクトリ（想定） | `/home/hangedman/Documents/Codex/2026-09-10/files-pasted-by-the-user-if/outputs/hex-front` |
| Gitリポジトリのルート絶対パス | `/home/hangedman/Documents/Codex/2026-09-10/files-pasted-by-the-user-if/outputs/hex-front` |
| 現在のbranch | `main` |
| HEAD commit | `9893050d0ce88a4678b650fef802ac1e0acb39ba` — "Implement playable hex timeline combat prototype with rule tests" (2026-09-10 17:47:02 +0900) |
| リモート | なし（`git remote -v` 結果は空、ローカルのみのリポジトリ） |
| commit数 | 1件のみ（initial commit） |
| **作業ツリーの状態** | **未コミットの変更あり（下記「既知の問題」参照）** |

確認コマンド:
```bash
cd /home/hangedman/Documents/Codex/2026-09-10/files-pasted-by-the-user-if/outputs/hex-front
git rev-parse --show-toplevel
git branch --show-current
git log -1 --format='%H %ci %s'
git status --short
```

## 使用している主要技術・フレームワーク

- **言語**: JavaScript (ES Modules, `.mjs`)
- **ランタイム**: Node.js（確認時のバージョン: v24.15.0）。README記載の要件は「Node.js 20以降」
- **フロントエンド**: 外部ライブラリなしのバニラJS + SVG（`ui.mjs`）。ビルドツール不使用
- **配信**: Python 3標準ライブラリの`http.server`（確認時のバージョン: Python 3.14.6）
- **テスト**: Node.js標準の`node --test`（テストフレームワーク不使用、追加npmパッケージなし）
- `package.json`に`dependencies`フィールドは存在しない＝**外部npm依存ゼロ**

## 依存関係インストールコマンド

```
不要（外部依存なし）
```
`npm install`を実行する必要はない。`package.json`に依存パッケージが定義されていないため、リポジトリをcloneした直後からそのまま動作する。

## 開発サーバ起動コマンド

```bash
cd /home/hangedman/Documents/Codex/2026-09-10/files-pasted-by-the-user-if/outputs/hex-front
npm start
```
実体は `python3 -m http.server 4173 --directory dist`。ブラウザで以下を開く。

## ローカルで使用しているURL/port

- `http://localhost:4173/`
- **注意**: 確認時点で既にこのポートは別プロセス（PID 14111、`.codex`サンドボックス経由で起動されたpython3）が使用中だった。Codexエージェントが同じ`dist`を配信するサーバーを既に起動している可能性が高い。E2E検証前に `ss -ltnp | grep 4173` 等でポート使用状況を確認すること。

## 自動テスト実行コマンド

```bash
cd /home/hangedman/Documents/Codex/2026-09-10/files-pasted-by-the-user-if/outputs/hex-front
npm test
```
実体は `node --test tests/*.test.mjs`。

確認時の結果（2026-09-10 初版時点）: **全48件パス**（`core.test.mjs`, `preview.test.mjs`, `scenario.test.mjs`）、失敗0、所要時間 約3.4秒。
その後Claude QAにより `tests/qa.test.mjs`（33件）が追加され、**現在は全81件パス**。最新の総数・内訳は `docs/agent_reports/claude/latest.md` を参照。

## E2Eテスト

**存在しない。** README.mdに明記されている通り「ブラウザ上のクリック・視覚QAは未実施」。
`tests/preview.test.mjs`はDOM/ブラウザを介さず、`dist/preview.mjs`のプレビュー計算ロジック（移動・攻撃のハイライト計算がゲームエンジンの実処理と一致するか）をNode環境で純粋関数的に検証するテストであり、実ブラウザでのクリック操作・視覚的な確認は行っていない。
ブラウザでの手動QAが必要な場合は `npm start` でサーバーを立て、`http://localhost:4173/` を実際に操作して確認する以外に手段がない。

## 主要な仕様書・READMEの場所

- `README.md` — 起動方法、操作方法、現段階の実装範囲、拡張マップの説明
- `DESIGN.md` — 固定仕様／仮仕様／曖昧箇所の判断／データ構造／実装順序、および「簡略化記録」表（暫定実装と将来の修正案の一覧）。**仕様の詳細と既知の簡略化箇所を把握するには必読**
- `.openai/hosting.json` — Codexのホスティング設定（`{"static": {"directory": "dist"}, "project_id": "appgprj_6aa26b2488748191bb48b8ae230de11d"}`）

## ゲームロジックの主要ディレクトリ

`dist/` 配下（ソースとビルド成果物が同一、ビルドステップなし）:
- `dist/engine.mjs` — 純粋なゲームルール本体。`HexMap`、`Unit`（座標・facing・posture・PP・重症度・損傷・個別intelligence等）、`Game`（時刻・陣地・地雷・通信線・資源管理）を実装。**DOMへの依存なし**
- `dist/data.mjs` — Terrain/Weapon/Equipment/UnitType/Costsなどの数値定義（調整用の仮仕様の集約先）
- `dist/scenario.mjs` — マップ地形・初期配置データ（26×9hexの拡張マップ、味方10部隊・敵7部隊）
- `dist/preview.mjs` — 移動・攻撃のプレビュー計算（実処理を変更せず先読み表示するための純粋関数群、`cloneGame`/`moveOptions`/`attackOptions`/`MovePlan`等）

## UIの主要ディレクトリ

- `dist/ui.mjs` — SVGベースの戦術盤描画、情報パネル、コマンド送信処理
- `dist/style.css` — スタイルシート
- `dist/index.html` — エントリーポイント

## テストの主要ディレクトリ

`tests/` 配下:
- `tests/core.test.mjs` — フェーズ別回帰テスト（格子・時間順・分割・射撃前検証・情報共有・記憶・AI非透視・装甲・肉薄・砲兵・地雷・補給・輸送・占領・降伏・保存復元・連続AI進行など）
- `tests/preview.test.mjs` — プレビュー計算と実処理の一致性検証（DOM非依存）
- `tests/scenario.test.mjs` — 拡張マップの構造検証（面積・部隊間距離・出口・橋・後方兵站の到達可能性）
- `tests/qa.test.mjs` — Claude QAが追加した回帰テスト（通信範囲・分割統合・装甲方向・地雷・補給治療・降伏条件など、33件）。詳細は`docs/agent_reports/claude/latest.md`参照

乱数シード固定により再現可能。

## 現在既知の問題

1. **作業ツリーに未コミットの変更が存在する**（確認時点の`git status --short`）:
   ```
    M DESIGN.md
    M README.md
    M dist/engine.mjs
    M dist/index.html
    M dist/style.css
    M dist/ui.mjs
   ?? dist/preview.mjs
   ?? dist/scenario.mjs
   ?? tests/preview.test.mjs
   ?? tests/scenario.test.mjs
   ```
   HEAD commitは初回の最小実装のみを含み、上記の変更（プレビュー機能・マップ拡張・関連テスト等）はまだ未コミット。作業を引き継ぐ際はこの差分を壊さないよう注意し、キリの良い時点でコミットを検討すること。

2. **ブラウザ上のクリック・視覚QA未実施**（README記載）。自動テストはロジック層のみをカバーしており、実際のUI操作フローの検証は行われていない。

3. **WebMCP関連の実環境検証未実施**（README記載）。「WebMCPは利用可能環境だけで登録し、対応する実行検証環境がないため契約の実環境検証は未実施」。

4. **仕様が仮決め・簡略化されている箇所が多数**。DESIGN.mdの「簡略化記録」「追加の暫定実装と残課題」の2つの表に、現仕様・問題点・暫定実装・将来の修正案が一覧化されている（煙幕範囲、索敵の遮蔽モデル、砲撃での陣地性能低下、反応遅延、電話線敷設条件など）。バグかどうか判断に迷う挙動は、まずこの表を確認すること。

5. **未実装のスコープ外機能**（README「現段階の範囲」より）: 兵種選択／部隊編成画面、キャンペーン、史実兵器名、3D演出、音声、マルチプレイ、戦略マップ、航空機、高度な協同戦術AI・兵站AI。これらは意図的に未実装であり、バグとして報告しないよう注意。

6. **ポート4173が既に使用中の場合がある**（上記「ローカルで使用しているURL/port」参照）。Codexエージェント側のプロセスと競合する可能性がある。

## クイックスタート（Claude Code向け）

```bash
cd /home/hangedman/Documents/Codex/2026-09-10/files-pasted-by-the-user-if/outputs/hex-front
git status --short          # 未コミット差分を確認
npm test                    # 自動テスト（外部依存インストール不要）
npm start                   # http://localhost:4173 で手動QA（ポート競合に注意）
```
