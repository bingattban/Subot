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


def duration_seconds(value):
    """Parse a positive finite duration consistently for discovery and processing."""
    try:
        if type(value) not in (int, float, str):
            return None
        seconds = float(value)
        return seconds if math.isfinite(seconds) and seconds > 0 else None
    except (ValueError, TypeError, OverflowError):
        return None


def missing_duration(value):
    """Only absent, empty, or explicit zero duration may use a local probe."""
    if value is None:
        return True
    if type(value) is str:
        value = value.strip()
        if not value:
            return True
        try:
            return float(value) == 0
        except (ValueError, OverflowError):
            return False
    return type(value) in (int, float) and value == 0


def require_duration(value):
    seconds = duration_seconds(value)
    if seconds is None:
        raise VideoDurationError('تعذر تحديد مدة الفيديو؛ يلزم التحقق من أنها لا تتجاوز 5 ساعات.', reason='duration_unknown')
    if seconds > MAX_VIDEO_SECONDS:
        raise VideoDurationError('مدة الفيديو تتجاوز الحد الأقصى (5 ساعات).', reason='duration_over_limit')
    return seconds


def require_single_video(info):
    """Shared eligibility checks, independent of duration and selection."""
    if not isinstance(info, dict) or info.get('_type', 'video') != 'video' or info.get('entries') is not None:
        raise VideoDurationError('أرسل رابط فيديو واحداً، وليس قائمة تشغيل.', reason='duration_playlist')
    if info.get('is_live') or info.get('live_status') in ('is_live', 'is_upcoming', 'post_live'):
        raise VideoDurationError('لا يمكن التحقق من مدة بث غير مكتمل. أرسل رابط التسجيل بعد انتهائه.', reason='duration_live')
    if info.get('has_drm') or info.get('availability') in ('private', 'premium_only', 'subscriber_only', 'needs_auth'):
        raise VideoDurationError('المصدر غير مؤهل للمعالجة.', reason='duration_policy')


def require_video_info(info):
    require_single_video(info)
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
    try:
        require_single_video(info)
    except VideoDurationError:
        return None
    if (str(info.get("extractor_key") or "").lower() != "generic"
            or not missing_duration(info.get("duration"))):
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
