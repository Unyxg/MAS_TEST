"""Window-manager logic that can be checked without Windows (the Win32 calls are faked)."""
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import window_manager  # noqa: E402
from window_manager import EmbedError, WindowManager  # noqa: E402


class FakeWin32:
    """Just enough of win32gui / win32con for WindowManager.experiment."""

    GWL_STYLE, SWP_NOZORDER, SWP_NOACTIVATE, SWP_NOMOVE, SWP_NOSIZE, SWP_FRAMECHANGED = -16, 4, 16, 2, 1, 32
    WS_POPUP, WS_CHILD, WS_VISIBLE = 0x80000000, 0x40000000, 0x10000000

    def __init__(self):
        self.styles = []

    def IsWindow(self, hwnd):
        return True

    def GetWindowLong(self, hwnd, index):
        return 0x10CF0000  # visible overlapped window with a caption and borders

    def SetWindowLong(self, hwnd, index, value):
        self.styles.append(value)

    def GetWindowRect(self, hwnd):
        return (0, 0, 800, 600)

    def SetWindowPos(self, *args):
        pass


def test_test_b_strips_the_frame(monkeypatch):
    fake = FakeWin32()
    monkeypatch.setattr(window_manager, "IS_WINDOWS", True)
    monkeypatch.setattr(window_manager, "win32gui", fake, raising=False)
    monkeypatch.setattr(window_manager, "win32con", fake, raising=False)
    monkeypatch.setattr(window_manager, "_STRIP_STYLE", 0x00CF0000, raising=False)  # caption + frame + boxes
    note = WindowManager().experiment("frame", host_hwnd=1, hwnd=2)
    assert note.startswith("frame:")
    assert fake.styles == [0x10000000]  # only WS_VISIBLE left


def test_settle_stops_when_cancelled(monkeypatch):
    calls = []

    def wait_for_input_idle(handle, ms):
        calls.append(ms)
        return 258  # WAIT_TIMEOUT: still busy

    monkeypatch.setattr(window_manager.ctypes, "windll",
                        SimpleNamespace(user32=SimpleNamespace(WaitForInputIdle=wait_for_input_idle)), raising=False)
    wm = WindowManager(settle_seconds=30)
    wm.process = SimpleNamespace(handle=1)
    cancel = threading.Event()
    cancel.set()
    started = time.monotonic()
    with pytest.raises(EmbedError, match="cancelled"):
        wm._let_application_settle(cancel)
    assert time.monotonic() - started < 5
    assert len(calls) == 1  # the idle wait stops at the first 1 s slice, not after 60


def _sleeper():
    import subprocess
    return subprocess.Popen(["sleep", "30"])


def test_tree_only_ignores_another_copy_with_the_same_name():
    ours, theirs = _sleeper(), None
    try:
        wm = WindowManager()
        wm._launch_time = time.time() - 1
        # The image name as the OS reports it ("sleep", or "sleep.exe" on Windows).
        wm.pid, wm.exe_path = ours.pid, psutil.Process(ours.pid).name()
        theirs = _sleeper()  # "a copy the tester started" after the launch
        time.sleep(0.2)
        assert {ours.pid, theirs.pid} <= wm.candidate_pids()
        assert theirs.pid not in wm.candidate_pids(tree_only=True)
        assert wm.launched_process_alive
        ours.kill()
        ours.wait()
        assert wm.is_running and not wm.launched_process_alive
    finally:
        for proc in (ours, theirs):
            if proc and proc.poll() is None:
                proc.kill()
                proc.wait()


def test_the_window_owner_counts_for_a_launcher_stub():
    stub, real = _sleeper(), _sleeper()
    try:
        wm = WindowManager()
        wm._launch_time = time.time() - 1
        wm.pid, wm.exe_path, wm.window_pid = stub.pid, "/bin/sleep", real.pid
        stub.kill()
        stub.wait()  # the stub started the real application and exited
        assert real.pid in wm.candidate_pids(tree_only=True)
        assert wm.launched_process_alive
    finally:
        for proc in (stub, real):
            if proc.poll() is None:
                proc.kill()
                proc.wait()


