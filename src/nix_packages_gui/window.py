"""The main window: Explore (search), Installed, package details and activity."""

from __future__ import annotations

import threading
import time
from typing import Callable

from gi.repository import Adw, Gdk, GLib, GObject, Gtk, Pango

from . import APP_NAME, images, inventory, preview, trying, updates
from .backends import (
    FLAKE_HOST_RE,
    ExtraConfig,
    HomeManagerBackend,
    InstalledPackage,
    ManagedConfig,
    ProfileBackend,
    SystemBackend,
    current_system,
    system_store_path,
    unfree_names,
)
from .appstream import CATEGORIES
from .catalog import Catalog, ChannelNotFound, Package, detect_channel, normalize_channel, group_results, latest_stable_channel
from .dialogs import AdditionalConfigGroup, ChangeDialog
from .flatpak import FlatpakBackend
from .operations import Operation, OperationQueue
from .pages import HistoryView, ReviewsSection, stars_text
from .settings import Settings

# Shown on the Explore page before the user searches, like Discover's front page.
FEATURED = [
    "firefox", "chromium", "thunderbird", "libreoffice", "vlc", "mpv",
    "gimp", "inkscape", "krita", "blender", "obs-studio", "audacity",
    "vscodium", "kdePackages.kate", "telegram-desktop", "signal-desktop",
    "transmission_4-gtk", "steam", "discord", "spotify",
]

CSS = """
.category-tile { padding: 14px 16px; border-radius: 12px; }
.screenshot { border-radius: 12px; }
.badge { padding: 2px 8px; border-radius: 99px; font-weight: bold; }
.badge.update { background: alpha(@accent_bg_color, 0.15); color: @accent_color; }
.badge.flathub { background: alpha(@window_fg_color, 0.08); }
.badge.installed { background: alpha(@success_bg_color, 0.15); color: @success_color; }
.badge.broken { background: alpha(@error_bg_color, 0.15); color: @error_color; }
.rating-stars { color: #e5a50a; letter-spacing: 1px; }
.notice { padding: 10px 14px; border-radius: 10px; }
.notice.warning { background: alpha(@warning_bg_color, 0.15); }
.notice.warning image { color: @warning_color; }
.notice.error { background: alpha(@error_bg_color, 0.15); }
.notice.error image { color: @error_color; }
.install-options { margin-top: 4px; }
""" + "".join(
    # A tint per category, so the tiles can be told apart at a glance instead of read one by one.
    f".category-tile.cat-{key} {{ background: alpha({color}, 0.12); }}\n"
    f".category-tile.cat-{key}:hover {{ background: alpha({color}, 0.20); }}\n"
    f".category-tile.cat-{key} image {{ color: {color}; }}\n"
    for key, color in (
        ("internet", "#3584e4"), ("productivity", "#e66100"), ("multimedia", "#9141ac"),
        ("graphics", "#e01b24"), ("games", "#26a269"), ("development", "#2190a4"),
        ("education", "#c88800"), ("system", "#77767b"), ("utilities", "#986a44"),
    )
)

TARGET_LABELS = {"profile": "Just for me", "home": "Home Manager", "system": "System-wide", "flatpak": "Flatpak"}
SOURCE_LABELS = {
    "profile": "Installed for you",
    "home": "Installed with Home Manager",
    "system": "Installed system-wide",
    "flatpak": "Flatpak apps",
    "config": "In your own configuration",
}
REFRESH_AFTER = 24 * 3600
"""Refresh the package list in the background when it is older than this, in seconds."""
FLATPAK_SETUP = "services.flatpak.enable = true;"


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
    """The app's icon: from Flathub's catalogue, else the icon theme, else a coloured initial."""
    if pkg is not None and pkg.icon_url:
        return AppIcon(pkg, size)
    name = icon_name_for(pkg, attr)
    if name != "package-x-generic":
        return Gtk.Image(icon_name=name, pixel_size=size)
    label = (pkg.display_name if pkg else attr.rsplit(".", 1)[-1]) or "?"
    return Adw.Avatar(size=size, text=label, show_initials=True)


