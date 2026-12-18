"""The main window: Explore (search), Installed, package details and activity."""

from __future__ import annotations

import threading
import time
from typing import Callable

from gi.repository import Adw, Gdk, GLib, Gtk, Pango

from . import APP_NAME
from .backends import (
    InstalledPackage,
    ProfileBackend,
    SystemBackend,
    current_system,
)
from .catalog import Catalog, Package, detect_channel
from .operations import Operation, OperationQueue
from .settings import Settings

# Shown on the Explore page before the user searches, like Discover's front page.
FEATURED = [
    "firefox", "chromium", "thunderbird", "libreoffice", "vlc", "mpv",
    "gimp", "inkscape", "krita", "blender", "obs-studio", "audacity",
    "vscodium", "kdePackages.kate", "telegram-desktop", "signal-desktop",
    "transmission_4-gtk", "steam", "discord", "spotify",
]

TARGET_LABELS = {"profile": "Just for me", "system": "System-wide"}


def run_in_thread(work: Callable, done: Callable | None = None) -> None:
    """Run ``work()`` in a thread and pass its result to ``done`` on the main thread."""

    def target():
        try:
            result = work()
        except Exception as err:  # surface errors to the callback
            result = err
        if done:
            GLib.idle_add(lambda: (done(result), False)[1])

    threading.Thread(target=target, daemon=True).start()


def icon_name_for(pkg: Package | None, attr: str = "") -> str:
    """Use the app's own icon when the icon theme has it, else a generic package icon."""
    display = Gdk.Display.get_default()
    if display is not None:
        theme = Gtk.IconTheme.get_for_display(display)
        candidates = []
        if pkg:
            candidates += [pkg.main_program, pkg.pname]
        candidates += [attr.rsplit(".", 1)[-1]]
        for name in candidates:
            if name and theme.has_icon(name):
                return name
    return "package-x-generic"


def package_icon(pkg: Package | None, attr: str, size: int) -> Gtk.Widget:
    """The app's icon if the icon theme has one, otherwise a coloured initial like Discover."""
    name = icon_name_for(pkg, attr)
    if name != "package-x-generic":
        return Gtk.Image(icon_name=name, pixel_size=size)
    label = (pkg.display_name if pkg else attr.rsplit(".", 1)[-1]) or "?"
    return Adw.Avatar(size=size, text=label, show_initials=True)


def clear_box(box: Gtk.Widget) -> None:
    child = box.get_first_child()
    while child is not None:
        nxt = child.get_next_sibling()
        box.remove(child)
        child = nxt


