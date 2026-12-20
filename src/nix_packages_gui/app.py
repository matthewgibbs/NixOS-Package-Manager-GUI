from __future__ import annotations

import sys

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gio, Gtk  # noqa: E402

from . import APP_ID, APP_NAME, __version__  # noqa: E402


class Application(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        self._add_action("quit", lambda *_: self.quit(), ["<primary>q"])
        self._add_action("about", self._on_about)

    def _add_action(self, name, callback, accels=None):
        action = Gio.SimpleAction.new(name, None)
        action.connect("activate", callback)
        self.add_action(action)
        if accels:
            self.set_accels_for_action(f"app.{name}", accels)

    def do_activate(self):
        from .window import Window

        window = self.props.active_window or Window(application=self)
        window.present()

    def _on_about(self, *_):
        about = Adw.AboutDialog(
            application_name=APP_NAME,
            application_icon=APP_ID,
            version=__version__,
            comments="Find and install software from nixpkgs.",
            website="https://github.com/matthewgibbs/nixos-package-manager-gui",
            license_type=Gtk.License.GPL_3_0,
        )
        about.present(self.props.active_window)


def main() -> int:
    if "--check-updates" in sys.argv[1:]:
        from .updates import check

        return check()
    return Application().run(sys.argv)
