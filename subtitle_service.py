import os
import re
import time
import hashlib
from copy import deepcopy
import json
from importlib.metadata import version, PackageNotFoundError
import logging
import shutil
import subprocess
from threading import Thread, RLock, local
from contextvars import ContextVar, Token
from typing import Optional, Dict, List, Tuple, Callable, Any
from pathlib import Path

import yt_dlp
from faster_whisper import WhisperModel
import argostranslate.package
import argostranslate.translate
from langdetect import detect

from translation_memory import TranslationMemory
from personal_glossary import PersonalGlossary
from opensubtitles_memory import SubtitleCorpus
from corpus_setup import CorpusSetup, default_corpus_path
from opus_engine import OpusEngine
from opus_setup import OpusSetup, default_opus_path
from nllb_engine import NllbEngine, LANGS
from nllb_setup import NllbSetup, default_nllb_path
from itertools import islice
from video_duration import (VideoDurationError, require_video_info, require_duration, check_audio_duration,
                            direct_probe_metadata, DIRECT_PROBE_MAX_BYTES, DIRECT_PROBE_RESERVE_BYTES, missing_duration)
from video_selection import candidate_from_info
from media_resolver import DiscoveryRequest, resolve_primary
from subtitle_discovery import InventoryFailure, collect_primary_captions
from browser_client import BrowserSettings, resolve_candidates
from smart_audio import LEGACY_FORMAT, smart_audio_enabled, smart_audio_format, audio_inventory_counts, inspect_local_audio
from subtitle_quality import timing_parts, context_groups, usable_translation, TRANSLATION_VALIDATION_REVISION
from long_audio import LongAudio, ChunkFallbackError
from long_video import LongVideoWindows, RATE
from long_video_decode import decode_window
from long_video_acquisition import (choose_acquisition, ensure_space, verify_download,
                                    normalize_complete_audio)
from zero_gpu import PROFILE as GPU_PROFILE, CHUNK_SECONDS as GPU_CHUNK_SECONDS
from resume_store import ResumeStore, default_path, digest
from runtime_safety import public_url_syntax, read_env_int, runtime_events, processing_profile
from storage_paths import default_memory_path

logger = logging.getLogger(__name__)

ProgressCallback = Optional[Callable[[Dict[str, Any]], None]]

# معرّف المهمة الحالية ينتقل تلقائياً إلى asyncio.to_thread عبر ContextVars.
_CURRENT_JOB_ID: ContextVar[Optional[str]] = ContextVar(
    "subtitle_current_job_id",
    default=None,
)

_TRANSLATION_SOURCES = ContextVar("translation_sources", default=None)

def _used_source(name):
    sources = _TRANSLATION_SOURCES.get()
    if sources is not None:
        sources.add(name)

