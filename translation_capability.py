"""Inactive strict-caption capability contracts and local OPUS adapter.

No model import, package installation or network at import time. A planned
leg is not a qualified route. The caller must supply independently approved
model revision evidence and a target-aware output validator; no default
approval, legacy memory lookup, hidden pivot or direct foreign-to-Arabic fallback.
"""
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Protocol
import re
import hashlib
import json

from language_policy import LanguageEvidence, STRICT_POLICY
from media_contracts import RouteLeg, _language
from strict_glossary import ArabicGlossarySnapshot
from opensubtitles_memory import SubtitleCorpus
from subtitle_quality import usable_translation

ENGLISH = LanguageEvidence("en", "en", "en")
ARABIC = LanguageEvidence("ar", "ar", "ar")
MAX_BATCH_CUES = 32
MAX_BATCH_CHARS = 16000


class CapabilityStatus(str, Enum):
    READY = "ready"
    UNAVAILABLE = "unavailable"
    UNQUALIFIED = "unqualified"
    INVALID_INPUT = "invalid_input"
    ENGINE_FAILED = "engine_failed"
    INVALID_OUTPUT = "invalid_output"
    OK = "ok"


@dataclass(frozen=True)
class LegRequest:
    source: LanguageEvidence
    target: LanguageEvidence

    def __post_init__(self):
        _language(self.source)
        _language(self.target)
        if self.source.code == self.target.code:
            raise ValueError("Identity is not a semantic leg")


def strict_caption_legs(source):
    """Plan exact endpoints only; no claim of an available engine."""
    _language(source)
    if source.group == "ar":
        return ()
    if source.group == "en":
        return (LegRequest(source, ARABIC),)
    return (LegRequest(source, ENGLISH), LegRequest(ENGLISH, ARABIC))


@dataclass(frozen=True)
class Cue:
    cue_id: int
    start_ms: int
    end_ms: int
    text: str = field(repr=False)

    def __post_init__(self):
        if (type(self.cue_id) is not int or self.cue_id < 0
                or type(self.start_ms) is not int or type(self.end_ms) is not int
                or not 0 <= self.start_ms < self.end_ms
                or not isinstance(self.text, str) or not self.text.strip()
                or len(self.text) > MAX_BATCH_CHARS):
            raise ValueError("Invalid cue")


@dataclass(frozen=True)
class CapabilityResult:
    status: CapabilityStatus
    engine: str = ""
    revision: str = field(default="", repr=False)
    cues: tuple[Cue, ...] = field(default=(), repr=False)

    def __post_init__(self):
        if not isinstance(self.status, CapabilityStatus):
            raise ValueError("Invalid capability status")
        if self.engine not in ("", "opus", "argos"):
            raise ValueError("Invalid engine label")
        if not isinstance(self.revision, str) or (self.revision and not re.fullmatch(r"[0-9a-f]{64}", self.revision)):
            raise ValueError("Invalid model revision")
        if type(self.cues) is not tuple or any(not isinstance(c, Cue) for c in self.cues):
            raise ValueError("Invalid cue result")
        if self.status in (CapabilityStatus.READY, CapabilityStatus.OK):
            if not self.engine or not self.revision:
                raise ValueError("Model evidence required")
        if self.status is CapabilityStatus.OK:
            if not self.cues:
                raise ValueError("Missing successful output")
        elif self.cues:
            raise ValueError("Only success may expose output")


class TranslationCapability(Protocol):
    def prepare(self, source: LanguageEvidence, target: LanguageEvidence) -> CapabilityResult:
        ...

    def translate_bounded_batch(self, source: LanguageEvidence, target: LanguageEvidence,
                                cues: tuple[Cue, ...]) -> CapabilityResult:
        ...


def valid_batch(cues):
    return (type(cues) is tuple and 1 <= len(cues) <= MAX_BATCH_CUES
            and all(isinstance(c, Cue) for c in cues)
            and len({c.cue_id for c in cues}) == len(cues)
            and sum(len(c.text) for c in cues) <= MAX_BATCH_CHARS)


