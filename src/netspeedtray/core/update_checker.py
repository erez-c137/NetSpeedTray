"""
Update Checker - checks for new releases via the GitHub Releases API.

Runs in a background thread to avoid blocking the UI. Emits Qt signals
when a result is available.
"""
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple

from PyQt6.QtCore import QObject, QThread, pyqtSignal

from netspeedtray import constants

logger = logging.getLogger(f"{constants.app.APP_NAME}.UpdateChecker")

RELEASES_URL = f"https://api.github.com/repos/{constants.app.GITHUB_OWNER}/{constants.app.GITHUB_REPO}/releases/latest"
# "Get beta versions" (2.3 C9): the first page of the release list, prereleases included. Only ever
# fetched for a user who opted in (beta_channel_enabled); everyone else stays on RELEASES_URL.
RELEASES_LIST_URL = (f"https://api.github.com/repos/{constants.app.GITHUB_OWNER}/"
                     f"{constants.app.GITHUB_REPO}/releases?per_page=30")
# A list page carries every release's notes and asset metadata: far bigger than one release, still
# bounded (a truncated payload fails to parse and lands in the normal failed path).
RELEASES_LIST_MAX_BYTES = 8_000_000
CHECK_INTERVAL_HOURS = 24
# A last_update_check stamp further in the future than this means the clock was set ahead and then
# corrected; the stamp is treated as stale, or automatic checks would stop until real time caught up.
FUTURE_STAMP_TOLERANCE_MINUTES = 5


_POLICY_TYPE_WARNED: set = set()   # (value name, hive, registry type) triples already logged


def policy_value_set(value_name: str) -> bool:
    """True when IT set the DWORD ``value_name`` nonzero under ``HKLM\\SOFTWARE\\Policies\\NetSpeedTray``
    or the same under HKCU. The two hives are OR-ed: either one set turns the thing off, and neither
    can re-enable what the other disabled. Read-only. A missing key, another value type (logged) or
    any read error means "no policy" - every NetSpeedTray policy only ever switches something OFF,
    so failing open never does anything the user has not already allowed. Cheap enough to call on
    every check and every menu open, so a policy pushed while the app runs applies without a restart."""
    try:
        import winreg
    except ImportError:  # not Windows
        return False
    key_path = constants.app.POLICY_REGISTRY_KEY
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            with winreg.OpenKey(hive, key_path, 0, winreg.KEY_READ) as key:
                value, value_type = winreg.QueryValueEx(key, value_name)
        except OSError:
            continue   # no key / no value / no access: this hive sets nothing
        if value_type not in (winreg.REG_DWORD, winreg.REG_QWORD):
            # Most likely a REG_SZ "1" from a hand-written script: say so (once per value, hive and
            # type - this runs on every menu open), or IT never learns why the policy "does nothing".
            if (value_name, hive, value_type) in _POLICY_TYPE_WARNED:
                continue
            _POLICY_TYPE_WARNED.add((value_name, hive, value_type))
            logger.warning("Ignoring the %s policy value under %s\\%s: it is registry type %s, not a "
                           "REG_DWORD.", value_name,
                           "HKLM" if hive == winreg.HKEY_LOCAL_MACHINE else "HKCU", key_path, value_type)
            continue
        if int(value) != 0:
            return True
    return False


def update_check_disabled_by_policy() -> bool:
    """True when IT has turned update checks off: a nonzero REG_DWORD (or REG_QWORD)
    ``DisableUpdateCheck`` under ``HKLM\\SOFTWARE\\Policies\\NetSpeedTray``, or the same under HKCU
    (U1). See policy_value_set."""
    return policy_value_set(constants.app.POLICY_DISABLE_UPDATE_CHECK_VALUE)


def automatic_update_checks_allowed(config: dict) -> bool:
    """The user's "Check for updates automatically" toggle AND no IT policy against it - the gate for
    every automatic check (should_check) and for showing an offer one found, which may wait (a
    fullscreen app, nobody at the screen) past the user turning checks off. Not the 24 h interval:
    a found offer is never 'due'."""
    return bool(config.get("check_for_updates", True)) and not update_check_disabled_by_policy()


