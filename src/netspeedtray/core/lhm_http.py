"""LibreHardwareMonitor HTTP sensor source.

LibreHardwareMonitor 0.9.5 and newer expose sensor data through the built-in
web server instead of WMI.  This module intentionally depends only on the
Python standard library and quietly returns ``None`` when the endpoint is not
available, allowing callers to retain their existing WMI/native fallbacks.
"""

from __future__ import annotations

import base64
import http.client
import json
import logging
import math
import re
import socket
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterator, Optional, Tuple

from netspeedtray import constants


logger = logging.getLogger("NetSpeedTray.LhmHttp")

_NUMBER_RE = re.compile(r"[-+]?(?:\d+(?:[.,]\d+)?|[.,]\d+)")
_CPU_PREFIXES = ("/amdcpu/", "/intelcpu/")
_GPU_PREFIXES = (
    "/gpu-nvidia/", "/gpu-amd/", "/gpu-intel/", "/gpu-intel-integrated/",
    "/nvidiagpu/", "/amdgpu/", "/intelgpu/",
)
# AMD APU graphics: "AMD Radeon(TM) Graphics", "Radeon Vega 8 Graphics", "Radeon 780M Graphics",
# "Radeon 890M". Discrete cards are "RX ...", "Pro ...", "VII" and never end in a model number + M.
_AMD_IGPU_MODEL_RE = re.compile(r"\b\d{3,4}m\b")
_AMD_DGPU_TOKENS = ("rx", "pro", "vii")
# A GPU's temperature is its die: Core, then Hot Spot, then any other sensor (#236). Voltage-
# regulator, memory, liquid and PLX-bridge sensors are other parts of the card, so they rank LAST -
# used only as a card's own last resort (an APU whose only LHM temperature is "GPU VR SoC"), never
# ahead of a die sensor. Cards are never mixed: a reading only ever comes from its own group.
_GPU_TEMP_PRIORITY = ("GPU Core", "Core", "GPU Hot Spot", "Hot Spot")
_GPU_TEMP_NOT_THE_DIE = ("vr ", "vrm", "vddc", "memory", "junction", "liquid", "plx")
_GPU_POWER_PRIORITY = ("GPU Package", "GPU Total", "Total Board Power", "Board Power", "GPU PPT",
                       "GPU Core")
_GPU_LOAD_NAME = "gpu core"
_CPU_TEMP_PRIORITY = (
    "Core (Tctl/Tdie)", "CPU Package", "Tctl/Tdie", "Tdie",
    "Tctl", "Package", "Core Max", "CCD1 (Tdie)", "CCD",
)


@dataclass(frozen=True)
class LhmSensor:
    name: str
    sensor_type: str
    sensor_id: str
    hardware_id: str
    hardware_name: str
    value: float


@dataclass(frozen=True)
class LhmGpu:
    hardware_id: str
    hardware_name: str
    temperature: Optional[float] = None
    temperature_sensor: Optional[str] = None
    power: Optional[float] = None
    power_sensor: Optional[str] = None
    # C8 (2.3): LHM's "GPU Core" load, % - its NvAPI / ADL reading on NVIDIA / AMD cards. The second
    # utilization source after the maker's own library; None = no such sensor in this group.
    load: Optional[float] = None


