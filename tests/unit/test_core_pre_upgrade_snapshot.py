"""Pre-upgrade snapshot/compact after 65+ past versions and mixed tails."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest

from watch_dog.config import CheckSpec, Config
from watch_dog.model import stamp
from watch_dog.reader import compact_snapshot, read_snapshot

BASE = datetime(2026, 11, 12, 10, tzinfo=timezone.utc)
NOW = BASE + timedelta(seconds=8)
OLD = (
    "CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);"
    "CREATE TABLE intervals(id INTEGER PRIMARY KEY, check_id TEXT NOT NULL, definition_id TEXT NOT NULL,"
    " status TEXT NOT NULL, reason_code TEXT NOT NULL, detail TEXT NOT NULL, first_checked_at TEXT NOT NULL,"
    " last_checked_at TEXT NOT NULL, samples_count INTEGER NOT NULL, duration_ms INTEGER);"
    "CREATE VIEW wd_intervals_v1 AS SELECT * FROM intervals;"
    "CREATE VIEW wd_latest_v1 AS SELECT i.* FROM intervals i WHERE id=("
    " SELECT MAX(j.id) FROM intervals j WHERE j.check_id=i.check_id AND j.definition_id=i.definition_id);"
)
INDEX = "CREATE INDEX check_definition ON intervals(check_id,definition_id,id);"
COLS = "id,check_id,definition_id,status,reason_code,detail,first_checked_at,last_checked_at,samples_count,duration_ms"
PAST = [f"0-{n:02d}" for n in range(66)]
LIVE = "now-live"


class PreUpgradeSnapshotTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def journal(self, name, indexed, definitions):
        path = self.root / name
        moment = stamp(BASE)
        conn = sqlite3.connect(path)
        try:
            conn.executescript(OLD + (INDEX if indexed else ""))
            conn.execute("INSERT INTO metadata VALUES ('schema_version','5'),('project_id','demo')")
            conn.executemany(
                f"INSERT INTO intervals({COLS}) VALUES (?,?,?,?,?,?,?,?,?,?)",
                [(ident, "web", definition, "ok", "space_ok", "row", moment, moment, 1, 1)
                 for ident, definition in enumerate(definitions, 1)])
            conn.commit()
        finally:
            conn.close()
        return path

    def observe(self, path):
        spec = CheckSpec("web", "disk", True, 5, None, LIVE, {"path": "."})
        cfg = Config("demo", path, 300, 600, (spec,))
        snap, compact = read_snapshot(cfg, NOW), compact_snapshot(cfg, NOW)
        item, short = snap["checks"][0], compact["checks"][0]
        return (snap["journal_state"], item["observation_state"], item["last_result"]["definition_id"],
                short["observation_state"], short["status"], short["last_checked_at"])

    def test_old_index_and_plain_keep_fresh_with_imported_tail(self):
        for indexed in (True, False):
            bare = self.journal(f"bare-{indexed}.db", indexed, PAST + [LIVE])
            imported = self.journal(f"legacy-{indexed}.db", indexed, PAST + [LIVE, "legacy:tail", "legacy:more"])
            self.assertEqual(self.observe(bare)[:5], ("ready", "fresh", LIVE, "fresh", "ok"), indexed)
            self.assertEqual(self.observe(imported)[:5], ("ready", "fresh", LIVE, "fresh", "ok"), indexed)

    def test_later_real_or_other_case_legacy_name_is_stale(self):
        for indexed in (True, False):
            for label, tail in (("real", "zzz-next"), ("upper", "LEGACY:tail"), ("mixed", "Legacy:tail")):
                path = self.journal(f"{indexed}-{label}.db", indexed, PAST + [LIVE, tail])
                state = self.observe(path)
                self.assertEqual(state[:5], ("ready", "stale", LIVE, "stale", None), (indexed, tail))
                self.assertEqual(state[5], stamp(BASE), (indexed, tail))


if __name__ == "__main__":
    unittest.main()
