from datetime import timedelta
from pathlib import Path
import sqlite3
from .config import check_period, freshness_limit
from .model import stamp, parse_stamp
from .storage import connect_database


class JournalError(RuntimeError):
    pass


SCHEMA_VERSION = '5'
READABLE_SCHEMAS = {'1', '2', '3', '4', '5'}
DURATION_COLUMNS = (
    'duration_min_ms', 'duration_max_ms', 'duration_sum_ms', 'duration_min_at', 'duration_max_at',
)
GAP_COLUMNS = ('max_gap_ms', 'clock_reversed', 'schedule_interval_seconds')
COLUMN_TYPES = {
    'duration_min_ms': 'INTEGER', 'duration_max_ms': 'INTEGER', 'duration_sum_ms': 'INTEGER',
    'duration_min_at': 'TEXT', 'duration_max_at': 'TEXT',
    'max_gap_ms': 'INTEGER', 'clock_reversed': 'INTEGER', 'schedule_interval_seconds': 'REAL',
}
VIEWS = '''
DROP VIEW IF EXISTS wd_latest_v1;
DROP VIEW IF EXISTS wd_intervals_v1;
CREATE VIEW wd_intervals_v1 AS SELECT * FROM intervals;
CREATE VIEW wd_latest_v1 AS SELECT i.* FROM intervals i WHERE id=(
 SELECT MAX(j.id) FROM intervals j WHERE j.check_id=i.check_id AND j.definition_id=i.definition_id);
'''
def sql_statements(script):
    return [part.strip() for part in script.split(';') if part.strip()]


SCHEMA = '''
CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE intervals(
 id INTEGER PRIMARY KEY, check_id TEXT NOT NULL, definition_id TEXT NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('ok','warn','fail','disabled','unknown')),
 reason_code TEXT NOT NULL, detail TEXT NOT NULL,
 first_checked_at TEXT NOT NULL, last_checked_at TEXT NOT NULL,
 samples_count INTEGER NOT NULL, duration_ms INTEGER,
 duration_min_ms INTEGER, duration_max_ms INTEGER, duration_sum_ms INTEGER,
 duration_min_at TEXT, duration_max_at TEXT,
 max_gap_ms INTEGER, clock_reversed INTEGER, schedule_interval_seconds REAL);
CREATE INDEX check_definition ON intervals(check_id,definition_id,id);
CREATE TABLE imports(source_id TEXT NOT NULL, row_id INTEGER NOT NULL, digest TEXT NOT NULL, raw_json TEXT NOT NULL,
 PRIMARY KEY(source_id,row_id));
''' + VIEWS


