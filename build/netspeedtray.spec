# NetSpeedTray.spec
import os


def _remove_path_entries_shadowing_windows_icu():
    """Keep foreign ICU DLLs out of PyInstaller's Qt dependency search.

    Qt can import the Windows ICU forwarders by their unversioned names. A tool
    such as Poppler may put incompatible DLLs with those names on PATH, which
    PyInstaller then freezes into the app. QtCore fails to import on the target
    machine ("The specified procedure could not be found"). Only exclude an
    entry when System32 provides the same DLL, and never exclude System32 itself.
    This affects the build process only, not the user's persistent PATH.
    """
    system32 = os.path.join(os.environ.get('SystemRoot', r'C:\Windows'), 'System32')
    icu_names = tuple(
        name for name in ('icuuc.dll', 'icuin.dll')
        if os.path.isfile(os.path.join(system32, name))
    )
    if not icu_names:
        return

    kept = []
    for entry in os.environ.get('PATH', '').split(os.pathsep):
        candidate = entry.strip('"')
        is_system32 = os.path.normcase(os.path.abspath(candidate)) == os.path.normcase(system32)
        shadows_icu = any(os.path.isfile(os.path.join(candidate, name)) for name in icu_names)
        if shadows_icu and not is_system32:
            print(f'[netspeedtray.spec] Ignoring PATH entry with shadowing ICU DLLs: {entry}')
            continue
        kept.append(entry)
    os.environ['PATH'] = os.pathsep.join(kept)


_remove_path_entries_shadowing_windows_icu()

block_cipher = None

# version_info.txt is GENERATED (build.bat / build-exe-only.bat run create_version_info.py first) and
# untracked since 2.2.0: the tracked copy went stale at 2.1.5 and every build dirtied the tree. A
# hand-run PyInstaller without it gets this message instead of a bare file-not-found from EXE().
if not os.path.isfile(os.path.join(SPECPATH, 'version_info.txt')):
    raise SystemExit("[netspeedtray.spec] build/version_info.txt is missing - run build.bat, or "
                     "'python create_version_info.py <version>' in build/ first.")

# NO UPX, on purpose (2.2.0). UPX rewrites a PE file, which strips its Authenticode signature: the
# 2.2.0-beta.3 zip shipped _socket.pyd, _sqlite3.pyd, sqlite3.dll, _ctypes.pyd, libffi-8.dll and the
# rest of CPython's own extension modules UNSIGNED although the build Python's copies carry the
# Python Software Foundation's signature. Smart App Control evaluates every DLL the process loads,
# and a packed binary also has a hash nobody else has ever seen (no reputation) and is a classic AV
# heuristic. Packing had a history of breaking things here too: OpenSSL/_ssl (HTTPS) and numpy's
# _multiarray_umath + OpenBLAS ("DLL load failed", #136) both had to be excluded. The cost is size
# (see the PR for the measured delta); correctness and trust win, as they did for OpenSSL.
# The guard at the end of this file fails the build if any bundled binary is UPX-packed.
_UPX = False

