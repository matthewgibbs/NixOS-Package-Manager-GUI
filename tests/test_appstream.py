import io
from pathlib import Path

from nix_packages_gui.appstream import _Candidate, iter_apps, match_apps, normalize_url

DATA = Path(__file__).parent / "data"


def load():
    return list(iter_apps(io.BytesIO((DATA / "appstream.xml").read_bytes())))


def test_parse_components():
    apps = {a.app_id: a for a in load()}
    assert set(apps) == {"org.mozilla.firefox", "com.visualstudio.code", "org.gnome.Calculator", "org.gnome.Weather",
                         "com.example.Sketchpad"}
    ff = apps["org.mozilla.firefox"]
    assert ff.name == "Firefox"  # untranslated name, not the German one
    assert ff.summary == "Fast, Private & Safe Web Browser"
    assert ff.categories == ["internet"]
    # default screenshot first, the ~752px thumbnail chosen
    assert ff.screenshots == ["https://dl.flathub.org/media/ff/1-752.png", "https://dl.flathub.org/media/ff/2.png"]
    # cached icon -> Flathub media URL; remote icon used as is
    assert ff.icon_url == "https://dl.flathub.org/media/icons/128x128/org.mozilla.firefox.png"
    assert apps["com.visualstudio.code"].icon_url == "https://example.org/code.png"
    assert apps["org.gnome.Weather"].icon_url == ""
    sketch = apps["com.example.Sketchpad"]
    assert sketch.description == "Sketch ideas quickly.\n\n• Infinite canvas\n• Pressure support"
    assert sketch.developer == "Example Ltd"
    assert sketch.version == "2.4.1"
    assert sketch.proprietary and not ff.proprietary


def test_normalize_url():
    assert normalize_url("https://www.Mozilla.org/firefox/") == normalize_url("http://mozilla.org/firefox")


def test_match_by_name_and_unique_homepage():
    pkgs = [
        _Candidate("firefox", "firefox", "http://www.mozilla.com/en-US/firefox/"),
        _Candidate("firefox-bin", "firefox-bin", "http://www.mozilla.com/en-US/firefox/"),
        _Candidate("vscode", "vscode", "https://code.visualstudio.com/"),
        _Candidate("gnome-calculator", "gnome-calculator", "https://apps.gnome.org/"),
        _Candidate("gnome-weather", "gnome-weather", "https://apps.gnome.org/"),
    ]
    matches = match_apps(pkgs, load())
    assert matches["firefox"] == "org.mozilla.firefox"  # by name
    assert "firefox-bin" not in matches  # one package per app
    assert matches["vscode"] == "com.visualstudio.code"  # by unique homepage
    # apps.gnome.org is shared, so homepage alone doesn't match
    assert "gnome-calculator" not in matches and "gnome-weather" not in matches


def test_catalog_apps_and_categories(tmp_path):
    from test_catalog import make_catalog

    cat = make_catalog(tmp_path)
    assert cat.set_apps(load()) >= 1
    ff = cat.get("firefox")
    assert ff.display_name == "Firefox" and ff.app_id == "org.mozilla.firefox"
    assert ff.summary == "Fast, Private & Safe Web Browser"
    assert [p.attr for p in cat.in_category("internet")] == ["firefox"]
    assert cat.get("librewolf").app_id == ""


def test_homepage_shared_by_variants_goes_to_base_package():
    pkgs = [
        _Candidate("vscode", "vscode", "https://code.visualstudio.com/"),
        _Candidate("vscode-fhs", "vscode-fhs", "https://code.visualstudio.com/"),
    ]
    assert match_apps(pkgs, load()) == {"vscode": "com.visualstudio.code"}


def test_same_name_on_a_different_site_loses_to_homepage_match():
    pkgs = [
        _Candidate("code", "code", "https://github.com/just-every/code"),
        _Candidate("vscode", "vscode", "https://code.visualstudio.com/"),
    ]
    assert match_apps(pkgs, load()) == {"vscode": "com.visualstudio.code"}
