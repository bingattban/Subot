"""Local synthetic ZIP fixtures; no real subtitles, paths or network."""
from io import BytesIO
import stat
import struct
from unittest import TestCase
from unittest.mock import patch
import zipfile

from media_archive import (decode_single_caption_zip, ArchiveFailure, ArchiveReason,
                           MAX_ARCHIVE, MAX_MEMBER)
from media_budget import BudgetFailure, BudgetLimits, BudgetReason, JobBudget
from runtime_safety import FINGERPRINT_FILES
from tools.publish_space import MANAGED


def archive(name="fixture.srt", body=b"abc", method=zipfile.ZIP_DEFLATED,
            *, mode=None, extra=b"", comment=b"", second=False):
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        entry = zipfile.ZipInfo(name)
        entry.compress_type = method
        entry.extra = extra
        if mode is not None:
            entry.create_system = 3
            entry.external_attr = mode << 16
        z.writestr(entry, body)
        z.comment = comment
        if second:
            z.writestr("other.srt", b"def")
    return buffer.getvalue()


def changed(data, field, value, fmt="<I", both=True):
    """Change matching local/central fixture fields without repacking."""
    local, central = {"crc": (14, 16), "size": (22, 24),
                      "flags": (6, 8), "method": (8, 10)}[field]
    result = bytearray(data)
    at = struct.unpack_from("<I", result, len(result)-6)[0]
    struct.pack_into(fmt, result, local, value)
    if both:
        struct.pack_into(fmt, result, at+central, value)
    return bytes(result)


class ArchiveTests(TestCase):
    def budget(self, **changes):
        values = dict(requests=0, input_bytes=0, decoded_bytes=MAX_MEMBER*2,
                      parser_units=MAX_ARCHIVE*2, attempts=10, temp_bytes=0,
                      concurrency=1, seconds=60)
        values.update(changes)
        return JobBudget(BudgetLimits(**values))

    def fails(self, data, reason, job=None):
        with self.assertRaises(ArchiveFailure) as error:
            decode_single_caption_zip(data, budget=self.budget() if job is None else job)
        self.assertIs(error.exception.reason, reason)
        self.assertEqual(str(error.exception), reason.value)

    def test_stored_and_deflated_payload(self):
        for method in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            with self.subTest(method=method):
                data = archive(method=method)
                job = self.budget()
                self.assertEqual(decode_single_caption_zip(data, budget=job), b"abc")
                self.assertEqual(job.snapshot()["used"]["decoded_bytes"], 3)
                self.assertEqual(job.snapshot()["used"]["parser_units"], len(data))
                self.assertEqual(job.snapshot()["active"], 0)

    def test_unsafe_names_and_nested_archives(self):
        for name in ("../x.srt", "/x.srt", "a/b.srt", "a\\b.srt",
                     "C:x.srt", "private-fixture.zip", ".hidden.srt", "a"*65+".srt"):
            with self.subTest(name=name):
                self.fails(archive(name=name), ArchiveReason.MEMBER)

    def test_special_file_modes(self):
        for mode in (stat.S_IFLNK|0o777, stat.S_IFIFO|0o600,
                     stat.S_IFDIR|0o700, stat.S_IFCHR|0o600):
            self.fails(archive(mode=mode), ArchiveReason.MEMBER)

    def test_reject_multiple_entries_and_metadata(self):
        for data in (archive(second=True), archive(comment=b"comment"),
                     archive(extra=b"\x99\x99\x00\x00"), archive()+b"trailing"):
            self.fails(data, ArchiveReason.FORMAT)

    def test_unsupported_flags_and_compression(self):
        data = archive()
        for field, value in (("flags", 1), ("flags", 8), ("method", 12)):
            self.fails(changed(data, field, value, "<H"), ArchiveReason.FORMAT)

    def test_mismatched_local_header(self):
        self.fails(changed(archive(), "size", 4, both=False), ArchiveReason.FORMAT)

    def test_bad_crc_keeps_charge(self):
        job = self.budget()
        self.fails(changed(archive(), "crc", 0), ArchiveReason.INTEGRITY, job)
        self.assertEqual(job.snapshot()["used"]["decoded_bytes"], 3)
        self.assertEqual(job.snapshot()["active"], 0)

    def test_forged_small_size_never_inflates_beyond_reservation(self):
        job = self.budget(decoded_bytes=2)
        data = changed(archive(body=b"a"*10000), "size", 2)
        self.fails(data, ArchiveReason.INTEGRITY, job)
        self.assertEqual(job.snapshot()["used"]["decoded_bytes"], 2)

    def test_oversized_and_empty_member_rejected(self):
        self.fails(archive(body=b""), ArchiveReason.SIZE)
        self.fails(changed(archive(), "size", MAX_MEMBER+1), ArchiveReason.SIZE)
        self.fails(b"x"*(MAX_ARCHIVE+1), ArchiveReason.SIZE)

    def test_decoded_budget_rejected_before_inflation(self):
        job = self.budget(decoded_bytes=2)
        with patch("media_archive.zlib.decompressobj") as inflate:
            with self.assertRaises(BudgetFailure) as error:
                decode_single_caption_zip(archive(), budget=job)
            self.assertIs(error.exception.reason, BudgetReason.LIMIT)
            inflate.assert_not_called()
        self.assertEqual(job.snapshot()["active"], 0)

    def test_parser_budget_and_cancel_before_work(self):
        data = archive()
        job = self.budget(parser_units=len(data)-1)
        with self.assertRaises(BudgetFailure):
            decode_single_caption_zip(data, budget=job)
        self.assertEqual(job.snapshot()["used"]["attempts"], 0)
        job = self.budget()
        job.cancel()
        with self.assertRaises(BudgetFailure) as error:
            decode_single_caption_zip(data, budget=job)
        self.assertIs(error.exception.reason, BudgetReason.CANCELLED)
        self.assertEqual(job.snapshot()["active"], 0)

    def test_shared_budget_across_archives(self):
        job = self.budget(decoded_bytes=6)
        for _ in range(2):
            self.assertEqual(decode_single_caption_zip(archive(), budget=job), b"abc")
        with self.assertRaises(BudgetFailure):
            decode_single_caption_zip(archive(), budget=job)
        self.assertEqual(job.snapshot()["used"]["decoded_bytes"], 6)

    def test_invalid_arguments_and_truncated_archive(self):
        self.fails(bytearray(archive()), ArchiveReason.INVALID)
        self.fails(b"x", ArchiveReason.SIZE)
        self.fails(archive()[:-1], ArchiveReason.FORMAT)
        with self.assertRaises(ArchiveFailure):
            decode_single_caption_zip(archive(), budget=None)

    def test_manifest(self):
        self.assertIn("media_archive.py", MANAGED)
        self.assertIn("media_archive.py", FINGERPRINT_FILES)
