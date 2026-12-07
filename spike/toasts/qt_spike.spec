# THROWAWAY spike spec (onedir, windowed - like the release build). Build:
#   D:\Scratch\toast-spike\venv\Scripts\pyinstaller qt_spike.spec --distpath D:\Scratch\toast-spike\dist
#     --workpath D:\Scratch\toast-spike\work
# NST_SPIKE_NO_HIDDEN=1 builds without the explicit hidden imports, to see what PyInstaller finds alone.
import os

hidden = [] if os.environ.get('NST_SPIKE_NO_HIDDEN') else [
    'winrt.runtime',
    'winrt.system',
    'winrt.windows.foundation',
    'winrt.windows.foundation.collections',
    'winrt.windows.data.xml.dom',
    'winrt.windows.ui.notifications',
]

a = Analysis(['qt_spike.py'], hiddenimports=hidden, excludes=['tkinter'])
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name='NSTToastSpike', console=False,
          upx=False)
coll = COLLECT(exe, a.binaries, a.datas, name='NSTToastSpike' + ('-nohidden' if not hidden else ''),
               upx=False)
