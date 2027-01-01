"""Close waits for an in-flight metrics write; the commit survives reopen."""
import tempfile
import threading
import unittest
from pathlib import Path

from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.reader import read_history
from watch_dog.metrics.sources import Observation
from watch_dog.metrics.storage import MetricsStorageError, MetricsStore

_CPU = '''
[storage]
path = "__DB__"
retention_seconds = 100000
[[storage.stages]]
start_age_seconds = 0
bucket_seconds = 10
[cpu]
interval_seconds = 10
[memory]
enabled = false
[swap]
enabled = false
[volumes]
enabled = false
[disk]
enabled = false
[swap_activity]
enabled = false
[network]
enabled = false
[cores]
enabled = false
[temperature]
enabled = false
[smart]
enabled = false
'''


class MetricsCloseReleaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def open_store(self, db_name):
        path = self.root / f'{Path(db_name).stem}.toml'
        path.write_text(_CPU.replace('__DB__', db_name), encoding='utf-8')
        cfg = load_metrics_config(path)
        store = MetricsStore(cfg)
        self.addCleanup(store.close)
        return store, cfg

    def test_close_waits_for_open_commit_then_reopen_keeps_it(self):
        store, cfg = self.open_store('close-tx.sqlite3')
        point = (Observation('cpu.utilization', 4.5, None),)
        store.commit_poll('cpu', 0, 10, 100, point)
        path = cfg.storage.path
        entered, release = threading.Event(), threading.Event()
        close_started, closed = threading.Event(), threading.Event()
        original = store._commit_poll_body
        work_errors, close_errors = [], []

        def gated(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise TimeoutError('in-flight write was not released')
            return original(*args, **kwargs)

        def writer():
            try:
                store.commit_poll('cpu', 10, 10, 110, (Observation('cpu.utilization', 8.0, None),))
            except Exception as exc:  # noqa: BLE001 - collect for the main thread
                work_errors.append(exc)

        def closer():
            close_started.set()
            try:
                store.close()
            except Exception as exc:  # noqa: BLE001 - collect for the main thread
                close_errors.append(exc)
            finally:
                closed.set()

        store._commit_poll_body = gated
        worker = threading.Thread(target=writer)
        closer_thread = threading.Thread(target=closer)
        try:
            worker.start()
            self.assertTrue(entered.wait(2), 'in-flight write did not start')
            closer_thread.start()
            self.assertTrue(close_started.wait(2), 'close did not start')
            self.assertFalse(closed.wait(1), 'close finished while the write was still open')
            self.assertIsNotNone(store.conn)
            release.set()
            worker.join(5)
            closer_thread.join(5)
            self.assertFalse(worker.is_alive())
            self.assertFalse(closer_thread.is_alive())
            self.assertEqual(work_errors, [])
            self.assertEqual(close_errors, [])
            self.assertIsNone(store.conn)
        finally:
            release.set()
            if worker.ident is not None:
                worker.join(5)
            if closer_thread.ident is not None:
                closer_thread.join(5)
            store._commit_poll_body = original
        with self.assertRaises(MetricsStorageError) as raised:
            store.commit_poll('cpu', 20, 10, 120, (Observation('cpu.utilization', 1.0, None),))
        self.assertEqual(str(raised.exception), 'metrics database is closed')
        again = MetricsStore(cfg)
        self.addCleanup(again.close)
        self.assertEqual(again.cursor('cpu'), 10)
        starts = [int(row['bucket_start']) for row in read_history(path, 'cpu.utilization', 'host')]
        self.assertEqual(starts, [0, 10])


if __name__ == '__main__':
    unittest.main()
