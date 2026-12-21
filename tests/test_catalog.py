import io
import json
import time

import brotli

from nix_packages_gui.catalog import (
    Catalog,
    _BrotliStream,
    detect_channel,
    iter_packages_json,
    package_from_json,
)

SAMPLE = {
    "version": 2,
    "packages": {
        "firefox": {
            "pname": "firefox", "version": "130.0",
            "meta": {
                "description": "Web browser built from Firefox source tree",
                "homepage": "http://www.mozilla.com/en-US/firefox/",
                "license": {"spdxId": "MPL-2.0"},
                "mainProgram": "firefox",
                "maintainers": [{"name": "Jane", "github": "jane"}],
                "platforms": ["x86_64-linux", "aarch64-linux"],
                "position": "pkgs/applications/networking/browsers/firefox/wrapper.nix:12",
            },
        },
        "firefox-esr": {"pname": "firefox-esr", "version": "128.0", "meta": {"description": "Web browser, extended support release"}},
        "librewolf": {"pname": "librewolf", "version": "1", "meta": {"description": "Fork of Firefox focused on privacy"}},
        "python3Packages.firefox-helper": {"pname": "firefox-helper", "version": "1", "meta": {"description": "Helper"}},
        "steam": {
            "pname": "steam", "version": "1.0",
            "meta": {"description": "Digital distribution platform", "unfree": True,
                     "license": [{"fullName": "Unfree"}], "homepage": ["https://store.steampowered.com/", "x"]},
        },
        "oldthing": {"pname": "oldthing", "version": "0.1", "meta": {"broken": True, "insecure": True, "description": "100% old_stuff"}},
    },
}


def make_catalog(tmp_path):
    cat = Catalog(tmp_path / "c.sqlite")
    stream = io.BytesIO(json.dumps(SAMPLE).encode())
    cat.build(iter_packages_json(stream), channel="nixos-test")
    return cat


def test_detect_channel():
    assert detect_channel("25.11.20251201.abcdef (Xantusia)\n") == "nixos-25.11"
    assert detect_channel("26.05pre123456.abcdef (Yarara)") == "nixos-unstable"
    assert detect_channel("") == "nixpkgs-unstable"


def test_detect_channel_flake_unstable():
    # A flake build of unstable reports the next release with no "pre" marker.
    dec_2026 = time.strptime("2026-12-21", "%Y-%m-%d")
    assert detect_channel("27.05.20261215.23bf328 (Zebra)", dec_2026) == "nixos-unstable"
    assert detect_channel("26.11.20261215.278fc09 (Yarara)", dec_2026) == "nixos-26.11"
    assert detect_channel("26.05.20261101.048a61b (Yarara)", dec_2026) == "nixos-26.05"


def test_normalize_channel():
    from nix_packages_gui.catalog import normalize_channel

    assert normalize_channel(" unstable ") == "nixos-unstable"
    assert normalize_channel("26.11") == "nixos-26.11"
    assert normalize_channel("26.11-small") == "nixos-26.11-small"
    assert normalize_channel("nixpkgs-unstable") == "nixpkgs-unstable"
    assert normalize_channel("") == ""


def test_refresh_missing_channel_says_so(tmp_path, monkeypatch):
    import urllib.error
    import urllib.request

    import pytest

    from nix_packages_gui.catalog import ChannelNotFound

    def not_found(url, timeout=None):
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

    monkeypatch.setattr(urllib.request, "urlopen", not_found)
    with pytest.raises(ChannelNotFound, match="nixos-27.05"):
        Catalog(tmp_path / "c.sqlite").refresh("27.05")


def test_package_from_json_fields():
    pkg = package_from_json("steam", SAMPLE["packages"]["steam"])
    assert pkg.unfree
    assert pkg.license == "Unfree"
    assert pkg.homepage == "https://store.steampowered.com/"
    ff = package_from_json("firefox", SAMPLE["packages"]["firefox"])
    assert ff.maintainers == ["Jane"]
    assert ff.source_url.endswith("firefox/wrapper.nix#L12")
    assert ff.supports("x86_64-linux") and not ff.supports("riscv64-linux")


