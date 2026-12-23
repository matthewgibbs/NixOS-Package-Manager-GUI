"""A queue that runs install/remove/upgrade jobs one at a time in the background."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Callable

from gi.repository import GLib, GObject

from .backends import CancelToken, LineCallback, ProgressCallback, cancellable


@dataclass
class Operation:
    title: str
    run: Callable[[LineCallback, ProgressCallback], int]
    """Does the work, reporting output lines and progress; returns an exit code."""
    on_done: Callable[["Operation"], None] | None = None
    log: list[str] = field(default_factory=list)
    status: str = "queued"  # queued, running, done, failed, cancelled
    started: float = 0.0
    attr: str = ""
    progress: float | None = None
    """0..1 when Nix has said how much work there is."""
    progress_text: str = ""
    done_message: str = ""
    failed_message: str = ""
    kind: str = "change"
    """"change" installs, removes or updates ``attr``; "try" only builds it to try."""
    installs: bool = False
    """True for an install, so the finished toast can offer to open the app."""
    token: CancelToken = field(default_factory=CancelToken)


class OperationQueue(GObject.Object):
    """Runs operations sequentially. Signals are emitted on the main thread."""

    __gsignals__ = {
        "changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "line": (GObject.SignalFlags.RUN_FIRST, None, (object, str)),
        "progress": (GObject.SignalFlags.RUN_FIRST, None, (object,)),
        "finished": (GObject.SignalFlags.RUN_FIRST, None, (object,)),
    }

    def __init__(self):
        super().__init__()
        self.operations: list[Operation] = []
        self._lock = threading.Lock()
        self._running = False

    @property
    def busy(self) -> bool:
        return any(op.status in ("queued", "running") for op in self.operations)

    def pending_attrs(self) -> set[str]:
        return {op.attr for op in self.operations
                if op.status in ("queued", "running") and op.attr and op.kind == "change"}

    def add(self, op: Operation) -> None:
        self.operations.append(op)
        self.emit("changed")
        self._maybe_start()

    def cancel(self, op: Operation) -> None:
        """Take a waiting operation off the queue, or ask the running one to stop."""
        with self._lock:
            waiting = op.status == "queued"
            if waiting:
                op.status = "cancelled"
        if waiting:
            self.emit("finished", op)
        elif op.status == "running":
            op.token.cancel()
        self.emit("changed")

    def _maybe_start(self) -> None:
        with self._lock:
            if self._running:
                return
            op = next((o for o in self.operations if o.status == "queued"), None)
            if op is None:
                return
            self._running = True
            op.status = "running"
        op.started = time.time()
        self.emit("changed")
        threading.Thread(target=self._work, args=(op,), daemon=True).start()

    def _work(self, op: Operation) -> None:
        def on_line(line: str) -> None:
            GLib.idle_add(self._add_line, op, line)

        def on_progress(fraction: float | None, text: str) -> None:
            GLib.idle_add(self._set_progress, op, fraction, text)

        try:
            with cancellable(op.token):
                code = op.run(on_line, on_progress)
        except Exception as err:  # report anything, never kill the queue
            on_line(f"Error: {err}")
            code = 1
        GLib.idle_add(self._finish, op, code)

    def _add_line(self, op: Operation, line: str) -> bool:
        op.log.append(line)
        self.emit("line", op, line)
        return False

    def _set_progress(self, op: Operation, fraction: float | None, text: str) -> bool:
        op.progress, op.progress_text = fraction, text
        self.emit("progress", op)
        return False

    def progress_for(self, attr: str) -> Operation | None:
        """The queued or running operation for a package, if there is one."""
        for op in self.operations:
            if op.attr == attr and op.status in ("queued", "running"):
                return op
        return None

    def _finish(self, op: Operation, code: int) -> bool:
        # It may have finished before the request to stop reached it, and then it is simply done.
        op.status = "done" if code == 0 else "cancelled" if op.token.cancelled else "failed"
        with self._lock:
            self._running = False
        if op.on_done:
            op.on_done(op)
        self.emit("finished", op)
        self.emit("changed")
        self._maybe_start()
        return False
