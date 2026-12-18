"""Try a package without installing it.

The package is built (or downloaded) into the Nix store without being added
to any profile. A desktop app is then started directly; a command-line tool
opens in a terminal with the package on its PATH. Nothing is installed, and
the next garbage collection removes it again.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from typing import Sequence

# Terminal emulators and how to make each run a command.
TERMINALS: list[tuple[str, list[str]]] = [
    ("xdg-terminal-exec", []),
    ("kgx", ["--"]),
    ("gnome-terminal", ["--"]),
    ("ptyxis", ["--"]),
    ("konsole", ["-e"]),
    ("xfce4-terminal", ["-x"]),
    ("alacritty", ["-e"]),
    ("kitty", []),
    ("foot", []),
    ("wezterm", ["start", "--"]),
    ("xterm", ["-e"]),
]

SHELL_SCRIPT = (
    'export PATH="$1:$PATH"; '
    "printf '\\n  %s is ready to try. Nothing has been installed.\\n  Close this window when you are done.\\n\\n' \"$2\"; "
    'exec "${SHELL:-sh}"'
)


def find_terminal(which=shutil.which) -> list[str] | None:
    for name, args in TERMINALS:
        path = which(name)
        if path:
            return [path, *args]
    return None


def bin_dirs(out_paths: Sequence[str]) -> list[str]:
    return [os.path.join(p, "bin") for p in out_paths if os.path.isdir(os.path.join(p, "bin"))]


def program_in(out_paths: Sequence[str], program: str) -> str | None:
    if not program or "/" in program:
        return None
    for directory in bin_dirs(out_paths):
        path = os.path.join(directory, program)
        if os.access(path, os.X_OK):
            return path
    return None


def terminal_command(terminal: list[str], out_paths: Sequence[str], name: str) -> list[str]:
    path = ":".join(bin_dirs(out_paths))
    return [*terminal, "sh", "-c", SHELL_SCRIPT, "sh", path, name]


def spawn(argv: Sequence[str]) -> None:
    """Start a program that outlives us, without tying up our output."""
    subprocess.Popen(
        list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
