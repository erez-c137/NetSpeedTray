"""Measure one transfer using the network controller's existing byte samples."""
from typing import Mapping, Optional, Tuple


class TransferMeasurement:
    def __init__(self, interface: Optional[str]) -> None:
        self.interface = interface
        self.reset(0.0)

    def reset(self, requested_at: float) -> None:
        self.requested_at = requested_at
        self.adapters: frozenset[str] = frozenset()
        self.started_at: Optional[float] = None
        self.ended_at: Optional[float] = None
        self.measured_seconds = 0.0
        self.up_bytes = self.down_bytes = 0.0
        self.up_peak = self.down_peak = 0.0
        self.incomplete = False

    def add_sample(self, sampled_at: float, seconds: float,
                   deltas: Mapping[str, Tuple[float, float]], monitored: set[str]) -> None:
        if sampled_at <= self.requested_at or (self.ended_at is not None and sampled_at <= self.ended_at):
            return
        if self.started_at is None:
            adapters = {self.interface} if self.interface else monitored
            if adapters and adapters <= deltas.keys():
                # Begin at a post-click counter read. Its delta includes time before Start.
                self.adapters = frozenset(adapters)
                self.started_at = self.ended_at = sampled_at
            return

        self.ended_at = sampled_at
        if seconds <= 0 or not self.adapters <= deltas.keys():
            self.incomplete = True
            return
        up = sum(deltas[name][0] for name in self.adapters)
        down = sum(deltas[name][1] for name in self.adapters)
        self.measured_seconds += seconds
        self.up_bytes += up
        self.down_bytes += down
        self.up_peak = max(self.up_peak, up / seconds)
        self.down_peak = max(self.down_peak, down / seconds)

    @property
    def duration(self) -> float:
        if self.started_at is None or self.ended_at is None:
            return 0.0
        return self.ended_at - self.started_at