def beta_updates_disabled_by_policy() -> bool:
    """True when IT has forced "Get beta versions" off: a nonzero DWORD ``DisableBetaUpdates`` under
    ``HKLM\\SOFTWARE\\Policies\\NetSpeedTray`` or the same under HKCU (2.3 C9). See policy_value_set."""
    return policy_value_set(constants.app.POLICY_DISABLE_BETA_UPDATES_VALUE)


def beta_channel_enabled(config: dict) -> bool:
    """The user opted in to beta versions (config ``beta_updates`` is exactly True) AND no IT policy
    forbids it. Fails closed: anything but a real True - a missing key, a hand-edited "true" - is
    off. Re-read on every check and again when its result arrives."""
    return (config or {}).get("beta_updates", False) is True and not beta_updates_disabled_by_policy()


# Pre-release stage ordering. An unrecognised stage sorts ABOVE these but still
# below any final release, so an unexpected tag can never look newer than a real one.
_PRERELEASE_STAGES = {"alpha": 0, "a": 0, "beta": 1, "b": 1, "rc": 2, "c": 2, "pre": 2}
_UNKNOWN_STAGE_RANK = 3


def _parse_version(version_str: str) -> Tuple[int, ...]:
    """
    Parse a release tag into a comparable tuple of ints.

    The tag is split into a release core and an optional pre-release suffix, then
    padded to a fixed shape so plain tuple comparison implements the ordering we
    need for a beta cycle::

        (major, minor, patch, is_final, stage_rank, stage_number)

    - ``1.3`` and ``1.3.0`` are the same release -> both ``(1, 3, 0, 1, 0, 0)``.
    - A final release outranks every pre-release of it (``is_final`` 1 beats 0),
      so ``2.2.0`` > ``2.2.0-beta.4``.
    - Successive pre-releases order correctly: ``beta.1`` < ``beta.2`` < ``rc.1``.
      Without this a beta tester is stranded, because every ``2.2.0-beta.N``
      compared EQUAL and `is_newer` could never advance between them.
    - Build metadata (``+abc``) never affects precedence, per semver.

    Never raises; an unparseable tag yields ``()`` so it sorts below everything.
    """
    cleaned = version_str.lstrip("vV").strip()
    cleaned = cleaned.split("+", 1)[0]              # build metadata is not precedence
    core, _, pre = cleaned.partition("-")

    release: list[int] = []
    for part in core.split("."):
        try:
            release.append(int(part))
        except ValueError:
            break
    if not release:
        return ()                                   # unparseable sorts below everything

    while len(release) < 3:                         # 1.3 and 1.3.0 are one release
        release.append(0)

    if not pre:
        return (*release, 1, 0, 0)

    stage_rank, stage_number = _UNKNOWN_STAGE_RANK, 0
    for token in pre.replace("-", ".").split("."):
        if token.isdigit():
            stage_number = int(token)
            continue
        name = token.lower()
        if name in _PRERELEASE_STAGES:
            stage_rank = _PRERELEASE_STAGES[name]
            continue
        # digits glued to the stage name, e.g. 'beta2'
        head = name.rstrip("0123456789")
        tail = name[len(head):]
        if head in _PRERELEASE_STAGES:
            stage_rank = _PRERELEASE_STAGES[head]
            if tail:
                stage_number = int(tail)
    return (*release, 0, stage_rank, stage_number)


def is_newer(latest: str, current: str) -> bool:
    """Return True if latest version is strictly newer than current."""
    return _parse_version(latest) > _parse_version(current)


def is_final_version(version: str) -> bool:
    """True for a final release tag (``2.2.2``, ``v2.2.1.0``, ``2.3.0+build``); False for a
    prerelease (``2.3.0-beta.1``) and for anything unparseable. ``is_final`` sits at a fixed offset
    from the END of the parse tuple: the release core is padded to at least 3 parts but not capped,
    so for a 4-part tag index 3 is the fourth core number, not the flag (review L3)."""
    parsed = _parse_version(version or "")
    return len(parsed) >= 4 and parsed[-3] == 1


def offer_allowed(config: dict, version: str) -> bool:
    """May ``version`` be offered (flyout, dialog, download) to this user right now? A final release:
    yes. A prerelease (or anything unparseable): only while the user is opted in to beta versions and
    no policy forbids it - re-read here, so an offer found before the user turned the switch off (or
    IT pushed DisableBetaUpdates) is dropped, not shown."""
    if is_final_version(version):
        return True
    return beta_channel_enabled(config)


