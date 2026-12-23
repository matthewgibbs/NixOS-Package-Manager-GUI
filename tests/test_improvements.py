"""Tests for additional config, the configured package list, previews, cancelling and honest updates."""

import os
import subprocess
import sys
import threading
import time

import pytest

from nix_packages_gui import backends, helper, inventory, odrs, options, preview, updates
from nix_packages_gui.backends import (
    CancelToken,
    ExtraConfig,
    HomeManagerBackend,
    InstalledPackage,
    ManagedConfig,
    ProfileBackend,
    SystemBackend,
    cancellable,
    parse_config,
    render_config,
    run_command,
)
from nix_packages_gui.catalog import Catalog, Package
from nix_packages_gui.flatpak import parse_size

HASH = "a" * 32


def boolean(default="false", description="Whether to enable it.", **extra):
    return {"type": "boolean", "default": {"_type": "literalExpression", "text": default},
            "description": description, **extra}


def package(name):
    return {"type": "package", "default": {"_type": "literalExpression", "text": f"pkgs.{name}"}}


OPTIONS = {
    "programs.steam.enable": boolean(description="Whether to enable steam."),
    "programs.steam.package": package("steam"),
    "programs.steam.remotePlay.openFirewall": boolean(description="Open ports for {option}`Remote Play`.\n\nMore."),
    "programs.steam.extest.enable": boolean(),
    "programs.steam.args": {"type": "string"},
    "programs.steam.derived": boolean(default="config.services.x.enable"),
    "programs.steam.fixed": boolean(readOnly=True),
    "programs.virt-manager.enable": boolean(),
    "programs.virt-manager.package": package("virt-manager"),
    "virtualisation.libvirtd.enable": boolean(),
    "virtualisation.docker.enable": boolean(),
    "virtualisation.docker.enableOnBoot": boolean(default="true"),
    "services.steam.enable": boolean(),
    "services.<name>.enable": boolean(),
    "users.users.<name>.isNormalUser": boolean(),
}


def make_catalog(tmp_path, packages):
    catalog = Catalog(tmp_path / "catalog.sqlite")
    catalog.build(packages, channel="nixos-test")
    catalog.set_options(*options.select(OPTIONS.items()))
    return catalog


# -- additional config ---------------------------------------------------------------


def test_additional_config_for_steam(tmp_path):
    catalog = make_catalog(tmp_path, [Package("steam", "steam", "1"), Package("hello", "hello", "1")])
    found = catalog.additional_config(catalog.get("steam"))
    assert found.module.path == "programs.steam"  # not services.steam
    assert found.provides_package
    assert [o.path for o in found.required] == ["programs.steam.enable"]
    # the firewall first, and nothing we can't switch: strings, read-only and computed defaults
    assert [o.path for o in found.settings] == ["programs.steam.remotePlay.openFirewall", "programs.steam.extest.enable"]
    assert found.settings[0].description == "Open ports for Remote Play."
    assert catalog.additional_config(catalog.get("hello")) is None


def test_additional_config_specials(tmp_path):
    catalog = make_catalog(tmp_path, [Package("virt-manager", "virt-manager", "1"), Package("docker", "docker", "1")])
    virt = catalog.additional_config(catalog.get("virt-manager"))
    assert [o.path for o in virt.required] == ["programs.virt-manager.enable", "virtualisation.libvirtd.enable"]
    docker = catalog.additional_config(catalog.get("docker"))
    assert docker.group == "docker" and not docker.group_default and not docker.provides_package
    assert docker.settings[0].default is True


def test_setting_title():
    module = options.Module("programs.steam")
    assert options.setting_title(module, "programs.steam.remotePlay.openFirewall") == "Remote play: open firewall"
    assert options.setting_title(module, "programs.steam.extest.enable") == "Extest"


def test_config_roundtrip_with_shared_options():
    config = ManagedConfig(packages=["docker", "vlc"], unfree=["steam"])
    config.set_extra("steam", {"programs.steam.enable": True, "programs.steam.extest.enable": False}, [])
    config.set_extra("docker", {"virtualisation.docker.enable": True}, ["matthew:docker"])
    config.set_extra("virt-manager", {"virtualisation.libvirtd.enable": True}, ["matthew:libvirtd"])
    config.set_extra("gnome-boxes", {"virtualisation.libvirtd.enable": True}, [])
    text = render_config(config)
    # an option or user set twice would be an error in Nix
    assert text.count("virtualisation.libvirtd.enable") == 1
    assert text.count('users.users."matthew".extraGroups') == 1
    assert parse_config(text) == config
    assert sorted(parse_config(text).attrs) == ["docker", "gnome-boxes", "steam", "virt-manager", "vlc"]
    config.drop("virt-manager")
    text = render_config(config)
    assert "virtualisation.libvirtd.enable = true; # for gnome-boxes" in text and '"libvirtd"' not in text


