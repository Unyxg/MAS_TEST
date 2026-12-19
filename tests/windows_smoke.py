"""
windows_smoke.py - End-to-end smoke test on a real Windows desktop (run in CI).

    python tests/windows_smoke.py

Launches a classic Win32 app, embeds it in both modes, captures evidence, and
exercises "run as administrator" and "run as different user" (the account comes
from SMOKE_USER / SMOKE_PASS). Prints PASS/FAIL per check, writes screenshots
to SMOKE_OUT and exits non-zero if anything failed.
"""
from __future__ import annotations

import json
import os
import sys
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import mss  # noqa: E402
import psutil  # noqa: E402
import win32con  # noqa: E402
import win32gui  # noqa: E402
import win32process  # noqa: E402
from mss import tools as mss_tools  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402

import main_window as mw  # noqa: E402
import run_as  # noqa: E402
from demo_data import DemoAdoClient  # noqa: E402
from system_info import get_version_info  # noqa: E402

OUT = Path(os.environ.get("SMOKE_OUT", "smoke_out")).resolve()
OUT.mkdir(parents=True, exist_ok=True)
TARGET = r"C:\Windows\System32\notepad.exe"
results: list[dict] = []


def check(name: str, ok: object, detail: str = "", required: bool = True) -> bool:
    """Record a check. ``required=False`` is an experiment: printed as OBSERVED, never fails the run."""
    if not required:
        print(f"OBSERVED  {name}: {'yes' if ok else 'no'}  {detail}", flush=True)
        results.append({"check": name, "ok": True, "observed": bool(ok), "detail": detail})
        return bool(ok)
    results.append({"check": name, "ok": bool(ok), "detail": detail})
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {detail}", flush=True)
    return bool(ok)


def pump(app: QApplication, seconds: float) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.02)


def desktop_png(name: str) -> None:
    with (getattr(mss, "MSS", None) or mss.mss)() as sct:
        shot = sct.grab(sct.monitors[1])
        mss_tools.to_png(shot.rgb, shot.size, output=str(OUT / f"{name}.png"))


def section(title: str):
    def wrap(fn):
        def run(*args):
            print(f"\n=== {title} ===", flush=True)
            try:
                fn(*args)
            except Exception as exc:
                check(f"{title}: no exception", False, f"{exc}\n{traceback.format_exc()}")
        return run
    return wrap


