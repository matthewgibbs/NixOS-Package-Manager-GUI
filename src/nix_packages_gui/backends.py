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
import signal
import subprocess
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Sequence

LineCallback = Callable[[str], None]
ProgressCallback = Callable[[float | None, str], None]

# Attribute paths we accept: firefox, python313Packages.requests, kdePackages.kate,
# _1password-gui. No quotes, spaces or other Nix syntax, so we can safely write them
# into a Nix file and pass them on a command line.
ATTR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_'-]*(\.[A-Za-z_][A-Za-z0-9_'-]*)*\Z")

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
    """"profile", "system", "home", "flatpak", or "config" for the user's own configuration (see inventory.py)."""
    known_version: str = ""
    """The version, when the backend reports it directly (Flatpak)."""
    origin: str = ""
    """Where a profile package came from, such as github:NixOS/nixpkgs/nixos-unstable."""

    @property
    def version(self) -> str:
        """Best guess at the version, from the store path name."""
        if self.known_version:
            return self.known_version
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


STORE_PATH_RE = re.compile(r"^/nix/store/[0-9a-z]{32}-[A-Za-z0-9+._?=-]+\Z")
PERCENT_RE = re.compile(r"(\d{1,3})\s?%")


class CancelToken:
    """Lets another thread stop the commands an operation runs (see :func:`cancellable`).

    An ordinary command gets SIGINT, like pressing Ctrl+C. The privileged helper
    runs as root, so it can't be signalled: it is sent a line on its standard
    input instead, and decides for itself whether it is still safe to stop.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self.cancelled = False

    def attach(self, proc: subprocess.Popen | None) -> None:
        with self._lock:
            self._proc = proc
            if proc is not None and self.cancelled:
                self._stop(proc)

    def cancel(self) -> None:
        with self._lock:
            if self.cancelled:
                return
            self.cancelled = True
            if self._proc is not None:
                self._stop(self._proc)

    @staticmethod
    def _stop(proc: subprocess.Popen) -> None:
        try:
            if proc.stdin is not None:
                proc.stdin.write("cancel\n")
                proc.stdin.flush()
            else:
                os.killpg(proc.pid, signal.SIGINT)
        except (OSError, ValueError):
            pass  # it has already finished


_current = threading.local()


@contextmanager
def cancellable(token: CancelToken):
    """Every run_command call in this thread can be stopped through ``token``."""
    _current.token = token
    try:
        yield token
    finally:
        _current.token = None


def run_command(
    argv: Sequence[str],
    on_line: LineCallback | None = None,
    env: dict[str, str] | None = None,
    on_progress: ProgressCallback | None = None,
    percent_progress: bool = False,
) -> int:
    """Run a command, passing each line of combined output to ``on_line``.

    Lines in Nix's internal-json log format are decoded: readable text goes to
    ``on_line`` and the overall progress to ``on_progress``. With
    ``percent_progress``, a percentage printed by other tools (Flatpak) is
    reported as progress too. Carriage returns count as line ends, so
    progress bars that redraw one line arrive as separate updates.
    """
    from .progress import NixProgress

    tracker = NixProgress()
    token: CancelToken | None = getattr(_current, "token", None)
    if token is not None and token.cancelled:
        return 130
    privileged = argv[0] == "pkexec"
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
            stdin=subprocess.PIPE if privileged else subprocess.DEVNULL,
            # A group of its own, so cancelling reaches scripts' children (home-manager) and not us.
            process_group=None if privileged else 0,
            env=full_env,
            text=True,
            errors="replace",
            bufsize=1,
        )
    except OSError as err:
        if on_line:
            on_line(f"Could not run {argv[0]}: {err}")
        return 127
    if token is not None:
        token.attach(proc)
    try:
        return _follow(proc, tracker, on_line, on_progress, percent_progress)
    finally:
        if token is not None:
            token.attach(None)
        if proc.stdin is not None:
            try:
                proc.stdin.close()
            except OSError:
                pass


def _follow(proc: subprocess.Popen, tracker, on_line: LineCallback | None,
            on_progress: ProgressCallback | None, percent_progress: bool) -> int:
    last: tuple[int, str] | None = None
    assert proc.stdout is not None
    for line in proc.stdout:
        line = line.rstrip("\n")
        if percent_progress:
            match = PERCENT_RE.search(line)
            if match and on_progress:
                state = (int(match.group(1)), "")
                if state != last:
                    last = state
                    on_progress(min(int(match.group(1)), 100) / 100, "")
            if not line.strip() or match:
                continue  # don't flood the log with redrawn progress bars
        text = tracker.feed(line)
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
                    origin=str(element.get("originalUrl") or ""),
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

    @staticmethod
    def _allow(argv: list[str], allow_unfree: bool, allow_insecure: bool) -> dict[str, str]:
        env: dict[str, str] = {}
        if allow_unfree or allow_insecure:
            argv.append("--impure")
            if allow_unfree:
                env["NIXPKGS_ALLOW_UNFREE"] = "1"
            if allow_insecure:
                env["NIXPKGS_ALLOW_INSECURE"] = "1"
        return env

    def _installable(self, attr: str, flake: str | None) -> str:
        if not is_valid_attr(attr):
            raise ValueError(f"Not a valid package attribute: {attr!r}")
        flake = flake or self.flake
        if flake.startswith("-") or any(c.isspace() for c in flake) or "#" in flake:
            raise ValueError(f"Not a valid flake reference: {flake!r}")
        return f"{flake}#{attr}"

    def install_command(self, attr: str, allow_unfree: bool = False, allow_insecure: bool = False,
                        flake: str | None = None) -> tuple[list[str], dict[str, str]]:
        argv = self._base() + ["profile", self.add_verb(), self._installable(attr, flake)]
        return argv, self._allow(argv, allow_unfree, allow_insecure)

    def build_command(self, attr: str, allow_unfree: bool = False, allow_insecure: bool = False,
                      flake: str | None = None) -> tuple[list[str], dict[str, str]]:
        """Build a package without installing it, printing its store paths (for "Try it")."""
        argv = self._base() + ["build", "--no-link", "--print-out-paths", self._installable(attr, flake)]
        return argv, self._allow(argv, allow_unfree, allow_insecure)

    def try_build(self, attr: str, on_line: LineCallback | None = None, allow_unfree: bool = False,
                  allow_insecure: bool = False, on_progress: ProgressCallback | None = None,
                  flake: str | None = None) -> tuple[int, list[str]]:
        """Build ``attr`` and return the exit code and its output paths."""
        argv, env = self.build_command(attr, allow_unfree, allow_insecure, flake)
        paths: list[str] = []

        def line(text: str) -> None:
            if STORE_PATH_RE.match(text.strip()):
                paths.append(text.strip())
            if on_line:
                on_line(text)

        code = run_command(argv, line, env, on_progress)
        return code, paths

    def version_in(self, attr: str, flake: str, allow_unfree: bool = True) -> str:
        """The version of ``attr`` in another flake (such as nixos-unstable). Slow: fetches it."""
        argv = [self.nix, "--extra-experimental-features", "nix-command flakes", "eval", "--raw",
                self._installable(attr, flake) + ".version"]
        env = dict(os.environ)
        env.update(self._allow(argv, allow_unfree, True))
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=600, env=env)
        except (OSError, subprocess.SubprocessError) as err:
            raise RuntimeError(str(err)) from err
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.strip().splitlines()[-1] if proc.stderr.strip() else "nix eval failed")
        return proc.stdout.strip()

    def rollback_command(self, version: int) -> list[str]:
        return self._base() + ["profile", "rollback", "--to", str(int(version))]

    def rollback(self, version: int, on_line: LineCallback | None = None, on_progress: ProgressCallback | None = None) -> int:
        return run_command(self.rollback_command(version), on_line, None, on_progress)

    def remove_command(self, name: str) -> list[str]:
        if not name or name.startswith("-"):
            raise ValueError(f"Not a valid profile element name: {name!r}")
        return self._base() + ["profile", "remove", name]

    def upgrade_command(self, name: str | None = None, allow_unfree: bool = False,
                        allow_insecure: bool = False) -> tuple[list[str], dict[str, str]]:
        """Nix evaluates a package again to update it, so unfree ones have to be allowed again."""
        if name is not None and (not name or name.startswith("-")):
            raise ValueError(f"Not a valid profile element name: {name!r}")
        argv = self._base() + ["profile", "upgrade", name if name else "--all"]
        return argv, self._allow(argv, allow_unfree, allow_insecure)

    def install(self, attr: str, on_line: LineCallback | None = None, allow_unfree: bool = False,
                allow_insecure: bool = False, on_progress: ProgressCallback | None = None,
                flake: str | None = None) -> int:
        argv, env = self.install_command(attr, allow_unfree, allow_insecure, flake)
        return run_command(argv, on_line, env, on_progress)

    def remove(self, name: str, on_line: LineCallback | None = None, on_progress: ProgressCallback | None = None) -> int:
        return run_command(self.remove_command(name), on_line, None, on_progress)

    def upgrade(self, name: str | None, on_line: LineCallback | None = None, on_progress: ProgressCallback | None = None,
                allow_unfree: bool = False, allow_insecure: bool = False) -> int:
        """Update one package, or all of them when ``name`` is None."""
        argv, env = self.upgrade_command(name, allow_unfree, allow_insecure)
        return run_command(argv, on_line, env, on_progress)


# -- managed configuration files (NixOS and Home Manager) -------------------

UNFREE_BEGIN = "# BEGIN UNFREE"
UNFREE_END = "# END UNFREE"
# Package names as lib.getName returns them: steam, google-chrome, nvidia-x11.
UNFREE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.+-]*\Z")
FLAKE_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\Z")

CONFIG_BEGIN = "# BEGIN CONFIG"
CONFIG_END = "# END CONFIG"
# NixOS options the app may switch on or off. Only on/off options in these four sets,
# spelled out in full: nothing that could hold Nix code.
OPTION_RE = re.compile(r"^(programs|services|virtualisation|hardware)(\.[A-Za-z_][A-Za-z0-9_-]*)+\Z")
USER_RE = re.compile(r"^[a-z_][a-z0-9_-]*\Z")
# Groups that give access to one program's devices or service (see options.py).
ALLOWED_GROUPS = ("docker", "libvirtd", "vboxusers", "wireshark")


def check_option(path: str) -> str:
    if not OPTION_RE.match(path):
        raise ValueError(f"Not an option this app can set: {path!r}")
    return path


def check_membership(member: str) -> tuple[str, str]:
    """Split ``user:group``, allowing only the groups in ALLOWED_GROUPS."""
    user, _, group = member.partition(":")
    if not USER_RE.match(user) or group not in ALLOWED_GROUPS:
        raise ValueError(f"Not a group membership this app can set: {member!r}")
    return user, group


@dataclass
class ManagedConfig:
    """What the app's own module holds: packages, and which unfree packages are allowed."""

    packages: list[str] = field(default_factory=list)
    unfree: list[str] = field(default_factory=list)
    """Names allowed through nixpkgs.config.allowUnfreePredicate."""
    allow_all_unfree: bool = False
    options: dict[str, dict[str, bool]] = field(default_factory=dict)
    """Additional config: for each package, the NixOS options set for it."""
    groups: dict[str, list[str]] = field(default_factory=dict)
    """Additional config: for each package, "user:group" memberships."""

    @property
    def attrs(self) -> list[str]:
        """Every package this file installs, through the package list or through an option."""
        return list(dict.fromkeys([*self.packages, *self.options, *self.groups]))

    def drop(self, attr: str) -> None:
        self.packages = [a for a in self.packages if a != attr]
        self.options.pop(attr, None)
        self.groups.pop(attr, None)

    def set_extra(self, attr: str, options: dict[str, bool], groups: Sequence[str]) -> None:
        """Replace the additional config for ``attr``. An option two packages share has one value."""
        self.options.pop(attr, None)
        self.groups.pop(attr, None)
        for other in self.options.values():
            other.update({path: value for path, value in options.items() if path in other})
        if options:
            self.options[attr] = dict(options)
        if groups:
            self.groups[attr] = list(groups)

    def allows_unfree(self, name: str) -> bool:
        return self.allow_all_unfree or name in self.unfree


