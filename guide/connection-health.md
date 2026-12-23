---
description: "Tell a Wi-Fi or router problem from an internet outage: the router check, Check connection, drop notifications and connection history."
---

# Connection health and notifications

"Is it me or the internet?" NetSpeedTray answers that with a light, local check of your connection, a
mark on the widget when it drops, a notification when it's down and back, and a history you can send to
your ISP.

## The latency check

A light probe of your own **router** gives a plain-word verdict - **Router: Good / OK / Slow** - with the
milliseconds as quiet subtext. It's a burst of four small pings every 3 seconds (about 1.3 packets a
second), and it normally stays on your local network. It finds your real router even with a VPN up.

| Verdict | Delay | Loss |
|---|---|---|
| **Good** | under 50 ms | under 1% |
| **OK** | 50 to 150 ms | 1 to 5% |
| **Slow** | 150 ms or more | 5% or more |

The worse of the two decides, and a hop with no replies at all is Slow. When "Slow" is because of loss,
the line says so ("· 20% loss").

**Also check your internet** (one click, in Settings → Network → Connection latency or right where the
verdict is shown) adds a public host - `1.1.1.1` (Cloudflare) unless you pick another **Internet test
server** - and the verdict becomes **Internet: ...**. It's off by default, and you're told exactly what's
sent and who sees it before it's turned on. If you type a host *name* instead of an address, your DNS
server sees that name once per burst.

Turn the whole check off in **Settings → Network → Connection latency**; it stops at once.

## Check connection

**Check connection** (in the right-click menu, the Monitor, and the panel you get from Start) tells you
whether packet loss starts on your Wi-Fi or beyond it. It sends 20 pings, 200 ms apart, to your router -
and to the public host only if that's turned on, or you tick **Include the internet this time**, which
names the host, just for that check. It works even while the standing check is off.

The sheet shows sent, received and lost, max delay, jitter (how much the ping time varies from one reply
to the next - it matters most for calls and games) and a plain verdict:

- **No packet loss.**
- **Loss at your router** points to Wi-Fi or the local network.
- **Your router answered every ping**, so the loss is beyond it - your ISP or the path.
- **Loss starts at your router and grows beyond it.**
- **Nothing got through** - the connection is down, not just losing packets.

Some routers never answer pings. The sheet says so, and that alone isn't packet loss. The check's results
aren't saved; they stay on screen until you copy them or close the sheet.

![The Check connection sheet after a run: a plain verdict at the top, then the router and internet hops with their ping times and packet loss, and the adapter, address and DNS details below](assets/images/check_connection_2.3.png){ width="441" }

## On the widget

