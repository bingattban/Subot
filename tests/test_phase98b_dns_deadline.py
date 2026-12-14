"""Offline fixtures for the inactive system DNS qualification."""
import os
import socket
import subprocess
import sys
from io import StringIO
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from media_dns import BoundedResolver, MAX_RESOLVE_SECONDS, _WORKER
from media_security import NetworkPolicy, Reason, SecurityFailure, MAX_DNS_ANSWERS
from runtime_safety import FINGERPRINT_FILES
from tools.publish_space import MANAGED


class BoundedResolverTests(TestCase):
    def setUp(self):
        self.resolver = BoundedResolver(NetworkPolicy(("https://media.example.com",)))

    def reject(self, reason, host="media.example.com", port=443, seconds=2):
        with self.assertRaises(SecurityFailure) as caught:
            self.resolver(host, port, seconds)
        self.assertIs(caught.exception.reason, reason)
        self.assertEqual(str(caught.exception), reason.value)

    def test_fixed_child_command_and_shorter_deadline(self):
        with patch("media_dns.subprocess.run", return_value=SimpleNamespace(
                returncode=0, stdout=b"8.8.8.8\n2606:4700:4700::1111\n8.8.8.8\n")) as proc:
            self.assertEqual(self.resolver("media.example.com", 443, 1.5),
                             ("8.8.8.8", "2606:4700:4700::1111"))
        args, kw = proc.call_args
        self.assertEqual(args[0], [sys.executable, "-I", "-S", "-c", _WORKER,
                                   "media.example.com"])
        self.assertEqual(kw, dict(stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL,
                                 env={"PATH": os.defpath, "LC_ALL": "C"},
                                 shell=False, close_fds=True, check=False, timeout=1.5))

    def test_longer_deadline_is_capped(self):
        with patch("media_dns.subprocess.run", return_value=SimpleNamespace(
                returncode=0, stdout=b"8.8.8.8\n")) as proc:
            self.resolver("media.example.com", 443, 30)
        self.assertEqual(proc.call_args.kwargs["timeout"], MAX_RESOLVE_SECONDS)

    def test_unauthorized_and_malformed_hosts_never_spawn(self):
        with patch("media_dns.subprocess.run") as proc:
            self.reject(Reason.UNAUTHORIZED_ORIGIN, host="elsewhere.example.com")
            for host in ("media.example.com/path", "media.example.com?x=1",
                         "media.example.com:443", "MEDIA.EXAMPLE.COM"):
                self.reject(Reason.DNS_FAILED, host=host)
            self.reject(Reason.INVALID_URL, host="name@media.example.com")
            proc.assert_not_called()

    def test_invalid_deadline_and_port_never_spawn(self):
        with patch("media_dns.subprocess.run") as proc:
            for value in (0, -1, 31, float("nan"), float("inf"), True, "2"):
                self.reject(Reason.DNS_FAILED, seconds=value)
            self.reject(Reason.DNS_FAILED, port=80)
            self.reject(Reason.DNS_FAILED, port=True)
            proc.assert_not_called()

    def test_mixed_unsafe_dns_answers_fail_closed(self):
        for output in (b"8.8.8.8\n127.0.0.1\n", b"8.8.8.8\n::1\n",
                       b"169.254.169.254\n", b"10.0.0.1\n"):
            with patch("media_dns.subprocess.run", return_value=SimpleNamespace(
                    returncode=0, stdout=output)):
                self.reject(Reason.UNSAFE_ADDRESS)

    def test_output_limits_and_malformed_answers(self):
        for output in (b"", b"8.8.8.8", b"8.8.8.8\n"*(MAX_DNS_ANSWERS+1),
                       b"x"*1100+b"\n"):
            with patch("media_dns.subprocess.run", return_value=SimpleNamespace(
                    returncode=0, stdout=output)):
                self.reject(Reason.DNS_BUDGET)
        with patch("media_dns.subprocess.run", return_value=SimpleNamespace(
                returncode=0, stdout=b"\xff\n")):
            self.reject(Reason.DNS_FAILED)

    def test_timeout_and_child_failure_are_sanitized(self):
        for failure in (subprocess.TimeoutExpired("fixture", 1),
                        OSError("private-fixture-path")):
            with patch("media_dns.subprocess.run", side_effect=failure):
                self.reject(Reason.DNS_FAILED)
        with patch("media_dns.subprocess.run", return_value=SimpleNamespace(
                returncode=2, stdout=b"8.8.8.8\n")):
            self.reject(Reason.DNS_FAILED)

    def test_worker_uses_absolute_name_and_bounds_output(self):
        rows = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "",
                 ("8.8.8.8", 443))]
        with patch("socket.getaddrinfo", return_value=rows) as lookup:
            with patch.object(sys, "argv", ["fixture", "media.example.com"]):
                with patch.object(sys, "stdout", StringIO()) as output:
                    exec(_WORKER, {})
                    self.assertEqual(output.getvalue(), "8.8.8.8\n")
            lookup.assert_called_once_with("media.example.com.", 443,
                family=socket.AF_UNSPEC, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
        with patch("socket.getaddrinfo", return_value=rows*(MAX_DNS_ANSWERS+1)):
            with patch.object(sys, "argv", ["fixture", "media.example.com"]):
                with patch.object(sys, "stdout", StringIO()) as output:
                    with self.assertRaises(SystemExit):
                        exec(_WORKER, {})
                    self.assertEqual(output.getvalue(), "")

    def run_real_fixture(self, worker, *, seconds=5, reason=None):
        """Use the real child and observe its lifetime; never resolve DNS."""
        real_popen = subprocess.Popen
        children = []

        def observe(*args, **kwargs):
            child = real_popen(*args, **kwargs)
            children.append(child)
            return child

        with patch("media_dns._WORKER", worker):
            with patch("media_dns.subprocess.Popen", side_effect=observe):
                if reason is None:
                    result = self.resolver("media.example.com", 443, seconds)
                else:
                    self.reject(reason, seconds=seconds)
                    result = None
        self.assertEqual(len(children), 1)
        child = children[0]
        self.assertIsNotNone(child.poll(), "direct child still running")
        self.assertTrue(child.stdout.closed)
        return result, child.returncode

    def test_real_child_returns_bounded_fixture_addresses(self):
        fixture = """import socket
def fixture_lookup(host, port, *, family, type, proto):
    if (host, port, family, type, proto) != (
            "media.example.com.", 443, socket.AF_UNSPEC,
            socket.SOCK_STREAM, socket.IPPROTO_TCP):
        raise RuntimeError("unexpected fixture arguments")
    return [
        (socket.AF_INET, type, proto, "", ("8.8.8.8", port)),
        (socket.AF_INET6, type, proto, "", ("2606:4700:4700::1111", port, 0, 0)),
    ]
socket.getaddrinfo = fixture_lookup
"""
        result, code = self.run_real_fixture(fixture + _WORKER)
        self.assertEqual(result, ("8.8.8.8", "2606:4700:4700::1111"))
        self.assertEqual(code, 0)

    def test_real_child_mixed_private_address_rejected(self):
        fixture = """import socket
def fixture_lookup(*args, **kwargs):
    return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, 443))
            for address in ("8.8.8.8", "127.0.0.1")]
socket.getaddrinfo = fixture_lookup
"""
        _, code = self.run_real_fixture(fixture + _WORKER, reason=Reason.UNSAFE_ADDRESS)
        self.assertEqual(code, 0)

    def test_real_child_excess_answers_rejected(self):
        fixture = """import socket
def fixture_lookup(*args, **kwargs):
    return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("8.8.8.8", 443))] * 17
socket.getaddrinfo = fixture_lookup
"""
        _, code = self.run_real_fixture(fixture + _WORKER, reason=Reason.DNS_FAILED)
        self.assertEqual(code, 2)

    def test_real_child_timeout_kills_and_reaps(self):
        # A synthetic blocking lookup, never the OS resolver or a live server.
        fixture = """import socket
import time
def fixture_lookup(*args, **kwargs):
    time.sleep(20)
    raise RuntimeError("fixture should have been terminated")
socket.getaddrinfo = fixture_lookup
"""
        _, code = self.run_real_fixture(fixture + _WORKER, seconds=0.5,
                                        reason=Reason.DNS_FAILED)
        self.assertLess(code, 0, "expected direct child killed by signal")

    def test_manifest(self):
        self.assertIn("media_dns.py", FINGERPRINT_FILES)
        self.assertIn("media_dns.py", MANAGED)
