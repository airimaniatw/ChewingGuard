"""ChewingGuard V1.0 狀態機、Baseline／Delta 與三軸篩選排序規格。

只負責流程狀態與基準點切分，資料存取一律走 guard.db 與 guard.engine，
不新增任何 SQLite schema 或欄位。
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass, asdict
from typing import Any, Sequence

from guard.db import writer

BASELINE_FILE = "baseline.json"
GUIDE_STAGES = ("baseline", "pick", "review", "commit")

GUIDE_COPY = {
    "baseline": ("載入詞庫 / 首次全庫初篩", "先建立基準或載入詞庫"),
    "pick": ("一鍵圈選（或切手動三軸）", "圈出疑似碎片或自行篩選"),
    "review": ("批次刪除（可選 AI 複核已圈選）", "先挑出要刪的詞，可搭配 Ctrl+Z"),
    "commit": ("提交寫入", "確認無誤後寫入詞庫"),
}

# 三軸篩選／排序規格：僅提供實體欄與既有含義，不新增衍生欄
AXES = (
    ("freq", "頻率", "user_freq，0 表示匯入或尚未累加計數之既有詞條"),
    ("len", "字數", "len(phrase)，≥6 字多為整句誤併"),
    ("clock", "新增時間", "libchewing 邏輯時鐘計數，非 Unix timestamp"),
)


@dataclass
class Baseline:
    """詞庫基準點：以檔案指紋＋列數定位，不寫入 userphrase_v1 schema。"""

    db_path: str
    fingerprint: str
    rows: int
    max_clock: int
    created_at: str
    source: str = "initial_baseline"

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Baseline":
        return cls(
            db_path=str(data.get("db_path", "")),
            fingerprint=str(data.get("fingerprint", "")),
            rows=int(data.get("rows", 0)),
            max_clock=int(data.get("max_clock", 0)),
            created_at=str(data.get("created_at", "")),
            source=str(data.get("source", "initial_baseline")),
        )


def file_fingerprint(path: str) -> str:
    """快速指紋：檔案大小＋前 64 KB＋末 64 KB 的 SHA256，避免全檔讀取。"""
    h = hashlib.sha256()
    size = os.path.getsize(path)
    h.update(str(size).encode("ascii"))
    with open(path, "rb") as fh:
        h.update(fh.read(64 * 1024))
        if size > 128 * 1024:
            fh.seek(-64 * 1024, os.SEEK_END)
            h.update(fh.read(64 * 1024))
    return h.hexdigest()


def load_baseline(directory: str, db_path: str) -> Baseline | None:
    path = os.path.join(directory, BASELINE_FILE)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    baseline = Baseline.from_dict(data)
    if os.path.abspath(baseline.db_path) != os.path.abspath(db_path):
        return None
    if baseline.fingerprint and baseline.fingerprint != file_fingerprint(db_path):
        # 檔案有變動不代表基準失效：仍以 max_clock 做增量切分，由使用者決定重建
        return baseline
    return baseline


def save_baseline(directory: str, baseline: Baseline) -> None:
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, BASELINE_FILE)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(baseline.to_dict(), fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def clear_baseline(directory: str) -> None:
    path = os.path.join(directory, BASELINE_FILE)
    if os.path.isfile(path):
        os.remove(path)


def make_baseline(db_path: str, rows: Sequence[Any],
                  schema: writer.SchemaInfo, source: str = "initial_baseline") -> Baseline:
    clocks = [t for t in (schema.time_tick_of(r) for r in rows) if t is not None]
    return Baseline(
        db_path=os.path.abspath(db_path),
        fingerprint=file_fingerprint(db_path),
        rows=len(rows),
        max_clock=max(clocks) if clocks else 0,
        created_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
        source=source,
    )


def is_delta_row(row: Any, schema: writer.SchemaInfo, baseline: Baseline) -> bool:
    """基準後新增或異動：時鐘大於基準，或高頻計數已累加。"""
    tick = schema.time_tick_of(row)
    if tick is not None and tick > baseline.max_clock:
        return True
    return schema.user_freq_of(row) > 0


def guide_stage(*, loaded: bool, baseline: Baseline | None,
                picked: int, pending: int) -> str:
    """新手發亮引導狀態機：只返回目前建議的下一步。"""
    if not loaded or baseline is None:
        return "baseline"
    if pending > 0:
        return "commit"
    if picked > 0:
        return "review"
    return "pick"


def guide_button(stage: str) -> str:
    return GUIDE_COPY.get(stage, GUIDE_COPY["baseline"])[0]


def guide_hint(stage: str) -> str:
    return GUIDE_COPY.get(stage, GUIDE_COPY["baseline"])[1]


def axis_note(axis: str) -> str:
    for key, _label, note in AXES:
        if key == axis:
            return note
    return ""
