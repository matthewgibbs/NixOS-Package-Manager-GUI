"""User preferences, kept as a small JSON file."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, fields
from pathlib import Path


def config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return Path(base) / "nix-packages-gui" / "settings.json"


@dataclass
class Settings:
    install_target: str = "profile"
    """Where Install puts packages by default: "profile" (just me) or "system"."""
    flake: str = "nixpkgs"
    """Flake that `nix profile` installs from."""
    channel: str = ""
    """Channel the catalog is downloaded from. Empty means detect from the system."""
    system_config_dir: str = "/etc/nixos"
    """Folder holding the NixOS configuration (and flake.nix, if it is a flake)."""
    flake_host: str = ""
    """nixosConfigurations name to rebuild. Empty means this computer's host name."""
    home_manager_dir: str = ""
    """Home Manager configuration folder. Empty means ~/.config/home-manager."""
    show_flathub: bool = True
    """Also list Flathub apps that nixpkgs doesn't have."""

    auto_refresh: bool = True
    """Refresh the package list by itself when it is more than a day old."""
    preview: bool = True
    """Show what will be downloaded and changed before installing or updating."""

    @classmethod
    def load(cls, path: Path | None = None) -> "Settings":
        path = path or config_path()
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            return cls()
        types = {f.name: type(f.default) for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in types and isinstance(v, types[k])})

    def save(self, path: Path | None = None) -> None:
        path = path or config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(self), indent=2) + "\n")
