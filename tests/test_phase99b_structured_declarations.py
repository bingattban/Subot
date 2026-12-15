"""Original, synthetic offline Schema.org declaration fixtures."""
import json
from unittest import TestCase

from media_budget import BudgetFailure, BudgetLimits, BudgetReason, JobBudget
from media_contracts import SourceStatus
from media_qualification import Adapter, QualificationFailure, require_qualified_adapter
from media_security import NetworkPolicy, SecurityFailure
from media_structured import (MAX_JSON_BYTES, MAX_JSON_DEPTH, MAX_CAPTIONS,
                              StructuredFailure, StructuredReason, inspect_structured_declarations)
from runtime_safety import FINGERPRINT_FILES
from tools.publish_space import MANAGED


class StructuredDeclarationsTests(TestCase):
    def setUp(self):
        self.policy = NetworkPolicy(("https://media.example.com", "https://other.example.com"))
        self.parent = self.policy.admit("https://media.example.com/page/index.json")
        self.video = {"@context": "https://schema.org", "@type": "VideoObject",
                      "identifier": "fixture", "contentUrl": "../video.mp4"}
        self.track = {"@type": "MediaObject", "identifier": "track1",
                      "contentUrl": "ar.vtt", "inLanguage": "ar", "encodingFormat": "text/vtt"}

    def budget(self, units=MAX_JSON_BYTES):
        return JobBudget(BudgetLimits(0, 0, 0, units, 2, 0, 1, 5))

    def parse(self, obj, budget=None):
        body = obj if type(obj) is bytes else json.dumps(obj).encode()
        return inspect_structured_declarations(self.policy, self.parent, body,
                                               budget=self.budget() if budget is None else budget)

    def reject(self, obj, reason):
        with self.assertRaises(StructuredFailure) as caught:
            self.parse(obj)
        self.assertIs(caught.exception.reason, reason)
        self.assertEqual(str(caught.exception), reason.value)

    def test_exact_association_language_and_partial_status(self):
        other = dict(self.track, identifier="track2", contentUrl="zh.vtt", inLanguage="zh-Hant-TW")
        result = self.parse(dict(self.video, caption=[self.track, other], duration="PT1H30M"))
        self.assertIs(result.status, SourceStatus.PARTIAL)
        self.assertEqual(result.source_id, "fixture")
        self.assertEqual(result.target.url, "https://media.example.com/video.mp4")
        self.assertEqual([c.source_id for c in result.captions], ["fixture", "fixture"])
        self.assertEqual([c.track_id for c in result.captions], ["track1", "track2"])
        self.assertEqual([c.language_tag for c in result.captions], ["ar", "zh-Hant-TW"])
        self.assertEqual(result.captions[0].target.url, "https://media.example.com/page/ar.vtt")
        self.assertFalse(hasattr(result, "duration"))
        self.assertNotIn("fixture", repr(result))
        self.assertEqual(result.diagnostic_fields(),
                         {"adapter": "structured_declarations", "status": "partial", "track_count": 2})

    def test_single_caption_object_and_no_caption(self):
        self.assertEqual(len(self.parse(dict(self.video, caption=self.track)).captions), 1)
        self.assertEqual(self.parse(self.video).captions, ())
        self.assertIs(self.parse(dict(self.video, duration="PT999999H")).status, SourceStatus.PARTIAL)

    def test_unknown_context_graph_and_protected_claims_rejected(self):
        for change in ({"@context": "https://other.example.com/context"},
                       {"@context": {"alias": "https://schema.org/"}},
                       {"@graph": [self.video]}, {"embedUrl": "/player"},
                       {"isLiveBroadcast": True}, {"drm": True},
                       {"@type": ["VideoObject"]}, {"duration": "Infinity"}):
            with self.subTest(change=change):
                self.reject(dict(self.video, **change), StructuredReason.SHAPE)
        self.reject([self.video, self.video], StructuredReason.SHAPE)

    def test_unsafe_or_external_references_rejected(self):
        for url in ("http://media.example.com/a", "file:///tmp/a",
                    "https://127.0.0.1/a", "https://outside.example.org/a",
                    "https://user:pass@media.example.com/a"):
            with self.subTest(url=url):
                with self.assertRaises(SecurityFailure):
                    self.parse(dict(self.video, contentUrl=url))
        self.reject(dict(self.video, caption=dict(self.track, contentUrl="https://other.example.com/a")),
                    StructuredReason.ORIGIN)

    def test_duplicate_keys_and_identifiers_rejected(self):
        self.reject(b'{"@type":"VideoObject","@type":"MediaObject"}', StructuredReason.AMBIGUOUS)
        self.reject(dict(self.video, caption=[self.track, dict(self.track, contentUrl="b.vtt")]),
                    StructuredReason.AMBIGUOUS)
        self.reject(dict(self.video, caption=[self.track, dict(self.track, identifier="other")]),
                    StructuredReason.AMBIGUOUS)
        self.reject(dict(self.video, caption=dict(self.track, identifier="fixture")),
                    StructuredReason.AMBIGUOUS)

    def test_ambiguous_track_shape_and_language_rejected(self):
        for change in ({"@type": "VideoObject"}, {"@context": "https://schema.org"},
                       {"inLanguage": "und"}, {"inLanguage": "ar--SA"},
                       {"encodingFormat": []}, {"encodingFormat": "video/mp4"},
                       {"identifier": None}, {"contentUrl": None}):
            with self.subTest(change=change):
                self.reject(dict(self.video, caption=dict(self.track, **change)), StructuredReason.SHAPE)
        self.reject(dict(self.video, caption="text only"), StructuredReason.SHAPE)

    def test_input_depth_and_caption_limits(self):
        self.reject(b"x" * (MAX_JSON_BYTES+1), StructuredReason.SIZE)
        self.reject(b"[" * (MAX_JSON_DEPTH+1) + b"]" * (MAX_JSON_DEPTH+1), StructuredReason.SIZE)
        self.reject(dict(self.video, caption=[self.track] * (MAX_CAPTIONS+1)), StructuredReason.SIZE)

    def test_invalid_encoding_truncation_and_numbers_rejected(self):
        self.reject(b"\xff", StructuredReason.INVALID)
        self.reject(b'{"@type":"VideoObject"', StructuredReason.SHAPE)
        self.reject(b'{"duration":NaN}', StructuredReason.SHAPE)
        self.reject(b'{"duration":123}', StructuredReason.SHAPE)
        self.reject(b'{"duration":1.5}', StructuredReason.SHAPE)

    def test_budget_accounting_and_cancellation(self):
        body = json.dumps(self.video).encode()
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

    def test_gate_denied_and_manifests(self):
        with self.assertRaises(QualificationFailure):
            require_qualified_adapter(Adapter.STRUCTURED_DECLARATIONS)
        self.assertIn("media_structured.py", FINGERPRINT_FILES)
        self.assertIn("media_structured.py", MANAGED)
