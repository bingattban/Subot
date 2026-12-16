"""Inactive job-owned workspace for bounded local artifacts.

Only a trusted, stable parent directory and trusted in-process callers are
supported. Scoped read-only descriptor borrowing is available to the narrow
local PCM qualifier; no general subprocess support, extraction, OS quota or
production callers.
"""
from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
from enum import Enum
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
from threading import Lock

from media_budget import JobBudget, Resource
from caption_workflow import CandidateRejected, strict_artifact_ready
from language_policy import STRICT_POLICY
from media_contracts import CaptionCandidate, ValidatedArtifact, RouteLeg, SourceStatus
from translation_capability import StrictBatchResult, _document_valid, _cue_mapping

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\.[A-Za-z0-9]{1,8}")
_CHUNK = 65536
MAX_WORKSPACE_WRITE_ATTEMPTS = 128  # Qualification-only, per workspace.


class WorkspaceReason(str, Enum):
    INVALID = "invalid_workspace"
    NAME = "invalid_name"
    CLOSED = "workspace_closed"
    WRITE = "workspace_write"
    CLEANUP = "workspace_cleanup"
    OWNERSHIP = "workspace_ownership"
    EMPTY = "workspace_empty_artifact"
    ENTRY_LIMIT = "workspace_entry_limit"


class WorkspaceFailure(RuntimeError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason.value)


def _supported():
    return (os.name == "posix" and hasattr(os, "O_NOFOLLOW")
            and hasattr(os, "O_DIRECTORY") and os.open in os.supports_dir_fd
            and os.unlink in os.supports_dir_fd
            and shutil.rmtree.avoids_symlink_attacks)


def _identity(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


class OwnedWorkspace:
    """Scope-bound flat files, exclusive creation, no caller-supplied paths.

    Use only through owned_workspace(). The parent and created directory
    must not be renamed or replaced by an untrusted same-UID actor.
    Returned paths are for trusted callers, not authorization for FFmpeg.
    Only nonempty byte artifacts are admitted. A per-workspace cumulative
    write-attempt cap bounds the identity table and file creation work;
    the shared byte ledger still covers all workspaces. This is not an
    OS inode quota. Directory creation also consumes a separate cumulative
    allowance from the shared job budget.
    """

    def __init__(self, path, fd, budget):
        self._path = path
        self._fd = fd
        self._budget = budget
        self._lock = Lock()
        self._files = {}
        self._write_attempts = 0

    def write(self, name, data):
        if type(name) is not str or not _NAME.fullmatch(name):
            raise WorkspaceFailure(WorkspaceReason.NAME)
        if type(data) is not bytes:
            raise WorkspaceFailure(WorkspaceReason.INVALID)
        if not data:
            raise WorkspaceFailure(WorkspaceReason.EMPTY)
        with self._lock:
            if self._fd is None:
                raise WorkspaceFailure(WorkspaceReason.CLOSED)
            self._budget.remaining_seconds()
            if self._write_attempts >= MAX_WORKSPACE_WRITE_ATTEMPTS:
                raise WorkspaceFailure(WorkspaceReason.ENTRY_LIMIT)
            self._budget.charge({Resource.TEMP_BYTES: len(data)})
            # Charge before opening; failed exclusive creates and partial
            # writes also consume an attempt. No retry credit is granted.
            self._write_attempts += 1
            fd = None
            created = False
            try:
                fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                             | os.O_NOFOLLOW, 0o600, dir_fd=self._fd)
                created = True
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise WorkspaceFailure(WorkspaceReason.WRITE)
                view = memoryview(data)
                offset = 0
                while offset < len(view):
                    self._budget.remaining_seconds()
                    n = os.write(fd, view[offset:offset + _CHUNK])
                    if n <= 0:
                        raise WorkspaceFailure(WorkspaceReason.WRITE)
                    offset += n
                self._budget.remaining_seconds()
                identity = _identity(os.fstat(fd))
                os.close(fd)
                fd = None
                self._files[name] = identity
                return self._path / name
            except BaseException as exc:
                # Never unlink a pre-existing entry on an exclusive-open failure.
                try:
                    if fd is not None:
                        os.close(fd)
                    if created:
                        os.unlink(name, dir_fd=self._fd)
                except OSError:
                    raise WorkspaceFailure(WorkspaceReason.CLEANUP) from None
                if isinstance(exc, OSError):
                    raise WorkspaceFailure(WorkspaceReason.WRITE) from None
                raise

    @contextmanager
    def borrow_regular_file(self, name, budget):
        """Borrow only an unchanged file created here, using a read-only fd.

        Hold the workspace lock through the borrow to prevent in-process
        cleanup or writes. Stable parent and trusted same-UID actors required.
        """
        if type(name) is not str or not _NAME.fullmatch(name):
            raise WorkspaceFailure(WorkspaceReason.NAME)
        if budget is not self._budget:
            raise WorkspaceFailure(WorkspaceReason.INVALID)
        with self._lock:
            if self._fd is None:
                raise WorkspaceFailure(WorkspaceReason.CLOSED)
            budget.remaining_seconds()
            expected = self._files.get(name)
            if expected is None:
                raise WorkspaceFailure(WorkspaceReason.OWNERSHIP)
            fd = None
            try:
                try:
                    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                 dir_fd=self._fd)
                    info = os.fstat(fd)
                except OSError:
                    raise WorkspaceFailure(WorkspaceReason.OWNERSHIP) from None
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or _identity(info) != expected):
                    raise WorkspaceFailure(WorkspaceReason.OWNERSHIP)
                yield fd, info.st_size
            finally:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        raise WorkspaceFailure(WorkspaceReason.CLEANUP) from None

    def _close(self):
        with self._lock:
            fd, self._fd = self._fd, None
            if fd is not None:
                os.close(fd)