class Window(Adw.ApplicationWindow):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.set_title(APP_NAME)
        self.set_default_size(980, 720)
        self.set_size_request(360, 294)  # lets the narrow (phone) layout kick in cleanly

        self.settings = Settings.load()
        self.catalog = Catalog()
        self.catalog_lock = threading.Lock()
        self.profile = ProfileBackend(flake=self.settings.flake)
        self.system = SystemBackend()
        self.system_available = SystemBackend.available()
        self.system_imported = False
        self.queue = OperationQueue()
        self.queue.connect("changed", self._on_queue_changed)
        self.queue.connect("finished", self._on_operation_finished)

        self.installed: dict[str, list[InstalledPackage]] = {}
        self.profile_items: list[InstalledPackage] = []
        self.system_items: list[InstalledPackage] = []
        self.search_serial = 0
        self.detail_page: DetailPage | None = None

        self._build_ui()
        self._install_actions()
        self.reload_installed()
        if self.catalog.is_ready():
            self._show_catalog_ready()
        else:
            self.refresh_catalog()

    # -- layout ---------------------------------------------------------------

    def _build_ui(self) -> None:
        self.toasts = Adw.ToastOverlay()
        self.nav = Adw.NavigationView()
        self.toasts.set_child(self.nav)
        self.set_content(self.toasts)

        self.stack = Adw.ViewStack()
        self.stack.add_titled_with_icon(self._build_explore(), "explore", "Explore", "system-search-symbolic")
        self.stack.add_titled_with_icon(self._build_installed(), "installed", "Installed", "emblem-ok-symbolic")

        header = Adw.HeaderBar()
        switcher = Adw.ViewSwitcher(stack=self.stack, policy=Adw.ViewSwitcherPolicy.WIDE)
        header.set_title_widget(switcher)

        self.activity_spinner = Adw.Spinner()
        self.activity_label = Gtk.Label(label="Activity")
        activity_box = Gtk.Box(spacing=6)
        activity_box.append(self.activity_spinner)
        activity_box.append(self.activity_label)
        self.activity_button = Gtk.Button(child=activity_box, tooltip_text="Show what is being installed")
        self.activity_button.connect("clicked", lambda *_: self.show_activity())
        self.activity_button.set_visible(False)
        header.pack_start(self.activity_button)

        menu = Gtk.MenuButton(icon_name="open-menu-symbolic", tooltip_text="Main menu", primary=True)
        model = Gio_menu(
            [
                ("Refresh package list", "win.refresh-catalog"),
                ("Preferences", "win.preferences"),
                ("Activity", "win.activity"),
                ("About Nix Packages", "app.about"),
            ]
        )
        menu.set_menu_model(model)
        header.pack_end(menu)

        self.banner = Adw.Banner()
        self.banner.connect("button-clicked", lambda *_: self.show_system_setup())

        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(header)
        toolbar.add_top_bar(self.banner)
        toolbar.set_content(self.stack)
        switcher_bar = Adw.ViewSwitcherBar(stack=self.stack)
        toolbar.add_bottom_bar(switcher_bar)

        breakpoint = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 550sp"))
        breakpoint.add_setter(switcher_bar, "reveal", True)
        breakpoint.add_setter(switcher, "visible", False)
        self.add_breakpoint(breakpoint)

        self.main_page = Adw.NavigationPage(title=APP_NAME, tag="main", child=toolbar)
        self.nav.add(self.main_page)

    def _install_actions(self) -> None:
        from gi.repository import Gio

        def add(name, cb, accels=None):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", lambda *_: cb())
            self.add_action(action)
            if accels:
                self.get_application().set_accels_for_action(f"win.{name}", accels)

        add("refresh-catalog", self.refresh_catalog)
        add("preferences", self.show_preferences, ["<primary>comma"])
        add("activity", self.show_activity)
        add("search", self.focus_search, ["<primary>f"])

    # -- explore --------------------------------------------------------------

    def _build_explore(self) -> Gtk.Widget:
        self.search_entry = Gtk.SearchEntry(placeholder_text="Search packages", hexpand=True)
        self.search_entry.connect("search-changed", self._on_search_changed)
        self.search_entry.connect("activate", self._on_search_activate)
        self.search_entry.set_key_capture_widget(self)
        entry_clamp = Adw.Clamp(maximum_size=720, child=self.search_entry)
        entry_clamp.set_margin_top(12)
        entry_clamp.set_margin_bottom(12)
        entry_clamp.set_margin_start(12)
        entry_clamp.set_margin_end(12)

        self.explore_stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, vexpand=True)

        # Loading the catalog
        self.catalog_progress = Gtk.ProgressBar(show_text=True, valign=Gtk.Align.CENTER)
        loading_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        loading_box.append(self.catalog_progress)
        retry = Gtk.Button(label="Try again", halign=Gtk.Align.CENTER, visible=False)
        retry.add_css_class("pill")
        retry.connect("clicked", lambda *_: self.refresh_catalog())
        self.catalog_retry = retry
        loading_box.append(retry)
        self.loading_status = Adw.StatusPage(
            icon_name="folder-download-symbolic",
            title="Getting the package list",
            description="This happens once and takes about a minute.",
            child=Adw.Clamp(maximum_size=360, child=loading_box),
        )
        self.explore_stack.add_named(self.loading_status, "loading")

        # Front page with featured apps
        self.featured_box = Gtk.FlowBox(
            selection_mode=Gtk.SelectionMode.NONE, homogeneous=True,
            min_children_per_line=1, max_children_per_line=4,
            column_spacing=12, row_spacing=12,
        )
        self.featured_box.connect("child-activated", self._on_featured_activated)
        self.front_caption = Gtk.Label(xalign=0, wrap=True)
        self.front_caption.add_css_class("dim-label")
        heading = Gtk.Label(label="Popular applications", xalign=0)
        heading.add_css_class("title-2")
        front = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        front.set_margin_start(12)
        front.set_margin_end(12)
        front.set_margin_bottom(24)
        front.append(heading)
        front.append(self.front_caption)
        front.append(self.featured_box)
        self.explore_stack.add_named(
            Gtk.ScrolledWindow(child=Adw.Clamp(maximum_size=1000, child=front), hscrollbar_policy=Gtk.PolicyType.NEVER),
            "front",
        )

        # Results
        self.results_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.results_list.add_css_class("boxed-list")
        self.results_list.connect("row-activated", self._on_result_activated)
        self.results_caption = Gtk.Label(xalign=0, hexpand=True, wrap=True)
        self.results_caption.add_css_class("dim-label")
        self.libraries_check = Gtk.CheckButton(label="Include libraries and plugins")
        self.libraries_check.set_tooltip_text(
            "Also show packages from language and plugin sets, like python3Packages or vimPlugins"
        )
        self.libraries_check.connect("toggled", lambda *_: self._on_search_changed(self.search_entry))
        caption_row = Gtk.Box(spacing=12)
        caption_row.append(self.results_caption)
        caption_row.append(self.libraries_check)
        results_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        results_box.set_margin_start(12)
        results_box.set_margin_end(12)
        results_box.set_margin_bottom(24)
        results_box.append(caption_row)
        results_box.append(self.results_list)
        self.results_scroller = Gtk.ScrolledWindow(
            child=Adw.Clamp(maximum_size=900, child=results_box), hscrollbar_policy=Gtk.PolicyType.NEVER
        )
        self.explore_stack.add_named(self.results_scroller, "results")

        search_libraries = Gtk.Button(label="Search libraries and plugins too", halign=Gtk.Align.CENTER)
        search_libraries.add_css_class("pill")
        search_libraries.connect("clicked", lambda *_: self.libraries_check.set_active(True))
        self.empty_status = Adw.StatusPage(
            icon_name="system-search-symbolic",
            title="No packages found",
            description="Try a different or shorter search.",
            child=search_libraries,
        )
        self.search_libraries_button = search_libraries
        self.explore_stack.add_named(self.empty_status, "empty")

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.append(entry_clamp)
        box.append(self.explore_stack)
        return box

    def focus_search(self) -> None:
        self.nav.pop_to_tag("main")
        self.stack.set_visible_child_name("explore")
        self.search_entry.grab_focus()

    def _show_catalog_ready(self) -> None:
        channel = self.catalog.info("channel") or "nixpkgs"
        updated = self.catalog.info("updated")
        when = time.strftime("%d %B %Y", time.localtime(int(updated))) if updated else "unknown"
        self.front_caption.set_label(
            f"{self.catalog.count():,} packages from {channel}, updated {when}. Type to search them all."
        )
        self._fill_featured()
        if self.search_entry.get_text().strip():
            self._on_search_changed(self.search_entry)
        else:
            self.explore_stack.set_visible_child_name("front")

    def _fill_featured(self) -> None:
        clear_box(self.featured_box)
        for attr in FEATURED:
            with self.catalog_lock:
                pkg = self.catalog.get(attr)
            if pkg is None or pkg.broken:
                continue
            self.featured_box.append(FeaturedCard(pkg))

    def _on_featured_activated(self, _box, child) -> None:
        self.show_details(child.package)

    def _on_search_activate(self, entry) -> None:
        row = self.results_list.get_row_at_index(0)
        if row is not None and self.explore_stack.get_visible_child_name() == "results":
            self.show_details(row.package)

    def _on_search_changed(self, entry) -> None:
        if not self.catalog.is_ready():
            return
        self.stack.set_visible_child_name("explore")
        query = entry.get_text().strip()
        self.search_serial += 1
        serial = self.search_serial
        if not query:
            self.explore_stack.set_visible_child_name("front")
            return

        include_libraries = self.libraries_check.get_active()

        def work():
            with self.catalog_lock:
                return self.catalog.search(query, limit=200, include_libraries=include_libraries)

        def done(results):
            if serial != self.search_serial:
                return  # a newer search has started
            if isinstance(results, Exception):
                self.toast(f"Search failed: {results}")
                return
            self._show_results(query, results)

        run_in_thread(work, done)

    def _show_results(self, query: str, results: list[Package]) -> None:
        self.results_list.remove_all()
        if not results:
            self.search_libraries_button.set_visible(not self.libraries_check.get_active())
            self.explore_stack.set_visible_child_name("empty")
            return
        for pkg in results:
            self.results_list.append(PackageRow(pkg, self.install_state(pkg.attr)))
        count = "The best 200 results" if len(results) >= 200 else f"{len(results)} result{'s' if len(results) != 1 else ''}"
        hint = ". Add words to narrow it down." if len(results) >= 200 else ""
        self.results_caption.set_label(f"{count} for “{query}”{hint}")
        self.explore_stack.set_visible_child_name("results")
        self.results_scroller.get_vadjustment().set_value(0)

    def _on_result_activated(self, _list, row) -> None:
        self.show_details(row.package)

    def _refresh_result_states(self) -> None:
        row = self.results_list.get_first_child()
        while row is not None:
            if isinstance(row, PackageRow):
                row.set_state(self.install_state(row.package.attr))
            row = row.get_next_sibling()

    # -- catalog ----------------------------------------------------------------

    def refresh_catalog(self) -> None:
        channel = self.settings.channel or detect_channel()
        self.catalog_retry.set_visible(False)
        self.loading_status.set_title("Getting the package list")
        self.loading_status.set_description(f"Downloading every package in {channel}. This takes about a minute.")
        self.catalog_progress.set_fraction(0)
        self.catalog_progress.set_text("Starting")
        self.explore_stack.set_visible_child_name("loading")
        self.stack.set_visible_child_name("explore")

        def progress(text: str, fraction: float | None) -> None:
            def update():
                self.catalog_progress.set_text(text)
                if fraction is None:
                    self.catalog_progress.pulse()
                else:
                    self.catalog_progress.set_fraction(fraction)
                return False

            GLib.idle_add(update)

        def work():
            # Build into a separate Catalog so searches keep using the old one meanwhile.
            fresh = Catalog(self.catalog.path)
            try:
                return fresh.refresh(channel, progress)
            finally:
                fresh.close()

        def done(result):
            if isinstance(result, Exception):
                self.loading_status.set_title("Couldn’t get the package list")
                # StatusPage descriptions are Pango markup; errors like "<urlopen error ...>" aren't.
                self.loading_status.set_description(
                    GLib.markup_escape_text(str(result))
                    + "\n\nCheck your internet connection, or pick another channel in Preferences."
                )
                self.catalog_retry.set_visible(True)
                return
            with self.catalog_lock:
                self.catalog.close()
            self.toast(f"Package list updated: {result:,} packages")
            self._show_catalog_ready()

        run_in_thread(work, done)

    # -- installed --------------------------------------------------------------

    def _build_installed(self) -> Gtk.Widget:
        self.profile_group = Adw.PreferencesGroup(
            title="Installed for you",
            description="Packages in your Nix profile. They are available to your user straight away.",
        )
        update_profile = Gtk.Button(label="Update all", valign=Gtk.Align.CENTER)
        update_profile.connect("clicked", lambda *_: self.upgrade("profile"))
        self.profile_group.set_header_suffix(update_profile)
        self.profile_rows: list[Gtk.Widget] = []

        self.system_group = Adw.PreferencesGroup(
            title="Installed system-wide",
            description="Packages this app has added to your NixOS configuration.",
        )
        update_system = Gtk.Button(label="Update system", valign=Gtk.Align.CENTER)
        update_system.connect("clicked", lambda *_: self.upgrade("system"))
        self.system_group.set_header_suffix(update_system)
        self.system_rows: list[Gtk.Widget] = []

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24)
        for side in ("top", "bottom", "start", "end"):
            getattr(box, f"set_margin_{side}")(18)
        box.append(self.profile_group)
        box.append(self.system_group)
        return Gtk.ScrolledWindow(child=Adw.Clamp(maximum_size=900, child=box), hscrollbar_policy=Gtk.PolicyType.NEVER)

    def reload_installed(self) -> None:
        def work():
            profile = self.profile.list_installed()
            system = self.system.list_installed() if self.system_available else []
            imported = self.system.is_imported() if self.system_available else False
            return profile, system, imported

        def done(result):
            if isinstance(result, Exception):
                self.toast(f"Couldn’t read installed packages: {result}")
                return
            self.profile_items, self.system_items, self.system_imported = result
            self.installed = {}
            for item in self.profile_items + self.system_items:
                if item.attr:
                    self.installed.setdefault(item.attr, []).append(item)
            self._fill_installed()
            self._refresh_result_states()
            self._update_banner()
            if self.detail_page is not None:
                self.detail_page.update_state()

        run_in_thread(work, done)

    def _fill_installed(self) -> None:
        for group, rows, items, empty in (
            (self.profile_group, self.profile_rows, self.profile_items, "Nothing installed for your user yet."),
            (self.system_group, self.system_rows, self.system_items, "Nothing installed system-wide through this app yet."),
        ):
            for row in rows:
                group.remove(row)
            rows.clear()
            if not items:
                row = Adw.ActionRow(title=empty)
                row.add_css_class("dim-label")
                group.add(row)
                rows.append(row)
                continue
            for item in sorted(items, key=lambda i: (i.attr or i.name).lower()):
                with self.catalog_lock:
                    pkg = self.catalog.get(item.attr) if item.attr and self.catalog.is_ready() else None
                row = InstalledRow(item, pkg, self)
                group.add(row)
                rows.append(row)
        self.system_group.set_visible(self.system_available)

    def install_state(self, attr: str) -> str:
        if attr in self.queue.pending_attrs():
            return "working"
        return "installed" if attr in self.installed else ""

    def _update_banner(self) -> None:
        needs_setup = (
            self.system_available
            and not self.system_imported
            and (self.settings.install_target == "system" or bool(self.system_items))
        )
        if needs_setup:
            self.banner.set_title("Finish setting up system-wide installs")
            self.banner.set_button_label("Show me how")
            self.banner.set_revealed(True)
        else:
            self.banner.set_revealed(False)

    # -- details ----------------------------------------------------------------

    def show_details(self, pkg: Package) -> None:
        page = DetailPage(pkg, self)
        self.detail_page = page
        page.connect("hidden", self._on_detail_hidden)
        self.nav.push(page)

    def _on_detail_hidden(self, page) -> None:
        if self.detail_page is page:
            self.detail_page = None

    # -- install / remove ---------------------------------------------------------

    def request_install(self, pkg: Package, target: str) -> None:
        warnings = []
        if pkg.broken:
            warnings.append("It is marked as broken in nixpkgs, so it will probably fail to build.")
        if not pkg.supports(current_system()):
            warnings.append(f"It isn’t listed as supporting {current_system()}.")
        if pkg.insecure:
            warnings.append("It is marked as insecure: it has known security problems.")
        if pkg.unfree:
            if target == "system":
                warnings.append(
                    "It has an unfree license. Your configuration needs "
                    "nixpkgs.config.allowUnfree = true; for this to work."
                )
            else:
                warnings.append(f"It has an unfree license ({pkg.license or 'proprietary'}).")
        if target == "system" and not self.system_imported:
            warnings.append(
                "Your NixOS configuration doesn’t import nix-packages-gui.nix yet, so the package "
                "won’t appear until it does. Use “Show me how” in the banner for the one-line change."
            )

        def go():
            self._enqueue_install(pkg, target)

        if not warnings:
            go()
            return
        dialog = Adw.AlertDialog(
            heading=f"Install {pkg.display_name}?",
            body="\n\n".join(warnings),
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("install", "Install anyway")
        dialog.set_response_appearance("install", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("cancel")
        dialog.connect("response", lambda _d, r: go() if r == "install" else None)
        dialog.present(self)

    def _enqueue_install(self, pkg: Package, target: str) -> None:
        name = pkg.display_name
        if target == "system":
            run = lambda on_line: self.system.install(pkg.attr, on_line)  # noqa: E731
            title = f"Install {name} system-wide"
            done = f"Installed {name} system-wide"
        else:
            run = lambda on_line: self.profile.install(  # noqa: E731
                pkg.attr, on_line, allow_unfree=pkg.unfree, allow_insecure=pkg.insecure
            )
            title = f"Install {name}"
            done = f"Installed {name}"
        self.queue.add(Operation(title=title, run=run, attr=pkg.attr, done_message=done,
                                 failed_message=f"Couldn’t install {name}"))
        self.toast(f"Installing {name}…")
        self._refresh_result_states()
        if self.detail_page is not None:
            self.detail_page.update_state()

    def request_remove(self, item: InstalledPackage) -> None:
        name = item.attr or item.name
        if item.source == "system":
            run = lambda on_line: self.system.remove(item.attr, on_line)  # noqa: E731
            title = f"Remove {name} from the system"
        else:
            run = lambda on_line: self.profile.remove(item.name, on_line)  # noqa: E731
            title = f"Remove {name}"
        self.queue.add(Operation(title=title, run=run, attr=item.attr, done_message=f"Removed {name}",
                                 failed_message=f"Couldn’t remove {name}"))
        self.toast(f"Removing {name}…")
        self._refresh_result_states()
        if self.detail_page is not None:
            self.detail_page.update_state()

    def confirm_remove(self, item: InstalledPackage, name: str) -> None:
        where = "from the system. This rebuilds NixOS and asks for your password" if item.source == "system" else "for your user"
        dialog = Adw.AlertDialog(heading=f"Remove {name}?", body=f"This uninstalls it {where}.")
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("remove", "Remove")
        dialog.set_response_appearance("remove", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect("response", lambda _d, r: self.request_remove(item) if r == "remove" else None)
        dialog.present(self)

    def find_app(self, pkg: Package | None):
        """The installed desktop app for a package, matched on its main program, if any."""
        from gi.repository import Gio

        if pkg is None or not pkg.main_program or pkg.attr not in self.installed:
            return None
        for info in Gio.AppInfo.get_all():
            exe = info.get_executable() or ""
            if exe.rsplit("/", 1)[-1] == pkg.main_program and info.should_show():
                return info
        return None

    def upgrade(self, target: str) -> None:
        if target == "system":
            self.queue.add(Operation(title="Update the system", run=self.system.upgrade_all))
        else:
            self.queue.add(Operation(title="Update your packages", run=self.profile.upgrade_all))
        self.toast("Updating…")

    def _on_queue_changed(self, queue) -> None:
        busy = queue.busy
        self.activity_button.set_visible(bool(queue.operations))
        self.activity_spinner.set_visible(busy)
        running = next((o for o in queue.operations if o.status == "running"), None)
        self.activity_label.set_label(running.title + "…" if running else "Activity")

    def _on_operation_finished(self, _queue, op: Operation) -> None:
        if op.status == "done":
            self.toast(op.done_message or f"{op.title}: done")
        else:
            message = op.failed_message or f"{op.title}: failed"
            toast = Adw.Toast(title=GLib.markup_escape_text(message), button_label="Show details", timeout=10)
            toast.connect("button-clicked", lambda *_: self.show_activity())
            self.toasts.add_toast(toast)
        self.reload_installed()

    # -- dialogs ----------------------------------------------------------------

    def toast(self, text: str) -> None:
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(text), timeout=3))

    def show_activity(self) -> None:
        ActivityDialog(self.queue).present(self)

    def show_preferences(self) -> None:
        PreferencesDialog(self).present(self)

    def show_system_setup(self) -> None:
        SystemSetupDialog(self.system).present(self)

    def set_install_target(self, target: str) -> None:
        self.settings.install_target = target
        self.settings.save()
        self._update_banner()


def Gio_menu(items):
    from gi.repository import Gio

    menu = Gio.Menu()
    for label, action in items:
        menu.append(label, action)
    return menu


# -- widgets ----------------------------------------------------------------------


class FeaturedCard(Gtk.FlowBoxChild):
    def __init__(self, pkg: Package):
        super().__init__()
        self.package = pkg
        icon = package_icon(pkg, pkg.attr, 48)
        name = Gtk.Label(label=pkg.display_name, xalign=0, ellipsize=Pango.EllipsizeMode.END)
        name.add_css_class("heading")
        desc = Gtk.Label(
            label=pkg.description or pkg.attr, xalign=0, wrap=True, lines=2,
            ellipsize=Pango.EllipsizeMode.END, max_width_chars=28,
        )
        desc.add_css_class("dim-label")
        desc.add_css_class("caption")
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, valign=Gtk.Align.CENTER)
        text.append(name)
        text.append(desc)
        box = Gtk.Box(spacing=12)
        for side in ("top", "bottom", "start", "end"):
            getattr(box, f"set_margin_{side}")(12)
        box.append(icon)
        box.append(text)
        frame = Gtk.Box()
        frame.add_css_class("card")
        frame.add_css_class("activatable")
        frame.append(box)
        self.set_child(frame)


