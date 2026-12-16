"""Inactive strict-caption capability contracts and local OPUS adapter.

No model import, package installation or network at import time. A planned
leg is not a qualified route. The caller must supply independently approved
model revision evidence and a target-aware output validator; no default
approval, legacy memory lookup, hidden pivot or direct foreign-to-Arabic fallback.
"""
from dataclasses import dataclass, field
from collections import OrderedDict
from enum import Enum
from typing import Protocol
import re

from language_policy import LanguageEvidence, STRICT_POLICY
from media_contracts import RouteLeg, _language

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



class StrictLegMemory:
    """Bounded in-memory reuse of complete validated legs within one job.

    Instantiate per trusted job; do not share across requests or threads.
    Exact immutable cue tuples (including whitespace, IDs and timestamps)
    are compared by value, not normalized legacy keys. No disk, diagnostics
    or access to existing persistent dictionaries. Every hit is revalidated.
    """
    def __init__(self):
        self._entries = OrderedDict()

    def _key(self, leg, ready, cues):
        return (STRICT_POLICY, leg, ready.engine, ready.revision, cues)

    def _get(self, key):
        value = self._entries.get(key)
        if value is not None:
            self._entries.move_to_end(key)
        return value

    def _put(self, key, cues):
        self._entries[key] = cues
        self._entries.move_to_end(key)
        # At most two whole input/output pairs; document byte/count limits
        # bound every retained pair independently.
        while len(self._entries) > 2:
            self._entries.popitem(last=False)

    def _discard(self, key):
        self._entries.pop(key, None)

    def clear(self):
        self._entries.clear()


def _check_leg_output(leg, current, adapter, ready, *, validate_leg,
                      validate_document, check, cached=None):
    output = []
    output_bytes = 0
    offset = 0
    for batch in _batches(current):
        check()
        if cached is None:
            try:
                result = adapter.translate_bounded_batch(leg.source, leg.target, batch)
            except Exception:
                return None
            check()
            if (not isinstance(result, CapabilityResult)
                    or result.status is not CapabilityStatus.OK
                    or result.engine != ready.engine or result.revision != ready.revision):
                return None
            translated = result.cues
        else:
            translated = cached[offset:offset + len(batch)]
            offset += len(batch)
        if (not valid_batch(translated)
                or _cue_mapping(translated) != _cue_mapping(batch)):
            return None
        try:
            output_bytes += sum(len(c.text.encode("utf-8", errors="strict"))
                                for c in translated)
            accepted = (output_bytes <= MAX_DOCUMENT_BYTES
                        and validate_leg(leg, batch, translated) is True)
        except Exception:
            accepted = False
        check()
        if not accepted:
            return None
        output.extend(translated)
    assembled = tuple(output)
    if (not _document_valid(assembled)
            or _cue_mapping(assembled) != _cue_mapping(current)
            or (cached is not None and offset != len(cached))):
        return None
    if validate_document is not None:
        try:
            accepted = validate_document(leg, current, assembled) is True
        except Exception:
            accepted = False
        check()
        if not accepted:
            return None
    check()
    return assembled


def _execute_strict(source, cues, capabilities, *, validate_leg,
                    cancelled, validate_document=None, memory=None):
    try:
        plan = strict_caption_legs(source)
    except ValueError:
        raise StrictTranslationError("translation_invalid_language") from None
    if (type(capabilities) is not tuple
            or len(capabilities) > MAX_LEG_CAPABILITIES
            or len({id(adapter) for adapter in capabilities}) != len(capabilities)
            or not callable(validate_leg) or not callable(cancelled)
            or (memory is not None and type(memory) is not StrictLegMemory)):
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
        for adapter, ready in adapters:
            check()
            key = memory._key(leg, ready, current) if memory is not None else None
            cached = memory._get(key) if memory is not None else None
            assembled = None
            if cached is not None:
                assembled = _check_leg_output(leg, current, adapter, ready,
                                              validate_leg=validate_leg,
                                              validate_document=validate_document,
                                              check=check, cached=cached)
                if assembled is None:
                    memory._discard(key)
            if assembled is None:
                assembled = _check_leg_output(leg, current, adapter, ready,
                                              validate_leg=validate_leg,
                                              validate_document=validate_document,
                                              check=check)
            if assembled is None:
                check()
                continue
            if memory is not None:
                memory._put(key, assembled)
            route.append(RouteLeg(leg.source, leg.target,
                                  ready.engine + ":" + ready.revision))
            current = assembled
            break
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
                              validate_document, cancelled=lambda: False, memory=None):
    """Translate a complete, independently validated immutable cue sequence.

    Each semantic leg has one actual engine/revision for all batches.
    Validate the assembled intermediate before the next leg. No partial
    output, file persistence, model approval or delivery is performed.
    Optional job-local memory holds only fully validated semantic legs.
    Original Arabic is returned unchanged; its independent input validation
    remains the caller's responsibility. Cancellation is cooperative.
    """
    if not _document_valid(cues) or not callable(validate_document):
        raise StrictTranslationError("translation_invalid_input")
    return _execute_strict(source, cues, capabilities, validate_leg=validate_leg,
                           validate_document=validate_document, cancelled=cancelled, memory=memory)