@contextmanager
def owned_workspace(parent, budget):
    """Create a unique private directory, remove it on success or failure.

    Cancellation does not suppress cleanup. Fail closed on unsupported
    platforms. Reserve a job-wide directory attempt before creation; cleanup
    and failed creation never restore it. No raw OS exception paths in
    expected diagnostic errors.
    """
    if not _supported() or type(budget) is not JobBudget:
        raise WorkspaceFailure(WorkspaceReason.INVALID)
    try:
        root = Path(parent)
        if not root.is_absolute() or root.resolve(strict=True) != root or not root.is_dir():
            raise WorkspaceFailure(WorkspaceReason.INVALID)
    except (OSError, TypeError, ValueError, RuntimeError):
        raise WorkspaceFailure(WorkspaceReason.INVALID) from None
    budget.reserve_workspace_creation()
    try:
        path = Path(tempfile.mkdtemp(prefix="subot-job-", dir=root))
    except OSError:
        raise WorkspaceFailure(WorkspaceReason.INVALID) from None
    workspace = None
    fd = None
    try:
        try:
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            info = os.fstat(fd)
            if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077:
                raise WorkspaceFailure(WorkspaceReason.INVALID)
            workspace = OwnedWorkspace(path, fd, budget)
            fd = None
        except OSError:
            raise WorkspaceFailure(WorkspaceReason.INVALID) from None
        yield workspace
    finally:
        try:
            try:
                if workspace is not None:
                    workspace._close()
                elif fd is not None:
                    os.close(fd)
            finally:
                shutil.rmtree(path)
        except OSError:
            raise WorkspaceFailure(WorkspaceReason.CLEANUP) from None


@dataclass(frozen=True)
class StagedCaption:
    artifact: ValidatedArtifact
    path: Path = field(repr=False)


def _srt_stamp(milliseconds):
    hours, remaining = divmod(milliseconds, 3600000)
    minutes, remaining = divmod(remaining, 60000)
    seconds, fraction = divmod(remaining, 1000)
    if hours > 999:
        raise CandidateRejected("caption_srt_timing")
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{fraction:03d}"


def _strict_srt_bytes(cues):
    """Canonical UTF-8 SRT without silent repair or lost cue identifiers."""
    from subtitle_download import MAX_SRT
    if not _document_valid(cues):
        raise CandidateRejected("caption_srt_cues")
    chunks = []
    size = 0
    for cue in cues:
        if (cue.cue_id > 999999999
                or any(ord(ch) < 32 and ch not in "\n\t" or ord(ch) == 127
                       for ch in cue.text)
                or any(not line.strip() for line in cue.text.split("\n"))):
            raise CandidateRejected("caption_srt_content")
        data = (f"{cue.cue_id}\n{_srt_stamp(cue.start_ms)} --> "
                f"{_srt_stamp(cue.end_ms)}\n{cue.text}\n").encode("utf-8")
        size += len(data) + bool(chunks)
        if size > MAX_SRT:
            raise CandidateRejected("caption_srt_size")
        chunks.append(data)
    return b"\n".join(chunks)


@contextmanager
def stage_strict_srt(parent, budget, candidate, original, result, *, validate_final):
    """Qualification-only private staging of a complete Arabic SRT.

    Trusted caller supplies independently admitted candidate, original complete
    validated cues and actual strict translation result. The final validator
    must independently verify source completeness, identity, language,
    semantic/format preservation and timing against original evidence.
    The existing SRT validator must return identical bytes (no repairs).
    The private workspace owns the file, enforces byte/deadline accounting
    and cleans it on exit. No public destination, cache or delivery occurs.
    Only use the returned path within this context; no atomic publication
    to a shared destination is implied.
    """
    from providers import ProviderError
    from subtitle_download import validate_srt

    if (type(budget) is not JobBudget or not isinstance(candidate, CaptionCandidate)
            or candidate.policy != STRICT_POLICY or type(result) is not StrictBatchResult
            or not callable(validate_final) or not _document_valid(original)
            or not _document_valid(result.cues)
            or _cue_mapping(original) != _cue_mapping(result.cues)
            or type(result.route) is not tuple
            or any(not isinstance(leg, RouteLeg)
                   or not re.fullmatch(r"(?:opus|argos):[0-9a-f]{64}", leg.engine_reference)
                   for leg in result.route)):
        raise CandidateRejected("caption_srt_evidence")
    if candidate.language.group == "ar" and result.cues != original:
        raise CandidateRejected("caption_srt_identity")
    budget.remaining_seconds()
    data = _strict_srt_bytes(result.cues)
    language = result.route[-1].target if result.route else candidate.language
    try:
        artifact = ValidatedArtifact(candidate, hashlib.sha256(data).hexdigest(),
                                     len(result.cues), language, result.route,
                                     SourceStatus.COMPLETE)
    except ValueError:
        raise CandidateRejected("caption_srt_evidence") from None
    if not strict_artifact_ready(artifact):
        raise CandidateRejected("caption_srt_evidence")
    budget.charge({Resource.ATTEMPTS: 1, Resource.PARSER_UNITS: len(data)})
    try:
        checked = validate_srt(data, language.code)
    except ProviderError:
        raise CandidateRejected("caption_srt_validation") from None
    if checked != data:
        raise CandidateRejected("caption_srt_changed")
    # Do not catch budget/cancellation or internal validator defects as
    # recoverable candidate failures. False is an explicit rejection.
    if validate_final(candidate, original, result, data) is not True:
        raise CandidateRejected("caption_srt_validation")
    budget.remaining_seconds()
    with owned_workspace(parent, budget) as workspace:
        path = workspace.write("caption.srt", data)
        yield StagedCaption(artifact, path)
