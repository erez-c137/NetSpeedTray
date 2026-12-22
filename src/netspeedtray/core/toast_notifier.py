"""
Native Windows toast notifications (2.3 C1a delivery layer) - research/spike-toasts.md, run 2026-12-07.

What the spike proved, and what this module therefore does:

* **Identity = an installer-written HKLM key**, ``HKLM\\Software\\Classes\\AppUserModelId\\<AUMID>``
  (DisplayName + IconUri). Not a shortcut AUMID: with a deleted shortcut Windows drops toasts silently
  while ``show()`` succeeds and ``setting`` reads ENABLED. No process AUMID is set either. With no key
  (portable build, a copied exe, a run from source) a toast would vanish unseen, so ``available()`` is
  False and the caller uses the in-app card instead. The app never writes the key.
* **Every winrt toast object is released before QApplication is torn down**: the frozen exe crashed
  on exit 6/10 times when a ToastNotification / ToastNotifier outlived ``app.exec()``, 0/13 when they
  were dropped on aboutToQuit. Toasts are built, shown and dropped inside ``post()`` (no handlers, no
  references kept); the one cached notifier is dropped by ``shutdown()``, wired to aboutToQuit.
* **Clicks are protocol activations only** (``netspeedtray:history?outage=<id>``): with foreground
  activation a click after the app has exited launches nothing. No ``Activated`` handler is attached -
  while the app runs both would fire. The click reaches the app through the second-launch forward
  (``core/shutdown_channel.request_activate``), handled in exactly one place.
* **Respect Windows**: ``setting`` DISABLED_* (the user turned NetSpeedTray off in Windows, group
  policy, ...) = post nothing and never fall back to the card. ``setting`` raising ERROR_NOT_FOUND
  (an AUMID never shown yet) = unknown, post. Focus / Do not disturb / fullscreen are Windows' job: it
  files the toast silently in Notification Center.

The winrt modules are imported lazily, on the first post (~65-90 ms frozen, +0.84 MB USS).
"""
from __future__ import annotations

import logging
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional, Tuple
from xml.sax.saxutils import escape, quoteattr

from netspeedtray import constants

logger = logging.getLogger("NetSpeedTray.Toasts")

# The allow-listed URI verbs: "open" (the toast body) and "history" (its "Show history" button). Both
# only open a window; nothing a web page can link does anything else.
URI_VERBS = ("open", "history")
_URI_MAX_LEN = 120
_OUTAGE_ID_MAX = 0xFFFFFFFF   # an epoch second, as the activate message's 32-bit lParam carries it
_URI_RX = re.compile(r"^(?:/{0,2})(?P<verb>[a-z]+)/?(?:\?outage=(?P<id>[0-9]{1,10}))?/?\Z", re.ASCII)

# NotificationSetting (Windows.UI.Notifications): 0 Enabled; 1 DisabledForApplication; 2 DisabledForUser;
# 3 DisabledByGroupPolicy; 4 DisabledByManifest.
_SETTING_ENABLED = 0
_E_NOT_FOUND = 0x80070490   # HRESULT_FROM_WIN32(ERROR_NOT_FOUND): AUMID not shown yet - "unknown"

# Characters XML 1.0 cannot carry (C0 controls except tab / LF / CR). A host name comes from config.
_XML_ILLEGAL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]")

# NotificationMode (Windows.UI.Notifications, Windows 10 2004+): 0 Unrestricted; 1 PriorityOnly (Do not
# disturb / Focus); 2 AlarmsOnly (a fullscreen app, a game).
MODE_UNRESTRICTED = 0

POST_SHOWN = "shown"          # handed to Windows (it may still file it silently: Focus, fullscreen)
POST_DISABLED = "disabled"    # Windows says NetSpeedTray's notifications are off: nothing, no fallback
POST_FAILED = "failed"        # an error; nothing shown


def activation_uri(verb: str, outage_id: Optional[int] = None) -> str:
    """``netspeedtray:<verb>?outage=<id>`` (the id is omitted when None / out of range)."""
    if verb not in URI_VERBS:
        raise ValueError(f"unknown verb {verb!r}")
    uri = f"{constants.app.URI_SCHEME}:{verb}"
    if outage_id is not None and 0 <= int(outage_id) <= _OUTAGE_ID_MAX:
        uri += f"?outage={int(outage_id)}"
    return uri


