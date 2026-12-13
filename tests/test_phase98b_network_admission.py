"""Offline security admission fixtures. Never connect to any listed address."""
from dataclasses import replace
from unittest import TestCase
from unittest.mock import Mock

from media_security import (NetworkPolicy, SecurityFailure, Reason, PinnedTarget,
                            public_address, MAX_REDIRECTS, MAX_NESTED_DEPTH,
                            MAX_DNS_ANSWERS, MAX_URL_LENGTH)
from runtime_safety import FINGERPRINT_FILES
from tools.publish_space import MANAGED


class NetworkAdmissionTests(TestCase):
    def setUp(self):
        self.policy = NetworkPolicy(("https://media.example.com",
                                     "https://cdn.example.com",
                                     "http://media.example.com"))
        self.parent = self.policy.admit("https://media.example.com/path/index.m3u8")

    def denied(self, reason, call, *args):
        with self.assertRaises(SecurityFailure) as ctx:
            call(*args)
        self.assertIs(ctx.exception.reason, reason)
        self.assertEqual(str(ctx.exception), reason.value)

    def test_empty_scope_and_exact_origin(self):
        self.denied(Reason.UNAUTHORIZED_ORIGIN, NetworkPolicy().admit, self.parent.url)
        for url in ("https://other.example.com/", "https://media.example.com.evil.com/",
                    "https://evil-media.example.com/"):
            self.denied(Reason.UNAUTHORIZED_ORIGIN, self.policy.admit, url)
        self.assertEqual(self.policy.admit("https://MEDIA.EXAMPLE.COM:443/x").origin,
                         self.parent.origin)

    def test_scope_cannot_be_wildcard_or_path(self):
        for origin in ("https://*.example.com", "https://media.example.com/x",
                       "https://media.example.com/?token=fixture"):
            with self.subTest(origin=origin), self.assertRaises(SecurityFailure):
                NetworkPolicy((origin,))

    def test_forbidden_schemes_userinfo_and_ports(self):
        for url in ("file:///tmp/fixture", "ftp://media.example.com/x",
                    "gopher://media.example.com/", "data:text/plain,fixture",
                    "https://user:secret@media.example.com/",
                    "https://user@media.example.com/", "https://media.example.com:444/",
                    "https://media.example.com:0443/", "https://media.example.com:/"):
            with self.subTest(url=url):
                self.denied(Reason.INVALID_URL, self.policy.admit, url)

    def test_malformed_hosts_and_parser_confusion(self):
        for host in ("localhost", "server.local", "server.internal", "device.home.arpa",
                     "media..example.com", "-media.example.com", "media-.example.com",
                     "media_example.com", "media.example.com.", "media%2eexample.com",
                     "127.1", "2130706433", "0x7f000001", "0177.0.0.1",
                     "127.000.000.001", "media.example.com\\@evil.com",
                     "média.example.com", "[fe80::1%25eth0]"):
            with self.subTest(host=host), self.assertRaises(SecurityFailure):
                self.policy.admit("https://" + host + "/")

    def test_url_bounds_controls_and_escaped_controls(self):
        for url in ("https://media.example.com/a#fragment", " https://media.example.com/",
                    "https://media.example.com/\n", "https://media.example.com/%0d%0a",
                    "https://media.example.com/%5C", "https://media.example.com/%zz",
                    "https://media.example.com/" + "x" * MAX_URL_LENGTH):
            self.denied(Reason.INVALID_URL, self.policy.admit, url)
        url = "https://media.example.com/a%20b?sig=private-fixture"
        self.assertEqual(self.policy.admit(url).url, url)
        self.assertNotIn("private-fixture", repr(self.policy.admit(url)))

    def test_special_use_ipv4(self):
        for address in ("0.1.2.3", "10.0.0.1", "100.64.0.1", "127.0.0.1",
                        "169.254.169.254", "172.16.0.1", "192.168.1.1",
                        "192.0.0.9", "192.0.2.1", "192.88.99.1", "198.18.0.1",
                        "198.51.100.1", "203.0.113.1", "224.0.0.1", "255.255.255.255"):
            with self.subTest(address=address):
                self.denied(Reason.UNSAFE_ADDRESS, public_address, address)

    def test_special_use_ipv6(self):
        for address in ("::", "::1", "fc00::1", "fe80::1", "ff02::1",
                        "::ffff:127.0.0.1", "::ffff:8.8.8.8", "64:ff9b::a00:1",
                        "2001::1", "2001:db8::1", "2002:7f00:1::1", "3fff::1",
                        "fe80::1%eth0"):
            with self.subTest(address=address):
                self.denied(Reason.UNSAFE_ADDRESS, public_address, address)

    def test_literal_public_ips_require_exact_authorization(self):
        self.denied(Reason.UNAUTHORIZED_ORIGIN, self.policy.admit, "https://8.8.8.8/")
        scope = NetworkPolicy(("https://8.8.8.8", "https://[2606:4700:4700::1111]"))
        resolver = Mock()
        for url, expected in (("https://8.8.8.8/x", "8.8.8.8"),
                              ("https://[2606:4700:4700::1111]/x", "2606:4700:4700::1111")):
            pin = scope.pin(scope.admit(url), resolver)
            self.assertEqual(pin.addresses, (expected,))
            self.assertEqual(scope.verify_peer(pin, expected), expected)
        resolver.assert_not_called()

    def test_dns_mixed_answers_fail_closed(self):
        for answers in (("8.8.8.8", "127.0.0.1"),
                        ("2606:4700:4700::1111", "fd00::1"),
                        ("8.8.8.8", "169.254.169.254")):
            self.denied(Reason.UNSAFE_ADDRESS, self.policy.pin, self.parent, Mock(return_value=answers))

    def test_dns_failure_and_bound(self):
        for answers in ((), None, "8.8.8.8"):
            self.denied(Reason.DNS_FAILED, self.policy.pin, self.parent, Mock(return_value=answers))
        self.denied(Reason.DNS_FAILED, self.policy.pin, self.parent,
                    Mock(side_effect=OSError("private fixture")))
        self.denied(Reason.DNS_BUDGET, self.policy.pin, self.parent,
                    Mock(return_value=["8.8.8.8"] * (MAX_DNS_ANSWERS+1)))

    def test_pin_once_and_verify_actual_peer(self):
        resolve = Mock(side_effect=[("8.8.8.8", "8.8.8.8", "2606:4700:4700::1111"),
                                    ("127.0.0.1",)])
        pin = self.policy.pin(self.parent, resolve)
        self.assertEqual(pin.addresses, ("8.8.8.8", "2606:4700:4700::1111"))
        self.assertEqual(self.policy.verify_peer(pin, "8.8.8.8"), "8.8.8.8")
        self.denied(Reason.PEER_MISMATCH, self.policy.verify_peer, pin, "1.1.1.1")
        self.denied(Reason.UNSAFE_ADDRESS, self.policy.verify_peer, pin, "127.0.0.1")
        resolve.assert_called_once_with("media.example.com", 443)
        self.denied(Reason.UNSAFE_ADDRESS, self.policy.pin, self.parent, resolve)

    def test_malformed_pinned_evidence(self):
        pin = PinnedTarget(self.parent, ("8.8.8.8", "127.0.0.1"))
        self.denied(Reason.UNSAFE_ADDRESS, self.policy.verify_peer, pin, "8.8.8.8")
        pin = PinnedTarget(self.parent, ())
        self.denied(Reason.PEER_MISMATCH, self.policy.verify_peer, pin, "8.8.8.8")

    def test_redirects_reauthorize_and_resolve_each_hop(self):
        relative = self.policy.redirect(self.parent, "../next.m3u8", 302)
        self.assertEqual(relative.url, "https://media.example.com/next.m3u8")
        child = self.policy.redirect(relative, "//cdn.example.com/video", 307)
        self.assertEqual(child.redirects, 2)
        self.assertNotEqual(child.origin, relative.origin)
        resolve = Mock(side_effect=[("8.8.8.8",), ("127.0.0.1",)])
        self.policy.pin(relative, resolve)
        self.denied(Reason.UNSAFE_ADDRESS, self.policy.pin, child, resolve)

    def test_redirect_refusal_and_downgrade(self):
        for status in (401, 402, 403, 407, 429, 451):
            self.denied(Reason.SOURCE_REFUSED, self.policy.redirect, self.parent,
                        "https://cdn.example.com/x", status)
        self.denied(Reason.DOWNGRADE, self.policy.redirect, self.parent,
                    "http://media.example.com/x", 302)
        self.denied(Reason.INVALID_REDIRECT, self.policy.redirect, self.parent, "/x", 200)

    def test_redirect_and_nested_limits(self):
        state = self.parent
        for _ in range(MAX_REDIRECTS):
            state = self.policy.redirect(state, "/next", 301)
        self.denied(Reason.REDIRECT_LIMIT, self.policy.redirect, state, "/next", 301)
        state = self.parent
        for _ in range(MAX_NESTED_DEPTH):
            state = self.policy.nested(state, "segment.ts")
        self.denied(Reason.NESTED_LIMIT, self.policy.nested, state, "segment.ts")

    def test_nested_manifest_reference_rejection(self):
        for ref in ("//127.0.0.1/x", "https://169.254.169.254/x",
                    "file:///tmp/fixture", "https://other.example.com/",
                    "https:////evil.com", "///evil.com", "//", "//user@media.example.com/"):
            with self.subTest(ref=ref), self.assertRaises(SecurityFailure):
                self.policy.nested(self.parent, ref)
        child = self.policy.nested(self.parent, "segments/a.ts")
        self.assertEqual(child.url, "https://media.example.com/path/segments/a.ts")
        self.assertEqual(child.nested_depth, 1)

    def test_target_mutation_not_accepted(self):
        self.denied(Reason.INVALID_URL, self.policy.pin,
                    replace(self.parent, host="other.example.com"), Mock())
        self.denied(Reason.INVALID_URL, self.policy.pin,
                    replace(self.parent, redirects=True), Mock())

    def test_privacy_and_managed_manifest(self):
        target = self.policy.admit("https://media.example.com/private?sig=private-fixture")
        pin = self.policy.pin(target, Mock(return_value=("8.8.8.8",)))
        for value in (self.policy, target, pin):
            for secret in ("media.example.com", "private-fixture", "8.8.8.8"):
                self.assertNotIn(secret, repr(value))
        self.assertIn("media_security.py", MANAGED)
        self.assertIn("media_security.py", FINGERPRINT_FILES)
