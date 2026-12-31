"""
#716 for "Show on all taskbars": a video fullscreen on a MIRROR's monitor while the user works on
another monitor keeps that mirror hidden (until #716 the foreground alone decided, so the mirror came
back over the video as soon as the focus moved).
"""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from netspeedtray.core.fullscreen_gate import FullscreenLatch
from netspeedtray.tests.unit.fake_zorder_desktop import VIDEO, WORK, Clock, base, patch_desktop, taskbar
from netspeedtray.utils import taskbar_utils as tu


def _readings(judge, clock, n=3, step=0.4):
    out = []
    for _ in range(n):
        clock.t += step
        out.append(judge())
    return out


# --- a mirror --------------------------------------------------------------------------------------------

def _mirror(clock):
    m = MagicMock()
    m.dead = False
    m.native_alive.return_value = True
    m.owner_lost.return_value = False
    m._main = SimpleNamespace(config={"keep_visible_fullscreen": False}, _is_context_menu_visible=False)
    m.isVisible.return_value = True
    m._fs_latch = FullscreenLatch(clock=clock)
    m.position_manager.is_yielding_to_apps.return_value = False
    return m


def test_mirror_stays_hidden_while_the_user_works_on_another_monitor(q_app):
    """A video fullscreen on the MIRROR's monitor, the focus on the main widget's monitor."""
    from netspeedtray.views.widget import mirror as mirror_mod
    desk = base()
    clock = Clock()
    m = _mirror(clock)
    tb = taskbar()

    def refresh(fg):
        mirror_mod.MirrorWidget.refresh(m, tb, fg)
        return m._obstructed

    with patch_desktop(desk), patch.object(mirror_mod, "is_taskbar_visible", return_value=True), \
            patch.object(mirror_mod, "win32gui", tu.win32gui):
        assert refresh(VIDEO) is True
        results = _readings(lambda: refresh(WORK), clock)
        assert results == [True, True, True], m._fs_latch.reason
        # 2.3.1: a mirror shows / hides without waiting on its owner's (Explorer's) thread.
        m._set_visible_without_owner_wait.assert_called_with(False)
        desk.w[VIDEO].iconic = True
        assert _readings(lambda: refresh(WORK), clock, n=2) == [True, False]


def test_mirror_manager_reticks_when_the_cover_changes_with_no_foreground_event(q_app):
    from netspeedtray.views.widget import mirror as mirror_mod
    desk = base()
    mgr = SimpleNamespace(_shut=False, _main=SimpleNamespace(config={"keep_visible_fullscreen": False}),
                          tick=MagicMock())
    mirror = SimpleNamespace(dead=False, _tb=taskbar(), _obstructed=True)
    mgr.mirrors = {"k": mirror}
    with patch_desktop(desk):
        mirror_mod.MirrorManager._on_zorder_for_fullscreen(mgr)
        mgr.tick.assert_not_called()                  # agrees: covered and obstructed
        desk.w[VIDEO].iconic = True
        mirror_mod.MirrorManager._on_zorder_for_fullscreen(mgr)
        mgr.tick.assert_called_once()                 # the video went: re-tick now
        mgr.tick.reset_mock()
        mgr._main.config["keep_visible_fullscreen"] = True
        mirror_mod.MirrorManager._on_zorder_for_fullscreen(mgr)
        mgr.tick.assert_not_called()


