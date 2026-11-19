"""SQLite connection setup with one narrowly scoped Windows WAL workaround."""
import os
from pathlib import Path
import sqlite3
import time


def connect_database(path,*,readonly=False,check_same_thread=True):
    # SQLite Windows VFS can briefly report IOERR_TRUNCATE after a process exits
    # while the OS is still unmapping -shm. Do not retry other IO/corruption errors.
    # https://sqlite.org/forum/info/ba7afbd0e81501118563617430fe06d0aca052e55ece2b0d457f8e16fcf85bba
    deadline=time.monotonic()+2
    while True:
        conn=None
        try:
            target=Path(path).resolve().as_uri()+'?mode=ro' if readonly else str(path)
            conn=sqlite3.connect(target,uri=readonly,timeout=2,check_same_thread=check_same_thread)
            conn.row_factory=sqlite3.Row
            if readonly: conn.execute('PRAGMA query_only=ON')
            # Acquire WAL/DMS state now, before returning a usable connection.
            conn.execute('SELECT name FROM sqlite_master LIMIT 1').fetchall()
            return conn
        except sqlite3.Error as exc:
            if conn is not None: conn.close()
            if os.name!='nt' or getattr(exc,'sqlite_errorcode',None)!=sqlite3.SQLITE_IOERR_TRUNCATE or time.monotonic()>=deadline:
                raise
            time.sleep(.05)
