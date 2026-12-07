import os
import shutil
import socket
import ssl
import subprocess
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from providers import ProviderError, ProviderAuthError, ProviderRateLimitError
from subtitle_providers import request_json

HOST = "www.podnapisi.net"
PATH = "/subtitles/search/advanced"
PARAMS = {"keywords": "Example", "year": 2010, "movie_type": "movie", "page": 1}
HEADERS = {"Accept": "application/json", "User-Agent": "Subot v1.0"}
ENV = {"SUBOT_CLOUDFLARE_ENABLED": "1",
       "SUBOT_CLOUDFLARE_URL": "https://subot.example.workers.dev/v1/relay",
       "SUBOT_CLOUDFLARE_TOKEN": "x" * 32}


class RelayRoutingTests(unittest.TestCase):
    def setUp(self):
        self.environment = patch.dict(os.environ, ENV, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.connection = patch("subtitle_providers.http.client.HTTPSConnection")
        self.conn = self.connection.start().return_value
        self.addCleanup(self.connection.stop)
        self.relay = patch("subtitle_providers.podnapisi_search")
        self.backup = self.relay.start()
        self.addCleanup(self.relay.stop)

    def request(self):
        return request_json(HOST, PATH, PARAMS, HEADERS)

    def test_direct_success(self):
        response = self.conn.getresponse.return_value
        response.status = 200
        response.read.return_value = b'{"data":[]}'
        self.assertEqual(self.request(), {"data": []})
        self.backup.assert_not_called()

    def test_recoverable_failures_only_one_fallback(self):
        for error in (socket.gaierror("private"), TimeoutError("private"), OSError("private")):
            self.backup.reset_mock()
            self.conn.request.side_effect = error
            self.backup.return_value = {"data": []}
            self.assertEqual(self.request(), {"data": []})
            self.backup.assert_called_once()
            self.assertEqual(self.backup.call_args.args[1], PARAMS)

    def test_disabled_or_other_provider_does_not_relay(self):
        self.conn.request.side_effect = socket.gaierror("private")
        with patch.dict(os.environ, {"SUBOT_CLOUDFLARE_ENABLED": "0"}):
            with self.assertRaisesRegex(ProviderError, "DNS failure"):
                self.request()
        with self.assertRaises(ProviderError):
            request_json("api.subdl.com", "/api/v1/subtitles", {}, {})
        self.backup.assert_not_called()

    def test_no_fallback_for_http_tls_json(self):
        response = self.conn.getresponse.return_value
        for status, error in ((400, ProviderError), (401, ProviderAuthError),
                              (403, ProviderAuthError), (429, ProviderRateLimitError),
                              (302, ProviderError), (500, ProviderError)):
            response.status = status
            with self.assertRaises(error):
                self.request()
        response.status = 200
        response.read.return_value = b'invalid'
        with self.assertRaises(ProviderError):
            self.request()
        self.conn.request.side_effect = ssl.SSLCertVerificationError("private")
        with self.assertRaises(ProviderError):
            self.request()
        self.backup.assert_not_called()

    def test_relay_failure_preserves_direct_error(self):
        from cloudflare_core import RelayFailure
        self.conn.request.side_effect = socket.gaierror("private")
        self.backup.side_effect = RelayFailure("quota")
        with self.assertRaisesRegex(ProviderError, "DNS failure"):
            self.request()
        self.backup.assert_called_once()


class WorkerContractTests(unittest.TestCase):
    def test_worker_node_contract(self):
        node = shutil.which("node")
        if not node and os.environ.get("GITHUB_ACTIONS") != "true":
            self.skipTest("Node.js not installed locally")
        self.assertIsNotNone(node, "Node.js required in CI")
        root = Path(__file__).resolve().parents[1]
        result = subprocess.run([node, "--test", str(root / "cloudflare" / "worker.test.mjs")],
                                capture_output=True, text=True, timeout=45, cwd=root)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
