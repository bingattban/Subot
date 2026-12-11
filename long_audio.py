"""Bounded-memory long audio transcription with atomic per-chunk checkpoints.

Checkpoints are keyed by actual audio bytes and decoder configuration. No text
rewriting, overlap guessing, or automatic resubmission of Telegram requests.
"""
import hashlib
import json
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
import wave
from pathlib import Path
from threading import RLock
from video_duration import require_duration, VideoDurationError, MAX_VIDEO_SECONDS
from zero_gpu import GPUCooldownActive, ZeroGPUClient
from asr_metrics import asr_metrics

log = logging.getLogger(__name__)
SCHEMA = 1
MAX_CHECKPOINT_BYTES = 8 * 1024 * 1024


def checkpoint_checksum(data):
    payload = {key: value for key,value in data.items() if key != 'checksum'}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False,
                                   separators=(',', ':'), allow_nan=False).encode('utf-8')).hexdigest()


def audio_digest(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


class NoSpeechDetected(RuntimeError):
    """All validated decoder chunks were silent; not a decoder failure."""


class AudioChunkDurationError(VideoDurationError):
    """The extracted samples do not cover the requested interval."""


def normalize_chunk_source(source, target, expected_duration):
    """Decode once to a continuous, bounded PCM timeline after a seek mismatch.

    Keep the original download unchanged. Do not fill a substantially missing
    audio tail or silently accept a corrupt/short download.
    """
    expected_duration = require_duration(expected_duration)
    # A five-hour mono PCM16 16 kHz file is at most about 576 MB.
    required = int((min(MAX_VIDEO_SECONDS, expected_duration + 2) + 1)*32000) + 64*1024*1024
    if shutil.disk_usage(Path(target).parent).free < required:
        raise VideoDurationError('مساحة غير كافية لتجهيز الصوت المستخرج.')
    try:
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-y',
                        '-i', str(source), '-map', '0:a:0', '-vn', '-sn', '-dn',
                        '-af', 'aresample=16000:async=1:first_pts=0',
                        '-ac', '1', '-ar', '16000', '-c:a', 'pcm_s16le',
                        '-t', f'{min(MAX_VIDEO_SECONDS + 1, expected_duration + 3):.3f}',
                        str(target)], check=True, stdout=subprocess.DEVNULL,
                       stderr=subprocess.PIPE, timeout=900)
        with wave.open(str(target), 'rb') as wav:
            if (wav.getnchannels()!=1 or wav.getsampwidth()!=2 or wav.getframerate()!=16000):
                raise ValueError('Invalid PCM format')
            duration = require_duration(wav.getnframes()/wav.getframerate())
    except VideoDurationError:
        raise
    except (OSError, ValueError, EOFError, subprocess.SubprocessError, wave.Error):
        raise VideoDurationError('تعذر تجهيز مسار صوتي متصل صالح للتفريغ.') from None
    log.info('Normalized audio timeline: expected=%.3fs actual=%.3fs', expected_duration, duration)
    if abs(duration-expected_duration)>2:
        raise VideoDurationError('مدة الصوت الفعلية تختلف عن الملف بأكثر من ثانيتين؛ أعد تحميل الصوت أو تحقق من المصدر.')
    return duration


def _extract_pcm_chunk(source, target, start_ms, length_ms):
    """Copy already compatible PCM samples, without invoking another decoder.

    Only uncompressed mono, signed 16-bit little-endian WAV at 16 kHz is
    eligible. Other formats retain the existing FFmpeg path. Copy at most
    32,768 frames per iteration, and never pad a missing tail with silence.
    """
    if (type(start_ms) is not int or type(length_ms) is not int
            or start_ms < 0 or length_ms <= 0):
        return False
    try:
        reader = wave.open(str(source), 'rb')
    except (wave.Error, EOFError):
        return False
    with reader:
        if (reader.getnchannels()!=1 or reader.getsampwidth()!=2
                or reader.getframerate()!=16000 or reader.getcomptype()!='NONE'):
            return False
        # Exactly 16 samples per millisecond. WAV has a continuous sample
        # timeline; no container timestamp interpretation or resampling.
        start = start_ms * 16
        requested = length_ms * 16
        available = max(0, reader.getnframes()-start)
        remaining = min(requested, available)
        reader.setpos(min(start, reader.getnframes()))
        with wave.open(str(target), 'wb') as writer:
            writer.setnchannels(1)
            writer.setsampwidth(2)
            writer.setframerate(16000)
            while remaining:
                count = min(remaining,32768)
                data = reader.readframes(count)
                if len(data) != count*2:
                    # A corrupt/truncated WAV must not be mistaken for a
                    # complete source just because its header claims a size.
                    raise AudioChunkDurationError('تعذر مطابقة عينات الملف الصوتي الفعلية.')
                writer.writeframesraw(data)
                remaining -= count
    return True


