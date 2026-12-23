"""Ratings and reviews from the Open Desktop Ratings Service (odrs.gnome.org).

ODRS is the review service GNOME Software and KDE Discover use. Star counts
for every app come in one download, stored with the catalog. Reviews are
fetched for one app when its page is opened. Apps are known by their
AppStream id (``org.gimp.GIMP``) or, for older entries, by their desktop
file name (``firefox.desktop``), so we try both.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

ODRS = "https://odrs.gnome.org/1.0/reviews/api"
RATINGS_URL = f"{ODRS}/ratings"
FETCH_URL = f"{ODRS}/fetch"
MIN_RATINGS = 3
"""Fewer ratings than this say too little to show."""


@dataclass
class Rating:
    stars: list[int]
    """Counts of 1 to 5 star ratings."""
    total: int

    @property
    def average(self) -> float:
        n = sum(self.stars)
        return sum((i + 1) * c for i, c in enumerate(self.stars)) / n if n else 0.0

    @property
    def score(self) -> float:
        """The average for sorting, pulled towards a middling 3.5 when there are few ratings,
        so that three 5-star ratings don't beat a thousand that average 4.8."""
        n = sum(self.stars)
        return (self.average * n + 3.5 * 20) / (n + 20)


@dataclass
class Review:
    summary: str
    description: str
    rating: int
    """0 to 100."""
    author: str
    date: float
    version: str
    distro: str

    @property
    def stars(self) -> int:
        return max(1, min(5, round(self.rating / 20)))


def parse_ratings(data: dict) -> Iterable[tuple[str, list[int], int]]:
    for key, value in data.items():
        if not isinstance(value, dict):
            continue
        stars = [int(value.get(f"star{i}") or 0) for i in range(1, 6)]
        yield key, stars, int(value.get("total") or sum(stars))


def download_ratings(url: str = RATINGS_URL, timeout: int = 60) -> list[tuple[str, list[int], int]]:
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return list(parse_ratings(json.load(response)))


def candidate_keys(app_id: str, main_program: str = "", pname: str = "") -> list[str]:
    keys = []
    for base in (app_id, main_program, pname):
        if base:
            keys += [base, f"{base}.desktop"]
    return list(dict.fromkeys(keys))


def user_hash(cache: Path) -> str:
    """A random, stable id for this user, which ODRS asks for. It reveals nothing about them."""
    path = cache / "odrs-id"
    try:
        secret = path.read_text().strip()
    except OSError:
        secret = ""
    if len(secret) < 32:
        secret = secrets.token_hex(32)
        try:
            path.write_text(secret)
            os.chmod(path, 0o600)
        except OSError:
            pass
    return hashlib.sha1(secret.encode()).hexdigest()


def parse_reviews(data) -> list[Review]:
    reviews = []
    for item in data if isinstance(data, list) else []:
        if not isinstance(item, dict) or item.get("reported"):
            continue
        reviews.append(Review(
            summary=str(item.get("summary") or "").strip(),
            description=str(item.get("description") or "").strip(),
            rating=int(item.get("rating") or 0),
            author=str(item.get("user_display") or "Anonymous").strip() or "Anonymous",
            date=float(item.get("date_created") or 0),
            version=str(item.get("version") or ""),
            distro=str(item.get("distro") or ""),
        ))
    return reviews


def fetch_reviews(app_id: str, other_ids: list[str], hash_: str, version: str = "", limit: int = 10,
                  timeout: int = 30) -> list[Review]:
    body = json.dumps({
        "app_id": app_id,
        "compat_ids": [i for i in other_ids if i != app_id],
        "user_hash": hash_,
        "locale": "en_GB",
        "distro": "NixOS",
        "version": version or "unknown",
        "limit": limit,
    }).encode()
    request = urllib.request.Request(FETCH_URL, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return parse_reviews(json.load(response))
