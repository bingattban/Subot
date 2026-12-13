"""Qualification-only network admission for future media adapters.

No I/O on import and no transport here. Syntax, authorization, DNS pinning
and pre-request peer verification are distinct checks. An adapter without
enforced connection pinning, TLS validation and bounded egress is NOT
qualified by these functions. Never log whole targets or DNS answers.
"""
from dataclasses import dataclass, field, replace
from enum import Enum
import ipaddress
import re
from urllib.parse import urljoin, urlsplit

MAX_URL_LENGTH = 4096
MAX_DNS_ANSWERS = 16
MAX_REDIRECTS = 3
MAX_NESTED_DEPTH = 4
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_BAD_SUFFIX = ("localhost", "local", "internal", "home.arpa", "test", "invalid",
               "example", "onion", "lan", "localdomain")
_BAD_ESCAPE = re.compile(r"%(?![0-9a-fA-F]{2})|%(?:0[0-9a-f]|1[0-9a-f]|7f|5c)", re.I)
# Conservative special-use exclusions independent of Python minor-version
# differences in ipaddress.is_global. No mapped/transition IPv6 addresses.
_V4_DENIED = tuple(map(ipaddress.ip_network, (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8",
    "169.254.0.0/16", "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24",
    "192.88.99.0/24", "192.168.0.0/16", "198.18.0.0/15", "198.51.100.0/24",
    "203.0.113.0/24", "224.0.0.0/4", "240.0.0.0/4",
)))
_V6_PUBLIC = ipaddress.ip_network("2000::/3")
_V6_DENIED = tuple(map(ipaddress.ip_network, (
    "2001::/23", "2001:db8::/32", "2002::/16", "3fff::/20",
)))


class Reason(str, Enum):
    INVALID_URL = "invalid_url"
    UNSAFE_ADDRESS = "unsafe_address"
    UNAUTHORIZED_ORIGIN = "unauthorized_origin"
    DNS_FAILED = "dns_failed"
    DNS_BUDGET = "dns_budget"
    PEER_MISMATCH = "peer_mismatch"
    REDIRECT_LIMIT = "redirect_limit"
    NESTED_LIMIT = "nested_limit"
    DOWNGRADE = "downgrade"
    SOURCE_REFUSED = "source_refused"
    INVALID_REDIRECT = "invalid_redirect"


class SecurityFailure(ValueError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason.value)


def _fail(reason):
    raise SecurityFailure(reason) from None


def public_address(value):
    """Canonical public literal only; no resolving or network requests."""
    if not isinstance(value, str) or len(value) > 64 or "%" in value:
        _fail(Reason.UNSAFE_ADDRESS)
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        _fail(Reason.UNSAFE_ADDRESS)
    if (not address.is_global or address.is_multicast or address.is_reserved
            or address.is_loopback or address.is_link_local or address.is_unspecified
            or address.is_private):
        _fail(Reason.UNSAFE_ADDRESS)
    if address.version == 4:
        if any(address in network for network in _V4_DENIED):
            _fail(Reason.UNSAFE_ADDRESS)
    elif (address not in _V6_PUBLIC or any(address in network for network in _V6_DENIED)):
        _fail(Reason.UNSAFE_ADDRESS)
    return address.compressed


def _check_text(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= MAX_URL_LENGTH
            or any(not 33 <= ord(c) <= 126 for c in value)
            or "\\" in value or "#" in value or _BAD_ESCAPE.search(value)):
        _fail(Reason.INVALID_URL)


@dataclass(frozen=True)
class Target:
    url: str = field(repr=False)
    scheme: str
    host: str = field(repr=False)
    port: int
    redirects: int = 0
    nested_depth: int = 0

    @property
    def origin(self):
        return self.scheme, self.host, self.port


def _parse(url):
    _check_text(url)
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        if (parsed.scheme not in ("http", "https") or not host
                or parsed.username is not None or parsed.password is not None
                or "%" in parsed.netloc or host.endswith(".")):
            _fail(Reason.INVALID_URL)
        default_port = 443 if parsed.scheme == "https" else 80
        port = parsed.port if parsed.port is not None else default_port
        # Conservative new-adapter boundary: standard HTTP(S) ports only.
        if port != default_port:
            _fail(Reason.INVALID_URL)
        authority = ("[" + host + "]") if ":" in host else host
        if parsed.netloc.lower() not in (authority, authority + ":" + str(port)):
            _fail(Reason.INVALID_URL)
        try:
            literal = ipaddress.ip_address(host)
        except ValueError:
            literal = None
        if literal is not None:
            host = public_address(host)
        else:
            labels = host.split(".")
            if (len(host) > 253 or len(labels) < 2 or not all(_LABEL.fullmatch(x) for x in labels)
                    or not labels[-1][0].isalpha()
                    or any(host == suffix or host.endswith("." + suffix) for suffix in _BAD_SUFFIX)
                    or re.fullmatch(r"(?:0x[0-9a-f]+|[0-9]+)(?:\.(?:0x[0-9a-f]+|[0-9]+)){0,3}", host)):
                _fail(Reason.INVALID_URL)
        return Target(url, parsed.scheme, host, port)
    except SecurityFailure:
        raise
    except (ValueError, UnicodeError):
        _fail(Reason.INVALID_URL)


