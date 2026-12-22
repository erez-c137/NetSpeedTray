"""
Constants related to network speeds, units, and interfaces.
"""
from typing import Dict, Final, Set, List, Tuple

class UnitConstants:
    """Constants for unit conversions and i18n keys for labels."""
    BITS_PER_BYTE: Final[int] = 8
    
    # Decimal (SI) divisors - powers of 1000
    KILO_DIVISOR: Final[int] = 1_000
    MEGA_DIVISOR: Final[int] = 1_000_000
    GIGA_DIVISOR: Final[int] = 1_000_000_000
    
    # Binary (IEC) divisors - powers of 1024
    KIBI_DIVISOR: Final[int] = 1_024
    MEBI_DIVISOR: Final[int] = 1_048_576
    GIBI_DIVISOR: Final[int] = 1_073_741_824
    
    KILO_THRESHOLD: Final[int] = KILO_DIVISOR
    MEGA_THRESHOLD: Final[int] = MEGA_DIVISOR
    GIGA_THRESHOLD: Final[int] = GIGA_DIVISOR
    MINIMUM_DISPLAY_SPEED: Final[float] = 0.0
    # The smallest unit an AUTOMATIC speed reading uses (#693): 1 kilo. Tiers are 0 base (bps / B/s),
    # 1 kilo, 2 mega, 3 giga. The Speed units picker lists "KB/s · MB/s · GB/s", so the widget, the
    # side-taskbar readout and every format_speed reader (Monitor, hover, running panel) show 300 B/s
    # as "0.3 KB/s" and idle as "0.0 KB/s" - never "300 B/s". The graph's value axis uses the same floor.
    MIN_SPEED_UNIT_TIER: Final[int] = 1
    # Automatic units on the live widget (#633, #577): a step UP to a larger unit shows at once, a step
    # DOWN only after the smaller unit has fit for this long without a break - so a rate hovering around
    # 1 Mbps stops flipping "900 Kbps" <-> "1.1 Mbps" every poll. Seconds, so 0.5 s and 1 s polling hold alike.
    UNIT_DOWNSHIFT_HOLD_S: Final[float] = 5.0
    
    # Decimal (SI) unit labels - i18n keys
    BPS_LABEL: Final[str] = "BPS_LABEL"
    KBPS_LABEL: Final[str] = "KBPS_LABEL"
    MBPS_LABEL: Final[str] = "MBPS_LABEL"
    GBPS_LABEL: Final[str] = "GBPS_LABEL"
    BITS_LABEL: Final[str] = "BITS_LABEL"
    KBITS_LABEL: Final[str] = "KBITS_LABEL"
    MBITS_LABEL: Final[str] = "MBITS_LABEL"
    GBITS_LABEL: Final[str] = "GBITS_LABEL"
    
    # Binary (IEC) unit labels - i18n keys
    BIBPS_LABEL: Final[str] = "BIBPS_LABEL"      # B/s (same as BPS)
    KIBPS_LABEL: Final[str] = "KIBPS_LABEL"      # KiB/s
    MIBPS_LABEL: Final[str] = "MIBPS_LABEL"      # MiB/s
    GIBPS_LABEL: Final[str] = "GIBPS_LABEL"      # GiB/s
    KIBITS_LABEL: Final[str] = "KIBITS_LABEL"    # Kibps
    MIBITS_LABEL: Final[str] = "MIBITS_LABEL"    # Mibps
    GIBITS_LABEL: Final[str] = "GIBITS_LABEL"    # Gibps

    # Short unit labels (e.g. "Mb" instead of "Mbps")
    BPS_SHORT_LABEL: Final[str] = "BPS_SHORT_LABEL"
    KBPS_SHORT_LABEL: Final[str] = "KBPS_SHORT_LABEL"
    MBPS_SHORT_LABEL: Final[str] = "MBPS_SHORT_LABEL"
    GBPS_SHORT_LABEL: Final[str] = "GBPS_SHORT_LABEL"
    BITS_SHORT_LABEL: Final[str] = "BITS_SHORT_LABEL"
    KBITS_SHORT_LABEL: Final[str] = "KBITS_SHORT_LABEL"
    MBITS_SHORT_LABEL: Final[str] = "MBITS_SHORT_LABEL"
    GBITS_SHORT_LABEL: Final[str] = "GBITS_SHORT_LABEL"
    
    # Binary Short
    BIBPS_SHORT_LABEL: Final[str] = "BIBPS_SHORT_LABEL"
    KIBPS_SHORT_LABEL: Final[str] = "KIBPS_SHORT_LABEL"
    MIBPS_SHORT_LABEL: Final[str] = "MIBPS_SHORT_LABEL"
    GIBPS_SHORT_LABEL: Final[str] = "GIBPS_SHORT_LABEL"
    KIBITS_SHORT_LABEL: Final[str] = "KIBITS_SHORT_LABEL"
    MIBITS_SHORT_LABEL: Final[str] = "MIBITS_SHORT_LABEL"
    GIBITS_SHORT_LABEL: Final[str] = "GIBITS_SHORT_LABEL"

    def __init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        if self.BITS_PER_BYTE != 8:
            raise ValueError("BITS_PER_BYTE must be 8")
        if not (self.KILO_THRESHOLD < self.MEGA_THRESHOLD < self.GIGA_THRESHOLD):
            raise ValueError("Thresholds must be in increasing order")

