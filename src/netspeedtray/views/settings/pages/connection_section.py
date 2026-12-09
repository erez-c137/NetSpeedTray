"""
"Connection" settings section - latency monitoring + advertised-plan speeds (Network page, 2.0 IA).

Surfaces three already-built-but-dormant features (and, since 2.3, show_connection_state - the
widget's connection mark, C10 - and connection_alerts_enabled - drop / restore notifications, C1a -
inside the latency section, which both need):
  • latency_enabled - ping + loss to the default gateway, and connection-drop events over time (on by
    default; LAN-only, never leaves the network).
  • latency_public_enabled / latency_public_host - the OPT-IN public anchor that measures latency to the
    internet by pinging an external server (off by default - it's the one thing that leaves the LAN).
  • plan_down_mbps / plan_up_mbps - your advertised plan speeds, which drive the Statistics sheet's
    "% of time below the plan" figure (0 = off).
"""
from typing import Any, Callable, Dict

from PyQt6.QtWidgets import QWidget, QVBoxLayout, QSpinBox

from netspeedtray.utils.components import SettingCard, SettingExpander, Win11Toggle, Win11ComboBox
from netspeedtray.utils import styles as su


class ConnectionSettings(QWidget):
    """Latency (gateway always + opt-in public anchor) and advertised-plan-speed controls."""

    def __init__(self, on_change: Callable[[], None], i18n=None) -> None:
        super().__init__()
        self.on_change = on_change
        self._i18n = i18n

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)

        # --- Latency (header toggle == latency_enabled; the public anchor is a nested opt-in) ---
        # Titled for both hops; the description names the one actually measured (the router by
        # default, the internet test server once the public probe is on - see _sync_description).
        self._lat = SettingExpander(
            self._tr("CONN_LATENCY_TITLE", "Connection latency"),
            self._latency_description(False),
            header_toggle=True, initial_on=True, i18n=self._i18n)
        self._lat.toggled.connect(lambda _on: self.on_change())
        body = self._lat.contentLayout()

        # 2.3 C10: the widget's connection mark (needs the checks, so it lives in their body).
        self._show_state = Win11Toggle(initial_state=True)
        self._show_state.toggled.connect(lambda _v: self.on_change())
        self._show_state_card = SettingCard(
            self._tr("CONN_STATE_WIDGET_LABEL", "Show connection problems on the widget"),
            control=self._show_state)
        body.addWidget(self._show_state_card)

        # 2.3 C1a: drop / restore notifications (also needs the checks - hidden with them, so it never
        # reads "on" while nothing can be measured). IT's DisableConnectionAlerts policy locks it off
        # the way "Get beta versions" is locked: greyed, "Managed by your organization", the user's
        # own choice kept underneath (get_settings) so lifting the policy restores it.
        self._alerts = Win11Toggle(initial_state=True)
        self._alerts.toggled.connect(lambda _v: self.on_change())
        self._alerts_description = self._tr(
            "CONN_ALERTS_DESC", "A notification when your connection has been down for a minute, and "
                                "when it's back. Nothing leaves your PC.")
        self._alerts_card = SettingCard(
            self._tr("CONN_ALERTS_LABEL", "Tell me when the connection drops"),
            description=self._alerts_description, control=self._alerts)
        body.addWidget(self._alerts_card)
        self._alerts_policy_locked = False
        self._saved_alerts = True
        self._apply_alerts_policy_lock()

        self._public = Win11Toggle(initial_state=False)
        self._public.toggled.connect(lambda _v: self._sync_description())
        self._public.toggled.connect(lambda _v: self.on_change())
        # Says exactly what leaves the PC, to whom, how often - the same body as the Monitor's "Also
        # check your internet?" confirm (D5), for the server picked below (updated as it changes).
        from netspeedtray.views.monitor import internet_offer as IO
        self._io = IO
        self._public_card = SettingCard(
            self._tr("CONN_PUBLIC_LABEL", "Also check your internet"),
            " ", control=self._public)   # the body is set by load_settings (_sync_public_body)
        body.addWidget(self._public_card)

        self._host = Win11ComboBox()
        self._host.setEditable(True)
        # The well-known servers with who runs them ("1.1.1.1 (Cloudflare)"); the value saved is the
        # address alone (get_settings: host_from_label).
        self._host.addItems([IO.host_label(h) for h in ("1.1.1.1", "8.8.8.8", "9.9.9.9")])
        self._host.setMinimumWidth(200)
        su.keep_combo_face(self._host)   # a typed host (an internationalized name) in its own face
        self._host.currentTextChanged.connect(lambda _t: self._sync_public_body())
        self._host.currentTextChanged.connect(lambda _t: self.on_change())
        body.addWidget(SettingCard(self._tr("CONN_HOST_LABEL", "Internet test server"), control=self._host))
        self._sync_public_body()
        root.addWidget(self._lat)

        # --- Advertised plan speed (drives the "% below plan" stat; 0 = off) ---
        # Collapsed by default (2.2 IA pass): open, it showed two "Off" spin boxes to everyone and pushed
        # the sections below it a screen down. The header's description already says what it does.
        self._plan = SettingExpander(
            self._tr("CONN_PLAN_TITLE", "Advertised plan speed"),
            self._tr("CONN_PLAN_SUB", "Flags time spent below your plan in the Statistics sheet (0 = off)."),
            expanded=False, i18n=self._i18n)
        pbody = self._plan.contentLayout()
        self._down = self._mbps_spin()
        self._up = self._mbps_spin()
        pbody.addWidget(SettingCard(self._tr("DOWNLOAD_LABEL", "Download"), control=self._down))
        pbody.addWidget(SettingCard(self._tr("UPLOAD_LABEL", "Upload"), control=self._up))
        root.addWidget(self._plan)

    def _apply_alerts_policy_lock(self) -> None:
        """Re-read DisableConnectionAlerts and lock or unlock the switch to match (every load)."""
        from netspeedtray.core.connection_alerts import alerts_disabled_by_policy
        locked = alerts_disabled_by_policy()
        self._alerts_policy_locked = locked
        self._alerts.setEnabled(not locked)
        if locked:
            from PyQt6.QtWidgets import QGraphicsOpacityEffect
            dim = QGraphicsOpacityEffect(self._alerts)
            dim.setOpacity(0.4)
            self._alerts.setGraphicsEffect(dim)
            self._alerts_card.set_description(
                self._tr("UPDATE_CHECK_POLICY_MANAGED", "Managed by your organization"))
        else:
            self._alerts.setGraphicsEffect(None)
            self._alerts_card.set_description(self._alerts_description)

    def _mbps_spin(self) -> QSpinBox:
        s = QSpinBox()
        s.setRange(0, 100000)
        s.setSingleStep(10)
        # The locale's own unit (Mbit/s, Мбит/с...); the value is always decimal megabits per second.
        s.setSuffix(" " + self._tr("MBITS_UNIT", "Mbps"))
        s.setSpecialValueText(self._tr("CONN_PLAN_OFF", "Off"))   # 0 reads "Off", not "0 Mbps"
        s.valueChanged.connect(lambda _v: self.on_change())
        return s

    def _tr(self, key: str, default: str) -> str:
        from netspeedtray.utils.helpers import tr
        return tr(self._i18n, key, default)

    def _latency_description(self, public: bool) -> str:
        if public:
            return self._tr("CONN_LATENCY_SUB_PUBLIC", "Pings the internet test server and your router to "
                                                       "track delay, packet loss and drops.")
        return self._tr("CONN_LATENCY_SUB", "Pings your router to track delay, packet loss and drops.")

    def _sync_description(self) -> None:
        self._lat.set_description(self._latency_description(self._public.isChecked()))

    def _current_host(self) -> str:
        return self._io.host_from_label(self._host.currentText()) or "1.1.1.1"

    def _sync_public_body(self) -> None:
        self._public_card.set_description(self._io.confirm_body(self._i18n, self._current_host()), user_text=True)

    def set_public_enabled(self, on: bool) -> None:
        """Show the internet check's state when it changed outside this dialog (the Monitor's inline
        "Also watch the internet" confirm, D5) - silently: this is not the user editing Settings."""
        self._public.blockSignals(True)
        try:
            self._public.setChecked(bool(on))
        finally:
            self._public.blockSignals(False)
        self._sync_description()

    def set_latency_enabled(self, on: bool) -> None:
        """Show the connection checks' state when it changed outside this dialog (the connection
        history's "Turn on connection checks", 2.3 C5) - silently, as set_public_enabled."""
        self._lat.blockSignals(True)
        try:
            self._lat.setChecked(bool(on))
        finally:
            self._lat.blockSignals(False)

    def anchor_widgets(self, key: str) -> list:
        """Deep-link targets (D4). The internet check sits in the latency section's body: with latency
        off that body is hidden, and the dialog lands on the section's header switch instead."""
        return {
            "latency_enabled": [self._lat],
            "show_connection_state": [self._show_state],
            "connection_alerts_enabled": [self._alerts],
            "latency_public_enabled": [self._public],
            "latency_public_host": [self._host],
            "plan_speed": [self._plan],
        }.get(key, [])

    def load_settings(self, config: Dict[str, Any]) -> None:
        self._lat.setChecked(bool(config.get("latency_enabled", True)))
        self._show_state.setChecked(bool(config.get("show_connection_state", True)))
        self._apply_alerts_policy_lock()
        self._saved_alerts = bool(config.get("connection_alerts_enabled", True))
        self._alerts.setChecked(False if self._alerts_policy_locked else self._saved_alerts)
        self._public.setChecked(bool(config.get("latency_public_enabled", False)))
        self._sync_description()   # setChecked does not emit when the state is unchanged
        su.set_combo_text_in_face(self._host, self._io.host_label(str(config.get("latency_public_host", "1.1.1.1"))))
        self._sync_public_body()
        self._down.setValue(int(config.get("plan_down_mbps", 0) or 0))
        self._up.setValue(int(config.get("plan_up_mbps", 0) or 0))

    def get_settings(self) -> Dict[str, Any]:
        return {
            "latency_enabled": self._lat.isChecked(),
            "show_connection_state": self._show_state.isChecked(),
            "connection_alerts_enabled": (self._saved_alerts if self._alerts_policy_locked
                                          else self._alerts.isChecked()),
            "latency_public_enabled": self._public.isChecked(),
            "latency_public_host": self._current_host(),
            "plan_down_mbps": int(self._down.value()),
            "plan_up_mbps": int(self._up.value()),
        }