# Define your manual hidden imports
my_hidden_imports = [
    'PyQt6.QtCore',
    'PyQt6.QtGui',
    'PyQt6.QtWidgets',
    'psutil',
    # PyWinRT 3.2.1 dynamically projects these types; it has no automatic hook.
    'winrt.runtime',
    'winrt.system',
    'winrt.windows.foundation',
    'winrt.windows.foundation.collections',
    'winrt.windows.networking.connectivity',
    # 2.3 C1a toasts (imported lazily by core/toast_notifier; the in-app card reads notification_mode).
    'winrt.windows.data.xml.dom',
    'winrt.windows.ui.notifications',
    'win32api',
    # Imported lazily by monitor.py's single-instance check (per-user instance scan); a missing one
    # there would fall back to psutil, then assume an instance is running - keep them bundled.
    'win32ts',
    'win32security',
    'win32com.shell.shell',
    # Imported lazily by utils/secret_store.py (DPAPI for the LibreHardwareMonitor password). Without
    # it a saved password silently never decrypts and LHM with authentication on answers 401.
    'win32crypt',
    'matplotlib',
    'matplotlib.pyplot',
    'matplotlib.backends.backend_qtagg',
    'numpy',
    'signal',
    'wmi',
    # Imported lazily by utils/https.py: the update checker/downloader verify TLS through Windows'
    # chain engine with it, which fetches a missing root on demand. Without it a fresh Windows
    # install fails every update check with CERTIFICATE_VERIFY_FAILED (rc.2 VM session).
    'truststore',
    # C8 (2.3): the GPU makers' own libraries, imported lazily (only with that maker's GPU present) by
    # core/gpu_vendor. Both are pure Python and load the driver's signed DLLs - nothing new to sign.
    'pynvml',            # nvidia-ml-py
    'pyzes',
    'netspeedtray.core.gpu_vendor.nvidia',
    'netspeedtray.core.gpu_vendor.intel',
    'netspeedtray.core.gpu_vendor.amd_adl',
]

# Modules that get pulled in transitively but aren't used by NetSpeedTray.
# Each line is a deliberate exclusion — adding more is fine, but verify the
# resulting EXE still launches and that Graph + App Activity render correctly
# before merging changes here.
my_excludes = [
    # We already had this one.
    'pandas',

    # Tk: app uses PyQt6, not Tk. matplotlib's default backend probe touches
    # this so excluding the Python module forces the QtAgg path we want.
    'tkinter',
    '_tkinter',

    # Developer-only tooling that PyInstaller picks up via setuptools/pip.
    'lib2to3',
    'pydoc_data',
    'IPython',
    'jedi',
    'notebook',

    # Matplotlib backends we never use. App explicitly calls
    # matplotlib.use('QtAgg') in monitor.py, so non-Qt backends are dead weight.
    'matplotlib.backends.backend_wx',
    'matplotlib.backends.backend_wxagg',
    'matplotlib.backends.backend_wxcairo',
    'matplotlib.backends.backend_gtk3',
    'matplotlib.backends.backend_gtk3agg',
    'matplotlib.backends.backend_gtk3cairo',
    'matplotlib.backends.backend_gtk4',
    'matplotlib.backends.backend_gtk4agg',
    'matplotlib.backends.backend_gtk4cairo',
    'matplotlib.backends.backend_tkagg',
    'matplotlib.backends.backend_tkcairo',
    'matplotlib.backends.backend_webagg',
    'matplotlib.backends.backend_webagg_core',
    'matplotlib.backends.backend_nbagg',
    'matplotlib.backends.backend_macosx',

    # 3D / geographic plotting toolkits — app only does 2D line charts.
    'mpl_toolkits.mplot3d',
    'mpl_toolkits.basemap',

    # --- PyQt6 modules we never import (verified by grep across src/) ---
    # UpdateChecker uses stdlib urllib, not QtNetwork. Excluding it drops
    # Qt6Network.dll + libcrypto-3.dll + libssl-3.dll (~7 MB uncompressed).
    'PyQt6.QtNetwork',
    # PDF rendering not used. Drops Qt6Pdf.dll (~5 MB).
    'PyQt6.QtPdf',
    'PyQt6.QtPdfWidgets',
    # We render via QPainter and matplotlib. No Quick/QML/3D anywhere.
    'PyQt6.QtQml',
    'PyQt6.QtQuick',
    'PyQt6.QtQuickWidgets',
    'PyQt6.QtQuick3D',
    'PyQt6.QtMultimedia',
    'PyQt6.QtMultimediaWidgets',
    'PyQt6.QtWebEngine',
    'PyQt6.QtWebEngineCore',
    'PyQt6.QtWebEngineWidgets',
    'PyQt6.QtWebChannel',
    'PyQt6.QtSql',
    'PyQt6.QtDesigner',
    'PyQt6.QtCharts',
    'PyQt6.QtTest',
    'PyQt6.QtPositioning',
    'PyQt6.QtLocation',
    'PyQt6.QtSensors',
    'PyQt6.QtBluetooth',
    'PyQt6.QtNfc',
    'PyQt6.QtSerialPort',
    'PyQt6.QtSerialBus',
    'PyQt6.QtRemoteObjects',
    'PyQt6.QtDBus',
    'PyQt6.QtHelp',
    'PyQt6.QtOpenGL',
    'PyQt6.QtOpenGLWidgets',

    # Pythonwin is the win32-based MFC IDE shell shipped with pywin32.
    # We use win32api/event/gui/con — none need MFC. Drops mfc140u.dll (~5 MB)
    # plus win32ui.pyd (~1 MB).
    'pythonwin',
    'win32ui',
    'win32uiole',

    # Windows Event Log bindings. Pulled in transitively (the only stdlib
    # consumer is logging.handlers.NTEventLogHandler, which we don't use - we
    # log to a file). Nothing in src/ imports win32evtlog. Excluding it drops
    # win32\win32evtlog.pyd, which some heuristic AVs (e.g. Webroot) flag as a
    # false positive on the frozen build (#135). Verify the EXE still launches
    # and file logging works after changing this.
    'win32evtlog',
    'win32evtlogutil',

    # PIL plugins for image formats we never load. matplotlib's PIL usage
    # is only for PNG figure backing — these niche codecs are dead weight.
    # Drops PIL\_avif.cp311.pyd (~7.5 MB uncompressed) plus minor formats.
    'PIL.AvifImagePlugin',
    'PIL.HeifImagePlugin',
    'PIL.JpegPresets',
    'PIL.PsdImagePlugin',
    'PIL.SgiImagePlugin',
    'PIL.SunImagePlugin',
    'PIL.TgaImagePlugin',
    'PIL.WmfImagePlugin',
    'PIL.WebPImagePlugin',
    'PIL.XbmImagePlugin',
    'PIL.XpmImagePlugin',
]


