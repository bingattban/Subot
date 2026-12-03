"""Prepare the official model in a separate process; publish only a tested model."""
import logging
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from threading import Event, Lock, Thread
from opus_engine import OpusEngine

logger = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parent
# Serialize expensive model conversions on the small hosting CPU/RAM.
CONVERSION_LOCK = Lock()


def default_opus_path():
    local = ROOT / 'models' / 'opus-mt-en-ar'
    if local.exists():
        return local
    data = Path('/data')
    if data.is_dir() and os.path.ismount(data) and os.access(data, os.W_OK):
        return data / 'subot' / 'opus-mt-en-ar'
    return local


class OpusSetup:
    scratch_prefix = ".opus-auto-"
    def __init__(self, path, *, enabled=True, automatic=True, threads=2,
                 retry_seconds=900, max_attempts=3, reserve_bytes=2 * 1024**3):
        self.path = Path(path).resolve()
        self.enabled, self.automatic = enabled, automatic
        self.threads = threads
        self.retry_seconds, self.max_attempts = retry_seconds, max_attempts
        self.reserve_bytes = reserve_bytes
        self._lock, self._stop = Lock(), Event()
        self._thread = None
        self._status = {'state': 'waiting' if enabled else 'disabled', 'attempt': 0}
        self._candidate = None

    def _update(self, **values):
        with self._lock:
            self._status.update(values)

    def status(self):
        with self._lock:
            return dict(self._status)

    def candidate(self):
        with self._lock:
            return self._candidate

    def start(self):
        with self._lock:
            if self._thread is not None or not self.enabled:
                return
            self._thread = Thread(target=self._run, name='opus-setup', daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()

    def _guard(self):
        if self._stop.is_set():
            raise InterruptedError('Model preparation stopped')
        if shutil.disk_usage(self.path.parent).free < self.reserve_bytes:
            raise OSError('Insufficient free disk space for model preparation')

    def _engine(self, path):
        return OpusEngine(path, threads=self.threads)

    def _script(self):
        return ROOT / "tools" / "prepare_opus_model.py"

    def _prepare(self, output, scratch):
        # Do not expose Telegram/HF credentials to the conversion subprocess.
        keys = ('PATH', 'HOME', 'LANG', 'LC_ALL', 'SYSTEMROOT', 'WINDIR', 'LD_LIBRARY_PATH',
                'SSL_CERT_FILE', 'SSL_CERT_DIR', 'REQUESTS_CA_BUNDLE', 'HTTPS_PROXY', 'HTTP_PROXY', 'NO_PROXY')
        env = {k: os.environ[k] for k in keys if k in os.environ}
        env.update(HF_HUB_DISABLE_IMPLICIT_TOKEN='1', HF_HOME=str(scratch / 'hf'),
                   TMPDIR=str(scratch), OMP_NUM_THREADS='1', MKL_NUM_THREADS='1',
                   OPENBLAS_NUM_THREADS='1', TOKENIZERS_PARALLELISM='false', CUDA_VISIBLE_DEVICES='')
        command = [sys.executable, str(self._script()), '--output', str(output)]
        if os.name == 'posix' and shutil.which('nice'):
            command = ['nice', '-n', '10', *command]
        with subprocess.Popen(command, env=env, cwd=ROOT) as proc:
            try:
                while proc.poll() is None:
                    self._guard()
                    self._stop.wait(0.5)
                if proc.returncode:
                    raise RuntimeError('Model conversion failed')
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()

    def _ready(self, engine):
        with self._lock:
            self._candidate = engine
            self._status.update(state='ready', error_type=None)

    def _run(self):
        if not self.enabled:
            return
        if self._stop.is_set():
            self._update(state='stopped'); return
        existing = self._engine(self.path)
        if existing.supports('en'):
            self._ready(existing); return
        if self.path.exists():
            # Never destroy a manually supplied incomplete directory.
            self._update(state='unavailable', error_type='InvalidExistingModel'); return
        if not self.automatic:
            self._update(state='manual'); return
        for attempt in range(1, self.max_attempts + 1):
            if self._stop.is_set():
                break
            self._update(state='preparing', attempt=attempt)
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self._guard()
                with tempfile.TemporaryDirectory(prefix=self.scratch_prefix, dir=self.path.parent) as tmp:
                    scratch = Path(tmp)
                    stage = scratch / 'prepared'
                    while not CONVERSION_LOCK.acquire(timeout=0.5):
                        self._guard()
                    try:
                        self._guard()
                        self._prepare(stage, scratch)
                    finally:
                        CONVERSION_LOCK.release()
                    self._guard()
                    engine = self._engine(stage)
                    if not engine.supports('en'):
                        raise ValueError('Prepared model is incomplete')
                    if self.path.exists():
                        raise FileExistsError('Model path appeared during preparation')
                    stage.rename(self.path)
                    # The validated model moved atomically on the same filesystem.
                    engine.directory = self.path
                self._ready(engine)
                return
            except Exception as exc:
                if self._stop.is_set():
                    break
                logger.warning('OPUS setup attempt %d failed: %s', attempt, type(exc).__name__)
                self._update(state='retry_wait' if attempt < self.max_attempts else 'unavailable', error_type=type(exc).__name__)
                if attempt < self.max_attempts and self._stop.wait(self.retry_seconds):
                    break
        if self._stop.is_set():
            self._update(state='stopped')
