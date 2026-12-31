"""無 GUI 的底層回歸驗收：載入效能、斷句掃描、評分分級、防抖寫入、Undo、完整性。

用法：
    python tests/smoke_core.py [--db 真實詞庫路徑]
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import tempfile
import time

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(PROJECT_ROOT, "src"))
sys.path.insert(0, os.path.join(PROJECT_ROOT, "scripts"))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from guard.db import snapshot_diff, writer  # noqa: E402
from guard.engine import fragment_scan, scorer, undo_journal  # noqa: E402

ROWS = 44589
LOAD_BUDGET_MS = 500.0
SCAN_BUDGET_MS = 800.0

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str) -> None:
    results.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name} :: {detail}")


def test_load(workdir: str) -> tuple[str, writer.SchemaInfo, list]:
    import make_fake_db

    db_path = os.path.join(workdir, "chewing.sqlite3")
    count = make_fake_db.generate(db_path, ROWS)

    warm = writer.open_db(db_path, readonly=True)
    try:
        writer.detect_schema(warm)
        warm.execute("SELECT COUNT(*) FROM userphrase_v1").fetchone()
    finally:
        warm.close()

    schema = None
    rows: list = []
    elapsed = float("inf")
    for _ in range(3):
        t0 = time.perf_counter()
        conn = writer.open_db(db_path, readonly=True)
        try:
            schema = writer.detect_schema(conn)
            rows = writer.fetch_rows(conn, schema)
        finally:
            conn.close()
        elapsed = min(elapsed, (time.perf_counter() - t0) * 1000.0)

    check(f"{count:,} 筆載入 ≤ {LOAD_BUDGET_MS:.0f} ms", elapsed <= LOAD_BUDGET_MS,
          f"實測 {elapsed:.1f} ms（{len(rows):,} 筆、rowid={schema.rowid_alias}）")
    return db_path, schema, rows


def test_decode(rows: list, schema: writer.SchemaInfo) -> None:
    from guard.db import phones

    sample = [r for r in rows[:200] if schema.phrase_of(r)][:5]
    decoded = [schema.bopomofo_of(r) for r in sample]
    has_raw = sum(1 for d in decoded if phones.has_raw(d))
    check("phone_N 經查表解為注音符號（未知才標 RAW）",
          bool(decoded) and has_raw == 0,
          f"表內 {phones.table_size()} 個音節，抽樣：{decoded[:3]}，RAW {has_raw}")


def test_scan(rows: list, schema: writer.SchemaInfo) -> None:
    elapsed = float("inf")
    result = fragment_scan.scan_fragments(rows, schema)
    for _ in range(3):
        t0 = time.perf_counter()
        result = fragment_scan.scan_fragments(rows, schema)
        elapsed = min(elapsed, (time.perf_counter() - t0) * 1000.0)
    check(f"一鍵圈選（O(N log N) 後台演算法）≤ {SCAN_BUDGET_MS:.0f} ms",
          elapsed <= SCAN_BUDGET_MS and result.scanned > 0,
          f"實測 {elapsed:.1f} ms、掃描 {result.scanned:,} 筆、叢集 {result.cluster_count} 組、"
          f"命中 {len(result.hits)} 筆、保護 {len(result.protected)} 筆")


def test_protect_levels() -> None:
    schema = writer.SchemaInfo(
        table="userphrase_v1", columns=[], phrase_col="phrase", bopomofo_col="bopomofo",
        time_col="time", user_freq_col="user_freq", freq_col="orig_freq",
    )
    base = 1_000
    rows = [
        {"__rowid__": i, "phrase": "阿", "bopomofo": "ㄚ",
         "time": base + i, "user_freq": 0, "orig_freq": 0}
        for i in range(5)
    ]
    rows += [
        {"__rowid__": 10, "phrase": "待遇", "bopomofo": "ㄉㄞˋㄩˋ",
         "time": base + 10, "user_freq": 200, "orig_freq": 200},
        {"__rowid__": 11, "phrase": "即將", "bopomofo": "ㄐㄧˊㄐㄧㄤ",
         "time": base + 11, "user_freq": 150, "orig_freq": 150},
        {"__rowid__": 12, "phrase": "工作", "bopomofo": "ㄍㄨㄥㄗㄨㄛˋ",
         "time": base + 12, "user_freq": 0, "orig_freq": 0},
    ]
    result = fragment_scan.scan_fragments(rows, schema, exclude_single=False)
    hit_phrases = {h.phrase for h in result.hits}
    protect_phrases = {h.phrase for h in result.protected}
    ok = (len(result.hits) == 5 and hit_phrases == {"阿"}
          and protect_phrases == {"待遇", "即將", "工作"}
          and any("保護" in h.reason for h in result.protected)
          and any("白名單" in h.reason for h in result.protected))
    check("叢集短詞分級：高頻／白名單進入保護，不進圈選",
          ok, f"圈選={sorted(hit_phrases)}、保護={sorted(protect_phrases)}")


def test_low_freq_two_char() -> None:
    schema = writer.SchemaInfo(
        table="userphrase_v1", columns=[], phrase_col="phrase", bopomofo_col="bopomofo",
        time_col="time", user_freq_col="user_freq", freq_col="orig_freq",
    )
    base = 17_145_400
    rows = [
        {"__rowid__": i, "phrase": "首當", "bopomofo": "ㄕㄡˇㄉㄤ",
         "time": base + i, "user_freq": 0, "orig_freq": 0}
        for i in range(6)
    ]
    rows.append({"__rowid__": 99, "phrase": "嬉鬧", "bopomofo": "ㄒㄧㄋㄠˋ",
                 "time": base + 3, "user_freq": 17, "orig_freq": 0})
    rows.append({"__rowid__": 100, "phrase": "呵護", "bopomofo": "ㄏㄜㄏㄨˋ",
                 "time": base + 4, "user_freq": 40, "orig_freq": 40})
    ctx = scorer.build_context(rows, schema)
    res = scorer.score_row("嬉鬧", "ㄒㄧㄋㄠˋ", 0, base + 3, ctx, 17)
    check("低頻雙字詞（user_freq=17）維持一般分級",
          res.level == scorer.LEVEL_NORMAL
          and "length=2" in res.rule and "user_freq=17" in res.rule,
          f"level={res.level}、score={res.score}、rule={res.rule}")

    scan = fragment_scan.scan_fragments(rows, schema)
    check("圈選不把 user_freq=17 的雙字詞納入候選",
          "嬉鬧" not in {h.phrase for h in scan.hits}
          and "嬉鬧" in {h.phrase for h in scan.protected},
          f"圈選={sorted({h.phrase for h in scan.hits})}")


def test_score(rows: list, schema: writer.SchemaInfo) -> None:
    t0 = time.perf_counter()
    ctx = scorer.build_context(rows, schema)
    scores = scorer.score_all(rows, schema, ctx)
    elapsed = (time.perf_counter() - t0) * 1000.0
    levels: dict[str, int] = {}
    for res in scores.values():
        levels[res.level] = levels.get(res.level, 0) + 1
    check("誤學評分全量完成且分級互斥", sum(levels.values()) == len(rows),
          f"耗時 {elapsed:.1f} ms，分佈 {levels}")


def test_autosave(db_path: str, schema: writer.SchemaInfo) -> None:
    conn = writer.open_db(db_path, readonly=True)
    try:
        rows = writer.fetch_rows(conn, schema)
    finally:
        conn.close()
    victims = [writer.rowid_of(r) for r in rows[:20]]
    snap_dir = os.path.join(os.path.dirname(db_path), "snapshots")
    mgr = snapshot_diff.SnapshotManager(snap_dir)

    t0 = time.perf_counter()
    written = writer.flush_autosave_debounced(
        db_path, [{"type": "delete", "rowids": victims}],
        snapshot_fn=lambda p: mgr.create(p, source="smoke"),
    )
    elapsed = (time.perf_counter() - t0) * 1000.0
    conn = writer.open_db(db_path, readonly=True)
    try:
        left = conn.execute(
            "SELECT COUNT(*) FROM userphrase_v1 WHERE rowid IN (%s)"
            % ",".join("?" * len(victims)), victims,
        ).fetchone()[0]
    finally:
        conn.close()
    check("自動儲存連刪 20 筆無 lock", written == 20 and left == 0,
          f"寫入 {written} 筆、殘留 {left} 筆、{elapsed:.1f} ms")
    snaps = mgr.list_snapshots()
    check("寫入前自動快照並記錄 SHA-256", bool(snaps),
          f"manifest {len(snaps)} 筆、{(snaps[0]['sha256'][:16] + '…') if snaps else '無'}")


def test_undo(db_path: str, schema: writer.SchemaInfo) -> None:
    conn = writer.open_db(db_path, readonly=True)
    try:
        rows = writer.fetch_rows(conn, schema)
    finally:
        conn.close()
    target = dict(rows[100])
    rowid = target["__rowid__"]
    entry = {
        "phrase": schema.phrase_of(target),
        "bopomofo": schema.bopomofo_of(target),
        "source": "smoke",
    }
    journal = undo_journal.UndoJournal(
        os.path.join(os.path.dirname(db_path), "undo_journal.jsonl"))
    writer.flush_autosave_debounced(
        db_path,
        [{"type": "delete", "rowids": [rowid]},
         {"type": "blacklist", "entries": [entry]}],
    )
    journal.record([target], blacklisted=True, blacklist_entries=[entry], source="smoke")
    journal.apply_undo(journal.peek_undo(), db_path)

    conn = writer.open_db(db_path, readonly=True)
    try:
        restored = conn.execute("SELECT * FROM userphrase_v1 WHERE rowid = ?", (rowid,)).fetchone()
        bl = conn.execute("SELECT COUNT(*) FROM guard_blacklist_v1 WHERE phrase = ?",
                          (entry["phrase"],)).fetchone()[0]
    finally:
        conn.close()
    restored = dict(restored) if restored else {}
    diffs = [c for c in schema.column_names if restored.get(c) != target.get(c)]
    check("刪除＋黑名單後 Undo 逐欄 100% 還原並撤銷黑名單",
          bool(restored) and not diffs and bl == 0,
          f"比對 {len(schema.column_names)} 欄、差異 {diffs or '無'}、黑名單剩 {bl} 筆")


def test_integrity(db_path: str) -> None:
    status = writer.integrity_check(db_path)
    check("PRAGMA integrity_check = ok", status == "ok", f"結果 {status}")


def test_real_db(path: str) -> None:
    if not path or not os.path.isfile(path):
        path = snapshot_diff.find_default_db() or ""
    if not path or not os.path.isfile(path):
        print("[SKIP] 真實詞庫不存在，略過唯讀驗收")
        return
    import time as _t

    t0 = _t.perf_counter()
    conn = writer.open_db(path, readonly=True)
    try:
        schema = writer.detect_schema(conn)
        rows = conn.execute("SELECT COUNT(*) FROM userphrase_v1").fetchone()[0]
    finally:
        conn.close()
    elapsed = (_t.perf_counter() - t0) * 1000.0
    check("真實詞庫可讀（唯讀模式）", rows > 0,
          f"{path}：{rows:,} 筆、{elapsed:.1f} ms、注音欄 {schema.bopomofo_col or '內建解碼'}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default="")
    args = parser.parse_args()

    workdir = tempfile.mkdtemp(prefix="cg_core_")
    try:
        db_path, schema, rows = test_load(workdir)
        test_decode(rows, schema)
        test_scan(rows, schema)
        test_protect_levels()
        test_low_freq_two_char()
        test_score(rows, schema)
        test_autosave(db_path, schema)
        test_undo(db_path, schema)
        test_integrity(db_path)
        test_real_db(args.db)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\n底層合計 {len(results)} 項，通過 {passed} 項，失敗 {len(results) - passed} 項")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
