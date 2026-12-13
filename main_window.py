"""
main_window.py - MAS-QA-Bridge dashboard (PyQt6).

    ┌ header: brand · Browse · exe path · mode · Launch/Release/Stop · REC · ADO ┐
    ├──────────────┬──────────────────────────────────────┬─────────────────────┤
    │ Test         │  Application under test              │ Test runner (steps) │
    │ Explorer     │  (external .exe embedded here)       │ Evidence            │
    │ plan/suite/  │                                      │ Result + Publish    │
    │ points       │                                      │                     │
    └──────────────┴──────────────────────────────────────┴─────────────────────┘

Run:  python main_window.py            (uses config.yaml + ADO_PAT)
      python main_window.py --demo     (offline demo with sample ADO data)

Shortcuts: F5 pass step · F6 fail step · F7 screenshot · F9 record · Ctrl+B report bug · Ctrl+Enter publish
"""
from __future__ import annotations

import argparse
import html
import logging
import os
import shutil
import sys
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

import yaml

import autosave
from PyQt6.QtCore import QEvent, QObject, QPoint, QRunnable, QSettings, Qt, QThreadPool, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QCloseEvent, QDesktopServices, QKeySequence, QMoveEvent, QShortcut
from PyQt6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QDockWidget,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ado_test_api import AdoConfig, AdoTestClient, parse_run_link
from bug_dialog import BugDialog
from bug_report import BugReport
from evidence_capture import EvidenceBlocked, EvidenceRecorder, Region
from qa_session import BLOCKED, FAILED, NEEDS_REASON, PASSED, STEP_LABELS, UNSPECIFIED, EvidenceItem, TestPoint, TestSession
from system_info import collect_environment, get_file_version
from theme import STYLESHEET
from widgets import EvidencePanel, HostFrame, PublishPanel, RunAsDialog, StatusPill, StepRunner, TestExplorer
import run_as
from window_manager import EMBED_MODES, IS_WINDOWS, EmbedError, WindowManager, describe_exit

if IS_WINDOWS:
    import win32gui

APP_NAME = "MAS-QA-Bridge"
try:  # written by the Windows build workflow; absent when running from source
    from build_info import COMMIT as BUILD_ID
except ImportError:
    BUILD_ID = ""
# Frozen (PyInstaller) builds keep config.yaml and temp_evidence next to the .exe.
BASE_DIR = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.yaml"
MODES = [("Align (keeps its own frame)", "align"), ("Embed (SetParent)", "reparent"), ("Dock (overlay)", "dock"), ("Find window only (no changes)", "find"), ("Test A: resize only", "exp_resize"), ("Test B: frame only", "exp_frame"), ("Test C: child only", "exp_child"), ("Launch only (hands off)", "none")]
RUN_AS_CHOICES = [
    ("Run as: me", run_as.RUN_AS_CURRENT),
    ("Run as: administrator", run_as.RUN_AS_ADMIN),
    ("Run as: different user…", run_as.RUN_AS_USER),
]

log = logging.getLogger(APP_NAME)


class ConfigError(Exception):
    """config.yaml cannot be read; the message is written for the tester, not the developer."""


def _describe_yaml_error(path: Path, exc: yaml.YAMLError) -> str:
    mark = getattr(exc, "problem_mark", None)
    where, shown = "", ""
    if mark is not None:
        line_no, col = mark.line + 1, mark.column + 1
        where = f" (line {line_no}, column {col})"
        try:
            text = path.read_text(encoding="utf-8").splitlines()[mark.line]
        except (OSError, IndexError):
            text = ""
        # Never echo secrets: hide whatever follows a "pat:" / "password:" key.
        key = text.split(":", 1)[0].strip().lower()
        if key in {"pat", "password"}:
            text = text.split(":", 1)[0] + ": ****"
        if text:
            shown = f"\n\nLine {line_no} reads:\n    {text.strip()[:120]}"
    return (
        f"{path.name} has a formatting mistake{where}.{shown}\n\n"
        "Common causes:\n"
        "  • A value typed AFTER the closing quote. Put it BETWEEN the quotes:  pat: \"your-token\"\n"
        "  • A TAB character (use spaces only), or a missing quote.\n"
        "  • A Windows path in double quotes with single backslashes - use / or \\\\ , e.g. \"C:/Program Files/App/app.exe\".\n\n"
        "Tip: you do not have to put the token in the file at all - set the ADO_PAT environment variable instead.\n\n"
        f"File: {path}\n\n"
        "Fix the line and start MAS-QA-Bridge again (or delete the file to start from the defaults)."
    )


