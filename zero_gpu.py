"""Opt-in ZeroGPU bridge. Only opaque, single-use tickets cross the Space API.
The actual audio stays in a private temporary directory shared with the worker.
No arbitrary file paths, public file uploads or external Space destinations.
"""
import logging
import math
import os
import re
import secrets
import shutil
import tempfile
from time import monotonic
import wave
from pathlib import Path
from types import SimpleNamespace
from runtime_safety import runtime_events

log = logging.getLogger(__name__)
MODEL = 'openai/whisper-small'
REVISION = '4b5b137daa212e76d53e2923d1bf5837d3a9adf4'
CHUNK_SECONDS = 60
LEASE_SECONDS = 60
GPU_RETRY_COOLDOWN = 120
GPU_INVALID_RESULT_COOLDOWN = 30
GPU_INVALID_RESULT_LIMIT = 2
# Only fixed protocol markers, never exception text or ticket identifiers.
WORKER_FAILURES = {
    "worker_unavailable": "gpu_worker_unavailable",
    "worker_audio_failed": "gpu_worker_audio_failed",
    "worker_inference_failed": "gpu_worker_inference_failed",
}
PROFILE = f'zerogpu-transformers-v2:{MODEL}:{REVISION}:{CHUNK_SECONDS}'
TICKET = re.compile(r'[a-f0-9]{64}')
LANG = re.compile(r'[a-z]{2,3}')


def validated_result(result, duration, expected=None):
    if not isinstance(result, dict) or not isinstance(result.get('segments'), list):
        raise ValueError('Invalid GPU response')
    language = result.get('language', '')
    if not isinstance(language, str) or (language and not LANG.fullmatch(language)):
        raise ValueError('Invalid GPU language')
    cues = []
    previous = -1.0
    for item in result['segments']:
        if not isinstance(item, list) or len(item) != 3:
            raise ValueError('Invalid GPU cue')
        a, b, text = item
        if (type(a) not in (float,int) or type(b) not in (float,int)
                or not math.isfinite(a) or not math.isfinite(b)
                or not 0 <= a < b <= duration + .25 or a < previous
                or not isinstance(text,str) or not text.strip()):
            raise ValueError('Invalid GPU timing or text')
        previous = a
        cues.append(SimpleNamespace(start=a,end=b,text=text))
    if cues and (not language or (expected and expected != language)):
        raise ValueError('GPU language mismatch')
    return cues, SimpleNamespace(language=language or expected or '', duration=duration)


def pack_pipeline_result(result, language_map, expected=''):
    if not isinstance(result,dict) or not isinstance(result.get('chunks'),list):
        raise ValueError('No timestamped GPU result')
    rows, languages = [], set()
    for chunk in result['chunks']:
        text = chunk.get('text','')
        if not isinstance(text,str):
            raise ValueError('Invalid GPU text')
        if not text.strip():
            continue
        a,b = chunk['timestamp']
        raw = chunk.get('language','')
        raw = raw.lower() if isinstance(raw,str) else ''
        code = language_map.get(raw,raw)
        if code and LANG.fullmatch(code):
            languages.add(code)
        elif not expected:
            raise ValueError('GPU did not identify language')
        rows.append([a,b,text])
    if not rows and str(result.get('text','')).strip():
        raise ValueError('GPU omitted timestamped text')
    if len(languages)>1 or (expected and languages and languages != {expected}):
        raise ValueError('Mixed or unexpected GPU language')
    return {'segments':rows, 'language':expected or next(iter(languages),'')}


def repair_pipeline_boundary(packed, duration, expected=None):
    """Normalize only a bounded trailing cue at the measured audio boundary.

    Whisper sometimes omits its final timestamp at a chunk cut. An end can
    be bounded by the actual samples only when the final cue starts within
    the last ten seconds. Never infer a start, reorder cues, drop text,
    or repair non-finite timestamps. Gross errors still trigger fallback.
    """
    if (type(duration) not in (int, float) or not math.isfinite(duration)
            or duration <= 0 or duration > CHUNK_SECONDS + .25):
        raise ValueError('Invalid GPU audio duration')
    if not isinstance(packed, dict) or not isinstance(packed.get('segments'), list):
        raise ValueError('Invalid GPU response')
    rows = []
    adjusted = 0
    segments = packed['segments']
    for i, item in enumerate(segments):
        if not isinstance(item, list) or len(item) != 3:
            raise ValueError('Invalid GPU cue')
        a, b, text = item
        final = i == len(segments) - 1
        valid_start = type(a) in (float, int) and math.isfinite(a) and 0 <= a < duration
        if not valid_start:
            raise ValueError('Invalid GPU timing or text')
        if b is None:
            if not final or duration - a > 10:
                raise ValueError('Missing GPU end timestamp')
            b = duration
            adjusted += 1
        elif (type(b) in (int, float) and math.isfinite(b) and b > duration
              and final and b - duration <= 2):
            b = duration
            adjusted += 1
        if type(b) not in (int, float) or not math.isfinite(b) or not a < b <= duration:
            raise ValueError('Invalid GPU timing or text')
        rows.append([a, b, text])
    result = dict(packed, segments=rows)
    validated_result(result, duration, expected)
    if adjusted:
        log.info('Normalized %d GPU trailing cue intervals (timestamps only)', adjusted)
    return result


