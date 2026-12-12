"""Telegram integration for original-language movie search; no video processing."""
import asyncio
from dataclasses import dataclass, replace
import io
import logging
import os
import re
import secrets
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from providers import parse_movie_query, ProviderError, ProviderConfigError, ProviderAuthError, ProviderRateLimitError
from movie_search_cache import SearchBusy
from movie_search_service import MovieSearchService
from runtime_safety import runtime_events

logger = logging.getLogger(__name__)
CALLBACK_PATTERN = r"^ms:"
SELECTION_TTL = 300
MAX_PENDING = 64
MAX_ACTIVE = 4

def movie_search_enabled():
    return os.getenv("MOVIE_SEARCH_ENABLED", "0") == "1"

def _owner(update):
    chat, user = update.effective_chat, update.effective_user
    if chat is None or user is None or chat.type != "private":
        return None
    return (chat.id, user.id)

def _filename(movie, language):
    title = re.sub(r'[\x00-\x1f\x7f\\/*?:"<>|]', "", movie.title)
    title = " ".join(title.split()).strip(" .")[:80] or "movie"
    return f"{title} ({movie.year or 'unknown'}) [{language.code}].srt"

@dataclass(frozen=True)
class Pending:
    owner: tuple
    matches: object
    expires: float

class MovieTelegram:
    """One instance per bot. Selection state is event-loop confined and bounded."""
    def __init__(self, service=None, clock=time.monotonic):
        self._service = service
        self._clock = clock
        self._pending = {}
        self._active = set()
        self._last_probe = None

    @property
    def service(self):
        if self._service is None:
            self._service = MovieSearchService()
        return self._service

    def _prune(self):
        now = self._clock()
        for token,pending in list(self._pending.items()):
            if pending.expires <= now:
                del self._pending[token]

    def _clear_owner(self, owner):
        for token,pending in list(self._pending.items()):
            if pending.owner == owner:
                del self._pending[token]

    def _acquire(self, owner):
        if owner in self._active or len(self._active) >= MAX_ACTIVE:
            return False
        self._active.add(owner)
        return True

    async def _error(self, message, exc):
        if isinstance(exc, SearchBusy):
            text = "البحث مشغول حالياً، أعد المحاولة بعد قليل."
        elif isinstance(exc, ProviderConfigError):
            text = "خدمة البحث عن الأفلام غير مهيأة حالياً."
        elif isinstance(exc, ProviderAuthError):
            text = "تعذر المصادقة لدى خدمة البحث. تحقق من إعدادات المفاتيح."
        elif isinstance(exc, ProviderRateLimitError):
            text = "بلغت خدمة البحث حد الطلبات. أعد المحاولة لاحقاً."
        elif isinstance(exc, ProviderError):
            text = "تعذر إكمال البحث أو تنزيل ترجمة صالحة. راجع سجل المصادر ثم أعد المحاولة."
        else:
            logger.error("Movie search failed: %s", type(exc).__name__)
            text = "تعذر تنفيذ البحث. حاول مجدداً لاحقاً."
        if isinstance(exc, ProviderError):
            logger.warning("Movie search failed: %s", type(exc).__name__)
        await message.reply_text(text)

    async def test_providers(self, update, context):
        """Owner-only, explicit live probe; also guarded if invoked directly."""
        from runtime_safety import owner_id
        message = update.message
        owner = _owner(update)
        try:
            allowed = owner_id(os.getenv("BOT_OWNER_ID"))
        except ValueError:
            return
        if message is None or owner is None or allowed is None or owner[1] != allowed:
            return
        if self._last_probe is not None and self._clock() - self._last_probe < 60:
            await message.reply_text("يمكن إعادة فحص المصادر بعد 60 ثانية.")
            return
        if not self._acquire(owner):
            await message.reply_text("يوجد بحث جارٍ. حاول لاحقاً.")
            return
        self._last_probe = self._clock()
        try:
            await message.reply_text("جاري فحص TMDB والمصادر باستخدام فيلم Inception (2010). قد يستهلك الفحص حصة من طلبات API والتنزيل.")
            report = await asyncio.to_thread(self.service.probe_providers)
            await message.reply_text(report, parse_mode=None)
        except Exception as exc:
            logger.warning("Provider probe failed: %s", type(exc).__name__)
            await message.reply_text("تعذر إكمال فحص المصادر.")
        finally:
            self._active.discard(owner)

    async def handle(self, update, context):
        message = update.message
        if message is None:
            return
        if not movie_search_enabled():
            await message.reply_text("البحث باسم الفيلم غير مفعّل حالياً.")
            return
        owner = _owner(update)
        if owner is None:
            await message.reply_text("البحث باسم الفيلم متاح في المحادثة الخاصة.")
            return
        query = parse_movie_query(message.text or "")
        if query is None:
            await message.reply_text("أرسل اسم الفيلم وسنة الإنتاج، مثال: Inception 2010")
            return
        if not self._acquire(owner):
            await message.reply_text("يوجد بحث جارٍ أو الخدمة مشغولة. حاول بعد قليل.")
            return
        try:
            self._prune()
            self._clear_owner(owner)
            await message.reply_text("جاري البحث عن الفيلم والترجمات الجاهزة…")
            matches = await self._timed_stage("metadata_search", self.service.search_movies, query)
            logger.info("Movie metadata choices=%d incomplete=%s",len(matches.choices),matches.incomplete)
            if not matches.choices:
                await message.reply_text("لم أجد فيلماً مطابقاً." if not matches.incomplete else
                                         "تعذر التحقق من جميع نتائج البحث. حاول مجدداً.")
                return
            if matches.automatic is not None:
                await self._deliver(message, matches)
                return
            if len(self._pending) >= MAX_PENDING:
                raise SearchBusy("Too many pending selections")
            token = secrets.token_hex(12)
            self._pending[token] = Pending(owner, matches, self._clock()+SELECTION_TTL)
            buttons = [[InlineKeyboardButton(
                f"{c.title[:65]} ({c.year or '؟'})",
                callback_data=f"ms:{token}:{c.selection_id}")]
                for c in matches.choices if len(f"ms:{token}:{c.selection_id}".encode()) <= 64]
            if not buttons:
                self._pending.pop(token,None)
                raise ProviderError("No selectable movie")
            try:
                await message.reply_text("اختر الفيلم الصحيح:" +
                    ("\nبعض النتائج لم تُفحص؛ يمكنك تضييق البحث بالسنة." if matches.incomplete else ""),
                    reply_markup=InlineKeyboardMarkup(buttons))
            except Exception:
                self._pending.pop(token,None)
                raise
        except Exception as exc:
            await self._error(message, exc)
        finally:
            self._active.discard(owner)

    async def choose(self, update, context):
        callback = update.callback_query
        if callback is None:
            return
        self._prune()
        owner = _owner(update)
        match = re.fullmatch(r"ms:([0-9a-f]{24}):([1-9][0-9]{0,19}|tt[0-9]{7,12})", callback.data or "")
        pending = self._pending.get(match[1]) if match else None
        selection = (match[2] if match[2].startswith('tt') else int(match[2])) if match else None
        if (not movie_search_enabled() or owner is None or pending is None or
                pending.owner != owner or callback.message is None or
                not any(c.selection_id == selection for c in pending.matches.choices)):
            await callback.answer("انتهى الاختيار أو أنه غير صالح.", show_alert=True)
            return
        if not self._acquire(owner):
            await callback.answer("يوجد بحث جارٍ، حاول بعد قليل.", show_alert=True)
            return
        # The active owner guard prevents concurrent replay. Keep the choice
        # available after a failed download or an empty search, but consume
        # it after confirmed document delivery.
        token = match[1]
        try:
            await callback.answer()
            if await self._deliver(callback.message, pending.matches, selection):
                self._pending.pop(token, None)
        except Exception as exc:
            await self._error(callback.message, exc)
        finally:
            if token in self._pending:
                self._pending[token] = replace(pending, expires=self._clock()+SELECTION_TTL)
            self._active.discard(owner)

    async def _timed_stage(self, stage, fn, *args):
        # Callers supply only fixed stage labels; never log args or results.
        started = self._clock()
        logger.info("Movie request stage=%s started", stage)
        try:
            result = await asyncio.to_thread(fn, *args)
        except BaseException:
            logger.info("Movie request stage=%s outcome=failed_or_cancelled elapsed=%.2fs",
                        stage, max(0,self._clock()-started))
            raise
        logger.info("Movie request stage=%s outcome=returned elapsed=%.2fs",
                    stage, max(0,self._clock()-started))
        return result

    async def _deliver(self, message, matches, tmdb_id=None):
        movie = await self._timed_stage("resolve", self.service.resolve_movie, matches, tmdb_id)
        result = await self._timed_stage("subtitle_search", self.service.find_subtitle, movie)
        if result is None:
            logger.info("Movie request outcome=no_subtitle")
            await message.reply_text("لم أجد ترجمة جاهزة لدى المصادر المفعلة.")
            return False
        selected = result.selected
        candidate = selected.candidate
        source = selected.provider.key
        if candidate.upstream_source:
            source += " / " + candidate.upstream_source[:100]
        caption = (
            f"الفيلم: {movie.title[:300]} ({movie.year or 'غير معروفة'})\n"
            f"اللغة: {selected.language.label[:120]}\n"
            f"الإصدار: {candidate.release[:300] or 'غير محدد'}\n"
            f"المصدر: {source[:120]}\n"
            "ترجمة جاهزة بلغتها الأصلية، دون تعريب آلي."
        )
        if result.incomplete:
            caption += "\nتنبيه: لم يكتمل التحقق من كل النتائج أو التنزيلات."
        started = self._clock()
        try:
            with io.BytesIO(result.data) as data:
                await message.reply_document(document=data,
                    filename=_filename(movie,selected.language),caption=caption,parse_mode=None)
        except BaseException as exc:
            cancelled = isinstance(exc, asyncio.CancelledError)
            runtime_events.record("movie", "delivery", "cancelled" if cancelled else "failed",
                                  detail="delivery_cancelled" if cancelled else "delivery_failed",
                                  elapsed=max(0,self._clock()-started))
            logger.info("Movie request stage=delivery outcome=failed_or_cancelled elapsed=%.2fs",
                        max(0,self._clock()-started))
            raise
        runtime_events.record("movie", "delivery", "ok", byte_count=len(result.data),
                              elapsed=max(0,self._clock()-started))
        logger.info("Movie request stage=delivery outcome=ok bytes=%d incomplete=%s elapsed=%.2fs",
                    len(result.data),result.incomplete,max(0,self._clock()-started))
        return True

movie_telegram = MovieTelegram()
