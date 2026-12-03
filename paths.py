"""Windows / macOS / Linux 共通のパス解決・SQLite URI ヘルパー。"""
from __future__ import annotations

import os
import platform
import re
import sys
from pathlib import Path

HUB_DIR = Path(__file__).resolve().parent
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:[/\\]")


def os_key(system: str | None = None) -> str:
    """実行 OS を windows / macos / linux に正規化する。"""
    name = (system or platform.system() or "").lower()
    if name.startswith("win"):
        return "windows"
    if name == "darwin" or name.startswith("mac"):
        return "macos"
    return "linux"


def _is_abs_any_os(path_str: str) -> bool:
    return path_str.startswith(("/", "\\")) or bool(_WIN_DRIVE_RE.match(path_str))


def expand_path(raw: str | os.PathLike | None, *, base: Path | None = None) -> str:
    """~ と環境変数 ($VAR / ${VAR} / %VAR%) を展開し、相対パスは base 基準で解決する。"""
    if raw is None:
        return ""
    s = str(raw).strip()
    if not s:
        return ""
    s = os.path.expanduser(os.path.expandvars(s))
    if not s:
        return ""
    if base is not None and not _is_abs_any_os(s):
        return os.path.normpath(str(Path(base) / s))
    return s


def _pick_candidates(entry: dict, system: str | None = None) -> list[str]:
    key = os_key(system)
    paths_map = entry.get("paths") if isinstance(entry.get("paths"), dict) else {}
    if key == "windows":
        keys = ("path_windows",)
        map_keys = ("windows", "win32")
    elif key == "macos":
        keys = ("path_macos", "path_darwin")
        map_keys = ("macos", "darwin")
    else:
        keys = ("path_linux",)
        map_keys = ("linux",)

    for k in keys:
        v = entry.get(k)
        if v:
            return list(v) if isinstance(v, list) else [v]
    for mk in map_keys:
        v = paths_map.get(mk)
        if v:
            return list(v) if isinstance(v, list) else [v]
    v = entry.get("path")
    if v:
        return list(v) if isinstance(v, list) else [v]
    return []


def resolve_entry_path(
    entry: dict | str | None,
    *,
    base: Path | None = HUB_DIR,
    system: str | None = None,
) -> str:
    """hub.json の各エントリから現在の OS に合うパスを解決する。

    優先順位:
      1. entry["env"] で指定された環境変数 (任意で env_suffix を連結)
      2. OS 別キー (path_windows / path_macos / path_linux または paths.{windows,macos,linux})
      3. フォールバックの entry["path"]
    """
    if isinstance(entry, str):
        return expand_path(entry, base=base)
    if not isinstance(entry, dict):
        return ""

    env_name = entry.get("env")
    if isinstance(env_name, str) and env_name:
        env_val = os.environ.get(env_name, "").strip()
        if env_val:
            resolved = expand_path(env_val, base=base)
            suffix = entry.get("env_suffix")
            if isinstance(suffix, str) and suffix.strip():
                return os.path.normpath(str(Path(resolved) / suffix.strip()))
            return resolved

    candidates = _pick_candidates(entry, system=system)
    expanded = [expand_path(c, base=base) for c in candidates]
    expanded = [c for c in expanded if c]
    if not expanded:
        return ""
    for cand in expanded:
        if os.path.exists(cand):
            return cand
    return expanded[0]


def resolve_source_field(
    source_cfg: dict | None,
    field: str,
    *,
    base: Path | None = HUB_DIR,
    system: str | None = None,
) -> str:
    """hub.json["source"] のフィールド (mcp / rules_dir 等) を OS 別に解決する。"""
    if not isinstance(source_cfg, dict):
        return ""
    key = os_key(system)
    alt_keys = [f"{field}_{key}"]
    if key == "macos":
        alt_keys.append(f"{field}_darwin")
    alt_keys.append(field)
    for k in alt_keys:
        val = source_cfg.get(k)
        if val:
            return expand_path(val, base=base)
    return ""


def sqlite_ro_uri(db_path: Path | str) -> str:
    """スペースや記号を含むパスでも安全に開ける SQLite 読み取り専用 URI を返す。"""
    return f"{Path(db_path).resolve().as_uri()}?mode=ro"


def ensure_utf8_stdio() -> None:
    """Windows コンソール等での UTF-8 出力エラーを防ぐ。"""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
