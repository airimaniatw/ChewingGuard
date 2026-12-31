import os
import sqlite3
import sys
import tempfile
import shutil

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC_ROOT = os.path.join(PROJECT_ROOT, "src")
if SRC_ROOT not in sys.path:
    sys.path.insert(0, SRC_ROOT)

from guard import app as cg_app  # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" :: {detail}" if detail else ""))


def make_fake_db(path: str, count: int = 120):
    from guard.db import writer

    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE userphrase_v1 ("
        "time INTEGER, user_freq INTEGER, max_freq INTEGER, orig_freq INTEGER,"
        " length INTEGER, phone_0 INTEGER, phrase TEXT,"
        " PRIMARY KEY (phone_0, phrase))"
    )
    for i in range(count):
        phrase = ("阿" if i < 6 else f"詞{i:03d}")
        conn.execute(
            "INSERT INTO userphrase_v1 VALUES (?,?,?,?,?,?,?)",
            (1000 + i, 0, 0, 0, len(phrase), i % 1000, phrase),
        )
    conn.commit()
    conn.close()
    conn = writer.open_db(path)
    schema = writer.detect_schema(conn)
    return path, schema, writer.fetch_rows(conn, schema)


def test_baseline_delta() -> None:
    from guard.engine import flow_state
    from guard.db import writer

    tmp = tempfile.mkdtemp(prefix="cg_v10_base_")
    try:
        path, schema, rows = make_fake_db(os.path.join(tmp, "chewing.sqlite3"))
        base = flow_state.make_baseline(path, rows, schema)
        flow_state.save_baseline(tmp, base)
        loaded = flow_state.load_baseline(tmp, path)
        extra_rows = [
            {"__rowid__": 121, "time": 1120, "user_freq": 0, "orig_freq": 0,
             "phrase": "新詞一"},
            {"__rowid__": 122, "time": 1121, "user_freq": 0, "orig_freq": 0,
             "phrase": "新詞二"},
        ]
        delta = [r for r in extra_rows if flow_state.is_delta_row(r, schema, loaded)]
        check("Baseline 持久化與 Delta 切分",
              loaded is not None and loaded.rows == 120 and loaded.max_clock == 1119
              and len(delta) == 2,
              f"基準列數={loaded.rows if loaded else None}、max_clock={loaded.max_clock if loaded else None}、Delta={len(delta)}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_guide_state() -> None:
    from guard.engine import flow_state

    check("新手引導四階段狀態機",
          flow_state.guide_stage(loaded=False, baseline=None, picked=0, pending=0) == "baseline"
          and flow_state.guide_stage(loaded=True, baseline=None, picked=0, pending=0) == "baseline"
          and flow_state.guide_stage(loaded=True, baseline=object(), picked=0, pending=0) == "pick"
          and flow_state.guide_stage(loaded=True, baseline=object(), picked=3, pending=0) == "review"
          and flow_state.guide_stage(loaded=True, baseline=object(), picked=3, pending=2) == "commit",
          "baseline → pick → review → commit 全鏈通過")


def test_window_clamp() -> None:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtWidgets import QApplication, QMainWindow

    from guard import app as cg_app

    qapp = QApplication.instance() or QApplication([])
    win = QMainWindow()
    win.resize(900, 600)
    avail = (QGuiApplication.primaryScreen() or QGuiApplication.screens()[0]).availableGeometry()
    win.setGeometry(avail.right() + 3000, avail.bottom() + 3000, 900, 600)
    clamped = cg_app.clamp_to_screen(win)
    geo = win.frameGeometry()
    ok = clamped and avail.intersected(geo).width() > 0 and avail.intersected(geo).height() > 0
    check("V1.0 視窗越界夾取", ok,
          f"可用區={avail.getRect()}、夾取後={geo.getRect()}")
    win.deleteLater()
    del qapp


def test_ui() -> None:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QFrame

    from guard.db import snapshot_diff as snap
    from guard.engine.fragment_scan import FragmentHit
    from guard.ui import main_window as mv

    qapp = QApplication.instance() or QApplication([])
    original = snap.find_default_db
    tmp = tempfile.mkdtemp(prefix="cg_v10_ui_")
    old_dir = os.environ.get("CHEWINGGUARD_BASELINE_DIR")
    old_journal = os.environ.get("CHEWINGGUARD_JOURNAL")
    os.environ["CHEWINGGUARD_BASELINE_DIR"] = tmp
    os.environ["CHEWINGGUARD_JOURNAL"] = os.path.join(tmp, "undo_journal.jsonl")
    snap.find_default_db = lambda: None
    win = mv.MainWindow()
    settings = win.settings
    old_theme = settings.value(mv.THEME_KEY)
    old_timeout = win.drawer.timeout_spin.value()
    try:
        path, schema, rows = make_fake_db(os.path.join(tmp, "chewing.sqlite3"))
        loaded = win.load_db(path)
        win.build_baseline()
        baseline_ok = win.baseline is not None and win.baseline.rows == 120
        win.model.sort_by_field("len", ascending=False)
        sorted_ok = (len(win.model.row_at(0)["phrase"]) == 4
                     and len(win.model.row_at(win.model.rowCount() - 1)["phrase"]) == 1)
        win.mode_combo.setCurrentIndex(win.mode_combo.findData("delta"))
        delta_ok = win.model.rowCount() == 0
        win.mode_combo.setCurrentIndex(win.mode_combo.findData("all"))

        pick_ok = (win.scan_btn.objectName() == mv.GLOW_OBJECT_NAME
                   and win.commit_btn.objectName() != mv.GLOW_OBJECT_NAME)

        win.model.set_picked([
            FragmentHit(rowid=1, phrase="阿", tick=1001, cluster_start=1000,
                        cluster_size=5, delta_tick=1, level="fragment",
                        reason="碎片叢集", user_freq=0)
        ])
        win._refresh()
        review_ok = (win.del_btn.objectName() == mv.GLOW_OBJECT_NAME
                     and win.ai_review_btn.objectName() != mv.GLOW_OBJECT_NAME
                     and win.scan_btn.objectName() != mv.GLOW_OBJECT_NAME)

        win.delete_rows([1])
        pending_ok = win.commit_btn.isEnabled() and "1" in win.commit_btn.toolTip()
        commit_glow_ok = win.commit_btn.objectName() == mv.GLOW_OBJECT_NAME
        win.flush_pending()
        commit_ok = (not win.commit_btn.isEnabled()
                     and win.commit_btn.objectName() == "primary")

        win.show()
        qapp.processEvents()
        title_ok = "ChewingGuard V1.0" in win.windowTitle()
        geo_key_ok = (cg_app.WINDOW_GEOMETRY_KEY == "ui/window_geometry"
                      and cg_app.WINDOW_STATE_KEY == "ui/window_state")
        theme_dark_ok = (win.theme_name == "dark" and win.theme_btn.text() == "淺色"
                         and "#0C0F14" in win.styleSheet())
        height_before = win.table.height()
        win.ai_toggle_btn.setChecked(True)
        qapp.processEvents()
        drawer_expanded = win.drawer.isVisible()
        height_expanded = win.table.height()
        drawer_ok = (win.drawer.timeout_spin.value() >= 5
                     and abs(height_expanded - height_before) <= 2)
        win.ai_toggle_btn.setChecked(False)
        qapp.processEvents()
        height_after = win.table.height()
        drawer_hidden = (not win.drawer.isVisible()
                         and abs(height_after - height_before) <= 2)

        win._on_sweep_failed("timeout（30s）")
        fix_bar_ok = (win.ai_fix_bar.isVisible() and "timeout" in win.ai_stats.text())
        before_timeout = win.drawer.timeout_spin.value()
        win._raise_timeout()
        raise_ok = (win.drawer.timeout_spin.value()
                    == min(300, max(before_timeout * 2, 60)))

        win._on_toggle_theme()
        theme_light_ok = (win.theme_name == "light"
                          and "#F4F6FA" in win.styleSheet()
                          and settings.value(mv.THEME_KEY) == "light")
        win._on_toggle_theme()
        theme_restore_ok = (win.theme_name == "dark"
                            and "#0C0F14" in win.styleSheet())

        win.resize(760, 480)
        qapp.processEvents()
        toolbar_ok = win.topbar.height() >= 30
        sidebar = win.findChild(QFrame, "sidebar")
        side_ok = sidebar is not None and sidebar.minimumWidth() >= 250

        check("V1.0 主畫面：Baseline／三軸／引導轉移／落盤／窄窗",
              loaded and baseline_ok and sorted_ok and delta_ok and pick_ok
              and review_ok and pending_ok and commit_glow_ok and commit_ok
              and toolbar_ok and side_ok and title_ok and geo_key_ok,
              f"基準={baseline_ok}、排序={sorted_ok}、Delta={delta_ok}、"
              f"引導={pick_ok}/{review_ok}/{commit_glow_ok}、待寫入={pending_ok}、"
              f"落盤={commit_ok}、窄窗工具列={toolbar_ok}、側欄={side_ok}")

        check("V1.0 右側 AI 面板收合不壓縮表格",
              drawer_ok and drawer_expanded and drawer_hidden,
              f"展開={drawer_expanded}、收合={drawer_hidden}、"
              f"表格高度 {height_before}/{height_expanded}/{height_after}")

        check("V1.0 逾時回饋與調高逾時",
              fix_bar_ok and raise_ok,
              f"提示列={fix_bar_ok}、逾時 {before_timeout}→{win.drawer.timeout_spin.value()} 秒")

        check("V1.0 深色／淺色主題切換",
              theme_dark_ok and theme_light_ok and theme_restore_ok,
              f"預設深色={theme_dark_ok}、淺色={theme_light_ok}、還原={theme_restore_ok}")
    finally:
        win.drawer.timeout_spin.setValue(old_timeout)
        if old_theme is None:
            settings.remove(mv.THEME_KEY)
        else:
            settings.setValue(mv.THEME_KEY, old_theme)
        settings.sync()
        shutil.rmtree(tmp, ignore_errors=True)
        snap.find_default_db = original
        if old_dir is None:
            os.environ.pop("CHEWINGGUARD_BASELINE_DIR", None)
        else:
            os.environ["CHEWINGGUARD_BASELINE_DIR"] = old_dir
        if old_journal is None:
            os.environ.pop("CHEWINGGUARD_JOURNAL", None)
        else:
            os.environ["CHEWINGGUARD_JOURNAL"] = old_journal
        win.deleteLater()
        del qapp


def test_hard_ui() -> None:
    """硬規格驗收：版面鎖定、主題覆蓋、反選邊界、保護清單、步驟三態。"""
    import json
    import re

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QAbstractItemView, QApplication

    from guard.db import snapshot_diff as snap
    from guard.db import writer
    from guard.engine.fragment_scan import FragmentHit
    from guard.ui import main_window as mv
    from guard.ui import theme as theme

    qapp = QApplication.instance() or QApplication([])
    tmp = tempfile.mkdtemp(prefix="cg_v10_hard_")
    whitelist_path = os.path.join(tmp, "whitelist.json")
    old_wl = os.environ.get("CHEWINGGUARD_WHITELIST")
    os.environ["CHEWINGGUARD_WHITELIST"] = whitelist_path
    original = snap.find_default_db
    snap.find_default_db = lambda: None
    win = mv.MainWindow()
    try:
        path, schema, rows = make_fake_db(os.path.join(tmp, "chewing.sqlite3"))
        loaded = win.load_db(path)
        win.show()
        qapp.processEvents()

        vp0 = win.table.viewport().width()
        win.ai_toggle_btn.setChecked(True)
        qapp.processEvents()
        vp1 = win.table.viewport().width()
        win.drawer.state_label.setText(
            "Ollama：就緒（http://127.0.0.1:11434，12 個模型）" * 8)
        qapp.processEvents()
        vp2 = win.table.viewport().width()
        viewport_ok = abs(vp1 - vp0) <= 2 and abs(vp2 - vp0) <= 2

        def block(qss, selector):
            m = re.search(re.escape(selector) + r"\s*\{(.*?)\}", qss, re.S)
            return m.group(1) if m else ""

        dark = theme.build_qss(12, theme.DARK)
        light = theme.build_qss(12, theme.LIGHT)
        scroll_ok = (
            "#141922" in block(dark, "QScrollBar:vertical")
            and "#141922" in block(dark, "QScrollBar:horizontal")
            and "border-radius" in block(dark, "QScrollBar::handle:vertical")
            and "#242C3A" in block(dark, "QSplitter::handle")
            and "border-radius" in block(dark, "QSplitter::handle")
            and "border: none" in block(dark, "QAbstractScrollArea")
            and "#FFFFFF" in block(light, "QScrollBar:vertical")
        )

        header = win.table.horizontalHeader()
        table_ok = (
            win.table.horizontalScrollMode() == QAbstractItemView.ScrollMode.ScrollPerPixel
            and not header.stretchLastSection()
            and header.minimumSectionSize() >= mv.MIN_SECTION_SIZE
        )

        win.search_edit.setText("詞00")
        qapp.processEvents()
        visible = win.model.rowCount()
        win.model.clear_picked()
        win.invert_picked()
        picked_phrases = {win.model.schema.phrase_of(r) for r in win.model._rows
                          if writer.rowid_of(r) in set(win.model.picked_rowids())}
        invert_ok = (visible > 0 and len(picked_phrases) == visible
                     and all(p.startswith("詞00") for p in picked_phrases))

        win.search_edit.setText("")
        qapp.processEvents()
        win.table.selectRow(0)
        first = win.model.row_at(0)
        phrase = win.model.schema.phrase_of(first)
        rid = writer.rowid_of(first)
        win.protect_selected()
        with open(whitelist_path, encoding="utf-8") as fh:
            saved = json.load(fh)
        win.model.set_picked([
            FragmentHit(rowid=rid, phrase=phrase, tick=0, cluster_start=0,
                        cluster_size=1, delta_tick=0, level="fragment",
                        reason="測試", user_freq=0)
        ])
        cand = [p for p, _b, _r in win.model.candidate_triples()]
        whitelist_ok = phrase in saved.get("phrases", []) and phrase not in cand

        steps_ok = (win.baseline_btn.text().startswith("①")
                    and win.scan_btn.text().startswith("②")
                    and win.ai_review_btn.text().startswith("③")
                    and win.del_btn.text().startswith("④")
                    and "僅對已圈選候選做二階段語意複核" in win.ai_hint.text())

        win.model.clear_picked()
        win._refresh()
        idle_ok = (win.ai_review_btn.text() == "③ AI 複核（請先圈選）"
                   and not win.ai_review_btn.isEnabled())
        win.model.set_picked([
            FragmentHit(rowid=rid, phrase=phrase, tick=0, cluster_start=0,
                        cluster_size=1, delta_tick=0, level="fragment",
                        reason="測試", user_freq=0)
        ])
        win._refresh()
        conn_ok = (win.ai_review_btn.text() == "③ AI 複核已圈選（選用）"
                   and "請先展開 AI 設定並測試連線" in win.ai_review_btn.toolTip()
                   and win.ai_review_btn.isEnabled())
        win._on_sweep_failed("timeout（30s）")
        fail_ok = "可調高逾時後重試，目前維持規則結果" in win.ai_stats.text()

        check("V1.0 硬規格：版面鎖定／主題覆蓋／反選邊界／保護清單／步驟三態",
              loaded and viewport_ok and scroll_ok and table_ok and invert_ok
              and whitelist_ok and steps_ok and idle_ok and conn_ok and fail_ok,
              f"viewport {vp0}/{vp1}/{vp2}、捲軸={scroll_ok}、表格={table_ok}、"
              f"反選={invert_ok}({len(picked_phrases)}/{visible})、保護={whitelist_ok}、"
              f"步驟={steps_ok}/{idle_ok}/{conn_ok}/{fail_ok}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        snap.find_default_db = original
        if old_wl is None:
            os.environ.pop("CHEWINGGUARD_WHITELIST", None)
        else:
            os.environ["CHEWINGGUARD_WHITELIST"] = old_wl
        win.deleteLater()
        del qapp


def test_state_sync() -> None:
    """狀態同步驗收：圈選數與④計數一致、③④不同時發亮、展開 AI 設定不裁字。"""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QFrame, QWidget

    from guard.db import snapshot_diff as snap
    from guard.db import writer
    from guard.engine.fragment_scan import FragmentHit
    from guard.ui import main_window as mv

    qapp = QApplication.instance() or QApplication([])
    tmp = tempfile.mkdtemp(prefix="cg_v10_sync_")
    old_wl = os.environ.get("CHEWINGGUARD_WHITELIST")
    os.environ["CHEWINGGUARD_WHITELIST"] = os.path.join(tmp, "whitelist.json")
    old_dir = os.environ.get("CHEWINGGUARD_BASELINE_DIR")
    os.environ["CHEWINGGUARD_BASELINE_DIR"] = tmp
    original = snap.find_default_db
    snap.find_default_db = lambda: None
    win = mv.MainWindow()
    try:
        path, schema, _rows = make_fake_db(os.path.join(tmp, "chewing.sqlite3"))
        loaded = win.load_db(path)
        win.build_baseline()
        win.show()
        qapp.processEvents()

        win.model.clear_picked()
        win._refresh()
        zero_ok = (win.del_btn.text() == "④ 批次刪除 (0)"
                   and not win.del_btn.isEnabled()
                   and win.del_btn.objectName() != mv.GLOW_OBJECT_NAME)

        by_rid = {writer.rowid_of(r): schema.phrase_of(r) for r in win.model._rows}
        picks = [
            FragmentHit(rowid=rid, phrase=by_rid[rid], tick=0, cluster_start=0,
                        cluster_size=1, delta_tick=0, level="fragment",
                        reason="測試", user_freq=0)
            for rid in (1, 2, 3) if rid in by_rid
        ]
        win.model.set_picked(picks)
        win._refresh()
        sync_ok = (win.del_btn.text() == "④ 批次刪除 (%d)" % len(picks)
                   and win.del_btn.isEnabled()
                   and ("圈選 %d 筆" % len(picks)) in win.stat_summary.text())

        only_del_ok = (win.del_btn.objectName() == mv.GLOW_OBJECT_NAME
                       and win.ai_review_btn.objectName() != mv.GLOW_OBJECT_NAME)

        vp0 = win.table.viewport().width()
        side = win.findChild(QFrame, "sidebar")
        host = win.findChild(QWidget, "sideHost")
        win.ai_toggle_btn.setChecked(True)
        qapp.processEvents()
        win.drawer.state_label.setText("Ollama：就緒（本機 12 個模型，逾時 30 秒）" * 6)
        qapp.processEvents()
        vp1 = win.table.viewport().width()
        no_clip_ok = (
            side is not None and host is not None
            and 300 <= side.width() <= 340
            and host.minimumSizeHint().width() <= side.width()
            and all(b.width() >= b.minimumSizeHint().width()
                    for b in (win.del_btn, win.commit_btn, win.ai_review_btn))
            and abs(vp1 - vp0) <= 2
        )

        check("V1.0 狀態同步：④計數／③④互斥高亮／展開 AI 設定不裁字",
              loaded and zero_ok and sync_ok and only_del_ok and no_clip_ok,
              f"零圈選={zero_ok}、計數同步={sync_ok}、僅④發亮={only_del_ok}、"
              f"側欄 {side.width() if side else None}px／viewport {vp0}→{vp1}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        snap.find_default_db = original
        if old_dir is None:
            os.environ.pop("CHEWINGGUARD_BASELINE_DIR", None)
        else:
            os.environ["CHEWINGGUARD_BASELINE_DIR"] = old_dir
        if old_wl is None:
            os.environ.pop("CHEWINGGUARD_WHITELIST", None)
        else:
            os.environ["CHEWINGGUARD_WHITELIST"] = old_wl
        win.deleteLater()
        del qapp


def test_wake_lock() -> None:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QThread, Signal
    from PySide6.QtWidgets import QApplication

    from guard.ui import ollama_drawer as od
    from guard.ui.ollama_drawer import OllamaDrawer

    qapp = QApplication.instance() or QApplication([])
    drawer = OllamaDrawer()
    launched = []

    class _FakeStartWorker(QThread):
        finished_ok = Signal(object)
        failed = Signal(str)

        def __init__(self, exe, base_url, parent=None):
            super().__init__(parent)
            launched.append(exe)

        def cancel(self):
            pass

        def run(self):  # pragma: no cover
            pass

    orig = od.StartWorker
    od.StartWorker = _FakeStartWorker
    try:
        first = drawer.start_wake("C:/fake/ollama.exe", "http://127.0.0.1:11434")
        second = drawer.start_wake("C:/fake/ollama.exe", "http://127.0.0.1:11434")
        drawer.cancel_wake()
        ok = first and not second and len(launched) == 1 and not drawer.in_progress
    finally:
        od.StartWorker = orig
    check("V1.0 喚醒單次鎖與取消", ok, f"啟動次數={len(launched)}、第一次={first}、第二次={second}")
    drawer.deleteLater()
    del qapp


def main() -> int:
    test_baseline_delta()
    test_guide_state()
    test_window_clamp()
    test_ui()
    test_hard_ui()
    test_state_sync()
    test_wake_lock()
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\nV1.0 合計 {len(RESULTS)} 項，通過 {passed} 項，失敗 {len(RESULTS) - passed} 項")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    raise SystemExit(main())
