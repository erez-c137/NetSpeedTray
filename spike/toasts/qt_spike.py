"""S7 toast spike - the realistic shape: a PyQt6 app (Qt owns the main thread's COM apartment as STA), a
toast posted from the Qt thread, the winrt Activated event marshalled back to Qt with a queued signal, and
a single-instance forwarder so a second launch (shortcut click / protocol URI after exit) reaches the first.

THROWAWAY - never merged. Run: qt_spike.py [--toast] [--protocol] [--aumid X] [nstspike:...]
"""
from __future__ import annotations

import ctypes
import os
import sys
import threading
import time
from pathlib import Path

from PyQt6.QtCore import QObject, QTimer, pyqtSignal
from PyQt6.QtNetwork import QLocalServer, QLocalSocket
from PyQt6.QtWidgets import QApplication, QLabel, QMainWindow

AUMID = next((a.split("=", 1)[1] for a in sys.argv if a.startswith("--aumid=")), "C137Labs.NetSpeedTray.Spike")
PIPE = "nst-toast-spike-" + os.environ.get("USERNAME", "u")
HERE = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent
LOG = HERE / "qt_spike.log"


def log(msg: str) -> None:
    line = f"{time.strftime('%H:%M:%S')} [{os.getpid()}] {msg}"
    print(line, flush=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


class Bridge(QObject):
    activated = pyqtSignal(str)   # emitted from a winrt thread-pool thread -> queued to the Qt thread


def forward_to_first(args: list[str]) -> bool:
    s = QLocalSocket()
    s.connectToServer(PIPE)
    if not s.waitForConnected(300):
        return False
    s.write(("\x1f".join(args)).encode("utf-8"))
    s.waitForBytesWritten(500)
    s.disconnectFromServer()
    return True


def main() -> int:
    import faulthandler
    global _FAULT
    _FAULT = open(HERE / "fault.log", "a")
    faulthandler.enable(_FAULT, all_threads=True)
    app = QApplication(sys.argv)
    log(f"start argv={sys.argv[1:]} frozen={getattr(sys, 'frozen', False)} exe={sys.executable}")
    if forward_to_first(sys.argv[1:]):
        log("second instance: forwarded argv to the first, exiting")
        return 0
    QLocalServer.removeServer(PIPE)
    server = QLocalServer()
    server.listen(PIPE)

    hr = ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(ctypes.c_wchar_p(AUMID))
    log(f"explicit AUMID {AUMID} hr={hr:#x}")

    win = QMainWindow()
    win.setWindowTitle("Monitor (toast spike)")
    label = QLabel("Monitor window - opened by a toast")
    win.setCentralWidget(label)
    win.resize(420, 140)

    bridge = Bridge()

    def open_monitor(why: str) -> None:
        log(f"OPEN MONITOR on Qt thread={threading.current_thread() is threading.main_thread()} why={why!r}")
        label.setText(f"Opened by: {why}")
        win.show()
        win.raise_()
        win.activateWindow()

    bridge.activated.connect(open_monitor)

    def on_conn() -> None:
        sock = server.nextPendingConnection()

        def read() -> None:
            data = bytes(sock.readAll()).decode("utf-8")
            log(f"forwarded from a second launch: {data.split(chr(31))}")
            open_monitor("second launch " + data.replace("\x1f", " "))
        sock.readyRead.connect(read)
    server.newConnection.connect(on_conn)

    if any(a.startswith("nstspike:") for a in sys.argv[1:]):
        open_monitor("protocol launch (first instance) " + " ".join(sys.argv[1:]))

    keep = []  # the ToastNotification + handlers must stay referenced while we want events

    def post_toast() -> None:
        t0 = time.perf_counter()
        from winrt.windows.data.xml.dom import XmlDocument
        from winrt.windows.ui.notifications import (ToastActivatedEventArgs, ToastNotification,
                                                    ToastNotificationManager)
        log(f"lazy import of toast modules: {(time.perf_counter() - t0) * 1000:.0f} ms")
        notifier = ToastNotificationManager.create_toast_notifier_with_id(AUMID)
        try:
            log(f"notifier.setting={notifier.setting!r}")
        except OSError as e:
            log(f"notifier.setting raised {e.winerror & 0xffffffff:#x} (AUMID unknown to Windows)")
        try:
            log(f"notification_mode={ToastNotificationManager.get_default().notification_mode!r}")
        except Exception as e:  # noqa: BLE001
            log(f"notification_mode failed {e!r}")
        if "--protocol" in sys.argv:
            launch, atype = "nstspike:open?outage=42", "protocol"
            act = "nstspike:history?outage=42"
        else:
            launch, atype = "action=open&amp;outage=42", "foreground"
            act = "action=history&amp;outage=42"
        xml = (f'<toast launch="{launch}" activationType="{atype}"><visual><binding template="ToastGeneric">'
               '<text>Internet connection lost</text>'
               '<text>Since 14:02 - your router answers, 1.1.1.1 does not.</text></binding></visual>'
               f'<actions><action content="Show history" arguments="{act}" activationType="{atype}"/>'
               '</actions></toast>')
        doc = XmlDocument()
        doc.load_xml(xml)
        toast = ToastNotification(doc)
        toast.tag, toast.group = "outage-42", "connection"

        def on_activated(sender, args):
            a = args.as_(ToastActivatedEventArgs).arguments
            log(f"Activated (winrt thread, main={threading.current_thread() is threading.main_thread()}) args={a!r}")
            bridge.activated.emit("toast click " + a)

        def on_dismissed(sender, args):
            log(f"Dismissed reason={args.reason!r}")

        def on_failed(sender, args):
            log(f"Failed {args.error_code!r}")
        tokens = []
        if "--no-handlers" not in sys.argv:
            tokens = [toast.add_activated(on_activated), toast.add_dismissed(on_dismissed),
                      toast.add_failed(on_failed)]
        keep.append((notifier, toast, tokens))
        notifier.show(toast)
        log("toast shown")

    def cleanup() -> None:
        # Unhook the winrt delegates and drop the objects while Qt and COM are still alive.
        for notifier, toast, tokens in keep:
            if tokens:
                toast.remove_activated(tokens[0])
                toast.remove_dismissed(tokens[1])
                toast.remove_failed(tokens[2])
        keep.clear()
        log("cleanup on aboutToQuit done")
    if "--cleanup" in sys.argv:
        app.aboutToQuit.connect(cleanup)

    if "--toast" in sys.argv:
        QTimer.singleShot(1500, post_toast)
    quit_after = next((float(a.split("=", 1)[1]) for a in sys.argv if a.startswith("--quit-after=")), 0)
    if quit_after:
        QTimer.singleShot(int(quit_after * 1000), app.quit)
    rc = app.exec()
    log(f"app.exec returned {rc}; interpreter shutting down")
    return rc


if __name__ == "__main__":
    sys.exit(main())
