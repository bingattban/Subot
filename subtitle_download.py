"""Bounded download and original-language SRT validation for movie search only."""
from dataclasses import dataclass
import http.client
import io
from collections import deque
from itertools import groupby
import logging
from time import monotonic
import re
import ssl
import socket
import stat
import unicodedata
from urllib.parse import urlsplit, parse_qsl, urlencode, unquote
import zipfile
import zlib

from providers import ProviderError, ProviderAuthError, ProviderRateLimitError, normalize_language
from runtime_safety import runtime_events

MAX_DOWNLOAD = 8 * 1024 * 1024
MAX_SRT = 2 * 1024 * 1024
MAX_ZIP_TOTAL = 16 * 1024 * 1024
MAX_MEMBERS = 64
MAX_CUES = 30000
_PATHS = {
    "dl.subdl.com": re.compile(r"/subtitle/[A-Za-z0-9_-]{1,128}(?:\.zip|/[A-Za-z0-9_-]{1,128})"),
    "api.subsource.net": re.compile(r"/api/v1/subtitles/[A-Za-z0-9_-]{1,128}/download"),
    "sub.wyzie.io": re.compile(r"/c/[A-Za-z0-9_-]{1,128}/id/[A-Za-z0-9_-]{1,128}"),
    "www.podnapisi.net": re.compile(r"/subtitles/[A-Za-z0-9_-]{1,128}/download"),
    "www.opensubtitles.com": re.compile(r"/download/[A-Fa-f0-9]{32,4096}/subfile/[^/]{1,1024}"),
}
_TIMING = re.compile(r"(\d{2,3}):([0-5]\d):([0-5]\d)[,.](\d{3})\s+-->\s+(\d{2,3}):([0-5]\d):([0-5]\d)[,.](\d{3})(?:[ \t]+X1:\d+[ \t]+X2:\d+[ \t]+Y1:\d+[ \t]+Y2:\d+)?")
_LEGACY = {"ar": "cp1256", "ru": "cp1251", "uk": "cp1251", "ja": "cp932",
           "en": "cp1252", "fr": "cp1252", "de": "cp1252", "es": "cp1252",
           "it": "cp1252", "pt": "cp1252", "pl": "cp1250", "cs": "cp1250",
           "tr": "cp1254", "he": "cp1255", "el": "cp1253", "ko": "cp949",
           "th": "cp874", "vi": "cp1258"}


def _target(url, host):
    # Fixed rejection categories only; never record the supplied URL, host,
    # path, query, filename, credentials or an upstream exception message.
    reason = "syntax"
    try:
        if not isinstance(url, str) or len(url) > 8192 or any(ord(c) < 33 or ord(c) == 127 for c in url) or "\\" in url:
            raise ValueError
        u = urlsplit(url)
        reason = "origin"
        if host not in _PATHS or u.scheme != "https" or u.netloc != host:
            raise ValueError
        reason = "fragment"
        if u.fragment:
            raise ValueError
        reason = "path"
        if not _PATHS[host].fullmatch(u.path):
            raise ValueError
        reason = "query"
        # CPython 3.10 (bpo-45874) raises for an empty query in strict mode.
        # No query means no parameters; retain strict parsing for nonempty ones.
        params = (parse_qsl(u.query, keep_blank_values=True, strict_parsing=True,
                            max_num_fields=8) if u.query else [])
        if host == "www.podnapisi.net":
            if params != [("container", "zip")]:
                raise ValueError
            return u.path, dict(params)
        if host == "www.opensubtitles.com":
            if params:
                raise ValueError
            reason = "filename"
            filename = unquote(u.path.rsplit("/", 1)[-1])
            if filename in (".", "..") or any(c in filename for c in "/\\") or any(ord(c) < 32 or ord(c) == 127 for c in filename):
                raise ValueError
            reason = "query"
        if host != "sub.wyzie.io" and params:
            raise ValueError
        if any(k not in {"tok", "format", "encoding", "id", "lang"} or not v or len(v) > 4096 for k,v in params):
            raise ValueError
        if len({k for k,v in params}) != len(params):
            raise ValueError
        values = dict(params)
        if "id" in values and not re.fullmatch(r"(?:tt[0-9]{7,20}|[1-9][0-9]{0,19})", values["id"]):
            raise ValueError
        if "lang" in values and (not re.fullmatch(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8}){0,3}", values["lang"]) or not normalize_language(values["lang"])):
            raise ValueError
        if values.get("format", "srt").lower() != "srt":
            raise ValueError
        return u.path, values
    except (ValueError, TypeError):
        label = host if isinstance(host, str) and host in _PATHS else "unknown"
        logging.getLogger(__name__).warning("Subtitle target rejected: provider_host=%s reason=%s", label, reason)
        raise ProviderError("Unapproved subtitle download target") from None


