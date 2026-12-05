"""Read-only subtitle corpus lookup. No text rewriting or remote calls."""
import logging
import json
import sqlite3
import unicodedata
from collections import OrderedDict
from pathlib import Path
from threading import RLock

logger = logging.getLogger(__name__)
SCHEMA = 'subot-opensubtitles-1'
CANONICAL_POLICY = 'expanded-v2'
LOOKUP_CACHE_SIZE = 4096
VOTING_FIELDS = ('unique_sources','few_films','few_votes','agreement','qualified',
                 'capacity_excluded','ambiguous_sources')


def verified_voting(stats):
    """Accept only consistent numeric counts; old indexes lack this metadata."""
    values = stats.get('voting')
    if not isinstance(values,dict) or any(type(values.get(k)) is not int or values[k]<0 for k in VOTING_FIELDS):
        return None
    v = {k:values[k] for k in VOTING_FIELDS}
    if (v['unique_sources'] != v['few_films']+v['few_votes']+v['agreement']+v['qualified']
            or v['qualified'] != stats['indexed']+v['capacity_excluded']
            or v['ambiguous_sources']>v['unique_sources'] or v['unique_sources']>stats['eligible']):
        return None
    return v


def normalize_source(text):
    return ' '.join(str(text or '').split())


def canonical_source(text):
    # NFC only: do not merge casing, punctuation, accents or different words.
    return unicodedata.normalize('NFC', normalize_source(text))


class SubtitleCorpus:
    def __init__(self, path=None):
        self._lock = RLock()
        self._db = None
        self._cache = OrderedDict()
        self._canonical = False
        self.revision = 'off'
        self.hits = 0
        self.entries = 0
        self.scanned = None
        self.eligible = None
        self.voting = None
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
            # Actual rows are authoritative. Historical metadata is useful only
            # if its counts are internally consistent with the database.
            try:
                stats = json.loads(meta.get('statistics', '{}'))
                values = list(stats.values()) if isinstance(stats, dict) else []
                if values and all(isinstance(v, dict) and
                        all(type(v.get(k)) is int and v[k] >= 0 for k in ('scanned','eligible','indexed'))
                        and v['scanned'] >= v['eligible'] >= v['indexed'] for v in values):
                    if sum(v['indexed'] for v in values) == self.entries:
                        self.scanned = sum(v['scanned'] for v in values)
                        self.eligible = sum(v['eligible'] for v in values)
                        voting = [verified_voting(v) for v in values]
                        if all(v is not None for v in voting):
                            self.voting = {k:sum(v[k] for v in voting) for k in VOTING_FIELDS}
            except (ValueError, TypeError, RecursionError):
                pass
            self._canonical = meta.get('policy') == CANONICAL_POLICY
            self.revision = meta['revision']
        except (OSError, sqlite3.Error, ValueError):
            logger.warning('OpenSubtitles index unavailable; using normal translation')
            self.close()

    def lookup(self, text, source_lang):
        with self._lock:
            if self._db is None:
                return None
            source = canonical_source(text) if self._canonical else normalize_source(text)
            if not source or len(source) > 500:
                return None
            key = (source_lang, source)
            if key in self._cache:
                value = self._cache[key]
                self._cache.move_to_end(key)
            else:
                try:
                    row = self._db.execute('SELECT target FROM phrases WHERE source_lang=? AND source=?',
                                           key).fetchone()
                except sqlite3.Error:
                    logger.warning('OpenSubtitles lookup failed; using normal translation')
                    self.close()
                    return None
                value = row[0] if row and row[0] else None
                self._cache[key] = value
                if len(self._cache) > LOOKUP_CACHE_SIZE:
                    self._cache.popitem(last=False)
            if value is not None:
                self.hits += 1
            return value

    def close(self):
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None
            self._cache.clear()
            self._canonical = False
            self.revision = 'off'
            self.entries = 0
            self.scanned = self.eligible = None
            self.voting = None
