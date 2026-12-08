import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import shutil
import subprocess
import wave

from long_video_acquisition import (choose_acquisition, Acquisition, ensure_space,
                                    verify_download, normalize_complete_audio, required_space)
from video_selection import candidate_from_info
from video_duration import VideoDurationError, MAX_VIDEO_SECONDS, require_duration
from long_video import RATE

URL = "https://example.com/film"
DURATION = MAX_VIDEO_SECONDS + 1


def fmt(id="audio", **changes):
    data = dict(format_id=id,url="https://example.com/media.m4a",protocol="https",
                has_drm=False,acodec="aac",vcodec="none",abr=96,
                filesize=1024,ext="m4a",language="en")
    data.update(changes)
    return data


def info(*formats, **changes):
    result=dict(id="long-film",extractor_key="Generic",title="Film",
                duration=DURATION,formats=list(formats))
    result.update(changes)
    return result


def choose(data, **kwargs):
    identity=candidate_from_info(data,URL)
    return choose_acquisition(data,URL,kwargs.pop("identity",identity.identity if identity else ""),
                              kwargs.pop("seconds",DURATION),confirmed=kwargs.pop("confirmed",True))


class AcquisitionTests(unittest.TestCase):
    def test_independent_audio_before_progressive(self):
        data=info(fmt("video",vcodec="h264",ext="mp4",filesize=100),
                  fmt("audio",filesize=2000),fmt("small",filesize=1000))
        selected=choose(data)
        self.assertEqual(selected.format_id,"small")
        self.assertTrue(selected.audio_only)
        self.assertNotIn("https://",repr(selected))

    def test_progressive_fallback_and_normal_limit_unchanged(self):
        selected=choose(info(fmt("video",vcodec="h264",ext="mp4")))
        self.assertFalse(selected.audio_only)
        with self.assertRaises(VideoDurationError):
            require_duration(DURATION)

    def test_confirmation_identity_and_duration_are_required(self):
        data=info(fmt())
        for kwargs in (dict(confirmed=False),dict(identity="wrong"),dict(seconds=DURATION+1)):
            with self.subTest(kwargs=kwargs),self.assertRaises(VideoDurationError):
                choose(data,**kwargs)
        for changed in (dict(duration=18000),dict(duration=None),dict(duration=86401),
                        dict(is_live=True),dict(_type="playlist"),dict(has_drm=True)):
            with self.subTest(changed=changed),self.assertRaises(VideoDurationError):
                choose(info(fmt(),**changed))

    def test_reject_unreliable_format_metadata(self):
        for changed in (dict(filesize=None),dict(filesize=True),dict(filesize=2**31+1),
                        dict(has_drm=None),dict(has_drm=True),dict(protocol="m3u8_native"),
                        dict(fragments=[]),dict(manifest_url="https://example.com/index"),
                        dict(audio_track="alternate"),dict(format_note="commentary"),
                        dict(url="http://127.0.0.1/a.mp4"),dict(abr=32),
                        dict(format_id="a/b"),dict(acodec="none")):
            with self.subTest(changed=changed),self.assertRaises(VideoDurationError):
                choose(info(dict(fmt(),**changed)))
        for formats in ((fmt(),fmt()),(fmt(),fmt("other",language="fr"))):
            with self.assertRaises(VideoDurationError):
                choose(info(*formats))

    def test_ineligible_formats_still_reveal_audio_ambiguity(self):
        for alternate in (
            fmt("other", language="fr", filesize=None),
            fmt("other", audio_track="alternate", protocol="m3u8_native"),
            fmt("other", format_note="audio description", filesize=None),
            fmt("other", language_preference=-1, has_drm=True),
            fmt("other", language=None, abr=32),
            fmt("other", language="und", filesize=None),
            {"format_id":"uncertain","vcodec":"h264"},
            None,
        ):
            with self.subTest(alternate=alternate),self.assertRaises(VideoDurationError):
                choose(info(fmt(),alternate))
        video={"format_id":"video-only","vcodec":"h264","acodec":"none","language":"fr"}
        self.assertEqual(choose(info(fmt(),video)).format_id,"audio")
        self.assertEqual(choose(info(fmt(language=None))).format_id,"audio")

    def test_multiple_unlabelled_tracks_and_invalid_numeric_metadata(self):
        for data in (
            info(fmt(language=None),fmt("other",language=None)),
            info(fmt(abr=10**1000)),
        ):
            with self.assertRaises(VideoDurationError):
                choose(data)
        with self.assertRaises(VideoDurationError):
            choose(info(fmt()),seconds=10**1000)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),"requires media tools")
    def test_real_two_audio_streams_rejected_before_normalization(self):
        with tempfile.TemporaryDirectory() as temp,patch("long_video_acquisition.MAX_VIDEO_SECONDS",2):
            root=Path(temp); source=root/"source.mkv"; target=root/"complete.wav"
            subprocess.run(["ffmpeg","-nostdin","-v","error",
                            "-f","lavfi","-i","anullsrc=r=16000:cl=mono",
                            "-f","lavfi","-i","sine=frequency=440:sample_rate=16000",
                            "-map","0:a:0","-map","1:a:0","-t","3",
                            "-c:a","pcm_s16le",str(source)],check=True,
                           capture_output=True,timeout=20)
            plan=Acquisition("identity",3,"audio",source.stat().st_size,"mkv",URL,False)
            with patch("long_video_acquisition.subprocess.run",wraps=subprocess.run) as run:
                with self.assertRaises(VideoDurationError):
                    normalize_complete_audio(source,target,plan)
                self.assertEqual(run.call_count,1)
                self.assertEqual(run.call_args.args[0][0],"ffprobe")
            self.assertFalse(target.exists())
            self.assertTrue(source.is_file())

    def test_missing_or_untrusted_stream_inventory_fails_closed(self):
        with tempfile.TemporaryDirectory() as temp:
            source=Path(temp)/"source.m4a"; source.write_bytes(b"x"*1024)
            target=Path(temp)/"complete.wav"
            plan=choose(info(fmt()))
            for data in (b'{"streams":[]}', b'{"streams":[{"index":true}]}',
                         b'{"streams":[{"index":0},{"index":1}]}', b'not json'):
                with patch("long_video_acquisition.subprocess.run") as run:
                    run.return_value.stdout=data
                    with self.assertRaises(VideoDurationError):
                        normalize_complete_audio(source,target,plan)
                    self.assertEqual(run.call_count,1)
                    self.assertFalse(target.exists())

    def test_space_checked_before_download(self):
        selected=choose(info(fmt()))
        with tempfile.TemporaryDirectory() as temp,patch("long_video_acquisition.shutil.disk_usage") as usage:
            usage.return_value.free=required_space(selected)-1
            with self.assertRaises(VideoDurationError):
                ensure_space(temp,selected)
            usage.return_value.free=required_space(selected)
            ensure_space(temp,selected)

    def test_exact_file_only_no_partial_or_symlink(self):
        plan=choose(info(fmt()))
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp); source=root/"source.m4a"
            source.write_bytes(b"x"*1023)
            with self.assertRaises(VideoDurationError):
                verify_download(root,plan)
            source.write_bytes(b"x"*1024)
            self.assertEqual(verify_download(root,plan),source)
            partial=root/"source.part";partial.touch()
            with self.assertRaises(VideoDurationError):
                verify_download(root,plan)
            partial.unlink()
            source.unlink()
            source.symlink_to(root/"missing")
            with self.assertRaises(VideoDurationError):
                verify_download(root,plan)

    @unittest.skipUnless(shutil.which("ffmpeg"),"requires ffmpeg")
    def test_real_local_pcm_normalization_and_mismatch(self):
        with tempfile.TemporaryDirectory() as temp,patch("long_video_acquisition.MAX_VIDEO_SECONDS",2):
            source=Path(temp)/"source.wav"; target=Path(temp)/"complete.wav"
            with wave.open(str(source),"wb") as writer:
                writer.setnchannels(1);writer.setsampwidth(2);writer.setframerate(RATE)
                writer.writeframes(bytes(2)*(3*RATE))
            plan=Acquisition("identity",3,"audio",source.stat().st_size,"wav",URL,True)
            self.assertEqual(normalize_complete_audio(source,target,plan),target)
            with wave.open(str(target),"rb") as reader:
                self.assertEqual(reader.getnframes(),3*RATE)
            target.unlink()
            wrong=Acquisition("identity",10,"audio",source.stat().st_size,"wav",URL,True)
            with self.assertRaises(VideoDurationError):
                normalize_complete_audio(source,target,wrong)
            self.assertFalse(target.exists())

    def test_manifest(self):
        from runtime_safety import FINGERPRINT_FILES
        from tools.publish_space import MANAGED, PRIVATE
        self.assertEqual(FINGERPRINT_FILES.count("long_video_acquisition.py"),1)
        self.assertEqual(MANAGED.count("long_video_acquisition.py"),1)
        self.assertFalse(set(PRIVATE)&set(MANAGED))


if __name__=="__main__":
    unittest.main()
