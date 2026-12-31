"""ChewingGuard V1.0 主視窗：分區工具列、7 欄虛擬表、Baseline／Delta、發亮引導。

不修改 userphrase_v1 schema、靜態詞庫與 undo_journal.jsonl 契約；
零跨連線 QThread 觸碰 SQLite；排序／篩選在 model 內完成，維持 4.4 萬筆虛擬化。
"""

from __future__ import annotations

import os
import sqlite3
import time
from typing import Any

from PySide6.QtCore import (
    QAbstractTableModel, QEvent, QItemSelection, QItemSelectionModel, QModelIndex,
    QRect, QSettings, Qt, QTimer, Signal,
)
from PySide6.QtGui import (
    QBrush, QColor, QFont, QIcon, QKeySequence, QPainter, QPen, QShortcut,
)
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QFrame, QHBoxLayout, QHeaderView,
    QLabel, QLineEdit, QMainWindow, QMessageBox, QProgressBar, QPushButton,
    QScrollArea, QSizePolicy, QSplitter, QStyle, QStyledItemDelegate,
    QTableView, QVBoxLayout, QWidget,
)

from guard.db import snapshot_diff, writer
from guard.engine import ollama_sweep, scorer
from guard.engine.fragment_scan import FragmentHit, FragmentScanWorker, scan_fragments
from guard.engine.ollama_sweep import SweepWorker
from guard.engine.undo_journal import UndoJournal
from guard import app as cg_app
from guard.engine import flow_state
from guard.ui import theme
from guard.db import whitelist
from guard.ui.ollama_drawer import OllamaDrawer

_UI_DIR = os.path.dirname(os.path.abspath(__file__))
GUARD_DIR = os.path.dirname(_UI_DIR)
PROJECT_ROOT = os.path.dirname(os.path.dirname(GUARD_DIR))
SNAPSHOT_DIR = os.path.join(PROJECT_ROOT, "snapshots")
JOURNAL_PATH = os.environ.get(
    "CHEWINGGUARD_JOURNAL", os.path.join(PROJECT_ROOT, "undo_journal.jsonl"))
ASSETS_DIR = os.path.join(GUARD_DIR, "assets")

COL_PHRASE, COL_BOPOMOFO, COL_FREQ, COL_LEN, COL_CLOCK, COL_STATUS, COL_ACTION = range(7)
HEADERS = ["詞彙", "注音", "頻率", "字數", "時鐘", "狀態", "單詞操作"]
SORT_FIELDS = {
    "phrase": COL_PHRASE,
    "bopomofo": COL_BOPOMOFO,
    "freq": COL_FREQ,
    "len": COL_LEN,
    "clock": COL_CLOCK,
    "status": COL_STATUS,
}
FIELD_FOR_COL = {col: field for field, col in SORT_FIELDS.items()}
DEFAULT_COLUMN_WIDTHS = {
    COL_PHRASE: 200, COL_BOPOMOFO: 200, COL_FREQ: 80, COL_LEN: 64,
    COL_CLOCK: 160, COL_ACTION: 196,
}
MIN_SECTION_SIZE = 48
HEADER_TIPS = {
    COL_PHRASE: "詞彙：新酷音使用者詞庫中的詞條本體",
    COL_BOPOMOFO: "注音：由 phone_0..phone_10 位元打包還原；未知組合顯示 [RAW:0x....]",
    COL_FREQ: "頻率：user_freq 使用次數；0 表示匯入或尚未累加計數之既有詞條",
    COL_LEN: "字數：len(詞彙)，≥6 字多為整句誤併，建議優先複核",
    COL_CLOCK: "時鐘：libchewing 邏輯時鐘計數（非 Unix 時間戳），可用於增量比較",
    COL_STATUS: "狀態：規則評分等級、● 已圈選、AI 複核標記與受保護標記",
    COL_ACTION: "單詞操作：左為刪除、右為加黑名單（皆為待寫入，需按④儲存寫入）",
}
HEADER_STATE_KEY = "ui/header_state"
THEME_KEY = "ui/theme"
FONT_KEY = "ui/font_px"
GLOW_OBJECT_NAME = "guide_glow"
BTN_HEIGHT = theme.BTN_HEIGHT