def _drop_unused_qt_artifacts(items):
    """Remove Qt artifacts whose Python bindings we've excluded.

    PyInstaller's PyQt6 hook always bundles the entire `PyQt6\\Qt6\\bin\\`
    folder and `Qt6/plugins/` tree, even when only QtCore/QtGui/QtWidgets are
    imported. This filter post-processes the binaries+datas list to drop the
    DLLs and plugins backing modules that don't appear in any import path:

      * Qt6Pdf.dll, Qt6Quick*.dll, Qt6Qml*.dll, Qt6Multimedia*.dll,
        Qt6Network.dll + OpenSSL DLLs, Qt6Designer.dll, Qt6Sql.dll
      * Plugins under sqldrivers/, sceneparsers/, assetimporters/,
        renderers/, qmlls/, multimedia/, position/, sensors/, webview/,
        designer/, scxmldatamodel/
      * QML asset trees we'll never touch (~5 MB of QtQuick.Controls)

    These cuts are only safe because the corresponding `PyQt6.Qt*` module
    is in `my_excludes` above — i.e. nothing in our code paths will ever
    `dlopen` them. Adding a new PyQt6 import without removing the matching
    line here will produce ImportError at runtime.
    """
    drop_dll_names = {
        # PDF
        'qt6pdf.dll',
        # Quick/QML/3D
        'qt6qml.dll', 'qt6qmlcore.dll', 'qt6qmlmodels.dll', 'qt6qmlworkerscript.dll',
        'qt6qmlmeta.dll',
        'qt6quick.dll', 'qt6quickcontrols2.dll', 'qt6quickcontrols2basic.dll',
        'qt6quickcontrols2basicstyleimpl.dll', 'qt6quickcontrols2fusion.dll',
        'qt6quickcontrols2fusionstyleimpl.dll', 'qt6quickcontrols2imagine.dll',
        'qt6quickcontrols2imaginestyleimpl.dll', 'qt6quickcontrols2impl.dll',
        'qt6quickcontrols2material.dll', 'qt6quickcontrols2materialstyleimpl.dll',
        'qt6quickcontrols2universal.dll', 'qt6quickcontrols2universalstyleimpl.dll',
        'qt6quickdialogs2.dll', 'qt6quickdialogs2quickimpl.dll',
        'qt6quickdialogs2utils.dll', 'qt6quicklayouts.dll', 'qt6quickparticles.dll',
        'qt6quickshapes.dll', 'qt6quicktemplates2.dll', 'qt6quicktest.dll',
        'qt6quickwidgets.dll', 'qt6quickeffects.dll',
        'qt6quick3d.dll', 'qt6quick3dassetimport.dll', 'qt6quick3dassetutils.dll',
        'qt6quick3deffects.dll', 'qt6quick3dglslparser.dll', 'qt6quick3dhelpers.dll',
        'qt6quick3dhelpersimpl.dll', 'qt6quick3diblbaker.dll',
        'qt6quick3dparticleeffects.dll', 'qt6quick3dparticles.dll',
        'qt6quick3dphysics.dll', 'qt6quick3dphysicshelpers.dll',
        'qt6quick3druntimerender.dll', 'qt6quick3dspatialaudio.dll',
        'qt6quick3dutils.dll', 'qt6quick3dxr.dll',
        'qt6shadertools.dll',
        # Multimedia
        'qt6multimedia.dll', 'qt6multimediawidgets.dll', 'qt6multimediaquick.dll',
        'qt6spatialaudio.dll', 'avcodec-61.dll', 'avformat-61.dll', 'avutil-59.dll',
        'swresample-5.dll', 'swscale-8.dll',
        # Qt's networking stack. We exclude the PyQt6.QtNetwork *module*, so
        # qt6network.dll is dead weight and safe to drop.
        #
        # DO NOT add libcrypto-3.dll / libssl-3.dll here. Those are OpenSSL, and
        # on Windows Python's own `ssl` module (urllib -> _ssl.pyd / _hashlib.pyd)
        # is backed by OpenSSL, NOT SChannel. This filter matches by *basename*,
        # so listing them strips Python's copy too — which is exactly what broke
        # all HTTPS in v1.3.2 ("Could not check for updates"). Keep them bundled.
        'qt6network.dll',
        # Designer
        'qt6designer.dll', 'qt6designercomponents.dll', 'qt6uitools.dll',
        # SQL
        'qt6sql.dll',
        # Other unused
        'qt6charts.dll', 'qt6chartsqml.dll',
        'qt6test.dll',
        'qt6positioning.dll', 'qt6positioningquick.dll',
        'qt6location.dll',
        'qt6sensors.dll', 'qt6sensorsquick.dll',
        'qt6bluetooth.dll', 'qt6nfc.dll',
        'qt6serialport.dll', 'qt6serialbus.dll',
        'qt6remoteobjects.dll', 'qt6remoteobjectsqml.dll',
        'qt6webengine.dll', 'qt6webengineCore.dll', 'qt6webenginewidgets.dll',
        'qt6webchannel.dll', 'qt6webchannelquick.dll',
        'qt6help.dll',
        'qt6opengl.dll', 'qt6openglwidgets.dll',
        'qt6dbus.dll',
        'qt6scxml.dll', 'qt6scxmlqml.dll', 'qt6statemachine.dll',
        'qt6texttospeech.dll',
        'qt6dataVisualization.dll', 'qt6datavisualizationqml.dll',
        'qt6virtualkeyboard.dll',
        'qt6httpserver.dll', 'qt6grpc.dll', 'qt6protobuf.dll', 'qt6protobufquick.dll',
        'qt6concurrent.dll', 'qt6xml.dll',
    }
    drop_plugin_dirs = {
        'sqldrivers', 'sceneparsers', 'assetimporters', 'renderers', 'qmlls',
        'multimedia', 'position', 'sensors', 'webview', 'designer',
        'scxmldatamodel', 'qtwebengine',
    }
    drop_qml_modules = {
        # The matched suffix in the artifact path. ~5 MB of asset graphs.
        'qml\\QtQuick', 'qml\\Qt3D', 'qml\\QtMultimedia', 'qml\\QtCharts',
        'qml\\QtPdf', 'qml\\QtWebEngine', 'qml\\QtWebChannel',
    }
    # Software OpenGL fallback (~20 MB uncompressed). Qt prefers hardware
    # acceleration; on systems with broken GPU drivers Qt can fall back to
    # this. We keep it — removing it is the highest-risk cut.
    # If you do want to drop it, add 'opengl32sw.dll' to drop_dll_names.

    kept = []
    dropped_count = 0
    dropped_bytes = 0
    for item in items:
        dest, src, kind = item[0], item[1], item[2]
        lower_dest = dest.lower().replace('/', '\\')
        basename = os.path.basename(lower_dest)
        if basename in drop_dll_names:
            dropped_count += 1
            try:
                dropped_bytes += os.path.getsize(src) if src else 0
            except OSError:
                pass
            continue
        if any(f'\\plugins\\{d}\\' in lower_dest for d in drop_plugin_dirs):
            dropped_count += 1
            continue
        if any(m.lower() in lower_dest for m in drop_qml_modules):
            dropped_count += 1
            continue
        kept.append(item)
    print(
        f'[netspeedtray.spec] Dropped {dropped_count} unused Qt artifacts '
        f'(~{dropped_bytes/1024/1024:.1f} MB on-disk).'
    )
    return kept


