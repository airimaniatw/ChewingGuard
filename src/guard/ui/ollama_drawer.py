"""ChewingGuard V1.0 Ollama 抽屜：位址、測試連線、模型、逾時、喚醒狀態。

設計重點：
- 連線設定收進抽屜，主畫面只保留明確的「AI 複核已圈選」與進度條。
- 「測試連線」只回報連線狀態，不觸發 AI 掃蕩；失敗時顯示首因與實際URL。
- 喚醒採單次鎖＋冷卻期＋隱藏主控台，冷啟動期間禁止重複拉起或重彈確認框。
"""

from __future__ import annotations

import os
import time

from PySide6.QtCore import QSettings, Qt, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from guard.engine import ollama_sweep
from guard.engine.ollama_sweep import OllamaSweeper, ProbeWorker, StartWorker, WakeGate

URL_KEY = "ollama/base_url"
TIMEOUT_KEY = "ollama/timeout_s"
DEFAULT_TIMEOUT = 30
WAKE_COOLDOWN_SEC = 60.0


class OllamaDrawer(QWidget):
    """可收合的連線設定面板；只負責連線與喚醒，不直接發動掃蕩。"""

    probe_succeeded = Signal(object)
    probe_failed = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.settings = QSettings("ChewingGuard", "ChewingGuard")
        self.base_url = ollama_sweep.resolve_base_url(
            str(self.settings.value(URL_KEY, "") or "")
        )
        try:
            saved = int(self.settings.value(TIMEOUT_KEY, DEFAULT_TIMEOUT) or DEFAULT_TIMEOUT)
        except (TypeError, ValueError):
            saved = DEFAULT_TIMEOUT
        self.timeout_s = float(max(5, min(300, saved)))
        self._wake_gate = WakeGate(cooldown_sec=WAKE_COOLDOWN_SEC)
        self.probe_worker = None
        self.start_worker = None
        self._wake_started = 0.0

        form = QFormLayout(self)
        form.setContentsMargins(8, 6, 8, 6)
        form.setSpacing(6)

        self.url_edit = QLineEdit(self.base_url, self)
        self.url_edit.setMinimumWidth(140)
        self.url_edit.setMaximumWidth(240)
        self.url_edit.setSizePolicy(QSizePolicy.Policy.Ignored,
                                     QSizePolicy.Policy.Fixed)
        self.url_edit.setToolTip("僅支援原生 Ollama /api/tags，預設 http://127.0.0.1:11434")
        form.addRow("Base URL", self.url_edit)

        self.timeout_spin = QSpinBox(self)
        self.timeout_spin.setRange(5, 300)
        self.timeout_spin.setSuffix(" 秒")
        self.timeout_spin.setValue(int(self.timeout_s))
        self.timeout_spin.setToolTip("單次推論逾時；冷啟動建議 60–120 秒")
        self.timeout_spin.valueChanged.connect(self._on_timeout_changed)
        form.addRow("推論逾時", self.timeout_spin)

        self.model_combo = QComboBox(self)
        self.model_combo.setEnabled(False)
        self.model_combo.setMinimumWidth(0)
        self.model_combo.setMaximumWidth(240)
        self.model_combo.setSizePolicy(QSizePolicy.Policy.Ignored,
                                       QSizePolicy.Policy.Fixed)
        self.model_combo.setToolTip("探測成功後載入本機模型清單")
        form.addRow("模型", self.model_combo)

        row = QHBoxLayout()
        row.setSpacing(8)
        self.test_btn = QPushButton("測試連線", self)
        self.test_btn.setFixedWidth(100)
        self.test_btn.setMinimumHeight(30)
        self.test_btn.setToolTip("僅測試連線，未執行 AI 掃蕩")
        self.test_btn.clicked.connect(self.test_connection)
        row.addWidget(self.test_btn)

        self.state_label = QLabel("Ollama：待探測", self)
        self.state_label.setObjectName("subtle")
        self.state_label.setWordWrap(True)
        self.state_label.setMinimumWidth(0)
        self.state_label.setSizePolicy(QSizePolicy.Policy.Ignored,
                                       QSizePolicy.Policy.Preferred)
        self.state_label.setToolTip("Ollama：待探測")
        row.addWidget(self.state_label, 1)
        form.addRow(row)

    def _state(self, text: str) -> str:
        """設定狀態文字：自動換行，完整訊息同步放 toolTip，避免撐寬側欄。"""
        self.state_label.setText(text)
        self.state_label.setToolTip(text)
        return text

    @property
    def in_progress(self) -> bool:
        return self._wake_gate.in_progress

    def make_sweeper(self, cache: dict) -> OllamaSweeper:
        model = self.model_combo.currentText() or ollama_sweep.DEFAULT_MODEL
        return OllamaSweeper(self.base_url, model,
                             timeout=self.timeout_s, cache=cache)

    def _on_timeout_changed(self, value: int) -> None:
        self.timeout_s = float(max(5, min(300, int(value))))
        self.settings.setValue(TIMEOUT_KEY, self.timeout_s)

    def test_connection(self) -> None:
        """只測連線、不掃蕩；失敗且為本機位址時才提供一次性喚醒。"""
        if not self.test_btn.isEnabled():
            return
        ok, url = ollama_sweep.validate_base_url(self.url_edit.text())
        if not ok:
            self._state(f"Ollama：位址無效（{url}），未送出探測")
            QMessageBox.warning(self, "Ollama 位址無效",
                                f"輸入位址：{self.url_edit.text()}\n原因：{url}")
            return
        self.base_url = url
        self.url_edit.setText(url)
        self.settings.setValue(URL_KEY, url)
        self.test_btn.setEnabled(False)
        self.test_btn.setText("測試中…")
        self._state(f"Ollama：探測中（{url}）")
        self.probe_worker = ProbeWorker(url, parent=self)
        self.probe_worker.finished_ok.connect(
            lambda r: self._on_probe_done(r, allow_wake=True))
        self.probe_worker.start()

    def _on_probe_done(self, result, *, allow_wake: bool = False) -> None:
        self.test_btn.setText("測試連線")
        self.test_btn.setEnabled(True)
        if not result.ok:
            self.model_combo.clear()
            self.model_combo.setEnabled(False)
            reason = result.error or getattr(result, "hint", "") or "未知原因"
            if allow_wake and ollama_sweep.is_local_base_url(result.base_url):
                self._offer_wake(result, reason)
            else:
                self._state(f"Ollama：連線失敗（{reason}）")
                self.probe_failed.emit(reason)
            return
        self.base_url = result.base_url
        self.url_edit.setText(result.base_url)
        self.settings.setValue(URL_KEY, result.base_url)
        self.model_combo.blockSignals(True)
        self.model_combo.clear()
        self.model_combo.addItems(result.models)
        self.model_combo.blockSignals(False)
        self.model_combo.setEnabled(bool(result.models))
        self._state(
            f"Ollama：就緒（{result.base_url}，{len(result.models)} 個模型）"
        )
        self.probe_succeeded.emit(result)

    def _offer_wake(self, result, reason: str) -> None:
        if self.in_progress:
            self._state("Ollama：喚醒中，請稍候（不重複啟動）")
            return
        if not self._wake_gate.can_prompt():
            self._state("Ollama：喚醒冷卻中（維持純評分器模式）")
            self.probe_failed.emit("喚醒冷卻中")
            return
        exe = ollama_sweep.find_ollama_executable()
        if not exe or ollama_sweep.is_service_running():
            self._state(f"Ollama：連線失敗（{reason}）")
            self.probe_failed.emit(reason)
            return
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle("本機 Ollama 未就緒")
        box.setInformativeText(
            f"探測位址：{result.base_url}\n原因：{reason}\n\n是否啟動本機 Ollama 服務？")
        wake_btn = box.addButton("啟動 Ollama 服務", QMessageBox.ButtonRole.ActionRole)
        box.addButton("維持純評分", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if box.clickedButton() is wake_btn:
            self.start_wake(exe, result.base_url)
        else:
            self.probe_failed.emit("使用者維持純評分")

    def start_wake(self, exe: str, base_url: str) -> bool:
        """單次鎖啟動；重複呼叫直接忽略，不重彈確認框。"""
        if not self._wake_gate.begin():
            self._state("Ollama：喚醒中或冷卻中（不重複啟動）")
            return False
        self._wake_started = time.monotonic()
        self.test_btn.setEnabled(False)
        self._state("Ollama：喚醒中／載入模型中（已等 0s）")
        self.start_worker = StartWorker(exe, base_url, parent=self)
        self.start_worker.finished_ok.connect(
            lambda r: self._on_probe_done(r, allow_wake=False))
        self.start_worker.start()
        return True

    def tick_wake(self) -> None:
        if not self.in_progress:
            return
        waited = int(time.monotonic() - self._wake_started)
        self._state(f"Ollama：喚醒中／載入模型中（已等 {waited}s）")

    def cancel_wake(self) -> None:
        if not self.in_progress:
            return
        worker = self.start_worker
        if worker is not None:
            worker.cancel()
        self._wake_gate.finish()
        self.test_btn.setEnabled(True)
        self._state("Ollama：已取消喚醒，維持純評分器模式")