@dataclass
class ExtraConfig:
    """The additional config chosen for one package."""

    options: dict[str, bool] = field(default_factory=dict)
    groups: list[str] = field(default_factory=list)
    provides_package: bool = False
    """The option installs the package itself (programs.steam.enable), so listing it too would
    add a second copy without the module's changes."""


def unfree_names(pname: str) -> list[str]:
    """Names to allow for one unfree app. Wrapped apps (Steam) build an unfree "-unwrapped" package too."""
    if not UNFREE_NAME_RE.match(pname or ""):
        return []
    return [pname, f"{pname}-unwrapped"]


def render_module(attrs: Sequence[str], unfree: Sequence[str] = (), allow_all_unfree: bool = False,
                  option: str = "environment.systemPackages",
                  options: dict[str, dict[str, bool]] | None = None,
                  groups: dict[str, list[str]] | None = None) -> str:
    """Render the module that holds the packages chosen in the app.

    ``option`` is ``environment.systemPackages`` for NixOS or ``home.packages``
    for Home Manager. Unfree packages the user agreed to are allowed by name.
    ``options`` and ``groups`` are the additional NixOS config chosen for a
    package; a comment on each line says which package it is for.
    """
    for attr in attrs:
        if not is_valid_attr(attr):
            raise ValueError(f"Not a valid package attribute: {attr!r}")
    for name in unfree:
        if not UNFREE_NAME_RE.match(name):
            raise ValueError(f"Not a valid package name: {name!r}")
    if option not in ("environment.systemPackages", "home.packages"):
        raise ValueError(f"Unknown option {option!r}")
    unique = sorted(set(attrs), key=str.lower)
    where = "configuration.nix" if option.startswith("environment") else "home.nix"
    lines = [
        MANAGED_HEADER,
        f"# Import this file from your {where} (or flake) to install these packages.",
        "{ pkgs, lib, ... }:",
        "{",
        f"  {option} = with pkgs; [",
        f"    {BEGIN_MARKER}",
    ]
    lines += [f"    {attr}" for attr in unique]
    lines += [f"    {END_MARKER}", "  ];"]
    if allow_all_unfree or unfree:
        lines.append(f"  {UNFREE_BEGIN}")
        if allow_all_unfree:
            lines.append("  nixpkgs.config.allowUnfree = true;")
        else:
            lines.append("  nixpkgs.config.allowUnfreePredicate = pkg: builtins.elem (lib.getName pkg) [")
            lines += [f'    "{name}"' for name in sorted(set(unfree))]
            lines.append("  ];")
        lines.append(f"  {UNFREE_END}")
    lines += _render_extra(options or {}, groups or {}, option)
    lines += ["}", ""]
    return "\n".join(lines)