a = Analysis(
    ['..\\src\\monitor.py'],
    pathex=[],
    binaries=[],
    datas=[
        ('..\\assets', 'assets'),
        ('..\\src\\netspeedtray\\constants\\locales', 'netspeedtray/constants/locales')
    ],
    hiddenimports=my_hidden_imports,
    hookspath=[],
    runtime_hooks=[],
    excludes=my_excludes,
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False
)

# Strip Qt DLLs/plugins for modules we excluded above. PyInstaller's PyQt6
# hook bundles them unconditionally; we have to filter post-analysis.
a.binaries = _drop_unused_qt_artifacts(a.binaries)
a.datas = _drop_unused_qt_artifacts(a.datas)

# Regression guard: v1.3.2 silently shipped without OpenSSL and broke every
# HTTPS call in the frozen app (the update checker, most visibly). Fail the
# build loudly rather than ship a bundle whose `ssl` module can't load.
_required_runtime_libs = ('libcrypto-3', 'libssl-3', '_ssl', '_hashlib')
_bundled_basenames = {os.path.basename(b[0]).lower() for b in a.binaries}
for _need in _required_runtime_libs:
    if not any(_need in name for name in _bundled_basenames):
        raise SystemExit(
            f"[netspeedtray.spec] FATAL: '{_need}' is missing from the bundle. "
            f"Python's ssl module will fail at runtime (HTTPS + update checker "
            f"broken). Check _drop_unused_qt_artifacts() and `my_excludes`."
        )
