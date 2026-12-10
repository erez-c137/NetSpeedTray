"""Uninstall clears NetSpeedTray's toasts from the Action Center (VM 2026-12-10, F2).

The last "Back online" toast outlived an uninstall, and a click on it opened Windows' "Get an app to
open this 'netspeedtray' link" dialog. setup.iss now clears the AUMID's notification history at
usUninstall - before the AUMID / protocol keys go - through the system PowerShell (never {app}'s exe,
which an elevated uninstaller must not run), bounded and never fatal.
"""
import re
import subprocess
from pathlib import Path

import pytest

from netspeedtray import constants

_REPO = Path(__file__).resolve().parents[4]


def _iss() -> str:
    return (_REPO / "build" / "setup.iss").read_text(encoding="utf-8")


def _pascal(name: str) -> str:
    iss = _iss()
    m = re.search(rf"^(procedure|function) {name}\(", iss, re.M)
    assert m, f"{name} not found in setup.iss"
    return iss[m.start():iss.index("\nend;", m.start())]


def _ps_params() -> str:
    """The PowerShell argument string ClearNotifications passes, Pascal quoting undone."""
    m = re.search(r"^\s*'(-NoProfile[^\n]*)',\s*$", _pascal("ClearNotifications"), re.M)
    assert m, "PowerShell parameters not found"
    return m.group(1).replace("''", "'")


def test_uninstall_clears_before_the_keys_and_files_go():
    """usUninstall runs after InitializeUninstall (the app is closed) and before Inno removes any
    file or the uninsdeletekey keys - the AUMID must still be registered when its history is cleared."""
    step = _pascal("CurUninstallStepChanged")
    assert "CurUninstallStep = usUninstall" in step and "ClearNotifications()" in step


def test_it_clears_the_apps_own_aumid_with_the_system_powershell():
    body = _pascal("ClearNotifications")
    assert "Exec(ExpandConstant('{sys}\\WindowsPowerShell\\v1.0\\powershell.exe')," in body
    assert "{app}" not in "\n".join(ln for ln in body.splitlines() if not ln.lstrip().startswith("//"))
    params = _ps_params()
    assert params.startswith("-NoProfile -NonInteractive -ExecutionPolicy Bypass -Command ")
    assert "[Windows.UI.Notifications.ToastNotificationManager]::History.Clear('{#MyAppAUMID}')" in params
    assert f'#define MyAppAUMID "{constants.app.APP_USER_MODEL_ID}"' in _iss()


def test_it_is_bounded_and_never_fails_the_uninstall():
    body = _pascal("ClearNotifications")
    assert "SW_HIDE, ewNoWait, ResultCode)" in body and "ewWaitUntilTerminated" not in body
    assert "{#ClearToastsTimeoutSec} * 1000" in body
    assert "except" in body and "Abort" not in body and "RaiseException" not in body
    assert 0 < int(re.search(r'#define ClearToastsTimeoutSec "(\d+)"', _iss()).group(1)) <= 30
    # The poll looks for exactly that process.
    assert "History.Clear" in _pascal("ClearToastsRunning") and "powershell.exe" in _pascal("ClearToastsRunning")


def test_the_command_really_runs_in_powershell():
    """The parameters parse and the WinRT type loads in Windows PowerShell 5.1 (History.Clear swapped
    for a harmless read, so nothing on this PC is cleared)."""
    params = _ps_params().replace("::History.Clear('{#MyAppAUMID}')", "::History.GetType().Name")
    ps = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
    if not Path(ps).exists():
        pytest.skip("no Windows PowerShell")
    r = subprocess.run(f'"{ps}" {params}', capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and r.stdout.strip() == "ToastNotificationHistory", r.stdout + r.stderr
