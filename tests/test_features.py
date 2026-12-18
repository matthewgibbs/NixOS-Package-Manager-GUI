"""Tests for rollback, Home Manager, flakes, unfree, storage, channels, ratings, update checks and Flatpak."""

import json
import os
import stat
import time
from pathlib import Path

import pytest

from nix_packages_gui import backends, helper, history, odrs, trying, updates
from nix_packages_gui.backends import (
    HomeManagerBackend,
    InstalledPackage,
    ManagedConfig,
    ProfileBackend,
    SystemBackend,
    parse_config,
    render_module,
    run_command,
    unfree_names,
)
from nix_packages_gui.catalog import latest_stable_channel
from nix_packages_gui.flatpak import FlatpakBackend, app_id_of

DATA = Path(__file__).parent / "data"


def fake_tool(tmp_path, name, script):
    """A stand-in for a command-line tool that records its arguments."""
    path = tmp_path / name
    path.write_text("#!/bin/sh\n" + f'echo "$@" >> {tmp_path}/{name}.args\n' + script)
    path.chmod(0o755)
    return str(path)


# -- unfree handling and the managed module ------------------------------------


def test_render_and_parse_unfree_allowlist():
    text = render_module(["steam", "vlc"], unfree=["steam", "steam-unwrapped"])
    assert 'nixpkgs.config.allowUnfreePredicate = pkg: builtins.elem (lib.getName pkg) [' in text
    assert '"steam-unwrapped"' in text
    config = parse_config(text)
    assert config.packages == ["steam", "vlc"]
    assert config.unfree == ["steam", "steam-unwrapped"]
    assert config.allows_unfree("steam") and not config.allows_unfree("google-chrome")


def test_render_allow_all_unfree_and_home_manager_option():
    text = render_module(["vlc"], allow_all_unfree=True, option="home.packages")
    assert "home.packages = with pkgs; [" in text
    assert "nixpkgs.config.allowUnfree = true;" in text
    assert parse_config(text).allow_all_unfree
    # no unfree section at all when nothing is allowed
    assert "UNFREE" not in render_module(["vlc"])


@pytest.mark.parametrize("name", ['bad"name', "a b", "", "${x}"])
def test_render_rejects_bad_unfree_names(name):
    with pytest.raises(ValueError):
        render_module(["vlc"], unfree=[name])


def test_unfree_names():
    assert unfree_names("steam") == ["steam", "steam-unwrapped"]
    assert unfree_names('x"y') == []


# -- flakes and configurable system config --------------------------------------


def test_system_apply_command_with_flake_dir_and_unfree(monkeypatch, tmp_path):
    monkeypatch.setattr(backends, "find_helper", lambda: "/h")
    system = SystemBackend()
    system.configure(str(tmp_path), "laptop")
    argv = system.apply_command(ManagedConfig(packages=["vlc", "steam"], unfree=["steam"], allow_all_unfree=False))
    assert argv == ["pkexec", "/h", "apply", "--config-dir", str(tmp_path), "--flake-host", "laptop",
                    "--unfree", "steam", "--", "steam", "vlc"]
    assert system.managed_file == tmp_path / "nix-packages-gui.nix"
    system.configure(str(tmp_path), "bad host")
    with pytest.raises(ValueError):
        system.apply_command(["vlc"])


def test_rebuild_command_flake_and_classic(tmp_path, monkeypatch):
    monkeypatch.setattr(helper, "_rebuild", lambda *a: ["nixos-rebuild", *a])
    assert helper.rebuild_command(tmp_path) == [
        "nixos-rebuild", "switch", "-I", f"nixos-config={tmp_path / 'configuration.nix'}"]
    assert helper.rebuild_command(Path("/etc/nixos"), upgrade=True) == ["nixos-rebuild", "switch", "--upgrade"]
    (tmp_path / "flake.nix").write_text("{}")
    assert helper.rebuild_command(tmp_path, "laptop") == ["nixos-rebuild", "switch", "--flake", f"{tmp_path}#laptop"]
    assert helper.rebuild_command(tmp_path) == ["nixos-rebuild", "switch", "--flake", str(tmp_path)]
    with pytest.raises(ValueError):
        helper.rebuild_command(tmp_path, "x;y")


