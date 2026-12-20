"""The History page (rollback and disk space) and the ratings and reviews widgets."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from gi.repository import Adw, Gtk, Pango

from . import history, odrs
from .catalog import cache_dir
from .operations import Operation

if TYPE_CHECKING:
    from .catalog import Package
    from .window import Window

MAX_ROWS = 25


def when(timestamp: float, with_time: bool = True) -> str:
    if not timestamp:
        return "unknown date"
    fmt = "%-d %b %Y, %H:%M" if with_time else "%-d %b %Y"
    return time.strftime(fmt, time.localtime(timestamp))


def stars_text(value: float) -> str:
    full = max(0, min(5, round(value)))
    return "★" * full + "☆" * (5 - full)


def _margins(widget: Gtk.Widget, n: int) -> None:
    for side in ("top", "bottom", "start", "end"):
        getattr(widget, f"set_margin_{side}")(n)


class HistoryView(Gtk.ScrolledWindow):
    """Past versions of each profile, with one-click rollback, and the store's disk use."""

    def __init__(self, window: "Window"):
        super().__init__(hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.window = window
        self.loading = False

        self.storage_group = Adw.PreferencesGroup(
            title="Disk space",
            description="Old versions keep their files until you clean up. Cleaning up never touches what you use now.",
        )
        cleanup = Gtk.Button(label="Free up space…", valign=Gtk.Align.CENTER)
        cleanup.connect("clicked", lambda *_: self.confirm_cleanup())
        self.storage_group.set_header_suffix(cleanup)
        self.storage_row = Adw.ActionRow(title="Nix store", subtitle="Checking…", use_markup=False)
        self.storage_bar = Gtk.LevelBar(min_value=0, max_value=1, valign=Gtk.Align.CENTER, width_request=120)
        self.storage_row.add_suffix(self.storage_bar)
        self.storage_group.add(self.storage_row)

        self.groups: dict[str, tuple[Adw.PreferencesGroup, list[Gtk.Widget]]] = {}
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24)
        _margins(box, 18)
        box.append(self.storage_group)
        for key, title, description in (
            ("profile", "Your packages",
             "Every install, update or removal makes a new version. Going back is instant, and you can come forward again."),
            ("home", "Home Manager",
             "Each “home-manager switch” makes a new generation of your home configuration."),
            ("system", "System",
             "Each rebuild makes a new generation. You can also choose one from the boot menu when you start the computer."),
        ):
            group = Adw.PreferencesGroup(title=title, description=description)
            self.groups[key] = (group, [])
            box.append(group)
        self.set_child(Adw.Clamp(maximum_size=900, child=box))

    # -- loading -----------------------------------------------------------------

    def refresh(self) -> None:
        if self.loading:
            return
        self.loading = True
        win = self.window

        def work():
            return {
                "profile": history.list_profile_versions(),
                "home": history.list_home_generations() if win.home_available else None,
                "system": history.list_system_generations() if win.system_available else None,
                "storage": history.storage(),
            }

        def done(result):
            self.loading = False
            if isinstance(result, Exception):
                win.toast(f"Couldn’t read the history: {result}")
                return
            self._show_storage(result["storage"])
            for key in ("profile", "home", "system"):
                self._fill(key, result[key])

        from .window import run_in_thread

        run_in_thread(work, done)

    def _show_storage(self, info: history.Storage | None) -> None:
        if info is None or not info.total:
            self.storage_row.set_subtitle("Couldn’t read the disk usage")
            self.storage_bar.set_visible(False)
            return
        fs = history.format_size
        self.storage_row.set_subtitle(f"{fs(info.used)} used, {fs(info.free)} free of {fs(info.total)}")
        self.storage_bar.set_value(info.used / info.total)

    def _fill(self, key: str, generations: list[history.Generation] | None) -> None:
        group, rows = self.groups[key]
        for row in rows:
            group.remove(row)
        rows.clear()
        group.set_visible(generations is not None)
        if generations is None:
            return
        if not generations:
            row = Adw.ActionRow(title="No earlier versions yet")
            row.add_css_class("dim-label")
            group.add(row)
            rows.append(row)
            return
        for gen in generations[:MAX_ROWS]:
            row = self._row(key, gen)
            group.add(row)
            rows.append(row)

    def _row(self, key: str, gen: history.Generation) -> Adw.ActionRow:
        noun = "Version" if key == "profile" else "Generation"
        row = Adw.ActionRow(title=f"{noun} {gen.number} · {when(gen.date)}", use_markup=False)
        if gen.changes:
            row.set_subtitle("; ".join(gen.changes))
        elif gen.label:
            row.set_subtitle(f"NixOS {gen.label}")
        row.set_subtitle_lines(2)
        if gen.current:
            current = Gtk.Label(label="In use", valign=Gtk.Align.CENTER)
            current.add_css_class("success")
            current.add_css_class("caption-heading")
            row.add_suffix(current)
        else:
            button = Gtk.Button(label="Restore", valign=Gtk.Align.CENTER)
            button.update_property([Gtk.AccessibleProperty.LABEL], [f"Restore {noun.lower()} {gen.number}"])
            button.connect("clicked", lambda *_: self.confirm_restore(key, gen))
            row.add_suffix(button)
        return row

    # -- actions -----------------------------------------------------------------

    def confirm_restore(self, key: str, gen: history.Generation) -> None:
        win = self.window
        date = when(gen.date)
        if key == "profile":
            heading = f"Go back to version {gen.number}?"
            body = (f"Your packages will be exactly as they were on {date}. "
                    "Newer versions are kept, so you can come back to them here.")
            run = lambda on_line, on_progress: win.profile.rollback(gen.number, on_line, on_progress)  # noqa: E731
        elif key == "home":
            heading = f"Switch to Home Manager generation {gen.number}?"
            body = (f"Your home configuration goes back to how it was on {date}. "
                    "Your configuration files aren’t changed, so the next “home-manager switch” brings back the current setup.")
            run = lambda on_line, on_progress: history.activate_home_generation(gen.path, on_line, on_progress)  # noqa: E731
        else:
            heading = f"Switch the system to generation {gen.number}?"
            body = (f"NixOS switches to the configuration from {date}"
                    + (f" (NixOS {gen.label})" if gen.label else "") + ". This needs your password. "
                    "Your configuration files aren’t changed, so the next rebuild brings back the current setup. "
                    "Some changes, like a new kernel, only take effect after a restart.")
            run = lambda on_line, on_progress: win.system.rollback(gen.number, on_line, on_progress)  # noqa: E731
        dialog = Adw.AlertDialog(heading=heading, body=body)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("restore", "Restore")
        dialog.set_response_appearance("restore", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def respond(_d, response):
            if response != "restore":
                return
            noun = "version" if key == "profile" else "generation"
            win.queue.add(Operation(
                title=f"Restore {noun} {gen.number}", run=run,
                done_message=f"Restored {noun} {gen.number}", failed_message=f"Couldn’t restore {noun} {gen.number}",
            ))
            win.toast("Restoring…")

        dialog.connect("response", respond)
        dialog.present(win)

    def confirm_cleanup(self) -> None:
        win = self.window
        dialog = Adw.AlertDialog(
            heading="Free up space?",
            body="This deletes files in the Nix store that nothing uses any more, such as downloads from "
                 "packages you removed. What you use now is never affected.",
        )
        old = Gtk.CheckButton(label="Also delete versions older than 30 days")
        old.set_tooltip_text("You won’t be able to restore those versions afterwards")
        note = Gtk.Label(
            label="This frees much more space, but you can’t go back to those versions afterwards."
                  + (" For the system it needs your password." if win.system_available else ""),
            xalign=0, wrap=True,
        )
        note.add_css_class("caption")
        note.add_css_class("dim-label")
        extra = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        extra.append(old)
        extra.append(note)
        dialog.set_extra_child(extra)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("clean", "Free Up Space")
        dialog.set_response_appearance("clean", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("clean")
        dialog.set_close_response("cancel")

        def finished(op: Operation) -> None:
            freed = history.parse_freed("\n".join(op.log))
            if op.status == "done":
                op.done_message = f"Freed {history.format_size(freed)}" if freed else "Nothing to clean up"

        def respond(_d, response):
            if response != "clean":
                return
            days = 30 if old.get_active() else None
            win.queue.add(Operation(
                title="Free up space", on_done=finished,
                run=lambda on_line, on_progress: history.collect_garbage(days, on_line, on_progress),
                failed_message="Couldn’t free up space",
            ))
            if days and win.system_available:
                win.queue.add(Operation(
                    title="Delete old system generations", on_done=finished,
                    run=lambda on_line, on_progress: win.system.collect_garbage(days, on_line, on_progress),
                    failed_message="Couldn’t delete old system generations",
                ))
            win.toast("Cleaning up…")

        dialog.connect("response", respond)
        dialog.present(win)


class RatingSummary(Gtk.Box):
    """"★★★★☆ 4.2 · 718 ratings" with a bar per star count."""

    def __init__(self, rating: odrs.Rating):
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=24)
        big = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, valign=Gtk.Align.CENTER)
        number = Gtk.Label(label=f"{rating.average:.1f}")
        number.add_css_class("title-1")
        stars = Gtk.Label(label=stars_text(rating.average))
        stars.add_css_class("rating-stars")
        count = Gtk.Label(label=f"{sum(rating.stars):,} ratings")
        count.add_css_class("dim-label")
        count.add_css_class("caption")
        for w in (number, stars, count):
            big.append(w)
        self.append(big)
        bars = Gtk.Grid(column_spacing=8, row_spacing=2, hexpand=True, valign=Gtk.Align.CENTER)
        top = max(rating.stars) or 1
        for i, n in enumerate(reversed(rating.stars)):
            label = Gtk.Label(label=str(5 - i), xalign=1)
            label.add_css_class("caption")
            bar = Gtk.LevelBar(min_value=0, max_value=1, value=n / top, hexpand=True, valign=Gtk.Align.CENTER)
            bar.remove_offset_value("low")
            bar.remove_offset_value("high")
            bar.remove_offset_value("full")
            bars.attach(label, 0, i, 1, 1)
            bars.attach(bar, 1, i, 1, 1)
        self.append(bars)
        self.update_property([Gtk.AccessibleProperty.LABEL],
                             [f"Rated {rating.average:.1f} out of 5 from {sum(rating.stars)} ratings"])


