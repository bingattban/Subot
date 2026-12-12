import asyncio
import os
import re
import logging
import secrets
import io
from job_status import JobRegistry, duration, number
from runtime_diagnostics import local_probes, render_diagnostics
from runtime_safety import runtime_events
from contextlib import suppress
from typing import Optional, Dict, Any

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from types import SimpleNamespace
from video_selection import VideoChoices, callback_owner, render_choice
from browser_client import select_candidates
from long_video_delivery import enabled as long_video_enabled, valid_consent, build_parts, KINDS
from telegram.ext import ContextTypes

from subtitle_service import SubtitleService
from video_duration import VideoDurationError
from config import WHISPER_MODEL, TEMP_DIRECTORY, CACHE_TTL_SECONDS

logger = logging.getLogger(__name__)

# كائن الخدمة يبقى واحداً طوال فترة تشغيل البوت.
# SubtitleService نفسه يتولى الاحتفاظ بـ Whisper والكاش لمدة 3 ساعات.
subtitle_service = SubtitleService(
    WHISPER_MODEL,
    TEMP_DIRECTORY,
    CACHE_TTL_SECONDS,
)

# مهمة واحدة فعالة لتخصيص موارد CPU لها.
# الطلبات الأخرى تنتظر دون حد زمني للمهمة.
MAX_CONCURRENT_JOBS = 1
job_semaphore = asyncio.Semaphore(MAX_CONCURRENT_JOBS)
job_registry = JobRegistry()
video_choices = VideoChoices()


def clean_filename(filename: str) -> str:
    """تنظيف اسم الفيديو من الرموز غير الصالحة لتسمية الملفات."""
    if not filename:
        return "subtitle"

    cleaned = re.sub(r"[\x00-\x1f\\/*?:\"<>|]", "", str(filename))
    cleaned = " ".join(cleaned.split()).strip(" .")

    return cleaned[:100] if cleaned else "subtitle"


def _format_duration(duration: Optional[float]) -> str:
    """
    تنسيق مدة الفيديو دون وضع أي حد عليها.
    يعرض الساعات أيضاً عند المقاطع الطويلة.
    """
    if duration is None:
        return "غير معروفة"

    try:
        total_seconds = max(0, int(duration))
    except (TypeError, ValueError, OverflowError):
        return "غير معروفة"

    if total_seconds == 0:
        return "غير معروفة"

    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)

    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}"

    return f"{minutes}:{seconds:02d}"


def _format_progress_time(seconds: Any) -> str:
    """تنسيق زمن التقدم في Whisper."""
    try:
        total_seconds = max(0, int(float(seconds)))
    except (TypeError, ValueError, OverflowError):
        return "0:00"

    hours, remainder = divmod(total_seconds, 3600)
    minutes, secs = divmod(remainder, 60)

    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"

    return f"{minutes}:{secs:02d}"


def _format_bytes(value: Any) -> str:
    """تنسيق عدد البايتات في رسائل تقدم التحميل."""
    try:
        size = number(value) or 0.0
    except (TypeError, ValueError, OverflowError):
        return "0 B"

    units = ("B", "KB", "MB", "GB")
    unit_index = 0

    while size >= 1024 and unit_index < len(units) - 1:
        size /= 1024
        unit_index += 1

    if unit_index == 0:
        return f"{int(size)} {units[unit_index]}"

    return f"{size:.1f} {units[unit_index]}"


def _progress_bar(percent: int, width: int = 16) -> str:
    """إنشاء شريط تقدم نصي مناسب لرسالة Telegram."""
    percent = max(0, min(100, int(percent)))
    filled = round((percent / 100) * width)
    return "█" * filled + "░" * (width - filled)


def _render_progress(payload: Dict[str, Any]) -> str:
    """تحويل حدث التقدم القادم من SubtitleService إلى رسالة للمستخدم."""
    stage = str(payload.get("stage") or "")
    percent = min(100, int(number(payload.get("percent")) or 0))
    current = payload.get("current")
    total = payload.get("total")
    message = str(payload.get("message") or "").strip()

    stage_titles = {
        "download": "🎧 جاري تحميل وتجهيز الصوت",
        "model": "🤖 جاري تجهيز نموذج Whisper",
        "transcribe": "🧠 جاري تفريغ الصوت بالذكاء الاصطناعي",
        "prepare_translation": "🌐 جاري تجهيز محرك التعريب",
        "translate": "🌐 جاري تعريب الترجمة",
        "output": "📝 جاري إنشاء ملفات الترجمة",
        "cache": "⚡ تم العثور على نتيجة محفوظة في الكاش",
    }

    title = stage_titles.get(stage, "⏳ جاري المعالجة")
    lines = [title, ""]
    if number(payload.get("percent")) is not None:
        lines.append(f"{_progress_bar(percent)} {percent}% من المرحلة")
    else:
        lines.append("جاري المعالجة؛ النسبة غير معروفة")

    if stage == "translate" and total:
        try:
            current_int = int(current or 0)
            total_int = int(total)
            lines.extend([
                "",
                f"📝 المقاطع: {current_int} / {total_int}",
            ])
        except (TypeError, ValueError, OverflowError):
            pass

    elif stage == "transcribe":
        if current is not None:
            current_text = _format_progress_time(current)

            if total:
                total_text = _format_progress_time(total)
                lines.extend([
                    "",
                    f"⏱ تم تحليل: {current_text} / {total_text}",
                ])
            else:
                lines.extend([
                    "",
                    f"⏱ تم تحليل: {current_text}",
                ])

    elif stage == "download" and current is not None:
        current_text = _format_bytes(current)

        if total:
            total_text = _format_bytes(total)
            lines.extend([
                "",
                f"📥 التحميل: {current_text} / {total_text}",
            ])

    if message:
        lines.extend([
            "",
            message,
        ])

    return "\n".join(lines)


