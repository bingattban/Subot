"""Local access policy and log sanitization; no content or task-duration filtering."""
import functools
import asyncio
import zipfile
import hashlib
from pathlib import Path
from collections import deque
from datetime import datetime, timezone, timedelta
from io import BytesIO
from threading import Lock, Thread, Event
from time import monotonic
import math
import ipaddress
import logging
import os
import re
import sys
import socket
import ssl
from urllib.error import HTTPError as UrllibHTTPError
from urllib.parse import urlsplit, quote, quote_plus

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
                    'OPENSUBTITLES_API_KEY', 'OPENSUBTITLES_USERNAME', 'OPENSUBTITLES_PASSWORD',
                    'SUBOT_CLOUDFLARE_TOKEN', 'SUBOT_CLOUDFLARE_URL',
                    'SUBOT_BROWSER_TOKEN', 'SUBOT_BROWSER_URL', 'SUBOT_BROWSER_MEDIA_MAP'):
            value = os.getenv(key, '').strip()
            if value:
                message = message.replace(value, '[REDACTED]')
        message = _TOKEN.sub('[REDACTED]', message)
        message = _HF.sub('[REDACTED]', message)
        message = _AUTH.sub(r'\1[REDACTED]', message)
        return _QUERY.sub(r'\1[REDACTED]', message)


class RuntimeNoiseFilter(logging.Filter):
    """Handler-side protection against libraries resetting their logger levels."""
    def filter(self, record):
        name = record.name
        return not (isinstance(name, str)
                    and (name == "argostranslate" or name.startswith("argostranslate."))
                    and record.levelno < logging.WARNING)


