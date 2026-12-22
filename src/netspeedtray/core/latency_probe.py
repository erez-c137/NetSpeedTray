"""
LatencyProbe - a small background thread that measures network latency.

Privacy-first design (owner decision): it pings the **default gateway** by default - a LAN probe that
never leaves your network - and ONLY pings a public anchor (e.g. 1.1.1.1, for latency to the internet)
when the user explicitly opts in. ICMP uses the Windows ICMP helper API (IcmpSendEcho) via ctypes, so
it needs NO admin and spawns no subprocess. Each 3 s cycle sends a BURST of BURST_SIZE (4) echoes per
hop, BURST_SPACING_MS (100 ms) apart, each with its own 1000 ms timeout (~1.3 packets/s of ~80 bytes per
hop); a hop's RTT is the median of the burst's replies and its loss is lost/sent, so loss% resolves
0.6% steps over the ~2 min live window - real for the ISP-dispute use-case. Runs on its OWN QThread so a
timeout never blocks the stats poll. Every wait inside a cycle is interruptible and stop() is checked
before every echo (and before the anchor burst and its DNS resolve), so after stop() at most the one
echo already in flight completes (<= its 1 s timeout) and no new packet is sent. The same holds for
the ``latency_enabled`` master switch, which is read live before every echo: turning Latency off in
Settings ends the probe (gateway and public host alike) without waiting for a restart. Emits `latency_ready(LatencySample)`; the widget persists it (latency_gw / latency_anchor RTTs plus
the latency_gw_timeout / latency_anchor_timeout loss series) and keeps one live loss window per hop for
the Monitor's latency pill.

The attribution rule - which hop a loss belongs to - is written ONCE here (`attribute_loss`) and reused
by every reader that explains a loss (the on-demand connection check, 2.2 D3):
  * loss at the gateway  = your Wi-Fi / LAN;
  * loss on the anchor with a clean gateway = beyond your router (ISP or path);
  * a fully lost gateway burst means the anchor cannot be reached either, so that cycle's anchor
    burst is SKIPPED and recorded as fully lost (BURST_SIZE sent, BURST_SIZE lost). Anchor loss >= gateway loss by construction - but only while the
    gateway has answered within the last GATEWAY_REPLY_RECENT_CYCLES cycles. A gateway that never
    answers ICMP proves nothing about the link, so the anchor is then probed (and attributed) normally.
"""
from __future__ import annotations

import contextlib
import ctypes
import logging
import socket
import statistics
import struct
import sys
import threading
import time
from collections import deque
from ctypes import wintypes
from dataclasses import dataclass
from typing import Any, Callable, Deque, Dict, Iterator, Optional, Tuple

from PyQt6.QtCore import QThread, pyqtSignal

from netspeedtray import constants

logger = logging.getLogger("NetSpeedTray.LatencyProbe")


# --- the sample, the hops, and the attribution rule ------------------------------------------------
HOP_GATEWAY = "gateway"
HOP_ANCHOR = "anchor"

LOSS_NONE = "none"                          # neither hop lost anything
LOSS_LOCAL = "local"                        # the gateway lost it: Wi-Fi / LAN
LOSS_BEYOND_ROUTER = "beyond_router"        # clean gateway, lossy anchor: ISP or path
LOSS_LOCAL_AND_BEYOND = "local_and_beyond"  # both, and the anchor lost more than the gateway explains
LOSS_UNKNOWN = "unknown"                    # the gateway never answered: where the loss is can't be told
LOSS_NO_CONNECTION = "no_connection"        # the link itself is down: nothing gets through at all

# link_state() - is there a working link to the router? (psutil's adapter state; no packets sent)
LINK_UP = "up"
LINK_DOWN = "down"          # the router's adapter has no link, or no adapter has one at all
LINK_UNKNOWN = "unknown"    # can't tell (no adapter on the router's subnet: PPPoE, some VPNs)

VERDICT_GOOD = "good"
VERDICT_OK = "ok"
VERDICT_SLOW = "slow"


@dataclass(frozen=True)
class LatencySample:
    """One probe cycle. RTTs are ms - the MEDIAN of the burst's successful replies (None = no reply at
    all). `*_timed_out` = that hop's whole burst was lost. `*_sent` / `*_lost` count the burst's echoes;
    the persisted loss series is lost / sent. `anchor_enabled` says whether the public anchor was part
    of this cycle (the opt-in); when it was not, the anchor fields are None/False/0 and carry no loss.
    `anchor_skipped` marks the attribution rule's skip: the gateway burst was fully lost, so the anchor
    was not probed and counts as fully lost (`anchor_timed_out` is True, anchor_lost == anchor_sent).

    Counts left as None take the single-echo (pre-burst) shape: 1 sent, lost = the timed-out flag (the
    gateway counts as sent even without one, as before); the anchor 0/0 unless enabled."""
    gw_ms: Optional[float]
    anchor_ms: Optional[float]
    gw_timed_out: bool
    anchor_timed_out: bool = False
    anchor_enabled: bool = False
    anchor_skipped: bool = False
    gw_sent: Optional[int] = None
    gw_lost: Optional[int] = None
    anchor_sent: Optional[int] = None
    anchor_lost: Optional[int] = None
    # The gateway changed during this cycle and its burst lost echoes: those say nothing about the
    # link, so the gateway hop is NOT measured this cycle (no loss recorded, not a window cycle). The
    # anchor burst - when enabled - is still probed and recorded as usual.
    gw_excluded: bool = False
    # The connection is lost right now: a router that HAS answered (since it became the gateway) lost
    # this whole burst or vanished from the routing table, or no adapter has a link at all. The pill
    # reads this as "No connection" at once instead of averaging silence into a 2-minute loss window
    # (rc.2 VM session: a pulled cable left "Router: Good" up for ~2 min, then blank). A router that
    # has never answered ICMP proves nothing, so its silence never sets this.
    gw_link_lost: bool = False
    # The hop has answered at least once since the network last changed (the gateway: since it
    # became the gateway; the anchor: since the gateway last changed, for this host). A hop that has
    # not proves nothing by its silence - an ICMP-silent router, a network that blocks outbound
    # ping - so its loss is not persisted: "can't check", never a drop (2.2.3 F6). The live window
    # still sees it (attribute_loss reads LOSS_UNKNOWN for a silent gateway). Default True: the
    # single-echo / hand-built shape of older callers.
    gw_answered: bool = True
    anchor_answered: bool = True
    # The adapter itself has no link this cycle: no adapter but loopback is up (no route), or the
    # adapter on the router's subnet is down (its burst lost). link_state(): local state only, nothing
    # sent. The connection state's "disconnected" (2.3) reads it.
    link_down: bool = False
    # This cycle ended inside the wake-up quiet window (RESUME_QUIET_SEC after a resume, or the
    # probe's own sleep detector): a lossy burst was not measured because the PC is reconnecting.
    # The connection state reads it as "starting", never as a drop (2.3).
    quiet_window: bool = False

    def __post_init__(self) -> None:
        if self.gw_sent is None:
            object.__setattr__(self, "gw_sent", 1)
        if self.gw_lost is None:
            object.__setattr__(self, "gw_lost", 1 if self.gw_timed_out else 0)
        if self.anchor_sent is None:
            object.__setattr__(self, "anchor_sent", 1 if self.anchor_enabled else 0)
        if self.anchor_lost is None:
            object.__setattr__(self, "anchor_lost",
                               1 if (self.anchor_enabled and self.anchor_timed_out) else 0)

    @property
    def gw_loss_fraction(self) -> float:
        """lost / sent of the gateway burst (0.0 when nothing was sent - no gateway known, as before)."""
        return self.gw_lost / self.gw_sent if self.gw_sent else 0.0

    @property
    def anchor_loss_fraction(self) -> float:
        return self.anchor_lost / self.anchor_sent if self.anchor_sent else 0.0

    @property
    def gw_loss_to_record(self) -> Optional[float]:
        """The gateway loss fraction to PERSIST for this cycle, or None = the gateway was not measured
        and no row may be written. Nothing sent (no route / no gateway known) is not "0 % loss":
        a router outage that removes the default route used to persist 0.0 every 3 s, so history
        read healthy while the live pill said "No connection" (2.2.3 F5)."""
        if self.gw_excluded or not self.gw_sent or not self.gw_answered:
            return None
        return self.gw_loss_fraction

    @property
    def anchor_loss_to_record(self) -> Optional[float]:
        """The anchor's loss fraction to persist, or None (not part of this cycle / nothing sent /
        never answered since the network changed - F6)."""
        if not self.anchor_enabled or not self.anchor_sent or not self.anchor_answered:
            return None
        return self.anchor_loss_fraction


