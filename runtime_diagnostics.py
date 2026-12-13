"""Non-destructive diagnostics: no network, model loading, or user media."""
import importlib.metadata
import json
import math
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from runtime_safety import python_runtime, source_fingerprint
from cloudflare_core import RelaySettings
from browser_client import BrowserSettings
from smart_audio import smart_audio_enabled
from subtitle_providers import subtis_configured, subtis_configuration_state


def result(name, status, detail=''):
    return {'check': name, 'status': status, 'detail': detail}


def local_probes(root):
    """Exercise the actual storage and media tools on generated silence."""
    checks = []
    try:
        root = Path(root)
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='diagnostic-', dir=root) as temp:
            work = Path(temp)
            db = sqlite3.connect(work / 'probe.sqlite3')
            try:
                mode = db.execute('PRAGMA journal_mode=WAL').fetchone()[0]
                with db:
                    db.execute('CREATE TABLE probe (value TEXT)')
                    db.execute('INSERT INTO probe VALUES (?)', ('اختبار',))
                ok = (mode.lower() == 'wal' and db.execute('SELECT value FROM probe').fetchone() == ('اختبار',)
                      and db.execute('PRAGMA quick_check').fetchone() == ('ok',))
            finally:
                db.close()
            checks.append(result('SQLite WAL roundtrip', 'pass' if ok else 'fail'))
            if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
                checks.append(result('FFmpeg/FFprobe roundtrip', 'fail', 'tool missing'))
            else:
                try:
                    audio = work / 'probe.wav'
                    subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i',
                                    'anullsrc=r=16000:cl=mono', '-t', '1', '-c:a', 'pcm_s16le', str(audio)],
                                   check=True, capture_output=True, timeout=20)
                    probe = subprocess.run(['ffprobe', '-v', 'error', '-show_entries',
                                            'format=duration:stream=sample_rate,channels', '-of', 'json', str(audio)],
                                           check=True, capture_output=True, text=True, timeout=20)
                    data = json.loads(probe.stdout)
                    duration = float(data['format']['duration'])
                    stream = data['streams'][0]
                    ok = math.isfinite(duration) and abs(duration - 1) < .05 and int(stream['sample_rate']) == 16000 and stream['channels'] == 1
                    checks.append(result('FFmpeg/FFprobe roundtrip', 'pass' if ok else 'fail'))
                except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError, TypeError):
                    checks.append(result('FFmpeg/FFprobe roundtrip', 'fail', 'media probe failed'))
    except (OSError, sqlite3.Error):
        if not checks:
            checks.append(result('SQLite WAL roundtrip', 'fail', 'storage probe failed'))
        checks.append(result('FFmpeg/FFprobe roundtrip', 'fail', 'storage probe failed'))
    return checks


# Only used explicitly by the CLI. A separate process prevents mocks from the
# regression suite and a failing native extension from contaminating results.
IMPORT_GROUPS = {
    'Telegram imports': 'from telegram.ext import Application, CommandHandler, MessageHandler',
    # Qualify the real exception type in the already mandatory isolated
    # downloader probe. No extraction, model load, or network request.
    'Downloader imports': ('from yt_dlp import YoutubeDL; '
                           'from yt_dlp.utils import UnsupportedError; '
                           'from runtime_safety import metadata_failure_detail; '
                           'error = UnsupportedError("https://example.invalid/fixture"); '
                           'assert metadata_failure_detail(error) == "metadata_unsupported_extractor"; '
                           'wrapped = RuntimeError("fixture"); wrapped.__cause__ = error; '
                           'assert metadata_failure_detail(wrapped) == "metadata_unsupported_extractor"'),
    'ASR imports': 'from faster_whisper import WhisperModel; import ctranslate2',
    'Argos imports': ('import argostranslate.package, argostranslate.translate; '
                      'from argostranslate.translate import PackageTranslation, ITranslation; '
                      'assert issubclass(PackageTranslation, ITranslation); '
                      'assert callable(PackageTranslation.translate)'),
    'Neural translation imports': 'import transformers, sentencepiece, safetensors; from transformers import AutoTokenizer, AutoModelForSeq2SeqLM',
    'Flask imports': 'from flask import Flask',
    'Gradio imports': 'import gradio; from gradio import Blocks',
    'ZeroGPU imports': 'import spaces; import torch; from transformers import AutoModelForSpeechSeq2Seq',
}


