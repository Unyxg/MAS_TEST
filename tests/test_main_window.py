"""Dashboard behaviour that must not crash, double-publish or save a recording twice (runs offscreen)."""
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PyQt6.QtWidgets import QApplication, QMessageBox  # noqa: E402

import main_window  # noqa: E402
from demo_data import DemoAdoClient  # noqa: E402
from qa_session import PASSED  # noqa: E402

app = QApplication.instance() or QApplication([])
_closed_windows = []  # never garbage-collected mid-run: Qt may still hold queued signals for them


@pytest.fixture
def window(tmp_path, monkeypatch):
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: None)
    client = DemoAdoClient(latency=0)
    win = main_window.MainWindow({"evidence": {"output_dir": str(tmp_path)}}, ado_client=client, demo=True)
    _wait(win)  # the plan list / bug metadata loads started by the constructor
    yield win
    _wait(win)
    win._force_close = True
    win.close()
    _closed_windows.append(win)


def _wait(window):
    window.pool.waitForDone(5000)
    for _ in range(5):
        app.processEvents()


def _session(window, test_index=0):
    point = window.ado_client.list_points(101, 203)[test_index]
    session = window.ado_client.load_session(point)
    for i in range(len(session.steps)):
        session.set_step_outcome(i, PASSED)
    return session


def _blocking_record_execution(window):
    """Replace record_execution with one that waits for ``release`` and counts its calls."""
    release, calls = threading.Event(), []
    real = window.ado_client.record_execution

    def record_execution(session, outcome, comment):
        calls.append(session)
        release.wait(5)
        return real(session, outcome, comment)

    window.ado_client.record_execution = record_execution
    return release, calls


def test_publish_shortcut_twice_creates_one_run(window):
    window._on_session_loaded(_session(window))
    release, calls = _blocking_record_execution(window)
    window.publish()
    window.publish()  # Ctrl+Enter pressed again while the first publish is still running
    release.set()
    _wait(window)
    assert len(calls) == 1
    assert window.session_published and not window._publishing


def test_publish_result_goes_to_the_published_session(window):
    first, second = _session(window, 0), _session(window, 1)
    window._on_session_loaded(first)
    release, _ = _blocking_record_execution(window)
    window.publish()
    window._on_session_loaded(second)  # the tester opened another test while publishing
    release.set()
    _wait(window)
    assert window.session is second
    assert not window.session_published  # the new test's results are still unpublished


def test_republish_asks_first(window, monkeypatch):
    window._on_session_loaded(_session(window))
    window.session_published = True
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.No)
    _, calls = _blocking_record_execution(window)
    window.publish()
    _wait(window)
    assert calls == []


def _fake_recorder(window, tmp_path, monkeypatch, recording=True):
    """Recorder whose state the test controls; returns (state, saved names)."""
    saved, state = [], {"recording": recording}
    recorder = window.recorder
    monkeypatch.setattr(type(recorder), "is_recording", property(lambda self: state["recording"]))
    monkeypatch.setattr(type(recorder), "elapsed", property(lambda self: 1.0))

    def save(name=None, progress=None):
        state["recording"] = False
        saved.append(name)
        path = tmp_path / f"rec{len(saved)}.gif"
        path.write_bytes(b"GIF89a")
        return path

    monkeypatch.setattr(recorder, "stop_and_save_gif", save)
    monkeypatch.setattr(recorder, "stop_and_save_mp4", save)
    window.rec_pill.set_state("● REC 00:01", "rec")
    window.rec_pill.show()
    return state, saved


def test_watchdog_does_not_save_a_recording_publish_is_saving(window, tmp_path, monkeypatch):
    state, saved = _fake_recorder(window, tmp_path, monkeypatch)
    window._on_session_loaded(_session(window))
    release, _ = _blocking_record_execution(window)
    gate = threading.Event()
    real_save = window.recorder.stop_and_save_gif

    def slow_save(name=None, progress=None):
        gate.wait(5)  # the worker is still writing the file...
        return real_save(name, progress)

    monkeypatch.setattr(window.recorder, "stop_and_save_gif", slow_save)
    monkeypatch.setattr(window.recorder, "stop_and_save_mp4", slow_save)
    window.publish()  # auto_stop_on_publish defaults to true
    window._on_watchdog()  # ...while the 500 ms watchdog runs: capture still "recording"
    assert window.rec_pill.property("kind") != "rec"  # still shows "Saving…"
    state["recording"] = False
    window._on_watchdog()  # and again once the capture has stopped
    gate.set()
    release.set()
    _wait(window)
    assert len(saved) == 1
    assert sum(1 for e in window.session.evidence if e.kind == "recording") == 1