class NetworkSpeedConstants:
    """Constants for network speed calculations."""
    DEFAULT_SPEED: Final[float] = 0.0
    # Clamp time deltas to prevent scheduling jitter from producing phantom spikes.
    # 10ms (0.01s) is conservative but significantly reduces false positives from OS scheduling artifacts.
    MIN_TIME_DIFF: Final[float] = 0.01
    MIN_RECORDABLE_SPEED_BPS: Final[float] = 1.0
    # A poll interval longer than max(RATE_VALIDITY_MIN_SECONDS, RATE_VALIDITY_POLL_MULTIPLE x the
    # configured update rate) is a GAP (missed polls, sleep, app stall): the controller re-primes the
    # rate display instead of drawing the averaged-out burst, and the v8 writer flags the stored row
    # (schema_v8.FLAG_GAP) so the bytes are kept but never drawn as a spike.
    RATE_VALIDITY_MIN_SECONDS: Final[float] = 10.0
    RATE_VALIDITY_POLL_MULTIPLE: Final[float] = 5.0
    # psutil.net_if_stats() (link up/down, negotiated speed, duplex) for the v8 history's link_events
    # and link_speed / link_duplex metrics: sampled on this slow sub-cadence by the monitor thread,
    # not every poll - link state changes rarely, and the writer rate-limits the metrics anyway.
    LINK_STATS_POLL_INTERVAL_SEC: Final[float] = 5.0
    # The display spike filter's rolling baseline (controller._update_rate_display): the last N polls
    # per interface, and never less than SPIKE_BASELINE_MIN_SECONDS of them - so the 0.5 s preset
    # (#456) keeps the 20 s baseline the 1 s default has (40 polls) instead of halving it. The slower
    # presets keep their 20 polls, exactly as before.
    SPIKE_BASELINE_SAMPLES: Final[int] = 20
    SPIKE_BASELINE_MIN_SECONDS: Final[float] = 20.0

    # These are now i18n keys
    DEFAULT_UNIT_BITS: Final[str] = "BITS_LABEL"
    DEFAULT_UNIT_BYTES: Final[str] = "BPS_LABEL"

    def __init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        if self.DEFAULT_SPEED < 0:
            raise ValueError("DEFAULT_SPEED must be non-negative")
        if self.MIN_TIME_DIFF <= 0:
            raise ValueError("MIN_TIME_DIFF must be positive")

