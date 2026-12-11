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
# Only the fixed error envelope already emitted by our reviewed Worker.
_WORKER_ERRORS = {
    "route": (404,), "method": (405,), "auth": (401,),
    "content_type": (415,), "request": (400, 413), "operation": (400,),
    "upstream": (400, 401, 402, 403, 404, 429, 502),
    "upstream_redirect": (502,), "upstream_server": (502,), "upstream_other": (502,),
    "timeout": (504,), "transport": (502,), "schema": (502,),
    "size": (502,), "response": (502,),
}
_MAX_ERROR_BYTES = 1024


class RelayFailure(RuntimeError):
    """Fixed code only; never include request data, credentials or raw errors."""
    def __init__(self, code, http_status=None, worker_error=None):
        self.code = code if isinstance(code, str) and code in _CODES else "invalid_request"
        self.http_status = http_status if type(http_status) is int and 100 <= http_status <= 599 else None
        self.worker_error = (worker_error if isinstance(worker_error, str)
                             and self.http_status in _WORKER_ERRORS.get(worker_error, ()) else None)
        super().__init__(self.code)

    @property
    def detail(self):
        return f"{self.code} HTTP {self.http_status}" if self.http_status is not None else self.code


    @property
    def worker_detail(self):
        return (f"worker_{self.worker_error} HTTP {self.http_status}"
                if self.worker_error is not None else None)


def _worker_error(response, status):
    """Read a tiny fixed JSON error, never redirect or expose a raw body.

    Failure to read this optional envelope must not replace the HTTP status.
    A matching envelope is a reported category, not proof of upstream identity.
    """
    if not any(status in statuses for statuses in _WORKER_ERRORS.values()):
        return None
    try:
        content_type = response.getheader("Content-Type")
        cache_control = response.getheader("Cache-Control")
        declared = response.getheader("Content-Length")
        if (not isinstance(content_type, str)
                or content_type.split(";")[0].strip().lower() != "application/json"
                or not isinstance(cache_control, str)
                or "no-store" not in {part.strip().lower() for part in cache_control.split(",")}):
            return None
        if declared is not None and (not isinstance(declared, str)
                or not re.fullmatch(r"[0-9]{1,4}", declared)
                or int(declared) > _MAX_ERROR_BYTES):
            return None
        raw = response.read(_MAX_ERROR_BYTES + 1)
        if not isinstance(raw, bytes) or len(raw) > _MAX_ERROR_BYTES:
            return None
        value = json.loads(raw)
        if not isinstance(value, dict) or set(value) != {"error"}:
            return None
        code = value["error"]
        return code if isinstance(code, str) and status in _WORKER_ERRORS.get(code, ()) else None
    except (OSError, ValueError, TypeError, RecursionError, http.client.HTTPException):
        return None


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
        if status != 200:
            code = "auth" if status in (401, 403) else "quota" if status in (402, 429) else "http"
            raise RelayFailure(code, status, _worker_error(response, status))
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