def test_publish_saves_a_recording_that_stopped_at_its_maximum_length(window, tmp_path, monkeypatch):
    _, saved = _fake_recorder(window, tmp_path, monkeypatch, recording=False)  # stopped by itself
    window._on_session_loaded(_session(window))
    window.publish()
    _wait(window)
    assert len(saved) == 1
    assert any(e.kind == "recording" for e in window.session.evidence)


def test_f9_after_maximum_length_saves_instead_of_discarding(window, tmp_path, monkeypatch):
    _, saved = _fake_recorder(window, tmp_path, monkeypatch, recording=False)
    started = []
    monkeypatch.setattr(window.recorder, "start", lambda: started.append(True))
    window.toggle_recording()
    _wait(window)
    assert len(saved) == 1 and started == []


def test_publish_goes_ahead_when_the_recording_cannot_be_saved(window, tmp_path, monkeypatch):
    _fake_recorder(window, tmp_path, monkeypatch)

    def no_frames(name=None, progress=None):
        raise RuntimeError("no frames captured")

    monkeypatch.setattr(window.recorder, "stop_and_save_gif", no_frames)
    monkeypatch.setattr(window.recorder, "stop_and_save_mp4", no_frames)
    window._on_session_loaded(_session(window))
    window.publish()
    _wait(window)
    assert window.session_published
    assert "no frames captured" in window.publish_panel.status.text()


def test_switching_to_a_troubleshooting_mode_while_embedded_releases(window, monkeypatch):
    wm = window.window_manager
    released = []
    monkeypatch.setattr(type(wm), "is_embedded", property(lambda self: True))
    monkeypatch.setattr(wm, "release", lambda: released.append(True))
    for mode in ("none", "find", "exp_frame"):
        window.mode_combo.setCurrentIndex(window.mode_combo.findData(mode))
    assert len(released) == 3


def test_embed_window_reports_unexpected_errors(window, monkeypatch):
    errors = []
    monkeypatch.setattr(window, "_show_error", errors.append)
    monkeypatch.setattr(window.window_manager, "can_embed", lambda: (True, ""))

    def broken(*a, **k):
        raise OSError("window vanished")

    monkeypatch.setattr(window.window_manager, "embed", broken)
    monkeypatch.setattr(window.host_frame, "native_handle", lambda: 1)
    window.mode_combo.setCurrentIndex(window.mode_combo.findData("align"))
    window._embed_window(123)
    assert errors and "window vanished" in errors[0]


def test_excepthook_logs_instead_of_aborting(monkeypatch):
    shown = []
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: shown.append(a))
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    main_window.install_excepthook()
    try:
        raise ValueError("boom")
    except ValueError:
        sys.excepthook(*sys.exc_info())
    assert shown and "boom" in shown[0][2]


def test_bug_title_is_escaped(window, monkeypatch):
    texts = []
    monkeypatch.setattr(QMessageBox, "exec", lambda self: texts.append(self.text()))
    window._on_bug_created({"id": 1, "url": "https://x/1", "title": "qty < 0 & total"})
    assert "qty &lt; 0 &amp; total" in texts[0]


def test_publish_waits_for_a_recording_being_saved(window, monkeypatch):
    window._on_session_loaded(_session(window))
    window._saving_recording = True  # F9 pressed, the GIF is still being written
    infos = []
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: infos.append(a))
    _, calls = _blocking_record_execution(window)
    window.publish()
    _wait(window)
    assert calls == [] and infos


def test_errors_on_worker_threads_are_only_logged(monkeypatch):
    shown = []
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: shown.append(a))
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    main_window.install_excepthook()

    def fail():
        try:
            raise ValueError("worker")
        except ValueError:
            sys.excepthook(*sys.exc_info())

    thread = threading.Thread(target=fail)
    thread.start()
    thread.join()
    assert shown == []


def test_the_same_error_is_shown_once(monkeypatch):
    shown = []
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: shown.append(a))
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    main_window.install_excepthook()
    for _ in range(3):  # e.g. a timer slot failing every 500 ms
        try:
            raise ValueError("again")
        except ValueError:
            sys.excepthook(*sys.exc_info())
    assert len(shown) == 1