def import_probes(*, gradio=True, zero_gpu=False):
    checks = []
    for name, code in IMPORT_GROUPS.items():
        if name == 'Gradio imports' and not gradio or name == 'ZeroGPU imports' and not zero_gpu:
            continue
        try:
            probe = subprocess.run([sys.executable, '-c', code], capture_output=True, timeout=60)
            checks.append(result(name, 'pass' if probe.returncode == 0 else 'fail', 'isolated import'))
        except (OSError, subprocess.SubprocessError):
            checks.append(result(name, 'fail', 'isolated import unavailable'))
    return checks


# Keep these CI-checked pins in sync with requirements.txt. The 3.12 lane
# qualifies a migration candidate, not a production runtime change.
DOWNLOADER_PINS = {(3, 10): "2026.10.21", (3, 11): "2026.11.23", (3, 12): "2026.11.23"}

# Documented ZeroGPU Python versions as checked on 2026-12-11:
# https://huggingface.co/docs/hub/spaces-zerogpu#supported-versions
# Platform compatibility is not the same as project CI or live GPU success.
ZEROGPU_DOCUMENTED_PYTHON = frozenset(((3, 10, 13), (3, 12, 12)))


def zerogpu_python_documented(version_info=None):
    version_info = sys.version_info if version_info is None else version_info
    return tuple(version_info[:3]) in ZEROGPU_DOCUMENTED_PYTHON


def render_zerogpu_python():
    label = ("ضمن الإصدارات الموثقة لـ ZeroGPU" if zerogpu_python_documented()
             else "غير مدرج ضمن إصدارات ZeroGPU الموثقة")
    return "توافق Python مع ZeroGPU: " + label + " (فحص الإصدار فقط؛ ليس اختبار GPU)"


def downloader_qualification(version_info=None):
    """Check installed package metadata, without importing or running yt-dlp."""
    version_info = sys.version_info if version_info is None else version_info
    expected = DOWNLOADER_PINS.get(tuple(version_info[:2]))
    if expected is None:
        return "unsupported_runtime", None
    try:
        actual = importlib.metadata.version("yt-dlp")
    except importlib.metadata.PackageNotFoundError:
        return "missing", expected
    except Exception:
        return "metadata_unavailable", expected
    return ("match" if actual == expected else "mismatch"), expected


def render_downloader_qualification():
    state, expected = downloader_qualification()
    labels = {
        "match": "مطابق للإصدار المؤهل",
        "mismatch": "لا يطابق الإصدار المؤهل",
        "missing": "غير مثبت",
        "metadata_unavailable": "تعذر قراءة بيانات الحزمة",
        "unsupported_runtime": "إصدار Python غير مؤهل في CI",
    }
    return "yt-dlp: " + labels[state] + (f"؛ المتوقع {expected}" if expected else "")


def movie_search_configuration(env=None):
    """Local configuration only. Never return secret values or make requests."""
    env = os.environ if env is None else env
    present = lambda key: bool(env.get(key, "").strip())
    return {
        "enabled": env.get("MOVIE_SEARCH_ENABLED", "0") == "1",
        "metadata": present("TMDB_API_KEY") or present("TMDB_ACCESS_TOKEN"),
        "omdb": present("OMDB_API_KEY"),
        "subdl": present("SUBDL_API_KEY"),
        "subsource": present("SUBSOURCE_API_KEY"),
        "wyzie": present("WYZIE_API_KEY"),
        "wyzie_all": env.get("WYZIE_ALL_SOURCES", "0") == "1",
        "opensubtitles": env.get("OPENSUBTITLES_ENABLED", "1") == "1" and all(present(k) for k in ("OPENSUBTITLES_API_KEY","OPENSUBTITLES_USERNAME","OPENSUBTITLES_PASSWORD")),
        "podnapisi": env.get("MOVIE_SEARCH_ENABLED", "0") == "1" and env.get("PODNAPISI_ENABLED", "1") == "1",
        "subtis": subtis_configured(env),
    }


