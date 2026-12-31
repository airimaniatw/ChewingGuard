"""完整欄位快照的 Undo / Redo 日誌。

每一筆刪除事件（含「刪除＋黑名單」）都追加一行 JSON 到 undo_journal.jsonl，
記錄被刪列的**全部欄位**、注音 / phones，以及是否同時加入黑名單。
Ctrl+Z 時在同一交易內以 INSERT OR REPLACE 還原詞條，並撤銷對應黑名單紀錄；
Ctrl+Y 重做則再次刪除並重建黑名單。
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

from guard.db import writer


@dataclass
class JournalEntry:
    """單筆刪除事件。"""

    seq: int
    ts: float
    rows: list[dict]           # 被刪列的完整欄位（含 __rowid__）
    blacklisted: bool = False
    blacklist_entries: list[dict] = field(default_factory=list)
    source: str = "ui"
    flushed: bool = True       # 是否已落地到磁碟（記憶體態標記，不寫入 jsonl）

    def to_json(self) -> dict:
        return {
            "seq": self.seq,
            "ts": self.ts,
            "source": self.source,
            "blacklisted": self.blacklisted,
            "blacklist_entries": self.blacklist_entries,
            "rows": self.rows,
        }

    @property
    def phrases(self) -> list[str]:
        return [writer_phrase(r) for r in self.rows]


def writer_phrase(row: Any) -> str:
    """從行資料取詞彙文本（dict 或 sqlite3.Row 皆可）。"""
    for key in ("phrase", "word", "text", "term"):
        try:
            value = row[key]
        except (KeyError, IndexError):
            continue
        if value is not None:
            return str(value)
    return ""


class UndoJournal:
    """jsonl 持久化＋記憶體 undo/redo 雙棧。"""

    def __init__(self, journal_path: str, max_stack: int = 500):
        self.path = journal_path
        os.makedirs(os.path.dirname(os.path.abspath(journal_path)), exist_ok=True)
        self.max_stack = max_stack
        self._undo: list[JournalEntry] = []
        self._redo: list[JournalEntry] = []
        self._seq = 0

    # ------------------------------------------------------------ 記錄

    def record(
        self,
        rows: Sequence[dict],
        blacklisted: bool = False,
        blacklist_entries: Sequence[dict] | None = None,
        source: str = "ui",
    ) -> JournalEntry:
        if not rows:
            raise ValueError("沒有可記錄的刪除列")
        self._seq += 1
        entry = JournalEntry(
            seq=self._seq,
            ts=time.time(),
            rows=[dict(r) for r in rows],
            blacklisted=bool(blacklisted),
            blacklist_entries=[dict(e) for e in (blacklist_entries or [])],
            source=source,
        )
        self._undo.append(entry)
        if len(self._undo) > self.max_stack:
            self._undo.pop(0)
        self._redo.clear()
        self._append_jsonl(entry)
        return entry

    def _append_jsonl(self, entry: JournalEntry) -> None:
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry.to_json(), ensure_ascii=False) + "\n")

    # ------------------------------------------------------------ 栈操作

    @property
    def undo_count(self) -> int:
        return len(self._undo)

    @property
    def redo_count(self) -> int:
        return len(self._redo)

    def peek_undo(self) -> JournalEntry | None:
        return self._undo[-1] if self._undo else None

    def peek_redo(self) -> JournalEntry | None:
        return self._redo[-1] if self._redo else None

    def move_undo_to_redo(self) -> JournalEntry | None:
        if not self._undo:
            return None
        entry = self._undo.pop()
        self._redo.append(entry)
        return entry

    def move_redo_to_undo(self) -> JournalEntry | None:
        if not self._redo:
            return None
        entry = self._redo.pop()
        self._undo.append(entry)
        return entry

    def clear_redo(self) -> None:
        self._redo.clear()

    # ------------------------------------------------------------ 落地

    def apply_undo(self, entry: JournalEntry, db_path: str) -> int:
        """還原被刪列＋撤銷黑名單紀錄；回傳還原筆數。"""
        if not entry.flushed:
            return len(entry.rows)
        conn = writer.open_db(db_path)
        try:
            schema = writer.detect_schema(conn)
            n = writer.restore_rows(conn, schema, entry.rows)
            if entry.blacklisted and entry.blacklist_entries:
                writer.remove_blacklist(conn, entry.blacklist_entries)
            return n
        finally:
            conn.close()

    def apply_redo(self, entry: JournalEntry, db_path: str) -> int:
        """重做刪除：再次移除詞條並重建黑名單。"""
        conn = writer.open_db(db_path)
        try:
            schema = writer.detect_schema(conn)
            rowids = [r.get("__rowid__") for r in entry.rows if r.get("__rowid__") is not None]
            n = writer.delete_rows(conn, schema, rowids)
            if entry.blacklisted and entry.blacklist_entries:
                writer.add_blacklist(conn, entry.blacklist_entries)
            return n
        finally:
            conn.close()

    def load_recent(self, limit: int = 200) -> list[dict]:
        if not os.path.isfile(self.path):
            return []
        entries: list[dict] = []
        with open(self.path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entries.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        return entries[-limit:][::-1]

    def today_stats(self) -> dict:
        """今日變動摘要：刪除筆數、涉及詞條數、斷句群組數。"""
        today = time.strftime("%Y-%m-%d")
        deleted = 0
        phrases: set[str] = set()
        groups = 0
        for e in self.load_recent(2000):
            ts = e.get("ts") or 0
            if time.strftime("%Y-%m-%d", time.localtime(ts)) != today:
                continue
            groups += 1
            rows = e.get("rows") or []
            deleted += len(rows)
            for r in rows:
                p = writer_phrase(r)
                if p:
                    phrases.add(p)
        return {"events": groups, "deleted": deleted, "phrases": len(phrases)}