@pytest.mark.parametrize("path", [
    "environment.etc", "security.sudo.wheelNeedsPassword", "programs", "programs.x; evil", 'programs."x".enable',
    "programs.steam.enable = true; security", "users.users.root", "services.x.enable\n",
])
def test_only_known_options_are_written(path):
    config = ManagedConfig(options={"steam": {path: True}})
    with pytest.raises(ValueError):
        render_config(config)
    with pytest.raises(ValueError):
        helper.parse_extra([f"steam:{path}=true"], [])


@pytest.mark.parametrize("member", ["matthew:wheel", "matthew:root", 'x"y:docker', ":docker", "matthew"])
def test_only_known_groups_are_written(member):
    with pytest.raises(ValueError):
        render_config(ManagedConfig(groups={"docker": [member]}))
    with pytest.raises(ValueError):
        helper.parse_extra([], [f"docker:{member}"])


def test_home_manager_refuses_nixos_options(tmp_path):
    with pytest.raises(ValueError):
        HomeManagerBackend(tmp_path).apply(ManagedConfig(options={"steam": {"programs.steam.enable": True}}), switch=["true"])


def test_apply_command_decodes_to_the_same_config(monkeypatch, tmp_path):
    monkeypatch.setattr(backends, "find_helper", lambda: "/h")
    config = ManagedConfig(packages=["docker"])
    config.set_extra("docker", {"virtualisation.docker.enable": True, "virtualisation.docker.enableOnBoot": False},
                     ["matthew:docker"])
    argv = SystemBackend().apply_command(config)
    args = helper._parser().parse_args(argv[2:])
    parsed = helper.parse_extra(args.option, args.group)
    assert parsed == (config.options, config.groups)
    managed = tmp_path / "nix-packages-gui.nix"
    assert helper.apply(args.attrs, managed_file=managed, rebuild=["true"], options=parsed[0], groups=parsed[1]) == 0
    assert parse_config(managed.read_text()) == config


def test_people_can_only_add_themselves_to_groups(tmp_path):
    import pwd

    me = pwd.getpwuid(os.getuid()).pw_name
    managed = tmp_path / "nix-packages-gui.nix"
    helper.check_members({"docker": [f"{me}:docker"]}, managed, os.getuid())
    with pytest.raises(ValueError):
        helper.check_members({"docker": ["someone:docker"]}, managed, os.getuid())
    managed.write_text(render_config(ManagedConfig(groups={"docker": ["someone:docker"]})))
    helper.check_members({"docker": ["someone:docker"]}, managed, os.getuid())  # already there, so it may stay


def test_system_install_with_extra(tmp_path):
    system = SystemBackend(config_dir=tmp_path)
    system.managed_file.write_text(render_config(ManagedConfig(packages=["steam", "vlc"])))
    applied = []
    system.apply = lambda config, *_: applied.append(config) or 0
    system.install("steam", extra=ExtraConfig({"programs.steam.enable": True}, [], provides_package=True))
    assert applied[-1].packages == ["vlc"]  # the option installs it, so it isn't listed as well
    assert applied[-1].attrs == ["vlc", "steam"]
    system.managed_file.write_text(render_config(applied[-1]))
    system.install("steam", extra=ExtraConfig())  # taking the config away keeps the package
    assert sorted(applied[-1].packages) == ["steam", "vlc"] and not applied[-1].options
    system.remove("steam")
    assert applied[-1].attrs == ["vlc"]


# -- everything that is installed ------------------------------------------------------


@pytest.mark.parametrize("name, expected", [
    ("firefox-130.0", ("firefox", "130.0")),
    ("cowsay-3.8.4-man", ("cowsay", "3.8.4")),
    ("gnome-tweaks-46.1", ("gnome-tweaks", "46.1")),
    ("foo-0-unstable-2025-01-02", ("foo", "0-unstable-2025-01-02")),
    ("etc", ("etc", "")),
])
def test_split_store_path(name, expected):
    assert inventory.split_store_path(f"/nix/store/{HASH}-{name}") == expected