def podnapisi_tls_context():
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    # Exclude finite-field DH without reducing certificate verification,
    # hostname verification or the default OpenSSL security level.
    context.set_ciphers("DEFAULT:!DH:!DHE:!ADH:!aNULL:!eNULL")
    return context


def _podnapisi_dh_error(exc, host):
    return (host == "www.podnapisi.net" and isinstance(exc, ssl.SSLError)
            and getattr(exc, "reason", None) == "DH_KEY_TOO_SMALL")


def request_bytes(url, host, api_key=""):
    return _request_bytes(url, host, api_key)


def _request_bytes(url, host, api_key="", *, secure_dh_retry=False):
    """HTTPS only, no redirects, no compressed HTTP bodies or cross-host keys."""
    path, params = _target(url, host)
    headers = {"Accept": "application/zip, application/octet-stream, text/plain, application/x-subrip",
               "Accept-Encoding": "identity"}
    if host == "api.subsource.net":
        if not api_key:
            raise ProviderAuthError("Download credential missing")
        headers["X-API-Key"] = api_key
    elif host == "sub.wyzie.io":
        if not api_key:
            raise ProviderAuthError("Download credential missing")
        # Current signed links authorize their own file. Keep their original
        # query bytes and do not append the long-lived API key to a token link.
        if "tok" not in params:
            params["key"] = api_key
    if host in ("www.opensubtitles.com", "www.podnapisi.net"):
        if api_key:
            raise ProviderError("Unapproved subtitle download target")
        headers["User-Agent"] = "Subot v1.0"
    # Signed Subdl URLs use query authentication. _target has already
    # verified the exact HTTPS origin and rejected caller-supplied queries.
    if host == "dl.subdl.com" and api_key:
        params["api_key"] = api_key
    context = podnapisi_tls_context() if secure_dh_retry and host == "www.podnapisi.net" else ssl.create_default_context()
    conn = http.client.HTTPSConnection(host, timeout=30, context=context)
    try:
        query = urlsplit(url).query if host == "sub.wyzie.io" and "tok" in params else urlencode(params)
        conn.request("GET", path + ("?" + query if query else ""), headers=headers)
        res = conn.getresponse()
        logging.getLogger(__name__).info("Subtitle file %s HTTP %d", host, res.status)
        if res.status in (401, 403):
            raise ProviderAuthError("Download authorization failed", http_status=res.status)
        if res.status in (402, 429):
            raise ProviderRateLimitError("Download rate limited", http_status=res.status)
        if res.status != 200:
            raise ProviderError("Download HTTP failure", http_status=res.status)
        if (res.getheader("Content-Encoding") or "identity").lower() != "identity":
            raise ProviderError("Unexpected HTTP content encoding")
        length = res.getheader("Content-Length")
        if length is not None and (not length.isascii() or not length.isdigit() or len(length) > 12 or int(length) > MAX_DOWNLOAD):
            raise ProviderError("Download size invalid")
        data = res.read(MAX_DOWNLOAD + 1)
        if not data or len(data) > MAX_DOWNLOAD or (length is not None and len(data) != int(length)):
            raise ProviderError("Download size invalid")
        return data
    except ssl.SSLError as exc:
        if not secure_dh_retry and _podnapisi_dh_error(exc, host):
            conn.close()
            logging.getLogger(__name__).info("Podnapisi TLS retry without finite-field DH")
            return _request_bytes(url, host, api_key, secure_dh_retry=True)
        logging.getLogger(__name__).warning("Subtitle file %s TLS validation or handshake failed", host)
        raise ProviderError("Download TLS failure") from None
    except socket.gaierror:
        raise ProviderError("Download DNS failure") from None
    except TimeoutError:
        raise ProviderError("Download timeout") from None
    except (OSError, ValueError, http.client.HTTPException):
        raise ProviderError("Download transport failure") from None
    finally:
        conn.close()