@dataclass(frozen=True)
class LhmSnapshot:
    cpu_temp: Optional[float] = None
    cpu_temp_sensor: Optional[str] = None
    cpu_power: Optional[float] = None
    cpu_power_sensor: Optional[str] = None
    gpus: Tuple[LhmGpu, ...] = ()

    @property
    def preferred_gpu(self) -> Optional[LhmGpu]:
        return min(self.gpus, key=_gpu_rank) if self.gpus else None

    def gpu_for(self, vendor_id: int, name: str = "",
                integrated: Optional[bool] = None) -> Optional[LhmGpu]:
        """The GPU group for the adapter the user picked (#236), or None - "no sensor of THIS GPU",
        never another card's reading.

        Same maker only (hardware id or name). Among those: the one LHM names exactly as DXGI does;
        else the one on the same side of integrated / discrete (``integrated``, from DXGI's dedicated
        memory; LHM says so in its id - /gpu-intel-integrated/ - or the AMD APU name). Two or more
        candidates left (two identical cards, two same-maker GPUs LHM cannot tell apart): None."""
        from netspeedtray.core.gpu_adapters import sensor_matches_vendor
        same = [g for g in self.gpus
                if sensor_matches_vendor(g.hardware_id, vendor_id)
                or sensor_matches_vendor(g.hardware_name, vendor_id)]
        wanted = (name or "").strip().casefold()
        named = [g for g in same if wanted and g.hardware_name.strip().casefold() == wanted]
        if len(named) == 1:
            return named[0]
        if named:
            return None
        if integrated is not None:
            same = [g for g in same if lhm_gpu_is_integrated(g) == integrated]
        return same[0] if len(same) == 1 else None


def parse_lhm_value(value: Any) -> Optional[float]:
    """Parse values such as ``58,9 °C`` and ``56.8 W`` safely."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        result = float(value)
    else:
        match = _NUMBER_RE.search(str(value).strip())
        if not match:
            return None
        try:
            result = float(match.group(0).replace(",", "."))
        except ValueError:
            return None
    return result if math.isfinite(result) else None


def _raw_number(value: Any) -> Optional[float]:
    """A JSON number only (bools, strings, null and non-finite values are not readings)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def _is_fahrenheit(raw: str) -> bool:
    text = raw.strip().casefold()
    return text.endswith("°f") or text.endswith("℉") or text.endswith(" f")


def _walk_nodes(
    node: Any, hardware_id: str = "", hardware_name: str = ""
) -> Iterator[Tuple[dict, str, str]]:
    if not isinstance(node, dict):
        return
    current_id = str(node.get("HardwareId") or hardware_id).strip().lower()
    current_name = hardware_name
    if node.get("HardwareId"):
        current_name = str(node.get("Text") or "").strip()
    yield node, current_id, current_name
    children = node.get("Children")
    if isinstance(children, list):
        for child in children:
            yield from _walk_nodes(child, current_id, current_name)


def _iter_sensors(data: Any) -> Iterator[LhmSensor]:
    for node, hardware_id, hardware_name in _walk_nodes(data):
        sensor_id = str(node.get("SensorId") or "").strip().lower()
        sensor_type = str(node.get("Type") or "").strip().lower()
        if not sensor_id or not sensor_type:
            continue
        # Current LHM also publishes RawValue: the unformatted reading as a JSON number (always
        # Celsius/Watts, no locale). Prefer it; older builds only have the display string.
        value = _raw_number(node.get("RawValue"))
        if value is None:
            raw_value = node.get("Value")
            value = parse_lhm_value(raw_value)
            if value is None:
                continue
            if sensor_type == "temperature" and isinstance(raw_value, str) and _is_fahrenheit(raw_value):
                # LHM can be set to display Fahrenheit, and Value carries the display string.
                value = (value - 32.0) * 5.0 / 9.0
        yield LhmSensor(
            name=str(node.get("Text") or "").strip(),
            sensor_type=sensor_type,
            sensor_id=sensor_id,
            hardware_id=hardware_id,
            hardware_name=hardware_name,
            value=value,
        )


def _belongs_to(sensor: LhmSensor, prefixes: Tuple[str, ...]) -> bool:
    return sensor.sensor_id.startswith(prefixes) or sensor.hardware_id.startswith(prefixes)


def _pick(sensors: list[LhmSensor], priorities: Tuple[str, ...],
          require_match: bool = False) -> Optional[LhmSensor]:
    if not sensors:
        return None
    names = {name.casefold(): index for index, name in enumerate(priorities)}

    def rank(sensor: LhmSensor) -> Tuple[int, str]:
        name = sensor.name.casefold()
        exact = names.get(name)
        if exact is not None:
            return exact, sensor.sensor_id
        for index, preferred in enumerate(priorities):
            if preferred.casefold() in name:
                return len(priorities) + index, sensor.sensor_id
        return len(priorities) * 2, sensor.sensor_id

    best = min(sensors, key=rank)
    if require_match and rank(best)[0] >= len(priorities) * 2:
        return None
    return best


