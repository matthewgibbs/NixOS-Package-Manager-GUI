"""The package catalog.

NixOS publishes a ``packages.json.br`` file for every channel release, which
describes every package in nixpkgs (name, version, description, license and
so on). We download it once, stream it into a local SQLite database and run
searches against that database, so searching is instant and works offline.
"""

from __future__ import annotations

import io
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Iterator, Sequence

CHANNEL_URL = "https://channels.nixos.org/{channel}/packages.json.br"
SCHEMA_VERSION = 5

NIXOS_PLATFORMS = ("x86_64-linux", "aarch64-linux", "i686-linux", "riscv64-linux", "armv7l-linux")

CHANNEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

# Package sets that hold libraries, plugins and language packages rather than
# applications. Search hides them unless asked, so "requests" or "hello" don't
# return dozens of near-identical entries.
LIBRARY_SET_RE = re.compile(
    r"^(python\d*Packages|python\d+|pypy\d*Packages|haskellPackages|haskell|rPackages|perl\d*Packages"
    r"|nodePackages\w*|ocamlPackages\w*|lua\d*Packages|luajitPackages|emacsPackages|vimPlugins"
    r"|rubyPackages\w*|php\d*Extensions|php\d*Packages|coqPackages\w*|idrisPackages|juliaPackages"
    r"|texlivePackages|beamPackages|beam\w*Packages|chickenPackages\w*|sbclPackages|eclPackages"
    r"|clispPackages|akkuPackages|elmPackages|octavePackages|tclPackages|typstPackages|rocmPackages\w*"
    r"|linuxPackages\w*|linuxKernel|dotnetCorePackages|qt\d+|libsForQt5|vdrPlugins|kodiPackages"
    r"|gimpPlugins|obs-studio-plugins|vscode-extensions|tree-sitter-grammars|androidenv|darwin"
    r"|pkgs\w+|haxePackages|dhallPackages|nimPackages|gnuradio\w*Packages|mpvScripts|hunspellDicts"
    r"|aspellDicts|wordpressPackages|fishPlugins|zshPlugins|tmuxPlugins|terraform-providers|nltk-data|lispPackages\w*)$"
)


def is_library(attr: str) -> bool:
    """Whether ``attr`` lives in a set of libraries or plugins (see LIBRARY_SET_RE)."""
    head, dot, _ = attr.partition(".")
    return bool(dot) and bool(LIBRARY_SET_RE.match(head))


ProgressCallback = Callable[[str, float | None], None]


def cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    path = Path(base) / "nix-packages-gui"
    path.mkdir(parents=True, exist_ok=True)
    return path


def detect_channel(version_output: str | None = None, today: time.struct_time | None = None) -> str:
    """Pick the channel that matches the running system.

    ``nixos-version`` prints something like ``25.11.20251201.abcdef (Xantusia)``.
    Pre-release versions (``26.05pre...``) mean the system follows unstable.
    A system built from a flake on unstable has no ``pre`` marker: it reports the
    next release (``27.05.20261215.abcdef``), which has no channel yet, so any
    version newer than the latest stable release also means unstable.
    Anything that isn't NixOS gets ``nixpkgs-unstable``.
    """
    if version_output is None:
        try:
            version_output = subprocess.run(
                ["nixos-version"], capture_output=True, text=True, timeout=5
            ).stdout
        except (OSError, subprocess.SubprocessError):
            version_output = ""
    match = re.match(r"\s*(\d+\.\d+)(pre)?", version_output or "")
    if not match:
        return "nixpkgs-unstable"
    if match.group(2):
        return "nixos-unstable"
    if _release_key(match.group(1)) > _release_key(latest_stable_channel(today)):
        return "nixos-unstable"
    return f"nixos-{match.group(1)}"


def _release_key(release: str) -> tuple[int, int]:
    """``"nixos-26.11"`` or ``"26.11"`` as ``(26, 11)``, for comparing releases."""
    year, month = release.removeprefix("nixos-").split(".")[:2]
    return int(year), int(month)


