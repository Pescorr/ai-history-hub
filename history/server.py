"""
history-archive MCP サーバー

各AIアプリ (Zoocode / Strata / Claude Code / Codex / agentchattr / Antigravity CLI) の会話・タスク履歴を集めた
アーカイブ (history.db) を、どの AI からでも検索・閲覧できるようにする。
元の履歴ファイルは読むだけで書き換えない。

stdio トランスポートで動作。
"""
from __future__ import annotations

import sys
from pathlib import Path

_PROJECT_ROOT = str(Path(__file__).parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

# Windows 向け stdio の UTF-8 化（文字化け対策）
if sys.platform == "win32":
    try:
        sys.stdin.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except Exception:
        pass

from mcp.server.fastmcp import FastMCP

import history_store

mcp = FastMCP("history-archive")


@mcp.tool()
def search_history(query: str, source: str = "", include_tools: bool = True, limit: int = 20) -> str:
    """過去の会話・タスク履歴を全文検索する。

    query: 空白区切りの語 (すべてを含む発言を探す)。
    source: zoocode / strata / claude_code / codex / agentchattr / antigravity のどれかで絞り込む (空なら全部)。
        agentchattr は複数の AI が参加するチャット部屋の会話 (チャンネル×日付で1件)。
    include_tools: ツールの呼び出しや結果 (ファイルの中身など) も検索対象にするか。
    結果の id を read_conversation に渡すと会話の中身を読める。
    """
    results = history_store.search(query, source or None, include_tools, limit)
    if not results:
        return f"「{query}」に一致する履歴はありません。"
    lines = [f"「{query}」: {len(results)} 件の会話"]
    for r in results:
        lines.append(f"- {r['id']}  [{r['hit_time']}] {r['title']}  (一致 {r['hits']} 件"
                     f"{', ' + r['workspace'] if r['workspace'] else ''})\n  {r['snippet']}")
    return "\n".join(lines)


@mcp.tool()
def list_conversations(source: str = "", keyword: str = "", limit: int = 30) -> str:
    """会話・タスクの一覧を新しい順に返す。keyword はタイトルと作業フォルダに対する部分一致。"""
    rows = history_store.list_conversations(source or None, keyword or None, limit)
    if not rows:
        return "該当する会話はありません。"
    return "\n".join(f"- {r['id']}  [{r['updated']}] {r['title']}  ({r['messages']} 件"
                     f"{', ' + r['workspace'] if r['workspace'] else ''})" for r in rows)


@mcp.tool()
def read_conversation(conversation_id: str, offset: int = 0, limit: int = 40,
                      include_tools: bool = False) -> str:
    """会話の中身を順番に読む。長い会話は offset をずらして続きを読む。"""
    c = history_store.read_conversation(conversation_id, offset, limit, include_tools)
    if not c:
        return f"{conversation_id} は見つかりません。"
    lines = [f"# {c['title']}", f"id: {c['id']} / 作業フォルダ: {c['workspace'] or '-'}",
             f"期間: {c['started']} 〜 {c['updated']} / 全 {c['message_count']} 件", ""]
    for m in c["messages"]:
        label = m["role"] if m["kind"] == "text" else f"{m['role']}:{m['kind']}"
        lines.append(f"[{m['seq']}] {m['time']} {label}\n{m['text']}\n")
    if len(c["messages"]) == limit:
        lines.append(f"(続きは offset={c['messages'][-1]['seq'] + 1} 付近から)")
    return "\n".join(lines)


@mcp.tool()
def sync_history() -> str:
    """各アプリの履歴から、追加・変更された会話をアーカイブに取り込む。"""
    return "\n".join(history_store.sync(log=lambda _: None))


if __name__ == "__main__":
    mcp.run()
