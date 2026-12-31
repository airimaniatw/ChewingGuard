"""生成含 44,589 筆的假詞庫，表結構與本機新酷音一致，供 tests/smoke_core.py 驗收。

用法：
    python scripts/build_phone_table.py        # 先由真實詞庫產生注音解碼表（可選）
    python scripts/make_fake_db.py [輸出路徑] [--rows 44589]
"""

from __future__ import annotations

import argparse
import os
import random
import sqlite3
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(PROJECT_ROOT, "src"))

DEFAULT_ROWS = 44589

WORDS = [
    "工作", "客戶", "產品", "系統", "資料", "檔案", "會議", "時間", "問題", "專案",
    "開發", "測試", "報告", "需求", "規格", "流程", "部門", "主管", "同事", "供應商",
    "報價", "訂單", "合約", "發票", "付款", "物流", "倉庫", "生產", "品質", "成本",
]
FRAGMENTS = ["阿", "喔", "耶", "欸", "嗯", "啊", "吧", "呢", "啦", "嘿", "咦", "哇", "唉"]


def _phone_pool() -> list[int]:
    try:
        from guard.db.phone_table import PHONE_TABLE
    except Exception:
        PHONE_TABLE = {}
    pool = [v for v in PHONE_TABLE.keys() if v > 0]
    if not pool:
        pool = [0x0410, 0x0A19, 0x0ABC, 0x1C80, 0x2200, 0x262C, 0x0114, 0x2B60]
    return pool


def generate(db_path: str, rows: int = DEFAULT_ROWS, seed: int = 20261231) -> int:
    random.seed(seed)
    if os.path.exists(db_path):
        os.remove(db_path)
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)

    pool = _phone_pool()
    now_tick = 20_000_000

    conn = sqlite3.connect(db_path)
    try:
        cols = ", ".join(f"phone_{i} INTEGER" for i in range(11))
        conn.execute(
            f"""CREATE TABLE userphrase_v1 (
                time INTEGER, user_freq INTEGER, max_freq INTEGER, orig_freq INTEGER,
                length INTEGER, {cols}, phrase TEXT,
                PRIMARY KEY (phone_0, phone_1, phone_2, phone_3, phone_4, phone_5,
                             phone_6, phone_7, phone_8, phone_9, phone_10, phrase)
            )"""
        )
        conn.execute("CREATE TABLE config_v1 (key TEXT PRIMARY KEY, value TEXT)")

        payload = []
        for i in range(rows):
            if i < 300:
                phrase = f"{random.choice(FRAGMENTS)}{i}"
                length = 1
                orig_freq = 0
                tick = now_tick - random.randint(0, 40)
            else:
                length = 1 + (i % 3)
                phrase = "".join(random.choice(WORDS) for _ in range(length)) + str(i)
                orig_freq = random.randint(1, 800)
                tick = now_tick - 50 - random.randint(0, 5_000_000)

            phones = [random.choice(pool) for _ in range(length)] + [0] * (11 - length)
            payload.append((tick, orig_freq, orig_freq, orig_freq, length, *phones, phrase))

        marks = ", ".join("?" for _ in range(5 + 11 + 1))
        conn.executemany(f"INSERT OR REPLACE INTO userphrase_v1 VALUES ({marks})", payload)
        conn.commit()
        count = conn.execute("SELECT COUNT(*) FROM userphrase_v1").fetchone()[0]
    finally:
        conn.close()
    return int(count)


def main() -> None:
    parser = argparse.ArgumentParser(description="生成假的新酷音詞庫")
    parser.add_argument("path", nargs="?",
                        default=os.path.join(PROJECT_ROOT, "temp", "fake_chewing.sqlite3"))
    parser.add_argument("--rows", type=int, default=DEFAULT_ROWS)
    args = parser.parse_args()
    count = generate(args.path, args.rows)
    print(f"已生成 {args.path}：{count:,} 筆")


if __name__ == "__main__":
    main()