def headline_hop(anchor_enabled: bool) -> str:
    """The hop a single headline figure describes: the internet anchor when the user opted into the
    public probe, the gateway otherwise."""
    return HOP_ANCHOR if anchor_enabled else HOP_GATEWAY


def attribute_loss(gw_loss_pct: float, anchor_loss_pct: Optional[float],
                   gw_answered: bool = True, connection_lost: bool = False) -> str:
    """Where the loss happened, from each hop's loss % (anchor None = not probed). Reads the GATEWAY
    first so the internet is never blamed for loss the router already explains (anchor loss includes
    every gateway loss by construction - see the module docstring).

    ``gw_answered`` False = the gateway gave no reply at all over the span measured (many routers,
    mesh nodes and VPN gateways never answer ICMP). Its "loss" then proves nothing about Wi-Fi/LAN, so
    it is never blamed: a clean anchor still reads as no loss, anything else is LOSS_UNKNOWN.

    ``connection_lost`` True = the caller KNOWS the link is down (the router's adapter has no link, or
    a router that had been answering lost every echo): LOSS_NO_CONNECTION - a dead link is not a
    loss rate to attribute."""
    if connection_lost:
        return LOSS_NO_CONNECTION
    gw = float(gw_loss_pct or 0.0)
    an = None if anchor_loss_pct is None else float(anchor_loss_pct)
    if not gw_answered:
        return LOSS_NONE if an is not None and an <= 0 else LOSS_UNKNOWN
    if gw > 0:
        return LOSS_LOCAL_AND_BEYOND if an is not None and an > gw else LOSS_LOCAL
    if an is not None and an > 0:
        return LOSS_BEYOND_ROUTER
    return LOSS_NONE


def latency_verdict(ms: Optional[float], loss_pct: Optional[float]) -> str:
    """Good / OK / Slow for one hop - the rule the Overview pill shows and the connection check reuses.
    No RTT at all reads Slow; otherwise the worse of the ms and the loss decides."""
    lat = constants.network.latency
    loss = float(loss_pct or 0.0)
    if ms is None or loss >= lat.VERDICT_SLOW_LOSS_PCT or ms >= lat.VERDICT_SLOW_MS:
        return VERDICT_SLOW
    if ms >= lat.VERDICT_OK_MS or loss >= lat.VERDICT_OK_LOSS_PCT:
        return VERDICT_OK
    return VERDICT_GOOD


class LatencyLossWindows:
    """The live (~2 min) window per hop: (sent, lost, rtt_ms) per cycle. Independent deques: the gateway
    window takes every cycle, the anchor window only cycles where the anchor was part of the probe (and
    is reset when the user turns the public probe off, so a re-enable starts clean instead of reviving
    stale counts). Loss % = sum(lost) / sum(sent) over the window - 160 probes at 4 per burst, so 0.6%
    steps. It is None until a window holds LOSS_MIN_SAMPLES *cycles* (not probes)."""

    def __init__(self, maxlen: int = constants.network.latency.LIVE_LOSS_WINDOW,
                 min_samples: int = constants.network.latency.LOSS_MIN_SAMPLES) -> None:
        self.gw: Deque[Tuple[int, int, Optional[float]]] = deque(maxlen=maxlen)
        self.anchor: Deque[Tuple[int, int, Optional[float]]] = deque(maxlen=maxlen)
        self._min = max(1, int(min_samples))

    def add(self, sample: LatencySample) -> None:
        if not sample.gw_excluded:
            self.gw.append((int(sample.gw_sent), int(sample.gw_lost), sample.gw_ms))
        if sample.anchor_enabled:
            self.anchor.append((int(sample.anchor_sent), int(sample.anchor_lost), sample.anchor_ms))
        else:
            self.anchor.clear()

    def _pct(self, window) -> Optional[float]:
        if len(window) < self._min:
            return None
        sent = sum(s for s, _, _ in window)
        if sent <= 0:
            return None   # nothing sent for the whole window (no route): unknown, never "0 % loss"
        return round(sum(lost for _, lost, _ in window) / sent * 100.0, 1)

    @staticmethod
    def _last_ms(window) -> Optional[float]:
        for _, _, ms in reversed(window):
            if ms is not None:
                return ms
        return None

    @property
    def gw_loss(self) -> Optional[float]:
        return self._pct(self.gw)

    @property
    def anchor_loss(self) -> Optional[float]:
        return self._pct(self.anchor)

    def last_ms(self, hop: str) -> Optional[float]:
        """The most recent successful RTT of `hop` still inside its live window (None if none)."""
        return self._last_ms(self.anchor if hop == HOP_ANCHOR else self.gw)


# --- Windows ICMP helper (no admin, no subprocess) -------------------------------------------------
class _IP_OPTION_INFORMATION(ctypes.Structure):
    _fields_ = [("Ttl", ctypes.c_ubyte), ("Tos", ctypes.c_ubyte),
                ("Flags", ctypes.c_ubyte), ("OptionsSize", ctypes.c_ubyte),
                ("OptionsData", ctypes.c_void_p)]


class _ICMP_ECHO_REPLY(ctypes.Structure):
    _fields_ = [("Address", ctypes.c_uint32), ("Status", ctypes.c_uint32),
                ("RoundTripTime", ctypes.c_uint32), ("DataSize", ctypes.c_ushort),
                ("Reserved", ctypes.c_ushort), ("Data", ctypes.c_void_p),
                ("Options", _IP_OPTION_INFORMATION)]