def _decode(data, language):
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        encodings = ["utf-16"]
    elif data.startswith(b"\xef\xbb\xbf"):
        encodings = ["utf-8-sig"]
    else:
        encodings = ["utf-8"]
        if language in _LEGACY:
            encodings.append(_LEGACY[language])
    for encoding in encodings:
        try:
            text = data.decode(encoding, errors="strict")
        except UnicodeError:
            continue
        if "\ufffd" not in text and not any(unicodedata.category(c) in {"Cc", "Cs"} and c not in "\r\n\t" for c in text):
            return text
    raise ProviderError("Unsupported or invalid subtitle encoding")


def _ms(parts):
    h,m,s,ms = map(int,parts)
    return ((h*60+m)*60+s)*1000+ms


# Conservative repair budget. A single misplaced neighboring block is
# recoverable only when the original time intervals prove their order.
MAX_REPAIR_PAIRS = 12
MAX_REPAIR_SPAN_MS = 30000


def _reject_cue_order(detail):
    runtime_events.record("subtitle", "cue_validation", "failed", detail=detail)
    raise ProviderError("Invalid subtitle cue order or duration")


def _repair_cue_order(cues):
    """Keep original blocks, repair only isolated disjoint adjacent inversions.

    No global sorting of arbitrary timelines, no overlap guessing, no
    timestamps or content changes. Existing ordered overlaps remain valid.
    """
    fixed = list(cues)
    swaps = 0
    index = 1
    while index < len(fixed):
        left, right = fixed[index-1], fixed[index]
        if right[0] >= left[0]:
            index += 1
            continue
        # Intersecting intervals, distant sections, or chained inversions
        # do not establish a safe local swap.
        if right[1] > left[0]:
            _reject_cue_order("cue_order_overlap")
        if left[1] - right[0] > MAX_REPAIR_SPAN_MS:
            _reject_cue_order("cue_order_span")
        if ((index >= 2 and fixed[index-2][1] > right[0])
                or (index+1 < len(fixed) and fixed[index+1][0] < left[1])):
            _reject_cue_order("cue_order_neighbor")
        if swaps >= MAX_REPAIR_PAIRS:
            _reject_cue_order("cue_order_budget")
        fixed[index-1], fixed[index] = right, left
        swaps += 1
        index += 2
    if any(b[0] < a[0] for a,b in zip(fixed,fixed[1:])):
        _reject_cue_order("cue_order_remaining")
    return fixed, swaps


