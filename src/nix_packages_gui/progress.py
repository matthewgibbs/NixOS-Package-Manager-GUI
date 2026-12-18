"""Turn Nix's ``--log-format internal-json`` output into a progress fraction.

With that flag Nix writes one ``@nix {...}`` JSON event per line instead of
its terminal progress bar. Activities start and stop, and report results:

* ``setExpected`` (106) on the top-level "realise" activity says how many bytes
  will be copied into the store (field 0 = activity type 100, copyPath).
* ``progress`` (105) on each copyPath activity (type 100) gives bytes done;
  on the copyPaths activity (103) it gives paths done/expected; on the builds
  activity (104) it gives builds done/expected.

We combine copied bytes and finished builds into one fraction, and pass
messages and build log lines through as readable text.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

ACT_COPY_PATH = 100
ACT_FILE_TRANSFER = 101
ACT_COPY_PATHS = 103
ACT_BUILDS = 104
ACT_BUILD = 105

RES_BUILD_LOG_LINE = 101
RES_PROGRESS = 105
RES_SET_EXPECTED = 106


def _mb(n: int) -> str:
    return f"{n / 1_000_000:.1f} MB"


@dataclass
class NixProgress:
    types: dict[int, int] = field(default_factory=dict)
    done: dict[int, int] = field(default_factory=dict)
    expected: dict[int, int] = field(default_factory=dict)
    expected_by_type: dict[int, int] = field(default_factory=dict)

    def feed(self, line: str) -> str | None:
        """Take one output line. Returns text worth showing in the log, if any."""
        if not line.startswith("@nix "):
            return line
        try:
            event = json.loads(line[5:])
        except ValueError:
            return line
        action = event.get("action")
        if action == "msg":
            return event.get("msg")
        if action == "start":
            self.types[event.get("id")] = event.get("type", 0)
            text = event.get("text") or ""
            # Level 3 and below are what Nix prints by default ("copying path ...").
            return text if text and event.get("level", 9) <= 3 else None
        if action == "result":
            kind, fields, act = event.get("type"), event.get("fields") or [], event.get("id")
            if kind == RES_PROGRESS and len(fields) >= 2:
                self.done[act], self.expected[act] = int(fields[0]), int(fields[1])
            elif kind == RES_SET_EXPECTED and len(fields) >= 2:
                self.expected_by_type[int(fields[0])] = int(fields[1])
            elif kind == RES_BUILD_LOG_LINE and fields:
                return str(fields[0])
        return None

    def _sum(self, act_type: int, table: dict[int, int]) -> int:
        return sum(v for k, v in table.items() if self.types.get(k) == act_type)

    @property
    def fraction(self) -> float | None:
        """0..1 once Nix knows how much work there is, else None."""
        parts: list[tuple[float, float]] = []  # (fraction, weight)
        copy_total = self.expected_by_type.get(ACT_COPY_PATH, 0)
        paths_expected = self._sum(ACT_COPY_PATHS, self.expected)
        if copy_total > 0:
            parts.append((min(self._sum(ACT_COPY_PATH, self.done) / copy_total, 1.0), max(paths_expected, 1)))
        elif paths_expected > 0:
            parts.append((self._sum(ACT_COPY_PATHS, self.done) / paths_expected, paths_expected))
        builds_expected = self._sum(ACT_BUILDS, self.expected)
        if builds_expected > 0:
            parts.append((self._sum(ACT_BUILDS, self.done) / builds_expected, builds_expected))
        weight = sum(w for _, w in parts)
        if not weight:
            return None
        return max(0.0, min(1.0, sum(f * w for f, w in parts) / weight))

    @property
    def text(self) -> str:
        """A short status, like "Downloading 3.2 MB of 10.4 MB" or "Building 1 of 2"."""
        dl_total = self.expected_by_type.get(ACT_FILE_TRANSFER, 0)
        dl_done = min(self._sum(ACT_FILE_TRANSFER, self.done), dl_total)
        if dl_total and dl_done < dl_total:
            return f"Downloading {_mb(dl_done)} of {_mb(dl_total)}"
        builds_expected = self._sum(ACT_BUILDS, self.expected)
        builds_done = self._sum(ACT_BUILDS, self.done)
        if builds_expected and builds_done < builds_expected:
            return f"Building {builds_done + 1} of {builds_expected}"
        if dl_total:
            return f"Downloaded {_mb(dl_total)}"
        return ""