_iphlp = None


def _iphlpapi():
    """Bind iphlpapi once with correct 64-bit-safe signatures (HANDLE truncation is the classic bug)."""
    global _iphlp
    if _iphlp is None:
        lib = ctypes.windll.iphlpapi
        lib.IcmpCreateFile.restype = wintypes.HANDLE
        lib.IcmpCloseHandle.argtypes = [wintypes.HANDLE]
        lib.IcmpSendEcho.restype = wintypes.DWORD
        lib.IcmpSendEcho.argtypes = [wintypes.HANDLE, ctypes.c_uint32, ctypes.c_char_p, wintypes.WORD,
                                     ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD]
        _iphlp = lib
    return _iphlp


def icmp_ping_ms(ip: str, timeout_ms: int = 1000) -> Optional[float]:
    """One ICMP echo to ``ip``. Returns round-trip ms, or None on timeout / unreachable / error."""
    try:
        lib = _iphlpapi()
        handle = lib.IcmpCreateFile()
        if not handle or handle == wintypes.HANDLE(-1).value:
            return None
        try:
            try:
                packed = socket.inet_aton(ip)                          # a dotted IPv4 literal
            except OSError:
                packed = socket.inet_aton(socket.gethostbyname(ip))    # resolve a hostname (e.g. cloudflare.com)
            dest = struct.unpack("<I", packed)[0]
            data = constants.network.latency.ECHO_PAYLOAD
            reply_size = ctypes.sizeof(_ICMP_ECHO_REPLY) + len(data) + 8
            reply_buf = ctypes.create_string_buffer(reply_size)
            n = lib.IcmpSendEcho(handle, dest, data, len(data), None, reply_buf, reply_size, int(timeout_ms))
            if n == 0:
                return None   # timeout / unreachable (this is the "loss" case)
            reply = ctypes.cast(reply_buf, ctypes.POINTER(_ICMP_ECHO_REPLY)).contents
            if reply.Status != 0:   # 0 == IP_SUCCESS
                return None
            return float(reply.RoundTripTime)
        finally:
            lib.IcmpCloseHandle(handle)
    except Exception:
        return None


def _resolve_ipv4(host: str) -> Optional[str]:
    """A dotted IPv4 for ``host`` (a literal passes straight through), or None if it does not resolve."""
    try:
        socket.inet_aton(host)
        return host
    except OSError:
        pass
    try:
        return socket.gethostbyname(host)
    except Exception:
        return None


@dataclass(frozen=True)
class BurstResult:
    """One hop's burst: the successful RTTs (ms) and how many echoes it counts as sent."""
    rtts: Tuple[float, ...]
    sent: int

    @property
    def lost(self) -> int:
        return self.sent - len(self.rtts)

    @property
    def ms(self) -> Optional[float]:
        """Median of the replies: stable against one outlier (min would flatter, mean would be dragged)."""
        return float(statistics.median(self.rtts)) if self.rtts else None


def _sleep_pause(seconds: float) -> bool:
    time.sleep(max(0.0, seconds))
    return True


def icmp_burst(host: str, count: int = constants.network.latency.BURST_SIZE,
               spacing_ms: int = constants.network.latency.BURST_SPACING_MS, timeout_ms: int = 1000,
               pause: Callable[[float], bool] = _sleep_pause,
               on_echo: Optional[Callable[[int, Optional[float]], None]] = None) -> Optional[BurstResult]:
    """``count`` echoes to ``host``, ``spacing_ms`` apart, each with its own ``timeout_ms``. ``pause``
    waits between echoes (``pause(0)`` is a bare check) and returns False to abandon the burst (the
    probe is stopping) - then this returns None and nothing is recorded. It is consulted BEFORE the
    DNS resolve and before EVERY echo, the first included, so once stop() is called no further packet
    leaves - in particular none to the public host. The host is resolved once per burst; a name that
    does not resolve counts every echo as lost without sending any (what one failed ping recorded).
    ``on_echo(index, ms_or_None)`` is called after each echo (the connection check's live progress)."""
    if not pause(0):
        return None
    ip = _resolve_ipv4(host)
    if ip is None:
        return BurstResult((), count)
    rtts = []
    for i in range(count):
        if not pause(spacing_ms / 1000.0 if i else 0):
            return None
        ms = icmp_ping_ms(ip, timeout_ms)
        if ms is not None:
            rtts.append(ms)
        if on_echo is not None:
            on_echo(i, ms)
    return BurstResult(tuple(rtts), count)


# The wmi module's (1.5.1, pinned) per-namespace class cache - the attribute _wmi_connection() clears.
# Private: test_wmi_class_cache_attribute_exists_in_the_pinned_wmi fails CI if a bump renames it.
WMI_CLASS_CACHE_ATTR = "_classes_map"
_wmi_cache_missing_logged = False


@contextlib.contextmanager
def _wmi_connection() -> Iterator[Any]:
    """A ``wmi.WMI()`` connection whose COM proxies are all released by plain reference counting, on
    the calling thread, as soon as the caller drops its results - no garbage collection needed.

    The wmi module caches each class it hands out (``_classes_map``) and every cached class points
    back at its namespace: a reference cycle that holds the SWbemServices / SWbemObject proxies until
    the cyclic GC happens to run - possibly on another thread, or after this thread's
    CoUninitialize. Clearing the cache on the way out breaks that cycle (the only one a query leaves;
    checked live with gc.DEBUG_SAVEALL), so the Check connection's details thread no longer needs a
    whole-heap gc.collect() before CoUninitialize. A failed query (an exception) clears it too.

    wmi is imported here on first use, on the calling thread (utils/com_utils.import_wmi, which also
    releases the module's own import-time COM object in that thread's apartment)."""
    from netspeedtray.utils.com_utils import import_wmi
    conn = import_wmi().WMI()
    try:
        yield conn
    finally:
        global _wmi_cache_missing_logged
        try:
            # vars(): the namespace's __getattr__ forwards unknown names to COM.
            classes = vars(conn).get(WMI_CLASS_CACHE_ATTR)
            if isinstance(classes, dict):
                classes.clear()
            elif not _wmi_cache_missing_logged:
                _wmi_cache_missing_logged = True
                logger.debug("wmi namespace has no %s dict (wmi %s): WMI proxies are left for the "
                             "cyclic GC.", WMI_CLASS_CACHE_ATTR, getattr(sys.modules.get("wmi"),
                                                                       "__version__", "?"))
        except Exception:
            pass


