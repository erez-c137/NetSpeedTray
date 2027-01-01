"""The hourly maintenance must not leave its pages in SQLite's cache: that grew the app ~0.3 MB an hour."""
from datetime import datetime

from netspeedtray.core.database import DatabaseWorker


def test_maintenance_hands_its_page_cache_back(tmp_path, q_app):
    worker = DatabaseWorker(tmp_path / "speed_history.db")
    worker._start_storage()
    try:
        seen = []
        worker.conn.set_trace_callback(seen.append)
        worker._run_maintenance({"keep_data": 365}, now=datetime.now())
        worker.conn.set_trace_callback(None)
        shrink = [i for i, sql in enumerate(seen) if "shrink_memory" in sql.lower()]
        rollups = [i for i, sql in enumerate(seen) if "last_maintenance_at" in sql]
        assert shrink and rollups and shrink[-1] > rollups[-1]      # after the work, not before it
    finally:
        worker.conn.close()
