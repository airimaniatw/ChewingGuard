"""SQLite 資料層：表結構自適應、BEGIN IMMEDIATE 交易、防抖自動儲存、VACUUM。

本機新酷音詞庫的實際結構（已實測）為：

    userphrase_v1(time, user_freq, max_freq, orig_freq, length,
                  phone_0..phone_10, phrase,
                  PRIMARY KEY (phone_0..phone_10, phrase))

其中 `time` 是 libchewing 的邏輯時鐘計數器，**不是** Unix timestamp，因此本層
只把它當成可比較的整數，絕不轉成日期。注音由 `phone_N` 整數經 `phones` 模組
查表還原；若詞庫是舊版 `phrase + bopomofo` 形態，則直接讀該欄。

設計取捨：libchewing 沒有原生黑名單表，這裡不改動 `userphrase_v1` 結構，改為在
同一個資料庫內建立附屬表 `guard_blacklist_v1`。
"""

from __future__ import annotations

import os
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Sequence

from guard.db import phones

TABLE = "userphrase_v1"
BLACKLIST_TABLE = "guard_blacklist_v1"

BLACKLIST_DDL = f"""CREATE TABLE IF NOT EXISTS {BLACKLIST_TABLE} (
    id INTEGER PRIMARY KEY,
    phrase TEXT NOT NULL,
    bopomofo TEXT,
    created_at TEXT,
    source TEXT
)"""

WHITELIST_TABLE = "guard_whitelist_v1"

WHITELIST_DDL = f"""CREATE TABLE IF NOT EXISTS {WHITELIST_TABLE} (
    id INTEGER PRIMARY KEY,
    phrase TEXT NOT NULL,
    bopomofo TEXT,
    created_at TEXT,
    source TEXT
)"""

PHRASE_CANDIDATES = ("phrase", "word", "text", "term")
BOPOMOFO_CANDIDATES = ("bopomofo", "zhuyin")
FREQ_CANDIDATES = ("orig_freq", "freq", "frequency", "count", "weight")
USER_FREQ_CANDIDATES = ("user_freq",)
MAX_FREQ_CANDIDATES = ("max_freq",)
TIME_CANDIDATES = ("time", "created_at", "timestamp", "last_used", "updated_at", "added_at")
LENGTH_CANDIDATES = ("length",)

BUSY_TIMEOUT_MS = 5000
DEFAULT_DEBOUNCE_MS = 2000
LOCK_RETRIES = 3


@dataclass(frozen=True)
class ColumnInfo:
    name: str
    type: str = ""
    notnull: bool = False
    default: Any = None
    pk: int = 0


def _row_get(row: Any, key: str, default: Any = None) -> Any:
    """同時支援 dict 與 sqlite3.Row 的取值。"""
    try:
        value = row[key]
    except (KeyError, IndexError):
        return default
    return default if value is None else value


def rowid_of(row: Any) -> Any:
    """取行的 rowid（`__rowid__` 別名），dict / sqlite3.Row 皆可。"""
    return _row_get(row, "__rowid__")


@dataclass
class SchemaInfo:
    table: str
    columns: list[ColumnInfo]
    phrase_col: str | None = None
    bopomofo_col: str | None = None
    phone_cols: list[str] = field(default_factory=list)
    freq_col: str | None = None
    user_freq_col: str | None = None
    max_freq_col: str | None = None
    time_col: str | None = None
    length_col: str | None = None
    rowid_alias: str = "rowid"

    @property
    def column_names(self) -> list[str]:
        return [c.name for c in self.columns]

    @property
    def is_legacy_phone_layout(self) -> bool:
        return self.bopomofo_col is None and bool(self.phone_cols)

    # -------------------------------------------------------- 欄位存取

    def phrase_of(self, row: Any) -> str:
        if self.phrase_col:
            value = _row_get(row, self.phrase_col)
            if value is not None:
                return str(value)
        if self.phone_cols:
            return phones.decode_phones([_row_get(row, c) for c in self.phone_cols])
        return ""

    def bopomofo_of(self, row: Any) -> str:
        if self.bopomofo_col:
            value = _row_get(row, self.bopomofo_col)
            return "" if value is None else str(value)
        if self.phone_cols:
            return phones.decode_phones([_row_get(row, c) for c in self.phone_cols])
        return ""

    def phone_values(self, row: Any) -> list[int]:
        out = []
        for c in self.phone_cols:
            try:
                out.append(int(_row_get(row, c) or 0))
            except (TypeError, ValueError):
                out.append(0)
        return out

    def freq_of(self, row: Any) -> int:
        if not self.freq_col:
            return 0
        try:
            return int(_row_get(row, self.freq_col) or 0)
        except (TypeError, ValueError):
            return 0

    def user_freq_of(self, row: Any) -> int:
        """使用者累積詞頻；舊版詞庫若無此欄則退回 freq 欄。"""
        col = self.user_freq_col or self.freq_col
        if not col:
            return 0
        try:
            return int(_row_get(row, col) or 0)
        except (TypeError, ValueError):
            return 0

    def time_tick_of(self, row: Any) -> int | None:
        if not self.time_col:
            return None
        try:
            return int(_row_get(row, self.time_col) or 0)
        except (TypeError, ValueError):
            return None