class AppIcon(Gtk.Stack):
    """Shows a coloured initial at once, and swaps in the real icon when it has downloaded."""

    def __init__(self, pkg: Package, size: int):
        super().__init__(transition_type=Gtk.StackTransitionType.CROSSFADE, valign=Gtk.Align.CENTER)
        self.size = size
        self.add_named(Adw.Avatar(size=size, text=pkg.display_name or "?", show_initials=True), "placeholder")
        images.shared().load(pkg.icon_url, self._loaded)

    def _loaded(self, texture) -> None:
        if texture is None:
            return
        image = Gtk.Image.new_from_paintable(texture)
        image.set_pixel_size(self.size)
        image.add_css_class("icon-dropshadow")
        self.add_named(image, "icon")
        self.set_visible_child_name("icon")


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
        self.system.configure(self.settings.system_config_dir, self.settings.flake_host)
        self.system_available = SystemBackend.available()
        self.system_imported = False
        self.home = HomeManagerBackend()
        self.home.configure(self.settings.home_manager_dir)
        self.home_available = HomeManagerBackend.available()
        self.home_imported = False
        self.flatpak = FlatpakBackend()
        self.flatpak_available = self.flatpak.available()
        self.queue = OperationQueue()
        self.queue.connect("changed", self._on_queue_changed)
        self.queue.connect("finished", self._on_operation_finished)
        self.queue.connect("progress", self._on_operation_progress)

        self.installed: dict[str, list[InstalledPackage]] = {}
        self.known: dict[str, Package] = {}
        self.updates: dict[tuple[str, str], str] = {}  # (source, attr) -> newer version
        self.items: dict[str, list[InstalledPackage]] = {s: [] for s in SOURCE_LABELS}
        self.held: dict[str, str] = {}  # attr -> version that needs a system update first
        self.system_config = ManagedConfig()
        self.refreshing = False
        self.search_serial = 0
        self.result_rows: list[PackageRow] = []
        self.detail_page: DetailPage | None = None
        self.category_page: CategoryPage | None = None
        # Installs that just finished, waiting for the installed list to reload so the
        # "Installed" toast can offer to open the app.
        self.just_installed: dict[str, Operation] = {}

        self._load_css()
        self._build_ui()
        self._install_actions()
        self.reload_installed()
        if self.catalog.is_ready():
            self._show_catalog_ready()
            self._auto_refresh()
        else:
            self.refresh_catalog()
        GLib.timeout_add_seconds(3600, self._auto_refresh)

    # -- layout ---------------------------------------------------------------

    def _load_css(self) -> None:
        provider = Gtk.CssProvider()
        provider.load_from_string(CSS)
        Gtk.StyleContext.add_provider_for_display(
            self.get_display(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

    def _build_ui(self) -> None:
        self.toasts = Adw.ToastOverlay()
        self.nav = Adw.NavigationView()
        self.toasts.set_child(self.nav)
        self.set_content(self.toasts)

        self.stack = Adw.ViewStack()
        self.stack.add_titled_with_icon(self._build_explore(), "explore", "Explore", "system-search-symbolic")
        self.installed_view = self._build_installed()
        self.stack.add_titled_with_icon(self.installed_view, "installed", "Installed", "emblem-ok-symbolic")
        self.history_view = HistoryView(self)
        self.stack.add_titled_with_icon(self.history_view, "history", "History", "document-open-recent-symbolic")
        self.stack.connect("notify::visible-child-name", self._on_page_changed)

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
                ("Free up space", "win.cleanup"),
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
        # A thin line under the header while the package list refreshes, so browsing can carry on.
        self.refresh_bar = Gtk.ProgressBar(visible=False)
        self.refresh_bar.add_css_class("osd")
        self.refresh_bar.update_property([Gtk.AccessibleProperty.LABEL], ["Refreshing the package list"])
        toolbar.add_top_bar(self.refresh_bar)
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
        add("cleanup", lambda: (self.stack.set_visible_child_name("history"), self.history_view.confirm_cleanup()))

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
        # Categories, from Flathub's app catalogue
        self.categories_heading = Gtk.Label(label="Categories", xalign=0)
        self.categories_heading.add_css_class("title-2")
        self.categories_box = Gtk.FlowBox(
            selection_mode=Gtk.SelectionMode.NONE, homogeneous=True,
            min_children_per_line=2, max_children_per_line=5,
            column_spacing=12, row_spacing=12,
        )
        for key, label, icon, _fd in CATEGORIES:
            content = Adw.ButtonContent(label=label, icon_name=icon, halign=Gtk.Align.START, can_shrink=True)
            button = Gtk.Button(child=content)
            button.add_css_class("category-tile")
            button.add_css_class(f"cat-{key}")
            button.connect("clicked", lambda _b, k=key, l=label: self.show_category(k, l))
            self.categories_box.append(button)

        front = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        front.set_margin_start(12)
        front.set_margin_end(12)
        front.set_margin_bottom(24)
        front.append(self.categories_heading)
        front.append(self.categories_box)
        heading.set_margin_top(12)
        front.append(heading)
        front.append(self.featured_box)
        # Where the list comes from is reference information, so it sits at the end rather than
        # between the heading and the apps it describes.
        self.front_caption.add_css_class("caption")
        self.front_caption.set_margin_top(12)
        front.append(self.front_caption)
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

    def _show_catalog_ready(self, keep_page: bool = False) -> None:
        """Fill the front page. ``keep_page`` leaves search results on screen as they are."""
        channel = self.catalog.info("channel") or "nixpkgs"
        updated = self.catalog.info("updated")
        when = time.strftime("%d %B %Y", time.localtime(int(updated))) if updated else "unknown"
        count = self.catalog.count()
        self.search_entry.set_placeholder_text(f"Search {count:,} packages")
        self.front_caption.set_label(f"{count:,} packages from {channel}, updated {when}.")
        self._fill_featured()
        if keep_page:
            return
        if self.search_entry.get_text().strip():
            self._on_search_changed(self.search_entry)
        else:
            self.explore_stack.set_visible_child_name("front")

    def show_category(self, key: str, label: str) -> None:
        with self.catalog_lock:
            apps = self.catalog.in_category(key, flathub=self.settings.show_flathub)
            ratings = self.catalog.ratings(apps)
        page = CategoryPage(label, apps, ratings, self)
        self.category_page = page
        page.connect("hidden", lambda p: setattr(self, "category_page", None) if self.category_page is p else None)
        self.nav.push(page)

    def _fill_featured(self) -> None:
        with self.catalog_lock:
            has_apps = self.catalog.app_count() > 0
        self.categories_heading.set_visible(has_apps)
        self.categories_box.set_visible(has_apps)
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
                return self.catalog.search(query, limit=200, include_libraries=include_libraries,
                                           flathub=self.settings.show_flathub)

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
        self.result_rows = []
        for first, others in group_results(results):
            row = PackageRow(first, self.install_state(first.attr))
            self.result_rows.append(row)
            self.results_list.append(row)
            if others:
                self.results_list.append(self._versions_row(first, others))
        count = "The best 200 results" if len(results) >= 200 else f"{len(results)} result{'s' if len(results) != 1 else ''}"
        hint = ". Add words to narrow it down." if len(results) >= 200 else ""
        self.results_caption.set_label(f"{count} for “{query}”{hint}")
        self.explore_stack.set_visible_child_name("results")
        self.results_scroller.get_vadjustment().set_value(0)

    def _versions_row(self, first: Package, others: list[Package]) -> Adw.ExpanderRow:
        """Near-identical results (the same program packaged at several versions) folded into one row,
        so a long run of look-alikes doesn't bury the other results."""
        versions = ", ".join(p.version or p.attr for p in others[:4]) + ("…" if len(others) > 4 else "")
        expander = Adw.ExpanderRow(
            title=f"{len(others)} more version{'s' if len(others) != 1 else ''} of {first.display_name}",
            subtitle=versions, use_markup=False,
        )
        for pkg in others:
            row = PackageRow(pkg, self.install_state(pkg.attr))
            row.connect("activated", lambda r: self.show_details(r.package))
            self.result_rows.append(row)
            expander.add_row(row)
        return expander

    def _on_result_activated(self, _list, row) -> None:
        if isinstance(row, PackageRow):
            self.show_details(row.package)

    def _refresh_result_states(self) -> None:
        rows = list(self.result_rows)
        if self.category_page is not None:
            child = self.category_page.list.get_first_child()
            while child is not None:
                rows.append(child)
                child = child.get_next_sibling()
        for row in rows:
            if isinstance(row, PackageRow):
                op = self.queue.progress_for(row.package.attr)
                row.set_state(self.install_state(row.package.attr), op.progress if op else None)

    # -- catalog ----------------------------------------------------------------

    def _auto_refresh(self) -> bool:
        """Refresh an old package list quietly. Runs at start and then every hour."""
        from gi.repository import Gio

        network = Gio.NetworkMonitor.get_default()
        updated = int(self.catalog.info("updated") or 0) if self.catalog.is_ready() else 0
        if (self.settings.auto_refresh and updated and time.time() - updated > REFRESH_AFTER
                and network.get_network_available() and not network.get_network_metered()):
            self.refresh_catalog(quiet=True)
        return True  # keep the timer going

    def refresh_catalog(self, quiet: bool = False) -> None:
        """Download the package list again. With one already here, that happens in the background.

        ``quiet`` is for refreshes nobody asked for: it says nothing when it finishes or fails.
        """
        if self.refreshing:
            return
        self.refreshing = True
        channel = normalize_channel(self.settings.channel) or detect_channel()
        if self.catalog.is_ready():
            self._refresh_in_background(channel, quiet)
            return
        self.catalog_retry.set_visible(False)
        self.loading_status.set_title("Getting the package list")
        self.loading_status.set_description(f"Downloading every package in {channel}. This takes about a minute.")
        self.catalog_progress.set_fraction(0)
        self.catalog_progress.set_text("Starting")
        self.explore_stack.set_visible_child_name("loading")
        self.stack.set_visible_child_name("explore")

        def done(result):
            self.refreshing = False
            if isinstance(result, Exception):
                self.loading_status.set_title("Couldn’t get the package list")
                # StatusPage descriptions are Pango markup; errors like "<urlopen error ...>" aren't.
                hint = ("Change the channel in Preferences, or leave it empty to match your system."
                        if isinstance(result, ChannelNotFound) else
                        "Check your internet connection, or pick another channel in Preferences.")
                self.loading_status.set_description(GLib.markup_escape_text(str(result)) + "\n\n" + hint)
                self.catalog_retry.set_visible(True)
                return
            with self.catalog_lock:
                self.catalog.close()
            self.toast(f"Package list updated: {result:,} packages")
            self._show_catalog_ready()
            self.reload_installed()

        self._download_catalog(channel, self.catalog_progress, done)

    def _download_catalog(self, channel: str, bar: Gtk.ProgressBar, done: Callable) -> None:
        def progress(text: str, fraction: float | None) -> None:
            def update():
                bar.set_text(text)
                if fraction is None:
                    bar.pulse()
                else:
                    bar.set_fraction(fraction)
                return False

            GLib.idle_add(update)

        def work():
            # Build into a separate Catalog so searches keep using the old one meanwhile.
            fresh = Catalog(self.catalog.path)
            try:
                return fresh.refresh(channel, progress)
            finally:
                fresh.close()

        run_in_thread(work, done)

    def _refresh_in_background(self, channel: str, quiet: bool) -> None:
        self.refresh_bar.set_fraction(0)
        self.refresh_bar.set_visible(True)
        if not quiet:
            self.toast("Refreshing the package list…")

        def done(result):
            self.refreshing = False
            self.refresh_bar.set_visible(False)
            if isinstance(result, Exception):
                if not quiet:
                    self.toast(f"Couldn’t refresh the package list. {result}")
                return
            with self.catalog_lock:
                self.catalog.close()
            if not quiet:
                self.toast(f"Package list updated: {result:,} packages")
            self._show_catalog_ready(keep_page=True)
            self.reload_installed()

        self._download_catalog(channel, self.refresh_bar, done)

    # -- installed --------------------------------------------------------------

    def _build_installed(self) -> Gtk.Widget:
        descriptions = {
            "profile": ("Packages in your Nix profile. They are available to your user straight away.",
                        "Update all", "Nothing installed for your user yet."),
            "home": ("Packages this app has added to your Home Manager configuration.",
                     "Update", "Nothing installed with Home Manager through this app yet."),
            "system": ("Packages this app has added to your NixOS configuration.",
                       "Update system", "Nothing installed system-wide through this app yet."),
            "flatpak": ("Apps from Flathub, installed as Flatpaks.",
                        "Update all", "No Flatpak apps installed."),
            "config": ("Packages from your own NixOS or Home Manager configuration. "
                       "They update with the system, and you remove them by editing that configuration.", "", ""),
        }
        # source -> (group, rows, update button, button label, empty text)
        self.installed_groups: dict[str, tuple[Adw.PreferencesGroup, list[Gtk.Widget], Gtk.Button, str, str]] = {}
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24)
        for side in ("top", "bottom", "start", "end"):
            getattr(box, f"set_margin_{side}")(18)
        for source, (description, label, empty) in descriptions.items():
            group = Adw.PreferencesGroup(title=SOURCE_LABELS[source], description=description)
            button = Gtk.Button(label=label, valign=Gtk.Align.CENTER)
            button.connect("clicked", lambda *_, s=source: self.upgrade(s))
            group.set_header_suffix(button)
            self.installed_groups[source] = (group, [], button, label, empty)
            box.append(group)
        return Gtk.ScrolledWindow(child=Adw.Clamp(maximum_size=900, child=box), hscrollbar_policy=Gtk.PolicyType.NEVER)

    def source_available(self, source: str) -> bool:
        return {
            "profile": True,
            "home": self.home_available,
            "system": self.system_available,
            "flatpak": self.flatpak_available,
            "config": self.system_available or self.home_available,
        }[source]

    def reload_installed(self) -> None:
        def work():
            items = {
                "profile": self.profile.list_installed(),
                "home": self.home.list_installed() if self.home_available else [],
                "system": self.system.list_installed() if self.system_available else [],
                "flatpak": self.flatpak.list_installed() if self.flatpak_available else [],
            }
            imported = {
                "system": self.system.is_imported() if self.system_available else False,
                "home": self.home.is_imported() if self.home_available else False,
            }
            # Look up each package in the catalog once, and find the versions of system
            # and Home Manager packages from the store path that provides their main program.
            known: dict[str, Package] = {}
            store_paths = [p for env in inventory.environments(self.system_available, self.home_available)
                           for p in inventory.references(env)]
            items["config"] = []
            with self.catalog_lock:
                if self.catalog.is_ready():
                    managed = [i.attr for source in ("system", "home") for i in items[source]]
                    items["config"] = inventory.configured_packages(store_paths, self.catalog.attr_for, managed)
                    for item in [i for group in items.values() for i in group]:
                        if item.attr and item.attr not in known:
                            pkg = self.catalog.get(item.attr)
                            if pkg is not None:
                                known[item.attr] = pkg
            home_bin = HomeManagerBackend.bin_dir()
            for source, sw in (("system", "/run/current-system/sw/bin"), ("home", home_bin)):
                for item in items[source]:
                    pkg = known.get(item.attr)
                    if pkg is not None and not item.store_paths and sw:
                        path = system_store_path(pkg.main_program, sw)
                        if path:
                            item.store_paths = [path]
            flatpak_updates = self.flatpak.updates() if items["flatpak"] else {}
            return items, imported, known, flatpak_updates, updates.load_held(), self.system.read_config()

        def done(result):
            if isinstance(result, Exception):
                self.toast(f"Couldn’t read installed packages: {result}")
                for op in self.just_installed.values():
                    self.toast(op.done_message)
                self.just_installed.clear()
                return
            self._apply_installed(result)

        run_in_thread(work, done)

    def _apply_installed(self, result) -> None:
        self.items, imported, self.known, flatpak_updates, held, self.system_config = result
        self.system_imported = imported["system"]
        self.home_imported = imported["home"]
        self.installed = {}
        everything = [i for group in self.items.values() for i in group]
        for item in everything:
            if item.attr:
                self.installed.setdefault(item.attr, []).append(item)
        self.updates = updates.find_updates(everything, self.known.get, self.settings.flake, flatpak_updates, held)
        self.held = {
            item.attr: self.known[item.attr].version for item in self.items["profile"]
            if item.attr in self.known and updates.is_held(held, item, self.known[item.attr].version)
        }
        self._fill_installed()
        self._refresh_result_states()
        self._update_banner()
        self._toast_installs()
        if self.detail_page is not None:
            self.detail_page.installed_changed()

    def _fill_installed(self) -> None:
        for source, (group, rows, button, label, empty) in self.installed_groups.items():
            for row in rows:
                group.remove(row)
            rows.clear()
            items = self.items.get(source, [])
            group.set_visible(self.source_available(source) and (source not in ("flatpak", "config") or bool(items)))
            if source == "config":
                button.set_visible(False)
                self._fill_configured(group, rows, items)
                continue
            if not items:
                row = Adw.ActionRow(title=empty)
                row.add_css_class("dim-label")
                group.add(row)
                rows.append(row)
            def order(i: InstalledPackage):
                name = (self.known[i.attr].display_name if i.attr in self.known else i.attr or i.name).lower()
                return ((i.source, i.attr) not in self.updates, name)  # updates first, then by name

            for item in sorted(items, key=order):
                pkg = self.known.get(item.attr)
                row = InstalledRow(item, pkg, self, self.updates.get((item.source, item.attr), ""))
                group.add(row)
                rows.append(row)
            count = sum(1 for (s, _a) in self.updates if s == source)
            button.set_label(f"{label} ({count})" if count else label)
            button.set_visible(bool(items) or source == "system")
            if count:
                button.add_css_class("suggested-action")
            else:
                button.remove_css_class("suggested-action")
        total = len(self.updates)
        page = self.stack.get_page(self.installed_view)
        page.set_needs_attention(total > 0)
        page.set_badge_number(total)

    def _fill_configured(self, group: Adw.PreferencesGroup, rows: list[Gtk.Widget], items: list[InstalledPackage]) -> None:
        """Desktop apps first. The many command-line tools every NixOS system has are folded away."""
        def name(item: InstalledPackage) -> str:
            return (self.known[item.attr].display_name if item.attr in self.known else item.name).lower()

        apps, tools = [], []
        for item in sorted(items, key=name):
            pkg = self.known.get(item.attr)
            is_app = bool(pkg and pkg.app_id) or any(inventory.is_desktop_app(p) for p in item.store_paths)
            (apps if is_app else tools).append(item)
        for item in apps:
            rows.append(InstalledRow(item, self.known.get(item.attr), self))
        if tools:
            expander = Adw.ExpanderRow(
                title=f"{len(tools)} command-line tool{'s' if len(tools) != 1 else ''} and other packages",
                subtitle=", ".join(i.name for i in tools[:6]) + ("…" if len(tools) > 6 else ""), use_markup=False,
            )
            for item in tools:
                expander.add_row(InstalledRow(item, self.known.get(item.attr), self))
            rows.append(expander)
        for row in rows:
            group.add(row)

    def update_for(self, attr: str) -> tuple[str, str] | None:
        """(source, new version) if an installed copy of ``attr`` has an update."""
        for (source, a), version in self.updates.items():
            if a == attr:
                return source, version
        return None

    def install_state(self, attr: str) -> str:
        if attr in self.queue.pending_attrs():
            return "working"
        if self.update_for(attr):
            return "update"
        return "installed" if attr in self.installed else ""

    def _update_banner(self) -> None:
        target = self.settings.install_target
        if self.system_available and not self.system_imported and (target == "system" or self.items["system"]):
            self.banner.set_title("Finish setting up system-wide installs")
        elif self.home_available and not self.home_imported and (target == "home" or self.items["home"]):
            self.banner.set_title("Finish setting up Home Manager installs")
        else:
            self.banner.set_revealed(False)
            return
        self.banner.set_button_label("Show me how")
        self.banner.set_revealed(True)

    def _on_page_changed(self, *_):
        if self.stack.get_visible_child_name() == "history":
            self.history_view.refresh()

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

    def backend_for(self, source: str):
        return {"profile": self.profile, "home": self.home, "system": self.system, "flatpak": self.flatpak}[source]

    def available_targets(self, pkg: Package) -> list[str]:
        """Where a package can be installed, in the order the details page offers them."""
        if pkg.is_flatpak:
            return ["flatpak"]
        return [t for t in ("profile", "home", "system") if self.source_available(t)]

    def default_target(self, pkg: Package) -> str:
        targets = self.available_targets(pkg)
        return self.settings.install_target if self.settings.install_target in targets else targets[0]

    def request_install(self, pkg: Package, target: str, flake: str | None = None,
                        extra: ExtraConfig | None = None) -> None:
        if target == "flatpak" and not self.flatpak_available:
            self._explain_flatpak_setup(pkg)
            return
        warnings = []
        if pkg.broken:
            warnings.append("It is marked as broken in nixpkgs, so it will probably fail to build.")
        if not pkg.is_flatpak and not pkg.supports(current_system()):
            warnings.append(f"It isn’t listed as supporting {current_system()}.")
        if pkg.insecure:
            warnings.append("It is marked as insecure: it has known security problems.")
        if pkg.unfree and target in ("profile", "flatpak"):
            warnings.append(f"It has an unfree license ({pkg.license or 'proprietary'}).")
        imported = {"system": self.system_imported, "home": self.home_imported}
        if target in imported and not imported[target]:
            name = self.backend_for(target).managed_file.name
            warnings.append(
                f"Your configuration doesn’t import {name} yet, so the package won’t appear until it does. "
                "Use “Show me how” in the banner for the one-line change."
            )

        def then():
            self._confirm_unfree(pkg, target, flake, extra)

        if not warnings and not self.settings.preview:
            then()
            return

        def work() -> preview.Preview:
            if target == "flatpak":
                return self.flatpak.preview(pkg.attr)
            argv, env = preview.packages_command(self.profile, [(pkg.attr, flake)], pkg.unfree, pkg.insecure)
            result = preview.dry_run(argv, env)
            # System and Home Manager builds use their own nixpkgs, which can differ a little.
            result.approximate = target in ("system", "home")
            return result

        where = {"system": "Installs system-wide, which needs your password.",
                 "home": "Installs with Home Manager.",
                 "flatpak": "Installs from Flathub, just for you."}.get(target, "Installs just for you.")
        ChangeDialog(
            f"Install {pkg.display_name}?", "\n\n".join(warnings or [where]),
            "Install Anyway" if warnings else "Install", then,
            work if self.settings.preview else None,
            details=self._describe_extra(extra), details_title="Additional config", careful=bool(warnings),
        ).present(self)

    @staticmethod
    def _describe_extra(extra: ExtraConfig | None) -> list[str]:
        if extra is None:
            return []
        lines = [f"{path} = {'true' if value else 'false'}" for path, value in extra.options.items()]
        return lines + [f"Adds {user} to the {group} group" for user, _, group in (m.partition(":") for m in extra.groups)]

    def request_config(self, pkg: Package, extra: ExtraConfig) -> None:
        """Change the additional config of a package that is already installed."""
        lines = self._describe_extra(extra)
        body = "This changes your NixOS configuration and rebuilds the system, which needs your password."
        if not lines:
            body = f"This removes the additional config for {pkg.display_name}. " + body
        if not self.system_imported:
            body += (f" Your configuration doesn’t import {self.system.managed_file.name} yet, so nothing changes "
                     "until it does.")
        ChangeDialog(
            f"Apply config for {pkg.display_name}?", body, "Apply",
            lambda: self._confirm_unfree(pkg, "system", None, extra, title=f"Apply config for {pkg.display_name}"),
            details=lines, details_title="Additional config",
        ).present(self)

    def _confirm_unfree(self, pkg: Package, target: str, flake: str | None, extra: ExtraConfig | None = None,
                        title: str = "") -> None:
        """NixOS and Home Manager refuse unfree packages unless allowed: offer to allow them."""
        names = unfree_names(pkg.pname)
        if not pkg.unfree or target not in ("system", "home") or not names:
            self._enqueue_install(pkg, target, flake=flake, extra=extra, title=title)
            return
        config = self.backend_for(target).read_config()
        if config.allows_unfree(names[0]):
            self._enqueue_install(pkg, target, flake=flake, extra=extra, title=title)
            return
        where = "NixOS" if target == "system" else "Home Manager"
        dialog = Adw.AlertDialog(
            heading=f"Allow {pkg.display_name}’s license?",
            body=(
                f"{pkg.display_name} has an unfree license ({pkg.license or 'proprietary'}). {where} only installs "
                f"unfree software you allow, so this app can allow it in its own file, {self.backend_for(target).managed_file}.\n\n"
                "If your configuration already allows unfree software, choose “Already Allowed”."
            ),
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("existing", "Already Allowed")
        dialog.add_response("all", "Allow All Unfree")
        dialog.add_response("one", f"Allow {pkg.display_name}")
        dialog.set_response_appearance("one", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("one")
        dialog.set_close_response("cancel")

        def respond(_d, response):
            if response == "one":
                self._enqueue_install(pkg, target, unfree=names, extra=extra, title=title)
            elif response == "all":
                self._enqueue_install(pkg, target, allow_all_unfree=True, extra=extra, title=title)
            elif response == "existing":
                self._enqueue_install(pkg, target, extra=extra, title=title)

        dialog.connect("response", respond)
        dialog.present(self)

    def _explain_flatpak_setup(self, pkg: Package) -> None:
        dialog = Adw.AlertDialog(
            heading="Set up Flatpak first",
            body=(
                f"{pkg.display_name} isn’t in nixpkgs, but it is on Flathub. To install Flatpak apps, add this line "
                f"to your NixOS configuration and rebuild:\n\n{FLATPAK_SETUP}\n\n"
                "If you use this app’s NixOS module, programs.nix-packages-gui.flatpak.enable = true; does the same."
            ),
        )
        dialog.add_response("copy", "Copy Line")
        dialog.add_response("close", "Close")
        dialog.set_default_response("close")
        dialog.set_close_response("close")
        dialog.connect("response", lambda _d, r: self.get_clipboard().set(FLATPAK_SETUP) if r == "copy" else None)
        dialog.present(self)

    def _enqueue_install(self, pkg: Package, target: str, flake: str | None = None,
                         unfree: list[str] | tuple = (), allow_all_unfree: bool = False,
                         extra: ExtraConfig | None = None, title: str = "") -> None:
        """Queue an install. ``title`` is set when it only changes the config of an installed package."""
        name = pkg.display_name
        more = {"extra": extra} if target == "system" else {}
        if target in ("system", "home"):
            backend = self.backend_for(target)
            run = lambda on_line, on_progress: backend.install(  # noqa: E731
                pkg.attr, on_line, on_progress, unfree=unfree, allow_all_unfree=allow_all_unfree, **more)
            where = " system-wide" if target == "system" else " with Home Manager"
        elif target == "flatpak":
            run = lambda on_line, on_progress: self.flatpak.install(pkg.attr, on_line, on_progress)  # noqa: E731
            where = " from Flathub"
        else:
            run = lambda on_line, on_progress: self.profile.install(  # noqa: E731
                pkg.attr, on_line, allow_unfree=pkg.unfree, allow_insecure=pkg.insecure,
                on_progress=on_progress, flake=flake,
            )
            where = ""
        if title:
            self.queue.add(Operation(title=title, run=run, attr=pkg.attr, done_message=f"Applied config for {name}",
                                     failed_message=f"Couldn’t apply config for {name}"))
            self.toast("Applying config…")
        else:
            self.queue.add(Operation(title=f"Install {name}{where}", run=run, attr=pkg.attr, installs=True,
                                     done_message=f"Installed {name}{where}",
                                     failed_message=f"Couldn’t install {name}"))
            self.toast(f"Installing {name}…")
        self._refresh_result_states()
        if self.detail_page is not None:
            self.detail_page.update_state()

    def try_package(self, pkg: Package, flake: str | None = None) -> None:
        """Build a package without installing it, then open it (or a terminal with it)."""
        name = pkg.display_name
        result: dict[str, list[str]] = {}

        def run(on_line, on_progress):
            code, paths = self.profile.try_build(pkg.attr, on_line, pkg.unfree, pkg.insecure, on_progress, flake)
            result["paths"] = paths
            return code

        def finished(op: Operation) -> None:
            if op.status != "done":
                return
            paths = result.get("paths", [])
            program = trying.program_in(paths, pkg.main_program)
            try:
                if program and pkg.app_id:
                    trying.spawn([program])
                    op.done_message = f"Opened {name}. Nothing was installed."
                    return
                terminal = trying.find_terminal()
                if terminal is None:
                    op.done_message = f"{name} is ready, but no terminal app was found to open it in"
                    return
                trying.spawn(trying.terminal_command(terminal, paths, name))
                op.done_message = f"Opened a terminal with {name}. Nothing was installed."
            except OSError as err:
                op.done_message = f"Couldn’t open {name}: {err}"

        self.queue.add(Operation(
            title=f"Get {name} ready to try", run=run, on_done=finished, attr=pkg.attr, kind="try",
            failed_message=f"Couldn’t get {name} ready to try",
        ))
        self.toast(f"Getting {name} ready…")
        if self.detail_page is not None:
            self.detail_page.update_state()

    def request_remove(self, item: InstalledPackage) -> None:
        pkg = self.known.get(item.attr)
        name = pkg.display_name if pkg else (item.attr or item.name)
        backend = self.backend_for(item.source)
        key = item.attr if item.source in ("system", "home") else item.name
        run = lambda on_line, on_progress: backend.remove(key, on_line, on_progress)  # noqa: E731
        where = {"system": " from the system", "home": " from Home Manager"}.get(item.source, "")
        self.queue.add(Operation(title=f"Remove {name}{where}", run=run, attr=item.attr,
                                 done_message=f"Removed {name}", failed_message=f"Couldn’t remove {name}"))
        self.toast(f"Removing {name}…")
        self._refresh_result_states()
        if self.detail_page is not None:
            self.detail_page.update_state()

    def confirm_remove(self, item: InstalledPackage, name: str) -> None:
        where = {
            "system": "from the system. This rebuilds NixOS and asks for your password",
            "home": "from your Home Manager configuration and runs home-manager switch",
            "flatpak": "and deletes its Flatpak",
        }.get(item.source, "for your user")
        dialog = Adw.AlertDialog(heading=f"Remove {name}?", body=f"This uninstalls it {where}.")
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("remove", "Remove")
        dialog.set_response_appearance("remove", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect("response", lambda _d, r: self.request_remove(item) if r == "remove" else None)
        dialog.present(self)

    def find_app(self, pkg: Package | None):
        """The installed desktop app for a package, matched on its main program or Flatpak id."""
        from gi.repository import Gio

        if pkg is None or pkg.attr not in self.installed:
            return None
        if pkg.is_flatpak:
            try:
                return Gio.DesktopAppInfo.new(pkg.app_id + ".desktop")
            except TypeError:
                return None
        if not pkg.main_program:
            return None
        for info in Gio.AppInfo.get_all():
            exe = info.get_executable() or ""
            if exe.rsplit("/", 1)[-1] == pkg.main_program and info.should_show():
                return info
        return None

    def request_update(self, item: InstalledPackage) -> None:
        """Update one package. System and Home Manager packages update with the whole configuration."""
        if item.source in ("system", "home"):
            self.upgrade(item.source)
            return
        name = self._name_of(item)
        if item.source == "flatpak":
            operation = Operation(
                title=f"Update {name}",
                run=lambda on_line, on_progress: self.flatpak.upgrade(item.name, on_line, on_progress),
                attr=item.attr, done_message=f"Updated {name}", failed_message=f"Couldn’t update {name}",
            )
        else:
            operation = self._profile_update(f"Update {name}", [item], item.name, item.attr, f"Updated {name}",
                                             f"Couldn’t update {name}")
        self._confirm_update(f"Update {name}?", item.source, [item], operation)

    def _name_of(self, item: InstalledPackage) -> str:
        pkg = self.known.get(item.attr)
        return pkg.display_name if pkg else (item.attr or item.name)

    def _allowances(self, items: list[InstalledPackage]) -> tuple[bool, bool]:
        """Whether updating ``items`` has to allow unfree and insecure packages, as installing them did."""
        pkgs = [self.known.get(i.attr) for i in items]
        return any(p is None or p.unfree for p in pkgs), any(p is not None and p.insecure for p in pkgs)

    def _profile_update(self, title: str, items: list[InstalledPackage], name: str | None, attr: str,
                        done_message: str, failed_message: str) -> Operation:
        """Update packages in the user's profile, then check that they really changed."""
        unfree, insecure = self._allowances(items)
        tried = {i.attr: (i.version, self.updates[i.source, i.attr]) for i in items if (i.source, i.attr) in self.updates}
        names = {i.attr: self._name_of(i) for i in items}
        unchanged: list[str] = []

        def run(on_line, on_progress):
            code = self.profile.upgrade(name, on_line, on_progress, allow_unfree=unfree, allow_insecure=insecure)
            if code == 0 and tried:
                after = self.profile.list_installed()
                if after:
                    unchanged.extend(updates.hold(tried, after))
            return code

        def finished(op: Operation) -> None:
            if op.status == "done" and unchanged:
                op.done_message = updates.unchanged_message([names[a] for a in unchanged], len(tried), self.system_available)

        return Operation(title=title, run=run, attr=attr, on_done=finished, done_message=done_message,
                         failed_message=failed_message)

    def _confirm_update(self, heading: str, source: str, items: list[InstalledPackage], operation: Operation) -> None:
        """Show what an update will change, then queue it."""
        def then() -> None:
            self.queue.add(operation)
            self.toast("Updating…")
            self._refresh_result_states()
            if self.detail_page is not None:
                self.detail_page.update_state()

        insecure = [self._name_of(i) for i in items if i.source == "profile" and i.attr in self.known
                    and self.known[i.attr].insecure]
        if not self.settings.preview and not insecure:
            then()
            return
        changes = [f"{self._name_of(i)} {i.version} → {self.updates[i.source, i.attr]}".replace("  ", " ")
                   for i in items if (i.source, i.attr) in self.updates]
        body = {
            "system": "Updates everything in NixOS, including the packages in your own configuration, "
                      "and needs your password.",
            "home": "Updates your Home Manager packages and runs home-manager switch.",
        }.get(source, "Your current versions are kept in History, so you can go back." if source == "profile" else "")
        if insecure:
            body = f"{', '.join(insecure)} has known security vulnerabilities. {body}"
        ChangeDialog(heading, body, "Update", then, self._update_preview(source, items) if self.settings.preview else None,
                     details=changes, details_title=f"{len(changes)} update{'s' if len(changes) != 1 else ''} available",
                     careful=bool(insecure)).present(self)

    def _update_preview(self, source: str, items: list[InstalledPackage]) -> Callable[[], preview.Preview] | None:
        if source == "profile":
            wanted = [(i.attr, i.origin or None) for i in items if i.attr and (i.source, i.attr) in self.updates]
            if not wanted:
                return None
            unfree, insecure = self._allowances(items)
            argv, env = preview.packages_command(self.profile, wanted, unfree, insecure, refresh=True)
            return lambda: preview.dry_run(argv, env)
        if source == "system":
            channel = normalize_channel(self.settings.channel) or detect_channel()

            def work():
                result = preview.dry_run(
                    preview.system_update_command(self.system.config_dir, self.settings.flake_host, channel))
                result.changes = preview.version_changes(
                    result.fetched + result.built, preview.closure("/run/current-system"))
                result.approximate = not self.system.uses_flake
                return result

            return work
        return None  # Home Manager and Flatpak can't say beforehand

    def upgrade(self, target: str) -> None:
        titles = {
            "system": ("Update the system", "System updated", "Couldn’t update the system"),
            "home": ("Update Home Manager packages", "Home Manager packages updated", "Couldn’t update Home Manager packages"),
            "flatpak": ("Update Flatpak apps", "Flatpak apps are up to date", "Couldn’t update Flatpak apps"),
            "profile": ("Update your packages", "Your packages are up to date", "Couldn’t update your packages"),
        }
        title, done, failed = titles[target]
        items = self.items[target]
        if target == "profile":
            operation = self._profile_update(title, items, None, "", done, failed)
        else:
            def finished(op: Operation) -> None:
                if op.status == "done" and target == "system":
                    updates.release_all()  # a newer nixpkgs may have the updates that were held back

            operation = Operation(title=title, run=self.backend_for(target).upgrade_all, on_done=finished,
                                  done_message=done, failed_message=failed)
        self._confirm_update(f"{title}?", target, items, operation)

    def _on_queue_changed(self, queue) -> None:
        busy = queue.busy
        self.activity_button.set_visible(bool(queue.operations))
        self.activity_spinner.set_visible(busy)
        self._update_activity_label()

    def _update_activity_label(self) -> None:
        running = next((o for o in self.queue.operations if o.status == "running"), None)
        if running is None:
            self.activity_label.set_label("Activity")
        elif running.token.cancelled:
            self.activity_label.set_label("Cancelling…")
        elif running.progress is not None:
            self.activity_label.set_label(f"{running.title}… {int(running.progress * 100)}%")
        else:
            self.activity_label.set_label(running.title + "…")

    def _on_operation_progress(self, _queue, op: Operation) -> None:
        self._update_activity_label()
        self._refresh_result_states()
        if self.detail_page is not None and self.detail_page.package.attr == op.attr:
            self.detail_page.show_progress(op)

    def _on_operation_finished(self, _queue, op: Operation) -> None:
        if op.status == "done" and op.installs and op.kind == "change":
            self.just_installed[op.attr] = op  # toasted with an Open button once the list reloads
        elif op.status == "done":
            self.toast(op.done_message or f"{op.title}: done")
        elif op.status == "cancelled":
            self.toast(f"Cancelled: {op.title}")
        else:
            message = op.failed_message or f"{op.title}: failed"
            toast = Adw.Toast(title=GLib.markup_escape_text(message), button_label="Show details", timeout=10)
            toast.connect("button-clicked", lambda *_: self.show_activity())
            self.toasts.add_toast(toast)
        if op.kind == "change":
            self.reload_installed()
        if self.stack.get_visible_child_name() == "history":
            self.history_view.refresh()
        if self.detail_page is not None:
            self.detail_page.update_state()

    def _toast_installs(self) -> None:
        """End an install on its payoff: a toast that opens the new app straight away."""
        for attr, op in list(self.just_installed.items()):
            del self.just_installed[attr]
            app = self.find_app(self.known.get(attr))
            if app is None:
                self.toast(op.done_message)
                continue
            toast = Adw.Toast(title=GLib.markup_escape_text(op.done_message), button_label="Open", timeout=8)
            toast.connect("button-clicked", lambda *_, a=app: a.launch([], self.get_display().get_app_launch_context()))
            self.toasts.add_toast(toast)

    # -- dialogs ----------------------------------------------------------------

    def toast(self, text: str) -> None:
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(text), timeout=3))

    def show_activity(self) -> None:
        ActivityDialog(self.queue).present(self)

    def show_preferences(self) -> None:
        PreferencesDialog(self).present(self)

    def show_system_setup(self) -> None:
        target = self.settings.install_target
        needs_home = self.home_available and not self.home_imported and (target == "home" or self.items["home"])
        needs_system = self.system_available and not self.system_imported
        backend = self.home if needs_home and not (needs_system and target == "system") else self.system
        SystemSetupDialog(backend).present(self)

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
            label=pkg.summary or pkg.attr, xalign=0, wrap=True, lines=2,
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
    def __init__(self, pkg: Package, state: str, rating=None):
        super().__init__(activatable=True, use_markup=False)
        self.package = pkg
        self.set_title(pkg.display_name)
        subtitle = pkg.summary or "No description"
        if pkg.is_flatpak:
            subtitle = f"{subtitle}  ·  Flathub"
        elif pkg.attr.lower() != pkg.display_name.lower():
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
        if rating is not None:
            stars = Gtk.Label(label=f"★ {rating.average:.1f}", valign=Gtk.Align.CENTER,
                              tooltip_text=f"{sum(rating.stars):,} ratings")
            stars.add_css_class("rating-stars")
            stars.add_css_class("caption")
            self.add_suffix(stars)
        self.add_suffix(version)
        self.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))
        self.set_state(state)

    def set_state(self, state: str, progress: float | None = None) -> None:
        for css in ("accent", "badge", "update", "flathub", "installed", "broken"):
            self.badge.remove_css_class(css)
        if state == "installed":
            self.badge.set_label("Installed")
            self.badge.add_css_class("badge")
            self.badge.add_css_class("installed")
        elif state == "update":
            self.badge.set_label("Update available")
            self.badge.add_css_class("badge")
            self.badge.add_css_class("update")
        elif state == "working":
            self.badge.set_label(f"{int(progress * 100)}%" if progress is not None else "Working…")
            self.badge.add_css_class("accent")
        elif self.package.broken:
            self.badge.set_label("Broken")
            self.badge.add_css_class("badge")
            self.badge.add_css_class("broken")
        elif self.package.is_flatpak:
            self.badge.set_label("Flatpak")
            self.badge.add_css_class("badge")
            self.badge.add_css_class("flathub")
        else:
            self.badge.set_label("")
        self.badge.set_visible(bool(self.badge.get_label()))


