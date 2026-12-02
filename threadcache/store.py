from contextlib import contextmanager
from pathlib import Path
import sqlite3


SCHEMA = '''
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    settings TEXT NOT NULL,
    signature TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS commands (
    run_id TEXT NOT NULL REFERENCES runs(id),
    revision INTEGER NOT NULL,
    body TEXT NOT NULL,
    PRIMARY KEY (run_id, revision)
);
'''


class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.transaction(write=True) as db:
            for statement in SCHEMA.strip().split(';'):
                if statement.strip():
                    db.execute(statement)

    @contextmanager
    def transaction(self, write=False):
        db = sqlite3.connect(self.path, isolation_level=None, timeout=5)
        try:
            db.execute('PRAGMA foreign_keys = ON')
            db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()
