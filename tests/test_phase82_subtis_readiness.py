"""Local Subtis readiness and transport diagnostics; no network requests."""
import socket
import ssl
from unittest import TestCase
from unittest.mock import patch

from providers import ProviderError
from subtitle_download import safe_failure_detail
from subtitle_providers import (
    subtis_configured, subtis_configuration_state, _subtis_download,
)
from runtime_diagnostics import render_movie_search_configuration


class SubtisReadinessTests(TestCase):
    def test_readiness_reasons_preserve_enablement_policy(self):
        host = "a" * 20 + ".supabase.co"
        base = {"MOVIE_SEARCH_ENABLED":"1", "SUBTIS_ENABLED":"1",
                "SUBTIS_STORAGE_HOST":host}
        cases = (
            ({}, "movie_disabled"),
            (dict(base, MOVIE_SEARCH_ENABLED="0"), "movie_disabled"),
            (dict(base, SUBTIS_ENABLED="0"), "disabled"),
            (dict(base, WYZIE_ALL_SOURCES="1"), "duplicate_sources"),
            (dict(base, SUBTIS_STORAGE_HOST=""), "storage_unconfirmed"),
            (dict(base, SUBTIS_STORAGE_HOST="private.invalid"), "storage_unconfirmed"),
            (base, "configured"),
        )
        for env, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(subtis_configuration_state(env), expected)
                self.assertEqual(subtis_configured(env), expected == "configured")

    def test_diagnostics_explain_reason_without_storage_value(self):
        base = {"MOVIE_SEARCH_ENABLED":"1", "SUBTIS_ENABLED":"1",
                "SUBTIS_STORAGE_HOST":"private.invalid"}
        report = render_movie_search_configuration(base)
        self.assertIn("إعداد مضيف التخزين غير صالح أو غائب", report)
        self.assertNotIn("private.invalid", report)
        report = render_movie_search_configuration(dict(base, WYZIE_ALL_SOURCES="1"))
        self.assertIn("منع تكرار مصادر Wyzie", report)
        self.assertNotIn("private.invalid", report)

    @patch("subtitle_providers.http.client.HTTPSConnection")
    def test_transport_failure_codes_keep_original_request_count(self, connection):
        conn = connection.return_value
        for exc, expected in (
            (socket.gaierror("private dns"), "dns"),
            (TimeoutError("private timeout"), "timeout"),
            (ssl.SSLError("private tls"), "tls"),
            (OSError("private transport"), "transport"),
        ):
            with self.subTest(expected=expected):
                connection.reset_mock()
                conn.request.side_effect = exc
                with self.assertRaises(ProviderError) as caught:
                    _subtis_download("123", "a"*20+".supabase.co")
                self.assertEqual(safe_failure_detail(caught.exception), expected)
                self.assertNotIn("private", str(caught.exception))
                connection.assert_called_once()
                conn.request.assert_called_once()
                conn.close.assert_called_once()

    def test_identity_and_candidate_failures_have_fixed_codes(self):
        for message, code in (
            ("Subtis movie identity mismatch", "wrong_movie"),
            ("Invalid Subtis candidate", "candidate"),
            ("Invalid subtitle ID", "candidate"),
            ("Subtis candidate no longer verified", "candidate_changed"),
        ):
            self.assertEqual(safe_failure_detail(ProviderError(message)), code)