print('[netspeedtray.spec] SSL runtime libs present: OpenSSL + _ssl/_hashlib OK.')

# Same failure mode, one layer up: without truststore https.py silently falls back to OpenSSL's
# view of the store and fresh installs cannot check for updates. Fail the build instead.
if not any(name == 'truststore' or name.startswith('truststore.') for name, *_ in a.pure):
    raise SystemExit("[netspeedtray.spec] FATAL: 'truststore' is missing from the bundle "
                     "(pip install -r requirements.txt). Update checks would fail on fresh installs.")
print('[netspeedtray.spec] truststore bundled: HTTPS verified by Windows.')
# Same failure mode for the Wi-Fi name (#493): a venv without the winrt-* packages only logs the
# missing hidden imports, and the frozen app silently never shows the network name.
_winrt_names = {name.replace('\\', '.').replace('/', '.').lower() for name, *_ in a.binaries + a.pure}
for _need in ('winrt._winrt', 'winrt.windows.networking.connectivity'):
    if not any(n == _need or n.startswith(_need + '.') for n in _winrt_names):
        raise SystemExit(f"[netspeedtray.spec] FATAL: '{_need}' is missing from the bundle "
                         "(pip install -r requirements.txt). The Wi-Fi name would never show.")
print('[netspeedtray.spec] winrt bundled: the Wi-Fi name can be read.')
# 2.3 C1a: without these an installed build silently posts no drop notifications (the toast import
# fails inside post() and is only logged).
for _need in ('winrt.windows.data.xml.dom', 'winrt.windows.ui.notifications'):
    if not any(n == _need or n.startswith(_need + '.') for n in _winrt_names):
        raise SystemExit(f"[netspeedtray.spec] FATAL: '{_need}' is missing from the bundle "
                         "(pip install -r requirements.txt). Drop notifications would never show.")
