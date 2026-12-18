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

    @classmethod
    def load(cls, path: Path | None = None) -> "Settings":
        path = path or config_path()
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            return cls()
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known and isinstance(v, str)})

    def save(self, path: Path | None = None) -> None:
        path = path or config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(self), indent=2) + "\n")