def test_configured_packages(tmp_path):
    catalog = make_catalog(tmp_path, [
        Package("firefox", "firefox", "130.0"), Package("firefox-esr", "firefox", "115"), Package("vlc", "vlc", "3.0")])
    paths = [f"/nix/store/{HASH}-{n}" for n in ("firefox-130.0", "firefox-130.0-man", "vlc-3.0", "system-units", "glue-1.0")]
    found = inventory.configured_packages(paths, catalog.attr_for, managed=["vlc"])
    assert [(i.attr, i.version, i.source, len(i.store_paths)) for i in found] == [("firefox", "130.0", "config", 2)]
    assert catalog.attr_for("firefox", "115") == "firefox-esr"
    # they update with the system, so they get no badge of their own
    found[0].known_version = "1.0"
    assert updates.find_updates(found, catalog.get) == {}


# -- preview ---------------------------------------------------------------------------

DRY_RUN = f"""$ nix build --dry-run
this derivation will be built:
  /nix/store/{HASH}-foo-2.0.drv
these 2 paths will be fetched (1.50 MiB download, 4.00 MiB unpacked):
  /nix/store/{HASH}-firefox-131.0
  /nix/store/{HASH}-new-thing-1.0
"""


def test_parse_dry_run():
    result = preview.parse_dry_run(DRY_RUN)
    assert (result.download, result.unpacked) == (int(1.5 * 2**20), 4 * 2**20)
    assert len(result.fetched) == 2 and len(result.built) == 1
    assert result.text == ("Downloads 1.6 MB and uses 4.2 MB of disk space. "
                           "Builds 1 item on this computer, which can take a while.")
    assert "Nothing to download" in preview.parse_dry_run("").text


def test_version_changes():
    current = [f"/nix/store/{HASH}-{n}" for n in ("firefox-130.0", "foo-1.0", "same-1.0")]
    new = [f"/nix/store/{HASH}-{n}" for n in ("firefox-131.0", "foo-2.0.drv", "same-1.0", "new-1.0")]
    assert preview.version_changes(new, current) == ["firefox 130.0 → 131.0", "foo 1.0 → 2.0"]


def test_preview_commands(tmp_path):
    argv, env = preview.packages_command(ProfileBackend(), [("steam", None), ("vlc", "github:NixOS/nixpkgs/x")], True)
    assert argv[-3:] == ["nixpkgs#steam", "github:NixOS/nixpkgs/x#vlc", "--impure"]
    assert "--dry-run" in argv and env == {"NIXPKGS_ALLOW_UNFREE": "1"}
    assert preview.system_update_command(tmp_path, "", "nixos-unstable")[0] == "nix-build"
    (tmp_path / "flake.nix").write_text("{}")
    argv = preview.system_update_command(tmp_path, "laptop", "nixos-unstable")
    assert "--no-write-lock-file" in argv and "--dry-run" in argv
    with pytest.raises(preview.PreviewFailed):
        preview.system_update_command(tmp_path, 'x".y', "nixos-unstable")


def test_flatpak_sizes():
    info = "        ID: org.x.Y\n  Download: 85.2\u00a0MB\n Installed: 1.1\u00a0GB\n"
    assert parse_size(info, "Download") == 85_200_000
    assert parse_size(info, "Installed") == 1_100_000_000
    assert parse_size("", "Download") == 0


# -- updates that can't happen yet -------------------------------------------------------


def test_upgrade_allows_unfree_when_needed():
    argv, env = ProfileBackend().upgrade_command("steam", allow_unfree=True)
    assert argv[-4:] == ["profile", "upgrade", "steam", "--impure"] and env == {"NIXPKGS_ALLOW_UNFREE": "1"}
    argv, env = ProfileBackend().upgrade_command()
    assert argv[-1] == "--all" and env == {}


def test_updates_that_change_nothing_are_held(tmp_path):
    path = tmp_path / "held.json"

    def item(attr, version):
        return InstalledPackage(attr, attr, [], "profile", known_version=version)

    offered = {"vlc": Package("vlc", "vlc", "3.1"), "mpv": Package("mpv", "mpv", "0.40")}
    before = [item("vlc", "3.0"), item("mpv", "0.39")]
    assert len(updates.find_updates(before, offered.get)) == 2
    after = [item("vlc", "3.0"), item("mpv", "0.40")]
    tried = {"vlc": ("3.0", "3.1"), "mpv": ("0.39", "0.40")}
    assert updates.hold(tried, after, path) == ["vlc"]
    assert updates.find_updates(after, offered.get, held=updates.load_held(path)) == {}
    offered["vlc"] = Package("vlc", "vlc", "3.2")  # something newer is worth another try
    assert updates.find_updates(after, offered.get, held=updates.load_held(path)) == {("profile", "vlc"): "3.2"}
    updates.release_all(path)
    assert updates.load_held(path) == {}


