"""Local access policy and log sanitization; no content or task-duration filtering."""
import functools
import hashlib
from pathlib import Path
from collections import deque
from datetime import datetime, timezone
from io import BytesIO
from threading import Lock
from time import monotonic
import math
import ipaddress
import logging
import os
import re
import sys
from urllib.parse import urlsplit

_TOKEN = re.compile(r'(?<!\d)\d{5,16}:[A-Za-z0-9_-]{20,}')
_HF = re.compile(r'\bhf_[A-Za-z0-9]{15,}\b')
_AUTH = re.compile(r'(?i)(\bBearer\s+)[^\s,;\"\']+')
_QUERY = re.compile(r'(?i)([?&](?:token|tok|access_token|api_key|apikey|signature|sig|password|key|auth)=)[^&\s\"\']+')

class SecretFormatter(logging.Formatter):
    def format(self, record):
        # Format first so traceback messages and %-arguments are covered too.
        message = super().format(record)
        for key in ('BOT_TOKEN', 'SUBOT_HF_TOKEN', 'HF_TOKEN', 'HUGGING_FACE_HUB_TOKEN',
                    'TMDB_API_KEY', 'TMDB_ACCESS_TOKEN', 'SUBDL_API_KEY',
                    'SUBSOURCE_API_KEY', 'WYZIE_API_KEY', 'OMDB_API_KEY',
                    'OPENSUBTITLES_API_KEY', 'OPENSUBTITLES_USERNAME', 'OPENSUBTITLES_PASSWORD'):
            value = os.getenv(key, '').strip()
            if value:
                message = message.replace(value, '[REDACTED]')
        message = _TOKEN.sub('[REDACTED]', message)
        message = _HF.sub('[REDACTED]', message)
        message = _AUTH.sub(r'\1[REDACTED]', message)
        return _QUERY.sub(r'\1[REDACTED]', message)


