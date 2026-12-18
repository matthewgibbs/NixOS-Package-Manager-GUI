"""App icons, screenshots and categories from Flathub's AppStream catalogue.

nixpkgs has no AppStream metadata of its own, so we borrow Flathub's: it
describes about 3,000 desktop applications with icons, screenshots and
freedesktop categories. We download the catalogue once (with the package
list), and match each Flathub app to a nixpkgs package by name or homepage.
Images themselves are fetched lazily, only when they are shown.
"""

from __future__ import annotations

import gzip
import re
import urllib.request
from dataclasses import dataclass, field
from typing import IO, Iterable, Iterator
from xml.etree import ElementTree as ET

APPSTREAM_URL = "https://dl.flathub.org/repo/appstream/x86_64/appstream.xml.gz"
ICON_URL = "https://dl.flathub.org/media/icons/128x128/{id}.png"
XML_LANG = "{http://www.w3.org/XML/1998/namespace}lang"

# Freedesktop main categories, grouped and named the way a software centre shows them.
CATEGORIES: list[tuple[str, str, str, tuple[str, ...]]] = [
    # (key, label, icon, freedesktop categories)
    ("internet", "Internet", "web-browser-symbolic", ("Network",)),
    ("productivity", "Productivity", "x-office-document-symbolic", ("Office",)),
    ("multimedia", "Audio & Video", "applications-multimedia-symbolic", ("AudioVideo", "Audio", "Video")),
    ("graphics", "Graphics & Photography", "applications-graphics-symbolic", ("Graphics",)),
    ("games", "Games", "applications-games-symbolic", ("Game",)),
    ("development", "Developer Tools", "applications-engineering-symbolic", ("Development",)),
    ("education", "Education & Science", "applications-science-symbolic", ("Education", "Science")),
    ("system", "System", "applications-system-symbolic", ("System",)),
    ("utilities", "Utilities", "applications-utilities-symbolic", ("Utility",)),
]

_FD_TO_KEY = {fd: key for key, _label, _icon, fds in CATEGORIES for fd in fds}


@dataclass
class AppInfo:
    app_id: str
    name: str
    summary: str = ""
    homepage: str = ""
    icon_url: str = ""
    screenshots: list[str] = field(default_factory=list)
    """Image URLs, roughly 750 px wide where Flathub offers that size."""
    categories: list[str] = field(default_factory=list)
    """Our category keys (see CATEGORIES), not raw freedesktop names."""
    description: str = ""
    license: str = ""
    developer: str = ""
    version: str = ""
    """Latest release on Flathub."""

    @property
    def proprietary(self) -> bool:
        return self.license.startswith("LicenseRef-proprietary")

    @property
    def short_id(self) -> str:
        return self.app_id.rsplit(".", 1)[-1]


