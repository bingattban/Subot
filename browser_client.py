"""Optional Browser Run client; explicit page-to-media authorization.

Browser hints never establish identity, duration or eligibility. A direct
verifier supplies the candidate object; the browser cannot choose the URL
outside the owner's exact allowlist. No fallback on arbitrary access errors.
"""
from dataclasses import dataclass, field
import http.client
import json
import os
import re
import ssl
from urllib.parse import urlsplit

from runtime_safety import public_url_syntax
from video_selection import Candidate
from video_duration import MAX_VIDEO_SECONDS

ENDPOINT = re.compile(r"https://([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.workers\.dev)/v1/browser")
TOKEN = re.compile(r"[A-Za-z0-9_-]{32,256}")
MEDIA = re.compile(r"\.(?:mp4|webm|mp3|m4a|m3u8)$", re.I)
MAX_RESPONSE = 32768
MAX_CANDIDATES = 8


def safe_url(value):
    if not isinstance(value, str) or len(value) > 1024 or not public_url_syntax(value):
        return False
    try:
        u = urlsplit(value)
        return (u.scheme == "https" and u.netloc == u.hostname and u.port is None
                and not u.query and not u.fragment and "?" not in value and "#" not in value
                and bool(u.path) and bool(re.fullmatch(r"(?:[a-z][a-z0-9-]*\.)+[a-z][a-z0-9-]*", u.hostname))
                and not u.hostname.endswith((".local", ".internal", ".localhost", ".test", ".invalid", ".home.arpa")))
    except (ValueError, TypeError):
        return False


@dataclass(frozen=True)
class BrowserSettings:
    state: str = "disabled"
    host: str = field(default="", repr=False)
    token: str = field(default="", repr=False)
    pages: dict = field(default_factory=dict, repr=False)

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        if env.get("SUBOT_BROWSER_ENABLED", "0") == "0":
            return cls()
        endpoint = ENDPOINT.fullmatch(env.get("SUBOT_BROWSER_URL", ""))
        token = env.get("SUBOT_BROWSER_TOKEN", "")
        raw = env.get("SUBOT_BROWSER_MEDIA_MAP", "")
        if env.get("SUBOT_BROWSER_ENABLED") != "1" or not endpoint or not TOKEN.fullmatch(token) or len(raw) > 32000:
            return cls("invalid")
        try:
            pages = json.loads(raw)
            if not isinstance(pages, dict) or not 1 <= len(pages) <= 10:
                return cls("invalid")
            for page, urls in pages.items():
                if (not safe_url(page) or not isinstance(urls, list) or not 1 <= len(urls) <= MAX_CANDIDATES
                    or not all(safe_url(u) and urlsplit(u).netloc == urlsplit(page).netloc
                               and MEDIA.search(urlsplit(u).path) for u in urls)
                    or len(set(urls)) != len(urls)):
                    return cls("invalid")
            return cls("configured", endpoint.group(1), token, {p:tuple(u) for p,u in pages.items()})
        except (ValueError, TypeError, RecursionError):
            return cls("invalid")


def browser_hints(settings, page):
    """Return only exact authorized media URLs, in owner-defined order."""
    if settings.state != "configured" or page not in settings.pages:
        return ()
    conn = None
    try:
        conn = http.client.HTTPSConnection(settings.host, timeout=20, context=ssl.create_default_context())
        conn.request("POST", "/v1/browser", body=json.dumps({"url":page}).encode("utf-8"),
                     headers={"Authorization":"Bearer " + settings.token, "Content-Type":"application/json",
                              "Accept":"application/json", "Accept-Encoding":"identity"})
        response = conn.getresponse()
        if response.status != 200:
            return ()
        data = response.read(MAX_RESPONSE + 1)
        if len(data) > MAX_RESPONSE:
            return ()
        payload = json.loads(data)
        if not isinstance(payload, dict) or payload.get("verified") is not False:
            return ()
        rows = payload.get("candidates")
        if not isinstance(rows, list) or len(rows) > MAX_CANDIDATES:
            return ()
        seen = {row["url"] for row in rows if isinstance(row, dict) and isinstance(row.get("url"), str)}
        return tuple(url for url in settings.pages[page] if url in seen)
    except (OSError, http.client.HTTPException, ValueError, RecursionError, TypeError):
        return ()
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass


def resolve_candidates(settings, page, verify):
    """Verify each hint independently; never use browser-supplied duration/title."""
    verified = []
    identities = set()
    for url in browser_hints(settings, page):
        candidate = verify(url)
        if not isinstance(candidate, Candidate) or candidate.identity in identities:
            continue
        identities.add(candidate.identity)
        verified.append((url, candidate))
    return tuple(verified)


def select_candidates(options):
    """Preserve authorized order, auto-select first eligible candidate."""
    eligible = tuple((url, c) for url, c in options if c.seconds is not None and 0 < c.seconds <= MAX_VIDEO_SECONDS)
    return (eligible[0], ()) if eligible else (None, tuple(options))
