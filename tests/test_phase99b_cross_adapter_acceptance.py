"""Cross-adapter qualification fixtures; never invoke network or models."""
import json
from unittest import TestCase
from unittest.mock import patch

from media_budget import BudgetFailure, BudgetLimits, BudgetReason, JobBudget
from media_contracts import SourceStatus
from media_dash import inspect_dash_subtitle_declarations
from media_hls import inspect_hls_subtitle_declarations
from media_html5 import inspect_html5_declarations
from media_qualification import Adapter, QualificationFailure
from media_resolver import DiscoveryRequest, DiscoveryResult, DiscoveryStatus, require_additive_dispatch
from media_security import NetworkPolicy, SecurityFailure
from media_structured import inspect_structured_declarations


def fixtures(reference="caption.vtt"):
    """Independent original declarations of one video and one caption."""
    html = ('<video id="v" src="clip.mp4"><track id="t" src="' + reference
            + '" kind="subtitles" srclang="zh-Hant-TW"></video>')
    structured = json.dumps({"@context": "https://schema.org", "@type": "VideoObject",
                             "identifier": "v", "contentUrl": "clip.mp4",
                             "caption": {"@type": "MediaObject", "identifier": "t",
                                         "contentUrl": reference, "inLanguage": "zh-Hant-TW",
                                         "encodingFormat": "text/vtt"}})
    hls = ('#EXTM3U\n#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="sub",NAME="t",'
           'LANGUAGE="zh-Hant-TW",URI="' + reference
           + '"\n#EXT-X-STREAM-INF:BANDWIDTH=1000,SUBTITLES="sub"\nclip.m3u8\n')
    dash = ('<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static"><Period id="p">'
            '<AdaptationSet id="v" contentType="video" mimeType="video/mp4">'
            '<Representation id="vr" bandwidth="1000"><BaseURL>clip.mp4</BaseURL>'
            '</Representation></AdaptationSet>'
            '<AdaptationSet id="t" contentType="text" mimeType="text/vtt" lang="zh-Hant-TW">'
            '<Representation id="tr" bandwidth="100"><BaseURL>' + reference
            + '</BaseURL></Representation></AdaptationSet></Period></MPD>')
    return (
        (Adapter.HTML5_DECLARATIONS, inspect_html5_declarations, "index.html", html.encode(), "tracks"),
        (Adapter.STRUCTURED_DECLARATIONS, inspect_structured_declarations, "index.json",
         structured.encode(), "captions"),
        (Adapter.HLS_SUBTITLE_DECLARATIONS, inspect_hls_subtitle_declarations, "master.m3u8",
         hls.encode(), "subtitles"),
        (Adapter.DASH_SUBTITLE_DECLARATIONS, inspect_dash_subtitle_declarations, "manifest.mpd",
         dash.encode(), "subtitles"),
    )


class DeclarationAcceptanceTests(TestCase):
    def setUp(self):
        self.policy = NetworkPolicy(("https://media.example.com",))
        self.prefix = "https://media.example.com/show/"

    def budget(self, attempts=4, units=65536):
        return JobBudget(BudgetLimits(0, 0, 0, units, attempts, 0, 1, 5))

    def inspect(self, row, budget):
        _, parser, path, body, _ = row
        return parser(self.policy, self.policy.admit(self.prefix + path), body, budget=budget)

    def test_four_adapters_partial_association_and_private_diagnostics_without_network(self):
        # Mock common socket entry points to ensure this fixture inspection
        # neither performs DNS resolution nor opens an actual connection.
        with patch("socket.getaddrinfo", side_effect=AssertionError("network")), \
                patch("socket.socket", side_effect=AssertionError("network")):
            job = self.budget()
            adapters = set()
            for row in fixtures():
                with self.subTest(adapter=row[0]):
                    result = self.inspect(row, job)
                    tracks = getattr(result, row[4])
                    self.assertIs(result.status, SourceStatus.PARTIAL)
                    self.assertEqual(len(tracks), 1)
                    self.assertEqual(tracks[0].language_tag, "zh-Hant-TW")
                    self.assertEqual(tracks[0].target.url, self.prefix + "caption.vtt")
                    self.assertEqual(result.diagnostic_fields(),
                                     {"adapter": row[0].value, "status": "partial", "track_count": 1})
                    self.assertNotIn("caption.vtt", repr(result))
                    adapters.add(result.diagnostic_fields()["adapter"])
            self.assertEqual(len(adapters), 4)
            self.assertEqual(job.snapshot()["used"]["attempts"], 4)
            self.assertEqual(job.snapshot()["used"]["requests"], 0)
            self.assertEqual(job.snapshot()["used"]["parser_units"], sum(len(row[3]) for row in fixtures()))
            self.assertEqual(job.snapshot()["active"], 0)

    def test_shared_budget_exhaustion_does_not_reset_between_adapters(self):
        rows = fixtures()
        job = self.budget(attempts=3)
        for row in rows[:3]:
            self.inspect(row, job)
        with self.assertRaises(BudgetFailure) as caught:
            self.inspect(rows[3], job)
        self.assertIs(caught.exception.reason, BudgetReason.LIMIT)
        self.assertEqual(job.snapshot()["used"]["attempts"], 3)
        self.assertEqual(job.snapshot()["active"], 0)

    def test_all_reject_unapproved_track_before_returning_partial_inventory(self):
        for row in fixtures("https://outside.example.org/track"):
            with self.subTest(adapter=row[0]):
                job = self.budget()
                with self.assertRaises(SecurityFailure):
                    self.inspect(row, job)
                self.assertEqual(job.snapshot()["used"]["attempts"], 1)
                self.assertEqual(job.snapshot()["active"], 0)

    def test_cancelled_budget_stops_each_adapter(self):
        for row in fixtures():
            with self.subTest(adapter=row[0]):
                job = self.budget()
                job.cancel()
                with self.assertRaises(BudgetFailure) as caught:
                    self.inspect(row, job)
                self.assertIs(caught.exception.reason, BudgetReason.CANCELLED)
                self.assertEqual(job.snapshot()["used"]["attempts"], 0)

    def test_closed_resolver_gate_for_every_declaration_adapter(self):
        req = DiscoveryRequest("fixture-job", self.prefix + "index.html")
        for row in fixtures():
            for status in (DiscoveryStatus.EMPTY, DiscoveryStatus.REFUSED,
                           DiscoveryStatus.BLOCKED, DiscoveryStatus.CANCELLED):
                with self.subTest(adapter=row[0], status=status):
                    with self.assertRaises(QualificationFailure):
                        require_additive_dispatch(DiscoveryResult(req, status), row[0],
                                                  current_request=req, current_job_id=req.job_id)