def link_state(gateway: Optional[str]) -> str:
    """Whether the adapter that reaches ``gateway`` has a link (psutil ``isup`` = the adapter's
    operational status; reads local state only, sends nothing). With a gateway: LINK_UP / LINK_DOWN
    from the adapters holding an IPv4 address on its subnet, LINK_UNKNOWN when none does. With none:
    LINK_DOWN when no adapter except loopback is up at all, else LINK_UNKNOWN (an always-up virtual
    adapter - Hyper-V, VirtualBox, a VPN - can't be told from a real link). Never raises."""
    try:
        import ipaddress
        import psutil
        stats = psutil.net_if_stats()
        addrs = psutil.net_if_addrs()
    except Exception:
        return LINK_UNKNOWN

    def is_loopback(name: str) -> bool:
        for a in addrs.get(name, ()):
            if a.family == socket.AF_INET and str(a.address).startswith("127."):
                return True
        return "loopback" in name.lower()

    if gateway:
        try:
            gw = ipaddress.IPv4Address(str(gateway))
        except ValueError:
            return LINK_UNKNOWN
        on_subnet = []
        for name, entries in addrs.items():
            for a in entries:
                if a.family != socket.AF_INET or not a.address or not a.netmask:
                    continue
                try:
                    if gw in ipaddress.IPv4Network(f"{a.address}/{a.netmask}", strict=False):
                        on_subnet.append(name)
                        break
                except ValueError:
                    continue
        if not on_subnet:
            return LINK_UNKNOWN
        return LINK_UP if any(getattr(stats.get(n), "isup", False) for n in on_subnet) else LINK_DOWN
    up = [n for n, st in stats.items() if getattr(st, "isup", False) and not is_loopback(n)]
    return LINK_UNKNOWN if up else LINK_DOWN


# --- the default gateway from the IP Helper route table (no WMI, no COM) ----------------------------
_AF_INET = 2
_AF_INET6 = 23


class _SOCKADDR_IN(ctypes.Structure):
    _fields_ = [("sin_family", ctypes.c_ushort), ("sin_port", ctypes.c_ushort),
                ("sin_addr", ctypes.c_ubyte * 4), ("sin_zero", ctypes.c_ubyte * 8)]


class _SOCKADDR_IN6(ctypes.Structure):
    _fields_ = [("sin6_family", ctypes.c_ushort), ("sin6_port", ctypes.c_ushort),
                ("sin6_flowinfo", ctypes.c_ulong), ("sin6_addr", ctypes.c_ubyte * 16),
                ("sin6_scope_id", ctypes.c_ulong)]


class _SOCKADDR_INET(ctypes.Union):
    _fields_ = [("Ipv4", _SOCKADDR_IN), ("Ipv6", _SOCKADDR_IN6), ("si_family", ctypes.c_ushort)]


class _IP_ADDRESS_PREFIX(ctypes.Structure):
    _fields_ = [("Prefix", _SOCKADDR_INET), ("PrefixLength", ctypes.c_ubyte)]


class _MIB_IPFORWARD_ROW2(ctypes.Structure):
    """netioapi.h; 104 bytes on x64 (pinned by test_gateway_route_table.py)."""
    _fields_ = [("InterfaceLuid", ctypes.c_uint64), ("InterfaceIndex", ctypes.c_ulong),
                ("DestinationPrefix", _IP_ADDRESS_PREFIX), ("NextHop", _SOCKADDR_INET),
                ("SitePrefixLength", ctypes.c_ubyte), ("ValidLifetime", ctypes.c_ulong),
                ("PreferredLifetime", ctypes.c_ulong), ("Metric", ctypes.c_ulong),
                ("Protocol", ctypes.c_int), ("Loopback", ctypes.c_ubyte),
                ("AutoconfigureAddress", ctypes.c_ubyte), ("Publish", ctypes.c_ubyte),
                ("Immortal", ctypes.c_ubyte), ("Age", ctypes.c_ulong), ("Origin", ctypes.c_int)]


class _MIB_IPFORWARD_TABLE2(ctypes.Structure):
    # Table[ANY_SIZE]: the rows start at offset 8 (the row's 8-byte alignment).
    _fields_ = [("NumEntries", ctypes.c_ulong), ("Table", _MIB_IPFORWARD_ROW2 * 1)]


class _MIB_IPINTERFACE_ROW(ctypes.Structure):
    """netioapi.h; 168 bytes on x64. Only Metric and Connected are read."""
    _fields_ = [("Family", ctypes.c_ushort), ("InterfaceLuid", ctypes.c_uint64),
                ("InterfaceIndex", ctypes.c_ulong), ("MaxReassemblySize", ctypes.c_ulong),
                ("InterfaceIdentifier", ctypes.c_uint64),
                ("MinRouterAdvertisementInterval", ctypes.c_ulong),
                ("MaxRouterAdvertisementInterval", ctypes.c_ulong),
                ("AdvertisingEnabled", ctypes.c_ubyte), ("ForwardingEnabled", ctypes.c_ubyte),
                ("WeakHostSend", ctypes.c_ubyte), ("WeakHostReceive", ctypes.c_ubyte),
                ("UseAutomaticMetric", ctypes.c_ubyte),
                ("UseNeighborUnreachabilityDetection", ctypes.c_ubyte),
                ("ManagedAddressConfigurationSupported", ctypes.c_ubyte),
                ("OtherStatefulConfigurationSupported", ctypes.c_ubyte),
                ("AdvertiseDefaultRoute", ctypes.c_ubyte), ("RouterDiscoveryBehavior", ctypes.c_int),
                ("DadTransmits", ctypes.c_ulong), ("BaseReachableTime", ctypes.c_ulong),
                ("RetransmitTime", ctypes.c_ulong), ("PathMtuDiscoveryTimeout", ctypes.c_ulong),
                ("LinkLocalAddressBehavior", ctypes.c_int), ("LinkLocalAddressTimeout", ctypes.c_ulong),
                ("ZoneIndices", ctypes.c_ulong * 16), ("SitePrefixLength", ctypes.c_ulong),
                ("Metric", ctypes.c_ulong), ("NlMtu", ctypes.c_ulong), ("Connected", ctypes.c_ubyte),
                ("SupportsWakeUpPatterns", ctypes.c_ubyte), ("SupportsNeighborDiscovery", ctypes.c_ubyte),
                ("SupportsRouterDiscovery", ctypes.c_ubyte), ("ReachableTime", ctypes.c_ulong),
                ("TransmitOffload", ctypes.c_ubyte), ("ReceiveOffload", ctypes.c_ubyte),
                ("DisableDefaultRoutes", ctypes.c_ubyte)]


class RouteTableUnavailable(Exception):
    """The route table could not be read at all (as opposed to: read, and no default route)."""


@dataclass(frozen=True)
class _DefaultRoute:
    next_hop: str
    route_metric: int
    luid: int
    if_index: int = 0   # InterfaceIndex - what WMI's Win32_NetworkAdapterConfiguration also reports


_route_lib = None


