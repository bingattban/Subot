"""Conservative opt-in audio selection, independent of yt-dlp network access."""
import math
import json
from pathlib import Path
import subprocess
import os
import re

LEGACY_FORMAT = "bestaudio[abr<=160]/bestaudio/best"
_SAFE_FORMAT_ID = re.compile(r"[A-Za-z0-9_-]{1,80}")
_MIN_SAVINGS = 0.20
_AUDIO_CODECS = ("aac", "mp4a", "opus", "vorbis")


def _number(value):
    return type(value) in (int, float) and -10**12 <= value <= 10**12 and math.isfinite(value)


def smart_audio_enabled(env=None):
    env = os.environ if env is None else env
    return env.get("SUBOT_SMART_AUDIO_ENABLED", "0") == "1"


def smart_audio_format(info):
    """Return a narrow selector only when known byte savings justify it.

    Do not select alternate languages, descriptive tracks, DRM, manifests,
    incomplete/estimated sizes, or low-quality streams. Retain the original
    format selector if the comparison is not trustworthy. yt-dlp still
    handles network access and format selection; no media URLs are returned.
    """
    if not isinstance(info, dict) or not isinstance(info.get("formats"), list):
        return LEGACY_FORMAT
    formats = info["formats"]
    if info.get("has_drm") or not 1 <= len(formats) <= 512:
        return LEGACY_FORMAT
    # A selector ID must identify exactly one format in the entire inventory,
    # not just the independent audio subset.
    ids = {}
    for f in formats:
        if not isinstance(f, dict):
            return LEGACY_FORMAT
        fid = f.get("format_id")
        if isinstance(fid, str):
            ids[fid] = ids.get(fid, 0) + 1
    audio = [f for f in formats if isinstance(f, dict)
             and f.get("vcodec") == "none" and f.get("acodec") not in (None, "none")]
    if len(audio) < 2:
        return LEGACY_FORMAT
    # Refuse all ambiguous language/track inventories, including unlabelled
    # alternatives, and compare only independent direct audio formats.
    languages = {f.get("language") for f in audio if isinstance(f.get("language"), str)}
    if len(languages) != 1 or any(not isinstance(f.get("language"), str) or f["language"] not in languages for f in audio):
        return LEGACY_FORMAT
    language = next(iter(languages))
    if not re.fullmatch(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*", language):
        return LEGACY_FORMAT
    if language.lower() in ("und", "mul", "zxx"):
        return LEGACY_FORMAT
    # Explicit evidence of another audio track anywhere in the inventory
    # makes the optimization unsafe, even if that format is ineligible.
    for f in formats:
        if f in audio or f.get("acodec") == "none":
            continue
        if (f.get("language") not in (None, language)
                or f.get("audio_track") or f.get("language_preference") not in (None, 0)
                or (f.get("format_note") and re.search(
                    r"commentary|descriptive|dubbed|alternate|audio description",
                    str(f["format_note"]), re.I))):
            return LEGACY_FORMAT
    if any(f.get("format_note") or f.get("audio_track") or f.get("language_preference") not in (None, 0)
           for f in audio):
        return LEGACY_FORMAT
    # An incomplete or ambiguous inventory cannot establish a safe reference.
    if any(f.get("has_drm") is not False for f in audio):
        return LEGACY_FORMAT
    eligible = []
    low_bitrate = []
    for f in audio:
        fmt = f.get("format_id")
        abr = f.get("abr")
        size = f.get("filesize")
        codec = f.get("acodec")
        if (not isinstance(fmt, str) or not _SAFE_FORMAT_ID.fullmatch(fmt)
                or ids.get(fmt) != 1
                or not isinstance(codec, str) or not codec.lower().startswith(_AUDIO_CODECS)
                or f.get("protocol") not in ("http", "https") or f.get("has_drm") is not False
                or f.get("fragments") is not None or f.get("manifest_url")
                or not _number(abr) or not 0 < abr <= 160
                or type(size) is not int or size <= 0
                or not _number(f.get("asr")) or f["asr"] < 16000
                or type(f.get("audio_channels")) is not int or f["audio_channels"] not in (1, 2)):
            return LEGACY_FORMAT
        if abr < 64:
            low_bitrate.append(f)
        else:
            eligible.append(f)
    if len(eligible) < 2 or len({f["format_id"] for f in eligible}) != len(eligible):
        return LEGACY_FORMAT
    # Compare only identical codec, sampling rate and channel count so
    # byte savings cannot come from switching track/codec or sample rate.
    reference = max(eligible, key=lambda f: (f["abr"], f["filesize"]))
    # A well-described, lower-bitrate rendition must not veto two useful
    # alternatives. It is never selected. All the track/transport/DRM checks
    # above still apply to it; it must match the reference's audio properties.
    # Unknown or different audio remains ambiguous and keeps the legacy path.
    if any(f["acodec"] != reference["acodec"] or f["asr"] != reference["asr"]
           or f["audio_channels"] != reference["audio_channels"]
           or f["filesize"] >= reference["filesize"] for f in low_bitrate):
        return LEGACY_FORMAT
    peers = [f for f in eligible if f["acodec"] == reference["acodec"]
             and f["asr"] == reference["asr"] and f["audio_channels"] == reference["audio_channels"]
             and f["abr"] >= max(80, reference["abr"] * .75)]
    if not peers:
        return LEGACY_FORMAT
    chosen = min(peers, key=lambda f: (f["filesize"], -f["abr"]))
    if chosen["filesize"] > reference["filesize"] * (1 - _MIN_SAVINGS):
        return LEGACY_FORMAT
    # Strict validated format id, followed by the existing fallback.
    return chosen["format_id"] + "/" + LEGACY_FORMAT


# Diagnostic only: no new selection rules, media URLs, or network requests.
_LOCAL_DEMUXERS = {"m4a":"mov","mp4":"mov","mov":"mov","mp3":"mp3",
                   "webm":"matroska","mkv":"matroska","opus":"ogg",
                   "ogg":"ogg","wav":"wav","flac":"flac","avi":"avi","m4v":"mov"}


def audio_inventory_counts(info):
    """Report metadata counts, not proof of accessible or equivalent tracks."""
    formats = info.get("formats") if isinstance(info, dict) else None
    if not isinstance(formats, list) or not 1 <= len(formats) <= 512:
        return None
    independent = combined = unknown = 0
    for item in formats:
        if not isinstance(item, dict):
            unknown += 1
            continue
        audio, video = item.get("acodec"), item.get("vcodec")
        if audio == "none":
            continue
        if not isinstance(audio, str) or audio in ("", "unknown"):
            unknown += 1
        elif video == "none":
            independent += 1
        elif isinstance(video, str) and video not in ("", "unknown"):
            combined += 1
        else:
            unknown += 1
    return independent, combined, unknown


def inspect_local_audio(path):
    """Classify completed local media; never change delivery on probe failure."""
    try:
        source = Path(path)
        demuxer = _LOCAL_DEMUXERS.get(source.suffix.lower().lstrip("."))
        if not demuxer or source.is_symlink() or not source.is_file():
            return "audio_media_unknown"
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-protocol_whitelist", "file",
             "-f", demuxer, "-show_entries", "stream=codec_type:stream_disposition=attached_pic", "-of", "json",
             str(source.resolve())], check=True, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=10)
        if len(result.stdout) > 65536:
            return "audio_media_unknown"
        data = json.loads(result.stdout)
        streams = data.get("streams") if isinstance(data, dict) else None
        if (not isinstance(streams, list) or not 1 <= len(streams) <= 128
                or any(not isinstance(x, dict) or x.get("codec_type") not in
                       ("audio", "video", "subtitle", "data", "attachment")
                       for x in streams)):
            return "audio_media_unknown"
        audio = sum(x["codec_type"] == "audio" for x in streams)
        if audio > 1:
            return "audio_media_multiple_tracks"
        if audio == 1:
            video_flags = []
            for stream in streams:
                if stream["codec_type"] != "video":
                    continue
                disposition = stream.get("disposition")
                flag = disposition.get("attached_pic") if isinstance(disposition, dict) else None
                if type(flag) is not int or flag not in (0, 1):
                    return "audio_media_unknown"
                video_flags.append(flag)
            # Attached cover art is not a moving video stream.
            return "audio_media_combined" if 0 in video_flags else "audio_media_independent"
    except (OSError, ValueError, TypeError, RecursionError, subprocess.SubprocessError):
        pass
    return "audio_media_unknown"