!!! tip "New in 2.3 - in testing"
    This arrives with 2.3. Try it now in the [test build](https://github.com/erez-c137/NetSpeedTray/releases/tag/v2.3.0-alpha.1) or with **Settings → General → Get beta versions**.

When the connection drops, a small mark replaces the upload arrow and the speeds dim. While everything's
fine, nothing changes.

- A **solid dot** is what NetSpeedTray measured itself: disconnected, can't reach the router, or the
  router answers but the internet doesn't.
- A **hollow ring** is Windows' own verdict: no internet, or limited internet (usually a sign-in page).

Solid vs hollow tells them apart, so color is only a second cue. The soft rose and warm amber clear 4.8:1
contrast on every taskbar shade and follow the taskbar's theme. The mark sits in the arrow's spot, so the
widget never changes size, in any layout or language.

With **Hide arrows** on (or a side taskbar too narrow for arrows), a thin rail in the left margin does
the same job: a solid bar, or a tall "!" for Windows' verdict. The pause glyph wins over both. Starting
up, "can't check" (a router that ignores ping), and Windows' join-time "no internet" on Pi-hole or
blocked-probe networks get no mark.

![The widget during a real drop: a solid dot in place of the upload arrow, and both speeds at 0.0](assets/images/widget_connection_dropped_2.3.png){ width="157" }

![The same drop with Hide arrows on: a solid red rail at the left edge of the widget, both speeds at 0.0](assets/images/widget_rail_2.3.png){ width="146" }

Turn it off with **Settings → Network → Connection latency → Show connection problems on the widget**.

### In the hover card

The hover card says how the connection is: "Router: OK" (or "Router and internet: OK") in quiet text while
it's fine, and while it isn't, what's wrong and since when ("since 14:02"), with a caption for Windows'
verdicts and an **Also check your internet** link. A real problem opens the card on its own, even with
every other section off, and closes it when it clears. Narrator reads the state as the widget's name while
a problem holds. Times follow your language's own clock (3:05 PM / 15:05).

## Notifications

!!! tip "New in 2.3 - in testing"
    This arrives with 2.3. Try it now in the [test build](https://github.com/erez-c137/NetSpeedTray/releases/tag/v2.3.0-alpha.1) or with **Settings → General → Get beta versions**.

NetSpeedTray tells you when the connection drops and when it's back:

- **"Lost contact with your router"** or **"Can't reach the internet"** once a drop has lasted 60 seconds.
- **Back online**, with how long it was down.

It's careful not to nag:

- Never for a plain cable or Wi-Fi disconnect.
- Quiet for 90 seconds after start, a wake from sleep, a network switch, or turning the checks on. A
  drop that's still going after that gets one notice. A router that hasn't answered at all since start
  or a network switch reads "can't check" instead.
- At most 3 an hour, then one "keeps dropping" notice. A re-drop within 2 minutes updates the open
  notification instead of adding one.
- Windows' "no internet" / "limited" verdict notifies only when it really changes, and clears silently.
- Durations never count sleep.

**Installed builds** use a native Windows notification, so Windows' own per-app switch and Do Not Disturb
apply. **Show history** on the notification opens the connection history. **Portable builds** show a
small card next to the widget instead. It waits for you: while the PC is locked, idle or in Do Not
Disturb it's held back and shown when you return, its timer only runs while it's on screen, and hovering
pauses it.

Nothing is sent to show a notification. Turn them off with **Settings → Network → Connection latency →
Tell me when the connection drops**, or in Windows' own notification settings. IT can turn them off for
everyone with the `DisableConnectionAlerts` policy (see [Deploying](deploying.md)).

![The Windows notification "Lost contact with your router"](assets/images/notification_connection_lost_2.3.png){ width="364" }
![The Windows notification "Back online: your connection was down for about 1m", with a Show history button](assets/images/notification_back_online_2.3.png){ width="364" }

![The portable build's card above the taskbar: "Lost contact with your router - No reply for about 1m. Your Wi-Fi or local network may be down.", with a Show history button, next to the widget's red dot and 0.0 Mbps](assets/images/connection_drop_card_2.3.png){ width="750" }

## Connection history

!!! tip "New in 2.3 - in testing"
    This arrives with 2.3. Try it now in the [test build](https://github.com/erez-c137/NetSpeedTray/releases/tag/v2.3.0-alpha.1) or with **Settings → General → Get beta versions**.

A sheet that shows when the connection dropped, where, and for how long - what you'd send your ISP.

- **Lanes** for Router, Internet, Windows' check and Adapter. Gray is "checked and fine" (never green),
  hatched is "not checked", cross-hatched is "NetSpeedTray wasn't running". Windows' verdict has its own
  lane and never counts as a drop.
- **A ping chart** per hop shows packet loss at its worst moment, never averaged.
- **The list** has every counted drop, newest first, and works with a screen reader. Pick 24 hours, 7 days
  or 30 days.
- **Copy** puts it on the clipboard for a support ticket or a forum post, with times and their UTC offset,
  and no addresses except your own test server's.

Open it from the notification, the Overview's health line (on the same period, so the counts match), the
pinned hover card, the Monitor's Network tab, or by double-clicking the widget while it shows a mark (when
double-click opens the Monitor). Every outage's length is rounded to the nearest minute and reads the same
in the notification, the history, Copy and the Statistics sheet.

If your history is still being upgraded from an older version, the sheet shows a note until that's done.

![The Connection history sheet over 7 days: lanes for Router, Internet, Windows' check and Adapter, a ping and packet-loss chart, and the list of drops](assets/images/connection_history_2.3.png){ .shot }

## Privacy

The router check normally never leaves your LAN. Every ping carries the same fixed 12-byte payload, the
text `netspeedtray`, identical on every computer. The internet check is opt-in. The round-trip times and
loss are stored in your local history and never sent. Full detail: [Privacy](privacy.md).