class Journal:
    def __init__(self, config):
        self.config = config
        self.conn = None
        config.journal_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            conn = connect_database(config.journal_path)
            self.conn = conn
            conn.row_factory = sqlite3.Row
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not tables:
                def create():
                    self._apply_script(conn, SCHEMA)
                    conn.executemany('INSERT INTO metadata VALUES (?,?)', [('schema_version',SCHEMA_VERSION),('project_id',config.project_id)])
                self._in_transaction(conn, create)
            meta = dict(conn.execute('SELECT key,value FROM metadata'))
            if meta.get('project_id') != config.project_id or meta.get('schema_version') not in READABLE_SCHEMAS:
                raise JournalError('unsupported schema or project identity mismatch')
            if meta.get('schema_version') != SCHEMA_VERSION:
                self._migrate_schema(conn)
            conn.execute('PRAGMA journal_mode=WAL')
        except (sqlite3.Error, OSError, JournalError):
            self.close()
            raise JournalError('cannot open journal: invalid schema, identity, or storage') from None

    def close(self):
        if self.conn is not None:
            self.conn.close()
            self.conn = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def _apply_script(self, conn, script):
        for statement in sql_statements(script):
            conn.execute(statement)

    def _in_transaction(self, conn, work):
        # isolation_level None makes BEGIN/COMMIT the only transaction boundaries.
        # executescript is not used: it commits before the rest of the migration.
        previous = conn.isolation_level
        try:
            conn.commit()
        except sqlite3.Error:
            pass
        conn.isolation_level = None
        try:
            conn.execute('BEGIN IMMEDIATE')
            try:
                work()
                conn.execute('COMMIT')
            except BaseException:
                try:
                    conn.execute('ROLLBACK')
                except sqlite3.Error:
                    pass
                raise
        finally:
            conn.isolation_level = previous

    def _migrate_schema(self, conn):
        # Missing facts stay NULL. Older duration_ms/samples_count are not rewritten
        # into minima, sums, or gaps the previous schema did not record.
        existing = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'intervals_next' in existing:
            raise JournalError('incomplete schema migration')
        def migrate():
            present = {row[1] for row in conn.execute('PRAGMA table_info(intervals)')}
            for column, kind in COLUMN_TYPES.items():
                if column not in present:
                    conn.execute(f'ALTER TABLE intervals ADD COLUMN {column} {kind}')
            self._ensure_status_values(conn)
            self._apply_script(conn, VIEWS)
            conn.execute('CREATE INDEX IF NOT EXISTS check_definition ON intervals(check_id,definition_id,id)')
            conn.execute("UPDATE metadata SET value=? WHERE key='schema_version'", (SCHEMA_VERSION,))
        self._in_transaction(conn, migrate)

    def _ensure_status_values(self, conn):
        ddl = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='intervals'").fetchone()[0]
        if all(token in ddl for token in ("'disabled'", "'unknown'")):
            return
        defs = []
        names = []
        for row in conn.execute('PRAGMA table_info(intervals)'):
            name, declared, required, primary = row[1], row[2], row[3], row[5]
            names.append(name)
            if name == 'status':
                defs.append("status TEXT NOT NULL CHECK(status IN ('ok','warn','fail','disabled','unknown'))")
            elif primary:
                defs.append(f'{name} INTEGER PRIMARY KEY')
            else:
                piece = f'{name} {declared or "TEXT"}'
                if required:
                    piece += ' NOT NULL'
                defs.append(piece)
        quoted = ','.join(names)
        conn.execute('DROP VIEW IF EXISTS wd_latest_v1')
        conn.execute('DROP VIEW IF EXISTS wd_intervals_v1')
        conn.execute(f'CREATE TABLE intervals_next ({", ".join(defs)})')
        conn.execute(f'INSERT INTO intervals_next ({quoted}) SELECT {quoted} FROM intervals')
        conn.execute('DROP TABLE intervals')
        conn.execute('ALTER TABLE intervals_next RENAME TO intervals')
        conn.execute('CREATE INDEX check_definition ON intervals(check_id,definition_id,id)')

    def _spacing(self, previous, value):
        if previous is None:
            return None, None
        delta = parse_stamp(value) - parse_stamp(previous['last_checked_at'])
        if delta.total_seconds() < 0:
            return None, 1
        return delta // timedelta(milliseconds=1), 0

    def _gap_facts(self, row, value, merge):
        # max_gap_ms is observed spacing between stored timestamps, not a diagnosed
        # scheduler delay. A forward clock jump has the same shape as a stall.
        # A backwards step is recorded separately and is not turned into a gap.
        spacing, reversed_step = self._spacing(row, value)
        if not merge:
            if reversed_step is None:
                return None, None
            if reversed_step:
                return None, 1
            return spacing, 0
        if row['samples_count'] > 1 and row['max_gap_ms'] is None:
            return None, row['clock_reversed']
        current = row['max_gap_ms']
        maximum = spacing if current is None else max(current, spacing)
        clock = 0 if row['clock_reversed'] is None else row['clock_reversed']
        return maximum, clock

    def _duration_facts(self, row, duration_ms, at):
        if duration_ms is None or (row is not None and row['duration_sum_ms'] is None):
            return None, None, None, None, None
        if row is None:
            return duration_ms, at, duration_ms, at, duration_ms
        minimum, minimum_at = row['duration_min_ms'], row['duration_min_at']
        maximum, maximum_at = row['duration_max_ms'], row['duration_max_at']
        if duration_ms < minimum:
            minimum, minimum_at = duration_ms, at
        if duration_ms > maximum:
            maximum, maximum_at = duration_ms, at
        return minimum, minimum_at, maximum, maximum_at, row['duration_sum_ms'] + duration_ms

    def last_detail(self, check_id):
        row = self.conn.execute(
            'SELECT detail FROM intervals WHERE check_id=? ORDER BY id DESC LIMIT 1',
            (check_id,)).fetchone()
        if row is None:
            return None
        return row['detail']

    def record(self, spec, result, at, duration_ms, *, commit=True):
        value = stamp(at)
        try:
            row = self.conn.execute('SELECT * FROM intervals WHERE check_id=? ORDER BY id DESC LIMIT 1', (spec.id,)).fetchone()
            merge = False
            period = check_period(self.config, spec)
            if row:
                elapsed = (parse_stamp(value)-parse_stamp(row['last_checked_at'])).total_seconds()
                merge = (row['definition_id']==spec.definition_id and row['status']==result.status and row['reason_code']==result.reason_code
                         and row['last_checked_at'][:10]==value[:10] and 0 <= elapsed <= freshness_limit(self.config, spec))
            facts = self._duration_facts(row if merge else None, duration_ms, value)
            gap, clock = self._gap_facts(row, value, merge)
            measured = 0 if result.status == 'disabled' else 1
            if merge:
                self.conn.execute('''UPDATE intervals SET last_checked_at=?,samples_count=samples_count+?,detail=?,duration_ms=?,
                    duration_min_ms=?,duration_min_at=?,duration_max_ms=?,duration_max_at=?,duration_sum_ms=?,
                    max_gap_ms=?,clock_reversed=? WHERE id=?''',
                    (value, measured, result.detail, duration_ms, *facts, gap, clock, row['id']))
                ident = row['id']
            else:
                cur = self.conn.execute('''INSERT INTO intervals(check_id,definition_id,status,reason_code,detail,
                    first_checked_at,last_checked_at,samples_count,duration_ms,duration_min_ms,duration_min_at,
                    duration_max_ms,duration_max_at,duration_sum_ms,max_gap_ms,clock_reversed,schedule_interval_seconds)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                    (spec.id, spec.definition_id, result.status, result.reason_code, result.detail, value, value,
                     measured, duration_ms, *facts, gap, clock, period))
                ident = cur.lastrowid
            if commit:
                self.conn.commit()
            return ident
        except sqlite3.Error:
            self.conn.rollback()
            raise JournalError('cannot write journal') from None
