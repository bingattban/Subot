"""Read-only subtitle corpus lookup. No text rewriting or remote calls."""
import logging
import sqlite3
from pathlib import Path
from threading import RLock

logger = logging.getLogger(__name__)
SCHEMA = 'subot-opensubtitles-1'


def normalize_source(text):
    return ' '.join(str(text or '').split())


class SubtitleCorpus:
    def __init__(self, path=None):
        self._lock = RLock()
        self._db = None
        self.revision = 'off'
        self.hits = 0
        self.entries = 0
        if not path:
            return
        try:
            path = Path(path).resolve()
            if not path.is_file():
                return
            self._db = sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True,
                                       check_same_thread=False)
            self._db.execute('PRAGMA trusted_schema=OFF')
            meta = dict(self._db.execute('SELECT key,value FROM metadata'))
            if meta.get('schema') != SCHEMA or not meta.get('revision'):
                raise ValueError('unsupported corpus schema')
            if not self._db.execute('SELECT source_lang,source,target FROM phrases LIMIT 1').fetchone():
                raise ValueError('empty corpus index')
            self.entries = self._db.execute('SELECT COUNT(*) FROM phrases').fetchone()[0]
            self.revision = meta['revision']
        except (OSError, sqlite3.Error, ValueError):
            logger.warning('OpenSubtitles index unavailable; using normal translation')
            self.close()

    def lookup(self, text, source_lang):
        with self._lock:
            if self._db is None:
                return None
            try:
                row = self._db.execute('SELECT target FROM phrases WHERE source_lang=? AND source=?',
                                       (source_lang, normalize_source(text))).fetchone()
                if row and row[0]:
                    self.hits += 1
                    return row[0]
                return None
            except sqlite3.Error:
                logger.warning('OpenSubtitles lookup failed; using normal translation')
                self.close()
                return None

    def close(self):
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None
            self.revision = 'off'
            self.entries = 0
