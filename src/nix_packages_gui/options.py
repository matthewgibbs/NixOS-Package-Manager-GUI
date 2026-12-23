"""NixOS options that belong to a package, for "Include additional config".

Some programs need more than their files on NixOS: Steam wants
``programs.steam.enable`` for its libraries and firewall ports, and Docker
wants its service running. NixOS publishes every option with its type and
description in ``options.json.br``, next to the package list, so we can work
out which options go with which package instead of keeping a list by hand.

Only on/off options are offered. A module is matched to a package when its
``package`` option defaults to that package, or when they share a name.
"""

from __future__ import annotations

import re
import tempfile
import urllib.request
from dataclasses import dataclass, field
from typing import Iterable, Iterator

from .backends import OPTION_RE

OPTIONS_URL = "https://channels.nixos.org/{channel}/options.json.br"

# When several modules match a package, prefer the one meant for people's own use.
SETS = ("programs", "virtualisation", "hardware", "services")
MAX_SETTINGS = 12

_MODULE_RE = re.compile(r"^(?:programs|virtualisation|hardware|services)\.[A-Za-z_][A-Za-z0-9_-]*$")
_PACKAGE_RE = re.compile(r"^pkgs\.([A-Za-z_][A-Za-z0-9_.-]*)$")


@dataclass(frozen=True)
class Special:
    """What options.json can't tell us: modules with unusual names, modules that
    need another one, and groups that let a user reach the program's devices or service."""

    module: str = ""
    also: tuple[str, ...] = ()
    group: str = ""
    group_text: str = ""
    group_default: bool = False


SPECIAL: dict[str, Special] = {
    "docker": Special(
        group="docker",
        group_text="Lets you run docker without sudo. Anyone in the docker group can control the whole system."),
    "virt-manager": Special(
        also=("virtualisation.libvirtd.enable",), group="libvirtd",
        group_text="Lets you manage virtual machines without a password. "
                   "Anyone in the libvirtd group can control the whole system."),
    "gnome-boxes": Special(module="virtualisation.libvirtd"),
    "wireshark": Special(
        group="wireshark", group_default=True, group_text="Lets you capture network traffic without being root."),
    "virtualbox": Special(
        module="virtualisation.virtualbox.host", group="vboxusers", group_default=True,
        group_text="Lets virtual machines use your USB devices."),
}
# Checked against nixpkgs: every other programs.* module that takes a package installs it.
WITHOUT_PACKAGE = ("programs.iay", "programs.nix-ld", "programs.oddjobd", "programs.passless")
SPECIAL_MODULES = {s.module for s in SPECIAL.values() if s.module}


@dataclass
class Option:
    """One on/off option."""

    path: str
    default: bool
    description: str = ""


@dataclass
class Module:
    """A group of options with an ``enable`` switch, like ``programs.steam``."""

    path: str
    attr: str = ""
    """The package the module installs or runs, when options.json says."""

    @property
    def enable(self) -> str:
        return f"{self.path}.enable"


@dataclass
class AdditionalConfig:
    """What "Include additional config" offers for one package."""

    module: Module
    required: list[Option] = field(default_factory=list)
    """Always switched on with it."""
    settings: list[Option] = field(default_factory=list)
    """Further options, left at their defaults unless changed."""
    group: str = ""
    group_text: str = ""
    group_default: bool = False
    provides_package: bool = False


def _text(value) -> str:
    """Defaults and descriptions are either plain or ``{"_type": ..., "text": ...}``."""
    if isinstance(value, dict):
        value = value.get("text")
    return value.strip() if isinstance(value, str) else ""


def plain_description(text: str) -> str:
    """Option descriptions are Markdown with roles: ``{option}`services.x` `` becomes ``services.x``."""
    text = re.sub(r"\{[a-z]+\}`([^`]*)`", r"\1", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = text.split("\n\n")[0].replace("`", "")
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"\s+\.$", ".", text)
    text = re.sub(r"^Whether to ", "", text)  # it's shown beside a switch, which says as much
    return text[:1].upper() + text[1:]


def _module_of(path: str) -> str:
    """The module an option belongs to, if it is one we look at."""
    for special in SPECIAL_MODULES:
        if path.startswith(special + "."):
            return special
    module = ".".join(path.split(".")[:2])
    return module if _MODULE_RE.match(module) and module != path else ""