class ReviewsSection(Gtk.Box):
    """Ratings and the most helpful reviews from ODRS, loaded when the page opens."""

    def __init__(self, pkg: "Package", rating: odrs.Rating, window: "Window"):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        heading = Gtk.Label(label="Ratings and reviews", xalign=0)
        heading.add_css_class("title-4")
        self.append(heading)
        self.append(RatingSummary(rating))
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, visible=False)
        self.list.add_css_class("boxed-list")
        self.append(self.list)
        self.status = Gtk.Label(label="Loading reviews…", xalign=0)
        self.status.add_css_class("dim-label")
        self.append(self.status)
        source = Gtk.Label(label="From the Open Desktop Ratings Service, shared with GNOME Software and KDE Discover.",
                           xalign=0, wrap=True)
        source.add_css_class("caption")
        source.add_css_class("dim-label")
        self.append(source)

        keys = odrs.candidate_keys(pkg.app_id, pkg.main_program)

        def work():
            return odrs.fetch_reviews(pkg.app_id, keys, odrs.user_hash(cache_dir()), pkg.version, limit=5)

        def done(reviews):
            if isinstance(reviews, Exception):
                self.status.set_label("Couldn’t load reviews.")
                return
            self._show(reviews[:5])

        from .window import run_in_thread

        run_in_thread(work, done)

    def _show(self, reviews: list[odrs.Review]) -> None:
        if not reviews:
            self.status.set_label("No written reviews yet.")
            return
        self.status.set_visible(False)
        self.list.set_visible(True)
        for review in reviews:
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            _margins(box, 12)
            top = Gtk.Box(spacing=8)
            stars = Gtk.Label(label=stars_text(review.stars), valign=Gtk.Align.CENTER)
            stars.add_css_class("rating-stars")
            title = Gtk.Label(label=review.summary or "Review", xalign=0, wrap=True, hexpand=True)
            title.add_css_class("heading")
            top.append(stars)
            top.append(title)
            box.append(top)
            meta = " · ".join(p for p in (review.author, when(review.date, with_time=False), review.distro) if p)
            info = Gtk.Label(label=meta, xalign=0, wrap=True, ellipsize=Pango.EllipsizeMode.NONE)
            info.add_css_class("caption")
            info.add_css_class("dim-label")
            box.append(info)
            if review.description:
                box.append(Gtk.Label(label=review.description, xalign=0, wrap=True, selectable=True))
            row = Gtk.ListBoxRow(activatable=False, child=box)
            row.update_property([Gtk.AccessibleProperty.LABEL],
                                [f"{review.stars} stars: {review.summary}. {review.description}"])
            self.list.append(row)