def _pick_cpu_temp(sensors: list[LhmSensor]) -> Optional[LhmSensor]:
    """Package/Tctl-style die sensor first, then Core Max, then the HOTTEST core - never Core #1 by
    accident of ordering, and never a "Distance to TjMax" (a headroom, not a temperature)."""
    sensors = [s for s in sensors if "distance to tjmax" not in s.name.casefold()]
    named = _pick(sensors, _CPU_TEMP_PRIORITY, require_match=True)
    if named is not None:
        return named
    cores = [s for s in sensors
             if "core" in s.name.casefold() and "average" not in s.name.casefold()]
    if cores:
        return max(cores, key=lambda s: (s.value, s.sensor_id))
    return _pick(sensors, _CPU_TEMP_PRIORITY)


def _is_amd_igpu(name: str) -> bool:
    if "radeon" not in name:
        return False
    if any(token in name for token in ("integrated", " igpu", "radeon(tm) graphics")):
        return True
    # Discrete words win over the model-number pattern: laptop dGPUs carry an "M" model too
    # ("RX 6800M", "RX 7600M XT", "Pro W6600M").
    words = set(re.findall(r"[a-z0-9]+", name))
    if words.intersection(_AMD_DGPU_TOKENS):
        return False
    if _AMD_IGPU_MODEL_RE.search(name):
        return True
    return "graphics" in words


def lhm_gpu_is_integrated(gpu: LhmGpu) -> bool:
    """LHM's own word that a GPU group is integrated: its id (/gpu-intel-integrated/) or name."""
    ident = gpu.hardware_id.casefold()
    name = gpu.hardware_name.casefold()
    return "integrated" in ident or " igpu" in name or "integrated" in name or _is_amd_igpu(name)


def _gpu_rank(gpu: LhmGpu) -> Tuple[int, str]:
    ident = gpu.hardware_id.casefold()
    name = gpu.hardware_name.casefold()
    if "nvidia" in ident or "nvidia" in name:
        return 0, ident
    integrated = ("integrated" in ident or " igpu" in name or "integrated" in name
                  or _is_amd_igpu(name))
    if not integrated and ("amd" in ident or "atigpu" in ident or "radeon" in name):
        return 1, ident
    if "intel" in ident or "intel" in name:
        return 2, ident
    return 3, ident


def parse_snapshot(data: Any) -> LhmSnapshot:
    """Convert LHM's nested JSON tree into the readings NetSpeedTray uses."""
    sensors = list(_iter_sensors(data))
    cpu_temps = [
        sensor for sensor in sensors
        if sensor.sensor_type == "temperature"
        and _belongs_to(sensor, _CPU_PREFIXES)
        and 0.0 < sensor.value < 150.0
    ]
    cpu_powers = [
        sensor for sensor in sensors
        if sensor.sensor_type == "power"
        and _belongs_to(sensor, _CPU_PREFIXES)
        and 0.0 < sensor.value < 1000.0
    ]
    cpu_temp = _pick_cpu_temp(cpu_temps)
    cpu_power = _pick(cpu_powers, ("CPU Package", "Package", "CPU Total", "Total"))

    gpus = gpu_groups([s for s in sensors if _belongs_to(s, _GPU_PREFIXES)])

    return LhmSnapshot(
        cpu_temp=cpu_temp.value if cpu_temp else None,
        cpu_temp_sensor=cpu_temp.name if cpu_temp else None,
        cpu_power=cpu_power.value if cpu_power else None,
        cpu_power_sensor=cpu_power.name if cpu_power else None,
        gpus=gpus,
    )