def validate_srt(data, language):
    """Validate every cue; repair only proven local order, never text or timing."""
    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_SRT:
        raise ProviderError("Invalid subtitle size")
    lang = normalize_language(language)
    if lang is None:
        raise ProviderError("Unknown subtitle language")
    text = _decode(data, lang.code).replace("\r\n","\n").replace("\r","\n").strip()
    if not text or re.search(r"(?i)<\s*(?:!doctype|html|script|iframe|body|head|svg)\b",text):
        raise ProviderError("Invalid subtitle content")
    blocks = re.split(r"\n[ \t]*\n+", text)
    if len(blocks) > MAX_CUES:
        raise ProviderError("Too many subtitle cues")
    cues = []
    for block in blocks:
        lines = block.split("\n")
        if len(lines) < 3 or not re.fullmatch(r"[0-9]{1,9}", lines[0].strip()):
            raise ProviderError("Invalid subtitle cue")
        timing = _TIMING.fullmatch(lines[1].strip())
        if not timing:
            raise ProviderError("Invalid subtitle timing")
        start,end = _ms(timing.groups()[:4]),_ms(timing.groups()[4:])
        if end <= start:
            _reject_cue_order("cue_interval_invalid")
        if not any(line.strip() for line in lines[2:]):
            _reject_cue_order("cue_text_empty")
        cues.append((start,end,lines))
    fixed, swaps = _repair_cue_order(cues)
    if swaps:
        # Renumber after reordering; preserve the complete timing line
        # including optional positioning metadata, and every text line.
        text = "\n\n".join("\n".join([str(i),*lines[1:]])
                            for i,(_,_,lines) in enumerate(fixed,1))
        logging.getLogger(__name__).info("Subtitle cue order repaired: pairs=%d cues=%d",swaps,len(cues))
    output = (text + "\n").encode("utf-8")
    if len(output) > MAX_SRT:
        raise ProviderError("Decoded subtitle too large")
    if swaps:
        runtime_events.record("subtitle", "cue_validation", "ok",
                              detail="cue_order_repaired", count=swaps)
    return output


_VTT_STAMP = re.compile(r"(?:(\d{2,3}):)?([0-5]\d):([0-5]\d)\.(\d{3})")
_VTT_TIMING = re.compile(r"(\S+)[ \t]+-->[ \t]+(\S+)")


def _validate_vtt(data, language):
    """Convert a deliberately narrow, lossless plain-text WebVTT subset."""
    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_SRT:
        raise ProviderError("Invalid subtitle size")
    lang = normalize_language(language)
    if lang is None:
        raise ProviderError("Unknown subtitle language")
    text = _decode(data, lang.code).replace("\r\n", "\n").replace("\r", "\n").strip()
    blocks = re.split(r"\n[ \t]*\n+", text)
    if not blocks or blocks[0] != "WEBVTT" or not 2 <= len(blocks) <= MAX_CUES + 1:
        raise ProviderError("Invalid subtitle content")
    expected = []
    for block in blocks[1:]:
        lines = block.split("\n")
        if lines and "-->" not in lines[0]:
            # Optional simple cue identifier. No NOTE/STYLE/REGION blocks.
            if not re.fullmatch(r"[0-9]{1,9}", lines[0]):
                raise ProviderError("Invalid subtitle cue")
            lines = lines[1:]
        if len(lines) < 2:
            raise ProviderError("Invalid subtitle cue")
        timing = _VTT_TIMING.fullmatch(lines[0])
        if not timing:
            raise ProviderError("Invalid subtitle timing")
        stamps = [_VTT_STAMP.fullmatch(value) for value in timing.groups()]
        if any(stamp is None for stamp in stamps):
            raise ProviderError("Invalid subtitle timing")
        start, end = (_ms((stamp.group(1) or "0", *stamp.groups()[1:])) for stamp in stamps)
        caption = "\n".join(lines[1:])
        # No markup, entities, SSA overrides, cue positioning or karaoke.
        # Do not silently drop formatting or alter text on conversion.
        if end <= start or not caption.strip() or any(c in caption for c in "<>&{}\\"):
            raise ProviderError("Invalid subtitle content")
        expected.append((start, end, caption))
    return _convert_plain_subtitle(text, "vtt", expected, language)


def _convert_plain_subtitle(text, format_name, expected, language):
    """Require one-to-one text and millisecond timing through serialization."""
    try:
        import pysubs2
        subs = pysubs2.SSAFile.from_string(text, format_=format_name)
        actual = [(cue.start, cue.end, cue.plaintext) for cue in subs]
        if actual != expected or any(cue.is_comment for cue in subs):
            raise ValueError("Cue conversion mismatch")
        converted = subs.to_string("srt").encode("utf-8")
        roundtrip = pysubs2.SSAFile.from_string(converted.decode("utf-8"), format_="srt")
        if [(cue.start, cue.end, cue.plaintext) for cue in roundtrip] != expected:
            raise ValueError("Cue serialization mismatch")
    except Exception:
        raise ProviderError("Invalid subtitle content") from None
    return validate_srt(converted, language)