def load_config(path: Path = CONFIG_PATH) -> dict[str, Any]:
    if not path.exists():
        log.warning("Config file %s not found - using defaults", path)
        return {}
    try:
        with open(path, encoding="utf-8-sig") as fh:  # utf-8-sig: tolerate the BOM Notepad can add
            data = yaml.safe_load(fh)
    except yaml.YAMLError as exc:
        raise ConfigError(_describe_yaml_error(path, exc)) from exc
    except UnicodeDecodeError as exc:
        raise ConfigError(f"{path.name} is not saved as UTF-8 text ({exc.reason}). Re-save it as UTF-8.\n\nFile: {path}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"{path.name} must contain settings like 'ado:' and 'app:' (found {type(data).__name__}).\n\nFile: {path}")
    return data


# ----------------------------------------------------------------------------
# Background work helpers
# ----------------------------------------------------------------------------
class _ProgressSignal(QObject):
    """Carries (done, total) from a worker thread to the GUI thread."""

    changed = pyqtSignal(int, int)


class _TaskSignals(QObject):
    succeeded = pyqtSignal(object)
    failed = pyqtSignal(str)
    finished = pyqtSignal()


class Task(QRunnable):
    """Run ``fn(*args, **kwargs)`` on the global thread pool; report via Qt signals."""

    def __init__(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
        super().__init__()
        self.fn, self.args, self.kwargs = fn, args, kwargs
        self.signals = _TaskSignals()

    def run(self) -> None:
        try:
            result = self.fn(*self.args, **self.kwargs)
        except Exception as exc:  # reported to the UI
            log.debug(traceback.format_exc())
            # Our own messages are written for the tester; others get their type for the log/support.
            self.signals.failed.emit(str(exc) if isinstance(exc, EmbedError) else f"{type(exc).__name__}: {exc}")
        else:
            self.signals.succeeded.emit(result)
        finally:
            self.signals.finished.emit()


class _LogBridge(QObject):
    message = pyqtSignal(str)


class QtLogHandler(logging.Handler):
    """Forwards log records (from any thread) to widgets via a queued signal."""

    def __init__(self) -> None:
        super().__init__()
        self.bridge = _LogBridge()
        self.setFormatter(logging.Formatter("%(asctime)s  %(levelname)-7s %(message)s", "%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.bridge.message.emit(self.format(record))
        except RuntimeError:
            pass  # widget already destroyed during shutdown


# ----------------------------------------------------------------------------
# Main window
# ----------------------------------------------------------------------------
class MainWindow(QMainWindow):
    def __init__(self, config: dict[str, Any], ado_client: Optional[AdoTestClient] = None, demo: bool = False) -> None:
        super().__init__()
        self.config = config
        self.demo = demo
        self.app_cfg: dict[str, Any] = config.get("app") or {}
        self.ev_cfg: dict[str, Any] = config.get("evidence") or {}
        self.ado_cfg: dict[str, Any] = config.get("ado") or {}
        self.bug_cfg: dict[str, Any] = config.get("bug") or {}
        self.bug_meta: Optional[dict[str, Any]] = None  # severities, areas, iterations (loaded from ADO)
        self._app_version: Optional[str] = None

        self.exe_path: Optional[str] = self.app_cfg.get("default_executable") or None
        self.pool = QThreadPool.globalInstance()
        self._tasks: set[Task] = set()

        self.window_manager = WindowManager(
            find_timeout=float(self.app_cfg.get("window_find_timeout_seconds", 60)),
            settle_seconds=float(self.app_cfg.get("settle_seconds", 6)),
        )

        output_dir = Path(self.ev_cfg.get("output_dir") or "temp_evidence")
        if not output_dir.is_absolute():
            output_dir = BASE_DIR / output_dir
        self._capture_region: Optional[Region] = None
        self.recorder = EvidenceRecorder(
            region_provider=lambda: self._capture_region,
            output_dir=output_dir,
            fps=int(self.ev_cfg.get("fps", 8)),
            max_width=int(self.ev_cfg.get("max_width", 1280)),
            max_seconds=int(self.ev_cfg.get("max_seconds", 180)),
            jpeg_quality=int(self.ev_cfg.get("jpeg_quality", 90)),
            memory_budget_mb=int(self.ev_cfg.get("memory_budget_mb", 512)),
            frame_check=self._capture_blocker,
        )
        self._save_progress = _ProgressSignal(self)
        self._save_progress.changed.connect(self._on_save_progress)
        self._app_note: Optional[tuple[str, str]] = None  # shown instead of "Not running" (e.g. "Launch failed")
        self.autosave_dir = output_dir / "autosave"
        self._alive_checked_at = 0.0

        self.session: Optional[TestSession] = None
        self.session_published = False
        self._publishing = False  # a publish is in flight (guards Ctrl+Enter and the button)
        self._saving_recording = False  # a recording is being written (guards the watchdog's auto-save)
        self._find_cancel = threading.Event()  # set to stop a running window search
        self._finding_window = False
        self._search_is_refind = False
        self.loose_evidence: list[EvidenceItem] = []  # captured before a test was selected
        self._recording_ref: tuple[Optional[int], Optional[str]] = (None, None)

        self._build_ui()
        self._install_log_handler()
        self._install_shortcuts()
        self.ado_client = ado_client or self._build_ado_client()

        self._region_timer = QTimer(self)
        self._region_timer.setInterval(200)
        self._region_timer.timeout.connect(self._refresh_capture_region)
        self._region_timer.start()

        self._watchdog = QTimer(self)
        self._watchdog.setInterval(500)
        self._watchdog.timeout.connect(self._on_watchdog)
        self._watchdog.start()

        # The embedded application's modal popups disable the dashboard (their owner's parent);
        # keep it clickable. Cheap: one IsWindowEnabled call every 100 ms while embedded.
        self._guard_timer = QTimer(self)
        self._guard_timer.setInterval(100)
        self._guard_timer.timeout.connect(self._keep_dashboard_usable)
        self._guard_timer.start()
        self._modal_logged_at = 0.0

        self._set_exe_path(self.exe_path)
        self._update_controls()
        # Unpublished results are written to disk a moment after every change (see autosave.py).
        self._autosave_timer = QTimer(self)
        self._autosave_timer.setSingleShot(True)
        self._autosave_timer.setInterval(1500)
        self._autosave_timer.timeout.connect(self._autosave_now)
        self.publish_panel.comment_edit.textChanged.connect(self._schedule_autosave)
        if self.ado_client is not None:
            QTimer.singleShot(0, self.load_plans)
            QTimer.singleShot(300, self._offer_saved_results)

    # ================================================================== UI
    def _build_ui(self) -> None:
        self.is_admin = run_as.is_admin()
        self._force_close = False
        self.setWindowTitle(
            APP_NAME
            + (" — DEMO" if self.demo else "")
            + (" (Administrator)" if self.is_admin else "")
            + (f"  ·  build {BUILD_ID}" if BUILD_ID else "")
        )
        self.resize(1680, 980)
        self.setStyleSheet(STYLESHEET)

        root = QWidget()
        root.setObjectName("root")
        outer = QVBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        outer.addWidget(self._build_header())

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setHandleWidth(8)
        splitter.setChildrenCollapsible(False)
        splitter.splitterMoved.connect(lambda *_: self._on_host_resized())

        # left: test explorer
        self.explorer = TestExplorer()
        self.explorer.setMinimumWidth(250)
        self.explorer.plan_selected.connect(self.load_suites)
        self.explorer.suite_selected.connect(self.load_points)
        self.explorer.point_selected.connect(self.open_point)
        self.explorer.refresh_requested.connect(self.load_plans)
        splitter.addWidget(self.explorer)

        # centre: application under test
        centre = QWidget()
        centre_layout = QVBoxLayout(centre)
        centre_layout.setContentsMargins(0, 0, 0, 0)
        centre_layout.setSpacing(6)
        strip = QHBoxLayout()
        caption = QLabel("APPLICATION UNDER TEST")
        caption.setObjectName("panelTitle")
        self.app_name = QLabel("—")
        self.app_state = StatusPill("Not running", "idle")
        strip.addWidget(caption)
        strip.addWidget(self.app_name)
        strip.addStretch()
        strip.addWidget(self.app_state)
        centre_layout.addLayout(strip)
        self.host_frame = HostFrame()
        self.host_frame.resized.connect(self._on_host_resized)
        centre_layout.addWidget(self.host_frame, stretch=1)
        # A slim handle on the explorer's edge hides / shows the Test Explorer (more room for the app).
        self.explorer_toggle = QToolButton()
        self.explorer_toggle.setObjectName("collapseHandle")
        self.explorer_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.explorer_toggle.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        self.explorer_toggle.setFixedWidth(16)
        self.explorer_toggle.clicked.connect(self.toggle_explorer)
        centre_outer = QWidget()
        centre_row = QHBoxLayout(centre_outer)
        centre_row.setContentsMargins(0, 0, 0, 0)
        centre_row.setSpacing(4)
        centre_row.addWidget(self.explorer_toggle)
        centre_row.addWidget(centre, stretch=1)
        splitter.addWidget(centre_outer)

        # right: runner, evidence, result
        right = QWidget()
        right.setMinimumWidth(380)
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(8)
        self.runner = StepRunner()
        self.runner.step_outcome.connect(self.set_step_outcome)
        self.runner.new_run_requested.connect(self.new_run)
        self.runner.step_comment.connect(self._on_step_comment)
        self.runner.screenshot_requested.connect(self.take_screenshot)
        self.evidence_panel = EvidencePanel()
        self.evidence_panel.record_toggled.connect(self.toggle_recording)
        self.evidence_panel.screenshot_requested.connect(lambda: self.take_screenshot(self.runner.current))
        self.evidence_panel.open_requested.connect(lambda p: QDesktopServices.openUrl(QUrl.fromLocalFile(str(p))))
        self.evidence_panel.open_folder_requested.connect(self.open_evidence_folder)
        self.evidence_panel.relink_requested.connect(self.relink_evidence)
        self.evidence_panel.attach_existing_requested.connect(self.attach_to_published_run)
        default_format = str(self.ev_cfg.get("format", "MP4")).upper()
        self.evidence_panel.format_combo.setCurrentText(default_format if default_format in ("GIF", "MP4") else "MP4")
        self.evidence_panel.add_files_requested.connect(self.add_evidence_files)
        self.evidence_panel.setMinimumHeight(120)
        self.publish_panel = PublishPanel()
        self.publish_panel.bug_requested.connect(lambda: self.open_bug_dialog())
        self.runner.bug_requested.connect(self.open_bug_dialog)
        self.publish_panel.publish_requested.connect(self.publish)
        # Steps / evidence / result share the column through a splitter: drag the handles to give the
        # steps more room (the sizes are remembered).
        self._right_splitter = QSplitter(Qt.Orientation.Vertical)
        self._right_splitter.setHandleWidth(8)
        self._right_splitter.setChildrenCollapsible(False)
        self._right_splitter.addWidget(self.runner)
        self._right_splitter.addWidget(self.evidence_panel)
        self._right_splitter.addWidget(self.publish_panel)
        self._right_splitter.setStretchFactor(0, 1)
        saved = QSettings(APP_NAME, APP_NAME).value("ui/right_splitter")
        if saved is None or not self._right_splitter.restoreState(saved):
            # Most of the column for the steps; evidence and result at their smallest useful size.
            QTimer.singleShot(0, lambda: self._right_splitter.setSizes([
                max(300, self._right_splitter.height() - 150 - self.publish_panel.minimumSizeHint().height()),
                150, self.publish_panel.minimumSizeHint().height(),
            ]))
        self._right_splitter.splitterMoved.connect(
            lambda *_: QSettings(APP_NAME, APP_NAME).setValue("ui/right_splitter", self._right_splitter.saveState())
        )
        right_layout.addWidget(self._right_splitter)
        splitter.addWidget(right)

        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setStretchFactor(2, 0)
        splitter.setSizes([290, 960, 420])
        self._splitter = splitter
        self._set_explorer_visible(not bool(QSettings(APP_NAME, APP_NAME).value("ui/explorer_collapsed", False, type=bool)))

        body = QWidget()
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(10, 10, 10, 10)
        body_layout.addWidget(splitter)
        outer.addWidget(body, stretch=1)
        self.setCentralWidget(root)

        # log dock (toggle from the header)
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(3000)
        self.log_dock = QDockWidget("Log", self)
        log_panel = QWidget()
        log_layout = QVBoxLayout(log_panel)
        log_layout.setContentsMargins(6, 4, 6, 6)
        log_layout.setSpacing(4)
        log_tools = QHBoxLayout()
        self.diagnose_btn = QPushButton("Diagnose application window (Ctrl+Shift+D)")
        self.diagnose_btn.setToolTip(
            "Saves a report of the embedded application's windows (sizes, DPI, child windows) and copies it "
            "to the clipboard - send it when a page of the application does not draw correctly."
        )
        self.diagnose_btn.clicked.connect(self.diagnose_window)
        log_tools.addWidget(self.diagnose_btn)
        self.facts_btn = QPushButton("Compare how the application was started (Ctrl+Shift+P)")
        self.facts_btn.setToolTip(
            "Describes every running copy of the application (account, folder, session, elevation, environment "
            "variable NAMES) - run it once with the application started from here and once with a copy you "
            "started yourself, then compare. No variable values or secrets are included."
        )
        self.facts_btn.clicked.connect(self.process_facts)
        log_tools.addWidget(self.facts_btn)
        log_tools.addStretch()
        log_layout.addLayout(log_tools)
        log_layout.addWidget(self.log_view)
        self.log_dock.setWidget(log_panel)
        self.log_dock.setAllowedAreas(Qt.DockWidgetArea.BottomDockWidgetArea)
        self.addDockWidget(Qt.DockWidgetArea.BottomDockWidgetArea, self.log_dock)
        self.log_dock.hide()
        self.log_dock.visibilityChanged.connect(lambda _v: QTimer.singleShot(0, self._on_host_resized))

        self.statusBar().showMessage("Ready")

    def _build_header(self) -> QFrame:
        header = QFrame()
        header.setObjectName("header")
        row = QHBoxLayout(header)
        row.setContentsMargins(14, 8, 14, 8)
        row.setSpacing(8)

        brand = QLabel("MAS-QA")
        brand.setObjectName("brand")
        accent = QLabel("Bridge")
        accent.setObjectName("brandAccent")
        row.addWidget(brand)
        row.addWidget(accent)
        row.addSpacing(16)

        self.browse_btn = QPushButton("Browse…")
        self.browse_btn.setToolTip("Select the executable under test")
        self.browse_btn.clicked.connect(self.browse_executable)
        self.exe_label = QLabel()
        self.exe_label.setObjectName("exePath")
        self.exe_label.setMinimumWidth(260)
        self.mode_combo = QComboBox()
        for label, mode in MODES:
            self.mode_combo.addItem(label, mode)
        configured = str(self.app_cfg.get("embed_mode", "align"))
        self.mode_combo.setCurrentIndex(max(0, self.mode_combo.findData(configured)))
        self.mode_combo.setToolTip(
            "Align (recommended): the application keeps its own window and frame; it is only placed over\n"
            "the frame and follows the dashboard. Nothing about the window is changed.\n"
            "Embed: true child window (SetParent).\nDock: borderless window glued over the frame.\n"
            "Find window only / Test A-C / Launch only: troubleshooting modes."
        )
        self.mode_combo.currentIndexChanged.connect(self._on_mode_changed)
        self.run_as_combo = QComboBox()
        for label, mode in RUN_AS_CHOICES:
            self.run_as_combo.addItem(label, mode)
        configured_run_as = str(self.app_cfg.get("run_as", run_as.RUN_AS_CURRENT))
        self.run_as_combo.setCurrentIndex(max(0, self.run_as_combo.findData(configured_run_as)))
        self.run_as_combo.setToolTip(
            f"MAS-QA-Bridge is running as {run_as.current_account()}"
            + (" (elevated)" if self.is_admin else "")
            + ".\n'Run as: me' launches the application with this same account and elevation."
        )
        self.launch_btn = QPushButton("▶ Launch")
        self.launch_btn.setObjectName("primary")
        self.launch_btn.clicked.connect(self.launch_and_embed)
        self.release_btn = QPushButton("Pop out")
        self.release_btn.setToolTip("Give the window back to the desktop / re-embed it")
        self.release_btn.clicked.connect(self.toggle_release)
        self.kill_btn = QPushButton("■ Stop app")
        self.kill_btn.clicked.connect(self.terminate_app)
        for combo in (self.mode_combo, self.run_as_combo):
            combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(13)
        self.exe_label.setMinimumWidth(160)
        for widget in (self.browse_btn, self.exe_label, self.mode_combo, self.run_as_combo, self.launch_btn, self.release_btn, self.kill_btn):
            row.addWidget(widget, stretch=1 if widget is self.exe_label else 0)

        row.addSpacing(12)
        self.rec_pill = StatusPill("", "idle")
        self.rec_pill.hide()
        self.ado_pill = StatusPill("ADO: not configured", "warn")
        self.ado_pill.setMaximumWidth(300)
        self.bug_btn = QPushButton("🐞 Report bug")
        self.bug_btn.setObjectName("bugLink")
        self.bug_btn.setToolTip("Raise a bug for the development team (Ctrl+B)")
        self.bug_btn.clicked.connect(lambda: self.open_bug_dialog())
        self.check_btn = QPushButton("Check ADO")
        self.check_btn.setToolTip("Read-only checks: PAT, test plans, Bug fields, area/iteration paths")
        self.check_btn.clicked.connect(self.run_diagnostics)
        row.addWidget(self.bug_btn)
        self.log_btn = QPushButton("Log")
        self.log_btn.setCheckable(True)
        self.log_btn.toggled.connect(lambda on: self.log_dock.setVisible(on))
        row.addWidget(self.rec_pill)
        row.addWidget(self.ado_pill)
        row.addWidget(self.check_btn)
        row.addWidget(self.log_btn)
        return header

    def _install_log_handler(self) -> None:
        handler = QtLogHandler()
        handler.setLevel(logging.INFO)
        handler.bridge.message.connect(self.log_view.appendPlainText)
        handler.bridge.message.connect(lambda m: self.statusBar().showMessage(m.split("  ", 1)[-1], 8000))
        logging.getLogger().addHandler(handler)
        self._log_handler = handler

    def _install_shortcuts(self) -> None:
        bindings = {
            "F5": lambda: self._shortcut_step(PASSED),
            "F6": lambda: self._shortcut_step(FAILED),
            "F8": lambda: self._shortcut_step(BLOCKED),
            "Ctrl+G": lambda: self.runner.focus_goto(),
            "F7": lambda: self.take_screenshot(self.runner.current),
            "F9": self.toggle_recording,
            "Ctrl+Return": self.publish,
            "Ctrl+Enter": self.publish,
            "Ctrl+L": lambda: self.log_btn.toggle(),
            "Ctrl+B": lambda: self.open_bug_dialog(),
            "Ctrl+E": lambda: self.toggle_explorer(),
            "Ctrl+Shift+D": lambda: self.diagnose_window(),
            "Ctrl+Shift+P": lambda: self.process_facts(),
        }
        for keys, slot in bindings.items():
            shortcut = QShortcut(QKeySequence(keys), self)
            shortcut.setContext(Qt.ShortcutContext.ApplicationShortcut)
            shortcut.activated.connect(slot)

    def _build_ado_client(self) -> Optional[AdoTestClient]:
        try:
            client = AdoTestClient(AdoConfig.from_dict(self.ado_cfg))
        except ValueError as exc:
            log.warning("ADO integration disabled: %s", exc)
            self.explorer.set_message(f"Azure DevOps is not configured.<br><i>{exc}</i><br>Edit config.yaml and set ADO_PAT.")
            return None
        return client

    # ============================================================ helpers
    def _run_task(
        self,
        fn: Callable[..., Any],
        *args: Any,
        on_success: Optional[Callable[[Any], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
        on_finished: Optional[Callable[[], None]] = None,
        **kwargs: Any,
    ) -> None:
        task = Task(fn, *args, **kwargs)
        if on_success:
            task.signals.succeeded.connect(on_success)
        task.signals.failed.connect(on_error or self._show_error)
        task.signals.finished.connect(lambda: self._tasks.discard(task))
        if on_finished:
            task.signals.finished.connect(on_finished)
        self._tasks.add(task)  # keep a Python reference while it runs
        self.pool.start(task)

    def _show_error(self, message: str) -> None:
        log.error(message)
        QMessageBox.critical(self, APP_NAME, message)

    def _set_exe_path(self, path: Optional[str]) -> None:
        self.exe_path = path
        self._app_version = get_file_version(path)
        self.exe_label.setText(path or "No executable selected")
        self.exe_label.setToolTip(path or "")
        self.app_name.setText(os.path.basename(path) if path else ("Contoso Orders (demo)" if self.demo else "—"))
        self._update_controls()

    @property
    def embed_mode(self) -> str:
        return self.mode_combo.currentData()

    def _update_controls(self) -> None:
        wm = self.window_manager
        embedded = wm.is_embedded
        has_window = wm.window_exists()
        self.launch_btn.setEnabled(bool(self.exe_path) and IS_WINDOWS)
        self.release_btn.setEnabled(has_window)
        self.release_btn.setText("Pop out" if embedded or not has_window else "Re-embed")
        self.kill_btn.setEnabled(wm.pid is not None)
        self.host_frame.placeholder.setVisible(not embedded and not self.demo)
        has_session = self.session is not None
        self.publish_panel.publish_btn.setEnabled(has_session and self.ado_client is not None and not self._publishing)
        self.publish_panel.bug_btn.setEnabled(self.ado_client is not None)
        self.bug_btn.setEnabled(self.ado_client is not None)
        self.check_btn.setEnabled(self.ado_client is not None)
        who = f" · {wm.run_as_label}" if wm.run_as_label else ""
        if embedded:
            self.app_state.set_state(f"{ {'reparent': 'Embedded', 'dock': 'Docked', 'align': 'Aligned'}.get(wm.mode, wm.mode) } · PID {wm.pid}{who}", "ok")
        elif has_window:
            self.app_state.set_state(f"Separate window · PID {wm.pid}{who}", "info")
        elif wm.pid is not None:
            if self._finding_window:
                self.app_state.set_state("Waiting for its next window…" if self._search_is_refind else "Starting…", "warn")
            elif self._app_note:  # e.g. "Application crashed" while Windows' crash message keeps it alive
                self.app_state.set_state(*self._app_note)
            else:
                self.app_state.set_state(f"Running · window not placed · PID {wm.pid}{who}", "info")
        elif self._app_note:
            self.app_state.set_state(*self._app_note)
        else:
            self.app_state.set_state("Demo app" if self.demo else "Not running", "info" if self.demo else "idle")

    def _refresh_capture_region(self) -> None:
        """Compute the host frame's rectangle in physical screen pixels."""
        frame = self.host_frame
        if not frame.isVisible():
            self._capture_region = None
            return
        if IS_WINDOWS:
            hwnd = frame.native_handle()
            left, top, right, bottom = win32gui.GetClientRect(hwnd)
            x, y = win32gui.ClientToScreen(hwnd, (0, 0))
            region = {"left": x, "top": y, "width": right - left, "height": bottom - top}
        else:
            ratio = frame.devicePixelRatioF()
            origin = frame.mapToGlobal(QPoint(0, 0))
            region = {
                "left": round(origin.x() * ratio),
                "top": round(origin.y() * ratio),
                "width": round(frame.width() * ratio),
                "height": round(frame.height() * ratio),
            }
        self._capture_region = region

    # ================================================== application under test
    def browse_executable(self) -> None:
        start_dir = os.path.dirname(self.exe_path) if self.exe_path else os.path.expanduser("~")
        path, _ = QFileDialog.getOpenFileName(
            self, "Select application to test", start_dir, "Executables (*.exe);;All files (*)"
        )
        if path:
            self._set_exe_path(os.path.normpath(path))
            log.info("Selected executable: %s", self.exe_path)

    def launch_and_embed(self) -> None:
        if not IS_WINDOWS:
            QMessageBox.warning(self, APP_NAME, "Launching and embedding apps requires Windows.")
            return
        if not self.exe_path:
            self.browse_executable()
            if not self.exe_path:
                return
        if not os.path.isfile(self.exe_path):
            self._show_error(f"The application was not found:\n{self.exe_path}\n\nUse Browse… to select it.")
            return
        if self.window_manager.pid is not None and self.window_manager.is_running:
            answer = QMessageBox.question(self, APP_NAME, "An application is already running. Stop it and launch again?")
            if answer != QMessageBox.StandardButton.Yes:
                return
            self._find_cancel.set()
            self.window_manager.terminate()

        mode = self.run_as_combo.currentData()
        credentials = None
        if mode == run_as.RUN_AS_ADMIN and not self.is_admin:
            choice = self._ask_elevation()
            if choice == "restart":
                self.restart_as_admin()
                return
            if choice is None:
                return
        elif mode == run_as.RUN_AS_USER:
            credentials = self._ask_credentials()
            if credentials is None:
                return

        self._app_note = None
        try:
            self.window_manager.launch(
                self.exe_path,
                args=self.app_cfg.get("launch_args") or [],
                run_as_mode=mode,
                credentials=credentials,
                environment=self.app_cfg.get("environment") or {},
                method=str(self.app_cfg.get("launch_method") or "direct"),
            )
        except PermissionError as exc:
            self._show_error(str(exc))
            return
        except Exception as exc:
            self._show_error(f"Could not launch {self.exe_path}: {exc}")
            return

        if self.embed_mode == "none":
            # Diagnostic mode: start the application and do nothing else to it (no window search, no re-parenting).
            self.statusBar().showMessage(f"Started PID {self.window_manager.pid} - not touching its window (Launch only)")
            self._update_controls()
            return
        self._start_window_search(on_error=self._on_find_error)
        self.launch_btn.setEnabled(False)
        self._update_controls()

    def _start_window_search(self, on_error: Callable[[str], None], tree_only: bool = False) -> None:
        """Look for the application's main window on a worker thread, then embed it in the current mode."""
        self._find_cancel.set()  # an earlier search (e.g. for an application that has since died) must not embed
        self._find_cancel = threading.Event()
        cancel = self._find_cancel
        self._finding_window = True
        self._search_is_refind = tree_only

        def finished() -> None:
            if cancel is self._find_cancel:
                self._finding_window = False
            self._update_controls()

        def found(hwnd: int) -> None:
            if not cancel.is_set():  # Stop / a new launch while the window was being looked for
                self._embed_window(hwnd)

        self._run_task(
            self.window_manager.find_window,
            title_contains=self.app_cfg.get("window_title_contains") or None,
            cancel=cancel,
            tree_only=tree_only,
            on_success=found,
            on_error=lambda message: None if cancel.is_set() else on_error(message),
            on_finished=finished,
        )

    @staticmethod
    def _crash_note(message: str) -> Optional[tuple[str, str]]:
        return ("Application crashed", "err") if "crashed" in message else None

    def _on_find_error(self, message: str) -> None:
        wm = self.window_manager
        crashed = self._crash_note(message)
        if not wm.is_running:  # it never showed a window and is gone: the launch failed
            wm.pid = None
            self._app_note = crashed or ("Launch failed", "err")
        elif crashed:  # still alive while Windows shows its crash message: Stop app stays available
            self._app_note = crashed
        self._update_controls()
        self._show_error(message)

    def _ask_elevation(self) -> Optional[str]:
        box = QMessageBox(self)
        box.setWindowTitle(APP_NAME)
        box.setIcon(QMessageBox.Icon.Question)
        box.setText("Run the application as administrator")
        box.setInformativeText(
            "MAS-QA-Bridge is not running as administrator. Windows does not allow a non-elevated "
            "program to embed an elevated window.\n\n"
            "• Restart MAS-QA-Bridge as administrator (recommended): the app is embedded as usual.\n"
            "• Launch elevated in a separate window: works, but the app stays outside the dashboard "
            "(recording still captures the screen area)."
        )
        restart = box.addButton("Restart as administrator", QMessageBox.ButtonRole.AcceptRole)
        separate = box.addButton("Separate window", QMessageBox.ButtonRole.ActionRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.exec()
        if box.clickedButton() is restart:
            return "restart"
        if box.clickedButton() is separate:
            return "separate"
        return None

    def bring_to_front(self) -> None:
        """Another copy of the bridge was started: show this one instead."""
        if self.isMinimized():
            self.showNormal()
        self.show()
        self.raise_()
        self.activateWindow()

    def restart_as_admin(self) -> None:
        if self._session_dirty():
            self._autosave_now()
            answer = QMessageBox.question(
                self, APP_NAME, "Restart as administrator? The unpublished results are saved and offered again after the restart."
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        extra = ["--demo"] if self.demo and "--demo" not in sys.argv else []
        if "--after-restart" not in sys.argv:
            extra.append("--after-restart")  # the new copy waits for this one to close
        if run_as.restart_self_as_admin(extra):
            self._force_close = True
            self.close()
        else:
            self._show_error("Could not restart as administrator (the UAC prompt was cancelled or failed).")

    def _ask_credentials(self) -> Optional[run_as.Credentials]:
        account = str(self.app_cfg.get("run_as_account") or getattr(self, "_last_account", "") or "")
        dialog = RunAsDialog(account, run_as.load_password(account) or "", self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        self._last_account = dialog.account
        try:
            if dialog.remember.isChecked():
                run_as.save_password(dialog.account, dialog.password)
            else:
                run_as.forget_password(dialog.account)
        except Exception as exc:
            log.warning("Credential Manager not available: %s", exc)
        return run_as.Credentials.parse(dialog.account, dialog.password)

    def _embed_window(self, hwnd: Optional[int] = None) -> None:
        if self.embed_mode.startswith("exp_"):  # diagnostic: apply exactly one embedding step
            try:
                note = self.window_manager.experiment(
                    self.embed_mode[4:], self.host_frame.native_handle(), hwnd or self.window_manager.hwnd
                )
            except Exception as exc:
                self._show_error(f"Experiment failed: {exc}")
                return
            log.info("Experiment %s", note)
            self.statusBar().showMessage(f"Experiment applied - {note}")
            self._update_controls()
            return
        if self.embed_mode not in EMBED_MODES:  # "find" / "none" diagnostics: leave the window exactly as it is
            self.statusBar().showMessage("Found the window - leaving it untouched")
            self._update_controls()
            return
        allowed, reason = self.window_manager.can_embed()
        if not allowed:
            # Elevated app with a non-elevated dashboard: leave it as its own window.
            log.info("Not embedding: %s", reason)
            self.statusBar().showMessage("Running elevated in a separate window (restart as administrator to embed)")
            self._update_controls()
            return
        try:
            self.window_manager.embed(
                self.host_frame.native_handle(),
                hwnd or self.window_manager.hwnd,
                mode=self.embed_mode,
                owner_hwnd=int(self.winId()),
            )
            if self.isMinimized() and self.embed_mode == "align":
                self.window_manager.set_minimised(True)  # placed now, shown when the dashboard is restored
        except EmbedError as exc:
            self._show_error(str(exc))
        except Exception as exc:  # e.g. the window closed while it was being embedded
            log.debug(traceback.format_exc())
            self._show_error(f"Could not place the application window: {exc}")
        self._update_controls()

    def diagnose_window(self) -> None:
        """Write a report of the application's windows next to the evidence and copy it to the clipboard."""
        wm = self.window_manager
        if not IS_WINDOWS or not wm.window_exists():
            QMessageBox.information(self, APP_NAME, "There is no application window to diagnose. Launch the application first.")
            return
        try:
            report = wm.diagnostics_report(int(self.winId()))
        except Exception as exc:
            self._show_error(f"Could not collect diagnostics: {exc}")
            return
        report += f"\n\n(build {BUILD_ID or 'source'}; embed mode: {self.embed_mode})"
        self.recorder.output_dir.mkdir(parents=True, exist_ok=True)
        path = self.recorder.output_dir / f"embed_diagnostics_{datetime.now():%Y%m%d_%H%M%S}.txt"
        path.write_text(report, encoding="utf-8")
        QApplication.clipboard().setText(report)
        log.info("Diagnostics saved to %s", path)
        QMessageBox.information(
            self,
            APP_NAME,
            f"Saved to:\n{path}\n\nThe report is also on the clipboard. Do this while the page that draws "
            "incorrectly is on screen, then send the file.",
        )

    def process_facts(self) -> None:
        """Describe every running copy of the application, to compare how each was started."""
        if not IS_WINDOWS:
            return
        name = os.path.basename(self.exe_path) if self.exe_path else ""
        if not name:
            QMessageBox.information(self, APP_NAME, "Select the application (Browse…) first.")
            return
        try:
            report = self.window_manager.process_facts_report(name)
        except Exception as exc:
            self._show_error(f"Could not collect process facts: {exc}")
            return
        report += f"\n\n(build {BUILD_ID or 'source'})"
        self.recorder.output_dir.mkdir(parents=True, exist_ok=True)
        path = self.recorder.output_dir / f"process_facts_{datetime.now():%Y%m%d_%H%M%S}.txt"
        path.write_text(report, encoding="utf-8")
        QApplication.clipboard().setText(report)
        log.info("Process facts saved to %s", path)
        QMessageBox.information(
            self,
            APP_NAME,
            f"Saved to:\n{path}\n\nAlso on the clipboard. Variable values are not included, only names "
            "(plus a few harmless ones such as the user name and folders).",
        )

    def toggle_release(self) -> None:
        if self.window_manager.is_embedded:
            self.window_manager.release()
        elif self.window_manager.window_exists():
            self._embed_window()
        self._update_controls()

    def _on_mode_changed(self) -> None:
        if not self.window_manager.is_embedded:
            return
        if self.embed_mode in EMBED_MODES:
            self._embed_window()  # re-embed in the new mode
        else:  # a troubleshooting mode: give the window back untouched
            self.window_manager.release()
            self.statusBar().showMessage("Window released - the selected mode leaves it as it is")
            self._update_controls()

    def terminate_app(self) -> None:
        self._find_cancel.set()
        self.window_manager.terminate()
        self._app_note = None
        self._update_controls()

    def _on_host_resized(self) -> None:
        if not self.isMinimized():  # fit_to_host shows the window, which a minimised dashboard has hidden
            self.window_manager.fit_to_host()
        self._refresh_capture_region()

    def moveEvent(self, event: QMoveEvent) -> None:  # keeps a docked window glued to the frame
        super().moveEvent(event)
        if self.window_manager.mode in ("dock", "align") and not self.isMinimized():
            self.window_manager.fit_to_host()

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        wm = self.window_manager
        if event.type() == QEvent.Type.ActivationChange and self.isActiveWindow():
            # After Windows has finished bringing the dashboard forward (doing it during the
            # activation itself is undone a moment later - the application ended up behind).
            QTimer.singleShot(0, self._keep_stacking)
            QTimer.singleShot(150, self._keep_stacking)
        elif event.type() == QEvent.Type.WindowStateChange and wm.mode == "align" and wm.is_embedded:
            # An aligned application is an independent window: hide it with the dashboard, bring it back after.
            if self.isMinimized():
                wm.set_minimised(True)
            else:
                wm.set_minimised(False)
                wm.fit_to_host()
                wm.raise_over_dashboard()

    def _keep_stacking(self) -> None:
        """Align: the application stays above the dashboard; Align/Dock: the dashboard's prompts stay above it."""
        wm = self.window_manager
        if not IS_WINDOWS or wm.mode not in ("align", "dock") or not wm.is_embedded:
            return
        prompts = [int(w.winId()) for w in QApplication.topLevelWidgets() if isinstance(w, QDialog) and w.isVisible()]
        wm.keep_stacking(int(self.winId()), prompts)

    def _capture_blocker(self, region: Region) -> Optional[str]:
        """Why a capture of ``region`` would not show the application (None = it does). Any thread."""
        if self.demo or not IS_WINDOWS:
            return None  # the demo application is part of the dashboard itself
        return self.window_manager.capture_blocker(region)

    def _keep_dashboard_usable(self) -> None:
        self._keep_stacking()
        if self.window_manager.keep_dashboard_enabled():
            now = time.monotonic()
            if now - self._modal_logged_at > 10:
                self._modal_logged_at = now
                log.info("The application opened a modal popup - keeping the dashboard usable "
                         "(if popups still misbehave, choose 'Align' in the header).")

    def _on_watchdog(self) -> None:
        wm = self.window_manager
        if wm.hwnd and not wm.window_exists() and not self._finding_window:
            was_placed = wm.is_placed  # a popped-out window is not followed: the tester took it out
            wm.forget()
            if was_placed and wm.launched_process_alive:
                # E.g. a login form closed and the main form is still to come: follow the next window
                # of the process the dashboard started (never another copy the tester started).
                log.info("Application window closed but the application is still running - looking for its next window")
                self._start_window_search(on_error=self._on_refind_error, tree_only=True)
            elif wm.launched_process_alive:  # e.g. a popped-out window closed: Stop must still work
                log.info("Application window was closed (the application is still running)")
            else:  # whatever else runs under the same name (a copy the tester started) is not ours
                code = run_as.handle_exit_code(wm.process.handle) if wm.process else None
                wm.pid = None
                if code not in (None, 0):  # it did not close normally: say so instead of a silent "Not running"
                    message = describe_exit(code, "while it was in use")
                    log.warning("%s", message)
                    self._app_note = ("Application crashed", "err") if "crashed" in message else ("Application closed", "warn")
                    QTimer.singleShot(0, lambda m=message: QMessageBox.warning(self, APP_NAME, m))
                else:
                    log.info("Application window was closed")
                    self._app_note = ("Application closed", "idle")
            self._update_controls()
        elif wm.pid is not None and not wm.hwnd and not self._finding_window:
            # Started, but no window is (or will be) placed: notice when it exits ("Launch only",
            # a window that was never found, a popped-out window that closed). Every 2 s - a process scan.
            now = time.monotonic()
            if now - self._alive_checked_at > 2:
                self._alive_checked_at = now
                if not wm.is_running:
                    log.info("The application has exited")
                    wm.pid = None
                    self._app_note = self._app_note or ("Application closed", "idle")
                    self._update_controls()
        if self._saving_recording:
            pass  # being written; don't save it a second time
        elif self.recorder.is_recording:
            text = f"{int(self.recorder.elapsed // 60):02d}:{int(self.recorder.elapsed % 60):02d}"
            paused = self.recorder.blocked_reason
            # (kind stays "rec": a capture that stops by itself must still be saved)
            self.rec_pill.set_state(f"⏸ REC {text} · application hidden" if paused else f"● REC {text}", "rec")
            self.rec_pill.setToolTip(f"Not recording: {paused}" if paused else "")
            self.rec_pill.show()
            self.evidence_panel.set_recording(True, text)
        elif self._recording_awaits_save():
            # Capture stopped by itself (max length reached) - save what we have.
            self.stop_recording()

    def _recording_awaits_save(self) -> bool:
        """The capture stopped by itself (maximum length) and what it recorded has not been saved yet."""
        return (not self._saving_recording and not self.recorder.is_recording
                and not self.rec_pill.isHidden() and self.rec_pill.property("kind") == "rec")

    def _on_refind_error(self, message: str) -> None:
        # This search started because the window in use disappeared - word the exit that way.
        message = message.replace("before showing its window", "while it was in use")
        log.info("No further application window: %s", message)
        crashed = self._crash_note(message)
        if not self.window_manager.is_running:
            self.window_manager.pid = None
            self._app_note = crashed or ("Application closed", "idle")
        elif crashed:
            self._app_note = crashed
        if crashed:
            self._update_controls()
            QMessageBox.warning(self, APP_NAME, message)
        self._update_controls()

    # ===================================================== ADO: browse
    def load_plans(self) -> None:
        self.ado_pill.set_state("ADO: connecting…", "warn")
        self._run_task(self.ado_client.list_plans, on_success=self._on_plans, on_error=self._on_ado_error)

    def _on_plans(self, plans: list[dict]) -> None:
        cfg = self.ado_client.config
        self.ado_pill.set_state(f"ADO ✓ {cfg.organization}/{cfg.project}" + (" · demo" if self.demo else ""), "ok")
        if not plans:
            self.explorer.set_message("No active test plans in this project.")
        self.explorer.set_plans(plans, select_id=cfg.test_plan_id)
        if self.bug_meta is None:
            self._run_task(
                self.ado_client.bug_metadata,
                self.bug_work_item_type,
                on_success=lambda meta: setattr(self, "bug_meta", meta),
                on_error=lambda msg: log.warning("Bug form will use defaults - could not read bug metadata: %s", msg),
            )

    def load_suites(self, plan_id: int) -> None:
        self.explorer.set_message("Loading suites…")
        self._run_task(
            self.ado_client.list_suites,
            plan_id,
            on_success=lambda suites: self.explorer.set_suites(plan_id, suites),
            on_error=self._on_ado_error,
        )

    def load_points(self, plan_id: int, suite_id: int) -> None:
        self.explorer.set_message("Loading test points…")
        self._run_task(
            self.ado_client.list_points, plan_id, suite_id, on_success=self.explorer.set_points, on_error=self._on_ado_error
        )

    def open_point(self, point: TestPoint) -> None:
        if self.session and self.session.point.id == point.id:
            if self.session_published or self._session_dirty():
                self.new_run()  # clicking the open test again = run it again
            return
        if self._session_dirty():
            box = QMessageBox(QMessageBox.Icon.Question, APP_NAME,
                              f"TC {self.session.point.test_case_id} has unpublished results.", parent=self)
            box.setInformativeText("Keep them saved on this computer (offered again when you reopen that test), or discard them?")
            keep = box.addButton("Keep saved", QMessageBox.ButtonRole.AcceptRole)
            discard = box.addButton("Discard", QMessageBox.ButtonRole.DestructiveRole)
            box.addButton(QMessageBox.StandardButton.Cancel)
            box.exec()
            if box.clickedButton() is keep:
                self._autosave_now()
            elif box.clickedButton() is discard:
                self._autosave_timer.stop()
                autosave.discard(self.autosave_dir, self.session.point.id)
            else:
                self.explorer.select_point(self.session.point.id)
                return
        self.statusBar().showMessage(f"Loading steps for TC {point.test_case_id}…")
        self._run_task(self.ado_client.load_session, point, on_success=self._on_session_loaded, on_error=self._on_ado_error)

    def new_run(self) -> None:
        """Run the open test again from the beginning (fresh steps from Azure DevOps)."""
        if self.session is None or self.ado_client is None:
            return
        session = self.session
        if self._session_dirty():
            text = (f"Start TC {session.point.test_case_id} again from the beginning?\n\n"
                    f"The current results ({session.done_count} of {len(session.steps)} steps marked) "
                    "have not been published and will be discarded. Evidence files stay in the evidence folder.")
        elif self.session_published:
            text = f"Start a new run of TC {session.point.test_case_id}? The published result stays in Azure DevOps."
        else:
            text = f"Reload TC {session.point.test_case_id} from Azure DevOps?"
        buttons = QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        if QMessageBox.question(self, APP_NAME, text, buttons, QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return  # (No is the default: an accidental Enter must not throw results away)
        self._autosave_timer.stop()
        autosave.discard(self.autosave_dir, session.point.id)
        self.statusBar().showMessage(f"Starting a new run of TC {session.point.test_case_id}…")
        self._run_task(
            self.ado_client.load_session, session.point,
            on_success=lambda fresh: self._on_session_loaded(fresh, fresh_run=True),
            on_error=self._on_ado_error,
        )

    def _on_session_loaded(self, session: TestSession, saved: Optional[dict[str, Any]] = None,
                           fresh_run: bool = False) -> None:
        """Show a freshly loaded test. ``saved``: autosaved results to put back (already confirmed)."""
        self._autosave_timer.stop()
        carried = self.loose_evidence if self.session is None else []  # (a new run starts without the old evidence)
        self.session = session
        self.session.evidence.extend(carried)
        self.loose_evidence = []
        self.session_published = False
        if saved is None and not fresh_run:
            found = autosave.find(self.autosave_dir, session.point.id)
            if found is not None:
                answer = QMessageBox.question(
                    self, APP_NAME, f"Restore the unpublished results of this test?\n\n{autosave.summary(found)}",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                )
                if answer == QMessageBox.StandardButton.Yes:
                    saved = found
                else:
                    autosave.discard(self.autosave_dir, session.point.id)
        notes = autosave.apply(session, saved) if saved else []
        self.runner.load(session)
        self.publish_panel.reset()
        if saved:
            self.publish_panel.comment_edit.setPlainText(saved.get("result_comment") or "")
            self.publish_panel.show_bugs(session.bugs)
            log.info("Restored the unpublished results of TC %s", session.point.test_case_id)
            for note in notes:
                log.warning("%s", note)
        self._refresh_session_views()
        log.info("Loaded TC %s '%s' (%d steps)", session.point.test_case_id, session.point.title, len(session.steps))

    # ------------------------------------------------------------ autosave
    def _schedule_autosave(self) -> None:
        if self.session is not None:
            self._autosave_timer.start()  # restarts: written once typing pauses

    def _autosave_now(self) -> None:
        self._autosave_timer.stop()
        if self.session is None:
            return
        if self.session_published or not self._session_dirty():
            autosave.discard(self.autosave_dir, self.session.point.id)
            return
        try:
            autosave.save(self.autosave_dir, self.session, self.publish_panel.comment_edit.toPlainText())
        except OSError as exc:
            log.warning("Could not save the unpublished results: %s", exc)

    def _offer_saved_results(self) -> None:
        """At start-up: offer the most recent unpublished results that were saved."""
        if self.session is not None or self.ado_client is None:
            return
        found = autosave.all_saved(self.autosave_dir)
        if not found:
            return
        latest = found[0]
        more = f"\n\n({len(found) - 1} other test(s) also have saved results - they are offered when you open them.)" if len(found) > 1 else ""
        answer = QMessageBox.question(
            self, APP_NAME,
            f"Unpublished results from an earlier session were found:\n\n{autosave.summary(latest)}\n\nRestore them now?{more}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return  # kept: offered again when that test is opened
        point = autosave.point_of(latest)
        self.statusBar().showMessage(f"Restoring TC {point.test_case_id}…")
        self._run_task(
            self.ado_client.load_session, point,
            on_success=lambda session: self._on_session_loaded(session, latest),
            on_error=self._on_ado_error,
        )

    def _session_dirty(self) -> bool:
        return bool(self.session and not self.session_published and (self.session.done_count or self.session.evidence))

    def _on_ado_error(self, message: str) -> None:
        self.ado_pill.set_state("ADO: error", "err")
        self._show_error(message)

    # ===================================================== steps
    def set_step_outcome(self, index: int, outcome: str) -> None:
        if not self.session or not (0 <= index < len(self.session.steps)):
            return
        self.session.set_step_outcome(index, outcome)
        self.runner.set_current(index)
        self._refresh_session_views()
        if outcome == PASSED:
            self.runner.advance()
        elif outcome == FAILED or outcome in NEEDS_REASON:
            self.runner.cards[index].comment_edit.setFocus()

    def _on_step_comment(self, index: int, text: str) -> None:
        if self.session and 0 <= index < len(self.session.steps):
            self.session.steps[index].comment = text.strip()
            self._schedule_autosave()

    def _shortcut_step(self, outcome: str) -> None:
        if self.session and self.runner.current >= 0:
            self.set_step_outcome(self.runner.current, outcome)

    def _refresh_session_views(self) -> None:
        self.runner.refresh()
        items = self.session.evidence if self.session else self.loose_evidence
        self.evidence_panel.set_items(items)
        self.evidence_panel.set_steps([(st.number, st.action) for st in self.session.steps] if self.session else [])
        self.publish_panel.show_suggestion(self.session.suggested_outcome() if self.session else None)
        self._update_controls()
        self._schedule_autosave()

    # ===================================================== explorer
    def _set_explorer_visible(self, visible: bool) -> None:
        self.explorer.setVisible(visible)
        self.explorer_toggle.setText("‹" if visible else "›")
        self.explorer_toggle.setToolTip(
            "Hide the Test Explorer (Ctrl+E)" if visible else "Show the Test Explorer (Ctrl+E)"
        )
        QTimer.singleShot(0, self._on_host_resized)

    def toggle_explorer(self) -> None:
        visible = not self.explorer.isVisible()
        self._set_explorer_visible(visible)
        QSettings(APP_NAME, APP_NAME).setValue("ui/explorer_collapsed", not visible)

    # ===================================================== evidence
    def _evidence_name(self, suffix: str) -> str:
        stamp = f"{datetime.now():%Y%m%d_%H%M%S}"
        if self.session:
            return f"TC{self.session.point.test_case_id}_{suffix}_{stamp}"
        return f"{suffix}_{stamp}"

    def _add_evidence(self, item: EvidenceItem) -> None:
        (self.session.evidence if self.session else self.loose_evidence).append(item)
        self._refresh_session_views()

    def _step_ref(self, index: Optional[int]) -> tuple[Optional[int], Optional[str]]:
        if self.session and index is not None and 0 <= index < len(self.session.steps):
            step = self.session.steps[index]
            return step.number, step.action_path
        return None, None

    def take_screenshot(self, step_index: Optional[int] = None) -> None:
        self._refresh_capture_region()
        number, path_ref = self._step_ref(step_index)
        try:
            path = self.recorder.screenshot(self._evidence_name(f"step{number}" if number else "shot"))
        except EvidenceBlocked as exc:
            self._warn_not_captured("Screenshot", str(exc))
            return
        except Exception as exc:
            self._show_error(f"Screenshot failed: {exc}")
            return
        self._add_evidence(EvidenceItem(path, "screenshot", number, path_ref))

    def add_evidence_files(self) -> None:
        """Add existing files (e.g. the application's GeneralException.log) as evidence for the current step.

        A copy goes into the evidence folder, so the file uploaded is the one seen now even if the
        application keeps writing to the original."""
        step_index = self.runner.current if self.session else None
        number, path_ref = self._step_ref(step_index)
        start = str(Path(self.exe_path).parent) if self.exe_path else str(Path.home())
        paths, _ = QFileDialog.getOpenFileNames(
            self, f"Add files as evidence{f' for step {number}' if number else ''}", start, "All files (*)"
        )
        if not paths:
            return
        self.recorder.output_dir.mkdir(parents=True, exist_ok=True)
        problems = []
        for source in map(Path, paths):
            target = self.recorder.output_dir / f"{self._evidence_name(f'step{number}' if number else 'file')}_{source.name}"
            try:
                if source.stat().st_size > 100 * 1024 * 1024:
                    problems.append(f"{source.name}: over the 100 MB attachment limit")
                    continue
                shutil.copy2(source, target)
            except OSError as exc:
                problems.append(f"{source.name}: {exc}")
                continue
            self._add_evidence(EvidenceItem(target, "file", number, path_ref))
            log.info("Added %s as evidence for %s", source.name, f"step {number}" if number else "the whole test")
        if problems:
            QMessageBox.warning(self, APP_NAME, "Not added:\n" + "\n".join(problems))

    def _warn_not_captured(self, what: str, reason: str, parent: Optional[QWidget] = None) -> None:
        log.warning("%s not saved: %s", what, reason)
        QMessageBox.warning(
            parent or self, APP_NAME,
            f"{what} not saved - it would not show the application:\n{reason}.\n\n"
            "Bring the application to the front (close or move what covers it) and try again.",
        )

    def relink_evidence(self, item: EvidenceItem, step_index: Optional[int]) -> None:
        """Link a screenshot / recording to another step (or the whole test)."""
        item.step_number, item.step_action_path = self._step_ref(step_index)
        item.uploaded_to.clear()  # a new link means a new upload; copies already in Azure DevOps stay where they are
        self._refresh_session_views()
        log.info("%s is now linked to %s", item.path.name, f"step {item.step_number}" if item.step_number else "the whole test")

    def attach_to_published_run(self) -> None:
        """Add the checked evidence (with its step links) to a run that is already published."""
        if self.ado_client is None:
            return
        items = [e for e in (self.session.evidence if self.session else self.loose_evidence) if e.attach and e.path.exists()]
        if not items:
            QMessageBox.information(self, APP_NAME, "There is no checked evidence to add.")
            return
        default = ""
        if self.session and self.session.run_id:
            default = f"{self.ado_client.run_web_url(self.session.run_id)}&resultId={self.session.result_id}"
        text, ok = QInputDialog.getText(
            self,
            "Add evidence to a published run",
            "Paste the run's address from Azure DevOps (it contains runId=…&resultId=…) or the run number:",
            text=default,
        )
        if not ok or not text.strip():
            return
        try:
            run_id, result_id = parse_run_link(text)
        except ValueError as exc:
            QMessageBox.warning(self, APP_NAME, str(exc))
            return

        def confirm(info: dict[str, Any]) -> None:
            pending = [e for e in items if info["run_id"] not in e.uploaded_to]
            if not pending:
                QMessageBox.information(self, APP_NAME, "Everything checked has already been uploaded to that run.")
                return
            wanted = self.session.point.test_case_id if self.session else None
            warning = ""
            if wanted and info["test_case_id"] and info["test_case_id"] != wanted:
                warning = (
                    f"\n\n⚠ That run is for test case #{info['test_case_id']}, but you are testing #{wanted}. "
                    "Continue only if this is the right run."
                )
            lines = "\n".join(
                f"  • {e.path.name} → " + (f"step {e.step_number}" if e.step_number else "whole test") for e in pending
            )
            answer = QMessageBox.question(
                self,
                "Add evidence to a published run",
                f"Run #{info['run_id']} · result {info['result_id']}\n"
                f"Test case #{info['test_case_id']} {info['test_case_title']} ({info['outcome']})\n\n"
                f"Add {len(pending)} file(s)?\n{lines}{warning}",
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
            self.evidence_panel.attach_existing_btn.setEnabled(False)
            self._run_task(
                self.ado_client.attach_evidence,
                info["run_id"],
                info["result_id"],
                pending,
                on_success=self._on_evidence_attached,
                on_finished=lambda: (self.evidence_panel.attach_existing_btn.setEnabled(True), self._refresh_session_views()),
            )

        self.statusBar().showMessage(f"Looking up run {run_id}…")
        self._run_task(self.ado_client.inspect_result, run_id, result_id, on_success=confirm)

    def _on_evidence_attached(self, report: dict[str, Any]) -> None:
        lines = [f"✔ {len(report['attachments'])} file(s) added to <a style='color:#79b0ff' href='{report['url']}'>run #{report['run_id']}</a>"]
        lines += [f"&nbsp;&nbsp;{a}" for a in report["attachments"]]
        lines += [f"<span style='color:#e3b341'>⚠ {w}</span>" for w in report["attachment_warnings"]]
        self.publish_panel.status.setText("<br>".join(lines))
        log.info("Added %d file(s) to run %s", len(report["attachments"]), report["run_id"])

    def toggle_recording(self) -> None:
        if self._saving_recording:
            return  # F9 while the last recording is still being written
        if self.recorder.is_recording or self._recording_awaits_save():
            self.stop_recording()  # (a capture that stopped at its maximum length is saved, not discarded)
            return
        self._refresh_capture_region()
        reason = self._capture_blocker(self._capture_region) if self._capture_region else None
        if reason:
            self._warn_not_captured("Recording", reason)
            return
        try:
            self.recorder.start()
        except Exception as exc:
            self._show_error(str(exc))
            return
        # A recording is linked to the step that is current when it starts (right-click it to change).
        linked = str(self.ev_cfg.get("recording_links_to", "step")).lower() == "step"
        self._recording_ref = self._step_ref(self.runner.current) if linked else (None, None)
        self.evidence_panel.set_recording(True, "00:00")

    def _begin_saving_recording(self) -> Callable[[], EvidenceItem]:
        """Mark the recording as being saved (GUI thread) and return the worker-thread job that writes it.

        Everything read from widgets / the session is captured here, not on the worker thread."""
        self._saving_recording = True
        self.evidence_panel.record_btn.setEnabled(False)
        self.evidence_panel.set_recording(False)
        self.rec_pill.set_state("Saving…", "warn")
        self.rec_pill.show()
        mp4 = self.evidence_panel.format_combo.currentText() == "MP4"
        name = self._evidence_name("recording")
        number, action_path = self._recording_ref
        recorder = self.recorder
        signal = self._save_progress.changed
        last = [-1]

        def progress(done: int, total: int) -> None:  # worker thread: only emit when the percentage moves
            percent = 100 * done // max(1, total)
            if percent != last[0]:
                last[0] = percent
                signal.emit(done, total)

        def save() -> EvidenceItem:
            save_to = recorder.stop_and_save_mp4 if mp4 else recorder.stop_and_save_gif
            path = save_to(name, progress)
            if recorder.skipped_frames:
                log.warning("%s: %.0f s left out while the application was not visible (%s)", path.name,
                            recorder.skipped_frames / max(1, recorder.fps), recorder.last_blocked_reason)
            return EvidenceItem(path, "recording", number, action_path)

        return save

    def _on_save_progress(self, done: int, total: int) -> None:
        if self._saving_recording:
            self.rec_pill.set_state(f"Saving… {100 * done // max(1, total)}%", "warn")

    def _end_saving_recording(self) -> None:
        self._saving_recording = False
        self.evidence_panel.record_btn.setEnabled(True)
        self.rec_pill.hide()

    def stop_recording(self) -> None:
        if self._saving_recording:
            return
        self._run_task(
            self._begin_saving_recording(),
            on_success=self._add_evidence,
            on_finished=self._end_saving_recording,
        )

    def open_evidence_folder(self) -> None:
        self.recorder.output_dir.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.recorder.output_dir)))

    # ===================================================== publish
    def publish(self) -> None:
        if self.session is None or self.ado_client is None or self._publishing:
            return
        if self._saving_recording:
            QMessageBox.information(self, APP_NAME, "The recording is still being saved. Publish again in a moment.")
            return
        session = self.session
        if self.session_published:
            answer = QMessageBox.question(
                self, APP_NAME, "This test has already been published. Publish it again as a new run?"
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        suggested = session.suggested_outcome()
        outcome = self.publish_panel.chosen_outcome(suggested)
        if outcome is None:
            QMessageBox.information(
                self,
                APP_NAME,
                "Not every step has a result yet.\nMark the remaining steps, or pick an outcome explicitly.",
            )
            return
        missing = session.steps_missing_reason
        if missing:
            listed = ", ".join(f"{s.number} ({STEP_LABELS[s.outcome]})" for s in missing[:8]) + ("…" if len(missing) > 8 else "")
            QMessageBox.information(
                self, APP_NAME, f"Write the reason for every Blocked or Not run step before publishing.\n\nMissing: step {listed}"
            )
            self.runner.set_current(session.steps.index(missing[0]))
            self.runner.cards[self.runner.current].comment_edit.setFocus()
            return
        unmarked = session.unmarked_steps
        if unmarked:
            numbers = ", ".join(str(s.number) for s in unmarked[:12]) + ("…" if len(unmarked) > 12 else "")
            box = QMessageBox(QMessageBox.Icon.Warning, APP_NAME,
                              f"Only {session.done_count} of {len(session.steps)} steps are marked.", parent=self)
            box.setInformativeText(
                f"Not marked: step {numbers}.\n\nPublish as {outcome} anyway? Steps without a result are "
                "published without one - mark steps you could not execute as Blocked or Not run (with the reason)."
            )
            publish_btn = box.addButton(f"Publish as {outcome}", QMessageBox.ButtonRole.AcceptRole)
            box.addButton("Go to first unmarked step", QMessageBox.ButtonRole.RejectRole)
            box.exec()
            if box.clickedButton() is not publish_btn:
                self.runner.set_current(session.steps.index(unmarked[0]))
                return

        if outcome == FAILED and not session.bugs:
            box = QMessageBox(QMessageBox.Icon.Question, APP_NAME, "This test failed but no bug has been raised yet.", parent=self)
            report_btn = box.addButton("Report bug first", QMessageBox.ButtonRole.AcceptRole)
            box.addButton("Publish without bug", QMessageBox.ButtonRole.DestructiveRole)
            cancel_btn = box.addButton(QMessageBox.StandardButton.Cancel)
            box.exec()
            if box.clickedButton() is cancel_btn:
                return
            if box.clickedButton() is report_btn:
                self.open_bug_dialog()
                if not session.bugs:
                    return  # bug form was cancelled

        comment = self.publish_panel.comment_edit.toPlainText().strip() or None
        # Includes a recording that stopped by itself (maximum length) and has not been saved yet.
        unsaved = self.recorder.is_recording or self._recording_awaits_save()
        stop_recording = unsaved and bool(self.ev_cfg.get("auto_stop_on_publish", True))

        save_recording = self._begin_saving_recording() if stop_recording else None
        client = self.ado_client

        def job() -> dict[str, Any]:
            problem = None
            if save_recording is not None:
                try:
                    session.evidence.append(save_recording())  # must be in the session before it is uploaded
                except Exception as exc:  # e.g. no frames captured: publish the result anyway
                    problem = f"The recording could not be saved: {exc}"
            report = client.record_execution(session, outcome, comment)
            if problem:
                report.setdefault("attachment_warnings", []).append(problem)
            return report

        def finished() -> None:
            self._publishing = False
            if save_recording is not None:
                self._end_saving_recording()
            self._refresh_session_views()

        self._publishing = True
        self.publish_panel.publish_btn.setEnabled(False)
        self.publish_panel.status.setText(f"Publishing <b>{html.escape(outcome)}</b>…")
        self._run_task(
            job,
            on_success=lambda report: self._on_published(session, report),
            on_error=self._on_publish_error,
            on_finished=finished,
        )

    def _on_published(self, session: TestSession, report: dict[str, Any]) -> None:
        self.explorer.set_point_outcome(session.point.id, report["outcome"])
        autosave.discard(self.autosave_dir, session.point.id)  # published: nothing left to restore
        if session is not self.session:  # another test was opened while this one was being published
            log.info("Published %s for TC %s (run %s)", report["outcome"], session.point.test_case_id, report["run_id"])
            self.statusBar().showMessage(f"TC {session.point.test_case_id} published as {report['outcome']} (run {report['run_id']})")
            return
        self.session_published = True
        lines = [f"✔ <b>{report['outcome']}</b> published → <a style='color:#79b0ff' href='{report['url']}'>run #{report['run_id']}</a>"]
        for entry in report["attachments"]:
            lines.append(f"&nbsp;&nbsp;📎 {entry}")
        for warning in report.get("attachment_warnings", []):
            lines.append(f"<span style='color:#e3b341'>⚠ {warning}</span>")
        for bug in report.get("bugs", []):
            lines.append(f"🐞 <a style='color:#79b0ff' href='{bug['url']}'>Bug #{bug['id']}</a> linked to this result")
        self.publish_panel.status.setText("<br>".join(lines))
        log.info("Published %s (run %s, result %s)", report["outcome"], report["run_id"], report["result_id"])

    def _on_publish_error(self, message: str) -> None:
        self.publish_panel.status.setText(f"<span style='color:#ff7b72'>✖ {html.escape(message)}</span>")
        self._show_error(message)

    # ===================================================== bugs
    @property
    def bug_work_item_type(self) -> str:
        return str(self.bug_cfg.get("work_item_type") or "Bug")

    def _screen_description(self) -> str:
        screen = self.screen()
        if screen is None:
            return ""
        size, ratio = screen.size(), screen.devicePixelRatio()
        return f"{round(size.width() * ratio)}×{round(size.height() * ratio)} @ {round(ratio * 100)}% scaling"

    def _new_bug_report(self, step_index: Optional[int]) -> BugReport:
        session = self.session
        environment = collect_environment(
            exe_path=self.exe_path,
            app_version=self.bug_cfg.get("app_version") or self._app_version,
            screen=self._screen_description(),
            configuration=session.point.configuration if session else None,
            include_machine_name=bool(self.bug_cfg.get("include_machine_name", True)),
        )
        if self.window_manager.run_as_label:
            environment["Application ran as"] = self.window_manager.run_as_label
        found_in = str(self.bug_cfg.get("app_version") or self._app_version or "")
        report = BugReport.from_session(session, step_index, environment, found_in)
        if session is None:
            report.attachments = [e.path for e in self.loose_evidence if e.attach and e.path.exists()]
        report.area_path = str(self.bug_cfg.get("default_area_path") or "")
        report.iteration_path = str(self.bug_cfg.get("default_iteration_path") or "")
        report.assigned_to = str(self.bug_cfg.get("default_assigned_to") or "")
        report.severity = str(self.bug_cfg.get("default_severity") or report.severity)
        report.extra_fields = {str(k): str(v) for k, v in (self.bug_cfg.get("extra_fields") or {}).items()}
        # Pre-fill a required field from config only if the project really asks for it.
        for spec in (self.bug_meta or {}).get("required_custom", []):
            report.required_extra[spec["ref"]] = spec["name"]
        report.tags = list(dict.fromkeys([*(self.bug_cfg.get("tags") or ["MAS-QA-Bridge"]), *(
            [session.point.configuration] if session and session.point.configuration else [])]))
        return report

    def open_bug_dialog(self, step_index: Optional[int] = None) -> None:
        """Open the bug form, pre-filled from the current test (or blank for exploratory testing)."""
        if self.ado_client is None:
            QMessageBox.warning(self, APP_NAME, "Azure DevOps is not configured - see config.yaml.")
            return
        if self.session and step_index is not None:
            self._on_step_comment(step_index, self.runner.cards[step_index].comment_text())

        dialog = BugDialog(self._new_bug_report(step_index), self.bug_meta, self.recorder.output_dir / "bug_drafts", self)

        def on_screenshot() -> None:
            dialog.hide()  # don't capture the form itself

            def capture() -> None:
                self._refresh_capture_region()
                try:
                    path = self.recorder.screenshot(self._evidence_name("bug"))
                    self._add_evidence(EvidenceItem(path, "screenshot"))
                    dialog.add_attachment(path)
                except EvidenceBlocked as exc:
                    dialog.show()
                    self._warn_not_captured("Screenshot", str(exc), dialog)
                    return
                except Exception as exc:
                    log.error("Screenshot failed: %s", exc)
                dialog.show()

            QTimer.singleShot(350, capture)

        def on_submit(report: BugReport) -> None:
            self._run_task(
                self.ado_client.create_bug,
                report,
                self.bug_work_item_type,
                on_success=dialog.submission_succeeded,
                on_error=dialog.submission_failed,
            )

        dialog.screenshot_requested.connect(on_screenshot)
        dialog.submit_requested.connect(on_submit)
        dialog.exec()
        if dialog.created_bug:
            self._on_bug_created(dialog.created_bug)

    def _on_bug_created(self, bug: dict[str, Any]) -> None:
        if self.session:
            self.session.bugs.append(bug)
            self.publish_panel.show_bugs(self.session.bugs)
        skipped = f"<br><i>Skipped fields not in your process: {', '.join(bug['skipped_fields'])}</i>" if bug.get("skipped_fields") else ""
        linked = " and linked to the test result" if self.session and self.session.result_id else ""
        box = QMessageBox(self)
        box.setWindowTitle(APP_NAME)
        box.setTextFormat(Qt.TextFormat.RichText)
        box.setText(
            f"🐞 <b>Bug #{bug['id']}</b> created{linked}.<br><a style='color:#79b0ff' href='{html.escape(str(bug['url']), quote=True)}'>{html.escape(str(bug['title']))}</a>"
            f"<br>{len(bug.get('attachments', []))} attachment(s) uploaded.{skipped}"
        )
        box.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        box.exec()

    def run_diagnostics(self) -> None:
        if self.ado_client is None:
            return
        self.check_btn.setEnabled(False)
        self.ado_pill.set_state("ADO: checking…", "warn")

        def show(checks: list[tuple[str, bool, str]]) -> None:
            ok = all(passed for _, passed, _ in checks)
            self.ado_pill.set_state("ADO: ready" if ok else "ADO: problems", "ok" if ok else "err")
            rows = "".join(
                f"<tr><td>{'✅' if passed else '❌'}</td><td><b>{html.escape(name)}</b></td><td>{detail if passed else html.escape(str(detail)).replace(chr(10), '<br>')}</td></tr>" for name, passed, detail in checks
            )
            box = QMessageBox(self)
            box.setWindowTitle("Azure DevOps check")
            box.setTextFormat(Qt.TextFormat.RichText)
            box.setText(f"<table cellpadding='4'>{rows}</table>")
            box.exec()

        self._run_task(
            self.ado_client.run_diagnostics,
            self.bug_work_item_type,
            on_success=show,
            on_finished=lambda: self.check_btn.setEnabled(True),
        )

    # ============================================================ shutdown
    def closeEvent(self, event: QCloseEvent) -> None:
        if self._session_dirty():
            self._autosave_now()  # offered again at the next start
        if self._session_dirty() and not self._force_close:
            answer = QMessageBox.question(
                self, APP_NAME,
                "There are unpublished results. They are saved on this computer and offered again when you "
                "start MAS-QA-Bridge.\n\nQuit now?",
            )
            if answer != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
        self._find_cancel.set()
        self._region_timer.stop()
        self._watchdog.stop()
        self._guard_timer.stop()
        if self.recorder.is_recording:
            self.recorder.stop()
        if str(self.app_cfg.get("on_exit", "release")).lower() == "terminate":
            self.window_manager.terminate()
        else:
            self.window_manager.release()
        self.pool.waitForDone(5000)
        logging.getLogger().removeHandler(self._log_handler)
        super().closeEvent(event)


def install_excepthook() -> None:
    """Report unexpected errors instead of dying: without ``sys.excepthook`` PyQt6 aborts the whole
    application when a slot raises (unpublished results, the recording and the window layout are lost)."""
    showing = False
    shown: set[tuple[str, str, int]] = set()  # each error is shown once (a timer could repeat it forever)

    def hook(exc_type: type[BaseException], exc: BaseException, tb: Any) -> None:
        nonlocal showing
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc, tb)
            return
        log.error("Unexpected error:\n%s", "".join(traceback.format_exception(exc_type, exc, tb)))
        frames = traceback.extract_tb(tb)
        where = (exc_type.__name__, frames[-1].filename, frames[-1].lineno or 0) if frames else (exc_type.__name__, "", 0)
        on_gui_thread = threading.current_thread() is threading.main_thread()
        if showing or where in shown or not on_gui_thread or QApplication.instance() is None:
            return  # one message at a time, once per error; everything is in the log
        shown.add(where)
        showing = True
        try:
            QMessageBox.critical(
                None, APP_NAME,
                f"Unexpected error: {exc_type.__name__}: {exc}\n\nThe dashboard keeps running. "
                "Details are in the log (Ctrl+L).",
            )
        except Exception:
            pass
        finally:
            showing = False

    sys.excepthook = hook


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=APP_NAME)
    parser.add_argument("--demo", action="store_true", help="offline demo with sample Azure DevOps data")
    parser.add_argument("--config", type=Path, default=CONFIG_PATH, help="path to config.yaml")
    parser.add_argument("--self-test", action="store_true", help="check the installation (no window) and exit")
    parser.add_argument("--after-restart", action="store_true", help=argparse.SUPPRESS)  # restarted as administrator
    args, qt_args = parser.parse_known_args(argv)

    if args.self_test:
        from self_test import run_self_test

        return run_self_test(BASE_DIR, args.config)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    app = QApplication([sys.argv[0], *qt_args])
    app.setApplicationName(APP_NAME)
    install_excepthook()

    from single_instance import SingleInstance, instance_key

    instance = SingleInstance(instance_key(args.demo))
    # After "Restart as administrator" the previous copy is still closing: give it a moment.
    if not instance.claim(wait_seconds=15 if args.after_restart else 0):
        if instance.notify_other():
            log.info("MAS-QA-Bridge is already open - brought it to the front")
            return 0
        answer = QMessageBox.question(
            None, APP_NAME,
            "MAS-QA-Bridge is already open (perhaps as administrator), but it could not be brought "
            "to the front.\n\nOpen another copy anyway? Two copies drive the same application and "
            "write evidence side by side.",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return 0
    else:
        instance.listen()

    client = None
    if args.demo:
        from demo_data import DemoAdoClient

        client = DemoAdoClient()
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        log.error("%s", exc)
        QMessageBox.critical(None, f"{APP_NAME} - settings file problem", str(exc))
        return 2
    window = MainWindow(config, ado_client=client, demo=args.demo)
    instance.activated.connect(window.bring_to_front)
    app.aboutToQuit.connect(instance.release)
    if args.demo:
        from demo_data import DemoAppWidget

        demo_app = DemoAppWidget(window.host_frame)
        demo_app.setGeometry(window.host_frame.rect().adjusted(1, 1, -1, -1))
        window.host_frame.resized.connect(
            lambda: demo_app.setGeometry(window.host_frame.rect().adjusted(1, 1, -1, -1))
        )
        demo_app.show()
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