def normalize_channel(text: str) -> str:
    """Turn what people type into a channel name: ``unstable``, ``26.11`` or a full name."""
    text = text.strip().strip("/")
    if text.lower() == "unstable":
        return "nixos-unstable"
    if re.fullmatch(r"\d{2}\.\d{2}(-small)?", text):
        return f"nixos-{text}"
    return text


def latest_stable_channel(today: time.struct_time | None = None) -> str:
    """The newest stable NixOS release: YY.05 ships at the end of May, YY.11 at the end of November."""
    today = today or time.localtime()
    year = today.tm_year % 100
    if today.tm_mon == 12:
        return f"nixos-{year:02d}.11"
    if today.tm_mon >= 6:
        return f"nixos-{year:02d}.05"
    return f"nixos-{year - 1:02d}.11"


class ChannelNotFound(Exception):
    """channels.nixos.org has no package list for this channel."""

    def __init__(self, channel: str):
        super().__init__(
            f"There’s no package list for the channel “{channel}”. "
            f"Channels look like nixos-unstable, nixpkgs-unstable or {latest_stable_channel()}."
        )
        self.channel = channel


@dataclass
class Package:
    attr: str
    pname: str
    version: str
    description: str = ""
    long_description: str = ""
    homepage: str = ""
    license: str = ""
    unfree: bool = False
    broken: bool = False
    insecure: bool = False
    main_program: str = ""
    maintainers: list[str] = field(default_factory=list)
    platforms: list[str] = field(default_factory=list)
    position: str = ""
    # From Flathub's app catalogue, when this package is a known desktop app.
    app_id: str = ""
    app_name: str = ""
    app_summary: str = ""
    icon_url: str = ""
    screenshots: list[str] = field(default_factory=list)
    categories: list[str] = field(default_factory=list)
    origin: str = "nixpkgs"
    """"nixpkgs", or "flathub" for a Flathub app that nixpkgs doesn't have."""
    developer: str = ""

    @property
    def is_flatpak(self) -> bool:
        return self.origin == "flathub"

    @property
    def summary(self) -> str:
        """One line about the package: the app's own tagline if it has one."""
        return self.app_summary or self.description

    @property
    def display_name(self) -> str:
        """A friendly name: "Firefox", "mpv" rather than "mpv-with-scripts", "requests" not the full attr."""
        if self.app_name:
            return self.app_name
        short = self.attr.rsplit(".", 1)[-1]
        if not self.pname or (self.pname.lower().startswith(short.lower() + "-") and short):
            return short
        return self.pname

    @property
    def about(self) -> str:
        """The long description with nixpkgs' hard line wraps joined back into paragraphs."""
        paragraphs = re.split(r"\n\s*\n", self.long_description.strip())
        out = []
        for para in paragraphs:
            lines = [l.strip() for l in para.splitlines()]
            # Keep lists and indented blocks as they are; join ordinary wrapped prose.
            if any(l.startswith(("-", "*", "•")) or re.match(r"\d+[.)] ", l) for l in lines):
                out.append("\n".join(lines))
            else:
                out.append(" ".join(l for l in lines if l))
        return "\n\n".join(p for p in out if p)

    @property
    def source_url(self) -> str:
        if not self.position:
            return ""
        path, _, line = self.position.partition(":")
        url = f"https://github.com/NixOS/nixpkgs/blob/master/{path}"
        return f"{url}#L{line}" if line else url

    def supports(self, system: str) -> bool:
        return not self.platforms or system in self.platforms


def _as_list(value) -> list:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _license_text(lic) -> str:
    names = []
    for item in _as_list(lic):
        if isinstance(item, dict):
            names.append(item.get("spdxId") or item.get("fullName") or item.get("shortName") or "")
        elif isinstance(item, str):
            names.append(item)
    return ", ".join(n for n in names if n)


def _homepage(value) -> str:
    items = _as_list(value)
    return str(items[0]) if items else ""


