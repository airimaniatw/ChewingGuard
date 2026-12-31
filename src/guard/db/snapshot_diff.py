"""快照、SHA-256、集合差集與 BURST 偵測。

`time` 欄位是 libchewing 的邏輯時鐘計數器，因此叢集判斷只比較整數刻度差，
不換算任何日期。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Sequence

from guard.db import writer


def default_db_candidates() -> list[str]:
    """常見的新酷音詞庫路徑（依實際存在者優先）。"""
    appdata = os.environ.get("APPDATA", "")
    localappdata = os.environ.get("LOCALAPPDATA", "")
    userprofile = os.environ.get("USERPROFILE", "")
    raw = [
        os.path.join(appdata, "PIME", "chewing", "chewing.sqlite3") if appdata else "",
        os.path.join(appdata, "PIME", "chewing.sqlite3") if appdata else "",
        os.path.join(appdata, "Chewing", "chewing.sqlite3") if appdata else "",
        os.path.join(localappdata, "PIME", "chewing", "chewing.sqlite3") if localappdata else "",
        os.path.join(userprofile, ".chewing", "chewing.sqlite3") if userprofile else "",
    ]
    seen: set[str] = set()
    out: list[str] = []
    for p in raw:
        if p and p not in seen:
            seen.add(p)
            out.append(p)
    return out


def find_default_db() -> str | None:
    for p in default_db_candidates():
        if os.path.isfile(p):
            return p
    return None


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class SnapshotInfo:
    path: str
    created_at: str
    sha256: str
    size: int
    source: str

    def to_dict(self) -> dict:
        return {
            "path": self.path,
            "created_at": self.created_at,
            "sha256": self.sha256,
            "size": self.size,
            "source": self.source,
        }


class SnapshotManager:
    """把詞庫複製到 snapshots/，並把 SHA-256 記入 manifest.jsonl。"""

    def __init__(self, snapshot_dir: str):
        self.snapshot_dir = snapshot_dir
        os.makedirs(self.snapshot_dir, exist_ok=True)
        self.manifest_path = os.path.join(self.snapshot_dir, "manifest.jsonl")

    def create(self, db_path: str, source: str = "auto") -> SnapshotInfo:
        if not os.path.isfile(db_path):
            raise FileNotFoundError(f"詞庫檔案不存在：{db_path}")
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
        base = os.path.splitext(os.path.basename(db_path))[0]
        target = os.path.join(self.snapshot_dir, f"{base}_{stamp}.sqlite3")
        shutil.copy2(db_path, target)
        info = SnapshotInfo(
            path=target,
            created_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            sha256=sha256_file(target),
            size=os.path.getsize(target),
            source=source,
        )
        with open(self.manifest_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(info.to_dict(), ensure_ascii=False) + "\n")
        return info

    def list_snapshots(self, limit: int = 50) -> list[dict]:
        if not os.path.isfile(self.manifest_path):
            return []
        out: list[dict] = []
        with open(self.manifest_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        return out[-limit:][::-1]


@dataclass
class DiffResult:
    added: list[tuple[str, str]] = field(default_factory=list)
    removed: list[tuple[str, str]] = field(default_factory=list)
    reweighted: list[tuple[str, str, int, int]] = field(default_factory=list)
    burst_groups: list[list[tuple[str, str]]] = field(default_factory=list)
    duration_ms: float = 0.0

    @property
    def added_count(self) -> int:
        return len(self.added)

    @property
    def removed_count(self) -> int:
        return len(self.removed)

    @property
    def burst_group_count(self) -> int:
        return len(self.burst_groups)

    def summary(self) -> str:
        parts = [f"+{self.added_count} 新增", f"-{self.removed_count} 移除"]
        if self.reweighted:
            parts.append(f"~{len(self.reweighted)} 權重變動")
        if self.burst_groups:
            parts.append(f"!{self.burst_group_count} 斷句叢集")
        return " · ".join(parts)


def _key(row: dict, schema: writer.SchemaInfo) -> tuple[str, str]:
    return (schema.phrase_of(row), schema.bopomofo_of(row))


def diff_rows(
    before: Sequence[dict],
    after: Sequence[dict],
    schema: writer.SchemaInfo,
    burst_window_ticks: int = 50,
    burst_min_count: int = 5,
    short_len: int = 2,
) -> DiffResult:
    """以 (phrase, 注音) 為鍵做集合差集，比較 orig_freq 增量，並偵測 BURST。"""
    import time as _time

    t0 = _time.perf_counter()
    result = DiffResult()

    before_map: dict[tuple[str, str], dict] = {}
    for r in before:
        before_map.setdefault(_key(r, schema), r)
    after_map: dict[tuple[str, str], dict] = {}
    for r in after:
        after_map.setdefault(_key(r, schema), r)

    for k, r in after_map.items():
        if k not in before_map:
            result.added.append(k)
        else:
            w0 = schema.freq_of(before_map[k])
            w1 = schema.freq_of(r)
            if w0 != w1:
                result.reweighted.append((k[0], k[1], w0, w1))
    for k in before_map:
        if k not in after_map:
            result.removed.append(k)

    if schema.time_col:
        buckets: dict[int, list[tuple[str, str]]] = {}
        for k in result.added:
            if not k[0] or len(k[0]) > short_len:
                continue
            tick = schema.time_tick_of(after_map[k])
            if tick is None:
                continue
            buckets.setdefault(tick // burst_window_ticks, []).append(k)
        for _, group in sorted(buckets.items()):
            if len(group) >= burst_min_count:
                result.burst_groups.append(group)

    result.duration_ms = (_time.perf_counter() - t0) * 1000.0
    return result


def diff_against_snapshot(
    snapshot_path: str,
    db_path: str,
    burst_window_ticks: int = 50,
    burst_min_count: int = 5,
) -> DiffResult:
    conn_before = writer.open_db(snapshot_path, readonly=True)
    try:
        schema_before = writer.detect_schema(conn_before)
        before = writer.fetch_rows(conn_before, schema_before)
    finally:
        conn_before.close()

    conn_after = writer.open_db(db_path, readonly=True)
    try:
        schema_after = writer.detect_schema(conn_after)
        after = writer.fetch_rows(conn_after, schema_after)
    finally:
        conn_after.close()

    return diff_rows(before, after, schema_after,
                     burst_window_ticks=burst_window_ticks,
                     burst_min_count=burst_min_count)