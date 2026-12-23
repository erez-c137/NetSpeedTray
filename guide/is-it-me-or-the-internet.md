---
title: Is it me or the internet? Tell a Wi-Fi problem from an ISP outage on Windows
description: Your connection keeps dropping on Windows. How to tell whether it's your PC or Wi-Fi, your router, or your ISP, and how to collect evidence for an ISP support ticket.
---

# Is it me or the internet?

Your connection keeps dropping, a call freezes, a game stutters, and you don't know who to blame. Before
you spend an hour on hold with your ISP, it's worth working out which of three places the problem lives:

1. **Your PC or its Wi-Fi link** - the stretch between your computer and the router.
2. **Your router** (or the modem/router box your ISP gave you).
3. **Your ISP, or the path beyond it** - everything past your front door.

The trick is the same whether you use NetSpeedTray or not: test each stretch separately and see where
things go bad. If your router answers fine while the internet doesn't, the problem is past the router.
If the router itself stops answering, it's your Wi-Fi, your PC, or the router.

## Quick checks that don't need any app

These are worth doing first, and they're free.

- **Run Windows' own troubleshooter.** Microsoft suggests starting with the Network and Internet
  troubleshooter in the Get Help app
  ([Fix Wi-Fi connection issues in Windows](https://support.microsoft.com/en-us/windows/fix-wi-fi-connection-issues-in-windows-9424a1f7-6a3b-65a6-4d78-7f07eee84d2c)).
  It catches the boring causes - a disabled adapter, a stuck IP address - quickly.
- **Check other devices.** If your phone on the same Wi-Fi drops at the same moment, it isn't your PC.
  If only the PC drops, look at the PC (its Wi-Fi driver, power saving, a VPN).
- **Try a cable.** Plug the PC into the router with an Ethernet cable for a while. If the drops stop,
  the Wi-Fi link was the problem: distance, walls, interference, or a crowded channel. If they carry on
  over a cable, Wi-Fi is off the hook.
- **Restart the modem and router.** Unplug the router, then the modem, wait at least 30 seconds, plug the
  modem back in and wait for its lights to settle, then the router. Microsoft's page above has the same
  steps. It knocks everyone in the house offline for a few minutes, so pick your moment.
- **Note the time of day.** Drops every evening around the same hour often point at a congested ISP
  network. Drops whenever the microwave runs point at 2.4 GHz Wi-Fi. Write down when it happens - that's
  what your ISP will ask first.
- **Ping the router yourself.** In a terminal, `ping -t 192.168.1.1` (use your router's address; it's
  the **Default gateway** shown by `ipconfig`) runs until you press ++ctrl+c++. Timeouts there mean the
  problem is on your side of the router. In a second window, `ping -t 1.1.1.1` tests the internet. If the
  first stays clean while the second times out, it's past your router.
- **Network reset, as a last resort.** Windows 11 has it under **Settings → Network & internet →
  Advanced network settings → Network reset**. It removes your network adapters and their settings, and
  you may need to reinstall a VPN afterwards.

The ping trick works, but you have to be watching when the drop happens. That's the part NetSpeedTray
does for you, all day, in the background.

## How NetSpeedTray helps

NetSpeedTray runs a light, local check of your **router** - a burst of four small pings every 3 seconds -
and gives a plain verdict: **Router: Good / OK / Slow**. If you want the internet side checked too, one
click on **Also check your internet** adds a public host (`1.1.1.1`, Cloudflare, unless you pick another).
That part is off until you turn it on, and you're told exactly what's sent first. Details:
[Connection health](connection-health.md#the-latency-check).

### A mark on the widget when it drops

!!! tip "New in 2.3 - in testing"
    This arrives with 2.3. Try it now in the [test build](https://github.com/erez-c137/NetSpeedTray/releases/tag/v2.3.0-alpha.1) or with **Settings → General → Get beta versions**.

When the connection drops, a small mark replaces the upload arrow and the speeds dim. A **solid dot** is
what NetSpeedTray measured itself (disconnected, can't reach the router, or the router answers but the
internet doesn't). A **hollow ring** is Windows' own "no internet" or "limited" verdict. Hover the widget
and the card says what's wrong and since when. While everything's fine, nothing changes.

![The widget during a real drop: a solid dot in place of the upload arrow, and both speeds at 0.0](assets/images/widget_connection_dropped_2.3.png){ width="157" }

### A notification after a minute

!!! tip "New in 2.3 - in testing"
    This arrives with 2.3. Try it now in the [test build](https://github.com/erez-c137/NetSpeedTray/releases/tag/v2.3.0-alpha.1) or with **Settings → General → Get beta versions**.

Once a drop has lasted 60 seconds you get **"Lost contact with your router"** or **"Can't reach the
internet"** - the wording itself tells you which side it's on. When it comes back, **Back online** says
how long it was down. It doesn't nag: nothing for a plain cable or Wi-Fi disconnect, and at most 3 an hour
before a single "keeps dropping" notice. See [Notifications](connection-health.md#notifications).

### Connection history: router vs internet, side by side

!!! tip "New in 2.3 - in testing"
    This arrives with 2.3. Try it now in the [test build](https://github.com/erez-c137/NetSpeedTray/releases/tag/v2.3.0-alpha.1) or with **Settings → General → Get beta versions**.

This is the sheet that answers the question over days, not just the moment you happened to look. It has
**lanes** for Router, Internet, Windows' check and Adapter, over 24 hours, 7 days or 30 days:

- Gaps in the **Internet** lane while the **Router** lane stays gray (gray means "checked and fine")
  point past your router - your ISP or the path.
- Gaps in the **Router** lane point at Wi-Fi, the PC or the router itself.
- The **Adapter** lane shows when the PC's own connection went down.

The Internet lane only fills in when the internet check is on, so turn on **Also check your internet**
if you want this comparison. Open it from the notification's **Show history**, the Monitor's Network tab,
or the pinned hover card. More: [Connection history](connection-health.md#connection-history).

![The Connection history sheet over 7 days: lanes for Router, Internet, Windows' check and Adapter, a ping and packet-loss chart, and the list of drops](assets/images/connection_history_2.3.png){ .shot }

### Check connection: where does the loss start?

When it's slow rather than down, right-click the widget and pick **Check connection**. It sends 20 pings,
200 ms apart, to your router (and to the internet host if that's on, or if you tick **Include the
internet this time**), then tells you in plain words:

- **Loss at your router** - points to Wi-Fi or the local network.
- **Your router answered every ping**, so the loss is beyond it - your ISP or the path.
- **Loss starts at your router and grows beyond it.**
- **Nothing got through** - the connection is down, not just losing packets.

Some routers never answer pings; the sheet says so, and that alone isn't packet loss. See
[Check connection](connection-health.md#check-connection).

## Sending evidence to your ISP

Support lines usually start with "restart your router" and "is it just Wi-Fi?". You'll get further if you
can answer both before they ask:

1. **Rule out Wi-Fi.** Run a day or two on a cable if you can, or at least note that the drops happen on
   a cable too.
2. **Restart the router once**, and note when you did.
3. **Turn on the internet check** in NetSpeedTray so the history compares both hops.
4. **Let it collect.** A few days of drops is far more convincing than one.
5. **Copy the history.** In Connection history, pick the period and press **Copy**. It puts the list of
   drops on the clipboard - times with their UTC offset, how long each lasted, and which hop failed - with
   no addresses except your own test server's. Paste it into the ticket, an email or a forum post.
   *(New in 2.3 - in testing.)*
6. **Add a Check connection result** taken during a bad spell - it has its own **Copy** button. "Your
   router answered every ping, so the loss is beyond it" is exactly what an ISP technician needs to see.

A history that shows the router lane clean while the internet lane drops, on a cable, after a router
restart, is about as clear a case as you can hand them.

## Privacy

The router check normally never leaves your network. The internet check is opt-in, and every ping carries
the same fixed payload on every computer. Nothing is sent to NetSpeedTray or anyone else, and the history
stays on your PC until you copy it. Full detail: [Privacy](privacy.md).