class InstalledRow(Adw.ActionRow):
    def __init__(self, item: InstalledPackage, pkg: Package | None, window: Window, update: str = ""):
        super().__init__(use_markup=False)
        self.item = item
        self.package = pkg
        self.set_title(pkg.display_name if pkg else (item.attr or item.name))
        parts = []
        if item.version and update:
            parts.append(f"{item.version} → {update} available")
        elif item.version:
            parts.append(item.version)
        if item.source == "profile" and item.attr in window.held:
            parts.append(f"{window.held[item.attr]} needs a system update first")
        if pkg and pkg.summary:
            parts.append(pkg.summary)
        elif item.attr and item.attr != item.name:
            parts.append(item.attr)
        self.set_subtitle("  ·  ".join(parts))
        self.add_prefix(package_icon(pkg, item.attr or item.name, 32))
        if update:
            if item.source in ("profile", "flatpak"):
                update_button = Gtk.Button(label="Update", valign=Gtk.Align.CENTER)
                update_button.connect("clicked", lambda *_: window.request_update(item))
                self.add_suffix(update_button)
        # A circular button, set apart from the row's chevron, so it is an easy target and hard to hit by accident.
        remove = Gtk.Button(icon_name="user-trash-symbolic", valign=Gtk.Align.CENTER, tooltip_text="Remove",
                            margin_start=6, margin_end=6)
        remove.add_css_class("flat")
        remove.add_css_class("circular")
        app = window.find_app(pkg)
        if app is not None:
            open_button = Gtk.Button(label="Open", valign=Gtk.Align.CENTER)
            open_button.connect("clicked", lambda *_: app.launch([], self.get_display().get_app_launch_context()))
            self.add_suffix(open_button)
        remove.update_property([Gtk.AccessibleProperty.LABEL], [f"Remove {self.get_title()}"])
        remove.connect("clicked", lambda *_: window.confirm_remove(item, self.get_title()))
        if item.source != "config":  # the app can't edit the user's own configuration
            self.add_suffix(remove)
        if pkg is not None:
            self.set_activatable(True)
            self.connect("activated", lambda *_: window.show_details(pkg))
            self.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))