_ASS_STAMP = re.compile(r"(\d{1,3}):([0-5]\d):([0-5]\d)\.(\d{2})")
_ASS_EVENTS = "Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text"
_SSA_EVENTS = "Marked, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text"
_ASS_STYLES = ("Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
               "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, "
               "Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding")
_SSA_STYLES = ("Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, TertiaryColour, BackColour, "
               "Bold, Italic, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, "
               "AlphaLevel, Encoding")


def _ass_fields(line):
    return [field.strip() for field in line.split(",")]


def _validate_ass(data, language, declared_format=None):
    """Plain dialogue only: preserve words and timing, not visual styling."""
    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_SRT:
        raise ProviderError("Invalid subtitle size")
    lang = normalize_language(language)
    if lang is None:
        raise ProviderError("Unknown subtitle language")
    text = _decode(data, lang.code).replace("\r\n", "\n").replace("\r", "\n").strip()
    sections = {}
    section = None
    for line in text.split("\n"):
        if not line.strip() or line.lstrip().startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line
            if section in sections or section not in ("[Script Info]", "[V4+ Styles]", "[V4 Styles]", "[Events]"):
                raise ProviderError("Invalid subtitle content")
            sections[section] = []
        elif section is None:
            raise ProviderError("Invalid subtitle content")
        else:
            sections[section].append(line)
    format_name = "ass" if "[V4+ Styles]" in sections else "ssa"
    style_section = "[V4+ Styles]" if format_name == "ass" else "[V4 Styles]"
    if (list(sections) != ["[Script Info]", style_section, "[Events]"]
            or (declared_format is not None and declared_format != format_name)):
        raise ProviderError("Invalid subtitle content")

    # Reject unknown timing-affecting script metadata. Global typography is
    # not represented in SRT; no alternate styles or per-cue effects allowed.
    metadata = {}
    allowed = {"Title", "ScriptType", "WrapStyle", "ScaledBorderAndShadow", "YCbCr Matrix",
               "PlayResX", "PlayResY", "LayoutResX", "LayoutResY", "Timer", "Collisions",
               "Original Script", "Original Translation", "Original Editing", "Original Timing",
               "Synch Point", "Script Updated By", "Update Details"}
    for line in sections["[Script Info]"]:
        key, sep, value = line.partition(":")
        if not sep or key not in allowed or key in metadata:
            raise ProviderError("Invalid subtitle content")
        metadata[key] = value.strip()
    if metadata.get("ScriptType") != ("v4.00+" if format_name == "ass" else "v4.00"):
        raise ProviderError("Invalid subtitle content")
    if ("Synch Point" in metadata and metadata["Synch Point"]
            or "Timer" in metadata and not re.fullmatch(r"100(?:\.0+)?", metadata["Timer"])):
        raise ProviderError("Invalid subtitle timing")

    styles = sections[style_section]
    fields = _ass_fields(_ASS_STYLES if format_name == "ass" else _SSA_STYLES)
    if (len(styles) != 2 or not styles[0].startswith("Format:")
            or _ass_fields(styles[0][7:]) != fields or not styles[1].startswith("Style:")):
        raise ProviderError("Invalid subtitle content")
    values = _ass_fields(styles[1][6:])
    if len(values) != len(fields):
        raise ProviderError("Invalid subtitle content")
    style = dict(zip(fields, values))
    if style["Name"] != "Default" or style["Alignment"] != "2":
        raise ProviderError("Invalid subtitle content")
    for field, value in style.items():
        if field in ("Name", "Fontname"):
            if not value or any(c in value for c in "<>&{}\\"):
                raise ProviderError("Invalid subtitle content")
        elif field.endswith("Colour"):
            if not re.fullmatch(r"(?:&H[0-9A-Fa-f]{1,8}&?|-?\d{1,10})", value):
                raise ProviderError("Invalid subtitle content")
        elif not re.fullmatch(r"-?\d{1,6}(?:\.\d{1,6})?", value):
            raise ProviderError("Invalid subtitle content")
    if (format_name == "ass" and (float(style["Angle"]) != 0
            or float(style["ScaleX"]) != 100 or float(style["ScaleY"]) != 100)
            or format_name == "ssa" and float(style["AlphaLevel"]) != 0):
        raise ProviderError("Invalid subtitle content")

    events = sections["[Events]"]
    fields = _ass_fields(_ASS_EVENTS if format_name == "ass" else _SSA_EVENTS)
    if (not 2 <= len(events) <= MAX_CUES + 1 or not events[0].startswith("Format:")
            or _ass_fields(events[0][7:]) != fields):
        raise ProviderError("Invalid subtitle content")
    expected = []
    for line in events[1:]:
        if not line.startswith("Dialogue:"):
            raise ProviderError("Invalid subtitle cue")
        parts = line[len("Dialogue:"):].lstrip(" ").split(",", 9)
        if len(parts) != 10:
            raise ProviderError("Invalid subtitle cue")
        layer, start, end, style_name, actor, left, right, vertical, effect = [v.strip() for v in parts[:9]]
        caption = parts[9]
        if (layer != ("0" if format_name == "ass" else "Marked=0")
                or style_name != "Default" or actor or effect
                or any(not re.fullmatch(r"0{1,4}", value) for value in (left, right, vertical))):
            raise ProviderError("Invalid subtitle cue")
        stamps = [_ASS_STAMP.fullmatch(value) for value in (start, end)]
        if any(stamp is None for stamp in stamps):
            raise ProviderError("Invalid subtitle timing")
        start_ms, end_ms = (_ms((*stamp.groups()[:3], stamp.group(4)+"0")) for stamp in stamps)
        # Only hard line breaks have an unambiguous SRT equivalent.
        # Never drop inline overrides, drawings, karaoke or positioning.
        caption = caption.replace(r"\N", "\n")
        if (end_ms <= start_ms or any(c in caption for c in "<>&{}\\")
                or any(not part.strip() for part in caption.split("\n"))):
            raise ProviderError("Invalid subtitle content")
        expected.append((start_ms, end_ms, caption))
    return _convert_plain_subtitle(text, format_name, expected, language)