class InterfaceConstants:
    """Constants related to network interface management."""
    DEFAULT_MODE: Final[str] = "auto"
    VALID_INTERFACE_MODES: Final[Set[str]] = {"auto", "all_physical", "all_virtual", "selected"}
    
    # The default config must be JSON serializable, so this must be a list.
    DEFAULT_EXCLUSIONS: Final[List[str]] = [
        "loopback", "teredo", "isatap", "bluetooth", "vpn", "virtual", "vmware", "vbox"
    ]
    
    # Absolute fallback ceiling (100 Gbps) for when physical link speeds cannot be determined (e.g. virtual adapters) 
    MAX_REASONABLE_SPEED_BPS: Final[int] = 12_500_000_000

    # Primary-interface resolution: a UDP connect() (no packet is sent) to a public address makes
    # the OS pick the default-route source address. IPv4 first; the IPv6 probe makes an IPv6-only
    # network resolve too (otherwise auto mode meters nothing there - data-usage audit, finding 2).
    ROUTE_PROBE_V4: Final[tuple] = ("8.8.8.8", 80)
    ROUTE_PROBE_V6: Final[tuple] = ("2001:4860:4860::8888", 80)

    # --- Adapter classification (utils/interface_classifier.py) ---------------------------------
    # One classifier decides "is this a real adapter?" for both the Settings picker's grouping and
    # the all_physical aggregation. Kinds:
    KIND_PHYSICAL: Final[str] = "physical"
    KIND_VIRTUAL: Final[str] = "virtual"   # VPN / tunnel / VM / container / Wi-Fi Direct / PAN
    KIND_PSEUDO: Final[str] = "pseudo"     # loopback + the IPv6 transition shims; never a connection
    # IANA ifType values as reported by GetIfTable2 (MIB_IF_ROW2.Type).
    IF_TYPE_ETHERNET: Final[int] = 6
    IF_TYPE_PPP: Final[int] = 23
    IF_TYPE_SOFTWARE_LOOPBACK: Final[int] = 24
    IF_TYPE_PROP_VIRTUAL: Final[int] = 53      # Tailscale, WireGuard, NordLynx, Wintun
    IF_TYPE_IEEE80211: Final[int] = 71
    IF_TYPE_TUNNEL: Final[int] = 131           # Teredo, 6to4, IP-HTTPS, WAN Miniport (SSTP/L2TP/...)
    # Types that are virtual whatever the hardware flag says (a PPPoE session rides on a real NIC
    # whose bytes are already counted, so counting it too would double-count).
    VIRTUAL_IF_TYPES: Final[frozenset] = frozenset({IF_TYPE_PPP, IF_TYPE_PROP_VIRTUAL, IF_TYPE_TUNNEL})
    # Friendly-name keywords (lower-case substrings) for pseudo-interfaces.
    PSEUDO_NAME_KEYWORDS: Final[tuple] = ("loopback", "teredo", "isatap", "6to4", "ip-https")
    # Friendly-name keywords that mark a virtual adapter. Applied on top of the user's
    # `excluded_interfaces` (whose defaults are the 2.1 list) and used alone when the OS can't be
    # asked (off Windows, a name only seen in history). "local area connection*" is how Windows
    # names hidden miniports and Wi-Fi Direct adapters - the asterisk is part of the name.
    VIRTUAL_NAME_KEYWORDS: Final[tuple] = (
        "vethernet", "vswitch", "wsl", "hyper-v", "tailscale", "wireguard", "nordlynx", "zerotier",
        "openvpn", "wintun", "tap-windows", "vpn", "virtual", "vmware", "vmnet", "vbox", "virtualbox",
        "docker", "hamachi", "radmin", "mullvad", "bluetooth", "local area connection*",
    )
    # Adapter-description keywords (lower-case substrings). Narrower than the name list on purpose:
    # a Hyper-V *guest* NIC is "Microsoft Hyper-V Network Adapter" and is the VM's real connection,
    # so there is no bare "hyper-v" here. These veto even an adapter the OS calls hardware.
    VIRTUAL_DESCRIPTION_KEYWORDS: Final[tuple] = (
        "tunnel", "host-only", "tap-windows", "wintun", "wireguard", "nordlynx",
        "zerotier", "tailscale", "wan miniport", "kernel debug", "vpn", "loopback",
        "personal area network", "npcap",
    )
    # Soft description keywords: they mark an adapter virtual only when the OS does NOT say it is a
    # hardware interface. An SR-IOV virtual function (Azure accelerated networking: "Mellanox
    # ConnectX-4 Lx Virtual Ethernet Adapter") is hardware and can be the VM's real data path.
    VIRTUAL_DESCRIPTION_SOFT_KEYWORDS: Final[tuple] = ("virtual",)
    # A name the cached GetIfTable2 table doesn't know (a VPN that just came up) re-reads it at once,
    # throttled to one read per this many seconds. A name-only answer is never cached, so the first
    # read after the throttle corrects it.
    CLASSIFIER_UNKNOWN_REREAD_SEC: Final[float] = 2.0

    def __init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        if self.DEFAULT_MODE not in self.VALID_INTERFACE_MODES:
            raise ValueError(f"DEFAULT_MODE '{self.DEFAULT_MODE}' must be in VALID_INTERFACE_MODES")