def parse_activation_uri(arg: Any) -> Optional[Tuple[str, int]]:
    """(verb, outage_id) from a ``netspeedtray:`` URI, else None. Strict allow-list: the scheme
    (any case), an optional "//", one of URI_VERBS, an optional "/" and an optional ``?outage=<digits>``
    (<= 10 digits, <= 0xFFFFFFFF; 0 when absent). Anything else - another verb, another parameter, a
    path, an encoded character, an overlong argument - is ignored. Never raises."""
    try:
        if not isinstance(arg, str) or len(arg) > _URI_MAX_LEN:
            return None
        scheme = constants.app.URI_SCHEME + ":"
        if not arg[:len(scheme)].lower() == scheme:
            return None
        m = _URI_RX.match(arg[len(scheme):].lower())
        if m is None or m.group("verb") not in URI_VERBS:
            return None
        outage = int(m.group("id")) if m.group("id") else 0
        if outage > _OUTAGE_ID_MAX:
            return None
        return m.group("verb"), outage
    except Exception:
        return None


def find_activation(argv) -> Optional[Tuple[str, int]]:
    """The first valid ``netspeedtray:`` URI in ``argv`` (parse_activation_uri), or None."""
    for arg in list(argv or ()):
        parsed = parse_activation_uri(arg)
        if parsed is not None:
            return parsed
    return None


def _xml_text(text: str) -> str:
    return escape(_XML_ILLEGAL.sub("", str(text or "")))


def build_toast_xml(title: str, body: str, outage_id: Optional[int], action_text: str) -> str:
    """The toast's XML: ToastGeneric title + body, the body click and one "Show history" button, both
    PROTOCOL activations (``netspeedtray:open`` / ``netspeedtray:history`` with the outage id). Every
    text is escaped; characters XML cannot carry are dropped."""
    launch = quoteattr(activation_uri("open", outage_id))
    history = quoteattr(activation_uri("history", outage_id))
    return (f'<toast launch={launch} activationType="protocol">'
            '<visual><binding template="ToastGeneric">'
            f'<text>{_xml_text(title)}</text>'
            f'<text>{_xml_text(body)}</text>'
            '</binding></visual>'
            '<actions>'
            f'<action content={quoteattr(_XML_ILLEGAL.sub("", str(action_text or "")))} '
            f'arguments={history} activationType="protocol"/>'
            '</actions></toast>')


def _norm(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def _read_identity(aumid: str) -> Optional[str]:
    """The registered IconUri of ``aumid`` under HKLM, "" when the key has none, None when no key."""
    try:
        import winreg
    except ImportError:
        return None
    key_path = constants.app.AUMID_REGISTRY_KEY_TEMPLATE.format(aumid=aumid)
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key_path, 0, winreg.KEY_READ) as key:
            try:
                value, _t = winreg.QueryValueEx(key, "IconUri")
                return str(value or "")
            except OSError:
                return ""
    except OSError:
        return None


def identity_registered(aumid: Optional[str] = None, exe_path: Optional[str] = None,
                        frozen: Optional[bool] = None,
                        read_identity: Callable[[str], Optional[str]] = None) -> bool:
    """True when Windows will SHOW a toast posted under ``aumid``: the installer's HKLM key exists AND
    its IconUri lies inside the running exe's folder - so it is THIS installation's identity. A run
    from source, a copied / extracted exe or another installation's key never borrow it (a toast
    under someone else's identity is either dropped unseen or shown for the wrong copy). Read-only."""
    aumid = aumid or constants.app.APP_USER_MODEL_ID
    frozen = getattr(sys, "frozen", False) if frozen is None else frozen
    if not frozen:
        return False
    exe_path = exe_path or sys.executable
    icon = (read_identity or _read_identity)(aumid)
    if not icon:
        return False
    try:
        app_dir = _norm(os.path.dirname(os.path.abspath(exe_path)))
        icon_path = _norm(icon)
        return os.path.commonpath([app_dir, icon_path]) == app_dir
    except (ValueError, OSError):
        return False


def windows_notification_mode() -> Optional[int]:
    """Windows' NotificationMode for the user (MODE_UNRESTRICTED = 0; Do not disturb / Focus = 1;
    alarms only = 2), or None when it cannot be read. ONE read-only query, safe for an unregistered
    copy (the portable card): it needs no AppUserModelId, creates no notifier, posts nothing, and keeps
    no winrt object - the manager is dropped before this returns, so nothing can outlive QApplication
    (the frozen-exe exit crash). The only WinRT read outside ToastDelivery."""
    try:
        from winrt.windows.ui.notifications import ToastNotificationManager
        manager = ToastNotificationManager.get_default()
        try:
            return int(manager.notification_mode)
        finally:
            del manager
    except Exception:
        return None


