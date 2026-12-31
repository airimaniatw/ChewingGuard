"""Windows 平台防護：唯讀屬性、WAL 檢查、PIME 重載指引。

全部用 ctypes / 標準庫實作，避免額外依賴。
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
from dataclasses import dataclass

IS_WINDOWS = sys.platform.startswith("win")

FILE_ATTRIBUTE_READONLY = 0x00000001
INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True) if IS_WINDOWS else None


def _hidden_run(args: list[str], timeout: float = 5.0):
    """Windows 下以隱藏主控台執行外部命令，避免 CMD 視窗閃現。"""
    kwargs: dict = {"capture_output": True, "timeout": timeout}
    if IS_WINDOWS:
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = 0  # SW_HIDE
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        kwargs["startupinfo"] = startupinfo
    return subprocess.run(args, **kwargs)


def _get_attrs(path: str) -> int:
    if not IS_WINDOWS:
        return 0
    res = _kernel32.GetFileAttributesW(ctypes.c_wchar_p(path))
    return int(res) & 0xFFFFFFFF


def _set_attrs(path: str, attrs: int) -> bool:
    if not IS_WINDOWS:
        return False
    ok = _kernel32.SetFileAttributesW(ctypes.c_wchar_p(path), ctypes.c_uint32(attrs))
    return bool(ok)


# ---------------------------------------------------------------- 唯讀鎖


def is_readonly(path: str) -> bool:
    """檔案是否帶唯讀屬性（Windows）或無寫權限（其他平台）。"""
    if not os.path.exists(path):
        return False
    if IS_WINDOWS:
        attrs = _get_attrs(path)
        if attrs == INVALID_FILE_ATTRIBUTES:
            return False
        return bool(attrs & FILE_ATTRIBUTE_READONLY)
    return not os.access(path, os.W_OK)


def set_readonly(path: str, readonly: bool = True) -> bool:
    """切換唯讀屬性；同時處理 -wal / -shm 殘留檔。"""
    if not os.path.exists(path):
        return False
    targets = [path]
    for suffix in ("-wal", "-shm"):
        if os.path.exists(path + suffix):
            targets.append(path + suffix)
    ok_all = True
    for t in targets:
        if IS_WINDOWS:
            attrs = _get_attrs(t)
            if attrs == INVALID_FILE_ATTRIBUTES:
                ok_all = False
                continue
            if readonly:
                attrs |= FILE_ATTRIBUTE_READONLY
            else:
                attrs &= ~FILE_ATTRIBUTE_READONLY
            if not _set_attrs(t, attrs):
                ok_all = False
        else:
            try:
                mode = os.stat(t).st_mode
                os.chmod(t, mode & ~0o222 if readonly else mode | 0o200)
            except OSError:
                ok_all = False
    return ok_all


def toggle_readonly(path: str, readonly: bool) -> tuple[bool, str]:
    """回傳 (成功, 提示文字)。"""
    if not os.path.exists(path):
        return False, "詞庫檔案不存在，無法切換唯讀"
    if readonly:
        ok = set_readonly(path, True)
        return ok, "已上唯讀鎖：程式與輸入法都無法寫入此詞庫" if ok else "上鎖失敗，請確認檔案權限"
    ok = set_readonly(path, False)
    return ok, "已解除唯讀鎖" if ok else "解鎖失敗，請確認檔案權限"


# ---------------------------------------------------------------- WAL 檢查


@dataclass
class WalStatus:
    journal_mode: str = ""
    has_wal: bool = False
    has_shm: bool = False
    wal_size: int = 0

    @property
    def ok(self) -> bool:
        return self.journal_mode.lower() != "wal" or (not self.has_wal and not self.has_shm)

    def describe(self) -> str:
        if not self.journal_mode:
            return "無法讀取 journal_mode"
        parts = [f"journal_mode={self.journal_mode}"]
        if self.has_wal:
            parts.append(f"-wal 殘留 {self.wal_size} bytes")
        if self.has_shm:
            parts.append("-shm 殘留")
        if self.ok:
            parts.append("無殘留，可安全寫入")
        else:
            parts.append("建議先關閉 PIME／新酷音再寫入")
        return "；".join(parts)


def check_wal(db_path: str) -> WalStatus:
    status = WalStatus()
    status.has_wal = os.path.exists(db_path + "-wal")
    status.has_shm = os.path.exists(db_path + "-shm")
    if status.has_wal:
        try:
            status.wal_size = os.path.getsize(db_path + "-wal")
        except OSError:
            status.wal_size = 0
    try:
        import sqlite3

        conn = sqlite3.connect(f"file:{db_path.replace(chr(92), '/')}?mode=ro", uri=True, timeout=2)
        try:
            row = conn.execute("PRAGMA journal_mode").fetchone()
            status.journal_mode = str(row[0]) if row else ""
        finally:
            conn.close()
    except Exception:
        status.journal_mode = ""
    return status


# ---------------------------------------------------------------- PIME 進程


PIME_IMAGE_NAMES = ("PIMETextService.exe", "PIMELauncher.exe", "PIME.exe")


def pime_running() -> list[str]:
    """回傳正在執行的 PIME 相關進程名稱。"""
    if not IS_WINDOWS:
        return []
    found: list[str] = []
    for name in PIME_IMAGE_NAMES:
        try:
            out = _hidden_run(
                ["tasklist", "/FI", f"IMAGENAME eq {name}", "/NH"], timeout=5
            )
            text = (out.stdout or b"").decode("mbcs", errors="ignore")
            if name.lower() in text.lower():
                found.append(name)
        except Exception:
            continue
    return found


def pre_write_warning(db_path: str) -> str:
    """寫入前提示文字（不阻塞，僅提示）。"""
    msgs: list[str] = []
    procs = pime_running()
    if procs:
        msgs.append("偵測到 PIME 正在執行（" + "、".join(procs) + "），建議先切離新酷音輸入法或關閉 PIME 再寫入")
    wal = check_wal(db_path)
    if not wal.ok:
        msgs.append(wal.describe())
    if is_readonly(db_path):
        msgs.append("詞庫目前為唯讀，寫入會失敗，請先解除唯讀鎖")
    return "；".join(msgs)


PIME_RELOAD_HINT = (
    "PIME 無公開的可靠重載 API，請手動讓新酷音重新載入詞庫：\n"
    "1. 在工作列輸入法圖示上切換到其他輸入法，再切回新酷音（會重新載入使用者詞庫）。\n"
    "2. 若無效，開啟「PIME 設定」→ 停止服務後再啟動，或結束 PIMETextService.exe 後重新啟用新酷音。\n"
    "3. 部分版本需登出再登入才會完整重建詞庫快取。"
)


def reload_pime() -> tuple[bool, str]:
    """嘗試重啟 PIME 文字服務；失敗時回傳手動指引，不拋錯。"""
    if not IS_WINDOWS:
        return False, PIME_RELOAD_HINT
    procs = pime_running()
    if not procs:
        return False, "PIME 未在執行，無需重載。" + PIME_RELOAD_HINT
    killed: list[str] = []
    for name in procs:
        try:
            r = _hidden_run(["taskkill", "/IM", name, "/F"], timeout=5)
            if r.returncode == 0:
                killed.append(name)
        except Exception:
            continue
    if not killed:
        return False, "自動重載失敗（可能需要系統管理員權限）。\n" + PIME_RELOAD_HINT
    return True, "已結束 " + "、".join(killed) + "，切換輸入法即可重新載入詞庫。"