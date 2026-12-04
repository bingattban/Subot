"""Video duration policy; independent of processing time and content."""
import math
import subprocess

MAX_VIDEO_SECONDS = 5 * 60 * 60
FFPROBE_TIMEOUT = 45

class VideoDurationError(ValueError):
    pass

def require_duration(value):
    try:
        if isinstance(value, bool):
            raise ValueError
        seconds = float(value)
        if not math.isfinite(seconds) or seconds <= 0:
            raise ValueError
    except (ValueError, TypeError, OverflowError):
        raise VideoDurationError('تعذر تحديد مدة الفيديو؛ يلزم التحقق من أنها لا تتجاوز 5 ساعات.') from None
    if seconds > MAX_VIDEO_SECONDS:
        raise VideoDurationError('مدة الفيديو تتجاوز الحد الأقصى (5 ساعات).')
    return seconds

def require_video_info(info):
    if not isinstance(info, dict) or info.get('_type', 'video') != 'video' or info.get('entries') is not None:
        raise VideoDurationError('أرسل رابط فيديو واحداً، وليس قائمة تشغيل.')
    if info.get('is_live') or info.get('live_status') in ('is_live', 'is_upcoming', 'post_live'):
        raise VideoDurationError('لا يمكن التحقق من مدة بث غير مكتمل. أرسل رابط التسجيل بعد انتهائه.')
    return require_duration(info.get('duration'))

def check_audio_duration(path):
    # Probe the local file before loading the potentially expensive AI model.
    try:
        output = subprocess.check_output(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'default=noprint_wrappers=1:nokey=1', str(path)], text=True, stderr=subprocess.DEVNULL, timeout=FFPROBE_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        raise VideoDurationError('تعذر التحقق من مدة الملف الصوتي بواسطة ffprobe.') from None
    return require_duration(output.strip())
