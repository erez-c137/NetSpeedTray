"""S7 toast spike (2.3 C1a) - THROWAWAY. Never merged.

One CLI that exercises every question the spike asks, against a test AUMID:

  python toast_spike.py info    [--aumid X]                   setting + notification mode + history
  python toast_spike.py show    [--aumid X] [--explicit] [--tag T] [--group G] [--title ..] [--body ..]
                                [--protocol URI] [--wait S] [--exit-after-show]
  python toast_spike.py remove  [--aumid X] --tag T --group G
  python toast_spike.py replace [--aumid X]                  drop -> (5 s) -> back with the same Tag/Group
  python toast_spike.py mkshortcut / rmshortcut [--aumid X] [--target EXE] [--args ...]
  python toast_spike.py reg / unreg [--aumid X]              HKCU\\Software\\Classes\\AppUserModelId\\<id>
  python toast_spike.py uss                                  import cost of the winrt toast modules

Every event is appended to spike.log next to this file (or next to the frozen exe).
"""
from __future__ import annotations

import argparse
import ctypes
import os
import sys
import threading
import time
from pathlib import Path

DEFAULT_AUMID = "C137Labs.NetSpeedTray.Spike"
HERE = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent
LOG = HERE / "spike.log"


def log(msg: str) -> None:
    line = f"{time.strftime('%H:%M:%S')} [{os.getpid()}] {msg}"
    print(line, flush=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def uss_mb() -> float:
    try:
        import psutil
        return psutil.Process().memory_full_info().uss / 2**20
    except Exception:
        return -1.0


def set_explicit_aumid(aumid: str) -> None:
    hr = ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(ctypes.c_wchar_p(aumid))
    log(f"SetCurrentProcessExplicitAppUserModelID({aumid}) hr={hr:#x}")


def toast_xml(title: str, body: str, launch: str, protocol: str | None, action: bool) -> str:
    from xml.sax.saxutils import escape, quoteattr
    if protocol:
        head = f'<toast launch={quoteattr(protocol)} activationType="protocol">'
        act = (f'<actions><action content="Show history" arguments={quoteattr(protocol + "&what=history")} '
               f'activationType="protocol"/></actions>') if action else ""
    else:
        head = f'<toast launch={quoteattr(launch)} activationType="foreground">'
        act = ('<actions><action content="Show history" arguments="action=history" '
               'activationType="foreground"/></actions>') if action else ""
    return (f'{head}<visual><binding template="ToastGeneric"><text>{escape(title)}</text>'
            f'<text>{escape(body)}</text></binding></visual>{act}</toast>')


def setting_of(n) -> str:
    try:
        return repr(n.setting)
    except OSError as e:  # 0x80070490 ERROR_NOT_FOUND = Windows does not know this AUMID
        return f"<raises {e.winerror & 0xffffffff:#x} {e.strerror}>"


def notifier_for(aumid: str):
    from winrt.windows.ui.notifications import ToastNotificationManager
    return ToastNotificationManager.create_toast_notifier_with_id(aumid)


def cmd_info(a) -> None:
    from winrt.windows.ui.notifications import ToastNotificationManager
    n = notifier_for(a.aumid)
    log(f"info aumid={a.aumid} setting={setting_of(n)}")
    try:
        mode = ToastNotificationManager.get_default().notification_mode
        log(f"notification_mode (Focus/DND) = {mode!r}")
    except Exception as e:  # noqa: BLE001
        log(f"notification_mode failed: {e!r}")
    try:
        hist = ToastNotificationManager.history.get_history_with_id(a.aumid)
        log(f"history count={len(hist)} tags={[(t.tag, t.group) for t in hist]}")
    except Exception as e:  # noqa: BLE001
        log(f"history failed: {e!r}")
    # SHQueryUserNotificationState: the shell's own busy/quiet verdict (what user_presence already reads)
    st = ctypes.c_int()
    ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(st))
    log(f"SHQueryUserNotificationState={st.value} (5=QUNS_ACCEPTS_NOTIFICATIONS, 6=QUIET_TIME, 7=APP)")


