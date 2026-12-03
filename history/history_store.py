"""会話履歴アーカイブ: 各AIアプリの会話・タスク履歴を1つの SQLite に集めて検索できるようにする。

元の履歴ファイルは読むだけで一切書き換えない。
2回目以降は、変更のあった会話だけを取り込み直す。
取り込み元は hub.json の history_sources で決める (LM Studio は取り込まない)。

コマンドラインから:
    python history_store.py              取り込み (追加・変更分だけ)
    python history_store.py search 語    検索の確認
"""
from __future__ import annotations

import datetime
import importlib.util
import io
import json
import os
import platform
import re
import sqlite3
import sys
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
HUB = HERE.parent
if str(HUB) not in sys.path:
    sys.path.insert(0, str(HUB))
import paths as hub_paths  # noqa: E402

def _resolve_config_path() -> Path:
    raw = os.environ.get("AI_HISTORY_HUB_CONFIG", "").strip()
    if raw:
        return Path(hub_paths.expand_path(raw, base=HUB))
    return HUB / "hub.json"


def _resolve_db_path() -> Path:
    raw = os.environ.get("AI_HISTORY_HUB_DB", "").strip()
    if raw:
        return Path(hub_paths.expand_path(raw, base=HUB))
    return HERE / "history.db"


CONFIG = _resolve_config_path()
DB_PATH = _resolve_db_path()

TOOL_TEXT_LIMIT = 2000  # ツールの入出力は長いので、検索の手がかりになる先頭だけ残す

# アプリが自動で差し込む定型の文脈は、会話の中身ではないので取り除く
INJECTED = re.compile(
    r"<(environment_details|system-reminder|environment_context|user_instructions)>.*?</\1>",
    re.DOTALL,
)


@dataclass
class Conversation:
    source: str
    native_id: str
    path: str
    title: str = ""
    workspace: str = ""
    started_at: int = 0  # ミリ秒
    updated_at: int = 0
    messages: list = field(default_factory=list)  # (ts, role, kind, text)

    def add(self, ts, role, kind, text):
        text = INJECTED.sub("", text or "").strip()
        if not text:
            return
        if kind in ("tool_call", "tool_result") and len(text) > TOOL_TEXT_LIMIT:
            text = text[:TOOL_TEXT_LIMIT] + " …(省略)"
        self.messages.append((int(ts or 0), role, kind, text))

    def finish(self):
        stamps = [m[0] for m in self.messages if m[0]]
        self.started_at = self.started_at or min(stamps, default=0)
        self.updated_at = max(stamps, default=self.started_at)
        if not self.title:
            first = next((m[3] for m in self.messages if m[1] == "user" and m[2] == "text"), "")
            self.title = make_title(first)
        return self


def make_title(text):
    # 1行目だけだと「【」や箇条書きの記号で終わることがあるので、改行をつないで先頭を使う
    return " ".join((text or "").split())[:100] or "(無題)"