class PackageRow(Adw.ActionRow):
    def __init__(self, pkg: Package, state: str):
        super().__init__(activatable=True, use_markup=False)
        self.package = pkg
        self.set_title(pkg.display_name)
        subtitle = pkg.description or "No description"
        if pkg.attr != pkg.pname:
            subtitle = f"{subtitle}  ·  {pkg.attr}"
        self.set_subtitle(subtitle)
        self.set_subtitle_lines(2)
        self.add_prefix(package_icon(pkg, pkg.attr, 32))
        self.badge = Gtk.Label(valign=Gtk.Align.CENTER)
        self.badge.add_css_class("caption")
        version = Gtk.Label(label=pkg.version, valign=Gtk.Align.CENTER, ellipsize=Pango.EllipsizeMode.END, max_width_chars=16)
        version.add_css_class("dim-label")
        version.add_css_class("numeric")
        self.add_suffix(self.badge)
        self.add_suffix(version)
        self.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))
        self.set_state(state)

    def set_state(self, state: str) -> None:
        self.badge.remove_css_class("success")
        self.badge.remove_css_class("accent")
        if state == "installed":
            self.badge.set_label("Installed")
            self.badge.add_css_class("success")
        elif state == "working":
            self.badge.set_label("Working…")
            self.badge.add_css_class("accent")
        elif self.package.broken:
            self.badge.set_label("Broken")
        else:
            self.badge.set_label("")
        self.badge.set_visible(bool(self.badge.get_label()))