def extract_chunk(source, target, start_ms, length_ms):
    started = time.monotonic()
    direct = _extract_pcm_chunk(source, target, start_ms, length_ms)
    if not direct:
        try:
            subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-y', '-ss',
                            f'{start_ms / 1000:.3f}', '-i', str(source), '-t',
                            f'{length_ms / 1000:.3f}', '-map', '0:a:0', '-vn', '-sn',
                            '-dn', '-ac', '1', '-ar', '16000', '-c:a', 'pcm_s16le',
                            str(target)], check=True, stdout=subprocess.DEVNULL,
                           stderr=subprocess.PIPE, timeout=900)
        except subprocess.TimeoutExpired:
            # A timeout is not evidence of a seek/sample mismatch. Do not
            # trigger the whole-file normalization retry or accept partial WAV.
            log.warning('Audio chunk extraction timed out')
            raise RuntimeError('انتهت مهلة تجهيز الجزء الصوتي؛ يمكن استئناف المهمة.') from None
    # Verify actual samples without loading them into memory.
    with wave.open(str(target), 'rb') as wav:
        actual_ms = wav.getnframes() * 1000 / wav.getframerate()
    if actual_ms <= 0 or abs(actual_ms - length_ms) > 250:
        log.warning('Audio extraction mismatch: offset_ms=%d requested_ms=%d actual_ms=%.3f',
                    start_ms,length_ms,actual_ms)
        raise AudioChunkDurationError('تعذر مطابقة مدة الجزء الصوتي للمدة المطلوبة.')
    log.info('Audio extraction: offset_ms=%d requested_ms=%d method=%s elapsed=%.3fs',
             start_ms,length_ms,'pcm_copy' if direct else 'ffmpeg',time.monotonic()-started)
    return actual_ms


class ChunkTimingError(ValueError):
    """Decoder produced timestamps that cannot safely be mapped to this chunk."""


def chunk_cues(segments, actual_ms, length_ms):
    """Bound small decoder timestamp drift; preserve every nonempty cue's text."""
    limit = min(length_ms, round(actual_ms))
    if limit < 1:
        raise ChunkTimingError('Empty audio interval')
    cues = []
    adjusted = 0
    last = -1
    # Materialize the bounded chunk's cues, not the audio, so only the
    # final nonempty cue can use the special near-boundary drift allowance.
    items = [segment for segment in segments if (segment.text or '').strip()]
    for index, segment in enumerate(items):
        text = (segment.text or '').strip()
        if not text:
            continue
        try:
            a, b = float(segment.start) * 1000, float(segment.end) * 1000
        except (ValueError, TypeError, OverflowError) as exc:
            raise ChunkTimingError('Non-numeric Whisper timestamps') from exc
        # One second of end drift is tolerated for intersecting cues. For
        # the final cue beginning within 2 seconds of the audio boundary, a
        # decoder can overshoot by up to 2 s (observed 1.89 s in production).
        # Clamp only that interval; never drop text or skip a chunk retry
        # when timestamps are otherwise invalid.
        tail = index == len(items) - 1 and limit - 2000 <= a < limit
        end_slack = 2000 if tail else 1000
        if (not math.isfinite(a) or not math.isfinite(b) or a < -250
                or b < a or b > limit + end_slack or a >= limit or b < 0):
            raise ChunkTimingError(f'Invalid Whisper chunk timing: start_ms={a:.3f}, end_ms={b:.3f}, limit_ms={limit}')
        start = max(0, min(limit - 1, round(a)))
        end = min(limit, max(start + 1, round(b)))
        if start < last:
            # Only sub-frame backwards drift is normalized; otherwise retry.
            if last - start > 20:
                raise ChunkTimingError(f'Unordered Whisper cue: start_ms={start}, previous_ms={last}')
            start = last
            end = min(limit, max(start + 1, end))
        adjusted += (start != round(a) or end != round(b))
        cues.append([start, end, text])
        last = start
    if adjusted:
        log.info('Normalized %d Whisper cue intervals (timestamps only)', adjusted)
    return cues


