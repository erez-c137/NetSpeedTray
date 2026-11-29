"""
Calmer automatic units for the live widget readout (#633, #577).

With automatic units ("Kbps · Mbps · Gbps"), a rate hovering around a unit boundary used to flip the
painted unit every poll ("900 Kbps" / "1.1 Mbps" / "950 Kbps" ...). ``UnitHold`` remembers the unit tier
currently shown for each readout slot (upload, download, the side taskbar's shared unit):

- a LARGER natural tier is shown at once - a value that would not fit is never shown in the smaller unit;
- a natural tier ONE below the shown one is held while the value still reads as a number there
  ("0.3 Mbps", never "0.0 Mbps"), and shown once it has been the natural tier, without a break, for
  ``hold_s`` seconds (``constants.network.units.UNIT_DOWNSHIFT_HOLD_S``);
- a fall of two or more units, or a value that would read zero in the held unit, steps down at once -
  automatic units never show a false-looking 0.0 ("0.0 Gbps" for 300 Kbps).

Time-based, never sample-counted, so the 0.5 s and 1 s update rates hold alike. Qt-free; the clock is
injectable for tests. The fixed "Mbps · Gbps" mode does not use it (its unit never moves anyway).
"""
from __future__ import annotations

import time
from typing import Callable, Dict, Hashable, Optional

#: ``reads_nonzero(tier)``: does the current value read as something other than zero in unit ``tier``
#: (helpers.speed_reads_nonzero_at / compact_reads_nonzero_at, with the user's decimal places)?
ReadsNonzero = Callable[[int], bool]

from netspeedtray import constants


class UnitHold:
    """Per-slot shown unit tier (0 base, 1 kilo, 2 mega, 3 giga) with a timed step down."""

    def __init__(self, hold_s: Optional[float] = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._hold_s = float(constants.network.units.UNIT_DOWNSHIFT_HOLD_S if hold_s is None else hold_s)
        self._clock = clock
        self._shown: Dict[str, int] = {}
        self._lower_since: Dict[str, float] = {}
        self._context: Optional[Hashable] = None

    def set_context(self, context: Hashable) -> None:
        """The settings the tiers belong to (unit type, display mode). A change forgets every held tier:
        a megabit tier means nothing in bytes, and switching modes starts fresh."""
        if context != self._context:
            self._context = context
            self.reset()

    @property
    def context(self) -> Optional[Hashable]:
        return self._context

    def reset(self) -> None:
        self._shown.clear()
        self._lower_since.clear()

    def restart_countdowns(self) -> None:
        """Pending step-downs start over (after a pause: the rate was not watched meanwhile, so the
        "continuously smaller" condition has to be seen again). Shown tiers are kept."""
        self._lower_since.clear()

    def shown(self, slot: str) -> Optional[int]:
        return self._shown.get(slot)

    def update(self, slot: str, natural: int, reads_nonzero: ReadsNonzero) -> int:
        """Feed one new rate's natural tier for ``slot``; returns the tier to show. ``reads_nonzero``
        tells whether the rate reads as a number in a given tier (see ReadsNonzero)."""
        natural = int(natural)
        shown = self._shown.get(slot)
        if (shown is None or natural >= shown or shown - natural > 1
                or not reads_nonzero(shown)):
            # First reading, the same unit, a step up - or a fall the hold must not hide (two units
            # down, or "0.0" in the held unit): show the natural unit now.
            self._shown[slot] = natural
            self._lower_since.pop(slot, None)
            return natural
        now = self._clock()
        since = self._lower_since.setdefault(slot, now)
        if now - since >= self._hold_s:
            self._shown[slot] = natural
            self._lower_since.pop(slot, None)
            return natural
        return shown