def package_from_json(attr: str, data: dict) -> Package:
    meta = data.get("meta") or {}
    maintainers = []
    for m in _as_list(meta.get("maintainers")):
        if isinstance(m, dict):
            maintainers.append(m.get("name") or m.get("github") or "")
    platforms = [p for p in _as_list(meta.get("platforms")) if isinstance(p, str)]
    # The full list names dozens of exotic platforms; keep the ones NixOS runs on.
    if platforms:
        platforms = [p for p in platforms if p in NIXOS_PLATFORMS] or ["none"]
    return Package(
        attr=attr,
        pname=str(data.get("pname") or ""),
        version=str(data.get("version") or ""),
        description=str(meta.get("description") or "").strip(),
        long_description=str(meta.get("longDescription") or "").strip(),
        homepage=_homepage(meta.get("homepage")),
        license=_license_text(meta.get("license")),
        unfree=bool(meta.get("unfree")),
        broken=bool(meta.get("broken")),
        insecure=bool(meta.get("insecure")),
        main_program=str(meta.get("mainProgram") or ""),
        maintainers=[m for m in maintainers if m],
        platforms=platforms,
        position=str(meta.get("position") or ""),
    )


class _BrotliStream(io.RawIOBase):
    """A file-like object that decompresses a brotli stream as it is read."""

    def __init__(self, raw):
        import brotli

        self._raw = raw
        self._decompressor = brotli.Decompressor()
        self._buffer = b""

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        while not self._buffer:
            chunk = self._raw.read(1 << 16)
            if not chunk:
                return 0
            self._buffer = self._decompressor.process(chunk)
        n = min(len(buffer), len(self._buffer))
        buffer[:n] = self._buffer[:n]
        self._buffer = self._buffer[n:]
        return n


def open_brotli(raw) -> io.BufferedReader:
    return io.BufferedReader(_BrotliStream(raw), 1 << 20)


def iter_packages_json(stream) -> Iterator[Package]:
    """Yield packages from an uncompressed packages.json stream without loading it all."""
    import ijson

    for attr, data in ijson.kvitems(stream, "packages"):
        yield package_from_json(attr, data)


_APP_COLUMNS = "app_id, app_name, app_summary, icon_url, screenshots, categories, origin, developer"
# Every nixpkgs package (with its Flathub app data when matched), plus the Flathub
# apps that no package matched, which install as Flatpaks.
_ENTRIES_VIEW = """
CREATE VIEW entries AS
  SELECT p.attr, p.pname, p.version, p.description, p.long_description, p.homepage, p.license,
         p.unfree, p.broken, p.insecure, p.main_program, p.maintainers, p.platforms, p.position, p.library,
         a.app_id, a.app_name, a.app_summary, a.icon_url, a.screenshots, a.categories,
         'nixpkgs' AS origin, a.developer
    FROM packages p LEFT JOIN app_match m ON m.attr = p.attr LEFT JOIN apps a ON a.app_id = m.app_id
  UNION ALL
  SELECT 'flathub:' || a.app_id, a.app_id, a.version, a.app_summary, a.description, a.app_homepage,
         CASE WHEN a.license LIKE 'LicenseRef-proprietary%' THEN 'Proprietary' ELSE a.license END,
         a.proprietary, 0, 0, '', '[]', '[]', '', 0,
         a.app_id, a.app_name, a.app_summary, a.icon_url, a.screenshots, a.categories,
         'flathub', a.developer
    FROM apps a WHERE a.app_id NOT IN (SELECT app_id FROM app_match)
"""
_FROM = "entries"

_COLUMNS = (
    "attr, pname, version, description, long_description, homepage, license, "
    "unfree, broken, insecure, main_program, maintainers, platforms, position, library"
)