def test_a_popped_out_window_is_not_followed(window, monkeypatch):
    wm = window.window_manager
    searches = []
    monkeypatch.setattr(window, "_start_window_search", lambda *a, **k: searches.append(k))
    monkeypatch.setattr(type(wm), "is_running", property(lambda self: True))
    monkeypatch.setattr(type(wm), "launched_process_alive", property(lambda self: True))
    wm.hwnd, wm.pid = 0x1234, 42  # window_exists() is False off Windows: "the window closed"
    window._on_watchdog()
    assert searches == [] and wm.pid == 42  # not followed, but still known to be running (Stop works)
    wm.hwnd, wm._saved = 0x1234, object()  # placed in the dashboard when it closed
    window._on_watchdog()
    assert len(searches) == 1 and wm.pid == 42


def test_a_copy_the_tester_started_is_not_taken_over(window, monkeypatch):
    wm = window.window_manager
    searches = []
    monkeypatch.setattr(window, "_start_window_search", lambda *a, **k: searches.append(k))
    monkeypatch.setattr(type(wm), "is_running", property(lambda self: True))  # the tester's own copy
    monkeypatch.setattr(type(wm), "launched_process_alive", property(lambda self: False))
    wm.hwnd, wm.pid, wm._saved = 0x1234, 42, object()
    window._on_watchdog()
    assert searches == []
    assert wm.pid is None  # Stop / "launch again" must not kill the tester's own copy


def test_align_follows_dashboard_minimise_and_restore(window, monkeypatch):
    from PyQt6.QtCore import QEvent

    wm = window.window_manager
    calls = []
    wm.mode = "align"
    monkeypatch.setattr(type(wm), "is_embedded", property(lambda self: True))
    monkeypatch.setattr(wm, "set_minimised", lambda minimised: calls.append(("minimised", minimised)))
    monkeypatch.setattr(wm, "fit_to_host", lambda: calls.append("fit"))
    monkeypatch.setattr(wm, "raise_over_dashboard", lambda: calls.append("raise"))
    monkeypatch.setattr(window, "isMinimized", lambda: True)
    window.changeEvent(QEvent(QEvent.Type.WindowStateChange))
    window._on_host_resized()  # a resize while minimised must not show the application again
    assert calls == [("minimised", True)]
    monkeypatch.setattr(window, "isMinimized", lambda: False)
    window.changeEvent(QEvent(QEvent.Type.WindowStateChange))
    assert calls[1:] == [("minimised", False), "fit", "raise"]


def test_badge_says_launch_failed_instead_of_starting(window, monkeypatch):
    wm = window.window_manager
    monkeypatch.setattr(type(wm), "is_running", property(lambda self: False))
    wm.pid = 42
    window._on_find_error("Target process exited before showing a window (exit code 1).")
    assert wm.pid is None
    assert window.app_state.text() == "Launch failed"


def test_badge_notices_an_application_that_exited(window, monkeypatch):
    wm = window.window_manager
    alive = {"running": True}
    monkeypatch.setattr(type(wm), "is_running", property(lambda self: alive["running"]))
    wm.pid = 42  # e.g. "Launch only": started, no window placed
    window._update_controls()
    assert window.app_state.text().startswith("Running · window not placed")
    alive["running"] = False
    window._alive_checked_at = 0
    window._on_watchdog()
    assert wm.pid is None and window.app_state.text() == "Application closed"


# ---------------------------------------------------------------- steps: Blocked / Not run, publishing
from qa_session import BLOCKED, NOT_RUN, UNSPECIFIED  # noqa: E402


def test_blocked_and_not_run_need_a_reason_before_publishing(window, monkeypatch):
    session = _session(window)
    session.set_step_outcome(1, BLOCKED)
    window._on_session_loaded(session)
    infos = []
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: infos.append(a))
    _, calls = _blocking_record_execution(window)
    window.publish()
    _wait(window)
    assert calls == [] and "reason" in infos[0][2]
    assert window.runner.current == 1  # taken to the step that needs it
    window.runner.cards[1].comment_edit.setPlainText("Licence server down")
    assert session.steps[1].comment == "Licence server down"
    assert session.suggested_outcome() == BLOCKED