def select(options: Iterable[tuple[str, dict]]) -> tuple[list[Module], list[Option]]:
    """Pick the modules with an ``enable`` switch, and all their on/off options, from options.json."""
    booleans: list[Option] = []
    packages: dict[str, str] = {}
    for path, data in options:
        module = _module_of(path)
        if not module or not isinstance(data, dict):
            continue
        if path == f"{module}.package":
            match = _PACKAGE_RE.match(_text(data.get("default")))
            if match:
                packages[module] = match.group(1)
        if data.get("type") != "boolean" or data.get("readOnly") or not OPTION_RE.match(path):
            continue
        default = _text(data.get("default"))
        if default not in ("true", "false"):
            if path != f"{module}.enable":
                continue  # depends on other settings, so we can't show what it is now
            default = "false"
        booleans.append(Option(path, default == "true", plain_description(_text(data.get("description")))))
    enables = {o.path for o in booleans}
    modules = [Module(m, packages.get(m, "")) for m in sorted({_module_of(o.path) for o in booleans})
               if f"{m}.enable" in enables]
    kept = {m.path for m in modules}
    return modules, [o for o in booleans if _module_of(o.path) in kept]


def iter_options_json(stream) -> Iterator[tuple[str, dict]]:
    import ijson

    return ijson.kvitems(stream, "")


def download(channel: str, timeout: int = 60) -> tuple[list[Module], list[Option]]:
    from .catalog import open_brotli

    with tempfile.TemporaryFile() as tmp:
        with urllib.request.urlopen(OPTIONS_URL.format(channel=channel), timeout=timeout) as response:
            while chunk := response.read(1 << 16):
                tmp.write(chunk)
        tmp.seek(0)
        return select(iter_options_json(open_brotli(tmp)))


def best_module(modules: list[Module], attr: str, names: Iterable[str]) -> Module | None:
    """The module for a package: one that installs exactly this package, else one with its name."""
    special = SPECIAL.get(attr)
    if special and special.module:
        return next((m for m in modules if m.path == special.module), None)
    wanted = {n.lower() for n in names if n}

    def rank(m: Module) -> tuple:
        name = m.path.split(".", 1)[1].lower()
        return (SETS.index(m.path.split(".")[0]), m.attr != attr, name not in wanted, len(m.path))

    found = [m for m in modules if m.attr == attr or m.path.split(".", 1)[1].lower() in wanted]
    return min(found, key=rank) if found else None


def build(module: Module, options: list[Option], attr: str) -> AdditionalConfig:
    """Arrange a module's options for display. ``options`` may include those in Special.also."""
    special = SPECIAL.get(attr, Special())
    required_paths = [module.enable, *special.also]
    by_path = {o.path: o for o in options}

    def order(o: Option) -> tuple:
        # Firewall ports are what people most often miss, then the options nearest the top.
        return (not o.path.lower().endswith("openfirewall"), o.path.count("."), o.path)

    settings = [
        o for o in options
        if o.path.startswith(module.path + ".") and o.path not in required_paths and o.description
        and not re.search(r"\b(deprecated|obsolete)\b", o.description, re.I)
    ]
    return AdditionalConfig(
        module=module,
        required=[by_path[p] for p in required_paths if p in by_path],
        settings=sorted(settings, key=order)[:MAX_SETTINGS],
        group=special.group, group_text=special.group_text, group_default=special.group_default,
        # programs.* modules install their package themselves. Services often don't put it on the PATH.
        provides_package=(module.path.startswith("programs.") and module.attr == attr
                          and module.path not in WITHOUT_PACKAGE),
    )


def setting_title(module: Module, path: str) -> str:
    """``programs.steam.remotePlay.openFirewall`` -> "Remote play: open firewall"."""
    parts = path.removeprefix(module.path + ".").split(".")
    if len(parts) > 1 and parts[-1] == "enable":
        parts.pop()
    words = [re.sub(r"(?<=[a-z0-9])(?=[A-Z])|[-_]", " ", p).lower() for p in parts]
    text = ": ".join(words)
    return text[:1].upper() + text[1:]
