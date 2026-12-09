"""Real local media comparison, not a live download or speech-quality benchmark."""
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic
import unittest
import wave

from smart_audio import LEGACY_FORMAT, smart_audio_format


def run(*args):
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *map(str,args)],
                   check=True, capture_output=True, timeout=30)


class SmartAudioRealTests(unittest.TestCase):
    def test_same_source_smaller_encoded_file_preserves_decoded_timeline(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.wav"
            run("-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
                "-t", "8", "-ac", "2", "-c:a", "pcm_s16le", source)
            tracks = []
            paths = {}
            for rate in (48, 120, 160):
                fid = "opus" + str(rate)
                target = root / (fid + ".opus")
                run("-i", source, "-c:a", "libopus", "-b:a", str(rate)+"k",
                    "-vbr", "off", target)
                paths[fid] = target
                tracks.append({"format_id":fid,"abr":rate,
                               "filesize":target.stat().st_size,"acodec":"opus",
                               "vcodec":"none","language":"en","protocol":"https",
                               "has_drm":False,"asr":48000,"audio_channels":2})
            selector = smart_audio_format({"formats":tracks})
            self.assertEqual(selector, "opus120/" + LEGACY_FORMAT)
            reference, chosen = paths["opus160"], paths["opus120"]
            self.assertLessEqual(chosen.stat().st_size, reference.stat().st_size * .8)
            timings = {}
            samples = {}
            for label, path in (("reference",reference),("chosen",chosen)):
                pcm = root / (label + ".wav")
                started = monotonic()
                run("-i", path, "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", pcm)
                timings[label] = monotonic() - started
                with wave.open(str(pcm),"rb") as decoded:
                    self.assertEqual(decoded.getframerate(),16000)
                    self.assertEqual(decoded.getnchannels(),1)
                    self.assertEqual(decoded.getsampwidth(),2)
                    samples[label] = decoded.getnframes()
            self.assertEqual(samples["reference"],128000)
            self.assertEqual(samples["chosen"],samples["reference"])
            print("Smart Audio local fixture: "
                  f"reference_bytes={reference.stat().st_size} "
                  f"chosen_bytes={chosen.stat().st_size} "
                  f"reference_decode_s={timings['reference']:.3f} "
                  f"chosen_decode_s={timings['chosen']:.3f} "
                  f"decoded_samples={samples['chosen']}",flush=True)
