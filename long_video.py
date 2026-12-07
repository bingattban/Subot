"""Explicitly confirmed long-video window foundation.

Operates only on a complete, local, normalized PCM source. No remote URL,
automatic duration exception, model invocation or Telegram delivery here.
The caller must establish source authorization and complete media download.
"""
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
import wave
from threading import RLock

from video_duration import MAX_VIDEO_SECONDS, VideoDurationError
from subtitle_quality import timing_parts

RATE = 16000
BYTES_PER_FRAME = 2
MAX_TOTAL_SECONDS = 24 * 3600
MAX_WINDOW_BYTES = 8 * 1024 * 1024
MAX_WINDOWS = 24
MAX_OUTPUT_BYTES = 48 * 1024 * 1024
DISK_RESERVE = 256 * 1024 * 1024
TTL = 7 * 86400
SCHEMA = 1


@dataclass(frozen=True)
class Window:
    start_frame: int
    frames: int

    @property
    def seconds(self):
        return self.frames / RATE

    @property
    def start_ms(self):
        return self.start_frame * 1000 // RATE

    @property
    def end_ms(self):
        return (self.frames * 1000 + RATE - 1) // RATE


@dataclass(frozen=True)
class WindowResult:
    """An empty result is valid only if the decoder explicitly found silence."""
    srt: str
    silent: bool = False
    cacheable: bool = True


def window_plan(total_frames, declared_seconds, *, confirmed=False, window_seconds=None):
    if confirmed is not True:
        raise VideoDurationError("يلزم تأكيد معالجة الفيديو الطويل صراحة.")
    if (type(declared_seconds) not in (int, float) or not math.isfinite(declared_seconds)
            or not MAX_VIDEO_SECONDS < declared_seconds <= MAX_TOTAL_SECONDS
            or type(total_frames) is not int
            or not MAX_VIDEO_SECONDS * RATE < total_frames <= MAX_TOTAL_SECONDS * RATE):
        raise VideoDurationError("مدة الفيديو الطويل غير مؤكدة أو تتجاوز حد الموارد.")
    if abs(total_frames / RATE - declared_seconds) > 2:
        raise VideoDurationError("مدة الصوت لا تطابق المدة المؤكدة للفيديو.")
    if window_seconds is None:
        window_seconds = MAX_VIDEO_SECONDS
    if type(window_seconds) is not int or not 1 <= window_seconds <= MAX_VIDEO_SECONDS:
        raise ValueError("Invalid window size")
    step = window_seconds * RATE
    if (total_frames + step - 1) // step > MAX_WINDOWS:
        raise VideoDurationError("عدد نوافذ المعالجة يتجاوز حد الموارد.")
    return tuple(Window(start, min(step, total_frames-start))
                 for start in range(0, total_frames, step))


