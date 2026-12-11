import json
import socket
import ssl
import unittest
from unittest.mock import Mock, patch

from cloudflare_core import RelaySettings, RelayFailure, direct_first, podnapisi_search
from video_duration import MAX_VIDEO_SECONDS, VideoDurationError, require_video_info


ENV = {"SUBOT_CLOUDFLARE_ENABLED": "1",
       "SUBOT_CLOUDFLARE_URL": "https://subot.example.workers.dev/v1/relay",
       "SUBOT_CLOUDFLARE_TOKEN": "x" * 32}
PARAMS = {"keywords": "Example", "year": 2010, "movie_type": "movie", "page": 1}


class CloudflareCoreTests(unittest.TestCase):
    def test_disabled_by_default_and_invalid_settings_fail_closed(self):
        self.assertEqual(RelaySettings.from_env({}).state, "disabled")
        for overrides in ({"SUBOT_CLOUDFLARE_URL": "http://localhost/v1/relay"},
                          {"SUBOT_CLOUDFLARE_URL": ENV["SUBOT_CLOUDFLARE_URL"] + "?secret=1"},
                          {"SUBOT_CLOUDFLARE_URL": "https://subot.example.workers.dev.evil.test/v1/relay"},
                          {"SUBOT_CLOUDFLARE_TOKEN": "bad\nheader"},
                          {"SUBOT_CLOUDFLARE_TIMEOUT": "0"},
                          {"SUBOT_CLOUDFLARE_MAX_BYTES": "999999999"}):
            with self.subTest(overrides=overrides):
                self.assertEqual(RelaySettings.from_env(dict(ENV, **overrides)).state, "invalid")
        self.assertEqual(RelaySettings.from_env(ENV).state, "configured")

    def test_secret_and_endpoint_not_in_repr(self):
        settings = RelaySettings.from_env(ENV)
        self.assertNotIn(ENV["SUBOT_CLOUDFLARE_TOKEN"], repr(settings))
        self.assertNotIn("workers.dev", repr(settings))

    def test_direct_success_and_disabled_never_contact_relay(self):
        relay = Mock()
        self.assertEqual(direct_first(RelaySettings.from_env(ENV), lambda: {"ok": 1}, relay), {"ok": 1})
        direct = Mock(side_effect=RelayFailure("dns"))
        with self.assertRaises(RelayFailure):
            direct_first(RelaySettings.from_env({}), direct, relay)
        relay.assert_not_called()

    def test_only_recoverable_transport_can_fallback_once(self):
        settings = RelaySettings.from_env(ENV)
        for code in ("dns", "timeout", "transport"):
            relay = Mock(return_value={"data": []})
            direct = Mock(side_effect=RelayFailure(code))
            self.assertEqual(direct_first(settings, direct, relay), {"data": []})
            direct.assert_called_once_with()
            relay.assert_called_once_with()
        for code in ("tls", "http", "auth", "quota", "redirect", "invalid_json", "size", "invalid_request"):
            relay = Mock()
            with self.assertRaises(RelayFailure):
                direct_first(settings, Mock(side_effect=RelayFailure(code)), relay)
            relay.assert_not_called()

    def test_relay_failure_preserves_original_safe_reason(self):
        with self.assertRaises(RelayFailure) as ctx:
            direct_first(RelaySettings.from_env(ENV), Mock(side_effect=RelayFailure("dns")),
                         Mock(side_effect=RelayFailure("auth")))
        self.assertEqual(ctx.exception.code, "dns")

    def test_safe_http_status_diagnostic(self):
        self.assertEqual(RelayFailure("http",502).detail,"http HTTP 502")
        self.assertEqual(str(RelayFailure("http",502)),"http")
        for value in (True,600,99,"private",None):
            self.assertEqual(RelayFailure("http",value).detail,"http")
        self.assertEqual(RelayFailure("private",403).detail,"invalid_request HTTP 403")

    @patch("cloudflare_core.http.client.HTTPSConnection")
    def test_worker_error_envelope_classifies_without_exposing_body(self, connection):
        response = connection.return_value.getresponse.return_value
        response.status = 502
        response.getheader.side_effect = lambda name: {
            "Content-Type": "application/json", "Cache-Control": "no-store"
        }.get(name)
        for body, expected in (
            (b'{"error":"transport"}', "worker_transport HTTP 502"),
            (b'{"error":"response"}', "worker_response HTTP 502"),
            (b'{"error":"upstream"}', "worker_upstream HTTP 502"),
            (b'{"error":"upstream_redirect"}', "worker_upstream_redirect HTTP 502"),
            (b'{"error":"upstream_server"}', "worker_upstream_server HTTP 502"),
            (b'{"error":"upstream_other"}', "worker_upstream_other HTTP 502"),
            (b'{"error":"schema"}', "worker_schema HTTP 502"),
            (b'{"error":"size"}', "worker_size HTTP 502"),
            (b'{"error":"private credential"}', None),
            (b'{"error":"auth"}', None),
            (b'{"error":"transport","secret":"private"}', None),
            (b'x' * 1025, None),
            (b'not json', None),
        ):
            response.read.reset_mock()
            response.read.return_value = body
            with self.assertRaises(RelayFailure) as ctx:
                podnapisi_search(RelaySettings.from_env(ENV), PARAMS)
            self.assertEqual(ctx.exception.detail, "http HTTP 502")
            self.assertEqual(ctx.exception.worker_detail, expected)
            self.assertNotIn("private", str(ctx.exception))
            response.read.assert_called_once_with(1025)

    @patch("cloudflare_core.http.client.HTTPSConnection")
    def test_untrusted_error_response_keeps_status_and_never_retries(self, connection):
        conn = connection.return_value
        response = conn.getresponse.return_value
        response.status = 502
        for headers in (
            {"Content-Type":"text/html","Cache-Control":"no-store"},
            {"Content-Type":"application/json","Cache-Control":"public"},
            {"Content-Type":"application/json","Cache-Control":"no-store","Content-Length":"9999"},
        ):
            response.getheader.side_effect = headers.get
            response.read.reset_mock()
            conn.request.reset_mock()
            with self.assertRaises(RelayFailure) as ctx:
                podnapisi_search(RelaySettings.from_env(ENV), PARAMS)
            self.assertEqual(ctx.exception.detail, "http HTTP 502")
            self.assertIsNone(ctx.exception.worker_detail)
            response.read.assert_not_called()
            conn.request.assert_called_once()
        response.getheader.side_effect = {"Content-Type":"application/json","Cache-Control":"no-store"}.get
        response.read.side_effect = TimeoutError("private")
        with self.assertRaises(RelayFailure) as ctx:
            podnapisi_search(RelaySettings.from_env(ENV), PARAMS)
        self.assertEqual(ctx.exception.detail, "http HTTP 502")
        self.assertIsNone(ctx.exception.worker_detail)

    @patch("cloudflare_core.http.client.HTTPSConnection")
    def test_fixed_authenticated_endpoint_and_bounded_read(self, connection):
        conn = connection.return_value
        response = conn.getresponse.return_value
        response.status = 200
        response.read.return_value = b'{"data":[]}'
        settings = RelaySettings.from_env(ENV)
        self.assertEqual(podnapisi_search(settings, PARAMS), {"data": []})
        self.assertEqual(connection.call_args.args, ("subot.example.workers.dev",))
        method, path = conn.request.call_args.args
        self.assertEqual((method, path), ("POST", "/v1/relay"))
        kwargs = conn.request.call_args.kwargs
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer " + ENV["SUBOT_CLOUDFLARE_TOKEN"])
        self.assertEqual(json.loads(kwargs["body"]), {"operation": "podnapisi_search", "params": PARAMS})
        response.read.assert_called_once_with(settings.max_bytes + 1)
        conn.close.assert_called_once()

    @patch("cloudflare_core.http.client.HTTPSConnection")
    def test_no_arbitrary_targets_or_disabled_network(self, connection):
        for params in (dict(PARAMS, url="https://other.test"), dict(PARAMS, page=True),
                       dict(PARAMS, language="xx"), dict(PARAMS, movie_type="series")):
            with self.assertRaises(RelayFailure):
                podnapisi_search(RelaySettings.from_env(ENV), params)
        with self.assertRaises(RelayFailure):
            podnapisi_search(RelaySettings.from_env({}), PARAMS)
        connection.assert_not_called()

    @patch("cloudflare_core.http.client.HTTPSConnection")
    def test_no_redirect_or_auth_quota_retry_and_no_secret_errors(self, connection):
        conn = connection.return_value
        response = conn.getresponse.return_value
        settings = RelaySettings.from_env(ENV)
        for status, code in ((301, "redirect"), (400, "http"), (401, "auth"),
                             (403, "auth"), (429, "quota")):
            response.status = status
            with self.assertRaises(RelayFailure) as ctx:
                podnapisi_search(settings, PARAMS)
            self.assertEqual(ctx.exception.code, code)
            self.assertEqual(ctx.exception.http_status, status)
            self.assertEqual(ctx.exception.detail, f"{code} HTTP {status}")
        response.read.assert_not_called()
        response.status = 200
        for data, code in ((b"x" * (settings.max_bytes + 1), "size"),
                           (b"bad json", "invalid_json"), (b"[]", "invalid_json")):
            response.read.return_value = data
            with self.assertRaises(RelayFailure) as ctx:
                podnapisi_search(settings, PARAMS)
            self.assertEqual(ctx.exception.code, code)
        for exc, code in ((socket.gaierror("private"), "dns"), (TimeoutError("private"), "timeout"),
                          (ssl.SSLError("private"), "tls"), (OSError("private"), "transport")):
            conn.request.side_effect = exc
            with self.assertRaises(RelayFailure) as ctx:
                podnapisi_search(settings, PARAMS)
            self.assertEqual(ctx.exception.code, code)
            self.assertNotIn("private", str(ctx.exception))


