# 家庭内LANでのデータ共有（N95 Windows機 ⇔ Debian機）

agent-flow（このリポジトリ）とアルマちゃん（arma-bridge）を、N95のWindows機とDebian機の
両方で使えるようにするための手順。

- **コード** … 各PCで `git clone` / `git pull`。GitHubに上がっているものはこれで揃う。
- **git管理外のデータ** … `tools/lan_share.py` で、データがあるPCから別のPCへ引っ張る。
  標準ライブラリだけで動き、追加インストールは不要（Python 3.7以上）。

## 1. 両方のPCにリポジトリを並べて clone（初回のみ）

同じ親フォルダの下に並べておくと、`pull` が受け取り先を自動で見つける。

```
<作業フォルダ>/
  project-agent-/   ← このリポジトリ
  arma-bridge/
```

## 2. 何が運ばれるか確認する（データがあるPCで）

```bash
python3 tools/lan_share.py list ../arma-bridge .
```

gitignoreされている／未追跡のファイルが対象。既定で次は**運ばない**:

| 対象外 | 理由 |
|---|---|
| `armabridge.local.json` | 音声出力デバイス名などPC固有の設定。必要なら `--include armabridge.local.json` |
| `__pycache__/` `*.pyc` `.venv/` `node_modules/` | 各PCで再生成するもの |
| `*.log` `*.lock` `*.bak` `README.html` | ログ・ロック・生成物 |

`~/.claude/settings.json`（hook の送り先IP）と `~/.codex/config.toml` はPCごとに設定が違い、
認証情報も含むため運ばない。各PCで設定すること。

## 3. 共有する（データがあるPCで）

```bash
python3 tools/lan_share.py serve ../arma-bridge .
```

Windowsでは `python3` の代わりに `python` または `py -3`。起動すると、受け取り側で打つコマンド
（IPアドレスとトークン入り）が表示される。Ctrl+C で終了するまでの間だけ共有される。

Windowsで初回に「ファイアウォールでブロックされています」と出たら、**プライベートネットワーク**
だけ許可する。

## 4. 取り込む（データが欲しいPCで）

```bash
python3 tools/lan_share.py pull 192.168.x.x:8765 --token <表示されたトークン> --dry-run
```

内容を確認したら `--dry-run` を外して実行する。

- 内容が同じファイルは触らない。変わるファイルは上書き前に
  `<作業フォルダ>/.lan_share_backup/<日時>/` へ退避する。
- 片方だけ取り込む: `--only arma-bridge`
- 受け取り先が並んでいない: `--map arma-bridge=C:\Users\me\src\arma-bridge`

## 注意

- 通信は暗号化されない。家庭内LAN専用で、インターネット側にポートを開けないこと。
- `portrait_local/` はライセンス上再配布できない素材。自分のPC間の移動にだけ使うこと。
- 同期は一方向（serve 側 → pull 側）。両方で同じファイルを編集した場合は、退避された方を手で見比べる。