class InstalledRow(Adw.ActionRow):
    def __init__(self, item: InstalledPackage, pkg: Package | None, window: Window):
        super().__init__(use_markup=False)
        self.item = item
        self.package = pkg
        self.set_title(pkg.display_name if pkg else (item.attr or item.name))
        parts = []
        if item.version:
            parts.append(item.version)
        if pkg and pkg.description:
            parts.append(pkg.description)
        elif item.attr and item.attr != item.name:
            parts.append(item.attr)
        self.set_subtitle("  ·  ".join(parts))
        self.add_prefix(package_icon(pkg, item.attr or item.name, 32))
        remove = Gtk.Button(icon_name="user-trash-symbolic", valign=Gtk.Align.CENTER, tooltip_text="Remove")
        remove.add_css_class("flat")
        app = window.find_app(pkg)
        if app is not None:
            open_button = Gtk.Button(label="Open", valign=Gtk.Align.CENTER)
            open_button.connect("clicked", lambda *_: app.launch([], self.get_display().get_app_launch_context()))
            self.add_suffix(open_button)
        remove.update_property([Gtk.AccessibleProperty.LABEL], [f"Remove {self.get_title()}"])
        remove.connect("clicked", lambda *_: window.confirm_remove(item, self.get_title()))
        self.add_suffix(remove)
        if pkg is not None:
            self.set_activatable(True)
            self.connect("activated", lambda *_: window.show_details(pkg))
            self.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))


