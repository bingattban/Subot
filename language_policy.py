"""Shared language ranking primitives. No network, model work or activation.

The strict policy is a pure, explicit opt-in for qualification callers only.
Ranking groups are not engine language identifiers or access/quality evidence.
"""
from dataclasses import dataclass, field
import re

LEGACY_POLICY = "legacy-v1"
STRICT_POLICY = "strict-caption-v2"
LEGACY_PRIORITY = ("ar", "en", "fr", "de", "es", "ru", "ja")
STRICT_PRIORITY = ("ar", "en", "fr", "de", "es", "ru", "zh", "ko", "ja", "fil", "OTHER")
_UNKNOWN = frozenset(("", "und", "mul", "zxx", "mis"))
_TAG = re.compile(r"(?P<base>[a-zA-Z]{2,3})(?:[-_](?P<script>[a-zA-Z]{4}))?"
                  r"(?:[-_](?P<region>[a-zA-Z]{2}|[0-9]{3}))?"
                  r"(?:[-_][a-zA-Z0-9]{5,8}|[-_][0-9][a-zA-Z0-9]{3})*")
_SCRIPT_NAMES = {"simplified chinese": "Hans", "traditional chinese": "Hant"}


@dataclass(frozen=True)
class LanguageEvidence:
    # Original source tag is not a diagnostic field and is not a route claim.
    raw_tag: str = field(repr=False)
    code: str
    group: str
    script: str = ""
    region: str = ""

    @property
    def rank(self):
        return STRICT_PRIORITY.index(self.group)


def legacy_rank(code):
    return LEGACY_PRIORITY.index(code) if code in LEGACY_PRIORITY else len(LEGACY_PRIORITY)


def classify_language(raw, normalize):
    """Reuse the existing ISO resolver without losing explicit script/region.

    Unknown or malformed tags are ineligible, not OTHER. Filipino and Tagalog
    share only their ranking group; Chinese varieties keep their resolved code.
    Region alone is not proof of script. No engine capability is inferred.
    """
    if not isinstance(raw, str) or not raw.strip() or len(raw) > 120:
        return None
    value = " ".join(raw.strip().split())
    if any(ord(c) < 32 or ord(c) == 127 for c in raw):
        return None
    tag = _TAG.fullmatch(value)
    script = _SCRIPT_NAMES.get(value.casefold(), "")
    region = ""
    if tag:
        base = tag.group("base").lower()
        if base in _UNKNOWN:
            return None
        script = (tag.group("script") or "").title()
        region = (tag.group("region") or "").upper()
        value = base
    elif ("-" in value or "_" in value) and re.match(r"^[a-zA-Z]{2,3}[-_]", value):
        return None
    resolved = normalize(value)
    if resolved is None or resolved.code in _UNKNOWN:
        return None
    code = resolved.code
    group = ("fil" if code in ("fil", "tl", "tgl") else
             "zh" if code in ("zh", "cmn", "yue") else
             code if code in STRICT_PRIORITY[:-1] else "OTHER")
    return LanguageEvidence(raw, code, group, script, region)


def strict_track_order(manual, automatic, normalize):
    """Order already admitted track keys for an explicit offline caller.

    Does not verify access, format, identity or timing. The caller must
    qualify the actual candidates before using this order for selection.
    Distinct source keys and manual/automatic tracks are never conflated.
    """
    ranked = []
    for inventory, kind in ((manual, "manual"), (automatic, "automatic")):
        for raw in inventory:
            evidence = classify_language(raw, normalize)
            if evidence is not None:
                ranked.append((evidence, kind))
    ranked.sort(key=lambda item: (item[0].rank, item[1] != "manual",
                                  item[0].code, item[0].raw_tag))
    return tuple(ranked)