def test_build_and_get(tmp_path):
    cat = make_catalog(tmp_path)
    assert cat.is_ready()
    assert cat.count() == 6
    assert cat.info("channel") == "nixos-test"
    pkg = cat.get("firefox")
    assert pkg.license == "MPL-2.0"
    assert pkg.platforms == ["x86_64-linux", "aarch64-linux"]
    assert cat.get("nope") is None


def test_search_ranking(tmp_path):
    cat = make_catalog(tmp_path)
    attrs = [p.attr for p in cat.search("firefox")]
    # exact match first, then prefix, top-level before nested, description matches last
    assert attrs[0] == "firefox"
    assert attrs[1] == "firefox-esr"
    assert "python3Packages.firefox-helper" not in attrs
    assert attrs[-1] == "librewolf"


def test_search_all_words_and_case(tmp_path):
    cat = make_catalog(tmp_path)
    assert [p.attr for p in cat.search("WEB extended")] == ["firefox-esr"]
    assert cat.search("   ") == []


def test_search_escapes_like_wildcards(tmp_path):
    cat = make_catalog(tmp_path)
    assert [p.attr for p in cat.search("100%")] == ["oldthing"]
    assert [p.attr for p in cat.search("old_stuff")] == ["oldthing"]
    assert cat.search("%") == [] or all("%" in (p.description + p.attr) for p in cat.search("%"))


def test_not_ready_when_missing(tmp_path):
    assert not Catalog(tmp_path / "missing.sqlite").is_ready()


def test_brotli_stream_roundtrip():
    raw = json.dumps(SAMPLE).encode()
    stream = io.BufferedReader(_BrotliStream(io.BytesIO(brotli.compress(raw))), 1024)
    assert [p.attr for p in iter_packages_json(stream)] == list(SAMPLE["packages"])


def test_refresh_rejects_bad_channel(tmp_path):
    import pytest

    with pytest.raises(ValueError):
        Catalog(tmp_path / "c.sqlite").refresh("../../evil")


def test_display_name_prefers_short_attr():
    from nix_packages_gui.catalog import Package

    assert Package(attr="mpv", pname="mpv-with-scripts", version="1").display_name == "mpv"
    assert Package(attr="kdePackages.kate", pname="kate", version="1").display_name == "kate"
    assert Package(attr="firefox-esr", pname="firefox-esr", version="1").display_name == "firefox-esr"
    assert Package(attr="foo", pname="", version="1").display_name == "foo"


def test_about_rejoins_wrapped_lines():
    from nix_packages_gui.catalog import Package

    pkg = Package(attr="a", pname="a", version="1",
                  long_description="Line one\ncontinues here.\n\nFeatures:\n- fast\n- small\n")
    assert pkg.about == "Line one continues here.\n\nFeatures:\n- fast\n- small"


def test_libraries_hidden_unless_asked(tmp_path):
    from nix_packages_gui.catalog import is_library

    assert is_library("python3Packages.firefox-helper")
    assert is_library("rPackages.hellorust")
    assert not is_library("kdePackages.kate")
    assert not is_library("firefox")
    cat = make_catalog(tmp_path)
    assert "python3Packages.firefox-helper" not in [p.attr for p in cat.search("firefox")]
    assert "python3Packages.firefox-helper" in [p.attr for p in cat.search("firefox", include_libraries=True)]


def test_group_results_folds_look_alikes_behind_the_best_ranked():
    from nix_packages_gui.catalog import Package, group_results

    def p(attr, pname, desc, origin="nixpkgs"):
        return Package(attr=attr, pname=pname, version="1", description=desc, origin=origin)

    server = p("minecraft-server", "minecraft-server", "Minecraft Server")
    old1 = p("minecraftServers.vanilla-1-2", "minecraft-server", "Minecraft Server")
    font = p("minecraftia", "minecraftia", "Cool Minecraft font")
    old2 = p("minecraftServers.vanilla-1-3", "minecraft-server", "Minecraft Server")
    groups = group_results([server, old1, font, old2])
    assert [(g.attr, [o.attr for o in others]) for g, others in groups] == [
        ("minecraft-server", ["minecraftServers.vanilla-1-2", "minecraftServers.vanilla-1-3"]),
        ("minecraftia", []),
    ]