def _route_api():
    """iphlpapi bound for the route-table calls (its own WinDLL, so these argtypes never touch the
    ICMP binding above)."""
    global _route_lib
    if _route_lib is None:
        lib = ctypes.WinDLL("iphlpapi")
        lib.GetIpForwardTable2.restype = wintypes.DWORD
        lib.GetIpForwardTable2.argtypes = [ctypes.c_ushort,
                                           ctypes.POINTER(ctypes.POINTER(_MIB_IPFORWARD_TABLE2))]
        lib.FreeMibTable.restype = None
        lib.FreeMibTable.argtypes = [ctypes.c_void_p]
        lib.InitializeIpInterfaceEntry.restype = None
        lib.InitializeIpInterfaceEntry.argtypes = [ctypes.POINTER(_MIB_IPINTERFACE_ROW)]
        lib.GetIpInterfaceEntry.restype = wintypes.DWORD
        lib.GetIpInterfaceEntry.argtypes = [ctypes.POINTER(_MIB_IPINTERFACE_ROW)]
        _route_lib = lib
    return _route_lib


def _ipv4_default_routes(table: _MIB_IPFORWARD_TABLE2) -> list:
    """The table's IPv4 default routes (0.0.0.0/0) that go through a router, in table order. An
    on-link default (next hop 0.0.0.0 - a WireGuard / PPP-style VPN) has no router to ping and is
    left out, as WMI's DefaultIPGateway leaves it out; IPv6 rows are skipped (the probe pings IPv4,
    as it always did)."""
    rows = (_MIB_IPFORWARD_ROW2 * table.NumEntries).from_address(ctypes.addressof(table.Table))
    out = []
    for r in rows:
        dest = r.DestinationPrefix
        if dest.Prefix.si_family != _AF_INET or dest.PrefixLength != 0 or r.Loopback:
            continue
        if r.NextHop.si_family != _AF_INET:
            continue
        hop = bytes(r.NextHop.Ipv4.sin_addr)
        if hop == b"\0\0\0\0":
            continue
        out.append(_DefaultRoute(socket.inet_ntoa(hop), int(r.Metric), int(r.InterfaceLuid),
                                 int(r.InterfaceIndex)))
    return out


def _interface_state(lib, luid: int) -> Optional[Tuple[int, bool]]:
    """(interface metric, connected) for an IPv4 interface, or None when it can't be read."""
    try:
        row = _MIB_IPINTERFACE_ROW()
        lib.InitializeIpInterfaceEntry(ctypes.byref(row))
        row.Family = _AF_INET
        row.InterfaceLuid = luid
        if lib.GetIpInterfaceEntry(ctypes.byref(row)) != 0:
            return None
        return int(row.Metric), bool(row.Connected)
    except Exception:
        return None


def _pick_default_route(routes, state) -> Optional[_DefaultRoute]:
    """The router Windows itself uses among several default routes: the lowest route metric plus
    interface metric (the effective metric ``route print`` shows), skipping a route whose interface
    reports no connection; ties keep table order. ``state(luid)`` -> (metric, connected) or None
    (unknown: counted as connected with metric 0)."""
    best = None
    for i, r in enumerate(routes):
        st = state(r.luid)
        if st is not None and not st[1]:
            continue
        key = (r.route_metric + (st[0] if st is not None else 0), i)
        if best is None or key < best[0]:
            best = (key, r)
    return best[1] if best is not None else None


def _iphlp_default_gateway(lib=None, kinds=None) -> Optional[str]:
    """The IPv4 default gateway from GetIpForwardTable2 (no admin, no COM, nothing sent): None when
    the table has no default route through a router. Raises RouteTableUnavailable when the table
    itself could not be read."""
    route = _iphlp_default_route(lib, kinds)
    return route.next_hop if route is not None else None


def _adapter_kinds_by_luid() -> dict:
    """{InterfaceLuid: KIND_*} from the app's one adapter classifier (utils/interface_classifier:
    GetIfTable2's ifType + hardware flag + the name/description keywords). {} when it can't be read."""
    try:
        from netspeedtray.utils.interface_classifier import classify_interface, read_os_adapters
        return {info.luid: classify_interface(info.name, info)
                for info in read_os_adapters().values() if info.luid}
    except Exception:
        return {}


def _choose_default_route(routes, state, kinds) -> Optional[_DefaultRoute]:
    """The router the probe pings and Check connection describes: a PHYSICAL adapter's default
    route when one is connected - so a full-tunnel VPN (its own 0.0.0.0/0 through a tunnel next hop,
    usually at a lower metric) does not turn the "gateway" hop into a hop across the internet, where
    loss is no longer "your Wi-Fi / LAN" - else the route Windows uses (_pick_default_route).
    ``kinds()`` -> {luid: KIND_*}; asked only when there is a choice to make."""
    if len(routes) <= 1:
        return routes[0] if routes else None
    try:
        kind_of = kinds() or {}
    except Exception:
        kind_of = {}
    physical = [r for r in routes if kind_of.get(r.luid) == constants.network.interface.KIND_PHYSICAL]
    if physical:
        chosen = _pick_default_route(physical, state)
        if chosen is not None:
            return chosen
    return _pick_default_route(routes, state)


def _iphlp_default_route(lib=None, kinds=None) -> Optional[_DefaultRoute]:
    """The default route to use (see _choose_default_route), with its interface."""
    try:
        lib = lib or _route_api()
        ptr = ctypes.POINTER(_MIB_IPFORWARD_TABLE2)()
        status = lib.GetIpForwardTable2(_AF_INET, ctypes.byref(ptr))
    except Exception as e:
        raise RouteTableUnavailable(repr(e)) from e
    if status != 0 or not ptr:
        raise RouteTableUnavailable(f"GetIpForwardTable2 returned {status}")
    try:
        routes = _ipv4_default_routes(ptr.contents)
    finally:
        try:
            lib.FreeMibTable(ptr)
        except Exception:
            pass
    return _choose_default_route(routes, lambda luid: _interface_state(lib, luid),
                                 kinds or _adapter_kinds_by_luid)


_route_fallback_logged = False


def default_gateway_ip() -> Optional[str]:
    """The default gateway IPv4 (no admin). From the IP Helper route table, without loading WMI/COM
    (memory plan 2.5): a physical adapter's default route when there is one, else the route Windows
    uses (_choose_default_route) - and through WMI only when that table cannot be read at all. None
    if there is no default route through a router."""
    global _route_fallback_logged
    try:
        return _iphlp_default_gateway()
    except RouteTableUnavailable as e:
        if not _route_fallback_logged:
            _route_fallback_logged = True
            logger.debug("Route table unavailable (%s): default gateway via WMI.", e)
    return _wmi_default_gateway_ip()


def _wmi_default_gateway_ip() -> Optional[str]:
    """The default gateway IPv4 via WMI: the first IP-enabled adapter's IPv4 DefaultIPGateway.
    Needs COM initialised on the calling thread. None if not found."""
    try:
        with _wmi_connection() as conn:
            for nic in conn.Win32_NetworkAdapterConfiguration(IPEnabled=True):
                gws = getattr(nic, "DefaultIPGateway", None)
                if gws:
                    for g in gws:
                        if g and ":" not in g:   # IPv4 only
                            return str(g)
    except Exception:
        return None
    return None


