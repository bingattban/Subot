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


if __name__ == "__main__":
    unittest.main()
