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

from slotwatch.fetch import FetchError, fetch_games
from slotwatch.fetch import redact as redact_fetch_error
from slotwatch.notify import NotifyError, redact, send
from slotwatch.site import SiteConfigError, load_site

from .conftest import SITE

WEBHOOK = "https://discord.com/api/webhooks/123456/super-secret-token"


def no_sleep(_seconds: float) -> None:
    """Keep retry tests instant."""


# --------------------------------------------------------------------------
# fetch
# --------------------------------------------------------------------------


OK = {"status": "Success", "result": []}
URL = "https://booking.invalid/API/portal/public/getOpenPlayGames/VB"


@responses.activate
def test_fetch_asks_for_the_whole_listing_and_says_who_it_is():
    responses.add(responses.GET, URL, json=OK)

    assert fetch_games(SITE, sleep=no_sleep) == OK

    assert responses.calls[0].request.headers["User-Agent"] == SITE.user_agent
    assert "Cookie" not in responses.calls[0].request.headers


@responses.activate
@pytest.mark.parametrize(
    "first",
    [
        {"body": "boom", "status": 503},
        {"body": "<html>We're upgrading</html>", "status": 200},
        {"json": {"status": "Error", "message": "db"}, "status": 200},
        {"json": ["unexpected"], "status": 200},
    ],
)
def test_fetch_retries_until_the_api_says_success(first):
    """The API reports its own errors with HTTP 200, so the status code proves nothing."""
    responses.add(responses.GET, URL, **first)
    responses.add(responses.GET, URL, json=OK)

    assert fetch_games(SITE, sleep=no_sleep) == OK
    assert len(responses.calls) == 2


@responses.activate
def test_fetch_raises_after_exhausting_retries():
    responses.add(responses.GET, URL, body="boom", status=503)

    with pytest.raises(FetchError, match="giving up after 3 attempts .HTTP 503."):
        fetch_games(SITE, retries=3, sleep=no_sleep)


@responses.activate
def test_fetch_does_not_retry_a_client_error():
    responses.add(responses.GET, URL, body="nope", status=404)

    with pytest.raises(FetchError, match="not retried"):
        fetch_games(SITE, retries=3, sleep=no_sleep)

    assert len(responses.calls) == 1


@responses.activate
def test_fetch_waits_as_long_as_the_rate_limit_asks():
    responses.add(responses.GET, URL, status=429, headers={"Retry-After": "17"})
    responses.add(responses.GET, URL, json=OK)
    waits: list[float] = []

    fetch_games(SITE, sleep=waits.append)

    assert waits == [17.0]


# The site profile is a secret so that this public repo never names the target. These
# two guard the way back out: requests writes the host and path into the text of its own
# exceptions, and fetch errors are logged by public Actions runs and posted to Discord.


def test_redact_scrubs_the_shapes_requests_actually_emits():
    host = urlsplit(URL).hostname
    path = urlsplit(URL).path

    samples = [
        f"HTTPSConnectionPool(host='{host}', port=443): Read timed out. (read timeout=20)",
        f"HTTPSConnectionPool(host='{host}', port=443): Max retries exceeded with "
        f"url: {path} (Caused by NewConnectionError('name resolution failed'))",
        f"asking {URL} blew up",
    ]

    for sample in samples:
        cleaned = redact_fetch_error(sample, SITE)
        assert host not in cleaned, sample
        assert path not in cleaned, sample
        # Scrubbed, not emptied: the reason for the failure is the point of the log line.
        assert "[redacted]" in cleaned


def test_redact_leaves_a_message_with_nothing_to_hide_alone():
    assert redact_fetch_error("listing: HTTP 503", SITE) == "listing: HTTP 503"


@responses.activate
def test_a_fetch_error_never_names_the_watched_site():
    host = urlsplit(URL).hostname
    responses.add(responses.GET, URL, body=requests.exceptions.ReadTimeout(
        f"HTTPSConnectionPool(host='{host}', port=443): Read timed out. (read timeout=20)"
    ))

    with pytest.raises(FetchError) as caught:
        fetch_games(SITE, retries=2, sleep=no_sleep)

    message = str(caught.value)
    assert host not in message
    assert urlsplit(URL).path not in message
    assert "timed out" in message


# --------------------------------------------------------------------------
# site profile
# --------------------------------------------------------------------------


def test_a_profile_is_read(monkeypatch):
    monkeypatch.setenv("SITE_PROFILE", (
        "base_url: https://booking.invalid/\n"
        "tabs:\n  fri: {label: Friday, gym_id: 50, day: Friday}\n  sun: {day: sunday}\n"
    ))

    site = load_site()

    assert site.games_url == URL
    assert site.origin == "https://booking.invalid"
    assert site.book_url == "https://booking.invalid/openplay/VB"
    assert (site.tab("fri").gym_id, site.tab("fri").day) == (50, "friday")
    assert site.tab("sun").gym_id is None


@pytest.mark.parametrize(
    "tab, complaint",
    [("{buttonid: 5, filterid: 18}", "needs a gym_id"), ("{day: funday}", "unknown day")],
)
def test_a_tab_that_would_claim_the_wrong_rows_is_refused(monkeypatch, tab, complaint):
    """The first is a profile still written for the old site. It must fail, not mislabel
    every row on the new one."""
    monkeypatch.setenv(
        "SITE_PROFILE", f"base_url: https://booking.invalid/\ntabs:\n  primary: {tab}\n"
    )

    with pytest.raises(SiteConfigError, match=complaint):
        load_site()


def test_unknown_tab_key_is_rejected():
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
