# AI History Hub

[English](README.md) | **日本語**

ローカルで動作する複数 AI ツール向けの **会話履歴アーカイブ統合ハブ** ＋ **閲覧 GUI** ＋ **履歴検索 MCP サーバー** です。

Claude Code・Codex CLI・Antigravity CLI・Zoo Code・SyncStrata などの会話ログを **元のファイルには一切触れず（読み取り専用）** に 1 つのローカル SQLite DB (`history/history.db`) へ増分取り込みし、ブラウザ GUI または任意の MCP 対応 AI エージェントから横断検索・閲覧できます。

> **GUI は任意・MCP だけでも動作します。** 普段お使いの AI ツールやワークフローを置き換える必要はありません。

![AI History Hub - DARK AMBER](docs/screenshot_dark_amber.png)

---

## スクリーンショット

ダミー会話データによる表示例です（右上の `COLOR` から 4 テーマを即時切替できます）。

### R4 AMBER（全文検索ヒット表示）
![AI History Hub - R4 AMBER Full-text Search](docs/screenshot_r4_amber.png)

### CREAM（ライトテーマ・ツール横断閲覧）
![AI History Hub - CREAM Light Theme](docs/screenshot_cream.png)

---

## 主な特徴

- **非侵襲・読み取り専用**：各 AI ツールの元ログは読むだけで書き換えません。アプリ側で履歴を消してもアーカイブには残ります。
- **増分同期**：2 回目以降はファイルサイズ＋更新時刻シグネチャで差分だけを取り込むため高速です。
- **軽量な依存関係**：閲覧 GUI (`gui/server.py`) と基本の履歴取込 (`history/history_store.py`) は **Python 3.11+ 標準ライブラリのみ** で動作します。
- **MCP サーバー同梱** (`history/server.py`)：`search_history` / `list_conversations` / `read_conversation` / `sync_history` の 4 ツールを stdio で提供します。
- **R4 風ローカル閲覧 GUI** (`gui/`)：4 テーマ切替 (`DARK AMBER` / `R4 AMBER` / `CHARCOAL` / `CREAM`)、全文検索（SQLite FTS5 trigram / LIKE 自動フォールバック）、ブラウザからの `SYNC` 実行に対応。
- **クロスプラットフォーム**：Windows / macOS / Linux 対応。

---

## 対応している履歴ソース

| `hub.json` キー | 対象ツール | 備考 |
|---|---|---|
| `claude_code` | Claude Code | `~/.claude/projects` を読み取り |
| `codex` | Codex CLI | `~/.codex/sessions` を読み取り |
| `antigravity` | Antigravity CLI | `~/.gemini/antigravity-cli` を読み取り |
| `zoocode` | Zoo Code / Roo 系 | VS Code globalStorage の `tasks` を読み取り |
| `strata` | SyncStrata | 任意パッケージ `zstandard` が必要（未導入時は自動スキップ） |

お使いの PC に存在しないフォルダはエラーにならず自動でスキップされます。

---

## 動作要件

- **Python 3.11 以上**
- オプションパッケージ（必要な機能を使う場合のみ `pip install -r requirements.txt`）:
  - `mcp>=1.0.0`：MCP サーバー (`history/server.py`) を使う場合のみ必要
  - `zstandard>=0.22.0`：SyncStrata (`.zstd`) の取り込みを使う場合のみ必要（未導入でも他ソースはそのまま動作）

---

## クイックスタート

### 1. 閲覧 GUI を開く

フォルダを展開したあと、OS に合わせて起動します（初回は空のアーカイブ画面が開き、右上の **`⟳ SYNC`** ボタンから取り込みを実行できます）：

- **Windows**: `gui/open_gui.bat` をダブルクリック（または `python gui/server.py`）
- **macOS**: `gui/Open_GUI.command`（または `bash gui/open_gui.sh`）
- **Linux**: `bash gui/open_gui.sh`（GUI の無い環境では URL 表示のみ）

