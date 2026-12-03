"""ハブの閲覧GUI用のローカルサーバー (Windows / macOS / Linux 対応)。

会話履歴アーカイブ (history/history.db) と、ハブの設定 (hub.json / Zoocode の MCP 設定 / 全体ルール) を
読み取り専用で返し、gui/index.html を配信する。

閲覧だけのときはアーカイブへ書き込まない。ただし「履歴取込 (SYNC)」ボタンで POST /api/sync
(X-Hub-Action: sync ヘッダ必須) を叩いたときだけ、history_store.sync() を呼んで history.db へ
追加・更新を書く (取り込み元の履歴ファイルは読むだけ)。

    python server.py            起動してブラウザで開く
    python server.py --port N   ポートを指定 (既定 8765、使用中なら次の番号)
    python server.py --no-open  ブラウザを開かない
    python server.py --no-sync  履歴取込ボタンを無効化 (完全に読み取り専用にする)
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import sqlite3
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

sys.dont_write_bytecode = True  # 閲覧専用なので __pycache__ も作らない

HERE = Path(__file__).resolve().parent
HUB = HERE.parent
for _p in (str(HUB), str(HUB / "history")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import history_store  # noqa: E402
import paths as hub_paths  # noqa: E402
from history_store import CONFIG, DB_PATH, escape_like, fmt_time, has_fts_table, snippet  # noqa: E402

SYNC_ENABLED = True           # --no-sync で False
SYNC_LOCK = threading.Lock()  # 取り込みの同時実行を防ぐ
SYNC_STATE = {"running": False, "last": None, "seconds": None, "lines": [], "error": None}

INDEX = HERE / "index.html"


def ro_connect():
    # 閲覧の接続は mode=ro で開くので、誤ってもアーカイブには書き込めない
    if not DB_PATH.exists():
        raise sqlite3.OperationalError(f"アーカイブが見つからない: {DB_PATH}")
    return sqlite3.connect(hub_paths.sqlite_ro_uri(DB_PATH), uri=True, check_same_thread=False)


def run_sync():
    """history_store.sync() を呼び、(status_code, ok, lines, error) を返す。"""
    global SYNC_STATE
    if not SYNC_ENABLED:
        msg = "このサーバーは --no-sync のため履歴取込は無効です"
        return 403, False, [msg], msg
    if not SYNC_LOCK.acquire(blocking=False):
        msg = "ただいま別の履歴取込を実行中です"
        return 409, False, [msg], msg
    SYNC_STATE = {**SYNC_STATE, "running": True, "error": None}
    lines: list[str] = []
    t0 = time.time()
    ok = True
    status = 200
    err_msg = None
    try:
        for line in history_store.sync(log=lambda msg="": lines.append(str(msg))):
            lines.append(str(line))
    except Exception as ex:  # 取り込みの失敗は画面に出す
        ok = False
        status = 500
        err_msg = f"{type(ex).__name__}: {ex}"
        lines.append(err_msg)
    finally:
        secs = round(time.time() - t0, 1)
        SYNC_STATE = {
            "running": False,
            "last": fmt_time(int(time.time() * 1000)),
            "seconds": secs,
            "lines": list(lines),
            "error": err_msg,
        }
        SYNC_LOCK.release()
    return status, ok, lines, err_msg


def load_config():
    if not CONFIG.exists():
        return {}
    return json.loads(CONFIG.read_text(encoding="utf-8-sig"))


def mtime(p):
    if not p:
        return None
    try:
        return fmt_time(int(os.stat(p).st_mtime * 1000))
    except OSError:
        return None


# ---------- 履歴 ----------

def overview():
    if not DB_PATH.exists():
        return {"sources": [], "conversations": 0, "messages": 0, "db_exists": False}
    con = ro_connect()
    try:
        rows = con.execute(
            "SELECT source, COUNT(*), SUM(message_count), MAX(updated_at) "
            "FROM conversations GROUP BY source ORDER BY COUNT(*) DESC"
        ).fetchall()
    finally:
        con.close()
    return {
        "sources": [
            {"source": s, "conversations": n, "messages": m or 0, "updated": fmt_time(u or 0)}
            for s, n, m, u in rows
        ],
        "conversations": sum(r[1] for r in rows),
        "messages": sum(r[2] or 0 for r in rows),
        "db_exists": True,
    }


def list_conversations(source=None, keyword=None, offset=0, limit=50):
    if not DB_PATH.exists():
        return []
    con = ro_connect()
    try:
        sql, params = (
            "SELECT id, source, title, workspace, started_at, updated_at, message_count "
            "FROM conversations WHERE 1=1"
        ), []
        if source:
            sql += " AND source = ?"
            params.append(source)
        if keyword:
            kw = f"%{escape_like(keyword.replace(chr(0), ''))}%"
            sql += " AND (title LIKE ? ESCAPE '\\' OR workspace LIKE ? ESCAPE '\\')"
            params += [kw, kw]
        sql += " ORDER BY updated_at DESC LIMIT ? OFFSET ?"
        params += [limit, offset]
        return [
            {
                "id": r[0],
                "source": r[1],
                "title": r[2],
                "workspace": r[3],
                "started": fmt_time(r[4] or 0),
                "updated": fmt_time(r[5] or 0),
                "messages": r[6],
            }
            for r in con.execute(sql, params)
        ]
    finally:
        con.close()


def search(query, source=None, limit=40):
    """history_store.search と同じ探し方で、ヒットした位置 (seq) も返す。
    SQLite の trigram / messages_fts が無い環境では自動で LIKE にフォールバックする。"""
    terms = [t for t in (query or "").replace("\x00", "").split() if t]
    if not terms or not DB_PATH.exists():
        return []
    con = ro_connect()
    try:
        if all(len(t) >= 3 for t in terms) and has_fts_table(con):
            # trigram の全文検索は3文字以上の語かつ messages_fts がある DB でのみ使う
            sql = (
                "SELECT m.conv_id, m.seq, m.ts, m.kind, m.text FROM messages_fts f "
                "JOIN messages m ON m.id = f.rowid WHERE messages_fts MATCH ?"
            )
            params = [" AND ".join('"' + t.replace('"', '""') + '"' for t in terms)]
        else:
            sql = "SELECT m.conv_id, m.seq, m.ts, m.kind, m.text FROM messages m WHERE " + " AND ".join(
                "m.text LIKE ? ESCAPE '\\'" for _ in terms
            )
            params = [f"%{escape_like(t)}%" for t in terms]
        if source:
            sql += " AND m.conv_id LIKE ?"
            params.append(f"{source}:%")
        sql += " ORDER BY m.ts DESC"
        hits = {}
        for conv_id, seq, ts, kind, text in con.execute(sql, params):
            h = hits.setdefault(
                conv_id,
                {"count": 0, "seq": seq, "ts": ts, "kind": kind, "snippet": snippet(text, terms)},
            )
            h["count"] += 1
            if len(hits) > limit:
                break
        results = []
        for conv_id, h in list(hits.items())[:limit]:
            row = con.execute(
                "SELECT source, title, workspace, updated_at, message_count FROM conversations WHERE id = ?",
                (conv_id,),
            ).fetchone() or ("", "", "", 0, 0)
            results.append(
                {
                    "id": conv_id,
                    "source": row[0],
                    "title": row[1],
                    "workspace": row[2],
                    "updated": fmt_time(row[3] or 0),
                    "messages": row[4],
                    "hit_seq": h["seq"],
                    "hit_time": fmt_time(h["ts"] or 0),
                    "hits": h["count"],
                    "kind": h["kind"],
                    "snippet": h["snippet"],
                }
            )
        return results
    finally:
        con.close()


def read_conversation(conv_id, offset=0, limit=300):
    if not DB_PATH.exists():
        return None
    con = ro_connect()
    try:
        head = con.execute(
            "SELECT source, title, workspace, started_at, updated_at, path, message_count "
            "FROM conversations WHERE id = ?",
            (conv_id,),
        ).fetchone()
        if not head:
            return None
        msgs = [
            {"seq": r[0], "ts": r[1] or 0, "time": fmt_time(r[1] or 0), "role": r[2], "kind": r[3], "text": r[4]}
            for r in con.execute(
                "SELECT seq, ts, role, kind, text FROM messages WHERE conv_id = ? "
                "AND seq >= ? ORDER BY seq LIMIT ?",
                (conv_id, offset, limit),
            )
        ]
        source, title, workspace, started, updated, path, count = head
        return {
            "id": conv_id,
            "source": source,
            "title": title,
            "workspace": workspace,
            "started_ts": started or 0,
            "started": fmt_time(started or 0),
            "updated": fmt_time(updated or 0),
            "path": path,
            "message_count": count,
            "offset": offset,
            "messages": msgs,
        }
    finally:
        con.close()


# ---------- 設定 ----------

def config_view():
    cfg = load_config()
    src = cfg.get("source") if isinstance(cfg.get("source"), dict) else {}
    mcp_path = hub_paths.resolve_source_field(src, "mcp", base=HUB)
    rules_dir = hub_paths.resolve_source_field(src, "rules_dir", base=HUB)
    servers = []
    if mcp_path:
        try:
            data = json.loads(Path(mcp_path).read_text(encoding="utf-8-sig"))
            for name, s in (data.get("mcpServers") or {}).items():
                # env の値は API キーなどが入りうるので、キー名だけを返す
                servers.append(
                    {
                        "name": name,
                        "type": s.get("type") or ("url" if s.get("url") else "stdio"),
                        "command": s.get("command") or s.get("url") or "",
                        "args": s.get("args") or [],
                        "disabled": bool(s.get("disabled")),
                        "always_allow": len(s.get("alwaysAllow") or []),
                        "disabled_tools": len(s.get("disabledTools") or []),
                        "env_keys": sorted((s.get("env") or {}).keys()),
                        "timeout": s.get("timeout"),
                    }
                )
        except (OSError, ValueError) as ex:
            servers = {"error": str(ex)}

    rules = []
    if rules_dir and os.path.isdir(rules_dir):
        for p in sorted(glob.glob(os.path.join(rules_dir, "*.md"))):
            try:
                text = Path(p).read_text(encoding="utf-8-sig")
            except OSError:
                text = ""
            rules.append(
                {
                    "name": os.path.basename(p),
                    "size": len(text.encode("utf-8")),
                    "updated": mtime(p),
                    "text": text,
                }
            )

    def targets(section):
        out = []
        for name, t in (cfg.get(section) or {}).items():
            if not isinstance(t, dict):
                continue
            p = hub_paths.resolve_entry_path(t, base=HUB)
            out.append(
                {
                    "name": name,
                    "enabled": bool(t.get("enabled", True)),
                    "kind": t.get("kind", ""),
                    "path": p or t.get("path", ""),
                    "exists": bool(p) and os.path.exists(p),
                    "updated": mtime(p),
                    "comment": t.get("_comment", ""),
                    "exclude": t.get("exclude"),
                }
            )
        return out

    preview = HUB / "_preview"
    return {
        "os": hub_paths.os_key(),
        "mcp_source": mcp_path or src.get("mcp"),
        "mcp_source_updated": mtime(mcp_path),
        "rules_dir": rules_dir or src.get("rules_dir"),
        "servers": servers,
        "rules": rules,
        "mcp_targets": targets("mcp_targets"),
        "rules_targets": targets("rules_targets"),
        "history_sources": targets("history_sources"),
        "preview_files": sorted(p.name for p in preview.iterdir()) if preview.is_dir() else [],
    }


def _is_local_origin(origin: str) -> bool:
    if not origin:
        return True
    parsed = urlparse(origin)
    return parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost")


def can_open_browser() -> bool:
    """Linux のヘッドレス (GUI なし) 環境で webbrowser.open が暴発するのを防ぐ。"""
    if sys.platform.startswith("linux"):
        return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    return True


# ---------- HTTP ----------

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[-1] for k, v in parse_qs(u.query).items()}
        num = lambda k, d: max(0, int(q.get(k, d))) if str(q.get(k, d)).isdigit() else d  # noqa: E731
        try:
            if u.path in ("/", "/index.html"):
                return self.send(200, INDEX.read_bytes(), "text/html; charset=utf-8")
            if u.path == "/api/overview":
                return self.send(200, overview())
            if u.path == "/api/conversations":
                return self.send(
                    200,
                    list_conversations(
                        q.get("source") or None,
                        q.get("keyword") or None,
                        num("offset", 0),
                        min(num("limit", 50), 200),
                    ),
                )
            if u.path == "/api/search":
                return self.send(200, search(q.get("q", ""), q.get("source") or None))
            if u.path.startswith("/api/conversation/"):
                c = read_conversation(
                    unquote(u.path[len("/api/conversation/"):]),
                    num("offset", 0),
                    min(num("limit", 300), 1000),
                )
                return self.send(200, c) if c else self.send(404, {"error": "not found"})
            if u.path == "/api/config":
                return self.send(200, config_view())
            if u.path == "/api/sync/status":
                state = SYNC_STATE
                return self.send(
                    200,
                    {
                        "enabled": SYNC_ENABLED,
                        "running": state["running"],
                        "last": state["last"],
                        "seconds": state["seconds"],
                        "lines": state["lines"],
                        "error": state["error"],
                    },
                )
            self.send(404, {"error": "not found"})
        except Exception as ex:  # 画面側にエラー内容を出す
            self.send(500, {"error": f"{type(ex).__name__}: {ex}"})

    def do_POST(self):
        u = urlparse(self.path)
        try:
            if u.path == "/api/sync":
                # 別オリジンの単純 POST による誤爆を防ぐ (CORS プリフライト必須ヘッダ + Origin 確認)
                if self.headers.get("X-Hub-Action", "").strip().lower() != "sync":
                    return self.send(403, {"ok": False, "error": "X-Hub-Action: sync ヘッダが必要です"})
                origin = self.headers.get("Origin", "").strip()
                if not _is_local_origin(origin):
                    return self.send(403, {"ok": False, "error": f"許可されていない Origin です: {origin}"})
                # 取り込み完了まで待って結果を返す
                status, ok, lines, err = run_sync()
                state = SYNC_STATE
                return self.send(
                    status,
                    {
                        "ok": ok,
                        "lines": lines,
                        "log": "\n".join(lines),
                        "seconds": state["seconds"],
                        "last": state["last"],
                        "error": err,
                    },
                )
            self.send(404, {"error": "not found"})
        except Exception as ex:
            self.send(500, {"error": f"{type(ex).__name__}: {ex}"})


def main():
    global SYNC_ENABLED
    hub_paths.ensure_utf8_stdio()
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-open", action="store_true")
    ap.add_argument("--no-sync", action="store_true", help="履歴取込ボタンを無効化して読み取り専用にする")
    a = ap.parse_args()
    SYNC_ENABLED = not a.no_sync
    if not DB_PATH.exists():
        print(f"アーカイブはまだ未作成です ({DB_PATH})。画面右上の SYNC ボタンで取り込めます。")
    for port in range(a.port, a.port + 20):
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
            break
        except OSError:
            continue
    else:
        sys.exit("空いているポートが見つかりません")
    url = f"http://127.0.0.1:{port}/"
    print(f"ハブGUI: {url}  (止めるときはこの画面で Ctrl+C)")
    if not a.no_open:
        if can_open_browser():
            try:
                webbrowser.open(url)
            except Exception as ex:
                print(f"ブラウザを自動で開けませんでした ({ex})。上の URL を手で開いてください。")
        else:
            print("GUI 環境 (DISPLAY / WAYLAND_DISPLAY) が無いためブラウザ自動起動をスキップしました。")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
