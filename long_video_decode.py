"""Adapter for the existing CPU Whisper and Arabic translation pipeline.

The window coordinator owns PCM completeness, checkpointing and global timing.
This adapter intentionally uses the contextual CPU path, with the existing
per-chunk checkpoints. It never grants a duration-policy exception itself.
"""
from long_audio import NoSpeechDetected
from long_video import WindowResult
from video_duration import require_duration, VideoDurationError


def decode_window(service, model, path, window, key, progress=None):
    duration = require_duration(window.seconds)
    options = {"beam_size":service.whisper_beam, "vad_filter":True}
    if service.hotwords:
        options["hotwords"] = service.hotwords

    def chunk_progress(done, total):
        if progress is not None:
            progress("transcribe", done, total)

    try:
        content, language, measured, recovered = service.long_audio.transcribe(
            model, path, duration, key, options, service._normalize_lang,
            service._format_timestamp, chunk_progress)
    except NoSpeechDetected:
        return WindowResult("", silent=True)
    measured = require_duration(measured)
    if abs(measured - duration) > 0.25:
        raise VideoDurationError("مدة التفريغ لا تطابق النافذة الصوتية.")
    service._validate_transcript(content, language, measured)
    if language != "ar":
        # Preserve the job-level fallback flag. A window that used a fallback
        # remains deliverable, but not a reusable primary translation.
        content = service._translate_subtitle_content(content, language)
    return WindowResult(content, cacheable=not recovered and not service._opus_fallback)