def _validate_subtitle(data, language):
    # Detect only explicit format headers; malformed SRT remains rejected.
    if data.startswith((b"WEBVTT\n", b"WEBVTT\r\n", b"\xef\xbb\xbfWEBVTT\n", b"\xef\xbb\xbfWEBVTT\r\n")):
        return _validate_vtt(data, language)
    if data.startswith((b"[Script Info]\n", b"[Script Info]\r\n",
                        b"\xef\xbb\xbf[Script Info]\n", b"\xef\xbb\xbf[Script Info]\r\n")):
        return _validate_ass(data, language)
    return validate_srt(data, language)


def validate_payload(data, language):
    """Read ZIP members in memory; never extract to disk or guess among versions."""
    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_DOWNLOAD:
        raise ProviderError("Invalid download size")
    if not data.startswith(b"PK"):
        return _validate_subtitle(data, language)
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            members = archive.infolist()
            if len(members) > MAX_MEMBERS or sum(m.file_size for m in members) > MAX_ZIP_TOTAL:
                raise ProviderError("Archive limits exceeded")
            output = set()
            for m in members:
                name = m.filename.replace("\\","/")
                if (name.startswith("/") or re.match(r"^[A-Za-z]:",name)
                        or ".." in name.split("/") or stat.S_ISLNK(m.external_attr >> 16)
                        or m.flag_bits & 1):
                    raise ProviderError("Unsafe archive member")
                if m.is_dir() or not name.lower().endswith((".srt", ".vtt", ".ass", ".ssa")):
                    continue
                if m.file_size > MAX_SRT or m.file_size > max(1,m.compress_size)*200:
                    raise ProviderError("Archive expansion limit exceeded")
                with archive.open(m) as stream:
                    content = stream.read(MAX_SRT+1)
                try:
                    suffix = name.rsplit(".", 1)[-1].lower()
                    if suffix in ("ass", "ssa"):
                        validated = _validate_ass(content, language, suffix)
                    elif suffix == "vtt":
                        validated = _validate_vtt(content, language)
                    else:
                        validated = validate_srt(content, language)
                    output.add(validated)
                except ProviderError:
                    continue
                if len(output) > 1:
                    raise ProviderError("Ambiguous subtitle archive")
            if len(output) != 1:
                raise ProviderError("No valid SRT in archive")
            return output.pop()
    except (zipfile.BadZipFile, OSError, RuntimeError, NotImplementedError, EOFError, ValueError, zlib.error) as exc:
        if isinstance(exc, ProviderError):
            raise
        raise ProviderError("Invalid subtitle archive") from None


