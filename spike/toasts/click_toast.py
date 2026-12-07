"""Find the visible toast banner via UI Automation and invoke a button on it (or the toast body) - spike only.

  click_toast.py "Show history"      invoke the action button
  click_toast.py --body              invoke the toast body (the launch= argument)
  click_toast.py --dump              print the banner's UIA tree
"""
import sys
import time

import uiautomation as auto

target = sys.argv[1] if len(sys.argv) > 1 else "Show history"
deadline = time.time() + 10
win = None
while time.time() < deadline:
    w = auto.WindowControl(searchDepth=1, Name="New notification")
    if w.Exists(0.2):
        win = w
        break
    time.sleep(0.3)
if win is None:
    print("no toast banner found")
    sys.exit(1)

if target == "--dump":
    for c, d in auto.WalkControl(win, maxDepth=8):
        print("  " * d + f"{c.ControlTypeName} name={c.Name!r} cls={c.ClassName!r} aid={c.AutomationId!r}")
    sys.exit(0)

if target == "--body":
    # The toast body is a ListItem / button-like element whose name starts with the app name.
    for c, d in auto.WalkControl(win, maxDepth=8):
        if c.ControlTypeName in ("ListItemControl",) or c.AutomationId == "PriorityToastView":
            print("invoking body:", c.ControlTypeName, repr(c.Name)[:80])
            try:
                c.GetInvokePattern().Invoke()
            except Exception:
                c.Click(simulateMove=False)
            sys.exit(0)
    print("body not found")
    sys.exit(2)

btn = win.ButtonControl(searchDepth=8, Name=target)
if not btn.Exists(2):
    print(f"button {target!r} not found")
    sys.exit(2)
btn.GetInvokePattern().Invoke()
print(f"invoked {target!r}")
