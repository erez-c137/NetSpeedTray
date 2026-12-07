"""Open Notification Center and mouse-click the body (or a button) of the newest toast whose text starts with
TITLE. Spike only.  click_body.py TITLE [BUTTON]"""
import sys
import time

import uiautomation as auto

title = sys.argv[1]
button = sys.argv[2] if len(sys.argv) > 2 else None


def find():
    for c in auto.GetRootControl().GetChildren():
        if c.ClassName == "Windows.UI.Core.CoreWindow":
            li = c.ListItemControl(searchDepth=12, SubName=title)
            if li.Exists(1):
                return li
    return None


li = find()
if li is None:
    auto.SendKeys("{Win}n")
    time.sleep(1.5)
    li = find()
if li is None:
    print("toast not found")
    sys.exit(2)
if button:
    b = li.ButtonControl(searchDepth=5, Name=button)
    if not b.Exists(1):
        li.ButtonControl(searchDepth=3, AutomationId="ExpandButton").Click(simulateMove=False)
        time.sleep(0.8)
        b = li.ButtonControl(searchDepth=5, Name=button)
    r = b.BoundingRectangle
    x, y = (r.left + r.right) // 2, (r.top + r.bottom) // 2
else:
    r = li.BoundingRectangle
    x, y = r.left + 80, r.top + 45
auto.Click(x, y)
print(f"clicked {button or 'body'} at {x},{y}")
