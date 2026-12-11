"""Exact PCM extraction, real FFmpeg equivalence and bounded reads."""
import struct
import subprocess
import tempfile
import wave
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
from long_audio import extract_chunk, AudioChunkDurationError

class PCMChunkTests(TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.source=self.root/"source.wav"
        self.target=self.root/"chunk.wav"
        self.samples=b"".join(struct.pack("<h",i%65536-32768) for i in range(80000))
        with wave.open(str(self.source),"wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(self.samples)

    def read(self,path):
        with wave.open(str(path),"rb") as w:
            self.assertEqual((w.getnchannels(),w.getsampwidth(),w.getframerate()),(1,2,16000))
            return w.readframes(w.getnframes())

    def test_copy_matches_samples_and_original_ffmpeg_path(self):
        with patch("long_audio.subprocess.run") as ff:
            self.assertEqual(extract_chunk(self.source,self.target,237,3100),3100)
            ff.assert_not_called()
        expected=self.samples[237*32:(237+3100)*32]
        self.assertEqual(self.read(self.target),expected)
        reference=self.root/"reference.wav"
        with patch("long_audio._extract_pcm_chunk",return_value=False):
            self.assertEqual(extract_chunk(self.source,reference,237,3100),3100)
        self.assertEqual(self.read(reference),expected)

    def test_copy_is_bounded_and_avoids_model_or_ffmpeg(self):
        original=wave.Wave_read.readframes
        requested=[]
        def checked(reader,count):
            requested.append(count)
            return original(reader,count)
        with patch.object(wave.Wave_read,"readframes",checked), patch("long_audio.subprocess.run") as ff:
            self.assertEqual(extract_chunk(self.source,self.target,0,5000),5000)
        ff.assert_not_called()
        self.assertEqual(sum(requested),80000)
        self.assertLessEqual(max(requested),32768)
        self.assertEqual(self.read(self.target),self.samples)

    def test_short_tail_keeps_real_samples_and_rejects_large_mismatch(self):
        with patch("long_audio.subprocess.run") as ff:
            self.assertEqual(extract_chunk(self.source,self.target,4700,450),300)
            self.assertEqual(self.read(self.target),self.samples[4700*32:])
            with self.assertRaises(AudioChunkDurationError):
                extract_chunk(self.source,self.target,4700,1000)
            self.assertEqual(self.read(self.target),self.samples[4700*32:])
            with self.assertRaises(AudioChunkDurationError):
                extract_chunk(self.source,self.target,5001,1000)
            ff.assert_not_called()

    def test_truncated_pcm_cannot_be_accepted_as_complete(self):
        self.source.write_bytes(self.source.read_bytes()[:-2])
        with patch("long_audio.subprocess.run") as ff:
            with self.assertRaises(AudioChunkDurationError):
                extract_chunk(self.source,self.target,0,5000)
            ff.assert_not_called()

    def test_nonmatching_wave_format_uses_real_ffmpeg(self):
        source=self.root/"other.wav"
        with wave.open(str(source),"wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(8000)
            w.writeframes(b"\x00\x00"*8000)
        with patch("long_audio._extract_pcm_chunk", wraps=__import__("long_audio")._extract_pcm_chunk) as pcm:
            self.assertEqual(extract_chunk(source,self.target,0,1000),1000)
            pcm.assert_called_once()
        self.assertEqual(len(self.read(self.target)),32000)

    def test_ffmpeg_timeout_never_accepts_partial_chunk(self):
        with patch("long_audio._extract_pcm_chunk",return_value=False), \
             patch("long_audio.subprocess.run",side_effect=subprocess.TimeoutExpired("private",900)) as ff:
            self.target.write_bytes(b"partial")
            with self.assertLogs("long_audio",level="WARNING") as logs:
                with self.assertRaisesRegex(RuntimeError,"انتهت مهلة تجهيز الجزء الصوتي"):
                    extract_chunk(self.source,self.target,0,1000)
            self.assertEqual(ff.call_args.kwargs["timeout"],900)
            self.assertNotIn("private"," ".join(logs.output))
