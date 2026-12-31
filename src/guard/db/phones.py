"""libchewing `phone_N` 整數值到注音符號的解碼。

libchewing 把每個音節壓成一個整數存進 `userphrase_v1.phone_0..phone_10`，
直接印出十進位數字（如 9784-8772-2620）毫無可讀性。本模組以查表方式還原
注音音節；查不到的組合標記為 `[RAW:0xXXXX]` 並保留原始碼，便於回報。

`phone_table.py` 由 `scripts/build_phone_table.py` 依真實詞庫投票產生，
因此對本機 libchewing 版本的編碼是逐值校準的；程式執行時不依賴 pypinyin。
"""

from __future__ import annotations

from typing import Iterable, Sequence

try:
    from guard.db.phone_table import PHONE_TABLE
except Exception:  # pragma: no cover - 表缺失時降級為 RAW
    PHONE_TABLE = {}

SYLLABLE_SEP = "-"
RAW_PREFIX = "[RAW:"


def decode_phone(value: int) -> str:
    """解碼單一音節；0 視為空音節。"""
    try:
        v = int(value)
    except (TypeError, ValueError):
        return f"{RAW_PREFIX}{value}]"
    if v == 0:
        return ""
    return PHONE_TABLE.get(v) or f"{RAW_PREFIX}0x{v:04X}]"


def decode_phones(values: Iterable[int]) -> str:
    """把一列 phone 值解成注音字串，空音節自動略過。"""
    parts = [decode_phone(v) for v in values]
    return SYLLABLE_SEP.join(p for p in parts if p)


def decode_row(phones: Sequence[int]) -> str:
    return decode_phones(phones)


def has_raw(text: str) -> bool:
    return RAW_PREFIX in text


def table_size() -> int:
    return len(PHONE_TABLE)