def test_a_reused_pid_is_not_ours():
    older = _sleeper()
    try:
        time.sleep(0.1)
        wm = WindowManager()
        wm._launch_time = time.time() + 5  # launched "after" this process was created
        wm.pid, wm.exe_path = older.pid, "/bin/sleep"
        assert wm.candidate_pids(tree_only=True) == set()
    finally:
        older.kill()
        older.wait()


class FakeDesktop:
    """A z-ordered list of top-level windows (top-most first) with the Win32 calls keep_stacking uses."""

    GW_HWNDPREV, GW_HWNDNEXT, GWL_EXSTYLE, WS_EX_TOPMOST, HWND_TOP = 3, 2, -20, 0x8, 0

    def __init__(self, order, pids, foreground, rects=None):
        self.order, self.pids, self.foreground = list(order), dict(pids), foreground
        self.rects = rects or {}
        self.moves = []

    def GetForegroundWindow(self):
        return self.foreground

    def GetWindowThreadProcessId(self, hwnd):
        return (1, self.pids[hwnd])

    def GetWindow(self, hwnd, cmd):
        i = self.order.index(hwnd)
        j = i - 1 if cmd == self.GW_HWNDPREV else i + 1
        return self.order[j] if 0 <= j < len(self.order) else 0

    def GetTopWindow(self, _):
        return self.order[0]

    def IsWindow(self, hwnd):
        return hwnd in self.order

    def IsWindowVisible(self, hwnd):
        return True

    def IsIconic(self, hwnd):
        return False

    def GetWindowLong(self, hwnd, index):
        return 0

    def GetWindowRect(self, hwnd):
        return self.rects.get(hwnd, (0, 0, 0, 0))

    def GetWindowText(self, hwnd):
        return f"window {hwnd}"

    def SetWindowPos(self, hwnd, after, *rest):
        self.moves.append((hwnd, after))
        self.order.remove(hwnd)
        self.order.insert(0 if after == self.HWND_TOP else self.order.index(after) + 1, hwnd)


DASH, MAS, PROMPT, OTHER = 10, 20, 30, 40


def _placed(monkeypatch, desktop, mode="align"):
    monkeypatch.setattr(window_manager, "IS_WINDOWS", True)
    for module in ("win32gui", "win32con", "win32process"):
        monkeypatch.setattr(window_manager, module, desktop, raising=False)
    monkeypatch.setattr(window_manager.os, "getpid", lambda: 1000)
    wm = WindowManager()
    wm.hwnd, wm.pid, wm.mode, wm._saved = MAS, 2000, mode, object()
    return wm


def test_clicking_the_dashboard_keeps_the_application_on_top(monkeypatch):
    # The tester clicked the dashboard: it came forward and now covers the application.
    desktop = FakeDesktop([DASH, OTHER, MAS], {DASH: 1000, MAS: 2000, OTHER: 3000}, foreground=DASH)
    wm = _placed(monkeypatch, desktop)
    assert wm.keep_stacking(DASH)
    assert desktop.order[:2] == [MAS, DASH]  # directly above the dashboard
    assert not wm.keep_stacking(DASH)  # already fine: nothing moves


def test_the_application_goes_below_the_dashboards_own_popup(monkeypatch):
    desktop = FakeDesktop([PROMPT, DASH, MAS], {PROMPT: 1000, DASH: 1000, MAS: 2000}, foreground=DASH)
    wm = _placed(monkeypatch, desktop)
    wm.keep_stacking(DASH, prompts=[PROMPT])
    assert desktop.order == [PROMPT, MAS, DASH]


def test_prompts_stay_above_the_application_after_it_is_clicked(monkeypatch):
    # Dock mode: "Discard the unpublished results?" is open, the tester clicks the application.
    desktop = FakeDesktop([MAS, PROMPT, DASH], {PROMPT: 1000, DASH: 1000, MAS: 2000}, foreground=MAS)
    wm = _placed(monkeypatch, desktop, mode="dock")
    assert wm.keep_stacking(DASH, prompts=[PROMPT])
    assert desktop.order[0] == PROMPT