class LatencyConstants:
    """The latency probe's live loss windows and persisted loss series."""
    # Cycles kept in each hop's live loss window (~2 min at the probe's 3 s cadence).
    LIVE_LOSS_WINDOW: Final[int] = 40
    # A hop's live loss % is shown only once its window holds this many cycles (~15 s); before that
    # one timeout right after the public probe is switched on would read as 100% loss.
    LOSS_MIN_SAMPLES: Final[int] = 5
    # The skip-and-record-lost rule (gateway timed out -> anchor not probed, counted lost) applies only
    # while the gateway has answered within this many cycles - one live window. A gateway that never
    # answers ICMP (firewalled CPE, some mesh systems, a full-tunnel VPN's virtual gateway) or has been
    # silent a whole window tells us nothing about the link, so the anchor is probed normally.
    GATEWAY_REPLY_RECENT_CYCLES: Final[int] = LIVE_LOSS_WINDOW
    # After a resume from sleep the adapter re-associates and the route comes back over several
    # seconds; echoes sent meanwhile are lost to the wake-up, not to an outage. For this long after
    # a resume, a hop's burst that lost echoes is NOT measured (no loss row, not in the live window);
    # clean bursts count as usual. Long enough to cover a typical Wi-Fi reconnect (6-10 s seen) with
    # slack; short enough that a real outage which survives the wake is recorded within ~7 cycles.
    RESUME_QUIET_SEC: Final[float] = 20.0
    # The probe's own resume detector (the resume message can arrive after the first post-wake
    # cycles, or not at all): this much WALL time between two cycle ends that the AWAKE clock
    # (QueryUnbiasedInterruptTime, which excludes sleep) did not see means the PC slept. A slow
    # cycle advances both clocks, so it never reads as a sleep.
    RESUME_GAP_SEC: Final[float] = 30.0
    # Each cycle sends a burst of this many echoes per hop (gateway; and the anchor when opted in), so a
    # 40-cycle window holds 160 probes and resolves 0.6% loss steps. ~1.3 packets/s per hop at 3 s.
    BURST_SIZE: Final[int] = 4
    # Every echo's payload: the same fixed 12 bytes on every computer, nothing that identifies anyone
    # (privacy.md). The internet check's "about N MB a day" is computed from it (internet_offer).
    ECHO_PAYLOAD: Final[bytes] = b"netspeedtray"
    # Gap between the echoes of one burst. Far below any ICMP rate limit seen on consumer routers.
    BURST_SPACING_MS: Final[int] = 100
    # Persisted per-cycle loss series: lost / sent of that cycle's burst (0, .25, .5, .75, 1; rows from
    # before 2.2 are 0/1 for a single echo). The rollups average either shape into a 0-1 rate.
    STAT_GW_TIMEOUT: Final[str] = "latency_gw_timeout"
    STAT_ANCHOR_TIMEOUT: Final[str] = "latency_anchor_timeout"
    # Persisted per-cycle round-trip time (ms) per hop - written only for a cycle that got a reply.
    STAT_GW_RTT: Final[str] = "latency_gw"
    STAT_ANCHOR_RTT: Final[str] = "latency_anchor"
    # Per hop, "lost checks in a row" (2.2.3 F7): written beside a loss row only while > 0 - the
    # length of the current run of lost cycles (a cycle counts as lost from OUTAGE_LOST_FRACTION, the
    # same bar as outage_summary's bad row). The rollups keep MAX(value), so a minute / hour row holds
    # the longest run that ended in it: the raw tier's "2 in a row" rule then works at every tier.
    # A new metrics row - no schema change (DATABASE.md: a new metric needs none).
    STAT_GW_LOST_RUN: Final[str] = "latency_gw_lost_run"
    STAT_ANCHOR_LOST_RUN: Final[str] = "latency_anchor_lost_run"
    OUTAGE_LOST_FRACTION: Final[float] = 0.5
    # Loss series -> its run series.
    LOST_RUN_FOR: Final[Dict[str, str]] = {
        STAT_GW_TIMEOUT: STAT_GW_LOST_RUN,
        STAT_ANCHOR_TIMEOUT: STAT_ANCHOR_LOST_RUN,
    }
    # Drops in a history window (Overview connection health, Stats sheet): two loss rows further
    # apart than one bin plus this slack have nothing measured between them (app off, PC asleep), so
    # they are never one outage. Covers the 3 s cadence stretched by a burst of timed-out echoes.
    OUTAGE_GAP_SLACK_SEC: Final[int] = 30
    # The probe's cadence (LatencyProbe._CADENCE_SEC): a rollup bin's lost time is its lost cycles x this.
    OUTAGE_CYCLE_SEC: Final[float] = 3.0
    # A drop needs at least this many lost raw cycles in a row. One lost 3 s cycle is a blip, not an
    # outage. Drop count + downtime only (Overview, Stats sheet); loss %, graphs, exports unchanged.
    OUTAGE_MIN_CYCLES: Final[int] = 2
    # A minute-rollup row WITHOUT a lost-run value (recorded before 2.2.3) counts as a drop from this
    # many estimated lost cycles (avg x samples, >= 12 s of the minute): such a row cannot tell if its
    # cycles were consecutive, and from 4 the raw 2-in-a-row rule more likely than not would have
    # counted it too. Hour rows without one never count (see loss_history). Rows WITH a lost-run value
    # are judged by it against OUTAGE_MIN_CYCLES instead, at the minute and the hour tier (F7).
    # The estimate sums lost FRACTIONS (a half-lost cycle counts 0.5), so the bar is slightly stricter
    # than "4 whole cycles".
    OUTAGE_MIN_ROLLUP_CYCLES: Final[int] = 4
    # The Overview's drop count is red while its last drop is at most this old; older is amber.
    OUTAGE_RECENT_SEC: Final[int] = 24 * 3600
    # The "last" drop's date (not today) when the locale's short-date pattern can't be read: a Qt
    # date format, day and month only - always rendered with Western digits.
    OUTAGE_LAST_DATE_FALLBACK_FORMAT: Final[str] = "M/d"
    # The router's and the internet anchor's rows of one cycle are written a moment apart: a drop on
    # one hop that starts within this many seconds after the other hop's drop (past that row's own
    # span) ended is the same outage. Runs of ONE hop are never joined this way.
    OUTAGE_HOP_JOIN_SEC: Final[float] = 10.0
    # "Also watch the internet" (2.2.2 D5): the inline offer to turn the internet check on stops
    # appearing after the user has said "Not now" this many times (one "Not now" already hides it for
    # the rest of the session). Settings > Network keeps the switch either way.
    INTERNET_OFFER_MAX_DECLINES: Final[int] = 2
    # "Internet: steady" only for what the internet ping has covered: when its first row in the window
    # is later than the window's start by more than this, the line says "steady since HH:MM".
    HEALTH_PARTIAL_SLACK_SEC: Final[int] = 600
    # Who runs a well-known public test server, named beside its address in that offer ("1.1.1.1
    # (Cloudflare)") - the confirm says who sees the pings. Keys are lower-case host names and
    # canonical IP addresses (ipaddress' compressed form); any other host is shown on its own.
    ANCHOR_PROVIDERS: Final[Dict[str, str]] = {
        "1.1.1.1": "Cloudflare", "1.0.0.1": "Cloudflare",
        "2606:4700:4700::1111": "Cloudflare", "2606:4700:4700::1001": "Cloudflare",
        "one.one.one.one": "Cloudflare",
        "8.8.8.8": "Google", "8.8.4.4": "Google",
        "2001:4860:4860::8888": "Google", "2001:4860:4860::8844": "Google", "dns.google": "Google",
        "9.9.9.9": "Quad9", "149.112.112.112": "Quad9", "2620:fe::fe": "Quad9", "2620:fe::9": "Quad9",
        "dns.quad9.net": "Quad9",
        "208.67.222.222": "OpenDNS", "208.67.220.220": "OpenDNS",
    }
    # RTT series -> the loss series of the same hop (the exporter's loss_pct).
    LOSS_SERIES_FOR: Final[Dict[str, str]] = {
        STAT_GW_RTT: STAT_GW_TIMEOUT,
        STAT_ANCHOR_RTT: STAT_ANCHOR_TIMEOUT,
    }
    # The Good / OK / Slow verdict (the Overview pill and the connection check share it). A hop with
    # no RTT at all is Slow; otherwise the worse of its ms and its loss decides.
    VERDICT_OK_MS: Final[float] = 50.0
    VERDICT_SLOW_MS: Final[float] = 150.0
    VERDICT_OK_LOSS_PCT: Final[float] = 1.0
    VERDICT_SLOW_LOSS_PCT: Final[float] = 5.0
    VERDICT_COLORS: Final[Dict[str, str]] = {
        "good": "#3FB950",
        "ok": "#FFB900",
        "slow": "#E81123",
    }
    # The on-demand "Check connection" (2.2 D3): this many echoes per hop, this far apart, each with
    # its own timeout. ~4 s on a healthy link; it runs beside the standing probe, never instead of it.
    CHECK_ECHOES: Final[int] = 20
    CHECK_SPACING_MS: Final[int] = 200
    CHECK_TIMEOUT_MS: Final[int] = 1000
    # The check judges RTT with the pill's Good / OK / Slow and reports loss on its own. Over only 20
    # echoes one lost ping is 5% (the pill's "Slow" over its ~160-probe window), so the check's loss
    # turns red only from this many lost; one lost reads amber.
    CHECK_LOSS_HIGH_MIN_LOST: Final[int] = 2
    CHECK_LOSS_COLORS: Final[Dict[str, str]] = {
        "some": "#FFB900",
        "high": "#E81123",
    }
    # How long closing the sheet waits for the worker: one in-flight echo plus slack.
    CHECK_STOP_WAIT_MS: Final[int] = 1500
    # The sheet's network details (#214) come from one WMI query (~150 ms) on a daemon thread. A hung
    # WMI service must never hold the check: past this the check goes on without them (and, with no
    # router known yet, without a router), and the worker thread still ends on time.
    CHECK_DETAILS_TIMEOUT_S: Final[float] = 3.0


