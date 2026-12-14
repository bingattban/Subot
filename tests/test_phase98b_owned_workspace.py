"""Offline workspace qualification using disposable local fixtures only."""
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from media_budget import (BudgetFailure, BudgetLimits, BudgetReason, JobBudget,
                          MAX_JOB_WORKSPACE_CREATIONS)
from media_workspace import (owned_workspace, WorkspaceFailure, WorkspaceReason,
                             MAX_WORKSPACE_WRITE_ATTEMPTS)
from runtime_safety import FINGERPRINT_FILES
from tools.publish_space import MANAGED


class WorkspaceTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def budget(self, size=100):
        return JobBudget(BudgetLimits(requests=0, input_bytes=0, decoded_bytes=0,
                                      parser_units=0, attempts=0, temp_bytes=size,
                                      concurrency=1, seconds=60))

    def fails(self, reason, fn, *args):
        with self.assertRaises(WorkspaceFailure) as caught:
            fn(*args)
        self.assertIs(caught.exception.reason, reason)
        self.assertEqual(str(caught.exception), reason.value)

    def test_private_regular_file_and_success_cleanup(self):
        job = self.budget()
        with owned_workspace(self.root, job) as work:
            path = work.write("caption.srt", b"abc")
            self.assertEqual(path.read_bytes(), b"abc")
            self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertTrue(path.is_file())
            self.assertEqual(job.snapshot()["used"]["temp_bytes"], 3)
        self.assertFalse(path.parent.exists())

    def test_rejects_unsafe_names_without_charge(self):
        job = self.budget()
        with owned_workspace(self.root, job) as work:
            for name in ("../x.srt", "/x.srt", "a/b.srt", "a\\b.srt",
                         "..", ".hidden", "a:b.srt", "a..srt",
                         "a\n.srt", "a\x00.srt", "a"*65+".srt", None):
                self.fails(WorkspaceReason.NAME, work.write, name, b"x")
            self.assertEqual(job.snapshot()["used"]["temp_bytes"], 0)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_rejects_mutable_data(self):
        job = self.budget()
        with owned_workspace(self.root, job) as work:
            self.fails(WorkspaceReason.INVALID, work.write, "a.srt", bytearray(b"x"))
            self.assertEqual(job.snapshot()["used"]["temp_bytes"], 0)

    def test_duplicate_never_overwrites(self):
        job = self.budget()
        with owned_workspace(self.root, job) as work:
            path = work.write("a.srt", b"abc")
            self.fails(WorkspaceReason.WRITE, work.write, "a.srt", b"xyz")
            self.assertEqual(path.read_bytes(), b"abc")
            self.assertEqual(job.snapshot()["used"]["temp_bytes"], 6)

    def test_symlink_and_hardlink_never_overwrite_external_file(self):
        outside = self.root / "keep.txt"
        outside.write_bytes(b"keep")
        with owned_workspace(self.root, self.budget()) as work:
            directory = work.write("a.srt", b"abc").parent
            (directory / "link.srt").symlink_to(outside)
            os.link(outside, directory / "hard.srt")
            for name in ("link.srt", "hard.srt"):
                self.fails(WorkspaceReason.WRITE, work.write, name, b"bad")
            self.assertEqual(outside.read_bytes(), b"keep")
        self.assertEqual(outside.read_bytes(), b"keep")
        self.assertFalse(directory.exists())

    def test_cumulative_limit_before_creation(self):
        job = self.budget(5)
        with owned_workspace(self.root, job) as work:
            path = work.write("a.srt", b"abc")
            with self.assertRaises(BudgetFailure) as caught:
                work.write("b.srt", b"abc")
            self.assertIs(caught.exception.reason, BudgetReason.LIMIT)
            self.assertFalse((path.parent / "b.srt").exists())
            self.assertEqual(job.snapshot()["used"]["temp_bytes"], 3)

    def test_cancelled_work_still_cleans_up(self):
        job = self.budget()
        with owned_workspace(self.root, job) as work:
            path = work.write("a.srt", b"abc")
            job.cancel()
            with self.assertRaises(BudgetFailure) as caught:
                work.write("b.srt", b"abc")
            self.assertIs(caught.exception.reason, BudgetReason.CANCELLED)
        self.assertFalse(path.parent.exists())

    def test_partial_write_failure_removes_partial_file(self):
        job = self.budget()
        with owned_workspace(self.root, job) as work:
            path = work.write("a.srt", b"abc")
            original = os.write
            def partial(fd, data):
                if len(data) == 3:
                    return original(fd, data[:1])
                raise OSError("private-path-fixture")
            with patch("media_workspace.os.write", side_effect=partial):
                self.fails(WorkspaceReason.WRITE, work.write, "b.srt", b"xyz")
            self.assertFalse((path.parent / "b.srt").exists())
            self.assertEqual(job.snapshot()["used"]["temp_bytes"], 6)

    def test_exception_cleanup_and_closed_workspace(self):
        with self.assertRaisesRegex(RuntimeError, "fixture"):
            with owned_workspace(self.root, self.budget()) as work:
                path = work.write("a.srt", b"abc")
                raise RuntimeError("fixture")
        self.assertFalse(path.parent.exists())
        self.fails(WorkspaceReason.CLOSED, work.write, "b.srt", b"x")

    def test_distinct_workspaces_and_cleanup_isolation(self):
        with owned_workspace(self.root, self.budget()) as one:
            a = one.write("a.srt", b"one")
            with owned_workspace(self.root, self.budget()) as two:
                b = two.write("a.srt", b"two")
                self.assertNotEqual(a.parent, b.parent)
            self.assertFalse(b.parent.exists())
            self.assertEqual(a.read_bytes(), b"one")

    def test_invalid_parent_and_unsupported_platform(self):
        alias = self.root / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        for parent in (alias, Path("relative"), self.root / "missing"):
            self.fails(WorkspaceReason.INVALID, lambda: owned_workspace(parent, self.budget()).__enter__())
        with patch("media_workspace._supported", return_value=False):
            self.fails(WorkspaceReason.INVALID,
                       lambda: owned_workspace(self.root, self.budget()).__enter__())

    def test_empty_artifact_rejected_before_creation(self):
        job = self.budget(0)
        with owned_workspace(self.root, job) as work:
            self.fails(WorkspaceReason.EMPTY, work.write, "empty.srt", b"")
            self.assertEqual(job.snapshot()["used"]["temp_bytes"], 0)
            directory, = self.root.iterdir()
            self.assertEqual(list(directory.iterdir()), [])

    def test_actual_entry_cap_precedes_open_and_byte_charge(self):
        job = self.budget(MAX_WORKSPACE_WRITE_ATTEMPTS + 10)
        with owned_workspace(self.root, job) as work:
            for i in range(MAX_WORKSPACE_WRITE_ATTEMPTS):
                path = work.write(f"f{i}.srt", b"x")
            with patch("media_workspace.os.open") as opened:
                self.fails(WorkspaceReason.ENTRY_LIMIT, work.write, "extra.srt", b"x")
                opened.assert_not_called()
            self.assertEqual(len(list(path.parent.iterdir())), MAX_WORKSPACE_WRITE_ATTEMPTS)
            self.assertEqual(job.snapshot()["used"]["temp_bytes"], MAX_WORKSPACE_WRITE_ATTEMPTS)
        self.assertFalse(path.parent.exists())

    def test_failed_creation_attempts_consume_entry_allowance(self):
        job = self.budget()
        with owned_workspace(self.root, job) as work:
            with patch("media_workspace.MAX_WORKSPACE_WRITE_ATTEMPTS", 2):
                path = work.write("a.srt", b"a")
                self.fails(WorkspaceReason.WRITE, work.write, "a.srt", b"b")
                self.fails(WorkspaceReason.ENTRY_LIMIT, work.write, "b.srt", b"c")
                self.assertEqual(path.read_bytes(), b"a")
                self.assertFalse((path.parent / "b.srt").exists())
                self.assertEqual(job.snapshot()["used"]["temp_bytes"], 2)

    def test_shared_bytes_remain_bounded_across_workspaces(self):
        job = self.budget(3)
        with owned_workspace(self.root, job) as first:
            first.write("a.srt", b"ab")
            with owned_workspace(self.root, job) as second:
                second.write("b.srt", b"c")
                with self.assertRaises(BudgetFailure) as caught:
                    second.write("extra.srt", b"d")
                self.assertIs(caught.exception.reason, BudgetReason.LIMIT)
            self.assertEqual(job.snapshot()["used"]["temp_bytes"], 3)

    def test_job_directory_cap_survives_cleanup(self):
        job = self.budget()
        for _ in range(MAX_JOB_WORKSPACE_CREATIONS):
            with owned_workspace(self.root, job):
                self.assertEqual(len(list(self.root.iterdir())), 1)
            self.assertEqual(list(self.root.iterdir()), [])
        with patch("media_workspace.tempfile.mkdtemp") as create:
            with self.assertRaises(BudgetFailure) as caught:
                with owned_workspace(self.root, job):
                    self.fail("workspace creation exceeded job limit")
            self.assertIs(caught.exception.reason, BudgetReason.WORKSPACE_LIMIT)
            create.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_failed_directory_creation_is_not_refunded(self):
        job = self.budget()
        with patch("media_budget.MAX_JOB_WORKSPACE_CREATIONS", 1):
            with patch("media_workspace.tempfile.mkdtemp", side_effect=OSError("private fixture")):
                with self.assertRaises(WorkspaceFailure) as caught:
                    with owned_workspace(self.root, job):
                        self.fail("unexpected workspace")
                self.assertIs(caught.exception.reason, WorkspaceReason.INVALID)
            with self.assertRaises(BudgetFailure) as caught:
                with owned_workspace(self.root, job):
                    self.fail("failed creation was refunded")
            self.assertIs(caught.exception.reason, BudgetReason.WORKSPACE_LIMIT)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_directory_allowance_shared_across_concurrent_callers(self):
        from concurrent.futures import ThreadPoolExecutor

        job = self.budget()
        def reserve(_):
            try:
                job.reserve_workspace_creation()
                return True
            except BudgetFailure as exc:
                self.assertIs(exc.reason, BudgetReason.WORKSPACE_LIMIT)
                return False

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(reserve, range(MAX_JOB_WORKSPACE_CREATIONS * 2)))
        self.assertEqual(sum(results), MAX_JOB_WORKSPACE_CREATIONS)

    def test_new_job_has_independent_directory_allowance(self):
        with patch("media_budget.MAX_JOB_WORKSPACE_CREATIONS", 1):
            first = self.budget()
            with owned_workspace(self.root, first):
                pass
            with self.assertRaises(BudgetFailure):
                with owned_workspace(self.root, first):
                    self.fail("unexpected workspace")
            with owned_workspace(self.root, self.budget()):
                self.assertEqual(len(list(self.root.iterdir())), 1)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_cancelled_job_rejects_before_directory_creation(self):
        job = self.budget()
        job.cancel()
        with patch("media_workspace.tempfile.mkdtemp") as create:
            with self.assertRaises(BudgetFailure) as caught:
                with owned_workspace(self.root, job):
                    self.fail("unexpected workspace")
            self.assertIs(caught.exception.reason, BudgetReason.CANCELLED)
            create.assert_not_called()

    def test_manifest(self):
        self.assertIn("media_workspace.py", MANAGED)
        self.assertIn("media_workspace.py", FINGERPRINT_FILES)
