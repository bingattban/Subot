"""Offline and real local FFmpeg fixtures; no network or external media."""
from io import BytesIO
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch, Mock
import wave

from media_budget import BudgetFailure, BudgetLimits, BudgetReason, JobBudget
from media_local import qualify_local_pcm, LocalMediaFailure, LocalMediaReason, MAX_LOCAL_WAV
from media_workspace import owned_workspace, WorkspaceFailure, WorkspaceReason
from runtime_safety import FINGERPRINT_FILES
from tools.publish_space import MANAGED


def pcm(channels=1, rate=16000, width=2):
    output = BytesIO()
    with wave.open(output, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(width)
        w.setframerate(rate)
        w.writeframes(b"\0" * (channels * width * 160))
    return output.getvalue()


class LocalMediaTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def budget(self, **changes):
        values = dict(requests=0, input_bytes=0, decoded_bytes=0,
                      parser_units=MAX_LOCAL_WAV*2, attempts=10,
                      temp_bytes=MAX_LOCAL_WAV*2, concurrency=1, seconds=60)
        values.update(changes)
        return JobBudget(BudgetLimits(**values))

    def test_real_ffmpeg_decodes_owned_pcm(self):
        job = self.budget()
        with owned_workspace(self.root, job) as work:
            path = work.write("fixture.wav", pcm())
            real_run = subprocess.run
            completed = []
            def observed_run(*args, **kwargs):
                result = real_run(*args, **kwargs)
                completed.append(result)
                return result
            with patch("media_local.subprocess.run", side_effect=observed_run) as proc:
                qualify_local_pcm(work, "fixture.wav", budget=job)
                proc.assert_called_once()
            self.assertEqual(len(completed), 1)
            self.assertEqual(completed[0].returncode, 0)
            self.assertEqual(job.snapshot()["used"]["parser_units"], len(pcm()))
            self.assertEqual(job.snapshot()["used"]["attempts"], 1)
            self.assertEqual(job.snapshot()["active"], 0)
        self.assertFalse(path.parent.exists())

    def test_fixed_command_and_descriptor_no_credentials(self):
        job = self.budget()
        with owned_workspace(self.root, job) as work:
            work.write("fixture.wav", pcm())
            def run(args, **kw):
                self.assertEqual(args, [
                    "ffmpeg", "-nostdin", "-v", "error", "-xerror",
                    "-protocol_whitelist", "pipe", "-f", "wav",
                    "-i", "pipe:0", "-map", "0:a:0", "-vn", "-sn", "-dn",
                    "-c:a", "pcm_s16le", "-f", "null", "-"])
                self.assertEqual(kw["executable"], str(Path(shutil.which("ffmpeg")).resolve(strict=True)))
                self.assertEqual(kw["env"], {"PATH": os.defpath, "LC_ALL": "C"})
                self.assertFalse(kw["shell"])
                self.assertTrue(kw["close_fds"])
                self.assertEqual(kw["stdout"], subprocess.DEVNULL)
                self.assertEqual(kw["stderr"], subprocess.DEVNULL)
                self.assertLessEqual(kw["timeout"], 10)
                self.assertEqual(os.read(kw["stdin"], 4), b"RIFF")
                return Mock(returncode=0)
            with patch("media_local.subprocess.run", side_effect=run) as proc:
                qualify_local_pcm(work, "fixture.wav", budget=job)
                proc.assert_called_once()

    def test_unowned_and_unsafe_names_never_launch(self):
        job = self.budget()
        with owned_workspace(self.root, job) as work:
            path = work.write("fixture.wav", pcm())
            (path.parent / "other.wav").write_bytes(pcm())
            with patch("media_local.subprocess.run") as proc:
                for name, reason in (("other.wav", WorkspaceReason.OWNERSHIP),
                                     ("../other.wav", WorkspaceReason.NAME),
                                     ("https://example.com/x.wav", WorkspaceReason.NAME)):
                    with self.assertRaises(WorkspaceFailure) as error:
                        qualify_local_pcm(work, name, budget=job)
                    self.assertIs(error.exception.reason, reason)
                proc.assert_not_called()

    def test_changed_replaced_or_linked_file_denied(self):
        job = self.budget()
        with owned_workspace(self.root, job) as work:
            changed = work.write("changed.wav", pcm())
            changed.write_bytes(pcm()+b"x")
            linked = work.write("linked.wav", pcm())
            os.link(linked, self.root / "hard.wav")
            replaced = work.write("replaced.wav", pcm())
            replaced.unlink()
            replaced.symlink_to(linked)
            with patch("media_local.subprocess.run") as proc:
                for name in ("changed.wav", "linked.wav", "replaced.wav"):
                    with self.assertRaises(WorkspaceFailure) as error:
                        qualify_local_pcm(work, name, budget=job)
                    self.assertIs(error.exception.reason, WorkspaceReason.OWNERSHIP)
                proc.assert_not_called()

    def test_other_budget_and_closed_workspace_denied(self):
        job = self.budget()
        with owned_workspace(self.root, job) as work:
            work.write("fixture.wav", pcm())
            with self.assertRaises(WorkspaceFailure):
                qualify_local_pcm(work, "fixture.wav", budget=self.budget())
        with self.assertRaises(WorkspaceFailure) as error:
            qualify_local_pcm(work, "fixture.wav", budget=job)
        self.assertIs(error.exception.reason, WorkspaceReason.CLOSED)

    def test_noncanonical_or_malformed_wav_never_launches(self):
        job = self.budget()
        with owned_workspace(self.root, job) as work:
            for i, payload in enumerate((pcm(channels=2), pcm(rate=8000),
                                         pcm(width=1), pcm()+b"x", b"x"*100)):
                name = f"bad{i}.wav"
                work.write(name, payload)
                with patch("media_local.subprocess.run") as proc:
                    with self.assertRaises(LocalMediaFailure) as error:
                        qualify_local_pcm(work, name, budget=job)
                    self.assertIs(error.exception.reason, LocalMediaReason.FORMAT)
                    proc.assert_not_called()

    def test_size_and_parser_budget_before_process(self):
        job = self.budget(parser_units=1)
        with owned_workspace(self.root, job) as work:
            work.write("fixture.wav", pcm())
            work.write("big.wav", b"x"*(MAX_LOCAL_WAV+1))
            with patch("media_local.subprocess.run") as proc:
                with self.assertRaises(BudgetFailure) as error:
                    qualify_local_pcm(work, "fixture.wav", budget=job)
                self.assertIs(error.exception.reason, BudgetReason.LIMIT)
                with self.assertRaises(LocalMediaFailure) as error:
                    qualify_local_pcm(work, "big.wav", budget=job)
                self.assertIs(error.exception.reason, LocalMediaReason.SIZE)
                proc.assert_not_called()

    def test_timeout_and_failure_release_slot(self):
        job = self.budget()
        with owned_workspace(self.root, job) as work:
            work.write("fixture.wav", pcm())
            for effect, reason in ((subprocess.TimeoutExpired("fixture", 1),
                                    LocalMediaReason.TIMEOUT),
                                   (OSError("private-fixture"), LocalMediaReason.DECODE)):
                with patch("media_local.subprocess.run", side_effect=effect):
                    with self.assertRaises(LocalMediaFailure) as error:
                        qualify_local_pcm(work, "fixture.wav", budget=job)
                    self.assertIs(error.exception.reason, reason)
                    self.assertEqual(str(error.exception), reason.value)
                    self.assertEqual(job.snapshot()["active"], 0)
            with patch("media_local.subprocess.run", return_value=Mock(returncode=1)):
                with self.assertRaises(LocalMediaFailure):
                    qualify_local_pcm(work, "fixture.wav", budget=job)

    def test_cancelled_during_decode_no_success(self):
        job = self.budget()
        with owned_workspace(self.root, job) as work:
            work.write("fixture.wav", pcm())
            def run(*args, **kw):
                job.cancel()
                return Mock(returncode=0)
            with patch("media_local.subprocess.run", side_effect=run):
                with self.assertRaises(BudgetFailure) as error:
                    qualify_local_pcm(work, "fixture.wav", budget=job)
                self.assertIs(error.exception.reason, BudgetReason.CANCELLED)
            self.assertEqual(job.snapshot()["active"], 0)

    def test_short_header_reads_succeed(self):
        job = self.budget()
        original = os.read
        with owned_workspace(self.root, job) as work:
            work.write("fixture.wav", pcm())
            with patch("media_local.os.read", side_effect=lambda fd, n: original(fd, min(n, 7))) as read:
                with patch("media_local.subprocess.run", return_value=Mock(returncode=0)) as proc:
                    qualify_local_pcm(work, "fixture.wav", budget=job)
                    proc.assert_called_once()
                    self.assertGreater(read.call_count, 1)

    def test_short_header_eof_fails_without_launch(self):
        job = self.budget()
        with owned_workspace(self.root, job) as work:
            work.write("fixture.wav", pcm())
            with patch("media_local.os.read", side_effect=[b"RIFF", b""]):
                with patch("media_local.subprocess.run") as proc:
                    with self.assertRaises(LocalMediaFailure) as error:
                        qualify_local_pcm(work, "fixture.wav", budget=job)
                    self.assertIs(error.exception.reason, LocalMediaReason.FORMAT)
                    proc.assert_not_called()
            self.assertEqual(job.snapshot()["active"], 0)

    def test_custom_trusted_executable_resolved_before_sanitizing_env(self):
        job = self.budget()
        custom = self.root / "custom-bin"
        custom.mkdir()
        executable = custom / "ffmpeg"
        executable.write_bytes(b"fixture only; never executed")
        executable.chmod(0o700)
        with owned_workspace(self.root, job) as work:
            work.write("fixture.wav", pcm())
            with patch.dict(os.environ, {"PATH": str(custom)}):
                with patch("media_local.subprocess.run", return_value=Mock(returncode=0)) as proc:
                    qualify_local_pcm(work, "fixture.wav", budget=job)
                    self.assertEqual(proc.call_args.args[0][0], "ffmpeg")
                    self.assertEqual(proc.call_args.kwargs["executable"], str(executable.resolve()))
                    self.assertEqual(proc.call_args.kwargs["env"], {"PATH": os.defpath, "LC_ALL": "C"})

    def test_invalid_executable_never_launches(self):
        job = self.budget()
        with owned_workspace(self.root, job) as work:
            work.write("fixture.wav", pcm())
            for candidate in (None, "relative/ffmpeg", str(self.root / "missing"), str(self.root)):
                with patch("media_local.shutil.which", return_value=candidate):
                    with patch("media_local.subprocess.run") as proc:
                        with self.assertRaises(LocalMediaFailure) as error:
                            qualify_local_pcm(work, "fixture.wav", budget=job)
                        self.assertIs(error.exception.reason, LocalMediaReason.DECODE)
                        proc.assert_not_called()

    def test_header_io_failures_have_safe_reason(self):
        job = self.budget()
        with owned_workspace(self.root, job) as work:
            work.write("fixture.wav", pcm())
            for operation in ("read", "lseek"):
                with self.subTest(operation=operation):
                    with patch("media_local.os." + operation,
                               side_effect=OSError("private-fixture")):
                        with patch("media_local.subprocess.run") as proc:
                            with self.assertRaises(LocalMediaFailure) as error:
                                qualify_local_pcm(work, "fixture.wav", budget=job)
                            self.assertIs(error.exception.reason, LocalMediaReason.INPUT_IO)
                            self.assertEqual(str(error.exception), "local_media_input_io")
                            proc.assert_not_called()
                    self.assertEqual(job.snapshot()["active"], 0)

    def test_manifest(self):
        self.assertIn("media_local.py", FINGERPRINT_FILES)
        self.assertIn("media_local.py", MANAGED)
