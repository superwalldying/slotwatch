"""Reads the public listing. checkout.py is the only other module that talks to the site.

The site publishes its whole schedule as one small JSON document (about 0.6 KB gzipped),
the same one its own pages load, so a poll is one request however many venues are watched.
It also publishes its limit in the response headers: 100 requests a minute per client.

Kept deliberately gentle: honest User-Agent, jittered intervals, exponential backoff, and
no retries on 4xx other than 429. Target details come from the runtime site profile (see
site.py), never from here.

And never from here on the way *out* either. requests puts the host and path into the
text of its own exceptions - `HTTPSConnectionPool(host='...', port=443): Read timed out`
- and this module's errors are logged by a public repository's Actions runs and posted
to Discord as scraper-health warnings. The site profile is a secret precisely so the
repo does not name the target; an error message that names it anyway undoes that. So
every error raised here is scrubbed, the same way notify.py scrubs the webhook URL.
"""

from __future__ import annotations

import random
import re
import time
from typing import Callable
from urllib.parse import urlsplit

import requests

from .site import Site

DEFAULT_TIMEOUT = 10
DEFAULT_RETRIES = 3
DEFAULT_BACKOFF = 2.0
MAX_RETRY_AFTER = 60.0


REDACTED = "[redacted]"

# Two shapes cover what requests and urllib3 actually emit; the third is a catch-all for
# a bare URL appearing in some exception text neither of them was measured producing.
_HOST_RE = re.compile(r"""host\s*=\s*['"][^'"]*['"]""", re.IGNORECASE)
_URL_FIELD_RE = re.compile(r"url:\s*\S+", re.IGNORECASE)
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)


def _profile_values(site: Site) -> list[str]:
    """The strings from the site profile that must never appear in a log line.

    Belt and braces alongside the patterns above: a regex can only scrub the shapes it
    was written for, while these are the literal values, whatever text they turn up in.
    Longest first so a replacement can't strand a fragment of a longer one. Anything of
    three characters or less is dropped - a path of "/" would otherwise rewrite every
    slash in the message.
    """
    values: set[str] = set()
    for url in (site.games_url, site.api_url, site.book_url):
        if not url:
            continue
        parts = urlsplit(url)
        values.update({parts.netloc, parts.hostname or "", parts.path})
    return sorted((v for v in values if len(v) > 3), key=len, reverse=True)


def redact(text: str, site: Site | None = None) -> str:
    """Strip the watched site's identity out of an error message."""
    if site is not None:
        for value in _profile_values(site):
            text = text.replace(value, REDACTED)
    text = _HOST_RE.sub(f"host='{REDACTED}'", text)
    text = _URL_FIELD_RE.sub(f"url: {REDACTED}", text)
    return _URL_RE.sub(REDACTED, text)


class FetchError(RuntimeError):
    """Network, HTTP or API failure that survived all retries."""


def build_session(site: Site) -> requests.Session:
    session = requests.Session()
    session.headers.update({"User-Agent": site.user_agent, "Accept": "application/json"})
    return session


def _retry_after(response: requests.Response) -> float:
    try:
        return min(max(float(response.headers.get("Retry-After", 0)), 0.0), MAX_RETRY_AFTER)
    except ValueError:
        return 0.0


def _payload(response: requests.Response) -> dict | None:
    """The body, if it is the API saying Success; None for anything else.

    The API reports its own errors with HTTP 200, and a maintenance page is HTML with
    whatever status its server fancies, so the status code alone proves nothing.
    """
    try:
        body = response.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) and body.get("status") == "Success" else None


def fetch_games(
    site: Site,
    *,
    session: requests.Session | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    retries: int = DEFAULT_RETRIES,
    backoff: float = DEFAULT_BACKOFF,
    sleep: Callable[[float], None] = time.sleep,
) -> dict:
    """Return the decoded listing for every venue, retrying transient failures."""
    owned = session is None
    session = session or build_session(site)

    last_error = ""
    try:
        for attempt in range(1, retries + 1):
            wait = 0.0
            try:
                response = session.get(site.games_url, timeout=timeout)
            except requests.RequestException as exc:
                last_error = redact(str(exc), site)
            else:
                code = response.status_code
                if code == 200:
                    payload = _payload(response)
                    if payload is not None:
                        return payload
                    last_error = "HTTP 200, but not a successful API response"
                elif 400 <= code < 500 and code != 429:
                    # We're asking wrongly; retrying won't help.
                    raise FetchError(f"listing: HTTP {code} (not retried)")
                else:
                    last_error = f"HTTP {code}"
                    wait = _retry_after(response) if code == 429 else 0.0

            if attempt < retries:
                # Jitter keeps repeated failures from hammering in lockstep.
                sleep(max(wait, backoff * (2 ** (attempt - 1)) * random.uniform(0.5, 1.5)))

        raise FetchError(f"listing: giving up after {retries} attempts ({last_error})")
    finally:
        if owned:
            session.close()
