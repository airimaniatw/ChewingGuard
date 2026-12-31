"""由真實新酷音詞庫產生注音解碼表（src/guard/db/phone_table.py）。

原理：libchewing 把音節壓成整數存進 phone_N；本腳本讀取真實詞庫，對每個詞條
逐字取標準注音（pypinyin BOPOMOFO），把「注音音節 → phone 值」投票統計，
取多數結果寫成靜態表。執行期因此不需要 pypinyin。

用法：
    python scripts/build_phone_table.py [--db 詞庫路徑] [--out 輸出路徑]
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from collections import Counter, defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(PROJECT_ROOT, "src"))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

try:
    from pypinyin import Style, pinyin
except Exception:  # pragma: no cover
    print("需要 pypinyin：pip install pypinyin")
    raise SystemExit(2)

DEFAULT_OUT = os.path.join(PROJECT_ROOT, "src", "guard", "db", "phone_table.py")


def build(db_path: str) -> dict[int, tuple[str, int, int]]:
    conn = sqlite3.connect("file:" + db_path.replace("\\", "/") + "?mode=ro", uri=True)
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(userphrase_v1)")]
        phone_cols = sorted([c for c in cols if c.lower().startswith("phone")],
                            key=lambda n: int("".join(ch for ch in n if ch.isdigit()) or -1))
        if not phone_cols:
            raise SystemExit("此詞庫沒有 phone_N 欄位，無需解碼表")
        sql = "SELECT phrase, %s FROM userphrase_v1" % ", ".join(phone_cols)
        rows = conn.execute(sql).fetchall()
    finally:
        conn.close()

    votes: dict[int, Counter] = defaultdict(Counter)
    for row in rows:
        phrase = row[0] or ""
        values = row[1:]
        for ch, value in zip(phrase, values):
            try:
                value = int(value or 0)
            except (TypeError, ValueError):
                continue
            if not value:
                continue
            reading = pinyin(ch, style=Style.BOPOMOFO, heteronym=False, errors="ignore")
            if reading and reading[0]:
                votes[value][reading[0][0]] += 1

    table: dict[int, tuple[str, int, int]] = {}
    for value, counter in votes.items():
        sym, count = counter.most_common(1)[0]
        table[value] = (sym, count, sum(counter.values()))
    return table


def write_table(table: dict[int, tuple[str, int, int]], out_path: str) -> None:
    lines = [
        '"""libchewing phone 值到注音符號的解碼表（由真實詞庫樣本投票產生）。',
        "",
        "鍵為 userphrase_v1.phone_N 的整數值，值為對應注音音節。",
        "本文件由 scripts/build_phone_table.py 產生，執行時不需要 pypinyin。",
        '"""',
        "",
        "PHONE_TABLE = {",
    ]
    for value in sorted(table):
        sym, count, total = table[value]
        lines.append("    %d: %r,  # %d/%d" % (value, sym, count, total))
    lines.append("}")
    with open(out_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default=os.path.join(os.environ.get("APPDATA", ""),
                                                     "PIME", "chewing", "chewing.sqlite3"))
    parser.add_argument("--out", default=DEFAULT_OUT)
    args = parser.parse_args()

    if not os.path.isfile(args.db):
        raise SystemExit("找不到詞庫：%s" % args.db)
    table = build(args.db)
    write_table(table, args.out)
    low = [v for v, (_, c, t) in table.items() if c * 2 < t]
    print("已寫入 %s：%d 個音節，低信度 %d 個" % (args.out, len(table), len(low)))


if __name__ == "__main__":
    main()