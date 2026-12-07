import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import wave

from long_video import (RATE, Window, WindowResult, LongVideoWindows,
                        window_plan, merge_windows, MAX_TOTAL_SECONDS)
from video_duration import MAX_VIDEO_SECONDS, VideoDurationError, require_duration


def cue(start, end, text="مرحبا"):
    return WindowResult(f"1\n00:00:{start:02d},000 --> 00:00:{end:02d},000\n{text}\n")


class WindowPlanTests(unittest.TestCase):
    def test_actual_five_hour_boundaries_and_exact_tail(self):
        total = (MAX_VIDEO_SECONDS * 2 + 7)*RATE + 3
        plan = window_plan(total, total/RATE, confirmed=True)
        self.assertEqual([w.start_frame for w in plan],
                         [0, MAX_VIDEO_SECONDS*RATE, MAX_VIDEO_SECONDS*2*RATE])
        self.assertEqual([w.frames for w in plan], [MAX_VIDEO_SECONDS*RATE]*2+[7*RATE+3])
        self.assertEqual(sum(w.frames for w in plan), total)
        for w in plan:
            require_duration(w.seconds)
        with self.assertRaises(VideoDurationError):
            require_duration(total/RATE)

    def test_no_automatic_exception_or_unknown_duration(self):
        for seconds in (None, True, float("nan"), MAX_VIDEO_SECONDS,
                        MAX_TOTAL_SECONDS+1, MAX_VIDEO_SECONDS+30):
            with self.subTest(seconds=seconds), self.assertRaises(VideoDurationError):
                window_plan((MAX_VIDEO_SECONDS+1)*RATE,seconds,confirmed=True)
        with self.assertRaises(VideoDurationError):
            window_plan((MAX_VIDEO_SECONDS+1)*RATE,MAX_VIDEO_SECONDS+1)
        with self.assertRaises(VideoDurationError):
            window_plan((MAX_VIDEO_SECONDS+1)*RATE,MAX_VIDEO_SECONDS+1,confirmed=True,window_seconds=1)

    def test_merge_preserves_global_timestamps_and_multiline_text(self):
        plan=(Window(0,MAX_VIDEO_SECONDS*RATE),Window(MAX_VIDEO_SECONDS*RATE,2*RATE))
        output=merge_windows(plan,(cue(0,1,"أول\nسطر"),cue(0,2,"ثاني")))
        self.assertEqual(output,"1\n00:00:00,000 --> 00:00:01,000\nأول\nسطر\n\n2\n05:00:00,000 --> 05:00:02,000\nثاني\n")

    def test_missing_invalid_or_overrunning_windows_rejected(self):
        plan=(Window(0,2*RATE),Window(2*RATE,2*RATE))
        for results in ((cue(0,1),),(cue(0,1),cue(0,3)),
                        (cue(0,1),WindowResult("")),(cue(0,1),WindowResult("text",True))):
            with self.assertRaises(ValueError):
                merge_windows(plan,results)
        with self.assertRaises(ValueError):
            merge_windows((plan[0],Window(3*RATE,2*RATE)),(cue(0,1),cue(0,1)))

    def test_explicit_silent_window_does_not_invent_text(self):
        plan=(Window(0,2*RATE),Window(2*RATE,2*RATE))
        self.assertEqual(merge_windows(plan,(WindowResult("",True),cue(0,1))),
                         "1\n00:00:02,000 --> 00:00:03,000\nمرحبا\n")
        with self.assertRaises(ValueError):
            merge_windows(plan,(WindowResult("",True),WindowResult("",True)))


class CoordinatorTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.source=self.root/"source.wav"
        self.write_source()
        self.store=LongVideoWindows(self.root/"checkpoints")
        # Scale the limit only for short synthetic real PCM fixtures.
        limiter=patch("long_video.MAX_VIDEO_SECONDS",2)
        limiter.start()
        self.addCleanup(limiter.stop)

    def write_source(self, delta=0):
        with wave.open(str(self.source),"wb") as out:
            out.setnchannels(1);out.setsampwidth(2);out.setframerate(RATE)
            for i in range(5):
                out.writeframes(bytes([i+delta,0])*RATE)

    def run_windows(self, decode, **kwargs):
        return self.store.run(self.source,5,"media-id",kwargs.pop("profile","engine-v1"),
                              decode,confirmed=True,**kwargs)

    def test_resume_and_exact_samples(self):
        calls=[]
        def fail_second(path, window, key):
            calls.append(window.start_frame)
            if window.start_frame:
                raise RuntimeError("interrupted")
            with wave.open(str(path),"rb") as reader:
                self.assertEqual(reader.getnframes(),2*RATE)
                self.assertEqual(reader.readframes(RATE),bytes([0,0])*RATE)
                self.assertEqual(reader.readframes(RATE),bytes([1,0])*RATE)
            return cue(0,1)
        with self.assertRaises(RuntimeError):
            self.run_windows(fail_second)
        self.assertEqual(calls,[0,2*RATE])
        calls.clear()
        def recover(path,window,key):
            calls.append(window.start_frame)
            with wave.open(str(path),"rb") as reader:
                self.assertEqual(reader.getnframes(),window.frames)
                self.assertEqual(reader.readframes(RATE),bytes([window.start_frame//RATE,0])*RATE)
            return cue(0,1)
        result=self.run_windows(recover)
        self.assertEqual(calls,[2*RATE,4*RATE])
        self.assertIn("00:00:04,000 --> 00:00:05,000",result)
        calls.clear()
        self.assertEqual(self.run_windows(recover),result)
        self.assertEqual(calls,[])

    def test_changed_content_profile_or_corrupt_checkpoint_redecodes(self):
        calls=[]
        def decode(path,window,key):
            calls.append(window.start_frame)
            return cue(0,1)
        self.run_windows(decode)
        self.assertEqual(len(calls),3)
        first=next(self.store.root.glob("*/0.json"))
        first.write_text('{"checksum":"wrong"}')
        calls.clear()
        self.run_windows(decode)
        self.assertEqual(calls,[0])
        calls.clear()
        self.run_windows(decode,profile="engine-v2")
        self.assertEqual(len(calls),3)
        calls.clear()
        self.write_source(delta=1)
        self.run_windows(decode)
        self.assertEqual(len(calls),3)

    def test_truncated_pcm_and_insufficient_storage_fail_before_decoder(self):
        def decode(*args):
            self.fail("Decoder must not run")
        with patch("long_video.shutil.disk_usage") as usage:
            usage.return_value.free=0
            with self.assertRaises(VideoDurationError):
                self.run_windows(decode)
        with self.source.open("r+b") as stream:
            stream.truncate(100)
        with self.assertRaises(ValueError):
            self.run_windows(decode)

    def test_mixed_engine_window_is_deliverable_but_not_reused(self):
        calls=[]
        def decode(path,window,key):
            calls.append(window.start_frame)
            return WindowResult(cue(0,1).srt,cacheable=window.start_frame != 2*RATE)
        first=self.run_windows(decode)
        self.assertEqual(calls,[0,2*RATE,4*RATE])
        calls.clear()
        self.assertEqual(self.run_windows(decode),first)
        self.assertEqual(calls,[2*RATE])

    def test_manifest(self):
        from runtime_safety import FINGERPRINT_FILES
        from tools.publish_space import MANAGED, PRIVATE
        self.assertEqual(FINGERPRINT_FILES.count("long_video.py"),1)
        self.assertEqual(MANAGED.count("long_video.py"),1)
        self.assertFalse(set(PRIVATE)&set(MANAGED))


if __name__=="__main__":
    unittest.main()
