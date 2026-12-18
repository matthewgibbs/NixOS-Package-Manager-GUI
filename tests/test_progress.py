from pathlib import Path

from nix_packages_gui.backends import is_newer, version_key
from nix_packages_gui.progress import NixProgress

DATA = Path(__file__).parent / "data"


def test_progress_from_real_install_log():
    tracker = NixProgress()
    fractions = []
    for line in (DATA / "nix-profile-add.jsonl").read_text().splitlines():
        tracker.feed(line)
        if tracker.fraction is not None:
            fractions.append(tracker.fraction)
    assert fractions, "never knew how much work there was"
    assert fractions[0] < 0.2
    assert fractions[-1] > 0.99
    assert all(b >= a - 1e-9 for a, b in zip(fractions, fractions[1:]))  # never goes backwards
    assert tracker.text.startswith("Download")


def test_feed_passes_plain_text_and_messages():
    tracker = NixProgress()
    assert tracker.feed("plain line") == "plain line"
    assert tracker.feed('@nix {"action":"msg","level":0,"msg":"error: oops"}') == "error: oops"
    assert tracker.feed('@nix {"action":"result","id":1,"type":101,"fields":["make: ok"]}') == "make: ok"
    assert tracker.feed("@nix not json") == "@nix not json"
    assert tracker.fraction is None


def test_builds_count_towards_progress():
    tracker = NixProgress()
    tracker.feed('@nix {"action":"start","id":7,"level":0,"type":104,"text":""}')
    tracker.feed('@nix {"action":"result","id":7,"type":105,"fields":[1,4,1,0]}')
    assert tracker.fraction == 0.25
    assert tracker.text == "Building 2 of 4"


def test_versions():
    assert is_newer("2.12.3", "2.12.1")
    assert is_newer("130.0.1", "130.0")
    assert is_newer("10.0", "9.9")
    assert not is_newer("1.0", "1.0")
    assert not is_newer("1.0rc1", "1.0")
    assert is_newer("1.0", "1.0rc1")
    assert not is_newer("", "1.0") and not is_newer("1.0", "")
    assert version_key("0-unstable-2026-01-02") < version_key("0-unstable-2026-02-01")