def quote_ident(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _pick(names: Sequence[str], candidates: Sequence[str]) -> str | None:
    lowered = {n.lower(): n for n in names}
    for cand in candidates:
        if cand in lowered:
            return lowered[cand]
    return None


def table_exists(conn: Any, table: str = TABLE) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name = ?", (table,)
    ).fetchone()
    return row is not None


def table_has_rowid(conn: Any, table: str = TABLE) -> bool:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name = ?", (table,)
    ).fetchone()
    if row is None:
        return False
    return "WITHOUT ROWID" not in (row[0] or "").upper()


def detect_schema(conn: Any, table: str = TABLE) -> SchemaInfo:
    """依 PRAGMA table_info 探測真實欄名，不硬編碼。"""
    if not table_exists(conn, table):
        raise sqlite3.OperationalError(f"詞庫中不存在資料表 {table}")

    cols = [
        ColumnInfo(
            name=r[1],
            type=(r[2] or ""),
            notnull=bool(r[3]),
            default=r[4],
            pk=int(r[5] or 0),
        )
        for r in conn.execute(f"PRAGMA table_info({quote_ident(table)})").fetchall()
    ]
    names = [c.name for c in cols]

    schema = SchemaInfo(table=table, columns=cols)
    schema.phrase_col = _pick(names, PHRASE_CANDIDATES)
    schema.bopomofo_col = _pick(names, BOPOMOFO_CANDIDATES)
    schema.freq_col = _pick(names, FREQ_CANDIDATES)
    schema.user_freq_col = _pick(names, USER_FREQ_CANDIDATES)
    schema.max_freq_col = _pick(names, MAX_FREQ_CANDIDATES)
    schema.time_col = _pick(names, TIME_CANDIDATES)
    schema.length_col = _pick(names, LENGTH_CANDIDATES)

    phone_cols = [n for n in names if n.lower().startswith("phone")]

    def _order(n: str) -> tuple[int, str]:
        digits = "".join(ch for ch in n if ch.isdigit())
        return (int(digits) if digits else -1, n)

    schema.phone_cols = sorted(phone_cols, key=_order)

    pk_cols = [c.name for c in cols if c.pk]
    schema.id_col = pk_cols[0] if pk_cols else ("id" if "id" in names else None)
    schema.rowid_alias = "rowid" if table_has_rowid(conn, table) else (schema.id_col or "rowid")
    return schema


def open_db(db_path: str | os.PathLike[str], readonly: bool = False) -> Any:
    """開啟詞庫連線：設定 busy_timeout，手動交易模式。"""
    path = os.fspath(db_path)
    if readonly:
        uri = "file:" + path.replace("\\", "/") + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT_MS / 1000.0,
                               isolation_level=None)
    else:
        conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_MS / 1000.0,
                               isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    return conn


def ensure_blacklist_table(conn: Any) -> None:
    conn.execute(BLACKLIST_DDL)


# ---------------------------------------------------------------- 讀


def fetch_rows(conn: Any, schema: SchemaInfo, limit: int | None = None) -> list[Any]:
    """讀取全部詞條；回傳 sqlite3.Row 清單（延遲轉換，四萬多筆仍快），附 `__rowid__`。"""
    cols = schema.column_names
    select_cols = ", ".join(quote_ident(c) for c in cols)
    if schema.rowid_alias == "rowid":
        head = 'rowid AS "__rowid__"'
    else:
        head = f'{quote_ident(schema.rowid_alias)} AS "__rowid__"'
    sql = f"SELECT {head}, {select_cols} FROM {quote_ident(schema.table)}"
    if limit:
        sql += f" LIMIT {int(limit)}"
    return conn.execute(sql).fetchall()


# ---------------------------------------------------------------- 寫


def _exec_with_retry(conn: Any, fn: Callable[[], Any]) -> Any:
    last: Exception | None = None
    for attempt in range(LOCK_RETRIES):
        try:
            return fn()
        except sqlite3.OperationalError as exc:
            last = exc
            if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                raise
            time.sleep(0.2 * (2 ** attempt))
    raise last  # type: ignore[misc]


