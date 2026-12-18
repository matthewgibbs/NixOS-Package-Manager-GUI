import json

import pytest

from nix_packages_gui import backends, helper
from nix_packages_gui.backends import (
    InstalledPackage,
    ProfileBackend,
    SystemBackend,
    _nix_supports_profile_add,
    is_valid_attr,
    parse_module,
    render_module,
)


@pytest.mark.parametrize("attr", ["firefox", "python313Packages.requests", "kdePackages.kate", "_1password-gui", "gnome-tweaks"])
def test_valid_attrs(attr):
    assert is_valid_attr(attr)


@pytest.mark.parametrize("attr", ["", "foo bar", "a;b", "${x}", "a..b", ".a", "a.", '"x"', "x'", "--impure", "a/b"])
def test_invalid_attrs(attr):
    assert not is_valid_attr(attr)


def test_profile_list_v3():
    out = json.dumps({
        "version": 3,
        "elements": {
            "firefox": {
                "active": True,
                "attrPath": "legacyPackages.x86_64-linux.firefox",
                "storePaths": ["/nix/store/abc-firefox-130.0"],
            },
            "requests": {"attrPath": "legacyPackages.x86_64-linux.python3Packages.requests", "storePaths": []},
            "gone": {"active": False, "attrPath": "legacyPackages.x86_64-linux.gone"},
        },
    })
    items = ProfileBackend.parse_list(out)
    assert [(i.name, i.attr) for i in items] == [("firefox", "firefox"), ("requests", "python3Packages.requests")]
    assert items[0].version == "130.0"


def test_profile_list_v2_list_format():
    out = json.dumps({"version": 2, "elements": [{"attrPath": "packages.x86_64-linux.default", "storePaths": []}]})
    items = ProfileBackend.parse_list(out)
    assert items[0].name == "0" and items[0].attr == "default"


def test_profile_commands():
    be = ProfileBackend(flake="nixpkgs")
    be._add_verb = "add"
    argv, env = be.install_command("vlc")
    assert argv[-3:] == ["profile", "add", "nixpkgs#vlc"]
    assert env == {}
    argv, env = be.install_command("steam", allow_unfree=True)
    assert "--impure" in argv and env == {"NIXPKGS_ALLOW_UNFREE": "1"}
    with pytest.raises(ValueError):
        be.install_command("x; rm -rf /")
    assert be.remove_command("vlc")[-3:] == ["profile", "remove", "vlc"]


def test_nix_version_verb():
    assert _nix_supports_profile_add("nix (Nix) 2.34.6")
    assert not _nix_supports_profile_add("nix (Nix) 2.18.1")


def test_version_guess():
    item = InstalledPackage("x", "x", ["/nix/store/hash-gnome-tweaks-46.1"], "profile")
    assert item.version == "46.1"
    assert InstalledPackage("x", "x", ["/nix/store/hash-hello"], "profile").version == ""


def test_module_roundtrip():
    text = render_module(["vlc", "firefox", "python3Packages.requests", "vlc"])
    assert "environment.systemPackages = with pkgs; [" in text
    assert parse_module(text) == ["firefox", "python3Packages.requests", "vlc"]
    assert parse_module(render_module([])) == []
    with pytest.raises(ValueError):
        render_module(["a b"])


def test_system_backend_reads_and_detects_import(tmp_path):
    managed = tmp_path / "nix-packages-gui.nix"
    managed.write_text(render_module(["vlc"]))
    (tmp_path / "configuration.nix").write_text("{ ... }: { imports = [ ./hardware.nix ]; }")
    be = SystemBackend(managed_file=managed)
    assert [i.attr for i in be.list_installed()] == ["vlc"]
    assert not be.is_imported()
    (tmp_path / "configuration.nix").write_text("{ ... }: { imports = [ ./nix-packages-gui.nix ]; }")
    assert be.is_imported()


def test_system_apply_command(monkeypatch):
    monkeypatch.setattr(backends, "find_helper", lambda: "/nix/store/x/bin/nix-packages-gui-helper")
    assert SystemBackend().apply_command(["vlc", "firefox"]) == ["pkexec", "/nix/store/x/bin/nix-packages-gui-helper", "apply", "--", "firefox", "vlc"]


def test_helper_apply_success_and_rollback(tmp_path):
    managed = tmp_path / "nix-packages-gui.nix"
    assert helper.apply(["vlc"], managed_file=managed, rebuild=["true"]) == 0
    assert parse_module(managed.read_text()) == ["vlc"]
    # a failed rebuild restores the previous list
    assert helper.apply(["vlc", "broken-thing"], managed_file=managed, rebuild=["false"]) != 0
    assert parse_module(managed.read_text()) == ["vlc"]


def test_helper_apply_rollback_removes_new_file(tmp_path):
    managed = tmp_path / "nix-packages-gui.nix"
    assert helper.apply(["vlc"], managed_file=managed, rebuild=["false"]) != 0
    assert not managed.exists()


def test_helper_rejects_bad_attrs(tmp_path):
    managed = tmp_path / "nix-packages-gui.nix"
    assert helper.apply(["ok", "bad;thing"], managed_file=managed, rebuild=["true"]) == 2
    assert not managed.exists()


def test_remove_rejects_option_like_names():
    with pytest.raises(ValueError):
        ProfileBackend().remove_command("--all")


def test_helper_refuses_symlinked_managed_file(tmp_path):
    target = tmp_path / "secret"
    target.write_text("do not leak")
    managed = tmp_path / "nix-packages-gui.nix"
    managed.symlink_to(target)
    assert helper.apply(["vlc"], managed_file=managed, rebuild=["true"]) == 2
    assert target.read_text() == "do not leak"
    assert managed.is_symlink()


def test_helper_write_ignores_planted_tmp_symlink(tmp_path):
    managed = tmp_path / "nix-packages-gui.nix"
    victim = tmp_path / "victim"
    victim.write_text("original")
    (tmp_path / "nix-packages-gui.nix.tmp").symlink_to(victim)
    assert helper.apply(["vlc"], managed_file=managed, rebuild=["true"]) == 0
    assert victim.read_text() == "original"
    assert parse_module(managed.read_text()) == ["vlc"]
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".nix-packages-gui.nix.")]