class Catalog:
    """Search over the nixpkgs package set, stored in SQLite."""

    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path else cache_dir() / "catalog.sqlite"
        self._db: sqlite3.Connection | None = None

    # -- database ---------------------------------------------------------

    @property
    def db(self) -> sqlite3.Connection:
        if self._db is None:
            self._db = sqlite3.connect(self.path, check_same_thread=False)
            self._db.row_factory = sqlite3.Row
        return self._db

    def close(self) -> None:
        if self._db is not None:
            self._db.close()
            self._db = None

    def is_ready(self) -> bool:
        if not self.path.exists():
            return False
        try:
            row = self.db.execute(
                "SELECT value FROM info WHERE key = 'schema'"
            ).fetchone()
        except sqlite3.DatabaseError:
            return False
        return bool(row) and int(row["value"]) == SCHEMA_VERSION

    def info(self, key: str) -> str | None:
        try:
            row = self.db.execute("SELECT value FROM info WHERE key = ?", (key,)).fetchone()
        except sqlite3.DatabaseError:
            return None
        return row["value"] if row else None

    def count(self) -> int:
        return self.db.execute("SELECT count(*) FROM packages").fetchone()[0]

    @staticmethod
    def _create_schema(db: sqlite3.Connection) -> None:
        db.executescript(
            """
            CREATE TABLE info (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE packages (
                attr TEXT PRIMARY KEY,
                pname TEXT, version TEXT, description TEXT, long_description TEXT,
                homepage TEXT, license TEXT,
                unfree INTEGER, broken INTEGER, insecure INTEGER,
                main_program TEXT, maintainers TEXT, platforms TEXT, position TEXT,
                library INTEGER
            );
            CREATE INDEX packages_pname ON packages (pname COLLATE NOCASE);
            CREATE TABLE apps (
                app_id TEXT PRIMARY KEY, app_name TEXT, app_summary TEXT, app_homepage TEXT,
                icon_url TEXT, screenshots TEXT, categories TEXT,
                description TEXT, license TEXT, developer TEXT, version TEXT, proprietary INTEGER
            );
            CREATE TABLE app_match (attr TEXT PRIMARY KEY, app_id TEXT);
            CREATE INDEX app_match_app ON app_match (app_id);
            CREATE TABLE ratings (key TEXT PRIMARY KEY, stars TEXT, total INTEGER);
            CREATE TABLE option_modules (path TEXT PRIMARY KEY, attr TEXT);
            CREATE TABLE options (path TEXT PRIMARY KEY, value INTEGER, description TEXT);
            """
        )
        db.executescript(_ENTRIES_VIEW)

    def build(self, packages: Iterable[Package], channel: str = "", progress: ProgressCallback | None = None) -> int:
        """Replace the database with the given packages. Returns how many were stored."""
        # The daily check runs as another process, so two refreshes can overlap: one file each.
        tmp = self.path.with_suffix(f".{os.getpid()}.tmp")
        for stale in self.path.parent.glob(f"{self.path.stem}*.tmp"):
            if stale == tmp or time.time() - stale.stat().st_mtime > 3600:
                stale.unlink(missing_ok=True)
        db = sqlite3.connect(tmp)
        self._create_schema(db)
        n = 0
        batch = []
        for pkg in packages:
            batch.append(
                (
                    pkg.attr, pkg.pname, pkg.version, pkg.description, pkg.long_description,
                    pkg.homepage, pkg.license, int(pkg.unfree), int(pkg.broken), int(pkg.insecure),
                    pkg.main_program, json.dumps(pkg.maintainers), json.dumps(pkg.platforms), pkg.position,
                    int(is_library(pkg.attr)),
                )
            )
            n += 1
            if len(batch) >= 5000:
                db.executemany(f"INSERT OR REPLACE INTO packages ({_COLUMNS}) VALUES ({','.join('?' * 15)})", batch)
                batch.clear()
                if progress:
                    progress(f"Indexed {n:,} packages", None)
        if batch:
            db.executemany(f"INSERT OR REPLACE INTO packages ({_COLUMNS}) VALUES ({','.join('?' * 15)})", batch)
        db.executemany(
            "INSERT INTO info (key, value) VALUES (?, ?)",
            [("schema", str(SCHEMA_VERSION)), ("channel", channel), ("updated", str(int(time.time())))],
        )
        db.commit()
        db.close()
        self.close()
        os.replace(tmp, self.path)
        return n

    def refresh(self, channel: str, progress: ProgressCallback | None = None) -> int:
        """Download the package list for ``channel`` and rebuild the database."""
        channel = normalize_channel(channel)
        if not CHANNEL_RE.match(channel):
            raise ValueError(f"Not a valid channel name: {channel!r}")
        url = CHANNEL_URL.format(channel=channel)
        if progress:
            progress(f"Downloading package list for {channel}", 0.0)
        with tempfile.TemporaryFile() as tmp:
            try:
                response = urllib.request.urlopen(url, timeout=60)
            except urllib.error.HTTPError as err:
                if err.code in (403, 404):
                    raise ChannelNotFound(channel) from err
                raise
            with response:
                total = int(response.headers.get("Content-Length") or 0)
                done = 0
                while chunk := response.read(1 << 16):
                    tmp.write(chunk)
                    done += len(chunk)
                    if progress and total:
                        progress(f"Downloading package list for {channel}", done / total)
            tmp.seek(0)
            if progress:
                progress("Indexing packages", None)
            count = self.build(iter_packages_json(open_brotli(tmp)), channel=channel, progress=progress)
        self.refresh_apps(progress)
        self.refresh_ratings(progress)
        self.refresh_options(channel, progress)
        return count

    def refresh_options(self, channel: str, progress: ProgressCallback | None = None) -> int:
        """Download the NixOS options for ``channel``. Failure only costs "Include additional config"."""
        from . import options

        if not channel.startswith("nixos-"):
            return 0  # nixpkgs channels have no options, and there is no NixOS to set them on
        if progress:
            progress("Getting NixOS options", None)
        try:
            modules, found = options.download(channel)
        except Exception as err:  # network or JSON trouble: keep going without
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO info VALUES ('options_error', ?)", (str(err),))
            return 0
        return self.set_options(modules, found)

    def set_options(self, modules, found) -> int:
        with self.db:
            self.db.execute("DELETE FROM option_modules")
            self.db.execute("DELETE FROM options")
            self.db.executemany("INSERT INTO option_modules VALUES (?, ?)", [(m.path, m.attr) for m in modules])
            self.db.executemany("INSERT OR REPLACE INTO options VALUES (?, ?, ?)",
                                [(o.path, int(o.default), o.description) for o in found])
        return len(modules)

    def additional_config(self, pkg: "Package"):
        """The NixOS options that go with a package (an options.AdditionalConfig), or None."""
        from . import options

        if pkg.is_flatpak or is_library(pkg.attr):
            return None
        special = options.SPECIAL.get(pkg.attr, options.Special())
        rows = self.db.execute("SELECT path, attr FROM option_modules").fetchall()
        module = options.best_module([options.Module(r["path"], r["attr"]) for r in rows], pkg.attr, (pkg.attr, pkg.pname))
        if module is None:
            return None
        found = self.db.execute(
            f"SELECT path, value, description FROM options WHERE path LIKE ? ESCAPE '\\'"
            f" OR path IN ({','.join('?' * len(special.also))})",
            [_escape_like(module.path) + ".%", *special.also],
        ).fetchall()
        return options.build(module, [options.Option(r["path"], bool(r["value"]), r["description"]) for r in found], pkg.attr)

    def attr_for(self, pname: str, version: str) -> str:
        """The attribute of an installed package, from the name and version in its store path."""
        rows = self.db.execute(
            "SELECT attr, version FROM packages WHERE pname = ? COLLATE NOCASE AND library = 0"
            " ORDER BY version = ? DESC, attr = ? DESC, instr(attr, '.') > 0, length(attr), attr LIMIT 1",
            (pname, version, pname),
        ).fetchall()
        return rows[0]["attr"] if rows else ""

    def refresh_ratings(self, progress: ProgressCallback | None = None, url: str | None = None) -> int:
        """Download star ratings from ODRS. Failure only costs the stars."""
        from . import odrs

        if progress:
            progress("Getting ratings", None)
        try:
            ratings = odrs.download_ratings(url or odrs.RATINGS_URL)
        except Exception as err:  # network or JSON trouble: keep going without
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO info VALUES ('ratings_error', ?)", (str(err),))
            return 0
        return self.set_ratings(ratings)

    def set_ratings(self, ratings) -> int:
        with self.db:
            self.db.execute("DELETE FROM ratings")
            self.db.executemany(
                "INSERT OR REPLACE INTO ratings VALUES (?, ?, ?)",
                [(key, json.dumps(stars), total) for key, stars, total in ratings],
            )
        return len(ratings)

    def rating(self, pkg: "Package"):
        """The ODRS rating for a package, from whichever of its ids has the most ratings."""
        return self.ratings([pkg]).get(pkg.attr)

    def ratings(self, packages: Iterable["Package"]) -> dict:
        """The ratings of several packages, by attribute. Packages without one are left out."""
        from .odrs import MIN_RATINGS, Rating, candidate_keys

        # Only rate known desktop apps; CLI names collide too easily.
        keys = {
            pkg.attr: candidate_keys(pkg.app_id, pkg.main_program, pkg.pname if not pkg.is_flatpak else "")
            for pkg in packages if pkg.app_id
        }
        wanted = sorted({key for candidates in keys.values() for key in candidates})
        rows: dict[str, sqlite3.Row] = {}
        try:
            for i in range(0, len(wanted), 500):  # SQLite limits how many parameters one query takes
                part = wanted[i:i + 500]
                rows.update((r["key"], r) for r in self.db.execute(
                    f"SELECT key, stars, total FROM ratings WHERE key IN ({','.join('?' * len(part))})", part))
        except sqlite3.DatabaseError:
            return {}
        result = {}
        for attr, candidates in keys.items():
            found = [rows[key] for key in candidates if key in rows]
            if not found:
                continue
            best = max(found, key=lambda r: r["total"])
            rating = Rating(stars=json.loads(best["stars"]), total=best["total"])
            if sum(rating.stars) >= MIN_RATINGS:
                result[attr] = rating
        return result

    def refresh_apps(self, progress: ProgressCallback | None = None, url: str | None = None) -> int:
        """Download Flathub's app catalogue and match it. Failure only costs icons."""
        from . import appstream

        if progress:
            progress("Getting app icons and categories", None)
        try:
            apps = appstream.download_apps(url or appstream.APPSTREAM_URL)
        except Exception as err:  # network, gzip or XML trouble: keep going without
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO info VALUES ('apps_error', ?)", (str(err),))
            return 0
        return self.set_apps(apps)

    # -- queries ----------------------------------------------------------

    @staticmethod
    def _row_to_package(row: sqlite3.Row) -> Package:
        return Package(
            attr=row["attr"], pname=row["pname"], version=row["version"],
            description=row["description"], long_description=row["long_description"],
            homepage=row["homepage"], license=row["license"],
            unfree=bool(row["unfree"]), broken=bool(row["broken"]), insecure=bool(row["insecure"]),
            main_program=row["main_program"],
            maintainers=json.loads(row["maintainers"] or "[]"),
            platforms=json.loads(row["platforms"] or "[]"),
            position=row["position"],
            app_id=row["app_id"] or "",
            app_name=row["app_name"] or "",
            app_summary=row["app_summary"] or "",
            icon_url=row["icon_url"] or "",
            screenshots=json.loads(row["screenshots"] or "[]"),
            categories=json.loads(row["categories"] or "[]"),
            origin=row["origin"] or "nixpkgs",
            developer=row["developer"] or "",
        )

    def _select(self, where: str, params: Sequence = (), tail: str = "") -> list[Package]:
        sql = f"SELECT {_COLUMNS}, {_APP_COLUMNS} FROM {_FROM} WHERE {where} {tail}"
        return [self._row_to_package(r) for r in self.db.execute(sql, list(params)).fetchall()]

    def get(self, attr: str) -> Package | None:
        found = self._select("attr = ?", [attr])
        return found[0] if found else None

    def app_count(self) -> int:
        try:
            return self.db.execute("SELECT count(*) FROM apps").fetchone()[0]
        except sqlite3.DatabaseError:
            return 0

    def in_category(self, key: str, limit: int = 5000, flathub: bool = True) -> list[Package]:
        """Desktop apps in one of appstream.CATEGORIES, alphabetically."""
        return self._select(
            f"categories LIKE ? AND broken = 0 {'' if flathub else 'AND origin = ' + repr('nixpkgs')}", [f'%"{key}"%'],
            "ORDER BY lower(app_name), origin = 'flathub', length(attr) LIMIT " + str(int(limit)),
        )

    def set_apps(self, apps: list) -> int:
        """Store Flathub app data and match it to packages. Returns how many matched."""
        from .appstream import _Candidate, match_apps

        rows = [
            _Candidate(r["attr"], r["pname"] or "", r["homepage"] or "")
            for r in self.db.execute("SELECT attr, pname, homepage FROM packages WHERE library = 0")
        ]
        matches = match_apps(rows, apps)
        with self.db:
            self.db.execute("DELETE FROM apps")
            self.db.execute("DELETE FROM app_match")
            # Keep every app: the unmatched ones can be installed from Flathub.
            self.db.executemany(
                "INSERT OR REPLACE INTO apps VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (a.app_id, a.name, a.summary, a.homepage, a.icon_url,
                     json.dumps(a.screenshots), json.dumps(a.categories),
                     a.description, a.license, a.developer, a.version, int(a.proprietary))
                    for a in apps
                ],
            )
            self.db.executemany("INSERT INTO app_match VALUES (?, ?)", list(matches.items()))
            self.db.execute("INSERT OR REPLACE INTO info VALUES ('apps_updated', ?)", (str(int(time.time())),))
        return len(matches)

    def search(self, query: str, limit: int = 200, include_libraries: bool = False, flathub: bool = True) -> list[Package]:
        """Find packages whose name, attribute or description contain every word of ``query``,
        or whose command is ``query`` (``rg`` finds ripgrep).

        Results are ranked: exact name and command matches first, then names that start with
        the query, then names that contain it, then description matches. Top-level
        attributes (``firefox``) come before nested ones (``python3Packages.foo``).
        """
        words = [w for w in query.lower().split() if w]
        if not words:
            return []
        like = [f"%{_escape_like(w)}%" for w in words]
        where = " AND ".join(
            "(lower(attr) LIKE ? ESCAPE '\\' OR lower(pname) LIKE ? ESCAPE '\\' OR lower(description) LIKE ? ESCAPE '\\'"
            " OR lower(app_name) LIKE ? ESCAPE '\\')"
            for _ in words
        )
        params: list = []
        for pattern in like:
            params += [pattern, pattern, pattern, pattern]
        q = " ".join(words)
        qe = _escape_like(q)
        rank = """
            CASE
              WHEN lower(pname) = ? OR lower(attr) = ? OR lower(attr) LIKE ? ESCAPE '\\' OR lower(app_name) = ?
                OR lower(main_program) = ? THEN 0
              WHEN lower(pname) LIKE ? ESCAPE '\\' OR lower(attr) LIKE ? ESCAPE '\\' THEN 1
              WHEN lower(pname) LIKE ? ESCAPE '\\' OR lower(attr) LIKE ? ESCAPE '\\' THEN 2
              ELSE 3
            END
        """
        params_rank = [q, q, f"%.{qe}", q, q, f"{qe}%", f"{qe}%", f"%{qe}%", f"%{qe}%"]
        params = [*params, q]
        # For several words, prefer packages whose name contains more of them.
        words_in_name = " + ".join("(lower(attr) LIKE ? ESCAPE '\\')" for _ in words)
        params_rank += like
        # Known desktop apps come before command-line tools within each tier.
        # Flathub-only apps follow nixpkgs packages of the same rank.
        filters = ("" if include_libraries else " AND library = 0") + ("" if flathub else " AND origin = 'nixpkgs'")
        return self._select(
            f"(({where}) OR lower(main_program) = ?){filters}",
            params + params_rank + [limit],
            f"ORDER BY {rank}, app_id IS NULL, origin = 'flathub', {words_in_name} DESC, instr(attr, '.') > 0, broken, length(attr), attr LIMIT ?",
        )


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def group_results(results: list[Package]) -> list[tuple[Package, list[Package]]]:
    """Group results that share a name and description (like minecraft-server at ten versions),
    keeping the best-ranked one in front and the rest behind it, in rank order."""
    groups: dict[tuple[str, str], tuple[Package, list[Package]]] = {}
    order: list[tuple[Package, list[Package]]] = []
    for pkg in results:
        key = (pkg.display_name.lower(), (pkg.summary or "").lower())
        if pkg.is_flatpak or key not in groups:
            entry = (pkg, [])
            if not pkg.is_flatpak:
                groups[key] = entry
            order.append(entry)
        else:
            groups[key][1].append(pkg)
    return order
