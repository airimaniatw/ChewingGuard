"""零 API 誤學評分器（互斥分級）。

純本機啟發式，不連網、不呼叫任何模型。分級互斥，同一列只會落在一級：

    CRITICAL  高危碎片：極短詞 + 零頻率 + 落在最新時間叢集
    SUSPECT   疑似誤學：短詞 / 零頻率 / 叢集 命中其一
    HOMOPHONE 同詞異音：同一詞集存在多個注音變體
    WHITELIST 白名單保護：命中常用詞白名單
    NORMAL    一般

`time` 欄位是 libchewing 的邏輯時鐘計數器（非 Unix 時間），因此本模組只用它的
相對大小做排序與叢集，不做任何日期換算。
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from typing import Sequence

from guard.db import writer

LEVEL_CRITICAL = "critical"
LEVEL_SUSPECT = "suspect"
LEVEL_HOMOPHONE = "homophone"
LEVEL_WHITELIST = "whitelist"
LEVEL_NORMAL = "normal"

LEVEL_LABELS = {
    LEVEL_CRITICAL: "高危碎片",
    LEVEL_SUSPECT: "疑似誤學",
    LEVEL_HOMOPHONE: "同詞異音",
    LEVEL_WHITELIST: "白名單保護",
    LEVEL_NORMAL: "一般",
}

PRESET_CONSERVATIVE = "conservative"
PRESET_BALANCED = "balanced"
PRESET_AGGRESSIVE = "aggressive"

PRESET_LABELS = {
    PRESET_CONSERVATIVE: "保守",
    PRESET_BALANCED: "平衡",
    PRESET_AGGRESSIVE: "激進",
}


@dataclass(frozen=True)
class RulePreset:
    """一組分級門檻；scorer 與 fragment_scan 必須共用同一份，避免評分與圈選打架。"""

    short_len: int = 2
    burst_window_ticks: int = 50
    burst_min_count: int = 5
    protect_user_freq: int = 20
    protect_two_char_freq: int = 3
    two_char_freq_max: int = 3
    force_protect_freq: int | None = None
    strict_multi_char: bool = False

    def context_kwargs(self) -> dict:
        return {
            "short_len": self.short_len,
            "burst_window_ticks": self.burst_window_ticks,
            "burst_min_count": self.burst_min_count,
            "two_char_freq_max": self.two_char_freq_max,
            "force_protect_freq": self.force_protect_freq,
            "strict_multi_char": self.strict_multi_char,
        }


PRESETS: dict[str, RulePreset] = {
    PRESET_CONSERVATIVE: RulePreset(
        short_len=2, burst_window_ticks=40, burst_min_count=6,
        protect_user_freq=2, protect_two_char_freq=0, two_char_freq_max=1,
        force_protect_freq=50, strict_multi_char=True,
    ),
    PRESET_BALANCED: RulePreset(),
    PRESET_AGGRESSIVE: RulePreset(
        short_len=3, burst_window_ticks=80, burst_min_count=3,
        protect_user_freq=50, protect_two_char_freq=20, two_char_freq_max=10,
    ),
}


def preset(name: str | None) -> RulePreset:
    """依名稱取檔位；未知名稱回退到平衡檔。"""
    return PRESETS.get(name or PRESET_BALANCED, PRESETS[PRESET_BALANCED])

# 常用虛詞 / 高頻詞，命中即受白名單保護
DEFAULT_WHITELIST: frozenset[str] = frozenset(
    """
    的 了 是 在 我 你 他 她 它 們 我們 你們 他們 這 那 這個 那個 有 沒有 不 很 也 都 就 還 又
    而 且 或 和 與 但 但是 因為 所以 如果 可以 可能 應該 需要 已經 正在 一個 一些 什麼 怎麼 為
    時候 現在 今天 明天 昨天 上午 下午 晚上 工作 公司 客戶 產品 問題 時間 系統 資料 檔案 會議
    洽公 社群 網址 用過
    """.split()
)


@dataclass
class ScoreContext:
    """評分上下文；threshold 皆以邏輯時鐘刻度為單位。"""

    whitelist: frozenset[str] = DEFAULT_WHITELIST
    short_len: int = 2
    burst_window_ticks: int = 50
    burst_min_count: int = 5
    high_freq_threshold: int = 10
    two_char_freq_max: int = 3
    force_protect_freq: int | None = None
    strict_multi_char: bool = False
    newest_ratio: float = 0.02
    variant_counts: dict[str, int] = field(default_factory=dict)
    newest_cutoff: int | None = None
    cluster_sizes: dict[int, int] = field(default_factory=dict)
    tick_to_cluster: dict[int, int] = field(default_factory=dict)


@dataclass(frozen=True)
class ScoreResult:
    score: int
    level: str
    reasons: tuple[str, ...] = ()
    rule: str = ""

    @property
    def label(self) -> str:
        return LEVEL_LABELS.get(self.level, self.level)

    def short(self) -> str:
        if self.reasons:
            return f"{self.label}·{self.reasons[0]}"
        return self.label

    @property
    def is_suspicious(self) -> bool:
        return self.level in (LEVEL_CRITICAL, LEVEL_SUSPECT)


def _rule_text(length: int, user_freq: int, cluster_size: int,
               cluster_delta: int | None) -> str:
    """給 tooltip／右鍵詳情用的觸發規則字串，與靜態評分語意分開。"""
    parts = [f"length={length}", f"user_freq={user_freq}"]
    if cluster_size:
        parts.append(f"cluster_size={cluster_size}")
    if cluster_delta is not None:
        parts.append(f"cluster_delta={cluster_delta}")
    return ", ".join(parts)


def _time_of(row: dict, schema: writer.SchemaInfo) -> int | None:
    return schema.time_tick_of(row)


def build_context(rows: Sequence[dict], schema: writer.SchemaInfo, **kwargs) -> ScoreContext:
    """統計同詞異音與時間叢集，構造上下文（O(N log N)）。"""
    ctx = ScoreContext(**kwargs)

    variants: dict[str, set[str]] = {}
    times: list[int] = []
    for r in rows:
        p = schema.phrase_of(r)
        b = schema.bopomofo_of(r)
        if p:
            variants.setdefault(p, set()).add(b)
        t = _time_of(r, schema)
        if t is not None:
            times.append(t)
    ctx.variant_counts = {p: len(v) for p, v in variants.items()}

    if times:
        times.sort()
        cutoff_index = max(0, int(len(times) * (1.0 - ctx.newest_ratio)))
        ctx.newest_cutoff = times[min(cutoff_index, len(times) - 1)]
        ctx.cluster_sizes, ctx.tick_to_cluster = _cluster_sizes(times, ctx.burst_window_ticks)

    return ctx


def _cluster_sizes(sorted_times: Sequence[int], window: int) -> tuple[dict[int, int], dict[int, int]]:
    """把排序後的時間切成相鄰叢集。

    回傳 ({叢集起點: 大小}, {刻度: 叢集起點})；單次 O(N) 掃描，不做事後二次搜尋。
    """
    sizes: dict[int, int] = {}
    tick_to_cluster: dict[int, int] = {}
    if not sorted_times:
        return sizes, tick_to_cluster

    start = sorted_times[0]
    count = 1
    members = [start]
    for prev, cur in zip(sorted_times, sorted_times[1:]):
        if cur - prev <= window:
            count += 1
            members.append(cur)
        else:
            sizes[start] = count
            for t in members:
                tick_to_cluster[t] = start
            start, count, members = cur, 1, [cur]
    sizes[start] = count
    for t in members:
        tick_to_cluster[t] = start
    return sizes, tick_to_cluster


def _cluster_key(sorted_times: Sequence[int], t: int, window: int) -> int:
    """二分找出 t 所屬叢集的起始值。"""
    lo, hi = 0, len(sorted_times) - 1
    idx = 0
    while lo <= hi:
        mid = (lo + hi) // 2
        if sorted_times[mid] <= t:
            idx = mid
            lo = mid + 1
        else:
            hi = mid - 1
    start = sorted_times[idx]
    j = idx
    while j > 0 and sorted_times[j] - sorted_times[j - 1] <= window:
        j -= 1
        start = sorted_times[j]
    return start


def score_row(
    phrase: str,
    bopomofo: str = "",
    orig_freq: int = 0,
    time_tick: int | None = None,
    ctx: ScoreContext | None = None,
    user_freq: int | None = None,
) -> ScoreResult:
    """單筆互斥評分。

    `orig_freq` 僅作為原始詞頻證據保留，分級一律以 `user_freq`（使用者實際累積）
    為準；雙字詞只有在「極低頻且落在緊密叢集」時才列為疑似，避免把「嬉鬧」
    這類正常雙字詞誤標為短詞碎片。
    """
    ctx = ctx or ScoreContext()
    phrase = phrase or ""
    length = len(phrase)
    uf = orig_freq if user_freq is None else user_freq

    cluster_start = ctx.tick_to_cluster.get(time_tick) if time_tick is not None else None
    cluster_size = ctx.cluster_sizes.get(cluster_start, 0) if cluster_start is not None else 0
    cluster_delta = (time_tick - cluster_start) if cluster_start is not None else None
    dense_cluster = (
        cluster_size >= ctx.burst_min_count
        and cluster_delta is not None
        and cluster_delta <= ctx.burst_window_ticks
    )
    newest = (ctx.newest_cutoff is not None and time_tick is not None
              and time_tick >= ctx.newest_cutoff)
    rule = _rule_text(length, uf, cluster_size, cluster_delta)

    reasons: list[str] = []
    strength = 0

    if uf == 0:
        strength += 2
        reasons.append("零頻率")
    elif uf < 3:
        strength += 1
        reasons.append("極低頻")

    if length == 0:
        strength += 3
        reasons.append("空詞條")
    elif length == 1:
        strength += 2
        reasons.append("單字碎片")
    elif length <= ctx.short_len:
        reasons.append("短詞")

    if dense_cluster:
        strength += 3
        reasons.append("碎片叢集")
    elif newest:
        strength += 1
        reasons.append("最新時段")

    if not bopomofo:
        strength += 1
        reasons.append("缺注音")

    if phrase in ctx.whitelist:
        return ScoreResult(score=min(20, max(0, strength * 3)), level=LEVEL_WHITELIST,
                           reasons=("白名單",), rule=rule)

    # 保守檔：高頻穩定詞強制保護，不論叢集證據多強都不標疑似
    if ctx.force_protect_freq is not None and uf >= ctx.force_protect_freq:
        return ScoreResult(score=max(5, 20 - strength * 4), level=LEVEL_NORMAL,
                           reasons=("高頻穩定",), rule=rule)

    if ctx.variant_counts.get(phrase, 0) > 1:
        variants = ctx.variant_counts[phrase]
        return ScoreResult(score=min(75, 45 + strength * 4), level=LEVEL_HOMOPHONE,
                           reasons=(f"同詞異音×{variants}",), rule=rule)

    if uf >= ctx.high_freq_threshold and strength <= 1:
        return ScoreResult(score=max(5, 20 - strength * 4), level=LEVEL_NORMAL,
                           reasons=("高頻穩定",), rule=rule)

    # 雙字詞：僅「極低頻 + 緊密叢集」才列疑似；保守檔連多字詞也套同一條件
    tighten = length == 2 or (length > 2 and ctx.strict_multi_char)
    if tighten and not (uf <= ctx.two_char_freq_max and dense_cluster):
        label = "一般雙字詞" if length == 2 else "一般詞"
        return ScoreResult(score=max(0, 25 + strength * 4), level=LEVEL_NORMAL,
                           reasons=(label,), rule=rule)

    if strength >= 6:
        return ScoreResult(score=min(100, 80 + strength), level=LEVEL_CRITICAL,
                           reasons=tuple(reasons), rule=rule)
    if strength >= 3:
        return ScoreResult(score=min(79, 50 + strength * 3), level=LEVEL_SUSPECT,
                           reasons=tuple(reasons), rule=rule)
    return ScoreResult(score=max(0, 25 + strength * 3), level=LEVEL_NORMAL,
                       reasons=tuple(reasons) or ("一般",), rule=rule)


def score_all(rows: Sequence[dict], schema: writer.SchemaInfo, ctx: ScoreContext | None = None) -> dict[int, ScoreResult]:
    """批次評分，回傳 {id(row): ScoreResult}。"""
    ctx = ctx or build_context(rows, schema)
    out: dict[int, ScoreResult] = {}
    for r in rows:
        out[id(r)] = score_row(
            schema.phrase_of(r),
            schema.bopomofo_of(r),
            schema.freq_of(r),
            _time_of(r, schema),
            ctx,
            schema.user_freq_of(r),
        )
    return out