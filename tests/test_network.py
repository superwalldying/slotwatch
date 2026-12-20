"""Contract tests for the two network edges.

Kept deliberately thin: these modules exist so the rest of the codebase can stay pure.
What matters is that the request shape is right and that failures are neither silent nor
leaky - not exhaustive coverage of requests' own behaviour.
"""

from __future__ import annotations

import pytest
import requests
import responses

from urllib.parse import urlsplit

from slotwatch.fetch import FetchError, fetch_tab
from slotwatch.fetch import redact as redact_fetch_error
from slotwatch.notify import NotifyError, redact, send

from .conftest import SITE

WEBHOOK = "https://discord.com/api/webhooks/123456/super-secret-token"

PRIMARY = SITE.tabs["primary"]


def no_sleep(_seconds: float) -> None:
    """Keep retry tests instant."""


# --------------------------------------------------------------------------
# fetch
# --------------------------------------------------------------------------


@responses.activate
def test_fetch_posts_the_request_the_site_expects():
    responses.add(responses.POST, SITE.ajax_url, body="<table></table>", status=200)

    fetch_tab(PRIMARY, SITE, sleep=no_sleep)

    request = responses.calls[0].request
    assert request.method == "POST"
    body = dict(pair.split("=", 1) for pair in request.body.split("&"))
    assert body["action"] == SITE.action
    assert body["buttonid"] == "5"
    assert body["filterid"] == "18"
    assert body["gametypeid"] == "1"


@responses.activate
def test_fetch_identifies_itself_from_the_site_profile():
    responses.add(responses.POST, SITE.ajax_url, body="ok", status=200)

    fetch_tab(PRIMARY, SITE, sleep=no_sleep)

    headers = responses.calls[0].request.headers
    assert headers["User-Agent"] == SITE.user_agent
    assert headers["Referer"] == SITE.referer


@responses.activate
def test_fetch_returns_the_body():
    responses.add(responses.POST, SITE.ajax_url, body="<table>rows</table>", status=200)

    assert fetch_tab(PRIMARY, SITE, sleep=no_sleep) == "<table>rows</table>"


@responses.activate
def test_fetch_retries_a_server_error_then_succeeds():
    responses.add(responses.POST, SITE.ajax_url, body="boom", status=503)
    responses.add(responses.POST, SITE.ajax_url, body="recovered", status=200)

    assert fetch_tab(PRIMARY, SITE, sleep=no_sleep) == "recovered"
    assert len(responses.calls) == 2


@responses.activate
def test_fetch_raises_after_exhausting_retries():
    for _ in range(3):
        responses.add(responses.POST, SITE.ajax_url, body="boom", status=503)

    with pytest.raises(FetchError, match="giving up"):
        fetch_tab(PRIMARY, SITE, retries=3, sleep=no_sleep)


@responses.activate
def test_fetch_does_not_retry_a_client_error():
    responses.add(responses.POST, SITE.ajax_url, body="nope", status=404)

    with pytest.raises(FetchError, match="not retried"):
        fetch_tab(PRIMARY, SITE, retries=3, sleep=no_sleep)

    assert len(responses.calls) == 1


# The site profile is a secret so that this public repo never names the target. These
# two guard the way back out: requests writes the host and path into the text of its own
# exceptions, and fetch errors are logged by public Actions runs and posted to Discord.


def test_redact_scrubs_the_shapes_requests_actually_emits():
    host = urlsplit(SITE.ajax_url).hostname
    path = urlsplit(SITE.ajax_url).path

    samples = [
        f"HTTPSConnectionPool(host='{host}', port=443): Read timed out. (read timeout=20)",
        f"HTTPSConnectionPool(host='{host}', port=443): Max retries exceeded with "
        f"url: {path} (Caused by NewConnectionError('name resolution failed'))",
        f"posting to {SITE.ajax_url} blew up",
    ]

    for sample in samples:
        cleaned = redact_fetch_error(sample, SITE)
        assert host not in cleaned, sample
        assert path not in cleaned, sample
        # Scrubbed, not emptied: the reason for the failure is the point of the log line.
        assert "[redacted]" in cleaned


def test_redact_leaves_a_message_with_nothing_to_hide_alone():
    assert redact_fetch_error("primary: HTTP 503", SITE) == "primary: HTTP 503"


@responses.activate
def test_a_fetch_error_never_names_the_watched_site():
    host = urlsplit(SITE.ajax_url).hostname
    boom = requests.exceptions.ReadTimeout(
        f"HTTPSConnectionPool(host='{host}', port=443): Read timed out. (read timeout=20)"
    )
    for _ in range(2):
        responses.add(responses.POST, SITE.ajax_url, body=boom)

    with pytest.raises(FetchError) as caught:
        fetch_tab(PRIMARY, SITE, retries=2, sleep=no_sleep)

    message = str(caught.value)
    assert host not in message
    assert urlsplit(SITE.ajax_url).path not in message
    # Our own tab key is not the site's business to keep - rules.yaml names it in public.
    assert "primary" in message
    assert "timed out" in message


def test_every_tab_has_a_distinct_buttonid_filterid_pair():
    pairs = {(t.buttonid, t.filterid) for t in SITE.tabs.values()}

    assert len(pairs) == len(SITE.tabs)


def test_unknown_tab_key_is_rejected():
    from slotwatch.site import SiteConfigError

    with pytest.raises(SiteConfigError, match="unknown tab"):
        SITE.tab("atlantis_tuesday")


# --------------------------------------------------------------------------
# notify
# --------------------------------------------------------------------------


@responses.activate
def test_send_posts_the_payload_as_json():
    responses.add(responses.POST, WEBHOOK, status=204)

    send({"content": "hi"}, WEBHOOK, sleep=no_sleep)

    assert responses.calls[0].request.body == b'{"content": "hi"}'


@responses.activate
def test_send_raises_on_rejection():
    responses.add(responses.POST, WEBHOOK, body="bad request", status=400)

    with pytest.raises(NotifyError, match="400"):
        send({"content": "hi"}, WEBHOOK, sleep=no_sleep)


@responses.activate
def test_send_retries_once_on_rate_limit():
    responses.add(responses.POST, WEBHOOK, json={"retry_after": 0.1}, status=429)
    responses.add(responses.POST, WEBHOOK, status=204)

    send({"content": "hi"}, WEBHOOK, sleep=no_sleep)

    assert len(responses.calls) == 2


def test_send_without_a_url_fails_loudly():
    with pytest.raises(NotifyError, match="no webhook URL"):
        send({"content": "hi"}, "", sleep=no_sleep)


@responses.activate
def test_error_messages_never_leak_the_webhook_url():
    """These logs land in CI output, where the URL would be a credential leak."""
    responses.add(responses.POST, WEBHOOK, body=f"failed calling {WEBHOOK}", status=500)

    with pytest.raises(NotifyError) as excinfo:
        send({"content": "hi"}, WEBHOOK, retries=1, sleep=no_sleep)

    assert "super-secret-token" not in str(excinfo.value)
    assert "REDACTED" in str(excinfo.value)


def test_redact_scrubs_webhook_urls_anywhere_in_a_string():
    assert "super-secret-token" not in redact(f"boom at {WEBHOOK} while posting")
