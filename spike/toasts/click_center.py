"""Open Notification Center (Win+N), find a toast by its title and click it (real mouse) or its button -
the after-exit activation test. Spike only.

  click_center.py TITLE_PREFIX [--button "Show history"] [--shot NAME]
"""
import subprocess
import sys
import time

import uiautomation as auto

title = sys.argv[1]
button = sys.argv[sys.argv.index("--button") + 1] if "--button" in sys.argv else None
shot = sys.argv[sys.argv.index("--shot") + 1] if "--shot" in sys.argv else None


def center():
    return auto.WindowControl(searchDepth=1, Name="Windows Shell Experience Host")


if not center().Exists(0.5):
    auto.SendKeys("{Win}n")
    time.sleep(1.5)
w = center()
if shot:
    subprocess.run([sys.executable, __file__.replace("click_center.py", "shot.py"), shot, "0"])
for c, d in auto.WalkControl(w, maxDepth=12):
    if c.ControlTypeName == "ListItemControl" and c.Name.startswith(title):
        if button:
            b = c.ButtonControl(searchDepth=4, Name=button)
            if not b.Exists(1):
                # collapsed: expand first
                c.ButtonControl(searchDepth=2, AutomationId="ExpandButton").Click(simulateMove=False)
                time.sleep(0.8)
            b = c.ButtonControl(searchDepth=4, Name=button)
            r = b.BoundingRectangle
        else:
            r = c.BoundingRectangle
            r = type("R", (), {"left": r.left, "top": r.top + 20, "right": r.left + 200, "bottom": r.top + 60})
        x, y = (r.left + r.right) // 2, (r.top + r.bottom) // 2
        auto.Click(x, y)
        print(f"clicked {button or 'body'} at {x},{y}")
        sys.exit(0)
print("toast not found")
sys.exit(2)
