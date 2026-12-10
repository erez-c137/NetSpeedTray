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


def _cmdline() -> str:
    """The PowerShell command line ClearNotifications builds, Pascal quoting undone."""
    m = re.search(r"^\s*CmdLine := '(.*)';\s*$", _pascal("ClearNotifications"), re.M)
    assert m, "PowerShell command line not found"
    return m.group(1).replace("''", "'")


def test_uninstall_clears_before_the_keys_and_files_go():
    """usUninstall runs after InitializeUninstall (the app is closed) and before Inno removes any
    file or the uninsdeletekey keys - the AUMID must still be registered when its history is cleared."""
    step = _pascal("CurUninstallStepChanged")
    assert "CurUninstallStep = usUninstall" in step and "ClearNotifications()" in step


def test_it_clears_the_apps_own_aumid_with_the_system_powershell():
    body = _pascal("ClearNotifications")
    assert "Exe := ExpandConstant('{sys}\\WindowsPowerShell\\v1.0\\powershell.exe');" in body
    assert "WinCreateProcess(Exe, CmdLine," in body
    assert "{app}" not in "\n".join(ln for ln in body.splitlines() if not ln.lstrip().startswith("//"))
    cmd = _cmdline()
    assert cmd.startswith('"\' + Exe + \'" -NoProfile -NonInteractive -Command "'), cmd
    # No -ExecutionPolicy: it does not apply to -Command, and an elevated hidden PowerShell with
    # "-ExecutionPolicy Bypass" is what endpoint protection flags.
    assert "executionpolicy" not in cmd.lower() and "-ep " not in cmd.lower()
    assert "[Windows.UI.Notifications.ToastNotificationManager]::History.Clear('{#MyAppAUMID}')" in cmd
    assert f'#define MyAppAUMID "{constants.app.APP_USER_MODEL_ID}"' in _iss()


def test_it_is_hard_bounded_and_never_fails_the_uninstall():
    """A wait on the process handle with a deadline - no WMI poll, no Exec wait without a timeout -
    and window messages pumped meanwhile (the progress window never reads "Not responding")."""
    body = _pascal("ClearNotifications")
    assert "WinWaitForSingleObject(Pi.hProcess, 50)" in body
    assert "WinGetTickCount() - Started >= {#ClearToastsTimeoutSec} * 1000" in body
    assert "WinPeekMessage(" in body and "WinDispatchMessage(" in body
    assert "CreateOleObject" not in body and "Exec(" not in body and "ewWaitUntilTerminated" not in body
    assert "timed out" in body and "CloseHandle(Pi.hProcess)" in body and "CloseHandle(Pi.hThread)" in body
    assert "except" in body and "Abort" not in body and "RaiseException" not in body
    assert 0 < int(re.search(r'#define ClearToastsTimeoutSec "(\d+)"', _iss()).group(1)) <= 30


def test_the_command_really_runs_in_powershell():
    """The command line parses and the WinRT type loads in Windows PowerShell 5.1, 64- and 32-bit (a
    32-bit Setup's {sys} is redirected to SysWOW64). History.Clear is swapped for a harmless read, so
    nothing on this PC is cleared."""
    for ps in (r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
               r"C:\Windows\SysWOW64\WindowsPowerShell\v1.0\powershell.exe"):
        if not Path(ps).exists():
            continue
        cmd = (_cmdline().replace("::History.Clear('{#MyAppAUMID}')", "::History.GetType().Name")
               .replace("' + Exe + '", ps))
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        assert r.returncode == 0 and r.stdout.strip() == "ToastNotificationHistory", (ps, r.stdout + r.stderr)