class ExistingDurationContractTests(unittest.TestCase):
    def test_automatic_boundaries_unchanged(self):
        for duration in (1, MAX_VIDEO_SECONDS - 1, MAX_VIDEO_SECONDS):
            self.assertEqual(require_video_info({"duration": duration}), duration)
        for duration, reason in ((MAX_VIDEO_SECONDS + 1, "duration_over_limit"),
                                 (None, "duration_unknown"), (float("nan"), "duration_unknown")):
            with self.assertRaises(VideoDurationError) as ctx:
                require_video_info({"duration": duration})
            self.assertEqual(ctx.exception.reason, reason)

    def test_playlist_live_not_treated_as_manual_candidates(self):
        for info, reason in (({"entries": [], "duration": 20}, "duration_playlist"),
                             ({"is_live": True, "duration": 20}, "duration_live")):
            with self.assertRaises(VideoDurationError) as ctx:
                require_video_info(info)
            self.assertEqual(ctx.exception.reason, reason)



class CloudflarePrivacyIntegrationTests(unittest.TestCase):
    def test_runtime_log_and_archive_redact_relay_credentials(self):
        import logging
        import os
        from runtime_safety import SecretFormatter, ArchiveFormatter

        with patch.dict(os.environ, ENV, clear=True):
            record = logging.LogRecord("subot.test", logging.WARNING, "", 0,
                                       "Relay %s token %s", (ENV["SUBOT_CLOUDFLARE_URL"],
                                       ENV["SUBOT_CLOUDFLARE_TOKEN"]), None)
            for formatter in (SecretFormatter(), ArchiveFormatter()):
                result = formatter.format(record)
                self.assertNotIn(ENV["SUBOT_CLOUDFLARE_TOKEN"], result)
                self.assertNotIn(ENV["SUBOT_CLOUDFLARE_URL"], result)
                self.assertIn("[REDACTED]", result)

    def test_diagnostics_reports_configuration_without_network_or_secrets(self):
        import os
        from types import SimpleNamespace
        from runtime_diagnostics import render_diagnostics

        service = SimpleNamespace(
            corpus_setup=SimpleNamespace(status=lambda: {}),
            opus_status=lambda: {}, nllb_status=lambda: {},
            resume_store=SimpleNamespace(path=None),
        )
        with patch("runtime_diagnostics.source_fingerprint", return_value="fixture"), \
             patch("cloudflare_core.http.client.HTTPSConnection") as network:
            for env, expected in (({}, "غير مفعّل"),
                                  ({"SUBOT_CLOUDFLARE_ENABLED": "1"}, "إعداد غير صالح"),
                                  (ENV, "مهيأ محلياً فقط")):
                with patch.dict(os.environ, env, clear=True):
                    output = render_diagnostics(service, [])
                self.assertIn("Cloudflare: " + expected, output)
                self.assertNotIn(ENV["SUBOT_CLOUDFLARE_TOKEN"], output)
                self.assertNotIn(ENV["SUBOT_CLOUDFLARE_URL"], output)
            network.assert_not_called()

    def test_public_source_manifest_covers_relay_and_preserves_private_files(self):
        from runtime_safety import FINGERPRINT_FILES
        from tools.publish_space import MANAGED, PRIVATE

        self.assertEqual(FINGERPRINT_FILES.count("cloudflare_core.py"), 1)
        self.assertEqual(MANAGED.count("cloudflare_core.py"), 1)
        self.assertEqual(len(MANAGED), len(set(MANAGED)))
        self.assertFalse(set(PRIVATE) & set(MANAGED))
        self.assertFalse(set(PRIVATE) & set(FINGERPRINT_FILES))


