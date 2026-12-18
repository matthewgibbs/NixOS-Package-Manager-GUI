"""Privileged helper, run as root through pkexec.

It does exactly two things:

``apply ATTR...``
    Rewrite ``/etc/nixos/nix-packages-gui.nix`` so it lists the given packages,
    then run ``nixos-rebuild switch``. If the rebuild fails the previous file is
    put back, so a bad package can never leave the configuration broken.

``upgrade``
    Update channels or the system flake's inputs and rebuild.

Every attribute is checked against a strict pattern before it is written, so
the caller cannot inject Nix code or shell arguments.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from .backends import MANAGED_FILE, is_valid_attr, render_module

SYSTEM_PATH = "/run/wrappers/bin:/run/current-system/sw/bin:/nix/var/nix/profiles/default/bin"


def _run(argv: list[str]) -> int:
    print("$ " + " ".join(argv), flush=True)
    return subprocess.call(argv, stdin=subprocess.DEVNULL)


def _write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def _uses_flake(config_dir: Path) -> bool:
    return (config_dir / "flake.nix").exists()


def apply(attrs: list[str], managed_file: Path = MANAGED_FILE, rebuild: list[str] | None = None) -> int:
    bad = [a for a in attrs if not is_valid_attr(a)]
    if bad:
        print(f"Refusing invalid package names: {', '.join(bad)}", file=sys.stderr)
        return 2
    previous = managed_file.read_text() if managed_file.exists() else None
    new_text = render_module(attrs)
    managed_file.parent.mkdir(parents=True, exist_ok=True)
    _write_atomic(managed_file, new_text)
    print(f"Wrote {managed_file} with {len(set(attrs))} package(s).", flush=True)

    if _uses_flake(managed_file.parent):
        # Flakes only see files that git knows about.
        if (managed_file.parent / ".git").exists():
            _run(["git", "-C", str(managed_file.parent), "add", "--intent-to-add", managed_file.name])

    code = _run(rebuild or ["nixos-rebuild", "switch"])
    if code != 0:
        print("The rebuild failed, so the previous package list has been restored.", flush=True)
        if previous is None:
            managed_file.unlink(missing_ok=True)
        else:
            _write_atomic(managed_file, previous)
    return code


def upgrade(config_dir: Path = MANAGED_FILE.parent) -> int:
    if _uses_flake(config_dir):
        code = _run(["nix", "--extra-experimental-features", "nix-command flakes", "flake", "update", "--flake", str(config_dir)])
        if code != 0:
            return code
        return _run(["nixos-rebuild", "switch"])
    return _run(["nixos-rebuild", "switch", "--upgrade"])


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    os.environ["PATH"] = SYSTEM_PATH + ":" + os.environ.get("PATH", "")
    if os.geteuid() != 0:
        print("This helper must be run as root (through pkexec).", file=sys.stderr)
        return 1
    if not argv:
        print("usage: nix-packages-gui-helper apply ATTR... | upgrade", file=sys.stderr)
        return 2
    command, args = argv[0], argv[1:]
    if command == "apply":
        return apply(args)
    if command == "upgrade" and not args:
        return upgrade()
    print(f"Unknown command: {command}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