def _is_gpu_die_temp(sensor: LhmSensor) -> bool:
    name = sensor.name.casefold() + " "
    return not any(word in name for word in _GPU_TEMP_NOT_THE_DIE)


def gpu_groups(sensors: list[LhmSensor]) -> Tuple[LhmGpu, ...]:
    """One LhmGpu per GPU hardware node, best-ranked first (discrete before integrated).

    Temperature and power are picked INSIDE one hardware group, so a group's two readings are always
    the same card's. Shared by the web-server snapshot and the WMI fallback (#236), whose sensors carry
    no hardware id - their group is the sensor identifier's hardware part (/gpu-amd/0)."""
    grouped: dict[Tuple[str, str], list[LhmSensor]] = {}
    for sensor in sensors:
        hardware_id = sensor.hardware_id or sensor.sensor_id.rsplit("/", 2)[0]
        grouped.setdefault((hardware_id, sensor.hardware_name), []).append(sensor)

    gpus = []
    for (hardware_id, hardware_name), gpu_sensors in grouped.items():
        temps = [s for s in gpu_sensors if s.sensor_type == "temperature" and 0.0 < s.value < 150.0]
        powers = [s for s in gpu_sensors if s.sensor_type == "power" and 0.0 < s.value < 1000.0]
        temp = (_pick([s for s in temps if _is_gpu_die_temp(s)], _GPU_TEMP_PRIORITY)
                or _pick(temps, _GPU_TEMP_PRIORITY))
        power = _pick(powers, _GPU_POWER_PRIORITY)
        # Only the core load by name: an Intel iGPU's "D3D 3D" loads are PDH's own counters, and memory /
        # video-engine loads are not the GPU's utilization.
        loads = [s for s in gpu_sensors if s.sensor_type == "load" and 0.0 <= s.value <= 100.0
                 and s.name.strip().casefold() == _GPU_LOAD_NAME]
        load = min(loads, key=lambda s: s.sensor_id) if loads else None
        if temp is not None or power is not None:
            gpus.append(LhmGpu(
                hardware_id=hardware_id,
                hardware_name=hardware_name,
                temperature=temp.value if temp else None,
                temperature_sensor=temp.name if temp else None,
                power=power.value if power else None,
                power_sensor=power.name if power else None,
                load=load.value if load else None,
            ))
    return tuple(sorted(gpus, key=_gpu_rank))


class LhmHttpStatusError(ValueError):
    """The port answered HTTP, but not with data.json (LHM auth on, wrong interface, another app).

    The message is the status only - never a header, so a failure line cannot carry credentials."""

    def __init__(self, status: int) -> None:
        super().__init__(f"HTTP {status}")
        self.status = status


def _require_lhm_root(data: Any) -> Any:
    """LHM's data.json root is {"Text": "Sensor", "Children": [...]}. Anything else on the port is
    not LHM, and must back off like any other failure rather than parse as an empty success."""
    if (not isinstance(data, dict) or data.get("Text") != "Sensor"
            or not isinstance(data.get("Children"), list)):
        raise ValueError("not a LibreHardwareMonitor data.json")
    return data


class _DeadlineSocket(socket.socket):
    """A TCP socket whose every read gets only what is left of one overall deadline.

    A plain socket timeout applies per read, so a server that trickles one byte at a time can
    hold the caller for (bytes x timeout). http.client reads through ``makefile()``, which calls
    ``recv_into`` on this object - re-arming the timeout there bounds the status line, headers
    and body together.
    """

    deadline: float = 0.0

    def _arm(self) -> None:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("LHM HTTP request exceeded its deadline")
        self.settimeout(remaining)

    def recv_into(self, *args: Any, **kwargs: Any) -> int:
        self._arm()
        return super().recv_into(*args, **kwargs)

    def recv(self, *args: Any, **kwargs: Any) -> bytes:
        self._arm()
        return super().recv(*args, **kwargs)