class OpusCapability:
    """Adapter to the actual OpusEngine API, which only supports en -> ar.

    Approval and validation are injected by a qualification caller, not
    guessed from installed files. This module does not issue approvals or
    activate inference in either existing request path.
    """
    def __init__(self, engine, *, approved_revision="", validate=None):
        self._engine = engine
        self._approved_revision = approved_revision
        self._validate = validate

    def prepare(self, source, target):
        try:
            _language(source)
            _language(target)
        except ValueError:
            return CapabilityResult(CapabilityStatus.INVALID_INPUT)
        # Explicitly refuse unqualified scripts and non-OPUS endpoints.
        if (source.code != "en" or source.script not in ("", "Latn")
                or target.code != "ar" or target.script not in ("", "Arab")):
            return CapabilityResult(CapabilityStatus.UNAVAILABLE)
        try:
            if not self._engine.supports("en"):
                return CapabilityResult(CapabilityStatus.UNAVAILABLE)
            revision = self._engine.revision
            if (not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{64}", revision)
                    or revision != self._approved_revision or not callable(self._validate)):
                return CapabilityResult(CapabilityStatus.UNQUALIFIED)
            return CapabilityResult(CapabilityStatus.READY, "opus", revision)
        except Exception:
            return CapabilityResult(CapabilityStatus.ENGINE_FAILED)

    def translate_bounded_batch(self, source, target, cues):
        if not valid_batch(cues):
            return CapabilityResult(CapabilityStatus.INVALID_INPUT)
        ready = self.prepare(source, target)
        if ready.status is not CapabilityStatus.READY:
            return ready
        try:
            values = self._engine.translate_batch([cue.text for cue in cues])
            if (not isinstance(values, (list, tuple)) or len(values) != len(cues)
                    or self._engine.revision != ready.revision
                    or not self._engine.supports("en")):
                return CapabilityResult(CapabilityStatus.INVALID_OUTPUT)
            output = []
            for cue, text in zip(cues, values):
                if (not isinstance(text, str) or not text.strip()
                        or len(text) > MAX_BATCH_CHARS
                        or self._validate(source, target, cue.text, text) is not True):
                    return CapabilityResult(CapabilityStatus.INVALID_OUTPUT)
                output.append(Cue(cue.cue_id, cue.start_ms, cue.end_ms, text))
            result = tuple(output)
            if not valid_batch(result):
                return CapabilityResult(CapabilityStatus.INVALID_OUTPUT)
            return CapabilityResult(CapabilityStatus.OK, ready.engine, ready.revision, result)
        except Exception:
            return CapabilityResult(CapabilityStatus.ENGINE_FAILED)


def _argos_package_type():
    # Lazy import: no model loading or dependency import at module load.
    from argostranslate.translate import PackageTranslation
    return PackageTranslation


