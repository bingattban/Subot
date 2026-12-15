"""Offline primary discovery contracts; no real provider or model invocation."""
import hashlib
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from media_qualification import Adapter, QualificationFailure
from media_resolver import (
    DiscoveryRequest, DiscoveryResult, DiscoveryStatus, require_additive_dispatch, resolve_primary,
)
from runtime_safety import FINGERPRINT_FILES
from tools.publish_space import MANAGED
from video_duration import VideoDurationError


class PrimaryResolverTests(TestCase):
    def setUp(self):
        self.url = "https://media.example.com/watch?token=fixture-secret"
        self.request = DiscoveryRequest("fixture-job", self.url)
        self.info = {"extractor_key": "Generic", "id": "fixture-id",
                     "title": "Fixture", "duration": 60}
        self.loader = Mock(return_value=self.info)

    def resolve(self, request=None, **kwargs):
        return resolve_primary(self.request if request is None else request,
                               current_job_id="fixture-job", load_metadata=self.loader,
                               **kwargs)

    def require_dispatch(self, result, adapter):
        return require_additive_dispatch(result, adapter, current_request=result.request,
                                         current_job_id="fixture-job")

    def test_gate_reaches_qualification_only_for_current_explicit_empty(self):
        self.loader.return_value = None
        result = self.resolve()
        with patch("media_resolver.require_qualified_adapter",
                   side_effect=QualificationFailure()) as gate:
            with self.assertRaises(QualificationFailure):
                self.require_dispatch(result, Adapter.HTTPS_METADATA)
            gate.assert_called_once_with(Adapter.HTTPS_METADATA)

    def test_gate_rejects_cross_job_and_cross_url_before_qualification(self):
        self.loader.return_value = None
        result = self.resolve()
        other_job = DiscoveryRequest("other", self.url)
        other_url = DiscoveryRequest("fixture-job", "https://media.example.com/other")
        with patch("media_resolver.require_qualified_adapter") as gate:
            for request, job in ((other_job, "other"), (other_url, "fixture-job"),
                                 (self.request, "other"), (None, "fixture-job")):
                with self.subTest(job=job):
                    with self.assertRaises(QualificationFailure):
                        require_additive_dispatch(result, Adapter.HTTPS_METADATA,
                                                  current_request=request, current_job_id=job)
            gate.assert_not_called()

    def test_gate_rejects_cancelled_request_before_qualification(self):
        self.loader.return_value = None
        result = self.resolve()
        with patch("media_resolver.require_qualified_adapter") as gate:
            for cancelled in (lambda: True, None):
                with self.assertRaises(QualificationFailure):
                    require_additive_dispatch(result, Adapter.HTTPS_METADATA,
                                              current_request=self.request,
                                              current_job_id="fixture-job", cancelled=cancelled)
            gate.assert_not_called()

    def test_gate_never_considers_terminal_status_or_selected_empty(self):
        selected = DiscoveryRequest("fixture-job", self.url, "a" * 64)
        with patch("media_resolver.require_qualified_adapter") as gate:
            for status in DiscoveryStatus:
                if status in (DiscoveryStatus.PRIMARY, DiscoveryStatus.EMPTY):
                    continue
                with self.subTest(status=status):
                    with self.assertRaises(QualificationFailure):
                        self.require_dispatch(DiscoveryResult(self.request, status),
                                              Adapter.HTTPS_METADATA)
            with self.assertRaises(QualificationFailure):
                self.require_dispatch(DiscoveryResult(selected, DiscoveryStatus.EMPTY),
                                      Adapter.HTTPS_METADATA)
            gate.assert_not_called()

    def test_primary_result_and_private_diagnostics(self):
        result = self.resolve()
        self.assertIs(result.status, DiscoveryStatus.PRIMARY)
        self.assertEqual(result.candidate.seconds, 60)
        self.loader.assert_called_once_with(self.url, None)
        self.assertEqual(result.diagnostic_fields(), {"status": "primary", "source": "primary"})
        for text in (repr(result), repr(self.request), str(result.diagnostic_fields())):
            self.assertNotIn("fixture-secret", text)
            self.assertNotIn("fixture-job", text)
        with self.assertRaises(QualificationFailure):
            self.require_dispatch(result, Adapter.HTTPS_METADATA)

    def test_explicit_empty_still_cannot_dispatch_unqualified_adapter(self):
        self.loader.return_value = None
        result = self.resolve()
        self.assertIs(result.status, DiscoveryStatus.EMPTY)
        for adapter in Adapter:
            with self.assertRaises(QualificationFailure):
                self.require_dispatch(result, adapter)
        self.loader.assert_called_once()

    def test_refusal_is_terminal_even_if_cancelled_after_loader(self):
        for code in (401, 402, 403, 407, 429, 451):
            with self.subTest(code=code):
                self.loader.side_effect = HTTPError(self.url, code, "fixture", {}, None)
                cancelled = Mock(side_effect=[False, True])
                result = self.resolve(cancelled=cancelled)
                self.assertIs(result.status, DiscoveryStatus.REFUSED)
                self.assertNotIn("fixture-secret", repr(result))
                with self.assertRaises(QualificationFailure):
                    self.require_dispatch(result, Adapter.HTTPS_METADATA)

    def test_unsupported_and_ambiguous_failures_never_fallback(self):
        for detail, status in (("metadata_unsupported_extractor", DiscoveryStatus.UNSUPPORTED),
                               ("metadata_unavailable", DiscoveryStatus.FAILED),
                               ("metadata_tls", DiscoveryStatus.FAILED)):
            with self.subTest(detail=detail):
                self.loader.side_effect = RuntimeError("fixture-secret")
                with patch("media_resolver.metadata_failure_detail", return_value=detail):
                    result = self.resolve()
                self.assertIs(result.status, status)
                with self.assertRaises(QualificationFailure):
                    self.require_dispatch(result, Adapter.HTTPS_METADATA)

    def test_selected_identity_must_match_and_empty_is_blocked(self):
        identity = hashlib.sha256(("generic\0fixture-id\0" + self.url).encode()).hexdigest()
        selected = DiscoveryRequest("fixture-job", self.url, identity)
        self.assertIs(self.resolve(selected).status, DiscoveryStatus.PRIMARY)
        self.loader.assert_called_once_with(self.url, identity)
        self.loader.return_value = dict(self.info, id="changed")
        self.assertIs(self.resolve(selected).status, DiscoveryStatus.BLOCKED)
        self.loader.return_value = None
        self.assertIs(self.resolve(selected).status, DiscoveryStatus.BLOCKED)

    def test_duration_playlist_live_and_protected_media_remain_blocked(self):
        for fields in ({"duration": None}, {"duration": 18001}, {"_type": "playlist"},
                       {"is_live": True}, {"has_drm": True}, {"availability": "needs_auth"},
                       {"id": None}):
            with self.subTest(fields=fields):
                self.loader.return_value = dict(self.info, **fields)
                result = self.resolve()
                self.assertIs(result.status, DiscoveryStatus.BLOCKED)
                with self.assertRaises(QualificationFailure):
                    self.require_dispatch(result, Adapter.LOCAL_PCM)
        self.loader.side_effect = VideoDurationError("fixture-secret")
        self.assertIs(self.resolve().status, DiscoveryStatus.BLOCKED)

    def test_ambiguous_empty_shapes_are_not_explicit_empty(self):
        for info in ({}, [], False, "fixture"):
            self.loader.return_value = info
            self.assertIs(self.resolve().status, DiscoveryStatus.FAILED)

    def test_cancellation_before_and_after_primary(self):
        self.assertIs(self.resolve(cancelled=lambda: True).status, DiscoveryStatus.CANCELLED)
        self.loader.assert_not_called()
        cancelled = Mock(side_effect=[False, True])
        self.assertIs(self.resolve(cancelled=cancelled).status, DiscoveryStatus.CANCELLED)
        self.loader.assert_called_once()

    def test_invalid_context_rejected_before_loader(self):
        with self.assertRaisesRegex(ValueError, "^invalid_discovery_context$"):
            resolve_primary(self.request, current_job_id="other", load_metadata=self.loader)
        for job, url, identity in (
            ("../fixture", self.url, None), ("fixture", "http://127.0.0.1", None),
            ("fixture", self.url, "bad"), (None, self.url, None),
        ):
            with self.assertRaisesRegex(ValueError, "^invalid_discovery_request$"):
                DiscoveryRequest(job, url, identity)
        self.loader.assert_not_called()

    def test_manifest(self):
        self.assertIn("media_resolver.py", FINGERPRINT_FILES)
        self.assertIn("media_resolver.py", MANAGED)