class DetailPage(Adw.NavigationPage):
    def __init__(self, pkg: Package, window: Window):
        super().__init__(title=pkg.display_name, tag=f"details:{pkg.attr}")
        self.package = pkg
        self.window = window

        icon = package_icon(pkg, pkg.attr, 96)
        icon.set_valign(Gtk.Align.START)
        name = Gtk.Label(label=pkg.display_name, xalign=0, wrap=True)
        name.add_css_class("title-1")
        summary = Gtk.Label(label=pkg.description or "No description", xalign=0, wrap=True)
        summary.add_css_class("title-4")
        version = Gtk.Label(label=f"Version {pkg.version}" if pkg.version else pkg.attr, xalign=0)
        version.add_css_class("dim-label")

        # Install controls: a button and, on NixOS, a choice of where to install.
        self.action_button = Gtk.Button(valign=Gtk.Align.CENTER)
        self.action_button.add_css_class("pill")
        self.action_button.connect("clicked", self._on_action)
        self.target = Gtk.DropDown.new_from_strings([TARGET_LABELS["profile"], TARGET_LABELS["system"]])
        self.target.set_valign(Gtk.Align.CENTER)
        self.target.set_tooltip_text("Where to install it")
        self.target.set_selected(1 if window.settings.install_target == "system" else 0)
        self.target.set_visible(window.system_available)
        self.target.connect("notify::selected", self._on_target_changed)
        self.where_label = Gtk.Label(xalign=0, wrap=True)
        self.where_label.add_css_class("caption")
        self.where_label.add_css_class("dim-label")
        self.progress_button = Gtk.Button(label="Show progress", valign=Gtk.Align.CENTER, action_name="win.activity")
        self.progress_button.add_css_class("flat")
        self.open_button = Gtk.Button(label="Open", valign=Gtk.Align.CENTER, visible=False)
        self.open_button.add_css_class("pill")
        self.open_button.add_css_class("suggested-action")
        self.open_button.connect("clicked", self._on_open)
        controls = Adw.WrapBox(child_spacing=12, line_spacing=8)  # wraps on narrow screens
        controls.append(self.open_button)
        controls.append(self.action_button)
        controls.append(self.target)
        controls.append(self.progress_button)

        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, hexpand=True)
        text.append(name)
        text.append(summary)
        text.append(version)
        text.append(controls)
        text.append(self.where_label)

        top = Gtk.Box(spacing=24)
        top.append(icon)
        top.append(text)

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24)
        for side in ("top", "bottom", "start", "end"):
            getattr(content, f"set_margin_{side}")(24)
        content.append(top)

        for flag, message, css in (
            (pkg.broken, "This package is marked as broken in nixpkgs and will probably fail to build.", "error"),
            (pkg.insecure, "This package has known security vulnerabilities.", "error"),
            (pkg.unfree, f"This package has an unfree license ({pkg.license or 'proprietary'}).", "warning"),
            (not pkg.supports(current_system()), f"This package isn’t listed as supporting {current_system()}.", "warning"),
        ):
            if flag:
                label = Gtk.Label(label=message, xalign=0, wrap=True)
                label.add_css_class(css)
                content.append(label)

        if pkg.about:
            about = Gtk.Label(label=pkg.about, xalign=0, wrap=True, selectable=True)
            content.append(about)

        info = Adw.PreferencesGroup(title="Details")
        self._info_row(info, "Attribute", pkg.attr, copy=True)
        self._info_row(info, "Version", pkg.version)
        self._info_row(info, "License", pkg.license)
        if pkg.homepage.startswith(("https://", "http://")):
            self._link_row(info, "Homepage", pkg.homepage)
        if pkg.source_url:
            self._link_row(info, "Package source", pkg.source_url)
        self._info_row(info, "Maintainers", ", ".join(pkg.maintainers))
        self._info_row(info, "Command", pkg.main_program)
        self._info_row(info, "Try it without installing", f"nix run nixpkgs#{pkg.attr}" if pkg.main_program else f"nix shell nixpkgs#{pkg.attr}", copy=True)
        content.append(info)

        header = Adw.HeaderBar()
        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(header)
        toolbar.set_content(
            Gtk.ScrolledWindow(child=Adw.Clamp(maximum_size=900, child=content), hscrollbar_policy=Gtk.PolicyType.NEVER)
        )
        # On phone-width screens, put the icon above the name instead of beside it.
        bin_ = Adw.BreakpointBin(child=toolbar, width_request=360, height_request=294)
        narrow = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 500sp"))
        narrow.add_setter(top, "orientation", Gtk.Orientation.VERTICAL)
        narrow.add_setter(top, "spacing", 12)
        bin_.add_breakpoint(narrow)
        self.set_child(bin_)
        self.update_state()

    def _info_row(self, group, title: str, value: str, copy: bool = False) -> None:
        if not value:
            return
        row = Adw.ActionRow(title=title, subtitle=value, use_markup=False, subtitle_selectable=True)
        row.add_css_class("property")
        if copy:
            button = Gtk.Button(icon_name="edit-copy-symbolic", valign=Gtk.Align.CENTER, tooltip_text=f"Copy {title.lower()}")
            button.update_property([Gtk.AccessibleProperty.LABEL], [f"Copy {title.lower()}"])
            button.add_css_class("flat")
            button.connect("clicked", lambda *_: self._copy(value))
            row.add_suffix(button)
        group.add(row)

    def _link_row(self, group, title: str, url: str) -> None:
        row = Adw.ActionRow(title=title, subtitle=url, use_markup=False, activatable=True)
        row.add_css_class("property")
        row.add_suffix(Gtk.Image(icon_name="adw-external-link-symbolic"))
        row.connect("activated", lambda *_: Gtk.UriLauncher.new(url).launch(self.window, None, None, None))
        group.add(row)

    def _copy(self, text: str) -> None:
        self.get_clipboard().set(text)
        self.window.toast("Copied")

    def _selected_target(self) -> str:
        if not self.window.system_available:
            return "profile"
        return "system" if self.target.get_selected() == 1 else "profile"

    def _on_target_changed(self, *_):
        self.window.set_install_target(self._selected_target())
        self.update_state()

    def update_state(self) -> None:
        attr = self.package.attr
        installed = self.window.installed.get(attr, [])
        working = attr in self.window.queue.pending_attrs()
        self.action_button.remove_css_class("suggested-action")
        self.action_button.remove_css_class("destructive-action")
        self.action_button.set_sensitive(not working)
        self.progress_button.set_visible(working)
        self.open_button.set_visible(not working and self.window.find_app(self.package) is not None)
        if working:
            self.action_button.set_label("Working…")
            self.target.set_visible(False)
            self.where_label.set_label("This can take a while for large packages.")
        elif installed:
            self.action_button.set_label("Remove")
            self.action_button.add_css_class("destructive-action")
            self.target.set_visible(False)
            places = sorted({"system-wide" if i.source == "system" else "for you" for i in installed})
            self.where_label.set_label("Installed " + " and ".join(places) + ".")
        else:
            self.action_button.set_label("Install")
            self.action_button.add_css_class("suggested-action")
            self.target.set_visible(self.window.system_available)
            if self._selected_target() == "system":
                self.where_label.set_label("Adds it to your NixOS configuration and rebuilds. Needs your password.")
            else:
                self.where_label.set_label("Installs it into your own Nix profile. No password needed.")

    def _on_open(self, *_):
        app = self.window.find_app(self.package)
        if app is not None:
            app.launch([], self.get_display().get_app_launch_context())

    def _on_action(self, *_):
        installed = self.window.installed.get(self.package.attr, [])
        if installed:
            # Remove from the profile first if it is in both places; the next click removes the other.
            self.window.confirm_remove(sorted(installed, key=lambda i: i.source)[0], self.package.display_name)
        else:
            self.window.request_install(self.package, self._selected_target())