def test_partial_run_warns_with_the_count(window, monkeypatch):
    session = _session(window)
    session.set_step_outcome(len(session.steps) - 1, UNSPECIFIED)
    window._on_session_loaded(session)
    texts, choice = [], {"publish": False}

    def fake_exec(box):
        texts.append(box.text())
        wanted = next(b for b in box.buttons() if b.text().startswith("Publish as")) if choice["publish"] else None
        monkeypatch.setattr(QMessageBox, "clickedButton", lambda self: wanted)

    monkeypatch.setattr(QMessageBox, "exec", fake_exec)
    window.publish_panel.outcome_combo.setCurrentText("Blocked")
    release, calls = _blocking_record_execution(window)
    release.set()
    window.publish()
    _wait(window)
    total = len(session.steps)
    assert texts == [f"Only {total - 1} of {total} steps are marked."] and calls == []
    choice["publish"] = True
    window.publish()
    _wait(window)
    assert len(calls) == 1


def test_actual_result_keeps_several_lines(window):
    session = _session(window)
    session.set_step_outcome(0, "Failed")
    window._on_session_loaded(session)
    card = window.runner.cards[0]
    card.comment_edit.setPlainText("Clicked Save.\nError: GeneralException\nThe file was not written.")
    assert session.steps[0].comment.count("\n") == 2
    assert card.comment_text() == session.steps[0].comment


def test_go_to_step_and_next_unmarked(window):
    session = _session(window)
    for i in (3, 5):
        session.set_step_outcome(i, UNSPECIFIED)
    window._on_session_loaded(session)
    runner = window.runner
    runner.go_to_number(session.steps[2].number)
    assert runner.current == 2
    runner.next_unmarked()
    assert runner.current == 3
    runner.next_unmarked()
    assert runner.current == 5
    runner.next_unmarked()  # wraps around
    assert runner.current == 3


def test_existing_file_is_added_to_the_current_step(window, tmp_path, monkeypatch):
    from PyQt6.QtWidgets import QFileDialog

    log_file = tmp_path / "GeneralException.log"
    log_file.write_text("System.NullReferenceException", encoding="utf-8")
    window._on_session_loaded(_session(window))
    window.runner.set_current(2)
    monkeypatch.setattr(QFileDialog, "getOpenFileNames", lambda *a, **k: ([str(log_file)], ""))
    window.add_evidence_files()
    item = window.session.evidence[-1]
    assert item.kind == "file" and item.step_number == window.session.steps[2].number
    assert item.path != log_file and item.path.read_text(encoding="utf-8") == "System.NullReferenceException"
    assert item in window.session.attachments()  # uploaded when the result is published


# ---------------------------------------------------------------- autosave, new run
import autosave  # noqa: E402


def test_results_are_saved_and_offered_when_the_test_is_opened_again(window, monkeypatch):
    session = _session(window)
    window._on_session_loaded(session)
    session.set_step_outcome(0, "Failed", "boom")
    window._refresh_session_views()
    window._autosave_now()
    assert autosave.find(window.autosave_dir, session.point.id)

    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    fresh = window.ado_client.load_session(session.point)
    window.session = None
    window._on_session_loaded(fresh)
    assert fresh.steps[0].outcome == "Failed" and fresh.steps[0].comment == "boom"


def test_publishing_deletes_the_saved_results(window):
    session = _session(window)
    window._on_session_loaded(session)
    window._autosave_now()
    assert autosave.find(window.autosave_dir, session.point.id)
    window.publish()
    _wait(window)
    assert window.session_published
    assert autosave.find(window.autosave_dir, session.point.id) is None


def test_clicking_the_open_test_again_starts_a_new_run(window, monkeypatch):
    session = _session(window)
    window._on_session_loaded(session)
    window.publish()
    _wait(window)
    asked = []
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: asked.append(a[2]) or QMessageBox.StandardButton.Yes)
    window.open_point(session.point)  # same test point again
    _wait(window)
    assert asked and "new run" in asked[0]
    assert window.session is not session and window.session.done_count == 0 and not window.session_published


def test_crash_is_named_on_the_badge(window, monkeypatch):
    wm = window.window_manager
    monkeypatch.setattr(type(wm), "is_running", property(lambda self: True))  # kept alive by Windows' crash message
    wm.pid = 42
    window._on_find_error("The application crashed: Windows is showing its \"... has stopped working\" message.")
    assert window.app_state.text() == "Application crashed" and wm.pid == 42  # Stop app still works


def test_waiting_for_the_next_window_is_not_starting(window, monkeypatch):
    wm = window.window_manager
    monkeypatch.setattr(window, "_run_task", lambda *a, **k: None)
    wm.pid = 42
    window._start_window_search(on_error=lambda m: None, tree_only=True)
    window._update_controls()
    assert window.app_state.text() == "Waiting for its next window…"
