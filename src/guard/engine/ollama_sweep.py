"""[Experimental] 本機 Ollama 批次標記。

預設關閉；Base URL 可由環境變數 `CHEWINGGUARD_OLLAMA_URL` 或設定檔覆寫，
預設 `http://127.0.0.1:11434`。探測只認原生 `/api/tags`，不做位址猜測：
回應是 HTML 網頁（例如 Open WebUI 的 8080）或 401/403 一律歸類失敗並提示改用原生 API。
連不上時不阻塞主執行緒（探測與掃蕩都走 QThread），並回報實際探測位址與原因。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from typing import Mapping, Sequence
from urllib.parse import urlsplit

try:  # httpx 為可選依賴
    import httpx  # type: ignore
    _HAS_HTTPX = True
except Exception:  # pragma: no cover
    httpx = None  # type: ignore
    _HAS_HTTPX = False

try:
    from PySide6.QtCore import QThread, Signal
    _HAS_QT = True
except Exception:  # pragma: no cover
    QThread = object  # type: ignore
    Signal = None  # type: ignore
    _HAS_QT = False


ENV_BASE_URL = "CHEWINGGUARD_OLLAMA_URL"
DEFAULT_BASE_URL = "http://127.0.0.1:11434"
DEFAULT_MODEL = "qwen2.5:7b"
DEFAULT_TIMEOUT = 10.0
PROBE_TIMEOUT = 3.0
START_TIMEOUT = 120.0
START_POLL_INTERVAL = 0.5
MAX_BATCH = 20

# 探測失敗的分類代碼
KIND_REFUSED = "refused"        # 連線被拒：服務沒起
KIND_NOT_JSON = "not_json"      # 回應不是 JSON：打到網頁／代理前端
KIND_NO_MODELS = "no_models"    # 連得上但模型清單為空
KIND_HTTP_ERROR = "http_error"  # 非 200
KIND_AUTH = "auth"              # 401/403：需要驗證或非原生 API
KIND_TIMEOUT = "timeout"        # 連線逾時
KIND_NO_HTTPX = "no_httpx"
KIND_UNKNOWN = "unknown"
KIND_LAUNCH_FAILED = "launch_failed"

# 只掃原生 Ollama /api/tags 的本機候選位址（不猜 /ollama 代理路徑）
NATIVE_CANDIDATES: tuple[str, ...] = (
    "http://127.0.0.1:11434",
    "http://localhost:11434",
    "http://[::1]:11434",
)

# Windows 常見安裝路徑（PATH 找不到時依序檢查）
COMMON_EXE_PATHS: tuple[str, ...] = (
    r"%LOCALAPPDATA%\Programs\Ollama\ollama.exe",
    r"%PROGRAMFILES%\Ollama\ollama.exe",
    r"%PROGRAMFILES(X86)%\Ollama\ollama.exe",
)

SYSTEM_PROMPT = (
    "你是繁體中文（台灣）輸入法詞庫的審查員。使用者會給你一批由注音輸入法自動學習到的詞條。"
    "請判斷每個詞條是否為「誤學詞」——即使用者誤選字造成的碎片、錯字或無意義組合。"
    "只輸出 JSON 陣列，每項形如 {\"phrase\": \"...\", \"mislearned\": true/false, \"reason\": \"簡短原因\"}，"
    "不要輸出其他文字。"
)


def resolve_base_url(setting: str | None = None,
                     env: Mapping[str, str] | None = None) -> str:
    """解析 Ollama Base URL：環境變數 > 設定檔 > 預設值。"""
    environ = os.environ if env is None else env
    value = (environ.get(ENV_BASE_URL) or setting or DEFAULT_BASE_URL).strip()
    if not value:
        value = DEFAULT_BASE_URL
    if "://" not in value:
        value = "http://" + value
    return value.rstrip("/")


@dataclass
class ProbeResult:
    ok: bool
    base_url: str
    models: list[str] = field(default_factory=list)
    error: str = ""
    hint: str = ""
    kind: str = ""  # refused / not_json / no_models / http_error / timeout / ...


@dataclass
class WakeGate:
    """單次喚醒冷卻與狀態鎖，避免失敗後反覆彈出啟動確認。"""

    cooldown_sec: float = 60.0
    _last_started: float | None = None
    _in_progress: bool = False

    @property
    def in_progress(self) -> bool:
        return self._in_progress

    def can_prompt(self, now: float | None = None) -> bool:
        if self._in_progress:
            return False
        if self._last_started is None:
            return True
        current = time.monotonic() if now is None else now
        return current >= self._last_started + self.cooldown_sec

    def begin(self, now: float | None = None) -> bool:
        if not self.can_prompt(now):
            return False
        self._in_progress = True
        self._last_started = time.monotonic() if now is None else now
        return True

    def finish(self) -> None:
        self._in_progress = False


def is_local_base_url(base_url: str) -> bool:
    """判斷位址是否指向本機；只有本機位址才提示可由本工具啟動服務。"""
    try:
        host = urlsplit(base_url).hostname or ""
    except ValueError:
        return False
    return host in ("127.0.0.1", "localhost", "::1")


def validate_base_url(value: str) -> tuple[bool, str]:
    """檢查 Base URL 合法性；回傳 (是否合法, 正規化位址或錯誤說明)。

    只接受 http/https、必須有主機名稱，連接埠必須是 1–65535 的純數字。
    `http://127.0.0.1:8080p` 這類尾端夾雜字母的輸入會在解析連接埠時被擋下。
    """
    raw = (value or "").strip()
    if not raw:
        return False, "位址不可為空"
    candidate = raw if "://" in raw else "http://" + raw
    try:
        parts = urlsplit(candidate)
        port = parts.port
    except ValueError as exc:
        return False, f"位址格式不正確：{exc}"
    if parts.scheme not in ("http", "https"):
        return False, f"只支援 http 或 https，目前為「{parts.scheme}」"
    if not parts.hostname:
        return False, "缺少主機名稱"
    if port is not None and not (1 <= port <= 65535):
        return False, f"連接埠 {port} 超出 1–65535 範圍"
    return True, candidate.rstrip("/")


def find_ollama_executable(extra_paths: Sequence[str] = ()) -> str | None:
    """先查 PATH，再查 Windows 常見安裝路徑；找不到回傳 None。"""
    exe = shutil.which("ollama")
    if exe:
        return exe
    candidates = list(COMMON_EXE_PATHS) + list(extra_paths)
    for raw in candidates:
        path = os.path.expandvars(raw)
        if path and os.path.isfile(path):
            return path
    return None


def build_serve_command(exe: str) -> list[str]:
    """組裝啟動指令；固定為 `ollama serve`，不帶其他參數。"""
    return [exe, "serve"]


def launch_ollama_serve(exe: str) -> bool:
    """以隱藏視窗、非阻塞方式拉起 `ollama serve`；不接管輸出、不等它結束。"""
    if os.name != "nt":
        return False
    flags = (getattr(subprocess, "DETACHED_PROCESS", 0)
             | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
             | getattr(subprocess, "CREATE_NO_WINDOW", 0))
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = 0  # SW_HIDE，連子程序的主控台視窗也隱藏
    try:
        subprocess.Popen(
            build_serve_command(exe),
            creationflags=flags,
            startupinfo=startupinfo,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
    except OSError:
        return False
    return True


def find_running_processes() -> list[str]:
    """回傳本機正在執行的 ollama / llama-server 映像名稱（只查行程，不發網路請求）。"""
    if os.name != "nt":
        return []
    found: list[str] = []
    for image in ("ollama.exe", "llama-server.exe"):
        try:
            proc = subprocess.run(
                ["tasklist", "/FI", f"IMAGENAME eq {image}", "/NH"],
                capture_output=True, text=True, timeout=3,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            continue
        if image in (proc.stdout or "").lower():
            found.append(image)
    return found


def is_service_running() -> bool:
    """檢查本機是否已有 ollama / llama-server 行程在執行（只查行程，不發網路請求）。"""
    return bool(find_running_processes())


def find_candidate_endpoints(timeout: float = PROBE_TIMEOUT) -> list[ProbeResult]:
    """只探測原生 Ollama /api/tags 的本機候選；回傳可用端點（不做 /ollama 猜測）。"""
    found: list[ProbeResult] = []
    for candidate in NATIVE_CANDIDATES:
        res = _probe_one(candidate, timeout)
        if res.ok:
            found.append(res)
    return found


def wait_for_tags(base_url: str, timeout: float = START_TIMEOUT,
                  interval: float = START_POLL_INTERVAL,
                  should_cancel=None) -> ProbeResult:
    """背景輪詢 /api/tags 直到就緒、逾時或被取消；只發 HTTP，不碰 SQLite。"""
    deadline = time.monotonic() + timeout
    last = ProbeResult(False, base_url, kind=KIND_TIMEOUT, error="等待 Ollama 啟動逾時")
    while True:
        if should_cancel is not None and should_cancel():
            return ProbeResult(False, base_url, kind=KIND_TIMEOUT, error="已取消喚醒")
        last = _probe_one(base_url, PROBE_TIMEOUT)
        if last.ok:
            return last
        if last.kind not in (KIND_REFUSED, KIND_TIMEOUT):
            return last
        if time.monotonic() >= deadline:
            last.kind = KIND_TIMEOUT
            last.error = f"{last.error or '連線失敗'}（已等待 {timeout:.0f} 秒）"
            return last
        time.sleep(interval)


@dataclass
class SweepResult:
    phrase: str
    mislearned: bool
    reason: str = ""
    bopomofo: str = ""


class OllamaSweeper:
    """同步客户端；UI 端請透過 SweepWorker 在背景執行緒呼叫。"""

    def __init__(
        self,
        base_url: str | None = None,
        model: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        cache: dict | None = None,
    ):
        self.base_url = resolve_base_url(base_url)
        self.model = model or DEFAULT_MODEL
        self.timeout = timeout
        self._cache: dict = cache if cache is not None else {}
        self.cache_hits = 0
        self.failed_batches = 0
        self.batches_attempted = 0
        self.last_error = ""
        self.aborted = False

    # -------------------------------------------------------- 可用性

    def probe(self) -> ProbeResult:
        """探測原生 /api/tags；失敗直接回報分類，不做位址猜測。"""
        if not _HAS_HTTPX:
            return ProbeResult(False, self.base_url, error="未安裝 httpx（pip install httpx）",
                               hint="安裝 httpx 後重試，或維持純評分器模式。")
        return _probe_one(self.base_url, self.timeout)

    def available(self) -> bool:
        return self.probe().ok

    def list_models(self) -> list[str]:
        return self.probe().models

    # -------------------------------------------------------- 標記

    def classify(self, items: Sequence[object], batch_size: int = MAX_BATCH) -> list[SweepResult]:
        """批次標記；支援 (詞彙, 注音) 或純詞彙，結果按鍵快取以減少重複呼叫。"""
        if not _HAS_HTTPX or not items:
            return []
        batch_size = max(1, min(int(batch_size), MAX_BATCH))
        results: list[SweepResult] = []
        pending: list[tuple[str, str]] = []
        for raw in items:
            if isinstance(raw, (tuple, list)) and len(raw) >= 2:
                phrase, bopomofo = str(raw[0] or ""), str(raw[1] or "")
            else:
                phrase, bopomofo = str(raw or ""), ""
            if not phrase:
                continue
            cached = self._cache.get((phrase, bopomofo))
            if cached is not None:
                self.cache_hits += 1
                results.append(cached)
            else:
                pending.append((phrase, bopomofo))

        consecutive = 0
        for i in range(0, len(pending), batch_size):
            chunk = pending[i : i + batch_size]
            self.batches_attempted += 1
            payload = {
                "model": self.model,
                "prompt": "詞條清單：\n" + "\n".join(f"- {p}" for p, _ in chunk),
                "system": SYSTEM_PROMPT,
                "stream": False,
                "format": "json",
                "options": {"temperature": 0},
            }
            try:
                resp = httpx.post(
                    f"{self.base_url}/api/generate", json=payload, timeout=self.timeout
                )
                if resp.status_code != 200:
                    self._note_failure(f"HTTP {resp.status_code}")
                    consecutive += 1
                else:
                    text = resp.json().get("response", "")
                    known = dict(chunk)
                    parsed = self._parse(text, list(known))
                    if not parsed:
                        # 模型回非 JSON 或空陣列：不寫快取、計入失敗批次，便於診斷。
                        self._note_failure("回應解析為空（非 JSON 或空陣列）")
                        consecutive += 1
                    else:
                        consecutive = 0
                        for item in parsed:
                            item.bopomofo = known.get(item.phrase, "")
                            # 快取鍵一律取輸入端的（詞彙＋注音）；模型若回顯改寫過的詞，
                            # 不寫入快取，避免下次用原詞查詢時永遠 miss。
                            if item.phrase in known:
                                self._cache[(item.phrase, item.bopomofo)] = item
                            results.append(item)
            except httpx.TimeoutException:
                self._note_failure(f"請求逾時（{self.timeout:g}s）")
                consecutive += 1
            except Exception as exc:
                self._note_failure(f"{type(exc).__name__}: {exc}"[:80])
                consecutive += 1
            # 連續兩批失敗且仍有後續批次：視為服務不可用，停止硬跑。
            if consecutive >= 2 and i + batch_size < len(pending):
                self.aborted = True
                break
        return results

    def _note_failure(self, reason: str) -> None:
        """記錄失敗批次與第一筆失敗原因，供 UI 明確顯示。"""
        self.failed_batches += 1
        if not self.last_error:
            self.last_error = reason

    @staticmethod
    def _parse(text: str, chunk: Sequence[str]) -> list[SweepResult]:
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            try:
                start, end = text.index("["), text.rindex("]") + 1
                data = json.loads(text[start:end])
            except Exception:
                return []
        if isinstance(data, dict):
            data = data.get("items") or data.get("results") or []
        out: list[SweepResult] = []
        for item in data if isinstance(data, list) else []:
            if not isinstance(item, dict):
                continue
            phrase = str(item.get("phrase", "")).strip()
            if not phrase:
                continue
            out.append(
                SweepResult(
                    phrase=phrase,
                    mislearned=bool(item.get("mislearned")),
                    reason=str(item.get("reason", ""))[:80],
                )
            )
        return out


def classify_probe_response(status_code: int, content_type: str, body: str,
                           base_url: str = "") -> ProbeResult:
    """將 HTTP 回應分類；HTML 200 一律視為 not_json，401/403 視為需驗證。"""
    url = base_url.rstrip("/")
    if status_code in (401, 403):
        return ProbeResult(False, url, kind=KIND_AUTH,
                           error=f"HTTP {status_code}",
                           hint="此端點需要驗證，或不是原生 Ollama API；"
                                "請改用原生位址（預設 http://127.0.0.1:11434）。")
    if status_code != 200:
        return ProbeResult(False, url, kind=KIND_HTTP_ERROR,
                           error=f"HTTP {status_code}")
    ctype = (content_type or "").lower()
    text = body or ""
    head = text.lstrip()[:200].lower()
    if "text/html" in ctype or head.startswith("<!doctype html") or head.startswith("<html"):
        return ProbeResult(False, url, kind=KIND_NOT_JSON,
                           error="回應是 HTML 網頁，不是 Ollama API",
                           hint="此位址是網頁或代理前端（例如 Open WebUI 的 8080）；"
                                "請改用原生 Ollama API（預設 http://127.0.0.1:11434）。")
    try:
        data = json.loads(text)
    except Exception as exc:
        return ProbeResult(False, url, kind=KIND_NOT_JSON,
                           error=f"回應非 JSON（{exc}）",
                           hint="此位址回應的不是 Ollama API；"
                                "請改用原生位址（預設 http://127.0.0.1:11434）。")
    if not isinstance(data, dict):
        return ProbeResult(False, url, kind=KIND_NOT_JSON,
                           error="回應不是 Ollama 的 JSON 物件")
    models = [str(m.get("name", "")) for m in data.get("models", []) if m.get("name")]
    if not models:
        return ProbeResult(False, url, kind=KIND_NO_MODELS, error="連線成功但模型清單為空",
                           hint="先執行 `ollama pull qwen2.5:7b` 或改用其他已下載模型。")
    return ProbeResult(True, url, models=models)


def _probe_one(base_url: str, timeout: float) -> ProbeResult:
    url = base_url.rstrip("/")
    if not _HAS_HTTPX:
        return ProbeResult(False, url, kind=KIND_NO_HTTPX,
                           error="未安裝 httpx（pip install httpx）")
    try:
        resp = httpx.get(f"{url}/api/tags", timeout=min(PROBE_TIMEOUT, timeout))
    except httpx.ConnectError as exc:
        return ProbeResult(False, url, kind=KIND_REFUSED,
                           error=f"連線被拒（{type(exc).__name__}: {exc}）",
                           hint="該位址沒有服務在監聽，Ollama 可能尚未啟動。")
    except Exception as exc:
        kind = KIND_TIMEOUT if isinstance(exc, httpx.TimeoutException) else KIND_UNKNOWN
        return ProbeResult(False, url, kind=kind, error=f"{type(exc).__name__}: {exc}")
    return classify_probe_response(
        resp.status_code,
        resp.headers.get("content-type") or "",
        resp.text or "",
        url,
    )


if _HAS_QT:

    class ProbeWorker(QThread):
        """背景探測模型清單，避免勾選時阻塞主執行緒。"""

        finished_ok = Signal(object)

        def __init__(self, base_url: str, timeout: float = DEFAULT_TIMEOUT, parent=None):
            super().__init__(parent)
            self._sweeper = OllamaSweeper(base_url=base_url, timeout=timeout)

        def run(self) -> None:  # pragma: no cover - 需 Qt 事件迴圈
            try:
                self.finished_ok.emit(self._sweeper.probe())
            except Exception as exc:
                self.finished_ok.emit(ProbeResult(False, self._sweeper.base_url,
                                                  error=str(exc)))

    class StartWorker(QThread):
        """背景拉起 ollama serve 並輪詢 /api/tags；只發 HTTP，不碰 SQLite。"""

        finished_ok = Signal(object)

        def __init__(self, exe: str, base_url: str,
                     timeout: float = START_TIMEOUT, parent=None):
            super().__init__(parent)
            self._exe = exe
            self._base_url = base_url
            self._timeout = timeout
            self._cancel = False

        def cancel(self) -> None:
            """請求取消喚醒；輪詢迴圈會在下一次檢查時結束。"""
            self._cancel = True

        def run(self) -> None:  # pragma: no cover - 需 Qt 事件迴圈
            if not launch_ollama_serve(self._exe):
                self.finished_ok.emit(ProbeResult(
                    False, self._base_url, kind=KIND_LAUNCH_FAILED,
                    error=f"無法啟動程序：{self._exe} serve"))
                return
            self.finished_ok.emit(wait_for_tags(
                self._base_url, self._timeout,
                should_cancel=lambda: self._cancel))

    class SweepWorker(QThread):
        """背景執行緒：不阻塞主執行緒。"""

        progress = Signal(int, int)
        finished_ok = Signal(list)
        failed = Signal(str)

        def __init__(self, sweeper: OllamaSweeper, phrases: Sequence[str], parent=None):
            super().__init__(parent)
            self._sweeper = sweeper
            self._phrases = list(phrases)
            self._cancel = False

        def cancel(self) -> None:
            """請求取消；目前批次結束後不再送出新批次。"""
            self._cancel = True
            self._sweeper.aborted = True

        def run(self) -> None:  # pragma: no cover - 需 Qt 事件迴圈
            try:
                if not self._sweeper.available():
                    self.failed.emit("本機 Ollama 未啟動或無可用模型")
                    return
                total = len(self._phrases)
                collected: list[SweepResult] = []
                step = MAX_BATCH
                total_batches = max(1, (total + step - 1) // step)
                for idx, i in enumerate(range(0, total, step), start=1):
                    if self._cancel:
                        break
                    chunk = self._phrases[i : i + step]
                    collected.extend(self._sweeper.classify(chunk))
                    self.progress.emit(idx, total_batches)
                    if getattr(self._sweeper, "aborted", False):
                        break
                self.finished_ok.emit(collected)
            except Exception as exc:  # pragma: no cover
                self.failed.emit(str(exc))