オプション：
```bash
python gui/server.py --port 8765     # ポート指定（既定 8765）
python gui/server.py --no-open       # ブラウザを自動で開かない
python gui/server.py --no-sync       # SYNC ボタンを無効化し完全読み取り専用にする
```

### 2. CLI から履歴だけ取り込む

GUI を開かずに取り込みだけ実行できます：

- **Windows**: `history/sync_history.bat`（または `python history/history_store.py`）
- **macOS / Linux**: `bash history/sync_history.sh`

簡易検索テスト：
```bash
python history/history_store.py search キーワード
```

### 3. MCP サーバーとして使う（GUI 不要）

まず `mcp` パッケージをインストールします：
```bash
pip install mcp
```

その後、お使いの AI クライアントに合わせて `history/server.py` を登録します。
（※ Windows の JSON / TOML では `C:/path/to/ai-history-hub/history/server.py` のようにスラッシュ区切りにするか、`\\` でエスケープしてください）

#### Claude Code
CLI から追加する場合：
```bash
claude mcp add history-archive -- python /path/to/ai-history-hub/history/server.py
```
または `~/.claude.json` に記載する場合：
```json
{
  "mcpServers": {
    "history-archive": {
      "type": "stdio",
      "command": "python",
      "args": ["/path/to/ai-history-hub/history/server.py"]
    }
  }
}
```

#### Codex CLI (`~/.codex/config.toml`)
```toml
[mcp_servers.history-archive]
command = "python"
args = ["/path/to/ai-history-hub/history/server.py"]

# 任意: history.db の保存先を変更したい場合
# [mcp_servers.history-archive.env]
# AI_HISTORY_HUB_DB = "/path/to/history.db"
```

#### Antigravity CLI (`~/.gemini/config/mcp_config.json`)
```json
{
  "mcpServers": {
    "history-archive": {
      "command": "python",
      "args": ["/path/to/ai-history-hub/history/server.py"]
    }
  }
}
```

#### Claude Desktop / Cursor / Roo Code / Zoo Code（汎用 `mcpServers` JSON）
```json
{
  "mcpServers": {
    "history-archive": {
      "command": "python",
      "args": ["/path/to/ai-history-hub/history/server.py"],
      "env": {
        "AI_HISTORY_HUB_DB": "/optional/path/to/history.db"
      }
    }
  }
}
```

#### 提供される MCP ツール
- `search_history(query, source="", include_tools=True, limit=20)` — 過去の会話・タスク履歴を全文検索
- `list_conversations(source="", keyword="", limit=30)` — 新しい順の一覧を取得
- `read_conversation(conversation_id, offset=0, limit=40, include_tools=False)` — 会話本文をページ読み
- `sync_history()` — 追加・変更された会話を増分取り込み

---

## 環境変数によるパス上書き

| 環境変数 | 既定値 | 用途 |
|---|---|---|
| `AI_HISTORY_HUB_DB` | `<folder>/history/history.db` | SQLite アーカイブ DB の保存先を上書き（`~` や環境変数展開に対応・親フォルダ自動作成） |
| `AI_HISTORY_HUB_CONFIG` | `<folder>/hub.json` | 読み込む `hub.json` のパスを上書き |

---

## `hub.json` のカスタマイズ

`hub.json` の `history_sources` で、取り込み対象の ON/OFF (`enabled`) やディレクトリパスを調整できます。
各エントリは **`env`（環境変数） → `path_windows` / `path_macos` / `path_linux` → `path`** の順で自動解決されます。存在しないフォルダは自動的にスキップされます。

---

## セキュリティとプライバシー

- GUI サーバーは `127.0.0.1`（ローカル専用）にのみバインドされます。
- `POST /api/sync` は `X-Hub-Action: sync` ヘッダとローカル Origin 検証を必須としています。
- `history/history.db` にはご自身の会話履歴が保存されるため、共有・公開先へアップロードしないようご注意ください（`.gitignore` 除外済み）。

---

## License

MIT License — 詳細は [LICENSE](LICENSE) を参照してください。