class ConnectionStateConstants:
    """The shared connection state (2.3, core/connection_state.py) and Windows' own verdict.

    The drop rule itself is NOT here: the state reads LatencyConstants' OUTAGE_LOST_FRACTION,
    OUTAGE_MIN_CYCLES, OUTAGE_GAP_SLACK_SEC and OUTAGE_HOP_JOIN_SEC - the persisted rule - so the live
    state and the history's drop count are one definition."""
    # After app start / resume / a network change the state reads "starting" until the first
    # measured cycle. It gives up after this long without one (no route, a silent router) and says
    # what it can (can't check / disconnected) - it never stays "starting" for good.
    STARTING_CAP_SEC: Final[float] = 90.0
    # The span (seconds) the history's loss_history gives a RAW loss row (history_reader's
    # _LOSS_NATIVE_SPANS[0]): outage_summary splits a run where the next row starts more than
    # span + OUTAGE_GAP_SLACK_SEC after one, and reaches span + OUTAGE_HOP_JOIN_SEC past a run's last
    # row to join the other hop's. The live state uses the same span, so it splits and joins where
    # the history does (pinned by test_connection_state_agreement).
    RAW_ROW_SPAN_SEC: Final[int] = 1
    # A failed read of Windows' verdict keeps the last good one this long (the watcher re-reads every
    # WINDOWS_REFRESH_SEC): one transient failure must not restart the WINDOWS_HOLD_SEC hold.
    WINDOWS_STALE_SEC: Final[float] = 30.0
    # Windows' "no internet" / "limited" verdict must hold this long before the state uses it: a
    # reconnect passes through LocalAccess for ~6 s (S6 cases 5-6).
    WINDOWS_HOLD_SEC: Final[float] = 10.0
    # The watcher re-reads Windows' verdict at least this often (~1.5 ms a read, nothing sent), on
    # top of the NetworkStatusChanged notification - a safety net for a missed event.
    WINDOWS_REFRESH_SEC: Final[float] = 10.0
    # NetworkConnectivityLevel (Windows.Networking.Connectivity).
    WINDOWS_LEVEL_NONE: Final[int] = 0
    WINDOWS_LEVEL_LOCAL: Final[int] = 1
    WINDOWS_LEVEL_CONSTRAINED: Final[int] = 2
    WINDOWS_LEVEL_INTERNET: Final[int] = 3
    # Stand-down: Windows' verdict is ignored when active probing is off (S6 §3/§4). Both are HKLM
    # values readable without elevation, read at start and on each network change.
    PROBING_KEY: Final[str] = r"SYSTEM\CurrentControlSet\Services\NlaSvc\Parameters\Internet"
    PROBING_VALUE: Final[str] = "EnableActiveProbing"
    PROBING_POLICY_KEY: Final[str] = r"SOFTWARE\Policies\Microsoft\Windows\NetworkConnectivityStatusIndicator"
    PROBING_POLICY_VALUE: Final[str] = "NoActiveProbe"
    # Windows' verdict, persisted as its own lane (design §1.3): 1.0 per probe cycle, written only
    # while the state is "Windows reports no internet" / "limited". Never a loss series, never
    # counted as a drop. New metrics rows - no schema change.
    STAT_WINDOWS_NO_INTERNET: Final[str] = "conn_windows_no_internet"
    STAT_WINDOWS_LIMITED: Final[str] = "conn_windows_limited"
    # The hover card's one-time "Double-click for your connection history" line (2.3 C10 teach-in-place)
    # points at the connection history (C5): while the widget shows a connection mark, a double-click
    # with the default action (open the Monitor) opens the history instead (input_handler).
    TEACH_LINE_ENABLED: Final[bool] = True


