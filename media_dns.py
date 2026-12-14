"""Inactive, deadline-bounded system DNS qualification for authorized HTTPS.

The trusted Python child limits emitted data and is killed/reaped on timeout.
This does not qualify OS resolver egress, NSS modules or resource isolation.
No production callers or network activity on import.
"""
from math import isfinite
import os
import subprocess
import sys

from media_security import MAX_DNS_ANSWERS, NetworkPolicy, Reason, SecurityFailure, public_address

MAX_RESOLVE_SECONDS = 5  # Qualification-only ceiling.
_MAX_OUTPUT = MAX_DNS_ANSWERS * 65
_WORKER = """import socket
import sys

rows = socket.getaddrinfo(sys.argv[1] + ".", 443, family=socket.AF_UNSPEC,
                          type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
if not 1 <= len(rows) <= 16:
    sys.exit(2)
addresses = []
for family, kind, proto, _, endpoint in rows:
    if family not in (socket.AF_INET, socket.AF_INET6):
        sys.exit(2)
    address = endpoint[0]
    if not isinstance(address, str) or not 1 <= len(address) <= 64:
        sys.exit(2)
    if not address.isascii() or any(c not in "0123456789abcdefABCDEF:." for c in address):
        sys.exit(2)
    addresses.append(address)
sys.stdout.write("".join(address + "\\n" for address in addresses))
"""


def _fail(reason=Reason.DNS_FAILED):
    raise SecurityFailure(reason) from None


class BoundedResolver:
    """Callable resolver bound to a trusted, exact HTTPS origin allowlist.

    Use only with the existing pinned transport, which accounts for each
    request and verifies the connected peer and TLS. The child performs one
    system lookup, not a retry or alternate resolver. No search suffix is
    appended by this code: the lookup uses an absolute DNS name.
    """
    def __init__(self, policy):
        if type(policy) is not NetworkPolicy:
            _fail()
        self._policy = policy

    def __call__(self, host, port, remaining_seconds):
        if (type(host) is not str or type(port) is not int or port != 443
                or type(remaining_seconds) not in (int, float)
                or not 0 < remaining_seconds <= 30 or not isfinite(remaining_seconds)):
            _fail()
        target = self._policy.admit("https://" + host)
        if target.host != host or target.port != port or target.url != "https://" + target.host:
            _fail()
        if not sys.executable or not os.path.isabs(sys.executable):
            _fail()
        try:
            result = subprocess.run(
                [sys.executable, "-I", "-S", "-c", _WORKER, host],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env={"PATH": os.defpath, "LC_ALL": "C"}, shell=False,
                close_fds=True, check=False,
                timeout=min(MAX_RESOLVE_SECONDS, remaining_seconds))
        except (OSError, subprocess.TimeoutExpired):
            _fail()
        if result.returncode != 0 or type(result.stdout) is not bytes:
            _fail()
        data = result.stdout
        if not 0 < len(data) <= _MAX_OUTPUT or not data.endswith(b"\n"):
            _fail(Reason.DNS_BUDGET)
        try:
            lines = data.decode("ascii").split("\n")[:-1]
        except UnicodeError:
            _fail()
        if not 1 <= len(lines) <= MAX_DNS_ANSWERS:
            _fail(Reason.DNS_BUDGET)
        return tuple(dict.fromkeys(public_address(line) for line in lines))
