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
from dataclasses import dataclass, field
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
    """"profile", "system", "home" or "flatpak"."""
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


STORE_PATH_RE = re.compile(r"^/nix/store/[0-9a-z]{32}-[A-Za-z0-9+._?=-]+$")
PERCENT_RE = re.compile(r"(\d{1,3})\s?%")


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

    def upgrade_command(self, name: str | None = None) -> list[str]:
        if name is not None and (not name or name.startswith("-")):
            raise ValueError(f"Not a valid profile element name: {name!r}")
        return self._base() + ["profile", "upgrade", name if name else "--all"]

    def install(self, attr: str, on_line: LineCallback | None = None, allow_unfree: bool = False,
                allow_insecure: bool = False, on_progress: ProgressCallback | None = None,
                flake: str | None = None) -> int:
        argv, env = self.install_command(attr, allow_unfree, allow_insecure, flake)
        return run_command(argv, on_line, env, on_progress)

    def remove(self, name: str, on_line: LineCallback | None = None, on_progress: ProgressCallback | None = None) -> int:
        return run_command(self.remove_command(name), on_line, None, on_progress)

    def upgrade(self, name: str, on_line: LineCallback | None = None, on_progress: ProgressCallback | None = None) -> int:
        return run_command(self.upgrade_command(name), on_line, None, on_progress)

    def upgrade_all(self, on_line: LineCallback | None = None, on_progress: ProgressCallback | None = None) -> int:
        return run_command(self.upgrade_command(), on_line, None, on_progress)


# -- managed configuration files (NixOS and Home Manager) -------------------

UNFREE_BEGIN = "# BEGIN UNFREE"
UNFREE_END = "# END UNFREE"
# Package names as lib.getName returns them: steam, google-chrome, nvidia-x11.
UNFREE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.+-]*$")
FLAKE_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


@dataclass
class ManagedConfig:
    """What the app's own module holds: packages, and which unfree packages are allowed."""

    packages: list[str] = field(default_factory=list)
    unfree: list[str] = field(default_factory=list)
    """Names allowed through nixpkgs.config.allowUnfreePredicate."""
    allow_all_unfree: bool = False

    def allows_unfree(self, name: str) -> bool:
        return self.allow_all_unfree or name in self.unfree


def unfree_names(pname: str) -> list[str]:
    """Names to allow for one unfree app. Wrapped apps (Steam) build an unfree "-unwrapped" package too."""
    if not UNFREE_NAME_RE.match(pname or ""):
        return []
    return [pname, f"{pname}-unwrapped"]


def render_module(attrs: Sequence[str], unfree: Sequence[str] = (), allow_all_unfree: bool = False,
                  option: str = "environment.systemPackages") -> str:
    """Render the module that holds the packages chosen in the app.

    ``option`` is ``environment.systemPackages`` for NixOS or ``home.packages``
    for Home Manager. Unfree packages the user agreed to are allowed by name.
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
    lines += ["}", ""]
    return "\n".join(lines)


def render_config(config: ManagedConfig, option: str = "environment.systemPackages") -> str:
    return render_module(config.packages, config.unfree, config.allow_all_unfree, option)


def parse_config(text: str) -> ManagedConfig:
    """Read a file written by :func:`render_module` back."""
    config = ManagedConfig()
    section = ""
    for raw in text.splitlines():
        line = raw.strip()
        if line in (BEGIN_MARKER, UNFREE_BEGIN):
            section = line
        elif line in (END_MARKER, UNFREE_END):
            section = ""
        elif section == BEGIN_MARKER and line and not line.startswith("#") and is_valid_attr(line):
            config.packages.append(line)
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
        return [InstalledPackage(name=a, attr=a, store_paths=[], source=self.source) for a in self.read_packages()]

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
        return argv + ["--", *sorted(set(config.packages), key=str.lower)]

    def apply(self, config: ManagedConfig, on_line: LineCallback | None = None,
              on_progress: ProgressCallback | None = None) -> int:
        return run_command(self.apply_command(config), on_line, None, on_progress)

    def install(self, attr: str, on_line: LineCallback | None = None, on_progress: ProgressCallback | None = None,
                unfree: Sequence[str] = (), allow_all_unfree: bool = False) -> int:
        config = self.read_config()
        config.packages.append(attr)
        config.unfree = sorted(set(config.unfree) | set(unfree))
        config.allow_all_unfree = config.allow_all_unfree or allow_all_unfree
        return self.apply(config, on_line, on_progress)

    def remove(self, attr: str, on_line: LineCallback | None = None, on_progress: ProgressCallback | None = None) -> int:
        config = self.read_config()
        config.packages = [a for a in config.packages if a != attr]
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
        config.packages = [a for a in config.packages if a != attr]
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
