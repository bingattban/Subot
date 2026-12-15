"""Original synthetic HTML5 fixtures: no network, browser or downloaded media."""
from unittest import TestCase
from unittest.mock import patch

from media_budget import BudgetFailure, BudgetLimits, BudgetReason, JobBudget
from media_contracts import SourceStatus
from media_html5 import (HtmlFailure, HtmlReason, MAX_HTML_BYTES, MAX_TRACKS,
                         inspect_html5_declarations)
from media_qualification import Adapter, QualificationFailure, require_qualified_adapter
from media_security import NetworkPolicy, SecurityFailure
from runtime_safety import FINGERPRINT_FILES
from tools.publish_space import MANAGED


class Html5DeclarationsTests(TestCase):
    def setUp(self):
        self.policy = NetworkPolicy(("https://media.example.com", "https://other.example.com"))
        self.parent = self.policy.admit("https://media.example.com/page/index.html")

    def budget(self, units=MAX_HTML_BYTES, attempts=2):
        return JobBudget(BudgetLimits(0, 0, 0, units, attempts, 0, 1, 5))

    def parse(self, text, budget=None):
        body = text.encode("utf-8") if isinstance(text, str) else text
        return inspect_html5_declarations(self.policy, self.parent, body,
                                          budget=self.budget() if budget is None else budget)

    def reject(self, text, reason):
        with self.assertRaises(HtmlFailure) as caught:
            self.parse(text)
        self.assertIs(caught.exception.reason, reason)
        self.assertEqual(str(caught.exception), reason.value)

    def test_association_relative_tracks_and_partial_status(self):
        result = self.parse(
            '<!doctype html><html><body><div><video id="clip" controls>'
            '<source src="../clip.mp4" type="video/mp4">'
            '<track id="ar1" src="ar.vtt" srclang="ar" kind="subtitles">'
            '<track src="zh.vtt" srclang="zh-Hant-TW" kind="captions"/>'
            '</video></div></body></html>')
        self.assertIs(result.status, SourceStatus.PARTIAL)
        self.assertEqual(result.source_id, "clip")
        self.assertEqual(result.target.url, "https://media.example.com/clip.mp4")
        self.assertEqual([t.source_id for t in result.tracks], ["clip", "clip"])
        self.assertEqual([t.language_tag for t in result.tracks], ["ar", "zh-Hant-TW"])
        self.assertEqual(result.tracks[0].track_id, "ar1")
        self.assertEqual(result.tracks[0].target.url, "https://media.example.com/page/ar.vtt")
        self.assertEqual(result.tracks[1].kind, "captions")
        self.assertEqual(result.diagnostic_fields(),
                         {"adapter": "html5_declarations", "status": "partial", "track_count": 2})
        self.assertNotIn("clip.mp4", repr(result))

    def test_direct_src_without_tracks_is_partial(self):
        result = self.parse('<video id="v" src="/video.mp4"></video>')
        self.assertIs(result.status, SourceStatus.PARTIAL)
        self.assertEqual(result.tracks, ())

    def test_ambiguous_multiple_videos_or_sources_rejected(self):
        for text in (
            '<video id="v" src="/a"></video><video id="w" src="/b"></video>',
            '<video id="v" src="/a"><source src="/b"></video>',
            '<video id="v"><source src="/a"><source src="/b"></video>',
            '<video id="v" src="/a"><video id="w" src="/b"></video></video>',
        ):
            with self.subTest(text=text):
                self.reject(text, HtmlReason.AMBIGUOUS)

    def test_disallowed_or_external_references(self):
        for ref in ("http://media.example.com/video", "https://127.0.0.1/private",
                    "file:///tmp/secret", "https://unapproved.example.org/video",
                    "https://user:pass@media.example.com/video"):
            with self.subTest(ref=ref):
                with self.assertRaises(SecurityFailure):
                    self.parse('<video id="v" src="' + ref + '"></video>')
        self.reject('<video id="v" src="https://other.example.com/v"></video>',
                    HtmlReason.ORIGIN)
        self.reject('<video id="v" src="/v"><track kind="subtitles" srclang="en" '
                    'src="https://other.example.com/en.vtt"></video>', HtmlReason.ORIGIN)

    def test_hidden_or_unrecognized_structure_rejected(self):
        for text in (
            '<base href="https://media.example.com/"><video id="v" src="/a"></video>',
            '<script>anything</script><video id="v" src="/a"></video>',
            '<template><video id="v" src="/a"></video></template>',
            '<video id="v" src="/a" data-drm="true"></video>',
            '<video id="v" src="/a" duration="5"></video>',
            '<video id="v" src="/a" src="/b"></video>',
            '<video id="v" src="/a">',
            '<video id="v" src="/a"></video><script',
        ):
            with self.subTest(text=text):
                self.reject(text, HtmlReason.STRUCTURE)

    def test_track_association_and_unknown_language_rejected(self):
        for text in (
            '<track src="/ar.vtt" kind="subtitles" srclang="ar"><video id="v" src="/a"></video>',
            '<video id="v" src="/a"><track src="/x" kind="subtitles" srclang="und"></video>',
            '<video id="v" src="/a"><track src="/x" kind="metadata" srclang="ar"></video>',
            '<video id="v" src="/a"><track src="/x" kind="subtitles"></video>',
            '<video id="v" src="/a"><track id="v" src="/x" kind="subtitles" srclang="ar"></video>',
        ):
            with self.subTest(text=text):
                self.reject(text, HtmlReason.TRACK)

    def test_duplicate_track_references_and_ids_rejected(self):
        prefix = '<video id="v" src="/a"><track id="t" src="/x" kind="subtitles" srclang="ar">'
        self.reject(prefix + '<track id="t" src="/y" kind="subtitles" srclang="en"></video>',
                    HtmlReason.TRACK)
        self.reject(prefix + '<track src="/x" kind="subtitles" srclang="en"></video>',
                    HtmlReason.AMBIGUOUS)

    def test_parser_limits_and_invalid_encoding(self):
        self.reject(b"x" * (MAX_HTML_BYTES + 1), HtmlReason.SIZE)
        self.reject(b"\xff", HtmlReason.INVALID)
        self.reject('<video id="v" src="/a"></video>' + '<!--x-->' * 257, HtmlReason.SIZE)
        self.reject('<video id="v" src="/a">' + ''.join(
            f'<track src="/{i}" kind="subtitles" srclang="en">' for i in range(MAX_TRACKS+1))
            + '</video>', HtmlReason.TRACK)
        self.reject('<div>' * 17 + '<video id="v" src="/a"></video>' + '</div>' * 17,
                    HtmlReason.SIZE)

    def test_budget_cumulative_accounting_and_cancel(self):
        text = '<video id="v" src="/a"></video>'
        job = self.budget(units=len(text), attempts=2)
        self.parse(text, job)
        self.assertEqual(job.snapshot()["used"]["parser_units"], len(text))
        self.assertEqual(job.snapshot()["active"], 0)
        with self.assertRaises(BudgetFailure) as caught:
            self.parse(text, job)
        self.assertIs(caught.exception.reason, BudgetReason.LIMIT)
        job = self.budget()
        job.cancel()
        with self.assertRaises(BudgetFailure) as caught:
            self.parse(text, job)
        self.assertIs(caught.exception.reason, BudgetReason.CANCELLED)

    def test_truncated_eof_tokens_fail_closed(self):
        prefix = '<video id="v" src="/a"></video>'
        for tail in ("<script", "<", "</div", "<!--unfinished", "<!doctype",
                     '<?broken', '<track src="/x', '&unfinished'):
            with self.subTest(tail=tail):
                self.reject(prefix + tail, HtmlReason.STRUCTURE)

    def test_complete_comment_and_trailing_whitespace_remain_valid(self):
        result = self.parse('<video id="v" src="/a"></video><!--complete--> \r\n\t')
        self.assertIs(result.status, SourceStatus.PARTIAL)
        self.assertEqual(result.target.url, "https://media.example.com/a")

    def test_incomplete_buffer_rejected_before_tolerant_close(self):
        body = '<video id="v" src="/a"></video><script'
        job = self.budget()
        with patch("media_html5._Declarations.close") as close:
            with self.assertRaises(HtmlFailure) as caught:
                self.parse(body, job)
            self.assertIs(caught.exception.reason, HtmlReason.STRUCTURE)
            close.assert_not_called()
        self.assertEqual(job.snapshot()["used"]["parser_units"], len(body))
        self.assertEqual(job.snapshot()["used"]["attempts"], 1)
        self.assertEqual(job.snapshot()["active"], 0)

    def test_adapter_denied_and_manifests(self):
        with self.assertRaises(QualificationFailure):
            require_qualified_adapter(Adapter.HTML5_DECLARATIONS)
        self.assertIn("media_html5.py", FINGERPRINT_FILES)
        self.assertIn("media_html5.py", MANAGED)
