"""Synthetic HLS master-playlist declarations, entirely offline."""
from unittest import TestCase

from media_budget import BudgetFailure, BudgetLimits, BudgetReason, JobBudget
from media_contracts import SourceStatus
from media_hls import MAX_RENDITIONS, inspect_hls_subtitle_declarations
from media_manifest import MAX_MANIFEST_BYTES, ManifestFailure, ManifestReason
from media_qualification import Adapter, QualificationFailure, require_qualified_adapter
from media_security import NetworkPolicy, SecurityFailure
from runtime_safety import FINGERPRINT_FILES
from tools.publish_space import MANAGED


class HlsSubtitleDeclarationsTests(TestCase):
    def setUp(self):
        self.policy = NetworkPolicy(("https://media.example.com", "https://other.example.com"))
        self.parent = self.policy.admit("https://media.example.com/show/master.m3u8")
        self.ar = '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="Arabic",LANGUAGE="ar",URI="ar/index.m3u8"'
        self.zh = '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="Chinese, Traditional",LANGUAGE="zh-Hant-TW",URI="zh/index.m3u8"'
        self.variant = '#EXT-X-STREAM-INF:BANDWIDTH=1000000,SUBTITLES="subs"'

    def budget(self, units=MAX_MANIFEST_BYTES):
        return JobBudget(BudgetLimits(0, 0, 0, units, 2, 0, 1, 5))

    def master(self, *tracks, variant=None, uri="video/index.m3u8"):
        return "\n".join(("#EXTM3U", *tracks, self.variant if variant is None else variant, uri)) + "\n"

    def parse(self, text, budget=None):
        body = text if type(text) is bytes else text.encode("ascii")
        return inspect_hls_subtitle_declarations(self.policy, self.parent, body,
                                                budget=self.budget() if budget is None else budget)

    def reject(self, text, reason=None):
        with self.assertRaises(ManifestFailure) as caught:
            self.parse(text)
        if reason is not None:
            self.assertIs(caught.exception.reason, reason)

    def test_association_exact_group_language_and_partial(self):
        result = self.parse(self.master(self.ar, self.zh))
        self.assertIs(result.status, SourceStatus.PARTIAL)
        self.assertEqual(result.master, self.parent)
        self.assertEqual(result.variant.url, "https://media.example.com/show/video/index.m3u8")
        self.assertEqual([t.group_id for t in result.subtitles], ["subs", "subs"])
        self.assertEqual([t.language_tag for t in result.subtitles], ["ar", "zh-Hant-TW"])
        self.assertEqual(result.subtitles[1].name, "Chinese, Traditional")
        self.assertEqual(result.subtitles[0].target.url, "https://media.example.com/show/ar/index.m3u8")
        self.assertEqual(result.diagnostic_fields(),
                         {"adapter": "hls_subtitle_declarations", "status": "partial", "track_count": 2})
        self.assertNotIn("index.m3u8", repr(result))

    def test_version_crlf_and_forced_declaration(self):
        text = self.master(self.ar + ",DEFAULT=YES,AUTOSELECT=YES,FORCED=YES")
        text = text.replace("#EXTM3U\n", "#EXTM3U\n#EXT-X-VERSION:4\n")
        self.assertTrue(self.parse(text.replace("\n", "\r\n")).subtitles[0].forced)

    def test_group_mismatch_missing_group_and_multiple_variants(self):
        self.reject(self.master(self.ar, self.zh.replace('GROUP-ID="subs"', 'GROUP-ID="other"')),
                    ManifestReason.REFERENCES)
        self.reject(self.master(self.ar, variant=self.variant.replace('"subs"', '"other"')),
                    ManifestReason.REFERENCES)
        self.reject(self.master(self.ar) + self.variant + "\nother.m3u8\n",
                    ManifestReason.REFERENCES)
        self.reject(self.master(), ManifestReason.REFERENCES)

    def test_unsafe_and_cross_origin_references(self):
        for url in ("https://127.0.0.1/a", "http://media.example.com/a", "file:///tmp/a",
                    "https://user:pass@media.example.com/a", "https://outside.example.org/a"):
            with self.subTest(url=url):
                with self.assertRaises(SecurityFailure):
                    self.parse(self.master(self.ar, uri=url))
        self.reject(self.master(self.ar.replace("ar/index.m3u8", "https://other.example.com/a")),
                    ManifestReason.ORIGIN)
        self.reject(self.master(self.ar, uri="https://other.example.com/a"), ManifestReason.ORIGIN)

    def test_protected_unknown_and_media_playlist_tags_rejected(self):
        for tag in ('#EXT-X-SESSION-KEY:METHOD=AES-128,URI="key"',
                    '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="key"', '#EXT-X-MAP:URI="init"',
                    "#EXTINF:5,", "#EXT-X-ENDLIST", "#EXT-X-DEFINE:NAME=x,VALUE=y"):
            with self.subTest(tag=tag):
                self.reject(self.master(tag, self.ar), ManifestReason.FORMAT)
        self.reject(self.master(self.ar.replace("TYPE=SUBTITLES", "TYPE=AUDIO")))

    def test_attribute_grammar_and_language(self):
        for track in (self.ar + ",LANGUAGE=\"en\"", self.ar + ",", self.ar + ",UNKNOWN=YES",
                      self.ar.replace('LANGUAGE="ar"', 'LANGUAGE=ar'),
                      self.ar.replace('LANGUAGE="ar"', 'LANGUAGE="und"'),
                      self.ar.replace('URI="ar/index.m3u8"', 'URI="'),
                      self.ar.replace(',URI="ar/index.m3u8"', ""),
                      self.ar + ",DEFAULT=YES,AUTOSELECT=NO"):
            with self.subTest(track=track):
                self.reject(self.master(track))
        self.reject(self.master(self.ar, variant=self.variant.replace("1000000", "0")))

    def test_duplicate_names_references_and_self_reference(self):
        self.reject(self.master(self.ar, self.ar.replace("ar/index.m3u8", "other.m3u8")),
                    ManifestReason.REFERENCES)
        self.reject(self.master(self.ar, self.ar.replace('NAME="Arabic"', 'NAME="other"')),
                    ManifestReason.REFERENCES)
        self.reject(self.master(self.ar, uri="ar/index.m3u8"), ManifestReason.REFERENCES)
        self.reject(self.master(self.ar, uri="master.m3u8"), ManifestReason.REFERENCES)

    def test_invalid_size_encoding_and_truncated_lines(self):
        self.reject(b"x" * (MAX_MANIFEST_BYTES+1), ManifestReason.SIZE)
        self.reject(b"\xff", ManifestReason.FORMAT)
        self.reject(self.master(self.ar, uri="x" * 4097), ManifestReason.SIZE)
        self.reject(self.master(self.ar).rsplit("video/index.m3u8", 1)[0].rstrip("\n"),
                    ManifestReason.REFERENCES)
        tracks = tuple(self.ar.replace('NAME="Arabic"', f'NAME="track{i}"')
                       .replace("ar/index.m3u8", f"{i}/index.m3u8") for i in range(MAX_RENDITIONS+1))
        self.reject(self.master(*tracks), ManifestReason.REFERENCES)

    def test_budget_and_cancellation(self):
        body = self.master(self.ar).encode()
        job = self.budget(len(body))
        self.parse(body, job)
        self.assertEqual(job.snapshot()["used"]["parser_units"], len(body))
        self.assertEqual(job.snapshot()["active"], 0)
        with self.assertRaises(BudgetFailure) as caught:
            self.parse(body, job)
        self.assertIs(caught.exception.reason, BudgetReason.LIMIT)
        job = self.budget()
        job.cancel()
        with self.assertRaises(BudgetFailure) as caught:
            self.parse(body, job)
        self.assertIs(caught.exception.reason, BudgetReason.CANCELLED)

    def test_gate_and_manifests(self):
        with self.assertRaises(QualificationFailure):
            require_qualified_adapter(Adapter.HLS_SUBTITLE_DECLARATIONS)
        self.assertIn("media_hls.py", FINGERPRINT_FILES)
        self.assertIn("media_hls.py", MANAGED)
