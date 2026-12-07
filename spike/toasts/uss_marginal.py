"""Marginal USS of toasts on top of what 2.3 loads anyway (winrt foundation + NetworkInformation for the
Windows-verdict watcher). Spike only."""
import time

import psutil

P = psutil.Process()


def uss():
    return P.memory_full_info().uss / 2**20


b0 = uss()
from winrt.windows.networking.connectivity import NetworkInformation  # noqa: E402

NetworkInformation.get_internet_connection_profile()
b1 = uss()
from winrt.windows.data.xml.dom import XmlDocument  # noqa: E402
from winrt.windows.ui.notifications import ToastNotification, ToastNotificationManager  # noqa: E402

b2 = uss()
n = ToastNotificationManager.create_toast_notifier_with_id("C137Labs.NetSpeedTray.Spike4")
d = XmlDocument()
d.load_xml('<toast><visual><binding template="ToastGeneric"><text>USS probe</text></binding></visual></toast>')
t = ToastNotification(d)
t.tag, t.group = "uss", "connection"
n.show(t)
time.sleep(2)
b3 = uss()
ToastNotificationManager.history.remove_grouped_tag_with_id("uss", "connection", "C137Labs.NetSpeedTray.Spike4")
print(f"base {b0:.2f} | +networking(already in 2.3) {b1 - b0:.2f} | +toast imports {b2 - b1:.2f} "
      f"| +first show {b3 - b2:.2f} | toast total marginal {b3 - b1:.2f} MB")
