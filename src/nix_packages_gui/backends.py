"""Ways to install packages.

* :class:`ProfileBackend` installs into the user's own Nix profile with
  ``nix profile``. It needs no root access and takes effect immediately.
* :class:`SystemBackend` keeps a list of packages in a small NixOS module,
  ``/etc/nixos/nix-packages-gui.nix``, and rebuilds the system. Changes are
  declarative and survive like the rest of the system configuration.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

LineCallback = Callable[[str], None]
ProgressCallback = Callable[[float | None, str], None]

# Attribute paths we accept: firefox, python313Packages.requests, kdePackages.kate,
# _1password-gui. No quotes, spaces or other Nix syntax, so we can safely write them
# into a Nix file and pass them on a command line.
ATTR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_'-]*(\.[A-Za-z_][A-Za-z0-9_'-]*)*$")

MANAGED_FILE = Path("/etc/nixos/nix-packages-gui.nix")
MANAGED_HEADER = "# Managed by Nix Packages (nix-packages-gui). Changes made here may be overwritten."
BEGIN_MARKER = "# BEGIN PACKAGES"
END_MARKER = "# END PACKAGES"


def is_valid_attr(attr: str) -> bool:
    return bool(ATTR_RE.match(attr)) and "'" not in attr


def current_system() -> str:
    machine = os.uname().machine
    machine = {"arm64": "aarch64"}.get(machine, machine)
    return f"{machine}-linux"


@dataclass
class InstalledPackage:
    name: str
    """Name used to remove the package (profile element name or attribute)."""
    attr: str
    """nixpkgs attribute path, when known."""
    store_paths: list[str]
    source: str
    """"profile" or "system"."""

    @property
    def version(self) -> str:
        """Best guess at the version, from the store path name."""
        for path in self.store_paths:
            base = os.path.basename(path)
            # /nix/store/<hash>-firefox-130.0 -> 130.0
            parts = base.split("-", 1)[-1]
            match = re.search(r"-(\d[^-]*)$", parts)
            if match:
                return match.group(1)
        return ""


def version_key(version: str) -> list[tuple[int, int | str]]:
    """Sortable form of a version: numbers compare as numbers, "pre"/"rc" parts sort first."""
    key: list[tuple[int, int | str]] = []
    for part in re.findall(r"\d+|[A-Za-z]+", version):
        if part.isdigit():
            key.append((3, int(part)))
        elif part.lower() in ("pre", "rc", "alpha", "beta", "a", "b", "unstable", "dev"):
            key.append((0, part.lower()))
        else:
            key.append((2, part.lower()))
    # The end of a version sorts after "rc" but before any further number: 1.0rc1 < 1.0 < 1.0.1
    key.append((1, ""))
    return key


def is_newer(candidate: str, installed: str) -> bool:
    """Whether ``candidate`` is a later version than ``installed``. Unknown versions never are."""
    if not candidate or not installed or candidate == installed:
        return False
    return version_key(candidate) > version_key(installed)


def system_store_path(program: str, sw_bin: str = "/run/current-system/sw/bin") -> str:
    """The store path that provides ``program`` in the running system, if any."""
    if not program or "/" in program:
        return ""
    path = os.path.realpath(os.path.join(sw_bin, program))
    if not path.startswith("/nix/store/"):
        return ""
    return "/".join(path.split("/")[:4])


def run_command(
    argv: Sequence[str],
    on_line: LineCallback | None = None,
    env: dict[str, str] | None = None,
    on_progress: ProgressCallback | None = None,
) -> int:
    """Run a command, passing each line of combined output to ``on_line``.

    Lines in Nix's internal-json log format are decoded: readable text goes to
    ``on_line`` and the overall progress to ``on_progress``.
    """
    from .progress import NixProgress

    tracker = NixProgress()
    last: tuple[int, str] | None = None
    full_env = dict(os.environ)
    if env:
        full_env.update(env)
    if on_line:
        on_line("$ " + " ".join(argv))
    try:
        proc = subprocess.Popen(
            list(argv),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            env=full_env,
            text=True,
            errors="replace",
            bufsize=1,
        )
    except OSError as err:
        if on_line:
            on_line(f"Could not run {argv[0]}: {err}")
        return 127
    assert proc.stdout is not None
    for line in proc.stdout:
        text = tracker.feed(line.rstrip("\n"))
        if text is not None and on_line:
            on_line(text)
        if on_progress and line.startswith("@nix "):
            fraction = tracker.fraction
            state = (-1 if fraction is None else int(fraction * 100), tracker.text)
            if state != last:  # only report visible changes
                last = state
                on_progress(fraction, tracker.text)
    return proc.wait()


def _nix_supports_profile_add(version_output: str) -> bool:
    """``nix profile install`` was renamed to ``nix profile add`` in Nix 2.27."""
    match = re.search(r"(\d+)\.(\d+)", version_output)
    if not match:
        return True
    return (int(match.group(1)), int(match.group(2))) >= (2, 27)


class ProfileBackend:
    """Install into the current user's profile with ``nix profile``."""

    source = "profile"

    def __init__(self, flake: str = "nixpkgs", nix: str = "nix"):
        self.flake = flake
        self.nix = nix
        self._add_verb: str | None = None

    def _base(self) -> list[str]:
        # internal-json lets us show a progress percentage (see progress.py).
        return [self.nix, "--extra-experimental-features", "nix-command flakes", "--log-format", "internal-json"]

    def add_verb(self) -> str:
        if self._add_verb is None:
            try:
                out = subprocess.run([self.nix, "--version"], capture_output=True, text=True, timeout=10).stdout
            except (OSError, subprocess.SubprocessError):
                out = ""
            self._add_verb = "add" if _nix_supports_profile_add(out) else "install"
        return self._add_verb

    @staticmethod
    def parse_list(output: str) -> list[InstalledPackage]:
        """Parse ``nix profile list --json``, which has had a few formats over time."""
        data = json.loads(output or "{}")
        elements = data.get("elements", [])
        items: list[tuple[str, dict]]
        if isinstance(elements, dict):  # version 3+: {"name": {...}}
            items = list(elements.items())
        else:  # version 1/2: a list; the index is the handle
            items = [(str(i), e) for i, e in enumerate(elements)]
        result = []
        for name, element in items:
            if element.get("active") is False:
                continue
            attr_path = element.get("attrPath") or ""
            attr = re.sub(r"^(legacyPackages|packages)\.[^.]+\.", "", attr_path)
            result.append(
                InstalledPackage(
                    name=name,
                    attr=attr,
                    store_paths=list(element.get("storePaths") or []),
                    source="profile",
                )
            )
        return result

    def list_installed(self) -> list[InstalledPackage]:
        try:
            proc = subprocess.run(
                self._base() + ["profile", "list", "--json"],
                capture_output=True, text=True, timeout=60,
            )
        except (OSError, subprocess.SubprocessError):
            return []
        if proc.returncode != 0:
            return []
        try:
            return self.parse_list(proc.stdout)
        except (ValueError, AttributeError):
            return []

    def install_command(self, attr: str, allow_unfree: bool = False, allow_insecure: bool = False) -> tuple[list[str], dict[str, str]]:
        if not is_valid_attr(attr):
            raise ValueError(f"Not a valid package attribute: {attr!r}")
        argv = self._base() + ["profile", self.add_verb(), f"{self.flake}#{attr}"]
        env: dict[str, str] = {}
        if allow_unfree or allow_insecure:
            argv.append("--impure")
            if allow_unfree:
                env["NIXPKGS_ALLOW_UNFREE"] = "1"
            if allow_insecure:
                env["NIXPKGS_ALLOW_INSECURE"] = "1"
        return argv, env

    def remove_command(self, name: str) -> list[str]:
        if not name or name.startswith("-"):
            raise ValueError(f"Not a valid profile element name: {name!r}")
        return self._base() + ["profile", "remove", name]

    def upgrade_command(self, name: str | None = None) -> list[str]:
        if name is not None and (not name or name.startswith("-")):
            raise ValueError(f"Not a valid profile element name: {name!r}")
        return self._base() + ["profile", "upgrade", name if name else "--all"]

    def install(self, attr: str, on_line: LineCallback | None = None, allow_unfree: bool = False,
                allow_insecure: bool = False, on_progress: ProgressCallback | None = None) -> int:
        argv, env = self.install_command(attr, allow_unfree, allow_insecure)
        return run_command(argv, on_line, env, on_progress)

    def remove(self, name: str, on_line: LineCallback | None = None, on_progress: ProgressCallback | None = None) -> int:
        return run_command(self.remove_command(name), on_line, None, on_progress)

    def upgrade(self, name: str, on_line: LineCallback | None = None, on_progress: ProgressCallback | None = None) -> int:
        return run_command(self.upgrade_command(name), on_line, None, on_progress)

    def upgrade_all(self, on_line: LineCallback | None = None, on_progress: ProgressCallback | None = None) -> int:
        return run_command(self.upgrade_command(), on_line, None, on_progress)