class ActivityDialog(Adw.Dialog):
    def __init__(self, queue: OperationQueue):
        super().__init__(title="Activity", content_width=720, content_height=520)
        self.queue = queue
        self.buffer = Gtk.TextBuffer()
        view = Gtk.TextView(buffer=self.buffer, editable=False, monospace=True, wrap_mode=Gtk.WrapMode.WORD_CHAR)
        for side in ("top", "bottom", "left", "right"):
            getattr(view, f"set_{side}_margin")(12)
        self.scroller = Gtk.ScrolledWindow(child=view, vexpand=True)
        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(Adw.HeaderBar())
        toolbar.set_content(self.scroller)
        if not queue.operations:
            self._append("Nothing has run yet. Installs, removals and updates will show their output here.")
        self.set_child(toolbar)

        for op in queue.operations:
            self._append(self._heading(op))
            for line in op.log:
                self._append(line)
        self._line_handler = queue.connect("line", self._on_line)
        self._finish_handler = queue.connect("finished", self._on_finished)
        self._last_op = queue.operations[-1] if queue.operations else None
        self.connect("closed", self._on_closed)
        GLib.idle_add(self._scroll_to_end)

    @staticmethod
    def _heading(op: Operation) -> str:
        status = {"queued": "waiting", "running": "running", "done": "done", "failed": "failed"}[op.status]
        return f"\n── {op.title} ({status}) ──"

    def _append(self, text: str) -> None:
        self.buffer.insert(self.buffer.get_end_iter(), text + "\n")

    def _scroll_to_end(self) -> bool:
        adj = self.scroller.get_vadjustment()
        adj.set_value(adj.get_upper())
        return False

    def _on_line(self, _queue, op, line) -> None:
        if op is not self._last_op:
            self._append(self._heading(op))
            self._last_op = op
        self._append(line)
        GLib.idle_add(self._scroll_to_end)

    def _on_finished(self, _queue, op) -> None:
        self._append(f"── {op.title}: {'done' if op.status == 'done' else 'failed'} ──")
        GLib.idle_add(self._scroll_to_end)

    def _on_closed(self, *_):
        self.queue.disconnect(self._line_handler)
        self.queue.disconnect(self._finish_handler)


