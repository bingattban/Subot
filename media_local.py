"""Inactive local PCM WAV decode qualification; not a general media runner."""
from enum import Enum
import os
from pathlib import Path
import shutil
import struct
import subprocess

from media_budget import JobBudget, Resource
from media_workspace import OwnedWorkspace

MAX_LOCAL_WAV = 2 * 1024 * 1024
MAX_LOCAL_SECONDS = 10
_HEADER = struct.Struct("<4sI4s4sIHHIIHH4sI")


class LocalMediaReason(str, Enum):
    INVALID = "invalid_local_media"
    FORMAT = "local_media_format"
    SIZE = "local_media_size"
    TIMEOUT = "local_media_timeout"
    DECODE = "local_media_decode"
    INPUT_IO = "local_media_input_io"


class LocalMediaFailure(RuntimeError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason.value)


def _require(condition, reason=LocalMediaReason.FORMAT):
    if not condition:
        raise LocalMediaFailure(reason)


def _check_pcm(fd, size, budget):
    """Only canonical 16 kHz mono signed 16-bit PCM WAV, no extra chunks."""
    _require(_HEADER.size < size <= MAX_LOCAL_WAV, LocalMediaReason.SIZE)
    header = bytearray()
    while len(header) < _HEADER.size:
        budget.remaining_seconds()
        try:
            chunk = os.read(fd, _HEADER.size - len(header))
        except OSError:
            raise LocalMediaFailure(LocalMediaReason.INPUT_IO) from None
        _require(bool(chunk))
        header.extend(chunk)
    budget.remaining_seconds()
    (riff, riff_size, wave, fmt, fmt_size, codec, channels, rate,
     byte_rate, align, bits, data, data_size) = _HEADER.unpack(header)
    _require((riff, wave, fmt, data) == (b"RIFF", b"WAVE", b"fmt ", b"data")
             and (fmt_size, codec, channels, rate, byte_rate, align, bits)
             == (16, 1, 1, 16000, 32000, 2, 16)
             and riff_size == size - 8 and data_size == size - _HEADER.size
             and data_size % 2 == 0)
    try:
        os.lseek(fd, 0, os.SEEK_SET)
    except OSError:
        raise LocalMediaFailure(LocalMediaReason.INPUT_IO) from None


def _trusted_ffmpeg():
    """Resolve the executable from trusted process configuration, not job data."""
    candidate = shutil.which("ffmpeg")
    _require(candidate is not None and os.path.isabs(candidate),
             LocalMediaReason.DECODE)
    try:
        executable = Path(candidate).resolve(strict=True)
        _require(executable.is_file() and os.access(executable, os.X_OK),
                 LocalMediaReason.DECODE)
    except (OSError, RuntimeError, ValueError):
        raise LocalMediaFailure(LocalMediaReason.DECODE) from None
    return str(executable)


def qualify_local_pcm(workspace, name, *, budget):
    """Check one owned canonical WAV via fixed FFmpeg decode-to-null.

    Input is an already-open read-only descriptor, not a path or URL.
    No user arguments, inherited credentials, output files or captured logs.
    The executable, process PATH and runtime are trusted configuration.
    This is not a process sandbox, hard CPU/memory quota, arbitrary media
    parser or production activation. Do not call on untrusted media until
    process isolation is qualified.

    Raises LocalMediaFailure for format, input I/O, executable and decode
    failures; media_workspace.WorkspaceFailure for ownership or cleanup;
    media_budget.BudgetFailure for limits, deadline or cancellation. Catch
    all three at the orchestration boundary; do not collapse their reasons.
    """
    _require(type(workspace) is OwnedWorkspace and type(budget) is JobBudget,
             LocalMediaReason.INVALID)
    with budget.slot():
        with workspace.borrow_regular_file(name, budget) as (fd, size):
            _require(_HEADER.size < size <= MAX_LOCAL_WAV, LocalMediaReason.SIZE)
            budget.charge({Resource.ATTEMPTS: 1, Resource.PARSER_UNITS: size})
            try:
                _check_pcm(fd, size, budget)
                executable = _trusted_ffmpeg()
                timeout = min(MAX_LOCAL_SECONDS, budget.remaining_seconds())
                # All argv elements are literal; only the trusted deployment
                # executable is selected separately, never from job data.
                result = subprocess.run(
                    ["ffmpeg", "-nostdin", "-v", "error", "-xerror",
                     "-protocol_whitelist", "pipe", "-f", "wav",
                     "-i", "pipe:0", "-map", "0:a:0", "-vn", "-sn", "-dn",
                     "-c:a", "pcm_s16le", "-f", "null", "-"],
                    stdin=fd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    env={"PATH": os.defpath, "LC_ALL": "C"},
                    executable=executable, shell=False, close_fds=True,
                    check=False, timeout=timeout)
            except subprocess.TimeoutExpired:
                raise LocalMediaFailure(LocalMediaReason.TIMEOUT) from None
            except OSError:
                raise LocalMediaFailure(LocalMediaReason.DECODE) from None
            budget.remaining_seconds()
            _require(result.returncode == 0, LocalMediaReason.DECODE)
