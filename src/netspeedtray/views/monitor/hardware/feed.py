"""
HardwareFeed - owns the per-process CPU/RAM/GPU sampler for the Monitor's Hardware tab.

Same lifecycle shape as the Network tab's AppActivityFeed: a worker on its own QThread, polled only
while the Hardware tab is visible, degrading to an 'unavailable' signal under RDP (where
performance data is unreliable and there's no GPU) without spawning a thread. On teardown it releases
the worker's PDH GPU query on the worker thread, then deletes the worker on its own loop.

Matplotlib-free: imports only Qt + the snapshot/PDH worker + rdp_utils (lazy).
"""
from __future__ import annotations

import logging
from typing import Optional

from PyQt6.QtCore import QObject, QThread, QTimer, pyqtSignal

from netspeedtray.core.thread_reaper import retire_qt_thread
from netspeedtray.views.monitor.hardware.worker import HardwareActivityWorker


class HardwareFeed(QObject):
    """Lifecycle wrapper around HardwareActivityWorker: poll while shown, idle while hidden."""

    payload_ready = pyqtSignal(object)
    unavailable = pyqtSignal(str)
    _request_sample = pyqtSignal()

    POLL_MS = 2000

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self.logger = logging.getLogger("NetSpeedTray.HardwareFeed")
        self._thread: Optional[QThread] = None
        self._worker: Optional[HardwareActivityWorker] = None
        self._rdp = False
        self._timer = QTimer(self)
        self._timer.setInterval(self.POLL_MS)
        self._timer.timeout.connect(self._poll)
        self._in_flight = False   # a sample is running or queued on the worker thread

    def _ensure_worker(self) -> None:
        if self._worker is not None or self._rdp:
            return
        from netspeedtray.utils.rdp_utils import is_rdp_session
        if is_rdp_session():
            self._rdp = True
            self.unavailable.emit("rdp")
            return
        self._thread = QThread()
        self._worker = HardwareActivityWorker()
        self._worker.moveToThread(self._thread)
        self._worker.data_ready.connect(self.payload_ready)
        self._worker.data_ready.connect(self._on_sample_done)
        self._worker.error.connect(self._on_worker_error)
        self._request_sample.connect(self._worker.sample)
        # On thread finish (during quit), release the PDH query then delete the worker - both on the
        # worker's own loop, so neither is lost to a stopped event loop.
        self._thread.finished.connect(self._worker.close_gpu_query)
        self._thread.finished.connect(self._worker.deleteLater)
        self._thread.start()

    def _poll(self) -> None:
        """Ask for a sample unless one is still pending: slower-than-the-timer samples would queue up
        and keep running after the tab was left (#732)."""
        if not self._in_flight:
            self._in_flight = True
            self._request_sample.emit()

    def _on_sample_done(self, _payload: object) -> None:
        self._in_flight = False

    def _on_worker_error(self, message: str) -> None:
        self._in_flight = False
        self.logger.debug("hardware feed worker error: %s", message)

    def start(self) -> None:
        self._ensure_worker()
        if self._rdp:
            return
        if not self._timer.isActive():
            self._timer.start()
        self._poll()

    def stop(self) -> None:
        self._timer.stop()

    def teardown(self) -> None:
        self.stop()
        thread, worker = self._thread, self._worker
        self._worker = None
        self._thread = None
        self._in_flight = False
        if thread is None:
            return
        if worker is not None:
            for signal, slot in ((worker.data_ready, self.payload_ready),
                                 (worker.data_ready, self._on_sample_done),
                                 (self._request_sample, worker.sample)):
                try:
                    signal.disconnect(slot)
                except (TypeError, RuntimeError):
                    pass
        retire_qt_thread(thread, worker, "hardware feed")