def iso_ms(s):
    if not s:
        return 0
    try:
        return int(datetime.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return 0


def signature(*paths):
    parts = []
    for p in paths:
        try:
            st = p.stat()
            parts.append(f"{st.st_mtime_ns}:{st.st_size}")
        except OSError:
            parts.append("-")
    return "|".join(parts)


def block_text(content):
    """文字列か、ブロックの配列からテキストだけを連結する。"""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    out = []
    for b in content:
        if isinstance(b, str):
            out.append(b)
        elif isinstance(b, dict):
            if isinstance(b.get("text"), str):
                out.append(b["text"])
            elif "content" in b:
                out.append(block_text(b["content"]))
    return "\n".join(x for x in out if x)


def call_text(name, args):
    if not isinstance(args, str):
        args = json.dumps(args, ensure_ascii=False)
    return f"{name} {args}"


def read_jsonl(path):
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                yield json.loads(line)
            except ValueError:
                continue


# ---------- 取り込み元ごとの読み方 ----------
# scan_* は (元のID, 変更検出用の署名, 読み込み関数) を返す。
# 署名が前回と同じ会話は読み込まない。

def scan_zoocode(root):
    for d in root.iterdir():
        api = d / "api_conversation_history.json"
        if api.exists():
            hist = d / "history_item.json"
            yield d.name, signature(api, hist), lambda d=d, api=api, hist=hist: load_zoocode(d, api, hist)


def load_zoocode(d, api, hist):
    c = Conversation("zoocode", d.name, str(d))
    try:
        h = json.loads(hist.read_text(encoding="utf-8-sig", errors="replace")) if hist.exists() else {}
    except ValueError:
        h = {}
    c.title = make_title(INJECTED.sub("", h["task"])) if h.get("task") else ""
    c.workspace = h.get("workspace", "")
    for m in json.loads(api.read_text(encoding="utf-8-sig", errors="replace")):
        ts, role, content = m.get("ts", 0), m.get("role", ""), m.get("content")
        if isinstance(content, str):
            c.add(ts, role, "text", content)
            continue
        for b in content or []:
            t = b.get("type")
            if t == "text":
                c.add(ts, role, "text", b.get("text"))
            elif t in ("reasoning", "thinking"):
                c.add(ts, role, "reasoning", b.get("text") or b.get("thinking"))
            elif t == "tool_use":
                c.add(ts, role, "tool_call", call_text(b.get("name", ""), b.get("input", {})))
            elif t == "tool_result":
                c.add(ts, "tool", "tool_result", block_text(b.get("content")))
    if not c.messages and h.get("ts"):
        c.started_at = int(h["ts"])
    return c.finish()


def scan_claude_code(root):
    # サブエージェントの記録 (<セッション>/subagents/) は親の会話に含まれるので対象外
    for f in root.glob("*/*.jsonl"):
        yield f.stem, signature(f), lambda f=f: load_claude_code(f)


def load_claude_code(f):
    c = Conversation("claude_code", f.stem, str(f))
    for d in read_jsonl(f):
        t = d.get("type")
        if t == "ai-title":
            c.title = d.get("aiTitle") or c.title
            continue
        if t not in ("user", "assistant") or d.get("isMeta"):
            continue
        c.workspace = c.workspace or d.get("cwd", "")
        ts, content = iso_ms(d.get("timestamp")), (d.get("message") or {}).get("content")
        if isinstance(content, str):
            c.add(ts, t, "text", content)
            continue
        for b in content or []:
            bt = b.get("type")
            if bt == "text":
                c.add(ts, t, "text", b.get("text"))
            elif bt == "thinking":
                c.add(ts, t, "reasoning", b.get("thinking"))
            elif bt == "tool_use":
                c.add(ts, t, "tool_call", call_text(b.get("name", ""), b.get("input", {})))
            elif bt == "tool_result":
                c.add(ts, "tool", "tool_result", block_text(b.get("content")))
    return c.finish()


def scan_codex(root):
    for f in root.rglob("rollout-*.jsonl"):
        yield f.stem.removeprefix("rollout-"), signature(f), lambda f=f: load_codex(f)


def load_codex(f):
    c = Conversation("codex", f.stem.removeprefix("rollout-"), str(f))
    for d in read_jsonl(f):
        ts, p = iso_ms(d.get("timestamp")), d.get("payload") or {}
        if d.get("type") == "session_meta":
            c.workspace = p.get("cwd", "")
            continue
        if d.get("type") != "response_item":
            continue
        pt = p.get("type")
        if pt == "message" and p.get("role") in ("user", "assistant"):
            c.add(ts, p["role"], "text", block_text(p.get("content")))
        elif pt == "reasoning":
            c.add(ts, "assistant", "reasoning", block_text(p.get("summary")))
        elif pt in ("function_call", "custom_tool_call"):
            c.add(ts, "assistant", "tool_call", call_text(p.get("name", ""), p.get("arguments") or p.get("input", "")))
        elif pt in ("function_call_output", "custom_tool_call_output"):
            out = p.get("output")
            c.add(ts, "tool", "tool_result", out if isinstance(out, str) else json.dumps(out, ensure_ascii=False))
    return c.finish()


def scan_strata(root):
    for f in root.glob("*/*/session.v4.jsonl.zstd"):
        yield f.parent.name, signature(f), lambda f=f: load_strata(f)


def load_strata(f):
    import zstandard

    raw = zstandard.ZstdDecompressor().stream_reader(io.BytesIO(f.read_bytes())).read()
    c = Conversation("strata", f.parent.name, str(f))
    for line in raw.decode("utf-8", errors="replace").splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        t, data, ts = d.get("type"), d.get("data") or {}, d.get("time", 0)
        if t == "session":
            c.workspace, c.started_at = d.get("cwd", ""), d.get("createdAt", 0)
        elif t == "session/title":
            c.title = data.get("title") or c.title
        elif t == "user/message":
            text = block_text(data.get("content"))
            # Strata が毎ターン差し込む実行環境の説明は会話の中身ではない
            if not text.startswith("Current runtime context"):
                c.add(ts, "user", "text", text)
        elif t == "assistant/message":
            for b in (data.get("message") or {}).get("content") or []:
                kind = {"reasoning": "reasoning", "text": "text"}.get(b.get("type"))
                if kind:
                    c.add(ts, "assistant", kind, b.get("text"))
        elif t == "tool/call":
            c.add(ts, "assistant", "tool_call", call_text(data.get("name", ""), data.get("arguments", "")))
        elif t == "tool/result":
            c.add(ts, "tool", "tool_result", block_text((data.get("message") or {}).get("content")))
    return c.finish()


def scan_agentchattr(root):
    """agentchattr（複数の AI が参加するチャット部屋）。チャンネル×日付を1つの会話として取り込む。

    root は agentchattr の data フォルダ（agentchattr_log.jsonl と registry.json がある）。
    ログは1ファイルなので、ここで一度だけ読んで、会話ごとに分けてから渡す。
    """
    log = root / "agentchattr_log.jsonl"
    if not log.exists():
        return
    agents = set()
    reg = root / "registry.json"
    if reg.exists():
        try:
            for inst in json.loads(reg.read_text(encoding="utf-8")).get("instances", {}).values():
                agents.update({inst.get("name", ""), inst.get("base", "")})
        except ValueError:
            pass
    groups = {}
    for m in read_jsonl(log):
        # 入退室などの通知は会話の中身ではない
        if m.get("type") in ("join", "leave") or m.get("sender") == "system":
            continue
        ts = int(float(m.get("timestamp") or 0) * 1000)
        day = datetime.datetime.fromtimestamp(ts / 1000).strftime("%Y-%m-%d") if ts else "unknown"
        groups.setdefault((m.get("channel") or "general", day), []).append(m)
    for (channel, day), msgs in groups.items():
        sig = f"{len(msgs)}:{msgs[-1].get('id')}"
        yield f"{channel}:{day}", sig, lambda channel=channel, day=day, msgs=msgs: load_agentchattr(log, channel, day, msgs, agents)


def load_agentchattr(log, channel, day, msgs, agents):
    c = Conversation("agentchattr", f"{channel}:{day}", str(log))
    c.workspace = f"agentchattr #{channel}"
    for m in msgs:
        sender = m.get("sender", "?")
        # claude-2 のような2人目以降の名前も、元の名前で AI と判定する
        is_agent = sender in agents or re.sub(r"-\d+$", "", sender) in agents
        label = "[要約] " if m.get("type") == "summary" else ""
        c.add(int(float(m.get("timestamp") or 0) * 1000), "assistant" if is_agent else "user",
              "text", f"{sender}: {label}{m.get('text', '')}")
    first = next((m[3] for m in c.messages if m[1] == "user"), "")
    c.title = f"#{channel} {day} {make_title(first)}"[:100]
    return c.finish()


AGY_USER_REQ = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
AGY_META_BLOCKS = re.compile(
    r"<(ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE)>.*?</\1>",
    re.DOTALL,
)
AGY_TIMESTAMPS = re.compile(r"^(?:(?:Created|Completed) At: [^\n]+\n)+")


def _agy_uri_to_path(uri):
    if not isinstance(uri, str):
        return ""
    if uri.startswith("file:///"):
        p = urllib.parse.unquote(uri[len("file:///"):])
        # Windows ドライブレター付き URI (file:///R:/... や file:///c%3A/...) だけバックスラッシュ化
        if re.match(r"^[A-Za-z]:[/\\]", p):
            return p.replace("/", "\\")
        # macOS / Linux の POSIX URI (file:///Users/...) は先頭スラッシュを維持
        return "/" + p.lstrip("/")
    return uri


def _agy_load_summaries(root):
    """conversation_summaries.db からタイトル・作業フォルダ・親会話IDを読み取り専用で取得する。"""
    db = root / "conversation_summaries.db"
    if not db.exists():
        return {}
    meta = {}
    try:
        con = sqlite3.connect(hub_paths.sqlite_ro_uri(db), uri=True, timeout=2)
        try:
            rows = con.execute(
                "SELECT conversation_id, title, workspace_uris, parent_conversation_id "
                "FROM conversation_summaries"
            ).fetchall()
        finally:
            con.close()
        for cid, title, ws_json, parent_id in rows:
            ws = ""
            if ws_json:
                try:
                    uris = json.loads(ws_json)
                    if isinstance(uris, list):
                        ws = ", ".join(filter(None, (_agy_uri_to_path(u) for u in uris)))
                except ValueError:
                    ws = str(ws_json)
            meta[cid] = {
                "title": title or "",
                "workspace": ws,
                "parent_conversation_id": parent_id or "",
            }
    except Exception:
        return {}
    return meta


def _agy_extract_user_text(raw, full_path=None, step_index=None):
    m = AGY_USER_REQ.search(raw)
    if m:
        return m.group(1).strip()
    if full_path and full_path.exists() and step_index is not None:
        for row in read_jsonl(full_path):
            if row.get("step_index") == step_index:
                m2 = AGY_USER_REQ.search(row.get("content") or "")
                if m2:
                    return m2.group(1).strip()
                break
    cleaned = AGY_META_BLOCKS.sub("", raw)
    cleaned = cleaned.replace("<USER_REQUEST>", "").replace("</USER_REQUEST>", "")
    return cleaned.strip()


def scan_antigravity(root):
    """Antigravity CLI (agy)。brain/<id>/.system_generated/logs/transcript.jsonl を読み取り専用で取り込む。"""
    brain = root / "brain" if (root / "brain").is_dir() else root
    if not brain.is_dir():
        return
    summaries = _agy_load_summaries(root)
    for d in brain.iterdir():
        if not d.is_dir():
            continue
        meta = summaries.get(d.name, {})
        # サブエージェント会話は親の会話に含まれるので対象外
        if meta.get("parent_conversation_id"):
            continue
        transcript = d / ".system_generated" / "logs" / "transcript.jsonl"
        if not transcript.exists():
            continue
        sig = f"{signature(transcript)}|{meta.get('title', '')}|{meta.get('workspace', '')}"
        yield d.name, sig, lambda cid=d.name, tf=transcript, m=meta: load_antigravity(cid, tf, m)


def load_antigravity(conv_id, transcript, meta):
    c = Conversation("antigravity", conv_id, str(transcript))
    c.title = meta.get("title") or ""
    c.workspace = meta.get("workspace") or ""
    full_path = transcript.with_name("transcript_full.jsonl")
    for d in read_jsonl(transcript):
        ts = iso_ms(d.get("created_at"))
        t = d.get("type")
        if t == "USER_INPUT":
            if d.get("source") == "SYSTEM":
                continue
            raw = d.get("content") or ""
            truncated = "content" in (d.get("truncated_fields") or [])
            text = _agy_extract_user_text(raw, full_path if truncated else None, d.get("step_index"))
            c.add(ts, "user", "text", text)
        elif t == "PLANNER_RESPONSE":
            if d.get("thinking"):
                c.add(ts, "assistant", "reasoning", d.get("thinking"))
            if d.get("content"):
                c.add(ts, "assistant", "text", d.get("content"))
            for tc in d.get("tool_calls") or []:
                if isinstance(tc, dict):
                    c.add(ts, "assistant", "tool_call", call_text(tc.get("name", ""), tc.get("args", {})))
        elif t == "GENERIC":
            content = AGY_TIMESTAMPS.sub("", d.get("content") or "").strip()
            if content:
                c.add(ts, "tool", "tool_result", content)
    return c.finish()


SCANNERS = {
    "zoocode": scan_zoocode,
    "claude_code": scan_claude_code,
    "codex": scan_codex,
    "strata": scan_strata,
    "agentchattr": scan_agentchattr,
    "antigravity": scan_antigravity,
}


# ---------- データベース ----------

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations(
  id TEXT PRIMARY KEY, source TEXT, native_id TEXT, title TEXT, workspace TEXT,
  started_at INTEGER, updated_at INTEGER, path TEXT, message_count INTEGER, signature TEXT);
CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY, conv_id TEXT, seq INTEGER, ts INTEGER, role TEXT, kind TEXT, text TEXT);
CREATE INDEX IF NOT EXISTS messages_conv ON messages(conv_id, seq);
"""

# trigram トークナイザは SQLite 3.34 以降でしか作れない。
# 古い同梱 SQLite (macOS の system python など) では作らず、検索側を LIKE に逃がす。
SCHEMA_FTS = """
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
  text, content='messages', content_rowid='id', tokenize='trigram');
CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
  INSERT INTO messages_fts(rowid, text) VALUES (new.id, new.text);
END;
CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
  INSERT INTO messages_fts(messages_fts, rowid, text) VALUES ('delete', old.id, old.text);
END;
"""

_HAS_TRIGRAM = None


def has_trigram():
    """trigram が使えるか (結果は1回だけ調べる)。"""
    global _HAS_TRIGRAM
    if _HAS_TRIGRAM is None:
        tmp = sqlite3.connect(":memory:")
        try:
            tmp.execute("CREATE VIRTUAL TABLE t USING fts5(x, tokenize='trigram')")
            _HAS_TRIGRAM = True
        except sqlite3.OperationalError:
            _HAS_TRIGRAM = False
        finally:
            tmp.close()
    return _HAS_TRIGRAM


def connect():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    if has_trigram():
        con.executescript(SCHEMA_FTS)
    return con


def store(con, c, sig):
    cid = f"{c.source}:{c.native_id}"
    con.execute("DELETE FROM messages WHERE conv_id = ?", (cid,))
    con.execute(
        "INSERT OR REPLACE INTO conversations VALUES (?,?,?,?,?,?,?,?,?,?)",
        (cid, c.source, c.native_id, c.title, c.workspace, c.started_at, c.updated_at,
         c.path, len(c.messages), sig),
    )
    con.executemany(
        "INSERT INTO messages(conv_id, seq, ts, role, kind, text) VALUES (?,?,?,?,?,?)",
        [(cid, i, *m) for i, m in enumerate(c.messages)],
    )


# 追加の Python パッケージが必要な取り込み元 (無い場合はそのソースだけスキップする)
NEEDS_MODULE = {"strata": "zstandard"}


def load_sources():
    if not CONFIG.exists():
        return {}
    cfg = json.loads(CONFIG.read_text(encoding="utf-8-sig"))
    return {k: v for k, v in cfg.get("history_sources", {}).items() if isinstance(v, dict)}


def has_fts_table(con):
    """開いている SQLite DB に messages_fts テーブルが存在するかを返す。"""
    return bool(
        con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='messages_fts'").fetchone()
    )


def expand_source_path(s):
    """hub.json の取り込み元エントリを現在の OS に合わせて解決する。"""
    return hub_paths.resolve_entry_path(s, base=HUB)


def sync(log=print):
    """追加・変更された会話だけを取り込む。元のファイルが消えた会話はアーカイブに残す。"""
    con = connect()
    try:
        known = dict(con.execute("SELECT id, signature FROM conversations"))
        summary = []
        for name, s in load_sources().items():
            if not s.get("enabled", True) or name not in SCANNERS:
                continue
            if name in NEEDS_MODULE:
                mod = NEEDS_MODULE[name]
                if importlib.util.find_spec(mod) is None:
                    summary.append(f"{name}: 必須モジュール {mod} が未インストールのためスキップ")
                    continue
            raw_root = expand_source_path(s)
            if not raw_root:
                summary.append(f"{name}: 取り込み元パスが未設定のためスキップ")
                continue
            root = Path(raw_root)
            if not root.exists():
                summary.append(f"{name}: 取り込み元が見つからない ({root})")
                continue
            added = updated = failed = 0
            try:
                for native_id, sig, loader in SCANNERS[name](root):
                    cid = f"{name}:{native_id}"
                    if known.get(cid) == sig:
                        continue
                    try:
                        c = loader()
                    except Exception as ex:  # 書き込み途中のファイルなどは次回に回す
                        failed += 1
                        log(f"  {cid}: 読めないため見送り ({ex})")
                        continue
                    store(con, c, sig)
                    if cid in known:
                        updated += 1
                    else:
                        added += 1
                    if (added + updated) % 200 == 0:
                        con.commit()
            except Exception as ex:  # 1つの取り込み元の失敗で全体を止めない
                summary.append(f"{name}: 読み取りに失敗 ({type(ex).__name__}: {ex})")
                continue
            con.commit()
            total = con.execute("SELECT COUNT(*) FROM conversations WHERE source = ?", (name,)).fetchone()[0]
            summary.append(f"{name}: 追加 {added} / 更新 {updated} / 見送り {failed} (合計 {total} 件)")
        return summary
    finally:
        con.close()


# ---------- 検索・閲覧 ----------

def fmt_time(ms):
    if not ms:
        return "----"
    try:
        return datetime.datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M")
    except (OSError, ValueError, OverflowError):
        return "----"


def escape_like(s: str) -> str:
    """SQLite LIKE 用のワイルドカード (%, _, \\) をエスケープする。"""
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def snippet(text, terms, width=160):
    low = text.lower()
    pos = min((p for p in (low.find(t.lower()) for t in terms) if p >= 0), default=0)
    start = max(0, pos - width // 3)
    piece = text[start:start + width].replace("\n", " ")
    return ("…" if start else "") + piece + ("…" if start + width < len(text) else "")


def fts_sql(terms, con=None):
    """検索語から使うべき SQL を選ぶ。FTS テーブルや trigram が無い環境は常に LIKE。"""
    use_fts = has_fts_table(con) if con is not None else has_trigram()
    if terms and all(len(t) >= 3 for t in terms) and use_fts:
        # trigram の全文検索は3文字以上の語にだけ使える
        sql = ("SELECT m.conv_id, m.ts, m.kind, m.text FROM messages_fts f "
               "JOIN messages m ON m.id = f.rowid WHERE messages_fts MATCH ?")
        params = [" AND ".join('"' + t.replace('"', '""') + '"' for t in terms)]
    else:
        sql = "SELECT m.conv_id, m.ts, m.kind, m.text FROM messages m WHERE " + " AND ".join(
            "m.text LIKE ? ESCAPE '\\'" for _ in terms)
        params = [f"%{escape_like(t)}%" for t in terms]
    return sql, params


def search(query, source=None, include_tools=True, limit=20):
    terms = [t for t in (query or "").replace("\x00", "").split() if t]
    if not terms:
        return []
    con = connect()
    try:
        sql, params = fts_sql(terms, con=con)
        if source:
            sql += " AND m.conv_id LIKE ?"
            params.append(f"{source}:%")
        if not include_tools:
            sql += " AND m.kind NOT IN ('tool_call', 'tool_result')"
        sql += " ORDER BY m.ts DESC"

        hits = {}
        for conv_id, ts, kind, text in con.execute(sql, params):
            h = hits.setdefault(conv_id, {"count": 0, "ts": ts, "kind": kind, "snippet": snippet(text, terms)})
            h["count"] += 1
            if len(hits) > limit:
                break
        results = []
        for conv_id, h in list(hits.items())[:limit]:
            row = con.execute("SELECT title, workspace, updated_at FROM conversations WHERE id = ?",
                              (conv_id,)).fetchone()
            title, workspace, updated = row or ("", "", 0)
            results.append({"id": conv_id, "title": title, "workspace": workspace,
                            "updated": fmt_time(updated), "hit_time": fmt_time(h["ts"]),
                            "hits": h["count"], "kind": h["kind"], "snippet": h["snippet"]})
        return results
    finally:
        con.close()


def list_conversations(source=None, keyword=None, limit=30):
    con = connect()
    try:
        sql, params = "SELECT id, title, workspace, updated_at, message_count FROM conversations WHERE 1=1", []
        if source:
            sql += " AND source = ?"
            params.append(source)
        if keyword:
            kw = f"%{escape_like(keyword.replace(chr(0), ''))}%"
            sql += " AND (title LIKE ? ESCAPE '\\' OR workspace LIKE ? ESCAPE '\\')"
            params += [kw, kw]
        sql += " ORDER BY updated_at DESC LIMIT ?"
        params.append(limit)
        return [{"id": r[0], "title": r[1], "workspace": r[2], "updated": fmt_time(r[3]), "messages": r[4]}
                for r in con.execute(sql, params)]
    finally:
        con.close()


def read_conversation(conv_id, offset=0, limit=40, include_tools=False):
    con = connect()
    try:
        head = con.execute("SELECT title, workspace, started_at, updated_at, path, message_count "
                           "FROM conversations WHERE id = ?", (conv_id,)).fetchone()
        if not head:
            return None
        sql = "SELECT seq, ts, role, kind, text FROM messages WHERE conv_id = ?"
        if not include_tools:
            sql += " AND kind NOT IN ('tool_call', 'tool_result')"
        sql += " ORDER BY seq LIMIT ? OFFSET ?"
        msgs = [{"seq": r[0], "time": fmt_time(r[1]), "role": r[2], "kind": r[3], "text": r[4]}
                for r in con.execute(sql, (conv_id, limit, offset))]
        title, workspace, started, updated, path, count = head
        return {"id": conv_id, "title": title, "workspace": workspace, "started": fmt_time(started),
                "updated": fmt_time(updated), "path": path, "message_count": count, "messages": msgs}
    finally:
        con.close()


if __name__ == "__main__":
    hub_paths.ensure_utf8_stdio()
    if len(sys.argv) > 2 and sys.argv[1] == "search":
        for r in search(" ".join(sys.argv[2:])):
            print(f"[{r['hit_time']}] {r['id']}  {r['title']}\n    {r['snippet']}")
    else:
        for line in sync():
            print(line)