def read_ticket(root, ticket):
    if not isinstance(ticket,str) or not TICKET.fullmatch(ticket):
        raise ValueError('Invalid GPU ticket')
    source = Path(root) / (ticket + '.wav')
    claimed = Path(root) / (ticket + '.claimed')
    # Atomic rename claims the request; the original cannot be replayed.
    source.rename(claimed)
    try:
        with wave.open(str(claimed),'rb') as wav:
            if (wav.getnchannels()!=1 or wav.getsampwidth()!=2 or wav.getframerate()!=16000
                    or not 0 < wav.getnframes() <= CHUNK_SECONDS*16000+4000):
                raise ValueError('Invalid GPU audio')
            frames = wav.getnframes()
            pcm = wav.readframes(frames)
            if len(pcm) != frames * 2:
                raise ValueError('Incomplete GPU audio')
            return pcm
    finally:
        claimed.unlink(missing_ok=True)


class GPUCooldownActive(RuntimeError):
    """No remote request was made; CPU may handle this interval."""


class GPUChunkRejected(ValueError):
    """The worker returned an invalid transcript for this interval."""


def worker_result(result, language_map, duration, language):
    """Return a fixed rejection marker instead of an opaque remote AppError.

    Never return rejected text, raw timestamps or exception messages.
    Validation and the accepted transcript format are unchanged.
    """
    try:
        packed = pack_pipeline_result(result, language_map, language)
        return repair_pipeline_boundary(packed, duration, language or None)
    except (ValueError, TypeError, KeyError, AttributeError):
        log.warning("ZeroGPU worker rejected chunk result")
        return {"error": "invalid_result"}


class ZeroGPUClient:
    def __init__(self, root, space_id, token, client_factory=None, clock=monotonic):
        if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+',space_id or '') or not token:
            raise ValueError('Space ID and explicit token required')
        self.root = Path(root)
        self.space_id, self._token = space_id, token
        self._factory = client_factory
        self._client = None
        self.state = 'ready'
        self._clock = clock
        self._retry_after = 0.0
        self._invalid_results = 0
        self._last_outcome = 'not_attempted'

    def recovery_status(self):
        """Process-local fixed outcome and remaining cooldown; no remote probe."""
        remaining = max(0, math.ceil(self._retry_after - self._clock()))
        return {'last_outcome': self._last_outcome, 'cooldown_seconds': remaining}

    def transcribe(self, path, **options):
        started = self._clock()
        if started < self._retry_after:
            runtime_events.record("video", "transcribe", "fallback", detail="gpu_cooldown_skip")
            raise GPUCooldownActive('ZeroGPU recovery cooldown active')
        language = options.get('language') or ''
        if language and not LANG.fullmatch(language):
            raise ValueError('Invalid source language')
        with wave.open(str(path),'rb') as wav:
            if (wav.getframerate()!=16000 or wav.getnchannels()!=1 or wav.getsampwidth()!=2
                    or not 0 < wav.getnframes() <= CHUNK_SECONDS*16000+4000):
                raise ValueError('Invalid local GPU audio')
            frames = wav.getnframes()
            pcm = wav.readframes(frames)
            if len(pcm) != frames * 2:
                raise ValueError('Incomplete local GPU audio')
            duration = frames/16000
        ticket = secrets.token_hex(32)
        dest = self.root / (ticket + '.wav')
        phase = "gpu_ticket_failed"
        try:
            # Private directory, no Gradio file-upload or user-controlled path.
            # Rebuild just the validated PCM frames. Do not copy arbitrary
            # WAV metadata, trailing bytes or an unexpectedly large container.
            with dest.open('xb') as out, wave.open(out,'wb') as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(16000)
                wav.writeframes(pcm)
            if self._client is None:
                phase = "gpu_client_init_failed"
                factory = self._factory
                if factory is None:
                    from gradio_client import Client
                    factory = Client
                self._client = factory(self.space_id, token=self._token, verbose=False,
                                       download_files=False, analytics_enabled=False)
            phase = "gpu_request_failed"
            response = self._client.predict(ticket,language,int(options.get('beam_size',5)),
                                            api_name='/subot_asr')
            if isinstance(response, dict) and response == {"error": "invalid_result"}:
                raise GPUChunkRejected("GPU worker rejected chunk result")
            if isinstance(response, dict) and set(response) == {"error"}:
                marker = response["error"]
                if type(marker) is str and marker in WORKER_FAILURES:
                    phase = WORKER_FAILURES[marker]
                    raise RuntimeError("GPU worker execution failed")
            try:
                result = validated_result(response,duration,language or None)
            except (ValueError, TypeError, KeyError, AttributeError):
                raise GPUChunkRejected("Invalid GPU chunk result") from None
            self.state = 'success'
            self._last_outcome = 'gpu_request_ok'
            runtime_events.record("video", "transcribe", "ok", detail="gpu_request_ok",
                                  audio_seconds=duration)
            self._retry_after = 0.0
            self._invalid_results = 0
            log.info('ZeroGPU request succeeded: audio=%.2fs elapsed=%.2fs', duration, self._clock()-started)
            return result
        except GPUChunkRejected:
            runtime_events.record("video", "transcribe", "fallback", detail="gpu_result_rejected",
                                  audio_seconds=duration)
            # A malformed transcript does not by itself indicate an unavailable
            # GPU. Recover this interval on CPU and give the next one a chance.
            # A repeated rejection still opens a short circuit to avoid thrashing.
            self.state = 'fallback'
            self._last_outcome = 'gpu_result_rejected'
            self._invalid_results += 1
            cooldown = 0
            if self._invalid_results >= GPU_INVALID_RESULT_LIMIT:
                cooldown = GPU_INVALID_RESULT_COOLDOWN
                self._retry_after = self._clock() + cooldown
                self._invalid_results = 0
            log.warning('ZeroGPU chunk result rejected: elapsed=%.2fs; cooldown=%ds',
                        self._clock()-started, cooldown)
            raise
        except Exception as exc:
            runtime_events.record("video", "transcribe", "fallback", detail=phase,
                                  audio_seconds=duration, elapsed=self._clock()-started)
            self.state = 'fallback'
            self._last_outcome = phase
            self._client = None
            self._invalid_results = 0
            self._retry_after = self._clock() + GPU_RETRY_COOLDOWN
            log.warning('ZeroGPU request failed (%s): elapsed=%.2fs; cooldown=%ds',
                        type(exc).__name__, self._clock()-started, GPU_RETRY_COOLDOWN)
            raise
        finally:
            dest.unlink(missing_ok=True)


