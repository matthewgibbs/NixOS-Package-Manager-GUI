"""Fetch app icons and screenshots in the background, with a disk cache."""

from __future__ import annotations

import hashlib
import os
import urllib.request
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable

from gi.repository import Gdk, GLib

from .catalog import cache_dir

MAX_BYTES = 8 * 1024 * 1024
MAX_IN_MEMORY = 400

Callback = Callable[["Gdk.Texture | None"], None]


class ImageCache:
    def __init__(self, directory: Path | None = None, workers: int = 4):
        self.directory = directory or cache_dir() / "images"
        self.directory.mkdir(parents=True, exist_ok=True)
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="images")
        self._memory: OrderedDict[str, Gdk.Texture] = OrderedDict()
        self._waiting: dict[str, list[Callback]] = {}
        self._failed: set[str] = set()

    def path_for(self, url: str) -> Path:
        digest = hashlib.sha256(url.encode()).hexdigest()[:32]
        return self.directory / digest

    def load(self, url: str, callback: Callback) -> None:
        """Call ``callback`` on the main thread with a texture, or None if it can't be had."""
        if not url.startswith("https://") or url in self._failed:
            callback(None)
            return
        texture = self._memory.get(url)
        if texture is not None:
            self._memory.move_to_end(url)
            callback(texture)
            return
        if url in self._waiting:
            self._waiting[url].append(callback)
            return
        self._waiting[url] = [callback]
        self._pool.submit(self._fetch, url)

    def _fetch(self, url: str) -> None:
        path = self.path_for(url)
        texture = None
        try:
            if not path.exists():
                with urllib.request.urlopen(url, timeout=30) as response:
                    data = response.read(MAX_BYTES + 1)
                if len(data) > MAX_BYTES:
                    raise ValueError("image too large")
                tmp = path.with_suffix(f".{os.getpid()}.tmp")
                tmp.write_bytes(data)
                os.replace(tmp, path)
            texture = Gdk.Texture.new_from_filename(str(path))
        except Exception:  # network, HTTP or decode errors: fall back to the placeholder
            path.unlink(missing_ok=True)
            texture = None
        GLib.idle_add(self._deliver, url, texture)

    def _deliver(self, url: str, texture) -> bool:
        if texture is None:
            self._failed.add(url)
        else:
            self._memory[url] = texture
            while len(self._memory) > MAX_IN_MEMORY:
                self._memory.popitem(last=False)
        for callback in self._waiting.pop(url, []):
            callback(texture)
        return False


_shared: ImageCache | None = None


def shared() -> ImageCache:
    global _shared
    if _shared is None:
        _shared = ImageCache()
    return _shared
