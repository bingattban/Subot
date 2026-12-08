"""Conservative acquisition contract for explicitly confirmed long media.

Independent of the ordinary five-hour pipeline. Initially supports only a
single complete, known-size HTTP(S) audio or progressive media format.
Adaptive streams, DRM, unknown sizes and multi-file downloads are rejected.
"""
from dataclasses import dataclass, field
import math
import json
from pathlib import Path
import re
import shutil
import subprocess
import wave

from long_video import RATE, MAX_TOTAL_SECONDS
from video_duration import MAX_VIDEO_SECONDS, VideoDurationError, DIRECT_PROBE_MAX_BYTES
from video_selection import candidate_from_info
from runtime_safety import public_url_syntax

RESERVE_BYTES = 512 * 1024 * 1024
MEDIA_EXTENSIONS = frozenset(("m4a","mp3","webm","opus","ogg","wav","flac","mp4","mkv","mov"))
DEMUXERS = {"m4a":"mov","mp4":"mov","mov":"mov","mp3":"mp3","webm":"matroska",
            "mkv":"matroska","opus":"ogg","ogg":"ogg","wav":"wav","flac":"flac"}
FORMAT_ID = re.compile(r"[A-Za-z0-9_-]{1,80}")
NORMALIZE_TIMEOUT = 7200
TRACK_PROBE_TIMEOUT = 30
_TRACK_NOTE = re.compile(r"commentary|descriptive|dubbed|alternate|audio description", re.I)
_LANGUAGE = re.compile(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*")


@dataclass(frozen=True)
class Acquisition:
    identity: str = field(repr=False)
    duration: float
    format_id: str
    size: int
    extension: str
    media_url: str = field(repr=False)
    audio_only: bool = False


def _error(message, reason="duration_policy"):
    return VideoDurationError(message, reason=reason)


def _verify_audio_inventory(formats):
    """Inspect audio evidence before excluding unsupported/oversized formats."""
    languages = []
    for f in formats:
        if not isinstance(f, dict):
            raise _error("بيانات الصيغ غير مكتملة.")
        if f.get("acodec") == "none":
            continue
        codec = f.get("acodec")
        note = f.get("format_note")
        if (not isinstance(codec, str) or codec in ("", "unknown")
                or f.get("audio_track") not in (None, "")
                or f.get("language_preference") not in (None, 0)
                or (note is not None and (not isinstance(note, str) or _TRACK_NOTE.search(note)))):
            raise _error("توجد مسارات صوتية غير محسومة؛ يلزم مصدر محدد.")
        language = f.get("language")
        if language is None or language == "":
            languages.append(None)
        elif (isinstance(language, str) and _LANGUAGE.fullmatch(language)
              and language.lower() not in ("und", "mul", "zxx")):
            languages.append(language.lower())
        else:
            raise _error("تعذر إثبات لغة المسار الصوتي.")
    # A lone audio-bearing format can have no language label, but an
    # unlabelled alternative among multiple formats cannot be disambiguated.
    if not languages or (len(languages) > 1 and
                         (None in languages or len(set(languages)) != 1)):
        raise _error("توجد مسارات صوتية غير محسومة؛ يلزم مصدر محدد.")


def choose_acquisition(info, url, identity, confirmed_seconds, *, confirmed=False):
    if confirmed is not True:
        raise _error("يلزم تأكيد صريح لمعالجة الفيديو الطويل.")
    candidate = candidate_from_info(info, url)
    if (candidate is None or candidate.identity != identity or not candidate.long
            or type(confirmed_seconds) not in (int,float) or not 0 < confirmed_seconds <= MAX_TOTAL_SECONDS
            or not math.isfinite(confirmed_seconds)
            or candidate.seconds != confirmed_seconds or candidate.seconds > MAX_TOTAL_SECONDS):
        raise _error("تغيرت هوية الفيديو أو مدته أو تجاوزت حد الموارد.")
    if not public_url_syntax(url) or info.get("has_drm"):
        raise _error("المصدر غير مؤهل للمعالجة الطويلة.")
    formats = info.get("formats")
    if not isinstance(formats, list) or not 1 <= len(formats) <= 512:
        raise _error("تعذر إثبات صيغة صوتية مكتملة.")
    _verify_audio_inventory(formats)
    choices = []
    counts = {}
    for f in formats:
        if not isinstance(f,dict):
            continue
        fid = f.get("format_id")
        if isinstance(fid,str):
            counts[fid] = counts.get(fid,0)+1
        media = f.get("url")
        size = f.get("filesize")
        ext = f.get("ext")
        audio = f.get("acodec")
        if (not isinstance(fid,str) or not FORMAT_ID.fullmatch(fid)
                or not isinstance(media,str) or not public_url_syntax(media)
                or f.get("protocol") not in ("http","https")
                or f.get("has_drm") is not False
                or f.get("fragments") is not None or f.get("manifest_url")
                or f.get("requested_formats") or f.get("audio_track")
                or f.get("language_preference") not in (None,0)
                or (f.get("format_note") and re.search(r"commentary|descriptive|dubbed|alternate",str(f["format_note"]),re.I))
                or not isinstance(audio,str) or audio in ("none","unknown","")
                or not isinstance(ext,str) or ext not in MEDIA_EXTENSIONS
                or type(size) is not int or not 0 < size <= DIRECT_PROBE_MAX_BYTES):
            continue
        only = f.get("vcodec") == "none"
        if not only and (not isinstance(f.get("vcodec"),str) or f["vcodec"] in ("none","unknown","")):
            continue
        abr = f.get("abr")
        # Audio-only first, avoid an aggressively low-quality audio track.
        if only and (type(abr) not in (int,float) or not 64 <= abr <= 10**6 or not math.isfinite(abr)):
            continue
        choices.append((Acquisition(identity,candidate.seconds,fid,size,ext,media,only),f))
    choices = [(c,f) for c,f in choices if counts[c.format_id] == 1]
    if not choices:
        raise _error("لا توجد صيغة مباشرة ذات حجم دقيق ومسموح بها.")
    return min((c for c,_ in choices),key=lambda c:(not c.audio_only,c.size,c.format_id))


def required_space(plan):
    # Original media, normalized PCM, largest subsequent window, reserve.
    return (plan.size + math.ceil((plan.duration+3)*RATE)*2
            + MAX_VIDEO_SECONDS*RATE*2 + RESERVE_BYTES)


def ensure_space(folder, plan):
    if shutil.disk_usage(folder).free < required_space(plan):
        raise _error("المساحة غير كافية لتنزيل وتجهيز الفيديو الطويل.", "duration_size_exceeded")


def verify_download(folder, plan):
    folder = Path(folder)
    target = folder / ("source." + plan.extension)
    files = list(folder.iterdir())
    if (files != [target] or target.is_symlink() or not target.is_file()
            or target.stat().st_size != plan.size):
        raise _error("تعذر إثبات اكتمال تنزيل الصوت.", "duration_incomplete_file")
    return target


def _verify_single_audio_stream(source, extension):
    """Refuse a container with multiple audio streams before selecting 0:a:0."""
    probe = subprocess.run(["ffprobe", "-v", "error", "-protocol_whitelist", "file",
                            "-f", DEMUXERS[extension], "-select_streams", "a",
                            "-show_entries", "stream=index", "-of", "json", str(source)],
                           check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           timeout=TRACK_PROBE_TIMEOUT)
    if len(probe.stdout) > 65536:
        raise ValueError("Unexpected audio inventory size")
    data = json.loads(probe.stdout)
    streams = data.get("streams") if isinstance(data, dict) else None
    if (not isinstance(streams, list) or len(streams) != 1
            or not isinstance(streams[0], dict)
            or type(streams[0].get("index")) is not int
            or streams[0]["index"] < 0):
        raise ValueError("Expected exactly one audio stream")


def normalize_complete_audio(source, target, plan):
    """Decode all samples locally, never truncate to an accepted duration."""
    source,target = Path(source),Path(target)
    if source.is_symlink() or not source.is_file() or source.stat().st_size != plan.size:
        raise _error("ملف الصوت غير مكتمل.", "duration_incomplete_file")
    if target.exists() or target.is_symlink() or source.resolve()==target.resolve():
        raise ValueError("Normalization target must be new")
    # -fs is a hard resource bound, not a successful output truncation:
    # any output reaching the bound or with mismatched samples is rejected.
    limit = math.ceil((plan.duration+3)*RATE)*2+65536
    try:
        _verify_single_audio_stream(source, plan.extension)
        subprocess.run(["ffmpeg","-nostdin","-v","error","-xerror",
            "-protocol_whitelist","file","-f",DEMUXERS[plan.extension],"-i",str(source),"-map","0:a:0",
            "-vn","-sn","-dn",
            "-ac","1","-ar",str(RATE),"-c:a","pcm_s16le","-fs",str(limit),
            "-n",str(target)],check=True,stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,timeout=NORMALIZE_TIMEOUT)
        if target.is_symlink() or not target.is_file() or target.stat().st_size >= limit:
            raise ValueError("Normalization resource bound reached")
        with wave.open(str(target),"rb") as reader:
            if (reader.getnchannels()!=1 or reader.getsampwidth()!=2
                    or reader.getframerate()!=RATE or reader.getcomptype()!="NONE"):
                raise ValueError("Invalid normalized PCM")
            seconds=reader.getnframes()/RATE
        if (not MAX_VIDEO_SECONDS < seconds <= MAX_TOTAL_SECONDS
                or abs(seconds-plan.duration)>2):
            raise ValueError("Audio duration mismatch")
        return target
    except (OSError,ValueError,TypeError,KeyError,RecursionError,EOFError,wave.Error,subprocess.SubprocessError):
        target.unlink(missing_ok=True)
        raise _error("تعذر تجهيز الصوت الطويل كاملاً أو مطابقة مدته.", "duration_probe_failed") from None
