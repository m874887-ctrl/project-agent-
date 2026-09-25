# STATUS — HEX FRONT 1947 エージェント間報告 索引

新しいセッション（Codex/Claude Codeいずれも）はまず**このファイルだけ**を読み、
そこから必要なファイルへ進んでください。

## 読むべきファイル（優先順）

| 目的 | ファイル | 備考 |
|---|---|---|
| **設計方針の正本** | `docs/GAME_DESIGN_CURRENT.md` | **2026-09-26新設**。Accepted Design / Design Candidates / DESIGN REQUIRED / Known Limitationsを分離した設計正本。設計判断を伴うtask・複数システムを跨ぐtask・DESIGN REQUIREDに近いtaskで参照すること |
| ゲーム仕様の正本 | `GAME_RULES.md` | **2026-09-10時点で未作成**。存在しない間は`DESIGN.md`（固定仕様・仮仕様・簡略化記録）が最も近い代替。`GAME_RULES.md`が作られたら以後はそちらを正本として扱うこと |
| 環境・起動・技術構成の引き継ぎ | `docs/AI_HANDOFF.md` | pwd・git情報・依存関係・起動コマンド・テストコマンド・既知の問題を実環境確認済みの値でまとめたもの |
| Codexの最新実装報告 | `docs/agent_reports/codex/latest.md` | 2026-09-16: checkpoint＋通常観戦。134/134 PASS、自然発生なし（fixture確認とは区別） |
| Claudeの最新QA報告 | `docs/agent_reports/claude/latest.md` | Claudeが直前に何を検証し、何を発見したか |

## 最新報告の整合状態（2026-09-16）

- [Codex最新報告](codex/latest.md): Medium配置55c9b50、Ammo Recovery b6171e1として独立checkpoint化。134/134 PASS。
- 通常Mediumを613 TUまでSpectator観察。完全弾切れは自然発生せず、通常射撃PPのみ枯渇する停滞を記録。観察中のコード修正なし。
- Claude報告は過去QAであり、今回checkpointの独立QAは未実施。

## 現在のプロジェクト状態

- Current branch: `experiment/managed-escalation-v0.6`
- Current HEAD: `b6171e1a2fb7d71560732c85666f7a19eefccbde`（実装checkpoint。本観察報告の文書コミットはgit log参照）
- 上記は今回確認時点（2026-09-16）の値。**必ず以下のコマンドで最新値を再確認すること**（このファイルの値は更新が追いつかず古くなる可能性がある）:
  ```bash
  git rev-parse --show-toplevel
  git branch --show-current
  git rev-parse HEAD
  git status --short
  ```
- 整備時点でワーキングツリーには複数の未コミット変更が存在した（`docs/AI_HANDOFF.md`および`docs/agent_reports/codex/latest.md`参照）。**これらを無断で破棄する操作（`git reset --hard`、`git checkout -- .`、`git restore .`、`git clean -fd`等）は行わないこと。**

## 現在のプロジェクト起動方法

```bash
cd /home/hangedman/Documents/Codex/2026-09-10/files-pasted-by-the-user-if/outputs/hex-front
npm start   # 実体: python3 -m http.server 4173 --directory dist
```
起動前に `ss -ltnp | grep 4173` でポート使用状況を確認すること。既に別プロセス（Codexサンドボックス由来のサーバー等）が稼働中の場合は、不用意に停止・再起動しない。ブラウザで `http://localhost:4173/` を開く。

## テスト実行方法

```bash
cd /home/hangedman/Documents/Codex/2026-09-10/files-pasted-by-the-user-if/outputs/hex-front
npm test   # 実体: node --test tests/*.test.mjs
```
外部npm依存はゼロ（`npm install`不要）。テスト総数・成功/失敗数は`docs/agent_reports/codex/latest.md`および`docs/agent_reports/claude/latest.md`の最新値を参照。

## 現時点の既知の注意事項

- `GAME_RULES.md`がまだ存在しない。作成・変更はユーザー/ChatGPT側の決定を反映する形で行われるものであり、CodexもClaude Codeも自らの判断だけでこのファイルの仕様内容を作成・変更してはならない。
- 2026-09-11のCodex実装記録・Claude QAでは主要なブラウザ操作を確認済み。確認範囲と未確認範囲は両latest報告を参照。`docs/AI_HANDOFF.md`等に残る古い「未実施」の記述は当時の記録であり、今回のUIラウンドには最新報告を優先する。
- 衛生兵`emergency`フラグの永久ロック疑義など、仕様確認待ちの項目がある。詳細は`docs/agent_reports/claude/latest.md`の「仕様確認が必要」を参照。
- ポート4173の競合可能性（上記「起動方法」参照）。

## 報告の履歴運用ルール

`docs/agent_reports/codex/` と `docs/agent_reports/claude/` はそれぞれ以下の構成を取る。

```
docs/agent_reports/
  codex/
    latest.md                      ← 常に最新のCodex報告（次回作業時に上書き）
    YYYY-MM-DD_<short-description>.md  ← 節目の記録を残したい場合のみ、上書き前のlatest.mdを複製・改名して保存
  claude/
    latest.md                      ← 常に最新のClaude QA報告（次回QA時に上書き）
    YYYY-MM-DD_<short-description>.md  ← 同上
```
`latest.md`は常に最新1件のみを反映する。過去の報告を消さずに残したい節目（大きな仕様変更の前後、リリース前など）では、上書きする前に現在の`latest.md`を`YYYY-MM-DD_<short-description>.md`として複製してから更新する。2026-09-10時点では過去ログは存在しないため、無理に履歴ファイルは作成していない。

## Codexへの引き継ぎルール

**作業開始前に必ず読む:**
1. `GAME_RULES.md`（存在する場合）
2. `docs/AI_HANDOFF.md`
3. `docs/agent_reports/STATUS.md`（本ファイル）
4. `docs/agent_reports/claude/latest.md`（直前のClaude QAで何が指摘されたか）

**作業終了時に必ず更新する:**
- `docs/agent_reports/codex/latest.md`（`docs/agent_reports/templates/codex_report_template.md`のフォーマットに従う）

## Claude Codeへの引き継ぎルール

**QA開始前に必ず読む:**
1. `GAME_RULES.md`（存在する場合）
2. `docs/AI_HANDOFF.md`
3. `docs/agent_reports/STATUS.md`（本ファイル）
4. `docs/agent_reports/codex/latest.md`（Codexが今回どこを変更したかを確認し、その変更箇所を優先してQAする）

**QA終了時に必ず更新する:**
- `docs/agent_reports/claude/latest.md`（`docs/agent_reports/templates/claude_report_template.md`のフォーマットに従う）

**厳守事項:**
- Claude Codeは仕様の正本（`GAME_RULES.md`）を書き換えない。
- `GAME_RULES.md`と実装が矛盾する場合、**明白な実装バグ**であればClaude Codeの判断で修正してよい。
- 仕様そのものが曖昧で判断がつかない場合は、勝手にゲームデザインを変更せず、`docs/agent_reports/claude/latest.md`の「仕様確認が必要」に記録するだけに留める。

## GAME_RULES.mdの扱い（全エージェント共通）

- `GAME_RULES.md`が存在する場合、それをゲーム仕様の唯一の正本として扱う。
- Codex reportおよびClaude reportは、あくまで「実装・検証の記録」であり、`GAME_RULES.md`の代替にはしない。
- CodexもClaude Codeも、自らの判断だけで`GAME_RULES.md`の仕様内容を変更してはならない。
- 仕様変更はユーザー/ChatGPT側で決定されたものを、別途実装依頼として反映する前提とする。