def _render_extra(options: dict[str, dict[str, bool]], groups: dict[str, list[str]], option: str) -> list[str]:
    values: dict[str, bool] = {}
    owners: dict[str, set[str]] = {}
    members: dict[str, dict[str, set[str]]] = {}  # user -> group -> packages
    for attr in [*options, *groups]:
        if not is_valid_attr(attr):
            raise ValueError(f"Not a valid package attribute: {attr!r}")
    for attr, settings in options.items():
        for path, value in settings.items():
            check_option(path)
            if values.setdefault(path, value) != value:
                raise ValueError(f"{path} can't be both on and off")
            owners.setdefault(path, set()).add(attr)
    for attr, memberships in groups.items():
        for member in memberships:
            user, group = check_membership(member)
            members.setdefault(user, {}).setdefault(group, set()).add(attr)
    if not values and not members:
        return []
    if not option.startswith("environment"):
        raise ValueError("Additional config needs NixOS, not Home Manager")
    lines = [f"  {CONFIG_BEGIN}"]
    for path in sorted(values):
        lines.append(f"  {path} = {'true' if values[path] else 'false'}; # for {' '.join(sorted(owners[path]))}")
    for user in sorted(members):
        lines.append(f'  users.users."{user}".extraGroups = [')
        lines += [f'    "{group}" # for {" ".join(sorted(for_))}' for group, for_ in sorted(members[user].items())]
        lines.append("  ];")
    lines.append(f"  {CONFIG_END}")
    return lines