class ArgosCapability:
    """Qualification-only adapter for one direct, installed Argos package.

    The trusted qualification caller supplies the actual PackageTranslation,
    approved exact endpoint evidence, a verified package revision reader,
    an output validator and the shared engine lock. The revision reader must
    bind the installed artifacts and configuration to independent approval.
    No package discovery/installation, automatic graph lookup or remote
    engine calls. Composite, cached and remote wrappers are not accepted.
    Local package/SBD readiness, licensing and isolated inference still
    require separate evidence before activation.
    """
    def __init__(self, translator, *, approved_leg, approved_revision,
                 revision_for_package, validate, lock):
        self._translator = translator
        self._leg = approved_leg
        self._revision = approved_revision
        self._revision_for_package = revision_for_package
        self._validate = validate
        self._lock = lock

    def _prepare_locked(self, source, target):
        try:
            requested = LegRequest(source, target)
        except ValueError:
            return CapabilityResult(CapabilityStatus.INVALID_INPUT)
        if not ((source.group not in ("ar", "en") and target == ENGLISH)
                or (source.group == "en" and target == ARABIC)):
            return CapabilityResult(CapabilityStatus.UNAVAILABLE)
        if (requested != self._leg or not callable(self._validate)
                or not callable(self._revision_for_package)
                or not isinstance(self._revision, str)
                or not re.fullmatch(r"[0-9a-f]{64}", self._revision)):
            return CapabilityResult(CapabilityStatus.UNQUALIFIED)
        try:
            translator = self._translator
            # Exact local class, not graph endpoints alone (which can hide a
            # composite or remote implementation).
            if type(translator) is not _argos_package_type():
                return CapabilityResult(CapabilityStatus.UNAVAILABLE)
            package = translator.pkg
            if (translator.from_lang.code != source.code
                    or translator.to_lang.code != target.code
                    or package.from_code != source.code
                    or package.to_code != target.code):
                return CapabilityResult(CapabilityStatus.UNQUALIFIED)
            if self._revision_for_package(package) != self._revision:
                return CapabilityResult(CapabilityStatus.UNQUALIFIED)
            return CapabilityResult(CapabilityStatus.READY, "argos", self._revision)
        except ImportError:
            return CapabilityResult(CapabilityStatus.UNAVAILABLE)
        except Exception:
            return CapabilityResult(CapabilityStatus.ENGINE_FAILED)

    def prepare(self, source, target):
        try:
            with self._lock:
                return self._prepare_locked(source, target)
        except Exception:
            return CapabilityResult(CapabilityStatus.ENGINE_FAILED)

    def translate_bounded_batch(self, source, target, cues):
        if not valid_batch(cues):
            return CapabilityResult(CapabilityStatus.INVALID_INPUT)
        try:
            with self._lock:
                ready = self._prepare_locked(source, target)
                if ready.status is not CapabilityStatus.READY:
                    return ready
                output = []
                for cue in cues:
                    text = self._translator.translate(cue.text)
                    if (not isinstance(text, str) or not text.strip()
                            or len(text) > MAX_BATCH_CHARS
                            or self._validate(source, target, cue.text, text) is not True):
                        return CapabilityResult(CapabilityStatus.INVALID_OUTPUT)
                    output.append(Cue(cue.cue_id, cue.start_ms, cue.end_ms, text))
                result = tuple(output)
                if (not valid_batch(result)
                        or self._prepare_locked(source, target) != ready):
                    return CapabilityResult(CapabilityStatus.INVALID_OUTPUT)
                return CapabilityResult(CapabilityStatus.OK, ready.engine, ready.revision, result)
        except Exception:
            return CapabilityResult(CapabilityStatus.ENGINE_FAILED)


# Qualification-only bound. Each adapter may be attempted at most once per leg.
MAX_LEG_CAPABILITIES = 4


class StrictTranslationError(RuntimeError):
    """Fixed reason only; never include source text or engine exceptions."""


@dataclass(frozen=True)
class StrictBatchResult:
    cues: tuple[Cue, ...] = field(repr=False)
    route: tuple[RouteLeg, ...] = field(repr=False)


def _cue_mapping(cues):
    return tuple((cue.cue_id, cue.start_ms, cue.end_ms) for cue in cues)


# Qualification-only whole-document ceilings. Existing acquisition and
# serialization byte limits, timing checks and request budgets still apply.
MAX_DOCUMENT_CUES = 30000
MAX_DOCUMENT_BYTES = 2 * 1024 * 1024


def _document_valid(cues):
    if (type(cues) is not tuple or not 1 <= len(cues) <= MAX_DOCUMENT_CUES
            or any(not isinstance(c, Cue) for c in cues)
            or len({c.cue_id for c in cues}) != len(cues)):
        return False
    total = 0
    for cue in cues:
        try:
            total += len(cue.text.encode("utf-8", errors="strict"))
        except UnicodeError:
            return False
        if total > MAX_DOCUMENT_BYTES:
            return False
    return True


