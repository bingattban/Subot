"""Local durable checkpoints and delivery outbox. No automatic Telegram sends."""
import hashlib
import json
import logging
import os
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path
from threading import RLock
from long_video_delivery import valid_consent, part_checksum, PART_BYTES, MAX_PARTS, KINDS

log = logging.getLogger(__name__)
FORMATS = ('srt', 'vtt', 'txt')
TTL = 7 * 86400


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def default_path(temp_dir):
    data = Path('/data')
    root = data / 'subot' if data.is_dir() and os.path.ismount(data) and os.access(data, os.W_OK) else Path(temp_dir)
    return root / 'resume.sqlite3'


class ResumeStore:
    def __init__(self, path, ttl=TTL):
        self.path = Path(path) if path else None
        self.ttl = ttl
        self.lock = RLock()
        if self.path:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                # Create private file before sqlite opens it.
                fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
                os.close(fd)
                with self._db() as db:
                    db.execute('PRAGMA journal_mode=WAL')
                    db.execute('CREATE TABLE IF NOT EXISTS batches (key TEXT PRIMARY KEY, payload TEXT NOT NULL, checksum TEXT NOT NULL, touched REAL NOT NULL)')
                    db.execute('CREATE TABLE IF NOT EXISTS jobs (key TEXT PRIMARY KEY, owner TEXT NOT NULL, url TEXT NOT NULL, filename TEXT, caption TEXT, srt BLOB, vtt BLOB, txt BLOB, checksum TEXT, sent INTEGER NOT NULL DEFAULT 0, touched REAL NOT NULL)')
                    db.execute('CREATE INDEX IF NOT EXISTS jobs_owner ON jobs(owner,touched)')
                    db.execute('CREATE TABLE IF NOT EXISTS long_jobs (key TEXT PRIMARY KEY, owner TEXT NOT NULL, url TEXT NOT NULL, identity TEXT NOT NULL, seconds REAL NOT NULL, filename TEXT NOT NULL, total INTEGER NOT NULL DEFAULT 0, touched REAL NOT NULL)')
                    db.execute('CREATE INDEX IF NOT EXISTS long_jobs_owner ON long_jobs(owner,touched)')
                    db.execute('CREATE TABLE IF NOT EXISTS long_parts (job TEXT NOT NULL, part INTEGER NOT NULL, kind TEXT NOT NULL, payload BLOB NOT NULL, checksum TEXT NOT NULL, sent INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(job,part,kind))')
                self.purge()
            except (OSError, sqlite3.Error):
                log.warning('Resume store unavailable')
                self.path = None

    @contextmanager
    def _db(self):
        with self.lock, closing(sqlite3.connect(str(self.path), timeout=2)) as db:
            db.execute('PRAGMA synchronous=FULL')
            with db:
                yield db

    def _run(self, func, default=None):
        if not self.path:
            return default
        try:
            with self._db() as db:
                return func(db)
        except (OSError, sqlite3.Error, ValueError, TypeError):
            log.warning('Resume operation unavailable; continuing without it')
            return default

    def purge(self):
        cutoff = time.time() - self.ttl
        def action(db):
            db.execute('DELETE FROM batches WHERE touched < ?', (cutoff,))
            db.execute('DELETE FROM jobs WHERE touched < ?', (cutoff,))
            db.execute('DELETE FROM long_parts WHERE job IN (SELECT key FROM long_jobs WHERE touched < ?)',(cutoff,))
            db.execute('DELETE FROM long_jobs WHERE touched < ?',(cutoff,))
        self._run(action)

    def read_batch(self, key, count):
        def action(db):
            row = db.execute('SELECT payload,checksum FROM batches WHERE key=? AND touched>=?', (key,time.time()-self.ttl)).fetchone()
            if not row:
                return None
            values = json.loads(row[0])
            if (digest(values) != row[1] or not isinstance(values,list) or len(values)!=count
                    or any(not isinstance(x,str) or not x.strip() for x in values)):
                return None
            db.execute('UPDATE batches SET touched=? WHERE key=?',(time.time(),key))
            return values
        return self._run(action)

    def save_batch(self,key,values):
        if not values or any(not isinstance(x,str) or not x.strip() for x in values):
            return
        self._run(lambda db: db.execute('INSERT OR REPLACE INTO batches VALUES(?,?,?,?)',(key,json.dumps(values,ensure_ascii=False),digest(values),time.time())))

    @staticmethod
    def key(owner,url):
        return digest([owner,url])

    def begin(self,owner,url):
        key=self.key(owner,url)
        def action(db):
            db.execute('DELETE FROM jobs WHERE key=? AND touched<?',(key,time.time()-self.ttl))
            db.execute('INSERT INTO jobs(key,owner,url,touched) VALUES(?,?,?,?) ON CONFLICT(key) DO UPDATE SET touched=excluded.touched',(key,owner,url,time.time()))
            return key
        return self._run(action)

    def latest(self,owner):
        def action(db):
            row=db.execute('SELECT url FROM jobs WHERE owner=? AND touched>=? ORDER BY touched DESC LIMIT 1',(owner,time.time()-self.ttl)).fetchone()
            return row[0] if row else None
        return self._run(action)

    @staticmethod
    def _checksum(blobs):
        return digest([hashlib.sha256(b).hexdigest() for b in blobs])

    def save_outputs(self,key,files,filename,caption):
        if not key:
            return False
        try:
            blobs=[Path(files[f]).read_bytes() for f in FORMATS]
            if not all(blobs):
                return False
        except (OSError,KeyError):
            return False
        checksum = self._checksum(blobs)
        def action(db):
            row = db.execute('SELECT checksum,sent FROM jobs WHERE key=?',(key,)).fetchone()
            if row is None:
                return False
            # An existing delivery must not be replaced or reset after sending.
            # Matching bytes can safely retain the original outbox and mask.
            if row[1]:
                return row[0] == checksum
            cur=db.execute('UPDATE jobs SET filename=?,caption=?,srt=?,vtt=?,txt=?,checksum=?,sent=0,touched=? WHERE key=?', (filename,caption,*blobs,checksum,time.time(),key))
            return cur.rowcount == 1
        return self._run(action,False)

    def read_outputs(self,key):
        if not key:
            return None
        def action(db):
            row=db.execute('SELECT filename,caption,srt,vtt,txt,checksum,sent FROM jobs WHERE key=? AND touched>=?', (key,time.time()-self.ttl)).fetchone()
            if not row or not all(isinstance(b,bytes) and b for b in row[2:5]):
                return None
            if (self._checksum(row[2:5]) != row[5] or type(row[6]) is not int
                    or not 0<=row[6]<=7 or not isinstance(row[0],str) or not row[0]
                    or not isinstance(row[1],str)):
                return None
            return row[0],row[1],dict(zip(FORMATS,row[2:5])),row[6]
        return self._run(action)

    def mark_sent(self,key,kind):
        if not key or kind not in FORMATS:
            return False
        bit=1<<FORMATS.index(kind)
        def action(db):
            cur = db.execute('UPDATE jobs SET sent=sent | ?,touched=? WHERE key=? AND checksum IS NOT NULL AND sent BETWEEN 0 AND 7',
                             (bit,time.time(),key))
            return cur.rowcount == 1
        return self._run(action,False)

    def finish_delivery(self,key):
        """Only remove a durable outbox when all three sends were recorded."""
        if not key:
            return False
        def action(db):
            cur = db.execute('DELETE FROM jobs WHERE key=? AND sent=7 AND checksum IS NOT NULL',(key,))
            return cur.rowcount == 1
        return self._run(action,False)

    def finish(self,key):
        if key:
            self._run(lambda db: db.execute('DELETE FROM jobs WHERE key=?',(key,)))


    def begin_long(self, owner, url, identity, seconds, filename):
        if not owner or not isinstance(url,str) or not url or not valid_consent(identity,seconds) or not filename:
            return None
        key=digest(["confirmed-long-v1",owner,url,identity,float(seconds)])
        def action(db):
            now=time.time()
            old=db.execute('SELECT touched FROM long_jobs WHERE key=?',(key,)).fetchone()
            if old and old[0]<now-self.ttl:
                db.execute('DELETE FROM long_parts WHERE job=?',(key,))
                db.execute('DELETE FROM long_jobs WHERE key=?',(key,))
            db.execute('INSERT INTO long_jobs(key,owner,url,identity,seconds,filename,touched) VALUES(?,?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET touched=excluded.touched',
                       (key,owner,url,identity,seconds,filename,now))
            return key
        return self._run(action)

    def latest_long(self, owner):
        # Select the newest pending job across the two modes. Do not let
        # an older long consent silently override a more recent normal job.
        def action(db):
            row=db.execute('SELECT key,url,identity,seconds,filename,touched FROM long_jobs WHERE owner=? AND touched>=? ORDER BY touched DESC LIMIT 1',
                           (owner,time.time()-self.ttl)).fetchone()
            ordinary=db.execute('SELECT MAX(touched) FROM jobs WHERE owner=? AND touched>=?',(owner,time.time()-self.ttl)).fetchone()
            if not row or (ordinary and ordinary[0] is not None and ordinary[0]>row[5]):
                return None
            return row[:5] if valid_consent(row[2],row[3]) else None
        return self._run(action)

    def read_long(self, key, owner):
        def action(db):
            row=db.execute('SELECT url,identity,seconds,filename,total FROM long_jobs WHERE key=? AND owner=? AND touched>=?',
                           (key,owner,time.time()-self.ttl)).fetchone()
            if not row or not valid_consent(row[1],row[2]) or type(row[4]) is not int or not 0<=row[4]<=MAX_PARTS:
                return None
            db.execute('UPDATE long_jobs SET touched=? WHERE key=?',(time.time(),key))
            return row
        return self._run(action)

    def save_long_parts(self,key,owner,parts):
        if not isinstance(parts,(tuple,list)) or not parts or len(parts)%3 or len(parts)>MAX_PARTS*3:
            return False
        total=len(parts)//3
        rows=[]
        for index,(part,kind,blob) in enumerate(parts):
            if (part!=index//3+1 or kind!=KINDS[index%3] or not isinstance(blob,bytes)
                    or not 0<len(blob)<=PART_BYTES):
                return False
            rows.append((key,part,kind,blob,part_checksum(blob)))
        def action(db):
            job=db.execute('SELECT total FROM long_jobs WHERE key=? AND owner=? AND touched>=?',
                           (key,owner,time.time()-self.ttl)).fetchone()
            if not job or job[0]!=0:
                return False
            db.executemany('INSERT INTO long_parts(job,part,kind,payload,checksum) VALUES(?,?,?,?,?)',rows)
            db.execute('UPDATE long_jobs SET total=?,touched=? WHERE key=?',(total,time.time(),key))
            return True
        return self._run(action,False)

    def long_part(self,key,owner,part,kind):
        if kind not in KINDS or type(part) is not int or not 1<=part<=MAX_PARTS:
            return None
        def action(db):
            row=db.execute('SELECT p.payload,p.checksum,p.sent FROM long_parts p JOIN long_jobs j ON p.job=j.key WHERE j.key=? AND j.owner=? AND j.touched>=? AND p.part=? AND p.kind=? AND p.part<=j.total',
                           (key,owner,time.time()-self.ttl,part,kind)).fetchone()
            if not row or not isinstance(row[0],bytes) or not 0<len(row[0])<=PART_BYTES or part_checksum(row[0])!=row[1] or row[2] not in (0,1):
                return None
            return row[0],bool(row[2])
        return self._run(action)

    def mark_long_sent(self,key,owner,part,kind):
        def action(db):
            cur=db.execute('UPDATE long_parts SET sent=1 WHERE job=? AND part=? AND kind=? AND EXISTS(SELECT 1 FROM long_jobs WHERE key=? AND owner=? AND touched>=?)',
                           (key,part,kind,key,owner,time.time()-self.ttl))
            if cur.rowcount!=1:
                return False
            db.execute('UPDATE long_jobs SET touched=? WHERE key=?',(time.time(),key))
            return True
        return self._run(action,False)

    def finish_long(self,key,owner):
        def action(db):
            row=db.execute('SELECT total FROM long_jobs WHERE key=? AND owner=? AND touched>=?',(key,owner,time.time()-self.ttl)).fetchone()
            if not row or not 1<=row[0]<=MAX_PARTS:
                return False
            counts=db.execute('SELECT COUNT(*),SUM(sent) FROM long_parts WHERE job=?',(key,)).fetchone()
            if counts!=(row[0]*3,row[0]*3):
                return False
            db.execute('DELETE FROM long_parts WHERE job=?',(key,))
            db.execute('DELETE FROM long_jobs WHERE key=?',(key,))
            return True
        return self._run(action,False)