def render_config(config: ManagedConfig, option: str = "environment.systemPackages") -> str:
    return render_module(config.packages, config.unfree, config.allow_all_unfree, option, config.options, config.groups)


_SETTING_LINE_RE = re.compile(r"(\S+) = (true|false); # for (.+)")
_USER_LINE_RE = re.compile(r'users\.users\."([^"]+)"\.extraGroups = \[')
_GROUP_LINE_RE = re.compile(r'"([^"]+)" # for (.+)')


def _parse_extra(config: ManagedConfig, line: str, user: str) -> str:
    """Read one line of the additional config section. Returns the user whose groups follow."""
    if match := _SETTING_LINE_RE.fullmatch(line):
        if OPTION_RE.match(match[1]):
            for attr in filter(is_valid_attr, match[3].split()):
                config.options.setdefault(attr, {})[match[1]] = match[2] == "true"
    elif match := _USER_LINE_RE.fullmatch(line):
        return match[1] if USER_RE.match(match[1]) else ""
    elif user and (match := _GROUP_LINE_RE.fullmatch(line)) and match[1] in ALLOWED_GROUPS:
        for attr in filter(is_valid_attr, match[2].split()):
            config.groups.setdefault(attr, []).append(f"{user}:{match[1]}")
    return user


def parse_config(text: str) -> ManagedConfig:
    """Read a file written by :func:`render_module` back."""
    config = ManagedConfig()
    section = user = ""
    for raw in text.splitlines():
        line = raw.strip()
        if line in (BEGIN_MARKER, UNFREE_BEGIN, CONFIG_BEGIN):
            section = line
        elif line in (END_MARKER, UNFREE_END, CONFIG_END):
            section = ""
        elif section == BEGIN_MARKER and line and not line.startswith("#") and is_valid_attr(line):
            config.packages.append(line)
        elif section == CONFIG_BEGIN:
            user = _parse_extra(config, line, user)
        elif section == UNFREE_BEGIN:
            if line.startswith("nixpkgs.config.allowUnfree ") and "true" in line:
                config.allow_all_unfree = True
            match = re.fullmatch(r'"([^"]+)"', line)
            if match and UNFREE_NAME_RE.match(match.group(1)):
                config.unfree.append(match.group(1))
    return config


