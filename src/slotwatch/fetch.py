"""The only module that talks to the watched site.

Why this posts to the AJAX endpoint rather than fetching a normal page URL: the public
page only ever server-renders *tab 1* of a program group. Every other tab, including the
one we care about, loads exclusively through this POST - the identical request the site's
own front-end fires on each tab click. Probing the page's filter parameter across its
whole range found no value that renders the wanted tab directly, so there is no
alternative path.

Kept deliberately gentle: one request per poll, honest User-Agent (verified acceptable -
no browser impersonation needed), jittered intervals, exponential backoff, and no retries
on 4xx. Target details come from the runtime site profile (see site.py), never from here.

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

from .site import Site, Tab

DEFAULT_TIMEOUT = 20
DEFAULT_RETRIES = 3
DEFAULT_BACKOFF = 2.0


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
    for url in (site.ajax_url, site.referer, site.book_url):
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
    """Network or HTTP failure that survived all retries."""


def build_session(site: Site) -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": site.user_agent,
            "X-Requested-With": "XMLHttpRequest",
            "Referer": site.referer,
            "Accept": "text/html, */*; q=0.01",
        }
    )
    return session


def fetch_tab(
    tab: Tab,
    site: Site,
    *,
    session: requests.Session | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    retries: int = DEFAULT_RETRIES,
    backoff: float = DEFAULT_BACKOFF,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    """Return the raw HTML fragment for one tab, retrying transient failures."""
    owned = session is None
    session = session or build_session(site)
    payload = {
        "action": site.action,
        "buttonid": str(tab.buttonid),
        "gametypeid": str(tab.gametypeid),
        "filterid": str(tab.filterid),
    }

    last_error: Exception | None = None
    try:
        for attempt in range(1, retries + 1):
            try:
                response = session.post(site.ajax_url, data=payload, timeout=timeout)
            except requests.RequestException as exc:
                last_error = exc
            else:
                if response.status_code == 200:
                    return response.text
                # 4xx means we're asking wrongly; retrying won't help.
                if 400 <= response.status_code < 500 and response.status_code != 429:
                    raise FetchError(
                        f"{tab.key}: HTTP {response.status_code} (not retried)"
                    )
                last_error = FetchError(f"{tab.key}: HTTP {response.status_code}")

            if attempt < retries:
                # Jitter keeps repeated failures from hammering in lockstep.
                sleep(backoff * (2 ** (attempt - 1)) * random.uniform(0.5, 1.5))

        raise FetchError(
            f"{tab.key}: giving up after {retries} attempts "
            f"({redact(str(last_error), site)})"
        )
    finally:
        if owned:
            session.close()
