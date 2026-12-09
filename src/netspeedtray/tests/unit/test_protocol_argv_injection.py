"""C1a review fix 1 (HIGH): a `netspeedtray:` URI cannot inject command-line flags.

The installer registers `"...\\NetSpeedTray.exe" "%1"` and Windows does not escape a `"` inside %1,
so `netspeedtray:open" --shutdown "` reaches us as separate, real flags. monitor.py drops every
argument after a protocol URI before anything reads sys.argv. These tests split the payloads with
Windows' own CommandLineToArgvW (the same rule the CRT uses for sys.argv), using the command template
read from build/setup.iss, and run the result through the real argv consumers.
"""
import ctypes
import os
import re
import subprocess
import sys
import textwrap
from ctypes import wintypes
from pathlib import Path

import pytest

import monitor
from netspeedtray import constants
from netspeedtray.core import shutdown_channel
from netspeedtray.core.update_applier import run_apply_update_cli
from netspeedtray.utils import export_cli

_REPO = Path(__file__).resolve().parents[4]
_SRC = _REPO / "src"
_EXE = r"C:\Program Files\NetSpeedTray\NetSpeedTray.exe"

PAYLOADS = [
    'netspeedtray:open" --shutdown "',
    'netspeedtray:open" --shutdown --timeout 1 "',
    'netspeedtray:history?outage=1" --export-csv --out C:\\Users\\Public "',
    'netspeedtray:open" --apply-update C:\\evil --staged-dir C:\\evil "',
    'NetSpeedTray:open" --relaunch "',
    'NETSPEEDTRAY:open" -platform offscreen "',
]


def _split(cmdline: str) -> list:
    fn = ctypes.windll.shell32.CommandLineToArgvW
    fn.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
    fn.restype = ctypes.POINTER(wintypes.LPWSTR)
    n = ctypes.c_int()
    arr = fn(cmdline, ctypes.byref(n))
    try:
        return [arr[i] for i in range(n.value)]
    finally:
        ctypes.windll.kernel32.LocalFree(arr)


def _registered_command(uri: str) -> str:
    """The command line Windows builds from setup.iss's shell\\open\\command for this URI."""
    iss = (_REPO / "build" / "setup.iss").read_text(encoding="utf-8")
    m = re.search(r'Subkey: "Software\\Classes\\\{#MyAppUriScheme\}\\shell\\open\\command";.*?'
                  r'ValueData: "(.*?)"\s*$', iss, re.M)
    assert m, "protocol command not found in setup.iss"
    template = m.group(1).replace('""', '"')
    template = template.replace("{app}\\{#MyAppExeName}", _EXE)
    return template.replace("%1", uri)


@pytest.mark.parametrize("uri", PAYLOADS)
def test_payload_really_injects_without_the_strip(uri):
    """Guard on the test itself: the payload does split into extra arguments."""
    assert len(_split(_registered_command(uri))) > 2


@pytest.mark.parametrize("uri", PAYLOADS)
def test_strip_leaves_only_the_uri(uri):
    argv = monitor._strip_protocol_argv(_split(_registered_command(uri)))
    assert len(argv) == 2
    assert argv[1].lower().startswith("netspeedtray:")


@pytest.mark.parametrize("uri", PAYLOADS)
def test_no_headless_consumer_sees_a_flag(uri):
    argv = monitor._strip_protocol_argv(_split(_registered_command(uri)))
    args = argv[1:]
    assert monitor._arm_shutdown_deadline(args, exit_fn=lambda c: None) is None
    assert "--shutdown" not in args
    assert export_cli._parse(args) is None
    assert run_apply_update_cli(args) is None
    assert not any(flag in " ".join(args) for flag in monitor._HEADLESS_FLAGS)


def test_injected_relaunch_does_not_become_a_relaunch():
    argv = monitor._strip_protocol_argv(_split(_registered_command('NetSpeedTray:open" --relaunch "')))
    assert shutdown_channel.activation_kind(argv[1:]) == constants.app.ACTIVATE_WPARAM_SHOW_HISTORY


def test_ordinary_launches_are_untouched():
    for argv in (["x.exe", "--shutdown", "--timeout", "3"], ["x.exe", "--export-csv", "--out", "d"],
                 ["x.exe"], ["x.exe", "--relaunch", "netspeedtray:open"]):
        assert monitor._strip_protocol_argv(list(argv)) == argv


def test_prefix_matches_the_registered_scheme():
    assert monitor._URI_SCHEME_PREFIX == constants.app.URI_SCHEME + ":"


def test_strip_runs_before_any_other_argv_read():
    src = (_SRC / "monitor.py").read_text(encoding="utf-8")
    strip_call = src.index("\n_strip_protocol_argv(_sys.argv)")
    code = re.sub(r"#[^\n]*", lambda m: " " * len(m.group(0)), src)   # comments out, offsets kept
    first_read = min(m.start() for m in re.finditer(r"(?<![_\w])sys\.argv\b", code))
    assert strip_call < first_read
    assert strip_call < code.index("_arm_shutdown_deadline(sys.argv")
    assert strip_call < code.index("crash_log")


def test_nothing_reads_the_raw_command_line():
    hits = []
    for p in (_SRC / "netspeedtray").rglob("*.py"):
        if "tests" in p.parts:
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        if re.search(r"GetCommandLine|CommandLineToArgv|orig_argv|\.arguments\(\)", text):
            hits.append(p.name)
    assert hits == []


def test_injected_shutdown_never_runs_as_main(tmp_path):
    """End to end through monitor.py as __main__: the shutdown CLI is stubbed to report, and the GUI
    imports are stubbed to stop the process, so nothing reaches a running NetSpeedTray."""
    argv = _split(_registered_command('netspeedtray:open" --shutdown --timeout 1 "'))
    script = textwrap.dedent(f"""
        import sys, types, runpy
        sys.path.insert(0, {str(_SRC)!r})
        import netspeedtray.core.shutdown_channel as sc
        def _stub():
            print("SHUTDOWN-RAN"); return 0
        sc.run_shutdown_cli = _stub
        widget = types.ModuleType("netspeedtray.views.widget")
        def _stop(name):
            print("GUI-PATH"); sys.stdout.flush(); raise SystemExit(77)
        widget.__getattr__ = _stop
        sys.modules["netspeedtray.views.widget"] = widget
        sys.argv = {argv!r}
        runpy.run_path({str(_SRC / "monitor.py")!r}, run_name="__main__")
    """)
    env = dict(os.environ, APPDATA=str(tmp_path), PYTHONIOENCODING="utf-8")
    r = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True,
                       env=env, timeout=120)
    assert "SHUTDOWN-RAN" not in r.stdout, r.stdout + r.stderr
    assert "GUI-PATH" in r.stdout, r.stdout + r.stderr
    assert r.returncode == 77