print('[netspeedtray.spec] winrt toasts bundled: drop notifications can be shown.')
# C8: without these the frozen app silently falls back to Task Manager's GPU counter (#638) and the
# nvidia-smi subprocess - the vendor readings would never show.
for _need in ('pynvml', 'pyzes', 'netspeedtray.core.gpu_vendor.reader', 'netspeedtray.core.gpu_vendor.nvidia',
              'netspeedtray.core.gpu_vendor.intel', 'netspeedtray.core.gpu_vendor.amd_adl'):
    if not any(name == _need for name, *_ in a.pure):
        raise SystemExit(f"[netspeedtray.spec] FATAL: '{_need}' is missing from the bundle "
                         "(pip install -r requirements.txt). GPU readings would fall back to Windows' counter.")
print('[netspeedtray.spec] GPU vendor libraries bundled: nvidia-ml-py, pyzes, ADL layer.')
# 2.2.1: the portable updater checks every file against the manifest signed into the new exe, and
# fails closed: without this module every portable update would be refused. It is imported lazily
# (inside functions), so make sure the analysis found it.
if not any(name == 'netspeedtray.utils.bundle_manifest' for name, *_ in a.pure):
    raise SystemExit("[netspeedtray.spec] FATAL: 'netspeedtray.utils.bundle_manifest' is missing "
                     "from the bundle. Every portable update would be refused.")

# Regression guard (#425): Qt6Core.dll imports icuuc.dll/icuin.dll by bare name and must get
# Windows' own copies from System32. PyInstaller never bundles those, so any ICU DLL in the
# bundle came from a foreign PATH entry (e.g. Poppler) and would shadow System32 at runtime.
_foreign_icu = sorted(n for n in _bundled_basenames if n in ('icuuc.dll', 'icuin.dll'))
if _foreign_icu:
    raise SystemExit(
        f"[netspeedtray.spec] FATAL: foreign ICU DLL(s) bundled: {_foreign_icu}. QtCore would load "
        f"them instead of System32's and fail at startup. Remove the PATH entry that provides them."
    )

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

# UPX is off for every target (see _UPX at the top). Should anyone ever turn it back on, the files
# below must stay excluded whatever else is packed - each broke or lost something when packed:
#   vcruntime140*/msvcp140* and every vendor-signed binary - packing strips the signature;
#   python3*.dll - startup cost; opengl32sw.dll - Mesa-derived, breaks when packed;
#   libcrypto-3.dll, libssl-3.dll, _ssl.pyd, _hashlib.pyd - SSL load/handshake failures;
#   _multiarray_umath*.pyd, libscipy_openblas*.dll - "DLL load failed" (#136).

# --- Build mode: ONEDIR (release, default) vs ONEFILE (dev/test) ---
# ONEDIR (default): a small bootstrap exe + an `_internal/` folder that holds the
#   dependencies exactly once. Roughly HALF the size of onefile, and faster to
#   launch (no self-extraction to a temp dir on every run). This is what
#   build.bat ships (installer + portable zip) and what setup.iss expects.
# ONEFILE (NST_ONEFILE=1): a single self-contained exe - convenient for quick
#   testing or handing someone one portable file. Produced by build-exe-only.bat.
#
# The previous spec did BOTH at once: the EXE bundled a.binaries/a.datas
# (onefile) AND COLLECT re-copied them loose into the folder, so the release
# folder carried the whole payload twice (~2x on-disk). Splitting the two modes
# fixes that.