class Screenshots(Gtk.Box):
    """A swipeable carousel of screenshots that load in the background."""

    def __init__(self, urls: list[str]):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.carousel = Adw.Carousel(allow_scroll_wheel=False, spacing=12, height_request=320)
        for url in urls:
            frame = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, hexpand=True)
            frame.add_named(Adw.Spinner(halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER), "loading")
            self.carousel.append(frame)
            images.shared().load(url, lambda texture, f=frame: self._loaded(f, texture))
        dots = Adw.CarouselIndicatorDots(carousel=self.carousel)
        nav = Gtk.Box(spacing=6, halign=Gtk.Align.CENTER)
        if len(urls) > 1:
            back = Gtk.Button(icon_name="go-previous-symbolic", tooltip_text="Previous screenshot")
            fwd = Gtk.Button(icon_name="go-next-symbolic", tooltip_text="Next screenshot")
            for b in (back, fwd):
                b.add_css_class("flat")
                b.add_css_class("circular")
            back.connect("clicked", lambda *_: self._step(-1))
            fwd.connect("clicked", lambda *_: self._step(1))
            nav.append(back)
            nav.append(dots)
            nav.append(fwd)
        self.append(self.carousel)
        self.append(nav)

    def _step(self, delta: int) -> None:
        n = self.carousel.get_n_pages()
        target = (round(self.carousel.get_position()) + delta) % n
        self.carousel.scroll_to(self.carousel.get_nth_page(target), True)

    @staticmethod
    def _loaded(frame: Gtk.Stack, texture) -> None:
        if texture is None:
            label = Gtk.Label(label="Screenshot unavailable")
            label.add_css_class("dim-label")
            frame.add_named(label, "image")
        else:
            picture = Gtk.Picture(paintable=texture, content_fit=Gtk.ContentFit.CONTAIN, can_shrink=True)
            picture.add_css_class("screenshot")
            picture.update_property([Gtk.AccessibleProperty.LABEL], ["Screenshot"])
            frame.add_named(picture, "image")
        frame.set_visible_child_name("image")


