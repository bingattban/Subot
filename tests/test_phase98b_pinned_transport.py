"""Offline pinned transport fixtures: sockets and TLS are mocked, no live traffic."""
import socket
import ssl
from unittest import TestCase
from unittest.mock import Mock, patch

from media_security import NetworkPolicy, SecurityFailure, Reason
from media_transport import (fetch_public_metadata, TransportFailure, TransportReason,
                             MAX_HEADER_BYTES, MAX_BODY_BYTES)
from runtime_safety import FINGERPRINT_FILES
from tools.publish_space import MANAGED


def reply(status=200, headers=b"Content-Length: 3\r\n", body=b"abc"):
    return b"HTTP/1.1 " + str(status).encode() + b" Fixture\r\n" + headers + b"\r\n" + body


class TransportTests(TestCase):
    def setUp(self):
        self.scope = NetworkPolicy(("https://media.example.com", "https://cdn.example.com",
                                    "http://media.example.com"))
        self.target = self.scope.admit("https://media.example.com/path?sig=private-fixture")
        self.resolve = Mock(return_value=("8.8.8.8",))
        self.raw = Mock()
        self.raw.getpeername.return_value = ("8.8.8.8", 443)
        self.tls = Mock()
        self.tls.getpeername.return_value = ("8.8.8.8", 443)
        self.context = Mock(check_hostname=True, verify_mode=ssl.CERT_REQUIRED)
        self.context.wrap_socket.return_value = self.tls
        self.socket = self.start("media_transport.socket.socket", return_value=self.raw)
        self.ssl = self.start("media_transport.ssl.create_default_context", return_value=self.context)
        self.wire(reply())

    def start(self, target, **kwargs):
        p = patch(target, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def wire(self, data, chunk=8192):
        buffer = bytearray(data)
        def receive(size):
            n = min(size, chunk, len(buffer))
            value = bytes(buffer[:n])
            del buffer[:n]
            return value
        self.tls.recv.side_effect = receive

    def fetch(self, **kw):
        return fetch_public_metadata(self.scope, self.target, resolve=self.resolve, **kw)

    def refused(self, reason, **kw):
        with self.assertRaises((TransportFailure, SecurityFailure)) as caught:
            self.fetch(**kw)
        self.assertIs(caught.exception.reason, reason)
        self.assertEqual(str(caught.exception), reason.value)

    def test_pinned_https_sni_and_anonymous_headers(self):
        result = self.fetch()
        self.assertEqual(result.body, b"abc")
        self.socket.assert_called_once_with(socket.AF_INET, socket.SOCK_STREAM)
        self.raw.connect.assert_called_once_with(("8.8.8.8", 443))
        self.context.wrap_socket.assert_called_once_with(self.raw, server_hostname="media.example.com")
        self.resolve.assert_called_once()
        self.assertEqual(self.resolve.call_args.args[:2], ("media.example.com", 443))
        self.assertGreater(self.resolve.call_args.args[2], 0)
        request = self.tls.sendall.call_args.args[0]
        self.assertIn(b"GET /path?sig=private-fixture HTTP/1.1\r\n", request)
        self.assertIn(b"Host: media.example.com\r\n", request)
        self.assertIn(b"Accept-Encoding: identity", request)
        for header in (b"Authorization:", b"Cookie:", b"Referer:", b"Proxy-Authorization:"):
            self.assertNotIn(header, request)
        self.assertNotIn("private-fixture", repr(result))
        self.assertNotIn("abc", repr(result))
        self.raw.close.assert_called_once()
        self.tls.close.assert_called_once()

    def test_dns_mixed_answers_never_connect(self):
        self.resolve.return_value = ("8.8.8.8", "127.0.0.1")
        self.refused(Reason.UNSAFE_ADDRESS)
        self.socket.assert_not_called()

    def test_changed_peer_before_tls_and_http(self):
        self.raw.getpeername.return_value = ("1.1.1.1", 443)
        self.refused(Reason.PEER_MISMATCH)
        self.context.wrap_socket.assert_not_called()
        self.tls.sendall.assert_not_called()
        self.raw.close.assert_called_once()

    def test_peer_after_tls_must_still_match(self):
        self.tls.getpeername.return_value = ("1.1.1.1", 443)
        self.refused(Reason.PEER_MISMATCH)
        self.tls.sendall.assert_not_called()
        self.tls.close.assert_called_once()

    def test_tls_validation_failure_is_terminal(self):
        self.context.wrap_socket.side_effect = ssl.SSLCertVerificationError("private-fixture")
        self.refused(TransportReason.TLS)
        self.tls.sendall.assert_not_called()
        self.raw.close.assert_called_once()
        self.resolve.assert_called_once()

    def test_insecure_tls_context_refused(self):
        self.context.check_hostname = False
        self.refused(TransportReason.TLS)
        self.context.wrap_socket.assert_not_called()

    def test_source_refusals_never_retry_or_follow(self):
        for status in (401, 402, 403, 407, 429, 451):
            with self.subTest(status=status):
                self.resolve.reset_mock()
                self.wire(reply(status, b"Location: /other\r\n", b""))
                self.refused(Reason.SOURCE_REFUSED)
                self.resolve.assert_called_once()

    def test_malformed_refusal_envelope_is_still_terminal(self):
        self.wire(b"HTTP/1.1 403 Forbidden\r\ninvalid-header", chunk=2)
        self.refused(Reason.SOURCE_REFUSED)
        self.resolve.assert_called_once()
        self.tls.close.assert_called_once()

    def test_same_origin_redirect_success_and_fresh_peer(self):
        # A new TLS socket is opened for each hop; simulate each response
        # independently rather than assuming the first connection is reused.
        raw2 = Mock()
        raw2.getpeername.return_value = ("1.1.1.1", 443)
        tls2 = Mock()
        tls2.getpeername.return_value = ("1.1.1.1", 443)
        tls2.recv.return_value = reply()
        self.socket.side_effect = [self.raw, raw2]
        self.context.wrap_socket.side_effect = [self.tls, tls2]
        self.resolve.side_effect = [("8.8.8.8",), ("1.1.1.1",)]
        self.wire(reply(302, b"Location: /next\r\n", b""))
        result = self.fetch()
        self.assertEqual(result.body, b"abc")
        self.assertEqual(result.target.url, "https://media.example.com/next")
        raw2.connect.assert_called_once_with(("1.1.1.1", 443))
        self.assertIn(b"GET /next HTTP/1.1", tls2.sendall.call_args.args[0])
        self.assertNotIn(b"private-fixture", tls2.sendall.call_args.args[0])
        self.assertEqual(self.resolve.call_count, 2)
        tls2.close.assert_called_once()
        raw2.close.assert_called_once()

    def test_cross_origin_redirect_refused_without_second_request(self):
        self.wire(reply(302, b"Location: https://cdn.example.com/x\r\n", b""))
        self.refused(TransportReason.CROSS_ORIGIN)
        self.resolve.assert_called_once()
        self.tls.sendall.assert_called_once()

    def test_same_origin_redirect_rechecks_dns(self):
        self.wire(reply(302, b"Location: /other\r\n", b""))
        self.resolve.side_effect = [("8.8.8.8",), ("127.0.0.1",)]
        self.refused(Reason.UNSAFE_ADDRESS)
        self.assertEqual(self.resolve.call_count, 2)
        self.socket.assert_called_once()

    def test_size_framing_and_encoding_fail_closed(self):
        for headers, body, reason in (
            (b"Content-Length: 10\r\n", b"", TransportReason.SIZE),
            (b"Content-Length: 3\r\nContent-Encoding: gzip\r\n", b"abc", TransportReason.PROTOCOL),
            (b"Content-Length: 3\r\nTransfer-Encoding: chunked\r\n", b"abc", TransportReason.PROTOCOL),
            (b"Content-Length: 3\r\nContent-Length: 3\r\n", b"abc", TransportReason.PROTOCOL),
            (b"", b"abc", TransportReason.PROTOCOL),
            (b"Content-Length: 3\r\n", b"ab", TransportReason.PROTOCOL),
            (b"Content-Length: 3\r\n", b"abcd", TransportReason.PROTOCOL),
        ):
            with self.subTest(headers=headers, body=body):
                self.wire(reply(headers=headers, body=body))
                self.refused(reason, limit=3)

    def test_header_bound_and_split_reads(self):
        self.wire(reply(headers=b"X-Test: " + b"x"*MAX_HEADER_BYTES + b"\r\n"))
        self.refused(TransportReason.SIZE)
        self.wire(reply(), chunk=1)
        self.assertEqual(self.fetch().body, b"abc")

    def test_timeout_cancel_and_cleanup(self):
        self.refused(TransportReason.CANCELLED, cancelled=lambda: True)
        self.socket.assert_not_called()
        self.tls.recv.side_effect = TimeoutError("private-fixture")
        self.refused(TransportReason.DEADLINE)
        self.tls.close.assert_called_once()
        self.raw.close.assert_called_once()

    def test_absolute_deadline_checked_after_each_read(self):
        clock = [100.0]
        self.start("media_transport.monotonic", side_effect=lambda: clock[0])
        def receive(_):
            clock[0] += 31
            return reply()
        self.tls.recv.side_effect = receive
        self.refused(TransportReason.DEADLINE)
        self.tls.close.assert_called_once()

    def test_http_and_invalid_budget_denied_before_connect(self):
        self.target = self.scope.admit("http://media.example.com/")
        self.refused(TransportReason.INVALID_INPUT)
        self.target = self.scope.admit("https://media.example.com/")
        self.refused(TransportReason.INVALID_INPUT, limit=MAX_BODY_BYTES+1)
        self.refused(TransportReason.INVALID_INPUT, timeout=31)
        self.socket.assert_not_called()

    def test_manifest(self):
        self.assertIn("media_transport.py", MANAGED)
        self.assertIn("media_transport.py", FINGERPRINT_FILES)
