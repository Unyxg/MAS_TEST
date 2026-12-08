"""
run_as.py - Launching the application under test with a different security context.

Windows rule of thumb: a process started normally inherits the *token* of the
process that started it. So if MAS-QA-Bridge itself runs as Administrator (or
as another user via "Run as different user"), an app launched with
"Current user" runs as that same administrator / user.

To launch *differently* from how MAS-QA-Bridge is running:

* ``launch_elevated``  - ShellExecuteEx(verb="runas"): UAC prompt. On a standard
  account UAC asks for an administrator's credentials, so the app runs as
  *that* admin, elevated ("over-the-shoulder" elevation).
* ``launch_as_user``   - CreateProcessWithLogonW: the same API as the Explorer
  "Run as different user" / ``runas.exe``. No UAC; the app gets that user's
  normal (non-elevated) token.

Embedding rule (UIPI): a non-elevated MAS-QA-Bridge cannot re-parent or move an
elevated window. ``restart_self_as_admin`` relaunches the dashboard elevated
so elevated apps can be embedded.
"""
from __future__ import annotations

import contextlib
import ctypes
import logging
import os
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Optional, Sequence

IS_WINDOWS = sys.platform == "win32"
log = logging.getLogger(__name__)

RUN_AS_CURRENT = "current"
RUN_AS_ADMIN = "admin"
RUN_AS_USER = "user"
_CRED_PREFIX = "MAS-QA-Bridge:"


@dataclass
class Credentials:
    username: str  # "user", "DOMAIN\\user" or "user@domain"
    password: str = field(repr=False)  # never shown in logs or tracebacks
    domain: str = ""

    @classmethod
    def parse(cls, account: str, password: str) -> "Credentials":
        account = account.strip()
        if "\\" in account:
            domain, user = account.split("\\", 1)
            return cls(user, password, domain)
        # UPN ("user@domain") must be passed with an empty domain.
        return cls(account, password, "" if "@" in account else ".")

    @property
    def account(self) -> str:
        if self.domain and self.domain != ".":
            return f"{self.domain}\\{self.username}"
        return self.username


@dataclass
class LaunchedProcess:
    pid: int
    handle: object  # PyHANDLE (full access, or limited for a detached launch), a Popen object, or None
    run_as_label: str


# ----------------------------------------------------------------------------
# Introspection
# ----------------------------------------------------------------------------
def is_admin() -> bool:
    """True when this process runs elevated."""
    if not IS_WINDOWS:
        return os.geteuid() == 0 if hasattr(os, "geteuid") else False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


def current_account() -> str:
    if IS_WINDOWS:
        try:
            import win32api

            return win32api.GetUserNameEx(2)  # NameSamCompatible: DOMAIN\\user
        except Exception:
            pass
    return os.environ.get("USERNAME") or os.environ.get("USER") or "unknown"


def is_process_elevated(pid: int) -> Optional[bool]:
    """Elevation of another process, or None if it cannot be queried."""
    if not IS_WINDOWS:
        return None
    try:
        import win32api
        import win32con
        import win32security

        handle = win32api.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        try:
            token = win32security.OpenProcessToken(handle, win32con.TOKEN_QUERY)
            token_elevation = getattr(win32security, "TokenElevation", 20)
            return bool(win32security.GetTokenInformation(token, token_elevation))
        finally:
            win32api.CloseHandle(handle)
    except Exception:
        return None


def process_account(pid: int) -> Optional[str]:
    try:
        import psutil

        return psutil.Process(pid).username()
    except Exception:
        return None


# ----------------------------------------------------------------------------
# Environment hygiene
# ----------------------------------------------------------------------------
# A program started by the dashboard inherits the dashboard's environment, which also holds variables the
# dashboard's own runtime (PyInstaller, Qt, imaging libraries) set for itself. A real case: an application
# that works when started from Explorer misbehaved when started from here, and the only difference was
# six such variables (QT_PLUGIN_PATH, QML2_IMPORT_PATH, _PYI_*, DLIB_*). They are removed so the
# application starts with the environment it would get from Explorer.
_DROP_NAMES = {"QT_PLUGIN_PATH", "QML2_IMPORT_PATH", "QML_IMPORT_PATH", "PYTHONHOME", "PYTHONPATH", "PYTHONNOUSERSITE",
               "ADO_PAT"}  # ADO_PAT: the application under test has no business seeing the access token
_DROP_PREFIXES = ("_PYI", "_MEI", "DLIB_", "QT_QPA_", "QT_QUICK_")
_SECRET_NAMES = ("ADO_PAT",)  # removed even when app.environment.clean is false


def _own_dirs() -> list[str]:
    """Folders of the running dashboard (the unpacked bundle), lower-cased, for 'points into me' checks."""
    dirs = []
    for d in (getattr(sys, "_MEIPASS", None), os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else None):
        if d:
            dirs.append(os.path.normcase(os.path.abspath(d)))
    return dirs