def _batches(cues):
    batch = []
    chars = 0
    for cue in cues:
        if batch and (len(batch) == MAX_BATCH_CUES
                      or chars + len(cue.text) > MAX_BATCH_CHARS):
            yield tuple(batch)
            batch, chars = [], 0
        batch.append(cue)
        chars += len(cue.text)
    if batch:
        yield tuple(batch)


# Supported literal formatting and placeholders. Preserve exact bytes of
# recognized structure; never send these tokens to a semantic engine.
_STRUCTURE_TOKEN = re.compile(
    r"(?m)^[ \t]*(?:[-–—][ \t]+|[^\W\d_][\w.-]{0,19}:[ \t]+)"
    r"|\r\n|\r|\n|\\[Nnh]"
    r"|<[^<>\r\n]{1,256}>"
    r"|\{\{[^{}\r\n]{1,128}\}\}|\{[^{}\r\n]{1,128}\}"
    r"|%(?:\([A-Za-z_]\w*\)|[1-9]\d*\$)?[sdif]|%%"
)
MAX_STRUCTURE_SEGMENTS = 256


def _structure_parts(text):
    """Return immutable (protected, text) spans including boundary whitespace."""
    parts = []

    def add_text(value):
        if not value:
            return
        if not value.strip():
            parts.append((True, value))
            return
        stripped = value.strip()
        left = len(value) - len(value.lstrip())
        right = len(value.rstrip())
        if left:
            parts.append((True, value[:left]))
        parts.append((False, stripped))
        if right < len(value):
            parts.append((True, value[right:]))

    cursor = 0
    for match in _STRUCTURE_TOKEN.finditer(text):
        add_text(text[cursor:match.start()])
        parts.append((True, match.group()))
        cursor = match.end()
    add_text(text[cursor:])
    return tuple(parts)


def _structure_signature(parts):
    return tuple((protected, text if protected else None) for protected, text in parts)


def _preserved_structure(before, after):
    return _structure_signature(_structure_parts(before)) == _structure_signature(
        _structure_parts(after))


def _translate_protected_batch(adapter, ready, leg, batch, check):
    """Use original cue batches unchanged when plain; otherwise translate spans.

    Temporary span IDs stay local to this call. Never expose partial output.
    All spans use one approved engine/revision; final cue IDs/times are restored.
    """
    layouts = tuple(_structure_parts(cue.text) for cue in batch)
    if all(layout == ((False, cue.text),) for cue, layout in zip(batch, layouts)):
        return adapter.translate_bounded_batch(leg.source, leg.target, batch)
    spans = []
    slots = []
    for cue, layout in zip(batch, layouts):
        for protected, text in layout:
            if not protected:
                if len(spans) >= MAX_STRUCTURE_SEGMENTS:
                    return CapabilityResult(CapabilityStatus.INVALID_INPUT)
                spans.append(Cue(len(spans), cue.start_ms, cue.end_ms, text))
    for group in _batches(tuple(spans)):
        check()
        result = adapter.translate_bounded_batch(leg.source, leg.target, group)
        check()
        if (not isinstance(result, CapabilityResult)
                or result.status is not CapabilityStatus.OK
                or result.engine != ready.engine or result.revision != ready.revision
                or not valid_batch(result.cues)
                or _cue_mapping(result.cues) != _cue_mapping(group)
                or any(_structure_parts(c.text) != ((False, c.text),)
                       for c in result.cues)):
            return CapabilityResult(CapabilityStatus.INVALID_OUTPUT)
        slots.extend(c.text for c in result.cues)
    values = iter(slots)
    output = tuple(Cue(cue.cue_id, cue.start_ms, cue.end_ms,
                       "".join(text if protected else next(values)
                               for protected, text in layout))
                   for cue, layout in zip(batch, layouts))
    if (not valid_batch(output)
            or not all(_preserved_structure(a.text, b.text) for a, b in zip(batch, output))):
        return CapabilityResult(CapabilityStatus.INVALID_OUTPUT)
    return CapabilityResult(CapabilityStatus.OK, ready.engine, ready.revision, output)


