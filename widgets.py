"""
widgets.py - Reusable UI building blocks for the MAS-QA-Bridge dashboard.

    HostFrame      central frame that hosts the application under test
    TestExplorer   plan -> suite tree -> test points (left column)
    StepRunner     test case header + step cards with Pass/Fail/screenshot
    EvidencePanel  record / screenshot controls and captured evidence list (relink to a step, add to a run)
    PublishPanel   outcome, comment, bugs raised and Publish button
    StatusPill     small coloured status badge
    RunAsDialog    account + password for "Run as different user"
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from PyQt6.QtCore import QPoint, QSize, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QIcon, QPainter, QPixmap, QResizeEvent
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSizePolicy,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from qa_session import (
    BLOCKED, FAILED, NEEDS_REASON, NOT_RUN, PASSED, STEP_LABELS, UNSPECIFIED, EvidenceItem, TestPoint, TestSession,
)
from theme import OUTCOME_COLORS

OUTCOME_CHOICES = ["Auto (from steps)", "Passed", "Failed", "Blocked", "NotApplicable"]


def repolish(widget: QWidget) -> None:
    """Re-apply the stylesheet after a dynamic property change."""
    widget.style().unpolish(widget)
    widget.style().polish(widget)


def dot_icon(color: str, size: int = 10) -> QIcon:
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setBrush(QColor(color))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.drawEllipse(0, 0, size, size)
    painter.end()
    return QIcon(pixmap)


def panel(title: str) -> tuple[QFrame, QVBoxLayout]:
    frame = QFrame()
    frame.setObjectName("panel")
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(12, 10, 12, 12)
    layout.setSpacing(8)
    label = QLabel(title.upper())
    label.setObjectName("panelTitle")
    layout.addWidget(label)
    return frame, layout


class StatusPill(QLabel):
    def __init__(self, text: str = "", kind: str = "idle", parent: Optional[QWidget] = None) -> None:
        super().__init__(text, parent)
        self.setObjectName("pill")
        self.set_state(text, kind)

    def set_state(self, text: str, kind: str = "idle") -> None:
        self.setText(text)
        self.setProperty("kind", kind)
        repolish(self)


# ----------------------------------------------------------------------------
class HostFrame(QFrame):
    """Central frame whose native HWND hosts the external application."""

    resized = pyqtSignal()

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("hostFrame")
        self.setMinimumSize(480, 360)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        # Give this frame (only) its own native window handle for SetParent.
        self.setAttribute(Qt.WidgetAttribute.WA_DontCreateNativeAncestors)
        self.setAttribute(Qt.WidgetAttribute.WA_NativeWindow)

        self.placeholder = QLabel(
            "<div style='font-size:34px'>⧉</div>"
            "<p><b>No application under test</b></p>"
            "<p>Browse to an executable and press <b>Launch</b>.<br>"
            "Its window will be embedded here.</p>",
            self,
        )
        self.placeholder.setObjectName("placeholder")
        self.placeholder.setAlignment(Qt.AlignmentFlag.AlignCenter)

    def native_handle(self) -> int:
        return int(self.winId())

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self.placeholder.setGeometry(self.rect())
        self.resized.emit()


# ----------------------------------------------------------------------------
class TestExplorer(QFrame):
    """Plan selector, suite tree and the test points of the selected suite."""

    plan_selected = pyqtSignal(int)
    suite_selected = pyqtSignal(int, int)  # plan id, suite id
    point_selected = pyqtSignal(object)  # TestPoint
    refresh_requested = pyqtSignal()

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("panel")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 12)
        layout.setSpacing(8)

        head = QHBoxLayout()
        title = QLabel("TEST EXPLORER")
        title.setObjectName("panelTitle")
        self.refresh_btn = QToolButton()
        self.refresh_btn.setText("⟳")
        self.refresh_btn.setToolTip("Reload plans, suites and points from Azure DevOps")
        self.refresh_btn.clicked.connect(self.refresh_requested)
        head.addWidget(title)
        head.addStretch()
        head.addWidget(self.refresh_btn)
        layout.addLayout(head)

        self.plan_combo = QComboBox()
        self.plan_combo.setPlaceholderText("Select a test plan")
        self.plan_combo.currentIndexChanged.connect(self._on_plan_changed)
        layout.addWidget(self.plan_combo)

        self.suite_tree = QTreeWidget()
        self.suite_tree.setHeaderHidden(True)
        self.suite_tree.setIndentation(14)
        self.suite_tree.setMaximumHeight(170)
        self.suite_tree.currentItemChanged.connect(self._on_suite_changed)
        layout.addWidget(self.suite_tree)

        self.filter_edit = QLineEdit()
        self.filter_edit.setPlaceholderText("Filter test cases…")
        self.filter_edit.setClearButtonEnabled(True)
        self.filter_edit.textChanged.connect(self._apply_filter)
        layout.addWidget(self.filter_edit)

        self.point_list = QListWidget()
        self.point_list.setIconSize(QSize(10, 10))
        self.point_list.setWordWrap(True)
        self.point_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.point_list.itemActivated.connect(self._on_point_activated)
        self.point_list.itemClicked.connect(self._on_point_activated)
        layout.addWidget(self.point_list, stretch=1)

        self.summary = QLabel("")
        self.summary.setObjectName("muted")
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)

        self._points: list[TestPoint] = []
        self._plan_id: Optional[int] = None

    # ------------------------------------------------------------------ data
    def set_message(self, text: str) -> None:
        self.summary.setText(text)

    def set_plans(self, plans: list[dict], select_id: Optional[int] = None) -> None:
        self.plan_combo.blockSignals(True)
        self.plan_combo.clear()
        for plan in plans:
            self.plan_combo.addItem(f"{plan['name']}  (#{plan['id']})", plan["id"])
        index = self.plan_combo.findData(select_id) if select_id else -1
        if index < 0 and plans:
            index = 0
        self.plan_combo.setCurrentIndex(index)
        self.plan_combo.blockSignals(False)
        if index >= 0:
            self._on_plan_changed(index)

    def set_suites(self, plan_id: int, suites: list[dict]) -> None:
        self._plan_id = plan_id
        self.suite_tree.blockSignals(True)
        self.suite_tree.clear()
        items: dict[int, QTreeWidgetItem] = {}
        for suite in suites:
            item = QTreeWidgetItem([suite["name"]])
            item.setData(0, Qt.ItemDataRole.UserRole, suite["id"])
            item.setToolTip(0, f"Suite #{suite['id']} · {suite.get('type', '')}")
            items[suite["id"]] = item
        for suite in suites:
            parent = items.get(suite.get("parent_id"))
            if parent is not None:
                parent.addChild(items[suite["id"]])
            else:
                self.suite_tree.addTopLevelItem(items[suite["id"]])
        self.suite_tree.expandAll()
        self.suite_tree.blockSignals(False)
        # Prefer the first child suite (the root suite is usually empty).
        first = self.suite_tree.topLevelItem(0)
        if first is not None:
            self.suite_tree.setCurrentItem(first.child(0) or first)

    def set_points(self, points: list[TestPoint]) -> None:
        self._points = points
        self.point_list.clear()
        for point in points:
            text = f"{point.title}\nTC {point.test_case_id}" + (f" · {point.configuration}" if point.configuration else "")
            item = QListWidgetItem(dot_icon(OUTCOME_COLORS.get(point.outcome, OUTCOME_COLORS[UNSPECIFIED])), text)
            item.setData(Qt.ItemDataRole.UserRole, point)
            item.setToolTip(f"Point #{point.id} · last outcome: {point.outcome}\nTester: {point.tester or '—'}")
            self.point_list.addItem(item)
        self._apply_filter(self.filter_edit.text())
        self._update_summary()

    def set_point_outcome(self, point_id: int, outcome: str) -> None:
        for i in range(self.point_list.count()):
            item = self.point_list.item(i)
            point: TestPoint = item.data(Qt.ItemDataRole.UserRole)
            if point.id == point_id:
                point.outcome = outcome
                item.setIcon(dot_icon(OUTCOME_COLORS.get(outcome, OUTCOME_COLORS[UNSPECIFIED])))
        self._update_summary()

    def select_point(self, point_id: int) -> None:
        for i in range(self.point_list.count()):
            if self.point_list.item(i).data(Qt.ItemDataRole.UserRole).id == point_id:
                self.point_list.setCurrentRow(i)

    # ------------------------------------------------------------- handlers
    def _update_summary(self) -> None:
        counts: dict[str, int] = {}
        for p in self._points:
            counts[p.outcome] = counts.get(p.outcome, 0) + 1
        parts = [f"{len(self._points)} test points"]
        for outcome in ("Passed", "Failed", "Blocked"):
            if counts.get(outcome):
                parts.append(f"<span style='color:{OUTCOME_COLORS[outcome]}'>{counts[outcome]} {outcome.lower()}</span>")
        self.summary.setText(" · ".join(parts))

    def _apply_filter(self, text: str) -> None:
        needle = text.strip().lower()
        for i in range(self.point_list.count()):
            item = self.point_list.item(i)
            item.setHidden(bool(needle) and needle not in item.text().lower())

    def _on_plan_changed(self, index: int) -> None:
        plan_id = self.plan_combo.itemData(index)
        if plan_id is not None:
            self.plan_selected.emit(int(plan_id))

    def _on_suite_changed(self, current: Optional[QTreeWidgetItem], _previous: object) -> None:
        if current is not None and self._plan_id is not None:
            self.suite_selected.emit(self._plan_id, int(current.data(0, Qt.ItemDataRole.UserRole)))

    def _on_point_activated(self, item: QListWidgetItem) -> None:
        self.point_selected.emit(item.data(Qt.ItemDataRole.UserRole))


# ----------------------------------------------------------------------------
class GrowingTextEdit(QPlainTextEdit):
    """Multi-line box that grows with its text (2 to ``max_lines`` lines, then scrolls)."""

    def __init__(self, max_lines: int = 8, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.max_lines = max_lines
        self.setTabChangesFocus(True)  # Tab moves on, as in the one-line box it replaces
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.document().documentLayout().documentSizeChanged.connect(lambda *_: self._fit())
        self._fit()

    def _fit(self) -> None:
        line = self.fontMetrics().lineSpacing()
        lines = max(2, min(self.max_lines, int(self.document().size().height()) or 1))
        margins = self.contentsMargins()
        frame = int(self.document().documentMargin() * 2) + margins.top() + margins.bottom() + 4
        self.setFixedHeight(lines * line + frame)

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        self._fit()  # re-wrapping at a new width changes the line count


_REASON_PROMPTS = {
    FAILED: "Actual result - what happened instead (several lines are fine)…",
    BLOCKED: "Why is this step blocked? (required)",
    NOT_RUN: "Why was this step not run? (required)",
}


class StepCard(QFrame):
    outcome_clicked = pyqtSignal(int, str)
    comment_edited = pyqtSignal(int, str)
    screenshot_clicked = pyqtSignal(int)
    bug_clicked = pyqtSignal(int)
    activated = pyqtSignal(int)

    def __init__(self, index: int, number: int, action: str, expected: str, shared_title: Optional[str]) -> None:
        super().__init__()
        self.index = index
        self.setObjectName("stepCard")
        self.setProperty("current", False)
        self.setProperty("outcome", UNSPECIFIED)

        grid = QHBoxLayout(self)
        grid.setContentsMargins(8, 6, 8, 6)
        grid.setSpacing(8)
        badge = QLabel(str(number))
        badge.setObjectName("stepNo")
        grid.addWidget(badge, alignment=Qt.AlignmentFlag.AlignTop)

        body = QVBoxLayout()
        body.setSpacing(3)
        if shared_title:
            tag = QLabel(f"↳ Shared steps: {shared_title}")
            tag.setObjectName("sharedTag")
            body.addWidget(tag)
        action_label = QLabel(action or "—")
        action_label.setWordWrap(True)
        body.addWidget(action_label)
        if expected:
            expected_label = QLabel(f"Expected: {expected}")
            expected_label.setObjectName("expected")
            expected_label.setWordWrap(True)
            body.addWidget(expected_label)
        self.comment_edit = GrowingTextEdit()
        self.comment_edit.setPlaceholderText(_REASON_PROMPTS[FAILED])
        self.comment_edit.setVisible(False)
        # textChanged (not editingFinished): a refresh must never wipe what the tester is typing.
        self.comment_edit.textChanged.connect(lambda: self.comment_edited.emit(self.index, self.comment_edit.toPlainText()))
        self.bug_btn = QPushButton("🐞 Report bug for this step")
        self.bug_btn.setObjectName("bugLink")
        self.bug_btn.setVisible(False)
        self.bug_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.bug_btn.clicked.connect(lambda: self.bug_clicked.emit(self.index))
        self.comment_edit.setMinimumWidth(60)
        body.addWidget(self.comment_edit)
        body.addWidget(self.bug_btn, alignment=Qt.AlignmentFlag.AlignLeft)
        grid.addLayout(body, stretch=1)

        buttons = QVBoxLayout()
        buttons.setSpacing(4)
        row = QHBoxLayout()
        row.setSpacing(4)
        self.pass_btn = self._tool("✓", "stepPass", "Pass this step (F5)", checkable=True)
        self.fail_btn = self._tool("✗", "stepFail", "Fail this step (F6)", checkable=True)
        self.shot_btn = self._tool("📷", "stepShot", "Screenshot for this step (F7)")
        self.more_btn = self._tool("⊘", "stepMore", "Blocked (F8) or Not run - with a reason")
        self.more_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        more = QMenu(self.more_btn)
        self._more_actions = {}
        for outcome in (BLOCKED, NOT_RUN):
            action = more.addAction(STEP_LABELS[outcome], lambda o=outcome: self._toggle(o))
            action.setCheckable(True)
            self._more_actions[outcome] = action
        self.more_btn.setMenu(more)
        self.pass_btn.clicked.connect(lambda: self._toggle(PASSED))
        self.fail_btn.clicked.connect(lambda: self._toggle(FAILED))
        self.shot_btn.clicked.connect(lambda: self.screenshot_clicked.emit(self.index))
        row.addWidget(self.pass_btn)
        row.addWidget(self.fail_btn)
        buttons.addLayout(row)
        row2 = QHBoxLayout()  # two short rows keep the card narrow, so the step text gets the width
        row2.setSpacing(4)
        row2.addWidget(self.more_btn)
        row2.addWidget(self.shot_btn)
        buttons.addLayout(row2)
        self.shot_count = QLabel("")
        self.shot_count.setObjectName("muted")
        self.shot_count.setAlignment(Qt.AlignmentFlag.AlignRight)
        buttons.addWidget(self.shot_count)
        buttons.addStretch()
        grid.addLayout(buttons)

    def _tool(self, text: str, name: str, tip: str, checkable: bool = False) -> QToolButton:
        btn = QToolButton()
        btn.setText(text)
        btn.setObjectName(name)
        btn.setToolTip(tip)
        btn.setCheckable(checkable)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        return btn

    def _toggle(self, outcome: str) -> None:
        current = self.property("outcome")
        self.outcome_clicked.emit(self.index, UNSPECIFIED if current == outcome else outcome)

    def mousePressEvent(self, event: object) -> None:  # noqa: N802 - Qt API
        self.activated.emit(self.index)
        super().mousePressEvent(event)

    def set_outcome(self, outcome: str, comment: str = "") -> None:
        self.setProperty("outcome", outcome)
        self.pass_btn.setChecked(outcome == PASSED)
        self.fail_btn.setChecked(outcome == FAILED)
        for other, action in self._more_actions.items():
            action.setChecked(outcome == other)
        self.more_btn.setText("⊘ " + STEP_LABELS[outcome] if outcome in NEEDS_REASON else "⊘")
        self.more_btn.setProperty("marked", outcome in NEEDS_REASON)
        repolish(self.more_btn)
        self.comment_edit.setVisible(outcome == FAILED or outcome in NEEDS_REASON)
        if outcome in _REASON_PROMPTS:
            self.comment_edit.setPlaceholderText(_REASON_PROMPTS[outcome])
        self.bug_btn.setVisible(outcome == FAILED)
        if comment != self.comment_edit.toPlainText():
            self.comment_edit.setPlainText(comment)
        repolish(self)

    def comment_text(self) -> str:
        return self.comment_edit.toPlainText()

    def set_current(self, current: bool) -> None:
        self.setProperty("current", current)
        repolish(self)

    def set_evidence_count(self, count: int) -> None:
        self.shot_count.setText(f"{count} 📎" if count else "")


class StepRunner(QFrame):
    step_outcome = pyqtSignal(int, str)
    step_comment = pyqtSignal(int, str)
    screenshot_requested = pyqtSignal(int)
    bug_requested = pyqtSignal(int)
    new_run_requested = pyqtSignal()

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("panel")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 12)
        layout.setSpacing(6)
        head = QHBoxLayout()
        title = QLabel("TEST RUNNER")
        title.setObjectName("panelTitle")
        self.new_run_btn = QToolButton()
        self.new_run_btn.setText("↻ New run")
        self.new_run_btn.setToolTip("Start this test again from the beginning (reloads its steps from Azure DevOps)")
        self.new_run_btn.setEnabled(False)
        self.new_run_btn.clicked.connect(self.new_run_requested)
        head.addWidget(title)
        head.addStretch()
        head.addWidget(self.new_run_btn)
        layout.addLayout(head)

        self.case_id = QLabel("")
        self.case_id.setObjectName("caseId")
        self.case_title = QLabel("Select a test point in the Test Explorer")
        self.case_title.setObjectName("caseTitle")
        self.case_title.setWordWrap(True)
        self.meta = QLabel("")
        self.meta.setObjectName("muted")
        self.meta.setWordWrap(True)
        layout.addWidget(self.case_id)
        layout.addWidget(self.case_title)
        layout.addWidget(self.meta)

        # One row: progress, "go to step", "next unmarked" - the steps get the rest of the column.
        nav = QHBoxLayout()
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress_label = QLabel("")
        self.progress_label.setObjectName("muted")
        self.progress_label.setToolTip(
            "Keys: F5 pass · F6 fail · F8 blocked · F7 screenshot · F9 record · Ctrl+G go to step · Ctrl+Enter publish"
        )
        self.goto = QSpinBox()
        self.goto.setPrefix("Step ")
        self.goto.setMinimum(1)
        self.goto.setKeyboardTracking(False)  # jump on Enter / arrows, not on every digit typed
        self.goto.setToolTip("Go to step (Ctrl+G, type the number, Enter)")
        self.goto.valueChanged.connect(lambda number: self.go_to_number(number))
        self.next_btn = QToolButton()
        self.next_btn.setText("Next unmarked")
        self.next_btn.setToolTip("Go to the next step without a result")
        self.next_btn.clicked.connect(self.next_unmarked)
        nav.addWidget(self.progress, stretch=1)
        nav.addWidget(self.progress_label)
        nav.addWidget(self.goto)
        nav.addWidget(self.next_btn)
        layout.addLayout(nav)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.cards_host = QWidget()
        self.cards_layout = QVBoxLayout(self.cards_host)
        self.cards_layout.setContentsMargins(0, 2, 14, 2)
        self.cards_layout.setSpacing(4)
        self.cards_layout.addStretch()
        self.scroll.setWidget(self.cards_host)
        layout.addWidget(self.scroll, stretch=1)

        self.cards: list[StepCard] = []
        self.current = -1
        self.session: Optional[TestSession] = None

    def load(self, session: Optional[TestSession]) -> None:
        self.session = session
        for card in self.cards:
            card.deleteLater()
        self.cards = []
        self.current = -1
        self.new_run_btn.setEnabled(session is not None)
        if session is None:
            self.case_id.setText("")
            self.case_title.setText("Select a test point in the Test Explorer")
            self.meta.setText("")
            self.refresh()
            return

        point = session.point
        self.case_id.setText(f"TC {point.test_case_id}  ·  Point {point.id}")
        self.case_title.setText(point.title)
        self.meta.setText(" · ".join(x for x in (point.configuration, point.tester and f"Tester: {point.tester}") if x))
        for index, step in enumerate(session.steps):
            card = StepCard(index, step.number, step.action, step.expected, step.shared_title)
            card.outcome_clicked.connect(self.step_outcome)
            card.comment_edited.connect(self.step_comment)
            card.screenshot_clicked.connect(self.screenshot_requested)
            card.bug_clicked.connect(self.bug_requested)
            card.activated.connect(self.set_current)
            self.cards_layout.insertWidget(self.cards_layout.count() - 1, card)
            self.cards.append(card)
        if not session.steps:
            self.meta.setText(self.meta.text() + "  ·  (test case has no steps)")
        self.goto.blockSignals(True)
        self.goto.setMaximum(max(1, len(session.steps)))
        self.goto.setValue(1)
        self.goto.blockSignals(False)
        self.refresh()
        if self.cards:
            self.set_current(0)

    def refresh(self) -> None:
        session = self.session
        total = len(session.steps) if session else 0
        done = session.done_count if session else 0
        self.progress.setMaximum(max(1, total))
        self.progress.setValue(done)
        self.progress_label.setText(f"{done}/{total} steps" if session else "")
        if not session:
            return
        counts: dict[str, int] = {}
        for item in session.evidence:
            if item.step_action_path:
                counts[item.step_action_path] = counts.get(item.step_action_path, 0) + 1
        for card, step in zip(self.cards, session.steps):
            card.set_outcome(step.outcome, step.comment)
            card.set_evidence_count(counts.get(step.action_path, 0))

    def set_current(self, index: int) -> None:
        if not self.cards:
            return
        index = max(0, min(index, len(self.cards) - 1))
        if 0 <= self.current < len(self.cards):
            self.cards[self.current].set_current(False)
        self.current = index
        self.cards[index].set_current(True)
        self.scroll.ensureWidgetVisible(self.cards[index], 0, 40)
        if self.session and index < len(self.session.steps):
            self.goto.blockSignals(True)
            self.goto.setValue(self.session.steps[index].number)
            self.goto.blockSignals(False)

    def go_to_number(self, number: int) -> None:
        """Jump to the step shown as ``number`` (the number on its badge)."""
        if not self.session:
            return
        for index, step in enumerate(self.session.steps):
            if step.number == number:
                self.set_current(index)
                return

    def next_unmarked(self) -> None:
        if not self.session:
            return
        steps = self.session.steps
        order = list(range(self.current + 1, len(steps))) + list(range(0, self.current + 1))
        for index in order:
            if steps[index].outcome == UNSPECIFIED:
                self.set_current(index)
                return

    def focus_goto(self) -> None:
        self.goto.setFocus()
        self.goto.selectAll()

    def advance(self) -> None:
        if self.session and self.current < len(self.cards) - 1:
            self.set_current(self.current + 1)


# ----------------------------------------------------------------------------
class EvidencePanel(QFrame):
    record_toggled = pyqtSignal()
    screenshot_requested = pyqtSignal()
    open_requested = pyqtSignal(object)  # Path
    open_folder_requested = pyqtSignal()
    relink_requested = pyqtSignal(object, object)  # EvidenceItem, step index (or None = whole test)
    attach_existing_requested = pyqtSignal()
    add_files_requested = pyqtSignal()

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("panel")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 12)
        layout.setSpacing(8)
        head = QHBoxLayout()
        title = QLabel("EVIDENCE")
        title.setObjectName("panelTitle")
        self.folder_btn = QToolButton()
        self.folder_btn.setText("📁")
        self.folder_btn.setToolTip("Open the evidence folder")
        self.folder_btn.clicked.connect(self.open_folder_requested)
        self.attach_existing_btn = QToolButton()
        self.attach_existing_btn.setText("＋ Add to published run…")
        self.attach_existing_btn.setToolTip(
            "Add the checked evidence to a test run that is already published\n(paste the run's address from Azure DevOps)."
        )
        self.attach_existing_btn.clicked.connect(self.attach_existing_requested)
        head.addWidget(title)
        head.addStretch()
        head.addWidget(self.attach_existing_btn)
        head.addWidget(self.folder_btn)
        layout.addLayout(head)

        row = QHBoxLayout()
        self.record_btn = QPushButton("● Record")
        self.record_btn.setObjectName("record")
        self.record_btn.setToolTip("Start / stop recording the application area (F9)")
        self.record_btn.clicked.connect(self.record_toggled)
        self.shot_btn = QPushButton("📷 Screenshot")
        self.shot_btn.setToolTip("Screenshot, linked to the current step (F7)")
        self.shot_btn.clicked.connect(self.screenshot_requested)
        self.file_btn = QPushButton("📄 Add file…")
        self.file_btn.setToolTip(
            "Add existing files (a log such as GeneralException.log, an export, …) as evidence for the\n"
            "current step. They are uploaded with the result when you publish."
        )
        self.file_btn.clicked.connect(self.add_files_requested)
        self.format_combo = QComboBox()
        self.format_combo.addItems(["MP4", "GIF"])
        self.format_combo.setToolTip("Recording format: MP4 is small and quick to save; GIF plays anywhere but is large and slow to save")
        row.addWidget(self.record_btn, stretch=1)
        row.addWidget(self.shot_btn, stretch=1)
        row.addWidget(self.file_btn, stretch=1)
        row.addWidget(self.format_combo)
        layout.addLayout(row)

        self.list = QListWidget()
        self.list.setMinimumHeight(44)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.list.setToolTip(
            "Checked items are attached when you publish. Double-click to open.\n"
            "Right-click to link an item to a different step (or to the whole test)."
        )
        self.list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.list.customContextMenuRequested.connect(self._context_menu)
        self._steps: list[tuple[int, str]] = []
        self.list.itemDoubleClicked.connect(lambda item: self.open_requested.emit(item.data(Qt.ItemDataRole.UserRole).path))
        self.list.itemChanged.connect(self._on_item_changed)
        layout.addWidget(self.list, stretch=1)

    def set_steps(self, steps: list[tuple[int, str]]) -> None:
        """Steps of the loaded test case as (number, text), for the "Link to" menu."""
        self._steps = steps

    def _context_menu(self, pos: QPoint) -> None:
        entry = self.list.itemAt(pos)
        if entry is None:
            return
        item: EvidenceItem = entry.data(Qt.ItemDataRole.UserRole)
        menu = QMenu(self)
        menu.addAction("Open", lambda: self.open_requested.emit(item.path))
        link = menu.addMenu("Link to")
        link.setEnabled(bool(self._steps))
        whole = link.addAction("Whole test", lambda: self.relink_requested.emit(item, None))
        whole.setCheckable(True)
        whole.setChecked(item.step_number is None)
        link.addSeparator()
        for index, (number, text) in enumerate(self._steps):
            label = f"Step {number}  ·  {text.strip().splitlines()[0][:48] if text.strip() else ''}"
            action = link.addAction(label, lambda i=index: self.relink_requested.emit(item, i))
            action.setCheckable(True)
            action.setChecked(item.step_number == number)
        if item.uploaded_to:
            menu.addSeparator()
            note = menu.addAction("Already uploaded - a new link adds another copy")
            note.setEnabled(False)
        menu.exec(self.list.viewport().mapToGlobal(pos))

    def set_recording(self, recording: bool, text: str = "") -> None:
        self.record_btn.setText(f"■ Stop  {text}" if recording else "● Record")
        self.record_btn.setProperty("recording", recording)
        repolish(self.record_btn)
        self.format_combo.setEnabled(not recording)

    def set_items(self, items: list[EvidenceItem]) -> None:
        self.list.blockSignals(True)
        self.list.clear()
        for item in items:
            icon = {"screenshot": "📷", "file": "📄"}.get(item.kind, "🎞")
            entry = QListWidgetItem(f"{icon}  {item.label}")
            entry.setData(Qt.ItemDataRole.UserRole, item)
            entry.setFlags(entry.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            entry.setCheckState(Qt.CheckState.Checked if item.attach else Qt.CheckState.Unchecked)
            entry.setToolTip(str(item.path))
            self.list.addItem(entry)
        self.list.blockSignals(False)

    def _on_item_changed(self, entry: QListWidgetItem) -> None:
        entry.data(Qt.ItemDataRole.UserRole).attach = entry.checkState() == Qt.CheckState.Checked


# ----------------------------------------------------------------------------
class PublishPanel(QFrame):
    publish_requested = pyqtSignal()
    bug_requested = pyqtSignal()

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("panel")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 12)
        layout.setSpacing(8)
        title = QLabel("RESULT")
        title.setObjectName("panelTitle")
        layout.addWidget(title)

        row = QHBoxLayout()
        self.outcome_combo = QComboBox()
        self.outcome_combo.addItems(OUTCOME_CHOICES)
        self.suggestion = QLabel("")
        self.suggestion.setTextFormat(Qt.TextFormat.RichText)
        row.addWidget(self.outcome_combo, stretch=1)
        row.addWidget(self.suggestion)
        layout.addLayout(row)

        self.comment_edit = QPlainTextEdit()
        self.comment_edit.setPlaceholderText("Result comment (optional)…")
        self.comment_edit.setFixedHeight(54)
        layout.addWidget(self.comment_edit)

        bug_row = QHBoxLayout()
        self.bug_btn = QPushButton("🐞 Report bug…")
        self.bug_btn.setToolTip("Raise a bug for the development team (Ctrl+B)")
        self.bug_btn.clicked.connect(self.bug_requested)
        self.bugs_label = QLabel("")
        self.bugs_label.setOpenExternalLinks(True)
        self.bugs_label.setTextFormat(Qt.TextFormat.RichText)
        self.bugs_label.setWordWrap(True)
        bug_row.addWidget(self.bug_btn)
        bug_row.addWidget(self.bugs_label, stretch=1)
        layout.addLayout(bug_row)

        self.publish_btn = QPushButton("Publish to Azure DevOps   Ctrl+↵")
        self.publish_btn.setObjectName("publish")
        self.publish_btn.clicked.connect(self.publish_requested)
        layout.addWidget(self.publish_btn)

        self.status = QLabel("")
        self.status.setWordWrap(True)
        self.status.setOpenExternalLinks(True)
        self.status.setTextFormat(Qt.TextFormat.RichText)
        layout.addWidget(self.status)

    def chosen_outcome(self, suggested: Optional[str]) -> Optional[str]:
        text = self.outcome_combo.currentText()
        return suggested if text == OUTCOME_CHOICES[0] else text

    def show_suggestion(self, suggested: Optional[str]) -> None:
        if suggested:
            color = OUTCOME_COLORS.get(suggested, "#999")
            self.suggestion.setText(f"<span style='color:{color}'>● {suggested}</span>")
        else:
            self.suggestion.setText("<span style='color:#9199a5'>● in progress</span>")

    def show_bugs(self, bugs: list[dict]) -> None:
        self.bugs_label.setText(
            " ".join(f"<a style='color:#79b0ff' href='{b['url']}'>#{b['id']}</a>" for b in bugs)
            if bugs
            else "<span style='color:#9199a5'>no bugs raised</span>"
        )

    def reset(self) -> None:
        self.outcome_combo.setCurrentIndex(0)
        self.comment_edit.clear()
        self.status.clear()
        self.show_bugs([])


# ----------------------------------------------------------------------------
class RunAsDialog(QDialog):
    """Ask for the Windows account to run the application under test as."""

    def __init__(self, account: str = "", password: str = "", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Run as different user")
        self.setMinimumWidth(440)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 14)
        layout.setSpacing(10)
        intro = QLabel(
            "The application will run with this account's permissions and profile "
            "(same as Explorer's <i>Run as different user</i>)."
        )
        intro.setWordWrap(True)
        intro.setObjectName("muted")
        layout.addWidget(intro)

        form = QFormLayout()
        self.account_edit = QLineEdit(account)
        self.account_edit.setPlaceholderText(r"DOMAIN\user, .\localuser or user@company.com")
        self.password_edit = QLineEdit(password)
        self.password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        form.addRow("Account", self.account_edit)
        form.addRow("Password", self.password_edit)
        layout.addLayout(form)
        self.remember = QCheckBox("Remember password in Windows Credential Manager")
        self.remember.setChecked(bool(password))
        layout.addWidget(self.remember)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Launch")
        buttons.button(QDialogButtonBox.StandardButton.Ok).setObjectName("primary")
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        (self.password_edit if account else self.account_edit).setFocus()

    def _accept(self) -> None:
        if self.account_edit.text().strip() and self.password_edit.text():
            self.accept()

    @property
    def account(self) -> str:
        return self.account_edit.text().strip()

    @property
    def password(self) -> str:
        return self.password_edit.text()