def parse_module(text: str) -> list[str]:
    """The package list in a file written by :func:`render_module`."""
    return parse_config(text).packages


def find_helper() -> str | None:
    """Absolute path of the privileged helper, as pkexec needs one."""
    env = os.environ.get("NIX_PACKAGES_GUI_HELPER")
    if env:
        return env
    path = shutil.which("nix-packages-gui-helper")
    return os.path.realpath(path) if path else None


def _is_imported(config_dir: Path, managed_file: Path) -> bool:
    """Whether some .nix file in the config directory refers to the managed file."""
    needle = managed_file.name
    try:
        candidates = list(config_dir.rglob("*.nix"))
    except OSError:
        return False
    for path in candidates:
        if path == managed_file or ".git" in path.parts:
            continue
        try:
            if needle in path.read_text(errors="replace"):
                return True
        except OSError:
            continue
    return False


class SystemBackend:
    """Install system-wide by editing a managed NixOS module and rebuilding.

    Works with a classic ``/etc/nixos/configuration.nix`` and with a flake: if
    the configuration folder has a ``flake.nix``, the rebuild uses
    ``--flake DIR#HOST``. The folder can live anywhere (often a git checkout in
    the user's home), set in Preferences.
    """

    source = "system"
    option = "environment.systemPackages"

    def __init__(self, managed_file: Path = MANAGED_FILE, config_dir: Path | None = None, flake_host: str = ""):
        if config_dir is not None:
            managed_file = Path(config_dir) / MANAGED_FILE.name
        self.managed_file = Path(managed_file)
        self.config_dir = Path(config_dir) if config_dir else self.managed_file.parent
        self.flake_host = flake_host

    def configure(self, config_dir: str, flake_host: str) -> None:
        self.config_dir = Path(config_dir or MANAGED_FILE.parent)
        self.managed_file = self.config_dir / MANAGED_FILE.name
        self.flake_host = flake_host

    @property
    def uses_flake(self) -> bool:
        return (self.config_dir / "flake.nix").exists()

    @staticmethod
    def available() -> bool:
        return Path("/etc/NIXOS").exists() or shutil.which("nixos-rebuild") is not None

    def read_config(self) -> ManagedConfig:
        try:
            return parse_config(self.managed_file.read_text())
        except OSError:
            return ManagedConfig()

    def read_packages(self) -> list[str]:
        return self.read_config().packages

    def list_installed(self) -> list[InstalledPackage]:
        return [InstalledPackage(name=a, attr=a, store_paths=[], source=self.source) for a in self.read_config().attrs]

    def is_imported(self) -> bool:
        return _is_imported(self.config_dir, self.managed_file)

    def _location_args(self) -> list[str]:
        args = []
        if self.config_dir != MANAGED_FILE.parent:
            args += ["--config-dir", str(self.config_dir)]
        if self.flake_host:
            if not FLAKE_HOST_RE.match(self.flake_host):
                raise ValueError(f"Not a valid host name: {self.flake_host!r}")
            args += ["--flake-host", self.flake_host]
        return args

    def _helper(self) -> str:
        helper = find_helper()
        if not helper:
            raise RuntimeError("The nix-packages-gui-helper program was not found")
        return helper

    def apply_command(self, config: ManagedConfig | Sequence[str]) -> list[str]:
        if not isinstance(config, ManagedConfig):
            config = ManagedConfig(packages=list(config))
        for attr in config.packages:
            if not is_valid_attr(attr):
                raise ValueError(f"Not a valid package attribute: {attr!r}")
        argv = ["pkexec", self._helper(), "apply", *self._location_args()]
        for name in sorted(set(config.unfree)):
            if not UNFREE_NAME_RE.match(name):
                raise ValueError(f"Not a valid package name: {name!r}")
            argv += ["--unfree", name]
        if config.allow_all_unfree:
            argv.append("--allow-all-unfree")
        for attr, settings in sorted(config.options.items()):
            for path, value in sorted(settings.items()):
                argv += ["--option", f"{attr}:{check_option(path)}={'true' if value else 'false'}"]
        for attr, memberships in sorted(config.groups.items()):
            for member in memberships:
                check_membership(member)
                argv += ["--group", f"{attr}:{member}"]
        return argv + ["--", *sorted(set(config.packages), key=str.lower)]

    def apply(self, config: ManagedConfig, on_line: LineCallback | None = None,
              on_progress: ProgressCallback | None = None) -> int:
        return run_command(self.apply_command(config), on_line, None, on_progress)

    def install(self, attr: str, on_line: LineCallback | None = None, on_progress: ProgressCallback | None = None,
                unfree: Sequence[str] = (), allow_all_unfree: bool = False,
                extra: "ExtraConfig | None" = None) -> int:
        """Add ``attr``. With ``extra``, also set its additional config (replacing what was set before)."""
        config = self.read_config()
        if extra is not None:
            config.drop(attr)
            config.set_extra(attr, extra.options, extra.groups)
        if extra is None or not extra.provides_package or not extra.options:
            config.packages.append(attr)
        config.unfree = sorted(set(config.unfree) | set(unfree))
        config.allow_all_unfree = config.allow_all_unfree or allow_all_unfree
        return self.apply(config, on_line, on_progress)

    def remove(self, attr: str, on_line: LineCallback | None = None, on_progress: ProgressCallback | None = None) -> int:
        config = self.read_config()
        config.drop(attr)
        return self.apply(config, on_line, on_progress)

    def upgrade_all(self, on_line: LineCallback | None = None, on_progress: ProgressCallback | None = None) -> int:
        return run_command(["pkexec", self._helper(), "upgrade", *self._location_args()], on_line, None, on_progress)

    def rollback(self, generation: int, on_line: LineCallback | None = None, on_progress: ProgressCallback | None = None) -> int:
        return run_command(["pkexec", self._helper(), "rollback", str(int(generation))], on_line, None, on_progress)

    def collect_garbage(self, older_than_days: int, on_line: LineCallback | None = None,
                        on_progress: ProgressCallback | None = None) -> int:
        return run_command(["pkexec", self._helper(), "gc", "--older-than", str(int(older_than_days))],
                           on_line, None, on_progress)


