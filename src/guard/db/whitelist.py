"""ChewingGuard V1.0 輕量保護清單（白名單）。

只寫入專案根目錄的獨立設定檔 `whitelist.json`，不改動 SQLite schema、
`guard_whitelist_v1` 或 `dictionary.dat`。
"""

from __future__ import annotations

import json
import os

WHITELIST_FILE = "whitelist.json"
_GUARD_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(_GUARD_DIR)


def default_path() -> str:
    override = os.environ.get("CHEWINGGUARD_WHITELIST", "").strip()
    return override or os.path.join(PROJECT_ROOT, WHITELIST_FILE)


def load_phrases(path: str | None = None) -> set[str]:
    target = path or default_path()
    if not os.path.isfile(target):
        return set()
    try:
        with open(target, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return set()
    if isinstance(data, dict):
        data = data.get("phrases") or []
    out: set[str] = set()
    for item in data:
        if isinstance(item, str) and item.strip():
            out.add(item.strip())
        elif isinstance(item, dict) and item.get("phrase"):
            out.add(str(item["phrase"]).strip())
    return out


def save_phrases(phrases, path: str | None = None) -> None:
    target = path or default_path()
    os.makedirs(os.path.dirname(os.path.abspath(target)), exist_ok=True)
    payload = {"version": 1, "phrases": sorted({p for p in phrases if p})}
    tmp = target + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, target)


def add_phrases(phrases, path: str | None = None) -> set[str]:
    current = load_phrases(path)
    current |= {str(p).strip() for p in phrases if str(p).strip()}
    save_phrases(current, path)
    return current


def remove_phrase(phrase: str, path: str | None = None) -> set[str]:
    current = load_phrases(path)
    current.discard(str(phrase).strip())
    save_phrases(current, path)
    return current