def build_toast(a, title: str, body: str):
    from winrt.windows.data.xml.dom import XmlDocument
    from winrt.windows.ui.notifications import (ToastActivatedEventArgs, ToastNotification)
    doc = XmlDocument()
    doc.load_xml(toast_xml(title, body, a.launch, a.protocol, not a.no_action))
    t = ToastNotification(doc)
    t.tag, t.group = a.tag, a.group
    done = threading.Event()

    def on_activated(sender, args):
        try:
            arg = args.as_(ToastActivatedEventArgs).arguments
        except Exception as e:  # noqa: BLE001
            arg = f"<cast failed {e!r}>"
        log(f"ACTIVATED tag={sender.tag} args={arg!r} thread={threading.current_thread().name}")
        done.set()

    def on_dismissed(sender, args):
        log(f"DISMISSED tag={sender.tag} reason={args.reason!r}")

    def on_failed(sender, args):
        log(f"FAILED tag={sender.tag} hr={args.error_code!r}")
        done.set()

    t.add_activated(on_activated)
    t.add_dismissed(on_dismissed)
    t.add_failed(on_failed)
    return t, done


def cmd_show(a) -> None:
    log(f"argv={sys.argv[1:]} frozen={getattr(sys, 'frozen', False)} uss_before_import={uss_mb():.1f}MB")
    if a.explicit:
        set_explicit_aumid(a.aumid)
    n = notifier_for(a.aumid)
    log(f"setting={setting_of(n)} uss_after_import={uss_mb():.1f}MB")
    t, done = build_toast(a, a.title, a.body)
    n.show(t)
    log(f"shown tag={a.tag} group={a.group}")
    if a.exit_after_show:
        log("exiting right after show (persistence test)")
        return
    done.wait(a.wait)
    log("wait over")


def cmd_replace(a) -> None:
    if a.explicit:
        set_explicit_aumid(a.aumid)
    n = notifier_for(a.aumid)
    t1, _ = build_toast(a, "Internet connection lost", "Since 14:02 - the router answers, 1.1.1.1 does not.")
    n.show(t1)
    log("shown DROP")
    time.sleep(a.gap)
    from winrt.windows.ui.notifications import ToastNotificationManager
    hist = ToastNotificationManager.history.get_history_with_id(a.aumid)
    log(f"history after drop: {[(x.tag, x.group) for x in hist]}")
    if a.mode == "replace":
        t2, _ = build_toast(a, "Back online", "Internet was down for 3 min (14:02-14:05).")
        t2.suppress_popup = a.silent
        n.show(t2)
        log(f"shown BACK same tag (suppress_popup={a.silent})")
    else:
        ToastNotificationManager.history.remove_grouped_tag_with_id(a.tag, a.group, a.aumid)
        log("removed DROP via History.RemoveGroupedTag(tag, group, aumid)")
    time.sleep(2)
    hist = ToastNotificationManager.history.get_history_with_id(a.aumid)
    log(f"history after {a.mode}: {[(x.tag, x.group) for x in hist]}")
    time.sleep(a.wait)


def cmd_remove(a) -> None:
    from winrt.windows.ui.notifications import ToastNotificationManager
    ToastNotificationManager.history.remove_grouped_tag_with_id(a.tag, a.group, a.aumid)
    hist = ToastNotificationManager.history.get_history_with_id(a.aumid)
    log(f"removed; history now {[(x.tag, x.group) for x in hist]}")


def shortcut_path(a) -> Path:
    root = os.environ["PROGRAMDATA"] if a.common else os.environ["APPDATA"]  # --common = per-machine {group}
    return Path(root) / "Microsoft/Windows/Start Menu/Programs" / f"{a.name}.lnk"


def cmd_mkshortcut(a) -> None:
    import pythoncom
    from win32com.propsys import propsys, pscon
    from win32com.shell import shell
    link = pythoncom.CoCreateInstance(shell.CLSID_ShellLink, None, pythoncom.CLSCTX_INPROC_SERVER,
                                      shell.IID_IShellLink)
    link.SetPath(a.target)
    link.SetArguments(a.args)
    link.SetWorkingDirectory(str(Path(a.target).parent))
    if a.icon:
        link.SetIconLocation(a.icon, 0)
    store = link.QueryInterface(propsys.IID_IPropertyStore)
    store.SetValue(pscon.PKEY_AppUserModel_ID, propsys.PROPVARIANTType(a.aumid))
    store.Commit()
    p = shortcut_path(a)
    link.QueryInterface(pythoncom.IID_IPersistFile).Save(str(p), 0)
    log(f"shortcut {p} -> {a.target} {a.args} aumid={a.aumid}")


