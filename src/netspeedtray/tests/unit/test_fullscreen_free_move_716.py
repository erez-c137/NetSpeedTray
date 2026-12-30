"""
#716, Free Move: the fullscreen gate judges the taskbar of the monitor the widget sits on (a free-moved
widget can be dragged onto another monitor), not the preferred monitor's.
"""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from netspeedtray.tests.unit.fake_zorder_desktop import TASKBAR, TASKBAR2, taskbar


def test_free_move_judges_the_taskbar_of_the_monitor_the_widget_is_on(q_app):
    from netspeedtray.views.widget import main as main_mod
    preferred, own = taskbar(TASKBAR), taskbar(TASKBAR2)
    stub = SimpleNamespace(config={"free_move": True},
                           screen=MagicMock(return_value=MagicMock(name="s", **{"name.return_value": "DISPLAY2"})))
    with patch.object(main_mod, "get_taskbar_for_screen", return_value=own) as lookup:
        assert main_mod._fullscreen_taskbar(stub, preferred) is own
        lookup.assert_called_once_with("DISPLAY2")
        lookup.return_value = None                   # no taskbar on that monitor: the preferred one
        assert main_mod._fullscreen_taskbar(stub, preferred) is preferred
    stub.config["free_move"] = False                 # docked: always the preferred one
    with patch.object(main_mod, "get_taskbar_for_screen") as lookup:
        assert main_mod._fullscreen_taskbar(stub, preferred) is preferred
        lookup.assert_not_called()


def test_the_lookup_never_falls_back_to_the_primary_taskbar(q_app):
    """get_taskbar_for_screen answers for THAT screen only - get_taskbar_info would hand back the
    primary's taskbar, and a fullscreen app on the primary would hide a widget dragged elsewhere."""
    from netspeedtray.utils import taskbar_utils as tu
    primary = taskbar(TASKBAR)
    with patch.object(tu, "get_all_taskbar_info", return_value=[primary]), \
            patch.object(tu, "_select_taskbar_for_screen", return_value=None) as select:
        assert tu.get_taskbar_for_screen("DISPLAY3") is None
        select.assert_called_once_with([primary], "DISPLAY3")
        assert tu.get_taskbar_for_screen(None) is None