class ConnectionAlertConstants:
    """Drop / restore notifications (2.3 C1a, core/connection_alerts.py; design-signature §3.1 and the
    owner's answers of 2026-12-07). They read the ONE connection state - never a second drop rule."""
    # A drop is notified only once its state has lasted this long (shorter ones are history only).
    MIN_DOWN_SEC: Final[float] = 60.0
    # A drop BEGINNING within this long after app start, a resume from sleep or a network switch is
    # never notified (the 20-cycle sleep/resume gate: 0 toasts).
    QUIET_AFTER_CHANGE_SEC: Final[float] = 90.0
    # "Back" is said only once the connection has been back this long (flap debounce).
    RESTORE_DEBOUNCE_SEC: Final[float] = 15.0
    # A new drop within this long after a "back" continues the same outage: no new entry, the same
    # notification is replaced.
    COALESCE_SEC: Final[float] = 120.0
    # At most this many "lost" banners per rolling RATE_WINDOW_SEC; the next drop becomes one "keeps
    # dropping" notice, then silence until the window clears.
    RATE_LIMIT: Final[int] = 3
    RATE_WINDOW_SEC: Final[float] = 3600.0
    # An open "lost" notification whose state is neither still down nor confirmed back for this long
    # (the router stopped answering pings, another network, checks paused) is removed silently - it
    # can no longer be confirmed either way, and must not sit in Action Center claiming a drop.
    STALE_REMOVE_SEC: Final[float] = 600.0
    # While an outage is open the notifier re-checks its clocks this often (its own timer; nothing
    # runs while all is well). A gap longer than SLEEP_GAP_SEC between two checks is a sleep (or a
    # hung GUI): treated like a resume - the outage restores with no duration, a pending one is dropped.
    TICK_MS: Final[int] = 5_000
    SLEEP_GAP_SEC: Final[float] = 30.0
    # Windows' own toast expiry is 3 days; a connection notice is stale long before that.
    TOAST_EXPIRY_SEC: Final[float] = 24 * 3600.0
    # The toast group every connection notification shares (Tag = one outage, Group = this).
    TOAST_GROUP: Final[str] = "connection"
    # The in-app card (portable builds, or no toast identity) closes itself after this long - counted
    # only while the user is at the screen (not CARD_MAX_IDLE_S idle, not locked) and the pointer is
    # not on the card. A card that cannot be shown because of a fullscreen app, a presentation, a
    # modal dialog of ours or Do not disturb is dropped, never queued - the drop is still in the history.
    CARD_DISMISS_MS: Final[int] = 15_000
    # The user is away after this many seconds of no input (or while the session is locked) - the
    # update offer's rule. A card posted while the user is away is HELD (only the latest one: a
    # "back" replaces the "lost") and shown on the first input after they return; one held longer
    # than TOAST_EXPIRY_SEC is dropped silently, as Windows drops an expired toast (2.3, owner 12-10).
    CARD_MAX_IDLE_S: Final[int] = 120
    # While a card is held or on screen, its clock (return from away, the dismiss countdown, hover)
    # is re-checked this often; nothing runs while there is no card.
    CARD_TICK_MS: Final[int] = 1_000
    # The pointer on the card pauses its countdown - only once it has come in from outside since the
    # card appeared (a pointer parked where the card opened is not reading it), and for at most this
    # many seconds in all (a pointer left resting on it does not keep it up for good).
    CARD_HOVER_PAUSE_MAX_S: Final[float] = 60.0