def normalize_name(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def normalize_url(url: str) -> str:
    """Compare homepages loosely: scheme, www., trailing slashes and case don't matter."""
    url = url.strip().lower()
    url = re.sub(r"^[a-z]+://", "", url)
    url = re.sub(r"^www\.", "", url)
    url = url.split("#", 1)[0].split("?", 1)[0]
    return url.rstrip("/")


def site_name(normalized_url: str) -> str:
    """The main part of a site's domain: "mozilla" for mozilla.org and mozilla.com alike."""
    host = normalized_url.split("/", 1)[0].split(":", 1)[0]
    labels = host.split(".")
    return labels[-2] if len(labels) >= 2 else host


def _text(el: ET.Element | None) -> str:
    return (el.text or "").strip() if el is not None else ""


def _untranslated(parent: ET.Element, tag: str) -> str:
    for child in parent.findall(tag):
        if child.get(XML_LANG) in (None, "en", "C"):
            return _text(child)
    return ""


def _description(comp: ET.Element) -> str:
    """Untranslated description as plain text: paragraphs, and list items as "• " lines."""
    desc = None
    for el in comp.findall("description"):
        if el.get(XML_LANG) in (None, "en", "C"):
            desc = el
            break
    if desc is None:
        return ""
    parts = []
    for child in desc:
        if child.get(XML_LANG) not in (None, "en", "C"):
            continue
        if child.tag == "p":
            parts.append(" ".join("".join(child.itertext()).split()))
        elif child.tag in ("ul", "ol"):
            items = ["• " + " ".join("".join(li.itertext()).split())
                     for li in child.findall("li") if li.get(XML_LANG) in (None, "en", "C")]
            parts.append("\n".join(items))
    return "\n\n".join(p for p in parts if p)


def _pick_screenshot(shot: ET.Element) -> str:
    """The image closest to 752 px wide, else the source image."""
    best, best_score = "", None
    for image in shot.findall("image"):
        url = _text(image)
        if not url.startswith("https://"):
            continue
        try:
            width = int(image.get("width") or 0)
        except ValueError:
            width = 0
        score = abs(width - 752) if width else 10_000
        if best_score is None or score < best_score:
            best, best_score = url, score
    return best


def parse_component(comp: ET.Element) -> AppInfo | None:
    if comp.get("type") not in ("desktop-application", "desktop", None):
        return None
    app_id = _text(comp.find("id")).removesuffix(".desktop")
    name = _untranslated(comp, "name")
    if not app_id or not name:
        return None
    homepage = ""
    for url in comp.findall("url"):
        if url.get("type") == "homepage":
            homepage = _text(url)
            break
    icon_url = ""
    for icon in comp.findall("icon"):
        if icon.get("type") == "remote" and _text(icon).startswith("https://"):
            icon_url = _text(icon)
            break
    if not icon_url and comp.find("icon") is not None:
        icon_url = ICON_URL.format(id=app_id)
    shots = comp.find("screenshots")
    screenshots = []
    if shots is not None:
        ordered = sorted(shots.findall("screenshot"), key=lambda s: s.get("type") != "default")
        screenshots = [u for u in (_pick_screenshot(s) for s in ordered[:6]) if u]
    categories = []
    for cat in comp.iterfind("categories/category"):
        key = _FD_TO_KEY.get(_text(cat))
        if key and key not in categories:
            categories.append(key)
    developer = _untranslated(comp, "developer_name")
    dev_el = comp.find("developer")
    if not developer and dev_el is not None:
        developer = _untranslated(dev_el, "name")
    release = comp.find("releases/release")
    return AppInfo(
        app_id=app_id,
        name=name,
        summary=_untranslated(comp, "summary"),
        homepage=homepage,
        icon_url=icon_url,
        screenshots=screenshots,
        categories=categories,
        description=_description(comp),
        license=_text(comp.find("project_license")),
        developer=developer,
        version=(release.get("version") or "") if release is not None else "",
    )


def iter_apps(stream: IO[bytes]) -> Iterator[AppInfo]:
    """Parse an AppStream collection (XML), one component at a time."""
    for _event, el in ET.iterparse(stream, events=("end",)):
        if el.tag == "component":
            app = parse_component(el)
            if app is not None:
                yield app
            el.clear()


def download_apps(url: str = APPSTREAM_URL, timeout: int = 60) -> list[AppInfo]:
    with urllib.request.urlopen(url, timeout=timeout) as response:
        with gzip.GzipFile(fileobj=response) as stream:
            return list(iter_apps(stream))


def _base_app(apps: list[AppInfo]) -> AppInfo | None:
    """The single app, or the base one when the rest are its variants (code, code-oss)."""
    if not apps:
        return None
    base = min(apps, key=lambda a: len(a.app_id))
    if all(a is base or a.app_id.startswith(base.app_id) for a in apps):
        return base
    return None


@dataclass
class _Candidate:
    attr: str
    pname: str
    homepage: str


def match_apps(packages: Iterable[_Candidate | object], apps: list[AppInfo]) -> dict[str, str]:
    """Map nixpkgs attributes to Flathub app ids.

    A package matches an app when its name is the app's name or the last part
    of the app id (``firefox`` ↔ ``org.mozilla.firefox`` "Firefox"). Failing
    that, a homepage match counts only when exactly one app and exactly one
    package share that homepage, so umbrella sites like gnome.org don't
    produce wrong matches. Each app is matched to at most one package: the
    one with the shortest attribute (``firefox`` over ``firefox-bin``).
    """
    by_name: dict[str, list[AppInfo]] = {}
    by_home: dict[str, list[AppInfo]] = {}
    for app in apps:
        for key in {normalize_name(app.name), normalize_name(app.short_id)}:
            if key:
                by_name.setdefault(key, []).append(app)
        if app.homepage:
            by_home.setdefault(normalize_url(app.homepage), []).append(app)

    pkgs = list(packages)
    # Which package "owns" each homepage: the only one using it, or the base package
    # when the others are its variants (vscode, vscode-fhs, vscode-with-extensions).
    by_pkg_home: dict[str, list[str]] = {}
    for pkg in pkgs:
        if pkg.homepage:
            by_pkg_home.setdefault(normalize_url(pkg.homepage), []).append(pkg.attr)
    home_owner: dict[str, str] = {}
    for h, attrs in by_pkg_home.items():
        base = min(attrs, key=len)
        if all(a == base or a.startswith(base + "-") or a.startswith(base + "_") for a in attrs):
            home_owner[h] = base

    # Every plausible (package, app) pair, scored; then the best pairs win, greedily,
    # so each app gets one package and each package one app.
    pairs: list[tuple[int, str, str]] = []

    def add(pkg, app: AppInfo, strength: int) -> None:
        # Name matches beat homepage matches; then top-level, shorter attributes win.
        priority = (3 - strength) * 1000 + pkg.attr.count(".") * 100 + len(pkg.attr)
        pairs.append((priority, pkg.attr, app.app_id))

    for pkg in pkgs:
        names = {normalize_name(pkg.pname), normalize_name(pkg.attr.rsplit(".", 1)[-1])}
        home = normalize_url(pkg.homepage) if pkg.homepage else ""
        for n in names:
            hits = by_name.get(n, [])
            if len(hits) > 1 and home:
                hits = [a for a in hits if a.homepage and normalize_url(a.homepage) == home]
            if len(hits) == 1:
                # Same name but clearly different websites (a "code" CLI vs VS Code): weak.
                other = hits[0].homepage
                differs = home and other and site_name(home) != site_name(normalize_url(other))
                add(pkg, hits[0], 1 if differs else 3)
        # A homepage that only this package (and its variants) and one app (and its
        # variants) share is good evidence too, e.g. vscode <-> com.visualstudio.code.
        home_app = _base_app(by_home.get(home, [])) if home else None
        if home_app is not None and home_owner.get(home) == pkg.attr:
            add(pkg, home_app, 2)

    result: dict[str, str] = {}
    taken: set[str] = set()
    for _priority, attr, app_id in sorted(pairs):
        if attr not in result and app_id not in taken:
            result[attr] = app_id
            taken.add(app_id)
    return result