def _execute_strict(source, cues, capabilities, *, validate_leg,
                    cancelled, validate_document=None, cache_reader=None,
                    arabic_glossary=None, arabic_corpus=None):
    try:
        plan = strict_caption_legs(source)
    except ValueError:
        raise StrictTranslationError("translation_invalid_language") from None
    if (type(capabilities) is not tuple
            or len(capabilities) > MAX_LEG_CAPABILITIES
            or len({id(adapter) for adapter in capabilities}) != len(capabilities)
            or not callable(validate_leg) or not callable(cancelled)):
        raise StrictTranslationError("translation_invalid_input")

    def check():
        if cancelled():
            raise StrictTranslationError("translation_cancelled")

    check()
    if not plan:
        if source.script not in ("", "Arab"):
            raise StrictTranslationError("translation_invalid_language")
        return StrictBatchResult(cues, ())

    qualified = []
    for leg in plan:
        ready_adapters = []
        for adapter in capabilities:
            check()
            try:
                ready = adapter.prepare(leg.source, leg.target)
            except Exception:
                continue
            check()
            if (isinstance(ready, CapabilityResult)
                    and ready.status is CapabilityStatus.READY):
                ready_adapters.append((adapter, ready))
        if not ready_adapters:
            check()
            raise StrictTranslationError("translation_route_unavailable")
        qualified.append(tuple(ready_adapters))

    current = cues
    route = []
    for leg, adapters in zip(plan, qualified):
        leg_glossary = arabic_glossary
        if arabic_corpus is not None and leg.source.group == "en" and leg.target == ARABIC:
            leg_glossary = _snapshot_english_corpus(arabic_corpus, current,
                                                     arabic_glossary, check)
        # Compare the effective revision per leg, after the English pivot.
        leg_reader = cache_reader
        if (leg_reader is not None and leg_glossary is not None
                and leg_reader.glossary_revision != leg_glossary.revision):
            leg_reader = None
        for adapter, ready in adapters:
            # Start each alternate from the unchanged complete input of this
            # leg, never reuse a prefix produced by a different engine.
            if leg_reader is not None:
                cached = _read_validated_leg(leg_reader, leg, current, ready,
                                             validate_leg, validate_document, check,
                                             leg_glossary)
                if cached is not None:
                    route.append(RouteLeg(leg.source, leg.target,
                                          ready.engine + ":" + ready.revision))
                    current = cached
                    break
            output = []
            output_bytes = 0
            for batch in _batches(current):
                check()
                try:
                    result = _translate_protected_batch(adapter, ready, leg, batch, check)
                except StrictTranslationError:
                    raise
                except Exception:
                    break
                check()
                if (not isinstance(result, CapabilityResult)
                        or result.status is not CapabilityStatus.OK
                        or result.engine != ready.engine or result.revision != ready.revision
                        or not valid_batch(result.cues)
                        or _cue_mapping(result.cues) != _cue_mapping(batch)):
                    break
                try:
                    output_cues = _apply_arabic_glossary(leg, batch, result.cues,
                                                         leg_glossary)
                    output_bytes += sum(len(c.text.encode("utf-8", errors="strict"))
                                        for c in output_cues)
                    accepted = (output_bytes <= MAX_DOCUMENT_BYTES
                                and valid_batch(output_cues)
                                and all(_preserved_structure(a.text, b.text)
                                        for a, b in zip(batch, output_cues))
                                and validate_leg(leg, batch, output_cues) is True)
                except Exception:
                    accepted = False
                check()
                if not accepted:
                    break
                output.extend(output_cues)
            else:
                assembled = tuple(output)
                if (_document_valid(assembled)
                        and _cue_mapping(assembled) == _cue_mapping(current)):
                    if validate_document is not None:
                        try:
                            accepted = validate_document(leg, current, assembled) is True
                        except Exception:
                            accepted = False
                        check()
                        if not accepted:
                            continue
                    route.append(RouteLeg(leg.source, leg.target,
                                          ready.engine + ":" + ready.revision))
                    current = assembled
                    break
            check()
        else:
            check()
            raise StrictTranslationError("translation_leg_failed")
    check()
    return StrictBatchResult(current, tuple(route))


