#!/usr/bin/env python3
"""lan_share.py -- 家庭内LANで、git管理外のローカルデータを別PCへ引っ張る。

コードは各PCで git clone / git pull する。このスクリプトが運ぶのは
gitignore されていてgitでは共有されないファイル（立ち絵素材・キャラクター設定・
フィラー音声・.agent-flow.json など）だけ。

送る側（データがあるPC）:
    python3 tools/lan_share.py serve ../arma-bridge .

受け取る側（データが欲しいPC）:
    python3 tools/lan_share.py pull 192.168.x.x:8765 --token <表示されたトークン>

- 標準ライブラリのみ。Windows / Linux 両対応（Python 3.7+）。
- serve は起動中だけ待ち受け、トークンを知っている相手にだけ読み取り専用で返す。
  通信は暗号化されないので家庭内LAN専用。インターネットに公開しないこと。
- pull は上書き前に、内容が変わるファイルを <受け取り先の親>/.lan_share_backup/ へ退避する。
- 何が運ばれるかは `list` で事前確認できる。
"""
import argparse
import fnmatch
import hashlib
import io
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer

DEFAULT_PORT = 8765

# 共有しないもの。キャッシュ・ログ・ロック・仮想環境と、PC固有の設定。
DEFAULT_EXCLUDES = [
    "__pycache__/*", "*/__pycache__/*", "*.pyc",
    ".venv/*", "venv/*", "node_modules/*", "*/node_modules/*",
    "*.log", "*.lock", "*.bak", ".DS_Store", "Thumbs.db",
    ".lan_share_backup/*",
    # 再生成できる生成物
    "README.html",
    # PC固有（音声出力デバイス名など）。必要なら --include で明示的に含める。
    "armabridge.local.json",
]


def _norm(rel):
    return rel.replace("\\", "/")


def _matches(rel, patterns):
    rel = _norm(rel)
    return any(fnmatch.fnmatch(rel, p) for p in patterns)