def render_movie_search_configuration(env=None):
    env = os.environ if env is None else env
    state = movie_search_configuration(env)
    lines = ["البحث باسم الفيلم: " + ("مفعّل" if state["enabled"] else "غير مفعّل")]
    for label, key in (("TMDB", "metadata"), ("OMDb", "omdb"), ("Subdl", "subdl"),
                       ("SubSource", "subsource"), ("Wyzie", "wyzie"), ("OpenSubtitles API", "opensubtitles")):
        lines.append(label + ": " + ("مفتاح مهيأ" if state[key] else "غير مهيأ"))
    lines.append("Podnapisi: " + ("مفعّل (دون مفتاح)" if state["podnapisi"] else "غير مفعّل"))
    subtis_labels = {
        "movie_disabled": "غير مفعّل؛ البحث باسم الفيلم معطل",
        "disabled": "غير مفعّل",
        "duplicate_sources": "غير مفعّل؛ منع تكرار مصادر Wyzie",
        "storage_unconfirmed": "غير مفعّل؛ إعداد مضيف التخزين غير صالح أو غائب",
        "configured": "مهيأ محلياً؛ الاتصال غير مختبر",
    }
    lines.append("Subtis (Subliminal): " + subtis_labels[subtis_configuration_state(env)])
    lines.append("Wyzie — جميع المصادر: " + ("مفعّل" if state["wyzie_all"] else "غير مفعّل"))
    if state["enabled"] and not ((state["metadata"] or state["omdb"]) and any(state[k] for k in ("subdl","subsource","wyzie","opensubtitles","podnapisi","subtis"))):
        lines.append("إعدادات البحث غير مكتملة.")
    lines.append("وجود المفتاح لا يثبت صلاحية الاتصال بالخدمة.")
    return "\n".join(lines)


def render_corpus_counts(service, status):
    """Show verified active/on-disk counts separately from configured limits."""
    def number(value):
        return f"{value:,}" if type(value) is int and value >= 0 else "غير متاح"
    corpus = getattr(service, 'subtitle_corpus', None)
    active = getattr(corpus, 'entries', None)
    lines = ["العبارات في الفهرس النشط فعلياً: " + number(active),
             "العبارات في آخر فهرس محلي: " + number(status.get('entries')),
             "الحد المستهدف للفهرس (ليس عدداً فعلياً): " + number(status.get('max_entries'))]
    if status.get('state') in ('downloading', 'indexing'):
        stages = {'download': 'تنزيل قاعدة البيانات', 'scan': 'قراءة الصفوف',
                  'consensus': 'حساب توافق الأصوات', 'count': 'حساب الإحصاءات',
                  'select': 'إنشاء الفهرس', 'verify': 'فحص سلامة الفهرس',
                  'publish': 'اعتماد الفهرس المحلي'}
        stage = status.get('stage')
        if isinstance(stage, str) and stage in stages:
            lines.append("مرحلة الفهرسة الحالية: " + stages[stage])
            age = status.get('stage_seconds')
            guard_age = status.get('guard_seconds_ago')
            if type(age) is int and age >= 0:
                lines.append("الزمن في المرحلة الحالية (ثانية): " + number(age))
            if type(guard_age) is int and guard_age >= 0:
                lines.append("آخر تحقق ناجح من الموارد منذ (ثانية): " + number(guard_age))
            lines.append("هذه المؤشرات ليست نسبة إنجاز أو دليلاً على توقف الفهرسة.")
    if status.get('state') in ('indexing', 'ready'):
        lines.append("الصفوف المقروءة: " + number(status.get('scanned')))
        lines.append("الصفوف المقبولة مبدئياً قبل التصويت: " + number(status.get('eligible')))
    if status.get('state') == 'ready':
        voting = status.get('voting')
        if isinstance(voting,dict):
            for label,key in (("العبارات المصدرية الفريدة","unique_sources"),
                              ("مستبعدة: عدد الأفلام غير كافٍ","few_films"),
                              ("مستبعدة: أصوات متوافقة غير كافية","few_votes"),
                              ("مستبعدة: نسبة الاتفاق غير كافية","agreement"),
                              ("مؤهلة قبل حد السعة","qualified"),
                              ("مستبعدة بسبب حد السعة","capacity_excluded"),
                              ("عبارات لها أفلام متعارضة (عداد متداخل)","ambiguous_sources")):
                lines.append(label + ": " + number(voting.get(key)))
        else:
            lines.append("تفاصيل التصويت: غير متاحة في الفهرس الحالي.")
    if status.get('upgrade_failed') is True:
        lines.append("فشلت الترقية؛ تم الاحتفاظ بالفهرس السابق.")
    if (status.get('state') == 'ready' and type(active) is int
            and type(status.get('entries')) is int and status['entries'] > active):
        lines.append("الفهرس الجديد جاهز؛ يُفعّل عند بدء مهمة الفيديو التالية.")
    return lines