class ConnectionHistoryConstants:
    """The connection history sheet (2.3 C5, core/connection_history.py, views/monitor/
    connection_history_sheet.py). The drop rule is NOT here: every drop comes from
    summaries.monitor_outages over the persisted loss series - the Overview's own call."""
    # The sheet's ranges (constants.data.history_period keys - the same windows the Overview's
    # timeline uses, so a range both show reads the same drops) and the one it opens on.
    RANGES: Final[Tuple[str, ...]] = ("TIMELINE_24_HOURS", "TIMELINE_WEEK", "TIMELINE_MONTH", "TIMELINE_ALL")
    DEFAULT_RANGE: Final[str] = "TIMELINE_WEEK"
    # The latency / loss graph is read in about this many bins across the range (never finer than one
    # probe cycle): enough for a sheet-wide chart, few enough to read a month in well under a second.
    GRAPH_BINS: Final[int] = 360
    # A notification's outage id (its start, epoch s) selects the list row it falls in, or the nearest
    # one starting within this many seconds of it (the persisted run can start a cycle or two apart).
    ENTRY_MATCH_SEC: Final[float] = 60.0
    # An outage the live state still holds is "ongoing" when its last stored row is at most this old:
    # rows reach the database on the 10 s persist tick, plus the gap rule's slack.
    ONGOING_LAG_SEC: Final[float] = 45.0
    # An adapter down/up pair this close to a wake-up or an app start (or to the sleep / exit before
    # it) is the adapter re-associating, not a disconnect: within RESUME_QUIET_SEC of the wake plus one
    # link poll (NetworkSpeedConstants.LINK_STATS_POLL_INTERVAL_SEC) it is collapsed away.
    ADAPTER_WAKE_POLL_SLACK_SEC: Final[float] = 5.0
    # "Before {date}, only drops recorded by version 2.2.3 or later are shown" - only when the range
    # reaches more than this far into the hour tier (a month's range ends a few minutes into it).
    REACH_NOTE_MIN_SEC: Final[int] = 6 * 3600


