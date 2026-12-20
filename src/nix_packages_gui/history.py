"""Past versions to roll back to, and disk space used by the Nix store.

Nix never changes a profile in place: every install, removal or rebuild
makes a new numbered version (a "generation") and keeps the old ones, so going
back is instant. Old versions also keep their files on disk until garbage
collection deletes them, which is what the storage section is for.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .backends import LineCallback, ProgressCallback, run_command

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
PROFILES_DIR = Path("/nix/var/nix/profiles")


@dataclass
class Generation:
    number: int
    date: float
    """Seconds since the epoch."""
    current: bool = False
    label: str = ""
    """NixOS version for a system generation."""
    changes: list[str] = field(default_factory=list)
    """What changed, for profile versions: "Added cowsay 3.8.4"."""
    path: str = ""


def _link_number(name: str, prefix: str) -> int | None:
    match = re.fullmatch(re.escape(prefix) + r"-(\d+)-link", name)
    return int(match.group(1)) if match else None


def list_links(profile: Path) -> list[Generation]:
    """Generations of any Nix profile, from its ``<profile>-N-link`` symlinks."""
    result = []
    try:
        current = os.readlink(profile)
    except OSError:
        current = ""
    current = os.path.basename(current)
    try:
        entries = list(profile.parent.iterdir())
    except OSError:
        return []
    for entry in entries:
        number = _link_number(entry.name, profile.name)
        if number is None:
            continue
        try:
            date = entry.lstat().st_mtime
            target = os.readlink(entry)
        except OSError:
            continue
        result.append(Generation(number=number, date=date, current=entry.name == current, path=target))
    return sorted(result, key=lambda g: g.number, reverse=True)


def list_system_generations(profiles_dir: Path = PROFILES_DIR) -> list[Generation]:
    """NixOS system generations, newest first, labelled with their NixOS version."""
    generations = list_links(profiles_dir / "system")
    for gen in generations:
        try:
            gen.label = (Path(gen.path) / "nixos-version").read_text().strip()
        except OSError:
            gen.label = ""
    return generations


def user_profile() -> Path | None:
    """The symlink that ``nix profile`` switches between versions of."""
    link = Path(os.path.expanduser("~/.nix-profile"))
    try:
        target = Path(os.readlink(link))
    except OSError:
        return None
    if not target.is_absolute():
        target = link.parent / target
    return target


_CHANGE_RE = re.compile(r"^\s+(?P<name>.+?): (?P<old>.+?) -> (?P<new>.+)$")
_VERSION_RE = re.compile(r"^Version (?P<n>\d+) \((?P<date>[^)]*)\)")


def short_element_name(name: str) -> str:
    """``flake:nixpkgs#legacyPackages.x86_64-linux.cowsay`` -> ``cowsay``."""
    if "#" in name:
        name = name.split("#", 1)[1]
        name = re.sub(r"^(legacyPackages|packages)\.[^.]+\.", "", name)
    return name


def describe_change(name: str, old: str, new: str) -> str:
    name = short_element_name(name)
    first = lambda v: v.split(",")[0].strip()  # noqa: E731 - "3.8.4, 3.8.4-man" -> "3.8.4"
    if old.strip() == "∅":
        return f"Added {name} {first(new)}".strip()
    if new.strip() == "∅":
        return f"Removed {name}"
    return f"Updated {name} from {first(old)} to {first(new)}"


def parse_profile_history(text: str) -> dict[int, list[str]]:
    """Changes per version, from ``nix profile history``."""
    changes: dict[int, list[str]] = {}
    number = None
    for raw in ANSI_RE.sub("", text).splitlines():
        match = _VERSION_RE.match(raw)
        if match:
            number = int(match.group("n"))
            changes[number] = []
            continue
        match = _CHANGE_RE.match(raw)
        if match and number is not None:
            changes[number].append(describe_change(match["name"], match["old"], match["new"]))
    return changes