class GuardTableModel(QAbstractTableModel):
    """8 欄虛擬化模型；Baseline/Delta 篩選與三軸排序全在 model 內完成。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.schema: writer.SchemaInfo | None = None
        self._rows: list[Any] = []
        self._view: list[int] = []
        self._scores: dict[int, scorer.ScoreResult] = {}
        self._picked: set[Any] = set()
        self._marks: dict[Any, str] = {}
        self._baseline: flow_state.Baseline | None = None
        self._mode = "all"
        self._filter_text = ""
        self._sort_field = "clock"
        self._sort_asc = False
        self._whitelist: frozenset[str] = scorer.DEFAULT_WHITELIST
        self._protected: set[str] = set()
        self._preset = scorer.preset(scorer.PRESET_CONSERVATIVE)
        self._ctx: scorer.ScoreContext | None = None

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._view)

    def columnCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(HEADERS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation != Qt.Orientation.Horizontal:
            return None
        if not 0 <= section < len(HEADERS):
            return None
        if role == Qt.DisplayRole:
            return HEADERS[section]
        if role == Qt.ToolTipRole:
            return HEADER_TIPS.get(section, "")
        return None

    def set_data(self, schema: writer.SchemaInfo, rows) -> None:
        self.beginResetModel()
        self.schema = schema
        self._rows = list(rows)
        self._scores = {}
        self._picked = set()
        self._marks = {}
        self._ctx = None
        self._sort()
        self._apply_view()
        self.endResetModel()

    def set_baseline(self, baseline: flow_state.Baseline | None) -> None:
        self._baseline = baseline
        self.refresh_view()

    def set_mode(self, mode: str) -> None:
        self._mode = mode
        self.refresh_view()

    def set_filter(self, text: str) -> None:
        self._filter_text = text.strip().lower()
        self.refresh_view()

    def set_preset(self, name: str) -> None:
        self._preset = scorer.preset(name)
        self.start_scoring()

    def start_scoring(self) -> None:
        if self.schema is None:
            return
        self._scores = {}
        self._ctx = scorer.build_context(
            self._rows, self.schema,
            whitelist=self._whitelist, **self._preset.context_kwargs())
        self._score_chunk(0)

    def _score_chunk(self, start: int, step: int = 3000) -> None:
        end = min(start + step, len(self._rows))
        schema = self.schema
        for i in range(start, end):
            r = self._rows[i]
            self._scores[id(r)] = scorer.score_row(
                schema.phrase_of(r), schema.bopomofo_of(r),
                schema.freq_of(r), schema.time_tick_of(r), self._ctx,
                schema.user_freq_of(r),
            )
        if end < len(self._rows):
            QTimer.singleShot(0, lambda: self._score_chunk(end, step))
        elif self.rowCount():
            self.dataChanged.emit(
                self.index(0, COL_STATUS), self.index(self.rowCount() - 1, COL_STATUS),
                [Qt.DisplayRole, Qt.ForegroundRole, Qt.ToolTipRole])

    def set_picked(self, hits) -> None:
        self._picked = {h.rowid for h in hits}
        self.refresh_view()

    def set_protected(self, phrases) -> None:
        """受保護詞條只存在獨立設定檔，不寫入 SQLite schema。"""
        self._protected = {str(p).strip() for p in phrases if str(p).strip()}
        self.refresh_view()

    def protected_phrases(self) -> set[str]:
        return set(self._protected)

    def invert_visible_picked(self) -> int:
        """僅反選目前篩選後的可見列，不動被過濾掉的詞條。"""
        if self.schema is None:
            return 0
        changed = 0
        for idx in self._view:
            row = self._rows[idx]
            rid = writer.rowid_of(row)
            if self.schema.phrase_of(row) in self._protected:
                continue
            if rid in self._picked:
                self._picked.discard(rid)
            else:
                self._picked.add(rid)
                changed += 1
        self.refresh_view()
        return changed

    def clear_picked(self) -> None:
        self._picked = set()
        self.refresh_view()

    def picked_rowids(self) -> list[Any]:
        return list(self._picked)

    def mark_rows(self, marks: dict[Any, str]) -> None:
        self._marks.update(marks)
        self.refresh_view()

    def view_rows_for(self, rowids) -> list[int]:
        wanted = set(rowids)
        return [i for i, idx in enumerate(self._view)
                if writer.rowid_of(self._rows[idx]) in wanted]

    def row_at(self, view_row: int) -> Any | None:
        return self._rows[self._view[view_row]] if 0 <= view_row < len(self._view) else None

    def rowid_at(self, view_row: int) -> Any:
        row = self.row_at(view_row)
        return writer.rowid_of(row) if row is not None else None

    def take_rowids(self, rowids) -> list[Any]:
        wanted = set(rowids)
        taken, keep = [], []
        for r in self._rows:
            (taken if writer.rowid_of(r) in wanted else keep).append(r)
        if taken:
            self.beginResetModel()
            self._rows = keep
            self._apply_view()
            self.endResetModel()
        return taken

    def candidate_triples(self) -> list[tuple[str, str, Any]]:
        if self.schema is None:
            return []
        out, seen = [], set()
        for rid in self._picked:
            for r in self._rows:
                if writer.rowid_of(r) != rid:
                    continue
                phrase = self.schema.phrase_of(r)
                bopo = self.schema.bopomofo_of(r)
                if phrase in self._protected:
                    break
                if phrase and (phrase, bopo) not in seen:
                    seen.add((phrase, bopo))
                    out.append((phrase, bopo, rid))
                break
        return out

    def _sort_key(self, row: Any, field: str):
        schema = self.schema
        if field == "phrase":
            return schema.phrase_of(row).lower()
        if field == "bopomofo":
            return schema.bopomofo_of(row)
        if field == "freq":
            return (schema.user_freq_of(row), schema.freq_of(row))
        if field == "len":
            return (len(schema.phrase_of(row)), schema.phrase_of(row).lower())
        if field == "clock":
            t = schema.time_tick_of(row)
            return -1 if t is None else t
        if field == "status":
            res = self._scores.get(id(row))
            return res.score if res else -1
        return 0

    def _sort(self) -> None:
        if self.schema is None:
            return
        self._rows.sort(key=lambda r: self._sort_key(r, self._sort_field),
                        reverse=not self._sort_asc)

    def sort_by_field(self, field: str, ascending: bool = True) -> None:
        if field not in SORT_FIELDS:
            return
        self._sort_field = field
        self._sort_asc = ascending
        self.beginResetModel()
        self._sort()
        self._apply_view()
        self.endResetModel()

    def _apply_view(self) -> None:
        view = []
        schema = self.schema
        for i, r in enumerate(self._rows):
            if schema is None:
                break
            rid = writer.rowid_of(r)
            if self._mode == "picked" and rid not in self._picked:
                continue
            if self._mode == "delta" and self._baseline is not None:
                if not flow_state.is_delta_row(r, schema, self._baseline):
                    continue
            if self._mode == "ai" and self._marks.get(rid) != "AI 建議刪":
                continue
            if self._filter_text:
                if (self._filter_text not in schema.phrase_of(r).lower()
                        and self._filter_text not in schema.bopomofo_of(r).lower()):
                    continue
            view.append(i)
        self._view = view

    def refresh_view(self) -> None:
        self.beginResetModel()
        self._apply_view()
        self.endResetModel()

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole):
        if not index.isValid() or self.schema is None:
            return None
        row = self._rows[self._view[index.row()]]
        col, rid = index.column(), writer.rowid_of(row)
        score = self._scores.get(id(row))
        if role == Qt.DisplayRole:
            if col == COL_PHRASE:
                return self.schema.phrase_of(row)
            if col == COL_BOPOMOFO:
                return self.schema.bopomofo_of(row) or "—"
            if col == COL_FREQ:
                return str(self.schema.freq_of(row))
            if col == COL_LEN:
                return str(len(self.schema.phrase_of(row)))
            if col == COL_CLOCK:
                return str(self.schema.time_tick_of(row) if self.schema.time_tick_of(row) is not None else "—")
            if col == COL_STATUS:
                phrase = self.schema.phrase_of(row)
                if phrase in self._protected:
                    label = "受保護"
                else:
                    label = score.short() if score else "—"
                if rid in self._picked:
                    label = f"● {label}"
                mark = self._marks.get(rid)
                return f"{label} · {mark}" if mark else label
            return ""
        if role == Qt.TextAlignmentRole:
            if col in (COL_FREQ, COL_LEN, COL_CLOCK, COL_STATUS):
                return int(Qt.AlignCenter)
            return int(Qt.AlignVCenter | Qt.AlignLeft)
        if role == Qt.ForegroundRole:
            if col == COL_STATUS and score:
                if score.score >= 75:
                    return QColor("#E06C6C")
                if score.score >= 55:
                    return QColor("#D9A25F")
                return QColor("#C9B45E")
        if role == Qt.ToolTipRole and col == COL_STATUS:
            parts = list(score.reasons) if score else []
            if score and score.rule:
                parts.append(f"規則：{score.rule}")
            parts.append("時鐘為 libchewing 邏輯計數；頻率 0 為匯入或尚未累加計數")
            return "｜".join(parts)
        return None


class ActionDelegate(QStyledItemDelegate):
    """單詞操作欄：繪製兩個實體按鈕（刪除／加黑名單），不得呈現為純文字。"""

    delete_clicked = Signal(int)
    blacklist_clicked = Signal(int)
    PART_DELETE = "delete"
    PART_BLACKLIST = "blacklist"

    def __init__(self, parent=None):
        super().__init__(parent)
        self.palette_ = theme.PALETTES[theme.DARK]
        self.press_part = None

    def set_theme(self, palette) -> None:
        self.palette_ = palette

    def _rects(self, rect: QRect):
        inner = rect.adjusted(4, 3, -4, -3)
        gap = 4
        width = max(30, (inner.width() - gap) // 2)
        left = QRect(inner.left(), inner.top(), width, inner.height())
        right = QRect(inner.right() - width + 1, inner.top(), width, inner.height())
        return ((self.PART_DELETE, left, "刪除"),
                (self.PART_BLACKLIST, right, "加黑名單"))

    def paint(self, painter, option, index):
        super().paint(painter, option, index)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pal = self.palette_
        hovered_row = bool(option.state & QStyle.StateFlag.State_MouseOver)
        font = QFont(painter.font().family(), max(8, painter.font().pointSize() - 1))
        painter.setFont(font)
        for part, rect, text in self._rects(option.rect):
            pressed = self.press_part == (part, index.row())
            if pressed:
                bg, border, fg = QColor(pal.pressed), QColor(pal.accent), QColor(pal.text)
            elif hovered_row:
                bg, border, fg = QColor(pal.hover), QColor(pal.accent), QColor(pal.text)
            else:
                bg, border, fg = QColor(pal.bg_elev), QColor(pal.border), QColor(pal.text_dim)
            painter.setPen(QPen(border, 1))
            painter.setBrush(QBrush(bg))
            painter.drawRoundedRect(rect, 4, 4)
            painter.setPen(fg)
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)
        painter.restore()

    def _hit(self, rect: QRect, x: float):
        for part, r, _text in self._rects(rect):
            if r.left() <= x <= r.right():
                return part
        return None

    def editorEvent(self, event, model, option, index):
        if event.type() == event.Type.MouseButtonPress:
            self.press_part = (self._hit(option.rect, event.position().x()), index.row())
            return True
        if event.type() != event.Type.MouseButtonRelease:
            return False
        part = self._hit(option.rect, event.position().x())
        self.press_part = None
        if part == self.PART_DELETE:
            self.delete_clicked.emit(index.row())
        elif part == self.PART_BLACKLIST:
            self.blacklist_clicked.emit(index.row())
        return True


class MainWindow(QMainWindow):
    """V1.0 工作台主畫面。"""

    def __init__(self):
        super().__init__()
        self.setWindowTitle("ChewingGuard V1.0 — 新酷音詞庫治理工作台")
        icon = os.path.join(ASSETS_DIR, "chewing_guard.ico")
        if os.path.isfile(icon):
            self.setWindowIcon(QIcon(icon))
        self.resize(1280, 820)
        self.setMinimumSize(720, 480)

        self.settings = cg_app.settings()
        self.theme_name = theme.normalize_theme(self.settings.value(THEME_KEY, theme.DARK))
        self.font_px = theme.clamp_font_px(self.settings.value(FONT_KEY, theme.FONT_DEFAULT))
        self.baseline_dir = os.environ.get("CHEWINGGUARD_BASELINE_DIR", PROJECT_ROOT)
        self.model = GuardTableModel(self)
        self.journal = UndoJournal(
            os.environ.get("CHEWINGGUARD_JOURNAL", JOURNAL_PATH))
        self.snapshots = snapshot_diff.SnapshotManager(SNAPSHOT_DIR)
        self.db_path = ""
        self.conn = None
        self.schema = None
        self.baseline: flow_state.Baseline | None = None
        self.pending_ops: list[dict] = []
        self._ai_cache: dict = {}
        self._sweep_rows: list[tuple[str, str, Any]] = []
        self.scan_worker = None
        self.sweep_worker = None
        self.wake_timer = QTimer(self)
        self.wake_timer.setInterval(1000)
        self.wake_timer.timeout.connect(self._tick_wake)

        self._build_ui()
        self._restore_header_state()
        self.apply_theme()
        self._refresh()

    # ------------------------------------------------------------ 介面

    def _build_ui(self) -> None:
        central = QWidget(self)
        outer = QVBoxLayout(central)
        outer.setContentsMargins(12, 12, 12, 8)
        outer.setSpacing(8)

        # 分區工具列：只放高頻操作，AI 設定收進抽屜
        self.topbar = QFrame(central)
        self.topbar.setObjectName("topbar")
        top = QHBoxLayout(self.topbar)
        top.setContentsMargins(10, 8, 10, 8)
        top.setSpacing(8)

        self.db_btn = QPushButton("載入詞庫", self.topbar)
        self.db_btn.setMinimumHeight(30)
        self.db_btn.setFixedWidth(88)
        self.db_btn.clicked.connect(self.load_db_dialog)
        top.addWidget(self.db_btn)

        self.mode_combo = QComboBox(self.topbar)
        for label, key in (("全庫", "all"), ("增量 Delta", "delta"),
                           ("只看已圈選", "picked"), ("只看 AI 建議刪", "ai")):
            self.mode_combo.addItem(label, key)
        self.mode_combo.setFixedWidth(120)
        self.mode_combo.currentIndexChanged.connect(self._on_mode_changed)
        top.addWidget(self.mode_combo)

        self.search_edit = QLineEdit(self.topbar)
        self.search_edit.setPlaceholderText("搜尋詞彙或注音…")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.setMinimumWidth(100)
        self.search_edit.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.search_edit.textChanged.connect(self.model.set_filter)
        top.addWidget(self.search_edit, 1)

        self.undo_btn = QPushButton(self.topbar)
        self.undo_btn.setIcon(self.style().standardIcon(QStyle.StandardPixmap.SP_ArrowBack))
        self.undo_btn.setFixedWidth(38)
        self.undo_btn.setEnabled(False)
        self.undo_btn.clicked.connect(self.do_undo)
        top.addWidget(self.undo_btn)

        self.redo_btn = QPushButton(self.topbar)
        self.redo_btn.setIcon(self.style().standardIcon(QStyle.StandardPixmap.SP_ArrowForward))
        self.redo_btn.setFixedWidth(38)
        self.redo_btn.setEnabled(False)
        self.redo_btn.clicked.connect(self.do_redo)
        top.addWidget(self.redo_btn)

        self.theme_btn = QPushButton(self.topbar)
        self.theme_btn.setFixedWidth(74)
        self.theme_btn.setToolTip("切換深色／淺色主題")
        self.theme_btn.clicked.connect(self._on_toggle_theme)
        top.addWidget(self.theme_btn)

        outer.addWidget(self.topbar)

        splitter = QSplitter(Qt.Orientation.Horizontal, central)
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(6)

        self.table = QTableView(splitter)
        self.table.setModel(self.model)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.table.setMouseTracking(True)
        self.table.viewport().installEventFilter(self)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(30)
        header = self.table.horizontalHeader()
        header.setMinimumSectionSize(MIN_SECTION_SIZE)
        header.setSectionsClickable(True)
        header.setSortIndicatorShown(True)
        header.setSectionsMovable(True)
        header.sectionClicked.connect(self._on_header_clicked)
        self._apply_column_modes()
        self._apply_default_widths()
        self.table.setMinimumWidth(420)
        self.action_delegate = ActionDelegate(self.table)
        self.action_delegate.delete_clicked.connect(
            lambda r: self.delete_rows([self.model.rowid_at(r)]))
        self.action_delegate.blacklist_clicked.connect(
            lambda r: self.delete_rows([self.model.rowid_at(r)], blacklist=True))
        self.table.setItemDelegateForColumn(COL_ACTION, self.action_delegate)
        splitter.addWidget(self.table)

        sidebar = QFrame(splitter)
        sidebar.setObjectName("sidebar")
        sidebar.setMinimumWidth(300)
        sidebar.setMaximumWidth(340)
        # 側欄內容放入捲動區：AI 設定展開時只長出捲軸，不壓縮主表格高度
        side_outer = QVBoxLayout(sidebar)
        side_outer.setContentsMargins(0, 0, 0, 0)
        side_scroll = QScrollArea(sidebar)
        side_scroll.setObjectName("sideScroll")
        side_scroll.setWidgetResizable(True)
        side_scroll.setFrameShape(QFrame.Shape.NoFrame)
        side_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        side_scroll.setMinimumHeight(0)
        side_scroll.setMinimumWidth(0)
        side_host = QWidget()
        side_host.setObjectName("sideHost")
        side_host.setMinimumWidth(0)
        side = QVBoxLayout(side_host)
        side.setContentsMargins(12, 12, 12, 12)
        side.setSpacing(8)
        side_scroll.setWidget(side_host)
        side_outer.addWidget(side_scroll)

        self.guide_label = QLabel("引導：先載入詞庫或建立基準", sidebar)
        self.guide_label.setObjectName("subtle")
        self.guide_label.setWordWrap(True)
        side.addWidget(self.guide_label)

        self.stat_summary = QLabel("基準：未建立｜模式：全庫", sidebar)
        self.stat_summary.setWordWrap(True)
        side.addWidget(self.stat_summary)

        self.stat_length = QLabel("字數分布：—", sidebar)
        self.stat_length.setObjectName("subtle")
        self.stat_length.setWordWrap(True)
        self.stat_length.setMinimumHeight(36)
        side.addWidget(self.stat_length)

        sort_row = QHBoxLayout()
        sort_row.setSpacing(6)
        self.sort_combo = QComboBox(sidebar)
        for label, field in (("詞彙", "phrase"), ("注音", "bopomofo"),
                             ("頻率", "freq"), ("字數", "len"),
                             ("新增時間", "clock"), ("狀態", "status")):
            self.sort_combo.addItem(label, field)
        self.sort_combo.setCurrentIndex(4)
        self.sort_combo.currentIndexChanged.connect(self._on_sort_changed)
        sort_row.addWidget(self.sort_combo, 1)
        self.sort_dir_btn = QPushButton("↓", sidebar)
        self.sort_dir_btn.setFixedWidth(30)
        self.sort_dir_btn.clicked.connect(self._toggle_sort_dir)
        sort_row.addWidget(self.sort_dir_btn)
        side.addLayout(sort_row)

        self.axis_note = QLabel(flow_state.axis_note("clock"), sidebar)
        self.axis_note.setObjectName("subtle")
        self.axis_note.setWordWrap(True)
        side.addWidget(self.axis_note)

        self.baseline_btn = QPushButton("① 全庫初篩／建立基準", sidebar)
        self.baseline_btn.setToolTip("掃描全庫並記錄基準點，之後可只看基準後新增的詞條")
        self.baseline_btn.clicked.connect(self.build_baseline)
        side.addWidget(self.baseline_btn)

        self.scan_btn = QPushButton("② 一鍵圈選斷句碎片", sidebar)
        self.scan_btn.setToolTip(
            "圈出疑似斷句碎片；受保護詞條不會被選入；也可改用三軸手動篩選")
        self.scan_btn.clicked.connect(self.select_suspicious)
        side.addWidget(self.scan_btn)

        self.exclude_single_check = QCheckBox("圈選時跳過單字", sidebar)
        self.exclude_single_check.setChecked(True)
        self.exclude_single_check.setToolTip(
            "勾選後一鍵圈選不會選入單字碎片；取消勾選即可抓出單字")
        side.addWidget(self.exclude_single_check)

        picked_row = QHBoxLayout()
        picked_row.setSpacing(6)
        self.invert_btn = QPushButton("反選", sidebar)
        self.invert_btn.setToolTip("僅反選目前表格篩選後的可見列，不會動到被過濾掉的詞條")
        self.invert_btn.clicked.connect(self.invert_picked)
        picked_row.addWidget(self.invert_btn)
        self.clear_picked_btn = QPushButton("清除圈選", sidebar)
        self.clear_picked_btn.setToolTip("清空所有圈選標記")
        self.clear_picked_btn.clicked.connect(self.clear_picked)
        picked_row.addWidget(self.clear_picked_btn)
        side.addLayout(picked_row)

        self.protect_btn = QPushButton("加入保護", sidebar)
        self.protect_btn.setToolTip(
            "把選取列寫入保護清單；受保護詞條狀態顯示「受保護」且不進圈選候選")
        self.protect_btn.clicked.connect(self.protect_selected)
        side.addWidget(self.protect_btn)

        self.ai_review_btn = QPushButton("③ AI 複核（請先圈選）", sidebar)
        self.ai_review_btn.setEnabled(False)
        self.ai_review_btn.clicked.connect(self.start_ai_review)
        side.addWidget(self.ai_review_btn)

        self.ai_hint = QLabel("僅對已圈選候選做二階段語意複核（可跳過直接刪除）", sidebar)
        self.ai_hint.setObjectName("subtle")
        self.ai_hint.setWordWrap(True)
        side.addWidget(self.ai_hint)

        self.ai_stats = QLabel("AI 複核：0 筆", sidebar)
        self.ai_stats.setObjectName("subtle")
        self.ai_stats.setWordWrap(True)
        self.ai_stats.setMinimumHeight(34)
        side.addWidget(self.ai_stats)

        self.ai_fix_bar = QWidget(sidebar)
        fix_row = QHBoxLayout(self.ai_fix_bar)
        fix_row.setContentsMargins(0, 0, 0, 0)
        fix_row.setSpacing(6)
        self.raise_timeout_btn = QPushButton("調高逾時", self.ai_fix_bar)
        self.raise_timeout_btn.setToolTip("單次推論逾時加倍，上限 300 秒")
        self.raise_timeout_btn.clicked.connect(self._raise_timeout)
        self.retry_sweep_btn = QPushButton("重試 AI 複核", self.ai_fix_bar)
        self.retry_sweep_btn.setToolTip("以目前逾時設定重新複核已圈選候選")
        self.retry_sweep_btn.clicked.connect(self.start_ai_review)
        fix_row.addWidget(self.raise_timeout_btn)
        fix_row.addWidget(self.retry_sweep_btn)
        self.ai_fix_bar.setVisible(False)
        side.addWidget(self.ai_fix_bar)

        step4_row = QHBoxLayout()
        step4_row.setSpacing(6)
        self.del_btn = QPushButton("④ 批次刪除 (0)", sidebar)
        self.del_btn.setToolTip(
            "刪除已圈選候選（受保護詞條會跳過）；無圈選時刪除表格選取列，可用 Ctrl+Z 復原")
        self.del_btn.clicked.connect(self.delete_selected)
        step4_row.addWidget(self.del_btn)
        self.commit_btn = QPushButton("儲存寫入", sidebar)
        self.commit_btn.setObjectName("primary")
        self.commit_btn.setIcon(
            self.style().standardIcon(QStyle.StandardPixmap.SP_DialogSaveButton))
        self.commit_btn.setToolTip("提交寫入詞庫（Ctrl+S）")
        self.commit_btn.setEnabled(False)
        self.commit_btn.clicked.connect(self.flush_pending)
        step4_row.addWidget(self.commit_btn)
        side.addLayout(step4_row)

        self.scan_progress = QProgressBar(sidebar)
        self.scan_progress.setVisible(False)
        self.scan_progress.setTextVisible(False)
        side.addWidget(self.scan_progress)

        self.ai_toggle_btn = QPushButton("AI 設定 ▸", sidebar)
        self.ai_toggle_btn.setCheckable(True)
        self.ai_toggle_btn.setToolTip("連線設定收在此處，展開不壓縮主表格高度")
        self.ai_toggle_btn.toggled.connect(self._on_drawer_toggled)
        side.addWidget(self.ai_toggle_btn)

        self.drawer = OllamaDrawer(sidebar)
        self.drawer.setVisible(False)
        side.addWidget(self.drawer)

        side.addStretch(1)
        splitter.addWidget(sidebar)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 0)
        outer.addWidget(splitter, 1)

        self.stat_bottom = QLabel("就緒", self)
        self.stat_bottom.setObjectName("subtle")
        self.sweep_progress = QProgressBar(self)
        self.sweep_progress.setRange(0, 0)
        self.sweep_progress.setFixedWidth(120)
        self.sweep_progress.setTextVisible(False)
        self.sweep_progress.setVisible(False)
        self.sweep_label = QLabel("", self)
        self.cancel_sweep_btn = QPushButton("取消 AI 複核", self)
        self.cancel_sweep_btn.setFixedWidth(104)
        self.cancel_sweep_btn.setEnabled(False)
        self.cancel_sweep_btn.clicked.connect(self._cancel_sweep)
        self.statusBar().addWidget(self.stat_bottom)
        self.statusBar().addPermanentWidget(self.sweep_progress)
        self.statusBar().addPermanentWidget(self.sweep_label)
        self.statusBar().addPermanentWidget(self.cancel_sweep_btn)

        self.setCentralWidget(central)
        for btn in (self.db_btn, self.del_btn, self.commit_btn, self.theme_btn,
                    self.baseline_btn, self.scan_btn, self.ai_review_btn,
                    self.invert_btn, self.clear_picked_btn, self.protect_btn,
                    self.ai_toggle_btn, self.cancel_sweep_btn,
                    self.raise_timeout_btn, self.retry_sweep_btn):
            btn.setMinimumHeight(BTN_HEIGHT)
        for btn in (self.baseline_btn, self.scan_btn, self.ai_review_btn,
                    self.invert_btn, self.clear_picked_btn, self.protect_btn,
                    self.ai_toggle_btn, self.raise_timeout_btn, self.retry_sweep_btn):
            btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        for key in ("Ctrl+Z", "Ctrl+Y", "Ctrl+S"):
            QShortcut(QKeySequence(key), self, activated={
                "Ctrl+Z": self.do_undo, "Ctrl+Y": self.do_redo,
                "Ctrl+S": self.flush_pending,
            }[key])

    def _apply_column_modes(self) -> None:
        h = self.table.horizontalHeader()
        for col in (COL_PHRASE, COL_BOPOMOFO, COL_FREQ, COL_LEN, COL_CLOCK):
            h.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
        h.setSectionResizeMode(COL_STATUS, QHeaderView.ResizeMode.Stretch)
        h.setSectionResizeMode(COL_ACTION, QHeaderView.ResizeMode.Fixed)
        h.setStretchLastSection(False)
        # restoreState() 會一併還原 minimumSectionSize，故在此統一重新套用
        h.setMinimumSectionSize(MIN_SECTION_SIZE)

    def _apply_default_widths(self) -> None:
        for col, width in DEFAULT_COLUMN_WIDTHS.items():
            self.table.setColumnWidth(col, width)

    def _restore_header_state(self) -> None:
        header = self.table.horizontalHeader()
        state = self.settings.value(HEADER_STATE_KEY)
        restored = bool(state) and bool(header.restoreState(state))
        if header.count() != len(HEADERS):
            # 欄數改版後舊狀態不再相容，重新綁定模型把 section 數拉回，並清掉舊設定
            header.setModel(self.model)
            self.settings.remove(HEADER_STATE_KEY)
            self.settings.sync()
            restored = False
        self._apply_column_modes()
        if not restored:
            self._apply_default_widths()

    def closeEvent(self, event) -> None:
        self.settings.setValue(HEADER_STATE_KEY, self.table.horizontalHeader().saveState())
        cg_app.save_window(self)
        for worker in (self.scan_worker, self.sweep_worker,
                       self.drawer.probe_worker, self.drawer.start_worker):
            try:
                if worker is not None and worker.isRunning():
                    worker.wait(2000)
            except RuntimeError:
                continue
        super().closeEvent(event)

    # ------------------------------------------------------------ 資料與流程

    def load_db(self, path: str) -> bool:
        try:
            conn = writer.open_db(path)
            schema = writer.detect_schema(conn)
            writer.ensure_blacklist_table(conn)
            writer.ensure_whitelist_table(conn)
            rows = writer.fetch_rows(conn, schema)
        except (OSError, sqlite3.Error) as exc:
            QMessageBox.warning(self, "載入失敗", str(exc))
            return False
        if self.conn is not None:
            self.conn.close()
        self.conn, self.schema, self.db_path = conn, schema, path
        self.settings.setValue("db_path", path)
        self.baseline = flow_state.load_baseline(self.baseline_dir, path)
        self.model.set_protected(whitelist.load_phrases())
        self.model.set_data(schema, rows)
        self.model.start_scoring()
        self._refresh()
        return True

    def load_db_dialog(self) -> None:
        from PySide6.QtWidgets import QFileDialog
        path, _ = QFileDialog.getOpenFileName(
            self, "選擇新酷音詞庫", "", "SQLite (*.sqlite3 *.db)")
        if path:
            self.load_db(path)

    def build_baseline(self) -> None:
        if self.schema is None:
            self.toast("請先載入詞庫")
            return
        self.baseline = flow_state.make_baseline(
            self.db_path, self.model._rows, self.schema, source="initial_baseline")
        flow_state.save_baseline(self.baseline_dir, self.baseline)
        self.model.set_baseline(self.baseline)
        self.toast("已建立 Baseline 快照，後續預設可使用增量 Delta 模式")
        self._refresh()

    def reset_baseline(self) -> None:
        flow_state.clear_baseline(self.baseline_dir)
        self.baseline = None
        self.model.set_baseline(None)
        self._refresh()

    def select_suspicious(self) -> None:
        if self.schema is None:
            self.toast("請先載入詞庫")
            return
        if self.scan_worker is not None and self.scan_worker.isRunning():
            return
        self.scan_btn.setEnabled(False)
        self.scan_progress.setVisible(True)
        self.scan_progress.setRange(0, 0)
        self.scan_worker = FragmentScanWorker(
            self.model._rows, self.schema,
            whitelist=self.model._whitelist,
            preset=self.model._preset,
            exclude_single=self.exclude_single_check.isChecked(), parent=self)
        self.scan_worker.progress.connect(
            lambda d, t: self.scan_progress.setRange(0, max(1, t)) or self.scan_progress.setValue(d))
        self.scan_worker.finished_ok.connect(self._on_scan_done)
        self.scan_worker.start()

    def _on_scan_done(self, result) -> None:
        self.scan_progress.setVisible(False)
        self.scan_btn.setEnabled(True)
        self.scan_worker = None
        if result.cancelled:
            self.toast("掃描已取消")
            return
        protected = self.model.protected_phrases()
        hits = [h for h in result.hits if h.phrase not in protected]
        self.model.set_picked(hits)
        skipped = len(result.hits) - len(hits)
        extra = f"，跳過受保護 {skipped} 筆" if skipped else ""
        self.toast(f"已圈選 {len(hits)} 筆（{result.cluster_count} 個叢集）{extra}")
        self._refresh()

    def start_ai_review(self) -> None:
        pairs = [p for p, _b, _r in self.model.candidate_triples()]
        if not pairs:
            self.toast("③ AI 複核（請先圈選）：目前沒有圈選候選")
            return
        if self.drawer.in_progress:
            self.toast("Ollama 喚醒中，請稍候（不重複啟動）")
            return
        self._sweep_rows = self.model.candidate_triples()
        self.ai_fix_bar.setVisible(False)
        if not self.drawer.model_combo.count():
            self.drawer.probe_succeeded.connect(lambda _r: self._launch_sweep(pairs))
            self.drawer.test_connection()
            return
        self._launch_sweep(pairs)

    def _launch_sweep(self, pairs) -> None:
        sweeper = self.drawer.make_sweeper(self._ai_cache)
        from guard.engine.ollama_sweep import MAX_BATCH
        total = max(1, (len(pairs) + MAX_BATCH - 1) // MAX_BATCH)
        self.sweep_progress.setVisible(True)
        self.sweep_label.setText(f"AI 複核 0/{total} 批")
        self.cancel_sweep_btn.setEnabled(True)
        self.sweep_worker = SweepWorker(sweeper, pairs, self)
        self.sweep_worker.progress.connect(
            lambda d, t: self.sweep_label.setText(f"AI 複核 {d}/{t} 批"))
        self.sweep_worker.finished_ok.connect(self._on_sweep_done)
        self.sweep_worker.failed.connect(self._on_sweep_failed)
        self.sweep_worker.start()

    def _on_sweep_done(self, results) -> None:
        self.sweep_progress.setVisible(False)
        self.cancel_sweep_btn.setEnabled(False)
        rows = self._sweep_rows or self.model.candidate_triples()
        by_pair = {(p, b): rid for p, b, rid in rows}
        marks = {}
        for item in results:
            rid = by_pair.get((item.phrase, item.bopomofo))
            if rid is not None:
                marks[rid] = "AI 建議刪" if item.mislearned else "待確認"
        self.model.mark_rows(marks)
        sweeper = getattr(self.sweep_worker, "_sweeper", None) if self.sweep_worker else None
        failed = getattr(sweeper, "failed_batches", 0)
        reason = getattr(sweeper, "last_error", "")
        cache_hits = getattr(sweeper, "cache_hits", 0)
        status = "（未完成複核／維持規則結果）" if failed else ""
        self.ai_fix_bar.setVisible(bool(failed))
        self.ai_stats.setText(
            f"AI 複核：{len(results)} 筆｜快取 {cache_hits}｜失敗 {failed} 批{status}"
            + (f"｜首因：{reason}" if reason else ""))
        self._refresh()

    def _on_sweep_failed(self, message: str) -> None:
        self.sweep_progress.setVisible(False)
        self.cancel_sweep_btn.setEnabled(False)
        self.ai_stats.setText(
            f"AI 複核中止：{message}｜可調高逾時後重試，目前維持規則結果")
        self.ai_fix_bar.setVisible(True)
        self.toast(self.ai_stats.text())

    def _cancel_sweep(self) -> None:
        if self.sweep_worker is not None and self.sweep_worker.isRunning():
            self.sweep_worker.cancel()
        self.sweep_progress.setVisible(False)
        self.cancel_sweep_btn.setEnabled(False)
        self.sweep_label.setText("AI 複核已取消")

    def _update_ai_review_btn(self, loaded: bool, picked: int) -> None:
        """AI 複核按鈕三態：未圈選／未連線／就緒。"""
        connected = bool(self.drawer.model_combo.count())
        if picked <= 0:
            self.ai_review_btn.setText("③ AI 複核（請先圈選）")
            self.ai_review_btn.setToolTip("請先在表格圈選候選，AI 只複核已圈選詞條")
            self.ai_review_btn.setEnabled(False)
            return
        self.ai_review_btn.setText("③ AI 複核已圈選（選用）")
        if connected:
            self.ai_review_btn.setToolTip(f"以本機模型複核已圈選 {picked:,} 筆")
        else:
            self.ai_review_btn.setToolTip("請先展開 AI 設定並測試連線")
        self.ai_review_btn.setEnabled(loaded and self.sweep_worker is None)

    def invert_picked(self) -> None:
        """僅反選目前篩選後的可見列，不動被過濾掉的詞條。"""
        if self.schema is None:
            self.toast("請先載入詞庫")
            return
        changed = self.model.invert_visible_picked()
        self.toast(f"已反選可見列：新增 {changed:,} 筆，目前圈選 "
                   f"{len(self.model.picked_rowids()):,} 筆")
        self._refresh()

    def clear_picked(self) -> None:
        if self.schema is None:
            return
        self.model.clear_picked()
        self.toast("已清除圈選")
        self._refresh()

    def protect_selected(self) -> None:
        """把選取列寫入保護清單，不動 SQLite schema。"""
        rows = sorted({i.row() for i in self.table.selectionModel().selectedRows()})
        phrases = []
        for r in rows:
            row = self.model.row_at(r)
            if row is None:
                continue
            phrase = self.schema.phrase_of(row)
            if phrase:
                phrases.append(phrase)
        if not phrases:
            self.toast("請先在表格選取要保護的詞條")
            return
        merged = whitelist.add_phrases(phrases)
        self.model.set_protected(merged)
        self.toast(f"已加入保護 {len(phrases)} 筆（保護清單共 {len(merged)} 筆）")
        self._refresh()

    def eventFilter(self, obj, event):
        if obj is self.table.viewport() and event.type() == QEvent.Type.MouseMove:
            idx = self.table.indexAt(event.position().toPoint())
            shape = (Qt.CursorShape.PointingHandCursor
                     if idx.isValid() and idx.column() == COL_ACTION
                     else Qt.CursorShape.ArrowCursor)
            if self.table.viewport().cursor().shape() != shape:
                self.table.viewport().setCursor(shape)
        return super().eventFilter(obj, event)

    def apply_theme(self) -> None:
        palette = theme.PALETTES[self.theme_name]
        qss = theme.build_qss(self.font_px, self.theme_name)
        self.setStyleSheet(qss)
        self.drawer.setStyleSheet(qss)
        self.theme_btn.setText("淺色" if self.theme_name == theme.DARK else "深色")
        self.theme_btn.setToolTip(
            "目前深色主題，點擊切換為淺色" if self.theme_name == theme.DARK
            else "目前淺色主題，點擊切換為深色")
        if hasattr(self, "action_delegate"):
            self.action_delegate.set_theme(palette)
        self.table.viewport().update()
        self.drawer.update()

    def _on_toggle_theme(self) -> None:
        self.theme_name = (theme.LIGHT if self.theme_name == theme.DARK
                           else theme.DARK)
        self.settings.setValue(THEME_KEY, self.theme_name)
        self.settings.sync()
        self.apply_theme()

    def _raise_timeout(self) -> None:
        spin = self.drawer.timeout_spin
        spin.setValue(min(spin.maximum(), max(spin.value() * 2, 60)))
        self.ai_stats.setText(f"AI 複核：逾時已調高至 {spin.value()} 秒，可重試")

    def _tick_wake(self) -> None:
        if not self.drawer.in_progress:
            self.wake_timer.stop()
            return
        self.drawer.tick_wake()

    def _on_drawer_toggled(self, on: bool) -> None:
        """AI 設定收合於右側欄，展開只影響側欄，不壓縮主表格高度。"""
        self.drawer.setVisible(on)
        self.ai_toggle_btn.setText("AI 設定 ▾" if on else "AI 設定 ▸")

    def _deletable_rowids(self) -> set[int]:
        """可批次刪除者：已圈選且未列入保護清單的詞條。"""
        if self.model.schema is None:
            return set()
        protected = self.model.protected_phrases()
        out = set()
        for row in self.model._rows:
            rid = writer.rowid_of(row)
            if rid in self.model._picked and self.model.schema.phrase_of(row) not in protected:
                out.add(rid)
        return out

    def delete_selected(self) -> None:
        """④ 批次刪除：優先刪除圈選候選，無圈選時退回表格選取列。"""
        targets = self._deletable_rowids()
        if targets:
            self.delete_rows(sorted(targets))
            return
        rows = sorted({i.row() for i in self.table.selectionModel().selectedRows()})
        self.delete_rows([self.model.rowid_at(r) for r in rows])

    def delete_rows(self, rowids, blacklist: bool = False) -> None:
        rowids = [r for r in rowids if r is not None]
        if not rowids or self.schema is None or self.conn is None:
            return
        taken = self.model.take_rowids(rowids)
        if not taken:
            return
        op = {"type": "delete", "rowids": rowids, "rows": [dict(r) for r in taken]}
        self.pending_ops.append(op)
        if blacklist:
            self.pending_ops.append({
                "type": "blacklist",
                "entries": [{"phrase": self.schema.phrase_of(r),
                             "bopomofo": self.schema.bopomofo_of(r)} for r in taken],
            })
        self.toast(f"待寫入 {len(rowids)} 筆（{'含黑名單' if blacklist else '僅刪除'}）")
        self._refresh()

    def flush_pending(self) -> None:
        if not self.pending_ops:
            return
        deleted = [r for op in self.pending_ops if op["type"] == "delete"
                   for r in op["rowids"]]
        writer.delete_rows(self.conn, self.schema, deleted)
        entries = [e for op in self.pending_ops if op["type"] == "blacklist"
                   for e in op["entries"]]
        if entries:
            writer.add_blacklist(self.conn, entries)
        deleted_rows = [r for op in self.pending_ops if op["type"] == "delete"
                        for r in op["rows"]]
        if deleted_rows:
            self.journal.record(
                deleted_rows,
                blacklisted=bool(entries),
                blacklist_entries=entries,
            )
        self.pending_ops.clear()
        self.toast("已提交寫入")
        self._refresh()

    def do_undo(self) -> None:
        entry = self.journal.peek_undo()
        if entry is None:
            return
        restored = self.journal.apply_undo(entry, self.db_path)
        if restored:
            rows = writer.fetch_rows(self.conn, self.schema)
            self.model.set_data(self.schema, rows)
            self.model.start_scoring()
        self._refresh()

    def do_redo(self) -> None:
        entry = self.journal.peek_redo()
        if entry is None:
            return
        done = self.journal.apply_redo(entry, self.db_path)
        if done:
            rows = writer.fetch_rows(self.conn, self.schema)
            self.model.set_data(self.schema, rows)
            self.model.start_scoring()
        self._refresh()

    # ------------------------------------------------------------ 互動同步

    def _on_header_clicked(self, col: int) -> None:
        if col == COL_ACTION:
            return
        field = FIELD_FOR_COL.get(col)
        if not field:
            return
        asc = not self.model._sort_asc if self.model._sort_field == field else True
        self.model.sort_by_field(field, asc)
        self.table.horizontalHeader().setSortIndicator(
            col, Qt.SortOrder.AscendingOrder if asc else Qt.SortOrder.DescendingOrder)
        self.sort_combo.blockSignals(True)
        self.sort_combo.setCurrentIndex(self.sort_combo.findData(field))
        self.sort_combo.blockSignals(False)
        self.sort_dir_btn.setText("↑" if asc else "↓")
        self._refresh()

    def _on_sort_changed(self, _idx: int = -1) -> None:
        field = str(self.sort_combo.currentData() or "clock")
        asc = self.sort_dir_btn.text() == "↑"
        self.model.sort_by_field(field, asc)
        self.axis_note.setText(flow_state.axis_note(field))
        self._refresh()

    def _toggle_sort_dir(self) -> None:
        self.sort_dir_btn.setText("↑" if self.sort_dir_btn.text() == "↓" else "↓")
        self._on_sort_changed()

    def _on_mode_changed(self, _idx: int = -1) -> None:
        self.model.set_mode(str(self.mode_combo.currentData() or "all"))
        self._refresh()

    def toast(self, text: str) -> None:
        self.stat_bottom.setText(text)

    def _refresh(self) -> None:
        loaded = self.schema is not None
        picked = len(self.model.picked_rowids())
        pending = sum(len(op.get("rowids") or []) for op in self.pending_ops
                      if op.get("type") == "delete")
        self.undo_btn.setEnabled(self.journal.undo_count > 0)
        self.redo_btn.setEnabled(self.journal.redo_count > 0)
        self.undo_btn.setToolTip(f"復原上一筆刪除（Ctrl+Z）｜可回溯 {self.journal.undo_count} 步")
        self.redo_btn.setToolTip(f"重做上一筆刪除（Ctrl+Y）｜可重做 {self.journal.redo_count} 步")
        self.commit_btn.setEnabled(pending > 0)
        self.commit_btn.setToolTip(f"提交寫入（{pending} 筆，Ctrl+S）" if pending
                                   else "提交寫入（目前無待寫入）")
        deletable = len(self._deletable_rowids())
        self.del_btn.setText(f"④ 批次刪除 ({deletable})")
        self.del_btn.setEnabled(loaded and deletable > 0)
        self._update_ai_review_btn(loaded, picked)

        mode = str(self.mode_combo.currentData() or "all")
        base_text = (f"基準：{self.baseline.max_clock}（{self.baseline.rows:,} 筆）"
                     if self.baseline else "基準：未建立")
        self.stat_summary.setText(
            f"{base_text}｜模式：{self.mode_combo.currentText()}｜"
            f"顯示 {self.model.rowCount():,} 筆｜圈選 {picked:,} 筆｜待寫入 {pending:,} 筆")

        lengths = self._length_stats()
        self.stat_length.setText(
            "字數分布\n"
            f"1 字 {lengths['single']:,}　2 字 {lengths['double']:,}\n"
            f"3–5 字 {lengths['mid']:,}　≥6 字 {lengths['long']:,}")
        self.stat_length.setToolTip(
            f"完整數值：1 字 {lengths['single']:,}、2 字 {lengths['double']:,}、"
            f"3–5 字 {lengths['mid']:,}、≥6 字 {lengths['long']:,}；"
            "≥6 字詞條多為整句誤併，建議優先複核；頻率 0 為匯入或尚未累加計數")

        stage = flow_state.guide_stage(
            loaded=loaded, baseline=self.baseline, picked=picked, pending=pending)
        self.guide_label.setText(f"引導：{flow_state.guide_hint(stage)}")
        self._apply_guide_glow(stage)

    def _length_stats(self) -> dict[str, int]:
        out = {"single": 0, "double": 0, "mid": 0, "long": 0}
        if self.schema is None:
            return out
        for row in self.model._rows:
            n = len(self.schema.phrase_of(row))
            if n <= 1:
                out["single"] += 1
            elif n == 2:
                out["double"] += 1
            elif n <= 5:
                out["mid"] += 1
            else:
                out["long"] += 1
        return out

    _GUIDE_BUTTONS = {
        "baseline": ("db_btn", "baseline_btn"),
        "pick": ("scan_btn",),
        "review": ("del_btn",),
        "commit": ("commit_btn",),
    }

    def _apply_guide_glow(self, stage: str) -> None:
        """只讓目前建議下一步的按鈕具備發亮 objectName，其餘回復預設。"""
        lit = set(self._GUIDE_BUTTONS.get(stage, ()))
        if "del_btn" in lit and not self.del_btn.isEnabled():
            lit.discard("del_btn")
        for name, btn in (("db_btn", self.db_btn), ("baseline_btn", self.baseline_btn),
                          ("scan_btn", self.scan_btn), ("del_btn", self.del_btn),
                          ("ai_review_btn", self.ai_review_btn),
                          ("commit_btn", self.commit_btn)):
            if name in lit:
                target = GLOW_OBJECT_NAME
            elif name == "commit_btn":
                target = "primary"
            else:
                target = "guide_normal"
            if btn.objectName() != target:
                btn.setObjectName(target)
                btn.style().unpolish(btn)
                btn.style().polish(btn)
        tooltip = flow_state.guide_button(stage)
        self.guide_label.setToolTip(f"建議下一步：{tooltip}")


def create_window() -> MainWindow:
    return MainWindow()