def home_manager_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return Path(base) / "home-manager"


def write_atomic(path: Path, text: str, mode: int = 0o644) -> None:
    """Replace ``path`` in one step. mkstemp's O_EXCL means a planted symlink can't redirect it."""
    import tempfile

    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def git_track(directory: Path, filename: str, run_as: Sequence[str] = ()) -> list[str] | None:
    """The command that makes git (and so flakes) see a new file, if ``directory`` is a flake in git."""
    if not (directory / "flake.nix").exists() or not (directory / ".git").exists():
        return None
    # Disable repo-configured helpers, which would otherwise run commands for us.
    return [*run_as, "git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
            "-C", str(directory), "add", "--intent-to-add", "--", filename]


class HomeManagerBackend:
    """Install into a Home Manager configuration and run ``home-manager switch``.

    Like the system backend this keeps its own small module,
    ``~/.config/home-manager/nix-packages-gui.nix``, which home.nix (or the
    flake) imports once. No root access is needed.
    """

    source = "home"
    option = "home.packages"

    def __init__(self, config_dir: Path | None = None):
        self.config_dir = Path(config_dir) if config_dir else home_manager_dir()

    @property
    def managed_file(self) -> Path:
        return self.config_dir / MANAGED_FILE.name

    def configure(self, config_dir: str) -> None:
        self.config_dir = Path(os.path.expanduser(config_dir)) if config_dir else home_manager_dir()

    @staticmethod
    def available() -> bool:
        return shutil.which("home-manager") is not None

    def read_config(self) -> ManagedConfig:
        try:
            return parse_config(self.managed_file.read_text())
        except OSError:
            return ManagedConfig()

    def list_installed(self) -> list[InstalledPackage]:
        return [InstalledPackage(name=a, attr=a, store_paths=[], source=self.source) for a in self.read_config().packages]

    def is_imported(self) -> bool:
        return _is_imported(self.config_dir, self.managed_file)

    @staticmethod
    def bin_dir() -> str:
        """Where Home Manager links the programs it installs."""
        for candidate in (
            os.path.expanduser("~/.local/state/home-manager/gcroots/current-home/home-path/bin"),
            os.path.expanduser("~/.nix-profile/bin"),
        ):
            if os.path.isdir(candidate):
                return candidate
        return ""

    def apply(self, config: ManagedConfig, on_line: LineCallback | None = None,
              on_progress: ProgressCallback | None = None, switch: Sequence[str] = ("home-manager", "switch")) -> int:
        text = render_config(config, self.option)
        try:
            previous: str | None = self.managed_file.read_text()
        except FileNotFoundError:
            previous = None
        self.config_dir.mkdir(parents=True, exist_ok=True)
        write_atomic(self.managed_file, text)
        if on_line:
            on_line(f"Wrote {self.managed_file} with {len(set(config.packages))} package(s).")
        track = git_track(self.config_dir, self.managed_file.name)
        if track:
            run_command(track, on_line)
        code = run_command(list(switch), on_line, None, on_progress)
        if code != 0:
            if on_line:
                on_line("home-manager switch failed, so the previous package list has been restored.")
            if previous is None:
                self.managed_file.unlink(missing_ok=True)
            else:
                write_atomic(self.managed_file, previous)
        return code

    def install(self, attr: str, on_line: LineCallback | None = None, on_progress: ProgressCallback | None = None,
                unfree: Sequence[str] = (), allow_all_unfree: bool = False) -> int:
        config = self.read_config()
        config.packages.append(attr)
        config.unfree = sorted(set(config.unfree) | set(unfree))
        config.allow_all_unfree = config.allow_all_unfree or allow_all_unfree
        return self.apply(config, on_line, on_progress)

    def remove(self, attr: str, on_line: LineCallback | None = None, on_progress: ProgressCallback | None = None) -> int:
        config = self.read_config()
        config.drop(attr)
        return self.apply(config, on_line, on_progress)

    def upgrade_all(self, on_line: LineCallback | None = None, on_progress: ProgressCallback | None = None) -> int:
        if (self.config_dir / "flake.nix").exists():
            code = run_command(["nix", "--extra-experimental-features", "nix-command flakes", "flake", "update",
                                "--flake", str(self.config_dir)], on_line)
            if code != 0:
                return code
        else:
            code = run_command(["nix-channel", "--update"], on_line)
            if code != 0:
                return code
        return run_command(["home-manager", "switch"], on_line, None, on_progress)
