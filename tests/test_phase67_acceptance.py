"""Cross-phase offline acceptance, with real PCM and synthetic decoder output.

No live provider, Telegram, GPU, or model downloads. Small fixtures exercise
the same acquisition, checkpoint, decoder adapter, and delivery code.
"""
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
import shutil

from long_video_acquisition import Acquisition, normalize_complete_audio, verify_download
from long_video import LongVideoWindows, RATE
from long_video_decode import decode_window
from long_video_delivery import build_parts, KINDS, enabled
from resume_store import ResumeStore
from subtitle_download import validate_srt
from runtime_safety import compute_source_fingerprint, FINGERPRINT_FILES
from video_duration import VideoDurationError, require_duration

IDENTITY="a"*64
URL="https://example.com/fixture"
OWNER="synthetic:owner"


@unittest.skipUnless(shutil.which("ffmpeg"),"requires ffmpeg")
class IntegratedAcceptance(unittest.TestCase):
    def test_acquisition_window_interruption_resume_and_delivery(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            download=root/"download"
            download.mkdir()
            source=download/"source.wav"
            with wave.open(str(source),"wb") as writer:
                writer.setnchannels(1)
                writer.setsampwidth(2)
                writer.setframerate(RATE)
                for sample in range(5):
                    writer.writeframes(bytes([sample,0])*RATE)
            plan=Acquisition(IDENTITY,5,"audio",source.stat().st_size,"wav",URL,True)
            self.assertEqual(verify_download(download,plan),source)
            with patch("long_video_acquisition.MAX_VIDEO_SECONDS",2):
                pcm=normalize_complete_audio(source,root/"complete.wav",plan)
            coordinator=LongVideoWindows(root/"checkpoints")
            calls=[]
            failure=[True]
            def transcribe(model,path,duration,key,options,normalize,timestamp,progress):
                with wave.open(str(path),"rb") as reader:
                    first=reader.readframes(1)[0]
                    self.assertEqual(reader.getnframes(),round(duration*RATE))
                calls.append(first)
                if first==2 and failure[0]:
                    raise RuntimeError("synthetic interruption")
                return ("1\n00:00:00,000 --> 00:00:01,000\nhello\n","en",duration,False)
            service=SimpleNamespace(
                whisper_beam=5,hotwords="",_opus_fallback=False,
                long_audio=SimpleNamespace(transcribe=transcribe),
                _normalize_lang=lambda value:value,_format_timestamp=str,
                _validate_transcript=Mock(),
                _translate_subtitle_content=Mock(return_value=
                    "1\n00:00:00,000 --> 00:00:01,000\nمرحبا\n"))
            def decode(path,window,key):
                return decode_window(service,None,path,window,key)
            with patch("long_video.MAX_VIDEO_SECONDS",2):
                with self.assertRaisesRegex(RuntimeError,"synthetic interruption"):
                    coordinator.run(pcm,5,IDENTITY,"fixture-profile",decode,confirmed=True)
                failure[0]=False
                merged=LongVideoWindows(root/"checkpoints").run(
                    pcm,5,IDENTITY,"fixture-profile",decode,confirmed=True)
            self.assertEqual(calls,[0,2,2,4])
            self.assertIn("00:00:04,000 --> 00:00:05,000",merged)
            self.assertEqual(merged.count("مرحبا"),3)
            out=root/"complete.srt"
            out.write_text(merged,encoding="utf-8")
            self.assertEqual(validate_srt(merged.encode(),"ar"),merged.encode())
            parts=build_parts(out,limit=128)
            self.assertGreater(len(parts),3)
            with patch("long_video_delivery.MAX_VIDEO_SECONDS",2):
                store=ResumeStore(root/"resume.sqlite3")
                key=store.begin_long(OWNER,URL,IDENTITY,5,"fixture")
                self.assertTrue(store.save_long_parts(key,OWNER,parts))
                self.assertTrue(store.mark_long_sent(key,OWNER,1,"srt"))
                store=ResumeStore(root/"resume.sqlite3")
                self.assertEqual(store.latest_long(OWNER)[0],key)
                self.assertTrue(store.long_part(key,OWNER,1,"srt")[1])
                self.assertIsNone(store.read_long(key,"other"))
                for part,kind,data in parts:
                    saved,sent=store.long_part(key,OWNER,part,kind)
                    self.assertEqual(saved,data)
                    self.assertEqual(sent,(part,kind)==(1,"srt"))
                    self.assertTrue(store.mark_long_sent(key,OWNER,part,kind))
                self.assertTrue(store.finish_long(key,OWNER))
                self.assertIsNone(store.latest_long(OWNER))
            self.assertFalse(enabled({}))
            with self.assertRaises(VideoDurationError):
                require_duration(18001)


class ReleaseBoundaryTests(unittest.TestCase):
    def test_runtime_paths_and_private_publish_boundary(self):
        from tools.publish_space import MANAGED, PRIVATE
        root=Path(__file__).resolve().parents[1]
        for name in ("cloudflare_core.py","browser_client.py","video_selection.py",
                     "smart_audio.py","long_video.py","long_video_decode.py",
                     "long_video_acquisition.py","long_video_delivery.py","asr_metrics.py"):
            self.assertEqual(MANAGED.count(name),1)
            self.assertEqual(FINGERPRINT_FILES.count(name),1)
            self.assertTrue((root/name).is_file())
        self.assertFalse(set(PRIVATE)&set(MANAGED))
        self.assertFalse(set(PRIVATE)&set(FINGERPRINT_FILES))
        self.assertFalse(any(name.startswith("cloudflare/") for name in MANAGED))
        self.assertRegex(compute_source_fingerprint(root),r"^[0-9a-f]{64}$")


if __name__=="__main__":
    unittest.main()
