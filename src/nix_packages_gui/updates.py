"""Finding updates, and checking for them in the background.

``nix-packages-gui --check-updates`` refreshes the package list when it is
more than a day old, compares it with what is installed and shows a desktop
notification when there is something new. A systemd user timer runs it once
a day; Preferences can turn that on, or the NixOS module option
``programs.nix-packages-gui.updateNotifications.enable``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Iterable

from . import APP_ID, APP_NAME
from .backends import InstalledPackage, is_newer, system_store_path

TIMER_NAME = "nix-packages-gui-updates"
ONE_DAY = 24 * 3600


def find_updates(items: Iterable[InstalledPackage], lookup, default_flake: str = "nixpkgs",
                 flatpak_updates: dict[str, str] | None = None,
                 held: dict[str, list[str]] | None = None) -> dict[tuple[str, str], str]:
    """(source, attr) -> newer version, for every installed package with an update.

    ``held`` has the updates that turned out not to be available yet (see :func:`hold`).
    Packages from the user's own configuration are left out: they update with the system.
    """
    updates: dict[tuple[str, str], str] = {}
    for item in items:
        if item.source == "flatpak":
            if flatpak_updates and item.attr in flatpak_updates:
                updates[(item.source, item.attr)] = flatpak_updates[item.attr]
            continue
        if not item.attr or item.source == "config":
            continue
        # A package installed from another channel (unstable) can't be compared with our list.
        if item.origin and not _same_flake(item.origin, default_flake):
            continue
        pkg = lookup(item.attr)
        if pkg is not None and is_newer(pkg.version, item.version) and not is_held(held, item, pkg.version):
            updates[(item.source, item.attr)] = pkg.version
    return updates


# -- updates that aren't available yet ---------------------------------------------
#
# The package list follows the channel, but `nix profile` installs from the
# nixpkgs that the system was built with, which can be older. "Update" then
# succeeds and changes nothing. We remember such updates, so the app can say that
# the system has to be updated first instead of offering them again and again.


def held_path() -> Path:
    from .catalog import cache_dir

    return cache_dir() / "held-updates.json"


def load_held(path: Path | None = None) -> dict[str, list[str]]:
    """Attribute -> [installed version, version offered]."""
    try:
        data = json.loads((path or held_path()).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def is_held(held: dict[str, list[str]] | None, item: InstalledPackage, offered: str) -> bool:
    return item.source == "profile" and (held or {}).get(item.attr) == [item.version, offered]


def hold(tried: dict[str, tuple[str, str]], after: Iterable[InstalledPackage], path: Path | None = None) -> list[str]:
    """Remember which updates changed nothing, and return their attributes.

    ``tried`` maps each attribute to its version before the update and the version offered.
    """
    versions = {item.attr: item.version for item in after}
    unchanged = [attr for attr, (before, _offered) in tried.items() if versions.get(attr) == before]
    held = {attr: pair for attr, pair in load_held(path).items() if attr not in tried}
    held.update({attr: list(tried[attr]) for attr in unchanged})
    (path or held_path()).write_text(json.dumps(held))
    return unchanged


def unchanged_message(names: list[str], tried: int, on_nixos: bool) -> str:
    """What to say when ``nix profile upgrade`` worked but some packages stayed as they were."""
    if len(names) == 1:
        what = f"{names[0]} hasn’t changed"
    else:
        what = "Nothing has changed" if len(names) == tried else f"{len(names)} of {tried} packages haven’t changed"
    why = "your system’s nixpkgs is older. Update the system first" if on_nixos else "your nixpkgs is older than the package list"
    return f"{what}: {why}."


def release_all(path: Path | None = None) -> None:
    """After a system update every update is worth trying again."""
    (path or held_path()).unlink(missing_ok=True)


def _same_flake(origin: str, flake: str) -> bool:
    origin = origin.split("#", 1)[0]
    return origin in (flake, f"flake:{flake}")


def user_unit_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return Path(base) / "systemd" / "user"


def executable() -> str:
    """A path to this program that stays valid across upgrades (not a /nix/store path)."""
    found = shutil.which("nix-packages-gui")
    return found or os.path.abspath(sys.argv[0])


def unit_files(exe: str) -> dict[str, str]:
    path = "%h/.nix-profile/bin:/etc/profiles/per-user/%u/bin:/run/current-system/sw/bin:/nix/var/nix/profiles/default/bin"
    return {
        f"{TIMER_NAME}.service": (
            "[Unit]\n"
            f"Description=Check for package updates ({APP_NAME})\n\n"
            "[Service]\n"
            "Type=oneshot\n"
            f"Environment=PATH={path}\n"
            f"ExecStart={exe} --check-updates\n"
        ),
        f"{TIMER_NAME}.timer": (
            "[Unit]\n"
            f"Description=Daily check for package updates ({APP_NAME})\n\n"
            "[Timer]\n"
            "OnCalendar=daily\n"
            "Persistent=true\n"
            "RandomizedDelaySec=1h\n\n"
            "[Install]\n"
            "WantedBy=timers.target\n"
        ),
    }


def managed_by_system() -> bool:
    """Whether the NixOS module already set up the timer for every user."""
    return Path(f"/etc/systemd/user/{TIMER_NAME}.timer").exists()


def timer_enabled(unit_dir: Path | None = None) -> bool:
    return ((unit_dir or user_unit_dir()) / f"{TIMER_NAME}.timer").exists()


def _systemctl(*args: str) -> int:
    try:
        return subprocess.run(["systemctl", "--user", *args], capture_output=True, timeout=30).returncode
    except (OSError, subprocess.SubprocessError):
        return 1


def enable_timer(unit_dir: Path | None = None, exe: str | None = None, systemctl=_systemctl) -> None:
    unit_dir = unit_dir or user_unit_dir()
    unit_dir.mkdir(parents=True, exist_ok=True)
    for name, text in unit_files(exe or executable()).items():
        (unit_dir / name).write_text(text)
    systemctl("daemon-reload")
    systemctl("enable", "--now", f"{TIMER_NAME}.timer")


def disable_timer(unit_dir: Path | None = None, systemctl=_systemctl) -> None:
    unit_dir = unit_dir or user_unit_dir()
    systemctl("disable", "--now", f"{TIMER_NAME}.timer")
    for name in unit_files("").keys():
        (unit_dir / name).unlink(missing_ok=True)
    systemctl("daemon-reload")


def notify(title: str, body: str) -> bool:
    """Show a desktop notification over D-Bus."""
    try:
        from gi.repository import Gio, GLib

        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        bus.call_sync(
            "org.freedesktop.Notifications", "/org/freedesktop/Notifications",
            "org.freedesktop.Notifications", "Notify",
            GLib.Variant("(susssasa{sv}i)", (
                APP_NAME, 0, APP_ID, title, body, [],
                {"desktop-entry": GLib.Variant("s", APP_ID)}, -1,
            )),
            GLib.VariantType("(u)"), Gio.DBusCallFlags.NONE, -1, None,
        )
        return True
    except Exception as err:  # no session bus or no notification daemon
        print(f"Could not show a notification: {err}", file=sys.stderr)
        return False


def summary(updates: dict[tuple[str, str], str], names: dict[str, str]) -> tuple[str, str]:
    n = len(updates)
    title = f"{n} update{'s' if n != 1 else ''} available"
    shown = sorted({names.get(attr, attr.removeprefix("flathub:")) for (_s, attr) in updates}, key=str.lower)
    body = ", ".join(shown[:5]) + (f" and {len(shown) - 5} more" if len(shown) > 5 else "")
    return title, body + ". Open Nix Packages to install them."


def check(notify_fn=notify, now: float | None = None) -> int:
    """Refresh the catalog if needed, look for updates and notify about new ones."""
    from .backends import HomeManagerBackend, ProfileBackend, SystemBackend
    from .catalog import Catalog, cache_dir, detect_channel
    from .flatpak import FlatpakBackend
    from .settings import Settings

    now = now or time.time()
    settings = Settings.load()
    catalog = Catalog()
    updated = int(catalog.info("updated") or 0) if catalog.is_ready() else 0
    if now - updated > ONE_DAY:
        try:
            catalog.refresh(settings.channel or detect_channel())
            catalog.close()
        except Exception as err:
            print(f"Could not refresh the package list: {err}", file=sys.stderr)
            if not catalog.is_ready():
                return 1

    profile = ProfileBackend(flake=settings.flake)
    items = profile.list_installed()
    if SystemBackend.available():
        system = SystemBackend(config_dir=Path(settings.system_config_dir), flake_host=settings.flake_host)
        items += system.list_installed()
    if HomeManagerBackend.available():
        home = HomeManagerBackend()
        home.configure(settings.home_manager_dir)
        items += home.list_installed()
    names: dict[str, str] = {}
    for item in items:
        pkg = catalog.get(item.attr) if item.attr else None
        if pkg is not None:
            names[item.attr] = pkg.display_name
            if not item.store_paths and item.source in ("system", "home"):
                sw = HomeManagerBackend.bin_dir() if item.source == "home" else "/run/current-system/sw/bin"
                path = system_store_path(pkg.main_program, sw) if sw else ""
                item.store_paths = [path] if path else []
    flatpak = FlatpakBackend()
    flatpak_items = flatpak.list_installed()
    items += flatpak_items
    updates = find_updates(items, catalog.get, settings.flake, flatpak.updates() if flatpak_items else None, load_held())

    state = cache_dir() / "notified-updates.json"
    try:
        seen = {tuple(k) for k in json.loads(state.read_text())}
    except (OSError, ValueError, TypeError):
        seen = set()
    current = {(s, a, v) for (s, a), v in updates.items()}
    print(f"{len(updates)} update(s) available.")
    if current - seen:
        title, body = summary(updates, names)
        notify_fn(title, body)
    state.write_text(json.dumps(sorted(current)))
    return 0