@dataclass(frozen=True)
class PinnedTarget:
    target: Target = field(repr=False)
    addresses: tuple[str, ...] = field(repr=False)


@dataclass(frozen=True)
class NetworkPolicy:
    """Exact, source-specific authorized origins supplied by trusted config.

    Scope does not prove authorization itself or replace provider path/
    credential rules. Default empty scope denies all. No wildcard origins.
    """
    allowed_origins: tuple[str, ...] = field(default=(), repr=False)
    _origins: frozenset = field(init=False, repr=False)

    def __post_init__(self):
        if type(self.allowed_origins) is not tuple or len(self.allowed_origins) > 64:
            _fail(Reason.UNAUTHORIZED_ORIGIN)
        origins = set()
        for value in self.allowed_origins:
            target = _parse(value)
            parsed = urlsplit(value)
            if parsed.path not in ("", "/") or "?" in value:
                _fail(Reason.UNAUTHORIZED_ORIGIN)
            origins.add(target.origin)
        object.__setattr__(self, "_origins", frozenset(origins))

    def admit(self, url):
        target = _parse(url)
        if target.origin not in self._origins:
            _fail(Reason.UNAUTHORIZED_ORIGIN)
        return target

    def _checked(self, target):
        if not isinstance(target, Target):
            _fail(Reason.INVALID_URL)
        canonical = self.admit(target.url)
        if (canonical.origin != target.origin
                or type(target.redirects) is not int
                or not 0 <= target.redirects <= MAX_REDIRECTS
                or type(target.nested_depth) is not int
                or not 0 <= target.nested_depth <= MAX_NESTED_DEPTH):
            _fail(Reason.INVALID_URL)
        return target

    def _reference(self, parent, reference):
        self._checked(parent)
        _check_text(reference)
        # Reject ambiguous triple slash and malformed explicit schemes rather
        # than allowing urljoin to reinterpret them as relative paths.
        if reference.startswith("///"):
            _fail(Reason.INVALID_URL)
        try:
            parsed = urlsplit(reference)
            if ((reference.startswith("//") and not parsed.netloc)
                    or (parsed.scheme and (parsed.scheme not in ("http", "https") or not parsed.netloc))):
                _fail(Reason.INVALID_URL)
            child = self.admit(urljoin(parent.url, reference))
        except SecurityFailure:
            raise
        except (ValueError, UnicodeError):
            _fail(Reason.INVALID_URL)
        if parent.scheme == "https" and child.scheme != "https":
            _fail(Reason.DOWNGRADE)
        return child

    def redirect(self, parent, location, status):
        self._checked(parent)
        if status in (401, 402, 403, 407, 429, 451):
            _fail(Reason.SOURCE_REFUSED)
        if type(status) is not int or status not in (301, 302, 303, 307, 308):
            _fail(Reason.INVALID_REDIRECT)
        if parent.redirects >= MAX_REDIRECTS:
            _fail(Reason.REDIRECT_LIMIT)
        child = self._reference(parent, location)
        return replace(child, redirects=parent.redirects + 1, nested_depth=parent.nested_depth)

    def nested(self, parent, reference):
        self._checked(parent)
        if parent.nested_depth >= MAX_NESTED_DEPTH:
            _fail(Reason.NESTED_LIMIT)
        return replace(self._reference(parent, reference), nested_depth=parent.nested_depth + 1)

    def pin(self, target, resolve):
        """Resolve once using a trusted bounded resolver; reject mixed answers.

        A qualified transport MUST connect to a selected pinned literal,
        preserve hostname SNI/TLS checks and verify the peer before sending
        any HTTP bytes. It must not resolve the hostname again, use an
        uncontrolled proxy, or forward credentials across origins.
        """
        self._checked(target)
        try:
            ipaddress.ip_address(target.host)
        except ValueError:
            try:
                answers = resolve(target.host, target.port)
            except Exception:
                _fail(Reason.DNS_FAILED)
        else:
            answers = (target.host,)
        if type(answers) not in (list, tuple) or not answers:
            _fail(Reason.DNS_FAILED)
        if len(answers) > MAX_DNS_ANSWERS:
            _fail(Reason.DNS_BUDGET)
        addresses = tuple(dict.fromkeys(public_address(answer) for answer in answers))
        return PinnedTarget(target, addresses)

    def verify_peer(self, pinned, peer):
        """Pre-request transport assertion, not a post-request safety check."""
        if not isinstance(pinned, PinnedTarget):
            _fail(Reason.PEER_MISMATCH)
        self._checked(pinned.target)
        address = public_address(peer)
        if (type(pinned.addresses) is not tuple or not 1 <= len(pinned.addresses) <= MAX_DNS_ANSWERS
                or any(public_address(a) != a for a in pinned.addresses)
                or address not in pinned.addresses):
            _fail(Reason.PEER_MISMATCH)
        return address