def render_gpu_recovery(gpu):
    """Read only fixed local diagnostics; never expose raw remote errors."""
    getter = getattr(gpu, 'recovery_status', None)
    if not callable(getter):
        return []
    try:
        status = getter()
    except Exception:
        return []
    if not isinstance(status, dict):
        return []
    labels = {
        'not_attempted': 'لم تتم محاولة بعد',
        'gpu_request_ok': 'نجح الطلب',
        'gpu_result_rejected': 'رُفضت نتيجة غير صالحة',
        'gpu_ticket_failed': 'تعذر تجهيز الطلب المحلي',
        'gpu_client_init_failed': 'تعذر تهيئة العميل',
        'gpu_request_failed': 'فشل الطلب البعيد؛ السبب التفصيلي غير متاح',
        'gpu_worker_unavailable': 'العامل غير جاهز',
        'gpu_worker_audio_failed': 'تعذر تجهيز الصوت داخل العامل',
        'gpu_worker_inference_failed': 'تعذر الاستدلال داخل العامل',
    }
    outcome = status.get('last_outcome')
    seconds = status.get('cooldown_seconds')
    lines = []
    if isinstance(outcome, str) and outcome in labels:
        lines.append("آخر نتيجة فعلية لـ ZeroGPU: " + labels[outcome])
    if type(seconds) is int and 0 <= seconds <= 120:
        lines.append(f"مدة تهدئة ZeroGPU المتبقية (ثانية): {seconds}")
    return lines


def render_runtime_outcomes():
    """Compact local summary of retained events, not independent jobs."""
    from runtime_safety import runtime_events
    counts = runtime_events.outcome_counts()
    failed = sum(counts[state] for state in ("failed", "auth_error", "rate_limited",
                                             "provider_error", "internal_error"))
    return ("أحداث التشخيص المحفوظة (حتى 6 ساعات، لا تمثل عدد المهام): "
            f"{sum(counts.values())}؛ ناجحة {counts['ok']}؛ جزئية {counts['partial']}؛ "
            f"بلا نتائج {counts['no_valid_results']}؛ أخطاء {failed}؛ "
            f"محجوبة {counts['blocked']}؛ بديلة {counts['fallback']}؛ ملغاة {counts['cancelled']}")


