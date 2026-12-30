"""
The shutdown / activate channel finds the widget in a raised Z-band (VM pass 4, bug 2).

EnumWindows does not list windows above the desktop band. A widget left in band 6 with its taskbar
(auto-hide bar after Start) vanished from it: ``--shutdown`` reported no instance, a second launch
could not bring it back and Setup's graceful close would have found nothing and fallen back to
taskkill. The senders now also walk every top-level window with FindWindowExW.
"""
import re
import types
from pathlib import Path

from netspeedtray import constants
from netspeedtray.core import shutdown_channel as sc

BAND1 = [0x10, 0x20]
BAND6 = [0x60]            # the widget, in band 6: EnumWindows skips it


def _fake_user32(order):
    def enum_windows(cb, _lparam):
        for h in BAND1:
            cb(h, 0)
        return True

    def find_window_ex(parent, after, cls, title):
        assert parent is None and cls is None and title is None
        i = 0 if not after else order.index(after) + 1
        return order[i] if i < len(order) else None
    return types.SimpleNamespace(EnumWindows=enum_windows, FindWindowExW=find_window_ex)


def test_a_marked_window_in_a_raised_band_is_found(monkeypatch):
    monkeypatch.setattr(sc, "_user32", _fake_user32([0x10, 0x60, 0x20]))
    monkeypatch.setattr(sc, "_has_target_prop", lambda h: h == 0x60)
    monkeypatch.setattr(sc, "_window_pid", lambda h: 4242)
    assert sc.find_running_instances() == [(0x60, 4242)]


def test_the_walk_lists_each_window_once_and_ends(monkeypatch):
    monkeypatch.setattr(sc, "_user32", _fake_user32([0x10, 0x60, 0x20]))
    assert sorted(sc._enum_top_level_windows()) == [0x10, 0x20, 0x60]


def test_a_failing_walk_keeps_what_enum_windows_found(monkeypatch):
    fake = _fake_user32([])

    def boom(*a):
        raise OSError("walk failed")
    fake.FindWindowExW = boom
    monkeypatch.setattr(sc, "_user32", fake)
    assert sc._enum_top_level_windows() == BAND1


def test_a_real_window_is_found_by_the_walk_alone(monkeypatch):
    """Real Win32: the FindWindowExW walk by itself lists a window this process creates."""
    import win32gui
    hwnd = win32gui.CreateWindowEx(0, "STATIC", "nst-walk-test", 0, 0, 0, 1, 1, 0, 0, 0, None)
    real = sc._user32
    try:
        monkeypatch.setattr(sc, "_user32", types.SimpleNamespace(
            EnumWindows=lambda cb, lp: True, FindWindowExW=real.FindWindowExW))
        assert hwnd in sc._enum_top_level_windows()
    finally:
        win32gui.DestroyWindow(hwnd)


def _walk_with_a_window_destroyed_mid_walk(order, destroyed):
    """FindWindowExW over ``order``; each window in ``destroyed`` is gone by the time the walk asks for
    the window after it: NULL with ERROR_INVALID_WINDOW_HANDLE, as Windows answers (probed 2026-12-30)."""
    import ctypes
    live = list(order)
    calls = []

    def find_window_ex(parent, after, cls, title):
        calls.append(after)
        if after in destroyed:
            if after in live:
                live.remove(after)
            ctypes.set_last_error(1400)
            return None
        i = 0 if not after else live.index(after) + 1
        return live[i] if i < len(live) else None
    fake = types.SimpleNamespace(EnumWindows=lambda cb, lp: True, FindWindowExW=find_window_ex)
    return fake, calls


def test_a_window_destroyed_under_the_walk_restarts_it_once_from_the_top(monkeypatch):
    # 0x60 (the walk stands on it) is destroyed: the walk must still reach 0x70, the raised widget.
    fake, calls = _walk_with_a_window_destroyed_mid_walk([0x10, 0x60, 0x20, 0x70], destroyed={0x60})
    monkeypatch.setattr(sc, "_user32", fake)
    found = sc._enum_top_level_windows()
    assert 0x70 in found and found.count(0x10) == 1 and found.count(0x60) == 1
    assert calls.count(None) == 2                     # the first look, and one restart


def test_the_walk_restarts_only_once(monkeypatch):
    fake, calls = _walk_with_a_window_destroyed_mid_walk([0x10, 0x60, 0x20, 0x70], destroyed={0x60, 0x20})
    monkeypatch.setattr(sc, "_user32", fake)
    found = sc._enum_top_level_windows()
    assert calls.count(None) == 2 and 0x70 not in found   # a second loss ends it (EnumWindows backs it up)


def test_windows_answers_a_destroyed_after_window_with_invalid_handle():
    """The premise, on real Win32: NULL + 1400 for a destroyed hWndChildAfter, NULL + 0 at the end."""
    import ctypes
    import win32gui
    hwnd = win32gui.CreateWindowEx(0, "STATIC", "nst-walk-test", 0, 0, 0, 1, 1, 0, 0, 0, None)
    win32gui.DestroyWindow(hwnd)
    ctypes.set_last_error(0)
    assert not sc._user32.FindWindowExW(None, hwnd, None, None)
    assert ctypes.get_last_error() == 1400


def _iss_code() -> str:
    iss = (Path(__file__).resolve().parents[4] / "build" / "setup.iss").read_text(encoding="utf-8")
    return iss, iss[iss.index("[Code]"):]


def test_setup_walks_every_top_level_window_too():
    iss, code = _iss_code()
    assert "external 'FindWindowExW@user32.dll stdcall'" in code
    body = code[code.index("function TryGracefulClose"):]
    body = body[:body.index("Count := GetArrayLength(ShutdownWnds);")]
    assert "WinEnumWindows(CreateCallback(@CollectShutdownTarget), 0);" in body
    assert re.search(r"Wnd := WinFindWindowEx\(0, Prev, 0, 0\);", body)
    assert "CollectShutdownTarget(Wnd, 0);" in body
    cap = re.search(r'#define ShutdownWalkCap "(\d+)"', iss)
    assert cap and int(cap.group(1)) == constants.app.TOP_LEVEL_WINDOW_WALK_CAP
    assert "while Steps < {#ShutdownWalkCap} do" in body


def test_setup_restarts_its_walk_once_when_the_window_it_stands_on_is_destroyed():
    _iss, code = _iss_code()
    assert "external 'SetLastError@kernel32.dll stdcall'" in code
    body = code[code.index("function TryGracefulClose"):]
    body = body[:body.index("Count := GetArrayLength(ShutdownWnds);")]
    loop = body[body.index("while Steps < {#ShutdownWalkCap} do"):]
    assert loop.index("WinSetLastError(0);") < loop.index("Wnd := WinFindWindowEx(0, Prev, 0, 0);")
    assert re.search(r"if \(Wnd = 0\) and \(Prev <> 0\) and \(not Restarted\) and \(DLLGetLastError\(\) = 1400\) then",
                     loop)
    restart = loop[loop.index("Restarted := True;"):loop.index("Continue;")]
    assert "Prev := 0;" in restart
    # the cap counts every step, the restarted ones too
    assert loop.index("Steps := Steps + 1;") < loop.index("Continue;")
