import json
import re
import time
import logging
from collections import OrderedDict
from pathlib import Path
from threading import RLock
from typing import Optional, Dict, Tuple
from persistent_memory import PersistentMemory

logger = logging.getLogger(__name__)


class TranslationMemory:
    """
    ذاكرة ترجمة سريعة في RAM مع تخزين SQLite اختياري.

    - تخزن الجمل التي تمت ترجمتها لتجنب إعادة ترجمتها.
    - تستخدم قاموس exact_phrases قبل استدعاء محرك الترجمة.
    - تخزن ناتج المحرك كما هو عند تفعيل SQLite، دون تصحيح أو إعادة صياغة.
    """

    def __init__(
        self,
        glossary_path: str,
        ttl_seconds: int = 10800,
        max_entries: int = 20000,
        persistent_path=None,
        namespace: str = "v4",
        persistent_max_entries: int = 100000,
    ):
        self.glossary_path = Path(glossary_path)
        self.ttl_seconds = max(1, int(ttl_seconds))
        self.max_entries = max(100, int(max_entries))

        self._lock = RLock()
        self._memory: "OrderedDict[str, Tuple[float, str]]" = OrderedDict()
        self._glossary: Dict[str, str] = {}

        self._persistent = PersistentMemory(persistent_path, namespace, persistent_max_entries)
        self._hits = {"ram_hits": 0, "sqlite_hits": 0, "misses": 0}
        self.reload_glossary()

    @staticmethod
    def _normalize_text(text: str) -> str:
        return " ".join(str(text or "").split()).strip()

    @staticmethod
    def _normalize_lang(lang: str) -> str:
        value = str(lang or "").lower().strip().replace("_", "-")
        return value.split("-")[0] if value else ""

    def _make_key(
        self,
        source_lang: str,
        target_lang: str,
        text: str,
    ) -> str:
        source = self._normalize_lang(source_lang)
        target = self._normalize_lang(target_lang)
        normalized = self._normalize_text(text)
        return f"{source}\0{target}\0{normalized}"

    def reload_glossary(self):
        """إعادة قراءة القاموس دون الحاجة لتغيير كود Python."""
        glossary: Dict[str, str] = {}

        try:
            if self.glossary_path.exists():
                raw = json.loads(
                    self.glossary_path.read_text(encoding="utf-8")
                )

                phrases = raw.get("exact_phrases", {})
                if isinstance(phrases, dict):
                    for source, target in phrases.items():
                        source_key = self._normalize_text(source).casefold()
                        target_value = self._normalize_text(target)

                        if source_key and target_value:
                            glossary[source_key] = target_value

        except Exception as e:
            logger.warning("تعذر تحميل قاموس الترجمة: %s", e)

        with self._lock:
            self._glossary = glossary

        logger.info(
            "تم تحميل %s عبارة من قاموس الترجمة",
            len(glossary),
        )

    def lookup_glossary(
        self,
        text: str,
        source_lang: str,
    ) -> Optional[str]:
        """
        استخدام القاموس فقط للإنجليزية حالياً.

        تتم مطابقة العبارة كاملة مع تجاهل حالة الأحرف وعلامة الترقيم
        النهائية البسيطة، حتى تبقى الترجمة سليمة ولا تتحول إلى استبدال
        كلمات عشوائي داخل الجملة.
        """
        if self._normalize_lang(source_lang) != "en":
            return None

        normalized = self._normalize_text(text)
        if not normalized:
            return None

        terminal_punctuation = ""
        match = re.search(r"([.!?؟…]+)$", normalized)

        if match:
            terminal_punctuation = match.group(1)
            normalized = normalized[:match.start()].rstrip()

        key = normalized.casefold()

        with self._lock:
            result = self._glossary.get(key)

        if not result:
            return None

        if terminal_punctuation and not re.search(
            r"[.!?؟…]+$",
            result,
        ):
            result += terminal_punctuation

        return result

    def get(
        self,
        source_lang: str,
        target_lang: str,
        text: str,
    ) -> Optional[str]:
        key = self._make_key(source_lang, target_lang, text)
        now = time.time()

        with self._lock:
            item = self._memory.get(key)

            if item is not None:
                created_at, translated = item
                if now - created_at < self.ttl_seconds:
                    self._memory.move_to_end(key)
                    self._hits["ram_hits"] += 1
                    return translated
                self._memory.pop(key, None)

            translated = self._persistent.get(key)
            if translated is not None:
                self._remember(key, translated)
                self._hits["sqlite_hits"] += 1
                return translated
            self._hits["misses"] += 1
            return None

    def _remember(self, key, translated):
        self._memory[key] = (time.time(), translated)
        self._memory.move_to_end(key)
        while len(self._memory) > self.max_entries:
            self._memory.popitem(last=False)

    def set(
        self,
        source_lang: str,
        target_lang: str,
        text: str,
        translated: str,
    ):
        source_text = self._normalize_text(text)
        target_text = str(translated or "")

        if not source_text or not target_text.strip():
            return

        key = self._make_key(
            source_lang,
            target_lang,
            source_text,
        )

        with self._lock:
            self._remember(key, target_text)
            self._persistent.set(key, target_text)

    def set_many(self, source_lang, target_lang, entries):
        """Keep RAM and SQLite in the same namespace and preserve model text."""
        rows = []
        for text, translated in entries:
            source_text = self._normalize_text(text)
            if not source_text or not isinstance(translated, str) or not translated.strip():
                continue
            rows.append((self._make_key(source_lang, target_lang, source_text), translated))
        if not rows:
            return
        with self._lock:
            for key, value in rows:
                self._remember(key, value)
            self._persistent.set_many(rows)

    def switch_namespace(self, namespace):
        with self._lock:
            self._memory.clear()
            self._persistent.switch_namespace(namespace)

    def maintain(self):
        self.purge_expired()
        self._persistent.maintain()

    def close(self):
        self._persistent.close()

    def purge_expired(self):
        now = time.time()

        with self._lock:
            expired = [
                key
                for key, (created_at, _) in self._memory.items()
                if now - created_at >= self.ttl_seconds
            ]

            for key in expired:
                self._memory.pop(key, None)

    def stats(self) -> Dict[str, int]:
        self.purge_expired()

        with self._lock:
            return {
                "memory_entries": len(self._memory),
                "glossary_entries": len(self._glossary),
                **self._hits,
            }