# -- system configuration ---------------------------------------------------


def render_module(attrs: Sequence[str]) -> str:
    """Render the NixOS module that holds the packages chosen in the app."""
    for attr in attrs:
        if not is_valid_attr(attr):
            raise ValueError(f"Not a valid package attribute: {attr!r}")
    unique = sorted(set(attrs), key=str.lower)
    lines = [
        MANAGED_HEADER,
        "# Import this file from your configuration.nix (or flake) to install these packages.",
        "{ pkgs, ... }:",
        "{",
        "  environment.systemPackages = with pkgs; [",
        f"    {BEGIN_MARKER}",
    ]
    lines += [f"    {attr}" for attr in unique]
    lines += [f"    {END_MARKER}", "  ];", "}", ""]
    return "\n".join(lines)


def parse_module(text: str) -> list[str]:
    """Read the package list back out of a file written by :func:`render_module`."""
    inside = False
    attrs = []
    for raw in text.splitlines():
        line = raw.strip()
        if line == BEGIN_MARKER:
            inside = True
        elif line == END_MARKER:
            inside = False
        elif inside and line and not line.startswith("#") and is_valid_attr(line):
            attrs.append(line)
    return attrs


def find_helper() -> str | None:
    """Absolute path of the privileged helper, as pkexec needs one."""
    env = os.environ.get("NIX_PACKAGES_GUI_HELPER")
    if env:
        return env
    path = shutil.which("nix-packages-gui-helper")
    return os.path.realpath(path) if path else None