def _worker_failure(marker):
    # No raw exception payload crosses the API or enters the logs.
    log.warning("ZeroGPU worker failure: %s", WORKER_FAILURES[marker])
    return {"error": marker}


def _run_worker_chunk(pipe, language_map, root, ticket, language, beam):
    """Classify failures after entry into the decorated GPU function.

    Lease/queue/platform failures before entry remain opaque remote errors.
    Preserve one-use tickets and all existing transcript validation.
    """
    if pipe is None:
        return _worker_failure("worker_unavailable")
    try:
        import numpy as np
        pcm = read_ticket(root,ticket)
        samples = np.frombuffer(pcm,dtype='<i2').astype(np.float32)/32768
    except Exception:
        return _worker_failure("worker_audio_failed")
    kwargs = {'task':'transcribe','num_beams':int(beam)}
    if language:
        kwargs['language'] = language
    try:
        result = pipe({'raw':samples,'sampling_rate':16000},return_timestamps=True,
                      return_language=True,generate_kwargs=kwargs)
    except Exception:
        return _worker_failure("worker_inference_failed")
    return worker_result(result, language_map, len(samples)/16000, language)


def build_worker(spaces, enabled, root):
    """Called before launching Gradio. A decorated event is always registered
    when spaces is present; no model loading when opt-in is disabled."""
    pipe = None
    language_map = {}
    if enabled:
        try:
            import torch
            from transformers import AutoModelForSpeechSeq2Seq, AutoProcessor, pipeline
            from transformers.models.whisper.tokenization_whisper import TO_LANGUAGE_CODE
            model = AutoModelForSpeechSeq2Seq.from_pretrained(MODEL, revision=REVISION,
                    torch_dtype=torch.float16, use_safetensors=True, trust_remote_code=False)
            processor = AutoProcessor.from_pretrained(MODEL, revision=REVISION, trust_remote_code=False)
            # ZeroGPU intercepts model placement at startup; no CUDA work in the poller.
            model = model.to('cuda').eval()
            pipe = pipeline('automatic-speech-recognition', model=model,
                            tokenizer=processor.tokenizer, feature_extractor=processor.feature_extractor,
                            device='cuda', chunk_length_s=30)
            language_map = TO_LANGUAGE_CODE
        except Exception as exc:
            log.warning('ZeroGPU setup failed (%s); CPU remains available',type(exc).__name__)

    @spaces.GPU(duration=LEASE_SECONDS)
    def gpu_event(ticket, language, beam):
        if not isinstance(language,str) or (language and not LANG.fullmatch(language)):
            raise ValueError('Invalid source language')
        if type(beam) not in (int,float) or not 1 <= beam <= 10 or int(beam)!=beam:
            raise ValueError('Invalid beam size')
        return _run_worker_chunk(pipe, language_map, root, ticket, language, beam)

    return gpu_event, pipe is not None