def delete_rows(conn: Any, schema: SchemaInfo, rowids: Iterable[Any]) -> int:
    ids = list(rowids)
    if not ids:
        return 0
    col = "rowid" if schema.rowid_alias == "rowid" else quote_ident(schema.rowid_alias)
    sql = f"DELETE FROM {quote_ident(schema.table)} WHERE {col} = ?"

    def _do() -> int:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.executemany(sql, [(i,) for i in ids])
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return len(ids)

    return _exec_with_retry(conn, _do)


def restore_rows(conn: Any, schema: SchemaInfo, rows: Sequence[dict]) -> int:
    """在交易內以 INSERT OR REPLACE 還原完整欄位（含 time 與所有 phone_N）。

    若表有 rowid，會一併還原原本的 rowid，確保 Undo 後列位置與刪除前一致。
    """
    if not rows:
        return 0
    cols = schema.column_names
    with_rowid = schema.rowid_alias == "rowid" and all(r.get("__rowid__") is not None for r in rows)
    insert_cols = (["rowid"] if with_rowid else []) + list(cols)
    col_sql = ", ".join("rowid" if c == "rowid" else quote_ident(c) for c in insert_cols)
    placeholders = ", ".join("?" for _ in insert_cols)
    sql = f"INSERT OR REPLACE INTO {quote_ident(schema.table)} ({col_sql}) VALUES ({placeholders})"
    payload = []
    for r in rows:
        vals = [r.get("__rowid__")] if with_rowid else []
        vals.extend(r.get(c) for c in cols)
        payload.append(tuple(vals))

    def _do() -> int:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.executemany(sql, payload)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return len(payload)

    return _exec_with_retry(conn, _do)


def add_blacklist(conn: Any, entries: Sequence[dict], source: str = "manual") -> int:
    if not entries:
        return 0
    ensure_blacklist_table(conn)
    now = time.strftime("%Y-%m-%d %H:%M:%S")

    def _do() -> int:
        conn.execute("BEGIN IMMEDIATE")
        try:
            n = 0
            for e in entries:
                phrase = e.get("phrase") or ""
                bopomofo = e.get("bopomofo") or ""
                exists = conn.execute(
                    f"SELECT id FROM {BLACKLIST_TABLE} WHERE phrase = ? AND IFNULL(bopomofo,'') = ?",
                    (phrase, bopomofo),
                ).fetchone()
                if exists:
                    continue
                conn.execute(
                    f"INSERT INTO {BLACKLIST_TABLE} (phrase, bopomofo, created_at, source) "
                    f"VALUES (?,?,?,?)",
                    (phrase, bopomofo, now, e.get("source") or source),
                )
                n += 1
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return n

    return _exec_with_retry(conn, _do)


def remove_blacklist(conn: Any, entries: Sequence[dict]) -> int:
    if not entries:
        return 0
    ensure_blacklist_table(conn)

    def _do() -> int:
        conn.execute("BEGIN IMMEDIATE")
        try:
            n = 0
            for e in entries:
                cur = conn.execute(
                    f"DELETE FROM {BLACKLIST_TABLE} WHERE phrase = ? AND IFNULL(bopomofo,'') = ?",
                    (e.get("phrase") or "", e.get("bopomofo") or ""),
                )
                n += cur.rowcount or 0
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return n

    return _exec_with_retry(conn, _do)


def fetch_blacklist(conn: Any) -> list[dict]:
    ensure_blacklist_table(conn)
    return [dict(r) for r in conn.execute(f"SELECT * FROM {BLACKLIST_TABLE}")]


def ensure_whitelist_table(conn: Any) -> None:
    conn.execute(WHITELIST_DDL)


def add_whitelist(conn: Any, entries: Sequence[dict], source: str = "manual") -> int:
    """加入白名單；已存在同詞同注音則略過，回傳實際新增筆數。"""
    if not entries:
        return 0
    ensure_whitelist_table(conn)
    now = time.strftime("%Y-%m-%d %H:%M:%S")

    def _do() -> int:
        conn.execute("BEGIN IMMEDIATE")
        try:
            n = 0
            for e in entries:
                phrase = e.get("phrase") or ""
                bopomofo = e.get("bopomofo") or ""
                exists = conn.execute(
                    f"SELECT id FROM {WHITELIST_TABLE} WHERE phrase = ? AND IFNULL(bopomofo,'') = ?",
                    (phrase, bopomofo),
                ).fetchone()
                if exists:
                    continue
                conn.execute(
                    f"INSERT INTO {WHITELIST_TABLE} (phrase, bopomofo, created_at, source) "
                    f"VALUES (?,?,?,?)",
                    (phrase, bopomofo, now, e.get("source") or source),
                )
                n += 1
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return n

    return _exec_with_retry(conn, _do)


