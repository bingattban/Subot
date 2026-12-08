"""Opt-in Cloudflare transport for Podnapisi metadata.

Only an explicitly configured workers.dev endpoint and the fixed Podnapisi
metadata operation are supported. Direct provider routing remains primary.
"""
from dataclasses import dataclass, field
import http.client
import json
import os
import re
import socket
import ssl


_ENDPOINT = re.compile(r"https://([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.workers\.dev)/v1/relay")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{32,256}")
_CODES = frozenset(("disabled", "invalid_request", "dns", "timeout", "transport",
                    "tls", "http", "auth", "quota", "redirect", "invalid_json", "size"))
_RECOVERABLE = frozenset(("dns", "timeout", "transport"))


class RelayFailure(RuntimeError):
    """Fixed code only; never include request data, credentials or raw errors."""
    def __init__(self, code, http_status=None):
        self.code = code if isinstance(code, str) and code in _CODES else "invalid_request"
        self.http_status = http_status if type(http_status) is int and 100 <= http_status <= 599 else None
        super().__init__(self.code)

    @property
    def detail(self):
        return f"{self.code} HTTP {self.http_status}" if self.http_status is not None else self.code


@dataclass(frozen=True)
class RelaySettings:
    state: str = "disabled"
    host: str = field(default="", repr=False)
    token: str = field(default="", repr=False)
    timeout: int = 10
    max_bytes: int = 2 * 1024 * 1024

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        enabled = env.get("SUBOT_CLOUDFLARE_ENABLED", "0")
        if enabled == "0":
            return cls()
        if enabled != "1":
            return cls(state="invalid")
        endpoint = env.get("SUBOT_CLOUDFLARE_URL", "")
        token = env.get("SUBOT_CLOUDFLARE_TOKEN", "")
        match = _ENDPOINT.fullmatch(endpoint)
        try:
            timeout = int(env.get("SUBOT_CLOUDFLARE_TIMEOUT", "10"))
            max_bytes = int(env.get("SUBOT_CLOUDFLARE_MAX_BYTES", str(2 * 1024 * 1024)))
        except (ValueError, TypeError):
            return cls(state="invalid")
        if (not match or not _TOKEN.fullmatch(token)
                or not 1 <= timeout <= 30 or not 1024 <= max_bytes <= 2 * 1024 * 1024):
            return cls(state="invalid")
        return cls("configured", match.group(1), token, timeout, max_bytes)

    def usable(self):
        # Recheck even if a caller constructs the dataclass directly.
        return (self.state == "configured"
                and isinstance(self.host, str) and _ENDPOINT.fullmatch("https://" + self.host + "/v1/relay")
                and isinstance(self.token, str) and _TOKEN.fullmatch(self.token)
                and type(self.timeout) is int and 1 <= self.timeout <= 30
                and type(self.max_bytes) is int and 1024 <= self.max_bytes <= 2 * 1024 * 1024)


def direct_first(settings, direct, relay):
    """One fallback for an explicitly classified, safe read operation only.

    Callers must not use this helper for login, downloads or other operations
    with side effects. Existing provider errors are not guessed from text.
    """
    try:
        return direct()
    except RelayFailure as original:
        if not settings.usable() or original.code not in _RECOVERABLE:
            raise
        try:
            return relay()
        except RelayFailure:
            pass
        raise RelayFailure(original.code) from None


def _validated_params(params):
    required = {"keywords", "year", "movie_type", "page"}
    if (not isinstance(params, dict) or not required <= params.keys()
            or not params.keys() <= required | {"language"}):
        raise RelayFailure("invalid_request")
    title = params["keywords"]
    if (not isinstance(title, str) or not title.strip() or len(title) > 300
            or any(ord(c) < 32 or ord(c) == 127 for c in title)
            or type(params["year"]) is not int or not 1870 <= params["year"] <= 2200
            or params["movie_type"] != "movie"
            or type(params["page"]) is not int or not 1 <= params["page"] <= 3
            or ("language" in params and params["language"] != "ar")):
        raise RelayFailure("invalid_request")
    return dict(params)


def podnapisi_search(settings, params):
    """Send bounded JSON to the configured relay, not a user-provided URL.

    The Worker must independently authenticate and enforce the same operation
    policy. Activation requires a separately verified Worker deployment.
    """
    if not settings.usable():
        raise RelayFailure("disabled")
    body = json.dumps({"operation": "podnapisi_search", "params": _validated_params(params)},
                      ensure_ascii=True, separators=(",", ":")).encode("ascii")
    conn = None
    try:
        conn = http.client.HTTPSConnection(settings.host, timeout=settings.timeout,
                                            context=ssl.create_default_context())
        conn.request("POST", "/v1/relay", body=body,
                     headers={"Authorization": "Bearer " + settings.token,
                              "Content-Type": "application/json", "Accept": "application/json",
                              "Accept-Encoding": "identity"})
        response = conn.getresponse()
        status = response.status
        if 300 <= status < 400:
            raise RelayFailure("redirect", status)
        if status in (401, 403):
            raise RelayFailure("auth", status)
        if status in (402, 429):
            raise RelayFailure("quota", status)
        if status != 200:
            raise RelayFailure("http", status)
        data = response.read(settings.max_bytes + 1)
        if len(data) > settings.max_bytes:
            raise RelayFailure("size")
        result = json.loads(data)
        if not isinstance(result, dict):
            raise RelayFailure("invalid_json")
        return result
    except ssl.SSLError:
        raise RelayFailure("tls") from None
    except socket.gaierror:
        raise RelayFailure("dns") from None
    except TimeoutError:
        raise RelayFailure("timeout") from None
    except (ValueError, RecursionError):
        raise RelayFailure("invalid_json") from None
    except (OSError, http.client.HTTPException):
        raise RelayFailure("transport") from None
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass
