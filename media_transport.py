"""Narrow, inactive HTTPS GET transport for authorized public metadata.

Only identity-encoded, Content-Length framed HTTP/1.1 responses are admitted.
No credentials, proxy, automatic retry, cross-origin redirect or decompression.
The caller must supply a deadline-aware resolver and independently qualify
controlled egress. No network or model work on import.
"""
from dataclasses import dataclass, field
from enum import Enum
import ipaddress
import re
import socket
import ssl
from time import monotonic
from urllib.parse import urlsplit

from media_security import NetworkPolicy, SecurityFailure, Reason
from media_budget import JobBudget, Resource

MAX_HEADER_BYTES = 16384
MAX_BODY_BYTES = 2 * 1024 * 1024
MAX_TIMEOUT = 30
_CHUNK = 8192
_REFUSED = frozenset((401, 402, 403, 407, 429, 451))
_REDIRECTS = frozenset((301, 302, 303, 307, 308))
_HEADER_NAME = re.compile(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_STATUS_LINE = re.compile(rb"HTTP/1\.[01] ([1-5][0-9]{2})(?: [ -~]*)?")


class TransportReason(str, Enum):
    INVALID_INPUT = "invalid_input"
    DEADLINE = "deadline"
    CANCELLED = "cancelled"
    TLS = "tls"
    CONNECTION = "connection"
    PROTOCOL = "protocol"
    SIZE = "size"
    HTTP = "http"
    CROSS_ORIGIN = "cross_origin"


class TransportFailure(RuntimeError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason.value)


def _fail(reason):
    raise TransportFailure(reason) from None


@dataclass(frozen=True)
class Response:
    target: object = field(repr=False)
    body: bytes = field(repr=False)


class _Deadline:
    def __init__(self, timeout, cancelled, budget):
        if type(timeout) not in (int, float) or not 0 < timeout <= MAX_TIMEOUT or not callable(cancelled):
            _fail(TransportReason.INVALID_INPUT)
        self.end = monotonic() + timeout
        self.cancelled = cancelled
        self.budget = budget

    def remaining(self):
        if self.cancelled():
            _fail(TransportReason.CANCELLED)
        left = self.end - monotonic()
        if left <= 0:
            _fail(TransportReason.DEADLINE)
        return min(left, self.budget.remaining_seconds())

    def arm(self, sock):
        sock.settimeout(self.remaining())

    def recv(self, sock, size, *, header=False):
        self.arm(sock)
        allowed = self.budget.reserve_up_to(Resource.INPUT_BYTES, size)
        self.arm(sock)
        data = sock.recv(allowed)
        # Header inspection must retain a complete refusal status already
        # received within the reserved bytes, even if cancellation or expiry
        # is noticed on return. The header reader performs the deferred check
        # before accepting any other status or issuing another read.
        if not header:
            self.remaining()
        if len(data) > allowed:
            _fail(TransportReason.PROTOCOL)
        return data


def _headers(raw):
    rows = raw.split(b"\r\n")
    status = _STATUS_LINE.fullmatch(rows[0])
    if status is None:
        _fail(TransportReason.PROTOCOL)
    values = {}
    for row in rows[1:]:
        name, sep, value = row.partition(b":")
        if not sep or not _HEADER_NAME.fullmatch(name):
            _fail(TransportReason.PROTOCOL)
        value = value.strip(b" \t")
        if any(c < 32 or c > 126 for c in value):
            _fail(TransportReason.PROTOCOL)
        key = name.lower()
        if key in values:
            # Conservatively reject ambiguous/repeated headers.
            _fail(TransportReason.PROTOCOL)
        values[key] = value
    return int(status.group(1)), values


def _read_head(sock, deadline):
    data = bytearray()
    while True:
        # Preserve a valid refusal status even if the remaining header
        # envelope is malformed, oversized or never completes.
        first = data.find(b"\r\n")
        if first != -1:
            status = _STATUS_LINE.fullmatch(bytes(data[:first]))
            if status is not None and int(status.group(1)) in _REFUSED:
                raise SecurityFailure(Reason.SOURCE_REFUSED)
        deadline.remaining()
        end = data.find(b"\r\n\r\n")
        if end != -1:
            if end + 4 > MAX_HEADER_BYTES:
                _fail(TransportReason.SIZE)
            status, headers = _headers(bytes(data[:end]))
            return status, headers, bytes(data[end + 4:])
        if len(data) >= MAX_HEADER_BYTES:
            _fail(TransportReason.SIZE)
        chunk = deadline.recv(sock, min(_CHUNK, MAX_HEADER_BYTES - len(data)), header=True)
        if not chunk:
            deadline.remaining()
            _fail(TransportReason.PROTOCOL)
        data.extend(chunk)


def _read_body(sock, deadline, headers, initial, limit):
    if (b"transfer-encoding" in headers
            or headers.get(b"content-encoding", b"identity").lower() != b"identity"):
        _fail(TransportReason.PROTOCOL)
    length = headers.get(b"content-length", b"")
    if not re.fullmatch(rb"[0-9]{1,10}", length):
        _fail(TransportReason.PROTOCOL)
    size = int(length)
    if size > limit:
        _fail(TransportReason.SIZE)
    if len(initial) > size:
        _fail(TransportReason.PROTOCOL)
    # Reserve the entire identity-encoded output before assembling it.
    if size:
        deadline.budget.charge({Resource.DECODED_BYTES: size})
    body = bytearray(initial)
    while len(body) < size:
        chunk = deadline.recv(sock, min(_CHUNK, size - len(body)))
        if not chunk:
            _fail(TransportReason.PROTOCOL)
        body.extend(chunk)
    deadline.remaining()
    return bytes(body)


def _request_bytes(target):
    parsed = urlsplit(target.url)
    path = parsed.path or "/"
    if not path.startswith("/") or path.startswith("//"):
        _fail(TransportReason.INVALID_INPUT)
    if "?" in target.url:
        path += "?" + parsed.query
    authority = "[" + target.host + "]" if ":" in target.host else target.host
    return (f"GET {path} HTTP/1.1\r\nHost: {authority}\r\n"
            "Accept: */*\r\nAccept-Encoding: identity\r\n"
            "Connection: close\r\nUser-Agent: Subot-Metadata/1\r\n\r\n").encode("ascii")


def _exchange(policy, target, resolve, deadline, limit):
    if target.scheme != "https":
        _fail(TransportReason.INVALID_INPUT)
    request = _request_bytes(target)
    # Each admitted hop consumes a request before DNS or connection work.
    deadline.budget.charge({Resource.REQUESTS: 1})
    remaining = deadline.remaining()
    pin = policy.pin(target, lambda host, port: resolve(host, port, remaining))
    deadline.remaining()
    address = pin.addresses[0]
    ip = ipaddress.ip_address(address)
    raw = tls = None
    try:
        # Numeric socket destination; never call getaddrinfo again or use a proxy.
        family = socket.AF_INET if ip.version == 4 else socket.AF_INET6
        raw = socket.socket(family, socket.SOCK_STREAM)
        deadline.arm(raw)
        raw.connect((address, target.port) if ip.version == 4 else (address, target.port, 0, 0))
        if policy.verify_peer(pin, raw.getpeername()[0]) != address:
            raise SecurityFailure(Reason.PEER_MISMATCH)
        deadline.arm(raw)
        context = ssl.create_default_context()
        if not context.check_hostname or context.verify_mode != ssl.CERT_REQUIRED:
            _fail(TransportReason.TLS)
        # TLS authenticates original origin, not merely the connected IP.
        deadline.arm(raw)
        tls = context.wrap_socket(raw, server_hostname=target.host)
        if policy.verify_peer(pin, tls.getpeername()[0]) != address:
            raise SecurityFailure(Reason.PEER_MISMATCH)
        deadline.arm(tls)
        tls.sendall(request)
        status, headers, initial = _read_head(tls, deadline)
        if status in _REFUSED:
            raise SecurityFailure(Reason.SOURCE_REFUSED)
        if status in _REDIRECTS:
            location = headers.get(b"location")
            if not location:
                _fail(TransportReason.PROTOCOL)
            return policy.redirect(target, location.decode("ascii"), status), None
        if status != 200:
            _fail(TransportReason.HTTP)
        return target, _read_body(tls, deadline, headers, initial, limit)
    except (SecurityFailure, TransportFailure):
        raise
    except ssl.SSLError:
        _fail(TransportReason.TLS)
    except TimeoutError:
        _fail(TransportReason.DEADLINE)
    except OSError:
        _fail(TransportReason.CONNECTION)
    finally:
        for sock in (tls, raw):
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass


def fetch_public_metadata(policy, target, *, resolve, budget, limit=MAX_BODY_BYTES,
                          timeout=MAX_TIMEOUT, cancelled=lambda: False):
    """Bound a single anonymous metadata fetch plus same-origin redirects.

    resolve(host, port, remaining_seconds) must enforce its own deadline.
    Cancellation is cooperative between bounded blocking operations. This
    requires a shared job budget for application-level reads, requests,
    attempts, identity body output, concurrency and elapsed time. This is
    not an OS/TLS-wire byte limit, parser budget or complete egress sandbox.
    """
    if (not isinstance(policy, NetworkPolicy) or not callable(resolve)
            or type(budget) is not JobBudget
            or type(limit) is not int or not 0 < limit <= MAX_BODY_BYTES):
        _fail(TransportReason.INVALID_INPUT)
    deadline = _Deadline(timeout, cancelled, budget)
    policy._checked(target)
    origin = target.origin
    with budget.slot():
        deadline.remaining()
        budget.charge({Resource.ATTEMPTS: 1})
        while True:
            deadline.remaining()
            target, body = _exchange(policy, target, resolve, deadline, limit)
            if body is not None:
                deadline.remaining()
                return Response(target, body)
            if target.origin != origin:
                _fail(TransportReason.CROSS_ORIGIN)
