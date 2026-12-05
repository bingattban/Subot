"""Video duration policy; independent of processing time and content."""
import math
import subprocess

MAX_VIDEO_SECONDS = 5 * 60 * 60
FFPROBE_TIMEOUT = 45
# Only the exceptional unknown-duration direct-file path is size bounded.
DIRECT_PROBE_MAX_BYTES = 2 * 1024**3
DIRECT_PROBE_RESERVE_BYTES = 256 * 1024**2
DIRECT_MEDIA_EXTENSIONS = frozenset(("mp4", "webm", "mkv", "mov", "avi", "m4v",
                                    "mp3", "m4a", "wav", "ogg", "flac"))

DURATION_REASONS = frozenset((
    "duration_policy", "duration_unknown", "duration_over_limit",
    "duration_playlist", "duration_live", "duration_probe_timeout",
    "duration_probe_failed", "duration_size_exceeded", "duration_incomplete_file",
))


class VideoDurationError(ValueError):
    """Keep the existing user-facing message and a fixed diagnostic reason."""
    def __init__(self, message="", *, reason="duration_policy"):
        super().__init__(message)
        self.reason = reason if isinstance(reason, str) and reason in DURATION_REASONS else "duration_policy"


def require_duration(value):
    try:
        if isinstance(value, bool):
            raise ValueError
        seconds = float(value)
        if not math.isfinite(seconds) or seconds <= 0:
            raise ValueError
    except (ValueError, TypeError, OverflowError):
        raise VideoDurationError('تعذر تحديد مدة الفيديو؛ يلزم التحقق من أنها لا تتجاوز 5 ساعات.', reason='duration_unknown') from None
    if seconds > MAX_VIDEO_SECONDS:
        raise VideoDurationError('مدة الفيديو تتجاوز الحد الأقصى (5 ساعات).', reason='duration_over_limit')
    return seconds

def require_video_info(info):
    if not isinstance(info, dict) or info.get('_type', 'video') != 'video' or info.get('entries') is not None:
        raise VideoDurationError('أرسل رابط فيديو واحداً، وليس قائمة تشغيل.', reason='duration_playlist')
    if info.get('is_live') or info.get('live_status') in ('is_live', 'is_upcoming', 'post_live'):
        raise VideoDurationError('لا يمكن التحقق من مدة بث غير مكتمل. أرسل رابط التسجيل بعد انتهائه.', reason='duration_live')
    return require_duration(info.get('duration'))

def check_audio_duration(path):
    # Probe the local file before loading the potentially expensive AI model.
    try:
        output = subprocess.check_output(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'default=noprint_wrappers=1:nokey=1', str(path)], text=True, stderr=subprocess.DEVNULL, timeout=FFPROBE_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise VideoDurationError('تعذر التحقق من مدة الملف الصوتي بواسطة ffprobe.', reason='duration_probe_timeout') from None
    except (OSError, subprocess.SubprocessError):
        raise VideoDurationError('تعذر التحقق من مدة الملف الصوتي بواسطة ffprobe.', reason='duration_probe_failed') from None
    return require_duration(output.strip())


def direct_probe_metadata(info):
    """Resolve exact size for a single direct Generic HTTP media format.

    Never use estimated sizes, adaptive formats, multiple competing formats,
    or a conflicting root/format value. Return a copy; no network calls.
    The caller validates public URL syntax and actual downloaded bytes.
    """
    if (not isinstance(info, dict)
            or str(info.get("extractor_key") or "").lower() != "generic"
            or info.get("_type", "video") != "video"
            or info.get("entries") is not None or info.get("is_live")
            or info.get("live_status") in ("is_live", "is_upcoming", "post_live")):
        return None
    if info.get("duration") is not None and (
            type(info["duration"]) not in (int, float) or info["duration"] != 0):
        return None
    chosen = dict(info)
    formats = info.get("formats")
    if formats is not None:
        if not isinstance(formats, list) or len(formats) != 1 or not isinstance(formats[0], dict):
            return None
        fmt = formats[0]
        # Only exact, non-conflicting direct-media facts may be inherited.
        for key in ("url", "protocol", "ext", "filesize", "format_id"):
            value = fmt.get(key)
            current = chosen.get(key)
            if value is not None and current is not None and (
                    type(current) is not type(value) or current != value):
                return None
            if current is None and value is not None:
                chosen[key] = value
        if fmt.get("fragments") is not None or fmt.get("manifest_url") or fmt.get("has_drm"):
            return None
    if (chosen.get("fragments") is not None or chosen.get("manifest_url") or chosen.get("has_drm")
            or chosen.get("requested_formats") or chosen.get("protocol") not in ("http", "https")
            or not isinstance(chosen.get("ext"), str) or chosen["ext"] not in DIRECT_MEDIA_EXTENSIONS
            or not isinstance(chosen.get("url"), str)
            or type(chosen.get("filesize")) is not int or chosen["filesize"] <= 0):
        return None
    return chosen
