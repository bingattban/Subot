"""Automatically prepare the private OpenSubtitles index, without blocking polling."""
import logging
import os
import shutil
import tempfile
from pathlib import Path
from threading import Event, Lock, Thread
from time import monotonic

from opensubtitles_memory import SubtitleCorpus
from tools.build_opensubtitles import build, download

logger = logging.getLogger(__name__)


def configured_scan_limit():
    # Preserve the 30M default; allow a bounded explicit expansion without
    # modifying source code or making startup scan the corpus without limit.
    value = os.getenv('OPENSUBTITLES_MAX_ROWS', '30000000')
    if not value.isascii() or not value.isdecimal() or len(value) > 8:
        logger.warning('Invalid OpenSubtitles scan limit; using default')
        return 30_000_000
    count = int(value)
    if not 1_000_000 <= count <= 60_000_000:
        logger.warning('OpenSubtitles scan limit out of range; using default')
        return 30_000_000
    return count


def default_corpus_path():
    # /data is persistent only when the Space actually has a persistent mount.
    data = Path('/data')
    if data.is_dir() and os.path.ismount(data) and os.access(data, os.W_OK):
        return data / 'subot' / 'opensubtitles.sqlite3'
    return Path(__file__).resolve().parent / 'models' / 'opensubtitles.sqlite3'


class CorpusSetup:
    def __init__(self, path, enabled=True, automatic=True, retry_seconds=900,
                 max_attempts=3, reserve_bytes=2 * 1024**3,
                 max_rows=None, max_entries=500_000, upgrade_below=100_000):
        max_rows = configured_scan_limit() if max_rows is None else max_rows
        self.path = Path(path).resolve()
        self.enabled, self.automatic = enabled, automatic
        self.retry_seconds, self.max_attempts = retry_seconds, max_attempts
        self.reserve_bytes = reserve_bytes
        self.max_rows, self.max_entries = max_rows, max_entries
        self.upgrade_below = min(upgrade_below, max_entries)
        self._lock, self._stop = Lock(), Event()
        self._thread = None
        self._stage_started = None
        self._last_guard = None
        self._status = {'state': 'disabled' if not enabled else 'waiting', 'attempt': 0,
                        'max_rows': max_rows, 'max_entries': max_entries}

    def _update(self, **values):
        with self._lock:
            self._status.update(values)

    def status(self):
        with self._lock:
            result = dict(self._status)
            if result.get('state') in ('downloading', 'indexing'):
                now = monotonic()
                if self._stage_started is not None:
                    result['stage_seconds'] = max(0, int(now - self._stage_started))
                if self._last_guard is not None:
                    result['guard_seconds_ago'] = max(0, int(now - self._last_guard))
            return result

    def _stage(self, name):
        with self._lock:
            self._status['stage'] = name
            self._stage_started = monotonic()
            self._last_guard = None

    def _existing(self):
        corpus = SubtitleCorpus(self.path)
        try:
            return corpus.revision != 'off'
        finally:
            corpus.close()

    def _existing_details(self):
        corpus = SubtitleCorpus(self.path)
        try:
            return corpus.revision, corpus.entries, corpus.scanned, corpus.eligible, corpus.voting
        finally:
            corpus.close()

    def start(self):
        with self._lock:
            if self._thread is not None or not self.enabled:
                return
            self._thread = Thread(target=self._run, name='opensubtitles-setup', daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()

    def _guard(self):
        if self._stop.is_set():
            raise InterruptedError('Corpus preparation stopped')
        if shutil.disk_usage(self.path.parent).free < self.reserve_bytes:
            raise OSError('Insufficient free disk space for corpus preparation')
        with self._lock:
            self._last_guard = monotonic()

    def _progress(self, lang, scanned, eligible):
        self._update(scanned=scanned, eligible=eligible)

    def _run(self):
        revision, existing, old_scanned, old_eligible, old_voting = self._existing_details()
        self._update(entries=existing, revision=revision, scanned=old_scanned, eligible=old_eligible,
                     voting=old_voting)
        if revision != 'off' and (not self.automatic or existing >= self.upgrade_below):
            self._update(state='ready', entries=existing, revision=revision)
            return
        if not self.automatic:
            self._update(state='manual')
            return
        for attempt in range(1, self.max_attempts + 1):
            if self._stop.is_set():
                break
            self._stage('download')
            self._update(state='downloading', attempt=attempt, scanned=0, eligible=0)
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self._guard()
                # A private scratch directory prevents deleting manually supplied archives.
                with tempfile.TemporaryDirectory(dir=self.path.parent, prefix='.corpus-auto-') as scratch:
                    archive = download('en', scratch, guard=self._guard)
                    self._update(state='indexing')
                    stats = build([('en', archive)], self.path, max_rows=self.max_rows,
                                  max_entries=self.max_entries, guard=self._guard,
                                  min_films=3, min_agreement=80, min_indexed=max(1, existing+1),
                                  progress=self._progress, expanded=True, phase=self._stage)
                revision, count, scanned, eligible, voting = self._existing_details()
                if revision == 'off' or count != stats['en']['indexed']:
                    raise ValueError('Published index count mismatch')
                self._update(state='ready', entries=count, revision=revision, scanned=scanned,
                             eligible=eligible, voting=voting, error_type=None, upgrade_failed=False)
                logger.info('OpenSubtitles index ready: %s English-Arabic entries', stats['en']['indexed'])
                return
            except Exception as exc:
                if self._stop.is_set():
                    break
                logger.warning('OpenSubtitles setup attempt %d failed: %s', attempt, type(exc).__name__)
                self._update(state='retry_wait' if attempt < self.max_attempts else 'unavailable',
                             error_type=type(exc).__name__)
                if attempt == self.max_attempts and existing:
                    self._update(state='ready', entries=existing, revision=revision,
                                 scanned=old_scanned, eligible=old_eligible, voting=old_voting, upgrade_failed=True)
                if attempt < self.max_attempts and self._stop.wait(self.retry_seconds):
                    break
        if self._stop.is_set():
            self._update(state='stopped')