COMMON_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,image/apng,*/*;q=0.8"
    ),
    "Accept-Language": "en-US,en;q=0.9,ar;q=0.8",
    "Sec-Fetch-Mode": "navigate",
    "Connection": "keep-alive",
}


class NoVideoMetadata(RuntimeError):
    pass


class SubtitleService:
    def __init__(
        self,
        whisper_model: str = "small",
        temp_dir: str = "temp",
        cache_ttl: int = 10800,
    ):
        self.whisper_model_name = whisper_model
        self.whisper_threads = max(1, read_env_int("WHISPER_CPU_THREADS", 2))
        self.whisper_beam = max(1, read_env_int("WHISPER_BEAM_SIZE", 5))
        # Batched inference is opt-in: it changes context behaviour and memory use.
        self.whisper_batch_size = read_env_int("WHISPER_BATCH_SIZE", 0)
        if not 0 <= self.whisper_batch_size <= 8:
            self.whisper_batch_size = 0
        self.context_translation = os.getenv("CONTEXT_TRANSLATION", "1") != "0"
        # Fixed for the lifetime of this service, including resumed jobs.
        # Use the effective values everywhere, including ASR cache keys.
        self.processing_mode, self.whisper_beam, self.whisper_batch_size = processing_profile(
            self.whisper_beam, self.whisper_batch_size)
        self.use_glossary = os.getenv("USE_GLOSSARY", "0") == "1"
        self.hotwords = os.getenv("WHISPER_HOTWORDS", "").strip()
        self.model_revision = os.getenv("MODEL_REVISION", "1")
        self.whisper_revision = os.getenv("WHISPER_MODEL_REVISION", "1")
        self.local_argos_path = os.getenv("ARGOS_MODEL_FILE", "").strip()
        self._local_argos_installed = False
        self.local_argos_revision = "none"
        if self.local_argos_path:
            model_file = Path(self.local_argos_path)
            if model_file.suffix != ".argosmodel" or not model_file.is_file():
                raise ValueError("ARGOS_MODEL_FILE must point to a trusted local .argosmodel file")
            digest = hashlib.sha256()
            with model_file.open("rb") as model_stream:
                for chunk in iter(lambda: model_stream.read(1024 * 1024), b""):
                    digest.update(chunk)
            self.local_argos_revision = digest.hexdigest()
        self.personal_glossary = PersonalGlossary(Path(__file__).with_name("personal_glossary.json"))
        corpus_path = os.getenv("OPENSUBTITLES_DB", str(default_corpus_path()))
        corpus_enabled = os.getenv("USE_OPENSUBTITLES", "1") != "0"
        self.subtitle_corpus = SubtitleCorpus(corpus_path if corpus_enabled else None)
        self.corpus_setup = CorpusSetup(corpus_path, enabled=corpus_enabled,
                                       automatic=os.getenv("AUTO_OPENSUBTITLES", "1") != "0")
        opus_path = os.getenv("OPUS_MT_DIR", str(default_opus_path()))
        opus_enabled = os.getenv("USE_OPUS_MT", "1") != "0"
        self.opus = OpusEngine(opus_path, threads=self.whisper_threads) if opus_enabled else OpusEngine()
        self.opus_setup = OpusSetup(opus_path, enabled=opus_enabled,
                                    automatic=os.getenv("AUTO_OPUS_MT", "1") != "0",
                                    threads=self.whisper_threads)
        nllb_enabled = os.getenv("USE_NLLB", "0") == "1"
        nllb_path = os.getenv("NLLB_DIR", str(default_nllb_path()))
        self.nllb = NllbEngine(nllb_path if nllb_enabled else None, threads=self.whisper_threads)
        self.nllb_setup = NllbSetup(nllb_path, enabled=nllb_enabled,
                                    automatic=os.getenv("AUTO_NLLB", "1") != "0", threads=self.whisper_threads)
        self.opus_batch_size = 16
        self._opus_fallback = False
        self._metadata = {}
        self._ready_routes = {}
        self._cache_lock = RLock()
        self.temp_dir = Path(temp_dir)
        self.cache_dir = self.temp_dir / "cache"
        self.jobs_dir = self.temp_dir / "jobs"
        self.cache_ttl = cache_ttl
        # Long audio is decoded one interval at a time; no overall time limit.
        self.long_audio_enabled = os.getenv("WHISPER_LONG_AUDIO", "1") != "0"
        data = Path("/data")
        default_checkpoints = (data / "subot" / "asr_checkpoints"
            if data.is_dir() and os.path.ismount(data) and os.access(data, os.W_OK)
            else self.temp_dir / "asr_checkpoints")
        checkpoint_root = os.getenv("WHISPER_CHECKPOINT_DIR", str(default_checkpoints))
        self.long_audio = LongAudio(checkpoint_root)
        self.gpu_audio = LongAudio(Path(checkpoint_root) / "gpu", chunk_seconds=GPU_CHUNK_SECONDS)
        self.zero_gpu = None  # attached only by the Gradio entrypoint
        self.resume_store = ResumeStore(os.getenv("RESUME_DB", str(default_path(self.temp_dir)))
                                        if os.getenv("USE_RESUME", "1") != "0" else None)

        # يتم تحميل Whisper وبيانات Argos عند الحاجة فقط.
        self._whisper_model = None
        self._available_packages = None

        # أقفال خفيفة لتهيئة الموارد المشتركة مرة واحدة فقط.
        self._whisper_lock = RLock()
        self._argos_lock = RLock()

        # كل Thread يحصل على كائن مترجم Argos خاص به.
        # هذا يسمح لمهمتين بالترجمة معاً دون مشاركة كائن مترجم واحد.
        self._translator_local = local()

        # ذاكرة ترجمة سريعة لمدة مساوية لمدة الكاش الأساسية (3 ساعات افتراضياً).
        glossary_path = Path(__file__).with_name("translation_glossary.json")
        self.glossary_revision = hashlib.sha256(glossary_path.read_bytes()).hexdigest() if glossary_path.exists() else "none"
        try:
            argos_version = version("argostranslate")
        except PackageNotFoundError:
            argos_version = "unknown"
        self.argos_version = argos_version
        memory_namespace = self._memory_namespace(self.opus.revision)
        memory_path = os.getenv("TRANSLATION_MEMORY_DB", str(default_memory_path(self.temp_dir)))
        if os.getenv("PERSIST_TRANSLATION_MEMORY", "1") == "0":
            memory_path = None
        self.translation_memory = TranslationMemory(
            glossary_path=str(glossary_path),
            ttl_seconds=self.cache_ttl,
            max_entries=20000,
            persistent_path=memory_path,
            namespace=memory_namespace,
        )

        self.temp_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir.mkdir(parents=True, exist_ok=True)

        # عند إعادة تشغيل الـ Space لا توجد مهام قديمة فعالة،
        # لذلك نحذف فقط مجلدات العمل المتروكة من التشغيل السابق.
        shutil.rmtree(self.jobs_dir, ignore_errors=True)
        self.jobs_dir.mkdir(parents=True, exist_ok=True)

        self._purge_expired_cache()
        self.long_audio.purge()
        self.gpu_audio.purge()
        self._start_cache_cleaner()

    # ------------------------- Progress -------------------------

    def _emit_progress(
        self,
        progress_callback: ProgressCallback,
        stage: str,
        percent: float,
        current: Optional[float] = None,
        total: Optional[float] = None,
        message: Optional[str] = None,
        engines=(),
    ):
        """
        إرسال تحديث تقدم اختياري إلى الطبقة المستدعية.

        callback دالة عادية Sync لأن عمليات الخدمة تعمل غالباً داخل
        asyncio.to_thread. طبقة Telegram ستقوم لاحقاً بتحويل هذه الأحداث
        إلى تحديثات رسائل بشكل آمن.
        """
        if not progress_callback:
            return

        try:
            safe_percent = max(0, min(100, int(round(percent))))
            payload: Dict[str, Any] = {
                "stage": stage,
                "percent": safe_percent,
            }

            if current is not None:
                payload["current"] = current

            if total is not None:
                payload["total"] = total

            if message:
                payload["message"] = message

            if stage == "cache":
                engines = ("كاش الملفات",)
            if engines:
                payload["engines"] = tuple(sorted(engines))
            progress_callback(payload)

        except Exception as e:
            # فشل تحديث الواجهة لا يجب أن يوقف معالجة الفيديو.
            logger.debug(f"تعذر إرسال تحديث التقدم: {e}")

    def _format_progress_time(self, seconds: float) -> str:
        try:
            total_seconds = max(0, int(seconds))
        except (TypeError, ValueError):
            total_seconds = 0

        hours, remainder = divmod(total_seconds, 3600)
        minutes, secs = divmod(remainder, 60)

        if hours:
            return f"{hours}:{minutes:02d}:{secs:02d}"

        return f"{minutes}:{secs:02d}"

    def _memory_namespace(self, opus_revision):
        return hashlib.sha256(repr((
            "subot-v11-context-boundaries" if self.nllb.revision == "off" else "subot-v11-context-boundaries:" + self.nllb.revision, opus_revision, self.argos_version, self.model_revision,
            self.local_argos_revision, self.personal_glossary.revision,
            self.glossary_revision, self.use_glossary, self.context_translation, TRANSLATION_VALIDATION_REVISION,
        )).encode("utf-8")).hexdigest()

    def opus_status(self):
        status = self.opus_setup.status()
        if self.opus.failed:
            status["state"] = "inference_failed"
        elif self.opus.supports("en"):
            status["state"] = "active"
        return status

    def nllb_status(self):
        status = self.nllb_setup.status()
        if self.nllb.failed:
            status["state"] = "inference_failed"
        elif self.nllb.supports("en"):
            status["state"] = "active"
        return status

    def _has_neural_route(self, source):
        return self.opus.supports(source) or self.nllb.supports(source)

    # ------------------------- Job isolation -------------------------

    def begin_job(self, job_id: str) -> Token:
        """
        بدء مساحة عمل مستقلة لمهمة واحدة.

        ContextVar تنتقل تلقائياً إلى asyncio.to_thread، لذلك كل دوال
        yt-dlp / Whisper / Argos داخل نفس طلب Telegram تستخدم مجلد المهمة
        نفسه حتى لو نُفذت في Threads مختلفة.
        """
        # Telegram allows only one active job; activate a new index between jobs,
        # never in the middle of a translation or cache write.
        corpus_status = self.corpus_setup.status()
        if (corpus_status["state"] == "ready"
                and self.subtitle_corpus.revision != corpus_status.get("revision", "off")):
            candidate = SubtitleCorpus(self.corpus_setup.path)
            if candidate.revision != "off":
                self.subtitle_corpus.close()
                self.subtitle_corpus = candidate
            else:
                candidate.close()
        if self.opus.revision == "off":
            candidate = self.opus_setup.candidate()
            if candidate is not None and candidate.supports("en"):
                self.translation_memory.switch_namespace(self._memory_namespace(candidate.revision))
                self.opus = candidate
                self._opus_fallback = False
        if self.nllb.revision == "off":
            candidate = self.nllb_setup.candidate()
            if candidate is not None and candidate.supports("en"):
                self.nllb = candidate
                self.translation_memory.switch_namespace(self._memory_namespace(self.opus.revision))
        # This flag belongs to one job, not the lifetime of the service.
        self._opus_fallback = False
        safe_job_id = re.sub(
            r"[^a-zA-Z0-9_-]",
            "",
            str(job_id or ""),
        )[:64]

        if not safe_job_id:
            safe_job_id = os.urandom(8).hex()

        job_root = self.jobs_dir / safe_job_id
        job_root.mkdir(
            parents=True,
            exist_ok=True,
        )

        return _CURRENT_JOB_ID.set(
            safe_job_id
        )

    def end_job(self, token: Token):
        """إنهاء سياق المهمة بعد اكتمال cleanup."""
        try:
            with self._cache_lock:
                self._metadata.pop(_CURRENT_JOB_ID.get(), None)
            _CURRENT_JOB_ID.reset(token)
        except Exception as e:
            logger.debug(
                "تعذر إعادة تعيين سياق المهمة: %s",
                e,
            )

    def _current_job_root(self) -> Optional[Path]:
        job_id = _CURRENT_JOB_ID.get()

        if not job_id:
            return None

        return self.jobs_dir / job_id

    def _normalize_url(self, url: str) -> str:
        if not url or not isinstance(url, str):
            return ""
        url = url.strip()
        if not re.match(r"^https?://", url, re.IGNORECASE):
            if "://" in url:
                return ""
            url = "https://" + url
        return url

    def _new_temp_dir(self, prefix: str) -> Path:
        job_root = self._current_job_root()

        # المسار الطبيعي أثناء تشغيل Telegram.
        if job_root is None:
            # fallback فقط للحفاظ على توافق أي استدعاء مباشر خارج handlers.
            job_root = (
                self.jobs_dir
                / f"unscoped_{os.urandom(6).hex()}"
            )

        job_root.mkdir(
            parents=True,
            exist_ok=True,
        )

        path = (
            job_root
            / f"{prefix}_{os.urandom(5).hex()}"
        )
        path.mkdir(
            parents=True,
            exist_ok=True,
        )
        return path

    # ------------------------- Cache: 3 hours -------------------------

    def _cache_key(self, *parts: str) -> str:
        raw = "||".join(str(x) for x in ("subot-v11-context-boundaries" if self.nllb.revision == "off" else "subot-v11-context-boundaries:" + self.nllb.revision, self.opus.revision, self.subtitle_corpus.revision, self.whisper_model_name, self.whisper_beam, self.context_translation, self.use_glossary, self.personal_glossary.revision, self.glossary_revision, self.hotwords, self.model_revision, self.local_argos_revision, self.argos_version, TRANSLATION_VALIDATION_REVISION, *parts))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _cache_valid(self, path: Path) -> bool:
        try:
            return (
                path.is_dir()
                and (time.time() - path.stat().st_mtime) < self.cache_ttl
            )
        except OSError:
            return False

    def _purge_expired_cache(self):
        with self._cache_lock:
            try:
                for item in self.cache_dir.iterdir():
                    if not self._cache_valid(item):
                        if item.is_dir():
                            shutil.rmtree(item, ignore_errors=True)
                        else:
                            item.unlink(missing_ok=True)
            except OSError:
                logger.exception("Cache cleanup failed")

    def _start_cache_cleaner(self):
        """تنظيف الكاش المنتهي تلقائياً دون الحاجة لوصول طلب جديد."""
        def cleaner():
            while True:
                time.sleep(60)
                self._purge_expired_cache()
                self.long_audio.purge()
                self.gpu_audio.purge()
                self.resume_store.purge()

        Thread(
            target=cleaner,
            name="subtitle-cache-cleaner",
            daemon=True,
        ).start()

    def _snapshot_cache(self, key, names):
        # Optional cache reads must not abort the actual job on a disk error.
        # Copy under the cleanup lock and expose only a complete snapshot.
        with self._cache_lock:
            dest = None
            try:
                folder = self.cache_dir / key
                if not self._cache_valid(folder) or not all(
                        (folder / n).is_file() and (folder / n).stat().st_size for n in names):
                    return None
                dest = self._new_temp_dir("cache_hit")
                for name in names:
                    shutil.copy2(folder / name, dest / name)
                return {name: str(dest / name) for name in names}
            except OSError:
                if dest is not None:
                    shutil.rmtree(dest, ignore_errors=True)
                logger.warning("Cache snapshot unavailable; continuing without it")
                return None

    def _publish_cache(self, key, sources):
        # Cache publication is optional. Keep the previous entry until the
        # replacement is fully staged; roll it back if installation fails.
        # All readers and the cleaner share this lock.
        with self._cache_lock:
            stage = self.cache_dir / ("stage_" + os.urandom(8).hex())
            target = self.cache_dir / key
            backup = self.cache_dir / ("backup_" + os.urandom(8).hex())
            staged = False
            backed_up = False
            installed = False
            try:
                stage.mkdir()
                staged = True
                for name, source in sources.items():
                    shutil.copy2(source, stage / name)
                    if not (stage / name).stat().st_size:
                        raise OSError("Empty cache file")
                os.utime(stage, None)
                if target.exists():
                    target.rename(backup)
                    backed_up = True
                stage.rename(target)
                installed = True
            except OSError:
                if backed_up and not installed:
                    try:
                        backup.rename(target)
                        backed_up = False
                    except OSError:
                        # Leave the previous entry intact for normal expiry.
                        # Never expose a half-installed replacement.
                        logger.warning("Cache rollback unavailable; backup retained")
                logger.warning("Cache publication unavailable; continuing without it")
            finally:
                if staged:
                    shutil.rmtree(stage, ignore_errors=True)
                if backed_up and installed:
                    shutil.rmtree(backup, ignore_errors=True)

    def _get_cached_file(self, key, name="subtitle.srt"):
        hit = self._snapshot_cache(key, [name])
        return hit[name] if hit else None

    def _store_cached_file(self, key, source, name="subtitle.srt"):
        self._publish_cache(key, {name: source})
        return source

    def _get_cached_outputs(self, key):
        names = ["subtitle.srt", "subtitle.vtt", "subtitle.txt"]
        hit = self._snapshot_cache(key, names)
        return {kind: hit["subtitle." + kind] for kind in ("srt", "vtt", "txt")} if hit else None

    def _store_cached_outputs(self, key, outputs):
        # Never label fallback outputs as OPUS results in the file cache.
        if not self._opus_fallback:
            self._publish_cache(key, {"subtitle."+kind: outputs[kind] for kind in ("srt", "vtt", "txt")})
        return outputs

    # ------------------------- Argos Translate -------------------------

    def _init_translator(self):
        """
        تهيئة Argos بشكل صريح عند الحاجة فقط.

        أبقينا اسم الدالة حفاظاً على بنية المشروع، لكن لم تعد تُستدعى
        أثناء إنشاء SubtitleService حتى لا يتأخر تشغيل Hugging Face.
        """
        self._ensure_translation_route("en")

    def _refresh_argos_packages(self):
        logger.info("جاري تحديث فهرس حزم Argos عند الحاجة...")
        argostranslate.package.update_package_index()
        self._available_packages = (
            argostranslate.package.get_available_packages()
        )

    def _normalize_lang(self, lang: Optional[str]) -> str:
        if not lang:
            return ""

        lang = lang.lower().strip().replace("_", "-")
        base = lang.split("-")[0]

        return {
            "iw": "he",
            "in": "id",
            "ji": "yi",
        }.get(base, base)

    def _argos_pair(self, source, target):
        languages = argostranslate.translate.get_installed_languages()
        source_obj = next((item for item in languages if item.code == source), None)
        target_obj = next((item for item in languages if item.code == target), None)
        if source_obj is None or target_obj is None:
            return None
        # Argos 1.11.0 can reuse translation objects whose language references
        # predate a new package installation. Resolve a matching target code
        # in the current source's graph rather than relying on object identity.
        for translator in getattr(source_obj, "translations_from", ()):
            if getattr(getattr(translator, "to_lang", None), "code", None) == target:
                return translator
        return source_obj.get_translation(target_obj)

    def _translation_available(self, source: str, target: str) -> bool:
        try:
            return self._argos_pair(source, target) is not None
        except Exception:
            return False

    def _install_argos_package(self, source: str, target: str) -> bool:
        if self._translation_available(source, target):
            return True
        if self._available_packages is None:
            self._refresh_argos_packages()
        package = next((pkg for pkg in self._available_packages
                        if pkg.from_code == source and pkg.to_code == target), None)
        if not package:
            return False
        logger.info("جاري تثبيت حزمة Argos: %s -> %s", source, target)
        argostranslate.package.install_from_path(package.download())
        return self._translation_available(source, target)

    def _ensure_translation_route_unlocked(self, source_lang: str):
        source = self._normalize_lang(source_lang)
        if not source:
            from runtime_safety import runtime_events as events
            events.record("video", "translate", "blocked", detail="translation_unknown_language")
            raise RuntimeError("تعذر تحديد لغة مصدر الترجمة")
        if source == "ar":
            return "identity"
        if self._translation_available(source, "ar"):
            return "direct"
        try:
            if self._install_argos_package(source, "ar"):
                return "direct"
        except Exception as exc:
            logger.warning("Direct Argos route unavailable (%s)", type(exc).__name__)

        if source != "en":
            try:
                first = self._translation_available(source, "en") or self._install_argos_package(source, "en")
                if first:
                    # OPUS already supplies the second leg when ready. Do
                    # not require an Argos composite object or install an
                    # unnecessary English-Arabic package for this case.
                    if self.opus.supports("en"):
                        return "pivot"
                    second = self._translation_available("en", "ar") or self._install_argos_package("en", "ar")
                    if second:
                        return "pivot"
            except Exception as exc:
                logger.warning("Argos pivot route unavailable (%s)", type(exc).__name__)
        raise RuntimeError(f"لا توجد حزمة ترجمة مناسبة من {source} إلى العربية")

    def _ensure_translation_route(self, source_lang: str):
        source = self._normalize_lang(source_lang)
        with self._argos_lock:
            if self.local_argos_path and not self._local_argos_installed and source != "ar":
                argostranslate.package.install_from_path(Path(self.local_argos_path))
                self._local_argos_installed = True
            if source not in self._ready_routes:
                self._ready_routes[source] = self._ensure_translation_route_unlocked(source)
            return self._ready_routes[source]

    def _get_translation_object(self, source_lang: str, target_lang: str = "ar"):
        source = self._normalize_lang(source_lang)
        target = self._normalize_lang(target_lang)
        if not source or not target:
            raise RuntimeError("لغة الترجمة غير صالحة")
        objects = getattr(self._translator_local, "objects", None)
        if objects is None:
            objects = {}
            self._translator_local.objects = objects
        cache_key = (source, target)
        if cache_key in objects:
            return objects[cache_key]

        if target != "ar":
            with self._argos_lock:
                translator = self._argos_pair(source, target)
        else:
            route = self._ensure_translation_route(source)
            with self._argos_lock:
                if route == "pivot":
                    first = self._argos_pair(source, "en")
                    if first is None:
                        raise RuntimeError("Missing intermediate translation route")
                    service = self

                    class EnglishPivot:
                        def translate(self, text):
                            from runtime_safety import runtime_events as events
                            try:
                                intermediate = first.translate(text)
                            except Exception:
                                events.record("video", "translate", "failed", detail="translation_first_leg_failed")
                                raise
                            # Use the existing conservative guard; it detects
                            # invalid output and obvious echoes, not semantics.
                            if not usable_translation(text, intermediate, source):
                                events.record("video", "translate", "failed", detail="translation_first_leg_invalid")
                                raise RuntimeError("تعذر إنشاء ترجمة وسيطة صالحة")
                            intermediate = intermediate.strip()
                            try:
                                if service.opus.supports("en"):
                                    values = service.opus.translate_batch([intermediate])
                                    if len(values) == 1 and usable_translation(intermediate, values[0], "en"):
                                        if usable_translation(text, values[0], source):
                                            _used_source("OPUS-MT")
                                            return values[0].strip()
                                    events.record("video", "translate", "fallback", detail="translation_neural_leg_rejected")
                            except Exception:
                                events.record("video", "translate", "failed", detail="translation_second_leg_failed")
                                raise
                            # The neural leg may be unavailable or fail at
                            # runtime. Install/resolve just the second leg.
                            # Keep the mixed/fallback result out of the primary
                            # cache and resume store.
                            service._opus_fallback = True
                            try:
                                with service._argos_lock:
                                    if not (service._translation_available("en", "ar")
                                            or service._install_argos_package("en", "ar")):
                                        raise RuntimeError("تعذر تجهيز مسار الإنجليزية إلى العربية")
                                    second = service._argos_pair("en", "ar")
                                if second is None:
                                    raise RuntimeError("Missing Arabic translation route")
                                result = second.translate(intermediate)
                            except Exception:
                                events.record("video", "translate", "failed", detail="translation_second_leg_failed")
                                raise
                            if not usable_translation(intermediate, result, "en"):
                                events.record("video", "translate", "failed", detail="translation_second_leg_invalid")
                                raise RuntimeError("محرك الترجمة لم يُنتج تعريباً صالحاً للمقطع")
                            return result

                    translator = EnglishPivot()
                elif route == "identity":
                    translator = self._argos_pair(source, target)
                else:
                    translator = self._argos_pair(source, target)
        if translator is None:
            raise RuntimeError(f"No translation route: {source} -> {target}")
        objects[cache_key] = translator
        return translator

    def _lookup_translation(
        self,
        text: str,
        source_lang: str,
    ) -> Optional[str]:
        """
        مسار الترجمة السريع:
        1) القاموس للعبارات المطابقة بالكامل.
        2) ذاكرة RAM ثم SQLite للنتائج السابقة.
        3) كائن Argos محفوظ في الذاكرة.
        """
        source = self._normalize_lang(source_lang)
        clean_text = " ".join(str(text or "").split()).strip()

        if not clean_text:
            return ""

        approved = self.personal_glossary.lookup(clean_text, source)
        if approved is not None:
            _used_source("القاموس الشخصي")
            return approved

        glossary_result = (self.translation_memory.lookup_glossary(clean_text, source)
                           if self.use_glossary else None)

        if glossary_result:
            _used_source("القاموس العام")
            return glossary_result

        corpus_result = self.subtitle_corpus.lookup(clean_text, source)
        if usable_translation(clean_text, corpus_result, source):
            _used_source("OpenSubtitles")
            return corpus_result

        memory_result = self.translation_memory.get(
            source,
            "ar",
            clean_text,
        )

        if usable_translation(clean_text, memory_result, source):
            _used_source("ذاكرة الترجمة")
            return memory_result

        return None

    def _translate_argos(self, clean_text, source):
        from runtime_safety import runtime_events as events
        try:
            translator = self._get_translation_object(source, "ar")
        except Exception:
            events.record("video", "translate", "failed", detail="translation_route_unavailable")
            raise

        translated = translator.translate(clean_text)
        if not usable_translation(clean_text, translated, source):
            events.record("video", "translate", "failed", detail="translation_arabic_invalid")
            raise RuntimeError("محرك الترجمة لم يُنتج تعريباً صالحاً للمقطع")
        return translated.strip()

    def _translate_batch_fast(self, texts, source_lang):
        source = self._normalize_lang(source_lang)
        normalized = [" ".join(str(t or "").split()) for t in texts]
        results = {}
        pending = []
        for text in dict.fromkeys(normalized):
            hit = self._lookup_translation(text, source)
            if hit is not None:
                results[text] = hit
            else:
                pending.append(text)
        uses_opus = source == "en" and self.opus.revision != "off"
        uses_nllb = source in LANGS and self.nllb.revision != "off"
        if pending:
            outputs = self.opus.translate_batch(pending) if uses_opus else [None] * len(pending)
            if len(outputs) != len(pending):
                outputs = [None] * len(pending)
            else:
                outputs = [value if usable_translation(text, value, source) else None
                           for text, value in zip(pending, outputs)]
            if uses_opus and any(outputs):
                _used_source("OPUS-MT")
            # NLLB is primary for mapped non-English languages, and secondary
            # for English only when the configured OPUS route cannot translate.
            secondary = [i for i, value in enumerate(outputs) if not value]
            if uses_nllb and secondary:
                alternatives = self.nllb.translate_batch([pending[i] for i in secondary], source)
                if len(alternatives) == len(secondary):
                    for i, value in zip(secondary, alternatives):
                        if usable_translation(pending[i], value, source):
                            outputs[i] = value
                            _used_source("NLLB-200")
            cache_entries = []
            for i, (text, translated) in enumerate(zip(pending, outputs)):
                fallback = (uses_opus and i in secondary) or (uses_nllb and not translated)
                if fallback:
                    self._opus_fallback = True
                if not translated:
                    translated = self._translate_argos(text, source)
                    _used_source("Argos")
                if not usable_translation(text, translated, source):
                    raise RuntimeError("لم تتوفر ترجمة صالحة للمقطع")
                if not fallback and not self._opus_fallback:
                    cache_entries.append((text, translated))
                results[text] = translated
            # A later phrase may discover a fallback after earlier primary
            # results were collected. Do not write a partially mixed batch.
            if cache_entries and not self._opus_fallback:
                self.translation_memory.set_many(source, "ar", cache_entries)
        return [results[t] for t in normalized]

    def _translate_text_fast(self, text, source_lang):
        return self._translate_batch_fast([text], source_lang)[0]

    def _can_prepare_translation_route(
        self,
        source_lang: str,
    ) -> bool:
        if self._has_neural_route(self._normalize_lang(source_lang)):
            return True
        try:
            self._ensure_translation_route(source_lang)
            return True
        except Exception:
            from runtime_safety import runtime_events as events
            events.record("video", "translate", "blocked", detail="translation_route_unavailable")
            logger.warning("تم تجاوز مسار ترجمة غير متاح")
            return False

    # ------------------------- Video info -------------------------

    def validate_url(self, url: str) -> bool:
        return public_url_syntax(self._normalize_url(url))

    def _get_full_video_info(self, url, expected_identity=None, *, refresh=False):
        job = _CURRENT_JOB_ID.get()
        if refresh is not False and (refresh is not True or not job
                                     or type(expected_identity) is not str
                                     or not re.fullmatch(r"[a-f0-9]{64}", expected_identity)):
            raise ValueError("invalid_metadata_refresh")
        if job:
            with self._cache_lock:
                if refresh:
                    # Never restore stale metadata if fresh extraction fails.
                    self._metadata.get(job, {}).pop(url, None)
                    cached = None
                else:
                    cached = self._metadata.get(job, {}).get(url)
            if cached is not None:
                if expected_identity is not None:
                    self._check_selected_identity(cached, url, expected_identity)
                require_video_info(cached)
                return cached
        info = self._extract_video_metadata(url)
        if expected_identity is not None:
            self._check_selected_identity(info, url, expected_identity)
        try:
            seconds = require_video_info(info)
            info = dict(info, duration=seconds)
        except VideoDurationError as error:
            if error.reason in ("duration_unknown", "duration_over_limit"):
                error.video_candidate = candidate_from_info(info, url)
            # Missing duration for a finite direct file: verify locally before ASR.
            # Never bypass known over-limit durations or live/playlist checks.
            if (error.reason != "duration_unknown" or not job
                    or not missing_duration(info.get("duration"))):
                raise
            local = self._probe_finite_direct_media(url, info)
            if local is None:
                logger.info("Duration verification: direct-file fallback not applicable")
                raise
            info = dict(info, duration=local[1], _subot_local_media=local[0])
        if job:
            with self._cache_lock:
                self._metadata.setdefault(job, {})[url] = info
        return info

    def _extract_video_metadata(self, url):
        opts = {"quiet": True, "no_warnings": True, "noplaylist": True,
                "socket_timeout": 20, "http_headers": COMMON_HEADERS, "logger": logger}
        started = time.monotonic()
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
        finally:
            logger.info("Video metadata attempt finished: %.2f seconds", time.monotonic()-started)
        if info is None:
            raise NoVideoMetadata("No video metadata")
        if type(info) is not dict or not info:
            # Malformed/ambiguous extraction is not permission to try another
            # source. Only an explicit absence may enter the existing fallback.
            raise RuntimeError("Invalid video metadata")
        return info

    def _browser_candidates(self, page):
        settings = BrowserSettings.from_env()
        if settings.state != "configured" or page not in settings.pages:
            return ()

        def verify(url):
            # Only the exact, explicitly approved direct media URL is queried.
            # Browser claims are ignored. No local download/probe at discovery.
            try:
                info = self._extract_video_metadata(url)
                if any(info.get(key) not in (None, url) for key in ("webpage_url", "original_url", "url")):
                    return None
                formats = info.get("formats")
                if formats is not None and (not isinstance(formats, list) or
                        any(not isinstance(fmt, dict) or fmt.get("has_drm")
                            or fmt.get("url") != url for fmt in formats)):
                    return None
                return candidate_from_info(info, url)
            except Exception:
                return None
        candidates = resolve_candidates(settings, page, verify)
        logger.info("Browser candidate verification: count=%d", len(candidates))
        return candidates

    def _probe_finite_direct_media(self, url, info):
        """Only download a known-size direct HTTP video; probe the local file.

        Unknown-size, adaptive streams and playlists retain the duration guard.
        No remote URLs are passed to FFprobe.
        """
        started = time.monotonic()
        selected = direct_probe_metadata(info)
        if (selected is None or not public_url_syntax(url)
                or not public_url_syntax(selected["url"])):
            return None
        size = selected["filesize"]
        if size > DIRECT_PROBE_MAX_BYTES:
            raise VideoDurationError("حجم الملف المباشر يتجاوز حد التحقق الآمن من المدة.",
                                     reason="duration_size_exceeded")
        folder = self._new_temp_dir("duration_probe")
        def check_size(data):
            if (data.get("downloaded_bytes") or 0) > size:
                raise VideoDurationError("حجم الملف يتجاوز الحجم المعلن؛ تعذر التحقق الآمن من المدة.", reason="duration_size_exceeded")
        try:
            if shutil.disk_usage(folder).free < size + DIRECT_PROBE_RESERVE_BYTES:
                raise VideoDurationError("المساحة المتاحة لا تكفي للتحقق الآمن من مدة الملف المباشر.",
                                         reason="duration_size_exceeded")
            opts = dict(quiet=True, no_warnings=True, noplaylist=True,
                        logger=logger, format="best", max_filesize=size,
                        progress_hooks=[check_size], socket_timeout=20,
                        http_headers=COMMON_HEADERS, outtmpl=str(folder / "media.%(ext)s"))
            # Reuse the already checked single-format metadata rather than
            # extracting a potentially changed media URL a second time.
            verified = deepcopy(selected)
            for key in ("requested_downloads", "requested_formats", "requested_subtitles"):
                verified.pop(key, None)
            with yt_dlp.YoutubeDL(opts) as ydl:
                ydl.process_ie_result(verified, download=True)
            files = [p for p in folder.glob("media.*") if p.is_file() and not p.is_symlink()
                     and p.suffix == "." + selected["ext"]]
            if len(files) != 1 or files[0].stat().st_size != size:
                raise VideoDurationError("تعذر التحقق من اكتمال الملف المباشر.", reason="duration_incomplete_file")
            duration = check_audio_duration(files[0])
            logger.info("Direct media duration verified locally: %.3f seconds; probe elapsed %.2fs", duration, time.monotonic()-started)
            return str(files[0]), duration
        except Exception:
            shutil.rmtree(folder, ignore_errors=True)
            raise

    @staticmethod
    def _check_selected_identity(info, url, expected_identity):
        candidate = candidate_from_info(info, url)
        if candidate is None or candidate.identity != expected_identity:
            from runtime_safety import runtime_events as events
            events.record("video", "metadata", "blocked", detail="metadata_identity_mismatch")
            raise VideoDurationError("تغيرت هوية الفيديو أو تعذر التحقق منها. أعد إرسال الرابط.")

    def discover_primary_media(self, url, expected_identity=None, *, refresh=False,
                               cancelled=lambda: False):
        """Inactive extension point; reuse the current job's existing loader.

        Existing Telegram handlers do not call this method. An explicit
        refresh requires a selected identity and invalidates the cached
        entry before extraction. Existing single-job scheduling applies;
        this is not a concurrent refresh coordinator. Discovery is not
        authorization for a new download, ASR or document delivery.
        """
        job = _CURRENT_JOB_ID.get()
        request = DiscoveryRequest(job, self._normalize_url(url), expected_identity)
        if type(refresh) is not bool or (refresh and request.expected_identity is None):
            raise ValueError("invalid_metadata_refresh")

        def load(normalized, identity):
            try:
                if refresh:
                    return self._get_full_video_info(normalized, expected_identity=identity, refresh=True)
                if identity is None:
                    return self._get_full_video_info(normalized)
                return self._get_full_video_info(normalized, expected_identity=identity)
            except NoVideoMetadata:
                return None

        return resolve_primary(request, current_job_id=_CURRENT_JOB_ID.get(),
                               load_metadata=load, cancelled=cancelled)

    def inventory_primary_subtitles(self, url, expected_identity, *, cancelled=lambda: False):
        """Inactive strict-policy inventory of existing current-job metadata.

        Require a previously selected identity and cached metadata. Never
        perform new extraction or download just to construct the inventory.
        """
        job = _CURRENT_JOB_ID.get()
        request = DiscoveryRequest(job, self._normalize_url(url), expected_identity)
        if request.expected_identity is None or not callable(cancelled):
            raise InventoryFailure("caption_inventory_context")
        if cancelled():
            raise InventoryFailure("caption_inventory_cancelled")
        with self._cache_lock:
            info = self._metadata.get(job, {}).get(request.url)
        if info is None:
            raise InventoryFailure("caption_inventory_missing")
        return collect_primary_captions(request, info, current_job_id=_CURRENT_JOB_ID.get(),
                                        cancelled=cancelled)

    def get_video_info(self, url, expected_identity=None):
        try:
            normalized = self._normalize_url(url)
            if expected_identity is None:
                info = self._get_full_video_info(normalized)
            else:
                info = self._get_full_video_info(normalized, expected_identity=expected_identity)
            runtime_events.record("video", "metadata", "ok")
            return {"title": info.get("title") or "فيديو بدون عنوان", "duration": require_duration(info.get("duration"))}
        except NoVideoMetadata:
            # An explicit empty metadata result is the sole fallback trigger.
            # HTTP/auth/TLS/DRM errors and ambiguous extractor exceptions never
            # enter Browser Run; selected requests always stay direct.
            if expected_identity is None:
                options = self._browser_candidates(normalized)
                if options:
                    runtime_events.record("video", "metadata", "fallback",
                                          detail="metadata_alternative_offered", count=len(options))
                    return {"_subot_browser_options": options}
            runtime_events.record("video", "metadata", "failed", detail="metadata_no_media")
            return None
        except VideoDurationError as exc:
            runtime_events.record("video", "duration", "blocked", detail=exc.reason)
            logger.warning("Video duration verification blocked: reason=%s", exc.reason)
            raise
        except Exception as exc:
            from runtime_safety import metadata_failure_detail
            detail = metadata_failure_detail(exc)
            runtime_events.record("video", "metadata", "failed", detail=detail)
            logger.warning("Video metadata unavailable: reason=%s", detail)
            return None

    # ------------------------- Ready subtitles -------------------------

    def check_and_download_arabic_subtitles(
        self,
        url: str,
    ) -> Optional[str]:
        """العربية البشرية أولاً، ثم العربية التلقائية."""
        url = self._normalize_url(url)

        if not url:
            return None

        info = self._get_full_video_info(url)
        require_video_info(info)
        key = self._cache_key("arabic", url)
        cached = self._get_cached_file(key)

        if cached:
            return cached

        try:
            manual = info.get("subtitles") or {}
            automatic = info.get("automatic_captions") or {}

            manual_ar = self._find_lang_key(manual, "ar")
            auto_ar = self._find_lang_key(automatic, "ar")

            from runtime_safety import runtime_events as events
            count = int(bool(manual_ar)) + int(bool(auto_ar))
            events.record("video", "search", "ok" if count else "no_valid_results",
                          detail="candidate_available" if count else "caption_inventory_empty",
                          count=count)
            # Fall back to automatic Arabic when a manual track cannot be downloaded.
            for lang, is_manual in ((manual_ar, True), (auto_ar, False)):
                if lang:
                    path = self._download_subtitles(url, [lang], is_manual, not is_manual)
                    if path:
                        return self._store_cached_file(key, path)
            if count:
                events.record("video", "search", "failed", detail="caption_candidates_exhausted",
                              count=count)
            return None

        except Exception:
            from runtime_safety import runtime_events as events
            events.record("video", "search", "failed", detail="caption_search_failed")
            logger.error("خطأ في التحقق من الترجمات العربية")
            return None

    def check_and_download_other_subtitles(
        self,
        url: str,
    ) -> Optional[Tuple[str, str]]:
        """
        الإنجليزية البشرية -> أي بشرية قابلة للتعريب ->
        الإنجليزية التلقائية -> أي تلقائية قابلة للتعريب.
        """
        url = self._normalize_url(url)

        if not url:
            return None

        info = self._get_full_video_info(url)
        require_video_info(info)
        key = self._cache_key("foreign", url)
        hit = self._snapshot_cache(key, ["subtitle.srt", "language.txt"])
        if hit:
            lang = Path(hit["language.txt"]).read_text(encoding="utf-8").strip()
            if lang:
                return hit["subtitle.srt"], lang

        try:
            manual = info.get("subtitles") or {}
            automatic = info.get("automatic_captions") or {}

            candidates = self._rank_foreign_subtitles(
                manual,
                automatic,
            )

            from runtime_safety import runtime_events as events
            count = len(candidates)
            events.record("video", "search", "ok" if count else "no_valid_results",
                          detail="candidate_available" if count else "caption_inventory_empty",
                          count=count)
            for lang, source_type in candidates:
                normalized_lang = self._normalize_lang(lang)

                if not self._can_prepare_translation_route(
                    normalized_lang
                ):
                    continue

                path = self._download_subtitles(
                    url,
                    [lang],
                    source_type == "manual",
                    source_type == "automatic",
                )

                if not path:
                    logger.warning("تعذر تنزيل المرشح؛ سيتم تجربة المرشح التالي")
                    continue

                language_file = self._new_temp_dir("language") / "language.txt"
                language_file.write_text(normalized_lang, encoding="utf-8")
                self._publish_cache(key, {"subtitle.srt": path, "language.txt": str(language_file)})
                return path, normalized_lang

            if count:
                events.record("video", "search", "failed", detail="caption_candidates_exhausted",
                              count=count)
            return None

        except Exception:
            from runtime_safety import runtime_events as events
            events.record("video", "search", "failed", detail="caption_search_failed")
            logger.error("خطأ في التحقق من الترجمات الأخرى")
            return None

    def _find_lang_key(
        self,
        source: Dict,
        wanted: str,
    ) -> Optional[str]:
        if wanted in source:
            return wanted

        wanted = self._normalize_lang(wanted)

        for key in source:
            if self._normalize_lang(key) == wanted:
                return key

        return None

    @staticmethod
    def _rank_qualified_caption_tracks(manual, automatic):
        """Explicit strict-policy adapter; not used by legacy routing."""
        from language_policy import strict_track_order
        from providers import normalize_language
        return strict_track_order(manual, automatic, normalize_language)

    def _rank_foreign_subtitles(
        self,
        manual: Dict,
        automatic: Dict,
    ) -> List[Tuple[str, str]]:
        manual_langs = [
            lang
            for lang in manual
            if self._normalize_lang(lang) != "ar"
        ]
        auto_langs = [
            lang
            for lang in automatic
            if self._normalize_lang(lang) != "ar"
        ]

        candidates: List[Tuple[str, str]] = []

        candidates.extend(
            (lang, "manual")
            for lang in manual_langs
            if self._normalize_lang(lang) == "en"
        )

        candidates.extend(
            (lang, "manual")
            for lang in manual_langs
            if self._normalize_lang(lang) != "en"
        )

        candidates.extend(
            (lang, "automatic")
            for lang in auto_langs
            if self._normalize_lang(lang) == "en"
        )

        candidates.extend(
            (lang, "automatic")
            for lang in auto_langs
            if self._normalize_lang(lang) != "en"
        )

        seen = set()
        unique = []

        for lang, source_type in candidates:
            key = (lang, source_type)
            if key not in seen:
                seen.add(key)
                unique.append((lang, source_type))

        return unique

    def _select_best_foreign_subtitle(
        self,
        manual: Dict,
        automatic: Dict,
    ) -> Optional[Tuple[str, str]]:
        candidates = self._rank_foreign_subtitles(
            manual,
            automatic,
        )
        return candidates[0] if candidates else None

    @staticmethod
    def _qualified_caption_languages(languages):
        return [lang for lang in languages if isinstance(lang, str)
                and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", lang)
                and lang.lower() != "all"]

    @staticmethod
    def _qualified_caption_info(info, languages, include_manual, include_auto):
        """Limit the downloader's actual inventory, not just its preference.

        yt-dlp can fall back to the last format even without a 'best' selector.
        Keep only exact requested tracks and known text extensions. Never
        rename an unsafe language key or pretend an unknown extension is SRT.
        """
        require_video_info(info)
        if info.get("_type", "video") != "video":
            return None
        selected = deepcopy(info)
        formats = {"srt", "vtt", "ass", "ssa", "ttml"}
        keys = set(SubtitleService._qualified_caption_languages(languages))
        for field, enabled in (("subtitles", include_manual),
                               ("automatic_captions", include_auto)):
            inventory = selected.get(field)
            filtered = {}
            if enabled and isinstance(inventory, dict):
                for lang, tracks in inventory.items():
                    if lang not in keys or not isinstance(tracks, list):
                        continue
                    safe = [track for track in tracks if isinstance(track, dict)
                            and type(track.get("ext")) is str
                            and track["ext"] in formats]
                    if safe:
                        filtered[lang] = safe
            selected[field] = filtered
        for field in ("requested_subtitles", "requested_formats", "requested_downloads"):
            selected.pop(field, None)
        if not selected["subtitles"] and not selected["automatic_captions"]:
            return None
        return selected

    def _download_subtitles(
        self,
        url: str,
        languages: List[str],
        include_manual: bool = True,
        include_auto: bool = True,
    ) -> Optional[str]:
        folder = None

        try:
            # Reject impossible candidates before another metadata request.
            languages = self._qualified_caption_languages(languages)
            if not languages or not (include_manual or include_auto):
                runtime_events.record("video", "download", "blocked",
                                      detail="caption_format_unqualified")
                return None
            # Refresh through the original extractor; download only from the
            # filtered result, not a second extraction with unrestricted tracks.
            fresh = self._extract_video_metadata(url)
            selected = self._qualified_caption_info(fresh, languages, include_manual, include_auto)
            if selected is None:
                runtime_events.record("video", "download", "blocked",
                                      detail="caption_format_unqualified")
                return None
            folder = self._new_temp_dir("subtitles")

            opts = {
                "quiet": True,
                "logger": logger,
                "no_warnings": True,
                "noplaylist": True,
                "writesubtitles": include_manual,
                "writeautomaticsub": include_auto,
                "subtitleslangs": [re.escape(lang) for lang in
                                   dict.fromkeys((*selected["subtitles"], *selected["automatic_captions"]))],
                "subtitlesformat": "srt/vtt/ass/ssa/ttml",
                "convertsubtitles": "srt",
                "skip_download": True,
                "outtmpl": str(
                    folder / "%(title)s.%(ext)s"
                ),
                "http_headers": COMMON_HEADERS,
            }

            with yt_dlp.YoutubeDL(opts) as ydl:
                ydl.process_ie_result(selected, download=True)

            srt_files = list(folder.glob("*.srt"))
            saw_file = bool(srt_files)

            for candidate in srt_files:
                try:
                    if any(lines for _, lines in self._parse_srt_blocks(candidate.read_text(encoding="utf-8-sig"))):
                        runtime_events.record("video", "cue_validation", "ok", detail="caption_validated")
                        return str(candidate)
                except (ValueError, UnicodeError, OSError):
                    logger.warning("Invalid downloaded SRT")

            for ext in (
                "*.vtt",
                "*.ass",
                "*.ssa",
                "*.ttml",
            ):
                files = list(folder.glob(ext))

                if files:
                    saw_file = True
                    converted = self._convert_subtitle_to_srt(
                        files[0]
                    )
                    if converted:
                        try:
                            if any(lines for _, lines in self._parse_srt_blocks(Path(converted).read_text(encoding="utf-8-sig"))):
                                runtime_events.record("video", "cue_validation", "ok", detail="caption_validated")
                                return converted
                        except (ValueError, UnicodeError, OSError):
                            logger.warning("Invalid converted SRT")

            runtime_events.record("video", "cue_validation" if saw_file else "download", "failed",
                                  detail="caption_no_valid_output" if saw_file else "caption_no_file")
            shutil.rmtree(folder, ignore_errors=True)
            return None

        except Exception:
            runtime_events.record("video", "download", "failed", detail="caption_download_failed")
            logger.error("فشل تحميل الترجمات")

            if folder:
                shutil.rmtree(folder, ignore_errors=True)

            return None

    def _convert_subtitle_to_srt(
        self,
        source: Path,
    ) -> Optional[str]:
        target = source.with_suffix(".srt")

        try:
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-y",
                    "-loglevel",
                    "error",
                    "-i",
                    str(source),
                    str(target),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=120,
            )

            if target.exists():
                return str(target)
            runtime_events.record("video", "cue_validation", "failed", detail="caption_conversion_failed")
            return None

        except subprocess.TimeoutExpired:
            runtime_events.record("video", "cue_validation", "failed", detail="caption_conversion_timeout")
            logger.warning("Subtitle conversion timed out")
            return None
        except Exception:
            runtime_events.record("video", "cue_validation", "failed", detail="caption_conversion_failed")
            logger.error("فشل تحويل الترجمة إلى SRT")
            return None

    # ------------------------- SRT parsing -------------------------

    def _parse_srt_blocks(
        self,
        srt_content: str,
    ) -> List[Tuple[str, List[str]]]:
        normalized = self._normalize_srt(
            srt_content
        ).strip()

        if not normalized:
            return []

        blocks = re.split(
            r"\n\s*\n",
            normalized,
        )

        parsed: List[Tuple[str, List[str]]] = []

        for block in blocks:
            raw_lines = [
                line.rstrip()
                for line in block.split("\n")
                if line.strip()
            ]

            timing_index = next(
                (
                    index
                    for index, line in enumerate(raw_lines)
                    if "-->" in line
                ),
                None,
            )

            if timing_index is None:
                raise ValueError("Malformed SRT block: timing missing")

            timing = raw_lines[timing_index].strip()
            timing_parts(timing)
            text_lines = [
                line.strip()
                for line in raw_lines[timing_index + 1:]
                if line.strip()
            ]

            parsed.append(
                (timing, text_lines)
            )

        return parsed

    # ------------------------- Translation -------------------------

    def translate_subtitle_to_arabic(
        self,
        subtitle_path: str,
        source_lang: str = None,
        progress_callback: ProgressCallback = None,
    ) -> Dict[str, str]:
        from runtime_safety import runtime_events as events
        stage, detail = "processing", "translation_input_failed"
        try:
            with open(
                subtitle_path,
                "r",
                encoding="utf-8-sig",
            ) as file_obj:
                content = file_obj.read()

            stage, detail = "translate", "translation_unknown_language"
            source = self._normalize_lang(
                source_lang
            )

            if not source:
                sample = self._extract_text_only(
                    content
                )[:3000].strip()

                if not sample:
                    stage, detail = "cue_validation", "translation_input_invalid"
                    raise RuntimeError(
                        "ملف الترجمة لا يحتوي على نص"
                    )

                source = self._normalize_lang(
                    detect(sample)
                )

            stage, detail = "processing", "translation_cache_failed"
            content_hash = hashlib.sha256(
                content.encode("utf-8")
            ).hexdigest()

            key = self._cache_key(
                "translated",
                content_hash,
                source,
                "ar",
            )

            cached = self._get_cached_outputs(key)

            if cached:
                self._emit_progress(
                    progress_callback,
                    "cache",
                    100,
                    message="تم استخدام الترجمة من الكاش",
                )
                return cached

            stage, detail = "translate", "translation_processing_failed"
            if source == "ar":
                translated = self._normalize_srt(
                    content
                )
                self._emit_progress(
                    progress_callback,
                    "translate",
                    100,
                    message="الترجمة عربية بالفعل",
                )
            else:
                self._emit_progress(
                    progress_callback,
                    "prepare_translation",
                    0,
                    message="جاري تجهيز مسار التعريب",
                )

                self._emit_progress(
                    progress_callback,
                    "prepare_translation",
                    100,
                    message="تم تجهيز القاموس ومسار التعريب",
                )

                translated = (
                    self._translate_subtitle_content(
                        content,
                        source,
                        progress_callback=progress_callback,
                    )
                )

            stage, detail = "processing", "translation_output_failed"
            self._emit_progress(
                progress_callback,
                "output",
                0,
                message="جاري إنشاء ملفات الترجمة",
            )

            outputs = self._generate_output_formats(translated)
            stage, detail = "processing", "translation_cache_write_failed"
            outputs = self._store_cached_outputs(key, outputs)

            self._emit_progress(
                progress_callback,
                "output",
                100,
                message="تم إنشاء ملفات الترجمة",
            )

            return outputs

        except Exception:
            events.record("video", stage, "failed", detail=detail)
            logger.error("فشلت الترجمة: reason=%s", detail)
            raise

    def _translate_subtitle_content(self, srt_content, source_lang, progress_callback=None):
        token = _TRANSLATION_SOURCES.set(set())
        started = time.monotonic()
        success = False
        try:
            result = self._translate_subtitle_content_impl(srt_content, source_lang, progress_callback)
            success = True
            return result
        finally:
            logger.info("Arabic translation finished: success=%s elapsed=%.2fs", success, time.monotonic()-started)
            runtime_events.record("video", "translate", "ok" if success else "failed", elapsed=time.monotonic()-started)
            _TRANSLATION_SOURCES.reset(token)

    def _translate_subtitle_content_impl(
        self,
        srt_content: str,
        source_lang: str,
        progress_callback: ProgressCallback = None,
    ) -> str:
        source = self._normalize_lang(
            source_lang
        )

        blocks = self._parse_srt_blocks(
            srt_content
        )

        total_blocks = sum(bool(lines) for _, lines in blocks)

        if total_blocks == 0:
            from runtime_safety import runtime_events as events
            events.record("video", "cue_validation", "failed", detail="translation_input_invalid")
            raise RuntimeError(
                "تعذر قراءة مقاطع SRT من الملف"
            )

        output = []
        output_index = 1

        self._emit_progress(
            progress_callback,
            "translate",
            0,
            current=0,
            total=total_blocks,
            message="جاري تعريب الترجمة",
        )

        last_reported_percent = -1

        block_index = 0
        resume_key = self._cache_key("translation-checkpoint-v1", hashlib.sha256(srt_content.encode()).hexdigest(), source)
        def approved(text):
            clean = " ".join(text.split())
            value = self.personal_glossary.lookup(clean, source)
            if value is not None:
                return value
            if self.use_glossary:
                return self.translation_memory.lookup_glossary(clean, source)
            return None

        def valid_batch(values, batch):
            if not isinstance(values, (list, tuple)) or len(values) != len(batch):
                return False
            for (_, text, _), value in zip(batch, values):
                trusted = approved(text)
                if trusted is not None and trusted != "":
                    # Owner-approved exact translations remain authoritative,
                    # including names or intentional non-Arabic phrases.
                    if not isinstance(value, str) or not value.strip() or value != trusted:
                        return False
                elif not usable_translation(text, value, source):
                    return False
            return True

        groups = iter(context_groups(blocks, self.context_translation and source == "en",
                                     protected=lambda text: bool(approved(text))))
        while True:
            batch = list(islice(groups, self.opus_batch_size))
            if not batch:
                break
            batch_key = digest([resume_key, block_index, batch])
            translations = self.resume_store.read_batch(batch_key, len(batch))
            if translations is not None and not valid_batch(translations, batch):
                translations = None
            if translations is not None:
                _used_source("دفعات محفوظة")
            if translations is None:
                # Even without a neural route, reuse the existing batch
                # coordinator: deduplicate exact normalized phrases, retain
                # Argos as the per-phrase engine, and persist validated
                # translations in one transaction instead of one per cue.
                translations = self._translate_batch_fast([text for _, text, _ in batch], source)
                if not valid_batch(translations, batch):
                    from runtime_safety import runtime_events as events
                    events.record("video", "translate", "failed", detail="translation_batch_invalid")
                    raise RuntimeError("Incomplete or invalid translation batch")
                # A fallback must never be persisted as primary-model output.
                if not self._opus_fallback:
                    self.resume_store.save_batch(batch_key, translations)
            for (timing, text, count), translated in zip(batch, translations):
                block_index += count
                if text:
                    output.extend([str(output_index), timing, translated, ""])
                    output_index += 1
                percent = int((block_index / total_blocks) * 100)
                if percent != last_reported_percent:
                    last_reported_percent = percent
                    self._emit_progress(progress_callback, "translate", percent,
                                        current=block_index, total=total_blocks,
                                        message="جاري تعريب الترجمة", engines=_TRANSLATION_SOURCES.get() or ())

        if output_index == 1:
            from runtime_safety import runtime_events as events
            events.record("video", "cue_validation", "failed", detail="translation_output_empty")
            raise RuntimeError(
                "ملف الترجمة لا يحتوي على نص قابل للترجمة"
            )

        return "\n".join(output)

    def _normalize_srt(
        self,
        content: str,
    ) -> str:
        return (
            content.replace("\r\n", "\n")
            .replace("\r", "\n")
            .lstrip("\ufeff")
            .strip()
            + "\n"
        )

    # ------------------------- Output formats -------------------------

    def _generate_output_formats(
        self,
        srt_content: str,
    ) -> Dict[str, str]:
        folder = self._new_temp_dir(
            "outputs"
        )
        base = (
            folder
            / f"arabic_subtitle_{os.urandom(4).hex()}"
        )

        srt_content = self._normalize_srt(srt_content)
        if not any(lines for _, lines in self._parse_srt_blocks(srt_content)):
            from runtime_safety import runtime_events as events
            events.record("video", "output_validation", "failed", detail="translation_output_empty")
            raise ValueError("No valid subtitle text")

        srt_path = str(base) + ".srt"
        Path(srt_path).write_text(
            srt_content,
            encoding="utf-8",
        )

        vtt_path = str(base) + ".vtt"
        Path(vtt_path).write_text(
            self._convert_srt_to_vtt(
                srt_content
            ),
            encoding="utf-8",
        )

        txt_path = str(base) + ".txt"
        Path(txt_path).write_text(
            self._extract_text_only(
                srt_content
            ),
            encoding="utf-8",
        )

        from runtime_safety import runtime_events as events
        events.record("video", "output_validation", "ok", detail="translation_output_ready", count=3)
        return {
            "srt": srt_path,
            "vtt": vtt_path,
            "txt": txt_path,
        }

    def _convert_srt_to_vtt(
        self,
        srt_content: str,
    ) -> str:
        result = [
            "WEBVTT",
            "",
        ]

        for timing, text_lines in self._parse_srt_blocks(
            srt_content
        ):
            result.append(
                timing.replace(",", ".")
            )

            result.extend(
                text_lines
            )
            result.append("")

        return "\n".join(
            result
        ).rstrip() + "\n"

    def _extract_text_only(
        self,
        srt_content: str,
    ) -> str:
        text_lines = []

        for _, lines in self._parse_srt_blocks(
            srt_content
        ):
            text_lines.extend(
                line
                for line in lines
                if line.strip()
            )

        return "\n".join(
            text_lines
        )

    # ------------------------- Whisper -------------------------

    def _get_whisper_model(
        self,
        progress_callback: ProgressCallback = None,
    ) -> WhisperModel:
        """
        تحميل Whisper مرة واحدة فقط وإعادة استخدامه.

        عامل واحد مخصص للتفريغ مع عدد خيوط CPU قابل للضبط.
        """
        if self._whisper_model is not None:
            return self._whisper_model

        with self._whisper_lock:
            if self._whisper_model is not None:
                return self._whisper_model

            logger.info(
                f"جاري تحميل Whisper: "
                f"{self.whisper_model_name}"
            )

            self._emit_progress(
                progress_callback,
                "model",
                0,
                message=(
                    f"جاري تحميل نموذج Whisper "
                    f"({self.whisper_model_name})"
                ),
            )

            self._whisper_model = WhisperModel(
                self.whisper_model_name,
                device="cpu",
                compute_type="int8",
                num_workers=1,
                cpu_threads=self.whisper_threads,
            )

            self._emit_progress(
                progress_callback,
                "model",
                100,
                message="تم تجهيز نموذج Whisper",
            )

        return self._whisper_model

    def _whisper_profile(self, duration):
        # Keep existing short-file batching. Long audio batching is explicit
        # opt-in via WHISPER_BATCH_SIZE, with per-chunk contextual recovery.
        if duration <= 600 or (self.long_audio_enabled and duration >= 1800):
            return self.whisper_batch_size
        return 0

    def _transcript_key(self, url, metadata, duration, batch_size, gpu=False):
        # No dependency on translation engines, glossaries or corpus revisions.
        try:
            runtime = version("faster-whisper")
        except PackageNotFoundError:
            runtime = "unknown"
        identity = [metadata.get(k) for k in ("extractor_key", "id", "timestamp", "release_timestamp")]
        raw = ("raw-whisper-v1", url, identity, float(duration), self.whisper_model_name,
               self.whisper_revision, runtime, self.whisper_beam, self.hotwords, batch_size)
        if self.long_audio_enabled and duration >= 1800:
            raw += ("long-audio-v1", self.long_audio.chunk_seconds)
            if batch_size:
                raw += ("long-batched-v1", batch_size)
        if gpu:
            gpu_versions = []
            for package in ("transformers", "torch"):
                try:
                    gpu_versions.append(version(package))
                except PackageNotFoundError:
                    gpu_versions.append("unknown")
            raw += (GPU_PROFILE, *gpu_versions)
        return hashlib.sha256(json.dumps(raw, ensure_ascii=False, default=str).encode()).hexdigest()

    def _validate_transcript(self, content, language, duration):
        if not isinstance(language, str) or not re.fullmatch(r"[a-z]{2,3}", language):
            raise ValueError("Invalid transcript language")
        duration = require_duration(duration)
        if not isinstance(content, str):
            raise ValueError("Invalid transcript text")
        blocks = self._parse_srt_blocks(content)
        if not any(lines for _, lines in blocks):
            raise ValueError("Empty transcript")
        # Permit millisecond rounding and small encoder padding, not invalid ranges.
        if any(timing_parts(timing)[1] > (duration + 1) * 1000 for timing, _ in blocks):
            raise ValueError("Transcript exceeds audio duration")
        return content, language

    def _read_transcript(self, key):
        try:
            hit = self._get_cached_file(key, "transcript.json")
            if hit:
                data = json.loads(Path(hit).read_text(encoding="utf-8"))
                return self._validate_transcript(data["srt"], data["language"], data["duration"])
        except (OSError, ValueError, TypeError, KeyError):
            logger.warning("Ignoring invalid raw transcript cache")
        return None

    def _write_transcript(self, key, content, language, duration):
        try:
            self._validate_transcript(content, language, duration)
            path = self._new_temp_dir("transcript") / "transcript.json"
            path.write_text(json.dumps({"srt": content, "language": language, "duration": duration},
                                       ensure_ascii=False), encoding="utf-8")
            self._store_cached_file(key, path, "transcript.json")
        except (OSError, ValueError, TypeError):
            logger.warning("Could not cache raw transcript; continuing")

    def _transcribe_audio(self, model, audio_path, duration, batch_size, progress_callback=None):
        """Consume the lazy iterator inside the fallback boundary; never publish partial results."""
        options = dict(beam_size=self.whisper_beam, vad_filter=True)
        if self.hotwords:
            options["hotwords"] = self.hotwords

        def run(size):
            if size:
                from faster_whisper import BatchedInferencePipeline
                decoder = BatchedInferencePipeline(model=model)
                segments, info = decoder.transcribe(audio_path, batch_size=size, **options)
            else:
                segments, info = model.transcribe(audio_path, condition_on_previous_text=True, **options)
            measured = require_duration(getattr(info, "duration", 0))
            content = self._whisper_segments_to_srt(segments, total_duration=measured,
                                                    progress_callback=(lambda payload: progress_callback(dict(payload, engines=("CPU / Faster-Whisper",))) if progress_callback else None))
            language = self._normalize_lang(getattr(info, "language", ""))
            self._validate_transcript(content, language, measured)
            return content, language, measured

        if batch_size and duration <= 600:
            try:
                return (*run(batch_size), False)
            except VideoDurationError:
                raise
            except Exception as exc:
                logger.warning("Batched Whisper failed (%s); retrying standard decoder", type(exc).__name__)
                self._emit_progress(progress_callback, "transcribe", 0,
                                    message="تعذر التفريغ الدفعي؛ إعادة المحاولة بالوضع العادي")
        return (*run(0), bool(batch_size))

    def generate_confirmed_long_video_from_url(
        self, url, identity, confirmed_seconds, *, confirmed=False,
        progress_callback=None,
    ):
        """Internal confirmed acquisition entrypoint; never used by normal jobs.

        Require new direct metadata on every call, an exact known-size single
        media format and a complete local PCM timeline before any ASR.
        """
        if confirmed is not True or not _CURRENT_JOB_ID.get():
            raise VideoDurationError("يلزم تأكيد صريح ومهمة نشطة لمعالجة الفيديو الطويل.")
        url = self._normalize_url(url)
        if not self.validate_url(url):
            raise VideoDurationError("رابط الفيديو غير صالح.")
        info = self._extract_video_metadata(url)
        plan = choose_acquisition(info, url, identity, confirmed_seconds, confirmed=True)
        folder = self._new_temp_dir("confirmed_long_audio")
        try:
            ensure_space(folder, plan)
            download = folder / "download"
            download.mkdir()
            selected = next(f for f in info["formats"] if isinstance(f, dict)
                            and f.get("format_id") == plan.format_id)
            # Use only the selected format; no hidden alternate/playlist
            # selection or fresh extraction during the download.
            verified = deepcopy(info)
            for key in ("requested_downloads", "requested_formats", "requested_subtitles",
                        "url", "manifest_url", "fragments", "protocol", "format_id", "ext"):
                verified.pop(key, None)
            verified["formats"] = [deepcopy(selected)]

            def hook(data):
                downloaded = data.get("downloaded_bytes")
                if type(downloaded) is int:
                    if downloaded > plan.size:
                        raise VideoDurationError("تجاوز التنزيل الحجم المعلن.", reason="duration_size_exceeded")
                    self._emit_progress(progress_callback, "download",
                                        min(100, 100 * downloaded / plan.size),
                                        current=downloaded, total=plan.size,
                                        message="جاري تنزيل الصوت الطويل")
                if data.get("status") == "finished" and downloaded != plan.size:
                    raise VideoDurationError("التنزيل غير مكتمل.", reason="duration_incomplete_file")

            opts = dict(quiet=True, no_warnings=True, noplaylist=True, logger=logger,
                        format=plan.format_id, max_filesize=plan.size, socket_timeout=20,
                        retries=0, fragment_retries=0, skip_unavailable_fragments=False,
                        http_headers=COMMON_HEADERS, progress_hooks=[hook],
                        outtmpl=str(download / ("source." + plan.extension)))
            started = time.monotonic()
            with yt_dlp.YoutubeDL(opts) as ydl:
                ydl.process_ie_result(verified, download=True)
            source = verify_download(download, plan)
            logger.info("Confirmed long audio download: bytes=%d elapsed=%.2fs audio_only=%s",
                        plan.size, time.monotonic()-started, plan.audio_only)
            self._emit_progress(progress_callback, "download", 100,
                                message="اكتمل التنزيل؛ جاري التحقق من الصوت")
            pcm = normalize_complete_audio(source, folder / "complete.wav", plan)
            source.unlink()
            return self.generate_confirmed_long_video_from_pcm(
                pcm, plan.duration, plan.identity, confirmed=True,
                progress_callback=progress_callback)
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def generate_confirmed_long_video_from_pcm(
        self, source, declared_seconds, media_identity, *, confirmed=False,
        progress_callback=None,
    ):
        """Internal local-source entrypoint; caller must verify consent and media identity.

        No network access or modification of the ordinary five-hour path.
        The coordinator validates duration, source bytes and resource limits
        before the first model invocation. Completed windows resume by
        actual audio bytes and the full decoder/translation profile.
        """
        if confirmed is not True or not _CURRENT_JOB_ID.get():
            raise VideoDurationError("يلزم تأكيد صريح ومهمة نشطة لمعالجة الفيديو الطويل.")
        profile = self._cache_key(
            "confirmed-long-video-cpu-v1",
            self._transcript_key("local-long-video", {"id": media_identity}, 18000, 0),
            self.long_audio.chunk_seconds,
        )
        coordinator = LongVideoWindows(self.long_audio.root / "long-video")
        model = None

        def decode(path, window, key):
            nonlocal model
            if model is None:
                model = self._get_whisper_model(progress_callback=progress_callback)
            def report(stage, done, total):
                current = window.start_frame / RATE + min(window.seconds, max(0, done))
                self._emit_progress(progress_callback, stage,
                                    min(100, 100 * current / declared_seconds),
                                    current=current, total=declared_seconds,
                                    message="جاري تفريغ نافذة من الفيديو الطويل",
                                    engines=("CPU / Faster-Whisper",))
            return decode_window(self, model, path, window, key, progress=report)

        content = coordinator.run(
            source, declared_seconds, media_identity, profile, decode,
            confirmed=True,
            progress=lambda done, total: self._emit_progress(
                progress_callback, "transcribe", min(100, 100 * done * 18000 / declared_seconds),
                current=min(declared_seconds, done * 18000), total=declared_seconds,
                message="اكتملت نافذة صوتية مترجمة"),
        )
        # The merged result is already validated against the complete timeline.
        # Do not feed it to the <=5h transcript/cache policy.
        return self._generate_output_formats(content)

    def generate_subtitles_with_whisper(
        self,
        url: str,
        progress_callback: ProgressCallback = None,
    ) -> Dict[str, str]:
        """توليد الترجمة لفيديو مدته خمس ساعات أو أقل."""
        url = self._normalize_url(url)

        if not url:
            raise ValueError(
                "رابط الفيديو غير صالح"
            )

        metadata = self._get_full_video_info(url)
        duration = require_video_info(metadata)
        batch_size = self._whisper_profile(duration)
        cpu_key = self._transcript_key(url, metadata, duration, batch_size)
        # GPU uses a distinct decoder and must not override custom CPU hotwords/model.
        use_gpu = self.zero_gpu is not None and self.whisper_model_name == "small" and not self.hotwords and self.whisper_beam <= 10
        transcript_key = self._transcript_key(url, metadata, duration, batch_size, gpu=True) if use_gpu else cpu_key
        key = self._cache_key("whisper", url, transcript_key)

        # Prefer completed output for the selected decoder, then its raw
        # transcript. A compatible CPU result is also valid when GPU is
        # configured: reuse it before downloading audio or leasing GPU again.
        # Keys remain decoder-specific, including model/revision/beam/hotwords.
        audio_path = None
        whisper_fallback = False
        failure_stage = ("processing", "audio_cache_failed")

        try:
            cached = self._get_cached_outputs(key)
            raw_hit = None
            if not cached:
                raw_hit = self._read_transcript(transcript_key)
            if not cached and not raw_hit and use_gpu and transcript_key != cpu_key:
                cpu_output_key = self._cache_key("whisper", url, cpu_key)
                cached = self._get_cached_outputs(cpu_output_key)
                if not cached:
                    raw_hit = self._read_transcript(cpu_key)
                if cached or raw_hit:
                    transcript_key, key = cpu_key, cpu_output_key
            if cached:
                self._emit_progress(
                    progress_callback, "cache", 100,
                    message="تم استخدام نتيجة الذكاء الاصطناعي من الكاش",
                    engines=("نتيجة محفوظة",),
                )
                runtime_events.record("video", "job_timing", "ok", detail="audio_output_cache")
                return cached

            if raw_hit:
                runtime_events.record("video", "job_timing", "ok", detail="audio_transcript_cache")
                srt_content, language = raw_hit
                self._emit_progress(progress_callback, "transcribe", 100,
                                    message="تم استرجاع التفريغ الصوتي السابق؛ لا حاجة لإعادة التحميل", engines=("تفريغ محفوظ",))
            else:
                failure_stage = ("download", "audio_acquisition_failed")
                self._emit_progress(progress_callback, "download", 0, message="جاري تحميل الصوت")
                audio_path = metadata.get("_subot_local_media") or self._download_video_audio_only(url, progress_callback=progress_callback)
                if not audio_path:
                    raise RuntimeError("فشل تحميل الصوت للتفريغ")
                self._emit_progress(progress_callback, "download", 100, message="تم تحميل وتجهيز الصوت")
                failure_stage = ("duration", "audio_duration_failed")
                actual_duration = check_audio_duration(audio_path)
                failure_stage = ("transcribe", "audio_decode_failed")
                decode_started = time.monotonic()
                gpu_done = False
                cpu_cache_hit = False
                if use_gpu:
                    try:
                        self._emit_progress(progress_callback, "transcribe", 0,
                                            message="جاري محاولة التفريغ باستخدام ZeroGPU")
                        srt_content, language, measured, whisper_fallback = self.gpu_audio.transcribe(
                            self.zero_gpu, audio_path, actual_duration, transcript_key,
                            {"beam_size": self.whisper_beam}, self._normalize_lang, self._format_timestamp,
                            lambda done, total: self._emit_progress(progress_callback, "transcribe",
                                100 * done / total, current=done, total=total,
                                message="تم تفريغ جزء من الصوت", engines=("ZeroGPU / Whisper", "CPU عند الحاجة")),
                            fallback_factory=lambda: self._get_whisper_model(progress_callback=progress_callback),
                            fallback_profile=cpu_key,
                            fallback_options={"beam_size": self.whisper_beam, "vad_filter": True})
                        self._validate_transcript(srt_content, language, measured)
                        gpu_done = True
                    except (VideoDurationError, ChunkFallbackError):
                        # A failed CPU recovery must not trigger a second decode
                        # of the whole file. Retain the per-chunk checkpoints.
                        raise
                    except Exception as exc:
                        logger.warning("ZeroGPU failed (%s); continuing on CPU", type(exc).__name__)
                        self.zero_gpu.state = "fallback"
                        self._emit_progress(progress_callback, "transcribe", 0,
                                            message="تعذر ZeroGPU؛ متابعة التفريغ باستخدام CPU")
                        transcript_key = cpu_key
                        key = self._cache_key("whisper", url, transcript_key)
                        # Never store CPU output using a GPU key.
                        # Another request may have populated the CPU cache
                        # after the initial check. Reuse full outputs first.
                        failure_stage = ("processing", "audio_cache_failed")
                        cpu_outputs = self._get_cached_outputs(key)
                        if cpu_outputs:
                            self._emit_progress(progress_callback, "cache", 100,
                                message="تم استرجاع نتيجة CPU السابقة", engines=("نتيجة محفوظة",))
                            runtime_events.record("video", "job_timing", "ok", detail="audio_cpu_cache")
                            return cpu_outputs
                        cpu_hit = self._read_transcript(cpu_key)
                        if cpu_hit:
                            cpu_cache_hit = True
                            runtime_events.record("video", "job_timing", "ok", detail="audio_cpu_cache")
                            srt_content, language = cpu_hit
                            measured = actual_duration
                            gpu_done = True
                            self._emit_progress(progress_callback, "transcribe", 100, message="تم استرجاع تفريغ CPU السابق", engines=("تفريغ محفوظ",))
                if not gpu_done:
                    failure_stage = ("transcribe", "audio_decode_failed")
                    model = self._get_whisper_model(progress_callback=progress_callback)
                    self._emit_progress(progress_callback, "transcribe", 0, current=0, total=actual_duration,
                                        message="جاري تفريغ الصوت بالذكاء الاصطناعي")
                    if self.long_audio_enabled and actual_duration >= 1800 and duration >= 1800:
                        options = dict(beam_size=self.whisper_beam, vad_filter=True)
                        if self.hotwords:
                            options["hotwords"] = self.hotwords
                        decoder = model
                        recovery = {}
                        if batch_size:
                            from long_audio import BatchedChunkDecoder
                            decoder = BatchedChunkDecoder(model, batch_size)
                            recovery = {
                                "fallback_factory": lambda: model,
                                "fallback_profile": transcript_key + ":contextual-recovery-v1",
                                "fallback_options": options,
                            }
                        srt_content, language, measured, whisper_fallback = self.long_audio.transcribe(
                            decoder, audio_path, actual_duration, transcript_key, options,
                            self._normalize_lang, self._format_timestamp,
                            lambda done, total: self._emit_progress(progress_callback, "transcribe",
                                100 * done / total, current=done, total=total,
                                message="تم تفريغ جزء من الصوت", engines=("CPU / Faster-Whisper",)),
                            **recovery)
                        self._validate_transcript(srt_content, language, measured)
                    else:
                        srt_content, language, measured, whisper_fallback = self._transcribe_audio(
                            model, audio_path, actual_duration, batch_size, progress_callback)
                        # Do not cache a standard decode as a chunked decode if metadata disagrees.
                        if self.long_audio_enabled and duration >= 1800:
                            whisper_fallback = True
                if not cpu_cache_hit:
                    runtime_events.record("video", "transcribe", "ok", detail="audio_decode_pipeline",
                                          elapsed=time.monotonic()-decode_started, audio_seconds=actual_duration)
                if not whisper_fallback:
                    failure_stage = ("processing", "audio_cache_write_failed")
                    self._write_transcript(transcript_key, srt_content, language, measured)

            if language and language != "ar":
                failure_stage = ("translate", "audio_translation_failed")
                self._emit_progress(
                    progress_callback,
                    "prepare_translation",
                    0,
                    message=f"جاري تجهيز تعريب اللغة ({language})",
                )

                self._emit_progress(
                    progress_callback,
                    "prepare_translation",
                    100,
                    message="تم تجهيز القاموس ومسار التعريب",
                )

                srt_content = (
                    self._translate_subtitle_content(
                        srt_content,
                        language,
                        progress_callback=progress_callback,
                    )
                )

            failure_stage = ("processing", "audio_output_failed")
            self._emit_progress(
                progress_callback,
                "output",
                0,
                message="جاري إنشاء ملفات SRT وVTT وTXT",
            )

            outputs = self._generate_output_formats(srt_content)
            if not whisper_fallback:
                failure_stage = ("processing", "audio_cache_write_failed")
                outputs = self._store_cached_outputs(key, outputs)

            self._emit_progress(
                progress_callback,
                "output",
                100,
                message="تم إنشاء ملفات الترجمة",
            )

            return outputs

        except Exception as e:
            # No URLs, subtitle text or signed credentials in failure logs.
            stage, detail = failure_stage
            runtime_events.record("video", stage, "failed", detail=detail)
            logger.error("فشل توليد الترجمات الصوتية (%s)", type(e).__name__)
            raise

        finally:
            if audio_path:
                shutil.rmtree(
                    Path(audio_path).parent,
                    ignore_errors=True,
                )

    @staticmethod
    def _smart_audio_options(info, opts):
        counts = audio_inventory_counts(info)
        if counts is None:
            logger.info("Audio inventory: unknown")
        else:
            logger.info("Audio inventory: independent=%d combined=%d unknown=%d", *counts)
        selected = opts
        if not smart_audio_enabled():
            decision = "audio_selector_disabled"
        elif opts.get("format") != LEGACY_FORMAT:
            decision = "audio_selector_unchanged"
        else:
            selector = smart_audio_format(info)
            if selector == LEGACY_FORMAT:
                decision = "audio_selector_legacy"
            else:
                decision = "audio_selector_smart"
                logger.info("Audio selection: opt-in exact-size independent audio")
                selected = dict(opts, format=selector)
        runtime_events.record("video", "metadata", "ok" if counts is not None else "partial",
                              detail=decision, audio_inventory=counts)
        return selected

    def _download_using_job_metadata(self, url, opts, folder):
        """Reuse in-memory metadata only within the current job.

        Re-select audio formats using the current yt-dlp options; a deep copy
        prevents downloader mutations from changing cached identity. On a
        stale media URL or unsupported cached result, retry through the
        original extractor in a clean directory. Duration policy errors
        must never become retryable download failures.
        """
        job = _CURRENT_JOB_ID.get()
        cached = None
        if job:
            with self._cache_lock:
                cached = self._metadata.get(job, {}).get(url)
        if isinstance(cached, dict) and cached.get("formats") and not cached.get("_subot_local_media"):
            require_video_info(cached)
            try:
                info = deepcopy(cached)
                # These are selections from the earlier metadata extraction,
                # not the input format inventory for the new audio selection.
                for key in ("requested_downloads", "requested_formats", "requested_subtitles"):
                    info.pop(key, None)
                with yt_dlp.YoutubeDL(self._smart_audio_options(info, opts)) as ydl:
                    ydl.process_ie_result(info, download=True)
                if self._completed_audio_files(folder):
                    logger.info("Audio download reused job metadata")
                    return
            except VideoDurationError:
                raise
            except Exception as exc:
                logger.info("Cached media download failed (%s); refreshing metadata", type(exc).__name__)
            # Remove partial or failed files before a fresh attempt. Never
            # accept an output from the first attempt after a failed retry.
            shutil.rmtree(folder)
            folder.mkdir(parents=True, exist_ok=False)
        with yt_dlp.YoutubeDL(opts) as ydl:
            fresh = ydl.extract_info(url, download=False)
            require_video_info(fresh)
            selected_opts = self._smart_audio_options(fresh, opts)
            if selected_opts is opts:
                ydl.process_ie_result(fresh, download=True)
                return
        # The selector is built when YoutubeDL is constructed; never mutate
        # the active downloader or cached metadata to change formats.
        for key in ("requested_downloads", "requested_formats", "requested_subtitles"):
            fresh.pop(key, None)
        with yt_dlp.YoutubeDL(selected_opts) as ydl:
            ydl.process_ie_result(fresh, download=True)

    @staticmethod
    def _completed_audio_files(folder):
        return [p for p in folder.glob("audio.*") if p.is_file()
                and p.suffix not in (".part", ".ytdl", ".json", ".temp")
                and p.stat().st_size > 0]

    def _download_video_audio_only(
        self,
        url: str,
        progress_callback: ProgressCallback = None,
    ) -> Optional[str]:
        """تحميل صوت جيد لـ Whisper دون تنزيل الفيديو الكامل."""
        folder = None

        try:
            folder = self._new_temp_dir(
                "audio"
            )

            last_reported_percent = {"value": -1}

            def download_hook(data: Dict[str, Any]):
                status = data.get("status")

                if status == "downloading":
                    downloaded = float(
                        data.get("downloaded_bytes") or 0
                    )
                    total = float(
                        data.get("total_bytes")
                        or data.get("total_bytes_estimate")
                        or 0
                    )

                    if total > 0:
                        percent = int(
                            (downloaded / total) * 100
                        )
                    else:
                        percent = 0

                    if percent != last_reported_percent["value"]:
                        last_reported_percent["value"] = percent
                        self._emit_progress(
                            progress_callback,
                            "download",
                            percent,
                            current=downloaded,
                            total=total if total > 0 else None,
                            message="جاري تحميل الصوت",
                        )

                elif status == "finished":
                    self._emit_progress(
                        progress_callback,
                        "download",
                        100,
                        message="اكتمل تنزيل الصوت",
                    )

            opts = {
                "quiet": True,
                "logger": logger,
                "no_warnings": True,
                "noplaylist": True,
                "format": LEGACY_FORMAT,
                "http_headers": COMMON_HEADERS,
                "progress_hooks": [download_hook],
                "concurrent_fragment_downloads": 4,
                "socket_timeout": 20,
                "skip_unavailable_fragments": False,
                # PyAV in Faster-Whisper decodes the original media directly.
                "outtmpl": str(folder / "audio.%(ext)s"),
            }

            started = time.monotonic()
            logger.info("Audio download started")
            try:
                self._download_using_job_metadata(url, opts, folder)
            finally:
                logger.info("Audio download attempt finished: %.2f seconds", time.monotonic()-started)

            files = self._completed_audio_files(folder)

            if len(files) == 1:
                elapsed = max(0.001, time.monotonic() - started)
                size = files[0].stat().st_size
                logger.info("Audio download complete: bytes=%d elapsed=%.3fs bytes_per_second=%.0f",
                            size, elapsed, size / elapsed)
                runtime_events.record("video", "download", "ok", detail="audio_transfer",
                                      elapsed=elapsed, byte_count=size)
                # Measure actual completed media separately from transfer time.
                # Failure to inspect must not reject an otherwise usable file.
                media_kind = inspect_local_audio(files[0])
                logger.info("Audio download media: %s", media_kind)
                runtime_events.record("video", "media_inspect", "ok" if media_kind != "audio_media_unknown" else "partial",
                                      detail=media_kind)
                return str(files[0])

            shutil.rmtree(
                folder,
                ignore_errors=True,
            )
            return None

        except VideoDurationError:
            if folder:
                shutil.rmtree(folder, ignore_errors=True)
            raise
        except Exception as e:
            runtime_events.record("video", "download", "failed")
            logger.error("فشل تحميل الصوت (%s)", type(e).__name__)

            if folder:
                shutil.rmtree(
                    folder,
                    ignore_errors=True,
                )

            return None

    def _whisper_segments_to_srt(
        self,
        segments,
        total_duration: float = 0,
        progress_callback: ProgressCallback = None,
    ) -> str:
        lines = []
        index = 1
        last_reported_percent = -1
        last_end = 0.0

        for segment in segments:
            text = (
                segment.text or ""
            ).strip()

            segment_end = float(
                getattr(segment, "end", 0) or 0
            )
            last_end = max(
                last_end,
                segment_end,
            )

            if text:
                # Rounding extremely short cues must not create a zero-duration interval.
                start = max(0.0, float(segment.start))
                end = max(start + 0.001, float(segment.end))
                lines.extend(
                    [
                        str(index),
                        (
                            f"{self._format_timestamp(start)} "
                            f"--> "
                            f"{self._format_timestamp(end)}"
                        ),
                        text,
                        "",
                    ]
                )
                index += 1

            if total_duration > 0:
                percent = int(
                    min(
                        100,
                        (last_end / total_duration) * 100,
                    )
                )
            else:
                percent = 0

            if percent != last_reported_percent:
                last_reported_percent = percent

                current_text = self._format_progress_time(
                    last_end
                )
                total_text = (
                    self._format_progress_time(total_duration)
                    if total_duration > 0
                    else "غير معروف"
                )

                self._emit_progress(
                    progress_callback,
                    "transcribe",
                    percent,
                    current=last_end,
                    total=total_duration if total_duration > 0 else None,
                    message=(
                        f"تم تحليل {current_text}"
                        + (
                            f" من {total_text}"
                            if total_duration > 0
                            else ""
                        )
                    ),
                )

        if index == 1:
            raise RuntimeError(
                "Whisper لم يستخرج أي كلام من الصوت"
            )

        self._emit_progress(
            progress_callback,
            "transcribe",
            100,
            current=total_duration if total_duration > 0 else last_end,
            total=total_duration if total_duration > 0 else None,
            message="اكتمل تفريغ الصوت بالذكاء الاصطناعي",
        )

        return "\n".join(
            lines
        )

    def _format_timestamp(
        self,
        seconds: float,
    ) -> str:
        total_ms = max(
            0,
            int(
                round(
                    float(seconds) * 1000
                )
            ),
        )

        hours, rest = divmod(
            total_ms,
            3_600_000,
        )
        minutes, rest = divmod(
            rest,
            60_000,
        )
        secs, millis = divmod(
            rest,
            1_000,
        )

        return (
            f"{hours:02d}:"
            f"{minutes:02d}:"
            f"{secs:02d},"
            f"{millis:03d}"
        )

    def cleanup(self):
        """
        حذف ملفات المهمة الحالية فقط.

        عند تشغيل مهمتين معاً لا تستطيع المهمة الأولى حذف ملفات الثانية.
        الكاش المشترك يبقى 3 ساعات ثم يُحذف وفق الإعداد المعتاد.
        """
        try:
            job_root = self._current_job_root()

            if (
                job_root is not None
                and job_root.exists()
            ):
                shutil.rmtree(
                    job_root,
                    ignore_errors=True,
                )

            self._purge_expired_cache()
            self.translation_memory.maintain()

            logger.info(
                "تم تنظيف ملفات المهمة الحالية والكاش المنتهي"
            )

        except Exception as e:
            logger.error(
                f"فشل تنظيف ملفات المهمة الحالية: {e}"
            )