def test_unchanged_message():
    assert updates.unchanged_message(["VLC"], 1, True).startswith("VLC hasn’t changed: your system’s nixpkgs is older")
    assert updates.unchanged_message(["a", "b"], 3, True).startswith("2 of 3 packages")


# -- cancelling --------------------------------------------------------------------------


def test_cancel_stops_a_command_and_its_children():
    token = CancelToken()
    threading.Timer(0.3, token.cancel).start()
    start = time.time()
    with cancellable(token):
        assert run_command(["bash", "-c", "sleep 30; true"]) != 0
        assert run_command(["true"]) == 130  # nothing else starts afterwards
    assert time.time() - start < 5


def run_helper(code):
    return subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                            env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)})


HELPER = """
import sys, threading
from pathlib import Path
from nix_packages_gui import helper
threading.Thread(target=helper._watch_stdin, daemon=True).start()
sys.exit(helper.apply(["vlc"], managed_file=Path({path!r}), rebuild={rebuild!r}))
"""


def wait_for(proc, text):
    for line in proc.stdout:
        if text in line:
            return


def test_helper_cancel_restores_the_file(tmp_path):
    managed = tmp_path / "nix-packages-gui.nix"
    proc = run_helper(HELPER.format(path=str(managed), rebuild=["sleep", "30"]))
    wait_for(proc, "$ sleep")
    out, _ = proc.communicate("cancel\n", timeout=10)
    assert proc.returncode != 0 and "was cancelled" in out
    assert not managed.exists()


def test_helper_does_not_cancel_while_switching(tmp_path):
    managed = tmp_path / "nix-packages-gui.nix"
    # stands in for nixos-rebuild running .../bin/switch-to-configuration switch
    script = "echo started; sleep 1.5; true switch-to-configuration"
    proc = run_helper(HELPER.format(path=str(managed), rebuild=["bash", "-c", script]))
    wait_for(proc, "started")
    out, _ = proc.communicate("cancel\n", timeout=10)
    assert proc.returncode == 0 and "too late" in out
    assert managed.exists()


def test_helper_finishes_when_the_app_closes(tmp_path):
    managed = tmp_path / "nix-packages-gui.nix"
    proc = run_helper(HELPER.format(path=str(managed), rebuild=["sleep", "0.5"]))
    proc.communicate(timeout=10)  # closes its standard input
    assert proc.returncode == 0 and managed.exists()


def test_failed_flake_update_restores_the_lock_file(tmp_path, monkeypatch):
    (tmp_path / "flake.nix").write_text("{}")
    lock = tmp_path / "flake.lock"
    lock.write_text("old")

    def run(argv):
        if argv[0] == "nix":
            lock.write_text("new")
            return 0
        return 1

    monkeypatch.setattr(helper, "_run", run)
    assert helper.upgrade(tmp_path) == 1
    assert lock.read_text() == "old"


# -- search and sorting ------------------------------------------------------------------


def test_search_finds_a_package_by_its_command(tmp_path):
    catalog = make_catalog(tmp_path, [
        Package("rgbds", "rgbds", "1"), Package("ripgrep", "ripgrep", "14", description="Fast grep", main_program="rg")])
    assert [p.attr for p in catalog.search("rg")] == ["ripgrep", "rgbds"]


def test_ratings_in_bulk_and_score(tmp_path):
    packages = [Package(a, a, "1") for a in ("few", "many", "none")]
    catalog = make_catalog(tmp_path, packages)
    catalog.set_ratings([("few.desktop", [0, 0, 0, 0, 3], 3), ("many", [0, 0, 0, 200, 800], 1000), ("none", [0, 0, 0, 0, 1], 1)])
    for pkg in packages:
        pkg.app_id = pkg.attr
    ratings = catalog.ratings(packages)
    assert set(ratings) == {"few", "many"}  # one rating says too little
    assert ratings["few"].average > ratings["many"].average
    assert ratings["many"].score > ratings["few"].score
    assert odrs.Rating([0] * 5, 0).score == 3.5


def test_overlapping_refreshes_use_their_own_files(tmp_path):
    other = tmp_path / "catalog.999999.tmp"
    other.write_text("another process is writing this")
    stale = tmp_path / "catalog.888888.tmp"
    stale.write_text("left by a crash")
    os.utime(stale, (0, 0))
    make_catalog(tmp_path, [Package("a", "a", "1")])
    assert other.exists() and not stale.exists()
    assert [p.name for p in tmp_path.glob("*.tmp")] == [other.name]
