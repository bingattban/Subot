"""Plain ASS/SSA conversion; no subtitle fixture files or network access."""
import unittest

from providers import ProviderError
from subtitle_download import validate_payload, validate_srt
from test_vtt_conversion import archive

ASS = """[Script Info]
Title: Fixture
ScriptType: v4.00+
PlayResX: 640
PlayResY: 360
Timer: 100.0000

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,20,&H00FFFFFF,&H0000FFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,0,2,10,10,10,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:01.25,0:00:02.50,Default,,0,0,0,,مرحبا،\\Nبكم
Dialogue: 0,0:00:03.00,0:00:04.75,Default,,0,0,0,,أهلا, بالجميع
"""
SSA = """[Script Info]
Title: Fixture
ScriptType: v4.00
Timer: 100.0000

[V4 Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, TertiaryColour, BackColour, Bold, Italic, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, AlphaLevel, Encoding
Style: Default,Arial,20,16777215,65535,0,0,0,0,1,2,0,2,10,10,10,0,1

[Events]
Format: Marked, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: Marked=0,0:00:01.25,0:00:02.50,Default,,0000,0000,0000,,مرحبا،\\Nبكم
Dialogue: Marked=0,0:00:03.00,0:00:04.75,Default,,0000,0000,0000,,أهلا, بالجميع
"""
SRT = """1
00:00:01,250 --> 00:00:02,500
مرحبا،
بكم

2
00:00:03,000 --> 00:00:04,750
أهلا, بالجميع
""".encode("utf-8")


class AssSsaConversionTests(unittest.TestCase):
    def test_both_formats_preserve_text_and_exact_centisecond_timing(self):
        for text in (ASS, SSA):
            with self.subTest(format=text.splitlines()[2]):
                self.assertEqual(validate_payload(text.encode("utf-8"), "ar"), SRT)
                self.assertEqual(validate_payload(("\ufeff"+text.replace("\n","\r\n")).encode("utf-8"), "ar"), SRT)

    def test_archives_support_explicit_formats_and_unchanged_srt(self):
        for filename, text in (("movie.ASS", ASS), ("movie.ssa", SSA)):
            with self.subTest(filename=filename):
                self.assertEqual(validate_payload(archive((filename,text.encode("utf-8"))),"ar"), SRT)
        self.assertEqual(validate_payload(archive(("movie.ass",ASS.encode()),("movie.ssa",SSA.encode()),("movie.srt",SRT)), "ar"),SRT)
        self.assertEqual(validate_srt(SRT,"ar"),SRT)

    def test_conflicting_variants_and_unsafe_members_still_rejected(self):
        for entries in (
                (("movie.ass",ASS.encode()),("different.ssa",SSA.replace("أهلا","وداعا").encode())),
                (("../movie.ass",ASS.encode()),),
                (("movie.ssa",ASS.encode()),)):
            with self.subTest(entries=[name for name,_ in entries]), self.assertRaises(ProviderError):
                validate_payload(archive(*entries),"ar")

    def test_no_inline_overrides_or_non_dialogue_events(self):
        for text in (
                ASS.replace("مرحبا",r"{\k20}مرحبا"),
                ASS.replace("مرحبا",r"{\pos(1,2)}مرحبا"),
                ASS.replace("مرحبا",r"{\p1}m 0 0 l 10 10"),
                ASS.replace("مرحبا",r"{\i1}مرحبا"),
                ASS.replace("Dialogue: 0,","Comment: 0,",1),
                ASS.replace("Dialogue: 0,","Command: 0,",1),
                ASS.replace("Default,,0,0,0,,","Default,,0,0,0,Banner;",1),
                ASS.replace("Default,,0,0,0,,","Default,Alice,0,0,0,,",1),
                ASS.replace("مرحبا","<b>hello</b>"),
                ASS.replace(r"\N",r"\n")):
            with self.subTest(text=text.splitlines()[-2]),self.assertRaises(ProviderError):
                validate_payload(text.encode("utf-8"),"ar")

    def test_invalid_timing_style_and_extra_sections_fail_closed(self):
        for text in (
                ASS.replace("0:00:02.50","0:00:01.00"),
                ASS.replace("Timer: 100.0000","Timer: 95.0000"),
                SSA.replace("Timer: 100.0000","Timer: 90"),
                ASS.replace("0:00:01.25","0:00:01.251"),
                ASS.replace("Default,,0,0,0,,","Other,,0,0,0,,",1),
                ASS.replace("Default,,0,0,0,,","Default,,5,0,0,,",1),
                ASS.replace("Style: Default,","Style: Other,",1),
                ASS+"\n[Fonts]\nfontname: unexpected\n",
                ASS.replace("Effect, Text","Text, Effect"),
                ASS.replace("أهلا, بالجميع"," ")):
            with self.subTest(text=text.splitlines()[-1]),self.assertRaises(ProviderError):
                validate_payload(text.encode("utf-8"),"ar")
