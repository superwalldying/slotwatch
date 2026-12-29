"""Network-using canary. Excluded from default runs; opt in with `pytest -m live`.

Fixtures freeze the API as captured, so a fully green suite can never prove it still
answers the same way *tomorrow*. This is the counterpart to that gap - a cheap, explicit
check that the real listing still parses. The HEALTH trigger covers the same risk at
runtime; this just lets you check on demand.

Needs a real site profile ($SITE_PROFILE or ./site.yaml) and skips cleanly without one,
so a fresh clone can still run `pytest -m live` without a confusing failure. Reads the
public listing only: it never logs in and never orders.
"""

from __future__ import annotations

import pytest

from slotwatch.fetch import fetch_games
from slotwatch.parse import parse_games
from slotwatch.site import SiteConfigError, Tab, load_site

pytestmark = pytest.mark.live


@pytest.fixture(scope="module")
def listing():
    try:
        site = load_site()
    except SiteConfigError as exc:
        pytest.skip(f"no site profile configured: {exc}")
    return site, fetch_games(site)


def test_the_live_listing_parses_without_anomalies(listing):
    _, payload = listing
    result = parse_games(payload, [Tab("all", "all")])

    assert result.anomalies == (), f"the API may have drifted: {result.anomalies}"
    assert result.slots or result.is_empty_state


def test_every_live_row_belongs_to_a_tab_in_the_profile(listing):
    """A new venue or day on the site shows up here before it is missed."""
    site, payload = listing
    everything = parse_games(payload, [Tab("all", "all")]).slots
    ours = {s.game_id for s in parse_games(payload, site.tabs.values()).slots}

    strays = {(s.gym, s.date.strftime("%A")) for s in everything if s.game_id not in ours}
    assert strays == set()


def test_no_live_row_carries_a_status_yet(listing):
    """The day one does, learn the vocabulary here: a status blocks auto-checkout."""
    _, payload = listing
    slots = parse_games(payload, [Tab("all", "all")]).slots

    assert {s.status for s in slots} <= {""}