def configure_logging(level):
    logging.basicConfig(level=level)
    for handler in logging.getLogger().handlers:
        if handler is not _runtime_log:
            handler.setFormatter(SecretFormatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s'))
        if not any(isinstance(f, RuntimeNoiseFilter) for f in handler.filters):
            handler.addFilter(RuntimeNoiseFilter())
    install_runtime_log_capture()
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


def processing_profile(beam, batch, mode=None):
    """Resolve opt-in ASR settings once at service initialization.

    Keep the existing model, translation routes and resource policy.
    The returned beam/batch values already participate in decoder keys.
    """
    if mode is None:
        mode = os.getenv("SUBOT_PROCESSING_MODE", "standard")
    if mode not in ("standard", "fast", "quality"):
        logging.getLogger(__name__).warning(
            "Invalid SUBOT_PROCESSING_MODE; using standard")
        mode = "standard"
    if mode == "fast":
        return mode, min(beam, 2), batch
    if mode == "quality":
        return mode, max(beam, 5), 0
    return mode, beam, batch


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
# Mirror the full reviewed publishing manifest. CI checks equality with MANAGED.
FINGERPRINT_FILES = (
    ".dockerignore", ".gitattributes", "Dockerfile", "README.md",
    "app.py", "asr_metrics.py", "browser_client.py", "caption_workflow.py", "cloudflare_core.py",
    "config.py", "corpus_setup.py", "handlers.py", "job_status.py", "language_policy.py",
    "long_audio.py", "long_video.py", "long_video_acquisition.py", "long_video_decode.py",
    "long_video_delivery.py", "media_archive.py", "media_local.py", "media_manifest.py", "media_html5.py", "media_structured.py", "media_hls.py", "media_dash.py", "subtitle_discovery.py", "media_budget.py", "media_contracts.py", "media_security.py", "media_dns.py", "media_qualification.py", "media_resolver.py", "media_transport.py", "media_workspace.py", "movie_metadata.py", "movie_search_cache.py", "movie_search_service.py",
    "movie_telegram.py", "nllb_engine.py", "nllb_setup.py", "opensubtitles_memory.py",
    "opus_engine.py", "opus_setup.py", "packages.txt", "persistent_memory.py",
    "personal_glossary.py", "providers.py", "requirements-opus.txt", "requirements.txt",
    "resume_store.py", "runtime_diagnostics.py", "runtime_safety.py", "smart_audio.py",
    "space_app.py", "storage_paths.py", "strict_glossary.py", "subtitle_download.py", "subtitle_providers.py",
    "subtitle_quality.py", "subtitle_service.py", "tools/build_opensubtitles.py", "tools/prepare_nllb_model.py",
    "tools/prepare_opus_model.py", "tools/relay_preflight.py", "translation_capability.py", "translation_memory.py", "video_duration.py",
    "video_selection.py", "zero_gpu.py",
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
_EVENT_SOURCES = frozenset(("subdl","subsource","wyzie","opensubtitles","podnapisi","subtis",
                            "tmdb","omdb","video","telegram","subtitle","movie"))
_EVENT_STAGES = frozenset(("search","download","metadata","duration","transcribe",
                           "translate","delivery","polling","processing","relay","relay_worker","job_timing","media_inspect","direct_search","cue_validation","job_stage_timing","job_failure_stage","output_validation"))
_EVENT_STATES = frozenset(("ok","partial","no_valid_results","auth_error","rate_limited",
                           "provider_error","internal_error","failed","fallback","blocked","cancelled"))
def metadata_failure_detail(error):
    """Bounded, fixed evidence for the report; never changes access policy.

    Inspect known exception types and their bounded wrapper chain. Recognize
    typed unsupported-extractor errors and two fixed observed source messages;
    never echo messages, URLs, or arbitrary exception attributes.
    """
    http_types = (UrllibHTTPError,)
    extractor_types = ()
    download_types = ()
    unsupported_types = ()
    try:
        from yt_dlp.networking.exceptions import HTTPError
        from yt_dlp.utils import ExtractorError, DownloadError
        http_types += (HTTPError,)
        extractor_types = (ExtractorError,)
        download_types = (DownloadError,)
    except ImportError:
        # Core diagnostics and lightweight offline tests need not import yt-dlp.
        pass

    try:
        from yt_dlp.utils import UnsupportedError
        unsupported_types = (UnsupportedError,)
    except ImportError:
        pass

    def status_detail(status):
        if type(status) is not int or not 400 <= status <= 599:
            return None
        code = ("metadata_access_denied" if status in (401, 403)
                else "metadata_not_found" if status in (404, 410)
                else "metadata_rate_limited" if status == 429
                else "metadata_server" if status >= 500 else "metadata_http")
        return f"{code} HTTP {status}"

    pending = [error]
    seen = set()
    reported = None
    for _ in range(8):
        if not pending:
            break
        current = pending.pop(0)
        if not isinstance(current, BaseException) or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, http_types):
            status = current.code if isinstance(current, UrllibHTTPError) else current.status
            detail = status_detail(status)
            if detail:
                return detail
        if isinstance(current, ssl.SSLError):
            return "metadata_tls"
        if isinstance(current, socket.gaierror):
            return "metadata_dns"
        if isinstance(current, TimeoutError):
            return "metadata_timeout"
        if isinstance(current, unsupported_types):
            # Keep looking for stronger typed transport/access evidence in wrappers.
            if reported is None:
                reported = "metadata_unsupported_extractor"
        if isinstance(current, extractor_types + download_types):
            # Only match the known, fixed source message, not arbitrary words
            # such as "deleted" in a URL or in an unrelated exception.
            message = getattr(current, "msg", None)
            if not isinstance(message, str) and current.args:
                message = current.args[0]
            if isinstance(message, str):
                if message in ("This video has been deleted and is no longer available.",
                               "[vk] This video has been deleted and is no longer available.",
                               "ERROR: [vk] This video has been deleted and is no longer available."):
                    reported = "metadata_reported_removed"
                if message.startswith(("Got HTTP Error 403 caused by Cloudflare anti-bot challenge;",
                                       "[generic] Got HTTP Error 403 caused by Cloudflare anti-bot challenge;",
                                       "ERROR: [generic] Got HTTP Error 403 caused by Cloudflare anti-bot challenge;")):
                    reported = "metadata_access_denied HTTP 403"
        if isinstance(current, extractor_types):
            pending.append(getattr(current, "cause", None))
        if isinstance(current, download_types):
            info = getattr(current, "exc_info", None)
            if isinstance(info, tuple) and len(info) == 3:
                pending.append(info[1])
        pending.extend((current.__cause__, current.__context__))
        pending = [item for item in pending if isinstance(item, BaseException)]
    return reported or "metadata_unavailable"


_EVENT_DETAILS = frozenset(("http","redirect","tls","dns","timeout","invalid_json",
    "transport_or_json","transport","schema","size","auth","quota","rejected_link",
    "candidate","candidate_changed","wrong_movie","wrong_subtitle","wrong_language",
    "ambiguous_link","ambiguous_movie","search_rejected","http_encoding","subtitle_encoding",
    "language","content","cue","timing","cue_order","cue_limit","archive_limit","unsafe_archive",
    "subtis_identity_missing","subtis_titles_incomplete","subtis_title_unmatched",
    "subtis_title_ambiguous","subtis_listing_partial",
    "ambiguous_archive","no_valid_srt","invalid_archive","pagination_unknown",
    "pagination_inconsistent","page_limit","internal","unspecified","missing_credential",
    "duration_policy","duration_unknown","duration_over_limit","duration_playlist",
    "duration_live","duration_probe_timeout","duration_probe_failed",
    "duration_size_exceeded","duration_incomplete_file","metadata_unavailable","cpu_fallback",
    "metadata_access_denied","metadata_not_found","metadata_rate_limited","metadata_server",
    "metadata_http","metadata_tls","metadata_dns","metadata_timeout","metadata_reported_removed",
    "relay_disabled","relay_invalid","disabled","invalid_request",
    "worker_route","worker_method","worker_auth","worker_content_type","worker_request",
    "worker_operation","worker_upstream","worker_timeout","worker_transport",
    "worker_upstream_redirect","worker_upstream_server","worker_upstream_other",
    "worker_schema","worker_size","worker_response",
    "ready_arabic","foreign_caption","audio_pipeline","resumed_delivery",
    "audio_transfer","audio_output_cache","audio_transcript_cache","audio_cpu_cache",
    "caption_format_unqualified",
    "discovery_incomplete", "candidate_missing", "candidate_available", "no_provider_configured",
    "candidate_download_failed", "candidate_download_partial", "delivery_failed",
    "delivery_cancelled", "attempt_limit_reached", "candidate_attempts_skipped",
    "candidate_attempts_exhausted",
    "caption_validated", "caption_no_file", "caption_no_valid_output",
    "caption_download_failed", "caption_conversion_timeout", "caption_conversion_failed",
    "output_files_ready", "output_files_invalid", "delivery_outbox_failed",
    "delivery_ack_failed", "delivery_finalize_failed",
    "translation_route_unavailable", "translation_unknown_language",
    "translation_first_leg_failed", "translation_first_leg_invalid",
    "translation_second_leg_failed", "translation_second_leg_invalid",
    "translation_arabic_invalid", "translation_neural_leg_rejected",
    "audio_cache_failed", "audio_acquisition_failed", "audio_duration_failed",
    "audio_decode_failed", "audio_translation_failed", "audio_output_failed",
    "audio_cache_write_failed", "long_output_invalid", "long_outbox_failed",
    "metadata_identity_mismatch", "metadata_no_media", "metadata_unsupported_extractor",
    "caption_inventory_empty", "caption_candidates_exhausted", "caption_search_failed",
    "metadata_alternative_offered",
    "candidate_shape_invalid", "candidate_id_missing", "candidate_duplicate",
    "translation_input_failed", "translation_input_invalid", "translation_cache_failed",
    "translation_processing_failed", "translation_output_failed", "translation_cache_write_failed",
    "translation_batch_invalid", "translation_output_empty", "translation_output_ready",
    "audio_decode_pipeline", "audio_media_independent", "audio_media_combined",
    "audio_media_multiple_tracks", "audio_media_unknown",
    "audio_selector_disabled", "audio_selector_unchanged", "audio_selector_legacy", "audio_selector_smart",
    "gpu_ticket_failed", "gpu_client_init_failed", "gpu_request_failed",
    "gpu_request_ok", "gpu_result_rejected", "gpu_cooldown_skip",
    "gpu_worker_unavailable", "gpu_worker_audio_failed", "gpu_worker_inference_failed",
    "cue_order_overlap", "cue_order_span", "cue_order_neighbor",
    "cue_order_budget", "cue_order_remaining", "cue_interval_invalid",
    "cue_text_empty", "cue_order_repaired",
    "job_stage_queued", "job_stage_validate", "job_stage_metadata",
    "job_stage_arabic", "job_stage_foreign", "job_stage_download",
    "job_stage_model", "job_stage_transcribe", "job_stage_prepare_translation",
    "job_stage_translate", "job_stage_output", "job_stage_cache", "job_stage_send"))
_EVENT_DETAIL_RE = re.compile(r"([a-z_]+)(?: HTTP ([1-5][0-9]{2}))?")


class RuntimeEvents:
    """Fixed vocabulary, bounded process-local data, safe for concurrent tasks."""
    def __init__(self, capacity=200):
        if type(capacity) is not int or not 1 <= capacity <= 200:
            raise ValueError("Invalid diagnostic capacity")
        self._events = deque(maxlen=capacity)
        self._lock = Lock()
        self._total = 0

    def record(self, source, stage, state, *, detail="", elapsed=None, count=None, byte_count=None, audio_seconds=None, audio_inventory=None):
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
        if type(byte_count) is int and 0 <= byte_count <= 2**40:
            row += f" | bytes={byte_count}"
        if type(audio_seconds) in (int,float) and 0 < audio_seconds <= 86400 and math.isfinite(audio_seconds):
            row += f" | audio_seconds={audio_seconds:.3f}"
        if (source == "video" and stage == "metadata"
                and code in ("audio_selector_disabled", "audio_selector_unchanged",
                             "audio_selector_legacy", "audio_selector_smart")
                and type(audio_inventory) is tuple and len(audio_inventory) == 3
                and all(type(n) is int and 0 <= n <= 512 for n in audio_inventory)
                and sum(audio_inventory) <= 512):
            independent, combined, unknown = audio_inventory
            row += f" | independent={independent} combined={combined} unknown={unknown}"
        if type(elapsed) in (int,float) and 0 <= elapsed <= 86400 and math.isfinite(elapsed):
            row += f" | elapsed={elapsed:.2f}s"
        with self._lock:
            now = monotonic()
            self._purge_locked(now)
            self._events.append((now, row))
            self._total += 1

    def _purge_locked(self, now):
        while self._events and now - self._events[0][0] >= LOG_RETENTION_SECONDS:
            self._events.popleft()

    def purge(self):
        with self._lock:
            self._purge_locked(monotonic())

    @staticmethod
    def _summarize_rows(rows):
        # Count retained diagnostic events, not requests, candidates or jobs.
        # Read only the validated state column; never aggregate detail text.
        counts = {state: 0 for state in sorted(_EVENT_STATES)}
        for row in rows:
            fields = row.split(" | ", 4)
            if len(fields) >= 4 and fields[3] in counts:
                counts[fields[3]] += 1
        return counts

    def outcome_counts(self):
        """Fresh, bounded snapshot of retained events, without user data."""
        with self._lock:
            self._purge_locked(monotonic())
            rows = tuple(row for _, row in self._events)
        return self._summarize_rows(rows)

    def report(self):
        with self._lock:
            self._purge_locked(monotonic())
            rows, total = tuple(row for _, row in self._events), self._total
        counts = self._summarize_rows(rows)
        summary = ", ".join(f"{state}={count}" for state, count in counts.items())
        version, expected = python_runtime()
        header = ("Subot structured runtime report (UTC)\n"
                  "Process-local only; last 6 hours; not the full server log. No user content or credentials.\n"
                  f"Python: {version}; target 3.11; match={expected}\n"
                  f"Public source fingerprint v1: {source_fingerprint()}\n"
                  f"Events retained: {len(rows)}; total since process start: {total}\n"
                  "Retained event outcomes (not jobs; multiple events per request): " + summary + "\n"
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
            caption="تقرير تشغيل آمن — آخر 200 حدث خلال 6 ساعات كحد أقصى، وليس سجل السيرفر الكامل.")


# /logs retains formatted Python log records only, not raw LogRecords or
# stdout/stderr from native libraries and the hosting platform.
LOG_RETENTION_SECONDS = 6 * 60 * 60
LOG_MAX_BYTES = 16 * 1024 * 1024
LOG_MAX_RECORDS = 50000
LOG_MAX_RECORD_BYTES = 128 * 1024
ADEN_TIME = timezone(timedelta(hours=3))
# Remove URL contents (including path-based signatures and user media URLs).
_LOG_URL = re.compile(r"(?i)(?:https?|ftp)://[^\s<>\"']+")
_LOG_ENCODED_URL = re.compile(r"(?i)(?:https?|ftp)%3a%2f%2f[^\s<>\"']+")
_LOG_CREDENTIAL = re.compile(
    r"""(?i)(["']?\b(?:authorization|proxy-authorization|cookie|set-cookie|x-api-key|api[-_]?key|"""
    r"""access[-_]?token|refresh[-_]?token|password|passwd|secret|signature|sig|token|tok|auth|key)\b["']?\s*[:=]\s*)"""
    r"""(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\r\n,;}\]]+)""")
_SECRET_ENV_NAME = re.compile(r"(?i)(token|password|passwd|secret|api_?key|access_?key|authorization|cookie|credential|private_?key)")
# Limit captured logger names to code-like module names, never arbitrary strings.
_LOGGER_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,100}")