class _WinrtBackend:
    """The real Windows.UI.Notifications calls (lazy imports). Replaced by a fake in unit tests."""

    def __init__(self, aumid: str) -> None:
        self._aumid = aumid
        self._notifier = None

    def _modules(self):
        from winrt.windows.data.xml.dom import XmlDocument
        from winrt.windows.ui.notifications import ToastNotification, ToastNotificationManager
        return XmlDocument, ToastNotification, ToastNotificationManager

    def setting(self) -> Optional[int]:
        """NotificationSetting as an int, or None = unknown (never shown yet: ERROR_NOT_FOUND)."""
        _x, _t, manager = self._modules()
        if self._notifier is None:
            self._notifier = manager.create_toast_notifier_with_id(self._aumid)
        try:
            return int(self._notifier.setting)
        except OSError as e:
            if (getattr(e, "winerror", 0) or 0) & 0xFFFFFFFF == _E_NOT_FOUND:
                return None
            raise

    def show(self, xml: str, tag: str, group: str, popup: bool, expiry_sec: float) -> None:
        xml_doc_cls, toast_cls, manager = self._modules()
        if self._notifier is None:
            self._notifier = manager.create_toast_notifier_with_id(self._aumid)
        doc = xml_doc_cls()
        doc.load_xml(xml)
        toast = toast_cls(doc)
        toast.tag, toast.group = tag, group
        if not popup:
            toast.suppress_popup = True   # Notification Center is updated, no new banner
        try:
            toast.expiration_time = datetime.now(timezone.utc) + timedelta(seconds=expiry_sec)
        except Exception as e:   # cosmetic: Windows' 3-day default applies
            logger.debug("Toast expiry not set: %s", e)
        self._notifier.show(toast)
        # doc / toast go out of scope here: nothing of them outlives this call.

    def remove(self, tag: str, group: str) -> None:
        _x, _t, manager = self._modules()
        manager.history.remove_grouped_tag_with_id(tag, group, self._aumid)

    def release(self) -> None:
        self._notifier = None


class ToastDelivery:
    """Posts, replaces and removes NetSpeedTray's connection toasts. GUI thread only.

    ``post`` / ``remove`` never raise. After ``shutdown()`` (aboutToQuit) nothing is
    posted any more and no winrt object is held."""

    def __init__(self, aumid: Optional[str] = None, backend: Any = None,
                 group: Optional[str] = None) -> None:
        self._aumid = aumid or constants.app.APP_USER_MODEL_ID
        self._backend = backend if backend is not None else _WinrtBackend(self._aumid)
        self._group = group or constants.network.alerts.TOAST_GROUP
        self._closed = False

    @property
    def native(self) -> bool:
        return True

    def connect_quit(self, app: Any) -> None:
        """Release every winrt object on ``app.aboutToQuit`` (the spike's exit crash)."""
        try:
            app.aboutToQuit.connect(self.shutdown)
        except Exception as e:
            logger.debug("Toast teardown not connected to aboutToQuit: %s", e)

    def post(self, tag: str, title: str, body: str, outage_id: Optional[int], action_text: str,
             popup: bool = True) -> str:
        """Show (or, with the same ``tag``, replace in place) one toast. ``popup`` False updates
        Notification Center without a banner. Returns POST_SHOWN / POST_DISABLED / POST_FAILED."""
        if self._closed:
            return POST_FAILED
        try:
            setting = self._backend.setting()
            if setting is not None and setting != _SETTING_ENABLED:
                logger.info("Connection notification not shown: Windows has NetSpeedTray's "
                            "notifications off (setting %s).", setting)
                return POST_DISABLED
            self._backend.show(build_toast_xml(title, body, outage_id, action_text), tag, self._group,
                               bool(popup), constants.network.alerts.TOAST_EXPIRY_SEC)
            return POST_SHOWN
        except Exception as e:
            logger.warning("Connection notification failed: %s", e)
            return POST_FAILED

    def remove(self, tag: str) -> None:
        if self._closed:
            return
        try:
            self._backend.remove(tag, self._group)
        except Exception as e:
            logger.debug("Connection notification %s not removed: %s", tag, e)

    def shutdown(self) -> None:
        """Drop every winrt object (aboutToQuit). Idempotent."""
        self._closed = True
        try:
            self._backend.release()
        except Exception:
            pass
