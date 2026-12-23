"""The preview shown before a change, and the "Include additional config" section."""

from __future__ import annotations

import getpass
from typing import TYPE_CHECKING, Callable

from gi.repository import Adw, Gtk

from . import options
from .backends import USER_RE, CancelToken, ExtraConfig, cancellable
from .preview import Preview, PreviewFailed

if TYPE_CHECKING:
    from .window import Window


def _label(text: str, *css: str) -> Gtk.Label:
    label = Gtk.Label(label=text, xalign=0, wrap=True)
    for name in css:
        label.add_css_class(name)
    return label


class ChangeDialog(Adw.AlertDialog):
    """Asks before a change, and shows what it will download and change once Nix has worked that out.

    The button works straight away, so nobody has to wait for the preview.
    """

    def __init__(self, heading: str, body: str, confirm: str, on_confirm: Callable[[], None],
                 work: Callable[[], Preview] | None = None, details: list[str] | None = None,
                 details_title: str = "", careful: bool = False):
        super().__init__(heading=heading, body=body)
        self.token = CancelToken()
        self.box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        if details:
            self.box.append(self._list(details_title, details, expanded=len(details) <= 6))
        if work is not None:
            self.spinner = Adw.Spinner()
            self.status = _label("Working out what this will download…", "dim-label")
            self.status.set_hexpand(True)
            row = Gtk.Box(spacing=8)
            row.append(self.spinner)
            row.append(self.status)
            self.box.append(row)
        if details or work is not None:
            self.set_extra_child(self.box)
        self.add_response("cancel", "Cancel")
        self.add_response("confirm", confirm)
        self.set_response_appearance("confirm", Adw.ResponseAppearance.SUGGESTED)
        self.set_default_response("cancel" if careful else "confirm")
        self.set_close_response("cancel")
        self.connect("response", lambda _d, r: self._respond(r, on_confirm))
        if work is not None:
            self._start(work)

    def _respond(self, response: str, on_confirm: Callable[[], None]) -> None:
        self.token.cancel()  # the answer is in, so stop working on the preview
        if response == "confirm":
            on_confirm()

    @staticmethod
    def _list(title: str, lines: list[str], expanded: bool) -> Gtk.Widget:
        text = _label("\n".join(lines), "caption")
        text.set_selectable(True)
        scroller = Gtk.ScrolledWindow(child=text, hscrollbar_policy=Gtk.PolicyType.NEVER,
                                      propagate_natural_height=True, max_content_height=180, margin_top=6)
        return Gtk.Expander(label=title, child=scroller, expanded=expanded)

    def _start(self, work: Callable[[], Preview]) -> None:
        from .window import run_in_thread

        def run():
            with cancellable(self.token):
                return work()

        run_in_thread(run, self._show)

    def _show(self, result) -> None:
        if self.token.cancelled:
            return
        self.spinner.set_visible(False)
        if isinstance(result, Exception):
            self.status.set_label("Couldn’t work out the download size. You can still go ahead.")
            if isinstance(result, PreviewFailed):
                self.status.set_tooltip_text(str(result))
            return
        self.status.remove_css_class("dim-label")
        self.status.set_label(result.text)
        if result.changes:
            n = len(result.changes)
            self.box.append(self._list(f"{n} version change{'s' if n != 1 else ''}", result.changes, expanded=n <= 6))


class AdditionalConfigGroup(Adw.PreferencesGroup):
    """"Include additional config": the NixOS options that go with a package, as switches."""

    def __init__(self, config: options.AdditionalConfig, window: "Window", saved: ExtraConfig | None,
                 active: bool, on_changed: Callable[[], None], on_save: Callable[[], None]):
        super().__init__()
        self.config = config
        self.saved = saved
        self.on_changed = on_changed
        user = getpass.getuser()
        self.member = f"{user}:{config.group}" if config.group and USER_RE.match(user) else ""

        self.expander = Adw.ExpanderRow(
            title="Include additional config",
            subtitle=f"Sets {config.module.enable} and related NixOS options. Installs system-wide.",
            use_markup=False, show_enable_switch=True, enable_expansion=active,
        )
        self.switches: dict[str, tuple[Adw.SwitchRow, bool]] = {}
        for option in config.required:
            row = Adw.ActionRow(title=option.path, subtitle=option.description, use_markup=False)
            row.add_suffix(Gtk.Image(icon_name="object-select-symbolic", tooltip_text="Always included"))
            self.expander.add_row(row)
        self.group_row: Adw.SwitchRow | None = None
        if self.member:
            on = self.member in saved.groups if saved else config.group_default
            self.group_row = Adw.SwitchRow(title=f"Add me to the {config.group} group", subtitle=config.group_text,
                                           use_markup=False, active=on)
            self.group_row.connect("notify::active", lambda *_: self._changed())
            self.expander.add_row(self.group_row)
        for option in config.settings:
            value = saved.options.get(option.path, option.default) if saved else option.default
            row = Adw.SwitchRow(title=options.setting_title(config.module, option.path), subtitle=option.description,
                                use_markup=False, active=value, tooltip_text=option.path)
            row.connect("notify::active", lambda *_: self._changed())
            self.switches[option.path] = (row, option.default)
            self.expander.add_row(row)
        self.expander.connect("notify::enable-expansion", lambda *_: self._changed())
        self.add(self.expander)
        self.save_button = Gtk.Button(label="Apply config", halign=Gtk.Align.START, margin_top=12, visible=False)
        self.save_button.add_css_class("pill")
        self.save_button.add_css_class("suggested-action")
        self.save_button.connect("clicked", lambda *_: on_save())
        self.add(self.save_button)

    @property
    def active(self) -> bool:
        return self.expander.get_enable_expansion()

    def set_active(self, active: bool) -> None:
        self.expander.set_enable_expansion(active)

    def _changed(self) -> None:
        self.on_changed()

    def value(self) -> ExtraConfig:
        """What is switched on now. Options left at their default aren't written out."""
        if not self.active:
            return ExtraConfig()
        chosen = {o.path: True for o in self.config.required}
        chosen.update({path: row.get_active() for path, (row, default) in self.switches.items()
                       if row.get_active() != default})
        groups = [self.member] if self.group_row is not None and self.group_row.get_active() else []
        return ExtraConfig(chosen, groups, self.config.provides_package)

    def differs_from_saved(self) -> bool:
        now, saved = self.value(), self.saved or ExtraConfig()
        return (now.options, now.groups) != (saved.options, saved.groups)