@dataclass(frozen=True)
class DownloadOutcome:
    selected: object
    data: bytes
    failed: int
    incomplete: bool


def _fair_candidates(candidates):
    """Round-robin sources within each language priority, preserve each queue."""
    for _, group in groupby(candidates, key=lambda item: item.language.priority):
        queues = {}
        for item in group:
            queues.setdefault(item.provider.key, deque()).append(item)
        while queues:
            for key in tuple(queues):
                yield queues[key].popleft()
                if not queues[key]:
                    del queues[key]


# Only fixed, locally defined messages may become diagnostic codes.
# Never log a third-party exception body, URL, token or subtitle contents.
_FAILURE_CODES = {
    "Provider authorization failed": "auth",
    "Provider rate limit": "quota",
    "Provider HTTP failure": "http",
    "Provider TLS failure": "tls",
    "Provider transport or JSON failure": "transport_or_json",
    "Provider DNS failure": "dns",
    "Provider invalid JSON": "invalid_json",
    "Provider timeout": "timeout",
    "Provider response too large": "size",
    "Unexpected provider response": "schema",
    "OpenSubtitles unexpected redirect": "redirect",
    "Subdl rejected search": "search_rejected",
    "Invalid Subdl response": "schema",
    "Subdl movie identity mismatch": "wrong_movie",
    "Subdl subtitles lack movie identity": "wrong_movie",
    "Provider rejected search": "search_rejected",
    "Ambiguous SubSource movie identity": "ambiguous_movie",
    "Invalid Subdl candidate": "candidate",
    "Invalid SubSource candidate": "candidate",
    "Invalid Wyzie candidate": "candidate",
    "Invalid Subtis candidate": "candidate",
    "Invalid subtitle ID": "candidate",
    "Subtis candidate no longer verified": "candidate_changed",
    "Subtis movie identity mismatch": "wrong_movie",
    "Wyzie candidate no longer verified": "candidate_changed",
    "Ambiguous Wyzie download": "ambiguous_link",
    "Wyzie movie identity mismatch": "wrong_movie",
    "Wyzie download identity mismatch": "wrong_subtitle",
    "Wyzie download language mismatch": "wrong_language",
    "Unapproved subtitle download target": "rejected_link",
    "Download credential missing": "missing_credential",
    "Download authorization failed": "auth",
    "Download rate limited": "quota",
    "Download HTTP failure": "http",
    "Download transport failure": "transport",
    "Download DNS failure": "dns",
    "Download timeout": "timeout",
    "Download TLS failure": "tls",
    "Unexpected HTTP content encoding": "http_encoding",
    "Download size invalid": "size",
    "Invalid download size": "size",
    "Unsupported or invalid subtitle encoding": "subtitle_encoding",
    "Unknown subtitle language": "language",
    "Invalid subtitle size": "size",
    "Invalid subtitle content": "content",
    "Invalid subtitle cue": "cue",
    "Invalid subtitle timing": "timing",
    "Invalid subtitle cue order or duration": "cue_order",
    "Too many subtitle cues": "cue_limit",
    "Decoded subtitle too large": "size",
    "Archive limits exceeded": "archive_limit",
    "Unsafe archive member": "unsafe_archive",
    "Archive expansion limit exceeded": "archive_limit",
    "Ambiguous subtitle archive": "ambiguous_archive",
    "No valid SRT in archive": "no_valid_srt",
    "Invalid subtitle archive": "invalid_archive",
}