class ChunkFallbackError(RuntimeError):
    """Both decoders failed for a chunk; preserve completed checkpoints."""


class BatchMemoryUnavailable(RuntimeError):
    """Batching was suspended for this job after a confirmed memory failure."""


def _batch_memory_failure(exc):
    if isinstance(exc, MemoryError):
        return True
    return isinstance(exc, RuntimeError) and any(
        marker in str(exc).lower()[:512]
        for marker in ("out of memory", "cannot allocate memory", "std::bad_alloc"))


class BatchedChunkDecoder:
    """Opt-in CPU batching; retain VAD and fall back to standard per interval.

    The model is reused, while the pipeline is created on demand. Batched
    inference does not retain previous-text context like standard decoding,
    so it must have its own checkpoint identity.
    """
    def __init__(self, model, batch_size, factory=None):
        if type(batch_size) is not int or not 1 <= batch_size <= 8:
            raise ValueError("Invalid long audio batch size")
        self.model, self.batch_size, self.factory = model, batch_size, factory
        self._pipeline = None
        self._memory_suspended = False

    def suspend_after_memory_failure(self):
        # The decoder instance belongs to this job, not the shared model.
        self._memory_suspended = True
        self._pipeline = None

    def transcribe(self, path, **options):
        if self._memory_suspended:
            raise BatchMemoryUnavailable("Batching suspended after memory failure")
        if options.get("vad_filter") is not True:
            # A batched long recording without VAD needs explicit clip
            # boundaries. Delegate recovery to the contextual decoder.
            raise ChunkTimingError("Batched long audio requires VAD")
        if self._pipeline is None:
            factory = self.factory
            if factory is None:
                from faster_whisper import BatchedInferencePipeline
                factory = BatchedInferencePipeline
            self._pipeline = factory(model=self.model)
        kwargs = dict(options)
        kwargs.pop("condition_on_previous_text", None)
        return self._pipeline.transcribe(path, batch_size=self.batch_size, **kwargs)


