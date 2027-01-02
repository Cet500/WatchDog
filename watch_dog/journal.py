from datetime import timedelta, timezone
from pathlib import Path
import sqlite3
from .config import check_period, freshness_limit
from .model import stamp, parse_stamp
from .storage import connect_database
from .versions import COMPONENTS


class JournalError(RuntimeError):
    pass


SCHEMA_VERSION = COMPONENTS['core']['storage_schema']
READABLE_SCHEMAS = {'1', '2', '3', '4', '5'}
DURATION_COLUMNS = (
    'duration_min_ms', 'duration_max_ms', 'duration_sum_ms', 'duration_min_at', 'duration_max_at',
)
GAP_COLUMNS = ('max_gap_ms', 'clock_reversed', 'schedule_interval_seconds')
COLUMN_TYPES = {
    'duration_min_ms': 'INTEGER', 'duration_max_ms': 'INTEGER', 'duration_sum_ms': 'INTEGER',
    'duration_min_at': 'TEXT', 'duration_max_at': 'TEXT',
    'max_gap_ms': 'INTEGER', 'clock_reversed': 'INTEGER', 'schedule_interval_seconds': 'REAL',
    'observed_at': 'TEXT',
}
VIEWS = '''
DROP VIEW IF EXISTS wd_latest_v1;
DROP VIEW IF EXISTS wd_intervals_v1;
CREATE VIEW wd_intervals_v1 AS SELECT * FROM intervals;
CREATE VIEW wd_latest_v1 AS SELECT i.* FROM intervals i WHERE id=(
 SELECT MAX(j.id) FROM intervals j WHERE j.check_id=i.check_id AND j.definition_id=i.definition_id);
'''
ACTIVE_TABLE_SQL = (
    'CREATE TABLE active_checks('
    'check_id TEXT PRIMARY KEY, definition_id TEXT NOT NULL, '
    'after_id INTEGER NOT NULL DEFAULT 0)'
)
ACTIVE_VIEW_SQL = (
    'CREATE VIEW wd_active_latest_v1 AS SELECT i.* FROM active_checks a '
    'JOIN intervals i ON i.id=('
    'SELECT MAX(j.id) FROM intervals j WHERE j.check_id=a.check_id '
    'AND j.definition_id=a.definition_id AND j.id>a.after_id)'
)
# Old Core writes intervals and leaves active_checks unchanged. A later foreign
# non-legacy row must hide the previous current result until a new probe.
ACTIVE_TRIGGER_NAME = 'wd_active_foreign_row'
ACTIVE_TRIGGER_SQL = (
    'CREATE TRIGGER wd_active_foreign_row AFTER INSERT ON intervals '
    'WHEN EXISTS ('
    'SELECT 1 FROM active_checks a WHERE a.check_id=NEW.check_id '
    'AND a.definition_id<>NEW.definition_id '
    "AND NEW.definition_id NOT GLOB 'legacy:*' "
    'AND EXISTS ('
    'SELECT 1 FROM intervals i WHERE i.check_id=a.check_id '
    'AND i.definition_id=a.definition_id AND i.id>a.after_id)) '
    'BEGIN '
    'UPDATE active_checks SET after_id=NEW.id '
    'WHERE check_id=NEW.check_id AND after_id<NEW.id; '
    'END'
)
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
 max_gap_ms INTEGER, clock_reversed INTEGER, schedule_interval_seconds REAL,
 observed_at TEXT);
CREATE INDEX check_definition ON intervals(check_id,definition_id,id);
CREATE TABLE imports(source_id TEXT NOT NULL, row_id INTEGER NOT NULL, digest TEXT NOT NULL, raw_json TEXT NOT NULL,
 PRIMARY KEY(source_id,row_id));