def remove_whitelist(conn: Any, entries: Sequence[dict]) -> int:
    if not entries:
        return 0
    ensure_whitelist_table(conn)

    def _do() -> int:
        conn.execute("BEGIN IMMEDIATE")
        try:
            n = 0
            for e in entries:
                cur = conn.execute(
                    f"DELETE FROM {WHITELIST_TABLE} WHERE phrase = ? AND IFNULL(bopomofo,'') = ?",
                    (e.get("phrase") or "", e.get("bopomofo") or ""),
                )
                n += cur.rowcount or 0
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return n

    return _exec_with_retry(conn, _do)


def fetch_whitelist(conn: Any) -> list[dict]:
    """讀取白名單；表不存在（含唯讀連線）時回傳空清單。"""
    try:
        cur = conn.execute(
            f"SELECT phrase, bopomofo, created_at, source FROM {WHITELIST_TABLE}"
        )
        return [
            {"phrase": r[0], "bopomofo": r[1], "created_at": r[2], "source": r[3]}
            for r in cur
        ]
    except sqlite3.Error:
        return []


def flush_autosave_debounced(
    db_path: str,
    pending_ops: Sequence[dict],
    reload_fn: Callable[[], None] | None = None,
    snapshot_fn: Callable[[str], Any] | None = None,
) -> int:
    """單筆交易批次落地 pending_ops，回傳實際寫入筆數。

    pending_ops 元素形態：
      {"type": "delete",     "rowids": [...]}
      {"type": "blacklist",  "entries": [{"phrase":..., "bopomofo":...}]}
      {"type": "unblacklist","entries": [...]}
    發生 SQLite locked/busy 時自動重試；最終失敗則回滾，由呼叫方保留 pending 重試。
    """
    ops = list(pending_ops)
    if not ops:
        return 0

    if snapshot_fn is not None:
        snapshot_fn(db_path)

    conn = open_db(db_path)
    written = 0
    try:
        schema = detect_schema(conn)
        ensure_blacklist_table(conn)
        del_col = "rowid" if schema.rowid_alias == "rowid" else quote_ident(schema.rowid_alias)

        def _do() -> int:
            nonlocal written
            conn.execute("BEGIN IMMEDIATE")
            try:
                for op in ops:
                    kind = op.get("type")
                    if kind == "delete":
                        ids = list(op.get("rowids") or [])
                        if ids:
                            conn.executemany(
                                f"DELETE FROM {quote_ident(schema.table)} WHERE {del_col} = ?",
                                [(i,) for i in ids],
                            )
                            written += len(ids)
                    elif kind == "blacklist":
                        for e in op.get("entries") or []:
                            conn.execute(
                                f"INSERT INTO {BLACKLIST_TABLE} (phrase, bopomofo, created_at, source) "
                                f"SELECT ?,?,?,? WHERE NOT EXISTS (SELECT 1 FROM {BLACKLIST_TABLE} "
                                f"WHERE phrase = ? AND IFNULL(bopomofo,'') = ?)",
                                (
                                    e.get("phrase") or "",
                                    e.get("bopomofo") or "",
                                    time.strftime("%Y-%m-%d %H:%M:%S"),
                                    e.get("source") or "manual",
                                    e.get("phrase") or "",
                                    e.get("bopomofo") or "",
                                ),
                            )
                            written += 1
                    elif kind == "unblacklist":
                        for e in op.get("entries") or []:
                            conn.execute(
                                f"DELETE FROM {BLACKLIST_TABLE} "
                                f"WHERE phrase = ? AND IFNULL(bopomofo,'') = ?",
                                (e.get("phrase") or "", e.get("bopomofo") or ""),
                            )
                            written += 1
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            return written

        _exec_with_retry(conn, _do)
    finally:
        conn.close()

    if reload_fn is not None:
        reload_fn()
    return written


def vacuum(db_path: str) -> None:
    """整理碎片；VACUUM 需獨占，呼叫方應確保無其他寫入。"""
    conn = sqlite3.connect(db_path, timeout=BUSY_TIMEOUT_MS / 1000.0, isolation_level=None)
    try:
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        conn.execute("VACUUM")
    finally:
        conn.close()


def integrity_check(db_path: str) -> str:
    conn = sqlite3.connect(db_path, timeout=BUSY_TIMEOUT_MS / 1000.0)
    try:
        row = conn.execute("PRAGMA integrity_check").fetchone()
        return str(row[0]) if row else "unknown"
    finally:
        conn.close()