class PreferencesDialog(Adw.PreferencesDialog):
    def __init__(self, window: Window):
        super().__init__(title="Preferences")
        self.window = window
        page = Adw.PreferencesPage()

        installing = Adw.PreferencesGroup(title="Installing")
        target = Adw.ComboRow(
            title="Install packages",
            subtitle="Where the Install button puts packages by default",
            model=Gtk.StringList.new([
                "Just for me (Nix profile)",
                "System-wide (NixOS configuration)",
            ]),
        )
        target.set_selected(1 if window.settings.install_target == "system" else 0)
        target.set_sensitive(window.system_available)
        target.connect("notify::selected", lambda row, _p: window.set_install_target("system" if row.get_selected() == 1 else "profile"))
        installing.add(target)

        flake = Adw.EntryRow(title="Flake for “just for me” installs", text=window.settings.flake, show_apply_button=True)
        flake.connect("apply", self._on_flake_apply)
        installing.add(flake)

        if window.system_available:
            setup = Adw.ActionRow(
                title="System-wide setup",
                subtitle="Imported in your configuration" if window.system_imported else "Not imported yet",
                activatable=True,
            )
            setup.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))
            setup.connect("activated", lambda *_: SystemSetupDialog(window.system).present(self))
            installing.add(setup)
        page.add(installing)

        catalog = Adw.PreferencesGroup(
            title="Package list",
            description=GLib.markup_escape_text(
                f"Currently {window.catalog.info('channel') or 'not downloaded'}. "
                f"Leave the channel empty to match your system ({detect_channel()})."
            ),
        )
        channel = Adw.EntryRow(title="Channel", text=window.settings.channel, show_apply_button=True)
        channel.connect("apply", self._on_channel_apply)
        catalog.add(channel)
        refresh = Adw.ButtonRow(title="Refresh package list")
        refresh.connect("activated", lambda *_: (self.close(), window.refresh_catalog()))
        catalog.add(refresh)
        page.add(catalog)

        self.add(page)

    def _on_flake_apply(self, row) -> None:
        value = row.get_text().strip() or "nixpkgs"
        self.window.settings.flake = value
        self.window.settings.save()
        self.window.profile.flake = value
        self.add_toast(Adw.Toast(title="Saved"))

    def _on_channel_apply(self, row) -> None:
        self.window.settings.channel = row.get_text().strip()
        self.window.settings.save()
        self.close()
        self.window.refresh_catalog()


