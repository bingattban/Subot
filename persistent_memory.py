"""Private local exact-match cache. SQLite failures never block translation."""
import hashlib
import logging
import os
import sqlite3
import time
from pathlib import Path
from threading import RLock

logger = logging.getLogger(__name__)


class PersistentMemory:
    def __init__(self, path, namespace, max_entries=100_000):
        self._lock = RLock()
        self._conn = None
        self._namespace = str(namespace)
        self._limit = max(1, int(max_entries))
        self._writes = 0
        if not path:
            return
        try:
            path = Path(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
            os.close(fd)
            self._conn = sqlite3.connect(str(path), timeout=1, check_same_thread=False)
            with self._conn:
                self._conn.execute('PRAGMA journal_mode=WAL')
                self._conn.execute('PRAGMA synchronous=NORMAL')
                self._conn.execute('''CREATE TABLE IF NOT EXISTS translations (
                    key TEXT PRIMARY KEY, translated TEXT NOT NULL, created REAL NOT NULL
                )''')
                self._conn.execute('CREATE INDEX IF NOT EXISTS translations_age ON translations(created, key)')
                self._prune()
        except (OSError, sqlite3.Error):
            self._disable()

    def _disable(self):
        logger.warning('Persistent translation cache unavailable; continuing with RAM only')
        self.close()

    def switch_namespace(self, namespace):
        with self._lock:
            self._namespace = str(namespace)

    def _key(self, key):
        return hashlib.sha256((self._namespace + '\0' + key).encode('utf-8')).hexdigest()

    def _prune(self):
        # Keep the newest entries, including entries from older model namespaces.
        self._conn.execute('''DELETE FROM translations WHERE key IN (
            SELECT key FROM translations ORDER BY created DESC, key DESC LIMIT -1 OFFSET ?
        )''', (self._limit,))

    def get(self, key):
        with self._lock:
            if self._conn is None:
                return None
            try:
                row = self._conn.execute('SELECT translated FROM translations WHERE key=?', (self._key(key),)).fetchone()
                return row[0] if row else None
            except sqlite3.Error:
                self._disable()
                return None

    def set(self, key, value):
        self.set_many([(key, value)])

    def set_many(self, entries):
        """Persist an already validated translation batch in one transaction."""
        with self._lock:
            if self._conn is None:
                return
            try:
                now = time.time()
                rows = [(self._key(key), value, now) for key, value in entries]
                if not rows:
                    return
                with self._conn:
                    self._conn.executemany('''INSERT INTO translations(key, translated, created) VALUES (?,?,?)
                        ON CONFLICT(key) DO UPDATE SET translated=excluded.translated, created=excluded.created''', rows)
                    self._writes += len(rows)
                    # Avoid scanning a large database on every subtitle line.
                    if self._writes >= min(128, self._limit):
                        self._prune()
                        self._writes = 0
            except sqlite3.Error:
                self._disable()

    def maintain(self):
        with self._lock:
            if self._conn is not None:
                try:
                    with self._conn:
                        self._prune()
                    self._writes = 0
                except sqlite3.Error:
                    self._disable()

    def close(self):
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except sqlite3.Error:
                    pass
                finally:
                    self._conn = None