''' + VIEWS + ACTIVE_TABLE_SQL + ';\n' + ACTIVE_VIEW_SQL + ';\n'


class Journal:
    def __init__(self, config, *, publish_active=True):
        self.config = config
        self.conn = None
        self._active_bounds = {}
        config.journal_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            conn = connect_database(config.journal_path)
            self.conn = conn
            conn.row_factory = sqlite3.Row
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not tables:
                def create():
                    self._apply_script(conn, SCHEMA)
                    conn.execute(ACTIVE_TRIGGER_SQL)
                    conn.executemany('INSERT INTO metadata VALUES (?,?)', [('schema_version',SCHEMA_VERSION),('project_id',config.project_id)])
                self._in_transaction(conn, create)
            meta = dict(conn.execute('SELECT key,value FROM metadata'))
            if meta.get('project_id') != config.project_id or meta.get('schema_version') not in READABLE_SCHEMAS:
                raise JournalError('unsupported schema or project identity mismatch')
            if meta.get('schema_version') != SCHEMA_VERSION:
                self._migrate_schema(conn)
            conn.execute('PRAGMA journal_mode=WAL')
            self._ensure_active_objects(conn)
            if publish_active:
                self._publish_active_set(conn, 'active_registry' in meta)
            else:
                self._remember_active_set(conn)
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
        conn.execute('DROP VIEW IF EXISTS wd_active_latest_v1')
        conn.execute(f'CREATE TABLE intervals_next ({", ".join(defs)})')
        conn.execute(f'INSERT INTO intervals_next ({quoted}) SELECT {quoted} FROM intervals')
        conn.execute('DROP TABLE intervals')
        conn.execute('ALTER TABLE intervals_next RENAME TO intervals')
        conn.execute('CREATE INDEX check_definition ON intervals(check_id,definition_id,id)')

    def _active_object_names(self, conn):
        return {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE name IN "
                "('active_checks','wd_active_latest_v1','wd_active_foreign_row')"
            )
        }

    def _ensure_active_objects(self, conn):
        # Schema 5 readers name the fields they need. The extra clock is
        # nullable and old rows stay untouched. Each view selects intervals.*.
        needs_clock = not any(
            row[1] == 'observed_at' for row in conn.execute('PRAGMA table_info(intervals)')
        )
        expected = {'active_checks', 'wd_active_latest_v1', ACTIVE_TRIGGER_NAME}
        if not needs_clock and self._active_object_names(conn) == expected:
            return

        def ensure():
            if needs_clock:
                conn.execute('ALTER TABLE intervals ADD COLUMN observed_at TEXT')
            present = self._active_object_names(conn)
            if 'active_checks' not in present:
                conn.execute(ACTIVE_TABLE_SQL)
            if 'wd_active_latest_v1' not in present:
                conn.execute(ACTIVE_VIEW_SQL)
            if ACTIVE_TRIGGER_NAME not in present:
                # A writer could have used a different definition while the
                # guard was absent. Only a new observation can re-establish it.
                if 'active_checks' in present:
                    conn.execute(
                        'UPDATE active_checks SET after_id=MAX(after_id, ?)',
                        (self._interval_ceiling(conn),),
                    )
                conn.execute(ACTIVE_TRIGGER_SQL)

        self._in_transaction(conn, ensure)

    def _bounds_from_rows(self, rows):
        return {
            row['check_id']: (row['definition_id'], int(row['after_id']))
            for row in rows
        }

    def _remember_active_set(self, conn):
        self._active_bounds = self._bounds_from_rows(
            conn.execute('SELECT check_id, definition_id, after_id FROM active_checks')
        )

    def _interval_ceiling(self, conn):
        value = conn.execute('SELECT MAX(id) FROM intervals').fetchone()[0]
        return 0 if value is None else int(value)

    def _publish_active_set(self, conn, marked):
        # The collector config is the source of the active set. Unchanged pairs are not rewritten.
        # On the first upgrade a matching last definition can keep its history.
        # A returning definition must wait for a new probe, even if B wrote nothing.
        wanted = {spec.id: spec.definition_id for spec in self.config.checks}
        current_rows = list(conn.execute('SELECT check_id, definition_id, after_id FROM active_checks'))
        current = {row['check_id']: row['definition_id'] for row in current_rows}
        if current == wanted and marked:
            self._active_bounds = self._bounds_from_rows(current_rows)
            return
        first_publish = not current_rows and not marked

        def publish():
            ceiling = self._interval_ceiling(conn)
            for check_id, definition_id in wanted.items():
                previous = current.get(check_id)
                if previous == definition_id:
                    continue
                after_id = ceiling
                if first_publish:
                    last = self._last_row(check_id)
                    if last is not None and last['definition_id'].startswith('legacy:'):
                        last = conn.execute(
                            "SELECT definition_id FROM intervals WHERE check_id=? "
                            "AND definition_id NOT GLOB 'legacy:*' ORDER BY id DESC LIMIT 1",
                            (check_id,),
                        ).fetchone()
                    if last is None or last['definition_id'] == definition_id:
                        after_id = 0
                if previous is None:
                    conn.execute(
                        'INSERT INTO active_checks(check_id, definition_id, after_id) VALUES (?,?,?)',
                        (check_id, definition_id, after_id),
                    )
                else:
                    conn.execute(
                        'UPDATE active_checks SET definition_id=?, after_id=? WHERE check_id=?',
                        (definition_id, after_id, check_id),
                    )
            for check_id in current:
                if check_id not in wanted:
                    conn.execute('DELETE FROM active_checks WHERE check_id=?', (check_id,))
            # Even an explicitly empty collector set is a publication. An
            # import never comes through this path and cannot clear that set.
            if not marked:
                conn.execute(
                    "INSERT OR REPLACE INTO metadata(key, value) VALUES ('active_registry', '1')"
                )

        self._in_transaction(conn, publish)
        self._remember_active_set(conn)

    def _merge_window(self, row, moment):
        # Parse each endpoint once, also for offset timestamps from older files.
        # Leave malformed or reversed rows intact. Their distance to the new
        # sample cannot be reported as a trusted gap.
        if row is None:
            return False, None
        try:
            first = parse_stamp(row['first_checked_at'])
            last = parse_stamp(row['last_checked_at'])
        except (TypeError, ValueError, OverflowError, OSError, AttributeError):
            return False, None
        if first > last:
            return False, None
        same_window = first.date() == last.date() == moment.date()
        if self.config.split_utc_hour:
            same_window = same_window and first.hour == last.hour == moment.hour
        return same_window, moment - last

    def _gap_facts(self, row, delta, merge):
        # A forward clock jump looks like a stall. A backwards step gets its
        # own flag instead of a negative or fabricated gap.
        if delta is None:
            return None, None
        if delta.days < 0:
            return None, 1
        spacing = delta // timedelta(milliseconds=1)
        if not merge:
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

    def _last_row(self, check_id):
        # Last row is max(id) across definitions. Recent rowids are tried first so a
        # frequent check avoids scanning its history. A miss still uses max(id).
        return self.conn.execute(
            'SELECT * FROM intervals WHERE check_id=? AND id=COALESCE('
            '(SELECT MAX(id) FROM intervals NOT INDEXED WHERE rowid>(SELECT COALESCE(MAX(rowid),0)-64 FROM intervals) AND check_id=?),'
            '(SELECT MAX(id) FROM intervals WHERE check_id=?))',
            (check_id, check_id, check_id)).fetchone()

    def last_detail(self, check_id):
        row = self._last_row(check_id)
        if row is None:
            return None
        return row['detail']

    def record(self, spec, result, at, duration_ms, *, commit=True):
        value = stamp(at)
        try:
            row = self._last_row(spec.id)
            period = check_period(self.config, spec)
            same_window, delta = self._merge_window(row, at.astimezone(timezone.utc))
            bound = self._active_bounds.get(spec.id)
            merge = (
                same_window
                and row['definition_id'] == spec.definition_id
                and row['status'] == result.status
                and row['reason_code'] == result.reason_code
                and 0 <= delta.total_seconds() <= freshness_limit(self.config, spec)
                and (bound is None or bound[0] != spec.definition_id or row['id'] > bound[1])
            )
            facts = self._duration_facts(row if merge else None, duration_ms, value)
            gap, clock = self._gap_facts(row, delta, merge)
            measured = 0 if result.status == 'disabled' else 1
            observed = getattr(result, 'observed_at', None)
            if merge:
                self.conn.execute('''UPDATE intervals SET last_checked_at=?,samples_count=samples_count+?,detail=?,duration_ms=?,
                    duration_min_ms=?,duration_min_at=?,duration_max_ms=?,duration_max_at=?,duration_sum_ms=?,
                    max_gap_ms=?,clock_reversed=?,observed_at=? WHERE id=?''',
                    (value, measured, result.detail, duration_ms, *facts, gap, clock, observed, row['id']))
                ident = row['id']
            else:
                cur = self.conn.execute('''INSERT INTO intervals(check_id,definition_id,status,reason_code,detail,
                    first_checked_at,last_checked_at,samples_count,duration_ms,duration_min_ms,duration_min_at,
                    duration_max_ms,duration_max_at,duration_sum_ms,max_gap_ms,clock_reversed,schedule_interval_seconds,
                    observed_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                    (spec.id, spec.definition_id, result.status, result.reason_code, result.detail, value, value,
                     measured, duration_ms, *facts, gap, clock, period, observed))
                ident = cur.lastrowid
            if commit:
                self.conn.commit()
            return ident
        except sqlite3.Error:
            self.conn.rollback()
            raise JournalError('cannot write journal') from None
