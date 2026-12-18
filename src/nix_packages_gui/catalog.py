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
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Iterator

CHANNEL_URL = "https://channels.nixos.org/{channel}/packages.json.br"
SCHEMA_VERSION = 2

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


def detect_channel(version_output: str | None = None) -> str:
    """Pick the channel that matches the running system.

    ``nixos-version`` prints something like ``25.11.20251201.abcdef (Xantusia)``.
    Pre-release versions (``26.05pre...``) mean the system follows unstable.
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
    return f"nixos-{match.group(1)}"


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

    @property
    def display_name(self) -> str:
        """A friendly name: "mpv" rather than "mpv-with-scripts", "requests" not the full attr."""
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


def iter_packages_json(stream) -> Iterator[Package]:
    """Yield packages from an uncompressed packages.json stream without loading it all."""
    import ijson

    for attr, data in ijson.kvitems(stream, "packages"):
        yield package_from_json(attr, data)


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
            """
        )

    def build(self, packages: Iterable[Package], channel: str = "", progress: ProgressCallback | None = None) -> int:
        """Replace the database with the given packages. Returns how many were stored."""
        tmp = self.path.with_suffix(".tmp")
        tmp.unlink(missing_ok=True)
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
        if not CHANNEL_RE.match(channel):
            raise ValueError(f"Not a valid channel name: {channel!r}")
        url = CHANNEL_URL.format(channel=channel)
        if progress:
            progress(f"Downloading package list for {channel}", 0.0)
        with tempfile.TemporaryFile() as tmp:
            with urllib.request.urlopen(url, timeout=60) as response:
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
            stream = io.BufferedReader(_BrotliStream(tmp), 1 << 20)
            return self.build(iter_packages_json(stream), channel=channel, progress=progress)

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
        )

    def get(self, attr: str) -> Package | None:
        row = self.db.execute(f"SELECT {_COLUMNS} FROM packages WHERE attr = ?", (attr,)).fetchone()
        return self._row_to_package(row) if row else None

    def search(self, query: str, limit: int = 200, include_libraries: bool = False) -> list[Package]:
        """Find packages whose name, attribute or description contain every word of ``query``.

        Results are ranked: exact name matches first, then names that start with
        the query, then names that contain it, then description matches. Top-level
        attributes (``firefox``) come before nested ones (``python3Packages.foo``).
        """
        words = [w for w in query.lower().split() if w]
        if not words:
            return []
        like = [f"%{_escape_like(w)}%" for w in words]
        where = " AND ".join(
            "(lower(attr) LIKE ? ESCAPE '\\' OR lower(pname) LIKE ? ESCAPE '\\' OR lower(description) LIKE ? ESCAPE '\\')"
            for _ in words
        )
        params: list = []
        for pattern in like:
            params += [pattern, pattern, pattern]
        q = " ".join(words)
        qe = _escape_like(q)
        rank = """
            CASE
              WHEN lower(pname) = ? OR lower(attr) = ? OR lower(attr) LIKE ? ESCAPE '\\' THEN 0
              WHEN lower(pname) LIKE ? ESCAPE '\\' OR lower(attr) LIKE ? ESCAPE '\\' THEN 1
              WHEN lower(pname) LIKE ? ESCAPE '\\' OR lower(attr) LIKE ? ESCAPE '\\' THEN 2
              ELSE 3
            END
        """
        params_rank = [q, q, f"%.{qe}", f"{qe}%", f"{qe}%", f"%{qe}%", f"%{qe}%"]
        # For several words, prefer packages whose name contains more of them.
        words_in_name = " + ".join("(lower(attr) LIKE ? ESCAPE '\\')" for _ in words)
        params_rank += like
        sql = f"""
            SELECT {_COLUMNS} FROM packages
            WHERE {where} {"" if include_libraries else "AND library = 0"}
            ORDER BY {rank}, {words_in_name} DESC, instr(attr, '.') > 0, broken, length(attr), attr
            LIMIT ?
        """
        rows = self.db.execute(sql, params + params_rank + [limit]).fetchall()
        return [self._row_to_package(r) for r in rows]


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
