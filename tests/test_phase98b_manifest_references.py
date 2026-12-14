"""Offline manifest admission fixtures; no DNS or media fetching."""
from unittest import TestCase
from unittest.mock import patch

from media_budget import BudgetFailure, BudgetLimits, BudgetReason, JobBudget
from media_manifest import (qualify_manifest_references, ManifestFailure, ManifestReason,
                            MAX_MANIFEST_BYTES, MAX_SEGMENTS)
from media_security import NetworkPolicy, SecurityFailure, Reason, MAX_NESTED_DEPTH
from runtime_safety import FINGERPRINT_FILES
from tools.publish_space import MANAGED


def playlist(*references):
    return ("\n".join(["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:5",
                       "#EXT-X-MEDIA-SEQUENCE:0",
                       *(line for ref in references for line in ("#EXTINF:4.5,", ref)),
                       "#EXT-X-ENDLIST"]) + "\n").encode("ascii")


class ManifestTests(TestCase):
    def setUp(self):
        self.policy = NetworkPolicy(("https://media.example.com", "https://cdn.example.com",
                                     "http://media.example.com"))
        self.parent = self.policy.admit("https://media.example.com/path/list.m3u8?sig=fixture")

    def budget(self, **changes):
        values = dict(requests=0, input_bytes=0, decoded_bytes=0,
                      parser_units=MAX_MANIFEST_BYTES*2, attempts=10,
                      temp_bytes=0, concurrency=1, seconds=60)
        values.update(changes)
        return JobBudget(BudgetLimits(**values))

    def inspect(self, body, budget=None, parent=None):
        return qualify_manifest_references(self.policy, self.parent if parent is None else parent,
                                           body, budget=self.budget() if budget is None else budget)

    def test_relative_and_absolute_same_origin_no_network(self):
        data = playlist("a.ts", "/b.ts", "https://media.example.com/c.ts?token=fixture")
        job = self.budget()
        with patch("socket.socket") as dial, patch("socket.getaddrinfo") as resolve:
            result = self.inspect(data, budget=job)
            dial.assert_not_called()
            resolve.assert_not_called()
        self.assertEqual(tuple(t.url for t in result), (
            "https://media.example.com/path/a.ts", "https://media.example.com/b.ts",
            "https://media.example.com/c.ts?token=fixture"))
        self.assertTrue(all(t.nested_depth == 1 for t in result))
        self.assertNotIn("fixture", repr(result))
        self.assertEqual(job.snapshot()["used"]["parser_units"], len(data))
        self.assertEqual(job.snapshot()["active"], 0)

    def test_private_and_forbidden_references_rejected(self):
        for ref in ("https://127.0.0.1/a", "https://[::1]/a",
                    "https://169.254.169.254/a", "file:///tmp/fixture",
                    "https://user:pass@media.example.com/a",
                    "https://media.example.com/%0d%0a", "///evil.example.com/a"):
            with self.subTest(ref=ref):
                with self.assertRaises(SecurityFailure):
                    self.inspect(playlist(ref))

    def test_cross_origin_even_allowlisted_and_downgrade_denied(self):
        with self.assertRaises(ManifestFailure) as error:
            self.inspect(playlist("https://cdn.example.com/a.ts"))
        self.assertIs(error.exception.reason, ManifestReason.ORIGIN)
        with self.assertRaises(SecurityFailure) as error:
            self.inspect(playlist("http://media.example.com/a.ts"))
        self.assertIs(error.exception.reason, Reason.DOWNGRADE)

    def test_unknown_origin_denied(self):
        with self.assertRaises(SecurityFailure) as error:
            self.inspect(playlist("https://other.example.com/a"))
        self.assertIs(error.exception.reason, Reason.UNAUTHORIZED_ORIGIN)

    def test_hidden_uri_tags_and_unknown_tags_rejected(self):
        for tag in ('#EXT-X-KEY:METHOD=AES-128,URI="https://media.example.com/key"',
                    '#EXT-X-MAP:URI="init.mp4"', "#EXT-X-STREAM-INF:BANDWIDTH=123",
                    "#EXT-X-BYTERANGE:100@0", "#EXT-X-DISCONTINUITY", "#comment"):
            with self.subTest(tag=tag):
                data = playlist("a.ts").replace(b"#EXTINF:", tag.encode()+b"\n#EXTINF:")
                with self.assertRaises(ManifestFailure):
                    self.inspect(data)

    def test_incomplete_or_unpaired_manifest_rejected(self):
        for body in (playlist(), playlist("a.ts").replace(b"#EXT-X-ENDLIST\n", b""),
                     playlist("a.ts").replace(b"a.ts\n", b""),
                     playlist("a.ts").replace(b"#EXTINF:4.5,\n", b""),
                     playlist("a.ts").replace(b"#EXT-X-TARGETDURATION:5\n", b""),
                     playlist("a.ts").replace(b"#EXTM3U\n", b"#EXTM3U\n#EXTM3U\n")):
            with self.assertRaises(ManifestFailure):
                self.inspect(body)

    def test_control_and_size_limits(self):
        for body in (b"", b"x"*(MAX_MANIFEST_BYTES+1), playlist("a"*4097),
                     playlist("a.ts").replace(b"a.ts", b"a\x00.ts"),
                     playlist("a.ts").replace(b"a.ts", b"a\xff.ts")):
            with self.assertRaises(ManifestFailure):
                self.inspect(body)
        self.assertEqual(len(self.inspect(playlist("a.ts").replace(b"\n", b"\r\n"))), 1)

    def test_segment_cap(self):
        self.assertEqual(len(self.inspect(playlist(*("a.ts",)*MAX_SEGMENTS))), MAX_SEGMENTS)
        with self.assertRaises(ManifestFailure):
            self.inspect(playlist(*("a.ts",)*(MAX_SEGMENTS+1)))

    def test_nested_depth_cap(self):
        parent = self.parent
        for _ in range(MAX_NESTED_DEPTH):
            parent = self.policy.nested(parent, "child.m3u8")
        with self.assertRaises(SecurityFailure) as error:
            self.inspect(playlist("a.ts"), parent=parent)
        self.assertIs(error.exception.reason, Reason.NESTED_LIMIT)

    def test_budget_exhaustion_is_atomic_and_cancelled_before_parse(self):
        data = playlist("a.ts")
        job = self.budget(parser_units=len(data)-1)
        with self.assertRaises(BudgetFailure) as error:
            self.inspect(data, budget=job)
        self.assertIs(error.exception.reason, BudgetReason.LIMIT)
        self.assertEqual(job.snapshot()["used"]["attempts"], 0)
        self.assertEqual(job.snapshot()["active"], 0)
        job = self.budget()
        job.cancel()
        with self.assertRaises(BudgetFailure) as error:
            self.inspect(data, budget=job)
        self.assertIs(error.exception.reason, BudgetReason.CANCELLED)

    def test_shared_budget_and_failed_parse_no_refunds(self):
        data = playlist("a.ts")
        bad = playlist("a.ts", "file:///fixture")
        job = self.budget(attempts=2, parser_units=len(data)+len(bad))
        self.inspect(data, budget=job)
        with self.assertRaises(SecurityFailure):
            self.inspect(bad, budget=job)
        self.assertEqual(job.snapshot()["used"]["attempts"], 2)
        self.assertEqual(job.snapshot()["used"]["parser_units"], len(data)+len(bad))
        self.assertEqual(job.snapshot()["active"], 0)
        with self.assertRaises(BudgetFailure):
            self.inspect(data, budget=job)

    def test_manifest_registration(self):
        self.assertIn("media_manifest.py", FINGERPRINT_FILES)
        self.assertIn("media_manifest.py", MANAGED)
