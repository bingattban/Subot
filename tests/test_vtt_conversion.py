import io
import unittest
import zipfile
from subtitle_download import validate_payload, validate_srt
from providers import ProviderError

VTT = "WEBVTT\n\n00:01.000 --> 00:02.500\nمرحبا\nبكم\n\n2\n00:00:03.000 --> 00:00:04.000\nأهلا\n".encode()
SRT = "1\n00:00:01,000 --> 00:00:02,500\nمرحبا\nبكم\n\n2\n00:00:03,000 --> 00:00:04,000\nأهلا\n".encode()

def archive(*entries):
    result = io.BytesIO()
    with zipfile.ZipFile(result,"w",compression=zipfile.ZIP_STORED) as z:
        for name,data in entries:
            z.writestr(name,data)
    return result.getvalue()

class WebVTTConversionTests(unittest.TestCase):
    def test_plain_vtt_preserves_every_cue_and_original_language(self):
        self.assertEqual(validate_payload(VTT,"ar"), SRT)
        self.assertEqual(validate_payload(b"\xef\xbb\xbf"+VTT,"ar"),SRT)
        self.assertEqual(validate_payload(VTT.replace(b"\n",b"\r\n"),"ar"),SRT)
    def test_zip_vtt_and_identical_srt(self):
        self.assertEqual(validate_payload(archive(("film.vtt",VTT)),"ar"),SRT)
        self.assertEqual(validate_payload(archive(("film.vtt",VTT),("film.srt",SRT)),"ar"),SRT)
        with self.assertRaises(ProviderError):
            validate_payload(archive(("film.vtt",VTT),("other.srt",SRT.replace("أهلا".encode(),"آخر".encode()))),"ar")
    def test_unsupported_markup_and_malformed_cues_fail_closed(self):
        for invalid in (VTT.replace("مرحبا".encode(),b"<b>hello</b>"),
                        VTT.replace(b"00:02.500",b"00:00.000"),
                        VTT.replace(b"00:02.500",b"00:02.500 align:start"),
                        VTT.replace(b"WEBVTT\n",b"WEBVTT\n\nSTYLE\n::cue { color:red }\n"),
                        VTT+b"\n3\nnot a timestamp\ntext\n"):
            with self.subTest(data=invalid),self.assertRaises(ProviderError):
                validate_payload(invalid,"ar")
    def test_existing_srt_validator_is_unchanged(self):
        self.assertEqual(validate_srt(SRT,"ar"),SRT)
        self.assertEqual(validate_payload(SRT,"ar"),SRT)
        with self.assertRaises(ProviderError):
            validate_payload(b"<html>not a subtitle</html>","ar")
    def test_unsafe_archive_member_still_rejected(self):
        with self.assertRaises(ProviderError):
            validate_payload(archive(("../film.vtt",VTT)),"ar")

if __name__ == "__main__":
    unittest.main()