@dataclass(frozen=True)
class NetworkDetails:
    """The connection the default gateway is on, as the Check connection sheet shows it (#214)."""
    adapter: str = ""
    ipv4: Tuple[str, ...] = ()
    ipv6: Tuple[str, ...] = ()
    gateway: Optional[str] = None
    dns: Tuple[str, ...] = ()


def _strs(values: Any) -> Tuple[str, ...]:
    return tuple(str(v) for v in (values or ()) if v)


def network_details() -> Optional[NetworkDetails]:
    """Adapter, addresses, IPv4 gateway and DNS servers of the adapter that has the default gateway -
    the adapter the route table's default route goes out of (by interface index: a docked laptop has
    Ethernet and Wi-Fi on one LAN with the SAME gateway, and Windows routes through the lower
    metric), else the one holding the gateway ``default_gateway_ip`` reports, else the first
    IP-enabled one with an IPv4 gateway. One read-only WMI query (plus the route-table read),
    no admin, nothing sent on the network. Needs COM initialised on the calling thread. None when
    no adapter has an IPv4 gateway (or WMI failed). IPv6 link-local addresses (fe80::) are left out: they are not reachable from anywhere else."""
    try:
        route = _iphlp_default_route()   # the route table, not a second WMI query
    except Exception:
        route = None
    routed = route.next_hop if route is not None else None
    routed_if = route.if_index if route is not None else 0

    def _if_index(nic) -> int:
        try:
            return int(getattr(nic, "InterfaceIndex", 0) or 0)
        except (TypeError, ValueError):
            return 0
    try:
        with _wmi_connection() as conn:
            found = []
            for nic in conn.Win32_NetworkAdapterConfiguration(IPEnabled=True):
                gws = [g for g in _strs(getattr(nic, "DefaultIPGateway", None)) if ":" not in g]
                if not gws:
                    continue
                found.append((nic, gws))
                if routed is None or (routed_if and _if_index(nic) == routed_if):
                    break
            if not found:
                return None
            # The routed interface; else the adapter holding the routed gateway; else the first one.
            nic, gws = next(((n, g) for n, g in found if routed_if and _if_index(n) == routed_if),
                            next(((n, g) for n, g in found if routed in g), found[0]))
            addrs = _strs(getattr(nic, "IPAddress", None))
            return NetworkDetails(
                adapter=str(getattr(nic, "Description", "") or ""),
                ipv4=tuple(a for a in addrs if ":" not in a),
                ipv6=tuple(a for a in addrs if ":" in a and not a.lower().startswith("fe80:")),
                gateway=routed if routed in gws else gws[0],
                dns=_strs(getattr(nic, "DNSServerSearchOrder", None)))
    except Exception:
        return None


_unbiased_clock = None


def _awake_seconds() -> float:
    """Seconds the PC has been AWAKE (QueryUnbiasedInterruptTime: excludes sleep and hibernation),
    for the probe's sleep detector. Falls back to time.monotonic() where that call is unavailable -
    the detector then sees no sleep, and the resume message alone opens the quiet window."""
    global _unbiased_clock
    if _unbiased_clock is False:
        return time.monotonic()
    try:
        if _unbiased_clock is None:
            fn = ctypes.WinDLL("kernel32").QueryUnbiasedInterruptTime
            fn.restype = wintypes.BOOL
            fn.argtypes = [ctypes.POINTER(ctypes.c_ulonglong)]
            _unbiased_clock = fn
        ticks = ctypes.c_ulonglong()
        if _unbiased_clock(ctypes.byref(ticks)):
            return ticks.value / 1e7   # 100 ns units
    except Exception:
        pass
    # Failed (raised, or returned FALSE): latch the fallback for good, so the detector never
    # compares readings of two different clocks.
    _unbiased_clock = False
    return time.monotonic()