# GPLv3 section 4 says every copy carries the licence, and the bundled libraries (Qt's LGPLv3, the
# BSD/MIT/Apache packages) expect their notices to travel with the binaries. Write LICENSE.txt and a
# freshly generated THIRD-PARTY-NOTICES.txt (build/third_party_notices.py, from this build venv's
# package metadata) NEXT TO NetSpeedTray.exe. In onedir mode this runs before build.bat embeds the
# bundle manifest, so both files are covered by it and land in the installer and the portable zip.
_RELEASE_DOCS = ('LICENSE.txt', 'THIRD-PARTY-NOTICES.txt')


def _write_release_docs(target_dir):
    import importlib.util
    _spec = importlib.util.spec_from_file_location(
        'nst_third_party_notices', os.path.join(SPECPATH, 'third_party_notices.py'))
    _mod = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)
    written = _mod.write_release_docs(target_dir)
    names = sorted(os.path.basename(p) for p in written)
    if names != sorted(_RELEASE_DOCS):
        raise SystemExit(f"[netspeedtray.spec] FATAL: licence files written {names}, "
                         f"expected {sorted(_RELEASE_DOCS)}")
    for p in written:
        if os.path.getsize(p) < 1024:
            raise SystemExit(f"[netspeedtray.spec] FATAL: {p} is suspiciously small")
    print(f'[netspeedtray.spec] Licence files written next to the exe: {", ".join(names)}')

_onefile = bool(os.environ.get('NST_ONEFILE'))

if _onefile:
    print('[netspeedtray.spec] Build mode: ONEFILE (single self-contained exe).')
    exe = EXE(
        pyz,
        a.scripts,
        [],
        a.binaries,
        a.datas,
        name='NetSpeedTray',
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=_UPX,
        runtime_tmpdir=None,
        console=False,
        disable_windowed_traceback=False,
        target_arch=None,
        codesign_identity=None,
        entitlements_file=None,
        icon='..\\assets\\NetSpeedTray.ico',
        version='version_info.txt'
    )
    _write_release_docs(DISTPATH)
else:
    print('[netspeedtray.spec] Build mode: ONEDIR (bootstrap exe + _internal/).')
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name='NetSpeedTray',
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=_UPX,
        runtime_tmpdir=None,
        console=False,
        disable_windowed_traceback=False,
        target_arch=None,
        codesign_identity=None,
        entitlements_file=None,
        icon='..\\assets\\NetSpeedTray.ico',
        version='version_info.txt'
    )
    coll = COLLECT(
        exe,
        a.binaries,
        a.zipfiles,
        a.datas,
        strip=False,
        upx=_UPX,
        name='NetSpeedTray'
    )
    _write_release_docs(os.path.join(DISTPATH, 'NetSpeedTray'))
    # Guard: no bundled binary may be UPX-packed (see _UPX at the top). Packing strips a vendor's
    # Authenticode signature and nothing else would ever say so - the beta.3 zip shipped ~20
    # PSF-signed CPython modules unsigned. A packed PE carries UPX's section names in its header.
    _packed = []
    for _dirpath, _dirs, _files in os.walk(os.path.join(DISTPATH, 'NetSpeedTray')):
        for _f in _files:
            if _f.lower().endswith(('.dll', '.pyd', '.exe')):
                with open(os.path.join(_dirpath, _f), 'rb') as _fh:
                    if b'UPX0' in _fh.read(4096):
                        _packed.append(_f)
    if _packed:
        raise SystemExit(f"[netspeedtray.spec] FATAL: UPX-packed binaries in the bundle "
                         f"(signatures stripped): {sorted(_packed)[:10]}")
    print('[netspeedtray.spec] No UPX-packed binaries in the bundle; vendor signatures intact.')