class CategoryPage(Adw.NavigationPage):
    """The desktop apps in one category, best rated first."""

    MAX_ROWS = 500

    def __init__(self, label: str, packages: list[Package], ratings: dict, window: Window):
        super().__init__(title=label, tag="category")
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.list.add_css_class("boxed-list")
        self.list.connect("row-activated", lambda _l, row: window.show_details(row.package))
        # Every row costs time to build, so a big category shows only its best rated apps.
        total = len(packages)
        if total > self.MAX_ROWS:
            def score(pkg):
                return -ratings[pkg.attr].score if pkg.attr in ratings else 0

            best = {p.attr for p in sorted(packages, key=score)[:self.MAX_ROWS]}
            packages = [p for p in packages if p.attr in best]
        alphabetical = {pkg.attr: i for i, pkg in enumerate(packages)}
        for pkg in packages:
            self.list.append(PackageRow(pkg, window.install_state(pkg.attr), ratings.get(pkg.attr)))
        caption = Gtk.Label(label=(
            f"The {len(packages)} best rated of {total:,} apps" if total > len(packages) else f"{total} apps"
        ), xalign=0, hexpand=True, wrap=True)
        caption.add_css_class("dim-label")
        self.sort = Gtk.DropDown.new_from_strings(["Best rated", "A to Z"])
        self.sort.update_property([Gtk.AccessibleProperty.LABEL], ["Sort by"])

        def order(a: PackageRow, b: PackageRow) -> int:
            def key(row):
                rating = ratings.get(row.package.attr) if self.sort.get_selected() == 0 else None
                return (-rating.score if rating else 0, alphabetical[row.package.attr])

            return (key(a) > key(b)) - (key(a) < key(b))

        self.list.set_sort_func(order)
        self.sort.connect("notify::selected", lambda *_: self.list.invalidate_sort())
        top = Gtk.Box(spacing=12)
        top.append(caption)
        if ratings:
            top.append(self.sort)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        for side in ("top", "bottom", "start", "end"):
            getattr(box, f"set_margin_{side}")(12)
        box.append(top)
        box.append(self.list)
        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(Adw.HeaderBar())
        content = Gtk.ScrolledWindow(child=Adw.Clamp(maximum_size=900, child=box), hscrollbar_policy=Gtk.PolicyType.NEVER)
        if not packages:
            content = Adw.StatusPage(icon_name="system-search-symbolic", title="No apps here yet")
        toolbar.set_content(content)
        self.set_child(toolbar)