class TelegramProgressReporter:
    """
    يستقبل callbacks من Thread المعالجة ويحوّلها إلى تعديلات آمنة
    لرسالة Telegram، مع دمج التحديثات السريعة لتجنب Flood Limits.
    """

    def __init__(self, telegram_message, record=None):
        self.record = record
        self.message = telegram_message
        self.loop = asyncio.get_running_loop()
        self.queue = asyncio.Queue(maxsize=1)
        self.task = None
        self.closed = False

        self.last_stage = None
        self.last_percent = -1
        self.last_text = None
        self.last_edit_time = None
        self.retry_until = 0.0

    def start(self):
        if self.task is None:
            self.task = asyncio.create_task(
                self._worker(),
                name="telegram-progress-reporter",
            )

    def callback(self, payload: Dict[str, Any]):
        """
        هذه الدالة Sync عمداً لأنها تُستدعى من SubtitleService
        داخل asyncio.to_thread.
        """
        if self.closed:
            return

        event = dict(payload)

        try:
            self.loop.call_soon_threadsafe(
                self._enqueue_latest,
                event,
            )
        except RuntimeError:
            pass

    def _enqueue_latest(self, payload: Dict[str, Any]):
        if self.closed:
            return

        if self.record is not None:
            self.record.event(payload)

        # نحتفظ بأحدث حدث فقط إذا كانت المعالجة أسرع من Telegram.
        if self.queue.full():
            try:
                self.queue.get_nowait()
            except asyncio.QueueEmpty:
                pass

        try:
            self.queue.put_nowait(payload)
        except asyncio.QueueFull:
            pass

    async def _worker(self):
        try:
            while True:
                payload = await self.queue.get()

                stage = str(payload.get("stage") or "")
                percent = min(100, int(number(payload.get("percent")) or 0))

                stage_changed = stage != self.last_stage
                percent_changed = abs(percent - self.last_percent)

                now = self.loop.time()
                elapsed = now - self.last_edit_time if self.last_edit_time is not None else float("inf")

                # نعطي تغييرات المرحلة والأحداث النهائية الأولوية.
                force_update = (
                    stage_changed
                    or percent >= 100
                    or self.last_percent < 0
                )

                # في نفس المرحلة نحدث تقريباً كل 3% مع فاصل زمني،
                # حتى لا نصطدم بقيود Telegram.
                if not force_update:
                    if percent_changed < 3:
                        continue

                # حتى تغييرات المرحلة تخضع للفاصل لتجنب إغراق Telegram.
                wait = max(0.0, 1.25 - elapsed, self.retry_until - now)
                if wait:
                    await asyncio.sleep(wait)
                    if not self.queue.empty():
                        payload = self.queue.get_nowait()
                        stage = str(payload.get("stage") or "")
                        percent = min(100, int(number(payload.get("percent")) or 0))

                text = _render_progress(payload)
                if self.record is not None:
                    text += "\n\nالوقت المنقضي: " + duration(self.record.elapsed())
                    if self.record.engines:
                        text += "\nالمسارات المستخدمة: " + "، ".join(sorted(self.record.engines))

                if text == self.last_text:
                    continue

                try:
                    self.last_edit_time = self.loop.time()
                    await self.message.edit_text(text)

                    self.last_stage = stage
                    self.last_percent = percent
                    self.last_text = text
                    self.last_edit_time = self.loop.time()

                except Exception as e:
                    # خطأ تحديث الرسالة لا يجب أن يوقف الترجمة نفسها.
                    delay = getattr(e, "retry_after", None)
                    if hasattr(delay, "total_seconds"):
                        delay = delay.total_seconds()
                    self.retry_until = self.loop.time() + (number(delay) or 0)
                    logger.debug("Progress edit failed: %s", type(e).__name__)

        except asyncio.CancelledError:
            raise

    async def stop(self):
        self.closed = True

        if self.task is not None:
            self.task.cancel()

            with suppress(asyncio.CancelledError):
                await self.task

            self.task = None


async def _safe_edit(message, text):
    try:
        await message.edit_text(text)
    except Exception as exc:
        logger.debug("Status edit failed: %s", type(exc).__name__)


async def _safe_delete(message):
    try:
        await message.delete()
    except Exception as exc:
        logger.debug("Status delete failed: %s", type(exc).__name__)


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message:
        await update.message.reply_text(job_registry.render(_resume_owner(update)))


async def diagnostics_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Match /report and /testproviders even when called outside the router.
    from runtime_safety import owner_id
    try:
        owner = owner_id(os.getenv("BOT_OWNER_ID"))
    except ValueError:
        return
    if (owner is None or getattr(getattr(update, "effective_user", None), "id", None) != owner
            or getattr(getattr(update, "effective_chat", None), "type", None) != "private"
            or not getattr(update, "message", None)):
        return
    checks = await _run_service(local_probes, TEMP_DIRECTORY)
    await update.message.reply_text(render_diagnostics(subtitle_service, checks))


relay_check_lock = asyncio.Lock()


