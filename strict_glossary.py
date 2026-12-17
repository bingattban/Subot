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
    """Snapshot of the existing English-only exact-phrase rules, no storage I/O."""
    _entries: object = field(repr=False)
    revision: str = field(repr=False)

    def __init__(self, entries):
        copied = dict(entries)
        if any(not isinstance(k, str) or not isinstance(v, str)
               for k, v in copied.items()):
            raise ValueError("Invalid glossary snapshot")
        raw = json.dumps(["arabic-exact-phrase-v1", sorted(copied.items())],
                         ensure_ascii=True, separators=(",", ":")).encode("ascii")
        object.__setattr__(self, "_entries", MappingProxyType(copied))
        object.__setattr__(self, "revision", hashlib.sha256(raw).hexdigest())

    def lookup(self, text):
        return lookup_arabic_exact_phrase(self._entries, text)