def safe_failure_detail(exc):
    if not isinstance(exc, ProviderError):
        return "internal"
    code = _FAILURE_CODES.get(str(exc), "unspecified")
    status = getattr(exc, "http_status", None)
    return f"{code} HTTP {status}" if type(status) is int and 100 <= status <= 599 else code

def download_best(outcome, max_attempts=12):
    """Prefer higher languages while reserving bounded fallback attempts."""
    if type(max_attempts) is not int or not 1 <= max_attempts <= 50:
        raise ValueError("Invalid download attempt limit")
    failed = 0
    unavailable = set()
    logger = logging.getLogger(__name__)
    skipped = False

    def attempt(ranked):
        nonlocal failed
        key = ranked.provider.key
        started = monotonic()
        try:
            data = ranked.provider.download(ranked.candidate)
            data = validate_srt(data, ranked.language.code)
        except ProviderError as exc:
            detail = safe_failure_detail(exc)
            elapsed = monotonic()-started
            logger.warning("Subtitle download %s language=%s failed: %s detail=%s (%.2fs)",
                           key, ranked.language.code, exc.reason, detail, elapsed)
            runtime_events.record(key, "download", exc.reason, detail=detail, elapsed=elapsed)
            if isinstance(exc, (ProviderAuthError, ProviderRateLimitError)):
                unavailable.add(key)
        except Exception:
            # A broken adapter must not suppress other providers' downloads.
            # Do not log arbitrary exception text, traceback or request data.
            elapsed = monotonic()-started
            logger.warning("Subtitle download %s language=%s failed: internal_error (%.2fs)",
                           key, ranked.language.code, elapsed)
            runtime_events.record(key, "download", "internal_error", detail="internal", elapsed=elapsed)
            unavailable.add(key)
        else:
            elapsed = monotonic()-started
            logger.info("Subtitle download %s language=%s succeeded (%.2fs)",
                        key, ranked.language.code, elapsed)
            runtime_events.record(key, "download", "ok", count=len(data), elapsed=elapsed)
            return DownloadOutcome(ranked, data, failed, outcome.incomplete or failed > 0 or skipped)
        failed += 1
        return None

    # Stable ordering preserves the registry's quality tie-breaks.
    ordered = sorted(outcome.candidates, key=lambda item: item.language.priority)
    groups = [tuple(group) for _, group in groupby(ordered, key=lambda item: item.language.priority)]
    group_sources = [{item.provider.key for item in group} for group in groups]
    for index, group in enumerate(groups):
        tried_sources = set()
        for ranked in _fair_candidates(group):
            if failed >= max_attempts:
                break
            if ranked.provider.key in unavailable:
                skipped = True
                continue
            # The first round across distinct providers in the current
            # language takes precedence over reserving lower-language attempts.
            # Only repeated attempts may consume the fallback reserve after
            # all reachable providers in this group have had a first chance.
            # Recompute availability after auth/quota/internal failures.
            reachable = sum(bool(sources - unavailable)
                            for sources in group_sources[index+1:])
            remaining = max_attempts - failed
            if ranked.provider.key in tried_sources and remaining <= reachable:
                skipped = True
                logger.info("Subtitle download priority fallback: remaining=%d lower_groups=%d",
                            remaining, reachable)
                break
            tried_sources.add(ranked.provider.key)
            result = attempt(ranked)
            if result is not None:
                return result
        if failed >= max_attempts:
            break

    # Distinguish the numeric cap from early exhaustion or skipped candidates.
    # Reaching the cap does not prove that another eligible candidate exists.
    detail = ("attempt_limit_reached" if failed >= max_attempts else
              "candidate_attempts_skipped" if skipped else "candidate_attempts_exhausted")
    runtime_events.record("subtitle", "download", "failed", detail=detail, count=failed)
    logger.warning("Subtitle download exhausted: attempts=%d limit=%d", failed, max_attempts)
    raise ProviderError("No validated subtitle downloaded within attempt limit")
