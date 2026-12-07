"""Bounded, process-local choices for real single-video metadata.

Phase 63a: selection and re-verification only. Long-window processing is
deliberately unavailable until phase 64. No playlist expansion or site search.
"""
from dataclasses import dataclass, field
import hashlib
import math
import re
import secrets
import time

from video_duration import MAX_VIDEO_SECONDS

CALLBACK_PATTERN = r"^vs:"
TTL = 300
MAX_PENDING = 64


@dataclass(frozen=True)
class Candidate:
    identity: str = field(repr=False)
    title: str = field(repr=False)
    source: str
    seconds: float | None
    quality: str

    @property
    def long(self):
        return self.seconds is not None and self.seconds > MAX_VIDEO_SECONDS


def candidate_from_info(info, original_url):
    if (not isinstance(info, dict) or info.get("_type", "video") != "video"
            or info.get("entries") is not None or info.get("is_live")
            or info.get("live_status") in ("is_live", "is_upcoming", "post_live")
            or info.get("has_drm") or info.get("availability") in ("private", "premium_only", "subscriber_only", "needs_auth")):
        return None
    source = info.get("extractor_key") or info.get("extractor")
    media_id = info.get("id")
    if (not isinstance(source, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", source)
            or not isinstance(media_id, str) or not 0 < len(media_id) <= 512
            or not isinstance(original_url, str) or not 0 < len(original_url) <= 8192):
        return None
    # Bind to the original URL and actual extractor identity; never store a
    # signed media URL or provider headers in a Telegram callback.
    identity = hashlib.sha256((source.lower() + "\0" + media_id + "\0" + original_url).encode("utf-8", errors="surrogatepass")).hexdigest()
    raw = info.get("duration")
    try:
        seconds = float(raw) if not isinstance(raw, bool) else None
        if seconds is not None and (not math.isfinite(seconds) or seconds <= 0):
            seconds = None
    except (ValueError, TypeError, OverflowError):
        seconds = None
    title = info.get("title")
    title = " ".join(title.split())[:180] if isinstance(title, str) else ""
    title = "".join(c for c in title if c.isprintable())
    ext = info.get("ext")
    quality = ext if isinstance(ext, str) and re.fullmatch(r"[a-zA-Z0-9]{1,10}", ext) else ""
    height = info.get("height")
    if type(height) is int and 0 < height <= 10000:
        quality = (quality + " " + str(height) + "p").strip()
    return Candidate(identity, title or "فيديو بدون عنوان", source, seconds, quality)


@dataclass(frozen=True)
class Pending:
    owner: tuple
    url: str = field(repr=False)
    candidate: Candidate
    expires: float
    confirming: bool = False
    group: str = field(default="", repr=False)


class VideoChoices:
    """Event-loop confined; no await between validation and consuming a token."""
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.pending = {}

    def prune(self):
        now = self.clock()
        for token, item in list(self.pending.items()):
            if item.expires <= now:
                del self.pending[token]

    def offer(self, owner, url, candidate, confirming=False):
        self.prune()
        for token, item in list(self.pending.items()):
            if item.owner == owner:
                del self.pending[token]
        if len(self.pending) >= MAX_PENDING:
            return None
        token = secrets.token_hex(12)
        self.pending[token] = Pending(owner, url, candidate, self.clock() + TTL, confirming)
        return token

    def offer_many(self, owner, options):
        """One group of real alternatives; choosing any consumes the group."""
        self.prune()
        options = tuple(options)
        if not 1 <= len(options) <= 8 or len({c.identity for _, c in options}) != len(options):
            return ()
        for token, item in list(self.pending.items()):
            if item.owner == owner:
                del self.pending[token]
        if len(self.pending) + len(options) > MAX_PENDING:
            return ()
        group = secrets.token_hex(12)
        expires = self.clock() + TTL
        tokens = []
        for url, candidate in options:
            token = secrets.token_hex(12)
            self.pending[token] = Pending(owner, url, candidate, expires, False, group)
            tokens.append(token)
        return tuple(tokens)

    def consume(self, owner, token, action):
        self.prune()
        item = self.pending.get(token)
        if item is None or item.owner != owner:
            return None
        allowed = ("confirm", "back", "cancel") if item.confirming else ("select", "refresh", "cancel")
        if action not in allowed:
            return None
        del self.pending[token]
        if item.group:
            for sibling, pending in list(self.pending.items()):
                if pending.owner == owner and pending.group == item.group:
                    del self.pending[sibling]
        return item


def callback_owner(update):
    user = getattr(update, "effective_user", None)
    chat = getattr(update, "effective_chat", None)
    if user is None or chat is None or getattr(chat, "type", None) != "private":
        return None
    return (chat.id, user.id)


def render_choice(candidate, confirming=False):
    if candidate.seconds is None:
        duration = "المدة غير معروفة"
    elif candidate.seconds >= 10**10:
        duration = "مدة تتجاوز النطاق العملي"
    else:
        hours, remainder = divmod(int(candidate.seconds), 3600)
        minutes, seconds = divmod(remainder, 60)
        duration = f"{hours}:{minutes:02d}:{seconds:02d}"
    details = f"{candidate.title}\nالمدة: {duration}\nالمصدر: {candidate.source}"
    if candidate.quality:
        details += "\nالصيغة / الجودة: " + candidate.quality
    if confirming:
        return ("تأكيد اختيار الفيديو الطويل. سيستهلك موارد إضافية.\n"
                "المعالجة الطويلة غير متاحة حتى اكتمال المرحلة 64؛ لن يبدأ التفريغ الآن.\n" + details)
    reason = "المدة تتجاوز 5 ساعات" if candidate.long else "تعذر إثبات المدة"
    return ("لم يتوفر فيديو مطابق للاختيار التلقائي.\nالسبب: " + reason + "\n"
            + details + "\n" + ("يحتاج إلى اختيار صريح ومعالجة طويلة لاحقاً." if candidate.long
                                   else "يلزم إعادة التحقق من المدة قبل المعالجة."))