def test_nothing_moves_while_another_program_is_in_use(monkeypatch):
    desktop = FakeDesktop([OTHER, DASH, MAS], {DASH: 1000, MAS: 2000, OTHER: 3000}, foreground=OTHER)
    wm = _placed(monkeypatch, desktop)
    assert not wm.keep_stacking(DASH)
    assert desktop.moves == []


REGION = {"left": 100, "top": 100, "width": 400, "height": 300}


def test_capture_allowed_when_the_application_fills_the_area(monkeypatch):
    desktop = FakeDesktop([MAS, DASH], {DASH: 1000, MAS: 2000}, foreground=DASH,
                          rects={MAS: (90, 90, 510, 410), DASH: (0, 0, 800, 600)})
    wm = _placed(monkeypatch, desktop)
    assert wm.capture_blocker(REGION) is None


def test_capture_refused_when_another_window_covers_the_application(monkeypatch):
    desktop = FakeDesktop([OTHER, MAS, DASH], {DASH: 1000, MAS: 2000, OTHER: 3000}, foreground=OTHER,
                          rects={OTHER: (300, 300, 700, 700), MAS: (90, 90, 510, 410), DASH: (0, 0, 800, 600)})
    wm = _placed(monkeypatch, desktop)
    assert "covers the application" in wm.capture_blocker(REGION)


def test_capture_refused_when_the_dashboard_is_in_front(monkeypatch):
    desktop = FakeDesktop([DASH, MAS], {DASH: 1000, MAS: 2000}, foreground=DASH,
                          rects={MAS: (90, 90, 510, 410), DASH: (0, 0, 800, 600)})
    wm = _placed(monkeypatch, desktop)
    assert "dashboard" in wm.capture_blocker(REGION)


def test_capture_allows_the_applications_own_dialog(monkeypatch):
    dialog = 21
    desktop = FakeDesktop([dialog, MAS, DASH], {DASH: 1000, MAS: 2000, dialog: 2000}, foreground=dialog,
                          rects={dialog: (200, 200, 400, 300), MAS: (90, 90, 510, 410), DASH: (0, 0, 800, 600)})
    wm = _placed(monkeypatch, desktop)
    assert wm.capture_blocker(REGION) is None


def test_capture_refused_without_an_application_window(monkeypatch):
    desktop = FakeDesktop([DASH], {DASH: 1000}, foreground=DASH)
    wm = _placed(monkeypatch, desktop)
    wm.hwnd = None
    assert "not open" in wm.capture_blocker(REGION)


def test_exit_codes_are_explained():
    from window_manager import describe_exit

    assert "unhandled .NET exception" in describe_exit(0xE0434352 - (1 << 32))  # as a signed int
    assert "crashed" in describe_exit(0xC0000005)
    assert "exit code 0" in describe_exit(0)
    assert "while it was in use" in describe_exit(3, "while it was in use")


def test_windows_error_reporting_dialog_is_recognised(monkeypatch):
    procs = [SimpleNamespace(info={"name": "WerFault.exe", "cmdline": ["C:\\\\Windows\\\\WerFault.exe", "-u", "-p", "4242", "-s", "1"]})]
    monkeypatch.setattr(window_manager.psutil, "process_iter", lambda attrs=None: procs)
    assert "crashed" in WindowManager._crash_dialog_for({4242})
    assert WindowManager._crash_dialog_for({7}) is None


def test_capture_allowed_in_embed_mode_where_the_application_is_a_child(monkeypatch):
    desktop = FakeDesktop([DASH], {DASH: 1000, MAS: 2000}, foreground=DASH, rects={DASH: (0, 0, 800, 600)})
    desktop.GA_ROOT = 2
    desktop.GetAncestor = lambda hwnd, flag: DASH  # MAS's top-level ancestor is the dashboard
    desktop.IsWindow = lambda hwnd: hwnd in (DASH, MAS)
    wm = _placed(monkeypatch, desktop, mode="reparent")
    assert wm.capture_blocker(REGION) is None