def test_check_config_dir(tmp_path):
    uid = os.getuid()
    assert helper.check_config_dir(str(tmp_path), uid) == tmp_path.resolve()
    with pytest.raises(ValueError):
        helper.check_config_dir("relative/path", uid)
    open_dir = tmp_path / "open"
    open_dir.mkdir()
    open_dir.chmod(0o777)
    with pytest.raises(ValueError):
        helper.check_config_dir(str(open_dir), uid)
    with pytest.raises(ValueError):
        helper.check_config_dir(str(DATA / "appstream.xml"), uid)  # a file, not a folder


def test_helper_apply_writes_unfree_and_restores(tmp_path):
    managed = tmp_path / "nix-packages-gui.nix"
    assert helper.apply(["steam"], managed_file=managed, rebuild=["true"], unfree=["steam"]) == 0
    assert parse_config(managed.read_text()).unfree == ["steam"]
    assert helper.apply(["steam"], managed_file=managed, rebuild=["true"], unfree=["bad name"]) == 2
    before = managed.read_text()
    assert helper.apply(["steam", "x"], managed_file=managed, rebuild=["false"], allow_all_unfree=True) != 0
    assert managed.read_text() == before


def test_helper_main_rejects_bad_arguments(monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    assert helper.main(["apply", "--flake-host", "a b", "--", "vlc"]) == 2
    assert helper.main(["apply", "--config-dir", "relative", "--", "vlc"]) == 2
    assert helper.main(["gc", "--older-than", "0"]) == 2
    assert helper.main(["rollback", "0"]) == 2
    assert helper.main(["frobnicate"]) == 2


def test_helper_rollback_needs_existing_generation(tmp_path):
    assert helper.rollback(5, profile=tmp_path / "system") == 2


# -- Home Manager -------------------------------------------------------------------


def test_home_manager_apply_and_restore(tmp_path):
    home = HomeManagerBackend(tmp_path)
    lines = []
    assert home.apply(ManagedConfig(packages=["ripgrep"]), lines.append, switch=["true"]) == 0
    assert "home.packages" in home.managed_file.read_text()
    assert [i.attr for i in home.list_installed()] == ["ripgrep"]
    assert home.apply(ManagedConfig(packages=["ripgrep", "broken"]), lines.append, switch=["false"]) != 0
    assert home.read_config().packages == ["ripgrep"]
    assert not home.is_imported()
    (tmp_path / "home.nix").write_text("{ imports = [ ./nix-packages-gui.nix ]; }")
    assert home.is_imported()


def test_home_manager_new_file_removed_on_failure(tmp_path):
    home = HomeManagerBackend(tmp_path)
    assert home.apply(ManagedConfig(packages=["x"]), switch=["false"]) != 0
    assert not home.managed_file.exists()


def test_git_track_only_for_flakes_in_git(tmp_path):
    assert backends.git_track(tmp_path, "f.nix") is None
    (tmp_path / "flake.nix").write_text("{}")
    (tmp_path / ".git").mkdir()
    assert backends.git_track(tmp_path, "f.nix", ["runuser", "-u", "me", "--"])[:4] == ["runuser", "-u", "me", "--"]


# -- rollback and history -------------------------------------------------------------

HISTORY = (
    "Version \x1b[1m7\x1b[0m (2026-12-18):\n"
    "  nix: ∅ -> 2.34.6\n\n"
    "Version \x1b[1m8\x1b[0m (2026-12-18) <- 7:\n"
    "  flake:nixpkgs#legacyPackages.x86_64-linux.cowsay: ∅ -> 3.8.4, 3.8.4-man\n\n"
    "Version \x1b[32;1m10\x1b[0m (2026-12-18) <- 9:\n"
    "  flake:nixpkgs#legacyPackages.x86_64-linux.cowsay: 3.8.4, 3.8.4-man -> ∅\n"
    "  flake:nixpkgs#legacyPackages.x86_64-linux.hello: 2.10 -> 2.12\n"
)


def test_parse_profile_history():
    changes = history.parse_profile_history(HISTORY)
    assert changes[7] == ["Added nix 2.34.6"]
    assert changes[8] == ["Added cowsay 3.8.4"]
    assert changes[10] == ["Removed cowsay", "Updated hello from 2.10 to 2.12"]


def test_list_links_and_current(tmp_path):
    for n in (1, 2, 3):
        (tmp_path / f"system-{n}-link").symlink_to(f"/nix/store/{'a' * 32}-nixos-system-{n}")
    (tmp_path / "system").symlink_to("system-2-link")
    (tmp_path / "unrelated-1-link").symlink_to("/x")
    gens = history.list_links(tmp_path / "system")
    assert [g.number for g in gens] == [3, 2, 1]
    assert [g.current for g in gens] == [False, True, False]


def test_parse_home_generations():
    text = (f"2026-12-18 10:00 : id 5 -> /nix/store/{'b' * 32}-home-manager-generation (current)\n"
            f"2026-12-01 09:30 : id 4 -> /nix/store/{'c' * 32}-home-manager-generation\n")
    gens = history.parse_home_generations(text)
    assert [(g.number, g.current) for g in gens] == [(5, True), (4, False)]
    with pytest.raises(ValueError):
        history.activate_home_generation("/tmp/evil")


def test_profile_rollback_command():
    assert ProfileBackend()._base()[:1] == ["nix"]
    assert ProfileBackend().rollback_command(8)[-4:] == ["profile", "rollback", "--to", "8"]


# -- storage -------------------------------------------------------------------------


def test_parse_freed_and_format():
    out = "deleting '/nix/store/x'\n12 store paths deleted, 345.67 MiB freed\n3 store paths deleted, 1.5 GiB freed\n"
    assert history.parse_freed(out) == int(345.67 * 2**20) + int(1.5 * 2**30)
    assert history.format_size(1_500_000_000) == "1.5 GB"
    assert history.format_size(512) == "512 bytes"
    assert history.collect_garbage_command(30) == ["nix-collect-garbage", "--delete-older-than", "30d"]
    assert history.storage("/").total > 0


# -- try before install and channels ---------------------------------------------------


def test_try_build_collects_out_paths(tmp_path):
    out = f"/nix/store/{'d' * 32}-hello-2.12"
    nix = fake_tool(tmp_path, "nix", f'echo "{out}"\n')
    code, paths = ProfileBackend(nix=nix).try_build("hello", flake="github:NixOS/nixpkgs/nixos-unstable")
    assert code == 0 and paths == [out]
    args = (tmp_path / "nix.args").read_text()
    assert "build --no-link --print-out-paths github:NixOS/nixpkgs/nixos-unstable#hello" in args


def test_install_from_another_channel_and_bad_flakes():
    argv, _env = ProfileBackend().install_command("hello", flake="github:NixOS/nixpkgs/nixos-26.11")
    assert argv[-1] == "github:NixOS/nixpkgs/nixos-26.11#hello"
    for bad in ("--impure", "a b", "x#y"):
        with pytest.raises(ValueError):
            ProfileBackend().install_command("hello", flake=bad)


def test_terminal_and_programs(tmp_path):
    out = tmp_path / "out"
    (out / "bin").mkdir(parents=True)
    prog = out / "bin" / "hello"
    prog.write_text("#!/bin/sh\n")
    prog.chmod(0o755)
    assert trying.program_in([str(out)], "hello") == str(prog)
    assert trying.program_in([str(out)], "../hello") is None
    terminal = trying.find_terminal(lambda name: "/bin/konsole" if name == "konsole" else None)
    assert terminal == ["/bin/konsole", "-e"]
    argv = trying.terminal_command(terminal, [str(out)], "Hello; rm -rf ~")
    # the name and path are passed as arguments, never pasted into the script
    assert argv[-2:] == [str(out / "bin"), "Hello; rm -rf ~"]
    assert trying.find_terminal(lambda name: None) is None


def test_latest_stable_channel():
    def t(y, m):
        return time.strptime(f"{y}-{m:02d}-15", "%Y-%m-%d")
    assert latest_stable_channel(t(2026, 12)) == "nixos-26.11"
    assert latest_stable_channel(t(2026, 7)) == "nixos-26.05"
    assert latest_stable_channel(t(2027, 3)) == "nixos-26.11"


# -- ratings and reviews -------------------------------------------------------------------


def test_ratings_and_reviews():
    data = {"org.gimp.GIMP": {"star0": 0, "star1": 1, "star2": 0, "star3": 0, "star4": 0, "star5": 3, "total": 4}}
    [(key, stars, total)] = list(odrs.parse_ratings(data))
    rating = odrs.Rating(stars, total)
    assert key == "org.gimp.GIMP" and rating.average == 4.0
    reviews = odrs.parse_reviews([
        {"summary": "Great", "description": "Works", "rating": 80, "user_display": "", "date_created": 1.0},
        {"summary": "Spam", "reported": 3},
    ])
    assert len(reviews) == 1 and reviews[0].stars == 4 and reviews[0].author == "Anonymous"
    assert odrs.candidate_keys("org.mozilla.firefox", "firefox") == [
        "org.mozilla.firefox", "org.mozilla.firefox.desktop", "firefox", "firefox.desktop"]


def test_user_hash_is_stable_and_random(tmp_path):
    first = odrs.user_hash(tmp_path)
    assert len(first) == 40 and first == odrs.user_hash(tmp_path)
    assert stat.S_IMODE((tmp_path / "odrs-id").stat().st_mode) == 0o600


def test_catalog_ratings_and_flathub_apps(tmp_path):
    from test_appstream import load
    from test_catalog import make_catalog

    cat = make_catalog(tmp_path)
    cat.set_apps(load())
    cat.set_ratings([("firefox.desktop", [1, 0, 0, 0, 9], 10), ("org.mozilla.firefox", [0, 0, 0, 1, 0], 1),
                     ("steam.desktop", [0, 0, 0, 0, 5], 5)])
    ff = cat.get("firefox")
    rating = cat.rating(ff)
    assert rating.total == 10 and rating.average == pytest.approx(4.6)
    assert cat.rating(cat.get("steam")) is None  # not a matched desktop app
    # A Flathub app that nixpkgs doesn't have is searchable and installable as a Flatpak.
    sketch = cat.get("flathub:com.example.Sketchpad")
    assert sketch.is_flatpak and sketch.unfree and sketch.version == "2.4.1"
    assert sketch.display_name == "Sketchpad" and sketch.developer == "Example Ltd"
    assert "Infinite canvas" in sketch.about
    assert [p.attr for p in cat.search("sketch")] == ["flathub:com.example.Sketchpad"]
    assert cat.search("sketch", flathub=False) == []
    assert [p.attr for p in cat.in_category("graphics")] == ["flathub:com.example.Sketchpad"]
    assert cat.in_category("graphics", flathub=False) == []
    # Matched apps don't appear twice.
    assert [p.attr for p in cat.search("firefox")][0] == "firefox"
    assert cat.get("flathub:org.mozilla.firefox") is None


# -- Flatpak -------------------------------------------------------------------------


def test_flatpak_install_list_and_updates(tmp_path):
    script = (
        'case "$1" in\n'
        '  list) printf "org.example.App\\t1.0\\tuser\\ncom.Bad id\\t1\\tuser\\n" ;;\n'
        '  remote-ls) printf "org.example.App\\t1.1\\n" ;;\n'
        '  install) printf "Installing 1/1\\r 50%%\\r100%%\\nDone\\n" ;;\n'
        "esac\n"
    )
    flatpak = FlatpakBackend(fake_tool(tmp_path, "flatpak", script))
    [item] = flatpak.list_installed()
    assert (item.attr, item.version, item.name) == ("flathub:org.example.App", "1.0", "org.example.App@user")
    assert flatpak.updates() == {"flathub:org.example.App": "1.1"}
    progress, lines = [], []
    assert flatpak.install("flathub:org.example.App", lines.append, lambda f, t: progress.append(f)) == 0
    assert progress == [0.5, 1.0]
    assert "Done" in lines
    args = (tmp_path / "flatpak.args").read_text().splitlines()
    assert args[-2].startswith("remote-add --user --if-not-exists flathub https://dl.flathub.org/")
    assert args[-1] == "install --user --noninteractive -y flathub org.example.App"
    flatpak.remove(item.name)
    assert (tmp_path / "flatpak.args").read_text().splitlines()[-1] == "uninstall --user --noninteractive -y org.example.App"


def test_flatpak_rejects_bad_ids():
    for bad in ("flathub:--system", "flathub:foo", "flathub:a.b.c;d"):
        with pytest.raises(ValueError):
            app_id_of(bad)


# -- update checks -------------------------------------------------------------------------


class Pkg:
    def __init__(self, version, name="X"):
        self.version, self.display_name = version, name


def test_find_updates():
    items = [
        InstalledPackage("hello", "hello", [f"/nix/store/{'e' * 32}-hello-2.10"], "profile"),
        InstalledPackage("unstable", "unstable", [f"/nix/store/{'e' * 32}-unstable-1.0"], "profile",
                         origin="github:NixOS/nixpkgs/nixos-unstable"),
        InstalledPackage("viaflake", "viaflake", [f"/nix/store/{'e' * 32}-viaflake-1.0"], "profile",
                         origin="flake:nixpkgs"),
        InstalledPackage("app@user", "flathub:org.example.App", [], "flatpak", known_version="1.0"),
    ]
    catalog = {"hello": Pkg("2.12"), "unstable": Pkg("9.0"), "viaflake": Pkg("2.0")}
    found = updates.find_updates(items, catalog.get, "nixpkgs", {"flathub:org.example.App": "1.1"})
    assert found == {("profile", "hello"): "2.12", ("profile", "viaflake"): "2.0",
                     ("flatpak", "flathub:org.example.App"): "1.1"}
    title, body = updates.summary(found, {"hello": "Hello"})
    assert title == "3 updates available" and body.startswith("Hello, ")


def test_timer_units(tmp_path):
    calls = []
    updates.enable_timer(tmp_path, exe="/run/current-system/sw/bin/nix-packages-gui", systemctl=lambda *a: calls.append(a))
    service = (tmp_path / "nix-packages-gui-updates.service").read_text()
    assert "ExecStart=/run/current-system/sw/bin/nix-packages-gui --check-updates" in service
    assert "OnCalendar=daily" in (tmp_path / "nix-packages-gui-updates.timer").read_text()
    assert updates.timer_enabled(tmp_path)
    assert ("enable", "--now", "nix-packages-gui-updates.timer") in calls
    updates.disable_timer(tmp_path, systemctl=lambda *a: calls.append(a))
    assert not updates.timer_enabled(tmp_path)


def test_percent_progress_from_other_tools(tmp_path):
    tool = fake_tool(tmp_path, "tool", 'printf "a\\r 10%%\\r 10%%\\r 90%%\\nb\\n"\n')
    progress, lines = [], []
    assert run_command([tool], lines.append, on_progress=lambda f, t: progress.append(f), percent_progress=True) == 0
    assert progress == [0.1, 0.9]
    assert lines[1:] == ["a", "b"]


def test_settings_keep_types(tmp_path):
    from nix_packages_gui.settings import Settings

    path = tmp_path / "s.json"
    path.write_text(json.dumps({"show_flathub": False, "flake_host": 3, "system_config_dir": "/x"}))
    s = Settings.load(path)
    assert s.show_flathub is False and s.flake_host == "" and s.system_config_dir == "/x"
