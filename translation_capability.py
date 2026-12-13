"""Inactive strict-caption capability contracts and local OPUS adapter.

No model import, package installation or network at import time. A planned
leg is not a qualified route. The caller must supply independently approved
model revision evidence and a target-aware output validator; no default
approval, legacy memory lookup, hidden pivot or direct foreign-to-Arabic fallback.
"""
from dataclasses import dataclass, field
from enum import Enum
from typing import Protocol
import re

from language_policy import LanguageEvidence
from media_contracts import _language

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
        if self.engine not in ("", "opus"):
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