def render_diagnostics(service, checks):
    """Expose fixed labels only; never URLs, filesystem paths, or raw errors."""
    states = {'ready': 'جاهز محليا', 'active': 'مهيأ للاستخدام', 'disabled': 'غير مفعل',
              'manual': 'تجهيز يدوي', 'waiting': 'في الانتظار', 'downloading': 'جاري التنزيل',
              'indexing': 'جاري الفهرسة', 'preparing': 'جاري التجهيز', 'retry_wait': 'بانتظار إعادة المحاولة',
              'unavailable': 'غير متاح', 'inference_failed': 'تعذر الاستدلال', 'stopped': 'متوقف'}
    version, expected = python_runtime()
    lines = ['🔧 فحص التشغيل المحلي', 'Telegram: تم استلام أمر الفحص',
             f'Python: {version} — ' + ('مطابق للهدف 3.11' if expected else 'مختلف عن الهدف 3.11')]
    lines.append('بصمة المصدر v1: ' + source_fingerprint())
    lines.append(render_downloader_qualification())
    lines.append(render_zerogpu_python())
    labels = {'SQLite WAL roundtrip': 'اختبار SQLite', 'FFmpeg/FFprobe roundtrip': 'اختبار الصوت FFmpeg'}
    for item in checks:
        if item['check'] in labels:
            lines.append(labels[item['check']] + ': ' + ('ناجح' if item['status'] == 'pass' else 'فشل'))
    for label, getter in [('OpenSubtitles', service.corpus_setup.status), ('OPUS-MT', service.opus_status), ('NLLB-200', service.nllb_status)]:
        try:
            status = getter()
            state = states.get(status.get('state'), 'غير معروف')
        except Exception:
            status = {}
            state = 'تعذر الفحص'
        lines.append(f'{label}: {state}')
        if label == 'OpenSubtitles':
            lines.extend(render_corpus_counts(service, status))
    gpu = getattr(service, 'zero_gpu', None)
    gpu_state = {'ready': 'مهيأ تجريبيا', 'success': 'نجح آخر طلب', 'fallback': 'CPU بديل'}
    lines.append('ZeroGPU: ' + (gpu_state.get(getattr(gpu, 'state', None), 'غير معروف') if gpu is not None else 'غير مفعل أو غير متاح'))
    lines.extend(render_gpu_recovery(gpu))
    modes = {"standard": "الاعتيادي", "fast": "السريع (تجريبي)", "quality": "الجودة (تجريبي)"}
    mode = getattr(service, "processing_mode", None)
    beam = getattr(service, "whisper_beam", None)
    batch = getattr(service, "whisper_batch_size", None)
    if isinstance(mode, str) and mode in modes and type(beam) is int and type(batch) is int:
        lines.append(f"وضع المعالجة: {modes[mode]} | Beam: {beam} | Batch: {batch}")
    from asr_metrics import asr_metrics
    lines.extend(asr_metrics.render())
    lines.append('الاستئناف: ' + ('مهيأ محليا' if service.resume_store.path else 'غير متاح'))
    lines.append(render_movie_search_configuration())
    relay = RelaySettings.from_env()
    lines.append('Cloudflare: ' + {'disabled': 'غير مفعّل', 'invalid': 'إعداد غير صالح',
                                   'configured': 'مهيأ محلياً فقط؛ مسار Podnapisi الاحتياطي مفعّل، الاتصال غير مختبر'}[relay.state])
    browser = BrowserSettings.from_env()
    lines.append('Browser Run: ' + {'disabled': 'غير مفعّل', 'invalid': 'إعداد غير صالح',
                                    'configured': 'مهيأ محلياً؛ الاتصال غير مختبر'}[browser.state])
    lines.append('Smart Audio: ' + ('مفعّل اختيارياً' if smart_audio_enabled() else 'المسار الأصلي'))
    from long_video_delivery import enabled as long_video_enabled
    lines.append('الفيديو الطويل: ' + ('مفعّل اختيارياً؛ يلزم تحقق المصدر والموارد' if long_video_enabled() else 'غير مفعّل؛ الحد التلقائي خمس ساعات'))
    lines.append(render_runtime_outcomes())
    lines.append('هذا فحص محلي؛ لا يشغّل النماذج. إحصاءات ASR من التشغيل السابق وليست اختبار سرعة أو دقة مقارناً.')
    return '\n'.join(lines)