def translate_strict_batch(source, cues, capabilities, *, validate_leg,
                           cancelled=lambda: False):
    """Execute an independently validated batch through qualified adapters."""
    if not valid_batch(cues) or not _document_valid(cues):
        raise StrictTranslationError("translation_invalid_input")
    return _execute_strict(source, cues, capabilities, validate_leg=validate_leg,
                           cancelled=cancelled)


def translate_strict_document(source, cues, capabilities, *, validate_leg,
                              validate_document, cancelled=lambda: False,
                              cache_reader=None, arabic_glossary=None, arabic_corpus=None):
    """Translate a complete, independently validated immutable cue sequence.

    Each semantic leg has one actual engine/revision for all batches.
    Supported markup, placeholders, line breaks and speaker prefixes remain
    outside inference. Validate the assembled intermediate before the next leg. No partial
    output, file persistence, model approval or delivery is performed.
    An optional trusted, job-scoped reader may offer exact-leg cache entries;
    each hit is independently validated. No cache writes are performed.
    An optional immutable snapshot applies existing exact-phrase Arabic rules
    only to the English-to-Arabic leg; cached output must agree with it.
    An optional existing read-only corpus adds bounded, exact English hits
    below the personal/general glossary priority. No legacy model cache reads.
    Original Arabic is returned unchanged; its independent input validation
    remains the caller's responsibility. Cancellation is cooperative.
    """
    if (not _document_valid(cues) or not callable(validate_document)
            or (cache_reader is not None and type(cache_reader) is not StrictLegCacheReader)
            or (arabic_glossary is not None and type(arabic_glossary) is not ArabicGlossarySnapshot)
            or (arabic_corpus is not None and type(arabic_corpus) is not SubtitleCorpus)):
        raise StrictTranslationError("translation_invalid_input")
    return _execute_strict(source, cues, capabilities, validate_leg=validate_leg,
                           validate_document=validate_document, cancelled=cancelled,
                           cache_reader=cache_reader, arabic_glossary=arabic_glossary,
                           arabic_corpus=arabic_corpus)


def strict_leg_cache_key(leg, cues, ready, *, namespace_revision, glossary_revision):
    """Private exact-leg cache identity; not permission to reuse a cached result.

    Caller supplies verified namespace and glossary/memory revision digests.
    No legacy memory lookup or persistent writes occur here. A hit must still
    pass independent validation and exact engine/route checks.
    """
    if (type(leg) is not LegRequest or not _document_valid(cues)
            or not isinstance(ready, CapabilityResult)
            or ready.status is not CapabilityStatus.READY
            or not all(isinstance(v, str) and re.fullmatch(r"[0-9a-f]{64}", v)
                       for v in (namespace_revision, glossary_revision))
            or not ((leg.source.group == "en" and leg.target == ARABIC)
                    or (leg.source.group not in ("ar", "en") and leg.target == ENGLISH))):
        raise StrictTranslationError("translation_cache_context")
    payload = [STRICT_POLICY, "leg-cache-v2-structure", namespace_revision, glossary_revision,
               [leg.source.code, leg.source.group, leg.source.script],
               [leg.target.code, leg.target.group, leg.target.script],
               ready.engine, ready.revision,
               [[c.cue_id, c.start_ms, c.end_ms, c.text] for c in cues]]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=True,
                                    separators=(",", ":")).encode("ascii")).hexdigest()

@dataclass(frozen=True)
class StrictLegCacheEntry:
    key: str = field(repr=False)
    result: CapabilityResult = field(repr=False)