def configure_logging(level):
    logging.basicConfig(level=level)
    for handler in logging.getLogger().handlers:
        handler.setFormatter(SecretFormatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s'))
    for name in ('httpx', 'httpcore', 'argostranslate', 'argostranslate.utils'):
        logging.getLogger(name).setLevel(logging.WARNING)


def read_env_int(name, default):
    """Use the existing default if an optional integer setting is malformed."""
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        # Do not log the supplied value: it may contain private information.
        logging.getLogger(__name__).warning("Invalid integer setting %s; using default", name)
        return default


def owner_id(value):
    value = (value or '').strip()
    if not value:
        return None
    if not re.fullmatch(r'[1-9][0-9]{0,15}', value) or int(value) >= 2**52:
        raise ValueError('BOT_OWNER_ID must be a positive Telegram user ID')
    return int(value)


def owner_only(callback, owner):
    @functools.wraps(callback)
    async def guarded(update, context):
        if owner is not None:
            user = getattr(update, 'effective_user', None)
            chat = getattr(update, 'effective_chat', None)
            if getattr(user, 'id', None) != owner or getattr(chat, 'type', None) != 'private':
                return None
        return await callback(update, context)
    return guarded


def public_url_syntax(url):
    """Reject obvious local targets. This is not a DNS/redirect/egress firewall."""
    if not isinstance(url, str) or not url or any(ord(c) <= 32 or ord(c) == 127 for c in url) or '\\' in url:
        return False
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        if parsed.scheme not in ('http', 'https') or not host or parsed.username is not None or parsed.password is not None:
            return False
        if parsed.port == 0 or '%' in host:
            return False
        host = host.lower().rstrip('.')
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            # Reject legacy IPv4 forms interpreted differently by resolvers.
            if re.fullmatch(r'(?:0x[0-9a-f]+|[0-9]+)(?:\.(?:0x[0-9a-f]+|[0-9]+)){0,3}', host):
                return False
            if '.' not in host or host.endswith(('.localhost', '.local', '.internal', '.home.arpa')):
                return False
            host.encode('idna')
            return True
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        return ip.is_global and not ip.is_multicast and not ip.is_reserved
    except (ValueError, UnicodeError):
        return False


def polling_ready(application):
    return bool(application is not None and getattr(application, 'running', False)
                and getattr(getattr(application, 'updater', None), 'running', False))


# Hash a fixed set of public source files, never environment values, private
# dictionaries, runtime data, or arbitrary directory contents. No network.
FINGERPRINT_FILES = (
    "app.py", "handlers.py", "space_app.py", "runtime_safety.py",
    "runtime_diagnostics.py", "subtitle_service.py", "subtitle_providers.py",
    "subtitle_download.py", "providers.py", "movie_search_service.py",
    "movie_metadata.py", "movie_telegram.py", "video_duration.py",
    "long_audio.py", "requirements.txt", "README.md",
)


def compute_source_fingerprint(root=None):
    root = Path(__file__).resolve().parent if root is None else Path(root).resolve()
    digest = hashlib.sha256(b"Subot public source fingerprint v1\0")
    try:
        for name in sorted(FINGERPRINT_FILES):
            path = root / name
            if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(root):
                return None
            with path.open("rb") as stream:
                data = stream.read(2 * 1024 * 1024 + 1)
            if len(data) > 2 * 1024 * 1024:
                return None
            digest.update(name.encode("ascii") + b"\0" + hashlib.sha256(data).digest())
    except (OSError, ValueError, RuntimeError):
        return None
    return digest.hexdigest()


@functools.lru_cache(maxsize=1)
def source_fingerprint():
    # Capture once per process; main() primes the cache before polling.
    return compute_source_fingerprint() or "unavailable"


# Keep the deployment target in sync with README metadata, Docker and CI.
TARGET_PYTHON = (3, 11)

def python_runtime(version=None):
    version = sys.version_info if version is None else version
    actual = tuple(version[:3])
    return ".".join(str(part) for part in actual), actual[:2] == TARGET_PYTHON


def telegram_builder(builder):
    """Configure PTB's separate polling and ordinary API connections.

    No new network client, proxy, or application-level upload retries.
    Preserve the existing concurrent update limit.
    """
    return (builder.concurrent_updates(4)
            .get_updates_connect_timeout(15)
            .get_updates_read_timeout(20)
            .connect_timeout(15)
            .read_timeout(30)
            .write_timeout(30)
            .media_write_timeout(120)
            .pool_timeout(15))


def run_telegram_polling(application, allowed_updates):
    # PTB handles reconnection after startup. Bound bootstrap retries; do
    # not start a second poller or drop pending updates during recovery.
    return application.run_polling(allowed_updates=allowed_updates,
                                   timeout=30, bootstrap_retries=3,
                                   drop_pending_updates=False)


def report_polling_error(update, error, logger):
    """Distinguish transport failures without logging request contents.

    Only errors from polling (no update) are handled here. PTB owns its
    reconnect/backoff loop. Other errors remain with the normal handler.
    """
    from telegram.error import NetworkError, RetryAfter, Conflict, InvalidToken
    if update is not None:
        return False
    if isinstance(error, NetworkError):
        logger.warning("Telegram polling connection interrupted (%s); library manages reconnect",
                       type(error).__name__)
    elif isinstance(error, RetryAfter):
        logger.warning("Telegram polling rate limited; library manages backoff")
    elif isinstance(error, Conflict):
        logger.error("Telegram polling conflict; check that only one bot instance is active")
    elif isinstance(error, InvalidToken):
        logger.error("Telegram authentication failed; check server configuration")
    else:
        return False
    return True


# A dedicated structured event buffer, not a logging handler. Never retain raw
# LogRecords, exceptions, requests, filenames, titles, transcript text or IDs.
_EVENT_SOURCES = frozenset(("subdl","subsource","wyzie","opensubtitles","podnapisi",
                            "tmdb","omdb","video","telegram"))
_EVENT_STAGES = frozenset(("search","download","metadata","duration","transcribe",
                           "translate","delivery","polling","processing"))
_EVENT_STATES = frozenset(("ok","partial","no_valid_results","auth_error","rate_limited",
                           "provider_error","internal_error","failed","fallback","blocked"))
_EVENT_DETAILS = frozenset(("http","redirect","tls","dns","timeout","invalid_json",
    "transport_or_json","transport","schema","size","auth","quota","rejected_link",
    "candidate","candidate_changed","wrong_movie","wrong_subtitle","wrong_language",
    "ambiguous_link","ambiguous_movie","search_rejected","http_encoding","subtitle_encoding",
    "language","content","cue","timing","cue_order","cue_limit","archive_limit","unsafe_archive",
    "ambiguous_archive","no_valid_srt","invalid_archive","pagination_unknown",
    "pagination_inconsistent","page_limit","internal","unspecified","missing_credential",
    "duration_policy","metadata_unavailable","cpu_fallback"))
_EVENT_DETAIL_RE = re.compile(r"([a-z_]+)(?: HTTP ([1-5][0-9]{2}))?")


class RuntimeEvents:
    """Fixed vocabulary, bounded process-local data, safe for concurrent tasks."""
    def __init__(self, capacity=200):
        if type(capacity) is not int or not 1 <= capacity <= 200:
            raise ValueError("Invalid diagnostic capacity")
        self._events = deque(maxlen=capacity)
        self._lock = Lock()
        self._total = 0

    def record(self, source, stage, state, *, detail="", elapsed=None, count=None):
        if not all(type(x) is str for x in (source, stage, state)):
            return
        if source not in _EVENT_SOURCES or stage not in _EVENT_STAGES or state not in _EVENT_STATES:
            return
        # Reconstruct the detail from a known code and validated integer, not
        # arbitrary strings. Unknown input cannot enter the report.
        match = _EVENT_DETAIL_RE.fullmatch(detail) if type(detail) is str and len(detail) <= 48 else None
        code = match.group(1) if match and match.group(1) in _EVENT_DETAILS else ""
        if code and match.group(2):
            code += " HTTP " + str(int(match.group(2)))
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        row = f"{stamp} | {source} | {stage} | {state}"
        if code:
            row += " | " + code
        if type(count) is int and 0 <= count <= 10000000:
            row += f" | count={count}"
        if type(elapsed) in (int,float) and 0 <= elapsed <= 86400 and math.isfinite(elapsed):
            row += f" | elapsed={elapsed:.2f}s"
        with self._lock:
            self._events.append(row)
            self._total += 1

    def report(self):
        with self._lock:
            rows, total = tuple(self._events), self._total
        version, expected = python_runtime()
        header = ("Subot structured runtime report (UTC)\n"
                  "Process-local only; not the full server log. No user content or credentials.\n"
                  f"Python: {version}; target 3.11; match={expected}\n"
                  f"Public source fingerprint v1: {source_fingerprint()}\n"
                  f"Events retained: {len(rows)}; total since process start: {total}\n"
                  "source | stage | outcome | optional fixed code and metrics\n")
        return header + "\n".join(rows) + "\n"


runtime_events = RuntimeEvents()
_report_lock = Lock()
_last_report = None


async def runtime_report_command(update, context):
    """Private owner only, even if called without the Telegram router."""
    global _last_report
    try:
        owner = owner_id(os.getenv("BOT_OWNER_ID"))
    except ValueError:
        return
    if (owner is None or getattr(getattr(update,"effective_user",None),"id",None) != owner
            or getattr(getattr(update,"effective_chat",None),"type",None) != "private"
            or not getattr(update,"message",None)):
        return
    now = monotonic()
    with _report_lock:
        limited = _last_report is not None and now - _last_report < 30
        if not limited:
            _last_report = now
    if limited:
        await update.message.reply_text("يمكن طلب تقرير التشغيل مرة كل 30 ثانية.")
        return
    with BytesIO(runtime_events.report().encode("utf-8")) as document:
        await update.message.reply_document(document=document, filename="subot-runtime-report.txt",
            caption="تقرير تشغيل آمن — الأحداث منذ آخر تشغيل للبوت، وليس سجل السيرفر الكامل.")
