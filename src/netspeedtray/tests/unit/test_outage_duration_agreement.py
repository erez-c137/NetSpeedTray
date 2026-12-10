"""The "Back online" notification and the Connection history row say the same length for one outage
(VM 2026-12-10, F1: a 163 s outage read "about 3m" on the toast and "2m" in the history and Copy).

One helper (helpers.format_outage_duration), one rule: whole seconds below a minute, then whole
minutes rounded half up. Nearest (not truncated) because the toast says "about", and because the row
also prints minute-resolution start/end clocks: a nearest-minute length matches the clocks'
difference about 3 times in 4, a truncated one only half the time.
"""
from datetime import datetime

import pytest

from netspeedtray.constants.i18n import I18nStrings
from netspeedtray.core import connection_alerts as CA
from netspeedtray.core import connection_history as CH
from netspeedtray.utils.helpers import format_outage_duration
from netspeedtray.views.monitor import connection_history_sheet as S

EN = I18nStrings("en_US")


@pytest.mark.parametrize("secs, want", [
    (0.2, "1s"), (1, "1s"), (44.4, "44s"), (59.4, "59s"),
    (59.5, "1m"), (89.9, "1m"), (90, "2m"), (149.9, "2m"), (150, "3m"),   # half up, never banker's
    (163, "3m"), (3599.6, "1h 0m"), (3600 + 5 * 60 + 31, "1h 6m"),
])
def test_one_rule(secs, want):
    assert format_outage_duration(secs, EN) == want


@pytest.mark.parametrize("secs", [0.5, 30, 59.6, 61, 89, 90, 119, 149, 150, 163, 179, 181, 3570, 3629, 7300])
def test_toast_and_history_row_agree(secs):
    start = datetime(2026, 12, 10, 14, 19, 37).timestamp()
    entry = CH.Entry(CH.KIND_DROP, start, start + secs, float(secs), (CH.LANE_ROUTER,))
    row = S.row_text(entry, EN, datetime.fromtimestamp(start + 7200))
    _title, body = CA.back_text(float(secs), EN)
    dur = format_outage_duration(secs, EN)
    assert body == f"Your connection was down for about {dur}."
    assert row.endswith(" · " + dur), row


def test_the_vm_outage_reads_3m_in_both():
    """The 163 s case from the VM: 2:19 PM - 2:22 PM. 3m, matching the clocks, in both places."""
    start = datetime(2026, 12, 10, 14, 19, 20).timestamp()
    entry = CH.Entry(CH.KIND_DROP, start, start + 163, 163.0, (CH.LANE_ROUTER,))
    assert S.row_text(entry, EN, datetime.fromtimestamp(start + 600)).endswith(" · Router · 3m")
    assert CA.back_text(163.0, EN)[1] == "Your connection was down for about 3m."