def git_ignored_files(root):
    """git管理外（ignored + untracked）のファイル一覧を root 相対パスで返す。"""
    out = []
    for args in (["--others", "--ignored", "--exclude-standard"], ["--others", "--exclude-standard"]):
        r = subprocess.run(["git", "-C", root, "ls-files", "-z"] + args,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if r.returncode != 0:
            raise SystemExit("git ls-files に失敗しました（%s はgitリポジトリですか？）: %s"
                             % (root, r.stderr.decode(errors="replace").strip()))
        out.extend(p for p in r.stdout.decode("utf-8").split("\0") if p)
    return sorted(set(out))


def collect(root, includes, excludes):
    files = []
    for rel in git_ignored_files(root):
        rel = _norm(rel)
        full = os.path.join(root, rel)
        if not os.path.isfile(full):
            continue
        if _matches(rel, excludes) and not _matches(rel, includes):
            continue
        files.append(rel)
    # --include はgit管理外判定に関係なく追加できる（ただし実在ファイルのみ）
    for pat in includes:
        for dirpath, _dirs, names in os.walk(root):
            if ".git" in dirpath.split(os.sep):
                continue
            for n in names:
                rel = _norm(os.path.relpath(os.path.join(dirpath, n), root))
                if fnmatch.fnmatch(rel, pat) and rel not in files:
                    files.append(rel)
    return sorted(files)


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def build_manifest(projects, includes, excludes):
    manifest = {}
    for name, root in projects.items():
        entries = []
        for rel in collect(root, includes, excludes):
            full = os.path.join(root, rel)
            entries.append({"path": rel, "size": os.path.getsize(full), "sha256": sha256(full)})
        manifest[name] = entries
    return manifest


def parse_projects(paths):
    projects = {}
    for p in paths:
        root = os.path.abspath(p)
        if not os.path.isdir(root):
            raise SystemExit("ディレクトリがありません: %s" % p)
        name = os.path.basename(root.rstrip(os.sep))
        if name in projects:
            raise SystemExit("同名のプロジェクトが2つあります: %s" % name)
        projects[name] = root
    return projects


def lan_addresses():
    addrs = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.0.2.1", 9))  # 送信はしない。経路選択でLAN側IPを得るだけ
        addrs.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addrs.add(info[4][0])
    except OSError:
        pass
    return sorted(a for a in addrs if not a.startswith("127."))


def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%d %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0


# ---------------------------------------------------------------- list

def cmd_list(a):
    projects = parse_projects(a.projects)
    manifest = build_manifest(projects, a.include, DEFAULT_EXCLUDES + a.exclude)
    for name, entries in manifest.items():
        total = sum(e["size"] for e in entries)
        print("[%s] %s  (%d files, %s)" % (name, projects[name], len(entries), human(total)))
        for e in entries:
            print("   %10s  %s" % (human(e["size"]), e["path"]))
    return 0


# ---------------------------------------------------------------- serve

def cmd_serve(a):
    projects = parse_projects(a.projects)
    excludes = DEFAULT_EXCLUDES + a.exclude
    manifest = build_manifest(projects, a.include, excludes)
    token = a.token or secrets.token_urlsafe(9)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            sys.stderr.write("  %s %s\n" % (self.client_address[0], fmt % args))

        def _deny(self, code, msg):
            body = msg.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            url = urllib.parse.urlparse(self.path)
            q = urllib.parse.parse_qs(url.query)
            given = self.headers.get("X-Lan-Share-Token") or (q.get("token") or [""])[0]
            if not secrets.compare_digest(given, token):
                return self._deny(403, "token mismatch")
            if url.path == "/manifest":
                body = json.dumps(manifest, ensure_ascii=False).encode("utf-8")
                ctype = "application/json; charset=utf-8"
            elif url.path.startswith("/bundle/"):
                name = urllib.parse.unquote(url.path[len("/bundle/"):])
                if name not in projects:
                    return self._deny(404, "unknown project")
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
                    for e in manifest[name]:
                        z.write(os.path.join(projects[name], e["path"]), e["path"])
                body = buf.getvalue()
                ctype = "application/zip"
            else:
                return self._deny(404, "not found")
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = HTTPServer((a.bind, a.port), Handler)
    print("共有するデータ:")
    for name, entries in manifest.items():
        print("  [%s] %d files, %s" % (name, len(entries), human(sum(e["size"] for e in entries))))
    print()
    print("受け取る側のPCで次のどれかを実行してください（Ctrl+C で共有を終了）:")
    for ip in lan_addresses() or ["<このPCのIP>"]:
        print("  python3 tools/lan_share.py pull %s:%d --token %s" % (ip, a.port, token))
    print("  ※Windowsでは python3 の代わりに python または py -3")
    print("  ※家庭内LAN専用です（通信は暗号化されません）")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n共有を終了しました。")
    finally:
        server.server_close()
    return 0


# ---------------------------------------------------------------- pull

def _fetch(base, path, token):
    req = urllib.request.Request(base + path, headers={"X-Lan-Share-Token": token})
    # 家庭内LANの相手に直接つなぐ（社内プロキシ等の環境変数を経由させない）
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=30) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        if e.code == 403:
            raise SystemExit("トークンが違います（serve 側に表示された --token を指定してください）")
        raise SystemExit("取得に失敗しました: %s %s" % (e.code, e.reason))
    except urllib.error.URLError as e:
        raise SystemExit("接続できません: %s\n  - serve 側が起動中か\n  - IPとポートが正しいか\n"
                         "  - serve 側のファイアウォールがポート%d を許可しているか"
                         % (e.reason, int(base.rsplit(":", 1)[-1])))


def _safe_target(dest, rel):
    rel = _norm(rel)
    if rel.startswith("/") or ":" in rel.split("/")[0] or ".." in rel.split("/"):
        raise SystemExit("不正なパスを受信しました: %r" % rel)
    target = os.path.abspath(os.path.join(dest, *rel.split("/")))
    if not target.startswith(os.path.abspath(dest) + os.sep):
        raise SystemExit("不正なパスを受信しました: %r" % rel)
    return target


