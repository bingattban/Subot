"""Pure immutable English-to-Arabic exact-phrase glossary for strict captions."""
from dataclasses import dataclass, field
import hashlib
import json
import re
from types import MappingProxyType


def lookup_arabic_exact_phrase(entries, text):
    normalized = " ".join(str(text or "").split()).strip()
    if not normalized:
        return None
    punctuation = ""
    match = re.search(r"([.!?؟…]+)$", normalized)
    if match:
        punctuation = match.group(1)
        normalized = normalized[:match.start()].rstrip()
    result = entries.get(normalized.casefold())
    if not result:
        return None
    if punctuation and not re.search(r"[.!?؟…]+$", result):
        result += punctuation
    return result


@dataclass(frozen=True, init=False)
class ArabicGlossarySnapshot:
    """Immutable general and optional personal English-to-Arabic exact rules."""
    _entries: object = field(repr=False)
    _personal_english: object = field(repr=False)
    _corpus_english: object = field(repr=False)
    revision: str = field(repr=False)

    def __init__(self, entries, *, personal_english=None, corpus_english=None):
        copied = dict(entries)
        if any(not isinstance(k, str) or not isinstance(v, str)
               for k, v in copied.items()):
            raise ValueError("Invalid glossary snapshot")
        personal = {} if personal_english is None else dict(personal_english)
        if any(not isinstance(k, str) or not isinstance(v, str)
               or not k.strip() or not v.strip()
               for k, v in personal.items()):
            raise ValueError("Invalid personal glossary snapshot")
        # Preserve the existing revision for a general-only snapshot. A
        # personal snapshot has a separate, content-bound composite identity.
        payload = ["arabic-exact-phrase-v1", sorted(copied.items())]
        if personal_english is not None:
            payload = ["arabic-exact-phrase-personal-v1",
                       sorted(copied.items()), sorted(personal.items())]
        corpus = {} if corpus_english is None else dict(corpus_english)
        if any(not isinstance(k, str) or not isinstance(v, str)
               or not k.strip() or not v.strip()
               for k, v in corpus.items()):
            raise ValueError("Invalid corpus snapshot")
        if corpus:
            payload = ["arabic-exact-phrase-corpus-v1", payload, sorted(corpus.items())]
        raw = json.dumps(payload, ensure_ascii=True,
                         separators=(",", ":")).encode("ascii")
        object.__setattr__(self, "_entries", MappingProxyType(copied))
        object.__setattr__(self, "_personal_english", MappingProxyType(personal))
        object.__setattr__(self, "_corpus_english", MappingProxyType(corpus))
        object.__setattr__(self, "revision", hashlib.sha256(raw).hexdigest())

    def with_personal_english(self, entries):
        """Use only audited English-source, Arabic-target personal entries."""
        return ArabicGlossarySnapshot(self._entries, personal_english=entries)

    def with_corpus_english(self, entries):
        """Freeze only exact corpus hits for the current English cue sequence."""
        if not entries:
            return self
        return ArabicGlossarySnapshot(self._entries,
                                      personal_english=self._personal_english,
                                      corpus_english=entries)

    def lookup(self, text):
        # PersonalGlossary uses case-sensitive whole sentences with only
        # whitespace normalization. Do not broaden it to substring matching.
        personal = self._personal_english.get(" ".join(text.split()))
        if personal is not None:
            return personal
        general = lookup_arabic_exact_phrase(self._entries, text)
        if general is not None:
            return general
        return self._corpus_english.get(text)