# "Not now" in the update dialog, persisted (config ``update_snooze``): "<version>@<until, UTC>", e.g.
# "2.2.1@2026-11-14T15:00:00Z", or "" for none. The config schema validates the same shape
# (SNOOZE_REGEX), so a hand-edited or truncated value resets to "" instead of reaching the parser.
SNOOZE_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
SNOOZE_REGEX = r"(|[0-9A-Za-z.+\-]{1,64}@\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)"


def format_snooze(version: str, snooze_s: float, now: Optional[datetime] = None) -> str:
    """The ``update_snooze`` value for answering "Not now" to ``version`` at ``now``."""
    now = now or datetime.now(timezone.utc)
    until = now + timedelta(seconds=snooze_s)
    return f"{version.lstrip('vV').strip()}@{until.strftime(SNOOZE_TIME_FORMAT)}"


def snooze_suppresses(snooze: Optional[str], version: str, snooze_s: float,
                      now: Optional[datetime] = None) -> bool:
    """True while ``update_snooze`` holds an automatic offer of ``version`` back: the snoozed version
    is the same or newer (a NEWER release is always offered) and its until-time is still ahead - but
    never further ahead than one snooze (a clock set back must not extend it). Never raises."""
    try:
        if not snooze or "@" not in snooze:
            return False
        snoozed, _, until_text = snooze.rpartition("@")
        if not snoozed or is_newer(version, snoozed):
            return False
        until = datetime.strptime(until_text, SNOOZE_TIME_FORMAT).replace(tzinfo=timezone.utc)
        left = (until - (now or datetime.now(timezone.utc))).total_seconds()
        return 0 < left <= snooze_s + 60
    except (ValueError, TypeError, OverflowError):
        return False


def select_release_assets(assets) -> Tuple[str, str]:
    """
    From a GitHub release `assets` array, return (installer_url, portable_url):
    the signed Inno installer (`*-x64-Setup.exe`) and the portable zip
    (`*Portable*.zip`). Either may be "" if absent. Used by the one-click update.
    """
    installer_url, portable_url = "", ""
    for asset in assets or []:
        name = str(asset.get("name", ""))
        url = str(asset.get("browser_download_url", ""))
        if name.endswith("-x64-Setup.exe"):
            installer_url = url
        elif name.endswith(".zip") and "Portable" in name:
            portable_url = url
    return installer_url, portable_url


def pick_beta_channel_release(releases) -> Optional[dict]:
    """From a GitHub ``/releases`` list page, the release a beta-channel user is offered: drafts and
    releases without our assets (neither the installer nor the portable zip) skipped, unparseable
    tags skipped, then the highest by ``_parse_version`` - so a final outranks its own prereleases
    (a beta user lands on the final) and a newer beta outranks an older final. None when nothing
    qualifies. Never raises on odd entries."""
    best, best_key = None, ()
    if not isinstance(releases, list):
        return None
    for rel in releases:
        if not isinstance(rel, dict) or rel.get("draft"):
            continue
        tag = rel.get("tag_name")
        if not isinstance(tag, str) or not tag:
            continue
        key = _parse_version(tag)
        if not key:
            continue
        installer_url, portable_url = select_release_assets(rel.get("assets") or [])
        if not installer_url and not portable_url:
            continue
        if best is None or key > best_key:
            best, best_key = rel, key
    return best


