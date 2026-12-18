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
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

from .backends import MANAGED_FILE, is_valid_attr, render_module

SYSTEM_PATH = "/run/wrappers/bin:/run/current-system/sw/bin:/nix/var/nix/profiles/default/bin"


def _rebuild(*args: str) -> list[str]:
    """nixos-rebuild, asking for machine-readable progress when it supports that.

    The Python rewrite (the default from NixOS 25.11) passes --log-format on to
    Nix, which lets the app show a percentage. The older shell script didn't.
    """
    argv = ["nixos-rebuild", *args]
    path = shutil.which("nixos-rebuild", path=SYSTEM_PATH + ":" + os.environ.get("PATH", ""))
    try:
        legacy = path is not None and b"extraBuildFlags" in Path(path).resolve().read_bytes()
    except OSError:
        legacy = True
    if path and not legacy:
        argv += ["--log-format", "internal-json"]
    return argv


def _run(argv: list[str]) -> int:
    print("$ " + " ".join(argv), flush=True)
    return subprocess.call(argv, stdin=subprocess.DEVNULL)


def _write_atomic(path: Path, text: str) -> None:
    # mkstemp creates a new file with O_EXCL, so a planted symlink can't redirect the write.
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def _read_existing(path: Path) -> str | None:
    """Read the managed file without following symlinks. Returns None if it doesn't exist."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    with os.fdopen(fd) as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise OSError(f"{path} is not a regular file")
        return f.read()


def _uses_flake(config_dir: Path) -> bool:
    return (config_dir / "flake.nix").exists()


def apply(attrs: list[str], managed_file: Path = MANAGED_FILE, rebuild: list[str] | None = None) -> int:
    bad = [a for a in attrs if not is_valid_attr(a)]
    if bad:
        print(f"Refusing invalid package names: {', '.join(bad)}", file=sys.stderr)
        return 2
    try:
        previous = _read_existing(managed_file)
    except OSError as err:
        # A symlink or other special file here was not written by us; refuse to touch it.
        print(f"Refusing to change {managed_file}: {err}", file=sys.stderr)
        return 2
    new_text = render_module(attrs)
    managed_file.parent.mkdir(parents=True, exist_ok=True)
    _write_atomic(managed_file, new_text)
    print(f"Wrote {managed_file} with {len(set(attrs))} package(s).", flush=True)

    if _uses_flake(managed_file.parent):
        # Flakes only see files that git knows about.
        if (managed_file.parent / ".git").exists():
            # Disable repo-configured helpers that would run commands as root.
            _run([
                "git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
                "-C", str(managed_file.parent), "add", "--intent-to-add", "--", managed_file.name,
            ])

    code = _run(rebuild or _rebuild("switch"))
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
        return _run(_rebuild("switch"))
    return _run(_rebuild("switch", "--upgrade"))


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