class LatencyProbe(QThread):
    """Background latency sampler. Emits one `LatencySample` per cycle."""

    latency_ready = pyqtSignal(object)   # LatencySample

    _CADENCE_SEC = 3.0
    _TIMEOUT_MS = 1000
    _GATEWAY_REFRESH_SEC = 60.0
    # A lost echo from a gateway resolved at least this long ago re-checks which gateway is current
    # (a network switch with no event we hear about); bounded so a real outage costs one route-table
    # read (microseconds; a WMI query only where that table is unreadable) per this many seconds.
    _GATEWAY_RECHECK_ON_LOSS_SEC = 10.0
    _ERROR_LOG_INTERVAL_SEC = 60.0

    def __init__(self, config: Dict[str, Any]) -> None:
        super().__init__()
        self._config = config
        self._stop_event = threading.Event()   # set by stop(); every wait in the loop wakes on it
        self._running = True
        self._gateway: Optional[str] = None
        self._gateway_ts = 0.0
        # Cycles since the gateway last answered; None = it has not answered (since it last changed).
        self._gw_cycles_since_reply: Optional[int] = None
        # The gateway vanished from the routing table (lookup found none) while it was answering:
        # the link went down under it. Cleared as soon as a gateway is found again.
        self._vanished_gateway_answered = False
        # Set from the GUI thread on resume / a primary-route change: re-resolve before the next burst.
        self._gateway_stale = threading.Event()
        self._gateway_changed = False         # the gateway changed (or was re-resolved) this cycle
        # The anchor host that has answered since the gateway last changed to a DIFFERENT router (None
        # = none has) - the F6 gate. Losing the route, or getting the same router back (a router
        # reboot), is not a new network: the gate stays, so the outage around it is still recorded.
        self._anchor_answered_host: Optional[str] = None
        self._last_known_gateway: Optional[str] = None   # the last non-empty gateway
        # The anchor host that has answered while there was NO gateway (an on-link PPP default has no
        # router to find): only then is its silence without a route internet loss (F4). Cleared as
        # soon as a gateway is found.
        self._anchor_answered_no_route: Optional[str] = None
        # The route vanished while awake under a router that had been answering: Windows removes the
        # default route the moment the adapter disconnects, so this IS the outage (a pulled cable, a
        # Wi-Fi drop, a router reboot). Set only if that router had answered since the last resume
        # (a route missing after sleep is the reconnect); cleared by a resume and when a gateway is
        # found. Each cycle decides: outside the quiet window, the hops are recorded fully lost.
        self._route_lost_answered = False
        # The router answered since the last resume (or since start): a route that vanishes before
        # it has is the post-wake reconnect, not an outage.
        self._gw_answered_since_resume = False
        # The last known router's "cycles since reply" when its route vanished: restored when the
        # route comes back to that same router (None = it had not answered).
        self._gw_credit: Optional[int] = None
        # Monotonic time until which a lossy burst is not measured: the wake-up quiet window
        # (RESUME_QUIET_SEC). Written from any thread by note_resume (one float store).
        self._quiet_until = 0.0
        # (time.time(), _awake_seconds()) at the end of the last cycle - the sleep detector's mark.
        self._last_cycle_mark: Optional[Tuple[float, float]] = None
        self._errors_logged = 0
        self._last_error_log = 0.0

    @property
    def _running(self) -> bool:
        return not self._stop_event.is_set()

    @_running.setter
    def _running(self, value: bool) -> None:
        if value:
            self._stop_event.clear()
        else:
            self._stop_event.set()

    def stop(self) -> None:
        self._running = False

    def set_config(self, config: Dict[str, Any]) -> None:
        """Point the probe at the widget's current config dict (a settings rollback replaces it)."""
        self._config = config

    def _enabled(self) -> bool:
        """The master switch, read LIVE: Settings > Connection > Latency off ends the probe within the
        echo in flight - same promise as stop() - whatever ``latency_public_enabled`` says."""
        return bool(self._config.get("latency_enabled", True))

    @property
    def _active(self) -> bool:
        """Not stopped AND the master switch is on: the condition every echo is gated on."""
        return self._running and self._enabled()

    @property
    def gateway(self) -> Optional[str]:
        """The default gateway this probe last looked up (None before the first cycle / none found)."""
        return self._gateway

    @property
    def gateway_answered(self) -> bool:
        """Any thread: the current router has answered since it became the gateway - or, with none
        found, the one that vanished had been answering. The Check connection sheet uses it to tell
        "your router never answers pings" from "your router stopped answering"."""
        return self._gw_cycles_since_reply is not None or self._vanished_gateway_answered

    def _pause(self, seconds: float) -> bool:
        """Wait up to ``seconds``; wakes at once on stop(). Returns False once stopping or once the
        master switch is off (True = go on), so a burst never sends another echo after either."""
        if seconds > 0:
            self._stop_event.wait(seconds)
        return self._active

    def invalidate_gateway(self) -> None:
        """Any thread: the network changed (resume from sleep, a new primary route) - look the default
        gateway up again before the next burst instead of pinging the cached one for up to a minute,
        which recorded the old router's silence as 100% loss."""
        self._gateway_stale.set()

    def note_resume(self) -> None:
        """Any thread: the PC just woke up. Re-resolve the gateway (invalidate_gateway) AND open the
        quiet window: for RESUME_QUIET_SEC a hop whose burst lost echoes is not measured - the Wi-Fi
        is still reconnecting, and that is not an outage (2.2.3 F4). The cycle already in flight is
        covered too: the window is judged when its sample is built."""
        self._quiet_until = time.monotonic() + float(constants.network.latency.RESUME_QUIET_SEC)
        # A route lost across the sleep is the reconnect, not an outage - until the router has
        # answered again after the wake.
        self._route_lost_answered = False
        self._gw_answered_since_resume = False
        self.invalidate_gateway()

    def _check_sleep_gap(self) -> None:
        """Probe thread: the resume message can come after the first post-wake cycles (or never).
        The PC slept when wall time moved on by more than RESUME_GAP_SEC that the AWAKE clock did not
        (sleep advances the one, not the other) - same as note_resume. A merely SLOW cycle (a DNS
        lookup timing out during the outage, a stalled WMI fallback) advances both, so it never
        opens the quiet window inside a real outage (review S5)."""
        last = self._last_cycle_mark
        if last is None:
            return
        unaccounted = (time.time() - last[0]) - (_awake_seconds() - last[1])
        if unaccounted > constants.network.latency.RESUME_GAP_SEC:
            self.note_resume()

    def _gateway_ip(self, force: bool = False) -> Optional[str]:
        now = time.monotonic()
        if self._gateway_stale.is_set():
            self._gateway_stale.clear()
            force = True
        if force or self._gateway is None or (now - self._gateway_ts) > self._GATEWAY_REFRESH_SEC:
            gw = default_gateway_ip()
            # The route coming back to the router it last pointed at (a dropped link, a router reboot)
            # is not a new network: that router keeps what it had proven (review re-check item 2).
            same_router_back = self._gateway is None and gw is not None and gw == self._last_known_gateway
            if gw != self._gateway:
                if gw is None:
                    # The route is gone. Was the router it pointed at answering? Then the link died.
                    self._vanished_gateway_answered = (self._gw_cycles_since_reply is not None
                                                       or self._vanished_gateway_answered)
                    # An outage only if it answered since the last resume (a route lost across a
                    # sleep is the reconnect); whether a sample counts it is decided per cycle,
                    # after the quiet window (_probe_cycle_inner).
                    self._route_lost_answered = (self._vanished_gateway_answered
                                                 and self._gw_answered_since_resume)
                    if self._gw_cycles_since_reply is not None:
                        self._gw_credit = self._gw_cycles_since_reply
                    self._gw_cycles_since_reply = None
                else:
                    self._vanished_gateway_answered = False
                    self._route_lost_answered = False
                    self._anchor_answered_no_route = None
                    if same_router_back:
                        self._gw_cycles_since_reply = self._gw_credit
                    else:
                        self._gw_cycles_since_reply = None   # a new router has proven nothing yet
                        self._gw_credit = None
                    if gw != self._last_known_gateway:
                        # A different router = a new network: the anchor has proven nothing on it yet.
                        self._anchor_answered_host = None
                    self._last_known_gateway = gw
            # "Changing" = a DIFFERENT gateway than the one in use (not the probe's very first lookup,
            # nor the same router coming back). A re-resolve that finds the same router changes
            # nothing: its loss is real loss.
            if self._gateway_ts > 0 and gw != self._gateway and not same_router_back:
                self._gateway_changed = True
            self._gateway = gw
            self._gateway_ts = now
        return self._gateway

    def run(self) -> None:
        # default_gateway_ip reads the IP Helper route table (no COM), but falls back to wmi.WMI() when
        # that table can't be read - and WMI needs COM initialized PER THREAD: without it, wmi raises
        # "CoInitialize has not been called", the lookup swallows it, and the gateway probe (the
        # privacy-preserving default) silently never produces a reading. Mirror StatsMonitorThread,
        # which inits COM on its own thread for the same reason. (pythoncom alone is ~0.5 MB; wmi and
        # win32com.client are only imported if the fallback ever runs.)
        try:
            from netspeedtray.utils.com_utils import import_pythoncom
            pythoncom = import_pythoncom(multithreaded=False)
            pythoncom.CoInitialize()
        except Exception:
            pythoncom = None
        try:
            self._run_loop()
        finally:
            try:
                if pythoncom is not None:
                    pythoncom.CoUninitialize()
            except Exception:
                pass

    def _probe_cycle(self) -> Optional[LatencySample]:
        """One cycle: the gateway burst, then - when opted in - the anchor burst. None if stop() cut a
        burst short (a partial burst is not a sample)."""
        lat = constants.network.latency
        self._check_sleep_gap()
        try:
            return self._probe_cycle_inner(lat)
        finally:
            self._last_cycle_mark = (time.time(), _awake_seconds())

    def _probe_cycle_inner(self, lat) -> Optional[LatencySample]:
        self._gateway_changed = False
        gw_excluded = False
        gw_ip = self._gateway_ip()
        if gw_ip:
            gw = icmp_burst(gw_ip, lat.BURST_SIZE, lat.BURST_SPACING_MS, self._TIMEOUT_MS, self._pause)
            if gw is None:
                return None
            if (gw.lost and not self._gateway_changed
                    and time.monotonic() - self._gateway_ts >= self._GATEWAY_RECHECK_ON_LOSS_SEC):
                self._gateway_ip(force=True)   # is the router we pinged still the gateway?
            if gw.lost and self._gateway_changed:
                # Loss measured against a gateway that turned out to be the OLD one (a network switch,
                # waking up) says nothing about the link: the gateway hop is not measured this cycle.
                # The anchor still is. Clean bursts to a new gateway count as usual.
                gw_excluded = True
                gw = BurstResult((), 0)
        else:
            gw = BurstResult((), 0)   # no gateway known: nothing sent, nothing lost (as before bursts)
        route_outage = (self._gateway is None and self._route_lost_answered
                        and time.monotonic() >= self._quiet_until)
        if route_outage:
            # The answering router's route vanished: the hop is down, not unmeasured (F5 review).
            gw_excluded = False
            gw = BurstResult((), lat.BURST_SIZE)
        gw_timed_out = gw.sent > 0 and not gw.rtts
        if gw.rtts:
            self._gw_cycles_since_reply = 0
            self._gw_answered_since_resume = True
        elif self._gw_cycles_since_reply is not None:
            self._gw_cycles_since_reply += 1
        gw_recently_answered = (
            self._gw_cycles_since_reply is not None
            and self._gw_cycles_since_reply <= lat.GATEWAY_REPLY_RECENT_CYCLES)
        # The adapter's own link (local state, nothing sent): read only when it can matter - no route,
        # or a burst that got no reply - so a healthy cycle costs nothing extra.
        if self._gateway is None:
            link_down = link_state(None) == LINK_DOWN
        elif gw_timed_out and not gw_excluded:
            link_down = link_state(gw_ip) == LINK_DOWN
        else:
            link_down = False
        if self._gateway is None:
            # No route at all (now, or since mid-cycle): lost if the router it pointed at was
            # answering, or if no adapter has a link.
            gw_link_lost = self._vanished_gateway_answered or link_down
        elif gw_excluded:
            gw_link_lost = False   # lost against the OLD router: says nothing about the new one
        else:
            gw_link_lost = gw_timed_out and (gw_recently_answered or link_down)

        anchor: Optional[BurstResult] = None
        anchor_enabled = bool(self._config.get("latency_public_enabled", False))
        anchor_skipped = False
        host = str(self._config.get("latency_public_host", "1.1.1.1") or "1.1.1.1")
        if anchor_enabled:
            if gw_timed_out and gw_recently_answered:
                # The link is down at the first hop: the anchor cannot answer either. Skip it (probing
                # on only stretches the cycle) and record the whole burst lost - the attribution rule,
                # so anchor loss >= gateway loss. Only for a gateway that has been answering: an
                # ICMP-silent one says nothing about the link.
                anchor_skipped = True
                anchor = BurstResult((), lat.BURST_SIZE)
            else:
                if not self._active:
                    return None   # stopped / switched off after the gateway burst: never start the public one
                anchor = icmp_burst(host, lat.BURST_SIZE, lat.BURST_SPACING_MS, self._TIMEOUT_MS,
                                    self._pause)
                if anchor is None:
                    return None

        if anchor is not None and anchor.rtts:
            gw_link_lost = False   # the internet answered: the connection works, whatever the router does
            self._anchor_answered_host = host
            if self._gateway is None:
                self._anchor_answered_no_route = host
        if (anchor is not None and anchor.lost and self._gateway is None and not anchor_skipped
                and not route_outage and self._anchor_answered_no_route != host):
            # No route, and no outage seen while awake: the anchor's silence is "no route yet"
            # (waking up, reconnecting, a startup without a network), not internet loss - unless it
            # has answered without a route (an on-link PPP default, which has no gateway to find).
            # Not measured: nothing persisted, nothing windowed (F4).
            anchor = BurstResult((), 0)
        self._check_sleep_gap()   # a cycle that spanned a sleep is a wake-up cycle too
        quiet = time.monotonic() < self._quiet_until
        if quiet:
            # The wake-up quiet window: a lossy burst is not measured (a clean one counts as usual).
            # Storage and the live loss window only: gw_link_lost (computed above) is untouched, so
            # the pill may say "No connection" while the Wi-Fi reconnects - true right then - while
            # nothing of it is stored as a drop.
            if gw.lost:
                gw_excluded = True
                gw = BurstResult((), 0)
            if anchor is not None and anchor.lost:
                anchor = BurstResult((), 0)
        return LatencySample(
            gw_ms=gw.ms, anchor_ms=anchor.ms if anchor else None, gw_timed_out=gw_timed_out,
            anchor_timed_out=anchor is not None and anchor.sent > 0 and not anchor.rtts,
            anchor_enabled=anchor_enabled, anchor_skipped=anchor_skipped,
            gw_sent=gw.sent, gw_lost=gw.lost,
            anchor_sent=anchor.sent if anchor else 0, anchor_lost=anchor.lost if anchor else 0,
            gw_excluded=gw_excluded, gw_link_lost=gw_link_lost,
            gw_answered=self._gw_cycles_since_reply is not None or route_outage,
            anchor_answered=self._anchor_answered_host == host,
            link_down=link_down, quiet_window=quiet)

    def _log_cycle_error(self, e: BaseException) -> None:
        """A failing cycle is never silent: WARNING (with the traceback) the first time, then DEBUG at
        most once per _ERROR_LOG_INTERVAL_SEC - a recurring failure must not flood the log (#263)."""
        self._errors_logged += 1
        now = time.monotonic()
        if self._errors_logged == 1:
            logger.warning("Latency probe cycle failed; the probe keeps running: %s", e, exc_info=True)
            self._last_error_log = now
        elif now - self._last_error_log >= self._ERROR_LOG_INTERVAL_SEC:
            logger.debug("Latency probe cycle still failing (%d failures so far): %s", self._errors_logged, e)
            self._last_error_log = now

    def _run_loop(self) -> None:
        # Cycle length = max(cadence, time the bursts took): a healthy cycle keeps the 3 s cadence; a
        # dead link (4 gateway timeouts + 3 gaps, anchor skipped) costs one ~4.3 s cycle. Every wait goes
        # through _pause, and stop() is checked before every echo, before the anchor burst and during the
        # cadence wait - the worst case is the one echo in flight (<= the 1 s timeout), inside the
        # widget's 1.5 s shutdown wait, and nothing is sent after stop().
        # Latency switched off in Settings ends the loop (the widget's apply_latency_probe starts a
        # fresh probe when it is switched back on); the check before every echo makes that prompt.
        while self._active:
            started = time.monotonic()
            try:
                sample = self._probe_cycle()
                if sample is not None and self._active:
                    self.latency_ready.emit(sample)
            except Exception as e:
                self._log_cycle_error(e)   # the thread stays alive; the next cycle tries again
            self._pause(self._CADENCE_SEC - (time.monotonic() - started))