def clean_environment(
    env: Optional[dict[str, str]] = None,
    remove: Sequence[str] = (),
    set_vars: Optional[dict[str, str]] = None,
    own_dirs: Optional[Sequence[str]] = None,
    drop_runtime: bool = True,
) -> tuple[dict[str, str], list[str]]:
    """The environment to give the application under test, and the names that were removed.

    Removes the dashboard-runtime variables listed above, any variable whose value points into the
    dashboard's own folder, and PATH entries inside that folder; then applies ``remove`` (extra names,
    ``*`` wildcard at the end allowed) and ``set_vars`` from config.yaml.
    With ``drop_runtime=False`` only the ``remove`` names (and the access token) are dropped.
    """
    env = dict(os.environ if env is None else env)
    own = [os.path.normcase(d) for d in (_own_dirs() if own_dirs is None else own_dirs)]
    if not drop_runtime:
        own = []
    extra = [r.upper() for r in (*_SECRET_NAMES, *remove)]
    removed: list[str] = []
    for name in list(env):
        upper = name.upper()
        value = os.path.normcase(env[name])
        if upper == "PATH":
            kept = [p for p in env[name].split(os.pathsep) if not any(d and os.path.normcase(p).startswith(d) for d in own)]
            if len(kept) != len(env[name].split(os.pathsep)):
                env[name] = os.pathsep.join(kept)
                removed.append(f"{name} (entries inside the dashboard folder)")
            continue
        listed = drop_runtime and (upper in _DROP_NAMES or upper.startswith(_DROP_PREFIXES))
        configured = any(upper == r or (r.endswith("*") and upper.startswith(r[:-1])) for r in extra)
        points_inside = any(d and d in value for d in own)
        if listed or configured or points_inside:
            del env[name]
            removed.append(name)
    env.update({str(k): str(v) for k, v in (set_vars or {}).items()})
    return env, removed


@contextlib.contextmanager
def _temporary_environment(env: dict[str, str]):
    """Run a block with os.environ replaced (for APIs that can only inherit, like ShellExecuteEx)."""
    saved = dict(os.environ)
    os.environ.clear()
    os.environ.update(env)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


# ----------------------------------------------------------------------------
# Launching
# ----------------------------------------------------------------------------
def _command_line(exe_path: str, args: Sequence[str]) -> str:
    return subprocess.list2cmdline([exe_path, *args])


def launch_current(
    exe_path: str, args: Sequence[str], cwd: Optional[str], env: Optional[dict[str, str]] = None
) -> LaunchedProcess:
    proc = subprocess.Popen([exe_path, *args], cwd=cwd, env=env)
    label = current_account() + (" (elevated)" if is_admin() else "")
    return LaunchedProcess(proc.pid, proc, label)


# PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE | PROCESS_TERMINATE
_DETACHED_ACCESS = 0x1000 | 0x00100000 | 0x0001
_PROCESS_QUERY_INFORMATION = 0x0400
# Characters cmd.exe interprets even in a quoted argument (%VAR%, !VAR!) or outside one (& | < > ^).
_CMD_SPECIAL = set('&|<>^%!"')


def detached_command(exe_path: str, args: Sequence[str], cwd: Optional[str]) -> list[str]:
    """The ``cmd /c start`` command line for ``launch_detached``.

    cmd.exe would run anything after an ``&`` (or expand ``%VAR%``) in the path or the arguments, and
    there is no escaping that is safe both inside and outside quotes - so such values are refused."""
    folder = cwd or os.path.dirname(exe_path)
    for value in (exe_path, folder, *args):
        bad = sorted(_CMD_SPECIAL & set(str(value)))
        if bad:
            raise ValueError(
                f"launch_method 'detached' cannot pass {' '.join(bad)} safely through cmd.exe ({value!r}). "
                "Use launch_method: \"direct\" for this path/argument."
            )
    return ["cmd.exe", "/c", "start", "", "/D", folder, exe_path, *map(str, args)]