class DetailPage(Adw.NavigationPage):
    def __init__(self, pkg: Package, window: Window):
        super().__init__(title=pkg.display_name, tag=f"details:{pkg.attr}")
        self.package = pkg
        self.window = window
        self._following = False

        icon = package_icon(pkg, pkg.attr, 96)
        icon.set_valign(Gtk.Align.START)
        name = Gtk.Label(label=pkg.display_name, xalign=0, wrap=True)
        name.add_css_class("title-1")
        summary = Gtk.Label(label=pkg.summary or "No description", xalign=0, wrap=True)
        summary.add_css_class("title-4")
        self.version_label = Gtk.Label(label=self._version_text(), xalign=0, wrap=True)
        self.version_label.add_css_class("dim-label")

        # Install controls: one main button, with where and which version to install from
        # tucked behind "Options". Most people take the defaults, so the choice stays out of
        # the way until asked for, and the line under the buttons says what the defaults do.
        self.action_button = Gtk.Button(valign=Gtk.Align.CENTER)
        self.action_button.add_css_class("pill")
        self.action_button.connect("clicked", self._on_action)
        self.targets = window.available_targets(pkg)
        self.target = Adw.ComboRow(title="Install for", model=Gtk.StringList.new([TARGET_LABELS[t] for t in self.targets]))
        self.target.set_selected(self.targets.index(window.default_target(pkg)))
        self.target.connect("notify::selected", self._on_target_changed)
        # Which nixpkgs to install from, for "just for me" installs.
        stable = latest_stable_channel()
        self.sources: list[tuple[str, str | None]] = [
            ("Default version", None),
            (f"Stable ({stable})", f"github:NixOS/nixpkgs/{stable}"),
            ("Unstable", "github:NixOS/nixpkgs/nixos-unstable"),
        ]
        self.source_versions: dict[str, str] = {}
        self.source = Adw.ComboRow(title="Version", subtitle="Which nixpkgs release to install from",
                                   model=Gtk.StringList.new([label for label, _f in self.sources]))
        self.source.connect("notify::selected", self._on_source_changed)
        options_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        options_list.add_css_class("boxed-list")
        options_list.append(self.target)
        options_list.append(self.source)
        options_list.add_css_class("install-options")
        self.options_revealer = Gtk.Revealer(child=options_list, reveal_child=False)
        self.options_button = Gtk.ToggleButton(
            child=Adw.ButtonContent(label="Options", icon_name="pan-down-symbolic"),
            valign=Gtk.Align.CENTER, tooltip_text="Choose where to install it and which version",
        )
        self.options_button.add_css_class("flat")
        self.options_button.bind_property("active", self.options_revealer, "reveal-child",
                                          GObject.BindingFlags.SYNC_CREATE)
        self.options_button.connect(
            "toggled", lambda b: b.get_child().set_icon_name("pan-up-symbolic" if b.get_active() else "pan-down-symbolic"))
        self.try_button = Gtk.Button(label="Try It", valign=Gtk.Align.CENTER)
        self.try_button.add_css_class("pill")
        self.try_button.set_tooltip_text("Run it once without installing anything")
        self.try_button.connect("clicked", lambda *_: window.try_package(pkg, self.selected_flake()))
        self.where_label = Gtk.Label(xalign=0, wrap=True)
        self.where_label.add_css_class("caption")
        self.where_label.add_css_class("dim-label")
        self.progress_button = Gtk.Button(label="Show progress", valign=Gtk.Align.CENTER, action_name="win.activity")
        self.progress_button.add_css_class("flat")
        self.cancel_button = Gtk.Button(label="Cancel", valign=Gtk.Align.CENTER, visible=False)
        self.cancel_button.add_css_class("flat")
        self.cancel_button.connect("clicked", self._on_cancel)
        self.open_button = Gtk.Button(label="Open", valign=Gtk.Align.CENTER, visible=False)
        self.open_button.add_css_class("pill")
        self.open_button.add_css_class("suggested-action")
        self.open_button.connect("clicked", self._on_open)
        self.update_button = Gtk.Button(label="Update", valign=Gtk.Align.CENTER, visible=False)
        self.update_button.add_css_class("pill")
        self.update_button.connect("clicked", self._on_update)
        controls = Adw.WrapBox(child_spacing=12, line_spacing=8)  # wraps on narrow screens
        controls.append(self.update_button)
        controls.append(self.open_button)
        controls.append(self.action_button)
        controls.append(self.try_button)
        controls.append(self.options_button)
        controls.append(self.progress_button)
        controls.append(self.cancel_button)

        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, hexpand=True)
        text.append(name)
        text.append(summary)
        with window.catalog_lock:
            self.rating = window.catalog.rating(pkg)
        if self.rating is not None:
            stars = Gtk.Label(
                label=f"{stars_text(self.rating.average)}  {self.rating.average:.1f} · {sum(self.rating.stars):,} ratings",
                xalign=0,
            )
            stars.add_css_class("rating-stars")
            text.append(stars)
        text.append(self.version_label)
        text.append(controls)
        text.append(self.options_revealer)
        self.progress_bar = Gtk.ProgressBar(visible=False, show_text=True, margin_top=4)
        text.append(self.progress_bar)
        text.append(self.where_label)
        # Warnings sit right by the Install button, where the decision is made, and look
        # different from everything else on the page so they aren't skimmed past.
        for flag, message, css, icon_name in (
            (pkg.broken, "Marked as broken in nixpkgs, so it will probably fail to build.", "error", "dialog-error-symbolic"),
            (pkg.insecure, "Has known security vulnerabilities.", "error", "dialog-error-symbolic"),
            (pkg.unfree, f"Unfree license: {pkg.license or 'proprietary'}.", "warning", "dialog-warning-symbolic"),
            (not pkg.supports(current_system()), f"Not listed as supporting {current_system()}.",
             "warning", "dialog-warning-symbolic"),
        ):
            if flag:
                notice = Gtk.Box(spacing=10, margin_top=6)
                notice.add_css_class("notice")
                notice.add_css_class(css)
                notice.append(Gtk.Image(icon_name=icon_name, valign=Gtk.Align.START))
                notice.append(Gtk.Label(label=message, xalign=0, wrap=True, hexpand=True))
                text.append(notice)

        top = Gtk.Box(spacing=24)
        top.append(icon)
        top.append(text)

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24)
        for side in ("top", "bottom", "start", "end"):
            getattr(content, f"set_margin_{side}")(24)
        content.append(top)

        self.extra: AdditionalConfigGroup | None = None
        self.extra_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, visible=False)
        self.offered = None
        if window.system_available:
            with window.catalog_lock:
                self.offered = window.catalog.additional_config(pkg)
        content.append(self.extra_box)
        self._show_extra()

        if pkg.screenshots:
            content.append(Screenshots(pkg.screenshots))

        if pkg.is_flatpak:
            note = Gtk.Label(
                label="This app isn’t in nixpkgs, so it installs from Flathub as a Flatpak. "
                      "Flatpak apps run in a sandbox and update separately from NixOS.",
                xalign=0, wrap=True,
            )
            note.add_css_class("dim-label")
            content.append(note)

        if pkg.about:
            about = Gtk.Label(label=pkg.about, xalign=0, wrap=True, selectable=True)
            content.append(about)
        elif pkg.app_summary and pkg.description and pkg.description.lower() not in (
            pkg.app_summary.lower(), pkg.display_name.lower()
        ):
            content.append(Gtk.Label(label=pkg.description, xalign=0, wrap=True, selectable=True))

        if self.rating is not None and pkg.app_id:
            content.append(ReviewsSection(pkg, self.rating, window))

        info = Adw.PreferencesGroup(title="Details")
        if pkg.is_flatpak:
            self._info_row(info, "Flathub ID", pkg.app_id, copy=True)
            self._info_row(info, "Developer", pkg.developer)
        else:
            self._info_row(info, "Attribute", pkg.attr, copy=True)
        self._info_row(info, "Version", pkg.version)
        self._info_row(info, "License", pkg.license)
        if pkg.homepage.startswith(("https://", "http://")):
            self._link_row(info, "Homepage", pkg.homepage)
        if pkg.source_url:
            self._link_row(info, "Package source", pkg.source_url)
        self._info_row(info, "Maintainers", ", ".join(pkg.maintainers))
        self._info_row(info, "Command", pkg.main_program)
        if not pkg.is_flatpak:
            self._info_row(info, "Try it from a terminal",
                           f"nix run nixpkgs#{pkg.attr}" if pkg.main_program else f"nix shell nixpkgs#{pkg.attr}", copy=True)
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

    def _version_text(self) -> str:
        pkg = self.package
        if not pkg.version:
            return pkg.attr
        return f"Version {pkg.version}" + (" on Flathub" if pkg.is_flatpak else "")

    def _selected_target(self) -> str:
        return self.targets[min(self.target.get_selected(), len(self.targets) - 1)]

    def selected_flake(self) -> str | None:
        if self._selected_target() != "profile":
            return None
        return self.sources[self.source.get_selected()][1]

    # -- additional config ----------------------------------------------------------

    def _saved_extra(self) -> ExtraConfig | None:
        """The additional config the app has already written for this package."""
        config, attr = self.window.system_config, self.package.attr
        if attr not in config.options and attr not in config.groups:
            return None
        return ExtraConfig(config.options.get(attr, {}), config.groups.get(attr, []))

    def _show_extra(self) -> None:
        """(Re)build "Include additional config" from what is saved now."""
        if self.offered is None:
            return
        saved = self._saved_extra()
        # Switched on to begin with where it is what most people want: installing a program
        # system-wide. Services wait to be asked for, since they start running straight away.
        wanted = (not self.window.installed.get(self.package.attr) and self._selected_target() == "system"
                  and self.offered.module.path.startswith("programs."))
        clear_box(self.extra_box)
        self.extra = AdditionalConfigGroup(self.offered, self.window, saved, saved is not None or wanted,
                                           self._on_extra_changed, self._on_extra_save)
        self.extra_box.append(self.extra)
        self.extra_box.set_visible(True)

    def installed_changed(self) -> None:
        """Something was installed, removed or changed. Follow the saved config, keeping unsaved edits."""
        saved = self._saved_extra()
        if self.extra is not None and saved != self.extra.saved and not (self.extra.saved is None and saved is None):
            self._show_extra()
        self.update_state()

    def _on_extra_changed(self) -> None:
        # The config is part of NixOS, so the package has to be installed system-wide with it.
        if self.extra is not None and self.extra.active and "system" in self.targets:
            self._select_target("system")
        self.update_state()

    def _select_target(self, target: str) -> None:
        """Choose where to install this package without changing the default for others."""
        if self._selected_target() != target:
            self._following = True
            self.target.set_selected(self.targets.index(target))
            self._following = False

    def _on_extra_save(self) -> None:
        if self.extra is not None:
            self.window.request_config(self.package, self.extra.value())

    def _on_cancel(self, *_):
        op = self.window.queue.progress_for(self.package.attr)
        if op is not None:
            self.window.queue.cancel(op)
            self.update_state()

    def _on_target_changed(self, *_):
        if self._following:
            return
        if self.extra is not None and self.extra.active and self._selected_target() != "system":
            self.extra.set_active(False)
        if self._selected_target() != "flatpak":
            self.window.set_install_target(self._selected_target())
        self.update_state()

    def _on_source_changed(self, *_):
        self.update_state()
        label, flake = self.sources[self.source.get_selected()]
        if flake is None:
            self.version_label.set_label(self._version_text())
            return
        name = label.split(" (")[0].lower()
        if flake in self.source_versions:
            self.version_label.set_label(f"Version {self.source_versions[flake]} in {name}")
            return
        self.version_label.set_label(f"Checking the version in {name}… (the first check downloads nixpkgs)")
        pkg, window = self.package, self.window

        def done(result):
            if isinstance(result, Exception):
                text = f"Couldn’t check the version in {name}"
            else:
                self.source_versions[flake] = result
                text = f"Version {result} in {name}"
            if self.sources[self.source.get_selected()][1] == flake:
                self.version_label.set_label(text)

        run_in_thread(lambda: window.profile.version_in(pkg.attr, flake), done)

    def update_state(self) -> None:
        attr = self.package.attr
        window = self.window
        installed = window.installed.get(attr, [])
        working = attr in window.queue.pending_attrs()
        op = window.queue.progress_for(attr)
        busy = op is not None
        target = self._selected_target()
        self.action_button.remove_css_class("suggested-action")
        self.action_button.remove_css_class("destructive-action")
        self.action_button.set_sensitive(not working)
        self.progress_button.set_visible(busy)
        self.cancel_button.set_visible(busy)
        self.cancel_button.set_sensitive(op is not None and not op.token.cancelled)
        removable = [i for i in installed if i.source != "config"]
        self.action_button.set_visible(working or bool(removable) or not installed)
        if self.extra is not None:
            self.extra.set_sensitive(not working)
            self.extra.save_button.set_visible(bool(installed) and not working and self.extra.differs_from_saved())
        self.open_button.set_visible(not working and window.find_app(self.package) is not None)
        update = None if working else window.update_for(attr)
        self.update_button.set_visible(update is not None)
        if update is not None:
            self.update_button.set_label(f"Update to {update[1]}")
            self.update_button.add_css_class("suggested-action")
            self.open_button.remove_css_class("suggested-action")
        self.progress_bar.set_visible(busy)
        if op is not None:
            self.show_progress(op)
        can_choose = not working and not installed
        self.target.set_visible(len(self.targets) > 1)
        self.source.set_visible(target == "profile")
        has_options = can_choose and (len(self.targets) > 1 or target == "profile")
        self.options_button.set_visible(has_options)
        if not has_options:
            self.options_button.set_active(False)
        self.try_button.set_visible(can_choose and not self.package.is_flatpak and not busy)
        if working:
            self.action_button.set_label("Working…")
            self.where_label.set_label("This can take a while for large packages.")
        elif installed:
            # Not red: when installed, Open or Update is the thing to do, and removing asks first anyway.
            self.action_button.set_label("Remove")
            places = sorted({SOURCE_LABELS[i.source].replace("Installed ", "").replace("Flatpak apps", "as a Flatpak")
                             .replace("In your own", "by your own") for i in installed})
            note = "" if removable else " To remove it, edit that configuration."
            if attr in window.held:
                note += f" Version {window.held[attr]} needs a system update first."
            self.where_label.set_label("Installed " + " and ".join(places) + "." + note)
        else:
            self.action_button.set_label("Install")
            self.action_button.add_css_class("suggested-action")
            if busy:
                self.where_label.set_label("Getting it ready to try. Nothing is installed.")
            elif target == "flatpak":
                self.where_label.set_label(
                    "Installs it from Flathub for your user. No password needed."
                    if window.flatpak_available else "Needs Flatpak, which isn’t set up yet. Install shows how."
                )
            elif target == "system" and self.extra is not None and self.extra.active:
                self.where_label.set_label("Installs system-wide with the additional config below, and rebuilds. "
                                           "Needs your password.")
            elif target == "system":
                self.where_label.set_label("Installs system-wide: adds it to your NixOS configuration and rebuilds. "
                                           "Needs your password.")
            elif target == "home":
                self.where_label.set_label("Installs with Home Manager: adds it to your configuration and runs "
                                           "home-manager switch.")
            else:
                label, flake = self.sources[self.source.get_selected()]
                version = "" if flake is None else f", from {label.split(' (')[0].lower()}"
                self.where_label.set_label(f"Installs just for you{version}. No password needed.")

    def show_progress(self, op: Operation) -> None:
        self.progress_bar.set_visible(True)
        if op.status == "queued":
            self.progress_bar.set_fraction(0)
            self.progress_bar.set_text("Waiting for other changes to finish")
        elif op.progress is None:
            self.progress_bar.pulse()
            self.progress_bar.set_text(op.progress_text or "Preparing…")
        else:
            self.progress_bar.set_fraction(op.progress)
            detail = f" · {op.progress_text}" if op.progress_text else ""
            self.progress_bar.set_text(f"{int(op.progress * 100)}%{detail}")

    def _on_update(self, *_):
        for item in self.window.installed.get(self.package.attr, []):
            if self.window.updates.get((item.source, item.attr)):
                self.window.request_update(item)
                return

    def _on_open(self, *_):
        app = self.window.find_app(self.package)
        if app is not None:
            app.launch([], self.get_display().get_app_launch_context())

    def _on_action(self, *_):
        installed = [i for i in self.window.installed.get(self.package.attr, []) if i.source != "config"]
        if installed:
            # Remove from the profile first if it is in both places; the next click removes the other.
            self.window.confirm_remove(sorted(installed, key=lambda i: i.source)[0], self.package.display_name)
        else:
            target = self._selected_target()
            extra = self.extra.value() if self.extra is not None and self.extra.active and target == "system" else None
            self.window.request_install(self.package, target, self.selected_flake(), extra)


