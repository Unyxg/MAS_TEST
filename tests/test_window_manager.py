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
