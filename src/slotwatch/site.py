"""Which site to watch, and how to address it.

Every identifying detail lives here and is loaded at runtime, never committed. Supply it
either as `site.yaml` (gitignored) or via the `SITE_PROFILE` environment variable holding
the same YAML - the latter is how CI passes it in from a secret.

See site.example.yaml for the shape. This keeps the published repository free of the
target's name, domain, endpoint and venue labels, while the scraper itself stays generic.
"""

from __future__ import annotations

import datetime as dt
import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import yaml

SITE_ENV = "SITE_PROFILE"
DEFAULT_SITE_FILE = Path("site.yaml")

DEFAULT_API_PATH = "API/portal"
DEFAULT_LEAGUE = "VB"

_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


class SiteConfigError(RuntimeError):
    """No usable site profile was found."""


@dataclass(frozen=True)
class Tab:
    """One venue-and-weekday slice of the listing.

    The site serves every venue in one response, so a tab is a filter applied here rather
    than a request of its own. Give a gym id, a weekday, or both.
    """

    key: str
    label: str
    gym_id: int | None = None
    day: str | None = None  # "friday"
    # Optional per-tab booking page; falls back to the site-wide book_url.
    book_url: str | None = None

    def claims(self, gym_id: int | None, date: dt.date | None) -> bool:
        if self.gym_id is not None and gym_id != self.gym_id:
            return False
        # An unreadable date is let through, so the parser reports it as an anomaly. Turning
        # it away here would drop the row without a word.
        return self.day is None or date is None or _WEEKDAYS[date.weekday()] == self.day


@dataclass(frozen=True)
class Site:
    api_url: str
    book_url: str
    tabs: dict[str, Tab]
    league: str = DEFAULT_LEAGUE
    user_agent: str = (
        "slotwatch/0.2 (personal booking-slot watcher; 1 small request per poll)"
    )

    @property
    def games_url(self) -> str:
        return f"{self.api_url}/public/getOpenPlayGames/{self.league}"

    @property
    def origin(self) -> str:
        parts = urlsplit(self.api_url)
        return f"{parts.scheme}://{parts.netloc}"

    def tab_display(self) -> dict[str, tuple[str, str]]:
        """tab key -> (label, booking url), for grouping alerts per venue."""
        return {
            key: (tab.label, tab.book_url or self.book_url)
            for key, tab in self.tabs.items()
        }

    def tab(self, key: str) -> Tab:
        if key not in self.tabs:
            raise SiteConfigError(
                f"unknown tab {key!r}; site profile defines {sorted(self.tabs)}"
            )
        return self.tabs[key]


def _tab(key: str, entry: dict) -> Tab:
    gym_id, day = entry.get("gym_id"), entry.get("day")
    if gym_id is None and not day:
        # Such a tab would claim every row on the site. It is also exactly what a profile
        # written for the old site looks like, and that must fail loudly, not mislabel.
        raise SiteConfigError(f"tab {key!r} needs a gym_id, a day, or both")
    if day is not None:
        day = str(day).strip().casefold()
        if day not in _WEEKDAYS:
            raise SiteConfigError(f"tab {key!r} has unknown day {day!r}")
    return Tab(
        key=key,
        label=str(entry.get("label", key)),
        gym_id=int(gym_id) if gym_id is not None else None,
        day=day,
        book_url=str(entry["book_url"]) if entry.get("book_url") else None,
    )


def _build(raw: dict) -> Site:
    missing = [k for k in ("base_url", "tabs") if not raw.get(k)]
    if missing:
        raise SiteConfigError(f"site profile is missing required key(s): {missing}")

    base_url = str(raw["base_url"]).rstrip("/") + "/"
    league = str(raw.get("league", DEFAULT_LEAGUE)).strip()
    api_path = str(raw.get("api_path", DEFAULT_API_PATH)).strip("/")
    tabs = {str(k): _tab(str(k), v or {}) for k, v in raw["tabs"].items()}

    site = Site(
        api_url=urljoin(base_url, api_path),
        book_url=str(raw.get("book_url") or urljoin(base_url, f"openplay/{league}")),
        tabs=tabs,
        league=league,
    )
    if raw.get("user_agent"):
        site = Site(**{**site.__dict__, "user_agent": str(raw["user_agent"])})
    return site


def load_site(path: str | Path | None = None) -> Site:
    """Environment variable first, so CI needs no extra file-writing step."""
    inline = os.environ.get(SITE_ENV)
    if inline and inline.strip():
        parsed = yaml.safe_load(inline)
        if not isinstance(parsed, dict):
            raise SiteConfigError(f"{SITE_ENV} did not contain a YAML mapping")
        return _build(parsed)

    candidate = Path(path) if path else DEFAULT_SITE_FILE
    if not candidate.exists():
        raise SiteConfigError(
            f"no site profile: set {SITE_ENV} or create {candidate}. "
            "Copy site.example.yaml and fill it in."
        )
    parsed = yaml.safe_load(candidate.read_text(encoding="utf-8")) or {}
    if not isinstance(parsed, dict):
        raise SiteConfigError(f"{candidate} did not contain a YAML mapping")
    return _build(parsed)