class RelayRuntimeDiagnosticTests(unittest.TestCase):
    def test_failed_relay_retains_dns_and_reports_safe_status(self):
        from subtitle_providers import PodnapisiProvider, _RecoverableMetadataTransport
        from providers import ProviderRegistry, MovieIdentity
        from runtime_safety import RuntimeEvents
        events = RuntimeEvents()
        with patch.dict("os.environ", ENV, clear=True), \
             patch("subtitle_providers._request_json", side_effect=_RecoverableMetadataTransport("Provider DNS failure","dns")), \
             patch("subtitle_providers.podnapisi_search", side_effect=RelayFailure("http",502,"transport")) as relay, \
             patch("subtitle_providers.runtime_events",events):
            result = ProviderRegistry([PodnapisiProvider(enabled=True)]).search(
                MovieIdentity("Example",2010,1,"tt1234567"))
        relay.assert_called_once()
        self.assertEqual(dict(result.details)["podnapisi"],"dns | relay: http HTTP 502 | worker_transport HTTP 502")
        self.assertIn("podnapisi | relay | failed | http HTTP 502",events.report())
        self.assertIn("podnapisi | relay_worker | failed | worker_transport HTTP 502",events.report())
        self.assertNotIn(ENV["SUBOT_CLOUDFLARE_TOKEN"],events.report())

    def test_upstream_categories_survive_registry_and_report(self):
        from subtitle_providers import PodnapisiProvider, _RecoverableMetadataTransport
        from providers import ProviderRegistry, MovieIdentity
        from runtime_safety import RuntimeEvents
        for code in ("upstream_redirect", "upstream_server", "upstream_other"):
            with self.subTest(code=code):
                events = RuntimeEvents()
                with patch.dict("os.environ", ENV, clear=True), \
                     patch("subtitle_providers._request_json", side_effect=_RecoverableMetadataTransport("Provider DNS failure","dns")), \
                     patch("subtitle_providers.podnapisi_search", side_effect=RelayFailure("http",502,code)) as relay, \
                     patch("subtitle_providers.runtime_events",events):
                    result = ProviderRegistry([PodnapisiProvider(enabled=True)]).search(
                        MovieIdentity("Example",2010,1,"tt1234567"))
                relay.assert_called_once()
                self.assertEqual(dict(result.details)["podnapisi"],
                                 f"dns | relay: http HTTP 502 | worker_{code} HTTP 502")
                self.assertIn(f"podnapisi | relay_worker | failed | worker_{code} HTTP 502",
                              events.report())
                self.assertNotIn(ENV["SUBOT_CLOUDFLARE_TOKEN"], events.report())
                self.assertIsNone(RelayFailure("auth",403,code).worker_detail)

    def test_disabled_and_successful_fallback_report_separately(self):
        from subtitle_providers import request_json, _RecoverableMetadataTransport
        from runtime_safety import RuntimeEvents
        events = RuntimeEvents()
        with patch("subtitle_providers._request_json",side_effect=_RecoverableMetadataTransport("Provider DNS failure","dns")), \
             patch("subtitle_providers.podnapisi_search",return_value={"data":[]}) as relay, \
             patch("subtitle_providers.runtime_events",events):
            with patch.dict("os.environ",{},clear=True):
                with self.assertRaises(_RecoverableMetadataTransport):
                    request_json("www.podnapisi.net","/subtitles/search/advanced",PARAMS,{})
                relay.assert_not_called()
            with patch.dict("os.environ",ENV,clear=True):
                self.assertEqual(request_json("www.podnapisi.net","/subtitles/search/advanced",PARAMS,{}),{"data":[]})
        self.assertIn("podnapisi | relay | blocked | relay_disabled",events.report())
        self.assertIn("podnapisi | relay | ok",events.report())


if __name__ == "__main__":
    unittest.main()
