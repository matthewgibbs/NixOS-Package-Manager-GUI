"""Packages installed by the user's own NixOS or Home Manager configuration.

The app only manages the packages in its own file, but people have more than
that installed. NixOS links everything in ``environment.systemPackages``
(including what modules add) into one store path, so the packages are that
path's direct references. The same goes for ``users.users.<name>.packages``
and Home Manager. These are shown for information: the app can't remove them,
because the configuration they come from isn't its own.
"""

from __future__ import annotations

import getpass
import os
import re
import subprocess
from pathlib import Path
from typing import Callable, Iterable

from .backends import STORE_PATH_RE, InstalledPackage

SYSTEM_ENV = "/run/current-system/sw"
SOURCE = "config"

# Outputs of a package other than its main one: "-man" in cowsay-3.8.4-man.
_OUTPUT_RE = re.compile(r"-(man|doc|devdoc|info|dev|lib|out|debug|static|terminfo|locale)$")
_NAME_RE = re.compile(r"^(?P<pname>.+?)-(?P<version>\d[^-]*(?:-(?:unstable-)?\d[^-]*)*)$")


def split_store_path(path: str) -> tuple[str, str]:
    """``/nix/store/<hash>-firefox-130.0-man`` -> ``("firefox", "130.0")``. No version gives ``""``."""
    name = os.path.basename(path)[33:]
    name = _OUTPUT_RE.sub("", name)
    match = _NAME_RE.match(name)
    return (match["pname"], match["version"]) if match else (name, "")


def environments(system: bool, home: bool, system_env: str = SYSTEM_ENV) -> list[str]:
    paths = []
    if system:
        paths += [system_env, f"/etc/profiles/per-user/{getpass.getuser()}"]
    if home:
        paths.append(os.path.expanduser("~/.local/state/home-manager/gcroots/current-home/home-path"))
    real = [os.path.realpath(p) for p in paths if os.path.exists(p)]
    return [p for p in dict.fromkeys(real) if STORE_PATH_RE.match(p)]


def references(path: str) -> list[str]:
    try:
        proc = subprocess.run(["nix-store", "--query", "--references", path], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return []
    return [line for line in proc.stdout.splitlines() if STORE_PATH_RE.match(line)] if proc.returncode == 0 else []


def is_desktop_app(path: str) -> bool:
    try:
        return any(entry.suffix == ".desktop" for entry in Path(path, "share/applications").iterdir())
    except OSError:
        return False


def configured_packages(store_paths: Iterable[str], lookup: Callable[[str, str], str],
                        managed: Iterable[str] = ()) -> list[InstalledPackage]:
    """Turn store paths into packages.

    ``lookup(pname, version)`` finds the nixpkgs attribute. ``managed`` holds the
    attributes the app installed itself, which are listed elsewhere.
    """
    skip = set(managed)
    found: dict[tuple[str, str], InstalledPackage] = {}
    for path in store_paths:
        pname, version = split_store_path(path)
        if (pname, version) in found:
            found[pname, version].store_paths.append(path)
            continue
        attr = lookup(pname, version) if version else ""
        # Without a match, only programs are worth listing: the rest is configuration glue.
        if attr in skip or (not attr and not (version and os.path.isdir(os.path.join(path, "bin")))):
            continue
        found[pname, version] = InstalledPackage(
            name=pname, attr=attr, store_paths=[path], source=SOURCE, known_version=version)
    return list(found.values())