def cmd_pull(a):
    addr = a.address
    if "://" not in addr:
        addr = "http://" + addr
    if not urllib.parse.urlparse(addr).port:
        addr += ":%d" % DEFAULT_PORT
    base = addr.rstrip("/")
    manifest = json.loads(_fetch(base, "/manifest", a.token).decode("utf-8"))

    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    parent = os.path.dirname(here)
    mapping = {}
    for m in a.map:
        if "=" not in m:
            raise SystemExit("--map は 名前=パス の形式で指定してください: %s" % m)
        k, v = m.split("=", 1)
        mapping[k] = os.path.abspath(v)

    only = set(a.only) if a.only else None
    stamp = time.strftime("%Y%m%d-%H%M%S")
    rc = 0
    for name, entries in manifest.items():
        if only is not None and name not in only:
            continue
        dest = mapping.get(name) or os.path.join(parent, name)
        if not os.path.isdir(dest):
            print("[%s] 受け取り先 %s がありません。先に git clone するか --map %s=<パス> を指定してください。（スキップ）"
                  % (name, dest, name))
            rc = 1
            continue
        changed = []
        for e in entries:
            target = _safe_target(dest, e["path"])
            if os.path.isfile(target) and sha256(target) == e["sha256"]:
                continue
            changed.append((e, target))
        print("[%s] -> %s : %d files中 %d 件が新規/更新" % (name, dest, len(entries), len(changed)))
        for e, target in changed:
            print("   %s %s" % ("更新" if os.path.exists(target) else "新規", e["path"]))
        if a.dry_run or not changed:
            continue
        data = _fetch(base, "/bundle/" + urllib.parse.quote(name), a.token)
        backup_root = os.path.join(os.path.dirname(dest), ".lan_share_backup", stamp, name)
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for e, target in changed:
                blob = z.read(e["path"])
                if hashlib.sha256(blob).hexdigest() != e["sha256"]:
                    raise SystemExit("転送中にファイルが変わりました。もう一度 pull してください: %s" % e["path"])
                if os.path.exists(target):
                    bk = os.path.join(backup_root, *e["path"].split("/"))
                    os.makedirs(os.path.dirname(bk), exist_ok=True)
                    shutil.copy2(target, bk)
                os.makedirs(os.path.dirname(target), exist_ok=True)
                tmp = target + ".lan_share_tmp"
                with open(tmp, "wb") as f:
                    f.write(blob)
                os.replace(tmp, target)
        if os.path.isdir(backup_root):
            print("   上書き前のファイルは %s に退避しました" % backup_root)
    if a.dry_run:
        print("(--dry-run のため何も書き込んでいません)")
    return rc


def main(argv=None):
    p = argparse.ArgumentParser(description="家庭内LANでgit管理外のローカルデータを別PCへ引っ張る")
    sub = p.add_subparsers(dest="cmd")
    sub.required = True

    def add_filters(sp):
        sp.add_argument("projects", nargs="+", help="共有するプロジェクトのディレクトリ（gitリポジトリ）")
        sp.add_argument("--include", action="append", default=[],
                        help="既定で除外されるものも含める glob（例: armabridge.local.json）")
        sp.add_argument("--exclude", action="append", default=[], help="追加で除外する glob")

    sp = sub.add_parser("list", help="共有されるファイルを表示するだけ")
    add_filters(sp)
    sp.set_defaults(func=cmd_list)

    sp = sub.add_parser("serve", help="このPCのデータを共有する（Ctrl+Cで終了）")
    add_filters(sp)
    sp.add_argument("--port", type=int, default=DEFAULT_PORT)
    sp.add_argument("--bind", default="0.0.0.0")
    sp.add_argument("--token", help="トークンを固定したい場合に指定（既定は毎回ランダム）")
    sp.set_defaults(func=cmd_serve)

    sp = sub.add_parser("pull", help="別PCのデータを取り込む")
    sp.add_argument("address", help="serve 側の IP[:ポート]")
    sp.add_argument("--token", required=True)
    sp.add_argument("--map", action="append", default=[],
                    help="受け取り先を指定 名前=パス（既定はこのリポジトリと同じ親フォルダの同名ディレクトリ）")
    sp.add_argument("--only", action="append", help="このプロジェクトだけ取り込む（複数可）")
    sp.add_argument("--dry-run", action="store_true", help="変更内容を表示するだけで書き込まない")
    sp.set_defaults(func=cmd_pull)

    a = p.parse_args(argv)
    return a.func(a)


if __name__ == "__main__":
    sys.exit(main())