class ActivityDialog(Adw.Dialog):
    def __init__(self, queue: OperationQueue):
        super().__init__(title="Activity", content_width=720, content_height=520)
        self.queue = queue
        self.buffer = Gtk.TextBuffer()
        view = Gtk.TextView(buffer=self.buffer, editable=False, monospace=True, wrap_mode=Gtk.WrapMode.WORD_CHAR)
        for side in ("top", "bottom", "left", "right"):
            getattr(view, f"set_{side}_margin")(12)
        self.scroller = Gtk.ScrolledWindow(child=view, vexpand=True)
        header = Adw.HeaderBar()
        self.cancel_button = Gtk.Button(label="Cancel", tooltip_text="Stop what is running now")
        self.cancel_button.connect("clicked", self._on_cancel)
        header.pack_start(self.cancel_button)
        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(header)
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
        self._change_handler = queue.connect("changed", lambda *_: self._update_cancel())
        self._update_cancel()
        self._last_op = queue.operations[-1] if queue.operations else None
        self.connect("closed", self._on_closed)
        GLib.idle_add(self._scroll_to_end)

    @staticmethod
    def _heading(op: Operation) -> str:
        status = {"queued": "waiting", "running": "running", "done": "done", "failed": "failed",
                  "cancelled": "cancelled"}[op.status]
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
        self._append(f"── {op.title}: {op.status} ──")
        GLib.idle_add(self._scroll_to_end)

    def _running(self) -> Operation | None:
        return next((op for op in self.queue.operations if op.status == "running"), None)

    def _update_cancel(self) -> None:
        op = self._running()
        self.cancel_button.set_visible(op is not None)
        self.cancel_button.set_sensitive(op is not None and not op.token.cancelled)

    def _on_cancel(self, *_) -> None:
        op = self._running()
        if op is not None:
            self.queue.cancel(op)

    def _on_closed(self, *_):
        self.queue.disconnect(self._line_handler)
        self.queue.disconnect(self._finish_handler)
        self.queue.disconnect(self._change_handler)