class _CheckWorker(QThread):
    """Background thread that hits the GitHub API.

    ``beta`` (decided on the GUI thread by check_now) picks the source: False -> ``/releases/latest``
    and the result goes out on ``finished``; True -> the ``/releases`` list, and the result goes out on
    ``beta_finished``, the ONLY signal whose results may carry a prerelease offer. Keeping the two
    apart means nothing on the ordinary path can ever unlock a prerelease."""
    # (latest_version, release_url, release_body, installer_url, portable_url)
    finished = pyqtSignal(str, str, str, str, str)
    beta_finished = pyqtSignal(str, str, str, str, str)
    failed = pyqtSignal(str)         # error message

    def __init__(self, parent: Optional[QObject] = None, *, beta: bool = False) -> None:
        super().__init__(parent)
        self.beta = bool(beta)

    def run(self) -> None:
        if self.beta:
            self._run_beta()
            return
        try:
            # Imported here, on the worker, not with the module: the widget imports this module at
            # startup, and with update checks off (or before the first one, 5 s in) urllib.request
            # and utils.https would sit in memory for nothing. (ssl itself still loads at startup,
            # through lhm_http's http.client.) The context is still built by utils.https on every
            # check, truststore first - trust behavior is unchanged.
            import urllib.request
            from netspeedtray.utils import https
            req = urllib.request.Request(
                RELEASES_URL,
                headers={"Accept": "application/vnd.github.v3+json",
                         "User-Agent": f"NetSpeedTray/{constants.app.VERSION}"}
            )
            with https.urlopen(req, timeout=10) as resp:
                # Cap the read like update_installer._fetch_checksums does: a hostile response
                # must not be able to balloon memory before json.loads sees it. A "latest
                # release" payload over 1 MB is malformed by definition; the truncated JSON
                # fails to parse and lands in the normal failed path.
                data = json.loads(resp.read(1_000_000).decode())

            tag = data.get("tag_name", "")
            html_url = data.get("html_url", "")
            body = data.get("body", "") or ""
            installer_url, portable_url = select_release_assets(data.get("assets", []))
            if tag:
                self.finished.emit(tag, html_url, body, installer_url, portable_url)
            else:
                self.failed.emit("No tag_name in response")
        except Exception as e:
            self.failed.emit(str(e))

    def _run_beta(self) -> None:
        try:
            import urllib.request
            from netspeedtray.utils import https
            req = urllib.request.Request(
                RELEASES_LIST_URL,
                headers={"Accept": "application/vnd.github.v3+json",
                         "User-Agent": f"NetSpeedTray/{constants.app.VERSION}"}
            )
            with https.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read(RELEASES_LIST_MAX_BYTES).decode())
            if not isinstance(data, list):
                self.failed.emit("Release list response is not a list")
                return
            rel = pick_beta_channel_release(data)
            if rel is None:
                self.failed.emit("No release with downloads in the release list")
                return
            installer_url, portable_url = select_release_assets(rel.get("assets") or [])
            self.beta_finished.emit(str(rel.get("tag_name", "")), str(rel.get("html_url", "") or ""),
                                    str(rel.get("body", "") or ""), installer_url, portable_url)
        except Exception as e:
            self.failed.emit(str(e))