async def test_relay_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Manual private-owner preflight; no upstream requests or activation."""
    if not update.message or callback_owner(update) is None:
        return
    if relay_check_lock.locked():
        await update.message.reply_text("فحص Cloudflare قيد التنفيذ بالفعل.")
        return
    async with relay_check_lock:
        from tools.relay_preflight import load_settings, checks
        try:
            results = await _run_service(lambda: checks(load_settings()))
        except Exception:
            await update.message.reply_text("تعذر إجراء فحص Cloudflare.")
            return
        labels = {
            "configuration": "إعدادات الربط المحلية",
            "wrong_route_rejected": "رفض المسار غير الصحيح",
            "wrong_method_rejected": "رفض الطريقة غير الصحيحة",
            "missing_auth_rejected": "رفض الطلب دون مفتاح",
            "authenticated_invalid_operation_rejected": "المصادقة بالمفتاح المشترك",
        }
        lines = ["فحص ربط Cloudflare من بيئة البوت:"]
        for key,label in labels.items():
            lines.append(label + ": " + ("ناجح" if results.get(key) is True
                         else "فشل أو لم يُختبر" if key in results else "لم يُختبر"))
        lines.append("لم يُختبر المزود الخارجي، ولم تتغير إعدادات التفعيل.")
        await update.message.reply_text("\n".join(lines))


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await start_command(update, context)


async def _run_service(func, *args, **kwargs):
    """
    تشغيل عمليات yt-dlp / Argos / Whisper الثقيلة خارج event loop
    حتى يبقى بوت Telegram مستجيباً أثناء المعالجة.
    """
    return await asyncio.to_thread(func, *args, **kwargs)


async def _send_outputs(
    update: Update,
    output_files: dict,
    safe_filename: str,
    caption_prefix: str,
    resume_key=None,
):
    """إرسال ملفات SRT/VTT/TXT الناتجة مع التحقق من وجودها."""
    from asyncio import CancelledError
    from runtime_safety import runtime_events as events

    store = subtitle_service.resume_store
    try:
        saved = await _run_service(store.save_outputs, resume_key, output_files, safe_filename, caption_prefix)
        if resume_key:
            # Never bypass a durable outbox when persistence or verification fails.
            if not saved:
                raise RuntimeError("Could not persist delivery outbox")
            snapshot = await _run_service(store.read_outputs, resume_key)
            if snapshot is None:
                raise RuntimeError("Could not verify delivery outbox")
    except CancelledError:
        events.record("video", "delivery", "cancelled", detail="delivery_cancelled")
        raise
    except Exception:
        events.record("video", "delivery", "failed", detail="delivery_outbox_failed")
        raise
    if resume_key:
        await _send_saved_outputs(update, resume_key, snapshot)
        return

    # Validate every output before sending any file, even without a durable outbox.
    try:
        for format_type in ("srt", "vtt", "txt"):
            filepath = output_files.get(format_type)
            if not filepath or not os.path.isfile(filepath) or os.path.getsize(filepath) == 0:
                raise RuntimeError(f"Missing or empty output: {format_type}")
    except Exception:
        events.record("video", "output_validation", "failed", detail="output_files_invalid")
        raise
    events.record("video", "output_validation", "ok", detail="output_files_ready", count=3)

    sent_count = 0
    detail = "delivery_failed"
    try:
        for format_type in ("srt", "vtt", "txt"):
            with open(output_files[format_type], "rb") as file_obj:
                await update.message.reply_document(
                    document=file_obj,
                    filename=f"{safe_filename}.{format_type}",
                    caption=f"{caption_prefix} ({format_type.upper()})",
                )
            sent_count += 1
        detail = "delivery_finalize_failed"
        await _run_service(store.finish, resume_key)
    except CancelledError:
        events.record("video", "delivery", "cancelled", detail="delivery_cancelled", count=sent_count)
        raise
    except Exception:
        events.record("video", "delivery", "failed", detail=detail, count=sent_count)
        raise
    events.record("video", "delivery", "ok", count=sent_count)


async def _send_saved_outputs(update, key, snapshot):
    from asyncio import CancelledError
    from runtime_safety import runtime_events as events

    sent_count = 0
    detail = "delivery_outbox_failed"
    try:
        filename, caption, files, sent = snapshot
        for index, kind in enumerate(("srt", "vtt", "txt")):
            detail = "delivery_outbox_failed"
            if sent & (1 << index):
                continue
            with io.BytesIO(files[kind]) as file_obj:
                detail = "delivery_failed"
                await update.message.reply_document(document=file_obj, filename=f"{filename}.{kind}",
                                                    caption=f"{caption} ({kind.upper()})")
            sent_count += 1
            detail = "delivery_ack_failed"
            if not await _run_service(subtitle_service.resume_store.mark_sent, key, kind):
                # Telegram may have received this document, but the local
                # acknowledgement failed. Stop rather than send more untracked files.
                raise RuntimeError("Delivery acknowledgement unavailable")
        detail = "delivery_finalize_failed"
        if not await _run_service(subtitle_service.resume_store.finish_delivery, key):
            raise RuntimeError("Could not finalize delivery outbox")
    except CancelledError:
        events.record("video", "delivery", "cancelled", detail="delivery_cancelled", count=sent_count)
        raise
    except Exception:
        events.record("video", "delivery", "failed", detail=detail, count=sent_count)
        raise
    events.record("video", "delivery", "ok", count=sent_count)


def _resume_owner(update):
    chat, user = update.effective_chat, update.effective_user
    if chat is None or user is None:
        return None
    return f"{chat.id}:{user.id}"


async def resume_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    owner = _resume_owner(update)
    if long_video_enabled() and callback_owner(update) is not None and owner:
        pending = await _run_service(subtitle_service.resume_store.latest_long, owner)
        if pending:
            await _run_confirmed_long(update, key=pending[0])
            return
    url = await _run_service(subtitle_service.resume_store.latest, owner) if owner else None
    if not url:
        await update.message.reply_text("لا توجد مهمة محفوظة للاستئناف. يمكنك إعادة إرسال رابط الفيديو.")
        return
    await handle_message(update, context, resume_url=url)


async def start_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    """Handle /start command."""
    if not update.message:
        return

    welcome_message = (
        "مرحباً بك في بوت الترجمة العربية! 🇸🇦\n\n"
        "أرسل رابط فيديو من أي موقع مدعوم. تتم المعالجة التلقائية حتى 5 ساعات؛ عند تعذر إثبات المدة أو تجاوزها قد تظهر خيارات التحقق والاختيار.\n\n"
        "المواقع المدعومة: يوتيوب، فيميو، فيسبوك، انستغرام، تيك توك، "
        "وغيرها الكثير.\n\n"
        "كيفية الاستخدام:\n"
        "1. أرسل رابط الفيديو\n"
        "2. انتظر حتى تكتمل المعالجة\n"
        "3. استلم ملفات الترجمة\n\n"
        "لمتابعة تجهيز المكتبة والنماذج: /library\n"
        "لمتابعة حالة طلباتك: /status\n"
        "للمساعدة: /help\n"
        "لفحص بيئة التشغيل: /diagnostics (عند ضبط BOT_OWNER_ID)\n"
        "لتنزيل تقرير التشغيل الآمن للمالك: /report\n"
        "لتنزيل سجل التشغيل (آخر 6 ساعات): /logs\n"
        "لاستئناف آخر مهمة غير مكتملة: /resume"
    )

    from movie_telegram import movie_search_enabled
    if movie_search_enabled():
        welcome_message += ("\n\nللبحث عن ترجمة جاهزة أرسل اسم الفيلم والسنة، مثال: Inception 2010."
                            "\nتُرسل الترجمة بلغتها الأصلية وفق أولوية اللغات، دون تعريب آلي.")
    await update.message.reply_text(
        welcome_message
    )


async def library_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    status = subtitle_service.corpus_setup.status()
    labels = {
        "waiting": "في انتظار بدء التجهيز", "disabled": "معطلة",
        "manual": "التجهيز التلقائي معطل", "downloading": "جاري تنزيل المصدر",
        "indexing": "جاري بناء الفهرس", "ready": "جاهزة للطلبات الجديدة",
        "retry_wait": "تعذر التجهيز؛ ستتم إعادة المحاولة تلقائيا",
        "unavailable": "غير متاحة حاليا؛ يستمر محرك الترجمة العادي",
        "stopped": "متوقفة",
    }
    msg = "مكتبة OpenSubtitles: " + labels.get(status["state"], status["state"])
    if "entries" in status:
        msg += f"\nالعبارات المفهرسة: {status['entries']:,}"
    model = subtitle_service.opus_status()
    model_labels = {"preparing": "جاري تنزيل النموذج وتحويله", "active": "محدد للترجمة الإنجليزية (يحمّل عند الحاجة)",
                    "ready": "جاهز للطلب التالي", "inference_failed": "تعذر الاستدلال؛ Argos بديل"}
    msg += "\nOPUS-MT: " + model_labels.get(model["state"], labels.get(model["state"], model["state"]))
    nllb = subtitle_service.nllb_status()
    msg += "\nNLLB-200: " + ({"active": "متاح للغات المدعومة (تجريبي)", "disabled": "اختياري غير مفعل"}.get(nllb["state"], model_labels.get(nllb["state"], labels.get(nllb["state"], nllb["state"]))))
    gpu = subtitle_service.zero_gpu
    gpu_status = {"ready": "مهيأ للاختبار", "success": "نجح آخر طلب GPU", "fallback": "تعذر GPU؛ CPU بديل"}
    msg += "\nZeroGPU: " + (gpu_status.get(gpu.state, "غير متاح") if gpu else "CPU (GPU غير مفعل أو غير متاح)")
    msg += "\nيمكنك إرسال الفيديوهات أثناء التجهيز.\nتابع طلباتك بالأمر /status."
    await update.message.reply_text(msg)


async def handle_message(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    resume_url=None,
):
    """Handle incoming messages containing video URLs."""
    if not update.message or not update.message.text:
        return

    url = (resume_url or update.message.text).strip()
    if resume_url is None:
        from movie_telegram import movie_search_enabled, movie_telegram
        if movie_search_enabled():
            from providers import extract_http_url
            extracted = extract_http_url(url)
            if not extracted:
                await movie_telegram.handle(update, context)
                return
            url = extracted

    if not url:
        return

    record = job_registry.add(_resume_owner(update))
    try:
        await _handle_job(update, url, resume_url, record)
    finally:
        job_registry.remove(record)


async def _offer_video_choice(update, url, candidate, confirming=False):
    owner = callback_owner(update)
    if owner is None or candidate is None:
        return False
    token = video_choices.offer(owner, url, candidate, confirming)
    if token is None:
        return False
    actions = [("تأكيد الاختيار", "confirm"), ("رجوع", "back")] if confirming else [
        ("اختيار الفيديو" if candidate.long else "التحقق من المدة", "select"),
        ("تحديث البيانات", "refresh")]
    rows = [[InlineKeyboardButton(label, callback_data=f"vs:{token}:{action}")] for label, action in actions]
    rows.append([InlineKeyboardButton("إلغاء", callback_data=f"vs:{token}:cancel")])
    message = render_choice(candidate, confirming)
    if long_video_enabled() and valid_consent(candidate.identity,candidate.seconds):
        message = message.replace("المعالجة الطويلة غير متاحة حتى اكتمال المرحلة 64؛ لن يبدأ التفريغ الآن.",
                                  "بعد التأكيد يبدأ التحقق من المصدر والموارد ثم المعالجة الكاملة إن كان مؤهلاً.")
        message = message.replace("يحتاج إلى اختيار صريح ومعالجة طويلة لاحقاً.",
                                  "يحتاج إلى اختيار صريح وتأكيد مستقل قبل المعالجة.")
    await update.message.reply_text(message, reply_markup=InlineKeyboardMarkup(rows))
    return True


async def _offer_browser_choices(update, options):
    owner = callback_owner(update)
    if owner is None:
        return False
    tokens = video_choices.offer_many(owner, options)
    if not tokens:
        return False
    lines = ["لا يوجد فيديو مطابق لحد المعالجة التلقائية (5 ساعات). اختر مرشحاً حقيقياً:"]
    rows = []
    for index, ((url, candidate), token) in enumerate(zip(options, tokens), 1):
        lines.append(f"{index}. {candidate.title} | {_format_duration(candidate.seconds)} | {candidate.source}"
                     + (f" | {candidate.quality}" if candidate.quality else "")
                     + (" — يحتاج تأكيداً" if candidate.long else " — يلزم التحقق من المدة"))
        rows.append([InlineKeyboardButton(f"اختيار الفيديو {index}", callback_data=f"vs:{token}:select"),
                     InlineKeyboardButton("تحديث", callback_data=f"vs:{token}:refresh")])
    rows.append([InlineKeyboardButton("إلغاء", callback_data=f"vs:{tokens[0]}:cancel")])
    await update.message.reply_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(rows))
    return True


async def video_choice_callback(update, context):
    query = getattr(update, "callback_query", None)
    owner = callback_owner(update)
    if query is None or owner is None:
        return
    match = re.fullmatch(r"vs:([0-9a-f]{24}):(select|refresh|confirm|back|cancel)", query.data or "")
    item = video_choices.consume(owner, match[1], match[2]) if match else None
    if item is None:
        await query.answer("الخيار منتهٍ أو غير صالح. أعد إرسال الرابط.", show_alert=True)
        return
    action = match[2]
    await query.answer()
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except Exception:
        pass
    message = getattr(query, "message", None)
    if not callable(getattr(message, "reply_text", None)):
        return
    target = SimpleNamespace(message=message, effective_chat=update.effective_chat,
                             effective_user=update.effective_user)
    if action == "cancel":
        await message.reply_text("تم إلغاء اختيار الفيديو.")
        return
    if action == "back":
        await _offer_video_choice(target, item.url, item.candidate)
        return
    if action == "select" and item.candidate.long:
        await _offer_video_choice(target, item.url, item.candidate, confirming=True)
        return
    if action == "confirm" and long_video_enabled():
        if not item.confirming or not valid_consent(item.candidate.identity,item.candidate.seconds):
            await message.reply_text("لا يمكن تأكيد هذه المدة ضمن الموارد المتاحة.")
            return
        await _run_confirmed_long(target, url=item.url, candidate=item.candidate)
        return
    record = job_registry.add(_resume_owner(target))
    try:
        await _handle_job(target, item.url, None, record, selected=item.candidate,
                          confirm_long=action == "confirm", refresh_only=action == "refresh")
    finally:
        job_registry.remove(record)


async def _run_confirmed_long(update, *, key=None, url=None, candidate=None):
    """Separate consent-bound path; ordinary URL jobs never call it."""
    if not long_video_enabled() or callback_owner(update) is None:
        return
    owner = _resume_owner(update)
    if not owner or (key is None and (candidate is None or
            not valid_consent(candidate.identity,candidate.seconds))):
        return
    from asyncio import CancelledError
    from runtime_safety import runtime_events as events
    record = job_registry.add(owner)
    status = None
    delivery_phase = None
    sent_count = 0
    try:
        status = await update.message.reply_text("⏳ تم اختيار معالجة الفيديو الطويل؛ جاري الانتظار والتحقق.")
        async with job_semaphore:
            record.activate()
            store = subtitle_service.resume_store
            if key is None:
                key = await _run_service(store.begin_long,owner,url,candidate.identity,
                                         candidate.seconds,clean_filename(candidate.title))
            pending = await _run_service(store.read_long,key,owner) if key else None
            if pending is None:
                raise RuntimeError("Long consent unavailable")
            url,identity,seconds,filename,total = pending
            job_token = subtitle_service.begin_job(secrets.token_hex(8))
            reporter = None
            try:
                if total == 0:
                    record.note("metadata")
                    reporter = TelegramProgressReporter(status,record)
                    reporter.start()
                    try:
                        outputs = await _run_service(
                            subtitle_service.generate_confirmed_long_video_from_url,
                            url,identity,seconds,confirmed=True,
                            progress_callback=reporter.callback)
                    finally:
                        await reporter.stop()
                        reporter = None
                    delivery_phase = ("output_validation", "long_output_invalid")
                    parts = await _run_service(build_parts,outputs["srt"])
                    delivery_phase = ("delivery", "long_outbox_failed")
                    if not await _run_service(store.save_long_parts,key,owner,parts):
                        raise RuntimeError("Long outbox could not be saved")
                    total = len(parts)//3
                    del parts
                # Validate every payload and acknowledgement before sending
                # any new files, including on explicit /resume.
                delivery_phase = ("output_validation", "long_output_invalid")
                for part in range(1,total+1):
                    for kind in KINDS:
                        if await _run_service(store.long_part,key,owner,part,kind) is None:
                            raise RuntimeError("Long outbox incomplete")
                events.record("video", "output_validation", "ok", detail="output_files_ready")
                delivery_phase = ("delivery", "long_outbox_failed")
                record.note("send")
                await _safe_edit(status,"📤 جاري إرسال ملفات الفيديو الطويل...")
                for part in range(1,total+1):
                    for kind in KINDS:
                        delivery_phase = ("delivery", "long_outbox_failed")
                        item = await _run_service(store.long_part,key,owner,part,kind)
                        if item is None:
                            raise RuntimeError("Long outbox unavailable")
                        data,sent = item
                        if sent:
                            continue
                        suffix = f"_part{part:02d}" if total>1 else ""
                        with io.BytesIO(data) as stream:
                            delivery_phase = ("delivery", "delivery_failed")
                            await update.message.reply_document(
                                document=stream,filename=f"{filename}{suffix}.{kind}",
                                caption=f"الترجمة العربية — الجزء {part}/{total} ({kind.upper()})")
                        sent_count += 1
                        delivery_phase = ("delivery", "delivery_ack_failed")
                        if not await _run_service(store.mark_long_sent,key,owner,part,kind):
                            raise RuntimeError("Long delivery acknowledgement unavailable")
                delivery_phase = ("delivery", "delivery_finalize_failed")
                if not await _run_service(store.finish_long,key,owner):
                    raise RuntimeError("Long delivery finalization unavailable")
                events.record("video", "delivery", "ok", count=sent_count)
                delivery_phase = None
                record.note("done")
                await _safe_edit(status,"✅ اكتمل إرسال ترجمة الفيديو الطويل.")
            finally:
                if reporter is not None:
                    await reporter.stop()
                try:
                    await _run_service(subtitle_service.cleanup)
                finally:
                    subtitle_service.end_job(job_token)
    except CancelledError:
        if delivery_phase is not None:
            events.record("video", "delivery", "cancelled", detail="delivery_cancelled", count=sent_count)
        raise
    except Exception as exc:
        if delivery_phase is not None:
            stage, detail = delivery_phase
            events.record("video", stage, "failed", detail=detail, count=sent_count)
        record.note("failed")
        logger.warning("Confirmed long processing stopped (%s)",type(exc).__name__)
        if status is not None:
            await _safe_edit(status,"تعذرت معالجة أو إرسال الفيديو الطويل. تحقق من المصدر والموارد، واستخدم /resume لاستئناف المهمة المحفوظة.")
    finally:
        job_registry.remove(record)


async def _handle_job(update, url, resume_url, record, selected=None, confirm_long=False, refresh_only=False):
    processing_msg = await update.message.reply_text(
        "⏳ جاري تجهيز الطلب..."
    )

    # إذا كانت المهمة الحالية مشغولة، يبقى الطلب هنا منتظراً دون تشغيل
    # yt-dlp أو Whisper أو Argos حتى تتوفر خانة.
    if job_semaphore.locked():
        await _safe_edit(processing_msg,
            "🕒 يوجد فيديو قيد المعالجة حالياً.\n"
            "تم وضع هذا الرابط في الانتظار وسيبدأ تلقائياً "
            "عند انتهاء المهمة الحالية."
        )

    async with job_semaphore:
        record.activate()
        if resume_url and await _run_service(subtitle_service.resume_store.latest, _resume_owner(update)) != resume_url:
            record.note("failed")
            logger.info("Video resume request no matching pending job")
            await _safe_edit(processing_msg, "لا توجد مهمة مطابقة تحتاج إلى الاستئناف الآن.")
            return
        job_id = secrets.token_hex(8)
        job_token = subtitle_service.begin_job(job_id)

        status_msg = None
        progress_reporter = None
        resume_key = None

        try:
            await _safe_edit(processing_msg,
                "⏳ جاري التحقق من الرابط..."
            )

            is_valid = await _run_service(
                subtitle_service.validate_url,
                url,
            )

            if not is_valid:
                record.note("failed")
                logger.info("Video request rejected: invalid URL syntax")
                await _safe_edit(processing_msg,
                    "❌ رابط غير صالح. الرجاء إرسال رابط فيديو صحيح."
                )
                return

            # Re-extract metadata and compare identity before a selected
            # request can read a prior outbox or start any expensive work.
            selected_info = None
            if selected is not None:
                record.note("metadata")
                selected_info = await _run_service(subtitle_service.get_video_info, url,
                                                   expected_identity=selected.identity)
                if selected_info is None:
                    record.note("failed")
                    await _safe_edit(processing_msg, "تعذر إعادة التحقق من الفيديو. أعد إرسال الرابط.")
                    return
                if confirm_long or refresh_only:
                    record.note("failed")
                    await _safe_edit(processing_msg, "أصبحت المدة مؤهلة للمعالجة التلقائية. أعد إرسال الرابط لبدء المعالجة.")
                    return

            owner = _resume_owner(update)
            if owner:
                resume_key = await _run_service(subtitle_service.resume_store.begin, owner, url)
            snapshot = await _run_service(subtitle_service.resume_store.read_outputs, resume_key)
            if snapshot is not None:
                await _safe_edit(processing_msg, "📤 تم استرجاع الملفات المكتملة. جاري استئناف الإرسال...")
                record.note("send", engines=("كاش الملفات",))
                await _send_saved_outputs(update, resume_key, snapshot)
                record.note("done")
                runtime_events.record("video", "job_timing", "ok", detail="resumed_delivery", elapsed=record.elapsed())
                await _safe_edit(processing_msg, "✅ تم استكمال إرسال الترجمة!\nالوقت المنقضي: " + duration(record.elapsed()))
                return

            await _safe_edit(processing_msg,
                "📊 جاري استخراج معلومات الفيديو..."
            )

            record.note("metadata")
            video_info = selected_info if selected_info is not None else await _run_service(
                subtitle_service.get_video_info,
                url,
            )

            if isinstance(video_info, dict) and "_subot_browser_options" in video_info:
                # Do not change a selected request's identity or silently
                # substitute a different video for a resumed request.
                if selected is not None or resume_url:
                    record.note("failed")
                    await _safe_edit(processing_msg, "تعذر استئناف الوسيط نفسه. أعد إرسال الرابط.")
                    return
                automatic, choices = select_candidates(video_info["_subot_browser_options"])
                if automatic is None:
                    await _run_service(subtitle_service.resume_store.finish, resume_key)
                    resume_key = None
                    record.note("failed")
                    offered = await _offer_browser_choices(update, choices)
                    await _safe_edit(processing_msg, "تم عرض الخيارات." if offered else "لم تتوفر خيارات صالحة؛ أعد إرسال الرابط.")
                    return
                chosen_url, chosen = automatic
                # Revalidate on the direct path, in the same job, before
                # changing the resume key or starting translation.
                url = chosen_url
                video_info = await _run_service(subtitle_service.get_video_info, url, expected_identity=chosen.identity)
                if not video_info:
                    record.note("failed")
                    await _safe_edit(processing_msg, "تعذر التحقق من المرشح. أعد إرسال الرابط.")
                    return
                await _run_service(subtitle_service.resume_store.finish, resume_key)
                resume_key = await _run_service(subtitle_service.resume_store.begin, owner, url) if owner else None
                snapshot = await _run_service(subtitle_service.resume_store.read_outputs, resume_key)
                if snapshot is not None:
                    record.note("send", engines=("كاش الملفات",))
                    await _send_saved_outputs(update, resume_key, snapshot)
                    record.note("done")
                    runtime_events.record("video", "job_timing", "ok", detail="resumed_delivery", elapsed=record.elapsed())
                    await _safe_edit(processing_msg, "✅ تم استكمال إرسال الترجمة!")
                    return

            if not video_info:
                record.note("failed")
                await _safe_edit(processing_msg,
                    "❌ فشل في استخراج معلومات الفيديو."
                )
                return

            video_title = str(
                video_info.get("title") or "فيديو بدون عنوان"
            )

            safe_filename = clean_filename(
                video_title
            )

            duration_str = _format_duration(
                video_info.get("duration")
            )

            info_text = (
                f"📹 {video_title}\n"
                f"⏱ المدة: {duration_str}"
            )

            # A nonessential message failure must not abort the translation.
            try:
                await update.message.reply_text(info_text[:1000])
                status_msg = await update.message.reply_text("🔍 جاري البحث عن الترجمات العربية...")
            except Exception:
                status_msg = processing_msg
                await _safe_edit(status_msg, "🔍 جاري البحث عن الترجمات العربية...")
            else:
                await _safe_delete(processing_msg)

            # ---------------------------------------------------------
            # 1) ترجمة عربية جاهزة.
            # ---------------------------------------------------------
            record.note("arabic")
            arabic_subtitle = await _run_service(
                subtitle_service.check_and_download_arabic_subtitles,
                url,
            )

            if arabic_subtitle:
                await _safe_edit(status_msg,
                    "✅ تم العثور على ترجمة عربية جاهزة!"
                )

                # A broken source caption is not fatal. Delivery errors, on the
                # other hand, must preserve the outbox and must not trigger ASR.
                try:
                    if not os.path.isfile(arabic_subtitle):
                        raise RuntimeError("Arabic subtitle file missing")
                    output_files = await _run_service(
                        subtitle_service.translate_subtitle_to_arabic, arabic_subtitle, "ar"
                    )
                except VideoDurationError:
                    raise
                except Exception:
                    logger.exception("Arabic caption invalid; trying another source")
                    output_files = None
                if output_files:
                    record.note("send", engines=("ترجمة عربية جاهزة",))
                    await _send_outputs(update, output_files, safe_filename, "الترجمة العربية المستخرجة", resume_key)
                    record.note("done")
                    runtime_events.record("video", "job_timing", "ok", detail="ready_arabic", elapsed=record.elapsed())
                    await _safe_edit(status_msg, "✅ تم إرسال الترجمة بنجاح!\n" + record.render())
                    return

            # ---------------------------------------------------------
            # 2) ترجمة جاهزة بلغة أخرى ثم تعريبها.
            # ---------------------------------------------------------
            await _safe_edit(status_msg,
                "🔄 جاري البحث عن ترجمات بلغات أخرى..."
            )

            record.note("foreign")
            other_subtitle_result = await _run_service(
                subtitle_service.check_and_download_other_subtitles,
                url,
            )

            if other_subtitle_result:
                subtitle_path, language = other_subtitle_result

                await _safe_edit(status_msg,
                    f"🌐 تم العثور على ترجمة ({language}).\n"
                    "جاري بدء التعريب..."
                )

                progress_reporter = TelegramProgressReporter(
                    status_msg, record
                )
                progress_reporter.start()

                try:
                    output_files = await _run_service(
                        subtitle_service.translate_subtitle_to_arabic,
                        subtitle_path, language,
                        progress_callback=progress_reporter.callback,
                    )
                except VideoDurationError:
                    raise
                except Exception:
                    logger.exception("Caption translation failed; trying audio")
                    output_files = None
                finally:
                    await progress_reporter.stop()
                    progress_reporter = None

                if output_files:
                    await _safe_edit(status_msg, "📤 اكتمل التعريب. جاري إرسال الملفات...")
                    record.note("send")
                    await _send_outputs(update, output_files, safe_filename, "الترجمة العربية المترجمة برمجياً", resume_key)
                    record.note("done")
                    runtime_events.record("video", "job_timing", "ok", detail="foreign_caption", elapsed=record.elapsed())
                    await _safe_edit(status_msg, "✅ تم إرسال الترجمات المترجمة بنجاح!\n" + record.render())
                    return

            # ---------------------------------------------------------
            # 3) لا توجد أي ترجمة جاهزة: Whisper.
            # ---------------------------------------------------------
            await _safe_edit(status_msg,
                "🎤 لم يتم العثور على ترجمات جاهزة.\n"
                "جاري بدء المعالجة بالذكاء الاصطناعي..."
            )

            progress_reporter = TelegramProgressReporter(
                status_msg, record
            )
            progress_reporter.start()

            try:
                output_files = await _run_service(
                    subtitle_service.generate_subtitles_with_whisper,
                    url,
                    progress_callback=progress_reporter.callback,
                )
            finally:
                await progress_reporter.stop()
                progress_reporter = None

            await _safe_edit(status_msg,
                "📤 اكتملت المعالجة. جاري إرسال الملفات..."
            )

            record.note("send")
            await _send_outputs(
                update,
                output_files,
                safe_filename,
                "الترجمة العربية المولدة صوتياً",
                resume_key,
            )

            record.note("done")
            runtime_events.record("video", "job_timing", "ok", detail="audio_pipeline", elapsed=record.elapsed())
            await _safe_edit(status_msg,
                "✅ تم إرسال الترجمات الصوتية بنجاح!\n" + record.render()
            )

        except Exception as e:
            runtime_events.record("video", "processing", "blocked" if isinstance(e, VideoDurationError) else "failed",
                                  detail=e.reason if isinstance(e, VideoDurationError) else "")
            record.note("failed")
            if isinstance(e, VideoDurationError):
                logger.warning("Video processing stopped: reason=%s trace=%s", e.reason, record.trace)
            else:
                logger.exception(
                    "Processing failed for job %s: %s",
                    job_id,
                    e,
                )

            if progress_reporter is not None:
                try:
                    await progress_reporter.stop()
                except Exception:
                    pass

                progress_reporter = None

            if isinstance(e, VideoDurationError):
                await _run_service(subtitle_service.resume_store.finish, resume_key)
            candidate = getattr(e, "video_candidate", None) if isinstance(e, VideoDurationError) else None
            if candidate is not None:
                if confirm_long:
                    if selected is not None and candidate.long and candidate.seconds == selected.seconds:
                        await _safe_edit(processing_msg, "تم التحقق من الاختيار. معالجة الفيديو الطويل غير متاحة حتى اكتمال المرحلة 64؛ لم يبدأ التفريغ.")
                        return
                    await _safe_edit(processing_msg, "تغيرت مدة الفيديو؛ اختر من البيانات الجديدة.")
                try:
                    if await _offer_video_choice(update, url, candidate):
                        await _safe_edit(processing_msg, "تم عرض خيارات الفيديو في المحادثة.")
                        return
                except Exception:
                    logger.warning("Video choice delivery failed")
            error_text = ("❌ " + str(e) if isinstance(e, VideoDurationError) else
                "❌ حدث خطأ أثناء المعالجة. أعد إرسال الرابط أو استخدم /resume لاستئناف المهمة.")

            try:
                if status_msg:
                    await _safe_edit(status_msg,
                        error_text
                    )
                else:
                    await _safe_edit(processing_msg,
                        error_text
                    )

            except Exception:
                try:
                    await update.message.reply_text(
                        error_text
                    )
                except Exception:
                    pass

        finally:
            if progress_reporter is not None:
                try:
                    await progress_reporter.stop()
                except Exception:
                    pass

            # cleanup يحذف ملفات هذه المهمة فقط.
            # لا يلمس ملفات المهمة الثانية ولا كاش الثلاث ساعات.
            try:
                await _run_service(
                    subtitle_service.cleanup
                )

            except Exception as cleanup_error:
                logger.error(
                    "فشل تنظيف ملفات المهمة %s: %s",
                    job_id,
                    cleanup_error,
                )

            finally:
                subtitle_service.end_job(
                    job_token
                )