class UsageOdometerConstants:
    """The data-usage odometer's launch reconciliation (counter snapshot persisted with the total)."""
    # metadata-table key holding the JSON counter snapshot written in the same transaction as the
    # usage_counter row. A key/value row, not a column: no schema change, no migration.
    SNAPSHOT_METADATA_KEY: Final[str] = "usage_counter_snapshot"
    SNAPSHOT_FORMAT_VERSION: Final[int] = 1
    # metadata-table key holding the odometer's re-key memory (periods it left and their anchors, JSON),
    # written in the same transaction as the usage_counter row; deleted with it by a usage reset.
    REKEY_MEMORY_METADATA_KEY: Final[str] = "usage_rekey_memory"
    # Two psutil.boot_time() readings belong to the same boot session when they agree within this.
    # On Windows boot_time() is wall-clock now minus uptime, so it jitters (~1 s, psutil #1007) and
    # follows wall-clock corrections; two different boots are always at least one whole session
    # apart. Erring wide only risks treating a sub-30 s session as "same boot", and the
    # counters-went-backwards guard still catches a reboot (its counters restart from zero).
    BOOT_TIME_TOLERANCE_SEC: Final[float] = 30.0
    # A stored billing period starting more than this many days after today cannot be real: the clock
    # ran ahead for a poll and advanced the forward-only period key (WidgetState._maybe_reanchor re-keys
    # it). Small enough to catch any clock that crossed a reset day ahead; large enough that a clock a
    # little slow at a boundary (time-zone change, NTP correction) never re-keys. Accepted cost: a clock
    # ahead by less than this across a reset day rolls the period over up to that much early (the
    # bytes of those hours count toward the new period); the period key then simply stays correct.
    FUTURE_PERIOD_TOLERANCE_DAYS: Final[int] = 2
    # The cap card's "NetSpeedTray ran N% of this period" line (F19) reads the recorded sessions, whose
    # live one ends at its last 10 s heartbeat. A gap this short before now is that heartbeat lag, not
    # time the app was closed - without it a cap reset an hour ago could never read 100%.
    COVERAGE_HEARTBEAT_SLACK_SEC: Final[int] = 30


class MetricsEndpointConstants:
    """The opt-in localhost metrics endpoint (2.2 scope B): Prometheus text exposition at GET /metrics.

    Loopback-only by construction - HOST (and [::1] on the same port, held so nothing else can squat
    it) are the only addresses the server ever binds, and a peer that is not loopback is refused anyway. Off by default (config ``metrics_endpoint_enabled``)."""
    HOST: Final[str] = "127.0.0.1"
    # 9184 - in the Prometheus default-port wiki it belongs to the Twitch exporter, which is very
    # unlikely to run on the same Windows desktop (the whole 9100-9999 block is allocated; 9182, the
    # Windows exporter, is the one neighbour that WOULD clash, so it is avoided). Configurable.
    DEFAULT_PORT: Final[int] = 9184
    MIN_PORT: Final[int] = 1024     # no privileged / well-known ports
    MAX_PORT: Final[int] = 65535
    PATH: Final[str] = "/metrics"
    # Prometheus text exposition format 0.0.4 (what Prometheus, Grafana Alloy, vmagent and Telegraf read).
    CONTENT_TYPE: Final[str] = "text/plain; version=0.0.4; charset=utf-8"
    # Hosts a legitimate local scraper sends in its Host header. Anything else (a DNS-rebinding web page
    # that resolved its own name to 127.0.0.1) is refused, so a browser tab cannot read the metrics.
    ALLOWED_HOST_NAMES: Final[Set[str]] = {"127.0.0.1", "localhost", "[::1]"}
    # At most this many connections are served at once; extras are closed unanswered.
    MAX_CONCURRENT: Final[int] = 4
    # The WHOLE request (line + headers) must arrive within this long, however it is trickled.
    REQUEST_TIMEOUT_SEC: Final[float] = 2.0
    # Token bucket: sustained requests per second, and the burst on top. A scraper asks every 5-60 s.
    RATE_LIMIT_PER_SEC: Final[float] = 5.0
    RATE_LIMIT_BURST: Final[int] = 10
    # How often serve_forever() checks for shutdown - bounds how long stop() blocks the caller.
    POLL_INTERVAL_SEC: Final[float] = 0.2
    # How long stop() waits for the serving thread to end.
    STOP_JOIN_TIMEOUT_SEC: Final[float] = 3.0
    # Total time stop() waits for in-flight handler threads (daemons, so one that overstays never
    # blocks quitting). They see the stop flag within POLL_INTERVAL_SEC, so this is ample.
    HANDLER_JOIN_BUDGET_SEC: Final[float] = 0.5
    # Request line longer than this is refused (414) - the only valid one is "GET /metrics HTTP/1.1".
    MAX_REQUEST_LINE: Final[int] = 512
    # Status values the manager reports to Settings.
    STATE_OFF: Final[str] = "off"
    STATE_RUNNING: Final[str] = "running"
    STATE_ERROR: Final[str] = "error"


class NetworkConstants:
    """Container for network-related constant groups."""
    def __init__(self) -> None:
        self.units = UnitConstants()
        self.speed = NetworkSpeedConstants()
        self.interface = InterfaceConstants()
        self.latency = LatencyConstants()
        self.connection = ConnectionStateConstants()
        self.alerts = ConnectionAlertConstants()
        self.history = ConnectionHistoryConstants()
        self.usage = UsageOdometerConstants()
        self.metrics = MetricsEndpointConstants()

# Singleton instance for easy access
network = NetworkConstants()