def read_shortcut_aumid(p: Path) -> str | None:
    """What C1a's start-up check would do: read PKEY_AppUserModel_ID back from the .lnk."""
    from win32com.propsys import propsys, pscon
    store = propsys.SHGetPropertyStoreFromParsingName(str(p))
    return store.GetValue(pscon.PKEY_AppUserModel_ID).GetValue()


def cmd_rmshortcut(a) -> None:
    p = shortcut_path(a)
    if p.exists():
        log(f"shortcut aumid read back = {read_shortcut_aumid(p)!r}")
        p.unlink()
    log(f"removed {p}")


def cmd_reg(a) -> None:
    import winreg
    k = winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"Software\Classes\AppUserModelId\{a.aumid}")
    winreg.SetValueEx(k, "DisplayName", 0, winreg.REG_SZ, a.name)
    if a.icon:
        winreg.SetValueEx(k, "IconUri", 0, winreg.REG_SZ, a.icon)
    log(f"registered HKCU AppUserModelId\\{a.aumid} DisplayName={a.name} IconUri={a.icon}")


def cmd_unreg(a) -> None:
    import winreg
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, rf"Software\Classes\AppUserModelId\{a.aumid}")
        log("unregistered")
    except FileNotFoundError:
        log("nothing to unregister")


def cmd_regproto(a) -> None:
    """HKCU Software/Classes/nstspike: what a protocol-activated toast needs (installer [Registry] in real life)."""
    import winreg
    k = winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\nstspike")
    winreg.SetValueEx(k, "", 0, winreg.REG_SZ, "URL:NST toast spike")
    winreg.SetValueEx(k, "URL Protocol", 0, winreg.REG_SZ, "")
    c = winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\nstspike\shell\open\command")
    winreg.SetValueEx(c, "", 0, winreg.REG_SZ, f'"{a.target}" --aumid={a.aumid} "%1"')
    log(f"protocol nstspike -> {a.target}")


def cmd_unregproto(a) -> None:
    import winreg
    for sub in (r"nstspike\shell\open\command", r"nstspike\shell\open", r"nstspike\shell", "nstspike"):
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, "Software\\Classes\\" + sub)
        except FileNotFoundError:
            pass
    log("protocol nstspike removed")


def cmd_uss(a) -> None:
    import psutil  # noqa: F401  (measure psutil first so it is not counted)
    b = uss_mb()
    t0 = time.perf_counter()
    import winrt.windows.foundation  # noqa: F401  (already loaded by the app today)
    f = uss_mb()
    t1 = time.perf_counter()
    import winrt.windows.data.xml.dom  # noqa: F401
    import winrt.windows.ui.notifications  # noqa: F401
    t2 = time.perf_counter()
    m = uss_mb()
    setting_of(notifier_for(a.aumid))
    s = uss_mb()
    log(f"USS base={b:.2f} +foundation={f - b:.2f}MB ({(t1 - t0) * 1000:.0f} ms) "
        f"+notifications+xml={m - f:.2f}MB ({(t2 - t1) * 1000:.0f} ms) +first notifier={s - m:.2f}MB")


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("cmd")
    p.add_argument("--aumid", default=DEFAULT_AUMID)
    p.add_argument("--explicit", action="store_true", help="SetCurrentProcessExplicitAppUserModelID first")
    p.add_argument("--tag", default="outage-1")
    p.add_argument("--group", default="connection")
    p.add_argument("--title", default="Internet connection lost")
    p.add_argument("--body", default="Since 14:02 - the router answers, 1.1.1.1 does not.")
    p.add_argument("--launch", default="action=open")
    p.add_argument("--protocol", default=None)
    p.add_argument("--no-action", action="store_true")
    p.add_argument("--wait", type=float, default=30)
    p.add_argument("--gap", type=float, default=6)
    p.add_argument("--mode", default="replace", choices=["replace", "remove"])
    p.add_argument("--silent", action="store_true")
    p.add_argument("--exit-after-show", action="store_true")
    p.add_argument("--name", default="NST Toast Spike")
    p.add_argument("--target", default=sys.executable)
    p.add_argument("--args", default="")
    p.add_argument("--icon", default="")
    p.add_argument("--common", action="store_true")
    a, _unknown = p.parse_known_args()
    if a.cmd.startswith("nstspike:"):  # protocol activation lands here as argv[1]
        log(f"PROTOCOL LAUNCH argv={sys.argv[1:]}")
        return
    globals()[f"cmd_{a.cmd}"](a)


if __name__ == "__main__":
    main()