class UpdateChecker(QObject):
    """
    Manages update checks. Owns the worker thread and emits signals
    that the UI layer can connect to.

    Signals:
        update_available(latest_version, release_url, release_body, installer_url, portable_url)
        up_to_date()
        check_failed(error: str)
    """
    # (latest_version, release_url, release_body, installer_url, portable_url)
    update_available = pyqtSignal(str, str, str, str, str)
    up_to_date = pyqtSignal()
    check_failed = pyqtSignal(str)

    def __init__(self, config: dict, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self.config = config
        self._worker: Optional[_CheckWorker] = None

    # At quit a check in flight gets this long to finish; urlopen (up to 10 s) cannot be cancelled.
    STOP_WAIT_MS = 200

    def stop(self) -> None:
        """Quit-time: drop a check in flight without waiting out its network timeout. Its result
        signals are disconnected so nothing reaches a widget being torn down, and a thread still
        inside urlopen goes to the thread reaper (monitor.py then exits without destroying it)."""
        worker = self._worker
        if worker is None or not worker.isRunning():
            return
        for sig in (worker.finished, worker.beta_finished, worker.failed):
            try:
                sig.disconnect()
            except (TypeError, RuntimeError):
                pass
        try:   # the thread-end cleanup too (check_now): the reaper owns this thread now
            QThread.finished.__get__(worker, QThread).disconnect(self._on_worker_ended)
        except (TypeError, RuntimeError):
            pass
        worker.wait(self.STOP_WAIT_MS)
        from netspeedtray.core import thread_reaper
        thread_reaper.outlived(worker, "The update check")

    def should_check(self) -> bool:
        """Return True if enough time has passed since the last check."""
        if not automatic_update_checks_allowed(self.config):
            if update_check_disabled_by_policy():
                logger.info("Update checks are disabled by policy (%s\\%s).",
                            constants.app.POLICY_REGISTRY_KEY, constants.app.POLICY_DISABLE_UPDATE_CHECK_VALUE)
            return False

        last_check = self.config.get("last_update_check")
        if not last_check:
            return True

        try:
            last_dt = datetime.fromisoformat(last_check)
            elapsed = datetime.now(timezone.utc) - last_dt
            if elapsed.total_seconds() < -FUTURE_STAMP_TOLERANCE_MINUTES * 60:
                logger.info("Last update check (%s) is in the future - clock set back; checking now.",
                            last_check)
                return True
            return elapsed.total_seconds() > CHECK_INTERVAL_HOURS * 3600
        except (ValueError, TypeError):
            return True

    def check_now(self) -> None:
        """Start an async update check. Results arrive via signals."""
        if self._worker is not None and self._worker.isRunning():
            logger.debug("Update check already in progress, skipping.")
            return
        # The policy covers the manual check too (the per-user toggle does not): its point is that
        # the machine never contacts GitHub and IT owns the version. The menu item is hidden as well
        # (tray_manager); this is the backstop for any other caller.
        if update_check_disabled_by_policy():
            logger.info("Update check refused: disabled by policy.")
            return

        # The channel is decided here, per check: the user's switch AND the DisableBetaUpdates policy,
        # both re-read now (so a policy pushed while the app runs applies at the next check).
        beta = beta_channel_enabled(self.config)
        logger.info("Checking for updates%s...", " (beta versions included)" if beta else "")
        self._worker = _CheckWorker(self, beta=beta)
        self._worker.finished.connect(self._on_result)
        self._worker.beta_finished.connect(self._on_beta_result)
        self._worker.failed.connect(self._on_failed)
        # Free the thread once it has ended. _CheckWorker.finished is its own result signal (it
        # shadows QThread's), so the thread's end is reached through the base-class descriptor.
        # Queued like the results, and posted after them, so _on_result/_on_failed always run first.
        QThread.finished.__get__(self._worker, QThread).connect(self._on_worker_ended)
        self._worker.start()

    def _on_worker_ended(self) -> None:
        worker = self.sender()
        if worker is None:
            return
        if worker is self._worker:
            self._worker = None
        worker.deleteLater()

    def _on_beta_result(self, latest_version: str, release_url: str, release_body: str = "",
                        installer_url: str = "", portable_url: str = "") -> None:
        """A beta-channel (``/releases`` list) result. Prereleases are allowed only if the user is
        STILL opted in and no policy forbids it - re-read now, as the check may have started before
        the switch was turned off."""
        self._on_result(latest_version, release_url, release_body, installer_url, portable_url,
                        allow_prerelease=beta_channel_enabled(self.config))

    def _on_result(self, latest_version: str, release_url: str, release_body: str = "",
                   installer_url: str = "", portable_url: str = "", *,
                   allow_prerelease: bool = False) -> None:
        """Handle a successful API response. ``allow_prerelease`` is True only from _on_beta_result
        (the opted-in list fetch); the ``/releases/latest`` path never sets it."""
        self.config["last_update_check"] = datetime.now(timezone.utc).isoformat()
        current = constants.app.VERSION
        skipped = self.config.get("skipped_version")

        is_final_release = is_final_version(latest_version)

        if is_newer(latest_version, current):
            if not is_final_release and not allow_prerelease:
                # Never auto-offer a prerelease. `/releases/latest` should not return one, but
                # the workflow flag guaranteeing that lives in the repo, not in this binary -
                # and by the time a beta lands at that endpoint, the whole polling population
                # would be offered a destructive migration. Treated as "up to date".
                logger.info("Latest release %s is a prerelease; not offering it (current: %s).",
                            latest_version, current)
                self.up_to_date.emit()
            # Don't notify if the user chose to skip this version
            elif skipped and latest_version.lstrip("vV") == skipped.lstrip("vV"):
                logger.info("Update %s available but skipped by user.", latest_version)
                self.up_to_date.emit()
            else:
                logger.info("Update available: %s (current: %s)", latest_version, current)
                self.update_available.emit(latest_version, release_url, release_body,
                                           installer_url, portable_url)
        else:
            logger.info("Up to date (current: %s, latest: %s).", current, latest_version)
            self.up_to_date.emit()

    def _on_failed(self, error: str) -> None:
        """Handle a failed check."""
        logger.warning("Update check failed: %s", error)
        self.check_failed.emit(error)
