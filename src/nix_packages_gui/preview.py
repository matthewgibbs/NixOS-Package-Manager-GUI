"""What an install or update would do, worked out before doing it.

Nix can say what it would download and build without doing either
(``--dry-run``). Comparing that with what is installed now shows which
versions change. Nothing here needs root or changes any file: a system update
is previewed by building the configuration against the newest inputs without
writing ``flake.lock``.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Sequence

from .backends import STORE_PATH_RE, FLAKE_HOST_RE, ProfileBackend, is_newer, run_command, version_key
from .history import ANSI_RE, format_size
from .inventory import split_store_path

FLAKES = ["--extra-experimental-features", "nix-command flakes"]

_FETCH_RE = re.compile(
    r"^(?:this path|these \d+ paths) will be fetched \(([\d.]+) (\w+) download, ([\d.]+) (\w+) unpacked\):")
_BUILD_RE = re.compile(r"^(?:this derivation|these \d+ derivations) will be built:")
_UNITS = {"B": 1, "KiB": 1 << 10, "MiB": 1 << 20, "GiB": 1 << 30, "TiB": 1 << 40}


@dataclass
class Preview:
    download: int = 0
    unpacked: int = 0
    fetched: list[str] = field(default_factory=list)
    built: list[str] = field(default_factory=list)
    changes: list[str] = field(default_factory=list)
    """Version changes, like "firefox 130.0 → 131.0"."""
    approximate: bool = False

    @property
    def text(self) -> str:
        about = "about " if self.approximate else ""
        parts = []
        if self.fetched:
            parts.append(f"Downloads {about}{format_size(self.download)} and uses {format_size(self.unpacked)} of disk space.")
        if self.built:
            n = len(self.built)
            parts.append(f"Builds {n} item{'s' if n != 1 else ''} on this computer, which can take a while.")
        return " ".join(parts) or "Nothing to download: everything it needs is already here."


def _size(number: str, unit: str) -> int:
    return int(float(number) * _UNITS.get(unit, 1))


def parse_dry_run(text: str) -> Preview:
    """Read ``nix build --dry-run`` output."""
    preview = Preview()
    section: list[str] | None = None
    for raw in ANSI_RE.sub("", text).splitlines():
        line = raw.strip()
        if match := _FETCH_RE.match(line):
            preview.download += _size(match[1], match[2])
            preview.unpacked += _size(match[3], match[4])
            section = preview.fetched
        elif _BUILD_RE.match(line):
            section = preview.built
        elif section is not None and STORE_PATH_RE.match(line):
            section.append(line)
        else:
            section = None
    return preview


def closure(path: str) -> list[str]:
    """Every store path that ``path`` needs."""
    try:
        proc = subprocess.run(["nix-store", "--query", "--requisites", path], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return []
    return proc.stdout.split() if proc.returncode == 0 else []


def version_changes(new: Iterable[str], current: Iterable[str]) -> list[str]:
    """Packages whose version in ``new`` differs from every version in ``current``.

    ``new`` can hold derivations to build (``.drv``). Many of those are glue that happens
    to share a package's name, so they only count when the version goes up.
    """
    old: dict[str, set[str]] = {}
    for path in current:
        pname, version = split_store_path(path)
        if version:
            old.setdefault(pname, set()).add(version)
    changes = {}
    for path in new:
        pname, version = split_store_path(path.removesuffix(".drv"))
        if not version or pname not in old or version in old[pname]:
            continue
        latest = max(old[pname], key=version_key)
        if not path.endswith(".drv") or is_newer(version, latest):
            changes[pname] = f"{pname} {latest} → {version}"
    return [changes[name] for name in sorted(changes, key=str.lower)]


class PreviewFailed(Exception):
    pass


def dry_run(argv: Sequence[str], env: dict[str, str] | None = None) -> Preview:
    lines: list[str] = []
    if run_command(argv, lines.append, env) != 0:
        errors = [line.strip() for line in lines if "error:" in line]
        raise PreviewFailed(errors[-1] if errors else "Nix couldn’t work it out")
    return parse_dry_run("\n".join(lines))


# -- the commands -----------------------------------------------------------------


def packages_command(profile: ProfileBackend, wanted: Sequence[tuple[str, str | None]], allow_unfree: bool = False,
                     allow_insecure: bool = False, refresh: bool = False) -> tuple[list[str], dict[str, str]]:
    """Dry-run ``(attr, flake)`` pairs."""
    argv = [profile.nix, *FLAKES, "build", "--dry-run", "--no-link"]
    if refresh:
        argv.append("--refresh")
    argv += [profile._installable(attr, flake) for attr, flake in wanted]
    return argv, ProfileBackend._allow(argv, allow_unfree, allow_insecure)


def system_update_command(config_dir: Path, flake_host: str, channel: str, nix: str = "nix") -> list[str]:
    """Dry-run the whole system with the newest inputs, leaving flake.lock alone."""
    if (config_dir / "flake.nix").exists():
        host = flake_host or os.uname().nodename
        if not FLAKE_HOST_RE.match(host):
            raise PreviewFailed(f"Not a valid host name: {host!r}")
        return [nix, *FLAKES, "build", "--dry-run", "--no-link", "--recreate-lock-file", "--no-write-lock-file",
                f'{config_dir}#nixosConfigurations."{host}".config.system.build.toplevel']
    return ["nix-build", "<nixpkgs/nixos>", "--attr", "system", "--dry-run", "--no-out-link",
            "-I", f"nixpkgs=https://channels.nixos.org/{channel}/nixexprs.tar.xz",
            "-I", f"nixos-config={config_dir / 'configuration.nix'}"]