class PreferencesDialog(Adw.PreferencesDialog):
    def __init__(self, window: Window):
        super().__init__(title="Preferences")
        self.window = window
        page = Adw.PreferencesPage()

        installing = Adw.PreferencesGroup(title="Installing")
        self.targets = [t for t in ("profile", "home", "system") if window.source_available(t)]
        descriptions = {
            "profile": "Just for me (Nix profile)",
            "home": "Home Manager (home.nix)",
            "system": "System-wide (NixOS configuration)",
        }
        target = Adw.ComboRow(
            title="Install packages",
            subtitle="Where the Install button puts packages by default",
            model=Gtk.StringList.new([descriptions[t] for t in self.targets]),
        )
        current = window.settings.install_target
        target.set_selected(self.targets.index(current) if current in self.targets else 0)
        target.set_sensitive(len(self.targets) > 1)
        target.connect("notify::selected", lambda row, _p: window.set_install_target(self.targets[row.get_selected()]))
        installing.add(target)

        flathub = Adw.SwitchRow(
            title="Show apps from Flathub",
            subtitle="Offer Flathub apps that nixpkgs doesn’t have. They install as Flatpaks.",
            active=window.settings.show_flathub,
        )
        flathub.connect("notify::active", self._on_flathub_toggled)
        installing.add(flathub)
        preview_row = Adw.SwitchRow(
            title="Preview changes",
            subtitle="Show the download size and what will change before installing or updating",
            active=window.settings.preview,
        )
        preview_row.connect("notify::active", self._on_switch, "preview")
        installing.add(preview_row)
        page.add(installing)

        if window.system_available:
            system = Adw.PreferencesGroup(
                title="NixOS configuration",
                description="Where system-wide installs are written. A folder with a flake.nix is rebuilt as a flake.",
            )
            folder = Adw.EntryRow(title="Configuration folder", text=window.settings.system_config_dir,
                                  show_apply_button=True)
            folder.connect("apply", self._on_system_dir_apply)
            system.add(folder)
            host = Adw.EntryRow(title="Flake host name (empty means this computer’s)", text=window.settings.flake_host,
                                show_apply_button=True)
            host.connect("apply", self._on_host_apply)
            system.add(host)
            setup = Adw.ActionRow(
                title="System-wide setup",
                subtitle=("Imported in your configuration" if window.system_imported else "Not imported yet")
                + (" · flake" if window.system.uses_flake else ""),
                activatable=True,
            )
            setup.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))
            setup.connect("activated", lambda *_: SystemSetupDialog(window.system).present(self))
            system.add(setup)
            page.add(system)

        if window.home_available:
            home = Adw.PreferencesGroup(title="Home Manager")
            home_dir = Adw.EntryRow(title="Configuration folder (empty means ~/.config/home-manager)",
                                    text=window.settings.home_manager_dir, show_apply_button=True)
            home_dir.connect("apply", self._on_home_dir_apply)
            home.add(home_dir)
            setup = Adw.ActionRow(
                title="Home Manager setup",
                subtitle="Imported in your configuration" if window.home_imported else "Not imported yet",
                activatable=True,
            )
            setup.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))
            setup.connect("activated", lambda *_: SystemSetupDialog(window.home).present(self))
            home.add(setup)
            page.add(home)

        notifications = Adw.PreferencesGroup(title="Updates")
        system_timer = updates.managed_by_system()
        background = Adw.SwitchRow(
            title="Check for updates in the background",
            subtitle=("Turned on in your NixOS configuration" if system_timer else
                      "Once a day, with a notification when something new is available"),
            active=system_timer or updates.timer_enabled(),
            sensitive=not system_timer,
        )
        background.connect("notify::active", self._on_background_toggled)
        notifications.add(background)
        page.add(notifications)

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
        auto = Adw.SwitchRow(
            title="Refresh automatically",
            subtitle="Once a day, in the background, but not on a metered connection",
            active=window.settings.auto_refresh,
        )
        auto.connect("notify::active", self._on_switch, "auto_refresh")
        catalog.add(auto)
        refresh = Adw.ButtonRow(title="Refresh package list")
        refresh.connect("activated", lambda *_: (self.close(), window.refresh_catalog()))
        catalog.add(refresh)
        page.add(catalog)

        # Settings few people need go last, so the common ones are quick to find.
        advanced = Adw.PreferencesGroup(title="Advanced")
        flake = Adw.EntryRow(title="Flake for “just for me” installs", text=window.settings.flake, show_apply_button=True)
        flake.connect("apply", self._on_flake_apply)
        advanced.add(flake)
        page.add(advanced)

        self.add(page)

    def _saved(self, text: str = "Saved") -> None:
        self.window.settings.save()
        self.add_toast(Adw.Toast(title=GLib.markup_escape_text(text)))

    def _on_flake_apply(self, row) -> None:
        value = row.get_text().strip() or "nixpkgs"
        self.window.settings.flake = value
        self.window.profile.flake = value
        self._saved()

    def _on_switch(self, row, _pspec, name: str) -> None:
        setattr(self.window.settings, name, row.get_active())
        self._saved()

    def _on_flathub_toggled(self, row, _pspec) -> None:
        self.window.settings.show_flathub = row.get_active()
        self._saved()
        self.window._on_search_changed(self.window.search_entry)

    def _on_system_dir_apply(self, row) -> None:
        import os

        value = os.path.expanduser(row.get_text().strip()) or "/etc/nixos"
        if not os.path.isabs(value) or not os.path.isdir(value):
            self.add_toast(Adw.Toast(title="That folder doesn’t exist"))
            return
        self.window.settings.system_config_dir = value
        self.window.system.configure(value, self.window.settings.flake_host)
        self._saved()
        self.window.reload_installed()

    def _on_host_apply(self, row) -> None:
        value = row.get_text().strip()
        if value and not FLAKE_HOST_RE.match(value):
            self.add_toast(Adw.Toast(title="Use only letters, numbers, dots, dashes and underscores"))
            return
        self.window.settings.flake_host = value
        self.window.system.configure(self.window.settings.system_config_dir, value)
        self._saved()

    def _on_home_dir_apply(self, row) -> None:
        self.window.settings.home_manager_dir = row.get_text().strip()
        self.window.home.configure(self.window.settings.home_manager_dir)
        self._saved()
        self.window.reload_installed()

    def _on_background_toggled(self, row, _pspec) -> None:
        if updates.managed_by_system():
            return
        try:
            if row.get_active():
                updates.enable_timer()
                text = "You’ll get a notification when updates are available"
            else:
                updates.disable_timer()
                text = "Background checks turned off"
        except OSError as err:
            text = f"Couldn’t change background checks: {err}"
        self.add_toast(Adw.Toast(title=GLib.markup_escape_text(text)))

    def _on_channel_apply(self, row) -> None:
        self.window.settings.channel = normalize_channel(row.get_text())
        row.set_text(self.window.settings.channel)
        self.window.settings.save()
        self.close()
        self.window.refresh_catalog()


class SystemSetupDialog(Adw.Dialog):
    """How to import the app's managed file into a NixOS or Home Manager configuration."""

    def __init__(self, backend):
        home = backend.source == "home"
        super().__init__(title="Set up Home Manager installs" if home else "Set up system-wide installs",
                         content_width=560)
        name = backend.managed_file.name
        snippet = f"imports = [ ./{name} ];"
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        for side in ("top", "bottom", "start", "end"):
            getattr(body, f"set_margin_{side}")(24)

        def para(text):
            label = Gtk.Label(label=text, xalign=0, wrap=True)
            body.append(label)

        command = "home-manager switch" if home else "nixos-rebuild switch"
        para(
            f"When you install something {'with Home Manager' if home else 'system-wide'}, this app writes it into "
            f"{backend.managed_file} and runs {command}. Your own configuration needs to import that file once."
        )
        main_file = "home.nix" if home else "configuration.nix"
        para(f"Add this line to {backend.config_dir / main_file}, or to the module list in your flake:")
        code = Gtk.Label(label=snippet, xalign=0, selectable=True)
        code.add_css_class("monospace")
        code.add_css_class("card")
        code_box = Gtk.Box(spacing=6)
        code_box.append(code)
        copy = Gtk.Button(icon_name="edit-copy-symbolic", tooltip_text="Copy", valign=Gtk.Align.CENTER)
        copy.add_css_class("flat")
        copy.connect("clicked", lambda *_: self.get_clipboard().set(snippet))
        code_box.append(copy)
        body.append(code_box)
        para(
            f"If your configuration already has an imports list, add ./{name} to it instead. "
            "Install one package first so the file exists, then add the import and the package "
            "will appear after the next rebuild."
        )
        if getattr(backend, "uses_flake", False) or (backend.config_dir / "flake.nix").exists():
            para("Your configuration is a flake. The app adds the file to git for you, so the flake can see it.")
        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(Adw.HeaderBar())
        toolbar.set_content(body)
        self.set_child(toolbar)
