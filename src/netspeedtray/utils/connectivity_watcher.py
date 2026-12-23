"""ConnectivityWatcher - Windows' own "is there internet?" verdict, for the connection state (2.3 §1.2).

Owned by the stats worker thread (MTA), with its OWN NetworkStatusChanged subscription, so it runs
whether or not the network-name readout (``show_network_identity``) is on. Reads only
``GetInternetConnectionProfile()`` and its ``GetNetworkConnectivityLevel()`` - never
``GetConnectionProfiles()`` (Hyper-V / WSL vEthernet profiles are always LocalAccess) - plus the
profile's adapter + network ids (the "same network" of the edge rule) and, on a network change only,
the two registry values that switch Windows' active probing off (the stand-down). Reading sends
nothing on the network: it is NLM's cached state (S6, pktmon-verified).

Re-read on a NetworkStatusChanged notification and at least every WINDOWS_REFRESH_SEC (~1.5 ms a
read). Callbacks only set an Event; every WinRT call, the subscription and its teardown run on the
owning worker, and WinRT is only called once that subscription is live. ``close`` must run on that
thread.

Process invariant (shared with NetworkIdentityMonitor): pywinrt caches activation factories for the
whole process, and the cache goes stale once every COM apartment in the process has been torn down -
the next WinRT call then crashes with an access violation. So some other apartment must stay alive
for the process lifetime: in the app that is Qt's main-thread STA; under pytest the session fixture
``_process_com_apartment`` (tests/conftest.py) holds one.
"""
import logging
import sys
import threading
import time
from typing import Optional, Tuple

from netspeedtray import constants
from netspeedtray.core.connection_state import WindowsVerdict
from netspeedtray.utils.network_identity_monitor import _subscribe_network_changes
from netspeedtray.utils.network_utils import _get_network_information

logger = logging.getLogger("NetSpeedTray.ConnectivityWatcher")


def read_internet_profile() -> Tuple[Optional[int], Optional[str]]:
    """(level, profile_key) of Windows' INTERNET profile; (None, None) when it has none (cable out,
    Wi-Fi off). Raises when WinRT itself fails."""
    profile = _get_network_information().get_internet_connection_profile()
    if profile is None:
        return None, None
    level = int(profile.get_network_connectivity_level())
    key = None
    try:
        adapter = profile.network_adapter
        if adapter is not None:
            item = adapter.network_item
            network = item.network_id if item is not None else None
            key = f"{adapter.network_adapter_id}/{network}"
    except Exception as e:
        logger.debug("Internet profile's network id unavailable: %s", e)
    return level, key


def _read_hklm_dword(path: str, name: str) -> Optional[int]:
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path, 0, winreg.KEY_READ) as key:
            value, kind = winreg.QueryValueEx(key, name)
    except OSError:
        return None
    if kind != winreg.REG_DWORD:
        return None
    return int(value)


def read_probing_disabled() -> bool:
    """Windows' active connectivity probing is off - ``EnableActiveProbing`` = 0 or the policy
    ``NoActiveProbe`` = 1 (HKLM, readable unelevated). Then its verdict is not trusted (S6 §4)."""
    if sys.platform != "win32":
        return False
    c = constants.network.connection
    return (_read_hklm_dword(c.PROBING_KEY, c.PROBING_VALUE) == 0
            or bool(_read_hklm_dword(c.PROBING_POLICY_KEY, c.PROBING_POLICY_VALUE)))


class ConnectivityWatcher:
    """``read()`` once per stats tick; unchanged ticks return the cached verdict without calling
    Windows. Re-enabling after ``close()`` starts fresh."""

    _subscribe_warned = False   # the failed subscription is logged at WARNING once per process

    def __init__(self, *, reader=None, subscribe=None, stand_down_reader=None, clock=None):
        self._reader = reader or read_internet_profile
        self._subscribe = subscribe or _subscribe_network_changes
        self._stand_down_reader = stand_down_reader or read_probing_disabled
        self._clock = clock or time.monotonic
        self._dirty = threading.Event()
        self._verdict: Optional[WindowsVerdict] = None
        self._stand_down: Optional[bool] = None
        self._last_refresh = float("-inf")
        self._next_subscribe = float("-inf")
        self._unsubscribe = None

    @property
    def subscribed(self) -> bool:
        return self._unsubscribe is not None

    def _on_network_changed(self, _sender):
        self._dirty.set()

    def read(self) -> Optional[WindowsVerdict]:
        """The current verdict, or None when it could not be read."""
        now = self._clock()
        refresh_sec = constants.network.connection.WINDOWS_REFRESH_SEC
        if self._unsubscribe is None and now >= self._next_subscribe:
            self._next_subscribe = now + refresh_sec
            try:
                self._unsubscribe = self._subscribe(self._on_network_changed)
            except Exception as e:
                # Without it Windows' verdict is never read (see the None below): say so once, loudly
                # enough to be in a user's log (2.3: a wrong-apartment worker hid this at debug).
                if not ConnectivityWatcher._subscribe_warned:
                    ConnectivityWatcher._subscribe_warned = True
                    logger.warning("Network change notifications unavailable; Windows' connectivity "
                                   "verdict will not be read: %s", e)
                else:
                    logger.debug("Network change notifications unavailable: %s", e)
        if self._unsubscribe is None:
            # No subscription (not Windows, or WinRT unavailable): without change notifications a
            # verdict could outlive the network it was read on, so report none; the subscription is
            # retried at the safety interval. (This gate is not what keeps WinRT from crashing -
            # that is the process-wide apartment invariant in the module docstring.)
            self._verdict = None
            return None
        dirty = self._dirty.is_set()
        if dirty or now - self._last_refresh >= refresh_sec:   # -inf until the first read
            self._dirty.clear()   # BEFORE reading, so a change during the read is not lost
            self._last_refresh = now
            if dirty or self._stand_down is None:
                try:
                    self._stand_down = bool(self._stand_down_reader())
                except Exception as e:
                    logger.debug("Probing registry values unreadable: %s", e)
                    self._stand_down = False
            try:
                level, key = self._reader()
                self._verdict = WindowsVerdict(level, key, bool(self._stand_down))
            except Exception as e:
                logger.debug("Windows connectivity verdict unavailable: %s", e)
                self._verdict = None
        return self._verdict

    def close(self):
        unsubscribe, self._unsubscribe = self._unsubscribe, None
        if unsubscribe is not None:
            try:
                unsubscribe()
            except Exception as e:
                logger.debug("Network change notification cleanup failed: %s", e)
        self._verdict = None
        self._stand_down = None
        self._dirty.clear()
        self._last_refresh = float("-inf")
        self._next_subscribe = float("-inf")
