"""Screenshot the primary monitor's bottom-right corner (where toasts pop) - spike evidence."""
import sys
import time

from PIL import ImageGrab

name, delay = sys.argv[1], float(sys.argv[2]) if len(sys.argv) > 2 else 0
time.sleep(delay)
img = ImageGrab.grab()  # primary monitor
w, h = img.size
crop = img.crop((max(0, w - 900), max(0, h - 700), w, h))
out = rf"D:\Scratch\toast-spike\{name}.png"
crop.save(out)
print(out, img.size)