class SystemSetupDialog(Adw.Dialog):
    SNIPPET = "imports = [ ./nix-packages-gui.nix ];"

    def __init__(self, system: SystemBackend):
        super().__init__(title="Set up system-wide installs", content_width=560)
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        for side in ("top", "bottom", "start", "end"):
            getattr(body, f"set_margin_{side}")(24)

        def para(text):
            label = Gtk.Label(label=text, xalign=0, wrap=True)
            body.append(label)

        para(
            f"When you install something system-wide, this app writes it into {system.managed_file} "
            "and runs nixos-rebuild switch. Your own configuration needs to import that file once."
        )
        para("Add this line to /etc/nixos/configuration.nix, or to the module list in your flake:")
        code = Gtk.Label(label=self.SNIPPET, xalign=0, selectable=True)
        code.add_css_class("monospace")
        code.add_css_class("card")
        for side in ("top", "bottom", "start", "end"):
            getattr(code, f"set_margin_{side}")(0)
        code_box = Gtk.Box(spacing=6)
        code_box.append(code)
        copy = Gtk.Button(icon_name="edit-copy-symbolic", tooltip_text="Copy", valign=Gtk.Align.CENTER)
        copy.add_css_class("flat")
        copy.connect("clicked", lambda *_: self.get_clipboard().set(self.SNIPPET))
        code_box.append(copy)
        body.append(code_box)
        para(
            "If your configuration already has an imports list, add ./nix-packages-gui.nix to it instead. "
            "Install one package system-wide first so the file exists, then add the import and the package "
            "will appear after the next rebuild."
        )
        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(Adw.HeaderBar())
        toolbar.set_content(body)
        self.set_child(toolbar)