@dataclass(frozen=True)
class StrictLegCacheReader:
    """Trusted, job-scoped lookup only; storage and durable writes are separate."""
    lookup: Callable[[str], StrictLegCacheEntry | None] = field(repr=False)
    namespace_revision: str = field(repr=False)
    glossary_revision: str = field(repr=False)

    def __post_init__(self):
        if (not callable(self.lookup)
                or not all(isinstance(v, str) and re.fullmatch(r"[0-9a-f]{64}", v)
                           for v in (self.namespace_revision, self.glossary_revision))):
            raise ValueError("Invalid strict cache reader context")


def _read_validated_leg(reader, leg, current, ready, validate_leg,
                        validate_document, check, arabic_glossary=None):
    """A miss, corrupt entry or failed validation falls back to live inference.

    Lookup is supplied by a trusted caller and must already obey the job's
    resource/timeout policy. No persistent store or legacy memory is opened.
    """
    check()
    key = strict_leg_cache_key(leg, current, ready,
                               namespace_revision=reader.namespace_revision,
                               glossary_revision=reader.glossary_revision)
    try:
        entry = reader.lookup(key)
    except Exception:
        entry = None
    check()
    if type(entry) is not StrictLegCacheEntry or entry.key != key:
        return None
    result = entry.result
    if (type(result) is not CapabilityResult
            or result.status is not CapabilityStatus.OK
            or result.engine != ready.engine or result.revision != ready.revision
            or not _document_valid(result.cues)
            or _cue_mapping(result.cues) != _cue_mapping(current)):
        return None
    offset = 0
    for batch in _batches(current):
        check()
        output = result.cues[offset:offset + len(batch)]
        try:
            accepted = (valid_batch(output)
                        and all(_preserved_structure(a.text, b.text)
                                for a, b in zip(batch, output))
                        and _apply_arabic_glossary(leg, batch, output, arabic_glossary) == output
                        and validate_leg(leg, batch, output) is True)
        except Exception:
            accepted = False
        check()
        if not accepted:
            return None
        offset += len(batch)
    try:
        accepted = validate_document(leg, current, result.cues) is True
    except Exception:
        accepted = False
    check()
    return result.cues if accepted else None

def _apply_arabic_glossary(leg, source_cues, output_cues, glossary):
    if glossary is None or leg.source.group != "en" or leg.target != ARABIC:
        return output_cues
    amended = []
    for source, output in zip(source_cues, output_cues):
        before = _structure_parts(source.text)
        after = _structure_parts(output.text)
        if _structure_signature(before) != _structure_signature(after):
            raise ValueError("Invalid protected structure")
        pieces = []
        for (protected, original), (_, translated) in zip(before, after):
            value = None if protected else glossary.lookup(original)
            if value is not None:
                if _structure_parts(value) != ((False, value),):
                    raise ValueError("Glossary introduced protected structure")
                translated = value
            pieces.append(translated)
        amended.append(Cue(output.cue_id, output.start_ms, output.end_ms,
                           "".join(pieces)))
    return tuple(amended)

def _snapshot_english_corpus(corpus, cues, glossary, check):
    """Read only exact English inputs after the validated intermediate exists.

    Freeze actual eligible hits instead of trusting an index metadata label.
    Preserve caller cancellation and document bounds; no database writes.
    """
    base = glossary if glossary is not None else ArabicGlossarySnapshot({})
    hits = {}
    total = 0
    for text in dict.fromkeys(text for cue in cues
                             for protected, text in _structure_parts(cue.text)
                             if not protected):
        check()
        if base.lookup(text) is not None:
            continue
        try:
            target = corpus.lookup(text, "en")
            if (not isinstance(target, str) or len(target) > MAX_BATCH_CHARS
                    or _structure_parts(target) != ((False, target),)
                    or not usable_translation(text, target, "en")):
                continue
            total += len(text.encode("utf-8")) + len(target.encode("utf-8"))
        except (ValueError, UnicodeError):
            continue
        if total > MAX_DOCUMENT_BYTES:
            check()
            return base
        hits[text] = target
    check()
    return base.with_corpus_english(hits)
