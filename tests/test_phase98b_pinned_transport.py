"""Offline pinned transport fixtures: sockets and TLS are mocked, no live traffic."""
import socket
import ssl
from unittest import TestCase
from unittest.mock import Mock, patch

from media_security import NetworkPolicy, SecurityFailure, Reason
from media_budget import BudgetFailure, BudgetLimits, BudgetReason, JobBudget, Resource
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

    def budget(self, **changes):
        values = dict(requests=100, input_bytes=2**30, decoded_bytes=2**30,
                      parser_units=100000, attempts=100, temp_bytes=0,
                      concurrency=1, seconds=60)
        values.update(changes)
        return JobBudget(BudgetLimits(**values))

    def fetch(self, **kw):
        if "budget" not in kw:
            kw["budget"] = self.budget()
        return fetch_public_metadata(self.scope, self.target, resolve=self.resolve, **kw)

    def budget_refused(self, budget, reason, resource=None):
        with self.assertRaises(BudgetFailure) as caught:
            self.fetch(budget=budget)
        self.assertIs(caught.exception.reason, reason)
        self.assertIs(caught.exception.resource, resource)

    def test_budget_required_before_network(self):
        with self.assertRaises(TypeError):
            fetch_public_metadata(self.scope, self.target, resolve=self.resolve)
        self.refused(TransportReason.INVALID_INPUT, budget=None)
        self.socket.assert_not_called()

    def test_budget_attempt_cap_precedes_network(self):
        job = self.budget(attempts=0)
        self.budget_refused(job, BudgetReason.LIMIT, Resource.ATTEMPTS)
        self.resolve.assert_not_called()
        self.socket.assert_not_called()
        self.assertEqual(job.snapshot()["active"], 0)

    def test_budget_request_cap_blocks_redirect_before_dns(self):
        job = self.budget(requests=1)
        self.wire(reply(302, b"Location: /next\r\n", b""))
        self.budget_refused(job, BudgetReason.LIMIT, Resource.REQUESTS)
        self.resolve.assert_called_once()
        self.tls.sendall.assert_called_once()
        self.raw.close.assert_called_once()
        self.assertEqual(job.snapshot()["used"]["attempts"], 1)
        self.assertEqual(job.snapshot()["active"], 0)

    def test_budget_limits_input_before_read(self):
        job = self.budget(input_bytes=7)
        self.budget_refused(job, BudgetReason.LIMIT, Resource.INPUT_BYTES)
        self.tls.recv.assert_called_once_with(7)
        self.assertEqual(job.snapshot()["used"]["input_bytes"], 7)
        self.tls.close.assert_called_once()
        self.assertEqual(job.snapshot()["active"], 0)

    def test_budget_decoded_size_before_body_read(self):
        job = self.budget(decoded_bytes=2)
        self.wire(reply(), chunk=1)
        self.budget_refused(job, BudgetReason.LIMIT, Resource.DECODED_BYTES)
        self.assertEqual(job.snapshot()["used"]["decoded_bytes"], 0)
        self.tls.close.assert_called_once()

    def test_budget_shared_across_distinct_fetches(self):
        job = self.budget(requests=2, attempts=2, decoded_bytes=6)
        self.assertEqual(self.fetch(budget=job).body, b"abc")
        self.wire(reply())
        self.assertEqual(self.fetch(budget=job).body, b"abc")
        self.budget_refused(job, BudgetReason.LIMIT, Resource.ATTEMPTS)
        self.assertEqual(self.resolve.call_count, 2)
        state = job.snapshot()
        self.assertEqual(state["used"]["decoded_bytes"], 6)
        self.assertEqual(state["used"]["requests"], 2)
        self.assertEqual(state["active"], 0)

    def test_budget_refusal_remains_terminal(self):
        job = self.budget()
        self.wire(reply(403, b"", b""))
        self.refused(Reason.SOURCE_REFUSED, budget=job)
        self.assertEqual(job.snapshot()["used"]["requests"], 1)
        self.assertEqual(job.snapshot()["active"], 0)
        self.resolve.assert_called_once()

    def test_observed_refusal_survives_budget_cancel_during_header_read(self):
        job = self.budget()
        def receive(_):
            job.cancel()
            return reply(403, b"", b"")
        self.tls.recv.side_effect = receive
        self.refused(Reason.SOURCE_REFUSED, budget=job)
        self.tls.recv.assert_called_once()
        self.resolve.assert_called_once()
        self.raw.close.assert_called_once()
        self.tls.close.assert_called_once()
        self.assertEqual(job.snapshot()["active"], 0)

    def test_observed_refusal_survives_deadline_after_header_read(self):
        clock = [100.0]
        self.start("media_transport.monotonic", side_effect=lambda: clock[0])
        def receive(_):
            clock[0] += 31
            return reply(429, b"", b"")
        self.tls.recv.side_effect = receive
        self.refused(Reason.SOURCE_REFUSED)
        self.tls.recv.assert_called_once()
        self.resolve.assert_called_once()
        self.tls.close.assert_called_once()

    def test_split_refusal_status_completed_on_cancelled_read(self):
        job = self.budget()
        chunks = iter((b"HTTP/1.1 403 For", b"bidden\r\n"))
        def receive(_):
            chunk = next(chunks)
            if chunk.endswith(b"\r\n"):
                job.cancel()
            return chunk
        self.tls.recv.side_effect = receive
        self.refused(Reason.SOURCE_REFUSED, budget=job)
        self.assertEqual(self.tls.recv.call_count, 2)
        self.resolve.assert_called_once()
        self.tls.close.assert_called_once()
        self.assertEqual(job.snapshot()["active"], 0)

    def test_incomplete_refusal_status_cannot_override_cancellation(self):
        job = self.budget()
        def receive(_):
            job.cancel()
            return b"HTTP/1.1 403"
        self.tls.recv.side_effect = receive
        self.budget_refused(job, BudgetReason.CANCELLED)
        self.tls.recv.assert_called_once()
        self.resolve.assert_called_once()
        self.tls.close.assert_called_once()
        self.assertEqual(job.snapshot()["active"], 0)

    def test_observed_refusal_survives_external_cancel_callback(self):
        stopped = [False]
        def receive(_):
            stopped[0] = True
            return reply(451, b"", b"")
        self.tls.recv.side_effect = receive
        self.refused(Reason.SOURCE_REFUSED, cancelled=lambda: stopped[0])
        self.tls.recv.assert_called_once()
        self.resolve.assert_called_once()
        self.tls.close.assert_called_once()

    def test_budget_cancel_during_read_releases_sockets(self):
        job = self.budget()
        def receive(_):
            job.cancel()
            return reply()
        self.tls.recv.side_effect = receive
        self.budget_refused(job, BudgetReason.CANCELLED)
        self.raw.close.assert_called_once()
        self.tls.close.assert_called_once()
        self.assertEqual(job.snapshot()["active"], 0)

    def test_budget_deadline_caps_resolver_and_socket_timeout(self):
        job = self.budget(seconds=2)
        self.assertEqual(self.fetch(budget=job).body, b"abc")
        self.assertGreater(self.resolve.call_args.args[2], 0)
        self.assertLessEqual(self.resolve.call_args.args[2], 2)
        self.assertTrue(all(0 < c.args[0] <= 2 for c in self.raw.settimeout.call_args_list))
        self.assertTrue(all(0 < c.args[0] <= 2 for c in self.tls.settimeout.call_args_list))

    def test_budget_concurrency_denies_new_connection(self):
        job = self.budget()
        with job.slot():
            self.budget_refused(job, BudgetReason.CONCURRENCY)
            self.resolve.assert_not_called()
            self.socket.assert_not_called()
        self.assertEqual(job.snapshot()["active"], 0)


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