class ArchiveFormatter(SecretFormatter):
    def formatTime(self, record, datefmt=None):
        return datetime.fromtimestamp(record.created, ADEN_TIME).isoformat(timespec="milliseconds")

    def format(self, record):
        # Copy the record so our archive-only sanitization cannot alter stdout.
        copied = logging.makeLogRecord(record.__dict__.copy())
        if not isinstance(copied.name, str) or not _LOGGER_NAME.fullmatch(copied.name):
            copied.name = "unknown"
        # SecretFormatter covers configured provider credentials and known token
        # formats. Also cover other explicitly secret-named environment values,
        # their URL encodings, URLs in exception messages and header assignments.
        message = super().format(copied)
        values = set()
        for name, value in os.environ.items():
            if _SECRET_ENV_NAME.search(name) and value.strip():
                value = value.strip()
                values.update((value, quote(value, safe=""), quote_plus(value, safe="")))
        for value in sorted(values, key=lambda value: (-len(value), value)):
            message = message.replace(value, "[REDACTED]")
        message = _LOG_URL.sub("[URL REDACTED]", message)
        message = _LOG_ENCODED_URL.sub("[URL REDACTED]", message)
        return _LOG_CREDENTIAL.sub(r"\1[REDACTED]", message)


class RollingRuntimeLog(logging.Handler):
    """Bounded six-hour in-memory archive. Never writes a file on the server."""
    def __init__(self, *, clock=monotonic, max_bytes=LOG_MAX_BYTES,
                 max_records=LOG_MAX_RECORDS, max_record_bytes=LOG_MAX_RECORD_BYTES):
        super().__init__(logging.NOTSET)
        if not (0 < max_record_bytes <= max_bytes <= LOG_MAX_BYTES and
                0 < max_records <= LOG_MAX_RECORDS):
            raise ValueError("Invalid runtime log bounds")
        self._clock = clock
        self._max_bytes = max_bytes
        self._max_records = max_records
        self._max_record_bytes = max_record_bytes
        self._rows = deque()
        self._bytes = 0
        self._dropped = 0
        self._truncated = 0
        self._format_errors = 0
        self._archive_lock = Lock()
        self.setFormatter(ArchiveFormatter("%(asctime)s | %(levelname)s | %(name)s | %(message)s"))
        self.addFilter(RuntimeNoiseFilter())

    def _remove_oldest(self):
        _, data = self._rows.popleft()
        self._bytes -= len(data)

    def _purge_locked(self, now):
        while self._rows and now - self._rows[0][0] >= LOG_RETENTION_SECONDS:
            self._remove_oldest()

    def purge(self):
        with self._archive_lock:
            self._purge_locked(self._clock())

    def emit(self, record):
        try:
            # Sanitization is performed before retention; never store the
            # original message, arguments, traceback or LogRecord.
            data = (self.format(record) + "\n").encode("utf-8", errors="replace")
            truncated = len(data) > self._max_record_bytes
            if truncated:
                marker = b"\n[record truncated]\n"
                if self._max_record_bytes <= len(marker):
                    data = marker[:self._max_record_bytes]
                else:
                    data = data[:self._max_record_bytes-len(marker)].decode("utf-8", errors="ignore").encode("utf-8") + marker
            with self._archive_lock:
                now = self._clock()
                self._purge_locked(now)
                if truncated:
                    self._truncated += 1
                while self._rows and (self._bytes + len(data) > self._max_bytes or
                                      len(self._rows) >= self._max_records):
                    self._remove_oldest()
                    self._dropped += 1
                self._rows.append((now, data))
                self._bytes += len(data)
        except Exception:
            # Logging failures must never interrupt a job or print unsanitized
            # records through logging.Handler.handleError.
            with self._archive_lock:
                self._format_errors += 1

    def snapshot(self):
        with self._archive_lock:
            self._purge_locked(self._clock())
            return (tuple(data for _, data in self._rows), self._dropped,
                    self._truncated, self._format_errors)

    def zip_snapshot(self):
        rows, dropped, truncated, errors = self.snapshot()
        stamp = datetime.now(ADEN_TIME)
        header = (
            "Subot Python runtime log\n"
            f"Exported: {stamp.isoformat(timespec='seconds')} (Asia/Aden, UTC+03:00)\n"
            "Retention: at most 6 hours, process memory only; reset on process restart.\n"
            "Scope: Python log records reaching the root logger after capture begins; "
            "not the Hugging Face build log or native stdout/stderr.\n"
            f"Public source fingerprint v1: {source_fingerprint()}\n"
            f"Records retained: {len(rows)}\n"
            f"Capacity evictions since process start: {dropped}\n"
            f"Oversized records truncated since process start: {truncated}\n"
            f"Capture errors since process start: {errors}\n"
            "If any loss counter is nonzero, the complete six-hour history is not guaranteed.\n"
            "Argos INFO/DEBUG intentionally excluded (verbose translation internals); "
            "application stages and warnings/errors retained.\n"
            "Known secrets and URLs redacted; review before sharing.\n\n"
        ).encode("utf-8")
        document = BytesIO()
        try:
            with zipfile.ZipFile(document, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=3) as archive:
                with archive.open("subot-runtime.log", "w") as member:
                    member.write(header)
                    for row in rows:
                        member.write(row)
            document.seek(0)
            return document, stamp.strftime("Subot-Logs-%Y%m%d-%H%M%S.zip")
        except BaseException:
            document.close()
            raise