class SystemBackend:
    """Install system-wide by editing a managed NixOS module and rebuilding."""

    source = "system"

    def __init__(self, managed_file: Path = MANAGED_FILE, config_dir: Path | None = None):
        self.managed_file = Path(managed_file)
        self.config_dir = Path(config_dir) if config_dir else self.managed_file.parent

    @staticmethod
    def available() -> bool:
        return Path("/etc/NIXOS").exists() or shutil.which("nixos-rebuild") is not None

    def read_packages(self) -> list[str]:
        try:
            return parse_module(self.managed_file.read_text())
        except OSError:
            return []

    def list_installed(self) -> list[InstalledPackage]:
        return [InstalledPackage(name=a, attr=a, store_paths=[], source="system") for a in self.read_packages()]

    def is_imported(self) -> bool:
        """Whether some .nix file in the config directory refers to the managed file."""
        needle = self.managed_file.name
        try:
            candidates = list(self.config_dir.rglob("*.nix"))
        except OSError:
            return False
        for path in candidates:
            if path == self.managed_file or ".git" in path.parts:
                continue
            try:
                if needle in path.read_text(errors="replace"):
                    return True
            except OSError:
                continue
        return False

    def apply_command(self, attrs: Sequence[str]) -> list[str]:
        helper = find_helper()
        if not helper:
            raise RuntimeError("The nix-packages-gui-helper program was not found")
        for attr in attrs:
            if not is_valid_attr(attr):
                raise ValueError(f"Not a valid package attribute: {attr!r}")
        return ["pkexec", helper, "apply", *sorted(set(attrs), key=str.lower)]

    def install(self, attr: str, on_line: LineCallback | None = None, on_progress: ProgressCallback | None = None) -> int:
        return run_command(self.apply_command(self.read_packages() + [attr]), on_line, None, on_progress)

    def remove(self, attr: str, on_line: LineCallback | None = None, on_progress: ProgressCallback | None = None) -> int:
        return run_command(self.apply_command([a for a in self.read_packages() if a != attr]), on_line, None, on_progress)

    def upgrade_all(self, on_line: LineCallback | None = None, on_progress: ProgressCallback | None = None) -> int:
        helper = find_helper()
        if not helper:
            raise RuntimeError("The nix-packages-gui-helper program was not found")
        return run_command(["pkexec", helper, "upgrade"], on_line, None, on_progress)