class LongAudio:
    def __init__(self, root, chunk_seconds=900, ttl=7*86400):
        if type(chunk_seconds) is not int or chunk_seconds <= 0:
            raise ValueError("Invalid chunk size")
        self.root = Path(root)
        self.chunk_seconds = chunk_seconds
        self.ttl = ttl
        self.lock = RLock()

    def purge(self):
        # Never clean files during an active transcription in this process.
        if not self.lock.acquire(blocking=False):
            return
        try:
            if self.root.is_dir():
                for folder in self.root.iterdir():
                    if (re.fullmatch(r'[0-9a-f]{64}', folder.name) and folder.is_dir()
                            and time.time() - folder.stat().st_mtime >= self.ttl):
                        shutil.rmtree(folder)
        except OSError:
            log.warning('Checkpoint cleanup unavailable')
        finally:
            self.lock.release()

    @staticmethod
    def _validate(data, start, length, expected_language):
        if (not isinstance(data, dict) or data.get('schema') != SCHEMA
                or data.get('start_ms') != start or data.get('length_ms') != length
                or data.get('input_language') != expected_language):
            raise ValueError('Checkpoint metadata mismatch')
        language, cues = data['language'], data['cues']
        if not isinstance(cues, list) or not isinstance(language, str):
            raise ValueError('Invalid checkpoint')
        if cues and (not re.fullmatch('[a-z]{2,3}', language)
                     or (expected_language and language != expected_language)):
            raise ValueError('Invalid chunk language')
        if not cues and language != (expected_language or ''):
            raise ValueError('Invalid silent chunk language')
        last = -1
        for cue in cues:
            if not isinstance(cue, list) or len(cue) != 3:
                raise ValueError('Invalid cue')
            a, b, text = cue
            if (type(a) is not int or type(b) is not int or not 0 <= a < b <= length
                    or a < last or not isinstance(text, str) or not text.strip()):
                raise ValueError('Invalid cue interval')
            last = a
        return language, cues

    def _read(self, path, start, length, expected):
        try:
            with path.open('rb') as stream:
                raw = stream.read(MAX_CHECKPOINT_BYTES + 1)
            if len(raw) > MAX_CHECKPOINT_BYTES:
                return None
            data = json.loads(raw)
            # Legacy checkpoints remain compatible; new ones carry a digest.
            if isinstance(data, dict) and 'checksum' in data and data['checksum'] != checkpoint_checksum(data):
                return None
            return self._validate(data, start, length, expected)
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            return None

    def _save(self, path, data):
        temp = None
        try:
            data = dict(data, checksum=checkpoint_checksum(data))
            encoded = json.dumps(data, ensure_ascii=False, allow_nan=False)
            if len(encoded.encode('utf-8')) > MAX_CHECKPOINT_BYTES:
                log.warning('Checkpoint too large; continuing without it')
                return
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                             prefix='.chunk-', delete=False) as f:
                temp = Path(f.name)
                f.write(encoded)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp, path)
            os.utime(path.parent, None)
        except OSError:
            log.warning('Checkpoint write unavailable; continuing without it')
        finally:
            if temp is not None:
                try:
                    temp.unlink(missing_ok=True)
                except OSError:
                    pass

    @staticmethod
    def _decode(model, wav, actual, length, start, language, options, normalize_language):
        kwargs = dict(options, condition_on_previous_text=True)
        if language:
            kwargs['language'] = language
        try:
            segments, info = model.transcribe(str(wav), **kwargs)
            cues = chunk_cues(segments, actual, length)
        except ChunkTimingError as exc:
            if not kwargs.get('vad_filter'):
                raise
            log.warning('Whisper chunk offset_ms=%d: %s; retrying this chunk without VAD', start, exc)
            kwargs['vad_filter'] = False
            segments, info = model.transcribe(str(wav), **kwargs)
            cues = chunk_cues(segments, actual, length)
            if not cues:
                raise ChunkTimingError("Whisper timing retry returned no speech") from exc
        detected = language or (normalize_language(info.language) if cues else '')
        data = dict(schema=SCHEMA, start_ms=start, length_ms=length,
                    input_language=language, language=detected, cues=cues)
        return LongAudio._validate(data, start, length, language), data

    def transcribe(self, model, source, duration, profile, options, normalize_language,
                   timestamp, progress=None, *, fallback_factory=None, fallback_profile=None,
                   fallback_options=None):
        # Retry only extraction mismatches, not decoder or policy failures.
        # Both passes remain serialized by the same reentrant lock.
        args = dict(fallback_factory=fallback_factory, fallback_profile=fallback_profile,
                    fallback_options=fallback_options)
        with self.lock:
            try:
                return self._transcribe(model,source,duration,profile,options,normalize_language,
                                        timestamp,progress,**args)
            except AudioChunkDurationError:
                asr_metrics.record('normalized_retry')
                log.warning('Audio extraction mismatch; retrying with a normalized PCM source')
                with tempfile.TemporaryDirectory(prefix='asr-normalized-', dir=Path(source).parent) as temp:
                    normalized=Path(temp)/'audio.wav'
                    measured=normalize_chunk_source(source,normalized,duration)
                    content,language,measured,_=self._transcribe(
                        model,normalized,measured,profile+":normalized-pcm-v1",options,
                        normalize_language,timestamp,progress,**args)
                    # The normalized timeline has a separate checkpoint
                    # identity; don't label this as a pure original decode.
                    return content,language,measured,True

    def _transcribe(self, model, source, duration, profile, options, normalize_language,
                    timestamp, progress=None, *, fallback_factory=None, fallback_profile=None,
                    fallback_options=None):
        if (fallback_factory is None) != (fallback_profile is None):
            raise ValueError('Fallback requires a separate decoder profile')
        if fallback_factory is not None and not callable(fallback_factory):
            raise ValueError('Invalid fallback decoder factory')
        # CPU recovery is stored separately from GPU checkpoints, keyed by
        # both primary audio identity and the fallback decoder configuration.
        fallback_tag = hashlib.sha256(json.dumps(
            [fallback_profile, fallback_options], sort_keys=True).encode()).hexdigest() if fallback_factory else None
        with self.lock:
            duration = require_duration(duration)
            total = round(duration * 1000)
            key = hashlib.sha256(json.dumps([SCHEMA, audio_digest(source), total,
                       self.chunk_seconds, profile], sort_keys=True).encode()).hexdigest()
            folder = self.root / key
            try:
                if folder.exists() and time.time() - folder.stat().st_mtime >= self.ttl:
                    shutil.rmtree(folder)
                if folder.exists():
                    os.utime(folder, None)
            except OSError:
                log.warning('Checkpoint maintenance unavailable')
            language = None
            lines = []
            recovered = 0
            fallback_model = None
            primary = 'gpu' if isinstance(model, ZeroGPUClient) else ('batched' if isinstance(model, BatchedChunkDecoder) else 'cpu')
            with tempfile.TemporaryDirectory(prefix='asr-chunk-', dir=Path(source).parent) as temp:
                wav = Path(temp) / 'audio.wav'
                for start in range(0, total, self.chunk_seconds * 1000):
                    length = min(self.chunk_seconds * 1000, total - start)
                    path = folder / f'{start:08d}.json'
                    hit = self._read(path, start, length, language)
                    cpu_path = folder / fallback_tag / path.name if fallback_tag else None
                    if hit is not None:
                        asr_metrics.record('gpu_cache' if primary == 'gpu' else 'cpu_cache', length/1000)
                    if hit is None and cpu_path is not None:
                        hit = self._read(cpu_path, start, length, language)
                        if hit is not None:
                            asr_metrics.record('cpu_cache', length/1000)
                            recovered += 1
                    if hit is None:
                        actual = extract_chunk(source, wav, start, length)
                        started = time.monotonic()
                        engine = 'primary'
                        try:
                            hit, data = self._decode(model, wav, actual, length, start,
                                                     language, options, normalize_language)
                            self._save(path, data)
                            asr_metrics.record(primary+'_ok', length/1000, time.monotonic()-started)
                        except VideoDurationError:
                            raise
                        except Exception as exc:
                            event = 'gpu_cooldown' if primary == 'gpu' and isinstance(exc, GPUCooldownActive) else primary+'_failed'
                            if primary == 'batched':
                                if isinstance(exc, BatchMemoryUnavailable):
                                    event = 'batched_memory_skip'
                                elif fallback_factory is not None and _batch_memory_failure(exc):
                                    # This also catches failures during lazy segment iteration.
                                    model.suspend_after_memory_failure()
                                    log.warning('ASR batching suspended for this job after memory failure')
                            asr_metrics.record(event, length/1000, time.monotonic()-started)
                            if fallback_factory is None:
                                raise
                            if isinstance(exc, GPUCooldownActive):
                                log.info('ASR chunk offset_ms=%d GPU cooldown active; using CPU without remote request', start)
                            elif isinstance(exc, BatchMemoryUnavailable):
                                log.info('ASR chunk offset_ms=%d batching suspended; using contextual CPU', start)
                            else:
                                log.warning('ASR chunk offset_ms=%d primary failed (%s); recovering this chunk only',
                                            start, type(exc).__name__)
                            fallback_started = time.monotonic()
                            try:
                                if fallback_model is None:
                                    fallback_model = fallback_factory()
                                hit, data = self._decode(fallback_model, wav, actual, length, start,
                                    language, fallback_options or {}, normalize_language)
                                self._save(cpu_path, data)
                                asr_metrics.record('cpu_ok', length/1000, time.monotonic()-fallback_started)
                                recovered += 1
                                engine = 'fallback'
                            except VideoDurationError:
                                raise
                            except Exception as fallback_exc:
                                asr_metrics.record('cpu_failed', length/1000, time.monotonic()-fallback_started)
                                log.warning('ASR chunk offset_ms=%d recovery failed (%s); checkpoints retained',
                                            start, type(fallback_exc).__name__)
                                raise ChunkFallbackError('ASR chunk recovery failed; retry can resume') from None
                        finally:
                            wav.unlink(missing_ok=True)
                        log.info('ASR interval offset_ms=%d length_ms=%d engine=%s elapsed=%.2fs cues=%d',
                                 start, length, engine, time.monotonic()-started, len(hit[1]))
                    detected, cues = hit
                    if cues and language is None:
                        language = detected
                    for a, b, text in cues:
                        lines.append((f'{timestamp((start+a)/1000)} --> '
                                      f'{timestamp((start+b)/1000)}', text))
                    if progress:
                        progress((start+length)/1000, duration)
            if not lines:
                raise NoSpeechDetected('Whisper لم يستخرج أي كلام من الصوت')
            content = '\n\n'.join(f'{i}\n{timing}\n{text}' for i, (timing, text) in enumerate(lines, 1)) + '\n'
            if recovered:
                log.info('ASR completed with %d fallback chunks; primary checkpoints retained', recovered)
            return content, language, duration, bool(recovered)