_runtime_log = RollingRuntimeLog()
_capture_lock = Lock()
_janitor = None
_janitor_stop = Event()
_logs_lock = Lock()
_logs_last = None
_logs_active = False


def _purge_runtime_logs(stop, archive, events):
    # Also expire the smaller structured /report buffer when no jobs run.
    # Purge during idle periods, not merely when a user requests a report.
    while not stop.wait(1):
        archive.purge()
        events.purge()


def install_runtime_log_capture():
    """Idempotent; called once logging is configured, before service imports."""
    global _janitor
    with _capture_lock:
        root = logging.getLogger()
        if _runtime_log not in root.handlers:
            root.addHandler(_runtime_log)
        if _janitor is None or not _janitor.is_alive():
            _janitor_stop.clear()
            _janitor = Thread(target=_purge_runtime_logs,
                              args=(_janitor_stop, _runtime_log, runtime_events),
                              name="subot-log-expiry", daemon=True)
            _janitor.start()


def _release_log_export():
    global _logs_active
    with _logs_lock:
        _logs_active = False


def _discard_cancelled_log_export(task):
    """Keep the export slot occupied until an abandoned compression ends."""
    try:
        document, _ = task.result()
        document.close()
    except (Exception, asyncio.CancelledError):
        # Retrieve the worker outcome without recording raw errors or content.
        pass
    finally:
        _release_log_export()