def list_profile_versions(nix: str = "nix") -> list[Generation]:
    """Versions of the user's Nix profile, newest first, with what changed in each."""
    profile = user_profile()
    if profile is None:
        return []
    versions = list_links(profile)
    try:
        proc = subprocess.run(
            [nix, "--extra-experimental-features", "nix-command flakes", "profile", "history"],
            capture_output=True, text=True, timeout=60, env={**os.environ, "NO_COLOR": "1"},
        )
        changes = parse_profile_history(proc.stdout) if proc.returncode == 0 else {}
    except (OSError, subprocess.SubprocessError):
        changes = {}
    for version in versions:
        version.changes = changes.get(version.number, [])
    return versions


_HM_RE = re.compile(r"^(?P<date>\d{4}-\d{2}-\d{2} \d{2}:\d{2}) : id (?P<id>\d+) -> (?P<path>/nix/store/\S+)(?P<current> \(current\))?")


def parse_home_generations(text: str) -> list[Generation]:
    """Parse ``home-manager generations``."""
    import time

    result = []
    for line in text.splitlines():
        match = _HM_RE.match(line.strip())
        if not match:
            continue
        try:
            date = time.mktime(time.strptime(match["date"], "%Y-%m-%d %H:%M"))
        except ValueError:
            date = 0.0
        result.append(Generation(number=int(match["id"]), date=date, current=bool(match["current"]), path=match["path"]))
    return result


def list_home_generations() -> list[Generation]:
    try:
        proc = subprocess.run(["home-manager", "generations"], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return []
    generations = parse_home_generations(proc.stdout) if proc.returncode == 0 else []
    if generations and not any(g.current for g in generations):
        generations[0].current = True  # it lists the active generation first
    return generations


def activate_home_generation(path: str, on_line: LineCallback | None = None,
                             on_progress: ProgressCallback | None = None) -> int:
    """Switch back to an older Home Manager generation by running its activation script."""
    if not re.fullmatch(r"/nix/store/[0-9a-z]{32}-[A-Za-z0-9+._?=-]+", path):
        raise ValueError(f"Not a Home Manager generation: {path!r}")
    return run_command([os.path.join(path, "activate")], on_line, None, on_progress)


# -- storage ----------------------------------------------------------------------


@dataclass
class Storage:
    used: int
    free: int
    total: int


def storage(path: str = "/nix/store") -> Storage | None:
    """How full the disk holding the Nix store is."""
    try:
        st = os.statvfs(path)
    except OSError:
        return None
    total = st.f_blocks * st.f_frsize
    free = st.f_bavail * st.f_frsize
    return Storage(used=total - st.f_bfree * st.f_frsize, free=free, total=total)


_FREED_RE = re.compile(r"(\d+) store paths deleted, ([\d.]+) (KiB|MiB|GiB|TiB|bytes?) freed")
_UNITS = {"byte": 1, "bytes": 1, "KiB": 1 << 10, "MiB": 1 << 20, "GiB": 1 << 30, "TiB": 1 << 40}


def parse_freed(text: str) -> int:
    """Bytes freed, from nix-collect-garbage's summary line(s)."""
    return sum(int(float(m.group(2)) * _UNITS[m.group(3)]) for m in _FREED_RE.finditer(text))


def format_size(n: float) -> str:
    for unit in ("bytes", "KB", "MB", "GB", "TB"):
        if n < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("bytes", "KB") else f"{n:.1f} {unit}"
        n /= 1000
    return ""


def collect_garbage_command(older_than_days: int | None = None) -> list[str]:
    argv = ["nix-collect-garbage"]
    if older_than_days is not None:
        argv += ["--delete-older-than", f"{int(older_than_days)}d"]
    return argv


def collect_garbage(older_than_days: int | None, on_line: LineCallback | None = None,
                    on_progress: ProgressCallback | None = None) -> int:
    """Delete store paths nothing uses (and the user's versions older than N days)."""
    return run_command(collect_garbage_command(older_than_days), on_line, None, on_progress)