def launch_detached(
    exe_path: str, args: Sequence[str], cwd: Optional[str], env: Optional[dict[str, str]] = None
) -> LaunchedProcess:
    """Start through ``cmd /c start`` so the application is not a direct child of the dashboard
    (its parent becomes a short-lived cmd.exe, much like starting it from a shortcut)."""
    import time

    import psutil
    import win32api

    command = detached_command(exe_path, args, cwd)
    started = time.time() - 1
    image = os.path.basename(exe_path).lower()
    starter = subprocess.Popen(command, cwd=cwd, env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        for proc in psutil.process_iter(["pid", "name", "create_time"]):
            info = proc.info
            if (info.get("name") or "").lower() == image and (info.get("create_time") or 0) >= started:
                handle = None
                # Only the rights the dashboard needs (PROCESS_ALL_ACCESS fails for an app that elevated
                # itself); QUERY_INFORMATION lets WaitForInputIdle work, the limited set is the fallback.
                for access in (_DETACHED_ACCESS | _PROCESS_QUERY_INFORMATION, _DETACHED_ACCESS):
                    try:
                        handle = win32api.OpenProcess(access, False, info["pid"])
                        break
                    except Exception as exc:
                        log.debug("OpenProcess(0x%X) for PID %s failed: %s", access, info["pid"], exc)
                if handle is None:
                    log.warning("Started %s (PID %s) but could not open it", image, info["pid"])
                label = current_account() + (" (elevated)" if is_admin() else "")
                return LaunchedProcess(info["pid"], handle, label)
        code = starter.poll()
        if code:  # 'start' itself failed (file not found, access denied, ...): no point waiting a minute
            raise RuntimeError(f"Windows could not start {exe_path} through 'cmd /c start' (exit code {code}).")
        time.sleep(0.2)
    raise RuntimeError(f"{image} did not start within 60 seconds when started through 'cmd /c start'.")


def launch_elevated(
    exe_path: str, args: Sequence[str], cwd: Optional[str], env: Optional[dict[str, str]] = None
) -> LaunchedProcess:
    """Start elevated through UAC (``runas`` verb). Raises if the user declines."""
    if is_admin():
        # Already elevated: children inherit the elevated token, no prompt needed.
        return launch_current(exe_path, args, cwd, env)
    import win32con
    import win32process
    from win32com.shell import shell, shellcon

    try:
        with _temporary_environment(env) if env is not None else contextlib.nullcontext():
            info = shell.ShellExecuteEx(
                fMask=shellcon.SEE_MASK_NOCLOSEPROCESS | 0x00000100,  # SEE_MASK_NOASYNC
                lpVerb="runas",
                lpFile=exe_path,
                lpParameters=subprocess.list2cmdline(list(args)),
                lpDirectory=cwd or "",
                nShow=win32con.SW_SHOWNORMAL,
            )
    except Exception as exc:  # ERROR_CANCELLED (1223) when UAC is declined
        if getattr(exc, "winerror", None) == 1223 or "1223" in str(exc):
            raise PermissionError("Elevation was cancelled at the UAC prompt.") from exc
        raise
    handle = info["hProcess"]
    pid = win32process.GetProcessId(handle)
    return LaunchedProcess(pid, handle, f"{process_account(pid) or 'administrator'} (elevated)")


def launch_as_user(
    exe_path: str, args: Sequence[str], cwd: Optional[str], credentials: Credentials
) -> LaunchedProcess:
    """Start as another Windows account (like "Run as different user").

    pywin32 does not wrap CreateProcessWithLogonW, so it is called via ctypes.
    """
    import ctypes.wintypes as wt

    import pywintypes

    class STARTUPINFOW(ctypes.Structure):
        _fields_ = [
            ("cb", wt.DWORD), ("lpReserved", wt.LPWSTR), ("lpDesktop", wt.LPWSTR), ("lpTitle", wt.LPWSTR),
            ("dwX", wt.DWORD), ("dwY", wt.DWORD), ("dwXSize", wt.DWORD), ("dwYSize", wt.DWORD),
            ("dwXCountChars", wt.DWORD), ("dwYCountChars", wt.DWORD), ("dwFillAttribute", wt.DWORD),
            ("dwFlags", wt.DWORD), ("wShowWindow", wt.WORD), ("cbReserved2", wt.WORD),
            ("lpReserved2", ctypes.POINTER(ctypes.c_ubyte)),
            ("hStdInput", wt.HANDLE), ("hStdOutput", wt.HANDLE), ("hStdError", wt.HANDLE),
        ]

    class PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [("hProcess", wt.HANDLE), ("hThread", wt.HANDLE), ("dwProcessId", wt.DWORD), ("dwThreadId", wt.DWORD)]

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create = advapi32.CreateProcessWithLogonW
    create.argtypes = [
        wt.LPCWSTR, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, wt.LPCWSTR, wt.LPWSTR,
        wt.DWORD, wt.LPVOID, wt.LPCWSTR, ctypes.POINTER(STARTUPINFOW), ctypes.POINTER(PROCESS_INFORMATION),
    ]
    create.restype = wt.BOOL

    logon_with_profile = 0x00000001
    startup = STARTUPINFOW()
    startup.cb = ctypes.sizeof(STARTUPINFOW)
    info = PROCESS_INFORMATION()
    command_line = ctypes.create_unicode_buffer(_command_line(exe_path, args))  # must be writable
    ok = create(
        credentials.username,
        credentials.domain or None,
        credentials.password,
        logon_with_profile,
        exe_path,
        command_line,
        0,
        None,
        cwd,
        ctypes.byref(startup),
        ctypes.byref(info),
    )
    if not ok:
        code = ctypes.get_last_error()
        messages = {
            1326: "The user name or password is incorrect.",
            1385: "That account is not allowed to log on to this computer (logon type not granted).",
            1331: "That account is disabled.",
            1907: "That account's password must be changed before logging on.",
            1909: "That account is locked out.",
            267: "The working directory is not accessible to that account.",
            5: "Access denied - that account cannot run the executable.",
        }
        raise PermissionError(
            messages.get(code, f"Could not start as {credentials.account}: {ctypes.FormatError(code)} (error {code})")
        )
    kernel32.CloseHandle(info.hThread)
    # Wrap in a PyHANDLE so win32process/win32api helpers accept it (and it is closed on release).
    handle = pywintypes.HANDLE(info.hProcess)
    return LaunchedProcess(int(info.dwProcessId), handle, credentials.account)


def launch(
    exe_path: str,
    args: Sequence[str] = (),
    cwd: Optional[str] = None,
    run_as: str = RUN_AS_CURRENT,
    credentials: Optional[Credentials] = None,
    environment: Optional[dict] = None,
    method: str = "direct",
) -> LaunchedProcess:
    """Start the application. ``environment`` is the ``app.environment`` section of config.yaml:
    ``clean`` (default true), ``remove`` (extra names) and ``set`` (extra variables).

    A different user gets that user's own profile environment from Windows (nothing is inherited)."""
    policy = environment or {}
    # Always an explicit environment: even with ``clean: false`` the access token must not be inherited.
    env, removed = clean_environment(
        remove=policy.get("remove") or [],
        set_vars=policy.get("set") or {},
        drop_runtime=bool(policy.get("clean", True)),
    )
    if removed:
        log.info("Starting %s without %d variable(s) inherited from the dashboard: %s",
                 os.path.basename(exe_path), len(removed), ", ".join(removed))
    if run_as == RUN_AS_ADMIN:
        return launch_elevated(exe_path, args, cwd, env)
    if run_as == RUN_AS_USER:
        if credentials is None:
            raise ValueError("Credentials are required to run as a different user.")
        return launch_as_user(exe_path, args, cwd, credentials)
    if method == "detached":
        return launch_detached(exe_path, args, cwd, env)
    return launch_current(exe_path, args, cwd, env)


def handle_exit_code(handle: object) -> Optional[int]:
    """Exit code of a launched process, or None while it is still running."""
    if isinstance(handle, subprocess.Popen):
        return handle.poll()
    try:
        import win32process

        code = win32process.GetExitCodeProcess(handle)
        return None if code == 259 else code  # STILL_ACTIVE
    except Exception:
        return None


def terminate_handle(handle: object) -> None:
    if isinstance(handle, subprocess.Popen):
        handle.kill()
        return
    import win32api

    win32api.TerminateProcess(handle, 1)


def restart_self_as_admin(extra_args: Sequence[str] = ()) -> bool:
    """Relaunch MAS-QA-Bridge elevated. Returns True if the new instance started."""
    if not IS_WINDOWS:
        return False
    if getattr(sys, "frozen", False):
        exe, params = sys.executable, [*sys.argv[1:], *extra_args]
    else:
        exe, params = sys.executable, [os.path.abspath(sys.argv[0]), *sys.argv[1:], *extra_args]
    rc = ctypes.windll.shell32.ShellExecuteW(
        None, "runas", exe, subprocess.list2cmdline(params), os.getcwd(), 1
    )
    return rc > 32  # ShellExecute returns > 32 on success


# ----------------------------------------------------------------------------
# Windows Credential Manager (optional "remember password")
# ----------------------------------------------------------------------------
def save_password(account: str, password: str) -> None:
    import win32cred

    win32cred.CredWrite(
        {
            "Type": win32cred.CRED_TYPE_GENERIC,
            "TargetName": _CRED_PREFIX + account.lower(),
            "UserName": account,
            "CredentialBlob": password,
            "Persist": win32cred.CRED_PERSIST_LOCAL_MACHINE,
            "Comment": "MAS-QA-Bridge: run application under test as this account",
        },
        0,
    )


def load_password(account: str) -> Optional[str]:
    if not IS_WINDOWS or not account:
        return None
    try:
        import win32cred

        cred = win32cred.CredRead(_CRED_PREFIX + account.lower(), win32cred.CRED_TYPE_GENERIC)
    except Exception:
        return None
    blob = cred.get("CredentialBlob") or b""
    return blob.decode("utf-16-le") if isinstance(blob, bytes) else str(blob)


def forget_password(account: str) -> None:
    try:
        import win32cred

        win32cred.CredDelete(_CRED_PREFIX + account.lower(), win32cred.CRED_TYPE_GENERIC)
    except Exception:
        pass
