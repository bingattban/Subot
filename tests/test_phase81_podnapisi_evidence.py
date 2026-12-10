"""Podnapisi direct transport outcome evidence, without live requests."""
from unittest import TestCase
from unittest.mock import patch, Mock

from runtime_safety import RuntimeEvents
from providers import ProviderError, ProviderAuthError
from subtitle_providers import request_json, _RecoverableMetadataTransport

HOST = "www.podnapisi.net"
PATH = "/subtitles/search/advanced"


class PodnapisiDirectEvidenceTests(TestCase):
    def setUp(self):
        self.events = RuntimeEvents()
        for target, obj in (
            ("subtitle_providers.runtime_events", self.events),
            ("subtitle_providers._request_json", Mock()),
            ("subtitle_providers.RelaySettings", Mock()),
        ):
            patcher = patch(target, obj)
            patcher.start()
            self.addCleanup(patcher.stop)
            if target.endswith("_request_json"):
                self.direct = obj
            elif target.endswith("RelaySettings"):
                self.settings = obj
        self.settings.from_env.return_value.usable.return_value = False
        self.settings.from_env.return_value.state = "disabled"

    def call(self):
        return request_json(HOST, PATH, {"keywords":"private film"}, {})

    def test_direct_success_does_not_imply_validated_movie(self):
        data = {"data":[]}
        self.direct.return_value = data
        self.assertIs(self.call(), data)
        self.assertIn("podnapisi | direct_search | ok", self.events.report())
        self.assertNotIn("private film", self.events.report())
        self.settings.from_env.assert_not_called()

    def test_recoverable_failures_record_direct_outcome_even_when_disabled(self):
        for code in ("dns", "timeout", "transport"):
            failure = _RecoverableMetadataTransport("private error", code)
            self.direct.side_effect = failure
            with self.assertRaises(_RecoverableMetadataTransport) as caught:
                self.call()
            self.assertIs(caught.exception, failure)
            self.assertIn("direct_search | failed | "+code, self.events.report())
        self.assertEqual(self.events.report().count("relay | blocked | relay_disabled"),3)
        self.assertNotIn("private error", self.events.report())

    def test_auth_and_tls_failures_do_not_change_existing_policy(self):
        for error in (ProviderAuthError("Provider authorization failed", http_status=403),
                      ProviderError("Provider TLS failure")):
            self.direct.side_effect = error
            with self.assertRaises(ProviderError) as caught:
                self.call()
            self.assertIs(caught.exception, error)
        report = self.events.report()
        self.assertIn("direct_search | failed", report)
        self.assertIn("HTTP 403", report)
        self.assertIn("direct_search | failed | tls", report)
        self.settings.from_env.assert_not_called()

    def test_other_provider_is_not_reported_as_podnapisi(self):
        self.direct.return_value = []
        self.assertEqual(request_json("sub.wyzie.io","/search",{},{}),[])
        self.direct.side_effect = ProviderError("private failure")
        with self.assertRaises(ProviderError):
            request_json("sub.wyzie.io","/search",{}, {})
        self.assertNotIn("direct_search", self.events.report())
        self.settings.from_env.assert_not_called()