def main() -> int:
    app = QApplication(sys.argv)
    cfg = mw.load_config()
    cfg.setdefault("evidence", {})["output_dir"] = str(OUT / "evidence")
    window = mw.MainWindow(cfg, ado_client=DemoAdoClient(latency=0), demo=False)
    window._show_error = lambda message: print("UI ERROR:", message, flush=True)  # never block on a dialog
    window.resize(1500, 900)
    window.move(20, 20)
    window.show()
    pump(app, 1.5)
    wm = window.window_manager
    host = window.host_frame.native_handle()

    product, numeric = get_version_info(TARGET)
    check("read .exe version", numeric, f"product={product} file={numeric}")
    check("dashboard account", True, f"{run_as.current_account()} elevated={run_as.is_admin()}")

    def select_mode(name: str) -> None:
        window.mode_combo.setCurrentIndex(window.mode_combo.findData(name))

    @section("current user: reparent + capture + dock + align")
    def current_user() -> None:
        select_mode("reparent")
        pid = wm.launch(TARGET)
        hwnd = wm.find_window(timeout=30)
        check("find window", hwnd, f"'{win32gui.GetWindowText(hwnd)}' pid={pid}")
        window._embed_window(hwnd)
        pump(app, 1.0)
        check("reparent: parent is host frame", win32gui.GetParent(hwnd) == host)
        hl, ht, hr, hb = win32gui.GetClientRect(host)
        wl, wt, wr, wb = win32gui.GetWindowRect(hwnd)
        check("reparent: fills host", (wr - wl, wb - wt) == (hr - hl, hb - ht), f"{wr - wl}x{wb - wt} vs {hr - hl}x{hb - ht}")
        style = win32gui.GetWindowLong(hwnd, win32con.GWL_STYLE)
        check("reparent: caption removed", not style & win32con.WS_CAPTION)
        desktop_png("1_reparent")

        report = wm.diagnostics_report(int(window.winId()))
        (OUT / "embed_diagnostics.txt").write_text(report, encoding="utf-8")
        check("diagnostics report lists the window tree", "== Child windows" in report and " dpi (" in report,
              f"{len(report.splitlines())} lines")
        facts = wm.process_facts_report("notepad.exe")
        (OUT / "process_facts.txt").write_text(facts, encoding="utf-8")
        check("process facts: account, token and environment names", "integrity level:" in facts and "other variable names:" in facts
              and os.environ.get("SMOKE_PASS", "\0") not in facts, f"{len(facts.splitlines())} lines")
        check("diagnostics include the page-stack section", "== Stacked pages" in report)
        window._refresh_capture_region()
        shot = window.recorder.screenshot("embedded_screenshot")
        check("screenshot of host area", shot.stat().st_size > 1000, f"{shot.name} {shot.stat().st_size} B")
        window.recorder.start()
        pump(app, 2.0)
        gif = window.recorder.stop_and_save_gif("embedded_recording")
        check("GIF recording of host area", gif.stat().st_size > 1000, f"{window.recorder.frame_count} frames")

        select_mode("dock")  # re-embeds
        pump(app, 1.0)
        owner = win32gui.GetWindow(hwnd, win32con.GW_OWNER)
        check("dock: owned by dashboard", owner == int(window.winId()), f"owner=0x{owner:X}")
        check("dock: top-level (not a child)", win32gui.GetParent(hwnd) in (0, owner))
        x, y = win32gui.ClientToScreen(host, (0, 0))
        wl, wt, _, _ = win32gui.GetWindowRect(hwnd)
        check("dock: positioned over host", (wl, wt) == (x, y), f"{(wl, wt)} vs {(x, y)}")
        window.move(window.x() + 60, window.y() + 40)
        pump(app, 0.8)
        x, y = win32gui.ClientToScreen(host, (0, 0))
        wl, wt, _, _ = win32gui.GetWindowRect(hwnd)
        check("dock: follows dashboard move", (wl, wt) == (x, y), f"{(wl, wt)} vs {(x, y)}")
        desktop_png("2_dock")

        select_mode("align")  # re-embeds: must leave the window's styles, owner and parent alone
        pump(app, 1.0)
        check("align: frame and parent untouched, owned by the dashboard",
              bool(win32gui.GetWindowLong(hwnd, win32con.GWL_STYLE) & win32con.WS_CAPTION)
              and not win32gui.GetWindowLong(hwnd, win32con.GWL_STYLE) & win32con.WS_CHILD
              and win32gui.GetWindow(hwnd, win32con.GW_OWNER) == int(window.winId()))
        x, y = win32gui.ClientToScreen(host, (0, 0))
        wl, wt, wr, wb = win32gui.GetWindowRect(hwnd)
        hl, ht, hr, hb = win32gui.GetClientRect(host)
        check("align: positioned and sized over host", (wl, wt, wr - wl, wb - wt) == (x, y, hr - hl, hb - ht),
              f"{(wl, wt, wr - wl, wb - wt)} vs {(x, y, hr - hl, hb - ht)}")
        window.move(window.x() - 60, window.y() - 40)
        pump(app, 0.8)
        x, y = win32gui.ClientToScreen(host, (0, 0))
        wl, wt, _, _ = win32gui.GetWindowRect(hwnd)
        check("align: follows dashboard move", (wl, wt) == (x, y), f"{(wl, wt)} vs {(x, y)}")
        desktop_png("3_align")
        dash = int(window.winId())
        window._refresh_capture_region()
        check("align: capture allowed while the application is on top",
              wm.capture_blocker(window._capture_region) is None, str(wm.capture_blocker(window._capture_region)))
        # The tester clicks the dashboard: it comes forward over the application; the guard puts it back.
        win32gui.SetWindowPos(dash, win32con.HWND_TOP, 0, 0, 0, 0, win32con.SWP_NOMOVE | win32con.SWP_NOSIZE)
        window.activateWindow()
        pump(app, 1.0)
        in_use = win32gui.GetForegroundWindow() == dash  # the guard acts only while the dashboard is in use
        check("align: stays above the dashboard after the dashboard is clicked", wm._is_above(hwnd, dash),
              f"dashboard in the foreground: {in_use}", required=in_use)
        from PyQt6.QtWidgets import QWidget as _Cover
        cover = _Cover()
        cover.setWindowTitle("Cover")
        cover.setGeometry(window.host_frame.mapToGlobal(window.host_frame.rect().center()).x() - 50,
                          window.host_frame.mapToGlobal(window.host_frame.rect().center()).y() - 50, 300, 300)
        cover.show()
        win32gui.SetWindowPos(int(cover.winId()), win32con.HWND_TOP, 0, 0, 0, 0,
                              win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE)
        pump(app, 0.3)
        blocker = wm.capture_blocker(window._capture_region)
        check("align: capture refused while a window covers the application", bool(blocker), str(blocker))
        cover.close()
        pump(app, 0.3)
        window.showMinimized()
        pump(app, 1.0)
        check("align: hidden while the dashboard is minimised", not win32gui.IsWindowVisible(hwnd))
        window.showNormal()
        pump(app, 1.0)
        x, y = win32gui.ClientToScreen(host, (0, 0))
        wl, wt, wr, wb = win32gui.GetWindowRect(hwnd)
        hl, ht, hr, hb = win32gui.GetClientRect(host)
        check("align: restored over host with the dashboard",
              not win32gui.IsIconic(hwnd) and (wl, wt, wr - wl, wb - wt) == (x, y, hr - hl, hb - ht),
              f"{(wl, wt, wr - wl, wb - wt)} vs {(x, y, hr - hl, hb - ht)}")

        wm.release()
        pump(app, 0.5)
        check("release: back on desktop", win32gui.GetParent(hwnd) == 0 and win32gui.GetWindow(hwnd, win32con.GW_OWNER) == 0)
        check("release: caption restored", win32gui.GetWindowLong(hwnd, win32con.GWL_STYLE) & win32con.WS_CAPTION)
        wm.terminate()
        pump(app, 1.0)
        check("terminate", not psutil.pid_exists(pid))

    @section("run as administrator (ShellExecuteEx runas)")
    def administrator() -> None:
        real_is_admin = run_as.is_admin
        run_as.is_admin = lambda: False  # force the UAC code path (UAC is off on CI runners)
        try:
            launched = run_as.launch_elevated(TARGET, [], None)
        finally:
            run_as.is_admin = real_is_admin
        check("elevated launch returns a PID", launched.pid, launched.run_as_label)
        time.sleep(1.5)
        check("process is elevated", run_as.is_process_elevated(launched.pid) is True)
        run_as.terminate_handle(launched.handle)
        time.sleep(0.5)
        check("terminate elevated process via handle", run_as.handle_exit_code(launched.handle) is not None)

    @section("run as different user (CreateProcessWithLogonW)")
    def other_user() -> None:
        user, password = os.environ.get("SMOKE_USER"), os.environ.get("SMOKE_PASS")
        if not (user and password):
            check("different user: SMOKE_USER/SMOKE_PASS set", False, "skipped")
            return
        creds = run_as.Credentials.parse(f".\\{user}", password)
        pid = wm.launch(TARGET, run_as_mode=run_as.RUN_AS_USER, credentials=creds)
        check("launch as other user", pid, wm.run_as_label)
        hwnd = wm.find_window(timeout=45)
        account = run_as.process_account(pid) or ""
        check("process runs as that account", account.lower().endswith(user.lower()), account)
        select_mode("reparent")
        window._embed_window(hwnd)
        pump(app, 1.0)
        check("other user's window embedded", win32gui.GetParent(hwnd) == host)
        desktop_png("3_other_user")
        wm.terminate()
        pump(app, 1.0)
        check("terminate other user's process", not psutil.pid_exists(pid))

    @section("wrong password is reported clearly")
    def wrong_password() -> None:
        user = os.environ.get("SMOKE_USER") or "nobody"
        try:
            run_as.launch_as_user(TARGET, [], None, run_as.Credentials.parse(f".\\{user}", "wrong-password"))
            check("wrong password rejected", False)
        except PermissionError as exc:
            check("wrong password rejected", "incorrect" in str(exc), str(exc))

    @section("application started from the dashboard gets a clean environment")
    def clean_environment_check() -> None:
        polluted = {"QT_PLUGIN_PATH": r"C:\fake\Qt6\plugins", "QML2_IMPORT_PATH": r"C:\fake\qml", "_PYI_ARCHIVE_FILE": "x",
                    "DLIB_SILENCE": "1", "ADO_PAT": "smoke-test-secret", "KEEP_ME": "yes"}
        saved = {k: os.environ.get(k) for k in polluted}
        os.environ.update(polluted)
        try:
            pid = wm.launch(TARGET)
            env = psutil.Process(pid).environ()
        finally:
            for k, v in saved.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        wm.terminate()
        pump(app, 0.5)
        check("dashboard runtime variables are not inherited",
              not any(k in env for k in ("QT_PLUGIN_PATH", "QML2_IMPORT_PATH", "_PYI_ARCHIVE_FILE", "DLIB_SILENCE", "ADO_PAT")),
              f"{len(env)} variables")
        check("other variables are still inherited", env.get("KEEP_ME") == "yes" and "SYSTEMROOT" in env)

    @section("modal popups opened by the embedded application")
    def modal_popups() -> None:
        import ctypes

        user32 = ctypes.windll.user32
        pythonw = str(Path(sys.executable).with_name("pythonw.exe"))
        target = str(ROOT / "tests" / "modal_target.py")
        root_hwnd = int(window.winId())

        def find_popup() -> int:
            found = []
            pids = wm.candidate_pids()

            def cb(hwnd, _):
                if win32gui.IsWindowVisible(hwnd) and win32gui.GetClassName(hwnd) == "#32770":
                    if win32process.GetWindowThreadProcessId(hwnd)[1] in pids:
                        found.append(hwnd)
                return True

            win32gui.EnumWindows(cb, None)
            return found[0] if found else 0

        def real_click(widget) -> None:
            """A real mouse click through the OS (not a Qt-synthesised one), so a disabled window rejects it."""
            centre = widget.mapToGlobal(widget.rect().center())
            ratio = widget.devicePixelRatioF()
            user32.SetCursorPos(int(centre.x() * ratio), int(centre.y() * ratio))
            time.sleep(0.15)
            user32.mouse_event(0x0002, 0, 0, 0, 0)  # left down
            user32.mouse_event(0x0004, 0, 0, 0, 0)  # left up

        # The runner's screen is small (1024x768): click a button in the dashboard's left panel, which is
        # on-screen, and count its signal instead of relying on a side effect.
        window.move(0, 0)
        clicks: list[int] = []
        window.explorer.refresh_requested.connect(lambda: clicks.append(1))
        button = window.explorer.refresh_btn

        cases = [("reparent", "reparent", False), ("reparent", "reparent", True), ("dock", "dock", True), ("align", "align", True)]
        for mode_name, mode_key, guard in cases:
            label = f"{mode_name}, guard {'on' if guard else 'OFF (experiment)'}"
            (window._guard_timer.start if guard else window._guard_timer.stop)()
            select_mode(mode_key)
            pid = wm.launch(pythonw, args=[target, "--popup-after", "3500"])
            hwnd = wm.find_window(timeout=30, title_contains="Modal Target")
            window._embed_window(hwnd)
            pump(app, 0.5)

            popup = 0
            deadline = time.monotonic() + 15
            while not popup and time.monotonic() < deadline:
                pump(app, 0.25)
                popup = find_popup()
            if not check(f"{label}: popup appears", popup):
                wm.terminate()
                continue
            pump(app, 0.8)  # give the guard time to act

            enabled = bool(win32gui.IsWindowEnabled(root_hwnd))
            before = len(clicks)
            real_click(button)
            pump(app, 1.0)
            clicked = len(clicks) > before
            required = guard  # without the guard it is an experiment (we expect it to be broken)
            check(f"{label}: dashboard window is enabled while the popup is open", enabled, required=required)
            check(f"{label}: real mouse click on a dashboard button works while the popup is open", clicked, required=required)
            desktop_png(f"4_popup_{mode_name}_guard_{'on' if guard else 'off'}")

            win32gui.PostMessage(popup, win32con.WM_CLOSE, 0, 0)
            pump(app, 1.0)
            check(f"{label}: popup closes", not win32gui.IsWindow(popup) or not win32gui.IsWindowVisible(popup))
            wm.terminate()
            pump(app, 0.5)
            if not win32gui.IsWindowEnabled(root_hwnd):  # leave the dashboard usable for the next case
                win32gui.EnableWindow(root_hwnd, True)
        window._guard_timer.start()
        window.mode_combo.setCurrentIndex(0)

    current_user()
    clean_environment_check()
    modal_popups()
    administrator()
    other_user()
    wrong_password()

    window._force_close = True
    window.close()
    pump(app, 0.5)
    (OUT / "results.json").write_text(json.dumps(results, indent=2))
    failed = [r for r in results if not r["ok"]]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