async def runtime_logs_command(update, context):
    """Send a fresh in-memory ZIP only to the configured owner in private."""
    global _logs_last, _logs_active
    try:
        owner = owner_id(os.getenv("BOT_OWNER_ID"))
    except ValueError:
        return
    if (owner is None or getattr(getattr(update, "effective_user", None), "id", None) != owner
            or getattr(getattr(update, "effective_chat", None), "type", None) != "private"
            or not getattr(update, "message", None)):
        return
    with _logs_lock:
        now = monotonic()
        limited = _logs_active or (_logs_last is not None and now - _logs_last < 30)
        if not limited:
            _logs_active = True
            _logs_last = now
    if limited:
        await update.message.reply_text("يمكن طلب السجل مرة كل 30 ثانية، ولا يمكن إرسال سجلين في الوقت نفسه.")
        return
    release_here = True
    try:
        # Cancelling to_thread does not stop an already-running OS thread.
        # Shield its task; if the command is cancelled during compression,
        # transfer ownership of the export slot and document to its callback.
        worker = asyncio.create_task(asyncio.to_thread(_runtime_log.zip_snapshot))
        try:
            document, filename = await asyncio.shield(worker)
        except asyncio.CancelledError:
            release_here = False
            worker.add_done_callback(_discard_cancelled_log_export)
            raise
        with document:
            await update.message.reply_document(
                document=document, filename=filename,
                caption="سجل تشغيل Subot — آخر 6 ساعات كحد أقصى وقت أخذ اللقطة. ملف ZIP قابل للتحميل. لا يُحفظ على قرص السيرفر.")
    finally:
        if release_here:
            _release_log_export()