def _timestamp(ms):
    hours, rest = divmod(ms, 3600000)
    minutes, rest = divmod(rest, 60000)
    seconds, milliseconds = divmod(rest, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{milliseconds:03d}"


def _cues(result, window):
    if not isinstance(result, WindowResult) or type(result.silent) is not bool or type(result.cacheable) is not bool or not isinstance(result.srt, str):
        raise ValueError("Invalid decoder result")
    if len(result.srt.encode("utf-8")) > MAX_WINDOW_BYTES:
        raise ValueError("Window subtitle output exceeds resource limit")
    content = result.srt.replace("\r\n", "\n").replace("\r", "\n").strip()
    if result.silent:
        if content:
            raise ValueError("Silent window contains subtitles")
        return []
    if not content:
        raise ValueError("Missing window output")
    cues = []
    last = -1
    for block in re.split(r"\n[ \t]*\n+", content):
        lines = block.split("\n")
        if len(lines) < 3 or not re.fullmatch(r"[0-9]+", lines[0].strip()):
            raise ValueError("Invalid window subtitle block")
        start, end = timing_parts(lines[1])
        text = "\n".join(lines[2:])
        if start < last or not 0 <= start < end <= window.end_ms or not text.strip():
            raise ValueError("Invalid window subtitle interval")
        cues.append((start + window.start_ms, end + window.start_ms, text))
        last = start
    return cues


def merge_windows(plan, results):
    plan, results = tuple(plan), tuple(results)
    if not plan or len(plan) > MAX_WINDOWS or len(plan) != len(results):
        raise ValueError("Incomplete long-video windows")
    frames = 0
    lines = []
    output_size = 0
    for window, result in zip(plan, results):
        if (not isinstance(window, Window) or type(window.frames) is not int
                or type(window.start_frame) is not int or window.start_frame != frames
                or window.start_frame % RATE != 0
                or not 0 < window.frames <= MAX_VIDEO_SECONDS * RATE):
            raise ValueError("Invalid or discontinuous window plan")
        for a,b,text in _cues(result, window):
            block = f"{len(lines)+1}\n{_timestamp(a)} --> {_timestamp(b)}\n{text}"
            output_size += len(block.encode("utf-8")) + 2
            if output_size > MAX_OUTPUT_BYTES:
                raise ValueError("Merged subtitle exceeds resource limit; checkpoints retained")
            lines.append(block)
        frames += window.frames
    if not lines:
        raise ValueError("No speech in complete recording")
    return "\n\n".join(lines) + "\n"


def _open_pcm(path):
    reader = wave.open(str(path), "rb")
    if (reader.getnchannels() != 1 or reader.getsampwidth() != BYTES_PER_FRAME
            or reader.getframerate() != RATE or reader.getcomptype() != "NONE"):
        reader.close()
        raise ValueError("Long source must be normalized PCM mono 16kHz")
    return reader


def _source_digest(source, frames):
    # Verify actual PCM samples, not just the potentially incorrect WAV header.
    digest = hashlib.sha256()
    with _open_pcm(source) as reader:
        if reader.getnframes() != frames:
            raise ValueError("Source changed")
        remaining = frames
        while remaining:
            count = min(remaining, 32768)
            data = reader.readframes(count)
            if len(data) != count * BYTES_PER_FRAME:
                raise ValueError("Incomplete long audio source")
            digest.update(data)
            remaining -= count
    return digest.hexdigest()


def _copy_window(source, target, window):
    with _open_pcm(source) as reader:
        reader.setpos(window.start_frame)
        with wave.open(str(target), "wb") as writer:
            writer.setnchannels(1)
            writer.setsampwidth(BYTES_PER_FRAME)
            writer.setframerate(RATE)
            remaining = window.frames
            while remaining:
                count = min(remaining, 32768)
                data = reader.readframes(count)
                if len(data) != count * BYTES_PER_FRAME:
                    raise ValueError("Incomplete window")
                writer.writeframesraw(data)
                remaining -= count


def _signature(path):
    stat = path.stat()
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _checksum(data):
    return hashlib.sha256(_json(data)).hexdigest()


class LongVideoWindows:
    """Single process coordinator with private, bounded per-window checkpoints."""
    def __init__(self, root, ttl=TTL):
        if type(ttl) is not int or ttl <= 0:
            raise ValueError("Invalid checkpoint retention")
        self.root = Path(root)
        self.ttl = ttl
        self.lock = RLock()

    def purge(self):
        with self.lock:
            if self.root.is_dir() and not self.root.is_symlink():
                for folder in self.root.iterdir():
                    if (not folder.is_symlink() and folder.is_dir() and re.fullmatch(r"[0-9a-f]{64}",folder.name)
                            and time.time() - folder.stat().st_mtime >= self.ttl):
                        shutil.rmtree(folder)

    def _read(self, path, key, window):
        try:
            if path.is_symlink() or time.time() - path.stat().st_mtime >= self.ttl:
                return None
            with path.open("rb") as stream:
                raw = stream.read(MAX_WINDOW_BYTES + 1)
            if len(raw) > MAX_WINDOW_BYTES:
                return None
            data = json.loads(raw)
            checksum = data.pop("checksum")
            if (checksum != _checksum(data) or data.get("schema") != SCHEMA
                    or data.get("key") != key or data.get("start") != window.start_frame
                    or data.get("frames") != window.frames):
                return None
            result = WindowResult(data["srt"], data["silent"])
            _cues(result, window)
            return result
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            return None

    def _save(self, path, key, window, result):
        _cues(result, window)
        data = dict(schema=SCHEMA,key=key,start=window.start_frame,frames=window.frames,
                    srt=result.srt,silent=result.silent)
        raw = _json(dict(data,checksum=_checksum(data)))
        if len(raw) > MAX_WINDOW_BYTES:
            raise ValueError("Window checkpoint exceeds resource limit")
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".window-", delete=False) as stream:
                tmp = Path(stream.name)
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, path)
            os.utime(path.parent, None)
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)

    def run(self, source, declared_seconds, media_identity, profile, decode, *, confirmed=False,
            window_seconds=None, progress=None):
        """Decode each complete window, reusing only matching valid checkpoints.

        decode(path, window, key) returns a translated WindowResult. It may
        use the existing per-chunk engine with the supplied window-specific
        key. Failed windows are not marked complete; no partial final SRT.
        """
        if confirmed is not True:
            raise VideoDurationError("يلزم تأكيد معالجة الفيديو الطويل صراحة.")
        if (not isinstance(media_identity,str) or not 0 < len(media_identity) <= 1024
                or not isinstance(profile,str) or not 0 < len(profile) <= 4096 or not callable(decode)):
            raise ValueError("Missing media identity or engine configuration")
        source = Path(source)
        if not source.is_file() or source.is_symlink():
            raise ValueError("Expected a complete local audio file")
        with self.lock:
            signature = _signature(source)
            with _open_pcm(source) as reader:
                frames = reader.getnframes()
            plan = window_plan(frames, declared_seconds, confirmed=confirmed, window_seconds=window_seconds)
            # Account for one decoded window, all bounded checkpoints and
            # reserve for engine scratch. No network download in this layer.
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            if self.root.is_symlink():
                raise ValueError("Invalid checkpoint root")
            self.purge()
            required = max(w.frames for w in plan)*BYTES_PER_FRAME + DISK_RESERVE + len(plan)*MAX_WINDOW_BYTES
            if shutil.disk_usage(self.root).free < required:
                raise VideoDurationError("المساحة غير كافية لمعالجة الفيديو الطويل بأمان.")
            source_hash = _source_digest(source, frames)
            if _signature(source) != signature:
                raise ValueError("Source changed during verification")
            key = _checksum([SCHEMA,media_identity,source_hash,frames,profile,
                             [[w.start_frame,w.frames] for w in plan]])
            folder = self.root / key
            folder.mkdir(mode=0o700, exist_ok=True)
            if folder.is_symlink() or not folder.is_dir():
                raise ValueError("Invalid checkpoint folder")
            results = []
            with tempfile.TemporaryDirectory(prefix=".window-work-",dir=folder) as scratch:
                target = Path(scratch)/"window.wav"
                for index, window in enumerate(plan):
                    if _signature(source) != signature:
                        raise ValueError("Source changed during processing")
                    path = folder/f"{window.start_frame}.json"
                    result = self._read(path,key,window)
                    if result is None:
                        _copy_window(source,target,window)
                        result = decode(target,window,_checksum([key,window.start_frame,window.frames]))
                        if _signature(source) != signature:
                            raise ValueError("Source changed during processing")
                        _cues(result, window)
                        if result.cacheable:
                            self._save(path,key,window,result)
                        target.unlink(missing_ok=True)
                    else:
                        os.utime(path,None)
                        os.utime(folder,None)
                    results.append(result)
                    if progress:
                        progress(index+1,len(plan))
            if _signature(source) != signature:
                raise ValueError("Source changed during processing")
            return merge_windows(plan,results)
