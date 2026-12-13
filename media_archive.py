"""Inactive strict single-caption ZIP decoder, no filesystem extraction.

Supports only a deliberately narrow, bounded ZIP subset. Existing provider
archive behavior is unchanged. Returned bytes still need subtitle validation.
"""
from enum import Enum
import re
import stat
import struct
import zlib

from media_budget import JobBudget, Resource

MAX_ARCHIVE = 8 * 1024 * 1024
MAX_MEMBER = 2 * 1024 * 1024
_EOCD = struct.Struct("<4s4H2IH")
_CENTRAL = struct.Struct("<4s6H3I5H2I")
_LOCAL = struct.Struct("<4s5H3I2H")
_NAME = re.compile(rb"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\.(?:srt|vtt|ass|ssa)", re.I)


class ArchiveReason(str, Enum):
    INVALID = "invalid_archive"
    SIZE = "archive_size"
    FORMAT = "archive_format"
    MEMBER = "archive_member"
    INTEGRITY = "archive_integrity"


class ArchiveFailure(RuntimeError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason.value)


def _require(condition, reason=ArchiveReason.FORMAT):
    if not condition:
        raise ArchiveFailure(reason)


def decode_single_caption_zip(data, *, budget):
    """Decode one flat regular caption member with explicit shared limits.

    No paths returned or written. Reject extra fields, comments, ZIP64,
    encryption, descriptors, multi-disk/multi-member archives and trailing
    data. Budget parser units are input-byte allowances, not CPU cycles.
    Decoded output is reserved before inflation; no credit on failure.
    """
    _require(type(data) is bytes and type(budget) is JobBudget, ArchiveReason.INVALID)
    _require(_EOCD.size + _CENTRAL.size + _LOCAL.size < len(data) <= MAX_ARCHIVE,
             ArchiveReason.SIZE)
    with budget.slot():
        budget.charge({Resource.PARSER_UNITS: len(data), Resource.ATTEMPTS: 1})
        eocd_at = len(data) - _EOCD.size
        sig, disk, start_disk, count_disk, count, cd_size, cd_at, comment = \
            _EOCD.unpack_from(data, eocd_at)
        _require(sig == b"PK\x05\x06" and disk == start_disk == comment == 0
                 and count_disk == count == 1)
        _require(cd_at >= _LOCAL.size and cd_size >= _CENTRAL.size
                 and cd_at + cd_size == eocd_at)
        (sig, made, needed, flags, method, mtime, mdate, crc, compressed, size,
         name_len, extra_len, comment_len, disk_start, internal, external, offset) = \
            _CENTRAL.unpack_from(data, cd_at)
        _require(sig == b"PK\x01\x02" and offset == disk_start == extra_len == comment_len == 0
                 and flags in (0, 0x800) and method in (0, 8)
                 and 10 <= needed <= 20
                 and cd_size == _CENTRAL.size + name_len)
        _require(0 < size <= MAX_MEMBER and 0 < compressed <= MAX_ARCHIVE,
                 ArchiveReason.SIZE)
        kind = stat.S_IFMT(external >> 16)
        _require(kind in (0, stat.S_IFREG) and not external & 0x18,
                 ArchiveReason.MEMBER)
        name = data[cd_at + _CENTRAL.size:eocd_at]
        _require(_NAME.fullmatch(name) is not None, ArchiveReason.MEMBER)
        (sig, local_needed, local_flags, local_method, local_time, local_date,
         local_crc, local_compressed, local_size, local_name_len, local_extra) = \
            _LOCAL.unpack_from(data, 0)
        _require(sig == b"PK\x03\x04" and local_extra == 0
                 and (local_needed, local_flags, local_method, local_time, local_date,
                      local_crc, local_compressed, local_size, local_name_len)
                 == (needed, flags, method, mtime, mdate, crc, compressed, size, name_len))
        payload_at = _LOCAL.size + name_len
        _require(payload_at + compressed == cd_at
                 and data[_LOCAL.size:payload_at] == name)
        budget.charge({Resource.DECODED_BYTES: size})
        budget.remaining_seconds()
        payload = data[payload_at:cd_at]
        if method == 0:
            _require(compressed == size, ArchiveReason.INTEGRITY)
            result = payload
        else:
            # Raw DEFLATE; never use an unbounded flush or a second read.
            # Reject streams that cannot finish within the declared allowance.
            try:
                inflater = zlib.decompressobj(-zlib.MAX_WBITS)
                result = inflater.decompress(payload, size)
            except zlib.error:
                raise ArchiveFailure(ArchiveReason.INTEGRITY) from None
            _require(inflater.eof and not inflater.unconsumed_tail
                     and not inflater.unused_data, ArchiveReason.INTEGRITY)
        budget.remaining_seconds()
        _require(len(result) == size and zlib.crc32(result) == crc,
                 ArchiveReason.INTEGRITY)
        budget.remaining_seconds()
        return result
