"""Flatpak apps from Flathub, for desktop apps that nixpkgs doesn't have.

Apps install for the current user (``flatpak --user``), so no password is
needed. NixOS needs ``services.flatpak.enable = true;`` once for Flatpak
itself; the app's NixOS module can turn that on.
"""

from __future__ import annotations

import re
import shutil
import subprocess

from .backends import InstalledPackage, LineCallback, ProgressCallback, run_command

FLATHUB_REPO = "https://dl.flathub.org/repo/flathub.flatpakrepo"
PREFIX = "flathub:"
APP_ID_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*(\.[A-Za-z0-9_-]+){2,}$")


def is_flatpak_attr(attr: str) -> bool:
    return attr.startswith(PREFIX)


def app_id_of(attr: str) -> str:
    app_id = attr.removeprefix(PREFIX)
    if not APP_ID_RE.match(app_id):
        raise ValueError(f"Not a valid Flatpak app id: {app_id!r}")
    return app_id


def parse_columns(output: str, n: int) -> list[list[str]]:
    rows = []
    for line in output.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        rows.append((parts + [""] * n)[:n])
    return rows


class FlatpakBackend:
    source = "flatpak"

    def __init__(self, flatpak: str = "flatpak"):
        self.flatpak = flatpak

    def available(self) -> bool:
        return shutil.which(self.flatpak) is not None

    def _output(self, *args: str) -> str:
        try:
            proc = subprocess.run([self.flatpak, *args], capture_output=True, text=True, timeout=120)
        except (OSError, subprocess.SubprocessError):
            return ""
        return proc.stdout if proc.returncode == 0 else ""

    def list_installed(self) -> list[InstalledPackage]:
        if not self.available():
            return []
        rows = parse_columns(self._output("list", "--app", "--columns=application,version,installation"), 3)
        return [
            InstalledPackage(name=f"{app_id}@{where or 'user'}", attr=PREFIX + app_id, store_paths=[],
                             source=self.source, known_version=version)
            for app_id, version, where in rows if APP_ID_RE.match(app_id)
        ]

    def updates(self) -> dict[str, str]:
        """App ids with an update waiting, and the new version when Flathub says."""
        if not self.available():
            return {}
        rows = parse_columns(self._output("remote-ls", "--updates", "--app", "--columns=application,version"), 2)
        return {PREFIX + app_id: version or "new version" for app_id, version in rows if APP_ID_RE.match(app_id)}

    def _run(self, argv: list[str], on_line: LineCallback | None, on_progress: ProgressCallback | None) -> int:
        return run_command([self.flatpak, *argv], on_line, None, on_progress, percent_progress=True)

    def install(self, attr: str, on_line: LineCallback | None = None, on_progress: ProgressCallback | None = None) -> int:
        app_id = app_id_of(attr)
        code = self._run(["remote-add", "--user", "--if-not-exists", "flathub", FLATHUB_REPO], on_line, None)
        if code != 0:
            return code
        return self._run(["install", "--user", "--noninteractive", "-y", "flathub", app_id], on_line, on_progress)

    @staticmethod
    def _split(name: str) -> tuple[str, str]:
        app_id, _, where = name.partition("@")
        app_id_of(PREFIX + app_id)
        return app_id, ("--system" if where == "system" else "--user")

    def remove(self, name: str, on_line: LineCallback | None = None, on_progress: ProgressCallback | None = None) -> int:
        app_id, where = self._split(name)
        return self._run(["uninstall", where, "--noninteractive", "-y", app_id], on_line, on_progress)

    def upgrade(self, name: str, on_line: LineCallback | None = None, on_progress: ProgressCallback | None = None) -> int:
        app_id, where = self._split(name)
        return self._run(["update", where, "--noninteractive", "-y", app_id], on_line, on_progress)

    def upgrade_all(self, on_line: LineCallback | None = None, on_progress: ProgressCallback | None = None) -> int:
        return self._run(["update", "--noninteractive", "-y"], on_line, on_progress)

    def launch_command(self, attr: str) -> list[str]:
        return [self.flatpak, "run", app_id_of(attr)]

    def preview(self, attr: str):
        """The download and installed size of an app that isn't installed yet."""
        from .preview import Preview, PreviewFailed

        info = self._output("remote-info", "--user", "flathub", app_id_of(attr))
        download, installed = parse_size(info, "Download"), parse_size(info, "Installed")
        if not download:
            raise PreviewFailed("Flatpak doesn’t say how big it is")
        return Preview(download=download, unpacked=installed, fetched=[attr])


_SIZE_UNITS = {"bytes": 1, "kB": 10**3, "MB": 10**6, "GB": 10**9}


def parse_size(info: str, label: str) -> int:
    """Read "Download: 85.2 MB" from ``flatpak remote-info`` (it puts a no-break space before the unit)."""
    match = re.search(rf"^\s*{label}:\s*([\d.]+)\s*(bytes|kB|MB|GB)", info, re.M)
    return int(float(match[1]) * _SIZE_UNITS[match[2]]) if match else 0
