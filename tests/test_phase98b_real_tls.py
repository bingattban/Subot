"""Real TLS over an isolated socketpair; public IP/connection routing is mocked.

No DNS, TCP dial, external target, production trust-store change or persisted key.
Only the client TLS handshake and HTTP exchange are real in this fixture.
"""
import socket
import ssl
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from media_budget import BudgetLimits, JobBudget
from media_security import NetworkPolicy, Reason, SecurityFailure
from media_transport import fetch_public_metadata, TransportFailure, TransportReason


_HOST = "media.example.com"
_ADDRESS = "8.8.8.8"  # Synthetic policy pin; never contacted.
_OK = b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\n\r\nabc"


class FixtureWire:
    """Delegate bytes/timeouts to real local socket, synthesize only peer."""
    def __init__(self, sock):
        self.sock = sock
        self.connect = Mock()

    def settimeout(self, seconds):
        self.sock.settimeout(seconds)

    def getpeername(self):
        return (_ADDRESS, 443)

    def sendall(self, data):
        return self.sock.sendall(data)

    def recv(self, size):
        return self.sock.recv(size)

    def close(self):
        self.sock.close()


class RealTLSFixtures(TestCase):
    @classmethod
    def setUpClass(cls):
        temp = TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        root = Path(temp.name)
        # Ephemeral fixture cert and key; never commit either or import a
        # production CA. Fail rather than silently skip if OpenSSL is missing.
        subprocess.run([
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-days", "1", "-subj", "/CN=media.example.com",
            "-addext", "subjectAltName=DNS:media.example.com",
            "-addext", "basicConstraints=critical,CA:TRUE",
            "-keyout", "fixture.key", "-out", "fixture.crt",
        ], cwd=root, check=True, timeout=15, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.cert = str(root / "fixture.crt")
        cls.key = str(root / "fixture.key")

    def exchange(self, host=_HOST, *, trust=True, reply=_OK, failure=None):
        client = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        if trust:
            client.load_verify_locations(cafile=self.cert)
        server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server.load_cert_chain(self.cert, self.key)
        names, requests, errors = [], [], []
        server.set_servername_callback(lambda sock, name, context: names.append(name))
        left, right = socket.socketpair()
        raw = FixtureWire(left)

        def serve():
            try:
                with right:
                    right.settimeout(4)
                    with server.wrap_socket(right, server_side=True) as tls:
                        data = bytearray()
                        while b"\r\n\r\n" not in data and len(data) < 4096:
                            chunk = tls.recv(4096 - len(data))
                            if not chunk:
                                break
                            data.extend(chunk)
                        if data:
                            requests.append(bytes(data))
                            tls.sendall(reply)
            except (ssl.SSLError, OSError) as exc:
                errors.append(type(exc).__name__)

        thread = Thread(target=serve, daemon=True)
        thread.start()
        socket_factory = Mock(return_value=raw)
        # Keep actual socket module intact: replace only transport's binding.
        transport_socket = SimpleNamespace(AF_INET=socket.AF_INET,
                                           AF_INET6=socket.AF_INET6,
                                           SOCK_STREAM=socket.SOCK_STREAM,
                                           socket=socket_factory)
        def wrap(wire, *, server_hostname):
            self.assertIs(wire, raw)
            return FixtureWire(client.wrap_socket(wire.sock,
                                                   server_hostname=server_hostname))
        context = SimpleNamespace(check_hostname=client.check_hostname,
                                  verify_mode=client.verify_mode, wrap_socket=wrap)
        policy = NetworkPolicy(("https://" + host,))
        target = policy.admit("https://" + host + "/fixture")
        resolver = Mock(return_value=(_ADDRESS,))
        budget = JobBudget(BudgetLimits(requests=1, input_bytes=32768,
                                       decoded_bytes=64, parser_units=0,
                                       attempts=1, temp_bytes=0,
                                       concurrency=1, seconds=5))
        try:
            with patch("media_transport.socket", transport_socket):
                with patch("media_transport.ssl.create_default_context",
                           return_value=context):
                    if failure is None:
                        result = fetch_public_metadata(policy, target, resolve=resolver,
                                                       budget=budget, timeout=4)
                        self.assertEqual(result.body, b"abc")
                    else:
                        error_type, reason = failure
                        with self.assertRaises(error_type) as caught:
                            fetch_public_metadata(policy, target, resolve=resolver,
                                                  budget=budget, timeout=4)
                        self.assertIs(caught.exception.reason, reason)
                        self.assertEqual(str(caught.exception), reason.value)
        finally:
            raw.close()
            thread.join(5)
            right.close()
        self.assertFalse(thread.is_alive(), "fixture TLS peer did not terminate")
        socket_factory.assert_called_once_with(socket.AF_INET, socket.SOCK_STREAM)
        raw.connect.assert_called_once_with((_ADDRESS, 443))
        resolver.assert_called_once()
        self.assertEqual(names, [host])
        self.assertEqual(budget.snapshot()["active"], 0)
        return requests, errors

    def test_trusted_certificate_real_handshake_and_http(self):
        requests, errors = self.exchange()
        self.assertEqual(errors, [])
        self.assertEqual(len(requests), 1)
        self.assertIn(b"GET /fixture HTTP/1.1\r\n", requests[0])
        self.assertIn(b"Host: media.example.com\r\n", requests[0])
        self.assertNotIn(b"Authorization:", requests[0])

    def test_untrusted_certificate_sends_no_http(self):
        requests, errors = self.exchange(trust=False,
                                         failure=(TransportFailure, TransportReason.TLS))
        self.assertEqual(requests, [])
        self.assertTrue(errors)

    def test_hostname_mismatch_sends_no_http(self):
        requests, errors = self.exchange(host="other.example.com",
                                         failure=(TransportFailure, TransportReason.TLS))
        self.assertEqual(requests, [])
        self.assertTrue(errors)

    def test_real_tls_source_refusal_is_terminal(self):
        requests, errors = self.exchange(reply=b"HTTP/1.1 403 Forbidden\r\n\r\n",
                                         failure=(SecurityFailure, Reason.SOURCE_REFUSED))
        self.assertEqual(len(requests), 1)
        self.assertEqual(errors, [])
