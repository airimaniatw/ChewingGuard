"""斷句碎片掃描：O(N log N) 叢集 + 背景執行緒 + 進度與取消 + 高頻保護。

設計重點（對應 PRD P0-4）：
- 先依 `time`（libchewing 邏輯時鐘，非 Unix 時間）排序，再做相鄰視窗叢集，複雜度 O(N log N)。
- 全部計算在 QThread 執行，主執行緒只負責最後一次性套用選取與刷新統計。
- 每處理 5,000～10,000 筆回報一次進度，並可隨時取消。
- 叢集內短詞再分兩級：命中常用詞白名單、或 `user_freq` 已累積到一定次數者標為
  `protect`（高頻保護／需確認），預設不進圈選候選；其餘才是 `fragment`。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Sequence

try:
    from PySide6.QtCore import QThread, Signal
    _HAS_QT = True
except Exception:  # pragma: no cover
    QThread = object  # type: ignore
    Signal = None  # type: ignore
    _HAS_QT = False

from guard.db import writer
from guard.engine.scorer import DEFAULT_WHITELIST

CHUNK = 8000

LEVEL_FRAGMENT = "fragment"
LEVEL_PROTECT = "protect"


@dataclass
class FragmentHit:
    rowid: object
    phrase: str
    tick: int
    cluster_start: int
    cluster_size: int
    delta_tick: int
    level: str
    reason: str
    user_freq: int = 0

    @property
    def is_fragment(self) -> bool:
        return self.level == LEVEL_FRAGMENT


@dataclass
class ScanResult:
    hits: list[FragmentHit] = field(default_factory=list)
    protected: list[FragmentHit] = field(default_factory=list)
    cluster_count: int = 0
    scanned: int = 0
    elapsed_ms: float = 0.0
    cancelled: bool = False

    @property
    def rowids(self) -> list:
        return [h.rowid for h in self.hits]

    @property
    def protected_rowids(self) -> list:
        return [h.rowid for h in self.protected]

    def cluster_starts(self) -> list[int]:
        """命中所屬叢集起點（去重、遞增），供「下一組叢集」跳轉。"""
        return sorted({h.cluster_start for h in self.hits})


def scan_fragments(
    rows: Sequence[object],
    schema: writer.SchemaInfo,
    *,
    burst_window_ticks: int = 50,
    burst_min_count: int = 5,
    short_len: int = 2,
    protect_user_freq: int = 20,
    protect_two_char_freq: int = 3,
    whitelist: frozenset[str] = DEFAULT_WHITELIST,
    preset: "scorer.RulePreset | None" = None,
    exclude_single: bool = True,
    progress=None,
    should_cancel=None,
) -> ScanResult:
    """以邏輯時鐘排序後做相鄰叢集，找出疑似斷句碎片。

    rows 需含 `__rowid__` 與 schema.phrase_col / schema.time_col。
    progress(done, total) 與 should_cancel() 皆為可選回呼，供 UI 綁定。
    preset 不為 None 時，其門檻會覆蓋上面四個參數，確保與 scorer 使用同一組規則。
    exclude_single 為 True 時單字詞不列入候選（含保護名單），可關閉以保留抓單字碎片。

    分級規則：
    - 白名單詞一律 protect
    - 單字詞：user_freq >= protect_user_freq 視為已穩定，protect
    - 雙字詞：user_freq > protect_two_char_freq（預設 3）視為正常雙字詞，protect
    - 其餘短詞且落在相鄰叢集窗內 → fragment（可圈選）
    """
    if preset is not None:
        burst_window_ticks = preset.burst_window_ticks
        burst_min_count = preset.burst_min_count
        short_len = preset.short_len
        protect_user_freq = preset.protect_user_freq
        protect_two_char_freq = preset.protect_two_char_freq
    t0 = time.perf_counter()
    result = ScanResult()

    items = []
    for r in rows:
        phrase = schema.phrase_of(r)
        tick = schema.time_tick_of(r)
        if not phrase or tick is None:
            continue
        items.append((tick, phrase, writer.rowid_of(r), schema.user_freq_of(r)))
    items.sort(key=lambda x: (x[0], x[1]))
    total = len(items)

    # 相鄰叢集：time 差 <= burst_window_ticks 視為同一叢集
    clusters: list[list[tuple]] = []
    current: list[tuple] = []
    for item in items:
        if not current:
            current = [item]
            continue
        if item[0] - current[-1][0] <= burst_window_ticks:
            current.append(item)
        else:
            clusters.append(current)
            current = [item]
    if current:
        clusters.append(current)

    done = 0
    for cluster in clusters:
        if should_cancel is not None and should_cancel():
            result.cancelled = True
            break
        if len(cluster) >= burst_min_count:
            result.cluster_count += 1
            start = cluster[0][0]
            for tick, phrase, rowid, user_freq in cluster:
                if exclude_single and len(phrase) == 1:
                    continue
                if len(phrase) > short_len:
                    continue
                if phrase in whitelist:
                    level, reason = LEVEL_PROTECT, "白名單保護"
                elif len(phrase) == 1 and user_freq >= protect_user_freq:
                    level, reason = LEVEL_PROTECT, f"高頻保護·user_freq={user_freq}≥{protect_user_freq}"
                elif len(phrase) >= 2 and user_freq > protect_two_char_freq:
                    level, reason = LEVEL_PROTECT, f"低頻雙字保護·user_freq={user_freq}>{protect_two_char_freq}"
                else:
                    level, reason = LEVEL_FRAGMENT, "碎片叢集"
                hit = FragmentHit(
                    rowid=rowid, phrase=phrase, tick=tick,
                    cluster_start=start, cluster_size=len(cluster),
                    delta_tick=tick - start, level=level, reason=reason,
                    user_freq=user_freq,
                )
                (result.hits if level == LEVEL_FRAGMENT else result.protected).append(hit)
        done += len(cluster)
        if progress is not None and (done % CHUNK == 0 or done == total):
            progress(done, total)

    result.scanned = done
    result.elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return result


def summarize_hits(hits: Sequence[FragmentHit], limit: int = 10) -> dict:
    """批次刪除確認框用的摘要：總筆數、叢集數、前 N 筆詞例。"""
    phrases = [h.phrase for h in hits]
    return {
        "count": len(phrases),
        "clusters": len({h.cluster_start for h in hits}),
        "examples": phrases[:limit],
    }


if _HAS_QT:

    class FragmentScanWorker(QThread):
        """背景掃描執行緒；主執行緒僅在 finished 後批次套用選取。"""

        progress = Signal(int, int)
        finished_ok = Signal(object)
        failed = Signal(str)

        def __init__(self, rows: Sequence[object], schema: writer.SchemaInfo,
                     burst_window_ticks: int = 50, burst_min_count: int = 5,
                     short_len: int = 2, protect_user_freq: int = 20,
                     protect_two_char_freq: int = 3,
                     whitelist: frozenset[str] | None = None,
                     preset: "scorer.RulePreset | None" = None,
                     exclude_single: bool = True, parent=None):
            super().__init__(parent)
            self._rows = list(rows)
            self._schema = schema
            self._window = burst_window_ticks
            self._min_count = burst_min_count
            self._short_len = short_len
            self._protect_user_freq = protect_user_freq
            self._protect_two_char_freq = protect_two_char_freq
            self._whitelist = whitelist
            self._preset = preset
            self._exclude_single = exclude_single
            self._cancel = False

        def cancel(self) -> None:
            self._cancel = True

        def run(self) -> None:  # pragma: no cover - 需 Qt 事件迴圈
            try:
                extra = {}
                if self._whitelist is not None:
                    extra["whitelist"] = self._whitelist
                if self._preset is not None:
                    extra["preset"] = self._preset
                res = scan_fragments(
                    self._rows,
                    self._schema,
                    burst_window_ticks=self._window,
                    burst_min_count=self._min_count,
                    short_len=self._short_len,
                    protect_user_freq=self._protect_user_freq,
                    protect_two_char_freq=self._protect_two_char_freq,
                    exclude_single=self._exclude_single,
                    progress=lambda d, t: self.progress.emit(d, t),
                    should_cancel=lambda: self._cancel,
                    **extra,
                )
                self.finished_ok.emit(res)
            except Exception as exc:  # pragma: no cover
                self.failed.emit(str(exc))