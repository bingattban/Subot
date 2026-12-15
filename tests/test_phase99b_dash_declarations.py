"""Original synthetic MPD fixtures; no networking or real media."""
from unittest import TestCase

from media_budget import BudgetFailure, BudgetLimits, BudgetReason, JobBudget
from media_contracts import SourceStatus
from media_dash import MAX_DEPTH, inspect_dash_subtitle_declarations
from media_manifest import MAX_MANIFEST_BYTES, ManifestFailure, ManifestReason
from media_qualification import Adapter, QualificationFailure, require_qualified_adapter
from media_security import NetworkPolicy, SecurityFailure
from runtime_safety import FINGERPRINT_FILES
from tools.publish_space import MANAGED


class DashDeclarationsTests(TestCase):
    def setUp(self):
        self.policy = NetworkPolicy(("https://media.example.com", "https://other.example.com"))
        self.parent = self.policy.admit("https://media.example.com/show/manifest.mpd")
        self.video = '<AdaptationSet id="v" contentType="video" mimeType="video/mp4"><Representation id="vr" bandwidth="1000000"><BaseURL>clip.mp4</BaseURL></Representation></AdaptationSet>'
        self.ar = '<AdaptationSet id="ar" contentType="text" mimeType="text/vtt" lang="ar"><Representation id="ar1" bandwidth="1000"><BaseURL>ar.vtt</BaseURL></Representation></AdaptationSet>'
        self.zh = '<AdaptationSet id="zh" contentType="text" mimeType="application/ttml+xml" lang="zh-Hant-TW"><Representation id="zh1" bandwidth="1000"><BaseURL>zh.ttml</BaseURL></Representation></AdaptationSet>'

    def mpd(self, *sets, attrs='type="static"'):
        return '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" ' + attrs + '><Period id="p">' + ''.join(sets) + '</Period></MPD>'

    def budget(self, units=MAX_MANIFEST_BYTES):
        return JobBudget(BudgetLimits(0, 0, 0, units, 2, 0, 1, 5))

    def parse(self, value, budget=None):
        body = value if type(value) is bytes else value.encode()
        return inspect_dash_subtitle_declarations(self.policy, self.parent, body,
                                                 budget=self.budget() if budget is None else budget)

    def reject(self, value, reason=None):
        with self.assertRaises(ManifestFailure) as caught:
            self.parse(value)
        if reason is not None:
            self.assertIs(caught.exception.reason, reason)

    def test_association_and_original_language(self):
        result = self.parse(self.mpd(self.video, self.ar, self.zh))
        self.assertIs(result.status, SourceStatus.PARTIAL)
        self.assertEqual(result.period_id, "p")
        self.assertEqual(result.video_id, "v")
        self.assertEqual(result.video_representation_id, "vr")
        self.assertEqual(result.video.url, "https://media.example.com/show/clip.mp4")
        self.assertEqual([t.period_id for t in result.subtitles], ["p", "p"])
        self.assertEqual([t.representation_id for t in result.subtitles], ["ar1", "zh1"])
        self.assertEqual([t.language_tag for t in result.subtitles], ["ar", "zh-Hant-TW"])
        self.assertEqual(result.subtitles[1].declared_format, "application/ttml+xml")
        self.assertEqual(result.subtitles[0].target.url, "https://media.example.com/show/ar.vtt")
        self.assertEqual(result.diagnostic_fields(),
                         {"adapter": "dash_subtitle_declarations", "status": "partial", "track_count": 2})
        self.assertNotIn("clip.mp4", repr(result))

    def test_duration_claim_never_verified(self):
        text = self.mpd(self.video, self.ar, attrs='type="static" mediaPresentationDuration="PT999999H"')
        result = self.parse('<?xml version="1.0" encoding="UTF-8"?>' + text)
        self.assertIs(result.status, SourceStatus.PARTIAL)
        self.assertFalse(hasattr(result, "duration"))
        self.reject(self.mpd(self.video, self.ar, attrs='type="dynamic"'))
        self.reject(self.mpd(self.video, self.ar, attrs='type="static" mediaPresentationDuration="NaN"'))

    def test_multiple_periods_videos_or_representations(self):
        self.reject(self.mpd(self.video, self.ar).replace("</MPD>", '<Period id="other"/></MPD>'),
                    ManifestReason.REFERENCES)
        other = self.video.replace('id="v"', 'id="v2"').replace('id="vr"', 'id="vr2"').replace("clip.mp4", "other.mp4")
        self.reject(self.mpd(self.video, other, self.ar), ManifestReason.REFERENCES)
        self.reject(self.mpd(self.video, self.ar.replace("</AdaptationSet>", '<Representation id="r2"/></AdaptationSet>')),
                    ManifestReason.REFERENCES)
        self.reject(self.mpd(self.video), ManifestReason.REFERENCES)

    def test_unsafe_and_external_references(self):
        for url in ("https://127.0.0.1/a", "http://media.example.com/a", "file:///tmp/a",
                    "https://user:pass@media.example.com/a", "https://outside.example.org/a"):
            with self.subTest(url=url):
                with self.assertRaises(SecurityFailure):
                    self.parse(self.mpd(self.video, self.ar.replace("ar.vtt", url)))
        self.reject(self.mpd(self.video, self.ar.replace("ar.vtt", "https://other.example.com/ar.vtt")),
                    ManifestReason.ORIGIN)

    def test_protected_or_recursive_declarations_rejected(self):
        for extra in ('<ContentProtection schemeIdUri="urn:uuid:fixture"/>',
                      '<SegmentTemplate media="$Number$.m4s"/>', '<SegmentList/>',
                      '<BaseURL>other.vtt</BaseURL>'):
            with self.subTest(extra=extra):
                self.reject(self.mpd(self.video, self.ar.replace("</Representation>", extra + "</Representation>")))
        self.reject(self.mpd(self.video, self.ar.replace('id="ar"', 'id="ar" xml:base="https://other.example.com/"')))
        self.reject(self.mpd(self.video, self.ar.replace("ar.vtt", "manifest.mpd")), ManifestReason.REFERENCES)

    def test_dtd_entities_instructions_and_foreign_namespace_rejected(self):
        good = self.mpd(self.video, self.ar)
        for prefix in ('<!DOCTYPE MPD SYSTEM "file:///tmp/fixture">', '<!DOCTYPE MPD [<!ENTITY x "foo">]>',
                       '<?xml-stylesheet href="https://other.example.com/a"?>'):
            self.reject(prefix + good, ManifestReason.FORMAT)
        self.reject(good.replace("ar.vtt", "&x;"), ManifestReason.FORMAT)
        self.reject(good.replace("urn:mpeg:dash:schema:mpd:2011", "urn:fixture"), ManifestReason.FORMAT)

    def test_duplicate_ids_and_references(self):
        self.reject(self.mpd(self.video, self.ar, self.zh.replace('id="zh"', 'id="ar"')), ManifestReason.REFERENCES)
        self.reject(self.mpd(self.video, self.ar.replace("ar.vtt", "clip.mp4")), ManifestReason.REFERENCES)
        self.reject(self.mpd(self.video, self.ar.replace('id="ar1"', 'id="vr"')), ManifestReason.REFERENCES)

    def test_invalid_language_mime_and_bounds(self):
        self.reject(self.mpd(self.video, self.ar.replace('lang="ar"', 'lang="und"')))
        self.reject(self.mpd(self.video, self.ar.replace("text/vtt", "video/mp4")))
        self.reject(b"\xff", ManifestReason.FORMAT)
        self.reject(b"x" * (MAX_MANIFEST_BYTES+1), ManifestReason.SIZE)
        self.reject("<a>" * (MAX_DEPTH+1) + "</a>" * (MAX_DEPTH+1), ManifestReason.SIZE)
        self.reject(self.mpd(self.video, self.ar)[:-6], ManifestReason.FORMAT)

    def test_budget_and_cancellation(self):
        body = self.mpd(self.video, self.ar).encode()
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
            require_qualified_adapter(Adapter.DASH_SUBTITLE_DECLARATIONS)
        self.assertIn("media_dash.py", FINGERPRINT_FILES)
        self.assertIn("media_dash.py", MANAGED)
