"""
single_instance.py - Only one MAS-QA-Bridge per Windows user session.

Starting the bridge a second time brings the open copy to the front instead of
opening another one (two copies would both drive the same application and write
evidence side by side).

* Windows: a session-wide named mutex tells whether a copy is running - it also
  sees a copy running as administrator, which the socket below cannot reach.
* Every platform: a ``QLocalServer`` in the running copy; a new copy connects and
  sends "activate", and the running copy raises its window.
"""
from __future__ import annotations

import getpass
import logging
import re
import sys
import time
from typing import Optional

from PyQt6.QtCore import QObject, pyqtSignal
from PyQt6.QtNetwork import QLocalServer, QLocalSocket

log = logging.getLogger(__name__)

IS_WINDOWS = sys.platform == "win32"
_ERROR_ALREADY_EXISTS = 183
_ERROR_ACCESS_DENIED = 5  # the mutex exists but belongs to an elevated copy


def instance_key(demo: bool = False) -> str:
    """Name shared by every copy for the same user (a demo copy may run next to a real one)."""
    try:
        user = getpass.getuser()
    except Exception:
        user = "user"
    return re.sub(r"[^A-Za-z0-9_.-]", "_", f"MAS-QA-Bridge-{user}{'-demo' if demo else ''}")


class SingleInstance(QObject):
    activated = pyqtSignal()  # another copy asked this one to come to the front

    def __init__(self, key: str, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self.key = key
        self._server: Optional[QLocalServer] = None
        self._mutex: Optional[int] = None

    # ------------------------------------------------------------ detection
    def _take_mutex(self) -> bool:
        """Windows: True when this process now holds the mutex (no other copy running)."""
        if not IS_WINDOWS:
            return True
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        handle = kernel32.CreateMutexW(None, False, f"Local\\{self.key}")
        error = ctypes.get_last_error()
        if not handle:
            return error != _ERROR_ACCESS_DENIED  # access denied: an elevated copy owns it
        if error == _ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(ctypes.c_void_p(handle))
            return False
        self._mutex = handle
        return True

    def _answers(self) -> bool:
        socket = QLocalSocket()
        socket.connectToServer(self.key)
        connected = socket.waitForConnected(500)
        socket.abort()
        return connected

    def claim(self, wait_seconds: float = 0.0) -> bool:
        """True when no other copy runs (this one is now *the* copy). ``wait_seconds``: keep trying
        that long - after "Restart as administrator" the old copy is still closing."""
        deadline = time.monotonic() + max(0.0, wait_seconds)
        while True:
            if self._mutex is not None or self._take_mutex():
                if IS_WINDOWS or not self._answers():
                    return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.25)

    # ------------------------------------------------------------ talking
    def notify_other(self) -> bool:
        """Ask the running copy to come to the front. False when it cannot be reached
        (e.g. it runs as administrator and this copy does not)."""
        if IS_WINDOWS:
            try:
                import ctypes

                ctypes.windll.user32.AllowSetForegroundWindow(ctypes.c_uint(0xFFFFFFFF))  # ASFW_ANY
            except Exception:
                pass
        socket = QLocalSocket()
        socket.connectToServer(self.key)
        if not socket.waitForConnected(1000):
            return False
        socket.write(b"activate")
        socket.flush()
        # (On Windows the bytes are often written at once; waitForBytesWritten then returns False.)
        if socket.bytesToWrite() and not socket.waitForBytesWritten(1000):
            socket.abort()
            return False
        socket.disconnectFromServer()
        if socket.state() != QLocalSocket.LocalSocketState.UnconnectedState:
            socket.waitForDisconnected(1000)
        return True

    def listen(self) -> bool:
        """Start answering other copies (call after ``claim`` returned True)."""
        QLocalServer.removeServer(self.key)  # a stale socket file left by a crashed copy (not Windows)
        server = QLocalServer(self)
        server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        if not server.listen(self.key):
            log.warning("Could not listen for other copies: %s", server.errorString())
            return False
        server.newConnection.connect(self._on_connection)
        self._server = server
        return True

    def _on_connection(self) -> None:
        while self._server is not None and self._server.hasPendingConnections():
            socket = self._server.nextPendingConnection()
            socket.readyRead.connect(lambda s=socket: self._on_message(s))
            socket.disconnected.connect(lambda s=socket: self._on_message(s))  # data that arrived with the close
            socket.disconnected.connect(socket.deleteLater)
            if socket.bytesAvailable():
                self._on_message(socket)

    def _on_message(self, socket: QLocalSocket) -> None:
        if b"activate" in bytes(socket.readAll()):
            log.info("Another copy of MAS-QA-Bridge was started - bringing this one to the front")
            self.activated.emit()

    def release(self) -> None:
        if self._server is not None:
            self._server.close()
            self._server = None
        if self._mutex is not None and IS_WINDOWS:
            import ctypes

            ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(self._mutex))
        self._mutex = None