class _DeadlineHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection on a _DeadlineSocket. http.client never consults proxy settings, so a
    system or corporate proxy can never see (or slow down) a loopback sensor read."""

    def __init__(self, host: str, port: int, connect_timeout: float, deadline: float) -> None:
        super().__init__(host, port, timeout=connect_timeout)
        self._deadline = deadline
        # True once the TCP connect was accepted: a later failure (a busy or hung server that never
        # answers) is NOT "nothing listening" (2.2.2 D6 review M1).
        self.connected_ok = False

    def connect(self) -> None:
        sock = _DeadlineSocket(socket.AF_INET, socket.SOCK_STREAM)
        sock.deadline = self._deadline
        try:
            sock.settimeout(max(0.001, min(self.timeout, self._deadline - time.monotonic())))
            sock.connect((self.host, self.port))
            self.connected_ok = True
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except BaseException:
            sock.close()
            raise
        self.sock = sock


class SourceOutage:
    """One INFO line when a sensor source that WAS working is lost mid-session, and one when it comes
    back - the once-per-episode style of #511's ``FailureEpisode``, for a source that is optional.

    Nothing is logged before the source has worked once (that is "not found", logged elsewhere), and
    further failures inside an outage are silent: the outage is one episode. A source that flaps
    (LHM restarting, a sleep/resume) cannot flood the log: an outage starting within ``quiet_s`` of
    the last reported one is logged at DEBUG and counted, and the next reported outage says how many
    were folded into it; a folded outage that outlasts ``quiet_s`` is reported then ("still lost"), so
    the caller should keep calling ``failed()`` while the source stays down. Its "back" line follows
    its "lost" line's level. Not thread-safe: one per
    owner, used on the owner's (monitor) thread."""

    def __init__(self, logger_: logging.Logger, what: str, *, quiet_s: float = 600.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.logger = logger_
        self.what = what
        self.quiet_s = float(quiet_s)
        self._clock = clock
        self.ever_ok = False
        self._lost_at: Optional[float] = None
        self._lost_reported = False
        self._last_report: Optional[float] = None
        self._folded = 0     # outages logged at DEBUG since the last reported one

    @property
    def lost(self) -> bool:
        return self._lost_at is not None

    def succeeded(self) -> bool:
        """Record a good read. Returns True on the FIRST one ever (the caller logs its own
        "connected" line); a recovery logs the "back" line here and returns False."""
        first = not self.ever_ok
        self.ever_ok = True
        if self._lost_at is not None:
            level = logging.INFO if self._lost_reported else logging.DEBUG
            self.logger.log(level, "Hardware monitor: %s is back after %.0f s.",
                            self.what, self._clock() - self._lost_at)
            self._lost_at = None
        return first

    def failed(self, reason: str) -> None:
        """Record a failed read. Logs only at the start of an outage of a source that has worked - or
        once more, when an outage folded to DEBUG outlasts ``quiet_s``: that is no flap, and without
        the line the log's last word on the source would be the previous outage's "is back"."""
        if not self.ever_ok:
            return
        now = self._clock()
        if self._lost_at is not None:
            if not self._lost_reported and now - (self._last_report or 0.0) >= self.quiet_s:
                others = self._folded - 1   # this outage was counted as folded when it began
                folded = (f" ({others} shorter outage(s) since the last report)" if others > 0 else "")
                self.logger.info("Hardware monitor: %s is still lost after %.0f s (%s)%s; its "
                                 "readings show N/A or fall back until it returns.",
                                 self.what, now - self._lost_at, reason, folded)
                self._last_report = now
                self._lost_reported = True
                self._folded = 0
            return
        self._lost_at = now
        if self._last_report is None or now - self._last_report >= self.quiet_s:
            folded = (f" ({self._folded} shorter outage(s) since the last report)"
                      if self._folded else "")
            self.logger.info("Hardware monitor: lost %s, which was working (%s)%s; its readings "
                             "show N/A or fall back until it returns.", self.what, reason, folded)
            self._last_report = now
            self._lost_reported = True
            self._folded = 0
        else:
            self._folded += 1
            self._lost_reported = False
            self.logger.debug("Hardware monitor: lost %s again (%s).", self.what, reason)


def lhm_process_running() -> bool:
    """True when a LibreHardwareMonitor process runs in this Windows session or any other (2.2.2 D6).

    By image name through psutil (``constants.lhm.PROCESS_NAMES``): a local process list, no network
    and no admin rights. LHM usually runs elevated; Windows still gives a standard user its image name
    (PROCESS_QUERY_LIMITED_INFORMATION). ``proc.name()`` per process, not ``process_iter(["name"])``:
    that form writes ``.info`` on psutil's shared, cached Process objects, which the Monitor's
    Hardware worker reads on another thread (review M2). A process whose name can't be read is
    skipped. Never raises: an error is "not seen", which only means the notice it feeds stays hidden."""
    try:
        import psutil
        names = constants.lhm.PROCESS_NAMES
        for proc in psutil.process_iter():
            try:
                name = proc.name()
            except psutil.Error:
                continue
            if name and str(name).casefold() in names:
                return True
    except Exception as e:
        logger.debug("LibreHardwareMonitor process check failed: %s", e)
    return False


class LhmHttpClient:
    """Small client with a per-poll cache and a quiet failure backoff.

    ``get_snapshot()`` never raises and never blocks longer than ``total_deadline`` seconds.

    Optional HTTP Basic credentials (LHM's Options > Remote Web Server > Authentication) are sent only
    when ``host`` is loopback (``constants.lhm.AUTH_ALLOWED_HOSTS``), and are never logged. ``status``
    says what the last attempt found (``constants.lhm.STATUS_*``) for Settings > Hardware.

    After an attempt that found nothing listening (``STATUS_NOT_FOUND``), ``process_probe`` (default
    ``lhm_process_running``) says whether LibreHardwareMonitor itself is running: ``process_running``
    is then True / False - None while unknown (no such failure yet, a success, or reconfigured). It runs
    at the probe's own cadence, once per failed attempt - so once per backoff window - never per poll -
    and only when the TCP connect itself failed: a server that accepted and then went silent is
    running, not off (review M1). The answer expires after PROCESS_RESULT_TTL_SEC: polling stops when
    temperatures are turned off, and an old answer must not keep a notice up (review M3).
    """

    def __init__(
        self,
        host: str = constants.lhm.HTTP_HOST,
        port: int = constants.lhm.HTTP_PORT,
        path: str = constants.lhm.HTTP_PATH,
        connect_timeout: float = constants.lhm.CONNECT_TIMEOUT_SEC,
        total_deadline: float = constants.lhm.TOTAL_DEADLINE_SEC,
        cache_seconds: float = constants.lhm.CACHE_SEC,
        failure_backoff_seconds: float = constants.lhm.FAILURE_BACKOFF_SEC,
        max_response_bytes: int = constants.lhm.MAX_RESPONSE_BYTES,
        username: str = "",
        password: str = "",
        process_probe: Optional[Callable[[], bool]] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.host = host
        self.port = port
        self._username = username or ""
        self._password = password or ""
        self.path = path
        self.connect_timeout = connect_timeout
        self.total_deadline = total_deadline
        self.cache_seconds = cache_seconds
        self.failure_backoff_seconds = failure_backoff_seconds
        self.max_response_bytes = max_response_bytes
        self._cached_at = 0.0
        self._cached: Optional[LhmSnapshot] = None
        self._retry_after = 0.0
        self._last_failure: Optional[str] = None
        self.status: str = constants.lhm.STATUS_UNKNOWN
        self._process_probe: Callable[[], bool] = process_probe or lhm_process_running
        self.process_running: Optional[bool] = None
        self._process_checked_at: Optional[float] = None
        self._clock = clock
        self._connect_accepted = False   # the last attempt's TCP connect completed (review M1)
        self._server_off_logged = False
        self._outage = SourceOutage(logger, "the LibreHardwareMonitor web server")

    @property
    def server_off(self) -> bool:
        """Nothing accepted a connection on the port, but LibreHardwareMonitor is running: its web
        server is off (or on another port). Settings > Hardware explains how to turn it on (2.2.2 D6).
        False once the process answer is older than PROCESS_RESULT_TTL_SEC."""
        if self.status != constants.lhm.STATUS_NOT_FOUND or self.process_running is not True:
            return False
        at = self._process_checked_at
        return at is not None and self._clock() - at <= constants.lhm.PROCESS_RESULT_TTL_SEC

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}{self.path}"

    @property
    def has_credentials(self) -> bool:
        return bool(self._username or self._password)

    def configure(self, port: int, username: str = "", password: str = "") -> None:
        """Apply Settings > Hardware's port and credentials. Call on the polling thread (run() does).

        A change drops the cached reading and the backoff, so the next poll tries the new settings
        at once. The failure-log dedupe is kept: retyping a wrong password logs nothing new."""
        username, password = username or "", password or ""
        if (port, username, password) == (self.port, self._username, self._password):
            return
        self.port = port
        self._username, self._password = username, password
        self._cached = None
        self._retry_after = 0.0
        self.status = constants.lhm.STATUS_UNKNOWN
        self._forget_process()
        # Another endpoint: its first good read is a "reading ... at <url>" line, not a recovery.
        self._outage = SourceOutage(logger, "the LibreHardwareMonitor web server")

    def reset_backoff(self) -> None:
        """Forget a remembered failure so the next call tries the endpoint again."""
        self._retry_after = 0.0

    def _request_headers(self) -> dict:
        headers = {"Accept": "application/json"}
        # Loopback only: the password must never leave the machine (G2).
        if self.has_credentials and self.host in constants.lhm.AUTH_ALLOWED_HOSTS:
            # RFC 7617 with UTF-8; LHM (.NET HttpListener) compares the decoded name and password.
            token = base64.b64encode(f"{self._username}:{self._password}".encode("utf-8"))
            headers["Authorization"] = "Basic " + token.decode("ascii")
        return headers

    def _fetch_json(self) -> Any:
        conn = _DeadlineHTTPConnection(
            self.host, self.port, self.connect_timeout,
            deadline=time.monotonic() + self.total_deadline)
        try:
            conn.request("GET", self.path, headers=self._request_headers())
            response = conn.getresponse()
            if response.status != 200:
                raise LhmHttpStatusError(response.status)
            body = response.read(self.max_response_bytes + 1)
            if len(body) > self.max_response_bytes:
                raise ValueError("response too large")
            return _require_lhm_root(json.loads(body.decode("utf-8-sig")))
        finally:
            self._connect_accepted = bool(getattr(conn, "connected_ok", False))
            conn.close()

    def get_snapshot(self) -> Optional[LhmSnapshot]:
        now = time.monotonic()
        if self._cached is not None and now - self._cached_at < self.cache_seconds:
            return self._cached
        if now < self._retry_after:
            return None
        self._connect_accepted = False
        try:
            snapshot = parse_snapshot(self._fetch_json())
        except Exception as e:
            # Deliberately broad: this is an optional, best-effort source polled from the monitor
            # thread, where an escaping error drops the whole tick (network speeds included). Besides
            # OSError (refused, timeout, deadline) and ValueError (bad JSON, non-200), whatever else
            # answers on the port can raise http.client.HTTPException (BadStatusLine, IncompleteRead,
            # LineTooLong...), and a pathological tree can raise RecursionError.
            # CPU temperature, CPU power and GPU polling share this client. Remember the failure so
            # an unavailable/foreign endpoint costs one bounded attempt per backoff window, not one
            # per metric on every poll.
            self._retry_after = now + self.failure_backoff_seconds
            self._cached = None
            self.status = self._status_for(e)
            self._check_process()
            # Port in the key: moving to another port that fails the same way is a new line in the log.
            reason = f"{type(e).__name__}: {e} ({self.status}, port {self.port})"
            if reason != self._last_failure:
                self._last_failure = reason
                self._log_failure(e, reason)
            self._outage.failed(f"{type(e).__name__}: {e}")
            return None
        if self._outage.succeeded():
            # The first good read from this endpoint - a line the support bundle should show. A
            # recovery after an outage is SourceOutage's "is back" line instead.
            logger.info("Hardware monitor: reading the LibreHardwareMonitor web server at %s.", self.url)
        self._last_failure = None
        self._cached = snapshot
        self._cached_at = now
        self._retry_after = 0.0
        self.status = constants.lhm.STATUS_OK
        self._forget_process()
        return snapshot

    def _forget_process(self) -> None:
        self.process_running = None
        self._process_checked_at = None
        self._server_off_logged = False

    def _check_process(self) -> None:
        """After a failed attempt: is LHM running at all? Only when the connect itself failed - nothing
        listening. An endpoint that accepted (a 401, not LHM, or a server that accepted and then never
        answered) is running, and says more than the process list can. Never raises."""
        if self.status != constants.lhm.STATUS_NOT_FOUND or self._connect_accepted:
            self._forget_process()
            return
        try:
            self.process_running = bool(self._process_probe())
            self._process_checked_at = self._clock()
        except Exception as e:
            logger.debug("LibreHardwareMonitor process check failed: %s", e)
            self._forget_process()
            return
        if self.server_off and not self._server_off_logged:
            self._server_off_logged = True
            logger.info(
                "Hardware monitor: LibreHardwareMonitor is running, but nothing answers on %s - its web "
                "server is probably off (LHM: Options > Remote Web Server > Run) or on another port.",
                self.url)
        elif not self.server_off:
            self._server_off_logged = False

    def _status_for(self, e: BaseException) -> str:
        L = constants.lhm
        if isinstance(e, LhmHttpStatusError):
            if e.status == 401:
                return L.STATUS_AUTH_FAILED if self.has_credentials else L.STATUS_AUTH_REQUIRED
            return L.STATUS_OTHER
        if isinstance(e, OSError):   # refused, unreachable, timed out, deadline: nothing answered
            return L.STATUS_NOT_FOUND
        return L.STATUS_OTHER        # bad JSON, not LHM's tree, a broken HTTP reply, too large

    def _log_failure(self, e: BaseException, reason: str) -> None:
        """One line per distinct failure. Something serving HTTP there and refusing us is worth an
        INFO line in the support log; nothing listening stays at DEBUG. Never logs credentials -
        not even the user name."""
        L = constants.lhm
        if self.status == L.STATUS_AUTH_REQUIRED:
            logger.info(
                "Hardware monitor: %s asks for a user name and password (HTTP 401). If that is "
                "LibreHardwareMonitor with web-server authentication on, enter the same user name and "
                "password in Settings > Hardware.", self.url)
        elif self.status == L.STATUS_AUTH_FAILED:
            # LHM 0.9.5/0.9.6 save the password's SHA-256 and hash it AGAIN when they start, so after
            # every LHM restart the password the user chose stops working (fixed on LHM master).
            logger.info(
                "Hardware monitor: %s rejected the configured user name or password (HTTP 401). "
                "LibreHardwareMonitor 0.9.6 and older change their stored password every time they "
                "restart - set it again in LHM (Options > Remote Web Server > Authentication).",
                self.url)
        elif isinstance(e, LhmHttpStatusError):
            # One bound to a single LAN address answers 400 (http.sys) for 127.0.0.1.
            logger.info(
                "Hardware monitor: %s answered HTTP %d. If that is LibreHardwareMonitor, check its "
                "Remote Web Server port; up to v0.9.6 it must listen on all interfaces to answer "
                "127.0.0.1 (do not open port %d in the firewall), and once a newer LHM offers "
                "127.0.0.1, choose that.", self.url, e.status, self.port)
        else:
            logger.debug("LHM HTTP source unavailable at %s (%s); retrying in %.0f s.",
                         self.url, reason, self.failure_backoff_seconds)
